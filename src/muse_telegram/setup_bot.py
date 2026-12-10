"""Telegram Bot API Setup Bot for Muse.

The app logic is transport-independent so it can be tested with mock updates.
Live mode uses Bot API long polling and reads the token from the environment;
the token is never accepted through chat or written to the database/logs.
"""
import argparse
import fcntl
import hashlib
import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path

from .core import ValidationError
from .setup_service import PROFILE_FIELDS, SetupService


def _button(text, callback_data):
    return {"text": text, "callback_data": callback_data}


def _keyboard(rows):
    return {"inline_keyboard": rows}


class SetupBotApp:
    def __init__(self, service, photo_downloader=None, auth_manager=None):
        self.service = service
        self.photo_downloader = photo_downloader
        self.auth_manager = auth_manager
        # Login secrets live only in process memory during the wizard.
        self._login_wizard = {}

    @staticmethod
    def _send(chat_id, text, keyboard=None):
        payload = {"chat_id": chat_id, "text": text}
        if keyboard:
            payload["reply_markup"] = keyboard
        return {"method": "sendMessage", "payload": payload}

    @staticmethod
    def _edit(chat_id, message_id, text, keyboard=None):
        payload = {"chat_id": chat_id, "message_id": message_id, "text": text}
        if keyboard:
            payload["reply_markup"] = keyboard
        return {"method": "editMessageText", "payload": payload}

    @staticmethod
    def _answer(callback_id, text=""):
        return {
            "method": "answerCallbackQuery",
            "payload": {"callback_query_id": callback_id, "text": text},
        }

    @staticmethod
    def _delete(chat_id, message_id):
        return {
            "method": "deleteMessage",
            "payload": {"chat_id": chat_id, "message_id": message_id},
        }

    def main_menu(self):
        data = self.service.dashboard()
        text = (
            "Muse Setup\n\n"
            f"Karakter: {data['character_name']}\n"
            f"Telegram userbot: {'terhubung' if data['telegram_connected'] else 'belum terhubung'}\n"
            f"Emergency stop: {'ON' if data['emergency_stop'] else 'OFF'}\n"
            f"Queue pending: {data['by_status']['inbox'].get('pending', 0)}\n"
            f"Outbox pending: {data['by_status']['outbox'].get('pending', 0)}"
        )
        keyboard = _keyboard(
            [
                [_button("Profile", "menu:profile"), _button("Personality", "menu:personality")],
                [_button("Memory", "menu:memory"), _button("Gallery", "menu:gallery")],
                [_button("Groups", "menu:groups"), _button("Journal", "menu:journal")],
                [_button("Anonymous Chat", "menu:anon"), _button("Monitor", "menu:monitor")],
                [_button("Controls", "menu:controls"), _button("Administrators", "menu:admins")],
                [_button("Login Akun Muse", "login:start"), _button("Backup", "backup:create")],
            ]
        )
        return text, keyboard

    def _menu(self, name):
        service = self.service
        back = [_button("← Menu utama", "menu:main")]
        if name == "main":
            return self.main_menu()
        if name == "profile":
            character = service.store.character()
            lines = ["Profile karakter", ""]
            rows = []
            for key in PROFILE_FIELDS:
                lines.append(f"{key}: {character.get(key, '-')}")
                rows.append([_button(f"Edit {key}", f"profile:edit:{key}")])
            rows.append(back)
            return "\n".join(lines), _keyboard(rows)
        if name == "personality":
            cfg = service.store.active_config()
            text = (
                "Personality\n\n"
                f"Bahasa: {cfg.get('language')}\n"
                f"Disclosure: {cfg.get('identity_disclosure')}\n\n"
                f"Prompt:\n{cfg.get('personality_prompt')}"
            )
            return text, _keyboard(
                [
                    [_button("Edit prompt", "personality:edit:prompt")],
                    [_button("Upload personality .md", "personality:upload_md")],
                    [_button("Edit bahasa", "personality:edit:language")],
                    [_button("Edit disclosure", "personality:edit:disclosure")],
                    back,
                ]
            )
        if name == "memory":
            peers = service.memory_overview()
            if not peers:
                return "Memory Manager\n\nBelum ada peer/memori.", _keyboard([back])
            lines = ["Memory Manager", ""]
            rows = []
            for peer in peers:
                label = peer.get("display_name") or peer.get("username") or str(peer["peer_id"])
                lines.append(
                    f"{label} ({peer['peer_id']}): {peer['message_count']} pesan, "
                    f"{peer['episodic_count']} episodic"
                )
                rows.append(
                    [_button(f"Hapus memori {label}", f"memory:delete:{peer['peer_id']}")]
                )
            rows.append(back)
            return "\n".join(lines), _keyboard(rows)
        if name == "gallery":
            photos = service.gallery()
            lines = ["Photo Gallery", f"Foto aktif: {len(photos)}"]
            rows = [[_button("Upload foto", "gallery:add")]]
            for photo in photos[:20]:
                lines.append(f"#{photo['id']} [{photo['category']}] {photo['description']}")
                rows.append([_button(f"Hapus foto #{photo['id']}", f"gallery:delete:{photo['id']}")])
            rows.append(back)
            return "\n".join(lines), _keyboard(rows)
        if name == "groups":
            groups = service.groups()
            if not groups:
                return (
                    "Group Settings\n\nBelum ada grup yang dikenal. Grup baru nonaktif secara default.",
                    _keyboard([back]),
                )
            lines = ["Group Settings", ""]
            rows = []
            for group in groups:
                label = group.get("display_name") or group.get("username") or str(group["peer_id"])
                state = "ON" if group["enabled"] else "OFF"
                lines.append(f"{label}: {state}, mode {group['mode']}")
                rows.append([_button(f"Toggle {label}", f"group:toggle:{group['peer_id']}")])
            rows.append(back)
            return "\n".join(lines), _keyboard(rows)
        if name == "journal":
            journal = service.store.active_config().get("journal", {})
            text = (
                "Journal Settings\n\n"
                f"Aktif: {'ya' if journal.get('enabled') else 'tidak'}\n"
                f"Channel: {journal.get('channel_id') or 'belum diatur'}\n"
                f"Jadwal: {journal.get('schedule', '21:00')}"
            )
            return text, _keyboard(
                [
                    [_button("Toggle journal", "journal:toggle")],
                    [_button("Edit channel ID", "journal:edit:channel_id")],
                    [_button("Edit jadwal", "journal:edit:schedule")],
                    back,
                ]
            )
        if name == "anon":
            return (
                "Anonymous Chat\n\nStatus: NONAKTIF.\n"
                "Modul ini dikunci pada versi awal sampai aturan layanan dan "
                "transparansi identitas AI dapat dipastikan.",
                _keyboard([back]),
            )
        if name == "monitor":
            data = service.dashboard()
            text = (
                "System Monitor\n\n"
                f"Telegram connected: {data['telegram_connected']}\n"
                f"Emergency stop: {data['emergency_stop']}\n"
                f"Inbox: {data['by_status']['inbox']}\n"
                f"Outbox: {data['by_status']['outbox']}\n"
                f"Counts: {data['counts']}\n"
                f"Heartbeats: {data['heartbeats']}"
            )
            return text, _keyboard([[_button("Refresh", "menu:monitor")], back])
        if name == "controls":
            data = service.dashboard()
            return (
                "System Controls\n\n"
                f"Emergency stop: {'ON' if data['emergency_stop'] else 'OFF'}",
                _keyboard(
                    [
                        [_button("Emergency Stop ON", "controls:emergency_on")],
                        [_button("Emergency Stop OFF / Resume", "controls:emergency_off")],
                        [_button("Enable system", "controls:enable")],
                        [_button("Disable system", "controls:disable")],
                        back,
                    ]
                ),
            )
        if name == "admins":
            admins = service.admins()
            lines = ["Administrators", ""]
            rows = [[_button("Tambah admin", "admin:add")]]
            for admin in admins:
                state = "aktif" if admin["enabled"] else "nonaktif"
                lines.append(f"{admin['telegram_user_id']}: {admin['role']} ({state})")
                if admin["enabled"]:
                    rows.append(
                        [
                            _button(
                                f"Hapus {admin['telegram_user_id']}",
                                f"admin:remove:{admin['telegram_user_id']}",
                            )
                        ]
                    )
            rows.append(back)
            return "\n".join(lines), _keyboard(rows)
        raise ValidationError("unknown_menu")

    def _confirm(self, text, confirm_data):
        return text, _keyboard(
            [
                [_button("Ya, lanjutkan", confirm_data)],
                [_button("Batal", "menu:main")],
            ]
        )

    def handle_update(self, update):
        if "callback_query" in update:
            return self._handle_callback(update["callback_query"])
        if "message" in update:
            return self._handle_message(update["message"])
        return []

    def _authorized(self, user_id, chat_id):
        if self.service.admin_count() == 0:
            return [self._send(chat_id, "Setup Bot belum dikonfigurasi: owner belum diatur.")]
        if not self.service.is_admin(user_id):
            return [self._send(chat_id, "Akses ditolak.")]
        return None

    def _start_login(self, user_id, chat_id):
        if not self.auth_manager:
            return [self._send(chat_id, "Login MTProto belum tersedia pada proses ini.")]
        status = self.auth_manager.account_status()
        if status["session_exists"] and status["account"]:
            account = status["account"]
            username = account.get("username")
            label = f"@{username}" if username else str(account.get("id"))
            return [
                self._send(
                    chat_id,
                    f"Akun Muse sudah login sebagai {label}. "
                    "Kirim /login_muse lagi hanya bila ingin mengganti session.",
                )
            ]
        self._login_wizard[user_id] = {}
        self.service.set_session(user_id, "awaiting_login_api_id", {})
        return [
            self._send(
                chat_id,
                "Login akun Muse via MTProto dimulai.\n\n"
                "Kirim API ID dari my.telegram.org. "
                "Pesan credential akan langsung saya hapus. "
                "Batalkan kapan saja dengan /cancel_login.",
            )
        ]

    def _handle_login_input(self, user_id, chat_id, message_id, state, text):
        delete = self._delete(chat_id, message_id)
        wizard = self._login_wizard.setdefault(user_id, {})
        try:
            if state == "awaiting_login_api_id":
                if not text.isdigit():
                    return [delete, self._send(chat_id, "API ID harus berupa angka. Coba lagi.")]
                wizard["api_id"] = int(text)
                self.service.set_session(user_id, "awaiting_login_api_hash", {})
                return [delete, self._send(chat_id, "API ID diterima. Sekarang kirim API Hash.")]
            if state == "awaiting_login_api_hash":
                if len(text) < 16:
                    return [delete, self._send(chat_id, "API Hash tampak tidak valid. Coba lagi.")]
                wizard["api_hash"] = text
                self.service.set_session(user_id, "awaiting_login_phone", {})
                return [
                    delete,
                    self._send(
                        chat_id,
                        "API Hash diterima. Kirim nomor telepon akun Muse "
                        "dalam format internasional, contoh +62812xxxxxxx.",
                    ),
                ]
            if state == "awaiting_login_phone":
                result = self.auth_manager.start(
                    user_id, wizard["api_id"], wizard["api_hash"], text
                )
                wizard.clear()
                if result["status"] == "already_authorized":
                    self.service.clear_session(user_id)
                    account = result["account"]
                    label = f"@{account['username']}" if account.get("username") else account.get("id")
                    return [delete, self._send(chat_id, f"Session sudah aktif. Login terverifikasi sebagai {label}.")]
                self.service.set_session(user_id, "awaiting_login_otp", {})
                return [
                    delete,
                    self._send(
                        chat_id,
                        "Kode login sudah dikirim Telegram ke akun Muse. "
                        "Kirim OTP-nya di sini. Pesan OTP akan langsung dihapus.",
                    ),
                ]
            if state == "awaiting_login_otp":
                result = self.auth_manager.verify_code(user_id, text)
                if result["status"] == "password_needed":
                    self.service.set_session(user_id, "awaiting_login_2fa", {})
                    return [
                        delete,
                        self._send(chat_id, "OTP diterima. Akun memakai 2FA, kirim password 2FA-nya."),
                    ]
                self.service.clear_session(user_id)
                account = result["account"]
                label = f"@{account['username']}" if account.get("username") else account.get("id")
                menu_text, keyboard = self.main_menu()
                return [
                    delete,
                    self._send(chat_id, f"Login akun Muse berhasil sebagai {label}. Session tersimpan aman."),
                    self._send(chat_id, menu_text, keyboard),
                ]
            if state == "awaiting_login_2fa":
                result = self.auth_manager.verify_password(user_id, text)
                self.service.clear_session(user_id)
                account = result["account"]
                label = f"@{account['username']}" if account.get("username") else account.get("id")
                menu_text, keyboard = self.main_menu()
                return [
                    delete,
                    self._send(chat_id, f"Login akun Muse berhasil sebagai {label}. Session tersimpan aman."),
                    self._send(chat_id, menu_text, keyboard),
                ]
        except ValidationError as exc:
            return [delete, self._send(chat_id, f"Input login tidak valid: {exc}. Coba lagi atau /cancel_login.")]
        except Exception as exc:
            # Never echo credential-bearing input. Telethon error class names
            # are enough for the owner to act on.
            return [
                delete,
                self._send(
                    chat_id,
                    f"Login gagal ({type(exc).__name__}). Periksa data lalu coba lagi, "
                    "atau kirim /cancel_login.",
                ),
            ]
        return [delete, self._send(chat_id, "Status login tidak dikenal. Kirim /cancel_login lalu /login_muse.")]

    def _handle_message(self, message):
        user_id = message.get("from", {}).get("id")
        chat_id = message.get("chat", {}).get("id")
        denied = self._authorized(user_id, chat_id)
        if denied:
            return denied
        session = self.service.get_session(user_id)
        state = session["state"]
        payload = session["payload"]
        text = (message.get("text") or "").strip()
        message_id = message.get("message_id")

        if text in {"/login_muse", "/login"}:
            return self._start_login(user_id, chat_id)
        if text == "/cancel_login":
            self._login_wizard.pop(user_id, None)
            self.service.clear_session(user_id)
            if self.auth_manager:
                try:
                    self.auth_manager.cancel(user_id)
                except Exception:
                    pass
            return [self._send(chat_id, "Login akun Muse dibatalkan.")]
        if state.startswith("awaiting_login_"):
            return self._handle_login_input(user_id, chat_id, message_id, state, text)

        try:
            if state == "awaiting_profile":
                result = self.service.update_profile_field(user_id, payload["key"], text)
                self.service.clear_session(user_id)
                menu_text, keyboard = self._menu("profile")
                return [
                    self._send(chat_id, f"Profile {result['key']} diperbarui."),
                    self._send(chat_id, menu_text, keyboard),
                ]
            if state == "awaiting_personality_md":
                document = message.get("document") or {}
                file_name = (document.get("file_name") or "").lower()
                if not document.get("file_id") or not file_name.endswith((".md", ".markdown")):
                    return [self._send(chat_id, "Kirim file personality berformat .md sebagai dokumen.")]
                if int(document.get("file_size") or 0) > 65536:
                    return [self._send(chat_id, "File .md terlalu besar. Maksimum 64 KB.")]
                if not self.photo_downloader:
                    self.service.clear_session(user_id)
                    return [self._send(chat_id, "Downloader file belum tersedia pada mode ini.")]
                downloaded = self.photo_downloader(document["file_id"])
                if isinstance(downloaded, (bytes, bytearray)):
                    if len(downloaded) > 65536:
                        return [self._send(chat_id, "File .md terlalu besar. Maksimum 64 KB.")]
                    try:
                        content = bytes(downloaded).decode("utf-8").strip()
                    except UnicodeDecodeError:
                        return [self._send(chat_id, "File .md harus berupa teks UTF-8.")]
                else:
                    content = Path(downloaded).read_text(encoding="utf-8").strip()
                if not content:
                    return [self._send(chat_id, "File .md kosong.")]
                self.service.update_personality(user_id, "prompt", content)
                self.service.clear_session(user_id)
                menu_text, keyboard = self._menu("personality")
                return [
                    self._send(chat_id, f"Personality diperbarui dari {document.get('file_name')} ({len(content)} karakter)."),
                    self._send(chat_id, menu_text, keyboard),
                ]
            if state == "awaiting_personality":
                self.service.update_personality(user_id, payload["field"], text)
                self.service.clear_session(user_id)
                menu_text, keyboard = self._menu("personality")
                return [self._send(chat_id, "Personality diperbarui."), self._send(chat_id, menu_text, keyboard)]
            if state == "awaiting_journal":
                self.service.update_journal(user_id, payload["field"], text)
                self.service.clear_session(user_id)
                menu_text, keyboard = self._menu("journal")
                return [self._send(chat_id, "Journal diperbarui."), self._send(chat_id, menu_text, keyboard)]
            if state == "awaiting_admin_id":
                if not text.lstrip("-").isdigit():
                    raise ValidationError("admin_id_must_be_numeric")
                self.service.add_admin(user_id, int(text))
                self.service.clear_session(user_id)
                menu_text, keyboard = self._menu("admins")
                return [self._send(chat_id, "Administrator ditambahkan."), self._send(chat_id, menu_text, keyboard)]
            if state == "awaiting_gallery_photo":
                photos = message.get("photo") or []
                if not photos:
                    return [self._send(chat_id, "Kirim foto sebagai photo, bukan file/dokumen.")]
                largest = max(photos, key=lambda item: item.get("file_size", 0))
                self.service.set_session(
                    user_id,
                    "awaiting_gallery_category",
                    {"file_id": largest["file_id"], "caption": message.get("caption", "")},
                )
                return [
                    self._send(
                        chat_id,
                        "Foto diterima. Balas kategori: selfie_character, food, daily, object, place, atau other.",
                    )
                ]
            if state == "awaiting_gallery_category":
                category = text.lower()
                if category not in {"selfie_character", "food", "daily", "object", "place", "other"}:
                    return [self._send(chat_id, "Kategori tidak dikenal. Coba lagi.")]
                if not self.photo_downloader:
                    self.service.clear_session(user_id)
                    return [self._send(chat_id, "Downloader foto belum tersedia pada mode ini.")]
                downloaded = self.photo_downloader(payload["file_id"])
                gallery_dir = self.service.data_dir / "gallery"
                gallery_dir.mkdir(parents=True, exist_ok=True)
                if isinstance(downloaded, (bytes, bytearray)):
                    digest = hashlib.sha256(downloaded).hexdigest()
                    path = gallery_dir / f"{digest}.jpg"
                    path.write_bytes(downloaded)
                else:
                    path = Path(downloaded)
                result = self.service.store.add_photo(
                    path,
                    category,
                    description=payload.get("caption", ""),
                    source="setup_bot_upload",
                )
                self.service.clear_session(user_id)
                menu_text, keyboard = self._menu("gallery")
                return [
                    self._send(chat_id, f"Foto #{result['photo_id']} ditambahkan."),
                    self._send(chat_id, menu_text, keyboard),
                ]
        except ValidationError as exc:
            return [self._send(chat_id, f"Input tidak valid: {exc}")]

        if text in {"/start", "/menu", "/status"} or not state:
            menu_text, keyboard = self.main_menu()
            return [self._send(chat_id, menu_text, keyboard)]
        return [self._send(chat_id, "Perintah tidak dikenal. Gunakan /menu.")]

    def _handle_callback(self, callback):
        user_id = callback.get("from", {}).get("id")
        message = callback.get("message", {})
        chat_id = message.get("chat", {}).get("id")
        message_id = message.get("message_id")
        callback_id = callback.get("id")
        data = callback.get("data", "")
        denied = self._authorized(user_id, chat_id)
        if denied:
            return [self._answer(callback_id, "Akses ditolak.")] + denied

        try:
            if data == "login:start":
                return [self._answer(callback_id)] + self._start_login(user_id, chat_id)
            if data.startswith("menu:"):
                text, keyboard = self._menu(data.split(":", 1)[1])
                return [self._answer(callback_id), self._edit(chat_id, message_id, text, keyboard)]
            if data.startswith("profile:edit:"):
                key = data.rsplit(":", 1)[1]
                if key not in PROFILE_FIELDS:
                    raise ValidationError("profile_field_not_allowed")
                self.service.set_session(user_id, "awaiting_profile", {"key": key})
                return [
                    self._answer(callback_id),
                    self._send(chat_id, f"Kirim nilai baru untuk {key}."),
                ]
            if data == "personality:upload_md":
                self.service.set_session(user_id, "awaiting_personality_md", {})
                return [
                    self._answer(callback_id),
                    self._send(chat_id, "Kirim file personality .md sebagai dokumen. Maksimum 64 KB, teks UTF-8. Isi file akan menggantikan personality prompt saat ini."),
                ]
            if data.startswith("personality:edit:"):
                field = data.rsplit(":", 1)[1]
                self.service.set_session(user_id, "awaiting_personality", {"field": field})
                return [self._answer(callback_id), self._send(chat_id, f"Kirim nilai baru untuk {field}.")]
            if data.startswith("journal:edit:"):
                field = data.rsplit(":", 1)[1]
                self.service.set_session(user_id, "awaiting_journal", {"field": field})
                return [self._answer(callback_id), self._send(chat_id, f"Kirim nilai baru untuk {field}.")]
            if data == "journal:toggle":
                self.service.update_journal(user_id, toggle=True)
                text, keyboard = self._menu("journal")
                return [self._answer(callback_id, "Journal diubah."), self._edit(chat_id, message_id, text, keyboard)]
            if data.startswith("memory:delete:"):
                peer_id = data.rsplit(":", 1)[1]
                text, keyboard = self._confirm(
                    f"Hapus contact dan episodic memory peer {peer_id}?",
                    f"confirm:memory_delete:{peer_id}",
                )
                return [self._answer(callback_id), self._edit(chat_id, message_id, text, keyboard)]
            if data.startswith("confirm:memory_delete:"):
                peer_id = int(data.rsplit(":", 1)[1])
                self.service.delete_peer_memory(user_id, peer_id)
                text, keyboard = self._menu("memory")
                return [self._answer(callback_id, "Memori dihapus."), self._edit(chat_id, message_id, text, keyboard)]
            if data == "gallery:add":
                self.service.set_session(user_id, "awaiting_gallery_photo", {})
                return [self._answer(callback_id), self._send(chat_id, "Kirim foto yang ingin ditambahkan.")]
            if data.startswith("gallery:delete:"):
                photo_id = data.rsplit(":", 1)[1]
                text, keyboard = self._confirm(
                    f"Nonaktifkan foto #{photo_id} dari gallery?",
                    f"confirm:gallery_delete:{photo_id}",
                )
                return [self._answer(callback_id), self._edit(chat_id, message_id, text, keyboard)]
            if data.startswith("confirm:gallery_delete:"):
                photo_id = int(data.rsplit(":", 1)[1])
                self.service.delete_photo(user_id, photo_id)
                text, keyboard = self._menu("gallery")
                return [self._answer(callback_id, "Foto dinonaktifkan."), self._edit(chat_id, message_id, text, keyboard)]
            if data.startswith("group:toggle:"):
                peer_id = int(data.rsplit(":", 1)[1])
                self.service.toggle_group(user_id, peer_id)
                text, keyboard = self._menu("groups")
                return [self._answer(callback_id, "Grup diubah."), self._edit(chat_id, message_id, text, keyboard)]
            if data == "controls:emergency_on":
                text, keyboard = self._confirm(
                    "Aktifkan emergency stop? Semua pengiriman userbot akan diblokir.",
                    "confirm:emergency_on",
                )
                return [self._answer(callback_id), self._edit(chat_id, message_id, text, keyboard)]
            if data == "confirm:emergency_on":
                self.service.store.set_emergency_stop(True, actor=str(user_id))
                text, keyboard = self._menu("controls")
                return [self._answer(callback_id, "Emergency stop ON."), self._edit(chat_id, message_id, text, keyboard)]
            if data == "controls:emergency_off":
                self.service.store.set_emergency_stop(False, actor=str(user_id))
                text, keyboard = self._menu("controls")
                return [self._answer(callback_id, "Emergency stop OFF."), self._edit(chat_id, message_id, text, keyboard)]
            if data in {"controls:enable", "controls:disable"}:
                self.service.set_system_enabled(user_id, data.endswith("enable"))
                text, keyboard = self._menu("controls")
                return [self._answer(callback_id, "Status sistem diubah."), self._edit(chat_id, message_id, text, keyboard)]
            if data == "admin:add":
                self.service.set_session(user_id, "awaiting_admin_id", {})
                return [self._answer(callback_id), self._send(chat_id, "Kirim numeric Telegram user ID admin baru.")]
            if data.startswith("admin:remove:"):
                target = data.rsplit(":", 1)[1]
                text, keyboard = self._confirm(
                    f"Hapus administrator {target}?", f"confirm:admin_remove:{target}"
                )
                return [self._answer(callback_id), self._edit(chat_id, message_id, text, keyboard)]
            if data.startswith("confirm:admin_remove:"):
                target = int(data.rsplit(":", 1)[1])
                self.service.remove_admin(user_id, target)
                text, keyboard = self._menu("admins")
                return [self._answer(callback_id, "Admin dihapus."), self._edit(chat_id, message_id, text, keyboard)]
            if data == "backup:create":
                result = self.service.create_backup(user_id)
                return [
                    self._answer(callback_id, "Backup selesai."),
                    self._send(
                        chat_id,
                        "Backup database selesai.\n"
                        f"File: {result['file']}\n"
                        f"Verified: {result['verified']}\n"
                        "Catatan: backup lokal ini belum terenkripsi; jangan dibagikan.",
                    ),
                ]
        except ValidationError as exc:
            return [self._answer(callback_id, f"Tidak valid: {exc}")]
        return [self._answer(callback_id, "Aksi tidak dikenal.")]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise RuntimeError("redirect refused on authenticated Telegram request")


