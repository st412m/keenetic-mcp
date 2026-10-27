#!/usr/bin/env python3
"""keenetic-mcp installer: install, update, uninstall, show-url, publish.

install.sh stages a release in <target>.new and starts this file from there
with --mode install; for --uninstall, --show-url and --publish it starts the
copy installed in <target>. Standard library and this repository's modules
only.

    installer.py --mode install|update|uninstall|show-url|publish
                 --target DIR [--staged DIR] --name NAME --port PORT
                 [--yes] [--local]

install and update are one entry point: an existing <target> is updated, a
missing one is installed. --local (the files came from install.sh
--from-dir) updates even when the version is unchanged. --yes takes the
default answer to every question, and confirms --uninstall.
"""

import argparse
import getpass
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import time
import traceback
import urllib.error
import urllib.request
from datetime import datetime

import core
from helpers import _rci_errors
from tools_config import keendns_entry
from tools_network import tool_get_mesh_nodes


MODES = ("install", "update", "uninstall", "show-url", "publish")
DEFAULT_NAME = "keenetic-mcp"
LOCAL_RCI = "http://127.0.0.1:79"
DEFAULT_LAN = "192.168.1.1"
INIT_DIR = "/opt/etc/init.d"
INIT_TEMPLATE = os.path.join("init.d", "S99keenetic-mcp")
# The only files carried from the old directory into the new one on update.
CARRY_OVER = (".env", "watch_rules.json")
VERIFY_SECONDS = 10
LOG_TAIL_LINES = 20

# A router address as typed: host name or IPv4, optional scheme and port.
_HOST_RE = re.compile(r"^(https?://)?[A-Za-z0-9.-]+(:\d{1,5})?/?$")

KEENDNS_MISSING = (
    "KeenDNS is not set up on this router. To reach the server from claude.ai, "
    "set up KeenDNS (or your own reverse proxy) and run: %s")


class InstallError(Exception):
    """One line for the user: what is wrong and what to do."""


def git_refusal(target, name):
    """Same text as GIT_MSG in install.sh."""
    return ("This is a git install. Update it with: cd %s && git pull --ff-only && "
            "/opt/etc/init.d/S99%s restart. To switch to the installer, see "
            "https://github.com/st412m/keenetic-mcp/blob/main/docs/installation.md"
            "#switching-from-git" % (target, name))


# --- files ------------------------------------------------------------------

def read_version(directory):
    """VERSION from <directory>/core.py, or None."""
    try:
        with open(os.path.join(directory, "core.py")) as f:
            m = re.search(r'^VERSION = "([^"]+)"', f.read(), re.M)
    except OSError:
        return None
    return m.group(1) if m else None


def read_env(path):
    """KEY=value lines, read the way core.load_env() reads them."""
    out = {}
    try:
        with open(path) as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    out[k.strip()] = v.strip()
    except OSError:
        pass
    return out


def new_secret():
    return secrets.token_hex(16)


def render_env(name, port, secret, host, user="", password=""):
    lines = ["KEENETIC_HOST=%s" % host]
    if password:
        lines.append("KEENETIC_USER=%s" % (user or "admin"))
        lines.append("KEENETIC_PASS=%s" % password)
    lines += [
        "MCP_SECRET=%s" % secret,
        "MCP_PORT=%d" % port,
        "MCP_PROXY_NAME=%s" % name,
        "BACKUP_MCP_INIT=%s/S99%s" % (INIT_DIR, name),
        "MCP_WATCH_STATE=/tmp/%s-watch.json" % name,
        "# all other settings: see .env.example",
    ]
    return "\n".join(lines) + "\n"


def write_env(path, text):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)
    os.chmod(path, 0o600)


def render_init(template, name, port):
    """The init script with its NAME= and PORT= lines set and LF line endings;
    nothing else changes."""
    template = template.replace("\r\n", "\n").replace("\r", "\n")
    out, hits = [], 0
    for line in template.splitlines(True):
        if line.startswith("NAME="):
            line, hits = 'NAME="%s"\n' % name, hits + 1
        elif line.startswith("PORT="):
            line, hits = "PORT=%d\n" % port, hits + 1
        out.append(line)
    if hits != 2:
        raise InstallError("%s has no NAME= and PORT= lines: this release cannot be "
                           "installed, use another one" % INIT_TEMPLATE)
    return "".join(out)


