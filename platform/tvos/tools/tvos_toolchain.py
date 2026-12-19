#!/usr/bin/env python3
"""Reproducible build, deterministic packaging, and verification for the tvOS Godot toolchain."""

from __future__ import annotations

import argparse
import ast
from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from typing import Any, Callable, Iterable
import zipfile

REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_PIN_PATH = Path(__file__).resolve().parent / "toolchain_pin.json"
DEFAULT_DIST_DIR = REPO_ROOT / "misc" / "dist" / "apple_embedded_xcode"

FIXED_ZIP_DATE_TIME = (1980, 1, 1, 0, 0, 0)
HEX_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
HEX_COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
SHORT_HASH_RE = re.compile(r"^[0-9a-f]{7,40}$")
DISALLOWED_CHANNEL_RE = re.compile(r"^(dev|alpha|beta|rc)\d*$")
DISALLOWED_CHANNELS = frozenset({"dev", "alpha", "beta", "rc"})

STATIC_DIST_ENTRIES = (
    "godot_apple_embedded",
    "godot_apple_embedded.xcodeproj",
    "data.pck",
    "PrivacyInfo.xcprivacy",
)
XCFRAMEWORK_SPECS = (
    (
        "libgodot.tvos.debug.xcframework",
        "libgodot.tvos.template_debug.arm64.a",
        "libgodot.tvos.template_debug.arm64.simulator.a",
    ),
    (
        "libgodot.tvos.release.xcframework",
        "libgodot.tvos.template_release.arm64.a",
        "libgodot.tvos.template_release.arm64.simulator.a",
    ),
)
REQUIRED_TEMPLATE_FILES = (
    "godot_apple_embedded/godot_apple_embedded-Info.plist",
    "godot_apple_embedded/Launch Screen.storyboard",
    "godot_apple_embedded.xcodeproj/project.pbxproj",
    "PrivacyInfo.xcprivacy",
)

GLES3_SYMBOLS = ("_OBJC_CLASS_$_EAGLContext", "__ZN15RasterizerGLES312make_currentEb")
METAL_SYMBOLS = ("_MTLCreateSystemDefaultDevice",)
PRIVACY_SENSITIVE_SYMBOLS = (
    "_OBJC_CLASS_$_AVAudioApplication",
    "_objc_msgSend$recordPermission",
    "_objc_msgSend$requestRecordPermissionWithCompletionHandler:",
    "_AVAudioSessionCategoryPlayAndRecord",
    "_OBJC_CLASS_$_CMMotionManager",
)

JUNK_BASENAMES = frozenset({".DS_Store", "__MACOSX"})


class ToolchainError(Exception):
    """Raised when toolchain validation, build, or packaging fails."""


@dataclass(frozen=True)
class TemplateBuildSpec:
    name: str
    library: str
    target: str
    simulator: bool
    scons_args: tuple[str, ...]


@dataclass(frozen=True)
class ToolchainPin:
    schema_version: int
    godot_version: str
    godot_major: int
    godot_minor: int
    godot_patch: int
    godot_status: str
    template_dir: str
    upstream_tag: str
    upstream_commit: str
    pinned_fork_base_commit: str
    minimum_tvos_version: str
    editor_binary: str
    template_archive: str
    editor_scons_args: tuple[str, ...]
    template_builds: tuple[TemplateBuildSpec, ...]
    tvos_zip_top_level_entries: tuple[str, ...]

    @property
    def template_rel_path(self) -> str:
        return f"editor_data/export_templates/{self.template_dir}/{self.template_archive}"

    @property
    def expected_version_prefix(self) -> str:
        return f"{self.godot_version}.{self.godot_status}."


@dataclass
class ArchiveInspection:
    member_path: str
    size_bytes: int
    sha256: str
    archs: list[str] = field(default_factory=list)
    has_gles3: bool | None = None
    has_metal: bool | None = None
    has_accesskit: bool | None = None
    privacy_sensitive_symbols: list[str] = field(default_factory=list)


@dataclass
class VerificationReport:
    toolchain_dir: str
    ok: bool = True
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    editor_version: str | None = None
    hashes: dict[str, str] = field(default_factory=dict)
    zip_top_level_entries: list[str] = field(default_factory=list)
    zip_entry_count: int = 0
    archives: list[ArchiveInspection] = field(default_factory=list)
    dist_parity_checked: int = 0
    manifest_present: bool = False

    def fail(self, message: str) -> None:
        self.ok = False
        self.errors.append(message)

    def warn(self, message: str) -> None:
        self.warnings.append(message)

    def to_dict(self) -> dict[str, Any]:
        return {
            "toolchain_dir": self.toolchain_dir,
            "ok": self.ok,
            "errors": self.errors,
            "warnings": self.warnings,
            "editor_version": self.editor_version,
            "hashes": self.hashes,
            "zip_top_level_entries": self.zip_top_level_entries,
            "zip_entry_count": self.zip_entry_count,
            "archives": [
                {
                    "member_path": a.member_path,
                    "size_bytes": a.size_bytes,
                    "sha256": a.sha256,
                    "archs": a.archs,
                    "has_gles3": a.has_gles3,
                    "has_metal": a.has_metal,
                    "has_accesskit": a.has_accesskit,
                    "privacy_sensitive_symbols": a.privacy_sensitive_symbols,
                }
                for a in self.archives
            ],
            "dist_parity_checked": self.dist_parity_checked,
            "manifest_present": self.manifest_present,
        }


