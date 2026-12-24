#!/usr/bin/env python3
"""Install the app on a running emulator and use it against a real local server.

    python scripts/android_smoke.py path/to/app.apk

Checks first launch and unlock, pairing from a ``tradingai://pair`` link, the
main tabs and Pause. It starts a paper engine with made-up prices, puts a
throwaway certificate authority into the emulator's system store (the app
accepts HTTPS only) and drives the screen through ``adb``. Needs an emulator
with ``adb root`` (a "default" system image, Android 13 or older), ``openssl``
and ``trading-ai`` installed. Never point it at a real phone: it sets a PIN.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from pathlib import Path

PACKAGE = "com.devalfie.tradingai"
HOST_FROM_EMULATOR = "10.0.2.2"  # the emulator's name for this machine's loopback
TLS_PORT, API_PORT = 8443, 8765
PIN = "1234"


def adb(*args: str, check: bool = True) -> str:
    done = subprocess.run(["adb", *args], capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=180)
    if check and done.returncode:
        raise RuntimeError(f"adb {' '.join(args)}: {done.stdout}{done.stderr}")
    return done.stdout


# ── screen ───────────────────────────────────────────────────

def screen() -> list[tuple[str, int, int]]:
    """Every piece of text on screen with its centre."""
    adb("shell", "uiautomator", "dump", "/sdcard/ui.xml", check=False)
    xml = adb("shell", "cat", "/sdcard/ui.xml", check=False)
    try:
        root = ET.fromstring(xml)
    except ET.ParseError:
        return []
    parents = {child: parent for parent in root.iter() for child in parent}
    found = []
    for node in root.iter("node"):
        text = node.get("text") or node.get("content-desc") or ""
        if not text:
            continue
        # The emulator sometimes treats the foot of the app's window as covered, so a tab's label
        # gets no size while the tab around it still shows. Tap the nearest small parent instead.
        current: ET.Element | None = node
        while current is not None:
            bounds = re.findall(r"\d+", current.get("bounds", ""))
            if len(bounds) == 4:
                x1, y1, x2, y2 = map(int, bounds)
                if x2 > x1 and y2 > y1:
                    if current is node or x2 - x1 < 600:
                        found.append((text, (x1 + x2) // 2, (y1 + y2) // 2))
                    break
            current = parents.get(current)
    return found


def wait_for(pattern: str, timeout: float = 60) -> list[tuple[str, int, int]]:
    end = time.monotonic() + timeout
    seen: list[tuple[str, int, int]] = []
    while time.monotonic() < end:
        seen = screen()
        matches = [n for n in seen if re.search(pattern, n[0])]
        if matches:
            return matches
        # A slow emulator may offer to close a slow system app; let it wait instead.
        for text, x, y in seen:
            if text == "Wait":
                adb("shell", "input", "tap", str(x), str(y))
        time.sleep(1)
    raise RuntimeError(f"never saw {pattern!r}; on screen: {[n[0] for n in seen]}\n"
                       f"{raw_nodes('Positions|Overview')}\n{window_report()}")


def raw_nodes(pattern: str) -> list[str]:
    """What the screen dump says about the nodes with this text, for a failure report."""
    xml = adb("shell", "cat", "/sdcard/ui.xml", check=False)
    return [node for node in re.findall(r"<node[^>]*>", xml) if re.search(pattern, node)]


def tap(pattern: str, *, last: bool = False) -> None:
    _, x, y = wait_for(pattern)[-1 if last else 0]
    adb("shell", "input", "tap", str(x), str(y))


def keyboard_shown() -> bool:
    return "mInputShown=true" in adb("shell", "dumpsys", "input_method", check=False)


def window_report() -> str:
    """Which windows are up, for a failure where part of the app has no size."""
    windows = adb("shell", "dumpsys window windows | grep -E 'Window #|mFrame=|mCurrentFocus'",
                  check=False)
    # Where everything sits. A screenshot would be black: the app forbids them.
    xml = adb("shell", "cat", "/sdcard/ui.xml", check=False)
    layout = [" ".join(re.findall(r'(?:text|class|bounds)="[^"]*"', node))
              for node in re.findall(r"<node[^>]*>", xml)]
    return f"keyboard shown: {keyboard_shown()}\n{windows[-3000:]}\n" + "\n".join(layout)


def open_tab(tab: str, expected: str) -> None:
    """Tap a tab. A tap that does nothing is reported, then tried again."""
    for attempt in range(1, 4):
        if keyboard_shown():  # it covers the tabs; Escape closes it without leaving the app
            print(f"NOTE  the keyboard was still up before the {tab} tab", flush=True)
            adb("shell", "input", "keyevent", "111")
        tap(f"^{tab}$")
        try:
            wait_for(expected, timeout=20)
            return
        except RuntimeError:
            where = [(x, y) for text, x, y in screen() if text == tab]
            print(f"NOT OK  tap {attempt} on {tab} at {where} of "
                  f"{adb('shell', 'wm', 'size').strip()} did nothing", flush=True)
    focus = adb("shell", "dumpsys window | grep -E 'mCurrentFocus|mFocusedApp'", check=False)
    raise RuntimeError(f"the {tab} tab never opened\n{focus}\n{raw_nodes(chr(34) + tab + chr(34))}")


def step(message: str) -> None:
    print(f"OK  {message}", flush=True)


# ── server side ──────────────────────────────────────────────

def make_certificates(folder: Path) -> tuple[Path, Path, Path]:
    """A short-lived CA and a certificate for the host's address signed by it."""
    def openssl(*args: str) -> str:
        return subprocess.run(["openssl", *args], cwd=folder, check=True, capture_output=True,
                              text=True, encoding="utf-8").stdout

    openssl("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "10", "-keyout", "ca.key",
            "-out", "ca.pem", "-subj", "/CN=Smoke test CA",
            "-addext", "basicConstraints=critical,CA:TRUE",
            "-addext", "keyUsage=critical,keyCertSign,cRLSign")
    openssl("req", "-newkey", "rsa:2048", "-nodes", "-keyout", "leaf.key", "-out", "leaf.csr",
            "-subj", "/CN=smoke")
    (folder / "leaf.ext").write_text(
        f"subjectAltName=IP:{HOST_FROM_EMULATOR}\nextendedKeyUsage=serverAuth\n"
        "basicConstraints=CA:FALSE\n", encoding="utf-8")
    openssl("x509", "-req", "-in", "leaf.csr", "-CA", "ca.pem", "-CAkey", "ca.key",
            "-CAcreateserial", "-days", "10", "-extfile", "leaf.ext", "-out", "leaf.pem")
    # Android names system certificates by this hash of the subject.
    name = openssl("x509", "-inform", "PEM", "-subject_hash_old", "-noout", "-in", "ca.pem")
    system = folder / f"{name.strip()}.0"
    system.write_bytes((folder / "ca.pem").read_bytes())
    return system, folder / "leaf.pem", folder / "leaf.key"


