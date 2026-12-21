import json
import urllib.error
import re
import copy
import ipaddress
import math
from datetime import datetime, timedelta, timezone

import core
from core import _rci_get, rci
from helpers import _config_blocks, _config_lines, _get_hotspot_hosts, _intent_error, _mask_secrets, _rci_errors, _rci_statuses, _running_config_lines, _save_config


RCI_GET_BLACKLIST = ("running-config", "crypto", "ppp", "user")
RCI_MAX_CHARS = 40000


_MAC_RE = re.compile(r"^([0-9a-f]{2}:){5}[0-9a-f]{2}$")
_IP_RE = re.compile(r"^\d{1,3}(\.\d{1,3}){3}$")
_DOMAIN_RE = re.compile(
    r"^(?=.{1,253}$)([a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?\.)*"
    r"[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?$", re.I)

# KeeneticOS caps static `ip host` bindings at 64 (command reference).
DNS_HOST_LIMIT = 64


class GuardError(Exception):
    """Raised when a request would touch a protected object."""


def _rci_tree(path):
    """GET a config-tree branch (not /rci/show/) and parse it."""
    raw = _rci_get(path)
    try:
        return json.loads(raw)
    except ValueError:
        return raw


def _norm_mac(value):
    mac = str(value or "").strip().lower().replace("-", ":")
    if not _MAC_RE.match(mac):
        raise GuardError("'%s' is not a MAC address (expected aa:bb:cc:dd:ee:ff)" % value)
    return mac


def _resolve_to_host(value):
    """Port forwarding targets a MAC, never an IP. Accept either and resolve,
    refusing hosts the router does not know - a typo would otherwise create a
    rule that silently forwards nowhere."""
    value = str(value or "").strip().lower()
    if _MAC_RE.match(value.replace("-", ":")):
        return _norm_mac(value)
    if not _IP_RE.match(value):
        raise GuardError("'%s' is neither a MAC nor an IPv4 address" % value)
    for entry in _rci_tree("ip/dhcp/host") or []:
        if isinstance(entry, dict) and entry.get("ip") == value:
            return _norm_mac(entry.get("mac"))
    for host in _get_hotspot_hosts():
        if host.get("ip") == value and host.get("mac"):
            return _norm_mac(host.get("mac"))
    raise GuardError(
        "no registered host has IP %s - register it first (register_client) or "
        "pass the MAC explicitly" % value)


def _guard_port(port, what):
    try:
        port_i = int(port)
    except (TypeError, ValueError):
        raise GuardError("port '%s' is not a number" % port)
    if not 1 <= port_i <= 65535:
        raise GuardError("port %s is out of range" % port)
    if port_i in core.PROTECTED_PORTS:
        why = ("it is this server's own port" if port_i == core.PORT
               else "it is listed in MCP_PROTECTED_PORTS")
        raise GuardError(
            "port %s is protected (%s): %s. Change it by hand in the web UI "
            "if you really mean to." % (port_i, what, why))
    return str(port_i)


def _guard_proxy_name(name):
    name = str(name or "").strip()
    if not name:
        raise GuardError("proxy name is required")
    if name.lower() == core.PROXY_NAME.lower():
        raise GuardError(
            "KeenDNS mapping '%s' is this server's own - removing or repointing "
            "it would cut the channel this server is reached through. Web UI "
            "only." % name)
    if name.lower() in core.PROTECTED_PROXY_NAMES:
        raise GuardError(
            "KeenDNS mapping '%s' is protected: it is listed in "
            "MCP_PROTECTED_PROXY_NAMES. Web UI only." % name)
    return name


def _guard_upstream(host, port):
    if (str(host), int(port)) in core.PROTECTED_UPSTREAMS:
        raise GuardError("upstream %s:%s is protected" % (host, port))


def _entries(tree):
    """Normalize an _rci_tree() result to a list of dicts - a lone surviving
    record often comes back unwrapped (see _dns_hosts)."""
    if isinstance(tree, list):
        return [e for e in tree if isinstance(e, dict)]
    if isinstance(tree, dict):
        return [tree]
    return []


