"""Production Venture backend helpers (no Frame needed)."""
import hashlib
import json
import zipfile
from pathlib import Path

import pytest

from frameport.venture import (
    FOVEATION_MODES,
    LOCAL_PROVIDER_RUNTIME_NAME,
    LOCAL_PROVIDER_RUNTIME_SHA256,
    RUNTIME_APPIMAGE_SHA256,
    RUNTIME_VERSION,
    PlanError,
    build_plan,
    check_launch_script,
    frame_paths,
    inspect_apk,
    local_provider_binary,
    render_launch_sh,
    validate_display,
    validate_plan,
    venture_display_env,
    venture_foveation_env,
    write_plan,
)
from frameport.venture.layout import build_deployment, is_venture_deployment


def _manifest():
    from conftest import build_axml

    return build_axml([
        ("start", "manifest", [
            ("package", "str", "mr.com.rustltd.h3vr2"),
            ("versionCode", "int", 200596),
            ("versionName", "str", "20261210B"),
        ]),
        ("start", "application", []),
        ("end", "application"),
        ("end", "manifest"),
    ])


def _apk(tmp_path: Path, *, name: str = "source.apk", extra: tuple[str, ...] = ()):
    apk = tmp_path / name
    with zipfile.ZipFile(apk, "w") as z:
        z.writestr("AndroidManifest.xml", _manifest())
        z.writestr("classes.dex", b"dex")
        z.writestr("lib/arm64-v8a/libgame.so", b"elf")
        for item in extra:
            z.writestr(item, b"marker")
    return apk


def test_frame_paths_are_production_venture_layout():
    paths = frame_paths("mr.com.rustltd.h3vr2", 200596)
    assert paths.runtime_dir == f"/home/steamos/.local/share/frameport/venture/runtime/{RUNTIME_VERSION}"
    assert paths.runtime_binary.endswith("/usr/venture/venture-runtime")
    assert paths.anchor_dir == "/home/steamos/Applications/quest-frame/mr.com.rustltd.h3vr2"
    assert paths.base == paths.anchor_dir
    assert paths.game_dir.endswith("/venture/games/mr.com.rustltd.h3vr2/200596")
    assert paths.launch_sh == f"{paths.anchor_dir}/launch.sh"
    assert paths.deployment_json == f"{paths.anchor_dir}/deployment.json"
    assert paths.data_dir == f"{paths.anchor_dir}/venture-data"
    with pytest.raises(ValueError):
        frame_paths("../bad", 1)
    assert RUNTIME_APPIMAGE_SHA256 == "b12fe53d04bca3efdb2518d5988f33596d06ea1776abe43e04f886f86ef64150"


def test_launch_script_has_exclusive_venture_foveation_and_local_account():
    script = render_launch_sh(
        runtime_dir="/home/steamos/.local/share/frameport/venture/runtime/0.3.1",
        game_dir="/home/steamos/Applications/quest-frame/com.x.game/venture/games/com.x.game/7",
        data_dir="/home/steamos/Applications/quest-frame/com.x.game/venture-data",
        log_path="/home/steamos/Applications/quest-frame/com.x.game/launch.log",
        package="com.x.game",
        foveation="dynamic",
        resolution="121%",
        frame_rate="90",
    )
    assert check_launch_script(script) == []
    assert 'export VENTURE_FOVEATION=dynamic' in script
    assert "export VENTURE_RESOLUTION=121%" in script
    assert "export VENTURE_FRAME_RATE=90" in script
    assert "export DISABLE_VULKAN_FDM_INJECTION_LAYER=1" in script
    assert "--account local" in script
    assert "--no-leaderboard-writes" in script
    assert "LEPTON_ENV_" not in script and "STEAM_COMPAT_" not in script
    for mode in FOVEATION_MODES:
        env = venture_foveation_env(mode)
        assert env["VENTURE_FOVEATION"] == mode
        assert env["DISABLE_VULKAN_FDM_INJECTION_LAYER"] == "1"
    with pytest.raises(ValueError):
        venture_foveation_env("invalid")
    assert venture_display_env(1.2, 90) == {"VENTURE_RESOLUTION": "144%", "VENTURE_FRAME_RATE": "90"}
    assert validate_display("1680x1760", "72") == ("1680x1760", "72")
    with pytest.raises(ValueError):
        validate_display("5%", "72")
    with pytest.raises(ValueError):
        validate_display("runtime", "5")
    assert check_launch_script("#!/bin/sh\n--account local")  # missing required tokens


