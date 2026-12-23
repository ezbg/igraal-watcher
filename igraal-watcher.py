#!/usr/bin/env python3
"""
iGraal Cashback Watcher — zero-dependency version.

Only uses Python's standard library. No pip install needed.

Setup:
  1. Run: python igraal-watcher.py
  2. On first launch, paste your Discord webhook when prompted
  3. That's it! The webhook is saved in config.json (gitignored)

Without a console (cron, NAS, Docker): set IGRAAL_WEBHOOK, and optionally
IGRAAL_PING_ID and IGRAAL_PING_TYPE, instead of using config.json.

Run with --help for the options.
"""

import argparse
import http.client
import json
import math
import os
import re
import sys
import threading
import time
import urllib.request
import urllib.error
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

# ============================================================
# FILES
# ============================================================
# Next to the script, whatever folder a scheduler starts it from.
BASE_DIR = Path(__file__).resolve().parent
CONFIG_FILE = BASE_DIR / "config.json"
SEEN_FILE = BASE_DIR / "seen.json"

# Exit codes, so that a scheduler can tell a failed run from a good one.
EXIT_OK = 0
EXIT_FAILURE = 1
EXIT_CONFIG = 2
EXIT_INTERRUPTED = 130

# ============================================================
# GENERAL CONFIG
# ============================================================
THRESHOLD = 100
TOP_SIZE = 10

# Number of retailers scanned with --test
TEST_LIMIT = 50

# Above this share of failed cashback requests, the scan counts as failed.
MAX_ERROR_RATE = 0.2

# Performance: 1 (safe), 2 (moderate), 4 (fast)
MAX_WORKERS = 4
MIN_DELAY_BETWEEN_REQUESTS = 0.15
# The command line cannot go faster than the "Fast" profile of the README.
FASTEST_WORKERS = 4
FASTEST_DELAY = 0.15
MIN_LOOP_HOURS = 1
REQUEST_TIMEOUT = 20
MAX_RETRIES = 4
BACKOFF_BASE = 2.0
MAX_WAIT = 120.0

# Discord limits
EMBED_TITLE_LIMIT = 256
FIELD_VALUE_LIMIT = 1024
NAME_LIMIT = 80  # keeps a full top 10 under FIELD_VALUE_LIMIT

# ============================================================
# API CONFIG
# ============================================================
GRAPHQL_URL = "https://graphql-router-public-euc1.foundation.gsg.direct/"
BASE_URL = "https://fr.igraal.com"
ID_CLIENT = "a444a51901d85f3d9eb84ada70cef7f3"
COUNTRY = "fr"
RETAILER_PAGE_SIZE = 100
MAX_RETAILER_PAGES = 50

HEADERS = {
    "Content-Type": "application/json",
    "Accept": "application/json",
    "apollographql-client-name": "browser-extension",
    "Origin": BASE_URL,
    "Referer": f"{BASE_URL}/",
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0.0.0 Safari/537.36"
    ),
}

QUERY_RETAILERS = """
query RetailersByFilter($input: SearchRetailersInput) {
  retailersByFilter(input: $input) {
    retailers {
      data {
        retailer { country merchantUrl name idPool }
      }
    }
  }
}
"""

QUERY_CASHBACK = """
query ActiveCashbackWithMaxCommission($criteria: CashbackRetailerPoolIdInput) {
  activeCashbackWithMaxCommission(criteria: $criteria) {
    data {
      retailer {
        name
        idPool
        activeCashback {
          data {
            maxCommission { type value }
            offers { cashbackDisplayText outgoingAmount { type value } }
          }
        }
        landingPage { url }
      }
    }
  }
}
"""


# ============================================================
# CONFIG MANAGEMENT
# ============================================================

WEBHOOK_PATTERN = re.compile(
    r"https://(?:(?:ptb|canary)\.)?discord(?:app)?\.com/api/(?:v\d+/)?webhooks/\d+/[\w-]+/?(?:\?[\w=&]+)?"
)


class ConfigError(Exception):
    """The settings are missing or unusable."""


