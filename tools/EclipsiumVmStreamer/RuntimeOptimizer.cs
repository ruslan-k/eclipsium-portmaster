using System;
using System.Collections.Generic;
using System.Reflection;
using UnityEngine;
using UnityEngine.Rendering;
using UnityEngine.SceneManagement;

namespace EclipsiumPort
{
    /// <summary>
    /// High-impact, visual-parity runtime optimizer for Eclipsium on ARM64 handhelds:
    /// 1. Disables empty OverlayCamera when no active Layer 17 renderers exist (O(k) cached tracking),
    ///    and strips redundant shadows/post-processing/depth/color passes from OverlayCamera & OutPutCam.
    /// 2. Budgets dynamic shadow casters: skips 6-face Point cubemap shadows (-700+ draws/light while
    ///    preserving full Forward+ Point lighting), caps Spot shadows to the nearest 1 active Spot light
    ///    within 8.5m, and suppresses distant outdoor Directional sun shadows indoors in Hospital.
    /// 3. Assigns non-collider, non-script small decoration props on Layer 0 to unused Layers 29/30 with
    ///    spherical Camera.layerCullDistances (16m for <0.75m clutter, 28m for 0.75-1.8m props — sub-5px at 180p),
    ///    and disables shadow casting on sub-pixel decoration props (<0.86m diagonal).
    /// 4. Applies tight indoor farClipPlane (35m) in Hospital (behind-wall rooms 30-60m away culled natively)
    ///    and 450m outdoors, plus mobile URP Bloom (3 iterations, fast filtering).
    /// </summary>
    public sealed class RuntimeOptimizer : MonoBehaviour
    {
        private const int LayerSmallDeco = 29;
        private const int LayerMedDeco = 30;

        private static bool _installed;
        private static bool _lowRam;

        private struct TrackedLight
        {
            public Light Light;
            public LightShadows OrigShadows;
            public LightType Type;
        }

        private readonly List<TrackedLight> _shadowLights = new List<TrackedLight>(128);
        private readonly HashSet<int> _trackedLightIds = new HashSet<int>();
        private readonly List<Renderer> _layer17Renderers = new List<Renderer>(32);
        private readonly HashSet<int> _layer17Ids = new HashSet<int>();
        private readonly HashSet<int> _processedScenes = new HashSet<int>();

        private Camera _mainCam;
        private Camera _overlayCam;
        private bool _overlayCleared;
        private float _nextLightTick;
        private float _nextCamTick;
        private int _lastOverlayCount = -1;
        private int _lastActiveShadowLights = -1;
        private bool _loggedHospitalStats;

        // Cached reflection for URP UniversalAdditionalCameraData, Bloom, DecalProjector, and Physics Collider
        private static Type _uacdType;
        private static PropertyInfo _uacdRenderShadows;
        private static PropertyInfo _uacdRenderPost;
        private static PropertyInfo _uacdReqDepth;
        private static PropertyInfo _uacdReqColor;
        private static Type _decalProjType;
        private static PropertyInfo _decalDrawDist;
        private static Type _colliderType;
        private static bool _reflInit;

        [RuntimeInitializeOnLoadMethod(RuntimeInitializeLoadType.AfterSceneLoad)]
        public static void EnsureInitialized()
        {
            if (_installed) return;
            _installed = true;
            _lowRam = SystemInfo.systemMemorySize < 1800;

            // Lower desktop Ultra defaults (lodBias=2.0, skinWeights=Unlimited, maxDeltaTime=0.333s)
            // so all 3,008 LODGroups use handheld-appropriate LODs and PhysX avoids multi-step hitch spirals.
            QualitySettings.lodBias = _lowRam ? 0.45f : 0.65f;
            QualitySettings.skinWeights = SkinWeights.TwoBones;
            Time.maximumDeltaTime = 0.05f;

            var go = new GameObject("EclipsiumRuntimeOptimizer");
            DontDestroyOnLoad(go);
            go.hideFlags = HideFlags.HideAndDontSave;
            go.AddComponent<RuntimeOptimizer>();
            Debug.Log("[EclipsiumOpt] RuntimeOptimizer initialized (sysMem=" + SystemInfo.systemMemorySize +
                      " MB, lowRam=" + _lowRam + ", lodBias=" + QualitySettings.lodBias + ")");
        }