def _commit(payload, verify_path, dry_run, summary,
            intent_field, intent_expected, intent_probe, extra_fields=None,
            on_read_error=None):
    """Shared tail for every mutating tool.

    intent_probe(after) returns the actual value of whatever the write was
    supposed to produce (or None if it is not in the tree at all);
    intent_expected is what it should be once the write has taken - None for
    a removal. RCI answering a write with no error and no effect is a
    silent no-op, not success: matches_intent catches it where `changed`
    alone cannot, because `changed: false` on a no-op write and `changed:
    false` on a write of the value that was already there are the same
    answer otherwise.

    A transport exception (timeout, dropped connection while reading the
    response) is the case most likely to mean "the router applied it, we
    just didn't find out" - so it gets the same after/changed/
    matches_intent/save treatment as a normal reply, not a bare string.
    """
    if dry_run is not False:
        return json.dumps({
            "dry_run": True,
            "summary": summary,
            "would_send": payload,
            "note": "nothing was changed. Re-run with dry_run=false to apply.",
            **(extra_fields or {}),
        }, ensure_ascii=False, indent=2)

    try:
        before = _rci_tree(verify_path)
    except Exception as e:
        if on_read_error is None:
            raise
        return on_read_error(e, False, None, [], [], None)

    def _finish(errors, statuses, transport_error):
        try:
            after = _rci_tree(verify_path)
        except Exception as e:
            if on_read_error is None:
                raise
            return on_read_error(e, True, before, errors, statuses, transport_error)
        changed = before != after
        actual = intent_probe(after)
        matches_intent = actual == intent_expected
        intent_err = None
        if not errors and not matches_intent and not transport_error:
            intent_err = _intent_error(intent_field, intent_expected, actual)
        save_attempted = (not errors and matches_intent) or changed
        save_detail = _save_config() if save_attempted else None
        return json.dumps({
            "dry_run": False,
            "summary": summary,
            "sent": payload,
            "statuses": statuses,
            "errors": errors,
            "intent_error": intent_err,
            "transport_error": transport_error,
            "before": before,
            "after": after,
            "changed": changed,
            "matches_intent": matches_intent,
            "save_attempted": save_attempted,
            "config_saved": bool(save_detail and save_detail["ok"]),
            "save_verified": bool(save_detail and save_detail["verified"]),
            "save_detail": save_detail,
            **(extra_fields or {}),
        }, ensure_ascii=False, indent=2)

    try:
        result = rci(payload)
    except Exception as e:
        # No RCI response came back, so there is nothing to blame on the
        # router (statuses stays empty) - the exception is ours to report,
        # kept out of `errors` for the same reason as intent_error.
        return _finish([], [], str(e))
    return _finish(_rci_errors(result), _rci_statuses(result), None)


def _dhcp_read(path):
    try:
        value = json.loads(_rci_get(path))
        if not isinstance(value, (dict, list)) or _rci_errors(value):
            raise ValueError("invalid or error response")
        return value
    except Exception as e:
        raise ValueError("Error reading %s: %s" % (path, e)) from e


def _dhcp_records(path, key=None):
    value = _dhcp_read(path)
    if key is not None:
        if not isinstance(value, dict):
            raise ValueError("Error reading %s: expected an object" % path)
        if key == "host" and key not in value:
            raise ValueError("Error reading %s: missing host table" % path)
        value = value.get(key, [])
    if (not isinstance(value, (dict, list))
            or isinstance(value, list) and any(not isinstance(e, dict) for e in value)):
        raise ValueError("Error reading %s: invalid records" % path)
    return _entries(value) if value else []


def _dhcp_mac(entry):
    return str(entry.get("mac") or "").lower().replace("-", ":")


def _dhcp_name(entry):
    return entry.get("name") or entry.get("hostname") or ""


def _dhcp_expires(entry):
    value = entry.get("expires")
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        number = float(value)
    except (ValueError, OverflowError):
        return None
    if not math.isfinite(number) or number <= 0:
        return None
    return int(number) if number.is_integer() else number


def _dhcp_leases(bindings, reservations, hosts):
    by_mac = {_dhcp_mac(h): h for h in hosts}
    reserved = {_dhcp_mac(h) for h in reservations if h.get("mac")}
    leases = []
    for entry in bindings:
        expires = _dhcp_expires(entry)
        if expires is not None:
            leases.append({"name": _dhcp_name(entry), "mac": entry.get("mac"),
                           "ip": entry.get("ip"), "expires_sec": expires,
                           "active": bool(by_mac.get(_dhcp_mac(entry), {}).get("active", False)),
                           "reserved": _dhcp_mac(entry) in reserved})
    return sorted(leases, key=lambda lease: lease["expires_sec"])


def tool_get_dhcp_leases(args):
    try:
        bindings = _dhcp_records("show/ip/dhcp/bindings", "lease")
        reservations = _dhcp_records("ip/dhcp/host")
        hosts = _dhcp_records("show/ip/hotspot", "host")
        return json.dumps(_dhcp_leases(bindings, reservations, hosts), ensure_ascii=False, indent=2)
    except Exception as e:
        return str(e)


