"""Owner commands for interrupted work, image edits and notification receipts."""

import re
import uuid
from collections import Counter
from datetime import datetime, timedelta
from difflib import SequenceMatcher
from pathlib import Path

from .events import EVENT_NAME, _iso, _json_bytes
from .wechat_image_source import EDIT_WORDS, image_selection
from .wechat_notification_info import BEIJING, series_title


WORK_COMMAND = re.compile(r"/任务\s+(继续|归档)\s+([0-9a-f]{10})", re.IGNORECASE)
IMAGE_PICKUP_COMMAND = re.compile(r"/任务\s+取图\s+([0-9a-f]{10})", re.IGNORECASE)
NOTIFICATION_COMMAND = re.compile(r"/通知(?:\s+(?:(取回)\s+)?([0-9a-f]{10}))?", re.IGNORECASE)
EXPIRED_NOTICES_COMMAND = re.compile(r"/通知\s+过期(?:\s+([1-9][0-9]{0,3}))?")
EXPIRED_NOTICES_PER_PAGE = 8
HELP_IMAGE = Path(__file__).with_name("wechat-help.png")
NOTIFICATION_LABELS = {
    "queued": "等待发送", "sending": "发送中", "context_required": "等待微信会话恢复",
    "accepted": "微信接口已受理", "expired": "已过期", "skipped": "已跳过", "failed": "发送失败",
    "uncertain": "送达待核对", "auth_required": "微信需重新授权",
}
REPLY_ISSUES = {"failed": "微信发送失败", "uncertain": "送达待核对，请先查看手机微信",
                "context_required": "等待微信会话恢复", "auth_required": "微信需重新授权"}
REPLY_LABELS = {**REPLY_ISSUES, "queued": "等待微信发送", "sending": "正在发送",
                "accepted": "微信接口已受理"}
IMAGE_ISSUES = {"image_not_found": "没找到原图，可以引用原图再发一次指令",
                "choose_image": "找到多张原图，请引用其中一张",
                "pending": "正在下载原图", "downloading": "正在下载原图",
                "failed": "原图下载失败", "expired": "原图已过期，请重新发图"}
HELP_TEXT = """【微信使用指南】

聊天和改图
普通文字和图片直接发给小D。改图可以先发原图，再说「把图里的背景换成蓝色」。发了多张图，就引用要改的那张。发 /任务 图片 查改图卡在哪一步。
收到成图后，可以直接说「雪人往左一点」。要从头改，就说「按原图重做」。

任务和恢复
/任务　查卡住的消息和最近任务
/任务 编号　查某一条的详情
/任务 取图 编号　取回已生成、明确发送失败的成图
卡住了就复制记录下方的「继续」指令。结果已收到的话，可以按提示归档旧请求。

主动通知
/通知　查今日推送汇总和过期原因，同时刷新微信会话
/通知 编号　查一条推送的详情
/通知 过期　查看今天过期或跳过的通知
/通知 周报　按标题查看最近七天的过期原因
等会话恢复的通知，只要还在有效期内，就会自动再试。已过期的图如果还在缓存，记录下面会给出取回指令。

定时提醒
/定时 10分钟 提醒我喝水　设置一条提醒
/定时 列表　查看已设提醒
/定时 取消 编号　取消一条提醒

交给 Codex
发 c 查看项目的 README，或发 /codex 查看项目的 README。

查额度
直接发「额度」，查看 5 小时和每周的剩余比例及北京时间重置时间。

发 /help 看速查图，发 /help 文字 复制指令。"""


