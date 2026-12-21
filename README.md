[中文](README.md) | [English](README_EN.md)

# ComfyUI LLM Mini

轻量 ComfyUI 自定义节点包，支持模型提供商接入、人格面具、图像生成和 xAI 视频。

## 安装

1. 进入 ComfyUI 的 `custom_nodes` 目录：
   ```bash
   cd ComfyUI/custom_nodes
   ```
2. 克隆本仓库：
   ```bash
   git clone https://github.com/tonylee2022/comfyui-llm-mini.git
   ```
3. 安装依赖：
   ```bash
   cd comfyui-llm-mini
   pip install -r requirements.txt
   ```
   *注意：如果使用的是 ComfyUI 独立便携版本（Portable），请使用其内部 Python 解释器安装，例如运行：`..\..\..\python_embeded\python.exe -m pip install -r requirements.txt`。*
4. 复制示例配置文件为 `config.ini`：
   ```bash
   cp config.example.ini config.ini
   ```
   *(Windows 系统请使用 `copy config.example.ini config.ini`)*

## 功能

- API Chat 使用提供商管理器中保存的模型列表，也可在聊天节点内快速刷新并配置当前提供商的模型列表。
- API Chat 的提供商下拉框只显示已配置有效 API Key 或 OAuth 凭据的聊天提供商。
- 支持 API Key、环境变量、Codex OAuth、xAI OAuth 凭据路径。
- 支持 OpenAI-compatible、Claude、Gemini、xAI 和 Codex 聊天接口。
- 支持项目托管的 llama.cpp 本地 GGUF 文本/视觉模型，以及按次、常驻或空闲卸载策略。
- 提供 Qwen Image 2.1 PE 提示词改写节点，内置官方 T2I/Edit 模板并拆分提示词与画幅结果。
- 支持 Git 跟踪的 `persona/*.txt` 内置人格面具，以及 Git 忽略的 `persona_local/*.txt` 本地人格面具作为系统提示词。
- 提供独立的“翻译”节点，可选择提供商、模型、输入语言、输出语言、语气和语气程度。
- OpenAI 与 Codex 图像使用独立节点，后端按提供商拆分。
- 支持 xAI Imagine 与 xAI Video。
- 支持 Google Veo 2、Veo 3 以及 Veo 3 首尾帧视频生成。
- API Chat 默认从输出历史中移除 Base64 图像，避免工作流文件过大；可通过节点上的 `retain_images_in_history` 参数开关选择保留。
- API Chat 关闭“锁定缓存”时每次运行都会重新生成。得到满意的结果后打开锁定，输入不变时可直接复用最近一次成功的回复和对话历史。在同一客户端切换工作流再返回，插件可从内存恢复被 ComfyUI 回收的 Chat 结果。模型、提示词或上游输入变化时会重新计算。
- 同一客户端中，每个工作流的每个 API Chat 节点仅保留最近一次成功的回复及对应的对话历史。新结果覆盖旧结果，失败或取消不会替换已保存的结果。把提示词改回旧内容会重新生成。跨工作流缓存通过 ComfyUI 的 CacheProvider 接口保存在内存中，总预算为 64 MiB，不写磁盘。重启、超出预算、禁用缓存或使用不支持该接口的版本时，可能需要重新请求。

## 配置

推荐直接在 ComfyUI 画布中添加 `Provider Manager`（提供商配置管理器）节点完成配置。它是日常配置入口，适合添加 API Key、OAuth 授权、刷新模型列表和维护自定义提供商。

### 提供商配置管理器

1. 添加 `Provider Manager` 节点。
2. 在 `provider` 中选择已有提供商，或选择 `custom_provider` 并填写新的 Provider ID。
3. 填写 `Base URL`、`API Key`，并按需要设置聊天、图像、视频能力。
4. 点击 `Save Config` 保存配置。API Chat 的 provider 下拉框只会显示已配置有效凭据且支持聊天的提供商。
5. 对 Codex 或 xAI，可直接点击 `网页授权` 或 `设备码授权` 完成 OAuth。设备码会在弹窗中显示，可复制后粘贴到授权页面。
6. 点击 `刷新并配置模型列表` 拉取模型列表，在弹窗中勾选需要保留的模型。可选择“仅临时应用”到当前画布，或“保存为静态列表”写入配置。
7. 可通过 `自定义模型 ID` 添加接口未返回但可用的模型名，并保存到该提供商的默认模型列表。

