"""Durable delivery from the bridge's private SQLite store to the Codex service."""

import base64
import http.client
import json
import math
import re
import socket
import time
from datetime import datetime, timedelta, timezone

REPLY_KEY = "dotsandcodex-result"
IMAGE_OVERVIEW_REPLY_KEY = "dotsandcodex-image-overview"
IMAGE_OVERVIEW_PROMPT = "请先简要解读这张图片，说明它是什么、主要内容和能读清的关键信息。"
GENERATED_IMAGE_REPLY_KEY = "dotsandcodex-generated-image"
PROGRESS_REPLY_KEY = "dotsandcodex-progress"
PROGRESS_AFTER = 4
TASK_STATUS = re.compile(r"(?:/任务(?:\s+状态)?|任务状态|查看任务)(?:\s+([0-9a-f]{10}))?", re.IGNORECASE)
GENERATION_FAILED = "【Codex】这次没能生成并回传图片，请稍后重试。"
VISION_FAILED = "图片暂时无法读取，请重新发送图片后再问。"
INTERRUPTED = "【Codex】服务在任务完成前重启了，请重新发送指令。"
FAILED = "【Codex】任务未完成。请检查 VPS 上的 Codex 登录和服务状态。"
LIMITS_FAILED = "【Codex 额度】暂时无法读取。请检查 VPS 上的 Codex 是否已登录对应的 ChatGPT 账号。"
SHORT_COMMAND = re.compile(r"c(?::(?![/\\])|：|\s+)(.*)", re.DOTALL)
IMAGE_QUESTION = re.compile(
    r"这张|这幅|这个图|图片|截图|上图|图里|图中|图上|这个内容|排第一|榜首|"
    r"(?:这里|这儿|上面|这一页|这页|这个|这).{0,12}(?:什么|什么意思|怎么读|怎么理解)|"
    r"(?:显示|写|画|看到)了?什么|(?:能|可以)?(?:看清|看懂|识别)(?:吗|么)"
)
SHORT_IMAGE_QUESTION = re.compile(
    r"(?:请|麻烦)?\s*(?:帮我)?\s*(?:看看|看一看|看|读|读一读|解读|解析|分析|解释|识别|描述|"
    r"总结|概括|翻译|提取文字|识别文字|讲讲|说说|OCR)(?:一下|下|一下呗|下呗|呗|吧|吗)?[？?。！!]*",
    re.IGNORECASE,
)
IMAGE_REORDER_SECONDS = 3
IMAGE_PLACEHOLDER = re.compile(r"\[[^\]\n]{1,10}\]")
IMAGE_REPLY = re.compile(r"发回|回传|转发|原图发|把.{0,12}图.{0,12}发给我")
IMAGE_GENERATION = re.compile(
    r"(?:(?:请|麻烦)\s*)?(?:(?:帮我|给我)\s*)?"
    r"(?:(?:生成|制作|做|设计|创建)[^。？！\n]{0,100}(?:图片|图像|插画|照片|海报|效果图|图)|"
    r"(?:画|绘制)(?:一张|一幅|个|张|幅))"
)
LIMITS_QUERY = re.compile(
    r"(?:(?:请|帮我|请帮我)?(?:查询|查一下|查|看看|看一下|看|查看|查下))?"
    r"(?:codex|当前|我的|套餐|使用|剩余|还剩(?:多少)?|还有(?:多少)?|5小时(?:和|及)?|5个小时|每周|本周|周)*"
    r"(?:额度|限额|周限)(?:使用情况|用量|情况|还剩多少|还有多少|用了多少|是多少|多少|怎么样|呢)?"
)
BEIJING = timezone(timedelta(hours=8))


