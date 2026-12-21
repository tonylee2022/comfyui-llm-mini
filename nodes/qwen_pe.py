from __future__ import annotations

from uuid import uuid4

from comfy_api.latest import IO

from ..core.config import chat_provider_names, resolve_provider
from ..core.llama_cpp import RUNTIME, UNLOAD_POLICIES, llama_cpp_settings
from ..core.media import tensor_to_data_uri
from ..core.qwen_pe import (
    build_system_prompt,
    build_reverse_t2i_prompt,
    discover_local_pe_models,
    prompt_fingerprint,
    provider_response_outputs,
    response_outputs,
)
from ..core.status import StatusUpdater, get_unique_id
from ..providers.openai_compatible import ApiChatClient, apply_llama_cpp_thinking_level, normalize_chat_kwargs


LOCAL_UNLOAD_POLICIES = list(UNLOAD_POLICIES[1:])
MISSING_T2I_MODEL = "(no local T2I PE GGUF found)"
MISSING_EDIT_MODEL = "(no local Edit PE GGUF found)"
MISSING_VISION_MODEL = "(no local PE mmproj found)"


def _image_tensors(images) -> list:
    if isinstance(images, dict):
        values = list(images.values())
    elif isinstance(images, (list, tuple)):
        values = list(images)
    elif images is None:
        values = []
    else:
        values = [images]
    expanded = []
    for image in values:
        if image is None:
            continue
        if hasattr(image, "shape") and len(image.shape) == 4 and image.shape[0] > 1:
            expanded.extend(image[index : index + 1] for index in range(image.shape[0]))
        else:
            expanded.append(image)
    return expanded


def _local_model_options() -> tuple[list[str], list[str], list[str]]:
    discovered = discover_local_pe_models(llama_cpp_settings().model_root)
    return (
        discovered["t2i"] or [MISSING_T2I_MODEL],
        discovered["edit"] or [MISSING_EDIT_MODEL],
        discovered["vision"] or [MISSING_VISION_MODEL],
    )


def _local_completion(
    model_name: str,
    system_prompt: str,
    user_prompt: str,
    image_tensors: list,
    temperature: float,
    max_tokens: int,
    seed: int,
    thinking_level: str,
    local_unload_policy: str,
    vision_model: str = "",
):
    from openai import OpenAI

    runtime_model = RUNTIME.ensure_model_profile(model_name, vision_model)
    content = [
        {"type": "image_url", "image_url": {"url": tensor_to_data_uri(image)}}
        for image in image_tensors
    ]
    content.append({"type": "text", "text": user_prompt})
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": content if image_tensors else user_prompt},
    ]
    request = apply_llama_cpp_thinking_level(
        {
            "model": runtime_model,
            "messages": messages,
            "temperature": float(temperature),
            "max_tokens": int(max_tokens),
            "seed": int(seed),
            "stream": False,
        },
        thinking_level,
    )
    with RUNTIME.model_session(
        runtime_model,
        local_unload_policy,
        has_images=bool(image_tensors),
    ) as (base_url, api_key):
        client = OpenAI(api_key=api_key, base_url=base_url)
        return client.chat.completions.create(**normalize_chat_kwargs(request))


