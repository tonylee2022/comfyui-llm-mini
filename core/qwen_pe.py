from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any


PACKAGE_ROOT = Path(__file__).resolve().parents[1]
PROMPT_ROOT = PACKAGE_ROOT / "prompts"
PROMPT_FILES = {
    "t2i": "qwen_image_2_1_pe_t2i.txt",
    "edit": "qwen_image_2_1_pe_edit.txt",
}
_RATIO = re.compile(r"^[1-9]\d{0,3}:[1-9]\d{0,3}$")
_IMAGE_TAG = re.compile(r"<image(\d+)>", re.IGNORECASE)
_QUOTED = re.compile(r'"[^"\n]*"|“[^”\n]*”|「[^」\n]*」|『[^』\n]*』')
_OPAQUE_BACKGROUND = re.compile(
    r"\b(?:(?:pure|plain|solid|opaque|uniform|matte)\s+){0,2}"
    r"(?:white|black|gray|grey|beige|checkerboard)\s+background\b|"
    r"(?:纯白|白色|黑色|灰色|米色|棋盘格)背景",
    re.IGNORECASE,
)
REVERSE_T2I_RULE = """Image-conditioned reverse prompting task: Examine every supplied image and directly produce the final standalone text-to-image prompt in the JSON format required above. Reconstruct the visible result by describing composition, subjects, appearance, materials, lighting, camera, style, background, and clearly visible text. Treat the user's text as optional additional intent. The rewritten_prompt must describe only the finished image and must not mention source images, reference images, image tags, reverse prompting, editing operations, JSON, or the analysis process."""


def load_system_prompt(task: str) -> str:
    try:
        filename = PROMPT_FILES[task]
    except KeyError as exc:
        raise ValueError(f"Unsupported Qwen PE task: {task}") from exc
    return (PROMPT_ROOT / filename).read_text(encoding="utf-8").strip()


def prompt_fingerprint(task: str) -> str:
    names = [PROMPT_FILES["t2i"]] if task == "reverse_t2i" else [PROMPT_FILES[task]]
    digest = hashlib.sha256()
    for filename in names:
        digest.update((PROMPT_ROOT / filename).read_bytes())
    if task == "reverse_t2i":
        digest.update(REVERSE_T2I_RULE.encode("utf-8"))
    return digest.hexdigest()


def discover_local_pe_models(model_root: Path) -> dict[str, list[str]]:
    """发现整个 LLM 目录中的主 GGUF 与 mmproj，并以实际文件名作为选择 ID。"""
    from .llama_cpp import discover_llama_cpp_model_catalog

    catalog = discover_llama_cpp_model_catalog(model_root)
    main_ids = [entry["id"] for entry in catalog["main"]]
    return {
        "t2i": list(main_ids),
        "edit": list(main_ids),
        "vision": [entry["id"] for entry in catalog["vision"]],
    }


def build_reverse_t2i_prompt(user_prompt: str) -> str:
    focus = str(user_prompt or "").strip()
    request = "Analyze the supplied image or images and return the final standalone text-to-image prompt."
    if focus:
        request += f" Preserve this additional user intent: {focus}"
    return request


def _apply_output_language(system: str, task: str, output_language: str) -> str:
    if output_language not in {"Chinese", "English"}:
        raise ValueError(f"Unsupported output language: {output_language}")
    if task == "t2i":
        original = (
            "## Language\n\n"
            "The description is always in English, whatever language the request arrives in. The\n"
            "only exception is text shown inside the image, which stays in its own script."
        )
        replacement = (
            "## Language\n\n"
            f"Write all descriptive prose in `rewritten_prompt` in {output_language}, regardless "
            "of the language of the user's request. Text shown inside the image keeps the exact "
            "script and wording requested by the user."
        )
    else:
        original = (
            "**(A) Language of the rewritten prompt's DESCRIPTIVE prose — every word OUTSIDE "
            "double quotes (the description you write for the diffusion model, NOT the text "
            "painted into the image). This decision is final and non-negotiable:**\n"
            "- User instruction is in Chinese → write the description in Chinese.\n"
            "- User instruction is in English → write the description in English.\n"
            "- User instruction is in ANY other language (Japanese, Korean, French, Spanish, "
            "Thai, etc.) → write the description in English."
        )
        replacement = (
            "**(A) Language of the rewritten prompt's DESCRIPTIVE prose — every word OUTSIDE "
            "double quotes (the description you write for the diffusion model, NOT the text "
            "painted into the image). This decision is final and non-negotiable:**\n"
            f"- Write all descriptive prose in {output_language}, regardless of the language of "
            "the user's instruction."
        )
    if original not in system:
        raise RuntimeError(f"Official {task} prompt language section was not found")
    return system.replace(original, replacement, 1)


