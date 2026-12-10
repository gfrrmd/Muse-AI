"""Single-process supervisor for Railway: bridge + Setup Bot + userbot.

Restarts any child that dies, with backoff. The userbot is only started
once the Telethon session and credentials exist (after data import or a
login through the Setup Bot), so a fresh deploy waits calmly instead of
crash-looping.
"""
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from .db import initialize

POLL_SECONDS = 2
RESTART_MIN_SECONDS = 5
RESTART_MAX_SECONDS = 60


class Child:
    def __init__(self, name, command, env, ready=None):
        self.name = name
        self.command = command
        self.env = env
        self.ready = ready  # callable -> bool, gate before (re)starting
        self.process = None
        self.backoff = RESTART_MIN_SECONDS
        self.next_start = 0.0
        self.started_at = 0.0

    def poll(self):
        now = time.monotonic()
        if self.process is not None:
            if self.process.poll() is None:
                if now - self.started_at > 120:
                    self.backoff = RESTART_MIN_SECONDS
                return
            print(f"[{self.name}] exited code={self.process.returncode}; "
                  f"restart in {self.backoff}s", flush=True)
            self.process = None
            self.next_start = now + self.backoff
            self.backoff = min(self.backoff * 2, RESTART_MAX_SECONDS)
            return
        if now < self.next_start:
            return
        if self.ready is not None and not self.ready():
            self.next_start = now + 10
            return
        print(f"[{self.name}] starting", flush=True)
        self.process = subprocess.Popen(self.command, env=self.env)
        self.started_at = now

    def stop(self):
        if self.process is not None and self.process.poll() is None:
            self.process.terminate()


def main():
    data_dir = Path(os.environ.get("MUSE_DATA_DIR", "/data"))
    data_dir.mkdir(parents=True, exist_ok=True)
    for sub in ("sessions", "gallery", "owner_tasks"):
        (data_dir / sub).mkdir(parents=True, exist_ok=True)
    db_path = data_dir / "muse.sqlite3"
    initialize(db_path)

    env = dict(os.environ)
    env["MUSE_TELEGRAM_DB"] = str(db_path)
    env.setdefault("PYTHONUNBUFFERED", "1")
    python = sys.executable

    def userbot_ready():
        return (data_dir / "sessions" / "muse.session").is_file() and (
            data_dir / "telegram_credentials.json"
        ).is_file()

    children = [
        Child("bridge", [python, "-m", "muse_telegram.bridge",
                         "--data-dir", str(data_dir)], env),
        Child("setup-bot", [python, "-m", "muse_telegram.setup_bot",
                            "--db", str(db_path)], env,
              ready=lambda: bool(os.environ.get("SETUP_BOT_TOKEN"))),
        Child("userbot", [python, "-m", "muse_telegram.userbot",
                          "--db", str(db_path)], env, ready=userbot_ready),
    ]
    if not os.environ.get("SETUP_BOT_TOKEN"):
        print("[setup-bot] SETUP_BOT_TOKEN belum diatur; menunggu.", flush=True)
    if not userbot_ready():
        print("[userbot] session/credentials belum ada; menunggu impor data "
              "atau login via Setup Bot.", flush=True)

    stopping = False

    def _stop(signum, frame):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    while not stopping:
        for child in children:
            child.poll()
        time.sleep(POLL_SECONDS)
    for child in children:
        child.stop()
    deadline = time.monotonic() + 10
    for child in children:
        if child.process is not None:
            try:
                child.process.wait(timeout=max(0.1, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                child.process.kill()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
