#!/usr/bin/env python3
"""free-model-radar — pemindai harian model gratis versi Jo (prioritas 1).

Ditulis dari NOL berdasarkan DESAIN yang dipetakan audit FreeToken-Bots
(~/workspace/x-research/freetoken-bots-audit-20261201.md) — BUKAN salinan kode
repo itu (repo tanpa file LICENSE, jadi tidak ada satu baris pun yang disalin).

Yang dilakukan script ini, hanya ini:
  - GET katalog PUBLIK OpenRouter + OpenCode Zen (tanpa key — tidak ada key
    yang dibaca, disimpan, atau dikirim ke mana pun).
  - Cek daftar model CoArena lewat helper konektor (`--list-models`,
    baca saja, tanpa prompt) untuk model di manual-watch.json — key hanya
    lewat surrogate konektor, tidak pernah ditulis ke file/log.
  - Menilai gratis dengan gerbang FAIL-CLOSED (lihat is_free_* di bawah).
  - Diff vs scan sebelumnya, tulis laporan harian Markdown + state JSON.
  - TIDAK mengirim prompt apa pun, TIDAK memanggil model apa pun, TIDAK ada
    router, TIDAK ada fallback berbayar, TIDAK menyentuh trio.

Stdlib-only (Python >= 3.9), tanpa pip install — KECUALI satu fallback
terdokumentasi: bila `urllib` gagal di level jaringan, katalog diambil
lewat `curl` sistem (lihat fetch_json()). Alasannya faktual, bukan malas:
edge Cloudflare untuk opencode.ai memotong respons di tengah body untuk
tumpukan TLS Python (15+ kali, semua varian cipher/TLS dicoba), sementara
curl dan wget menyelesaikan byte yang sama setiap kali. OpenRouter tetap
lewat urllib.
Penggunaan:
  python3 radar.py [--state-dir DIR] [--timeout S]
                   [--override-openrouter-url URL] [--override-zen-url URL]
Opsi --override-* HANYA untuk pengujian (mensimulasikan gagal scan / katalog
basi); jangan dipakai di cron produksi.
Keluar: JSON ringkasan ke stdout. Exit 0 bila scan berjalan dan laporan
tertulis (gagal fetch satu provider adalah DATA, bukan crash — dicatat di
laporan, bukan disembunyikan).
"""
import argparse
import http.client
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone

try:
    from zoneinfo import ZoneInfo
    LOCAL_TZ = ZoneInfo("Asia/Jakarta")
except Exception:  # pragma: no cover - fallback bila tzdata tidak ada
    LOCAL_TZ = timezone(timedelta(hours=7))

VERSION = "1.1.0"

# Host yang BOLEH dihubungi. Ditegakkan di fetch_json() sebelum request apa
# pun dibuat — host di luar daftar ini DITOLAK (pelajaran F2 audit: allowlist
# yang hanya dideklarasikan tapi tidak ditegakkan = tidak ada).
ALLOWED_HOSTS = {"openrouter.ai", "opencode.ai"}

OPENROUTER_CATALOG_URL = "https://openrouter.ai/api/v1/models"
ZEN_CATALOG_URL = "https://opencode.ai/zen/v1/models"

MANUAL_WATCH_FILENAME = "manual-watch.json"
COARENA_HELPER = os.path.expanduser(
    "~/workspace/custom-connectors/custom.coarena/bin/coarena_chat.py")

BROWSER_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
)

STALE_HOURS = 24
EXPIRING_DAYS = 7


# ---------------------------------------------------------------- gerbang gratis
def _price_leaf_is_zero(value):
    """Satu daun harga: True hanya bila nilainya angka dan persis 0.

    Fail-closed: bool, None, string yang tidak bisa diparse angka, atau
    struktur yang tidak dikenal -> BUKAN nol -> model TIDAK gratis.
    """
    if isinstance(value, bool) or value is None:
        return False
    if isinstance(value, (int, float)):
        return value == 0
    if isinstance(value, str):
        try:
            return float(value) == 0
        except ValueError:
            return False
    return False


