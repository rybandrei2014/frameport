"""Pinned Venture artifacts, notices, compatibility metadata, and upgrade guards."""
import hashlib
import json
from pathlib import Path

import pytest

from frameport.core.events import Reporter
from frameport.install import installer
from frameport.recommend import catalog
from frameport.venture import (
    LOCAL_PROVIDER_RUNTIME_SHA256,
    RUNTIME_APPIMAGE_SHA256,
    RUNTIME_VERSION,
    local_provider_binary,
)

ROOT = Path(__file__).resolve().parents[1]


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_pinned_venture_runtime_artifacts_match_manifests(monkeypatch, tmp_path):
    monkeypatch.delenv("FRAMEPORT_VENTURE_RUNTIME_BINARY", raising=False)
    monkeypatch.setenv("FRAMEPORT_HOME", str(tmp_path / "home"))
    binary = local_provider_binary()
    assert binary is not None and binary.is_file()
    assert _sha(binary) == LOCAL_PROVIDER_RUNTIME_SHA256
    manifest = json.loads((ROOT / "artifacts/venture/manifest.json").read_text(encoding="utf-8"))
    assert manifest["sha256"] == LOCAL_PROVIDER_RUNTIME_SHA256
    assert manifest["size"] == binary.stat().st_size
    assert manifest["source"]["base_tag"] == "v0.3.1.1"
    assert manifest["upstream_appimage"]["sha256"] == RUNTIME_APPIMAGE_SHA256
    assert manifest["upstream_appimage"]["release_tag"] == f"v{RUNTIME_VERSION}"
    sums = (ROOT / "artifacts/SHA256SUMS").read_text(encoding="utf-8")
    assert f"{LOCAL_PROVIDER_RUNTIME_SHA256}  ./venture/venture-local-provider-runtime-aarch64" in sums


def test_venture_licenses_and_notices_are_tracked():
    from frameport.venture.runtime import RUNTIME_LAYOUT_FILES

    assert "usr/venture/licenses" in RUNTIME_LAYOUT_FILES
    assert "usr/venture/LICENSE" in RUNTIME_LAYOUT_FILES
    notices = (ROOT / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8")
    assert "Venture local-provider runtime" in notices
    assert "Venture upstream runtime AppImage" in notices
    assert (ROOT / "tools/poc/venture-local-provider.patch").is_file()
    assert (ROOT / "tools/poc/build_venture_local_provider.sh").is_file()


def test_local_provider_runtime_must_match_the_pinned_hash(monkeypatch, tmp_path):
    bad = tmp_path / "bad-runtime"
    bad.write_bytes(b"not the pinned runtime")
    monkeypatch.setattr("frameport.venture.local_provider_binary", lambda: bad)

    class Frame:
        def agent(self, name, **kwargs):
            assert name == "venture_runtime_status"
            return {"installed": False}

    with pytest.raises(RuntimeError, match="SHA-256 mismatch"):
        installer.ensure_venture_runtime(Frame(), Reporter())


def test_h3vr2_venture_compatibility_is_evidence_scoped():
    entry = catalog.maintained_entry("com.rustltd.h3vr2")
    assert entry is not None
    meta = catalog.venture_compatibility(entry)
    assert meta["status"] == "works"
    assert meta["tested_version"] == "20261210B"
    assert meta["runtime"] == f"{RUNTIME_VERSION}-local-provider"
    assert meta["account"] == "local"
    assert "local-provider runtime binary" in meta["notes"]
