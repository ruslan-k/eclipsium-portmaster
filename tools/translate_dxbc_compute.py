#!/usr/bin/env python3
"""Translate D3D11 (DXBC cs_5_0) ComputeShader assets in Unity 2022.3 into native GLES 3.10
(targetRenderer=11, targetLevel=3) variants using portmaster-unity's pmhlslcc.

- Reconstructs a full SM 5.0 RDEF chunk (cbuffers via cbVariantIndices, samplers, textures,
  structured/byte-address SRVs/UAVs, typed RWTexture UAVs) from Unity's serialized reflection.
- Compiles via pmhlslcc -l es310 with UBO + matrix translation + ES 3.1 image qualifiers.
- Syncs Unity's GLES3 variant bindPoints (cbs, textures, inBuffers, outBuffers) to the exact
  layout(binding=N) / layout(location=N) numbers emitted by HLSLcc.
- Fixes typed image2D format qualifiers where D3D11 DXBC lacks format info (e.g. rgba8 for
  R8G8B8A8_UNorm RenderTextures in MandelBoxCompute & MushroomEffect).
"""
import argparse
import copy
import os
import re
import shutil
import struct
import subprocess
import tempfile
import UnityPy

PMHLSLCC = os.environ.get("PMHLSLCC") or shutil.which("pmhlslcc") or "pmhlslcc"
RENDERER_D3D11 = 2
RENDERER_GLES3 = 11
GLES_LEVEL_2022 = 3

# HLSLCC_FLAG_UNIFORM_BUFFER_OBJECT (0x1) | GLES31_IMAGE_QUALIFIERS (0x1000) |
# WRAP_UBO (0x8000) | TRANSLATE_MATRICES (0x20000)
HLSLCC_CS_FLAGS = "0x29001"

SHEX_TO_RDEF_DIM = {1: 1, 2: 2, 3: 3, 4: 4, 5: 6, 6: 8, 7: 5, 8: 7, 9: 9, 10: 10}

# Known RenderTexture image2D formats from C# (MandelBoxController & MushroomShaderController)
IMAGE_FORMAT_OVERRIDES = {
    ("MandelBoxCompute", "Result"): "rgba8",
    ("MushroomEffect", "LastFrame"): "rgba8",
}


def parse_cs_shex(dxbc: bytes):
    n = struct.unpack_from("<I", dxbc, 28)[0]
    shex = None
    chunks = []
    for i in range(n):
        off = struct.unpack_from("<I", dxbc, 32 + 4 * i)[0]
        sz = struct.unpack_from("<I", dxbc, off + 4)[0]
        fourcc = dxbc[off : off + 4]
        body = dxbc[off + 8 : off + 8 + sz]
        if fourcc != b"RDEF":
            chunks.append((fourcc, body))
        if fourcc in (b"SHEX", b"SHDR"):
            shex = body
    words = struct.unpack(f"<{len(shex)//4}I", shex)
    ver = words[0]
    stage = ver >> 16
    maj, minr = (ver >> 4) & 0xF, ver & 0xF
    cbs, texs, sams, srv_raw, srv_struct, uav_typed, uav_raw, uav_struct = (
        {}, {}, {}, {}, {}, {}, {}, {}
    )
    i = 2
    while i < len(words):
        tok = words[i]
        op = tok & 0x7FF
        if op == 53:  # OPCODE_CUSTOMDATA (0x35)
            ln = words[i + 1]
        else:
            ln = (tok >> 24) & 0x7F
            if ln == 0:
                ln = 1
        w = words[i : i + ln]
        if op == 89:
            cbs[w[2]] = w[3]
        elif op == 88:
            texs[w[2]] = ((tok >> 11) & 0x1F, w[3] & 0xF)
        elif op == 90:
            sams[w[2]] = (tok >> 11) & 0xF
        elif op == 156:
            uav_typed[w[2]] = ((tok >> 11) & 0x1F, w[3] & 0xF)
        elif op == 157:
            uav_raw[w[2]] = True
        elif op == 158:
            uav_struct[w[2]] = w[3]
        elif op == 161:
            srv_raw[w[2]] = True
        elif op == 162:
            srv_struct[w[2]] = w[3]
        i += ln
    return (stage, maj, minr, chunks, cbs, texs, sams, srv_raw, srv_struct, uav_typed, uav_raw, uav_struct)


