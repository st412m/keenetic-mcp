# Tools

Full reference for all 51 tools: what each one returns, and the rules the write tools enforce.

## System monitoring

- `get_system_info` — the router itself: firmware, model, uptime, CPU load, memory usage. Also returns an `mcp` block with `mcp_server_version`, `uptime_human` and `boot_time`, the exact reboot timestamp, and the latest keenetic-mcp release on GitHub: `latest_release`, `update_available` (true only when the latest tag is newer than `v<mcp_server_version>`; `null` with `release_compare: "unparsable"` when either version is not plain X.Y.Z), `release_checked_at`, and `release_check_error` after a failed check. The check runs in the background once a day, the first one 60 s after start; the tool only reads its result. With `MCP_RELEASE_CHECK=false` the block carries `"release_check": "disabled"` instead. The internet connection is in `get_internet_status`
- `get_internet_status` — internet connections that are up: address (the external IP), uptime, default-route flag, priority. Every interface, up or down, is in `get_interfaces`
- `get_interfaces` — every network interface as the router reports it (`show interface`): state, link, addresses, uptime, port speed. It carries no byte counters
- `get_traffic` — traffic per client, from the router's host table: total rx/tx bytes over all active clients and the top 10 clients by volume. It is not a per-interface counter
- `get_vpn_status` — status of all VPN interfaces (WireGuard, IPsec, L2TP, PPTP) with peer details

## WiFi

- `get_wifi` — WiFi radio status: channel, bandwidth, bitrate, temperature, connected stations count. Uses `show interface`; NDMS 5.x has no `show wireless` endpoint
- `get_wifi_stations` — currently connected WiFi stations with signal strength (RSSI), speed, traffic and mesh node (controller/extender)
- `get_site_survey` — scan nearby WiFi networks seen by the router's radios
- `get_channel_analysis` — the same scan, with channels ranked by congestion and the least busy channel recommended for 2.4GHz and 5GHz

## Clients