def load_pin(pin_path: Path = DEFAULT_PIN_PATH) -> ToolchainPin:
    raw = json.loads(pin_path.read_text(encoding="utf-8"))
    if raw.get("schema_version") != 1:
        raise ToolchainError(f"Unsupported pin schema_version: {raw.get('schema_version')!r}")

    status = str(raw["godot_status"])
    if status != "stable" or any(tok in status.lower() for tok in DISALLOWED_CHANNELS):
        raise ToolchainError(f"Pin must target stable release only, got status {status!r}")

    for commit_key in ("upstream_commit", "pinned_fork_base_commit"):
        commit_val = str(raw[commit_key])
        if not HEX_COMMIT_RE.match(commit_val):
            raise ToolchainError(f"Pin {commit_key} must be a 40-char lowercase hex SHA, got {commit_val!r}")

    major = int(raw["godot_major"])
    minor = int(raw["godot_minor"])
    patch = int(raw["godot_patch"])
    expected_ver = f"{major}.{minor}" if patch == 0 else f"{major}.{minor}.{patch}"
    if str(raw["godot_version"]) != expected_ver:
        raise ToolchainError(f"Pin godot_version {raw['godot_version']!r} disagrees with {expected_ver!r}")

    expected_template_dir = f"{expected_ver}.{status}"
    if str(raw["template_dir"]) != expected_template_dir:
        raise ToolchainError(
            f"Pin template_dir {raw['template_dir']!r} disagrees with {expected_template_dir!r}"
        )

    builds = tuple(
        TemplateBuildSpec(
            name=str(item["name"]),
            library=str(item["library"]),
            target=str(item["target"]),
            simulator=bool(item["simulator"]),
            scons_args=tuple(str(arg) for arg in item["scons_args"]),
        )
        for item in raw["template_builds"]
    )
    if len(builds) != 4:
        raise ToolchainError(f"Pin must define exactly 4 template builds, got {len(builds)}")
    for spec in builds:
        if "platform=tvos" not in spec.scons_args or "arch=arm64" not in spec.scons_args:
            raise ToolchainError(f"Template build {spec.name!r} missing platform=tvos or arch=arm64")
        if "opengl3=yes" not in spec.scons_args:
            raise ToolchainError(f"Template build {spec.name!r} must include opengl3=yes")

    top_entries = tuple(sorted(str(entry) for entry in raw["tvos_zip_top_level_entries"]))
    expected_top = tuple(sorted((*STATIC_DIST_ENTRIES, *(s[0] for s in XCFRAMEWORK_SPECS))))
    if top_entries != expected_top:
        raise ToolchainError(f"Pin tvos_zip_top_level_entries {top_entries!r} != {expected_top!r}")

    return ToolchainPin(
        schema_version=1,
        godot_version=expected_ver,
        godot_major=major,
        godot_minor=minor,
        godot_patch=patch,
        godot_status=status,
        template_dir=expected_template_dir,
        upstream_tag=str(raw["upstream_tag"]),
        upstream_commit=str(raw["upstream_commit"]),
        pinned_fork_base_commit=str(raw["pinned_fork_base_commit"]),
        minimum_tvos_version=str(raw["minimum_tvos_version"]),
        editor_binary=str(raw["editor_binary"]),
        template_archive=str(raw["template_archive"]),
        editor_scons_args=tuple(str(arg) for arg in raw["editor_scons_args"]),
        template_builds=builds,
        tvos_zip_top_level_entries=top_entries,
    )


def parse_version_py(version_py_path: Path) -> dict[str, Any]:
    tree = ast.parse(version_py_path.read_text(encoding="utf-8"), filename=str(version_py_path))
    values: dict[str, Any] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            values[node.targets[0].id] = ast.literal_eval(node.value)
    required = ("major", "minor", "patch", "status")
    missing = [k for k in required if k not in values]
    if missing:
        raise ToolchainError(f"{version_py_path} missing required keys: {', '.join(missing)}")
    return values


def validate_repo_version(repo_root: Path, pin: ToolchainPin) -> dict[str, Any]:
    version_data = parse_version_py(repo_root / "version.py")
    if (
        int(version_data["major"]) != pin.godot_major
        or int(version_data["minor"]) != pin.godot_minor
        or int(version_data["patch"]) != pin.godot_patch
        or str(version_data["status"]) != pin.godot_status
    ):
        raise ToolchainError(
            f"version.py ({version_data['major']}.{version_data['minor']}.{version_data['patch']}.{version_data['status']}) "
            f"does not match pin ({pin.godot_major}.{pin.godot_minor}.{pin.godot_patch}.{pin.godot_status})"
        )
    return version_data


def validate_editor_version_string(
    raw_stdout: str,
    raw_stderr: str,
    pin: ToolchainPin,
    expected_commit: str | None = None,
) -> str:
    if raw_stderr.strip():
        raise ToolchainError(f"Editor --version wrote unexpected diagnostics to stderr: {raw_stderr.strip()!r}")
    lines = [line.strip() for line in raw_stdout.splitlines() if line.strip()]
    if len(lines) != 1:
        raise ToolchainError(f"Editor --version must emit exactly one non-empty line, got {len(lines)}: {lines!r}")
    version_str = lines[0]
    prefix = pin.expected_version_prefix
    if not version_str.startswith(prefix):
        raise ToolchainError(f"Editor version {version_str!r} does not start with required stable prefix {prefix!r}")
    suffix = version_str[len(prefix) :]
    parts = suffix.split(".")
    if not parts or any(not part for part in parts):
        raise ToolchainError(f"Editor version {version_str!r} has empty build suffix part")
    for part in parts:
        if any(ch.isspace() or not ch.isprintable() for ch in part):
            raise ToolchainError(f"Editor version {version_str!r} has invalid characters in suffix part {part!r}")
        if DISALLOWED_CHANNEL_RE.match(part.lower()):
            raise ToolchainError(f"Editor version {version_str!r} contains disallowed channel token {part!r}")
    if expected_commit:
        expected_lower = expected_commit.lower()
        if not SHORT_HASH_RE.match(expected_lower):
            raise ToolchainError(f"Invalid --expected-commit value: {expected_commit!r}")
        if len(parts) >= 2 and re.fullmatch(r"[0-9a-f]{9}", parts[-1]):
            if not expected_lower.startswith(parts[-1]) and not parts[-1].startswith(expected_lower):
                raise ToolchainError(
                    f"Editor embedded commit suffix {parts[-1]!r} does not match expected commit {expected_commit!r}"
                )
    return version_str


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def parse_sha256sums(text: str) -> dict[str, str]:
    entries: dict[str, str] = {}
    for lineno, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.strip()
        if not line:
            continue
        match = re.match(r"^([0-9a-fA-F]{64})  (.+)$", raw_line.rstrip("\r\n"))
        if not match:
            raise ToolchainError(f"Malformed SHA256SUMS line {lineno}: {raw_line!r}")
        digest = match.group(1).lower()
        rel_path = match.group(2)
        if rel_path.startswith("/") or rel_path.startswith("\\") or ".." in Path(rel_path).parts:
            raise ToolchainError(f"Unsafe path in SHA256SUMS line {lineno}: {rel_path!r}")
        if rel_path in entries:
            raise ToolchainError(f"Duplicate entry in SHA256SUMS line {lineno}: {rel_path!r}")
        entries[rel_path] = digest
    if not entries:
        raise ToolchainError("SHA256SUMS contains no entries")
    return entries