def var_layout(p):
    d3d_typ = {0: 3, 1: 2, 2: 1, 5: 19}.get(p["type"], 3)
    rows = max(1, p["rowCount"])
    cols = max(1, p["colCount"])
    arr = p["arraySize"]
    if rows > 1 and cols > 1:
        cls = 3
        regs, last = cols, rows * 4
    else:
        cls = 0 if (rows == 1 and cols == 1) else 1
        regs, last = rows, cols * 4
    one = (regs - 1) * 16 + last
    sz = one if arr <= 1 else (arr - 1) * regs * 16 + one
    return (cls, d3d_typ, sz, rows, cols, arr if arr > 1 else 0)


def build_rdef_cs(dxbc: bytes, variant: dict, uv: dict) -> bytes:
    (
        stage, maj, minr, chunks,
        cbs_used, texs, sams, srv_raw, srv_struct, uav_typed, uav_raw, uav_struct,
    ) = parse_cs_shex(dxbc)

    cb_by_reg = {}
    for idx, b in enumerate(uv["cbs"]):
        cb_idx = uv["cbVariantIndices"][idx] if idx < len(uv.get("cbVariantIndices", [])) else idx
        cb_by_reg[b["bindPoint"]] = variant["constantBuffers"][cb_idx]
    tex_by_reg = {b["bindPoint"]: b["name"] for b in uv["textures"]}
    in_by_reg = {b["bindPoint"]: b["name"] for b in uv["inBuffers"]}
    out_by_reg = {b["bindPoint"]: b["name"] for b in uv["outBuffers"]}
    sam_by_reg = {}
    for b in uv["textures"]:
        if b.get("samplerBindPoint", -1) >= 0:
            sam_by_reg[b["samplerBindPoint"]] = "sampler" + b["name"]
    for b in uv.get("builtinSamplers", []):
        sam_by_reg[b["bindPoint"]] = f"sampler_builtin_{b['bindPoint']}"

    strings = bytearray()
    str_at = {}

    def add_s(text: str) -> int:
        if text in str_at:
            return str_at[text]
        o = len(strings)
        str_at[text] = o
        strings.extend(text.encode("utf-8") + b"\x00")
        return o

    binds, cb_list = [], []
    for reg in sorted(cbs_used):
        cb = cb_by_reg.get(reg, {"name": "$Globals", "byteSize": cbs_used[reg] * 16, "params": []})
        cb_list.append((reg, cb))
        binds.append((cb["name"], 0, 0, 0, 0, reg, 1, 0))
    for reg in sorted(sams):
        nm = sam_by_reg.get(reg, f"sampler{reg}")
        binds.append((nm, 3, 0, 0, 0, reg, 1, 2 if sams[reg] == 1 else 0))
    for reg in sorted(texs):
        dim, ret = texs[reg]
        nm = tex_by_reg.get(reg) or in_by_reg.get(reg) or f"tex{reg}"
        binds.append((nm, 2, ret, SHEX_TO_RDEF_DIM.get(dim, 3), 0xFFFFFFFF, reg, 1, 0xC))
    for reg in sorted(srv_raw):
        nm = in_by_reg.get(reg, f"buf_raw_{reg}")
        binds.append((nm, 7, 6, 11, 0, reg, 1, 0))
    for reg in sorted(srv_struct):
        nm = in_by_reg.get(reg, f"buf_struct_{reg}")
        binds.append((nm, 5, 6, 1, srv_struct[reg], reg, 1, 0))
    for reg in sorted(uav_typed):
        dim, ret = uav_typed[reg]
        nm = out_by_reg.get(reg, f"uav_tex_{reg}")
        binds.append((nm, 4, ret, SHEX_TO_RDEF_DIM.get(dim, 3), 0xFFFFFFFF, reg, 1, 0xC))
    for reg in sorted(uav_raw):
        nm = out_by_reg.get(reg, f"uav_raw_{reg}")
        binds.append((nm, 8, 6, 11, 0, reg, 1, 0))
    for reg in sorted(uav_struct):
        nm = out_by_reg.get(reg, f"uav_struct_{reg}")
        binds.append((nm, 6, 6, 1, uav_struct[reg], reg, 1, 0))

    sm5 = maj >= 5
    var_words = 10 if sm5 else 6
    nvars = sum(len(cb.get("params", [])) for _, cb in cb_list)
    head = 28
    bind_off = head
    cb_off = bind_off + 32 * len(binds)
    var_off = cb_off + 24 * len(cb_list)
    type_off = var_off + 4 * var_words * nvars
    str_base = type_off + 16 * nvars
    target = minr | (maj << 8) | (0x4353 << 16)
    creator = add_s("pmunity")

    out = bytearray(
        struct.pack("<7I", len(cb_list), cb_off, len(binds), bind_off, target, 0, str_base + creator)
    )
    for nm, *rest in binds:
        out += struct.pack("<8I", str_base + add_s(nm), *rest)
    v = 0
    for _, cb in cb_list:
        params = cb.get("params", [])
        out += struct.pack(
            "<6I", str_base + add_s(cb["name"]), len(params), var_off + 4 * var_words * v, cb["byteSize"], 0, 0
        )
        v += len(params)
    types = bytearray()
    v = 0
    for _, cb in cb_list:
        for p in cb.get("params", []):
            cls, typ, sz, rows, cols, arr = var_layout(p)
            out += struct.pack(
                "<6I", str_base + add_s(p["name"]), p["offset"], sz, 2, type_off + 16 * v, 0
            )
            if sm5:
                out += struct.pack("<4I", 0xFFFFFFFF, 0, 0xFFFFFFFF, 0)
            types += struct.pack("<6HI", cls, typ, rows, cols, arr, 0, 0)
            v += 1
    out += types
    assert len(out) == str_base
    out += strings

    all_chs = [(b"RDEF", bytes(out))] + chunks
    hdr_sz = 32 + 4 * len(all_chs)
    offs, pos = [], hdr_sz
    for _, b in all_chs:
        offs.append(pos)
        pos += 8 + len(b)
    res = bytearray(b"DXBC" + b"\x00" * 16 + struct.pack("<III", 1, pos, len(all_chs)))
    for o in offs:
        res += struct.pack("<I", o)
    for fcc, b in all_chs:
        res += fcc + struct.pack("<I", len(b)) + b
    return bytes(res)


