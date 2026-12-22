#!/usr/bin/env python3
"""Phase 0 proof-of-concept harness for running a FramePort-sourced Quest APK
under an unmodified, pinned upstream Venture runtime.

This is a prototype for the H3VR2 (or other Quest) Phase 0 PoC only. It does
not wire into FramePort's production pipeline, UI, catalog recipes, Lepton
layout, or Steam shortcut generation.

Implemented Phase 0 pieces:
  * Android binary AndroidManifest.xml parsing (package, numeric versionCode
    including versionCodeMajor, versionName, SDK levels, label, capabilities).
  * APK inspection (ZIP, native ABI slices, FrameBridge/OVRPort markers).
  * Venture plan.json generation/validation matching Venture 0.3.1's
    parse_plan() and configure_game() rules.
  * Venture-specific launch.sh generation with exclusive foveation ownership.
  * Local PoC staging layout + deployment record.
  * Thin SSH helpers for upload, hash verification, --host-check, launch,
    stop, logs, and baseline capture on the Frame.

Run with `python tools/poc/venture_poc.py --help`.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import hashlib
import json
import os
import posixpath
import re
import shlex
import shutil
import struct
import subprocess
import sys
import urllib.request
import zipfile
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

POC_SCHEMA = "frameport-venture-poc/1"
DEFAULT_RUNTIME_VERSION = "0.3.1"
DEFAULT_FRAME_HOME = "/home/steamos"
DEFAULT_RUNTIME_DIR = f"{DEFAULT_FRAME_HOME}/.local/share/frameport/poc/venture-{DEFAULT_RUNTIME_VERSION}"
DEFAULT_RUNTIME_BINARY = f"{DEFAULT_RUNTIME_DIR}/usr/venture/venture-runtime"
DEFAULT_ANCHOR_ROOT = f"{DEFAULT_FRAME_HOME}/Applications/quest-frame"
DEFAULT_UNIT = "frameport-poc-venture"
DEFAULT_LOG_LEVEL = 2
VENTURE_RELEASE_TAG = "v0.3.1"
VENTURE_APPIMAGE_NAME = "Venture-0.3.1-linux-aarch64.AppImage"
VENTURE_RELEASE_BASE = f"https://github.com/Villagers654/Venture/releases/download/{VENTURE_RELEASE_TAG}"
VENTURE_APPIMAGE_URL = f"{VENTURE_RELEASE_BASE}/{VENTURE_APPIMAGE_NAME}"
VENTURE_SHA256SUMS_URL = f"{VENTURE_RELEASE_BASE}/SHA256SUMS"
VENTURE_APPIMAGE_SHA256 = "b12fe53d04bca3efdb2518d5988f33596d06ea1776abe43e04f886f86ef64150"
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

# Resource IDs mirrored from Venture src/common/android/manifest.cpp.
_ATTR_LABEL = 0x01010001
_ATTR_ICON = 0x01010002
_ATTR_NAME = 0x01010003
_ATTR_VALUE = 0x01010024
_ATTR_MIN_SDK = 0x0101020C
_ATTR_VERSION_CODE = 0x0101021B
_ATTR_VERSION_NAME = 0x0101021C
_ATTR_TARGET_SDK = 0x01010270
_ATTR_REQUIRED = 0x0101028E
_ATTR_BANNER = 0x0101031F
_ATTR_VERSION_CODE_MAJOR = 0x01010576

_TYPE_REFERENCE = 0x01
_TYPE_STRING = 0x03
_TYPE_INT_DEC = 0x10
_TYPE_INT_HEX = 0x11
_TYPE_BOOLEAN = 0x12

_RES_STRING_POOL = 0x0001
_RES_XML_RESOURCE_MAP = 0x0180
_RES_XML_START_ELEMENT = 0x0102
_RES_XML_END_ELEMENT = 0x0103

# Native library / asset markers seen in FramePort's OVRPort+FrameBridge output.
_PATCH_MARKERS = (
    "libframe_settings.so",
    "libframe_xrshim.so",
    "libopenxr_loader_original.so",
    "libopenxr_loader_generic.so",
    "libvklayer_fdm_darken.so",
    "framebridge",
)

# Environment variables that must never appear in a Venture PoC launch script.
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

_FOVEATION_MODES = ("off", "fixed", "dynamic")
_FOVEATION_LEVELS = ("low", "medium", "high")
_ALLOWED_PLAN_KINDS = ("apk", "obb", "asset")
_RESERVED_PLAN_NAMES = ("plan.json", "plan.json.tmp")


class PocError(RuntimeError):
    """Raised when a Phase 0 PoC precondition or validation fails."""


class ManifestError(PocError):
    """Raised for malformed or unsupported binary AndroidManifest.xml."""


class PlanError(PocError):
    """Raised when a plan.json would be rejected by Venture 0.3.1."""


# ---------------------------------------------------------------------------
# Android binary XML (AXML) manifest parsing
# ---------------------------------------------------------------------------


class _Reader:
    def __init__(self, data: bytes):
        self.data = data

    def u16(self, at: int) -> int:
        if at < 0 or at + 2 > len(self.data):
            raise ManifestError("The APK manifest is truncated.")
        return struct.unpack_from("<H", self.data, at)[0]

    def u32(self, at: int) -> int:
        if at < 0 or at + 4 > len(self.data):
            raise ManifestError("The APK manifest is truncated.")
        return struct.unpack_from("<I", self.data, at)[0]


class _StringPool:
    def __init__(self, reader: _Reader):
        self.reader = reader
        self.strings_start = 0
        self.end = 0
        self.utf8 = False
        self.offsets: list[int] = []
        self.loaded = False

    def load(self, at: int, header: int, size: int) -> None:
        if header < 28:
            raise ManifestError("The APK manifest is malformed.")
        count = self.reader.u32(at + 8)
        start = self.reader.u32(at + 20)
        if count > (size - header) // 4 or start < header + count * 4 or start > size:
            raise ManifestError("The APK manifest is malformed.")
        self.utf8 = (self.reader.u32(at + 16) & 0x100) != 0
        self.strings_start = at + start
        self.end = at + size
        self.offsets = [self.reader.u32(at + header + i * 4) for i in range(count)]
        self.loaded = True

    def get(self, index: int) -> str:
        if index == 0xFFFFFFFF:
            return ""
        if index >= len(self.offsets) or self.offsets[index] >= self.end - self.strings_start:
            raise ManifestError("The APK manifest has an invalid string.")
        at = self.strings_start + self.offsets[index]
        data = self.reader.data
        end = self.end

        def read_len_utf8() -> int:
            nonlocal at
            if at >= end:
                raise ManifestError("The APK manifest is truncated.")
            n = data[at]
            at += 1
            if n & 0x80:
                if at >= end:
                    raise ManifestError("The APK manifest is truncated.")
                n = ((n & 0x7F) << 8) | data[at]
                at += 1
            return n

        def read_len_utf16() -> int:
            nonlocal at
            n = self.reader.u16(at)
            at += 2
            if n & 0x8000:
                n = ((n & 0x7FFF) << 16) | self.reader.u16(at)
                at += 2
            return n

        if self.utf8:
            read_len_utf8()  # UTF-16 length precedes the UTF-8 byte count.
            n = read_len_utf8()
            if n > end - at:
                raise ManifestError("The APK manifest is truncated.")
            raw = data[at : at + n]
            at += n
            return raw.decode("utf-8", errors="replace")

        n = read_len_utf16()
        if n * 2 > end - at:
            raise ManifestError("The APK manifest is truncated.")
        raw = data[at : at + n * 2]
        return raw.decode("utf-16-le", errors="replace")


@dataclass
class ManifestInfo:
    package: str = ""
    version_code: int = 0
    version_code_major: int = 0
    version_name: str = ""
    label: str = ""
    label_id: int = 0
    min_sdk: int = 0
    target_sdk: int = 0
    vr_only: bool = False
    horizon_platform: bool = False
    required_features: list[str] = None  # type: ignore[assignment]
    native_libraries: list[str] = None  # type: ignore[assignment]
    permissions: list[str] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.required_features is None:
            self.required_features = []
        if self.native_libraries is None:
            self.native_libraries = []
        if self.permissions is None:
            self.permissions = []


def parse_binary_manifest(data: bytes) -> ManifestInfo:
    """Parse a binary AndroidManifest.xml the way Venture 0.3.1 does."""
    r = _Reader(data)
    if len(data) < 8 or r.u16(0) != 3 or r.u16(2) != 8 or r.u32(4) > len(data):
        raise ManifestError("The APK has no binary AndroidManifest.xml.")
    end = r.u32(4)
    pool = _StringPool(r)
    resource_ids: list[int] = []
    info = ManifestInfo()
    major = 0
    tags: list[str] = []

    def string(index: int) -> str:
        return pool.get(index)

    def attr_text(raw: int, data_type: int, value: int) -> str:
        if raw != 0xFFFFFFFF:
            return string(raw)
        if data_type == _TYPE_STRING:
            return string(value)
        return ""

    at = 8
    while at < end:
        if at + 8 > end:
            raise ManifestError("The APK manifest is malformed.")
        chunk_type = r.u16(at)
        header = r.u16(at + 2)
        size = r.u32(at + 4)
        if header < 8 or size < header or size > end - at:
            raise ManifestError("The APK manifest is malformed.")
        if chunk_type == _RES_STRING_POOL and not pool.loaded:
            pool.load(at, header, size)
        elif chunk_type == _RES_XML_RESOURCE_MAP:
            for i in range(header, size - 3, 4):
                resource_ids.append(r.u32(at + i))
        elif chunk_type == _RES_XML_START_ELEMENT:
            if not pool.loaded or size - header < 20:
                raise ManifestError("The APK manifest is malformed.")
            ext = at + header
            tag = string(r.u32(ext + 4))
            parent = tags[-1] if tags else ""
            tags.append(tag)
            depth = len(tags)
            attr_start = r.u16(ext + 8)
            stride = r.u16(ext + 10)
            count = r.u16(ext + 12)
            if (
                attr_start < 20
                or stride < 20
                or attr_start > size - header
                or count > (size - header - attr_start) // stride
            ):
                raise ManifestError("The APK manifest is malformed.")

            manifest = depth == 1 and tag == "manifest"
            application = depth == 2 and tag == "application"
            feature = depth == 2 and tag == "uses-feature"
            sdk = depth == 2 and tag == "uses-sdk"
            supplement = depth == 2 and tag == "uses-horizonos-supplement"
            permission = depth == 2 and tag in ("uses-permission", "uses-permission-sdk-23")
            native_library = depth == 3 and parent == "application" and tag == "uses-native-library"
            app_meta = depth == 3 and parent == "application" and tag == "meta-data"
            named_entry = supplement or native_library or permission or app_meta

            feature_name = ""
            feature_required = True
            entry_name = ""
            entry_value = ""

            for i in range(count if (manifest or application or feature or sdk or named_entry) else 0):
                attr = ext + attr_start + i * stride
                name_index = r.u32(attr + 4)
                name = string(name_index)
                res_id = resource_ids[name_index] if name_index < len(resource_ids) else 0
                raw = r.u32(attr + 8)
                data_type = data[attr + 15]
                value = r.u32(attr + 16)
                integer = data_type in (_TYPE_INT_DEC, _TYPE_INT_HEX)

                if manifest and name == "package" and res_id == 0:
                    info.package = attr_text(raw, data_type, value)
                elif manifest and (res_id == _ATTR_VERSION_CODE or (not res_id and name == "versionCode")):
                    if integer:
                        info.version_code = value
                    else:
                        text = attr_text(raw, data_type, value)
                        if text and digits(text):
                            info.version_code = int(text)
                elif manifest and (
                    res_id == _ATTR_VERSION_CODE_MAJOR or (not res_id and name == "versionCodeMajor")
                ):
                    if integer:
                        major = value
                elif manifest and (res_id == _ATTR_VERSION_NAME or (not res_id and name == "versionName")):
                    info.version_name = attr_text(raw, data_type, value)
                elif application and (res_id == _ATTR_LABEL or (not res_id and name == "label")):
                    if data_type == _TYPE_REFERENCE and raw == 0xFFFFFFFF:
                        info.label_id = value
                    else:
                        info.label = attr_text(raw, data_type, value)
                elif feature and (res_id == _ATTR_NAME or (not res_id and name == "name")):
                    feature_name = attr_text(raw, data_type, value)
                elif feature and (res_id == _ATTR_REQUIRED or (not res_id and name == "required")):
                    if data_type == _TYPE_BOOLEAN:
                        feature_required = value != 0
                    else:
                        text = attr_text(raw, data_type, value)
                        if text:
                            feature_required = text != "false"
                elif sdk and (
                    res_id in (_ATTR_MIN_SDK, _ATTR_TARGET_SDK)
                    or (not res_id and name in ("minSdkVersion", "targetSdkVersion"))
                ):
                    level = 0
                    if integer:
                        level = value
                    else:
                        text = attr_text(raw, data_type, value)
                        if text and len(text) < 9 and digits(text):
                            level = int(text)
                    if res_id == _ATTR_MIN_SDK or (not res_id and name == "minSdkVersion"):
                        info.min_sdk = level
                    else:
                        info.target_sdk = level
                elif named_entry and (res_id == _ATTR_NAME or (not res_id and name == "name")):
                    entry_name = attr_text(raw, data_type, value)
                elif app_meta and (res_id == _ATTR_VALUE or (not res_id and name == "value")):
                    entry_value = attr_text(raw, data_type, value)

            if feature and feature_required and feature_name:
                info.required_features.append(feature_name)
            if supplement and entry_name == "horizonos-supplement-hzplatformclientcore":
                info.horizon_platform = True
            if native_library and entry_name:
                info.native_libraries.append(entry_name)
            if permission and entry_name:
                info.permissions.append(entry_name)
            if app_meta and entry_name == "com.samsung.android.vr.application.mode" and entry_value == "vr_only":
                info.vr_only = True
        elif chunk_type == _RES_XML_END_ELEMENT:
            if tags:
                tags.pop()
        at += size

    if major:
        info.version_code |= major << 32
    info.version_code_major = major
    if not safe_package(info.package):
        raise ManifestError("The APK manifest names no valid package.")
    return info


# ---------------------------------------------------------------------------
# Venture path / plan validation helpers (mirroring Venture 0.3.1)
# ---------------------------------------------------------------------------


def digits(text: str, minimum: int = 1, maximum: int = 30) -> bool:
    return minimum <= len(text) <= maximum and all("0" <= c <= "9" for c in text)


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


def is_reserved_plan_name(name: str) -> bool:
    key = name.lower()
    return key in _RESERVED_PLAN_NAMES or key.endswith(".part")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def utc_now_iso() -> str:
    now = _dt.datetime.now(_dt.timezone.utc)  # noqa: UP017 (harness also runs on Python 3.10)
    return now.replace(microsecond=0).isoformat().replace("+00:00", "Z")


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


def _valid_sku(sku: str) -> bool:
    return bool(sku) and len(sku.encode("utf-8")) <= 256 and not any(
        ord(c) < 32 or ord(c) == 127 or c == "," for c in sku
    )


def validate_plan(
    plan: dict[str, Any],
    game_dir: Path | None = None,
    *,
    require_plan_json: bool = False,
) -> dict[str, Any]:
    """Validate a plan.json against Venture 0.3.1 parse_plan() + configure_game()."""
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
        if not digits(app_id, 5) and app_id != package:
            raise PlanError("Invalid installation plan: local appId must be 5 digits or the package.")
    else:
        if not digits(app_id, 5) or not digits(binary_id):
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
    catalog_skus: set[str] = set()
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
        iap = entry.get("iap_item")
        sku = ""
        iap_id = ""
        offer_id = ""
        if isinstance(iap, dict):
            sku = iap.get("sku", "") if isinstance(iap.get("sku", ""), str) else ""
            iap_id = as_str(iap.get("id", ""))
            offer = iap.get("public_offer")
            if isinstance(offer, dict):
                offer_id = as_str(offer.get("id", ""))
        elif iap is not None:
            raise PlanError("Invalid installation asset metadata.")
        if isinstance(iap, dict) and not digits(iap_id):
            raise PlanError("Invalid installation asset metadata.")
        if sku and not _valid_sku(sku):
            raise PlanError("Invalid installation asset metadata.")
        if offer_id and not digits(offer_id):
            raise PlanError("Invalid installation asset metadata.")
        if kind != "asset" and (sku or iap_id or required is not True):
            raise PlanError("Invalid installation asset metadata.")
        if sku:
            catalog_skus.add(sku)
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
    if installed_addons is not None:
        if not isinstance(installed_addons, list):
            raise PlanError("Invalid installed add-ons.")
        seen: set[str] = set()
        for sku in installed_addons:
            if not isinstance(sku, str) or not _valid_sku(sku) or sku in seen or sku not in catalog_skus:
                raise PlanError("Invalid installed add-ons.")
            seen.add(sku)

    if game_dir is not None:
        if require_plan_json and not (game_dir / "plan.json").is_file():
            raise PlanError(f"Game directory has no plan.json: {game_dir}")
        for entry in parsed_files:
            path = game_dir / entry["name"]
            if not path.is_file():
                raise PlanError(f"Missing game file: {path}")
            actual_size = path.stat().st_size
            if actual_size != entry["size"]:
                raise PlanError(f"Size mismatch for {entry['name']}: plan {entry['size']}, actual {actual_size}")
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


# ---------------------------------------------------------------------------
# APK inspection and plan generation
# ---------------------------------------------------------------------------


@dataclass
class ApkInfo:
    path: str
    size: int
    sha256: str
    package: str
    version_code: int
    version_code_major: int
    version_name: str
    label: str
    min_sdk: int
    target_sdk: int
    vr_only: bool
    horizon_platform: bool
    native_abis: list[str]
    has_classes_dex: bool
    has_manifest: bool
    patched_markers: list[str]
    likely_framebridge_patched: bool


def _patched_markers(names: Iterable[str]) -> list[str]:
    markers: list[str] = []
    for name in names:
        lower = name.lower()
        if any(pattern in lower for pattern in _PATCH_MARKERS):
            markers.append(name)
    return sorted(set(markers))


def inspect_apk(apk_path: Path) -> ApkInfo:
    if not apk_path.is_file():
        raise PocError(f"APK not found: {apk_path}")
    try:
        with zipfile.ZipFile(apk_path) as archive:
            names = archive.namelist()
            has_manifest = "AndroidManifest.xml" in names
            if not has_manifest:
                raise ManifestError("The APK has no AndroidManifest.xml.")
            manifest = parse_binary_manifest(archive.read("AndroidManifest.xml"))
            has_dex = "classes.dex" in names
            abis: set[str] = set()
            for name in names:
                if name.startswith("lib/") and name.endswith(".so"):
                    parts = name.split("/")
                    if len(parts) >= 3:
                        abis.add(parts[1])
    except zipfile.BadZipFile as exc:
        raise PocError(f"APK is not a valid ZIP: {apk_path}") from exc

    markers = _patched_markers(names)
    return ApkInfo(
        path=str(apk_path),
        size=apk_path.stat().st_size,
        sha256=sha256_file(apk_path),
        package=manifest.package,
        version_code=manifest.version_code,
        version_code_major=manifest.version_code_major,
        version_name=manifest.version_name,
        label=manifest.label,
        min_sdk=manifest.min_sdk,
        target_sdk=manifest.target_sdk,
        vr_only=manifest.vr_only,
        horizon_platform=manifest.horizon_platform,
        native_abis=sorted(abis),
        has_classes_dex=has_dex,
        has_manifest=has_manifest,
        patched_markers=markers,
        likely_framebridge_patched=bool(markers),
    )


def _expand_content_paths(content: Iterable[Path]) -> list[Path]:
    files: list[Path] = []
    for path in content:
        if path.is_dir():
            found = sorted((p for p in path.iterdir() if p.is_file()), key=lambda p: p.name)
            if not found:
                raise PocError(f"Content directory has no files: {path}")
            files.extend(found)
        elif path.is_file():
            files.append(path)
        else:
            raise PocError(f"Content path not found: {path}")
    return files


def build_plan(
    apk_path: Path,
    content_paths: Iterable[Path],
    *,
    apk_name: str = "game.apk",
    expect_package: str | None = None,
    allow_patched: bool = False,
    kind_overrides: dict[str, str] | None = None,
) -> tuple[dict[str, Any], ApkInfo, list[dict[str, Any]]]:
    info = inspect_apk(apk_path)
    if expect_package and info.package != expect_package:
        raise PocError(f"APK package {info.package!r} does not match expected {expect_package!r}.")
    if info.likely_framebridge_patched and not allow_patched:
        raise PocError(
            "APK looks like a FramePort/OVRPort/FrameBridge-built artifact "
            f"(markers: {', '.join(info.patched_markers)}). Use the original source APK for the "
            "Venture artifact; pass --allow-patched only for the Workstream 2 negative experiment."
        )
    if not safe_name(apk_name) or not apk_name.endswith(".apk") or is_reserved_plan_name(apk_name):
        raise PocError(f"Invalid APK basename for plan: {apk_name!r}")
    if not digits(str(info.version_code)):
        raise PocError(f"APK has no valid numeric versionCode: {info.version_code}")
    if not info.has_classes_dex and not info.native_abis:
        raise PocError("APK has neither Java (classes.dex) nor native ARM libraries.")

    content_files = _expand_content_paths(content_paths)
    overrides = {k.lower(): v for k, v in (kind_overrides or {}).items()}
    # Venture's local import plan leaves ids empty: AssetService assigns stable
    # ids to imported assets by name, and rejects non-numeric ids.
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
            raise PocError(f"Content filename is not safe for Venture plan: {name!r}")
        if is_reserved_plan_name(name):
            raise PocError(f"Content filename is reserved by Venture: {name!r}")
        key = name.lower()
        if key in seen_names:
            raise PocError(f"Duplicate content basename in plan: {name!r}")
        seen_names.add(key)
        kind = overrides.get(name.lower())
        if kind is None:
            kind = "obb" if expansion_name(name, info.package) else "asset"
        if kind not in ("obb", "asset"):
            raise PocError(f"Content kind override for {name} must be 'obb' or 'asset'.")
        if kind == "obb" and not name.lower().endswith(".obb"):
            raise PocError(f"Content {name} cannot be kind 'obb' without a .obb filename.")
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


# ---------------------------------------------------------------------------
# Foveation mapping and launch.sh generation
# ---------------------------------------------------------------------------


def validate_foveation(mode: str, dynamic_level: str, fixed_level: str) -> None:
    if mode not in _FOVEATION_MODES:
        raise PocError(f"VENTURE_FOVEATION must be one of {_FOVEATION_MODES}, got {mode!r}.")
    for label, level in (("dynamic", dynamic_level), ("fixed", fixed_level)):
        if level not in _FOVEATION_LEVELS:
            raise PocError(f"{label} foveation level must be one of {_FOVEATION_LEVELS}, got {level!r}.")


def venture_foveation_env(mode: str, dynamic_level: str = "high", fixed_level: str = "medium") -> dict[str, str]:
    validate_foveation(mode, dynamic_level, fixed_level)
    # Exclusive foveation ownership: always disable SteamOS's host FDM layer,
    # including in 'off' mode, and never export Valve/Lepton foveation env.
    return {
        "VENTURE_FOVEATION": mode,
        "VENTURE_FOVEATION_FIXED_LEVEL": fixed_level,
        "VENTURE_FOVEATION_DYNAMIC_LEVEL": dynamic_level,
        "DISABLE_VULKAN_FDM_INJECTION_LAYER": "1",
    }


def find_forbidden_launch_tokens(script: str) -> list[str]:
    upper = script.upper()
    return [token for token in _FORBIDDEN_LAUNCH_TOKENS if token in upper]


def check_launch_script(script: str) -> list[str]:
    """Return a list of problems for a generated Venture PoC launch.sh."""
    problems = find_forbidden_launch_tokens(script)
    for token in ("VENTURE_DATA_DIR", "VENTURE_LOG_LEVEL", "VENTURE_FOVEATION", "DISABLE_VULKAN_FDM_INJECTION_LAYER"):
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
) -> str:
    if not safe_package(package):
        raise PocError(f"Unsafe package name: {package!r}")
    if not (0 <= int(log_level) <= 4):
        raise PocError("VENTURE_LOG_LEVEL must be 0..4.")
    runtime_dir = _normalize_frame_path(runtime_dir)
    game_dir = _normalize_frame_path(game_dir)
    data_dir = _normalize_frame_path(data_dir)
    log_path = _normalize_frame_path(log_path)
    env = venture_foveation_env(foveation, dynamic_level, fixed_level)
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
        raise PocError("Generated launch.sh failed safety checks: " + "; ".join(problems))
    return script


# ---------------------------------------------------------------------------
# PoC staging and deployment record
# ---------------------------------------------------------------------------


def _posix_join(*parts: str) -> str:
    return posixpath.normpath(posixpath.join(*parts))


def _normalize_frame_path(path: str) -> str:
    if path == "~":
        return DEFAULT_FRAME_HOME
    if path.startswith("~/"):
        return posixpath.normpath(DEFAULT_FRAME_HOME + path[1:])
    return path


def frame_paths(
    *,
    package: str,
    version_code: int | str,
    frame_root: str | None = None,
    runtime_dir: str = DEFAULT_RUNTIME_DIR,
    anchor_root: str = DEFAULT_ANCHOR_ROOT,
) -> dict[str, str]:
    if not safe_package(package):
        raise PocError(f"Unsafe package name: {package!r}")
    root = _normalize_frame_path(
        frame_root or _posix_join(DEFAULT_FRAME_HOME, ".local/share/frameport/poc", package)
    )
    runtime_dir = _normalize_frame_path(runtime_dir)
    anchor_root = _normalize_frame_path(anchor_root)
    game_dir = _posix_join(root, "venture", "games", package, str(version_code))
    data_dir = _posix_join(root, "venture-data")
    log_path = _posix_join(root, "launch.log")
    launch_sh = _posix_join(root, "launch.sh")
    deployment_json = _posix_join(root, "deployment.json")
    anchor_dir = _posix_join(anchor_root, f"{package}-poc")
    runtime_binary = _posix_join(runtime_dir, "usr/venture/venture-runtime")
    return {
        "frame_root": root,
        "game_dir": game_dir,
        "data_dir": data_dir,
        "log_path": log_path,
        "launch_sh": launch_sh,
        "deployment_json": deployment_json,
        "anchor_dir": anchor_dir,
        "runtime_dir": runtime_dir,
        "runtime_binary": runtime_binary,
    }


def _copy_or_link(src: Path, dst: Path, link: bool) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        dst.unlink()
    if link:
        try:
            os.link(src, dst)
            return
        except OSError:
            pass
    shutil.copy2(src, dst)


def stage_poc(
    *,
    apk_path: Path,
    content_paths: Iterable[Path],
    out_dir: Path,
    package: str | None = None,
    frame_root: str | None = None,
    runtime_dir: str = DEFAULT_RUNTIME_DIR,
    runtime_version: str = DEFAULT_RUNTIME_VERSION,
    runtime_sha256: str | None = None,
    anchor_root: str = DEFAULT_ANCHOR_ROOT,
    apk_name: str = "game.apk",
    title: str = "H3VR2 (Venture PoC)",
    foveation: str = "off",
    dynamic_level: str = "high",
    fixed_level: str = "medium",
    log_level: int = DEFAULT_LOG_LEVEL,
    expect_package: str | None = None,
    allow_patched: bool = False,
    link: bool = False,
) -> dict[str, Any]:
    validate_foveation(foveation, dynamic_level, fixed_level)
    plan, info, content_manifest = build_plan(
        apk_path,
        content_paths,
        apk_name=apk_name,
        expect_package=expect_package or package,
        allow_patched=allow_patched,
    )
    if package and info.package != package:
        raise PocError(f"APK package {info.package!r} does not match requested package {package!r}.")
    paths = frame_paths(
        package=info.package,
        version_code=info.version_code,
        frame_root=frame_root,
        runtime_dir=runtime_dir,
        anchor_root=anchor_root,
    )
    launch_script = render_launch_sh(
        runtime_dir=paths["runtime_dir"],
        game_dir=paths["game_dir"],
        data_dir=paths["data_dir"],
        log_path=paths["log_path"],
        package=info.package,
        foveation=foveation,
        dynamic_level=dynamic_level,
        fixed_level=fixed_level,
        log_level=log_level,
    )
    out_dir = out_dir.resolve()
    local_game_dir = out_dir / "venture" / "games" / info.package / str(info.version_code)
    local_game_dir.mkdir(parents=True, exist_ok=True)
    _copy_or_link(apk_path, local_game_dir / apk_name, link)
    for entry in content_manifest:
        _copy_or_link(Path(entry["source"]), local_game_dir / entry["name"], link)
    plan_path = local_game_dir / "plan.json"
    plan_path.write_text(json.dumps(plan, indent=2) + "\n", encoding="utf-8")
    validate_plan(plan, game_dir=local_game_dir)

    launch_path = out_dir / "launch.sh"
    launch_path.write_text(launch_script, encoding="utf-8", newline="\n")
    try:
        os.chmod(launch_path, 0o755)
    except OSError:
        pass

    created = utc_now_iso()
    deployment = {
        "schema": POC_SCHEMA,
        "created_utc": created,
        "title": title,
        "package": info.package,
        "version": plan["version"],
        "version_code": info.version_code,
        "account": {"mode": "local", "leaderboard_writes": False},
        "foveation": {
            "mode": foveation,
            "dynamic_level": dynamic_level,
            "fixed_level": fixed_level,
        },
        "log_level": int(log_level),
        "runtime": {
            "version": runtime_version,
            "dir": paths["runtime_dir"],
            "binary": paths["runtime_binary"],
            "appimage_sha256": runtime_sha256
            or (VENTURE_APPIMAGE_SHA256 if runtime_version == DEFAULT_RUNTIME_VERSION else None),
            "source_url": VENTURE_APPIMAGE_URL if runtime_version == DEFAULT_RUNTIME_VERSION else None,
        },
        "paths": {
            "frame_root": paths["frame_root"],
            "game_dir": paths["game_dir"],
            "data_dir": paths["data_dir"],
            "log": paths["log_path"],
            "launch_sh": paths["launch_sh"],
            "deployment_json": paths["deployment_json"],
            "anchor_dir": paths["anchor_dir"],
        },
        "plan": {
            "sha256": sha256_file(plan_path),
            "source": plan["source"],
            "app_id": plan["appId"],
            "binary_id": plan["binaryId"],
            "files": [
                {"name": f["name"], "kind": f["kind"], "size": f["size"], "sha256": f["sha256"]}
                for f in plan["files"]
            ],
        },
        "apk": {
            "source_path": str(apk_path),
            "source_sha256": info.sha256,
            "plan_name": apk_name,
            "artifact": "patched-negative-experiment" if info.likely_framebridge_patched else "original",
            "patched_markers": info.patched_markers,
            "native_abis": info.native_abis,
            "has_classes_dex": info.has_classes_dex,
        },
        "content": [
            {"name": c["name"], "kind": c["kind"], "size": c["size"], "sha256": c["sha256"]}
            for c in content_manifest
        ],
        "local_staging": str(out_dir),
    }
    deployment_path = out_dir / "deployment.json"
    deployment_path.write_text(json.dumps(deployment, indent=2) + "\n", encoding="utf-8")
    return {
        "ok": True,
        "staging_root": str(out_dir),
        "local_game_dir": str(local_game_dir),
        "plan_path": str(plan_path),
        "launch_sh": str(launch_path),
        "deployment": str(deployment_path),
        "deployment_record": deployment,
    }


# ---------------------------------------------------------------------------
# Thin SSH helpers for Frame operations
# ---------------------------------------------------------------------------


def _ssh_command(args: argparse.Namespace) -> list[str]:
    cmd = ["ssh"]
    if getattr(args, "port", None):
        cmd += ["-p", str(args.port)]
    if getattr(args, "identity", None):
        cmd += ["-i", str(args.identity)]
    for option in getattr(args, "ssh_option", None) or []:
        cmd += ["-o", option]
    cmd.append(args.host)
    return cmd


def _scp_command(args: argparse.Namespace) -> list[str]:
    cmd = ["scp"]
    if getattr(args, "port", None):
        cmd += ["-P", str(args.port)]
    if getattr(args, "identity", None):
        cmd += ["-i", str(args.identity)]
    for option in getattr(args, "ssh_option", None) or []:
        cmd += ["-o", option]
    return cmd


def run_remote(
    args: argparse.Namespace,
    command: str,
    *,
    input_text: str | None = None,
    timeout: int = 120,
) -> subprocess.CompletedProcess[str]:
    # Bytes mode keeps Windows from translating LF to CRLF in stdin scripts
    # sent to the Frame's bash/python3.
    proc = subprocess.run(
        _ssh_command(args) + [command],
        input=input_text.encode("utf-8") if input_text is not None else None,
        capture_output=True,
        timeout=timeout,
        check=False,
    )
    return subprocess.CompletedProcess(
        proc.args,
        proc.returncode,
        proc.stdout.decode("utf-8", errors="replace"),
        proc.stderr.decode("utf-8", errors="replace"),
    )


def _load_deployment(staging: Path) -> dict[str, Any]:
    path = staging / "deployment.json"
    if not path.is_file():
        raise PocError(f"Staging deployment record not found: {path}")
    return json.loads(path.read_text(encoding="utf-8"))


def cmd_remote_upload(args: argparse.Namespace) -> dict[str, Any]:
    staging = Path(args.staging).resolve()
    dep = _load_deployment(staging)
    paths = dep["paths"]
    package = dep["package"]
    version_code = dep["version_code"]
    local_game_dir = staging / "venture" / "games" / package / str(version_code)
    if not local_game_dir.is_dir():
        raise PocError(f"Staged game directory not found: {local_game_dir}")
    remote_parent = posixpath.dirname(paths["game_dir"])
    mkdir_cmd = f"mkdir -p -- {shlex.quote(remote_parent)} {shlex.quote(paths['frame_root'])}"
    result = run_remote(args, mkdir_cmd)
    if result.returncode != 0:
        raise PocError(f"Remote mkdir failed: {result.stderr.strip()}")
    scp = _scp_command(args)
    game_copy = subprocess.run(
        scp + ["-r", local_game_dir.as_posix(), f"{args.host}:{remote_parent}/"],
        capture_output=True,
        text=True,
        check=False,
    )
    if game_copy.returncode != 0:
        raise PocError(f"Uploading game directory failed: {game_copy.stderr.strip()}")
    files_copy = subprocess.run(
        scp
        + [
            (staging / "launch.sh").as_posix(),
            (staging / "deployment.json").as_posix(),
            f"{args.host}:{paths['frame_root']}/",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if files_copy.returncode != 0:
        raise PocError(f"Uploading launch.sh/deployment.json failed: {files_copy.stderr.strip()}")
    chmod = run_remote(args, f"chmod +x -- {shlex.quote(paths['launch_sh'])}")
    return {
        "ok": chmod.returncode == 0,
        "game_dir": paths["game_dir"],
        "frame_root": paths["frame_root"],
        "chmod_exit": chmod.returncode,
        "chmod_stderr": chmod.stderr.strip(),
    }


_REMOTE_VERIFY_SCRIPT = r"""
import hashlib, json, os, sys
payload = json.loads(sys.stdin.read())
game_dir = payload["game_dir"]
results = []
ok = True
for f in payload["files"]:
    path = os.path.join(game_dir, f["name"])
    entry = {"name": f["name"], "expected_size": f["size"], "expected_sha256": f.get("sha256", "")}
    try:
        st = os.stat(path)
        h = hashlib.sha256()
        with open(path, "rb") as fp:
            for chunk in iter(lambda: fp.read(1024 * 1024), b""):
                h.update(chunk)
        digest = h.hexdigest()
        entry.update({"exists": True, "size": st.st_size, "sha256": digest})
        entry["ok"] = st.st_size == f["size"] and (not f.get("sha256") or digest == f["sha256"])
    except FileNotFoundError:
        entry.update({"exists": False, "ok": False})
    ok = ok and entry["ok"]
    results.append(entry)
