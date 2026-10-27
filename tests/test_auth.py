"""Router login: the local RCI without a password, the 401 path, start-up
failures, the watcher's own session, and diff_saved_config over RCI. No router
and no network: urllib is replaced by a scripted fake.

Run from the repository root: python -m unittest discover -s tests -v
"""

import json
import os
import sys
import unittest
import urllib.error
import urllib.request
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import backup  # noqa: E402
import core  # noqa: E402
import http_tools  # noqa: E402
import registry  # noqa: E402
import server  # noqa: E402
import tools_config  # noqa: E402
import tools_network  # noqa: E402
import watcher  # noqa: E402

HOST = "http://127.0.0.1:79"


class Resp:
    def __init__(self, body=b"{}", headers=None, status=200):
        self.body = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.headers = headers or {}
        self.status = status

    def read(self):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def http_error(code, headers=None):
    return urllib.error.HTTPError(HOST, code, "HTTP %d" % code, headers or {}, None)


class FakeRouter:
    """Answers urlopen()/opener.open() from a script: {(method, path): [answers]}.
    An answer is a Resp or an exception to raise; the last one repeats."""

    def __init__(self, script):
        self.script = {k: list(v) for k, v in script.items()}
        self.calls = []

    def __call__(self, req, *args, **kwargs):
        url = req.full_url if isinstance(req, urllib.request.Request) else req
        method = req.get_method() if isinstance(req, urllib.request.Request) else "GET"
        cookie = req.get_header("Cookie") if isinstance(req, urllib.request.Request) else None
        path = url.split("://", 1)[1].split("/", 1)[1]
        path = "/" + path
        self.calls.append((method, path, cookie))
        answers = self.script.get((method, path))
        if not answers:
            raise AssertionError("unexpected request %s %s" % (method, path))
        answer = answers.pop(0) if len(answers) > 1 else answers[0]
        if isinstance(answer, Exception):
            raise answer
        return answer

    def count(self, method, path):
        return sum(1 for m, p, _ in self.calls if (m, p) == (method, path))

    def opener(self, *handlers):
        fake = self

        class Opener:
            def open(self, req, timeout=None):
                return fake(req)
        return Opener()


LOGIN_401 = http_error(401, {"X-NDM-Realm": "realm", "X-NDM-Challenge": "challenge",
                             "Set-Cookie": "sid=one; Path=/"})


class RouterTestCase(unittest.TestCase):

    def setUp(self):
        self.saved = (core.HOST, core.USER, core.PASS, core.session_cookie,
                      core.auth_not_needed)
        core.HOST, core.USER, core.PASS = HOST, "admin", ""
        core.session_cookie = None
        core.auth_not_needed = False
        for target in ("server.syslog", "watcher.syslog"):
            p = mock.patch(target, lambda *a, **k: None)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch("builtins.print", lambda *a, **k: None)
        p.start()
        self.addCleanup(p.stop)

    def tearDown(self):
        (core.HOST, core.USER, core.PASS, core.session_cookie,
         core.auth_not_needed) = self.saved

    def route(self, script):
        fake = FakeRouter(script)
        p = mock.patch("urllib.request.urlopen", fake)
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch("urllib.request.build_opener", fake.opener)
        p.start()
        self.addCleanup(p.stop)
        return fake


