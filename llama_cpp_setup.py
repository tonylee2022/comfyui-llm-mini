from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
import zipfile
from contextlib import ExitStack
from pathlib import Path, PurePosixPath
from typing import Callable

if __package__:
    from .core.llama_cpp import PRIVATE_RUNTIME_CONFIG, PRIVATE_RUNTIME_ROOT, ROUTER_FLAGS, environment_check, install_help
    from .core.llama_cpp_release import Asset, latest_release, select_assets
else:
    # Windows Portable isolates sys.path even when executing this script directly.
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from core.llama_cpp import PRIVATE_RUNTIME_CONFIG, PRIVATE_RUNTIME_ROOT, ROUTER_FLAGS, environment_check, install_help
    from core.llama_cpp_release import Asset, latest_release, select_assets


ProgressCallback = Callable[[str, str], None]


def _progress(callback: ProgressCallback | None, phase: str, message: str) -> None:
    if callback:
        callback(phase, message)


def _architecture() -> str:
    value = platform.machine().lower()
    if value in {"amd64", "x64", "x86_64"}:
        return "x86_64"
    if value in {"arm64", "aarch64"}:
        return "aarch64"
    return value


def _download(asset: Asset, target: Path) -> None:
    """Stream into this installation's temporary directory, verifying before extraction."""
    digest = hashlib.sha256()
    size = 0
    with urllib.request.urlopen(asset.url, timeout=60) as response, target.open("xb") as output:
        for chunk in iter(lambda: response.read(1024 * 1024), b""):
            size += len(chunk)
            if size > asset.size:
                raise RuntimeError(f"下载文件超过官方大小: {asset.filename}")
            digest.update(chunk)
            output.write(chunk)
    if size != asset.size or digest.hexdigest() != asset.sha256:
        raise RuntimeError(f"下载文件大小或 SHA256 校验失败: {asset.filename}")


def _safe_destination(root: Path, name: str) -> Path:
    posix = PurePosixPath(name.replace("\\", "/"))
    if posix.is_absolute() or ".." in posix.parts:
        raise RuntimeError(f"安装包包含不安全路径: {name}")
    destination = (root / Path(*posix.parts)).resolve()
    destination.relative_to(root.resolve())
    return destination


def _extract(archive: Path, destination: Path) -> None:
    if zipfile.is_zipfile(archive):
        with zipfile.ZipFile(archive) as bundle:
            for member in bundle.infolist():
                target = _safe_destination(destination, member.filename)
                if member.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                with bundle.open(member) as source, target.open("wb") as output:
                    shutil.copyfileobj(source, output)
        return
    with tarfile.open(archive, "r:*") as bundle:
        for member in bundle.getmembers():
            target = _safe_destination(destination, member.name)
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            elif member.isfile():
                target.parent.mkdir(parents=True, exist_ok=True)
                source = bundle.extractfile(member)
                if source is None:
                    raise RuntimeError(f"无法读取安装包成员: {member.name}")
                with source, target.open("wb") as output:
                    shutil.copyfileobj(source, output)
                target.chmod(member.mode & 0o777)
            else:
                raise RuntimeError(f"安装包包含不支持的链接或设备文件: {member.name}")


def _find_server(root: Path) -> Path:
    names = {"llama-server.exe", "llama-server"}
    matches = sorted(path for path in root.rglob("*") if path.is_file() and path.name in names)
    if not matches:
        raise RuntimeError("安装包中没有找到 llama-server")
    server = matches[0]
    if os.name != "nt":
        server.chmod(server.stat().st_mode | 0o755)
    return server


def _library_dirs(root: Path) -> list[Path]:
    suffixes = {".dll", ".so", ".dylib"}
    return sorted({path.parent for path in root.rglob("*") if path.is_file() and (path.suffix.lower() in suffixes or ".so." in path.name)})


def _runtime_env(library_dirs: list[Path]) -> dict[str, str]:
    env = os.environ.copy()
    variable = "PATH" if os.name == "nt" else ("DYLD_LIBRARY_PATH" if sys.platform == "darwin" else "LD_LIBRARY_PATH")
    prefix = os.pathsep.join(str(path) for path in library_dirs)
    env[variable] = prefix + (os.pathsep + env[variable] if prefix and env.get(variable) else "")
    return env