def route(text):
    parts = text.casefold().split()
    if parts and parts[0] in ("/帮助", "/help"):
        if len(parts) == 1:
            return "help", ""
        if parts[1:] in (["文字"], ["text"]):
            return "help_text", ""
    work = WORK_COMMAND.fullmatch(text)
    if work:
        return ("resume" if work[1] == "继续" else "archive", work[2].lower())
    pickup = IMAGE_PICKUP_COMMAND.fullmatch(text)
    if pickup:
        return "image_pickup", pickup[1].lower()
    notification = NOTIFICATION_COMMAND.fullmatch(text)
    if notification:
        return ("notification_pickup" if notification[1] else "notification_status",
                (notification[2] or "").lower())
    expired = EXPIRED_NOTICES_COMMAND.fullmatch(text)
    if expired:
        return "notification_expired", expired[1] or "1"
    if parts == ["/通知", "周报"]:
        return "notification_week", ""
    if text == "/任务 图片":
        return "image_status", ""
    return None


def confirmation(store, account, peer, action, code, *, message_id=None):
    if action == "image_status":
        return work_status(store, account, peer, images_only=True) or "最近没有改图记录。", None
    if action == "resume":
        return resume_work(store, account, peer, code), None
    if action == "archive":
        return archive_work(store, account, peer, code), None
    if action == "image_pickup":
        return pickup_image(store, account, peer, code, message_id)
    if action == "notification_expired":
        return notification_overview(store, account, peer, page=int(code)), None
    if action == "notification_week":
        return notification_week(store, account, peer), None
    return notification_command(store, account, peer, code, pickup=action == "notification_pickup")


def send_confirmation(store, task):
    from .artifacts import stage_bytes
    from .errors import BridgeError

    mid = task["message_id"]
    with store.lock:
        if store.db.execute("SELECT 1 FROM replies WHERE message_id=? LIMIT 1", (mid,)).fetchone():
            return
        text = task["confirmation"]
        attachment_id = task["attachment_id"]
        if task["target"] == "help":
            try:
                attachment_id = stage_bytes(store, HELP_IMAGE.read_bytes(), HELP_IMAGE.name, "image")["attachment_id"]
                text = ""
            except (OSError, BridgeError):
                # Keep help usable if the poster is missing, invalid, or cannot be staged.
                pass
        try:
            store.queue_reply(mid, text, reply_key="wechat-schedule-confirmation", attachment_id=attachment_id)
        except BridgeError as error:
            if not attachment_id or error.code not in ("attachment_expired", "unknown_owner_attachment"):
                raise
            fallback = task["confirmation"] if task["target"] == "help" else "这张图片已无法从缓存取回。"
            store.queue_reply(mid, fallback, reply_key="wechat-schedule-confirmation")


def work_rows(store, account, peer, code="", *, images_only=False):
    now = store.clock()
    return store.db.execute("""
        SELECT m.id,m.text,m.created_at,w.run_id,w.state,w.lease_until,w.updated_at,r.status AS delivery,
               a.kind AS reply_kind, r.client_id AS reply_id, archive.previous_state
        FROM messages m JOIN message_work w ON w.message_id=m.id
        LEFT JOIN wechat_work_archive archive ON archive.message_id=m.id
        LEFT JOIN replies r ON r.client_id=(SELECT client_id FROM replies q WHERE q.message_id=m.id
            AND q.is_notice=0 ORDER BY CASE WHEN q.status='uncertain' THEN 0
                                           WHEN q.attachment_id IS NOT NULL THEN 1 ELSE 2 END,q.rowid DESC LIMIT 1)
        LEFT JOIN attachments a ON a.id=r.attachment_id
        WHERE m.account=? AND m.peer=? AND (?='' OR substr(m.id,5,10)=?)
          AND (?!='' OR archive.message_id IS NULL)
          AND m.text NOT IN ('[Codex]','[微信定时指令]','[预约图片推送]','[微信桥指令]')
          AND (? OR ?!='' OR w.state IN ('interrupted','failed')
            OR (w.state='active' AND COALESCE(w.lease_until,0)<=?)
            OR (w.state='waiting' AND w.updated_at<=?)
            OR r.status IN ('failed','uncertain','context_required','auth_required'))
        ORDER BY m.rowid DESC LIMIT ?
    """, (account, peer, code, code, code, images_only, code, now, now - 300,
          2 if code else 40 if images_only else 5)).fetchall()


