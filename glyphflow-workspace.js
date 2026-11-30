/* Local workspace tabs and portable projects. No remote requests or accounts. */
(() => {
  "use strict";

  const MAX_PROJECT_BYTES = 32 * 1024 * 1024;
  const DB_NAME = "pjsk-roller-glyphflow-workspace";
  const PROJECTS = "archives";
  const HEADERS = "archiveHeaders";
  const FITTING_IDS = [
    "gfSeedMode", "gfSeedColor", "gfCropForeground", "gfLayerBudget", "gfReserveLayers",
    "gfMaxDrawableElements", "gfQuality", "gfEngine", "gfContourTolerance", "gfTemplateIoU",
    "gfMaxCombinationPrimitives",
  ];
  const VIEW_NAMES = { source: "当前画面", foreground: "透明前景预览", result: "最近一次拟合结果" };
  const MODE_NAMES = { original: "原图", mapped: "33 色", split: "对比", pixel: "像素画" };

  function main() {
    const byId = (id) => document.getElementById(id);
    const viewButtons = [...document.querySelectorAll("[data-wb-view]")];
    const panelButtons = [...document.querySelectorAll("[data-wb-panel]")];
    const views = { source: byId("wbSourceView"), foreground: byId("gfForeground"), result: byId("gfResult") };
    const panels = { reference: byId("wbPanel-reference"), fitting: byId("wbPanel-fitting"), archive: byId("wbPanel-archive") };
    if (!views.source || !viewButtons.length) return;

    const ui = {
      summary: byId("wbViewSummary"), image: byId("gfForegroundImage"), frame: byId("gfResultFrame"),
      resultLink: byId("gfOpenResult"), save: byId("wbSaveArchive"), export: byId("wbExportProject"),
      import: byId("wbImportProject"), importButton: byId("wbImportProjectButton"),
      name: byId("wbArchiveName"), list: byId("wbArchiveList"), status: byId("wbArchiveStatus"),
      download: byId("wbDownloadCurrent"),
      downloadForeground: byId("wbDownloadForeground"), downloadResult: byId("wbDownloadResult"),
      generate: byId("gfGenerate"),
    };
    let view = viewButtons.find((button) => button.getAttribute("aria-selected") === "true")?.dataset.wbView || "source";
    let panel = panelButtons.find((button) => button.getAttribute("aria-selected") === "true")?.dataset.wbPanel || "fitting";
    let revision = null;
    let sourceMode = "";
    let foregroundSrc = "";
    let foregroundReady = false;
    let foregroundPending = false;
    let resultSrc = "";
    let resultReady = false;
    let archiveBusy = false;
    let databasePromise = null;

    function bridge() {
      if (!window.PjskRollerBridge) throw new Error("画面接口尚未就绪，请重新打开工作台。");
      return window.PjskRollerBridge;
    }

    function archiveStatus(text, error = false) {
      if (ui.status) {
        ui.status.textContent = text;
        ui.status.dataset.error = String(error);
      }
      if (error && ui.summary) ui.summary.textContent = text;
    }

    function errorText(error) {
      if (error?.name === "QuotaExceededError") return "本机存储空间不足。请先导出项目 JSON，或删除不再需要的存档。";
      if (error?.name === "SecurityError") return "浏览器未允许本机存储。仍可使用项目 JSON 导入导出。";
      return error?.message || String(error);
    }

    function availability(name) {
      return name === "source" || (name === "foreground" && foregroundReady) || (name === "result" && resultReady);
    }

    function updateSummary() {
      if (!ui.summary) return;
      let text = VIEW_NAMES[view] || VIEW_NAMES.source;
      if (view === "source") {
        try {
          const summary = bridge().getViewSummary?.();
          if (summary?.inspection) {
            ui.summary.textContent = summary.inspection === "pick"
              ? "取色中 · 临时显示去背前的原色画面，可连续点选；按 Esc 完成。下载和拟合仍使用去背后的干净目标。"
              : "删除范围预览 · 粉色将变透明；当前显示去背和重居中前的画面。下载和拟合使用处理后的干净目标。";
            return;
          }
          if (typeof summary === "string" && summary) text = summary;
          else if (summary && typeof summary.text === "string") text = summary.text;
          else if (sourceMode) text += ` · ${MODE_NAMES[sourceMode] || sourceMode}`;
        } catch { /* Upload controls remain usable before an image exists. */ }
        text += "。PNG 下载和拟合都使用这幅干净画面，辅助网格与取色高亮不会写入图片。";
      } else if (view === "foreground") text += " · 棋盘格表示透明区域，请检查主体边缘。";
      else text += " · 它可能来自之前的画面，可在结果中查看所用图层与设置。";
      ui.summary.textContent = text;
    }

    function applyViews() {
      if (!availability(view)) view = "source";
      for (const [name, node] of Object.entries(views)) {
        if (node && node.hidden !== (name !== view)) node.hidden = name !== view;
      }
      for (const button of viewButtons) {
        const selected = button.dataset.wbView === view;
        const available = availability(button.dataset.wbView);
        button.setAttribute("role", "tab");
        button.setAttribute("aria-selected", String(selected));
        button.setAttribute("aria-disabled", String(!available));
        if ("disabled" in button) button.disabled = !available;
        button.tabIndex = selected ? 0 : -1;
        button.classList.toggle("is-active", selected);
        button.classList.toggle("is-on", selected);
      }
      if (ui.download) ui.download.hidden = view !== "source";
      if (ui.downloadForeground) ui.downloadForeground.hidden = view !== "foreground" || !foregroundReady || !ui.downloadForeground.hasAttribute("href");
      if (ui.downloadResult) ui.downloadResult.hidden = view !== "result" || !resultReady || !ui.downloadResult.hasAttribute("href");
      updateSummary();
    }

    function selectView(name) {
      if (views[name] && availability(name)) view = name;
      applyViews();
    }

    function selectPanel(name) {
      if (!panels[name]) return;
      panel = name;
      for (const [key, node] of Object.entries(panels)) if (node) node.hidden = key !== panel;
      for (const button of panelButtons) {
        const selected = button.dataset.wbPanel === panel;
        button.setAttribute("role", "tab");
        button.setAttribute("aria-selected", String(selected));
        button.tabIndex = selected ? 0 : -1;
        button.classList.toggle("is-active", selected);
        button.classList.toggle("is-on", selected);
      }
    }

    function keyboardTabs(event, buttons, choose, attribute) {
      if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
      const enabled = buttons.filter((button) => !button.disabled && button.getAttribute("aria-disabled") !== "true");
      const index = enabled.indexOf(event.currentTarget);
      if (index < 0 || !enabled.length) return;
      event.preventDefault();
      const next = event.key === "Home" ? 0 : event.key === "End" ? enabled.length - 1
        : (index + (event.key === "ArrowRight" ? 1 : -1) + enabled.length) % enabled.length;
      choose(enabled[next].dataset[attribute]);
      enabled[next].focus();
    }
    for (const button of viewButtons) {
      button.addEventListener("click", () => selectView(button.dataset.wbView));
      button.addEventListener("keydown", (event) => keyboardTabs(event, viewButtons, selectView, "wbView"));
    }
    for (const button of panelButtons) {
      button.addEventListener("click", () => selectPanel(button.dataset.wbPanel));
      button.addEventListener("keydown", (event) => keyboardTabs(event, panelButtons, selectPanel, "wbPanel"));
    }

    // Readiness comes from image/frame content, not hidden. This lets us hide
    // inactive views without pretending that the bridge invalidated a token.
    function observeContent(records) {
      const mutations = Array.isArray(records) ? records : [];
      const nextForeground = ui.image?.getAttribute("src") || "";
      if (nextForeground !== foregroundSrc) {
        foregroundSrc = nextForeground;
        foregroundReady = false;
        foregroundPending = !!nextForeground;
      }
      if (nextForeground && mutations.some((record) => record.target === ui.image && record.attributeName === "src")) foregroundPending = true;
      if (!nextForeground) foregroundReady = false;
      else if (ui.image.complete && ui.image.naturalWidth > 0) {
        foregroundReady = true;
        if (foregroundPending) { foregroundPending = false; view = "foreground"; }
      }
      const nextResult = ui.frame?.getAttribute("src") || "";
      if (nextResult !== resultSrc) {
        resultSrc = nextResult;
        resultReady = !!nextResult && nextResult !== "about:blank";
        if (resultReady) view = "result";
      }
      if (resultReady && mutations.some((record) => record.target === ui.frame && record.attributeName === "src")) view = "result";
      if (ui.downloadForeground) {
        if (foregroundReady) {
          ui.downloadForeground.href = ui.image.currentSrc || ui.image.src;
          ui.downloadForeground.download = "前景预览.png";
        } else ui.downloadForeground.removeAttribute("href");
      }
      if (ui.downloadResult) {
        const reference = safeResultURL(resultSrc);
        if (resultReady && reference) {
          const target = new URL(reference, location.href);
          if (target.pathname.endsWith("/preview.html")) {
            target.pathname = target.pathname.slice(0, -"preview.html".length) + "preview.png";
            target.search = ""; target.hash = "";
            ui.downloadResult.href = target.href;
            ui.downloadResult.download = "拟合结果.png";
          } else ui.downloadResult.removeAttribute("href");
        } else ui.downloadResult.removeAttribute("href");
      }
      applyViews();
    }

    function compactEmbeddedResult() {
      try {
        const doc = ui.frame?.contentDocument;
        if (!doc?.getElementById("glyphflow-preview")) return;
        let style = doc.getElementById("wb-embedded-preview-style");
        if (!style) {
          style = doc.createElement("style"); style.id = "wb-embedded-preview-style";
          doc.head.append(style);
        }
        style.textContent = `
          html, body { height:100%; min-height:0; max-height:100%; margin:0; overflow:hidden; }
          body { display:flex; flex-direction:column; }
          #glyphflow-preview { display:flex; flex-direction:column; flex:1 1 0; width:100%; height:100%; min-height:0; max-width:none; margin:0; padding:8px; gap:6px; box-sizing:border-box; overflow:hidden; }
          #glyphflow-preview > h1, #glyphflow-preview > p:first-of-type,
          #detail, #budget, #structure, #glyphflow-preview label:has(#copy-text),
          #glyphflow-preview > .row:last-child { display:none !important; }
          #glyphflow-preview .controls { display:grid !important; grid-template-columns:minmax(0,1fr) minmax(0,1fr); flex:0 0 auto; align-items:end; gap:4px 8px; }
          #glyphflow-preview .controls label { min-width:0; gap:2px; font-size:11px; line-height:1.3; }
          #glyphflow-preview .controls .check { grid-column:1 / -1; display:flex; align-items:center; gap:5px; }
          #glyphflow-preview select { width:100%; min-width:0; height:27px; padding:3px 5px; font-size:11px; }
          #artboard { flex:1 1 0; width:100%; height:0; min-height:100px; max-height:none; margin:0; }
          #glyphflow-preview > label:has(#progress) { display:block; flex:0 0 auto; font-size:11px; line-height:1.2; }
          #glyphflow-preview #progress { display:block; height:18px; }
          #glyphflow-preview > .row { flex:0 0 auto; gap:5px; min-width:0; font-size:11px; line-height:1.3; }
          #glyphflow-preview #copy { padding:4px 7px; font-size:11px; }
          #glyphflow-preview #copy-status { font-size:10px; }
        `;
        doc.getElementById("artboard")?.setAttribute("preserveAspectRatio", "xMidYMid meet");
      } catch {
        // A nonlocal or unrelated frame stays untouched; full details remain
        // available through the original result's separate-window link.
      }
    }
    const observer = new MutationObserver(observeContent);
    for (const node of [views.foreground, views.result]) if (node) observer.observe(node, { attributes: true, attributeFilter: ["hidden"] });
    if (ui.image) {
      observer.observe(ui.image, { attributes: true, attributeFilter: ["src"] });
      ui.image.addEventListener("load", observeContent);
      ui.image.addEventListener("error", () => { foregroundReady = false; foregroundPending = false; applyViews(); });
    }
    if (ui.frame) {
      observer.observe(ui.frame, { attributes: true, attributeFilter: ["src"] });
      ui.frame.addEventListener("load", compactEmbeddedResult);
    }
    ui.generate?.addEventListener("click", () => selectView("source"), { capture: true });
    window.addEventListener("pjsk:rendered", (event) => {
      const detail = event.detail || {};
      const nextRevision = detail.revision;
      if (typeof detail.viewMode === "string") sourceMode = detail.viewMode;
      if (detail.backgroundInspection) view = "source";
      if (nextRevision !== undefined && nextRevision !== null) {
        if (revision !== null && nextRevision !== revision) view = "source";
        revision = nextRevision;
      }
      applyViews();
    });

    function finiteJSON(value, depth = 0) {
      if (depth > 24) throw new Error("项目设置嵌套过深。");
      if (value === null || typeof value === "string" || typeof value === "boolean") return;
      if (typeof value === "number" && Number.isFinite(value)) return;
      if (Array.isArray(value)) { for (const item of value) finiteJSON(item, depth + 1); return; }
      if (value && typeof value === "object" && Object.getPrototypeOf(value) === Object.prototype) {
        for (const [key, item] of Object.entries(value)) {
          if (["__proto__", "constructor", "prototype"].includes(key)) throw new Error("项目包含不安全的设置键。");
          finiteJSON(item, depth + 1);
        }
        return;
      }
      throw new Error("项目包含无法保存的设置值。");
    }

    function validateProject(project) {
      if (!project || typeof project !== "object" || Array.isArray(project) || project.version !== 1) {
        throw new Error("不支持的项目文件；需要 version 为 1 的 GlyphFlow 项目 JSON。");
      }
      if (typeof project.sourceImageData !== "string" || !/^data:image\/[a-z0-9.+-]+;base64,/i.test(project.sourceImageData)) {
        throw new Error("项目缺少有效的原始图片数据。");
      }
      if (!project.editorState || typeof project.editorState !== "object" || Array.isArray(project.editorState)) {
        throw new Error("项目缺少有效的编辑设置。");
      }
      if (project.sourceFilename !== undefined && typeof project.sourceFilename !== "string") throw new Error("项目原图文件名无效。");
      if (project.fittingState !== undefined && (!project.fittingState || typeof project.fittingState !== "object" || Array.isArray(project.fittingState))) {
        throw new Error("项目拟合设置无效。");
      }
      finiteJSON(project);
      const text = JSON.stringify(project);
      if (new Blob([text]).size > MAX_PROJECT_BYTES) throw new Error("项目文件超过 32 MB，请使用较小的原图。");
      return project;
    }

    function captureFitting() {
      const state = {};
      for (const id of FITTING_IDS) {
        const node = byId(id);
        if (node) state[id] = node.type === "checkbox" ? node.checked : node.value;
      }
      return state;
    }

    function restoreFitting(state = {}, validateOnly = false) {
      let ignored = 0;
      const plan = [];
      for (const [id, value] of Object.entries(state)) {
        if (!FITTING_IDS.includes(id)) { ignored++; continue; }
        const node = byId(id);
        if (!node) { ignored++; continue; }
        if (node.type === "checkbox") {
          if (typeof value !== "boolean") throw new Error(`拟合设置 ${id} 需要布尔值。`);
          plan.push({ node, value, checkbox: true });
        } else {
          if (typeof value !== "string" && typeof value !== "number") throw new Error(`拟合设置 ${id} 无效。`);
          const text = String(value);
          if (node.type === "color" && !/^#[a-f0-9]{6}$/i.test(text)) throw new Error(`拟合设置 ${id} 的颜色无效。`);
          if (node.type === "number" && text !== "" && !Number.isFinite(Number(text))) throw new Error(`拟合设置 ${id} 的数字无效。`);
          if (node.tagName === "SELECT" && ![...node.options].some((option) => option.value === text)) {
            ignored++; continue;
          }
          const probe = node.cloneNode(true);
          probe.value = text;
          if (!probe.checkValidity()) { ignored++; continue; }
          plan.push({ node, value: text, checkbox: false });
        }
      }
      if (validateOnly) return ignored;
      for (const { node, value, checkbox } of plan) {
        if (checkbox) node.checked = value;
        else node.value = value;
        node.dispatchEvent(new Event("input", { bubbles: true }));
        node.dispatchEvent(new Event("change", { bubbles: true }));
      }
      return ignored;
    }

    function resultReference() {
      const raw = ui.frame?.getAttribute("src") || ui.resultLink?.getAttribute("href");
      return safeResultURL(raw);
    }
    function safeResultURL(raw) {
      if (typeof raw !== "string" || !raw) return null;
      try {
        const url = new URL(raw, location.href);
        if (url.origin !== location.origin || !/^\/results\/[a-f0-9]{32}\/.+/.test(url.pathname)) return null;
        return url.pathname + url.search;
      } catch { return null; }
    }

    async function captureProject() {
      const api = bridge();
      if (typeof api.captureProject !== "function") throw new Error("项目保存接口尚未就绪，请重新打开工作台。");
      const project = structuredClone(await api.captureProject());
      project.fittingState = captureFitting();
      project.workspace = { ...project.workspace, resultUrl: resultReference() };
      return validateProject(project);
    }

    function readRevision() {
      try { return bridge().getRevision?.() ?? revision; } catch { return revision; }
    }

    async function renderedInput() {
      const api = bridge();
      if (typeof api.getRenderedInput !== "function") throw new Error("当前画面 PNG 接口尚未就绪。");
      const result = await api.getRenderedInput();
      if (!result || typeof result.imageData !== "string" || !/^data:image\/png;base64,/i.test(result.imageData)) {
        throw new Error("当前画面未能生成有效 PNG。");
      }
      return result;
    }

    async function thumbnail(source) {
      const image = new Image();
      image.src = source;
      await image.decode();
      if (!image.naturalWidth || !image.naturalHeight) throw new Error("无法读取当前画面缩略图。");
      const factor = Math.min(320 / image.naturalWidth, 200 / image.naturalHeight, 1);
      const canvas = document.createElement("canvas");
      canvas.width = Math.max(1, Math.round(image.naturalWidth * factor));
      canvas.height = Math.max(1, Math.round(image.naturalHeight * factor));
      canvas.getContext("2d").drawImage(image, 0, 0, canvas.width, canvas.height);
      return canvas.toDataURL("image/png");
    }

    function displayDate(value) {
      try {
        return new Intl.DateTimeFormat("zh-CN", { timeZone: "Asia/Shanghai", year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hour12: false }).format(new Date(value));
      } catch { return "时间未知"; }
    }
    function archiveName() {
      return (ui.name?.value.trim().slice(0, 80)) || `名片 · ${displayDate(Date.now())}`;
    }
    function filename(name, extension) {
      const safe = String(name || "名片").replace(/[\\/:*?"<>|\u0000-\u001f]/g, "-").replace(/\.[a-z0-9]{1,8}$/i, "").slice(0, 100);
      return `${safe || "名片"}.${extension}`;
    }
    function downloadBlob(blob, name) {
      const url = URL.createObjectURL(blob);
      const link = document.createElement("a");
      link.href = url; link.download = name; link.hidden = true;
      document.body.append(link); link.click(); link.remove();
      setTimeout(() => URL.revokeObjectURL(url), 4000);
    }
    function downloadJSON(project, name) {
      validateProject(project);
      let blob = new Blob([JSON.stringify(project, null, 2) + "\n"], { type: "application/json;charset=utf-8" });
      if (blob.size > MAX_PROJECT_BYTES) blob = new Blob([JSON.stringify(project)], { type: "application/json;charset=utf-8" });
      if (blob.size > MAX_PROJECT_BYTES) throw new Error("项目 JSON 超过 32 MB，未发起下载。");
      downloadBlob(blob, filename(name + "-项目", "json"));
    }

    function openDatabase() {
      if (databasePromise) return databasePromise;
      databasePromise = new Promise((resolve, reject) => {
        if (!window.indexedDB) { reject(new Error("当前浏览器不支持本机存档，请使用 JSON 导出。")); return; }
        const request = indexedDB.open(DB_NAME, 1);
        request.onupgradeneeded = () => {
          const db = request.result;
          for (const name of [PROJECTS, HEADERS]) if (!db.objectStoreNames.contains(name)) db.createObjectStore(name, { keyPath: "id" });
        };
        request.onerror = () => reject(request.error || new Error("无法打开本机存档。"));
        request.onblocked = () => reject(new Error("存档库被另一个页面占用，请关闭旧工作台后重试。"));
        request.onsuccess = () => {
          const db = request.result;
          db.onversionchange = () => { db.close(); databasePromise = null; };
          resolve(db);
        };
      }).catch((error) => { databasePromise = null; throw error; });
      return databasePromise;
    }

    async function transaction(stores, mode, operate) {
      const db = await openDatabase();
      return new Promise((resolve, reject) => {
        const tx = db.transaction(stores, mode);
        let result;
        const requests = operate(tx);
        if (requests) {
          const request = Array.isArray(requests) ? requests[0] : requests;
          request.onsuccess = () => { result = request.result; };
        }
        tx.oncomplete = () => resolve(result);
        tx.onerror = () => reject(tx.error || new Error("本机存档读写失败。"));
        tx.onabort = () => reject(tx.error || new Error("本机存档事务未完成。"));
      });
    }

    async function withArchiveAction(action) {
      if (archiveBusy) return;
      archiveBusy = true;
      for (const control of [ui.save, ui.export, ui.importButton, ui.download]) if (control) control.disabled = true;
      if (ui.list) for (const control of ui.list.querySelectorAll("button")) control.disabled = true;
      try { await action(); } catch (error) { archiveStatus(errorText(error), true); }
      finally {
        archiveBusy = false;
        for (const control of [ui.save, ui.export, ui.importButton, ui.download]) if (control) control.disabled = false;
        if (ui.list) for (const control of ui.list.querySelectorAll("button")) control.disabled = false;
      }
    }

    async function restore(project, name) {
      validateProject(project);
      const api = bridge();
      if (typeof api.restoreProject !== "function") throw new Error("项目恢复接口尚未就绪。");
      restoreFitting(project.fittingState || {}, true);
      await api.restoreProject(project);
      // Background selections now belong to the editor. An old first-color
      // compatibility field must not replace a restored multi-color selection.
      const fittingState = { ...(project.fittingState || {}) };
      if (Object.hasOwn(project.editorState || {}, "bgSeedSource")) {
        delete fittingState.gfSeedMode; delete fittingState.gfSeedColor;
      }
      const ignored = restoreFitting(fittingState);
      selectView("source");
      if (ui.name && name) ui.name.value = name;
      archiveStatus(`已恢复${name ? `「${name}」` : "项目"}的画面与设置${ignored ? `；${ignored} 项旧拟合设置不适用于当前版本` : ""}。历史结果可从存档链接另行打开。`);
    }

    function actionButton(label, run) {
      const button = document.createElement("button");
      button.type = "button"; button.textContent = label;
      button.addEventListener("click", () => withArchiveAction(run));
      return button;
    }

    async function refreshArchives() {
      if (!ui.list) return;
      const records = await transaction([HEADERS], "readonly", (tx) => tx.objectStore(HEADERS).getAll());
      records.sort((a, b) => String(b.savedAt).localeCompare(String(a.savedAt)));
      ui.list.replaceChildren();
      if (!records.length) {
        const empty = document.createElement("p"); empty.className = "wb-archive-meta";
        empty.textContent = "还没有本机存档。保存当前项目，或导入已有 JSON。"; ui.list.append(empty);
      }
      for (const record of records) {
        const item = document.createElement("article"); item.className = "wb-archive-item";
        if (typeof record.thumbnail === "string" && record.thumbnail.startsWith("data:image/png;base64,")) {
          const image = document.createElement("img"); image.src = record.thumbnail; image.alt = "存档画面缩略图"; image.loading = "lazy"; item.append(image);
        }
        const title = document.createElement("strong"); title.textContent = record.name; item.append(title);
        const meta = document.createElement("p"); meta.className = "wb-archive-meta";
        meta.textContent = `${displayDate(record.savedAt)} · ${record.sourceFilename || "图片项目"}`; item.append(meta);
        const actions = document.createElement("div"); actions.className = "wb-archive-actions";
        const getProject = async () => {
          const full = await transaction([PROJECTS], "readonly", (tx) => tx.objectStore(PROJECTS).get(record.id));
          if (!full?.project) throw new Error("该存档数据不存在，可能已在另一个页面删除。");
          return full.project;
        };
        actions.append(actionButton("恢复", async () => restore(await getProject(), record.name)));
        actions.append(actionButton("下载 JSON", async () => {
          downloadJSON(await getProject(), record.name); archiveStatus(`已发起「${record.name}」项目 JSON 下载。`);
        }));
        actions.append(actionButton("删除", async () => {
          await transaction([PROJECTS, HEADERS], "readwrite", (tx) => [tx.objectStore(PROJECTS).delete(record.id), tx.objectStore(HEADERS).delete(record.id)]);
          await refreshArchives(); archiveStatus(`已删除本机存档「${record.name}」。`);
        }));
        item.append(actions);
        const result = safeResultURL(record.resultUrl);
        if (result) {
          const link = document.createElement("a"); link.href = result; link.target = "_blank"; link.rel = "noopener";
          link.textContent = "原拟合结果（若服务仍保留） ↗"; item.append(link);
        }
        ui.list.append(item);
      }
    }

    ui.save?.addEventListener("click", () => withArchiveAction(async () => {
      archiveStatus("正在捕获当前画面并保存到本机…");
      const before = readRevision();
      const project = await captureProject();
      const rendered = await renderedInput();
      const preview = await thumbnail(rendered.imageData);
      const after = readRevision();
      if (before !== null && after !== null && before !== after) throw new Error("保存期间画面发生变化，请重新保存。");
      const id = typeof crypto.randomUUID === "function" ? crypto.randomUUID() : `${Date.now().toString(36)}-${Math.random().toString(36).slice(2)}`;
      const name = archiveName(); const savedAt = new Date().toISOString();
      const header = { id, name, savedAt, thumbnail: preview, sourceFilename: project.sourceFilename || "", resultUrl: project.workspace.resultUrl };
      await transaction([PROJECTS, HEADERS], "readwrite", (tx) => [tx.objectStore(PROJECTS).put({ id, project }), tx.objectStore(HEADERS).put(header)]);
      await refreshArchives(); archiveStatus(`已保存本机存档「${name}」。可另行导出 JSON 备份。`);
    }));
    ui.export?.addEventListener("click", () => withArchiveAction(async () => {
      downloadJSON(await captureProject(), archiveName()); archiveStatus("已发起项目 JSON 下载；文件包含原图、编辑设置与拟合设置。");
    }));
    ui.importButton?.addEventListener("click", () => ui.import?.click());
    ui.import?.addEventListener("change", () => {
      const file = ui.import.files?.[0]; if (!file) return;
      withArchiveAction(async () => {
        if (file.size > MAX_PROJECT_BYTES) throw new Error("项目文件超过 32 MB，请选择较小的 JSON 项目。");
        let project;
        try { project = JSON.parse(await file.text()); } catch { throw new Error("项目 JSON 无法解析，请检查文件是否完整。"); }
        validateProject(project);
        await restore(project, file.name.replace(/\.json$/i, ""));
      }).finally(() => { ui.import.value = ""; });
    });
    ui.download?.addEventListener("click", () => withArchiveAction(async () => {
      const rendered = await renderedInput();
      const comma = rendered.imageData.indexOf(",");
      const binary = atob(rendered.imageData.slice(comma + 1));
      const bytes = Uint8Array.from(binary, (character) => character.charCodeAt(0));
      const stem = String(rendered.filename || "名片").replace(/\.[^.]+$/, "");
      downloadBlob(new Blob([bytes], { type: "image/png" }), filename(`${stem}-当前画面`, "png"));
      archiveStatus("已发起当前画面 PNG 下载；不包含辅助网格和取色高亮。");
    }));

    try { revision = bridge().getRevision?.() ?? null; } catch { /* Bridge can initialize later. */ }
    observeContent();
    compactEmbeddedResult();
    selectPanel(panel);
    refreshArchives().catch((error) => archiveStatus(errorText(error), true));
    window.addEventListener("pagehide", () => observer.disconnect());
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", main);
  else main();
})();
