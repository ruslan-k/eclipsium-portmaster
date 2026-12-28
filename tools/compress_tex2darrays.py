#!/usr/bin/env python3
"""Compress Eclipsium's giant uncompressed R16G16B16A16_UNorm (m_Format=24) Texture2DArray
cutscene assets into hardware ASTC 5x5 UNorm (GraphicsFormat=132, m_IsReadable=False).

320x180 divides evenly by 5x5 (64x36 blocks = 36,864 bytes/frame vs 460,800 bytes/frame = 12.5x smaller!),
shrinking the 5 cutscenes from 2,288 MiB (and ~1.5 GiB peak RAM+VRAM) down to ~183 MiB with zero CPU copy.
"""
import argparse
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import UnityPy

ASTCENC = (
    os.environ.get("ASTCENC")
    or shutil.which("astcenc-avx2")
    or shutil.which("astcenc-sse4.1")
    or shutil.which("astcenc")
    or "astcenc"
)
# Unity 2022.3 UnityEngine.Experimental.Rendering.GraphicsFormat
GF_R16G16B16A16_UNORM = 24
GF_RGBA_ASTC4X4_UNORM = 130
GF_RGBA_ASTC5X5_UNORM = 132
GF_RGBA_ASTC6X6_UNORM = 134

BLOCK_TO_GF = {
    "4x4": (4, 4, GF_RGBA_ASTC4X4_UNORM),
    "5x5": (5, 5, GF_RGBA_ASTC5X5_UNORM),
    "6x6": (6, 6, GF_RGBA_ASTC6X6_UNORM),
}


def make_tga_header(w: int, h: int) -> bytes:
    # Uncompressed 32-bit BGRA TGA with top-left descriptor (0x28): Unity Texture2DArray raw pixels
    # are already bottom-up (row 0 = bottom), and astcenc maps top-left TGA row 0 directly into
    # ASTC block row 0 (OpenGL bottom) without flipping vertically.
    return struct.pack("<BBBHHBHHHHBB", 0, 0, 2, 0, 0, 0, 0, 0, w, h, 32, 0x28)


def encode_slice(args):
    idx, rgba8_bytes, w, h, block_str, quality, tmpdir, tga_hdr = args
    tga_path = os.path.join(tmpdir, f"s_{idx:04d}.tga")
    astc_path = os.path.join(tmpdir, f"s_{idx:04d}.astc")
    # Convert RGBA8 -> BGRA8 for TGA using numpy (zero copy reshape)
    arr = np.frombuffer(rgba8_bytes, dtype=np.uint8).reshape((h, w, 4))
    bgra = arr[:, :, [2, 1, 0, 3]].tobytes()
    with open(tga_path, "wb") as f:
        f.write(tga_hdr)
        f.write(bgra)
    p = subprocess.run(
        [ASTCENC, "-cl", tga_path, astc_path, block_str, quality, "-j", "1", "-silent"],
        capture_output=True,
    )
    os.unlink(tga_path)
    if p.returncode != 0:
        raise RuntimeError(f"astcenc slice {idx} failed: {p.stderr.decode('utf-8', 'replace')}")
    with open(astc_path, "rb") as f:
        raw = f.read()
    os.unlink(astc_path)
    # Strip 16-byte .astc file header
    if raw[:4] != b"\x13\xab\xa1\x5c":
        raise RuntimeError(f"bad astc magic on slice {idx}")
    return idx, raw[16:]


