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
        if foveation is None and not settings:
            return {"unchanged": True}
        from ..core import library
        from ..core.controllers import effective_adapter_settings, scale_default
        from ..patches.settings import foveation_preference
        from ..runtimes import display_args

        entry = library.game(package) or {}
        recipe = library.recipe_from_dict(entry["recipe"]) if entry.get("recipe") else None
        effective = effective_adapter_settings(recipe.patches if recipe else {})
        effective["scale"] = effective.get("scale", scale_default())
        for key in ("scale", "refresh_rate"):
            if key in settings:
                effective[key] = settings[key]
        preference = foveation if foveation is not None else foveation_preference(entry)
        args = {**_foveation_args(preference),
                **display_args(effective["scale"], effective.get("refresh_rate", 0.0))}
        return self.connect().frame.agent("venture_configure", package=package, **args)
