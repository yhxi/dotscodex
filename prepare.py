"""Fetch pinned releases and apply the small bridge integration."""

import argparse
import shutil
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DOT_REV = "c7d920fc4a7db697e1ebb08b81843cdd51a4cb11"


def checkout(name, repo, revision):
    target = ROOT / ".upstream" / name
    if not target.exists():
        target.parent.mkdir(exist_ok=True)
        subprocess.run(["git", "clone", "--no-checkout", repo, target], check=True)
    subprocess.run(["git", "-C", target, "checkout", "--detach", revision], check=True)
    return target


def replace_once(path, old, new):
    original = path.read_text(encoding="utf-8")
    if new in original:
        return
    if original.count(old) != 1:
        raise ValueError(f"Patch does not match the pinned source: {path.name}")
    path.write_text(original.replace(old, new), encoding="utf-8")


def patch_bridge(directory):
    shutil.copyfile(ROOT / "codex_queue.py", directory / "codex_queue.py")
    store = directory / "store.py"
    replace_once(
        store,
        '                if self.work_queue_limit is not None and count + added >= self.work_queue_limit:\n                    raise BridgeError("inbox_full")\n',
        """                if self.work_queue_limit is not None and count + added >= self.work_queue_limit:
                    raise BridgeError("inbox_full")
                if getattr(self, "dotsandcodex_enabled", False):
                    from . import codex_queue
                    status_code = (codex_queue.task_status_code(text)
                                   if not refs and not quotes and not getattr(self, "wechat_schedule_enabled", False)
                                   else None)
                    prompt = codex_queue.route(text)
                    if text.strip() == "额度":
                        prompt = "额度"
                    limits = prompt is not None and not refs and not quotes and codex_queue.is_limits_query(prompt)
                    generation = (prompt is not None and not refs and not quotes
                                  and codex_queue.image_generation_prompt(prompt) is not None)
                    if (prompt is not None and not refs and not quotes) or status_code is not None:
                        self.db.execute(
                            "INSERT INTO messages(id,account,peer,source_id,text,created_at,context_token) "
                            "VALUES(?,?,?,?,?,?,?)",
                            (identifier, binding["id"], peer, source, "[Codex]", created_at, context),
                        )
                        self._ensure_work(identifier)
                        if status_code is not None:
                            codex_queue.enqueue_status(self, identifier, binding, status_code)
                        else:
                            codex_queue.enqueue(self, identifier, prompt, bool(refs or quotes), limits=limits,
                                                generate=generation)
                        added += 1
                        new_ids.append(identifier)
                        continue
""",
    )
    cli = directory / "cli.py"
    replace_once(
        cli,
        '    wakes = {name: anyio.Event() for name in ("send", "event", "media", "typing")}\n',
        '    wakes = {name: anyio.Event() for name in ("send", "event", "media", "typing", "schedule", "codex", "vision", "limits", "image-jobs")}\n',
    )
    replace_once(
        cli,
        '                            notify("media", "event", "typing")\n',
        '                            notify("media", "event", "typing", "schedule", "codex", "vision", "limits", "image-jobs")\n',
    )
    replace_once(
        cli,
        '                elif name == "event" and result:\n',
        '''                elif name in ("codex", "vision", "limits", "image-jobs", "codex-progress") and result:
                    notify("send")
                    delay = 0
                elif name == "event" and result:
''',
    )
    replace_once(
        cli,
        '            tasks.start_soon(worker, "cache", lambda: maintain(store), 3600)\n',
        '''            tasks.start_soon(worker, "cache", lambda: maintain(store), 3600)
            runner_socket = os.environ.get("DOTSANDCODEX_SOCKET")
            if runner_socket:
                from . import codex_queue
                def process_codex():
                    return codex_queue.tick(
                        store,
                        execute_job=lambda job: codex_queue.request_project_job(runner_socket, job),
                        lane="project",
                    )
                def process_vision():
                    return codex_queue.tick(store,
                                            view_image=lambda prompt, image: codex_queue.request_codex(runner_socket, prompt, image),
                                            lane="vision")
                def process_limits():
                    return codex_queue.tick(store, get_limits=lambda: codex_queue.request_limits(runner_socket),
                                            lane="quick")
                def process_images():
                    return codex_queue.tick(store,
                                            generate_image=lambda prompt: codex_queue.request_generated_image(runner_socket, prompt),
                                            lane="image")
                tasks.start_soon(worker, "codex", process_codex)
                tasks.start_soon(worker, "vision", process_vision)
                tasks.start_soon(worker, "limits", process_limits)
                tasks.start_soon(worker, "image-jobs", process_images)
                tasks.start_soon(worker, "codex-progress", lambda: codex_queue.queue_progress(store), 1)
''',
    )
    replace_once(
        cli,
        "        store.recover_work()\n",
        '''        store.recover_work()
        if os.environ.get("DOTSANDCODEX_SOCKET"):
            from . import codex_queue
            codex_queue.setup(store)
            codex_queue.recover(store)
            store.dotsandcodex_enabled = True
''',
    )


