# Eintracht Riederwald Monitor

A small Python bot that watches the Eintracht Frankfurt Nachwuchs **Wochenticker** articles for Wednesday-evening youth-academy home matches at **Riederwald**, and sends a Signal alert only when one of those matches would conflict with the Ultimate Frisbee field slot at 20:00.

The bot is intentionally quiet: it only writes to the Signal group when a real, new conflict is detected. No "all clear" pings.

## How it works

1. Crawls `https://nachwuchs.eintracht.de/news/` via Gatsby's `page-data.json` endpoints (up to `MAX_NEWS_PAGES` pages). The user-visible `/news/` page is a JavaScript-rendered SPA with no static article links, so the bot speaks directly to the underlying data API.
2. Picks up to `MAX_ARTICLES_TO_SCAN` recent articles whose title matches "Wochenticker: Das NLZ auf einen Klick".
3. Fetches each article's `page-data.json`, reads the structured body blocks (`richtext_block`, `heading_block`, `table`, ...), and renders them into HTML so the parser can extract German match rows like:

   ```
   | U16 | 13. Mai | 19.00 Uhr | FSV Frankfurt | H | B-Junioren Hessenliga |
   ```

4. Classifies each candidate as a conflict when **all** of these are true:
   - On the configured weekday (default Wednesday)
   - A home match (`H` column or German home-phrase nearby)
   - At Riederwald, or strongly inferred to be at Riederwald (because Eintracht youth home games are played there unless the article says otherwise)
   - Kickoff inside the conflict window (default 18:00–20:30)
   - The match date is today or in the future (set `INCLUDE_PAST_MATCHES=true` to disable this filter)
5. Sends a single combined Signal message via the existing `signal-cli-rest-api` container, deduplicated by a stable fingerprint stored in `data/state.json`.

## Project layout

```
eintracht-riederwald-monitor/
├── bot.py
├── requirements.txt
├── Dockerfile
├── docker-compose.yml
├── .env.example
├── .dockerignore
├── data/                          # persistent state.json lives here
├── tests/test_parser.py
└── fixtures/example_kw20_2026.html
```

This folder sits **inside** the surrounding `signal-cli-data/` stack so it can share the `signal_net` Docker network with the `signal-api` container.

## Signal transport: REST API, not subprocess

This deployment uses the existing **`bbernhard/signal-cli-rest-api`** container (already declared in the parent `signal-cli-data/docker-compose.yml`) instead of shelling out to a local `signal-cli` binary.

The bot reaches the REST API at:

```
http://signal-api:8080/v2/send
```

over a shared Docker bridge network called `signal_net`. There is no `localhost` involved when both containers run on the same host.

If you ever need to point the bot at a remote API (or a different name), set `SIGNAL_API_URL` in `.env`.

## Prerequisites

- Docker 24+ with the `compose` plugin
- A working `signal-cli-rest-api` deployment (the parent `signal-cli-data/docker-compose.yml`)
- A Signal account registered/linked inside that container, with a known sender number and group internal id (`group.<base64>` form)

## Setup

### 1. Configure environment

```bash
cd eintracht-riederwald-monitor
cp .env.example .env
# edit .env: set SIGNAL_SENDER_NUMBER and SIGNAL_GROUP_ID, keep DRY_RUN=true at first
```

> **Important:** Never commit `.env`. It contains Signal sender / group identifiers. The `.gitignore` and `.dockerignore` already exclude it.

### 2. Bring up the Signal REST API (parent stack)

```bash
cd ..
docker compose up -d signal-api
```

This creates the `signal_net` external network automatically.

### 3. Build the bot image

```bash
cd eintracht-riederwald-monitor
docker compose build
```

### 4. Smoke-test with the bundled fixture

```bash
docker compose run --rm bot --test-example
```

Expected: the bot prints a parsed U16 row, flags it as a relevant conflict, and prints the German alert message.

### 5. Dry-run against the live website

```bash
docker compose run --rm bot --dry-run --verbose
```

Behavior:

- Crawls the news overview, finds Wochenticker articles, parses each, classifies matches.
- Prints the would-be Signal message if a conflict is detected.
- Does **not** call the Signal API.

