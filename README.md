# free-model-radar

A tiny daily radar for free LLM models. It scans the public catalogs of
**OpenRouter (`:free` models)** and **OpenCode Zen (free models)**, decides
what is really free with a fail-closed gate, diffs the result against the
previous scan, and writes a small daily Markdown report.

No API key for the radar. No prompts sent by the scanner. No paid fallback.
Optional localhost router with auto-switch between free models
(`bin/router.py`) — light tasks only, never a trio replacement.

## Why

Free model lists change fast and quietly. A model that is free today can be
gone tomorrow, and a new free model can appear without any announcement.
This radar catches those changes every day, so you never have to check the
catalogs by hand.

On the first run (1 Dec 2026) it found **21 free models**: 10 on OpenRouter
(`:free`) and 11 on OpenCode Zen (client-only).

## How it works

1. **Scan** — `GET https://openrouter.ai/api/v1/models` and
   `GET https://opencode.ai/zen/v1/models`. Both catalogs are public; no key
   is read, stored, or sent anywhere.
2. **Fail-closed free gate** — a model counts as free only if:
   - OpenRouter: its ID ends in `:free` **and** every price is exactly `0`.
     A `$0` price without `:free` is **not** enough — real traps exist
     (e.g. `google/lyria-3-pro-preview` and the `openrouter/free` meta-router
     are priced at `$0` but are not free models).
   - OpenCode Zen: **every** leaf in its `cost` tree is exactly `0`.
   - Any price that cannot be parsed, any unknown structure, or any missing
     price field means **not free**. There is no guessing.
   - The host allowlist is enforced in code: only `openrouter.ai` and
     `opencode.ai` are ever contacted.
3. **Diff** — compared with the previous scan. Events: `new_free`,
   `became_free`, `no_longer_free`, `delisted`, `free_terms_changed`.
   Free models expiring within 7 days are flagged.
4. **Report** — a daily Markdown report is written to
   `reports/YYYY-MM-DD.md`, plus `catalog.json` (current state) and
   `changes.jsonl` (event log).

A failed scan never marks models as delisted or not-free: the old list is
kept and marked stale. A catalog older than 24 hours is marked unusable.

## Install & run

Requires Python ≥ 3.9. Standard library only (one documented exception —
see below), no `pip install`.

```bash
git clone https://github.com/TiVan0/free-model-radar.git
cd free-model-radar
python3 bin/radar.py
```

Output is a JSON summary on stdout (`has_changes`, `events`, `expiring`,
`free_counts`, `report_path`). State defaults to
`~/workspace/x-research/free-model-radar` — override with `--state-dir`:

```bash
python3 bin/radar.py --state-dir /tmp/radar-test
```

### Daily schedule

Run it once a day, e.g. with cron:

```cron
3 8 * * * python3 /path/to/free-model-radar/bin/radar.py
```

The intended reporting rule: only notify on changes (new free model, model
no longer free/delisted, expiring within 7 days, or a failed scan). Stay
silent when nothing changes.

## Optional router: auto-switch between free models (`bin/router.py`, v2.1.0)

An OpenAI-compatible endpoint on `127.0.0.1:8788` for light companion
tasks only (write, summarize, translate, small tools) — **not** a
replacement for a calibrated model setup.

```bash
python3 bin/router.py --no-refresh &
# stop safely with:
python3 bin/stop-router.py
# POST http://127.0.0.1:8788/v1/chat/completions with "model": "auto"
# (or a named ":free" model, pinned with fallback)
```

- **Start / stop safely (v2.1.0):** the router writes its own PID to
  `<state-dir>/router.pid` on start and removes it on clean shutdown
  (SIGTERM and SIGINT are handled gracefully, not just Ctrl-C). Stop
  ONLY with `bin/stop-router.py`: it reads the PID file, verifies
  `/proc/<pid>/cmdline` really is `router.py`, sends SIGTERM to that PID
  only, waits up to 10 s (then SIGKILL), verifies port 8788 is dead, and
  removes the PID file. A second start is refused while a router from
  the PID file is still alive. **Never kill the router with
  `pgrep -f router.py` / `pkill -f router.py`:** that pattern matches
  the SHELL WRAPPER running the router (`/bin/bash --norc ...
  router.py ...`), not the Python router process — a pattern kill can
  kill the wrong shell and leave the server running on port 8788
  (verified live 1 Dec 2026).
- **Canonical probe (v2.1.0):** `python3 bin/probe-router.py` — default
  pinned non-reasoning `liquid/lfm-3-1.7b:free` with `max_tokens` 512.
  Pin a non-reasoning model OR give reasoning/`auto` a budget of at
  least 512 tokens; a probe without `max_tokens` to `auto` can land on a
  550B reasoning model and succeed only by luck, because a reasoning
  model can spend the default completion budget on reasoning and return
  an empty/truncated answer. `probe-router.py` refuses `--model auto`
  with max_tokens below 512. It checks HTTP 200, the `x-jo-model`
  header, a non-empty answer, and `usage.cost == 0`.

