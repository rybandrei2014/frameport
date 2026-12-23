"""PC-side Venture install flow with a fake Frame."""
import contextlib
import zipfile
from pathlib import Path

from frameport.core import library
from frameport.core.events import Reporter
from frameport.core.models import Recipe
from frameport.install import installer


def _source_apk(tmp_path: Path) -> Path:
    from conftest import build_axml

    manifest = build_axml([
        ("start", "manifest", [
            ("package", "str", "mr.com.rustltd.h3vr2"),
            ("versionCode", "int", 200596),
            ("versionName", "str", "20261210B"),
        ]),
        ("start", "application", []),
        ("end", "application"),
        ("end", "manifest"),
    ])
    apk = tmp_path / "source.apk"
    with zipfile.ZipFile(apk, "w") as z:
        z.writestr("AndroidManifest.xml", manifest)
        z.writestr("classes.dex", b"dex")
    return apk


def test_install_venture_builds_source_plan_and_finalizes(tmp_path, monkeypatch):
    apk = _source_apk(tmp_path)
    data = tmp_path / "content"
    data.mkdir()
    (data / "footlong.base.hdog").write_bytes(b"base-data")
    entry = {"package": "mr.com.rustltd.h3vr2", "title": "H3VR2", "recipe": {}, "steam_art_stale": False}
    monkeypatch.setattr(library, "game", lambda pkg: entry)
    monkeypatch.setattr(installer, "_tags", lambda pkg: ["Quest on Frame"])
    runtime = {"installed": True, "version": "0.3.1", "runtime_dir": "/r", "binary_sha256": "rt"}
    monkeypatch.setattr(installer, "ensure_venture_runtime", lambda frame, reporter: runtime)

    calls = {}
    incoming = tmp_path / "remote-incoming"

    class FakeFrame:
        def agent(self, name, **kwargs):
            calls.setdefault("agents", []).append((name, kwargs))
            if name == "venture_prepare":
                return {"incoming": str(incoming), "base": str(tmp_path / "remote-base"),
                        "free_bytes": 10 << 30, "installed": True}
            if name == "venture_finalize":
                calls["finalize"] = kwargs
                return {"ok": True, "base": kwargs.get("dest") or "/remote/base", "appid": 123}
            raise AssertionError(name)

    @contextlib.contextmanager
    def fake_transfer(frame, reporter, need):
        yield frame

    def fake_upload(xfer, items, remote_root, reporter, total, *args, **kwargs):
        root = Path(remote_root)
        root.mkdir(parents=True, exist_ok=True)
        for local, rel, _size in items:
            (root / rel).write_bytes(Path(local).read_bytes())
        return total

    monkeypatch.setattr(installer, "transfer_link", fake_transfer)
    monkeypatch.setattr(installer, "upload_files", fake_upload)
    plan = installer.InstallPlan("mr.com.rustltd.h3vr2", "H3VR2", apk, data, Recipe("mr.com.rustltd.h3vr2"))
    result = installer.install_venture(FakeFrame(), plan, Reporter())
    assert result["appid"] == 123
    assert calls["agents"][0][0] == "venture_prepare"
    assert calls["agents"][0][1]["version_code"] == 200596
    fin = calls["finalize"]
    assert fin["package"] == "mr.com.rustltd.h3vr2"
    assert fin["version"] == "20261210B"
    assert fin["foveation"] == "dynamic"
    assert fin["resolution"] == "runtime" and fin["frame_rate"] == "runtime"
    assert fin["runtime_binary_sha256"] == "rt"
    assert fin["preserve_data"] is False and fin["consume_artwork"] is False
    assert [(f["name"], f["kind"]) for f in fin["plan"]["files"]] == [
        ("game.apk", "apk"), ("footlong.base.hdog", "asset"),
    ]
    assert (incoming / "game.apk").read_bytes() == apk.read_bytes()
    assert (incoming / "footlong.base.hdog").read_bytes() == b"base-data"


