"""Limited Telethon MTProto daemon for Muse.

Limited mode:
- Private messages from humans who message Muse first (owner/admins plus
  anyone greeting Muse in private, including sticker-only greetings).
  Bots and opted-out peers are ignored; Muse never cold-messages anyone.
- Group messages only from groups explicitly enabled in Setup Bot, and only
  when Muse is mentioned or the message replies to Muse.
- Outbox execution only for send_message actions to private peers who
  initiated the conversation (or allowlisted peers) or enabled groups.
- Emergency stop blocks outbox execution.
- No cold outreach, no anonymous chat. Gallery photos only via
  send_photo / send_timed_photo (native Telegram TTL, 10 seconds).
"""
import argparse
import fcntl
import asyncio
import json
import os
import re
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from pathlib import Path

from .core import MuseStore
from .setup_service import SetupService
from .telegram_auth import TelegramAuthManager


# Group wake words are config-driven (config key "group_wake_words",
# list of words) so they can be toggled live via the bridge admin API
# without a code push. Default empty: groups wake only on mention or
# reply, so the account does not look online all the time.
def _wake_word(text, words=()):
    if not text or not words:
        return False
    pattern = r"\b(?:" + "|".join(re.escape(str(w)) for w in words if str(w).strip()) + r")\b"
    return bool(re.search(pattern, str(text), re.IGNORECASE))


