using Mono.Cecil;
using Mono.Cecil.Cil;
using Mono.Cecil.Rocks;

// Surgical single-pass Mono.Cecil patcher for Eclipsium (Unity 2022.3.20f1 URP):
// 1. Unity.RenderPipelines.Universal.Runtime.dll:
//    a) DecalRendererFeature.GetTechnique(bool,bool,bool) -> ScreenSpace(2)/GBuffer(3) on GLES
//       (eliminates 3x/frame DBuffer error spam and restores URP decals on Mali GLES 3.1).
//    b) UniversalRenderPipelineAsset.CreatePipeline() -> preserve Forward+ (Light Layers &
//       Additional Light Shadows with URP_ZBinBuffer/urp_TileBuffer UBOs) and default DepthPrimingMode,
//       while tightening shadows (1-cascade hard shadows, 12m/512 atlas, SRP Batcher on); on <1800 MB RAM
//       handhelds (TrimUI Smart Pro S 1 GB) disable dynamic shadows and set globalTextureMipmapLimit = 2.
// 2. Unity.ResourceManager.dll:
//    AssetBundleRequestOptions.get_Crc() -> 0u (skip stale Windows CRC-32 checks on
//    Android-retargeted & ASTC-converted Addressables bundles inside eclipsium.apk).
// 3. Assembly-CSharp.dll:
//    a) Null-guard Mouse.current in MainMenuNavigation.UpdateNavigation & InGameMenuManager.UpdateNavigation.
//    b) Hook GrabsiumViewmodel.Step() -> EclipsiumPort.VmFrameStreamer.Resolve(...) for 52 KiB VRAM
//       on-demand streaming of all 12,915 viewmodel animation frames from vmframes.pak.
//    c) Silence offline Steam achievement error/stack-trace spam in AchievementsManager.Steam*.
//    d) Fix forward-removal index bug in SceneController.OnSceneLoaded (call list.Reverse() before RemoveAt).
//    e) Skip dead missing-shader passes (SG_FilmFX, SG_PrincessLight) in PPRenderFeature.

if (args.Length < 1 || !Directory.Exists(args[0]))
{
    Console.Error.WriteLine("Usage: EclipsiumPatcher <Managed-dir>");
    return 2;
}

string managedDir = Path.GetFullPath(args[0]);
var resolver = new DefaultAssemblyResolver();
resolver.AddSearchDirectory(managedDir);

ReaderParameters MakeRP() => new() { AssemblyResolver = resolver, ReadWrite = false, InMemory = true };

void SaveAsm(AssemblyDefinition asm, string path)
{
    string tmp = path + ".tmp";
    asm.Write(tmp);
    File.Move(tmp, path, overwrite: true);
}

// Load UnityEngine.CoreModule to import SystemInfo.get_systemMemorySize & QualitySettings.set_globalTextureMipmapLimit
using var coreAsm = AssemblyDefinition.ReadAssembly(Path.Combine(managedDir, "UnityEngine.CoreModule.dll"), MakeRP());
var sysInfoType = coreAsm.MainModule.GetType("UnityEngine.SystemInfo");
var getSysMemDef = sysInfoType.Methods.First(m => m.Name == "get_systemMemorySize" && m.Parameters.Count == 0);
var qualType = coreAsm.MainModule.GetType("UnityEngine.QualitySettings");
var setMipLimitDef = qualType.Methods.FirstOrDefault(m => m.Name == "set_globalTextureMipmapLimit")
                     ?? qualType.Methods.First(m => m.Name == "set_masterTextureLimit");

