"""installer.py and install.sh without a router, a network or /opt: every
side effect is pointed at a temporary directory or replaced.

Run from the repository root: python -m unittest discover -s tests -v
"""

import ast
import fnmatch
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import installer  # noqa: E402
import tools_config  # noqa: E402

INIT = os.path.join(ROOT, "init.d", "S99keenetic-mcp")


def read(path):
    with open(path) as f:
        return f.read()


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)


class EnvTests(unittest.TestCase):

    def test_env_without_password(self):
        secret = installer.new_secret()
        text = installer.render_env("keenetic-mcp-dev", 9585, secret, "http://127.0.0.1:79")
        self.assertNotIn("MCP_PROTECTED_", text)
        self.assertNotIn("KEENETIC_PASS", text)
        self.assertNotIn("KEENETIC_USER", text)
        self.assertRegex(text, r"(?m)^MCP_SECRET=[0-9a-f]{32}$")
        self.assertIn("KEENETIC_HOST=http://127.0.0.1:79\n", text)
        self.assertIn("MCP_PORT=9585\n", text)
        self.assertIn("MCP_PROXY_NAME=keenetic-mcp-dev\n", text)
        self.assertIn("BACKUP_MCP_INIT=/opt/etc/init.d/S99keenetic-mcp-dev\n", text)
        self.assertIn("MCP_WATCH_STATE=/tmp/keenetic-mcp-dev-watch.json\n", text)
        self.assertIn("# all other settings: see .env.example\n", text)

    def test_env_with_password(self):
        text = installer.render_env("keenetic-mcp", 9584, "0" * 32,
                                    "http://192.168.1.1", "admin", "s3cret")
        self.assertIn("KEENETIC_USER=admin\n", text)
        self.assertIn("KEENETIC_PASS=s3cret\n", text)
        self.assertNotIn("MCP_PROTECTED_", text)

    def test_secret_is_32_hex(self):
        for _ in range(5):
            self.assertRegex(installer.new_secret(), r"^[0-9a-f]{32}$")

    @unittest.skipUnless(os.name == "posix", "file modes are POSIX")
    def test_env_file_mode_600(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, ".env")
            installer.write_env(path, "A=1\n")
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)

    def test_env_read_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, ".env")
            installer.write_env(path, installer.render_env(
                "km", 9585, "a" * 32, "http://127.0.0.1:79"))
            env = installer.read_env(path)
        self.assertEqual(env["MCP_SECRET"], "a" * 32)
        self.assertEqual(env["MCP_WATCH_STATE"], "/tmp/km-watch.json")


class InitScriptTests(unittest.TestCase):

    def test_exactly_two_lines_change(self):
        template = read(INIT)
        rendered = installer.render_init(template, "keenetic-mcp-dev", 9585)
        old, new = template.splitlines(), rendered.splitlines()
        self.assertEqual(len(old), len(new))
        changed = [(a, b) for a, b in zip(old, new) if a != b]
        self.assertEqual(changed, [('NAME="keenetic-mcp"', 'NAME="keenetic-mcp-dev"'),
                                   ("PORT=9584", "PORT=9585")])

    def test_defaults_render_unchanged(self):
        template = read(INIT)
        self.assertEqual(installer.render_init(template, "keenetic-mcp", 9584), template)

    def test_crlf_template_comes_out_lf(self):
        template = read(INIT)
        rendered = installer.render_init(template.replace("\n", "\r\n"), "keenetic-mcp-dev", 9585)
        self.assertNotIn("\r", rendered)
        self.assertEqual(rendered, installer.render_init(template, "keenetic-mcp-dev", 9585))

    def test_paths_follow_name(self):
        template = read(INIT)
        for line in ('SERVER="/opt/$NAME/server.py"', 'PIDFILE="/tmp/$NAME.pid"',
                     'LOGFILE="/tmp/$NAME.log"'):
            self.assertIn(line + "\n", template)

    def test_prod_and_dev_processes_do_not_match_each_other(self):
        # running_pids matches *"$SERVER"* against the process command line.
        prod = "/opt/keenetic-mcp/server.py"
        dev = "/opt/keenetic-mcp-dev/server.py"
        self.assertNotIn(prod, "python3 -u " + dev)
        self.assertNotIn(dev, "python3 -u " + prod)
        self.assertIn(prod, "python3 -u " + prod)

    def test_lf_only(self):
        for path in (INIT, os.path.join(ROOT, "install.sh")):
            with open(path, "rb") as f:
                self.assertNotIn(b"\r", f.read(), path)


