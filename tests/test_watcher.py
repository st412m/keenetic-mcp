"""Watcher log polling: the 500-line window, gaps, error reset and planning
the next poll from the end of the previous one. No router: the fetch is
replaced.

Run from the repository root: python -m unittest discover -s tests -v
"""

import copy
import os
import re
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import watcher  # noqa: E402
from helpers import _format_log_line  # noqa: E402


def entry(i):
    return {"message": {"level": "Info", "label": "I", "message": "event %d" % i},
            "timestamp": "Oct 27 10:%02d:%02d" % (i // 60 % 60, i % 60), "ident": "ndm", "id": i}


def window(first, last):
    return {"show": {"log": {"log": {str(i): entry(i) for i in range(first, last + 1)},
                             "continued": True}}}


RULES = [{"id": "r", "source": "log", "_re": re.compile("event"), "max_events": 5}]


class WatcherTestCase(unittest.TestCase):

    def setUp(self):
        self.saved = (copy.deepcopy(watcher._stats), copy.deepcopy(watcher._state),
                      dict(watcher._next_run), dict(watcher._sess))
        self.logged = []
        for target, value in (("watcher.syslog", self.logged.append),
                              ("watcher._save_state", lambda: None)):
            p = mock.patch(target, value)
            p.start()
            self.addCleanup(p.stop)

    def tearDown(self):
        stats, state, next_run, sess = self.saved
        for live, saved in ((watcher._stats, stats), (watcher._state, state),
                            (watcher._next_run, next_run), (watcher._sess, sess)):
            live.clear()
            live.update(saved)


class PollLogTests(WatcherTestCase):

    def poll(self, answer):
        asked = []

        def fake_fetch(commands, timeout):
            asked.append((commands, timeout))
            return answer
        with mock.patch("watcher.fetch_rci_post", fake_fetch), \
                mock.patch("watcher.fire") as fire:
            watcher.poll_log(RULES)
        return asked, fire

    def test_reads_a_500_line_window(self):
        asked, _ = self.poll(window(0, 9))
        self.assertEqual(asked, [({"show": {"log": {"max-lines": 500}}}, 20)])

    def test_gap_sends_nothing_counts_and_warns(self):
        watcher._state["log"]["anchor"] = ["0123456789ab"]       # not in the window
        gaps = watcher._stats["log"]["gaps"]
        _, fire = self.poll(window(1000, 1499))
        fire.assert_not_called()
        self.assertEqual(watcher._stats["log"]["gaps"], gaps + 1)
        self.assertIsNotNone(watcher._stats["log"]["last_gap"])
        self.assertTrue(any(m.startswith("WARNING: watcher lost its place") for m in self.logged),
                        self.logged)
        # The tail is the new baseline.
        last = _format_log_line(entry(1499))
        self.assertEqual(watcher._state["log"]["anchor"][-1], watcher._hash(last))

    def test_first_run_is_not_a_gap(self):
        watcher._state["log"].pop("anchor", None)
        gaps = watcher._stats["log"]["gaps"]
        _, fire = self.poll(window(0, 9))
        fire.assert_not_called()
        self.assertEqual(watcher._stats["log"]["gaps"], gaps)

    def test_new_lines_after_the_anchor(self):
        hashes = [watcher._hash(_format_log_line(entry(i))) for i in range(0, 8)]
        watcher._state["log"]["anchor"] = hashes
        _, fire = self.poll(window(0, 10))
        self.assertEqual(watcher._stats["log"]["last_poll_lines"], 3)
        self.assertEqual(fire.call_count, 3)


class ErrorResetTests(WatcherTestCase):

    def test_session_error_cleared_by_a_successful_request(self):
        watcher._sess["last_error"] = "old"
        with mock.patch("watcher._session_post", lambda c, t: "{}"):
            watcher.fetch_rci_post({"show": {"log": {}}})
        self.assertIsNone(watcher._sess["last_error"])
        watcher._sess["last_error"] = "old"
        with mock.patch("watcher._session_get", lambda p, t: "{}"):
            watcher.fetch_rci("show/system")
        self.assertIsNone(watcher._sess["last_error"])

    def test_cycle_error_counted_then_cleared(self):
        watcher._stats["last_error"] = None
        errors = watcher._stats["poll_errors"]

        def boom(arg):
            raise TimeoutError("timed out")
        with mock.patch("watcher._plan", lambda rules: {"log": (10, boom, None)}):
            watcher._next_run.clear()
            watcher.run_cycle([])
        self.assertIn("TimeoutError", watcher._stats["last_error"])
        self.assertIsNotNone(watcher._stats["last_error_at"])
        self.assertEqual(watcher._stats["poll_errors"], errors + 1)

        with mock.patch("watcher._plan", lambda rules: {"log": (10, lambda arg: None, None)}):
            watcher._next_run.clear()
            watcher.run_cycle([])
        self.assertIsNone(watcher._stats["last_error"])
        self.assertEqual(watcher._stats["poll_errors"], errors + 1)

    def test_cycle_with_nothing_due_keeps_the_error(self):
        watcher._stats["last_error"] = "earlier"
        with mock.patch("watcher._plan", lambda rules: {"log": (10, lambda arg: None, None)}):
            watcher._next_run["log"] = float("inf")
            watcher.run_cycle([])
        self.assertEqual(watcher._stats["last_error"], "earlier")


class PlanningTests(WatcherTestCase):

    def test_next_poll_planned_from_the_end(self):
        clock = [1000.0]

        def slow_poll(arg):
            clock[0] += 25                        # longer than the 10 s interval

        with mock.patch("watcher.time.time", lambda: clock[0]), \
                mock.patch("watcher._plan", lambda rules: {"log": (10, slow_poll, None)}):
            watcher._next_run.clear()
            watcher.run_cycle([])
            self.assertEqual(watcher._next_run["log"], 1035.0)
            clock[0] += 1
            watcher.run_cycle([])                 # not due yet: nothing runs
            self.assertEqual(clock[0], 1026.0)

    def test_failed_poll_also_planned_from_the_end(self):
        clock = [0.0]

        def slow_fail(arg):
            clock[0] += 20
            raise TimeoutError("timed out")

        with mock.patch("watcher.time.time", lambda: clock[0]), \
                mock.patch("watcher._plan", lambda rules: {"log": (10, slow_fail, None)}):
            watcher._next_run.clear()
            watcher.run_cycle([])
        self.assertEqual(watcher._next_run["log"], 30.0)


VERSION_DOC = {"release": "0.00.A.0.0-0", "title": "0.0.0", "model": "Test (KN-0000)",
               "hw_id": "KN-0000", "device": "Test"}


def boot_rule(**extra):
    raw = {"id": "boot", "source": "boot", "url": "http://192.0.2.10/hook"}
    raw.update(extra)
    return watcher._norm_rule(raw, {}, 0)


class BootTests(WatcherTestCase):

    def setUp(self):
        super().setUp()
        watcher._state["boot"] = {}
        watcher._stats["boot"] = {"last_boot_seen": None, "checked": False}
        saved = dict(watcher._boot_retries)
        watcher._boot_retries.clear()
        self.addCleanup(lambda: (watcher._boot_retries.clear(),
                                 watcher._boot_retries.update(saved)))

    def fired_for_boot(self, rule_id="boot"):
        return rule_id in watcher._boot_fired(watcher._state["boot"])

    def check(self, uptime, rules=None, marker=None):
        if marker is not None:
            watcher._state["boot"] = marker
        answers = {"show/system": {"uptime": str(uptime)}, "show/version": VERSION_DOC}
        with mock.patch("watcher.fetch_rci", lambda path, timeout=20: answers[path]), \
                mock.patch("watcher.fire") as fire:
            watcher.check_boot(rules if rules is not None else [boot_rule()])
        return fire

    def test_rule_defaults(self):
        rule = boot_rule()
        self.assertEqual(rule["window"], 1800)
        self.assertIsNone(rule["interval"])
        self.assertEqual(boot_rule(window=600)["window"], 600)
        self.assertEqual(watcher._plan([rule]), {})

    def test_unknown_source_names_boot(self):
        with self.assertRaisesRegex(ValueError, r"log\|rci\|boot"):
            watcher._norm_rule({"id": "x", "source": "nope", "url": "http://192.0.2.10/"}, {}, 0)

    def test_no_marker_small_uptime_fires_once(self):
        fire = self.check(95)
        fire.assert_called_once()
        rule, mapping, key = fire.call_args[0]
        self.assertEqual(rule["id"], "boot")
        self.assertEqual(mapping["message"], "Router booted: Test (KN-0000) 0.0.0 (0.00.A.0.0-0), up 95s")
        for field in ("release", "title", "model", "hw_id", "uptime", "boot_time", "mcp_version"):
            self.assertIn(field, mapping)
        self.assertEqual(mapping["hw_id"], "KN-0000")
        self.assertEqual(mapping["event"], "boot")
        self.assertTrue(key.startswith("boot:"))
        self.assertEqual(watcher._state["boot"],
                         {"uptime": 95, "release": "0.00.A.0.0-0", "fired": ["boot"]})
        self.assertTrue(self.fired_for_boot())

    def test_marker_with_smaller_uptime_is_silent(self):
        fire = self.check(400, marker={"uptime": 95, "release": "0.00.A.0.0-0"})
        fire.assert_not_called()
        self.assertEqual(watcher._state["boot"]["uptime"], 400)
        self.assertFalse(self.fired_for_boot())

    def test_marker_with_larger_uptime_is_a_new_boot(self):
        fire = self.check(80, marker={"uptime": 90000, "release": "0.00.A.0.0-0"})
        fire.assert_called_once()
        self.assertEqual(watcher._state["boot"]["uptime"], 80)

    def test_uptime_beyond_window_is_silent_and_stores_the_marker(self):
        fire = self.check(1800)
        fire.assert_not_called()
        self.assertEqual(watcher._state["boot"],
                         {"uptime": 1800, "release": "0.00.A.0.0-0", "fired": []})

    def test_second_start_in_the_same_boot_is_silent(self):
        self.check(95).assert_called_once()
        self.check(200).assert_not_called()

    def test_fired_survives_a_restart_in_the_same_boot(self):
        import json
        rule = boot_rule()
        self.check(95, rules=[rule])
        watcher._stats["rules"].clear()            # a new server process
        watcher._stats["boot"] = {"last_boot_seen": None, "checked": False}
        self.check(300, rules=[rule]).assert_not_called()
        self.assertEqual(watcher._state["boot"]["fired"], ["boot"])
        with mock.patch("watcher.load_rules", lambda force=False: ([rule], False)):
            entry = json.loads(watcher.tool_get_watch_status({}))["rules"][0]
        self.assertTrue(entry["fired_for_boot"])

    def test_new_boot_resets_fired(self):
        self.check(50, rules=[boot_rule(window=10)],
                   marker={"uptime": 9000, "release": "x", "fired": ["boot"]})
        self.assertEqual(watcher._state["boot"]["fired"], [])

    def test_old_marker_without_fired(self):
        fire = self.check(400, marker={"uptime": 95, "release": "0.00.A.0.0-0"})
        fire.assert_not_called()
        self.assertEqual(watcher._state["boot"]["fired"], [])
        for bad in (None, "boot", 5, {"boot": 1}):
            self.assertEqual(watcher._boot_fired({"uptime": 1, "fired": bad}), [])

    def test_window_is_per_rule(self):
        rules = [boot_rule(), boot_rule(id="short", window=60)]
        fire = self.check(95, rules=rules)
        self.assertEqual([c[0][0]["id"] for c in fire.call_args_list], ["boot"])

    def test_disabled_rule_does_not_fire_but_marker_is_stored(self):
        fire = self.check(95, rules=[boot_rule(enabled=False)])
        fire.assert_not_called()
        self.assertEqual(watcher._state["boot"]["uptime"], 95)

    def test_no_boot_rules_still_store_the_marker(self):
        self.check(95, rules=[])
        self.assertEqual(watcher._state["boot"]["uptime"], 95)
        self.assertTrue(watcher._stats["boot"]["checked"])

    def test_failed_read_stores_nothing_and_is_retried(self):
        def boom(path, timeout=20):
            raise TimeoutError("timed out")
        with mock.patch("watcher.fetch_rci", boom):
            self.assertFalse(watcher.try_boot_check([boot_rule()]))
        self.assertEqual(watcher._state["boot"], {})
        self.assertFalse(watcher._stats["boot"]["checked"])
        self.assertIn("boot", watcher._stats["last_error"])
        self.assertTrue(any(m.startswith("WARNING: watcher boot check failed") for m in self.logged))

    def test_status_of_a_boot_rule(self):
        import json
        rule = boot_rule()
        self.check(95, rules=[rule])
        with mock.patch("watcher.load_rules", lambda force=False: ([rule], False)):
            status = json.loads(watcher.tool_get_watch_status({}))
        entry = status["rules"][0]
        self.assertEqual(entry["source"], "boot")
        self.assertTrue(entry["fired_for_boot"])
        self.assertEqual(entry["last_boot_seen"], watcher._stats["boot"]["last_boot_seen"])
        self.assertIsNone(entry["next_poll_in"])
        self.assertEqual(entry["window"], 1800)
        self.assertFalse(entry["retry_pending"])
        self.assertEqual(entry["attempts"], 1)

    def test_status_before_any_check(self):
        import json
        rule = boot_rule()
        with mock.patch("watcher.load_rules", lambda force=False: ([rule], False)):
            entry = json.loads(watcher.tool_get_watch_status({}))["rules"][0]
        self.assertFalse(entry["fired_for_boot"])
        self.assertIsNone(entry["last_boot_seen"])

    def test_test_watch_rule_renders_a_boot_rule(self):
        import json
        rule = boot_rule()
        with mock.patch("watcher.load_rules", lambda force=False: ([rule], False)):
            out = json.loads(watcher.tool_test_watch_rule({"rule_id": "boot"}))
        self.assertEqual(out["message"],
                         "Router booted: watcher test 0.0.0 (0.00.A.0.0-0), up 60s")
        self.assertTrue(out["dry_run"])
        self.assertNotIn("sent", out)


class BootRetryTests(WatcherTestCase):
    """Real fire(), with send() and the clock injected."""

    def setUp(self):
        super().setUp()
        watcher._state["boot"] = {}
        watcher._state["cooldown"] = {}
        watcher._stats["boot"] = {"last_boot_seen": None, "checked": False}
        watcher._stats["rules"].clear()
        saved = dict(watcher._boot_retries)
        watcher._boot_retries.clear()
        self.addCleanup(lambda: (watcher._boot_retries.clear(),
                                 watcher._boot_retries.update(saved)))
        self.clock = [1_000_000.0]
        p = mock.patch("watcher.time.time", lambda: self.clock[0])
        p.start()
        self.addCleanup(p.stop)
        self.rule = boot_rule(cooldown=3600)
        self.results = []
        self.sent = []

        def fake_send(rule, mapping):
            self.sent.append(self.clock[0])
            ok = self.results.pop(0) if self.results else False
            return ok, "HTTP 200" if ok else "URLError: unreachable"
        p = mock.patch("watcher.send", fake_send)
        p.start()
        self.addCleanup(p.stop)

    def boot(self):
        answers = {"show/system": {"uptime": "40"}, "show/version": VERSION_DOC}
        with mock.patch("watcher.fetch_rci", lambda path, timeout=20: answers[path]):
            watcher.check_boot([self.rule])

    def tick(self, seconds):
        """Advance the clock second by second, as the watcher loop does."""
        for _ in range(int(seconds)):
            self.clock[0] += 1
            if watcher._boot_retries:
                watcher.retry_boot_deliveries([self.rule])

    def stats(self):
        return watcher._stats["rules"]["boot"]

    def test_fail_fail_success(self):
        self.results = [False, False, True]
        self.boot()
        self.assertIn("boot", watcher._boot_retries)
        self.tick(200)
        self.assertEqual(len(self.sent), 3)
        self.assertEqual([t - self.sent[0] for t in self.sent], [0, 60, 120])
        self.assertEqual(self.stats()["sent"], 1)
        self.assertEqual(self.stats()["failed"], 2)
        self.assertEqual(self.stats()["matches"], 1)
        self.assertEqual(self.stats()["boot_attempts"], 3)
        self.assertNotIn("boot", watcher._boot_retries)
        self.assertFalse(any("giving up" in m for m in self.logged))

    def test_always_failing_stops_after_the_window(self):
        self.boot()
        self.tick(watcher.BOOT_RETRY_WINDOW + 300)
        self.assertEqual(len(self.sent), watcher.BOOT_RETRY_WINDOW // watcher.BOOT_RETRY_INTERVAL + 1)
        self.assertLessEqual(self.sent[-1] - self.sent[0], watcher.BOOT_RETRY_WINDOW)
        self.assertNotIn("boot", watcher._boot_retries)
        final = [m for m in self.logged if "giving up" in m]
        self.assertEqual(len(final), 1, final)
        self.assertTrue(final[0].startswith("WARNING:"))
        failed_lines = [m for m in self.logged if "delivery failed" in m]
        self.assertEqual(len(failed_lines), len(self.sent))

    def test_success_first_time_no_retry(self):
        self.results = [True]
        self.boot()
        self.tick(300)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.stats()["sent"], 1)
        self.assertEqual(watcher._boot_retries, {})

    def test_status_while_a_retry_is_pending(self):
        import json
        self.boot()
        with mock.patch("watcher.load_rules", lambda force=False: ([self.rule], False)):
            entry = json.loads(watcher.tool_get_watch_status({}))["rules"][0]
        self.assertTrue(entry["retry_pending"])
        self.assertEqual(entry["attempts"], 1)
        self.assertTrue(entry["fired_for_boot"])

    def test_retry_dropped_when_the_rule_is_gone(self):
        self.boot()
        self.clock[0] += 120
        watcher.retry_boot_deliveries([])
        self.assertEqual(watcher._boot_retries, {})
        self.assertEqual(len(self.sent), 1)


class StateFileTests(unittest.TestCase):

    def setUp(self):
        import tempfile
        self.saved = copy.deepcopy(watcher._state)
        self.addCleanup(lambda: (watcher._state.clear(), watcher._state.update(self.saved)))
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = os.path.join(tmp.name, "watch.json")
        p = mock.patch.dict(os.environ, {"MCP_WATCH_STATE": self.path})
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch("watcher.syslog", lambda *a: None)
        p.start()
        self.addCleanup(p.stop)
        watcher._state.update({"log": {}, "rci": {}, "cooldown": {}, "boot": {}})

    def test_existing_keys_load_unchanged(self):
        import json
        old = {"log": {"anchor": ["0123456789ab"]}, "rci": {"unknown_device": {"k": "h"}},
               "cooldown": {"r|*": 1700000000.0}}
        with open(self.path, "w") as f:
            json.dump(old, f)
        watcher._load_state()
        for section, value in old.items():
            self.assertEqual(watcher._state[section], value)
        self.assertEqual(watcher._state["boot"], {})

    def test_example_rules_file_loads(self):
        import json
        path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                            "watch_rules.example.json")
        with open(path, encoding="utf-8") as f:
            doc = json.load(f)
        rules = [watcher._norm_rule(raw, doc["defaults"], i) for i, raw in enumerate(doc["rules"])]
        boot = [r for r in rules if r["source"] == "boot"]
        self.assertEqual(len(boot), 1)
        self.assertTrue(boot[0]["enabled"])
        self.assertEqual(boot[0]["window"], 1800)

    def test_marker_round_trip(self):
        watcher._state["boot"] = {"uptime": 95, "release": "0.00.A.0.0-0"}
        watcher._save_state()
        watcher._state["boot"] = {}
        watcher._load_state()
        self.assertEqual(watcher._state["boot"], {"uptime": 95, "release": "0.00.A.0.0-0"})


class StatusTests(WatcherTestCase):

    def test_status_carries_log_block_and_error_counters(self):
        import json
        status = json.loads(watcher.tool_get_watch_status({}))
        self.assertEqual(set(status["log"]), {"window", "gaps", "last_gap", "last_poll_lines"})
        self.assertEqual(status["log"]["window"], 500)
        self.assertIn("poll_errors", status)
        self.assertIn("last_error_at", status)


if __name__ == "__main__":
    unittest.main()