def _dhcp_occupancy(begin, end, own, reservations, bindings, hosts):
    """Count distinct occupied addresses and free intervals without expanding the range."""
    first, last = int(ipaddress.IPv4Address(begin)), int(ipaddress.IPv4Address(end))

    def in_range(entry):
        address = entry.get("ip")
        return address and first <= int(ipaddress.IPv4Address(address)) <= last

    by_mac = {_dhcp_mac(h): h for h in hosts}
    bindings_by_mac = {_dhcp_mac(e): e for e in bindings}
    reserved = {int(ipaddress.IPv4Address(e["ip"])) for e in reservations if in_range(e)}
    leases = [e for e in bindings if _dhcp_expires(e) is not None and in_range(e)]
    leased = {int(ipaddress.IPv4Address(e["ip"])) for e in leases}
    occupied = reserved | leased
    if own is not None and first <= int(ipaddress.IPv4Address(own)) <= last:
        occupied.add(int(ipaddress.IPv4Address(own)))
    free_ranges = []
    interval_count = 0
    cursor = first
    for address in sorted(occupied) + [last + 1]:
        if cursor < address:
            interval_count += 1
            if len(free_ranges) < 20:
                start, stop = str(ipaddress.IPv4Address(cursor)), str(ipaddress.IPv4Address(address - 1))
                free_ranges.append(start if cursor == address - 1 else start + "-" + stop)
        cursor = address + 1

    def identity(entry, fallback=None):
        host = by_mac.get(_dhcp_mac(entry), fallback or {})
        return {"ip": entry.get("ip"), "mac": entry.get("mac"),
                "name": _dhcp_name(host) or _dhcp_name(entry)}

    dynamic = []
    for entry in leases:
        if int(ipaddress.IPv4Address(entry["ip"])) not in reserved:
            dynamic.append({**identity(entry), "expires_sec": _dhcp_expires(entry),
                            "active": bool(by_mac.get(_dhcp_mac(entry), {}).get("active", False))})
    result = {
        "occupied": len(occupied), "free": last - first + 1 - len(occupied),
        "reserved_in_range": len(reserved), "leased_without_reservation": len(leased - reserved),
        "free_ranges": free_ranges, "dynamic_leases": dynamic,
        "idle_reservations": [identity(e, bindings_by_mac.get(_dhcp_mac(e)))
                              for e in reservations if in_range(e)
                              and not by_mac.get(_dhcp_mac(e), {}).get("active", False)],
        "unmanaged_in_range": [identity(e) for e in hosts if e.get("active") and in_range(e)
                               and int(ipaddress.IPv4Address(e["ip"])) not in reserved | leased],
    }
    if interval_count > 20:
        result["free_ranges_truncated"] = True
    return result


def _dhcp_snapshot():
    pools = _dhcp_read("ip/dhcp/pool")
    if not isinstance(pools, dict) or any(not isinstance(e, dict) for e in pools.values()):
        raise ValueError("Error reading ip/dhcp/pool: expected named pools")
    live = _dhcp_read("show/ip/dhcp/pool")
    if not isinstance(live, dict) or any(not isinstance(live.get(name), dict) for name in pools):
        raise ValueError("Error reading show/ip/dhcp/pool: missing pool state")
    bindings = _dhcp_records("show/ip/dhcp/bindings", "lease")
    reservations = _dhcp_records("ip/dhcp/host")
    hosts = _dhcp_records("show/ip/hotspot", "host")
    return pools, live, bindings, reservations, hosts


def _dhcp_lease_seconds(entry, live=None):
    for source in (entry, live or {}):
        value = source.get("lease")
        if isinstance(value, dict):
            value = value.get("lease")
        if value is None:
            continue
        if isinstance(value, bool):
            raise ValueError("invalid DHCP lease time")
        return int(value)
    return None


def _dhcp_network(entry):
    network = entry.get("network")
    if network == "0.0.0.0/0":
        return None
    return ipaddress.IPv4Interface(network)


def tool_get_dhcp_pool(args):
    try:
        pools, live, bindings, reservations, hosts = _dhcp_snapshot()
        selected = args.get("pool")
        if selected is not None and selected not in pools:
            return "Unknown DHCP pool '%s'. Existing: %s" % (selected, ", ".join(pools))
        output = []
        for name, entry in pools.items():
            if selected is not None and name != selected:
                continue
            state = live[name]
            network = _dhcp_network(state)
            limits = entry.get("range")
            result = {"name": name, "interface": entry.get("bind", {}).get("interface"),
                      "network": state.get("network") if network is not None else None,
                      "state": state.get("state"), "enabled": bool(entry.get("enable", False)),
                      "begin": limits.get("begin") if limits else None,
                      "end": limits.get("end") if limits else None,
                      "size": limits.get("size") if limits else None,
                      "lease_sec": _dhcp_lease_seconds(entry, state)}
            if limits:
                result.update(_dhcp_occupancy(limits["begin"], limits["end"],
                                             str(network.ip) if network else None,
                                             reservations, bindings, hosts))
                result["router_used"] = state.get("used")
            else:
                result["note"] = "no range configured"
            output.append(result)
        return json.dumps(output, ensure_ascii=False, indent=2)
    except Exception as e:
        return "Error reading DHCP pool data: %s" % e


def _dhcp_pool_intent(entry):
    entry = copy.deepcopy(entry)
    if isinstance(entry, dict) and isinstance(entry.get("range"), dict):
        entry["range"].pop("size", None)
    return entry


