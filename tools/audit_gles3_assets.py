#!/usr/bin/env python3
"""
Pre-flight static auditor & exact-byte-length GLES 3.00 shader patcher for
Unity D3D11 -> ARM64 GLES 3.00 PortMaster ports (portmaster-unity).

Usage:
  audit_gles3_assets.py --pre   <unpacked_data_dir>
  audit_gles3_assets.py --audit <staged_data_dir>
  audit_gles3_assets.py --fix   <staged_data_dir_or_assets_file> [...]
"""
from __future__ import annotations

import argparse
import glob
import os
import re
import struct
import sys
from collections import Counter

import lz4.block
import UnityPy

MALI_G52_MAX_TEX = 16383
LUT_DIMS = {(256, 16), (1024, 32), (512, 16), (64, 8)}

PPV2_REPLACEMENTS = [
    (
        b"u_xlat0.xy * vec2(0.5, -0.5) + vec2(0.0, 1.0);",
        b"u_xlat0.xy * vec2(0.5,  0.5) + vec2(0.0, 0.0);",
    ),
    (
        b"in_POSITION0.xy * vec2(0.5, -0.5) + vec2(0.5, 0.5);",
        b"in_POSITION0.xy * vec2(0.5,  0.5) + vec2(0.5, 0.5);",
    ),
    (
        b"in_TEXCOORD0.xy * vec2(1.0, -1.0) + vec2(0.0, 1.0);",
        b"in_TEXCOORD0.xy * vec2(1.0,  1.0) + vec2(0.0, 0.0);",
    ),
    (
        b"u_xlat0 * vec4(0.5, -0.5, 0.5, -0.5) + vec4(0.0, 1.0, 0.0, 1.0);",
        b"u_xlat0 * vec4(0.5,  0.5, 0.5,  0.5) + vec4(0.0, 0.0, 0.0, 0.0);",
    ),
]

GRAB_REPLACEMENTS = [
    (
        b"(-u_xlat0.y) * 0.5 + 1.0;",
        b"( u_xlat0.y) * 0.5 + 0.0;",
    ),
    (
        b"(-u_xlat1.y) * 0.5 + 1.0;",
        b"( u_xlat1.y) * 0.5 + 0.0;",
    ),
    (
        b"(-u_xlat2.y) * 0.5 + 1.0;",
        b"( u_xlat2.y) * 0.5 + 0.0;",
    ),
    (
        b"u_xlat0.xy * vec2(1.0, -1.0) + u_xlat0.ww;",
        b"u_xlat0.xy * vec2(1.0,  1.0) + u_xlat0.ww;",
    ),
    (
        b"u_xlat0.xwy * vec3(0.5, 0.5, -0.5);",
        b"u_xlat0.xwy * vec3(0.5, 0.5,  0.5);",
    ),
]

for _old, _new in PPV2_REPLACEMENTS + GRAB_REPLACEMENTS:
    assert len(_old) == len(_new), f"Length mismatch: {len(_old)} != {len(_new)}"

GRAB_PREFIXES = (
    "BlendModes/",
    "Henry/SpriteDefault/YiCloak",
    "QFSW/Blur",
    "2DxFX/Standard/Water",
)
GRAB_SAMPLERS = (b"_GrabTexture", b"_BMSharedGT")

ALPHA_SUB_RE = re.compile(
    rb"    (SV_Target0\.w|u_xlat\d+\.w) = ([^\n;]+) \+ \(-_Alpha\);"
)
PLASMA_SHIELD_RE = re.compile(
    rb"    u_xlat0\.x = u_xlat0\.x \* u_xlat1\.w \+ \(-_Alpha\);"
)
UNCLAMPED_SV_W_NEG_RE = re.compile(rb"SV_Target0\.w\s*=\s*([^\n;]+);")
VS_BAKED_YFLIP_RE = re.compile(
    rb"(vec[234]\([^)]*-[01]\.[05][^)]*\)\s*\+\s*(vec[234]\([^)]*1\.0|u_xlat\d+\.ww)"
    rb"|vec3\(0\.5,\s*0\.5,\s*-0\.5\)"
    rb"|\(-u_xlat\d+\.y\)\s*\*\s*0\.5\s*\+\s*1\.0"
    rb"|\(-in_TEXCOORD\d+\.y\)\s*\+\s*1\.0)"
)
FS_PROJ_DIV_RE = re.compile(rb"vs_TEXCOORD\d+\.xy\s*/\s*vs_TEXCOORD\d+\.ww")


