#!/usr/bin/env python3
"""Build a signed release of the Android app, on Windows, macOS or Linux.

    python scripts/android_release.py              # build and verify -> android/dist/
    python scripts/android_release.py --publish    # same, then create the GitHub release
    python scripts/android_release.py --init       # only create the signing key
    python scripts/android_release.py --print-cert # the key's SHA-256

The first run fetches what is missing: a Java kit (through winget, on Windows)
and, once you agree to Google's Android SDK licence, the Android tools (checked
against a pinned checksum). It then creates the signing key if there is none. The key lives outside this public repository, in
``TAI_SIGNING_DIR`` (default ``~/.trading-ai``). Back that folder up: without the
key an installed app can never be updated.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import secrets
import shutil
import string
import subprocess
import sys
import tempfile
import urllib.request
import zipfile
from collections.abc import Mapping
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ANDROID = ROOT / "android"
REPO = "devalfie/trading-ai"
PACKAGE = "com.devalfie.tradingai"
ALIAS = "trading-ai"
MIN_JAVA, MAX_JAVA = 17, 24  # what the pinned Gradle can run on
# Slashes, not ";": cmd.exe splits sdkmanager.bat's arguments at a semicolon.
SDK_PACKAGES = ("platforms/android-36", "build-tools/35.0.0", "platform-tools")
LICENCE_URL = "https://developer.android.com/studio/terms"
TOOLS_URL = "https://dl.google.com/android/repository/commandlinetools-{}-17093898_latest.zip"
# SHA-1 is what Google publishes for these files (repository2-1.xml).
TOOLS = {
    "win32": ("win", "967ec3b35648fec8bb5720e2745b04073767a1ce"),
    "darwin": ("mac_x86_64", "cb496b3939f2e07eb999cf766d5201641c485d2f"),
    "linux": ("linux", "004febf4fc1c08a429c3a8bb9811ce5b48c69652"),
}
WINDOWS = sys.platform == "win32"


class ReleaseError(RuntimeError):
    """The release cannot go on; the message says what to do."""


# ── signing key ──────────────────────────────────────────────

def signing_dir(env: Mapping[str, str] = os.environ) -> Path:
    return Path(env.get("TAI_SIGNING_DIR") or Path.home() / ".trading-ai")


def signing_properties(env: Mapping[str, str] = os.environ) -> Path:
    override = env.get("TAI_SIGNING_PROPERTIES")
    return Path(override) if override else signing_dir(env) / "android-signing.properties"


def read_properties(path: Path) -> dict[str, str]:
    """A Java .properties file, as far as these two files use the format."""
    out = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith(("#", "!")) or "=" not in line:
            continue
        key, value = line.split("=", 1)
        out[key.strip()] = re.sub(r"\\(.)", r"\1", value.strip())
    return out


def outside_repo(path: Path, root: Path = ROOT) -> Path:
    if path.resolve().is_relative_to(root.resolve()):
        raise ReleaseError(f"{path} is inside the repository, which is public; keep the key outside")
    return path


def keytool(java: Path, password: str, *args: str) -> str:
    done = subprocess.run(
        [str(java / "bin" / "keytool"), *args, "-storetype", "PKCS12",
         "-storepass:env", "TAI_STOREPASS"],
        env={**os.environ, "TAI_STOREPASS": password}, capture_output=True, text=True,
        encoding="utf-8", errors="replace")
    if done.returncode:
        raise ReleaseError(f"keytool failed: {done.stdout.strip()} {done.stderr.strip()}")
    return done.stdout


def create_key(java: Path) -> None:
    folder = signing_dir()
    store = outside_repo(folder / "android-release.jks")
    props = outside_repo(signing_properties())
    if store.exists() or props.exists():
        raise ReleaseError(f"{store} or {props} already exists; a release key is never overwritten")
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    props.parent.mkdir(parents=True, exist_ok=True)
    password = "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(32))
    keytool(java, password, "-genkeypair", "-keystore", str(store), "-alias", ALIAS,
            "-keyalg", "RSA", "-keysize", "4096", "-validity", "10000",
            "-dname", "CN=Trading AI private app", "-keypass:env", "TAI_STOREPASS")
    # Forward slashes: a backslash is an escape character in a .properties file.
    text = ("# Read by android/app/build.gradle.kts. Keep this and the keystore private.\n"
            f"storeFile={store.resolve().as_posix()}\nstorePassword={password}\n"
            f"keyAlias={ALIAS}\nkeyPassword={password}\n")
    with os.fdopen(os.open(props, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w",
                   encoding="utf-8") as fh:
        fh.write(text)
    store.chmod(0o600)
    print(f"\nCreated a new signing key in {folder}.\n"
          "BACK THAT FOLDER UP somewhere offline now. Without it you cannot update the app.\n")


def certificate(java: Path) -> str:
    """The release certificate's SHA-256, lowercase hex."""
    props = signing_properties()
    if not props.is_file():
        raise ReleaseError(f"no {props}; run with --init first")
    p = read_properties(props)
    listing = keytool(java, p["storePassword"], "-list", "-v", "-keystore", p["storeFile"],
                      "-alias", p["keyAlias"])
    found = re.search(r"SHA256:\s*([0-9A-Fa-f:]{95})", listing)
    if not found:
        raise ReleaseError("could not read the certificate from the keystore")
    return found[1].replace(":", "").lower()