def setup(store):
    store.db.execute("""CREATE TABLE IF NOT EXISTS wechat_work_archive (
        message_id TEXT PRIMARY KEY REFERENCES messages(id) ON DELETE CASCADE,
        previous_state TEXT NOT NULL, archived_at REAL NOT NULL)""")


def archive_work(store, account, peer, code):
    rows = work_rows(store, account, peer, code)
    if len(rows) != 1:
        return "没有找到唯一的微信任务。"
    row = rows[0]
    if row["previous_state"]:
        return f"{code} 已归档。"
    mid = row["id"]
    if not can_resume(store, row) or store.db.execute("""SELECT 1 FROM deliveries
        WHERE message_id=? AND status IN ('pending','retry','sending') LIMIT 1""", (mid,)).fetchone():
        return "只可归档已中断且没有回复记录的消息。发送结果待核对时，请先查看微信。"
    now = store.clock()
    previous = "interrupted" if row["state"] == "active" else row["state"]
    store.db.execute("INSERT INTO wechat_work_archive VALUES(?,?,?)", (mid, previous, now))
    store.db.execute("""UPDATE message_work SET state='completed',run_id=?,revision=revision+1,
        lease_until=NULL,updated_at=? WHERE message_id=?""", ("work_" + uuid.uuid4().hex, now, mid))
    store.db.execute("DELETE FROM processing WHERE message_id=?", (mid,))
    return f"{code} 已归档。发 /任务 {code} 可以查询原记录。"


def selection_for(store, row, *, implicit=False):
    mid = row["id"]
    quoted = store.db.execute("SELECT 1 FROM message_quotes WHERE message_id=? LIMIT 1", (mid,)).fetchone()
    return image_selection(store, {"text": row["text"], "attachments": store.attachment_metadata(mid),
                                   "message_id": mid, "quotes": quoted}, include_recent_image=implicit)


def picture_pickup_state(store, row):
    if row["reply_kind"] != "image":
        return "no_image", None
    if row["delivery"] == "uncertain":
        return "uncertain", None
    if row["delivery"] != "failed":
        return "not_failed", None
    reply = store.db.execute("""
        SELECT a.id,a.status,
               EXISTS(SELECT 1 FROM reply_parts p WHERE p.reply_id=r.client_id
                      AND p.kind='media' AND p.accepted=1) AS image_accepted,
               EXISTS(SELECT 1 FROM wechat_image_pickups w
                      WHERE w.source_reply_id=r.client_id AND (
                          EXISTS(SELECT 1 FROM wechat_scheduled_tasks t WHERE t.message_id=w.request_id)
                          OR EXISTS(SELECT 1 FROM replies p WHERE p.message_id=w.request_id
                                    AND p.attachment_id=a.id AND p.status!='failed')
                      )) AS already_requested
        FROM replies r JOIN attachments a ON a.id=r.attachment_id AND a.kind='image'
        WHERE r.client_id=? AND r.final=1 AND r.is_notice=0
    """, (row["reply_id"],)).fetchone()
    if not reply:
        return "no_image", None
    if reply["image_accepted"] or reply["already_requested"]:
        return "already_requested", None
    if reply["status"] != "ready":
        return "expired", None
    return "ready", reply["id"]


def pickup_image(store, account, peer, code, message_id):
    rows = work_rows(store, account, peer, code)
    if len(rows) != 1:
        return "没有找到唯一的微信任务。请发 /任务 图片 查看编号。", None
    state, image = picture_pickup_state(store, rows[0])
    if state == "ready":
        store.db.execute("INSERT OR REPLACE INTO wechat_image_pickups VALUES (?,?)",
                         (rows[0]["reply_id"], message_id))
        return "", image
    messages = {
        "no_image": "这条任务没有可取回的最终成图。",
        "uncertain": "送达待核对，请先查看手机微信。",
        "not_failed": "这条成图回复没有明确发送失败。请查看原任务的发送状态。",
        "already_requested": "这张成图已进入取回流程或已被微信受理，请查看聊天记录。",
        "expired": "成图缓存已过期，需要重新提交改图请求。",
    }
    return messages[state], None