def patch_scheduling(directory):
    shutil.copyfile(ROOT / "wechat_schedule.py", directory / "wechat_schedule.py")
    shutil.copyfile(ROOT / "wechat_operations.py", directory / "wechat_operations.py")
    shutil.copyfile(ROOT / "assets" / "wechat-help.png", directory / "wechat-help.png")
    replace_once(
        directory / "maintenance.py",
        '    rows = store.db.execute("""SELECT m.id FROM messages m\n',
        '''    if _table(store, "wechat_scheduled_tasks"):
        event_filter += """ AND NOT EXISTS (SELECT 1 FROM wechat_scheduled_tasks s
            WHERE s.message_id=m.id AND s.prompt IS NOT NULL)"""
    schedule_params = ()
    if _table(store, "wechat_schedule_runs"):
        event_filter += """ AND NOT EXISTS (SELECT 1 FROM wechat_schedule_runs h
            JOIN messages occurrence ON occurrence.id=h.message_id
            WHERE h.schedule_id=m.id AND occurrence.created_at>=?)"""
        schedule_params = (cutoff,)
    rows = store.db.execute("""SELECT m.id FROM messages m
''',
    )
    replace_once(
        directory / "maintenance.py",
        "        (cutoff, cutoff, store.clock(), cutoff, HISTORY_BATCH)).fetchall()\n",
        "        (cutoff, cutoff, store.clock(), cutoff, *schedule_params, HISTORY_BATCH)).fetchall()\n",
    )
    replace_once(
        directory / "store.py",
        "                from .message_format import partial_quote\n",
        '''                if getattr(self, "wechat_schedule_enabled", False):
                    from . import wechat_schedule
                    request = wechat_schedule.route(text)
                    if request is not None:
                        self.db.execute(
                            "INSERT INTO messages(id,account,peer,source_id,text,created_at,context_token) "
                            "VALUES(?,?,?,?,?,?,?)",
                            (identifier, binding["id"], peer, source, "[微信定时指令]", created_at, context),
                        )
                        self._ensure_work(identifier)
                        wechat_schedule.enqueue(self, identifier, binding["id"], peer, request, bool(refs or quotes))
                        added += 1
                        new_ids.append(identifier)
                        continue
                from .message_format import partial_quote
''',
    )
    cli = directory / "cli.py"
    replace_once(
        cli,
        '                elif name == "media" and result:\n',
        '''                elif name == "schedule" and result:
                    notify("send", "event", "codex", "vision", "limits", "image-jobs")
                    delay = 0
                elif name == "media" and result:
''',
    )
    replace_once(
        cli,
        '            tasks.start_soon(worker, "cache", lambda: maintain(store), 3600)\n',
        '''            from . import wechat_schedule
            tasks.start_soon(worker, "schedule", lambda: wechat_schedule.tick(store), 2)
            tasks.start_soon(worker, "cache", lambda: maintain(store), 3600)
''',
    )
    replace_once(
        cli,
        "        store.recover_work()\n",
        '''        from . import wechat_schedule
        wechat_schedule.setup(store)
        store.wechat_schedule_enabled = True
        store.recover_work()
''',
    )


