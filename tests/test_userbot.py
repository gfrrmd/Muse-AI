import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from muse_telegram.setup_service import SetupService
from muse_telegram.userbot import UserbotDaemon

OWNER = 111


class FakeClient:
    def __init__(self):
        self.sent = []
        self.typing = []

    def action(self, peer_id, action):
        client = self

        class Ctx:
            async def __aenter__(self):
                client.typing.append((peer_id, action, "enter"))
                return None

            async def __aexit__(self, *args):
                client.typing.append((peer_id, action, "exit"))
                return False

        return Ctx()

    async def send_message(self, peer_id, text, reply_to=None):
        self.sent.append((peer_id, text, reply_to))
        return SimpleNamespace(id=777)

    async def get_messages(self, peer_id, limit=30):
        return getattr(self, "history", [])

    async def iter_messages(self, peer_id, limit=50):
        async def get_sender():
            return SimpleNamespace(username="si_bawel", first_name="Si", last_name="Bawel", title=None)
        msgs=[
            SimpleNamespace(id=55, sender_id=222, text="muse bawel bgt", message="muse bawel bgt", out=False, reply_to_msg_id=None, date=None, get_sender=get_sender),
            SimpleNamespace(id=54, sender_id=999, text="kok ga ada uke imut", message="kok ga ada uke imut", out=True, reply_to_msg_id=None, date=None, get_sender=get_sender),
        ]
        for m in msgs[:limit]:
            yield m

    async def iter_dialogs(self):
        dialogs = [
            SimpleNamespace(
                id=OWNER, name="Owner", is_group=False, is_channel=False,
                unread_count=0, archived=False,
                entity=SimpleNamespace(username="owner", bot=False),
            ),
            SimpleNamespace(
                id=-100123, name="Grup Tes", is_group=True, is_channel=True,
                unread_count=2, archived=False,
                entity=SimpleNamespace(username="gruptes", bot=False),
            ),
            SimpleNamespace(
                id=-100456, name="Channel Tes", is_group=False, is_channel=True,
                unread_count=0, archived=False,
                entity=SimpleNamespace(username=None, bot=False),
            ),
        ]
        for dialog in dialogs:
            yield dialog


def fake_event(sender_id=OWNER, chat_id=OWNER, text="halo", is_private=True, is_group=False, mentioned=False):
    read_calls = []

    async def mark_read():
        read_calls.append(True)

    message = SimpleNamespace(
        mark_read=mark_read,
        read_calls=read_calls,
        id=42,
        message=text,
        out=False,
        mentioned=mentioned,
        reply_to_msg_id=None,
        photo=None,
        media=None,
    )

    class Event:
        pass

    event = Event()
    event.message = message
    event.sender_id = sender_id
    event.chat_id = chat_id
    event.is_private = is_private
    event.is_group = is_group

    async def get_sender():
        return SimpleNamespace(
            id=sender_id, username="owner", first_name="Owner", last_name=None, bot=False
        )

    async def get_reply_message():
        return None

    event.get_sender = get_sender
    event.get_reply_message = get_reply_message
    return event


class UserbotDaemonTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "muse.sqlite3"
        service = SetupService(self.db, data_dir=Path(self.tmp.name))
        service.bootstrap_owner(OWNER)
        self.client = FakeClient()
        self.daemon = UserbotDaemon(self.db, data_dir=Path(self.tmp.name), client=self.client)
        self.daemon.me = SimpleNamespace(id=999, username="museparker")
        # Typing indicator is off by default (owner request); enable it
        # here so the typing mechanics stay covered.
        self.daemon.store.update_config({"typing_enabled": True})

    def tearDown(self):
        self.tmp.cleanup()

    def test_allowlisted_private_message_enqueues(self):
        result = asyncio.run(self.daemon.handle_event(fake_event()))
        self.assertTrue(result["created"])
        self.assertTrue(result["marked_read"])
        self.assertEqual(self.daemon.store.status()["counts"]["inbox_jobs"], 1)

    def test_typing_shows_while_job_active_then_stops(self):
        self.daemon.typing_delay_seconds = 0
        self.daemon.typing_poll_seconds = 0.01
        self.daemon.typing_max_seconds = 5

        async def scenario():
            result = await self.daemon.handle_event(fake_event())
            self.assertTrue(result["created"])
            task = self.daemon._typing_tasks[OWNER]
            await asyncio.sleep(0.05)
            self.assertIn((OWNER, "typing", "enter"), self.client.typing)
            self.assertFalse(task.done())
            # Muse finishes the job: typing must stop on its own.
            episode = self.daemon.store.begin_episode()
            self.daemon.store.commit_decision(
                episode["episode_token"],
                {
                    "job_id": episode["jobs"][0]["job_id"],
                    "actions": [
                        {"type": "send_message", "peer_id": OWNER, "text": "halo"}
                    ],
                },
            )
            await asyncio.wait_for(task, timeout=2)
            self.assertIn((OWNER, "typing", "exit"), self.client.typing)

        asyncio.run(scenario())

    def test_read_lands_before_typing_and_sender_lookup(self):
        # Regression: owner saw 'typing' before the read receipt. For an
        # allowlisted private chat the read must happen on arrival, before
        # the sender lookup, and typing only starts afterwards.
        order = []
        event = fake_event()

        async def mark_read():
            order.append("read")

        async def get_sender():
            order.append("get_sender")
            return SimpleNamespace(
                id=OWNER, username="owner", first_name="Owner",
                last_name=None, bot=False,
            )

        event.message.mark_read = mark_read
        event.get_sender = get_sender
        self.daemon.typing_delay_seconds = 0
        result = asyncio.run(self.daemon.handle_event(event))
        self.assertTrue(result["marked_read"])
        self.assertEqual(order, ["read", "get_sender"])

    def test_mark_read_falls_back_to_acknowledge(self):
        # A failed read path must not silently drop the read receipt:
        # if message.mark_read() fails, send_read_acknowledge is tried.
        ack_calls = []

        class Client(FakeClient):
            async def send_read_acknowledge(self, peer_id, max_id=None):
                ack_calls.append((peer_id, max_id))

        self.daemon.client = Client()
        event = fake_event()

        async def broken_mark_read():
            raise ValueError("entity not cached")

        event.message.mark_read = broken_mark_read
        result = asyncio.run(self.daemon.handle_event(event))
        self.assertTrue(result["marked_read"])
        self.assertEqual(ack_calls, [(OWNER, 42)])

    def test_mark_read_runs_both_paths_and_audits(self):
        # Regression: owner saw the inbox on Muse's account clear while
        # his side did not show read. Both idempotent read paths must run
        # (not stop at the first) and the outcome must be audited.
        ack_calls = []

        class Client(FakeClient):
            async def send_read_acknowledge(self, peer_id, max_id=None):
                ack_calls.append((peer_id, max_id))

        self.daemon.client = Client()
        event = fake_event()
        result = asyncio.run(self.daemon.handle_event(event))
        self.assertTrue(result["marked_read"])
        self.assertEqual(ack_calls, [(OWNER, 42)])
        rows = self.daemon.store._connect().execute(
            "SELECT detail FROM audit_log WHERE action='mark_read'"
        ).fetchall()
        self.assertTrue(any("send_read_acknowledge" in r[0] for r in rows))

    def test_non_allowlisted_private_greeting_enqueues(self):
        # Someone greeting Muse in private (e.g. directed there from a
        # group) must be queued, not silently dropped by the allowlist.
        result = asyncio.run(
            self.daemon.handle_event(fake_event(sender_id=222, chat_id=222))
        )
        self.assertTrue(result["created"])
        self.assertEqual(self.daemon.store.status()["counts"]["inbox_jobs"], 1)

    def test_private_sticker_greeting_is_readable(self):
        event = fake_event(sender_id=222, chat_id=222, text="")
        event.message.sticker = SimpleNamespace(
            attributes=[SimpleNamespace(alt="👋")]
        )
        event.message.media = object()
        result = asyncio.run(self.daemon.handle_event(event))
        self.assertTrue(result["created"])
        episode = self.daemon.store.begin_episode()
        job = episode["jobs"][0]
        self.assertEqual(job["media_type"], "sticker")
        self.assertEqual(job["text"], "[stiker 👋]")

    def test_timed_photo_is_labelled_without_downloading_it(self):
        event = fake_event(sender_id=222, chat_id=222, text="")
        event.message.photo = object()
        event.message.media = SimpleNamespace(ttl_seconds=10)
        result = asyncio.run(self.daemon.handle_event(event))
        self.assertTrue(result["created"])
        episode = self.daemon.store.begin_episode()
        job = episode["jobs"][0]
        self.assertEqual(job["media_type"], "timed_photo")
        self.assertEqual(job["text"], "[foto timer]")

    def test_outbox_replies_to_private_peer_who_greeted_first(self):
        store = self.daemon.store
        asyncio.run(
            self.daemon.handle_event(fake_event(sender_id=222, chat_id=222))
        )
        episode = store.begin_episode()
        job = episode["jobs"][0]
        store.commit_decision(
            episode["episode_token"],
            {
                "job_id": job["job_id"],
                "actions": [
                    {"type": "send_message", "peer_id": 222, "text": "haloo"}
                ],
            },
        )
        result = asyncio.run(self.daemon.execute_outbox_once())
        self.assertEqual(result["results"][0]["status"], "sent")
        self.assertEqual(self.client.sent[0][:2], (222, "haloo"))

    def test_group_requires_allowlist_and_mention(self):
        event = fake_event(chat_id=-1001, is_private=False, is_group=True, mentioned=True)
        result = asyncio.run(self.daemon.handle_event(event))
        self.assertEqual(result["ignored"], "group_not_allowlisted")
        self.daemon.store.set_group_enabled(-1001, True)
        event2 = fake_event(chat_id=-1001, is_private=False, is_group=True, mentioned=False)
        result2 = asyncio.run(self.daemon.handle_event(event2))
        self.assertEqual(result2["ignored"], "group_not_mentioned")
        result3 = asyncio.run(self.daemon.handle_event(event))
        self.assertTrue(result3["created"])

    def test_outbox_executes_only_allowlisted(self):
        store = self.daemon.store
        store.enqueue_message(OWNER, 1, "halo")
        episode = store.begin_episode()
        job = episode["jobs"][0]
        store.commit_decision(
            episode["episode_token"],
            {
                "job_id": job["job_id"],
                "actions": [
                    {"type": "send_message", "peer_id": OWNER, "text": "halo juga"}
                ],
            },
        )
        result = asyncio.run(self.daemon.execute_outbox_once())
        self.assertEqual(result["results"][0]["status"], "sent")
        self.assertEqual(self.client.sent[0][1], "halo juga")
        # Idempotent: second run sends nothing again.
        result2 = asyncio.run(self.daemon.execute_outbox_once())
        self.assertEqual(result2["results"], [])
        self.assertEqual(len(self.client.sent), 1)

    def test_dialog_scan_registers_groups_disabled(self):
        self.daemon.store.request_dialog_scan()
        result = asyncio.run(self.daemon.scan_dialogs_once())
        self.assertTrue(result["ok"])
        self.assertEqual(
            result["counts"], {"user": 1, "bot": 0, "group": 1, "channel": 1}
        )
        scan = self.daemon.store.dialog_scan()
        self.assertEqual(scan["status"], "done")
        self.assertEqual([d["name"] for d in scan["dialogs"]], ["Grup Tes", "Channel Tes"])
        # Discovered group is registered but not enabled.
        self.assertFalse(self.daemon.store.group_enabled(-100123))
        # No pending request -> no rescan.
        again = asyncio.run(self.daemon.scan_dialogs_once())
        self.assertEqual(again["skipped"], "done")

    def test_history_fetch_returns_recent_group_messages(self):
        self.daemon.store.upsert_peer(-100123, "group", display_name="Grup Tes")
        self.daemon.store.request_history(-100123, 50)
        result = asyncio.run(self.daemon.fetch_history_once())
        self.assertTrue(result["ok"])
        hist = self.daemon.store.history()
        self.assertEqual(hist["status"], "done")
        self.assertEqual([m["telegram_message_id"] for m in hist["messages"]], [54, 55])
        self.assertEqual(hist["messages"][1]["sender_username"], "si_bawel")
        again = asyncio.run(self.daemon.fetch_history_once())
        self.assertEqual(again["skipped"], "done")

    def test_emergency_stop_blocks_outbox(self):
        store = self.daemon.store
        store.enqueue_message(OWNER, 1, "halo")
        episode = store.begin_episode()
        store.commit_decision(
            episode["episode_token"],
            {
                "job_id": episode["jobs"][0]["job_id"],
                "actions": [
                    {"type": "send_message", "peer_id": OWNER, "text": "halo"}
                ],
            },
        )
        store.set_emergency_stop(True)
        result = asyncio.run(self.daemon.execute_outbox_once())
        self.assertTrue(result["blocked"])
        self.assertEqual(self.client.sent, [])


