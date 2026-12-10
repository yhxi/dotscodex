"""Resolve a source for an owner's image-edit request without starting an execution job."""

import base64
import re

from .media import image_preview


EDIT_WORDS = re.compile(r"加上|加个|加一|添加|加(?:个|些)|堆个|堆一|去掉|去除|移除|擦掉|删掉|换成|替换|修掉|裁剪|移到|改成|调亮|调暗|修一下|修图|编辑|修改|P一下",
                        re.IGNORECASE)
IMAGE_WORDS = re.compile(r"这张|这幅|那张|原图|上一张|刚才.*图|图片|照片|图中|图里|图上|配图|画面|背景", re.IGNORECASE)
EDIT_WITHOUT_NOUN = re.compile(r"^帮我(?:修一下|修图)|^把背景|^裁剪一下", re.IGNORECASE)
REPLACE_LITERAL = re.compile(
    r"^(?:请|帮我|麻烦)?\s*把\s*"
    r"(?:(?:[A-Za-z]{1,8}[ -]?)?[+-]?\d+(?:\.\d+)?|[「『“\"][^」』”\"\n]{1,40}[」』”\"])"
    r"\s*(?:修改|替换|改|换)\s*(?:成|为)\s*\S",
    re.IGNORECASE,
)
RECENT_IMAGE_WINDOW = 30 * 60
IMPLICIT_EDIT_WINDOW = 5 * 60
IMAGE_BURST_SECONDS = 15
INLINE_ORIGINAL_LIMIT = 1 << 20
ORIGINAL_REQUEST = re.compile(r"(?:按|用|回到|基于|以)\s*(?:最初的|之前的)?原图|从原图重")
FOLLOW_UP = re.compile(r"(?:再[大小高低亮暗淡深浅长短](?:一?点|一些)|(?:往|向)[左右上下前后](?:边|面)?(?:移|挪)?(?:一?点|一些))")


def previous_edit(store, message_id):
    return store.db.execute("""
        SELECT m.id AS message_id,origin.attachment_id AS original_id,a.id AS attachment_id,
               a.status,a.error
        FROM messages current JOIN messages m ON m.account=current.account AND m.peer=current.peer
        JOIN wechat_edit_origins origin ON origin.message_id=m.id
        JOIN replies r ON r.message_id=m.id AND r.is_notice=0 AND r.final=1 AND r.status='accepted'
        JOIN attachments a ON a.id=r.attachment_id AND a.kind='image'
        JOIN message_timeline sent ON sent.message_id=m.id AND sent.reply_id=r.client_id AND sent.stage='weixin_accepted'
        WHERE current.id=? AND m.rowid<current.rowid
          AND NOT EXISTS (
              SELECT 1 FROM messages newer JOIN attachments pic ON pic.message_id=newer.id AND pic.kind='image'
              WHERE newer.account=current.account AND newer.peer=current.peer
                AND newer.rowid>m.rowid AND newer.rowid<current.rowid
          )
        GROUP BY r.client_id
        HAVING max(sent.at) BETWEEN current.created_at-? AND
            COALESCE((SELECT min(at) FROM message_timeline WHERE message_id=current.id AND stage='received'),current.created_at)
        ORDER BY max(sent.at) DESC,r.rowid DESC LIMIT 1
    """, (message_id, RECENT_IMAGE_WINDOW)).fetchone()


def continuation(store, message_id, *, original):
    with store.lock:
        previous = previous_edit(store, message_id)
        if previous is None:
            return None
        if not original:
            return previous["message_id"], [dict(previous)], "previous_edit"
        attachment = store.db.execute("""
            SELECT id AS attachment_id,status,error,message_id FROM attachments WHERE id=?
        """, (previous["original_id"],)).fetchone()
        if attachment is None:
            return previous["message_id"], [{"attachment_id": previous["original_id"], "status": "expired"}], "original"
        return attachment["message_id"] or previous["message_id"], [dict(attachment)], "original"


def image_selection(store, message, *, include_recent_image=False):
    text = message["text"].strip()
    edit_request = include_recent_image or bool(EDIT_WORDS.search(text) and IMAGE_WORDS.search(text)
                                               or EDIT_WITHOUT_NOUN.search(text))
    images = [item for item in message["attachments"] if item["kind"] == "image"]
    source_id = message["message_id"]
    if message.get("quotes") and images:
        with store.lock:
            quoted_ids = {row[0] for row in store.db.execute(
                "SELECT attachment_id FROM attachment_links WHERE message_id=?", (source_id,))}
        images = [item for item in images if item["attachment_id"] in quoted_ids] or images
    origin = "attached_or_quoted"
    literal_edit = bool(REPLACE_LITERAL.match(text))
    original_request = bool(ORIGINAL_REQUEST.search(text))
    follow_up = bool(FOLLOW_UP.search(text))
    edit_request = edit_request or original_request or bool(images and follow_up)
    if literal_edit and images:
        edit_request = True
    if not message["attachments"] and not message.get("quotes"):
        latest = continuation(store, source_id, original=original_request) if edit_request or literal_edit or follow_up else None
        if latest is not None:
            source_id, images, origin = latest
            edit_request = True
        elif edit_request or literal_edit or follow_up:
            source_id, images = recent_source(store, source_id, immediate=not edit_request)
            edit_request = edit_request or bool(images)
            origin = "recent"
    if not edit_request:
        return None
    if not images:
        return {"status": "image_not_found"}
    if len(images) != 1:
        return {"status": "choose_image", "images": images}
    image = images[0]
    return {"status": image["status"], "source": origin, "source_message_id": source_id,
            "attachment_id": image["attachment_id"], **({"error": image["error"]} if image.get("error") else {})}


