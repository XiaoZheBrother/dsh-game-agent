"""Optional real TS client against a loopback fixture. No game or live channel is used."""

import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from ra2_realtime import Writer

SESSION = "12345678-1234-4321-afed-123456789012"


class LocalGame(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers["content-length"])))
        method = request["method"]
        ok = True
        mode = self.server.mode
        sent = self.server.sent
        if method == "observe":
            self.server.tick += 3
            game = "other" if mode == "changed" and sent else SESSION
            result = {
                "sessionId": game,
                "player": 0,
                "frame": self.server.tick,
                "viewport": {"x": 6, "y": 9},
                "entities": [{"owner": 0, "id": "1", "health": 20}],
            }
        elif method == "command":
            sent.append(request["params"])
            if mode in ("stopped","withdrawn"):
                self.server.stop_writing()
            ok = mode not in ("refused", "late")
            result = {"state": "pending"}
        elif method == "commandStatus":
            result = {"state": "unknown" if mode in ("refused", "lost") else "submitted"}
            if mode in ("foreign", "poll", "wrong-session"):
                self.server.reads += 1
                assert sent[-1]["commandId"] == request["params"]["commandId"]
                result["commandId"] = sent[-1]["commandId"]
                if self.server.reads == 1:
                    result["state"] = "pending"
                elif mode == "foreign":
                    result["commandId"] = "other"
                elif mode == "wrong-session":
                    result["sessionId"] = "changed"
        else:
            self.send_error(400)
            return
        response = {"result": result} if ok else {"error": "unavailable"}
        data = json.dumps({"id": request["id"], **response}).encode()
        self.send_response(200 if ok else 422)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


@unittest.skipUnless(
    os.environ.get("RA2_CONTROL_SKILL"), "Set RA2_CONTROL_SKILL for the external TS client"
)
class BridgeTests(unittest.TestCase):
    def test_scoped_order_review_includes_the_last_native_observation(self):
        with tempfile.TemporaryDirectory() as folder, ThreadingHTTPServer(("127.0.0.1", 0), LocalGame) as srv:
            srv.tick, srv.sent, srv.mode = 0, [], "normal"
            thread = threading.Thread(target=srv.serve_forever, daemon=True)
            thread.start()
            w = Writer(Path(folder), Path(os.environ["RA2_CONTROL_SKILL"]), "scope-only", srv.server_port)
            try:
                p = {"action": "stop", "units": ["1"]}
                checks = []
                def deny_last(view):
                    checks.append(view["frame"])
                    return len(checks) < 2
                self.assertEqual(w.call(SESSION, "order-group", p, review=deny_last)["status"], "not-sent")
                self.assertEqual(checks, [3, 6])
                self.assertEqual(srv.sent, [])
                self.assertEqual(w.call(SESSION, "order-group", p, review=lambda v:True)["status"], "submitted")
                self.assertEqual(len(srv.sent), 1)
                self.assertEqual(srv.sent[0]["observedFrame"], 12)
            finally:
                w.close()
                srv.shutdown()
                thread.join(2)

    def test_receipts_survive_driver_handoff(self):
        with tempfile.TemporaryDirectory() as temp, ThreadingHTTPServer(("127.0.0.1", 0), LocalGame) as srv:
            srv.tick = 0
            thread = threading.Thread(target=srv.serve_forever, daemon=True)
            thread.start()
            try:
                for mode, expected in [
                    ("normal", "submitted"),
                    ("poll", "submitted"),
                    ("foreign", "unknown"),
                    ("wrong-session", "unknown"),
                    ("refused", "rejected"),
                    ("late", "partial"),
                    ("changed", "partial"),
                    ("lost", "unknown"),
                    ("stopped", "partial"),
                    ("withdrawn", "partial"),
                ]:
                    with self.subTest(mode=mode):
                        srv.mode = mode
                        srv.sent = []
                        srv.reads = 0
                        w = Writer(
                            Path(temp),
                            Path(os.environ["RA2_CONTROL_SKILL"]),
                            "no-game-fixture",
                            srv.server_port,
                        )
                        try:
                            p = {"action": "stop", "unit": "1"}
                            look = {"cell": {"x": 6, "y": 9}}
                            if mode in ("stopped","withdrawn"):
                                srv.stop_writing = w.stop_writing if mode == "stopped" else w.withdraw_current
                                value = w.call(
                                    SESSION, "batch", {"orders": [p, p], "onRejected": "continue"}
                                )
                                if mode=="stopped":
                                    self.assertEqual(w.call(SESSION, "act", p)["status"], "not-sent")
                                self.assertEqual(value["settled"][0]["state"], "submitted")
                            elif mode == "changed":
                                value = w.call(SESSION, "look", look)
                            else:
                                value = w.call(SESSION, "act", p)
                            self.assertEqual(value["status"], expected)
                            self.assertEqual(len(srv.sent), 1)
                            if mode in ("foreign", "wrong-session", "poll"):
                                self.assertGreaterEqual(srv.reads, 2)
                                self.assertEqual(len(value["settled"]), int(mode == "poll"))
                            if mode == "withdrawn":
                                srv.mode = "normal"
                                self.assertEqual(w.call(SESSION,"act",p)["status"], "submitted")
                                self.assertEqual(len(srv.sent), 2)
                            if mode == "normal":
                                self.assertEqual(
                                    w.call(SESSION, "act", p, deadline_ms=1)["status"], "not-sent"
                                )
                                self.assertEqual(len(srv.sent), 1)
                                for name, params in [
                                    ("batch", {"orders": [p, p]}),
                                    ("order-group", {"action": "stop", "units": ["1"]}),
                                    ("look", look),
                                ]:
                                    self.assertIn(
                                        w.call(SESSION, name, params)["status"], ("submitted", "confirmed")
                                    )
                                self.assertEqual(w.call(SESSION[:8], "act", p)["status"], "rejected")
                                self.assertEqual(len(srv.sent), 5)
                                self.assertEqual(len({c["commandId"] for c in srv.sent}), 5)
                            self.assertTrue(all(c["sessionId"] == SESSION for c in srv.sent))
                        finally:
                            w.close()
            finally:
                srv.shutdown()
                thread.join(timeout=5)
