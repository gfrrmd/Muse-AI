"""HTTPS bridge API between the Muse brain and the Railway-hosted body.

Stdlib only. The daemon, Setup Bot, SQLite database, gallery and Telethon
session live on Railway; Muse (elsewhere) polls this API for pending jobs,
reads peer-isolated context, and commits structured decisions back. Every
endpoint except /health requires ``Authorization: Bearer $BRIDGE_TOKEN``.
Tokens and message contents are never logged.
"""
import argparse
import hashlib
import hmac
import io
import json
import os
import re
import sqlite3
import tarfile
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .core import MuseStore, ValidationError

MAX_JSON_BYTES = 2 * 1024 * 1024
MAX_UPLOAD_BYTES = 50 * 1024 * 1024
MAX_IMPORT_BYTES = 200 * 1024 * 1024
IMPORT_ALLOWED_PREFIXES = ("sessions/", "gallery/", "owner_tasks/")
IMPORT_ALLOWED_FILES = {"muse.sqlite3", "telegram_credentials.json"}


def _safe_member_name(name):
    """Return a normalized relative path or None if unsafe/not allowed."""
    if not name or name.startswith("/") or "\\" in name:
        return None
    parts = []
    for part in name.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            return None
        parts.append(part)
    if not parts:
        return None
    rel = "/".join(parts)
    if rel in IMPORT_ALLOWED_FILES:
        return rel
    if any(rel.startswith(prefix) for prefix in IMPORT_ALLOWED_PREFIXES):
        return rel
    return None


class Bridge:
    def __init__(self, data_dir, token):
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.data_dir / "muse.sqlite3"
        self.token = token or ""
        self._store = None

    @property
    def store(self):
        if self._store is None:
            self._store = MuseStore(self.db_path)
        return self._store

    def data_ready(self):
        return (self.data_dir / "sessions" / "muse.session").is_file() and (
            self.data_dir / "telegram_credentials.json"
        ).is_file()

    def queue(self):
        con = self.store._connect()
        try:
            row = con.execute(
                "SELECT COUNT(*) AS c, COALESCE(MAX(id),0) AS m "
                "FROM inbox_jobs WHERE status='pending'"
            ).fetchone()
            return {"ok": True, "pending": row["c"], "max_pending_id": row["m"]}
        finally:
            con.close()

    def upload_file(self, filename, body):
        name = Path(str(filename or "file")).name
        name = re.sub(r"[^A-Za-z0-9._-]", "_", name).strip(".") or "file"
        if len(body) > MAX_UPLOAD_BYTES:
            raise ValidationError("file_too_large_max_50mb")
        folder = self.data_dir / "owner_tasks"
        folder.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256(body).hexdigest()[:12]
        path = folder / f"{int(time.time())}-{digest}-{name}"
        path.write_bytes(body)
        return {"ok": True, "file_path": str(path), "size": len(body)}

    def import_data(self, body, force=False):
        if len(body) > MAX_IMPORT_BYTES:
            raise ValidationError("import_too_large")
        if self.data_ready() and not force:
            raise ValidationError("data_already_present_use_force")
        try:
            archive = tarfile.open(fileobj=io.BytesIO(body), mode="r:gz")
        except tarfile.TarError as exc:
            raise ValidationError("invalid_tar_gz") from exc
        members = []
        total = 0
        for member in archive.getmembers():
            rel = _safe_member_name(member.name)
            if rel is None:
                raise ValidationError(f"import_path_not_allowed:{member.name}")
            if member.issym() or member.islnk() or member.isdev():
                raise ValidationError("import_links_not_allowed")
            if member.isfile():
                total += member.size
                if total > MAX_IMPORT_BYTES:
                    raise ValidationError("import_too_large")
                members.append((member, rel))
        extracted = []
        for member, rel in members:
            target = (self.data_dir / rel).resolve()
            if self.data_dir.resolve() not in target.parents:
                raise ValidationError("import_path_traversal")
            target.parent.mkdir(parents=True, exist_ok=True)
            source = archive.extractfile(member)
            if source is None:
                continue
            target.write_bytes(source.read())
            extracted.append(rel)
        for rel in extracted:
            path = self.data_dir / rel
            if rel in IMPORT_ALLOWED_FILES or rel.startswith("sessions/"):
                os.chmod(path, 0o600)
        self._store = None
        self._rewrite_photo_paths()
        return {"ok": True, "imported": sorted(extracted), "data_ready": self.data_ready()}

    def _rewrite_photo_paths(self):
        """Gallery paths in the imported DB may point at the old machine."""
        if not self.db_path.is_file():
            return
        try:
            con = sqlite3.connect(self.db_path)
            try:
                rows = con.execute("SELECT id, file_path FROM photos").fetchall()
                for photo_id, file_path in rows:
                    candidate = self.data_dir / "gallery" / Path(file_path).name
                    if candidate.is_file():
                        con.execute(
                            "UPDATE photos SET file_path=? WHERE id=?",
                            (str(candidate), photo_id),
                        )
                con.commit()
            finally:
                con.close()
        except sqlite3.Error:
            pass