def fixup_glsl_and_sync_bindings(shader_name: str, glsl: str, uv: dict) -> str:
    # Strip pmhlslcc's #ifdef COMPUTE / #endif wrapper
    lines = glsl.splitlines()
    if lines and lines[0].strip() == "#ifdef COMPUTE":
        lines = lines[1:]
    if lines and lines[-1].strip() == "#endif":
        lines = lines[:-1]
    code = "\n".join(lines) + "\n"

    # Avoid hard failure on Mali/VirGL GLES 3.1/3.2 where GL_EXT_texture_buffer isn't advertised
    code = code.replace(
        "#extension GL_EXT_texture_buffer : require",
        "#ifdef GL_EXT_texture_buffer\n#extension GL_EXT_texture_buffer : enable\n#endif",
    )

    # Override image2D formats for known R8G8B8A8_UNorm RenderTextures
    for (sn, img_name), fmt in IMAGE_FORMAT_OVERRIDES.items():
        if sn == shader_name:
            code = re.sub(
                rf"(layout\s*\(\s*binding\s*=\s*\d+\s*,\s*)\w+(\s*\)\s*(?:highp|mediump|lowp)?\s*(?:readonly\s+|writeonly\s+)?uniform\s+\w*image\w*\s+{re.escape(img_name)}\b)",
                rf"\g<1>{fmt}\2",
                code,
            )

    # Extract actual emitted bindings from GLSL to synchronize Unity's ComputeShader metadata!
    # 1. UBOs: UNITY_BINDING(N) uniform Name {  OR  layout(binding = N, std140) uniform Name {
    ubo_bindings = {}
    for m in re.finditer(
        r"(?:UNITY_BINDING\s*\(\s*(\d+)\s*\)|layout\s*\([^)]*\bbinding\s*=\s*(\d+)[^)]*\))\s*uniform\s+(\w+)\s*\{",
        code,
    ):
        bp = int(m.group(1) if m.group(1) is not None else m.group(2))
        nm = m.group(3)
        ubo_bindings[nm] = (bp, nm)
        if nm == "CGlobals":
            ubo_bindings["$Globals"] = (bp, nm)

    # 2. SSBOs: layout(std430, binding = N) [readonly|writeonly] buffer Name {
    ssbo_bindings = {}
    for m in re.finditer(
        r"layout\s*\([^)]*\bbinding\s*=\s*(\d+)[^)]*\)\s*(?:readonly\s+|writeonly\s+)?buffer\s+(\w+)\s*\{",
        code,
    ):
        ssbo_bindings[m.group(2)] = int(m.group(1))

    # 3. Images: layout(binding=N, fmt) ... uniform image2D Name;
    img_bindings = {}
    for m in re.finditer(
        r"layout\s*\([^)]*\bbinding\s*=\s*(\d+)[^)]*\)\s*(?:highp\s+|mediump\s+|lowp\s+|readonly\s+|writeonly\s+|coherent\s+)*uniform\s+(?:highp\s+|mediump\s+|lowp\s+)?\w*image\w*\s+(\w+)\s*;",
        code,
    ):
        img_bindings[m.group(2)] = int(m.group(1))

    # 4. Textures/Samplers: UNITY_LOCATION(N) uniform ... sampler... Name;
    tex_bindings = {}
    for m in re.finditer(
        r"UNITY_LOCATION\s*\(\s*(\d+)\s*\)\s*uniform\s+(?:highp\s+|mediump\s+|lowp\s+)?\w*sampler\w*\s+(\w+)\s*;",
        code,
    ):
        tex_bindings[m.group(2)] = int(m.group(1))

    # Update Unity's metadata bindPoints & generatedName
    for b in uv.get("cbs", []):
        nm = b["name"]
        gl_nm = "CGlobals" if nm == "$Globals" else nm
        if nm in ubo_bindings:
            b["bindPoint"], b["generatedName"] = ubo_bindings[nm]
        elif gl_nm in ubo_bindings:
            b["bindPoint"], b["generatedName"] = ubo_bindings[gl_nm]

    kept_textures = []
    for b in uv.get("textures", []):
        nm = b["name"]
        if nm in tex_bindings:
            b["bindPoint"] = tex_bindings[nm]
            b["samplerBindPoint"] = tex_bindings[nm]
            b["generatedName"] = nm
            kept_textures.append(b)
    uv["textures"] = kept_textures
    # Unity 2022.3 GLES3 ComputeProgramGLES indexes builtinSamplers[tex_idx] in parallel with textures[]!
    # Leaving builtinSamplers shorter than textures causes SIGSEGV at CreateComputeProgram+0x8b8.
    bs = list(uv.get("builtinSamplers", []))
    while len(bs) < len(kept_textures):
        bp = kept_textures[len(bs)]["bindPoint"]
        bs.append({"sampler": 0xFFFFFFFF, "bindPoint": bp})
    uv["builtinSamplers"] = bs[: len(kept_textures)]

    for b in uv.get("inBuffers", []):
        nm = b["name"]
        if nm in ssbo_bindings:
            b["bindPoint"] = ssbo_bindings[nm]
            b["generatedName"] = nm
        elif nm in tex_bindings:
            b["bindPoint"] = tex_bindings[nm]
            b["generatedName"] = nm

    for b in uv.get("outBuffers", []):
        nm = b["name"]
        if nm in img_bindings:
            b["bindPoint"] = img_bindings[nm]
            b["generatedName"] = nm
        elif nm in ssbo_bindings:
            b["bindPoint"] = ssbo_bindings[nm]
            b["generatedName"] = nm

    return code


