# edookit2summary

Fetches school notifications from [edookit.net](https://zshusova.edookit.net)
(ZŠ Husova, Brno), translates them from Czech to English via Azure OpenAI,
and emails a summary. Designed to run on a systemd timer in a container.

## What it does

- Scrapes the edookit inbox for new assignments, messages, evaluations, exams,
  polls, and events
- Fetches detail pages and downloads any attachments
- Includes an upcoming events calendar (next 60 days by default) with 🆕
  markers on newly posted events
- Translates the summary from Czech to English (falls back to Czech if the
  model is unavailable)
- Emails the result as both plain text and HTML with attachments
- Tracks delivered item URLs for 90 days (up to 500 entries) so late-visible
  items are not lost to timestamp ordering

## Setup

### Dependencies

```
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

### Configuration

**Edookit cookies** (`cookies.json`) — ephemeral session cookies that
auto-renew on each request. See `cookies.json.example` for the template.

**Translation prompt** (`translationprompt.txt`) — optional UTF-8 text file
read from the same directory as the cookies file. Its contents replace the
default translation prompt, and `{target_language}` is replaced with the
configured `TARGET_LANGUAGE` value. If the file is absent, the application
uses a thin built-in prompt.

**Static config** (environment variables) — LLM and SMTP settings.
See `edookit2summary.env.example` for the full list:

### General Settings

| Variable               | Description                                                  |
| ---------------------- | ------------------------------------------------------------ |
| `TARGET_LANGUAGE`      | Target language for translation (default `English`)          |
| `MAX_UPDATES`          | Max number of updates to process at once (default `50`)      |
| `EVENT_LOOKAHEAD_DAYS` | How far ahead to show upcoming events (default `60`)         |
| `LLM_MAX_RETRIES`     | Retry cycles across all LLM providers before giving up (`3`) |

### LLM: Gemini

| Variable         | Description                                                                                                    |
| ---------------- | -------------------------------------------------------------------------------------------------------------- |
| `GEMINI_API_KEY` | Google Gemini API key                                                                                          |
| `GEMINI_MODELS`  | Comma-separated model list (default `gemini-3-flash-preview,gemini-3.1-flash-lite-preview,gemini-3.1-pro-preview`) |

### LLM: Azure OpenAI

| Variable                   | Description                                                     |
| -------------------------- | --------------------------------------------------------------- |
| `AZURE_OPENAI_ENDPOINT`    | Azure OpenAI base URL                                           |
| `AZURE_OPENAI_KEY`         | Azure API key                                                   |
| `AZURE_OPENAI_DEPLOYMENT`  | Comma-separated deployment names (default `gpt-4.1-nano`)      |

### LLM failover

When both Gemini and Azure are configured, the system uses **cross-provider
failover**: Gemini models are tried first, then Azure models.  On failure the
next model is tried immediately with no delay.  After every model in every
provider has been tried once (one "cycle"), the system sleeps 2 minutes and
starts the next cycle.  It gives up after `LLM_MAX_RETRIES` cycles (default 3).

If only one provider is configured, the same retry logic applies — each
configured model is tried in order, with 2-minute pauses between cycles.

> **Known limitation — credential visibility in process listings.**
> LLM API keys are passed as HTTP headers to `curl` subprocesses.  While
> they no longer appear in URLs, header values are visible via `ps` or
> `/proc/*/cmdline` to other users on the same host.  If this is a concern,
> run the container with an isolated PID namespace (the default for
> Podman/Docker) or switch the HTTP calls to a Python library in a
> future refactor.

### SMTP Settings

| Variable     | Description                                       |
| ------------ | ------------------------------------------------- |
| `SMTP_HOST`  | SMTP server hostname                              |
| `SMTP_PORT`  | SMTP server port                                  |
| `SMTP_USER`  | SMTP username                                     |
| `SMTP_PASS`  | SMTP password                                     |
| `EMAIL_FROM` | Sender address                                    |
| `EMAIL_TO`   | Primary recipient address (supports comma-separated list) |
| `EMAIL_TEST` | Optional second-recipient address for the Azure test lane |

### Optional Azure test lane

If `EMAIL_TEST` is set, the run performs a second Azure-only translation pass after the normal email is sent. The test lane uses `AZURE_TEST_*` when present, and each test setting falls back independently to the corresponding `AZURE_OPENAI_*` value. The same summary and attachments are reused; only the model/config differs. The test lane is serial and never blocks the primary email path.

| Variable                   | Description |
| -------------------------- | ----------- |
| `AZURE_TEST_ENDPOINT`      | Azure test endpoint (falls back to `AZURE_OPENAI_ENDPOINT`) |
| `AZURE_TEST_KEY`           | Azure test API key (falls back to `AZURE_OPENAI_KEY`) |
| `AZURE_TEST_DEPLOYMENT`    | Azure test deployment (falls back to `AZURE_OPENAI_DEPLOYMENT`) |

### Optional homework MQTT publisher

Set `MQTT_HOST` to publish original Czech assignments to the dashboard. An
absent, empty, or whitespace-only host disables the lane completely, without
creating MQTT state or changing email delivery. Preview and prompt-only modes
also skip MQTT. Credentials stay in the environment, never command arguments
or MQTT error logs.

| Variable | Description |
| -------- | ----------- |
| `MQTT_HOST` | Broker hostname or IP, without a scheme or port |
| `MQTT_PORT` | Default `1883`, or `8883` with TLS |
| `MQTT_USERNAME`, `MQTT_PASSWORD` | Optional authentication. A password requires a username |
| `MQTT_CLIENT_ID` | Optional client ID. Use a different ID from the dashboard subscriber |
| `MQTT_TLS` | `true` enables certificate and hostname verification, default `false` |
| `MQTT_CA_FILE` | Optional mounted CA file, requires TLS |
| `MQTT_CERT_FILE`, `MQTT_KEY_FILE` | Optional mounted client certificate and key, both required together with TLS |
| `MQTT_TOPIC_ROOT` | Default `kindle-dashboard/v1`, without wildcards, empty levels, or leading/trailing slashes |
| `MQTT_TIMEOUT` | Total broker-work budget per run in seconds, default `15`, range `1`–`120` |
| `MQTT_OUTBOX_FILE` | Producer-only state file, default `mqtt-outbox.json` beside the cookies file |

The existing inbox event flow is the only discovery source. There is no new
assignment-list poll, historical backfill, or republishing of previously seen
assignments. Each selected assignment is durably queued before its identity can
enter the email seen ledger. The outbox uses atomic replacement, file and
directory fsync, and a nonblocking exclusive lock. Keep it on a writable,
persistent local filesystem, including its sibling `.lock` file.

Packets contain numeric assignment IDs, original paragraph strings, and the
subject link's course name without class or recipient details. They are
published to `assignments/<id>` using MQTT 5, retained QoS 1, and acknowledged
only after a successful PUBACK. A broker rejection leaves the packet pending.
Retries preserve the packet ID, discovery time, and expiry. Pending packets
retry even when the inbox has no new items or the source check fails.
After PUBACK, the original packet is removed from the outbox. Only a compact
receipt containing its content hash and immutable expiry remains, so an email
retry does not republish unchanged homework. Receipts are garbage-collected at
expiry during the next run. Failed receipt persistence leaves the original
packet pending for an idempotent retry.

Yearless deadlines resolve within the posting date's August–July school year.
The source minute is preserved, and display expiry is immediately after that
minute. Only a Friday `23:59` deadline extends to Monday `00:00`, in
Europe/Prague including DST. Already-expired packets are discarded. Each
publish sets `MessageExpiryInterval` to the positive, rounded-up remaining
seconds. Retries never extend it.

Email and broker delivery are independent. Broker failure does not stop email
or its seen-ledger update once the packet is durable. Email failure does not
stop MQTT. If the assignment detail or deadline is invalid, or the packet
cannot be durably stored, email still runs but that assignment stays unseen.
It can therefore appear in another email until the fault is resolved. No
fallback expiry is invented.

`school/status` reports the last successful inbox check, current generation
time, pending count, and `ok` or a sanitized `error`. An empty inbox is a
successful check and never clears homework. An email or source failure marks
the status as an error without inventing a source-check time. Status itself is
best effort when the broker is unavailable. Enabled MQTT failures make the
run exit nonzero after email has had its normal opportunity to run.
`oldest_pending_at` is the oldest pending packet's immutable discovery timestamp,
or null for an empty or unreadable queue. It exposes backlog age independently
of the latest collection time and excludes acknowledged receipts.

Broker operations run in a subprocess so the shared timeout also bounds DNS,
TCP, TLS, and PUBACK waits. Status publishing shares the same budget.
An interrupted or uncertain acknowledgement may cause an idempotent retry
with the same packet ID. A corrupt outbox, destination change (host, port, or
topic root), or lock contention fails closed rather than overwriting queued
work. Do not share an outbox between collectors or change its destination
without reviewing the pending state.
If the outbox cannot be read or locked, status reports `outbox_pending: null`
and `state: error` with a sanitized reason, rather than inventing a count.

In the container, the default state file is `/data/mqtt-outbox.json`.
`paho-mqtt` and `mqtt_homework.py` are included in the image. Mount TLS files
read-only and refer to their container paths in the environment.

## Usage

```
# Set env vars (or source an env file)
export $(cat edookit2summary.env | xargs)

# Preview output without sending email or updating the seen-item ledger
.venv/bin/python3 gather_updates.py --dry-run

# Preview rendered HTML
.venv/bin/python3 gather_updates.py --dry-run-html
 
# Build the exact translation prompt payload for a UTC day without calling LLM
.venv/bin/python3 gather_updates.py --prompt-for-date 2026-06-04
 
# Run for real (sends email, updates the seen-item ledger)
.venv/bin/python3 gather_updates.py
```

The cookies file defaults to `cookies.json` in the current directory. Pass a
different path as a positional argument if needed.

Normal runs store delivered inbox item URLs in `seen_items` in the cookies file.
Entries are retained for 90 days and capped at 500 items. Item delivery is
determined by the stored item identity, never by the displayed timestamp.

On the first normal run after upgrading from timestamp tracking, the application
uses the existing `last_run` value to seed the ledger with currently visible
items at or before that time, then processes only unseeded identities. If there
is no valid `last_run`, it seeds currently visible items older than 24 hours and
processes only the last 24 hours. This one-time bootstrap avoids replaying the
whole inbox while preserving the old cursor's starting point. Dry-run and
prompt-for-date modes do not perform or save bootstrap state.

`--prompt-for-date YYYY-MM-DD` uses the same summary-generation path as the
normal update flow, but stops before any translation attempt. It prints JSON
with `utc_date`, `summary_markdown`, `system_prompt`, and `user_prompt` and
never sends email or updates the seen-item ledger.

### fetch_assignment.py

Standalone tool that fetches and parses a single assignment detail page.
Output is JSON.

```
.venv/bin/python3 fetch_assignment.py \
  "https://zshusova.edookit.net/assignments/detail?assignment=76054"
```

## Container deployment

Build and run with Podman (or pull from `ghcr.io/bexelbie/edookit2summary`):

```
podman build -t edookit2summary .
podman run --rm \
  --env-file edookit2summary.env \
  -v ./data:/data:Z \
  --network your-network \
  edookit2summary
```

### Quadlet (systemd timer)

Copy `edookit2summary.container` and `edookit2summary.timer` to your quadlet
directory (e.g. `~/.config/containers/systemd/`). Edit the `.container` file
to set:

- `Volume=` — host path where `cookies.json` and `translationprompt.txt` live,
   mapped to `/data`
- `EnvironmentFile=` — path to your env file with Azure/SMTP config
- `Network=` — Podman network that can reach the SMTP server

Then:

```
systemctl --user daemon-reload
systemctl --user enable --now edookit2summary.timer
```

The timer runs daily at 15:00. Adjust `OnCalendar=` in the timer file to
change the schedule. Sessions are refreshed automatically via OIDC.

### Base image refresh

Normal releases resolve and record the `python:3.13-slim` digest. The manually
triggered refresh workflow checks for drift, then checks out the published
application revision, runs the release test gate, and publishes `latest` plus a
`base-refresh-YYYYMMDD-HHMMSS` audit tag. Scheduled checks run monthly and can
also be triggered manually. Configure the `NOTIFICATION_URL` repository secret
to receive failure and refresh outcome reports; unchanged checks do not submit
reports.

## Cookie session management

Edookit uses Plus4U OIDC authentication. If `PLUS4U_EMAIL` and
`PLUS4U_PASSWORD` are configured, `gather_updates.py` can bootstrap a new
`cookies.json` automatically. Without those credentials, the initial login
must be done manually in a browser.

### How session renewal works

- The edookit OIDC token expires every ~30–60 minutes
- When the token expires, the script automatically refreshes it using the
  Plus4U identity cookie — no manual intervention needed
- The Plus4U identity cookie (`uoid.ps`) lasts ~19 days
- If the Plus4U identity cookie also expires, the tool sends an alert email
  and manual cookie refresh is required

### Obtaining cookies (first time or after Plus4U expiry)

1. Open https://zshusova.edookit.net in Chrome/Firefox
2. Log in with your Plus4U account
3. Open DevTools (F12) → **Application** → **Cookies**
4. From `zshusova.edookit.net`, copy these cookies to `cookies.json`:
   `_nss`, `X-EdooCacheId`, `X-Auth-Id`, `PHPSESSID`, `uu.app.csrf`
5. From `uuidentity.plus4u.net`, copy these cookies to the `plus4u` key
   in `cookies.json`: `uoid.ps`, `uoid.s`, `uoid.bs`

## Error handling

| Condition                                 | Behavior                                             |
| ----------------------------------------- | ---------------------------------------------------- |
| Cookies expired                           | Alert email sent, exit 1                             |
| Translation failed                        | Czech text included with error note in email, exit 1 |
| SMTP failed                               | Error logged; item remains unrecorded, exit 1         |
| SMTP credentials without TLS              | Refuses to connect, exit 1                           |
| LLM unreachable (no-updates health check) | Alert email sent, exit 0                             |
