import importlib.util
import tempfile
import unittest
from pathlib import Path

HAS_UPSTREAM = importlib.util.find_spec("wechat_dot_bridge") is not None


@unittest.skipUnless(HAS_UPSTREAM, "requires the pinned, prepared wechat2dot checkout")
class BridgeTests(unittest.TestCase):
    def test_wechat_request_runs_only_when_due_after_restart(self):
        from wechat_dot_bridge import wechat_schedule
        from wechat_dot_bridge.store import Store

        now = 1800000000
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory).resolve() / "state"
            store = Store(state, clock=lambda: now)
            try:
                store.import_binding(dict(id="account", owner="owner", token="token",
                                          base_url="https://ilinkai.weixin.qq.com"))
                store.set_enabled(True)
                wechat_schedule.setup(store)
                store.wechat_schedule_enabled = True
                request = dict(peer="owner", source_id="time-request", context_token="context",
                               text="请3分钟后给我发送今天的科技新闻汇总", created_at=now)
                self.assertEqual(store.ingest("account", [request], "1"), 1)
                self.assertEqual(store.ingest("account", [request], "2"), 0)
                self.assertEqual(store.list_pending(), [])
                self.assertTrue(wechat_schedule.tick(store))
                self.assertIn("已安排", store.claim_send()["text"])
                now += 179
                self.assertFalse(wechat_schedule.tick(store))
            finally:
                store.close()

            now += 1
            store = Store(state, clock=lambda: now)
            try:
                self.assertTrue(wechat_schedule.tick(store))
                self.assertFalse(wechat_schedule.tick(store))
                pending, = store.list_pending()
                message = store.read_message(pending["message_id"])
                self.assertIn("给我发送今天的科技新闻汇总", message["text"])
            finally:
                store.close()

    def test_same_binding_for_dot_codex_and_proactive_briefing(self):
        from wechat_dot_bridge import codex_queue
        from wechat_dot_bridge.store import Store

        now = 1800000000
        expires_at = now + 3600
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory).resolve() / "state"
            store = Store(state, clock=lambda: now)
            try:
                store.import_binding(dict(
                    id="fixture-account", owner="fixture-owner", token="fixture-token",
                    base_url="https://ilinkai.weixin.qq.com",
                ))
                store.set_enabled(True)
                codex_queue.setup(store)
                store.dotsandcodex_enabled = True
                common = dict(peer="fixture-owner", created_at=now, context_token="fixture-context")
                messages = [
                    dict(common, source_id="dot-message", text="19×23"),
                    dict(common, source_id="codex-message", text="/codex read README"),
                ]
                self.assertEqual(store.ingest("fixture-account", messages, "cursor"), 2)
                self.assertEqual(store.ingest("fixture-account", messages, "cursor"), 0)
                pending, = store.list_pending()
                self.assertEqual(store.read_message(pending["message_id"])["text"], "19×23")
                store.queue_reply(pending["message_id"], "437")
                self.assertTrue(codex_queue.tick(store, lambda prompt: {
                    "read README": "maple-437",
                }[prompt]))
                self.assertFalse(codex_queue.tick(store, lambda _: self.fail("duplicate")))
                for expected in ["437", "maple-437"]:
                    reply = store.claim_send()
                    self.assertEqual(reply["text"], expected)
                    self.assertEqual(reply["peer"], "fixture-owner")
                    store.finish_send(reply["message_id"], "accepted", reply_id=reply["reply_id"])
                store.configure_notifications(enabled=True)
                first = store.queue_notification("早报 fixture", "tech_morning_20270115", expires_at)
                again = store.queue_notification("早报 fixture", "tech_morning_20270115", expires_at)
                self.assertEqual(first["notification_id"], again["notification_id"])
            finally:
                store.close()

            # A scheduled run after restart uses retained context without new input.
            now += 180
            store = Store(state, clock=lambda: now)
            try:
                notice = store.claim_notification()
                self.assertEqual(notice["text"], "早报 fixture")
                self.assertEqual(notice["peer"], "fixture-owner")
                self.assertEqual(notice["context_token"], "fixture-context")
                self.assertEqual(notice["context_age_seconds"], 180)
                store.finish_notification(notice["notification_id"], "accepted")
                same = store.queue_notification("早报 fixture", "tech_morning_20270115", expires_at)
                self.assertEqual(same["status"], "accepted")
                self.assertIsNone(store.claim_notification())
            finally:
                store.close()
