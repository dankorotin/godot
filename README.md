# Godot for Apple TV

The `tvos-port` branch tracks **Godot 4.8 stable** at
[`6b1d9928da`](https://github.com/godotengine/godot/tree/6b1d9928daae3867beddb1110a99468b4b09cf34).
It builds on the [community tvOS port](https://github.com/sanarena/godot/tree/f5c231a4ff3a3e80a65bdf868747467f11feb242)
from [#123885](https://github.com/godotengine/godot/pull/123885).
This is an experimental downstream platform targeting arm64 Apple TV devices
and simulators running tvOS 26 or later. The [platform notes](platform/tvos/README.md)
record the original port's results. Recheck them for each release.

## 0. Prerequisites

- An Apple Silicon Mac with the tvOS SDK, SCons and the standard
  [Godot build dependencies](https://docs.godotengine.org/en/4.8/engine_details/development/compiling/compiling_for_ios.html).
- Clone with `git clone -b tvos-port https://github.com/dankorotin/godot.git`.
  Run the commands below from the root of a clean checkout.
- The pinned release metadata and required flags live in
  [`platform/tvos/tools/toolchain_pin.json`](platform/tvos/tools/toolchain_pin.json).
  The helper script [`platform/tvos/tools/tvos_toolchain.py`](platform/tvos/tools/tvos_toolchain.py)
  sets `GODOT_VERSION_STATUS=stable` and `ZERO_AR_DATE=1` explicitly, builds
  the editor and all four `opengl3=yes` arm64 template libraries from the same
  clean commit, packs a deterministic `tvos.zip`, writes `SHA256SUMS` and
  `toolchain-manifest.json`, and verifies the resulting isolated toolchain
  directory.

## 0a. Reproducible build, pack, and verify (recommended)

Inspect the pinned build plan and verify the checkout is clean and based on
the pinned Godot `4.8-stable` commit:

```sh
python3 platform/tvos/tools/tvos_toolchain.py plan
```

Build the macOS arm64 editor and all four tvOS arm64 templates (`debug`/`release`
for device and simulator with `opengl3=yes`), then pack and verify an isolated
toolchain directory outside the repository:

```sh
python3 platform/tvos/tools/tvos_toolchain.py build \
  --output /path/to/godot-tvos.toolchain/4.8-stable-<commit>
```

If `bin/` already contains the five compiled binaries, pack and verify directly:

```sh
python3 platform/tvos/tools/tvos_toolchain.py pack \
  --output /path/to/godot-tvos.toolchain/4.8-stable-<commit>
```

To verify any existing built toolchain directory (checksums, `_sc_` marker,
editor `--version` stable channel, exact 6-entry `tvos.zip` layout, both
XCFramework slices, `arm64` + `GLES3` symbols, repo template parity, and
`toolchain-manifest.json` when present):

```sh
python3 platform/tvos/tools/tvos_toolchain.py verify \
  /path/to/godot-tvos.toolchain/4.8-stable-<commit>
```

Pass `--require-manifest` to enforce `toolchain-manifest.json`, `--json` for
machine-readable output, and `--strict-playback-only` to fail if audio
recording or motion symbols (`AVAudioApplication`, `recordPermission`,
`AVAudioSessionCategoryPlayAndRecord`, `CMMotionManager`) appear in any
template archive. Run the tooling unit tests with:

```sh
python3 -m unittest discover -s platform/tvos/tools -p 'test_*.py' -v
```

Steps 1–4 below document the manual commands wrapped by `tvos_toolchain.py`.

## 1. Build the editor (has the tvOS exporter built in)

```
scons platform=macos arch=arm64
# -> bin/godot.macos.editor.arm64
```

## 2. Build the four tvOS template libraries

`opengl3=yes` is mandatory — without it the Compatibility renderer is
missing. Build both variants for each destination. The inherited tvOS
workflow builds release libraries with default renderer flags. It does
not exercise Compatibility, so check these builds separately.

```
scons platform=tvos target=template_debug arch=arm64 opengl3=yes
scons platform=tvos target=template_release arch=arm64 opengl3=yes
scons platform=tvos target=template_debug arch=arm64 simulator=yes opengl3=yes
scons platform=tvos target=template_release arch=arm64 simulator=yes opengl3=yes
# -> bin/libgodot.tvos.template_{debug,release}.arm64{,.simulator}.a
```

## 3. Pack the export template (`tvos.zip`)

Bundle device + simulator libs into xcframeworks:

```
xcodebuild -create-xcframework \
  -library bin/libgodot.tvos.template_debug.arm64.a \
  -library bin/libgodot.tvos.template_debug.arm64.simulator.a \
  -output libgodot.tvos.debug.xcframework
xcodebuild -create-xcframework \
  -library bin/libgodot.tvos.template_release.arm64.a \
  -library bin/libgodot.tvos.template_release.arm64.simulator.a \
  -output libgodot.tvos.release.xcframework
```

Stage a folder with exactly these six entries — the first four copied from
`misc/dist/apple_embedded_xcode/`, the last two fresh from above:

```
godot_apple_embedded/  godot_apple_embedded.xcodeproj/  data.pck
PrivacyInfo.xcprivacy  libgodot.tvos.debug.xcframework/
libgodot.tvos.release.xcframework/
```

then `zip -r tvos.zip <those six>` from inside the staging folder.

## 4. Install the template in an isolated editor

Use a separate, writable editor directory for this build. For the
command-line binary above, enable self-contained mode before first launch.

```sh
touch bin/_sc_
templates="bin/editor_data/export_templates/4.8.stable"
mkdir -p "$templates"
cp -i tvos.zip "$templates/tvos.zip"
```

Use the zip itself. Refresh it after every template rebuild. Keep the
editor and these templates together, away from other installations.

## 5. Set up a game project

- Use Compatibility (`gl_compatibility`) for simulator testing. Check the
  mobile override as well as `rendering/renderer/rendering_method`.
  Forward+ and Mobile require suitable Apple4 or newer hardware.
- Add a **tvOS** export preset. Set the bundle identifier, team and
  minimum tvOS version (26.0). Enable **Export Project Only**
  (`application/export_project_only=true`) for the Xcode project below.

## 6. Export an Xcode project

```sh
bin/godot.macos.editor.arm64 --headless --path /path/to/game \
  --export-debug "tvOS" /path/to/Game.xcodeproj
```

For a release export use `--export-release`. If the template is missing,
check the zip and its version directory in step 4.

## 7. Run on the tvOS simulator

Use a prepared, running Apple TV simulator. Set `TV_UDID` to its identifier.
Build the generated project for that destination and use the same identifier
for installation and launch.

```sh
xcodebuild -project Game.xcodeproj -scheme Game -sdk appletvsimulator \
  -destination "platform=tvOS Simulator,id=$TV_UDID" build
xcrun simctl install "$TV_UDID" /path/to/Game.app
xcrun simctl launch "$TV_UDID" "$BUNDLE_ID"
```

Use the exported app's bundle identifier for `BUNDLE_ID`. Verify that
the Compatibility renderer draws the first frame. The current Metal path
creates fences in Barriers mode and sets up the allocator before checking
the GPU family. The simulator behavior of that sequence is unverified.

## 8. Run on a real Apple TV

1. Configure the team and provisioning for the Apple TV. For a project-only
   export, build and install the app from Xcode with the Apple TV selected.
   To export an IPA instead, disable **Export Project Only**, export again
   and install the signed package using Apple Configurator.
2. **Launch by hand on the TV.** `devicectl device process launch` reports
   success/exit-0 but does not foreground the app — exit 0 there is not
   evidence of anything.
3. Observe via `devicectl device capture screenshot --device <udid>
   --destination shot.png` (4K PNG, downscale with `sips` before viewing).
   `idevice*` tools cannot see network-paired Apple TVs; devicectl only.

## 9. Iterate loop (engine change → retest)

Set `EXPECTED_SYMBOL` to a string unique to the change. After any engine change, rebuild the affected lib(s) (step 2) →
re-create the xcframework(s) → re-zip → re-copy `tvos.zip` (steps 3–4) →
re-export → rebuild the app. Then **prove the fix is in the binary before
testing**, an `Ld` line alone does not:

```
strings /path/to/Game.app/Game | grep -F "$EXPECTED_SYMBOL"
```

## 9a. Updating the engine version

Track stable releases only. Update this branch when adopting a new stable
engine version. Keep the previous tip for rollback and use validated builds
for releases.

1. Record `git status -sb` and `git rev-parse HEAD`. Start with a clean,
   isolated checkout of the port. Set `RELEASE` to the exact stable tag.
2. Fetch the tag from the official source. Compare the resolved commit to
   the selected release, then inspect the divergence and preview the merge.

   ```sh
   git fetch --no-tags https://github.com/godotengine/godot.git "refs/tags/$RELEASE"
   UPSTREAM_SHA=$(git rev-parse 'FETCH_HEAD^{commit}')
   git rev-list --left-right --count "$UPSTREAM_SHA"...HEAD
   git merge-tree --write-tree HEAD "$UPSTREAM_SHA"
   ```

3. Merge the verified commit with `git merge --no-ff "$UPSTREAM_SHA"`.
   Keep the published history intact. Review changes from both parents,
   including automatic merges. Check these platform assumptions in particular.

   - Keep tvOS guards around touch arrays, touch initialization and motion
     APIs in `drivers/apple_embedded/godot_view_apple_embedded.mm`.
     Check the controller for unavailable orientation APIs.
   - Keep the tvOS allocator settings in `drivers/sdl/SDL_build_config_private.h`.
     tvOS forbids `sbrk`.
   - In `drivers/metal/rendering_device_driver_metal.cpp`, check
     `TARGET_OS_TV` before `TARGET_OS_IPHONE`. Both can be true on tvOS.
   - Check layer ownership and simulator symbols in
     `drivers/metal/rendering_context_driver_metal.cpp`. Preserve the simulator
     guards in `drivers/metal/metal_allocator.cpp` that keep non-private
     buffers and textures out of placement heaps.

   Stage only resolved files and verify that
   `git diff --name-only --diff-filter=U` is empty before committing.

4. Update `platform/tvos/tools/toolchain_pin.json` (`godot_version`,
   `godot_major`/`minor`/`patch`, `template_dir`, `upstream_tag`,
   `upstream_commit`, and `pinned_fork_base_commit`) along with the release
   link and template version in this guide. Run
   `python3 -m unittest discover -s platform/tvos/tools -p 'test_*.py' -v`,
   then rebuild, pack, and verify an isolated toolchain directory outside the
   repository with `platform/tvos/tools/tvos_toolchain.py build --output <dir>`.
5. Verify the packed toolchain directory with
   `python3 platform/tvos/tools/tvos_toolchain.py verify --require-manifest <dir>`
   (and `--strict-playback-only` for playback-only release builds). Confirm
   `<dir>/godot.macos.editor.arm64 --version` reports the expected stable
   channel and that the template folder matches `GODOT_VERSION_FULL_CONFIG`
   (for example, `4.8.stable`), excluding the build label and commit hash.
   Note that static archives are not byte-for-byte identical across different
   Xcode/SDK toolchains; pin the verified `SHA256SUMS` and
   `toolchain-manifest.json` per toolchain build.
6. Export a test project. Verify the expected changes in the resulting
   binary as in step 9. Check startup, drawing, input and resume on a
   simulator and an Apple TV with a remote and controller.

## 10. Input + platform facts your game code needs

| Siri Remote | Godot event |
|---|---|
| Clickpad edge / D-pad | `KEY_UP/DOWN/LEFT/RIGHT` (plain `ui_*` nav just works) |
| Click (Select) | `KEY_ENTER` (`ui_accept`) |
| Play/Pause | `KEY_MEDIAPLAY` (use for in-game pause) |
| Menu | `KEY_MENU` down/up + go-back request (see below) |
| Touch drag | Left stick on the remote's own device (`-3`) |

- Menu with `quit_on_go_back` on (default): press returns to the system
  (Menu-to-Home flow preserved). With it off: `KEY_MENU` down, `KEY_MENU`
  up, then `NOTIFICATION_WM_GO_BACK_REQUEST` — taps and holds tell apart.
- `SceneTree.quit()` is a warned no-op (Apple forbids it); first scene
  should be a menu, games leave via the Menu flow, never `quit()`.
- `user://` maps to purgeable `Library/Caches`. Plan for cache loss.
- No touchscreen, clipboard, orientation changes, `OS.execute`
  (`ERR_UNAVAILABLE`), camera/mic/photo-library/Files. MFi pads work via
  the standard joypad API.

## 11. Platform support

See the [community port's feature matrix](platform/tvos/README.md).
Treat its hardware and simulator results as historical observations.
Repeat the relevant checks when adopting a new engine version.

---
*End of `tvos-port` fork notes. Upstream README follows unchanged.*
---

# Godot Engine

<p align="center">
  <a href="https://godotengine.org">
    <img src="misc/logo/logo_outlined.svg" width="400" alt="Godot Engine logo">
  </a>
</p>

## 2D and 3D cross-platform game engine

**[Godot Engine](https://godotengine.org) is a feature-packed, cross-platform
game engine to create 2D and 3D games from a unified interface.** It provides a
comprehensive set of [common tools](https://godotengine.org/features), so that
users can focus on making games without having to reinvent the wheel. Games can
be exported with one click to a number of platforms, including the major desktop
platforms (Linux, macOS, Windows), mobile platforms (Android, iOS), as well as
Web-based platforms and [consoles](https://godotengine.org/consoles).

## Free, open source and community-driven

Godot is completely free and open source under the very permissive [MIT license](https://godotengine.org/license).
No strings attached, no royalties, nothing. The users' games are theirs, down
to the last line of engine code. Godot's development is fully independent and
community-driven, empowering users to help shape their engine to match their
expectations. It is supported by the [Godot Foundation](https://godot.foundation/)
not-for-profit.

Before being open sourced in [February 2014](https://github.com/godotengine/godot/commit/0b806ee0fc9097fa7bda7ac0109191c9c5e0a1ac),
Godot had been developed by [Juan Linietsky](https://github.com/reduz) and
[Ariel Manzur](https://github.com/punto-) for several years as an in-house
engine, used to publish several work-for-hire titles.

![Screenshot of a 3D scene in the Godot Engine editor](https://raw.githubusercontent.com/godotengine/godot-design/master/screenshots/editor_tps_demo_1920x1080.jpg)

## Getting the engine

### Binary downloads

Official binaries for the Godot editor and the export templates can be found
[on the Godot website](https://godotengine.org/download).

### Compiling from source

[See the official docs](https://docs.godotengine.org/en/latest/engine_details/development/compiling)
for compilation instructions for every supported platform.

## Community and contributing

Godot is not only an engine but an ever-growing community of users and engine
developers. The main community channels are listed [on the homepage](https://godotengine.org/community).

The best way to get in touch with the core engine developers is to join the
[Godot Contributors Chat](https://chat.godotengine.org).

To get started contributing to the project, see the [contributing guide](CONTRIBUTING.md).
This document also includes guidelines for reporting bugs.

## Documentation and demos

The official documentation is hosted on [Read the Docs](https://docs.godotengine.org).
It is maintained by the Godot community in its own [GitHub repository](https://github.com/godotengine/godot-docs).

The [class reference](https://docs.godotengine.org/en/latest/classes/)
is also accessible from the Godot editor.

We also maintain official demos in their own [GitHub repository](https://github.com/godotengine/godot-demo-projects)
as well as the [Asset Store](https://store.godotengine.org/).

There are also a number of other
[learning resources](https://docs.godotengine.org/en/latest/community/tutorials.html)
provided by the community, such as text and video tutorials, demos, etc.
Consult the [community channels](https://godotengine.org/community)
for more information.

[![Code Triagers Badge](https://www.codetriage.com/godotengine/godot/badges/users.svg)](https://www.codetriage.com/godotengine/godot)
[![Translate on Weblate](https://hosted.weblate.org/widgets/godot-engine/-/godot/svg-badge.svg)](https://hosted.weblate.org/engage/godot-engine/?utm_source=widget)
