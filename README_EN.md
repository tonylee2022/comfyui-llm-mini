[English](README_EN.md) | [中文](README.md)

# ComfyUI LLM Mini

Lightweight ComfyUI nodes for LLM provider access, personas, image generation, and xAI video.

## Installation

1. Navigate to ComfyUI's `custom_nodes` directory:
   ```bash
   cd ComfyUI/custom_nodes
   ```
2. Clone this repository:
   ```bash
   git clone https://github.com/tonylee2022/comfyui-llm-mini.git
   ```
3. Install the dependencies:
   ```bash
   cd comfyui-llm-mini
   pip install -r requirements.txt
   ```
   *Note: If you are using the ComfyUI Portable version, please install using the embedded Python, e.g.: `..\..\..\python_embeded\python.exe -m pip install -r requirements.txt`.*
4. Copy the example configuration file to `config.ini`:
   ```bash
   cp config.example.ini config.ini
   ```
   *(For Windows systems, use `copy config.example.ini config.ini`)*

## Features

- API Chat uses model lists saved by Provider Manager and can also refresh/configure the current provider model list directly from the chat node.
- API Chat only lists chat providers with a valid API key or OAuth credential.
- API key, environment variable, Codex OAuth, and xAI OAuth credential paths.
- OpenAI-compatible, Claude, Gemini, xAI, and Codex chat providers.
- Project-managed llama.cpp local GGUF text/vision models with per-run, warm, or idle unloading.
- A Qwen Image 2.1 PE rewrite node with the official T2I/Edit templates and split prompt/ratio outputs.
- Git-tracked built-in personas from `persona/*.txt` and Git-ignored local personas from `persona_local/*.txt` as system prompt inputs.
- A dedicated Translation node with selectable provider, model, source language, target language, tone, and tone strength.
- Separate OpenAI and Codex image nodes with provider-scoped backend implementations.
- xAI Imagine and xAI Video nodes.
- Google Veo 2, Veo 3, and Veo 3 First-Last-Frame video generation nodes.
- API Chat strips Base64 images from output history by default to keep workflow files small, with an opt-in `retain_images_in_history` switch to retain them.
- With Lock Cache off, API Chat generates a fresh response on every run. Turn it on after a successful run to reuse that response and history immediately. Switching workflows in the same client can restore Chat results evicted from ComfyUI's execution cache. Changing the model, prompt or upstream inputs invalidates the match.
- Each API Chat node keeps only its last successful response and history per client and workflow. A successful generation replaces the previous result. Failed or cancelled requests leave it intact. Reverting to an earlier prompt triggers a new generation. The plugin uses ComfyUI's CacheProvider API with a shared 64 MiB memory budget. Restarting, exceeding the budget, disabling caching or using a version without this API may require a new request.

## Configuration

The recommended entry point is the `Provider Manager` node inside the ComfyUI canvas. Use it for API keys, OAuth authorization, model list management, and custom provider setup.

### Provider Manager

1. Add a `Provider Manager` node.
2. Select an existing provider, or select `custom_provider` and enter a new Provider ID.
3. Fill `Base URL`, `API Key`, and enable the chat/image/video capabilities you need.
4. Click `Save Config`. API Chat only lists chat-capable providers with valid credentials.
5. For Codex or xAI, use `Browser OAuth` or `Device Code OAuth` directly in the node. Device codes are shown in a popup where they can be copied into the authorization page.
6. Click `Refresh & Configure Model List` to fetch available models, then select the models you want to keep. You can apply the selection temporarily to the current canvas or save it as the provider's static default list.
7. Use `Custom Model ID` to add model names that are usable but not returned by the provider model-list endpoint.

API Chat also includes the same model-list shortcut for the currently selected chat provider. Use Provider Manager for full provider creation, deletion, OAuth, and capability configuration.

### Persona Management

`persona/` contains built-in templates distributed and updated with the plugin and is read-only in Persona Manager. `persona_local/` contains user templates and is created automatically during installation, startup, or the first save. Saving edits to a built-in persona creates a same-name local override without modifying tracked files. Local overrides take precedence, and deleting one reveals the built-in version again. Creating, renaming, or deleting a local persona refreshes persona selectors on the current graph.