def trust_on_emulator(certificate: Path) -> None:
    adb("root")
    adb("wait-for-device")
    store, scratch = "/system/etc/security/cacerts", "/data/local/tmp/cacerts"
    adb("push", str(certificate), "/data/local/tmp/smoke-ca")
    adb("shell", f"mkdir -p {scratch} && cp {store}/* {scratch}/ && "
                 f"mount -t tmpfs tmpfs {store} && cp {scratch}/* {store}/ && "
                 f"cp /data/local/tmp/smoke-ca {store}/{certificate.name} && "
                 f"chmod 644 {store}/* && chcon u:object_r:system_file:s0 {store} {store}/*")


def serve_tls(cert: Path, key: Path) -> None:
    """Stand in for ``tailscale serve``: HTTPS on loopback, passed to the API."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)

    async def pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while data := await reader.read(65536):
                writer.write(data)
                await writer.drain()
        except OSError:
            pass
        finally:
            writer.close()

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        upstream_reader, upstream_writer = await asyncio.open_connection("127.0.0.1", API_PORT)
        await asyncio.gather(pipe(reader, upstream_writer), pipe(upstream_reader, writer))

    async def run() -> None:
        server = await asyncio.start_server(handle, "127.0.0.1", TLS_PORT, ssl=context)
        async with server:
            await server.serve_forever()

    threading.Thread(target=lambda: asyncio.run(run()), daemon=True).start()


def api_status(token: str) -> dict[str, object]:
    request = urllib.request.Request(f"http://127.0.0.1:{API_PORT}/api/v1/status",
                                     headers={"Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(request, timeout=10) as response:  # noqa: S310 (loopback)
        status: dict[str, object] = json.load(response)
    return status


def launch_engine(folder: Path, env: dict[str, str], token: str) -> subprocess.Popen[bytes]:
    log = (folder / "engine.log").open("ab")
    engine = subprocess.Popen(["trading-ai", "run", "--with-api"], cwd=folder, env=env,
                              stdout=log, stderr=subprocess.STDOUT)
    for _ in range(90):
        try:
            api_status(token)
            return engine
        except OSError:
            if engine.poll() is not None:
                break
            time.sleep(1)
    engine.kill()
    raise RuntimeError("the server did not start:\n"
                       + (folder / "engine.log").read_text(encoding="utf-8", errors="replace")[-3000:])


def start_engine(folder: Path) -> tuple[subprocess.Popen[bytes], dict[str, str], str]:
    token = secrets.token_hex(32)
    env = {**os.environ, "TRADING_AI_DATA_PROVIDER": "synthetic", "TRADING_API_TOKEN": token,
           "TRADING_API_CONTROL_TOKEN": secrets.token_hex(32)}
    return launch_engine(folder, env, token), env, token


def pairing_link(folder: Path, env: dict[str, str]) -> str:
    out = subprocess.run(
        ["trading-ai", "pair", "--name", "smoke", "--scopes", "read,control",
         "--url", f"https://{HOST_FROM_EMULATOR}:{TLS_PORT}"],
        cwd=folder, env={**env, "NO_COLOR": "1", "COLUMNS": "200"},
        capture_output=True, text=True, encoding="utf-8", check=True).stdout
    found = re.search(r"Code\s*:\s*([0-9A-Z]{5}-?[0-9A-Z]{5})", out)
    if not found:
        raise RuntimeError(f"no pairing code in:\n{out}")
    return f"tradingai://pair?u=https://{HOST_FROM_EMULATOR}:{TLS_PORT}&c={found[1]}"


# ── the checks ───────────────────────────────────────────────

def unlock() -> bool:
    """Enter the PIN. False if the app's first prompt had been cancelled."""
    seen = [t for t, _, _ in wait_for(r"Unlock Trading AI|PIN|^Unlock$")]
    clean = "Unlock" not in seen
    if not clean:  # carry on to check the rest, and report it at the end
        print(f"NOT OK  the unlock prompt did not stay up: {[t for t, _, _ in screen()]}")
        tap(r"^Unlock$")
        wait_for(r"Unlock Trading AI|PIN")
    time.sleep(2)  # the PIN box takes a moment to accept typing
    adb("shell", "input", "text", PIN)
    adb("shell", "input", "keyevent", "66")
    return clean


