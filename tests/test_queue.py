import sqlite3
import unittest
from contextlib import contextmanager

import codex_queue as queue


class StoreFixture:
    def __init__(self):
        self.db = sqlite3.connect(":memory:", isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            PRAGMA foreign_keys=ON;
            CREATE TABLE messages(id TEXT PRIMARY KEY, account TEXT, peer TEXT);
            CREATE TABLE message_work(message_id TEXT PRIMARY KEY, state TEXT, updated_at INT);
            INSERT INTO messages VALUES ('m1', 'bot', 'owner');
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

    def queue_reply(self, message_id, text, *, reply_key, notice):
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

    def test_commit_replay_does_not_run_codex_twice(self):
        with self.store._transaction():
            queue.enqueue(self.store, "m1", "read README", False)
        self.assertEqual(self.store.db.execute("SELECT state FROM message_work").fetchone()[0], "completed")
        calls = []

        def execute(prompt):
            calls.append(prompt)
            return "maple-437"

        self.store.unavailable = True
        with self.assertRaises(RuntimeError):
            queue.tick(self.store, execute)
        queue.recover(self.store)
        self.store.unavailable = False
        self.assertTrue(queue.tick(self.store, execute))
        self.assertFalse(queue.tick(self.store, execute))
        self.assertEqual(calls, ["read README"])
        self.assertEqual(list(self.store.replies.values()), ["maple-437"])

    def test_interrupted_request_reports_instead_of_reexecuting(self):
        with self.store._transaction():
            queue.enqueue(self.store, "m1", "read README", False)
            self.store.db.execute("UPDATE dotsandcodex_jobs SET state='running'")
        queue.recover(self.store)
        self.assertTrue(queue.tick(self.store, lambda _: self.fail("must not execute again")))
        self.assertEqual(list(self.store.replies.values()), [queue.INTERRUPTED])

    def test_media_does_not_reach_codex(self):
        with self.store._transaction():
            queue.enqueue(self.store, "m1", "inspect attachment", True)
        self.assertTrue(queue.tick(self.store, lambda _: self.fail("must not execute")))
        self.assertIn("文字", list(self.store.replies.values())[0])