class LocalRciTests(RouterTestCase):

    def test_auth_403_sets_flag_and_requests_go_without_cookie(self):
        fake = self.route({
            ("GET", "/auth"): [http_error(403)],
            ("POST", "/rci/"): [Resp({"show": {"system": {}}})],
            ("GET", "/rci/show/version"): [Resp({"release": "x"})],
        })
        self.assertIs(core.auth(), False)
        self.assertTrue(core.auth_not_needed)
        core.rci({"show": {"system": {}}})
        core.rci({"show": {"system": {}}})
        core._rci_get("show/version")
        self.assertEqual(fake.count("GET", "/auth"), 1)
        for method, path, cookie in fake.calls:
            if path.startswith("/rci/"):
                self.assertFalse(cookie)

    def test_first_request_probes_auth_once(self):
        fake = self.route({
            ("GET", "/auth"): [http_error(403)],
            ("POST", "/rci/"): [Resp({})],
        })
        for _ in range(3):
            core.rci({"show": {"system": {}}})
        self.assertEqual(fake.count("GET", "/auth"), 1)

    def test_401_clears_flag_and_logs_in(self):
        core.PASS = "pw"
        core.auth_not_needed = True
        fake = self.route({
            ("POST", "/rci/"): [http_error(401), Resp({"ok": True})],
            ("GET", "/auth"): [LOGIN_401],
            ("POST", "/auth"): [Resp({}, {"Set-Cookie": "sid=two; Path=/"})],
        })
        self.assertEqual(core.rci({"show": {}}), {"ok": True})
        self.assertFalse(core.auth_not_needed)
        self.assertEqual(core.session_cookie, "sid=two")
        self.assertEqual(fake.calls[-1], ("POST", "/rci/", "sid=two"))

    def test_fetch_running_config_skips_auth_when_not_needed(self):
        core.auth_not_needed = True
        fake = self.route({
            ("GET", "/rci/show/running-config"): [Resp({"message": ["x" * 200]})],
        })
        backup.fetch_running_config()
        self.assertEqual(fake.count("GET", "/auth"), 0)


class StartupTests(RouterTestCase):

    def test_401_without_password(self):
        self.route({("GET", "/auth"): [LOGIN_401]})
        message = server.startup_login()
        self.assertEqual(message, core.PASSWORD_NEEDED)
        self.assertEqual(registry.call_tool("get_system_info", {}), core.PASSWORD_NEEDED)

    def test_wrong_password(self):
        core.PASS = "wrong"
        self.route({("GET", "/auth"): [LOGIN_401], ("POST", "/auth"): [http_error(401)]})
        message = server.startup_login()
        self.assertIn("Router login failed", message)
        self.assertIn("KEENETIC_PASS", message)

    def test_router_unreachable(self):
        self.route({("GET", "/auth"): [urllib.error.URLError("connection refused")]})
        message = server.startup_login()
        self.assertIn("Cannot reach the router", message)
        self.assertIn("KEENETIC_HOST", message)
        self.assertIn("Cannot reach the router",
                      registry.call_tool("get_system_info", {}))

    def test_any_other_error(self):
        with mock.patch("server.auth", side_effect=ValueError("boom")):
            self.assertEqual(server.startup_login(), "ValueError: boom")

    def test_success_returns_none(self):
        self.route({("GET", "/auth"): [http_error(403)]})
        self.assertIsNone(server.startup_login())


class AuthErrorReachTests(RouterTestCase):

    def test_http_tool_route_returns_the_sentence(self):
        self.route({("GET", "/auth"): [LOGIN_401]})
        code, payload = http_tools.run("get_system_info", {})
        self.assertEqual(code, 200)
        self.assertEqual(payload["result"], core.PASSWORD_NEEDED)

    def test_scheduled_backup_logs_and_survives(self):
        self.route({("GET", "/auth"): [LOGIN_401]})
        logged = []
        with mock.patch("backup.syslog", logged.append):
            self.assertIs(backup.do_backup(), False)
        self.assertTrue(any(m.startswith("ERROR: failed to fetch config: Router asks for a password")
                            for m in logged), logged)


class ExtenderTests(RouterTestCase):

    def test_extender_log_without_password(self):
        self.assertEqual(
            tools_network.tool_get_extender_log({}),
            "Reading extender logs needs the admin password: set KEENETIC_PASS in .env")


