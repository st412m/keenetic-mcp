"""Per-request MCP metadata and HTTP validation, with tool execution replaced."""

import base64
import http.client
import http.server
import json
import os
import socketserver
import sys
import threading
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import core
import server


VERSION = "2026-07-28"
PREFIX = "io.modelcontextprotocol/"
TOOL = "get_system_info"


def request(method="tools/list", **params):
    return {"jsonrpc": "2.0", "id": 7, "method": method, "params": {
        "_meta": {PREFIX + "protocolVersion": VERSION,
                  PREFIX + "clientCapabilities": {}}, **params}}


def headers_for(body):
    headers = http.client.HTTPMessage()
    params = body.get("params")
    meta = params.get("_meta") if isinstance(params, dict) else None
    version = meta.get(PREFIX + "protocolVersion", VERSION) if isinstance(meta, dict) else VERSION
    headers["MCP-Protocol-Version"] = str(version)
    headers["Mcp-Method"] = str(body.get("method", ""))
    if body.get("method") == "tools/call":
        headers["Mcp-Name"] = str(params.get("name", "")) if isinstance(params, dict) else ""
    return headers


def encoded(value):
    return "=?base64?%s?=" % base64.b64encode(value.encode("utf-8")).decode("ascii")


class ModernTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch("server.call_tool", return_value="fake output")
        self.call_tool = patcher.start()
        self.addCleanup(patcher.stop)

    def send(self, body, headers=None):
        headers = headers_for(body) if headers is None else headers
        return server.handle_post(json.dumps(body).encode(), headers=headers)

    def error(self, body, status, code, headers=None, fragment=None, req_id=7):
        actual_status, response = self.send(body, headers)
        self.assertEqual(actual_status, status)
        self.assertEqual(response["jsonrpc"], "2.0")
        self.assertEqual(response["id"], req_id)
        self.assertEqual(response["error"]["code"], code)
        if fragment:
            self.assertIn(fragment, response["error"]["message"])
        return response["error"]

    def complete(self, body, headers=None):
        status, response = self.send(body, headers)
        self.assertEqual(status, 200)
        result = response["result"]
        self.assertEqual(result["resultType"], "complete")
        self.assertEqual(result["_meta"], {PREFIX + "serverInfo": {
            "name": "keenetic-mcp", "version": server.VERSION}})
        return result

    def test_discovery_result(self):
        self.assertEqual(self.complete(request("server/discover")), {
            "resultType": "complete", "_meta": {PREFIX + "serverInfo": {
                "name": "keenetic-mcp", "version": server.VERSION}},
            "supportedVersions": [VERSION], "capabilities": {"tools": {}},
            "ttlMs": 0, "cacheScope": "private"})

    def test_modern_tools_equal_legacy_tools_in_order(self):
        legacy = server.handle_post(b'{"jsonrpc":"2.0","id":1,"method":"tools/list"}')[1]["result"]
        modern = self.complete(request())
        self.assertEqual(modern["tools"], legacy["tools"])
        self.assertEqual((modern["ttlMs"], modern["cacheScope"]), (0, "private"))
        self.assertNotIn("resultType", legacy)
        self.assertNotIn("_meta", legacy)

    def test_tool_success_defaults_arguments_to_object(self):
        result = self.complete(request("tools/call", name=TOOL))
        self.assertEqual(result["content"], [{"type": "text", "text": "fake output"}])
        self.assertIs(result["isError"], False)
        self.call_tool.assert_called_once_with(TOOL, {})

    def test_tool_exception_differs_between_eras(self):
        self.call_tool.side_effect = RuntimeError("test failure")
        modern = self.complete(request("tools/call", name=TOOL))
        self.assertIs(modern["isError"], True)
        self.assertEqual(modern["content"], [{"type": "text", "text": "test failure"}])
        status, legacy = server.handle_post(json.dumps({
            "jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": {"name": TOOL}}).encode())
        self.assertEqual((status, legacy), (200, {"jsonrpc": "2.0", "id": 9,
                                                  "error": {"code": -32000, "message": "test failure"}}))

    def test_invalid_tool_names_are_invalid_params_with_present_header(self):
        for value in (None, 42, False, [], {}):
            with self.subTest(name=value):
                self.error(request("tools/call", name=value), 200, -32602)
        self.call_tool.assert_not_called()

    def test_invalid_arguments_are_invalid_params(self):
        for value in (None, [], "", 42, False):
            with self.subTest(arguments=value):
                self.error(request("tools/call", name=TOOL, arguments=value), 200, -32602)
        self.call_tool.assert_not_called()

    def test_unknown_tool_checked_by_membership(self):
        self.error(request("tools/call", name="missing_test_tool"), 200, -32602)
        self.call_tool.assert_not_called()
        self.call_tool.return_value = "Unknown tool: text from a valid tool"
        result = self.complete(request("tools/call", name=TOOL))
        self.assertFalse(result["isError"])

    def test_notification_precedes_other_checks(self):
        body = request()
        body.pop("id")
        body["method"] = None
        body["params"]["_meta"] = None
        headers = http.client.HTTPMessage()
        headers["MCP-Protocol-Version"] = VERSION
        self.assertEqual(self.send(body, headers), (202, None))

    def test_invalid_ids_precede_invalid_method(self):
        for value in (None, True, False, 1.0, [], {}):
            with self.subTest(req_id=value):
                body = request()
                body.update(id=value, method=[])
                self.error(body, 400, -32600, req_id=None)

    def test_valid_string_and_integer_ids(self):
        for value in (0, -1, "id-value", ""):
            with self.subTest(req_id=value):
                body = request()
                body["id"] = value
                status, response = self.send(body)
                self.assertEqual(status, 200)
                self.assertEqual(response["id"], value)

    def test_invalid_method_precedes_invalid_params(self):
        for value in (None, False, 7, [], {}):
            with self.subTest(method=value):
                body = request()
                body.update(method=value, params=None)
                self.error(body, 400, -32600, fragment="method")

    def test_missing_and_invalid_params_precede_headers(self):
        for value in ("missing", None, [], 42, False):
            with self.subTest(params=value):
                body = request("server/discover")
                if value == "missing":
                    body.pop("params")
                else:
                    body["params"] = value
                self.error(body, 400, -32602, http.client.HTTPMessage(), "params")

    def test_missing_and_invalid_meta(self):
        for value in ("missing", None, [], 42, False):
            with self.subTest(meta=value):
                body = request("server/discover")
                if value == "missing":
                    body["params"].pop("_meta")
                else:
                    body["params"]["_meta"] = value
                self.error(body, 400, -32602, fragment="_meta")

    def test_missing_and_nonstring_version(self):
        for value in ("missing", None, [], 42, False):
            with self.subTest(version=value):
                body = request("server/discover")
                if value == "missing":
                    body["params"]["_meta"].pop(PREFIX + "protocolVersion")
                else:
                    body["params"]["_meta"][PREFIX + "protocolVersion"] = value
                self.error(body, 400, -32602, fragment=PREFIX + "protocolVersion")

    def test_missing_headers_precede_unsupported_version(self):
        body = request()
        body["params"]["_meta"][PREFIX + "protocolVersion"] = "2099-01-01"
        self.error(body, 400, -32020, http.client.HTTPMessage(), "Header mismatch:")

    def test_unsupported_version_precedes_capabilities(self):
        for value in ("2099-01-01", "2025-03-26", ""):
            with self.subTest(version=value):
                body = request()
                body["params"]["_meta"] = {PREFIX + "protocolVersion": value}
                error = self.error(body, 400, -32022)
                self.assertEqual(error["data"], {"supported": [VERSION], "requested": value})

    def test_invalid_capabilities_precede_unknown_method(self):
        for value in ("missing", None, [], 42, False):
            with self.subTest(capabilities=value):
                body = request("unknown_method")
                if value == "missing":
                    body["params"]["_meta"].pop(PREFIX + "clientCapabilities")
                else:
                    body["params"]["_meta"][PREFIX + "clientCapabilities"] = value
                self.error(body, 400, -32602, fragment=PREFIX + "clientCapabilities")

    def test_unknown_removed_and_unimplemented_methods(self):
        for method in ("unknown_method", "initialize", "ping", "subscriptions/listen"):
            with self.subTest(method=method):
                self.error(request(method), 404, -32601)

    def test_every_required_header_missing_repeated_or_mismatched(self):
        body = request("tools/call", name=TOOL)
        for name in ("MCP-Protocol-Version", "Mcp-Method", "Mcp-Name"):
            for operation in ("missing", "repeat", "mismatch"):
                with self.subTest(header=name, operation=operation):
                    headers = headers_for(body)
                    value = headers[name]
                    if operation == "missing":
                        del headers[name]
                    elif operation == "repeat":
                        headers[name.lower()] = value
                    else:
                        headers.replace_header(name, "wrong")
                    self.error(body, 400, -32020, headers, "Header mismatch:")
        self.call_tool.assert_not_called()

    def test_invalid_name_does_not_skip_required_header_check(self):
        body = request("tools/call", name=None)
        headers = headers_for(body)
        del headers["Mcp-Name"]
        self.error(body, 400, -32020, headers)

    def test_header_names_case_insensitive_values_case_sensitive(self):
        body = request("tools/call", name=TOOL)
        headers = http.client.HTTPMessage()
        for name, value in headers_for(body).items():
            headers[name.swapcase()] = " \t" + value + "\t "
        self.complete(body, headers)
        headers.replace_header("Mcp-Method", "TOOLS/CALL")
        self.error(body, 400, -32020, headers)

    def test_base64_ascii_unicode_whitespace_and_literal_sentinel_names(self):
        for name in (TOOL, "test-\u0442\u0443\u043b", " padded ", "=?base64?literal?="):
            with self.subTest(name=name):
                body = request("tools/call", name=name)
                headers = headers_for(body)
                headers.replace_header("Mcp-Name", encoded(name))
                with mock.patch.dict(server.TOOLS, {name: server.TOOLS[TOOL]}):
                    self.complete(body, headers)

    def test_malformed_base64_and_utf8_are_mismatches(self):
        body = request("tools/call", name=TOOL)
        for value in ("=?base64?%%%?=", "=?base64?YQ?=", "=?base64?/w==?=",
                      "=?base64?YW Jj?=", "=?base64?YWJj", "=?BASE64?YWJj?="):
            with self.subTest(header=value):
                headers = headers_for(body)
                headers.replace_header("Mcp-Name", value)
                self.error(body, 400, -32020, headers)
        self.call_tool.assert_not_called()

    def test_error_message_values_clipped_at_sixty_characters(self):
        body = request()
        long_value = "x" * 60 + "CLIPPED_SUFFIX"
        body["params"]["_meta"][PREFIX + "protocolVersion"] = long_value
        error = self.error(body, 400, -32022)
        self.assertNotIn("CLIPPED_SUFFIX", error["message"])
        self.assertEqual(error["data"]["requested"], long_value)
        headers = headers_for(body)
        headers.replace_header("Mcp-Method", long_value)
        error = self.error(body, 400, -32020, headers)
        self.assertNotIn("CLIPPED_SUFFIX", error["message"])

    def test_parse_errors_precede_modern_header_checks(self):
        for raw, code in ((b"{", -32700), (b"[]", -32600), (b"null", -32600)):
            with self.subTest(raw=raw):
                status, response = server.handle_post(raw, VERSION, headers=http.client.HTTPMessage())
                self.assertEqual(status, 400)
                self.assertEqual(response["error"]["code"], code)

    def test_initialize_with_modern_header_without_meta_stays_legacy(self):
        body = {"jsonrpc": "2.0", "id": 7, "method": "initialize", "params": {}}
        status, response = self.send(body)
        self.assertEqual(status, 200)
        self.assertEqual(response["result"]["protocolVersion"], "2025-06-18")
        self.assertNotIn("resultType", response["result"])

    def test_unknown_header_without_meta_stays_legacy(self):
        body = {"jsonrpc": "2.0", "id": 7, "method": "tools/list"}
        headers = headers_for(body)
        headers.replace_header("MCP-Protocol-Version", "2099-01-01")
        self.error(body, 400, -32600, headers)

    def test_modern_header_alone_triggers_metadata_validation(self):
        body = {"jsonrpc": "2.0", "id": 7, "method": "tools/list", "params": {}}
        self.error(body, 400, -32602, fragment="_meta")

    def test_modern_metadata_without_http_headers_needs_headers(self):
        status, response = server.handle_post(json.dumps(request()).encode())
        self.assertEqual(status, 400)
        self.assertEqual(response["error"]["code"], -32020)


