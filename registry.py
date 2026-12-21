from tools_config import tool_diff_saved_config, tool_get_config, tool_get_config_state, tool_get_dhcp_static, tool_get_firewall_rules, tool_get_keendns_mappings, tool_get_port_forwarding, tool_rci_query, tool_remove_dhcp_host, tool_remove_dns_host, tool_remove_keendns_mapping, tool_remove_port_forwarding, tool_set_dhcp_host, tool_set_dns_host, tool_set_keendns_mapping, tool_set_port_forwarding
from tools_network import tool_get_channel_analysis, tool_get_clients, tool_get_dhcp_leases, tool_get_extender_log, tool_get_interfaces, tool_get_internet_status, tool_get_log, tool_get_log_by_device, tool_get_mesh_nodes, tool_get_site_survey, tool_get_traffic, tool_get_unregistered_clients, tool_get_vpn_status, tool_get_web_access, tool_get_wifi, tool_get_wifi_stations, tool_get_dns_proxy
from tools_system import tool_backup_config, tool_backup_mcp_config, tool_block_client, tool_dump_log, tool_get_media, tool_get_opkg_status, tool_get_system_info, tool_list_backups, tool_reboot, tool_register_client, tool_run_ping, tool_unblock_client, tool_update_client, tool_get_schedule
from toolmeta import meta
from tools_config import tool_get_dhcp_pool, tool_set_dhcp_pool
import core


