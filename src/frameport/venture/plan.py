"""Venture plan.json generation and validation for production installs."""
from __future__ import annotations

import hashlib
import json
import zipfile
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..apk import axml
from .runtime import safe_name, safe_package

_PATCH_MARKERS = (
    "libframe_settings.so",
    "libframe_xrshim.so",
    "libopenxr_loader_original.so",
    "libopenxr_loader_generic.so",
    "libvklayer_fdm_darken.so",
    "framebridge",
)
_RESERVED_PLAN_NAMES = ("plan.json", "plan.json.tmp")
_ALLOWED_PLAN_KINDS = ("apk", "obb", "asset")


class PlanError(ValueError):
    """Raised when an APK or generated Venture plan is invalid."""


@dataclass(frozen=True)
class ApkIdentity:
    path: str
    size: int
    sha256: str
    package: str
    version_code: int
    version_code_major: int
    version_name: str
    native_abis: list[str]
    has_classes_dex: bool
    patched_markers: list[str]

    @property
    def likely_framebridge_patched(self) -> bool:
        return bool(self.patched_markers)


def sha256_file(path: Path | str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fp:
        for chunk in iter(lambda: fp.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def digits(value: str) -> bool:
    return bool(value) and len(value) <= 30 and value.isascii() and value.isdigit()


def is_reserved_plan_name(name: str) -> bool:
    key = name.lower()
    return key in _RESERVED_PLAN_NAMES or key.endswith(".part")


def expansion_name(name: str, package: str) -> bool:
    """Android's [main|patch].<version>.<package>.obb expansion file name."""
    if name.startswith("main."):
        rest = name[5:]
    elif name.startswith("patch."):
        rest = name[6:]
    else:
        return False
    suffix = f".{package}.obb"
    if not rest.endswith(suffix):
        return False
    return digits(rest[: -len(suffix)])


def _patched_markers(names: Iterable[str]) -> list[str]:
    markers: list[str] = []
    for name in names:
        lower = name.lower()
        if any(pattern in lower for pattern in _PATCH_MARKERS):
            markers.append(name)
    return sorted(set(markers))


def inspect_apk(apk_path: Path | str) -> ApkIdentity:
    path = Path(apk_path)
    if not path.is_file():
        raise PlanError(f"APK not found: {path}")
    try:
        with zipfile.ZipFile(path) as archive:
            names = archive.namelist()
            if "AndroidManifest.xml" not in names:
                raise PlanError("The APK has no AndroidManifest.xml.")
            attrs = axml.manifest_attrs(archive.read("AndroidManifest.xml"))
            has_dex = "classes.dex" in names
            abis: set[str] = set()
            for name in names:
                if name.startswith("lib/") and name.endswith(".so"):
                    parts = name.split("/")
                    if len(parts) >= 3:
                        abis.add(parts[1])
    except zipfile.BadZipFile as exc:
        raise PlanError(f"APK is not a valid ZIP: {path}") from exc
    package = attrs.get("package")
    if not isinstance(package, str):
        raise PlanError("APK manifest has no package.")
    version_code = attrs.get("versionCode", 0)
    version_code_major = attrs.get("versionCodeMajor", 0)
    version_name = attrs.get("versionName", "")
    if not isinstance(version_name, str):
        version_name = str(version_name)
    markers = _patched_markers(names)
    return ApkIdentity(
        path=str(path),
        size=path.stat().st_size,
        sha256=sha256_file(path),
        package=package,
        version_code=int(version_code) if isinstance(version_code, int) else int(str(version_code)),
        version_code_major=int(version_code_major)
        if isinstance(version_code_major, int)
        else int(str(version_code_major or 0)),
        version_name=version_name,
        native_abis=sorted(abis),
        has_classes_dex=has_dex,
        patched_markers=markers,
    )


def expand_content_paths(content: Iterable[Path | str]) -> list[Path]:
    files: list[Path] = []
    for raw in content:
        path = Path(raw)
        if path.is_dir():
            found = sorted((p for p in path.iterdir() if p.is_file()), key=lambda p: p.name)
            if not found:
                raise PlanError(f"Content directory has no files: {path}")
            files.extend(found)
        elif path.is_file():
            files.append(path)
        else:
            raise PlanError(f"Content path not found: {path}")
    return files


def build_plan(
    apk_path: Path | str,
    content_paths: Iterable[Path | str],
    *,
    apk_name: str = "game.apk",
    expect_package: str | None = None,
    allow_patched: bool = False,
    kind_overrides: dict[str, str] | None = None,
) -> tuple[dict[str, Any], ApkIdentity, list[dict[str, Any]]]:
    info = inspect_apk(apk_path)
    if expect_package and info.package != expect_package:
        raise PlanError(
            f"APK package {info.package!r} does not match expected {expect_package!r}."
        )
    if info.likely_framebridge_patched and not allow_patched:
        raise PlanError(
            "APK looks like a FramePort/OVRPort/FrameBridge-built artifact "
            f"(markers: {', '.join(info.patched_markers)}). Use the original source APK "
            "for a Venture artifact; allow_patched is only for the negative experiment."
        )
    if not safe_name(apk_name) or not apk_name.endswith(".apk") or is_reserved_plan_name(apk_name):
        raise PlanError(f"Invalid APK basename for plan: {apk_name!r}")
    if not digits(str(info.version_code)):
        raise PlanError(f"APK has no valid numeric versionCode: {info.version_code}")
    if not info.has_classes_dex and not info.native_abis:
        raise PlanError("APK has neither Java (classes.dex) nor native ARM libraries.")

    content_files = expand_content_paths(content_paths)
    overrides = {k.lower(): v for k, v in (kind_overrides or {}).items()}
    entries: list[dict[str, Any]] = [
        {
            "id": "",
            "name": apk_name,
            "size": info.size,
            "kind": "apk",
            "required": True,
            "sha256": info.sha256,
        }
    ]
    seen_names = {apk_name.lower()}
    content_manifest: list[dict[str, Any]] = []
    for path in sorted(content_files, key=lambda p: p.name):
        name = path.name
        if not safe_name(name):
            raise PlanError(f"Content filename is not safe for Venture plan: {name!r}")
        if is_reserved_plan_name(name):
            raise PlanError(f"Content filename is reserved by Venture: {name!r}")
        key = name.lower()
        if key in seen_names:
            raise PlanError(f"Duplicate content basename in plan: {name!r}")
        seen_names.add(key)
        kind = overrides.get(name.lower())
        if kind is None:
            kind = "obb" if expansion_name(name, info.package) else "asset"
        if kind not in ("obb", "asset"):
            raise PlanError(f"Content kind override for {name} must be 'obb' or 'asset'.")
        if kind == "obb" and not name.lower().endswith(".obb"):
            raise PlanError(f"Content {name} cannot be kind 'obb' without a .obb filename.")
        entry = {
            "id": "",
            "name": name,
            "size": path.stat().st_size,
            "kind": kind,
            "required": True,
            "sha256": sha256_file(path),
        }
        entries.append(entry)
        content_manifest.append(
            {
                "name": name,
                "kind": kind,
                "size": entry["size"],
                "sha256": entry["sha256"],
                "source": str(path),
            }
        )

    plan = {
        "appId": "",
        "binaryId": "",
        "package": info.package,
        "version": info.version_name or "unknown",
        "versionCode": info.version_code,
        "source": "import",
        "installedAddons": [],
        "files": entries,
    }
    validate_plan(plan)
    return plan, info, content_manifest


def validate_plan(
    plan: dict[str, Any],
    game_dir: Path | str | None = None,
    *,
    require_plan_json: bool = False,
) -> dict[str, Any]:
    """Validate plan.json against Venture 0.3.1 parse_plan() + configure_game()."""
    if not isinstance(plan, dict):
        raise PlanError("plan.json must be a JSON object.")

    def as_str(value: Any) -> str:
        if isinstance(value, str):
            return value
        if isinstance(value, int) and not isinstance(value, bool):
            return str(value)
        return ""

    app_id = as_str(plan.get("appId", ""))
    binary_id = as_str(plan.get("binaryId", ""))
    package = plan.get("package")
    version = plan.get("version", "")
    version_code = plan.get("versionCode", "")
    if not isinstance(package, str):
        raise PlanError("Invalid installation plan: package must be a string.")
    if version_code is None:
        version_code = ""
    if isinstance(version_code, int) and not isinstance(version_code, bool):
        version_code_text = str(version_code)
    elif isinstance(version_code, str):
        version_code_text = version_code
    else:
        raise PlanError("Invalid installation plan: versionCode must be digits.")
    if version_code_text == "" and binary_id:
        version_code_text = binary_id
    source = plan.get("source", "meta")
    local = source == "import" and binary_id == ""
    if local and app_id == "":
        app_id = package
    if local:
        if not digits(app_id) and app_id != package:
            raise PlanError("Invalid installation plan: local appId must be digits or the package.")
    else:
        if not digits(app_id) or not digits(binary_id):
            raise PlanError("Invalid installation plan: appId and binaryId must be digits.")
    if not safe_package(package):
        raise PlanError("Invalid installation plan: unsafe package name.")
    if not digits(version_code_text):
        raise PlanError("Invalid installation plan: versionCode must be digits (1-30).")
    if "assetCatalog" in plan and plan["assetCatalog"] != "unavailable":
        raise PlanError("Invalid installation plan: unsupported assetCatalog value.")
    files = plan.get("files")
    if not isinstance(files, list):
        raise PlanError("Invalid installation plan: files must be an array.")

    names: set[str] = set()
    has_apk = False
    parsed_files: list[dict[str, Any]] = []
    for entry in files:
        if not isinstance(entry, dict):
            raise PlanError("Invalid installation filename.")
        name = entry.get("name", "")
        kind = entry.get("kind", "")
        if not isinstance(name, str) or not safe_name(name):
            raise PlanError(f"Invalid installation filename: {name!r}")
        key = name.lower()
        if key in names:
            raise PlanError(f"Duplicate installation filename: {name}")
        names.add(key)
        if is_reserved_plan_name(name):
            raise PlanError(f"Reserved installation filename: {name}")
        if kind not in _ALLOWED_PLAN_KINDS:
            raise PlanError(f"Unsupported installation file kind: {kind!r}")
        if kind in ("obb", "asset") and (name in (".", "..") or "/" in name or "\\" in name):
            raise PlanError(f"Expansion/asset filename in plan must be a valid basename: {name}")
        if kind == "obb" and Path(name).suffix != ".obb":
            raise PlanError(f"Expansion file in plan must end in .obb: {name}")
        size = entry.get("size", 0)
        if not isinstance(size, int) or isinstance(size, bool) or size <= 0:
            raise PlanError(f"Invalid installation file size for {name}")
        required = entry.get("required", True)
        if "required" in entry and not isinstance(required, bool):
            raise PlanError("Invalid installation asset metadata.")
        sha = entry.get("sha256", "")
        if not isinstance(sha, str):
            raise PlanError("Invalid installation file hash.")
        if sha and (len(sha) != 64 or any(c not in "0123456789abcdef" for c in sha)):
            raise PlanError(f"Invalid installation file hash for {name}")
        if kind != "asset" and required is not True:
            raise PlanError("Invalid installation asset metadata.")
        if kind == "apk" and name.endswith(".apk"):
            has_apk = True
        parsed_files.append(
            {
                "name": name,
                "kind": kind,
                "size": size,
                "sha256": sha,
                "required": required,
            }
        )
    if not has_apk:
        raise PlanError("Installation has no APK.")

    installed_addons = plan.get("installedAddons")
    if installed_addons is not None and not isinstance(installed_addons, list):
        raise PlanError("Invalid installed add-ons.")

    if game_dir is not None:
        directory = Path(game_dir)
        if require_plan_json and not (directory / "plan.json").is_file():
            raise PlanError(f"Game directory has no plan.json: {directory}")
        for entry in parsed_files:
            path = directory / entry["name"]
            if not path.is_file():
                raise PlanError(f"Missing game file: {path}")
            actual_size = path.stat().st_size
            if actual_size != entry["size"]:
                raise PlanError(
                    f"Size mismatch for {entry['name']}: plan {entry['size']}, actual {actual_size}"
                )
            if entry["sha256"]:
                actual_sha = sha256_file(path)
                if actual_sha != entry["sha256"]:
                    raise PlanError(
                        f"SHA-256 mismatch for {entry['name']}: plan {entry['sha256']}, actual {actual_sha}"
                    )

    return {
        "package": package,
        "version": version if isinstance(version, str) else str(version),
        "version_code": version_code_text,
        "local": local,
        "app_id": app_id,
        "binary_id": binary_id,
        "files": parsed_files,
    }


def write_plan(game_dir: Path | str, plan: dict[str, Any]) -> Path:
    validate_plan(plan)
    directory = Path(game_dir)
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / "plan.json"
    tmp = directory / "plan.json.tmp"
    tmp.write_text(json.dumps(plan, indent=2) + "\n", encoding="utf-8")
    tmp.replace(target)
    return target
