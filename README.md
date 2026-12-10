# Den AI Panel — Job Control (port 19000)

Panel admin ringan (Starlette + uvicorn, satu file `app.py`) untuk monitoring
server, gerbang Ollama-compatible, dan **kontrol jobdesk dari `myjob.txt`**.

## Analisis repo

| Komponen | Keterangan |
|---|---|
| `app.py` | Backend: auth sesi cookie, overview CPU/RAM/GPU, API key + kuota token (SQLite `data.db`), proxy Ollama, terminal web (PTY + WebSocket), **kontrol jobdesk**, info Shopee & PR.Social |
| `static/index.html` | SPA: menu Overview, **Jobs**, **Informasi Shopee**, **PR.Social**, **Browser (noVNC)**, **File myjob.txt**, Terminal, Models & Tokens, API & Limits |
| `myjob.txt` | File jobdesk: 3 jobdesk + konfigurasi umum + tool pendukung + perintah cek cepat |
| `data.db` | SQLite: `api_keys`, `token_logs`, `job_runs` (riwayat eksekusi job) |
| `.env` | `ADMIN_USER`, `ADMIN_PASS`, `PORT`, `JOB_FILE`, `SHOPEE_STATE_FILE`, `SHOPEE_JADWAL_FILE`, `VNC_URL`, `OLLAMA_URL`, unit systemd |

Dua port dalam satu proses:

- **19000** — web panel (sebelumnya 8899, diganti lewat default `PORT`)
- **11434** — gerbang Ollama-compatible → diteruskan ke Ollama asli (`OLLAMA_URL`, mis. 11435)

## Menu kontrol job

Semua endpoint job butuh login admin.

### Menu **Jobs** — satu halaman per jobdesk

`myjob.txt` diparse otomatis per bagian `JOBDESK n:`. Setiap jobdesk dapat
kartu sendiri berisi jadwal, status script, status service/timer, dan run
terakhir. Klik **Detail** untuk membuka halaman job tersebut:

- **Jalankan sekarang** — menjalankan script utama job (async, output tercatat).
  - Job 1 (Refika): `daily_refika_post.py`
  - Job 2 (pr.social): `pr_social_follows.js <jumlah akun>`
  - Job 3 (Shopee): `daily_shopee_share.js [--prepare <n>]`
- **Stop** — hentikan proses yang sedang berjalan.
- **Status service** — `systemctl --user is-active` untuk service/timer job,
  plus tombol start/stop/restart.
- **Log** — `journalctl --user -u <service>` (10–500 baris).
- **Riwayat run** — tabel eksekusi (waktu, perintah, status, return code, output).

Eksekusi memakai allowlist `JOB_REGISTRY` di `app.py` — perintah tidak pernah
diambil mentah dari isi `myjob.txt`. Lokasi script bisa dioverride lewat
`JOB1_SCRIPT` / `JOB2_SCRIPT` / `JOB3_SCRIPT` di `.env`.

### Menu **File myjob.txt** — editor file jobdesk

Lihat, edit, dan simpan `myjob.txt` langsung dari browser (otomatis backup
`myjob.txt.bak.<timestamp>` sebelum menyimpan), plus tombol unduh.

### Menu **Informasi Shopee** — antrian, jadwal post, dan posting-an

Membaca file state `shopee-share-state.json` (default
`/home/vo/virtual-office-data/shopee-share-state.json`, override env
`SHOPEE_STATE_FILE`) dan menampilkan:

- **Jadwal post harian** — 24 slot (tiap jam :30 WIB) + jadwal prepare 00:01,
  slot yang sudah terisi ditandai ✓ dari waktu posting yang tercatat
- **Antrian link afiliasi** (belum di-post) — nama produk + link + slot/jadwal
  bila tercatat di state
- **Sudah di-post** — tanggal, waktu, nama produk, link
- **State mentah** — isi JSON file state apa adanya (debug)

Format state yang dikenali fleksibel: `preparedLinks`/`queue`/`antrean` untuk
antrian dan `posts`/`posted`/`history` untuk posting-an (list, atau dict per
tanggal seperti `{"2026-12-10": [...]}`), item berupa string URL atau object
`{name, url, time}`. Jadwal teks `jadwal_shopee.txt` juga ditampilkan
(override env `SHOPEE_JADWAL_FILE`).

### Menu **PR.Social** — daftar pekerjaan yang sudah dikerjakan

Riwayat follow Instagram dari dua sumber, digabung dan diurutkan terbaru:

- **Run panel** — eksekusi `pr_social_follows.js` lewat menu Jobs (tabel `job_runs`)
- **Timer harian** — log `journalctl` service `pr-social-follows-{morning,afternoon,night}`