if __name__ == "__main__":
    unittest.main()


class OwnerPromptTests(UserbotDaemonTests):
    def test_owner_prompt_stored_as_instruction(self):
        async def run():
            result = await self.daemon.handle_event(
                fake_event(text="/prompt nextnya jangan pakai kata itu ya")
            )
            self.assertEqual(
                result["owner_instruction"],
                "nextnya jangan pakai kata itu ya",
            )
            self.assertEqual(self.daemon.store.status()["by_status"]["inbox"], {"done": 1})
            self.assertEqual(
                self.daemon.store.status()["by_status"]["outbox"], {"pending": 1}
            )

        asyncio.run(run())


class ReconcileMissedTests(UserbotDaemonTests):
    def test_reconcile_creates_once_no_double(self):
        from datetime import datetime, timezone

        async def mark_read():
            return None

        async def get_sender():
            return SimpleNamespace(
                id=OWNER, username="owner", first_name="Owner",
                last_name=None, bot=False,
            )

        msg = SimpleNamespace(
            id=99, message="halo kelewat", out=False, mentioned=False,
            reply_to_msg_id=None, photo=None, media=None,
            sender_id=OWNER, date=datetime.now(timezone.utc),
            mark_read=mark_read, get_sender=get_sender,
        )

        class Client(FakeClient):
            async def iter_messages(self, chat_id, limit=50):
                yield msg

        self.daemon.client = Client()

        async def run():
            first = await self.daemon.reconcile_missed_once()
            second = await self.daemon.reconcile_missed_once()
            self.assertEqual(first["created"], 1)
            self.assertEqual(second["created"], 0)
            self.assertEqual(
                self.daemon.store.status()["counts"]["inbox_jobs"], 1
            )

        asyncio.run(run())


