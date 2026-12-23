"""Runtime choice, foveation mapping, switching, and Venture triage filters."""
import json

from frameport import pipeline, runtimes
from frameport.core import library
from frameport.core.events import Reporter
from frameport.recommend import catalog
from frameport.validate.triage import triage


def test_runtime_choice_resolution_and_defaults():
    assert runtimes.normalize_choice(None) == "auto"
    assert runtimes.normalize_choice("Venture") == "venture"
    assert runtimes.resolve_runtime({}) == "lepton"
    assert runtimes.resolve_runtime({"runtime": "auto"}) == "lepton"
    assert runtimes.resolve_runtime({"runtime": "venture"}) == "venture"
    assert runtimes.resolve_runtime({"runtime": "venture"}, "lepton") == "lepton"
    assert runtimes.resolve_runtime({}, "auto", {"runtime": {"backend": "venture"}}) == "venture"
    assert runtimes.resolve_runtime({"runtime": "auto"}, "auto", {"runtime": {"backend": "venture"}}) == "venture"
    assert runtimes.deployment_runtime({"runtime": {"backend": "venture"}}) == "venture"
    assert runtimes.deployment_runtime({}) == "lepton"
    assert "separate game data" in runtimes.SAVE_ISOLATION_WARNING


def test_venture_foveation_mapping():
    assert runtimes.foveation_args({"mode": "tracked", "level": "hi"}) == {
        "foveation": "dynamic", "dynamic_level": "high", "fixed_level": "medium",
    }
    assert runtimes.foveation_args({"mode": "fixed", "level": "lo"}) == {
        "foveation": "fixed", "dynamic_level": "low", "fixed_level": "low",
    }
    assert runtimes.foveation_args({"mode": "fixed"}) == {
        "foveation": "fixed", "dynamic_level": "medium", "fixed_level": "medium",
    }
    assert runtimes.foveation_args({"mode": "off"}) == {
        "foveation": "off", "dynamic_level": "high", "fixed_level": "medium",
    }
    env = runtimes.foveation_env({"mode": "tracked", "level": "med"})
    assert env["VENTURE_FOVEATION"] == "dynamic"
    assert env["VENTURE_FOVEATION_DYNAMIC_LEVEL"] == "medium"
    assert env["DISABLE_VULKAN_FDM_INJECTION_LAYER"] == "1"


def test_venture_display_mapping():
    assert runtimes.display_args(1.0, 0.0) == {"resolution": "runtime", "frame_rate": "runtime"}
    assert runtimes.display_args(1.2, 90.0) == {"resolution": "144%", "frame_rate": "90"}
    assert runtimes.display_args(0.5, 72.0) == {"resolution": "25%", "frame_rate": "72"}
    assert runtimes.display_args(2.0, 144.0) == {"resolution": "400%", "frame_rate": "144"}
    assert runtimes.display_args(0.9, 0.0) == {"resolution": "81%", "frame_rate": "runtime"}
    assert runtimes.display_env(1.1, 96.0) == {"VENTURE_RESOLUTION": "121%", "VENTURE_FRAME_RATE": "96"}


def test_patch_runtime_metadata_is_lepton_default_and_filters_for_venture():
    from frameport import build
    from frameport.patches import base

    base.load_all()
    adapter = base.get("frame.adapter")
    assert adapter.runtimes == ("lepton",)
    assert base.for_runtime(adapter) and base.for_runtime(adapter, "lepton")
    assert not base.for_runtime(adapter, "venture")
    custom = base.Patch()
    custom.id, custom.runtimes = "test.neutral", ("lepton", "venture")
    assert base.for_runtime(custom, "venture")
    assert [p.id for p in build.apk_patches({"frame.adapter": {}, "device.foveation": {}}, runtime="lepton")] \
        == ["frame.adapter", "device.foveation"]
    assert build.apk_patches({"frame.adapter": {}, "device.foveation": {}}, runtime="venture") == []
    assert adapter.describe()["runtimes"] == ["lepton"]


def test_venture_triage_signatures_only_for_venture_runtime():
    log = "FramePort: venture-runtime is missing or not executable: /x\n"
    venture = triage(log, "EXITED", "com.x.game", runtime="venture")
    assert any(f.id == "venture-runtime-missing" and f.severity == "fatal" for f in venture.findings)
    lepton = triage(log, "EXITED", "com.x.game", runtime="lepton")
    assert not any(f.id == "venture-runtime-missing" for f in lepton.findings)
    plan = triage("Venture: Invalid installation plan: files must be an array\n", "EXITED", "com.x.game",
                  runtime="venture")
    assert any(f.id == "venture-plan-invalid" for f in plan.findings)


def test_switch_runtime_preference_and_warning(monkeypatch):
    entry = {"package": "com.x.game", "runtime": "auto"}
    monkeypatch.setattr(library, "game", lambda pkg: entry)
    monkeypatch.setattr(library, "update_game", lambda pkg, fn: fn(entry) or entry)

    class Target:
        kind = "frame"
        runtime = "lepton"

        def deployment(self, pkg):
            return {"runtime": {"backend": "venture"}}

        def uninstall(self, pkg, keep_data=True):
            raise AssertionError("must not uninstall without --switch")

    out = pipeline.switch_runtime("com.x.game", "auto", Target(), Reporter(), switch=False)
    assert entry["runtime"] == "auto"
    assert out["runtime"] == "venture" and out["switched"] is False and "needs_switch" not in out
    assert out["from"] == "venture"
    out = pipeline.switch_runtime("com.x.game", "lepton", Target(), Reporter(), switch=False)
    assert out["runtime"] == "lepton" and out["needs_switch"] is True
    assert out["warning"] == runtimes.SAVE_ISOLATION_WARNING
    assert entry["runtime"] == "lepton"


