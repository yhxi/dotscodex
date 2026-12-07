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
                    limits = not refs and not quotes and codex_queue.is_limits_query(text)
                    generation = codex_queue.image_generation_prompt(text) if not refs and not quotes else None
                    prompt = "" if limits else codex_queue.route(text)
                    if generation is not None:
                        prompt = generation
                    if prompt is not None or status_code is not None:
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
                                                generate=generation is not None)
                        added += 1
                        new_ids.append(identifier)
                        continue
                question_text = text
""",
    )
    cli = directory / "cli.py"
    replace_once(
        store,
        '                for aid in cached_aids:\n                    self.db.execute("INSERT OR IGNORE INTO attachment_links VALUES(?,?)", (identifier,aid))\n',
        '''                for aid in cached_aids:
                    self.db.execute("INSERT OR IGNORE INTO attachment_links VALUES(?,?)", (identifier,aid))
                if getattr(self, "dotsandcodex_enabled", False):
                    codex_queue.queue_image_question(self, identifier, question_text, binding, created_at,
                                                     allow_recent=not quotes)
''',
    )
    replace_once(
        cli,
        '    wakes = {name: anyio.Event() for name in ("send", "event", "media", "typing")}\n',
        '    wakes = {name: anyio.Event() for name in ("send", "event", "media", "typing", "codex", "vision", "limits", "image-jobs")}\n',
    )
    replace_once(
        cli,
        '                            notify("media", "event", "typing")\n',
        '                            notify("media", "event", "typing", "codex", "vision", "limits", "image-jobs")\n',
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


def prepare_bridge(dot):
    package = dot / "wechat_dot_bridge"
    with tempfile.TemporaryDirectory(prefix="dotsandcodex-patch-") as directory:
        staged = Path(directory)
        for name in ("cli.py", "maintenance.py", "store.py"):
            original = subprocess.check_output(["git", "show", f"{DOT_REV}:wechat_dot_bridge/{name}"], cwd=dot)
            (staged / name).write_bytes(original)
        patch_bridge(staged)
        patch_scheduling(staged)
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
