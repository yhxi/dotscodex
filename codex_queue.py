"""Durable delivery from the bridge's private SQLite store to the Codex service."""

import base64
import http.client
import json
import os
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
INTERRUPTED = "【Codex】服务在任务完成前重启了。若任务可能写入文件，请先核对工作区，再决定是否重新提交。"
FAILED = "【Codex】任务未完成。请检查 VPS 上的 Codex 登录和服务状态。"
LIMITS_FAILED = "【Codex 额度】查询服务暂不可用，请稍后再发「额度」。"
LIMITS_TIMEOUT = "【Codex 额度】查询超时，请稍后再发「额度」。"
LIMITS_LOGIN = "【Codex 额度】需要在 VPS 登录对应的 ChatGPT 账号后再查询。"
LIMITS_BUSY = "【Codex 额度】查询服务正忙，请稍后再发「额度」。"
LIMITS_HTTP_ERRORS = {401: LIMITS_LOGIN, 429: LIMITS_BUSY, 504: LIMITS_TIMEOUT}
TIMEOUT = "【Codex】任务执行超时。项目任务可能已经写入文件，请先核对工作区。"
OUTCOME_LABELS = {"failed": "执行失败", "interrupted": "执行中断", "timed_out": "执行超时"}
OUTCOME_LABELS.update(expired="已过期跳过", cancelled="已取消", rejected="队列已满")
DELIVERY_LABELS = {"accepted": "微信接口已接收", "context_required": "等待微信会话刷新",
                   "failed": "发送失败", "uncertain": "送达待核对", "auth_required": "微信需重新授权"}
PROJECT_SOCKET_TIMEOUT = 1860
LANES = {"prompt": "project", "vision": "vision", "vision_auto": "vision", "image_generation": "image", "limits": "quick"}
LANE_CAPACITY = {"project": 8, "vision": 8, "image": 4, "quick": 8}
LANE_SQL = "CASE WHEN j.kind IN ('limits','status') THEN 'quick' WHEN j.kind='image_generation' THEN 'image' WHEN j.kind IN ('vision','vision_auto') THEN 'vision' ELSE 'project' END"
EXPIRED = "【Codex】超过预约截止时间，已跳过。"
SHORT_COMMAND = re.compile(r"c(?::(?![/\\])|：|\s+)(.*)", re.DOTALL)
IMAGE_REORDER_SECONDS = 3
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
        if "expires_at" not in columns:
            store.db.execute("ALTER TABLE dotsandcodex_jobs ADD COLUMN expires_at REAL")
        if "durable" not in columns:
            store.db.execute("ALTER TABLE dotsandcodex_jobs ADD COLUMN durable INTEGER NOT NULL DEFAULT 0")
        store.db.execute("""
            CREATE TABLE IF NOT EXISTS codex_task_runs (
                message_id TEXT PRIMARY KEY REFERENCES messages(id) ON DELETE CASCADE,
                kind TEXT NOT NULL, queued_at REAL NOT NULL, started_at REAL, finished_at REAL,
                outcome TEXT, reply_id TEXT
            )
        """)
        run_columns = {column[1] for column in store.db.execute("PRAGMA table_info(codex_task_runs)")}
        for name, schema in (("summary", "TEXT"), ("failure_reason", "TEXT"), ("hidden", "INTEGER NOT NULL DEFAULT 0")):
            if name not in run_columns:
                store.db.execute(f"ALTER TABLE codex_task_runs ADD COLUMN {name} {schema}")
        store.db.execute("""
            INSERT OR IGNORE INTO codex_task_runs(message_id,kind,queued_at,started_at,finished_at,outcome)
            SELECT j.message_id,j.kind,m.created_at,j.started_at,
                   CASE WHEN j.state='result' THEN ? END,
                   CASE WHEN j.state='result' THEN 'finished' END
            FROM dotsandcodex_jobs j JOIN messages m ON m.id=j.message_id
            WHERE j.kind IN ('prompt','image_generation','vision','vision_auto')
              AND (j.state!='result' OR j.started_at IS NOT NULL)
        """, (store.clock(),))