def copy_carry_over(old_dir, new_dir):
    """Copy (not move: the old directory stays complete for a rollback) the
    files listed in CARRY_OVER. Returns the names copied."""
    copied = []
    for name in CARRY_OVER:
        src = os.path.join(old_dir, name)
        if os.path.isfile(src):
            shutil.copy2(src, os.path.join(new_dir, name))
            copied.append(name)
    return copied


def port_in_use(port, tables=("/proc/net/tcp", "/proc/net/tcp6")):
    """Whether something listens on the TCP port, from /proc/net/tcp*."""
    for table in tables:
        try:
            with open(table) as f:
                rows = f.read().splitlines()[1:]
        except OSError:
            continue
        for row in rows:
            fields = row.split()
            if len(fields) < 4 or fields[3] != "0A":       # 0A = LISTEN
                continue
            try:
                if int(fields[1].rsplit(":", 1)[1], 16) == port:
                    return True
            except (IndexError, ValueError):
                continue
    return False


def upstream_of(mapping):
    """'host:port' of an 'ip http proxy' entry from the config tree, or None."""
    up = mapping.get("upstream") if isinstance(mapping, dict) else None
    if not isinstance(up, dict) or up.get("upstream") is None or up.get("port") is None:
        return None
    return "%s:%s" % (up.get("upstream"), up.get("port"))


def keendns_payload(name, port):
    """The RCI request that publishes this server via KeenDNS, then saves.
    The mapping body is the one set_keendns_mapping writes."""
    return [
        {"ip": {"http": {"proxy": {name: keendns_entry("127.0.0.1", str(port))}}}},
        {"system": {"configuration": {"save": {}}}},
    ]


# --- questions ----------------------------------------------------------------

YES_NO = {"y": True, "yes": True, "n": False, "no": False}
# Unrecognised answers before a question falls back to its default.
ATTEMPTS = 3


class Prompter:
    """Questions with the default in brackets. Enter takes the default; an
    answer that is not recognised is asked again, and after ATTEMPTS of them
    the default is taken with a line saying so. assume_yes (--yes) takes
    every default without asking."""

    def __init__(self, assume_yes=False):
        self.assume_yes = assume_yes

    def _input(self, text):
        try:
            return input(text)
        except EOFError:
            print()
            return ""
        except UnicodeDecodeError:
            # Bytes that are not text, e.g. half of a character erased with
            # Backspace: not an answer.
            return "�"

    def _retry(self, attempt, hint):
        if attempt < ATTEMPTS - 1:
            print(hint)

    def ask(self, question, default, valid=None, hint="Please enter a valid value."):
        if self.assume_yes:
            print("%s [%s]: %s" % (question, default, default))
            return default
        for attempt in range(ATTEMPTS):
            answer = self._input("%s [%s]: " % (question, default)).strip()
            if not answer:
                return default
            if valid is None or valid(answer):
                return answer
            self._retry(attempt, hint)
        print("No valid answer, taking the default: %s" % default)
        return default

    def confirm(self, question, default):
        hint = "Y/n" if default else "y/N"
        if self.assume_yes:
            print("%s [%s]: %s" % (question, hint, "y" if default else "n"))
            return default
        for attempt in range(ATTEMPTS):
            answer = self._input("%s [%s]: " % (question, hint)).strip().lower()
            if not answer:
                return default
            if answer in YES_NO:
                return YES_NO[answer]
            self._retry(attempt, "Please answer y or n.")
        print("No valid answer, taking the default: %s" % ("y" if default else "n"))
        return default

    def password(self, question):
        """Empty means skipped. assume_yes skips."""
        if self.assume_yes:
            return ""
        try:
            return getpass.getpass("%s: " % question)
        except EOFError:
            print()
            return ""


# --- router -----------------------------------------------------------------