def tool_set_dhcp_pool(args):
    requested = {key for key in ("begin", "end", "lease_sec") if key in args}
    if not requested:
        return "Refused: provide begin, end or lease_sec"
    try:
        if "lease_sec" in requested and (type(args["lease_sec"]) is not int
                                        or not 60 <= args["lease_sec"] <= 259200):
            raise GuardError("lease_sec must be an integer from 60 to 259200")
        pools, live, bindings, reservations, hosts = _dhcp_snapshot()
        name = args.get("pool")
        if "pool" not in args:
            candidates = [key for key, entry in pools.items() if entry.get("range")]
            if len(candidates) != 1:
                raise GuardError("name a pool; existing pools: %s" % ", ".join(pools))
            name = candidates[0]
        if not isinstance(name, str) or name not in pools:
            raise GuardError("unknown pool '%s'; existing pools: %s" % (name, ", ".join(pools)))
        entry = pools[name]
        old_range = entry.get("range")
        range_requested = bool(requested & {"begin", "end"})
        limits = copy.deepcopy(old_range)
        network = _dhcp_network(live[name])
        command = {"name": name}
        expected = _dhcp_pool_intent(entry)
        if range_requested:
            if not old_range and not {"begin", "end"} <= requested:
                raise GuardError("a pool without a range requires both begin and end")
            addresses = {}
            for key in ("begin", "end"):
                value = args[key] if key in requested else old_range[key]
                if not isinstance(value, str):
                    raise GuardError("%s must be an IPv4 address" % key)
                try:
                    addresses[key] = ipaddress.IPv4Address(value)
                except ipaddress.AddressValueError:
                    raise GuardError("%s must be an IPv4 address" % key)
            first, last = addresses["begin"], addresses["end"]
            if first > last:
                raise GuardError("begin must not be greater than end")
            if network is None:
                raise GuardError("the pool has no usable network; a range change is unsafe")
            if any(address not in network.network or address in
                   (network.network.network_address, network.network.broadcast_address)
                   for address in (first, last)):
                raise GuardError("range must be inside the pool network, excluding network and broadcast")
            if first <= network.ip <= last:
                raise GuardError("range contains the router's own address")
            for other_name, other in pools.items():
                other_range = other.get("range")
                if other_name != name and other_range:
                    if (first <= ipaddress.IPv4Address(other_range["end"])
                            and last >= ipaddress.IPv4Address(other_range["begin"])):
                        raise GuardError("range overlaps pool '%s'" % other_name)
            limits = {key: str(value) for key, value in addresses.items()}
            command["range"] = limits
            expected["range"] = dict(expected.get("range", {}), **limits)
        if "lease_sec" in requested:
            command["lease"] = {"lease": args["lease_sec"]}
            if isinstance(expected.get("lease"), dict):
                expected["lease"]["lease"] = args["lease_sec"]
            else:
                expected["lease"] = args["lease_sec"]
        if expected == _dhcp_pool_intent(entry):
            return "DHCP pool '%s': requested settings are already in place; nothing was changed" % name
        own = str(network.ip) if network else None
        before = (_dhcp_occupancy(old_range["begin"], old_range["end"], own,
                                  reservations, bindings, hosts) if old_range else None)
        after = (_dhcp_occupancy(limits["begin"], limits["end"], own,
                                 reservations, bindings, hosts) if limits else None)
        warnings = []
        if range_requested and before:
            first, last = ipaddress.IPv4Address(limits["begin"]), ipaddress.IPv4Address(limits["end"])
            outside = sorted({lease["ip"] for lease in before["dynamic_leases"]
                              if not first <= ipaddress.IPv4Address(lease["ip"]) <= last},
                             key=ipaddress.IPv4Address)
            if outside:
                warnings.append("%d leases without a reservation outside the new range: %s; "
                                "these devices get another address at renewal" % (len(outside), ", ".join(outside)))
        if after and after["free"] < 5:
            warnings.append("The new range has %d free addresses" % after["free"])
        if after and after["unmanaged_in_range"]:
            warnings.append("Active hosts with hand-set addresses in the new range: %s" %
                            ", ".join(host["ip"] for host in after["unmanaged_in_range"]))
        if range_requested and any(entry.get("mode") == "extender"
                                   for table in (bindings, hosts) for entry in table):
            warnings.append("Changing the DHCP range makes mesh extenders re-apply the segment; "
                            "their Wi-Fi clients may disconnect for up to about 30 s "
                            "(observed once, not a guarantee).")
        extra = {"warnings": warnings, "free_before": before["free"] if before else None,
                 "free_after": after["free"] if after else None}
    except GuardError as e:
        return "Refused: %s" % e
    except Exception as e:
        return "Error reading DHCP pool data: %s; nothing was sent" % e

    def probe(tree):
        return _dhcp_pool_intent(tree.get(name)) if isinstance(tree, dict) else None

    payload = {"ip": {"dhcp": {"pool": command}}}
    summary = "set DHCP pool '%s'" % name

    def read_failed(error, sent, before, errors, statuses, transport_error):
        if not sent:
            return "Error reading ip/dhcp/pool: %s; nothing was sent" % error
        return json.dumps({
            "dry_run": False, "summary": summary, "sent": payload,
            "statuses": statuses, "errors": errors, "intent_error": None,
            "transport_error": transport_error, "verification_error": str(error),
            "before": before, "after": None, "changed": None, "matches_intent": None,
            "save_attempted": False, "config_saved": None, "save_verified": None,
            "save_detail": None,
            "note": "The DHCP pool change was sent (POST attempted), but its result "
                    "and save state are unknown. Check get_dhcp_pool and diff_saved_config.",
            **extra,
        }, ensure_ascii=False, indent=2)

    return _commit(payload, "ip/dhcp/pool", args.get("dry_run", True), summary,
                   "pool", expected, probe, extra, on_read_error=read_failed)