def collect_asset_files(root: str, include_levels: bool = True, include_bundles: bool = True) -> list[str]:
    if os.path.isfile(root):
        return [root]
    paths: list[str] = []
    paths.extend(glob.glob(os.path.join(root, "*.assets")))
    if include_levels:
        paths.extend(glob.glob(os.path.join(root, "level*")))
    if include_bundles:
        paths.extend(glob.glob(os.path.join(root, "StreamingAssets", "**", "*.bundle"), recursive=True))
    return sorted(
        p for p in set(paths)
        if os.path.isfile(p) and not p.endswith((".resS", ".resource", ".split0"))
    )


def is_shader_blended(parsed_form: dict) -> bool:
    for ss in parsed_form.get("m_SubShaders", []):
        for p in ss.get("m_Passes", []):
            rt = p.get("m_State", {}).get("rtBlend0", {})
            sb = int(rt.get("srcBlend", {}).get("val", 1))
            db = int(rt.get("destBlend", {}).get("val", 0))
            if not (sb == 1 and db == 0):
                return True
    return False


def check_incontrol_dll(root: str) -> tuple[bool, str]:
    """Detect Windows-compiled InControl.dll missing the Android SystemInfo.operatingSystem patch."""
    dll = os.path.join(root, "Managed", "InControl.dll")
    if not os.path.isfile(dll):
        return False, ""
    with open(dll, "rb") as f:
        data = f.read()
    has_win = b"GetWindowsVersion" in data
    has_os = b"get_operatingSystem" in data
    has_xb_bt = b"XboxOneBluetoothAndroidUnityProfile" in data
    has_kb = b"UnityKeyboardProvider" in data
    kb_note = " + disable UnityKeyboardProvider (GetKeyIsPressed/AnyKeyIsPressed -> false)" if has_kb else ""
    if has_win and not has_os:
        extra = (
            " + remap XboxOneBluetoothAndroidUnityProfile triggers Analog(12/11)->Analog(6/7)"
            if has_xb_bt
            else ""
        )
        return True, f"Windows-compiled InControl.dll calls GetWindowsVersion() instead of SystemInfo.operatingSystem{extra}{kb_note}"
    return False, f"InControl.dll uses SystemInfo.operatingSystem (verify triggers=Analog 6/7{kb_note})"