        private static void InitReflection()
        {
            if (_reflInit) return;
            _reflInit = true;
            try
            {
                _uacdType = Type.GetType("UnityEngine.Rendering.Universal.UniversalAdditionalCameraData, Unity.RenderPipelines.Universal.Runtime");
                _decalProjType = Type.GetType("UnityEngine.Rendering.Universal.DecalProjector, Unity.RenderPipelines.Universal.Runtime");
                _colliderType = Type.GetType("UnityEngine.Collider, UnityEngine.PhysicsModule");
                if (_uacdType != null)
                {
                    _uacdRenderShadows = _uacdType.GetProperty("renderShadows");
                    _uacdRenderPost = _uacdType.GetProperty("renderPostProcessing");
                    _uacdReqDepth = _uacdType.GetProperty("requiresDepthOption");
                    _uacdReqColor = _uacdType.GetProperty("requiresColorOption");
                }
                if (_decalProjType != null)
                {
                    _decalDrawDist = _decalProjType.GetProperty("drawDistance");
                }
            }
            catch { }
        }

        private void OnEnable()
        {
            InitReflection();
            SceneManager.sceneLoaded += OnSceneLoaded;
            int count = SceneManager.sceneCount;
            for (int i = 0; i < count; i++)
                ProcessScene(SceneManager.GetSceneAt(i));
            RefreshCameras();
            OptimizeVolumes();
        }

        private void OnDisable()
        {
            SceneManager.sceneLoaded -= OnSceneLoaded;
        }

        private void OnSceneLoaded(Scene scene, LoadSceneMode mode)
        {
            ProcessScene(scene);
            RefreshCameras();
            OptimizeVolumes();
            _nextLightTick = 0f;
            _nextCamTick = 0f;
        }

        private static float GetApproxDiagSq(MeshRenderer mr)
        {
            Vector3 sz = mr.bounds.size;
            if (sz.sqrMagnitude > 0.0001f) return sz.sqrMagnitude;
            MeshFilter mf = mr.GetComponent<MeshFilter>();
            if (mf != null && mf.sharedMesh != null)
            {
                Vector3 ls = Vector3.Scale(mf.sharedMesh.bounds.size, mr.transform.lossyScale);
                return ls.sqrMagnitude;
            }
            return 999f;
        }