class WatcherSessionTests(RouterTestCase):

    def setUp(self):
        super().setUp()
        self.saved_sess = dict(watcher._sess)
        watcher._sess.update({"cookie": None, "no_auth": False, "logins": 0,
                              "since": None, "last_error": None})

    def tearDown(self):
        watcher._sess.clear()
        watcher._sess.update(self.saved_sess)
        super().tearDown()

    def test_403_means_no_login_and_no_repeat(self):
        fake = self.route({
            ("GET", "/auth"): [http_error(403)],
            ("GET", "/rci/show/system"): [Resp({})],
            ("POST", "/rci/"): [Resp({})],
        })
        watcher.fetch_rci("show/system")
        watcher.fetch_rci_post({"show": {"log": {}}})
        watcher.fetch_rci("show/system")
        self.assertEqual(fake.count("GET", "/auth"), 1)
        self.assertTrue(watcher._sess["no_auth"])
        status = json.loads(watcher.tool_get_watch_status({}))
        self.assertTrue(status["rci_session"]["active"])

    def test_401_clears_flag(self):
        core.PASS = "pw"
        watcher._sess["no_auth"] = True
        self.route({
            ("POST", "/rci/"): [http_error(401), Resp({})],
            ("GET", "/auth"): [LOGIN_401],
            ("POST", "/auth"): [Resp({}, {"Set-Cookie": "sid=w; Path=/"})],
        })
        watcher.fetch_rci_post({"show": {"log": {}}})
        self.assertFalse(watcher._sess["no_auth"])
        self.assertEqual(watcher._sess["cookie"], "sid=w")


