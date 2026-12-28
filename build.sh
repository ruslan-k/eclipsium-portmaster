#!/usr/bin/env bash
# Build and assemble a native ARM64 PortMaster package for Eclipsium
# (PC Windows Steam build, Unity 2022.3.20f1 URP Forward+, FMOD Studio 2.03.06 v0x92)
# targeting 64-bit ARM Linux handhelds with 2 GB+ RAM (e.g. Anbernic RG Vita PRO / ROCKNIX).
#
# Usage:
#   ./build.sh --game <path-to-Eclipsium-dir-or-Eclipsium_Data>
#              [--out <dir>] [--prebuilt <dir-with-arm64-runtimes>] [--pmunity <checkout-dir>] [--release [tag]]
set -euo pipefail

ROOT="$(cd -P "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
GAME_SRC=""
OUT_DIR="$ROOT/out/portmaster"
PREBUILT_DIR="${ECLIPSIUM_PREBUILT:-$ROOT/prebuilt/arm64}"
PMUNITY_DIR="${PMUNITY:-$ROOT/vendor/portmaster-unity}"
MONO_WORK="${MONO_WORK:-$ROOT/.mono64}"
UNITY_VER="2022.3.20f1"
UNITYPY_URL="https://files.pythonhosted.org/packages/10/a4/5b1c786cae645d30c882eac7933ab7c8916e13f1a571bf7d0f2cdc942a52/unitypy-1.25.4.tar.gz"
TPK_SHA256="16f1f8b809d1cd3bc3aeebf0cd43ecd3690b326a7a88b2273e57bcd83f5df608"
MAKE_RELEASE=0
RELEASE_TAG="v1.0.0"

while [ $# -gt 0 ]; do
  case "$1" in
    --game)     GAME_SRC="$2"; shift 2 ;;
    --out)      OUT_DIR="$2"; shift 2 ;;
    --prebuilt) PREBUILT_DIR="$2"; shift 2 ;;
    --pmunity)  PMUNITY_DIR="$2"; shift 2 ;;
    --release)
      MAKE_RELEASE=1
      if [ $# -ge 2 ] && [[ "$2" != --* ]]; then
        RELEASE_TAG="$2"; shift 2
      else
        shift
      fi
      ;;
    -h|--help)  sed -n '2,8p' "$0"; exit 0 ;;
    *)          echo "Unknown option: $1" >&2; exit 2 ;;
  esac
done

if [ -z "$GAME_SRC" ] || [ ! -d "$GAME_SRC" ]; then
  echo "Error: specify --game <path-to-Eclipsium-install-dir-or-Eclipsium_Data>." >&2
  exit 2
fi

DOTNET="${DOTNET:-$(command -v dotnet || echo "$HOME/.dotnet/dotnet")}"
[ -x "$DOTNET" ] || { echo "Error: .NET 8 SDK ('dotnet') is required." >&2; exit 1; }
if [ -z "${DOTNET_ROOT:-}" ]; then
  _dotnet_dir="$(dirname "$(readlink -f "$DOTNET")")"
  [ -d "$_dotnet_dir/host" ] && export DOTNET_ROOT="$_dotnet_dir"
fi
export DOTNET_ROLL_FORWARD=Major

PYTHON="${PYTHON:-$(command -v python3)}"
[ -x "$PYTHON" ] || { echo "Error: python3 is required." >&2; exit 1; }
"$PYTHON" -c 'import UnityPy, lz4.block, numpy, PIL, texture2ddecoder' >/dev/null 2>&1 || {
  echo "Error: Python packages 'UnityPy', 'lz4', 'numpy', 'Pillow', and 'texture2ddecoder' are required (pip install UnityPy lz4 numpy Pillow texture2ddecoder)." >&2
  exit 1
}

ASTCENC_BIN="${ASTCENC:-$(command -v astcenc-avx2 || command -v astcenc-sse4.1 || command -v astcenc || true)}"
[ -n "$ASTCENC_BIN" ] && [ -x "$ASTCENC_BIN" ] || {
  echo "Error: 'astcenc' (or ASTCENC=/path/to/astcenc) is required for cutscene and cubemap ASTC compression." >&2
  exit 1
}
export ASTCENC="$ASTCENC_BIN"

