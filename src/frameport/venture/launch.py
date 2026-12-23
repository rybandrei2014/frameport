"""Venture launch script generation with exclusive foveation ownership."""
from __future__ import annotations

import posixpath
import shlex

from .runtime import normalize_frame_path, safe_package

FOVEATION_MODES = ("off", "fixed", "dynamic")
FOVEATION_LEVELS = ("low", "medium", "high")
DEFAULT_LOG_LEVEL = 2
DISPLAY_RESOLUTION_PERCENT = (10, 400)
DISPLAY_RESOLUTION_SIDE = (16, 16384)
DISPLAY_FRAME_RATE = (20, 1000)

_FORBIDDEN_LAUNCH_TOKENS = (
    "ENABLE_VULKAN_FDM_INJECTION_LAYER",
    "FDM_DEBUG",
    "FOVE_LEVEL",
    "LEPTON_ENV_",
    "STEAM_COMPAT_",
    "FRAMEBRIDGE",
    "VK_INSTANCE_LAYERS",
    "FRAMEPORT_FOVEATION_TEST",
    "LEPTON_ENV_FRAMEPORT_FOVEATION_TEST",
)


def validate_foveation(mode: str, dynamic_level: str, fixed_level: str) -> None:
    if mode not in FOVEATION_MODES:
        raise ValueError(
            f"VENTURE_FOVEATION must be one of {FOVEATION_MODES}, got {mode!r}."
        )
    for label, level in (("dynamic", dynamic_level), ("fixed", fixed_level)):
        if level not in FOVEATION_LEVELS:
            raise ValueError(
                f"{label} foveation level must be one of {FOVEATION_LEVELS}, got {level!r}."
            )


def venture_foveation_env(
    mode: str = "off",
    dynamic_level: str = "high",
    fixed_level: str = "medium",
) -> dict[str, str]:
    validate_foveation(mode, dynamic_level, fixed_level)
    return {
        "VENTURE_FOVEATION": mode,
        "VENTURE_FOVEATION_FIXED_LEVEL": fixed_level,
        "VENTURE_FOVEATION_DYNAMIC_LEVEL": dynamic_level,
        "DISABLE_VULKAN_FDM_INJECTION_LAYER": "1",
    }


def validate_display(resolution: str = "runtime", frame_rate: str = "runtime") -> tuple[str, str]:
    """Validate VENTURE_RESOLUTION / VENTURE_FRAME_RATE values."""
    if resolution != "runtime":
        if resolution.endswith("%"):
            raw = resolution[:-1]
            try:
                percent = float(raw)
            except ValueError as exc:
                raise ValueError(f"Invalid VENTURE_RESOLUTION percent: {resolution!r}.") from exc
            if not (DISPLAY_RESOLUTION_PERCENT[0] <= percent <= DISPLAY_RESOLUTION_PERCENT[1]):
                raise ValueError(f"VENTURE_RESOLUTION percent must be {DISPLAY_RESOLUTION_PERCENT[0]}.."
                                 f"{DISPLAY_RESOLUTION_PERCENT[1]}, got {resolution!r}.")
            resolution = f"{raw}%"
        elif "x" in resolution:
            parts = resolution.split("x", 1)
            try:
                width, height = int(parts[0]), int(parts[1])
            except ValueError as exc:
                raise ValueError(f"Invalid VENTURE_RESOLUTION size: {resolution!r}.") from exc
            if not all(DISPLAY_RESOLUTION_SIDE[0] <= side <= DISPLAY_RESOLUTION_SIDE[1]
                       for side in (width, height)):
                raise ValueError(f"VENTURE_RESOLUTION sides must be {DISPLAY_RESOLUTION_SIDE[0]}.."
                                 f"{DISPLAY_RESOLUTION_SIDE[1]}, got {resolution!r}.")
            resolution = f"{width}x{height}"
        else:
            raise ValueError(f"VENTURE_RESOLUTION must be runtime, WxH, or percent%, got {resolution!r}.")
    if frame_rate != "runtime":
        try:
            rate = float(frame_rate)
        except ValueError as exc:
            raise ValueError(f"Invalid VENTURE_FRAME_RATE: {frame_rate!r}.") from exc
        if not (DISPLAY_FRAME_RATE[0] <= rate <= DISPLAY_FRAME_RATE[1]):
            raise ValueError(f"VENTURE_FRAME_RATE must be {DISPLAY_FRAME_RATE[0]}..{DISPLAY_FRAME_RATE[1]} Hz, "
                             f"got {frame_rate!r}.")
        frame_rate = str(int(round(rate))) if rate == int(rate) else str(rate)
    return resolution, frame_rate


