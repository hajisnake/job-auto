"""Den AI Panel — supermini admin panel (Starlette + uvicorn + xterm.js).

Target RAM: ~35-40 MB dengan uvicorn single worker.

Endpoint:
  GET  /                        -> halaman panel (login + SPA)
  POST /api/login|/api/logout   -> sesi admin (cookie httponly)
  GET  /api/overview            -> CPU/RAM/Disk/Swap + status layanan + statistik token
  GET|POST /api/keys            -> daftar / buat API key (kuota token)
  POST /api/keys/{id}/reset     -> reset pemakaian kuota
  DELETE /api/keys/{id}         -> hapus API key
  GET  /v1/models               -> OpenAI-compatible (butuh API key)
  POST /v1/chat/completions     -> proxy ke Ollama + pencatatan/pembatasan token
  WS   /ws/terminal             -> terminal bash di browser (butuh sesi admin)
"""
from __future__ import annotations

import asyncio
import fcntl
import json
import os
import pty
import re
import secrets
import shutil
import signal
import sqlite3
import struct
import subprocess
import termios
import time
from pathlib import Path

import httpx
import psutil
from starlette.applications import Starlette
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response, StreamingResponse
from starlette.routing import Route, WebSocketRoute
from starlette.staticfiles import StaticFiles
from starlette.websockets import WebSocket, WebSocketDisconnect

# --------------------------------------------------------------------------
# Konfigurasi
# --------------------------------------------------------------------------
BASE_DIR = Path(__file__).resolve().parent
ENV_PATH = BASE_DIR / ".env"
DB_PATH = Path(os.getenv("DB_PATH") or BASE_DIR / "data.db")
STATIC_DIR = BASE_DIR / "static"


def _load_env() -> None:
    """Muat .env sederhana (KEY=VALUE) tanpa dependensi tambahan."""
    if not ENV_PATH.exists():
        return
    for line in ENV_PATH.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        os.environ.setdefault(key.strip(), val.strip())


_load_env()

ADMIN_USER = os.getenv("ADMIN_USER", "admin")
ADMIN_PASS = os.getenv("ADMIN_PASS", "admin123")
OLLAMA_URL = os.getenv("OLLAMA_URL", "http://127.0.0.1:11434").rstrip("/")
OLLAMA_UNIT = os.getenv("OLLAMA_UNIT", "ollama")
ZEROCLAW_UNIT = os.getenv("ZEROCLAW_UNIT", "zeroclaw")

COOKIE_NAME = "den_session"
SESSION_TTL = 7 * 24 * 3600  # 7 hari
KEY_PREFIX = "sk-den-"
PANEL_VERSION = "1.3.0"

# Gerbang Ollama-compatible: listen di port default Ollama (11434) dan teruskan
# ke Ollama asli (OLLAMA_URL, dipindah ke 11435 oleh install.sh) — klien lama
# seperti Virtual Office tetap port default + tanpa API key, tapi tercatat.
GATEWAY_PORT = int(os.getenv("GATEWAY_PORT", "11434"))
GATEWAY_ENABLED = os.getenv("DEN_GATEWAY", "1") == "1"
GATEWAY_STATE = {"bound": False, "reason": ""}

_HOP_BY_HOP = {
    "connection", "keep-alive", "transfer-encoding", "te", "trailer",
    "proxy-authenticate", "proxy-authorization", "upgrade", "content-length",
}
_GATEWAY_LOG_PATHS = {
    "/api/chat", "/api/generate", "/api/embeddings",
    "/v1/chat/completions", "/v1/completions", "/v1/embeddings",
}
LOGIN_MAX_FAILS = 8          # percobaan gagal per IP dalam jendela 5 menit
LOGIN_WINDOW = 300

# Sesi admin di memori (panel single-process; restart = logout semua)
SESSIONS: dict[str, float] = {}
LOGIN_FAILS: dict[str, list[float]] = {}


# --------------------------------------------------------------------------
# Util: .env, DB, sesi, validasi
# --------------------------------------------------------------------------
def db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with db() as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(
            """CREATE TABLE IF NOT EXISTS api_keys (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                key TEXT UNIQUE NOT NULL,
                token_limit INTEGER NOT NULL DEFAULT 0,
                used_tokens INTEGER NOT NULL DEFAULT 0,
                max_per_req INTEGER NOT NULL DEFAULT 0,
                active INTEGER NOT NULL DEFAULT 1,
                created_at INTEGER NOT NULL
            )"""
        )
        conn.execute(
            """CREATE TABLE IF NOT EXISTS token_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                model TEXT NOT NULL,
                api_key_id INTEGER,
                prompt_tokens INTEGER NOT NULL DEFAULT 0,
                completion_tokens INTEGER NOT NULL DEFAULT 0,
                total_tokens INTEGER NOT NULL DEFAULT 0,
                created_at INTEGER NOT NULL
            )"""
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_token_logs_model ON token_logs(model)"
        )