def test_bundled_local_provider_runtime_is_available(monkeypatch, tmp_path):
    monkeypatch.delenv("FRAMEPORT_VENTURE_RUNTIME_BINARY", raising=False)
    monkeypatch.setenv("FRAMEPORT_HOME", str(tmp_path))
    path = local_provider_binary()
    assert path is not None and path.name == LOCAL_PROVIDER_RUNTIME_NAME
    assert hashlib.sha256(path.read_bytes()).hexdigest() == LOCAL_PROVIDER_RUNTIME_SHA256


def test_inspect_apk_reads_manifest_identity_and_markers(tmp_path):
    apk = _apk(tmp_path)
    info = inspect_apk(apk)
    assert info.package == "mr.com.rustltd.h3vr2"
    assert info.version_code == 200596
    assert info.version_name == "20261210B"
    assert info.native_abis == ["arm64-v8a"]
    assert info.has_classes_dex
    assert not info.likely_framebridge_patched

    patched = inspect_apk(_apk(tmp_path, name="patched.apk", extra=("lib/arm64-v8a/libframe_settings.so",)))
    assert patched.likely_framebridge_patched
    assert patched.patched_markers == ["lib/arm64-v8a/libframe_settings.so"]


def test_build_plan_and_write_validate_with_content(tmp_path):
    apk = _apk(tmp_path)
    content_dir = tmp_path / "content"
    content_dir.mkdir()
    (content_dir / "footlong.base.hdog").write_bytes(b"base")
    (content_dir / "main.1.mr.com.rustltd.h3vr2.obb").write_bytes(b"obb")
    plan, info, manifest = build_plan(
        apk,
        [content_dir],
        expect_package="mr.com.rustltd.h3vr2",
    )
    assert plan["package"] == info.package == "mr.com.rustltd.h3vr2"
    assert plan["versionCode"] == 200596
    assert plan["source"] == "import" and plan["appId"] == "" and plan["binaryId"] == ""
    assert [(f["name"], f["kind"]) for f in plan["files"]] == [
        ("game.apk", "apk"),
        ("footlong.base.hdog", "asset"),
        ("main.1.mr.com.rustltd.h3vr2.obb", "obb"),
    ]
    assert len(manifest) == 2 and manifest[0]["sha256"] == plan["files"][1]["sha256"]

    game_dir = tmp_path / "game"
    game_dir.mkdir()
    for entry in plan["files"]:
        src = apk if entry["kind"] == "apk" else content_dir / entry["name"]
        (game_dir / entry["name"]).write_bytes(src.read_bytes())
    plan_path = write_plan(game_dir, plan)
    assert plan_path.is_file()
    validated = validate_plan(json.loads(plan_path.read_text()), game_dir, require_plan_json=True)
    assert validated["package"] == "mr.com.rustltd.h3vr2"
    assert validated["version_code"] == "200596"
    assert len(validated["files"]) == 3

    (game_dir / "footlong.base.hdog").write_bytes(b"tampered")
    with pytest.raises(PlanError, match="Size mismatch"):
        validate_plan(plan, game_dir, require_plan_json=True)


def test_build_plan_rejects_patched_and_bad_package(tmp_path):
    apk = _apk(tmp_path)
    content = tmp_path / "data.hdog"
    content.write_bytes(b"data")
    patched = _apk(tmp_path, name="patched.apk", extra=("lib/arm64-v8a/libopenxr_loader_generic.so",))
    with pytest.raises(PlanError, match="FramePort"):
        build_plan(patched, [content])
    plan, _, _ = build_plan(patched, [content], allow_patched=True)
    assert plan["package"] == "mr.com.rustltd.h3vr2"
    with pytest.raises(PlanError, match="does not match expected"):
        build_plan(apk, [content], expect_package="com.other.game")
    with pytest.raises(PlanError, match="Duplicate content basename"):
        build_plan(apk, [content, content])


def test_deployment_record_marks_venture_runtime(tmp_path):
    paths = frame_paths("com.x.game", 7)
    dep = build_deployment(
        package="com.x.game",
        title="Game",
        appid=123,
        version="1.0",
        version_code=7,
        paths=paths,
        plan_sha256="abc",
        content=[],
        foveation="off",
    )
    assert dep["kind"] == "quest"
    assert dep["runtime"]["backend"] == "venture"
    assert dep["runtime"]["version"] == RUNTIME_VERSION
    assert dep["account"] == {"mode": "local", "leaderboard_writes": False}
    assert dep["foveation"]["owner"] == "venture" and dep["foveation"]["host_fdm_injection"] is False
    assert is_venture_deployment(dep)
    assert not is_venture_deployment({"kind": "quest"})