print(json.dumps({"ok": ok, "game_dir": game_dir, "files": results}))
"""


def cmd_remote_verify(args: argparse.Namespace) -> dict[str, Any]:
    staging = Path(args.staging).resolve()
    dep = _load_deployment(staging)
    plan_path = staging / "venture" / "games" / dep["package"] / str(dep["version_code"]) / "plan.json"
    if not plan_path.is_file():
        raise PocError(f"Staged plan.json not found: {plan_path}")
    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    validate_plan(plan)
    payload = {"game_dir": dep["paths"]["game_dir"], "files": plan["files"]}
    result = run_remote(
        args,
        f"python3 -c {shlex.quote(_REMOTE_VERIFY_SCRIPT)}",
        input_text=json.dumps(payload),
        timeout=300,
    )
    if result.returncode != 0:
        raise PocError(f"Remote verification failed: {result.stderr.strip()}")
    try:
        report = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise PocError(f"Remote verification returned non-JSON output: {result.stdout!r}") from exc
    report["remote_exit"] = result.returncode
    return report


def cmd_remote_host_check(args: argparse.Namespace) -> dict[str, Any]:
    runtime_binary = args.runtime_binary or posixpath.join(args.runtime_dir, "usr/venture/venture-runtime")
    result = run_remote(args, f"{shlex.quote(runtime_binary)} --host-check", timeout=180)
    report = {
        "ok": result.returncode == 0,
        "host": args.host,
        "runtime_binary": runtime_binary,
        "exit_code": result.returncode,
        "stdout": result.stdout,
        "stderr": result.stderr,
    }
    if args.out:
        Path(args.out).write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return report


def cmd_remote_launch(args: argparse.Namespace) -> dict[str, Any]:
    dep = _load_deployment(Path(args.staging).resolve())
    paths = dep["paths"]
    launch_sh = paths["launch_sh"]
    root = paths["frame_root"]
    if args.no_systemd:
        command = (
            f"cd -- {shlex.quote(root)} && nohup setsid bash {shlex.quote(launch_sh)} "
            ">/dev/null 2>&1 & echo $!"
        )
        result = run_remote(args, command, timeout=60)
        return {
            "ok": result.returncode == 0,
            "mode": "direct",
            "pid": result.stdout.strip(),
            "stderr": result.stderr.strip(),
        }
    unit = args.unit
    command = (
        f"systemd-run --user --collect --unit={shlex.quote(unit)} "
        f"--property=WorkingDirectory={shlex.quote(root)} "
        f"{shlex.quote(launch_sh)}"
    )
    result = run_remote(args, command, timeout=120)
    return {
        "ok": result.returncode == 0,
        "mode": "systemd-run",
        "unit": unit,
        "exit_code": result.returncode,
        "stdout": result.stdout.strip(),
        "stderr": result.stderr.strip(),
    }


def cmd_remote_stop(args: argparse.Namespace) -> dict[str, Any]:
    unit = args.unit
    command = (
        f"systemctl --user stop {shlex.quote(unit)} >/dev/null 2>&1 || true; "
        f"systemctl --user is-active {shlex.quote(unit)} || true"
    )
    result = run_remote(args, command, timeout=60)
    return {
        "ok": result.returncode == 0,
        "unit": unit,
        "state": result.stdout.strip(),
        "stderr": result.stderr.strip(),
    }


def cmd_remote_logs(args: argparse.Namespace) -> dict[str, Any]:
    dep = None
    if args.staging:
        dep = _load_deployment(Path(args.staging).resolve())
    log_path = args.log_path or (dep["paths"]["log"] if dep else None)
    if not log_path:
        raise PocError("Provide --staging or --log-path.")
    lines = args.lines
    tail = run_remote(args, f"tail -n {lines} -- {shlex.quote(log_path)} 2>&1 || true")
    journal = run_remote(
        args,
        f"journalctl --user -u {shlex.quote(args.unit)} -n {lines} --no-pager 2>&1 || true",
    )
    return {
        "ok": True,
        "log_path": log_path,
        "log_tail": tail.stdout,
        "unit": args.unit,
        "journal_tail": journal.stdout,
    }


_REMOTE_BASELINE_SCRIPT = r"""
set -u
section() { printf '\n===== %s =====\n' "$1"; }
section uname; uname -a
section os-release; cat /etc/os-release 2>&1
section python; python3 --version 2>&1
section disk; df -h "$HOME" 2>&1; du -sh "$HOME/.local/share/frameport" 2>/dev/null || true
section openxr-runtime; cat "$HOME/.config/openxr/1/active_runtime.json" 2>&1 | head -c 4000; printf '\n'
section steamvr; ls -ld "$HOME/.steam/steam/steamapps/common/SteamVR" \
  "$HOME/.local/share/Steam/steamapps/common/SteamVR" 2>&1
