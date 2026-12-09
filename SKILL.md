---
name: free-model-radar
description: Radar harian model gratis versi Jo — memindai katalog publik OpenRouter :free + OpenCode Zen, menilai gratis dengan gerbang fail-closed, mencatat perubahan (baru gratis / tidak lagi gratis / delisted / kedaluwarsa), dan menulis laporan harian. Tanpa key, tanpa prompt, trio tidak disentuh. Router auto-switch localhost opsional (bin/router.py) untuk tugas ringan saja.
---

# FREE-MODEL-RADAR (radar harian model gratis versi Jo, radar v1.1.0 + router v2.1.0, 2 Des 2026)

Ditulis dari NOL berdasarkan desain yang dipetakan audit FreeToken-Bots
(`~/workspace/x-research/freetoken-bots-audit-20261201.md`) — BUKAN salinan
kode repo itu (repo tanpa file LICENSE). Desain yang dipakai: radar harian +
gerbang gratis fail-closed + diff perubahan. Router auto-switch (fase 2)
DIBANGUN 1 Des 2026 sebagai komponen OPSIONAL — lihat § Router di bawah.

## Yang dilakukan skill ini

1. **Scan harian** (`bin/radar.py`, stdlib Python ≥3.9 + SATU fallback
   terdokumentasi): `GET https://openrouter.ai/api/v1/models` dan
   `GET https://opencode.ai/zen/v1/models` — keduanya katalog PUBLIK, tanpa
   key. Tidak ada key yang dibaca, disimpan, atau dikirim ke mana pun.
   Fallback: bila `urllib` gagal di level jaringan, katalog diambil lewat
   `curl` sistem (argv list, tanpa shell, URL sudah lolos allowlist).
   Alasannya faktual (1 Des 2026): edge Cloudflare opencode.ai memotong
   respons di tengah body untuk tumpukan TLS Python (15+ kali IncompleteRead
   acak 5–75 KB, semua varian cipher/TLS dicoba), sementara curl DAN wget
   menyelesaikan 138.141 byte yang sama setiap kali; OpenRouter via urllib
   tetap jalan (917 KB). Tanpa fallback ini separuh Zen radar mati permanen.
   Penyimpangan dari "stdlib-only" ini disengaja dan dicatat di
   `bin/radar.py` (fetch_json) — bukan diam-diam.
2. **Gerbang gratis FAIL-CLOSED:**
   - OpenRouter: gratis hanya bila ID berakhir `:free` DAN semua harga
     persis 0. Harga 0 tanpa `:free` TIDAK cukup (contoh nyata:
     `google/lyria-3-pro-preview`, `openrouter/free` — harga 0 tapi bukan
     model gratis).
   - Zen: gratis hanya bila SELURUH pohon `cost` daunnya persis 0.
   - Harga yang tidak bisa diparse, struktur tak dikenal, atau field harga
     yang hilang = TIDAK gratis. Tidak ada tebakan.
   - Allowlist host DITEGAKKAN di kode: hanya `openrouter.ai` +
     `opencode.ai`; host lain ditolak sebelum request dibuat.
3. **Diff + laporan:** bandingkan dengan scan sebelumnya; event
   `new_free`, `became_free`, `no_longer_free`, `delisted`,
   `free_terms_changed`; tandai model gratis yang kedaluwarsa ≤7 hari.
   State: `~/workspace/x-research/free-model-radar/` (`catalog.json`,
   `changes.jsonl`, `reports/YYYY-MM-DD.md`).
4. **Gagal scan TIDAK BOLEH membuat model terlihat delisted/tidak gratis.**
   Daftar lama dipertahankan, ditandai basi; katalog basi >24 jam ditandai
   tidak bisa dipakai sebagai dasar apa pun.
5. **Model Zen DILABELI client-only** — hanya di dalam klien OpenCode
   (aturan resmi). Radar ini tidak punya router, jadi label itu murni
   informasi; tidak ada jalur yang memanggil Zen dari luar OpenCode.
6. **Router auto-switch (OPSIONAL, v2.1.0, 1 Des 2026)** — lihat § Router
   di bawah. Ringkasnya: endpoint OpenAI-compatible di `127.0.0.1:8788`,
   `assert_free` sebelum tiap hop, failover antar model gratis, TIDAK ADA
   fallback berbayar, key HANYA lewat surrogate konektor custom.openrouter
   (tidak pernah ditulis/dicetak), PID file + `bin/stop-router.py` untuk
   mematikan dengan aman, `bin/probe-router.py` untuk probe kanonis.
   Hanya untuk tugas pendamping/RINGAN — BUKAN pengganti trio.