# ── tools ────────────────────────────────────────────────────

def java_version(home: Path) -> int | None:
    tool = home / "bin" / ("javac.exe" if WINDOWS else "javac")
    if not tool.is_file():
        return None
    done = subprocess.run([str(tool), "-version"], capture_output=True, text=True,
                          encoding="utf-8", errors="replace")
    found = re.search(r"javac (\d+)", done.stdout + done.stderr)
    return int(found[1]) if found else None


def java_homes() -> list[Path]:
    homes = [Path(os.environ["JAVA_HOME"])] if os.environ.get("JAVA_HOME") else []
    if javac := shutil.which("javac"):
        homes.append(Path(javac).resolve().parents[1])
    if WINDOWS:
        programs = Path(os.environ.get("PROGRAMFILES", r"C:\Program Files"))
        homes += sorted(programs.glob("Eclipse Adoptium/jdk-*"), reverse=True)
        homes += [programs / "Android" / "Android Studio" / "jbr"]
    return homes


def find_java() -> Path:
    def usable() -> Path | None:
        return next((h for h in java_homes()
                     if MIN_JAVA <= (java_version(h) or 0) <= MAX_JAVA), None)

    home = usable()
    if home is None and WINDOWS and shutil.which("winget"):
        print("Installing a Java kit (Temurin 17) ...")
        subprocess.run(["winget", "install", "--id", "EclipseAdoptium.Temurin.17.JDK", "--exact",
                        "--silent", "--accept-package-agreements", "--accept-source-agreements"],
                       check=False)
        home = usable()
    if home is None:
        raise ReleaseError(f"no Java kit between {MIN_JAVA} and {MAX_JAVA} found; install "
                           "Temurin 17 from https://adoptium.net and run this again")
    return home


def sdk_dir() -> Path:
    """The SDK Gradle will use: local.properties wins, then the environment."""
    local = ANDROID / "local.properties"
    if local.is_file() and (configured := read_properties(local).get("sdk.dir")):
        return Path(configured)
    for name in ("ANDROID_HOME", "ANDROID_SDK_ROOT"):
        if os.environ.get(name):
            return Path(os.environ[name])
    if WINDOWS and os.environ.get("LOCALAPPDATA"):
        studio = Path(os.environ["LOCALAPPDATA"]) / "Android" / "Sdk"
        if studio.is_dir():
            return studio
    return signing_dir() / "android-sdk"


def checked_download(url: str, sha1: str, target: Path) -> None:
    with urllib.request.urlopen(url, timeout=120) as response, target.open("wb") as fh:
        shutil.copyfileobj(response, fh)
    got = hashlib.sha1(target.read_bytes()).hexdigest()  # noqa: S324 (Google's published sum)
    if got != sha1:
        raise ReleaseError(f"{url} has checksum {got}, expected {sha1}; not using it")


def sdkmanager(sdk: Path, java: Path) -> Path:
    name = "sdkmanager.bat" if WINDOWS else "sdkmanager"
    tool = sdk / "cmdline-tools" / "latest" / "bin" / name
    if tool.is_file():
        return tool
    system, sha1 = TOOLS[sys.platform if sys.platform in TOOLS else "linux"]
    print("Downloading the Android command line tools ...")
    with tempfile.TemporaryDirectory() as scratch:
        archive = Path(scratch) / "tools.zip"
        checked_download(TOOLS_URL.format(system), sha1, archive)
        with zipfile.ZipFile(archive) as bundle:
            bundle.extractall(scratch)
        latest = tool.parents[1]
        latest.parent.mkdir(parents=True, exist_ok=True)
        shutil.rmtree(latest, ignore_errors=True)
        shutil.move(Path(scratch) / "cmdline-tools", latest)
    if not WINDOWS:
        for script in tool.parent.iterdir():
            script.chmod(0o755)  # zipfile drops the execute bit
    return tool


