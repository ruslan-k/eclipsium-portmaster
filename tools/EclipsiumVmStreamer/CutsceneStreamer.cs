using System;
using System.Collections.Generic;
using System.IO;
using System.Text;
using UnityEngine;
using UnityEngine.UI;

namespace EclipsiumPort
{
    /// <summary>
    /// On-demand ASTC 5x5 320x180 cutscene frame streamer reading from cutscenes.pak.
    /// Replaces Unity's eager loading of all 5 Texture2DArray cutscenes (183 MiB VRAM/RAM)
    /// with a single persistent 320x180 ASTC 5x5 Texture2D (36 KiB VRAM).
    /// </summary>
    public static class CutsceneStreamer
    {
        private const uint Magic = 0x4B505343u; // "CSPK"

        private struct CutsceneEntry
        {
            public int Width;
            public int Height;
            public int FrameCount;
            public int FrameBytes;
            public long DataOffset;
        }

        private static bool _initialized;
        private static bool _available;
        private static FileStream _stream;
        private static Dictionary<string, CutsceneEntry> _entries;

        private static Texture2D _tex;
        private static Material _uiMat;
        private static int _texW;
        private static int _texH;
        private static byte[] _scratch;
        private static string _lastName;
        private static int _lastFrame = -2;

        private static void EnsureInit()
        {
            if (_initialized) return;
            _initialized = true;

            string pakPath = FindPakPath();
            if (pakPath == null)
            {
                Debug.LogWarning("[CutsceneStreamer] cutscenes.pak not found; using embedded Texture2DArray fallback");
                return;
            }

            try
            {
                _stream = new FileStream(pakPath, FileMode.Open, FileAccess.Read, FileShare.Read, 4096);
                using (var br = new BinaryReader(_stream, Encoding.UTF8, leaveOpen: true))
                {
                    uint magic = br.ReadUInt32();
                    uint ver = br.ReadUInt32();
                    uint count = br.ReadUInt32();
                    br.ReadUInt32(); // reserved

                    if (magic != Magic || ver != 1u || count == 0u || count > 256u)
                    {
                        Debug.LogError("[CutsceneStreamer] Invalid cutscenes.pak header: magic=0x" + magic.ToString("X8") + " ver=" + ver + " count=" + count);
                        _stream.Dispose();
                        _stream = null;
                        return;
                    }

                    _entries = new Dictionary<string, CutsceneEntry>((int)count, StringComparer.Ordinal);
                    int totalFrames = 0;
                    for (uint i = 0; i < count; i++)
                    {
                        ushort nlen = br.ReadUInt16();
                        byte[] nb = br.ReadBytes(nlen);
                        string name = Encoding.UTF8.GetString(nb);
                        var e = new CutsceneEntry
                        {
                            Width = (int)br.ReadUInt32(),
                            Height = (int)br.ReadUInt32(),
                            FrameCount = (int)br.ReadUInt32(),
                            FrameBytes = (int)br.ReadUInt32(),
                            DataOffset = br.ReadInt64(),
                        };
                        _entries[name] = e;
                        totalFrames += e.FrameCount;
                    }
                    _available = true;
                    Debug.Log("[CutsceneStreamer] Ready: " + count + " cutscenes, " + totalFrames + " frames (" + pakPath + ")");
                }
            }
            catch (Exception ex)
            {
                Debug.LogError("[CutsceneStreamer] Failed to open " + pakPath + ": " + ex);
                if (_stream != null) { _stream.Dispose(); _stream = null; }
            }
        }

