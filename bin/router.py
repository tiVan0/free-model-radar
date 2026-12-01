#!/usr/bin/env python3
"""free-model-radar — ROUTER auto-switch versi Jo (fase 2, opsional).

Ditulis dari NOL berdasarkan DESAIN yang dipetakan audit FreeToken-Bots
(~/workspace/x-research/freetoken-bots-audit-20261201.md) — BUKAN salinan
kode repo itu (repo tanpa file LICENSE, jadi tidak ada satu baris pun yang
disalin). Router ini memakai gerbang fail-closed + fungsi scan yang SAMA
dengan radar (modul `radar` di direktori yang sama) — tidak ada duplikasi
logika gerbang secara longgar.

Yang dilakukan server ini, hanya ini:
  - Endpoint OpenAI-compatible di 127.0.0.1 SAJA (port default 8788).
  - `assert_free` SEBELUM SETIAP hop: kandidat hanya dari daftar gratis
    katalog segar radar (keanggotaan + kesegaran <24 jam diperiksa ulang
    tiap hop); katalog basi = routing MENOLAK total (503).
  - Bersihkan request (strip field pemicu-bayar) + `provider.max_price = 0`.
  - Ranking + failover + cooldown (maks 6 percobaan/request; 429/402/5xx/
    timeout -> model gratis lain; 402 = blokir provider 1 jam; model
    berbayar -> 400; habis kandidat = 503; TIDAK ADA fallback berbayar).
  - Tolak Content-Length > 10 MB (perbaikan F5 audit).
  - Allowlist host DITEGAKKAN: upstream HANYA openrouter.ai (perbaikan F2).

KUNCI: key OpenRouter TIDAK PERNAH ada di file/log/skill/memory ini.
Tiap hop upstream mengambil surrogate `hsurr:` segar lewat
`dynamic_credentials.add_surrogate_to_request()` (mekanisme konektor
custom.openrouter / Secure Vault) — yang dipegang proses ini hanya
surrogate, BUKAN key asli; Sentinel menukar surrogate jadi key asli
hanya pada request terdaftar ke openrouter.ai. Surrogate tidak pernah
dicetak/di-log/disimpan. Tidak ada `keys.env`, tidak ada `ftb setup`.

BATASAN (dibaca sebelum memakai):
  - HANYA untuk tugas pendamping/RINGAN (tulis, ringkas, terjemah, tool
    kecil). BUKAN pengganti trio (Regolo/Kilo/packet.ai) — trio tetap
    3 otak berbeda yang sudah dikalibrasi; auto-switch "model apa saja
    yang gratis" akan merusak disiplin itu.
  - TIDAK ada streaming (stream:true -> 400). TIDAK ada Responses API.
  - Model Zen TIDAK PERNAH masuk jalur router (client-only, aturan resmi).
  - Data sensitif TIDAK BOLEH lewat router ini (rute gratis boleh di-log
    upstream). Sensitif tetap HANYA ke Groq.
  - Server ini tidak jalan sendiri terus-menerus: jalankan saat dibutuhkan
    (`python3 router.py`), atau biarkan cron Jo yang membutuhkannya.

Penggunaan:
  python3 router.py [--state-dir DIR] [--port 8788] [--no-refresh]
                    [--pid-file FILE]  # default <state-dir>/router.pid
                    [--override-upstream-url URL]  # TEST ONLY, loopback saja
  Berhenti yang AMAN: python3 bin/stop-router.py  (memakai PID file).
  JANGAN mematikan router dengan `pgrep -f router.py` / `pkill -f router.py`:
  pola itu cocok dengan SHELL WRAPPER yang menjalankan router (baris
  `/bin/bash --norc ... router.py ...`), bukan proses python router —
  kill berbasis pola bisa membunuh shell yang salah dan membiarkan server
  tetap jalan di port 8788 (terverifikasi live 1 Des 2026).
  Env: JO_ROUTER_KEY (bila di-set, klien wajib kirim
  `Authorization: Bearer <key>` yang dicocokkan hmac.compare_digest).

Stdlib-only (Python >= 3.9) + SATU import konektor (dynamic_credentials,
pola yang sama dipakai helper openrouter_chat.py).
"""
import argparse
import hashlib
import hmac
import http.client
import json
import os
import re
import signal
import socket
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import radar  # noqa: E402  (gerbang fail-closed + scan katalog, dipakai bersama)