### llama.cpp Local Models

llama.cpp is installed privately under this plugin's Git-ignored `runtime/llama_cpp`; GGUF models remain shared in `ComfyUI/models/LLM`. On a first installation through ComfyUI-Manager, the root `install.py` detects the platform and attempts to install the latest verified stable runtime. Failure does not block the node installation, and Provider Manager can retry later. Provider Manager downloads or builds only after the user confirms `Install / Upgrade llama.cpp (stable)`; it never runs silently during ComfyUI startup. Discovery order is configured absolute path, plugin-private runtime, then `PATH`.

```bash
python3 llama_cpp_setup.py check
python3 llama_cpp_setup.py print-install
python3 llama_cpp_setup.py print-install --backend auto
python3 llama_cpp_setup.py print-install --backend cuda --shell bash
python3 llama_cpp_setup.py install-runtime --backend auto --dry-run
python3 llama_cpp_setup.py install-runtime --backend auto
```

- WSL/Linux uses a native Linux runtime. With an NVIDIA driver, CUDA Toolkit, and `nvcc`, it builds CUDA from the stable release commit; otherwise it selects an official Vulkan package when `vulkaninfo` is available, or CPU.
- Windows Portable: from the plugin directory run `..\..\..\python_embeded\python.exe llama_cpp_setup.py install-runtime --backend auto`.
- Windows Desktop: run the same command with the Python executable that actually launches that ComfyUI installation. NVIDIA systems use SHA256-verified official Windows CUDA archives.
- The installer follows GitHub's latest stable release. If the release specifies a build through `nightly-tag.txt`, it verifies the file's SHA256 and checks that both releases share the same commit. Each archive must match its official size and SHA256. The installer also checks the server commit, router flags and device before switching.
- In Provider Manager, select `llama_cpp` and click **Install / Upgrade llama.cpp (stable)** to review the target before confirming. Each install or repair downloads the required packages and dependencies. Verified archives are extracted in a temporary directory and discarded. After a successful switch, only the active runtime is kept. The installer also clears its legacy archives and backup. A failed download or validation leaves the existing runtime intact. A failed switch triggers automatic restoration. A configured executable still takes precedence.
- Use `install-runtime --dry-run` to preview. Stop the router before running `install-runtime --force` to upgrade or repair. Windows Portable users should use the embedded Python. The installer never downloads models.
- Local API Chat and Qwen PE share thinking controls. Auto lets the template choose whether to think. Auto, Enabled and Medium budget half of Max Tokens for reasoning, Low one quarter and High three quarters. These limits depend on runtime and template support. If generation is still truncated, check Max Tokens and the context size.
- Node updates do not automatically upgrade the runtime. Provider Manager can explicitly install, upgrade, or repair it: active requests cause a conflict, new requests are blocked during maintenance, and the old runtime is replaced only after validation succeeds.

Place GGUF files in the default `ComfyUI/models/LLM` directory, or select `llama_cpp` in Provider Manager and configure another absolute directory. The plugin recursively lists main models, vision projectors with `mmproj` in the filename, and GGUF LoRA adapters separately. API Chat requires the projector to be in the same folder as the main model. LoRA adapters may be in other folders. Provider Manager offers Check, Copy Install Help, Install/Upgrade, Start/Stop, Refresh, Load, and Unload controls. The managed router binds only to `127.0.0.1` and uses a dynamic port and temporary API key.

Use `Configure` in the model manager to override context size, GPU layers, parallel slots, batch sizes, CPU threads, Flash Attention, KV cache types, maximum visual tokens per frame, video analysis FPS, and MTP speculative decoding for each model, or add validated advanced `name = value` parameters. MTP requires a GGUF with compatible NextN/MTP layers, and the draft token count should match the model capability. Image and video input support can be auto-detected, manually enabled, or manually disabled. Per-model overrides take precedence over router metadata, but enabling a modality cannot add a capability absent from the GGUF/mmproj. Empty runtime fields inherit Provider Manager defaults and are written to the official `--models-preset` INI, taking effect after a managed-router restart. Modality overrides are plugin metadata, apply immediately, and are not passed as llama-server arguments. With the default `models_max=1`, text and vision models do not accidentally remain resident together; a vision model's main GGUF and mmproj still load as one complete instance.