init_db()


def _prune_sessions() -> None:
    now = time.time()
    for t in [t for t, exp in SESSIONS.items() if exp < now]:
        SESSIONS.pop(t, None)


def session_ok(token: str | None) -> bool:
    if not token:
        return False
    _prune_sessions()
    return token in SESSIONS


def require_auth(request: Request) -> None:
    if not session_ok(request.cookies.get(COOKIE_NAME)):
        raise HTTPException(status_code=401, detail="Unauthorized")


def client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def login_blocked(ip: str) -> bool:
    now = time.time()
    hits = [t for t in LOGIN_FAILS.get(ip, []) if now - t < LOGIN_WINDOW]
    LOGIN_FAILS[ip] = hits
    return len(hits) >= LOGIN_MAX_FAILS


def login_fail(ip: str) -> None:
    LOGIN_FAILS.setdefault(ip, []).append(time.time())


async def read_json(request: Request) -> dict:
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Body JSON tidak valid")
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Body JSON tidak valid")
    return body


def _as_int(val, default: int = 0) -> int:
    try:
        n = int(val)
    except (TypeError, ValueError):
        return default
    return max(0, n)


# --------------------------------------------------------------------------
# Status layanan & overview
# --------------------------------------------------------------------------
def systemctl_status(unit: str) -> str:
    try:
        r = subprocess.run(
            ["systemctl", "is-active", unit],
            capture_output=True,
            text=True,
            timeout=1.5,
        )
        return (r.stdout.strip() or "inactive") if r.returncode in (0, 1, 3) else "unknown"
    except Exception:
        return "unknown"


async def ollama_status(client: httpx.AsyncClient) -> str:
    """systemctl dulu; kalau tidak tersedia, probe HTTP Ollama."""
    st = systemctl_status(OLLAMA_UNIT)
    if st == "active":
        return st
    try:
        await client.get(f"{OLLAMA_URL}/api/version", timeout=1.5)
        return "active"
    except Exception:
        return "inactive" if st == "unknown" else st


def _read_int(path: Path) -> int | None:
    try:
        return int(path.read_text().strip())
    except Exception:
        return None


_PCI_VENDORS = {"0x1002": "AMD", "0x10de": "NVIDIA", "0x8086": "Intel"}


def merge_usage(usage_rows: dict, model_names: list[str]) -> dict:
    """Peta rekap token_logs → nama model Ollama.

    - kecocokan persis (`llama3.2:3b`)
    - log tanpa tag cocokkan ke `x:latest` (klien sering kirim `bge-m3`)
    - log tanpa tag dengan base unik (mis. `llama3.2` → `llama3.2:3b`)
    """
    out: dict = {n: {"reqs": 0, "pt": 0, "ct": 0, "tt": 0} for n in model_names}
    used: set[str] = set()

    for name in model_names:
        if not name:
            continue
        keys = [name]
        if name.endswith(":latest"):
            keys.append(name[: -len(":latest")])
        for k in keys:
            if k in usage_rows:
                used.add(k)
                r = usage_rows[k]
                out[name]["reqs"] += r["reqs"]
                out[name]["pt"] += r["pt"]
                out[name]["ct"] += r["ct"]
                out[name]["tt"] += r["tt"]

    # sisa log (nama tanpa tag) → pasangkan bila base-nya unik di daftar model
    for k, r in usage_rows.items():
        if k in used:
            continue
        base = k.split(":")[0]
        cands = [n for n in model_names if n and n.split(":")[0] == base]
        if len(cands) == 1:
            a = out[cands[0]]
            a["reqs"] += r["reqs"]
            a["pt"] += r["pt"]
            a["ct"] += r["ct"]
            a["tt"] += r["tt"]
            used.add(k)
    return out


