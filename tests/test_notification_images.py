import io
import os
import tempfile
import unittest
from datetime import datetime
from importlib.util import find_spec
from pathlib import Path
from unittest.mock import patch


HAS_UPSTREAM = find_spec("wechat_dot_bridge") is not None
if not HAS_UPSTREAM and os.environ.get("DOTSANDCODEX_REQUIRE_BRIDGE_TESTS") == "1":
    raise RuntimeError("Bridge integration tests require the prepared wechat2dot package")


@unittest.skipUnless(HAS_UPSTREAM, "requires the prepared wechat2dot package")
class NotificationImageTests(unittest.TestCase):
    def setUp(self):
        from wechat_dot_bridge.store import Store

        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.now = 1800000000
        self.store = Store(Path(directory.name) / "state", clock=lambda: self.now)
        self.addCleanup(self.store.close)
        self.store.import_binding(dict(id="fixture", owner="owner", token="fake",
                                       base_url="https://ilinkai.weixin.qq.com"))
        self.store.set_enabled(True)
        self.store.configure_notifications(enabled=True)

    def image(self, color="white"):
        from PIL import Image
        from wechat_dot_bridge.artifacts import stage_bytes

        output = io.BytesIO()
        Image.new("RGB", (8, 8), color).save(output, format="PNG")
        return stage_bytes(self.store, output.getvalue(), "fixture.png", "image")["attachment_id"]

    def inbound(self):
        self.store.ingest("fixture", [dict(peer="owner", source_id="inbound", text="fixture",
                                          context_token="test-context", created_at=self.now)], "1")

    def test_image_only_uses_existing_mcp_tool_and_wechat_sender(self):
        from wechat_dot_bridge.mcp import MCPServer
        from wechat_dot_bridge.transport import IlinkClient, WeixinWorker

        self.inbound()
        attachment = self.image()
        server = MCPServer(self.store, None)
        arguments = dict(attachment_id=attachment, notification_key="market_fixture", expires_at=self.now + 60)
        result = server._call(dict(name="send_weixin_notification", arguments=arguments))["structuredContent"]
        self.assertEqual((result["kind"], result["status"]), ("image", "queued"))
        client = IlinkClient()
        posts = []

        def post(_binding, path, body, _timeout, **_kwargs):
            posts.append((path, body))
            return {"upload_param": "fixture"} if path.endswith("/getuploadurl") else {"message_id": "outbound"}

        with patch.object(client, "_post", side_effect=post), patch(
            "wechat_dot_bridge.media.cdn_request", return_value=(None, "fixture-download")
        ):
            self.assertTrue(WeixinWorker(self.store, client).send_once())
        self.assertEqual(posts[0][0], "/ilink/bot/getuploadurl")
        msg = posts[1][1]["msg"]
        self.assertEqual(msg["to_user_id"], "owner")
        self.assertEqual(msg["client_id"], result["notification_id"])
        self.assertEqual([item["type"] for item in msg["item_list"]], [2])
        self.assertEqual(self.store.notification_status(result["notification_id"])["status"], "accepted")
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM replies").fetchone()[0], 0)

    def test_image_idempotency_and_no_automatic_replay_after_uncertain_send(self):
        from wechat_dot_bridge.errors import BridgeError

        self.inbound()
        attachment = self.image()
        expires = self.now + 60
        first = self.store.queue_notification("复盘", "same", expires, attachment_id=attachment)
        repeated = self.store.queue_notification("复盘", "same", expires, attachment_id=attachment)
        self.assertEqual(first["notification_id"], repeated["notification_id"])
        with self.assertRaisesRegex(BridgeError, "notification_key_conflict"):
            self.store.queue_notification("复盘", "same", expires, attachment_id=self.image("black"))
        claim = self.store.claim_notification()
        self.assertEqual(claim["text"], "复盘")
        self.assertEqual(claim["attachment"]["id"], attachment)
        self.store.finish_notification(first["notification_id"], "uncertain", "network_timeout")
        self.assertIsNone(self.store.claim_notification())
        self.assertEqual(self.store.notification_status(first["notification_id"])["status"], "uncertain")

    def test_image_waits_for_context_and_remains_available_until_expiry(self):
        attachment = self.image()
        notice = self.store.queue_notification("", "late", self.now + 60, attachment_id=attachment)
        self.assertIsNone(self.store.claim_notification())
        identifier = notice["notification_id"]
        self.assertEqual(self.store.notification_status(identifier)["status"], "context_required")
        self.store.cleanup_media(retention_days=0)
        self.now += 30
        self.store.cleanup_media(retention_days=0)
        self.assertEqual(self.store.read_attachment(attachment)["id"], attachment)
        self.now += 31
        self.inbound()
        self.assertIsNone(self.store.claim_notification())
        self.assertEqual(self.store.notification_status(identifier)["status"], "expired")
        self.assertEqual(self.store.notification_status(identifier)["expiry_reason"], "截止前微信会话未恢复")

    def test_owner_can_retrieve_an_expired_image_without_replaying_the_notification(self):
        from wechat_dot_bridge import wechat_schedule

        wechat_schedule.setup(self.store)
        self.store.wechat_schedule_enabled = True
        attachment = self.image()
        notice = self.store.queue_notification("", "missed_market_close", self.now + 60, attachment_id=attachment)
        self.assertIsNone(self.store.claim_notification())
        self.now += 61
        code = notice["notification_id"][11:21]
        self.store.ingest("fixture", [dict(peer="owner", source_id="pickup", text=f"/通知 取回 {code}",
                                          context_token="new-context", created_at=self.now)], "1")
        self.assertIsNone(self.store.claim_notification())
        self.assertTrue(wechat_schedule.tick(self.store))
        reply = self.store.claim_send()
        self.assertEqual(reply["attachment"]["id"], attachment)
        self.assertEqual(self.store.notification_status(notice["notification_id"])["status"], "expired")
        self.assertFalse(wechat_schedule.tick(self.store))

    def test_morning_deadlines_titles_and_expiry_reasons(self):
        from wechat_dot_bridge.wechat_notification_info import BEIJING
        from wechat_dot_bridge.wechat_operations import notification_command

        def at(hour, minute):
            return datetime(2026, 12, 11, hour, minute, tzinfo=BEIJING).timestamp()

        self.now = at(8, 0)
        early = self.store.queue_notification("## 科技早报\n正文", "test_morning-20261211", at(8, 30))
        ordinary = self.store.queue_notification("常规提醒", "ordinary-20261211", at(8, 30))
        premarket = self.store.queue_notification("【盘前提醒】\n正文", "preopen-20261211", at(9, 0))
        maximum = self.store.queue_notification("盘前解读", "preopen-later-20261211", at(10, 0))
        self.assertEqual([item["expires_at"] for item in (early, ordinary, premarket, maximum)],
                         [at(9, 15), at(8, 30), at(9, 0), at(9, 30)])
        self.assertIsNone(self.store.claim_notification())
        self.now = at(9, 1)
        self.inbound()
        claim = self.store.claim_notification()
        self.assertEqual(claim["notification_id"], early["notification_id"])
        self.store.finish_notification(claim["notification_id"], "accepted")
        expired = self.store.notification_status(premarket["notification_id"])
        self.assertEqual(expired["status"], "expired")
        self.assertNotIn("title", expired)
        code = premarket["notification_id"][11:21]
        report, _ = notification_command(self.store, "fixture", "owner", code)
        self.assertIn("盘前提醒", report)
        self.assertIn("截止 12月11日 09:00", report)

        self.now = at(9, 31)
        late = self.store.queue_notification("盘前提醒", "late-preopen-20261211", at(10, 0))
        self.assertEqual((late["status"], late["attempts"], late["expiry_reason"]),
                         ("expired", 0, "提交时已过发送截止时间"))
        self.assertEqual(late, self.store.queue_notification("盘前提醒", "late-preopen-20261211", at(10, 0)))
        self.assertIsNone(self.store.claim_notification())

    def test_notification_overview_keeps_older_misses_visible_and_paginates(self):
        from wechat_dot_bridge import wechat_schedule
        from wechat_dot_bridge.wechat_notification_info import BEIJING

        self.now = datetime(2026, 12, 11, 8, 0, tzinfo=BEIJING).timestamp()
        notices = [self.store.queue_notification(f"【早间来信 {i}】", f"fixture-{i}", self.now + 60)
                   for i in range(9)]
        daily_image = self.store.queue_notification("【收盘图片】", "image-fixture", self.now + 60,
                                                    attachment_id=self.image())
        self.store.claim_notification()
        self.now += 2 * 3600
        self.store.queue_notification("【策略更新】", "market_preopen_20261211", self.now + 60)
        self.inbound()
        for i in range(11):
            notice = self.store.queue_notification(f"【后续推送 {i}】", f"later-{i}", self.now + 60)
            self.assertEqual(self.store.claim_notification()["notification_id"], notice["notification_id"])
            self.store.finish_notification(notice["notification_id"], "accepted")

        wechat_schedule.setup(self.store)
        self.store.wechat_schedule_enabled = True
        for index, command in enumerate(("/通知", "/通知 过期 2"), start=2):
            self.store.ingest("fixture", [dict(peer="owner", source_id=str(index), text=command,
                                              context_token="test-context", created_at=self.now)], str(index))
            self.assertTrue(wechat_schedule.tick(self.store))

        overview, second_page = [row["text"] for row in self.store.db.execute(
            "SELECT text FROM replies ORDER BY rowid")]
        self.assertIn("接口已受理 11 · 已过期 10 · 已跳过 1", overview)
        self.assertIn("策略更新 · 已跳过", overview)
        self.assertIn("提交时已过发送截止时间", overview)
        self.assertIn(f"/通知 取回 {daily_image['notification_id'][11:21]}", overview)
        self.assertIn("/通知 过期 2", overview)
        self.assertIn("早间来信 0", second_page)
        self.assertIn("截止前微信会话未恢复", second_page)
        self.assertIn(notices[0]["notification_id"][11:21], second_page)
        self.assertNotIn("后续推送", second_page)

    def test_weekly_misses_group_dated_titles(self):
        from wechat_dot_bridge.wechat_notification_info import BEIJING
        from wechat_dot_bridge.wechat_operations import notification_week

        for day in (9, 10, 11):
            self.now = datetime(2026, 12, day, 8, 0, tzinfo=BEIJING).timestamp()
            self.store.queue_notification(f"【测试简报｜12月{day}日】", f"week-{day}", self.now + 60)
            self.assertIsNone(self.store.claim_notification())
        self.now += 90
        report = notification_week(self.store, "fixture", "owner")
        self.assertIn("测试简报 · 3/3 条", report)
        self.assertIn("截止前微信会话未恢复 3 条", report)

    def test_series_key_groups_title_changes_and_preserves_actual_plan(self):
        from wechat_dot_bridge.wechat_notification_info import BEIJING
        from wechat_dot_bridge.wechat_operations import notification_command, notification_week

        for day, title in ((9, "新科技资讯"), (10, "技术动态")):
            self.now = datetime(2026, 12, day, 9, 0, tzinfo=BEIJING).timestamp()
            notice = self.store.queue_notification(f"【{title}】", f"tech_daily_at_202612{day:02d}-0800", self.now - 60)
            self.assertEqual(notice["status"], "expired")
        report = notification_week(self.store, "fixture", "owner")
        self.assertIn("技术动态 · 2/2 条", report)
        details, _ = notification_command(self.store, "fixture", "owner", notice["notification_id"][11:21])
        self.assertIn("计划 12月10日 08:00 · 提交 12月10日 09:00", details)
        self.assertIn("提交时已过发送截止时间", details)
