"""Request body limit, 413, the drain before a refusal, the socket timeout and
Content-Length on every response. A real server on 127.0.0.1 with an
ephemeral port, in a thread; the client is a raw socket, so the test controls
exactly what is sent and when. No router.

Run from the repository root: python -m unittest discover -s tests -v
"""

import http.server
import json
import os
import socket
import socketserver
import sys
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import core  # noqa: E402
import server  # noqa: E402


class _Server(http.server.HTTPServer):
    # HTTPServer.server_bind resolves the host name, which can take seconds
    # on Windows. The test needs none of it.
    def server_bind(self):
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


class _FastHandler(server.MCPHandler):
    timeout = 0.5


class _SmallBufferHandler(_FastHandler):
    """Small send buffer, so a response to a client that is slow to read has
    to wait on the socket; records the socket timeout in force when the
    response starts."""
    send_timeouts = []

    def setup(self):
        super().setup()
        self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 2048)

    def _send(self, *args, **kwargs):
        self.send_timeouts.append(self.connection.gettimeout())
        return super()._send(*args, **kwargs)


def read_response(sock):
    """The whole response until the server closes. Returns (status, headers,
    body), or None when the server closed without answering. A reset raises
    ConnectionResetError and fails the test."""
    data = b""
    while True:
        chunk = sock.recv(65536)
        if not chunk:
            break
        data += chunk
    if not data:
        return None
    head, _, body = data.partition(b"\r\n\r\n")
    lines = head.decode("latin-1").split("\r\n")
    status = int(lines[0].split(" ")[1])
    headers = {}
    for line in lines[1:]:
        k, _, v = line.partition(":")
        headers[k.strip().lower()] = v.strip()
    return status, headers, body


def request_head(path, length, method="POST"):
    head = "%s %s HTTP/1.1\r\nHost: 127.0.0.1\r\n" % (method, path)
    if length is not None:
        head += "Content-Type: application/json\r\nContent-Length: %d\r\n" % length
    return (head + "\r\n").encode()


def padded_request(size):
    """A tools/list request of exactly size bytes."""
    msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {"pad": ""}}
    msg["params"]["pad"] = "x" * (size - len(json.dumps(msg)))
    body = json.dumps(msg).encode()
    assert len(body) == size
    return body


class SocketTestCase(unittest.TestCase):
    handler = server.MCPHandler

    def setUp(self):
        self.logged = []
        p = mock.patch("server.syslog", self.logged.append)
        p.start()
        self.addCleanup(p.stop)
        self.httpd = _Server(("127.0.0.1", 0), self.handler)
        self.port = self.httpd.server_address[1]
        thread = threading.Thread(target=self.httpd.serve_forever,
                                  kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()

        def stop():
            self.httpd.shutdown()
            self.httpd.server_close()
            thread.join(5)
        self.addCleanup(stop)

    def connect(self):
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=15)
        self.addCleanup(sock.close)
        return sock

    def post(self, body, path=None, length=None):
        sock = self.connect()
        path = path or "/" + core.SECRET
        sock.sendall(request_head(path, len(body) if length is None else length) + body)
        return read_response(sock)

    def assertFullResponse(self, response, status):
        self.assertIsNotNone(response, "server closed without answering")
        code, headers, body = response
        self.assertEqual(code, status)
        self.assertIn("content-length", headers)
        self.assertEqual(int(headers["content-length"]), len(body))
        return headers, body

    def assert413(self, response):
        headers, body = self.assertFullResponse(response, 413)
        self.assertEqual(headers["connection"].lower(), "close")
        self.assertEqual(headers["content-type"], "application/json")
        self.assertEqual(json.loads(body), {
            "jsonrpc": "2.0", "id": None,
            "error": {"code": -32600, "message": "Request body too large (limit 1048576 bytes)"}})

    def warnings(self):
        return [m for m in self.logged if m.startswith("WARNING:")]


class BodyLimitTests(SocketTestCase):

    def test_body_at_the_limit_is_served(self):
        _, body = self.assertFullResponse(self.post(padded_request(server.MAX_BODY)), 200)
        self.assertEqual(len(json.loads(body)["result"]["tools"]), 49)
        self.assertEqual(self.warnings(), [])

    def test_limit_plus_one_gets_413(self):
        self.assert413(self.post(b"x" * (server.MAX_BODY + 1)))
        warnings = self.warnings()
        self.assertEqual(len(warnings), 1, warnings)
        self.assertIn(str(server.MAX_BODY + 1), warnings[0])
        self.assertIn("127.0.0.1", warnings[0])

    def test_two_mib_body_gets_413(self):
        self.assert413(self.post(b"x" * (2 * 1024 * 1024)))

    def test_declared_beyond_drain_gets_413_without_the_body(self):
        sock = self.connect()
        sock.sendall(request_head("/" + core.SECRET,
                                  server.MAX_BODY + server.DRAIN_BYTES + 1))
        started = time.monotonic()
        self.assert413(read_response(sock))
        self.assertLess(time.monotonic() - started, 2)
        self.assertEqual(len(self.warnings()), 1)

    def test_server_answers_after_413(self):
        self.assert413(self.post(b"x" * (server.MAX_BODY + 1)))
        self.assertFullResponse(self.post(padded_request(200)), 200)

    def test_wrong_path_with_a_body_gets_full_403(self):
        for size in (1000, 2 * 1024 * 1024):
            with self.subTest(size=size):
                headers, body = self.assertFullResponse(
                    self.post(b"x" * size, path="/not-the-secret"), 403)
                self.assertEqual(body, b"")
                self.assertEqual(headers["connection"].lower(), "close")

    def test_wrong_path_declared_beyond_drain_gets_403_at_once(self):
        sock = self.connect()
        sock.sendall(request_head("/not-the-secret", server.MAX_BODY + server.DRAIN_BYTES + 1))
        self.assertFullResponse(read_response(sock), 403)

    def test_drain_out_of_time_closes_without_an_answer(self):
        with mock.patch("server.DRAIN_SECONDS", 0.3):
            sock = self.connect()
            sock.sendall(request_head("/" + core.SECRET, server.MAX_BODY + 10) + b"x" * 100)
            try:
                response = read_response(sock)
            except ConnectionResetError:
                response = None
            self.assertIsNone(response)
        warnings = self.warnings()
        self.assertEqual(len(warnings), 1, warnings)
        self.assertIn("not received", warnings[0])
        self.assertFullResponse(self.post(padded_request(200)), 200)