def similar_edits(store, row, account, peer, *, later):
    """Suggest a relationship only when wording and the original both agree."""
    text = "".join(row["text"].split())
    verb = EDIT_WORDS.search(text)
    if not 6 <= len(text) <= 160 or not verb:
        return []
    selection = selection_for(store, row, implicit=True)
    if not selection or selection["status"] != "ready":
        return []
    start, end = ((row["created_at"], row["created_at"] + 300) if later
                  else (row["created_at"] - 300, row["created_at"]))
    matches = []
    for candidate in store.db.execute("""
        SELECT m.id,m.text FROM messages m JOIN message_work w ON w.message_id=m.id
        WHERE m.account=? AND m.peer=? AND m.id!=? AND m.created_at BETWEEN ? AND ?
          AND ((? AND EXISTS(SELECT 1 FROM replies r JOIN attachments a ON a.id=r.attachment_id
                WHERE r.message_id=m.id AND r.status='accepted' AND r.final=1 AND r.is_notice=0 AND a.kind='image'))
            OR (NOT ? AND w.state!='completed' AND w.read_at IS NOT NULL
                AND NOT EXISTS(SELECT 1 FROM replies r WHERE r.message_id=m.id)))
        ORDER BY m.rowid DESC LIMIT 12
    """, (account, peer, row["id"], start, end, later, later)).fetchall():
        other = "".join(candidate["text"].split())
        if not 6 <= len(other) <= 160 or SequenceMatcher(None, text, other, autojunk=False).ratio() < .82:
            continue
        other_verb = EDIT_WORDS.search(other)
        if not other_verb or other_verb[0] != verb[0] or re.findall(r"\d+", text) != re.findall(r"\d+", other):
            continue
        original = selection_for(store, candidate, implicit=True)
        if original and original.get("attachment_id") == selection["attachment_id"]:
            matches.append(candidate["id"])
    return matches


def edit_context(store, message):
    if not message.get("image_edit") or message["image_edit"]["status"] != "ready":
        return
    with store.lock:
        binding = store._binding()
        row = store._message(message["message_id"], binding)
        related = similar_edits(store, row, binding["id"], binding["owner"], later=False)
        if related:
            message["related_image_edits"] = {
                "message_ids": related,
                "instruction": "Confirm these prior requests are for the same edit. Only if confirmed, pass both the current and the matching prior message IDs in message_ids when sending the final edited image. Leave distinct requests separate.",
            }


def completed_with(store, row, account, peer):
    return store.db.execute("""
        SELECT r.message_id FROM replies r JOIN messages m ON m.id=r.message_id
        JOIN attachments a ON a.id=r.attachment_id
        WHERE m.account=? AND m.peer=? AND r.message_id!=? AND r.status='accepted' AND r.final=1
          AND r.is_notice=0 AND a.kind='image' AND r.created_at>=?
          AND EXISTS(SELECT 1 FROM json_each(r.work_scope) WHERE value=?)
        ORDER BY r.rowid DESC LIMIT 1
    """, (account, peer, row["id"], row["created_at"], row["id"])).fetchone()


def can_resume(store, row):
    if row["state"] == "completed" or row["reply_id"]:
        return False
    if row["state"] == "active" and (row["lease_until"] or 0) > store.clock():
        return False
    if row["state"] == "waiting" and row["updated_at"] > store.clock() - 300:
        return False
    return not store.db.execute("""
        SELECT 1 FROM message_work w WHERE w.run_id=? AND w.message_id!=?
        UNION ALL SELECT 1 FROM replies WHERE message_id=? LIMIT 1
    """, (row["run_id"], row["id"], row["id"])).fetchone()