def setup(store):
    with store._transaction():
        store.db.execute("""
            CREATE TABLE IF NOT EXISTS dotsandcodex_jobs (
                message_id TEXT PRIMARY KEY REFERENCES messages(id) ON DELETE CASCADE,
                prompt TEXT NOT NULL,
                state TEXT NOT NULL CHECK (state IN ('waiting', 'running', 'result')),
                result TEXT
            )
        """)
        columns = {column[1] for column in store.db.execute("PRAGMA table_info(dotsandcodex_jobs)")}
        if "kind" not in columns:
            store.db.execute("ALTER TABLE dotsandcodex_jobs ADD COLUMN kind TEXT NOT NULL DEFAULT 'prompt'")
        if "started_at" not in columns:
            store.db.execute("ALTER TABLE dotsandcodex_jobs ADD COLUMN started_at REAL")
        if "image_id" not in columns:
            store.db.execute("ALTER TABLE dotsandcodex_jobs ADD COLUMN image_id TEXT")
        if "not_before" not in columns:
            store.db.execute("ALTER TABLE dotsandcodex_jobs ADD COLUMN not_before REAL")
        if "result_attachment_id" not in columns:
            store.db.execute("ALTER TABLE dotsandcodex_jobs ADD COLUMN result_attachment_id TEXT")
        if "progress_sent" not in columns:
            store.db.execute("ALTER TABLE dotsandcodex_jobs ADD COLUMN progress_sent INTEGER NOT NULL DEFAULT 0")
        store.db.execute("""
            CREATE TABLE IF NOT EXISTS codex_task_runs (
                message_id TEXT PRIMARY KEY REFERENCES messages(id) ON DELETE CASCADE,
                kind TEXT NOT NULL, queued_at REAL NOT NULL, started_at REAL, finished_at REAL,
                outcome TEXT, reply_id TEXT
            )
        """)
        store.db.execute("""
            INSERT OR IGNORE INTO codex_task_runs(message_id,kind,queued_at,started_at,finished_at,outcome)
            SELECT j.message_id,j.kind,m.created_at,j.started_at,
                   CASE WHEN j.state='result' THEN ? END,
                   CASE WHEN j.state='result' THEN 'finished' END
            FROM dotsandcodex_jobs j JOIN messages m ON m.id=j.message_id
            WHERE j.kind IN ('prompt','image_generation','vision','vision_auto')
              AND (j.state!='result' OR j.started_at IS NOT NULL)
        """, (store.clock(),))


def route(text):
    parts = text.split(maxsplit=1)
    if parts and parts[0] == "/codex":
        return parts[1].strip() if len(parts) > 1 else ""
    shortcut = SHORT_COMMAND.fullmatch(text.lstrip())
    if shortcut:
        return shortcut.group(1).strip()
    return None


def is_limits_query(text):
    prompt = route(text)
    query = re.sub(r"[\s?？!！。]+", "", (text if prompt is None else prompt).casefold())
    if query in {"/quota", "/额度", "/限额", "额度/限额", "限额/额度"}:
        return True
    if query.startswith("/codex"):
        query = query[len("/codex"):]
    return LIMITS_QUERY.fullmatch(query) is not None


def image_generation_prompt(text):
    prompt = route(text)
    prompt = text.strip() if prompt is None else prompt
    return prompt if IMAGE_GENERATION.match(prompt) else None


def task_status_code(text):
    match = TASK_STATUS.fullmatch(text.strip())
    return (match[1] or "").lower() if match else None


def task_code(message_id):
    return message_id.removeprefix("msg_")[:10]


def with_task_code(result, message_id):
    return f"{result}\n任务编号：{task_code(message_id)}"


def task_status_text(store, binding, code):
    rows = store.db.execute("""
        SELECT t.*,r.status AS delivery FROM codex_task_runs t JOIN messages m ON m.id=t.message_id
        LEFT JOIN replies r ON r.client_id=t.reply_id
        WHERE m.account=? AND m.peer=? AND (?='' OR substr(m.id,5,10)=?)
        ORDER BY t.queued_at DESC,m.rowid DESC LIMIT 5
    """, (binding["id"], binding["owner"], code, code)).fetchall()
    if not rows or (code and len(rows) != 1):
        return "【Codex】找不到这条任务。发 /任务 查看近期任务。" if code else "【Codex】目前没有任务记录。"
    labels = {"prompt": "项目任务", "image_generation": "生图", "vision": "读图", "vision_auto": "自动读图"}
    deliveries = {"accepted": "微信已受理", "context_required": "等待微信会话刷新",
                  "failed": "发送失败", "uncertain": "送达待核对", "auth_required": "微信需重新授权"}
    output = ["【Codex 任务】"]
    now = store.clock()
    for row in rows:
        queued, started, finished = row["queued_at"], row["started_at"], row["finished_at"]
        if finished is not None:
            state = {"failed": "执行失败", "interrupted": "执行中断"}.get(row["outcome"], "执行完成")
        else:
            state = "执行中" if started is not None else "排队中"
        timing = f"排队 {max(0.0, (started if started is not None else now) - queued):.1f} 秒"
        if started is not None:
            timing += f" · 执行 {max(0.0, (finished if finished is not None else now) - started):.1f} 秒"
        if row["delivery"]:
            state += " · " + deliveries.get(row["delivery"], "等待发送")
        output.append(f"{task_code(row['message_id'])} · {labels[row['kind']]} · {state}\n{timing}")
    return "\n\n".join(output)