def format_sha256sums(entries: Iterable[tuple[str, str]]) -> str:
    lines = []
    for rel_path, digest in entries:
        lower = digest.lower()
        if not HEX_SHA256_RE.match(lower):
            raise ToolchainError(f"Invalid SHA-256 digest for {rel_path!r}: {digest!r}")
        lines.append(f"{lower}  {rel_path}\n")
    return "".join(lines)


def _is_junk_path(path: Path) -> bool:
    for part in path.parts:
        if part in JUNK_BASENAMES or part.startswith("._"):
            return True
    return False


def _copy_entry_clean(src: Path, dst: Path) -> None:
    if src.is_symlink():
        raise ToolchainError(f"Refusing to stage symlink in export template: {src}")
    if src.is_dir():
        dst.mkdir(parents=True, exist_ok=True)
        for child in sorted(src.iterdir(), key=lambda p: p.name):
            if _is_junk_path(Path(child.name)):
                continue
            _copy_entry_clean(child, dst / child.name)
    else:
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)


def pack_deterministic_zip(staging_dir: Path, output_zip: Path, expected_top_entries: tuple[str, ...]) -> str:
    actual_top = tuple(sorted(p.name for p in staging_dir.iterdir() if not _is_junk_path(Path(p.name))))
    if actual_top != tuple(sorted(expected_top_entries)):
        raise ToolchainError(
            f"Staging directory top-level entries {list(actual_top)!r} != expected {list(sorted(expected_top_entries))!r}"
        )

    entries: list[tuple[str, Path, bool]] = []
    for root, dirs, files in os.walk(staging_dir):
        root_path = Path(root)
        dirs[:] = sorted(d for d in dirs if not _is_junk_path(Path(d)))
        rel_root = root_path.relative_to(staging_dir)
        if rel_root != Path("."):
            entries.append((rel_root.as_posix() + "/", root_path, True))
        for filename in sorted(files):
            if _is_junk_path(Path(filename)):
                continue
            full_path = root_path / filename
            if full_path.is_symlink():
                raise ToolchainError(f"Refusing to zip symlink: {full_path}")
            rel_file = full_path.relative_to(staging_dir).as_posix()
            entries.append((rel_file, full_path, False))

    entries.sort(key=lambda item: item[0].encode("utf-8"))

    output_zip.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(output_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for arcname, full_path, is_dir in entries:
            zi = zipfile.ZipInfo(filename=arcname, date_time=FIXED_ZIP_DATE_TIME)
            zi.create_system = 3  # Unix
            if is_dir:
                zi.compress_type = zipfile.ZIP_STORED
                zi.external_attr = (stat.S_IFDIR | 0o755) << 16 | 0x10
                zf.writestr(zi, b"")
            else:
                mode = 0o755 if os.access(full_path, os.X_OK) else 0o644
                zi.compress_type = zipfile.ZIP_DEFLATED
                zi.external_attr = (stat.S_IFREG | mode) << 16
                zf.writestr(zi, full_path.read_bytes())

    return sha256_file(output_zip)


def _canonicalize_xcframework_plist(framework_dir: Path) -> None:
    plist_path = framework_dir / "Info.plist"
    if not plist_path.is_file():
        raise ToolchainError(f"Generated XCFramework missing Info.plist: {plist_path}")
    data = plistlib.loads(plist_path.read_bytes())
    libs = data.get("AvailableLibraries")
    if isinstance(libs, list):
        data["AvailableLibraries"] = sorted(libs, key=lambda item: str(item.get("LibraryIdentifier", "")))
    plist_path.write_bytes(plistlib.dumps(data, fmt=plistlib.FMT_XML, sort_keys=True))


def _validate_xcframework_plist(plist_bytes: bytes, framework_name: str, zip_names: set[str]) -> list[str]:
    try:
        data = plistlib.loads(plist_bytes)
    except Exception as exc:  # noqa: BLE001
        raise ToolchainError(f"{framework_name}/Info.plist is not valid plist XML: {exc}") from exc

    libs = data.get("AvailableLibraries")
    if not isinstance(libs, list) or len(libs) != 2:
        raise ToolchainError(f"{framework_name}/Info.plist must declare exactly 2 AvailableLibraries slices")

    found_slices: set[str] = set()
    archive_paths: list[str] = []
    for lib in libs:
        if not isinstance(lib, dict):
            raise ToolchainError(f"{framework_name}/Info.plist contains non-dict library entry")
        platform = lib.get("SupportedPlatform")
        variant = lib.get("SupportedPlatformVariant")
        archs = lib.get("SupportedArchitectures")
        lib_id = lib.get("LibraryIdentifier")
        binary_path = lib.get("BinaryPath")
        if platform != "tvos":
            raise ToolchainError(f"{framework_name}: expected SupportedPlatform 'tvos', got {platform!r}")
        if archs != ["arm64"]:
            raise ToolchainError(f"{framework_name}: expected SupportedArchitectures ['arm64'], got {archs!r}")
        if variant is None:
            slice_key = "device"
        elif variant == "simulator":
            slice_key = "simulator"
        else:
            raise ToolchainError(f"{framework_name}: unexpected SupportedPlatformVariant {variant!r}")
        if slice_key in found_slices:
            raise ToolchainError(f"{framework_name}: duplicate {slice_key} slice")
        found_slices.add(slice_key)
        if not lib_id or not binary_path:
            raise ToolchainError(f"{framework_name}: missing LibraryIdentifier or BinaryPath in {slice_key} slice")
        zip_member = f"{framework_name}/{lib_id}/{binary_path}"
        if zip_member not in zip_names:
            raise ToolchainError(f"{framework_name}: declared binary missing from tvos.zip: {zip_member}")
        archive_paths.append(zip_member)

    if found_slices != {"device", "simulator"}:
        raise ToolchainError(f"{framework_name}: missing required slices, found {sorted(found_slices)!r}")
    return sorted(archive_paths)


def inspect_archive_binary(archive_path: Path) -> tuple[list[str], bool, bool, bool, list[str]]:
    """Inspect a static archive (.a) on macOS using lipo and nm."""
    archs: list[str] = []
    lipo = subprocess.run(["lipo", "-archs", str(archive_path)], capture_output=True, text=True, check=False)
    if lipo.returncode == 0:
        archs = lipo.stdout.strip().split()
    else:
        raise ToolchainError(f"lipo -archs failed on {archive_path.name}: {lipo.stderr.strip()}")

    nm = subprocess.run(["nm", "-u", str(archive_path)], capture_output=True, text=True, check=False)
    if nm.returncode != 0:
        raise ToolchainError(f"nm -u failed on {archive_path.name}: {nm.stderr.strip()}")
    symbols = {line.strip() for line in nm.stdout.splitlines() if line.strip()}

    has_gles3 = all(sym in symbols for sym in GLES3_SYMBOLS)
    has_metal = any(sym in symbols for sym in METAL_SYMBOLS)
    has_accesskit = any("accesskit" in sym.lower() for sym in symbols)
    privacy_hits = [sym for sym in PRIVACY_SENSITIVE_SYMBOLS if sym in symbols]
    return archs, has_gles3, has_metal, has_accesskit, privacy_hits


def verify_toolchain(
    toolchain_dir: Path,
    pin: ToolchainPin,
    *,
    expected_commit: str | None = None,
    dist_dir: Path | None = None,
    strict_playback_only: bool = False,
    require_manifest: bool = False,
    skip_editor_exec: bool = False,
    skip_binary_inspect: bool = False,
    binary_inspector: Callable[[Path], tuple[list[str], bool, bool, bool, list[str]]] = inspect_archive_binary,
) -> VerificationReport:
    resolved = toolchain_dir.resolve()
    report = VerificationReport(toolchain_dir=str(resolved))

    if not resolved.is_dir():
        report.fail(f"Toolchain directory does not exist: {resolved}")
        return report

    # 1. Self-contained marker and required files.
    if not (resolved / "_sc_").is_file() and not (resolved / "._sc_").is_file():
        report.fail("Missing self-contained marker (_sc_ or ._sc_) in toolchain root")

    editor_path = resolved / pin.editor_binary
    if not editor_path.is_file():
        report.fail(f"Missing editor binary: {editor_path}")
    elif not os.access(editor_path, os.X_OK):
        report.fail(f"Editor binary is not executable: {editor_path}")

    zip_path = resolved / pin.template_rel_path
    if not zip_path.is_file():
        report.fail(f"Missing export template archive: {zip_path}")

    sums_path = resolved / "SHA256SUMS"
    if not sums_path.is_file():
        report.fail(f"Missing SHA256SUMS: {sums_path}")
    else:
        try:
            sums = parse_sha256sums(sums_path.read_text(encoding="utf-8"))
        except ToolchainError as exc:
            report.fail(str(exc))
            sums = {}

        required_sum_paths = {pin.editor_binary, pin.template_rel_path}
        missing_in_sums = sorted(required_sum_paths - set(sums.keys()))
        if missing_in_sums:
            report.fail(f"SHA256SUMS missing required entries: {', '.join(missing_in_sums)}")

        for rel_path, expected_digest in sums.items():
            target = resolved / rel_path
            if not target.is_file():
                report.fail(f"SHA256SUMS target file missing: {rel_path}")
                continue
            actual_digest = sha256_file(target)
            report.hashes[rel_path] = actual_digest
            if actual_digest != expected_digest:
                report.fail(
                    f"SHA-256 mismatch for {rel_path}: expected {expected_digest}, got {actual_digest}"
                )

    # 2. Editor --version check.
    if editor_path.is_file() and os.access(editor_path, os.X_OK) and not skip_editor_exec:
        try:
            proc = subprocess.run([str(editor_path), "--version"], capture_output=True, text=True, check=False, timeout=30)
            if proc.returncode != 0:
                report.fail(f"Editor --version exited with status {proc.returncode}: {proc.stderr.strip()}")
            else:
                report.editor_version = validate_editor_version_string(
                    proc.stdout, proc.stderr, pin, expected_commit=expected_commit
                )
                if report.editor_version == f"{pin.godot_version}.{pin.godot_status}.custom_build":
                    report.warn(
                        "Editor version omits embedded Git commit suffix (built without accessible .git metadata); "
                        "rely on SHA256SUMS and toolchain-manifest.json for provenance"
                    )
        except (OSError, subprocess.SubprocessError, ToolchainError) as exc:
            report.fail(f"Editor version check failed: {exc}")

    # 3. tvos.zip structure, XCFrameworks, and binary slices.
    if zip_path.is_file():
        try:
            with zipfile.ZipFile(zip_path, "r") as zf:
                bad_member = zf.testzip()
                if bad_member is not None:
                    report.fail(f"Corrupt member inside tvos.zip: {bad_member}")

                infos = zf.infolist()
                report.zip_entry_count = len(infos)
                names = [info.filename for info in infos]
                name_set = set(names)
                if len(names) != len(name_set):
                    report.fail("Duplicate entry paths found inside tvos.zip")

                top_levels: set[str] = set()
                for name in names:
                    p = Path(name)
                    if name.startswith("/") or name.startswith("\\") or ".." in p.parts:
                        report.fail(f"Unsafe zip member path: {name!r}")
                        continue
                    if _is_junk_path(p):
                        report.fail(f"Disallowed metadata entry in tvos.zip: {name!r}")
                    top_levels.add(p.parts[0])

                report.zip_top_level_entries = sorted(top_levels)
                if tuple(report.zip_top_level_entries) != pin.tvos_zip_top_level_entries:
                    report.fail(
                        f"tvos.zip top-level entries {report.zip_top_level_entries!r} != "
                        f"expected {list(pin.tvos_zip_top_level_entries)!r}"
                    )

                for req_file in REQUIRED_TEMPLATE_FILES:
                    if req_file not in name_set:
                        report.fail(f"Missing required template file in tvos.zip: {req_file}")

                declared_archives: list[str] = []
                for fw_name, _, _ in XCFRAMEWORK_SPECS:
                    plist_member = f"{fw_name}/Info.plist"
                    if plist_member not in name_set:
                        report.fail(f"Missing XCFramework manifest in tvos.zip: {plist_member}")
                        continue
                    stub_empties = sorted(n for n in names if n.startswith(f"{fw_name}/") and n.endswith("/empty"))
                    if stub_empties:
                        report.fail(
                            f"{fw_name}: contains placeholder stub files from dist tree: {', '.join(stub_empties)}"
                        )
                    try:
                        declared_archives.extend(_validate_xcframework_plist(zf.read(plist_member), fw_name, name_set))
                    except ToolchainError as exc:
                        report.fail(str(exc))

                with tempfile.TemporaryDirectory(prefix="tvos-verify-") as tmp:
                    tmp_path = Path(tmp)
                    for member in declared_archives:
                        info = zf.getinfo(member)
                        if info.file_size <= 0:
                            report.fail(f"Empty static archive in tvos.zip: {member}")
                            continue
                        extracted = Path(zf.extract(member, tmp_path))
                        digest = sha256_file(extracted)
                        inspection = ArchiveInspection(
                            member_path=member,
                            size_bytes=info.file_size,
                            sha256=digest,
                        )
                        if not skip_binary_inspect:
                            try:
                                archs, has_gles3, has_metal, has_accesskit, privacy_hits = binary_inspector(extracted)
                                inspection.archs = archs
                                inspection.has_gles3 = has_gles3
                                inspection.has_metal = has_metal
                                inspection.has_accesskit = has_accesskit
                                inspection.privacy_sensitive_symbols = privacy_hits
                                if archs != ["arm64"]:
                                    report.fail(f"{member}: expected arm64 slice, got {archs!r}")
                                if not has_gles3:
                                    report.fail(f"{member}: missing GLES3 symbols (built without opengl3=yes)")
                                if privacy_hits:
                                    msg = f"{member}: contains privacy-sensitive recording/motion symbols: {', '.join(privacy_hits)}"
                                    if strict_playback_only:
                                        report.fail(msg)
                                    else:
                                        report.warn(msg)
                            except ToolchainError as exc:
                                report.fail(str(exc))
                        report.archives.append(inspection)

                # 4. Optional repo template parity check.
                if dist_dir is not None:
                    if not dist_dir.is_dir():
                        report.fail(f"Reference dist directory does not exist: {dist_dir}")
                    else:
                        checked = 0
                        for info in infos:
                            if info.is_dir():
                                continue
                            if info.filename.startswith("libgodot.tvos."):
                                continue
                            repo_file = dist_dir / info.filename
                            if not repo_file.is_file():
                                report.fail(f"tvos.zip contains file absent from {dist_dir}: {info.filename}")
                                continue
                            zip_hash = hashlib.sha256(zf.read(info.filename)).hexdigest()
                            repo_hash = sha256_file(repo_file)
                            if zip_hash != repo_hash:
                                report.fail(f"Template file drift vs repo for {info.filename}")
                            checked += 1
                        report.dist_parity_checked = checked
        except zipfile.BadZipFile as exc:
            report.fail(f"Invalid tvos.zip archive: {exc}")

    # 5. Optional or required manifest verification.
    manifest_path = resolved / "toolchain-manifest.json"
    if manifest_path.is_file():
        report.manifest_present = True
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            if manifest.get("schema_version") != 1:
                report.fail(f"Unsupported toolchain-manifest.json schema_version: {manifest.get('schema_version')!r}")
            if manifest.get("godot_version") != pin.godot_version or manifest.get("godot_status") != pin.godot_status:
                report.fail(
                    f"Manifest Godot version {manifest.get('godot_version')}.{manifest.get('godot_status')} "
                    f"does not match pin {pin.godot_version}.{pin.godot_status}"
                )
            if manifest.get("upstream_commit") != pin.upstream_commit:
                report.fail(
                    f"Manifest upstream_commit {manifest.get('upstream_commit')!r} != pin {pin.upstream_commit!r}"
                )
            if expected_commit:
                manifest_commit = str(manifest.get("fork_commit", "")).lower()
                if not manifest_commit.startswith(expected_commit.lower()):
                    report.fail(
                        f"Manifest fork_commit {manifest_commit!r} does not match expected commit {expected_commit!r}"
                    )
            recorded_artifacts = manifest.get("artifacts", {})
            for rel_path, actual_digest in report.hashes.items():
                recorded = recorded_artifacts.get(rel_path)
                if recorded != actual_digest:
                    report.fail(
                        f"Manifest digest mismatch for {rel_path}: manifest={recorded!r}, actual={actual_digest!r}"
                    )
            recorded_members = manifest.get("template_archives", {})
            if not isinstance(recorded_members, dict):
                report.fail("Manifest template_archives must be a JSON object")
            else:
                for inspection in report.archives:
                    rec_member = recorded_members.get(inspection.member_path)
                    if rec_member != inspection.sha256:
                        report.fail(
                            f"Manifest digest mismatch for {inspection.member_path}: "
                            f"manifest={rec_member!r}, actual={inspection.sha256!r}"
                        )
        except (OSError, json.JSONDecodeError) as exc:
            report.fail(f"Failed to parse toolchain-manifest.json: {exc}")
    elif require_manifest:
        report.fail("Missing required toolchain-manifest.json")

    return report


def _git_output(repo_root: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(repo_root), *args], capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise ToolchainError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc.stdout.strip()


def _git_is_ancestor(repo_root: Path, ancestor: str, descendant: str = "HEAD") -> bool:
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "merge-base", "--is-ancestor", ancestor, descendant],
        capture_output=True,
        text=True,
        check=False,
    )
    return proc.returncode == 0