def _all_prices_zero(node):
    """Rekursif: True hanya bila SETIAP daun harga di pohon ini persis 0.

    Struktur kosong (dict/list kosong, atau tidak ada daun sama sekali) ->
    False: tidak ada bukti gratis = tidak gratis.
    """
    if isinstance(node, dict):
        if not node:
            return False
        return all(_all_prices_zero(v) for v in node.values())
    if isinstance(node, (list, tuple)):
        if not node:
            return False
        return all(_all_prices_zero(v) for v in node)
    return _price_leaf_is_zero(node)


def openrouter_is_free(model):
    """OpenRouter: gratis hanya bila ID berakhir ':free' DAN semua harga 0.

    Dua syarat sekaligus — harga 0 tanpa ':free' TIDAK cukup (contoh nyata
    1 Des 2026: google/lyria-3-pro-preview, google/lyria-3-clip-preview, dan
    meta-router openrouter/free semuanya harga 0 tapi BUKAN model gratis;
    ID tanpa ':free' adalah varian berbayar).
    """
    model_id = model.get("id") or ""
    if not isinstance(model_id, str) or not model_id.endswith(":free"):
        return False
    pricing = model.get("pricing")
    if not isinstance(pricing, dict) or not pricing:
        return False
    return _all_prices_zero(pricing)


def zen_is_free(model):
    """Zen: gratis hanya bila SELURUH pohon `cost` daunnya persis 0.

    Daun non-angka (mis. kondisi 'when' di multiplier) -> TIDAK gratis.
    Model tanpa field `cost` -> TIDAK gratis.
    """
    cost = model.get("cost")
    if not isinstance(cost, dict) or not cost:
        return False
    return _all_prices_zero(cost)