def work_status(store, account, peer, code="", *, images_only=False):
    rows = work_rows(store, account, peer, code, images_only=images_only)
    if code and len(rows) != 1:
        return None
    lines = []
    for row in rows:
        mid = row["id"]
        short = mid[4:14]
        selection = selection_for(store, row)
        related = completed_with(store, row, account, peer) if row["state"] == "completed" else None
        if images_only and related:
            continue
        if images_only and not selection and row["reply_kind"] != "image":
            continue
        state = row["state"]
        if state == "active" and (row["lease_until"] or 0) <= store.clock():
            state = "interrupted"
        detail = REPLY_ISSUES.get(row["delivery"])
        if related:
            detail = f"已随 {related[0][4:14]} 完成 · 微信接口已受理成图"
        elif row["previous_state"]:
            detail = "已归档 · 原请求无回复记录"
        if not detail and selection and row["reply_kind"] != "image":
            detail = IMAGE_ISSUES.get(selection["status"])
            if not detail and (state in ("completed", "failed", "interrupted") or row["delivery"] == "accepted"):
                detail = "原图已就绪，小D没有提交成图"
        if not detail:
            detail = {"waiting": "等待小D处理", "interrupted": "处理已中断，尚无最终回复",
                      "failed": "处理失败", "active": "处理中", "completed": "处理已结束"}[state]
            if row["delivery"] in REPLY_LABELS:
                detail += " · " + REPLY_LABELS[row["delivery"]]
        text = " ".join(row["text"].split())
        summary = (text[:60] + ("…" if len(text) > 60 else "")) or "附件消息"
        line = f"{short} · {detail}\n内容：{summary}"
        pickup, _ = picture_pickup_state(store, row)
        if pickup == "ready":
            line += f"\n成图仍在缓存，发 /任务 取图 {short}"
        elif pickup == "expired":
            line += "\n成图缓存已过期。"
        if can_resume(store, row):
            matches = similar_edits(store, row, account, peer, later=True)
            if len(matches) == 1:
                line += f"\n可能已随 {matches[0][4:14]} 完成，可用 /任务 {matches[0][4:14]} 核对成图。"
            line += f"\n继续处理：/任务 继续 {short}"
            line += f"\n已收到结果可归档：/任务 归档 {short}"
        lines.append(line)
        if len(lines) == 5:
            break
    return "【微信处理】\n" + "\n\n".join(lines) if lines else None


def resume_work(store, account, peer, code):
    rows = work_rows(store, account, peer, code)
    if len(rows) != 1 or not can_resume(store, rows[0]):
        return "这条消息无法继续。请用 /任务 查看状态，发送结果待核对的消息请先查看微信。"
    mid = rows[0]["id"]
    now = store.clock()
    subscription = store.db.execute("""
        SELECT id FROM subscriptions WHERE principal=? AND status='active' AND (expires_at=0 OR expires_at>?)
    """, (_json_bytes([account, peer]).decode(), now)).fetchone()
    if not subscription:
        return "小D的微信订阅暂不可用，稍后可以再次继续这条消息。"
    if store.db.execute("""SELECT 1 FROM deliveries WHERE message_id=? AND subscription_id=?
        AND (status IN ('pending','retry','sending') OR (status='acknowledged' AND next_attempt>?))""",
        (mid, subscription[0], now - 300)).fetchone():
        return "这条消息已经在等待小D处理。"
    if any(a["status"] in ("pending", "downloading") for a in store.attachment_metadata(mid)):
        return "原消息的附件正在下载，请稍后继续。"
    event_id = "evt_" + uuid.uuid4().hex
    body = _json_bytes({"eventId": event_id, "name": EVENT_NAME, "timestamp": _iso(now),
                        "data": {"message_id": mid}, "cursor": None})
    store.db.execute("""INSERT INTO deliveries(event_id,subscription_id,message_id,body,status,next_attempt)
        VALUES(?,?,?,?,'pending',?) ON CONFLICT(subscription_id,message_id) DO UPDATE SET
        event_id=excluded.event_id,body=excluded.body,status='pending',attempts=0,
        next_attempt=excluded.next_attempt,error=NULL""", (event_id, subscription[0], mid, body, now))
    store.db.execute("""UPDATE message_work SET state='waiting',run_id=?,revision=revision+1,
        lease_until=NULL,updated_at=? WHERE message_id=?""", ("work_" + uuid.uuid4().hex, now, mid))
    store.db.execute("DELETE FROM processing WHERE message_id=?", (mid,))
    return f"已将 {code} 重新交给小D，完成后会回复原消息。"