def agree_to_licence() -> None:
    print(f"\nBuilding needs Google's Android tools. Installing them accepts the Android SDK\n"
          f"licence: {LICENCE_URL}")
    try:
        answer = input("Do you accept it? [y/N] ")
    except EOFError:
        answer = ""
    if answer.strip().lower() not in ("y", "yes"):
        raise ReleaseError("the Android SDK licence was not accepted; nothing was installed")


def ensure_sdk(java: Path) -> Path:
    sdk = sdk_dir()
    wanted = [sdk / p for p in SDK_PACKAGES]
    if all(p.is_dir() for p in wanted):
        return sdk
    agree_to_licence()
    tool = sdkmanager(sdk, java)
    done = subprocess.run([str(tool), f"--sdk_root={sdk}", *SDK_PACKAGES],
                          env={**os.environ, "JAVA_HOME": str(java)})
    # The tool has reported success for packages it did not find, so look.
    if done.returncode or not all(p.is_dir() for p in wanted):
        raise ReleaseError(f"the Android tools did not install into {sdk}; see the messages above")
    return sdk


# ── build ────────────────────────────────────────────────────

def version(gradle_file: str) -> tuple[int, str]:
    code = re.search(r"^\s*versionCode = (\d+)", gradle_file, re.M)
    name = re.search(r'^\s*versionName = "([^"]+)"', gradle_file, re.M)
    if not code or not name:
        raise ReleaseError("could not read versionCode and versionName")
    return int(code[1]), name[1]


def manifest(code: int, name: str, apk: Path, cert: str) -> dict[str, object]:
    """What the installed app reads to update itself (update/UpdateLogic.kt)."""
    return {
        "package": PACKAGE, "version_code": code, "version_name": name,
        "apk_url": f"https://github.com/{REPO}/releases/download/android-v{name}/{apk.name}",
        "apk_sha256": hashlib.sha256(apk.read_bytes()).hexdigest(),
        "apk_size": apk.stat().st_size, "cert_sha256": cert, "min_sdk": 30, "notes": "",
    }


def signer(apksigner_output: str) -> str | None:
    found = re.search(r"certificate SHA-256 digest: ([0-9a-f]{64})", apksigner_output)
    return found[1] if found else None