def translate_file(asset_path: str) -> tuple[int, int]:
    env = UnityPy.load(asset_path)
    shaders_converted = 0
    kernels_converted = 0
    for obj in env.objects:
        if obj.type.name != "ComputeShader":
            continue
        tree = obj.read_typetree()
        variants = tree.get("variants", [])
        # Remove any existing GLES3 variant so this script is idempotent
        variants = [v for v in variants if v.get("targetRenderer") != RENDERER_GLES3]
        d3d = next((v for v in variants if v.get("targetRenderer") == RENDERER_D3D11), None)
        if d3d is None:
            continue

        es = copy.deepcopy(d3d)
        es["targetRenderer"] = RENDERER_GLES3
        es["targetLevel"] = GLES_LEVEL_2022
        sname = tree.get("m_Name", "?")
        ok_all = True
        kcount = 0

        for k in es.get("kernels", []):
            for uv in k.get("uniqueVariants", []):
                dxbc = bytes(uv["code"])
                dxbc_rdef = build_rdef_cs(dxbc, d3d, uv)
                with tempfile.NamedTemporaryFile(suffix=".dxbc") as tf:
                    tf.write(dxbc_rdef)
                    tf.flush()
                    p = subprocess.run(
                        [PMHLSLCC, "-l", "es310", "-f", HLSLCC_CS_FLAGS, tf.name],
                        capture_output=True,
                        text=True,
                    )
                if p.returncode != 0 or "#version 310 es" not in p.stdout:
                    print(f"  [FAIL] {sname}::{k['name']}: rc={p.returncode} {p.stderr.strip()[:120]}")
                    ok_all = False
                    continue
                glsl = fixup_glsl_and_sync_bindings(sname, p.stdout, uv)
                # Unity GLES3 ComputeShader stores UTF-8 GLSL terminated with NUL byte
                uv["code"] = list(glsl.encode("utf-8") + b"\x00")
                kcount += 1

        if kcount > 0:
            # Insert in targetRenderer order (2022.1+)
            at = len(variants)
            for idx, v in enumerate(variants):
                if v.get("targetRenderer", 0) > RENDERER_GLES3:
                    at = idx
                    break
            variants.insert(at, es)
            tree["variants"] = variants
            obj.save_typetree(tree)
            shaders_converted += 1
            kernels_converted += kcount
            status = "OK" if ok_all else "PARTIAL"
            print(f"  [{status}] {os.path.basename(asset_path)} :: {sname} ({kcount} kernels)")

    if shaders_converted > 0:
        tmp_out = asset_path + ".tmp"
        with open(tmp_out, "wb") as f:
            f.write(env.file.save())
        os.replace(tmp_out, asset_path)
    return shaders_converted, kernels_converted


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("files", nargs="+", help=".assets files containing D3D11 ComputeShaders")
    args = ap.parse_args()
    tot_s, tot_k = 0, 0
    for fp in args.files:
        if not os.path.exists(fp):
            continue
        s, k = translate_file(fp)
        tot_s += s
        tot_k += k
    print(f"Done: translated {tot_s} ComputeShaders ({tot_k} kernels) to GLES 3.10.")


if __name__ == "__main__":
    main()
