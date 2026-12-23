"""
Log in to the local dashboard with the password in ``.env``. Exit 0 if it works.

    python scripts/dashboard_login.py

CI uses it to show that the password setup saves really opens the dashboard.
"""

from __future__ import annotations

import http.cookiejar
import re
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

from trading_ai.settings import load_env_file

ROOT = Path(__file__).resolve().parents[1]
URL = "http://127.0.0.1:8050"


def log_in(password: str) -> bool:
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
    with opener.open(f"{URL}/login", timeout=10) as response:
        page = response.read().decode("utf-8")
    csrf = re.search(r'name="csrf" value="([^"]*)"', page)
    form = {"secret": password, "csrf": csrf.group(1) if csrf else "", "next": "/"}
    with opener.open(f"{URL}/login", urllib.parse.urlencode(form).encode(), timeout=10) as response:
        return not urllib.parse.urlsplit(response.geturl()).path.startswith("/login")


def main(wait: float = 180.0) -> int:
    password = load_env_file(ROOT / ".env", {}).get("TRADING_DASHBOARD_PASSWORD", "")
    if not password:
        print("No TRADING_DASHBOARD_PASSWORD in .env")
        return 1
    end = time.monotonic() + wait
    while True:
        try:
            ok = log_in(password)
            print("Dashboard login works." if ok else "The dashboard refused the password.")
            return 0 if ok else 1
        except OSError as exc:          # not listening yet
            if time.monotonic() > end:
                print(f"The dashboard did not answer ({type(exc).__name__}).")
                return 1
            time.sleep(3)


if __name__ == "__main__":
    sys.exit(main())