def _dns_hosts():
    """Current `ip host` records. The tree is a list of {"domain","address"};
    a single record can come back unwrapped, hence the isinstance dance."""
    entries = _rci_tree("ip/host")
    if isinstance(entries, dict):
        entries = [entries]
    return [e for e in (entries or []) if isinstance(e, dict)]


def _norm_domain(value):
    d = str(value or "").strip().rstrip(".").lower()
    if not d:
        raise GuardError("domain is required")
    if not _DOMAIN_RE.match(d):
        raise GuardError("'%s' is not a valid domain name" % value)
    return d


def _static_rules():
    rules = _rci_tree("ip/static")
    return rules if isinstance(rules, list) else []


def tool_rci_query(args):
    # config_tree=true reads /rci/<path> instead of /rci/show/<path>.
    # Read-only by construction - a GET carries no body, and RCI only
    # writes when it receives one. The blacklist applies to both trees.
    config_tree = bool(args.get("config_tree"))
    path = args.get("path", "").strip().strip("/")
    if not path:
        return ("Error: path required. Examples: 'system', 'schedule', 'media', "
                "'last-change', 'interface/GigabitEthernet1'")
    path = path.replace("..", "").strip("/")
    low = path.lower()
    for bad in RCI_GET_BLACKLIST:
        if low.startswith(bad):
            hint = " Use get_config instead (masked)." if bad == "running-config" else ""
            return "Error: '%s' is blacklisted for rci_query.%s" % (bad, hint)
    prefix = "" if config_tree else "show/"
    try:
        raw = _rci_get("%s%s" % (prefix, path))
    except urllib.error.HTTPError as e:
        return "HTTP %s for %s%s - the path probably does not exist" % (e.code, prefix, path)
    except Exception as e:
        return "Error querying %s%s: %s" % (prefix, path, e)
    if len(raw) > RCI_MAX_CHARS:
        return raw[:RCI_MAX_CHARS] + "\n... [truncated, %d chars total]" % len(raw)
    return raw


def tool_get_config(args):
    flt = str(args.get("filter", "") or "").strip()
    try:
        limit = min(int(args.get("limit", 400)), 2000)
    except (TypeError, ValueError):
        limit = 400
    try:
        lines = _running_config_lines()
    except Exception as e:
        return "Error fetching running-config: %s" % e
    if flt:
        try:
            rx = re.compile(flt, re.I)
        except re.error as e:
            return "Error: bad regex %r: %s" % (flt, e)
        lines = [l for l in lines if rx.search(l)]
    if not args.get("include_secrets"):
        lines = _mask_secrets(lines)
    total = len(lines)
    shown = lines[:limit]
    head = "# %d line(s) matched" % total
    if total > len(shown):
        head += ", showing first %d" % len(shown)
    return head + "\n" + "\n".join(shown)


def tool_get_config_state(args):
    """Parsed show/last-change: when the config was last touched, by what
    agent and user, and the checksum - the only reliable signal that a save
    has actually landed on disk (see _save_config in helpers.py, and
    diff_saved_config for a second, independent way to answer the same
    question).

    The raw 'fail-safe' block is included as-is, but its 'unsaved' field is
    NOT a save indicator: it can read false while a save is still in flight.
    Do not branch on it - compare 'checksum' against a previous reading
    instead.
    """
    try:
        envelope = rci({"show": {"last-change": {}}})
        if not isinstance(envelope, dict):
            raise ValueError("unexpected response type %s" % type(envelope).__name__)
        data = envelope.get("show", {}).get("last-change", {}) or {}
    except Exception as e:
        return "Error reading show/last-change: %s" % e

    date_str = data.get("date")
    date_out = {"utc": None, "msk": None}
    if date_str:
        try:
            dt_utc = datetime.strptime(date_str, "%a, %d %b %Y %H:%M:%S GMT")
            dt_utc = dt_utc.replace(tzinfo=timezone.utc)
        except ValueError:
            date_out["utc"] = date_str
        else:
            date_out["utc"] = dt_utc.strftime("%Y-%m-%d %H:%M:%SZ")
            date_out["msk"] = (dt_utc + timedelta(hours=3)).strftime("%Y-%m-%d %H:%M:%S MSK")

    return json.dumps({
        "date": date_out,
        "agent": data.get("agent"),
        "user": data.get("user"),
        "checksum": data.get("checksum"),
        "fail-safe": data.get("fail-safe"),
    }, ensure_ascii=False, indent=2)


# Service header lines the router puts at the top of a config text
# ('! $$ Agent: ...', '! $$ Last change: ...'). They describe the save, not
# the config, and differ between running and startup whenever anything does.
CONFIG_HEADER_PREFIX = "! $$"


def _more_config(name):
    """Config text as a list of lines, via the CLI 'more' command over RCI:
    [{"parse": "more <name>"}] answers [{"parse": {"message": [lines]}}]."""
    result = rci([{"parse": "more %s" % name}], timeout=15)
    try:
        lines = result[0]["parse"]["message"]
    except (LookupError, TypeError):
        raise ValueError("unexpected answer to 'more %s': %.200s" % (name, result))
    if isinstance(lines, str):
        lines = lines.splitlines()
    if not isinstance(lines, list):
        raise ValueError("unexpected answer to 'more %s': %.200s" % (name, result))
    return [str(l) for l in lines if not str(l).startswith(CONFIG_HEADER_PREFIX)]


