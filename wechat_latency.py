"""Aggregate the bridge's existing timing data without exposing message contents."""

import math
from collections import Counter
from statistics import median

from .timing import report
from .wechat_image_source import image_selection


def message_kind(store, message_id):
    message = store.db.execute("SELECT text,source_id FROM messages WHERE id=?", (message_id,)).fetchone()
    if message["source_id"].startswith("wechat-scheduled:"):
        return "other"
    attachments = store.attachment_metadata(message_id)
    has_quotes = store.db.execute("SELECT 1 FROM message_quotes WHERE message_id=? LIMIT 1", (message_id,)).fetchone()
    if image_selection(store, {"message_id": message_id, "text": message["text"],
                               "attachments": attachments, "quotes": bool(has_quotes)}):
        return "image_edit"
    if any(item["kind"] == "image" for item in attachments):
        return "image_read"
    has_media_reply = store.db.execute(
        "SELECT 1 FROM replies WHERE message_id=? AND attachment_id IS NOT NULL AND is_notice=0 LIMIT 1",
        (message_id,),
    ).fetchone()
    return "other" if attachments or has_media_reply else "text"


def final_accept_time(store, message):
    accepted_replies = {row["client_id"] for row in store.db.execute("""
        SELECT client_id FROM replies WHERE message_id=? AND final=1 AND status='accepted' AND is_notice=0
    """, (message["message_id"],))}
    # Each accepted part has the same reply ID. The last part completes a reply.
    final_parts = {}
    for item in message["timeline"]:
        if item["stage"] == "weixin_accepted" and item["reply_id"] in accepted_replies:
            final_parts[item["reply_id"]] = item["at"]
    return min(final_parts.values(), default=None)


def summarize(store, limit=100):
    groups = {kind: [] for kind in ("text", "image_read", "image_edit", "other")}
    attributable_calls, unlinked_calls = Counter(), {}
    pre_read_windows = silent_windows = 0
    with store.lock:
        binding = store.get_binding()
        messages = report(store, limit)["messages"]
        for message in messages:
            mid, times = message["message_id"], message["timestamps_unix"]
            if not binding or times["event_started"] is None or not store.db.execute(
                "SELECT 1 FROM messages WHERE id=? AND account=? AND peer=?",
                (mid, binding["id"], binding["owner"]),
            ).fetchone():
                continue
            kind = message_kind(store, mid)
            phases = dict(message["phase_ms"])
            received, final = times["bridge_received"], final_accept_time(store, message)
            phases["receive_to_final_accept"] = (
                round((final - received) * 1000, 3) if received is not None and final is not None else None
            )
            groups[kind].append(phases)

            acknowledged = times["callback_acknowledged"]
            read = times["read_dispatched"] or times["read_started"]
            if kind == "text" and acknowledged is not None and read is not None and read >= acknowledged:
                pre_read_windows += 1
                calls = store.db.execute("""SELECT id,name,message_id FROM tool_calls
                    WHERE started_at>=? AND started_at<?""", (acknowledged, read)).fetchall()
                silent_windows += not calls
                for call in calls:
                    if call["message_id"] == mid:
                        attributable_calls[call["name"]] += 1
                    elif call["message_id"] is None:
                        unlinked_calls[call["id"]] = call["name"]

    summary = {}
    for kind, entries in groups.items():
        stats = {}
        for phase in entries[0] if entries else ():
            samples = sorted(row[phase] for row in entries if row[phase] is not None and row[phase] >= 0)
            if samples:
                stats[phase] = {"n": len(samples), "p50": round(median(samples), 3),
                                "p90": samples[math.ceil(len(samples) * 0.9) - 1]}
        summary[kind] = {"messages": len(entries), "phase_ms": stats}
    return {
        "recent_messages_examined": len(messages),
        "groups": summary,
        "text_before_read": {
            "measured_windows": pre_read_windows,
            "windows_without_recorded_tool_calls": silent_windows,
            "same_message_tool_calls": dict(attributable_calls),
            "unlinked_tool_calls_in_windows": dict(Counter(unlinked_calls.values())),
        },
        "notes": [
            "Categories are inferred from recorded attachments and image-edit requests.",
            "The P90 is the nearest-rank 90th percentile. Each phase reports its own sample count.",
            "Unlinked calls in a time window may belong to another request.",
            "Acceptance timestamps are from the WeChat API. Phone delivery has no receipt.",
        ],
    }