def inspect_project_settings(root: str) -> list[str]:
    """Read globalgamemanagers for HDR mode, native-res, stack traces, and Physics2D autoSyncTransforms."""
    ggm = os.path.join(root, "globalgamemanagers")
    if not os.path.isfile(ggm):
        return []
    try:
        env = UnityPy.load(ggm)
    except Exception:
        return []
    lines: list[str] = []
    hdr_modes: dict[str, int] = {}
    native_res = None
    stack_traces = None
    auto_sync = None
    for o in env.objects:
        tname = o.type.name
        if tname == "GraphicsSettings":
            t = o.read_typetree()
            for k in ("m_TierSettings_Tier1", "m_TierSettings_Tier2", "m_TierSettings_Tier3"):
                ts = t.get(k)
                if isinstance(ts, dict) and "hdrMode" in ts:
                    hdr_modes[k.split("_")[-1]] = int(ts["hdrMode"])
        elif tname == "PlayerSettings":
            t = o.read_typetree()
            if "defaultIsNativeResolution" in t:
                native_res = bool(t["defaultIsNativeResolution"])
            if "m_StackTraceTypes" in t:
                stack_traces = list(t["m_StackTraceTypes"])
        elif tname == "Physics2DSettings":
            t = o.read_typetree()
            if "m_AutoSyncTransforms" in t:
                auto_sync = bool(t["m_AutoSyncTransforms"])

    if hdr_modes:
        names = {1: "FP16", 2: "R11G11B10"}
        summary = ", ".join(f"{k}={names.get(v, v)}" for k, v in hdr_modes.items())
        tip = " [TIP: R11G11B10 halves HDR bandwidth if no RT uses dst alpha]" if any(v == 1 for v in hdr_modes.values()) else " [OK]"
        lines.append(f"  GraphicsSettings HDR:                {summary}{tip}")
    if native_res is not None:
        tip = " [TIP: set True when using UA_RENDER_SIZE to avoid cropped software FBO]" if not native_res else " [OK]"
        lines.append(f"  PlayerSettings.defaultIsNativeRes:   {native_res}{tip}")
    if stack_traces is not None:
        # Unity order: Error(0), Assert(1), Warning(2), Log(3), Exception(4)
        lw_on = len(stack_traces) >= 4 and (stack_traces[2] != 0 or stack_traces[3] != 0)
        tip = " [TIP: disable Warning/Log stack traces (indices 2,3 -> 0)]" if lw_on else " [OK]"
        lines.append(f"  PlayerSettings.m_StackTraceTypes:    {stack_traces}{tip}")
    if auto_sync is not None:
        tip = " [TIP: audit pooled/reset Rigidbody2D & Joint2D transforms]" if not auto_sync else " [OK]"
        lines.append(f"  Physics2D.autoSyncTransforms:        {auto_sync}{tip}")
    return lines


def iter_gles3_chunks(shader_tree: dict):
    plats = shader_tree.get("platforms", [])
    if 9 not in plats:
        return
    pi = plats.index(9)
    blob = bytes(shader_tree["compressedBlob"])
    offs = shader_tree["offsets"][pi]
    cls = shader_tree["compressedLengths"][pi]
    uls = shader_tree["decompressedLengths"][pi]
    if not isinstance(offs, list):
        offs, cls, uls = [offs], [cls], [uls]
    for off, cl, ul in zip(offs, cls, uls):
        yield lz4.block.decompress(blob[off:off + cl], uncompressed_size=ul)


