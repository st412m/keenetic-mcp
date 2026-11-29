"""get_opkg_status Entware state read from opkg's own files, and the release
check behind get_system_info. Files are built in a temporary directory; the
release check runs with an injected fetch. No router and no network.

Run from the repository root: python -m unittest discover -s tests -v
"""

import gzip
import json
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import core  # noqa: E402
import tools_system  # noqa: E402

STATUS = """\
Package: python3
Version: 3.13.9-1
Depends: libc
Status: install user installed
Architecture: mipsel-3.4
Installed-Time: 1700000000

Package: curl
Version: 8.11.1-1
Status: install ok installed
Conffiles:
 /opt/etc/curlrc 0123456789abcdef
Description: a tool
 that spans lines
 Package: not-a-record

Package: rsync
Version: 3.4.1-1
Status: install hold installed

Package: busybox
Version: 1.37.0-1
Status: install ok installed

Package: oldpkg
Version: 1.0-1
Status: deinstall ok not-installed

Package: broken
Version: 2.0-1
Status: install ok half-installed
"""

ENTWARE = """\
Package: python3
Version: 3.13.9-2
Filename: python3_3.13.9-2_mipsel-3.4.ipk

Package: curl
Version: 8.11.1-1

Package: busybox
Version: 1.36.0-1
"""

KEENDEV = """\
Package: busybox
Version: 1.37.0-1
"""

DAY = 86400