def notification_lines(row, details, *, single=False):
    from .wechat_schedule import due_label

    status = details["status"]
    number = row["id"][11:21]
    title = details["title"]
    if not details["title_available"]:
        title += "（无标题记录）"
    label = NOTIFICATION_LABELS.get("skipped" if details["skipped"] else status, "状态待核对")
    lines = [f"{due_label(row['created_at'])}｜{title} · {label}"]
    if status == "expired":
        lines.append(f"{details['expiry_reason']} · 截止 {due_label(row['expires_at'])}")
    elif status == "failed":
        rejection = details.get("last_rejection") or {}
        if rejection.get("ret") == -2 or rejection.get("errcode") == -2:
            reason = "微信会话失效"
        elif rejection.get("http_status") == 429:
            reason = "微信接口限流"
        elif details.get("error") == "notification_attachment_unavailable":
            reason = "图片已不可用"
        else:
            reason = "未确认具体原因"
        lines.append(reason)
    elif single:
        lines.append(f"发送截止 {due_label(row['expires_at'])}")
    if single:
        planned = due_label(row["scheduled_at"]) if row["scheduled_at"] is not None else "未记录"
        lines.append(f"计划 {planned} · 提交 {due_label(row['created_at'])}")
    recoverable = status == "expired" and row["attachment_status"] == "ready"
    lines.append(f"编号 {number}" if single else f"详情 /通知 {number}")
    if recoverable:
        lines.append(f"取回图片 /通知 取回 {number}")
    return "\n".join(lines)


NOTIFICATION_ROWS = """SELECT n.*,a.status AS attachment_status FROM notifications n LEFT JOIN attachments a
    ON a.id=n.attachment_id AND a.account=n.account AND a.peer=n.peer
    WHERE n.account=? AND n.peer=?"""


def notification_week(store, account, peer):
    now = datetime.fromtimestamp(store.clock(), BEIJING)
    start = (now - timedelta(days=6)).replace(hour=0, minute=0, second=0, microsecond=0)
    rows = store.db.execute(NOTIFICATION_ROWS + " AND n.created_at BETWEEN ? AND ? ORDER BY n.rowid DESC",
                            (account, peer, start.timestamp(), now.timestamp()))
    totals, misses, titles, examples = Counter(), {}, {}, {}
    for row in rows:
        detail = store._notification_value(row, include_title=True)
        title = series_title(detail["title"]) if detail["title_available"] else "无标题记录"
        key = ("series", row["series_id"]) if row["series_id"] else ("title", title)
        if key not in titles or titles[key] == "无标题记录":
            titles[key] = title
        totals[key] += 1
        if detail["status"] == "expired":
            misses.setdefault(key, Counter())[detail["expiry_reason"]] += 1
            examples.setdefault(key, row["id"][11:21])
    count = sum(sum(reasons.values()) for reasons in misses.values())
    lines = [f"【通知周报】{start:%m月%d日}–{now:%m月%d日}（北京时间）",
             f"共 {sum(totals.values())} 条 · 过期或跳过 {count} 条"]
    for key, reasons in sorted(misses.items(), key=lambda item: (-item[1].total(), titles[item[0]])):
        title = titles[key]
        if title == "无标题记录" and key[0] == "series":
            title = f"推送系列 {key[1][:8]}"
        lines.append(f"\n{title} · {reasons.total()}/{totals[key]} 条")
        lines.extend(f"{reason} {number} 条" for reason, number in reasons.most_common())
        lines.append(f"最近一条 /通知 {examples[key]}")
    if len(lines) == 2:
        lines.append("这七天没有过期或跳过的通知。")
    return "\n".join(lines)


