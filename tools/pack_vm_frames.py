#!/usr/bin/env python3
"""Extract Eclipsium's 12,915 320x180 ASTC 6x6 first-person viewmodel animation frames from
resources.assets + resources.assets.resS into a seekable on-demand pack (vmframes.pak),
null out their PPtr<Texture2D> entries inside ViewmodelAnimation & ViewmodelAnimationSkin
(preserving exact array lengths), and compact resources.assets.resS (348 MiB -> ~28 MiB).

Result:
  - Resources.Load<ViewmodelIndex>("ViewmodelIndex") loads in <5 ms instead of uploading
    12,915 Texture2Ds at once (339 MiB Mali VRAM / 3.0 GiB VirGL software-decoded RGBA8).
  - Active VRAM for all viewmodel animations drops to ~52 KiB (two persistent 320x180 ASTC 6x6
    Texture2D buffers — Left + Right hand — streamed on demand by EclipsiumVmStreamer).
"""
import argparse
import os
import struct
import sys

import UnityPy

EXPECTED_FRAME_SIZE = 25920  # 320x180 ASTC 6x6 mip0 = 54x30x16 bytes
MAGIC = b"VMFK"
VERSION = 1


def peek_mb(raw: bytes):
    pos = 16  # PPtr m_GameObject (12) + m_Enabled (1) + align3
    sc_fid, sc_pid = struct.unpack_from("<iq", raw, pos)
    pos += 12
    nlen = struct.unpack_from("<i", raw, pos)[0]
    pos += 4
    name = raw[pos : pos + nlen].decode("utf-8", "replace")
    pos += (nlen + 3) & ~3
    return sc_fid, sc_pid, name, pos


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--staged", required=True, help="staged_data directory containing resources.assets & globalgamemanagers.assets")
    ap.add_argument("--pak", required=True, help="Output path for vmframes.pak")
    args = ap.parse_args()

    ggm_path = os.path.join(args.staged, "globalgamemanagers.assets")
    res_path = os.path.join(args.staged, "resources.assets")
    ress_path = os.path.join(args.staged, "resources.assets.resS")

    env_g = UnityPy.load(ggm_path)
    gf = list(env_g.files.values())[0]
    vm_scripts = {}
    for o in gf.objects.values():
        if o.type.name == "MonoScript":
            d = o.read()
            if d.m_ClassName in ("ViewmodelAnimation", "ViewmodelAnimationSkin"):
                vm_scripts[o.path_id] = d.m_ClassName
    assert len(vm_scripts) == 2, f"Expected 2 VM MonoScripts, got {vm_scripts}"

    env_r = UnityPy.load(res_path)
    rf = list(env_r.files.values())[0]
    ggm_fid = [i + 1 for i, e in enumerate(rf.externals) if "globalgamemanagers.assets" in e.path][0]

    # 1. Index all Texture2D stream offsets in resources.assets
    tex_stream = {}
    for o in rf.objects.values():
        if o.type.name == "Texture2D":
            d = o.read()
            sd = d.m_StreamData
            if sd and sd.size > 0 and "resources.assets.resS" in sd.path:
                tex_stream[o.path_id] = (d.m_Width, d.m_Height, int(d.m_TextureFormat), sd.offset, sd.size)

    # 2. Scan all ViewmodelAnimation and ViewmodelAnimationSkin MonoBehaviours,
    #    collect unique frame PathIDs, and zero out their PPtrs in-place.
    pid_to_fid = {}
    ordered_pids = []
    seqs = []  # (key_str, [frame_id, ...])
    mb_patched = 0
    total_nullified = 0

    for o in rf.objects.values():
        if o.type.name != "MonoBehaviour":
            continue
        raw = bytearray(o.get_raw_data())
        sc_fid, sc_pid, name, pos = peek_mb(raw)
        cname = vm_scripts.get(sc_pid) if sc_fid == ggm_fid else None

        if cname == "ViewmodelAnimation":
            cnt = struct.unpack_from("<i", raw, pos)[0]
            pos += 4
            fids = []
            for _ in range(cnt):
                fid, pid = struct.unpack_from("<iq", raw, pos)
                if fid == 0 and pid != 0:
                    info = tex_stream.get(pid)
                    if info is None or info[:3] != (320, 180, 50) or info[4] != EXPECTED_FRAME_SIZE:
                        raise RuntimeError(f"Unexpected VM frame in {name}: pid={pid} info={info}")
                    if pid not in pid_to_fid:
                        pid_to_fid[pid] = len(ordered_pids)
                        ordered_pids.append(pid)
                    fids.append(pid_to_fid[pid])
                    # Zero PPtr (fileID=0, pathID=0) preserving array length
                    struct.pack_into("<iq", raw, pos, 0, 0)
                    total_nullified += 1
                else:
                    fids.append(-1)
                pos += 12
            seqs.append((f"A:{name}", fids))
            o.set_raw_data(bytes(raw))
            mb_patched += 1

        elif cname == "ViewmodelAnimationSkin":
            vm_idx, rcnt = struct.unpack_from("<ii", raw, pos)
            pos += 8
            for r_idx in range(rcnt):
                fcnt = struct.unpack_from("<i", raw, pos)[0]
                pos += 4
                fids = []
                for _ in range(fcnt):
                    fid, pid = struct.unpack_from("<iq", raw, pos)
                    if fid == 0 and pid != 0:
                        info = tex_stream.get(pid)
                        if info is None or info[:3] != (320, 180, 50) or info[4] != EXPECTED_FRAME_SIZE:
                            raise RuntimeError(f"Unexpected skin VM frame in {name}[{r_idx}]: pid={pid} info={info}")
                        if pid not in pid_to_fid:
                            pid_to_fid[pid] = len(ordered_pids)
                            ordered_pids.append(pid)
                        fids.append(pid_to_fid[pid])
                        struct.pack_into("<iq", raw, pos, 0, 0)
                        total_nullified += 1
                    else:
                        fids.append(-1)
                    pos += 12
                if fcnt > 0:
                    seqs.append((f"S:{name}:{r_idx}", fids))
            o.set_raw_data(bytes(raw))
            mb_patched += 1

    if not ordered_pids:
        raise RuntimeError("No VM frames found — was pack_vm_frames.py already run on this staged_data?")

    vm_pids = set(ordered_pids)
    print(f"Found {len(ordered_pids)} unique VM frames across {len(seqs)} sequences ({mb_patched} MonoBehaviours, {total_nullified} PPtrs nullified)")

    # 3. Write vmframes.pak
    idx_buf = bytearray()
    for key, fids in seqs:
        kb = key.encode("utf-8")
        idx_buf += struct.pack("<H", len(kb))
        idx_buf += kb
        idx_buf += struct.pack("<I", len(fids))
        idx_buf += struct.pack(f"<{len(fids)}i", *fids)

    hdr_size = 28  # 4 + 4 + 4 + 4 + 4 + 8
    data_off = (hdr_size + len(idx_buf) + 4095) & ~4095

    os.makedirs(os.path.dirname(os.path.abspath(args.pak)), exist_ok=True)
    tmp_pak = args.pak + ".tmp"
    with open(ress_path, "rb") as f_in, open(tmp_pak, "wb") as f_out:
        f_out.write(struct.pack("<4sIIIIQ", MAGIC, VERSION, EXPECTED_FRAME_SIZE, len(ordered_pids), len(seqs), data_off))
        f_out.write(idx_buf)
        f_out.write(b"\x00" * (data_off - hdr_size - len(idx_buf)))
        for pid in ordered_pids:
            _, _, _, off, sz = tex_stream[pid]
            f_in.seek(off)
            chunk = f_in.read(sz)
            if len(chunk) != EXPECTED_FRAME_SIZE:
                raise RuntimeError(f"Short read for pid={pid}: {len(chunk)}")
            f_out.write(chunk)
    os.replace(tmp_pak, args.pak)
    print(f"Wrote {args.pak}: {os.path.getsize(args.pak)/1048576:.1f} MiB (index {len(idx_buf)/1024:.1f} KiB, dataOff={data_off})")

    # 4. Compact resources.assets.resS (keeping only non-VM Texture2D, Mesh, Cubemap payloads)
    tmp_ress = ress_path + ".tmp"
    compacted_objs = 0
    zeroed_vm_objs = 0
    with open(ress_path, "rb") as f_in, open(tmp_ress, "wb") as f_out:
        for o in rf.objects.values():
            tname = o.type.name
            if tname == "Texture2D" and o.path_id in vm_pids:
                tree = o.read_typetree()
                sd = tree.get("m_StreamData")
                if sd:
                    sd["offset"] = 0
                    sd["size"] = 0
                    sd["path"] = ""
                tree["m_CompleteImageSize"] = 0
                tree["image data"] = b""
                o.save_typetree(tree)
                zeroed_vm_objs += 1
            elif tname in ("Texture2D", "Mesh", "Cubemap"):
                raw = o.get_raw_data()
                if b"resources.assets.resS" not in raw:
                    continue
                tree = o.read_typetree()
                sd = tree.get("m_StreamData")
                if sd and sd.get("size", 0) > 0 and "resources.assets.resS" in sd.get("path", ""):
                    old_off = sd["offset"]
                    sz = sd["size"]
                    # Align to 16 bytes
                    cur = f_out.tell()
                    pad = (16 - (cur & 15)) & 15
                    if pad:
                        f_out.write(b"\x00" * pad)
                    new_off = f_out.tell()
                    f_in.seek(old_off)
                    blob = f_in.read(sz)
                    if len(blob) != sz:
                        raise RuntimeError(f"Short resS read for {tname} pid={o.path_id}")
                    f_out.write(blob)
                    sd["offset"] = new_off
                    o.save_typetree(tree)
                    compacted_objs += 1

    old_ress_mb = os.path.getsize(ress_path) / 1048576
    new_ress_mb = os.path.getsize(tmp_ress) / 1048576
    # Atomic replace breaks any hardlink cleanly!
    os.replace(tmp_ress, ress_path)

    tmp_res = res_path + ".tmp"
    with open(tmp_res, "wb") as f:
        f.write(rf.save())
    os.replace(tmp_res, res_path)
    print(f"Compacted resources.assets.resS: {old_ress_mb:.1f} MiB -> {new_ress_mb:.1f} MiB "
          f"({compacted_objs} kept objects, {zeroed_vm_objs} VM Texture2Ds detached)")


if __name__ == "__main__":
    main()
