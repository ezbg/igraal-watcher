<div align="center">
  <picture><source media="(max-width: 600px)" srcset="assets/readme/banner-mobile.svg"><img src="assets/readme/banner.svg" alt="iGraal Cashback Watcher: A Discord alert when an iGraal offer reaches 100% cashback" width="100%"></picture>
</div>

<br>

<p align="center">
  <picture><img src="assets/readme/step-1.svg" alt="1. Get the script, Python 3.7 or newer" width="260"></picture>
  <picture><img src="assets/readme/step-2.svg" alt="2. Run it, No pip install" width="260"></picture>
  <picture><img src="assets/readme/step-3.svg" alt="3. Paste your webhook, Asked only once" width="260"></picture>
</p>

<p align="center">
  <picture><img src="assets/readme/preview.svg" alt="Animated preview: iGraal Cashback Watcher" width="440"></picture>
</p>

It also sends a **daily summary** with the top 10 offers, by percentage and by euros.

## Install

```bash
git clone https://github.com/ezbg/igraal-watcher.git
cd igraal-watcher
python igraal-watcher.py
```

On the first launch, the script asks for your Discord webhook. To get one: **Channel Settings > Integrations > Webhooks > New Webhook**, then **Copy Webhook URL**.

Want to try it first? This sends nothing to Discord and takes about 15 seconds:

```bash
python igraal-watcher.py --test --dry-run
```

## Options

| Option | Effect |
|---|---|
| `--test` | Scan only 50 retailers (about 15 seconds) |
| `--dry-run` | Print the results, send nothing to Discord, no webhook needed |
| `--setup` | Ask for the Discord settings again, then exit |
| `--threshold 80` | Alert from 80% instead of 100% |
| `--top 5` | Size of the Top lists, 1 to 25 |
| `--workers 2 --delay 0.3` | Slow the scan down (here the Moderate profile). Limits: 4 workers at most, 0.15 s at least |
| `--loop 6` | Stay running, one scan every 6 hours (1 to 168). Stop with Ctrl+C |

## Good to know

- **Your webhook URL works like a password.** It is saved in `config.json`, which git ignores. Do not share it.
- A 100% offer is announced once, and again only if it ends and comes back.
- A full scan takes about 9 minutes with the default settings.
- The script only reads offers from the public API of the iGraal extension. Check iGraal’s Terms of Service before use.

## More

<details>
<summary><b>Ping a role or a user</b></summary>
<br>

During setup, the script also asks for an optional "Ping ID". To get it:

1. Enable Developer Mode in Discord: **User Settings** → **Advanced** → **Developer Mode**
2. Right-click the role → **Copy Role ID** (or a user → **Copy User ID**)
3. Paste it during setup, then answer `role` or `user`

Leave empty to disable pings.

</details>

<details>
<summary><b>Run it every day on Windows</b></summary>
<br>

Run the script once in a terminal first, so that `config.json` exists: a scheduled task has no console to answer the questions.

1. Open Task Scheduler → Create Basic Task
2. Trigger: Daily, pick a time
3. Action: Start a program
   - Program: `python`
   - Arguments: `C:\path\to\igraal-watcher.py`
   - Start in: `C:\path\to\` (optional: `config.json` and `seen.json` are always read next to the script)

The exit code, shown by Task Scheduler:

| Code | Meaning |
|---|---|
| `0` | Success |
| `1` | Incomplete scan or Discord message refused |
| `2` | Settings missing or invalid (run `--setup`), or unknown option |
| `130` | Stopped with Ctrl+C, the normal way to end `--loop` |

</details>

<details>
<summary><b>Run it on a server, a NAS or with cron</b></summary>
<br>

The settings can come from environment variables. When `IGRAAL_WEBHOOK` is set, `config.json` is ignored:

```bash
export IGRAAL_WEBHOOK="https://discord.com/api/webhooks/..."
export IGRAAL_PING_ID="123456789012345678"   # optional
export IGRAAL_PING_TYPE="role"               # "role" (default) or "user"
python3 igraal-watcher.py
```

For cron, keep the three `export` lines in a file that only you can read (`chmod 600 ~/.igraal-env`) rather than in the crontab. Every day at 9:05:

```cron
5 9 * * * . "$HOME/.igraal-env" && python3 /path/to/igraal-watcher/igraal-watcher.py >> "$HOME/igraal-watcher.log" 2>&1
```

</details>

<details>
<summary><b>Settings and speed</b></summary>
<br>

The defaults are in `igraal-watcher.py`. The options above override them for one run:

| Parameter | Description | Recommended values |
|---|---|---|
| `MAX_WORKERS` | Parallel requests | 1 (safe), 2 (moderate), 4 (fast) |
| `MIN_DELAY_BETWEEN_REQUESTS` | Min delay between requests | 0.4 / 0.3 / 0.15 |
| `THRESHOLD` | Alert threshold (%) | `100` |
| `TOP_SIZE` | Number of items in Top lists | `10` |

### Performance profiles

| Profile | Workers | Delay | Duration (~3565 retailers) |
|---|---|---|---|
| Safe | 1 | 0.4s | ~24 min |
| Moderate | 2 | 0.3s | ~12 min |
| Fast (default) | 4 | 0.15s | ~9 min |

</details>

<details>
<summary><b>How it works</b></summary>
<br>

The script uses the **public GraphQL API** used by the official iGraal browser extension:

1. `RetailersByFilter`, fetches all published retailers (paginated)
2. `ActiveCashbackWithMaxCommission`, fetches the cashback for each retailer

It then filters, sorts, and reports the best offers.

</details>

<details>
<summary><b>Tests</b></summary>
<br>

```bash
python -m unittest discover -s tests
```

The tests replace the network calls: nothing is sent to iGraal or Discord.

</details>

---

<div align="center">
  <sub>Found a bug or have an idea? <a href="https://github.com/ezbg/igraal-watcher/issues">Open an issue</a>.</sub>
</div>
