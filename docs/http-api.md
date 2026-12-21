# Plain HTTP endpoints

The `GET` routes for clients that cannot speak MCP: Home Assistant's `rest` sensor, `rest_command` and `command_line`, cron jobs, plain `curl`.

Besides the MCP protocol (POST `/<MCP_SECRET>`), the server answers a few plain `GET` requests, authenticated by the same secret token in the URL path.

The legacy MCP path supports protocol versions `2025-06-18`, `2025-03-26` and `2024-11-05`. `initialize` answers with the client's version when it is one of these, and with `2025-06-18` otherwise. On every other legacy request an `MCP-Protocol-Version` header outside that list gets **400**; a request without the header is accepted. A notification (a message with no `id`) gets **202** with an empty body. Batches are not supported: a JSON array, like any body that is not a single JSON object, gets 400 with JSON-RPC error `-32600`, and a body that is not JSON at all gets 400 with `-32700`.

A parsed request object uses the modern path when `params._meta` is an object containing `io.modelcontextprotocol/protocolVersion`, when its method is `server/discover`, or when its `MCP-Protocol-Version` header is `2026-07-28` and its method is not `initialize`. An unknown header version without modern metadata remains legacy and gets HTTP 400 / `-32600`. `initialize` with a modern header but no modern metadata still uses the legacy path.

Modern checks run in this order: no `id` means HTTP 202 with no body; an `id` other than a string or integer (including `null`, booleans and floats) gets HTTP 400 / `-32600` with `id: null`; a non-string method gets HTTP 400 / `-32600`; missing or invalid `params`, `_meta` or its version string gets HTTP 400 / `-32602`; required-header validation gets HTTP 400 / `-32020` on failure; an unsupported modern version gets HTTP 400 / `-32022`; missing or non-object client capabilities gets HTTP 400 / `-32602`; an unknown method gets HTTP 404 / `-32601`. Header names are case-insensitive, values are case-sensitive, and surrounding header whitespace is removed. Values echoed in protocol error messages are limited to 60 characters.

Discovery's `supportedVersions` and version errors' `data.supported` contain only `["2026-07-28"]`; older revisions are available through legacy `initialize`. A modern request naming an older revision is refused. The `jsonrpc` member itself is not validated in either path.

## Modern MCP requests

MCP `2026-07-28` also works without an initialization handshake. Each request includes `params._meta` with `io.modelcontextprotocol/protocolVersion` and an object-valued `io.modelcontextprotocol/clientCapabilities`, plus matching `MCP-Protocol-Version` and `Mcp-Method` headers. `tools/call` also requires a matching `Mcp-Name`; Base64 sentinel values are decoded before comparison. Missing, repeated or mismatched required headers get HTTP 400 / `-32020`. Unsupported modern versions get HTTP 400 / `-32022`. Modern results include `resultType: "complete"` and server identity in `_meta`.

`server/discover`, `tools/list` and `tools/call` are supported. Unknown methods, including modern `initialize`, `ping` and `subscriptions/listen`, get HTTP 404 / `-32601`. Invalid tool names or arguments get HTTP 200 / `-32602`; tool exceptions produce a result with `isError: true`. Discovery and tool lists use `ttlMs: 0` and `cacheScope: "private"`.

Limitations: `Origin` is not validated, despite the MCP transport's MUST requirement; access uses the secret in the URL path. This is a deliberate conformance gap, and the URL secret does not implement Origin validation. There is no SSE, `subscriptions/listen`, `x-mcp-header` parameter mirroring or `structuredContent`. `GET /<MCP_SECRET>` keeps its plain JSON response and advertises `2025-06-18`. Protocol version `2025-11-25` is not added. The existing initialization-based protocol paths retain their previous behavior.

## Calling tools over HTTP

```
GET /<MCP_SECRET>/tool/<name>?arg=value
GET /<MCP_SECRET>/tools
```

`/tool/<name>` runs the same function the MCP client would and answers with

```json
{"ok": true, "tool": "get_system_info", "args": {}, "result": { ... }}
```

