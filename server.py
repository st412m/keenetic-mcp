import json
import base64
import binascii
import http.server
import threading
import time
from urllib.parse import urlsplit, parse_qs, unquote

import core
from core import load_env, auth, VERSION
from backup import syslog, backup_scheduler
from tools_system import dump_log_to_nas, release_check_loop, tool_reboot
from registry import TOOLS, call_tool
import http_tools
import watcher


# MCP protocol revisions this server speaks, newest first. Sessions, SSE,
# structuredContent and outputSchema are not implemented.
SUPPORTED_PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
LATEST_PROTOCOL_VERSION = SUPPORTED_PROTOCOL_VERSIONS[0]
MODERN_PROTOCOL_VERSION = "2026-07-28"
META_PREFIX = "io.modelcontextprotocol/"

# Request body limits. A body up to MAX_BODY is read into memory. A larger one
# up to MAX_BODY + DRAIN_BYTES is read and discarded within DRAIN_SECONDS and
# answered 413: closing a socket with unread data in its receive buffer sends a
# reset, and the client would lose the response. A body declared larger than
# that is answered 413 without reading it.
MAX_BODY = 1024 * 1024
DRAIN_BYTES = 4 * 1024 * 1024
DRAIN_SECONDS = 5
READ_CHUNK = 64 * 1024

TOO_LARGE = {"jsonrpc": "2.0", "id": None, "error": {
    "code": -32600, "message": "Request body too large (limit %d bytes)" % MAX_BODY}}


def negotiate_protocol_version(requested):
    """initialize: answer with the client's version if it is supported,
    otherwise with the latest one this server supports."""
    if isinstance(requested, str) and requested in SUPPORTED_PROTOCOL_VERSIONS:
        return requested
    return LATEST_PROTOCOL_VERSION


def check_protocol_header(value):
    """MCP-Protocol-Version on a POST other than initialize. Returns None when
    the request may proceed, or the error message for an unsupported value.
    A missing header is accepted: the transport says to assume 2025-03-26."""
    if value is None:
        return None
    value = value.strip()
    if value in SUPPORTED_PROTOCOL_VERSIONS:
        return None
    return "Unsupported MCP-Protocol-Version: %s (supported: %s)" % (
        value, ", ".join(SUPPORTED_PROTOCOL_VERSIONS))


def _rpc_error(req_id, code, message):
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def _is_modern(body, protocol_header, headers):
    params = body.get("params")
    meta = params.get("_meta") if isinstance(params, dict) else None
    if isinstance(meta, dict) and META_PREFIX + "protocolVersion" in meta:
        return True
    method = body.get("method")
    if method == "server/discover":
        return True
    versions = (headers.get_all("MCP-Protocol-Version", []) if headers is not None
                else [protocol_header])
    return method != "initialize" and any(
        isinstance(value, str) and value.strip() == MODERN_PROTOCOL_VERSION for value in versions)


def _modern_header(headers, protocol_header, name):
    if headers is not None:
        values = headers.get_all(name, [])
    else:
        values = [protocol_header] if name == "MCP-Protocol-Version" and protocol_header is not None else []
    if len(values) != 1:
        raise ValueError("Header mismatch: %s must appear exactly once" % name)
    value = values[0].strip()
    if any(ord(char) < 32 and char != "\t" or ord(char) > 126 for char in value):
        raise ValueError("Header mismatch: %s contains invalid characters" % name)
    if name == "Mcp-Name" and value.startswith("=?base64?"):
        if not value.endswith("?="):
            raise ValueError("Header mismatch: malformed Mcp-Name encoding")
        try:
            value = base64.b64decode(value[9:-2], validate=True).decode("utf-8")
        except (ValueError, binascii.Error, UnicodeError):
            raise ValueError("Header mismatch: malformed Mcp-Name encoding")
    return value


