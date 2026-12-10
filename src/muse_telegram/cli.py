"""Command-line interface used by Scheduled Task episodes and local tests."""
import argparse
import json
import os
import sys
from pathlib import Path

from .core import MuseStore, ValidationError
from .db import initialize

DEFAULT_DB = Path(os.environ.get("MUSE_TELEGRAM_DB", "data/muse.sqlite3"))


def _print(value):
    print(json.dumps(value, ensure_ascii=False, indent=2))


def main(argv=None):
    parser = argparse.ArgumentParser(prog="muse-telegram")
    parser.add_argument("--db", default=str(DEFAULT_DB))
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init")
    sub.add_parser("status")

    p = sub.add_parser("enqueue")
    p.add_argument("--peer-id", type=int, required=True)
    p.add_argument("--message-id", type=int, required=True)
    p.add_argument("--text", required=True)
    p.add_argument("--peer-type", default="user")
    p.add_argument("--username")
    p.add_argument("--display-name")
    p.add_argument("--priority", type=int, default=10)

    p = sub.add_parser("begin-episode")
    p.add_argument("--limit", type=int, default=5)

    p = sub.add_parser("context")
    p.add_argument("--token", required=True)
    p.add_argument("--job-id", type=int, required=True)

    p = sub.add_parser("commit")
    p.add_argument("--token", required=True)
    p.add_argument("--file", help="Decision JSON file; reads stdin when omitted")

    p = sub.add_parser("fail-episode")
    p.add_argument("--token", required=True)
    p.add_argument("--reason", required=True)
    p.add_argument("--no-retry", action="store_true")

    sub.add_parser("mock-execute")

    p = sub.add_parser("scan-dialogs")
    p.add_argument(
        "--wait",
        type=float,
        default=0,
        help="Seconds to wait for the daemon to finish the scan",
    )
    sub.add_parser("dialog-scan")

    p = sub.add_parser("notify-owner")
    p.add_argument("--text", required=True)

    p = sub.add_parser("emergency-stop")
    p.add_argument("state", choices=["on", "off"])

    p = sub.add_parser("group")
    p.add_argument("--peer-id", type=int, required=True)
    p.add_argument("--enabled", action="store_true")
    p.add_argument("--mode", default="mention_only")

    p = sub.add_parser("add-photo")
    p.add_argument("--file", required=True)
    p.add_argument("--category", required=True)
    p.add_argument("--description", default="")
    p.add_argument("--context", default="")
    p.add_argument("--source", default="owner_upload")

    args = parser.parse_args(argv)
    try:
        if args.cmd == "init":
            _print(initialize(args.db))
            return 0
        store = MuseStore(args.db)
        if args.cmd == "status":
            result = store.status()
        elif args.cmd == "enqueue":
            result = store.enqueue_message(
                peer_id=args.peer_id,
                telegram_message_id=args.message_id,
                text=args.text,
                peer_type=args.peer_type,
                username=args.username,
                display_name=args.display_name,
                priority=args.priority,
            )
        elif args.cmd == "begin-episode":
            result = store.begin_episode(limit=args.limit)
        elif args.cmd == "context":
            result = store.context_for_job(args.token, args.job_id)
        elif args.cmd == "commit":
            raw = Path(args.file).read_text(encoding="utf-8") if args.file else sys.stdin.read()
            result = store.commit_decision(args.token, json.loads(raw))
        elif args.cmd == "fail-episode":
            result = store.fail_episode(args.token, args.reason, retry=not args.no_retry)
        elif args.cmd == "mock-execute":
            result = store.mock_execute()
        elif args.cmd == "scan-dialogs":
            result = store.request_dialog_scan()
            if args.wait > 0:
                import time as _time

                deadline = _time.monotonic() + args.wait
                while _time.monotonic() < deadline:
                    result = store.dialog_scan()
                    if result.get("status") in ("done", "error"):
                        break
                    _time.sleep(1)
        elif args.cmd == "notify-owner":
            result = store.notify_owner(args.text)
        elif args.cmd == "dialog-scan":
            result = store.dialog_scan()
        elif args.cmd == "emergency-stop":
            result = store.set_emergency_stop(args.state == "on")
        elif args.cmd == "group":
            result = store.set_group_enabled(args.peer_id, args.enabled, args.mode)
        elif args.cmd == "add-photo":
            result = store.add_photo(
                args.file, args.category, args.description, context=args.context, source=args.source
            )
        else:  # pragma: no cover
            parser.error("unknown command")
        _print(result)
        return 0
    except (ValidationError, json.JSONDecodeError) as exc:
        _print({"ok": False, "error": str(exc)})
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