def venture_display_env(scale: float = 1.0, refresh_rate: float = 0.0) -> dict[str, str]:
    """Map FramePort's shared render-resolution and refresh preferences to Venture env settings."""
    try:
        scale_value = float(scale)
    except (TypeError, ValueError):
        scale_value = 1.0
    if not (0.5 <= scale_value <= 2.0):
        scale_value = 1.0
    resolution = "runtime" if abs(scale_value - 1.0) < 1e-6 else f"{round(scale_value * scale_value * 100)}%"
    try:
        rate_value = float(refresh_rate)
    except (TypeError, ValueError):
        rate_value = 0.0
    if DISPLAY_FRAME_RATE[0] <= rate_value <= DISPLAY_FRAME_RATE[1]:
        frame_rate = str(int(round(rate_value)))
    else:
        frame_rate = "runtime"
    resolution, frame_rate = validate_display(resolution, frame_rate)
    return {"VENTURE_RESOLUTION": resolution, "VENTURE_FRAME_RATE": frame_rate}


def find_forbidden_launch_tokens(script: str) -> list[str]:
    upper = script.upper()
    return [token for token in _FORBIDDEN_LAUNCH_TOKENS if token in upper]


def check_launch_script(script: str) -> list[str]:
    """Return a list of problems for a generated Venture launch.sh."""
    problems = find_forbidden_launch_tokens(script)
    for token in (
        "VENTURE_DATA_DIR",
        "VENTURE_LOG_LEVEL",
        "VENTURE_RESOLUTION",
        "VENTURE_FRAME_RATE",
        "VENTURE_FOVEATION",
        "DISABLE_VULKAN_FDM_INJECTION_LAYER",
    ):
        if token not in script:
            problems.append(f"missing required token {token}")
    if "--account local" not in script:
        problems.append("missing --account local")
    if "--no-leaderboard-writes" not in script:
        problems.append("missing --no-leaderboard-writes")
    if "--game " not in script:
        problems.append("missing --game")
    if "--package " not in script:
        problems.append("missing --package")
    if "--log " not in script:
        problems.append("missing --log")
    return problems


def render_launch_sh(
    *,
    runtime_dir: str,
    game_dir: str,
    data_dir: str,
    log_path: str,
    package: str,
    foveation: str = "off",
    dynamic_level: str = "high",
    fixed_level: str = "medium",
    log_level: int = DEFAULT_LOG_LEVEL,
    resolution: str = "runtime",
    frame_rate: str = "runtime",
) -> str:
    if not safe_package(package):
        raise ValueError(f"Unsafe package name: {package!r}")
    if not (0 <= int(log_level) <= 4):
        raise ValueError("VENTURE_LOG_LEVEL must be 0..4.")
    runtime_dir = normalize_frame_path(runtime_dir)
    game_dir = normalize_frame_path(game_dir)
    data_dir = normalize_frame_path(data_dir)
    log_path = normalize_frame_path(log_path)
    env = venture_foveation_env(foveation, dynamic_level, fixed_level)
    resolution, frame_rate = validate_display(resolution, frame_rate)
    runtime_binary = posixpath.join(runtime_dir, "usr/venture/venture-runtime")
    lines = [
        "#!/usr/bin/env bash",
        "set -euo pipefail",
        "",
        f"RUNTIME_DIR={shlex.quote(runtime_dir)}",
        f"RUNTIME_BINARY={shlex.quote(runtime_binary)}",
        f"GAME_DIR={shlex.quote(game_dir)}",
        f"DATA_DIR={shlex.quote(data_dir)}",
        f"LOG_FILE={shlex.quote(log_path)}",
        f"PACKAGE={shlex.quote(package)}",
        "",
        'if [ ! -x "$RUNTIME_BINARY" ]; then',
        '  echo "venture-runtime is missing or not executable: $RUNTIME_BINARY" >&2',
        "  exit 1",
        "fi",
        'mkdir -p -- "$DATA_DIR" "$(dirname -- "$LOG_FILE")"',
        "",
        'export VENTURE_DATA_DIR="$DATA_DIR"',
        f"export VENTURE_LOG_LEVEL={shlex.quote(str(int(log_level)))}",
        f"export VENTURE_RESOLUTION={shlex.quote(resolution)}",
        f"export VENTURE_FRAME_RATE={shlex.quote(frame_rate)}",
        f"export VENTURE_FOVEATION={shlex.quote(env['VENTURE_FOVEATION'])}",
        f"export VENTURE_FOVEATION_FIXED_LEVEL={shlex.quote(env['VENTURE_FOVEATION_FIXED_LEVEL'])}",
        f"export VENTURE_FOVEATION_DYNAMIC_LEVEL={shlex.quote(env['VENTURE_FOVEATION_DYNAMIC_LEVEL'])}",
        f"export DISABLE_VULKAN_FDM_INJECTION_LAYER={shlex.quote(env['DISABLE_VULKAN_FDM_INJECTION_LAYER'])}",
        "# Exclusive Venture backend: no host/Lepton compat env is exported here.",
        "",
        'exec "$RUNTIME_BINARY" \\',
        '  --game "$GAME_DIR" \\',
        '  --package "$PACKAGE" \\',
        '  --log "$LOG_FILE" \\',
        "  --account local \\",
        "  --no-leaderboard-writes",
        "",
    ]
    script = "\n".join(lines)
    problems = check_launch_script(script)
    if problems:
        raise ValueError("Generated launch.sh failed safety checks: " + "; ".join(problems))
    return script
