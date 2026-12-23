"""Runtime backend choice and mapping helpers (Lepton default, Venture opt-in)."""
from __future__ import annotations

from typing import Any

RUNTIME_CHOICES = ("auto", "lepton", "venture")
RUNTIME_BACKENDS = ("lepton", "venture")
SAVE_ISOLATION_WARNING = (
    "Lepton and Venture keep separate game data. Switching runtimes keeps the old data on the Frame "
    "but does not copy saves between them."
)


def normalize_choice(value: str | None) -> str:
    choice = (value or "auto").strip().lower()
    if choice not in RUNTIME_CHOICES:
        raise ValueError(f"runtime must be one of {RUNTIME_CHOICES}, got {value!r}")
    return choice


def entry_choice(entry: dict[str, Any] | None) -> str:
    raw = (entry or {}).get("runtime")
    try:
        return normalize_choice(raw)
    except ValueError:
        return "auto"


def resolve_runtime(entry: dict[str, Any] | None, requested: str = "auto",
                    deployment: dict[str, Any] | None = None) -> str:
    choice = normalize_choice(requested)
    if choice != "auto":
        return choice
    preferred = entry_choice(entry)
    if preferred != "auto":
        return preferred
    if deployment_runtime(deployment) == "venture":
        return "venture"
    return "lepton"


def deployment_runtime(deployment: dict[str, Any] | None) -> str:
    if not isinstance(deployment, dict):
        return "lepton"
    runtime = deployment.get("runtime")
    if isinstance(runtime, dict):
        return "venture" if runtime.get("backend") == "venture" else "lepton"
    return "venture" if runtime == "venture" else "lepton"


def catalog_venture_info(entry: dict[str, Any] | str | None) -> dict[str, Any]:
    """Venture compatibility metadata for a library entry or package id."""
    from .recommend import catalog

    if isinstance(entry, str):
        meta = catalog.venture_compatibility(catalog.maintained_entry(entry))
    elif isinstance(entry, dict):
        if isinstance(entry.get("venture"), dict):
            meta = catalog.venture_compatibility(entry)
        elif entry.get("package"):
            meta = catalog.venture_compatibility(catalog.maintained_entry(entry["package"]))
        else:
            meta = {}
    else:
        meta = {}
    return meta


def venture_compatible(entry: dict[str, Any] | str | None) -> bool:
    return catalog_venture_info(entry).get("status") == "works"


def foveation_args(preference: dict[str, Any] | None) -> dict[str, str]:
    """Map the shared per-game foveation preference to Venture env settings."""
    pref = preference or {}
    mode = {"tracked": "dynamic", "fixed": "fixed", "off": "off"}.get(pref.get("mode"), "dynamic")
    level = {"lo": "low", "med": "medium", "hi": "high"}.get(pref.get("level"))
    if level is None:
        level = "medium" if mode == "fixed" else "high"
    return {"foveation": mode, "dynamic_level": level, "fixed_level": level if mode == "fixed" else "medium"}


def foveation_env(preference: dict[str, Any] | None) -> dict[str, str]:
    args = foveation_args(preference)
    return {
        "VENTURE_FOVEATION": args["foveation"],
        "VENTURE_FOVEATION_DYNAMIC_LEVEL": args["dynamic_level"],
        "VENTURE_FOVEATION_FIXED_LEVEL": args["fixed_level"],
        "DISABLE_VULKAN_FDM_INJECTION_LAYER": "1",
    }


def display_args(scale: float = 1.0, refresh_rate: float = 0.0) -> dict[str, str]:
    """Map shared render-resolution/refresh preferences to Venture configure arguments."""
    from .venture.launch import venture_display_env

    env = venture_display_env(scale, refresh_rate)
    return {"resolution": env["VENTURE_RESOLUTION"], "frame_rate": env["VENTURE_FRAME_RATE"]}


def display_env(scale: float = 1.0, refresh_rate: float = 0.0) -> dict[str, str]:
    from .venture.launch import venture_display_env

    return venture_display_env(scale, refresh_rate)
