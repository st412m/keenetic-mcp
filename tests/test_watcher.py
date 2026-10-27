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