7. **Model yang dipantau manual** (`manual-watch.json` di state dir, radar
   v1.1.0, 2 Des 2026): model gratis dari provider yang katalognya hanya
   bisa dibaca lewat konektor — saat ini CoArena, Ergo 1.0 (`ergo-1-0`,
   1M input / 131k output, $0 s.d. $1/hari). Cek harian hanya memastikan
   model MASIH TERDAFTAR di daftar konektor (`coarena_chat.py
   --list-models`, tanpa prompt, key hanya lewat surrogate — tidak memakai
   jatah $5/hari). Syarat gratis tercatat di watchlist + dibuktikan probe
   live awal (Ergo: jawab benar 4,7 dtk, 2 Des 2026 23:28 WIB; probe
   pertama 503 upstream_capacity). Daftar konektor tidak memuat harga —
   perubahan harga tanpa delisting TIDAK terdeteksi radar. Gagal cek =
   daftar lama dipertahankan, tidak ada event delisted dari kegagalan.

## Yang TIDAK dilakukan skill ini

- TIDAK ada fallback berbayar di mana pun. Habis kandidat gratis = tidak ada.
- TIDAK mengirim prompt apa pun ke model mana pun (hanya GET katalog) —
  kecuali lewat router opsional (§ Router), dan itu pun hanya prompt yang
  klien kirim sendiri, tidak pernah prompt Jo.
- TIDAK menyentuh trio (Regolo/Kilo/packet.ai) — radar hanya memberi
  INFORMASI; trio tetap 3 otak berbeda yang sudah dikalibrasi. Router
  TIDAK BOLEH dipakai untuk pekerjaan trio.
- TIDAK memakai key untuk radar. Router memakai key HANYA lewat surrogate
  konektor custom.openrouter (Secure Vault) — tidak pernah ditulis ke
  file/log/skill.
- TIDAK mengedit config agent lain, TIDAK menulis crontab (jadwal memakai
  cron Jo).

## Router (auto-switch, opsional — v2.1.0, 1 Des 2026)

`bin/router.py` (stdlib + import `dynamic_credentials` konektor
custom.openrouter — pola yang sama dipakai helper `openrouter_chat.py`).

### Nyalakan + matikan yang aman (v2.1.0)

```bash
# Nyalakan (background, tangkap PID proses python LANGSUNG dari $!):
python3 ~/workspace/custom-skills/free-model-radar/bin/router.py --no-refresh &
# -> router menulis PID-nya sendiri ke <state-dir>/router.pid (0600)

# Matikan — SELALU lewat skrip ini, JANGAN pgrep/pkill:
python3 ~/workspace/custom-skills/free-model-radar/bin/stop-router.py
# -> baca PID file, verifikasi /proc/<pid>/cmdline memang router.py,
#    SIGTERM ke PID itu saja, tunggu maks 10 dtk (lalu SIGKILL),
#    verifikasi port 8788 mati, hapus PID file.
```

- **Jebakan PID wrapper (terverifikasi live 1 Des 2026):** `pgrep -af
  "router.py"` HANYA mengembalikan shell wrapper yang menjalankan router
  (baris `/bin/bash --norc ... router.py ...`), BUKAN proses python
  router. Kill/pkill berbasis pola `router.py` bisa membunuh shell yang
  salah dan membiarkan server tetap jalan di port 8788. Satu-satunya
  identitas router yang benar: PID di PID file + `/proc/<pid>/cmdline`
  yang mengandung `router.py`. Router v2.1.0 menolak start kedua bila
  PID file berisi router yang masih hidup, dan menangani SIGTERM +
  SIGINT dengan graceful shutdown (bukan hanya KeyboardInterrupt).
- **Server tidak jalan terus-menerus:** jalankan saat dibutuhkan; VM
  replacement mematikannya — nyalakan lagi dengan perintah di atas.

### Probe kanonis (v2.1.0)

```bash
python3 ~/workspace/custom-skills/free-model-radar/bin/probe-router.py
# default: pinned non-reasoning liquid/lfm-3-1.7b:free, max_tokens 512
python3 ~/workspace/custom-skills/free-model-radar/bin/probe-router.py --model auto --max-tokens 512
```

- **Aturan probe:** pin model non-reasoning ATAU budget >= 512 token
  untuk model reasoning/`auto`. Probe lama tanpa `max_tokens` ke `auto`
  jatuh ke model reasoning 550B dan berhasil HANYA kebetulan — model
  reasoning bisa menghabiskan budget completion default untuk reasoning
  lalu mengembalikan jawaban kosong/terpotong (pelajaran yang sama sudah
  ada di AGENTS.md soal reasoning model + max-tokens). `probe-router.py`
  MENOLAK `--model auto` dengan max_tokens < 512. `max_tokens` TIDAK
  di-strip router, jadi budget ini sampai ke upstream apa adanya.
- **Verifikasi probe:** HTTP 200, header `x-jo-model` sesuai, isi
  jawaban tidak kosong, `usage.cost == 0`; gagal satu saja = exit
  non-zero + pesan jelas.

- **Endpoint:** `GET /health`, `GET /v1/models` (auto + model gratis),
  `POST /v1/chat/completions` (OpenAI-compatible), `GET /router/status`.
- **Gerbang:** kandidat hanya dari daftar gratis katalog segar radar;
  `assert_free` diulang tiap hop (keanggotaan + kesegaran <24 jam);
  katalog basi = routing 503 total. Model bernama berbayar/tidak ada di
  katalog gratis = 400. Model Zen = 400 (client-only).