def make_handler(bridge):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):  # never log paths/tokens/bodies
            pass

        def _send(self, status, payload):
            body = json.dumps(payload, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _authorized(self):
            header = self.headers.get("Authorization", "")
            provided = header[7:] if header.startswith("Bearer ") else ""
            return bool(bridge.token) and hmac.compare_digest(provided, bridge.token)

        def _body(self, limit):
            length = int(self.headers.get("Content-Length") or 0)
            if length > limit:
                raise ValidationError("body_too_large")
            return self.rfile.read(length) if length else b""

        def _json_body(self):
            raw = self._body(MAX_JSON_BYTES)
            return json.loads(raw.decode("utf-8")) if raw else {}

        def do_GET(self):
            parsed = urlparse(self.path)
            try:
                if parsed.path in ("/", "/health"):
                    return self._send(200, {"ok": True, "service": "muse-bridge",
                                            "data_ready": bridge.data_ready()})
                if not self._authorized():
                    return self._send(401, {"ok": False, "error": "unauthorized"})
                if parsed.path == "/admin/journal/recent":
                    return self._send(200, bridge.store.recent_journal())
                if parsed.path == "/admin/state":
                    return self._send(200, bridge.store.admin_state())
                if parsed.path == "/queue":
                    return self._send(200, bridge.queue())
                if parsed.path == "/dialog-scan":
                    return self._send(200, bridge.store.dialog_scan())
                if parsed.path == "/history":
                    return self._send(200, bridge.store.history())
                if parsed.path == "/episode/context":
                    query = parse_qs(parsed.query)
                    token = (query.get("token") or [""])[0]
                    job_id = int((query.get("job_id") or ["0"])[0])
                    return self._send(200, bridge.store.context_for_job(token, job_id))
                return self._send(404, {"ok": False, "error": "not_found"})
            except (ValidationError, ValueError) as exc:
                return self._send(400, {"ok": False, "error": str(exc)})
            except Exception:
                return self._send(500, {"ok": False, "error": "internal_error"})

        def do_POST(self):
            parsed = urlparse(self.path)
            try:
                if not self._authorized():
                    return self._send(401, {"ok": False, "error": "unauthorized"})
                if parsed.path == "/episode/begin":
                    payload = self._json_body()
                    limit = int(payload.get("limit", 5))
                    return self._send(200, bridge.store.begin_episode(limit=limit))
                if parsed.path == "/episode/commit":
                    payload = self._json_body()
                    token = payload.pop("episode_token", "")
                    decision = payload.get("decision", payload)
                    return self._send(200, bridge.store.commit_decision(token, decision))
                if parsed.path == "/episode/fail":
                    payload = self._json_body()
                    return self._send(200, bridge.store.fail_episode(
                        payload.get("episode_token", ""),
                        str(payload.get("reason", "bridge_fail")),
                        retry=bool(payload.get("retry", True)),
                    ))
                if parsed.path == "/dialog-scan/request":
                    self._body(MAX_JSON_BYTES)
                    return self._send(200, bridge.store.request_dialog_scan())
                if parsed.path == "/history/request":
                    payload = self._json_body()
                    return self._send(200, bridge.store.request_history(
                        payload.get("peer_id"), payload.get("limit", 50)))
                if parsed.path == "/admin/config":
                    payload = self._json_body()
                    return self._send(200, bridge.store.update_config(
                        payload.get("patch", payload),
                        reason=str(payload.get("reason", "live admin update"))))
                if parsed.path == "/admin/character":
                    payload = self._json_body()
                    return self._send(200, bridge.store.update_character(
                        payload.get("patch", payload)))
                if parsed.path == "/admin/instruction":
                    payload = self._json_body()
                    return self._send(200, bridge.store.add_instruction_quiet(
                        payload.get("text", "")))
                if parsed.path == "/admin/group":
                    payload = self._json_body()
                    return self._send(200, bridge.store.set_group_enabled(
                        int(payload["peer_id"]), bool(payload.get("enabled", True)),
                        str(payload.get("mode", "mention_only"))))
                if parsed.path == "/admin/journal":
                    payload = self._json_body()
                    return self._send(200, bridge.store.post_journal(
                        payload.get("texts", payload.get("text", ""))))
                if parsed.path == "/notify-owner":
                    payload = self._json_body()
                    return self._send(200, bridge.store.notify_owner(payload.get("text", "")))
                if parsed.path == "/upload-file":
                    query = parse_qs(parsed.query)
                    filename = self.headers.get("X-Filename") or (query.get("filename") or ["file"])[0]
                    return self._send(200, bridge.upload_file(filename, self._body(MAX_UPLOAD_BYTES)))
                if parsed.path == "/import-data":
                    query = parse_qs(parsed.query)
                    force = (query.get("force") or ["0"])[0] in ("1", "true")
                    return self._send(200, bridge.import_data(self._body(MAX_IMPORT_BYTES), force=force))
                return self._send(404, {"ok": False, "error": "not_found"})
            except (ValidationError, ValueError, json.JSONDecodeError) as exc:
                return self._send(400, {"ok": False, "error": str(exc)})
            except Exception:
                return self._send(500, {"ok": False, "error": "internal_error"})

    return Handler


def main(argv=None):
    parser = argparse.ArgumentParser(prog="muse-bridge")
    parser.add_argument("--data-dir", default=os.environ.get("MUSE_DATA_DIR", "/data"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8080")))
    args = parser.parse_args(argv)
    token = os.environ.get("BRIDGE_TOKEN", "")
    if not token:
        print("BRIDGE_TOKEN belum diatur; bridge menolak berjalan.", flush=True)
        return 2
    bridge = Bridge(args.data_dir, token)
    server = ThreadingHTTPServer(("0.0.0.0", args.port), make_handler(bridge))
    print(f"bridge listening on port {args.port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