def write_json(path, data):
    """Write through a temporary file: an interrupted run never leaves half a file."""
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(str(tmp), str(path))


def check_config(cfg):
    if not isinstance(cfg, dict) or not cfg.get("discord_webhook"):
        raise ConfigError("discord_webhook is missing")
    webhook = str(cfg["discord_webhook"]).strip()
    if not WEBHOOK_PATTERN.fullmatch(webhook):
        raise ConfigError("discord_webhook is not a Discord webhook URL "
                          "(https://discord.com/api/webhooks/...)")
    ping_id = str(cfg.get("ping_id") or "").strip()
    if ping_id and not ping_id.isdigit():
        raise ConfigError("ping_id must be a numeric Discord ID")
    ping_type = str(cfg.get("ping_type") or "role").strip()
    if ping_type not in ("role", "user"):
        raise ConfigError('ping_type must be "role" or "user"')
    return {"discord_webhook": webhook, "ping_id": ping_id, "ping_type": ping_type}


def load_config():
    """Return the settings, or None when there are none yet.

    IGRAAL_WEBHOOK replaces config.json as a whole: mixing the two would ping
    the role of one server in the webhook of another.
    """
    webhook = os.environ.get("IGRAAL_WEBHOOK", "").strip()
    if webhook:
        try:
            return check_config({
                "discord_webhook": webhook,
                "ping_id": os.environ.get("IGRAAL_PING_ID"),
                "ping_type": os.environ.get("IGRAAL_PING_TYPE"),
            })
        except ConfigError as e:
            raise ConfigError(f"IGRAAL_* environment variables: {e}")

    try:
        raw = CONFIG_FILE.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError) as e:
        raise ConfigError(f"config.json cannot be read: {e}")
    try:
        return check_config(json.loads(raw))
    except ValueError as e:
        raise ConfigError(f"config.json is not valid JSON: {e}")
    except ConfigError as e:
        raise ConfigError(f"config.json: {e}")


def is_interactive():
    # sys.stdin is None under pythonw.exe.
    return sys.stdin is not None and sys.stdin.isatty()


def create_config():
    """Ask for the settings on the console and save them."""
    print("=" * 60)
    print("  Setup")
    print("=" * 60)
    print()
    print("Please paste your Discord webhook URL.")
    print("(Server Settings -> Integrations -> Webhooks -> New Webhook)")
    print()
    webhook = input("Webhook URL: ").strip()
    check_config({"discord_webhook": webhook})

    print()
    print("Optional: role or user ID to ping on 100% alerts.")
    print("(Leave empty to disable ping)")
    ping_id = input("Ping ID (optional): ").strip()
    ping_type = "role"
    if ping_id:
        answer = input("Is it a role or a user? [role/user] (role): ").strip().lower()
        ping_type = answer or "role"

    cfg = check_config({
        "discord_webhook": webhook,
        "ping_id": ping_id,
        "ping_type": ping_type,
    })
    write_json(CONFIG_FILE, cfg)
    print()
    print("Saved to config.json (this file is gitignored).")
    print("=" * 60)
    print()
    return cfg


# Filled by main()
CONFIG = {"discord_webhook": "", "ping_id": "", "ping_type": "role"}


# ============================================================
# RATE LIMITER
# ============================================================
_rate_lock = threading.Lock()
_next_request_time = 0.0
_stop = threading.Event()


def rate_limit():
    """Space out the requests of all the workers."""
    global _next_request_time
    while not _stop.is_set():
        with _rate_lock:
            now = time.monotonic()
            wait = _next_request_time - now
            if wait <= 0:
                _next_request_time = now + MIN_DELAY_BETWEEN_REQUESTS
                return
        _stop.wait(min(wait, 1.0))


def pause_all(seconds):
    """Hold back every worker, not only the one that was told to slow down."""
    global _next_request_time
    with _rate_lock:
        _next_request_time = max(_next_request_time, time.monotonic() + seconds)


# ============================================================
# HELPERS
# ============================================================

def get_ping():
    if not CONFIG["ping_id"]:
        return ""
    prefix = "@&" if CONFIG["ping_type"] == "role" else "@"
    return f"<{prefix}{CONFIG['ping_id']}>"


