#!/usr/bin/python3
"""Socket-activated, mobile-only Codex App Server adapter."""

import base64
import json
import logging
import os
import selectors
import signal
import socket
import subprocess
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

RUN_LOCK = threading.Lock()


def projects():
    default = {"id": "default", "name": os.getenv("MOBILE_PROJECT", "当前项目"),
               "path": os.environ["MOBILE_CODEX_WORKSPACE"], "write": False}
    rows = json.loads(os.environ.get("MOBILE_CODEX_PROJECTS", "null"))
    return {item["id"]: item for item in (rows or [default])}


def codex_events(process, task, project, emit):
    def send(method, params=None, uid=None):
        request = {"method": method}
        if params is not None:
            request["params"] = params
        if uid is not None:
            request["id"] = uid
        process.stdin.write(json.dumps(request, ensure_ascii=False).encode() + b"\n")
        process.stdin.flush()

    send("initialize", {"clientInfo": {"name": "dotscodex-mobile", "title": "DotsCodex", "version": "0.3.0"}}, 1)
    reply = ""
    answer = []
    pending = bytearray()
    with selectors.DefaultSelector() as reads:
        reads.register(process.stdout, selectors.EVENT_READ)
        deadline = time.monotonic() + 1800
        heartbeat = 0
        while time.monotonic() < deadline:
            now = time.monotonic()
            if now >= heartbeat:
                emit({"type": "ping"})
                heartbeat = now + 1
            if not reads.select(0.3):
                continue
            chunk = os.read(process.stdout.fileno(), 65536)
            if not chunk:
                raise RuntimeError("app-server closed")
            pending.extend(chunk)
            if len(pending) > 4 * 1024 * 1024:
                raise RuntimeError("app-server response too large")
            while b"\n" in pending:
                end = pending.index(b"\n")
                data = json.loads(pending[:end])
                del pending[:end + 1]
                method, params, uid = data.get("method"), data.get("params", {}), data.get("id")
                if "error" in data and uid in (1, 2, 3):
                    logging.warning("App Server RPC %s failed: %s", uid, data["error"].get("code"))
                    raise RuntimeError("app-server request failed")
                if uid == 1 and not method:
                    send("initialized")
                    send("thread/start", {"cwd": project["path"], "ephemeral": True, "approvalPolicy": "never",
                        "sandbox": "workspace-write" if task.get("write") else "read-only"}, 2)
                elif uid == 2 and not method:
                    thread = data["result"]["thread"]["id"]
                    send("turn/start", {"threadId": thread, "input": task["input"]}, 3)
                elif uid is not None and method:
                    rejection = {"id": uid, "error": {"code": -32601, "message": "Interactive requests are unavailable"}}
                    process.stdin.write(json.dumps(rejection).encode() + b"\n")
                    process.stdin.flush()
                elif method == "item/agentMessage/delta":
                    reply = (reply + params.get("delta", ""))[:40000]
                    emit({"type": "delta", "text": reply})
                elif method == "item/completed":
                    item = params.get("item", {})
                    if item.get("type") == "agentMessage" and item.get("text"):
                        answer.append(item["text"])
                elif method == "turn/completed":
                    status = params.get("turn", {}).get("status")
                    final = ("\n\n".join(answer) if answer else reply).strip()[:40000]
                    if status != "completed" or not final:
                        raise RuntimeError("app-server turn did not complete")
                    return final
        raise TimeoutError("app-server turn timed out")


class RunnerHandler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def setup(self):
        super().setup()
        self.connection.settimeout(10)

    def respond(self, status, value):
        body = json.dumps(value, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path != "/projects":
            self.respond(404, {})
            return
        self.respond(200, {"items": [{key: row[key] for key in ("id", "name", "write")} for row in projects().values()]})

    def do_POST(self):
        if self.path != "/stream":
            self.respond(404, {})
            return
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 1 <= size <= 1250000:
                raise ValueError()
            task = json.loads(self.rfile.read(size))
            project = projects()[task["project"]]
            if task.get("write") and not project.get("write"):
                raise ValueError()
        except (ValueError, TypeError, KeyError):
            self.respond(400, {})
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson")
        self.end_headers()

        def emit(event):
            self.wfile.write(json.dumps(event, ensure_ascii=False).encode() + b"\n")
            self.wfile.flush()

        try:
            with RUN_LOCK, tempfile.TemporaryDirectory(prefix="dotscodex-") as directory:
                task["input"] = [{"type": "text", "text": task["prompt"]}]
                attachment = task.get("attachment")
                if attachment and attachment["mime"].startswith("image/"):
                    suffix = ".png" if attachment["mime"] == "image/png" else ".jpg"
                    path = Path(directory) / ("attachment" + suffix)
                    path.write_bytes(base64.b64decode(attachment["data"], validate=True))
                    task["input"].append({"type": "localImage", "path": str(path)})
                elif attachment:
                    content = base64.b64decode(attachment["data"], validate=True).decode("utf-8")
                    task["input"].append({"type": "text", "text": "以下是用户附加的纯文本资料：\n" + content})
                cli = os.environ["MOBILE_CODEX_CLI"]
                process = subprocess.Popen([cli, "app-server", "--listen", "stdio://"], cwd=project["path"],
                                           stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                           start_new_session=True)
                try:
                    emit({"type": "done", "text": codex_events(process, task, project, emit)})
                finally:
                    try:
                        os.killpg(process.pid, signal.SIGTERM)
                        process.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        os.killpg(process.pid, signal.SIGKILL)
                        process.wait()
                    except ProcessLookupError:
                        process.wait()
        except (BrokenPipeError, ConnectionError):
            pass
        except Exception as err:
            logging.warning("Mobile Codex execution failed (%s)", type(err).__name__)
            try:
                emit({"type": "failed"})
            except OSError:
                pass


class ActivatedServer(ThreadingHTTPServer):
    address_family = socket.AF_UNIX

    def __init__(self):
        super().__init__("", RunnerHandler, bind_and_activate=False)
        self.socket.close()
        self.socket = socket.socket(fileno=3)


if __name__ == "__main__":
    with ActivatedServer() as server:
        server.serve_forever()
