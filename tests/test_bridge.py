import importlib.util
import io
import os
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

HAS_UPSTREAM = importlib.util.find_spec("wechat_dot_bridge") is not None
if not HAS_UPSTREAM and os.environ.get("DOTSANDCODEX_REQUIRE_BRIDGE_TESTS") == "1":
    raise RuntimeError("Bridge integration tests require the prepared wechat2dot package")


@unittest.skipUnless(HAS_UPSTREAM, "requires the pinned, prepared wechat2dot checkout")
class BridgeTests(unittest.TestCase):
    def test_latency_summary_separates_image_work_and_uses_last_final_part(self):
        from wechat_dot_bridge.store import Store
        from wechat_dot_bridge.timing import record
        from wechat_dot_bridge.wechat_latency import summarize

        now = 1800000000
        with tempfile.TemporaryDirectory() as directory, closing(Store(Path(directory) / "state", clock=lambda: now)) as store:
            store.import_binding(dict(id="account", owner="owner", token="token", base_url="https://ilinkai.weixin.qq.com"))
            store.set_enabled(True)
            common = dict(peer="owner", context_token="context", created_at=now, received_at=now)
            store.ingest("account", [
                dict(common, source_id="plain", text="我的普通消息"),
                dict(common, source_id="image", text="[微信图片]", attachments=[{"kind": "image", "name": "fixture.png"}]),
                dict(common, source_id="edit", text="把这张图背景换成蓝色"),
            ], "1")
            ids = [row["id"] for row in store.db.execute("SELECT id FROM messages ORDER BY rowid")]
            for mid in ids:
                record(store, mid, "event_start", at=now + 1)
                record(store, mid, "event_result", at=now + 2, outcome="acknowledged")
                record(store, mid, "read_dispatch", at=now + 4)
            store.record_tool_call("list_pending_weixin_messages", None, "ok", started_at=now + 3)
            plain = ids[0]
            receipt = store.queue_reply(plain, "已回复", reply_key="fixture")
            reply_id = receipt["reply_id"]
            store.db.execute("UPDATE replies SET status='accepted' WHERE client_id=?", (reply_id,))
            record(store, plain, "weixin_accepted", at=now + 5, outcome="accepted", reply_id=reply_id)
            record(store, plain, "weixin_accepted", at=now + 6, outcome="accepted", reply_id=reply_id)

            result = summarize(store)
            for kind in ("text", "image_read", "image_edit"):
                self.assertEqual(result["groups"][kind]["messages"], 1)
            text = result["groups"]["text"]["phase_ms"]
            self.assertEqual(text["receive_to_first_accept"], {"n": 1, "p50": 5000, "p90": 5000})
            self.assertEqual(text["receive_to_final_accept"], {"n": 1, "p50": 6000, "p90": 6000})
            self.assertEqual(result["text_before_read"]["unlinked_tool_calls_in_windows"], {"list_pending_weixin_messages": 1})
            self.assertNotIn("我的普通消息", str(result))

    def test_expired_attachment_releases_schedule_and_status_query(self):
        from PIL import Image
        from wechat_dot_bridge import wechat_schedule
        from wechat_dot_bridge.artifacts import stage_bytes
        from wechat_dot_bridge.store import Store

        now = 1800000000
        with tempfile.TemporaryDirectory() as directory, closing(Store(Path(directory) / "state", clock=lambda: now)) as store:
            store.import_binding(dict(id="account", owner="owner", token="token", base_url="https://ilinkai.weixin.qq.com"))
            store.set_enabled(True)
            wechat_schedule.setup(store)
            store.wechat_schedule_enabled = True
            picture = io.BytesIO()
            Image.new("RGB", (16, 16)).save(picture, format="PNG")
            attachment = stage_bytes(store, picture.getvalue(), "fixture.png", "image")["attachment_id"]
            scheduled = wechat_schedule.schedule_attachment(store, now + 8 * 86400, "fixture", attachment, "fixture")
            now += 8 * 86400
            store.cleanup_media()
            self.assertTrue(wechat_schedule.tick(store))
            store.ingest("account", [dict(peer="owner", source_id="query", context_token="new", created_at=now,
                                          text=f"/任务 {wechat_schedule.schedule_code(scheduled)}")], "1")
            self.assertTrue(wechat_schedule.tick(store))
            reply = store.db.execute("SELECT text FROM replies").fetchone()[0]
            self.assertIn("附件已失效", reply)
            self.assertFalse(wechat_schedule.tick(store))

    def test_project_limit_cancel_result_and_durable_bridge_recovery(self):
        from wechat_dot_bridge import codex_queue, wechat_schedule
        from wechat_dot_bridge.store import Store

        now = 1800000000
        with tempfile.TemporaryDirectory() as directory, closing(Store(Path(directory) / "state", clock=lambda: now)) as store:
            store.import_binding(dict(id="account", owner="owner", token="token", base_url="https://ilinkai.weixin.qq.com"))
            store.set_enabled(True)
            codex_queue.setup(store)
            wechat_schedule.setup(store)
            store.dotsandcodex_enabled = True
            store.wechat_schedule_enabled = True
            limit = codex_queue.LANE_CAPACITY["project"]
            for number in range(limit + 1):
                store.ingest("account", [dict(peer="owner", source_id=str(number), context_token=str(number),
                                              created_at=now, text="/codex read README")], str(number))
            waiting = store.db.execute("SELECT message_id FROM dotsandcodex_jobs WHERE state='waiting' ORDER BY rowid").fetchall()
            self.assertEqual(len(waiting), limit)
            self.assertTrue(codex_queue.tick(store, lane="quick"))
            self.assertIn("队列已满", store.db.execute("SELECT text FROM replies").fetchone()[0])
            code = codex_queue.task_code(waiting[1][0])
            with store._transaction():
                self.assertIn("已取消", codex_queue.task_action(store, "account", "owner", code, "cancel_run"))
            first = waiting[0][0]
            attempts = []

            def execute(job):
                attempts.append(job["message_id"])
                return ("finished", "saved reply") if len(attempts) == 2 else None

            self.assertFalse(codex_queue.tick(store, lane="project", execute_job=execute))
            codex_queue.recover(store)
            self.assertTrue(codex_queue.tick(store, lane="project", execute_job=execute))
            self.assertEqual(attempts, [first, first])
            self.assertIn("saved reply", codex_queue.task_action(store, "account", "owner", codex_queue.task_code(first), "result"))

    def test_codex_schedule_checks_expiry_after_dispatch(self):
        from wechat_dot_bridge import codex_queue, wechat_schedule
        from wechat_dot_bridge.store import Store

        now = 1800000000
        with tempfile.TemporaryDirectory() as directory, closing(Store(Path(directory) / "state", clock=lambda: now)) as store:
            store.import_binding(dict(id="account", owner="owner", token="token", base_url="https://ilinkai.weixin.qq.com"))
            store.set_enabled(True)
            codex_queue.setup(store)
            wechat_schedule.setup(store)
            store.dotsandcodex_enabled = True
            store.wechat_schedule_enabled = True
            store.ingest("account", [dict(peer="owner", source_id="schedule", context_token="context", created_at=now,
                                          text="/定时 1分钟 c 检查项目；逾期 1 分钟跳过")], "1")
            self.assertTrue(wechat_schedule.tick(store))
            now += 60
            self.assertTrue(wechat_schedule.tick(store))
            now += 61
            self.assertTrue(codex_queue.tick(store, lane="project", execute_job=lambda _: self.fail("expired job ran")))
            self.assertEqual(store.db.execute("SELECT outcome FROM codex_task_runs").fetchone()[0], "expired")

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

    def test_original_schedule_code_tracks_expiry_timeout_and_wechat_status_after_restart(self):
        from wechat_dot_bridge import codex_queue, wechat_schedule
        from wechat_dot_bridge.store import Store

        now = 1800000000
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory).resolve() / "state"
            with closing(Store(state, clock=lambda: now)) as store:
                store.import_binding(dict(id="account", owner="owner", token="token",
                                          base_url="https://ilinkai.weixin.qq.com"))
                store.set_enabled(True)
                codex_queue.setup(store)
                wechat_schedule.setup(store)
                store.dotsandcodex_enabled = True
                store.wechat_schedule_enabled = True
                common = dict(peer="owner", context_token="context", created_at=now)
                store.ingest("account", [
                    dict(common, source_id="briefing", text="/定时 1分钟 给我发早报；逾期 1 分钟跳过"),
                    dict(common, source_id="project", text="/定时 1分钟 c 检查项目；逾期补跑"),
                ], "1")
                expired, project = (row[0] for row in store.db.execute("SELECT id FROM messages ORDER BY rowid"))
                project_code = wechat_schedule.schedule_code(project)
                self.assertTrue(wechat_schedule.tick(store))
                self.assertTrue(wechat_schedule.tick(store))
                self.assertIn("等待触发", wechat_schedule.status_text(store, "account", "owner", project_code))

            now += 121
            with closing(Store(state, clock=lambda: now)) as store:
                codex_queue.setup(store)
                wechat_schedule.setup(store)
                store.dotsandcodex_enabled = True
                store.wechat_schedule_enabled = True
                self.assertTrue(wechat_schedule.tick(store))
                self.assertTrue(wechat_schedule.tick(store))
                self.assertFalse(wechat_schedule.tick(store))
                self.assertEqual(store.list_pending(), [])
                self.assertIn("已过期跳过", wechat_schedule.status_text(store, "account", "owner",
                                                                  wechat_schedule.schedule_code(expired)))
                self.assertIn("排队中", wechat_schedule.status_text(store, "account", "owner", project_code))

                def execute(prompt):
                    self.assertEqual(prompt, "检查项目")
                    self.assertIn("执行中", wechat_schedule.status_text(store, "account", "owner", project_code))
                    return codex_queue.TIMEOUT + "\n新增 partial.txt"

                self.assertTrue(codex_queue.tick(store, execute))
                run = store.db.execute("SELECT message_id,reply_id FROM codex_task_runs").fetchone()
                result = store.db.execute("SELECT text FROM replies WHERE client_id=?", (run["reply_id"],)).fetchone()
                self.assertIn("任务编号：" + project_code, result["text"])
                self.assertIn("新增 partial.txt", result["text"])
                for delivery, label in (("failed", "发送失败"), ("uncertain", "送达待核对"), ("accepted", "微信接口已接收")):
                    store.db.execute("UPDATE replies SET status=? WHERE client_id=?", (delivery, run["reply_id"]))
                    status = wechat_schedule.status_text(store, "account", "owner", project_code)
                    self.assertIn("执行超时 · " + label, status)
                store.ingest("account", [dict(common, source_id="query", text=f"/任务 {project_code}",
                                              created_at=now)], "2")
                query = store.db.execute("SELECT id FROM messages WHERE source_id='query'").fetchone()[0]
                self.assertTrue(wechat_schedule.tick(store))
                reply = store.db.execute("SELECT text FROM replies WHERE message_id=?", (query,)).fetchone()
                self.assertIn("执行超时 · 微信接口已接收", reply["text"])
                self.assertIsNone(wechat_schedule.status_text(store, "account", "other", project_code))

    def test_pending_schedule_survives_history_cleanup_without_codex(self):
        from wechat_dot_bridge import wechat_schedule
        from wechat_dot_bridge.maintenance import cleanup_history
        from wechat_dot_bridge.store import Store

        now = 1800000000
        with tempfile.TemporaryDirectory() as directory, closing(
            Store(Path(directory).resolve() / "state", clock=lambda: now)
        ) as store:
            store.import_binding(dict(id="account", owner="owner", token="token",
                                      base_url="https://ilinkai.weixin.qq.com"))
            store.set_enabled(True)
            wechat_schedule.setup(store)
            store.wechat_schedule_enabled = True
            store.ingest("account", [dict(peer="owner", context_token="old", created_at=now,
                                          source_id="schedule", text="/定时 4320分钟 给我发进度")], "1")
            original = store.db.execute("SELECT id FROM messages WHERE source_id='schedule'").fetchone()[0]
            self.assertTrue(wechat_schedule.tick(store))
            store.db.execute("UPDATE replies SET status='accepted' WHERE message_id=?", (original,))
            now += 2 * 86400
            store.ingest("account", [dict(peer="owner", context_token="new", created_at=now,
                                          source_id="query", text=f"/任务 {wechat_schedule.schedule_code(original)}")], "2")
            cleanup_history(store, days=1, apply=True)
            self.assertTrue(store.db.execute("SELECT 1 FROM messages WHERE id=?", (original,)).fetchone())
            self.assertTrue(wechat_schedule.tick(store))
            reply = store.db.execute("""SELECT r.text FROM replies r JOIN messages m ON m.id=r.message_id
                                        WHERE m.source_id='query'""").fetchone()
            self.assertIn("等待触发", reply["text"])
            now += 86400
            self.assertTrue(wechat_schedule.tick(store))
            dot, = store.list_pending()
            store.queue_reply(dot["message_id"], "进度已整理")
            status = wechat_schedule.status_text(store, "account", "owner", wechat_schedule.schedule_code(original))
            self.assertIn("执行完成 · 等待发送", status)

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
            store.ingest("account", [dict(peer="owner", source_id="generate", text="c " + prompt,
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
            reply, = store.db.execute("SELECT text FROM replies WHERE text LIKE '【任务状态】%'").fetchone()
            self.assertIn("执行完成", reply)
            self.assertIn("按你发来的指令生成图片", reply)

    def test_ordinary_messages_do_not_create_execution_tasks(self):
        from wechat_dot_bridge import codex_queue
        from wechat_dot_bridge.store import Store

        now = 1800000000
        with tempfile.TemporaryDirectory() as directory, closing(Store(Path(directory) / "state", clock=lambda: now)) as store:
            store.import_binding(dict(id="account", owner="owner", token="token", base_url="https://ilinkai.weixin.qq.com"))
            store.set_enabled(True)
            codex_queue.setup(store)
            store.dotsandcodex_enabled = True
            common = dict(peer="owner", context_token="context", created_at=now)
            store.ingest("account", [dict(common, source_id="question", text="解读下"),
                                     dict(common, source_id="photo", text="[微信图片]",
                                          attachments=[{"kind": "image", "name": "photo.png"}]),
                                     dict(common, source_id="image-request", text="给我生成一张雪景图片"),
                                     dict(common, source_id="limits", text="额度")], "1")
            self.assertTrue(codex_queue.tick(store, get_limits=lambda: "额度查询成功", lane="quick"))
            self.assertEqual(len(store.list_pending()), 3)
            self.assertFalse(codex_queue.tick(store, lambda _: self.fail("ordinary input must not execute")))
            store.ingest("account", [dict(common, source_id="explicit", text="c:给我生成一张雪景图片")], "2")

            def fail(_prompt):
                raise codex_queue.ImageTaskError("无法连接图片执行器。")

            self.assertTrue(codex_queue.tick(store, generate_image=fail, lane="image"))
            status = codex_queue.task_status_text(store, store.get_binding(), "")
            self.assertIn("内容：按你发来的指令生成图片", status)
            self.assertIn("原因：无法连接图片执行器。", status)
            self.assertIn("执行失败", status)

    def test_quoted_image_question_stays_in_original_wechat_flow(self):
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
                                     dict(common, source_id="quote", text="/codex 排第一的 APP 是什么？",
                                          quotes=[{"source_id": "chart-1"}]),
                                     dict(common, source_id="weather", text="今天深圳天气怎么样？"),
                                     dict(common, source_id="quote-text", text="这里显示了什么？",
                                          quotes=[{"source_id": "chat"}])], "2")
            self.assertEqual(len(store.list_pending()), 6)
            self.assertFalse(codex_queue.tick(store, lambda _: self.fail("quoted images stay in the default flow")))
            quoted_id, = store.db.execute("SELECT id FROM messages WHERE source_id='quote'").fetchone()
            self.assertEqual(store.attachment_metadata(quoted_id)[0]["attachment_id"], pending["id"])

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
        from datetime import datetime

        from wechat_dot_bridge import codex_queue
        from wechat_dot_bridge.store import Store
        from wechat_dot_bridge.wechat_notification_info import BEIJING

        now = datetime(2027, 1, 15, 8, tzinfo=BEIJING).timestamp()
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
