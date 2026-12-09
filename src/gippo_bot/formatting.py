"""User-facing formatting for cabinet values."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from .cabinet import CabinetStatus
from .cache import MINSK, next_update, utc_now

_THREE_PERCENT_THRESHOLD = Decimal("500")
_FIVE_PERCENT_THRESHOLD = Decimal("1000")


def _format_decimal(value: Decimal, places: int, *, trim_trailing: bool = False) -> str:
    rendered = f"{value:.{places}f}".replace(".", ",")
    if trim_trailing:
        return rendered.rstrip("0").rstrip(",")
    if places == 2:
        whole, fraction = rendered.split(",")
        whole = f"{int(whole):,}".replace(",", " ")
        return f"{whole},{fraction}"
    return rendered


def _projected_discount_percent(monthly_purchases: Decimal) -> Decimal:
    """Return the next month's projected discount for this month's purchases."""

    if monthly_purchases >= _FIVE_PERCENT_THRESHOLD:
        return Decimal("5")
    if monthly_purchases >= _THREE_PERCENT_THRESHOLD:
        return Decimal("3")
    return Decimal("1")


def format_status(status: CabinetStatus, *, telegram_html: bool = False) -> str:
    """Format the cabinet status as a concise Russian message."""

    projected_discount = _projected_discount_percent(status.monthly_purchases)
    current_discount = (
        f"🏷 Текущая скидка: {_format_decimal(status.discount_percent, 2, trim_trailing=True)}%"
    )
    next_discount = (
        f"✨ Скидка в следующем месяце: "
        f"{_format_decimal(projected_discount, 2, trim_trailing=True)}%"
    )
    if telegram_html:
        current_discount = f"<b>{current_discount}</b>"
        next_discount = f"<b>{next_discount}</b>"
    lines = [
        current_discount,
        next_discount,
        f"Покупки в этом месяце: {_format_decimal(status.monthly_purchases, 2)} руб.",
    ]
    if status.until_next_level > 0:
        lines.append(
            f"До следующего уровня: {_format_decimal(status.until_next_level, 2)} руб.",
        )
    return "\n".join(lines)


def format_cached_status(
    status: CabinetStatus, *, telegram_html: bool = False, now: datetime | None = None
) -> str:
    """Show saved cabinet values and their absolute successful receipt time in Minsk."""

    timestamp = status.fetched_at.astimezone(MINSK).strftime("%d.%m.%Y в %H:%M")
    return (
        format_status(status, telegram_html=telegram_html)
        + f"\n\n🕒 Данные получены {timestamp} (Минск)"
    )


def _format_next_update(now: datetime | None) -> str:
    return next_update(now or utc_now()).strftime("%d.%m.%Y в %H:%M")


def format_empty_cache(*, now: datetime | None = None) -> str:
    """Explain an empty cache and its next future update without live fetching."""

    timestamp = _format_next_update(now)
    return (
        "Сохранённых данных GIPPO пока нет.\n"
        f"Ближайшее обновление по расписанию: {timestamp} (Минск).\n"
        "Плановые обновления ежедневно в 08:00 и 22:00."
    )


def format_unavailable_cache(*, now: datetime | None = None) -> str:
    """Explain a cache read failure without claiming that saved data is absent."""

    timestamp = _format_next_update(now)
    return (
        "Сохранённые данные GIPPO временно недоступны.\n"
        "Попробуйте открыть их позже.\n"
        f"Ближайшее обновление по расписанию: {timestamp} (Минск)."
    )
