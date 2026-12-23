"""Pinned Venture runtime artifacts and Frame paths."""
from __future__ import annotations

import hashlib
import os
import posixpath
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from ..core.paths import artifacts_dir, user_data_dir

RUNTIME_VERSION = "0.3.1"
RUNTIME_RELEASE_TAG = "v0.3.1"
RUNTIME_APPIMAGE_NAME = "Venture-0.3.1-linux-aarch64.AppImage"
RUNTIME_RELEASE_BASE = (
    f"https://github.com/Villagers654/Venture/releases/download/{RUNTIME_RELEASE_TAG}"
)
RUNTIME_APPIMAGE_URL = f"{RUNTIME_RELEASE_BASE}/{RUNTIME_APPIMAGE_NAME}"
RUNTIME_APPIMAGE_SHA256 = "b12fe53d04bca3efdb2518d5988f33596d06ea1776abe43e04f886f86ef64150"
LOCAL_PROVIDER_RUNTIME_NAME = "venture-local-provider-runtime-aarch64"
LOCAL_PROVIDER_RUNTIME_SHA256 = "1f34ff07c888864bd7e3e717fa7f6f2f60bdf095a588da747b49b7ae60a08b6a"
RUNTIME_LAYOUT_FILES = (
    "usr/venture/venture-runtime",
    "usr/venture/venture-framework.jar",
    "usr/venture/venture-java-bridge.jar",
    "usr/venture/java/jdk",
    "usr/venture/libEGL.so",
    "usr/venture/libGLESv2.so",
    "usr/venture/licenses",
    "usr/venture/LICENSE",
)
FRAME_HOME = "/home/steamos"
FRAME_VENTURE_ROOT = f"{FRAME_HOME}/.local/share/frameport/venture"
FRAME_VENTURE_RUNTIME_DIR = f"{FRAME_VENTURE_ROOT}/runtime/{RUNTIME_VERSION}"
FRAME_ANCHOR_ROOT = f"{FRAME_HOME}/Applications/quest-frame"
FRAME_ACCOUNT = "local"


def safe_name(name: str) -> bool:
    raw = name.encode("utf-8", errors="surrogatepass")
    if not raw or len(raw) > 220 or name.endswith(".") or name.endswith(" "):
        return False
    if any(c in '<>:"/\\|?*' for c in name):
        return False
    if any(ord(c) < 32 or ord(c) == 127 for c in name):
        return False
    base = name.split(".", 1)[0].upper()
    if base in ("CON", "PRN", "AUX", "NUL"):
        return False
    if len(base) == 4 and (base.startswith("COM") or base.startswith("LPT")) and base[3] in "123456789":
        return False
    return True


def safe_package(name: str) -> bool:
    if not safe_name(name) or "." not in name or name.startswith(".") or ".." in name:
        return False
    return all(c.isascii() and (c.isalnum() or c in "._") for c in name)


def normalize_frame_path(path: str) -> str:
    if path == "~":
        return FRAME_HOME
    if path.startswith("~/"):
        return posixpath.normpath(FRAME_HOME + path[1:])
    return posixpath.normpath(path)


@dataclass(frozen=True)
class RuntimePaths:
    package: str
    version_code: int | str
    runtime_dir: str
    runtime_binary: str
    anchor_dir: str
    base: str
    game_dir: str
    data_dir: str
    log_path: str
    launch_sh: str
    deployment_json: str

    def as_dict(self) -> dict[str, str]:
        return {
            "package": self.package,
            "version_code": str(self.version_code),
            "runtime_dir": self.runtime_dir,
            "runtime_binary": self.runtime_binary,
            "anchor_dir": self.anchor_dir,
            "base": self.base,
            "game_dir": self.game_dir,
            "data_dir": self.data_dir,
            "log_path": self.log_path,
            "launch_sh": self.launch_sh,
            "deployment_json": self.deployment_json,
        }


