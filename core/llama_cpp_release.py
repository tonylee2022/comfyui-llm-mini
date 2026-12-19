"""Resolve a stable llama.cpp release and its GitHub-verified build artifacts."""

from __future__ import annotations

import hashlib
import json
import re
import urllib.request
from dataclasses import dataclass


REPO = "ggml-org/llama.cpp"
API = f"https://api.github.com/repos/{REPO}/releases"
STABLE = r"v\d+\.\d+\.\d+"
BUILD = r"b\d+"


@dataclass(frozen=True)
class Asset:
    filename: str
    sha256: str
    size: int
    tag: str

    @property
    def url(self) -> str:
        return f"https://github.com/{REPO}/releases/download/{self.tag}/{self.filename}"


def _read(url: str, limit: int) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "ComfyUI-LLM-Mini"})
    with urllib.request.urlopen(request, timeout=20) as response:
        data = response.read(limit + 1)
    if len(data) > limit:
        raise RuntimeError("llama.cpp 发布信息超出大小限制")
    return data


def _release(endpoint: str) -> dict:
    data = json.loads(_read(f"{API}/{endpoint}", 4 * 1024 * 1024))
    if not isinstance(data, dict) or data.get("draft") is not False or not isinstance(data.get("assets"), list):
        raise RuntimeError("无效的 llama.cpp 发布信息")
    return data


def _asset(release: dict, name: str) -> Asset:
    matches = [a for a in release["assets"] if a["name"] == name]
    if len(matches) != 1:
        raise RuntimeError(f"官方发布中缺少唯一的 {name}")
    item = matches[0]
    digest = re.fullmatch(r"sha256:([0-9a-f]{64})", item.get("digest") or "")
    if not digest or item.get("state") != "uploaded" or not isinstance(item.get("size"), int) or item["size"] <= 0:
        raise RuntimeError(f"缺少有效的官方 SHA256 或文件大小: {name}")
    return Asset(name, digest[1], item["size"], release["tag_name"])


def latest_release() -> dict:
    stable = _release("latest")
    tag = stable.get("tag_name", "")
    commit = stable.get("target_commitish", "")
    if stable.get("prerelease") is not False or not re.fullmatch(STABLE, tag):
        raise RuntimeError("GitHub latest 未指向 llama.cpp 正式版")
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise RuntimeError("正式版缺少可验证的提交 ID")
    build = stable
    if any(item["name"] == "nightly-tag.txt" for item in stable["assets"]):
        pointer = _asset(stable, "nightly-tag.txt")
        data = _read(pointer.url, 64)
        if len(data) != pointer.size or hashlib.sha256(data).hexdigest() != pointer.sha256:
            raise RuntimeError("正式版构建标签校验失败")
        build_tag = data.decode("ascii").strip()
        if not re.fullmatch(BUILD, build_tag):
            raise RuntimeError("正式版构建标签格式错误")
        build = _release(f"tags/{build_tag}")
        if build.get("tag_name") != build_tag or build.get("target_commitish") != commit:
            raise RuntimeError("构建标签或提交与正式版不匹配")
    return {"tag": tag, "commit": commit, "build_tag": build["tag_name"], "assets": build["assets"]}


def select_assets(release: dict, key: str) -> list[Asset]:
    tag = release["build_tag"]
    if not re.fullmatch(STABLE, release["tag"]) or not re.fullmatch(f"{STABLE}|{BUILD}", tag):
        raise RuntimeError("无效的正式版或构建标签")
    build = {"tag_name": tag, "assets": release["assets"]}
    prefix = f"llama-{tag}-bin-"
    if key.startswith("windows-cuda"):
        major = key.removeprefix("windows-cuda")
        pattern = re.compile(re.escape(prefix) + rf"win-cuda-({major}\.\d+)-x64\.zip")
        versions = [m[1] for a in build["assets"] if (m := pattern.fullmatch(a["name"]))]
        if not versions:
            raise RuntimeError(f"没有适用于 {key} 的正式版安装包")
        version = max(versions, key=lambda v: int(v.split(".")[1]))
        suffix = f"win-cuda-{version}-x64.zip"
        return [_asset(build, prefix + suffix), _asset(build, "cudart-llama-bin-" + suffix)]
    suffix = {
        "windows-cpu": "win-cpu-x64.zip",
        "linux-vulkan-x86_64": "ubuntu-vulkan-x64.tar.gz",
        "linux-cpu-x86_64": "ubuntu-x64.tar.gz",
        "linux-vulkan-aarch64": "ubuntu-vulkan-arm64.tar.gz",
        "linux-cpu-aarch64": "ubuntu-arm64.tar.gz",
        "darwin-metal-arm64": "macos-arm64.tar.gz",
        "darwin-cpu-x86_64": "macos-x64.tar.gz",
    }.get(key)
    if not suffix:
        raise RuntimeError(f"没有适用于 {key} 的正式版安装包")
    return [_asset(build, prefix + suffix)]
