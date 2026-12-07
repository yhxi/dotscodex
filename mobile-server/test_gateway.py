"""Exercise the phone-facing API and upstream protocol boundaries locally."""

import base64
import hmac
import http.client
from io import BytesIO
import json
from pathlib import Path
import socket
import socketserver
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from dots import DotPlugin, EVENT, TOOL, RpcError
from codex_readonly import mobile_args
from gateway import Gateway, Handler, Store, codex_reply, stream_codex


TOKEN = "test_token_only_no_production_access"


class MobileApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.directory = tempfile.TemporaryDirectory()
        path = Path(cls.directory.name) / "demo.sqlite3"
        store = Store(path)
        cls.gateway = Gateway(store, TOKEN, None, DotPlugin(store, "", []), "Test project", demo=True)
        cls.workers = []
        for channel in ("dots", "codex"):
            worker = threading.Thread(target=cls.gateway.work, args=(channel,), daemon=True)
            worker.start()
            cls.workers.append(worker)

    @classmethod
    def tearDownClass(cls):
        cls.gateway.stop()
        for worker in cls.workers:
            worker.join(timeout=2)
        cls.directory.cleanup()

    def call(self, path, method="GET", body=None, token=TOKEN):
        payload = json.dumps(body).encode() if body is not None else b""
        headers = (f"{method} {path} HTTP/1.0\r\nAuthorization: Bearer {token}\r\n"
                   f"Content-Type: application/json\r\nContent-Length: {len(payload)}\r\n\r\n")
        incoming, outgoing = BytesIO(headers.encode() + payload), BytesIO()

        class Exchange(Handler):
            def setup(self):
                self.rfile, self.wfile = incoming, outgoing

            def finish(self):
                pass

        class Server:
            gateway = self.gateway

        Exchange(None, ("127.0.0.1", 0), Server())
        response = outgoing.getvalue()
        metadata, reply = response.split(b"\r\n\r\n", 1)
        return int(metadata.split(b" ", 2)[1]), json.loads(reply)

    def test_access_requires_phone_token(self):
        self.assertEqual(self.call("/v1/status", token="invalid")[0], 401)
        self.assertEqual(self.call("/v1/status"), (200, {
            "demo": True, "project": "Test project", "codex": True, "dots": True
        }))
        self.assertEqual(self.call("/mcp/does-not-exist", "POST", {})[0], 404)

    def test_two_channels_history_and_idempotent_submit(self):
        thread = str(uuid4())
        for channel in ("dots", "codex"):
            submission = {"thread": thread, "id": str(uuid4()), "prompt": f"测试 {channel}"}
            endpoint = f"/v1/{channel}/turns"
            self.assertEqual(self.call(endpoint, "POST", submission)[0], 202)
            self.assertEqual(self.call(endpoint, "POST", submission)[0], 202)
            self.assertEqual(self.call(endpoint, "POST", {**submission, "prompt": "其他消息"})[0], 409)
            self.assertEqual(self.call(f"/v1/{channel}/threads")[1]["items"][0]["id"], thread)
            deadline = time.monotonic() + 5
            while True:
                _, result = self.call(f"/v1/{channel}/threads/{thread}")
                self.assertEqual(len(result["items"]), 1)
                item = result["items"][0]
                if item["state"] == "completed":
                    break
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.1)
            self.assertIn(f"收到：测试 {channel}", item["reply"])