def allowed_mentions():
    """Only the configured ID may be pinged, whatever a retailer is called."""
    if not CONFIG["ping_id"]:
        return {"parse": []}
    key = "roles" if CONFIG["ping_type"] == "role" else "users"
    return {"parse": [], key: [CONFIG["ping_id"]]}


def webhook_url():
    base = CONFIG["discord_webhook"].rstrip("/")
    sep = "&" if "?" in base else "?"
    return f"{base}{sep}with_components=true"


def shorten(text, limit):
    text = str(text or "?")
    return text if len(text) <= limit else text[:limit - 3] + "..."


def format_duration(seconds):
    if seconds < 60:
        return f"{seconds:.1f}s"
    return f"{int(seconds // 60)}m{int(seconds % 60):02d}s"


def render_bar(done, total, label="", width=28):
    if sys.stdout is None or not sys.stdout.isatty():
        if done == total:
            print(f"  {done}/{total}  {label}")
        return
    ratio = done / total if total else 0
    filled = int(width * ratio)
    bar = "█" * filled + "░" * (width - filled)
    pct = int(ratio * 100)
    sys.stdout.write("\r" + " " * 140 + "\r")
    sys.stdout.write(f"  [{bar}]  {done:>4}/{total}  {pct:>3}%  {label}")
    sys.stdout.flush()


# ============================================================
# HTTP (stdlib only)
# ============================================================

def http_post_json(url, payload, headers=None):
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers or HEADERS,
                                 method="POST")
    with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as resp:
        return resp.status, resp.read().decode("utf-8")


def retry_delay(error, attempt):
    """Seconds to wait after an HTTP error: Retry-After if given, else backoff."""
    delay = BACKOFF_BASE ** attempt
    try:
        delay = max(delay, float(error.headers.get("Retry-After")))
    except (AttributeError, TypeError, ValueError):
        pass
    return min(delay, MAX_WAIT)


def gql_request(query, variables):
    last_err = None
    payload = {"query": query, "variables": variables}

    for attempt in range(MAX_RETRIES + 1):
        rate_limit()
        if _stop.is_set():
            return None, "interrupted"
        wait = BACKOFF_BASE ** attempt
        try:
            _, body = http_post_json(GRAPHQL_URL, payload)
            data = json.loads(body)
            if not isinstance(data, dict):
                return None, "unexpected response"
            if data.get("errors"):
                first = data["errors"][0] if isinstance(data["errors"], list) else {}
                message = first.get("message") if isinstance(first, dict) else None
                return None, f"GraphQL: {message or '?'}"
            return data.get("data"), None

        except urllib.error.HTTPError as e:
            last_err = f"HTTP {e.code}"
            if e.code != 429 and e.code < 500:
                return None, last_err
            wait = retry_delay(e, attempt)
            if e.code == 429:
                print(f"\n  429: all requests paused for {wait:.0f}s", flush=True)
                pause_all(wait)
        except (OSError, http.client.HTTPException, ValueError) as e:
            last_err = str(e) or type(e).__name__

        if attempt < MAX_RETRIES:
            _stop.wait(wait)

    return None, last_err or "failed after retries"


def discord_post(payload):
    payload = dict(payload, allowed_mentions=allowed_mentions())
    headers = {"Content-Type": "application/json",
               "User-Agent": HEADERS["User-Agent"]}
    error = ""
    for attempt in range(MAX_RETRIES + 1):
        try:
            http_post_json(webhook_url(), payload, headers)
            return True
        except urllib.error.HTTPError as e:
            error = f"HTTP {e.code}"
            if e.code != 429 and e.code < 500:
                try:
                    error += f" {e.read(300).decode('utf-8', 'replace')}"
                except OSError:
                    pass
                break
            wait = retry_delay(e, attempt)
        except (OSError, http.client.HTTPException) as e:
            error = str(getattr(e, "reason", e))
            wait = BACKOFF_BASE ** attempt
        if attempt < MAX_RETRIES:
            _stop.wait(wait)
    print(f"  Discord error: {error}")
    return False


