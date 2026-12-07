"""Fetch pinned releases and apply the small bridge integration."""

import argparse
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DOT_REV = "c7d920fc4a7db697e1ebb08b81843cdd51a4cb11"
WECLAW_REV = "d1d9519b37c1c5b6fff6c266513f63a9294926e9"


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
                    status_code = codex_queue.task_status_code(text) if not refs and not quotes else None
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
        '    wakes = {name: anyio.Event() for name in ("send", "event", "media", "typing", "codex", "limits", "image-jobs")}\n',
    )
    replace_once(
        cli,
        '                            notify("media", "event", "typing")\n',
        '                            notify("media", "event", "typing", "codex", "limits", "image-jobs")\n',
    )
    replace_once(
        cli,
        '                elif name == "event" and result:\n',
        '''                elif name in ("codex", "limits", "image-jobs", "codex-progress") and result:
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
                        execute=lambda prompt: codex_queue.request_codex(runner_socket, prompt),
                        view_image=lambda prompt, image: codex_queue.request_codex(runner_socket, prompt, image),
                        lane="project",
                    )
                def process_limits():
                    return codex_queue.tick(store, get_limits=lambda: codex_queue.request_limits(runner_socket),
                                            lane="quick")
                def process_images():
                    return codex_queue.tick(store,
                                            generate_image=lambda prompt: codex_queue.request_generated_image(runner_socket, prompt),
                                            lane="image")
                tasks.start_soon(worker, "codex", process_codex)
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
                    notify("send", "event", "codex", "limits", "image-jobs")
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
        "        events = Events(store, allowed_hosts=hosts, proxy=callback_proxy, dns=callback_dns)\n",
        '''        from . import wechat_schedule
        wechat_schedule.setup(store)
        store.wechat_schedule_enabled = True
        events = Events(store, allowed_hosts=hosts, proxy=callback_proxy, dns=callback_dns)
''',
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bridge-only", action="store_true",
                        help="prepare WeChat and scheduled notifications without building the Codex worker")
    args = parser.parse_args()

    dot = checkout("wechat2dot", "https://github.com/AndreLYL/wechat2dot.git", DOT_REV)
    patch_bridge(dot / "wechat_dot_bridge")
    patch_scheduling(dot / "wechat_dot_bridge")
    subprocess.run(["uv", "sync", "--frozen", "--extra", "setup", "--directory", dot], check=True)
    if args.bridge_only:
        return

    weclaw = checkout("weclaw", "https://github.com/Tespera/weclaw.git", WECLAW_REV)
    command = weclaw / "cmd" / "dotsandcodex"
    command.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(ROOT / "runner.go", command / "main.go")
    shutil.copyfile(ROOT / "codex_limits.go", command / "codex_limits.go")
    shutil.copyfile(ROOT / "codex_imagegen.go", command / "codex_imagegen.go")
    shutil.copyfile(ROOT / "codex_task.go", command / "codex_task.go")
    binary = ROOT / "bin" / "dotsandcodex-runner"
    binary.parent.mkdir(exist_ok=True)
    subprocess.run(["go", "build", "-o", binary, "./cmd/dotsandcodex"], cwd=weclaw, check=True)


if __name__ == "__main__":
    main()