section frameport; ls -la "$HOME/.local/share/frameport" 2>&1
section lepton; ls -la "$HOME/.local/share/frameport" 2>&1 | head -n 50
section processes; ps -eo pid,comm,args 2>&1 | grep -Ei 'steamvr|lepton|venture|frameport' | head -n 40 || true
section systemd; systemctl --user list-units --type=service --no-pager 2>&1 | head -n 40 || true
"""


_REMOTE_SHORTCUT_SCRIPT = r"""
import importlib.util, json, os, shutil, subprocess, sys

payload = json.loads(sys.stdin.read())
anchor_dir = payload["anchor_dir"]
frame_root = payload["frame_root"]
launch_sh = payload["launch_sh"]
title = payload["title"]
tag = payload.get("tag", "Venture PoC")
agent_path = os.path.expanduser(payload.get("agent_path", "~/.local/share/frameport/agent/frameport_agent.py"))

if not os.path.isfile(agent_path):
    raise SystemExit("FramePort agent not found on Frame: " + agent_path)
spec = importlib.util.spec_from_file_location("frameport_agent_poc", agent_path)
agent = importlib.util.module_from_spec(spec)
spec.loader.exec_module(agent)

os.makedirs(anchor_dir, exist_ok=True)
anchor_launch = os.path.join(anchor_dir, "launch.sh")
shutil.copyfile(launch_sh, anchor_launch)
os.chmod(anchor_launch, 0o755)
exe = '"' + anchor_launch + '"'
start_dir = anchor_dir
results = []
with agent.shortcut_lock(wait=30) as got:
    if not got:
        raise SystemExit("FramePort shortcut lock is busy; try again later.")
    for user in agent.library_users():
        vdf = os.path.join(agent.STEAM, "userdata", user, "config/shortcuts.vdf")
        appid = agent.upsert_shortcut(vdf, exe, title, start_dir, icon="", tag=tag, openvr=True)
        results.append({"user": user, "vdf": vdf, "appid": appid})