TASK_SUMMARIES = {
    "prompt": "执行你发来的项目指令",
    "vision": "回答你对附件图片的提问",
    "vision_auto": "收到图片后自动读图（旧规则）",
    "image_generation": "按你发来的指令生成图片",
    "limits": "查询执行额度",
}
IMAGE_FAILURES = {
    400: "执行器拒绝了图片请求，请检查格式或大小。",
    401: "执行器需要重新登录。",
    403: "执行器没有执行这项请求的权限。",
    429: "执行器繁忙或达到限额，请稍后重试。",
    502: "图片执行失败，执行器未提供更详细的原因。",
    503: "图片执行器暂时不可用。",
    504: "图片执行超时。",
}


class ImageTaskError(RuntimeError):
    """Fixed, user-safe description of an image task failure."""


def summarize_task(kind, prompt):
    summary = TASK_SUMMARIES.get(kind, "处理任务")
    if kind in ("prompt", "image_generation", "vision") and prompt:
        excerpt = " ".join(prompt.split())
        summary += " · " + excerpt[:44] + ("…" if len(excerpt) > 44 else "")
    return summary


def attachment_reason(error):
    return {
        "attachment_expired": "原图已过期，请重新发送。",
        "unknown_owner_attachment": "找不到原图，请重新发送。",
        "attachment_pending": "原图尚未下载完成。",
        "media_too_large": "附件太大，无法处理。",
        "media_cache_full": "图片缓存已满，无法保存生成结果。",
        "media_invalid": "图片格式无效或内容已损坏。",
    }.get(error.code, "无法读取或保存图片附件。")


def image_http_reason(status):
    return IMAGE_FAILURES.get(status, f"图片执行器返回 HTTP {status}。")


def run_image_task(store, job, view_image, generate_image):
    from .artifacts import stage_bytes
    from .errors import BridgeError
    from .media import image_preview

    generating = job["kind"] == "image_generation"
    try:
        if generating:
            data = generate_image(job["prompt"]) if generate_image else None
            if not data:
                raise ImageTaskError("执行器没有返回生成图片。")
            try:
                attachment_id = stage_bytes(store, data, "generated-image.png", "image")["attachment_id"]
            except BridgeError as error:
                raise ImageTaskError(attachment_reason(error)) from error
            return "图片已生成。", attachment_id, None

        image = image_preview(store.read_attachment(job["image_id"])["data"])
        result = view_image(job["prompt"], image) if view_image else None
        if not result or result.startswith(FAILED):
            raise ImageTaskError("图片执行失败，执行器未提供更详细的原因。")
        return result, None, None
    except BridgeError as error:
        reason = attachment_reason(error)
    except ImageTaskError as error:
        reason = str(error)
    return ("图片生成失败。" if generating else "图片读取失败。") + "\n原因：" + reason, None, reason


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
    if prompt is None and os.environ.get("DOTSANDCODEX_DOT_IMAGES") == "1":
        return None
    prompt = text.strip() if prompt is None else prompt
    return prompt if IMAGE_GENERATION.match(prompt) else None


def task_status_code(text):
    match = TASK_STATUS.fullmatch(text.strip())
    return (match[1] or "").lower() if match else None


def task_code(message_id):
    return message_id.removeprefix("msg_")[:10]


def with_task_code(result, message_id):
    return f"{result}\n任务编号：{task_code(message_id)}"


def reported_task_id(store, message_id):
    if getattr(store, "wechat_schedule_enabled", False):
        row = store.db.execute("SELECT schedule_id FROM wechat_schedule_runs WHERE message_id=?", (message_id,)).fetchone()
        if row:
            return row["schedule_id"]
    return message_id