        private void ProcessScene(Scene scene)
        {
            if (!scene.IsValid() || !scene.isLoaded) return;
            if (!_processedScenes.Add(scene.handle)) return;

            string sname = scene.name ?? "";
            bool isDeco = sname.IndexOf("Decoration", StringComparison.OrdinalIgnoreCase) >= 0;
            bool isBeauty = sname.IndexOf("BeautyPass", StringComparison.OrdinalIgnoreCase) >= 0
                         || sname.IndexOf("BeatyPass", StringComparison.OrdinalIgnoreCase) >= 0
                         || sname.IndexOf("Beautypass", StringComparison.OrdinalIgnoreCase) >= 0;

            GameObject[] roots = scene.GetRootGameObjects();

            // 1. Register all shadow-casting lights, Layer 17 renderers, and fix SG_ShadowCaster -> ShadowsOnly
            //    (SG_ShadowCaster has no DepthOnly pass; without DepthPriming its opaque pass would draw solid white)
            int fixedShadowCasters = 0;
            for (int r = 0; r < roots.Length; r++)
            {
                GameObject root = roots[r];
                if (root == null) continue;

                Light[] lights = root.GetComponentsInChildren<Light>(true);
                for (int i = 0; i < lights.Length; i++)
                {
                    Light l = lights[i];
                    if (l == null || l.shadows == LightShadows.None) continue;
                    int id = l.GetInstanceID();
                    if (_trackedLightIds.Add(id))
                    {
                        _shadowLights.Add(new TrackedLight
                        {
                            Light = l,
                            OrigShadows = l.shadows,
                            Type = l.type
                        });
                    }
                    // Immediately disable 6-face Point cubemap shadows (keep Forward+ Point lighting!)
                    if (l.type == LightType.Point)
                        l.shadows = LightShadows.None;
                }

                Renderer[] rends = root.GetComponentsInChildren<Renderer>(true);
                for (int i = 0; i < rends.Length; i++)
                {
                    Renderer rd = rends[i];
                    if (rd == null) continue;
                    if (rd.gameObject.layer == 17)
                    {
                        if (_layer17Ids.Add(rd.GetInstanceID()))
                            _layer17Renderers.Add(rd);
                    }
                    if (rd.shadowCastingMode != ShadowCastingMode.ShadowsOnly)
                    {
                        Material sm = rd.sharedMaterial;
                        if (sm != null && sm.shader != null &&
                            sm.shader.name == "Shader Graphs/SG_ShadowCaster")
                        {
                            rd.shadowCastingMode = ShadowCastingMode.ShadowsOnly;
                            fixedShadowCasters++;
                        }
                    }
                }
                if (_decalProjType != null && _decalDrawDist != null)
                {
                    float maxDecalDist = _lowRam ? 18f : 25f;
                    Component[] decals = root.GetComponentsInChildren(_decalProjType, true);
                    for (int i = 0; i < decals.Length; i++)
                    {
                        try
                        {
                            object cur = _decalDrawDist.GetValue(decals[i], null);
                            if (cur is float f && f > maxDecalDist)
                                _decalDrawDist.SetValue(decals[i], maxDecalDist, null);
                        }
                        catch { }
                    }
                }
            }
            if (fixedShadowCasters > 0)
            {
                Debug.Log("[EclipsiumOpt] Scene " + sname + ": SG_ShadowCaster -> ShadowsOnly (" + fixedShadowCasters + ")");
            }

            // 2. Prune sub-pixel decoration shadows & assign pure visual Layer-0 decoration props to Layers 29/30
            if (isDeco || isBeauty)
            {
                int prunedShadows = 0;
                int movedSmall = 0;
                int movedMed = 0;
                int totalMr = 0;

                for (int r = 0; r < roots.Length; r++)
                {
                    GameObject root = roots[r];
                    if (root == null) continue;
                    MeshRenderer[] mrs = root.GetComponentsInChildren<MeshRenderer>(true);
                    totalMr += mrs.Length;
                    for (int i = 0; i < mrs.Length; i++)
                    {
                        MeshRenderer mr = mrs[i];
                        if (mr == null) continue;

                        if (isDeco)
                        {
                            float diagSq = GetApproxDiagSq(mr);

                            // Prune sub-pixel decoration shadow casters (keep ShadowsOnly blockers!)
                            if (mr.shadowCastingMode == ShadowCastingMode.On && diagSq < 1.2f)
                            {
                                mr.shadowCastingMode = ShadowCastingMode.Off;
                                prunedShadows++;
                            }

                            // Assign pure visual Layer-0 props (no Collider, no MonoBehaviour) to distance-culled layers
                            GameObject go = mr.gameObject;
                            if (go.layer == 0 && mr.shadowCastingMode != ShadowCastingMode.ShadowsOnly &&
                                diagSq < 3.24f && // diagonal < 1.8m
                                _colliderType != null && go.GetComponent(_colliderType) == null &&
                                go.GetComponent<MonoBehaviour>() == null)
                            {
                                if (diagSq < 0.5625f) // diagonal < 0.75m
                                {
                                    go.layer = LayerSmallDeco;
                                    movedSmall++;
                                }
                                else
                                {
                                    go.layer = LayerMedDeco;
                                    movedMed++;
                                }
                            }
                        }
                    }
                }

                if (prunedShadows > 0 || movedSmall > 0 || movedMed > 0 || totalMr > 100)
                {
                    Debug.Log("[EclipsiumOpt] Scene " + sname + ": mrs=" + totalMr +
                              ", prunedShadows=" + prunedShadows +
                              ", culledLayers(small=" + movedSmall + ", med=" + movedMed + ")");
                }
            }
        }

        private void ConfigureMainCamera(Camera c)
        {
            if (c == null) return;
            _mainCam = c;
            // Include our distance-culled decoration layers in Main Camera culling mask
            c.cullingMask |= (1 << LayerSmallDeco) | (1 << LayerMedDeco);
            float[] dists = c.layerCullDistances;
            if (dists == null || dists.Length != 32) dists = new float[32];
            dists[LayerSmallDeco] = _lowRam ? 12f : 16f;
            dists[LayerMedDeco] = _lowRam ? 20f : 28f;
            c.layerCullDistances = dists;
            c.layerCullSpherical = true;
            if (c.farClipPlane > 450f) c.farClipPlane = 450f;
        }

