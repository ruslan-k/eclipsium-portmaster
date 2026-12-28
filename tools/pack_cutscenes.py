#!/usr/bin/env python3
"""Pack Eclipsium's 5 Texture2DArray cutscenes (183 MiB ASTC 5x5 / 2,288 MiB raw R16G16B16A16)
into a seekable on-demand archive (cutscenes.pak) and replace each Texture2DArray in staged_data
with a tiny 5x5x1 (16-byte) ASTC 5x5 stub preserving exact m_Name.

Result:
  - Cuts 183.1 MiB from eclipsium.apk AND up to 183 MiB from Act 1 RAM + UMA VRAM
    (all 5 Texture2DArray cutscenes were pulled into Act 1's transitive asset graph!).
  - Active cutscene VRAM drops to 36 KiB (one persistent 320x180 ASTC 5x5 Texture2D
    streamed on demand by EclipsiumPort.CutsceneStreamer).
  - Supports both pre-compressed ASTC 5x5 assets (GF=132, fast <0.5s extract) and
    raw PC R16G16B16A16_UNorm assets (GF=24, encodes directly via astcenc).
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

MAGIC = b"CSPK"
VERSION = 1
GF_R16G16B16A16_UNORM = 24
GF_RGBA_ASTC5X5_UNORM = 132
STUB_ASTC5X5 = bytes(16)  # 1 ASTC 5x5 block (5x5x1)

DEFAULT_FILES = [
    "sharedassets1.assets",    # IntroCutsceneArr (1125 frames)
    "sharedassets80.assets",   # EndingCutsceneArr (1710 frames)
    "sharedassets189.assets",  # FireHandCutsceneArr (394 frames)
    "sharedassets198.assets",  # StigmataCutsceneArr (748 frames)
    "sharedassets341.assets",  # AxeCutsceneArr (1230 frames)
]


def make_tga_header(w: int, h: int) -> bytes:
    return struct.pack("<BBBHHBHHHHBB", 0, 0, 2, 0, 0, 0, 0, 0, w, h, 32, 0x28)


def encode_slice(args):
    idx, rgba8_bytes, w, h, quality, tmpdir, tga_hdr = args
    tga_path = os.path.join(tmpdir, f"c_{idx:04d}.tga")
    astc_path = os.path.join(tmpdir, f"c_{idx:04d}.astc")
    arr = np.frombuffer(rgba8_bytes, dtype=np.uint8).reshape((h, w, 4))
    bgra = arr[:, :, [2, 1, 0, 3]].tobytes()
    with open(tga_path, "wb") as f:
        f.write(tga_hdr)
        f.write(bgra)
    p = subprocess.run(
        [ASTCENC, "-cl", tga_path, astc_path, "5x5", quality, "-j", "1", "-silent"],
        capture_output=True,
    )
    os.unlink(tga_path)
    if p.returncode != 0:
        raise RuntimeError(f"astcenc slice {idx} failed: {p.stderr.decode('utf-8', 'replace')}")
    with open(astc_path, "rb") as f:
        raw = f.read()
    os.unlink(astc_path)
    if raw[:4] != b"\x13\xab\xa1\x5c":
        raise RuntimeError(f"bad astc magic on slice {idx}")
    return idx, raw[16:]


def extract_or_encode_astc5x5(tree: dict, quality: str, workers: int) -> tuple[int, int, int, int, bytes]:
    w = tree["m_Width"]
    h = tree["m_Height"]
    depth = tree["m_Depth"]
    fmt = tree["m_Format"]
    raw = bytes(tree["image data"])
    blocks_x = (w + 4) // 5
    blocks_y = (h + 4) // 5
    frame_bytes = blocks_x * blocks_y * 16

    if fmt == GF_RGBA_ASTC5X5_UNORM:
        if len(raw) != frame_bytes * depth:
            raise RuntimeError(f"{tree['m_Name']}: unexpected ASTC5x5 size {len(raw)} != {frame_bytes * depth}")
        return w, h, depth, frame_bytes, raw

    if fmt == GF_R16G16B16A16_UNORM:
        expected = w * h * 8 * depth
        if len(raw) != expected:
            raise RuntimeError(f"{tree['m_Name']}: unexpected R16G16B16A16 size {len(raw)} != {expected}")
        t0 = time.time()
        arr16 = np.frombuffer(raw, dtype=np.uint16).reshape((depth, h * w * 4))
        arr8 = (arr16 >> 8).astype(np.uint8)
        tga_hdr = make_tga_header(w, h)
        out_buf = bytearray(frame_bytes * depth)
        with tempfile.TemporaryDirectory(prefix="astc_cs_") as tmpdir:
            tasks = [(i, arr8[i].tobytes(), w, h, quality, tmpdir, tga_hdr) for i in range(depth)]
            with ThreadPoolExecutor(max_workers=workers) as ex:
                for idx, sl in ex.map(encode_slice, tasks):
                    if len(sl) != frame_bytes:
                        raise RuntimeError(f"slice {idx} len {len(sl)} != {frame_bytes}")
                    off = idx * frame_bytes
                    out_buf[off : off + frame_bytes] = sl
        print(f"    encoded {tree['m_Name']} ({w}x{h}x{depth}) -> ASTC 5x5 in {time.time() - t0:.1f}s")
        return w, h, depth, frame_bytes, bytes(out_buf)

    raise RuntimeError(f"{tree['m_Name']}: unsupported Texture2DArray GraphicsFormat={fmt}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", help="Optional raw source Eclipsium_Data dir (if staged_data already stubbed)")
    ap.add_argument("--staged", required=True, help="staged_data directory to stub Texture2DArray assets in-place")
    ap.add_argument("--pak", required=True, help="Output path for cutscenes.pak")
    ap.add_argument("--quality", default="-fast")
    ap.add_argument("--workers", type=int, default=os.cpu_count() or 8)
    ap.add_argument("files", nargs="*", help="Asset filenames (default: the 5 cutscene sharedassets)")
    args = ap.parse_args()

    targets = args.files or DEFAULT_FILES
    entries = []  # (name, w, h, depth, frame_bytes, payload_bytes)
    stubbed = 0

    for fn in targets:
        staged_p = os.path.join(args.staged, fn)
        if not os.path.exists(staged_p):
            print(f"  [missing] {staged_p}", file=sys.stderr)
            continue

        env = UnityPy.load(staged_p)
        changed = False
        for obj in env.objects:
            if obj.type.name != "Texture2DArray":
                continue
            tree = obj.read_typetree()
            name = tree["m_Name"]
            depth = tree["m_Depth"]

            # If already stubbed in staged_data and --src was given, read full cutscene from --src
            if depth <= 1 and args.src:
                src_env = UnityPy.load(os.path.join(args.src, fn))
                src_tree = None
                for so in src_env.objects:
                    if so.type.name == "Texture2DArray":
                        st = so.read_typetree()
                        if st["m_Name"] == name:
                            src_tree = st
                            break
                if src_tree is None:
                    raise RuntimeError(f"Could not find {name} in {args.src}/{fn}")
                w, h, depth, fbytes, payload = extract_or_encode_astc5x5(src_tree, args.quality, args.workers)
            elif depth <= 1:
                raise RuntimeError(f"{fn}::{name} is already stubbed (depth={depth}); pass --src <Eclipsium_Data>")
            else:
                w, h, depth, fbytes, payload = extract_or_encode_astc5x5(tree, args.quality, args.workers)

            entries.append((name, w, h, depth, fbytes, payload))
            print(f"  [pack] {fn} :: {name} ({w}x{h}x{depth}, {len(payload)/1048576:.2f} MiB) -> 5x5x1 stub (16 B)")

            # Replace with 5x5x1 ASTC 5x5 stub preserving m_Name
            tree["m_Width"] = 5
            tree["m_Height"] = 5
            tree["m_Depth"] = 1
            tree["m_MipCount"] = 1
            tree["m_Format"] = GF_RGBA_ASTC5X5_UNORM
            tree["m_DataSize"] = len(STUB_ASTC5X5)
            tree["m_IsReadable"] = False
            tree["image data"] = STUB_ASTC5X5
            sd = tree.get("m_StreamData")
            if sd:
                sd["offset"] = 0
                sd["size"] = 0
                sd["path"] = ""
            obj.save_typetree(tree)
            changed = True
            stubbed += 1

        if changed:
            tmp_out = staged_p + ".tmp"
            with open(tmp_out, "wb") as f:
                f.write(env.file.save())
            os.replace(tmp_out, staged_p)

    if not entries:
        raise RuntimeError("No Texture2DArray cutscenes found to pack!")

    # Build header + index table
    # Header: magic(4s), version(u4), entry_count(u4), reserved(u4) = 16 bytes
    # Entry:  name_len(u2), name(utf8), width(u4), height(u4), frame_count(u4), frame_bytes(u4), data_offset(u8)
    hdr_size = 16
    idx_size = sum(2 + len(e[0].encode("utf-8")) + 4 + 4 + 4 + 4 + 8 for e in entries)
    data_start = (hdr_size + idx_size + 4095) & ~4095

    offsets = []
    cur = data_start
    for _, _, _, _, _, payload in entries:
        offsets.append(cur)
        cur = (cur + len(payload) + 4095) & ~4095

    idx_buf = bytearray()
    for (name, w, h, depth, fbytes, _), off in zip(entries, offsets):
        nb = name.encode("utf-8")
        idx_buf += struct.pack("<H", len(nb))
        idx_buf += nb
        idx_buf += struct.pack("<IIIIQ", w, h, depth, fbytes, off)

    os.makedirs(os.path.dirname(os.path.abspath(args.pak)), exist_ok=True)
    tmp_pak = args.pak + ".tmp"
    with open(tmp_pak, "wb") as f_out:
        f_out.write(struct.pack("<4sIII", MAGIC, VERSION, len(entries), 0))
        f_out.write(idx_buf)
        f_out.write(b"\x00" * (data_start - hdr_size - len(idx_buf)))
        for (_, _, _, _, _, payload), off in zip(entries, offsets):
            pos = f_out.tell()
            if pos < off:
                f_out.write(b"\x00" * (off - pos))
            f_out.write(payload)
    os.replace(tmp_pak, args.pak)
    total_frames = sum(e[3] for e in entries)
    print(f"Wrote {args.pak}: {os.path.getsize(args.pak)/1048576:.2f} MiB ({len(entries)} cutscenes, {total_frames} frames, {stubbed} stubs written)")


if __name__ == "__main__":
    main()