class QwenImagePERewriteNode(IO.ComfyNode):
    @classmethod
    def define_schema(cls):
        providers = chat_provider_names()
        default_provider = providers[0] if providers else ""
        models = (resolve_provider(default_provider).get("default_models") or [""]) if default_provider else [""]
        t2i_models, edit_models, vision_models = _local_model_options()
        return IO.Schema(
            node_id="LLMMiniQwenImagePERewrite",
            display_name="Qwen Image 2.1 PE Rewrite",
            category="ComfyUI LLM Mini/Prompt Rewrite",
            inputs=[
                IO.String.Input("system_prompt_input", multiline=True, default=""),
                IO.String.Input("user_prompt", multiline=True, default=""),
                IO.Combo.Input("task", options=["t2i", "edit", "reverse_t2i"], default="t2i"),
                IO.Combo.Input("provider", options=providers, default=default_provider),
                IO.Combo.Input("model_name", options=models, default=models[0]),
                IO.Combo.Input("t2i_model", options=t2i_models, default=t2i_models[0]),
                IO.Combo.Input("edit_model", options=edit_models, default=edit_models[0]),
                IO.Combo.Input("vision_model", options=vision_models, default=vision_models[0]),
                IO.Autogrow.Input(
                    "images",
                    template=IO.Autogrow.TemplateNames(
                        IO.Image.Input("image", optional=True),
                        names=[f"image_{i}" for i in range(1, 11)],
                        min=0,
                    ),
                    optional=True,
                    tooltip="Reference images required by edit and reverse_t2i; t2i accepts text only.",
                ),
                IO.Boolean.Input("transparent_rgba", default=False),
                IO.Combo.Input("output_language", options=["Chinese", "English"], default="English"),
                IO.Float.Input("temperature", default=1.0, min=0.0, max=2.0, step=0.05),
                IO.Int.Input("max_tokens", default=24000, min=256, max=128000, step=256),
                IO.Boolean.Input("is_locked", default=True),
                IO.Int.Input("seed", default=42, min=0, max=2147483647, step=1, control_after_generate=True),
                IO.Combo.Input(
                    "thinking_level",
                    options=["auto", "disabled", "low", "medium", "high", "enabled", "max"],
                    default="auto",
                ),
                IO.Combo.Input(
                    "local_unload_policy",
                    options=LOCAL_UNLOAD_POLICIES,
                    default="after_run",
                ),
            ],
            outputs=[
                IO.String.Output("rewritten_prompt"),
                IO.String.Output("wh_ratio"),
                IO.String.Output("ratio_follow"),
            ],
            hidden=[IO.Hidden.unique_id],
        )

    @classmethod
    def fingerprint_inputs(
        cls,
        task="t2i",
        provider="llama_cpp",
        is_locked=True,
        t2i_model="",
        edit_model="",
        vision_model="",
        system_prompt_input="",
        **kwargs,
    ):
        if provider != "llama_cpp" and not is_locked:
            return uuid4().hex
        digest = (
            f"{prompt_fingerprint(task)}\0{t2i_model}\0{edit_model}\0{vision_model}"
            f"\0{str(system_prompt_input or '').strip()}"
        )
        return digest

    @classmethod
    def validate_inputs(cls, **kwargs):
        # provider/model 下拉框会在前端动态联动，不能用启动时默认提供商的静态列表校验。
        return True

    @classmethod
    def execute(
        cls,
        user_prompt,
        task,
        provider,
        model_name,
        t2i_model,
        edit_model,
        vision_model,
        transparent_rgba,
        output_language,
        temperature,
        max_tokens,
        is_locked,
        seed,
        thinking_level,
        local_unload_policy,
        system_prompt_input="",
        images=None,
        unique_id=None,
    ):
        prompt = str(user_prompt or "").strip()
        if not prompt and task != "reverse_t2i":
            raise ValueError("Enter a user prompt for Qwen Image PE rewrite")
        info = resolve_provider(provider)

        image_tensors = _image_tensors(images)
        if len(image_tensors) > 10:
            raise ValueError("Qwen Image PE supports at most 10 input images")
        if task in {"edit", "reverse_t2i"} and not image_tensors:
            raise ValueError(f"{task} requires at least one input image")
        if task == "t2i" and image_tensors:
            raise ValueError("T2I task cannot receive input images; use edit or reverse_t2i")
        if task in {"edit", "reverse_t2i"} and provider != "llama_cpp" and not bool(info.get("supports_image")):
            raise ValueError(f"Provider '{provider}' is not configured for image input")
        if provider != "llama_cpp":
            if model_name in {"click Refresh Models", "点击刷新模型"}:
                model_name = (info.get("default_models") or [""])[0]
            if not str(model_name or "").strip():
                raise ValueError("Select a provider model for Qwen Image PE rewrite")

        node_id = get_unique_id(cls, unique_id)
        with StatusUpdater(node_id, f"Rewriting ({provider}, {task})") as updater:
            try:
                if provider == "llama_cpp":
                    selected_t2i = t2i_model if task in {"t2i", "reverse_t2i"} else ""
                    selected_edit = edit_model if task == "edit" else ""
                    if task == "reverse_t2i":
                        updater.update_status("Generating prompt from reference images")
                        response = _local_completion(
                            selected_t2i,
                            build_system_prompt(
                                "t2i",
                                0,
                                bool(transparent_rgba),
                                output_language,
                                reverse_t2i=True,
                                additional_system_prompt=system_prompt_input,
                            ),
                            build_reverse_t2i_prompt(prompt),
                            image_tensors,
                            temperature,
                            max_tokens,
                            seed,
                            thinking_level,
                            local_unload_policy,
                            vision_model=vision_model,
                        )
                        return response_outputs(
                            response, "t2i", 0, bool(transparent_rgba), selected_t2i, int(max_tokens)
                        )

                    selected_model = selected_t2i if task == "t2i" else selected_edit
                    response = _local_completion(
                        selected_model,
                        build_system_prompt(
                            task,
                            len(image_tensors),
                            bool(transparent_rgba),
                            output_language,
                            additional_system_prompt=system_prompt_input,
                        ),
                        prompt,
                        image_tensors,
                        temperature,
                        max_tokens,
                        seed,
                        thinking_level,
                        local_unload_policy,
                        vision_model=vision_model if task == "edit" else "",
                    )
                    return response_outputs(
                        response,
                        task,
                        len(image_tensors),
                        bool(transparent_rgba),
                        selected_model,
                        int(max_tokens),
                    )

                client = ApiChatClient(
                    provider=provider,
                    model_name=model_name,
                    api_key=info.get("api_key", ""),
                    base_url=info.get("base_url", ""),
                )
                if task == "reverse_t2i":
                    updater.update_status("Generating prompt from reference images")
                    raw, _, reasoning, metadata = client.send(
                        user_prompt=build_reverse_t2i_prompt(prompt),
                        system_prompt=build_system_prompt(
                            "t2i",
                            0,
                            bool(transparent_rgba),
                            output_language,
                            reverse_t2i=True,
                            additional_system_prompt=system_prompt_input,
                        ),
                        temperature=float(temperature),
                        max_tokens=int(max_tokens),
                        image=image_tensors,
                        stream=False,
                        thinking_level=thinking_level,
                        local_unload_policy=local_unload_policy,
                        return_metadata=True,
                    )
                    output_task = "t2i"
                    output_image_count = 0
                else:
                    raw, _, reasoning, metadata = client.send(
                        user_prompt=prompt,
                        system_prompt=build_system_prompt(
                            task,
                            len(image_tensors),
                            bool(transparent_rgba),
                            output_language,
                            additional_system_prompt=system_prompt_input,
                        ),
                        temperature=float(temperature),
                        max_tokens=int(max_tokens),
                        image=image_tensors or None,
                        stream=False,
                        thinking_level=thinking_level,
                        local_unload_policy=local_unload_policy,
                        return_metadata=True,
                    )
                    output_task = task
                    output_image_count = len(image_tensors)
                return provider_response_outputs(
                    raw,
                    reasoning,
                    metadata,
                    output_task,
                    output_image_count,
                    bool(transparent_rgba),
                    int(max_tokens),
                )
            except Exception as exc:
                raise RuntimeError(f"Qwen Image PE request failed: {exc}") from exc


NODE_CLASS_MAPPINGS = {
    "LLMMiniQwenImagePERewrite": QwenImagePERewriteNode,
}

NODE_DISPLAY_NAME_MAPPINGS = {
    "LLMMiniQwenImagePERewrite": "Qwen Image 2.1 PE Rewrite",
}
