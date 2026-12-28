using System;
using System.Collections.Generic;
using System.IO;
using System.Text;
using UnityEngine;

namespace EclipsiumPort
{
    /// <summary>
    /// On-demand ASTC 6x6 320x180 viewmodel frame streamer reading from vmframes.pak.
    /// Replaces Unity's eager loading of all 12,915 viewmodel frames (339 MiB Mali VRAM /
    /// 3.0 GiB VirGL RGBA8) with two persistent GPU Texture2Ds (Right + Left hand = 52 KiB).
    /// </summary>
    public static class VmFrameStreamer
    {
        private const int FrameWidth = 320;
        private const int FrameHeight = 180;
        private const int FrameBytes = 25920; // ASTC 6x6 320x180 mip0

        private static bool _initialized;
        private static bool _available;
        private static FileStream _stream;
        private static long _dataOffset;
        private static int _frameCount;
        private static Dictionary<string, int[]> _sequences;

        private static readonly Texture2D[] _slotTex = new Texture2D[2];
        private static readonly int[] _lastFrameId = new int[] { -2, -2 };
        private static readonly byte[] _scratch = new byte[FrameBytes];

        private static void EnsureInit()
        {
            if (_initialized) return;
            _initialized = true;

            string pakPath = FindPakPath();
            if (pakPath == null)
            {
                Debug.LogError("[VmFrameStreamer] vmframes.pak not found!");
                return;
            }

            try
            {
                _stream = new FileStream(pakPath, FileMode.Open, FileAccess.Read, FileShare.Read, 4096);
                using (var br = new BinaryReader(_stream, Encoding.UTF8, leaveOpen: true))
                {
                    uint magic = br.ReadUInt32();
                    uint ver = br.ReadUInt32();
                    uint fsize = br.ReadUInt32();
                    uint nFrames = br.ReadUInt32();
                    uint nSeqs = br.ReadUInt32();
                    long dataOff = br.ReadInt64();

                    if (magic != 0x4B464D56u || ver != 1u || fsize != FrameBytes)
                    {
                        Debug.LogError("[VmFrameStreamer] Invalid vmframes.pak header: magic=0x" + magic.ToString("X8") + " ver=" + ver + " fsize=" + fsize);
                        _stream.Dispose();
                        _stream = null;
                        return;
                    }

                    _frameCount = (int)nFrames;
                    _dataOffset = dataOff;
                    _sequences = new Dictionary<string, int[]>((int)nSeqs, StringComparer.Ordinal);

                    for (uint s = 0; s < nSeqs; s++)
                    {
                        ushort klen = br.ReadUInt16();
                        byte[] kb = br.ReadBytes(klen);
                        string key = Encoding.UTF8.GetString(kb);
                        int cnt = br.ReadInt32();
                        int[] fids = new int[cnt];
                        for (int i = 0; i < cnt; i++)
                            fids[i] = br.ReadInt32();
                        _sequences[key] = fids;
                    }
                }
                _available = true;
                Debug.Log("[VmFrameStreamer] Ready: " + _frameCount + " frames, " + _sequences.Count + " sequences (" + pakPath + ")");
            }
            catch (Exception ex)
            {
                Debug.LogError("[VmFrameStreamer] Failed to open " + pakPath + ": " + ex);
                if (_stream != null) { _stream.Dispose(); _stream = null; }
            }
        }

        private static string FindPakPath()
        {
            string[] candidates = new string[]
            {
                Path.Combine(Directory.GetCurrentDirectory(), "vmframes.pak"),
                Path.Combine(Application.persistentDataPath, "..", "..", "vmframes.pak"),
                Path.Combine(Application.persistentDataPath, "..", "vmframes.pak"),
                Path.Combine(Application.dataPath, "..", "vmframes.pak"),
                "/storage/roms/ports/eclipsium/vmframes.pak",
                "/mnt/SDCARD/Roms/PORTS/eclipsium/vmframes.pak",
                "/roms/ports/eclipsium/vmframes.pak",
            };
            for (int i = 0; i < candidates.Length; i++)
            {
                try
                {
                    if (!string.IsNullOrEmpty(candidates[i]) && File.Exists(candidates[i]))
                        return Path.GetFullPath(candidates[i]);
                }
                catch { }
            }
            return null;
        }

        public static Texture2D Resolve(
            Texture2D orig,
            UnityEngine.Object animObj,
            UnityEngine.Object skinObj,
            int animIndex,
            int frameIndex,
            int hand,
            bool useSkin)
        {
            if (orig != null) return orig;
            if (!_initialized) EnsureInit();
            if (!_available) return null;

            int frameId = -1;
            int[] fids;
            if (useSkin && skinObj != null)
            {
                string skey = "S:" + skinObj.name + ":" + animIndex;
                if (_sequences.TryGetValue(skey, out fids) && frameIndex >= 0 && frameIndex < fids.Length)
                    frameId = fids[frameIndex];
            }
            if (frameId < 0 && animObj != null)
            {
                string akey = "A:" + animObj.name;
                if (_sequences.TryGetValue(akey, out fids) && frameIndex >= 0 && frameIndex < fids.Length)
                    frameId = fids[frameIndex];
            }
            if (frameId < 0 || frameId >= _frameCount)
                return null;

            int slot = (hand == 1) ? 1 : 0;
            Texture2D tex = _slotTex[slot];
            if (tex == null)
            {
                tex = new Texture2D(FrameWidth, FrameHeight, TextureFormat.ASTC_6x6, false, false);
                tex.name = (slot == 0) ? "VM_Stream_Right" : "VM_Stream_Left";
                tex.filterMode = FilterMode.Point;
                tex.wrapMode = TextureWrapMode.Repeat;
                tex.hideFlags = HideFlags.DontUnloadUnusedAsset | HideFlags.DontSave;
                _slotTex[slot] = tex;
                _lastFrameId[slot] = -2;
            }

            if (_lastFrameId[slot] == frameId)
                return tex;

            try
            {
                _stream.Seek(_dataOffset + (long)frameId * FrameBytes, SeekOrigin.Begin);
                int read = 0;
                while (read < FrameBytes)
                {
                    int n = _stream.Read(_scratch, read, FrameBytes - read);
                    if (n <= 0) break;
                    read += n;
                }
                if (read == FrameBytes)
                {
                    tex.LoadRawTextureData(_scratch);
                    tex.Apply(false, false);
                    _lastFrameId[slot] = frameId;
                }
            }
            catch (Exception ex)
            {
                Debug.LogError("[VmFrameStreamer] Read frame " + frameId + " failed: " + ex.Message);
            }
            return tex;
        }
    }
}
