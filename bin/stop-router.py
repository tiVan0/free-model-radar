#!/usr/bin/env python3
"""Matikan jo-router (free-model-radar) dengan AMAN lewat PID file.

Cara pakai:
  python3 bin/stop-router.py [--state-dir DIR] [--pid-file FILE]
                             [--port 8788] [--timeout 10]

Yang dilakukan, hanya ini:
  1. Baca PID dari PID file (default <state-dir>/router.pid).
  2. VERIFIKASI /proc/<pid>/cmdline memang mengandung "router.py".
     Bila bukan router -> TOLAK membunuh (exit 2). Tidak ada tebakan.
  3. Kirim SIGTERM ke PID ITU SAJA, tunggu sampai mati (maks --timeout
     detik), lalu SIGKILL bila masih hidup.
  4. Verifikasi port 8788 mati (health gagal), lalu hapus PID file.

Yang TIDAK dilakukan, sengaja:
  - TIDAK PERNAH memakai pgrep/pkill -f "router.py". Pola itu cocok
    dengan SHELL WRAPPER yang menjalankan router (baris
    `/bin/bash --norc ... router.py ...`), bukan proses python router —
    kill berbasis pola bisa membunuh shell yang salah dan membiarkan
    server tetap jalan di port 8788 (terverifikasi live 1 Des 2026).
  - Bila PID file tidak ada: laporkan router tidak jalan (cek port) dan
    berhenti — JANGAN fallback ke pgrep/pkill. Bila port ternyata masih
    hidup tanpa PID file, laporkan sebagai keadaan yang harus diperiksa
    manual (exit 2), jangan menebak PID-nya.

Exit code: 0 = router mati / sudah tidak jalan; 1 = gagal mematikan
atau port masih hidup; 2 = penolakan keamanan (PID bukan router, atau
port hidup tanpa PID file).
Stdlib-only (Python >= 3.9).
"""
import argparse
import os
import signal
import socket
import sys
import time
import urllib.request
import urllib.error

DEFAULT_STATE_DIR = os.path.expanduser(
    "~/workspace/x-research/free-model-radar")
DEFAULT_PORT = 8788


def _pid_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # ada, tapi bukan milik kita -> anggap hidup
    except OSError:
        return False
    return True


def _pid_is_router(pid):
    try:
        with open("/proc/%d/cmdline" % pid, "rb") as fh:
            cmdline = fh.read().decode("utf-8", "replace")
    except (OSError, ValueError):
        return False
    return "router.py" in cmdline


def _port_alive(port):
    """True bila ada listener di 127.0.0.1:port (cek koneksi TCP saja)."""
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=3):
            return True
    except OSError:
        return False


def _health_ok(port):
    try:
        with urllib.request.urlopen(
                "http://127.0.0.1:%d/health" % port, timeout=3) as resp:
            return resp.status == 200
    except (urllib.error.URLError, OSError):
        return False


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Matikan jo-router dengan aman lewat PID file.")
    parser.add_argument("--state-dir", default=DEFAULT_STATE_DIR,
                        help="direktori state radar (tempat router.pid)")
    parser.add_argument("--pid-file", default=None,
                        help="file PID (default <state-dir>/router.pid)")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--timeout", type=float, default=10,
                        help="detik menunggu mati setelah SIGTERM")
    args = parser.parse_args(argv)

    pid_file = args.pid_file or os.path.join(args.state_dir, "router.pid")
    try:
        with open(pid_file, "r", encoding="utf-8") as fh:
            pid = int(fh.read().strip())
    except FileNotFoundError:
        if _port_alive(args.port):
            print("PID file tidak ada (%s) TAPI port %d masih hidup — "
                  "router mungkin jalan tanpa PID file. TIDAK ditebak "
                  "PID-nya; periksa manual." % (pid_file, args.port))
            return 2
        print("router tidak jalan (tidak ada PID file %s, port %d mati)."
              % (pid_file, args.port))
        return 0
    except (OSError, ValueError) as exc:
        print("PID file tidak bisa dibaca (%s): %s" % (pid_file, exc))
        return 1

    if not _pid_alive(pid):
        print("PID %d di %s sudah mati — hapus PID file basi, cek port."
              % (pid, pid_file))
        try:
            os.unlink(pid_file)
        except OSError:
            pass
        if _port_alive(args.port):
            print("PERINGATAN: port %d masih hidup meski PID %d mati — "
                  "ada proses lain di port itu; periksa manual."
                  % (args.port, pid))
            return 1
        return 0

    if not _pid_is_router(pid):
        print("TOLAK: PID %d di %s BUKAN router (cmdline tidak mengandung "
              "'router.py') — tidak dibunuh." % (pid, pid_file))
        return 2

    print("matikan router PID %d (SIGTERM)..." % pid)
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError as exc:
        print("gagal kirim SIGTERM ke PID %d: %s" % (pid, exc))
        return 1
    deadline = time.time() + max(0.0, args.timeout)
    while time.time() < deadline:
        if not _pid_alive(pid):
            break
        time.sleep(0.2)
    if _pid_alive(pid):
        print("PID %d masih hidup setelah %.1f dtk — SIGKILL..."
              % (pid, args.timeout))
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError as exc:
            print("gagal kirim SIGKILL ke PID %d: %s" % (pid, exc))
            return 1
        for _ in range(10):
            if not _pid_alive(pid):
                break
            time.sleep(0.2)
    if _pid_alive(pid):
        print("GAGAL: PID %d masih hidup setelah SIGKILL." % pid)
        return 1
    print("proses PID %d mati." % pid)
    if _port_alive(args.port):
        print("GAGAL: port %d masih hidup meski proses mati." % args.port)
        return 1
    try:
        os.unlink(pid_file)
    except OSError:
        pass
    print("port %d mati, PID file %s dihapus. Router berhenti." % (
        args.port, pid_file))
    return 0


if __name__ == "__main__":
    sys.exit(main())