- `get_clients` — every host in the router's host table, wired and Wi-Fi, active or not: name, MAC, IP, mesh node (controller/extender), access point, link, uptime, traffic, signal, registration and access
- `get_unregistered_clients` — active devices not yet registered in the router (unknown devices), with first and last seen
- `get_dhcp_leases` — all devices holding an unexpired DHCP lease, including inactive and reserved devices; includes expiry time, activity and `reserved` status
- `get_dhcp_static` — static DHCP reservations (`ip dhcp host`), including devices without a current lease. Reserved devices can also appear in `get_dhcp_leases`
- `get_dhcp_pool` — DHCP capacity when a device gets no address or before adding reservations: occupied and free addresses, free ranges, idle reservations and active hosts with manually assigned addresses. Optional `pool` selects one pool; without it, all pools are returned. See [DHCP pool capacity](#dhcp-pool-capacity)
- `register_client` — register a device by MAC and give it a name. With `ip` it also writes a static DHCP reservation, the same `ip dhcp host` record as `set_dhcp_host`, at once and without `dry_run`
- `update_client` — change the name or static IP of a registered device. `ip` rewrites that reservation at once, without `dry_run`
- `block_client` — block a device by MAC address. An unregistered device is registered as "Blocked Device" first. `unblock_client` undoes it
- `unblock_client` — unblock a device blocked by `block_client`, by MAC address

### How client management works

- `get_unregistered_clients` shows devices that connected to the network but were never named or registered
- `get_dhcp_leases` shows all unexpired DHCP leases with time until expiry; `get_dhcp_static` shows fixed reservations, whether or not those devices currently hold a lease
- `register_client` assigns a name and optional static IP to a device
- `block_client` denies network access to a device. A device that is not yet registered is registered automatically as "Blocked Device" before blocking
- `unblock_client` restores access with a permit rule
- Blocking does not disconnect the device from WiFi and does not stop it from getting a DHCP lease. It cuts off internet and LAN access at the firewall level
- Registration lives in the `known host` tree (`Core::KnownHosts`), not in `ip hotspot host`, and every mutation is followed by `system configuration save`, without which the change does not survive a reboot
- These four tools answer with the [write tool response contract](#write-tool-response-contract), not with a plain string

### DHCP pool capacity

`router_used` is not occupancy: it counts current numeric-expiry leases and leaves out reservations whose devices are offline. `get_dhcp_pool` counts distinct addresses reserved, leased or used by the router itself. An address both reserved and leased counts once. A device leased at a different address from its reservation can occupy both addresses. `get_dhcp_leases` and `get_dhcp_static` remain the raw lists.

The answer is a JSON list, including when `pool` selects one pool. An unknown name returns a sentence listing existing pools. Each call reads the pool config, live pools, DHCP bindings, reservations and hotspot hosts once each, regardless of pool count. If a read fails, the answer names the failed source and does not return partial capacity numbers.

| Field | Meaning |
|---|---|
| `name`, `interface` | Pool name and configured binding interface, or `null` without a binding |
| `network`, `state`, `enabled` | Live network and state, plus the configured enabled flag; `0.0.0.0/0` becomes `null` |
| `begin`, `end`, `size` | Configured inclusive range and its address count |
| `lease_sec` | Integer lease time from the config, falling back to the live integer or nested lease value; `null` if neither supplies one |
| `occupied`, `free` | Distinct reserved, leased and router addresses in the range; `free` is `size` minus `occupied` |
| `reserved_in_range` | Distinct reserved addresses in the range, including idle devices |
| `leased_without_reservation` | Distinct leased addresses in the range that are not reserved; classification is by address |
| `free_ranges` | Consecutive free addresses as `192.0.2.10-192.0.2.12`, or a single address; at most 20 entries |
| `free_ranges_truncated` | Present and `true` when more than 20 free intervals exist |
| `dynamic_leases` | Leases on unreserved addresses in the range: `ip`, `mac`, `name`, `expires_sec`, `active` |
| `idle_reservations` | Reservations whose device is not active: `ip`, `mac`, `name`; names come from hotspot, then bindings when hotspot has no device, then empty |
| `unmanaged_in_range` | Active hosts whose address is neither reserved nor leased: `ip`, `mac`, `name`. These manually assigned addresses are reported but do not reduce `free` |
| `router_used` | The router's own lease counter, passed through for comparison |

A pool without a configured range returns only its identity, network/state/enabled fields, `begin`, `end` and `size` as `null`, `lease_sec`, and `note: "no range configured"`. Capacity counts and address lists are omitted.

## Configuration and network rules (read-only)

- `get_config` — the router's `running-config` with an optional case-insensitive regex filter. Secrets (`md5`, `nthash`, `psk`, `password`, `private-key`, long base64 keys) are masked unless `include_secrets: true`
- `get_config_state` — parsed `show/last-change`: when the config was last touched (given both in MSK and UTC), which agent and user touched it, and the `checksum` — the only reliable signal that a save has actually landed on disk. The raw `fail-safe` block is included as-is, but its `unsaved` field must **not** be branched on: it can read `false` while a save is still in flight. Compare `checksum` across two calls instead
- `diff_saved_config` — diffs `running-config` against `startup-config`, both read as CLI text via RCI (`more running-config`, `more startup-config`). Answers "what is not saved right now": it reports a difference for as long as `checksum` still shows the old value, which is the whole save window. It is not a way to catch a specific just-made write, since a single MCP round trip rarely beats that window. `only_in_running` / `only_in_startup` are line lists; both empty means fully saved. The config's service header (lines starting with `! $$`: agent, last change) is not part of the diff. Interface names are compared regardless of running-config writing system names (`Bridge0`) and startup-config writing aliases (`Home`). Secrets are masked on both sides before comparing. Not wired into the write tools — call it on demand
- `get_port_forwarding` — port forwarding / static NAT rules (`ip static`)
- `get_firewall_rules` — access-lists with their entries, `ip firewall` settings and interface access-groups
- `get_keendns_mappings` — KeenDNS / web application access mappings (`ip http proxy`) with their upstreams
- `get_dns_proxy` — DNS proxy status: upstream resolvers with their DoT SNI, the static A/AAAA records the router serves (parsed into domain/address/type rather than handed back as config lines), and the `ip host` config tree that `set_dns_host` / `remove_dns_host` write to, so a write can be verified without a second call. A missing `proxy-status` block is an error, not an empty list
- `get_schedule` — router schedules (the firmware auto-update window, and any others) with their name, weekday/time actions and seconds until the next fire. An unreadable tree produces an explicit **error**, never an empty list, so a failed read is never mistaken for "no window is configured". The weekday comes from the router's own resolved name (`Sat`); when only the config tree is available the day is reported as its raw number under `dow_number`, because the numbering is undocumented and both common conventions fit the samples. The tool merges the runtime view (`show/schedule` — next fire, seconds left, the resolved day name) with the human-readable name from the config tree
- `rci_query` — raw **read-only** query against the RCI tree: `GET /rci/show/<path>`, or `GET /rci/<path>` with `config_tree: true`. It cannot write: writing to RCI requires a POST body and this tool never sends one. Use the default tree for state and `config_tree` to inspect the exact write-shape of a settings branch. Paths that answer on KeeneticOS 5.1: `schedule`, `media`, `last-change`, `ip/hotspot`, `interface/<name>`; with `config_tree`: `ip/static`, `ip/dhcp/host`, `known/host`, `ip/host`, `opkg`. On 5.1.10 `clock`, `ntp` and `components` answer `{}` and `update` answers 404. Schedules and the DNS proxy have their own named tools. Blacklisted subtrees: `running-config` (use `get_config`), `crypto`, `ppp`, `user`. Output is capped at 40 000 characters

Port forwarding, firewall rules, static DHCP bindings and KeenDNS mappings are not exposed as RCI `show` endpoints in NDMS 5.x. They are present in `running-config`, which is what `get_port_forwarding`, `get_firewall_rules`, `get_dhcp_static` and `get_keendns_mappings` parse.

## Configuration changes (write)

Every tool below takes `dry_run`, and **it defaults to `true`**: the tool returns the exact payload it would send and changes nothing. Only an explicit JSON `false` permits a write; all other values, including `null`, `0`, `""` and `"false"`, remain dry runs. A real write is verified by re-reading the affected branch and, when appropriate, followed by `system configuration save`, without which a raw RCI write does not survive a reboot.

- `set_port_forwarding` — create or update an `ip static` rule. The target is addressed by **MAC**, not IP: pass `to_host` as a MAC, or as the IP of a registered host, which is resolved. An IP the router does not know is refused. Supports `to_port`, `end_port` (ranges), `comment` and `enable`, the last being the per-rule `disable` flag. Protected ports — this server's own and those in `MCP_PROTECTED_PORTS` — are refused
- `remove_port_forwarding` — delete a rule by `index` (from `get_port_forwarding`) or by `port`. Ambiguous matches are refused rather than guessed
- `set_keendns_mapping` / `remove_keendns_mapping` — manage `ip http proxy` entries: name → upstream host:port, published on the ndns domain with ssl redirect. Protected names — this server's own (`MCP_PROXY_NAME`) and those in `MCP_PROTECTED_PROXY_NAMES` — are refused
- `set_dhcp_host` / `remove_dhcp_host` — manage `ip dhcp host` reservations. An IP already reserved for a different MAC is refused. The device *name* lives in the known-host tree — use `register_client` / `update_client` for that
- `set_dhcp_pool` — change an existing pool's `begin`, `end` and/or `lease_sec`. Optional `pool` defaults to the only pool with a configured range; otherwise name it explicitly. A missing range endpoint is filled from the current range; a pool without a range requires both endpoints. Refuses unknown pools, invalid IPv4 addresses, reversed ranges, endpoints outside the pool network or equal to its network/broadcast address, a range containing the router's own address, and overlap with another pool. `lease_sec` must be an integer from 60 to 259200; booleans are refused. A pool with network `0.0.0.0/0` permits a lease change but refuses a range change. A call requesting none of these settings is refused; values already in place produce a no-op without a write or save
- `set_dns_host` / `remove_dns_host` — manage static DNS records (`ip host <domain> <address>`) served by the router's own DNS proxy. This is the LAN half of a split-horizon setup: public DNS sends a name to the WAN address, this record sends clients inside the network straight to the reverse proxy. `ip host` accepts several addresses for one name and round-robins them, so a name that already resolves elsewhere is refused rather than extended. Remove the old record first. Removal needs both name and address (the router's own `no ip host domain address` form), and the address is read from the config tree unless a name holds several. The documented ceiling of 64 records is checked before writing

`set_dhcp_pool` includes `free_before`, `free_after` and a `warnings` list in both dry runs and real write answers. Warnings name unreserved leases left outside the new range (those devices change address at renewal), fewer than five free addresses including zero, and active hosts with manually assigned addresses inside the new range. Free counts are `null` when no range exists. Verification compares the whole pool configuration with the requested result, ignoring derived `range.size`; losing `bind` or `enable` fails intent verification. The tool sends only requested range/lease settings, never `bind` or `enable`.

A range change restarts the router's DHCP server. On a mesh system, extenders re-apply the segment and briefly disconnect their Wi-Fi clients. In one measurement on KN-1010 with a KN-1011 extender running KeeneticOS 5.1.10, the DHCP restart took about 2 s and extender clients re-associated within about 30 s; these are observed timings, not guarantees. When bindings or the hotspot table contain an entry with `mode: "extender"`, the tool appends a mesh-disruption warning after the existing warnings in both dry runs and real write answers. It adds no mesh warning without an extender or for a lease-only change. The effect of a lease-only change on a live pool has not been measured.

Port forwarding targets are addressed by MAC, not by IP (`ip static tcp GigabitEthernet1 8123 aa:bb:cc:dd:ee:ff`).

`disable` in an `ip static` rule is a **per-rule attribute**, not a global switch for the whole block. In `running-config` it is emitted as a separate `ip static disable` line that continues the *preceding* rule, which reads like a global directive and is not one. Confirm with `rci_query path='ip/static' config_tree=true`, where the flag sits inside its own rule object.

Static DNS records live in two places that do not look alike: `ip host` in the config tree (what `set_dns_host` writes, `{domain, address}` objects) and `static_a` / `static_aaaa` lines inside the DNS proxy's generated config (what the proxy actually serves, including records the router creates for itself). `get_dns_proxy` returns both. The trailing number on a `static_a` line is the router's own flag and is not a reliable marker of "user-created"; it is passed through unread.

### Protected objects

The guards live in code, not in the tool descriptions. The server always protects itself, regardless of configuration and with no way to switch it off: its own port (`MCP_PORT`), the `127.0.0.1:<MCP_PORT>` upstream and its own proxy name (`MCP_PROXY_NAME`, default `keenetic-mcp`).

Everything else goes in `.env`: `MCP_PROTECTED_PORTS`, `MCP_PROTECTED_PROXY_NAMES`, `MCP_PROTECTED_UPSTREAMS`. See [configuration.md](configuration.md#protected-objects) for the full rules.

The refusal runs in both directions: a protected port cannot be removed **and** cannot be forwarded in the first place. Listing a port that is not forwarded today therefore also blocks publishing it later.

A protected object is refused outright, and the message names the port or the object. Changing it means doing so in the web interface, or taking it out of `.env` first.

## Write tool response contract

Thirteen tools write to the router: the four pairs above (`set_port_forwarding` / `remove_port_forwarding`, `set_keendns_mapping` / `remove_keendns_mapping`, `set_dhcp_host` / `remove_dhcp_host`, `set_dns_host` / `remove_dns_host`), `set_dhcp_pool`, plus `register_client`, `update_client`, `block_client` and `unblock_client`. Real write answers share these fields:

| Field | Meaning |
|---|---|
| `errors` | Only what the router itself returned (`status` / `code` / `ident` / `message`). Never a synthetic entry |
| `intent_error` | `null`, or `{field, requested, actual, message}` when the router accepted the write with no error but the tree still shows the old value: a silent no-op that `errors` alone cannot see |
| `transport_error` | `null`, or the exception text when the connection dropped or timed out while reading the response. The write may still have reached the router; this field is separate from `errors` for that reason |
| `matches_intent` | Bool, or `null` when pool verification could not be read. Whether the value now on the router equals what was **requested**, not whether it differs from what was there **before**. This is what the tool's success is judged on |
| `changed` | Informational only, not a success signal. A record that changed but still does not match what was requested is `changed: true` and a failed write at the same time |
| `save_attempted` | Bool. Whether a save was even tried. It is not tried when nothing actually landed |
| `config_saved` | Bool, or `null` when pool verification could not be read. `true` only once the save request itself came back with no RCI error |
| `save_verified` | Bool, or `null` when pool verification could not be read. Whether the checksum on disk was actually seen to change |
| `save_detail` | The full object `_save_config` returns |

A write of a value that was already correct and a silently ignored write both read `changed: false`. `matches_intent` is what tells them apart.

If the pool's post-write read fails, `set_dhcp_pool` retains `sent` and returns `verification_error` with a note that the write was attempted but its result and save state are unknown. `changed`, `matches_intent`, `config_saved` and `save_verified` are `null`; `save_attempted` is `false`. Check `get_dhcp_pool` and `diff_saved_config`. A failed read before the POST explicitly says nothing was sent.

`config_saved: true` means the save request came back with no RCI error. It does not mean the save has landed on disk. `save_verified` is that signal.

### `save_detail.status: "pending"` is a normal outcome, not an error

- The write tool polls the checksum every 250 ms for at most 7 s, then returns `pending` if the save has not landed. Both figures are constants in `helpers.py`, not settings
- `pending` means the write applied and the save is still settling. It is not a failure. Failures are `errors` (the router said no) and `intent_error` (the router said nothing and did nothing)
- The cap is finite: polling blocks this single-threaded server for its duration
- `fail-safe.unsaved` inside `show/last-change` is not a save indicator: it can read `false` while a save is still in flight. Compare `checksum` across two calls instead
- `show/last-change`'s `date` is stamped when a save starts; `checksum` changes when it finishes. `show/last-change` tracks `running-config` specifically

## Tool annotations

Every tool in `tools/list` carries a `title` and MCP `annotations` with all four hints set explicitly: `readOnlyHint`, `destructiveHint`, `idempotentHint`, `openWorldHint`. A client uses them to decide what to ask the user to confirm.

| DHCP pool tool | `readOnlyHint` | `destructiveHint` | `idempotentHint` | `openWorldHint` |
|---|---|---|---|---|
| `get_dhcp_pool` | `true` | `false` | `true` | `false` |
| `set_dhcp_pool` | `false` | `true` | `true` | `false` |

A hint describes the worst case of a real call. `dry_run` is not taken into account: a tool that defaults to `dry_run=true` is annotated by what it does with `dry_run=false`.

- **Destructive** (`destructiveHint: true`) — `set_port_forwarding`, `remove_port_forwarding`, `set_keendns_mapping`, `remove_keendns_mapping`, `set_dhcp_host`, `remove_dhcp_host`, `set_dhcp_pool`, `remove_dns_host`, `register_client`, `update_client`, `block_client`, `unblock_client`, `reboot`, `backup_config`, `backup_mcp_config`, `test_watch_rule`. "Create or update" counts as destructive, because an update overwrites the previous value
- **Writing, not destructive** — `set_dns_host`, which only adds a record and refuses a name that already resolves elsewhere, and `dump_log`, which writes a new timestamped file on every call
- **Open world** (`openWorldHint: true`) — `run_ping` and `test_watch_rule`, whose target is an arbitrary host or URL. The router, the mesh extenders and the NAS configured in `.env` count as a closed domain

Every other tool is read-only. The annotations are advice to the client, not a gate: what the plain-HTTP route refuses is decided by the explicit mutating set in `http_tools.py` (see [http-api.md](http-api.md#read-only-by-default)), and a test checks that the two agree.

## Diagnostics

- `get_log` — system log with timestamps, optional line count (1–2000, default 50), text filter and time window (`since` / `until`, accepting `HH:MM`, `HH:MM:SS` or `Jul 24 08:00`). Without a filter or time window it reads exactly the last `lines` entries. With one it searches the last 2000 entries; when that window is full (and, with `since`, starts later than `since`), the answer begins with `[!] Searched the last 2000 log lines only; older entries were not read.`
- `get_log_by_device` — log lines about one device. The given MAC, IP or name is expanded to all of that device's known MACs, IPs and names before matching. Searches the last 2000 entries, with the same note when that window is full. No time window; that is `get_log`
- `run_ping` — ping a host directly from the router, returns latency and packet loss
- `get_watch_status` — watcher state: rules file, per-rule poll interval, cooldown, seconds to the next poll, match/sent/failed counters and the last delivery error
- `test_watch_rule` — render a watcher rule's outbound call with sample values (`dry_run` true by default) or actually send it, to prove the receiver is reachable from the router. Credentials in the rendered view are masked; the call itself uses the real values

The router's log buffer holds about 4000 entries. Reading 2000 takes about 4 s, the whole buffer about 15 s, and the router answers one such request at a time; every tool reads a window of the last entries instead.

### Log timestamps after a reboot

Until NTP answers, log entries carry a time restored from flash, which can be days off. `get_log` compares timestamps against the router's uptime and prefixes its output with `[!] N of these entries are stamped BEFORE this boot` when it finds impossible dates. `Ntp::Client: time synchronized` in the log marks where real time starts. A `since`/`until` window still matches those wrong dates.

A log line with no parsable timestamp inherits the timestamp of the line above it rather than being dropped from a `since`/`until` window.

## Mesh

- `get_mesh_nodes` — Mesh Wi-Fi nodes: controller and extenders with firmware, uptime and connection speed
- `get_extender_log` — system log directly from mesh extender(s); extenders are discovered automatically, optional filter by IP, line count and text. Without a text filter it reads the last `lines` entries of each extender, with one it searches the last 1000. Each extender is logged into separately with `KEENETIC_USER` / `KEENETIC_PASS`, so this tool needs the password even when the controller is read through the local RCI; without it the tool says so. Extenders come from the hotspot table, with no hardcoded IPs

Mesh extender clients are fully visible in `get_clients` and `get_wifi_stations`. Each device carries a `node` field (`controller` or `extender`) naming the mesh node it is connected to.

## Storage and Entware

- `get_media` — internal flash and USB drives: partition UUID, label, filesystem, state, free space and which subsystem uses the partition (e.g. `opkg`). Use it to check whether the Entware drive is healthy
- `get_opkg_status` — which drive OPKG is bound to, the initrc path, and whether `/opt` is **actually mounted**. `opt_mounted: false` means the server is running on an unmounted `/opt`; see [troubleshooting.md](troubleshooting.md). It also reports, read from opkg's own files without running `opkg`:
  - `python` — version and path of the Python running this server, and whether it has `ssl`
  - `packages` — the number of installed packages (`/opt/lib/opkg/status`) and the versions of `python3`, `curl` and `rsync`; with `all_packages: true` also the full list under `all`
  - `feed` — every cached feed list in `/opt/var/opkg-lists/` with the time it was last refreshed by `opkg update` and its age in days, and `differs`: installed packages whose version string differs from the one in those lists. The comparison is string inequality, not "newer"; a package in no list is not compared. Lists older than 30 days add a `hint` to run `opkg update` first
  - A file that cannot be read turns its field into `{"error": ...}`; the tool itself does not fail

## Backups and management

- `backup_config` — start a router config backup now, to the NAS over rsync, or to `BACKUP_PATH` when rsync is not configured. It returns at once, before the copy is done; `list_backups` confirms the file arrived
- `backup_mcp_config` — back up **this server's own** files that no release restores (`.env`, `watch_rules.json`, the Entware init script) to the NAS. Runs synchronously and reports what happened, including a round-trip md5 check. See [backup.md](backup.md#backing-up-the-servers-own-configuration)
- `list_backups` — list the files already on the NAS backup path (`rsync --list-only`): router config backups, log dumps and this server's config snapshots. It confirms the scheduled backups arrive
- `dump_log` — snapshot the last 2000 router log entries and rsync them to the NAS backup path (RAM staging, no flash writes)
- `reboot` — reboot the router. It takes effect at once and cannot be cancelled; the server is unreachable until the router has booted

## Security

- `get_web_access` — web applications published via KeenDNS as the router serves them now, read from the generated nginx config. `get_keendns_mappings` shows the configured mappings with their upstreams (running-config); comparing the two catches stale entries

## Links

- [configuration.md](configuration.md) — every `.env` variable
- [http-api.md](http-api.md) — calling these tools over plain HTTP
- [watcher.md](watcher.md) — `get_watch_status` and `test_watch_rule` in context
- [backup.md](backup.md) — what `backup_config` and `backup_mcp_config` do
