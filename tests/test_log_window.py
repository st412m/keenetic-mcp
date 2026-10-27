"""Reading the router log as a window of the last lines (show log max-lines):
get_log, get_log_by_device, get_extender_log. No router: rci is replaced.

Run from the repository root: python -m unittest discover -s tests -v
"""

import os
import sys
import unittest
from datetime import datetime, timedelta
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import core  # noqa: E402
import tools_network  # noqa: E402

MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
          "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
BASE = datetime(datetime.now().year, 10, 27, 0, 0, 0)


def stamp(dt):
    return "%s %02d %02d:%02d:%02d" % (MONTHS[dt.month - 1], dt.day, dt.hour, dt.minute, dt.second)


def entry(i, text=None):
    return {"message": {"level": "Info", "label": "I", "message": text or "event %d" % i},
            "timestamp": stamp(BASE + timedelta(seconds=i)), "ident": "ndm", "id": i}


class FakeLog:
    """rci() for show log: the last max-lines of a buffer of `total` entries,
    in the router's envelope. Records every max-lines asked for."""

    def __init__(self, total=4000, special=None):
        self.total = total
        self.special = special or {}
        self.asked = []

    def __call__(self, commands, timeout=10):
        n = commands["show"]["log"]["max-lines"]
        self.asked.append(n)
        first = max(0, self.total - n)
        log = {str(i): entry(i, self.special.get(i)) for i in range(first, self.total)}
        return {"show": {"log": {"log": log, "continued": True}}}


class LogWindowTests(unittest.TestCase):

    def setUp(self):
        for target, value in (("tools_network.pre_ntp_notice", lambda e: None),):
            p = mock.patch(target, value)
            p.start()
            self.addCleanup(p.stop)

    def run_get_log(self, args, total=4000):
        fake = FakeLog(total)
        with mock.patch("tools_network.rci", fake):
            out = tools_network.tool_get_log(args).split("\n")
        return fake, out

    def test_plain_read_asks_for_exactly_lines(self):
        fake, out = self.run_get_log({"lines": 5})
        self.assertEqual(fake.asked, [5])
        self.assertEqual(len(out), 5)
        self.assertTrue(out[-1].endswith("event 3999"))
        self.assertNotIn(tools_network.LOG_SEARCH_NOTE, out)

    def test_lines_are_clamped(self):
        fake, _ = self.run_get_log({"lines": 99999})
        self.assertEqual(fake.asked, [2000])
        fake, _ = self.run_get_log({"lines": 0})
        self.assertEqual(fake.asked, [1])

    def test_filter_searches_2000_and_notes_a_full_window(self):
        fake, out = self.run_get_log({"lines": 3, "filter": "event 39"})
        self.assertEqual(fake.asked, [2000])
        self.assertEqual(out[0], tools_network.LOG_SEARCH_NOTE)
        self.assertEqual(len(out), 4)
        self.assertEqual(tools_network.LOG_SEARCH_NOTE,
                         "[!] Searched the last 2000 log lines only; older entries were not read.")

    def test_no_note_when_the_window_is_not_full(self):
        fake, out = self.run_get_log({"filter": "event"}, total=300)
        self.assertEqual(fake.asked, [2000])
        self.assertNotIn(tools_network.LOG_SEARCH_NOTE, out)

    def test_since_rule(self):
        # The full window holds entries 2000..3999, i.e. from 00:33:20.
        _, out = self.run_get_log({"since": "Oct 27 00:10"})
        self.assertEqual(out[0], tools_network.LOG_SEARCH_NOTE)
        _, out = self.run_get_log({"since": "Oct 27 00:40"})
        self.assertNotIn(tools_network.LOG_SEARCH_NOTE, out)

    def test_until_alone_notes_a_full_window(self):
        _, out = self.run_get_log({"until": "Oct 27 23:00"})
        self.assertEqual(out[0], tools_network.LOG_SEARCH_NOTE)

    def test_log_by_device_window_and_note(self):
        fake = FakeLog(special={3999: "DHCP lease for 02:00:00:00:00:09"})
        with mock.patch("tools_network.rci", fake), \
                mock.patch("tools_network._get_hotspot_hosts", lambda: []):
            out = tools_network.tool_get_log_by_device({"device": "02:00:00:00:00:09"}).split("\n")
        self.assertEqual(fake.asked, [2000])
        self.assertEqual(out[0], tools_network.LOG_SEARCH_NOTE)
        self.assertEqual(len(out), 2)
        self.assertIn("02:00:00:00:00:09", out[1])


class ExtenderLogWindowTests(unittest.TestCase):

    def setUp(self):
        self.saved = core.PASS
        core.PASS = "pw"

    def tearDown(self):
        core.PASS = self.saved

    def asked(self, args):
        calls = []

        def fake_node(ip, commands, timeout=15):
            calls.append((commands["show"]["log"]["max-lines"], timeout))
            return {"show": {"log": {"log": {}}}}
        with mock.patch("tools_network._get_extender_hosts",
                        lambda: [{"ip": "192.0.2.5", "mac": "02:00:00:00:00:05", "name": "ext"}]), \
                mock.patch("tools_network._rci_node", fake_node):
            tools_network.tool_get_extender_log(args)
        return calls

    def test_without_filter_reads_lines(self):
        self.assertEqual(self.asked({"lines": 30}), [(30, 20)])

    def test_with_filter_reads_1000(self):
        self.assertEqual(self.asked({"lines": 30, "filter": "wifi"}), [(1000, 20)])


if __name__ == "__main__":
    unittest.main()