def read_gpus(root: str = "/sys") -> list[dict]:
    """Deteksi GPU: AMD/Intel via sysfs (DRM + hwmon), NVIDIA via nvidia-smi.

    Aman dijalankan tanpa GPU (mengembalikan list kosong).
    `root` bisa diganti untuk pengujian dengan pohon sysfs palsu.
    """
    gpus: list[dict] = []
    seen_hw: set[str] = set()

    # 1) Kartu DRM: /sys/class/drm/cardN/device
    drm = Path(root) / "class" / "drm"
    if drm.exists():
        for card in sorted(drm.glob("card*")):
            if not re.fullmatch(r"card\d+", card.name):
                continue  # lewati renderD*, connector
            dev = card / "device"
            if not dev.exists():
                continue
            hwmon_dir = next(iter(sorted((dev / "hwmon").glob("hwmon*"))), None)
            name: str | None = None
            pct: int | None = None
            if hwmon_dir is not None:
                seen_hw.add(str(hwmon_dir.resolve()))
                try:
                    name = (hwmon_dir / "name").read_text().strip()
                except Exception:
                    name = None
                pct = _read_int(hwmon_dir / "gpu_busy_percent")
            # amdgpu mengekspos VRAM di root device, bukan di hwmon
            vram_total = _read_int(dev / "mem_info_vram_total")
            if vram_total is None and hwmon_dir is not None:
                vram_total = _read_int(hwmon_dir / "mem_info_vram_total")
            vram_used = _read_int(dev / "mem_info_vram_used")
            if vram_used is None and hwmon_dir is not None:
                vram_used = _read_int(hwmon_dir / "mem_info_vram_used")
            if name is None and pct is None and not vram_total:
                continue  # bukan GPU (kartu virtual tanpa metrik)
            vendor = ""
            try:
                vendor = _PCI_VENDORS.get((dev / "vendor").read_text().strip(), "")
            except Exception:
                pass
            if vendor == "NVIDIA" and pct is None and not vram_total:
                continue  # tanpa metrik — serahkan ke nvidia-smi (hindari dobel)
            base = name or "GPU"
            friendly = f"{vendor} {base} ({card.name})" if vendor else f"{base} ({card.name})"
            gpus.append(
                {
                    "name": friendly,
                    "pct": pct,
                    "vram_used_mb": (vram_used or 0) // 1048576 if vram_total else None,
                    "vram_total_mb": vram_total // 1048576 if vram_total else None,
                }
            )

    # 2) hwmon tingkat atas (/sys/class/hwmon) — kadang tidak menempel di DRM
    hwmon_class = Path(root) / "class" / "hwmon"
    if hwmon_class.exists():
        for hw in sorted(hwmon_class.glob("hwmon*")):
            if str(hw.resolve()) in seen_hw:
                continue
            pct = _read_int(hw / "gpu_busy_percent")
            vram_total = _read_int(hw / "mem_info_vram_total")
            if pct is None and not vram_total:
                continue
            try:
                name = (hw / "name").read_text().strip()
            except Exception:
                name = hw.name
            vram_used = _read_int(hw / "mem_info_vram_used")
            gpus.append(
                {
                    "name": name,
                    "pct": pct,
                    "vram_used_mb": (vram_used or 0) // 1048576 if vram_total else None,
                    "vram_total_mb": vram_total // 1048576 if vram_total else None,
                }
            )

    # NVIDIA
    if shutil.which("nvidia-smi"):
        try:
            r = subprocess.run(
                [
                    "nvidia-smi",
                    "--query-gpu=name,utilization.gpu,memory.used,memory.total",
                    "--format=csv,noheader,nounits",
                ],
                capture_output=True,
                text=True,
                timeout=2,
            )
            for line in r.stdout.splitlines():
                parts = [p.strip() for p in line.split(",")]
                if len(parts) != 4:
                    continue
                try:
                    gpus.append(
                        {
                            "name": parts[0],
                            "pct": int(parts[1]),
                            "vram_used_mb": int(parts[2]),
                            "vram_total_mb": int(parts[3]),
                        }
                    )
                except ValueError:
                    pass
        except Exception:
            pass

    return gpus


