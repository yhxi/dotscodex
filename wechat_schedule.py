"""Durable owner schedules for Dot, Codex and prepared WeChat images."""

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone


COMMAND = re.compile(r"/定时(?:\s+([0-9]{1,5})\s*分钟\s+(.+))?", re.DOTALL)
REQUEST = re.compile(r"(?:请(?:你)?\s*)?([0-9]{1,5})\s*分钟后\s*([给帮为替]我.*)", re.DOTALL)
PREFIX = re.compile(r"(?:(?:请|你)?(?:给我|帮我)?(?:添加|加|创建|安排|设置|设)(?:一条|一个)?(?:自动化|定时)(?:任务|提醒)|/定时)\s*[，,：:]?\s*")
WALL_TIME = re.compile(
    r"(今天|明天|明早|每周[一二三四五六日天])\s*(上午|早上|中午|下午|晚上)?\s*([0-9]{1,2})\s*"
    r"(?:[:：]\s*([0-9]{1,2})|[点时]\s*(?:(半)|([0-9]{1,2})\s*分)?)"
)
CANCEL = re.compile(r"(?:/定时\s+取消|取消定时)\s+([0-9a-f]{10})", re.IGNORECASE)
WEEKDAYS = {"一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5, "日": 6, "天": 6}
WEEK = 7 * 86400
USAGE = "【定时】请写明具体时间和任务。例如：/定时 30分钟 c 检查项目；明天上午9点给我发进度；每周一上午10点半给我发 GitHub 周榜。"
BEIJING = timezone(timedelta(hours=8))


@dataclass(frozen=True)
class Request:
    action: str
    prompt: str = ""
    minutes: int | None = None
    wall_time: tuple | None = None


def route(text):
    text = text.strip()
    if text in ("/定时 列表", "查看定时", "定时列表"):
        return Request("list")
    cancel = CANCEL.fullmatch(text)
    if cancel:
        return Request("cancel", cancel[1].lower())
    match = COMMAND.fullmatch(text) or REQUEST.fullmatch(text)
    if match:
        minutes, prompt = match.groups()
        return Request("schedule", (prompt or "").strip(), int(minutes or 0))

    prefix = PREFIX.match(text)
    remaining = text[prefix.end():] if prefix else text
    remaining = re.sub(r"^以后\s*", "", remaining, count=1)
    match = WALL_TIME.search(remaining) if prefix else WALL_TIME.match(remaining)
    if match:
        day, period, hour, colon_minutes, half, point_minutes = match.groups()
        after = remaining[match.end():].strip(" ，,：:")
        if after.startswith("多"):
            return Request("schedule")
        action = re.match(r"(?:执行|给我|帮我|提醒我|发送|发给我|发|c(?:\s|[:：])|/codex\s)", after)
        if not prefix and not day.startswith("每周") and after and not action:
            return None
        before = remaining[:match.start()].strip(" ，,：:")
        task = re.sub(r"^执行\s*[：:]?\s*", "", after, count=1).strip()
        return Request("schedule", before or task, wall_time=(day, period, int(hour), int(colon_minutes or point_minutes or (30 if half else 0))))
    if prefix or remaining.startswith(("明天几点", "明早几点")) or re.match(r"^每周[一二三四五六日天]\s*几点", remaining):
        return Request("schedule")
    return None


def schedule_time(request, now):
    if request.minutes is not None:
        return (now + request.minutes * 60, None) if 1 <= request.minutes <= 10080 else (None, None)
    if request.wall_time is None:
        return None, None
    day, period, hour, minute = request.wall_time
    if hour >= 24 or minute >= 60 or (period and not 1 <= hour <= 12):
        return None, None
    if period in ("下午", "晚上") and hour < 12:
        hour += 12
    current = datetime.fromtimestamp(now, BEIJING)
    due = current.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if day.startswith("每周"):
        due += timedelta(days=(WEEKDAYS[day[-1]] - current.weekday()) % 7)
        if due <= current:
            due += timedelta(days=7)
        return due.timestamp(), WEEK
    if day in ("明天", "明早"):
        due += timedelta(days=1)
    return (due.timestamp(), None) if due > current else (None, None)


def setup(store):
    with store._transaction():
        store.db.execute("""
            CREATE TABLE IF NOT EXISTS wechat_scheduled_tasks (
                message_id TEXT PRIMARY KEY,
                account TEXT NOT NULL,
                peer TEXT NOT NULL,
                due_at REAL NOT NULL,
                prompt TEXT,
                confirmation TEXT NOT NULL,
                confirmed INTEGER NOT NULL DEFAULT 0
            )
        """)
        columns = {row[1] for row in store.db.execute("PRAGMA table_info(wechat_scheduled_tasks)")}
        for name, schema in (("target", "TEXT NOT NULL DEFAULT 'dot'"), ("interval_seconds", "INTEGER"),
                             ("attachment_id", "TEXT")):
            if name not in columns:
                store.db.execute(f"ALTER TABLE wechat_scheduled_tasks ADD COLUMN {name} {schema}")


def schedule_code(message_id):
    return message_id.removeprefix("msg_")[:10]


def due_label(timestamp):
    return datetime.fromtimestamp(timestamp, BEIJING).strftime("%m月%d日 %H:%M")


def list_tasks(store, account, peer):
    rows = store.db.execute("""
        SELECT message_id,due_at,prompt,target,interval_seconds FROM wechat_scheduled_tasks
        WHERE account=? AND peer=? AND prompt IS NOT NULL ORDER BY due_at,rowid LIMIT 21
    """, (account, peer)).fetchall()
    if not rows:
        return "【定时】目前没有待执行任务。"
    labels = {"dot": "小D", "codex": "Codex", "attachment": "图片推送"}
    lines = ["【定时】待执行任务（北京时间）"]
    for row in rows[:20]:
        task = " ".join(row["prompt"].split())[:80]
        repeat = " · 每周" if row["interval_seconds"] else ""
        lines.append(f"{schedule_code(row['message_id'])} · {due_label(row['due_at'])} · {labels[row['target']]}{repeat}\n{task}")
    if len(rows) > 20:
        lines.append("当前显示最早的 20 条。")
    return "\n\n".join(lines)


def cancel_task(store, account, peer, code):
    rows = store.db.execute("""
        SELECT message_id FROM wechat_scheduled_tasks WHERE account=? AND peer=? AND prompt IS NOT NULL
        AND substr(message_id,5,10)=? LIMIT 2
    """, (account, peer, code)).fetchall()
    if len(rows) != 1:
        return "【定时】找不到唯一的待执行任务，请用「/定时 列表」查看。"
    store.db.execute("DELETE FROM wechat_scheduled_tasks WHERE message_id=?", (rows[0]["message_id"],))
    return f"【定时】已取消任务 {code}。"


def enqueue(store, message_id, account, peer, request, has_attachments):
    """Persist the job with the inbound message and its poll cursor."""
    from . import codex_queue

    now = store.clock()
    due_at, interval = schedule_time(request, now)
    target = "dot"
    prompt = None
    if has_attachments:
        confirmation = "【定时】请单独发送文字任务，不要带附件或引用。"
    elif request.action == "list":
        confirmation = list_tasks(store, account, peer)
    elif request.action == "cancel":
        confirmation = cancel_task(store, account, peer, request.prompt)
    elif due_at is None or not request.prompt or len(request.prompt.encode()) > 60000:
        confirmation = USAGE
    else:
        codex_prompt = codex_queue.route(request.prompt)
        if codex_prompt is not None and not getattr(store, "dotsandcodex_enabled", False):
            confirmation = "【定时】当前 Codex 执行入口尚未启用。"
        elif codex_prompt == "":
            confirmation = USAGE
        else:
            target = "codex" if codex_prompt is not None else "dot"
            prompt = request.prompt if codex_prompt is None else codex_prompt
            who = "Codex" if target == "codex" else "小D"
            repeat = "每周重复，首次" if interval else "单次，"
            code = schedule_code(message_id)
            confirmation = f"【定时】已安排（{repeat}北京时间 {due_label(due_at)}）。届时交给{who}，结果回到微信。\n任务编号：{code}"
    store.db.execute(
        """INSERT INTO wechat_scheduled_tasks(message_id,account,peer,due_at,prompt,confirmation,target,interval_seconds)
           VALUES(?,?,?,?,?,?,?,?)""",
        (message_id, account, peer, due_at or now, prompt, confirmation, target, interval),
    )
    store.db.execute("UPDATE message_work SET state='completed',updated_at=? WHERE message_id=?", (now, message_id))


def schedule_attachment(store, due_at, text, attachment_id, key):
    """Queue one prepared image for the currently bound WeChat conversation."""
    from .store import _opaque_id

    with store._transaction():
        now = store.clock()
        if due_at <= now:
            raise ValueError("delivery time must be in the future")
        binding = store.get_binding()
        store.read_attachment(attachment_id)
        owner = (binding["id"], binding["owner"])
        source = "wechat-scheduled-image:" + key
        identifier = _opaque_id(*owner, source)
        if store.db.execute("SELECT 1 FROM messages WHERE id=?", (identifier,)).fetchone():
            return identifier
        store.db.execute("""
            INSERT INTO messages(id,account,peer,source_id,text,created_at,context_token)
            VALUES(?,?,?,?,?,?,NULL)
        """, (identifier, *owner, source, "[预约图片推送]", now))
        store._ensure_work(identifier)
        store.db.execute("UPDATE message_work SET state='completed',updated_at=? WHERE message_id=?", (now, identifier))
        store.db.execute("""
            INSERT INTO wechat_scheduled_tasks(message_id,account,peer,due_at,prompt,confirmation,confirmed,target,attachment_id)
            VALUES(?,?,?,?,?,'',1,'attachment',?)
        """, (identifier, *owner, due_at, text, attachment_id))
        return identifier


def tick(store):
    from .store import _opaque_id

    with store._transaction():
        binding = store.get_binding()
        if not binding or not binding["enabled"] or binding["status"] != "ready":
            return False
        owner = (binding["id"], binding["owner"])
        now = store.clock()
        codex_enabled = bool(getattr(store, "dotsandcodex_enabled", False))
        task = store.db.execute("""
            SELECT * FROM wechat_scheduled_tasks WHERE account=? AND peer=? AND confirmed=1 AND due_at<=?
            AND (target!='codex' OR ?)
            ORDER BY due_at,rowid LIMIT 1
        """, (*owner, now, codex_enabled)).fetchone()
        if task and task["target"] != "attachment":
            source = "wechat-scheduled:" + task["message_id"]
            interval = task["interval_seconds"]
            if interval:
                source += f":{int(task['due_at'])}"
            message_id = _opaque_id(*owner, source)
            text = "[Codex]" if task["target"] == "codex" else "这是我在微信预约的任务，现在请执行，并把结果回复到微信。\n\n" + task["prompt"]
            store.db.execute("""
                INSERT INTO messages(id,account,peer,source_id,text,created_at,context_token)
                VALUES(?,?,?,?,?,?,NULL)
            """, (message_id, *owner, source, text, now))
            store._ensure_work(message_id)
            if task["target"] == "codex":
                from . import codex_queue

                prompt = task["prompt"]
                codex_queue.enqueue(store, message_id, prompt, False, limits=codex_queue.is_limits_query(prompt),
                                    generate=codex_queue.image_generation_prompt(prompt) is not None)
            if interval:
                next_due = task["due_at"] + (int((now - task["due_at"]) // interval) + 1) * interval
                store.db.execute("UPDATE wechat_scheduled_tasks SET due_at=? WHERE message_id=?", (next_due, task["message_id"]))
            else:
                store.db.execute("DELETE FROM wechat_scheduled_tasks WHERE message_id=?", (task["message_id"],))
            return True
        if task is None:
            task = store.db.execute("""
                SELECT * FROM wechat_scheduled_tasks WHERE account=? AND peer=? AND confirmed=0 ORDER BY rowid LIMIT 1
            """, owner).fetchone()
    if task is None:
        return False

    message_id = task["message_id"]
    if task["target"] == "attachment" and task["confirmed"]:
        return send_prepared_attachment(store, task)
    store.queue_reply(message_id, task["confirmation"], reply_key="wechat-schedule-confirmation")
    with store._transaction():
        if task["prompt"] is None:
            store.db.execute("DELETE FROM wechat_scheduled_tasks WHERE message_id=?", (message_id,))
        else:
            store.db.execute("UPDATE wechat_scheduled_tasks SET confirmed=1 WHERE message_id=?", (message_id,))
    return True


def send_prepared_attachment(store, task):
    message_id = task["message_id"]
    with store.lock:
        # Cancellation and release must not cross between the check and queuing the reply.
        if not store.db.execute("SELECT 1 FROM wechat_scheduled_tasks WHERE message_id=?", (message_id,)).fetchone():
            return False
        store.queue_reply(message_id, task["prompt"], reply_key="wechat-scheduled-image",
                          attachment_id=task["attachment_id"], notice=True)
        with store._transaction():
            store.db.execute("DELETE FROM wechat_scheduled_tasks WHERE message_id=?", (message_id,))
    return True