GAME_SRC="$(cd -P "$GAME_SRC" && pwd -P)"
DATA_DIR=""
for cand in "$GAME_SRC/Eclipsium_Data" "$GAME_SRC"; do
  if [ -d "$cand/Managed" ] && [ -f "$cand/globalgamemanagers" ]; then
    DATA_DIR="$cand"
    break
  fi
done
[ -n "$DATA_DIR" ] || { echo "Error: 'Eclipsium_Data' not found in $GAME_SRC" >&2; exit 1; }

WORK="$ROOT/work"
mkdir -p "$WORK/players" "$WORK/winbcl" "$OUT_DIR"

if [ ! -d "$PMUNITY_DIR/.git" ]; then
  PMUNITY_DIR="$ROOT/vendor/portmaster-unity"
  if [ ! -d "$PMUNITY_DIR/.git" ]; then
    echo "==> Cloning wild1walker/portmaster-unity..."
    mkdir -p "$(dirname "$PMUNITY_DIR")"
    git clone --depth 1 --recurse-submodules --shallow-submodules \
      https://github.com/wild1walker/portmaster-unity "$PMUNITY_DIR"
  fi
fi

# Install Unity 2022.3 Boehm GC thread-exit patch for Mono64
cp -f "$ROOT/tools/patches/thread-exit-2022.3.patch" \
  "$PMUNITY_DIR/tools/mono64/patches/thread-exit-2022.3.patch"

# Apply open-source FMOD Studio 2.03 (0x92), Linear sRGB swapchain, and URP Forward+ UBO patches
REBUILD_PMU=0
for patch_file in \
  "$ROOT/tools/patches/fmod-203-v092.patch" \
  "$ROOT/tools/patches/srgb-present.patch" \
  "$ROOT/tools/patches/urp-forward-plus.patch"; do
  [ -f "$patch_file" ] || continue
  pname="$(basename "$patch_file")"
  if git -C "$PMUNITY_DIR" apply --reverse --check "$patch_file" >/dev/null 2>&1; then
    echo "==> Patch $pname already applied to $PMUNITY_DIR"
  else
    echo "==> Applying $pname to $PMUNITY_DIR..."
    git -C "$PMUNITY_DIR" apply "$patch_file"
    REBUILD_PMU=1
  fi
done

PMU_BIN="$PMUNITY_DIR/setup-rs/target/release/pmu"
if [ "$REBUILD_PMU" -eq 1 ] || [ ! -x "$PMU_BIN" ]; then
  (cd "$PMUNITY_DIR/setup-rs" && cargo build --release --bin pmu)
fi

PMHLSLCC_BIN="$PMUNITY_DIR/tools/hlslcc/out/pmhlslcc"
[ -x "$PMHLSLCC_BIN" ] || "$PMUNITY_DIR/tools/hlslcc/build.sh"

ASMPATCH_DLL="$PMUNITY_DIR/tools/asmpatch/out/any/asmpatch.dll"
[ -f "$ASMPATCH_DLL" ] || "$DOTNET" build "$PMUNITY_DIR/tools/asmpatch/asmpatch.csproj" \
  -c Release -o "$PMUNITY_DIR/tools/asmpatch/out/any" -v q -nologo

TPK_FILE="${PMU_TPK:-$WORK/lzma.tpk}"
if [ ! -f "$TPK_FILE" ]; then
  curl -fsSL "$UNITYPY_URL" | tar -xzO unitypy-1.25.4/UnityPy/resources/lzma.tpk > "$TPK_FILE"
  echo "$TPK_SHA256  $TPK_FILE" | sha256sum -c -
fi
export PMU_TPK="$TPK_FILE"
export PMHLSLCC="$PMHLSLCC_BIN"

