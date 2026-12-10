# Muse Telegram — Foundation Phase 1

Fondasi lokal untuk sistem Telegram Muse. Fase ini **tidak login Telegram**, tidak memakai credential Telegram, dan tidak memakai API AI eksternal.

Muse bekerja episodik melalui Scheduled Tasks:

```text
incoming dummy/queue → SQLite inbox → Muse episode → SQLite outbox → Mock Telethon
```

## Menjalankan test

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

## Contoh CLI

```bash
export PYTHONPATH=src
python3 -m muse_telegram.cli --db data/muse.sqlite3 init
python3 -m muse_telegram.cli --db data/muse.sqlite3 enqueue \
  --peer-id 1001 --message-id 1 --text "Halo Muse"
python3 -m muse_telegram.cli --db data/muse.sqlite3 begin-episode
python3 -m muse_telegram.cli --db data/muse.sqlite3 status
```

Keputusan Muse dikirim ke `commit` sebagai JSON terstruktur. Action yang tidak ada di allowlist ditolak. Semua pengiriman fase ini hanya melalui `mock-execute`.

## Setup Bot

Setup Bot memakai Telegram Bot API long polling dengan transport stdlib, inline keyboard, dan otorisasi numeric Telegram user ID. Token tidak boleh dikirim melalui chat atau disimpan di database.

Cek konfigurasi lokal tanpa network:

```bash
PYTHONPATH=src python3 -m muse_telegram.setup_bot --db data/muse.sqlite3 --check
```

Mode live memerlukan environment aman:

```bash
export SETUP_BOT_TOKEN='token-dari-BotFather'
export MUSE_OWNER_TELEGRAM_ID='numeric-telegram-id-owner'
PYTHONPATH=src python3 -m muse_telegram.setup_bot --db data/muse.sqlite3
```

Menu yang tersedia: Profile, Personality, Memory, Gallery, Groups, Journal, Anonymous Chat (terkunci/nonaktif), Monitor, Controls, Administrators, dan Backup.

## Batas saat ini

- Tidak ada Telethon session.
- Setup Bot belum live sampai token BotFather dan numeric owner ID disediakan melalui environment aman.
- Tidak ada koneksi Telegram userbot.
- Dependency Telethon/aiogram dinyatakan sebagai optional extra dan tidak diinstal; Setup Bot memakai transport Bot API stdlib.
- Database, session, gallery, backup, dan log runtime tidak boleh masuk source control.

## Login akun Muse (MTProto)

Login dilakukan melalui wizard owner-only di Setup Bot:

1. Kirim `/login_muse` ke Setup Bot atau tekan tombol **Login Akun Muse**.
2. Kirim API ID, API Hash, nomor telepon format internasional, OTP, dan password 2FA bila diminta.
3. Setiap pesan credential langsung dihapus oleh Setup Bot.
4. API Hash dan OTP tidak disimpan di SQLite/log. API ID/Hash disimpan lokal chmod 600 karena dibutuhkan Telethon saat reconnect.
5. Session Telethon disimpan di `data/sessions/muse.session` chmod 600 dan harus diperlakukan sebagai akses penuh akun.
6. Batalkan wizard dengan `/cancel_login`.

Setup Bot live dijalankan dengan Python venv proyek agar Telethon tersedia:

```bash
PYTHONPATH=src .venv/bin/python -m muse_telegram.setup_bot --db data/muse.sqlite3
```

## Daemon userbot terbatas

Daemon Telethon menerima pesan dan mengeksekusi outbox `send_message`:

```bash
PYTHONPATH=src .venv/bin/python -m muse_telegram.userbot --db data/muse.sqlite3 --check
PYTHONPATH=src .venv/bin/python -m muse_telegram.userbot --db data/muse.sqlite3
```

Batas fase ini: private dari manusia yang menyapa duluan (termasuk stiker sapaan, dibaca sebagai `[stiker <emoji>]`; bot dan peer opt-out diabaikan, owner/admin diprioritaskan), grup hanya yang diaktifkan di Setup Bot dan hanya saat mention/reply ke Muse, emergency stop memblokir outbox, tidak ada cold outreach, anonymous chat, atau pengiriman foto. Otak Muse berjalan sebagai Scheduled Task `muse-telegram-brain` tiap 5 menit untuk memproses queue.