sys.path.insert(0, "/opt/muse/skills/custom-connector-setup/bin")
from dynamic_credentials import add_surrogate_to_request  # noqa: E402

try:
    from zoneinfo import ZoneInfo
    LOCAL_TZ = ZoneInfo("Asia/Jakarta")
except Exception:  # pragma: no cover
    LOCAL_TZ = timezone(timedelta(hours=7))

VERSION = "2.1.0"
HOST = "127.0.0.1"  # hard-coded loopback — listen non-loopback TIDAK MUNGKIN
DEFAULT_PORT = 8788
UPSTREAM_BASE = "https://openrouter.ai/api/v1"
UPSTREAM_CHAT_URL = UPSTREAM_BASE + "/chat/completions"
ALLOWED_UPSTREAM_HOSTS = {"openrouter.ai"}

MAX_BODY_BYTES = 10 * 1024 * 1024  # F5: tolak body > 10 MB
MAX_ATTEMPTS = 6
STALE_HOURS = 24
REFRESH_SECONDS = 6 * 3600  # refresh katalog tiap 6 jam (seperti desain audit)
MIN_CONTEXT = 32000

# Field yang bisa memicu fitur berbayar — di-strip sebelum diteruskan.
STRIP_FIELDS = {
    "models", "provider", "plugins", "route", "transforms",
    "web_search_options", "preset", "service_tier", "prediction",
}

BROWSER_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
)


def _now():
    return datetime.now(LOCAL_TZ)


def _parse_iso(text):
    if not text or not isinstance(text, str):
        return None
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def _iso(dt):
    return dt.isoformat() if dt else None


# ---------------------------------------------------------------- state (0600)
class RouterState:
    """Cooldown model + blokir provider + pemakaian. Disimpan atomik 0600.

    TIDAK PERNAH menyimpan key/surrogate — hanya kunci model, timestamp,
    dan hitungan. File ini aman dibaca siapa pun tanpa membocorkan apa pun.
    """

    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        self.data = {
            "version": VERSION,
            "provider_blocked_until": None,
            "model_cooldowns": {},   # key model -> ISO sampai kapan
            "model_failures": {},    # key model -> jumlah gagal
            "usage": {"date": _now().date().isoformat(),
                      "requests": 0, "success": 0, "failed": 0},
        }
        self._load()

    def _load(self):
        if os.path.exists(self.path):
            try:
                with open(self.path, "r", encoding="utf-8") as fh:
                    loaded = json.load(fh)
                if isinstance(loaded, dict):
                    self.data.update(loaded)
                    # Stempel versi kode yang berjalan — jangan biarkan
                    # state lama (mis. 2.0.0) mengaku sebagai versi kini.
                    self.data["version"] = VERSION
            except Exception:
                pass  # state rusak -> mulai dari nol (fail-safe, bukan crash)

    def save(self):
        directory = os.path.dirname(self.path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=directory or ".", prefix=".tmp-",
                                   suffix=".json")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(self.data, fh, indent=2, ensure_ascii=False,
                          sort_keys=True)
                fh.write("\n")
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def provider_blocked(self):
        until = _parse_iso(self.data.get("provider_blocked_until"))
        return bool(until and until > _now())

    def block_provider(self, seconds):
        with self.lock:
            self.data["provider_blocked_until"] = _iso(
                _now() + timedelta(seconds=seconds))
            self.save()

    def cool_model(self, key, seconds):
        with self.lock:
            self.data.setdefault("model_cooldowns", {})[key] = _iso(
                _now() + timedelta(seconds=seconds))
            self.data.setdefault("model_failures", {})[key] = \
                self.data.get("model_failures", {}).get(key, 0) + 1
            self.save()

    def model_cooled(self, key):
        until = _parse_iso(self.data.get("model_cooldowns", {}).get(key))
        return bool(until and until > _now())

    def model_failures(self, key):
        return self.data.get("model_failures", {}).get(key, 0)

    def record(self, ok):
        with self.lock:
            today = _now().date().isoformat()
            usage = self.data.setdefault("usage", {})
            if usage.get("date") != today:
                usage.update({"date": today, "requests": 0,
                              "success": 0, "failed": 0})
            usage["requests"] += 1
            usage["success" if ok else "failed"] += 1
            self.save()

    def snapshot(self):
        with self.lock:
            return json.loads(json.dumps(self.data))