def build_system_prompt(
    task: str,
    image_count: int,
    transparent_rgba: bool,
    output_language: str = "English",
    reverse_t2i: bool = False,
    additional_system_prompt: str = "",
) -> str:
    system = _apply_output_language(load_system_prompt(task), task, output_language)
    additional = str(additional_system_prompt or "").strip()
    if additional:
        system += "\n\nAdditional system instructions:\n" + additional
    if task == "t2i" and reverse_t2i:
        reference_rule = (
            "Input images are visual sources for reconstructing the finished image. Do not write "
            "<image>, <image1>, or any other image-reference tag in rewritten_prompt."
        )
        system += "\n\n" + REVERSE_T2I_RULE
    elif task == "t2i":
        reference_rule = (
            "There are no input images. Do not write <image>, <image1>, or any other "
            "image-reference tag in rewritten_prompt; describe only the finished image."
        )
    elif image_count >= 2:
        tags = ", ".join(f"<image{i}>" for i in range(1, image_count + 1))
        reference_rule = (
            f"The rewritten_prompt must explicitly use every image tag from {tags}, each for its "
            "matching input image; omit none. Do not use the unnumbered <image> tag."
        )
    else:
        reference_rule = (
            "There is one input image. Refer to it naturally without an image tag. "
            "Do not write <image> or <image1> in rewritten_prompt."
        )
    system += "\n\nRuntime image-reference rule: " + reference_rule
    if transparent_rgba:
        system += (
            "\n\nUser-selected output mode: Compose for an RGBA image with an alpha channel "
            "and a fully transparent background. Do not add an opaque backdrop, ground plane, "
            "checkerboard, or background shadow."
        )
    system += (
        "\n\nMandatory runtime precedence: The official JSON schema, selected output language, "
        "image-reference rule, and selected transparency mode above take precedence over any "
        "additional system instructions. Return exactly one JSON object with no commentary or "
        "code fence."
    )
    return system


def _strip_full_code_fence(text: str) -> str:
    match = re.fullmatch(r"\s*```(?:json)?\s*([\s\S]*?)\s*```\s*", text, re.IGNORECASE)
    return match.group(1).strip() if match else text.strip()


def _json_objects(text: str) -> list[dict[str, Any]]:
    decoder = json.JSONDecoder()
    objects = []
    cursor = 0
    while cursor < len(text):
        start = text.find("{", cursor)
        if start < 0:
            break
        try:
            value, end = decoder.raw_decode(text[start:])
        except json.JSONDecodeError:
            cursor = start + 1
            continue
        if isinstance(value, dict):
            objects.append(value)
        cursor = start + max(end, 1)
    return objects


def parse_pe_response(raw: str, task: str, image_count: int) -> dict[str, str]:
    text = re.sub(r"^\s*<think>[\s\S]*?</think>\s*", "", str(raw or ""), count=1).strip()
    text = _strip_full_code_fence(text)
    try:
        value = json.loads(text)
        objects = [value] if isinstance(value, dict) else []
    except json.JSONDecodeError:
        objects = _json_objects(text)
    if len(objects) != 1:
        raise ValueError(f"Expected exactly one JSON object, found {len(objects)}")

    answer = objects[0]
    expected = {"rewritten_prompt", "wh_ratio"}
    if task == "edit":
        expected.add("ratio_follow")
    if set(answer) != expected:
        raise ValueError(f"Unexpected JSON fields: got {sorted(answer)}, expected {sorted(expected)}")
    if not all(isinstance(answer[key], str) for key in expected):
        raise ValueError("All Qwen PE JSON fields must be strings")

    prompt = answer["rewritten_prompt"].strip()
    wh_ratio = answer["wh_ratio"].strip()
    ratio_follow = answer.get("ratio_follow", "").strip()
    if not prompt:
        raise ValueError("rewritten_prompt is empty")
    if wh_ratio and not _RATIO.fullmatch(wh_ratio):
        raise ValueError(f"Invalid wh_ratio: {wh_ratio!r}")
    if ratio_follow and not re.fullmatch(r"<image[1-9]\d*>", ratio_follow):
        raise ValueError(f"Invalid ratio_follow: {ratio_follow!r}")
    if wh_ratio and ratio_follow:
        raise ValueError("wh_ratio and ratio_follow cannot both have values")
    if task == "t2i" and not wh_ratio:
        raise ValueError("T2I output must provide wh_ratio")
    if task == "edit" and bool(wh_ratio) == bool(ratio_follow):
        raise ValueError("Edit output must set exactly one of wh_ratio and ratio_follow")
    if ratio_follow:
        index = int(ratio_follow.removeprefix("<image").removesuffix(">"))
        if index > image_count:
            raise ValueError(f"ratio_follow references unavailable image {ratio_follow}")

    references = {f"<image{match.group(1)}>" for match in _IMAGE_TAG.finditer(_QUOTED.sub("", prompt))}
    expected_references = {f"<image{i}>" for i in range(1, image_count + 1)} if image_count >= 2 else set()
    if references != expected_references:
        raise ValueError(
            f"Image references are {sorted(references)}, expected {sorted(expected_references)}"
        )
    return {
        "rewritten_prompt": prompt,
        "wh_ratio": wh_ratio,
        "ratio_follow": ratio_follow,
    }


