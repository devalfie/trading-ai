"""The Android release script: the parts that need no SDK."""

from __future__ import annotations

import hashlib
import importlib.util
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("android_release",
                                              ROOT / "scripts" / "android_release.py")
assert spec and spec.loader
release = importlib.util.module_from_spec(spec)
spec.loader.exec_module(release)


def test_version_is_read_from_the_gradle_file() -> None:
    gradle = (ROOT / "android" / "app" / "build.gradle.kts").read_text(encoding="utf-8")
    code, name = release.version(gradle)
    assert code >= 11 and name.count(".") == 2


def test_key_inside_the_repository_is_refused(tmp_path: Path) -> None:
    with pytest.raises(release.ReleaseError, match="public"):
        release.outside_repo(tmp_path / "keys" / "k.jks", root=tmp_path)


def test_properties_unescape_windows_paths(tmp_path: Path) -> None:
    f = tmp_path / "local.properties"
    f.write_text("# c\nsdk.dir=C\\:\\\\Users\\\\a\\\\Sdk\n", encoding="utf-8")
    assert release.read_properties(f) == {"sdk.dir": "C:\\Users\\a\\Sdk"}


def test_update_manifest_describes_the_apk(tmp_path: Path) -> None:
    apk = tmp_path / "trading-ai-viewer-1.2.3.apk"
    apk.write_bytes(b"apk")
    got = release.manifest(12, "1.2.3", apk, "ab" * 32)
    assert got["apk_sha256"] == hashlib.sha256(b"apk").hexdigest()
    assert got["apk_url"].endswith("/android-v1.2.3/trading-ai-viewer-1.2.3.apk")
    assert (got["apk_size"], got["version_code"]) == (3, 12)


def test_signer_digest_is_found_in_either_wording() -> None:
    digest = "0f" * 32
    for line in ("Signer #1 certificate SHA-256 digest: ",
                 "V3.0 Signer: certificate SHA-256 digest: "):
        assert release.signer(f"Verifies\n{line}{digest}\n") == digest
    assert release.signer("DOES NOT VERIFY") is None


def test_a_download_with_the_wrong_checksum_is_refused(tmp_path: Path) -> None:
    source = tmp_path / "a.zip"
    source.write_bytes(b"tampered")
    with pytest.raises(release.ReleaseError, match="checksum"):
        release.checked_download(source.as_uri(), "0" * 40, tmp_path / "out.zip")


def test_only_a_java_kit_gradle_can_use_is_picked(monkeypatch: pytest.MonkeyPatch) -> None:
    versions = {Path("old"): 11, Path("good"): 21, Path("new"): 25}
    monkeypatch.setattr(release, "java_homes", lambda: list(versions))
    monkeypatch.setattr(release, "java_version", versions.get)
    assert release.find_java() == Path("good")


@pytest.mark.skipif(shutil.which("keytool") is None, reason="needs keytool")
def test_a_new_key_is_created_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TAI_SIGNING_DIR", str(tmp_path))
    monkeypatch.delenv("TAI_SIGNING_PROPERTIES", raising=False)
    # Any kit's keytool will do; only the Gradle build needs a particular version.
    java = Path(str(shutil.which("keytool"))).resolve().parents[1]
    release.create_key(java)
    assert len(release.certificate(java)) == 64
    with pytest.raises(release.ReleaseError, match="never overwritten"):
        release.create_key(java)


@pytest.mark.parametrize("answer", ["", "n", EOFError])
def test_nothing_is_installed_without_agreeing_to_the_licence(
        answer: object, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def ask(prompt: str) -> str:
        if answer is EOFError:
            raise EOFError
        return str(answer)

    monkeypatch.setattr("builtins.input", ask)
    monkeypatch.setattr(release, "sdk_dir", lambda: tmp_path)
    monkeypatch.setattr(release, "sdkmanager", lambda *a: pytest.fail("downloaded anyway"))
    with pytest.raises(release.ReleaseError, match="not accepted"):
        release.ensure_sdk(tmp_path)


def publishing(monkeypatch: pytest.MonkeyPatch, *, edited: str = "", where: str = "behind",
               tags: str = "") -> None:
    """GitHub and git as the release script sees them, already signed in."""
    def output(*args: str) -> str:
        if "status" in args:
            return edited
        if "rev-parse" in args:
            return "c0ffee"
        return where if "compare" in args[2] else tags

    monkeypatch.setattr(release, "output", output)
    monkeypatch.setattr(release.subprocess, "run",
                        lambda args, **kw: subprocess.CompletedProcess(args, 0))


def test_a_release_names_the_commit_it_was_built_from(monkeypatch: pytest.MonkeyPatch) -> None:
    publishing(monkeypatch, tags="android-v0.0.1")
    assert release.prepare_publish("gh") == "c0ffee"


@pytest.mark.parametrize(("state", "why"), [
    ({"edited": " M android/x"}, "changed by hand"),
    ({"where": "ahead"}, "not on GitHub's main"),
    ({"where": "diverged"}, "not on GitHub's main"),
])
def test_only_what_is_on_main_is_published(
        state: dict[str, str], why: str, monkeypatch: pytest.MonkeyPatch) -> None:
    publishing(monkeypatch, **state)
    with pytest.raises(release.ReleaseError, match=why):
        release.prepare_publish("gh")


def test_a_published_version_is_not_built_again(monkeypatch: pytest.MonkeyPatch) -> None:
    gradle = (ROOT / "android" / "app" / "build.gradle.kts").read_text(encoding="utf-8")
    publishing(monkeypatch, tags=f"other\nandroid-v{release.version(gradle)[1]}")
    with pytest.raises(release.ReleaseError, match="already published"):
        release.prepare_publish("gh")