### 6. Live run

After setting `DRY_RUN=false` in `.env`:

```bash
docker compose run --rm bot
```

Or override on the command line:

```bash
docker compose run --rm -e DRY_RUN=false bot
```

The first conflict-triggering run sends a Signal alert. Subsequent identical runs are de-duplicated via `data/state.json`.

## CLI

```
python bot.py [--dry-run] [--article-url URL] [--test-example] [--verbose] [--once] [--env-file PATH]
```

| Flag | Effect |
| --- | --- |
| `--dry-run` | Never call Signal; print the message instead. Forces `DRY_RUN=true` regardless of env. |
| `--article-url URL` | Skip the news-overview crawl and parse just this URL. Useful for debugging a specific Wochenticker. |
| `--test-example` | Run parser + classifier against `fixtures/example_kw20_2026.html`. Exits non-zero on regression. |
| `--verbose` | Enable DEBUG logging. |
| `--once` | Run a single check (default; reserved for future scheduler mode). |
| `--env-file PATH` | Explicit `.env` path (otherwise the closest `.env` is loaded). |

Examples:

```bash
docker compose run --rm bot                                                 # live check
docker compose run --rm bot --dry-run                                       # dry run
docker compose run --rm bot --dry-run --article-url https://nachwuchs.eintracht.de/news/wochenticker-das-nlz-auf-einen-klick-kw-20-2026-177449/
docker compose run --rm bot --test-example                                  # offline parser test
docker compose run --rm -e INCLUDE_PAST_MATCHES=true bot --dry-run --verbose  # also flag past matches
```

## Local (non-Docker) development

```bash
cd eintracht-riederwald-monitor
python -m venv .venv
. .venv/Scripts/Activate.ps1     # Windows PowerShell
# . .venv/bin/activate           # Linux/macOS
pip install -r requirements.txt
python bot.py --test-example
pytest -q
```

For local-only runs you typically want `SIGNAL_API_URL=http://localhost:8080`. Inside Docker, leave it at `http://signal-api:8080`.

## Scheduling

The default deployment runs the bot once per invocation. Pick one of:

### Option A: host cron (Linux/macOS)

```cron
# Check Wednesday at 12:00 and 17:00 local time
0 12 * * 3 cd /path/to/signal-cli-data/eintracht-riederwald-monitor && /usr/bin/docker compose run --rm bot
0 17 * * 3 cd /path/to/signal-cli-data/eintracht-riederwald-monitor && /usr/bin/docker compose run --rm bot
```

### Option B: Windows Task Scheduler

PowerShell equivalent (run as administrator once to register two weekly tasks):

```powershell
$wd = "C:\path\to\signal-cli-data\eintracht-riederwald-monitor"
$action = New-ScheduledTaskAction `
    -Execute "docker" `
    -Argument "compose run --rm bot" `
    -WorkingDirectory $wd

$trigger1200 = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Wednesday -At 12:00
$trigger1700 = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Wednesday -At 17:00

