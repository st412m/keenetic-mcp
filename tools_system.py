import gzip
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.request
from datetime import datetime

import core
from backup import backup_mcp_config, do_backup, rsync_to_remote, syslog
from core import VERSION, _rci_get, rci
from helpers import (_dhcp_host_entry, _hotspot_access_entry, _intent_error,
    _known_host_entry, _rci_errors, _save_config)
from tools_network import tool_get_log


def _now_str():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


# --- latest release on GitHub ----------------------------------------------
#
# A background thread asks GitHub once a day which release is the latest and
# keeps the answer in memory. get_system_info only reads that cache: the tool
# itself never calls out. MCP_RELEASE_CHECK=false keeps the thread from
# starting.

RELEASE_URL = "https://api.github.com/repos/st412m/keenetic-mcp/releases/latest"
RELEASE_FIRST_DELAY = 60
RELEASE_INTERVAL = 24 * 3600
RELEASE_TIMEOUT = 10

_release = {"latest_release": None, "checked_at": None, "error": None}
_release_lock = threading.Lock()


def fetch_latest_release():
    """tag_name of the latest release. Raises on any failure."""
    req = urllib.request.Request(RELEASE_URL,
                                 headers={"User-Agent": "keenetic-mcp/%s" % VERSION})
    with urllib.request.urlopen(req, timeout=RELEASE_TIMEOUT) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    tag = data.get("tag_name") if isinstance(data, dict) else None
    if not isinstance(tag, str) or not tag:
        raise ValueError("no tag_name in the answer")
    return tag


def check_release_once(fetch=None):
    """One check. A failed check records the error and keeps the last tag
    that was read successfully."""
    fetch = fetch or fetch_latest_release
    try:
        update = {"latest_release": fetch(), "error": None}
    except Exception as e:
        update = {"error": "%s: %s" % (type(e).__name__, e)}
        syslog("WARNING: release check failed: %s" % update["error"])
    update["checked_at"] = _now_str()
    with _release_lock:
        _release.update(update)


def release_check_loop(fetch=None, sleep=time.sleep):
    """Started as a daemon thread by server.py: first check RELEASE_FIRST_DELAY
    seconds after start, then every RELEASE_INTERVAL."""
    sleep(RELEASE_FIRST_DELAY)
    while True:
        check_release_once(fetch)
        sleep(RELEASE_INTERVAL)


_VERSION_RE = re.compile(r"([0-9]+)\.([0-9]+)\.([0-9]+)")


def parse_version(text):
    """'vX.Y.Z' or 'X.Y.Z' as a tuple of ints; None for anything else,
    a pre-release suffix included."""
    if not isinstance(text, str):
        return None
    m = _VERSION_RE.fullmatch(text[1:] if text.startswith("v") else text)
    return tuple(int(x) for x in m.groups()) if m else None


def release_info():
    """The release fields of get_system_info's mcp block. update_available
    is true only when the latest release is newer than this server, and null
    when either version cannot be compared."""
    if not core.RELEASE_CHECK:
        return {"release_check": "disabled"}
    with _release_lock:
        state = dict(_release)
    latest = state["latest_release"]
    out = {
        "latest_release": latest,
        "update_available": False,
        "release_checked_at": state["checked_at"],
    }
    if latest:
        latest_v, current_v = parse_version(latest), parse_version(VERSION)
        if latest_v is None or current_v is None:
            out["update_available"] = None
            out["release_compare"] = "unparsable"
        else:
            out["update_available"] = latest_v > current_v
    if state["error"]:
        out["release_check_error"] = state["error"]
    return out