class KeenDnsTests(unittest.TestCase):

    def test_body_matches_set_keendns_mapping(self):
        out = json.loads(tools_config.tool_set_keendns_mapping(
            {"name": "km-test", "host": "127.0.0.1", "port": 9585, "dry_run": True}))
        self.assertEqual(installer.keendns_payload("km-test", 9585)[0], out["would_send"])

    def test_payload_saves(self):
        self.assertEqual(installer.keendns_payload("km-test", 9585)[1],
                         {"system": {"configuration": {"save": {}}}})


class PortTests(unittest.TestCase):

    def test_listening_port_from_proc_table(self):
        with tempfile.TemporaryDirectory() as tmp:
            table = os.path.join(tmp, "tcp")
            write(table,
                  "  sl  local_address rem_address   st\n"
                  "   0: 00000000:2580 00000000:0000 0A\n"     # 9600 LISTEN
                  "   1: 0100007F:2581 0100007F:D431 01\n")    # 9601 ESTABLISHED
            self.assertTrue(installer.port_in_use(9600, (table,)))
            self.assertFalse(installer.port_in_use(9601, (table,)))
            self.assertFalse(installer.port_in_use(9602, (table,)))


class Silent(installer.Prompter):
    def __init__(self):
        super().__init__(assume_yes=True)

    def ask(self, question, default, **kwargs):
        return default

    def confirm(self, question, default):
        return default


class PrompterTests(unittest.TestCase):

    def answer(self, method, replies, *args, **kwargs):
        """Call Prompter.<method> with input() answering from replies; returns
        (result, printed lines, how many replies were read)."""
        replies = list(replies)
        read, printed = [], []

        def fake_input(text):
            reply = replies.pop(0)
            read.append(reply)
            if isinstance(reply, Exception):
                raise reply
            return reply
        with mock.patch("builtins.input", fake_input), \
                mock.patch("builtins.print", lambda *a, **k: printed.append(" ".join(map(str, a)))):
            result = getattr(installer.Prompter(), method)(*args, **kwargs)
        return result, printed, len(read)

    def test_confirm_known_answers(self):
        for reply, default, expected in (("y", False, True), ("YES", False, True),
                                         (" n ", True, False), ("No", True, False),
                                         ("", True, True), ("", False, False)):
            with self.subTest(reply=reply, default=default):
                result, printed, n = self.answer("confirm", [reply], "Remove?", default)
                self.assertIs(result, expected)
                self.assertEqual((printed, n), ([], 1))

    def test_confirm_unrecognised_is_asked_again(self):
        # Cyrillic 'н' half-erased by Backspace leaves a stray byte before 'y'.
        result, printed, n = self.answer("confirm", ["\udcd0y", "y"], "Remove?", False)
        self.assertIs(result, True)
        self.assertEqual(n, 2)
        self.assertEqual(printed, ["Please answer y or n."])

    def test_confirm_undecodable_input_is_asked_again(self):
        bad = UnicodeDecodeError("utf-8", b"\xd0", 0, 1, "unexpected end of data")
        result, printed, n = self.answer("confirm", [bad, "n"], "Publish?", True)
        self.assertIs(result, False)
        self.assertEqual(n, 2)

    def test_confirm_three_unrecognised_take_the_default(self):
        result, printed, n = self.answer("confirm", ["н", "да", "?"], "Remove?", False)
        self.assertIs(result, False)
        self.assertEqual(n, 3)
        self.assertEqual(printed, ["Please answer y or n.", "Please answer y or n.",
                                   "No valid answer, taking the default: n"])

    def test_ask_with_validator(self):
        valid = installer._HOST_RE.match
        result, printed, n = self.answer("ask", ["192.168.1.1\udcd0", "192.168.1.1"],
                                         "Router LAN address", "192.168.1.1", valid=valid,
                                         hint="Please enter an address.")
        self.assertEqual((result, n, printed), ("192.168.1.1", 2, ["Please enter an address."]))
        result, printed, n = self.answer("ask", ["x y", "a/b", "?"], "Router LAN address",
                                         "192.168.1.1", valid=valid, hint="h")
        self.assertEqual(result, "192.168.1.1")
        self.assertEqual(printed[-1], "No valid answer, taking the default: 192.168.1.1")
        result, _, _ = self.answer("ask", [""], "Router LAN address", "192.168.1.1", valid=valid)
        self.assertEqual(result, "192.168.1.1")

    def test_choose_port_asks_again_for_a_bad_port(self):
        args = installer.parse_args(["--target", "/opt/x", "--port", "9600"])
        inst = installer.Installer(args, out=lambda *a: None)
        busy = {9600}
        with mock.patch("installer.port_in_use", lambda p: p in busy), \
                mock.patch("builtins.input", mock.Mock(side_effect=["abc", "9600", "9700"])), \
                mock.patch("builtins.print", lambda *a, **k: None):
            self.assertEqual(inst.choose_port(9600), 9700)