async def overview(request: Request) -> JSONResponse:
    require_auth(request)

    mem = psutil.virtual_memory()
    swp = psutil.swap_memory()
    dsk = psutil.disk_usage("/")
    # Sekali panggil per-core; total = rata-rata (sama dengan cpu_percent biasa)
    cores = await asyncio.to_thread(psutil.cpu_percent, 0.2, True)
    cpu_pct = round(sum(cores) / len(cores), 1) if cores else 0.0
    gpus = await asyncio.to_thread(read_gpus)
    load = os.getloadavg()
    uptime_s = int(time.time() - psutil.boot_time())
    panel_rss = psutil.Process(os.getpid()).memory_info().rss

    tags: list = []
    loaded: list = []
    async with httpx.AsyncClient(timeout=3.0) as client:
        ollama_st, zeroclaw_st = await asyncio.gather(
            ollama_status(client),
            asyncio.to_thread(systemctl_status, ZEROCLAW_UNIT),
        )
        try:
            tags = (await client.get(f"{OLLAMA_URL}/api/tags")).json().get("models", [])
        except Exception:
            pass
        try:
            loaded = (await client.get(f"{OLLAMA_URL}/api/ps")).json().get("models", [])
        except Exception:
            pass

    with db() as conn:
        rows = conn.execute(
            """SELECT model,
                      COUNT(*) AS reqs,
                      COALESCE(SUM(prompt_tokens), 0) AS pt,
                      COALESCE(SUM(completion_tokens), 0) AS ct,
                      COALESCE(SUM(total_tokens), 0) AS tt
               FROM token_logs GROUP BY model"""
        ).fetchall()
    usage_rows = {r["model"]: dict(r) for r in rows}
    model_names = [t.get("name") or t.get("model") or "" for t in tags]
    usage_map = merge_usage(usage_rows, model_names)
    totals = {
        "reqs": sum(v["reqs"] for v in usage_rows.values()),
        "pt": sum(v["pt"] for v in usage_rows.values()),
        "ct": sum(v["ct"] for v in usage_rows.values()),
        "tt": sum(v["tt"] for v in usage_rows.values()),
    }

    return JSONResponse(
        {
            "hostname": os.uname().nodename,
            "kernel": os.uname().release,
            "panel_version": PANEL_VERSION,
            "uptime_h": round(uptime_s / 3600, 1),
            "panel_rss_mb": round(panel_rss / 1048576, 1),
            "cpu_pct": cpu_pct,
            "cpu_cores": psutil.cpu_count(),
            "cores": cores,
            "gpus": gpus,
            "load": [round(x, 2) for x in load],
            "mem": {
                "used_gb": round(mem.used / 1e9, 2),
                "total_gb": round(mem.total / 1e9, 2),
                "pct": mem.percent,
            },
            "swap": {
                "used_gb": round(swp.used / 1e9, 2),
                "total_gb": round(swp.total / 1e9, 2),
                "pct": swp.percent,
            },
            "disk": {
                "used_gb": round(dsk.used / 1e9, 1),
                "total_gb": round(dsk.total / 1e9, 1),
                "pct": dsk.percent,
            },
            "services": {
                "ollama": ollama_st,
                "zeroclaw": zeroclaw_st,
                "gateway": _gateway_status(),
            },
            "models": tags,
            "loaded": loaded,
            "token_usage": usage_map,
            "token_total": totals,
        }
    )


# --------------------------------------------------------------------------
# Halaman & autentikasi
# --------------------------------------------------------------------------
async def index(request: Request) -> HTMLResponse:
    # no-store: pastikan update panel langsung terlihat tanpa hard-refresh
    return HTMLResponse(
        (STATIC_DIR / "index.html").read_text(encoding="utf-8"),
        headers={"Cache-Control": "no-store"},
    )


async def login(request: Request) -> JSONResponse:
    body = await read_json(request)
    username, password = body.get("username"), body.get("password")
    if not isinstance(username, str) or not username or not isinstance(password, str) or not password:
        raise HTTPException(status_code=400, detail="Username dan password wajib diisi")

    ip = client_ip(request)
    if login_blocked(ip):
        raise HTTPException(status_code=429, detail="Terlalu banyak percobaan, coba lagi nanti")
    ok = secrets.compare_digest(username, ADMIN_USER) and secrets.compare_digest(
        password, ADMIN_PASS
    )
    if not ok:
        login_fail(ip)
        await asyncio.sleep(0.3)  # perlambat brute-force tanpa memblokir event loop
        raise HTTPException(status_code=401, detail="Username atau password salah")
    LOGIN_FAILS.pop(ip, None)

    token = secrets.token_hex(24)
    SESSIONS[token] = time.time() + SESSION_TTL
    res = JSONResponse({"ok": True})
    res.set_cookie(
        COOKIE_NAME,
        token,
        httponly=True,
        samesite="lax",
        secure=request.url.scheme == "https",
        max_age=SESSION_TTL,
    )
    return res


async def logout(request: Request) -> JSONResponse:
    SESSIONS.pop(request.cookies.get(COOKIE_NAME, ""), None)
    res = JSONResponse({"ok": True})
    res.delete_cookie(COOKIE_NAME)
    return res


# --------------------------------------------------------------------------
# API key & kuota
# --------------------------------------------------------------------------
async def list_keys(request: Request) -> JSONResponse:
    require_auth(request)
    with db() as conn:
        rows = conn.execute("SELECT * FROM api_keys ORDER BY id DESC").fetchall()
    return JSONResponse([dict(r) for r in rows])