def task_status_text(store, binding, code, *, include_schedules=False):
    scheduled = None
    if include_schedules:
        from . import wechat_schedule

        scheduled = wechat_schedule.status_text(store, binding["id"], binding["owner"], code)
        if code and scheduled:
            return scheduled
        if not store.db.execute("SELECT 1 FROM sqlite_master WHERE name='codex_task_runs'").fetchone():
            return scheduled or ("【任务】找不到这条任务。" if code else "【任务】目前没有任务记录。")
    recent_filter = """AND (?!='' OR NOT EXISTS (
        SELECT 1 FROM wechat_schedule_runs h WHERE h.message_id=m.id
    ))""" if include_schedules else ""
    rows = store.db.execute("""
        SELECT t.*,r.status AS delivery FROM codex_task_runs t JOIN messages m ON m.id=t.message_id
        LEFT JOIN replies r ON r.client_id=t.reply_id
        WHERE m.account=? AND m.peer=? AND t.hidden=0 AND (?='' OR substr(m.id,5,10)=?)
    """ + recent_filter + " ORDER BY t.queued_at DESC,m.rowid DESC LIMIT 5",
        (binding["id"], binding["owner"], code, code, *([code] if include_schedules else []))).fetchall()
    if not rows or (code and len(rows) != 1):
        return scheduled or ("【任务】找不到这条任务。发 /任务 查看近期任务。" if code else "【任务】目前没有任务记录。")
    output = [scheduled, "【任务状态】"] if scheduled else ["【任务状态】"]
    now = store.clock()
    for row in rows:
        queued, started, finished = row["queued_at"], row["started_at"], row["finished_at"]
        if finished is not None:
            state = OUTCOME_LABELS.get(row["outcome"], "执行完成")
        else:
            state = "执行中" if started is not None else "排队中"
        timing = f"排队 {max(0.0, (started if started is not None else now) - queued):.1f} 秒"
        if started is not None:
            timing += f" · 执行 {max(0.0, (finished if finished is not None else now) - started):.1f} 秒"
        if row["delivery"]:
            state += " · " + DELIVERY_LABELS.get(row["delivery"], "等待发送")
        elif finished is not None:
            state += " · 等待发送"
        summary = row["summary"] or TASK_SUMMARIES.get(row["kind"], "处理任务")
        detail = f"{task_code(row['message_id'])} · {state}\n内容：{summary}"
        if row["failure_reason"]:
            detail += "\n原因：" + row["failure_reason"]
        output.append(detail + "\n" + timing)
    return "\n\n".join(output)


def enqueue_status(store, message_id, binding, code):
    result = task_status_text(store, binding, code)
    store.db.execute("INSERT INTO dotsandcodex_jobs(message_id,prompt,state,result,kind) VALUES(?,'','result',?,'status')",
                     (message_id, result))
    store.db.execute("UPDATE message_work SET state='completed',updated_at=? WHERE message_id=?",
                     (store.clock(), message_id))


def task_action(store, account, peer, code, action):
    has_runs = store.db.execute("SELECT 1 FROM sqlite_master WHERE name='codex_task_runs'").fetchone()
    origins = store.db.execute("SELECT id FROM messages WHERE account=? AND peer=? AND substr(id,5,10)=? LIMIT 2",
                               (account, peer, code)).fetchall()
    if len(origins) != 1:
        return "【任务】找不到唯一的任务编号。"
    original = origins[0]["id"]
    recent = store.db.execute("""
        SELECT message_id,target FROM wechat_schedule_runs WHERE schedule_id=? AND message_id IS NOT NULL
        ORDER BY due_at DESC LIMIT 1
    """, (original,)).fetchone()
    message_id = recent["message_id"] if recent else original
    if action == "cancel_run":
        if not has_runs or (recent and recent["target"] != "codex"):
            return "【任务】没有可取消的 Codex 排队任务。预约请用 /定时 取消。"
        changed = store.db.execute("DELETE FROM dotsandcodex_jobs WHERE message_id=? AND state='waiting'",
                                   (message_id,)).rowcount
        if not changed:
            return "【任务】当前没有可取消的排队任务。"
        store.db.execute("UPDATE codex_task_runs SET finished_at=?,outcome='cancelled' WHERE message_id=?",
                         (store.clock(), message_id))
        return with_task_code("【任务】已取消排队任务。", original)
    if has_runs:
        saved = store.db.execute("""
            SELECT COALESCE(r.text,j.result) AS text FROM codex_task_runs t
            LEFT JOIN replies r ON r.client_id=t.reply_id
            LEFT JOIN dotsandcodex_jobs j ON j.message_id=t.message_id AND j.state='result'
            WHERE t.message_id=?
        """, (message_id,)).fetchone()
        if saved and saved["text"]:
            return saved["text"][:30000]
    if recent and recent["target"] != "codex":
        reply = store.db.execute("""
            SELECT text FROM replies WHERE message_id=? AND final=1 AND (is_notice=0 OR attachment_id IS NOT NULL)
            ORDER BY rowid DESC LIMIT 1
        """, (message_id,)).fetchone()
        if reply and reply["text"]:
            return reply["text"][:30000]
    return "【任务】暂无可取回的文字结果。发 /任务 编号查询状态。"


