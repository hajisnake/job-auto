# Den AI Panel — Job Control (port 19000)

Panel admin ringan (Starlette + uvicorn, satu file `app.py`) untuk monitoring
server, gerbang Ollama-compatible, dan **kontrol jobdesk dari `myjob.txt`**.

## Analisis repo

| Komponen | Keterangan |
|---|---|
| `app.py` | Backend: auth sesi cookie, overview CPU/RAM/GPU, API key + kuota token (SQLite `data.db`), proxy Ollama, terminal web (PTY + WebSocket), **kontrol jobdesk** |
| `static/index.html` | SPA: menu Overview, **Jobs**, **File myjob.txt**, Terminal, Models & Tokens, API & Limits |
| `myjob.txt` | File jobdesk: 3 jobdesk + konfigurasi umum + tool pendukung + perintah cek cepat |
| `data.db` | SQLite: `api_keys`, `token_logs`, `job_runs` (riwayat eksekusi job) |
| `.env` | `ADMIN_USER`, `ADMIN_PASS`, `PORT`, `JOB_FILE`, `OLLAMA_URL`, unit systemd |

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
```

## Cara jalan

```bash
pip install -r requirements.txt
python3 app.py            # web: http://0.0.0.0:19000, gerbang: 11434
```

Login memakai `ADMIN_USER` / `ADMIN_PASS` dari `.env`.