def message_image(store, message, *, include_recent_image=False):
    selection = image_selection(store, message, include_recent_image=include_recent_image)
    if selection:
        message["image_edit"] = selection
        if selection["status"] == "choose_image":
            selection["clarification"] = {
                "text": "请引用你要改的那张图，再发一次修改要求。",
                "reply_key": "wechat-image-choose-source",
                "instruction": "Send the clarification as the final reply using this exact text and reply_key, then wait for the owner to quote a picture.",
            }
        elif selection["status"] == "expired":
            selection["instruction"] = "The selected image expired. Ask the owner to resend that image; do not substitute another image."
        attachment_id = selection.get("attachment_id") if selection["status"] == "ready" else None
    else:
        attachment_id = next((item["attachment_id"] for item in message["attachments"]
                              if item["kind"] == "image" and item["status"] == "ready"), None)
    if attachment_id is None:
        return None

    data = store.read_attachment(attachment_id)["data"]
    mime = "image/png" if data.startswith(b"\x89PNG\r\n\x1a\n") else (
        "image/jpeg" if data.startswith(b"\xff\xd8\xff") else None
    )
    if selection and mime and len(data) <= INLINE_ORIGINAL_LIMIT:
        message["image_edit"]["inline_original"] = True
    else:
        data, mime = image_preview(data), "image/jpeg"
        if selection:
            message["image_edit"]["inline_original"] = False
    if selection:
        with store._transaction():
            original = store.db.execute("""
                SELECT o.attachment_id FROM wechat_edit_origins o
                JOIN replies r ON r.message_id=o.message_id
                JOIN messages parent ON parent.id=r.message_id
                JOIN messages current ON current.account=parent.account AND current.peer=parent.peer
                WHERE current.id=? AND parent.rowid<current.rowid AND r.attachment_id=?
                  AND r.status='accepted' AND r.is_notice=0 AND r.final=1
                ORDER BY parent.rowid DESC LIMIT 1
            """, (message["message_id"], attachment_id)).fetchone()
            store.db.execute("INSERT OR REPLACE INTO wechat_edit_origins VALUES (?,?)",
                             (message["message_id"], original[0] if original else attachment_id))
    return {"type": "image", "mimeType": mime, "data": base64.b64encode(data).decode()}


def recent_source(store, message_id, *, immediate=False):
    window = IMPLICIT_EDIT_WINDOW if immediate else RECENT_IMAGE_WINDOW
    with store.lock:
        binding = store._binding()
        message = store._message(message_id, binding)
        source = store.db.execute("""
            SELECT previous.id,previous.rowid,previous.created_at FROM messages previous
            WHERE previous.account=? AND previous.peer=?
              AND previous.rowid<(SELECT rowid FROM messages WHERE id=?)
              AND previous.created_at BETWEEN ? AND ?
              AND (NOT ? OR previous.rowid=(
                  SELECT max(intervening.rowid) FROM messages intervening
                  WHERE intervening.account=previous.account AND intervening.peer=previous.peer
                    AND intervening.rowid<(SELECT rowid FROM messages WHERE id=?)
              ))
              AND EXISTS (
                  SELECT 1 FROM attachments a
                  WHERE a.message_id=previous.id AND a.kind='image'
              )
            ORDER BY previous.created_at DESC,previous.rowid DESC LIMIT 1
        """, (binding["id"], binding["owner"], message_id,
              message["created_at"] - window, message["created_at"], immediate, message_id)).fetchone()
        if source is None:
            return None, []
        images = [item for item in store.attachment_metadata(source["id"]) if item["kind"] == "image"]
        if len(images) == 1:
            for previous in store.db.execute("""
                SELECT id FROM messages WHERE account=? AND peer=? AND rowid<?
                AND created_at BETWEEN ? AND ? ORDER BY rowid DESC LIMIT 4
            """, (binding["id"], binding["owner"], source["rowid"],
                  source["created_at"] - IMAGE_BURST_SECONDS, source["created_at"])).fetchall():
                earlier = [item for item in store.attachment_metadata(previous["id"]) if item["kind"] == "image"]
                if not earlier:
                    break
                images.extend(earlier)
        return source["id"], images
