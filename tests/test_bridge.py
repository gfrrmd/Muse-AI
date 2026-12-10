import io
import json
import tarfile
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

from muse_telegram.bridge import Bridge, make_handler
from muse_telegram.core import ValidationError


class BridgeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name)
        self.bridge = Bridge(self.data, "test-token-123")
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.bridge))
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.tmp.cleanup()

    def call(self, method, path, body=None, token="test-token-123", raw=False, headers=None):
        url = f"http://127.0.0.1:{self.port}{path}"
        data = body if raw else (json.dumps(body).encode() if body is not None else None)
        req = urllib.request.Request(url, data=data, method=method)
        if token:
            req.add_header("Authorization", f"Bearer {token}")
        for key, value in (headers or {}).items():
            req.add_header(key, value)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read())

    def test_health_no_auth_no_sensitive(self):
        status, payload = self.call("GET", "/health", token=None)
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        self.assertFalse(payload["data_ready"])

    def test_auth_required(self):
        for token in (None, "salah"):
            status, _ = self.call("GET", "/queue", token=token)
            self.assertEqual(status, 401)

    def test_queue_begin_context_commit_roundtrip(self):
        store = self.bridge.store
        store.upsert_peer(1935020089, "user")
        store.enqueue_message(peer_id=1935020089, telegram_message_id=1, text="halo muse")
        status, queue = self.call("GET", "/queue")
        self.assertEqual((status, queue["pending"]), (200, 1))
        status, episode = self.call("POST", "/episode/begin", {"limit": 5})
        self.assertEqual(status, 200)
        self.assertEqual(len(episode["jobs"]), 1)
        token = episode["episode_token"]
        job_id = episode["jobs"][0]["job_id"]
        status, context = self.call("GET", f"/episode/context?token={token}&job_id={job_id}")
        self.assertEqual(status, 200)
        self.assertIn("halo muse", json.dumps(context))
        status, result = self.call("POST", "/episode/commit", {
            "episode_token": token,
            "decision": {"job_id": job_id, "actions": [
                {"type": "send_message", "peer_id": 1935020089, "text": "halo juga"}]},
        })
        self.assertEqual(status, 200)
        self.assertEqual(len(result["outbox_ids"]), 1)
        _, queue = self.call("GET", "/queue")
        self.assertEqual(queue["pending"], 0)

    def test_dialog_scan_request_roundtrip(self):
        status, scan = self.call("GET", "/dialog-scan")
        self.assertEqual((status, scan["status"]), (200, "never"))
        status, scan = self.call("POST", "/dialog-scan/request", {})
        self.assertEqual((status, scan["status"]), (200, "pending"))
        status, scan = self.call("GET", "/dialog-scan")
        self.assertEqual((status, scan["status"]), (200, "pending"))

    def test_history_request_roundtrip(self):
        status, hist = self.call("GET", "/history")
        self.assertEqual((status, hist["status"]), (200, "never"))
        # Unknown/private peer is rejected.
        status, hist = self.call("POST", "/history/request", {"peer_id": 1935020089})
        self.assertEqual(status, 400)

    def test_upload_file(self):
        status, result = self.call("POST", "/upload-file", b"isi file", raw=True,
                                   headers={"X-Filename": "../hasil.txt"})
        self.assertEqual(status, 200)
        path = Path(result["file_path"])
        self.assertEqual(path.parent.name, "owner_tasks")
        self.assertTrue(path.name.endswith("hasil.txt"))
        self.assertEqual(path.read_bytes(), b"isi file")

    def _tar(self, members):
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            for name, content in members.items():
                info = tarfile.TarInfo(name)
                info.size = len(content)
                tar.addfile(info, io.BytesIO(content))
        return buf.getvalue()

    def test_import_rejects_traversal_and_unknown_paths(self):
        for name in ("../jahat.txt", "/etc/passwd", "sessions/../../jahat", "rahasia.txt"):
            with self.assertRaises(ValidationError):
                self.bridge.import_data(self._tar({name: b"x"}))

    def test_import_data_then_refuses_without_force(self):
        payload = self._tar({
            "telegram_credentials.json": b"{}",
            "sessions/muse.session": b"session-bytes",
            "gallery/foto.jpg": b"jpg",
        })
        status, result = self.call("POST", "/import-data", payload, raw=True)
        self.assertEqual(status, 200)
        self.assertTrue(result["data_ready"])
        self.assertTrue((self.data / "gallery" / "foto.jpg").is_file())
        status, _ = self.call("POST", "/import-data", payload, raw=True)
        self.assertEqual(status, 400)


if __name__ == "__main__":
    unittest.main()