API Chat 节点也提供同样的模型列表快捷配置入口，用于刷新并配置当前聊天提供商的模型列表；完整的提供商新增、删除、OAuth 和能力声明仍建议在 Provider Manager 中完成。

### 人格面具管理

`persona/` 保存随插件发布和更新的内置模板，在人格面具管理节点中只读；`persona_local/` 保存用户自己的模板，并在安装、启动或首次保存时自动创建。编辑内置模板后点击保存会建立同名本地覆盖，不会修改 Git 文件；本地覆盖优先于内置模板，删除覆盖后会恢复内置版本。新增、重命名或删除本地模板后，管理节点会同步刷新当前画布中的人格面具下拉列表。

### llama.cpp 本地模型

llama.cpp 运行时私有安装到本插件的 `runtime/llama_cpp`（已被 Git 忽略），GGUF 仍共享放在 `ComfyUI/models/LLM`。通过 ComfyUI-Manager 首次安装节点时，根目录 `install.py` 会自动检测平台并尝试安装经校验的最新正式版；失败不会阻止节点安装，可稍后在 Provider Manager 中重试。Provider Manager 只有在用户确认点击“安装 / 升级 llama.cpp 正式版”后才会下载或编译，不会随 ComfyUI 启动静默执行。发现优先级为“配置的绝对路径 → 节点私有运行时 → `PATH`”。

```bash
python3 llama_cpp_setup.py check
python3 llama_cpp_setup.py print-install
python3 llama_cpp_setup.py print-install --backend auto
python3 llama_cpp_setup.py print-install --backend cuda --shell bash
python3 llama_cpp_setup.py install-runtime --backend auto --dry-run
python3 llama_cpp_setup.py install-runtime --backend auto
```

- WSL/Linux：使用 Linux 原生运行时；检测到 NVIDIA 驱动、CUDA Toolkit 和 `nvcc` 时，从正式版对应的源码构建 CUDA，否则选择官方 Vulkan（系统有 `vulkaninfo`）或 CPU 包。
- Windows Portable：在插件目录执行 `..\..\..\python_embeded\python.exe llama_cpp_setup.py install-runtime --backend auto`。
- Windows Desktop：用该桌面版实际启动 ComfyUI 的 Python 执行同一命令。NVIDIA 环境使用经过 SHA256 校验的官方 Windows CUDA 预编译包。
- 安装器查询 GitHub 的最新正式版。若该版本用 `nightly-tag.txt` 指定构建，安装器会校验该文件的 SHA256，并核对两者的提交 ID。预编译包按平台和后端选择，逐一核对大小与 SHA256，解压后检查提交 ID、Router 参数和设备。查询或校验失败时停止安装。
- 在 Provider Manager 选择 `llama_cpp` 后点击“安装 / 升级 llama.cpp 正式版”可预览目标并确认。每次安装或修复都会联网下载所需安装包和依赖。安装包在临时目录中校验并解压，用完即删除。切换成功后只保留当前运行时，并清理旧安装器的下载缓存和回退副本。下载或校验失败时继续保留原版本，切换失败时尝试恢复原版本。自定义可执行文件路径仍优先使用。
- 命令行可用 `install-runtime --dry-run` 联网预览，使用 `install-runtime --force` 更新或修复。运行更新命令前请先停止 Router。安装器不会下载模型。Windows 便携版请使用内置 Python。
- 本地 API Chat 与 Qwen PE 共用思考设置。自动模式由模型模板决定是否思考。自动、开启和中档为思考分配最大生成 Token 的一半，低档分配四分之一，高档分配四分之三。该预算需要运行时和模板支持。若仍被截断，请检查最大 Token 和上下文长度。
- 节点更新不会自动升级运行时。Provider Manager 可显式安装、升级或修复：有活动请求时拒绝操作，安装期间阻止新请求，校验通过后才原子替换旧运行时。