def _handle_modern(body, protocol_header, headers):
    if "id" not in body:
        return 202, None
    req_id = body["id"]
    if type(req_id) not in (str, int):
        return 400, _rpc_error(None, -32600, "Invalid Request: id must be a string or integer")
    method = body.get("method")
    if not isinstance(method, str):
        return 400, _rpc_error(req_id, -32600, "Invalid Request: method must be a string")
    params = body.get("params")
    if not isinstance(params, dict):
        return 400, _rpc_error(req_id, -32602, "Invalid params: params must be an object")
    meta = params.get("_meta")
    if not isinstance(meta, dict):
        return 400, _rpc_error(req_id, -32602, "Invalid params: _meta must be an object")
    version = meta.get(META_PREFIX + "protocolVersion")
    if not isinstance(version, str):
        return 400, _rpc_error(req_id, -32602,
                               "Invalid params: %sprotocolVersion must be a string" % META_PREFIX)

    expected = [("MCP-Protocol-Version", version), ("Mcp-Method", method)]
    if method == "tools/call":
        expected.append(("Mcp-Name", params.get("name")))
    try:
        for name, value in expected:
            actual = _modern_header(headers, protocol_header, name)
            if isinstance(value, str) and actual != value:
                raise ValueError("Header mismatch: %s value '%s' does not match body value '%s'" %
                                 (name, actual[:60], value[:60]))
    except ValueError as e:
        return 400, _rpc_error(req_id, -32020, str(e))

    if version != MODERN_PROTOCOL_VERSION:
        response = _rpc_error(req_id, -32022, "Unsupported protocol version: %s" % version[:60])
        response["error"]["data"] = {"supported": [MODERN_PROTOCOL_VERSION], "requested": version}
        return 400, response
    if not isinstance(meta.get(META_PREFIX + "clientCapabilities"), dict):
        return 400, _rpc_error(req_id, -32602,
                               "Invalid params: %sclientCapabilities must be an object" % META_PREFIX)

    result = {"resultType": "complete", "_meta": {META_PREFIX + "serverInfo": {
        "name": "keenetic-mcp", "version": VERSION}}}
    if method == "server/discover":
        result.update(supportedVersions=[MODERN_PROTOCOL_VERSION], capabilities={"tools": {}},
                      ttlMs=0, cacheScope="private")
    elif method == "tools/list":
        result.update(tools=[
            {"name": k, "title": v["title"], "description": v["description"],
             "inputSchema": v["inputSchema"], "annotations": v["annotations"]}
            for k, v in TOOLS.items()
        ], ttlMs=0, cacheScope="private")
    elif method == "tools/call":
        name, arguments = params.get("name"), params.get("arguments", {})
        if not isinstance(name, str):
            return 200, _rpc_error(req_id, -32602, "Invalid params: name must be a string")
        if not isinstance(arguments, dict):
            return 200, _rpc_error(req_id, -32602, "Invalid params: arguments must be an object")
        if name not in TOOLS:
            return 200, _rpc_error(req_id, -32602, "Unknown tool: %s" % name[:60])
        try:
            text = call_tool(name, arguments)
            result["isError"] = False
        except Exception as e:
            text = str(e)
            result["isError"] = True
        result["content"] = [{"type": "text", "text": text}]
    else:
        return 404, _rpc_error(req_id, -32601, "Method not found: %s" % method[:60])
    return 200, {"jsonrpc": "2.0", "id": req_id, "result": result}


def handle_post(raw_body, protocol_header=None, headers=None):
    """One POST to /<SECRET>, without the socket. raw_body is the request body
    as bytes, or None when Content-Length was unusable. Returns
    (http_status, payload): payload is the JSON-RPC response as a dict, or
    None for a notification, which gets 202 with no body.

    The checks run in a fixed order: body parse, protocol header, notification,
    params shape, then the method itself."""
    try:
        body = json.loads(raw_body)
    except (TypeError, ValueError, RecursionError):
        return 400, _rpc_error(None, -32700, "Parse error: body is not valid JSON")
    if not isinstance(body, dict):
        return 400, _rpc_error(None, -32600, "Invalid Request: expected a single "
                                             "JSON-RPC object (batches are not supported)")

    if headers is not None:
        protocol_header = headers.get("MCP-Protocol-Version")
    if _is_modern(body, protocol_header, headers):
        return _handle_modern(body, protocol_header, headers)

    method = body.get("method", "")
    req_id = body.get("id")

    if method != "initialize":
        header_error = check_protocol_header(protocol_header)
        if header_error:
            return 400, _rpc_error(req_id, -32600, header_error)

    if "id" not in body:
        return 202, None

    params = body.get("params", {})
    if not isinstance(params, dict):
        return 200, _rpc_error(req_id, -32602, "Invalid params: params must be an object")

    response = {"jsonrpc": "2.0", "id": req_id}

    if method == "initialize":
        response["result"] = {
            "protocolVersion": negotiate_protocol_version(params.get("protocolVersion")),
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "keenetic-mcp", "version": VERSION},
        }
    elif method == "tools/list":
        response["result"] = {"tools": [
            {"name": k, "title": v["title"], "description": v["description"],
             "inputSchema": v["inputSchema"], "annotations": v["annotations"]}
            for k, v in TOOLS.items()
        ]}
    elif method == "tools/call":
        tool_name = params.get("name")
        tool_args = params.get("arguments", {})
        try:
            result = call_tool(tool_name, tool_args)
            response["result"] = {"content": [{"type": "text", "text": result}]}
        except Exception as e:
            response["error"] = {"code": -32000, "message": str(e)}
    else:
        response["error"] = {"code": -32601, "message": "Method not found"}

    return 200, response