def enqueue_status(store, message_id, binding, code):
    result = task_status_text(store, binding, code)
    store.db.execute("INSERT INTO dotsandcodex_jobs(message_id,prompt,state,result,kind) VALUES(?,'','result',?,'status')",
                     (message_id, result))
    store.db.execute("UPDATE message_work SET state='completed',updated_at=? WHERE message_id=?",
                     (store.clock(), message_id))


def enqueue(store, message_id, prompt, has_attachments, *, limits=False, image_id=None, not_before=None,
            generate=False):
    """Called inside the same transaction that persists the inbound cursor."""
    kind = "limits" if limits else "prompt"
    if image_id or not_before is not None:
        kind = "vision"
    elif generate:
        kind = "image_generation"
    result = None
    if has_attachments:
        result = "【Codex】目前只接收文字指令，请单独发送 /codex 加任务描述。"
    elif image_id and not prompt:
        kind = "vision_auto"
        prompt = IMAGE_OVERVIEW_PROMPT
    elif not prompt and not limits:
        result = "【Codex】用法：c 查看当前项目的 README，也可以用 c:、c：或 /codex。"
    store.db.execute(
        "INSERT INTO dotsandcodex_jobs(message_id,prompt,state,result,kind,image_id,not_before) VALUES(?,?,?,?,?,?,?)",
        (message_id, prompt if result is None else "", "result" if result else "waiting", result,
         kind, image_id, not_before),
    )
    if result is None and kind != "limits":
        store.db.execute("INSERT INTO codex_task_runs(message_id,kind,queued_at) VALUES(?,?,?)",
                         (message_id, kind, store.clock()))
    # The Dot event dispatcher and its pending list both exclude completed work.
    store.db.execute(
        "UPDATE message_work SET state='completed', updated_at=? WHERE message_id=?",
        (store.clock(), message_id),
    )


def ready_or_first_image(store, message_id):
    images = [item for item in store.attachment_metadata(message_id) if item["kind"] == "image"]
    if images:
        return next((item for item in images if item["status"] == "ready"), images[0])["attachment_id"]
    return None


def queue_image_question(store, message_id, text, binding, created_at, *, allow_recent=True):
    """Called after the bridge has resolved quote links inside the receive transaction."""
    if IMAGE_REPLY.search(text):
        return
    prompt = text.strip()
    image_id = ready_or_first_image(store, message_id)
    short_question = SHORT_IMAGE_QUESTION.fullmatch(prompt)
    refers_to_image = allow_recent and (short_question or IMAGE_QUESTION.search(prompt))
    if not image_id and refers_to_image:
        previous = store.db.execute("""
            SELECT m.id FROM messages m
            WHERE m.account=? AND m.peer=? AND m.rowid < (SELECT rowid FROM messages WHERE id=?)
              AND m.created_at BETWEEN ? AND ?
            ORDER BY m.rowid DESC LIMIT 1
        """, (binding["id"], binding["owner"], message_id, created_at - 180, created_at)).fetchone()
        if previous:
            image_id = ready_or_first_image(store, previous["id"])
    if not image_id:
        if refers_to_image and (short_question or prompt.startswith(("这", "上面", "图里", "图中", "图上"))):
            enqueue(store, message_id, prompt, False, not_before=store.clock() + IMAGE_REORDER_SECONDS)
        return
    if IMAGE_PLACEHOLDER.fullmatch(prompt):
        prompt = ""
    enqueue(store, message_id, prompt, False, image_id=image_id)


def resolve_delayed_image(store, message_id, binding, created_at):
    following = store.db.execute("""
        SELECT m.id,m.created_at FROM messages m
        WHERE m.account=? AND m.peer=? AND m.rowid > (SELECT rowid FROM messages WHERE id=?)
        ORDER BY m.rowid LIMIT 1
    """, (binding["id"], binding["owner"], message_id)).fetchone()
    image_id = None
    if following and abs(following["created_at"] - created_at) <= IMAGE_REORDER_SECONDS:
        image_id = ready_or_first_image(store, following["id"])
    if image_id:
        store.db.execute("UPDATE dotsandcodex_jobs SET image_id=?,not_before=NULL WHERE message_id=?",
                         (image_id, message_id))
    else:
        store.db.execute("UPDATE message_work SET state='waiting',updated_at=? WHERE message_id=?",
                         (store.clock(), message_id))
        store.db.execute("DELETE FROM dotsandcodex_jobs WHERE message_id=?", (message_id,))
        store.db.execute("DELETE FROM codex_task_runs WHERE message_id=?", (message_id,))


def with_duration(result, seconds):
    return f"{result.rstrip()}\n\n用时 {max(0.0, seconds):.1f} 秒"


