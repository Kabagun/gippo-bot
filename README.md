# GIPPO Telegram Bot

A small Telegram bot that signs in to the GIPPO loyalty cabinet and shows:

- the current discount;
- the projected discount for the next month based on current-month purchases;
- purchases in the current month;
- the amount remaining until the next level while another level is available;
- protected GIPPO and Belmarket loyalty-card images with every `/start` response.

The bot uses Telegram long polling, so it does not need a public HTTP endpoint.
It supports either deliberately open access or a restricted Telegram user-ID
allow-list. The production deployment is configured for open access.

## Commands

- `/start` — send the GIPPO card, the Belmarket card, and then saved status.

The final status message has one **Обновить** button. It rereads the saved status
and updates only that text message; it never contacts GIPPO or requests an SMS.
Card images are not sent again. Every button from an earlier menu asks
the user to call `/start` and cannot access its old action.

Regular refreshes run at **08:00 and 22:00 in Europe/Minsk**. An hourly systemd
timer also checks whether a missed SMS needs another attempt. Ordinary
Telegram requests and `gippo-check` read disk only, including inside those time
windows. Each message shows the actual successful receipt date and time in Minsk:
«🕒 Данные получены 30.10.2026 в 22:00 (Минск)», even on the same or following day.
Failed updates never change that timestamp.

Each scheduled refresh claims its date/hour slot before provider network I/O.
Only a missed SMS can trigger another attempt for that refresh. The last
successful snapshot survives restarts and failed updates. During an update or
SMS wait, the bot continues showing that old snapshot. With an empty cache, it
shows the next future scheduled update; it never fetches initial data on demand.
If saved data cannot be read, the bot reports temporary unavailability separately
from an empty cache and shows the next scheduled update without promising recovery.
No Telegram recipient IDs or profiles are stored.

The job reuses protected session cookies. If it needs SMS, it creates one
challenge and polls only the local receiver every 5 seconds until that challenge
expires, at most 300 seconds. Receipt of the five-digit code completes that same
update. Waiting polls do not repeatedly load the cabinet page or send another
SMS. If GIPPO confirmed an automatic SMS request and the challenge expires
without a code, the bot can request one new SMS in the next hourly window on the
configured number. The retry survives process restarts and stops after the
first successful refresh. The base SMS cooldown still applies. An unsuccessful
send, a rejected code or another provider error does not start hourly retries.

The optional owner can confirm an existing challenge in a private chat with
`/gippo_sms 12345`. The code must contain exactly five ASCII digits. This command
is hidden from the public command menu and rejected for every other user and for
group chats. It is accepted only while a scheduled update is actively waiting
for SMS, before its original deadline. Successful confirmation saves the status
once and closes that cycle; the timer stops before another provider operation.
Outside an active cycle the command performs no provider request. Its message
is deleted when Telegram allows it. Normal users cannot supply or change the
shared account's authentication code.

## Local setup

Python 3.11 or newer is required.

```bash
python -m venv .venv
.venv/Scripts/python -m pip install -e ".[dev]"  # Windows
cp .env.example .env
```

On Linux, activate `.venv/bin/activate` or invoke `.venv/bin/python` directly.
Load the variables from `.env`, then run:

```bash
gippo-check --json
gippo-bot
```

`gippo-check` reads the saved snapshot without requiring a Telegram bot token.
It cannot start or poll a login. `--json` reports an empty snapshot and the next
update if no saved status exists. `gippo-check --sms-code` prompts privately only
while an admitted scheduled cycle is waiting for SMS; it cannot start a cycle.
`gippo-cache-refresh` is for the timer and admits new work only in the first
60 seconds of each Minsk hour. Outside the 08:00 and 22:00 slots, it calls GIPPO
only for an eligible SMS retry.
Do not pass codes as shell arguments. Do not commit `.env`, session files,
tokens or card images.

## Configuration

