"""Private status snapshots and durable admission for the two daily refreshes."""

from __future__ import annotations

import hashlib
import re
import time
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from .cabinet import CabinetStatus, GippoClient, GippoError, GippoLoginThrottled, GippoSmsRequired
from .session import ProtectedSessionStore, SessionStorageError

MINSK = ZoneInfo("Europe/Minsk")
REFRESH_HOURS = (8, 22)
ADMISSION_SECONDS = 60
MAX_CYCLE_SECONDS = 360
DEFAULT_CACHE_PATH = Path("/srv/bots/gippo-bot/private/status-cache.json")


class CacheError(RuntimeError):
    """Raised when saved status or refresh claims cannot be accessed safely."""


class CacheCycleUnavailable(CacheError):
    """Manual authentication cannot run without an active scheduled SMS cycle."""


def utc_now() -> datetime:
    """Return an aware current instant for scheduling and cycle deadlines."""

    return datetime.now(UTC)


def cache_scope(login: str, base_url: str, auth_mode: str) -> str:
    """Bind a cache to the same account, cabinet origin, and mode as its session."""

    return hashlib.sha256(f"{base_url.rstrip('/')}|{auth_mode}|{login}".encode()).hexdigest()


def scheduled_slot(now: datetime) -> str | None:
    """Identify today's slot only during its first 60 seconds in Minsk."""

    local = now.astimezone(MINSK)
    if local.hour in REFRESH_HOURS and local.minute * 60 + local.second < ADMISSION_SECONDS:
        return f"{local.date().isoformat()}/{local.hour:02d}"
    return None


def next_update(now: datetime) -> datetime:
    """Return the next future scheduled instant, without catching up missed slots."""

    local = now.astimezone(MINSK)
    for offset in (0, 1):
        day = local.date() + timedelta(days=offset)
        for hour in REFRESH_HOURS:
            candidate = datetime(day.year, day.month, day.day, hour, tzinfo=MINSK)
            if candidate > local:
                return candidate
    raise AssertionError("The next day's schedule must contain a future slot")


@dataclass(frozen=True, slots=True)
class RefreshResult:
    """Outcome of one cycle operation, with a fixed SMS continuation deadline."""

    outcome: str
    deadline: float | None = None


@dataclass(frozen=True, slots=True)
class _Attempt:
    slot: str
    started_at: float
    sms_retry: bool

    def is_active(self, state: dict[str, Any]) -> bool:
        return state["active"] == self.slot and (
            state["slots"][self.slot].get("started_at") == self.started_at
        )

    @property
    def next_hour(self) -> float:
        local = datetime.fromtimestamp(self.started_at, MINSK)
        return (local.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)).timestamp()


