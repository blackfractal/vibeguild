"""Failure classification and tripwire retries through the real HTTP client adapter."""
import json
import socket
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from vibeguild.cli import request
from vibeguild.core import Problem, uid
from vibeguild.monitor import tripwire

QUIET = {"changed": False, "seq": 10, "pending_batch": None, "control": {"paused": False, "agent_paused": False, "budget_paused": False}}


class Stub(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        status, body, delay, *mode = self.server.script.pop(0) if len(self.server.script) > 1 else self.server.script[0]
        self.server.calls += 1
        time.sleep(delay)
        if mode in (["slow_headers"], ["slow_chunks"]):
            # Raw framing that a slow sender drips: header lines, or a chunk-size line one character at a time.
            try:
                if mode == ["slow_headers"]:
                    self.connection.sendall(b"HTTP/1.1 200 OK\r\n")
                    for _ in range(12):
                        self.connection.sendall(b"X-Test: a\r\n")
                        time.sleep(.04)
                    self.connection.sendall(b"Content-Length: 2\r\nConnection: close\r\n\r\n{}")
                else:
                    self.connection.sendall(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n")
                    for _ in range(12):
                        self.connection.sendall(b"0")
                        time.sleep(.04)
                    self.connection.sendall(b"2\r\n{}\r\n0\r\n\r\n")
            except OSError:
                pass
            return
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        try:
            self.send_response(status)
            # "short" promises more bytes than it sends; "stall" sends headers, then waits; "trickle" drips the body.
            self.send_header("Content-Length", str(len(raw) + (100 if mode == ["short"] else 0)))
            self.end_headers()
            self.wfile.flush()
            if mode == ["stall"]:
                time.sleep(1)
            for byte in (raw if mode == ["trickle"] else [None]):
                self.wfile.write(raw if byte is None else bytes([byte]))
                self.wfile.flush()
                if byte is not None:
                    time.sleep(.1)
        except OSError:
            pass


class TransportTests(unittest.TestCase):
    def serve(self, *script):
        server = ThreadingHTTPServer(("127.0.0.1", 0), Stub)
        # Handlers that stall or drip on purpose must not hold up cleanup.
        server.daemon_threads, server.block_on_close = True, False
        server.script, server.calls = list(script), 0
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(lambda: (server.shutdown(), server.server_close(), thread.join(5)))
        return server, {"url": f"http://127.0.0.1:{server.server_address[1]}", "credential": "test"}

    def kind(self, endpoint, **kwargs):
        with self.assertRaises(Problem) as caught:
            request(endpoint, "/api/watch", {}, **kwargs)
        return caught.exception.kind, caught.exception.status

    def test_request_classifies_each_failure(self):
        for status, body, expected in ((500, b"<html>boom</html>", ("server", 500)), (503, {"error": "busy"}, ("server", 503)),
                                       (401, {"error": "no"}, ("client", 401)), (403, b"<html>forbidden</html>", ("client", 403)),
                                       (200, b"<html>not json</html>", ("malformed", 502))):
            with self.subTest(status=status, body=body):
                _, endpoint = self.serve((status, body, 0))
                self.assertEqual(expected, self.kind(endpoint))
        _, endpoint = self.serve((200, QUIET, 2))
        self.assertEqual(("transport", 503), self.kind(endpoint, timeout=.2))
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        self.assertEqual(("transport", 503), self.kind({"url": f"http://127.0.0.1:{port}", "credential": "test"}))

    def test_interrupted_or_stalled_bodies_are_classified(self):
        for status, mode, expected in ((200, "short", "transport"), (503, "short", "transport"), (503, "stall", "transport"),
                                       (401, "short", "client"), (403, "stall", "client")):
            with self.subTest(status=status, mode=mode):
                _, endpoint = self.serve((status, {"error": "x"}, 0, mode))
                self.assertEqual(expected, self.kind(endpoint, timeout=.3)[0])

    def test_deadline_bounds_total_time_even_for_a_trickled_body(self):
        _, endpoint = self.serve((200, QUIET, 0, "trickle"))
        started = time.monotonic()
        with self.assertRaises(Problem) as caught:
            request(endpoint, "/api/watch", {}, timeout=5, deadline=time.monotonic() + .5)
        self.assertEqual("transport", caught.exception.kind)
        self.assertLess(time.monotonic() - started, .9)

    def test_deadline_bounds_slow_header_and_chunk_framing_reads(self):
        for mode in ("slow_headers", "slow_chunks"):
            with self.subTest(mode=mode):
                _, endpoint = self.serve((200, {}, 0, mode))
                started = time.monotonic()
                with self.assertRaises(Problem) as caught:
                    request(endpoint, "/api/watch", {}, timeout=2, deadline=started + .1)
                self.assertEqual("transport", caught.exception.kind)
                self.assertIn("deadline", str(caught.exception))
                self.assertLess(time.monotonic() - started, .3)

    def test_slow_success_past_the_tripwire_lifetime_is_not_waited_for(self):
        _, endpoint = self.serve((200, {**QUIET, "changed": True}, .5))
        started = time.monotonic()
        with self.assertRaises(Problem):
            self.wait(endpoint, max_seconds=.1, backoff=(0, 0, 0))
        self.assertLess(time.monotonic() - started, .4)

    def wait(self, endpoint, **kwargs):
        with tempfile.TemporaryDirectory() as root:
            return tripwire(request, endpoint, uid(), uid(), uid(), "test", Path(root), 10, **kwargs)

    def test_tripwire_retries_transport_and_server_failures_then_recovers(self):
        server, endpoint = self.serve((500, b"<html>down</html>", 0), (503, {"error": "busy"}, 0), (200, {**QUIET, "changed": True, "seq": 12}, 0))
        self.assertEqual("changed", self.wait(endpoint, backoff=(0, 0, 0))["reason"])
        self.assertEqual(3, server.calls)

    def test_tripwire_fails_closed_after_four_attempts(self):
        server, endpoint = self.serve((502, b"<html>bad gateway</html>", 0))
        with self.assertRaises(Problem) as caught:
            self.wait(endpoint, backoff=(0, 0, 0))
        self.assertEqual("server", caught.exception.kind)
        self.assertEqual(4, server.calls)

    def test_client_and_malformed_failures_are_not_retried(self):
        for status, body in ((401, {"error": "Session replaced"}), (403, {"error": "forbidden"}), (200, b"not json"), (200, {"changed": True})):
            with self.subTest(status=status, body=body):
                server, endpoint = self.serve((status, body, 0))
                with self.assertRaises(Problem):
                    self.wait(endpoint, backoff=(0, 0, 0))
                self.assertEqual(1, server.calls)

    def test_pause_seen_after_a_retry_stops_the_wait(self):
        paused = {**QUIET, "control": {**QUIET["control"], "agent_paused": True}}
        server, endpoint = self.serve((503, b"", 0), (200, paused, 0))
        self.assertEqual("paused", self.wait(endpoint, backoff=(0, 0, 0))["reason"])
        self.assertEqual(2, server.calls)

    def test_retry_backoff_never_extends_past_the_deadline(self):
        server, endpoint = self.serve((503, b"", 0))
        started = time.monotonic()
        with self.assertRaises(Problem):
            self.wait(endpoint, max_seconds=.5, backoff=(5, 5, 5))
        self.assertLess(time.monotonic() - started, 2)
        self.assertEqual(1, server.calls)


if __name__ == "__main__":
    unittest.main()