class DiffSavedConfigTests(unittest.TestCase):

    RUNNING = ["! $$ Agent: http/rci", "! $$ Last change: Tue, 27 Oct 2026",
               "ip host a.example 192.0.2.1", "ip host b.example 192.0.2.2",
               "    password 12345678"]
    STARTUP = ["! $$ Agent: cli", "! $$ Last change: Mon, 26 Oct 2026",
               "ip host a.example 192.0.2.1", "    password 12345678",
               "ip host c.example 192.0.2.3"]

    # running-config names interfaces by id, startup-config by alias.
    RUNNING_IDS = ["! $$ Agent: http/rci",
                   "interface Bridge0",
                   "ip nat Bridge0",
                   "    bind Bridge0",
                   "upnp lan Bridge0",
                   "    policy Bridge0 permit",
                   "    l2tp-server interface Bridge0",
                   "    interface Bridge0",
                   "    include WifiMaster0/AccessPoint0",
                   "    include WifiMaster1/AccessPoint0",
                   "ip static tcp GigabitEthernet1 443 02:00:00:00:00:01"]
    STARTUP_ALIASES = ["! $$ Agent: cli",
                       "interface Bridge0",
                       "ip nat Home",
                       "    bind Home",
                       "upnp lan Home",
                       "    policy Home permit",
                       "    l2tp-server interface Home",
                       "    interface Home",
                       "    include AccessPoint",
                       "    include AccessPoint_5G",
                       "ip static tcp ISP 443 02:00:00:00:00:01"]
    INTERFACES = {"Bridge0": {"interface-name": "Home"},
                  "GigabitEthernet1": {"interface-name": "ISP"},
                  "WifiMaster0/AccessPoint0": {"interface-name": "AccessPoint"},
                  "WifiMaster1/AccessPoint0": {"interface-name": "AccessPoint_5G"},
                  "GigabitEthernet0": {"interface-name": "GigabitEthernet0"}}

    def diff(self, running, startup, interfaces=None, show_error=None):
        def fake_rci(commands, timeout=10):
            if isinstance(commands, dict):
                if show_error:
                    raise show_error
                return {"show": {"interface": interfaces or {}}}
            name = commands[0]["parse"].split()[-1]
            lines = running if name == "running-config" else startup
            return [{"parse": {"message": list(lines)}}]
        with mock.patch("tools_config.rci", fake_rci):
            return json.loads(tools_config.tool_diff_saved_config({}))

    def test_headers_dropped_from_both_sides(self):
        out = self.diff(self.RUNNING, self.STARTUP)
        self.assertEqual(out["only_in_running"], ["ip host b.example 192.0.2.2"])
        self.assertEqual(out["only_in_startup"], ["ip host c.example 192.0.2.3"])
        self.assertNotIn("note", out)

    def test_interface_aliases_are_not_a_difference(self):
        out = self.diff(self.RUNNING_IDS, self.STARTUP_ALIASES, self.INTERFACES)
        self.assertEqual(out, {"only_in_running": [], "only_in_startup": []})

    def test_real_difference_reported_in_its_own_spelling(self):
        running = self.RUNNING_IDS + ["    include WifiMaster0/AccessPoint1"]
        out = self.diff(running, self.STARTUP_ALIASES, self.INTERFACES)
        self.assertEqual(out["only_in_running"], ["    include WifiMaster0/AccessPoint1"])
        self.assertEqual(out["only_in_startup"], [])
        startup = self.STARTUP_ALIASES + ["ip nat ISP"]
        out = self.diff(self.RUNNING_IDS, startup, self.INTERFACES)
        self.assertEqual(out["only_in_running"], [])
        self.assertEqual(out["only_in_startup"], ["ip nat ISP"])

    def test_show_interface_failure_falls_back_to_raw_compare(self):
        out = self.diff(self.RUNNING_IDS, self.STARTUP_ALIASES,
                        show_error=urllib.error.URLError("timed out"))
        self.assertTrue(out["note"].startswith("interface names not normalized: "), out)
        self.assertEqual(len(out["only_in_running"]), 9)
        self.assertEqual(len(out["only_in_startup"]), 9)
        self.assertIn("ip nat Bridge0", out["only_in_running"])
        self.assertIn("ip nat Home", out["only_in_startup"])

    def test_tokens_replaced_whole_only(self):
        aliases = {"Home": "Bridge0"}
        self.assertEqual(tools_config._unalias_interfaces("    bind Home", aliases),
                         "    bind Bridge0")
        self.assertEqual(tools_config._unalias_interfaces("description HomeOffice", aliases),
                         "description HomeOffice")

    def test_bad_answer_is_an_error_string(self):
        with mock.patch("tools_config.rci", lambda c, timeout=10: [{"parse": {}}]):
            out = tools_config.tool_diff_saved_config({})
        self.assertTrue(out.startswith("Error reading running-config"))


class GuardMessageTests(unittest.TestCase):

    def setUp(self):
        self.saved = (core.PORT, core.PROXY_NAME, core.PROTECTED_PORTS,
                      core.PROTECTED_PROXY_NAMES)
        core.PORT, core.PROXY_NAME = 9584, "keenetic-mcp"
        core.PROTECTED_PORTS = {9584, 8123}
        core.PROTECTED_PROXY_NAMES = {"keenetic-mcp", "grafana"}

    def tearDown(self):
        (core.PORT, core.PROXY_NAME, core.PROTECTED_PORTS,
         core.PROTECTED_PROXY_NAMES) = self.saved

    def test_ports(self):
        with self.assertRaisesRegex(tools_config.GuardError, "this server's own port"):
            tools_config._guard_port(9584, "external port")
        with self.assertRaisesRegex(tools_config.GuardError, "MCP_PROTECTED_PORTS"):
            tools_config._guard_port(8123, "external port")

    def test_proxy_names(self):
        with self.assertRaisesRegex(tools_config.GuardError, "cut the channel"):
            tools_config._guard_proxy_name("keenetic-mcp")
        with self.assertRaises(tools_config.GuardError) as cm:
            tools_config._guard_proxy_name("grafana")
        self.assertIn("MCP_PROTECTED_PROXY_NAMES", str(cm.exception))
        self.assertNotIn("cut the channel", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