# ---------------------------------------------------------------- fetch (allowlist)
def fetch_json(url, timeout=30, attempts=3):
    """GET JSON dengan allowlist host + https wajib. Mengembalikan dict.

    Melempar ValueError bila host tidak diizinkan / skema bukan https,
    URLError/HTTPError bila jaringan gagal. Tidak pernah mengirim header
    auth apa pun — katalog ini publik.

    Transport: stdlib `urllib` dulu (sampai 3x, jeda 2 detik — termasuk
    `IncompleteRead`, yang merupakan HTTPException, bukan OSError).
    Bila urllib gagal di level jaringan, fallback ke `curl` sistem
    (subprocess, argv list, tanpa shell) — BUKAN karena malas, melainkan
    karena FAKTA LAPANGAN 1 Des 2026: tumpukan TLS Python DITUTUP
    di tengah body oleh edge Cloudflare untuk opencode.ai (15+ kali gagal
    IncompleteRead acak 5–75 KB, semua varian cipher/TLS dicoba), sementara
    curl DAN wget menyelesaikan 138.141 byte yang sama setiap kali, dan
    OpenRouter via urllib tetap jalan (917 KB). Fallback ini HANYA untuk
    mengambil katalog Zen; allowlist host ditegakkan SEBELUM transport
    mana pun dipanggil, dan curl hanya menerima URL yang sudah lolos
    allowlist (plus --proto =https). Tanpa fallback ini, separuh Zen radar
    mati permanen — jadi ini penyimpangan yang disengaja dari "stdlib-only",
    dicatat jujur di sini dan di SKILL.md.
    """
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https":
        raise ValueError("skema bukan https: %s" % url)
    host = (parsed.hostname or "").lower()
    if host not in ALLOWED_HOSTS:
        raise ValueError("host tidak diizinkan: %s" % host)
    req = urllib.request.Request(
        url,
        headers={"User-Agent": BROWSER_UA, "Accept": "application/json"},
    )
    last_exc = None
    for attempt in range(1, attempts + 1):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
            return json.loads(raw.decode("utf-8")), "urllib"
        except (urllib.error.URLError, http.client.HTTPException,
                TimeoutError, ConnectionError, OSError) as exc:
            last_exc = exc
            if attempt < attempts:
                time.sleep(2)
    # Fallback: curl sistem (sudah terverifikasi bekerja untuk host ini).
    try:
        proc = subprocess.run(
            ["curl", "--fail", "--silent", "--show-error",
             "--max-time", str(timeout), "--proto", "=https",
             "--tlsv1.2", "-A", BROWSER_UA,
             "-H", "Accept: application/json", url],
            capture_output=True, timeout=timeout + 10, check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise last_exc if last_exc is not None else exc
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", "replace").strip() or "curl gagal"
        raise RuntimeError("curl fallback gagal (%s): %s" % (url, err))
    return json.loads(proc.stdout.decode("utf-8")), "curl"


# ---------------------------------------------------------------- normalisasi
def _parse_expiry(raw):
    """Normalisasi tanggal kedaluwarsa ke 'YYYY-MM-DD' atau None.

    Menerima 'YYYY-MM-DD' atau ISO datetime. Nilai tak dikenal -> None
    (bukan ditebak — tanggal yang tidak bisa diparse tidak dilaporkan).
    """
    if not raw or not isinstance(raw, str):
        return None
    text = raw.strip()
    if len(text) >= 10:
        candidate = text[:10]
        try:
            date.fromisoformat(candidate)
            return candidate
        except ValueError:
            return None
    return None


def normalize_openrouter(model):
    pricing = model.get("pricing") or {}
    params = model.get("supported_parameters") or []
    return {
        "provider": "openrouter",
        "key": "openrouter/" + model.get("id", ""),
        "id": model.get("id", ""),
        "name": model.get("name") or model.get("id", ""),
        "context_length": model.get("context_length"),
        "tools": bool(isinstance(params, list) and "tools" in params),
        "expires": _parse_expiry(model.get("expiration_date")),
        "client_only": False,  # bisa dipanggil lewat API (bila router dibangun)
        "price_note": "semua harga 0" if _all_prices_zero(pricing) else "n/a",
    }


def normalize_zen(model):
    caps = model.get("capabilities") or {}
    tools = caps.get("tools") or {}
    limit = model.get("limit") or {}
    return {
        "provider": "opencode",
        "key": "opencode/" + model.get("id", ""),
        "id": model.get("id", ""),
        "name": model.get("name") or model.get("id", ""),
        "context_length": limit.get("context"),
        "tools": bool(isinstance(tools, dict) and tools.get("supported") is True),
        "expires": None,  # katalog Zen tidak memuat tanggal kedaluwarsa
        "client_only": True,  # HANYA di dalam klien OpenCode (aturan resmi)
        "model_type": model.get("type"),
        "price_note": "seluruh pohon cost 0",
    }


# ---------------------------------------------------------------- diff
def diff_free(old_by_key, new_by_key):
    """Bandingkan set model gratis lama vs baru. Kembalikan daftar event.

    Event: new_free, became_free, no_longer_free, delisted,
    free_terms_changed. Model yang HILANG DARI KATALOG (bukan dari daftar
    gratis) = delisted; model yang masih di katalog tapi tidak lagi gratis
    = no_longer_free. Keduanya dibedakan — jangan dicampur.
    """
    events = []
    for key, new in new_by_key.items():
        old = old_by_key.get(key)
        if old is None:
            events.append({"event": "new_free", "key": key, "model": new})
        elif not old.get("free"):
            events.append({"event": "became_free", "key": key, "model": new})
        else:
            changed = [
                f
                for f in ("context_length", "tools", "expires", "name")
                if old.get(f) != new.get(f)
            ]
            if changed:
                events.append(
                    {
                        "event": "free_terms_changed",
                        "key": key,
                        "model": new,
                        "changed": changed,
                        "old": {f: old.get(f) for f in changed},
                    }
                )
    for key, old in old_by_key.items():
        if key not in new_by_key:
            if old.get("free"):
                events.append(
                    {"event": "delisted", "key": key, "model": old}
                    if old.get("in_catalog") is False
                    else {"event": "no_longer_free", "key": key, "model": old}
                )
    return events


def expiring_soon(free_models, today, days=EXPIRING_DAYS):
    """Model gratis yang kedaluwarsa dalam `days` hari (termasuk yang sudah
    lewat tanggalnya — days_left negatif). Diurutkan paling dekat dulu."""
    out = []
    for m in free_models:
        exp = m.get("expires")
        if not exp:
            continue
        try:
            d = date.fromisoformat(exp)
        except ValueError:
            continue
        delta = (d - today).days
        if delta <= days:
            item = dict(m)
            item["days_left"] = delta
            out.append(item)
    out.sort(key=lambda m: (m["days_left"], m["key"]))
    return out


# ---------------------------------------------------------------- io state (atomik)
def _atomic_write_json(path, data, mode=0o644):
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory or ".", prefix=".tmp-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, ensure_ascii=False, sort_keys=True)
            fh.write("\n")
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _atomic_write_text(path, text, mode=0o644):
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory or ".", prefix=".tmp-", suffix=".md")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _load_json(path):
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


