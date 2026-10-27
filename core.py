import json
import hashlib
import urllib.request
import urllib.error
import os
import threading

HOST = "http://127.0.0.1:79"
USER = "admin"
PASS = ""
SECRET = "changeme"
PORT = 9584
PROXY_NAME = "keenetic-mcp"
VERSION = "2.10.0"

# Backup config
BACKUP_ENABLED = False
BACKUP_SCHEDULE = "0 11 * * 0"
BACKUP_PATH = "/tmp/keenetic-backup"
BACKUP_KEEP = 0
BACKUP_RSYNC_HOST = ""
BACKUP_RSYNC_USER = ""
BACKUP_RSYNC_KEY = ""
BACKUP_RSYNC_PATH = ""

# The scheduled rsync run also backs up this server's own files: .env,
# watch_rules.json and the Entware init script. Neither a release nor
# `git pull` restores them. Mirror plus dated snapshot on change; see the
# header in backup.py. The rsync private key is not in the set.
BACKUP_MCP_CONFIG = True
BACKUP_MCP_INIT = "/opt/etc/init.d/S99keenetic-mcp"

session_cookie = None

# Set when GET /auth answered without asking for a login (anything but a 401,
# and no network error) - the local RCI on 127.0.0.1:79 answers 403. While it
# is set, requests go out without a cookie and without a fresh /auth before
# each one. A 401 on any request clears it and takes the normal login path.
auth_not_needed = False

PASSWORD_NEEDED = ("Router asks for a password: set KEENETIC_HOST=http://<router LAN "
                   "address> and KEENETIC_PASS in .env")


class RouterAuthError(Exception):
    """The router could not be reached or would not let this server in. The
    message is a complete sentence for the user; tools return it as-is."""

# One RCI conversation at a time. Until 2.7.0 there was effectively a single
# caller and the shared session_cookie was safe by accident; the watcher thread
# now polls the router while the HTTP server may be serving a request. Two
# threads re-authenticating at once would overwrite each other's cookie and one
# of them would get a 401 it did not deserve. RLock, because rci() calls auth().
#
# 2.7.1: the watcher no longer takes this lock. It authenticates as its own
# client and keeps its own cookie behind its own private lock, so it never
# touches session_cookie and has nothing to serialise with. The lock was
# correct but the contention was brutal - 'show log' takes 6-7 s on a KN-1010
# and the watcher polls it every 10 s, so a lock-sharing watcher held this two
# thirds of the time and any server request landing inside a poll waited it
# out. See the header of watcher.py. The lock stays: it still guards the
# server's own calls, and the guarantee is needed the moment a second caller
# appears here.
rci_lock = threading.RLock()

# Objects the write tools must never touch. Populated in load_env() from the
# MCP_PROTECTED_* env vars, plus automatic self-protection (own port /
# upstream / proxy name) so a config mistake can never sever this server's
# own channel.
PROTECTED_PORTS = set()
PROTECTED_PROXY_NAMES = set()
PROTECTED_UPSTREAMS = set()

# Plain-HTTP tool route: GET /<SECRET>/tool/<n>?arg=value
# Lets Home Assistant (rest_command / rest sensors / command_line) call tools
# without speaking MCP. Read-only by default: tools that change router state
# are refused unless named explicitly in MCP_HTTP_TOOL_ALLOWLIST.
HTTP_TOOLS_ENABLED = True
HTTP_TOOL_ALLOWLIST = set()

# Watcher: a background thread polls the router locally and makes an outbound
# HTTP call when a rule matches. Rules live in a JSON file on the router; see
# watcher.py. Disabled in effect when the rules file is absent.
#
# The watcher reads the router over its own RCI session against KEENETIC_HOST,
# with the same credentials; there is nothing extra to configure for it.
WATCH_ENABLED = True
WATCH_RULES = "watch_rules.json"
WATCH_STATE = "/tmp/keenetic-mcp-watch.json"
WATCH_INTERVAL = 10


def _csv(value):
    return [x.strip() for x in str(value or "").split(",") if x.strip()]