When API Chat uses `llama_cpp`, choose one compatible GGUF adapter under **Local LoRA**. **LoRA Strength** defaults to `1.0` and accepts values from `-10` to `10`. Select `None` or set the strength to `0` to disable it. The list displays relative paths, with files in the main model’s folder first. After adding files, click **Refresh & Configure Model List**. The plugin checks for `adapter.type=lora` in the GGUF header and falls back to a separate `LoRA` filename token when type information is missing. Each node sets its own strength per request without reloading the same adapter.

API Chat lists only mmproj files in the selected main model’s folder, excluding subfolders. Switching models or refreshing the list selects a single match automatically. With multiple matches, the node keeps a valid selection or waits for you to choose one. With no matches, only `None` is available. Text-only requests skip the projector. Images, image URLs, retained images, and videos require a selected projector from the same folder. The runtime registers combinations of main models, optional LoRAs and projectors on demand. The plugin does not pre-enumerate every combination, and internal profiles stay hidden from model selectors. The first use of a new combination hot-reloads only the router's model list and does not restart the router. The optional `VIDEO` input accepts a ComfyUI `Load Video` output. The plugin prefers the VIDEO object's original file or bytes, does not configure a llama-server media directory, and does not proactively transcode, resize, or change the source frame rate. It sends the video through the official `input_video.data` field, limits one video to 200 MiB, and always removes video data from `history_json`. llama.cpp analyzes video at 4 FPS by default, and the main-model `Video Analysis FPS` field can override it. After loading, the combination must actually advertise `video` in `architecture.input_modalities`, otherwise the request fails before inference. Use `Max Visual Tokens / Frame` together with video analysis FPS to control context and memory use for longer videos.

API Chat, Translation and Qwen Image 2.1 PE Rewrite expose a local unload policy with `llama_cpp`. The default `after_run` unloads after the last request. Use `keep_warm` for residency or `idle` for a timeout. Choose `comfy` to reuse the model until ComfyUI needs VRAM for another model. Under pressure, only idle instances using this policy are eligible. Unloading releases the main model, projector, LoRA and KV cache together and keeps the router running.

ComfyUI's manual unload-all action releases all idle instances managed by this plugin, including `keep_warm` instances. Loading and active instances are skipped. Repeat the action after they finish if needed. The plugin wraps `free_memory()` on the first `comfy` request. It checks ComfyUI's memory reading against NVIDIA NVML when available. Without NVML, the ComfyUI reading alone may overestimate available VRAM on Windows. If the hook is incompatible, the plugin logs a warning and uses `after_run`. Allocations outside ComfyUI's memory manager do not trigger this hook.

Provider Manager's ComfyUI Memory Policy controls the reverse direction. The default `auto` tries to release ComfyUI models before loading an LLM when available VRAM appears insufficient. Select `keep` to disable that behavior.

### Local Strata-T8 management

Configure the local `strata_t8` provider at `http://127.0.0.1:<port>/v1`. The Windows portable package defaults to inference port 8080 and launcher port 17880. See [config.example.ini](config.example.ini) for custom launcher ports.

In **Manage Strata-T8**, paste absolute paths or use **Browse** for each folder.

1. **Install folder** selects the trusted package root containing `portable.py` and `runtime`. **Save install path** checks the files and protocol version. Close the previous launcher before starting a different installation.
2. **Model folder** accepts a single model folder or its parent. **Preview models** shows the detected IDs. **Save model path** updates node dropdowns immediately. Neither action switches the running model. Missing folders and folders without complete models leave the saved settings intact.

Choose `strata_t8` in API Chat or Provider Manager and select **Manage Strata-T8**. The panel starts the background launcher if needed and scans the model root and its immediate subdirectories. You can check VRAM, start or stop the inference service, unload the model, and configure context and vision per model. DeepSeek speed and chat reasoning effort are independent. **Apply and switch** saves the settings in Strata and restarts the shared backend, affecting other clients.