def check_app(apk: str, link: str, token: str) -> None:
    adb("shell", "locksettings", "set-pin", PIN)
    adb("install", "-r", apk)
    step("installed")
    adb("shell", "input", "keyevent", "224")
    adb("shell", "wm", "dismiss-keyguard")
    # Setting a PIN does not lock a running emulator. Typing it here went to the home screen's
    # search box, which opened a browser over the app.
    adb("shell", "am", "start", "-W", "-n", f"{PACKAGE}/.MainActivity")
    clean = unlock()
    wait_for(r"Connect to your server")
    step("first launch: unlocked with the PIN and showed the setup screen")

    adb("shell", f"am start -a android.intent.action.VIEW -d '{link}' {PACKAGE}")
    wait_for(r"Pair with this server\?")
    tap(r"^Pair$")
    wait_for(r"^What you have$")
    step("paired from the link and loaded the account over HTTPS")
    wait_for(r"^Beating cash or a share fund\?$")
    wait_for(r"^No record yet$")      # a new server: it must say so, not show figures
    step("asked the server how it compares with cash and a share fund")

    for tab, expected in (("Positions", r"No open positions|Bought at|Sold at"),
                          ("History", r"No closed trades|Trades|In / out"),
                          ("Activity", r"Live: new entries"),
                          ("Overview", r"^What you have$")):
        open_tab(tab, expected)
        errors = [t for t, _, _ in screen() if "didn't load" in t or "Try again" in t]
        if errors:
            raise RuntimeError(f"{tab} shows an error: {[t for t, _, _ in screen()]}")
        step(f"{tab} tab")

    for _ in range(8):
        if any(t == "Pause" for t, _, _ in screen()):
            break
        adb("shell", "input", "swipe", "500", "1500", "500", "900")
    tap(r"^Pause$")
    wait_for(r"Pause trading\?")
    tap(r"^Pause$", last=True)
    for _ in range(30):
        if api_status(token)["paused"]:
            step("Pause reached the engine")
            if not clean:
                raise RuntimeError("the unlock prompt on first launch was cancelled")
            return
        time.sleep(1)
    raise RuntimeError("Pause was tapped but the engine is not paused")