def _validate_runtime(server: Path, backend: str, library_dirs: list[Path], commit: str) -> None:
    env = _runtime_env(library_dirs)
    outputs: dict[str, str] = {}
    for flag, timeout in (("--version", 15), ("--list-devices", 30), ("--help", 15)):
        result = subprocess.run([str(server), flag], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout, check=False, env=env, cwd=server.parent)
        outputs[flag] = (result.stdout or "") + (result.stderr or "")
        if result.returncode != 0:
            raise RuntimeError(f"llama-server {flag} 验证失败: {outputs[flag][-500:]}")
    hashes = re.findall(r"\b[0-9a-f]{7,40}\b", outputs["--version"].lower())
    if not any(commit.startswith(value) for value in hashes):
        raise RuntimeError("llama-server 报告的提交与发布信息不一致")
    if any(flag not in outputs["--help"] for flag in ROUTER_FLAGS):
        raise RuntimeError("该 llama-server 不支持所需的多模型 router API")
    devices = outputs["--list-devices"].lower()
    if backend == "cuda" and not re.search(r"\bcuda\d+:", devices):
        raise RuntimeError("CUDA 运行时未检测到 CUDA 设备")
    if backend == "vulkan" and not re.search(r"\bvulkan\d+:", devices):
        raise RuntimeError("Vulkan 运行时未检测到 Vulkan 设备")


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = tempfile.NamedTemporaryFile("w", dir=path.parent, encoding="utf-8", delete=False)
    temporary = Path(handle.name)
    try:
        with handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def runtime_metadata() -> dict:
    root = PRIVATE_RUNTIME_ROOT
    try:
        config = json.loads((root / "runtime_config.json").read_text(encoding="utf-8"))
        if not isinstance(config, dict) or config.get("schema_version") != 1:
            return {}
        server = (root / config["executable"]).resolve()
        server.relative_to((root / "installed").resolve())
        if server.name not in ("llama-server", "llama-server.exe") or not server.is_file():
            return {}
        if not config.get("tag") or not config.get("backend") or not re.fullmatch("[0-9a-f]{40}", config["commit"]):
            return {}
        return config
    except (KeyError, OSError, ValueError, TypeError):
        return {}


def _cleanup_legacy_files(root: Path) -> None:
    """Remove only installer-owned artifacts after a successful switch."""
    downloads = root / ".downloads"
    if downloads.is_dir() and downloads.resolve() == root.resolve() / ".downloads":
        for folder in downloads.iterdir():
            if not re.fullmatch(r"b\d+|v\d+\.\d+\.\d+", folder.name):
                continue
            if not folder.is_dir() or folder.resolve() != downloads.resolve() / folder.name:
                continue
            for item in folder.iterdir():
                if item.is_file() and re.fullmatch(
                    r"(?:llama-[\w.-]+-bin-|cudart-llama-bin-)[\w.-]+\.(?:zip|tar\.gz)(?:\.part)?", item.name
                ):
                    item.unlink()
            if not any(folder.iterdir()):
                folder.rmdir()
        (downloads / "stable.json").unlink(missing_ok=True)
        if not any(downloads.iterdir()):
            downloads.rmdir()

    previous = root / "previous"
    if not previous.is_dir() or previous.resolve() != root.resolve() / "previous":
        return
    config = previous / "runtime_config.json"
    backup = previous / "installed"
    if not config.is_file() or not backup.is_dir() or backup.resolve() != previous.resolve() / "installed":
        return
    info = json.loads(config.read_text(encoding="utf-8"))
    if not isinstance(info, dict) or info.get("schema_version") != 1:
        return
    server = (previous / str(info.get("executable", ""))).resolve()
    if server.is_relative_to(backup.resolve()) and server.name in {"llama-server.exe", "llama-server"} and server.is_file():
        shutil.rmtree(backup)
        config.unlink()
        if not any(previous.iterdir()):
            previous.rmdir()


def _activate(payload: Path, config: dict, force: bool) -> dict:
    root = PRIVATE_RUNTIME_ROOT
    installed = root / "installed"
    if installed.exists() and not force:
        raise RuntimeError("私有运行时已存在，如需替换请加 --force")
    # Keep the old runtime outside the download workspace until metadata commits.
    # If restoration itself fails, its only copy must survive workspace cleanup.
    staging = Path(tempfile.mkdtemp(prefix=".switch-", dir=root))
    saved = staging / "installed"
    try:
        with ExitStack() as undo:
            if installed.exists():
                os.replace(installed, saved)
                undo.callback(os.replace, saved, installed)
            os.replace(payload, installed)
            undo.callback(os.replace, installed, payload)
            _write_json(PRIVATE_RUNTIME_CONFIG, config)
            undo.pop_all()
    except Exception:
        if not saved.exists():
            staging.rmdir()
        raise

    result = {**config, "executable": str(root / config["executable"])}
    try:
        shutil.rmtree(staging)
        _cleanup_legacy_files(root)
    except (OSError, ValueError) as exc:
        result["cleanup_warning"] = f"新版本已安装，但旧文件清理未完成: {exc}"
    return result