Each node requests its own model. The plugin starts or switches the backend, checks its identity and waits for readiness before sending the request. The first request loads weights. Group consecutive calls by model to avoid repeated restarts. Unlock the Chat cache when testing. Auto leaves reasoning effort to the model, Disabled sends `none`, and the other levels send `low`, `medium`, `high` or `max`.

#### Memory management without launcher control

Start Strata-T8 and configure an OpenAI-compatible provider named `strata_t8` in Provider Manager. The aliases `strata` and `strata-t8` also work. Enter the actual loopback URL, for example `http://127.0.0.1:8080/v1`, refresh models and select the active model. API Chat, Translation and Qwen Image 2.1 PE Rewrite support the four policies above. For consecutive calls, select `comfy` on each node. A separate Strata Control unload node still executes independently.

The plugin uses the same server's `/v1/status` and `/v1/unload` endpoints. It requires protocol 1 with automatic loading and leaves the HTTP service running. It tracks only local models used by the plugin and skips stale unloads after a server or model change or another client's request. Chat cache hits do not take control of a model.

Idle seconds and ComfyUI Memory Policy use the llama.cpp settings in Provider Manager. With `comfy` and `auto`, a cold Strata start first releases eligible ComfyUI models and unused cache on the current CUDA device. Select `keep` to disable this step.

### Qwen Image 2.1 PE Prompt Rewrite

`Qwen Image 2.1 PE Rewrite` reuses API Chat's configured providers and fixed model lists, while also supporting the project-managed llama.cpp router and local GGUFs. The task is explicit: `t2i` accepts text only, `edit` accepts images plus an editing instruction, and `reverse_t2i` uses the selected T2I main model plus vision model to generate the final reusable text-to-image prompt in one inference. Local mode configures `t2i_model`, `edit_model`, and `vision_model` (mmproj) separately; the Edit model is used only by `edit` and does not participate in `reverse_t2i`. All three lists scan the complete LLM directory tree: files do not need to be stored in a Qwen PE directory, and T2I, Edit, and vision files are not paired by filename. Both main-model lists exclude projectors and LoRA adapters. Select a projector independently from the vision list. Files use their actual filename without `.gguf` as the selection ID, with a stable suffix when names collide; directories only organize files. `t2i` loads the selected main model without a projector. For `edit` and `reverse_t2i`, the runtime registers the corresponding internal main-model-plus-mmproj profile only when it is first used; it neither pre-generates every combination nor restarts the router. Incompatible combinations fail during llama.cpp loading. Non-local mode continues to use `provider + model_name`; Edit and reverse-T2I require the provider to declare image-input support in Provider Manager. The node accepts up to 10 reference images and uses API Chat's existing image rule: inputs above roughly 4MP are proportionally downscaled before upload without changing the original ComfyUI `IMAGE`.

The node exposes `rewritten_prompt`, `wh_ratio`, and `ratio_follow` separately. The optional multiline `system_prompt_input` widget accepts additional system requirements. Its content is appended after the official template, while the node's required structured-output, image-reference, language, and transparency runtime rules remain last. It is intended for extra style or content constraints rather than another copy of the complete official template. Output language can be Chinese or English (English by default) and constrains only the descriptive prose in `rewritten_prompt`; exact text intended for the image, proper nouns, and `<imageN>` tags are not translated. `reverse_t2i` performs one inference: the T2I main model uses the selected vision model to read the images and directly returns the final prompt in the T2I JSON structure, avoiding detail loss through an intermediate visual description. `transparent_rgba` adds RGBA, alpha-channel, and transparent-background requirements to the final T2I/Edit system prompt and rewritten result; actual alpha output still depends on the downstream image model, VAE, and save path. `seed` is sent only to llama.cpp. Local mode keeps the seed and its control-after-generate widget and hides Lock Cache. Non-local mode hides the seed and its linked control and exposes Lock Cache: enabled reuses ComfyUI's result for identical inputs, while disabled requests the provider on every execution and may incur additional charges. `max_tokens` is the generation limit for the model call. If output is truncated by the generation or context limit, the node reports token usage when the provider exposes it and does not retry with thinking disabled. Increase the output limit first, then check the model context limit if needed. Local context size remains a per-model setting in Provider Manager; restart the llama.cpp router after model-file or configuration changes. A non-local model is an ordinary Chat/Vision call using the same template flow, not the official PE weights; quality and cost depend on the selected service.