# ============================================================
# SEEN STORAGE
# ============================================================

def load_seen():
    """Offers already announced, by retailer ID (always a string, as in JSON)."""
    try:
        seen = json.loads(SEEN_FILE.read_text(encoding="utf-8"))
        if isinstance(seen, dict):
            return seen
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        pass
    print("  seen.json is unreadable, starting over: "
          "current offers will be announced again.")
    return {}


def save_seen(seen):
    write_json(SEEN_FILE, seen)


# ============================================================
# STEP 1: FETCH ALL RETAILERS
# ============================================================

def fetch_all_retailers(test_mode=False):
    """Return (retailers, complete). In test mode, only fetch one page."""
    max_pages = 1 if test_mode else MAX_RETAILER_PAGES
    print(f"  Fetching retailers (size={RETAILER_PAGE_SIZE}, "
          f"max {max_pages} page(s))...")

    all_retailers = {}
    complete = test_mode

    for page in range(1, max_pages + 1):
        variables = {"input": {
            "country": COUNTRY,
            "filter": {"published": True},
            "idClient": ID_CLIENT,
            "page": page,
            "size": RETAILER_PAGE_SIZE,
        }}
        data, err = gql_request(QUERY_RETAILERS, variables)
        if err:
            print(f"\n  Page {page}: {err}")
            complete = False
            break

        by_filter = (data or {}).get("retailersByFilter") or {}
        items = (by_filter.get("retailers") or {}).get("data") or []
        for item in items:
            ret = (item or {}).get("retailer")
            if ret and ret.get("idPool"):
                all_retailers[ret["idPool"]] = ret

        print(f"    Page {page:>2}: {len(items):>3} (total {len(all_retailers)})")

        if len(items) < RETAILER_PAGE_SIZE:
            complete = True
            break

    print(f"  {len(all_retailers)} retailers fetched.")
    return list(all_retailers.values()), complete


# ============================================================
# STEP 2: FETCH CASHBACK PER RETAILER
# ============================================================

class FetchError(Exception):
    """The API did not answer: this says nothing about the offer."""


def fetch_cashback(retailer):
    """Return the best cashback, or None when the retailer has none."""
    variables = {"criteria": {"idClient": ID_CLIENT, "idPool": retailer["idPool"]}}
    data, err = gql_request(QUERY_CASHBACK, variables)
    if err or not data:
        raise FetchError(err or "empty response")

    container = data.get("activeCashbackWithMaxCommission") or {}
    inner = (container.get("data") or {}).get("retailer")
    if not inner:
        return None

    cash_data = (inner.get("activeCashback") or {}).get("data")
    if not cash_data:
        return None

    max_comm = cash_data.get("maxCommission") or {}
    value = max_comm.get("value")
    ctype = max_comm.get("type")
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None

    landing = (inner.get("landingPage") or {}).get("url") or ""
    url = urllib.parse.urljoin(f"{BASE_URL}/", landing) if landing else ""

    return {
        "idPool": retailer["idPool"],
        "name": inner.get("name") or retailer.get("name") or "?",
        "value": value,
        "type": ctype,
        "url": url,
        "merchantUrl": retailer.get("merchantUrl", ""),
    }


def fetch_all_cashbacks(retailers):
    """Return (cashbacks, IDs without cashback, number of failed requests)."""
    total = len(retailers)
    print(f"\n  Fetching cashback for {total} retailers "
          f"({MAX_WORKERS} workers, delay {MIN_DELAY_BETWEEN_REQUESTS}s)...\n")

    results = []
    without = set()
    failed = 0
    done = 0
    last_error = ""
    start = time.time()

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
        futures = {executor.submit(fetch_cashback, r): r for r in retailers}
        try:
            for future in as_completed(futures):
                done += 1
                try:
                    res = future.result()
                    if res:
                        results.append(res)
                    else:
                        without.add(str(futures[future]["idPool"]))
                except Exception as e:
                    failed += 1
                    last_error = str(e) or type(e).__name__

                if done % 25 == 0 and done < total:
                    elapsed = time.time() - start
                    render_bar(done, total,
                               label=(f"{len(results)} OK, {len(without)} without, "
                                      f"{failed} failed, {format_duration(elapsed)}"))
        except BaseException:
            # Ctrl+C: drop the queue instead of finishing the whole scan.
            _stop.set()
            for future in futures:
                future.cancel()
            raise

    elapsed = time.time() - start
    render_bar(done, total, label=f"done in {format_duration(elapsed)}")
    print()
    print(f"  {len(results)} retailers with cashback, {len(without)} without, "
          f"{failed} failed")
    if failed:
        print(f"  Last error: {last_error}")
    return results, without, failed