| Variable | Required | Description |
| --- | --- | --- |
| `TELEGRAM_BOT_TOKEN` | bot only | Token issued by BotFather |
| `TELEGRAM_OPEN_ACCESS` | no | Set to `true` to allow every Telegram user; defaults to `false` |
| `TELEGRAM_ALLOWED_USER_IDS` | restricted mode | Comma-separated Telegram numeric user IDs |
| `TELEGRAM_OWNER_USER_ID` | manual fallback | Owner's numeric Telegram ID; only private chats may confirm SMS |
| `GIPPO_AUTH_MODE` | no | `sms` (default), or optional legacy `password` mode |
| `GIPPO_PHONE` | SMS mode | Shared account phone beginning with `+375` |
| `GIPPO_SESSION_PATH` | SMS mode | Private persistent cookie/challenge file |
| `GIPPO_CACHE_PATH` | no | Private status/slot state; defaults to `/srv/bots/gippo-bot/private/status-cache.json` |
| `SMS_FORWARDER_URL` | no | SMS Router base URL. Defaults to `http://127.0.0.1:18090`. Use HTTPS for a remote service |
| `SMS_FORWARDER_TOKEN` | automatic SMS | SMS Router challenge consumer token, if supplied inline |
| `SMS_FORWARDER_TOKEN_FILE` | automatic SMS | Owner-only file containing the SMS Router challenge consumer token, if supplied via a file |
| `GIPPO_SMS_SENDER` | no | Exact expected SMS sender, defaults to `GIPPO` |
| `GIPPO_SMS_TTL_SECONDS` | no | Challenge validity, 60–300 seconds; default 300 |
| `GIPPO_SMS_COOLDOWN_SECONDS` | no | Minimum SMS interval, at least 900 seconds; default 900 |
| `GIPPO_LOGIN` | password mode | Legacy cabinet login |
| `GIPPO_PASSWORD` | password mode | Legacy cabinet password |
| `GIPPO_BASE_URL` | no | Defaults to `https://cabinet.gippo.by` |
| `GIPPO_TIMEOUT_SECONDS` | no | Request timeout, defaults to 20 seconds |
| `GIPPO_CARD_IMAGE_PATH` | no | GIPPO card PNG; defaults to `/srv/bots/gippo-bot/private/cards/gippo.png` |
| `BELMARKET_CARD_IMAGE_PATH` | no | Belmarket card PNG; defaults to `/srv/bots/gippo-bot/private/cards/belmarket.png` |
| `LOG_LEVEL` | no | Python log level, defaults to `INFO` |

The bot refuses to start if open access is disabled and the allow-list is empty.
With `TELEGRAM_OPEN_ACCESS=true`, anyone who finds the bot can read the shared
cabinet values. Failed HTTP responses, page bodies, and Bot API request URLs are
not logged, avoiding accidental disclosure of cabinet data or the bot token.
Card images contain account-linked barcodes and must be kept outside the public
repository in owner-readable files.

On Linux the session and cache directory must belong to the service
user and have mode `0700`; its files use mode `0600`. The Windows operator
must restrict the equivalent directory's ACL to the service owner. State is
written atomically. A process lock and a shared thread lock prevent concurrent
requests from sending duplicate SMS. Damaged, mismatched, or insecure state
files fail closed instead of starting a new login.

### SMS Router setup

SMS Router is the new name of SMS Forwarder. The bot still reads `SMS_FORWARDER_*`
settings. For an existing installation, keep the configured router URL, challenge
consumer token, phone service alias, and phone webhook URL. The rename requires no
registration or credential rotation.

Prefer a separate `0600` token file beneath the `0700` private directory. Configure
either `SMS_FORWARDER_TOKEN_FILE` or `SMS_FORWARDER_TOKEN`. If neither is configured,
SMS mode requires manual confirmation by the bot owner.

The client creates its forwarding challenge before GIPPO sends the SMS.
An unavailable receiver prevents the SMS request. Every attempted login
reserves a cooldown before network I/O; failures increase that delay up to
24 hours. Pending cookies, code-attempt hashes, and the delay survive a
restart. Ambiguous network failures never trigger an immediate resend. A
confirmed delivery timeout is retried in a later hourly window.
Successful authentication clears the accumulated failure backoff and retains
at most the configured base SMS cooldown (15 minutes by default). Successful
status refreshes do not extend that deadline. If the saved session is rejected
after the cooldown, the next scheduled cycle may start a new SMS login.
At most three distinct codes can be tried for a challenge. Authentication
requires a positive login response and a valid authenticated personal page.
Runtime logs record session rejection, confirmed authentication, and whether a
scheduled cache update succeeded or failed, without codes or cookies.