def enqueue(store, message_id, prompt, has_attachments, *, limits=False, image_id=None, not_before=None,
            generate=False, track_limits=False, expires_at=None):
    """Called inside the same transaction that persists the inbound cursor."""
    kind = "limits" if limits else "prompt"
    if image_id or not_before is not None:
        kind = "vision"
    elif generate:
        kind = "image_generation"
    result = None
    if has_attachments:
        result = "没有找到可读取的图片。请引用图片后再发指令，或单独发送文字指令。"
    elif image_id and not prompt:
        kind = "vision_auto"
        prompt = IMAGE_OVERVIEW_PROMPT
    elif not prompt and not limits:
        result = "【Codex】用法：c 查看当前项目的 README，也可以用 c:、c：或 /codex。"
    rejected = False
    if result is None:
        lane = LANES[kind]
        count = store.db.execute(f"""
            SELECT count(*) FROM dotsandcodex_jobs j JOIN messages m ON m.id=j.message_id
            JOIN messages inbound ON inbound.id=? AND inbound.account=m.account AND inbound.peer=m.peer
            WHERE j.state IN ('waiting','running') AND {LANE_SQL}=?
        """, (message_id, lane)).fetchone()[0]
        if count >= LANE_CAPACITY[lane]:
            rejected = True
            result = with_task_code("【Codex】此类任务的队列已满，请等前面的任务完成。", reported_task_id(store, message_id))
    store.db.execute(
        "INSERT INTO dotsandcodex_jobs(message_id,prompt,state,result,kind,image_id,not_before,expires_at) VALUES(?,?,?,?,?,?,?,?)",
        (message_id, prompt if result is None else "", "result" if result else "waiting", result,
         "status" if rejected else kind, None if rejected else image_id, None if rejected else not_before, expires_at),
    )
    if (result is None or rejected) and (kind != "limits" or track_limits):
        now = store.clock()
        store.db.execute("INSERT INTO codex_task_runs(message_id,kind,queued_at,finished_at,outcome) VALUES(?,?,?,?,?)",
                         (message_id, kind, now, now if rejected else None, "rejected" if rejected else None))
    store.db.execute("UPDATE codex_task_runs SET summary=? WHERE message_id=?",
                     (summarize_task(kind, prompt), message_id))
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
            "SELECT message_id,started_at,kind FROM dotsandcodex_jobs WHERE state='running' AND durable=0"
        ).fetchall()
        now = store.clock()
        for job in interrupted:
            result = INTERRUPTED
            if job["started_at"] is not None:
                elapsed = max(0.0, now - job["started_at"])
                result += f"\n\n从开始到服务恢复经过 {elapsed:.1f} 秒"
            if job["kind"] != "limits":
                result = with_task_code(result, reported_task_id(store, job["message_id"]))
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
    conn = UnixConnection(path, timeout=PROJECT_SOCKET_TIMEOUT if image is None else 190)
    try:
        request = {"prompt": prompt}
        if image is not None:
            request["image"] = base64.b64encode(image).decode("ascii")
        body = json.dumps(request, ensure_ascii=False).encode()
        conn.request("POST", "/codex", body, {"Content-Type": "application/json"})
        response = conn.getresponse()
        if image is not None and response.status != 200:
            raise ImageTaskError(image_http_reason(response.status))
        payload = response.read(262145)
        if len(payload) > 262144 or response.status not in (200, 502, 504):
            return FAILED
        reply = json.loads(payload)["reply"]
        if not isinstance(reply, str) or not reply.strip():
            return FAILED
        if response.status == 504:
            return "【Codex】读图超时。" if image is not None else TIMEOUT + "\n\n" + reply
        if response.status == 502:
            return FAILED + "\n\n" + reply
        return "【Codex】\n" + reply
    except TimeoutError:
        if image is not None:
            raise ImageTaskError("图片执行超时。") from None
        return TIMEOUT
    except OSError:
        if image is not None:
            raise ImageTaskError("无法连接图片执行器。") from None
        return FAILED
    except (ValueError, KeyError, TypeError, http.client.HTTPException):
        if image is not None:
            raise ImageTaskError("图片执行器返回的数据无法读取。") from None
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
        if type(duration) is int and type(used) in (float, int) and 0 <= used <= 100:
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
            return LIMITS_HTTP_ERRORS.get(response.status, LIMITS_FAILED)
        payload = response.read(8193)
        if len(payload) > 8192:
            return LIMITS_FAILED
        snapshot = json.loads(payload)
        if not isinstance(snapshot, dict) or not ("primary" in snapshot or "secondary" in snapshot):
            return LIMITS_FAILED
        return format_limits(snapshot)
    except TimeoutError:
        return LIMITS_TIMEOUT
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
        if response.status != 200:
            raise ImageTaskError(image_http_reason(response.status))
        if response.getheader("Content-Type") != "image/png":
            raise ImageTaskError("执行器返回的内容不是 PNG 图片。")
        data = response.read(MAX_MEDIA + 1)
        if not 0 < len(data) <= MAX_MEDIA:
            raise ImageTaskError("生成图片为空或超过大小限制。")
        return data
    except TimeoutError:
        raise ImageTaskError("图片执行超时。") from None
    except OSError:
        raise ImageTaskError("无法连接图片执行器。") from None
    except http.client.HTTPException:
        raise ImageTaskError("图片执行器返回的数据无法读取。") from None
    finally:
        conn.close()