def _interface_aliases():
    """{alias: id} for every interface whose 'interface-name' differs from its
    id (Home -> Bridge0), from show/interface."""
    result = rci({"show": {"interface": {}}})
    interfaces = result.get("show", {}).get("interface") if isinstance(result, dict) else None
    if not isinstance(interfaces, dict):
        raise ValueError("unexpected answer to show interface: %.200s" % result)
    aliases = {}
    for iface_id, data in interfaces.items():
        name = data.get("interface-name") if isinstance(data, dict) else None
        if isinstance(name, str) and name and name != iface_id:
            aliases[name] = iface_id
    return aliases


def _unalias_interfaces(line, aliases):
    """The line with every whole space-separated token equal to an interface
    alias replaced by the interface id; indentation kept. running-config names
    interfaces by id, startup-config by alias."""
    body = line.lstrip(" ")
    indent = line[:len(line) - len(body)]
    return indent + " ".join(aliases.get(token, token) for token in body.split(" "))


def tool_diff_saved_config(args):
    """Diff running-config against startup-config, both read as CLI text via
    RCI ('more running-config' / 'more startup-config') - a direct, checksum-
    independent answer to "what is not saved yet": a non-empty
    only_in_running means the running config has lines startup-config does
    not have (unsaved change); only_in_startup is the mirror case (rare -
    usually means something reverted since the last save). The service header
    ('! $$ ...') is dropped from both sides.

    running-config names interfaces by id (Bridge0), startup-config by alias
    (Home). Both sides are compared with aliases replaced by ids, the same
    function on each side, and reported in their own original spelling.

    Not wired into _commit: two ~30 KB text fetches per write is too much
    for a single-threaded server on every call, so this is opt-in. Secrets
    are masked on BOTH sides before comparing - comparing a masked line
    against an unmasked one would report every secret-bearing line as
    changed, saved or not.
    """
    try:
        running = _more_config("running-config")
        startup = _more_config("startup-config")
    except Exception as e:
        return "Error reading running-config or startup-config: %s" % e
    running_lines = _mask_secrets(running)
    startup_lines = _mask_secrets(startup)
    note = None
    try:
        aliases = _interface_aliases()
    except Exception as e:
        aliases = {}
        note = "interface names not normalized: %s" % e
    running_keys = [_unalias_interfaces(l, aliases) for l in running_lines]
    startup_keys = [_unalias_interfaces(l, aliases) for l in startup_lines]
    startup_set = set(startup_keys)
    running_set = set(running_keys)
    out = {
        "only_in_running": [l for l, k in zip(running_lines, running_keys) if k not in startup_set],
        "only_in_startup": [l for l, k in zip(startup_lines, startup_keys) if k not in running_set],
    }
    if note:
        out["note"] = note
    return json.dumps(out, ensure_ascii=False, indent=2)


def tool_get_port_forwarding(args):
    try:
        rules = _config_lines("ip static")
    except Exception as e:
        return "Error: %s" % e
    if not rules:
        return "No 'ip static' rules (port forwarding / NAT) found in running-config"
    return json.dumps({"count": len(rules), "rules": rules},
                      ensure_ascii=False, indent=2)


def tool_get_firewall_rules(args):
    try:
        lines = _running_config_lines()
    except Exception as e:
        return "Error: %s" % e
    acl = _config_blocks("access-list", lines)
    ip_fw = _config_lines("ip firewall", lines)
    iface_acl = [l for l in _config_lines("ip access-group", lines)]
    if not acl and not ip_fw and not iface_acl:
        return "No firewall rules (access-list / ip firewall) found in running-config"
    return json.dumps({
        "access_lists": [{"name": b[0], "rules": b[1:]} for b in acl],
        "ip_firewall": ip_fw,
        "access_groups": iface_acl,
    }, ensure_ascii=False, indent=2)


def tool_get_dhcp_static(args):
    try:
        hosts = _config_lines("ip dhcp host")
    except Exception as e:
        return "Error: %s" % e
    if not hosts:
        return "No static DHCP reservations ('ip dhcp host') found"
    return json.dumps({"count": len(hosts), "hosts": hosts},
                      ensure_ascii=False, indent=2)


def tool_get_keendns_mappings(args):
    """KeenDNS / web-access mappings straight from running-config.
    Complements get_web_access, which reads the generated nginx config."""
    try:
        blocks = _config_blocks("ip http proxy", _running_config_lines())
    except Exception as e:
        return "Error: %s" % e
    if not blocks:
        return "No 'ip http proxy' entries found in running-config"
    return json.dumps([{"proxy": b[0], "settings": b[1:]} for b in blocks],
                      ensure_ascii=False, indent=2)


