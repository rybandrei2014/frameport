#!/usr/bin/env python3
"""Unit tests for the Phase 0 Venture PoC harness (stdlib unittest only)."""

from __future__ import annotations

import json
import struct
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools" / "poc"))
import venture_poc as vp  # noqa: E402


def _len8(n: int) -> bytes:
    if n < 0x80:
        return bytes([n])
    return bytes([0x80 | (n >> 8), n & 0xFF])


def _len16(n: int) -> bytes:
    if n < 0x8000:
        return struct.pack("<H", n)
    return struct.pack("<HH", 0x8000 | (n >> 16), n & 0xFFFF)


def _string_pool(strings: list[str], utf8: bool = True) -> bytes:
    offsets: list[int] = []
    data = bytearray()
    for text in strings:
        offsets.append(len(data))
        if utf8:
            raw = text.encode("utf-8")
            u16len = len(text.encode("utf-16-le")) // 2
            data += _len8(u16len) + _len8(len(raw)) + raw + b"\x00"
        else:
            raw = text.encode("utf-16-le")
            data += _len16(len(raw) // 2) + raw + b"\x00\x00"
    header_size = 28
    strings_start = header_size + 4 * len(strings)
    size = strings_start + len(data)
    flags = 0x100 if utf8 else 0
    chunk = struct.pack(
        "<HHIIIIII",
        0x0001,
        header_size,
        size,
        len(strings),
        0,
        flags,
        strings_start,
        0,
    )
    chunk += struct.pack(f"<{len(strings)}I", *offsets)
    return chunk + bytes(data)


def _resource_map(ids: list[int]) -> bytes:
    return struct.pack("<HHI", 0x0180, 8, 8 + 4 * len(ids)) + struct.pack(f"<{len(ids)}I", *ids)


def _attr(name_idx: int, raw: int, dtype: int, data: int) -> bytes:
    return struct.pack("<IIIHBBI", 0xFFFFFFFF, name_idx, raw, 8, 0, dtype, data)


def _start_element(name_idx: int, attrs: list[bytes]) -> bytes:
    header_size = 16
    attr_start = 20
    attr_size = 20
    size = header_size + attr_start + attr_size * len(attrs)
    chunk = struct.pack("<HHIII", 0x0102, header_size, size, 1, 0xFFFFFFFF)
    chunk += struct.pack("<IIHHHHHH", 0xFFFFFFFF, name_idx, attr_start, attr_size, len(attrs), 0, 0, 0)
    return chunk + b"".join(attrs)


def _end_element(name_idx: int) -> bytes:
    return struct.pack("<HHIII", 0x0103, 16, 24, 1, 0xFFFFFFFF) + struct.pack("<II", 0xFFFFFFFF, name_idx)


def build_manifest_axml(
    *,
    utf8: bool = True,
    package: str = "com.rustltd.h3vr2",
    version_code: int = 20261130,
    version_name: str = "20261130D",
    version_code_major: int | None = None,
    min_sdk: int = 29,
    target_sdk: int = 32,
    label: str = "H3VR2",
) -> bytes:
    strings = [
        "versionCode",  # 0
        "versionName",  # 1
        "versionCodeMajor",  # 2
        "minSdkVersion",  # 3
        "targetSdkVersion",  # 4
        "label",  # 5
        "package",  # 6
        "manifest",  # 7
        "application",  # 8
        "uses-sdk",  # 9
        package,  # 10
        version_name,  # 11
        label,  # 12
    ]
    resource_ids = [0x0101021B, 0x0101021C, 0x01010576, 0x0101020C, 0x01010270, 0x01010001, 0]

    manifest_attrs = [
        _attr(6, 10, 0x03, 10),
        _attr(0, 0xFFFFFFFF, 0x10, version_code),
        _attr(1, 11, 0x03, 11),
    ]
    if version_code_major is not None:
        manifest_attrs.append(_attr(2, 0xFFFFFFFF, 0x10, version_code_major))
    sdk_attrs = [
        _attr(3, 0xFFFFFFFF, 0x10, min_sdk),
        _attr(4, 0xFFFFFFFF, 0x10, target_sdk),
    ]
    app_attrs = [_attr(5, 12, 0x03, 12)]

    chunks = [
        _string_pool(strings, utf8=utf8),
        _resource_map(resource_ids),
        _start_element(7, manifest_attrs),
        _start_element(9, sdk_attrs),
        _end_element(9),
        _start_element(8, app_attrs),
        _end_element(8),
        _end_element(7),
    ]
    body = b"".join(chunks)
    total = 8 + len(body)
    return struct.pack("<HHI", 0x0003, 8, total) + body


def make_apk(
    directory: Path,
    *,
    name: str = "game.apk",
    patched: bool = False,
    manifest_kwargs: dict | None = None,
    abis: tuple[str, ...] = ("arm64-v8a",),
    dex: bool = True,
) -> Path:
    apk = directory / name
    with zipfile.ZipFile(apk, "w") as archive:
        archive.writestr("AndroidManifest.xml", build_manifest_axml(**(manifest_kwargs or {})))
        if dex:
            archive.writestr("classes.dex", b"dex\n035\x00" + b"\x00" * 64)
        for abi in abis:
            archive.writestr(f"lib/{abi}/libunity.so", b"\x7fELF" + b"\x00" * 64)
        if patched:
            archive.writestr("lib/arm64-v8a/libframe_settings.so", b"\x7fELF" + b"\x00" * 64)
    return apk


class ManifestTests(unittest.TestCase):
    def test_utf8_pool(self):
        info = vp.parse_binary_manifest(build_manifest_axml(utf8=True))
        self.assertEqual(info.package, "com.rustltd.h3vr2")
        self.assertEqual(info.version_code, 20261130)
        self.assertEqual(info.version_name, "20261130D")
        self.assertEqual(info.label, "H3VR2")
        self.assertEqual(info.min_sdk, 29)
        self.assertEqual(info.target_sdk, 32)
        self.assertEqual(info.version_code_major, 0)

    def test_utf16_pool(self):
        info = vp.parse_binary_manifest(build_manifest_axml(utf8=False, version_name="20261119E"))
        self.assertEqual(info.package, "com.rustltd.h3vr2")
        self.assertEqual(info.version_name, "20261119E")
        self.assertEqual(info.version_code, 20261130)

    def test_version_code_major(self):
        info = vp.parse_binary_manifest(build_manifest_axml(version_code=7, version_code_major=2))
        self.assertEqual(info.version_code_major, 2)
        self.assertEqual(info.version_code, (2 << 32) | 7)

    def test_bad_manifest_rejected(self):
        with self.assertRaises(vp.ManifestError):
            vp.parse_binary_manifest(b"not xml")


class SafeNameTests(unittest.TestCase):
    def test_safe_name(self):
        for good in ("game.apk", "footlong.main.hdog", "main.1.com.rustltd.h3vr2.obb"):
            self.assertTrue(vp.safe_name(good), good)
        for bad in ("", "CON", "nul.txt", "com1", "a/b", "a\\b", "x.", "x ", "a*b", "a\tb"):
            self.assertFalse(vp.safe_name(bad), bad)

    def test_safe_package(self):
        self.assertTrue(vp.safe_package("com.rustltd.h3vr2"))
        for bad in ("", "nodot", ".com.x", "com..x", "com/x", "com x"):
            self.assertFalse(vp.safe_package(bad), bad)


class PlanTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.apk = make_apk(self.root)
        self.content = self.root / "content"
        self.content.mkdir()
        (self.content / "footlong.main.hdog").write_bytes(b"hdog-1" * 10)
        (self.content / "footlong.patch.hdog").write_bytes(b"hdog-2" * 5)
        (self.content / "main.1.com.rustltd.h3vr2.obb").write_bytes(b"obb" * 7)

    def tearDown(self):
        self.tmp.cleanup()

    def test_build_plan_kinds_and_hashes(self):
        plan, info, manifest = vp.build_plan(self.apk, [self.content], expect_package="com.rustltd.h3vr2")
        self.assertEqual(plan["source"], "import")
        self.assertEqual(plan["appId"], "")
        self.assertEqual(plan["binaryId"], "")
        self.assertEqual(plan["package"], "com.rustltd.h3vr2")
        self.assertEqual(plan["version"], "20261130D")
        self.assertIsInstance(plan["versionCode"], int)
        kinds = {f["name"]: f["kind"] for f in plan["files"]}
        self.assertEqual(kinds["game.apk"], "apk")
        self.assertEqual(kinds["footlong.main.hdog"], "asset")
        self.assertEqual(kinds["footlong.patch.hdog"], "asset")
        self.assertEqual(kinds["main.1.com.rustltd.h3vr2.obb"], "obb")
        for f in plan["files"]:
            self.assertEqual(f["id"], "")
            self.assertEqual(len(f["sha256"]), 64)
            self.assertGreater(f["size"], 0)
        vp.validate_plan(plan)

    def test_non_expansion_obb_is_asset(self):
        (self.content / "random.obb").write_bytes(b"not-an-expansion")
        plan, _, _ = vp.build_plan(self.apk, [self.content])
        kinds = {f["name"]: f["kind"] for f in plan["files"]}
        self.assertEqual(kinds["random.obb"], "asset")
        self.assertEqual(kinds["main.1.com.rustltd.h3vr2.obb"], "obb")

    def test_patched_apk_refused_by_default(self):
        patched = make_apk(self.root, name="patched.apk", patched=True)
        info = vp.inspect_apk(patched)
        self.assertTrue(info.likely_framebridge_patched)
        self.assertIn("lib/arm64-v8a/libframe_settings.so", info.patched_markers)
        with self.assertRaises(vp.PocError):
            vp.build_plan(patched, [self.content])
        plan, _, _ = vp.build_plan(patched, [self.content], allow_patched=True)
        self.assertEqual(plan["files"][0]["name"], "game.apk")

    def test_package_mismatch_refused(self):
        with self.assertRaises(vp.PocError):
            vp.build_plan(self.apk, [self.content], expect_package="com.other.game")

    def test_validate_plan_rejections(self):
        plan, _, _ = vp.build_plan(self.apk, [self.content])
        bad_cases = []
        p = json.loads(json.dumps(plan))
        p["files"] = [f for f in p["files"] if f["kind"] != "apk"]
        bad_cases.append(p)
        p = json.loads(json.dumps(plan))
        p["files"].append({"id": "x", "name": "bad.obb", "size": 1, "kind": "obb", "sha256": ""})
        p["files"][-1]["name"] = "bad.asset"
        bad_cases.append(p)
        p = json.loads(json.dumps(plan))
        p["files"].append({"id": "x", "name": "plan.json", "size": 1, "kind": "asset"})
        bad_cases.append(p)
        p = json.loads(json.dumps(plan))
        p["files"].append({"id": "x", "name": "GAME.APK", "size": 1, "kind": "asset"})
        bad_cases.append(p)
        p = json.loads(json.dumps(plan))
        p["files"][0]["sha256"] = "ABC"
        bad_cases.append(p)
        p = json.loads(json.dumps(plan))
        p["versionCode"] = "abc"
        bad_cases.append(p)
        p = json.loads(json.dumps(plan))
        p["package"] = "../evil"
        bad_cases.append(p)
        p = json.loads(json.dumps(plan))
        p["installedAddons"] = ["not-a-file-sku"]
        bad_cases.append(p)
        for bad in bad_cases:
            with self.assertRaises(vp.PlanError, msg=json.dumps(bad)[:200]):
                vp.validate_plan(bad)

    def test_validate_plan_game_dir(self):
        plan, _, _ = vp.build_plan(self.apk, [self.content])
        game_dir = self.root / "game"
        game_dir.mkdir()
        (game_dir / "game.apk").write_bytes(self.apk.read_bytes())
        for entry in plan["files"]:
            if entry["kind"] == "apk":
                continue
            (game_dir / entry["name"]).write_bytes((self.content / entry["name"]).read_bytes())
        vp.validate_plan(plan, game_dir=game_dir)
        (game_dir / "footlong.main.hdog").write_bytes(b"wrong")
        with self.assertRaises(vp.PlanError):
            vp.validate_plan(plan, game_dir=game_dir)


class LaunchScriptTests(unittest.TestCase):
    def render(self, mode="off", dynamic="high", fixed="medium"):
        return vp.render_launch_sh(
            runtime_dir="/home/steamos/.local/share/frameport/poc/venture-0.3.1",
            game_dir="/home/steamos/.local/share/frameport/poc/h3vr2/venture/games/com.rustltd.h3vr2/20261130",
            data_dir="/home/steamos/.local/share/frameport/poc/h3vr2/venture-data",
            log_path="/home/steamos/.local/share/frameport/poc/h3vr2/launch.log",
            package="com.rustltd.h3vr2",
            foveation=mode,
            dynamic_level=dynamic,
            fixed_level=fixed,
        )

    def test_modes_and_env(self):
        for mode in ("off", "fixed", "dynamic"):
            script = self.render(mode)
            self.assertEqual(vp.check_launch_script(script), [])
            self.assertIn(f"export VENTURE_FOVEATION={mode}", script)
            self.assertIn("export DISABLE_VULKAN_FDM_INJECTION_LAYER=1", script)
            self.assertIn("--account local", script)
            self.assertIn("--no-leaderboard-writes", script)
            self.assertIn("VENTURE_FOVEATION_FIXED_LEVEL=medium", script)
            self.assertIn("VENTURE_FOVEATION_DYNAMIC_LEVEL=high", script)

    def test_foveation_mapping_validation(self):
        env = vp.venture_foveation_env("fixed", dynamic_level="low", fixed_level="high")
        self.assertEqual(env["VENTURE_FOVEATION"], "fixed")
        self.assertEqual(env["VENTURE_FOVEATION_FIXED_LEVEL"], "high")
        self.assertEqual(env["VENTURE_FOVEATION_DYNAMIC_LEVEL"], "low")
        self.assertEqual(env["DISABLE_VULKAN_FDM_INJECTION_LAYER"], "1")
        with self.assertRaises(vp.PocError):
            vp.render_launch_sh(
                runtime_dir="/r",
                game_dir="/g",
                data_dir="/d",
                log_path="/l",
                package="com.rustltd.h3vr2",
                foveation="tracked",
            )
        with self.assertRaises(vp.PocError):
            vp.venture_foveation_env("fixed", dynamic_level="extreme", fixed_level="medium")

    def test_check_detects_lepton_and_valve_env(self):
        script = self.render("off")
        tampered = script.replace(
            "export DISABLE_VULKAN_FDM_INJECTION_LAYER=1",
            "export ENABLE_VULKAN_FDM_INJECTION_LAYER=1\nexport FDM_DEBUG=enable",
        )
        self.assertNotEqual(script, tampered)
        problems = vp.check_launch_script(tampered)
        self.assertTrue(any("ENABLE_VULKAN_FDM_INJECTION_LAYER" in p for p in problems))
        self.assertTrue(any("FDM_DEBUG" in p for p in problems))


class StagingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.apk = make_apk(self.root)
        self.content = self.root / "content"
        self.content.mkdir()
        (self.content / "footlong.main.hdog").write_bytes(b"hdog" * 8)

    def tearDown(self):
        self.tmp.cleanup()

    def test_stage_builds_layout_and_deployment(self):
        out = self.root / "staging"
        result = vp.stage_poc(
            apk_path=self.apk,
            content_paths=[self.content],
            out_dir=out,
            frame_root="/home/steamos/.local/share/frameport/poc/h3vr2",
            foveation="fixed",
            dynamic_level="medium",
            fixed_level="low",
        )
        self.assertTrue(result["ok"])
        dep = json.loads((out / "deployment.json").read_text(encoding="utf-8"))
        self.assertEqual(dep["schema"], vp.POC_SCHEMA)
        self.assertEqual(dep["package"], "com.rustltd.h3vr2")
        self.assertEqual(dep["version_code"], 20261130)
        self.assertEqual(dep["account"], {"mode": "local", "leaderboard_writes": False})
        self.assertEqual(dep["foveation"], {"mode": "fixed", "dynamic_level": "medium", "fixed_level": "low"})
        self.assertEqual(dep["runtime"]["version"], "0.3.1")
        self.assertEqual(dep["apk"]["artifact"], "original")
        game_dir = out / "venture" / "games" / "com.rustltd.h3vr2" / "20261130"
        plan = json.loads((game_dir / "plan.json").read_text(encoding="utf-8"))
        vp.validate_plan(plan, game_dir=game_dir)
        script = (out / "launch.sh").read_text(encoding="utf-8")
        self.assertEqual(vp.check_launch_script(script), [])
        self.assertIn("export VENTURE_FOVEATION=fixed", script)
        self.assertIn("export VENTURE_FOVEATION_FIXED_LEVEL=low", script)

    def test_stage_rejects_patched_without_flag(self):
        patched = make_apk(self.root, name="patched.apk", patched=True)
        with self.assertRaises(vp.PocError):
            vp.stage_poc(apk_path=patched, content_paths=[self.content], out_dir=self.root / "out")
        result = vp.stage_poc(
            apk_path=patched,
            content_paths=[self.content],
            out_dir=self.root / "out-negative",
            allow_patched=True,
        )
        dep = result["deployment_record"]
        self.assertEqual(dep["apk"]["artifact"], "patched-negative-experiment")


class RemoteAndRuntimeTests(unittest.TestCase):
    def test_pinned_runtime_constants(self):
        self.assertEqual(vp.VENTURE_RELEASE_TAG, "v0.3.1")
        self.assertTrue(vp.VENTURE_APPIMAGE_URL.endswith("Venture-0.3.1-linux-aarch64.AppImage"))
        self.assertEqual(len(vp.VENTURE_APPIMAGE_SHA256), 64)
        self.assertIn("usr/venture/venture-runtime", vp.RUNTIME_LAYOUT_FILES)

    def test_remote_scripts_compile(self):
        for name in (
            "_REMOTE_VERIFY_SCRIPT",
            "_REMOTE_SHORTCUT_SCRIPT",
            "_REMOTE_CLEANUP_SCRIPT",
            "_REMOTE_LEPTON_CHECK_SCRIPT",
            "_REMOTE_RUNTIME_INSTALL_SCRIPT",
        ):
            script = getattr(vp, name)
            compile(script, name, "exec")
        self.assertIn("section uname", vp._REMOTE_BASELINE_SCRIPT)

    def test_remote_shortcut_script_uses_agent_helpers(self):
        script = vp._REMOTE_SHORTCUT_SCRIPT
        self.assertIn("agent.upsert_shortcut", script)
        self.assertIn("agent.library_users", script)
        self.assertIn("agent.shortcut_lock", script)
        self.assertIn('tag = payload.get("tag", "Venture PoC")', script)

    def test_cleanup_script_guards_roots(self):
        script = vp._REMOTE_CLEANUP_SCRIPT
        self.assertIn("Refusing to remove path outside PoC roots", script)
        self.assertIn("remove_runtime", script)
        self.assertIn("keep_data", script)

    def test_cleanup_keep_data_uses_runtime_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "poc"
            runtime = base / "runtime"
            game_dir = root / "game"
            data_dir = root / "data"
            game_dir.mkdir(parents=True)
            data_dir.mkdir()
            runtime.mkdir()
            (game_dir / "game.apk").write_bytes(b"apk")
            (data_dir / "save.dat").write_bytes(b"save")
            (runtime / "venture-runtime").write_bytes(b"bin")
            launch_sh = root / "launch.sh"
            deployment = root / "deployment.json"
            launch_sh.write_text("#!/bin/sh\n", encoding="utf-8")
            deployment.write_text("{}", encoding="utf-8")
            payload = {
                "paths": {
                    "frame_root": str(root),
                    "game_dir": str(game_dir),
                    "launch_sh": str(launch_sh),
                    "deployment_json": str(deployment),
                    "data_dir": str(data_dir),
                    "anchor_dir": "",
                },
                "runtime_dir": str(runtime),
                "keep_data": True,
                "remove_runtime": False,
                "remove_shortcut": False,
            }
            result = subprocess.run(
                [sys.executable, "-c", vp._REMOTE_CLEANUP_SCRIPT],
                input=json.dumps(payload),
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            report = json.loads(result.stdout)
            self.assertTrue(report["ok"])
            self.assertFalse(game_dir.exists())
            self.assertFalse(launch_sh.exists())
            self.assertFalse(deployment.exists())
            self.assertTrue(data_dir.is_dir())
            self.assertTrue((runtime / "venture-runtime").is_file())
            self.assertIn(str(data_dir), report["kept"])
            self.assertIn(str(runtime), report["kept"])

    def test_summarize_log_extracts_timeline_and_markers(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "launch.log"
            log.write_text(
                "     100.000 1234 I [timeline] t=1m fps=90.0 worst_frame_ms=12.0 long_frames=1 "
                "frame_ms=8.0/9.0/10.0 cpu=120% top=\"UnityMain 50%\" gpu_busy=40% gpu_frame_ms=3.0 "
                "wait_ms=2.0 app_ms=3.0 prep_ms=0.2 end_ms=0.1 margin_ms=10.0 min_margin_ms=5.0 "
                "late=0 timeouts=100 eye=2016x2016 rec=2016x2016 faults=10 hard_faults=0 read_mib=1.0 "
                "machine_cpu=30% cpu_mhz=2000/3000 cpu_c=50 private_mib=1000 gpu_mib=500/7000 "
                "threads=100\n"
                "     160.000 1234 I [timeline] t=2m fps=80.0 worst_frame_ms=20.0 long_frames=2 "
                "frame_ms=9.0/10.0/11.0 cpu=110% top=\"UnityMain 50%\" gpu_busy=50% gpu_frame_ms=4.0 "
                "wait_ms=2.5 app_ms=3.5 prep_ms=0.2 end_ms=0.1 margin_ms=9.0 min_margin_ms=4.0 "
                "late=1 timeouts=110 eye=2016x2016 rec=2016x2016 faults=20 hard_faults=1 read_mib=2.0 "
                "machine_cpu=35% cpu_mhz=2100/3000 cpu_c=55 private_mib=1100 gpu_mib=600/7000 "
                "threads=101\n"
                "     161.000 1234 I [xr] Frames submitted=100 xrEndFrame_errors=0 submission_fps=90.0\n"
                "     162.000 1234 I [xr] Eye gaze: available (SteamVR/OpenXR); foveated rendering follows it\n"
                "     163.000 1234 I [gfx] Foveation: eye-tracked with density maps (32x32 pixels per texel)\n"
                "     164.000 1234 I [Unity] [Content] System initialized!\n"
                "     165.000 1234 I [Unity] ItemDb regenerated!\n",
                encoding="utf-8",
            )
            report = vp.summarize_log(log, "I")
            self.assertEqual(report["label"], "I")
            self.assertEqual(report["duration_s"], 65.0)
            self.assertEqual(report["timeline_samples"], 2)
            self.assertEqual(report["fps"]["median"], 85.0)
            self.assertEqual(report["frame_ms_p50"]["median"], 8.5)
            self.assertEqual(report["long_frames_total"], 3)
            self.assertEqual(report["frames_submitted_max"], 100)
            self.assertEqual(report["xr_end_frame_errors_max"], 0)
            self.assertTrue(report["markers"]["system_initialized"])
            self.assertTrue(report["markers"]["itemdb_regenerated"])
            self.assertTrue(report["foveation"]["eye_gaze_available"])
            self.assertTrue(report["foveation"]["eye_tracked_density"])

    def test_lepton_launch_checks_and_starts_anchor(self):
        calls = []

        def fake_run_remote(args, command, input_text=None, timeout=120):
            calls.append(command)
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        args = SimpleNamespace(
            host="steamos@frame",
            port=None,
            identity=None,
            ssh_option=[],
            package="com.rustltd.h3vr2",
            anchor=None,
            unit="frameport-poc-lepton-fallback",
            no_systemd=False,
        )
        with patch.object(vp, "run_remote", fake_run_remote):
            report = vp.cmd_remote_lepton_launch(args)
        self.assertTrue(report["ok"])
        self.assertTrue(report["anchor"].endswith("/Applications/quest-frame/com.rustltd.h3vr2"))
        self.assertEqual(len(calls), 2)
        self.assertIn("test -x", calls[0])
        self.assertIn("systemd-run --user", calls[1])
        self.assertIn("frameport-poc-lepton-fallback", calls[1])

    def test_benchmark_report_groups_labels(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            logs = []
            for label, name, fps in (("V", "v1.log", 90.0), ("I", "i1.log", 80.0), ("I", "i2.log", 100.0)):
                log = base / name
                log.write_text(
                    f"     100.000 1234 I [timeline] t=1m fps={fps} worst_frame_ms=12.0 long_frames=0 "
                    "frame_ms=8.0/9.0/10.0 cpu=120% top=\"UnityMain 50%\" gpu_busy=40% gpu_frame_ms=3.0 "
                    "wait_ms=2.0 app_ms=3.0 prep_ms=0.2 end_ms=0.1 margin_ms=10.0 min_margin_ms=5.0 "
                    "late=0 timeouts=100 eye=2016x2016 rec=2016x2016 faults=10 hard_faults=0 read_mib=1.0 "
                    "machine_cpu=30% cpu_mhz=2000/3000 cpu_c=50 private_mib=1000 gpu_mib=500/7000 "
                    "threads=100\n",
                    encoding="utf-8",
                )
                logs.append((label, log))
            report = vp.build_benchmark_report(logs)
            self.assertEqual(report["arms"]["V"]["samples"], 1)
            self.assertEqual(report["arms"]["I"]["samples"], 2)
            self.assertEqual(report["arms"]["I"]["fps"]["median"], 90.0)
            self.assertEqual(len(report["samples"]), 3)

    def test_custom_runtime_url_requires_sha(self):
        class Args:
            url = "https://example.invalid/other.AppImage"
            sha256 = None
            out = None
        with self.assertRaises(vp.PocError):
            vp.cmd_runtime_fetch_local(Args())


if __name__ == "__main__":
    unittest.main()