steam_running = subprocess.run(["pgrep", "-x", "steam"], capture_output=True, text=True).returncode == 0
print(json.dumps({
    "ok": True,
    "anchor_dir": anchor_dir,
    "anchor_launch": anchor_launch,
    "exe": exe,
    "title": title,
    "tag": tag,
    "shortcuts": results,
    "steam_running": steam_running,
}))
"""


_REMOTE_CLEANUP_SCRIPT = r"""
import importlib.util, json, os, shutil, sys

payload = json.loads(sys.stdin.read())
paths = payload["paths"]
keep_data = bool(payload.get("keep_data"))
remove_runtime = bool(payload.get("remove_runtime"))
remove_shortcut = bool(payload.get("remove_shortcut"))
frame_root = paths["frame_root"]
anchor_dir = paths.get("anchor_dir", "")

def guard(path, roots):
    norm = os.path.normpath(os.path.abspath(path))
    for root in roots:
        r = os.path.normpath(os.path.abspath(root))
        if r and (norm == r or norm.startswith(r + os.sep)):
            if norm not in ("/", os.path.expanduser("~"), "/home", "/home/steamos"):
                return True
    raise SystemExit("Refusing to remove path outside PoC roots: " + path)

removed = []
kept = []
targets = [
    (paths["game_dir"], False),
    (paths["launch_sh"], False),
    (paths["deployment_json"], False),
    (os.path.join(anchor_dir, "launch.sh") if anchor_dir else "", False),
]
for target, _ in targets:
    if not target:
        continue
    if os.path.isdir(target):
        guard(target, [frame_root, anchor_dir])
        shutil.rmtree(target)
        removed.append(target)
    elif os.path.exists(target):
        guard(target, [frame_root, anchor_dir])
        os.remove(target)
        removed.append(target)

