#!/usr/bin/env python3
"""Transcode desktop DXT1/DXT5/RGB24 Cubemap assets in Unity staged_data to hardware ASTC 6x6
(TextureFormat=50) capped at max_dim (default 256px) with full mip chains.

Background:
  `pmu convert --steps textures` converts Texture2D assets but leaves Cubemap assets untouched.
  Eclipsium ships 10 desktop DXT1/DXT5/RGB24 Cubemaps (including 2048x2048 DarkStormSDR2,
  1024x1024 RoomShadeXYZ, 1024x1024 RoomShadeInverted, 1024x1024 Cubemap_Kloofendal) which
  Mali GLES lacks native S3TC support for — forcing Unity to software-decompress them into
  ~245 MiB of uncompressed RGBA8 VRAM + CPU staging buffers during Act 1 loading!
  Transcoding them to <=256px hardware ASTC 6x6 shrinks all 10 cubemaps to ~2.5 MiB total
  with zero software decompression and crisp reflections at 320x180.
"""
import argparse
import glob
import math
import os
import shutil
import struct
import subprocess
import tempfile
import time

import numpy as np
from PIL import Image
import texture2ddecoder
import UnityPy

ASTCENC = (
    os.environ.get("ASTCENC")
    or shutil.which("astcenc-avx2")
    or shutil.which("astcenc-sse4.1")
    or shutil.which("astcenc")
    or "astcenc"
)

TF_RGB24 = 3
TF_RGBA32 = 4
TF_DXT1 = 10
TF_DXT5 = 12
TF_ASTC_6X6 = 50


def make_tga_header(w: int, h: int) -> bytes:
    # 32-bit BGRA TGA, top-left origin (0x28): Unity bottom-up row 0 maps directly to OpenGL row 0
    return struct.pack("<BBBHHBHHHHBB", 0, 0, 2, 0, 0, 0, 0, 0, w, h, 32, 0x28)


