import tempfile
import unittest
from pathlib import Path

from muse_telegram.setup_bot import SetupBotApp
from muse_telegram.setup_service import SetupService

OWNER = 111
CHAT = 999


def message(text, user_id=OWNER, photo=None, caption=None):
    msg = {
        "message_id": 1,
        "from": {"id": user_id},
        "chat": {"id": CHAT},
        "text": text,
    }
    if photo:
        msg["photo"] = photo
    if caption:
        msg["caption"] = caption
    return {"update_id": 1, "message": msg}


def callback(data, user_id=OWNER):
    return {
        "update_id": 2,
        "callback_query": {
            "id": "cb1",
            "from": {"id": user_id},
            "data": data,
            "message": {"message_id": 10, "chat": {"id": CHAT}},
        },
    }


class SetupBotTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "muse.sqlite3"
        self.service = SetupService(self.db, data_dir=Path(self.tmp.name))
        self.service.bootstrap_owner(OWNER)
        self.app = SetupBotApp(
            self.service, photo_downloader=lambda file_id: b"fake-jpeg-bytes"
        )

    def tearDown(self):
        self.tmp.cleanup()

    def test_unauthorized_user_is_rejected(self):
        actions = self.app.handle_update(message("/start", user_id=222))
        self.assertIn("Akses ditolak", actions[0]["payload"]["text"])

    def test_start_shows_inline_menu(self):
        actions = self.app.handle_update(message("/start"))
        keyboard = actions[0]["payload"]["reply_markup"]["inline_keyboard"]
        flat = [button["callback_data"] for row in keyboard for button in row]
        self.assertIn("menu:profile", flat)
        self.assertIn("menu:controls", flat)
        self.assertIn("backup:create", flat)

    def test_profile_edit_flow(self):
        self.app.handle_update(callback("profile:edit:location"))
        actions = self.app.handle_update(message("Jakarta, Indonesia"))
        self.assertIn("diperbarui", actions[0]["payload"]["text"])
        self.assertEqual(self.service.store.character()["location"], "Jakarta, Indonesia")

    def test_personality_edit_creates_new_config_version(self):
        before = self.service.store.active_config()["personality_prompt"]
        self.app.handle_update(callback("personality:edit:prompt"))
        self.app.handle_update(message("Santai, singkat, hangat."))
        after = self.service.store.active_config()["personality_prompt"]
        self.assertNotEqual(before, after)
        self.assertEqual(after, "Santai, singkat, hangat.")

    def test_emergency_stop_requires_confirmation(self):
        actions = self.app.handle_update(callback("controls:emergency_on"))
        self.assertFalse(self.service.store.emergency_stop())
        self.assertIn("Aktifkan emergency stop", actions[1]["payload"]["text"])
        self.app.handle_update(callback("confirm:emergency_on"))
        self.assertTrue(self.service.store.emergency_stop())

    def test_group_toggle(self):
        self.service.store.enqueue_message(-1001, 1, "halo", peer_type="group")
        self.assertFalse(self.service.groups()[0]["enabled"])
        self.app.handle_update(callback("group:toggle:-1001"))
        self.assertTrue(self.service.groups()[0]["enabled"])

    def test_memory_delete_requires_confirmation(self):
        store = self.service.store
        store.enqueue_message(1001, 1, "halo")
        episode = store.begin_episode()
        job = episode["jobs"][0]
        store.commit_decision(
            episode["episode_token"],
            {
                "job_id": job["job_id"],
                "actions": [{"type": "no_action", "peer_id": 1001}],
                "memory_updates": [
                    {"type": "contact_summary", "summary": "Memori dummy"}
                ],
            },
        )
        self.app.handle_update(callback("memory:delete:1001"))
        self.assertEqual(len(self.service.memory_overview()), 1)
        self.assertIsNotNone(self.service.memory_overview()[0]["summary"])
        self.app.handle_update(callback("confirm:memory_delete:1001"))
        self.assertIsNone(self.service.memory_overview()[0]["summary"])

    def test_gallery_upload_flow_with_mock_downloader(self):
        self.app.handle_update(callback("gallery:add"))
        self.app.handle_update(
            message("", photo=[{"file_id": "small", "file_size": 10}, {"file_id": "big", "file_size": 100}], caption="foto dummy")
        )
        actions = self.app.handle_update(message("food"))
        self.assertIn("ditambahkan", actions[0]["payload"]["text"])
        gallery = self.service.gallery()
        self.assertEqual(len(gallery), 1)
        self.assertEqual(gallery[0]["category"], "food")

    def test_anonymous_chat_is_locked(self):
        actions = self.app.handle_update(callback("menu:anon"))
        self.assertIn("NONAKTIF", actions[1]["payload"]["text"])
        self.assertFalse(
            self.service.store.active_config()["boundaries"]["anonymous_chat_enabled"]
        )

    def test_admin_add_and_last_owner_protection(self):
        self.app.handle_update(callback("admin:add"))
        self.app.handle_update(message("222"))
        self.assertTrue(self.service.is_admin(222))
        actions = self.app.handle_update(callback("confirm:admin_remove:111"))
        self.assertIn("cannot_remove_last_owner", actions[0]["payload"]["text"])
        self.assertTrue(self.service.is_admin(OWNER))

    def test_backup_creation_and_verification(self):
        actions = self.app.handle_update(callback("backup:create"))
        self.assertIn("Backup database selesai", actions[1]["payload"]["text"])
        backups = list((Path(self.tmp.name) / "backups").glob("*.sqlite3"))
        self.assertEqual(len(backups), 1)

    def test_journal_toggle_and_schedule_validation(self):
        self.app.handle_update(callback("journal:toggle"))
        self.assertTrue(self.service.store.active_config()["journal"]["enabled"])
        self.app.handle_update(callback("journal:edit:schedule"))
        actions = self.app.handle_update(message("25:99"))
        self.assertIn("tidak valid", actions[0]["payload"]["text"].lower())


