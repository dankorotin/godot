#!/usr/bin/env python3
"""Unit tests for platform/tvos/tools/tvos_toolchain.py."""

from __future__ import annotations

import contextlib
import io
import json
import os
import plistlib
import shutil
import stat
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import tvos_toolchain as tt  # noqa: E402


def _write_fake_xcframework(device_lib: Path, sim_lib: Path, out_fw: Path, *, reverse_order: bool = False) -> None:
    device_dir = out_fw / "tvos-arm64"
    sim_dir = out_fw / "tvos-arm64-simulator"
    device_dir.mkdir(parents=True, exist_ok=True)
    sim_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(device_lib, device_dir / device_lib.name)
    shutil.copy2(sim_lib, sim_dir / sim_lib.name)
    slices = [
        {
            "BinaryPath": device_lib.name,
            "LibraryIdentifier": "tvos-arm64",
            "LibraryPath": device_lib.name,
            "SupportedArchitectures": ["arm64"],
            "SupportedPlatform": "tvos",
        },
        {
            "BinaryPath": sim_lib.name,
            "LibraryIdentifier": "tvos-arm64-simulator",
            "LibraryPath": sim_lib.name,
            "SupportedArchitectures": ["arm64"],
            "SupportedPlatform": "tvos",
            "SupportedPlatformVariant": "simulator",
        },
    ]
    if reverse_order:
        slices.reverse()
    plist_data = {
        "AvailableLibraries": slices,
        "CFBundlePackageType": "XFWK",
        "XCFrameworkFormatVersion": "1.0",
    }
    (out_fw / "Info.plist").write_bytes(plistlib.dumps(plist_data, fmt=plistlib.FMT_XML))


def _create_fake_dist_dir(dist_dir: Path) -> None:
    (dist_dir / "godot_apple_embedded").mkdir(parents=True, exist_ok=True)
    (dist_dir / "godot_apple_embedded" / "godot_apple_embedded-Info.plist").write_text("<plist/>", encoding="utf-8")
    (dist_dir / "godot_apple_embedded" / "Launch Screen.storyboard").write_text("<document/>", encoding="utf-8")
    (dist_dir / "godot_apple_embedded" / "dylibs").mkdir(parents=True, exist_ok=True)
    (dist_dir / "godot_apple_embedded" / "dylibs" / "empty").write_bytes(b"")
    (dist_dir / "godot_apple_embedded.xcodeproj").mkdir(parents=True, exist_ok=True)
    (dist_dir / "godot_apple_embedded.xcodeproj" / "project.pbxproj").write_text("// pbxproj\n", encoding="utf-8")
    (dist_dir / "data.pck").write_bytes(b"")
    (dist_dir / "PrivacyInfo.xcprivacy").write_text("<plist/>", encoding="utf-8")