# ============================================================
# DISCORD MESSAGES
# ============================================================

def build_top_field(items, is_percent=True):
    lines = []
    for i, m in enumerate(items, start=1):
        medal = ["🥇", "🥈", "🥉"][i - 1] if i <= 3 else f"`{i:>2}.`"
        val_str = f"{m['value']:g}%" if is_percent else f"{m['value']:g} EUR"
        lines.append(f"{medal} **{shorten(m['name'], NAME_LIMIT)}** — `{val_str}`")
    return join_lines(lines) if lines else "_None_"


def join_lines(lines):
    """Join whole lines without going over the size Discord accepts for a field."""
    kept, size = [], 0
    for line in lines:
        size += len(line) + 1
        if size > FIELD_VALUE_LIMIT:
            break
        kept.append(line)
    if len(kept) < len(lines):
        while kept and len("\n".join(kept)) + 20 > FIELD_VALUE_LIMIT:
            kept.pop()
        kept.append(f"... and {len(lines) - len(kept)} more")
    return "\n".join(kept)


def build_summary(retailer_count, cashback_count, duration, top_pct, top_fix,
                  hits_100, warning=""):

    fields = [{
        "name": "📊 Scan",
        "value": (
            f"• **{retailer_count}** retailers scanned\n"
            f"• **{cashback_count}** with active cashback\n"
            f"• Duration: **{format_duration(duration)}**"
        ),
        "inline": False,
    }]

    if warning:
        fields.append({
            "name": "⚠️ Incomplete scan",
            "value": shorten(warning, FIELD_VALUE_LIMIT),
            "inline": False,
        })

    if hits_100:
        lines = [f"💯 **{shorten(m['name'], NAME_LIMIT)}** — `{m['value']:g}%`"
                 for m in hits_100]
        fields.append({
            "name": f"🎉 {len(hits_100)} offer(s) at {THRESHOLD:g}%+!",
            "value": join_lines(lines[:10]),
            "inline": False,
        })

    if top_pct:
        fields.append({
            "name": f"🏆 Top {len(top_pct)} cashbacks by %",
            "value": build_top_field(top_pct, True),
            "inline": False,
        })

    if top_fix:
        fields.append({
            "name": f"💰 Top {len(top_fix)} cashbacks by EUR",
            "value": build_top_field(top_fix, False),
            "inline": False,
        })

    embed = {
        "title": "📋 iGraal scan summary",
        "description": f"Scan completed on {time.strftime('%Y-%m-%d at %H:%M:%S')}",
        "color": 0x00C853 if hits_100 else 0x3498DB,
        "fields": fields,
        "footer": {"text": f"iGraal Watcher · threshold {THRESHOLD:g}%"},
    }

    # No ping here: each new offer pings once, in its own message.
    return {"embeds": [embed]}


def build_alert(m):
    embed = {
        "title": shorten(f"💯 {m['value']:g}% CASHBACK  ·  {m['name']}",
                         EMBED_TITLE_LIMIT),
        "color": 0x00C853,
        "description": f"🚨 **{THRESHOLD:g}% offer detected!**",
    }
    payload = {"content": get_ping(), "embeds": [embed]}
    if m["url"]:  # Discord rejects an empty link
        embed["url"] = m["url"]
        payload["components"] = [{
            "type": 1,
            "components": [
                {"type": 2, "style": 5, "label": "View offer", "url": m["url"]},
            ],
        }]
    return payload