async def create_key(request: Request) -> JSONResponse:
    require_auth(request)
    body = await read_json(request)
    name = body.get("name")
    if not isinstance(name, str) or not name.strip() or len(name.strip()) > 64:
        raise HTTPException(status_code=400, detail="Nama key wajib diisi (maks 64 karakter)")
    new_key = KEY_PREFIX + secrets.token_hex(16)
    with db() as conn:
        conn.execute(
            """INSERT INTO api_keys (name, key, token_limit, max_per_req, created_at)
               VALUES (?, ?, ?, ?, ?)""",
            (
                name.strip(),
                new_key,
                _as_int(body.get("token_limit")),
                _as_int(body.get("max_per_req")),
                int(time.time()),
            ),
        )
    return JSONResponse({"ok": True, "key": new_key})


async def reset_key(request: Request) -> JSONResponse:
    require_auth(request)
    kid = int(request.path_params["kid"])
    with db() as conn:
        cur = conn.execute("UPDATE api_keys SET used_tokens = 0 WHERE id = ?", (kid,))
    if cur.rowcount == 0:
        raise HTTPException(status_code=404, detail="API key tidak ditemukan")
    return JSONResponse({"ok": True})


async def delete_key(request: Request) -> JSONResponse:
    require_auth(request)
    kid = int(request.path_params["kid"])
    with db() as conn:
        cur = conn.execute("DELETE FROM api_keys WHERE id = ?", (kid,))
    if cur.rowcount == 0:
        raise HTTPException(status_code=404, detail="API key tidak ditemukan")
    return JSONResponse({"ok": True})


# --------------------------------------------------------------------------
# Gateway OpenAI-compatible (proxy Ollama + kuota token)
# --------------------------------------------------------------------------
def v1_auth(authorization: str) -> sqlite3.Row:
    if authorization.lower().startswith("bearer "):
        token = authorization[7:].strip()
    else:
        token = authorization.strip()
    if not token:
        raise HTTPException(
            status_code=401,
            detail="API key diperlukan (Authorization: Bearer sk-den-...)",
        )
    with db() as conn:
        row = conn.execute(
            "SELECT * FROM api_keys WHERE key = ? AND active = 1", (token,)
        ).fetchone()
    if not row:
        raise HTTPException(status_code=403, detail="API key tidak valid atau nonaktif")
    if row["token_limit"] > 0 and row["used_tokens"] >= row["token_limit"]:
        raise HTTPException(
            status_code=429,
            detail=f"Kuota token habis ({row['used_tokens']}/{row['token_limit']})",
        )
    return row


