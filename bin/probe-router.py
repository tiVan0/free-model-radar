#!/usr/bin/env python3
"""Probe kanonis jo-router (free-model-radar) — satu panggilan chat trivial.

Cara pakai:
  python3 bin/probe-router.py [--model MODEL] [--max-tokens N]
                              [--prompt TEKS] [--base-url URL]

Default: model PINNED non-reasoning `liquid/lfm-3-1.7b:free`, prompt
"Reply with exactly: OK", max_tokens 512.

Aturan probe (temuan audit Pai #4, 1 Des 2026):
  - PIN model non-reasoning ATAU beri budget >= 512 token untuk model
    reasoning / `auto`. Probe lama tanpa max_tokens ke `auto` jatuh ke
    model reasoning 550B dan berhasil HANYA kebetulan — model reasoning
    bisa menghabiskan budget completion default untuk reasoning lalu
    mengembalikan jawaban kosong/terpotong.
  - `--model auto` diizinkan, tapi max_tokens < 512 DITOLAK (exit 2)
    dengan pesan jelas, karena `auto` bisa jatuh ke model reasoning.
  - `max_tokens` TIDAK di-strip router (bukan field pemicu-bayar), jadi
    budget ini sampai ke upstream apa adanya.

Verifikasi (semua harus lolos, kalau tidak exit non-zero):
  HTTP 200, header `x-jo-model` ada dan sesuai model yang dipakai,
  `usage.cost == 0`, dan isi jawaban tidak kosong.
Stdlib-only (Python >= 3.9).
"""
import argparse
import json
import sys
import urllib.error
import urllib.request

DEFAULT_MODEL = "liquid/lfm-3-1.7b:free"
DEFAULT_PROMPT = "Reply with exactly: OK"
DEFAULT_MAX_TOKENS = 512
DEFAULT_BASE_URL = "http://127.0.0.1:8788"


def fail(message):
    print("PROBE GAGAL: %s" % message)
    return 1


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Probe kanonis jo-router (satu panggilan trivial).")
    parser.add_argument("--model", default=DEFAULT_MODEL,
                        help="model yang di-probe (default pinned "
                             "non-reasoning liquid/lfm-3-1.7b:free)")
    parser.add_argument("--max-tokens", type=int,
                        default=DEFAULT_MAX_TOKENS,
                        help="budget completion (default 512; untuk "
                             "model reasoning/auto minimal 512)")
    parser.add_argument("--prompt", default=DEFAULT_PROMPT)
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL,
                        help="base URL router (default http://127.0.0.1:8788)")
    parser.add_argument("--timeout", type=int, default=180)
    args = parser.parse_args(argv)

    if args.max_tokens < 1:
        return fail("max_tokens harus >= 1 (diberi %d)." % args.max_tokens)
    if args.model == "auto" and args.max_tokens < 512:
        print("PROBE GAGAL: model 'auto' bisa jatuh ke model reasoning — "
              "max_tokens minimal 512 (diberi %d). Probe tanpa "
              "budget yang cukup rapuh: model reasoning bisa "
              "menghabiskan budget untuk reasoning lalu menjawab "
              "kosong." % args.max_tokens, file=sys.stderr)
        return 2
    if args.model == "auto":
        print("PERINGATAN: model 'auto' bisa jatuh ke model reasoning — "
              "budget %d token dipakai." % args.max_tokens)

    payload = {
        "model": args.model,
        "messages": [{"role": "user", "content": args.prompt}],
        "max_tokens": args.max_tokens,
        "stream": False,
    }
    url = args.base_url.rstrip("/") + "/v1/chat/completions"
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=args.timeout) as resp:
            status = resp.status
            headers = dict(resp.headers.items())
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        return fail("HTTP %d dari router: %s"
                    % (exc.code, exc.read().decode("utf-8", "replace")[:500]))
    except (urllib.error.URLError, OSError) as exc:
        return fail("router tidak terjangkau di %s: %s" % (url, exc))
    if status != 200:
        return fail("HTTP %d (bukan 200): %s"
                    % (status, raw.decode("utf-8", "replace")[:500]))
    used_model = headers.get("x-jo-model") or headers.get("X-Jo-Model")
    if not used_model:
        return fail("header x-jo-model tidak ada di respons.")
    if args.model != "auto" and used_model != args.model:
        return fail("x-jo-model '%s' != model yang diminta '%s'."
                    % (used_model, args.model))
    try:
        body = json.loads(raw.decode("utf-8"))
    except ValueError as exc:
        return fail("respons bukan JSON valid: %s" % exc)
    try:
        content = body["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError):
        return fail("respons tidak berisi choices[0].message.content.")
    if not isinstance(content, str) or not content.strip():
        return fail("jawaban kosong (model mungkin menghabiskan budget "
                    "untuk reasoning — naikkan --max-tokens).")
    usage = body.get("usage") or {}
    if "cost" not in usage:
        return fail("usage.cost tidak ada di respons (tidak bisa "
                    "memverifikasi gratis).")
    if usage["cost"] != 0:
        return fail("usage.cost = %r (bukan 0 — bukan gratis!)."
                    % (usage["cost"],))
    print("PROBE LOLOS: model=%s attempts=%s cost=0 jawaban=%r"
          % (used_model, headers.get("x-jo-attempts", "?"),
             content.strip()[:80]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
