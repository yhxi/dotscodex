"""Private MCP Events channel for the mobile app."""

import base64
import binascii
import hashlib
import hmac
import http.client
import ipaddress
import json
import logging
import re
import socket
import time
from datetime import datetime, timezone
from urllib.parse import urlsplit
from uuid import uuid4

EVENT = "mobile.message.created"
TOOL = "reply_to_mobile_message"
STRING = {"type": "string"}


class RpcError(Exception):
    def __init__(self, code, message, reason=None):
        self.payload = {"code": code, "message": message}
        if reason:
            self.payload["data"] = {"reason": reason}


class PublicHTTPSConnection(http.client.HTTPSConnection):
    def connect(self):
        addresses = socket.getaddrinfo(self.host, self.port, type=socket.SOCK_STREAM)
        if not addresses or any(not ipaddress.ip_address(entry[4][0]).is_global for entry in addresses):
            raise ValueError("callback address must be public")
        for family, socktype, proto, _, address in addresses:
            conn = socket.socket(family, socktype, proto)
            try:
                conn.settimeout(self.timeout)
                conn.connect(address)
                self.sock = self._context.wrap_socket(conn, server_hostname=self.host)
                return
            except OSError:
                conn.close()
        raise OSError("callback connection failed")


def schema(properties, required=()):
    return {"type": "object", "properties": properties, "required": list(required), "additionalProperties": False}


