import json
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path

from muse_telegram.core import MuseStore, ValidationError
from muse_telegram.security import redact


class FoundationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "muse.sqlite3"
        self.store = MuseStore(self.db)

    def tearDown(self):
        self.tmp.cleanup()

    def claim_one(self, peer_id=1001, message_id=1, text="Halo Muse"):
        result = self.store.enqueue_message(peer_id, message_id, text)
        episode = self.store.begin_episode()
        self.assertTrue(episode["acquired"])
        self.assertEqual(len(episode["jobs"]), 1)
        return result["job_id"], episode["episode_token"]

    def test_seed_identity_and_no_telegram_connection(self):
        self.assertEqual(self.store.character()["name"], "Muse")
        self.assertFalse(self.store.status()["telegram_connected"])
        self.assertFalse(self.store.active_config()["boundaries"]["anonymous_chat_enabled"])

    def test_status_reflects_authorized_userbot_heartbeat(self):
        con = sqlite3.connect(self.db)
        try:
            con.execute(
                "INSERT INTO heartbeats(component,status,detail,updated_at) "
                "VALUES ('telegram_userbot','authorized','login_verified',?)",
                (time.time(),),
            )
            con.commit()
        finally:
            con.close()
        self.assertTrue(self.store.status()["telegram_connected"])

    def test_duplicate_message_creates_one_job(self):
        first = self.store.enqueue_message(1001, 1, "halo")
        second = self.store.enqueue_message(1001, 1, "halo lagi")
        self.assertTrue(first["created"])
        self.assertFalse(second["created"])
        self.assertEqual(first["job_id"], second["job_id"])

    def test_empty_queue_noop_releases_lock(self):
        episode = self.store.begin_episode()
        self.assertTrue(episode["acquired"])
        self.assertTrue(episode["noop"])
        self.assertFalse(self.store.status()["lock_active"])

    def test_overlap_lock_rejects_second_episode(self):
        self.store.enqueue_message(1001, 1, "halo")
        first = self.store.begin_episode()
        second = self.store.begin_episode()
        self.assertTrue(first["acquired"])
        self.assertFalse(second["acquired"])

    def test_commit_outbox_and_mock_execute_idempotent(self):
        job_id, token = self.claim_one()
        committed = self.store.commit_decision(
            token,
            {
                "job_id": job_id,
                "actions": [
                    {"type": "send_message", "peer_id": 1001, "text": "Halo juga"}
                ],
                "memory_updates": [
                    {
                        "type": "contact_summary",
                        "summary": "Kontak dummy menyukai kopi.",
                        "preferences": {"drink": "coffee"},
                    }
                ],
            },
        )
        self.assertEqual(len(committed["outbox_ids"]), 1)
        first = self.store.mock_execute()
        second = self.store.mock_execute()
        self.assertEqual(len(first["executed"]), 1)
        self.assertEqual(len(second["executed"]), 0)
        self.assertEqual(self.store.status()["counts"]["mock_sent"], 1)

    def test_validator_rejects_unknown_action_and_cross_peer(self):
        job_id, token = self.claim_one()
        with self.assertRaises(ValidationError):
            self.store.commit_decision(
                token,
                {"job_id": job_id, "actions": [{"type": "delete_conversation", "peer_id": 1001}]},
            )
        with self.assertRaises(ValidationError):
            self.store.commit_decision(
                token,
                {
                    "job_id": job_id,
                    "actions": [
                        {"type": "send_message", "peer_id": 9999, "text": "salah peer"}
                    ],
                },
            )

    def test_context_is_peer_isolated(self):
        # Seed memory for peer A through a completed decision.
        job_a, token_a = self.claim_one(peer_id=1001, message_id=1)
        self.store.commit_decision(
            token_a,
            {
                "job_id": job_a,
                "actions": [{"type": "no_action", "peer_id": 1001}],
                "memory_updates": [
                    {"type": "contact_summary", "summary": "Rahasia kontak A"}
                ],
            },
        )
        job_b, token_b = self.claim_one(peer_id=2002, message_id=1, text="Halo dari B")
        context = self.store.context_for_job(token_b, job_b)
        self.assertIsNone(context["contact_memory"])
        self.assertNotIn("Rahasia kontak A", str(context))

    def test_group_requires_allowlist(self):
        ignored = self.store.enqueue_message(
            -100123, 1, "halo grup", peer_type="group"
        )
        self.assertFalse(ignored["created"])
        self.store.set_group_enabled(-100123, True)
        accepted = self.store.enqueue_message(
            -100123, 2, "halo lagi", peer_type="group"
        )
        self.assertTrue(accepted["created"])

    def test_group_reply_defaults_to_trigger_message(self):
        self.store.set_group_enabled(-100123, True)
        result = self.store.enqueue_message(
            -100123, 42, "halo grup", peer_type="group"
        )
        episode = self.store.begin_episode()
        job_id, token = result["job_id"], episode["episode_token"]
        committed = self.store.commit_decision(
            token,
            {
                "job_id": job_id,
                "actions": [
                    {"type": "send_message", "peer_id": -100123, "text": "halo"}
                ],
            },
        )
        con = sqlite3.connect(self.db)
        try:
            payload = con.execute(
                "SELECT payload_json FROM outbox_actions WHERE id=?",
                (committed["outbox_ids"][0],),
            ).fetchone()[0]
        finally:
            con.close()
        self.assertEqual(json.loads(payload)["reply_to_message_id"], 42)

    def test_owner_can_direct_message_to_joined_group(self):
        con = sqlite3.connect(self.db)
        try:
            con.execute(
                "INSERT INTO admins(telegram_user_id,role,enabled,created_at) "
                "VALUES (1001,'owner',1,?)",
                (time.time(),),
            )
            con.commit()
        finally:
            con.close()
        self.store.upsert_peer(-100123, "group", display_name="Grup")
        job_id, token = self.claim_one(text="kirim ke grup")
        # Owner context lists joined groups even before auto-reply is
        # enabled, and an explicit owner post does not need the allowlist.
        context = self.store.context_for_job(token, job_id)
        self.assertEqual(context["enabled_groups"], [])
        self.assertEqual(
            context["known_groups"],
            [{"peer_id": -100123, "username": None, "display_name": "Grup",
              "enabled": 0, "emergency_mute": 0}],
        )
        self.store.set_group_enabled(-100123, True)
        context = self.store.context_for_job(token, job_id)
        self.assertEqual(
            context["enabled_groups"],
            [{"peer_id": -100123, "username": None, "display_name": "Grup"}],
        )
        committed = self.store.commit_decision(
            token,
            {
                "job_id": job_id,
                "actions": [
                    {"type": "send_message", "peer_id": -100123, "text": "halo grup",
                     "reply_to_message_id": 55},
                    {"type": "send_message", "peer_id": 1001, "text": "sudah"},
                ],
            },
        )
        self.assertEqual(len(committed["outbox_ids"]), 2)

    def test_owner_can_post_to_configured_journal_channel_only(self):
        con = sqlite3.connect(self.db)
        try:
            con.execute(
                "INSERT INTO admins(telegram_user_id,role,enabled,created_at) "
                "VALUES (1001,'owner',1,?)",
                (time.time(),),
            )
            con.commit()
        finally:
            con.close()
        self.store.upsert_peer(-100456, "channel", display_name="Jurnal Muse")
        job_id, token = self.claim_one(text="posting ke channel")
        # Not configured as the journal channel yet: rejected.
        with self.assertRaises(ValidationError):
            self.store.commit_decision(
                token,
                {
                    "job_id": job_id,
                    "actions": [
                        {"type": "send_message", "peer_id": -100456, "text": "halo"}
                    ],
                },
            )
        config = self.store.active_config()
        config["journal"] = {
            "enabled": True,
            "channel_id": -100456,
            "schedule": "21:00",
        }
        con = sqlite3.connect(self.db)
        try:
            con.execute(
                "UPDATE config_versions SET config_json=? WHERE active=1",
                (json.dumps(config),),
            )
            con.commit()
        finally:
            con.close()
        self.assertTrue(self.store.journal_channel_enabled(-100456))
        committed = self.store.commit_decision(
            token,
            {
                "job_id": job_id,
                "actions": [
                    {"type": "send_message", "peer_id": -100456, "text": "halo channel"},
                    {"type": "send_message", "peer_id": 1001, "text": "sudah"},
                ],
            },
        )
        self.assertEqual(len(committed["outbox_ids"]), 2)

    def test_emergency_stop_blocks_mock_execute(self):
        job_id, token = self.claim_one()
        self.store.commit_decision(
            token,
            {
                "job_id": job_id,
                "actions": [{"type": "send_message", "peer_id": 1001, "text": "halo"}],
            },
        )
        self.store.set_emergency_stop(True)
        result = self.store.mock_execute()
        self.assertTrue(result["blocked"])
        self.assertEqual(self.store.status()["counts"]["mock_sent"], 0)
        self.store.set_emergency_stop(False)
        self.assertEqual(len(self.store.mock_execute()["executed"]), 1)

    def test_uncertain_outbox_is_not_resent_until_reconciled(self):
        job_id, token = self.claim_one()
        committed = self.store.commit_decision(
            token,
            {
                "job_id": job_id,
                "actions": [{"type": "send_message", "peer_id": 1001, "text": "halo"}],
            },
        )
        outbox_id = committed["outbox_ids"][0]
        self.store.mark_outbox_uncertain(outbox_id)
        self.assertEqual(len(self.store.mock_execute()["executed"]), 0)
        self.store.reconcile_outbox(outbox_id, sent=False)
        self.assertEqual(len(self.store.mock_execute()["executed"]), 1)

    def test_expired_lock_recovers_processing_job(self):
        self.store.enqueue_message(1001, 1, "halo")
        first = self.store.begin_episode(lock_ttl_seconds=600)
        self.assertTrue(first["acquired"])
        con = sqlite3.connect(self.db)
        con.execute("UPDATE episode_lock SET expires_at=? WHERE id=1", (time.time() - 1,))
        con.commit()
        con.close()
        second = self.store.begin_episode()
        self.assertTrue(second["acquired"])
        self.assertEqual(len(second["jobs"]), 1)

    def test_timed_photo_requires_ttl_10_and_known_photo(self):
        photo_file = Path(self.tmp.name) / "photo.jpg"
        photo_file.write_bytes(b"not-a-real-jpeg-but-enough-for-hash")
        photo = self.store.add_photo(photo_file, "selfie_character")
        job_id, token = self.claim_one()
        with self.assertRaises(ValidationError):
            self.store.commit_decision(
                token,
                {
                    "job_id": job_id,
                    "actions": [
                        {
                            "type": "send_timed_photo",
                            "peer_id": 1001,
                            "photo_id": photo["photo_id"],
                            "ttl_seconds": 30,
                        }
                    ],
                },
            )
        committed = self.store.commit_decision(
            token,
            {
                "job_id": job_id,
                "actions": [
                    {
                        "type": "send_timed_photo",
                        "peer_id": 1001,
                        "photo_id": photo["photo_id"],
                        "ttl_seconds": 10,
                    }
                ],
            },
        )
        self.assertEqual(len(committed["outbox_ids"]), 1)

    def test_redaction_removes_common_secret_shapes(self):
        text = redact("bot_token=123456:abcdefghijklmnopqrstuvwxyz api_hash=abcdef")
        self.assertNotIn("abcdefghijklmnopqrstuvwxyz", text)
        self.assertNotIn("abcdef", text)


if __name__ == "__main__":
    unittest.main()