        private static string FindPakPath()
        {
            string[] candidates = new string[]
            {
                Path.Combine(Directory.GetCurrentDirectory(), "cutscenes.pak"),
                Path.Combine(Application.persistentDataPath, "..", "..", "cutscenes.pak"),
                Path.Combine(Application.persistentDataPath, "..", "cutscenes.pak"),
                Path.Combine(Application.dataPath, "..", "cutscenes.pak"),
                "/storage/roms/ports/eclipsium/cutscenes.pak",
                "/mnt/SDCARD/Roms/PORTS/eclipsium/cutscenes.pak",
                "/roms/ports/eclipsium/cutscenes.pak",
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

        public static bool HasCutscene(Texture2DArray arr)
        {
            if (arr == null) return false;
            if (!_initialized) EnsureInit();
            return _available && _entries.ContainsKey(arr.name);
        }

        public static int GetFrameCount(Texture2DArray arr)
        {
            if (arr == null) return 0;
            if (!_initialized) EnsureInit();
            if (_available && _entries.TryGetValue(arr.name, out CutsceneEntry e))
                return e.FrameCount;
            return arr.depth;
        }

        public static Material ApplyFrame(RawImage display, Material fallbackMat, Texture2DArray arr, int frameIndex)
        {
            if (arr == null || !HasCutscene(arr))
                return fallbackMat;

            Texture2D tex = GetFrame(arr, frameIndex);
            if (display == null)
                return fallbackMat;

            if (_uiMat == null)
            {
                Material baseMat = display.defaultMaterial;
                if (baseMat != null)
                {
                    _uiMat = new Material(baseMat);
                    _uiMat.name = "Cutscene_Stream_Mat";
                    _uiMat.hideFlags = HideFlags.DontUnloadUnusedAsset | HideFlags.DontSave;
                }
            }

            if (_uiMat != null && display.material != _uiMat)
                display.material = _uiMat;
            if (display.texture != tex)
                display.texture = tex;

            return _uiMat != null ? _uiMat : fallbackMat;
        }

        public static void OnEndCutscene(RawImage display)
        {
            if (display != null && display.texture == _tex)
                display.texture = null;
        }

        public static Texture2D GetFrame(Texture2DArray arr, int frameIndex)
        {
            if (arr == null) return null;
            if (!_initialized) EnsureInit();
            if (!_available || !_entries.TryGetValue(arr.name, out CutsceneEntry e))
                return null;

            if (frameIndex < 0) frameIndex = 0;
            if (frameIndex >= e.FrameCount) frameIndex = e.FrameCount - 1;

            if (_tex == null || _texW != e.Width || _texH != e.Height)
            {
                if (_tex != null) UnityEngine.Object.Destroy(_tex);
                // UI/Default RawImage in Linear color space expects sRGB textures (linear: false)
                // so the GPU decodes sRGB -> linear on sample before sRGB swapchain present.
                _tex = new Texture2D(e.Width, e.Height, TextureFormat.ASTC_5x5, false, false);
                _tex.name = "Cutscene_Stream_Tex";
                _tex.filterMode = FilterMode.Point;
                _tex.wrapMode = TextureWrapMode.Clamp;
                _tex.hideFlags = HideFlags.DontUnloadUnusedAsset | HideFlags.DontSave;
                _texW = e.Width;
                _texH = e.Height;
                _lastFrame = -2;
                _lastName = null;
            }

            if (_lastFrame == frameIndex && _lastName == arr.name)
                return _tex;

            if (_scratch == null || _scratch.Length < e.FrameBytes)
                _scratch = new byte[e.FrameBytes];

            try
            {
                _stream.Seek(e.DataOffset + (long)frameIndex * e.FrameBytes, SeekOrigin.Begin);
                int read = 0;
                while (read < e.FrameBytes)
                {
                    int n = _stream.Read(_scratch, read, e.FrameBytes - read);
                    if (n <= 0) break;
                    read += n;
                }
                if (read == e.FrameBytes)
                {
                    _tex.LoadRawTextureData(_scratch);
                    _tex.Apply(false, false);
                    _lastName = arr.name;
                    _lastFrame = frameIndex;
                }
            }
            catch (Exception ex)
            {
                Debug.LogError("[CutsceneStreamer] Read " + arr.name + " frame " + frameIndex + " failed: " + ex.Message);
            }
            return _tex;
        }
    }
}