class EntwareTestCase(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = self.tmp.name
        self.status = os.path.join(self.root, "status")
        self.lists = os.path.join(self.root, "opkg-lists")
        os.mkdir(self.lists)
        with open(self.status, "w", encoding="utf-8", newline="\n") as f:
            f.write(STATUS)
        self.now = time.time()
        self.write_list("entware", ENTWARE, gz=True, age_days=2)
        self.write_list("keendev", KEENDEV, gz=False, age_days=3)
        saved = dict(tools_system._feed_cache)
        tools_system._feed_cache.clear()
        self.addCleanup(lambda: (tools_system._feed_cache.clear(),
                                 tools_system._feed_cache.update(saved)))

    def write_list(self, name, text, gz, age_days):
        path = os.path.join(self.lists, name)
        data = text.encode()
        with open(path, "wb") as f:
            f.write(gzip.compress(data) if gz else data)
        mtime = self.now - age_days * DAY - 60
        os.utime(path, (mtime, mtime))
        return path

    def state(self, **kwargs):
        kwargs.setdefault("status_file", self.status)
        kwargs.setdefault("lists_dir", self.lists)
        kwargs.setdefault("now", self.now)
        return tools_system.entware_state(**kwargs)


class StatusFileTests(EntwareTestCase):

    def test_only_installed_packages_count(self):
        installed = tools_system.installed_packages(self.status)
        self.assertEqual(installed, {"python3": "3.13.9-1", "curl": "8.11.1-1",
                                     "rsync": "3.4.1-1", "busybox": "1.37.0-1"})

    def test_packages_field(self):
        packages = self.state()["packages"]
        self.assertEqual(packages["installed"], 4)
        self.assertEqual(packages["key"], {"python3": "3.13.9-1", "curl": "8.11.1-1",
                                           "rsync": "3.4.1-1"})
        self.assertNotIn("all", packages)

    def test_missing_key_package_is_null(self):
        with open(self.status, "w", encoding="utf-8") as f:
            f.write("Package: python3\nVersion: 3.13.9-1\nStatus: install ok installed\n")
        self.assertEqual(self.state()["packages"]["key"],
                         {"python3": "3.13.9-1", "curl": None, "rsync": None})

    def test_all_packages(self):
        packages = self.state(all_packages=True)["packages"]
        self.assertEqual(packages["all"], [
            {"name": "busybox", "version": "1.37.0-1"},
            {"name": "curl", "version": "8.11.1-1"},
            {"name": "python3", "version": "3.13.9-1"},
            {"name": "rsync", "version": "3.4.1-1"},
        ])


class FeedTests(EntwareTestCase):

    def test_gzip_and_plain_lists(self):
        self.assertEqual(tools_system.feed_versions(os.path.join(self.lists, "entware")),
                         {"python3": "3.13.9-2", "curl": "8.11.1-1", "busybox": "1.36.0-1"})
        self.assertEqual(tools_system.feed_versions(os.path.join(self.lists, "keendev")),
                         {"busybox": "1.37.0-1"})

    def test_lists_and_differs(self):
        feed = self.state()["feed"]
        self.assertEqual([(e["name"], e["age_days"]) for e in feed["lists"]],
                         [("entware", 2), ("keendev", 3)])
        self.assertRegex(feed["lists"][0]["updated"], r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d$")
        # python3 differs; curl matches; busybox matches one of the two feeds;
        # rsync is in no feed and cannot be compared.
        self.assertEqual(feed["differs"], [
            {"name": "python3", "installed": "3.13.9-1", "feed": "3.13.9-2"}])
        self.assertNotIn("hint", feed)

    def test_old_lists_get_a_hint(self):
        self.write_list("entware", ENTWARE, gz=True, age_days=180)
        self.write_list("keendev", KEENDEV, gz=False, age_days=40)
        feed = self.state()["feed"]
        self.assertEqual(feed["hint"], "Feed lists are 40 days old: run 'opkg update' "
                                       "to refresh them before trusting 'differs'.")

    def test_thirty_days_is_not_stale(self):
        self.write_list("entware", ENTWARE, gz=True, age_days=30)
        self.write_list("keendev", KEENDEV, gz=False, age_days=30)
        self.assertNotIn("hint", self.state()["feed"])

    def test_parsed_once_per_file_version(self):
        path = os.path.join(self.lists, "entware")
        real = tools_system._read_list
        with mock.patch("tools_system._read_list", side_effect=real) as read:
            tools_system.feed_versions(path)
            tools_system.feed_versions(path)
            self.assertEqual(read.call_count, 1)
            self.write_list("entware", ENTWARE + "\nPackage: new\nVersion: 1\n",
                            gz=True, age_days=1)
            self.assertIn("new", tools_system.feed_versions(path))
            self.assertEqual(read.call_count, 2)


class ErrorTests(EntwareTestCase):

    def test_missing_status_file(self):
        out = self.state(status_file=os.path.join(self.root, "nothing"))
        self.assertIn("error", out["packages"])
        self.assertIn("error", out["feed"]["differs"])
        self.assertEqual(len(out["feed"]["lists"]), 2)

    def test_missing_lists_dir(self):
        out = self.state(lists_dir=os.path.join(self.root, "nothing"))
        self.assertIn("error", out["feed"])
        self.assertEqual(out["packages"]["installed"], 4)

    def test_corrupt_list_is_an_entry_error(self):
        path = os.path.join(self.lists, "entware")
        with open(path, "wb") as f:
            f.write(b"\x1f\x8b" + b"not really gzip")
        feed = self.state()["feed"]
        self.assertIn("error", feed["lists"][0])
        self.assertEqual(feed["lists"][1]["name"], "keendev")
        self.assertEqual(feed["differs"], [])

    def test_python_field(self):
        python = self.state()["python"]
        self.assertEqual(python["version"], sys.version.split()[0])
        self.assertEqual(python["executable"], sys.executable)
        self.assertIsInstance(python["ssl"], bool)

    def test_tool_never_raises_without_entware(self):
        with mock.patch("tools_system._rci_get", return_value='{"disk": "USB:/"}'), \
                mock.patch("tools_system.OPKG_STATUS_FILE", os.path.join(self.root, "x")), \
                mock.patch("tools_system.OPKG_LISTS_DIR", os.path.join(self.root, "y")):
            out = json.loads(tools_system.tool_get_opkg_status({"all_packages": "true"}))
        self.assertEqual(out["opkg"], {"disk": "USB:/"})
        self.assertIn("opt_mounted", out)
        self.assertIn("error", out["packages"])
        self.assertIn("error", out["feed"])
        self.assertIn("python", out)


class ReleaseCheckTests(unittest.TestCase):

    def setUp(self):
        saved = dict(tools_system._release)
        self.addCleanup(lambda: tools_system._release.update(saved))
        tools_system._release.update({"latest_release": None, "checked_at": None, "error": None})
        self.saved_flag = core.RELEASE_CHECK
        self.addCleanup(setattr, core, "RELEASE_CHECK", self.saved_flag)
        core.RELEASE_CHECK = True
        p = mock.patch("tools_system.syslog", lambda *a: None)
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch("tools_system.VERSION", "2.11.0")
        p.start()
        self.addCleanup(p.stop)

    def test_success(self):
        tools_system.check_release_once(lambda: "v2.12.0")
        info = tools_system.release_info()
        self.assertEqual(info["latest_release"], "v2.12.0")
        self.assertTrue(info["update_available"])
        self.assertIsNotNone(info["release_checked_at"])
        self.assertNotIn("release_check_error", info)

    def test_same_version_is_no_update(self):
        tools_system.check_release_once(lambda: "v2.11.0")
        self.assertFalse(tools_system.release_info()["update_available"])

    def test_update_available_means_newer(self):
        # This server is 2.11.0 (patched in setUp).
        cases = [("v2.10.0", False), ("v2.11.0", False), ("2.11.0", False),
                 ("v2.11.1", True), ("v2.12.0", True), ("v3.0.0", True),
                 ("v2.9.9", False), ("v2.100.0", True)]
        for tag, expected in cases:
            with self.subTest(tag=tag):
                tools_system.check_release_once(lambda: tag)
                info = tools_system.release_info()
                self.assertIs(info["update_available"], expected)
                self.assertNotIn("release_compare", info)

    def test_unparsable_version_is_null(self):
        for tag in ("v2.12.0-rc1", "latest", "vv2.12.0", "v2.12", "v2.12.0.1", "v2.12.0\n"):
            with self.subTest(tag=tag):
                tools_system.check_release_once(lambda: tag)
                info = tools_system.release_info()
                self.assertIsNone(info["update_available"])
                self.assertEqual(info["release_compare"], "unparsable")
        with mock.patch("tools_system.VERSION", "2.11.0-dev"):
            tools_system.check_release_once(lambda: "v2.12.0")
            info = tools_system.release_info()
        self.assertIsNone(info["update_available"])
        self.assertEqual(info["release_compare"], "unparsable")

    def test_parse_version(self):
        self.assertEqual(tools_system.parse_version("v2.11.0"), (2, 11, 0))
        self.assertEqual(tools_system.parse_version("2.11.0"), (2, 11, 0))
        for bad in (None, "", "v", "2.11", "2.11.0-rc1", "v 2.11.0", "٢.11.0"):
            self.assertIsNone(tools_system.parse_version(bad), bad)

    def test_not_checked_yet(self):
        info = tools_system.release_info()
        self.assertEqual(info, {"latest_release": None, "update_available": False,
                                "release_checked_at": None})

    def test_error_keeps_the_last_tag(self):
        tools_system.check_release_once(lambda: "v2.12.0")

        def boom():
            raise OSError("network unreachable")
        tools_system.check_release_once(boom)
        info = tools_system.release_info()
        self.assertEqual(info["latest_release"], "v2.12.0")
        self.assertTrue(info["update_available"])
        self.assertEqual(info["release_check_error"], "OSError: network unreachable")
        tools_system.check_release_once(lambda: "v2.12.0")
        self.assertNotIn("release_check_error", tools_system.release_info())

    def test_error_before_any_success(self):
        def boom():
            raise TimeoutError("timed out")
        tools_system.check_release_once(boom)
        info = tools_system.release_info()
        self.assertIsNone(info["latest_release"])
        self.assertFalse(info["update_available"])
        self.assertIn("TimeoutError", info["release_check_error"])

    def test_disabled(self):
        core.RELEASE_CHECK = False
        tools_system.check_release_once(lambda: "v2.12.0")
        self.assertEqual(tools_system.release_info(), {"release_check": "disabled"})

    def test_loop_timing(self):
        sleeps, fetched = [], []

        class Stop(Exception):
            pass

        def sleep(seconds):
            sleeps.append(seconds)
            if len(sleeps) == 3:
                raise Stop()

        def fetch():
            fetched.append(1)
            return "v2.11.0"
        with self.assertRaises(Stop):
            tools_system.release_check_loop(fetch=fetch, sleep=sleep)
        self.assertEqual(sleeps, [60, 86400, 86400])
        self.assertEqual(len(fetched), 2)

    def test_fetch_request(self):
        seen = {}

        class Resp:
            def __init__(self, body):
                self.body = body

            def read(self):
                return self.body

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        def urlopen(req, timeout=None):
            seen.update(url=req.full_url, agent=req.get_header("User-agent"),
                        timeout=timeout)
            return Resp(json.dumps({"tag_name": "v2.12.0", "name": "x"}).encode())
        with mock.patch("tools_system.urllib.request.urlopen", urlopen):
            self.assertEqual(tools_system.fetch_latest_release(), "v2.12.0")
        self.assertEqual(seen, {
            "url": "https://api.github.com/repos/st412m/keenetic-mcp/releases/latest",
            "agent": "keenetic-mcp/2.11.0", "timeout": 10})
        with mock.patch("tools_system.urllib.request.urlopen",
                        lambda req, timeout=None: Resp(b"{}")):
            with self.assertRaises(ValueError):
                tools_system.fetch_latest_release()

    def test_system_info_carries_the_release(self):
        tools_system.check_release_once(lambda: "v2.12.0")
        answer = {"show": {"version": {"release": "x"}, "system": {"uptime": "3600"}}}
        with mock.patch("tools_system.rci", lambda c: json.loads(json.dumps(answer))):
            mcp = json.loads(tools_system.tool_get_system_info({}))["mcp"]
        self.assertEqual(mcp["mcp_server_version"], "2.11.0")
        self.assertEqual(mcp["latest_release"], "v2.12.0")
        self.assertTrue(mcp["update_available"])
        self.assertIn("boot_time", mcp)
        core.RELEASE_CHECK = False
        with mock.patch("tools_system.rci", lambda c: json.loads(json.dumps(answer))):
            mcp = json.loads(tools_system.tool_get_system_info({}))["mcp"]
        self.assertEqual(mcp["release_check"], "disabled")
        self.assertNotIn("latest_release", mcp)


if __name__ == "__main__":
    unittest.main()
