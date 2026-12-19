"""Opt-in integration probe. Run with ComfyUI's Python in a fresh process.

Loads the installed plugin against an isolated server and temporary presets.
Use --help for model selection. The probe loads the specified GGUF twice.
"""
from __future__ import annotations

import argparse
import asyncio
import importlib.util
import logging
import sys
import tempfile
import time
from pathlib import Path


async def probe(args, temp):
    root = Path(__file__).resolve().parents[1]
    sys.path[:0] = [str(args.comfy_root), str(root)]
    if args.dynamic:
        import comfy_aimdo.control as aimdo
        aimdo.init(simple_vram_headroom=None, nvml_pressure=True)
    import folder_paths
    for name in ("user", "input", "output", "temp"):
        getattr(folder_paths, f"set_{name}_directory")(str(temp / name))
    import server
    import torch
    import comfy.model_management as mm
    import comfy.model_patcher as mp
    if args.dynamic:
        import comfy.memory_management as memory
        assert aimdo.init_devices((d.index, 0) for d in mm.get_all_torch_devices())
        mp.CoreModelPatcher = mp.ModelPatcherDynamic
        memory.aimdo_enabled = True
    from app.assets.manager import default_asset_manager
    from aiohttp.test_utils import TestClient, TestServer
    host = server.PromptServer(asyncio.get_running_loop(), default_asset_manager())
    spec = importlib.util.spec_from_file_location("llm_mini_probe", root / "__init__.py")
    plugin = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = plugin
    spec.loader.exec_module(plugin)
    lc = sys.modules[spec.name + ".core.llama_cpp"]
    logging.getLogger("LLMMini").setLevel(logging.INFO)
    for node_id, cls in plugin.NODE_CLASS_MAPPINGS.items():
        if node_id in {"LLMMiniApiChat", "LLMMiniTranslation", "LLMMiniQwenImagePERewrite"}:
            combo = cls.INPUT_TYPES()["required"]["local_unload_policy"]
            assert "comfy" in combo[1]["options"] and combo[1]["default"] == "after_run"
            print("policy registered", node_id, flush=True)

    # All settings and presets are private to this process.
    lc.MODEL_PRESET_PATH = temp / "models-preset.ini"
    lc.ROUTER_MODELS_ROOT = temp / "router-models"
    lc.llama_cpp_settings = lambda: lc.LlamaCppSettings(
        executable=str(args.executable), models_dir=str(args.models_dir),
        context_size=8192, comfy_memory_policy="keep",
    )
    lc.load_llama_cpp_model_configs = lambda: {}
    runtime = lc.RUNTIME
    device = mm.get_torch_device()
    assert device.type == "cuda", "This probe requires CUDA"
    mib = 1024 ** 2
    import pynvml as nv
    nv.nvmlInit()
    uuid = str(torch.cuda.get_device_properties(device).uuid)
    handle = nv.nvmlDeviceGetHandleByUUID("GPU-" + uuid)

    def gpu_free():
        return nv.nvmlDeviceGetMemoryInfo(handle).free

    bridge = runtime.comfy_unload
    available = bridge.available
    host.add_routes()

    def report(label):
        free = gpu_free() // mib
        print(f"{label}: NVML free={free} MiB, ComfyUI free={mm.get_free_memory(device) // mib} MiB", flush=True)
        return free

    alias = runtime.ensure_model_profile(
        args.model, args.vision, args.lora, require_same_vision_folder=True,
    )

    def state():
        return runtime._model(alias)["status"]["value"]

    def check_released(label, before):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if state() == "unloaded" and gpu_free() // mib > before + 256:
                break
            time.sleep(0.1)
        after = report(label)
        assert state() == "unloaded" and after > before + 256, (label, state(), before, after)
        assert runtime.running and runtime._process.pid == pid
        print(f"recovered={after - before} MiB, same router PID={pid}", flush=True)

    def load_torch_model(budget):
        # Exercise real load_models_gpu and CUDA without deliberately causing OOM.
        model = mp.ModelPatcher(torch.nn.Linear(64, 64), device, torch.device("cpu"))
        mm.load_models_gpu([model], memory_required=budget)
        assert model.model.weight.device.type == "cuda"
        return model

    original = mm.free_memory
    try:
        async with TestClient(TestServer(host.app)) as client:
            async def post_free(path, flags):
                response = await client.post(path, json=flags)
                assert response.status == 200
                assert host.prompt_queue.get_flags() == {k: v for k, v in flags.items() if v}

            await post_free("/free", {"unload_models": True})
            assert not runtime.running
            report("before load")
            with runtime.model_session(alias, "keep_warm", has_images=bool(args.vision)):
                pid = runtime._process.pid
                loaded = report("loaded")
                assert state() == "loaded"
                if args.lora:
                    adapters = runtime._request("GET", "lora-adapters", params={"model": alias}).json()
                    assert Path(adapters[0]["path"]).resolve() == (args.models_dir / args.lora).resolve()
                await post_free("/api/free", {"unload_models": True})
                assert state() == "loaded"
            await post_free("/free", {"unload_models": False, "free_memory": False})
            assert state() == "loaded" and mm.free_memory is original
            await post_free("/api/free", {"unload_models": True, "free_memory": True})
            check_released("manual", loaded)

            with runtime.model_session(alias, "comfy", has_images=bool(args.vision)):
                assert mm.free_memory is not original
                loaded = report("reloaded")
                budget = available(device) + 512 * mib
                mm.free_memory(budget, device)
                assert state() == "loaded"
            assert runtime.has_managed_models
            mm.unload_all_models()
            small = load_torch_model(64 * mib)
            assert state() == "loaded" and runtime.has_managed_models
            print("ComfyUI internal flush and low demand: resident", flush=True)
            if args.diffusion:
                import comfy.sd
                large = comfy.sd.load_diffusion_model(str(args.diffusion))
                print(f"{args.diffusion.name}: {large.model_size() // mib} MiB, "
                      f"dynamic={large.is_dynamic()}", flush=True)
                assert large.is_dynamic() == args.dynamic
                mm.load_models_gpu([large])
                assert any(entry.model is large for entry in mm.current_loaded_models)
                report("diffusion model admitted")
            else:
                budget = available(device) + 512 * mib
                print(f"threshold check: native={budget + mm.extra_reserved_memory() > mm.get_free_memory(device)}, "
                      f"adjusted={budget + mm.extra_reserved_memory() > available(device)}", flush=True)
                print(f"simulated workload request={budget // mib} MiB via load_models_gpu", flush=True)
                large = load_torch_model(budget)
            assert not runtime.has_managed_models
            assert state() == "unloaded"
            assert gpu_free() // mib > loaded + 256
            check_released("pressure", loaded)
        assert mm.free_memory is original
        print("PASS: restored original free_memory", flush=True)
    finally:
        bridge.close()
        runtime.stop(force=True)
        mm.unload_all_models()
        mm.soft_empty_cache()
        nv.nvmlShutdown()


if __name__ == "__main__":
    root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--comfy-root", type=Path, default=root.parents[1])
    parser.add_argument("--executable", type=Path, default=root / "runtime/llama_cpp/installed/llama-server.exe")
    parser.add_argument("--models-dir", type=Path, required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--vision", default="")
    parser.add_argument("--lora", default="")
    parser.add_argument("--dynamic", action="store_true", help="Enable ComfyUI DynamicVRAM in this process")
    parser.add_argument("--diffusion", type=Path, help="Load a local diffusion model instead of simulating demand")
    options = parser.parse_args()
    if not __debug__:
        parser.error("Run with assertions enabled.")
    with tempfile.TemporaryDirectory() as folder:
        asyncio.run(probe(options, Path(folder)))