class BotApiTransport:
    """Minimal Telegram Bot API HTTPS transport using only the stdlib.

    Preferred live mode uses a Muse custom-connector credential surrogate:
    the real BotFather token stays in Secure Vault and is substituted only
    on approved egress to api.telegram.org. A raw token from a secure
    environment remains supported for self-hosted use.
    """

    def __init__(self, token=None, connector_name="custom.telegram-setup-bot"):
        self._token = token
        self.connector_name = connector_name
        if not token and not connector_name:
            raise ValidationError("setup_bot_credential_missing")

    def _url(self, template):
        if self._token:
            return template.replace("{}", self._token, 1)
        import sys

        sys.path.insert(0, "/opt/muse/skills/custom-connector-setup/bin")
        from dynamic_credentials import dynamic_credential_entry, ensure_allowed_url

        ensure_allowed_url(template, ["api.telegram.org"])
        entry = dynamic_credential_entry(self.connector_name)
        placement = entry.get("placement")
        if not (isinstance(placement, dict) and "url_path_segment" in placement):
            raise ValidationError("setup_bot_credential_placement_invalid")
        # Do not URL-quote the surrogate: egress substitution matches the
        # literal hsurr: value in the path. Quoting its colon caused
        # Telegram to receive an unsubstituted path and return HTTP 404.
        surrogate = str(entry["surrogate"]).strip()
        return template.replace("{}", surrogate, 1)

    def call(self, method, payload=None, timeout=35):
        url = self._url(f"https://api.telegram.org/bot{{}}/{method}")
        body = json.dumps(payload or {}).encode("utf-8")
        request = urllib.request.Request(
            url,
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        opener = urllib.request.build_opener(_NoRedirect())
        try:
            with opener.open(request, timeout=timeout) as response:
                result = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            # Do not include the URL: it contains the token or surrogate.
            raise RuntimeError(f"Telegram Bot API HTTP {exc.code} on {method}") from None
        if not result.get("ok"):
            raise RuntimeError(f"Telegram Bot API error on {method}: {result.get('description')}")
        return result.get("result")

    def download_photo(self, file_id):
        info = self.call("getFile", {"file_id": file_id})
        file_path = info["file_path"]
        url = self._url(f"https://api.telegram.org/file/bot{{}}/{file_path}")
        opener = urllib.request.build_opener(_NoRedirect())
        with opener.open(url, timeout=60) as response:
            return response.read()


def _setup_heartbeat(service):
    con = service._connect()
    try:
        con.execute(
            """
            INSERT INTO heartbeats(component,status,detail,updated_at)
            VALUES ('setup_bot','ok','polling',?)
            ON CONFLICT(component) DO UPDATE SET status='ok', detail='polling', updated_at=excluded.updated_at
            """,
            (time.time(),),
        )
        con.commit()
    finally:
        con.close()


def run_polling(app, transport, service, once=False, sleep=time.sleep):
    offset = 0
    retry_delay = 5
    while True:
        try:
            updates = transport.call(
                "getUpdates",
                {"offset": offset, "timeout": 25, "allowed_updates": ["message", "callback_query"]},
                timeout=35,
            )
            retry_delay = 5
        except Exception as exc:  # network blip / RemoteDisconnected etc.
            if once:
                raise
            print(f"setup_bot getUpdates error, retrying: {type(exc).__name__}: {exc}", flush=True)
            try:
                _setup_heartbeat(service)
            except Exception:
                pass
            sleep(retry_delay)
            retry_delay = min(retry_delay * 2, 60)
            continue
        for update in updates or []:
            offset = max(offset, int(update["update_id"]) + 1)
            try:
                actions = app.handle_update(update)
            except Exception as exc:
                print(f"setup_bot handle_update error, skipping update: {type(exc).__name__}: {exc}", flush=True)
                continue
            for action in actions:
                try:
                    transport.call(action["method"], action["payload"])
                except Exception as exc:
                    # One rejected message (e.g. HTTP 400) must not kill polling.
                    print(
                        f"setup_bot {action.get('method')} error, skipping action: "
                        f"{type(exc).__name__}: {exc}",
                        flush=True,
                    )
        _setup_heartbeat(service)
        if once:
            return {"ok": True, "updates": len(updates or []), "next_offset": offset}


def _single_instance_lock(db_path):
    """Exit quietly if another instance already holds the lock.

    Overlapping restarts locked the Telethon session DB and killed the
    daemon repeatedly; a flock makes duplicate starts harmless no-ops.
    """
    lock_path = Path(db_path).parent / "setup-bot.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(lock_path, "w")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return None
    return handle


def main(argv=None):
    parser = argparse.ArgumentParser(prog="muse-setup-bot")
    parser.add_argument("--db", default=os.environ.get("MUSE_TELEGRAM_DB", "data/muse.sqlite3"))
    parser.add_argument("--check", action="store_true", help="Validate local setup without network")
    parser.add_argument("--once", action="store_true", help="Poll once, then exit")
    args = parser.parse_args(argv)

    if not args.check and not args.once:
        lock = _single_instance_lock(args.db)
        if lock is None:
            print("setup bot already running; exiting duplicate")
            return 0
    service = SetupService(args.db)
    owner_id = os.environ.get("MUSE_OWNER_TELEGRAM_ID")
    if owner_id:
        service.bootstrap_owner(int(owner_id))
    token = os.environ.get("SETUP_BOT_TOKEN")
    connector_name = os.environ.get(
        "SETUP_BOT_CONNECTOR", "custom.telegram-setup-bot"
    )
    if args.check:
        print(
            json.dumps(
                {
                    "ok": True,
                    "admins_configured": service.admin_count(),
                    "credential_mode": "environment_token" if token else "secure_vault_connector",
                    "connector_name": None if token else connector_name,
                    "telegram_connected": service.store.status()["telegram_connected"],
                    "mode": "check_only",
                },
                indent=2,
            )
        )
        return 0
    if service.admin_count() == 0:
        print("MUSE_OWNER_TELEGRAM_ID belum diatur; Setup Bot menolak berjalan tanpa owner.")
        return 2
    transport = BotApiTransport(token=token, connector_name=connector_name)
    from .telegram_auth import TelegramAuthManager

    auth_manager = TelegramAuthManager(service)
    app = SetupBotApp(
        service,
        photo_downloader=transport.download_photo,
        auth_manager=auth_manager,
    )
    result = run_polling(app, transport, service, once=args.once)
    if args.once:
        print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
