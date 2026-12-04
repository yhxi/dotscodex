"""Schedule an owner message for later delivery to Dot's regular inbox."""

import re
from datetime import datetime, timedelta, timezone


COMMAND = re.compile(r"/定时(?:\s+([0-9]{1,5})\s*分钟\s+(.+))?", re.DOTALL)
REQUEST = re.compile(r"(?:请(?:你)?\s*)?([0-9]{1,5})\s*分钟后\s*([给帮为替]我.*)", re.DOTALL)
USAGE = "【定时】用法：/定时 3分钟 给我发送今天的科技新闻汇总。可预约 1 到 10080 分钟后的任务。"
BEIJING = timezone(timedelta(hours=8))


def route(text):
    match = COMMAND.fullmatch(text.strip()) or REQUEST.fullmatch(text.strip())
    if match:
        minutes, prompt = match.groups()
        return int(minutes or 0), (prompt or "").strip()
    if text.split(maxsplit=1)[:1] == ["/定时"]:
        return 0, ""
    return None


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


def enqueue(store, message_id, account, peer, request, has_attachments):
    """Persist the job with the inbound message and its poll cursor."""
    minutes, prompt = request
    now = store.clock()
    due_at = now + minutes * 60
    if has_attachments:
        prompt = None
        confirmation = "【定时】请单独发送文字任务，不要带附件或引用。"
    elif not 1 <= minutes <= 10080 or not prompt or len(prompt.encode()) > 60000:
        prompt = None
        confirmation = USAGE
    else:
        due_text = datetime.fromtimestamp(due_at, BEIJING).strftime("%m月%d日 %H:%M:%S")
        confirmation = f"【定时】已安排，北京时间 {due_text} 交给小D处理，结果会回复到微信。"
    store.db.execute(
        "INSERT INTO wechat_scheduled_tasks(message_id,account,peer,due_at,prompt,confirmation) VALUES(?,?,?,?,?,?)",
        (message_id, account, peer, due_at, prompt, confirmation),
    )
    store.db.execute("UPDATE message_work SET state='completed',updated_at=? WHERE message_id=?", (now, message_id))


def tick(store):
    from .store import _opaque_id

    with store._transaction():
        binding = store.get_binding()
        if not binding or not binding["enabled"] or binding["status"] != "ready":
            return False
        owner = (binding["id"], binding["owner"])
        now = store.clock()
        task = store.db.execute("""
            SELECT * FROM wechat_scheduled_tasks WHERE account=? AND peer=? AND confirmed=1 AND due_at<=?
            ORDER BY due_at,rowid LIMIT 1
        """, (*owner, now)).fetchone()
        if task:
            source = "wechat-scheduled:" + task["message_id"]
            message_id = _opaque_id(*owner, source)
            prompt = "这是我在微信预约的任务，现在请执行，并把结果回复到微信。\n\n" + task["prompt"]
            store.db.execute("""
                INSERT INTO messages(id,account,peer,source_id,text,created_at,context_token)
                VALUES(?,?,?,?,?,?,NULL)
            """, (message_id, *owner, source, prompt, now))
            store._ensure_work(message_id)
            store.db.execute("DELETE FROM wechat_scheduled_tasks WHERE message_id=?", (task["message_id"],))
            return True
        task = store.db.execute("""
            SELECT * FROM wechat_scheduled_tasks WHERE account=? AND peer=? AND confirmed=0 ORDER BY rowid LIMIT 1
        """, owner).fetchone()
    if task is None:
        return False

    message_id = task["message_id"]
    store.queue_reply(message_id, task["confirmation"], reply_key="wechat-schedule-confirmation")
    with store._transaction():
        if task["prompt"] is None:
            store.db.execute("DELETE FROM wechat_scheduled_tasks WHERE message_id=?", (message_id,))
        else:
            store.db.execute("UPDATE wechat_scheduled_tasks SET confirmed=1 WHERE message_id=?", (message_id,))
    return True
