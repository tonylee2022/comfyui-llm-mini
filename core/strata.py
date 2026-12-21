"""Tie local Strata-T8 OpenAI requests to the ComfyUI unload policies."""
from __future__ import annotations

import logging
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

import requests

from .llama_cpp import RUNTIME, llama_cpp_settings
from .strata_launcher import browse_directory, can_configure_strata, managed_launcher, save_installation

logger = logging.getLogger("LLMMini")


def is_local_strata(provider, base_url):
    if provider not in {"strata_t8", "strata-t8", "strata"}:
        return False
    try:
        url = urlsplit(base_url)
        return (url.scheme in {"http", "https"} and url.hostname in {"127.0.0.1", "localhost", "::1"}
                and url.username is None and url.password is None and url.path.rstrip("/") == "/v1"
                and not url.query and not url.fragment and url.port != 0)
    except ValueError:
        return False


def _status(url, key, model=None, *, unload=False):
    # Do not forward local credentials through a proxy or follow redirects.
    with requests.Session() as client:
        client.trust_env = False
        client.headers["Authorization"] = f"Bearer {key}"
        if unload:
            response = client.post(url + "/unload?wait=0", json={"model": model},
                                   allow_redirects=False, timeout=(2, 15))
        else:
            response = client.get(url + "/status", allow_redirects=False, timeout=2)
        if response.status_code != 200:
            raise ValueError(f"HTTP {response.status_code}")
        data = response.json()
    if (data.get("service") != "strata" or data.get("protocol_version") != 1
            or not data.get("model") or data.get("auto_load") is not True
            or not (data.get("instance_id") or data.get("started"))
            or type(data.get("loaded")) is not bool or type(data["activity"]["in_flight"]) is not int
            or type(data["activity"]["requests"]) is not int):
        raise ValueError("incompatible Strata status or model")
    if model is not None and data["model"] != model:
        raise RuntimeError(f"Strata 当前模型为 {data['model']}，请求的是 {model}，已阻止错误推理。")
    return data


def _identity(status):
    # Standalone portable servers may have no STRATA_INSTANCE_ID.
    return status.get("instance_id"), status.get("started")


def _busy(status):
    return status["activity"]["in_flight"] != 0 or any(
        p.get("starting") for p in status.get("processes", {}).values())


def _resident(status):
    # A disabled vision adapter can report loaded=True without a running process.
    return status["loaded"] or any(p.get("running") for p in status.get("processes", {}).values())