        private void RefreshCameras()
        {
            Camera[] cams = Camera.allCameras;
            for (int i = 0; i < cams.Length; i++)
            {
                Camera c = cams[i];
                if (c == null) continue;
                string cn = c.name;
                if (cn == "Main Camera")
                {
                    ConfigureMainCamera(c);
                }
                else if (cn == "OverlayCamera")
                {
                    _overlayCam = c;
                    StripCameraUacd(c);
                }
                else if (cn == "OutPutCam")
                {
                    StripCameraUacd(c);
                }
                else if (c.farClipPlane > 450f)
                {
                    c.farClipPlane = 450f;
                }
            }
        }

        private static void StripCameraUacd(Camera c)
        {
            if (_uacdType == null || c == null) return;
            try
            {
                Component uacd = c.GetComponent(_uacdType);
                if (uacd == null) return;
                if (_uacdRenderShadows != null) _uacdRenderShadows.SetValue(uacd, false, null);
                if (_uacdRenderPost != null) _uacdRenderPost.SetValue(uacd, false, null);
                // CameraOverrideOption.Off = 0
                if (_uacdReqDepth != null)
                {
                    object offVal = Enum.ToObject(_uacdReqDepth.PropertyType, 0);
                    _uacdReqDepth.SetValue(uacd, offVal, null);
                }
                if (_uacdReqColor != null)
                {
                    object offVal = Enum.ToObject(_uacdReqColor.PropertyType, 0);
                    _uacdReqColor.SetValue(uacd, offVal, null);
                }
            }
            catch { }
        }

        private static void OptimizeVolumes()
        {
            try
            {
                Type volType = Type.GetType("UnityEngine.Rendering.Volume, Unity.RenderPipelines.Core.Runtime");
                Type bloomType = Type.GetType("UnityEngine.Rendering.Universal.Bloom, Unity.RenderPipelines.Universal.Runtime");
                if (volType == null || bloomType == null) return;

                PropertyInfo profileProp = volType.GetProperty("sharedProfile");
                FieldInfo hqField = bloomType.GetField("highQualityFiltering");
                FieldInfo maxIterField = bloomType.GetField("maxIterations");
                if (profileProp == null) return;

                UnityEngine.Object[] vols = Resources.FindObjectsOfTypeAll(volType);
                for (int i = 0; i < vols.Length; i++)
                {
                    object prof = profileProp.GetValue(vols[i], null);
                    if (prof == null) continue;
                    FieldInfo compsF = prof.GetType().GetField("components");
                    if (compsF == null) continue;
                    var list = compsF.GetValue(prof) as System.Collections.IList;
                    if (list == null) continue;
                    for (int j = 0; j < list.Count; j++)
                    {
                        object comp = list[j];
                        if (comp != null && bloomType.IsInstanceOfType(comp))
                        {
                            if (hqField != null)
                            {
                                object p = hqField.GetValue(comp);
                                if (p != null) p.GetType().GetProperty("value")?.SetValue(p, false, null);
                            }
                            if (maxIterField != null)
                            {
                                object p = maxIterField.GetValue(comp);
                                if (p != null)
                                {
                                    var vp = p.GetType().GetProperty("value");
                                    if (vp != null && vp.GetValue(p, null) is int cur && cur > 3)
                                        vp.SetValue(p, 3, null);
                                }
                            }
                        }
                    }
                }
            }
            catch { }
        }

        private void Update()
        {
            float now = Time.unscaledTime;

            // 1. Toggle OverlayCamera only when active Layer 17 renderers exist (O(k) cached list)
            if (now >= _nextCamTick)
            {
                _nextCamTick = now + 0.25f;
                if (_mainCam == null || _overlayCam == null) RefreshCameras();
                UpdateOverlayCamera();
            }

            // 2. Dynamic shadow-casting light budget + indoor Hospital farClipPlane
            if (now >= _nextLightTick)
            {
                _nextLightTick = now + 0.2f;
                UpdateShadowLights();
            }
        }