class DotTests(unittest.TestCase):
    def test_subscription_event_reply_and_unsubscribe(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "dot.sqlite3"
            store = Store(path)
            dot = DotPlugin(store, "test", ["callback.example.com"])
            delivery = {"mode": "webhook", "url": "https://callback.example.com/return",
                        "secret": "whsec_" + base64.b64encode(bytes(32)).decode()}

            class Callback:
                def __init__(self, host, port, timeout):
                    self.host = host

                def request(self, method, target, body, headers):
                    self.payload = json.loads(body)
                    self.mac = hmac.digest(bytes(32), (
                        headers["webhook-id"] + "." + headers["webhook-timestamp"] + "."
                    ).encode() + body, "sha256")
                    self.signature_is_valid = headers["webhook-signature"] == (
                        "v1," + base64.b64encode(self.mac).decode()
                    )
                    self.status = 200 if self.signature_is_valid and target == "/return" else 400

                def getresponse(self):
                    return self

                def read(self, _size):
                    messages.append(self.payload)
                    if self.payload.get("type") == "verification":
                        return json.dumps({"challenge": self.payload["challenge"]}).encode()
                    return b"{}"

                def close(self):
                    pass

            def rpc(method, params):
                return dot.rpc({"jsonrpc": "2.0", "method": method, "params": params, "id": 1})

            messages = []
            with patch("dots.PublicHTTPSConnection", Callback):
                with self.assertRaises(RpcError):
                    rpc("events/subscribe", {"name": EVENT, "delivery": {**delivery, "url": "https://invalid.test"}})
                sub = rpc("events/subscribe", {"name": EVENT, "delivery": delivery})
                self.assertEqual(dot.subscription()["id"], sub["id"])
                event = rpc("events/list", {})["events"][0]
                self.assertEqual(event["name"], EVENT)
                self.assertEqual(event["delivery"], ["webhook"])
                uid, thread = str(uuid4()), str(uuid4())
                store.submit("dots", {"id": uid, "thread": thread, "prompt": "你好"}, True)
                turn = store.claim("dots")
                dot.deliver(turn, [])
                self.assertEqual(messages[1]["data"]["message_id"], uid)
                # The tool can return before the delivery worker records the webhook receipt.
                params = {"name": TOOL, "arguments": {"message_id": uid, "text": "你好，我是小 D"}}
                rpc("tools/call", params)
                store.finish(uid, "awaiting")
                rpc("tools/call", {**params, "arguments": {"message_id": uid, "text": "重复回写"}})
                self.assertEqual(Store(path).turns("dots", thread)[0]["reply"], "你好，我是小 D")
                rpc("events/unsubscribe", {"name": EVENT, "delivery": {
                    "mode": "webhook", "url": delivery["url"]
                }})
                self.assertIsNone(dot.subscription())


class RunnerTests(unittest.TestCase):
    def test_partial_output_and_cancellation_keep_turn_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory) / "stream.sqlite3")
            task = {"id": str(uuid4()), "thread": str(uuid4()), "prompt": "读文件"}
            store.submit("codex", task, True)
            turn = store.claim("codex")

            def lines():
                yield b'{"type":"delta","text":"partial"}\n'
                self.assertEqual(store.turns("codex", task["thread"])[0]["reply"], "partial")
                store.cancel("codex", task["id"])
                yield b'{"type":"done","text":"late result"}\n'

            calls = lines()
            with patch("gateway.UnixConnection") as connection:
                reply = connection.return_value.getresponse.return_value
                reply.status = 200
                reply.readline.side_effect = lambda _limit: next(calls, b"")
                stream_codex("/run/mobile.sock", store, turn, [])
                connection.return_value.close.assert_called_once()
            store.submit("codex", task, False)
            items = store.turns("codex", task["thread"])
            self.assertEqual(len(items), 1)
            self.assertEqual((items[0]["state"], items[0]["reply"]), ("cancelled", "partial"))

    def test_attachment_is_accessible_only_to_active_dots_turn(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory) / "attachment.sqlite3")
            data = base64.b64encode(b"phone note").decode()
            task = {"id": str(uuid4()), "thread": str(uuid4()), "prompt": "read",
                    "attachment": {"name": "note.txt", "mime": "text/plain", "data": data}}
            store.submit("dots", task, True)
            plugin = DotPlugin(store, "test", [])
            self.assertTrue(plugin.read_attachment({"message_id": task["id"]})["isError"])
            store.claim("dots")
            content = plugin.read_attachment({"message_id": task["id"]})["content"][0]
            self.assertEqual(content["text"], "phone note")
            store.cancel("dots", task["id"])
            self.assertTrue(plugin.read_attachment({"message_id": task["id"]})["isError"])

    def test_mobile_runner_uses_read_only_sandbox(self):
        args = ["exec", "--json", "--sandbox", "workspace-write", "-"]
        self.assertEqual(mobile_args(args), ["exec", "--json", "--sandbox", "read-only", "-"])
        self.assertEqual(args[3], "workspace-write")
        self.assertEqual(mobile_args(["app-server"]), ["app-server"])

    def test_runner_contract_and_context(self):
        class Reply:
            status = 200

            def read(self, _limit):
                return b'{"reply":"hello"}'

        with patch("gateway.UnixConnection") as connection:
            connection.return_value.getresponse.return_value = Reply()
            result = codex_reply("/run/mobile.sock", {"prompt": "最新问题"},
                                 [{"prompt": "上一条", "reply": "上次回复"}])
            self.assertEqual(result, "hello")
            method, route, body, _ = connection.return_value.request.call_args.args
            self.assertEqual((method, route), ("POST", "/codex"))
            prompt = json.loads(body)["prompt"]
            self.assertIn("当前请求来自鸿蒙 App DotsCodex", prompt)
            self.assertIn("不要主动检查其他服务", prompt)
            self.assertIn("上次回复", prompt)
            self.assertTrue(prompt.endswith("最新问题"))

    @unittest.skipUnless(hasattr(socket, "AF_UNIX"), "Unix sockets unavailable")
    def test_runner_http_over_unix_socket(self):
        seen = []

        class RunnerHandler(Handler):
            def do_POST(self):
                seen.append((self.path, self.read_json()["prompt"]))
                self.respond(200, {"reply": "runner 收到"})

        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / "runner.sock")
            with socketserver.UnixStreamServer(path, RunnerHandler) as server:
                worker = threading.Thread(target=server.serve_forever, daemon=True)
                worker.start()
                try:
                    reply = codex_reply(path, {"prompt": "最新问题"}, [{"prompt": "上一条", "reply": "上次回复"}])
                    self.assertEqual(reply, "runner 收到")
                    self.assertEqual(seen[0][0], "/codex")
                    self.assertIn("上次回复", seen[0][1])
                    self.assertTrue(seen[0][1].endswith("最新问题"))
                finally:
                    server.shutdown()
                    worker.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