- **Failover:** maks 6 percobaan/request; 404/5xx/timeout -> model lain
  (cooling 60–3600 dtk); 429 per-menit -> blokir provider 60 dtk;
  429 harian/402 -> blokir provider (402 = 1 jam, harian = sampai tengah
  malam UTC); habis kandidat = 503. Header respons: `x-jo-model`
  (model yang benar-benar dipakai) + `x-jo-attempts`.
- **Pembersihan request:** strip field pemicu-bayar + `provider.max_price`
  sebagai OBJEK harga-maksimum per unit (semua `"0"`). CATATAN: bentuk
  angka `max_price = 0` DITOLAK OpenRouter live dengan 400 "expected
  object, received number" — ditemukan probe live pertama 1 Des 2026
  (risiko F3 audit); bentuk objek inilah yang benar.
- **Batas:** tolak `Content-Length` > 10 MB (413); tanpa streaming
  (`stream:true` -> 400); tanpa Responses API; listen HANYA 127.0.0.1
  (hard-coded); bila env `JO_ROUTER_KEY` di-set, klien wajib kirim
  `Authorization: Bearer <key>` (hmac.compare_digest) — header itu TIDAK
  PERNAH diteruskan ke upstream.
- **Kunci:** tiap hop mengambil surrogate `hsurr:` SEGAR lewat
  `add_surrogate_to_request()` — yang dipegang proses hanya surrogate,
  BUKAN key asli; tidak pernah dicetak/disimpan. State router
  (`router-state.json`, 0600) hanya berisi cooldown/blokir/hitungan.
- **Batasan pakai:** HANYA tugas pendamping/RINGAN (tulis, ringkas,
  terjemah, tool kecil). Data sensitif TIDAK BOLEH lewat router ini
  (rute gratis boleh di-log upstream) — sensitif tetap HANYA ke Groq.
- **Verifikasi live (1 Des 2026):** probe trivial 2 panggilan (`auto` ->
  nemotron-3-ultra-550b-a55b:free, pinned liquid/lfm-3-1.7b:free), keduanya
  200 + `cost: 0`; pemakaian key tetap $0 sesudahnya; 31 uji mock lolos
  (404/500/402/429 failover, 400 berbayar/Zen/streaming, 413 body,
  503 katalog basi, auth key lokal). Laporan:
  `~/workspace/x-research/free-model-router-build-20261201.md`.
  v2.1.0 (PID file + stop-router.py + probe-router.py, saran Pai #4 dari
  audit ulang skill pasca-adopsi free-model-radar) diverifikasi V1–V5
  terpisah — lihat laporan implementasi di chat "Repo Engagement".

## Jadwal

Cron Jo `free-model-radar-daily`, tiap hari ~08:00 WIB, menjalankan:
`python3 ~/workspace/custom-skills/free-model-radar/bin/radar.py`
Lapor ke chat "X Research" HANYA bila ada perubahan/model gratis baru yang
relevan; DIAM bila tidak ada perubahan. Scan pertama adalah baseline
(tidak ada event — titik awal perbandingan).

## Cara pakai manual

```bash
python3 ~/workspace/custom-skills/free-model-radar/bin/radar.py
python3 ~/workspace/custom-skills/free-model-radar/bin/radar.py --state-dir /tmp/radar-test
```

Output: JSON ringkasan ke stdout (`has_changes`, `events`, `expiring`,
`free_counts`, `report_path`). Laporan harian:
`~/workspace/x-research/free-model-radar/reports/YYYY-MM-DD.md`.

## Catatan privasi

Model gratis Zen dapat menyimpan/memakai data (retensi tidak jelas) —
pakai hanya untuk data non-sensitif. Data sensitif tetap HANYA ke Groq
(aturan Jo). Radar sendiri tidak mengirim data apa pun — ia hanya membaca
katalog publik.

## Asal-usul

- Desain: audit read-only FreeToken-Bots (limin112/min-skill), 1 Des 2026,
  vonis AMAN DENGAN SYARAT — kode ditulis ulang dari desain, bukan disalin.
- Persetujuan: user Tigor, 1 Des 2026 ~17:06 WIB, tombol opsi "Bangun versi
  Jo sendiri, mulai dari radar harian". Bivia YA 99,6% (deep).
- Laporan build: `~/workspace/x-research/free-model-radar-build-20261201.md`.
- Router (fase 2): persetujuan user Tigor, 1 Des 2026 ~17:32 WIB, pesan
  chat "perbaiki lagi, tambahan auto scan & auto switch dulu Jo" (publish
  repo + posting X DITUNDA sampai router ini selesai). Bivia ABSTAIN
  (insufficient_evidence) — risiko yang ia tunjuk persis F3 audit (router
  belum pernah diuji live); karena itu build dimulai dari probe live
  terkontrol + gerbang fail-closed. Laporan build router:
  `~/workspace/x-research/free-model-router-build-20261201.md`.