def record_tokens(model: str, key_id: int | None, pt: int, ct: int) -> None:
    pt, ct = int(pt or 0), int(ct or 0)
    tt = pt + ct
    with db() as conn:
        conn.execute(
            """INSERT INTO token_logs
               (model, api_key_id, prompt_tokens, completion_tokens, total_tokens, created_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (model or "unknown", key_id, pt, ct, tt, int(time.time())),
        )
        if key_id and tt:
            conn.execute(
                "UPDATE api_keys SET used_tokens = used_tokens + ? WHERE id = ?",
                (tt, key_id),
            )


def maybe_auth(authorization: str | None) -> sqlite3.Row | None:
    """API key BERSIFAT OPSIONAL di gerbang 11434.

    Bila dikirim dan valid: pemakaian diatribusikan ke key + kuota diberlakukan.
    Bila tidak ada / tidak valid: diperlakukan seperti Ollama polos (tanpa kuota)
    agar klien lama (Virtual Office, dll) tetap jalan tanpa perubahan.
    """
    if not authorization:
        return None
    token = (
        authorization[7:].strip()
        if authorization.lower().startswith("bearer ")
        else authorization.strip()
    )
    if not token:
        return None
    with db() as conn:
        row = conn.execute(
            "SELECT * FROM api_keys WHERE key = ? AND active = 1", (token,)
        ).fetchone()
    if not row:
        return None
    if row["token_limit"] > 0 and row["used_tokens"] >= row["token_limit"]:
        raise HTTPException(
            status_code=429,
            detail=f"Kuota token habis ({row['used_tokens']}/{row['token_limit']})",
        )
    return row


async def v1_models(request: Request) -> JSONResponse:
    v1_auth(request.headers.get("authorization", ""))
    async with httpx.AsyncClient(timeout=5.0) as client:
        try:
            r = await client.get(f"{OLLAMA_URL}/v1/models")
        except httpx.HTTPError:
            raise HTTPException(status_code=502, detail="Ollama tidak terjangkau")
    return JSONResponse(r.json(), status_code=r.status_code)


async def v1_chat(request: Request) -> Response:
    krow = v1_auth(request.headers.get("authorization", ""))
    payload = await read_json(request)

    if krow["max_per_req"] > 0:
        req_max = _as_int(payload.get("max_tokens"), int(krow["max_per_req"])) or int(
            krow["max_per_req"]
        )
        payload["max_tokens"] = min(req_max, int(krow["max_per_req"]))

    model = payload.get("model", "") or "unknown"
    stream = bool(payload.get("stream"))
    if stream:
        payload.setdefault("stream_options", {})["include_usage"] = True

    client = httpx.AsyncClient(timeout=httpx.Timeout(180.0, connect=10.0))
    try:
        upstream_req = client.build_request(
            "POST", f"{OLLAMA_URL}/v1/chat/completions", json=payload
        )
        upstream = await client.send(upstream_req, stream=True)
    except httpx.HTTPError:
        await client.aclose()
        raise HTTPException(status_code=502, detail="Ollama tidak terjangkau")

    if not stream:
        body = await upstream.aread()
        await upstream.aclose()
        await client.aclose()
        try:
            data = json.loads(body)
        except Exception:
            return JSONResponse(
                {"error": {"message": "Respons upstream tidak valid"}},
                status_code=upstream.status_code or 502,
            )
        if isinstance(data, dict) and isinstance(data.get("usage"), dict):
            u = data["usage"]
            record_tokens(
                model, krow["id"], u.get("prompt_tokens", 0), u.get("completion_tokens", 0)
            )
        return JSONResponse(data, status_code=upstream.status_code)

    async def gen():
        try:
            async for line in upstream.aiter_lines():
                if line.startswith("data: ") and line != "data: [DONE]":
                    try:
                        chunk = json.loads(line[6:])
                        u = chunk.get("usage")
                        if isinstance(u, dict):
                            record_tokens(
                                model,
                                krow["id"],
                                u.get("prompt_tokens", 0),
                                u.get("completion_tokens", 0),
                            )
                    except Exception:
                        pass
                yield (line + "\n").encode()
        finally:
            await upstream.aclose()
            await client.aclose()

    return StreamingResponse(gen(), media_type="text/event-stream")


# --------------------------------------------------------------------------
# Gerbang Ollama-compatible (port 11434) — proxy transparan + pencatat token
# --------------------------------------------------------------------------
class _UsageSniffer:
    """Ekstrak metrik token dari stream respons Ollama (NDJSON & SSE).

    Respons native Ollama: baris JSON {"done": true, "prompt_eval_count",
    "eval_count"}. Respons OpenAI-compat: chunk berisi {"usage": {...}}.
    """

    def __init__(self, model: str, key_id: int | None) -> None:
        self.model = model or "unknown"
        self.key_id = key_id
        self._buf = b""
        self._logged = False

    def feed(self, chunk: bytes) -> None:
        if self._logged:
            return
        self._buf += chunk
        while b"\n" in self._buf:
            line, self._buf = self._buf.split(b"\n", 1)
            self._handle(line)
            if self._logged:
                self._buf = b""
                return
        if len(self._buf) > 4 * 1024 * 1024:  # jaga memori bila tanpa newline
            self._buf = b""

    def flush(self) -> None:
        if not self._logged and self._buf:
            self._handle(self._buf)
            self._buf = b""

    def _handle(self, line: bytes) -> None:
        s = line.strip()
        if not s:
            return
        if s.startswith(b"data:"):
            s = s[5:].strip()
        if s in (b"", b"[DONE]"):
            return
        try:
            obj = json.loads(s)
        except Exception:
            return
        if not isinstance(obj, dict):
            return
        pt = ct = None
        u = obj.get("usage")
        if isinstance(u, dict):
            pt = int(u.get("prompt_tokens") or 0)
            ct = int(u.get("completion_tokens") or 0)
        elif obj.get("done") is True:
            pt = int(obj.get("prompt_eval_count") or 0)
            ct = int(obj.get("eval_count") or 0)
        if pt is None:
            return
        self._logged = True
        try:
            record_tokens(str(obj.get("model") or self.model), self.key_id, pt, ct)
        except Exception:
            pass


async def gateway_proxy(request: Request) -> Response:
    """Teruskan SEMUA permintaan ke Ollama asli; catat token bila ada metrik."""
    krow = None
    try:
        krow = maybe_auth(request.headers.get("authorization"))
    except HTTPException as e:  # key valid tapi kuota habis
        return JSONResponse({"error": {"message": e.detail}}, status_code=e.status_code)

    body = await request.body()
    path = request.url.path
    qs = str(request.url.query)

    # OpenAI-compat streaming: paksa include_usage agar token terbaca
    if path in ("/v1/chat/completions", "/v1/completions") and body:
        try:
            payload = json.loads(body)
            if payload.get("stream"):
                so = payload.setdefault("stream_options", {})
                if not so.get("include_usage"):
                    so["include_usage"] = True
                    body = json.dumps(payload).encode()
        except Exception:
            pass

    model = ""
    if body and path in _GATEWAY_LOG_PATHS:
        try:
            model = json.loads(body).get("model") or ""
        except Exception:
            pass

    url = f"{OLLAMA_URL}{path}" + (f"?{qs}" if qs else "")
    headers = {
        k: v
        for k, v in request.headers.items()
        if k.lower() not in _HOP_BY_HOP and k.lower() != "host"
    }
    client = httpx.AsyncClient(timeout=httpx.Timeout(600.0, connect=10.0))
    try:
        upstream = await client.send(
            client.build_request(request.method, url, headers=headers, content=body),
            stream=True,
        )
    except httpx.HTTPError:
        await client.aclose()
        return JSONResponse(
            {"error": {"message": "Ollama tidak terjangkau"}}, status_code=502
        )

    sniffer = (
        _UsageSniffer(model, krow["id"] if krow else None)
        if path in _GATEWAY_LOG_PATHS
        else None
    )

    async def gen():
        try:
            async for chunk in upstream.aiter_bytes():
                if sniffer is not None:
                    sniffer.feed(chunk)
                yield chunk
            if sniffer is not None:
                sniffer.flush()
        finally:
            await upstream.aclose()
            await client.aclose()

    resp_headers = {
        k: v
        for k, v in upstream.headers.items()
        if k.lower() not in _HOP_BY_HOP
    }
    return StreamingResponse(gen(), status_code=upstream.status_code, headers=resp_headers)


def _gateway_status() -> str:
    if not GATEWAY_ENABLED:
        return "nonaktif"
    if GATEWAY_STATE["bound"]:
        return "aktif"
    reason = GATEWAY_STATE["reason"]
    return f"gagal ({reason})" if reason else "nonaktif"


# (gateway dibangun di akhir berkas — setelah http_exception_handler terdefinisi)


# --------------------------------------------------------------------------
# Terminal web (PTY + WebSocket)
# --------------------------------------------------------------------------
def _send_ws(ws: WebSocket, text: str) -> None:
    async def _safe():
        try:
            await ws.send_text(text)
        except Exception:
            pass

    asyncio.ensure_future(_safe())


async def _close_ws(ws: WebSocket) -> None:
    try:
        await ws.close()
    except Exception:
        pass


async def ws_terminal(ws: WebSocket) -> None:
    if not session_ok(ws.cookies.get(COOKIE_NAME)):
        await ws.close(code=1008)
        return
    await ws.accept()

    master_fd, slave_fd = pty.openpty()
    # Ukuran awal agar shell tidak mulai dengan 0x0
    fcntl.ioctl(master_fd, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 80, 0, 0))
    try:
        proc = subprocess.Popen(
            ["/bin/bash", "-l"],
            stdin=slave_fd,
            stdout=slave_fd,
            stderr=slave_fd,
            start_new_session=True,
            env={**os.environ, "TERM": "xterm-256color"},
            cwd=str(Path.home()),
        )
    finally:
        os.close(slave_fd)
    os.set_blocking(master_fd, False)

    loop = asyncio.get_running_loop()

    def on_readable() -> None:
        try:
            data = os.read(master_fd, 4096)
        except (BlockingIOError, InterruptedError):
            return
        except OSError:
            data = b""
        if not data:
            # Shell keluar -> tutup sesi
            try:
                loop.remove_reader(master_fd)
            except Exception:
                pass
            _send_ws(ws, "\r\n\x1b[33m[sesi berakhir]\x1b[0m\r\n")
            asyncio.ensure_future(_close_ws(ws))
            return
        _send_ws(ws, data.decode(errors="ignore"))

    loop.add_reader(master_fd, on_readable)

    try:
        while True:
            msg = await ws.receive_text()
            try:
                obj = json.loads(msg)
            except (ValueError, TypeError):
                obj = None
            if isinstance(obj, dict) and obj.get("type") == "resize":
                try:
                    cols = max(2, min(500, int(obj.get("cols", 80))))
                    rows = max(2, min(300, int(obj.get("rows", 24))))
                    fcntl.ioctl(
                        master_fd,
                        termios.TIOCSWINSZ,
                        struct.pack("HHHH", rows, cols, 0, 0),
                    )
                except (ValueError, OSError):
                    pass
            else:
                try:
                    os.write(master_fd, msg.encode())
                except OSError:
                    break
    except WebSocketDisconnect:
        pass
    finally:
        try:
            loop.remove_reader(master_fd)
        except Exception:
            pass
        if proc.poll() is None:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                await asyncio.wait_for(asyncio.to_thread(proc.wait), timeout=2)
            except Exception:
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                except Exception:
                    proc.kill()
        try:
            os.close(master_fd)
        except OSError:
            pass


# --------------------------------------------------------------------------
# Aplikasi
# --------------------------------------------------------------------------
async def http_exception_handler(request: Request, exc: HTTPException) -> JSONResponse:
    return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)


app = Starlette(
    debug=False,
    routes=[
        Route("/", index),
        Route("/api/login", login, methods=["POST"]),
        Route("/api/logout", logout, methods=["POST"]),
        Route("/api/overview", overview),
        Route("/api/keys", list_keys, methods=["GET"]),
        Route("/api/keys", create_key, methods=["POST"]),
        Route("/api/keys/{kid:int}/reset", reset_key, methods=["POST"]),
        Route("/api/keys/{kid:int}", delete_key, methods=["DELETE"]),
        Route("/v1/models", v1_models),
        Route("/v1/chat/completions", v1_chat, methods=["POST"]),
        WebSocketRoute("/ws/terminal", ws_terminal),
    ],
    exception_handlers={HTTPException: http_exception_handler},
)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

gateway = Starlette(
    routes=[
        Route(
            "/{path:path}",
            gateway_proxy,
            methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"],
        )
    ],
    exception_handlers={HTTPException: http_exception_handler},
)


# --------------------------------------------------------------------------
# Runner dua-port: web (8899) + gerbang Ollama (11434) dalam SATU proses
# --------------------------------------------------------------------------
def _upstream_is_gateway() -> bool:
    """Cegah self-proxy: OLLAMA_URL tidak boleh menunjuk ke port gerbang."""
    from urllib.parse import urlparse

    try:
        return urlparse(OLLAMA_URL).port == GATEWAY_PORT
    except Exception:
        return False


async def _run_gateway() -> None:
    import contextlib

    import uvicorn

    class _GatewayServer(uvicorn.Server):
        # sinyal ditangani server web; server gerbang jangan ikut menangkap
        def capture_signals(self):  # uvicorn >= 0.30
            return contextlib.nullcontext()

        def install_signal_handlers(self):  # uvicorn lama
            pass

    gw = _GatewayServer(
        uvicorn.Config(gateway, host="0.0.0.0", port=GATEWAY_PORT, log_level="warning")
    )
    try:
        GATEWAY_STATE["bound"] = True
        await gw.serve()
    except OSError as e:
        GATEWAY_STATE["bound"] = False
        GATEWAY_STATE["reason"] = f"port {GATEWAY_PORT}: {e.strerror or e}"
        print(
            f"[gerbang] {GATEWAY_STATE['reason']} — kemungkinan Ollama masih "
            f"memegang port {GATEWAY_PORT}. Jalankan ulang install.sh.",
            flush=True,
        )
    finally:
        GATEWAY_STATE["bound"] = False


if __name__ == "__main__":
    import asyncio as _asyncio

    import uvicorn as _uvicorn

    web_port = int(os.getenv("PORT", "8899"))
    gw_task = None

    async def _main() -> None:
        global gw_task
        if GATEWAY_ENABLED and _upstream_is_gateway():
            GATEWAY_STATE["reason"] = (
                f"OLLAMA_URL memakai port {GATEWAY_PORT} (milik gerbang sendiri)"
            )
            print(
                f"[gerbang] dilewati: {GATEWAY_STATE['reason']}. "
                "Atur OLLAMA_URL ke port Ollama asli (mis. 11435).",
                flush=True,
            )
        elif GATEWAY_ENABLED:
            gw_task = _asyncio.create_task(_run_gateway())
            await _asyncio.sleep(0.1)  # biarkan bind lebih dulu agar status akurat

        web = _uvicorn.Server(
            _uvicorn.Config(app, host="0.0.0.0", port=web_port, log_level="info")
        )
        try:
            await web.serve()
        finally:
            if gw_task is not None:
                gw_task.cancel()
                _asyncio.gather(gw_task, return_exceptions=True)

    _asyncio.run(_main())
