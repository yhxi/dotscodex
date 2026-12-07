import importlib.util
import io
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

HAS_UPSTREAM = importlib.util.find_spec("wechat_dot_bridge") is not None


@unittest.skipUnless(HAS_UPSTREAM, "requires the pinned, prepared wechat2dot checkout")
class BridgeTests(unittest.TestCase):
    def test_prepared_image_is_queued_once_when_due(self):
        from PIL import Image
        from wechat_dot_bridge import wechat_schedule
        from wechat_dot_bridge.artifacts import stage_bytes
        from wechat_dot_bridge.store import Store

        now = 1800000000
        with tempfile.TemporaryDirectory() as directory, closing(
            Store(Path(directory).resolve() / "state", clock=lambda: now)
        ) as store:
            store.import_binding(dict(id="account", owner="owner", token="token",
                                      base_url="https://ilinkai.weixin.qq.com"))
            store.set_enabled(True)
            wechat_schedule.setup(store)
            image = io.BytesIO()
            Image.new("RGB", (16, 16), (255, 255, 255)).save(image, format="PNG")
            attachment = stage_bytes(store, image.getvalue(), "report.png", "image")["attachment_id"]
            due_at = now + 60
            identifier = wechat_schedule.schedule_attachment(store, due_at, "周榜", attachment, "report")
            self.assertEqual(wechat_schedule.schedule_attachment(store, due_at, "周榜", attachment, "report"), identifier)
            self.assertFalse(wechat_schedule.tick(store))
            self.assertEqual(store.list_pending(), [])
            now += 60
            self.assertTrue(wechat_schedule.tick(store))
            self.assertFalse(wechat_schedule.tick(store))
            saved, = store.db.execute("SELECT attachment_id FROM replies WHERE message_id=?", (identifier,)).fetchone()
            self.assertEqual(saved, attachment)

    def test_natural_and_prefixed_schedules_use_the_expected_engine(self):
        from datetime import datetime
        from wechat_dot_bridge import codex_queue, wechat_schedule
        from wechat_dot_bridge.store import Store

        now = datetime(2026, 12, 7, 12, 0, tzinfo=wechat_schedule.BEIJING).timestamp()
        tomorrow = wechat_schedule.route("给我加一条自动化任务，明天上午9点执行：c 检查项目")
        today = wechat_schedule.route("今天13：00给我发一个GitHub的AI周榜，用图片发我微信")
        self.assertEqual(tomorrow.prompt, "c 检查项目")
        self.assertEqual(wechat_schedule.due_label(wechat_schedule.schedule_time(tomorrow, now)[0]), "12月08日 09:00")
        self.assertEqual(wechat_schedule.due_label(wechat_schedule.schedule_time(today, now)[0]), "12月07日 13:00")
        vague = wechat_schedule.route("以后每周一10点多给我发 GitHub 周榜")
        self.assertEqual(wechat_schedule.schedule_time(vague, now), (None, None))

        with tempfile.TemporaryDirectory() as directory, closing(
            Store(Path(directory).resolve() / "state", clock=lambda: now)
        ) as store:
            store.import_binding(dict(id="account", owner="owner", token="token",
                                      base_url="https://ilinkai.weixin.qq.com"))
            store.set_enabled(True)
            codex_queue.setup(store)
            wechat_schedule.setup(store)
            store.dotsandcodex_enabled = True
            store.wechat_schedule_enabled = True
            common = dict(peer="owner", context_token="context", created_at=now)
            store.ingest("account", [dict(common, source_id="once", text="/定时 1分钟 c 检查项目"),
                                     dict(common, source_id="weekly", text="以后每周一上午10点半给我发 GitHub 周榜")], "1")
            self.assertTrue(wechat_schedule.tick(store))
            self.assertTrue(wechat_schedule.tick(store))
            listing = wechat_schedule.list_tasks(store, "account", "owner")
            self.assertIn("Codex", listing)
            self.assertIn("小D · 每周", listing)
            now += 60
            self.assertTrue(wechat_schedule.tick(store))
            self.assertEqual(store.list_pending(), [])
            self.assertTrue(codex_queue.tick(store, lambda prompt: "done" if prompt == "检查项目" else self.fail(prompt)))
            weekly = store.db.execute("SELECT * FROM wechat_scheduled_tasks").fetchone()
            self.assertEqual(wechat_schedule.due_label(weekly["due_at"]), "12月14日 10:30")
            now = weekly["due_at"]
            self.assertTrue(wechat_schedule.tick(store))
            dot, = store.list_pending()
            self.assertIn("GitHub 周榜", store.read_message(dot["message_id"])["text"])
            code = wechat_schedule.schedule_code(weekly["message_id"])
            store.ingest("account", [dict(common, source_id="cancel", text=f"/定时 取消 {code}", created_at=now)], "2")
            self.assertIn("没有待执行任务", wechat_schedule.list_tasks(store, "account", "owner"))

    def test_generated_image_is_sent_as_an_attachment(self):
        from PIL import Image
        from wechat_dot_bridge import codex_queue
        from wechat_dot_bridge.store import Store

        with tempfile.TemporaryDirectory() as directory, closing(
            Store(Path(directory).resolve() / "state", clock=lambda: 1800000000)
        ) as store:
            store.import_binding(dict(id="account", owner="owner", token="token",
                                      base_url="https://ilinkai.weixin.qq.com"))
            store.set_enabled(True)
            codex_queue.setup(store)
            store.dotsandcodex_enabled = True
            prompt = "给我生成一张下雪的图片"
            store.ingest("account", [dict(peer="owner", source_id="generate", text=prompt,
                                         context_token="context", created_at=1800000000)], "1")
            store.ingest("account", [dict(peer="owner", source_id="project", text="c 读取项目",
                                         context_token="context", created_at=1800000000.1)], "2")
            self.assertEqual(store.list_pending(), [])
            image = io.BytesIO()
            Image.new("RGB", (16, 16), (255, 255, 255)).save(image, format="PNG")

            def generate(text):
                self.assertEqual(text, prompt)
                self.assertIn("执行中", codex_queue.task_status_text(store, store.get_binding(), ""))
                self.assertTrue(codex_queue.tick(store, lambda _: "project reply", lane="project"))
                return image.getvalue()

            self.assertTrue(codex_queue.tick(store, lambda _: self.fail("must generate an image"),
                                             generate_image=generate, lane="image"))
            attachment_id, = store.db.execute("SELECT attachment_id FROM replies WHERE attachment_id IS NOT NULL").fetchone()
            attachment = store.read_attachment(attachment_id)
            self.assertEqual(attachment["kind"], "image")
            self.assertEqual(attachment["data"], image.getvalue())
            image_id, = store.db.execute("SELECT message_id FROM codex_task_runs WHERE kind='image_generation'").fetchone()
            code = codex_queue.task_code(image_id)
            store.ingest("account", [dict(peer="owner", source_id="status", text=f"/任务 {code}",
                                         context_token="context", created_at=1800000000.2)], "3")
            self.assertTrue(codex_queue.tick(store, lane="quick"))
            reply, = store.db.execute("SELECT text FROM replies WHERE text LIKE '【Codex 任务】%'").fetchone()
            self.assertIn("生图 · 执行完成", reply)

    def test_short_image_followup_waits_for_out_of_order_photo(self):
        from PIL import Image
        from wechat_dot_bridge import codex_queue
        from wechat_dot_bridge.store import Store

        now = 1800000000
        with tempfile.TemporaryDirectory() as directory, closing(
            Store(Path(directory).resolve() / "state", clock=lambda: now)
        ) as store:
            store.import_binding(dict(id="account", owner="owner", token="token",
                                      base_url="https://ilinkai.weixin.qq.com"))
            store.set_enabled(True)
            codex_queue.setup(store)
            store.dotsandcodex_enabled = True
            common = dict(peer="owner", context_token="context")
            store.ingest("account", [dict(common, source_id="question", text="解读下", created_at=now)], "1")
            self.assertEqual(store.list_pending(), [])
            self.assertFalse(codex_queue.tick(store, lambda _: self.fail("too early")))
            now += 1
            store.ingest("account", [dict(common, source_id="photo", text="[微信图片]", created_at=now,
                                         attachments=[{"kind": "image", "name": "photo.png"}])], "2")
            self.assertFalse(codex_queue.tick(store, lambda _: self.fail("attachment still pending")))
            now += 2
            self.assertTrue(codex_queue.tick(store, lambda _: self.fail("only resolve the attachment")))
            self.assertFalse(codex_queue.tick(store, lambda _: self.fail("attachment downloading")))
            image = io.BytesIO()
            Image.new("RGB", (10, 10), (255, 0, 0)).save(image, format="PNG")
            store.finish_attachment(store.next_attachment()["id"], image.getvalue())
            seen = []

            def answer(prompt, _image):
                seen.append(prompt)
                return "截图说明"

            for _ in range(2):
                self.assertTrue(codex_queue.tick(store, lambda _: self.fail("must use vision"), view_image=answer))
            self.assertEqual(seen, [codex_queue.IMAGE_OVERVIEW_PROMPT, "解读下"])

            now += 200
            store.ingest("account", [dict(common, source_id="no-photo", text="解释一下", created_at=now)], "3")
            now += 3
            self.assertTrue(codex_queue.tick(store, lambda _: self.fail("must go back to Dot")))
            normal, = store.list_pending()
            self.assertEqual(store.read_message(normal["message_id"])["text"], "解释一下")

    def test_quoted_image_question_uses_that_attachment(self):
        from PIL import Image
        from wechat_dot_bridge import codex_queue
        from wechat_dot_bridge.store import Store

        now = 1800000000
        with tempfile.TemporaryDirectory() as directory, closing(
            Store(Path(directory).resolve() / "state", clock=lambda: now)
        ) as store:
            store.import_binding(dict(id="account", owner="owner", token="token",
                                      base_url="https://ilinkai.weixin.qq.com"))
            store.set_enabled(True)
            codex_queue.setup(store)
            store.dotsandcodex_enabled = True
            common = dict(peer="owner", created_at=now, context_token="context")
            store.ingest("account", [dict(common, source_id="message:chart-1", text="[微信图片]",
                                         attachments=[{"kind": "image", "name": "chart.png"}])], "1")
            pending = store.next_attachment()
            data = io.BytesIO()
            Image.new("RGB", (10, 10), (255, 0, 0)).save(data, format="PNG")
            store.finish_attachment(pending["id"], data.getvalue())
            store.ingest("account", [dict(common, source_id="followup", text="这里显示了什么？"),
                                     dict(common, source_id="message:chat", text="聊聊 GitHub"),
                                     dict(common, source_id="quote", text="排第一的 APP 是什么？",
                                          quotes=[{"source_id": "chart-1"}]),
                                     dict(common, source_id="weather", text="今天深圳天气怎么样？"),
                                     dict(common, source_id="quote-text", text="这里显示了什么？",
                                          quotes=[{"source_id": "chat"}])], "2")
            self.assertEqual(len(store.list_pending()), 3)
            questions = []

            def answer(prompt, image):
                questions.append(prompt)
                self.assertEqual(Image.open(io.BytesIO(image)).size, (10, 10))
                return "图中榜首"

            for _ in range(3):
                self.assertTrue(codex_queue.tick(store, lambda _: self.fail("must use vision"), view_image=answer))
            self.assertEqual(questions, [codex_queue.IMAGE_OVERVIEW_PROMPT, "这里显示了什么？", "排第一的 APP 是什么？"])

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
                    dict(common, source_id="codex-message", text="c read README"),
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
                dot_reply = store.claim_send()
                self.assertEqual(dot_reply["text"], "437")
                self.assertEqual(dot_reply["peer"], "fixture-owner")
                store.finish_send(dot_reply["message_id"], "accepted", reply_id=dot_reply["reply_id"])
                codex_reply = store.claim_send()
                self.assertRegex(codex_reply["text"], r"^maple-437\n\n用时 \d+\.\d 秒\n任务编号：[0-9a-f]{10}$")
                self.assertEqual(codex_reply["peer"], "fixture-owner")
                store.finish_send(codex_reply["message_id"], "accepted", reply_id=codex_reply["reply_id"])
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
