"""Frame-side Venture backend commands (stdlib agent, no Frame)."""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
from types import SimpleNamespace

AGENT = Path(__file__).resolve().parents[1] / "agent" / "frameport_agent.py"


def load_agent(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    spec = importlib.util.spec_from_file_location("frameport_agent", AGENT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.HOME = str(tmp_path)
    mod.STEAM = os.path.join(mod.HOME, ".local/share/Steam")
    mod.ANCHORS = os.path.join(mod.HOME, "Applications/quest-frame")
    mod.VENTURE_ROOT = os.path.join(mod.HOME, ".local/share/frameport/venture")
    mod.VENTURE_RUNTIME_DIR = os.path.join(mod.VENTURE_ROOT, "runtime", mod.VENTURE_RUNTIME_VERSION)
    mod.VENTURE_RUNTIME_BINARY = os.path.join(mod.VENTURE_RUNTIME_DIR, "usr/venture/venture-runtime")
    monkeypatch.setattr(mod.os, "statvfs", lambda p: SimpleNamespace(f_bavail=100, f_frsize=1), raising=False)
    monkeypatch.setattr(mod, "pcvr_pids", lambda base: [])
    return mod


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def install_fake_runtime(a, binary_bytes=b"runtime"):
    root = Path(a.VENTURE_RUNTIME_DIR)
    for rel in a.VENTURE_LAYOUT_FILES:
        path = root / rel
        if rel == "usr/venture/venture-runtime":
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(binary_bytes)
            os.chmod(path, 0o755)
        elif rel.endswith(".jar") or rel.endswith(".so") or rel.endswith("LICENSE") or rel.endswith("jdk"):
            if rel.endswith("jdk"):
                path.mkdir(parents=True, exist_ok=True)
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"x")
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"x")
    return root


def test_venture_runtime_status_and_prepare(monkeypatch, tmp_path):
    a = load_agent(monkeypatch, tmp_path)
    assert a.AGENT_VERSION == 133
    status = a.cmd_venture_runtime_status({})
    assert status["installed"] is False
    assert status["missing"]
    prep = a.cmd_venture_runtime_prepare({})
    assert Path(prep["incoming"]).is_dir()
    assert prep["version"] == "0.3.1"

    root = install_fake_runtime(a)
    status = a.cmd_venture_runtime_status({"expected_binary_sha256": sha(b"runtime")})
    assert status["installed"] and status["executable"]
    assert status["binary_matches"] is True
    assert Path(status["binary"]).is_file() and Path(status["binary"]).parent == root / "usr/venture"


def test_venture_runtime_install_extracts_and_optional_binary(monkeypatch, tmp_path):
    a = load_agent(monkeypatch, tmp_path)
    incoming = tmp_path / ".local/share/frameport/venture/incoming-runtime"
    incoming.mkdir(parents=True)
    appimage = incoming / "Venture-0.3.1-linux-aarch64.AppImage"
    appimage.write_bytes(b"appimage")
    custom = incoming / "runtime-local-provider"
    custom.write_bytes(b"custom-runtime")

    def fake_run(cmd, **kw):
        root = Path(kw["cwd"]) / "squashfs-root"
        for rel in a.VENTURE_LAYOUT_FILES:
            p = root / rel
            if rel.endswith("jdk"):
                p.mkdir(parents=True, exist_ok=True)
            else:
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(b"x")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(a.subprocess, "run", fake_run)
    result = a.cmd_venture_runtime_install({
        "appimage_path": str(appimage),
        "sha256": sha(b"appimage"),
        "replace": True,
        "delete_uploaded": True,
        "runtime_binary_path": str(custom),
        "runtime_binary_sha256": sha(b"custom-runtime"),
        "delete_runtime_binary": True,
    })
    assert result["ok"] and result["missing_layout_files"] == []
    assert Path(result["binary"]).read_bytes() == b"custom-runtime"
    assert not appimage.exists() and not custom.exists()
    assert json.loads(Path(a.VENTURE_RUNTIME_DIR, "runtime-install.json").read_text())["version"] == "0.3.1"

    with pytest_raises(a, "AppImage SHA-256 mismatch"):
        appimage.write_bytes(b"bad")
        a.cmd_venture_runtime_install({"appimage_path": str(appimage), "sha256": sha(b"appimage")})