def _create_fake_bin_dir(
    bin_dir: Path, pin: tt.ToolchainPin, version_output: str = "4.8.stable.custom_build.85ec208d3"
) -> None:
    bin_dir.mkdir(parents=True, exist_ok=True)
    editor = bin_dir / pin.editor_binary
    editor.write_text(f"#!/bin/sh\necho '{version_output}'\n", encoding="utf-8")
    editor.chmod(editor.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    for spec in pin.template_builds:
        (bin_dir / spec.library).write_bytes(f"fake-archive-{spec.name}".encode())


def _clean_binary_inspector(_archive: Path) -> tuple[list[str], bool, bool, bool, list[str]]:
    return (["arm64"], True, True, False, [])


class TestPinAndVersion(unittest.TestCase):
    def setUp(self) -> None:
        self.pin = tt.load_pin(tt.DEFAULT_PIN_PATH)

    def test_load_repo_pin_matches_repo_version_py(self) -> None:
        data = tt.validate_repo_version(tt.REPO_ROOT, self.pin)
        self.assertEqual(data["major"], 4)
        self.assertEqual(data["minor"], 8)
        self.assertEqual(data["patch"], 0)
        self.assertEqual(data["status"], "stable")
        self.assertEqual(self.pin.upstream_commit, "6b1d9928daae3867beddb1110a99468b4b09cf34")
        self.assertEqual(self.pin.template_dir, "4.8.stable")
        self.assertEqual(len(self.pin.template_builds), 4)
        for spec in self.pin.template_builds:
            self.assertIn("opengl3=yes", spec.scons_args)

    def test_load_pin_rejects_non_stable_and_missing_opengl3(self) -> None:
        raw = json.loads(tt.DEFAULT_PIN_PATH.read_text(encoding="utf-8"))
        with tempfile.TemporaryDirectory() as tmp:
            bad_status = Path(tmp) / "pin_dev.json"
            raw_dev = dict(raw, godot_status="dev", template_dir="4.8.dev")
            bad_status.write_text(json.dumps(raw_dev), encoding="utf-8")
            with self.assertRaises(tt.ToolchainError):
                tt.load_pin(bad_status)

            bad_gl = Path(tmp) / "pin_nogl.json"
            builds = [dict(b) for b in raw["template_builds"]]
            builds[0]["scons_args"] = [a for a in builds[0]["scons_args"] if a != "opengl3=yes"]
            bad_gl.write_text(json.dumps(dict(raw, template_builds=builds)), encoding="utf-8")
            with self.assertRaises(tt.ToolchainError):
                tt.load_pin(bad_gl)

    def test_validate_editor_version_string_states(self) -> None:
        self.assertEqual(
            tt.validate_editor_version_string("4.8.stable.custom_build\n", "", self.pin),
            "4.8.stable.custom_build",
        )
        self.assertEqual(
            tt.validate_editor_version_string(
                "  4.8.stable.custom_build.3f1b5715f \n", "", self.pin, expected_commit="3f1b5715fc"
            ),
            "4.8.stable.custom_build.3f1b5715f",
        )
        for bad_stdout, bad_stderr, expected_commit in [
            ("4.8.dev.custom_build\n", "", None),
            ("4.8.stable.rc1\n", "", None),
            ("4.8.stable.\n", "", None),
            ("4.8.stable.custom..build\n", "", None),
            ("4.8.stable.custom build\n", "", None),
            ("4.8.stable.custom_build\nextra\n", "", None),
            ("4.8.stable.custom_build\n", "warning: stderr noise\n", None),
            ("4.8.stable.custom_build.deadbeef0\n", "", "3f1b5715fc"),
        ]:
            with self.assertRaises(
                tt.ToolchainError, msg=f"Should reject {(bad_stdout, bad_stderr, expected_commit)!r}"
            ):
                tt.validate_editor_version_string(bad_stdout, bad_stderr, self.pin, expected_commit=expected_commit)

    def test_build_plan_and_env(self) -> None:
        plan = tt.build_plan_dict(tt.REPO_ROOT, self.pin, jobs=8, build_name="tvos_release")
        self.assertEqual(plan["env"]["GODOT_VERSION_STATUS"], "stable")
        self.assertEqual(plan["env"]["ZERO_AR_DATE"], "1")
        self.assertEqual(plan["env"]["BUILD_NAME"], "tvos_release")
        self.assertEqual(len(plan["scons_steps"]), 5)
        self.assertIn("-j8", plan["scons_steps"][0]["command"])
        for step in plan["scons_steps"][1:]:
            self.assertIn("opengl3=yes", step["command"])


class TestChecksums(unittest.TestCase):
    def test_roundtrip_and_rejections(self) -> None:
        h1 = "a" * 64
        h2 = "0123456789abcdef" * 4
        text = tt.format_sha256sums([
            ("godot.macos.editor.arm64", h1),
            ("editor_data/export_templates/4.8.stable/tvos.zip", h2),
        ])
        parsed = tt.parse_sha256sums(text)
        self.assertEqual(parsed["godot.macos.editor.arm64"], h1)
        self.assertEqual(parsed["editor_data/export_templates/4.8.stable/tvos.zip"], h2)

        for bad in [
            "",
            "not-a-hash  file.txt\n",
            f"{h1} /abs/path\n",
            f"{h1}  ../escape\n",
            f"{h1}  dup\n{h2}  dup\n",
        ]:
            with self.assertRaises(tt.ToolchainError):
                tt.parse_sha256sums(bad)


class TestPackAndVerify(unittest.TestCase):
    def setUp(self) -> None:
        self.pin = tt.load_pin(tt.DEFAULT_PIN_PATH)
        self.tmp_obj = tempfile.TemporaryDirectory(prefix="tvos-test-")
        self.root = Path(self.tmp_obj.name)
        self.fake_repo = self.root / "repo"
        self.fake_repo.mkdir()
        self.dist_dir = self.fake_repo / "misc" / "dist" / "apple_embedded_xcode"
        _create_fake_dist_dir(self.dist_dir)
        self.bin_dir = self.fake_repo / "bin"
        _create_fake_bin_dir(self.bin_dir, self.pin)

    def tearDown(self) -> None:
        self.tmp_obj.cleanup()

    def test_pack_is_deterministic_across_mtimes_and_slice_order(self) -> None:
        # Place junk files in dist_dir to ensure they are stripped.
        (self.dist_dir / "godot_apple_embedded" / ".DS_Store").write_bytes(b"junk")
        (self.dist_dir / "godot_apple_embedded" / "._Info.plist").write_bytes(b"junk")

        out1 = self.root / "out1"
        report1 = tt.pack_toolchain(
            repo_root=self.fake_repo,
            pin=self.pin,
            bin_dir=self.bin_dir,
            dist_dir=self.dist_dir,
            output_dir=out1,
            xcframework_builder=lambda d, s, f: _write_fake_xcframework(d, s, f, reverse_order=False),
            binary_inspector=_clean_binary_inspector,
        )
        assert report1 is not None
        self.assertTrue(report1.ok)
        self.assertTrue(report1.manifest_present)
        self.assertEqual(report1.dist_parity_checked, 6)

        # Mutate timestamps and reverse xcframework slice order from xcodebuild.
        os.utime(self.dist_dir / "PrivacyInfo.xcprivacy", (1700000000, 1700000000))
        out2 = self.root / "out2"
        report2 = tt.pack_toolchain(
            repo_root=self.fake_repo,
            pin=self.pin,
            bin_dir=self.bin_dir,
            dist_dir=self.dist_dir,
            output_dir=out2,
            xcframework_builder=lambda d, s, f: _write_fake_xcframework(d, s, f, reverse_order=True),
            binary_inspector=_clean_binary_inspector,
        )
        assert report2 is not None
        self.assertTrue(report2.ok)
        self.assertEqual(
            report1.hashes[self.pin.template_rel_path],
            report2.hashes[self.pin.template_rel_path],
            "Deterministic tvos.zip hash must not depend on mtimes or xcodebuild Info.plist slice ordering",
        )

    def test_pack_refuses_in_repo_and_nonempty_output(self) -> None:
        with self.assertRaises(tt.ToolchainError):
            tt.pack_toolchain(
                repo_root=self.fake_repo,
                pin=self.pin,
                bin_dir=self.bin_dir,
                dist_dir=self.dist_dir,
                output_dir=self.fake_repo / "out_inside",
                xcframework_builder=_write_fake_xcframework,
                binary_inspector=_clean_binary_inspector,
            )

        nonempty = self.root / "existing"
        nonempty.mkdir()
        (nonempty / "keep.txt").write_text("hi", encoding="utf-8")
        with self.assertRaises(tt.ToolchainError):
            tt.pack_toolchain(
                repo_root=self.fake_repo,
                pin=self.pin,
                bin_dir=self.bin_dir,
                dist_dir=self.dist_dir,
                output_dir=nonempty,
                xcframework_builder=_write_fake_xcframework,
                binary_inspector=_clean_binary_inspector,
            )

    def test_verify_detects_missing_marker_corrupt_checksum_and_manifest_drift(self) -> None:
        out = self.root / "packed"
        tt.pack_toolchain(
            repo_root=self.fake_repo,
            pin=self.pin,
            bin_dir=self.bin_dir,
            dist_dir=self.dist_dir,
            output_dir=out,
            xcframework_builder=_write_fake_xcframework,
            binary_inspector=_clean_binary_inspector,
        )

        # Missing _sc_
        (out / "_sc_").unlink()
        rep = tt.verify_toolchain(out, self.pin, dist_dir=self.dist_dir, binary_inspector=_clean_binary_inspector)
        self.assertFalse(rep.ok)
        self.assertTrue(any("_sc_" in e for e in rep.errors))
        (out / "_sc_").touch()

        # Corrupt SHA256SUMS
        sums_path = out / "SHA256SUMS"
        orig_sums = sums_path.read_text(encoding="utf-8")
        sums_path.write_text(orig_sums.replace(orig_sums[0], "f" if orig_sums[0] != "f" else "0", 1), encoding="utf-8")
        rep = tt.verify_toolchain(out, self.pin, dist_dir=self.dist_dir, binary_inspector=_clean_binary_inspector)
        self.assertFalse(rep.ok)
        self.assertTrue(any("SHA-256 mismatch" in e for e in rep.errors))
        sums_path.write_text(orig_sums, encoding="utf-8")

        # Tamper manifest template_archives
        manifest_path = out / "toolchain-manifest.json"
        orig_manifest = manifest_path.read_text(encoding="utf-8")
        manifest_data = json.loads(orig_manifest)
        manifest_data["template_archives"] = {}
        manifest_path.write_text(json.dumps(manifest_data), encoding="utf-8")
        rep = tt.verify_toolchain(out, self.pin, dist_dir=self.dist_dir, binary_inspector=_clean_binary_inspector)
        self.assertFalse(rep.ok)
        self.assertTrue(any("Manifest digest mismatch" in e for e in rep.errors))
        manifest_path.write_text(orig_manifest, encoding="utf-8")

    def test_verify_detects_missing_gles3_and_strict_playback_only_and_zip_anomalies(self) -> None:
        out = self.root / "packed_checks"
        tt.pack_toolchain(
            repo_root=self.fake_repo,
            pin=self.pin,
            bin_dir=self.bin_dir,
            dist_dir=self.dist_dir,
            output_dir=out,
            xcframework_builder=_write_fake_xcframework,
            binary_inspector=_clean_binary_inspector,
        )

        # Missing GLES3 symbol fails verify.
        rep_nogl = tt.verify_toolchain(
            out,
            self.pin,
            dist_dir=self.dist_dir,
            binary_inspector=lambda _p: (["arm64"], False, True, False, []),
        )
        self.assertFalse(rep_nogl.ok)
        self.assertTrue(any("missing GLES3" in e for e in rep_nogl.errors))

        # Privacy-sensitive symbol warns by default, fails under --strict-playback-only.
        def recording_inspector(_p):
            return (["arm64"], True, True, False, ["_OBJC_CLASS_$_AVAudioApplication"])

        rep_warn = tt.verify_toolchain(out, self.pin, dist_dir=self.dist_dir, binary_inspector=recording_inspector)
        self.assertTrue(rep_warn.ok)
        self.assertTrue(any("AVAudioApplication" in w for w in rep_warn.warnings))

        rep_strict = tt.verify_toolchain(
            out,
            self.pin,
            dist_dir=self.dist_dir,
            strict_playback_only=True,
            binary_inspector=recording_inspector,
        )
        self.assertFalse(rep_strict.ok)
        self.assertTrue(any("AVAudioApplication" in e for e in rep_strict.errors))

        # Extra top-level entry and stub /empty file in tvos.zip fail verify.
        zip_path = out / self.pin.template_rel_path
        with zipfile.ZipFile(zip_path, "a") as zf:
            zf.writestr("stray_file.txt", b"oops")
            zf.writestr("libgodot.tvos.debug.xcframework/tvos-arm64/empty", b"")
        # Update SHA256SUMS + manifest so zip structure checks run cleanly without being masked only by checksum.
        new_hash = tt.sha256_file(zip_path)
        ed_hash = tt.sha256_file(out / self.pin.editor_binary)
        (out / "SHA256SUMS").write_text(
            tt.format_sha256sums([(self.pin.editor_binary, ed_hash), (self.pin.template_rel_path, new_hash)]),
            encoding="utf-8",
        )
        rep_zip = tt.verify_toolchain(
            out,
            self.pin,
            dist_dir=self.dist_dir,
            skip_binary_inspect=True,
        )
        self.assertFalse(rep_zip.ok)
        self.assertTrue(any("top-level entries" in e for e in rep_zip.errors))
        self.assertTrue(any("placeholder stub files" in e for e in rep_zip.errors))

    def test_verify_detects_dist_template_drift(self) -> None:
        out = self.root / "packed_drift"
        tt.pack_toolchain(
            repo_root=self.fake_repo,
            pin=self.pin,
            bin_dir=self.bin_dir,
            dist_dir=self.dist_dir,
            output_dir=out,
            xcframework_builder=_write_fake_xcframework,
            binary_inspector=_clean_binary_inspector,
        )
        (self.dist_dir / "PrivacyInfo.xcprivacy").write_text("<plist>changed</plist>", encoding="utf-8")
        rep = tt.verify_toolchain(out, self.pin, dist_dir=self.dist_dir, binary_inspector=_clean_binary_inspector)
        self.assertFalse(rep.ok)
        self.assertTrue(any("Template file drift" in e for e in rep.errors))

    def test_xcframework_plist_rejects_bad_slices(self) -> None:
        base_device = {
            "BinaryPath": "libgodot.tvos.template_debug.arm64.a",
            "LibraryIdentifier": "tvos-arm64",
            "LibraryPath": "libgodot.tvos.template_debug.arm64.a",
            "SupportedArchitectures": ["arm64"],
            "SupportedPlatform": "tvos",
        }
        base_sim = {
            "BinaryPath": "libgodot.tvos.template_debug.arm64.simulator.a",
            "LibraryIdentifier": "tvos-arm64-simulator",
            "LibraryPath": "libgodot.tvos.template_debug.arm64.simulator.a",
            "SupportedArchitectures": ["arm64"],
            "SupportedPlatform": "tvos",
            "SupportedPlatformVariant": "simulator",
        }
        valid_zip_names = {
            "libgodot.tvos.debug.xcframework/tvos-arm64/libgodot.tvos.template_debug.arm64.a",
            "libgodot.tvos.debug.xcframework/tvos-arm64-simulator/libgodot.tvos.template_debug.arm64.simulator.a",
        }
        # Only one slice
        with self.assertRaises(tt.ToolchainError):
            tt._validate_xcframework_plist(
                plistlib.dumps({"AvailableLibraries": [base_device]}),
                "libgodot.tvos.debug.xcframework",
                valid_zip_names,
            )
        # Wrong platform (ios)
        with self.assertRaises(tt.ToolchainError):
            tt._validate_xcframework_plist(
                plistlib.dumps({"AvailableLibraries": [dict(base_device, SupportedPlatform="ios"), base_sim]}),
                "libgodot.tvos.debug.xcframework",
                valid_zip_names,
            )
        # Wrong architecture (x86_64)
        with self.assertRaises(tt.ToolchainError):
            tt._validate_xcframework_plist(
                plistlib.dumps({
                    "AvailableLibraries": [base_device, dict(base_sim, SupportedArchitectures=["x86_64"])]
                }),
                "libgodot.tvos.debug.xcframework",
                valid_zip_names,
            )
        # Missing binary member in zip
        with self.assertRaises(tt.ToolchainError):
            tt._validate_xcframework_plist(
                plistlib.dumps({"AvailableLibraries": [base_device, base_sim]}),
                "libgodot.tvos.debug.xcframework",
                {"libgodot.tvos.debug.xcframework/tvos-arm64/libgodot.tvos.template_debug.arm64.a"},
            )

    def test_cli_plan_and_verify_json(self) -> None:
        out = self.root / "packed_cli"
        tt.pack_toolchain(
            repo_root=self.fake_repo,
            pin=self.pin,
            bin_dir=self.bin_dir,
            dist_dir=self.dist_dir,
            output_dir=out,
            xcframework_builder=_write_fake_xcframework,
            binary_inspector=_clean_binary_inspector,
        )
        plan_buf = io.StringIO()
        with contextlib.redirect_stdout(plan_buf):
            rc_plan = tt.main(["plan", "--skip-git-check", "--json"])
        self.assertEqual(rc_plan, 0)
        plan_json = json.loads(plan_buf.getvalue())
        self.assertEqual(plan_json["upstream_commit"], self.pin.upstream_commit)
        self.assertEqual(len(plan_json["scons_steps"]), 5)

        verify_buf = io.StringIO()
        with contextlib.redirect_stdout(verify_buf):
            rc_verify = tt.main([
                "verify",
                str(out),
                "--dist-dir",
                str(self.dist_dir),
                "--require-manifest",
                "--skip-binary-inspect",
                "--json",
            ])
        self.assertEqual(rc_verify, 0)
        verify_json = json.loads(verify_buf.getvalue())
        self.assertTrue(verify_json["ok"])
        self.assertTrue(verify_json["manifest_present"])
        self.assertEqual(verify_json["dist_parity_checked"], 6)


if __name__ == "__main__":
    unittest.main()