# ---------------------------------------------------------------- laporan
def render_report(now, providers, events, expiring, free_by_provider, baseline):
    lines = []
    lines.append("# Radar model gratis — %s" % now.strftime("%Y-%m-%d %H:%M WIB"))
    lines.append("")
    lines.append(
        "Pemindai harian versi Jo (skill `free-model-radar`). Hanya membaca "
        "katalog publik OpenRouter + OpenCode Zen, plus cek daftar CoArena "
        "lewat konektor (tanpa prompt) — tanpa router, tanpa fallback "
        "berbayar. Trio tidak disentuh."
    )
    lines.append("")
    if baseline:
        lines.append(
            "**Baseline pertama:** daftar gratis di bawah ini adalah titik awal. "
            "Scan berikutnya baru membandingkan perubahan terhadap daftar ini."
        )
        lines.append("")
    lines.append("## Status provider")
    lines.append("")
    lines.append("| Provider | Status | Model gratis | Diperiksa |")
    lines.append("|---|---|---|---|")
    for name in ("openrouter", "opencode", "coarena"):
        p = providers[name]
        status = "OK" if p["ok"] else "GAGAL — %s" % (p.get("error") or "?")
        if p["ok"] and p.get("stale"):
            status = "OK tapi BASI (>24 jam)"
        lines.append(
            "| %s | %s | %d | %s |"
            % (name, status, len(free_by_provider[name]), p.get("checked_at") or "-")
        )
    lines.append("")
    failed = [n for n, p in providers.items() if not p["ok"]]
    if failed:
        lines.append(
            "**PERHATIAN:** scan %s GAGAL — daftar lama dipertahankan, TIDAK ADA "
            "model yang ditandai delisted/tidak gratis karena kegagalan ini. "
            "Katalog yang gagal diperbarui menjadi basi dan tidak bisa dipakai "
            "sebagai dasar apa pun sampai scan berikutnya berhasil."
            % ", ".join(failed)
        )
        lines.append("")
    lines.append("## Perubahan vs scan sebelumnya (%d)" % len(events))
    lines.append("")
    if not events:
        lines.append("Tidak ada perubahan.")
    else:
        for e in events:
            m = e["model"]
            if e["event"] == "free_terms_changed":
                lines.append(
                    "- `%s` — syarat berubah (%s): %s"
                    % (e["key"], ", ".join(e["changed"]), json.dumps(e["old"], ensure_ascii=False))
                )
            else:
                lines.append("- `%s` — %s (%s)" % (e["key"], e["event"], m.get("name", "")))
    lines.append("")
    lines.append("## Gratis yang kedaluwarsa ≤ %d hari (%d)" % (EXPIRING_DAYS, len(expiring)))
    lines.append("")
    if not expiring:
        lines.append("Tidak ada.")
    else:
        for m in expiring:
            dl = m["days_left"]
            when = "HARI INI" if dl == 0 else ("lewat %d hari lalu" % -dl if dl < 0 else "%d hari lagi" % dl)
            lines.append("- `%s` — kedaluwarsa %s (%s)" % (m["key"], m["expires"], when))
    lines.append("")
    lines.append("## Daftar gratis saat ini")
    lines.append("")
    for name, label in (("openrouter", "OpenRouter `:free` (bisa via API)"),
                        ("opencode", "OpenCode Zen (HANYA di dalam klien OpenCode)"),
                        ("coarena", "CoArena (dipantau manual — via konektor, tanpa prompt harian)")):
        models = free_by_provider[name]
        lines.append("### %s — %d model" % (label, len(models)))
        lines.append("")
        if not models:
            lines.append("Tidak ada.")
        else:
            for m in sorted(models, key=lambda x: x["key"]):
                ctx = m.get("context_length")
                ctx_s = ("ctx %s" % _fmt_num(ctx)) if isinstance(ctx, (int, float)) else "ctx ?"
                tools_v = m.get("tools")
                tools_s = ("tools" if tools_v is True
                           else "tanpa tools" if tools_v is False else "tools ?")
                exp_s = ("exp %s" % m["expires"]) if m.get("expires") else ""
                lines.append(
                    "- `%s` — %s (%s, %s%s)"
                    % (m["key"], m.get("name", ""), ctx_s, tools_s, (", " + exp_s) if exp_s else "")
                )
        lines.append("")
    lines.append("---")
    lines.append(
        "Catatan: model Zen gratis dapat menyimpan/memakai data (retensi tidak "
        "jelas) — pakai hanya untuk data non-sensitif. Data sensitif tetap "
        "hanya ke Groq. Model CoArena dipantau dari daftar konektor + syarat "
        "gratis tercatat; perubahan harga tanpa delisting tidak terdeteksi "
        "radar."
    )
    lines.append("")
    return "\n".join(lines)