# Locate or build ARM64 open-source runtime components
UA_HOST="$PREBUILT_DIR/ua_host"
LIBIL2CPP_MONO="$PREBUILT_DIR/libil2cpp.so"
MONO_DIR="$PREBUILT_DIR/unity-2022.3-mbe"
[ -x "$UA_HOST" ] || UA_HOST="$PMUNITY_DIR/runtime/host/out/arm64/ua_host"
[ -f "$LIBIL2CPP_MONO" ] || LIBIL2CPP_MONO="$PMUNITY_DIR/runtime/mono64/out/arm64/libil2cpp_mono.so"
[ -f "$MONO_DIR/libmonobdwgc-2.0.so" ] || MONO_DIR="$MONO_WORK/out/unity-2022.3-mbe"

[ -x "$UA_HOST" ] || OPENH264=0 "$PMUNITY_DIR/runtime/build.sh"
[ -f "$LIBIL2CPP_MONO" ] || "$PMUNITY_DIR/runtime/mono64/build.sh"
[ -f "$MONO_DIR/libmonobdwgc-2.0.so" ] || "$PMUNITY_DIR/tools/mono64/build-mono.sh" "$UNITY_VER" "$MONO_WORK"

# Fetch official Unity 2022.3.20f1 Android ARM64 IL2CPP player
PLAYER_DIR="$WORK/players/$UNITY_VER"
if [ ! -f "$PLAYER_DIR/Variations/il2cpp/Release/Libs/arm64-v8a/libunity.so" ]; then
  echo "==> Fetching official Unity $UNITY_VER ARM64 Android player..."
  "$PMU_BIN" player fetch "$UNITY_VER" "$PLAYER_DIR" --backend il2cpp --abi arm64-v8a --managed
fi

echo "==> [1/8] Converting DX11 shaders (URP Forward+ GLES 3.10 UBOs), settings, and textures (0.5x >=512px ASTC 6x6 / 1.0x UI & <=320px)..."
rm -rf "$WORK/converted" && mkdir -p "$WORK/converted"
"$PMU_BIN" convert "$DATA_DIR" "$WORK/converted" \
  --config "$ROOT/tools/convert.json" --steps shaders,settings,textures