def load_env():
    global HOST, USER, PASS, SECRET, PORT, PROXY_NAME
    global BACKUP_ENABLED, BACKUP_SCHEDULE, BACKUP_PATH, BACKUP_KEEP
    global BACKUP_RSYNC_HOST, BACKUP_RSYNC_USER, BACKUP_RSYNC_KEY, BACKUP_RSYNC_PATH
    global BACKUP_MCP_CONFIG, BACKUP_MCP_INIT
    global PROTECTED_PORTS, PROTECTED_PROXY_NAMES, PROTECTED_UPSTREAMS
    global HTTP_TOOLS_ENABLED, HTTP_TOOL_ALLOWLIST
    global WATCH_ENABLED, WATCH_RULES, WATCH_STATE, WATCH_INTERVAL

    env_file = os.path.join(os.path.dirname(__file__), ".env")
    if os.path.exists(env_file):
        with open(env_file) as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    os.environ[k.strip()] = v.strip()

    HOST = os.environ.get("KEENETIC_HOST", HOST)
    USER = os.environ.get("KEENETIC_USER", USER)
    PASS = os.environ.get("KEENETIC_PASS", PASS)
    SECRET = os.environ.get("MCP_SECRET", SECRET)
    PORT = int(os.environ.get("MCP_PORT", str(PORT)))
    PROXY_NAME = os.environ.get("MCP_PROXY_NAME", PROXY_NAME).strip() or PROXY_NAME

    BACKUP_ENABLED = os.environ.get("BACKUP_ENABLED", "false").lower() == "true"
    BACKUP_SCHEDULE = os.environ.get("BACKUP_SCHEDULE", BACKUP_SCHEDULE)
    BACKUP_PATH = os.environ.get("BACKUP_PATH", BACKUP_PATH)
    BACKUP_KEEP = int(os.environ.get("BACKUP_KEEP", str(BACKUP_KEEP)))
    BACKUP_RSYNC_HOST = os.environ.get("BACKUP_RSYNC_HOST", "")
    BACKUP_RSYNC_USER = os.environ.get("BACKUP_RSYNC_USER", "")
    BACKUP_RSYNC_KEY = os.environ.get("BACKUP_RSYNC_KEY", "")
    BACKUP_RSYNC_PATH = os.environ.get("BACKUP_RSYNC_PATH", "")
    BACKUP_MCP_CONFIG = os.environ.get("BACKUP_MCP_CONFIG", "true").lower() == "true"
    BACKUP_MCP_INIT = os.environ.get("BACKUP_MCP_INIT", BACKUP_MCP_INIT)

    # Protected objects for the write tools. The MCP's own port, its
    # 127.0.0.1:<port> upstream and its own proxy name (MCP_PROXY_NAME) are
    # always protected; everything else is opt-in via MCP_PROTECTED_*.
    PROTECTED_PORTS = {PORT}
    for p in _csv(os.environ.get("MCP_PROTECTED_PORTS", "")):
        try:
            PROTECTED_PORTS.add(int(p))
        except ValueError:
            pass

    PROTECTED_PROXY_NAMES = {PROXY_NAME.lower()}
    PROTECTED_PROXY_NAMES.update(
        n.lower() for n in _csv(os.environ.get("MCP_PROTECTED_PROXY_NAMES", "")))

    PROTECTED_UPSTREAMS = {("127.0.0.1", PORT)}
    for u in _csv(os.environ.get("MCP_PROTECTED_UPSTREAMS", "")):
        host, sep, port = u.rpartition(":")
        if sep:
            try:
                PROTECTED_UPSTREAMS.add((host, int(port)))
            except ValueError:
                pass

    HTTP_TOOLS_ENABLED = os.environ.get("MCP_HTTP_TOOLS", "true").lower() == "true"
    # Named here, a tool is served over plain HTTP even if it mutates state.
    # Empty (the default) means: every read-only tool, no mutating ones.
    HTTP_TOOL_ALLOWLIST = set(_csv(os.environ.get("MCP_HTTP_TOOL_ALLOWLIST", "")))

    WATCH_ENABLED = os.environ.get("MCP_WATCH", "true").lower() == "true"
    WATCH_RULES = os.environ.get("MCP_WATCH_RULES", WATCH_RULES)
    WATCH_STATE = os.environ.get("MCP_WATCH_STATE", WATCH_STATE)
    try:
        WATCH_INTERVAL = max(2, int(os.environ.get("MCP_WATCH_INTERVAL", str(WATCH_INTERVAL))))
    except ValueError:
        pass


def auth():
    with rci_lock:
        return _auth_locked()


def _unreachable(e):
    reason = getattr(e, "reason", None) or e
    return "Cannot reach the router at %s (%s): check KEENETIC_HOST in .env" % (HOST, reason)