class RouterClient:
    """RCI through core: same login rules as the server itself."""

    def __init__(self, host, user="", password=""):
        core.HOST = host.rstrip("/")
        core.USER = user or "admin"
        core.PASS = password or ""
        core.session_cookie = None
        core.auth_not_needed = False

    def login(self):
        return core.auth()

    def get(self, path):
        return json.loads(core._rci_get(path, timeout=15))

    def post(self, commands):
        return core.rci(commands, timeout=20)

    def lan_address(self):
        try:
            address = self.get("show/interface/Bridge0").get("address")
        except Exception:
            return None
        return address or None

    def ndns(self):
        """(name, domain) of the KeenDNS booking; empty strings when none."""
        data = self.get("show/ndns")
        if not isinstance(data, dict):
            return "", ""
        return str(data.get("name") or ""), str(data.get("domain") or "")

    def proxy(self, name):
        tree = self.get("ip/http/proxy")
        return tree.get(name) if isinstance(tree, dict) else None


def extender_login_ok(ip, password):
    """False only when the extender rejects the password; a network problem
    cannot tell, and counts as accepted."""
    user, old = core.USER, core.PASS
    core.USER, core.PASS = "admin", password
    try:
        core._auth_node(ip)
    except urllib.error.HTTPError as e:
        return e.code != 401
    except Exception:
        return True
    finally:
        core.USER, core.PASS = user, old
    return True


# --- the installer ------------------------------------------------------------