def startup_login():
    """First login at startup. Never raises: a router that refuses or cannot
    be reached is logged, and the server starts anyway - every tool then
    answers with the same sentence until the router lets it in. Returns that
    sentence, or None when the router answered."""
    try:
        auth()
    except Exception as e:
        message = str(e) if isinstance(e, core.RouterAuthError) else "%s: %s" % (type(e).__name__, e)
        syslog(f"ERROR: router login at startup: {message}")
        print(f"Router login failed: {message}")
        return message
    return None


class MCPHandler(http.server.BaseHTTPRequestHandler):
    # Socket timeout per read and write. The server is single-threaded: a
    # client that stops sending is dropped after this many seconds instead of
    # holding every other caller.
    timeout = 30

    def log_message(self, format, *args):
        pass

    def _send(self, code, body=b"", content_type=None, close=False):
        """Every response goes out through here, so every one carries
        Content-Length."""
        self.send_response(code)
        if content_type:
            self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        if close:
            self.send_header("Connection", "close")
            self.close_connection = True
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _send_json(self, code, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send(code, body, "application/json; charset=utf-8")

    def _send_text(self, code, text):
        body = str(text).encode("utf-8", "replace")
        self._send(code, body, "text/plain; charset=utf-8")

    def _client(self):
        return str(self.client_address[0]) if self.client_address else "?"

    def _read_within(self, length, seconds, keep):
        """Read up to length bytes, all of them within seconds - one deadline
        for the whole body, not per recv, so a client sending a byte at a time
        cannot hold the thread. Returns (data, complete): data is what was read
        (empty when keep is false); complete is False when the deadline passed,
        True when length bytes arrived or the client closed its side."""
        deadline = time.monotonic() + seconds
        conn = getattr(self, "connection", None)
        data = bytearray()
        left = length
        try:
            while left > 0:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return data, False
                if conn is not None:
                    conn.settimeout(min(remaining, self.timeout))
                chunk = self.rfile.read1(min(left, READ_CHUNK))
                if not chunk:
                    break
                left -= len(chunk)
                if keep:
                    data += chunk
        except TimeoutError:
            return data, False
        finally:
            # The loop leaves the socket at whatever was left of the deadline,
            # possibly a fraction of a second; the response is written under
            # the full timeout.
            if conn is not None:
                conn.settimeout(self.timeout)
        return data, True

    def _drain(self, length):
        """Read and discard length bytes within DRAIN_SECONDS. Returns False
        when the time budget ran out."""
        return self._read_within(length, DRAIN_SECONDS, keep=False)[1]

    def _declared_length(self):
        try:
            return int(self.headers.get("Content-Length", 0))
        except ValueError:
            return -1

    def _refuse(self, code, length, payload=None):
        """Answer code without processing the body: a body within
        MAX_BODY + DRAIN_BYTES is drained first, a larger one is not read at
        all. Returns False when the drain ran out of time and the connection
        was closed without an answer."""
        if MAX_BODY + DRAIN_BYTES >= length > 0 and not self._drain(length):
            self.close_connection = True
            syslog("WARNING: POST from %s: body of %d bytes not received within %s s, "
                   "connection closed" % (self._client(), length, DRAIN_SECONDS))
            return False
        if payload is None:
            self._send(code, close=True)
        else:
            self._send(code, json.dumps(payload).encode(), "application/json", close=True)
        return True

    def do_GET(self):
        parts = urlsplit(self.path)
        path = parts.path
        query = parse_qs(parts.query, keep_blank_values=True)
        prefix = f"/{core.SECRET}"

        if path == prefix:
            self._send_json(200, {
                "protocolVersion": LATEST_PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "keenetic-mcp", "version": VERSION},
            })
        elif path == f"{prefix}/tools":
            self._send_json(200, {
                "ok": True,
                "count": len(http_tools.allowed_tools()),
                "tools": http_tools.describe_tools(),
            })
        elif path.startswith(f"{prefix}/tool/"):
            name = unquote(path[len(prefix) + len("/tool/"):]).strip("/")
            code, payload = http_tools.run(name, query)
            if code != 200:
                syslog(f"WARNING: HTTP tool '{name}' -> {code}: {payload.get('error')}")
            # ?raw=1 returns the tool's own text, for command_line sensors and
            # anything that would rather not unwrap JSON.
            if query.get("raw") and code == 200:
                self._send_text(200, payload["result"])
                return
            if code == 200:
                # Most tools return a JSON document as text. Parse it so HA
                # templates can index into it instead of parsing twice.
                try:
                    payload["result"] = json.loads(payload["result"])
                except (TypeError, ValueError):
                    pass
            self._send_json(code, payload)
        elif path == f"{prefix}/reboot":
            log_synced = False
            try:
                log_synced = dump_log_to_nas()
            except Exception as e:
                syslog(f"ERROR: pre-reboot log dump crashed: {e}")
            try:
                tool_reboot({})
                ok, msg, code = True, "Reboot command sent", 200
            except Exception as e:
                ok, msg, code = False, str(e), 500
            syslog(f"WARNING: HTTP reboot trigger -> {msg} (log_synced={log_synced})")
            body = json.dumps({"ok": ok, "log_synced": log_synced, "result": msg}).encode()
            self._send(code, body, "application/json")
        else:
            self._send(404)

    def do_POST(self):
        length = self._declared_length()

        if not self.path.startswith(f"/{core.SECRET}"):
            self._refuse(403, length)
            return

        if length > MAX_BODY:
            if self._refuse(413, length, TOO_LARGE):
                syslog("WARNING: POST from %s: body of %d bytes refused with 413 (limit %d)"
                       % (self._client(), length, MAX_BODY))
            return

        # A negative length is unusable: handle_post gets None and answers 400.
        raw_body = None
        if length >= 0:
            data, complete = self._read_within(length, self.timeout, keep=True)
            if not complete:
                self.close_connection = True
                syslog("WARNING: POST from %s: body of %d bytes timed out after %s s, "
                       "connection closed" % (self._client(), length, self.timeout))
                return
            raw_body = bytes(data)
        code, response = handle_post(raw_body, self.headers.get("MCP-Protocol-Version"), self.headers)

        if response is None:
            self._send(code)
            return
        self._send(code, json.dumps(response).encode(), "application/json")