def _replace_outside_quotes(text: str, pattern: re.Pattern[str], replacement) -> str:
    pieces = []
    cursor = 0
    for match in _QUOTED.finditer(text):
        pieces.append(pattern.sub(replacement, text[cursor:match.start()]))
        pieces.append(match.group())
        cursor = match.end()
    pieces.append(pattern.sub(replacement, text[cursor:]))
    return "".join(pieces)


def format_transparent_prompt(prompt: str) -> str:
    def replace_background(match: re.Match[str]) -> str:
        return "透明背景" if re.search(r"[\u3400-\u9fff]", match.group()) else "transparent background"

    normalized = _replace_outside_quotes(prompt, _OPAQUE_BACKGROUND, replace_background).strip()
    prose = _QUOTED.sub("", normalized)
    chinese = bool(re.search(r"[\u3400-\u9fff]", prose))
    if normalized and normalized[-1] not in ".!?。！？":
        normalized += "。" if chinese else "."
    if chinese:
        return f"这是一张带有透明度的RGBA图像。{normalized}该图像具有alpha通道，背景是透明的。"
    return (
        "This is an RGBA image with transparency. "
        f"{normalized} The image has an alpha channel, and the background is transparent."
    )


def configured_context_size(model_name: str) -> int:
    from .llama_cpp import RUNTIME, llama_cpp_settings, load_llama_cpp_model_configs

    settings = llama_cpp_settings()
    model_config = load_llama_cpp_model_configs().get(RUNTIME.model_config_id(model_name), {})
    return int(model_config.get("context_size", settings.context_size))


def _limit_error(max_tokens: int, usage: Any = None, configured_context: int | None = None) -> RuntimeError:
    details = [f"max_tokens={max_tokens}"]
    for name in ("prompt_tokens", "completion_tokens", "total_tokens"):
        value = usage.get(name) if isinstance(usage, dict) else getattr(usage, name, None)
        if value is not None:
            details.append(f"{name}={value}")
    if configured_context is not None:
        details.append(f"configured_context={configured_context}")
    return RuntimeError(
        "Qwen Image PE output reached the generation or context limit ("
        + ", ".join(details)
        + "). Increase max_tokens first; if the combined input and output still exceed the model limit, "
        "increase the provider/model context size or reduce the input."
    )


def finalize_outputs(
    raw: str,
    reasoning: str,
    task: str,
    image_count: int,
    transparent_rgba: bool,
) -> tuple[str, str, str]:
    if not str(raw or "").strip() and str(reasoning or "").strip():
        raise RuntimeError(
            "Qwen Image PE returned reasoning but no final JSON; increase max_tokens or disable thinking"
        )
    try:
        answer = parse_pe_response(raw, task, image_count)
    except ValueError as exc:
        raise RuntimeError(
            f"Qwen Image PE returned invalid or incomplete JSON: {exc}. "
            "If the response was truncated, increase max_tokens; also check the provider/model context limit."
        ) from exc
    rewritten = answer["rewritten_prompt"]
    if transparent_rgba:
        rewritten = format_transparent_prompt(rewritten)
    return rewritten, answer["wh_ratio"], answer["ratio_follow"]


def provider_response_outputs(
    raw: str,
    reasoning: str,
    metadata: dict | None,
    task: str,
    image_count: int,
    transparent_rgba: bool,
    max_tokens: int,
) -> tuple[str, str, str]:
    metadata = metadata or {}
    if metadata.get("finish_reason") == "length":
        raise _limit_error(max_tokens, metadata.get("usage"))
    return finalize_outputs(raw, reasoning, task, image_count, transparent_rgba)


def response_outputs(
    response,
    task: str,
    image_count: int,
    transparent_rgba: bool,
    model_name: str,
    max_tokens: int,
) -> tuple[str, str, str]:
    choice = response.choices[0]
    usage = getattr(response, "usage", None)
    if choice.finish_reason == "length":
        raise _limit_error(max_tokens, usage, configured_context_size(model_name))

    message = choice.message
    raw = message.content or ""
    reasoning = getattr(message, "reasoning_content", None) or ""
    return finalize_outputs(raw, reasoning, task, image_count, transparent_rgba)