if keep_data:
    kept.append(paths["data_dir"])
else:
    if os.path.isdir(paths["data_dir"]):
        guard(paths["data_dir"], [frame_root])
        shutil.rmtree(paths["data_dir"])
        removed.append(paths["data_dir"])

runtime_dir = payload.get("runtime_dir") or paths.get("runtime_dir")
if remove_runtime:
    if runtime_dir and os.path.isdir(runtime_dir):
        guard(runtime_dir, [os.path.expanduser("~/.local/share/frameport/poc")])
        shutil.rmtree(runtime_dir)
        removed.append(runtime_dir)
elif runtime_dir:
    kept.append(runtime_dir)

shortcut_removed = []
if remove_shortcut and anchor_dir:
    agent_path = os.path.expanduser("~/.local/share/frameport/agent/frameport_agent.py")
    if os.path.isfile(agent_path):
        spec = importlib.util.spec_from_file_location("frameport_agent_poc", agent_path)
        agent = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(agent)
        exe = '"' + os.path.join(anchor_dir, "launch.sh") + '"'
        with agent.shortcut_lock(wait=30) as got:
            if not got:
                raise SystemExit("FramePort shortcut lock is busy; shortcut not removed.")
            for user in agent.library_users():
                vdf = os.path.join(agent.STEAM, "userdata", user, "config/shortcuts.vdf")
                if os.path.exists(vdf) and agent.remove_shortcut(vdf, exe):
                    shortcut_removed.append({"user": user, "exe": exe})
print(json.dumps({
    "ok": True,
    "removed": removed,
    "kept": kept,
    "shortcut_removed": shortcut_removed,
}))
"""


_REMOTE_LEPTON_CHECK_SCRIPT = r"""
import hashlib, json, os, sys

payload = json.loads(sys.stdin.read())
package = payload["package"]
home = os.path.expanduser("~")
anchor = os.path.join(home, "Applications/quest-frame", package)
report = {"package": package, "anchor": anchor, "files": {}, "missing": []}

