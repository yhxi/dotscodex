import sqlite3
import unittest
from contextlib import contextmanager
from threading import RLock
from unittest.mock import patch

import codex_queue as queue


class StoreFixture:
    def __init__(self):
        self.lock = RLock()
        self.db = sqlite3.connect(":memory:", isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            PRAGMA foreign_keys=ON;
            CREATE TABLE messages(id TEXT PRIMARY KEY, account TEXT, peer TEXT, created_at REAL);
            CREATE TABLE message_work(message_id TEXT PRIMARY KEY, state TEXT, updated_at INT);
            CREATE TABLE attachments(id TEXT PRIMARY KEY, status TEXT);
            INSERT INTO messages VALUES ('m1', 'bot', 'owner', 100);
            INSERT INTO message_work VALUES ('m1', 'waiting', 0);
        """)
        self.replies = {}
        self.unavailable = False

    @contextmanager
    def _transaction(self):
        self.db.execute("BEGIN")
        try:
            yield
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    def clock(self):
        return 100

    def get_binding(self):
        return dict(id="bot", owner="owner", enabled=True, status="ready")

    def queue_reply(self, message_id, text, *, reply_key, notice, attachment_id=None):
        key = (message_id, reply_key)
        self.replies.setdefault(key, text)
        if self.unavailable:
            raise RuntimeError("interrupted after queueing")


class QueueTests(unittest.TestCase):
    def setUp(self):
        self.store = StoreFixture()
        self.addCleanup(self.store.db.close)
        queue.setup(self.store)

    def test_routes_only_explicit_command(self):
        self.assertIsNone(queue.route("/codex-not-a-command"))
        self.assertIsNone(queue.route("小D，请解释 /codex"))
        self.assertEqual(queue.route(" /codex\n查看 README "), "查看 README")
        self.assertEqual(queue.route("/codex"), "")
        for message in ("c 查看 README", "c:查看 README", "c：查看 README", " c:\n查看 README  "):
            with self.subTest(message=message):
                self.assertEqual(queue.route(message), "查看 README")
        self.assertIsNone(queue.route("c"))
        self.assertIsNone(queue.route(r"c:\docs\README.md"))
        self.assertIsNone(queue.route("小D，解释 c: 前缀"))

    def test_limits_errors_distinguish_service_timeout_and_login(self):
        for status, expected in ((401, queue.LIMITS_LOGIN), (429, queue.LIMITS_BUSY),
                                 (502, queue.LIMITS_FAILED), (504, queue.LIMITS_TIMEOUT)):
            with self.subTest(status=status), patch.object(queue, "UnixConnection") as connection:
                response = connection.return_value.getresponse.return_value
                response.status = status
                self.assertEqual(queue.request_limits("/unused.sock"), expected)
                response.read.assert_not_called()
                connection.return_value.close.assert_called_once()
        for error, expected in ((TimeoutError(), queue.LIMITS_TIMEOUT), (FileNotFoundError(), queue.LIMITS_FAILED)):
            with self.subTest(error=type(error)), patch.object(queue, "UnixConnection") as connection:
                connection.return_value.request.side_effect = error
                self.assertEqual(queue.request_limits("/unused.sock"), expected)

    def test_quota_and_progress_can_run_while_a_task_is_running(self):
        with self.store._transaction():
            self.store.db.execute("INSERT INTO messages VALUES ('m2','bot','owner',100)")
            self.store.db.execute("INSERT INTO message_work VALUES ('m2','waiting',100)")
            queue.enqueue(self.store, "m1", "long task", False)
            queue.enqueue(self.store, "m2", "", False, limits=True)
        def execute(_prompt):
            self.assertFalse(queue.queue_progress(self.store))
            self.store.db.execute("UPDATE dotsandcodex_jobs SET started_at=95 WHERE message_id='m1'")
            self.assertTrue(queue.queue_progress(self.store))
            self.assertFalse(queue.queue_progress(self.store))
            self.assertTrue(queue.tick(self.store, get_limits=lambda: "usage", lane="quick"))
            self.assertIn(("m2", queue.REPLY_KEY), self.store.replies)
            return "done"
        self.assertTrue(queue.tick(self.store, execute, lane="project"))

    def test_image_generation_matches_requests_without_capturing_image_discussion(self):
        prompt = "给我生成一张下雪的图片"
        self.assertEqual(queue.image_generation_prompt(prompt), prompt)
        self.assertEqual(queue.image_generation_prompt("c " + prompt), prompt)
        self.assertEqual(queue.image_generation_prompt("画一张雪景"), "画一张雪景")
        self.assertIsNone(queue.image_generation_prompt("怎么生成图片？"))

    def test_commit_replay_does_not_run_codex_twice(self):
        with self.store._transaction():
            queue.enqueue(self.store, "m1", "read README", False)
        self.assertEqual(self.store.db.execute("SELECT state FROM message_work").fetchone()[0], "completed")
        calls = []

        def execute(prompt):
            calls.append(prompt)
            return "maple-437"

        self.store.unavailable = True
        with self.assertRaises(RuntimeError), patch.object(queue.time, "monotonic", side_effect=[10, 12.5]):
            queue.tick(self.store, execute)
        queue.recover(self.store)
        self.store.unavailable = False
        self.assertTrue(queue.tick(self.store, execute))
        self.assertFalse(queue.tick(self.store, execute))
        self.assertEqual(calls, ["read README"])
        self.assertEqual(list(self.store.replies.values()), ["maple-437\n\n用时 2.5 秒\n任务编号：m1"])

    def test_interrupted_request_reports_instead_of_reexecuting(self):
        with self.store._transaction():
            queue.enqueue(self.store, "m1", "read README", False)
            self.store.db.execute("UPDATE dotsandcodex_jobs SET state='running',started_at=88")
        queue.recover(self.store)
        self.assertTrue(queue.tick(self.store, lambda _: self.fail("must not execute again")))
        self.assertEqual(list(self.store.replies.values()), [queue.INTERRUPTED + "\n\n从开始到服务恢复经过 12.0 秒\n任务编号：m1"])

    def test_media_does_not_reach_codex(self):
        with self.store._transaction():
            queue.enqueue(self.store, "m1", "inspect attachment", True)
        self.assertTrue(queue.tick(self.store, lambda _: self.fail("must not execute")))
        self.assertIn("文字", list(self.store.replies.values())[0])

    def test_quota_query_uses_read_only_callback(self):
        for message in ("额度", "限额？", "还剩多少额度", "/codex 额度", "c 额度", "c：限额", "5小时和周限情况"):
            with self.subTest(message=message):
                self.assertTrue(queue.is_limits_query(message))
        self.assertFalse(queue.is_limits_query("帮我修改这个项目的额度规则"))
        with self.store._transaction():
            queue.enqueue(self.store, "m1", "", False, limits=True)
        snapshot = {
            "primary": {"windowDurationMins": 10080, "usedPercent": 23, "resetsAt": 1730947200},
            "secondary": {"windowDurationMins": 300, "usedPercent": 44, "resetsAt": 1730947200},
        }
        self.assertTrue(queue.tick(self.store, lambda _: self.fail("must not run a model task"),
                                   lambda: queue.format_limits(snapshot)))
        reply, = self.store.replies.values()
        self.assertIn("5 小时限额：已用 44%，剩余 56%", reply)
        self.assertIn("每周限额：已用 23%，剩余 77%", reply)
        self.assertIn("北京时间", reply)