def build(java: Path, *, tests: bool) -> tuple[Path, Path, str]:
    sdk = ensure_sdk(java)
    if not signing_properties().is_file():
        create_key(java)
    cert = certificate(java)
    outside_repo(Path(read_properties(signing_properties())["storeFile"]))
    env = {**os.environ, "JAVA_HOME": str(java), "ANDROID_HOME": str(sdk),
           "TAI_SIGNING_PROPERTIES": str(signing_properties())}
    tasks = ([":app:testDebugUnitTest"] if tests else []) + [":app:assembleRelease"]
    gradlew = ANDROID / ("gradlew.bat" if WINDOWS else "gradlew")
    print("Building. The first time takes several minutes.")
    if subprocess.run([str(gradlew), "-q", *tasks], cwd=ANDROID, env=env).returncode:
        hint = " (--skip-tests builds without running the tests)" if tests else ""
        raise ReleaseError(f"the build failed; see the messages above{hint}")

    code, name = version((ANDROID / "app" / "build.gradle.kts").read_text(encoding="utf-8"))
    built = ANDROID / "app" / "build" / "outputs" / "apk" / "release" / "app-release.apk"
    if not built.is_file():
        raise ReleaseError(f"release APK not found at {built}")
    tools = sorted((sdk / "build-tools").glob("*/apksigner.bat" if WINDOWS else "*/apksigner"))
    if not tools:
        raise ReleaseError(f"apksigner not found under {sdk}")
    checked = subprocess.run(
        [str(tools[-1]), "verify", "--min-sdk-version", "30", "--print-certs", str(built)],
        env=env, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if checked.returncode or signer(checked.stdout) != cert:
        raise ReleaseError("the APK is not signed with the release key; not releasing it")

    out = ANDROID / "dist"
    out.mkdir(exist_ok=True)
    apk = out / f"trading-ai-viewer-{name}.apk"
    shutil.copyfile(built, apk)
    update = out / "android-update.json"
    update.write_text(json.dumps(manifest(code, name, apk, cert), indent=2), encoding="utf-8")
    print(f"\nBuilt and checked {apk}\n  version {name} ({code}), signed by {cert}\n"
          "Copy that file to your phone and open it to install.")
    return apk, update, name


# ── publishing ───────────────────────────────────────────────

def find_gh() -> str:
    """GitHub's command line tool, installed through winget if it is missing."""
    def usable() -> str | None:
        # A fresh install is not on this window's PATH yet.
        installed = Path(os.environ.get("PROGRAMFILES", r"C:\Program Files")) / "GitHub CLI/gh.exe"
        return shutil.which("gh") or (str(installed) if WINDOWS and installed.is_file() else None)

    gh = usable()
    if gh is None and WINDOWS and shutil.which("winget"):
        print("Installing the GitHub command line tool ...")
        subprocess.run(["winget", "install", "--id", "GitHub.cli", "--exact", "--silent",
                        "--accept-package-agreements", "--accept-source-agreements"], check=False)
        gh = usable()
    if gh is None:
        raise ReleaseError("the GitHub command line tool was not found; install it from "
                           "https://cli.github.com and run this again")
    return gh


def output(*args: str) -> str:
    done = subprocess.run(args, cwd=ROOT, capture_output=True, text=True, encoding="utf-8",
                          errors="replace")
    if done.returncode:
        raise ReleaseError(f"{Path(args[0]).stem} failed: {(done.stderr or done.stdout).strip()}")
    return done.stdout.strip()


def commit_to_release(gh: str) -> str:
    """The commit being built. It must be on GitHub's main, so the release shows its real code."""
    # The setup made this folder as administrator; git refuses it to anyone else without this.
    git = ("git", "-c", f"safe.directory={ROOT.as_posix()}")
    if output(*git, "status", "--porcelain", "--untracked-files=no"):
        raise ReleaseError("files in this folder were changed by hand; undo that before publishing")
    commit = output(*git, "rev-parse", "HEAD")
    if output(gh, "api", f"repos/{REPO}/compare/main...{commit}",
              "--jq", ".status") not in ("identical", "behind"):
        raise ReleaseError("this version is not on GitHub's main branch, so it is not published")
    return commit


def prepare_publish(gh: str) -> str:
    """Everything that can stop a release, before the long build. Returns the commit."""
    if subprocess.run([gh, "auth", "status", "--hostname", "github.com"],
                      capture_output=True).returncode:
        print("\nSign in to GitHub: copy the code shown below, press Enter, and paste it into\n"
              "the page that opens. Answer any question here by pressing Enter.\n")
        if subprocess.run([gh, "auth", "login", "--hostname", "github.com", "--git-protocol",
                           "https", "--web", "--skip-ssh-key"]).returncode:
            raise ReleaseError("not signed in to GitHub, so nothing was built or published")
    commit = commit_to_release(gh)
    _, name = version((ANDROID / "app" / "build.gradle.kts").read_text(encoding="utf-8"))
    # Not drafts: an upload that was cut off leaves one behind, and the phone never sees it.
    tags = output(gh, "api", f"repos/{REPO}/releases?per_page=100",
                  "--jq", ".[] | select(.draft | not) | .tag_name")
    if f"android-v{name}" in tags.split():
        raise ReleaseError(f"version {name} is already published, so there is nothing to do. (A "
                           "new release needs a higher versionCode and versionName.)")
    return commit


def publish(gh: str, commit: str, apk: Path, update: Path, name: str) -> None:
    tag = f"android-v{name}"
    subprocess.run(
        [gh, "release", "create", tag, str(apk), str(update), "--repo", REPO,
         "--target", commit, "--title", f"Android app {name}",
         "--notes", "Signed release of the private Android viewer."], check=True)
    print(f"\nPublished. Two things left:\n"
          f"  1. Copy the folder {signing_dir()} to a USB stick or a password manager. It holds\n"
          "     the key; without it the app can never be updated. Never share it.\n"
          f"  2. On the phone, open https://github.com/{REPO}/releases/tag/{tag}\n"
          f"     and tap {apk.name}. If a test build is installed, uninstall it first.")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    what = parser.add_mutually_exclusive_group()
    what.add_argument("--init", action="store_true", help="only create the signing key")
    what.add_argument("--print-cert", action="store_true", help="show the key's SHA-256")
    what.add_argument("--publish", action="store_true", help="also create the GitHub release")
    what.add_argument("--build-only", action="store_true", help="only build (the default here; "
                      "RELEASE-APP.bat publishes unless told this)")
    parser.add_argument("--skip-tests", action="store_true", help="do not run the app's tests")
    args = parser.parse_args(argv)
    try:
        gh = find_gh() if args.publish else ""
        commit = prepare_publish(gh) if args.publish else ""
        java = find_java()
        if args.init:
            create_key(java)
        if args.init or args.print_cert:
            cert = certificate(java)
            pairs = ":".join(cert[i:i + 2] for i in range(0, len(cert), 2)).upper()
            print(f"Package:      {PACKAGE}\nCert SHA-256: {cert}\nColon form:   {pairs}")
        else:
            apk, update, name = build(java, tests=not args.skip_tests)
            if args.publish:
                publish(gh, commit, apk, update, name)
    except (ReleaseError, OSError, subprocess.CalledProcessError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