class _Server(http.server.HTTPServer):
    def server_bind(self):
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


class _PersistentHandler(server.MCPHandler):
    protocol_version = "HTTP/1.1"


class HTTPFixture(unittest.TestCase):
    handler = server.MCPHandler

    def setUp(self):
        for target in ("server.syslog", "server.call_tool"):
            patcher = mock.patch(target, return_value="fake output")
            patcher.start()
            self.addCleanup(patcher.stop)
        self.httpd = _Server(("127.0.0.1", 0), self.handler)
        thread = threading.Thread(target=self.httpd.serve_forever,
                                  kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()

        def stop():
            self.httpd.shutdown()
            self.httpd.server_close()
            thread.join(3)
        self.addCleanup(stop)

    def connection(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.httpd.server_port, timeout=3)
        self.addCleanup(conn.close)
        return conn

    def post(self, body, headers=None, conn=None):
        conn = conn or self.connection()
        data = json.dumps(body).encode()
        headers = headers_for(body) if headers is None else headers
        conn.putrequest("POST", "/" + core.SECRET)
        conn.putheader("Content-Type", "application/json")
        conn.putheader("Content-Length", str(len(data)))
        for name, value in headers.items():
            conn.putheader(name, value)
        conn.endheaders(data)
        response = conn.getresponse()
        raw = response.read()
        self.assertEqual(int(response.getheader("Content-Length")), len(raw))
        return response.status, json.loads(raw) if raw else None


class ModernHTTPTests(HTTPFixture):
    def test_real_post_statuses_and_notification(self):
        cases = []
        body = request()
        body.pop("id")
        cases.append((body, http.client.HTTPMessage(), 202, None))
        body = request()
        body["id"] = None
        cases.append((body, headers_for(body), 400, -32600))
        body = request()
        body["method"] = 42
        cases.append((body, headers_for(body), 400, -32600))
        body = request("server/discover")
        body["params"] = None
        cases.append((body, headers_for(body), 400, -32602))
        body = request()
        cases.append((body, http.client.HTTPMessage(), 400, -32020))
        body = request()
        body["params"]["_meta"][PREFIX + "protocolVersion"] = "2099-01-01"
        cases.append((body, headers_for(body), 400, -32022))
        body = request()
        body["params"]["_meta"].pop(PREFIX + "clientCapabilities")
        cases.append((body, headers_for(body), 400, -32602))
        body = request("ping")
        cases.append((body, headers_for(body), 404, -32601))
        body = request("tools/call", name="missing_test_tool")
        cases.append((body, headers_for(body), 200, -32602))
        for body, headers, status, code in cases:
            with self.subTest(status=status, rpc_code=code, body=body):
                actual, response = self.post(body, headers)
                self.assertEqual(actual, status)
                if code is None:
                    self.assertIsNone(response)
                else:
                    self.assertEqual(response["error"]["code"], code)

    def test_real_post_receives_repeated_headers(self):
        body = request("tools/call", name=TOOL)
        for name in ("MCP-Protocol-Version", "Mcp-Method", "Mcp-Name"):
            with self.subTest(header=name):
                headers = headers_for(body)
                headers[name.lower()] = headers[name]
                status, response = self.post(body, headers)
                self.assertEqual((status, response["error"]["code"]), (400, -32020))

    def test_real_post_decodes_base64_and_emits_complete_result(self):
        body = request("tools/call", name=TOOL)
        headers = headers_for(body)
        headers.replace_header("Mcp-Name", encoded(TOOL))
        status, response = self.post(body, headers)
        self.assertEqual(status, 200)
        self.assertEqual(response["result"]["resultType"], "complete")
        self.assertFalse(response["result"]["isError"])

    def test_plain_get_still_advertises_legacy_version(self):
        conn = self.connection()
        conn.request("GET", "/" + core.SECRET)
        response = conn.getresponse()
        result = json.loads(response.read())
        self.assertEqual(response.status, 200)
        self.assertEqual(result["protocolVersion"], "2025-06-18")


class PersistentHTTPTests(HTTPFixture):
    handler = _PersistentHandler

    def test_eras_alternate_on_same_kept_alive_socket(self):
        conn = self.connection()
        original_socket = None
        for modern in (True, False, True, False):
            body = request() if modern else {"jsonrpc": "2.0", "id": 8, "method": "tools/list"}
            headers = headers_for(body) if modern else http.client.HTTPMessage()
            status, response = self.post(body, headers, conn)
            self.assertEqual(status, 200)
            self.assertEqual("resultType" in response["result"], modern)
            self.assertIsNotNone(conn.sock)
            if original_socket is None:
                original_socket = conn.sock
            self.assertIs(conn.sock, original_socket)


if __name__ == "__main__":
    unittest.main()
