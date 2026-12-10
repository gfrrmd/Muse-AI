"""Administrative operations used by the Telegram Setup Bot.

This service never opens the MTProto userbot session. It only reads and
writes configuration/control data in the shared SQLite database.
"""
import hashlib
import json
import sqlite3
import time
from pathlib import Path

from .core import MuseStore, ValidationError
from .db import connect
from .security import redact

PROFILE_FIELDS = {
    "name": str,
    "age": int,
    "gender_presentation": str,
    "sexual_orientation": str,
    "birth_date": str,
    "zodiac": str,
    "location": str,
    "height_cm": int,
    "weight_kg": int,
    "sexual_role": str,
    "relationship_status": str,
    "occupation": str,
    "education": str,
}


def _now():
    return time.time()


def _loads(value, default):
    try:
        return json.loads(value) if value else default
    except (TypeError, json.JSONDecodeError):
        return default


class SetupService:
    def __init__(self, db_path, data_dir=None):
        self.store = MuseStore(db_path)
        self.db_path = Path(db_path)
        self.data_dir = Path(data_dir) if data_dir else self.db_path.parent

    def _connect(self):
        return connect(self.db_path)

    @staticmethod
    def _audit(con, actor, action, detail=""):
        con.execute(
            "INSERT INTO audit_log(actor,action,detail,created_at) VALUES (?,?,?,?)",
            (str(actor), action, redact(detail), _now()),
        )

    def bootstrap_owner(self, telegram_user_id):
        if not telegram_user_id:
            return {"ok": False, "reason": "owner_id_missing"}
        con = self._connect()
        try:
            con.execute(
                """
                INSERT INTO admins(telegram_user_id,role,enabled,created_at) VALUES (?,'owner',1,?)
                ON CONFLICT(telegram_user_id) DO UPDATE SET role='owner', enabled=1
                """,
                (int(telegram_user_id), _now()),
            )
            con.commit()
            return {"ok": True, "owner_id": int(telegram_user_id)}
        finally:
            con.close()

    def is_admin(self, telegram_user_id):
        con = self._connect()
        try:
            row = con.execute(
                "SELECT 1 FROM admins WHERE telegram_user_id=? AND enabled=1",
                (int(telegram_user_id),),
            ).fetchone()
            return bool(row)
        finally:
            con.close()

    def admin_count(self):
        con = self._connect()
        try:
            return con.execute(
                "SELECT COUNT(*) AS c FROM admins WHERE enabled=1"
            ).fetchone()["c"]
        finally:
            con.close()

    def dashboard(self):
        status = self.store.status()
        config = self.store.active_config()
        return {
            **status,
            "character_name": self.store.character().get("name", "Muse"),
            "episode_interval_minutes": config.get("scheduled_episode_interval_minutes", 5),
            "anonymous_chat_enabled": bool(
                config.get("boundaries", {}).get("anonymous_chat_enabled", False)
            ),
            "journal": config.get("journal", {}),
            "admins": self.admin_count(),
        }

    def update_profile_field(self, actor, key, raw_value):
        if key not in PROFILE_FIELDS:
            raise ValidationError("profile_field_not_allowed")
        expected = PROFILE_FIELDS[key]
        try:
            value = expected(raw_value.strip()) if expected is int else raw_value.strip()
        except (AttributeError, ValueError):
            raise ValidationError("invalid_profile_value")
        if expected is str and (not value or len(value) > 200):
            raise ValidationError("invalid_profile_value")
        if expected is int and (value < 1 or value > 300):
            raise ValidationError("invalid_profile_value")
        con = self._connect()
        try:
            con.execute("BEGIN IMMEDIATE")
            con.execute(
                """
                INSERT INTO character_attributes(key,value_json,updated_at,updated_by)
                VALUES (?,?,?,?)
                ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json,
                    updated_at=excluded.updated_at, updated_by=excluded.updated_by
                """,
                (key, json.dumps(value, ensure_ascii=False), _now(), str(actor)),
            )
            self._audit(con, actor, "profile_update", f"field={key}")
            con.commit()
            return {"ok": True, "key": key, "value": value}
        finally:
            con.close()

    def _update_config(self, actor, mutator, reason):
        con = self._connect()
        try:
            con.execute("BEGIN IMMEDIATE")
            row = con.execute(
                "SELECT version,config_json FROM config_versions WHERE active=1 ORDER BY version DESC LIMIT 1"
            ).fetchone()
            config = _loads(row["config_json"], {}) if row else {}
            mutator(config)
            next_version = (row["version"] + 1) if row else 1
            con.execute("UPDATE config_versions SET active=0 WHERE active=1")
            con.execute(
                """
                INSERT INTO config_versions(version,config_json,actor,reason,active,created_at)
                VALUES (?,?,?,?,1,?)
                """,
                (
                    next_version,
                    json.dumps(config, ensure_ascii=False),
                    str(actor),
                    reason,
                    _now(),
                ),
            )
            self._audit(con, actor, "config_update", reason)
            con.commit()
            return {"ok": True, "version": next_version, "config": config}
        finally:
            con.close()

    def update_personality(self, actor, field, value):
        value = str(value).strip()
        if not value or len(value) > 8000:
            raise ValidationError("invalid_personality_value")
        allowed = {
            "prompt": "personality_prompt",
            "language": "language",
            "disclosure": "identity_disclosure",
        }
        if field not in allowed:
            raise ValidationError("personality_field_not_allowed")
        return self._update_config(
            actor,
            lambda cfg: cfg.__setitem__(allowed[field], value),
            f"personality:{field}",
        )

    def update_journal(self, actor, field=None, value=None, toggle=False):
        def mutate(cfg):
            journal = cfg.setdefault(
                "journal", {"enabled": False, "channel_id": None, "schedule": "21:00"}
            )
            if toggle:
                journal["enabled"] = not bool(journal.get("enabled"))
            elif field == "channel_id":
                text = str(value).strip()
                journal["channel_id"] = int(text) if text.lstrip("-").isdigit() else text
            elif field == "schedule":
                text = str(value).strip()
                parts = text.split(":")
                if len(parts) != 2 or not all(p.isdigit() for p in parts):
                    raise ValidationError("journal_schedule_must_be_hh_mm")
                hour, minute = map(int, parts)
                if hour > 23 or minute > 59:
                    raise ValidationError("journal_schedule_must_be_hh_mm")
                journal["schedule"] = f"{hour:02d}:{minute:02d}"
            else:
                raise ValidationError("journal_field_not_allowed")

        return self._update_config(actor, mutate, "journal_update")

    def memory_overview(self, limit=20):
        con = self._connect()
        try:
            rows = con.execute(
                """
                SELECT p.peer_id,p.peer_type,p.username,p.display_name,p.opt_out,
                       cm.summary,
                       (SELECT COUNT(*) FROM episodic_memory e WHERE e.peer_id=p.peer_id) AS episodic_count,
                       (SELECT COUNT(*) FROM conversation_messages m WHERE m.peer_id=p.peer_id) AS message_count
                FROM peers p LEFT JOIN contact_memory cm ON cm.peer_id=p.peer_id
                ORDER BY p.last_seen_at DESC LIMIT ?
                """,
                (int(limit),),
            ).fetchall()
            return [dict(row) for row in rows]
        finally:
            con.close()

    def delete_peer_memory(self, actor, peer_id):
        con = self._connect()
        try:
            con.execute("BEGIN IMMEDIATE")
            a = con.execute("DELETE FROM contact_memory WHERE peer_id=?", (int(peer_id),))
            b = con.execute("DELETE FROM episodic_memory WHERE peer_id=?", (int(peer_id),))
            self._audit(
                con,
                actor,
                "memory_delete",
                f"peer_id={peer_id} contact={a.rowcount} episodic={b.rowcount}",
            )
            con.commit()
            return {
                "ok": True,
                "peer_id": int(peer_id),
                "contact_deleted": a.rowcount,
                "episodic_deleted": b.rowcount,
            }
        finally:
            con.close()

    def gallery(self, limit=30):
        con = self._connect()
        try:
            return [
                {**dict(row), "tags": _loads(row["tags_json"], [])}
                for row in con.execute(
                    "SELECT * FROM photos WHERE active=1 ORDER BY created_at DESC LIMIT ?",
                    (int(limit),),
                )
            ]
        finally:
            con.close()

    def delete_photo(self, actor, photo_id):
        con = self._connect()
        try:
            cur = con.execute(
                "UPDATE photos SET active=0 WHERE id=? AND active=1", (int(photo_id),)
            )
            self._audit(con, actor, "photo_delete", f"photo_id={photo_id}")
            con.commit()
            return {"ok": cur.rowcount == 1, "photo_id": int(photo_id)}
        finally:
            con.close()

    def groups(self):
        con = self._connect()
        try:
            return [
                dict(row)
                for row in con.execute(
                    """
                    SELECT p.peer_id,p.username,p.display_name,g.enabled,g.mode,
                           g.max_messages_per_hour,g.cooldown_seconds,g.emergency_mute
                    FROM peers p JOIN group_settings g ON g.peer_id=p.peer_id
                    WHERE p.peer_type='group' ORDER BY p.last_seen_at DESC
                    """
                )
            ]
        finally:
            con.close()

    def toggle_group(self, actor, peer_id):
        con = self._connect()
        try:
            con.execute("BEGIN IMMEDIATE")
            row = con.execute(
                "SELECT enabled FROM group_settings WHERE peer_id=?", (int(peer_id),)
            ).fetchone()
            if not row:
                raise ValidationError("group_not_found")
            enabled = 0 if row["enabled"] else 1
            con.execute(
                "UPDATE group_settings SET enabled=?, updated_at=? WHERE peer_id=?",
                (enabled, _now(), int(peer_id)),
            )
            self._audit(con, actor, "group_toggle", f"peer_id={peer_id} enabled={enabled}")
            con.commit()
            return {"ok": True, "peer_id": int(peer_id), "enabled": bool(enabled)}
        finally:
            con.close()

    def admins(self):
        con = self._connect()
        try:
            return [
                dict(row)
                for row in con.execute(
                    "SELECT telegram_user_id,role,enabled,created_at FROM admins ORDER BY created_at"
                )
            ]
        finally:
            con.close()

    def add_admin(self, actor, telegram_user_id):
        con = self._connect()
        try:
            con.execute(
                """
                INSERT INTO admins(telegram_user_id,role,enabled,created_at) VALUES (?,'admin',1,?)
                ON CONFLICT(telegram_user_id) DO UPDATE SET enabled=1
                """,
                (int(telegram_user_id), _now()),
            )
            self._audit(con, actor, "admin_add", f"telegram_user_id={telegram_user_id}")
            con.commit()
            return {"ok": True, "telegram_user_id": int(telegram_user_id)}
        finally:
            con.close()

    def remove_admin(self, actor, telegram_user_id):
        con = self._connect()
        try:
            con.execute("BEGIN IMMEDIATE")
            target = con.execute(
                "SELECT role FROM admins WHERE telegram_user_id=? AND enabled=1",
                (int(telegram_user_id),),
            ).fetchone()
            if not target:
                raise ValidationError("admin_not_found")
            owners = con.execute(
                "SELECT COUNT(*) AS c FROM admins WHERE role='owner' AND enabled=1"
            ).fetchone()["c"]
            if target["role"] == "owner" and owners <= 1:
                raise ValidationError("cannot_remove_last_owner")
            con.execute(
                "UPDATE admins SET enabled=0 WHERE telegram_user_id=?",
                (int(telegram_user_id),),
            )
            self._audit(con, actor, "admin_remove", f"telegram_user_id={telegram_user_id}")
            con.commit()
            return {"ok": True, "telegram_user_id": int(telegram_user_id)}
        finally:
            con.close()

    def set_system_enabled(self, actor, enabled):
        con = self._connect()
        try:
            con.execute(
                """
                INSERT INTO system_state(key,value_json,updated_at,updated_by)
                VALUES ('system_enabled',?,?,?)
                ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json,
                    updated_at=excluded.updated_at, updated_by=excluded.updated_by
                """,
                (json.dumps(bool(enabled)), _now(), str(actor)),
            )
            self._audit(con, actor, "system_enabled", f"enabled={bool(enabled)}")
            con.commit()
            return {"ok": True, "system_enabled": bool(enabled)}
        finally:
            con.close()

    def create_backup(self, actor):
        backup_dir = self.data_dir / "backups"
        backup_dir.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime())
        destination = backup_dir / f"muse-{stamp}.sqlite3"
        source = sqlite3.connect(self.db_path)
        target = sqlite3.connect(destination)
        try:
            source.backup(target)
            integrity = target.execute("PRAGMA integrity_check").fetchone()[0]
        finally:
            target.close()
            source.close()
        digest = hashlib.sha256(destination.read_bytes()).hexdigest()
        destination.chmod(0o600)
        con = self._connect()
        try:
            con.execute(
                "INSERT INTO backups(file_path,sha256,encrypted,verified,created_at) VALUES (?,?,0,?,?)",
                (str(destination), digest, int(integrity == "ok"), _now()),
            )
            self._audit(con, actor, "backup_create", f"file={destination.name} verified={integrity}")
            con.commit()
        finally:
            con.close()
        return {
            "ok": integrity == "ok",
            "file": destination.name,
            "sha256": digest,
            "encrypted": False,
            "verified": integrity == "ok",
        }

    def get_session(self, telegram_user_id):
        con = self._connect()
        try:
            row = con.execute(
                "SELECT state,payload_json FROM setup_sessions WHERE telegram_user_id=?",
                (int(telegram_user_id),),
            ).fetchone()
            if not row:
                return {"state": "", "payload": {}}
            return {"state": row["state"], "payload": _loads(row["payload_json"], {})}
        finally:
            con.close()

    def set_session(self, telegram_user_id, state, payload=None):
        con = self._connect()
        try:
            con.execute(
                """
                INSERT INTO setup_sessions(telegram_user_id,state,payload_json,updated_at)
                VALUES (?,?,?,?)
                ON CONFLICT(telegram_user_id) DO UPDATE SET state=excluded.state,
                    payload_json=excluded.payload_json, updated_at=excluded.updated_at
                """,
                (
                    int(telegram_user_id),
                    state,
                    json.dumps(payload or {}, ensure_ascii=False),
                    _now(),
                ),
            )
            con.commit()
        finally:
            con.close()

    def clear_session(self, telegram_user_id):
        self.set_session(telegram_user_id, "", {})