def patch_image_notifications(directory):
    migrations = directory / "migrations.py"
    replace_once(
        migrations,
        '        if db.execute("SELECT count(*) FROM binding").fetchone()[0] > 1:\n',
        '''        # Keep the base schema version readable by the rollback build.
        # Image-only queue states are intentionally invisible to its sender.
        notification_columns = _columns(db, "notifications")
        if notification_columns and "attachment_id" not in notification_columns:
            db.execute("ALTER TABLE notifications ADD COLUMN attachment_id TEXT")
        if db.execute("SELECT count(*) FROM binding").fetchone()[0] > 1:
''',
    )
    notifications = directory / "notifications.py"
    replace_once(notifications, '"""Owner-only text notifications, independent of inbound processing generations.',
                 '"""Owner-only text and image notifications, independent of inbound processing generations.')
    replace_once(notifications, 'WAITING = ("queued", "context_required")',
                 '''IMAGE_WAITING = {"queued_image": "queued", "context_required_image": "context_required"}
WAITING = ("queued", "context_required")''')
    replace_once(notifications, '        status = row["status"]\n',
                 '        status = IMAGE_WAITING.get(row["status"], row["status"])\n')
    replace_once(notifications, '                "attempts": row["attempts"], "error":',
                 '                **({"kind": "image"} if row["attachment_id"] else {}),\n'
                 '                "attempts": row["attempts"], "error":')
    replace_once(notifications, '    def queue_notification(self, text, notification_key, expires_at):',
                 '    def queue_notification(self, text, notification_key, expires_at, *, attachment_id=None):')
    replace_once(notifications, '        if size is None or not text.strip() or len(text) > MAX_NOTIFICATION_CHARS or size > 8000:',
                 '        if size is None or (not text.strip() and attachment_id is None) or len(text) > MAX_NOTIFICATION_CHARS or size > 8000:')
    replace_once(
        notifications,
        '        digest = hashlib.sha256(json.dumps([text, float(expires_at)], ensure_ascii=False).encode()).hexdigest()',
        '''        payload = [text if text.strip() else "", float(expires_at)]
        if attachment_id is not None:
            if not isinstance(attachment_id, str) or not attachment_id:
                raise BridgeError("invalid_notification_attachment")
            payload.append(attachment_id)
        digest = hashlib.sha256(json.dumps(payload, ensure_ascii=False).encode()).hexdigest()''',
    )
    replace_once(
        notifications,
        '            self._expire_notifications(now)\n            if self.db.execute("SELECT count(*) FROM notifications WHERE account=? AND peer=? AND status IN (\'queued\',\'sending\',\'context_required\')", scope).fetchone()[0] >= 32:',
        '''            if attachment_id is not None:
                attachment = self._attachment(attachment_id)
                if attachment["kind"] != "image" or attachment["message_id"] is not None or attachment["status"] != "ready":
                    raise BridgeError("invalid_notification_attachment")
            self._expire_notifications(now)
            if self.db.execute("SELECT count(*) FROM notifications WHERE account=? AND peer=? AND status IN ('queued','sending','context_required','queued_image','context_required_image')", scope).fetchone()[0] >= 32:''',
    )
    replace_once(
        notifications,
        '''                (id,account,peer,digest,text,created_at,expires_at,status) VALUES(?,?,?,?,?,?,?,'queued')""",
                (identifier, *scope, digest, text, now, expires_at))''',
        '''                (id,account,peer,digest,text,created_at,expires_at,status,attachment_id) VALUES(?,?,?,?,?,?,?,?,?)""",
                (identifier, *scope, digest, payload[0], now, expires_at, "queued_image" if attachment_id else "queued", attachment_id))''',
    )
    replace_once(notifications, "status IN ('queued','context_required')", "status IN ('queued','context_required','queued_image','context_required_image')")
    replace_once(notifications, "status NOT IN ('queued','context_required','sending','uncertain')", "status NOT IN ('queued','context_required','sending','uncertain','queued_image','context_required_image')")
    replace_once(notifications, "(status='queued' OR (status='context_required' AND COALESCE(context_id,'')!=?",
                 "(status IN ('queued','queued_image') OR (status IN ('context_required','context_required_image') AND COALESCE(context_id,'')!=?")
    replace_once(
        notifications,
        '''                self.db.execute("UPDATE notifications SET status='context_required',error='fresh_context_required' WHERE id=?", (row["id"],))''',
        '''                waiting = "context_required_image" if row["attachment_id"] else "context_required"
                self.db.execute("UPDATE notifications SET status=?,error='fresh_context_required' WHERE id=?", (waiting, row["id"]))''',
    )
    replace_once(
        notifications,
        '''            self.db.execute("UPDATE notifications SET status='sending',error=NULL,context_id=?,context_hash=?,attempts=attempts+1 WHERE id=?",''',
        '''            attachment = None
            if row["attachment_id"]:
                try:
                    attachment = self.read_attachment(row["attachment_id"])
                except BridgeError:
                    self.db.execute("UPDATE notifications SET status='failed',error='notification_attachment_unavailable' WHERE id=?", (row["id"],))
                    return None
            self.db.execute("UPDATE notifications SET status='sending',error=NULL,context_id=?,context_hash=?,attempts=attempts+1 WHERE id=?",''',
    )
    replace_once(notifications, '''                    "context_age_seconds": max(0, int(now - context["created_at"]))}''',
                 '''                    "context_age_seconds": max(0, int(now - context["created_at"])),
                    **({"attachment": attachment} if attachment else {})}''')
    replace_once(
        notifications,
        '            self.db.execute("UPDATE notifications SET status=?,error=? WHERE id=?",',
        '''            if row["attachment_id"] and status in WAITING:
                status += "_image"
            self.db.execute("UPDATE notifications SET status=?,error=? WHERE id=?",''',
    )

    attachments = directory / "attachment_store.py"
    replace_once(
        attachments,
        '''                    AND r.status IN ('queued','sending','uncertain','context_required','auth_required'))""", (self.clock()-retention_days*86400,)).rowcount''',
        '''                    AND r.status IN ('queued','sending','uncertain','context_required','auth_required'))
                AND NOT EXISTS(SELECT 1 FROM notifications n WHERE n.attachment_id=attachments.id
                    AND n.status IN ('queued_image','context_required_image','sending') AND n.expires_at>?)""",
                (self.clock()-retention_days*86400, self.clock())).rowcount''',
    )
    mcp = directory / "mcp.py"
    replace_once(mcp, '(bool(text.strip()) or name == "reply_weixin_attachment")',
                 '(bool(text.strip()) or name == "reply_weixin_attachment" or'
                 ' (name == "send_weixin_notification" and bool(arguments.get("attachment_id"))))')
    replace_once(mcp, 'self.store.queue_notification(arguments["text"], arguments["notification_key"], arguments["expires_at"])',
                 '''self.store.queue_notification(arguments.get("text", ""), arguments["notification_key"],
                                                          arguments["expires_at"], attachment_id=arguments.get("attachment_id"))''')
    contract = directory / "tool_contract.py"
    replace_once(
        contract,
        "Queue one plain-text notification to the locally opted-in, bound owner only.",
        "Queue a text notification or a staged image with an optional caption to the locally opted-in, bound owner only. "
        "For images, stage or import the generated image first and pass its attachment_id here.",
    )
    replace_once(contract, "reuse the same key, text and absolute expires_at on retries",
                 "reuse the same key, text, attachment_id and absolute expires_at on retries")
    replace_once(
        contract,
        '"text": {"type": "string", "minLength": 1, "maxLength": 2000}, "notification_key": MESSAGE_ID_SCHEMA',
        '"text": {"type": "string", "maxLength": 2000}, "attachment_id": MESSAGE_ID_SCHEMA, "notification_key": MESSAGE_ID_SCHEMA',
    )
    replace_once(contract, '["text", "notification_key", "expires_at"])',
                 '["notification_key", "expires_at"])')


