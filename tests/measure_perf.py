#!/usr/bin/env python3
"""Measures Screen Bridge performance against the running production agent.

Reads tokens from %LOCALAPPDATA%\\ScreenBridge\\config.json in memory only
(never prints them). Reports local and Tailscale HTTPS screenshot latency and
size, health-after-start is reported by install.ps1 / test_api.py.
"""
from __future__ import annotations

import http.client
import json
import os
import ssl
import statistics
import sys
import time
from pathlib import Path

HOST = "127.0.0.1"
PORT = 8765
HTTPS_HOST = "<your-pc>.<your-tailnet>.ts.net"
HTTPS_PORT = 8443


def cfg():
    p = Path(os.environ.get("LOCALAPPDATA", "")) / "ScreenBridge" / "config.json"
    return json.loads(p.read_text(encoding="utf-8"))


def fetch(host, port, path, token, tls=False, timeout=30):
    kw = {}
    if tls:
        kw["context"] = ssl.create_default_context()
    conn = http.client.HTTPSConnection(host, port, timeout=timeout, **kw) if tls \
        else http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        conn.request("GET", path, headers={"Authorization": f"Bearer {token}"})
        r = conn.getresponse()
        body = r.read()
        return r.status, body, dict((k.lower(), v) for k, v in r.getheaders())
    finally:
        conn.close()


def bench(label, fn, n):
    times = []
    sizes = []
    status = 0
    for _ in range(n):
        t0 = time.perf_counter()
        status, body, headers = fn()
        times.append((time.perf_counter() - t0) * 1000)
        sizes.append(len(body) if status == 200 else 0)
        time.sleep(0.25)
    print(f"{label}: n={n} status={status} median={statistics.median(times):.1f} ms "
          f"p95={sorted(times)[int(n * 0.95) - 1 if n > 1 else 0]:.1f} ms "
          f"max={max(times):.1f} ms size_median={int(statistics.median(sizes))} bytes")
    return status, headers


def main() -> int:
    token = cfg()["ziggy_token"]
    # warm up (first capture initialises Pillow's JPEG path)
    fetch(HOST, PORT, "/v1/screenshot?quality=70", token)
    bench("local  /v1/screenshot q70", lambda: fetch(HOST, PORT, "/v1/screenshot?quality=70", token), 12)
    bench("local  /v1/screenshot q60", lambda: fetch(HOST, PORT, "/v1/screenshot?quality=60", token), 8)
    try:
        fetch(HTTPS_HOST, HTTPS_PORT, "/v1/health", token, tls=True)
        bench("https  /v1/screenshot q70", lambda: fetch(HTTPS_HOST, HTTPS_PORT, "/v1/screenshot?quality=70", token, tls=True), 8)
    except Exception as e:  # noqa: BLE001
        print(f"https bench skipped: {type(e).__name__}: {e}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
