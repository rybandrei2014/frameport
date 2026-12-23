"""Frame-side Venture backend commands (stdlib agent, no Frame)."""
import hashlib
import importlib.util
import io
import json
import os
import tarfile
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
    assert a.AGENT_VERSION == 135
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
    assert "VENTURE_RESOLUTION=runtime" in launch and "VENTURE_FRAME_RATE=runtime" in launch
    assert "--no-leaderboard-writes" in launch
    assert "PLAYS_LOG=" in launch and 'echo "start $(date +%s)"' in launch
    assert not incoming.exists()

    listed = a.cmd_list_installed({})["games"]
    game = next(g for g in listed if g["package"] == "mr.com.rustltd.h3vr2")
    assert game["runtime"]["backend"] == "venture" and game["apk_present"]

    cfg = a.cmd_venture_configure({"package": "mr.com.rustltd.h3vr2", "foveation": "off", "log_level": 3,
                                    "resolution": "144%", "frame_rate": "90"})
    assert cfg["deployment"]["foveation"]["mode"] == "off"
    assert cfg["deployment"]["display"] == {"resolution": "144%", "frame_rate": "90"}
    assert "VENTURE_FOVEATION=off" in Path(prep["launch_sh"]).read_text()
    assert "VENTURE_RESOLUTION=144%" in Path(prep["launch_sh"]).read_text()
    assert "VENTURE_FRAME_RATE=90" in Path(prep["launch_sh"]).read_text()
    assert "VENTURE_LOG_LEVEL=3" in Path(prep["launch_sh"]).read_text()

    log_path = Path(prep["log"])
    log_path.write_bytes(b"line1\nline2\n")
    sess = a.cmd_venture_session_log({"package": "mr.com.rustltd.h3vr2", "max_bytes": 5})
    assert sess["cut"] and Path(sess["log"]).read_text() == "ine2\n"

    removed = a.cmd_uninstall({"package": "mr.com.rustltd.h3vr2", "keep_data": True})
    assert removed["removed"]
    assert not Path(prep["anchor"]).joinpath("deployment.json").exists()
    assert Path(prep["data_dir"]).exists()


def test_venture_runtime_update_keeps_previous_and_rollback(monkeypatch, tmp_path):
    a = load_agent(monkeypatch, tmp_path)
    install_fake_runtime(a, b"old-runtime")
    incoming = tmp_path / ".local/share/frameport/venture/incoming-runtime"
    incoming.mkdir(parents=True)
    appimage = incoming / "Venture-0.3.1-linux-aarch64.AppImage"
    appimage.write_bytes(b"appimage")
    custom = incoming / "runtime-local-provider"
    custom.write_bytes(b"new-runtime")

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
        "appimage_path": str(appimage), "sha256": sha(b"appimage"), "replace": True,
        "keep_previous": True, "delete_uploaded": True,
        "runtime_binary_path": str(custom), "runtime_binary_sha256": sha(b"new-runtime"),
        "delete_runtime_binary": True,
    })
    assert result["ok"] and result["can_rollback"]
    assert Path(result["binary"]).read_bytes() == b"new-runtime"
    assert Path(result["previous_dir"], "usr/venture/venture-runtime").read_bytes() == b"old-runtime"

    rolled = a.cmd_venture_runtime_rollback({})
    assert rolled["rolled_back"] and rolled["binary_sha256"] == sha(b"old-runtime")
    assert rolled["can_rollback"]
    rolled_back = a.cmd_venture_runtime_rollback({})
    assert rolled_back["binary_sha256"] == sha(b"new-runtime")


def _finalize_fake_game(a, pkg="mr.com.rustltd.h3vr2", title="H3VR2", version_code="200596",
                        version="20261210B"):
    prep = a.cmd_venture_prepare({"package": pkg, "title": title, "version_code": version_code})
    incoming = Path(prep["incoming"])
    apk_bytes, content_bytes = b"apk", b"content"
    (incoming / "game.apk").write_bytes(apk_bytes)
    (incoming / "footlong.base.hdog").write_bytes(content_bytes)
    plan = {
        "appId": "", "binaryId": "", "package": pkg, "version": version,
        "versionCode": int(version_code), "source": "import", "installedAddons": [],
        "files": [
            {"id": "", "name": "game.apk", "size": len(apk_bytes), "kind": "apk", "required": True,
             "sha256": sha(apk_bytes)},
            {"id": "", "name": "footlong.base.hdog", "size": len(content_bytes), "kind": "asset",
             "required": True, "sha256": sha(content_bytes)},
        ],
    }
    result = a.cmd_venture_finalize({
        "package": pkg, "title": title, "version_code": version_code, "version": version,
        "plan": plan, "foveation": "dynamic", "runtime_binary_sha256": sha(b"runtime"),
        "dynamic_level": "high", "fixed_level": "medium",
    })
    assert result["ok"]
    return prep