# ---------------------------------------------------------------- katalog segar
def load_free_catalog(state_dir):
    """Baca catalog.json radar. Kembalikan (free_models, checked_at, error).

    free_models: list dict ternormalisasi radar (key/id/name/context_length/
    tools/expires/client_only). error != None berarti katalog tidak bisa
    dipakai sebagai dasar routing (hilang/rusak/basi).
    """
    path = os.path.join(state_dir, "catalog.json")
    try:
        with open(path, "r", encoding="utf-8") as fh:
            catalog = json.load(fh)
    except (OSError, ValueError) as exc:
        return [], None, "catalog tidak bisa dibaca: %s" % exc
    block = (catalog.get("providers") or {}).get("openrouter") or {}
    checked = _parse_iso(block.get("checked_at"))
    if not checked:
        return [], None, "catalog tanpa checked_at (belum pernah scan OK)"
    age_h = (_now() - checked).total_seconds() / 3600.0
    if age_h > STALE_HOURS:
        return [], checked, "catalog basi (%.1f jam, batas %d jam)" % (
            age_h, STALE_HOURS)
    models = [m for m in (block.get("models") or [])
              if isinstance(m, dict) and not m.get("client_only")]
    return models, checked, None


def assert_free(model_id, free_models):
    """Gerbang per-hop: model harus ada di daftar gratis katalog segar.

    Bukan sekadar akhiran ':free' — daftar ini sendiri adalah OUTPUT
    gerbang radar (radar.openrouter_is_free: ':free' + semua harga persis 0)
    pada katalog mentah. Model yang tidak ada di daftar = tidak terverifikasi
    gratis = DITOLAK (fail-closed).
    """
    if not isinstance(model_id, str) or not model_id:
        return False
    ids = {m.get("id") for m in free_models}
    return model_id in ids


def _param_billions(model_id):
    """Heuristik SORTING SAJA (bukan keputusan keamanan): parse '550b' dari id."""
    m = re.search(r"(\d+(?:\.\d+)?)\s*b\b", (model_id or "").lower())
    try:
        return float(m.group(1)) if m else 0.0
    except ValueError:
        return 0.0


def rank_candidates(free_models, state, need_tools=False,
                    est_tokens=0, prefer=()):
    """Urutkan kandidat gratis: prefer -> gagal paling sedikit ->
    parameter >=100B dulu -> konteks lebih panjang -> id (stabil)."""
    cands = []
    for m in free_models:
        mid = m.get("id", "")
        if state.model_cooled("openrouter/" + mid):
            continue
        if need_tools and not m.get("tools"):
            continue
        ctx = m.get("context_length")
        if isinstance(ctx, (int, float)):
            need = max(MIN_CONTEXT, int(est_tokens * 1.1) + 1024)
            if ctx < need:
                continue
        cands.append(m)
    prefer_l = [p.lower() for p in prefer]

    def sort_key(m):
        mid = m.get("id", "")
        key = "openrouter/" + mid
        in_prefer = 0
        for i, p in enumerate(prefer_l):
            if p in mid.lower():
                in_prefer = -100 + i
                break
        big = 1 if _param_billions(mid) >= 100 else 0
        ctx = m.get("context_length") or 0
        return (in_prefer, state.model_failures(key), -big, -ctx, mid)

    return sorted(cands, key=sort_key)


# ---------------------------------------------------------------- upstream
class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise RuntimeError("redirect refused, verify the endpoint")