        private void UpdateOverlayCamera()
        {
            if (_overlayCam == null) return;

            int active17 = 0;
            for (int i = _layer17Renderers.Count - 1; i >= 0; i--)
            {
                Renderer r = _layer17Renderers[i];
                if (r == null)
                {
                    _layer17Renderers.RemoveAt(i);
                    continue;
                }
                if (r.enabled && r.gameObject.activeInHierarchy && r.gameObject.layer == 17)
                {
                    active17++;
                }
            }

            if (active17 == 0)
            {
                if (_overlayCam.enabled)
                {
                    if (!_overlayCleared && _overlayCam.targetTexture != null)
                    {
                        RenderTexture prev = RenderTexture.active;
                        RenderTexture.active = _overlayCam.targetTexture;
                        GL.Clear(true, true, Color.clear);
                        RenderTexture.active = prev;
                        _overlayCleared = true;
                    }
                    _overlayCam.enabled = false;
                }
            }
            else
            {
                _overlayCleared = false;
                if (!_overlayCam.enabled) _overlayCam.enabled = true;
            }

            if (active17 != _lastOverlayCount)
            {
                _lastOverlayCount = active17;
                Debug.Log("[EclipsiumOpt] OverlayCamera layer17 tracked=" + _layer17Renderers.Count +
                          " active=" + active17 + " -> enabled=" + _overlayCam.enabled);
            }
        }

        private void UpdateShadowLights()
        {
            if (_mainCam == null) return;

            Vector3 camPos = _mainCam.transform.position;
            // Hospital hub sits around (3965, 9, 4005), ~5-6 km from outdoor worlds:
            // suppress distant outdoor Directional sun shadows indoors and clamp farClipPlane to 35m
            // (eliminates 544 behind-wall draws 30-60m away with zero visible change in indoor rooms).
            bool inHospital = (camPos.x > 3400f && camPos.x < 4500f && camPos.z > 3400f && camPos.z < 4500f);
            float wantFar = inHospital ? (_lowRam ? 28f : 35f) : (_lowRam ? 220f : 450f);
            if (Mathf.Abs(_mainCam.farClipPlane - wantFar) > 0.5f)
                _mainCam.farClipPlane = wantFar;

            if (_shadowLights.Count == 0) return;

            const float maxDistSq = 8.5f * 8.5f;
            int bestSpot = -1;
            float dBest = maxDistSq;
            int enabledShadows = 0;

            for (int i = _shadowLights.Count - 1; i >= 0; i--)
            {
                TrackedLight tl = _shadowLights[i];
                if (tl.Light == null)
                {
                    _shadowLights.RemoveAt(i);
                    continue;
                }
                if (tl.Type == LightType.Directional)
                {
                    LightShadows want = (_lowRam || inHospital) ? LightShadows.None : tl.OrigShadows;
                    if (tl.Light.shadows != want) tl.Light.shadows = want;
                    if (want != LightShadows.None) enabledShadows++;
                    continue;
                }
                // Skip 6-face Point cubemap shadows (700+ draws per light; Forward+ Point lighting stays active!)
                if (tl.Type != LightType.Spot || _lowRam || !tl.Light.enabled || !tl.Light.gameObject.activeInHierarchy)
                {
                    if (tl.Light.shadows != LightShadows.None) tl.Light.shadows = LightShadows.None;
                    continue;
                }
                float dsq = (tl.Light.transform.position - camPos).sqrMagnitude;
                float rLim = tl.Light.range + 2.0f;
                if (dsq > rLim * rLim) continue;
                if (dsq < dBest)
                {
                    dBest = dsq;
                    bestSpot = i;
                }
            }

            for (int i = 0; i < _shadowLights.Count; i++)
            {
                TrackedLight tl = _shadowLights[i];
                if (tl.Light == null || tl.Type != LightType.Spot) continue;
                LightShadows want = (!_lowRam && i == bestSpot) ? tl.OrigShadows : LightShadows.None;
                if (tl.Light.shadows != want) tl.Light.shadows = want;
                if (want != LightShadows.None) enabledShadows++;
            }

            if (enabledShadows != _lastActiveShadowLights || (inHospital && !_loggedHospitalStats))
            {
                _lastActiveShadowLights = enabledShadows;
                if (inHospital) _loggedHospitalStats = true;
                Debug.Log("[EclipsiumOpt] ShadowLights tracked=" + _shadowLights.Count +
                          " active=" + enabledShadows + " inHospital=" + inHospital +
                          " camPos=" + camPos.ToString("F1") + " farClip=" + _mainCam.farClipPlane);
            }
        }
    }
}