def digest(path):
    h = hashlib.sha256()
    with open(path, "rb") as fp:
        for chunk in iter(lambda: fp.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()

for label, path in (("launch_sh", os.path.join(anchor, "launch.sh")),
                    ("deployment_json", os.path.join(anchor, "deployment.json"))):
    if os.path.isfile(path):
        report["files"][label] = {"path": path, "size": os.path.getsize(path), "sha256": digest(path)}
    else:
        report["missing"].append(path)

dep_path = os.path.join(anchor, "deployment.json")
base = None
if os.path.isfile(dep_path):
    try:
        dep = json.load(open(dep_path, encoding="utf-8"))
        base = dep.get("base")
    except Exception:
        base = None
report["base"] = base
if base:
    lepton_apk = os.path.join(base, "lepton-app/game.apk")
    lepton_data = os.path.join(base, "lepton-data")
    if os.path.isfile(lepton_apk):
        report["files"]["lepton_apk"] = {
            "path": lepton_apk,
            "size": os.path.getsize(lepton_apk),
            "sha256": digest(lepton_apk),
        }
    else:
        report["missing"].append(lepton_apk)
    report["lepton_data_exists"] = os.path.isdir(lepton_data)
    report["lepton_data"] = lepton_data
print(json.dumps(report))
"""


def cmd_remote_baseline(args: argparse.Namespace) -> dict[str, Any]:
    result = run_remote(args, "bash -s", input_text=_REMOTE_BASELINE_SCRIPT, timeout=120)
    local = {
        "captured_utc": utc_now_iso(),
        "host_platform": sys.platform,
        "python_version": sys.version,
        "cwd": str(Path.cwd()),
    }
    report = {
        "ok": result.returncode == 0,
        "frame_host": args.host,
        "frame_exit_code": result.returncode,
        "frame_stdout": result.stdout,
        "frame_stderr": result.stderr,
        "local": local,
    }
    if args.host_check_runtime_dir:
        runtime_binary = posixpath.join(args.host_check_runtime_dir, "usr/venture/venture-runtime")
        hc = run_remote(args, f"{shlex.quote(runtime_binary)} --host-check", timeout=180)
        report["host_check"] = {
            "runtime_binary": runtime_binary,
            "exit_code": hc.returncode,
            "stdout": hc.stdout,
            "stderr": hc.stderr,
        }
    if args.out:
        Path(args.out).write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return report


_REMOTE_RUNTIME_INSTALL_SCRIPT = r"""
import datetime, hashlib, json, os, shutil, subprocess, sys, tempfile, urllib.request

payload = json.loads(sys.stdin.read())
runtime_dir = os.path.normpath(os.path.abspath(payload["runtime_dir"]))
expected_sha = payload["sha256"].lower()
replace = bool(payload.get("replace"))
url = payload.get("url") or ""
local_path = payload.get("appimage_path") or ""
filename = payload.get("filename") or os.path.basename(url) or "Venture.AppImage"

if os.path.exists(runtime_dir) and os.listdir(runtime_dir) and not replace:
    raise SystemExit("Runtime directory already exists and is not empty; pass --replace to replace it: " + runtime_dir)
parent = os.path.dirname(runtime_dir)
os.makedirs(parent, exist_ok=True)
workdir = tempfile.mkdtemp(prefix="frameport-venture-runtime-", dir=parent)

def digest(path):
    h = hashlib.sha256()
    with open(path, "rb") as fp:
        for chunk in iter(lambda: fp.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()

try:
    appimage = local_path
    if not appimage:
        appimage = os.path.join(workdir, filename)
        request = urllib.request.Request(url, headers={"User-Agent": "frameport-phase0-poc"})
        with urllib.request.urlopen(request, timeout=120) as response, open(appimage, "wb") as out:
            shutil.copyfileobj(response, out)
    actual_sha = digest(appimage)
    if actual_sha != expected_sha:
        raise SystemExit(f"AppImage SHA-256 mismatch: expected {expected_sha}, got {actual_sha}")
    os.chmod(appimage, 0o755)
    extract_dir = os.path.join(workdir, "extract")
    os.makedirs(extract_dir)
    result = subprocess.run([appimage, "--appimage-extract"], cwd=extract_dir, capture_output=True, text=True)
    if result.returncode != 0:
        raise SystemExit("AppImage extraction failed: " + (result.stderr or result.stdout))
    root = os.path.join(extract_dir, "squashfs-root")
    if not os.path.isdir(root):
        raise SystemExit("AppImage extraction produced no squashfs-root directory")
    if os.path.exists(runtime_dir):
        shutil.rmtree(runtime_dir)
    shutil.move(root, runtime_dir)
    binary = os.path.join(runtime_dir, "usr/venture/venture-runtime")
    if not os.path.isfile(binary):
        raise SystemExit("Extracted runtime lacks usr/venture/venture-runtime")
    os.chmod(binary, 0o755)
    missing = [rel for rel in payload.get("layout_files", []) if not os.path.exists(os.path.join(runtime_dir, rel))]
    record = {
        "schema": "frameport-venture-runtime-poc/1",
        "version": payload.get("version", ""),
        "source_url": url or None,
        "source_path": local_path or None,
        "sha256": actual_sha,
        "runtime_dir": runtime_dir,
        "binary": binary,
        "missing_layout_files": missing,
        "installed_utc": datetime.datetime.now(datetime.timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z"),
    }
    with open(os.path.join(runtime_dir, "runtime-install.json"), "w", encoding="utf-8") as fp:
        json.dump(record, fp, indent=2)
        fp.write("\n")
    print(json.dumps({"ok": not missing, **record}))
finally:
    shutil.rmtree(workdir, ignore_errors=True)
    if payload.get("delete_uploaded") and local_path:
        try:
            os.remove(local_path)
        except OSError:
            pass
"""


def cmd_remote_shortcut(args: argparse.Namespace) -> dict[str, Any]:
    dep = _load_deployment(Path(args.staging).resolve())
    paths = dep["paths"]
    payload = {
        "anchor_dir": paths["anchor_dir"],
        "frame_root": paths["frame_root"],
        "launch_sh": paths["launch_sh"],
        "title": args.title or dep.get("title") or f"{dep['package']} (Venture PoC)",
        "tag": args.tag,
        "agent_path": args.agent_path,
    }
    result = run_remote(
        args,
        f"python3 -c {shlex.quote(_REMOTE_SHORTCUT_SCRIPT)}",
        input_text=json.dumps(payload),
        timeout=120,
    )
    if result.returncode != 0:
        raise PocError(f"Remote shortcut creation failed: {result.stderr.strip() or result.stdout.strip()}")
    try:
        report = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise PocError(f"Remote shortcut returned non-JSON output: {result.stdout!r}") from exc
    report["remote_exit"] = result.returncode
    return report


def cmd_remote_cleanup(args: argparse.Namespace) -> dict[str, Any]:
    dep = _load_deployment(Path(args.staging).resolve())
    payload = {
        "paths": dep["paths"],
        "runtime_dir": dep["runtime"]["dir"],
        "keep_data": args.keep_data,
        "remove_runtime": args.remove_runtime,
        "remove_shortcut": args.remove_shortcut,
    }
    result = run_remote(
        args,
        f"python3 -c {shlex.quote(_REMOTE_CLEANUP_SCRIPT)}",
        input_text=json.dumps(payload),
        timeout=120,
    )
    if result.returncode != 0:
        raise PocError(f"Remote cleanup failed: {result.stderr.strip() or result.stdout.strip()}")
    try:
        report = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise PocError(f"Remote cleanup returned non-JSON output: {result.stdout!r}") from exc
    report["remote_exit"] = result.returncode
    return report


def cmd_runtime_fetch_local(args: argparse.Namespace) -> dict[str, Any]:
    url = args.url or VENTURE_APPIMAGE_URL
    expected = (args.sha256 or VENTURE_APPIMAGE_SHA256).lower()
    out = Path(args.out) if args.out else Path.cwd() / os.path.basename(url)
    if not args.sha256 and url != VENTURE_APPIMAGE_URL:
        raise PocError("Custom --url requires an explicit --sha256.")
    out.parent.mkdir(parents=True, exist_ok=True)
    if out.is_file() and sha256_file(out) == expected:
        return {"ok": True, "path": str(out), "sha256": expected, "cached": True, "url": url}
    tmp = out.with_name(out.name + ".part")
    request = urllib.request.Request(url, headers={"User-Agent": "frameport-phase0-poc"})
    with urllib.request.urlopen(request, timeout=120) as response, tmp.open("wb") as handle:
        shutil.copyfileobj(response, handle)
    actual = sha256_file(tmp)
    if actual != expected:
        tmp.unlink(missing_ok=True)
        raise PocError(f"AppImage SHA-256 mismatch: expected {expected}, got {actual}")
    tmp.replace(out)
    return {"ok": True, "path": str(out), "sha256": actual, "size": out.stat().st_size, "url": url}


def cmd_remote_runtime_install(args: argparse.Namespace) -> dict[str, Any]:
    runtime_dir = args.runtime_dir or DEFAULT_RUNTIME_DIR
    expected = (args.sha256 or VENTURE_APPIMAGE_SHA256).lower()
    url = args.url or VENTURE_APPIMAGE_URL
    if args.url and not args.sha256 and args.url != VENTURE_APPIMAGE_URL:
        raise PocError("Custom --url requires an explicit --sha256.")
    payload: dict[str, Any] = {
        "runtime_dir": runtime_dir,
        "sha256": expected,
        "url": url,
        "filename": VENTURE_APPIMAGE_NAME,
        "version": VENTURE_RELEASE_TAG.lstrip("v"),
        "replace": args.replace,
        "layout_files": list(RUNTIME_LAYOUT_FILES),
        "delete_uploaded": False,
    }
    if args.appimage_local:
        local = Path(args.appimage_local).resolve()
        if not local.is_file():
            raise PocError(f"AppImage not found: {local}")
        actual = sha256_file(local)
        if actual != expected:
            raise PocError(f"Local AppImage SHA-256 mismatch: expected {expected}, got {actual}")
        if args.appimage_remote_path:
            payload["appimage_path"] = args.appimage_remote_path
        else:
            remote_tmp = _posix_join(posixpath.dirname(runtime_dir), f".{VENTURE_APPIMAGE_NAME}.upload")
            payload["appimage_path"] = remote_tmp
            payload["delete_uploaded"] = True
            mkdir = run_remote(args, f"mkdir -p -- {shlex.quote(posixpath.dirname(remote_tmp))}")
            if mkdir.returncode != 0:
                raise PocError(f"Remote mkdir failed: {mkdir.stderr.strip()}")
            upload = subprocess.run(
                _scp_command(args) + [local.as_posix(), f"{args.host}:{remote_tmp}"],
                capture_output=True,
                text=True,
                check=False,
            )
            if upload.returncode != 0:
                raise PocError(f"Uploading AppImage failed: {upload.stderr.strip()}")
            payload["url"] = ""
    elif args.appimage_remote_path:
        payload["appimage_path"] = args.appimage_remote_path
        payload["url"] = ""
    result = run_remote(
        args,
        f"python3 -c {shlex.quote(_REMOTE_RUNTIME_INSTALL_SCRIPT)}",
        input_text=json.dumps(payload),
        timeout=900,
    )
    if result.returncode != 0:
        raise PocError(f"Remote runtime install failed: {result.stderr.strip() or result.stdout.strip()}")
    try:
        report = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise PocError(f"Remote runtime install returned non-JSON output: {result.stdout!r}") from exc
    report["remote_exit"] = result.returncode
    return report


def cmd_remote_lepton_check(args: argparse.Namespace) -> dict[str, Any]:
    payload = {"package": args.package}
    result = run_remote(
        args,
        f"python3 -c {shlex.quote(_REMOTE_LEPTON_CHECK_SCRIPT)}",
        input_text=json.dumps(payload),
        timeout=180,
    )
    if result.returncode != 0:
        raise PocError(f"Remote Lepton check failed: {result.stderr.strip() or result.stdout.strip()}")
    try:
        report = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise PocError(f"Remote Lepton check returned non-JSON output: {result.stdout!r}") from exc
    report["remote_exit"] = result.returncode
    return report


def cmd_remote_lepton_launch(args: argparse.Namespace) -> dict[str, Any]:
    anchor = args.anchor or _posix_join(DEFAULT_FRAME_HOME, "Applications/quest-frame", args.package)
    launch_sh = _posix_join(anchor, "launch.sh")
    log_path = _posix_join(anchor, "launch.log")
    check = run_remote(args, f"test -x {shlex.quote(launch_sh)}", timeout=30)
    if check.returncode != 0:
        raise PocError(f"Production Lepton launch.sh not found or not executable: {launch_sh}")
    if args.no_systemd:
        command = (
            f"cd -- {shlex.quote(anchor)} && nohup setsid bash {shlex.quote(launch_sh)} "
            ">/dev/null 2>&1 & echo $!"
        )
        result = run_remote(args, command, timeout=60)
        return {
            "ok": result.returncode == 0,
            "mode": "direct",
            "pid": result.stdout.strip(),
            "anchor": anchor,
            "launch_sh": launch_sh,
            "log_path": log_path,
            "stderr": result.stderr.strip(),
        }
    command = (
        f"systemd-run --user --collect --unit={shlex.quote(args.unit)} "
        f"--property=WorkingDirectory={shlex.quote(anchor)} "
        f"{shlex.quote(launch_sh)}"
    )
    result = run_remote(args, command, timeout=120)
    return {
        "ok": result.returncode == 0,
        "mode": "systemd-run",
        "unit": args.unit,
        "anchor": anchor,
        "launch_sh": launch_sh,
        "log_path": log_path,
        "exit_code": result.returncode,
        "stdout": result.stdout.strip(),
        "stderr": result.stderr.strip(),
    }


# ---------------------------------------------------------------------------
# G7 log summarization
# ---------------------------------------------------------------------------

_TIMELINE_KEYS = {
    "t": r"\bt=(\d+)m\b",
    "fps": r"\bfps=([\d.]+)",
    "worst_frame_ms": r"\bworst_frame_ms=([\d.]+)",
    "long_frames": r"\blong_frames=(\d+)",
    "frame_ms": r"\bframe_ms=([\d.]+)/([\d.]+)/([\d.]+)",
    "cpu": r"\bcpu=([\d.]+)%",
    "gpu_busy": r"\bgpu_busy=(\d+)%",
    "gpu_frame_ms": r"\bgpu_frame_ms=([\d.]+)",
    "wait_ms": r"\bwait_ms=([\d.]+)",
    "app_ms": r"\bapp_ms=([\d.]+)",
    "margin_ms": r"\bmargin_ms=([-\d.]+)",
    "min_margin_ms": r"\bmin_margin_ms=([-\d.]+)",
    "late": r"\blate=(\d+)",
    "timeouts": r"\btimeouts=(\d+)",
    "eye": r"\beye=(\d+x\d+)",
    "faults": r"\bfaults=(\d+)",
    "hard_faults": r"\bhard_faults=(\d+)",
    "read_mib": r"\bread_mib=([\d.]+)",
    "machine_cpu": r"\bmachine_cpu=(\d+)%",
    "cpu_mhz": r"\bcpu_mhz=(\d+)/(\d+)",
    "private_mib": r"\bprivate_mib=(\d+)",
    "gpu_mib": r"\bgpu_mib=(\d+)/(\d+)",
    "threads": r"\bthreads=(\d+)",
}


def _stats(values: list[float]) -> dict[str, Any] | None:
    if not values:
        return None
    ordered = sorted(values)
    n = len(ordered)
    median = ordered[n // 2] if n % 2 else (ordered[n // 2 - 1] + ordered[n // 2]) / 2
    return {
        "count": n,
        "mean": round(sum(ordered) / n, 3),
        "median": round(median, 3),
        "min": round(ordered[0], 3),
        "max": round(ordered[-1], 3),
    }


def _timeline_value(line: str, key: str) -> Any:
    pattern = _TIMELINE_KEYS[key]
    match = re.search(pattern, line)
    if not match:
        return None
    if key in ("frame_ms", "cpu_mhz", "gpu_mib"):
        return [float(match.group(i)) for i in range(1, match.group(0).count("/") + 2)]
    raw = match.group(1)
    if key in ("eye",):
        return raw
    if key in ("fps", "worst_frame_ms", "cpu", "gpu_frame_ms", "wait_ms", "app_ms", "margin_ms",
               "min_margin_ms", "read_mib"):
        return float(raw)
    return int(raw)


def summarize_log(log_path: Path, label: str | None = None) -> dict[str, Any]:
    text = log_path.read_text(encoding="utf-8", errors="replace")
    timeline: list[dict[str, Any]] = []
    frames_submitted = 0
    xr_end_frame_errors = 0
    timestamps: list[float] = []
    foveation_last = ""
    eye_gaze = False
    eye_tracked_density = False
    system_initialized = False
    itemdb_regenerated = False
    waiting_for_platform = False
    error_lines = 0
    for line in text.splitlines():
        stamp = re.match(r"^\s+([\d.]+)\s+\d+\s+", line)
        if stamp:
            timestamps.append(float(stamp.group(1)))
        if "E [" in line or "FATAL" in line or "Fatal" in line:
            error_lines += 1
        if "System initialized!" in line:
            system_initialized = True
        if "ItemDb regenerated!" in line:
            itemdb_regenerated = True
        if "Waiting for Platform" in line:
            waiting_for_platform = True
        if "Eye gaze: available" in line:
            eye_gaze = True
        if "Foveation: eye-tracked with density maps" in line:
            eye_tracked_density = True
        if "Foveation:" in line:
            foveation_last = line.strip()
        if "[timeline]" in line and "fps=" in line:
            sample = {key: _timeline_value(line, key) for key in _TIMELINE_KEYS}
            sample["raw"] = line.strip()
            timeline.append(sample)
        submitted = re.search(r"Frames submitted=(\d+).*?xrEndFrame_errors=(\d+)", line)
        if submitted:
            frames_submitted = max(frames_submitted, int(submitted.group(1)))
            xr_end_frame_errors = max(xr_end_frame_errors, int(submitted.group(2)))
    fps_values = [s["fps"] for s in timeline if s.get("fps") is not None]
    frame_p50 = [s["frame_ms"][0] for s in timeline if s.get("frame_ms")]
    frame_p95 = [s["frame_ms"][1] for s in timeline if s.get("frame_ms")]
    frame_worst = [s["frame_ms"][2] for s in timeline if s.get("frame_ms")]
    worst = [s["worst_frame_ms"] for s in timeline if s.get("worst_frame_ms") is not None]
    gpu_busy = [s["gpu_busy"] for s in timeline if s.get("gpu_busy") is not None]
    gpu_frame = [s["gpu_frame_ms"] for s in timeline if s.get("gpu_frame_ms") is not None]
    cpu = [s["cpu"] for s in timeline if s.get("cpu") is not None]
    machine_cpu = [s["machine_cpu"] for s in timeline if s.get("machine_cpu") is not None]
    private_mib = [s["private_mib"] for s in timeline if s.get("private_mib") is not None]
    gpu_mib = [s["gpu_mib"][0] for s in timeline if s.get("gpu_mib")]
    long_frames = sum(s.get("long_frames") or 0 for s in timeline)
    faults = sum(s.get("faults") or 0 for s in timeline)
    hard_faults = sum(s.get("hard_faults") or 0 for s in timeline)
    return {
        "ok": True,
        "label": label,
        "log": str(log_path),
        "duration_s": round(timestamps[-1] - timestamps[0], 3) if len(timestamps) >= 2 else None,
        "timeline_samples": len(timeline),
        "fps": _stats(fps_values),
        "frame_ms_p50": _stats(frame_p50),
        "frame_ms_p95": _stats(frame_p95),
        "frame_ms_worst": _stats(frame_worst),
        "worst_frame_ms": _stats(worst),
        "long_frames_total": long_frames,
        "gpu_busy_pct": _stats(gpu_busy),
        "gpu_frame_ms": _stats(gpu_frame),
        "cpu_pct": _stats(cpu),
        "machine_cpu_pct": _stats(machine_cpu),
        "private_mib_max": max(private_mib) if private_mib else None,
        "gpu_mib_max": max(gpu_mib) if gpu_mib else None,
        "faults_total": faults,
        "hard_faults_total": hard_faults,
        "frames_submitted_max": frames_submitted,
        "xr_end_frame_errors_max": xr_end_frame_errors,
        "error_lines": error_lines,
        "markers": {
            "system_initialized": system_initialized,
            "itemdb_regenerated": itemdb_regenerated,
            "waiting_for_platform": waiting_for_platform,
        },
        "foveation": {
            "eye_gaze_available": eye_gaze,
            "eye_tracked_density": eye_tracked_density,
            "last_line": foveation_last,
        },
    }


def _cmd_summarize_log(args: argparse.Namespace) -> None:
    report = summarize_log(args.log, args.label)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    _print_json(report)


def build_benchmark_report(logs: list[tuple[str, Path]]) -> dict[str, Any]:
    samples = [summarize_log(path, label) for label, path in logs]
    arms: dict[str, Any] = {}
    for label in sorted({sample["label"] for sample in samples if sample.get("label")}):
        items = [sample for sample in samples if sample.get("label") == label]

        def sample_medians(group: list[dict[str, Any]], key: str) -> list[float]:
            return [
                float(sample[key]["median"])
                for sample in group
                if isinstance(sample.get(key), dict) and sample[key].get("median") is not None
            ]

        arms[label] = {
            "samples": len(items),
            "fps": _stats(sample_medians(items, "fps")),
            "frame_ms_p50": _stats(sample_medians(items, "frame_ms_p50")),
            "gpu_frame_ms": _stats(sample_medians(items, "gpu_frame_ms")),
            "gpu_busy_pct": _stats(sample_medians(items, "gpu_busy_pct")),
            "cpu_pct": _stats(sample_medians(items, "cpu_pct")),
            "markers": {
                "system_initialized": all(sample["markers"]["system_initialized"] for sample in items),
                "itemdb_regenerated": all(sample["markers"]["itemdb_regenerated"] for sample in items),
                "eye_gaze_available": all(sample["foveation"]["eye_gaze_available"] for sample in items),
                "eye_tracked_density": all(sample["foveation"]["eye_tracked_density"] for sample in items),
            },
        }
    return {
        "ok": True,
        "samples": samples,
        "arms": arms,
        "notes": [
            "Single-run summaries are not conclusive; use 3+ samples per arm per the Phase 0 plan.",
            "Arm L uses a FramePort-patched APK; arms V and I use the original APK and are the direct comparison.",
        ],
    }


def _cmd_benchmark_report(args: argparse.Namespace) -> None:
    logs: list[tuple[str, Path]] = []
    for item in args.log:
        label, sep, path = item.partition("=")
        if not sep or not label or not path:
            raise PocError(f"--log must be LABEL=PATH, got {item!r}")
        logs.append((label, Path(path)))
    if not logs:
        raise PocError("At least one --log LABEL=PATH is required.")
    report = build_benchmark_report(logs)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    _print_json(report)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _print_json(data: Any) -> None:
    print(json.dumps(data, indent=2))


def _add_ssh_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--host", required=True, help="SSH destination for the Frame (user@host).")
    parser.add_argument("--port", type=int, default=None, help="SSH port.")
    parser.add_argument("--identity", default=None, help="SSH identity file.")
    parser.add_argument("--ssh-option", action="append", default=[], help="Extra ssh/scp -o option (repeatable).")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Phase 0 Venture PoC harness (prototype; not wired into FramePort production)."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_info = sub.add_parser("apk-info", help="Inspect an APK manifest, ABI slices, and FrameBridge markers.")
    p_info.add_argument("apk", type=Path)
    p_info.set_defaults(func=lambda a: _print_json(asdict(inspect_apk(a.apk))))

    p_plan = sub.add_parser("plan", help="Generate a Venture plan.json from an original APK + content files.")
    p_plan.add_argument("apk", type=Path)
    p_plan.add_argument(
        "--content",
        action="append",
        type=Path,
        default=[],
        help="Content file or directory (repeatable).",
    )
    p_plan.add_argument("--out", type=Path, default=None, help="Write plan.json to this path (default stdout).")
    p_plan.add_argument("--apk-name", default="game.apk")
    p_plan.add_argument("--expect-package", default=None)
    p_plan.add_argument(
        "--allow-patched",
        action="store_true",
        help="Allow FramePort-patched APK (negative experiment only).",
    )
    p_plan.add_argument(
        "--kind",
        action="append",
        default=[],
        metavar="NAME=KIND",
        help="Override content kind (obb/asset).",
    )
    p_plan.set_defaults(func=_cmd_plan)

    p_val = sub.add_parser("validate-plan", help="Validate plan.json using Venture 0.3.1 rules.")
    p_val.add_argument("plan", type=Path)
    p_val.add_argument("--game-dir", type=Path, default=None, help="Also verify files/sizes/sha256 in this directory.")
    p_val.add_argument("--require-plan-json", action="store_true")
    p_val.set_defaults(func=_cmd_validate_plan)

    p_sum = sub.add_parser("summarize-log", help="Summarize a Venture launch.log for G7 benchmarking.")
    p_sum.add_argument("log", type=Path)
    p_sum.add_argument("--label", default=None, help="Optional arm/sample label (for example V or I).")
    p_sum.add_argument("--out", type=Path, default=None)
    p_sum.set_defaults(func=_cmd_summarize_log)

    p_bench = sub.add_parser("benchmark-report", help="Combine labeled Venture logs into a G7 benchmark report.")
    p_bench.add_argument("--log", action="append", default=[], metavar="LABEL=PATH", help="Repeatable.")
    p_bench.add_argument("--out", type=Path, default=None)
    p_bench.set_defaults(func=_cmd_benchmark_report)

    p_sh = sub.add_parser("launch-sh", help="Render a Venture-specific PoC launch.sh.")
    p_sh.add_argument("--runtime-dir", default=DEFAULT_RUNTIME_DIR)
    p_sh.add_argument("--game-dir", required=True)
    p_sh.add_argument("--data-dir", required=True)
    p_sh.add_argument("--log-path", required=True)
    p_sh.add_argument("--package", required=True)
    p_sh.add_argument("--foveation", choices=_FOVEATION_MODES, default="off")
    p_sh.add_argument("--dynamic-level", choices=_FOVEATION_LEVELS, default="high")
    p_sh.add_argument("--fixed-level", choices=_FOVEATION_LEVELS, default="medium")
    p_sh.add_argument("--log-level", type=int, default=DEFAULT_LOG_LEVEL)
    p_sh.add_argument("--out", type=Path, default=None)
    p_sh.set_defaults(func=_cmd_launch_sh)

    p_chk = sub.add_parser("check-launch-sh", help="Check a launch.sh for forbidden Lepton/Valve env.")
    p_chk.add_argument("script", type=Path)
    p_chk.set_defaults(func=_cmd_check_launch_sh)

    p_stage = sub.add_parser("stage", help="Build a local PoC staging tree (plan, launch.sh, deployment record).")
    p_stage.add_argument("--apk", type=Path, required=True)
    p_stage.add_argument(
        "--content",
        action="append",
        type=Path,
        default=[],
        help="Content file or directory (repeatable).",
    )
    p_stage.add_argument("--out", type=Path, required=True, help="Local staging root (mirrors Frame PoC root).")
    p_stage.add_argument("--package", default=None)
    p_stage.add_argument("--expect-package", default=None)
    p_stage.add_argument("--title", default="H3VR2 (Venture PoC)")
    p_stage.add_argument(
        "--frame-root",
        default=None,
        help="Frame PoC root (default /home/steamos/.local/share/frameport/poc/<package>).",
    )
    p_stage.add_argument("--runtime-dir", default=DEFAULT_RUNTIME_DIR)
    p_stage.add_argument("--runtime-version", default=DEFAULT_RUNTIME_VERSION)
    p_stage.add_argument("--runtime-sha256", default=None)
    p_stage.add_argument("--anchor-root", default=DEFAULT_ANCHOR_ROOT)
    p_stage.add_argument("--apk-name", default="game.apk")
    p_stage.add_argument("--foveation", choices=_FOVEATION_MODES, default="off")
    p_stage.add_argument("--dynamic-level", choices=_FOVEATION_LEVELS, default="high")
    p_stage.add_argument("--fixed-level", choices=_FOVEATION_LEVELS, default="medium")
    p_stage.add_argument("--log-level", type=int, default=DEFAULT_LOG_LEVEL)
    p_stage.add_argument("--allow-patched", action="store_true")
    p_stage.add_argument("--link", action="store_true", help="Hardlink instead of copy when possible.")
    p_stage.set_defaults(func=_cmd_stage)

    p_up = sub.add_parser("remote-upload", help="Upload a staged PoC tree to the Frame over SSH/SCP.")
    _add_ssh_options(p_up)
    p_up.add_argument("--staging", type=Path, required=True)
    p_up.set_defaults(func=lambda a: _print_json(cmd_remote_upload(a)))

    p_ver = sub.add_parser("remote-verify", help="Verify deployed plan files/sizes/sha256 on the Frame.")
    _add_ssh_options(p_ver)
    p_ver.add_argument("--staging", type=Path, required=True)
    p_ver.set_defaults(func=lambda a: _print_json(cmd_remote_verify(a)))

    p_fetch = sub.add_parser(
        "runtime-fetch-local",
        help="Download and SHA-256 verify the pinned Venture AppImage on the PC.",
    )
    p_fetch.add_argument("--out", type=Path, default=None)
    p_fetch.add_argument("--url", default=None)
    p_fetch.add_argument("--sha256", default=None)
    p_fetch.set_defaults(func=lambda a: _print_json(cmd_runtime_fetch_local(a)))

    p_rt = sub.add_parser(
        "remote-runtime-install",
        help="Download/upload, verify, and extract Venture into the PoC runtime dir.",
    )
    _add_ssh_options(p_rt)
    p_rt.add_argument("--runtime-dir", default=DEFAULT_RUNTIME_DIR)
    p_rt.add_argument("--url", default=None)
    p_rt.add_argument("--sha256", default=None)
    p_rt.add_argument("--appimage-local", type=Path, default=None, help="Use a pre-downloaded local AppImage.")
    p_rt.add_argument("--appimage-remote-path", default=None, help="Use an AppImage already present on the Frame.")
    p_rt.add_argument("--replace", action="store_true", help="Replace an existing non-empty PoC runtime dir.")
    p_rt.set_defaults(func=lambda a: _print_json(cmd_remote_runtime_install(a)))

    p_hc = sub.add_parser("remote-host-check", help="Run venture-runtime --host-check on the Frame.")
    _add_ssh_options(p_hc)
    p_hc.add_argument("--runtime-dir", default=DEFAULT_RUNTIME_DIR)
    p_hc.add_argument("--runtime-binary", default=None)
    p_hc.add_argument("--out", type=Path, default=None)
    p_hc.set_defaults(func=lambda a: _print_json(cmd_remote_host_check(a)))

    p_launch = sub.add_parser("remote-launch", help="Launch the staged PoC launch.sh on the Frame.")
    _add_ssh_options(p_launch)
    p_launch.add_argument("--staging", type=Path, required=True)
    p_launch.add_argument("--unit", default=DEFAULT_UNIT)
    p_launch.add_argument("--no-systemd", action="store_true", help="Run detached directly instead of systemd-run.")
    p_launch.set_defaults(func=lambda a: _print_json(cmd_remote_launch(a)))

    p_stop = sub.add_parser("remote-stop", help="Stop the PoC systemd unit on the Frame.")
    _add_ssh_options(p_stop)
    p_stop.add_argument("--unit", default=DEFAULT_UNIT)
    p_stop.set_defaults(func=lambda a: _print_json(cmd_remote_stop(a)))

    p_logs = sub.add_parser("remote-logs", help="Fetch Venture log tail and unit journal tail from the Frame.")
    _add_ssh_options(p_logs)
    p_logs.add_argument("--staging", type=Path, default=None)
    p_logs.add_argument("--log-path", default=None)
    p_logs.add_argument("--unit", default=DEFAULT_UNIT)
    p_logs.add_argument("--lines", type=int, default=200)
    p_logs.set_defaults(func=lambda a: _print_json(cmd_remote_logs(a)))

    p_base = sub.add_parser("remote-baseline", help="Capture Frame/PC baseline environment data (Workstream 0).")
    _add_ssh_options(p_base)
    p_base.add_argument("--host-check-runtime-dir", default=None)
    p_base.add_argument("--out", type=Path, default=None)
    p_base.set_defaults(func=lambda a: _print_json(cmd_remote_baseline(a)))

    p_sc = sub.add_parser(
        "remote-shortcut",
        help="Create a separate test-only Steam shortcut via FramePort's deployed VDF helpers.",
    )
    _add_ssh_options(p_sc)
    p_sc.add_argument("--staging", type=Path, required=True)
    p_sc.add_argument("--title", default=None)
    p_sc.add_argument("--tag", default="Venture PoC")
    p_sc.add_argument("--agent-path", default="~/.local/share/frameport/agent/frameport_agent.py")
    p_sc.set_defaults(func=lambda a: _print_json(cmd_remote_shortcut(a)))

    p_clean = sub.add_parser("remote-cleanup", help="Remove PoC game/data/shortcut/runtime on the Frame.")
    _add_ssh_options(p_clean)
    p_clean.add_argument("--staging", type=Path, required=True)
    p_clean.add_argument("--keep-data", action="store_true", help="Keep VENTURE_DATA_DIR (saves/cache).")
    p_clean.add_argument("--remove-runtime", action="store_true", help="Also remove the PoC-only runtime dir.")
    p_clean.add_argument("--remove-shortcut", action="store_true", help="Also remove the test-only Steam shortcut.")
    p_clean.set_defaults(func=lambda a: _print_json(cmd_remote_cleanup(a)))

    p_lc = sub.add_parser("remote-lepton-check", help="Record production Lepton install state without modifying it.")
    _add_ssh_options(p_lc)
    p_lc.add_argument("--package", default="com.rustltd.h3vr2")
    p_lc.set_defaults(func=lambda a: _print_json(cmd_remote_lepton_check(a)))

    p_ll = sub.add_parser(
        "remote-lepton-launch",
        help="Launch the production Lepton anchor script for fallback testing.",
    )
    _add_ssh_options(p_ll)
    p_ll.add_argument("--package", default="com.rustltd.h3vr2")
    p_ll.add_argument("--anchor", default=None, help="Override production anchor dir.")
    p_ll.add_argument("--unit", default="frameport-poc-lepton-fallback")
    p_ll.add_argument("--no-systemd", action="store_true", help="Run detached directly instead of systemd-run.")
    p_ll.set_defaults(func=lambda a: _print_json(cmd_remote_lepton_launch(a)))

    return parser


def _parse_kind_overrides(values: list[str]) -> dict[str, str]:
    result: dict[str, str] = {}
    for value in values:
        if "=" not in value:
            raise PocError(f"--kind expects NAME=KIND, got {value!r}")
        name, kind = value.split("=", 1)
        if kind not in ("obb", "asset"):
            raise PocError(f"--kind kind must be obb or asset, got {kind!r}")
        result[name.strip()] = kind.strip()
    return result


def _cmd_plan(args: argparse.Namespace) -> None:
    plan, info, content = build_plan(
        args.apk,
        args.content,
        apk_name=args.apk_name,
        expect_package=args.expect_package,
        allow_patched=args.allow_patched,
        kind_overrides=_parse_kind_overrides(args.kind),
    )
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(plan, indent=2) + "\n", encoding="utf-8")
        _print_json(
            {
                "ok": True,
                "out": str(args.out),
                "package": plan["package"],
                "version": plan["version"],
                "versionCode": plan["versionCode"],
                "files": len(plan["files"]),
                "patched_markers": info.patched_markers,
            }
        )
    else:
        _print_json(plan)


def _cmd_validate_plan(args: argparse.Namespace) -> None:
    plan = json.loads(args.plan.read_text(encoding="utf-8"))
    summary = validate_plan(plan, game_dir=args.game_dir, require_plan_json=args.require_plan_json)
    _print_json({"ok": True, **summary})


def _cmd_launch_sh(args: argparse.Namespace) -> None:
    script = render_launch_sh(
        runtime_dir=args.runtime_dir,
        game_dir=args.game_dir,
        data_dir=args.data_dir,
        log_path=args.log_path,
        package=args.package,
        foveation=args.foveation,
        dynamic_level=args.dynamic_level,
        fixed_level=args.fixed_level,
        log_level=args.log_level,
    )
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(script, encoding="utf-8", newline="\n")
        _print_json({"ok": True, "out": str(args.out), "foveation": args.foveation})
    else:
        sys.stdout.write(script)


def _cmd_check_launch_sh(args: argparse.Namespace) -> None:
    script = args.script.read_text(encoding="utf-8")
    problems = check_launch_script(script)
    _print_json({"ok": not problems, "problems": problems})


def _cmd_stage(args: argparse.Namespace) -> None:
    result = stage_poc(
        apk_path=args.apk,
        content_paths=args.content,
        out_dir=args.out,
        package=args.package,
        frame_root=args.frame_root,
        runtime_dir=args.runtime_dir,
        runtime_version=args.runtime_version,
        runtime_sha256=args.runtime_sha256,
        anchor_root=args.anchor_root,
        apk_name=args.apk_name,
        title=args.title,
        foveation=args.foveation,
        dynamic_level=args.dynamic_level,
        fixed_level=args.fixed_level,
        log_level=args.log_level,
        expect_package=args.expect_package,
        allow_patched=args.allow_patched,
        link=args.link,
    )
    _print_json(result)


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        args.func(args)
    except (PocError, ManifestError, PlanError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
