# roofz-monitor

Watches https://roofz.eu/huur/woningen and pushes a phone notification when a new listing matches your filters.

Default filters: rent **≤ €1500/month**, **not Maastricht or Eindhoven**, status **Available** (skips "Under option").

## How it works

1. roofz.eu renders its listings in the browser with JavaScript (the raw HTML has none), so the script loads the page in headless Chromium (Playwright) and reads the rendered cards.
2. It walks every result page (`?page=1..N`, 12 per page), parses address / city / rent / m² / rooms / status, and applies your filters.
3. `seen.json` remembers which listings were already announced, so you get each match **once**. A listing that was too expensive or "Under option" and later becomes a match (price drop, option released) triggers an alert at that point.
4. If a run parses 0 listings (site down or redesigned), you get a warning, at most once every 6 h.

## Setup

```bash
pip install -r requirements.txt
python -m playwright install --with-deps chromium
```

### Notifications: pick one or both

**ntfy (easiest, no account):** install the ntfy app (iOS/Android), subscribe to a topic name only you know, e.g. `yukun-roofz-8f3k2q`.
```bash
export NTFY_TOPIC=yukun-roofz-8f3k2q
```

**Telegram:** create a bot with @BotFather → token; message your bot once, then get your chat id from `https://api.telegram.org/bot<TOKEN>/getUpdates`.
```bash
export TELEGRAM_BOT_TOKEN=123:abc
export TELEGRAM_CHAT_ID=123456789
```

### Filters (env vars, optional)

| Variable | Default | Example |
|---|---|---|
| `ROOFZ_MAX_RENT` | `1500` | `1400` |
| `ROOFZ_EXCLUDE_CITIES` | `MAASTRICHT,EINDHOVEN` | `MAASTRICHT,EINDHOVEN,ROTTERDAM` |
| `ROOFZ_INCLUDE_CITIES` | *(all)* | `AMSTERDAM,AMSTELVEEN,DIEMEN,HAARLEM` |
| `ROOFZ_STATUSES` | `Available` | `Available,Under option` |
| `ROOFZ_MIN_SIZE` | `0` | `40` |
| `ROOFZ_MIN_ROOMS` | `0` | `2` |

## Run

```bash
python roofz_monitor.py --dry-run -v     # see what it parses + why each listing matches or not
python roofz_monitor.py                  # one check (the first run alerts on all current matches)
python roofz_monitor.py --baseline       # optional: first run that marks current matches as seen, silently
python roofz_monitor.py --loop 600       # keep running, check every ~10 min (±20% jitter)
```

### Schedule it

**cron (Linux/macOS, every 10 min):**
```cron
*/10 * * * * cd /path/to/roofz-monitor && NTFY_TOPIC=yukun-roofz-8f3k2q /usr/bin/python3 roofz_monitor.py >> monitor.log 2>&1
```

**Always-on without your laptop: GitHub Actions.** Push this folder to a **public** repo (Actions minutes are free and unlimited on public repos; a private repo on the Free plan gets 2,000 min/month, and every-10-minute runs at ~1–2 min each would use roughly 4,000–8,000). Nothing sensitive is in the repo: put `NTFY_TOPIC` (and/or the Telegram vars) under *Settings → Secrets and variables → Actions*. The included `.github/workflows/roofz.yml` runs every 10 minutes and commits `seen.json` back so state persists. GitHub's scheduler often runs a few minutes late, and it can pause scheduled workflows in a repo with no activity for 60 days, so check the Actions tab now and then.

## If it breaks

Run `python roofz_monitor.py --dry-run -v`. It prints every parsed card and every XHR/fetch URL the page calls. If Roofz changes its layout, adjust `EXTRACT_JS` / `parse_card`. If one of the logged URLs turns out to be a clean JSON listings API, you can switch the script to call that directly with `urllib` and drop the browser altogether.