def notification_overview(store, account, peer, *, page=None):
    day = datetime.fromtimestamp(store.clock(), BEIJING).replace(hour=0, minute=0, second=0, microsecond=0)
    rows = store.db.execute(NOTIFICATION_ROWS + """
        AND n.created_at>=? AND n.created_at<? ORDER BY n.rowid DESC
    """, (account, peer, day.timestamp(), (day + timedelta(days=1)).timestamp())).fetchall()
    today = [(row, store._notification_value(row, include_title=True)) for row in rows]
    counts = Counter("skipped" if details["skipped"] else details["status"] for _, details in today)
    totals = [f"接口已受理 {counts['accepted']}", f"已过期 {counts['expired']}", f"已跳过 {counts['skipped']}"]
    pending = counts["queued"] + counts["sending"] + counts["context_required"]
    if pending:
        totals.append(f"待发送 {pending}")
    for status in ("failed", "uncertain", "auth_required"):
        if counts[status]:
            totals.append(f"{NOTIFICATION_LABELS[status]} {counts[status]}")
    sections = [f"【主动通知】{day:%m月%d日}今日提交（北京时间）\n" + " · ".join(totals)]

    expired = [(row, details) for row, details in today if details["status"] == "expired"]
    start = ((page or 1) - 1) * EXPIRED_NOTICES_PER_PAGE
    end = start + EXPIRED_NOTICES_PER_PAGE
    if expired or page is not None:
        sections.append(f"【今日过期或跳过 · {len(expired)} 条】")
        entries = expired[start:end]
        sections.extend(notification_lines(row, details) for row, details in entries)
        if not entries:
            sections.append("这一页没有过期或跳过的通知。")
        if end < len(expired):
            sections.append(f"查看更多 /通知 过期 {(page or 1) + 1}")

    if page is None:
        recent = [(row, details) for row, details in today if details["status"] != "expired"][:10]
        if len(recent) < 10:
            older = store.db.execute(NOTIFICATION_ROWS + """
                AND n.created_at<? ORDER BY n.rowid DESC LIMIT ?
            """, (account, peer, day.timestamp(), 10 - len(recent))).fetchall()
            recent.extend((row, store._notification_value(row, include_title=True)) for row in older)
        if recent:
            sections.append("【最近其他推送】")
            sections.extend(notification_lines(row, details) for row, details in recent)
    return "\n\n".join(sections)


def notification_command(store, account, peer, code, *, pickup=False):
    if not code:
        return notification_overview(store, account, peer), None

    rows = store.db.execute(NOTIFICATION_ROWS + " AND substr(n.id,12,10)=? LIMIT 2",
                            (account, peer, code)).fetchall()
    if len(rows) != 1:
        return "没有找到唯一的通知记录。发 /通知 查看最近的通知。", None
    row = rows[0]
    details = store._notification_value(row, include_title=True)
    if pickup:
        if details["status"] == "expired" and row["attachment_id"]:
            if row["attachment_status"] == "ready":
                return "", row["attachment_id"]
            return "这张通知图片已经从缓存清除，无法取回。", None
        return "取回仅适用于已过期且仍在缓存中的图片通知。", None
    return "【通知详情】北京时间\n\n" + notification_lines(row, details, single=True), None