def announce_hits(hits, without, cashbacks, seen):
    """Announce the offers not seen yet. Return the number of failed messages.

    An offer is remembered only once Discord accepted its message, and forgotten
    once the API confirms that it ended, so that its return is announced again.
    """
    ended = without | {str(m["idPool"]) for m in cashbacks}
    ended -= {str(m["idPool"]) for m in hits}
    for key in ended & set(seen):
        del seen[key]
    save_seen(seen)

    new_hits = [m for m in hits if str(m["idPool"]) not in seen]
    if not new_hits:
        print(f"\nNo new {THRESHOLD:g}% offer since last run.")
        return 0

    print(f"\n{len(new_hits)} NEW {THRESHOLD:g}% offer(s)!")
    failures = 0
    for m in new_hits:
        if not discord_post(build_alert(m)):
            failures += 1
            print(f"  {m['name']} -> FAILED (will be retried on the next run)")
            continue
        print(f"  {m['name']} -> OK")
        seen[str(m["idPool"])] = {
            "name": m["name"],
            "value": m["value"],
            "detectedAt": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        save_seen(seen)
    return failures


# ============================================================
# MAIN
# ============================================================

def run(test_mode=False, dry_run=False):
    print("=" * 60)
    print("  iGraal Cashback Watcher")
    print("=" * 60)
    print(f"  Workers: {MAX_WORKERS}, delay: {MIN_DELAY_BETWEEN_REQUESTS}s")
    if test_mode:
        print(f"  TEST MODE: {TEST_LIMIT} retailers max")
    if dry_run:
        print("  DRY RUN: nothing is sent to Discord")
    print("=" * 60)

    print("\nSTEP 1/2: Retailers")
    start = time.time()
    retailers, complete = fetch_all_retailers(test_mode)

    if not retailers:
        print("No retailers. Aborting.")
        return EXIT_FAILURE

    if test_mode:
        retailers = retailers[:TEST_LIMIT]
        print(f"  Test mode: {len(retailers)} retailers")

    print("\nSTEP 2/2: Cashback per retailer")
    cashbacks, without, failed = fetch_all_cashbacks(retailers)
    duration = time.time() - start

    if not cashbacks:
        print("No cashback. Aborting.")
        return EXIT_FAILURE

    top_pct = sorted(
        [m for m in cashbacks if m["type"] == "PERCENTAGE" and m["value"] > 0],
        key=lambda x: x["value"], reverse=True)[:TOP_SIZE]
    top_fix = sorted(
        [m for m in cashbacks if m["type"] != "PERCENTAGE" and m["value"] > 0],
        key=lambda x: x["value"], reverse=True)[:TOP_SIZE]
    hits_100 = [m for m in cashbacks
                if m["type"] == "PERCENTAGE" and m["value"] >= THRESHOLD]

    print(f"\n{len(cashbacks)} retailers with cashback")
    print(f"\n🏆 Top {len(top_pct)} by %:")
    for i, m in enumerate(top_pct, start=1):
        print(f"  {i:>2}. {m['name']} — {m['value']:g}%")

    if top_fix:
        print(f"\n💰 Top {len(top_fix)} by EUR:")
        for i, m in enumerate(top_fix, start=1):
            print(f"  {i:>2}. {m['name']} — {m['value']:g} EUR")

    print(f"\n💯 {len(hits_100)} retailer(s) at {THRESHOLD:g}%+:")
    for m in hits_100:
        print(f"  • {m['name']} — {m['value']:g}%")

    problems = []
    if not complete:
        problems.append("The retailer list could not be fetched completely.")
    if failed:
        problems.append(f"{failed} of {len(retailers)} retailers could not be checked.")
    scan_failed = not complete or failed > len(retailers) * MAX_ERROR_RATE

    print()
    if dry_run:
        print("Dry run: no message sent, seen.json unchanged.")
        return EXIT_FAILURE if scan_failed else EXIT_OK

    print("  Sending Discord summary...")
    summary_ok = discord_post(build_summary(
        len(retailers), len(cashbacks), duration,
        top_pct, top_fix, hits_100, " ".join(problems),
    ))
    failures = announce_hits(hits_100, without, cashbacks, load_seen())

    if scan_failed or failures or not summary_ok:
        print("\nDone, with errors (see above).")
        return EXIT_FAILURE
    print("\nDone.")
    return EXIT_OK


def number(kind, low, high):
    """Argument type: a number of this kind between two bounds."""
    def parse(text):
        try:
            value = kind(text)
        except ValueError:
            value = math.nan
        if not low <= value <= high:  # also false for NaN
            raise argparse.ArgumentTypeError(
                f"{text!r} is not a number from {low:g} to {high:g}")
        return value
    return parse


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="iGraal cashback watcher")
    parser.add_argument("--test", action="store_true",
                        help=f"scan only {TEST_LIMIT} retailers")
    parser.add_argument("--dry-run", action="store_true",
                        help="print the results without sending anything to Discord")
    parser.add_argument("--setup", action="store_true",
                        help="ask for the Discord settings again, then exit")
    parser.add_argument("--threshold", type=number(float, 1, 1000), default=THRESHOLD,
                        metavar="PERCENT", help="alert threshold (default: %(default)s)")
    parser.add_argument("--top", type=number(int, 1, 25), default=TOP_SIZE,
                        metavar="N", help="size of the Top lists, 1 to 25 (default: %(default)s)")
    parser.add_argument("--workers", type=number(int, 1, FASTEST_WORKERS), default=MAX_WORKERS,
                        metavar="N", help=f"parallel requests, 1 to {FASTEST_WORKERS} (default: %(default)s)")
    parser.add_argument("--delay", type=number(float, FASTEST_DELAY, 60),
                        default=MIN_DELAY_BETWEEN_REQUESTS, metavar="SECONDS",
                        help=f"delay between requests, at least {FASTEST_DELAY} (default: %(default)s)")
    parser.add_argument("--loop", type=number(float, MIN_LOOP_HOURS, 168), metavar="HOURS",
                        help=f"stay running, one scan every HOURS hours ({MIN_LOOP_HOURS} to 168)")
    return parser.parse_args(argv)


