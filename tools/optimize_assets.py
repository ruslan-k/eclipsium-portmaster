#!/usr/bin/env python3
"""
Apply zero-quality-loss Unity asset optimizations to Eclipsium's globalgamemanagers:
1. --hdr32: Switch GraphicsSettings Tier1..3 CameraHDRMode from FP16 (1) to R11G11B10 (2).
2. --no-warn-stacktrace: Disable Mono script stack-trace unwinding for Log and Warning.
3. --native-res: Ensure PlayerSettings.defaultIsNativeResolution is True.
"""
import argparse
import os
import sys
import UnityPy


def patch_globalgamemanagers(path: str, hdr32: bool, no_warn_stacktrace: bool, native_res: bool) -> None:
    env = UnityPy.load(path)
    changed = False

    for obj in env.objects:
        tname = obj.type.name
        if hdr32 and tname == "GraphicsSettings":
            tree = obj.read_typetree()
            mod = False
            for tier_key in ("m_TierSettings_Tier1", "m_TierSettings_Tier2", "m_TierSettings_Tier3"):
                ts = tree.get(tier_key)
                if isinstance(ts, dict) and ts.get("hdrMode") != 2:
                    old = ts.get("hdrMode")
                    ts["hdrMode"] = 2
                    print(f"[optimize_assets] {tier_key}.hdrMode: {old} -> 2 (R11G11B10)")
                    mod = True
            if mod:
                obj.save_typetree(tree)
                changed = True
        elif (no_warn_stacktrace or native_res) and tname == "PlayerSettings":
            tree = obj.read_typetree()
            mod = False
            if no_warn_stacktrace:
                st = tree.get("m_StackTraceTypes")
                if isinstance(st, list) and len(st) >= 5:
                    new_st = list(st)
                    new_st[2] = 0
                    new_st[3] = 0
                    if new_st != st:
                        tree["m_StackTraceTypes"] = new_st
                        print(f"[optimize_assets] PlayerSettings.m_StackTraceTypes: {st} -> {new_st}")
                        mod = True
            if native_res and tree.get("defaultIsNativeResolution") is False:
                tree["defaultIsNativeResolution"] = True
                print("[optimize_assets] PlayerSettings.defaultIsNativeResolution: False -> True")
                mod = True
            if mod:
                obj.save_typetree(tree)
                changed = True

    if changed:
        tmp = path + ".tmp"
        with open(tmp, "wb") as f:
            f.write(env.file.save())
        os.replace(tmp, path)
        print(f"[optimize_assets] Updated {path}")
    else:
        print(f"[optimize_assets] {path}: already up to date")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("globalgamemanagers", help="Path to staged globalgamemanagers")
    ap.add_argument("--hdr32", action="store_true")
    ap.add_argument("--no-warn-stacktrace", action="store_true")
    ap.add_argument("--native-res", action="store_true")
    args = ap.parse_args()
    patch_globalgamemanagers(args.globalgamemanagers, args.hdr32, args.no_warn_stacktrace, args.native_res)
    return 0


if __name__ == "__main__":
    sys.exit(main())