def frame_paths(
    package: str,
    version_code: int | str,
    *,
    base: str | None = None,
    anchor_root: str = FRAME_ANCHOR_ROOT,
    runtime_dir: str = FRAME_VENTURE_RUNTIME_DIR,
) -> RuntimePaths:
    if not safe_package(package):
        raise ValueError(f"Unsafe package name: {package!r}")
    anchor_dir = posixpath.join(normalize_frame_path(anchor_root), package)
    base_path = normalize_frame_path(base) if base else anchor_dir
    game_dir = posixpath.join(base_path, "venture", "games", package, str(version_code))
    data_dir = posixpath.join(base_path, "venture-data")
    log_path = posixpath.join(base_path, "launch.log")
    launch_sh = posixpath.join(anchor_dir, "launch.sh")
    deployment_json = posixpath.join(anchor_dir, "deployment.json")
    runtime = normalize_frame_path(runtime_dir)
    binary = posixpath.join(runtime, "usr/venture/venture-runtime")
    return RuntimePaths(
        package=package,
        version_code=version_code,
        runtime_dir=runtime,
        runtime_binary=binary,
        anchor_dir=anchor_dir,
        base=base_path,
        game_dir=game_dir,
        data_dir=data_dir,
        log_path=log_path,
        launch_sh=launch_sh,
        deployment_json=deployment_json,
    )


def sha256_file(path: Path | str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fp:
        for chunk in iter(lambda: fp.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def runtime_binary_sha256(runtime_dir: Path | str = FRAME_VENTURE_RUNTIME_DIR) -> str:
    return sha256_file(Path(runtime_dir) / "usr/venture/venture-runtime")


def verify_runtime_layout(runtime_dir: Path | str = FRAME_VENTURE_RUNTIME_DIR) -> dict:
    root = Path(runtime_dir)
    missing = [rel for rel in RUNTIME_LAYOUT_FILES if not (root / rel).exists()]
    binary = root / "usr/venture/venture-runtime"
    executable = binary.is_file() and os.access(binary, os.X_OK)
    result = {
        "runtime_dir": str(root),
        "binary": str(binary),
        "missing": missing,
        "executable": executable,
        "ok": not missing and executable,
    }
    if binary.is_file():
        result["binary_sha256"] = sha256_file(binary)
    return result


def appimage_cache_path() -> Path:
    return user_data_dir() / "venture" / "cache" / RUNTIME_APPIMAGE_NAME


def local_provider_binary() -> Path | None:
    """The local-provider runtime binary (required for --account local)."""
    env = os.environ.get("FRAMEPORT_VENTURE_RUNTIME_BINARY")
    candidates = [Path(env)] if env else []
    candidates.append(user_data_dir() / "venture" / "runtime-binary" / LOCAL_PROVIDER_RUNTIME_NAME)
    candidates.append(artifacts_dir() / "venture" / LOCAL_PROVIDER_RUNTIME_NAME)
    candidates.append(Path(__file__).resolve().parents[3] / "phase0-artifacts" / LOCAL_PROVIDER_RUNTIME_NAME)
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def fetch_appimage(
    dest: Path | str | None = None,
    *,
    url: str = RUNTIME_APPIMAGE_URL,
    sha256: str = RUNTIME_APPIMAGE_SHA256,
) -> Path:
    target = Path(dest) if dest else appimage_cache_path()
    expected = sha256.lower()
    if target.is_file() and sha256_file(target) == expected:
        return target
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".part")
    try:
        with urllib.request.urlopen(url, timeout=120) as response, open(tmp, "wb") as fp:
            while True:
                chunk = response.read(1024 * 1024)
                if not chunk:
                    break
                fp.write(chunk)
        actual = sha256_file(tmp)
        if actual != expected:
            raise ValueError(
                f"AppImage SHA-256 mismatch: expected {expected}, got {actual}"
            )
        os.replace(tmp, target)
    finally:
        if tmp.exists():
            tmp.unlink()
    return target