Menampilkan ringkasan (total akun di-follow, total pekerjaan, sukses/gagal),
jadwal timer (01:00 / 12:00 / 22:00 WIB), status service, dan detail output
per pekerjaan. Jumlah follow diparse dari teks output (`<N> akun`).

### Menu **Browser (noVNC)** — viewer browser automation

Menampilkan `https://browser.denrin.net/vnc.html` dalam iframe (override env
`VNC_URL`), plus tombol **Buka di tab baru** bila situs menolak di-embed.
Untuk login Facebook/Shopee/Refika/pr.social di browser CDP (`vo-agent-browser`).

## API job

```
GET  /api/jobs                  daftar jobdesk + status
GET  /api/jobs/{jid}            detail 1 jobdesk + riwayat run
POST /api/jobs/{jid}/run        jalankan job (body: {count?, mode?})
POST /api/jobs/{jid}/stop       hentikan run yang berjalan
GET  /api/jobs/{jid}/runs       riwayat eksekusi
GET  /api/jobs/{jid}/status     status service/timer
POST /api/jobs/{jid}/service    {action: start|stop|restart, unit}
GET  /api/jobs/{jid}/logs?unit=…&n=100
GET  /api/jobfile               isi + meta myjob.txt
PUT  /api/jobfile               simpan edit (body: {content})
GET  /api/jobfile/download      unduh myjob.txt
GET  /api/config                konfigurasi UI (URL noVNC)
GET  /api/shopee/info           antrian + jadwal 24 slot + posting-an Shopee
GET  /api/prsocial/history      pekerjaan PR.Social yang sudah dikerjakan
```

## Cara jalan

```bash
pip install -r requirements.txt
python3 app.py            # web: http://0.0.0.0:19000, gerbang: 11434
```

Login memakai `ADMIN_USER` / `ADMIN_PASS` dari `.env`.

## Panduan update ke server

Asumsi: repo sudah pernah di-clone di server (mis. `/home/vo/star-office-ui`,
sesuai lokasi `myjob.txt` di myjob.txt) dan panel dijalankan lewat systemd
user service `star-office-ui.service` atau manual.

### Update perubahan terbaru

```bash
# 1. masuk server lalu ke folder clone repo
cd /home/vo/star-office-ui          # sesuaikan dengan folder Anda

# 2. backup file lokal yang bisa berubah (myjob.txt/.env sering disetel di server)
cp myjob.txt /tmp/myjob.txt.bak && cp .env /tmp/env.bak

# 3. ambil perubahan terbaru dari GitHub (setelah PR di-merge ke main)
git pull

# 4. bila requirements.txt berubah
pip install -r requirements.txt     # atau: pip3 / venv masing-masing

# 5. restart layanan panel
systemctl --user restart star-office-ui.service
#   (cara manual: pkill -f "python3 app.py" ; nohup python3 app.py >/tmp/panel.log 2>&1 &)

# 6. verifikasi
curl -s http://127.0.0.1:19000/health    # harus merespons
# lalu buka http://<ip-server>:19000
```

> Jika `git pull` menolak karena `myjob.txt` / `.env` berubah lokal:
> `git checkout -- myjob.txt .env` setelah backup, lalu pull, lalu
> salin kembali penyesuaian Anda (atau commit perubahan server ke repo).

### Pertama kali deploy

```bash
git clone https://github.com/hajisnake/job-auto.git /home/vo/star-office-ui
cd /home/vo/star-office-ui
pip install -r requirements.txt
vi .env                      # ganti ADMIN_PASS!
python3 app.py
```

### Catatan konfigurasi penting

- `.env` utama: `PORT=19000`, `JOB_FILE=myjob.txt`, `ADMIN_USER`, `ADMIN_PASS`
- Lokasi script job sudah cocok dengan layout server (`/home/vo/star-office-ui/scripts/...`);
  bila beda, set `JOB1_SCRIPT` / `JOB2_SCRIPT` / `JOB3_SCRIPT`
- Menu Informasi Shopee membaca `SHOPEE_STATE_FILE`
  (default `/home/vo/virtual-office-data/shopee-share-state.json`) dan
  `SHOPEE_JADWAL_FILE` (default `/home/vo/star-office-ui/jadwal_shopee.txt`)
- Menu Browser menampilkan `VNC_URL` (default `https://browser.denrin.net/vnc.html`) —
  pastikan container `vo-agent-browser` + tunnel `cloudflared` jalan
- Menu Jobs (run/stop/service/log) butuh panel dijalankan dari sesi systemd user
  yang sama dengan timer job (`systemctl --user`)