def process_asset(src_path: str, dst_path: str, block_str: str, quality: str, workers: int) -> int:
    bx, by, gf_target = BLOCK_TO_GF[block_str]
    env = UnityPy.load(src_path)
    changed = 0
    for obj in env.objects:
        if obj.type.name != "Texture2DArray":
            continue
        tree = obj.read_typetree()
        fmt = tree.get("m_Format")
        if fmt != GF_R16G16B16A16_UNORM:
            print(f"  [skip] {os.path.basename(src_path)}::{tree.get('m_Name')} fmt={fmt}")
            continue
        w = tree["m_Width"]
        h = tree["m_Height"]
        depth = tree["m_Depth"]
        mips = tree["m_MipCount"]
        name = tree["m_Name"]
        raw = bytes(tree["image data"])
        slice_bytes_in = w * h * 8
        expected_in = slice_bytes_in * depth
        if mips != 1 or len(raw) != expected_in:
            print(f"  [skip] {name}: mips={mips} len={len(raw)} expected={expected_in}")
            continue

        t0 = time.time()
        # Downsample 16-bit UNorm (little-endian uint16 -> high byte = exact 8-bit value!)
        # Recall Eclipsium stores 8-bit pixels duplicated (0x0404 -> 0x04).
        arr16 = np.frombuffer(raw, dtype=np.uint16).reshape((depth, h * w * 4))
        arr8 = (arr16 >> 8).astype(np.uint8)
        tga_hdr = make_tga_header(w, h)
        blocks_x = (w + bx - 1) // bx
        blocks_y = (h + by - 1) // by
        slice_bytes_out = blocks_x * blocks_y * 16

        out_buf = bytearray(slice_bytes_out * depth)
        with tempfile.TemporaryDirectory(prefix="astc_arr_") as tmpdir:
            tasks = [
                (i, arr8[i].tobytes(), w, h, block_str, quality, tmpdir, tga_hdr)
                for i in range(depth)
            ]
            with ThreadPoolExecutor(max_workers=workers) as ex:
                for idx, astc_slice in ex.map(encode_slice, tasks):
                    if len(astc_slice) != slice_bytes_out:
                        raise RuntimeError(f"slice {idx} len {len(astc_slice)} != {slice_bytes_out}")
                    off = idx * slice_bytes_out
                    out_buf[off : off + slice_bytes_out] = astc_slice

        tree["m_Format"] = gf_target
        tree["m_DataSize"] = len(out_buf)
        tree["m_IsReadable"] = False
        tree["image data"] = bytes(out_buf)
        obj.save_typetree(tree)
        changed += 1
        dt = time.time() - t0
        print(
            f"  [OK] {os.path.basename(src_path)} :: {name} ({w}x{h}x{depth}): "
            f"{len(raw)/1048576:.1f} MiB -> {len(out_buf)/1048576:.1f} MiB "
            f"(ASTC {block_str} GF={gf_target}, {dt:.1f}s)"
        )

    if changed:
        os.makedirs(os.path.dirname(dst_path), exist_ok=True)
        # Write via temp file then atomic replace (never mutate hardlinks!)
        tmp_out = dst_path + ".tmp"
        with open(tmp_out, "wb") as f:
            f.write(env.file.save())
        os.replace(tmp_out, dst_path)
    return changed


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", required=True, help="Source Eclipsium_Data directory")
    ap.add_argument("--out", required=True, help="Output directory for compressed .assets files")
    ap.add_argument("--block", default="5x5", choices=sorted(BLOCK_TO_GF.keys()))
    ap.add_argument("--quality", default="-fast")
    ap.add_argument("--workers", type=int, default=os.cpu_count() or 8)
    ap.add_argument("files", nargs="*", help="Asset filenames (default: the 5 cutscene sharedassets)")
    args = ap.parse_args()

    targets = args.files or [
        "sharedassets1.assets",
        "sharedassets80.assets",
        "sharedassets189.assets",
        "sharedassets198.assets",
        "sharedassets341.assets",
    ]
    total_changed = 0
    for fn in targets:
        sp = os.path.join(args.src, fn)
        dp = os.path.join(args.out, fn)
        if not os.path.exists(sp):
            print(f"  [missing] {sp}", file=sys.stderr)
            continue
        total_changed += process_asset(sp, dp, args.block, args.quality, args.workers)
    print(f"Done: compressed {total_changed} Texture2DArray assets into {args.out}")


if __name__ == "__main__":
    main()