class StatusCache:
    """Read atomic snapshots and reserve daily refreshes and conditional SMS retries.

    Readers never contact the cabinet and do not acquire the operation lock.
    Writers claim a slot before network I/O and hold that lock during each
    provider operation, so manual confirmation and timer polling cannot race.
    """

    def __init__(self, path: Path, scope: str, *, sms_session_path: Path | None = None) -> None:
        self._store = ProtectedSessionStore(path)
        self._scope = scope
        self._sms_session = ProtectedSessionStore(sms_session_path) if sms_session_path else None

    def read_status(self) -> CabinetStatus | None:
        """Return the last successful snapshot, even during a scheduled update."""

        try:
            ProtectedSessionStore._check_private(self._store.path.parent, directory=True)
            return self._decode_status(self._read()["snapshot"])
        except (SessionStorageError, OSError) as exc:
            raise CacheError("Could not read the protected GIPPO status cache") from exc

    def has_active_sms(self, *, now: datetime | None = None) -> bool:
        """Inspect a live scheduled challenge without network access or state changes."""

        try:
            state = self._read()
            slot = state["active"]
            cycle = state["slots"].get(slot) if slot else None
            return bool(
                cycle
                and cycle["phase"] == "waiting"
                and (now or utc_now()).timestamp() < cycle["deadline"]
            )
        except (SessionStorageError, OSError) as exc:
            raise CacheError("Could not read the protected GIPPO status cache") from exc

    def run_scheduled(
        self,
        client_factory: Callable[[], GippoClient],
        *,
        now: Callable[[], datetime] | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> RefreshResult:
        """Run one admitted refresh or SMS retry and poll its challenge.

        Duplicate and out-of-window invocations never create a client or call
        the provider. SMS polling cannot initiate a login.
        """

        clock = now or utc_now
        attempt = self._claim(clock())
        if attempt is None:
            return RefreshResult("skipped")
        try:
            with client_factory() as client:
                action = client.retry_sms_login if attempt.sms_retry else client.fetch_status
                result = self._perform(attempt, action, clock)
                for _ in range(60):
                    if result.outcome != "waiting":
                        return result
                    assert result.deadline is not None
                    remaining = result.deadline - clock().timestamp()
                    if remaining <= 0:
                        break
                    sleep(min(5, remaining))
                    try:
                        result = self._perform(attempt, client.poll_sms_login, clock)
                    except CacheError:
                        # Manual confirmation may hold the cache/session lock.
                        # Reading the atomic state is safe while waiting for it;
                        # never retry a provider operation without the lock.
                        state = self._read()
                        if not attempt.is_active(state):
                            return RefreshResult("skipped")
                        if state["slots"][attempt.slot]["phase"] != "waiting":
                            raise
                self._fail(attempt, keep_sms_retry=True)
                return RefreshResult("failed")
        except Exception:
            self._fail(attempt)
            raise

    def submit_sms_code(
        self,
        client_factory: Callable[[], GippoClient],
        code: str,
        *,
        now: Callable[[], datetime] | None = None,
    ) -> CabinetStatus:
        """Complete only an active scheduled SMS cycle and save its snapshot once.

        Codes outside that cycle never reach the provider. Invalid codes leave
        the same cycle waiting, subject to the existing session attempt limits.
        """

        clock = now or utc_now
        with self._operation():
            state = self._read()
            slot = state["active"]
            cycle = state["slots"].get(slot) if slot else None
            if (
                cycle is None
                or cycle["phase"] != "waiting"
                or clock().timestamp() >= cycle["deadline"]
            ):
                raise CacheCycleUnavailable("There is no active scheduled GIPPO SMS update")
            with client_factory() as client:
                status = client.submit_sms_code(code)
            if clock().timestamp() >= cycle["deadline"]:
                self._finish(state, slot, None)
                raise CacheCycleUnavailable("The scheduled GIPPO SMS update has expired")
            self._finish(state, slot, status)
            return status

    def _claim(self, now: datetime) -> _Attempt | None:
        if now.astimezone(MINSK).minute != 0:
            return None
        slot = scheduled_slot(now)
        if slot is None and not self._store.path.exists():
            return None
        started = now.timestamp()
        with self._operation():
            state = self._read()
            if slot in state["slots"]:
                return None
            latest = max(state["slots"], default=None)
            retry_at = self._sms_retry_at(latest, state["slots"].get(latest, {}))
            if retry_at is not None and started < retry_at:
                return None
            if slot is None:
                if retry_at is None:
                    return None
                slot = latest
                assert slot is not None
            previous = state["active"]
            if previous:
                cycle = state["slots"][previous]
                if started < cycle["deadline"]:
                    return None
                cycle["phase"] = "failed"
            if latest is not None:
                state["slots"][latest].pop("sms_retry_at", None)
            state["slots"][slot] = {
                "phase": "fetching",
                "deadline": started + MAX_CYCLE_SECONDS,
                "started_at": started,
            }
            state["active"] = slot
            self._store.write(state)
            return _Attempt(slot, started, sms_retry=retry_at is not None)

    def _sms_retry_at(self, slot: str | None, cycle: dict[str, Any]) -> float | None:
        retry_at = cycle.get("sms_retry_at")
        if (
            retry_at is not None or not self._sms_session or slot is None
            or "started_at" in cycle or cycle["phase"] not in {"waiting", "failed"}
        ):
            return retry_at

        # Older refreshes saved the challenge in the session but never marked
        # the cache slot for an hourly retry. Tie that challenge to this slot.
        session = self._sms_session.read()
        if (
            not session or session.get("version") != 1 or session.get("scope") != self._scope
            or session.get("authenticated") is not False
        ):
            return None
        pending = session.get("pending")
        if (
            not isinstance(pending, dict) or pending.get("phase") != "waiting"
            or not isinstance(pending.get("challenge_id"), str) or not pending["challenge_id"]
            or pending.get("submitted") != []
        ):
            return None
        day, hour = slot.split("/")
        slot_at = datetime.fromisoformat(f"{day}T{hour}:00").replace(tzinfo=MINSK)
        slot_start = slot_at.timestamp()
        expires_at = pending.get("expires_at")
        if not isinstance(expires_at, (int, float)) or not (
            slot_start < expires_at <= slot_start + MAX_CYCLE_SECONDS + ADMISSION_SECONDS
        ):
            return None
        return (slot_at + timedelta(hours=1)).timestamp()

    def _perform(
        self, attempt: _Attempt, action: Callable[[], CabinetStatus], clock: Callable[[], datetime]
    ) -> RefreshResult:
        with self._operation():
            state = self._read()
            slot = attempt.slot
            cycle = state["slots"][slot]
            if not attempt.is_active(state) or cycle["phase"] not in {"fetching", "waiting"}:
                return RefreshResult("skipped")
            if clock().timestamp() >= cycle["deadline"]:
                self._finish(state, slot, None, keep_sms_retry=True)
                return RefreshResult("failed")
            try:
                status = action()
            except GippoSmsRequired as exc:
                cycle["phase"] = "waiting"
                cycle["deadline"] = min(
                    cycle["deadline"], exc.expires_at, clock().timestamp() + 300
                )
                if exc.retryable:
                    cycle["sms_retry_at"] = attempt.next_hour
                else:
                    cycle.pop("sms_retry_at", None)
                self._store.write(state)
                return RefreshResult("waiting", cycle["deadline"])
            except GippoLoginThrottled as exc:
                defer_retry = attempt.sms_retry and cycle["phase"] == "fetching"
                if defer_retry:
                    cycle["sms_retry_at"] = max(attempt.next_hour, exc.retry_at)
                self._finish(state, slot, None, keep_sms_retry=defer_retry)
                return RefreshResult("skipped" if defer_retry else "failed")
            except GippoError:
                self._finish(state, slot, None)
                return RefreshResult("failed")
            if clock().timestamp() >= cycle["deadline"]:
                self._finish(state, slot, None)
                return RefreshResult("failed")
            self._finish(state, slot, status)
            return RefreshResult("updated")

    def _finish(
        self, state: dict[str, Any], slot: str, status: CabinetStatus | None,
        *, keep_sms_retry: bool = False,
    ) -> None:
        cycle = state["slots"][slot]
        cycle["phase"] = "completed" if status else "failed"
        if not keep_sms_retry:
            cycle.pop("sms_retry_at", None)
        state["active"] = None
        if status:
            state["snapshot"] = {
                "discount_percent": str(status.discount_percent),
                "monthly_purchases": str(status.monthly_purchases),
                "until_next_level": str(status.until_next_level),
                "fetched_at": status.fetched_at.isoformat(),
            }
            self._decode_status(state["snapshot"])
        self._store.write(state)

    def _fail(self, attempt: _Attempt, *, keep_sms_retry: bool = False) -> None:
        with self._operation():
            state = self._read()
            if attempt.is_active(state):
                self._finish(state, attempt.slot, None, keep_sms_retry=keep_sms_retry)

    @contextmanager
    def _operation(self):
        try:
            with self._store.operation():
                yield
        except (SessionStorageError, OSError) as exc:
            raise CacheError("Could not access the protected GIPPO status cache") from exc

    def _read(self) -> dict[str, Any]:
        state = self._store.read()
        if state is None:
            return {
                "version": 1,
                "scope": self._scope,
                "snapshot": None,
                "slots": {},
                "active": None,
            }
        try:
            if (
                state["version"] != 1
                or state["scope"] != self._scope
                or not isinstance(state["slots"], dict)
                or (state["active"] is not None and state["active"] not in state["slots"])
            ):
                raise ValueError
            for slot, cycle in state["slots"].items():
                if not re.fullmatch(r"\d{4}-\d{2}-\d{2}/(?:08|22)", slot):
                    raise ValueError
                datetime.fromisoformat(slot.split("/")[0])
                if (
                    cycle["phase"] not in {"fetching", "waiting", "completed", "failed"}
                    or not isinstance(cycle["deadline"], (int, float))
                    or not 0 < cycle["deadline"] < 253402300799
                ):
                    raise ValueError
                for optional_time in ("started_at", "sms_retry_at"):
                    if optional_time in cycle and (
                        not isinstance(cycle[optional_time], (int, float))
                        or not 0 < cycle[optional_time] < 253402300799
                    ):
                        raise ValueError
            self._decode_status(state["snapshot"])
        except (KeyError, TypeError, ValueError, OverflowError) as exc:
            raise CacheError(
                "The protected GIPPO status cache is invalid or belongs to another account"
            ) from exc
        return state

    @staticmethod
    def _decode_status(value: Any) -> CabinetStatus | None:
        if value is None:
            return None
        try:
            fields = [
                Decimal(value[key])
                for key in ("discount_percent", "monthly_purchases", "until_next_level")
            ]
            fetched_at = datetime.fromisoformat(value["fetched_at"])
            if (
                not all(number.is_finite() and number >= 0 for number in fields)
                or fetched_at.tzinfo is None
            ):
                raise ValueError
            return CabinetStatus(*fields, fetched_at.astimezone(UTC))
        except (KeyError, TypeError, ValueError, InvalidOperation, OverflowError) as exc:
            raise CacheError("The protected GIPPO status snapshot is invalid") from exc