将 GGUF 放入默认的 `ComfyUI/models/LLM`，或在 Provider Manager 选择 `llama_cpp` 后设置绝对模型目录。插件会递归扫描目录树，分别列出主模型、文件名包含 `mmproj` 的视觉投影和 GGUF LoRA 适配器。API Chat 要求视觉投影与主模型放在同一目录，LoRA 可以放在其他子目录。Provider Manager 提供“检查 llama.cpp”“复制安装帮助”“安装 / 升级 llama.cpp 正式版”、启动/停止、刷新、加载和卸载；router 仅监听 `127.0.0.1`，使用动态端口和临时 API Key。

模型管理弹窗中的“配置”可为每个模型覆盖上下文长度、GPU 层数、并行槽位、批处理、微批处理、CPU 线程、Flash Attention、KV Cache 类型、每帧最大视觉 Token、视频分析帧率和 MTP 推测解码，也可填写经过安全校验的高级 `name = value` 参数。MTP 仅适用于包含兼容 NextN/MTP 层的 GGUF；草稿 Token 数应按模型能力设置。图像和视频输入能力可选择自动检测、手动启用或手动禁用；单模型覆盖优先于 router 上报，但手动启用不会让不支持该模态的 GGUF/mmproj 获得相应能力。运行参数留空时继承 Provider Manager 默认值，并写入官方 `--models-preset` INI，重启本插件管理的 router 后生效；模态覆盖是插件元数据，立即生效且不会作为 llama-server 参数。默认 `models_max=1`，文本模型和视觉模型不会无意间同时常驻；视觉模型的主 GGUF 与 mmproj 仍作为一个完整实例加载。

API Chat 选择 `llama_cpp` 后，在“本地 LoRA”中选择一个匹配主模型的 GGUF 适配器。“LoRA 权重”默认为 `1.0`，可在 `-10` 到 `10` 之间调整，选择 `None` 或设为 `0` 即可关闭。列表按相对路径显示，主模型同目录的文件排在前面。新增文件后点击“刷新并配置模型列表”。插件优先读取文件头的 `adapter.type=lora`，缺少类型信息时按文件名中的独立 `LoRA` 标记识别。每个节点独立设置权重，更改权重无需重新加载同一个适配器。

API Chat 的“本地视觉模型”只列出当前主模型同一目录下的 mmproj，不包含子目录。只有一个时自动选中，多个时保留有效选择或等待手动选择，没有时只显示 `None`。切换主模型或刷新列表后会重新匹配。纯文本请求跳过视觉投影，含图像、图像 URL、历史图像或视频的请求需要选中同目录的 mmproj。运行时按需注册主模型、可选 LoRA 和视觉投影的组合。插件不会预先罗列全部组合，内部配置也不会出现在模型下拉框中；首次使用新组合时只热刷新 router 的模型列表，不重启 router。可选 `VIDEO` 输入可连接 ComfyUI `Load Video` 节点。插件优先读取 VIDEO 对象的原始文件或字节，不设置 llama-server 媒体目录，也不主动转码、缩放或改变源帧率；视频通过官方 `input_video.data` 发送到本地回环服务，单个视频最大 200 MiB，并且始终从 `history_json` 移除。llama.cpp 默认以 4 FPS 分析，主模型配置可通过“视频分析帧率”覆盖；组合加载后还必须在 router 的 `architecture.input_modalities` 中实际声明 `video`，否则请求会在加载前失败。对于长视频，可用“每帧最大视觉 Token”和视频分析帧率共同控制上下文与显存占用。

API Chat、翻译和 Qwen Image 2.1 PE Rewrite 选择 `llama_cpp` 后，可设置“本地模型卸载策略”。`after_run` 在最后一个请求完成后卸载，`keep_warm` 保持驻留，`idle` 在空闲超时后卸载。默认仍为 `after_run`。选择“ComfyUI 统一管理”即可启用 `comfy`，同一模型可连续复用，ComfyUI 在加载其他模型时如需更多显存，插件会优先释放采用该策略的空闲实例。主模型、视觉投影、LoRA 和 KV 缓存随实例一起释放，router 继续运行。