WRITE_TOOLS = {
    "set_dhcp_pool": {
        **meta("Set DHCP pool range", read_only=False, destructive=True, idempotent=True, open_world=False),
        "description": (
            "Change an existing DHCP pool range and/or lease time. dry_run defaults to true: "
            "shows the payload, free addresses before/after and warnings without writing. "
            "Refuses invalid, overlapping or unsafe ranges. Use get_dhcp_pool first. "
            "Real writes are saved and the whole pool configuration is checked against intent. "
            "A range change restarts the router's DHCP server and briefly disconnects "
            "the Wi-Fi clients of mesh extenders."
        ),
        "inputSchema": {"type": "object", "properties": {
            "pool": {"type": "string", "description": "Pool name; default: the only pool with a range"},
            "begin": {"type": "string", "description": "First IPv4 address (inclusive)"},
            "end": {"type": "string", "description": "Last IPv4 address (inclusive)"},
            "lease_sec": {"type": "integer", "minimum": 60, "maximum": 259200,
                          "description": "Lease duration in seconds"},
            "dry_run": {"type": "boolean", "default": True, "description": "Default true"},
        }},
        "fn": tool_set_dhcp_pool,
    },
    "set_port_forwarding": {
        **meta("Set port forwarding rule", read_only=False, destructive=True, idempotent=False, open_world=False),
        "description": (
            "Create or update a port forwarding rule ('ip static'). The target is "
            "addressed by MAC: pass to_host as a MAC, or as an IP that belongs to a "
            "registered host (it is resolved, and refused if unknown). dry_run is "
            "TRUE by default - it returns the payload without sending it. A real "
            "write is saved to startup-config and verified by re-reading the tree. "
            "Protected ports (this server's own and MCP_PROTECTED_PORTS) are refused in code."
        ),
        "inputSchema": {"type": "object", "properties": {
            "port": {"type": "integer", "description": "External port"},
            "to_host": {"type": "string", "description": "Target MAC, or IP of a registered host"},
            "protocol": {"type": "string", "description": "tcp (default) or udp"},
            "interface": {"type": "string", "description": "WAN interface, default GigabitEthernet1"},
            "to_port": {"type": "integer", "description": "Internal port, if different"},
            "end_port": {"type": "integer", "description": "End of external port range"},
            "comment": {"type": "string", "description": "Rule comment"},
            "enable": {"type": "boolean", "description": "false disables the rule (per-rule flag)"},
            "dry_run": {"type": "boolean", "description": "Default true"},
        }, "required": ["port", "to_host"]},
        "fn": tool_set_port_forwarding,
    },
    "remove_port_forwarding": {
        **meta("Remove port forwarding rule", read_only=False, destructive=True, idempotent=True, open_world=False),
        "description": (
            "Delete a port forwarding rule, selected by index (from "
            "get_port_forwarding) or by port. Refuses ambiguous matches and "
            "protected ports. dry_run is TRUE by default. Re-create with set_port_forwarding."
        ),
        "inputSchema": {"type": "object", "properties": {
            "index": {"type": "string", "description": "Rule index hash"},
            "port": {"type": "integer", "description": "External port, if index is unknown"},
            "protocol": {"type": "string", "description": "Narrow a port match to tcp/udp"},
            "dry_run": {"type": "boolean", "description": "Default true"},
        }},
        "fn": tool_remove_port_forwarding,
    },
    "set_keendns_mapping": {
        **meta("Set KeenDNS mapping", read_only=False, destructive=True, idempotent=True, open_world=False),
        "description": (
            "Create or update a KeenDNS web-access mapping ('ip http proxy'): "
            "name -> upstream host:port, published on the ndns domain with ssl "
            "redirect. Protected names (this server's own and MCP_PROTECTED_PROXY_NAMES) "
            "are refused in code. dry_run is TRUE by default."
        ),
        "inputSchema": {"type": "object", "properties": {
            "name": {"type": "string", "description": "Subdomain label, e.g. 'grafana'"},
            "host": {"type": "string", "description": "Upstream IP or MAC (127.0.0.1 for the router itself)"},
            "port": {"type": "integer", "description": "Upstream port"},
            "proto": {"type": "string", "description": "http (default) or https"},
            "security_level": {"type": "string", "description": "public (default) or private"},
            "dry_run": {"type": "boolean", "description": "Default true"},
        }, "required": ["name", "host", "port"]},
        "fn": tool_set_keendns_mapping,
    },
    "remove_keendns_mapping": {
        **meta("Remove KeenDNS mapping", read_only=False, destructive=True, idempotent=True, open_world=False),
        "description": "Delete a KeenDNS mapping by name. Protected names are refused. dry_run is TRUE by default. Re-create with set_keendns_mapping.",
        "inputSchema": {"type": "object", "properties": {
            "name": {"type": "string", "description": "Mapping name"},
            "dry_run": {"type": "boolean", "description": "Default true"},
        }, "required": ["name"]},
        "fn": tool_remove_keendns_mapping,
    },
    "set_dhcp_host": {
        **meta("Set static DHCP reservation", read_only=False, destructive=True, idempotent=True, open_world=False),
        "description": (
            "Create or update a static DHCP reservation ('ip dhcp host'). Refuses "
            "an IP already reserved for a different MAC. The device NAME lives in "
            "the known-host tree - use register_client/update_client for that. "
            "dry_run is TRUE by default."
        ),
        "inputSchema": {"type": "object", "properties": {
            "mac": {"type": "string", "description": "MAC address"},
            "ip": {"type": "string", "description": "IPv4 address to pin"},
            "dry_run": {"type": "boolean", "description": "Default true"},
        }, "required": ["mac", "ip"]},
        "fn": tool_set_dhcp_host,
    },
    "remove_dhcp_host": {
        **meta("Remove static DHCP reservation", read_only=False, destructive=True, idempotent=True, open_world=False),
        "description": "Delete a static DHCP reservation by MAC. dry_run is TRUE by default. Re-create with set_dhcp_host.",
        "inputSchema": {"type": "object", "properties": {
            "mac": {"type": "string", "description": "MAC address"},
            "dry_run": {"type": "boolean", "description": "Default true"},
        }, "required": ["mac"]},
        "fn": tool_remove_dhcp_host,
    },
    "set_dns_host": {
        **meta("Add static DNS record", read_only=False, destructive=False, idempotent=True, open_world=False),
        "description": (
            "Create a static DNS record ('ip host <domain> <address>') served by "
            "the router's own DNS proxy - the LAN half of a split-horizon setup, "
            "where the same name must resolve to an internal reverse proxy inside "
            "the network and to the WAN address outside it. A name that already "
            "resolves to a different address is refused rather than extended: "
            "'ip host' accepts several addresses per name and would round-robin "
            "it. Remove the old record first. dry_run is TRUE by default; a real "
            "write is saved to startup-config and verified by re-reading the tree."
        ),
        "inputSchema": {"type": "object", "properties": {
            "domain": {"type": "string", "description": "Domain name, e.g. 'grafana.example.com'"},
            "address": {"type": "string", "description": "IPv4 address the name should resolve to"},
            "dry_run": {"type": "boolean", "description": "Default true"},
        }, "required": ["domain", "address"]},
        "fn": tool_set_dns_host,
    },
    "remove_dns_host": {
        **meta("Remove static DNS record", read_only=False, destructive=True, idempotent=True, open_world=False),
        "description": (
            "Delete a static DNS record ('no ip host <domain> <address>'). The "
            "address is looked up in the config tree, because the router's removal "
            "form needs both the name and the address; pass it explicitly only to "
            "disambiguate a name that holds several. dry_run is TRUE by default. "
            "Re-create with set_dns_host."
        ),
        "inputSchema": {"type": "object", "properties": {
            "domain": {"type": "string", "description": "Domain name to remove"},
            "address": {"type": "string", "description": "Address, only needed if the name has several"},
            "dry_run": {"type": "boolean", "description": "Default true"},
        }, "required": ["domain"]},
        "fn": tool_remove_dns_host,
    },
}