def check_lost_engine(engine: subprocess.Popen[bytes], folder: Path, env: dict[str, str],
                      token: str) -> subprocess.Popen[bytes]:
    """With the app open: stop the engine, see the app say so, start it, see that clear."""
    for _ in range(8):
        adb("shell", "input", "swipe", "500", "900", "500", "1800")
    engine.terminate()
    engine.wait(timeout=60)
    wait_for(r"Can't reach your trading computer", timeout=90)
    if any(t == "Nothing needs you right now." for t, _, _ in screen()):
        raise RuntimeError("the all-clear stayed up with the engine stopped")
    step("engine stopped: the app said so without being touched")
    engine = launch_engine(folder, env, token)
    end = time.monotonic() + 90
    while any("Can't reach" in t for t, _, _ in screen()):
        if time.monotonic() > end:
            raise RuntimeError("the warning stayed after the engine came back")
        time.sleep(3)
    step("engine back: the warning cleared")
    return engine


def check_daily_summary() -> None:
    """Turn alerts on, move the phone to after the US close, run the background job."""
    now = datetime.now(UTC)
    if now.weekday() >= 5:
        print("NOTE  no daily summary at a weekend: not checked today", flush=True)
        return
    adb("shell", "pm", "grant", PACKAGE, "android.permission.POST_NOTIFICATIONS")
    tap(r"^Settings$")
    _, _, y = wait_for(r"^Phone alerts$")[0]
    width = int(re.findall(r"\d+", adb("shell", "wm", "size"))[0])
    adb("shell", "input", "tap", str(int(width * 0.82)), str(y + 40))     # its switch
    time.sleep(3)
    tap(r"^Close$")
    after_close = max(now, now.replace(hour=21, minute=30, second=0))
    adb("shell", "settings", "put", "global", "auto_time", "0")
    adb("shell", "date", f"@{int(after_close.timestamp())}")
    jobs = set(re.findall(rf"JOB #u\w+/(\d+): \w+ {re.escape(PACKAGE)}/",
                          adb("shell", "dumpsys", "jobscheduler")))
    for job in jobs:
        adb("shell", "cmd", "jobscheduler", "run", "-f", PACKAGE, job, check=False)
    for _ in range(60):
        posted = adb("shell", "dumpsys", "notification", "--noredact")
        found = re.findall(r"android\.(?:title|text)=\w+ \((.*)\)", posted)
        if any(line.startswith("Today:") for line in found):
            step(f"daily summary appeared: {[x for x in found if x != 'Trading AI']}")
            return
        time.sleep(2)
    raise RuntimeError(f"no daily summary; jobs {sorted(jobs)}, notifications {found}")


def main() -> int:
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    if adb("shell", "getprop", "ro.kernel.qemu").strip() != "1":
        sys.exit("refusing to run: the connected device is not an emulator")
    with tempfile.TemporaryDirectory() as scratch:
        folder = Path(scratch)
        ca, cert, key = make_certificates(folder)
        trust_on_emulator(ca)
        serve_tls(cert, key)
        engine, env, token = start_engine(folder)
        try:
            adb("logcat", "-c", check=False)
            check_app(sys.argv[1], pairing_link(folder, env), token)
            open_tab("Overview", r"^What you have$")
            engine = check_lost_engine(engine, folder, env, token)
            check_daily_summary()
        except Exception:
            crashes = adb("logcat", "-d", "AndroidRuntime:E", "*:S", check=False)
            print(f"--- crashes ---\n{crashes[-4000:]}", file=sys.stderr)
            lines = adb("logcat", "-d", check=False).splitlines()
            auth = [x for x in lines if re.search(r"(?i)biometric|authcontroller|authservice|"
                                                  r"credential|tradingai", x)]
            print("--- authentication ---\n" + "\n".join(auth[-80:]), file=sys.stderr)
            print("--- server ---\n"
                  + (folder / "engine.log").read_text(encoding="utf-8",
                                                     errors="replace")[-2000:], file=sys.stderr)
            raise
        finally:
            engine.terminate()
    return 0


if __name__ == "__main__":
    sys.exit(main())