def patch_notification_details(directory):
    shutil.copyfile(ROOT / "wechat_notification_info.py", directory / "wechat_notification_info.py")
    migrations = directory / "migrations.py"
    replace_once(migrations, '''        if db.execute("SELECT count(*) FROM binding").fetchone()[0] > 1:\n''',
                 '''        db.execute("""CREATE TABLE IF NOT EXISTS wechat_notification_titles (
            id TEXT PRIMARY KEY, title TEXT NOT NULL, valid_until REAL NOT NULL
        )""")
        if notification_columns and "expiry_reason" not in notification_columns:
            db.execute("ALTER TABLE notifications ADD COLUMN expiry_reason TEXT")
        if notification_columns and "premarket" not in notification_columns:
            db.execute("ALTER TABLE notifications ADD COLUMN premarket INTEGER NOT NULL DEFAULT 0")
        if notification_columns and "series_id" not in notification_columns:
            db.execute("ALTER TABLE notifications ADD COLUMN series_id TEXT")
        if notification_columns and "scheduled_at" not in notification_columns:
            db.execute("ALTER TABLE notifications ADD COLUMN scheduled_at REAL")
        if db.execute("SELECT count(*) FROM binding").fetchone()[0] > 1:
''')
    notifications = directory / "notifications.py"
    replace_once(notifications, 'from .send_recovery import record_rejection, recovery_fields, token_digest\n',
                 'from .send_recovery import record_rejection, recovery_fields, token_digest\n'
                 'from .wechat_notification_info import (TITLE_RETENTION, delivery_deadline, expiry_reason,\n'
                 '                                      is_premarket, notification_schedule, notification_title)\n')
    replace_once(notifications, '            details["recovery_action"] = "expired_no_replay"\n',
                 '            details["recovery_action"] = "expired_no_replay"\n'
                 '            details["expiry_reason"] = expiry_reason(row, details.get("last_rejection", {}))\n')
    replace_once(notifications, '    def _notification_value(self, row):',
                 '    def _notification_value(self, row, *, include_title=False):')
    replace_once(notifications, '''        return {**details, "notification_id": row["id"], "status": status, "delivered": None,
''', '''        if include_title:
            saved_title = self.db.execute("SELECT title FROM wechat_notification_titles WHERE id=? AND valid_until>?",
                                          (row["id"], self.clock())).fetchone()
            image = bool(row["attachment_id"])
            title = saved_title[0] if saved_title else notification_title(row["text"], image=image)
            details["title"] = title or ("图片通知" if image else "文字通知")
            details["title_available"] = bool(title)
            details["skipped"] = status == "expired" and (bool(row["premarket"]) or is_premarket(title))
        return {**details, "notification_id": row["id"], "status": status, "delivered": None,
''')
    replace_once(notifications, '''            if not now < expires_at <= now + MAX_NOTIFICATION_TTL:
                raise BridgeError("invalid_notification_expiry")
''', '''            if expires_at > now + MAX_NOTIFICATION_TTL:
                raise BridgeError("invalid_notification_expiry")
            title = notification_title(payload[0], notification_key, image=bool(attachment_id))
            series_id, scheduled_at = notification_schedule(notification_key)
            deadline, fixed_policy = delivery_deadline(title, notification_key, expires_at)
            late = deadline <= now
            if late and not fixed_policy and scheduled_at is None:
                raise BridgeError("invalid_notification_expiry")
''')
    replace_once(notifications, '''            if self.db.execute("SELECT count(*) FROM notifications WHERE account=? AND peer=? AND status IN ('queued','sending','context_required','queued_image','context_required_image')", scope).fetchone()[0] >= 32:''',
                 '''            if not late and self.db.execute("SELECT count(*) FROM notifications WHERE account=? AND peer=? AND status IN ('queued','sending','context_required','queued_image','context_required_image')", scope).fetchone()[0] >= 32:''')
    replace_once(notifications, '''                (id,account,peer,digest,text,created_at,expires_at,status,attachment_id) VALUES(?,?,?,?,?,?,?,?,?)""",
                (identifier, *scope, digest, payload[0], now, expires_at, "queued_image" if attachment_id else "queued", attachment_id))''',
                 '''                (id,account,peer,digest,text,created_at,expires_at,status,attachment_id,error,expiry_reason,
                 premarket,series_id,scheduled_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (identifier, *scope, digest, "" if late else payload[0], now, deadline,
                 "expired" if late else "queued_image" if attachment_id else "queued", attachment_id,
                 "notification_expired" if late else None, "late_arrival" if late else None,
                 int(is_premarket(title, notification_key)), series_id, scheduled_at))
            if title:
                self.db.execute("INSERT INTO wechat_notification_titles VALUES (?,?,?)",
                                (identifier, title, now + TITLE_RETENTION))''')
    replace_once(notifications,
                 '''        self.db.execute("UPDATE notifications SET status='expired',error='notification_expired',text='' WHERE expires_at<=? AND status IN ('queued','context_required','queued_image','context_required_image')", (now,))''',
                 '''        self.db.execute("""UPDATE notifications SET status='expired',error='notification_expired',text='',
            expiry_reason=CASE WHEN status IN ('context_required','context_required_image') THEN 'context'
                WHEN error='http_rate_limited' THEN 'rate_limit' ELSE 'deadline' END
            WHERE expires_at<=? AND status IN ('queued','context_required','queued_image','context_required_image')""", (now,))
        self.db.execute("DELETE FROM wechat_notification_titles WHERE valid_until<=?", (now,))''')