def tool_set_port_forwarding(args):
    try:
        to_host = _resolve_to_host(args.get("to_host"))
        port = _guard_port(args.get("port"), "external port")
        proto = str(args.get("protocol", "tcp")).lower()
        if proto not in ("tcp", "udp"):
            raise GuardError("protocol must be tcp or udp")
        rule = {
            "interface": str(args.get("interface", "GigabitEthernet1")),
            "protocol": proto,
            "port": port,
            "to-host": to_host,
        }
        if args.get("to_port"):
            rule["to-port"] = _guard_port(args["to_port"], "internal port")
        if args.get("end_port"):
            rule["end-port"] = _guard_port(args["end_port"], "range end")
        if args.get("comment"):
            rule["comment"] = str(args["comment"])
        # 'disable' is a per-rule attribute; clearing it uses the {"no": true}
        # attribute-removal form.
        rule["disable"] = True if args.get("enable") is False else {"no": True}
    except GuardError as e:
        return "Refused: %s" % e

    def _probe(after):
        for r in _entries(after):
            if r.get("protocol") == proto and r.get("port") == port:
                return r.get("to-host")
        return None
    return _commit({"ip": {"static": rule}}, "ip/static", args.get("dry_run", True),
                   "forward %s/%s on %s -> %s" % (proto, port, rule["interface"], to_host),
                   "to_host", to_host, _probe)


def tool_remove_port_forwarding(args):
    rules = _static_rules()
    index = str(args.get("index", "") or "").strip()
    port = str(args.get("port", "") or "").strip()
    proto = str(args.get("protocol", "") or "").strip().lower()

    if index:
        matches = [r for r in rules if r.get("index") == index]
    elif port:
        matches = [r for r in rules if r.get("port") == port
                   and (not proto or r.get("protocol") == proto)]
    else:
        return "Error: pass either index or port (see get_port_forwarding)"

    if not matches:
        return "No matching rule found. Current rules:\n" + json.dumps(
            rules, ensure_ascii=False, indent=2)
    if len(matches) > 1:
        return ("%d rules match - narrow it down with index:\n%s"
                % (len(matches), json.dumps(matches, ensure_ascii=False, indent=2)))

    rule = matches[0]
    try:
        _guard_port(rule.get("port"), "rule being removed")
    except GuardError as e:
        return "Refused: %s" % e

    payload_rule = {k: v for k, v in rule.items() if k != "disable"}
    payload_rule["no"] = True

    def _probe(after):
        for r in _entries(after):
            if r.get("index") == rule.get("index"):
                return r.get("index")
        return None
    return _commit({"ip": {"static": payload_rule}}, "ip/static",
                   args.get("dry_run", True),
                   "remove rule %s (%s/%s -> %s)" % (
                       rule.get("index"), rule.get("protocol"),
                       rule.get("port"), rule.get("to-host")),
                   "index", None, _probe)


def keendns_entry(host, port, proto="http", level="public"):
    """Body of one 'ip http proxy <name>' entry: upstream, published on the
    ndns domain with ssl redirect. No router access, no guards - the installer
    builds its own mapping with it."""
    return {
        "upstream": {"proto": proto, "upstream": host, "port": port},
        "domain": {"ndns": True},
        "ssl": {"redirect": True},
        "security-level": {level: True},
    }


def tool_set_keendns_mapping(args):
    try:
        name = _guard_proxy_name(args.get("name"))
        host = str(args.get("host", "")).strip()
        if not host:
            raise GuardError("host is required (IP, MAC or 127.0.0.1)")
        port = _guard_port(args.get("port"), "upstream port")
        _guard_upstream(host, port)
        proto = str(args.get("proto", "http")).lower()
        if proto not in ("http", "https"):
            raise GuardError("proto must be http or https")
        level = str(args.get("security_level", "public")).lower()
        if level not in ("public", "private"):
            raise GuardError("security_level must be public or private")
    except GuardError as e:
        return "Refused: %s" % e

    entry = keendns_entry(host, port, proto, level)

    def _probe(after):
        mapping = after.get(name) if isinstance(after, dict) else None
        if not isinstance(mapping, dict):
            return None
        up = mapping.get("upstream")
        if not isinstance(up, dict):
            return None
        p, h, pt = up.get("proto"), up.get("upstream"), up.get("port")
        if p is None or h is None or pt is None:
            return None
        return "%s://%s:%s" % (p, h, pt)
    return _commit({"ip": {"http": {"proxy": {name: entry}}}}, "ip/http/proxy",
                   args.get("dry_run", True),
                   "KeenDNS '%s' -> %s://%s:%s (%s)" % (name, proto, host, port, level),
                   "upstream", "%s://%s:%s" % (proto, host, port), _probe)


def tool_remove_keendns_mapping(args):
    try:
        name = _guard_proxy_name(args.get("name"))
    except GuardError as e:
        return "Refused: %s" % e
    existing = _rci_tree("ip/http/proxy")
    if isinstance(existing, dict) and name not in existing:
        return "No KeenDNS mapping named '%s'. Existing: %s" % (
            name, ", ".join(sorted(existing.keys())))

    def _probe(after):
        return name if isinstance(after, dict) and name in after else None
    return _commit({"ip": {"http": {"proxy": {name: {"no": True}}}}},
                   "ip/http/proxy", args.get("dry_run", True),
                   "remove KeenDNS mapping '%s'" % name,
                   "name", None, _probe)