def _fmt_num(n):
    if n >= 1_000_000:
        return "%s jt" % format(n / 1_000_000, ".3g")
    if n >= 1_000:
        return "%s rb" % format(n / 1_000, ".3g")
    return str(n)


# ---------------------------------------------------------------- scan
def scan_provider(name, url, normalize, is_free, timeout, state_dir):
    """Satu provider: fetch katalog, nilai gratis, kembalikan blok provider.

    Gagal fetch -> ok=False + error; daftar lama TIDAK disentuh oleh pemanggil.
    """
    now = datetime.now(LOCAL_TZ)
    transport = None
    try:
        payload, transport = fetch_json(url, timeout=timeout)
    except Exception as exc:  # noqa: BLE001 - semua kegagalan fetch dicatat
        return {
            "name": name,
            "ok": False,
            "error": "%s: %s" % (type(exc).__name__, exc),
            "checked_at": None,
            "models": [],
            "total_in_catalog": None,
        }
    items = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        return {
            "name": name,
            "ok": False,
            "error": "format katalog tak dikenal (tidak ada array 'data')",
            "checked_at": None,
            "models": [],
            "total_in_catalog": None,
        }
    free = []
    in_catalog = set()
    for raw in items:
        if not isinstance(raw, dict):
            continue
        mid = raw.get("id")
        if isinstance(mid, str):
            in_catalog.add(mid)
        if is_free(raw):
            item = normalize(raw)
            item["free"] = True
            item["in_catalog"] = True
            free.append(item)
    return {
        "name": name,
        "ok": True,
        "error": None,
        "checked_at": now.isoformat(),
        "models": free,
        "total_in_catalog": len(items),
        "catalog_ids": sorted(in_catalog),
        "transport": transport,
    }


def load_manual_watch(state_dir):
    """Muat daftar model yang dipantau manual (manual-watch.json).

    File tidak ada -> []. Entri rusak dilewati (bukan crash) — model yang
    tidak bisa dibaca tidak ikut diff, tapi juga tidak ditandai delisted.
    """
    path = os.path.join(state_dir, MANUAL_WATCH_FILENAME)
    if not os.path.exists(path):
        return []
    try:
        data = _load_json(path)
    except Exception:
        return []
    models = data.get("models") if isinstance(data, dict) else None
    if not isinstance(models, list):
        return []
    out = []
    for m in models:
        if isinstance(m, dict) and m.get("id") and m.get("provider") == "coarena":
            item = dict(m)
            item.setdefault("key", "coarena/" + m["id"])
            out.append(item)
    return out


