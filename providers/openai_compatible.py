from __future__ import annotations

import json
import re
import logging

logger = logging.getLogger("LLMMini")
from dataclasses import dataclass

import requests

from ..core.config import normalize_base_url, resolve_provider
from ..core.http_logging import log_http_response
from ..core.interrupt import check_interrupted
from ..core.media import tensor_to_data_uri, video_input_to_base64
from ..core.oauth import resolve_oauth_marker
from ..core.strata import STRATA, is_local_strata
from ..core.strata_launcher import managed_launcher
from .native import list_anthropic_models, list_gemini_models, send_anthropic_chat, send_gemini_sdk_chat


def normalize_chat_kwargs(kwargs: dict) -> dict:
    normalized = dict(kwargs)
    model_name = str(normalized.get("model", "") or "").strip().lower()
    if model_name.startswith("gpt-5") and "max_completion_tokens" not in normalized and "max_tokens" in normalized:
        normalized["max_completion_tokens"] = normalized.pop("max_tokens")
    return normalized


def apply_llama_cpp_thinking_level(kwargs: dict, thinking_level: str) -> dict:
    """将节点的思考开关转换为 llama-server 官方请求参数。"""
    result = dict(kwargs)
    extra_body = dict(result.get("extra_body") or {})
    if thinking_level in {"disabled", "enabled", "low", "medium", "high"}:
        template = dict(extra_body.get("chat_template_kwargs") or {})
        template["enable_thinking"] = thinking_level != "disabled"
        extra_body["chat_template_kwargs"] = template
        if thinking_level == "disabled":
            result["reasoning_effort"] = "none"
    # Local templates accept different effort names. Scale the common token
    # budget instead, always leaving room for the final answer.
    limit = int(result.get("max_tokens") or 0)
    if limit > 0 and thinking_level != "disabled" and "thinking_budget_tokens" not in extra_body:
        quarters = {"low": 1, "high": 3}.get(thinking_level, 2)
        extra_body.setdefault("reasoning_budget_tokens", limit * quarters // 4)
    if not extra_body:
        return result
    result["extra_body"] = extra_body
    return result


def validate_llama_cpp_final_text(response_text: str, reasoning: str, metadata: dict | None = None, max_tokens: int = 0) -> None:
    if response_text.strip():
        return
    if (metadata or {}).get("finish_reason") == "length":
        raise RuntimeError(
            f"llama.cpp reached the generation or context limit before the final answer (max_tokens={max_tokens}). "
            "Increase Max Tokens or the model context size, or shorten the input."
        )
    if reasoning.strip():
        raise RuntimeError(
            "llama.cpp returned reasoning but no final response. Set Thinking Level to Disabled or increase Max Tokens."
        )
    raise RuntimeError("llama.cpp returned an empty response.")


def _completion_metadata(response) -> dict:
    """提取兼容 OpenAI Chat Completions 的截断与 Token 统计信息。"""
    choices = getattr(response, "choices", None) or []
    choice = choices[0] if choices else None
    usage = getattr(response, "usage", None)
    metadata = {"finish_reason": getattr(choice, "finish_reason", None)}
    usage_data = {}
    for name in ("prompt_tokens", "completion_tokens", "total_tokens"):
        value = getattr(usage, name, None)
        if value is not None:
            usage_data[name] = value
    if usage_data:
        metadata["usage"] = usage_data
    return metadata


def _history_without_base64_images(messages: list[dict], strip_images: bool = True) -> list[dict]:
    cleaned_messages = []
    for message in messages:
        cleaned = dict(message)
        content = cleaned.get("content")
        if isinstance(content, list):
            cleaned_content = []
            omitted_image = False
            omitted_video = False
            for item in content:
                if item.get("type") == "input_video":
                    omitted_video = True
                    continue
                if item.get("type") != "image_url" or not strip_images:
                    cleaned_content.append(item)
                    continue
                image_url = item.get("image_url", {})
                url = image_url.get("url", "") if isinstance(image_url, dict) else str(image_url or "")
                if url.startswith("data:"):
                    omitted_image = True
                else:
                    cleaned_content.append(item)
            if omitted_image:
                cleaned_content.append({"type": "text", "text": "[Base64 image omitted from history]"})
            if omitted_video:
                cleaned_content.append({"type": "text", "text": "[Video omitted from history]"})
            cleaned["content"] = cleaned_content
        cleaned_messages.append(cleaned)
    return cleaned_messages




def _codex_messages(messages: list[dict]) -> tuple[str, list[dict]]:
    instructions = "You are a helpful assistant."
    converted = []
    for msg in messages:
        role = msg.get("role", "user")
        content = msg.get("content", "")
        if role == "system":
            instructions = str(content)
            continue
        content_list = []
        text_type = "output_text" if role == "assistant" else "input_text"
        if isinstance(content, list):
            for item in content:
                if item.get("type") == "text":
                    content_list.append({"type": text_type, "text": item.get("text", "")})
                elif item.get("type") == "image_url":
                    image_url = item.get("image_url", {})
                    if isinstance(image_url, dict):
                        image_url = image_url.get("url", "")
                    if image_url:
                        content_list.append({"type": "input_image", "image_url": image_url})
        else:
            content_list.append({"type": text_type, "text": str(content)})
        converted.append({"type": "message", "role": role, "content": content_list})
    return instructions, converted


def call_codex_responses(api_key: str, model: str, messages: list[dict]) -> str:
    check_interrupted()
    instructions, converted = _codex_messages(messages)
    payload = {"model": model, "instructions": instructions, "input": converted, "store": False, "stream": True}
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json", "Accept": "text/event-stream"}
    url = "https://chatgpt.com/backend-api/codex/responses"
    response = requests.post(url, json=payload, headers=headers, stream=True, timeout=120)
    log_http_response("POST", url, response)
    if response.status_code != 200:
        raise RuntimeError(f"Codex Responses error HTTP {response.status_code}: {response.text}")
    chunks = []
    for raw in response.iter_lines():
        check_interrupted()
        if not raw:
            continue
        line = raw.decode("utf-8").strip()
        if not line.startswith("data:"):
            continue
        body = line[5:].strip()
        if body == "[DONE]":
            break
        try:
            event = json.loads(body)
        except json.JSONDecodeError:
            continue
        if event.get("type") in {"response.output_text.delta", "response.text.delta"}:
            chunks.append(event.get("delta") or event.get("text") or "")
    return "".join(chunks).strip()


def list_models(provider: str, api_key: str = "", base_url: str = "") -> list[str]:
    info = resolve_provider(provider, api_key, base_url)
    if managed_launcher(provider, info.get("base_url", "")):
        result = STRATA.control(provider, info["base_url"], info.get("api_key", ""), "scan")
        return [item["id"] for item in result["models"]]
    backend = info.get("backend", "openai_compatible")
    if backend == "llama_cpp":
        from ..core.llama_cpp import RUNTIME

        return [str(item.get("id")) for item in RUNTIME.models(reload=True) if item.get("id")]
    if backend == "anthropic":
        return list_anthropic_models(info.get("api_key", ""), info.get("default_models", []), base_url=info.get("base_url", ""))
    if backend == "gemini":
        return list_gemini_models(info.get("api_key", ""), info.get("default_models", []), base_url=info.get("base_url", ""))
    api_key, base_url, oauth_provider = resolve_oauth_marker(info.get("api_key", ""), provider, info.get("base_url", ""), "")
    if provider == "codex" or oauth_provider == "codex" or "chatgpt.com" in (base_url or ""):
        return info.get("default_models", [])
    endpoint = info.get("models_endpoint") or ""
    if not endpoint:
        return info.get("default_models", [])
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    url = normalize_base_url(base_url) + endpoint.lstrip("/")
    try:
        response = requests.get(url, headers=headers, timeout=10)
        log_http_response("GET", url, response)
    except Exception as e:
        raise RuntimeError(f"Failed to connect to provider '{provider}' at {url}. Please check if the service is running. Error: {e}")
    if response.status_code != 200:
        logger.error(f"Model list failed for {provider}: HTTP {response.status_code} {response.text}")
        return info.get("default_models", [])
    data = response.json()
    models = [item.get("id") for item in data.get("data", []) if item.get("id")]
    default_models = info.get("default_models", [])
    merged = list(models)
    for m in default_models:
        if m and m.lower() != "click refresh models" and m not in merged:
            merged.append(m)
    return merged or default_models


@dataclass
class ApiChatClient:
    provider: str
    model_name: str
    api_key: str
    base_url: str

    def _prepare_extra_parameters(self, extra_parameters: dict | None, thinking_level: str) -> dict:
        extra_parameters = (extra_parameters or {}).copy()
        if thinking_level and thinking_level != "auto":
            model_name_lower = self.model_name.lower()
            is_xai = (
                self.provider == "xai" or
                any(x in model_name_lower for x in ["grok", "build-0.1", "4.20", "4.3"])
            )
            is_gpt5 = any(x in model_name_lower for x in ["gpt-5.4", "gpt-5.5", "gpt-5"])
            is_o_series = any(x in model_name_lower for x in ["o1", "o3"])
            
            is_reasoning_model = is_xai or is_gpt5 or is_o_series
            
            if is_reasoning_model:
                disabled_val = "none" if (is_xai or is_gpt5) else "low"
                effort_map = {
                    "disabled": disabled_val,
                    "low": "low",
                    "medium": "medium",
                    "high": "high"
                }
                extra_parameters["reasoning_effort"] = effort_map.get(thinking_level, "medium")
        return extra_parameters

    def _resolve_credentials(self) -> tuple[str, str, str, str]:
        provider_info = resolve_provider(self.provider, self.api_key, self.base_url)
        backend = provider_info.get("backend", "openai_compatible")
        api_key, base_url, oauth_provider = resolve_oauth_marker(
            provider_info.get("api_key", ""),
            self.provider,
            provider_info.get("base_url", ""),
            self.model_name
        )
        base_url = normalize_base_url(base_url)
        if not api_key and self.provider not in {"ollama", "llama_cpp"} and backend != "llama_cpp":
            raise RuntimeError("No API key or OAuth token found for selected provider.")
        return api_key, base_url, oauth_provider, backend

    def _build_messages(self, system_prompt: str, user_prompt: str, history_json: str, image, image_url: str, video_data: str = "") -> list[dict]:
        try:
            messages = json.loads(history_json) if history_json else [{"role": "system", "content": system_prompt}]
        except json.JSONDecodeError:
            messages = [{"role": "system", "content": system_prompt}]
        if messages and messages[0].get("role") == "system":
            messages[0]["content"] = system_prompt
        else:
            messages.insert(0, {"role": "system", "content": system_prompt})
        
        content = user_prompt
        image_items = []
        if image is not None:
            tensors = list(image) if isinstance(image, (list, tuple)) else [image]
            expanded_tensors = []
            for t in tensors:
                if t is not None:
                    if hasattr(t, "shape") and len(t.shape) == 4 and t.shape[0] > 1:
                        for b in range(t.shape[0]):
                            expanded_tensors.append(t[b : b + 1])
                    else:
                        expanded_tensors.append(t)
            image_items.extend({"type": "image_url", "image_url": {"url": tensor_to_data_uri(t)}} for t in expanded_tensors if t is not None)
        
        clean_url = str(image_url or "").strip()
        if clean_url and (clean_url.startswith("http://") or clean_url.startswith("https://") or clean_url.startswith("data:")):
            image_items.append({"type": "image_url", "image_url": {"url": clean_url}})
        
        media_items = list(image_items)
        if video_data:
            media_items.append({"type": "input_video", "input_video": {"data": video_data}})
        if media_items:
            content = [{"type": "text", "text": user_prompt}, *media_items]
        
        messages.append({"role": "user", "content": content})
        return messages

    def _extract_reasoning(self, response_text: str, api_reasoning: str) -> tuple[str, str]:
        reasoning = ""
        if api_reasoning:
            reasoning = api_reasoning.strip()
        else:
            match = re.search(r"<think>(.*?)</think>", response_text, re.DOTALL)
            if match:
                reasoning = match.group(1).strip()
                response_text = response_text.replace(match.group(0), "").strip()
        return reasoning, response_text

    def send(self, user_prompt: str, system_prompt: str, temperature: float, max_tokens: int, history_json: str = "", image=None, image_url: str = "", stream: bool = False, extra_parameters: dict | None = None, thinking_level: str = "auto", retain_images_in_history: bool = False, local_unload_policy: str = "inherit", video=None, return_metadata: bool = False, local_vision_model: str = "", local_lora: str = "", lora_scale: float = 1.0):
        api_key, base_url, oauth_provider, backend = self._resolve_credentials()
        if backend == "llama_cpp":
            extra_parameters = apply_llama_cpp_thinking_level(
                {"max_tokens": max_tokens, **(extra_parameters or {})}, thinking_level
            )
        elif is_local_strata(self.provider, base_url):
            extra_parameters = dict(extra_parameters or {})
            effort = {"disabled": "none", "low": "low", "medium": "medium",
                      "high": "high", "max": "max", "enabled": "high"}.get(thinking_level)
            if effort:
                extra_parameters["reasoning_effort"] = effort
        else:
            extra_parameters = self._prepare_extra_parameters(extra_parameters, thinking_level)
        if backend == "gemini" and thinking_level:
            extra_parameters["thinking_level"] = thinking_level
        
        if video is not None and backend != "llama_cpp":
            raise RuntimeError("Video input is currently supported only by the llama_cpp provider.")
        video_data = video_input_to_base64(video) if video is not None else ""
        messages = self._build_messages(system_prompt, user_prompt, history_json, image, image_url, video_data)
        api_reasoning = ""
        response_metadata = {}
        
        if backend == "llama_cpp":
            from openai import OpenAI
            from ..core.llama_cpp import RUNTIME

            has_images = any(
                isinstance(message.get("content"), list)
                and any(item.get("type") == "image_url" for item in message.get("content", []))
                for message in messages
            )
            has_video = any(
                isinstance(message.get("content"), list)
                and any(item.get("type") == "input_video" for item in message.get("content", []))
                for message in messages
            )
            selected_vision = str(local_vision_model or "").strip()
            if selected_vision.lower() in {"none", "(none)"}:
                selected_vision = ""
            if (has_images or has_video) and not selected_vision:
                raise RuntimeError(
                    "Select a vision model (mmproj) from the main model's folder for images or video."
                )
            selected_lora = str(local_lora or "").strip()
            if selected_lora.lower() in {"none", "(none)"}:
                selected_lora = ""
            if selected_lora:
                scale = float(lora_scale)
                if not -10.0 <= scale <= 10.0:
                    raise ValueError("LoRA scale must be between -10 and 10.")
                if scale == 0:
                    selected_lora = ""
                else:
                    extra_parameters.setdefault("extra_body", {})["lora"] = [{"id": 0, "scale": scale}]
            runtime_model = RUNTIME.ensure_model_profile(
                self.model_name, selected_vision if (has_images or has_video) else "", selected_lora,
                require_same_vision_folder=True,
            )
            with RUNTIME.model_session(runtime_model, local_unload_policy, has_images=has_images, has_video=has_video) as (local_base_url, local_api_key):
                client = OpenAI(api_key=local_api_key, base_url=local_base_url)
                response = client.chat.completions.create(
                    **normalize_chat_kwargs({"model": runtime_model, "messages": messages, "temperature": temperature, "max_tokens": max_tokens, "stream": stream, **extra_parameters})
                )
                if stream:
                    content_chunks = []
                    reasoning_chunks = []
                    for chunk in response:
                        check_interrupted()
                        if chunk.choices:
                            if getattr(chunk.choices[0], "finish_reason", None):
                                response_metadata = _completion_metadata(chunk)
                            delta = chunk.choices[0].delta
                            content_chunks.append(delta.content or "")
                            r_content = getattr(delta, "reasoning_content", None)
                            if r_content:
                                reasoning_chunks.append(r_content)
                    response_text = "".join(content_chunks)
                    api_reasoning = "".join(reasoning_chunks)
                else:
                    response_metadata = _completion_metadata(response)
                    message = response.choices[0].message
                    response_text = message.content or ""
                    api_reasoning = getattr(message, "reasoning_content", None) or ""
        elif backend == "anthropic":
            response_text = send_anthropic_chat(api_key, self.model_name, messages, temperature, max_tokens, stream, extra_parameters, base_url=base_url)
        elif backend == "gemini":
            response_text = send_gemini_sdk_chat(api_key, self.model_name, messages, temperature, max_tokens, extra_parameters, base_url=base_url)
        elif "chatgpt.com" in base_url or oauth_provider == "codex":
            response_text = call_codex_responses(api_key, self.model_name, messages)
        else:
            from openai import OpenAI

            with STRATA.model_session(self.provider, base_url, api_key, self.model_name, local_unload_policy):
                client = OpenAI(api_key=api_key or "ollama", base_url=base_url)
                def verify_model(item):
                    actual = getattr(item, "model", None)
                    if is_local_strata(self.provider, base_url) and actual and actual != self.model_name:
                        raise RuntimeError(f"Strata 返回的模型为 {actual}，与请求的 {self.model_name} 不符。")

                response = client.chat.completions.create(
                    **normalize_chat_kwargs({"model": self.model_name, "messages": messages, "temperature": temperature, "max_tokens": max_tokens, "stream": stream, **extra_parameters})
                )
                if stream:
                    content_chunks = []
                    reasoning_chunks = []
                    for chunk in response:
                        verify_model(chunk)
                        if chunk.choices:
                            delta = chunk.choices[0].delta
                            content_chunks.append(delta.content or "")
                            r_content = getattr(delta, "reasoning_content", None)
                            if r_content:
                                reasoning_chunks.append(r_content)
                    response_text = "".join(content_chunks)
                    api_reasoning = "".join(reasoning_chunks)
                else:
                    verify_model(response)
                    response_metadata = _completion_metadata(response)
                    message = response.choices[0].message
                    response_text = message.content or ""
                    api_reasoning = getattr(message, "reasoning_content", None) or ""
        
        reasoning, response_text = self._extract_reasoning(response_text, api_reasoning)
        if backend == "llama_cpp":
            validate_llama_cpp_final_text(response_text, reasoning, response_metadata, max_tokens)
        messages.append({"role": "assistant", "content": response_text})
        output_messages = _history_without_base64_images(messages, strip_images=not retain_images_in_history)
        result = (response_text, json.dumps(output_messages, ensure_ascii=False, indent=2), reasoning)
        return (*result, response_metadata) if return_metadata else result