class UserbotDaemon:
    def __init__(self, db_path, data_dir=None, client=None):
        self.db_path = str(db_path)
        self.store = MuseStore(db_path)
        self.service = SetupService(db_path, data_dir=data_dir)
        self.auth = TelegramAuthManager(self.service, data_dir=data_dir)
        self.client = client
        self._client_injected = client is not None
        self.me = None
        self._stopping = False
        self.connect_retry_initial_seconds = 5.0
        self.connect_retry_max_seconds = 60.0
        self._typing_tasks = {}
        # Brief pause after auto-read so typing does not appear in the same
        # instant; cap it so a stuck episode never types forever.
        self.typing_delay_seconds = 3.0
        self.typing_poll_seconds = 2.0
        self.typing_max_seconds = 180.0

    def _make_client(self):
        credentials = self.auth.load_credentials()
        if not credentials:
            raise RuntimeError("telegram_credentials_missing")
        if not self.auth.session_exists():
            raise RuntimeError("telegram_session_missing")
        return self.auth._make_client(credentials["api_id"], credentials["api_hash"])

    async def connect(self):
        if self.client is None:
            self.client = self._make_client()
        await self.client.connect()
        if not await self.client.is_user_authorized():
            raise RuntimeError("telegram_session_not_authorized")
        self.me = await self.client.get_me()
        self.auth._record_account(self.me)
        self.store.heartbeat(
            "telegram_userbot", "ok", f"daemon_connected @{getattr(self.me, 'username', '')}"
        )
        try:
            await self.client.catch_up()
        except Exception:
            pass
        await self._set_offline()
        await self._detect_discussion_group()
        return self.me

    async def _detect_discussion_group(self):
        """Find the journal channel's linked discussion group, if any."""
        try:
            cfg = self.store.active_config().get("journal") or {}
            if not cfg.get("enabled") or not cfg.get("channel_id"):
                return
            from telethon.tl.functions.channels import GetFullChannelRequest
            entity = await self.client.get_entity(int(cfg["channel_id"]))
            full = await self.client(GetFullChannelRequest(entity))
            linked = getattr(full.full_chat, "linked_chat_id", None)
            if linked:
                group_id = int(f"-100{linked}")
                self.store.upsert_peer(group_id, "group", display_name="Diskusi Jurnal Muse")
                self.store.set_group_enabled(group_id, True)
                if cfg.get("discussion_group_id") != group_id:
                    cfg = dict(cfg); cfg["discussion_group_id"] = group_id
                    self.store.update_config({"journal": cfg}, actor="daemon",
                                             reason="linked discussion group")
        except Exception:
            pass

    async def connect_with_retry(self):
        """Connect, retrying transient failures instead of dying.

        The egress proxy / Telegram connection drops regularly (403,
        connection refused/reset, session DB briefly locked by an
        overlapping restart). Crashing on the first failure meant the
        watchdog had to resurrect the daemon every few minutes -- and
        its restart could overlap the old process and lock the session
        DB again. Stay alive and back off instead; only permanent
        configuration problems (missing credentials/session, session
        not authorized) are fatal.
        """
        delay = self.connect_retry_initial_seconds
        permanent = {
            "telegram_credentials_missing",
            "telegram_session_missing",
            "telegram_session_not_authorized",
        }
        while not self._stopping:
            try:
                return await self.connect()
            except Exception as exc:
                if str(exc) in permanent:
                    raise
                try:
                    self.store.heartbeat(
                        "telegram_userbot",
                        "error",
                        f"connect_retry {type(exc).__name__}",
                    )
                except Exception:
                    pass
                # Drop the half-open client so the next attempt starts
                # clean (a fresh Telethon client reopens the session).
                if self.client is not None and not self._client_injected:
                    try:
                        await self.client.disconnect()
                    except Exception:
                        pass
                    self.client = None
                await asyncio.sleep(delay)
                delay = min(delay * 2, self.connect_retry_max_seconds)

    async def _set_offline(self):
        """Tell Telegram we are offline.

        A connected MTProto client otherwise shows the account as
        online continuously, even with no messages. Presence should
        only flicker during real activity (typing/sending).
        """
        try:
            from telethon.tl.functions.account import UpdateStatusRequest
            await self.client(UpdateStatusRequest(offline=True))
        except Exception:
            pass

    async def _heartbeat_loop(self):
        """Heartbeat on its own task.

        Previously the heartbeat was written from the main loop, so any
        long await there (history reconcile, flood-wait sleep, a slow
        send) made the heartbeat look stale and the watchdog restarted
        a healthy daemon -- repeatedly. As long as the event loop is
        alive, this keeps the heartbeat fresh.
        """
        while not self._stopping:
            try:
                self.store.heartbeat("telegram_userbot", "ok", "daemon_polling")
            except Exception:
                pass
            await asyncio.sleep(30)

    def _is_allowed_private(self, sender_id):
        return int(sender_id) in self.store.userbot_allowlist()

    @staticmethod
    def _describe_media(message):
        """Return (media_type, placeholder_text) for a media message.

        Stickers carry no text, so without this a sticker greeting would
        reach the brain as an empty message. Telegram stickers carry an
        associated emoji (``alt``); surface it as e.g. ``[stiker 👋]`` so
        the greeting is readable. Other media get a plain placeholder.
        """
        sticker = getattr(message, "sticker", None)
        if sticker is not None:
            alt = ""
            for attr in getattr(sticker, "attributes", None) or []:
                alt = getattr(attr, "alt", "") or alt
            return "sticker", ("[stiker %s]" % alt).strip() if alt else "[stiker]"
        media = getattr(message, "media", None)
        ttl_seconds = getattr(media, "ttl_seconds", None)
        if ttl_seconds is None:
            ttl_seconds = getattr(message, "ttl_seconds", None)
        is_timed = bool(ttl_seconds)
        if getattr(message, "photo", None):
            # Timed/view-once media is labelled distinctly so the brain can
            # react appreciatively, but its contents are deliberately not
            # downloaded or retained: the timer is the sender's privacy
            # control, so no visual detail may be claimed from it.
            if is_timed:
                return "timed_photo", "[foto timer]"
            return "photo", "[foto]"
        for name, label in (
            ("gif", "[gif]"),
            ("voice", "[pesan suara]"),
            ("video_note", "[video note]"),
            ("video", "[video]"),
            ("audio", "[audio]"),
            ("document", "[file]"),
        ):
            if getattr(message, name, None):
                if is_timed:
                    return f"timed_{name}", label[:-1] + " timer]"
                return name, label
        if media:
            if is_timed:
                return "timed_media", "[media timer]"
            return type(media).__name__, "[media]"
        return None, ""

    async def handle_event(self, event):
        message = event.message
        if getattr(message, "out", False):
            return {"ok": True, "ignored": "outgoing"}
        sender_id = getattr(event, "sender_id", None)
        chat_id = getattr(event, "chat_id", None)
        if sender_id is None or chat_id is None:
            return {"ok": True, "ignored": "missing_ids"}
        if self.me is not None and int(sender_id) == int(self.me.id):
            return {"ok": True, "ignored": "self"}

        is_private = bool(getattr(event, "is_private", False))
        is_group = bool(getattr(event, "is_group", False))
        # Read first, typing second -- starting the instant the message
        # arrives. A typing task left over from the previous job must be
        # stopped and awaited before anything else, otherwise 'typing' is
        # already showing while this message is still unread (the sender
        # lookup / enqueue below are awaits during which it would linger).
        # Allowlisted private chats and mentioned enabled-group messages
        # are also marked read right here, before any other await; other
        # private chats are marked read below once the sender is known not
        # to be a bot, but with typing already stopped.
        early_peer_id = None
        marked_read = False
        if is_private:
            early_peer_id = int(sender_id)
        elif is_group and self.store.group_enabled(chat_id):
            early_peer_id = int(chat_id)
        if early_peer_id is not None:
            await self._stop_typing(early_peer_id)
            if (is_private and self._is_allowed_private(sender_id)) or (
                is_group
                and (
                    bool(getattr(message, "mentioned", False))
                    or _wake_word(getattr(message, "message", ""), self.store.group_wake_words())
                )
            ):
                marked_read = await self._mark_read(message, early_peer_id)
        sender = None
        try:
            sender = await event.get_sender()
        except Exception:
            sender = None
        if sender is not None and getattr(sender, "bot", False):
            return {"ok": True, "ignored": "bot_sender"}

        if is_private:
            # Anyone human who greets Muse in private gets queued (bots and
            # opted-out peers are filtered elsewhere); owner/admins keep
            # priority over other private chats.
            peer_id = int(sender_id)
            peer_type = "user"
        elif is_group:
            if not self.store.group_enabled(chat_id):
                return {"ok": True, "ignored": "group_not_allowlisted"}
            mentioned = bool(getattr(message, "mentioned", False))
            reply_to = getattr(message, "reply_to_msg_id", None)
            is_reply_to_me = False
            if reply_to:
                try:
                    replied = await event.get_reply_message()
                    is_reply_to_me = bool(
                        replied and self.me and int(replied.sender_id) == int(self.me.id)
                    )
                except Exception:
                    is_reply_to_me = False
            wake = _wake_word(getattr(message, "message", ""), self.store.group_wake_words())
            journal_cfg = self.store.active_config().get("journal") or {}
            is_discussion = int(chat_id) == int(journal_cfg.get("discussion_group_id") or 0)
            # Discussion group: every human comment wakes the brain with
            # full thread context; it may still choose no_action.
            spam_limited = bool(self.store.active_config().get("spam_limit_mode"))
            if spam_limited and not is_discussion:
                # Spam-limited account can only post where it is admin
                # (journal channel + its discussion group). Observe
                # other groups silently, never reply there.
                try:
                    self.store.observe_message(
                        peer_id=int(chat_id), peer_type="group",
                        telegram_message_id=int(message.id),
                        sender_id=int(sender_id),
                        text=getattr(message, "message", "") or "",
                        reply_to_message_id=getattr(message, "reply_to_msg_id", None),
                    )
                except Exception:
                    pass
                return {"ok": True, "ignored": "spam_limit_group"}
            if not mentioned and not is_reply_to_me and not wake and not is_discussion:
                # Record silently so a later trigger has real context of
                # what the group was talking about; no job, no reply.
                try:
                    self.store.observe_message(
                        peer_id=int(chat_id), peer_type="group",
                        telegram_message_id=int(message.id),
                        sender_id=int(sender_id),
                        text=getattr(message, "message", "") or "",
                        reply_to_message_id=getattr(message, "reply_to_msg_id", None),
                    )
                except Exception:
                    pass
                return {"ok": True, "ignored": "group_not_mentioned"}
            peer_id = int(chat_id)
            peer_type = "group"
        else:
            return {"ok": True, "ignored": "unsupported_chat"}

        username = getattr(sender, "username", None) if sender else None
        display_name = None
        if sender is not None:
            display_name = " ".join(
                part
                for part in [
                    getattr(sender, "first_name", None),
                    getattr(sender, "last_name", None),
                    getattr(sender, "title", None),
                ]
                if part
            ) or None
        media_type, placeholder = self._describe_media(message)
        text = getattr(message, "message", "") or ""
        if not text.strip() and placeholder:
            text = placeholder
        priority = 10
        if peer_type == "user" and not self._is_allowed_private(sender_id):
            priority = 20
        result = self.store.enqueue_message(
            peer_id=peer_id,
            telegram_message_id=int(message.id),
            text=text,
            peer_type=peer_type,
            username=username,
            display_name=display_name,
            sender_id=int(sender_id),
            reply_to_message_id=getattr(message, "reply_to_msg_id", None),
            media_type=media_type,
            priority=priority,
        )
        # Typing was already stopped on arrival (see above); make sure the
        # read receipt has landed before _start_typing below, so the order
        # seen by the sender is always read -> typing, never the reverse.
        if not marked_read:
            await self._stop_typing(peer_id)
            marked_read = await self._mark_read(message, peer_id)
        result["marked_read"] = marked_read
        # Direct owner prompting: /prompt, /ingat, /catatan or /note from the
        # owner account is stored as a standing behavioral instruction for
        # future conversations, not treated as ordinary chat.
        text = (getattr(message, "message", "") or "").strip()
        lowered = text.lower()
        for prefix in ("/prompt", "/ingat", "/catatan", "/note"):
            if lowered.startswith(prefix) and self.store.is_owner(sender_id):
                instruction = text[len(prefix):].strip(" :")
                if instruction:
                    saved = self.store.add_owner_instruction(
                        peer_id, instruction, int(message.id)
                    )
                    result["owner_instruction"] = saved["instruction"]
                    return result
                break
        if result.get("created"):
            self._start_typing(peer_id)
        return result

    def _cancel_typing(self, peer_id):
        task = self._typing_tasks.pop(int(peer_id), None)
        if task is not None and not task.done():
            task.cancel()
        return task

    async def _stop_typing(self, peer_id):
        """Stop any typing indicator for this peer and wait until it is gone.

        Cancelling the task alone is fire-and-forget: its chat-action
        context still has to send the cancel, and until that lands the
        other side keeps seeing 'typing'. Await the task, then send an
        explicit cancel action as a belt-and-braces clear.
        """
        task = self._cancel_typing(peer_id)
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)
            if self.client is not None and hasattr(self.client, "action"):
                try:
                    cancel = self.client.action(int(peer_id), "cancel")
                    if asyncio.iscoroutine(cancel):
                        await cancel
                except Exception:
                    pass

    async def _mark_read(self, message, peer_id):
        """Mark the incoming message read, with fallbacks.

        ``message.mark_read()`` goes first: it resolves the chat from the
        message itself. ``send_read_acknowledge`` with a bare integer peer
        id can fail when that entity is not in Telethon's cache, and the
        old code swallowed that failure with no fallback -- so no read
        receipt was sent at all and typing appeared before the message
        ever showed as read.
        """
        # The read receipt the sender sees and the cleared unread badge
        # on this account are the same ReadHistory action, performed by
        # this (recipient) account -- there is no sender-side variant.
        # Run both paths (idempotent) instead of stopping at the first:
        # owner observed the inbox here clearing while his own side did
        # not show the message as read, and a single silently-swallowed
        # failure left no trace. Record the outcome either way.
        succeeded = []
        failed = []
        mark_read = getattr(message, "mark_read", None)
        if mark_read is not None:
            try:
                await mark_read()
                succeeded.append("mark_read")
            except Exception as exc:
                failed.append(f"mark_read:{type(exc).__name__}")
        if self.client is not None and hasattr(
            self.client, "send_read_acknowledge"
        ):
            try:
                await self.client.send_read_acknowledge(
                    int(peer_id), max_id=int(message.id)
                )
                succeeded.append("send_read_acknowledge")
            except Exception as exc:
                failed.append(f"send_read_acknowledge:{type(exc).__name__}")
        try:
            self.store.record_audit(
                "userbot",
                "mark_read",
                f"peer={int(peer_id)} message={int(message.id)} "
                f"ok={','.join(succeeded) or '-'} "
                f"failed={','.join(failed) or '-'}",
            )
        except Exception:
            pass
        return bool(succeeded)

    def _start_typing(self, peer_id):
        # Typing indicator removed at owner request (2026-12-11): it
        # made the account look online/typing for a long time. Config
        # key "typing_enabled" can re-enable it live via bridge admin.
        if not self.store.active_config().get("typing_enabled", False):
            return
        """Show 'typing' while Muse composes, one task per peer."""
        if self.client is None or not hasattr(self.client, "action"):
            return None
        peer_id = int(peer_id)
        existing = self._typing_tasks.get(peer_id)
        if existing is not None and not existing.done():
            return existing
        try:
            task = asyncio.get_running_loop().create_task(
                self._typing_until_idle(peer_id)
            )
        except RuntimeError:
            return None
        self._typing_tasks[peer_id] = task
        task.add_done_callback(
            lambda done, peer=peer_id: self._typing_tasks.pop(peer, None)
            if self._typing_tasks.get(peer) is done
            else None
        )
        return task

    async def _typing_until_idle(self, peer_id):
        try:
            await asyncio.sleep(self.typing_delay_seconds)
            deadline = time.monotonic() + self.typing_max_seconds
            while (
                not self._stopping
                and time.monotonic() < deadline
                and not self.store.emergency_stop()
                and self.store.has_active_job(peer_id)
            ):
                async with self.client.action(peer_id, "typing"):
                    while (
                        not self._stopping
                        and time.monotonic() < deadline
                        and not self.store.emergency_stop()
                        and self.store.has_active_job(peer_id)
                    ):
                        await asyncio.sleep(self.typing_poll_seconds)
        except asyncio.CancelledError:
            raise
        except Exception:
            # Typing is cosmetic; never let it break message handling.
            pass

    async def scan_dialogs_once(self):
        """Run an owner-requested dialog scan, if one is pending.

        Uses this daemon's already-authorized client; no second session is
        opened. Only groups/channels are stored by name; private chats are
        counted only.
        """
        scan = self.store.dialog_scan()
        if scan.get("status") != "pending":
            return {"ok": True, "skipped": scan.get("status")}
        try:
            counts = {"user": 0, "bot": 0, "group": 0, "channel": 0}
            dialogs = []
            async for dialog in self.client.iter_dialogs():
                entity = getattr(dialog, "entity", None)
                if getattr(dialog, "is_group", False):
                    peer_type = "group"
                elif getattr(dialog, "is_channel", False):
                    peer_type = "channel"
                elif entity is not None and getattr(entity, "bot", False):
                    peer_type = "bot"
                else:
                    peer_type = "user"
                counts[peer_type] += 1
                if peer_type in ("group", "channel"):
                    dialogs.append(
                        {
                            "peer_id": int(dialog.id),
                            "peer_type": peer_type,
                            "name": getattr(dialog, "name", None),
                            "username": getattr(entity, "username", None)
                            if entity is not None
                            else None,
                            "unread_count": int(
                                getattr(dialog, "unread_count", 0) or 0
                            ),
                            "archived": bool(getattr(dialog, "archived", False)),
                        }
                    )
            result = self.store.complete_dialog_scan(dialogs, counts)
            self.store.heartbeat(
                "telegram_userbot",
                "ok",
                f"dialog_scan groups={counts['group']} channels={counts['channel']}",
            )
            return {"ok": True, "counts": counts, "dialogs": dialogs, "scan": result}
        except Exception as exc:
            self.store.fail_dialog_scan(f"{type(exc).__name__}: {exc}")
            return {"ok": False, "error": type(exc).__name__}

    async def fetch_history_once(self):
        """Run an owner-requested recent-history fetch, if one is pending."""
        req = self.store.history()
        if req.get("status") != "pending":
            return {"ok": True, "skipped": req.get("status")}
        peer_id = req.get("peer_id")
        limit = max(1, min(int(req.get("limit") or 50), 100))
        try:
            messages = []
            async for message in self.client.iter_messages(peer_id, limit=limit):
                sender_name = sender_username = None
                try:
                    sender = await message.get_sender()
                except Exception:
                    sender = None
                if sender is not None:
                    sender_username = getattr(sender, "username", None)
                    sender_name = " ".join(
                        part for part in (
                            getattr(sender, "first_name", None),
                            getattr(sender, "last_name", None),
                            getattr(sender, "title", None),
                        ) if part
                    ) or None
                date = getattr(message, "date", None)
                messages.append({
                    "telegram_message_id": int(message.id),
                    "sender_id": getattr(message, "sender_id", None),
                    "sender_name": sender_name,
                    "sender_username": sender_username,
                    "text": getattr(message, "text", None) or getattr(message, "message", None) or "",
                    "out": bool(getattr(message, "out", False)),
                    "reply_to_message_id": getattr(message, "reply_to_msg_id", None),
                    "date": date.isoformat() if date is not None else None,
                })
            messages.reverse()  # oldest first, natural reading order
            result = self.store.complete_history(messages)
            return {"ok": True, "count": len(messages), "history": result}
        except Exception as exc:
            self.store.fail_history(f"{type(exc).__name__}: {exc}")
            return {"ok": False, "error": type(exc).__name__}

    async def reconcile_missed_once(self, limit_per_chat=50, max_age_hours=24):
        """Scan recent history for missed private/group mention/reply jobs.

        Dedup is structural: inbox_jobs and conversation_messages are unique
        on (peer_id, telegram_message_id), so re-scanning a message that was
        already handled creates no second job and no double reply.
        """
        if self.client is None or not hasattr(self.client, "iter_messages"):
            return {"ok": True, "skipped": "no_client"}
        cutoff = datetime.now(timezone.utc) - timedelta(hours=max_age_hours)
        # (chat_id, is_private, is_group, message_limit)
        chats = [
            (pid, True, False, limit_per_chat)
            for pid in self.store.userbot_allowlist()
        ]
        chats += [
            (gid, False, True, limit_per_chat)
            for gid in self.store.enabled_group_ids()
        ]
        # Also catch private greetings that arrived while private intake
        # was allowlist-only (e.g. a sticker "hi" that was never queued):
        # private dialogs whose latest incoming message is unread, or is a
        # sticker. Only the newest few messages are scanned so stale chats
        # are not replayed wholesale; dedup prevents double replies.
        if hasattr(self.client, "iter_dialogs"):
            known = {chat_id for chat_id, *_ in chats}
            try:
                async for dialog in self.client.iter_dialogs():
                    if len(chats) >= 40:
                        break
                    if getattr(dialog, "is_group", False) or getattr(
                        dialog, "is_channel", False
                    ):
                        continue
                    entity = getattr(dialog, "entity", None)
                    if entity is not None and getattr(entity, "bot", False):
                        continue
                    dialog_id = int(dialog.id)
                    if dialog_id in known:
                        continue
                    if self.me is not None and dialog_id == int(self.me.id):
                        continue
                    last = getattr(dialog, "message", None)
                    if last is None or getattr(last, "out", False):
                        continue
                    unread = int(getattr(dialog, "unread_count", 0) or 0)
                    if unread <= 0 and getattr(last, "sticker", None) is None:
                        continue
                    limit = max(1, min(unread or 1, 10))
                    chats.append((dialog_id, True, False, limit))
                    known.add(dialog_id)
            except Exception:
                pass
        created = scanned = 0
        for chat_id, is_private, is_group, chat_limit in chats:
            try:
                async for message in self.client.iter_messages(
                    chat_id, limit=chat_limit
                ):
                    scanned += 1
                    if getattr(message, "out", False):
                        continue
                    date = getattr(message, "date", None)
                    if date is not None and date < cutoff:
                        continue
                    sender_id = getattr(message, "sender_id", None)
                    if sender_id is None:
                        continue
                    if self.me is not None and int(sender_id) == int(self.me.id):
                        continue
                    client = self.client

                    async def get_sender(msg=message):
                        try:
                            return await msg.get_sender()
                        except Exception:
                            return None

                    async def get_reply_message(msg=message):
                        reply_id = getattr(msg, "reply_to_msg_id", None)
                        if not reply_id:
                            return None
                        try:
                            return await client.get_messages(chat_id, ids=reply_id)
                        except Exception:
                            return None

                    event = SimpleNamespace(
                        message=message,
                        sender_id=int(sender_id),
                        chat_id=int(chat_id),
                        is_private=is_private,
                        is_group=is_group,
                        get_sender=get_sender,
                        get_reply_message=get_reply_message,
                    )
                    result = await self.handle_event(event)
                    if result.get("created"):
                        created += 1
            except Exception:
                continue
        return {"ok": True, "scanned": scanned, "created": created}

    async def recover_stuck_outbox_once(self, older_than_seconds=120):
        """Never let a recipient be silently skipped.

        Rows stuck in 'sending' (daemon died mid-send) or 'uncertain'
        (connection error) are checked against the real chat history:
        if the message is already there, mark it sent; if the history
        loads fine and it is not there, requeue it for resend. If the
        history cannot be loaded, leave the row for the next pass
        rather than risk a duplicate.
        """
        recovered = []
        for action in self.store.stuck_outbox(older_than_seconds):
            peer_id = int(action["peer_id"])
            payload = action["payload"]
            try:
                history = await self.client.get_messages(peer_id, limit=30)
            except Exception:
                continue
            found_id = None
            for msg in history or []:
                if not getattr(msg, "out", False):
                    continue
                msg_date = getattr(msg, "date", None)
                if msg_date is not None:
                    try:
                        if msg_date.timestamp() < action["created_at"] - 300:
                            continue
                    except Exception:
                        pass
                text = getattr(msg, "message", None) or ""
                if action["action_type"] == "send_message":
                    if text == (payload.get("text") or ""):
                        found_id = int(msg.id)
                        break
                elif action["action_type"] in ("send_timed_photo", "send_file"):
                    if getattr(msg, "media", None) and text == (
                        payload.get("caption") or ""
                    ):
                        found_id = int(msg.id)
                        break
                else:
                    # delete_message etc.: nothing to verify or resend safely.
                    found_id = -1
                    break
            if found_id and found_id > 0:
                if action["status"] == "sending":
                    result = self.store.complete_outbox(
                        action["outbox_id"], found_id, detail="recovered_in_history"
                    )
                else:
                    result = self.store.reconcile_outbox(
                        action["outbox_id"], sent=True,
                        telegram_message_id=found_id,
                    )
                recovered.append({**result, "recovery": "already_sent"})
            elif found_id == -1:
                recovered.append(
                    {**self.store.requeue_outbox(action["outbox_id"],
                                                  "stuck_non_message_requeue"),
                     "recovery": "requeued"}
                )
            elif action["attempts"] >= 5:
                # Keep trying is pointless; surface it instead of looping.
                self.store.fail_outbox(action["outbox_id"],
                                       "stuck_recovery_exhausted", retry=False)
                try:
                    self.store.notify_owner(
                        f"ada balasan yang gagal terkirim terus ke peer {peer_id} "
                        f"(outbox {action['outbox_id']}), tolong dicek manual ya"
                    )
                except Exception:
                    pass
                recovered.append({"outbox_id": action["outbox_id"],
                                  "recovery": "exhausted_notified"})
            else:
                recovered.append(
                    {**self.store.requeue_outbox(action["outbox_id"],
                                                  "stuck_not_in_history"),
                     "recovery": "requeued"}
                )
        if recovered:
            self.store.heartbeat(
                "telegram_userbot", "ok",
                f"recovered_stuck_outbox={len(recovered)}",
            )
        return {"ok": True, "recovered": recovered}

    async def execute_outbox_once(self, limit=5):
        claimed = self.store.claim_outbox(limit=limit, allowed_actions=("send_message", "send_file", "send_timed_photo", "delete_message"))
        if claimed.get("blocked"):
            return claimed
        results = []
        for action in claimed["actions"]:
            peer_id = int(action["peer_id"])
            payload = action["payload"]
            allowed = (
                self._is_allowed_private(peer_id)
                or self.store.group_enabled(peer_id)
                or self.store.private_peer_initiated(peer_id)
                or (
                    action["action_type"] == "send_message"
                    and self.store.journal_channel_enabled(peer_id)
                )
            )
            if not allowed:
                results.append(
                    self.store.fail_outbox(
                        action["outbox_id"], "peer_not_allowlisted", retry=False
                    )
                )
                continue
            try:
                try:
                    async with self.client.action(peer_id, "typing"):
                        await asyncio.sleep(0.6)
                except Exception:
                    pass
                if action["action_type"] == "delete_message":
                    await self.client.delete_messages(
                        int(payload.get("target_peer_id", peer_id)),
                        [int(payload["telegram_message_id"])],
                        revoke=True,
                    )
                    sent = SimpleNamespace(id=int(payload["telegram_message_id"]))
                elif action["action_type"] == "send_timed_photo":
                    photo_path = self.store.photo_path(payload.get("photo_id"))
                    if not photo_path:
                        raise FileNotFoundError("photo_not_found")
                    from pathlib import Path as _P
                    path = _P(photo_path)
                    if not path.is_absolute():
                        path = _P(__file__).resolve().parents[2] / path
                    sent = await self.client.send_file(
                        peer_id,
                        str(path),
                        caption=payload.get("caption") or None,
                        reply_to=payload.get("reply_to_message_id"),
                        ttl=10,
                    )
                elif action["action_type"] == "send_file":
                    if not self.store.is_owner(peer_id):
                        raise PermissionError("send_file_owner_only")
                    sent = await self.client.send_file(
                        peer_id,
                        payload.get("file_path", ""),
                        caption=payload.get("caption") or None,
                        reply_to=payload.get("reply_to_message_id"),
                    )
                else:
                    sent = await self.client.send_message(
                        peer_id,
                        payload.get("text", ""),
                        reply_to=payload.get("reply_to_message_id"),
                    )
                results.append(
                    self.store.complete_outbox(action["outbox_id"], int(sent.id))
                )
            except Exception as exc:
                name = type(exc).__name__
                if name == "FloodWaitError":
                    wait = int(getattr(exc, "seconds", 30))
                    results.append(
                        self.store.fail_outbox(
                            action["outbox_id"], f"FloodWait {wait}s", retry=True
                        )
                    )
                    await asyncio.sleep(min(wait, 120))
                elif name in {"ConnectionError", "TimeoutError", "OSError"}:
                    results.append(
                        self.store.fail_outbox(
                            action["outbox_id"], name, uncertain=True
                        )
                    )
                else:
                    # Retry transient-looking failures a few times instead
                    # of dropping the reply on the first error; the stuck
                    # recovery pass + owner notification cover the rest.
                    results.append(
                        self.store.fail_outbox(
                            action["outbox_id"], name,
                            retry=int(action.get("attempts", 1)) < 3,
                        )
                    )
        return {"ok": True, "blocked": False, "results": results}

    async def run(self):
        from telethon import events

        heartbeat_task = asyncio.get_running_loop().create_task(
            self._heartbeat_loop()
        )
        last_reconcile = 0
        last_offline = 0
        last_stuck_recovery = 0
        try:
            while not self._stopping:
                try:
                    await self.connect_with_retry()
                    # Refresh the known group/channel list on every
                    # (re)connect so the brain can always resolve
                    # "kirim ke grup X" without an owner-triggered scan.
                    try:
                        self.store.request_dialog_scan(actor="daemon_startup")
                    except Exception:
                        pass

                    @self.client.on(events.NewMessage(incoming=True))
                    async def _on_message(event):
                        try:
                            await self.handle_event(event)
                        except Exception as exc:
                            self.store.heartbeat(
                                "telegram_userbot",
                                "error",
                                f"handle_event {type(exc).__name__}",
                            )

                    while not self._stopping:
                        if self.client is not None and hasattr(
                            self.client, "is_connected"
                        ):
                            try:
                                connected = self.client.is_connected()
                            except Exception:
                                connected = True
                            if not connected:
                                raise ConnectionError("telegram_disconnected")
                        now = time.time()
                        if now - last_offline >= 60:
                            await self._set_offline()
                            last_offline = now
                        if now - last_stuck_recovery >= 60:
                            # Rescue replies stuck in sending/uncertain
                            # so nobody is silently skipped.
                            try:
                                await self.recover_stuck_outbox_once()
                            except Exception:
                                pass
                            last_stuck_recovery = now
                        if now - last_reconcile >= 300:
                            # Catch missed chats/mentions/replies (and
                            # once at startup); dedup prevents doubles.
                            try:
                                await self.reconcile_missed_once()
                            except Exception:
                                pass
                            last_reconcile = now
                        try:
                            await self.scan_dialogs_once()
                            await self.fetch_history_once()
                            await self.execute_outbox_once()
                        except (ConnectionError, TimeoutError, OSError):
                            raise
                        except Exception as exc:
                            try:
                                self.store.heartbeat(
                                    "telegram_userbot",
                                    "error",
                                    f"loop {type(exc).__name__}",
                                )
                            except Exception:
                                pass
                        await asyncio.sleep(2)
                except (ConnectionError, TimeoutError, OSError):
                    # Reconnect in-process rather than exiting and
                    # waiting for the watchdog to resurrect us.
                    if self.client is not None and not self._client_injected:
                        try:
                            await self.client.disconnect()
                        except Exception:
                            pass
                        self.client = None
                    await asyncio.sleep(self.connect_retry_initial_seconds)
        finally:
            heartbeat_task.cancel()

    async def check(self):
        me = await self.connect()
        result = {
            "ok": True,
            "authorized": True,
            "account_id": int(me.id),
            "username": getattr(me, "username", None),
            "allowlist": sorted(self.store.userbot_allowlist()),
            "emergency_stop": self.store.emergency_stop(),
        }
        await self.client.disconnect()
        return result


def _single_instance_lock(db_path):
    """Exit quietly if another instance already holds the lock.

    Overlapping restarts locked the Telethon session DB and killed the
    daemon repeatedly; a flock makes duplicate starts harmless no-ops.
    """
    lock_path = Path(db_path).parent / "userbot.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(lock_path, "w")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return None
    return handle


def main(argv=None):
    parser = argparse.ArgumentParser(prog="muse-userbot")
    parser.add_argument(
        "--db",
        default=os.environ.get("MUSE_TELEGRAM_DB", "data/muse.sqlite3"),
    )
    parser.add_argument("--check", action="store_true", help="Connect, verify session, exit")
    args = parser.parse_args(argv)
    if not args.check:
        lock = _single_instance_lock(args.db)
        if lock is None:
            print("userbot already running; exiting duplicate")
            return 0
    daemon = UserbotDaemon(args.db, data_dir=Path(args.db).parent)
    if args.check:
        print(json.dumps(asyncio.run(daemon.check()), indent=2))
        return 0
    asyncio.run(daemon.run())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
