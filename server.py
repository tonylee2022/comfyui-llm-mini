from __future__ import annotations

import asyncio
import time
import logging

logger = logging.getLogger("LLMMini")

from .core.config import has_api_or_oauth_credentials, has_provider_credentials, load_providers, provider_credential_status, resolve_provider, validate_provider_id
from .core.persona import builtin_persona_path, local_persona_path, resolve_persona_path
from .core.strata import STRATA, is_local_strata
from .core.strata_launcher import can_configure_strata, directory_settings
from .providers.openai_compatible import list_models

_REGISTERED = False


def _provider_payload() -> list[dict]:
    providers = load_providers()
    payload = []
    for provider_id, info in providers.items():
        resolved = resolve_provider(provider_id)
        has_key = has_provider_credentials(provider_id, resolved)
        chat_available = bool(info.get("supports_chat")) and has_api_or_oauth_credentials(provider_id, resolved)
        payload.append(
            {
                "id": provider_id,
                "display_name": info.get("display_name", provider_id),
                "has_credentials": has_key,
                "chat_available": chat_available,
                "local_strata": is_local_strata(provider_id, resolved.get("base_url", "")),
                "managed_strata": can_configure_strata(provider_id, resolved.get("base_url", "")),
                "supports_chat": bool(info.get("supports_chat")),
                "supports_image": bool(info.get("supports_image")),
                "supports_video": bool(info.get("supports_video")),
                "default_models": info.get("default_models", []),
            }
        )
    local = next((item for item in payload if item["id"] == "llama_cpp"), None)
    if local is not None:
        from .core.llama_cpp import discover_llama_cpp_model_catalog, llama_cpp_settings

        catalog = discover_llama_cpp_model_catalog(llama_cpp_settings().model_root)
        local["model_folders"] = {
            item["id"]: item["relative_path"].rpartition("/")[0] for item in catalog["main"]
        }
        vision_by_folder = {}
        for item in catalog["vision"]:
            folder = item["relative_path"].rpartition("/")[0]
            vision_by_folder.setdefault(folder, []).append(item["id"])
        local["vision_by_folder"] = vision_by_folder
        local["lora_models"] = [item["id"] for item in catalog["lora"]]
        # Older saved selections may include adapters as standalone models.
        local["default_models"] = [
            model for model in local["default_models"] if model in local["model_folders"]
        ] or ["click Refresh Models"]
    return payload