ComfyUI 的“卸载全部模型”会同步释放本插件管理的所有空闲实例，包括“保持驻留”的模型。正在加载或推理的实例会跳过，任务结束后可再次点击。自动联动在第一次使用 `comfy` 策略时挂接 `free_memory()`，用 NVIDIA NVML 和 ComfyUI 的显存读数交叉判断。NVML 不可用时仅用 ComfyUI 的读数，Windows 上可能高估可用显存。无法安全挂接时会记录警告并回退到执行后卸载。绕过 ComfyUI 显存管理的分配无法触发此联动。

Provider Manager 中的“ComfyUI 显存策略”控制相反方向的操作。默认 `auto` 在加载 LLM 前预计显存不足时尝试释放 ComfyUI 模型，`keep` 可禁止主动释放。

### 本机 Strata-T8 管理

在本机配置 `strata_t8` 提供商，地址为 `http://127.0.0.1:<port>/v1`。Windows 整合包默认使用推理端口 8080 和管理端口 17880。自定义管理端口可参考 [config.example.ini](config.example.ini)。

在“管理 Strata-T8”中，两个目录都支持直接粘贴绝对路径或点击“浏览”。

1. **安装目录**选择包含 `portable.py` 和 `runtime` 的可信整合包根目录，例如 `D:\Strata-T8`。点击“保存安装目录”后会校验文件结构及协议版本。更换整合包时，需要先关闭旧启动器再启动新的实例。
2. **模型根目录**选择模型所在文件夹或其上一级目录，例如 `D:\Strata-data`。点击“预览模型”检查列表，点击“保存模型目录”后立即同步节点下拉列表。预览和保存目录不会切换正在运行的模型。目录不存在或未识别到完整模型时，原设置保持不变。

在 API Chat 或 Provider Manager 中选择 `strata_t8`，点击“管理 Strata-T8”。打开面板会在需要时启动后台管理服务，扫描模型根目录及其直接子目录。模型 ID 来自启动器的目录检查结果。面板可查看可用显存、启动或停止推理服务、卸载当前模型，也可为目标模型设置上下文和视觉模式。DeepSeek 的推理速度与 Chat 的思考级别分别设置。点击“应用并切换模型”会将参数保存到 Strata 并重启共用的推理服务，其他客户端也会受影响。

节点运行时会按模型 ID 自动启动或切换，等待服务就绪，再发送请求。模型权重由第一次推理按需加载。多节点可各自选择模型，建议连续使用同一个模型以减少切换。遇到其他任务正在推理、身份或端口不匹配时，请检查启动器状态。测试新选择前先关闭缓存锁定。思考级别“自动”沿用模型默认值，“关闭”发送 `none`，其余级别为 `low`、`medium`、`high` 和 `max`。

#### 仅管理显存

未启用启动器管理时，先手动启动 Strata-T8，然后在 Provider Manager 配置 OpenAI 兼容提供商 `strata_t8`（也识别 `strata` 和 `strata-t8`）。填写服务实际使用的本机地址，例如 `http://127.0.0.1:8080/v1`，刷新模型列表并选择当前模型。API Chat、翻译和 Qwen Image 2.1 PE Rewrite 都可选择上述四种卸载策略。连续调用时，建议各节点都选“ComfyUI 统一管理”。工作流里单独的 Strata Control 卸载节点仍会按自己的配置执行。

插件通过同一地址的 `/v1/status` 和 `/v1/unload` 管理支持自动加载的 Strata 协议 1 服务，卸载后保留 HTTP 服务。只管理本插件实际调用过的本机模型。切换服务实例、模型或有其他客户端接手后，旧请求的卸载操作会跳过。命中 Chat 缓存不会发起请求或接管模型。