def run_forever(hours, **options):
    """Scan every HOURS hours until Ctrl+C. A failed scan does not end the loop."""
    interval = hours * 3600
    while True:
        start = time.time()
        try:
            run(**options)
        except Exception as e:
            print(f"\nScan failed: {type(e).__name__}: {e}")
        wait = max(0.0, min(interval, start + interval - time.time()))
        print(f"\nNext scan in {format_duration(wait)}. Press Ctrl+C to stop.", flush=True)
        # Not _stop.wait(): on Windows, Ctrl+C does not interrupt it.
        time.sleep(wait)


def main(argv=None):
    global THRESHOLD, TOP_SIZE, MAX_WORKERS, MIN_DELAY_BETWEEN_REQUESTS

    args = parse_args(argv)
    THRESHOLD = args.threshold
    TOP_SIZE = args.top
    MAX_WORKERS = args.workers
    MIN_DELAY_BETWEEN_REQUESTS = args.delay

    # A redirected Windows console cannot encode emojis: replace, do not crash.
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")

    try:
        if args.setup:
            create_config()
            return EXIT_OK
        if not args.dry_run:
            cfg = load_config()
            if cfg is None:
                if not is_interactive():
                    raise ConfigError("no Discord webhook configured")
                cfg = create_config()
            CONFIG.update(cfg)
        options = {"test_mode": args.test, "dry_run": args.dry_run}
        if args.loop:
            run_forever(args.loop, **options)
        return run(**options)
    except (ConfigError, EOFError) as e:
        print(f"\nERROR: {e or 'setup was not completed'}.")
        print("Set IGRAAL_WEBHOOK, or run this once in a terminal: "
              "python igraal-watcher.py --setup")
        return EXIT_CONFIG
    except KeyboardInterrupt:
        print("\nStopped.")
        return EXIT_INTERRUPTED


if __name__ == "__main__":
    sys.exit(main())