def test_venture_move_rebases_launcher_and_record(monkeypatch, tmp_path):
    a = load_agent(monkeypatch, tmp_path)
    install_fake_runtime(a)
    prep = _finalize_fake_game(a)
    old_base = Path(prep["base"])
    dest = tmp_path / "drive" / "FramePort"
    monkeypatch.setattr(a, "resolve_dest", lambda value: str(dest))
    monkeypatch.setattr(a, "same_device", lambda x, y: True)
    monkeypatch.setattr(a, "tree_stats", lambda root, names: (1, 1))
    monkeypatch.setattr(a, "check_base_present", lambda base, title: None)
    monkeypatch.setattr(a.shutil, "which", lambda name: None)

    r = a.cmd_move({"package": "mr.com.rustltd.h3vr2", "dest": "external", "detach": False})
    assert r["state"] == "done", r.get("error") or r
    new = dest / "mr.com.rustltd.h3vr2"
    dep = a.deployment("mr.com.rustltd.h3vr2")
    assert dep["base"] == str(new)
    assert dep["game_dir"] == str(new / "venture" / "games" / "mr.com.rustltd.h3vr2" / "200596")
    assert dep["data_dir"] == str(new / "venture-data")
    assert dep["log"] == str(new / "launch.log")
    assert (new / "venture" / "games" / "mr.com.rustltd.h3vr2" / "200596" / "game.apk").is_file()
    assert (new / "venture-data").is_dir()
    text = Path(prep["launch_sh"]).read_text()
    assert str(new / "venture" / "games" / "mr.com.rustltd.h3vr2" / "200596") in text
    assert str(new / "venture-data") in text
    assert str(old_base / "venture") not in text
    assert "VENTURE_FOVEATION=dynamic" in text
    assert "VENTURE_FOVEATION_DYNAMIC_LEVEL=high" in text
    assert "VENTURE_RESOLUTION=runtime" in text and "VENTURE_FRAME_RATE=runtime" in text


def test_venture_saves_use_venture_data_tree_and_backup_restore(monkeypatch, tmp_path):
    a = load_agent(monkeypatch, tmp_path)
    install_fake_runtime(a)
    prep = _finalize_fake_game(a)
    pkg = "mr.com.rustltd.h3vr2"
    save = Path(prep["data_dir"]) / "data/users/local" / pkg / "files/save.dat"
    save.parent.mkdir(parents=True)
    save.write_text("progress 1")

    info = a.cmd_saves_info({"package": pkg})
    assert info["files"] == 1 and info["bytes"] == len("progress 1")
    files_info = a.cmd_saves_files({"package": pkg, "op": "info"})
    assert Path(files_info["root"]) == Path(prep["data_dir"]) / "data/users/local" / pkg
    assert files_info["android"] == f"/data/users/local/{pkg}"
    monkeypatch.setattr(a, "pcvr_pids", lambda base: [123])
    assert a.cmd_saves_info({"package": pkg})["running"] is True
    monkeypatch.setattr(a, "pcvr_pids", lambda base: [])

    out, err = io.BytesIO(), io.StringIO()
    assert a.saves_backup_session({"package": pkg}, out, err) == 0
    reply = json.loads(err.getvalue().strip().splitlines()[-1])
    assert reply["ok"] and reply["result"]["files"] == 1
    archive = out.getvalue()
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as tar:
        manifest = json.loads(tar.extractfile("frameport-saves.json").read())
    assert manifest["roots"] == ["internal"]
    assert [f["path"] for f in manifest["files"]] == ["internal/files/save.dat"]

    save.write_text("lost")
    restored = io.StringIO()
    assert a.saves_restore_session({"package": pkg}, io.BytesIO(archive), restored) == 0
    reply = json.loads(restored.getvalue().strip().splitlines()[-1])
    assert reply["ok"] and reply["result"]["restored"] == 1
    assert save.read_text() == "progress 1"
    assert (Path(prep["base"]) / "saves-before-restore.tar.gz").is_file()


def test_venture_prepare_rejects_lepton_install(monkeypatch, tmp_path):
    a = load_agent(monkeypatch, tmp_path)
    anchor = Path(a.ANCHORS) / "com.x.game"
    anchor.mkdir(parents=True)
    (anchor / "deployment.json").write_text(json.dumps({"package": "com.x.game", "kind": "quest", "appid": 1}))
    with pytest_raises(a, "installed with Lepton"):
        a.cmd_venture_prepare({"package": "com.x.game", "title": "X", "version_code": "7"})