// 1. Unity.RenderPipelines.Universal.Runtime.dll
{
    string path = Path.Combine(managedDir, "Unity.RenderPipelines.Universal.Runtime.dll");
    using var asm = AssemblyDefinition.ReadAssembly(path, MakeRP());
    int patched = 0;

    // 1a. DecalRendererFeature.GetTechnique -> ScreenSpace/GBuffer
    var decalT = asm.MainModule.GetType("UnityEngine.Rendering.Universal.DecalRendererFeature");
    if (decalT != null)
    {
        foreach (var m in decalT.Methods)
        {
            if (m.Name == "GetTechnique" && m.Parameters.Count == 3 &&
                m.Parameters[0].ParameterType.FullName == "System.Boolean")
            {
                m.Body.Variables.Clear();
                m.Body.ExceptionHandlers.Clear();
                m.Body.Instructions.Clear();
                var il = m.Body.GetILProcessor();
                var gbuf = il.Create(OpCodes.Ldc_I4_3); // DecalTechnique.GBuffer
                il.Append(il.Create(OpCodes.Ldarg_1));
                il.Append(il.Create(OpCodes.Brtrue_S, gbuf));
                il.Append(il.Create(OpCodes.Ldc_I4_2)); // DecalTechnique.ScreenSpace
                il.Append(il.Create(OpCodes.Ret));
                il.Append(gbuf);
                il.Append(il.Create(OpCodes.Ret));
                patched++;
                Console.WriteLine("[EclipsiumPatcher] Patched DecalRendererFeature.GetTechnique -> ScreenSpace/GBuffer");
            }
        }
    }

    // 1b. UniversalRenderPipelineAsset.CreatePipeline() -> Handheld Mali-G52/G57 & 1GB TSPS optimizations
    //     Keep Forward+, DepthPrimingMode, and additional-light shadows ON (visual parity with PC Steam)
    //     while tightening shadowDistance (40m -> 12m), 1-cascade hard shadows, 512 atlas, SRP Batcher ON.
    //     On < 1800 MB RAM handhelds (TrimUI Smart Pro S 1 GB): disable main+additional shadows (saves
    //     shadow atlas VRAM & ~2,500 shadow draws/frame while Forward+ _LIGHT_LAYERS keeps room lighting
    //     faithful) and set globalTextureMipmapLimit = 2 (16x less mipmapped 3D texture VRAM).
    var urpaT = asm.MainModule.GetType("UnityEngine.Rendering.Universal.UniversalRenderPipelineAsset");
    var createPipe = urpaT?.Methods.FirstOrDefault(m => m.Name == "CreatePipeline" && m.Parameters.Count == 0);
    if (urpaT != null && createPipe != null && createPipe.HasBody)
    {
        var fMainShadows = urpaT.Fields.First(f => f.Name == "m_MainLightShadowsSupported");
        var fAddShadows = urpaT.Fields.First(f => f.Name == "m_AdditionalLightShadowsSupported");
        var fAddShRes = urpaT.Fields.First(f => f.Name == "m_AdditionalLightsShadowmapResolution");
        var fMainShRes = urpaT.Fields.First(f => f.Name == "m_MainLightShadowmapResolution");
        var fSoftShadows = urpaT.Fields.First(f => f.Name == "m_SoftShadowsSupported");
        var fCascades = urpaT.Fields.First(f => f.Name == "m_ShadowCascadeCount");
        var fShadowDist = urpaT.Fields.First(f => f.Name == "m_ShadowDistance");
        var fSrpBatcher = urpaT.Fields.First(f => f.Name == "m_UseSRPBatcher");

        var getSysMemRef = asm.MainModule.ImportReference(getSysMemDef);
        var setMipLimitRef = asm.MainModule.ImportReference(setMipLimitDef);

        createPipe.Body.SimplifyMacros();
        var il = createPipe.Body.GetILProcessor();
        var first = createPipe.Body.Instructions[0];

        var seq = new[]
        {
            il.Create(OpCodes.Ldarg_0), il.Create(OpCodes.Ldc_I4_1), il.Create(OpCodes.Stfld, fAddShadows),
            il.Create(OpCodes.Ldarg_0), il.Create(OpCodes.Ldc_I4, 512), il.Create(OpCodes.Stfld, fAddShRes),
            il.Create(OpCodes.Ldarg_0), il.Create(OpCodes.Ldc_I4, 512), il.Create(OpCodes.Stfld, fMainShRes),
            il.Create(OpCodes.Ldarg_0), il.Create(OpCodes.Ldc_I4_0), il.Create(OpCodes.Stfld, fSoftShadows),
            il.Create(OpCodes.Ldarg_0), il.Create(OpCodes.Ldc_I4_1), il.Create(OpCodes.Stfld, fCascades),
            il.Create(OpCodes.Ldarg_0), il.Create(OpCodes.Ldc_R4, 9.5f), il.Create(OpCodes.Stfld, fShadowDist),
            il.Create(OpCodes.Ldarg_0), il.Create(OpCodes.Ldc_I4_1), il.Create(OpCodes.Stfld, fSrpBatcher),
            // Low-RAM (< 1800 MB, e.g. TrimUI Smart Pro S 1 GB): disable shadows + mip limit 1 (combined with 0.5x >=512px textures = 16x less VRAM)
            il.Create(OpCodes.Call, getSysMemRef),
            il.Create(OpCodes.Ldc_I4, 1800),
            il.Create(OpCodes.Bge, first),
            il.Create(OpCodes.Ldarg_0), il.Create(OpCodes.Ldc_I4_0), il.Create(OpCodes.Stfld, fMainShadows),
            il.Create(OpCodes.Ldarg_0), il.Create(OpCodes.Ldc_I4_0), il.Create(OpCodes.Stfld, fAddShadows),
            il.Create(OpCodes.Ldarg_0), il.Create(OpCodes.Ldc_R4, 0.0f), il.Create(OpCodes.Stfld, fShadowDist),
            il.Create(OpCodes.Ldc_I4_1), il.Create(OpCodes.Call, setMipLimitRef),
        };
        foreach (var op in seq) il.InsertBefore(first, op);
        createPipe.Body.OptimizeMacros();
        patched++;
        Console.WriteLine("[EclipsiumPatcher] Patched UniversalRenderPipelineAsset.CreatePipeline (Forward+ 9.5m/512 hard shadows, SRP Batcher ON; <1800MB: no shadows + mip1)");
    }

    if (patched > 0) SaveAsm(asm, path);
}

