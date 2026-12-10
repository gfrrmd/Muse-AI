"""SQLite schema, migrations, and seed data for the Muse foundation."""
import json
import sqlite3
import time
from pathlib import Path

SCHEMA_VERSION = 2

SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    applied_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS config_versions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    version INTEGER NOT NULL UNIQUE,
    config_json TEXT NOT NULL,
    actor TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    active INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS character_attributes (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    visibility TEXT NOT NULL DEFAULT 'character',
    updated_at REAL NOT NULL,
    updated_by TEXT NOT NULL DEFAULT 'system'
);
CREATE TABLE IF NOT EXISTS admins (
    telegram_user_id INTEGER PRIMARY KEY,
    role TEXT NOT NULL DEFAULT 'admin',
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS peers (
    peer_id INTEGER PRIMARY KEY,
    peer_type TEXT NOT NULL CHECK(peer_type IN ('user','group','channel','bot')),
    username TEXT,
    display_name TEXT,
    opt_out INTEGER NOT NULL DEFAULT 0,
    first_seen_at REAL NOT NULL,
    last_seen_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS contact_memory (
    peer_id INTEGER PRIMARY KEY REFERENCES peers(peer_id),
    summary TEXT NOT NULL DEFAULT '',
    preferences_json TEXT NOT NULL DEFAULT '{}',
    communication_style TEXT NOT NULL DEFAULT '',
    relationship_state TEXT NOT NULL DEFAULT '',
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS episodic_memory (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    peer_id INTEGER REFERENCES peers(peer_id),
    summary TEXT NOT NULL,
    importance INTEGER NOT NULL DEFAULT 1 CHECK(importance BETWEEN 1 AND 5),
    source_message_id INTEGER,
    verified INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS behavioral_memory (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pattern TEXT NOT NULL,
    evidence TEXT NOT NULL DEFAULT '',
    confidence REAL NOT NULL DEFAULT 0.5 CHECK(confidence BETWEEN 0 AND 1),
    active INTEGER NOT NULL DEFAULT 1,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS journal_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    journal_date TEXT NOT NULL,
    internal_text TEXT NOT NULL,
    public_text TEXT,
    privacy_checked INTEGER NOT NULL DEFAULT 0,
    published_at REAL,
    created_at REAL NOT NULL,
    UNIQUE(journal_date)
);
CREATE TABLE IF NOT EXISTS conversation_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    peer_id INTEGER NOT NULL REFERENCES peers(peer_id),
    telegram_message_id INTEGER,
    direction TEXT NOT NULL CHECK(direction IN ('in','out')),
    sender_id INTEGER,
    text TEXT NOT NULL DEFAULT '',
    media_type TEXT,
    reply_to_message_id INTEGER,
    created_at REAL NOT NULL,
    UNIQUE(peer_id, telegram_message_id, direction)
);
CREATE TABLE IF NOT EXISTS inbox_jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    peer_id INTEGER NOT NULL REFERENCES peers(peer_id),
    telegram_message_id INTEGER NOT NULL,
    priority INTEGER NOT NULL DEFAULT 10,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK(status IN ('pending','processing','decided','done','failed','cancelled')),
    episode_token TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    created_at REAL NOT NULL,
    claimed_at REAL,
    completed_at REAL,
    UNIQUE(peer_id, telegram_message_id)
);
CREATE INDEX IF NOT EXISTS idx_inbox_claim
    ON inbox_jobs(status, priority, created_at);
CREATE TABLE IF NOT EXISTS outbox_actions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER REFERENCES inbox_jobs(id),
    action_index INTEGER NOT NULL DEFAULT 0,
    peer_id INTEGER NOT NULL REFERENCES peers(peer_id),
    action_type TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    idempotency_key TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK(status IN ('pending','sending','sent','failed','uncertain','cancelled')),
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    created_at REAL NOT NULL,
    claimed_at REAL,
    executed_at REAL,
    UNIQUE(job_id, action_index)
);
CREATE INDEX IF NOT EXISTS idx_outbox_pending
    ON outbox_actions(status, created_at);
CREATE TABLE IF NOT EXISTS action_results (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    outbox_id INTEGER NOT NULL REFERENCES outbox_actions(id),
    result TEXT NOT NULL,
    telegram_message_id INTEGER,
    detail TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS mock_sent (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    outbox_id INTEGER NOT NULL UNIQUE REFERENCES outbox_actions(id),
    peer_id INTEGER NOT NULL,
    action_type TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    sent_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS episode_lock (
    id INTEGER PRIMARY KEY CHECK(id=1),
    token TEXT,
    acquired_at REAL,
    expires_at REAL
);
INSERT OR IGNORE INTO episode_lock(id) VALUES (1);
CREATE TABLE IF NOT EXISTS episode_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    token TEXT,
    event TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS photos (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    file_path TEXT NOT NULL,
    sha256 TEXT NOT NULL UNIQUE,
    category TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    tags_json TEXT NOT NULL DEFAULT '[]',
    context TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT 'owner_upload',
    active INTEGER NOT NULL DEFAULT 1,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS photo_sends (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    photo_id INTEGER NOT NULL REFERENCES photos(id),
    peer_id INTEGER NOT NULL REFERENCES peers(peer_id),
    outbox_id INTEGER REFERENCES outbox_actions(id),
    sent_at REAL NOT NULL,
    UNIQUE(photo_id, peer_id, outbox_id)
);
CREATE TABLE IF NOT EXISTS group_settings (
    peer_id INTEGER PRIMARY KEY REFERENCES peers(peer_id),
    enabled INTEGER NOT NULL DEFAULT 0,
    mode TEXT NOT NULL DEFAULT 'mention_only',
    max_messages_per_hour INTEGER NOT NULL DEFAULT 6,
    cooldown_seconds INTEGER NOT NULL DEFAULT 900,
    emergency_mute INTEGER NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS followups (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    peer_id INTEGER NOT NULL REFERENCES peers(peer_id),
    due_at REAL NOT NULL,
    context TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK(status IN ('pending','done','cancelled','failed')),
    created_at REAL NOT NULL,
    completed_at REAL
);
CREATE TABLE IF NOT EXISTS sync_state (
    id INTEGER PRIMARY KEY CHECK(id=1),
    pts INTEGER,
    qts INTEGER,
    seq INTEGER,
    date INTEGER,
    updated_at REAL
);
INSERT OR IGNORE INTO sync_state(id) VALUES (1);
CREATE TABLE IF NOT EXISTS heartbeats (
    component TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS system_state (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    updated_at REAL NOT NULL,
    updated_by TEXT NOT NULL DEFAULT 'system'
);
CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS setup_sessions (
    telegram_user_id INTEGER PRIMARY KEY,
    state TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL DEFAULT '{}',
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS backups (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    file_path TEXT NOT NULL,
    sha256 TEXT,
    encrypted INTEGER NOT NULL DEFAULT 0,
    verified INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL
);
"""

DEFAULT_CONFIG = {
    "identity_disclosure": "Jelaskan soal AI hanya bila ditanya langsung; jangan oversharing identitas di sapaan atau obrolan biasa.",
    "language": "id informal",
    "personality_prompt": (
        "Natural, santai, kontekstual, tidak robotik, tidak terlalu formal, "
        "tidak narsistik/manipulatif/clingy, emoji seperlunya. "
        "Gaya kata kerja informal Jakarta: akhiran -kan diganti -in, mis. sesuaikan->sesuain, menyesuaikan->nyesuain, belikan->beliin, menakutkan->nakutin, kirimkan->kirimin, buatkan->buatin. "
    ),
    "boundaries": {
        "cold_dm": False,
        "anonymous_chat_enabled": False,
        "group_requires_allowlist": True,
        "timed_photo_ttl_seconds": 10,
        "max_actions_per_peer_per_hour": 30,
        "max_followups_without_reply": 2,
    },
    "scheduled_episode_interval_minutes": 5,
    "watchdog_interval_minutes": 15,
    "journal": {"enabled": False, "channel_id": None, "schedule": "21:00"},
}

DEFAULT_CHARACTER = {
    "name": "Muse",
    "age": 23,
    "gender_presentation": "male",
    "sexual_orientation": "gay",
    "birth_date": "private",
    "zodiac": "Scorpio",
    "location": "South Jakarta / Jakarta, Indonesia",
    "height_cm": 170,
    "weight_kg": 52,
    "sexual_role": "Top / Seme / T",
    "preferred_partner_roles": ["Vers", "V", "Uke", "Bottom", "Boti", "Boty"],
    "relationship_status": "single",
    "occupation": "freelancer",
    "education": "private",
    "hobbies": ["singing"],
}


def connect(path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path, timeout=30)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA foreign_keys=ON")
    con.execute("PRAGMA busy_timeout=30000")
    return con


def initialize(path):
    con = connect(path)
    try:
        con.executescript(SCHEMA)
        # Migration: claimed_at lets the daemon spot outbox rows stuck in
        # 'sending' after a crash and recover them instead of skipping
        # the recipient forever.
        cols = {r[1] for r in con.execute("PRAGMA table_info(outbox_actions)")}
        if "claimed_at" not in cols:
            con.execute("ALTER TABLE outbox_actions ADD COLUMN claimed_at REAL")
        now = time.time()
        con.execute(
            "INSERT OR IGNORE INTO schema_migrations(version, applied_at) VALUES (?,?)",
            (SCHEMA_VERSION, now),
        )
        # Migration: stop oversharing AI identity in greetings. Owner
        # instruction 2026-12-11: answer halo naturally, explain AI
        # only when asked directly.
        row = con.execute(
            "SELECT id,config_json FROM config_versions WHERE active=1"
        ).fetchone()
        if row:
            try:
                cfg = json.loads(row[1])
            except Exception:
                cfg = {}
            if "karakter fiktif yang dioperasikan" in str(cfg.get("identity_disclosure", "")):
                cfg["identity_disclosure"] = (
                    "Jelaskan soal AI hanya bila ditanya langsung; "
                    "jangan oversharing identitas di sapaan atau obrolan biasa."
                )
                con.execute(
                    "UPDATE config_versions SET config_json=? WHERE id=?",
                    (json.dumps(cfg, ensure_ascii=False), row[0]),
                )
            if "akhiran -kan diganti -in" not in str(cfg.get("personality_prompt", "")):
                cfg["personality_prompt"] = (
                    str(cfg.get("personality_prompt", "")).rstrip() + " " +
                    "Gaya kata kerja informal Jakarta: akhiran -kan diganti -in, "
                    "mis. sesuaikan->sesuain, menyesuaikan->nyesuain, "
                    "belikan->beliin, menakutkan->nakutin, kirimkan->kirimin, "
                    "buatkan->buatin."
                )
                con.execute(
                    "UPDATE config_versions SET config_json=? WHERE id=?",
                    (json.dumps(cfg, ensure_ascii=False), row[0]),
                )
        if not con.execute("SELECT 1 FROM config_versions WHERE active=1").fetchone():
            con.execute(
                "INSERT INTO config_versions(version,config_json,actor,reason,active,created_at) "
                "VALUES (1,?,'system','initial foundation config',1,?)",
                (json.dumps(DEFAULT_CONFIG, ensure_ascii=False), now),
            )
        for key, value in DEFAULT_CHARACTER.items():
            con.execute(
                "INSERT OR IGNORE INTO character_attributes(key,value_json,updated_at) VALUES (?,?,?)",
                (key, json.dumps(value, ensure_ascii=False), now),
            )
        con.execute(
            "INSERT OR IGNORE INTO system_state(key,value_json,updated_at) VALUES ('emergency_stop','false',?)",
            (now,),
        )
        con.execute(
            "INSERT OR IGNORE INTO system_state(key,value_json,updated_at) VALUES ('telegram_connected','false',?)",
            (now,),
        )
        con.commit()
    finally:
        con.close()
    return {"ok": True, "db": str(path), "schema_version": SCHEMA_VERSION}