Most tools return a JSON document. It is parsed into `result` rather than nested as a string, so a template can index into it directly. Add `&raw=1` to get the tool's own text as `text/plain` instead, which suits `command_line` sensors and reading logs by eye.

`/tools` lists what is servable right now, with parameter names, declared types and a `mutating` flag.

## Read-only by default

The URL secret is a weak credential: it lands in `configuration.yaml`, in automation traces, in shell history and in any proxy log along the way. Tools that change state answer **403** on this route no matter what.

The mutating set is the nine write tools (`set_port_forwarding`, `remove_port_forwarding`, `set_keendns_mapping`, `remove_keendns_mapping`, `set_dhcp_host`, `remove_dhcp_host`, `set_dhcp_pool`, `set_dns_host`, `remove_dns_host`) plus `reboot`, `register_client`, `update_client`, `block_client`, `unblock_client`, `backup_config`, `backup_mcp_config`, `dump_log` and `test_watch_rule`. Everything else is served.

To lift the gate for a specific tool, name it explicitly:

```
MCP_HTTP_TOOL_ALLOWLIST=register_client
```

An allowlisted tool is callable by anyone holding the URL secret.

`MCP_HTTP_TOOLS=false` turns the whole route off. `/reboot` and the MCP protocol are unaffected by both variables.

Anything reachable over MCP is reachable over this route with the same secret.

## Argument coercion

Arguments are coerced using each tool's declared `inputSchema`, not by guessing from the text. A value that does not fit its declared type is a **400** with an explanation, never a silently wrong call:

```
$ curl 'http://192.168.1.1:9584/SECRET/tool/get_log?lines=zzz'
{"ok": false, "tool": "get_log", "error": "parameter 'lines' must be an integer, got 'zzz'"}
```

Unknown and missing parameters are 400 as well, and the error lists what the tool accepts. Booleans take `true/false`, `1/0`, `yes/no` or `on/off`. A repeated parameter (`?x=1&x=2`) takes the last value.

## Single-threaded server

⚠️ The server handles one request at a time, so a busy polling loop blocks MCP calls. Keep `scan_interval` at 60 s or more, and keep the slow tools out of anything that polls: `get_log` (allows the router 30 s to answer), `get_site_survey`, `get_channel_analysis`.

## Reboot endpoint

```
GET /<MCP_SECRET>/reboot
```

It runs the same `reboot` tool (`system reboot` over RCI) and returns `{"ok": true, "log_synced": <bool>, "result": "Reboot command sent"}`. Protected by the same secret token in the URL path. This endpoint is separate from the tool route.

Before rebooting, the endpoint snapshots the current router log and rsyncs it to the NAS backup path (see [backup.md](backup.md)) so the pre-reboot log survives the reboot. The snapshot is staged in `/tmp` (tmpfs/RAM); the USB flash is not written to. If the NAS backup is not configured the dump is skipped and the reboot still proceeds; `log_synced` reports the result. The same snapshot can be taken on demand, without rebooting, via the `dump_log` MCP tool.

Intended for automated recovery, for example a Home Assistant `rest_command` that reboots the router on a WAN outage. Use the **LAN IP**, not the DDNS host, so it works while the uplink is down:

```
curl http://192.168.1.1:9584/YOUR_MCP_SECRET/reboot
```

⚠️ Reboots the router immediately — no confirmation step.

## Home Assistant examples

A REST sensor that tracks the WAN address, and a `rest_command` that reboots:

```yaml
sensor:
  - platform: rest
    name: Router WAN
    resource: http://192.168.1.1:9584/YOUR_MCP_SECRET/tool/get_internet_status
    value_template: "{{ value_json.result[0].address }}"
    json_attributes_path: "$.result[0]"
    json_attributes: [uptime, defaultgw, priority]
    scan_interval: 300

rest_command:
  router_reboot:
    url: http://192.168.1.1:9584/YOUR_MCP_SECRET/reboot
```

Use the LAN IP rather than the DDNS host in automations meant to survive an outage: the DDNS name goes through the uplink being recovered.