def _finish_install(payload: Path, plan: dict, force: bool, progress: ProgressCallback | None) -> dict:
    _progress(progress, "validating", "正在验证版本、Router 参数和计算设备。")
    server = _find_server(payload)
    libraries = _library_dirs(payload)
    _validate_runtime(server, plan["backend"], libraries, plan["commit"])
    config = {
        **{name: plan[name] for name in ("tag", "build_tag", "commit", "backend", "source")},
        "schema_version": 1,
        "executable": str(Path("installed") / server.relative_to(payload)),
        "library_dirs": [str(Path("installed") / path.relative_to(payload)) for path in libraries],
    }
    _progress(progress, "activating", "正在切换私有运行时并清理安装文件。")
    return _activate(payload, config, force)


def _asset_key(backend: str) -> str:
    system = platform.system().lower()
    arch = _architecture()
    if system == "windows":
        if arch != "x86_64":
            raise RuntimeError(f"官方 Windows 私有运行时暂不支持架构: {arch}")
        if backend == "cuda":
            gpu_info = environment_check().get("gpu_info", "")
            return "windows-cuda13" if any(token.startswith("12.") for token in gpu_info.replace(",", " ").split()) else "windows-cuda12"
        if backend == "cpu":
            return "windows-cpu"
        raise RuntimeError(f"Windows 不支持所选私有运行时后端: {backend}")
    if system == "linux":
        if arch not in {"x86_64", "aarch64"}:
            raise RuntimeError(f"官方 Linux 私有运行时暂不支持架构: {arch}")
        if backend not in {"vulkan", "cpu"}:
            raise RuntimeError(f"Linux 预编译包不支持后端: {backend}")
        return f"linux-{backend}-{arch}"
    if system == "darwin":
        if backend == "metal" and arch == "aarch64":
            return "darwin-metal-arm64"
        if backend == "cpu" and arch == "x86_64":
            return "darwin-cpu-x86_64"
        raise RuntimeError(f"macOS 不支持所选私有运行时组合: {backend}/{arch}")
    raise RuntimeError(f"不支持的平台: {system}")


def _select_backend(requested: str) -> str:
    if requested != "auto":
        return requested
    check = environment_check()
    system = platform.system().lower()
    if system == "windows":
        return "cuda" if check.get("nvidia_driver") else "cpu"
    if system == "linux":
        if check.get("nvidia_driver") and check.get("nvcc"):
            return "cuda"
        return "vulkan" if shutil.which("vulkaninfo") else "cpu"
    return "metal" if system == "darwin" and _architecture() == "aarch64" else "cpu"


def _install_prebuilt(plan: dict, assets: list[Asset], force: bool, progress: ProgressCallback | None) -> dict:
    staging = PRIVATE_RUNTIME_ROOT / ".staging"
    staging.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="install-", dir=staging) as temp:
        payload = Path(temp) / "payload"
        payload.mkdir()
        for asset in assets:
            _progress(progress, "downloading", f"正在下载并校验 {asset.filename}")
            archive = Path(temp) / asset.filename
            _download(asset, archive)
            _extract(archive, payload)
            archive.unlink()
        return _finish_install(payload, plan, force, progress)