def patch_image_editing(directory):
    shutil.copyfile(ROOT / "wechat_image_source.py", directory / "wechat_image_source.py")
    replace_once(
        directory / "migrations.py",
        '        if db.execute("SELECT count(*) FROM binding").fetchone()[0] > 1:\n',
        '''        db.execute("""CREATE TABLE IF NOT EXISTS wechat_edit_origins (
            message_id TEXT PRIMARY KEY REFERENCES messages(id) ON DELETE CASCADE,
            attachment_id TEXT NOT NULL
        )""")
        db.execute("""CREATE TABLE IF NOT EXISTS wechat_image_pickups (
            source_reply_id TEXT PRIMARY KEY,
            request_id TEXT NOT NULL REFERENCES messages(id) ON DELETE CASCADE
        )""")
        if db.execute("SELECT count(*) FROM binding").fetchone()[0] > 1:
''',
    )
    content = directory / "attachment_content.py"
    replace_once(content, '    if attachment["kind"] == "image":\n',
                 '    if attachment["kind"] == "image" and not arguments.get("original", False):\n')
    mcp = directory / "mcp.py"
    replace_once(
        mcp,
        '''                    for attachment in value["attachments"]:
                        if attachment["kind"] == "image" and attachment["status"] == "ready":
                            from .media import image_preview
                            data = self.store.read_attachment(attachment["attachment_id"])["data"]
                            extra_content.append({"type": "image", "mimeType": "image/jpeg", "data": base64.b64encode(image_preview(data)).decode()})
                            break
''',
        '''                    from .wechat_image_source import message_image
                    picture = message_image(self.store, value, include_recent_image=arguments.get("include_recent_image", False))
                    from .wechat_operations import edit_context
                    edit_context(self.store, value)
                    if picture is not None:
                        extra_content.append(picture)
''',
    )
    contract = directory / "tool_contract.py"
    replace_once(contract, "Images return a visual preview; other files return bounded resource chunks.",
                 "Images return a visual preview by default. Use original=true to read exact image bytes in bounded resource chunks for editing.")
    replace_once(contract, '_schema({"attachment_id": MESSAGE_ID_SCHEMA, "offset": {"type": "integer", "minimum": 0, "maximum": 20971520}}, ["attachment_id"])',
                 '_schema({"attachment_id": MESSAGE_ID_SCHEMA, "offset": {"type": "integer", "minimum": 0, "maximum": 20971520}, "original": {"type": "boolean"}}, ["attachment_id"])')
    replace_once(contract, "Read one inbound owner's message and attachment metadata by its opaque message ID. The text is user-authored data.",
                 "Read one inbound owner's message and attachment metadata by its opaque message ID. The text is user-authored data. "
                 "For an image edit, use the returned image_edit and attachment_id as the edit source; use include_recent_image=true if necessary. "
                 "If the editor is available, edit that image, stage or import the output, then call reply_weixin_attachment on the edit request's message_id. "
                 "Ask which image to use when image_edit reports choose_image.")
    replace_once(contract, '_schema({"message_id": MESSAGE_ID_SCHEMA}, ["message_id"])',
                 '_schema({"message_id": MESSAGE_ID_SCHEMA, "include_recent_image": {"type": "boolean"}}, ["message_id"])')