def test_switch_runtime_reinstalls_with_kept_data(monkeypatch):
    entry = {"package": "com.x.game", "runtime": "auto"}
    monkeypatch.setattr(library, "game", lambda pkg: entry)
    monkeypatch.setattr(library, "update_game", lambda pkg, fn: fn(entry) or entry)
    calls = []

    class Target:
        kind = "frame"
        runtime = "lepton"

        def deployment(self, pkg):
            return {"runtime": {"backend": "venture"}}

        def uninstall(self, pkg, keep_data=True):
            calls.append(("uninstall", pkg, keep_data))

    monkeypatch.setattr(pipeline, "install_game", lambda pkg, target, reporter: calls.append(
        ("install", pkg, target.runtime)) or {"ok": True})
    out = pipeline.switch_runtime("com.x.game", "lepton", Target(), Reporter(), switch=True)
    assert out["switched"] and out["install"] == {"ok": True}
    assert calls == [("uninstall", "com.x.game", True), ("install", "com.x.game", "lepton")]


def test_catalog_venture_compatibility_metadata():
    entry = catalog.CatalogEntry.from_dict(
        {"package": "com.x.game", "title": "X", "venture": {"status": "works"}}, "bundled")
    assert catalog.venture_compatible(entry)
    assert catalog.venture_compatibility(entry)["status"] == "works"
    assert not catalog.venture_compatible({"venture": {"status": "issues"}})
    assert not catalog.venture_compatible({})
    h3vr2 = catalog.maintained_entry("com.rustltd.h3vr2")
    assert h3vr2 is not None and catalog.venture_compatible(h3vr2)
    meta = catalog.venture_compatibility(h3vr2)
    assert meta["tested_version"] == "20261210B" and meta["foveation"] == "dynamic"


def test_runtime_catalog_helpers_use_library_or_package():
    assert runtimes.catalog_venture_info("com.rustltd.h3vr2")["status"] == "works"
    assert runtimes.catalog_venture_info({"package": "com.rustltd.h3vr2"})["status"] == "works"
    assert runtimes.catalog_venture_info({"package": "com.x", "venture": {"status": "works"}})["status"] == "works"
    assert runtimes.venture_compatible("com.rustltd.h3vr2")
    assert not runtimes.venture_compatible("com.x.unknown")


def test_install_options_offer_venture_for_compatible_games(monkeypatch):
    from types import SimpleNamespace

    from frameport.ui.app import FramePortApp

    app = object.__new__(FramePortApp)
    app.frame_state = "connected"
    app.frame_info = {"installed": []}
    app.jobs = SimpleNamespace(busy_with=lambda pkg: None)
    compatible = {"package": "com.rustltd.h3vr2", "title": "H3VR2", "kind": "quest",
                  "recipe": {"status": "works"}}
    assert [o[0] for o in app.install_options(compatible)] == ["Install on Frame", "Install with Venture"]
    unknown = {"package": "com.x.unknown", "title": "X", "kind": "quest", "recipe": {"status": "works"}}
    assert [o[0] for o in app.install_options(unknown)] == ["Install on Frame"]


def test_target_for_resolves_runtime_choice(monkeypatch):
    from frameport.ui.app import FramePortApp

    app = object.__new__(FramePortApp)
    app.frame_state = "connected"
    app.frame_info = {"installed": []}
    app.target = object()
    app._pc_cache = None
    sentinel = object()
    calls = []

    def fake_target_for_runtime(target, runtime):
        calls.append((target, runtime))
        return sentinel

    monkeypatch.setattr(pipeline, "target_for_runtime", fake_target_for_runtime)
    monkeypatch.setattr(library, "game", lambda pkg: {"package": pkg, "runtime": "venture"})
    assert app._target_for("frame", "com.x") is sentinel
    assert calls == [(app.target, "venture")]
    monkeypatch.setattr(library, "game", lambda pkg: {"package": pkg, "runtime": "auto"})
    assert app._target_for("frame", "com.x") is sentinel
    assert calls[-1] == (app.target, "lepton")


def test_venture_update_metadata_uses_source_apk_not_lepton_build():
    from frameport import game_update
    from frameport.ui import components as C

    dep = {"package": "com.x", "runtime": {"backend": "venture"}, "sha256": "source-a", "apk_present": True}
    game = {"package": "com.x", "source_sha256": "source-a", "recipe": {},
            "build": {"sha256": "lepton-build", "apk_recipe_fp": "lepton-fp"}}
    plan = game_update.plan_update(game, dep)
    assert not plan.changed and not plan.rebuild
    assert C.install_state(game, {"installed": [dep]}) == "installed"
    game["source_sha256"] = "source-b"
    plan = game_update.plan_update(game, dep)
    assert plan.apk and plan.changed and not plan.rebuild
    assert C.install_state(game, {"installed": [dep]}) == "outdated"


def test_cli_compatible_lists_tested_profiles(monkeypatch):
    from typer.testing import CliRunner

    from frameport import cli

    monkeypatch.setattr(cli.library, "games", lambda: [
        {"package": "com.rustltd.h3vr2", "title": "H3VR2", "runtime": "auto"},
        {"package": "com.x.unknown", "title": "X", "runtime": "auto"},
    ])
    res = CliRunner().invoke(cli.app, ["compatible", "--json"])
    assert res.exit_code == 0, res.output
    rows = json.loads(res.output)
    assert [r["package"] for r in rows] == ["com.rustltd.h3vr2"]
    assert rows[0]["tested_version"] == "20261210B" and rows[0]["runtime"] == "lepton"