class TimeoutTests(SocketTestCase):
    handler = _FastHandler

    def test_stalled_client_is_dropped_and_the_next_one_served(self):
        stalled = self.connect()
        stalled.sendall(request_head("/" + core.SECRET, 100) + b"x" * 10)
        time.sleep(0.05)
        started = time.monotonic()
        self.assertFullResponse(self.post(padded_request(200)), 200)
        self.assertGreaterEqual(time.monotonic() - started, 0.3)
        try:
            response = read_response(stalled)
        except ConnectionResetError:
            response = None
        self.assertIsNone(response)
        warnings = self.warnings()
        self.assertEqual(len(warnings), 1, warnings)
        self.assertIn("timed out", warnings[0])

    def test_dripping_client_is_dropped_on_one_deadline(self):
        # One byte every 0.2 s: no single recv waits longer than the 0.5 s
        # timeout, so only a deadline for the whole body can drop this client.
        drip = self.connect()
        drip.sendall(request_head("/" + core.SECRET, 100))
        stop = threading.Event()

        def send_bytes():
            while not stop.wait(0.2):
                try:
                    drip.send(b"x")
                except OSError:
                    return
        sender = threading.Thread(target=send_bytes, daemon=True)
        sender.start()
        self.addCleanup(sender.join, 2)
        self.addCleanup(stop.set)
        started = time.monotonic()
        try:
            response = read_response(drip)
        except (ConnectionResetError, ConnectionAbortedError):
            response = None
        elapsed = time.monotonic() - started
        stop.set()
        self.assertIsNone(response)
        self.assertLess(elapsed, 1.0)
        warnings = self.warnings()
        self.assertEqual(len(warnings), 1, warnings)
        self.assertIn("timed out after 0.5 s", warnings[0])
        self.assertFullResponse(self.post(padded_request(200)), 200)

    def test_client_closing_early_gets_400(self):
        sock = self.connect()
        sock.sendall(request_head("/" + core.SECRET, 100) + b'{"jsonrpc"')
        sock.shutdown(socket.SHUT_WR)
        _, body = self.assertFullResponse(read_response(sock), 400)
        self.assertEqual(json.loads(body)["error"]["code"], -32700)


class WriteTimeoutTests(SocketTestCase):
    handler = _SmallBufferHandler

    def test_timeout_restored_before_a_slow_response(self):
        # The body completes 0.4 s into the 0.5 s timeout; its last piece is
        # waited for with about 0.2 s left. The client then waits before
        # reading. The response must be written under the full timeout, not
        # under what was left over from the body read.
        _SmallBufferHandler.send_timeouts.clear()
        body = padded_request(200)
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.addCleanup(sock.close)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 2048)
        sock.settimeout(15)
        sock.connect(("127.0.0.1", self.port))
        sock.sendall(request_head("/" + core.SECRET, len(body)) + body[:-20])
        time.sleep(0.3)
        sock.sendall(body[-20:-10])
        time.sleep(0.1)
        sock.sendall(body[-10:])
        time.sleep(0.4)
        _, payload = self.assertFullResponse(read_response(sock), 200)
        self.assertEqual(len(json.loads(payload)["result"]["tools"]), 49)
        self.assertEqual(_SmallBufferHandler.send_timeouts, [0.5])
        self.assertEqual(self.warnings(), [])


class ContentLengthTests(SocketTestCase):

    def get(self, path):
        sock = self.connect()
        sock.sendall(request_head(path, None, method="GET"))
        return read_response(sock)

    def test_post_responses(self):
        cases = [
            (padded_request(100), 200),
            (b"{", 400),
            (json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}).encode(), 202),
        ]
        for body, status in cases:
            with self.subTest(status=status):
                self.assertFullResponse(self.post(body), status)

    def test_get_404(self):
        self.assertFullResponse(self.get("/nothing-here"), 404)

    def test_get_reboot(self):
        with mock.patch("server.dump_log_to_nas", return_value=False), \
                mock.patch("server.tool_reboot", return_value="Reboot command sent"):
            _, body = self.assertFullResponse(self.get("/%s/reboot" % core.SECRET), 200)
        self.assertEqual(json.loads(body)["ok"], True)


if __name__ == "__main__":
    unittest.main()