The bot authenticates to SMS Router with the challenge consumer token as a Bearer
token. It creates a challenge with `POST /internal/v1/challenges` using the expected
sender, `ttl_seconds`, and a `code_pattern` for five-digit codes. It polls
`GET /internal/v1/challenges/{id}` for `waiting`, `received`, or `expired` and clears
the challenge with `DELETE /internal/v1/challenges/{id}`. SMS Router controls the
phone and sender association for each consumer.

For a new installation, ask the SMS Router administrator to provision the login
consumer. The administrator runs `register` with the administrator credential.
The example below uses synthetic consumer, owner, and service names.

```bash
sms-router-client register --name example-gippo-bot --owner example-owner --service example-gippo --sender GIPPO
```

The shared apps enrollment key is for `app-register` and does not grant access to
legacy consumer registration or credential management. Ask the administrator for
consumer or device credential rotation, consumer revocation, or alias changes.
A Telegram Inbox Bot can subscribe separately if the administrator grants access
to the same stream. GIPPO Bot continues using its challenge consumer token and
the challenge API.

The shared phone contract uses one owner URL returned by registration:
`POST /v1/sms/<device-token>`. The test URL uses the same path with `/test`
appended. These URLs are shared by the services registered for that phone owner.

If an alias change is needed, the administrator can use `set-service`:

```bash
sms-router-client set-service --name example-gippo-bot --service example-gippo-new
```

Re-registering a consumer with a different `--service` returns a conflict.
`set-service` preserves the consumer credentials and active challenges. Update the
phone payload to use the new alias if the administrator changes it.

The phone sends JSON to the live URL:

```json
{"service":"example-gippo","text":"<incoming SMS>"}
```

When the service has only one registered sender, `sender` may be omitted. If included,
it must match the registered sender exactly. Sender-only routing is allowed only
when one service for that owner matches. The test URL validates routing but never
completes a login.

SMS Router stores unambiguous codes from allowed senders encrypted in its
database for up to 24 hours. This history does not extend the bot's challenge TTL
or supply a code to a later authentication attempt.

Keep the consumer token in `SMS_FORWARDER_TOKEN_FILE` and keep the returned phone
links private.

## Tests

```bash
python -m pytest
ruff check .
```

## Linux deployment

The included user-level systemd unit follows the deployment layout on the
target host: the checkout is `/srv/bots/gippo-bot/app`, the virtual environment
is `/srv/bots/gippo-bot/venv`, and secrets live in the owner-readable
`/srv/bots/gippo-bot/.env` file.

```bash
mkdir -p /srv/bots/gippo-bot
git clone https://github.com/Kabagun/gippo-bot.git /srv/bots/gippo-bot/app
python3 -m venv /srv/bots/gippo-bot/venv
/srv/bots/gippo-bot/venv/bin/python -m pip install /srv/bots/gippo-bot/app
chmod 600 /srv/bots/gippo-bot/.env
mkdir -p /srv/bots/gippo-bot/private
chmod 700 /srv/bots/gippo-bot/private
mkdir -p ~/.config/systemd/user
cp /srv/bots/gippo-bot/app/deploy/gippo-bot.service ~/.config/systemd/user/
cp /srv/bots/gippo-bot/app/deploy/gippo-cache-refresh.service ~/.config/systemd/user/
cp /srv/bots/gippo-bot/app/deploy/gippo-cache-refresh.timer ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now gippo-bot.service
systemctl --user enable --now gippo-cache-refresh.timer
```

Check it with `systemctl --user status gippo-bot.service` and
`journalctl --user -u gippo-bot.service`. The service runs entirely as the
unprivileged `apps` user and restarts automatically after transient failures.

Check upcoming updates with `systemctl --user list-timers gippo-cache-refresh.timer`.
The timer sets `Persistent=false`, `AccuracySec=1s`, and `RandomizedDelaySec=0`.
It does not refresh on boot, service restart, or timer enablement. Missed
regular slots are skipped. A pending SMS retry can resume in a later hourly
window. The CLI's admission guard also applies to a manually started service.
The refresh unit has a 7-minute timeout. A failure keeps the old cache.

Windows uses the conditional project dependency `tzdata` for `ZoneInfo`; Linux
uses its system IANA timezone database. The schedule uses `Europe/Minsk`, not a
fixed UTC offset. Keep the protected cache file: deleting it also deletes the
durable daily attempt history.