def mip_size_in(w: int, h: int, fmt: int) -> int:
    if fmt == TF_DXT1:
        return ((w + 3) // 4) * ((h + 3) // 4) * 8
    if fmt == TF_DXT5:
        return ((w + 3) // 4) * ((h + 3) // 4) * 16
    if fmt == TF_RGB24:
        return w * h * 3
    if fmt == TF_RGBA32:
        return w * h * 4
    raise ValueError(f"Unsupported input format {fmt}")


def decode_mip0_bgra(raw_face: bytes, w: int, h: int, fmt: int) -> bytes:
    mip0_len = mip_size_in(w, h, fmt)
    chunk = raw_face[:mip0_len]
    if fmt == TF_DXT1:
        return texture2ddecoder.decode_bc1(chunk, w, h)
    if fmt == TF_DXT5:
        return texture2ddecoder.decode_bc3(chunk, w, h)
    if fmt == TF_RGB24:
        arr = np.frombuffer(chunk, dtype=np.uint8).reshape((h, w, 3))
        bgra = np.empty((h, w, 4), dtype=np.uint8)
        bgra[:, :, 0] = arr[:, :, 2]
        bgra[:, :, 1] = arr[:, :, 1]
        bgra[:, :, 2] = arr[:, :, 0]
        bgra[:, :, 3] = 255
        return bgra.tobytes()
    if fmt == TF_RGBA32:
        arr = np.frombuffer(chunk, dtype=np.uint8).reshape((h, w, 4))
        return arr[:, :, [2, 1, 0, 3]].tobytes()
    raise ValueError(f"Unsupported format {fmt}")


def encode_astc6x6(bgra_bytes: bytes, w: int, h: int, srgb: bool, quality: str, tmpdir: str, tag: str) -> bytes:
    tga_p = os.path.join(tmpdir, f"{tag}.tga")
    astc_p = os.path.join(tmpdir, f"{tag}.astc")
    with open(tga_p, "wb") as f:
        f.write(make_tga_header(w, h))
        f.write(bgra_bytes)
    mode = "-cs" if srgb else "-cl"
    p = subprocess.run(
        [ASTCENC, mode, tga_p, astc_p, "6x6", quality, "-j", "1", "-silent"],
        capture_output=True,
    )
    os.unlink(tga_p)
    if p.returncode != 0:
        raise RuntimeError(f"astcenc failed on {tag} ({w}x{h}): {p.stderr.decode('utf-8', 'replace')}")
    with open(astc_p, "rb") as f:
        out = f.read()
    os.unlink(astc_p)
    if out[:4] != b"\x13\xab\xa1\x5c":
        raise RuntimeError(f"bad astc magic on {tag}")
    expected = ((w + 5) // 6) * ((h + 5) // 6) * 16
    payload = out[16:]
    if len(payload) != expected:
        raise RuntimeError(f"astc len {len(payload)} != {expected} for {w}x{h}")
    return payload


def read_cubemap_bytes(staged_dir: str, tree: dict) -> bytes:
    sd = tree.get("m_StreamData") or {}
    if sd.get("size", 0) > 0 and sd.get("path"):
        res_name = os.path.basename(sd["path"])
        res_path = os.path.join(staged_dir, res_name)
        with open(res_path, "rb") as f:
            f.seek(sd["offset"])
            data = f.read(sd["size"])
        if len(data) != sd["size"]:
            raise RuntimeError(f"Short resS read for {tree['m_Name']}: {len(data)} != {sd['size']}")
        return data
    return bytes(tree.get("image data", b""))


def process_staged(staged_dir: str, max_dim: int, quality: str) -> int:
    converted = 0
    saved_vram = 0
    for asset_path in sorted(glob.glob(os.path.join(staged_dir, "*.assets"))):
        env = UnityPy.load(asset_path)
        changed = False
        for obj in env.objects:
            if obj.type.name != "Cubemap":
                continue
            tree = obj.read_typetree()
            fmt = tree.get("m_TextureFormat", -1)
            if fmt not in (TF_DXT1, TF_DXT5, TF_RGB24):
                continue
            w = tree["m_Width"]
            h = tree["m_Height"]
            cnt = tree.get("m_ImageCount", 6)
            if cnt != 6:
                continue
            name = tree.get("m_Name", "?")
            srgb = bool(tree.get("m_ColorSpace", 1) == 1)
            raw = read_cubemap_bytes(staged_dir, tree)
            face_in_bytes = len(raw) // 6
            if face_in_bytes * 6 != len(raw) or face_in_bytes == 0:
                print(f"  [skip] {os.path.basename(asset_path)}::{name} unexpected len={len(raw)}")
                continue

            # Target dimensions capped at max_dim (power of 2)
            tw = min(w, max_dim)
            th = min(h, max_dim)
            mips_out = int(math.floor(math.log2(max(tw, th)))) + 1 if tree.get("m_MipCount", 1) > 1 else 1

            t0 = time.time()
            all_faces = bytearray()
            per_face_out = 0
            with tempfile.TemporaryDirectory(prefix="astc_cm_") as tmpdir:
                for face in range(6):
                    face_raw = raw[face * face_in_bytes : (face + 1) * face_in_bytes]
                    bgra0 = decode_mip0_bgra(face_raw, w, h, fmt)
                    # Decode BGRA into PIL RGBA image (preserves bottom-up orientation consistently)
                    img = Image.frombytes("RGBA", (w, h), bgra0, "raw", "BGRA")
                    if (tw, th) != (w, h):
                        img = img.resize((tw, th), Image.Resampling.LANCZOS)

                    face_buf = bytearray()
                    mw, mh = tw, th
                    for mip in range(mips_out):
                        mimg = img if mip == 0 else img.resize((mw, mh), Image.Resampling.LANCZOS)
                        # Convert RGBA -> BGRA for TGA
                        arr = np.asarray(mimg, dtype=np.uint8)
                        mbgra = arr[:, :, [2, 1, 0, 3]].tobytes()
                        face_buf += encode_astc6x6(mbgra, mw, mh, srgb, quality, tmpdir, f"f{face}_m{mip}")
                        mw = max(1, mw // 2)
                        mh = max(1, mh // 2)

                    if face == 0:
                        per_face_out = len(face_buf)
                    all_faces += face_buf

            old_rgba_vram = int(w * h * 4 * 6 * (1.333 if tree.get("m_MipCount", 1) > 1 else 1.0))
            saved_vram += max(0, old_rgba_vram - len(all_faces))

            tree["m_Width"] = tw
            tree["m_Height"] = th
            tree["m_CompleteImageSize"] = per_face_out
            tree["m_MipsStripped"] = 0
            tree["m_TextureFormat"] = TF_ASTC_6X6
            tree["m_MipCount"] = mips_out
            tree["m_IsReadable"] = False
            tree["image data"] = bytes(all_faces)
            sd = tree.get("m_StreamData")
            if sd:
                sd["offset"] = 0
                sd["size"] = 0
                sd["path"] = ""
            obj.save_typetree(tree)
            changed = True
            converted += 1
            print(
                f"  [OK] {os.path.basename(asset_path)} :: {name}: "
                f"{w}x{h}x6 fmt={fmt} ({old_rgba_vram/1048576:.1f} MiB Mali RGBA8) -> "
                f"{tw}x{th}x6 ASTC 6x6 ({len(all_faces)/1048576:.2f} MiB, {mips_out} mips, {time.time()-t0:.1f}s)"
            )

        if changed:
            tmp_out = asset_path + ".tmp"
            with open(tmp_out, "wb") as f:
                f.write(env.file.save())
            os.replace(tmp_out, asset_path)

    print(f"Done: converted {converted} Cubemaps to ASTC 6x6 (est. Mali VRAM saved: {saved_vram/1048576:.1f} MiB)")
    return converted


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--staged", required=True, help="staged_data directory")
    ap.add_argument("--max-dim", type=int, default=256, help="Max cubemap face width/height (default 256)")
    ap.add_argument("--quality", default="-fast")
    args = ap.parse_args()
    process_staged(args.staged, args.max_dim, args.quality)


if __name__ == "__main__":
    main()