def request_project_job(path, job):
    conn = UnixConnection(path, timeout=5)
    try:
        body = json.dumps({"prompt": job["prompt"], "expires_at": job["expires_at"] or 0}, ensure_ascii=False).encode()
        conn.request("POST", "/jobs/" + job["message_id"], body, {"Content-Type": "application/json"})
        response = conn.getresponse()
        if response.status == 500:
            return "interrupted", "【Codex】运行器任务记录无法读取。若任务可能写入文件，请先核对工作区。"
        if response.status in (400, 404, 405, 409):
            return "failed", "【Codex】运行器不可受理该任务，请检查运行器版本或任务记录。"
        if response.status != 200:
            return None
        receipt = json.loads(response.read(262145))
        outcome = receipt["outcome"]
        if outcome == "running":
            return None
        if outcome not in ("finished", "failed", "timed_out", "interrupted", "expired"):
            return None
        reply = receipt.get("reply") or ""
        if not isinstance(reply, str):
            return None
        heading = {"finished": "【Codex】", "failed": FAILED, "timed_out": TIMEOUT,
                   "interrupted": INTERRUPTED, "expired": EXPIRED}[outcome]
        return outcome, heading + ("\n\n" + reply if reply else "")
    except (OSError, ValueError, KeyError, TypeError, http.client.HTTPException):
        return None
    finally:
        conn.close()


def queue_progress(store):
    with store.lock:
        binding = store.get_binding()
        if not binding or not binding["enabled"] or binding["status"] != "ready":
            return False
        cutoff = store.clock() - PROGRESS_AFTER
        job = store.db.execute("""
            SELECT j.message_id,j.state FROM dotsandcodex_jobs j JOIN messages m ON m.id=j.message_id
            JOIN codex_task_runs t ON t.message_id=j.message_id
            WHERE m.account=? AND m.peer=? AND j.kind!='limits' AND j.progress_sent=0
              AND ((j.state='running' AND j.started_at<=?) OR (j.kind='prompt' AND j.state='waiting' AND t.queued_at<=?))
            ORDER BY t.queued_at LIMIT 1
        """, (binding["id"], binding["owner"], cutoff, cutoff)).fetchone()
        if job is None:
            return False
        message_id = job["message_id"]
        text = "【Codex】已接单，正在处理。" if job["state"] == "running" else "【Codex】已接单，正在排队。"
        store.queue_reply(message_id, with_task_code(text, reported_task_id(store, message_id)),
                          reply_key=PROGRESS_REPLY_KEY, notice=True)
        with store._transaction():
            store.db.execute("UPDATE dotsandcodex_jobs SET progress_sent=1 WHERE message_id=?", (message_id,))
    return True