TOOLS = {
    "get_system_info": {
        **meta("Get system info", read_only=True, destructive=False, idempotent=True, open_world=False),
        "description": "Router firmware, model, uptime, CPU load and memory, plus this server's version, boot time and the latest keenetic-mcp release on GitHub (checked in the background once a day; MCP_RELEASE_CHECK=false turns it off). Internet connection and external IP are in get_internet_status.",
        "inputSchema": {"type": "object", "properties": {}},
        "fn": tool_get_system_info,
    },
    "get_clients": {
        **meta("List clients", read_only=True, destructive=False, idempotent=True, open_world=False),
        "description": "Every host in the router's host table, wired and Wi-Fi, active or not: name, MAC, IP, mesh node, access point, link, uptime, traffic, signal, registration and access. Only active unregistered devices: get_unregistered_clients; Wi-Fi association details per station: get_wifi_stations.",
        "inputSchema": {"type": "object", "properties": {}},
        "fn": tool_get_clients,
    },
    "get_unregistered_clients": {
        **meta("List unregistered clients", read_only=True, destructive=False, idempotent=True, open_world=False),
        "description": "Active devices that are not registered (unknown to the router), with first and last seen. Register one with register_client; the full host list is get_clients.",
        "inputSchema": {"type": "object", "properties": {}},
        "fn": tool_get_unregistered_clients,
    },
    "get_dhcp_leases": {
        **meta("List DHCP leases", read_only=True, destructive=False, idempotent=True, open_world=False),
        "description": "All devices holding an unexpired DHCP lease, including inactive devices and reserved devices. Includes expiry, hotspot activity and reserved status. Static reservations: get_dhcp_static; capacity: get_dhcp_pool.",
        "inputSchema": {"type": "object", "properties": {}},
        "fn": tool_get_dhcp_leases,
    },
    "get_dhcp_pool": {
        **meta("Get DHCP pool usage", read_only=True, destructive=False, idempotent=True, open_world=False),
        "description": (
            "Check DHCP capacity when a device gets no address or before adding reservations. "
            "Counts reserved and leased addresses and the router address once; router_used "
            "alone is not occupancy. Includes free ranges, idle reservations and manually "
            "addressed active hosts. get_dhcp_leases and get_dhcp_static are the raw lists."
        ),
        "inputSchema": {"type": "object", "properties": {
            "pool": {"type": "string", "description": "Optional pool name; default: all pools"},
        }},
        "fn": tool_get_dhcp_pool,
    },
    "get_interfaces": {
        **meta("Get interfaces", read_only=True, destructive=False, idempotent=True, open_world=False),
        "description": "Every network interface as the router reports it (show interface): state, link, addresses, uptime, port speed. No byte counters: traffic per client is in get_traffic; only the internet uplinks that are up are in get_internet_status.",
        "inputSchema": {"type": "object", "properties": {}},
        "fn": tool_get_interfaces,
    },
    "get_log": {
        **meta("Read router log", read_only=True, destructive=False, idempotent=True, open_world=False),
        "description": "Get system log entries with timestamps. Supports an optional time window via since/until ('HH:MM', 'HH:MM:SS' or 'Jul 24 08:00'). For lines about one device (by MAC, IP or name) use get_log_by_device.",
        "inputSchema": {"type": "object", "properties": {
            "lines": {"type": "integer", "description": "Number of lines (default 50)"},
            "filter": {"type": "string", "description": "Filter text to search in log lines"}, "since": {"type": "string", "description": "Only entries at or after this time"}, "until": {"type": "string", "description": "Only entries at or before this time"}}},
        "fn": tool_get_log,
    },
    "get_log_by_device": {
        **meta("Read log by device", read_only=True, destructive=False, idempotent=True, open_world=False),
        "description": "Router log lines about one device: the given MAC, IP or name is expanded to all of that device's known MACs, IPs and names. No time window; for the whole log or since/until use get_log.",
        "inputSchema": {"type": "object", "properties": {
            "device": {"type": "string", "description": "MAC address, IP address or device name"},
            "lines": {"type": "integer", "description": "Number of lines (default 50)"},
        }, "required": ["device"]},
        "fn": tool_get_log_by_device,
    },
    "get_wifi": {
        **meta("Get Wi-Fi status", read_only=True, destructive=False, idempotent=True, open_world=False),
        "description": "Wi-Fi radios: channel, bandwidth, bitrate, temperature, number of connected stations. The stations themselves: get_wifi_stations; nearby networks: get_site_survey.",
        "inputSchema": {"type": "object", "properties": {}},
        "fn": tool_get_wifi,
    },
    "get_wifi_stations": {
        **meta("List Wi-Fi stations", read_only=True, destructive=False, idempotent=True, open_world=False),
        "description": "Wi-Fi stations associated right now, with signal strength, traffic, device name and mesh node (controller/extender). Wired devices and inactive hosts are in get_clients.",
        "inputSchema": {"type": "object", "properties": {}},
        "fn": tool_get_wifi_stations,
    },
    "get_traffic": {
        **meta("Get traffic summary", read_only=True, destructive=False, idempotent=True, open_world=False),
        "description": "Traffic per client: total rx/tx bytes over all active clients and the top 10 clients by volume, from the router's host table. Interface state and addresses are in get_interfaces; internet uplinks in get_internet_status.",
        "inputSchema": {"type": "object", "properties": {}},
        "fn": tool_get_traffic,
    },
    "get_internet_status": {
        **meta("Get internet status", read_only=True, destructive=False, idempotent=True, open_world=False),
        "description": "Internet connections that are up: address (the external IP), uptime, default-route flag, priority. Firmware, load and uptime of the router itself are in get_system_info. All interfaces, up or down: get_interfaces.",
        "inputSchema": {"type": "object", "properties": {}},
        "fn": tool_get_internet_status,
    },
    "get_site_survey": {
        **meta("Scan nearby Wi-Fi networks", read_only=True, destructive=False, idempotent=True, open_world=False),
        "description": "Scan and list nearby Wi-Fi networks seen by the router's radios. A channel recommendation from the same scan: get_channel_analysis.",
        "inputSchema": {"type": "object", "properties": {}},
        "fn": tool_get_site_survey,
    },
    "get_channel_analysis": {
        **meta("Analyze Wi-Fi channels", read_only=True, destructive=False, idempotent=True, open_world=False),
        "description": "Scan nearby Wi-Fi networks, rank channels by congestion and recommend the least busy one. The raw list of networks: get_site_survey.",
        "inputSchema": {"type": "object", "properties": {}},
        "fn": tool_get_channel_analysis,
    },
    "get_vpn_status": {
        **meta("Get VPN status", read_only=True, destructive=False, idempotent=True, open_world=False),
        "description": "Get status of all VPN interfaces (WireGuard, IPsec, L2TP, PPTP)",
        "inputSchema": {"type": "object", "properties": {}},
        "fn": tool_get_vpn_status,
    },
    "get_web_access": {
        **meta("List published web apps", read_only=True, destructive=False, idempotent=True, open_world=False),
        "description": "Web apps published via KeenDNS as the router serves them now (generated nginx config). Configured mappings with their upstreams are in get_keendns_mappings.",
        "inputSchema": {"type": "object", "properties": {}},
        "fn": tool_get_web_access,
    },
    "run_ping": {
        **meta("Ping host", read_only=True, destructive=False, idempotent=True, open_world=True),
        "description": "Ping a host from the router and return latency and packet loss",
        "inputSchema": {"type": "object", "properties": {
            "host": {"type": "string", "description": "Host or IP to ping"},
            "count": {"type": "integer", "description": "Number of packets (default 4)"},
        }, "required": ["host"]},
        "fn": tool_run_ping,
    },
    "register_client": {
        **meta("Register client", read_only=False, destructive=True, idempotent=True, open_world=False),
        "description": "Register a device by MAC address and give it a name. With ip, also pins a static DHCP reservation - the same record set_dhcp_host writes, but at once, without dry_run. Change the name or IP later with update_client.",
        "inputSchema": {"type": "object", "properties": {
            "mac": {"type": "string", "description": "MAC address, e.g. aa:bb:cc:dd:ee:ff"},
            "name": {"type": "string", "description": "Device name"},
            "ip": {"type": "string", "description": "Optional static IP address"},
        }, "required": ["mac", "name"]},
        "fn": tool_register_client,
    },
    "update_client": {
        **meta("Update client", read_only=False, destructive=True, idempotent=True, open_world=False),
        "description": "Change the name or the static IP of a registered device. ip rewrites the DHCP reservation (the record set_dhcp_host writes) at once, without dry_run.",
        "inputSchema": {"type": "object", "properties": {
            "mac": {"type": "string", "description": "MAC address, e.g. aa:bb:cc:dd:ee:ff"},
            "name": {"type": "string", "description": "New device name"},
            "ip": {"type": "string", "description": "New static IP address"},
        }, "required": ["mac"]},
        "fn": tool_update_client,
    },
    "block_client": {
        **meta("Block client", read_only=False, destructive=True, idempotent=True, open_world=False),
        "description": "Block a device by MAC address. An unregistered device is registered as 'Blocked Device' first. Undo with unblock_client.",
        "inputSchema": {"type": "object", "properties": {
            "mac": {"type": "string", "description": "MAC address to block, e.g. aa:bb:cc:dd:ee:ff"},
        }, "required": ["mac"]},
        "fn": tool_block_client,
    },
    "unblock_client": {
        **meta("Unblock client", read_only=False, destructive=True, idempotent=True, open_world=False),
        "description": "Unblock a device blocked by block_client, by MAC address.",
        "inputSchema": {"type": "object", "properties": {
            "mac": {"type": "string", "description": "MAC address to unblock, e.g. aa:bb:cc:dd:ee:ff"},
        }, "required": ["mac"]},
        "fn": tool_unblock_client,
    },
    "get_mesh_nodes": {
        **meta("List mesh nodes", read_only=True, destructive=False, idempotent=True, open_world=False),
        "description": "Get Mesh Wi-Fi system nodes: controller and extenders with client count, firmware, uptime and connection speed",
        "inputSchema": {"type": "object", "properties": {}},
        "fn": tool_get_mesh_nodes,
    },
    "get_extender_log": {
        **meta("Read extender log", read_only=True, destructive=False, idempotent=True, open_world=False),
        "description": "Get system log from mesh extender(s). Extenders are discovered automatically. If extender_ip is not specified, fetches logs from all active extenders.",
        "inputSchema": {"type": "object", "properties": {
            "extender_ip": {"type": "string", "description": "Extender IP address (optional, default: all extenders)"},
            "lines": {"type": "integer", "description": "Number of log lines per extender (default 50)"},
            "filter": {"type": "string", "description": "Filter text to search in log lines"},
        }},
        "fn": tool_get_extender_log,
    },
    "reboot": {
        **meta("Reboot router", read_only=False, destructive=True, idempotent=False, open_world=False),
        "description": "Reboot the router. Takes effect at once and cannot be cancelled; this server is unreachable until the router has booted.",
        "inputSchema": {"type": "object", "properties": {}},
        "fn": tool_reboot,
    },
    "backup_config": {
        **meta("Back up router config", read_only=False, destructive=True, idempotent=False, open_world=False),
        "description": "Start a router config backup now, to the NAS over rsync (or to the local backup path when rsync is not configured). Returns at once, before the copy is done: confirm the file with list_backups. This server's own files (.env, watch rules, init script) are backed up by backup_mcp_config.",
        "inputSchema": {"type": "object", "properties": {}},
        "fn": tool_backup_config,
    },
    "backup_mcp_config": {
        **meta("Back up MCP config files", read_only=False, destructive=True, idempotent=True, open_world=False),
        "description": (
            "Back up this server's own files that no release or git pull "
            "restores (.env, watch_rules.json, the Entware init script) to the NAS. Refreshes "
            "the mcp-config/ mirror every run and writes a dated snapshot only "
            "when the content changed. Runs synchronously and reports what "
            "happened, including a round-trip md5 check of the mirror. Staging "
            "is in /tmp (RAM): nothing is written to the USB stick. The router's "
            "own config: backup_config."
        ),
        "inputSchema": {"type": "object", "properties": {
            "verify": {"type": "boolean", "description": "Read the mirror back and compare md5 (default true)"},
        }},
        "fn": tool_backup_mcp_config,
    },
    "dump_log": {
        **meta("Dump router log to NAS", read_only=False, destructive=False, idempotent=False, open_world=False),
        "description": "Snapshot the current router log and rsync it to the NAS backup path (RAM-only staging, no flash writes). Useful to preserve the log before a reboot.",
        "inputSchema": {"type": "object", "properties": {}},
        "fn": tool_dump_log,
    },
    "rci_query": {
        **meta("Query RCI tree", read_only=True, destructive=False, idempotent=True, open_world=False),
        "description": (
            "Raw READ-ONLY query against the router's RCI tree, answered as JSON. "
            "Performs GET /rci/show/<path> (live state), or GET /rci/<path> with "
            "config_tree (the configuration as a tree, in the shape the write "
            "tools send); it cannot write, because writing requires a POST body "
            "and this tool never sends one. Use it for state that has no "
            "dedicated tool; the config as text lines is get_config. Paths that "
            "answer on KeeneticOS 5.1: 'schedule', 'media', 'last-change', "
            "'ip/hotspot', 'interface/<name>' (e.g. 'interface/GigabitEthernet1'); "
            "with config_tree: 'ip/static', 'ip/dhcp/host', 'known/host', "
            "'ip/host', 'opkg'. Blacklisted: running-config (use get_config), "
            "crypto, ppp, user."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Path under /rci/show/, e.g. 'media'"},
                "config_tree": {"type": "boolean", "description": "Read /rci/<path> (config tree) instead of /rci/show/<path>. Use it to see write-shapes, e.g. 'ip/static'"}
            },
            "required": ["path"],
        },
        "fn": tool_rci_query,
    },
    "get_config": {
        **meta("Read running config", read_only=True, destructive=False, idempotent=True, open_world=False),
        "description": (
            "Read the router's running-config as text lines, with an optional "
            "regex filter. "
            "Secrets (md5/nthash/psk/password/private-key) are masked unless "
            "include_secrets is true. Examples: filter='ip static' for port "
            "forwarding, 'access-list' for firewall, 'ip dhcp host' for static "
            "reservations, 'ip http proxy' for KeenDNS. A setting as a JSON "
            "tree: rci_query; when the config was last saved: get_config_state; "
            "what is not saved yet: diff_saved_config."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "filter": {"type": "string", "description": "Case-insensitive regex"},
                "limit": {"type": "integer", "description": "Max lines returned (default 400, max 2000)"},
                "include_secrets": {"type": "boolean", "description": "Return unmasked secrets (default false)"},
            },
        },
        "fn": tool_get_config,
    },
    "get_config_state": {
        **meta("Get config save state", read_only=True, destructive=False, idempotent=True, open_world=False),
        "description": (
            "Parsed show/last-change: when the config was last touched (date "
            "given both in MSK and UTC), which agent and user touched it, and "
            "the checksum - the only reliable signal that a save has actually "
            "landed on disk. The raw fail-safe block is included as-is, but "
            "its 'unsaved' field is NOT a save indicator - it can read false "
            "while a save is still in flight. Compare 'checksum' across two "
            "calls instead. The config text itself: get_config; the unsaved "
            "lines: diff_saved_config."
        ),
        "inputSchema": {"type": "object", "properties": {}},
        "fn": tool_get_config_state,
    },
    "diff_saved_config": {
        **meta("Diff unsaved config", read_only=True, destructive=False, idempotent=True, open_world=False),
        "description": (
            "Diff running-config against startup-config, both read via RCI "
            "- a direct, checksum-independent answer to 'what is not saved yet'. Returns only_in_running and "
            "only_in_startup line lists; both empty means fully saved. "
            "Secrets are masked on both sides before comparing. Not wired "
            "into the write tools - call it on demand, not after every write."
        ),
        "inputSchema": {"type": "object", "properties": {}},
        "fn": tool_diff_saved_config,
    },
    "get_port_forwarding": {
        **meta("List port forwarding", read_only=True, destructive=False, idempotent=True, open_world=False),
        "description": "List port forwarding / static NAT rules ('ip static') from running-config",
        "inputSchema": {"type": "object", "properties": {}},
        "fn": tool_get_port_forwarding,
    },
    "get_firewall_rules": {
        **meta("List firewall rules", read_only=True, destructive=False, idempotent=True, open_world=False),
        "description": "List firewall rules: access-lists with their entries, ip firewall settings and interface access-groups",
        "inputSchema": {"type": "object", "properties": {}},
        "fn": tool_get_firewall_rules,
    },
    "get_dhcp_static": {
        **meta("List static DHCP reservations", read_only=True, destructive=False, idempotent=True, open_world=False),
        "description": "List static DHCP reservations ('ip dhcp host'), including devices without a current lease. Reserved devices can also hold leases: get_dhcp_leases lists those; get_dhcp_pool shows capacity.",
        "inputSchema": {"type": "object", "properties": {}},
        "fn": tool_get_dhcp_static,
    },
    "get_keendns_mappings": {
        **meta("List KeenDNS mappings", read_only=True, destructive=False, idempotent=True, open_world=False),
        "description": "KeenDNS / web-access mappings from running-config ('ip http proxy'). Complements get_web_access, which reads the generated nginx config instead.",
        "inputSchema": {"type": "object", "properties": {}},
        "fn": tool_get_keendns_mappings,
    },
    "get_media": {
        **meta("Get storage overview", read_only=True, destructive=False, idempotent=True, open_world=False),
        "description": "Storage overview: internal flash and USB drives with partition UUID, label, filesystem, state, free space and which subsystem uses them (e.g. opkg). Use it to check whether the Entware drive is healthy. Entware itself (bound drive, mount, Python, packages): get_opkg_status.",
        "inputSchema": {"type": "object", "properties": {}},
        "fn": tool_get_media,
    },
    "get_opkg_status": {
        **meta("Get Entware status", read_only=True, destructive=False, idempotent=True, open_world=False),
        "description": "Entware/OPKG state: which drive is bound, the initrc path, whether /opt is actually mounted, the Python running this server, and package data read from opkg's own files - installed versions, age of the cached feed lists, packages whose version differs from those lists. opkg itself is not run and nothing is installed. If opt_mounted is false, keenetic-mcp itself is running on borrowed time. Drive health: get_media.",
        "inputSchema": {"type": "object", "properties": {
            "all_packages": {"type": "boolean", "description": "Include the full list of installed packages (default false)"},
        }},
        "fn": tool_get_opkg_status,
    },
    "list_backups": {
        **meta("List backups on NAS", read_only=True, destructive=False, idempotent=True, open_world=False),
        "description": "List the files already on the NAS backup path (rsync --list-only): router config backups, log dumps and this server's config snapshots. Confirms that scheduled backups actually arrived.",
        "inputSchema": {"type": "object", "properties": {}},
        "fn": tool_list_backups,
    },
    "get_dns_proxy": {
        **meta("Get DNS proxy status", read_only=True, destructive=False, idempotent=True, open_world=False),
        "description": (
            "DNS proxy status: upstream resolvers (with DoT SNI), the static A/AAAA "
            "records the proxy serves (parsed into domain/address), and the 'ip host' "
            "config tree that set_dns_host/remove_dns_host write to. A missing "
            "proxy-status block is reported as an error, not as an empty list."
        ),
        "inputSchema": {"type": "object", "properties": {}},
        "fn": tool_get_dns_proxy,
    },
    "get_schedule": {
        **meta("List schedules", read_only=True, destructive=False, idempotent=True, open_world=False),
        "description": (
            "List router schedules (e.g. the firmware auto-update window) with name, "
            "weekday/time actions and seconds until the next fire. Answers with an "
            "explicit error, never an empty list, when the schedule trees cannot be "
            "read - 'no window is configured' and 'I could not read it' must not look "
            "alike to a caller deciding whether it may reboot the router."
        ),
        "inputSchema": {"type": "object", "properties": {}},
        "fn": tool_get_schedule,
    },
}

TOOLS.update(WRITE_TOOLS)


def call_tool(name, args):
    tool = TOOLS.get(name)
    if tool:
        try:
            return tool["fn"](args)
        except core.RouterAuthError as e:
            return str(e)
    return f"Unknown tool: {name}"