def tool_get_system_info(args):
    result = rci({"show": {"version": {}, "system": {}}})
    extra = {"mcp_server_version": VERSION}
    uptime = result.get("show", {}).get("system", {}).get("uptime")
    try:
        secs = int(uptime)
        extra["uptime_human"] = "%dd %dh %dm" % (
            secs // 86400, secs % 86400 // 3600, secs % 3600 // 60)
        extra["boot_time"] = datetime.fromtimestamp(
            time.time() - secs).strftime("%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        pass
    extra.update(release_info())
    result["mcp"] = extra
    return json.dumps(result, ensure_ascii=False, indent=2)


def tool_run_ping(args):
    host = args.get("host", "").strip()
    if not host:
        return "Error: host required"
    count = min(int(args.get("count", 4)), 10)
    r = subprocess.run(
        ["ping", "-c", str(count), "-W", "2", host],
        capture_output=True, text=True, timeout=30
    )
    return r.stdout if r.stdout else r.stderr


def tool_register_client(args):
    mac = args.get("mac", "").lower().strip()
    name_val = args.get("name", "").strip()
    ip_val = args.get("ip", "").strip()
    if not mac or not name_val:
        return "Error: mac and name required"
    # Registration in KeeneticOS lives in the KnownHosts tree:
    #   known host <name> <mac>          (Core::KnownHosts)
    # NOT in `ip hotspot host`, which only manages access/policy/schedule
    # for hosts that are already known ("name" there is a read-only echo).
    name_before = _known_host_entry(mac)
    result = rci({"known": {"host": {"name": name_val, "mac": mac}}})
    errors = _rci_errors(result)
    name_after = _known_host_entry(mac)
    before = {"name": name_before}
    after = {"name": name_after}
    changed = name_before != name_after
    name_matches = bool(name_after) and name_after.get("name") == name_val
    intent_err = None
    if not errors and not name_matches:
        intent_err = _intent_error("name", name_val,
                                    name_after.get("name") if name_after else None)
    if errors or intent_err:
        save_attempted = (not errors and name_matches) or changed
        save_detail = _save_config() if save_attempted else None
        return json.dumps({
            "summary": f"register {mac} as '{name_val}'",
            "errors": errors,
            "intent_error": intent_err,
            "before": before,
            "after": after,
            "changed": changed,
            "matches_intent": name_matches,
            "save_attempted": save_attempted,
            "config_saved": bool(save_detail and save_detail["ok"]),
            "save_verified": bool(save_detail and save_detail["verified"]),
            "save_detail": save_detail,
        }, ensure_ascii=False, indent=2)
    ip_matches = True
    if ip_val:
        # Static DHCP binding: `ip dhcp host <mac> <ip>`
        ip_before = _dhcp_host_entry(mac)
        result_ip = rci({"ip": {"dhcp": {"host": {"mac": mac, "ip": ip_val}}}})
        errors = _rci_errors(result_ip)
        ip_after = _dhcp_host_entry(mac)
        before["ip"] = ip_before
        after["ip"] = ip_after
        changed = changed or (ip_before != ip_after)
        ip_matches = bool(ip_after) and ip_after.get("ip") == ip_val
        intent_err = None
        if not errors and not ip_matches:
            intent_err = _intent_error("ip", ip_val,
                                        ip_after.get("ip") if ip_after else None)
    matches_intent = name_matches and ip_matches
    save_attempted = (not errors and matches_intent) or changed
    save_detail = _save_config() if save_attempted else None
    if errors or intent_err:
        summary = f"registered {mac} as '{name_val}', but static IP failed"
    else:
        summary = f"registered {mac} as '{name_val}'" + (f" with IP {ip_val}" if ip_val else "")
    return json.dumps({
        "summary": summary,
        "errors": errors,
        "intent_error": intent_err,
        "before": before,
        "after": after,
        "changed": changed,
        "matches_intent": matches_intent,
        "save_attempted": save_attempted,
        "config_saved": bool(save_detail and save_detail["ok"]),
        "save_verified": bool(save_detail and save_detail["verified"]),
        "save_detail": save_detail,
    }, ensure_ascii=False, indent=2)


def tool_update_client(args):
    mac = args.get("mac", "").lower().strip()
    if not mac:
        return "Error: mac required"
    requested = {}
    before = {}
    after = {}
    changed = False
    if args.get("name"):
        name_val = args["name"].strip()
        name_before = _known_host_entry(mac)
        result = rci({"known": {"host": {"name": name_val, "mac": mac}}})
        errors = _rci_errors(result)
        name_after = _known_host_entry(mac)
        before["name"] = name_before
        after["name"] = name_after
        name_matches = bool(name_after) and name_after.get("name") == name_val
        intent_err = None
        if not errors and not name_matches:
            intent_err = _intent_error("name", name_val,
                                        name_after.get("name") if name_after else None)
        name_changed = name_before != name_after
        if errors or intent_err:
            save_attempted = (not errors and name_matches) or name_changed
            save_detail = _save_config() if save_attempted else None
            return json.dumps({
                "summary": f"update name for {mac}",
                "errors": errors,
                "intent_error": intent_err,
                "before": before,
                "after": after,
                "changed": name_changed,
                "matches_intent": name_matches,
                "save_attempted": save_attempted,
                "config_saved": bool(save_detail and save_detail["ok"]),
                "save_verified": bool(save_detail and save_detail["verified"]),
                "save_detail": save_detail,
            }, ensure_ascii=False, indent=2)
        changed = changed or name_changed
        requested["name"] = name_val
    if args.get("ip"):
        ip_val = args["ip"].strip()
        ip_before = _dhcp_host_entry(mac)
        result = rci({"ip": {"dhcp": {"host": {"mac": mac, "ip": ip_val}}}})
        errors = _rci_errors(result)
        ip_after = _dhcp_host_entry(mac)
        before["ip"] = ip_before
        after["ip"] = ip_after
        ip_matches = bool(ip_after) and ip_after.get("ip") == ip_val
        intent_err = None
        if not errors and not ip_matches:
            intent_err = _intent_error("ip", ip_val,
                                        ip_after.get("ip") if ip_after else None)
        ip_changed = ip_before != ip_after
        if errors or intent_err:
            total_changed = changed or ip_changed
            save_attempted = (not errors and ip_matches) or total_changed
            save_detail = _save_config() if save_attempted else None
            return json.dumps({
                "summary": f"update IP for {mac}",
                "errors": errors,
                "intent_error": intent_err,
                "before": before,
                "after": after,
                "changed": total_changed,
                "matches_intent": ip_matches,
                "save_attempted": save_attempted,
                "config_saved": bool(save_detail and save_detail["ok"]),
                "save_verified": bool(save_detail and save_detail["verified"]),
                "save_detail": save_detail,
            }, ensure_ascii=False, indent=2)
        changed = changed or ip_changed
        requested["ip"] = ip_val
    if not requested:
        return "Error: nothing to update (provide name and/or ip)"
    save_detail = _save_config()
    parts = []
    if "name" in requested:
        parts.append("name='%s'" % requested["name"])
    if "ip" in requested:
        parts.append("ip=%s" % requested["ip"])
    return json.dumps({
        "summary": "%s updated: %s" % (mac, ", ".join(parts)),
        "errors": [],
        "intent_error": None,
        "before": before,
        "after": after,
        "changed": changed,
        "matches_intent": True,
        "save_attempted": True,
        "config_saved": save_detail["ok"],
        "save_verified": save_detail["verified"],
        "save_detail": save_detail,
    }, ensure_ascii=False, indent=2)


def tool_block_client(args):
    mac = args.get("mac", "").lower().strip()
    if not mac:
        return "Error: mac address required"
    access_before = _hotspot_access_entry(mac)
    before = {"access": access_before}
    registering = False
    result = rci({"ip": {"hotspot": {"host": {"mac": mac, "access": "deny"}}}})
    statuses = result.get("ip", {}).get("hotspot", {}).get("host", {}).get("status", [])
    if any(s.get("code") == "19007441" for s in statuses):
        # Unregistered host: register it first via KnownHosts, then deny.
        # A registration that lands here must survive even if the deny that
        # follows is a silent no-op - so it feeds the same
        # before/after/changed this tool already tracks for 'access',
        # instead of a save decision hanging off the deny call alone.
        registering = True
        before["name"] = _known_host_entry(mac)
        reg = rci({"known": {"host": {"name": "Blocked Device", "mac": mac}}})
        reg_errors = _rci_errors(reg)
        if reg_errors:
            after = {"access": _hotspot_access_entry(mac),
                     "name": _known_host_entry(mac)}
            changed = before != after
            save_detail = _save_config() if changed else None
            return json.dumps({
                "summary": f"block {mac}",
                "errors": reg_errors,
                "intent_error": None,
                "before": before,
                "after": after,
                "changed": changed,
                "matches_intent": False,
                "save_attempted": changed,
                "config_saved": bool(save_detail and save_detail["ok"]),
                "save_verified": bool(save_detail and save_detail["verified"]),
                "save_detail": save_detail,
            }, ensure_ascii=False, indent=2)
        result = rci({"ip": {"hotspot": {"host": {"mac": mac, "access": "deny"}}}})
    errors = _rci_errors(result)
    after = {"access": _hotspot_access_entry(mac)}
    if registering:
        after["name"] = _known_host_entry(mac)
    changed = before != after
    matches_intent = bool(after["access"]) and after["access"].get("access") == "deny"
    intent_err = None
    if not errors and not matches_intent:
        intent_err = _intent_error(
            "access", "deny", after["access"].get("access") if after["access"] else None)
    save_attempted = (not errors and matches_intent) or changed
    save_detail = _save_config() if save_attempted else None
    return json.dumps({
        "summary": f"block {mac}",
        "errors": errors,
        "intent_error": intent_err,
        "before": before,
        "after": after,
        "changed": changed,
        "matches_intent": matches_intent,
        "save_attempted": save_attempted,
        "config_saved": bool(save_detail and save_detail["ok"]),
        "save_verified": bool(save_detail and save_detail["verified"]),
        "save_detail": save_detail,
    }, ensure_ascii=False, indent=2)


def tool_unblock_client(args):
    mac = args.get("mac", "").lower().strip()
    if not mac:
        return "Error: mac address required"
    access_before = _hotspot_access_entry(mac)
    result = rci({"ip": {"hotspot": {"host": {"mac": mac, "access": "permit"}}}})
    errors = _rci_errors(result)
    access_after = _hotspot_access_entry(mac)
    changed = access_before != access_after
    matches_intent = bool(access_after) and access_after.get("access") == "permit"
    intent_err = None
    if not errors and not matches_intent:
        intent_err = _intent_error("access", "permit",
                                    access_after.get("access") if access_after else None)
    save_attempted = (not errors and matches_intent) or changed
    save_detail = _save_config() if save_attempted else None
    return json.dumps({
        "summary": f"unblock {mac}",
        "errors": errors,
        "intent_error": intent_err,
        "before": {"access": access_before},
        "after": {"access": access_after},
        "changed": changed,
        "matches_intent": matches_intent,
        "save_attempted": save_attempted,
        "config_saved": bool(save_detail and save_detail["ok"]),
        "save_verified": bool(save_detail and save_detail["verified"]),
        "save_detail": save_detail,
    }, ensure_ascii=False, indent=2)


def dump_log_to_nas(timeout=12):
    """Snapshot the router log to /tmp (tmpfs/RAM) and rsync it to NAS.
    Used before a reboot so the pre-reboot log survives. No flash writes."""
    if not (core.BACKUP_RSYNC_HOST and core.BACKUP_RSYNC_USER and core.BACKUP_RSYNC_PATH):
        syslog("WARNING: log dump skipped, NAS rsync not configured")
        return False
    try:
        log_text = tool_get_log({"lines": 2000})   # show log max-lines 2000, 30 s
    except Exception as e:
        syslog(f"ERROR: log dump failed to fetch log: {e}")
        return False
    ts = datetime.now().strftime("%Y-%m-%d_%H%M%S")
    filename = f"keenetic-log-{ts}.txt"
    tmp_path = f"/tmp/{filename}"  # /tmp = tmpfs (RAM), not flash
    try:
        with open(tmp_path, "w") as f:
            f.write(log_text)
    except Exception as e:
        syslog(f"ERROR: log dump failed to write tmp: {e}")
        return False
    try:
        ok = rsync_to_remote(tmp_path, filename, timeout=timeout)
    finally:
        try:
            os.remove(tmp_path)
        except Exception:
            pass
    if ok:
        syslog(f"INFO: log snapshot synced to NAS: {filename}")
    return ok


def tool_dump_log(args):
    ok = dump_log_to_nas()
    if ok:
        return "Log snapshot synced to NAS"
    return "Log dump failed or NAS not configured (see syslog)"


def tool_reboot(args):
    rci({"system": {"reboot": {}}})
    return "Reboot command sent"


def tool_backup_config(args):
    if not core.BACKUP_ENABLED:
        return "Backup is disabled. Set BACKUP_ENABLED=true in .env to enable."
    threading.Thread(target=do_backup, daemon=True).start()
    dest = f"{core.BACKUP_RSYNC_USER}@{core.BACKUP_RSYNC_HOST}:{core.BACKUP_RSYNC_PATH}" if core.BACKUP_RSYNC_HOST else core.BACKUP_PATH
    return f"Backup started. Config will be saved to: {dest}"


def tool_backup_mcp_config(args):
    """Unlike backup_config this runs synchronously and returns the outcome:
    the whole set is ~7 KB over the LAN, and a backup tool that answers
    'started' is exactly how you end up believing in a backup that is not
    happening. verify=true also reads the mirror back off the NAS and compares
    md5 against what was sent."""
    verify = args.get("verify", True)
    if isinstance(verify, str):
        verify = verify.strip().lower() not in ("0", "false", "no", "off")
    result = backup_mcp_config(verify=bool(verify))
    return json.dumps(result, ensure_ascii=False, indent=2)


def tool_get_media(args):
    try:
        data = json.loads(_rci_get("show/media"))
    except Exception as e:
        return "Error reading show/media: %s" % e

    def _mb(v):
        try:
            return round(int(v) / 1048576.0, 1)
        except (TypeError, ValueError):
            return None

    out = []
    for name, m in (data or {}).items():
        if not isinstance(m, dict):
            continue
        for pid, p in (m.get("partition") or {}).items():
            out.append({
                "media": name,
                "bus": m.get("bus"),
                "product": str(m.get("product", "")).strip(),
                "media_state": m.get("state"),
                "removable": m.get("removable"),
                "partition": pid,
                "uuid": p.get("uuid"),
                "label": p.get("label"),
                "fstype": p.get("fstype"),
                "state": p.get("state"),
                "total_mb": _mb(p.get("total")),
                "free_mb": _mb(p.get("free")),
                "used_by": p.get("used-by") or [],
            })
    return json.dumps(out, ensure_ascii=False, indent=2)


# --- Entware state from opkg's own files -----------------------------------
#
# opkg itself is never run: it would take its lock file on the USB stick and
# may go to the network. Its files say enough - the status file lists what is
# installed, the cached feed lists (gzip, one per feed, refreshed by
# 'opkg update') list what the feeds offered at that time. A version that
# differs from the feed is reported as a plain string inequality; no version
# ordering is claimed.

OPKG_STATUS_FILE = "/opt/lib/opkg/status"
OPKG_LISTS_DIR = "/opt/var/opkg-lists"
OPKG_KEY_PACKAGES = ("python3", "curl", "rsync")
FEED_STALE_DAYS = 30

# path -> ((mtime, size), {package: version}). A feed list is a few hundred
# KB of gzip; it is parsed once per change of the file, not per call.
_feed_cache = {}


def _control_records(text, fields):
    """Records of an opkg control-format file (status file, Packages list) as
    dicts holding only the given fields. Records are separated by blank lines;
    indented continuation lines are skipped."""
    records = []
    current = {}
    for line in text.splitlines():
        if not line.strip():
            if current:
                records.append(current)
                current = {}
            continue
        if line[0] in " \t":
            continue
        key, sep, value = line.partition(":")
        if sep and key in fields:
            current[key] = value.strip()
    if current:
        records.append(current)
    return records


def installed_packages(path):
    """{package: version} for every package the status file marks installed.
    Status is 'want flags state'; the package is on disk when state is
    'installed', whatever the flags say (ok, user, hold, ...)."""
    with open(path, encoding="utf-8", errors="replace") as f:
        records = _control_records(f.read(), ("Package", "Version", "Status"))
    out = {}
    for r in records:
        status = r.get("Status", "").split()
        if r.get("Package") and status and status[-1] == "installed":
            out[r["Package"]] = r.get("Version", "")
    return out


def _read_list(path):
    with open(path, "rb") as f:
        raw = f.read()
    if raw[:2] == b"\x1f\x8b":
        raw = gzip.decompress(raw)
    return raw.decode("utf-8", "replace")


def feed_versions(path):
    """{package: version} of one cached feed list, cached by mtime and size."""
    st = os.stat(path)
    key = (st.st_mtime, st.st_size)
    cached = _feed_cache.get(path)
    if cached and cached[0] == key:
        return cached[1]
    versions = {}
    for r in _control_records(_read_list(path), ("Package", "Version")):
        if r.get("Package"):
            versions.setdefault(r["Package"], r.get("Version", ""))
    _feed_cache[path] = (key, versions)
    return versions


def _packages_field(installed, all_packages):
    if isinstance(installed, Exception):
        return {"error": "%s: %s" % (type(installed).__name__, installed)}
    out = {"installed": len(installed),
           "key": {name: installed.get(name) for name in OPKG_KEY_PACKAGES}}
    if all_packages:
        out["all"] = [{"name": n, "version": v} for n, v in sorted(installed.items())]
    return out


def _feed_field(installed, lists_dir, now):
    try:
        names = sorted(n for n in os.listdir(lists_dir)
                       if os.path.isfile(os.path.join(lists_dir, n)))
    except Exception as e:
        return {"error": "%s: %s" % (type(e).__name__, e)}
    lists = []
    feeds = []
    for name in names:
        path = os.path.join(lists_dir, name)
        try:
            mtime = os.stat(path).st_mtime
            versions = feed_versions(path)
        except Exception as e:
            lists.append({"name": name, "error": "%s: %s" % (type(e).__name__, e)})
            continue
        lists.append({
            "name": name,
            "updated": datetime.fromtimestamp(mtime).strftime("%Y-%m-%d %H:%M:%S"),
            "age_days": int((now - mtime) // 86400),
        })
        feeds.append(versions)
    out = {"lists": lists}
    if isinstance(installed, Exception):
        out["differs"] = {"error": "installed packages unknown: %s: %s"
                                   % (type(installed).__name__, installed)}
    else:
        differs = []
        for pkg, version in sorted(installed.items()):
            offered = [f[pkg] for f in feeds if pkg in f]
            if offered and version not in offered:
                differs.append({"name": pkg, "installed": version, "feed": offered[0]})
        out["differs"] = differs
    ages = [entry["age_days"] for entry in lists if "age_days" in entry]
    if ages and min(ages) > FEED_STALE_DAYS:
        out["hint"] = ("Feed lists are %d days old: run 'opkg update' to refresh "
                       "them before trusting 'differs'." % min(ages))
    return out


def entware_state(all_packages=False, status_file=None, lists_dir=None, now=None):
    """python, packages and feed fields of get_opkg_status. Never raises: a
    file that cannot be read or parsed turns its field into {"error": ...}."""
    status_file = status_file or OPKG_STATUS_FILE
    lists_dir = lists_dir or OPKG_LISTS_DIR
    now = time.time() if now is None else now
    try:
        import ssl  # noqa: F401
        has_ssl = True
    except ImportError:
        has_ssl = False
    try:
        installed = installed_packages(status_file)
    except Exception as e:
        installed = e
    return {
        "python": {"version": sys.version.split()[0], "executable": sys.executable,
                   "ssl": has_ssl},
        "packages": _packages_field(installed, all_packages),
        "feed": _feed_field(installed, lists_dir, now),
    }


def tool_get_opkg_status(args):
    try:
        info = json.loads(_rci_get("opkg"))
    except Exception as e:
        return "Error reading /rci/opkg: %s" % e
    mounted = False
    try:
        with open("/proc/mounts") as f:
            mounted = any(" /opt " in line for line in f)
    except Exception:
        pass
    result = {"opkg": info, "opt_mounted": mounted}
    if not mounted:
        result["hint"] = ("/opt is NOT mounted - Entware is down. Rebind the drive "
                          "in the web UI (OPKG page) or with 'opkg disk' in the "
                          "router CLI. Do NOT do it over an Entware SSH session: "
                          "dropbear lives on /opt and would kill its own session.")
    all_packages = args.get("all_packages", False)
    if isinstance(all_packages, str):
        all_packages = all_packages.strip().lower() in ("1", "true", "yes", "on")
    result.update(entware_state(all_packages=bool(all_packages)))
    return json.dumps(result, ensure_ascii=False, indent=2)


def tool_list_backups(args):
    if not (core.BACKUP_RSYNC_HOST and core.BACKUP_RSYNC_USER and core.BACKUP_RSYNC_PATH):
        return "rsync backup target is not configured (BACKUP_RSYNC_* in .env)"
    if subprocess.run(["which", "rsync"], capture_output=True).returncode != 0:
        return "rsync not found on the router: opkg install rsync"
    cmd = ["rsync", "--list-only"]
    if core.BACKUP_RSYNC_KEY:
        cmd += ["-e", "ssh -i %s -o StrictHostKeyChecking=no" % core.BACKUP_RSYNC_KEY]
    cmd += ["%s@%s:%s/" % (core.BACKUP_RSYNC_USER, core.BACKUP_RSYNC_HOST, core.BACKUP_RSYNC_PATH)]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    except subprocess.TimeoutExpired:
        return "Timeout listing %s:%s" % (core.BACKUP_RSYNC_HOST, core.BACKUP_RSYNC_PATH)
    return r.stdout.strip() or r.stderr.strip() or "(empty listing)"


def _schedule_actions(runtime, config):
    """Actions of one schedule, runtime view preferred.

    The runtime view is the readable one: the router itself resolves the day
    number to a name ("Sat") and min/hour to "02:00". The config tree carries
    the same actions as raw numbers and is only a fallback - and there the day
    is left AS A NUMBER on purpose. Keenetic does not document whether `dow`
    counts from Sunday=0 or Monday=1, and the one live sample available here
    ("6" for Saturday) fits both conventions. Naming the day from the number
    would be a guess, and this tool exists to tell an automation when it may
    reboot the router: a wrong weekday is worse than a bare number.
    """
    acts = [a for a in (runtime.get("action") or []) if isinstance(a, dict)]
    if acts:
        return [{
            "type": a.get("type"),
            "dow": a.get("dow"),
            "time": a.get("time"),
            "next": a.get("next", False),
            "seconds_left": a.get("left"),
            "source": "runtime",
        } for a in acts]
    out = []
    for a in (config.get("action") or []):
        if not isinstance(a, dict):
            continue
        try:
            hhmm = "%02d:%02d" % (int(a.get("hour", 0)), int(a.get("min", 0)))
        except (TypeError, ValueError):
            hhmm = None
        out.append({
            "type": a.get("action"),
            "dow": None,
            "dow_number": a.get("dow"),
            "time": hhmm,
            "next": None,
            "seconds_left": None,
            "source": "config_tree",
            "note": ("runtime view unavailable for this schedule; the weekday is "
                     "left as the raw number because the numbering is undocumented"),
        })
    return out


def tool_get_schedule(args):
    """Router schedules, merged from the runtime view and the config tree.

    `rci()` returns the whole RCI envelope, so the schedules sit under
    result["show"]["schedule"]. Treating the envelope itself as the schedule
    map yields a phantom entry with the id "show" and empty action lists.

    A tree that cannot be read is an ERROR, never an empty list. This tool
    answers "when may I reboot the router"; an automation that cannot tell
    "no window is configured" from "I failed to read it" will call every hour
    safe.
    """
    problems = []
    try:
        envelope = rci({"show": {"schedule": {}}})
        if not isinstance(envelope, dict):
            raise ValueError("unexpected response type %s" % type(envelope).__name__)
        show = envelope.get("show", {}).get("schedule", {}) or {}
        if not isinstance(show, dict):
            raise ValueError("show/schedule is not an object")
    except Exception as e:
        show = {}
        problems.append("runtime view (show/schedule): %s" % e)
    try:
        tree = json.loads(_rci_get("schedule")) or {}
        if not isinstance(tree, dict):
            raise ValueError("config tree is not an object")
    except Exception as e:
        tree = {}
        problems.append("config tree (/rci/schedule): %s" % e)

    if problems:
        return ("Error: the router's schedules could not be read, and an empty "
                "answer here would be indistinguishable from 'no schedules are "
                "configured'. Do not treat this as an empty schedule list. "
                "Details: " + "; ".join(problems))

    out = []
    for sid in sorted(set(show) | set(tree)):
        s = show.get(sid) if isinstance(show.get(sid), dict) else {}
        t = tree.get(sid) if isinstance(tree.get(sid), dict) else {}
        out.append({
            "id": sid,
            "name": t.get("description"),
            "actions": _schedule_actions(s, t),
        })

    if not out:
        return ("No schedules are configured. Both the runtime view and the config "
                "tree were read successfully and both are empty.")

    empty = [e["id"] for e in out if not e["actions"]]
    if len(empty) == len(out):
        return ("Error: %d schedule(s) found (%s) but not a single action could be "
                "read from either tree. A KeeneticOS schedule always carries "
                "actions, so this is a read failure rather than an empty schedule. "
                "Cross-check with rci_query path='schedule' config_tree=true."
                % (len(empty), ", ".join(empty)))

    result = {"count": len(out), "schedules": out}
    if empty:
        result["warning"] = ("no actions could be read for: %s - treat those as "
                             "unknown, not as empty" % ", ".join(empty))
    return json.dumps(result, ensure_ascii=False, indent=2)