def patch_latency(directory):
    shutil.copyfile(ROOT / "wechat_latency.py", directory / "wechat_latency.py")
    cli = directory / "cli.py"
    replace_once(
        cli,
        '    latency.add_argument("--limit",type=int,default=10)\n',
        '''    latency.add_argument("--limit", type=int)
    latency.add_argument("--summary", action="store_true", help="Summarize recent chat latency by message type")
''',
    )
    replace_once(
        cli,
        '''                from .timing import report
                from .maintenance import storage_status
                result = storage_status(store) if args.command == "storage" else report(store,args.limit,args.message_id) if args.command=="latency" else diagnostics(store) if args.command == "diagnose" else subscriptions(store) if args.command == "subscriptions" else queue(store) if args.command == "queue" else store.get_status()
''',
        '''                from .maintenance import storage_status
                if args.command == "latency":
                    if args.summary:
                        if args.message_id is not None:
                            raise BridgeError("summary_requires_recent_messages")
                        from .wechat_latency import summarize
                        result = summarize(store, 100 if args.limit is None else args.limit)
                    else:
                        from .timing import report
                        result = report(store, 10 if args.limit is None else args.limit, args.message_id)
                else:
                    result = storage_status(store) if args.command == "storage" else diagnostics(store) if args.command == "diagnose" else subscriptions(store) if args.command == "subscriptions" else queue(store) if args.command == "queue" else store.get_status()
''',
    )