def _auth_locked():
    """True after a login, False when the router does not ask for one.
    Raises RouterAuthError when it asks and the login cannot be done."""
    global session_cookie, auth_not_needed
    req = urllib.request.Request(f"{HOST}/auth")
    try:
        urllib.request.urlopen(req)
    except urllib.error.HTTPError as e:
        if e.code != 401:
            auth_not_needed = True
            return False
        auth_not_needed = False
        if not PASS:
            raise RouterAuthError(PASSWORD_NEEDED)
        realm = e.headers.get("X-NDM-Realm", "")
        challenge = e.headers.get("X-NDM-Challenge", "")
        cookie_header = e.headers.get("Set-Cookie", "")
        session_cookie = cookie_header.split(";")[0] if cookie_header else ""
        md5_pass = hashlib.md5(f"{USER}:{realm}:{PASS}".encode()).hexdigest()
        sha256_hash = hashlib.sha256(f"{challenge}{md5_pass}".encode()).hexdigest()
        payload = json.dumps({"login": USER, "password": sha256_hash}).encode()
        req2 = urllib.request.Request(
            f"{HOST}/auth",
            data=payload,
            headers={"Content-Type": "application/json", "Cookie": session_cookie},
            method="POST"
        )
        try:
            resp = urllib.request.urlopen(req2)
        except urllib.error.HTTPError as e2:
            session_cookie = None
            raise RouterAuthError(
                "Router login failed at %s (HTTP %s): check KEENETIC_USER and "
                "KEENETIC_PASS in .env" % (HOST, e2.code))
        except OSError as e2:
            session_cookie = None
            raise RouterAuthError(_unreachable(e2))
        cookie2 = resp.headers.get("Set-Cookie", "")
        if cookie2:
            session_cookie = cookie2.split(";")[0]
        return True
    except OSError as e:
        raise RouterAuthError(_unreachable(e))
    auth_not_needed = True
    return False


def rci(commands, timeout=10):
    with rci_lock:
        return _rci_locked(commands, timeout)


def _rci_locked(commands, timeout=10):
    global session_cookie, auth_not_needed
    if not session_cookie and not auth_not_needed:
        auth()
    payload = json.dumps(commands).encode()

    def do_request():
        req = urllib.request.Request(
            f"{HOST}/rci/",
            data=payload,
            headers={"Content-Type": "application/json", "Cookie": session_cookie or ""},
            method="POST"
        )
        return urllib.request.urlopen(req, timeout=timeout)

    try:
        resp = do_request()
        return json.loads(resp.read())
    except urllib.error.HTTPError as e:
        if e.code == 401:
            session_cookie = None
            auth_not_needed = False
            auth()
            resp = do_request()
            return json.loads(resp.read())
        raise


def _auth_node(ip):
    """Authenticate on a mesh extender node and return session cookie."""
    req = urllib.request.Request(f"http://{ip}/auth")
    try:
        urllib.request.urlopen(req)
    except urllib.error.HTTPError as e:
        if e.code == 401:
            realm = e.headers.get("X-NDM-Realm", "")
            challenge = e.headers.get("X-NDM-Challenge", "")
            cookie = e.headers.get("Set-Cookie", "").split(";")[0]
            md5_pass = hashlib.md5(f"{USER}:{realm}:{PASS}".encode()).hexdigest()
            sha256_hash = hashlib.sha256(f"{challenge}{md5_pass}".encode()).hexdigest()
            payload = json.dumps({"login": USER, "password": sha256_hash}).encode()
            req2 = urllib.request.Request(
                f"http://{ip}/auth",
                data=payload,
                headers={"Content-Type": "application/json", "Cookie": cookie},
                method="POST"
            )
            resp = urllib.request.urlopen(req2)
            cookie2 = resp.headers.get("Set-Cookie", "").split(";")[0]
            return cookie2 or cookie
    return None


def _rci_node(ip, commands, timeout=15):
    """Execute RCI command on a specific mesh extender node."""
    cookie = _auth_node(ip)
    if not cookie:
        raise RuntimeError(f"Auth failed on {ip}")
    payload = json.dumps(commands).encode()
    req = urllib.request.Request(
        f"http://{ip}/rci/",
        data=payload,
        headers={"Content-Type": "application/json", "Cookie": cookie},
        method="POST"
    )
    resp = urllib.request.urlopen(req, timeout=timeout)
    return json.loads(resp.read())


def _rci_get(path, timeout=15):
    """GET /rci/<path>. Read-only by construction: there is no request body
    here, and writing to RCI requires a POST with one."""
    with rci_lock:
        return _rci_get_locked(path, timeout)


def _rci_get_locked(path, timeout=15):
    global session_cookie, auth_not_needed
    if not session_cookie and not auth_not_needed:
        auth()

    def do_request():
        req = urllib.request.Request(
            "%s/rci/%s" % (HOST, path),
            headers={"Cookie": session_cookie or ""},
            method="GET",
        )
        return urllib.request.urlopen(req, timeout=timeout)

    try:
        resp = do_request()
    except urllib.error.HTTPError as e:
        if e.code == 401:
            session_cookie = None
            auth_not_needed = False
            auth()
            resp = do_request()
        else:
            raise
    return resp.read().decode("utf-8", "replace")