if __name__ == "__main__":
    unittest.main()


class FakeAuthManager:
    def __init__(self):
        self.calls = []

    def account_status(self):
        return {"session_exists": False, "credentials_saved": False, "account": None}

    def start(self, owner_id, api_id, api_hash, phone):
        self.calls.append(("start", owner_id, api_id, phone))
        return {"status": "code_sent"}

    def verify_code(self, owner_id, code):
        self.calls.append(("code", owner_id, code))
        return {"status": "password_needed"}

    def verify_password(self, owner_id, password):
        self.calls.append(("password", owner_id))
        return {
            "status": "authorized",
            "account": {"id": 123, "username": "muse_account"},
        }

    def cancel(self, owner_id):
        return {"status": "cancelled"}


class SetupBotLoginTests(SetupBotTests):
    def setUp(self):
        super().setUp()
        self.auth = FakeAuthManager()
        self.app.auth_manager = self.auth

    def test_login_wizard_deletes_credential_messages(self):
        actions = self.app.handle_update(message("/login_muse"))
        self.assertIn("API ID", actions[0]["payload"]["text"])
        for value in ["123456", "a" * 32, "+6281200000000", "12345", "secret-2fa"]:
            actions = self.app.handle_update(message(value))
            self.assertEqual(actions[0]["method"], "deleteMessage")
        self.assertIn("berhasil", actions[1]["payload"]["text"])
        self.assertEqual(
            [call[0] for call in self.auth.calls], ["start", "code", "password"]
        )
        # Secrets must not be persisted in setup session payloads.
        self.assertEqual(self.service.get_session(OWNER)["payload"], {})


class SetupBotPersonalityUploadTests(SetupBotTests):
    def test_personality_md_upload(self):
        self.app.photo_downloader = lambda file_id: "# Muse\nSantai, hangat, singkat.".encode()
        self.app.handle_update(callback("personality:upload_md"))
        msg = message("")
        msg["message"]["document"] = {
            "file_id": "md1",
            "file_name": "personality.md",
            "file_size": 32,
            "mime_type": "text/markdown",
        }
        actions = self.app.handle_update(msg)
        self.assertIn("diperbarui", actions[0]["payload"]["text"])
        self.assertIn(
            "Santai, hangat",
            self.service.store.active_config()["personality_prompt"],
        )

    def test_personality_upload_rejects_non_md(self):
        self.app.handle_update(callback("personality:upload_md"))
        msg = message("")
        msg["message"]["document"] = {
            "file_id": "x",
            "file_name": "personality.txt",
            "file_size": 10,
        }
        actions = self.app.handle_update(msg)
        self.assertIn(".md", actions[0]["payload"]["text"])


class SetupBotPollingResilienceTests(SetupBotTests):
    def test_failed_action_does_not_kill_polling(self):
        from muse_telegram.setup_bot import run_polling

        class Transport:
            def __init__(self):
                self.calls = []

            def call(self, method, payload=None, timeout=35):
                self.calls.append(method)
                if method == "getUpdates":
                    return [message("/start")]
                raise RuntimeError("Telegram Bot API HTTP 400 on sendMessage")

        transport = Transport()
        result = run_polling(self.app, transport, self.service, once=True)
        self.assertTrue(result["ok"])
        self.assertEqual(result["updates"], 1)
        self.assertIn("sendMessage", transport.calls)