def cmd_pre(root: str) -> int:
    files = collect_asset_files(root, include_levels=False, include_bundles=False)
    max_dim = 0
    oversized: list[tuple[str, str, int, int]] = []
    luts: list[tuple[str, str, int, int, int]] = []
    ramps: list[tuple[str, str, int, int, int]] = []
    fonts: list[str] = []

    for fp in files:
        try:
            env = UnityPy.load(fp)
        except Exception:
            continue
        rel = os.path.basename(fp)
        for o in env.objects:
            if o.type.name != "Texture2D":
                continue
            t = o.read_typetree()
            nm = t.get("m_Name", "")
            w, h = int(t.get("m_Width", 0)), int(t.get("m_Height", 0))
            fmt = int(t.get("m_TextureFormat", 0))
            max_dim = max(max_dim, w, h)
            if w > MALI_G52_MAX_TEX or h > MALI_G52_MAX_TEX:
                oversized.append((rel, nm, w, h))
            low = nm.lower()
            is_lut_name = bool(re.search(r"(?:^|[^a-z])lut(?:$|[^a-z])", low))
            if (w, h) in LUT_DIMS or (is_lut_name and h <= 64):
                luts.append((rel, nm, w, h, fmt))
            elif (0 < h <= 16 and w >= 64) or (0 < w <= 16 and h >= 64) or "ramp" in low or "gradient" in low:
                ramps.append((rel, nm, w, h, fmt))
            elif any(k in low for k in ("sdf", "tmpro", "font")):
                fonts.append(nm)

    print(f"=== PRE-CONVERSION CENSUS: {root} ===")
    print(f"Max Texture2D dimension: {max_dim} (Mali-G52 limit: {MALI_G52_MAX_TEX})")
    if oversized:
        print(f"  [ACTION] {len(oversized)} textures exceed {MALI_G52_MAX_TEX} -> require scale=0.5 + globalTextureMipmapLimit=0 patch:")
        for rel, nm, w, h in oversized[:15]:
            print(f"    {rel} :: {nm} ({w}x{h})")
    else:
        print("  [OK] No textures exceed Mali-G52 16383 limit.")

    print(f"\nLUT candidates ({len(luts)}):")
    for rel, nm, w, h, fmt in luts[:30]:
        print(f"  {rel} :: {nm} ({w}x{h}, fmt={fmt})")
    print(f"\n1D Ramp / Gradient candidates ({len(ramps)}):")
    for rel, nm, w, h, fmt in ramps[:30]:
        print(f"  {rel} :: {nm} ({w}x{h}, fmt={fmt})")
    print(f"\nSDF/Font textures matched: {len(fonts)}")

    # Suggest sharp_names tokens
    tokens = ["SDF", "tmpro", "Font"]
    for _, nm, _, _, _ in luts:
        if "lut" in nm.lower():
            if "LUT" not in tokens:
                tokens.append("LUT")
        elif nm:
            tok = f"^{re.escape(nm)}$"
            if tok not in tokens:
                tokens.append(tok)
    for _, nm, _, _, fmt in ramps:
        if fmt not in (3, 4) and nm:  # non-RGB24/RGBA32 compressed ramps
            if "ramp" in nm.lower() and "Ramp" not in tokens:
                tokens.append("Ramp")
            elif "gradient" in nm.lower() and "Gradient" not in tokens:
                tokens.append("Gradient")
    print(f"\nSuggested sharp_names regex: {'|'.join(tokens)}")

    # Native plugin check against scene MonoBehaviours
    plugins_dir = os.path.join(root, "Plugins")
    native_libs: list[str] = []
    if os.path.isdir(plugins_dir):
        for p in sorted(glob.glob(os.path.join(plugins_dir, "**", "*"), recursive=True)):
            if os.path.isfile(p) and p.lower().endswith((".dll", ".so", ".dylib")):
                native_libs.append(os.path.basename(p))
    print(f"\nNative plugins in Plugins/: {native_libs}")

    ggm_assets = os.path.join(root, "globalgamemanagers.assets")
    if native_libs and os.path.isfile(ggm_assets):
        env_ggm = UnityPy.load(ggm_assets)
        stems = {
            re.sub(r"^(lib)", "", os.path.splitext(n)[0]).lower()
            for n in native_libs
        }
        # Also map libOni -> obi
        if "oni" in stems:
            stems.add("obi")
        script_map: dict[int, str] = {}
        for o in env_ggm.objects:
            if o.type.name != "MonoScript":
                continue
            t = o.read_typetree()
            asm = t.get("m_AssemblyName", "")
            cn = t.get("m_ClassName", "")
            low = (asm + "::" + cn).lower()
            for st in stems:
                if len(st) >= 3 and st in low:
                    script_map[o.path_id] = f"{asm}::{cn}"
                    break
        if script_map:
            used = Counter()
            for fp in collect_asset_files(root, include_levels=True, include_bundles=False):
                if fp.endswith("globalgamemanagers.assets"):
                    continue
                try:
                    env = UnityPy.load(fp)
                except Exception:
                    continue
                exts = getattr(env.file, "externals", None)
                if not exts:
                    continue
                ggm_fid = next((i + 1 for i, e in enumerate(exts) if "globalgamemanagers.assets" in e.path), None)
                if ggm_fid is None:
                    continue
                for o in env.objects:
                    if o.type.name != "MonoBehaviour":
                        continue
                    raw = o.get_raw_data()
                    if len(raw) >= 28:
                        fid, pid = struct.unpack_from("<iq", raw, 16)
                        if fid == ggm_fid and pid in script_map:
                            used[script_map[pid].split("::")[0]] += 1
            print(f"Plugin-associated MonoBehaviour counts in scenes/assets: {dict(used)}")

    ic_bad, ic_msg = check_incontrol_dll(root)
    if ic_msg:
        tag = "[ACTION]" if ic_bad else "[OK]"
        print(f"\nManaged InControl.dll: {tag} {ic_msg}")

    ps_lines = inspect_project_settings(root)
    if ps_lines:
        print("\nProject settings (globalgamemanagers):")
        for ln in ps_lines:
            print(ln)
    return 0


