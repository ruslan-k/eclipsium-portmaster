# Eclipsium — Native ARM64 PortMaster Port

Native 64-bit ARM (`aarch64`) Linux PortMaster port of **Eclipsium** (Housefire Games / CRITICAL REFLEX, Steam AppID `2419670`, Unity `2022.3.20f1` URP `Forward+` Mono, FMOD Studio `2.03.06`) built on top of [`wild1walker/portmaster-unity`](https://github.com/wild1walker/portmaster-unity).

Targeted and QA-verified on:
- **Anbernic RG Vita PRO** (RK3576, Mali-G52 MC3, 1920×1080 60 Hz OLED, 8 GB RAM, ROCKNIX Wayland/Sway) — **FULL PASS**
- **TrimUI Smart Pro S** (Allwinner A523, Mali-G57 MC1, 1280×720 60 Hz KMSDRM, 1 GB RAM + 480 MB ZRAM, spruceOS 4.7.0) — **Menu & Cutscene 60 FPS; loads into 3D Act 1 (`265 MB` VRAM, 0 OOM) but ZRAM-bound in 3D** (requires **2 GB+ RAM** handhelds)

> **No game assets or proprietary engine binaries are included in this repository.**
> You must supply your own legitimately purchased PC copy of **Eclipsium**. The build script fetches the official Unity `2022.3.20f1` Android player directly from Unity's servers and converts all shaders, textures, cutscenes, viewmodel frames, compute shaders, and FMOD banks locally from your copy.

---

## Screenshots

| Title Menu (RG Vita PRO 1080p) | Operating Room Start (URP Forward+ UBO) |
| :---: | :---: |
| ![Title Menu](docs/screenshots/01_vita_title.jpg) | ![Operating Room Start](docs/screenshots/02_vita_hospital_start.jpg) |

| Operating Room Explore (1:1 PC Visual Parity) | Pause Menu (`LAST SAVED`) |
| :---: | :---: |
| ![Operating Room Explore](docs/screenshots/03_vita_hospital_explore.jpg) | ![Pause Menu](docs/screenshots/04_vita_pause_menu.jpg) |

---

## Highlights & Technical Notes

- **Native ARM64 Unity 2022.3.20f1 Mono Execution:** Runs natively on `aarch64` via `ua_host` + `libil2cpp_mono.so` + ARM64 `unity-2022.3-mbe` (`libmonobdwgc-2.0.so` with `tools/patches/thread-exit-2022.3.patch` Boehm GC thread-exit crash guard) and the official Unity `2022.3.20f1` Android ARM64 player (`--min-gles 3.1`, zero Box64/Wine overhead).
- **URP `Forward+` GLES 3.10 UBO Shader Pipeline (`tools/patches/urp-forward-plus.patch`):**
  - Eclipsium relies heavily on URP Light Layers (`_LIGHT_LAYERS`) and Additional Light Shadows (`_ADDITIONAL_LIGHT_SHADOWS`), which Unity keeps exclusively on `Forward+` shader variants.
  - Adds the `gl_urp_forward_plus` pass to `portmaster-unity`'s DXBC translator: wraps `URP_ZBinBuffer` (`URP_ZBins[1024]`) and `urp_TileBuffer` (`urp_Tiles[1024]`) into proper GLES 3.1 UBO blocks (`UNITY_BINDING(0)` / `UNITY_BINDING(1)`), shrinks desktop `[256]`/`[64]`/`[448]` light & reflection-probe arrays to mobile GLES3 limits (`32`), undoes baked D3D11 `_ScaleBiasRt` Y-flips, and indexes variant pairing in $O(N)$.
  - Preserves stock `Forward+` (`m_RenderingMode = 2`) and `DepthPrimingMode` for 1:1 PC visual parity with **0 `malioc:Mali-G52` errors across 226 shaders** (0 heavy / 0 stack spilling).
- **Runtime Optimizer & Dynamic Budgeting (`tools/EclipsiumVmStreamer/RuntimeOptimizer.cs` + `tools/EclipsiumPatcher`):**
  - Cuts Act 1 Hospital draw calls **4.36× (`4,319 → 990`, `-77.1%`)** and FBO switches **2.25× (`36 → 16`, `-55.6%`)**, lifting RG Vita PRO VM 3D gameplay FPS **3.1× (`4.3–4.6 → 12.5–15.0 FPS`)** with 100% 1:1 PC visual parity.
  - Strips redundant shadows/post-FX/depth/color from `OverlayCamera` & `OutPutCam`, auto-disables `OverlayCamera` via an $O(k)$ cached Layer-17 tracker when idle, and gates `PPRenderFeature.FogPass` on `cameraData.postProcessEnabled`.
  - Dynamically budgets shadows: disables 6-face `Point` cubemap shadows (keeping full `Forward+` point lighting), caps active `Spot` shadows to nearest 1 (`8.5m` / `9.5m` URP shadow distance), suppresses distant outdoor sun shadows indoors in Hospital, prunes sub-pixel `*_Decorations` shadow casters, and fixes `SG_ShadowCaster` → `ShadowsOnly`.
  - Lowers desktop Ultra defaults to mobile-friendly culling (`QualitySettings.lodBias = 0.65`, `TwoBones` skinning, `Time.maximumDeltaTime = 0.05s`, `DecalProjector ≤ 25m`, spherical Layer `29/30` decoration culling at `16m/28m`, indoor `farClipPlane` `3000m → 35m`), optimizes URP `Bloom` (`highQualityFiltering = false`, `≤ 3` iterations), and downscales `Portal` RTs (`960×540 → 320×180`).
- **On-Demand Viewmodel & Cutscene Streaming (`tools/pack_vm_frames.py`, `tools/pack_cutscenes.py`, `tools/EclipsiumVmStreamer`):**
  - Packs all **12,915** `320×180` ASTC 6×6 first-person hand animation frames out of `resources.assets` into a seekable `vmframes.pak` (`319.3 MiB`), dropping active viewmodel VRAM from `339 MiB` down to **`52 KiB`** (two reusable Left/Right hand textures).
  - Packs all **5** `R16G16B16A16` `Texture2DArray` cutscenes (`Intro`, `Axe`, `FireHand`, `Stigmata`, `Ending` — `5,207` frames, `2,288 MiB` raw) into a seekable ASTC 5×5 `cutscenes.pak` (`183.1 MiB`) and replaces each asset with a `16-byte` stub, dropping active cutscene VRAM to **`36 KiB`** (one persistent sRGB `ASTC_5x5` `Texture2D`) and trimming `183 MiB` from `eclipsium.apk` and Act 1's transitive load graph.
- **Desktop S3TC Cubemap Transcoding & Smart Texture Downscaling (`tools/compress_cubemaps.py`, `tools/convert.json`, `tools/translate_dxbc_compute.py`):**
  - Transcodes all **10** desktop DXT1/DXT5/RGB24 `Cubemap` assets (skipped by `pmu convert`) to `≤256px` hardware ASTC 6×6 with full mip chains — eliminating **`~234 MiB`** of software-decompressed RGBA8 Mali VRAM.
  - Downscales `≥512px` 3D world textures (`0.5×` ASTC 6×6, `keep_max: 320`) while preserving `1.0×` sharp ASTC 4×4 for UI, fonts, glyphs, LUTs, `320×180` hand frames, and `≤256px` PS1 art, and converts `1818×2048` readable `Cursor 06` (`28.4 MiB → <0.5 MiB`).
  - Translates all **20** D3D11 `cs_5_0` `ComputeShader` assets to native GLES 3.10 via `pmhlslcc`.
- **100% Open-Source FMOD Studio `2.03.06` (`0x92`) Audio (`tools/patches/fmod-203-v092.patch`):**
  - Converts all **40 FMOD banks** (`340 MiB`, 0 warnings) to `.uafm.{pak,json}` and plays them natively through `ua_host`'s open-source `fmplay` mixer with **0 dropouts** and zero proprietary FMOD `.so` libraries.
- **Exact Linear sRGB Swapchain (`tools/patches/srgb-present.patch`):**
  - Renders in Unity Linear color space (`m_ActiveColorSpace = 1`) with native `GL_SRGB8_ALPHA8` surfaces on Wayland (ROCKNIX) and automatic linear GBM + `GL_SRGB8_ALPHA8` offscreen FBO + IEC 61966-2-1 sRGB OETF pass on KMSDRM (spruceOS).
- **Single-Pass Managed Assembly Patcher (`tools/EclipsiumPatcher`):**
  - `DecalRendererFeature.GetTechnique` → `ScreenSpace` / `GBuffer` on GLES (fixes DBuffer spam).
  - `UniversalRenderPipelineAsset.CreatePipeline`: preserves `Forward+` + `DepthPrimingMode`, enables SRP Batcher, tightens shadows to 1-cascade hard shadows (`9.5m`, `512px` atlas), and bootstraps `RuntimeOptimizer` on `SceneController.OnEnable`.
  - Bypasses stale Windows Addressables CRCs (`AssetBundleRequestOptions.get_Crc -> 0u`), null-guards `Mouse.current`, hooks `GrabsiumViewmodel.Step` → `VmFrameStreamer` and `CutsceneController` / `CutsceneData` → `CutsceneStreamer`, silences offline Steam achievement spam, fixes `SceneController.OnSceneLoaded` `RemoveAt` ordering (`list.Reverse()`), and strips missing-shader `FilmPass`/`PrincessPass` from `PPRenderFeature`.

---

## Verified QA Metrics (`portmaster-bench`)

| Metric | RG Vita PRO (`rgvitapro-rocknix`) | TrimUI Smart Pro S (`tsps-spruce`) |
| :--- | :--- | :--- |
| **Verdict** | **PASS (playable)** | **2 GB+ RAM required in 3D Act 1** |
| **Display / Render** | `1280×720` → `1920×1080` Wayland | `640×360` → `1280×720` KMSDRM |
| **Static Lint** | **0 errors** (7 ARM64 ELFs, `glibc ≤ 2.30`) | **0 errors** (7 ARM64 ELFs, `glibc ≤ 2.30`) |
| **Shaders (`malioc`)** | Mali-G52: **226** checked, **0** errors | Mali-G57: **76+** checked, **0** errors |
| **Menu / Cutscene** | **61–75 FPS** (60 Hz cap on HW) | **59.7–60.5 FPS** (`0 MB` ZRAM) |
| **3D Hospital FPS** | **`12.5–15.0 FPS`** VM (**`3.1×`** vs v1.0)<br>**60 FPS** cap est. on RK3576 HW* | Reaches 3D Operating Room (`0` OOM)<br>ZRAM-bound (`480/480 MB` full) |
| **Draws / FBOs** | **`990`** draws (`-77%`), **`16`** FBOs (`-56%`) | `~990` draws, `16` FBOs |
| **Audio (FMOD)** | 24 kHz (`20` voices), **0 dropouts** | 24 kHz (`12` voices), **0 dropouts** |
| **Memory (3D)** | **`743 MB`** RSS + **`270 MB`** VRAM (`300 MB` peak)<br>`1,861 MB` free, **0 OOM** | Menu: `264 MB` RSS, `283 MB` free<br>3D: `265 MB` VRAM, ~1 GB total > 631 MB |
| **Saves & Exit** | exFAT `data/shared_prefs/`, **0 `$HOME` leaks**<br>Clean relaunch & `hotkey_exit_ok: true` | Clean teardown & `hotkey_exit_ok: true` |
| **Package Size** | **`2.1 GB`** (`1.18 GB` APK + `319 MB` vm + `183 MB` cut + `340 MB` FMOD + `30 MB` rt) | — (requires **2 GB+ RAM** handheld) |

*\*QEMU TCG slows Unity's NEON matrix/culling loops and incurs `208 TB inv/s` Mono JIT invalidations (`TCG_SMC_JIT_BIAS`), understating physical Cortex-A72 performance.*

---

## Requirements (Build Machine)

- Linux x86_64 or arm64 host with ~15 GB temporary free disk space
- `git`, `curl`, `zip`, `tar`, `astcenc` (`astcenc-avx2` / `astcenc-sse4.1` / `astcenc`), Rust/Cargo (to build `pmu`), `.NET 8 SDK` (`dotnet`), and Python 3 with `UnityPy`, `lz4`, `numpy`, `Pillow`, and `texture2ddecoder` (`pip install UnityPy lz4 numpy Pillow texture2ddecoder`)
- PC Windows copy of **Eclipsium** (folder containing `Eclipsium_Data/`)
- Optionally, the prebuilt open-source ARM64 runtime zip (`Eclipsium-ARM64-Runtime-v1.0.0.zip`) from the [GitHub Releases](https://github.com/ruslan-k/eclipsium-portmaster/releases) page to skip cross-compiling `ua_host` and Mono `unity-2022.3-mbe`

---

## Building the Port

1. Clone this repository and (optionally) extract the open-source ARM64 runtime release archive:

   ```bash
   git clone https://github.com/ruslan-k/eclipsium-portmaster.git
   cd eclipsium-portmaster
   mkdir -p prebuilt
   unzip Eclipsium-ARM64-Runtime-v1.0.0.zip -d prebuilt
   ```

2. Run `build.sh` pointing to your Windows **Eclipsium** installation directory:

   ```bash
   ./build.sh --game "/path/to/Eclipsium"
   ```

   (`build.sh` automatically clones `wild1walker/portmaster-unity`, applies `fmod-203-v092.patch`, `srgb-present.patch`, `urp-forward-plus.patch`, and `thread-exit-2022.3.patch`, converts shaders/textures/cubemaps/compute shaders/FMOD banks, packs `vmframes.pak` & `cutscenes.pak`, patches Managed DLLs, fetches Unity `2022.3.20f1` Android runtime + Unix BCL, and assembles `out/portmaster/`.)

3. Copy `out/portmaster/Eclipsium.sh` and `out/portmaster/eclipsium/` into your handheld's `ports/` folder (e.g. `/storage/roms/ports/` on ROCKNIX).

---

## Controls (Default Xbox Layout)

| Input | Action |
| :--- | :--- |
| Left Stick | Move |
| Right Stick | Look Around |
| `A` / `RT` | Confirm / Interact |
| `B` | Cancel / Back |
| `LB` / `RB` | Switch Hand / Ability |
| `D-Pad` | Menu Navigation |
| `Start` | Pause Menu |
| `Select + Start` | Exit port (`gptokeyb2`) |

---

## Runtime Configuration (`eclipsium/port.env`)

- `UA_DISPLAY_SRGB=1` — Enables Linear sRGB swapchain (`GL_SRGB8_ALPHA8`) on Wayland and automatic sRGB OETF presentation on KMSDRM.
- `UA_RENDER_SIZE=1280x720` — Renders at crisp 720p scaled to 1080p on 4–8 GB handhelds (`UA_GL_ARENA_MB=16`, `UA_AUDIO_RATE=24000`, `UA_FMOD_VOICES=20`).
- `UA_PRESENT_THREAD=1`, `UA_GL_MEMO=0` — Dedicated presentation thread with zero GL memoization hashing overhead.
- `UA_IDLE_FPS=20:120` — Drops to 20 FPS after 120 s idle (prevents throttling during hands-off cutscenes and multi-world scene loads).
- `UA_AFFINITY` — On 8-core big.LITTLE SoCs (RK3576 `4×A53` + `4×A72`), pins `UnityMain`, `UnityGfxDeviceW`, `Job.Worker*`, `mali*`, and `ua_present` to big cores `4-7`.
- `UA_MONO64_ASSEMBLIES=scripting` — Loads only `ScriptingAssemblies.json` at startup.
- `UA_PAD_NAME="Xbox Wireless Controller"` — Selects native Xbox prompts in `Unity.InputSystem`.
- `UA_FPS=0` — Set to `1` or `5` to log FPS and frame-time telemetry in `eclipsium/log.txt`.

---

## License & Credits

- Port scripts, `EclipsiumPatcher`, `EclipsiumVmStreamer` (`VmFrameStreamer`, `CutsceneStreamer`, `RuntimeOptimizer`), `pack_cutscenes.py`, `compress_cubemaps.py`, `compress_tex2darrays.py`, `translate_dxbc_compute.py`, `pack_vm_frames.py`, `optimize_assets.py`, `merge_shaders.py`, `audit_gles3_assets.py`, and `portmaster-unity` patches are licensed under the **MIT License** (see [LICENSE](LICENSE)).
- Built on [`wild1walker/portmaster-unity`](https://github.com/wild1walker/portmaster-unity).
- **Eclipsium** is © Housefire Games / CRITICAL REFLEX. All game assets remain the property of their respective owners.