def pytest_raises(a, text):
    class Ctx:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            assert exc_type is a.AgentError and text in str(exc), (exc_type, exc)
            return True
    return Ctx()


def test_venture_prepare_finalize_configure_list_uninstall(monkeypatch, tmp_path):
    a = load_agent(monkeypatch, tmp_path)
    install_fake_runtime(a)
    prep = a.cmd_venture_prepare({"package": "mr.com.rustltd.h3vr2", "title": "H3VR2", "version_code": "200596"})
    incoming = Path(prep["incoming"])
    apk_bytes, content_bytes = b"apk", b"content"
    (incoming / "game.apk").write_bytes(apk_bytes)
    (incoming / "footlong.base.hdog").write_bytes(content_bytes)
    plan = {
        "appId": "", "binaryId": "", "package": "mr.com.rustltd.h3vr2", "version": "20261210B",
        "versionCode": 200596, "source": "import", "installedAddons": [],
        "files": [
            {"id": "", "name": "game.apk", "size": len(apk_bytes), "kind": "apk", "required": True,
             "sha256": sha(apk_bytes)},
            {"id": "", "name": "footlong.base.hdog", "size": len(content_bytes), "kind": "asset",
             "required": True, "sha256": sha(content_bytes)},
        ],
    }
    result = a.cmd_venture_finalize({
        "package": "mr.com.rustltd.h3vr2", "title": "H3VR2", "version_code": "200596",
        "version": "20261210B", "plan": plan, "foveation": "dynamic", "runtime_binary_sha256": sha(b"runtime"),
    })
    assert result["ok"]
    dep = result["deployment"]
    assert dep["runtime"]["backend"] == "venture"
    assert dep["runtime"]["binary_sha256"] == sha(b"runtime")
    assert dep["foveation"] == {"mode": "dynamic", "owner": "venture", "host_fdm_injection": False}
    game_dir = Path(prep["game_dir"])
    assert (game_dir / "game.apk").read_bytes() == apk_bytes
    assert (game_dir / "footlong.base.hdog").read_bytes() == content_bytes
    assert (game_dir / "plan.json").is_file()
    launch = Path(prep["launch_sh"]).read_text()
    assert "VENTURE_FOVEATION=dynamic" in launch and "--account local" in launch
    assert "--no-leaderboard-writes" in launch
    assert "PLAYS_LOG=" in launch and 'echo "start $(date +%s)"' in launch
    assert not incoming.exists()

    listed = a.cmd_list_installed({})["games"]
    game = next(g for g in listed if g["package"] == "mr.com.rustltd.h3vr2")
    assert game["runtime"]["backend"] == "venture" and game["apk_present"]

    cfg = a.cmd_venture_configure({"package": "mr.com.rustltd.h3vr2", "foveation": "off", "log_level": 3})
    assert cfg["deployment"]["foveation"]["mode"] == "off"
    assert "VENTURE_FOVEATION=off" in Path(prep["launch_sh"]).read_text()
    assert "VENTURE_LOG_LEVEL=3" in Path(prep["launch_sh"]).read_text()

    log_path = Path(prep["log"])
    log_path.write_bytes(b"line1\nline2\n")
    sess = a.cmd_venture_session_log({"package": "mr.com.rustltd.h3vr2", "max_bytes": 5})
    assert sess["cut"] and Path(sess["log"]).read_text() == "ine2\n"

    removed = a.cmd_uninstall({"package": "mr.com.rustltd.h3vr2", "keep_data": True})
    assert removed["removed"]
    assert not Path(prep["anchor"]).joinpath("deployment.json").exists()
    assert Path(prep["data_dir"]).exists()


def test_venture_prepare_rejects_lepton_install(monkeypatch, tmp_path):
    a = load_agent(monkeypatch, tmp_path)
    anchor = Path(a.ANCHORS) / "com.x.game"
    anchor.mkdir(parents=True)
    (anchor / "deployment.json").write_text(json.dumps({"package": "com.x.game", "kind": "quest", "appid": 1}))
    with pytest_raises(a, "installed with Lepton"):
        a.cmd_venture_prepare({"package": "com.x.game", "title": "X", "version_code": "7"})