def _clean_payload(body, model_id):
    """Strip field pemicu-bayar + paksa model kandidat + max_price 0.

    CATATAN (terverifikasi live 1 Des 2026, probe pertama): OpenRouter
    MENOLAK `provider.max_price = 0` (angka) dengan 400 "expected object,
    received number" — bentuk yang benar adalah OBJEK berisi harga maksimum
    per unit sebagai STRING. Desain audit (FTB `routing.py:237-239`) memakai
    bentuk angka dari dokumentasi — bentuk itu SALAH di API live; inilah
    risiko F3 yang diperingatkan audit, dan probe inilah yang menangkapnya.
    """
    out = {k: v for k, v in body.items() if k not in STRIP_FIELDS}
    out.pop("stream", None)  # streaming tidak didukung v1 (ditolak di atas)
    out["model"] = model_id
    out["provider"] = {"max_price": {"prompt": "0", "completion": "0",
                                     "image": "0", "audio": "0",
                                     "request": "0"}}
    return out


def _post_upstream(url, payload, use_surrogate, timeout=180):
    """POST chat completions ke upstream. Kembalikan (status, headers, body).

    Surrogate diambil SEGAR tiap hop via add_surrogate_to_request — tidak
    pernah di-cache, tidak pernah dicetak, tidak pernah disimpan. Bila
    override loopback dipakai (TEST ONLY), tanpa auth sama sekali.
    """
    data = json.dumps(payload).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "User-Agent": BROWSER_UA,
        "HTTP-Referer": "https://coarena.ai/",
        "X-Title": "Muse",
    }
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    if use_surrogate:
        parsed = urllib.parse.urlparse(url)
        host = (parsed.hostname or "").lower()
        if host not in ALLOWED_UPSTREAM_HOSTS:
            raise ValueError("host upstream tidak diizinkan: %s" % host)
        add_surrogate_to_request(req, "custom.openrouter",
                                 allowed_hosts=list(ALLOWED_UPSTREAM_HOSTS))
    try:
        with urllib.request.build_opener(NoRedirect()).open(
                req, timeout=timeout) as resp:
            return resp.status, dict(resp.headers.items()), resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers.items()), exc.read()
    except (urllib.error.URLError, http.client.HTTPException,
            TimeoutError, ConnectionError, OSError) as exc:
        raise RuntimeError("upstream tidak terjangkau: %s: %s"
                           % (type(exc).__name__, exc))


def classify_status(status, body_text):
    """Klasifikasi respons upstream -> ('ok'|'retry_model'|'block_provider'|
    'client_error'|'auth_error', cooldown_seconds)."""
    if status == 200:
        return "ok", 0
    if status == 400:
        return "client_error", 0
    if status in (401, 403):
        return "auth_error", 0
    if status == 404:
        return "retry_model", 3600  # model hilang dari upstream
    if status == 402:
        return "block_provider", 3600  # saldo negatif — level akun, bukan model
    if status == 429:
        low = (body_text or "").lower()
        if "free-models-per-day" in low or "per-day" in low:
            return "block_provider", 86400  # sampai tengah malam UTC (cap hari)
        if "free-models-per-min" in low or "per-min" in low:
            return "block_provider", 60
        return "retry_model", 300
    if status >= 500:
        return "retry_model", 60
    return "retry_model", 60


