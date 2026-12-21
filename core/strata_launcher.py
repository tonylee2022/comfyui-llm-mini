"""Control a trusted local Strata-T8 portable installation through its setup UI."""
from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import time
from copy import deepcopy
from pathlib import Path
from urllib.parse import urlsplit

import requests

from .config import config_lock, load_ini, save_ini


class InvalidModelDirectory(ValueError):
    pass


def can_configure_strata(provider, base_url):
    if provider != "strata_t8":
        return False
    try:
        port = urlsplit(base_url).port
        return bool(port and base_url.rstrip("/") == f"http://127.0.0.1:{port}/v1")
    except ValueError:
        return False


def directory_settings():
    config = load_ini()
    return {key: config.get("strata_t8", key, fallback="") for key in ("install_dir", "models_dir")}


def _directory(value):
    if not isinstance(value, str) or any(ord(ch) < 32 for ch in value):
        raise ValueError("请填写有效的目录。")
    value = value.strip().strip('"')
    directory = Path(value)
    if not directory.is_absolute() or value.replace("\\", "/").startswith("//"):
        raise ValueError("请填写本机目录的绝对路径。")
    if not directory.is_dir():
        raise ValueError("目录不存在或无法访问，请检查路径。")
    return directory.resolve()


def check_installation(value):
    root = _directory(value)
    for name in ("meta.json", "portable.py", "runtime/python/python.exe", "serve/portable_ui.py"):
        file = root / name
        if not file.is_file() or not file.resolve().is_relative_to(root):
            raise ValueError(f"请选择 Strata-T8 安装根目录，未找到有效的 {name}。")
    try:
        meta = json.loads((root / "meta.json").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise ValueError("无法读取 Strata-T8 版本信息。") from exc
    if not isinstance(meta, dict) or meta.get("name") != "Strata-T8" or meta.get("protocol_version") != 1:
        raise ValueError("该目录不是兼容的 Strata-T8 整合包。")
    return root, str(meta.get("version", ""))


def save_installation(value, base_url):
    root, version = check_installation(value)
    port = urlsplit(base_url).port
    with config_lock():
        config = deepcopy(load_ini())
        if not config.has_section("strata_t8"):
            config.add_section("strata_t8")
        section = config["strata_t8"]
        if section.getint("launcher_port", 17880) == port:
            raise ValueError("启动器与推理服务不能使用相同端口。")
        section["install_dir"] = str(root).replace("%", "%%")
        section["enabled"] = "true"
        section["port"] = str(port)
        if not section.get("models_dir"):
            section["models_dir"] = str(root.parent / "Strata-data").replace("%", "%%")
        save_ini(config)
    return {**directory_settings(), "version": version}


def browse_directory():
    # This picker must work before the launcher has been installed or configured.
    if os.name != "nt":
        raise ValueError("请手动填写本机目录。")
    command = r"""
    [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
    Add-Type -AssemblyName System.Windows.Forms
    $dialog = [System.Windows.Forms.FolderBrowserDialog]::new()
    $dialog.ShowNewFolderButton = $false
    try {
        if ($dialog.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK) {
            [Console]::Write($dialog.SelectedPath)
        }
    } finally { $dialog.Dispose() }
    """
    shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    result = subprocess.run([str(shell), "-NoProfile", "-STA", "-Command", command],
                            capture_output=True, timeout=300, creationflags=subprocess.CREATE_NO_WINDOW)
    if result.returncode:
        raise RuntimeError("无法打开文件夹选择器，请直接粘贴目录。")
    return result.stdout.decode("utf-8-sig").strip()


def managed_launcher(provider, base_url):
    if provider != "strata_t8":
        return None
    config = load_ini()
    if not config.getboolean("strata_t8", "enabled", fallback=False):
        return None
    cfg = config["strata_t8"]
    if base_url.rstrip("/") != f"http://127.0.0.1:{cfg.getint('port', 8080)}/v1":
        return None
    root = Path(cfg["install_dir"])
    return StrataLauncher(root, Path(cfg.get("models_dir") or root.parent / "Strata-data"),
                          cfg.getint("launcher_port", 17880), cfg.getint("port", 8080))


class StrataLauncher:
    def __init__(self, root, library, ui_port, port):
        if not root.is_absolute() or not library.is_absolute() or not 0 < ui_port < 65536 or ui_port == port:
            raise ValueError("请检查 config.ini 中的 Strata 目录和端口。")
        self.root, self.library = root.resolve(), library.resolve()
        self.url = f"http://127.0.0.1:{ui_port}"
        self.ui_port, self.port = ui_port, port
        self.token = self.instance = None

    @staticmethod
    def _listening(port):
        with socket.socket() as sock:
            sock.settimeout(.4)
            return sock.connect_ex(("127.0.0.1", port)) == 0

    def _request(self, path, body=None):
        # Never expose the setup session or the launcher's raw status/logs to the browser.
        with requests.Session() as client:
            client.trust_env = False
            if self.token:
                client.headers["X-Strata-Setup-Token"] = self.token
            response = client.request("GET" if body is None else "POST", self.url + path,
                                      json=body, timeout=(2, 30), allow_redirects=False)
            if path == "/api/check" and response.status_code == 400:
                raise InvalidModelDirectory()
            if response.status_code not in (200, 202):
                raise RuntimeError(f"Strata {path} 返回 HTTP {response.status_code}，请检查启动器设置。")
            return response.content if path == "/" else response.json()

    def select_library(self, value):
        self.library = _directory(value)

    def save_library(self, models):
        ids = [item["id"] for item in models]
        if not ids or any(not mid.strip() or any(c in mid for c in ",\r\n") for mid in ids):
            raise ValueError("未找到可用的 Strata 模型。请选择模型目录或其上一级目录。")
        # Commit the directory and dropdown list together, without changing the cached
        # configuration if validation or the atomic file replacement fails.
        with config_lock():
            config = load_ini()
            provider = "provider.strata_t8"
            if not config.has_section(provider):
                raise ValueError("请先配置 strata_t8 提供商。")
            previous = config.get(provider, "default_models", fallback="").split(",")
            default = config.get(provider, "default_model", fallback="")
            if (config.get("strata_t8", "models_dir", fallback="") == str(self.library)
                    and set(previous) == set(ids) and default in ids):
                return
            updated = deepcopy(config)
            updated["strata_t8"]["models_dir"] = str(self.library).replace("%", "%%")
            updated[provider]["default_models"] = ",".join(ids).replace("%", "%%")
            updated[provider]["default_model"] = (default if default in ids else ids[0]).replace("%", "%%")
            save_ini(updated)

    def _spawn(self):
        check_installation(str(self.root))
        python = self.root / "runtime/python/python.exe"
        script = self.root / "portable.py"
        if os.name != "nt" or not python.is_file() or not script.is_file():
            raise ValueError("请检查 Strata-T8 Windows 整合包的安装路径。")
        env = os.environ.copy()
        for key in ("PYTHONHOME", "PYTHONPATH", "STRATA_API_KEY"):
            env.pop(key, None)
        env.update(PYTHONNOUSERSITE="1", PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1")
        startup = subprocess.STARTUPINFO()
        startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startup.wShowWindow = subprocess.SW_HIDE
        proc = subprocess.Popen(
            [str(python), "-X", "utf8", "-u", str(script), "settings",
             "--ui-port", str(self.ui_port), "--no-browser"],
            cwd=self.root, env=env, startupinfo=startup, creationflags=subprocess.CREATE_NEW_CONSOLE,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        deadline = time.monotonic() + 45
        while not self._listening(self.ui_port):
            if proc.poll() is not None or time.monotonic() >= deadline:
                raise RuntimeError("Strata 启动器未能启动，请检查安装路径和管理端口。")
            time.sleep(.25)

    def connect(self, start=False):
        if not self._listening(self.ui_port):
            if not start:
                return None
            if self._listening(self.port):
                raise RuntimeError("推理端口已被独立服务占用，无法接管。")
            self._spawn()
        ident = self._request("/api/identity")
        if (ident.get("service") != "strata-portable-ui" or not ident.get("instance_id")
                or Path(ident["app_root"]).resolve() != self.root):
            raise RuntimeError("管理端口与指定的 Strata 安装不匹配。")
        self.instance = ident["instance_id"]
        match = re.search(rb'<meta name="strata-setup-token" content="([A-Za-z0-9_-]{43})"', self._request("/"))
        if not match:
            raise RuntimeError("无法建立 Strata 启动器会话，请检查整合包版本。")
        self.token = match[1].decode("ascii")
        return self.state()

    def state(self):
        state = self._request("/api/status")
        if state.get("instance_id") != self.instance:
            raise RuntimeError("Strata 启动器已更换，请刷新后重试。")
        if state.get("running") and state["job"]["state"] == "ready":
            if state.get("chat_url", "").rstrip("/") != f"http://127.0.0.1:{self.port}":
                raise RuntimeError("Strata 实际推理端口与插件配置不同，请检查端口占用。")
        return state

    def wait(self, target):
        deadline = time.monotonic() + 240
        while time.monotonic() < deadline:
            state = self.state()
            phase = state["job"]["state"]
            if phase == target:
                return state
            if phase in ("error", "failed") or state["job"].get("error"):
                raise RuntimeError("Strata 操作失败，请打开启动器查看具体错误。")
            time.sleep(.4)
        raise TimeoutError("等待 Strata 超时，请检查启动器状态。")

    def _profile(self, model, state):
        mid = model["api_model_id"]
        deepseek = model["family"] == "deepseek41"
        options = dict(context=32768, vision="no", native_video=False, backend="auto")
        if deepseek:
            options.update(context=8192, speed="full", backend="cuda")
            options.update({k: v for k, v in model.get("deepseek_saved", {}).items() if k in options})
        elif model["family"] == "qwen":
            # The 1214 launcher reports saved DeepSeek settings but omits legacy Qwen settings.
            for path in self.root.glob("strata-*.json"):
                try:
                    cfg = json.loads(path.read_text(encoding="utf-8-sig"))
                    if cfg.get("model_name") != mid:
                        continue
                    args = cfg.get("args", [])
                    if "--max-context" in args:
                        options["context"] = int(args[args.index("--max-context") + 1])
                    if cfg.get("vision"):
                        options.update(vision="gpu" if cfg["vision"].get("gpu", True) else "cpu",
                                       native_video=bool(cfg["vision"].get("native_video")))
                    break
                except (OSError, ValueError, IndexError, TypeError):
                    continue
        if (state.get("model") or {}).get("api_model_id") == mid:
            options.update({k: v for k, v in state["defaults"].items() if k in options})
        speeds = ["full", "faster"] if deepseek else []
        if deepseek and model.get("dspark_available"):
            speeds.append("dspark")
            if model.get("turbo_available"):
                speeds.extend(["balance4", "light3"])
                if model.get("quality_available"):
                    speeds.append("quality")
        visions = ["no"]
        if not model.get("text_only"):
            if deepseek and model.get("vision_available"):
                visions.append("gpu")
            elif model["family"] == "qwen" and state.get("vision_available"):
                visions.extend(["gpu", "cpu"])
            elif model.get("shape_engine") and model.get("vision_available"):
                visions.append("cpu")
        return dict(id=mid, path=model["path"], family=model["family"], options=options,
                    max_context=min(131072, model.get("context_limit") or 131072),
                    speeds=speeds, visions=visions)

    def scan(self, state):
        if not self.library.is_dir():
            raise ValueError("Strata 模型根目录不存在，请在面板中重新选择。")
        models = {}
        for folder in [self.library, *sorted(self.library.iterdir())]:
            if not folder.is_dir() or not folder.resolve().is_relative_to(self.library):
                continue
            try:
                model = self._request("/api/check", {"path": str(folder)})["model"]
            except InvalidModelDirectory:
                continue
            if not model.get("complete") or not model.get("api_model_id"):
                continue
            if Path(model["path"]).resolve() != folder.resolve():
                continue
            mid = model["api_model_id"]
            if mid in models:
                raise ValueError(f"Strata 模型 ID 重复，请检查目录：{mid}")
            models[mid] = self._profile(model, state)
        return models

    def switch(self, profile, changes=None):
        args = dict(profile["options"])
        if changes is not None:
            if not isinstance(changes, dict) or set(changes) - {"context", "vision", "speed", "native_video"}:
                raise ValueError("无效的 Strata 模型设置。")
            args.update(changes)
        if type(args["context"]) is not int or not 512 <= args["context"] <= profile["max_context"]:
            raise ValueError("上下文长度超出模型支持的范围。")
        if args["vision"] not in profile["visions"] or type(args["native_video"]) is not bool:
            raise ValueError("当前模型不支持此视觉设置。")
        if args["vision"] == "no":
            args["native_video"] = False
        if "speed" in args and args["speed"] not in profile["speeds"]:
            raise ValueError("当前模型不支持此推理速度。")
        if args.get("speed") in ("balance4", "quality") and args["vision"] != "no":
            raise ValueError("所选推理速度仅支持文本，请关闭视觉。")
        if profile["family"] == "qwen" and args["native_video"]:
            args["runtime_lane"] = "compat"
        self._request("/api/import", dict(args, path=profile["path"], port=self.port))
        return self.wait("ready")

    def start(self):
        self._request("/api/start", {})
        return self.wait("ready")

    def stop(self):
        self._request("/api/stop", {})
        return self.wait("idle")