def _gpu_memory():
    """Report physical VRAM without initializing a new CUDA context."""
    try:
        import pynvml as nvml
        nvml.nvmlInit()
        try:
            result = []
            for index in range(nvml.nvmlDeviceGetCount()):
                mem = nvml.nvmlDeviceGetMemoryInfo(nvml.nvmlDeviceGetHandleByIndex(index))
                result.append({"index": index, "free": mem.free // 2**20, "total": mem.total // 2**20})
            return result
        finally:
            nvml.nvmlShutdown()
    except Exception:
        return []


@dataclass
class _Model:
    url: str
    key: str = field(repr=False)
    model: str
    identity: tuple
    requests: int
    active: int = 0
    policies: set = field(default_factory=set)
    timer: threading.Timer | None = None

    def cancel_timer(self):
        if self.timer:
            self.timer.cancel()
            self.timer = None


class StrataRuntime:
    def __init__(self, bridge):
        self.bridge = bridge
        self._lock = threading.RLock()
        self._models = {}

    @property
    def running(self):
        return bool(self._models)

    @property
    def has_managed_models(self):
        with self._lock:
            return any(not m.active and m.policies == {"comfy"} for m in self._models.values())

    def _forget(self, entry):
        entry.cancel_timer()
        self._models.pop(entry.url, None)

    def _release(self, entry, status=None):
        if entry.active or self._models.get(entry.url) is not entry:
            return False
        try:
            if status is None:
                status = _status(entry.url, entry.key, entry.model)
            if (_identity(status) != entry.identity or status["activity"]["requests"] != entry.requests
                    or not _resident(status)):
                self._forget(entry)
                return False
            if _busy(status):
                return False
            result = _status(entry.url, entry.key, entry.model, unload=True)
            if _identity(result) != entry.identity or _resident(result) or _busy(result):
                raise ValueError("Strata did not confirm unload")
            self._forget(entry)
            logger.info("LLM Mini unloaded Strata model %s", entry.model)
            return True
        except Exception as exc:
            self._forget(entry)
            logger.warning("LLM Mini could not unload Strata model %s: %s", entry.model, exc)
            return False

    def release_idle_models(self, *, manual, enough=None):
        released = False
        with self._lock:
            for entry in list(self._models.values()):
                if enough and enough():
                    break
                if manual or entry.policies == {"comfy"}:
                    released |= self._release(entry)
        return released

    def _idle(self, entry):
        with self._lock:
            if entry.timer is threading.current_thread():
                self._release(entry)

    def _make_room(self):
        # Strata sizes the engine at cold start based on the currently free VRAM.
        try:
            import comfy.model_management as mm

            device = mm.get_torch_device()
            if device.type == "cuda":
                with self.bridge.suspended():
                    mm.free_memory(1e30, device)
                    mm.soft_empty_cache()
        except Exception as exc:
            logger.warning("LLM Mini could not free ComfyUI memory before Strata load: %s", exc)

    def _manage(self, launcher, url, key, action, model="", changes=None):
        for_inference = action == "ensure"
        entry = self._models.get(url)
        if action not in ("status", "scan") and entry and entry.active:
            raise RuntimeError("Strata 正在推理，暂时无法切换或停止。")
        state = launcher.connect(start=action in ("scan", "start", "switch", "ensure"))
        info = dict(install_dir=str(launcher.root), models_dir=str(launcher.library),
                    launcher_url=launcher.url, launcher=False, running=False, loaded=False,
                    busy=False, current="", models=[])
        if not state:
            if action != "status":
                raise RuntimeError("Strata 启动器未运行。")
            return info
        if state["job"]["state"] not in ("idle", "ready", "error"):
            raise RuntimeError("Strata 正在执行其他操作，请稍后刷新。")
        active = state.get("model") or {}
        current = active.get("api_model_id", "")
        # A new library may contain a different copy of the same model ID.
        active_path = Path(active["path"]).resolve() if active.get("path") else None
        in_library = not active_path or launcher.library in (active_path, active_path.parent)
        status = _status(url, key, current) if state["running"] else None
        if for_inference and status and current == model and in_library:
            return status
        if action not in ("status", "scan") and status and _busy(status):
            raise RuntimeError("Strata 有正在加载、排队或推理的任务，请稍后重试。")
        if for_inference and current == model and in_library and not status:
            action = "start"
        models = launcher.scan(state) if action in ("scan", "switch", "ensure") else {}
        if action in ("switch", "ensure"):
            if model not in models:
                raise ValueError(f"未在 Strata 模型目录中找到 {model}，请重新扫描。")
            if current != model or not in_library or changes is not None:
                state = launcher.switch(models[model], changes)
                current = state["model"]["api_model_id"]
                if current != model:
                    raise RuntimeError("Strata 切换后模型 ID 不一致，已停止请求。")
                status = _status(url, key, model)
            elif not status:
                action = "start"
        if action == "start" and not status:
            if not current:
                raise ValueError("请先选择模型并应用。")
            state = launcher.start()
            status = _status(url, key, current)
        if action == "unload" and status and _resident(status):
            previous = status
            status = _status(url, key, current, unload=True)
            if _identity(status) != _identity(previous) or _resident(status):
                raise RuntimeError("无法确认 Strata 已卸载模型。")
        if action == "stop" and status:
            state = launcher.stop()
            status = None
        if entry and (not status or _identity(status) != entry.identity or not _resident(status)):
            self._forget(entry)
        if for_inference:
            if not status or status["model"] != model:
                raise RuntimeError("Strata 未就绪或模型不匹配，已取消推理。")
            return status
        if action not in ("scan", "status"):
            models = launcher.scan(state)
        info.update(launcher=True, running=bool(status), loaded=bool(status and _resident(status)),
                    busy=bool(status and _busy(status)), current=current, models=list(models.values()))
        return info

    def control(self, provider, base_url, key, action, model="", changes=None, models_dir=None, install_dir=None):
        if action in ("browse", "save_install") and not can_configure_strata(provider, base_url):
            raise ValueError("请先配置本机 strata_t8 提供商。")
        if action == "browse":
            return {"path": browse_directory()}
        with self._lock:
            if action == "save_install":
                if any(entry.active for entry in self._models.values()):
                    raise RuntimeError("请等待 Strata 推理结束后再更改安装目录。")
                return save_installation(install_dir, base_url)
            launcher = managed_launcher(provider, base_url)
            if not launcher or action not in ("status", "scan", "switch", "start", "stop", "unload",
                                              "preview_dir", "save_dir"):
                raise ValueError("请先设置并保存本机 Strata-T8 安装目录。")
            operation = action
            if action in ("preview_dir", "save_dir"):
                launcher.select_library(models_dir)
                operation = "scan"
            result = self._manage(launcher, base_url.rstrip("/"), key, operation, model, changes)
            if action == "save_dir" or (action == "scan" and result["models"]):
                launcher.save_library(result["models"])
        result["gpus"] = _gpu_memory()
        return result

    def _begin(self, provider, url, key, model, policy, memory_policy):
        with self._lock:
            entry = self._models.get(url)
            if not entry or not entry.active:
                launcher = managed_launcher(provider, url)
                if launcher:
                    status = self._manage(launcher, url, key, "ensure", model)
                else:
                    status = _status(url, key, model)
                if entry and self._models.get(url) is entry:
                    self._forget(entry)
                if _busy(status):
                    return None
                if policy == "comfy" and memory_policy == "auto" and not status["loaded"]:
                    self._make_room()
                entry = _Model(url, key, model, _identity(status), status["activity"]["requests"])
                self._models[url] = entry
            elif entry.model != model or entry.key != key:
                raise RuntimeError("Strata 正在执行另一个模型的请求，请等待推理完成。")
            entry.active += 1
            entry.requests += 1
            entry.policies.add(policy)
            return entry

    def _finish(self, entry, idle_seconds):
        with self._lock:
            entry.active -= 1
            if entry.active:
                return
            try:
                status = _status(entry.url, entry.key, entry.model)
                # Another client may have used the same standalone service.
                if (_identity(status) != entry.identity or not _resident(status)
                        or status["activity"]["requests"] != entry.requests):
                    self._forget(entry)
                    return
                if "after_run" in entry.policies:
                    self._release(entry, status)
                elif "idle" in entry.policies:
                    entry.timer = threading.Timer(idle_seconds, self._idle, args=(entry,))
                    entry.timer.daemon = True
                    entry.timer.start()
            except Exception as exc:
                self._forget(entry)
                logger.warning("LLM Mini could not verify Strata after generation: %s", exc)

    @contextmanager
    def model_session(self, provider, base_url, key, model, policy):
        if not is_local_strata(provider, base_url):
            yield
            return
        settings = llama_cpp_settings()
        if policy == "inherit":
            policy = settings.default_unload_policy
        if policy == "comfy" and not self.bridge.ensure_pressure():
            logger.warning("ComfyUI pressure hook unavailable, unloading Strata after generation")
            policy = "after_run"
        entry = self._begin(provider, base_url.rstrip("/"), key, model, policy, settings.comfy_memory_policy)
        try:
            yield
        finally:
            if entry:
                self._finish(entry, settings.idle_unload_seconds)


STRATA = StrataRuntime(RUNTIME.comfy_unload)
RUNTIME.comfy_unload.add_runtime(STRATA)