def recover(store):
    with store._transaction():
        interrupted = store.db.execute(
            "SELECT message_id,started_at,kind FROM dotsandcodex_jobs WHERE state='running'"
        ).fetchall()
        now = store.clock()
        for job in interrupted:
            result = INTERRUPTED
            if job["started_at"] is not None:
                elapsed = max(0.0, now - job["started_at"])
                result += f"\n\n从开始到服务恢复经过 {elapsed:.1f} 秒"
            if job["kind"] != "limits":
                result = with_task_code(result, job["message_id"])
            store.db.execute("UPDATE codex_task_runs SET finished_at=?,outcome='interrupted' WHERE message_id=?",
                             (now, job["message_id"]))
            store.db.execute(
                "UPDATE dotsandcodex_jobs SET state='result',result=?,prompt='' WHERE message_id=?",
                (result, job["message_id"]),
            )


class UnixConnection(http.client.HTTPConnection):
    def __init__(self, path, timeout=190):
        super().__init__("localhost", timeout=timeout)
        self.path = path

    def connect(self):
        conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            conn.settimeout(self.timeout)
            conn.connect(self.path)
        except OSError:
            conn.close()
            raise
        self.sock = conn


def request_codex(path, prompt, image=None):
    conn = UnixConnection(path)
    try:
        request = {"prompt": prompt}
        if image is not None:
            request["image"] = base64.b64encode(image).decode("ascii")
        body = json.dumps(request, ensure_ascii=False).encode()
        conn.request("POST", "/codex", body, {"Content-Type": "application/json"})
        response = conn.getresponse()
        payload = response.read(262145)
        if response.status != 200 or len(payload) > 262144:
            return FAILED
        reply = json.loads(payload)["reply"]
        if not isinstance(reply, str) or not reply.strip():
            return FAILED
        return "【Codex】\n" + reply
    except (OSError, ValueError, KeyError, TypeError, http.client.HTTPException):
        return FAILED
    finally:
        conn.close()


def format_limits(snapshot):
    windows = {}
    for key in ("primary", "secondary"):
        window = snapshot.get(key)
        if not isinstance(window, dict):
            continue
        duration = window.get("windowDurationMins")
        used = window.get("usedPercent")
        if type(duration) is int and type(used) in (float, int) and math.isfinite(used) and 0 <= used <= 100:
            windows[duration] = window

    lines = ["【Codex 额度】"]
    for duration, label in ((300, "5 小时限额"), (10080, "每周限额")):
        window = windows.get(duration)
        if window is None:
            lines.append(f"{label}：当前无数据")
            continue
        used = window["usedPercent"]
        line = f"{label}：已用 {used:g}%，剩余 {100 - used:g}%"
        reset = window.get("resetsAt")
        if type(reset) is int and 0 < reset < 4102444800:
            local = datetime.fromtimestamp(reset, BEIJING).strftime("%m-%d %H:%M")
            line += f"，北京时间 {local} 重置"
        lines.append(line)
    return "\n".join(lines)


def request_limits(path):
    conn = UnixConnection(path, timeout=20)
    try:
        conn.request("GET", "/limits")
        response = conn.getresponse()
        if response.status != 200:
            return LIMITS_FAILED
        snapshot = json.loads(response.read(8193))
        return format_limits(snapshot) if isinstance(snapshot, dict) else LIMITS_FAILED
    except (OSError, ValueError, OverflowError, http.client.HTTPException):
        return LIMITS_FAILED
    finally:
        conn.close()


def request_generated_image(path, prompt):
    from .media import MAX_MEDIA

    conn = UnixConnection(path)
    try:
        body = json.dumps({"prompt": prompt}, ensure_ascii=False).encode()
        conn.request("POST", "/image", body, {"Content-Type": "application/json"})
        response = conn.getresponse()
        if response.status != 200 or response.getheader("Content-Type") != "image/png":
            return None
        data = response.read(MAX_MEDIA + 1)
        return data if 0 < len(data) <= MAX_MEDIA else None
    except (OSError, http.client.HTTPException):
        return None
    finally:
        conn.close()


def queue_progress(store):
    with store.lock:
        binding = store.get_binding()
        if not binding or not binding["enabled"] or binding["status"] != "ready":
            return False
        job = store.db.execute("""
            SELECT j.message_id FROM dotsandcodex_jobs j JOIN messages m ON m.id=j.message_id
            WHERE m.account=? AND m.peer=? AND j.kind!='limits' AND j.state='running'
              AND j.started_at<=? AND j.progress_sent=0 ORDER BY j.started_at LIMIT 1
        """, (binding["id"], binding["owner"], store.clock() - PROGRESS_AFTER)).fetchone()
        if job is None:
            return False
        message_id = job["message_id"]
        store.queue_reply(message_id, with_task_code("【Codex】已接单，正在处理。", message_id),
                          reply_key=PROGRESS_REPLY_KEY, notice=True)
        with store._transaction():
            store.db.execute("UPDATE dotsandcodex_jobs SET progress_sent=1 WHERE message_id=?", (message_id,))
    return True