def tool_set_dhcp_host(args):
    try:
        mac = _norm_mac(args.get("mac"))
        ip = str(args.get("ip", "")).strip()
        if not _IP_RE.match(ip):
            raise GuardError("'%s' is not an IPv4 address" % ip)
    except GuardError as e:
        return "Refused: %s" % e
    for entry in _rci_tree("ip/dhcp/host") or []:
        if isinstance(entry, dict) and entry.get("ip") == ip and entry.get("mac") != mac:
            return ("Refused: %s is already reserved for %s. Free it first."
                    % (ip, entry.get("mac")))

    def _probe(after):
        for e in _entries(after):
            if e.get("mac") == mac:
                return e.get("ip")
        return None
    return _commit({"ip": {"dhcp": {"host": {"mac": mac, "ip": ip}}}},
                   "ip/dhcp/host", args.get("dry_run", True),
                   "reserve %s for %s" % (ip, mac),
                   "ip", ip, _probe)


def tool_remove_dhcp_host(args):
    try:
        mac = _norm_mac(args.get("mac"))
    except GuardError as e:
        return "Refused: %s" % e
    entries = _rci_tree("ip/dhcp/host") or []
    match = next((e for e in entries
                  if isinstance(e, dict) and e.get("mac") == mac), None)
    if not match:
        return "No static DHCP reservation for %s" % mac

    def _probe(after):
        for e in _entries(after):
            if e.get("mac") == mac:
                return e.get("mac")
        return None
    return _commit({"ip": {"dhcp": {"host": {"mac": mac, "no": True}}}},
                   "ip/dhcp/host", args.get("dry_run", True),
                   "remove reservation %s (%s)" % (match.get("ip"), mac),
                   "mac", None, _probe)



def tool_set_dns_host(args):
    """`ip host <domain> <address>` - a static record served by the router's own
    DNS proxy. This is the LAN half of split-horizon: public DNS points the name
    at the WAN address, this record points clients inside the network straight at
    the reverse proxy, so a new site behind a reverse proxy needs one of these.

    `ip host` is a multiple-input command: writing a second address for a name
    that already has one ADDS it and the proxy then round-robins the name. That
    is almost never what someone repointing a site wants, so a conflicting name
    is refused and has to be removed first - the same shape as set_dhcp_host
    refusing an IP already reserved for another MAC.
    """
    try:
        domain = _norm_domain(args.get("domain"))
        address = str(args.get("address", "")).strip()
        if not _IP_RE.match(address):
            raise GuardError("'%s' is not an IPv4 address" % args.get("address"))
        hosts = _dns_hosts()
        same_name = [h for h in hosts
                     if str(h.get("domain", "")).strip().rstrip(".").lower() == domain]
        if same_name and not any(h.get("address") == address for h in same_name):
            raise GuardError(
                "%s already resolves to %s. `ip host` allows several addresses per "
                "name, so writing another one would load-balance the name instead "
                "of moving it - remove the old record first: "
                "remove_dns_host domain='%s'"
                % (domain, ", ".join(str(h.get("address")) for h in same_name), domain))
        if not same_name and len(hosts) >= DNS_HOST_LIMIT:
            raise GuardError(
                "the router already holds %d static `ip host` records and the "
                "documented limit is %d" % (len(hosts), DNS_HOST_LIMIT))
    except GuardError as e:
        return "Refused: %s" % e

    def _probe(after):
        # A name can hold several addresses (round-robin) - search all of
        # them, not just the first entry for this domain.
        for e in _entries(after):
            if (str(e.get("domain", "")).strip().rstrip(".").lower() == domain
                    and e.get("address") == address):
                return e.get("address")
        return None
    return _commit({"ip": {"host": {"domain": domain, "address": address}}},
                   "ip/host", args.get("dry_run", True),
                   "static DNS record %s -> %s" % (domain, address),
                   "address", address, _probe)


def tool_remove_dns_host(args):
    """`no ip host <domain> <address>`. The address is not optional in the
    router's command - the Keenetic command reference spells the removal form as
    `no ip host domain address` - so it is filled in from the tree rather than
    left out of the payload. A name holding several addresses is refused until
    the caller says which one."""
    try:
        domain = _norm_domain(args.get("domain"))
    except GuardError as e:
        return "Refused: %s" % e
    address = str(args.get("address", "") or "").strip()
    matches = [h for h in _dns_hosts()
               if str(h.get("domain", "")).strip().rstrip(".").lower() == domain]
    if address:
        matches = [h for h in matches if h.get("address") == address]
    if not matches:
        return "No static DNS record for %s%s" % (
            domain, (" -> %s" % address) if address else "")
    if len(matches) > 1:
        return ("%d records for %s (%s) - name the address to pick one"
                % (len(matches), domain,
                   ", ".join(str(h.get("address")) for h in matches)))
    rec = matches[0]

    def _probe(after):
        for e in _entries(after):
            if (str(e.get("domain", "")).strip().rstrip(".").lower() == domain
                    and e.get("address") == rec.get("address")):
                return e.get("address")
        return None
    return _commit({"ip": {"host": {"domain": rec.get("domain"),
                                    "address": rec.get("address"),
                                    "no": True}}},
                   "ip/host", args.get("dry_run", True),
                   "remove static DNS record %s -> %s"
                   % (rec.get("domain"), rec.get("address")),
                   "address", None, _probe)