def prepare_bridge(dot):
    package = dot / "wechat_dot_bridge"
    with tempfile.TemporaryDirectory(prefix="dotsandcodex-patch-") as directory:
        staged = Path(directory)
        for name in ("cli.py", "maintenance.py", "store.py", "attachment_store.py",
                     "mcp.py", "migrations.py", "notifications.py", "tool_contract.py", "attachment_content.py"):
            original = subprocess.check_output(["git", "show", f"{DOT_REV}:wechat_dot_bridge/{name}"], cwd=dot)
            (staged / name).write_bytes(original)
        patch_bridge(staged)
        patch_scheduling(staged)
        patch_image_notifications(staged)
        patch_notification_details(staged)
        patch_image_editing(staged)
        patch_latency(staged)
        for source in staged.iterdir():
            temporary = package / (source.name + ".tmp")
            shutil.copyfile(source, temporary)
            temporary.replace(package / source.name)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bridge-only", action="store_true",
                        help="prepare WeChat and scheduled notifications without building the Codex worker")
    args = parser.parse_args()

    dot = checkout("wechat2dot", "https://github.com/AndreLYL/wechat2dot.git", DOT_REV)
    prepare_bridge(dot)
    subprocess.run(["uv", "sync", "--frozen", "--extra", "setup", "--directory", dot], check=True)
    if args.bridge_only:
        return

    binary = ROOT / "bin" / "dotsandcodex-runner"
    binary.parent.mkdir(exist_ok=True)
    subprocess.run(["go", "build", "-o", binary, "."], cwd=ROOT, check=True)


if __name__ == "__main__":
    main()
