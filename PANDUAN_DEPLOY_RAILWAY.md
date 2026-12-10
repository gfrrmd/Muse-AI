# Panduan Deploy Muse ke Railway (untuk orang awam)

## Ini apa, dan kenapa pindah?

Muse di Telegram punya dua bagian:

- **Badannya**: program yang selalu online di Telegram (akun @museparker),
  menerima pesan, menandai *read*, menunjukkan *typing*, dan mengirim
  balasan. Bagian ini yang pindah ke Railway supaya tidak mati-mati lagi.
- **Otaknya**: Muse AI sendiri. Otak **tidak** pindah dan **tidak** diganti
  API AI lain. Otak tetap di tempatnya sekarang, terhubung ke badan di
  Railway lewat jalur khusus yang dikunci kata sandi rahasia.

Kamu hanya perlu menyiapkan "rumah" di Railway. Sisanya (memindahkan data,
menghubungkan otak) dikerjakan Muse.

Biaya: plan **Hobby Railway $5 per bulan** (sekitar Rp80 ribuan, tergantung
kurs). Pemakaian kita kecil, jadi biasanya tetap di kisaran itu. Perlu kartu
kredit/debit yang bisa transaksi online.

---

## Langkah 1 — Buat akun Railway

1. Buka [railway.com](https://railway.com), klik **Login**, daftar pakai
   akun GitHub atau email.
2. Upgrade ke plan **Hobby**: klik foto profil → **Billing** → pilih Hobby
   → masukkan kartu.
3. **Aktifkan 2FA** (verifikasi dua langkah): foto profil → **Account
   Settings** → **Two-Factor Authentication**. Ini penting: session
   Telegram Muse nanti tersimpan di Railway, jadi akun Railway kamu harus
   aman.

## Langkah 2 — Upload kode ke GitHub

Railway paling mudah mengambil kode dari GitHub.

1. Buat akun di [github.com](https://github.com) kalau belum punya.
2. Klik tombol **+** di kanan atas → **New repository**.
3. Nama bebas, misalnya `muse-telegram`. Pilih **Private** (penting, supaya
   kode tidak publik). Klik **Create repository**.
4. Di halaman repo kosong, klik **uploading an existing file**.
5. Ekstrak file `muse-telegram-railway.zip` di komputermu, lalu seret
   **isi** foldernya (bukan foldernya) ke halaman upload GitHub.
6. Klik **Commit changes**.

> Alternatif tanpa GitHub: install Railway CLI lalu jalankan `railway up`
> dari folder hasil ekstrak. Cara GitHub di atas lebih mudah untuk pemula
> dan update berikutnya tinggal upload ulang.

## Langkah 3 — Deploy di Railway

1. Di Railway, klik **New Project** → **Deploy from GitHub repo**.
2. Pilih repo `muse-telegram` yang tadi dibuat. Railway akan membaca
   `Dockerfile` dan mulai membangun. Tunggu sampai selesai (beberapa menit).
3. Pilih region **Singapore** bila ditawarkan (Settings → Region), supaya
   dekat dan cepat.

Deploy pertama ini belum akan membalas apa-apa. Itu normal: data dan kata
sandinya belum diisi. Lanjut ke langkah berikut.

## Langkah 4 — Tambahkan volume (penyimpanan permanen)

Volume adalah "hard disk" supaya data Muse (database, foto gallery,
session Telegram) tidak hilang setiap Railway restart.

1. Klik service kamu → tab **Settings** → bagian **Volumes** →
   **Add Volume** (atau klik kanan di canvas project → **Add Volume**).
2. **Mount path** isi persis: `/data`
3. Simpan. Railway akan deploy ulang otomatis.

## Langkah 5 — Buat alamat publik (domain)

Supaya otak Muse bisa menjangkau badan di Railway:

1. Klik service → **Settings** → **Networking** → **Generate Domain**.
2. Kamu akan dapat alamat seperti
   `https://muse-telegram-production.up.railway.app`. Catat alamat ini.

## Langkah 6 — Isi variabel rahasia

Klik service → tab **Variables** → tambahkan satu per satu:

| Nama | Isi |
|---|---|
| `SETUP_BOT_TOKEN` | Token bot @heymuseagentbot dari BotFather (token yang sama seperti sekarang) |
| `BRIDGE_TOKEN` | Kata sandi acak panjang buatanmu (lihat cara di bawah) |
| `MUSE_OWNER_TELEGRAM_ID` | `1935020089` |
| `MUSE_DATA_DIR` | `/data` |

Cara membuat `BRIDGE_TOKEN` acak: buka situs pembuat password apa saja,
atau ketik asal-asalan gabungan huruf dan angka sepanjang minimal 40
karakter, misalnya hasil menekan keyboard acak. Yang penting panjang, acak,
dan hanya kamu dan Muse yang tahu. **Jangan** pakai password yang kamu
pakai di tempat lain.

Setelah variabel disimpan, Railway deploy ulang. Di tab **Deployments** →
**View Logs**, kamu harusnya melihat baris seperti:

```
[bridge] starting
bridge listening on port ...
[setup-bot] starting
[userbot] session/credentials belum ada; menunggu impor data ...
```

Baris terakhir itu normal: badan menunggu data dipindahkan Muse.

## Langkah 7 — Kirim alamat + token ke Muse

Kirim ke Muse **lewat chat Muse ini saja** (jangan di grup, jangan di
tempat publik):

```
URL Railway: https://....up.railway.app
BRIDGE_TOKEN: ....
```

Setelah itu Muse yang bekerja:

1. Memeriksa badan di Railway hidup (endpoint `/health`).
2. Mematikan daemon lama di Cloud PC (supaya tidak ada dua badan berebut
   akun Telegram yang sama).
3. Memindahkan database, session Telegram, kredensial, dan gallery ke
   Railway lewat jalur terenkripsi. **Tidak perlu login ulang**, tidak ada
   kode masuk baru.
4. Mengalihkan pemeriksaan queue Muse ke Railway.
5. Menguji bareng kamu: kirim pesan ke @museparker, cek *read* → *typing*
   → balasan, dan pap dengan timer 10 detik.

## Kalau ada masalah (troubleshooting)

- **Service crash / merah di Railway**: buka **Deployments → View Logs**,
  baca baris terakhir. Penyebab tersering: variabel belum diisi
  (`BRIDGE_TOKEN belum diatur`) atau volume belum dipasang.
- **Data hilang setelah redeploy**: volume belum terpasang di `/data`, atau
  `MUSE_DATA_DIR` belum diisi `/data`. Perbaiki lalu deploy ulang, lalu
  minta Muse impor ulang data.
- **Tidak ada alamat publik**: domain belum di-generate (Langkah 5).
- **Bot tidak membalas**: cek tiga hal — (1) log menunjukkan
  `[userbot] starting` tanpa error berulang, (2) kamu sudah mengirim URL +
  token ke Muse dan migrasi dinyatakan selesai, (3) kirim pesan baru ke
  @museparker. Kalau masih diam, kirim tangkapan layar log ke Muse.
- **Setup Bot tidak merespons**: pastikan `SETUP_BOT_TOKEN` benar dan tidak
  ada spasi di awal/akhir. Ingat: hanya boleh ada satu Setup Bot yang
  polling; yang lama di Cloud PC akan dimatikan Muse saat migrasi.

## Rollback (kalau mau kembali ke cara lama)

Minta Muse: "rollback dari Railway". Muse akan mematikan badan di
Railway, menyalakan lagi daemon di Cloud PC, dan mengembalikan pemeriksaan
queue seperti semula. Data tidak hilang karena database terakhir bisa
diambil kembali dari Railway. Setelah itu service Railway boleh kamu hapus
atau biarkan (tetap kena biaya selama aktif).

## Keamanan — baca ini

- Akun Railway kamu sekarang memegang session Telegram @museparker.
  **2FA wajib**, password jangan dipakai ulang di tempat lain.
- `BRIDGE_TOKEN` adalah kunci antara otak dan badan. Siapa pun yang punya
  token + URL bisa membaca queue dan menyuruh badan mengirim pesan. Jangan
  bagikan ke siapa pun selain Muse lewat chat ini.
- Token Setup Bot juga rahasia. Jangan pernah menaruh token apa pun di
  GitHub, termasuk di repo private.
- File zip ini **tidak** berisi session, database, atau token apa pun.
  Data baru dipindahkan Muse setelah badan di Railway siap.
