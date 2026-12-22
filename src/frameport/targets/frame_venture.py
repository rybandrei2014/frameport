"""Steam Frame target using the Venture runtime backend (opt-in)."""
from __future__ import annotations

from pathlib import Path

from ..core.events import Reporter
from ..core.models import Recipe
from ..install import installer
from ..runtimes import foveation_args
from .frame_lepton import FrameLeptonTarget


def _foveation_args(preference: dict | None) -> dict:
    return foveation_args(preference)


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

    def launch_test(self, package, reporter, seconds=45):
        from ..validate import device

        return device.launch_test(self.connect().frame, package, reporter, seconds, runtime="venture")

    def session_log(self, package):
        return super().session_log(package)

    def set_settings(self, package, settings, *, foveation=None):
        if foveation is None:
            return {"unchanged": True}
        args = _foveation_args(foveation)
        return self.connect().frame.agent("venture_configure", package=package, **args)