def scan_coarena(watch, timeout=60):
    """Cek daftar model CoArena lewat helper konektor (baca saja).

    Helper `coarena_chat.py --list-models` memakai surrogate key konektor
    (pola yang sama seperti router) — tidak ada key yang ditulis ke
    file/log. TIDAK mengirim prompt apa pun (cek daftar saja, bukan chat),
    jadi tidak memakai jatah $5/hari.

    Gerbang gratis CoArena: model ada di daftar + syarat gratisnya tercatat
    di manual-watch.json (pengumuman + probe live awal). Daftar ini tidak
    memuat harga, jadi perubahan harga tanpa delisting TIDAK terdeteksi
    di sini — dicatat jujur di SKILL.md. Gagal cek -> ok=False; daftar
    lama dipertahankan, TIDAK ADA event delisted dari kegagalan ini.
    """
    now = datetime.now(LOCAL_TZ)
    try:
        proc = subprocess.run(
            [sys.executable, COARENA_HELPER, "--list-models"],
            capture_output=True, timeout=timeout, check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {"name": "coarena", "ok": False,
                "error": "%s: %s" % (type(exc).__name__, exc),
                "checked_at": None, "models": [], "total_in_catalog": None}
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", "replace").strip() or "helper gagal"
        return {"name": "coarena", "ok": False, "error": err,
                "checked_at": None, "models": [], "total_in_catalog": None}
    listed = {line.strip() for line in
              proc.stdout.decode("utf-8", "replace").splitlines()
              if line.strip()}
    free = []
    for m in watch:
        item = dict(m)
        item["free"] = True
        item["in_catalog"] = m["id"] in listed
        if item["in_catalog"]:
            free.append(item)
    return {"name": "coarena", "ok": True, "error": None,
            "checked_at": now.isoformat(), "models": free,
            "total_in_catalog": len(listed), "catalog_ids": sorted(listed)}


def run(state_dir, timeout=30, override_openrouter=None, override_zen=None):
    now = datetime.now(LOCAL_TZ)
    today = now.date()
    os.makedirs(state_dir, exist_ok=True)
    reports_dir = os.path.join(state_dir, "reports")
    os.makedirs(reports_dir, exist_ok=True)
    catalog_path = os.path.join(state_dir, "catalog.json")
    changes_path = os.path.join(state_dir, "changes.jsonl")

    prev = None
    if os.path.exists(catalog_path):
        try:
            prev = _load_json(catalog_path)
        except Exception:
            prev = None  # katalog lama rusak -> perlakukan sebagai baseline
    baseline = prev is None
    prev_providers = (prev or {}).get("providers") or {}

    specs = (
        ("openrouter", override_openrouter or OPENROUTER_CATALOG_URL,
         normalize_openrouter, openrouter_is_free),
        ("opencode", override_zen or ZEN_CATALOG_URL,
         normalize_zen, zen_is_free),
    )
    providers = {}
    free_by_provider = {}
    for name, url, normalize, is_free in specs:
        block = scan_provider(name, url, normalize, is_free, timeout, state_dir)
        if block["ok"]:
            block["stale"] = False
            providers[name] = {
                "ok": True, "error": None,
                "checked_at": block["checked_at"], "stale": False,
                "transport": block.get("transport"),
            }
            free_by_provider[name] = block["models"]
            catalog_ids = block["catalog_ids"]
        else:
            # GAGAL: pertahankan daftar lama, jangan majukan checked_at.
            old = prev_providers.get(name) or {}
            old_checked = old.get("checked_at")
            stale = False
            if old_checked:
                try:
                    prev_dt = datetime.fromisoformat(old_checked)
                    age_h = (now - prev_dt).total_seconds() / 3600.0
                    stale = age_h > STALE_HOURS
                except ValueError:
                    stale = True
            else:
                stale = True  # belum pernah berhasil sama sekali
            providers[name] = {
                "ok": False, "error": block["error"],
                "checked_at": old_checked, "stale": stale,
            }
            free_by_provider[name] = (old.get("models") or [])
            catalog_ids = None
        # simpan blok mentah untuk catalog.json
        block["_catalog_ids"] = catalog_ids
        providers[name]["_block"] = block

    # Provider ketiga: CoArena (dipantau manual — watchlist + cek daftar).
    watch = load_manual_watch(state_dir)
    co_block = scan_coarena(watch)
    if co_block["ok"]:
        co_block["stale"] = False
        providers["coarena"] = {
            "ok": True, "error": None,
            "checked_at": co_block["checked_at"], "stale": False,
        }
        free_by_provider["coarena"] = co_block["models"]
        co_catalog_ids = co_block["catalog_ids"]
    else:
        # GAGAL: pertahankan daftar lama, jangan majukan checked_at.
        old = prev_providers.get("coarena") or {}
        old_checked = old.get("checked_at")
        stale = True
        if old_checked:
            try:
                prev_dt = datetime.fromisoformat(old_checked)
                stale = (now - prev_dt).total_seconds() / 3600.0 > STALE_HOURS
            except ValueError:
                stale = True
        providers["coarena"] = {
            "ok": False, "error": co_block["error"],
            "checked_at": old_checked, "stale": stale,
        }
        free_by_provider["coarena"] = (old.get("models") or [])
        co_catalog_ids = None
    co_block["_catalog_ids"] = co_catalog_ids
    providers["coarena"]["_block"] = co_block

    # Diff: butuh peta lama (gratis + seluruh id katalog lama untuk delisted).
    events = []
    if not baseline:
        for name in ("openrouter", "opencode", "coarena"):
            old_block = prev_providers.get(name) or {}
            old_free = {m["key"]: m for m in (old_block.get("models") or [])}
            for m in old_free.values():
                m.setdefault("in_catalog", True)
            new_free = {m["key"]: m for m in free_by_provider[name]}
            new_block = providers[name]["_block"]
            if new_block["ok"]:
                # model gratis lama yang id-nya hilang dari katalog baru
                new_ids = set(new_block["_catalog_ids"] or [])
                for key, m in old_free.items():
                    raw_id = m.get("id", "")
                    if raw_id and raw_id not in new_ids:
                        m["in_catalog"] = False
                events.extend(diff_free(old_free, new_free))
            else:
                # Provider gagal -> TIDAK ADA event dari provider ini.
                # Daftar lama dipertahankan apa adanya (bukan delisted).
                pass

    free_all = (free_by_provider["openrouter"] + free_by_provider["opencode"]
                + free_by_provider["coarena"])
    expiring = expiring_soon(free_all, today)

    # Tulis state baru (atomik). Provider gagal: blok lamanya dipertahankan.
    new_catalog = {
        "version": VERSION,
        "generated_at": now.isoformat(),
        "providers": {},
    }
    for name in ("openrouter", "opencode", "coarena"):
        block = providers[name]["_block"]
        if block["ok"]:
            new_catalog["providers"][name] = {
                "ok": True,
                "checked_at": block["checked_at"],
                "total_in_catalog": block["total_in_catalog"],
                "models": block["models"],
            }
        else:
            old = prev_providers.get(name) or {}
            new_catalog["providers"][name] = {
                "ok": False,
                "error": block["error"],
                "checked_at": old.get("checked_at"),
                "total_in_catalog": old.get("total_in_catalog"),
                "models": old.get("models") or [],
            }
    _atomic_write_json(catalog_path, new_catalog)

    if events:
        with open(changes_path, "a", encoding="utf-8") as fh:
            for e in events:
                fh.write(json.dumps(
                    {"date": today.isoformat(), **e}, ensure_ascii=False) + "\n")

    report_path = os.path.join(reports_dir, today.isoformat() + ".md")
    report = render_report(now, providers, events, expiring, free_by_provider, baseline)
    _atomic_write_text(report_path, report)

    has_changes = bool(events or expiring or any(
        not p["ok"] for p in providers.values()))
    summary = {
        "version": VERSION,
        "date": today.isoformat(),
        "scanned_at": now.isoformat(),
        "baseline": baseline,
        "providers": {
            n: {k: v for k, v in p.items() if not k.startswith("_")}
            for n, p in providers.items()
        },
        "free_counts": {
            "openrouter": len(free_by_provider["openrouter"]),
            "opencode": len(free_by_provider["opencode"]),
            "coarena": len(free_by_provider["coarena"]),
            "total": len(free_all),
        },
        "events": events,
        "expiring": expiring,
        "has_changes": has_changes,
        "report_path": report_path,
        "catalog_path": catalog_path,
    }
    return summary


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Radar harian model gratis Jo (hanya baca katalog publik)."
    )
    parser.add_argument("--state-dir", default=os.path.expanduser(
        "~/workspace/x-research/free-model-radar"),
        help="direktori state (catalog.json, changes.jsonl, reports/)")
    parser.add_argument("--timeout", type=int, default=30,
                        help="timeout HTTP per katalog (detik)")
    parser.add_argument("--override-openrouter-url", default=None,
                        help="TEST ONLY: ganti URL katalog OpenRouter")
    parser.add_argument("--override-zen-url", default=None,
                        help="TEST ONLY: ganti URL katalog Zen")
    args = parser.parse_args(argv)
    summary = run(
        state_dir=args.state_dir,
        timeout=args.timeout,
        override_openrouter=args.override_openrouter_url,
        override_zen=args.override_zen_url,
    )
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