def test_frame_venture_target_uses_venture_runtime():
    from frameport.targets.frame_venture import FrameVentureTarget, _foveation_args

    assert FrameVentureTarget.runtime == "venture"
    assert _foveation_args({}) == {"foveation": "dynamic", "dynamic_level": "high", "fixed_level": "medium"}
    assert _foveation_args({"mode": "off", "level": "lo"}) == {
        "foveation": "off", "dynamic_level": "low", "fixed_level": "medium",
    }
    assert _foveation_args({"mode": "fixed"}) == {
        "foveation": "fixed", "dynamic_level": "medium", "fixed_level": "medium",
    }
    assert _foveation_args({"mode": "fixed", "level": "hi"}) == {
        "foveation": "fixed", "dynamic_level": "high", "fixed_level": "high",
    }

def test_frame_venture_target_settings_preserve_and_update_display(monkeypatch):
    from frameport.targets.frame_venture import FrameVentureTarget

    monkeypatch.setattr(library, "game", lambda pkg: {"package": pkg, "recipe": {"package": pkg, "patches": {}}})
    calls = []

    class Frame:
        def agent(self, name, **kwargs):
            calls.append((name, kwargs))
            return {"ok": True}

    target = object.__new__(FrameVentureTarget)
    target.frame = Frame()
    state = {"display": {"resolution": "144%", "frame_rate": "90"}}
    target.deployment = lambda pkg: state
    target.connect = lambda: target

    def agent(name, **kwargs):
        calls.append((name, kwargs))
        if name == "venture_configure":
            state["display"] = {"resolution": kwargs["resolution"], "frame_rate": kwargs["frame_rate"]}
        return {"ok": True}

    target.frame.agent = agent
    target.set_settings("com.x", {}, foveation={"mode": "tracked", "level": "hi"})
    assert calls[-1] == ("venture_configure", {
        "package": "com.x", "foveation": "dynamic", "dynamic_level": "high", "fixed_level": "medium",
        "resolution": "144%", "frame_rate": "90",
    })
    target.set_settings("com.x", {"scale": 1.1}, foveation=None)
    assert calls[-1][1]["resolution"] == "121%" and calls[-1][1]["frame_rate"] == "90"
    target.set_settings("com.x", {"refresh_rate": 72}, foveation=None)
    assert calls[-1][1]["resolution"] == "121%" and calls[-1][1]["frame_rate"] == "72"


def test_pipeline_venture_uses_source_apk_not_build(tmp_path, monkeypatch):
    from frameport import pipeline

    apk = _source_apk(tmp_path)
    built = tmp_path / "built.apk"
    built.write_bytes(b"built")
    entry = {
        "package": "mr.com.rustltd.h3vr2",
        "title": "H3VR2",
        "apk": str(apk),
        "data_dir": None,
        "recipe": {"package": "mr.com.rustltd.h3vr2", "patches": {}, "source": "heuristics"},
        "build": {"apk": str(built)},
    }
    monkeypatch.setattr(library, "game", lambda pkg: entry)
    monkeypatch.setattr(library, "recipe_from_dict", lambda data: Recipe("mr.com.rustltd.h3vr2"))
    monkeypatch.setattr(library, "update_game", lambda pkg, fn: entry)
    calls = {}

    class Target:
        runtime = "venture"
        label = "Frame"

        def install(self, package, title, apk_path, data_dir, recipe, reporter, apk_only=False, data_files=None):
            calls["apk"] = apk_path
            calls["apk_only"] = apk_only
            return {"base": "/base", "appid": 7}

        def add_to_library(self, packages, reporter):
            calls["library"] = packages

    out = pipeline.install_game("mr.com.rustltd.h3vr2", Target(), Reporter())
    assert calls["apk"] == apk and calls["library"] == ["mr.com.rustltd.h3vr2"]
    assert out["appid"] == 7 and out["launch_test_required"]
