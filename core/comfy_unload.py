"""Shared ComfyUI unload integration for local model runtimes."""
from __future__ import annotations

import asyncio
import contextlib
import functools
import inspect
import logging
import threading
import time

logger = logging.getLogger("LLMMini")


class ComfyUnload:
    def __init__(self, runtime):
        self._runtimes = [runtime]
        self._local = threading.local()
        self._lock = threading.RLock()
        self._mm = self._original = self._wrapper = None
        self._nvml = None
        self._handles = {}
        self._manual = False

    def add_runtime(self, runtime):
        self._runtimes.append(runtime)

    def _release(self, *, manual, enough=None):
        released = False
        for runtime in self._runtimes:
            try:
                if not (runtime.running if manual else runtime.has_managed_models):
                    continue
                if enough and enough():
                    break
                released |= runtime.release_idle_models(manual=manual, enough=enough)
            except Exception:
                logger.exception("LLM Mini failed to release idle %s models", type(runtime).__name__)
        return released

    @contextlib.contextmanager
    def suspended(self):
        previous = getattr(self._local, "busy", False)
        self._local.busy = True
        try:
            yield
        finally:
            self._local.busy = previous

    def attach_manual(self, app):
        from aiohttp import web

        if self._manual:
            return

        @web.middleware
        async def on_free(request, handler):
            response = await handler(request)
            if (request.method == "POST" and request.path in {"/free", "/api/free"}
                    and response.status == 200 and any(rt.running for rt in self._runtimes)):
                try:
                    flags = await request.json()
                    if flags.get("unload_models") or flags.get("free_memory"):
                        await asyncio.to_thread(self._release, manual=True)
                except Exception:
                    logger.exception("LLM Mini failed to follow ComfyUI's manual unload request")
            return response

        async def cleanup(_app):
            self.close()

        app.middlewares.append(on_free)
        app.on_cleanup.append(cleanup)
        self._manual = True

    def available(self, device):
        # Under WDDM the CUDA process budget can miss memory used by llama-server.
        free, reclaimable = self._mm.get_free_memory(device, torch_free_too=True)
        with self._lock:
            if self._nvml is False:
                return free
            try:
                if self._nvml is None:
                    import pynvml
                    pynvml.nvmlInit()
                    self._nvml = pynvml
                if device not in self._handles:
                    import torch
                    uuid = str(torch.cuda.get_device_properties(device).uuid).removeprefix("GPU-")
                    self._handles[device] = self._nvml.nvmlDeviceGetHandleByUUID("GPU-" + uuid)
                physical_free = self._nvml.nvmlDeviceGetMemoryInfo(self._handles[device]).free
                return min(free, physical_free + reclaimable)
            except Exception as exc:
                logger.warning("LLM Mini NVML unavailable (%s), using ComfyUI VRAM readings", exc)
                self._shutdown_nvml()
                self._nvml = False
                return free

    def _pressure(self, required, device):
        if (getattr(self._local, "busy", False) or getattr(device, "type", None) != "cuda"
                or not 0 < required < 1e30 or not any(rt.has_managed_models for rt in self._runtimes)):
            return
        with self.suspended():
            if self.available(device) >= required:
                return
            start = time.monotonic()
            if not self._release(manual=False, enough=lambda: self.available(device) >= required):
                return
            # Router acknowledgement may precede the driver returning the memory.
            deadline = time.monotonic() + 3
            while self.available(device) < required and time.monotonic() < deadline:
                time.sleep(0.05)
            logger.info("LLM Mini ComfyUI pressure: requested %.0f MiB, available %.0f MiB after %.2fs",
                        required / 2**20, self.available(device) / 2**20, time.monotonic() - start)

    def ensure_pressure(self):
        """Install lazily on the first managed request. Never replace an existing wrapper."""
        with self._lock:
            try:
                import comfy.model_management as mm
                original = mm.free_memory
                if self._wrapper is not None:
                    return original is self._wrapper
                if (hasattr(original, "__wrapped__")
                        or list(inspect.signature(original).parameters)[:2] != ["memory_required", "device"]
                        or not callable(mm.get_free_memory)):
                    return False

                @functools.wraps(original)
                def free_memory(memory_required, device, *args, **kwargs):
                    try:
                        if self._wrapper is free_memory:
                            self._pressure(memory_required, device)
                    except Exception:
                        logger.exception("LLM Mini pressure handling failed, continuing ComfyUI allocation")
                    return original(memory_required, device, *args, **kwargs)

                self._mm, self._original, self._wrapper = mm, original, free_memory
                mm.free_memory = free_memory
                logger.info("LLM Mini ComfyUI managed unload enabled")
                return True
            except Exception as exc:
                logger.warning("LLM Mini could not attach ComfyUI memory management: %s", exc)
                return False

    def _shutdown_nvml(self):
        if self._nvml:
            with contextlib.suppress(Exception):
                self._nvml.nvmlShutdown()
        self._handles.clear()
        self._nvml = None

    def close(self):
        with self._lock:
            if self._mm is not None and self._mm.free_memory is self._wrapper:
                self._mm.free_memory = self._original
            self._mm = self._original = self._wrapper = None
            self._shutdown_nvml()