Register-ScheduledTask -TaskName "EintrachtRiederwaldMonitor-12" -Action $action -Trigger $trigger1200 -RunLevel Highest
Register-ScheduledTask -TaskName "EintrachtRiederwaldMonitor-17" -Action $action -Trigger $trigger1700 -RunLevel Highest
```

### Option C: long-running scheduler

Not implemented (per the spec, host cron / Task Scheduler is preferred). If you really want it, wrap `docker compose run --rm bot` in a loop with `sleep` or run the container with `restart: unless-stopped` and a shell that sleeps between calls.

## Duplicate notification behavior

State lives in `data/state.json` (mounted from `./data`). It tracks:

- `last_checked_article_urls`
- `last_check_at`
- `last_conflict_fingerprint` (SHA-256 of `(date, team, kickoff, opponent, article_url)` tuples)
- `last_notification_message`
- `last_notification_sent_at`
- `last_failure_fingerprint`

Rules:

| Situation | Action |
| --- | --- |
| No relevant conflict found, `SEND_NO_CONFLICT_NOTIFICATIONS=false` (default) | No Signal message. Logs `no_conflict`. Exit 0. |
| No relevant conflict found, `SEND_NO_CONFLICT_NOTIFICATIONS=true` | Send "✅ Kein Platzkonflikt auf der Eintracht-Seite gefunden." once per calendar day. Exit 0. |
| New conflict (new fingerprint) | Send single alert, store fingerprint. Exit 0. |
| Same conflict already sent | No Signal message. Logs `dedup_skip`. Exit 0. |
| Different conflict appears | Send new alert (different fingerprint). |
| Site unreachable, `SEND_FAILURE_ALERTS=false` | No Signal message. Logs error. Exit 2. |
| Site unreachable, `SEND_FAILURE_ALERTS=true` | Send failure alert once per failure fingerprint. Exit 2. |
| `--dry-run` (or `DRY_RUN=true`) | Pure preview: prints any would-be message, never reads/writes `data/state.json`, never calls Signal. |

To force a re-send (e.g. after the group changed), delete `data/state.json`.

## Troubleshooting

- **`docker compose run --rm bot` says `network signal_net not found`** — start the parent stack first: `cd .. && docker compose up -d signal-api`. The `signal_net` network is created by that compose project.
- **`Signal REST API rejected message` with status 400** — the sender number or group id is wrong. Cross-check with `docker exec -it signal-api signal-cli -u +49... listGroups` against the `internal_id` (= the part after `group.`).
- **Connection refused / bot can't reach signal-api** — the bbernhard/signal-cli-rest-api image always listens on container port **8080** internally. `SIGNAL_API_URL=http://signal-api:8080` should not change even if you map a different host port like `2345:8080`.
- **`articles_found=0` in the log** — Eintracht might have moved away from Gatsby `page-data.json`. Hit `https://nachwuchs.eintracht.de/page-data/news/page-data.json` manually; if that 404s, the SPA backend changed and the finder needs an update. Until then, you can pass `--article-url` directly.
- **A relevant match isn't flagged** — pass the specific URL with `--article-url` plus `--verbose`. Each match is logged with all classification booleans (`is_wednesday`, `is_home`, `is_likely_riederwald`, `is_within_conflict_window`, `is_future_or_today`).
- **The bot logs "No relevant conflict found" but I expected one** — the bot only flags matches whose date is today or in the future. To check historical fixtures, set `INCLUDE_PAST_MATCHES=true` (or pass it on the CLI: `docker compose run --rm -e INCLUDE_PAST_MATCHES=true bot --dry-run --verbose`).
- **Bot keeps sending the same alert** — `data/` isn't persisted. Make sure the volume mount is intact and the user inside the container can write to `/app/data`.

## Tests

```bash
docker compose run --rm bot --test-example     # quick fixture check, no pytest needed
# or, with a local interpreter:
pytest -q
```

`tests/test_parser.py` asserts the exact expected U16 KW20 values, that A-rows are not flagged, that multi-conflict messages render correctly, and that the conflict fingerprint is stable under reordering.

## ZIP packaging

From the parent directory of `eintracht-riederwald-monitor/`:

### Linux/macOS

```bash
cd ..
zip -r eintracht-riederwald-monitor.zip eintracht-riederwald-monitor \
  -x "eintracht-riederwald-monitor/.env" \
  -x "eintracht-riederwald-monitor/data/*" \
  -x "eintracht-riederwald-monitor/__pycache__/*" \
  -x "eintracht-riederwald-monitor/.pytest_cache/*"
```

### Windows PowerShell

```powershell
$src = "C:\path\to\signal-cli-data\eintracht-riederwald-monitor"
$dst = "C:\path\to\signal-cli-data\eintracht-riederwald-monitor.zip"

# Stage a clean copy without .env / data / caches
$staging = Join-Path $env:TEMP "eintracht-riederwald-monitor"
if (Test-Path $staging) { Remove-Item $staging -Recurse -Force }
Copy-Item $src $staging -Recurse `
    -Exclude @('.env','*.pyc','__pycache__','.pytest_cache','data')

if (Test-Path $dst) { Remove-Item $dst -Force }
Compress-Archive -Path $staging -DestinationPath $dst
Remove-Item $staging -Recurse -Force
```

> **Reminder:** never commit or share `.env`. It contains Signal credentials.
