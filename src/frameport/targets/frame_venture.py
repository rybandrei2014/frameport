"""Steam Frame target using the Venture runtime backend (opt-in)."""
from __future__ import annotations

from pathlib import Path

from ..core.events import Reporter
from ..core.models import Recipe
from ..install import installer
from .frame_lepton import FrameLeptonTarget


def _foveation_args(preference: dict | None) -> dict:
    pref = preference or {}
    mode = {"tracked": "dynamic", "fixed": "fixed", "off": "off"}.get(pref.get("mode"), "dynamic")
    level = {"lo": "low", "med": "medium", "hi": "high"}.get(pref.get("level"), "high")
    return {"foveation": mode, "dynamic_level": level, "fixed_level": level}


class FrameVentureTarget(FrameLeptonTarget):
    runtime = "venture"

    def install(self, package, title, apk: Path, data_dir, recipe: Recipe, reporter: Reporter, apk_only=False,
                data_files=None):
        plan = installer.InstallPlan(package, title, apk, data_dir, recipe, apk_only, dest=self.install_dest(),
                                     data_files=data_files)
        return installer.install_venture(self.connect().frame, plan, reporter)

    def update_existing(self, entry, deployment, plan, recipe, reporter, manifest=None):
        apk = Path(entry["apk"])
        data_dir = Path(entry["data_dir"]) if entry.get("data_dir") else None
        return self.install(entry["package"], entry.get("title") or entry["package"], apk, data_dir, recipe,
                            reporter, False, data_files=entry.get("data_files"))

    def session_log(self, package):
        frame = self.connect().frame
        res = frame.agent("venture_session_log", package=package, timeout=180)
        res["text"] = frame.get_text(res["log"]) if res.get("log") and res.get("log_size") else ""
        return res

    def set_settings(self, package, settings, *, foveation=None):
        if foveation is None:
            return {"unchanged": True}
        args = _foveation_args(foveation)
        return self.connect().frame.agent("venture_configure", package=package, **args)