def register_routes() -> None:
    global _REGISTERED
    if _REGISTERED:
        return
    try:
        from aiohttp import web
        from server import PromptServer
    except Exception as exc:
        logger.warning(f"PromptServer unavailable, route registration skipped: {exc}")
        return

    def route_error(exc: Exception, **payload):
        payload["error"] = str(exc)
        try:
            from .core.llama_cpp import LlamaCppConflictError
            is_conflict = isinstance(exc, LlamaCppConflictError)
        except Exception:
            is_conflict = False
        status = 409 if is_conflict else 400 if isinstance(exc, ValueError) else 500
        return web.json_response(payload, status=status)

    def json_bool(value, default=False):
        if value is None:
            return default
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            return value.strip().lower() in {"1", "true", "yes", "on"}
        return bool(value)

    @PromptServer.instance.routes.post("/llm-mini/providers")
    async def providers_route(request):
        return web.json_response({"providers": await asyncio.to_thread(_provider_payload)})

    @PromptServer.instance.routes.post("/llm-mini/models")
    async def models_route(request):
        try:
            data = await request.json()
            provider = validate_provider_id(data.get("provider", "openai"))
            resolved = resolve_provider(provider)
            api_key = resolved.get("api_key", "")
            models = await asyncio.to_thread(list_models, provider, api_key, "")
            return web.json_response(
                {
                    "provider": provider,
                    "models": models,
                    "has_credentials": has_provider_credentials(provider, resolved),
                }
            )
        except Exception as exc:
            return route_error(exc, models=[])

    @PromptServer.instance.routes.post("/llm-mini/strata")
    async def strata_route(request):
        # Directory changes are local control-panel operations, never workflow inputs.
        origin = request.headers.get("Origin")
        if (request.remote not in ("127.0.0.1", "::1") or request.content_type != "application/json"
                or (origin and origin != f"{request.scheme}://{request.host}")):
            return web.json_response({"error": "Strata 管理仅允许本机访问。"}, status=403)
        try:
            data = await request.json()
            provider = "strata_t8"
            resolved = resolve_provider(provider)
            action = data.get("action", "status")
            result = await asyncio.to_thread(
                STRATA.control, provider, resolved.get("base_url", ""), resolved.get("api_key", ""),
                action, data.get("model", ""), data.get("settings"), data.get("models_dir"), data.get("install_dir"),
            )
            return web.json_response(result)
        except Exception as exc:
            return route_error(exc, **directory_settings())

    @PromptServer.instance.routes.get("/llm-mini/config/get")
    async def get_config_route(request):
        try:
            provider = validate_provider_id(request.query.get("provider", "openai"))
            resolved = resolve_provider(provider)
            credential_status = provider_credential_status(provider, resolved)
            has_key = has_provider_credentials(provider, resolved)
            return web.json_response({
                "provider": provider,
                "base_url": resolved.get("base_url", ""),
                "managed_strata": can_configure_strata(provider, resolved.get("base_url", "")),
                "backend": resolved.get("backend", "openai_compatible"),
                "has_key": has_key,
                "credential_status": credential_status,
                "supports_chat": bool(resolved.get("supports_chat")),
                "supports_image": bool(resolved.get("supports_image")),
                "supports_video": bool(resolved.get("supports_video")),
            })
        except Exception as exc:
            return route_error(exc)

    @PromptServer.instance.routes.post("/llm-mini/config/save")
    async def save_config_route(request):
        try:
            data = await request.json()
            provider = validate_provider_id(data.get("provider", ""))
            original_provider_raw = str(data.get("original_provider", "") or "").strip()
            original_provider = validate_provider_id(original_provider_raw) if original_provider_raw else provider
            if not provider:
                return web.json_response({"error": "Provider cannot be empty"}, status=400)
            
            api_key = data.get("api_key", "").strip()
            base_url = data.get("base_url", "").strip()
            supports_chat = json_bool(data.get("supports_chat"), True)
            supports_image = json_bool(data.get("supports_image"), False)
            supports_video = json_bool(data.get("supports_video"), False)
            backend = str(data.get("backend", "") or "").strip() or None
            
            from .core.config import rename_provider_config, save_provider_config
            if original_provider != provider:
                await asyncio.to_thread(rename_provider_config, original_provider, provider)
            await asyncio.to_thread(save_provider_config, provider, api_key, base_url, supports_chat, supports_image, supports_video, backend)
            
            try:
                resolved = resolve_provider(provider)
                models = await asyncio.to_thread(list_models, provider, resolved.get("api_key", ""), "")
            except Exception:
                models = []
                
            return web.json_response({
                "success": True,
                "models": models
            })
        except Exception as exc:
            return route_error(exc)

    @PromptServer.instance.routes.post("/llm-mini/config/delete")
    async def delete_config_route(request):
        try:
            data = await request.json()
            provider = validate_provider_id(data.get("provider", ""))
            if not provider:
                return web.json_response({"error": "Provider cannot be empty"}, status=400)
                
            from .core.config import delete_provider_config
            await asyncio.to_thread(delete_provider_config, provider)
            return web.json_response({"success": True})
        except Exception as exc:
            return route_error(exc)

    @PromptServer.instance.routes.post("/llm-mini/config/save-default-models")
    async def save_default_models_route(request):
        try:
            data = await request.json()
            provider = validate_provider_id(data.get("provider", ""))
            if not provider:
                return web.json_response({"error": "Provider cannot be empty"}, status=400)
            default_models = data.get("default_models", [])
            if not isinstance(default_models, list):
                return web.json_response({"error": "default_models must be a list"}, status=400)
            from .core.config import save_provider_default_models
            await asyncio.to_thread(save_provider_default_models, provider, default_models)
            return web.json_response({"success": True})
        except Exception as exc:
            return route_error(exc)

    @PromptServer.instance.routes.post("/llm-mini/oauth/start")
    async def oauth_start_route(request):
        try:
            data = await request.json()
            provider = validate_provider_id(data.get("provider", ""))
            flow = data.get("flow", "browser").strip()
            if not provider:
                return web.json_response({"error": "Provider cannot be empty"}, status=400)
                
            from .core.oauth import start_async_oauth_flow
            res = await asyncio.to_thread(start_async_oauth_flow, provider, flow)
            return web.json_response({
                "success": True,
                "status": res.get("status"),
                "user_code": res.get("user_code"),
                "verification_uri": res.get("verification_uri"),
                "expires_in": res.get("expires_in")
            })
        except Exception as exc:
            return route_error(exc)

    @PromptServer.instance.routes.get("/llm-mini/oauth/status")
    async def oauth_status_route(request):
        try:
            provider = validate_provider_id(request.query.get("provider", ""))
            if not provider:
                return web.json_response({"error": "Provider cannot be empty"}, status=400)
                
            from .core.oauth import get_oauth_state
            state = get_oauth_state(provider)
            
            elapsed = time.time() - state.get("start_time", time.time())
            expires_in = max(0, int(state.get("expires_in", 300) - elapsed))
            
            models = []
            if state.get("status") == "success":
                try:
                    resolved = resolve_provider(provider)
                    models = await asyncio.to_thread(list_models, provider, resolved.get("api_key", ""), "")
                except Exception:
                    pass
                    
            return web.json_response({
                "status": state.get("status"),
                "error": state.get("error"),
                "expires_in": expires_in,
                "models": models
            })
        except Exception as exc:
            return route_error(exc)

    @PromptServer.instance.routes.post("/llm-mini/oauth/cancel")
    async def oauth_cancel_route(request):
        try:
            data = await request.json()
            provider = validate_provider_id(data.get("provider", ""))
            if not provider:
                return web.json_response({"error": "Provider and Code cannot be empty"}, status=400)
            from .core.oauth import cancel_oauth_flow
            await asyncio.to_thread(cancel_oauth_flow, provider)
            return web.json_response({"success": True})
        except Exception as exc:
            return route_error(exc)

    @PromptServer.instance.routes.post("/llm-mini/oauth/submit-code")
    async def oauth_submit_code_route(request):
        try:
            data = await request.json()
            provider = validate_provider_id(data.get("provider", ""))
            code = data.get("code", "").strip()
            if not provider or not code:
                return web.json_response({"error": "Provider and Code cannot be empty"}, status=400)
            
            from .core.oauth import exchange_manual_code
            await asyncio.to_thread(exchange_manual_code, provider, code)
            return web.json_response({"success": True})
        except Exception as exc:
            return route_error(exc)

    @PromptServer.instance.routes.get("/llm-mini/llama/status")
    async def llama_status_route(request):
        try:
            from .core.llama_cpp import RUNTIME

            return web.json_response(await asyncio.to_thread(RUNTIME.status))
        except Exception as exc:
            return route_error(exc)

    @PromptServer.instance.routes.get("/llm-mini/llama/install-help")
    async def llama_install_help_route(request):
        try:
            from .core.llama_cpp import install_help

            backend = request.query.get("backend", "auto")
            shell = request.query.get("shell", "auto")
            ref = request.query.get("ref", "latest")
            return web.json_response(await asyncio.to_thread(install_help, backend, shell, ref))
        except Exception as exc:
            return route_error(exc)

    @PromptServer.instance.routes.get("/llm-mini/llama/runtime/install-status")
    async def llama_runtime_install_status_route(request):
        try:
            from .core.llama_cpp_install import INSTALLER

            backend = request.query.get("backend", "auto")
            refresh = request.query.get("refresh") == "1"
            if request.query.get("rollback") == "1":
                raise ValueError("已移除版本回退功能，请刷新页面")
            return web.json_response(await asyncio.to_thread(INSTALLER.status, backend, refresh))
        except Exception as exc:
            return route_error(exc)

    @PromptServer.instance.routes.post("/llm-mini/llama/runtime/install")
    async def llama_runtime_install_route(request):
        try:
            from .core.llama_cpp_install import INSTALLER

            data = await request.json()
            backend = str(data.get("backend", "auto") or "auto").strip()
            if data.get("rollback"):
                raise ValueError("已移除版本回退功能，请刷新页面")
            state = await asyncio.to_thread(INSTALLER.start, backend, str(data.get("commit", "")))
            return web.json_response(state, status=202)
        except Exception as exc:
            return route_error(exc)

    @PromptServer.instance.routes.post("/llm-mini/llama/config/save")
    async def llama_config_save_route(request):
        try:
            from .core.llama_cpp import RUNTIME, save_llama_cpp_settings

            if RUNTIME.running:
                from .core.llama_cpp import LlamaCppConflictError

                raise LlamaCppConflictError("Stop llama-server before changing its runtime configuration.")
            data = await request.json()
            settings = await asyncio.to_thread(save_llama_cpp_settings, data)
            return web.json_response({"success": True, "settings": settings.__dict__})
        except Exception as exc:
            return route_error(exc)

    @PromptServer.instance.routes.post("/llm-mini/llama/start")
    async def llama_start_route(request):
        try:
            from .core.llama_cpp import RUNTIME

            return web.json_response(await asyncio.to_thread(RUNTIME.start))
        except Exception as exc:
            return route_error(exc)

    @PromptServer.instance.routes.post("/llm-mini/llama/stop")
    async def llama_stop_route(request):
        try:
            from .core.llama_cpp import RUNTIME

            await asyncio.to_thread(RUNTIME.stop)
            return web.json_response({"success": True})
        except Exception as exc:
            return route_error(exc)

    @PromptServer.instance.routes.post("/llm-mini/llama/models/refresh")
    async def llama_models_refresh_route(request):
        try:
            from .core.llama_cpp import RUNTIME

            models = await asyncio.to_thread(RUNTIME.models, True)
            return web.json_response({"models": models})
        except Exception as exc:
            return route_error(exc, models=[])

    @PromptServer.instance.routes.post("/llm-mini/llama/models/load")
    async def llama_model_load_route(request):
        try:
            from .core.llama_cpp import RUNTIME

            data = await request.json()
            model = str(data.get("model", "") or "").strip()
            record = await asyncio.to_thread(RUNTIME.load_model, model)
            return web.json_response({"success": True, "model": record})
        except Exception as exc:
            return route_error(exc)

    @PromptServer.instance.routes.post("/llm-mini/llama/models/config/save")
    async def llama_model_config_save_route(request):
        try:
            from .core.llama_cpp import RUNTIME, save_llama_cpp_model_config
            data = await request.json()
            model = str(data.get("model", "") or "").strip()
            values = data.get("config")
            if values is not None and not isinstance(values, dict):
                raise ValueError("config must be an object.")
            saved = await asyncio.to_thread(save_llama_cpp_model_config, model, values)
            return web.json_response({"success": True, "model": model, "config": saved, "restart_required": RUNTIME.running})
        except Exception as exc:
            return route_error(exc)

    @PromptServer.instance.routes.post("/llm-mini/llama/models/unload")
    async def llama_model_unload_route(request):
        try:
            from .core.llama_cpp import RUNTIME

            data = await request.json()
            model = str(data.get("model", "") or "").strip()
            await asyncio.to_thread(RUNTIME.unload_model, model)
            return web.json_response({"success": True})
        except Exception as exc:
            return route_error(exc)

    @PromptServer.instance.routes.post("/llm-mini/persona/get")
    async def get_persona_route(request):
        try:
            data = await request.json()
            name = data.get("name", "").strip()
            if not name:
                return web.json_response({"content": ""})
            path, source = resolve_persona_path(name)
            if path is None:
                return web.json_response({"error": f"Persona was not found: {name}"}, status=404)
            content = path.read_text(encoding="utf-8")
            return web.json_response({
                "name": name,
                "content": content,
                "source": source,
                "editable": source == "local",
                "overrides_builtin": source == "local" and builtin_persona_path(name).is_file(),
            })
        except Exception as exc:
            return route_error(exc)

    @PromptServer.instance.routes.post("/llm-mini/persona/save")
    async def save_persona_route(request):
        try:
            data = await request.json()
            name = data.get("name", "").strip()
            content = data.get("content", "")
            if not name:
                return web.json_response({"error": "Persona name cannot be empty"}, status=400)
            from .core.config import PERSONA_LOCAL_DIR, persona_files
            PERSONA_LOCAL_DIR.mkdir(exist_ok=True)
            path = local_persona_path(name)
            path.write_text(content, encoding="utf-8")
            return web.json_response({
                "success": True,
                "personas": persona_files(),
                "source": "local",
                "overrides_builtin": builtin_persona_path(name).is_file(),
            })
        except Exception as exc:
            return route_error(exc)

    @PromptServer.instance.routes.post("/llm-mini/persona/delete")
    async def delete_persona_route(request):
        try:
            data = await request.json()
            name = data.get("name", "").strip()
            if not name:
                return web.json_response({"error": "Persona name cannot be empty"}, status=400)
            from .core.config import persona_files
            local_path = local_persona_path(name)
            builtin_exists = builtin_persona_path(name).is_file()
            if not local_path.is_file():
                if builtin_exists:
                    return web.json_response({"error": "Built-in personas cannot be deleted."}, status=403)
                return web.json_response({"error": f"Persona was not found: {name}"}, status=404)
            local_path.unlink()
            return web.json_response({
                "success": True,
                "personas": persona_files(),
                "restored_builtin": builtin_exists,
            })
        except Exception as exc:
            return route_error(exc)

    from .core.chat_cache import CHAT_CACHE_KEYS, register_chat_results
    PromptServer.instance.add_on_prompt_handler(CHAT_CACHE_KEYS.prepare)
    try:
        register_chat_results(PromptServer.instance.app)
    except Exception as exc:
        logger.warning("LLM Mini cross-workflow chat cache unavailable: %s", exc)
    try:
        from .core.llama_cpp import RUNTIME
        RUNTIME.comfy_unload.attach_manual(PromptServer.instance.app)
    except Exception as exc:
        logger.warning("LLM Mini ComfyUI manual unload unavailable: %s", exc)
    _REGISTERED = True