def _install_cuda_source(
    plan: dict,
    force: bool,
    jobs: int,
    progress: ProgressCallback | None = None,
) -> dict[str, str]:
    missing = [tool for tool in ("git", "cmake", "c++", "nvcc") if not shutil.which(tool)]
    if missing:
        raise RuntimeError("CUDA 源码构建缺少工具: " + ", ".join(missing))
    PRIVATE_RUNTIME_ROOT.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="source-", dir=PRIVATE_RUNTIME_ROOT) as temp:
        source = Path(temp) / "llama.cpp"
        _progress(progress, "downloading", "正在克隆最新正式版的官方 llama.cpp 源码。")
        subprocess.run(["git", "clone", "--filter=blob:none", "--branch", plan["tag"], "https://github.com/ggml-org/llama.cpp.git", str(source)], check=True)
        commit = subprocess.run(["git", "-C", str(source), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
        if commit != plan["commit"]:
            raise RuntimeError(f"源码提交校验失败: {commit}")
        build = source / "build"
        _progress(progress, "building", "正在编译 CUDA llama-server。")
        subprocess.run(["cmake", "-S", str(source), "-B", str(build), "-DGGML_CUDA=ON", "-DGGML_NATIVE=OFF", "-DCMAKE_BUILD_TYPE=Release"], check=True)
        subprocess.run(["cmake", "--build", str(build), "--config", "Release", "--target", "llama-server", "-j", str(jobs)], check=True)
        server = _find_server(build / "bin")
        payload = Path(temp) / "payload"
        shutil.copytree(server.parent, payload)
        return _finish_install(payload, plan, force, progress)


def install_runtime(
    backend: str,
    force: bool,
    dry_run: bool,
    jobs: int,
    progress: ProgressCallback | None = None,
    expected: dict | None = None,
) -> dict:
    _progress(progress, "detecting", "正在检测平台并解析 llama.cpp 正式版。")
    selected = _select_backend(backend)
    source_build = selected == "cuda" and platform.system().lower() == "linux"
    release = latest_release()
    assets = [] if source_build else select_assets(release, _asset_key(selected))
    plan = {
        "backend": selected,
        "source": "pinned-source" if source_build else "official-release",
        "runtime_dir": str(PRIVATE_RUNTIME_ROOT),
        "tag": release["tag"],
        "build_tag": release["build_tag"],
        "commit": release["commit"],
        "checksums": {asset.filename: asset.sha256 for asset in assets},
    }
    if dry_run:
        return plan
    if expected and any(expected.get(k) != v for k, v in plan.items()):
        raise RuntimeError("正式版或安装包已变动，请刷新后重新确认")
    if (PRIVATE_RUNTIME_ROOT / "installed").exists() and not force:
        raise RuntimeError("私有运行时已存在，如需替换请加 --force")
    if source_build:
        return _install_cuda_source(plan, force, jobs, progress)
    return _install_prebuilt(plan, assets, force, progress)


def main() -> int:
    parser = argparse.ArgumentParser(description="llama.cpp setup helper for ComfyUI LLM Mini")
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("check", help="Inspect build tools, llama-server, CUDA, and the configured model directory.")
    install_parser = subparsers.add_parser("print-install", help="Print official llama.cpp build commands without executing them.")
    install_parser.add_argument("--backend", choices=["auto", "cuda", "cpu"], default="auto")
    install_parser.add_argument("--shell", choices=["auto", "bash", "powershell"], default="auto")
    install_parser.add_argument("--ref", default="latest", help="Git ref to check out (default: latest stable).")
    runtime_parser = subparsers.add_parser("install-runtime", help="Explicitly install a verified private llama.cpp runtime inside this plugin.")
    runtime_parser.add_argument("--backend", choices=["auto", "cuda", "vulkan", "metal", "cpu"], default="auto")
    runtime_parser.add_argument("--force", action="store_true", help="Atomically replace an existing private runtime.")
    runtime_parser.add_argument("--dry-run", action="store_true", help="Resolve the stable release without downloading archives or changing files.")
    runtime_parser.add_argument("--jobs", type=int, default=max(1, min(16, os.cpu_count() or 1)))
    args = parser.parse_args()

    if args.command == "check":
        print(json.dumps(environment_check(), ensure_ascii=False, indent=2))
        return 0

    if args.command == "install-runtime":
        if not 1 <= args.jobs <= 128:
            parser.error("--jobs must be between 1 and 128")
        try:
            result = install_runtime(args.backend, args.force, args.dry_run, args.jobs)
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    result = install_help(args.backend, args.shell, args.ref)
    for warning in result["warnings"]:
        print(f"WARNING: {warning}")
    print(f"# backend={result['backend']} shell={result['shell']} ref={result['ref']}")
    for command in result["commands"]:
        print(command)
    print("\n# Explicit private runtime install (runs only when you execute it)")
    for command in result["private_install_commands"]:
        print(command)
    print("\n# LLM Mini config.ini example")
    for line in result["config_examples"]:
        print(line)
    print(f"\n# {result['note']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