def cmd_audit(root: str) -> int:
    files = collect_asset_files(root, include_levels=True, include_bundles=True)
    total_shaders = 0
    total_progs = 0
    missing_runtime: list[tuple[str, str, list]] = []
    missing_debug: list[tuple[str, str, list]] = []
    ppv2_hits: Counter = Counter()
    grab_hits: Counter = Counter()
    vs_flip_hits: set[tuple[str, str]] = set()
    neg_alpha_hits: Counter = Counter()
    mediump_hits: set[tuple[str, str]] = set()

    for fp in files:
        try:
            env = UnityPy.load(fp)
        except Exception:
            continue
        rel = os.path.relpath(fp, root) if os.path.isdir(root) else os.path.basename(fp)
        for o in env.objects:
            if o.type.name != "Shader":
                continue
            total_shaders += 1
            t = o.read_typetree()
            pf = t.get("m_ParsedForm", {})
            nm = pf.get("m_Name", "")
            plats = t.get("platforms", [])
            if 9 not in plats:
                if nm.startswith("Hidden/PostProcessing/Debug/"):
                    missing_debug.append((rel, nm, plats))
                else:
                    missing_runtime.append((rel, nm, plats))
                continue

            blended = is_shader_blended(pf)
            for raw in iter_gles3_chunks(t):
                total_progs += max(0, raw.count(b"#version 300 es"))
                if b"mediump float" in raw:
                    mediump_hits.add((rel, nm))

                if nm.startswith("Hidden/PostProcessing/"):
                    for old, _ in PPV2_REPLACEMENTS:
                        c = raw.count(old)
                        if c:
                            ppv2_hits[(rel, nm)] += c

                uses_grab = nm.startswith(GRAB_PREFIXES) or any(s in raw for s in GRAB_SAMPLERS)
                if uses_grab:
                    for old, _ in GRAB_REPLACEMENTS:
                        c = raw.count(old)
                        if c:
                            grab_hits[(rel, nm)] += c

                # General vertex-shader baked Y-flip scan (excluding runtime _ProjectionParams / _TexelSize)
                for prog in raw.split(b"#ifdef VERTEX")[1:]:
                    parts = prog.split(b"#ifdef FRAGMENT")
                    vs = parts[0]
                    if b"_ProjectionParams" not in vs and b"_MainTex_TexelSize" not in vs:
                        if VS_BAKED_YFLIP_RE.search(vs):
                            vs_flip_hits.add((rel, nm))
                    if len(parts) > 1:
                        fs = parts[1].split(b"\x00", 1)[0]
                        if FS_PROJ_DIV_RE.search(fs):
                            if re.search(rb"\(-u_xlat\d+\.y\)\s*\*\s*0\.5\s*\+\s*1\.0|vec2\(1\.0,\s*-1\.0\)", fs):
                                grab_hits[(rel, nm)] += 1

                if blended and b"discard;" not in raw:
                    if ALPHA_SUB_RE.search(raw) or (nm == "2DxFX/Standard/PlasmaShield" and PLASMA_SHIELD_RE.search(raw)):
                        neg_alpha_hits[(rel, nm)] += len(ALPHA_SUB_RE.findall(raw)) + (
                            len(PLASMA_SHIELD_RE.findall(raw)) if nm == "2DxFX/Standard/PlasmaShield" else 0
                        )
                    else:
                        for m in UNCLAMPED_SV_W_NEG_RE.finditer(raw):
                            expr = m.group(1).strip()
                            if b"(-" in expr and b"max(" not in expr and b"clamp(" not in expr and b"1.0" not in expr:
                                neg_alpha_hits[(rel, nm)] += 1

    print(f"=== GLES 3.00 SHADER AUDIT: {root} ===")
    print(f"Files scanned: {len(files)} | Shaders: {total_shaders} | GLES3 programs: {total_progs}")
    print(f"  Missing platform 9 (runtime):        {len(missing_runtime)}")
    for rel, nm, plats in missing_runtime[:15]:
        print(f"    [WARN] {rel} :: {nm} (plats={plats})")
    if missing_debug:
        print(f"  Missing platform 9 (PPv2 debug):     {len(missing_debug)} (editor-only, harmless)")
    print(f"  PPv2 baked D3D11 Y-flips:            {len(ppv2_hits)}")
    for (rel, nm), c in ppv2_hits.most_common(15):
        print(f"    [FIX]  {rel} :: {nm} ({c} flips)")
    print(f"  GrabPass baked D3D11 Y-flips:        {len(grab_hits)}")
    for (rel, nm), c in grab_hits.most_common(15):
        print(f"    [FIX]  {rel} :: {nm} ({c} flips)")
    print(f"  Other VS baked Y-flip suspects:      {len(vs_flip_hits)}")
    for rel, nm in sorted(vs_flip_hits)[:15]:
        print(f"    [CHK]  {rel} :: {nm}")
    print(f"  Unclamped negative alpha (HDR FP16): {len(neg_alpha_hits)}")
    for (rel, nm), c in neg_alpha_hits.most_common(15):
        print(f"    [FIX]  {rel} :: {nm} ({c} ops)")
    print(f"  Mali mediump float shaders:          {len(mediump_hits)}")
    for rel, nm in sorted(mediump_hits)[:15]:
        print(f"    [CHK]  {rel} :: {nm}")

    ic_bad, ic_msg = check_incontrol_dll(root)
    if ic_msg:
        print(f"  Managed InControl.dll:               {'1 (unpatched Windows build)' if ic_bad else '0 (OK)'}")
        print(f"    {'[FIX]' if ic_bad else '[OK] '} {ic_msg}")

    for ln in inspect_project_settings(root):
        print(ln)

    actionable = len(missing_runtime) + len(ppv2_hits) + len(grab_hits) + len(neg_alpha_hits) + len(mediump_hits) + (1 if ic_bad else 0)
    print(f"\nAudit status: {'CLEAN (0 actionable defects)' if actionable == 0 else f'ACTION NEEDED ({actionable} defects)'}")
    return 0 if actionable == 0 else 1