// 2. Addressables AssetBundleRequestOptions.get_Crc -> 0u
{
    string path = Path.Combine(managedDir, "Unity.ResourceManager.dll");
    using var asm = AssemblyDefinition.ReadAssembly(path, MakeRP());
    var t = asm.MainModule.GetType("UnityEngine.ResourceManagement.ResourceProviders.AssetBundleRequestOptions");
    int patched = 0;
    if (t != null)
    {
        foreach (var m in t.Methods)
        {
            if (m.Name == "get_Crc" && m.Parameters.Count == 0)
            {
                m.Body.Variables.Clear();
                m.Body.ExceptionHandlers.Clear();
                m.Body.Instructions.Clear();
                var il = m.Body.GetILProcessor();
                il.Append(il.Create(OpCodes.Ldc_I4_0));
                il.Append(il.Create(OpCodes.Ret));
                patched++;
                Console.WriteLine("[EclipsiumPatcher] Patched AssetBundleRequestOptions.get_Crc -> 0u");
            }
        }
    }
    if (patched > 0) SaveAsm(asm, path);
}

// 3. Assembly-CSharp.dll
{
    string path = Path.Combine(managedDir, "Assembly-CSharp.dll");
    using var asm = AssemblyDefinition.ReadAssembly(path, MakeRP());
    int patched = 0;

    // 3a. Null-guard Mouse.current in menu navigation methods
    foreach (var t in asm.MainModule.Types)
    {
        foreach (var m in t.Methods)
        {
            if (!m.HasBody) continue;
            var ins = m.Body.Instructions;
            for (int i = 0; i < ins.Count; i++)
            {
                if (ins[i].OpCode == OpCodes.Call &&
                    ins[i].Operand is MethodReference mr &&
                    mr.DeclaringType.FullName == "UnityEngine.InputSystem.Mouse" &&
                    mr.Name == "get_current")
                {
                    Instruction? skipTarget = null;
                    for (int j = i + 1; j < Math.Min(ins.Count, i + 15); j++)
                    {
                        var oc = ins[j].OpCode;
                        if ((oc == OpCodes.Ble_Un || oc == OpCodes.Ble_Un_S || oc == OpCodes.Ble || oc == OpCodes.Ble_S) &&
                            ins[j].Operand is Instruction tgt)
                        {
                            skipTarget = tgt;
                            break;
                        }
                    }
                    if (skipTarget == null) continue;
                    m.Body.SimplifyMacros();
                    var il = m.Body.GetILProcessor();
                    var nextOp = ins[i + 1];
                    var dup = il.Create(OpCodes.Dup);
                    var brtrue = il.Create(OpCodes.Brtrue, nextOp);
                    var pop = il.Create(OpCodes.Pop);
                    var brSkip = il.Create(OpCodes.Br, skipTarget);
                    il.InsertAfter(ins[i], dup);
                    il.InsertAfter(dup, brtrue);
                    il.InsertAfter(brtrue, pop);
                    il.InsertAfter(pop, brSkip);
                    m.Body.OptimizeMacros();
                    i += 4;
                    patched++;
                    Console.WriteLine($"[EclipsiumPatcher] Null-guarded Mouse.current in {t.FullName}.{m.Name}");
                }
            }
        }
    }

    // 3b. Hook GrabsiumViewmodel.Step() -> EclipsiumPort.VmFrameStreamer.Resolve(...)
    string streamerDll = Path.Combine(managedDir, "EclipsiumVmStreamer.dll");
    if (File.Exists(streamerDll))
    {
        using var sAsm = AssemblyDefinition.ReadAssembly(streamerDll, MakeRP());
        var sType = sAsm.MainModule.GetType("EclipsiumPort.VmFrameStreamer");
        var resolveDef = sType?.Methods.FirstOrDefault(x => x.Name == "Resolve");
        var gvType = asm.MainModule.GetType("GrabsiumViewmodel");
        var stepM = gvType?.Methods.FirstOrDefault(x => x.Name == "Step" && x.Parameters.Count == 0);
        if (resolveDef != null && stepM != null && stepM.HasBody)
        {
            var resolveRef = asm.MainModule.ImportReference(resolveDef);
            var fAnim = gvType!.Fields.First(f => f.Name == "anim");
            var fSkin = gvType.Fields.First(f => f.Name == "animationSkin");
            var fAnimIdx = gvType.Fields.First(f => f.Name == "currentAnimationIndex");
            var fFrameIdx = gvType.Fields.First(f => f.Name == "currentFrameIndex");
            var fHand = gvType.Fields.First(f => f.Name == "hand");
            var fCurSkinArr = gvType.Fields.First(f => f.Name == "currentSkinAnimation");

            var ins = stepM.Body.Instructions;
            bool alreadyPatched = ins.Any(x => x.Operand is MethodReference mr && mr.Name == "Resolve" && mr.DeclaringType.Name == "VmFrameStreamer");
            if (!alreadyPatched)
            {
                for (int i = 2; i < ins.Count; i++)
                {
                    if (ins[i].OpCode == OpCodes.Callvirt &&
                        ins[i].Operand is MethodReference mr &&
                        mr.Name == "SetHandSprite" &&
                        ins[i - 1].OpCode == OpCodes.Ldfld &&
                        ins[i - 2].OpCode == OpCodes.Ldarg_0)
                    {
                        var ldargHand = ins[i - 2];
                        stepM.Body.SimplifyMacros();
                        var il = stepM.Body.GetILProcessor();
                        var seq = new[]
                        {
                            il.Create(OpCodes.Ldarg_0), il.Create(OpCodes.Ldfld, fAnim),
                            il.Create(OpCodes.Ldarg_0), il.Create(OpCodes.Ldfld, fSkin),
                            il.Create(OpCodes.Ldarg_0), il.Create(OpCodes.Ldfld, fAnimIdx),
                            il.Create(OpCodes.Ldarg_0), il.Create(OpCodes.Ldfld, fFrameIdx),
                            il.Create(OpCodes.Ldarg_0), il.Create(OpCodes.Ldfld, fHand),
                            il.Create(OpCodes.Ldarg_0), il.Create(OpCodes.Ldfld, fCurSkinArr),
                            il.Create(OpCodes.Ldnull), il.Create(OpCodes.Cgt_Un),
                            il.Create(OpCodes.Call, resolveRef),
                        };
                        foreach (var op in seq) il.InsertBefore(ldargHand, op);
                        stepM.Body.OptimizeMacros();
                        patched++;
                        Console.WriteLine("[EclipsiumPatcher] Hooked GrabsiumViewmodel.Step -> VmFrameStreamer.Resolve");
                        break;
                    }
                }
            }
        }
        // 3b-2. Bootstrap EclipsiumPort.RuntimeOptimizer.EnsureInitialized() from SceneController.OnEnable
        var optType = sAsm.MainModule.GetType("EclipsiumPort.RuntimeOptimizer");
        var optInitDef = optType?.Methods.FirstOrDefault(x => x.Name == "EnsureInitialized" && x.Parameters.Count == 0);
        var scTypeBoot = asm.MainModule.GetType("SceneController");
        var scOnEnable = scTypeBoot?.Methods.FirstOrDefault(x => x.Name == "OnEnable" && x.Parameters.Count == 0);
        if (optInitDef != null && scOnEnable != null && scOnEnable.HasBody)
        {
            bool hasOpt = scOnEnable.Body.Instructions.Any(x =>
                x.Operand is MethodReference mr && mr.Name == "EnsureInitialized" && mr.DeclaringType.Name == "RuntimeOptimizer");
            if (!hasOpt)
            {
                var optInitRef = asm.MainModule.ImportReference(optInitDef);
                scOnEnable.Body.SimplifyMacros();
                var ilO = scOnEnable.Body.GetILProcessor();
                ilO.InsertBefore(scOnEnable.Body.Instructions[0], ilO.Create(OpCodes.Call, optInitRef));
                scOnEnable.Body.OptimizeMacros();
                patched++;
                Console.WriteLine("[EclipsiumPatcher] Hooked SceneController.OnEnable -> RuntimeOptimizer.EnsureInitialized");
            }
        }

        // 3b-3. Hook CutsceneData & CutsceneController -> EclipsiumPort.CutsceneStreamer (streams 5 cutscenes from cutscenes.pak)
        var csType = sAsm.MainModule.GetType("EclipsiumPort.CutsceneStreamer");
        var csGetCountDef = csType?.Methods.FirstOrDefault(x => x.Name == "GetFrameCount");
        var csApplyDef = csType?.Methods.FirstOrDefault(x => x.Name == "ApplyFrame");
        var csEndDef = csType?.Methods.FirstOrDefault(x => x.Name == "OnEndCutscene");
        var cdType = asm.MainModule.GetType("CutsceneData");
        var ccType = asm.MainModule.GetType("CutsceneController");
        if (csGetCountDef != null && csApplyDef != null && csEndDef != null && cdType != null && ccType != null)
        {
            var csGetCountRef = asm.MainModule.ImportReference(csGetCountDef);
            var csApplyRef = asm.MainModule.ImportReference(csApplyDef);
            var csEndRef = asm.MainModule.ImportReference(csEndDef);

            // Replace Texture2DArray.get_depth() -> CutsceneStreamer.GetFrameCount(Texture2DArray)
            // in CutsceneData.GetStopSnapShotFrame and CutsceneController.UpdateCutsceneFrame
            foreach (var m in new[] {
                cdType.Methods.FirstOrDefault(x => x.Name == "GetStopSnapShotFrame"),
                ccType.Methods.FirstOrDefault(x => x.Name == "UpdateCutsceneFrame")
            })
            {
                if (m == null || !m.HasBody) continue;
                var ins = m.Body.Instructions;
                for (int i = 0; i < ins.Count; i++)
                {
                    if ((ins[i].OpCode == OpCodes.Callvirt || ins[i].OpCode == OpCodes.Call) &&
                        ins[i].Operand is MethodReference mr &&
                        mr.Name == "get_depth" && mr.DeclaringType.Name == "Texture2DArray")
                    {
                        ins[i].OpCode = OpCodes.Call;
                        ins[i].Operand = csGetCountRef;
                        patched++;
                        Console.WriteLine($"[EclipsiumPatcher] Hooked {m.DeclaringType.Name}.{m.Name} get_depth -> CutsceneStreamer.GetFrameCount");
                    }
                }
            }

            var fDisplay = ccType.Fields.First(f => f.Name == "cutsceneDisplay");
            var fMat = ccType.Fields.First(f => f.Name == "cutsceneMaterial");
            var fData = ccType.Fields.First(f => f.Name == "cutsceneData");
            var fCurFrame = ccType.Fields.First(f => f.Name == "currentFrameIndex");
            var fArr = cdType.Fields.First(f => f.Name == "cutsceneArray");

            // In PrepareCutscene(): right before InitializeAudio(), apply frame 0 via CutsceneStreamer
            var prepM = ccType.Methods.FirstOrDefault(x => x.Name == "PrepareCutscene" && x.Parameters.Count == 0);
            if (prepM != null && prepM.HasBody && !prepM.Body.Instructions.Any(x => x.Operand is MethodReference mr && mr.Name == "ApplyFrame"))
            {
                var initAudioCall = prepM.Body.Instructions.FirstOrDefault(x =>
                    x.Operand is MethodReference mr && mr.Name == "InitializeAudio");
                if (initAudioCall != null)
                {
                    // Anchor on `ldarg.0` immediately preceding `call InitializeAudio`
                    int idx = prepM.Body.Instructions.IndexOf(initAudioCall);
                    var anchor = (idx > 0 && prepM.Body.Instructions[idx - 1].OpCode == OpCodes.Ldarg_0)
                        ? prepM.Body.Instructions[idx - 1]
                        : initAudioCall;
                    prepM.Body.SimplifyMacros();
                    var il = prepM.Body.GetILProcessor();
                    var seq = new[]
                    {
                        il.Create(OpCodes.Ldarg_0),
                        il.Create(OpCodes.Ldarg_0), il.Create(OpCodes.Ldfld, fDisplay),
                        il.Create(OpCodes.Ldarg_0), il.Create(OpCodes.Ldfld, fMat),
                        il.Create(OpCodes.Ldarg_0), il.Create(OpCodes.Ldfld, fData), il.Create(OpCodes.Ldfld, fArr),
                        il.Create(OpCodes.Ldc_I4_0),
                        il.Create(OpCodes.Call, csApplyRef),
                        il.Create(OpCodes.Stfld, fMat),
                    };
                    foreach (var op in seq) il.InsertBefore(anchor, op);
                    prepM.Body.OptimizeMacros();
                    patched++;
                    Console.WriteLine("[EclipsiumPatcher] Hooked CutsceneController.PrepareCutscene -> CutsceneStreamer.ApplyFrame(0)");
                }
            }

            // In UpdateCutsceneFrame(): right after cutsceneMaterial.SetFloat("_Frame", currentFrameIndex), apply frame
            var updM = ccType.Methods.FirstOrDefault(x => x.Name == "UpdateCutsceneFrame" && x.Parameters.Count == 0);
            if (updM != null && updM.HasBody && !updM.Body.Instructions.Any(x => x.Operand is MethodReference mr && mr.Name == "ApplyFrame"))
            {
                var setFloatCall = updM.Body.Instructions.FirstOrDefault(x =>
                    x.Operand is MethodReference mr && mr.Name == "SetFloat");
                if (setFloatCall != null)
                {
                    updM.Body.SimplifyMacros();
                    var il = updM.Body.GetILProcessor();
                    var seq = new[]
                    {
                        il.Create(OpCodes.Ldarg_0),
                        il.Create(OpCodes.Ldarg_0), il.Create(OpCodes.Ldfld, fDisplay),
                        il.Create(OpCodes.Ldarg_0), il.Create(OpCodes.Ldfld, fMat),
                        il.Create(OpCodes.Ldarg_0), il.Create(OpCodes.Ldfld, fData), il.Create(OpCodes.Ldfld, fArr),
                        il.Create(OpCodes.Ldarg_0), il.Create(OpCodes.Ldfld, fCurFrame),
                        il.Create(OpCodes.Call, csApplyRef),
                        il.Create(OpCodes.Stfld, fMat),
                    };
                    Instruction cursor = setFloatCall;
                    foreach (var op in seq)
                    {
                        il.InsertAfter(cursor, op);
                        cursor = op;
                    }
                    updM.Body.OptimizeMacros();
                    patched++;
                    Console.WriteLine("[EclipsiumPatcher] Hooked CutsceneController.UpdateCutsceneFrame -> CutsceneStreamer.ApplyFrame");
                }
            }

            // In EndCutscene(): clear display texture when ending cutscene
            var endM = ccType.Methods.FirstOrDefault(x => x.Name == "EndCutscene" && x.Parameters.Count == 0);
            if (endM != null && endM.HasBody && !endM.Body.Instructions.Any(x => x.Operand is MethodReference mr && mr.Name == "OnEndCutscene"))
            {
                var lastRet = endM.Body.Instructions.Last(x => x.OpCode == OpCodes.Ret);
                endM.Body.SimplifyMacros();
                var il = endM.Body.GetILProcessor();
                il.InsertBefore(lastRet, il.Create(OpCodes.Ldarg_0));
                il.InsertBefore(lastRet, il.Create(OpCodes.Ldfld, fDisplay));
                il.InsertBefore(lastRet, il.Create(OpCodes.Call, csEndRef));
                endM.Body.OptimizeMacros();
                patched++;
                Console.WriteLine("[EclipsiumPatcher] Hooked CutsceneController.EndCutscene -> CutsceneStreamer.OnEndCutscene");
            }
        }
    }

    // 3c. Silence offline Steam achievement error spam (was logging stack trace every frame!)
    var achT = asm.MainModule.GetType("AchievementsManager");
    if (achT != null)
    {
        foreach (var m in achT.Methods)
        {
            if (m.Name == "SteamHasAchievement")
            {
                m.Body.Variables.Clear();
                m.Body.ExceptionHandlers.Clear();
                m.Body.Instructions.Clear();
                var il = m.Body.GetILProcessor();
                il.Append(il.Create(OpCodes.Ldc_I4_0));
                il.Append(il.Create(OpCodes.Ret));
                patched++;
                Console.WriteLine("[EclipsiumPatcher] Silenced AchievementsManager.SteamHasAchievement -> false");
            }
            else if (m.Name is "SteamGiveAchievement" or "SteamReset")
            {
                m.Body.Variables.Clear();
                m.Body.ExceptionHandlers.Clear();
                m.Body.Instructions.Clear();
                var il = m.Body.GetILProcessor();
                il.Append(il.Create(OpCodes.Ret));
                patched++;
                Console.WriteLine($"[EclipsiumPatcher] Silenced AchievementsManager.{m.Name} -> no-op");
            }
        }
    }

    // 3d. Fix SceneController.OnSceneLoaded forward RemoveAt index bug (call list.Reverse() before removal loop)
    var scT = asm.MainModule.GetType("SceneController");
    var onLoaded = scT?.Methods.FirstOrDefault(m => m.Name == "OnSceneLoaded");
    if (onLoaded != null && onLoaded.HasBody)
    {
        // Find the local variable of type List<int>
        var listVar = onLoaded.Body.Variables.FirstOrDefault(v =>
            v.VariableType is GenericInstanceType git &&
            git.ElementType.FullName == "System.Collections.Generic.List`1" &&
            git.GenericArguments[0].FullName == "System.Int32");
        if (listVar != null)
        {
            var listGit = (GenericInstanceType)listVar.VariableType;
            var listTypeDef = listGit.Resolve();
            var reverseDef = listTypeDef.Methods.First(m => m.Name == "Reverse" && m.Parameters.Count == 0);
            var reverseRef = new MethodReference(reverseDef.Name, asm.MainModule.ImportReference(reverseDef.ReturnType), listGit)
            {
                HasThis = true,
            };
            // Insert list.Reverse() right before the `if (list.Count >= 1)` check (i.e. before RemoveAt loop)
            var ins = onLoaded.Body.Instructions;
            var removeAtCall = ins.FirstOrDefault(x => x.Operand is MethodReference mr && mr.Name == "RemoveAt");
            // Walk back from RemoveAt to find the `get_Count` on listVar that guards the removal loop
            Instruction? anchor = null;
            if (removeAtCall != null)
            {
                int idx = ins.IndexOf(removeAtCall);
                for (int k = idx - 1; k >= 1; k--)
                {
                    if (ins[k].Operand is MethodReference mr && mr.Name == "get_Count" &&
                        mr.DeclaringType.FullName == listGit.FullName)
                    {
                        anchor = ins[k - 1]; // ldloc listVar
                        break;
                    }
                }
            }
            if (anchor != null)
            {
                onLoaded.Body.SimplifyMacros();
                var il = onLoaded.Body.GetILProcessor();
                il.InsertBefore(anchor, il.Create(OpCodes.Ldloc, listVar));
                il.InsertBefore(anchor, il.Create(OpCodes.Callvirt, reverseRef));
                onLoaded.Body.OptimizeMacros();
                patched++;
                Console.WriteLine("[EclipsiumPatcher] Fixed SceneController.OnSceneLoaded RemoveAt ordering (list.Reverse())");
            }
        }
    }

    // 3e. Skip dead FilmPass & PrincessPass in PPRenderFeature (missing SG_FilmFX & SG_PrincessLight shaders)
    var pprT = asm.MainModule.GetType("PPRenderFeature");
    var pprCreate = pprT?.Methods.FirstOrDefault(m => m.Name == "Create" && m.Parameters.Count == 0);
    var pprAdd = pprT?.Methods.FirstOrDefault(m => m.Name == "AddRenderPasses");
    if (pprT != null && pprCreate != null && pprAdd != null)
    {
        var fFog = pprT.Fields.FirstOrDefault(f => f.Name == "fogPass");
        if (fFog != null)
        {
            // Keep only fogPass creation & enqueue
            var fogCtor = fFog.FieldType.Resolve().Methods.First(m => m.IsConstructor && m.Parameters.Count == 0);
            pprCreate.Body.Variables.Clear();
            pprCreate.Body.ExceptionHandlers.Clear();
            pprCreate.Body.Instructions.Clear();
            var ilC = pprCreate.Body.GetILProcessor();
            ilC.Append(ilC.Create(OpCodes.Ldarg_0));
            ilC.Append(ilC.Create(OpCodes.Newobj, fogCtor));
            ilC.Append(ilC.Create(OpCodes.Stfld, fFog));
            ilC.Append(ilC.Create(OpCodes.Ret));

            var enqueueRef = pprAdd.Body.Instructions
                .Select(x => x.Operand as MethodReference)
                .FirstOrDefault(mr => mr != null && mr.Name == "EnqueuePass");
            if (enqueueRef != null)
            {
                // Gate FogPass on render.cameraData.postProcessEnabled so OverlayCamera & OutPutCam
                // never allocate a temporary RT or run 2 redundant full-screen Fog blits.
                var rendDataRef = ((ByReferenceType)pprAdd.Parameters[1].ParameterType).ElementType;
                var rendDataDef = rendDataRef.Resolve();
                var fCameraData = rendDataDef.Fields.First(f => f.Name == "cameraData");
                var camDataDef = fCameraData.FieldType.Resolve();
                var fPostEnabled = camDataDef.Fields.First(f => f.Name == "postProcessEnabled");
                var fCameraDataRef = asm.MainModule.ImportReference(fCameraData);
                var fPostEnabledRef = asm.MainModule.ImportReference(fPostEnabled);

                pprAdd.Body.Variables.Clear();
                pprAdd.Body.ExceptionHandlers.Clear();
                pprAdd.Body.Instructions.Clear();
                var ilA = pprAdd.Body.GetILProcessor();
                var retOp = ilA.Create(OpCodes.Ret);
                ilA.Append(ilA.Create(OpCodes.Ldarg_2));
                ilA.Append(ilA.Create(OpCodes.Ldflda, fCameraDataRef));
                ilA.Append(ilA.Create(OpCodes.Ldfld, fPostEnabledRef));
                ilA.Append(ilA.Create(OpCodes.Brfalse_S, retOp));
                ilA.Append(ilA.Create(OpCodes.Ldarg_1));
                ilA.Append(ilA.Create(OpCodes.Ldarg_0));
                ilA.Append(ilA.Create(OpCodes.Ldfld, fFog));
                ilA.Append(ilA.Create(OpCodes.Callvirt, enqueueRef));
                ilA.Append(retOp);
                patched++;
                Console.WriteLine("[EclipsiumPatcher] Stripped missing-shader FilmPass & PrincessPass from PPRenderFeature (kept FogPass gated on postProcessEnabled)");
            }
        }
    }

    // 3f. Downscale Portal RenderTexture from 960x540 -> 320x180 (matches Main Camera ScreenTex; 9x less fillrate & VRAM)
    var portalT = asm.MainModule.GetType("Portal");
    var createMats = portalT?.Methods.FirstOrDefault(m => m.Name == "CreateMaterials" && m.Parameters.Count == 0);
    if (createMats != null && createMats.HasBody)
    {
        var ins = createMats.Body.Instructions;
        for (int i = 0; i + 2 < ins.Count; i++)
        {
            if (ins[i].OpCode == OpCodes.Ldc_I4 && ins[i].Operand is int w && w == 960 &&
                ins[i + 1].OpCode == OpCodes.Ldc_I4 && ins[i + 1].Operand is int h && h == 540)
            {
                ins[i].Operand = 320;
                ins[i + 1].Operand = 180;
                patched++;
                Console.WriteLine("[EclipsiumPatcher] Downscaled Portal.CreateMaterials RenderTexture 960x540 -> 320x180");
                break;
            }
        }
    }

    if (patched > 0) SaveAsm(asm, path);
}

return 0;