class StuckOutboxRecoveryTests(UserbotDaemonTests):
    def _make_stuck(self, text="balasan nyangkut"):
        import sqlite3, time
        store = self.daemon.store
        store.enqueue_message(OWNER, 4242, "halo")
        episode = store.begin_episode()
        committed = store.commit_decision(episode["episode_token"], {
            "job_id": episode["jobs"][0]["job_id"],
            "actions": [{"type": "send_message", "peer_id": OWNER, "text": text}],
        })
        outbox_id = committed["outbox_ids"][0]
        store.claim_outbox()  # daemon "dies" here, row stays 'sending'
        con = sqlite3.connect(self.db)
        con.execute("UPDATE outbox_actions SET claimed_at=? WHERE id=?",
                    (time.time() - 600, outbox_id))
        con.commit(); con.close()
        return outbox_id

    def test_stuck_not_in_history_is_requeued_and_resent(self):
        self._make_stuck()
        self.client.history = []
        result = asyncio.run(self.daemon.recover_stuck_outbox_once())
        self.assertEqual(result["recovered"][0]["recovery"], "requeued")
        asyncio.run(self.daemon.execute_outbox_once())
        self.assertEqual(self.client.sent, [(OWNER, "balasan nyangkut", None)])
        self.assertEqual(
            self.daemon.store.status()["by_status"]["outbox"], {"sent": 1})

    def test_stuck_already_in_history_is_not_resent(self):
        from datetime import datetime, timezone
        self._make_stuck()
        self.client.history = [SimpleNamespace(
            id=555, out=True, message="balasan nyangkut", media=None,
            date=datetime.now(timezone.utc))]
        result = asyncio.run(self.daemon.recover_stuck_outbox_once())
        self.assertEqual(result["recovered"][0]["recovery"], "already_sent")
        asyncio.run(self.daemon.execute_outbox_once())
        self.assertEqual(self.client.sent, [])
        self.assertEqual(
            self.daemon.store.status()["by_status"]["outbox"], {"sent": 1})


class ConnectRetryTests(UserbotDaemonTests):
    def test_connect_with_retry_survives_transient_failures(self):
        attempts = {"n": 0}

        async def flaky_connect():
            attempts["n"] += 1
            if attempts["n"] < 3:
                raise ConnectionError("proxy down")
            return SimpleNamespace(id=999, username="museparker")

        self.daemon.connect = flaky_connect
        self.daemon.connect_retry_initial_seconds = 0.01
        me = asyncio.run(self.daemon.connect_with_retry())
        self.assertEqual(attempts["n"], 3)
        self.assertEqual(me.username, "museparker")

    def test_connect_with_retry_raises_on_permanent_failure(self):
        async def bad_connect():
            raise RuntimeError("telegram_session_not_authorized")

        self.daemon.connect = bad_connect
        self.daemon.connect_retry_initial_seconds = 0.01
        with self.assertRaises(RuntimeError):
            asyncio.run(self.daemon.connect_with_retry())
