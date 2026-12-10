import base64
import io
import json
import os
import tempfile
import unittest
from importlib.util import find_spec
from pathlib import Path
from unittest.mock import patch


HAS_UPSTREAM = find_spec("wechat_dot_bridge") is not None
if not HAS_UPSTREAM and os.environ.get("DOTSANDCODEX_REQUIRE_BRIDGE_TESTS") == "1":
    raise RuntimeError("Bridge integration tests require the prepared wechat2dot package")


@unittest.skipUnless(HAS_UPSTREAM, "requires the prepared wechat2dot package")
class WechatImageEditTests(unittest.TestCase):
    def setUp(self):
        from wechat_dot_bridge.mcp import MCPServer
        from wechat_dot_bridge.store import Store
        from wechat_dot_bridge.wechat_schedule import setup

        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.now = 1800000000
        self.store = Store(Path(directory.name) / "state", clock=lambda: self.now)
        self.addCleanup(self.store.close)
        self.store.import_binding(dict(id="fixture", owner="owner", token="fake",
                                       base_url="https://ilinkai.weixin.qq.com"))
        self.store.set_enabled(True)
        setup(self.store)
        self.server = MCPServer(self.store, None)

    def image(self, color="white"):
        from PIL import Image

        data = io.BytesIO()
        Image.new("RGB", (12, 16), color).save(data, format="PNG")
        return data.getvalue()

    def inbound(self, key, text, *, images=0, quotes=None):
        self.store.ingest("fixture", [dict(peer="owner", source_id=key, text=text,
                                          context_token="context", created_at=self.now,
                                          attachments=[{"kind": "image", "name": f"{i}.png"} for i in range(images)],
                                          quotes=quotes or [])], key)
        return self.store.db.execute("SELECT id FROM messages WHERE source_id=?", (key,)).fetchone()[0]

    def tool(self, name, /, **arguments):
        return self.server._call({"name": name, "arguments": arguments})

    def test_help_aliases_return_the_same_local_wechat_menu(self):
        from wechat_dot_bridge import wechat_schedule
        from wechat_dot_bridge.wechat_operations import HELP_IMAGE, HELP_TEXT

        self.store.wechat_schedule_enabled = True
        poster = HELP_IMAGE.read_bytes()
        ids = set()
        for i, command in enumerate(("/帮助", "/help", "/HELP", " /HeLp ")):
            mid = self.inbound(f"help-{i}", command)
            self.assertTrue(wechat_schedule.tick(self.store))
            reply = self.store.claim_send()
            self.assertEqual((reply["message_id"], reply["text"]), (mid, ""))
            self.assertEqual(reply["attachment"]["data"], poster)
            ids.add(reply["attachment"]["id"])
            self.store.finish_send(mid, "accepted", reply_id=reply["reply_id"])
            self.assertEqual(self.store.work_status(mid)["state"], "completed")
        self.assertEqual(len(ids), 1)
        mid = self.inbound("missing-help-image", "/help")
        with patch("wechat_dot_bridge.wechat_operations.HELP_IMAGE", HELP_IMAGE.with_name("missing.png")):
            self.assertTrue(wechat_schedule.tick(self.store))
        reply = self.store.claim_send()
        self.assertEqual((reply["message_id"], reply["text"]), (mid, HELP_TEXT))
        self.store.finish_send(mid, "accepted", reply_id=reply["reply_id"])
        for i, command in enumerate(("/help 文字", "/帮助 文字", "/HELP TEXT")):
            mid = self.inbound(f"text-menu-{i}", command)
            self.assertTrue(wechat_schedule.tick(self.store))
            reply = self.store.claim_send()
            self.assertEqual((reply["message_id"], reply["text"]), (mid, HELP_TEXT))
            self.assertNotIn("attachment", reply)
            self.store.finish_send(mid, "accepted", reply_id=reply["reply_id"])
        self.assertIsNone(wechat_schedule.route("帮我看看 /help"))

    def test_recent_original_can_be_read_and_an_edited_image_replied(self):
        source = self.inbound("message:source", "[图片]", images=1)
        aid = self.store.next_attachment()["id"]
        original = self.image()
        self.store.finish_attachment(aid, original)
        ordinary = self.inbound("ordinary", "好的")
        self.assertNotIn("image_edit", self.tool("read_weixin_message", message_id=ordinary)["structuredContent"])
        edit = self.inbound("edit", "你在图中加个雪人")
        result = self.tool("read_weixin_message", message_id=edit)
        selection = result["structuredContent"]["image_edit"]
        self.assertEqual(selection, {"status": "ready", "source": "recent", "source_message_id": source,
                                     "attachment_id": aid, "inline_original": True})
        self.assertEqual(base64.b64decode(result["content"][1]["data"]), original)
        exact = self.tool("read_weixin_attachment", attachment_id=aid, original=True)
        self.assertEqual(base64.b64decode(exact["content"][1]["resource"]["blob"]), original)

        edited = self.image("black")
        payload = self.tool("stage_weixin_attachment", kind="image", name="edited.png",
                            data_base64=base64.b64encode(edited).decode())
        reply = self.tool("reply_weixin_attachment", message_id=edit,
                          attachment_id=payload["structuredContent"]["attachment_id"], reply_key="edited_once")
        self.assertFalse(reply["isError"], reply)
        queued = self.store.claim_send()
        self.assertEqual(queued["message_id"], edit)
        self.assertEqual(queued["attachment"]["data"], edited)
        self.store.finish_send(edit, "accepted", reply_id=queued["reply_id"])
        self.now += 1
        next_edit = self.inbound("edit-next", "雪人往左一点")
        step = self.tool("read_weixin_message", message_id=next_edit)
        self.assertEqual(step["structuredContent"]["image_edit"]["source"], "previous_edit")
        self.assertEqual(base64.b64decode(step["content"][1]["data"]), edited)
        restart = self.inbound("edit-restart", "按原图重做")
        step = self.tool("read_weixin_message", message_id=restart)
        self.assertEqual(step["structuredContent"]["image_edit"]["source"], "original")
        self.assertEqual(base64.b64decode(step["content"][1]["data"]), original)
        self.inbound("fresh", "[图片]", images=1)
        fresh = self.store.next_attachment()["id"]
        self.store.finish_attachment(fresh, self.image("red"))
        successor = self.inbound("fresh-edit", "雪人往左一点")
        step = self.tool("read_weixin_message", message_id=successor)
        self.assertEqual(step["structuredContent"]["image_edit"]["attachment_id"], fresh)
        quoted = self.inbound("quoted-old", "再小点", images=1, quotes=[{"source_id": "source"}])
        step = self.tool("read_weixin_message", message_id=quoted)
        self.assertEqual(step["structuredContent"]["image_edit"]["attachment_id"], aid)

    def test_failed_edit_can_reuse_cached_image_once(self):
        from wechat_dot_bridge import wechat_schedule
        from wechat_dot_bridge.artifacts import stage_bytes
        from wechat_dot_bridge.wechat_operations import work_status

        self.store.wechat_schedule_enabled = True
        photo = stage_bytes(self.store, self.image(), "edited.png", "image")["attachment_id"]
        first = self.inbound("failed-edit", "把图里雪人变小")
        self.store.queue_reply(first, "", attachment_id=photo)
        original = self.store.claim_send()
        self.store.finish_send(first, "failed", "media_upload_failed", reply_id=original["reply_id"])

        code = first[4:14]
        self.assertIn(f"/任务 取图 {code}", work_status(self.store, "fixture", "owner", images_only=True))
        pickup = self.inbound("take-image", f"/任务 取图 {code}")
        repeat = self.inbound("repeat-image", f"/任务 取图 {code}")
        self.assertTrue(wechat_schedule.tick(self.store))
        self.assertTrue(wechat_schedule.tick(self.store))
        image = self.store.claim_send()
        self.assertEqual((image["message_id"], image["attachment"]["id"]), (pickup, photo))
        self.store.finish_send(pickup, "uncertain", "network_timeout", reply_id=image["reply_id"])
        text = self.store.claim_send()
        self.assertEqual(text["message_id"], repeat)
        self.assertNotIn("attachment", text)
        self.assertIn("已进入取回流程", text["text"])

    def test_prefers_quote_and_does_not_guess_between_multiple_images(self):
        self.inbound("message:source", "[图片]", images=1)
        quoted = self.store.next_attachment()["id"]
        self.store.finish_attachment(quoted, self.image())
        self.inbound("message:album", "[图片]", images=2)
        ambiguous = self.inbound("ambiguous", "把图里的背景换成蓝色")
        selected = self.tool("read_weixin_message", message_id=ambiguous)["structuredContent"]["image_edit"]
        self.assertEqual(selected["status"], "choose_image")
        specific = self.inbound("specific", "把这张图换成蓝色背景", quotes=[{"source_id": "source"}])
        selected = self.tool("read_weixin_message", message_id=specific)["structuredContent"]["image_edit"]
        self.assertEqual((selected["source"], selected["attachment_id"]), ("attached_or_quoted", quoted))
        self.now += 31 * 60
        stale = self.inbound("stale", "帮我修图")
        selected = self.tool("read_weixin_message", message_id=stale)["structuredContent"]["image_edit"]
        self.assertEqual(selected["status"], "image_not_found")

    def test_literal_replacement_uses_only_an_immediately_preceding_recent_image(self):
        for i, phrase in enumerate(("把22修改成200", "把 PAP 22 改成 PAP 200", "把「旧标题」改为「新标题」")):
            with self.subTest(phrase=phrase):
                source = self.inbound(f"source:{i}", "[图片]", images=1)
                aid = self.store.next_attachment()["id"]
                original = self.image()
                self.store.finish_attachment(aid, original)
                self.now += 18
                edit = self.inbound(f"edit:{i}", phrase)
                result = self.tool("read_weixin_message", message_id=edit)
                selection = result["structuredContent"]["image_edit"]
                self.assertEqual((selection["source_message_id"], selection["attachment_id"]), (source, aid))
                self.assertEqual(base64.b64decode(result["content"][1]["data"]), original)

        second_edit = self.inbound("intervening-text", "把22修改成200")
        self.assertNotIn("image_edit", self.tool("read_weixin_message", message_id=second_edit)["structuredContent"])
        self.inbound("ordinary-source", "[图片]", images=1)
        ordinary = self.inbound("calendar", "把明天的会议改成线上")
        self.assertNotIn("image_edit", self.tool("read_weixin_message", message_id=ordinary)["structuredContent"])
        self.inbound("aging-source", "[图片]", images=1)
        self.now += 301
        stale = self.inbound("literal-stale", "把22修改成200")
        self.assertNotIn("image_edit", self.tool("read_weixin_message", message_id=stale)["structuredContent"])

    def test_image_status_distinguishes_missing_ambiguous_and_text_only_result(self):
        from wechat_dot_bridge.wechat_operations import work_status

        missing = self.inbound("missing", "把图里的背景换成蓝色")
        self.assertIn("没找到原图", work_status(self.store, "fixture", "owner", missing[4:14]))
        self.inbound("message:first", "[图片]", images=1)
        self.store.finish_attachment(self.store.next_attachment()["id"], self.image())
        self.now += 3
        self.inbound("message:second", "[图片]", images=1)
        self.store.finish_attachment(self.store.next_attachment()["id"], self.image("black"))
        ambiguous = self.inbound("ambiguous", "把22修改成200")
        result = self.tool("read_weixin_message", message_id=ambiguous)
        self.assertEqual(result["structuredContent"]["image_edit"]["status"], "choose_image")
        exact = self.inbound("specific", "把22修改成200", quotes=[{"source_id": "first"}])
        self.assertEqual(self.tool("read_weixin_message", message_id=exact)["structuredContent"]["image_edit"]["status"], "ready")
        self.store.queue_reply(exact, "这里是文字答复")
        self.assertIn("没有提交成图", work_status(self.store, "fixture", "owner", images_only=True))

    def test_owner_can_resume_one_interrupted_message_without_duplicating_an_uncertain_send(self):
        from wechat_dot_bridge import wechat_schedule
        from wechat_dot_bridge.events import Events

        deliveries = []

        def callback(_url, body, _headers):
            value = json.loads(body)
            if value.get("type") == "verification":
                return 200, json.dumps({"challenge": value["challenge"]}).encode()
            deliveries.append(value)
            return 200, b""

        events = Events(self.store, ["callback.example.com"], callback, lambda: self.now)
        events.subscribe({"name": "weixin.message", "arguments": {}, "delivery": {"mode": "webhook",
                          "url": "https://callback.example.com/events/private-route",
                          "secret": "whsec_" + base64.b64encode(b"x" * 32).decode()}})
        wechat_schedule.setup(self.store)
        self.store.wechat_schedule_enabled = True
        original = self.inbound("blocked", "整理收盘复盘")
        self.assertTrue(events.deliver_once())
        previous = self.store.read_message(original)["processing"]
        self.now += 310
        query = self.inbound("query", "/任务")
        status = self.store.db.execute("SELECT confirmation FROM wechat_scheduled_tasks WHERE message_id=?", (query,)).fetchone()[0]
        self.assertIn("整理收盘复盘", status)
        self.assertIn("处理已中断", status)
        self.inbound("resume", f"/任务 继续 {original[4:14]}")
        self.inbound("resume-again", f"/任务 继续 {original[4:14]}")
        self.assertTrue(events.deliver_once())
        self.assertFalse(events.deliver_once())
        self.assertEqual([d["data"]["message_id"] for d in deliveries], [original, original])
        self.assertNotEqual(deliveries[0]["eventId"], deliveries[1]["eventId"])
        run = self.store.read_message(original)["processing"]
        self.assertGreater(run["revision"], previous["revision"])
        self.store.queue_reply(original, "结果", processing_id=run["processing_id"], revision=run["revision"])
        claim = self.store.claim_send()
        self.store.finish_send(original, "uncertain", "response_invalid", reply_id=claim["reply_id"])
        self.inbound("refuse-resume", f"/任务 继续 {original[4:14]}")
        self.assertFalse(events.deliver_once())

    def test_related_edit_is_hinted_and_only_explicit_reply_groups_the_requests(self):
        from wechat_dot_bridge.artifacts import stage_bytes
        from wechat_dot_bridge.wechat_operations import work_status

        self.inbound("message:snow", "[图片]", images=1)
        self.store.finish_attachment(self.store.next_attachment()["id"], self.image())
        self.now += 30
        first = self.inbound("first", "路上堆个雪人")
        self.tool("read_weixin_message", message_id=first)
        self.now += 52
        second = self.inbound("second", "图上堆个雪人")
        value = self.tool("read_weixin_message", message_id=second)["structuredContent"]
        self.assertEqual(value["related_image_edits"]["message_ids"], [first])
        self.assertEqual(self.store.work_status(first)["state"], "active")
        image = stage_bytes(self.store, self.image("black"), "edited.png", "image")["attachment_id"]
        reply = self.tool("reply_weixin_attachment", message_id=second, attachment_id=image,
                          message_ids=[first, second], reply_key="snowman")
        self.assertFalse(reply["isError"], reply)
        claim = self.store.claim_send()
        self.store.finish_send(second, "accepted", reply_id=claim["reply_id"])
        self.assertEqual(self.store.work_status(first)["state"], "completed")
        self.assertIn(f"已随 {second[4:14]} 完成", work_status(self.store, "fixture", "owner", first[4:14]))
        self.assertNotIn(first[4:14], work_status(self.store, "fixture", "owner", images_only=True))

    def test_accepted_followup_stays_a_hint_until_owner_archives_the_old_request(self):
        from wechat_dot_bridge import wechat_schedule
        from wechat_dot_bridge.artifacts import stage_bytes
        from wechat_dot_bridge.wechat_operations import work_status

        self.store.wechat_schedule_enabled = True
        self.inbound("message:snow", "[图片]", images=1)
        self.store.finish_attachment(self.store.next_attachment()["id"], self.image())
        first = self.inbound("first", "路上堆个雪人")
        self.tool("read_weixin_message", message_id=first)
        self.now += 52
        second = self.inbound("second", "图上堆个雪人")
        image = stage_bytes(self.store, self.image("black"), "edited.png", "image")["attachment_id"]
        self.store.queue_reply(second, "", attachment_id=image)
        claim = self.store.claim_send()
        self.store.finish_send(second, "accepted", reply_id=claim["reply_id"])
        self.now += 300
        code = first[4:14]
        self.assertIn(f"可能已随 {second[4:14]} 完成", work_status(self.store, "fixture", "owner", code))
        command = self.inbound("archive", f"/任务 归档 {code}")
        self.assertTrue(wechat_schedule.tick(self.store))
        self.assertEqual(self.store.claim_send()["message_id"], command)
        self.assertNotIn(code, work_status(self.store, "fixture", "owner") or "")
        self.assertIn("已归档", work_status(self.store, "fixture", "owner", code))
        self.assertFalse(self.store.db.execute("SELECT 1 FROM replies WHERE message_id=?", (first,)).fetchone())
