"""MTProto login manager for the Muse Telegram user account.

Credentials are accepted only through the owner-only Setup Bot wizard.
API hash, phone, OTP, and 2FA password are never logged or stored in SQLite.
API ID/hash are kept in a chmod-600 local file because Telethon needs them
on every reconnect. The Telethon session is full account access and is kept
under data/sessions with restrictive permissions.
"""
import asyncio
import json
import os
import threading
import time
import urllib.parse
from pathlib import Path

from .core import ValidationError


class TelegramAuthManager:
    def __init__(self, service, data_dir=None, client_factory=None):
        self.service = service
        self.data_dir = Path(data_dir or service.data_dir)
        self.session_dir = self.data_dir / "sessions"
        self.session_path = self.session_dir / "muse"
        self.credentials_path = self.data_dir / "telegram_credentials.json"
        self.client_factory = client_factory
        self._pending = {}
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(
            target=self._run_loop, name="muse-telegram-auth", daemon=True
        )
        self._thread.start()

    def _run_loop(self):
        asyncio.set_event_loop(self._loop)
        self._loop.run_forever()

    def _run(self, coroutine, timeout=90):
        future = asyncio.run_coroutine_threadsafe(coroutine, self._loop)
        return future.result(timeout=timeout)

    @staticmethod
    def _proxy_from_env():
        """Return a Telethon/PySocks proxy tuple from the egress env.

        Direct MTProto TCP from this Cloud PC is reset during auth-key
        generation; outbound traffic must go through the HTTP egress proxy.
        Proxy credentials stay in the process environment and are not logged.
        """
        raw = (
            os.environ.get("HTTPS_PROXY")
            or os.environ.get("https_proxy")
            or os.environ.get("ALL_PROXY")
            or os.environ.get("all_proxy")
        )
        if not raw:
            return None
        parsed = urllib.parse.urlparse(raw)
        if not parsed.hostname or not parsed.port:
            return None
        import socks

        scheme = (parsed.scheme or "http").lower()
        if scheme in {"socks5", "socks5h"}:
            proxy_type = socks.SOCKS5
        elif scheme == "socks4":
            proxy_type = socks.SOCKS4
        else:
            proxy_type = socks.HTTP
        return (
            proxy_type,
            parsed.hostname,
            parsed.port,
            True,
            urllib.parse.unquote(parsed.username) if parsed.username else None,
            urllib.parse.unquote(parsed.password) if parsed.password else None,
        )

    def _make_client(self, api_id, api_hash):
        self.session_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.session_dir, 0o700)
        if self.client_factory:
            return self.client_factory(str(self.session_path), api_id, api_hash)
        from telethon import TelegramClient

        return TelegramClient(
            str(self.session_path),
            api_id,
            api_hash,
            proxy=self._proxy_from_env(),
            device_model="Muse Cloud PC",
            system_version="Linux",
            app_version="Muse 0.1",
            lang_code="id",
            system_lang_code="id",
        )

    def session_exists(self):
        return Path(f"{self.session_path}.session").exists()

    def account_status(self):
        con = self.service._connect()
        try:
            row = con.execute(
                "SELECT value_json FROM system_state WHERE key='telegram_account'"
            ).fetchone()
            account = json.loads(row[0]) if row else None
        finally:
            con.close()
        return {
            "session_exists": self.session_exists(),
            "credentials_saved": self.credentials_path.exists(),
            "account": account,
        }

    def _save_credentials(self, api_id, api_hash):
        self.data_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.data_dir, 0o700)
        tmp = self.credentials_path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps({"api_id": int(api_id), "api_hash": api_hash}),
            encoding="utf-8",
        )
        os.chmod(tmp, 0o600)
        tmp.replace(self.credentials_path)
        os.chmod(self.credentials_path, 0o600)

    def load_credentials(self):
        if not self.credentials_path.exists():
            return None
        return json.loads(self.credentials_path.read_text(encoding="utf-8"))

    def _record_account(self, me):
        account = {
            "id": getattr(me, "id", None),
            "username": getattr(me, "username", None),
            "first_name": getattr(me, "first_name", None),
            "last_name": getattr(me, "last_name", None),
            "connected_at": time.time(),
        }
        con = self.service._connect()
        try:
            con.execute(
                """
                INSERT INTO system_state(key,value_json,updated_at)
                VALUES ('telegram_account',?,?)
                ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json,
                    updated_at=excluded.updated_at
                """,
                (json.dumps(account), time.time()),
            )
            con.execute(
                """
                INSERT INTO system_state(key,value_json,updated_at)
                VALUES ('telegram_connected','true',?)
                ON CONFLICT(key) DO UPDATE SET value_json='true',
                    updated_at=excluded.updated_at
                """,
                (time.time(),),
            )
            con.execute(
                """
                INSERT INTO heartbeats(component,status,detail,updated_at)
                VALUES ('telegram_userbot','authorized','login_verified',?)
                ON CONFLICT(component) DO UPDATE SET status='authorized',
                    detail='login_verified', updated_at=excluded.updated_at
                """,
                (time.time(),),
            )
            con.commit()
        finally:
            con.close()
        return account

    async def _start_async(self, owner_id, api_id, api_hash, phone):
        await self._cancel_async(owner_id)
        client = self._make_client(api_id, api_hash)
        await client.connect()
        if await client.is_user_authorized():
            me = await client.get_me()
            self._save_credentials(api_id, api_hash)
            account = self._record_account(me)
            await client.disconnect()
            self._secure_session_files()
            return {"status": "already_authorized", "account": account}
        sent = await client.send_code_request(phone)
        self._pending[owner_id] = {
            "client": client,
            "api_id": int(api_id),
            "api_hash": api_hash,
            "phone": phone,
            "phone_code_hash": sent.phone_code_hash,
            "created_at": time.time(),
        }
        return {"status": "code_sent"}

    async def _verify_code_async(self, owner_id, code):
        pending = self._pending.get(owner_id)
        if not pending:
            raise ValidationError("login_session_expired")
        from telethon.errors import SessionPasswordNeededError

        client = pending["client"]
        try:
            me = await client.sign_in(
                phone=pending["phone"],
                code=code,
                phone_code_hash=pending["phone_code_hash"],
            )
        except SessionPasswordNeededError:
            return {"status": "password_needed"}
        return await self._finish_async(owner_id, me)

    async def _verify_password_async(self, owner_id, password):
        pending = self._pending.get(owner_id)
        if not pending:
            raise ValidationError("login_session_expired")
        me = await pending["client"].sign_in(password=password)
        return await self._finish_async(owner_id, me)

    async def _finish_async(self, owner_id, me):
        pending = self._pending.pop(owner_id)
        client = pending["client"]
        if me is None:
            me = await client.get_me()
        self._save_credentials(pending["api_id"], pending["api_hash"])
        account = self._record_account(me)
        await client.disconnect()
        self._secure_session_files()
        return {"status": "authorized", "account": account}

    def _secure_session_files(self):
        for path in self.session_dir.glob("muse.session*"):
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass

    async def _cancel_async(self, owner_id):
        pending = self._pending.pop(owner_id, None)
        if pending:
            try:
                await pending["client"].disconnect()
            except Exception:
                pass
        return {"status": "cancelled"}

    def start(self, owner_id, api_id, api_hash, phone):
        if not str(api_id).isdigit():
            raise ValidationError("api_id_must_be_numeric")
        if len(api_hash.strip()) < 16:
            raise ValidationError("api_hash_invalid")
        phone = phone.strip().replace(" ", "")
        if not phone.startswith("+") or not phone[1:].isdigit():
            raise ValidationError("phone_must_use_international_format")
        return self._run(
            self._start_async(owner_id, int(api_id), api_hash.strip(), phone)
        )

    def verify_code(self, owner_id, code):
        code = code.strip().replace(" ", "")
        if not code.isdigit():
            raise ValidationError("otp_must_be_numeric")
        return self._run(self._verify_code_async(owner_id, code))

    def verify_password(self, owner_id, password):
        if not password:
            raise ValidationError("password_required")
        return self._run(self._verify_password_async(owner_id, password))

    def cancel(self, owner_id):
        return self._run(self._cancel_async(owner_id), timeout=15)
