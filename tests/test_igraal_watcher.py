import contextlib
import email.message
import importlib.util
import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).resolve().parents[1] / "igraal-watcher.py"
WEBHOOK = "https://discord.com/api/webhooks/123/abc-DEF_1"


def load_module():
    spec = importlib.util.spec_from_file_location("igraal_watcher", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def http_error(code, headers=None, body=b""):
    message = email.message.Message()
    for key, value in (headers or {}).items():
        message[key] = value
    return urllib.error.HTTPError("https://example.test", code, "error", message, io.BytesIO(body))


class WatcherTest(unittest.TestCase):
    def setUp(self):
        self.w = load_module()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.w.CONFIG_FILE = Path(folder.name, "config.json")
        self.w.SEEN_FILE = Path(folder.name, "seen.json")
        self.w.BACKOFF_BASE = 0.001
        self.offers = {}         # idPool -> value, None (no cashback) or Exception
        self.sent = []           # payloads accepted by Discord
        self.discord_errors = []  # raised before accepting messages
        self.list_error = None
        self.output = io.StringIO()
        patcher = mock.patch.object(self.w, "http_post_json", self.fake_post)
        patcher.start()
        self.addCleanup(patcher.stop)
        # Tests with real settings must not depend on the shell that runs them.
        env = {k: v for k, v in os.environ.items() if not k.startswith("IGRAAL_")}
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def fake_post(self, url, payload, headers=None):
        if "discord.com" in url:
            if self.discord_errors:
                raise self.discord_errors.pop(0)
            self.sent.append(payload)
            return 204, ""
        variables = payload["variables"]
        if "input" in variables:
            if self.list_error:
                raise self.list_error
            data = [{"retailer": {"idPool": i, "name": f"Shop {i}"}} for i in self.offers]
            return 200, json.dumps({"data": {"retailersByFilter": {"retailers": {"data": data}}}})
        pool = variables["criteria"]["idPool"]
        value = self.offers[pool]
        if isinstance(value, Exception):
            raise value
        cashback = None if value is None else {"maxCommission": {"type": "PERCENTAGE", "value": value}}
        return 200, json.dumps({"data": {"activeCashbackWithMaxCommission": {"data": {"retailer": {
            "idPool": pool, "name": f"Shop {pool}", "activeCashback": {"data": cashback},
            "landingPage": None}}}}})

    def save_config(self, **extra):
        self.w.CONFIG_FILE.write_text(json.dumps(dict(discord_webhook=WEBHOOK, **extra)), encoding="utf-8")

    def main(self, *args):
        with contextlib.redirect_stdout(self.output):
            return self.w.main(list(args))

    def alerts(self):
        return [p for p in self.sent if "content" in p]

    def test_offer_is_announced_once_then_again_after_it_ended(self):
        self.save_config(ping_id=42)
        self.offers = {1: 100, 2: 5}  # integer IDs, strings once stored in JSON
        self.assertEqual(self.main(), 0)
        self.assertEqual(self.main(), 0)
        self.assertEqual(len(self.alerts()), 1)
        self.assertEqual(self.alerts()[0]["content"], "<@&42>")
        self.assertEqual(self.alerts()[0]["allowed_mentions"], {"parse": [], "roles": ["42"]})
        self.offers[1] = None
        self.main()
        self.offers[1] = 100
        self.main()
        self.assertEqual(len(self.alerts()), 2)

    def test_network_failure_does_not_forget_an_offer(self):
        self.save_config()
        self.offers = {1: 100, 2: 5}
        self.main()
        self.offers[1] = http_error(403)
        self.assertEqual(self.main(), 1)
        self.offers[1] = 100
        self.main()
        self.assertEqual(len(self.alerts()), 1)

    def test_refused_alert_is_retried_on_the_next_run(self):
        self.save_config()
        self.w.SEEN_FILE.write_text("{}", encoding="utf-8")
        self.offers = {1: 100}
        with contextlib.redirect_stdout(self.output):
            self.w.CONFIG["discord_webhook"] = WEBHOOK
            self.discord_errors = [http_error(400, body=b"bad")]
            hit = {"idPool": 1, "name": "Shop", "value": 100.0, "url": ""}
            self.assertEqual(self.w.announce_hits([hit], set(), [hit], {}), 1)
        self.assertEqual(self.w.load_seen(), {})
        self.main()
        self.assertEqual(len(self.alerts()), 1)

    def test_discord_failure_gives_a_non_zero_exit_code(self):
        self.save_config()
        self.offers = {1: 5}
        self.discord_errors = [http_error(404)]
        self.assertEqual(self.main(), 1)

    def test_discord_429_is_retried(self):
        self.save_config()
        self.offers = {1: 5}
        self.discord_errors = [http_error(429, {"Retry-After": "0.01"}), http_error(502)]
        self.assertEqual(self.main(), 0)
        self.assertEqual(len(self.sent), 1)

    def test_retry_after_is_honoured_and_capped(self):
        self.assertEqual(self.w.retry_delay(http_error(429, {"Retry-After": "7"}), 0), 7)
        self.assertEqual(self.w.retry_delay(http_error(429, {"Retry-After": "9999"}), 0), self.w.MAX_WAIT)
        self.assertLess(self.w.retry_delay(http_error(429, {"Retry-After": "soon"}), 0), 2)

    def test_rate_limit_spaces_out_parallel_requests(self):
        self.w.MIN_DELAY_BETWEEN_REQUESTS = 0.02
        times = []
        def worker():
            for _ in range(3):
                self.w.rate_limit()
                times.append(self.w.time.monotonic())
        threads = [threading.Thread(target=worker) for _ in range(4)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertGreaterEqual(max(times) - min(times), 0.02 * 11 * 0.95)

    def test_failed_scans(self):
        self.save_config()
        self.offers = {1: 5}
        self.list_error = http_error(403)
        self.assertEqual(self.main(), 1)
        self.list_error = None
        self.offers = {1: 5, 2: http_error(403)}
        self.assertEqual(self.main(), 1)
        self.assertIn("1 of 2 retailers", json.dumps(self.sent[-1]))

    def test_null_payload_does_not_crash(self):
        with mock.patch.object(self.w, "http_post_json", return_value=(200, '{"data": {"retailersByFilter": null}}')):
            with contextlib.redirect_stdout(self.output):
                self.assertEqual(self.w.fetch_all_retailers()[0], [])

    def test_messages_stay_within_discord_limits(self):
        items = [{"idPool": i, "name": "N" * 500, "value": 100.0, "url": ""} for i in range(10)]
        embed = self.w.build_summary(9999, 9999, 999, items, items, items, "w" * 2000)["embeds"][0]
        for field in embed["fields"]:
            self.assertLessEqual(len(field["value"]), 1024)
            self.assertLessEqual(len(field["name"]), 256)
        total = len(embed["title"]) + len(embed["description"]) + len(embed["footer"]["text"])
        self.assertLessEqual(total + sum(len(f["name"]) + len(f["value"]) for f in embed["fields"]), 6000)
        alert = self.w.build_alert(items[0])
        self.assertLessEqual(len(alert["embeds"][0]["title"]), 256)
        self.assertNotIn("components", alert)
        self.assertNotIn("url", alert["embeds"][0])

    def test_dry_run_needs_no_config_and_sends_nothing(self):
        self.offers = {1: 100}
        self.assertEqual(self.main("--dry-run", "--test"), 0)
        self.assertEqual(self.sent, [])
        self.assertFalse(self.w.SEEN_FILE.exists())

    def test_invalid_settings(self):
        for content in ("", "{", "[]", '{"discord_webhook": "https://evil.example/x"}',
                        json.dumps({"discord_webhook": WEBHOOK, "ping_id": "@everyone"})):
            self.w.CONFIG_FILE.write_text(content, encoding="utf-8")
            self.assertEqual(self.main(), 2, content)
            self.assertEqual(self.w.CONFIG_FILE.read_text(encoding="utf-8"), content)

    def test_environment_replaces_config_file(self):
        self.save_config(ping_id=42)
        self.offers = {1: 100}
        os.environ.update(IGRAAL_WEBHOOK=WEBHOOK + "x", IGRAAL_PING_ID="7", IGRAAL_PING_TYPE="user")
        self.assertEqual(self.main(), 0)
        self.assertEqual(self.w.CONFIG["discord_webhook"], WEBHOOK + "x")
        self.assertEqual(self.alerts()[0]["content"], "<@7>")
        del os.environ["IGRAAL_PING_ID"], os.environ["IGRAAL_PING_TYPE"]
        self.assertEqual(self.w.load_config()["ping_id"], "")
        for name, value in (("IGRAAL_WEBHOOK", "https://evil.example"), ("IGRAAL_PING_TYPE", "all")):
            with mock.patch.dict(os.environ, {name: value}):
                self.assertEqual(self.main(), 2)
        self.assertIn("IGRAAL_* environment", self.output.getvalue())

    def test_threshold_and_top(self):
        self.save_config()
        self.offers = {1: 85, 2: 79, 3: 5}
        self.assertEqual(self.main("--threshold", "80", "--top", "2"), 0)
        self.assertIn("80% offer", json.dumps(self.alerts()))
        self.assertEqual(len(self.alerts()), 1)
        self.assertIn("Top 2 cashbacks", json.dumps(self.sent))

    def test_option_bounds(self):
        bad = [("--workers", v) for v in ("0", "5", "1.5", "x")]
        bad += [("--delay", v) for v in ("0", "0.14", "-1", "nan", "inf")]
        bad += [("--threshold", v) for v in ("0", "-5", "nan", "1e9")]
        bad += [("--top", v) for v in ("0", "26")]
        bad += [("--loop", v) for v in ("0", "0.5", "-1", "nan", "inf")]
        for option in bad:
            with self.subTest(option), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as raised:
                    self.w.parse_args([f"{option[0]}={option[1]}"])
                self.assertEqual(raised.exception.code, 2)
        args = self.w.parse_args(["--workers", "4", "--delay", "0.15", "--loop", "1"])
        self.assertEqual((args.workers, args.delay, args.loop), (4, 0.15, 1))

    def test_loop_announces_once_survives_a_crash_and_stops(self):
        self.save_config()
        self.offers = {1: 100}
        waits = []
        real_fetch = self.w.fetch_all_retailers

        def fake_sleep(seconds):
            waits.append(seconds)
            if len(waits) == 3:
                raise KeyboardInterrupt

        def crash(test_mode):
            if len(waits) == 1:
                raise RuntimeError("boom")
            return real_fetch(test_mode)

        with mock.patch.object(self.w, "fetch_all_retailers", crash), \
                mock.patch.object(self.w.time, "sleep", fake_sleep):
            self.assertEqual(self.main("--loop", "6"), 130)
        self.assertEqual(len(self.alerts()), 1)
        self.assertIn("Scan failed: RuntimeError: boom", self.output.getvalue())
        self.assertTrue(all(21590 < w <= 21600 for w in waits), waits)

    def test_long_lists_say_what_is_missing(self):
        text = self.w.join_lines(["x" * 100] * 25)
        self.assertLessEqual(len(text), 1024)
        self.assertTrue(text.endswith(f"... and {25 - text.count('x' * 100)} more"))

    def test_setup_saves_the_answers(self):
        with mock.patch("builtins.input", side_effect=[WEBHOOK, "42", "user"]):
            self.assertEqual(self.main("--setup"), 0)
        self.assertEqual(self.w.load_config(),
                         {"discord_webhook": WEBHOOK, "ping_id": "42", "ping_type": "user"})

    def test_unreadable_seen_file(self):
        self.w.SEEN_FILE.write_text("{", encoding="utf-8")
        with contextlib.redirect_stdout(self.output):
            self.assertEqual(self.w.load_seen(), {})


class ScheduledRunTest(unittest.TestCase):
    def test_no_console_and_no_config_exits_at_once(self):
        with tempfile.TemporaryDirectory() as folder:
            copy = Path(folder, "igraal-watcher.py")
            copy.write_bytes(SCRIPT.read_bytes())
            result = subprocess.run([sys.executable, str(copy)], stdin=subprocess.DEVNULL,
                                    capture_output=True, text=True, timeout=20, cwd=tempfile.gettempdir(),
                                    env={k: v for k, v in os.environ.items() if not k.startswith("IGRAAL_")})
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("--setup", result.stdout)

    @unittest.skipIf(os.name == "nt", "POSIX signals")
    def test_ctrl_c_during_a_scan_and_between_two(self):
        for slow in (True, False):
            code = (
                "import importlib.util, sys, time\n"
                f"spec = importlib.util.spec_from_file_location('w', {str(SCRIPT)!r})\n"
                "w = importlib.util.module_from_spec(spec); spec.loader.exec_module(w)\n"
                "w.fetch_all_retailers = lambda t: ([{'idPool': i} for i in range(500)], True)\n"
                "w.http_post_json = lambda *a, **k: (200, '{\"data\": {\"x\": 1}}')\n"
                + ("" if slow else "w.run = lambda **k: 0\n") +
                "print('ready', flush=True)\n"
                "sys.exit(w.main(['--loop', '1', '--dry-run']))\n"
            )
            process = subprocess.Popen([sys.executable, "-B", "-c", code], stdout=subprocess.PIPE,
                                       stderr=subprocess.PIPE, text=True)
            process.stdout.readline()
            time.sleep(1)
            process.send_signal(signal.SIGINT)
            out, err = process.communicate(timeout=10)
            self.assertEqual((process.returncode, err), (130, ""), out)
            self.assertIn("Stopped.", out)

    def test_pythonw_and_legacy_console(self):
        code = (
            "import importlib.util, sys\n"
            f"spec = importlib.util.spec_from_file_location('w', {str(SCRIPT)!r})\n"
            "w = importlib.util.module_from_spec(spec); spec.loader.exec_module(w)\n"
            "w.http_post_json = lambda *a, **k: (200, '{}')\n"
            "w.fetch_all_retailers = lambda t: ([{'idPool': 1}], True)\n"
            "offer = {'idPool': 1, 'name': '\\u4e2d', 'value': 100.0, 'type': 'PERCENTAGE', 'url': ''}\n"
            "w.fetch_cashback = lambda r: offer\n"
            "if 'none' in sys.argv: sys.stdin = sys.stdout = sys.stderr = None\n"
            "sys.exit(w.main(['--dry-run']))\n"
        )
        for args, env in ((["none"], {}), ([], {"PYTHONIOENCODING": "cp1252"})):
            result = subprocess.run([sys.executable, "-B", "-c", code, *args], capture_output=True,
                                    timeout=20, env={"PATH": "", **env})
            self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