def check_repo_state(
    repo_root: Path,
    pin: ToolchainPin,
    *,
    allow_dirty: bool = False,
    expected_commit: str | None = None,
) -> dict[str, Any]:
    validate_repo_version(repo_root, pin)
    head_commit = _git_output(repo_root, "rev-parse", "HEAD")
    dirty_output = _git_output(repo_root, "status", "--porcelain")
    is_dirty = bool(dirty_output)
    if is_dirty and not allow_dirty:
        raise ToolchainError("Git checkout has uncommitted changes (commit/clean first, or pass --allow-dirty)")
    if not _git_is_ancestor(repo_root, pin.upstream_commit, "HEAD"):
        raise ToolchainError(
            f"HEAD ({head_commit}) does not contain pinned upstream Godot commit {pin.upstream_commit}"
        )
    if not _git_is_ancestor(repo_root, pin.pinned_fork_base_commit, "HEAD"):
        raise ToolchainError(
            f"HEAD ({head_commit}) does not contain pinned fork base commit {pin.pinned_fork_base_commit}"
        )
    if expected_commit and not head_commit.lower().startswith(expected_commit.lower()):
        raise ToolchainError(f"HEAD ({head_commit}) does not match --expected-commit ({expected_commit})")
    return {
        "head_commit": head_commit,
        "is_dirty": is_dirty,
        "upstream_commit": pin.upstream_commit,
        "pinned_fork_base_commit": pin.pinned_fork_base_commit,
    }