def tick(store, execute=None, get_limits=None, view_image=None, generate_image=None, *, lane=None, execute_job=None):
    with store._transaction():
        binding = store.get_binding()
        if not binding or not binding["enabled"] or binding["status"] != "ready":
            return False
        now = store.clock()
        job = store.db.execute(f"""
            SELECT j.*,m.created_at FROM dotsandcodex_jobs j JOIN messages m ON m.id=j.message_id
            WHERE (j.state IN ('result','waiting') OR (? AND j.state='running' AND j.durable=1))
              AND m.account=? AND m.peer=? AND (? IS NULL OR {LANE_SQL}=?)
              AND (j.not_before IS NULL OR j.not_before<=?)
              AND (j.state!='waiting' OR j.expires_at<? OR (NOT EXISTS (
                SELECT 1 FROM attachments a WHERE a.id=j.image_id AND a.status IN ('pending','downloading')
              ) AND (j.kind!='vision' OR NOT EXISTS (
                SELECT 1 FROM dotsandcodex_jobs overview
                WHERE overview.kind='vision_auto' AND overview.image_id=j.image_id
              ))))
            ORDER BY CASE j.state WHEN 'result' THEN 0 WHEN 'running' THEN 1 ELSE 2 END,m.rowid LIMIT 1
        """, (execute_job is not None, binding["id"], binding["owner"], lane, lane, now, now)).fetchone()
        if job is None:
            return False
        message_id = job["message_id"]
        if job["state"] == "waiting" and job["not_before"] is not None:
            resolve_delayed_image(store, message_id, binding, job["created_at"])
            return True
        expired = job["state"] == "waiting" and job["expires_at"] is not None and now > job["expires_at"]
        durable = not expired and job["kind"] == "prompt" and execute_job is not None
        if job["state"] == "waiting" and not expired:
            store.db.execute(
                "UPDATE dotsandcodex_jobs SET state='running',started_at=?,durable=? WHERE message_id=?",
                (now, durable, message_id),
            )
            store.db.execute("UPDATE codex_task_runs SET started_at=? WHERE message_id=?", (now, message_id))

    result = job["result"]
    failure_reason = None
    output_attachment = job["result_attachment_id"]
    if job["state"] != "result":
        started = time.monotonic() if not durable and not expired else None
        outcome = "finished"
        if expired:
            outcome, result = "expired", EXPIRED
        elif durable:
            receipt = execute_job(job)
            if receipt is None:
                return False
            outcome, result = receipt
        elif job["kind"] == "limits":
            result = get_limits() if get_limits else LIMITS_FAILED
        elif job["kind"] in ("image_generation", "vision", "vision_auto"):
            result, output_attachment, failure_reason = run_image_task(store, job, view_image, generate_image)
        else:
            result = execute(job["prompt"])
        if started is not None:
            if result.startswith(TIMEOUT) or result in ("【Codex】读图超时。", LIMITS_TIMEOUT):
                outcome = "timed_out"
            elif failure_reason or result.startswith(FAILED) or result in (
                GENERATION_FAILED, VISION_FAILED, LIMITS_FAILED, LIMITS_LOGIN, LIMITS_BUSY
            ):
                outcome = "failed"
            result = with_duration(result, time.monotonic() - started)
        elif durable:
            result = with_duration(result, store.clock() - (job["started_at"] or now))
        with store._transaction():
            reported_id = reported_task_id(store, message_id)
            if job["kind"] != "limits" or reported_id != message_id:
                result = with_task_code(result, reported_id)
            store.db.execute(
                "UPDATE dotsandcodex_jobs SET state='result', result=?, result_attachment_id=?, prompt='' WHERE message_id=?",
                (result, output_attachment, message_id),
            )
            store.db.execute("UPDATE codex_task_runs SET finished_at=?,outcome=?,failure_reason=? WHERE message_id=?",
                             (store.clock(), outcome, failure_reason, message_id))
    reply_key = {"vision_auto": IMAGE_OVERVIEW_REPLY_KEY,
                 "image_generation": GENERATED_IMAGE_REPLY_KEY}.get(job["kind"], REPLY_KEY)
    receipt = store.queue_reply(message_id, result, reply_key=reply_key, notice=True, attachment_id=output_attachment)
    with store._transaction():
        if receipt:
            store.db.execute("UPDATE codex_task_runs SET reply_id=? WHERE message_id=?", (receipt.get("reply_id"), message_id))
        store.db.execute("DELETE FROM dotsandcodex_jobs WHERE message_id=?", (message_id,))
    return True
