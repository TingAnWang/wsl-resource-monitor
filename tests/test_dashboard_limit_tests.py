"""Local ephemeral HTTP protocol tests. All controllers are replaced by fixtures."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.client import HTTPConnection
import json
import socket
import threading
import time
import unittest
from unittest.mock import Mock, patch

from delta_resource import dashboard, limit_tests as limits


ROOT = "/api/limit-tests"
START, CANCEL = ROOT + "/start", ROOT + "/cancel"
REQUEST = "1" * 32
VALID = {"case": "cpu", "request_id": REQUEST}
TOKEN = "fixture-authorization"
PRIVATE = "private-fixture-only"


class HTTP(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(dashboard.secrets, "token_urlsafe", return_value=TOKEN))
        self.started, self.release = threading.Event(), threading.Event()
        self.calls = []

        def pretend(batch):
            self.calls.append(batch.status["run_id"])
            self.started.set()
            while not batch.cancel.is_set() and not self.release.wait(0.01):
                pass
            batch.status.update(state="finished", finished_at="fixture")
            return batch.status

        self.enterContext(patch.object(limits._Batch, "run", pretend))
        self.server = dashboard.DashboardServer(Mock(), 0)
        self.addCleanup(self.server.server_close)
        thread = threading.Thread(target=self.server.serve_forever, args=(0.01,))
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(self.server.shutdown)
        self.addCleanup(self.release.set)
        self.host = f"127.0.0.1:{self.server.server_port}"
        self.headers = {"Authorization": "Bearer " + TOKEN, "Origin": "http://" + self.host,
                        "Content-Type": "application/json"}

    def request(self, route=ROOT, data=None, *, headers=None, expected=200):
        with closing(HTTPConnection(*self.server.server_address, timeout=2)) as conn:
            body = json.dumps(data) if isinstance(data, (dict, list)) else data
            conn.request("GET" if data is None else "POST", route, body=body,
                         headers=self.headers if headers is None else headers)
            reply = conn.getresponse()
            raw = reply.read()
            self.assertEqual(reply.status, expected, raw[:120])
            self.assertEqual(reply.getheader("Cache-Control"), "no-store")
            self.assertIsNone(reply.getheader("Access-Control-Allow-Origin"))
            self.assertNotIn(TOKEN.encode(), raw)
            self.assertNotIn(PRIVATE.encode(), raw)
            result = json.loads(raw)
            if expected >= 400:
                self.assertEqual(set(result), {"error"})
            return result

    def wire(self, header_lines, body=b"{}", pieces=()):
        head = "\r\n".join([f"POST {START} HTTP/1.1", f"Host: {self.host}",
                            *(f"{k}: {v}" for k, v in self.headers.items()), *header_lines, "", ""])
        with socket.create_connection(self.server.server_address, timeout=2) as conn:
            conn.sendall(head.encode() + body)
            for delay, piece in pieces:
                time.sleep(delay)
                try:
                    conn.sendall(piece)
                except OSError:
                    break
            try:
                conn.shutdown(socket.SHUT_WR)
            except OSError:
                pass
            return int(conn.recv(1024).split()[1])

    def test_idle_requires_auth_and_has_no_side_effects(self):
        self.request(headers={}, expected=401)
        self.request(START, expected=404)
        self.request(ROOT + "?secret=" + PRIVATE, expected=404)
        idle = self.request()
        self.assertEqual(idle["schema"], "wsl-resource/limit-tests-v1")
        self.assertEqual(idle["state"], "idle")
        self.assertEqual(idle["summary"]["not_run"], 5)
        self.assertEqual([row["id"] for row in idle["cases"]], list(limits.LABELS))
        self.assertEqual(self.request(), idle)
        self.assertEqual(self.calls, [])
        self.server.sampler.read.assert_not_called()

    def test_exact_host_origin_auth_and_type_for_both_actions(self):
        for route, data in ((START, VALID), (CANCEL, {"run_id": REQUEST})):
            for field, bad, expected in (
                ("Authorization", None, 401), ("Authorization", "Bearer wrong", 401),
                ("Origin", None, 403), ("Origin", "null", 403), ("Origin", "https://" + self.host, 403),
                ("Origin", "http://localhost:" + str(self.server.server_port), 403),
                ("Host", "localhost.invalid", 403), ("Content-Type", None, 415),
                ("Content-Type", "text/plain", 415),
            ):
                headers = dict(self.headers)
                if bad is None:
                    del headers[field]
                else:
                    headers[field] = bad
                self.request(route, data, headers=headers, expected=expected)
        self.assertEqual(self.calls, [])

    def test_refuse_malformed_or_unbounded_entities_and_duplicated_headers(self):
        for headers, expected in (
            ([], 411), (["Content-Length: 4097"], 413), (["Content-Length: 02"], 400),
            (["Content-Length: 2", "Content-Length: 2"], 400), (["Content-Length: +2"], 400),
            (["Content-Length: 4"], 400), (["Content-Length: 2", "Expect: 100-continue"], 400),
            (["Content-Length: 2", "Transfer-Encoding: chunked"], 400),
            (["Content-Length: 2", f"Origin: http://{self.host}"], 403),
            (["Content-Length: 2", f"Host: {self.host}"], 403),
            (["Content-Length: 2", "Authorization: Bearer " + TOKEN], 401),
            (["Content-Length: 2", "Content-Type: application/json"], 415),
            (["Content-Length: 2", " folded"], 400),
        ):
            with self.subTest(headers=headers):
                self.assertEqual(self.wire(headers), expected)
        self.assertEqual(self.calls, [])

    def test_invalid_schema_json_and_mutation_routes(self):
        for bad in ([], {}, b"\xff", "{", "null", "[]" * 2, "[" * 1200 + "]" * 1200,
                    VALID | {"argv": PRIVATE}, VALID | {"case": "oom"}, VALID | {"case": []},
                    VALID | {"request_id": "A" * 32}, VALID | {"request_id": 123},
                    VALID | {"request_id": "f" * 31}, VALID | {"request_id": REQUEST + "\n"},
                    '{"case":"cpu","case":"cpu","request_id":"' + REQUEST + '"}'):
            self.request(START, bad, expected=400)
        for bad in (VALID, {"run_id": ""}, {"run_id": REQUEST, "pid": 1},
                    '{"run_id":"' + REQUEST + '","run_id":"' + REQUEST + '"}'):
            self.request(CANCEL, bad, expected=400)
        for route in (ROOT, START + "/", START + "?extra", "/api/stop", "/api/snapshot"):
            self.request(route, VALID, expected=405)
        self.assertEqual(self.calls, [])

    def test_split_tcp_body_and_single_cumulative_deadline(self):
        body = json.dumps(VALID).encode()
        header = [f"Content-Length: {len(body)}"]
        with patch.object(dashboard, "_TIMEOUT", 0.15):
            self.assertEqual(self.wire(header, body[:5], [(0.09, body[5:7]), (0.09, body[7:])]), 408)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.wire(header, body[:3], [(0.02, body[3:])]), 202)
        self.assertTrue(self.started.wait(1))

    def test_serialized_start_race_replay_and_stale_cancel(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: self.request(START, VALID, expected=202), range(4)))
        self.assertTrue(self.started.wait(1))
        run_id = results[0]["run_id"]
        self.assertEqual(self.calls, [run_id])
        self.assertEqual([r["run_id"] for r in results], [run_id] * 4)
        self.request(START, VALID | {"case": "all"}, expected=409)
        self.request(START, VALID | {"request_id": "2" * 32}, expected=409)
        self.request(CANCEL, {"run_id": "3" * 32}, expected=409)
        self.assertEqual(self.request()["state"], "running")
        self.request(CANCEL, {"run_id": run_id}, expected=202)
        self.server.limits._thread.join(1)
        self.assertEqual(self.request(CANCEL, {"run_id": run_id})["state"], "finished")
        self.assertEqual(self.request(START, VALID)["run_id"], run_id)
        self.request(START, VALID | {"request_id": "2" * 32}, expected=202)
        self.request(CANCEL, {"run_id": run_id}, expected=409)
        self.assertEqual(self.request(START, VALID)["run_id"], run_id)
        self.assertNotEqual(self.request()["run_id"], run_id)

    def test_unexpected_server_error_is_sanitized(self):
        with patch.object(self.server.limits, "start", side_effect=RuntimeError(PRIVATE)):
            self.request(START, VALID, expected=500)
        self.assertEqual(self.calls, [])

    def test_http_shutdown_requests_cancellation_without_browser(self):
        self.request(START, VALID, expected=202)
        self.assertTrue(self.started.wait(1))
        self.assertFalse(self.server.limits._cancel.is_set())
        self.server.shutdown()
        self.server.limits._thread.join(1)
        self.assertFalse(self.server.limits._thread.is_alive())
        self.assertTrue(self.server.limits._cancel.is_set())
        self.assertEqual(self.server.limits.start("all", "b" * 32), (409, None))