def build_scons_env(pin: ToolchainPin, build_name: str | None = None) -> dict[str, str]:
    env = os.environ.copy()
    env["GODOT_VERSION_STATUS"] = pin.godot_status
    env["ZERO_AR_DATE"] = "1"
    if build_name:
        env["BUILD_NAME"] = build_name
    else:
        env.pop("BUILD_NAME", None)
    return env


def build_plan_dict(
    repo_root: Path,
    pin: ToolchainPin,
    *,
    jobs: int | None = None,
    build_name: str | None = None,
    extra_scons_args: list[str] | None = None,
    skip_editor: bool = False,
    skip_templates: bool = False,
) -> dict[str, Any]:
    extra = list(extra_scons_args or [])
    job_args = [f"-j{jobs}"] if jobs else []
    commands: list[dict[str, Any]] = []
    if not skip_editor:
        commands.append(
            {
                "name": "editor",
                "output": f"bin/{pin.editor_binary}",
                "command": ["scons", *pin.editor_scons_args, *job_args, *extra],
            }
        )
    if not skip_templates:
        for spec in pin.template_builds:
            commands.append(
                {
                    "name": spec.name,
                    "output": f"bin/{spec.library}",
                    "command": ["scons", *spec.scons_args, *job_args, *extra],
                }
            )
    return {
        "godot_version": pin.godot_version,
        "godot_status": pin.godot_status,
        "template_dir": pin.template_dir,
        "upstream_tag": pin.upstream_tag,
        "upstream_commit": pin.upstream_commit,
        "pinned_fork_base_commit": pin.pinned_fork_base_commit,
        "env": {
            "GODOT_VERSION_STATUS": pin.godot_status,
            "ZERO_AR_DATE": "1",
            **({"BUILD_NAME": build_name} if build_name else {}),
        },
        "scons_steps": commands,
        "tvos_zip_top_level_entries": list(pin.tvos_zip_top_level_entries),
        "repo_root": str(repo_root.resolve()),
    }