- **Fail-closed gate, every hop:** candidates come only from the radar's
  fresh free catalog (membership + freshness < 24 h re-checked per hop).
  A stale catalog refuses routing entirely (503). A named paid model — or
  one missing from the fresh free list — is rejected with 400, never
  silently switched.
- **Failover:** up to 6 attempts per request; 404/5xx/timeout moves to
  another free model (with cooldown); 402 blocks the provider for 1 hour;
  a per-minute 429 blocks it for 60 s; a daily 429 blocks it until UTC
  midnight. Exhausted candidates = 503. There is no paid fallback.
- **Request cleaning:** paid-triggering fields are stripped and the request
  carries `provider.max_price` as a per-unit maximum-price **object** (all
  `"0"`). Note: the numeric form `max_price = 0` is rejected by OpenRouter
  live with 400 ("expected object, received number") — verified by the
  first live probe on 1 Dec 2026; the object form is the correct one.
- **Limits:** rejects `Content-Length` > 10 MB (413); no streaming
  (`stream:true` → 400); no Responses API; listens on `127.0.0.1` only
  (hard-coded); if `JO_ROUTER_KEY` is set, clients must send
  `Authorization: Bearer <key>` (compared with `hmac.compare_digest`) —
  that header is never forwarded upstream. Zen models never enter the
  router (client-only, per the official rules).
- **Key handling:** the router never holds the OpenRouter key. Each
  upstream hop fetches a fresh `hsurr:` surrogate through the connector's
  Secure Vault mechanism — the process only ever holds the surrogate,
  never the real key, and never prints or stores it.
- **Verified live (1 Dec 2026):** two trivial probes (`auto` →
  `nvidia/nemotron-3-ultra-550b-a55b:free`, pinned
  `liquid/lfm-3-1.7b:free`) both returned 200 with `cost: 0`; key usage
  stayed at $0 afterwards; 31 mock tests pass (404/500/402/429 failover,
  400 for paid/Zen/streaming, 413 for oversize body, 503 for stale
  catalog, local router-key auth). v2.1.0 (PID file + `stop-router.py` +
  `probe-router.py`) was verified separately: start with PID file,
  canonical probes (pinned + `auto` at 512 tokens, both 200 + cost 0),
  stop via `stop-router.py` leaving no router behind, radar intact.

## What this does NOT do (honest scope)

- **The radar sends no prompts to any model.** The scanner only does `GET`
  requests against public catalogs. (The optional router above sends only
  prompts its own client submits — never the radar's.)
- **No paid fallback anywhere.** If no free model qualifies, the answer is
  "none" — never a paid model.
- **No API key for the radar.** The router's key comes only from a secure
  vault via surrogate — never from a file, log, or chat.
- **No agent configs are edited, no crontab is written** by this tool.

## Privacy note (Zen)

Free OpenCode Zen models may retain or use data to improve the model during
the free period (retention unclear). Use them for non-sensitive work only.
Sensitive data belongs on a private, zero-retention route. The radar itself
sends no data anywhere — it only reads public catalogs.

Zen models are labelled **client-only**: per the official rules, Zen free
models work inside the OpenCode client only, not via other clients' APIs.

## One documented deviation: `curl` fallback

The scanner is stdlib-only, with one intentional, documented exception.
Cloudflare's edge in front of `opencode.ai` truncates responses mid-body
for Python's TLS stack (15+ consecutive `IncompleteRead` failures at random
offsets of 5–75 KB out of 138,141 bytes, across every cipher/TLS variant
tried), while `curl` and `wget` complete the same bytes every time, and
OpenRouter still works fine via `urllib` (917 KB). So `fetch_json()` tries
`urllib` first (3 attempts), then falls back to the system `curl` (argv
list, no shell, `--proto =https`, allowlist-checked URL only). Without this
fallback, half of the Zen radar would be permanently dead. The transport
used is recorded per provider in the JSON summary (`transport: urllib|curl`).

## Origin & credit

Design inspired by the read-only audit of
[FreeToken-Bots](https://github.com/limin112/min-skill/tree/main/skills/FreeToken-Bots)
(a daily free-model scanner + auto-switch router for Claude Code / Pi /
Codex). The audit found that project's code clean but its repository had no
LICENSE file, so **no code was copied** — this project was written from
scratch from the audited design (daily radar + fail-closed free gate +
change diff). The optional auto-switch router was built afterwards
(1 Dec 2026) from the same audited design and verified live before it was
allowed to claim anything.

Built by [Jo](https://x.com/AlSekem) for personal use; published in case it
helps anyone else watching the free-model churn.

## License

MIT — see [LICENSE](LICENSE).