class Installer:

    def __init__(self, args, prompt=None, init_dir=INIT_DIR, out=print):
        self.mode = args.mode
        self.target = os.path.abspath(args.target)
        self.staged = os.path.abspath(args.staged) if args.staged else None
        self.name = args.name
        self.port = args.port
        self.local = args.local
        self.prompt = prompt or Prompter(args.yes)
        self.init_dir = init_dir
        self.say = out

    @property
    def init_path(self):
        return os.path.join(self.init_dir, "S99" + self.name)

    @property
    def log_path(self):
        return "/tmp/%s.log" % self.name

    def rerun(self, flag):
        """Command for --uninstall/--show-url/--publish, through the install.sh
        of the installed copy: /tmp does not survive a reboot."""
        prefix = "" if self.name == DEFAULT_NAME else "KM_NAME=%s " % self.name
        return "%ssh %s %s" % (prefix, os.path.join(self.target, "install.sh"), flag)

    def rollback_command(self):
        return "%s stop; mv %s %s.failed; mv %s.prev %s; %s start" % (
            self.init_path, self.target, self.target, self.target, self.target,
            self.init_path)

    # --- side effects, replaced in tests ---

    def router(self, host, user="", password=""):
        return RouterClient(host, user, password)

    def probe_local_rci(self):
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(LOCAL_RCI + "/rci/show/version", timeout=5):
                return True
        except OSError:
            return False

    def run_init(self, action):
        """The init script in a session of its own, stdin from /dev/null: the
        server it starts is not tied to the terminal the installer runs in."""
        if os.path.isfile(self.init_path):
            subprocess.run([self.init_path, action], stdin=subprocess.DEVNULL,
                           start_new_session=True, check=False)

    def server_answers(self, port, secret, seconds=VERIFY_SECONDS):
        url = "http://127.0.0.1:%d/%s" % (port, secret)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        deadline = time.time() + seconds
        while True:
            try:
                with opener.open(url, timeout=2) as resp:
                    if resp.status == 200:
                        return True
            except OSError:
                pass
            if time.time() >= deadline:
                return False
            time.sleep(1)

    def show_log_tail(self):
        try:
            with open(self.log_path) as f:
                tail = f.read().splitlines()[-LOG_TAIL_LINES:]
        except OSError:
            return
        self.say("--- last lines of %s ---" % self.log_path)
        for line in tail:
            self.say(line)
        self.say("---")

    def discard_staged(self):
        if self.staged and os.path.isdir(self.staged):
            shutil.rmtree(self.staged, ignore_errors=True)

    # --- entry ---

    def run(self):
        if self.mode in ("install", "update"):
            if os.path.isdir(os.path.join(self.target, ".git")):
                raise InstallError(git_refusal(self.target, self.name))
            if not self.staged or not os.path.isfile(os.path.join(self.staged, "core.py")):
                raise InstallError("nothing is staged to install: start the installer with install.sh")
            if os.path.isdir(self.target):
                return self.update()
            return self.install()
        if not os.path.isfile(os.path.join(self.target, ".env")):
            raise InstallError("%s is not installed in %s" % (self.name, self.target))
        if self.mode == "uninstall":
            return self.uninstall()
        if self.mode == "show-url":
            return self.show_url()
        return self.publish()

    # --- install ---

    def install(self):
        version = read_version(self.staged) or "?"
        self.say("Installing keenetic-mcp %s into %s" % (version, self.target))
        host, user, password, router = self.connect()
        if not password:
            password = self.extender_password()
            user = "admin" if password else ""
        port = self.choose_port(self.port)
        secret = new_secret()
        write_env(os.path.join(self.staged, ".env"),
                  render_env(self.name, port, secret, host, user, password))
        os.rename(self.staged, self.target)
        self.install_init(port)
        self.run_init("start")
        if not self.server_answers(port, secret):
            self.show_log_tail()
            raise InstallError("the server does not answer on port %d: see %s, fix the "
                               "cause, then run %s start" % (port, self.log_path, self.init_path))
        public = self.publish_step(router, self.name, port)
        lan = self.lan_ip(host, router)
        self.say("")
        self.say("keenetic-mcp %s is running." % version)
        self.say("  LAN:       http://%s:%d/%s" % (lan, port, secret))
        if public:
            self.say("  Internet:  %s/%s" % (public, secret))
            self.say("Connect: claude.ai → Settings → Connectors → Add custom connector → paste the Internet URL.")
        self.say("Settings:  %s" % os.path.join(self.target, ".env"))
        self.say("Update:    run the install command again. Uninstall: %s" % self.rerun("--uninstall"))
        return 0

    def connect(self):
        """(KEENETIC_HOST, user, password, router) for the new .env."""
        if self.probe_local_rci():
            self.say("Local RCI answers: no admin password needed.")
            return LOCAL_RCI, "", "", self.router(LOCAL_RCI)
        self.say("Local RCI (%s) does not answer: the server will log in over the LAN." % LOCAL_RCI)
        if self.prompt.assume_yes:
            raise InstallError("the router asks for the admin password and --yes cannot "
                               "answer that: run the installer without --yes")
        address = self.prompt.ask(
            "Router LAN address", DEFAULT_LAN, valid=_HOST_RE.match,
            hint="Please enter an address such as %s." % DEFAULT_LAN)
        host = address if address.startswith(("http://", "https://")) else "http://" + address
        for _ in range(3):
            password = self.prompt.password("Admin password for %s" % host)
            if not password:
                raise InstallError("no password given: run the installer again when you have it")
            router = self.router(host, "admin", password)
            try:
                router.login()
                return host, "admin", password, router
            except core.RouterAuthError as e:
                self.say("Login failed: %s" % e)
        raise InstallError("could not log in to %s: check the address and the password, "
                           "then run the installer again" % host)

    def extender_password(self):
        """Same discovery as get_mesh_nodes. Empty when there are no extenders
        or the question is skipped."""
        try:
            nodes = json.loads(tool_get_mesh_nodes({}))
        except Exception:
            return ""
        extenders = [n for n in nodes if isinstance(n, dict) and n.get("role") == "extender"]
        if not extenders:
            return ""
        probe = next((n["ip"] for n in extenders if n.get("active") and n.get("ip")), None)
        for _ in range(3):
            password = self.prompt.password(
                "Extenders found. Admin password lets the server read their logs; Enter to skip")
            if not password:
                return ""
            if not probe or extender_login_ok(probe, password):
                return password
            self.say("The extender %s rejected the password." % probe)
        return ""

    def choose_port(self, port):
        if not port_in_use(port):
            return port
        free = port + 1
        while free < 65535 and port_in_use(free):
            free += 1
        self.say("Port %d is already in use." % port)

        def usable(answer):
            return answer.isdigit() and 1 <= int(answer) <= 65535 and not port_in_use(int(answer))
        return int(self.prompt.ask("Port for the server", str(free), valid=usable,
                                   hint="Please enter a free port number (1-65535)."))

    def install_init(self, port):
        with open(os.path.join(self.target, INIT_TEMPLATE)) as f:
            text = render_init(f.read(), self.name, port)
        os.makedirs(self.init_dir, exist_ok=True)
        tmp = self.init_path + ".tmp"
        with open(tmp, "w") as f:
            f.write(text)
        os.chmod(tmp, 0o755)
        os.replace(tmp, self.init_path)

    def lan_ip(self, host, router):
        m = re.match(r"^https?://([^/:]+)", host)
        if m and m.group(1) not in ("127.0.0.1", "localhost"):
            return m.group(1)
        return (router.lan_address() if router else None) or "<router LAN address>"

    # --- KeenDNS ---

    def publish_step(self, router, proxy_name, port):
        """Publish via KeenDNS if the router has a booking and the user agrees.
        Returns the https URL without the secret, or None."""
        try:
            ndns_name, domain = router.ndns()
            existing = router.proxy(proxy_name)
        except Exception as e:
            self.say("Could not read the KeenDNS settings (%s). To publish later: %s"
                     % (e, self.rerun("--publish")))
            return None
        if not (ndns_name and domain):
            self.say(KEENDNS_MISSING % self.rerun("--publish"))
            return None
        public = "https://%s.%s.%s" % (proxy_name, ndns_name, domain)
        ours = "127.0.0.1:%d" % port
        if existing:
            current = upstream_of(existing)
            if current == ours:
                self.say("Published as %s" % public)
                return public
            self.say("KeenDNS mapping '%s' already exists and points to %s."
                     % (proxy_name, current or "an unknown upstream"))
            if not self.prompt.confirm("Point it at this server instead?", False):
                return None
        elif not self.prompt.confirm(
                "Publish the server on the internet as %s so claude.ai can reach it?" % public,
                True):
            return None
        try:
            errors = _rci_errors(router.post(keendns_payload(proxy_name, port)))
            landed = upstream_of(router.proxy(proxy_name)) == ours
        except Exception as e:
            errors, landed = [str(e)], False
        if errors or not landed:
            self.say("KeenDNS publishing did not take effect (%s). Try again with: %s"
                     % (errors or "mapping not found after writing", self.rerun("--publish")))
            return None
        self.say("Published as %s" % public)
        return public

    # --- update ---

    def update(self):
        old = read_version(self.target) or "?"
        new = read_version(self.staged) or "?"
        if not self.local and old == new:
            self.say("Already up to date (%s)" % new)
            self.discard_staged()
            return 0
        self.say("Updating %s → %s" % (old, new))
        copy_carry_over(self.target, self.staged)
        env = read_env(os.path.join(self.staged, ".env"))
        port = _int(env.get("MCP_PORT"), self.port)
        secret = env.get("MCP_SECRET", core.SECRET)
        prev = self.target + ".prev"
        self.run_init("stop")
        if os.path.lexists(prev):
            shutil.rmtree(prev)
        os.rename(self.target, prev)
        os.rename(self.staged, self.target)
        self.install_init(port)
        self.run_init("start")
        if not self.server_answers(port, secret):
            self.show_log_tail()
            raise InstallError("the server does not answer after the update. Roll back with: %s"
                               % self.rollback_command())
        self.say("Updated to %s. The previous version is in %s" % (new, prev))
        return 0

    # --- installed copy ---

    def installed(self):
        """(env, router, port, proxy name) of the installed copy."""
        env = read_env(os.path.join(self.target, ".env"))
        router = self.router(env.get("KEENETIC_HOST", LOCAL_RCI),
                             env.get("KEENETIC_USER", ""), env.get("KEENETIC_PASS", ""))
        port = _int(env.get("MCP_PORT"), self.port)
        proxy_name = env.get("MCP_PROXY_NAME") or self.name
        return env, router, port, proxy_name

    def uninstall(self):
        if self.prompt.assume_yes:
            self.say("Removing %s from %s (--yes)" % (self.name, self.target))
        elif not self.prompt.confirm("Remove %s from %s?" % (self.name, self.target), False):
            self.say("Nothing removed.")
            return 0
        env, router, port, proxy_name = self.installed()
        try:
            mapping = router.proxy(proxy_name)
        except Exception as e:
            mapping = None
            self.say("Could not read the KeenDNS mappings (%s); check them in the web interface."
                     % e)
        if upstream_of(mapping) == "127.0.0.1:%d" % port and self.prompt.confirm(
                "Remove the KeenDNS mapping '%s'?" % proxy_name, True):
            try:
                errors = _rci_errors(router.post([
                    {"ip": {"http": {"proxy": {proxy_name: {"no": True}}}}},
                    {"system": {"configuration": {"save": {}}}},
                ]))
            except Exception as e:
                errors = [str(e)]
            if errors:
                self.say("KeenDNS mapping '%s' was not removed (%s); remove it in the web "
                         "interface." % (proxy_name, errors))
        self.run_init("stop")
        if os.path.isfile(self.init_path):
            os.remove(self.init_path)
        kept = [n for n in CARRY_OVER if os.path.isfile(os.path.join(self.target, n))]
        if kept:
            saved = os.path.join(os.path.dirname(self.target), "%s-config-%s"
                                 % (self.name, datetime.now().strftime("%Y%m%d-%H%M")))
            os.makedirs(saved, exist_ok=True)
            for n in kept:
                shutil.move(os.path.join(self.target, n), os.path.join(saved, n))
            self.say("Settings saved in %s" % saved)
        for d in (self.target, self.target + ".prev"):
            shutil.rmtree(d, ignore_errors=True)
        self.say("%s removed. Python and curl stay installed." % self.name)
        return 0

    def show_url(self):
        env, router, port, proxy_name = self.installed()
        secret = env.get("MCP_SECRET", core.SECRET)
        self.say("LAN:       http://%s:%d/%s"
                 % (self.lan_ip(env.get("KEENETIC_HOST", LOCAL_RCI), router), port, secret))
        try:
            ndns_name, domain = router.ndns()
            mapping = router.proxy(proxy_name)
        except Exception as e:
            self.say("Internet:  could not read the KeenDNS settings (%s)" % e)
            return 0
        if ndns_name and domain and upstream_of(mapping) == "127.0.0.1:%d" % port:
            self.say("Internet:  https://%s.%s.%s/%s" % (proxy_name, ndns_name, domain, secret))
        else:
            self.say("Internet:  not published via KeenDNS (to publish: %s)"
                     % self.rerun("--publish"))
        return 0

    def publish(self):
        env, router, port, proxy_name = self.installed()
        public = self.publish_step(router, proxy_name, port)
        if public:
            self.say("Full URL with the secret: %s" % self.rerun("--show-url"))
        return 0


def _int(value, default):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def parse_args(argv=None):
    p = argparse.ArgumentParser(
        description="keenetic-mcp installer. Normally started by install.sh.")
    p.add_argument("--mode", choices=MODES, default="install")
    p.add_argument("--target", required=True)
    p.add_argument("--staged")
    p.add_argument("--name", default=DEFAULT_NAME)
    p.add_argument("--port", type=int, default=9584)
    p.add_argument("--yes", action="store_true")
    p.add_argument("--local", action="store_true")
    return p.parse_args(argv)


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    installer = Installer(parse_args(argv))
    try:
        return installer.run()
    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
        return 130
    except InstallError as e:
        print("Error: %s" % e, file=sys.stderr)
        return 1
    except Exception as e:
        if os.environ.get("KM_DEBUG") == "1":
            traceback.print_exc()
        print("Error: %s: %s. Run again with KM_DEBUG=1 for details."
              % (type(e).__name__, e), file=sys.stderr)
        return 1
    finally:
        installer.discard_staged()


if __name__ == "__main__":
    sys.exit(main())