def _tool_version(command: list[str]) -> str | None:
    try:
        proc = subprocess.run(command, capture_output=True, text=True, check=False, timeout=15)
        if proc.returncode == 0:
            lines = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
            return " | ".join(lines[:2]) if lines else None
    except (OSError, subprocess.SubprocessError):
        return None
    return None


def pack_toolchain(
    *,
    repo_root: Path,
    pin: ToolchainPin,
    bin_dir: Path,
    dist_dir: Path,
    output_dir: Path,
    allow_in_repo: bool = False,
    force: bool = False,
    skip_verify: bool = False,
    skip_editor_exec: bool = False,
    skip_binary_inspect: bool = False,
    strict_playback_only: bool = False,
    xcframework_builder: Callable[[Path, Path, Path], None] | None = None,
    binary_inspector: Callable[[Path], tuple[list[str], bool, bool, bool, list[str]]] = inspect_archive_binary,
) -> VerificationReport | None:
    repo_resolved = repo_root.resolve()
    out_resolved = output_dir.resolve()
    if not allow_in_repo and (out_resolved == repo_resolved or repo_resolved in out_resolved.parents):
        raise ToolchainError(
            f"Refusing to pack toolchain inside repository tree ({out_resolved}); "
            "choose an external output directory (or pass --allow-in-repo)"
        )

    if out_resolved.exists():
        if not out_resolved.is_dir():
            raise ToolchainError(f"Output path exists and is not a directory: {out_resolved}")
        if any(out_resolved.iterdir()) and not force:
            raise ToolchainError(f"Output directory is not empty: {out_resolved} (pass --force to overwrite)")

    editor_src = bin_dir / pin.editor_binary
    if not editor_src.is_file():
        raise ToolchainError(f"Missing built editor binary: {editor_src}")
    for spec in pin.template_builds:
        lib_path = bin_dir / spec.library
        if not lib_path.is_file():
            raise ToolchainError(f"Missing built tvOS template library: {lib_path}")

    for entry in STATIC_DIST_ENTRIES:
        if not (dist_dir / entry).exists():
            raise ToolchainError(f"Missing dist template entry: {dist_dir / entry}")

    def default_xcframework_builder(device_lib: Path, sim_lib: Path, out_fw: Path) -> None:
        subprocess.run(
            [
                "xcodebuild",
                "-create-xcframework",
                "-library",
                str(device_lib),
                "-library",
                str(sim_lib),
                "-output",
                str(out_fw),
            ],
            check=True,
        )

    builder = xcframework_builder or default_xcframework_builder

    with tempfile.TemporaryDirectory(prefix="tvos-pack-") as tmp:
        stage_dir = Path(tmp) / "stage"
        stage_dir.mkdir()
        for entry in STATIC_DIST_ENTRIES:
            _copy_entry_clean(dist_dir / entry, stage_dir / entry)
        for fw_name, device_lib_name, sim_lib_name in XCFRAMEWORK_SPECS:
            fw_path = stage_dir / fw_name
            builder(bin_dir / device_lib_name, bin_dir / sim_lib_name, fw_path)
            _canonicalize_xcframework_plist(fw_path)

        out_resolved.mkdir(parents=True, exist_ok=True)
        editor_dst = out_resolved / pin.editor_binary
        shutil.copy2(editor_src, editor_dst)
        editor_dst.chmod(editor_dst.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

        (out_resolved / "_sc_").touch()

        zip_dst = out_resolved / pin.template_rel_path
        zip_hash = pack_deterministic_zip(stage_dir, zip_dst, pin.tvos_zip_top_level_entries)
        editor_hash = sha256_file(editor_dst)

        sums_content = format_sha256sums(
            [
                (pin.editor_binary, editor_hash),
                (pin.template_rel_path, zip_hash),
            ]
        )
        (out_resolved / "SHA256SUMS").write_text(sums_content, encoding="utf-8")

        fork_commit: str | None = None
        is_dirty: bool | None = None
        try:
            fork_commit = _git_output(repo_root, "rev-parse", "HEAD")
            is_dirty = bool(_git_output(repo_root, "status", "--porcelain"))
        except ToolchainError:
            pass

        template_member_hashes: dict[str, str] = {}
        with zipfile.ZipFile(zip_dst, "r") as zf:
            for info in zf.infolist():
                if not info.is_dir() and info.filename.endswith(".a"):
                    template_member_hashes[info.filename] = hashlib.sha256(zf.read(info.filename)).hexdigest()

        editor_version: str | None = None
        if not skip_editor_exec:
            proc = subprocess.run([str(editor_dst), "--version"], capture_output=True, text=True, check=False, timeout=30)
            if proc.returncode == 0:
                editor_version = validate_editor_version_string(proc.stdout, proc.stderr, pin)

        manifest = {
            "schema_version": 1,
            "godot_version": pin.godot_version,
            "godot_status": pin.godot_status,
            "template_dir": pin.template_dir,
            "upstream_tag": pin.upstream_tag,
            "upstream_commit": pin.upstream_commit,
            "pinned_fork_base_commit": pin.pinned_fork_base_commit,
            "fork_commit": fork_commit,
            "checkout_dirty": is_dirty,
            "editor_version": editor_version,
            "minimum_tvos_version": pin.minimum_tvos_version,
            "editor_scons_args": list(pin.editor_scons_args),
            "template_builds": [
                {
                    "name": spec.name,
                    "library": spec.library,
                    "scons_args": list(spec.scons_args),
                }
                for spec in pin.template_builds
            ],
            "artifacts": {
                pin.editor_binary: editor_hash,
                pin.template_rel_path: zip_hash,
            },
            "template_archives": template_member_hashes,
            "host_tools": {
                "xcodebuild": _tool_version(["xcodebuild", "-version"]),
                "scons": _tool_version(["scons", "--version"]),
            },
        }
        (out_resolved / "toolchain-manifest.json").write_text(
            json.dumps(manifest, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )

    if skip_verify:
        return None
    report = verify_toolchain(
        out_resolved,
        pin,
        dist_dir=dist_dir,
        strict_playback_only=strict_playback_only,
        require_manifest=True,
        skip_editor_exec=skip_editor_exec,
        skip_binary_inspect=skip_binary_inspect,
        binary_inspector=binary_inspector,
    )
    if not report.ok:
        raise ToolchainError("Packed toolchain failed verification:\n- " + "\n- ".join(report.errors))
    return report


def _print_report(report: VerificationReport, as_json: bool) -> None:
    if as_json:
        print(json.dumps(report.to_dict(), indent=2))
        return
    status = "PASS" if report.ok else "FAIL"
    print(f"[{status}] tvOS toolchain verification: {report.toolchain_dir}")
    if report.editor_version:
        print(f"  Editor version: {report.editor_version}")
    for rel_path, digest in sorted(report.hashes.items()):
        print(f"  SHA-256 {rel_path}: {digest}")
    if report.zip_top_level_entries:
        print(f"  tvos.zip entries: {report.zip_entry_count} total, top-level={report.zip_top_level_entries}")
    for arch in report.archives:
        flags = []
        if arch.archs:
            flags.append(f"archs={','.join(arch.archs)}")
        if arch.has_gles3 is not None:
            flags.append(f"gles3={'yes' if arch.has_gles3 else 'NO'}")
        if arch.has_metal is not None:
            flags.append(f"metal={'yes' if arch.has_metal else 'no'}")
        if arch.has_accesskit is not None:
            flags.append(f"accesskit={'yes' if arch.has_accesskit else 'no'}")
        print(f"  Archive {arch.member_path} ({arch.size_bytes} B, sha256={arch.sha256[:12]}...): {', '.join(flags)}")
    if report.dist_parity_checked:
        print(f"  Repo template parity: {report.dist_parity_checked} non-xcframework files matched")
    print(f"  Manifest present: {'yes' if report.manifest_present else 'no'}")
    for warning in report.warnings:
        print(f"  WARNING: {warning}")
    for error in report.errors:
        print(f"  ERROR: {error}")


def _cmd_plan(args: argparse.Namespace, pin: ToolchainPin) -> int:
    repo_root = args.repo_root.resolve()
    plan = build_plan_dict(
        repo_root,
        pin,
        jobs=args.jobs,
        build_name=args.build_name,
        extra_scons_args=args.extra_scons_arg,
        skip_editor=args.skip_editor,
        skip_templates=args.skip_templates,
    )
    if not args.skip_git_check:
        plan["repo_state"] = check_repo_state(
            repo_root,
            pin,
            allow_dirty=args.allow_dirty,
            expected_commit=args.expected_commit,
        )
    if args.json:
        print(json.dumps(plan, indent=2))
    else:
        print(f"Godot tvOS reproducible build plan ({pin.godot_version}.{pin.godot_status})")
        print(f"  Upstream tag/commit: {pin.upstream_tag} @ {pin.upstream_commit}")
        print(f"  Fork base commit:    {pin.pinned_fork_base_commit}")
        if "repo_state" in plan:
            print(f"  Checkout HEAD:       {plan['repo_state']['head_commit']} (dirty={plan['repo_state']['is_dirty']})")
        print(f"  Environment:         {plan['env']}")
        for step in plan["scons_steps"]:
            print(f"  [{step['name']}] {' '.join(step['command'])} -> {step['output']}")
        print(f"  tvos.zip entries:    {', '.join(plan['tvos_zip_top_level_entries'])}")
    return 0


def _cmd_build(args: argparse.Namespace, pin: ToolchainPin) -> int:
    repo_root = args.repo_root.resolve()
    check_repo_state(
        repo_root,
        pin,
        allow_dirty=args.allow_dirty,
        expected_commit=args.expected_commit,
    )
    plan = build_plan_dict(
        repo_root,
        pin,
        jobs=args.jobs,
        build_name=args.build_name,
        extra_scons_args=args.extra_scons_arg,
        skip_editor=args.skip_editor,
        skip_templates=args.skip_templates,
    )
    env = build_scons_env(pin, build_name=args.build_name)
    for step in plan["scons_steps"]:
        print(f"==> [{step['name']}] {' '.join(step['command'])}")
        if not args.dry_run:
            subprocess.run(step["command"], cwd=repo_root, env=env, check=True)
    if args.output:
        if args.dry_run:
            print(f"==> [pack] dry-run target: {args.output}")
        else:
            report = pack_toolchain(
                repo_root=repo_root,
                pin=pin,
                bin_dir=repo_root / "bin",
                dist_dir=repo_root / "misc" / "dist" / "apple_embedded_xcode",
                output_dir=args.output,
                allow_in_repo=args.allow_in_repo,
                force=args.force,
                strict_playback_only=args.strict_playback_only,
            )
            if report is not None:
                _print_report(report, as_json=False)
    return 0


def _cmd_pack(args: argparse.Namespace, pin: ToolchainPin) -> int:
    repo_root = args.repo_root.resolve()
    bin_dir = (args.bin_dir or (repo_root / "bin")).resolve()
    dist_dir = (args.dist_dir or (repo_root / "misc" / "dist" / "apple_embedded_xcode")).resolve()
    report = pack_toolchain(
        repo_root=repo_root,
        pin=pin,
        bin_dir=bin_dir,
        dist_dir=dist_dir,
        output_dir=args.output,
        allow_in_repo=args.allow_in_repo,
        force=args.force,
        skip_verify=args.skip_verify,
        strict_playback_only=args.strict_playback_only,
    )
    if report is not None:
        _print_report(report, as_json=args.json)
    return 0


def _cmd_verify(args: argparse.Namespace, pin: ToolchainPin) -> int:
    dist_dir: Path | None = None
    if not args.skip_dist_parity:
        dist_dir = (args.dist_dir or DEFAULT_DIST_DIR).resolve()
    report = verify_toolchain(
        args.toolchain_dir,
        pin,
        expected_commit=args.expected_commit,
        dist_dir=dist_dir,
        strict_playback_only=args.strict_playback_only,
        require_manifest=args.require_manifest,
        skip_editor_exec=args.skip_editor_exec,
        skip_binary_inspect=args.skip_binary_inspect,
    )
    _print_report(report, as_json=args.json)
    return 0 if report.ok else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pin", type=Path, default=DEFAULT_PIN_PATH, help="Path to toolchain_pin.json")
    parser.add_argument("--repo-root", type=Path, default=REPO_ROOT, help="Path to godot-tvos repository root")
    sub = parser.add_subparsers(dest="command", required=True)

    p_plan = sub.add_parser("plan", help="Validate pin/checkout and print exact build commands")
    p_plan.add_argument("--jobs", "-j", type=int, default=None)
    p_plan.add_argument("--build-name", default=None)
    p_plan.add_argument("--extra-scons-arg", action="append", default=[])
    p_plan.add_argument("--skip-editor", action="store_true")
    p_plan.add_argument("--skip-templates", action="store_true")
    p_plan.add_argument("--skip-git-check", action="store_true")
    p_plan.add_argument("--allow-dirty", action="store_true")
    p_plan.add_argument("--expected-commit", default=None)
    p_plan.add_argument("--json", action="store_true")

    p_build = sub.add_parser("build", help="Run pinned SCons builds for macOS editor and 4 tvOS templates")
    p_build.add_argument("--jobs", "-j", type=int, default=None)
    p_build.add_argument("--build-name", default=None)
    p_build.add_argument("--extra-scons-arg", action="append", default=[])
    p_build.add_argument("--skip-editor", action="store_true")
    p_build.add_argument("--skip-templates", action="store_true")
    p_build.add_argument("--allow-dirty", action="store_true")
    p_build.add_argument("--expected-commit", default=None)
    p_build.add_argument("--output", type=Path, default=None, help="Optional toolchain directory to pack after building")
    p_build.add_argument("--allow-in-repo", action="store_true")
    p_build.add_argument("--force", action="store_true")
    p_build.add_argument("--strict-playback-only", action="store_true")
    p_build.add_argument("--dry-run", action="store_true")

    p_pack = sub.add_parser("pack", help="Deterministically pack tvos.zip, SHA256SUMS, and manifest into a toolchain dir")
    p_pack.add_argument("--output", type=Path, required=True, help="External destination toolchain directory")
    p_pack.add_argument("--bin-dir", type=Path, default=None, help="Directory with built editor and .a libraries")
    p_pack.add_argument("--dist-dir", type=Path, default=None, help="Path to misc/dist/apple_embedded_xcode")
    p_pack.add_argument("--allow-in-repo", action="store_true")
    p_pack.add_argument("--force", action="store_true")
    p_pack.add_argument("--skip-verify", action="store_true")
    p_pack.add_argument("--strict-playback-only", action="store_true")
    p_pack.add_argument("--json", action="store_true")

    p_verify = sub.add_parser("verify", help="Verify an existing built tvOS toolchain directory")
    p_verify.add_argument("toolchain_dir", type=Path, help="Path to toolchain directory to verify")
    p_verify.add_argument("--expected-commit", default=None, help="Expected Git commit SHA prefix")
    p_verify.add_argument("--dist-dir", type=Path, default=None, help="Reference misc/dist/apple_embedded_xcode dir")
    p_verify.add_argument("--skip-dist-parity", action="store_true")
    p_verify.add_argument("--strict-playback-only", action="store_true", help="Fail if recording/motion symbols appear")
    p_verify.add_argument("--require-manifest", action="store_true", help="Require toolchain-manifest.json")
    p_verify.add_argument("--skip-editor-exec", action="store_true")
    p_verify.add_argument("--skip-binary-inspect", action="store_true")
    p_verify.add_argument("--json", action="store_true")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        pin = load_pin(args.pin)
        if args.command == "plan":
            return _cmd_plan(args, pin)
        if args.command == "build":
            return _cmd_build(args, pin)
        if args.command == "pack":
            return _cmd_pack(args, pin)
        if args.command == "verify":
            return _cmd_verify(args, pin)
        parser.error(f"Unknown command: {args.command}")
    except ToolchainError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