echo "==> [2/8] Staging converted assets (breaking hardlinks)..."
rm -rf "$WORK/staged_data"
mkdir -p "$WORK/staged_data"
cp -al "$DATA_DIR/." "$WORK/staged_data/"
# Remove Windows FMOD .bank files from staged StreamingAssets (converted separately into eclipsium/fmod/)
rm -rf "$WORK/staged_data/StreamingAssets"/*.bank "$WORK/staged_data/StreamingAssets"/*.bank.meta 2>/dev/null || true

(cd "$WORK/converted" && find . -type f ! -name '.pmunity.json' -print0) | while IFS= read -r -d '' rel; do
  mkdir -p "$WORK/staged_data/$(dirname "$rel")"
  cp --remove-destination -f "$WORK/converted/$rel" "$WORK/staged_data/$rel"
done

DEST="$OUT_DIR/eclipsium"
rm -rf "$DEST" && mkdir -p "$DEST/lib" "$DEST/data" "$DEST/fmod" "$DEST/licenses"

echo "==> [3/8] Packing 5 R16G16B16A16 Texture2DArray cutscenes -> cutscenes.pak (ASTC 5x5, 183 MiB; 36 KiB active VRAM)..."
"$PYTHON" "$ROOT/tools/pack_cutscenes.py" --staged "$WORK/staged_data" --pak "$DEST/cutscenes.pak"

echo "==> [3b/8] Transcoding desktop DXT1/DXT5/RGB24 Cubemaps -> <=256px hardware ASTC 6x6 (~245 MiB -> ~2.5 MiB VRAM)..."
"$PYTHON" "$ROOT/tools/compress_cubemaps.py" --staged "$WORK/staged_data" --max-dim 256

echo "==> [4/8] Translating DXBC cs_5_0 ComputeShaders -> GLES 3.10..."
"$PYTHON" "$ROOT/tools/translate_dxbc_compute.py" "$WORK/staged_data"/*.assets

echo "==> [5/8] Packing 12,915 viewmodel hand frames -> vmframes.pak (319 MiB; 52 KiB active VRAM)..."
"$PYTHON" "$ROOT/tools/pack_vm_frames.py" --staged "$WORK/staged_data" --pak "$DEST/vmframes.pak"

echo "==> [6/8] Optimizing globalgamemanagers (32-bit R11G11B10 HDR, no Warn stack traces, native res)..."
"$PYTHON" "$ROOT/tools/optimize_assets.py" \
  --hdr32 --no-warn-stacktrace --native-res \
  "$WORK/staged_data/globalgamemanagers"
"$PYTHON" "$ROOT/tools/audit_gles3_assets.py" --audit "$WORK/staged_data" || true

echo "==> [7/8] Fetching Unix BCL (winbcl), building patchers, and patching Managed DLLs..."
mkdir -p "$WORK/winbcl"
"$PMU_BIN" winbcl "$WORK/staged_data" "$WORK/winbcl" --player "$PLAYER_DIR" >/dev/null

"$DOTNET" build "$ROOT/tools/EclipsiumVmStreamer/EclipsiumVmStreamer.csproj" -c Release \
  -p:WinBclDir="$WORK/winbcl" \
  -p:GameManagedDir="$DATA_DIR/Managed" \
  -v q -nologo
STREAMER_DLL="$ROOT/tools/EclipsiumVmStreamer/bin/Release/netstandard2.1/EclipsiumVmStreamer.dll"

"$DOTNET" build "$ROOT/tools/EclipsiumPatcher/EclipsiumPatcher.csproj" -c Release \
  -p:MonoCecilPath="$PMUNITY_DIR/tools/asmpatch/out/any/Mono.Cecil.dll" \
  -v q -nologo
PATCHER_DLL="$ROOT/tools/EclipsiumPatcher/bin/Release/net8.0/EclipsiumPatcher.dll"

# Run asmpatch WITHOUT --with=streaming-assets so Addressables stay inside eclipsium.apk
rm -rf "$WORK/asmpatch_out" "$WORK/managed_patched"
mkdir -p "$WORK/asmpatch_out" "$WORK/managed_patched"
"$DOTNET" "$ASMPATCH_DLL" "$DATA_DIR/Managed" "$WORK/asmpatch_out"
cp "$DATA_DIR/Managed"/*.dll "$WORK/managed_patched/"
if compgen -G "$WORK/asmpatch_out/*.dll" >/dev/null; then
  cp -f "$WORK/asmpatch_out"/*.dll "$WORK/managed_patched/"
fi
cp -f "$STREAMER_DLL" "$WORK/managed_patched/EclipsiumVmStreamer.dll"
"$DOTNET" "$PATCHER_DLL" "$WORK/managed_patched"

echo "==> [8/8] Converting FMOD Studio 2.03 (0x92) banks and packing eclipsium.apk (--min-gles 3.1)..."
FMOD_LIB="$DATA_DIR/Plugins/x86_64/fmodstudio.dll"
"$PMU_BIN" fmod --check --fmod-lib "$FMOD_LIB" "$DATA_DIR/StreamingAssets" "$DEST/fmod"

# Pass ONLY the 5 patched game DLLs + winbcl/*.dll (never Windows UnityEngine.*.dll!)
MANAGED_ARGS=(
  --managed-file "$WORK/managed_patched/Unity.InputSystem.dll"
  --managed-file "$WORK/managed_patched/Unity.RenderPipelines.Universal.Runtime.dll"
  --managed-file "$WORK/managed_patched/Unity.ResourceManager.dll"
  --managed-file "$WORK/managed_patched/Assembly-CSharp.dll"
  --managed-file "$WORK/managed_patched/EclipsiumVmStreamer.dll"
)
for dll in "$WORK/winbcl"/*.dll; do
  [ -f "$dll" ] && MANAGED_ARGS+=(--managed-file "$dll")
done

rm -rf "$WORK/android" && mkdir -p "$WORK/android"
"$PMU_BIN" android-data \
  --src "$WORK/staged_data" \
  --pkg "$PLAYER_DIR" \
  --out "$WORK/android" \
  --name "eclipsium" \
  --package "com.pmunity.eclipsium" \
  --version-code 1 \
  --mono64 \
  --min-gles 3.1 \
  --pack all \
  --force \
  "${MANAGED_ARGS[@]}"

cp -f "$WORK/android/zip/eclipsium.apk" "$DEST/eclipsium.apk"
cp -f "$WORK/android/zip/android_package.json" "$DEST/android_package.json"
cp -f "$WORK/android/zip/plugins.map" "$DEST/plugins.map"

cp -f "$ROOT/portmaster/Eclipsium.sh" "$OUT_DIR/Eclipsium.sh"
chmod 755 "$OUT_DIR/Eclipsium.sh"
cp -f "$ROOT/portmaster/eclipsium/port.env" "$DEST/port.env"
cp -f "$ROOT/portmaster/eclipsium/gamepad.ini" "$DEST/gamepad.ini"
cp -f "$ROOT/portmaster/eclipsium/port.json" "$DEST/port.json"
cp -f "$ROOT/portmaster/eclipsium/gameinfo.xml" "$DEST/gameinfo.xml"
cp -f "$ROOT/portmaster/eclipsium/screenshot.jpg" "$DEST/screenshot.jpg"
cp -f "$ROOT/portmaster/eclipsium/licenses/LICENSE.MIT" "$DEST/licenses/LICENSE.MIT"

cp -f "$UA_HOST" "$DEST/ua_host" && chmod 755 "$DEST/ua_host"
cp -f "$PLAYER_DIR/Variations/il2cpp/Release/Libs/arm64-v8a/libmain.so" "$DEST/lib/libmain.so"
cp -f "$PLAYER_DIR/Variations/il2cpp/Release/Libs/arm64-v8a/libunity.so" "$DEST/lib/libunity.so"
cp -f "$LIBIL2CPP_MONO" "$DEST/lib/libil2cpp.so"
cp -f "$MONO_DIR/libmonobdwgc-2.0.so" "$DEST/lib/libmonobdwgc-2.0.so"
[ -f "$MONO_DIR/libMonoPosixHelper.so" ] && cp -f "$MONO_DIR/libMonoPosixHelper.so" "$DEST/lib/libMonoPosixHelper.so"
[ -f "$MONO_DIR/libmono-native.so" ] && cp -f "$MONO_DIR/libmono-native.so" "$DEST/lib/libmono-native.so"

if [ "$MAKE_RELEASE" -eq 1 ]; then
  REL_ZIP="$ROOT/out/Eclipsium-ARM64-Runtime-${RELEASE_TAG}.zip"
  REL_STAGE="$WORK/rel_stage"
  rm -rf "$REL_STAGE" "$REL_ZIP"
  mkdir -p "$REL_STAGE/arm64/unity-2022.3-mbe"
  cp -f "$UA_HOST" "$REL_STAGE/arm64/ua_host"
  cp -f "$LIBIL2CPP_MONO" "$REL_STAGE/arm64/libil2cpp.so"
  cp -f "$MONO_DIR/libmonobdwgc-2.0.so" "$REL_STAGE/arm64/unity-2022.3-mbe/"
  [ -f "$MONO_DIR/libMonoPosixHelper.so" ] && cp -f "$MONO_DIR/libMonoPosixHelper.so" "$REL_STAGE/arm64/unity-2022.3-mbe/"
  [ -f "$MONO_DIR/libmono-native.so" ] && cp -f "$MONO_DIR/libmono-native.so" "$REL_STAGE/arm64/unity-2022.3-mbe/"
  (cd "$REL_STAGE" && zip -q -r -9 "$REL_ZIP" arm64)
  rm -rf "$REL_STAGE"
  echo "==> Built clean open-source runtime archive: $REL_ZIP ($(du -h "$REL_ZIP" | awk '{print $1}'))"
fi

echo "==> Done! PortMaster package ready in $OUT_DIR (Eclipsium.sh + eclipsium/)"
du -sh "$DEST"