def tick(store, execute=None, get_limits=None, view_image=None, generate_image=None, *, lane=None):
    with store._transaction():
        binding = store.get_binding()
        if not binding or not binding["enabled"] or binding["status"] != "ready":
            return False
        job = store.db.execute("""
            SELECT j.*,m.created_at FROM dotsandcodex_jobs j JOIN messages m ON m.id=j.message_id
            WHERE j.state IN ('result', 'waiting') AND m.account=? AND m.peer=?
              AND (? IS NULL OR CASE WHEN j.kind IN ('limits','status') THEN 'quick'
                WHEN j.kind='image_generation' THEN 'image' ELSE 'project' END=?)
              AND (j.not_before IS NULL OR j.not_before<=?)
              AND (j.state='result' OR NOT EXISTS (
                SELECT 1 FROM attachments a WHERE a.id=j.image_id AND a.status IN ('pending','downloading')
              ))
              AND (j.state='result' OR j.kind!='vision' OR NOT EXISTS (
                SELECT 1 FROM dotsandcodex_jobs overview
                WHERE overview.kind='vision_auto' AND overview.image_id=j.image_id
              ))
            ORDER BY j.state='waiting', m.rowid LIMIT 1
        """, (binding["id"], binding["owner"], lane, lane, store.clock())).fetchone()
        if job is None:
            return False
        message_id = job["message_id"]
        if job["state"] == "waiting" and job["not_before"] is not None:
            resolve_delayed_image(store, message_id, binding, job["created_at"])
            return True
        if job["state"] == "waiting":
            now = store.clock()
            store.db.execute(
                "UPDATE dotsandcodex_jobs SET state='running',started_at=? WHERE message_id=?",
                (now, message_id),
            )
            store.db.execute("UPDATE codex_task_runs SET started_at=? WHERE message_id=?", (now, message_id))

    result = job["result"]
    output_attachment = job["result_attachment_id"]
    if job["state"] == "waiting":
        started = time.monotonic()
        if job["kind"] == "limits":
            result = get_limits() if get_limits else LIMITS_FAILED
        elif job["kind"] == "image_generation":
            from .artifacts import stage_bytes
            from .errors import BridgeError

            result = GENERATION_FAILED
            data = generate_image(job["prompt"]) if generate_image else None
            if data:
                try:
                    output_attachment = stage_bytes(store, data, "codex-image.png", "image")["attachment_id"]
                except BridgeError:
                    pass
                else:
                    result = "【Codex】图片已生成。"
        elif job["kind"] in ("vision", "vision_auto"):
            from .errors import BridgeError
            from .media import image_preview

            try:
                image = image_preview(store.read_attachment(job["image_id"])["data"])
            except BridgeError:
                result = VISION_FAILED
            else:
                result = view_image(job["prompt"], image) if view_image else FAILED
        else:
            result = execute(job["prompt"])
        outcome = "failed" if result in (FAILED, GENERATION_FAILED, VISION_FAILED) else "finished"
        result = with_duration(result, time.monotonic() - started)
        if job["kind"] != "limits":
            result = with_task_code(result, message_id)
        with store._transaction():
            store.db.execute(
                "UPDATE dotsandcodex_jobs SET state='result', result=?, result_attachment_id=?, prompt='' WHERE message_id=?",
                (result, output_attachment, message_id),
            )
            store.db.execute("UPDATE codex_task_runs SET finished_at=?,outcome=? WHERE message_id=?",
                             (store.clock(), outcome, message_id))
    reply_key = {"vision_auto": IMAGE_OVERVIEW_REPLY_KEY,
                 "image_generation": GENERATED_IMAGE_REPLY_KEY}.get(job["kind"], REPLY_KEY)
    receipt = store.queue_reply(message_id, result, reply_key=reply_key, notice=True, attachment_id=output_attachment)
    with store._transaction():
        if receipt:
            store.db.execute("UPDATE codex_task_runs SET reply_id=? WHERE message_id=?", (receipt.get("reply_id"), message_id))
        store.db.execute("DELETE FROM dotsandcodex_jobs WHERE message_id=?", (message_id,))
    return True