空闲秒数和 ComfyUI 显存策略沿用 Provider Manager 的 llama.cpp 设置。Strata 选择“ComfyUI 统一管理”且显存策略为 `auto` 时，冷启动前会先释放 ComfyUI 在当前 CUDA 设备上可卸载的模型和空闲缓存。选择 `keep` 可关闭这一步。

### Qwen Image 2.1 PE 提示词改写

`Qwen Image 2.1 PE Rewrite` 沿用 API Chat 中已配置的提供商与固定模型列表，也支持本项目管理的 llama.cpp router 和本地 GGUF。任务需要明确选择：`t2i` 只接受文字，`edit` 接收图片和编辑要求，`reverse_t2i` 使用 T2I 主模型与视觉模型在一次推理中直接从图片生成可用于文生图的提示词。本地模式分别配置 `t2i_model`、`edit_model` 和 `vision_model`（mmproj）；Edit 模型仅用于 `edit`，不参与 `reverse_t2i`。三个列表扫描整个 LLM 目录及其子目录，不要求文件位于 Qwen PE 专用目录，也不根据 T2I、Edit 或视觉模型的名称自动配对；主模型列表排除 mmproj 和 LoRA 适配器，视觉模型列表包含全部 mmproj GGUF，由用户自行选择。每个文件以实际文件名去掉 `.gguf` 后作为选择 ID，重名时附加稳定后缀；目录只用于组织文件。`t2i` 以纯文本方式加载所选主模型；`edit` 与 `reverse_t2i` 首次实际使用相应主模型与 mmproj 时才向 router 注册内部配置，不预生成全部组合，也不重启 router。不兼容组合会由 llama.cpp 在加载阶段报错。非本地模式继续使用 `provider + model_name`，执行 `edit` 或 `reverse_t2i` 时提供商必须在 Provider Manager 中声明支持图像输入。节点最多接收 10 张参考图，图像沿用 API Chat 的现有规则：超过约 4MP 时等比例缩放后再发送，不改变原始 ComfyUI `IMAGE`。

节点直接输出 `rewritten_prompt`、`wh_ratio` 和 `ratio_follow`。可选的多行 `system_prompt_input` 输入框用于填写额外系统要求，其内容追加到官方模板之后，而节点必需的结构化输出、图像引用、语言和透明通道运行规则仍放在最后；该输入框更适合补充风格或内容约束，不应重复粘贴完整官方模板。输出语言可选中文或英文（默认英文），只约束 `rewritten_prompt` 的描述文字，不翻译图片中要求保留的原文、专有名词或 `<imageN>` 标签。`reverse_t2i` 只进行一次推理：T2I 主模型搭配所选视觉模型读取图片，并直接按 T2I JSON 结构输出最终提示词，避免中间视觉描述造成细节损失。`transparent_rgba` 会向最终 T2I/Edit 系统提示词和改写结果加入 RGBA、alpha 通道及透明背景要求，但实际输出是否具有 alpha 仍取决于下游图像模型、VAE 和保存流程。`seed` 仅发送给 llama.cpp；本地模式保留随机种及其“生成后控制”，并隐藏“锁定缓存”。非本地模式隐藏随机种和关联控制，并显示“锁定缓存”：开启时相同输入复用 ComfyUI 缓存，关闭时每次执行都会重新请求并可能产生额外费用。`max_tokens` 是模型调用的生成上限。若模型因最大输出或上下文长度而截断，节点会在提供商返回用量时报告 Token 信息，不会自动关闭思考重试；请先调高最大输出，仍不足时再检查模型上下文限制。本地上下文长度继续在 Provider Manager 的单模型“配置”中维护，修改模型文件或配置后需重启 llama.cpp router。非本地模型只是使用同一模板流程进行普通 Chat/Vision 调用，并不等同于官方 PE 权重，效果与费用取决于所选服务。

本节点包含的官方提示词模板受单独的 [Qwen Research License](LICENSE-QWEN-RESEARCH) 约束，仅限非商业研究或评估；它们不按本项目的 AGPL-3.0 重新许可。

### 文件和命令行备用配置

如果需要手工维护配置，可复制 `config.example.ini` 为 `config.ini` 并填写对应提供商的 API Key。

