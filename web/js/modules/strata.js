import { api } from "../../../../scripts/api.js";
import { t, findWidget, updateCombo } from "./utils.js";

export const strataLabel = () => t("Manage Strata-T8", "管理 Strata-T8");

export function showStrataManager(node) {
  const dialog = document.createElement("dialog");
  dialog.className = "llmm-strata";
  dialog.innerHTML = `
    <style>
      .llmm-strata { color-scheme:dark; width:min(620px,94vw); box-sizing:border-box; padding:20px;
        color:#e4e8ee; background:#202328; border:1px solid #484e58; border-radius:14px;
        box-shadow:0 18px 64px #0008; font:14px/1.5 system-ui,sans-serif; max-height:90vh; overflow:auto }
      .llmm-strata::backdrop { background:#090b10a8 }
      .llmm-strata header,.llmm-strata footer,.llmm-strata .actions { display:flex; align-items:center; gap:8px; flex-wrap:wrap }
      .llmm-strata header { justify-content:space-between; font-size:19px; font-weight:600 }
      .llmm-strata section { margin:16px 0; padding:14px; background:#17191e; border-radius:9px; overflow-wrap:anywhere }
      .llmm-strata small { color:#aeb9c9; display:block; font-size:12px; overflow-wrap:anywhere; margin:4px 0 }
      .llmm-strata button,.llmm-strata input,.llmm-strata select { background:#343943; border-radius:6px;
        color:inherit; border:1px solid #505966; padding:7px 10px; font:inherit; min-width:0 }
      .llmm-strata button { cursor:pointer }
      .llmm-strata button:hover:enabled { background:#485365 }
      .llmm-strata :disabled { opacity:.5; cursor:default }
      .llmm-strata .primary { background:#245b9f; border-color:#4074b2 }
      .llmm-strata fieldset { padding:0; margin:16px 0; border:0; min-width:0 }
      .llmm-strata label { display:grid; grid-template-columns:110px minmax(0,1fr); align-items:center; margin:10px 0 }
      .llmm-strata label[hidden] { display:none }
      .llmm-strata .directory { display:grid; grid-template-columns:minmax(0,1fr) auto auto; align-items:center; gap:6px; margin:8px 0 }
      .llmm-strata .directory label { grid-template-columns:88px minmax(0,1fr); margin:0 }
      .llmm-strata .directory input { font:13px/1.6 ui-monospace,monospace }
      .llmm-strata [data-preview] { overflow-wrap:anywhere; white-space:pre-line; margin:6px 0 12px; color:#a2d3ff }
      .llmm-strata .directory button { padding-inline:9px }
      @media(max-width:520px) {
        .llmm-strata .directory { grid-template-columns:1fr 1fr }
        .llmm-strata .directory label { grid-column:1/-1 }
      }
      .llmm-strata input[type=checkbox] { justify-self:start }
      .llmm-strata footer { justify-content:flex-end; margin-top:12px }
      .llmm-strata output { display:block; margin-top:12px; color:#93c6ff; overflow-wrap:anywhere }
    </style>
    <header>Strata-T8 <button data-close aria-label="${t("Close","关闭")}">×</button></header>
    <section><strong data-state></strong><small data-current></small><small data-gpu></small></section>
    <div class="directory">
      <label>${t("Install folder","安装目录")}<input name="install_dir" type="text" spellcheck="false" required placeholder="D:\\Strata-T8"></label>
      <button data-action="browse_install">${t("Browse","浏览")}</button>
      <button data-action="save_install">${t("Save install path","保存安装目录")}</button>
    </div>
    <div class="directory">
      <label>${t("Model folder","模型根目录")}<input name="models_dir" type="text" spellcheck="false" required placeholder="D:\\Strata-data"></label>
      <button data-action="browse_models">${t("Browse","浏览")}</button>
      <button data-action="save_dir">${t("Save model path","保存模型目录")}</button>
    </div>
    <small>${t("Use a trusted Strata-T8 installation. The model scan checks this folder and its immediate subfolders.",
      "请选择可信的 Strata-T8 安装目录。模型扫描范围包括根目录和直接子目录。")}</small>
    <small data-preview></small>
    <div class="actions">
      <button data-action="scan">${t("Scan models","扫描模型")}</button>
      <button data-action="reset" hidden>${t("Discard edits","撤销编辑")}</button>
      <button data-action="start">${t("Start service","启动服务")}</button>
      <button data-action="unload">${t("Unload","卸载模型")}</button>
      <button data-action="stop">${t("Stop service","停止服务")}</button>
    </div>
    <fieldset>
      <label>${t("Model","目标模型")}<select name="model"></select></label>
      <small data-folder></small>
      <label>${t("Context","上下文长度")}<input name="context" type="number" min="512" step="1" required></label>
      <label>${t("Vision","视觉模式")}<select name="vision"></select></label>
      <label>${t("Native video","原生视频")}<input type="checkbox" name="native_video"></label>
      <label>${t("Speed","推理速度")}<select name="speed"></select></label>
    </fieldset>
    <small>${t("Running a node starts Strata and switches to its model automatically. Applying settings restarts the shared backend.",
      "运行节点时会自动启动 Strata 并切换到节点所选模型。应用设置会重启共用的推理服务。")}</small>
    <output role="status"></output>
    <footer><button data-action="refresh">${t("Refresh","刷新状态")}</button>
      <button class="primary" data-action="switch">${t("Apply and switch","应用并切换模型")}</button></footer>`;
  const get = selector => dialog.querySelector(selector);
  const field = name => get(`[name="${name}"]`);
  const button = name => get(`[data-action="${name}"]`);
  const model = field("model"), context = field("context"), vision = field("vision");
  const speed = field("speed"), video = field("native_video"), output = get("output");
  const install = field("install_dir"), library = field("models_dir"), preview = get("[data-preview]");
  let savedInstall = "", savedLibrary = "";
  const installEdited = () => install.value.trim() !== savedInstall;
  const libraryEdited = () => library.value.trim() !== savedLibrary;
  const names = {
    no: t("Off", "关闭"), gpu: "GPU", cpu: "CPU", full: t("Full · 6", "完整质量 · 6 专家"),
    faster: t("Faster · 5", "更快 · 5 专家"), dspark: t("DSpark · 6", "DSpark · 6 专家"),
    balance4: t("Balanced · 4", "均衡 · 4 专家"), light3: t("Light · 3", "轻量 · 3 专家"),
    quality: t("Quality · 6", "质量优先 · 6 专家"),
  };
  let data, pending = false;
  const selected = () => data?.models.find(item => item.id === model.value);
  function populate(select, values, value) {
    select.replaceChildren(...values.map(v => new Option(names[v] || v, v)));
    if (values.includes(value)) select.value = value;
  }
  function syncModes() {
    video.closest("label").hidden = selected()?.family !== "qwen" || vision.value === "no";
    for (const option of speed.options) {
      option.disabled = vision.value !== "no" && ["balance4", "quality"].includes(option.value);
    }
    if (speed.selectedOptions[0]?.disabled) speed.value = "full";
  }
  function selectModel() {
    const item = selected();
    get("[data-folder]").textContent = item?.path || "";
    if (!item) return;
    context.max = item.max_context;
    context.value = item.options.context;
    populate(vision, item.visions, item.options.vision);
    video.checked = item.options.native_video;
    populate(speed, item.speeds, item.options.speed);
    speed.closest("label").hidden = !item.speeds.length;
    syncModes();
  }
  function syncNodes(ids, applied) {
    for (const item of node.graph?._nodes || [node]) {
      const provider = findWidget(item, "provider");
      if (!provider || !findWidget(item, "model_name")) continue;
      const info = provider.__llmMiniProviders?.find(p => p.id === "strata_t8");
      if (info) info.default_models = [...ids];
      if (provider.value !== "strata_t8") continue;
      updateCombo(item, "model_name", [...ids]);
      if (item === node && applied) {
        const widget = findWidget(item, "model_name");
        widget.value = applied;
        widget.callback?.(applied);
        item.setDirtyCanvas(true, true);
      }
    }
  }
  function enableControls() {
    const dirty = installEdited() || libraryEdited();
    for (const btn of dialog.querySelectorAll("[data-action]")) btn.disabled = pending;
    install.disabled = library.disabled = pending;
    button("save_install").disabled = pending || !install.value.trim() || (!installEdited() && !!data);
    button("save_dir").disabled = pending || installEdited() || !libraryEdited() || !library.value.trim();
    button("scan").textContent = libraryEdited() ? t("Preview models","预览模型") : t("Scan models","扫描模型");
    button("scan").disabled = pending || installEdited();
    button("reset").hidden = !dirty;
    button("refresh").disabled = pending || dirty;
    get("fieldset").disabled = pending || dirty || !selected();
    button("switch").disabled = pending || dirty || !selected() || data?.busy;
    button("start").disabled = pending || dirty || !data || data.running;
    button("stop").disabled = pending || dirty || !data?.running || data.busy;
    button("unload").disabled = pending || dirty || !data?.loaded || data.busy;
  }
  function editPaths() {
    preview.textContent = "";
    output.style.color = "";
    output.textContent = installEdited() ? t("Save the installation first.", "请先保存安装目录。")
      : libraryEdited() ? t("Preview or save the new model folder.", "可预览模型，或直接保存模型目录。") : "";
    enableControls();
  }
  async function run(action) {
    if (pending) return;
    if (action === "reset") {
      install.value = savedInstall;
      library.value = savedLibrary;
      editPaths();
      return;
    }
    if (action === "scan" && libraryEdited()) action = "preview_dir";
    const body = { action: action === "refresh" ? "scan" : action };
    if (action.startsWith("browse_")) body.action = "browse";
    if (action === "save_install") body.install_dir = install.value.trim();
    if (action === "save_dir" || action === "preview_dir") body.models_dir = library.value.trim();
    if (action === "switch") {
      if (!context.reportValidity()) return;
      body.model = model.value;
      body.settings = { context: context.valueAsNumber, vision: vision.value,
        native_video: !video.closest("label").hidden && video.checked };
      if (speed.value) body.settings.speed = speed.value;
    }
    pending = true;
    enableControls();
    output.style.color = "";
    output.textContent = body.action === "browse" ? t("Select a folder in Windows…","请在 Windows 窗口中选择文件夹…")
      : t("Waiting for Strata…", "正在等待 Strata 响应…");
    try {
      const response = await api.fetchApi("/llm-mini/strata", {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body)
      });
      const result = await response.json();
      if (!response.ok) {
        if (!savedInstall && !install.value) install.value = savedInstall = result.install_dir || "";
        if (!savedLibrary && !library.value) library.value = savedLibrary = result.models_dir || "";
        throw new Error(result.error || `HTTP ${response.status}`);
      }
      if (body.action === "browse") {
        if (result.path) (action === "browse_install" ? install : library).value = result.path;
        editPaths();
        return;
      }
      if (action === "preview_dir") {
        preview.textContent = result.models.map(item => item.id).join("\n");
        output.textContent = result.models.length
          ? t("Preview only. Save to update the nodes.", "仅预览，保存模型目录后才会更新节点。")
          : t("No complete models found. Folder unchanged.", "未找到完整模型，原目录保持不变。");
        return;
      }
      if (action === "save_install") {
        const keepEdit = libraryEdited();
        install.value = savedInstall = result.install_dir;
        savedLibrary = result.models_dir;
        if (!keepEdit) library.value = savedLibrary;
        data = null;
        for (const field of ["current", "gpu", "folder", "preview"]) get(`[data-${field}]`).textContent = "";
        model.replaceChildren();
        get("[data-state]").textContent = "Strata-T8 " + result.version;
        output.textContent = t("Installation saved. Scan models or save the model folder.",
          "安装目录已保存。请扫描模型或保存模型目录。若旧启动器仍在运行，请先关闭它。");
        return;
      }
      data = result;
      install.value = savedInstall = data.install_dir;
      library.value = savedLibrary = data.models_dir;
      preview.textContent = "";
      const ids = data.models.map(item => item.id);
      const preferred = model.value || findWidget(node, "model_name")?.value;
      populate(model, ids, ids.includes(preferred) ? preferred : data.current);
      selectModel();
      if (ids.length) syncNodes(ids, action === "switch" ? data.current : null);
      get("[data-state]").textContent = !data.running ? t("Service stopped","服务已停止")
        : data.busy ? t("Busy","推理中") : data.loaded ? t("Model loaded","模型已加载") : t("Ready · model unloaded","服务就绪 · 模型未加载");
      get("[data-current]").textContent = t("Current model · ","当前模型 · ") + (data.current || "—");
      get("[data-gpu]").textContent = (data.gpus || []).map(gpu =>
        `GPU ${gpu.index} · ${t("Free VRAM", "可用显存")} ${gpu.free} / ${gpu.total} MiB`).join(" · ");
      output.textContent = action === "save_dir" ? t("Model folder saved. Nodes updated.", "模型目录已保存，节点列表已更新。")
        : ids.length ? t("Ready", "操作完成") : t("No complete models found.", "未找到完整模型，请检查模型目录。");
    } catch (error) {
      output.style.color = "#ffb5a6";
      output.textContent = error.message;
    } finally {
      pending = false;
      enableControls();
    }
  }
  model.onchange = selectModel;
  vision.onchange = syncModes;
  install.oninput = library.oninput = editPaths;
  get("[data-close]").onclick = () => dialog.close();
  for (const btn of dialog.querySelectorAll("[data-action]")) btn.onclick = () => run(btn.dataset.action);
  dialog.addEventListener("close", () => dialog.remove(), { once: true });
  document.body.append(dialog);
  dialog.showModal();
  run("scan");
}