# ---------------------------------------------------------------- dispatch
def dispatch(body, state, state_dir, chat_url, use_surrogate, prefer=()):
    """Satu request chat: pilih kandidat, assert_free tiap hop, failover.

    Kembalikan (http_status, headers_dict, body_bytes).
    """
    free_models, checked_at, catalog_error = load_free_catalog(state_dir)
    if catalog_error:
        return (503, {},
                json.dumps({"error": {"message": "routing ditolak: %s. "
                            "Jalankan radar.py untuk memperbarui katalog."
                            % catalog_error, "type": "catalog_stale",
                            "code": "catalog_stale"}}).encode("utf-8"))
    if state.provider_blocked():
        until = state.data.get("provider_blocked_until")
        return (503, {},
                json.dumps({"error": {"message": "provider diblokir sampai %s "
                            "(429/402 sebelumnya)." % until,
                            "type": "provider_blocked",
                            "code": "provider_blocked"}}).encode("utf-8"))

    requested = body.get("model") or "auto"
    need_tools = bool(body.get("tools"))
    est_tokens = 0
    try:
        text = " ".join(
            str(m.get("content", "")) for m in body.get("messages", [])
            if isinstance(m, dict))
        est_tokens = max(1, len(text) // 4)
    except Exception:
        est_tokens = 0

    if requested in ("auto", "openrouter/free"):
        pinned = None
    elif isinstance(requested, str) and requested.endswith(":free"):
        # Model bernama: harus ada di katalog gratis segar (fail-closed).
        if not assert_free(requested, free_models):
            return (400, {},
                    json.dumps({"error": {"message": "model '%s' tidak ada "
                                "di daftar gratis katalog segar — ditolak "
                                "(bukan fallback diam-diam)."
                                % requested,
                                "type": "model_not_free",
                                "code": "model_not_free"}}).encode("utf-8"))
        pinned = requested
    else:
        # ID tanpa ':free' = varian berbayar (atau tidak dikenal) -> 400.
        return (400, {},
                json.dumps({"error": {"message": "model '%s' bukan model "
                            "gratis (tidak berakhir ':free') — ditolak."
                            % requested,
                            "type": "model_not_free",
                            "code": "model_not_free"}}).encode("utf-8"))

    ranked = rank_candidates(free_models, state, need_tools=need_tools,
                             est_tokens=est_tokens, prefer=prefer)
    if pinned:
        # Pinned dulu, lalu kandidat lain sebagai fallback.
        ranked = ([m for m in free_models if m.get("id") == pinned]
                  + [m for m in ranked if m.get("id") != pinned])
    if not ranked:
        return (503, {},
                json.dumps({"error": {"message": "tidak ada kandidat gratis "
                            "yang memenuhi syarat (semua cooling / konteks "
                            "tidak cukup).", "type": "no_candidate",
                            "code": "no_candidate"}}).encode("utf-8"))

    attempts = 0
    last_error = None
    for cand in ranked[:MAX_ATTEMPTS]:
        mid = cand.get("id", "")
        # assert_free DIULANG tiap hop terhadap katalog segar di disk.
        fresh, _, cat_err = load_free_catalog(state_dir)
        if cat_err:
            return (503, {},
                    json.dumps({"error": {"message": "routing ditolak di "
                                "tengah jalan: %s" % cat_err,
                                "type": "catalog_stale",
                                "code": "catalog_stale"}}).encode("utf-8"))
        if not assert_free(mid, fresh):
            continue  # model tidak lagi gratis -> lewati, JANGAN panggil
        payload = _clean_payload(body, mid)
        attempts += 1
        try:
            status, headers, raw = _post_upstream(chat_url, payload,
                                                  use_surrogate)
        except RuntimeError as exc:
            state.cool_model("openrouter/" + mid, 60)
            last_error = str(exc)
            continue
        body_text = raw.decode("utf-8", "replace")
        kind, cooldown = classify_status(status, body_text)
        if kind == "ok":
            state.record(True)
            out_headers = {"x-jo-model": mid,
                           "x-jo-attempts": str(attempts)}
            return status, out_headers, raw
        if kind == "client_error":
            state.record(False)
            return status, {}, raw  # kesalahan request: JANGAN retry model lain
        if kind == "auth_error":
            state.record(False)
            return (503, {},
                    json.dumps({"error": {"message": "upstream menolak kredensial "
                                "(HTTP %d). Periksa konektor custom.openrouter."
                                % status, "type": "upstream_auth",
                                "code": "upstream_auth"}}).encode("utf-8"))
        if kind == "block_provider":
            state.block_provider(cooldown)
            state.record(False)
            return (503, {},
                    json.dumps({"error": {"message": "provider diblokir %d "
                                "detik (HTTP %d dari upstream)."
                                % (cooldown, status),
                                "type": "provider_blocked",
                                "code": "provider_blocked"}}).encode("utf-8"))
        # retry_model: dinginkan model ini, coba kandidat berikutnya.
        state.cool_model("openrouter/" + mid, cooldown)
        last_error = "HTTP %d dari model %s" % (status, mid)
    state.record(False)
    return (503, {},
            json.dumps({"error": {"message": "semua kandidat gratis gagal "
                        "(%d percobaan). Terakhir: %s. Tidak ada fallback "
                        "berbayar." % (attempts, last_error or "?"),
                        "type": "all_candidates_failed",
                        "code": "all_candidates_failed"}}).encode("utf-8"))


# ---------------------------------------------------------------- server
class RouterHandler(BaseHTTPRequestHandler):
    server_version = "JoRouter/2.1.0"
    protocol_version = "HTTP/1.1"

    # -- util ---------------------------------------------------------
    def log_message(self, fmt, *args):  # noqa: A003 - override stdlib
        # Log ke stderr TANPA header/body (tidak ada key/surrogate/prompt).
        sys.stderr.write("[%s] %s\n" % (_now().isoformat(), fmt % args))
        sys.stderr.flush()

    def _send_json(self, status, obj, extra_headers=None):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _send_raw(self, status, content_type, data, extra_headers=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _check_router_key(self):
        expected = self.server.router_key
        if not expected:
            return True  # tanpa key lokal: loopback-only adalah pengamannya
        got = self.headers.get("Authorization") or ""
        if not got.startswith("Bearer "):
            return False
        return hmac.compare_digest(got[7:], expected)

    def _read_body(self):
        """Baca body dengan batas 10 MB (F5). Kembalikan bytes atau None+status."""
        length = self.headers.get("Content-Length")
        if length is None:
            # Tanpa Content-Length: baca sampai 10 MB lalu tolak bila lebih.
            chunks, total = [], 0
            while True:
                chunk = self.rfile.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_BODY_BYTES:
                    return None, 413
                chunks.append(chunk)
            return b"".join(chunks), None
        try:
            n = int(length)
        except ValueError:
            return None, 400
        if n < 0:
            return None, 400
        if n > MAX_BODY_BYTES:
            return None, 413
        return self.rfile.read(n), None

    # -- rute ---------------------------------------------------------
    def do_GET(self):  # noqa: N802 - stdlib name
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/health":
            self._send_json(200, {"ok": True, "router": "jo-router",
                                  "version": VERSION})
            return
        if parsed.path == "/v1/models":
            free_models, _, err = load_free_catalog(self.server.state_dir)
            if err:
                self._send_json(503, {"error": {"message": err,
                                                "type": "catalog_stale"}})
                return
            data = [{"id": "auto", "object": "model",
                     "owned_by": "jo-router",
                     "description": "pilih otomatis model gratis terbaik"}]
            for m in sorted(free_models, key=lambda x: x.get("id", "")):
                data.append({"id": m.get("id"), "object": "model",
                             "owned_by": "openrouter",
                             "context_length": m.get("context_length"),
                             "tools": bool(m.get("tools"))})
            self._send_json(200, {"object": "list", "data": data})
            return
        if parsed.path == "/router/status":
            snap = self.server.state.snapshot()
            free_models, _, err = load_free_catalog(self.server.state_dir)
            self._send_json(200, {
                "ok": err is None,
                "catalog_error": err,
                "free_openrouter_models": len(free_models),
                "provider_blocked": self.server.state.provider_blocked(),
                "provider_blocked_until":
                    snap.get("provider_blocked_until"),
                "cooled_models": snap.get("model_cooldowns", {}),
                "usage_today": snap.get("usage", {}),
            })
            return
        self._send_json(404, {"error": {"message": "tidak dikenal",
                                        "type": "not_found"}})

    def do_POST(self):  # noqa: N802 - stdlib name
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path != "/v1/chat/completions":
            self._send_json(404, {"error": {"message": "tidak dikenal",
                                            "type": "not_found"}})
            return
        if not self._check_router_key():
            self._send_json(401, {"error": {"message": "router key tidak valid",
                                            "type": "unauthorized"}})
            return
        raw, err_status = self._read_body()
        if err_status:
            self._send_json(err_status, {"error": {
                "message": "body terlalu besar (>10 MB)"
                if err_status == 413 else "Content-Length tidak valid",
                "type": "bad_request"}})
            return
        try:
            body = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            self._send_json(400, {"error": {"message": "body bukan JSON valid",
                                            "type": "bad_request"}})
            return
        if not isinstance(body, dict) or not body.get("messages"):
            self._send_json(400, {"error": {
                "message": "butuh field 'messages' (OpenAI chat completions)",
                "type": "bad_request"}})
            return
        if body.get("stream") is True:
            self._send_json(400, {"error": {
                "message": "streaming tidak didukung router v1 — pakai "
                           "stream:false (failover tidak mungkin setelah "
                           "stream dimulai).",
                "type": "unsupported"}})
            return
        # Header Authorization klien TIDAK PERNAH diteruskan ke upstream.
        status, headers, resp_body = dispatch(
            body, self.server.state, self.server.state_dir,
            self.server.chat_url, self.server.use_surrogate,
            prefer=self.server.prefer)
        ctype = "application/json"
        self._send_raw(status, ctype, resp_body, extra_headers=headers)


class RouterServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr, handler, state, state_dir, chat_url,
                 use_surrogate, prefer, router_key):
        super().__init__(addr, handler)
        self.state = state
        self.state_dir = state_dir
        self.chat_url = chat_url
        self.use_surrogate = use_surrogate
        self.prefer = prefer
        self.router_key = router_key


def _refresh_loop(state_dir, stop_event, override_openrouter=None,
                  override_zen=None):
    """Refresh katalog tiap 6 jam via radar.run (best effort)."""
    while not stop_event.wait(REFRESH_SECONDS):
        try:
            radar.run(state_dir=state_dir,
                      override_openrouter=override_openrouter,
                      override_zen=override_zen)
            sys.stderr.write("[%s] katalog di-refresh (6 jam)\n"
                             % _now().isoformat())
            sys.stderr.flush()
        except Exception as exc:  # noqa: BLE001 - refresh gagal = data, bukan crash
            sys.stderr.write("[%s] refresh katalog gagal: %s\n"
                             % (_now().isoformat(), exc))
            sys.stderr.flush()


# ---------------------------------------------------------------- PID file
def _pid_is_router(pid):
    """True bila /proc/<pid>/cmdline mengandung 'router.py'.

    Inilah satu-satunya cara membedakan proses python router dari shell
    wrapper-nya: `pgrep -f router.py` cocok dengan KEDUANYA (wrapper
    `/bin/bash --norc ... router.py ...` mengandung string yang sama),
    jadi pola pgrep/pkill TIDAK BOLEH dipakai untuk mematikan router.
    """
    try:
        with open("/proc/%d/cmdline" % pid, "rb") as fh:
            cmdline = fh.read().decode("utf-8", "replace")
    except (OSError, ValueError):
        return False
    return "router.py" in cmdline


def _read_pid_file(path):
    """Baca PID dari file. Kembalikan int, atau None bila hilang/rusak."""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return int(fh.read().strip())
    except (OSError, ValueError):
        return None


def _write_pid_file(path):
    """Tulis PID proses ini (0600). Kembalikan True bila berhasil."""
    try:
        directory = os.path.dirname(path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=directory or ".", prefix=".pid-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write("%d\n" % os.getpid())
            os.chmod(tmp, 0o600)
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        return True
    except OSError as exc:
        sys.stderr.write("[%s] GAGAL menulis PID file %s: %s\n"
                         % (_now().isoformat(), path, exc))
        return False


def _remove_pid_file(path):
    try:
        os.unlink(path)
    except OSError:
        pass


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Router auto-switch Jo (localhost, hanya model gratis).")
    parser.add_argument("--state-dir", default=os.path.expanduser(
        "~/workspace/x-research/free-model-radar"),
        help="direktori state radar (catalog.json)")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--no-refresh", action="store_true",
                        help="jangan refresh katalog berkala (untuk pengujian)")
    parser.add_argument("--pid-file", default=None,
                        help="file PID (default <state-dir>/router.pid); "
                             "dipakai bin/stop-router.py untuk mematikan "
                             "server dengan aman")
    parser.add_argument("--override-upstream-url", default=None,
                        help="TEST ONLY: ganti upstream. HANYA diizinkan ke "
                             "loopback (mock lokal); host lain DITOLAK.")
    parser.add_argument("--override-openrouter-url", default=None,
                        help="TEST ONLY: ganti URL katalog OpenRouter untuk "
                             "scan awal/refresh (diteruskan ke radar.run).")
    parser.add_argument("--override-zen-url", default=None,
                        help="TEST ONLY: ganti URL katalog Zen untuk scan "
                             "awal/refresh (diteruskan ke radar.run).")
    parser.add_argument("--prefer", default="",
                        help="daftar preferensi model dipisah koma (substring)")
    args = parser.parse_args(argv)

    state_dir = args.state_dir
    os.makedirs(state_dir, exist_ok=True)
    pid_file = args.pid_file or os.path.join(state_dir, "router.pid")
    existing = _read_pid_file(pid_file)
    if existing is not None and _pid_is_router(existing):
        sys.stderr.write("[%s] router SUDAH jalan (PID %d, PID file %s) — "
                         "tolak start kedua. Matikan dulu dengan "
                         "bin/stop-router.py.\n"
                         % (_now().isoformat(), existing, pid_file))
        return 1
    if existing is not None:
        # PID file basi (proses mati / bukan router) — buang, jangan timpa
        # diam-diam tanpa jejak.
        sys.stderr.write("[%s] PID file basi (PID %d tidak lagi router) — "
                         "dihapus, start dilanjutkan.\n"
                         % (_now().isoformat(), existing))
        _remove_pid_file(pid_file)
    state = RouterState(os.path.join(state_dir, "router-state.json"))

    chat_url = UPSTREAM_CHAT_URL
    use_surrogate = True
    if args.override_upstream_url:
        parsed = urllib.parse.urlparse(args.override_upstream_url)
        host = (parsed.hostname or "").lower()
        if host not in ("127.0.0.1", "::1", "localhost"):
            parser.error("override upstream HANYA ke loopback (mock lokal)")
        if parsed.scheme not in ("http", "https"):
            parser.error("override upstream harus http/https loopback")
        chat_url = args.override_upstream_url
        use_surrogate = False  # mock lokal tidak butuh auth

    # Startup: katalog harus segar; bila basi/hilang, coba scan sekali.
    _, _, err = load_free_catalog(state_dir)
    if err:
        sys.stderr.write("[%s] katalog awal bermasalah (%s) — mencoba scan "
                         "sekali via radar...\n" % (_now().isoformat(), err))
        try:
            radar.run(state_dir=state_dir,
                      override_openrouter=args.override_openrouter_url,
                      override_zen=args.override_zen_url)
        except Exception as exc:  # noqa: BLE001
            sys.stderr.write("[%s] scan awal gagal: %s (server tetap jalan; "
                             "routing akan 503 sampai katalog segar)\n"
                             % (_now().isoformat(), exc))

    router_key = os.environ.get("JO_ROUTER_KEY") or ""
    server = RouterServer(
        (HOST, args.port), RouterHandler, state, state_dir, chat_url,
        use_surrogate,
        prefer=[p.strip() for p in args.prefer.split(",") if p.strip()],
        router_key=router_key)
    stop_event = threading.Event()
    refresher = None
    if not args.no_refresh:
        refresher = threading.Thread(target=_refresh_loop,
                                     args=(state_dir, stop_event,
                                           args.override_openrouter_url,
                                           args.override_zen_url),
                                     daemon=True)
        refresher.start()
    # SIGTERM + SIGINT -> graceful shutdown. server.shutdown() HARUS
    # dipanggil dari thread lain (ia menunggu serve_forever selesai),
    # jadi handler hanya menandai stop + memicu shutdown di thread baru.
    def _graceful(signum, _frame):
        sys.stderr.write("[%s] sinyal %d diterima — shutdown graceful...\n"
                         % (_now().isoformat(), signum))
        sys.stderr.flush()
        stop_event.set()
        threading.Thread(target=server.shutdown, daemon=True).start()
    signal.signal(signal.SIGTERM, _graceful)
    signal.signal(signal.SIGINT, _graceful)
    if not _write_pid_file(pid_file):
        sys.stderr.write("[%s] lanjut tanpa PID file — matikan dengan "
                         "Ctrl-C di foreground.\n" % _now().isoformat())
    sys.stderr.write("[%s] jo-router %s jalan di http://%s:%d/v1 "
                     "(upstream: %s, auth router lokal: %s)\n"
                     % (_now().isoformat(), VERSION, HOST, args.port,
                        "mock-loopback" if not use_surrogate else "openrouter.ai",
                        "aktif" if router_key else "tidak di-set (loopback saja)"))
    sys.stderr.flush()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop_event.set()
        server.shutdown()
        _remove_pid_file(pid_file)
    return 0


if __name__ == "__main__":
    sys.exit(main())