Codex 和 xAI 的 OAuth 也保留命令行备用入口：

```bash
python oauth_login.py  默认交互模式，交互会提示你选择provider和flow
python oauth_login.py --provider codex --flow device
python oauth_login.py --provider codex --flow browser
python oauth_login.py --provider xai --flow device
python oauth_login.py --provider xai --flow browser
```

不带参数运行时会交互选择提供商和登录方式。`device` 是设备码授权；`browser` 是浏览器登录/本地回调 PKCE 模式；`redirect` 作为同义参数保留。普通使用优先使用 Provider Manager，不需要手动运行这些命令。

API Key 路径优先读取 `config.ini`，再读取环境变量；OAuth 路径使用保存的 token。

### 自定义提供商

自定义提供商建议通过 `Provider Manager` 创建：

1. 在 `provider` 下拉框中选择 `custom_provider`。
2. 在 `new_provider_id` 中填写新的 Provider ID。
3. 填写该服务的 `Base URL` 和 `API Key`。
4. 选择 `Chat Backend`。OpenAI-compatible 接口使用 `openai_compatible`，Anthropic-compatible 接口使用 `anthropic`。
5. 按服务能力打开或关闭 `Chat`、`Image`、`Video`。
6. 点击 `Save Config` 保存。保存后该 Provider ID 会出现在提供商列表中；如果启用了 `Chat` 且凭据有效，也会出现在 API Chat 节点中。

Provider ID 必须以字母或数字开头，只能包含字母、数字、点、下划线和连字符，最长 64 个字符。不要把第三方 OpenAI-compatible 服务直接覆盖到 `openai`，`openai` 保留给 OpenAI 官方地址。

## 节点参数说明

- `翻译`节点直接接收和输出文本，使用已配置的聊天提供商完成翻译。切换提供商时，模型列表会联动切换为该提供商在插件配置中的默认模型，不会请求远程模型列表。输入语言可选择自动检测，节点名称和语言下拉选项只跟随 ComfyUI 前端语言设置。
- `Qwen Image 2.1 PE Rewrite` 沿用 API Chat 的提供商和固定模型列表，也支持分别配置本地 T2I、Edit 和 mmproj；任务为 `t2i`、`edit` 或单阶段的 `reverse_t2i`，结果拆分为改写提示词、宽高比和跟随图像比例。
- OpenAI Image 与 Codex Image 的 `model_name` 都表示 GPT Image 图像模型；Codex 后端固定使用 `gpt-5.5` 作为 Responses API 主模型，并把图像模型、尺寸、质量和背景传给 `image_generation` 工具。
- xAI 图像节点默认使用 `grok-imagine-image-2.0`，并保留 `grok-imagine-image-quality` 与 `grok-imagine-image`。2.0 图像生成支持 `medium`（默认）和 `low` 质量；xAI 当前编辑文档未定义 `quality` 参数，因此编辑节点暂不发送该值。
- OpenAI/Codex 与 xAI 节点中标注为缓存控制的 `seed` 只用于触发重新执行，不会发送给对应 API。

### Google (Gemini & Veo) 授权与视频生成

- **授权配置**：Google 节点使用 API Key 凭据。在 `config.ini` 中填入免费申请的 API 密钥。支持全部生图和聊天模型。
- **Google Veo 视频生成**：支持 **Google Veo 2 视频生成**、**Google Veo 3 视频生成** 和 **Google Veo 3 首尾帧视频生成**（通过插值开始和结束参考图生成中间过渡视频）。注意：由于 Gemini API 的接口限制，不支持 `generate_audio` 与 `enhance_prompt` 音画控制参数（后台默认自动启用推荐选项）。

## 署名

本项目包含从 `comfyui_LLM_party` 迁移和改造的代码与行为：
https://github.com/heshengtao/comfyui_LLM_party

原始版权：
Copyright (C) 2024 heshengtao <hst97@qq.com>

`comfyui_LLM_party` 使用 GNU Affero General Public License v3.0。本项目使用同一许可证发布。
