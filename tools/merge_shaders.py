#!/usr/bin/env python3
"""Merge converted Shader objects (and only Shader objects) from src_dir into dst_dir.

Preserves all ASTC textures, Texture2DArrays, ComputeShaders, and compacted vmframes assets
already staged in dst_dir while replacing Shader objects with freshly translated GLES3 blobs.
"""
import os
import sys
import glob
import UnityPy


def merge_dir(src_dir: str, dst_dir: str) -> None:
    files = sorted(glob.glob(os.path.join(src_dir, "*.assets")))
    extra = os.path.join(src_dir, "Resources", "unity_builtin_extra")
    if os.path.exists(extra):
        files.append(extra)
    total_shaders = 0
    total_files = 0
    for src_path in files:
        rel = os.path.relpath(src_path, src_dir)
        if rel.endswith((".resS", ".resource")):
            continue
        dst_path = os.path.join(dst_dir, rel)
        if not os.path.exists(dst_path):
            continue
        env_src = UnityPy.load(src_path)
        src_shaders = {}
        for o in env_src.objects:
            if o.type.name == "Shader":
                src_shaders[o.path_id] = o.get_raw_data()
        if not src_shaders:
            continue

        env_dst = UnityPy.load(dst_path)
        replaced = 0
        for o in env_dst.objects:
            if o.type.name == "Shader" and o.path_id in src_shaders:
                o.set_raw_data(src_shaders[o.path_id])
                replaced += 1
        if replaced:
            sf = list(env_dst.files.values())[0]
            tmp = dst_path + ".tmp"
            with open(tmp, "wb") as f:
                f.write(sf.save())
            os.replace(tmp, dst_path)
            total_shaders += replaced
            total_files += 1
            print(f"[merge_shaders] {rel}: merged {replaced} shaders")
    print(f"[merge_shaders] Done: {total_shaders} shaders across {total_files} files")


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit("Usage: merge_shaders.py <src_converted_shaders_dir> <dst_staged_data_dir>")
    merge_dir(sys.argv[1], sys.argv[2])