The bundled official prompt templates are governed by the separate [Qwen Research License](LICENSE-QWEN-RESEARCH), which limits them to non-commercial research or evaluation; they are not relicensed under this project's AGPL-3.0 license.

### File And CLI Fallbacks

If you prefer manual configuration, copy `config.example.ini` to `config.ini` and fill provider API keys there.

Codex and xAI OAuth also keep a command-line fallback:

```bash
python oauth_login.py  # Default interactive mode, prompts for provider and flow
python oauth_login.py --provider codex --flow device
python oauth_login.py --provider codex --flow browser
python oauth_login.py --provider xai --flow device
python oauth_login.py --provider xai --flow browser
```

Running without arguments prompts for both provider and login flow. `device` is device-code authorization. `browser` is the browser login / local callback PKCE flow; `redirect` remains available as an alias. For normal use, prefer Provider Manager instead of running these commands manually.

API key providers read `config.ini` first, then environment variables. OAuth providers use their saved token.

### Custom Providers

Create custom providers from `Provider Manager`:

1. Select `custom_provider` in the `provider` menu.
2. Enter a new Provider ID in `new_provider_id`.
3. Fill the service `Base URL` and `API Key`.
4. Select `Chat Backend`. Use `openai_compatible` for OpenAI-compatible APIs and `anthropic` for Anthropic-compatible APIs.
5. Enable or disable `Chat`, `Image`, and `Video` according to the service capability.
6. Click `Save Config`. The Provider ID will appear in the provider list; if `Chat` is enabled and credentials are valid, it will also appear in API Chat.

Provider IDs must start with a letter or number, may contain only letters, numbers, dots, underscores, and hyphens, and are limited to 64 characters. Keep `openai` for the official OpenAI endpoint; do not overwrite it with third-party OpenAI-compatible services.

## Node Parameters

- `Translation` accepts and outputs text directly, using a configured chat provider for translation. Changing the provider switches the model list to that provider's locally configured defaults without requesting a remote model list. Source language supports automatic detection, and the node name and language dropdown options follow only the ComfyUI frontend language setting.
- `Qwen Image 2.1 PE Rewrite` reuses API Chat's providers and fixed model lists and separately configures local T2I, Edit, and mmproj files; choose `t2i`, `edit`, or the single-stage `reverse_t2i`, with split prompt and ratio outputs.
- In the OpenAI Image and Codex Image nodes, `model_name` means the GPT Image model. The Codex backend uses `gpt-5.5` internally as the Responses API main model and passes the image model, size, quality, and background to the `image_generation` tool.
- xAI image nodes default to `grok-imagine-image-2.0` while retaining `grok-imagine-image-quality` and `grok-imagine-image`. Image generation with 2.0 supports `medium` (default) and `low` quality. The current xAI editing documentation does not define a `quality` parameter, so the edit node does not send it yet.
- `seed` inputs marked as cache controls on OpenAI/Codex and xAI nodes trigger re-execution but are not sent to those APIs.

### Google (Gemini & Veo) Authorization & Video Generation

- **Authorization**: Google nodes use your Gemini API key. Put your free API key in the `[provider.google]` section of `config.ini` to access all text/image generation models.
- **Google Veo Video Generation**: Supports **Google Veo 2 Video Generation**, **Google Veo 3 Video Generation**, and **Google Veo 3 First-Last-Frame** (generates transitional videos by interpolating start and end reference frames). Note: Due to Gemini API limits, `generate_audio` and `enhance_prompt` parameters are not configurable on Veo 3 nodes (defaults are automatically used internally).

## Attribution

This project includes code and behavior adapted from `comfyui_LLM_party`:
https://github.com/heshengtao/comfyui_LLM_party

Original copyright:
Copyright (C) 2024 heshengtao <hst97@qq.com>

`comfyui_LLM_party` is licensed under the GNU Affero General Public License v3.0. This project is distributed under the same license.