def clamp_negative_alpha(shader_name: str, raw: bytes) -> tuple[bytes, int]:
    count = 0

    def repl(m: re.Match) -> bytes:
        nonlocal count
        orig = m.group(0)
        lhs = m.group(1)
        rhs = m.group(2).replace(b" * ", b"*")
        body = lhs + b"=max(" + rhs + b"-_Alpha,0.0);"
        pad = len(orig) - len(body)
        if pad < 0:
            body = lhs + b"=max(" + rhs + b"-_Alpha,0.);"
            pad = len(orig) - len(body)
        assert pad >= 0, f"Cannot fit exact-length clamp for {orig!r}"
        count += 1
        return (b" " * pad) + body

    patched = ALPHA_SUB_RE.sub(repl, raw)
    if shader_name == "2DxFX/Standard/PlasmaShield":
        def repl_ps(m: re.Match) -> bytes:
            nonlocal count
            orig = m.group(0)
            body = b"u_xlat0.x=max(u_xlat0.x*u_xlat1.w-_Alpha,0.0);"
            pad = len(orig) - len(body)
            assert pad >= 0
            count += 1
            return (b" " * pad) + body
        patched = PLASMA_SHIELD_RE.sub(repl_ps, patched)
    return patched, count


def fix_assets_file(path: str) -> tuple[int, int]:
    try:
        env = UnityPy.load(path)
    except Exception:
        return 0, 0
    shaders_fixed = 0
    total_subs = 0

    for o in env.objects:
        if o.type.name != "Shader":
            continue
        t = o.read_typetree()
        pf = t.get("m_ParsedForm", {})
        nm = pf.get("m_Name", "")
        plats = t.get("platforms", [])
        if 9 not in plats:
            continue

        is_ppv2 = nm.startswith("Hidden/PostProcessing/")
        is_grab_name = nm.startswith(GRAB_PREFIXES)
        blended = is_shader_blended(pf)
        is_2dxfx_std = nm.startswith("2DxFX/Standard/")

        blob = bytes(t["compressedBlob"])
        offsets = list(t["offsets"])
        clens = list(t["compressedLengths"])
        ulens = list(t["decompressedLengths"])

        new_blob = bytearray()
        new_offsets = []
        new_clens = []
        changed_shader = False

        for pi, plat in enumerate(plats):
            off_entry = offsets[pi]
            cl_entry = clens[pi]
            ul_entry = ulens[pi]
            is_list = isinstance(off_entry, list)
            offs_l = off_entry if is_list else [off_entry]
            cls_l = cl_entry if is_list else [cl_entry]
            uls_l = ul_entry if is_list else [ul_entry]

            out_offs, out_cls = [], []
            for off, cl, ul in zip(offs_l, cls_l, uls_l):
                chunk = blob[off:off + cl]
                if plat == 9:
                    raw = lz4.block.decompress(chunk, uncompressed_size=ul)
                    patched = raw
                    if is_ppv2:
                        for old, new in PPV2_REPLACEMENTS:
                            cnt = patched.count(old)
                            if cnt:
                                patched = patched.replace(old, new)
                                total_subs += cnt
                                changed_shader = True
                    if is_grab_name or any(s in patched for s in GRAB_SAMPLERS):
                        for old, new in GRAB_REPLACEMENTS:
                            cnt = patched.count(old)
                            if cnt:
                                patched = patched.replace(old, new)
                                total_subs += cnt
                                changed_shader = True
                    if blended and b"discard;" not in patched and (is_2dxfx_std or ALPHA_SUB_RE.search(patched)):
                        patched, acnt = clamp_negative_alpha(nm, patched)
                        if acnt:
                            total_subs += acnt
                            changed_shader = True
                    if patched != raw:
                        assert len(patched) == len(raw) == ul
                        chunk = lz4.block.compress(patched, store_size=False)
                out_offs.append(len(new_blob))
                out_cls.append(len(chunk))
                new_blob.extend(chunk)

            new_offsets.append(out_offs if is_list else out_offs[0])
            new_clens.append(out_cls if is_list else out_cls[0])

        if changed_shader:
            t["compressedBlob"] = bytes(new_blob)
            t["offsets"] = new_offsets
            t["compressedLengths"] = new_clens
            o.save_typetree(t)
            shaders_fixed += 1

    if shaders_fixed:
        data = env.file.save()
        tmp = path + ".preflight.tmp"
        with open(tmp, "wb") as f:
            f.write(data)
        # Atomic replace also breaks any cp -al hardlinks safely
        os.replace(tmp, path)
        print(f"[fix] {path}: fixed {shaders_fixed} shaders ({total_subs} exact-length GLES3 patches)")
    return shaders_fixed, total_subs


def cmd_fix(targets: list[str]) -> int:
    files: list[str] = []
    for t in targets:
        if os.path.isdir(t):
            files.extend(collect_asset_files(t, include_levels=False, include_bundles=False))
        else:
            files.append(t)
    total_sh, total_ops = 0, 0
    for fp in sorted(set(files)):
        sh, ops = fix_assets_file(fp)
        total_sh += sh
        total_ops += ops
    print(f"[fix] Done: {total_sh} shaders patched ({total_ops} total replacements)")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Unity D3D11->GLES3 PortMaster pre-flight auditor & patcher")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--pre", metavar="UNPACKED_DIR", help="Pre-conversion texture/LUT/ramp/plugin census")
    g.add_argument("--audit", metavar="STAGED_DIR", help="Post-conversion GLES3 shader static audit")
    g.add_argument("--fix", nargs="+", metavar="PATH", help="Apply exact-length GLES3 shader fixes (.assets or staged_dir)")
    args = ap.parse_args()

    if args.pre:
        return cmd_pre(args.pre)
    if args.audit:
        return cmd_audit(args.audit)
    return cmd_fix(args.fix)


if __name__ == "__main__":
    sys.exit(main())