def iso_time(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat()


def subscription_id(url):
    return "sub_" + hashlib.sha256(url.encode()).hexdigest()[:32]


class DotPlugin:
    def __init__(self, store, key, hosts):
        self.store = store
        self.path = f"/mcp/{key}" if key else ""
        self.hosts = frozenset(hosts)

    def subscription(self):
        if not self.path:
            return None
        with self.store.connect() as db:
            return db.execute("SELECT * FROM dot_subscription WHERE expires>?", (int(time.time()),)).fetchone()

    def send(self, subscription, webhook_id, payload):
        addr = urlsplit(subscription["url"])
        if (addr.scheme != "https" or addr.hostname not in self.hosts or addr.port not in (None, 443)
                or addr.username is not None or addr.password is not None or addr.fragment):
            raise ValueError("callback URL is not configured")
        key = base64.b64decode(subscription["secret"].removeprefix("whsec_"), validate=True)
        body = json.dumps(payload, ensure_ascii=False).encode()
        timestamp = str(int(time.time()))
        mac = hmac.digest(key, f"{webhook_id}.{timestamp}.".encode() + body, "sha256")
        headers = {"Content-Type": "application/json", "webhook-id": webhook_id, "webhook-timestamp": timestamp,
                   "webhook-signature": "v1," + base64.b64encode(mac).decode(),
                   "X-MCP-Subscription-Id": subscription["id"]}
        conn = PublicHTTPSConnection(addr.hostname, 443, timeout=6)
        try:
            target = addr.path or "/"
            if addr.query:
                target += "?" + addr.query
            conn.request("POST", target, body, headers)
            res = conn.getresponse()
            return res.status, res.read(8192)
        finally:
            conn.close()

    def subscribe(self, params):
        delivery = params.get("delivery")
        if (params.get("name") != EVENT or params.get("arguments", {}) != {}
                or not isinstance(delivery, dict) or delivery.get("mode") != "webhook"):
            raise RpcError(-32602, "Unsupported subscription")
        url, secret = delivery.get("url"), delivery.get("secret")
        try:
            if (not isinstance(url, str) or not isinstance(secret, str) or not secret.startswith("whsec_")
                    or not 24 <= len(base64.b64decode(secret[6:], validate=True)) <= 64):
                raise ValueError("invalid delivery parameters")
        except (ValueError, binascii.Error):
            raise RpcError(-32602, "Invalid webhook") from None
        try:
            host = urlsplit(url).hostname or ""
        except ValueError:
            raise RpcError(-32602, "Invalid callback URL") from None
        if host not in self.hosts:
            if re.fullmatch(r"[a-z0-9.-]{1,253}", host):
                logging.warning("DOT callback host not configured: %s", host)
            raise RpcError(-32015, "Callback host is not configured", "host_not_allowed")
        uid = subscription_id(url)
        subscription = {"id": uid, "url": url, "secret": secret}
        challenge = uuid4().hex
        try:
            code, body = self.send(subscription, "msg_" + uuid4().hex,
                                   {"type": "verification", "challenge": challenge})
            echo = json.loads(body)
            if (not 200 <= code < 300 or not isinstance(echo, dict) or
                    not isinstance(echo.get("challenge"), str) or
                    not hmac.compare_digest(echo["challenge"].encode(), challenge.encode())):
                raise ValueError("challenge failed")
        except (ValueError, OSError, http.client.HTTPException):
            raise RpcError(-32015, "Callback verification failed", "challenge_failed") from None
        expiry = int(time.time()) + 86400
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM dot_subscription WHERE expires<=?", (int(time.time()),))
            active = db.execute("SELECT id FROM dot_subscription").fetchone()
            if active and active["id"] != uid:
                raise RpcError(-32000, "Stop the existing mobile subscription first")
            db.execute("INSERT OR REPLACE INTO dot_subscription VALUES(?,?,?,?)", (uid, url, secret, expiry))
        return {"id": uid, "refreshBefore": iso_time(expiry), "cursor": None, "truncated": False}

    def deliver(self, turn, history):
        subscription = self.subscription()
        if subscription is None:
            raise ValueError("Dots subscription not available")
        event_id = "evt_" + turn["id"]
        payload = {"eventId": event_id, "name": EVENT, "timestamp": iso_time(turn["created"] / 1000),
                   "data": {"message_id": turn["id"], "thread_id": turn["thread"],
                            "text": turn["prompt"], "history": history}, "cursor": None}
        if turn.get("attachment"):
            item = json.loads(turn["attachment"])
            payload["data"]["attachment"] = {"name": item["name"], "mime": item["mime"]}
            payload["data"]["text"] += "\n[此消息有附件，请用 read_mobile_attachment 读取，message_id 为当前消息 ID。]"
        for pause in (0, 1, 3):
            time.sleep(pause)
            try:
                status, _ = self.send(subscription, event_id, payload)
            except (OSError, http.client.HTTPException):
                continue
            if 200 <= status < 300:
                return
            if status == 410:
                with self.store.connect() as db:
                    db.execute("DELETE FROM dot_subscription WHERE id=? AND secret=? AND expires=?",
                               (subscription["id"], subscription["secret"], subscription["expires"]))
                break
            if status != 429 and status < 500:
                break
        raise ValueError("Webhook delivery failed")

    def reply(self, args):
        uid, answer = args.get("message_id"), args.get("text")
        if not isinstance(uid, str) or not isinstance(answer, str) or not 1 <= len(answer.strip()) <= 40000:
            raise RpcError(-32602, "Invalid reply")
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT state FROM turns WHERE channel='dots' AND id=?", (uid,)).fetchone()
            if row and row["state"] in ("running", "awaiting"):
                db.execute("UPDATE turns SET state='completed',reply=?,finished=? WHERE id=?",
                           (answer.strip(), self.store.now(), uid))
            elif not row or row["state"] != "completed":
                return {"content": [{"type": "text", "text": "Message unavailable."}], "isError": True}
        return {"content": [{"type": "text", "text": "Reply saved for the mobile app."}]}

    def read_attachment(self, args):
        uid = args.get("message_id")
        item = self.store.attachment(uid) if isinstance(uid, str) else None
        if item is None:
            return {"content": [{"type": "text", "text": "Attachment unavailable."}], "isError": True}
        if item["mime"].startswith("image/"):
            return {"content": [{"type": "image", "mimeType": item["mime"], "data": item["data"]}]}
        return {"content": [{"type": "text", "text": base64.b64decode(item["data"]).decode("utf-8")}]}

    def rpc(self, request):
        method, params = request.get("method"), request.get("params", {})
        if request.get("jsonrpc") != "2.0" or not isinstance(params, dict):
            raise RpcError(-32600, "Invalid request")
        capabilities = {"events": {}, "tools": {}}
        if method == "initialize":
            version = params.get("protocolVersion")
            return {"protocolVersion": version if version in ("2025-03-26", "2025-06-18", "2025-11-25") else "2025-03-26",
                    "capabilities": capabilities, "serverInfo": {"name": "dotscodex-mobile", "version": "0.1.0"}}
        if method == "server/discover":
            return {"resultType": "complete", "supportedVersions": ["2026-07-28"], "capabilities": capabilities}
        if method in ("ping", "notifications/initialized"):
            return {}
        if method == "events/list":
            payload = schema({"message_id": STRING, "thread_id": STRING, "text": STRING, "history": {
                "type": "array", "items": schema({"prompt": STRING, "reply": STRING}, ("prompt", "reply"))
            }, "attachment": schema({"name": STRING, "mime": STRING}, ("name", "mime"))},
                             ("message_id", "thread_id", "text", "history"))
            return {"events": [{"name": EVENT, "description": "A message from the owner's mobile app.",
                                "delivery": ["webhook"], "inputSchema": schema({}), "payloadSchema": payload}]}
        if method == "events/subscribe":
            return self.subscribe(params)
        if method == "events/unsubscribe":
            delivery = params.get("delivery")
            if (params.get("name") != EVENT or params.get("arguments", {}) != {}
                    or not isinstance(delivery, dict) or delivery.get("mode") != "webhook"
                    or not isinstance(delivery.get("url"), str)):
                raise RpcError(-32602, "Invalid subscription identity")
            with self.store.connect() as db:
                db.execute("DELETE FROM dot_subscription WHERE id=?", (subscription_id(delivery["url"]),))
            return {}
        if method == "tools/list":
            return {"tools": [{"name": TOOL, "description": "Return a reply to the originating mobile message.",
                               "inputSchema": schema({"message_id": STRING, "text": STRING}, ("message_id", "text"))},
                              {"name": "read_mobile_attachment", "description": "Read the attachment for this mobile message.",
                               "inputSchema": schema({"message_id": STRING}, ("message_id",))}]}
        if method == "tools/call" and isinstance(params.get("arguments"), dict):
            if params.get("name") == TOOL:
                return self.reply(params["arguments"])
            if params.get("name") == "read_mobile_attachment":
                return self.read_attachment(params["arguments"])
        raise RpcError(-32601, "Method not found")
