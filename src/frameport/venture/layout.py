"""Venture deployment record helpers for FramePort."""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from .launch import DEFAULT_LOG_LEVEL
from .runtime import RUNTIME_VERSION, RuntimePaths


def is_venture_deployment(dep: dict[str, Any] | None) -> bool:
    if not isinstance(dep, dict):
        return False
    runtime = dep.get("runtime")
    if isinstance(runtime, dict):
        return runtime.get("backend") == "venture"
    return runtime == "venture"


def deployment_runtime(dep: dict[str, Any] | None) -> str:
    return "venture" if is_venture_deployment(dep) else "lepton"


def build_deployment(
    *,
    package: str,
    title: str,
    appid: int | None,
    version: str,
    version_code: int | str,
    paths: RuntimePaths,
    plan_sha256: str,
    content: list[dict[str, Any]],
    foveation: str,
    runtime_version: str = RUNTIME_VERSION,
    runtime_binary_sha256: str = "",
    log_level: int = DEFAULT_LOG_LEVEL,
    resolution: str = "runtime",
    frame_rate: str = "runtime",
    agent_version: int | None = None,
    recipe: dict[str, Any] | None = None,
) -> dict[str, Any]:
    record: dict[str, Any] = {
        "package": package,
        "title": title,
        "kind": "quest",
        "runtime": {
            "backend": "venture",
            "version": runtime_version,
            "dir": paths.runtime_dir,
            "binary": paths.runtime_binary,
            "binary_sha256": runtime_binary_sha256,
        },
        "appid": appid,
        "version": version,
        "version_code": str(version_code),
        "base": paths.base,
        "game_dir": paths.game_dir,
        "data_dir": paths.data_dir,
        "log": paths.log_path,
        "launch": paths.launch_sh,
        "plan_sha256": plan_sha256,
        "content": content,
        "foveation": {
            "mode": foveation,
            "owner": "venture",
            "host_fdm_injection": False,
        },
        "display": {"resolution": resolution, "frame_rate": frame_rate},
        "account": {"mode": "local", "leaderboard_writes": False},
        "log_level": int(log_level),
        "launcher": {"env": {}},
        "files": {},
        "installed_by": "frameport",
        "agent_version": agent_version,
        "time": time.time(),
    }
    if recipe is not None:
        record["recipe"] = recipe
    return record


def write_deployment(path: Path | str, deployment: dict[str, Any]) -> Path:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_text(json.dumps(deployment, indent=2) + "\n", encoding="utf-8")
    tmp.replace(target)
    return target