if __name__ == "__main__":
    load_env()
    startup_login()

    if core.BACKUP_ENABLED:
        syslog(f"INFO: backup enabled, schedule='{core.BACKUP_SCHEDULE}'")
        threading.Thread(target=backup_scheduler, daemon=True).start()
    else:
        syslog("INFO: backup disabled (BACKUP_ENABLED=false)")

    if core.RELEASE_CHECK:
        syslog("INFO: release check enabled, once a day against GitHub")
        threading.Thread(target=release_check_loop, daemon=True).start()
    else:
        syslog("INFO: release check disabled (MCP_RELEASE_CHECK=false)")

    if core.HTTP_TOOLS_ENABLED:
        extra = sorted(core.HTTP_TOOL_ALLOWLIST & http_tools.MUTATING_TOOLS)
        syslog("INFO: HTTP tool route enabled, %d tools servable%s"
               % (len(http_tools.allowed_tools()),
                  ", mutating allowed: " + ", ".join(extra) if extra else ""))
    else:
        syslog("INFO: HTTP tool route disabled (MCP_HTTP_TOOLS=false)")

    try:
        syslog("INFO: " + watcher.start())
    except Exception as e:
        syslog(f"ERROR: watcher failed to start: {e}")

    print(f"Starting Keenetic MCP v{VERSION} on port {core.PORT}")
    server = http.server.HTTPServer(("0.0.0.0", core.PORT), MCPHandler)
    server.serve_forever()