class Recorder(installer.Installer):
    """Installer with the service and the HTTP check replaced."""

    answers = True

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.init_calls = []

    def run_init(self, action):
        self.init_calls.append(action)

    def server_answers(self, port, secret, seconds=0):
        self.checked = (port, secret)
        return self.answers

    def show_log_tail(self):
        pass


class UpdateTests(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.target = os.path.join(self.tmp, "opt", "keenetic-mcp-dev")
        self.staged = self.target + ".new"
        self.init_dir = os.path.join(self.tmp, "init.d")
        self.make_release(self.target, "2.10.0")
        self.make_release(self.staged, "2.10.0")
        write(os.path.join(self.target, ".env"), "MCP_PORT=9585\nMCP_SECRET=abc\n")
        write(os.path.join(self.target, "watch_rules.json"), '{"rules": []}\n')
        write(os.path.join(self.target, "CLAUDE.md"), "x\n")
        write(os.path.join(self.target, "notes.bak"), "x\n")

    def make_release(self, directory, version):
        write(os.path.join(directory, "core.py"), 'VERSION = "%s"\n' % version)
        write(os.path.join(directory, "init.d", "S99keenetic-mcp"), read(INIT))

    def installer(self, *extra, mode="install"):
        args = installer.parse_args(["--mode", mode, "--target", self.target,
                                     "--staged", self.staged, "--name", "keenetic-mcp-dev",
                                     "--port", "9585"] + list(extra))
        return Recorder(args, prompt=Silent(), init_dir=self.init_dir,
                        out=lambda *a: None)

    def test_already_up_to_date_without_local(self):
        inst = self.installer()
        self.assertEqual(inst.run(), 0)
        self.assertFalse(os.path.exists(self.staged))
        self.assertFalse(os.path.exists(self.target + ".prev"))
        self.assertEqual(inst.init_calls, [])

    def test_local_updates_same_version(self):
        inst = self.installer("--local")
        self.assertEqual(inst.run(), 0)
        prev = self.target + ".prev"
        self.assertEqual(inst.init_calls, ["stop", "start"])
        self.assertEqual(inst.checked, (9585, "abc"))
        for name in (".env", "watch_rules.json"):
            self.assertTrue(os.path.isfile(os.path.join(self.target, name)), name)
            self.assertTrue(os.path.isfile(os.path.join(prev, name)), name)
            self.assertEqual(read(os.path.join(self.target, name)),
                             read(os.path.join(prev, name)))
        # Exactly those two: nothing else is carried over.
        self.assertEqual(sorted(os.listdir(self.target)),
                         [".env", "core.py", "init.d", "watch_rules.json"])
        init = read(os.path.join(self.init_dir, "S99keenetic-mcp-dev"))
        self.assertIn('NAME="keenetic-mcp-dev"\n', init)
        self.assertIn("PORT=9585\n", init)

    def test_new_version_updates(self):
        shutil.rmtree(self.staged)
        self.make_release(self.staged, "2.10.1")
        inst = self.installer()
        self.assertEqual(inst.run(), 0)
        self.assertEqual(installer.read_version(self.target), "2.10.1")
        self.assertEqual(installer.read_version(self.target + ".prev"), "2.10.0")

    def test_no_answer_prints_rollback(self):
        inst = self.installer("--local")
        inst.answers = False
        with self.assertRaises(installer.InstallError) as cm:
            inst.run()
        self.assertIn("mv %s %s.failed; mv %s.prev %s"
                      % (self.target, self.target, self.target, self.target),
                      str(cm.exception))
        self.assertTrue(os.path.isdir(self.target + ".prev"))

    def test_carry_over_copies_exactly_two_files(self):
        new = os.path.join(self.tmp, "new")
        os.makedirs(new)
        copied = installer.copy_carry_over(self.target, new)
        self.assertEqual(copied, [".env", "watch_rules.json"])
        self.assertEqual(sorted(os.listdir(new)), [".env", "watch_rules.json"])
        self.assertTrue(os.path.isfile(os.path.join(self.target, ".env")))
        self.assertTrue(os.path.isfile(os.path.join(self.target, "watch_rules.json")))

    def test_git_install_refused(self):
        os.makedirs(os.path.join(self.target, ".git"))
        before = sorted(os.listdir(self.target))
        code = installer.main(["--mode", "install", "--target", self.target,
                               "--staged", self.staged, "--name", "keenetic-mcp-dev"])
        self.assertEqual(code, 1)
        self.assertFalse(os.path.exists(self.staged))
        self.assertEqual(sorted(os.listdir(self.target)), before)

    def test_git_refusal_text(self):
        inst = self.installer()
        os.makedirs(os.path.join(self.target, ".git"))
        with self.assertRaises(installer.InstallError) as cm:
            inst.run()
        self.assertEqual(str(cm.exception),
                         installer.git_refusal(self.target, "keenetic-mcp-dev"))


class FakeRouter:
    """The RouterClient methods the installer uses, with canned answers."""

    def __init__(self, ndns=("", ""), mappings=None):
        self._ndns = ndns
        self.mappings = dict(mappings or {})
        self.posted = []

    def ndns(self):
        return self._ndns

    def proxy(self, name):
        return self.mappings.get(name)

    def post(self, commands):
        self.posted.append(commands)
        for cmd in commands:
            for name, entry in cmd.get("ip", {}).get("http", {}).get("proxy", {}).items():
                if entry.get("no"):
                    self.mappings.pop(name, None)
                else:
                    self.mappings[name] = entry
        return [{} for _ in commands]

    def lan_address(self):
        return "192.168.1.1"


def mapping(host, port):
    return {"upstream": {"proto": "http", "upstream": host, "port": port}}


class InstalledCopyTests(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.opt = os.path.join(self.tmp, "opt")
        self.target = os.path.join(self.opt, "keenetic-mcp-dev")
        self.init_dir = os.path.join(self.tmp, "init.d")
        write(os.path.join(self.target, "core.py"), 'VERSION = "2.10.0"\n')
        write(os.path.join(self.target, ".env"),
              "KEENETIC_HOST=http://127.0.0.1:79\nMCP_PORT=9585\nMCP_SECRET=abc\n"
              "MCP_PROXY_NAME=keenetic-mcp-dev\n")
        write(os.path.join(self.target, "watch_rules.json"), '{"rules": []}\n')
        write(os.path.join(self.target + ".prev", "core.py"), 'VERSION = "2.9.9"\n')
        write(os.path.join(self.init_dir, "S99keenetic-mcp-dev"), "#!/bin/sh\n")
        self.said = []

    def installer(self, mode, router):
        args = installer.parse_args(["--mode", mode, "--target", self.target,
                                     "--name", "keenetic-mcp-dev", "--yes"])
        inst = Recorder(args, prompt=Silent(), init_dir=self.init_dir, out=self.said.append)
        inst.router = lambda *a, **k: router
        return inst

    def test_uninstall_moves_settings_and_removes_everything(self):
        router = FakeRouter(mappings={"keenetic-mcp-dev": mapping("127.0.0.1", 9585)})
        inst = self.installer("uninstall", router)
        self.assertEqual(inst.run(), 0)
        self.assertEqual(inst.init_calls, ["stop"])
        self.assertFalse(os.path.exists(os.path.join(self.init_dir, "S99keenetic-mcp-dev")))
        self.assertFalse(os.path.exists(self.target))
        self.assertFalse(os.path.exists(self.target + ".prev"))
        saved = [d for d in os.listdir(self.opt) if d.startswith("keenetic-mcp-dev-config-")]
        self.assertEqual(len(saved), 1)
        self.assertRegex(saved[0], r"^keenetic-mcp-dev-config-\d{8}-\d{4}$")
        self.assertEqual(sorted(os.listdir(os.path.join(self.opt, saved[0]))),
                         [".env", "watch_rules.json"])
        self.assertEqual(len(router.posted), 1)
        self.assertEqual(router.posted[0][0],
                         {"ip": {"http": {"proxy": {"keenetic-mcp-dev": {"no": True}}}}})
        self.assertNotIn("keenetic-mcp-dev", router.mappings)

    def test_uninstall_keeps_a_mapping_that_points_elsewhere(self):
        router = FakeRouter(mappings={"keenetic-mcp-dev": mapping("192.0.2.10", 8123)})
        self.assertEqual(self.installer("uninstall", router).run(), 0)
        self.assertEqual(router.posted, [])
        self.assertIn("keenetic-mcp-dev", router.mappings)
        self.assertFalse(os.path.exists(self.target))

    def test_publish_without_keendns_points_to_publish(self):
        router = FakeRouter(ndns=("", ""))
        inst = self.installer("publish", router)
        self.assertIsNone(inst.publish_step(router, "keenetic-mcp-dev", 9585))
        self.assertEqual(router.posted, [])
        hint = "KM_NAME=keenetic-mcp-dev sh %s --publish" % os.path.join(self.target, "install.sh")
        self.assertTrue(any("KeenDNS is not set up" in s and hint in s for s in self.said),
                        self.said)

    def test_publish_does_not_overwrite_a_foreign_mapping_by_default(self):
        router = FakeRouter(ndns=("myrouter", "keenetic.link"),
                            mappings={"keenetic-mcp-dev": mapping("192.0.2.10", 8123)})
        inst = self.installer("publish", router)
        self.assertIsNone(inst.publish_step(router, "keenetic-mcp-dev", 9585))
        self.assertEqual(router.posted, [])
        self.assertEqual(router.mappings["keenetic-mcp-dev"], mapping("192.0.2.10", 8123))

    def test_publish_writes_and_checks(self):
        router = FakeRouter(ndns=("myrouter", "keenetic.link"))
        inst = self.installer("publish", router)
        self.assertEqual(inst.publish_step(router, "keenetic-mcp-dev", 9585),
                         "https://keenetic-mcp-dev.myrouter.keenetic.link")
        self.assertEqual(router.posted, [installer.keendns_payload("keenetic-mcp-dev", 9585)])

    def test_rerun_uses_the_installed_script(self):
        inst = self.installer("show-url", FakeRouter())
        self.assertEqual(inst.rerun("--uninstall"), "KM_NAME=keenetic-mcp-dev sh %s --uninstall"
                         % os.path.join(self.target, "install.sh"))
        args = installer.parse_args(["--mode", "show-url", "--target", "/opt/keenetic-mcp"])
        # The target goes through os.path.abspath: /opt/keenetic-mcp on the
        # router, a drive-letter path when the test runs on Windows.
        self.assertEqual(installer.Installer(args).rerun("--show-url"),
                         "sh %s --show-url" % os.path.join(os.path.abspath("/opt/keenetic-mcp"),
                                                           "install.sh"))


class RunInitTests(unittest.TestCase):

    def test_init_script_runs_detached_from_the_terminal(self):
        with tempfile.TemporaryDirectory() as tmp:
            write(os.path.join(tmp, "S99keenetic-mcp-dev"), "#!/bin/sh\n")
            args = installer.parse_args(["--mode", "show-url", "--target", "/opt/keenetic-mcp-dev",
                                         "--name", "keenetic-mcp-dev"])
            inst = installer.Installer(args, init_dir=tmp, out=lambda *a: None)
            with mock.patch("installer.subprocess.run") as run:
                for action in ("stop", "start"):
                    inst.run_init(action)
        self.assertEqual(run.call_count, 2)
        for call, action in zip(run.call_args_list, ("stop", "start")):
            self.assertEqual(call.args, ([os.path.join(tmp, "S99keenetic-mcp-dev"), action],))
            self.assertEqual(call.kwargs, {"stdin": subprocess.DEVNULL,
                                           "start_new_session": True, "check": False})

    def test_missing_init_script_is_not_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            args = installer.parse_args(["--mode", "show-url", "--target", "/opt/x",
                                         "--name", "x"])
            inst = installer.Installer(args, init_dir=tmp, out=lambda *a: None)
            with mock.patch("installer.subprocess.run") as run:
                inst.run_init("stop")
        run.assert_not_called()


class InstallShellTests(unittest.TestCase):

    def test_git_message_matches_installer(self):
        text = read(os.path.join(ROOT, "install.sh"))
        m = re.search(r'^GIT_MSG="(.*)"$', text, re.M)
        self.assertIsNotNone(m)
        shell = (m.group(1).replace("$TARGET", "/opt/keenetic-mcp")
                 .replace("$NAME", "keenetic-mcp").replace("$REPO", "st412m/keenetic-mcp"))
        self.assertEqual(shell, installer.git_refusal("/opt/keenetic-mcp", "keenetic-mcp"))
        self.assertIn("https://github.com/st412m/keenetic-mcp/blob/main/docs/installation.md"
                      "#switching-from-git", shell)

    def test_install_sh_ships_in_release_and_from_dir_copy(self):
        needed = ("install.sh", "installer.py", "init.d/S99keenetic-mcp")
        # Release tarball: nothing needed is export-ignore'd.
        for line in read(os.path.join(ROOT, ".gitattributes")).splitlines():
            parts = line.split()
            if "export-ignore" in parts[1:]:
                pattern = parts[0].rstrip("/")
                for path in needed:
                    self.assertFalse(path == pattern or path.startswith(pattern + "/")
                                     or fnmatch.fnmatch(path, parts[0]), (line, path))
        # --from-dir: the copy made with install.sh's own ignore list keeps them.
        text = read(os.path.join(ROOT, "install.sh"))
        m = re.search(r"ignore_patterns\(([^)]*)\)", text)
        patterns = ast.literal_eval("(%s,)" % m.group(1))
        self.assertLessEqual({".git", ".env", "__pycache__", "CLAUDE.md", ".claude",
                              ".ruff_cache", ".pytest_cache", ".venv"}, set(patterns))
        with tempfile.TemporaryDirectory() as tmp:
            dst = os.path.join(tmp, "copy")
            shutil.copytree(ROOT, dst, ignore=shutil.ignore_patterns(*patterns))
            for path in needed:
                self.assertTrue(os.path.isfile(os.path.join(dst, path)), path)
            self.assertFalse(os.path.exists(os.path.join(dst, ".git")))
            for name in ("CLAUDE.md", ".claude", ".ruff_cache", ".pytest_cache", ".venv"):
                self.assertFalse(os.path.exists(os.path.join(dst, name)), name)

    def test_gitattributes_forces_lf(self):
        lines = read(os.path.join(ROOT, ".gitattributes")).splitlines()
        self.assertIn("*.sh text eol=lf", lines)
        self.assertIn("init.d/* text eol=lf", lines)

    def run_install_sh(self, from_dir):
        env = dict(os.environ, KM_NAME="km-test-never-installed", KM_PORT="9599")
        return subprocess.run(["sh", os.path.join(ROOT, "install.sh"), "--from-dir", from_dir],
                              capture_output=True, text=True, env=env, timeout=30)

    def make_source(self, tmp, crlf):
        src = os.path.join(tmp, "src")
        eol = "\r\n" if crlf else "\n"
        write(os.path.join(src, "install.sh"), "#!/bin/sh" + eol)
        write(os.path.join(src, "init.d", "S99keenetic-mcp"), "#!/bin/sh\n")
        return src

    @unittest.skipUnless(os.name == "posix" and shutil.which("sh"), "needs a POSIX sh")
    def test_from_dir_with_crlf_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = self.make_source(tmp, crlf=True)
            r = self.run_install_sh(src)
        self.assertEqual(r.returncode, 1)
        self.assertIn("install.sh has Windows line endings (CR)", r.stderr)
        self.assertIn("sed -i 's/\\r$//'", r.stderr)
        self.assertEqual(r.stderr.count("\n"), 1, r.stderr)
        self.assertNotIn("\r", r.stderr)

    @unittest.skipUnless(os.name == "posix" and shutil.which("sh"), "needs a POSIX sh")
    def test_from_dir_with_lf_passes_the_check(self):
        if os.path.exists("/opt/bin/opkg"):
            self.skipTest("Entware present: the next step would act on this machine")
        with tempfile.TemporaryDirectory() as tmp:
            src = self.make_source(tmp, crlf=False)
            r = self.run_install_sh(src)
        self.assertEqual(r.returncode, 1)
        self.assertIn("Install Entware first", r.stderr)

    def test_installer_contract(self):
        text = read(os.path.join(ROOT, "install.sh"))
        for flag in ("--mode", "--target", "--staged", "--name", "--port"):
            self.assertIn(flag, text)
        args = installer.parse_args(["--mode", "install", "--target", "/opt/x",
                                     "--staged", "/opt/x.new", "--name", "x",
                                     "--port", "9585", "--yes", "--local"])
        self.assertTrue(args.yes and args.local)


if __name__ == "__main__":
    unittest.main()
