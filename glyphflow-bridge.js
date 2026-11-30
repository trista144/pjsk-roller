/* Same-origin, loopback-only client for the retained pjsk-roller profile page. */
(() => {
  "use strict";

  function main() {
    const byId = (id) => document.getElementById(id);
    const ui = {
      panel: byId("glyphflowPanel"), seedMode: byId("gfSeedMode"), seedColor: byId("gfSeedColor"),
      seedColorRow: byId("gfSeedColorRow"), crop: byId("gfCropForeground"),
      budget: byId("gfLayerBudget"), quality: byId("gfQuality"), prepare: byId("gfPrepare"),
      reserve: byId("gfReserveLayers"), maxDrawable: byId("gfMaxDrawableElements"), maxCombination: byId("gfMaxCombinationPrimitives"),
      budgetSummary: byId("gfBudgetSummary"),
      engine: byId("gfEngine"), contourTolerance: byId("gfContourTolerance"), templateIoU: byId("gfTemplateIoU"),
      structuralOptions: byId("gfStructuralOptions"),
      generate: byId("gfGenerate"), cancel: byId("gfCancel"), status: byId("gfStatus"),
      foreground: byId("gfForeground"), image: byId("gfForegroundImage"), info: byId("gfForegroundInfo"),
      result: byId("gfResult"), frame: byId("gfResultFrame"), open: byId("gfOpenResult"), progress: byId("gfProgress"),
    };
    if (!ui.panel) return;
    const loopback = /^(localhost|127\.0\.0\.1|\[?::1\]?)$/i.test(location.hostname);
    const usable = ["http:", "https:"].includes(location.protocol) && loopback;
    let prepared = null;
    let observed = null;
    let phase = "idle";
    let loadingImage = false;
    let jobId = null;
    let jobInput = null;
    let jobFittingInput = null;
    let jobLimits = null;
    let pollTimer = null;
    let requestController = null;
    let cancellationRequested = false;
    let syncScheduled = false;

    function status(message, error = false) {
      ui.status.textContent = message;
      ui.status.dataset.error = String(error);
    }

    function updateButtons() {
      const busy = phase !== "idle";
      ui.prepare.disabled = !usable || busy || loadingImage;
      ui.generate.disabled = !usable || busy || loadingImage;
      ui.budget.disabled = busy;
      ui.reserve.disabled = busy;
      ui.maxDrawable.disabled = busy;
      ui.quality.disabled = busy;
      ui.engine.disabled = busy;
      const structural = ui.engine.value === "structural";
      ui.structuralOptions.hidden = !structural;
      ui.contourTolerance.disabled = busy || !structural;
      ui.templateIoU.disabled = busy || !structural;
      ui.maxCombination.disabled = busy || !structural;
      ui.cancel.hidden = !busy && !jobId;
      ui.cancel.disabled = phase === "cancelling";
      ui.panel.setAttribute("aria-busy", String(busy));
      updateBudgetSummary();
    }

    function input() {
      if (loadingImage) throw new Error("原图正在载入，请稍候。");
      if (!window.PjskRollerBridge || typeof window.PjskRollerBridge.getInput !== "function") {
        throw new Error("原页面图片接口未就绪，请重新打开本地页面。");
      }
      const bridge = window.PjskRollerBridge;
      return {
        ...(typeof bridge.getRenderedInput === "function" ? bridge.getRenderedInput() : bridge.getInput()),
        seedMode: ui.seedMode.value,
        seedColor: ui.seedColor.value,
        cropForeground: ui.crop.checked,
      };
    }

    function integerField(field, minimum, maximum, label, nullable = false) {
      const raw = field.value.trim();
      if (!raw && nullable) return null;
      const value = Number(raw);
      if (!raw || !Number.isInteger(value) || value < minimum || value > maximum) {
        throw new Error(`${label}需填写 ${minimum} 到 ${maximum} 之间的整数。`);
      }
      return value;
    }

    function budgetInput() {
      const totalLayerBudget = integerField(ui.budget, 1, 2000, "总图层预算");
      const reserveLayers = integerField(ui.reserve, 0, 1999, "预留层数");
      const maxDrawableElements = integerField(ui.maxDrawable, 1, 1000, "全图绘制元素上限", true);
      if (reserveLayers >= totalLayerBudget) throw new Error("预留层数需小于总预算，至少留出 1 个绘制元素的位置。");
      return { totalLayerBudget, reserveLayers, maxDrawableElements };
    }

    function backgroundLayersFrom(data) {
      if ([0, 1].includes(data.backgroundLayers)) return data.backgroundLayers;
      for (const key of ["transparentBackground", "transparentOutput", "transparent"]) {
        if (typeof data[key] === "boolean") return data[key] ? 0 : 1;
      }
      const mode = data.preprocessing && (data.preprocessing.mode || data.preprocessing.backgroundMode);
      if (mode === "none") return 1;
      if (["edge", "alpha", "mask"].includes(mode)) return 0;
      return null;
    }

    function drawableCeiling(value, backgroundLayers) {
      return Math.max(0, Math.min(value.maxDrawableElements === null ? 1000 : value.maxDrawableElements,
        value.totalLayerBudget - backgroundLayers - value.reserveLayers, 1000));
    }

    function limitsFrom(data) {
      const value = data && data.limits;
      if (!value || typeof value !== "object") return null;
      const ranges = {
        totalLayerBudget: [1, 2000], backgroundLayers: [0, 1], reserveLayers: [0, 1999],
        maxDrawableElements: [1, 1000], maxCombinationPrimitives: [1, 8],
      };
      const result = {};
      for (const [key, [minimum, maximum]] of Object.entries(ranges)) {
        if (!Number.isInteger(value[key]) || value[key] < minimum || value[key] > maximum) return null;
        result[key] = value[key];
      }
      return Object.freeze(result);
    }

    function updateBudgetSummary() {
      let message;
      let invalid = false;
      try {
        const value = budgetInput();
        const backgroundLayers = prepared && prepared.backgroundLayers;
        if (phase !== "idle" && jobLimits) {
          message = `当前任务：总预算 ${jobLimits.totalLayerBudget} 层，背景 ${jobLimits.backgroundLayers} 层，预留 ${jobLimits.reserveLayers} 层；实际绘制上限 ${jobLimits.maxDrawableElements} 个元素，单个组合最多 ${jobLimits.maxCombinationPrimitives} 个构件。`;
        } else if (backgroundLayers === 0 || backgroundLayers === 1) {
          const ceiling = drawableCeiling(value, backgroundLayers);
          invalid = ceiling < 1;
          message = `前景已准备：背景占 ${backgroundLayers} 层，预留 ${value.reserveLayers} 层，最多绘制 ${ceiling} 个元素。`;
          if (invalid) message += "请增加总预算或减少预留层数。";
        } else {
          const conservative = drawableCeiling(value, 1);
          const transparent = drawableCeiling(value, 0);
          message = `尚未确定背景占层，暂按 1 层保守估算：最多 ${conservative} 个元素；实际背景占 0 或 1 层，对应 ${conservative === transparent ? conservative : `${conservative}–${transparent}`} 个。`;
        }
        if ((phase !== "idle" && jobLimits ? jobLimits.totalLayerBudget : value.totalLayerBudget) > 150) message += "当前为概念图预算。";
      } catch (error) {
        message = error.message;
        invalid = true;
      }
      if (ui.budgetSummary.textContent !== message) ui.budgetSummary.textContent = message;
      ui.budgetSummary.dataset.error = String(invalid);
    }

    function validatePreparedBudget(value) {
      const backgroundLayers = prepared && prepared.backgroundLayers;
      if ((backgroundLayers === 0 || backgroundLayers === 1) && drawableCeiling(value, backgroundLayers) < 1) {
        throw new Error(`背景占 ${backgroundLayers} 层后没有可用绘制层，请增加总预算或减少预留层数。`);
      }
    }

    // Fitting choices do not change the prepared foreground token. Capture
    // them once before any asynchronous preparation or job submission.
    function fittingInput() {
      const engine = ui.engine.value;
      const contourTolerance = Number(ui.contourTolerance.value);
      const minTemplateIoU = Number(ui.templateIoU.value);
      const budget = budgetInput();
      const maxCombinationPrimitives = integerField(ui.maxCombination, 1, 8, "单个组合构件上限");
      const quality = ui.quality.value;
      if (!["compact", "detail"].includes(quality)) throw new Error("请选择有效的拟合质量。");
      if (!["structural", "hybrid"].includes(engine)) throw new Error("请选择有效的拟合方式。");
      if (!Number.isFinite(contourTolerance) || contourTolerance < 0.1 || contourTolerance > 6) {
        throw new Error("轮廓简化容差需在 0.1 到 6 个工作像素之间。");
      }
      if (!Number.isFinite(minTemplateIoU) || minTemplateIoU < 0.4 || minTemplateIoU > 0.98) {
        throw new Error("组合最低轮廓重合度需在 0.4 到 0.98 之间。");
      }
      return Object.freeze({ ...budget, quality, engine, contourTolerance, minTemplateIoU, maxCombinationPrimitives });
    }

    function fittingChanged() {
      if (!jobFittingInput) return false;
      try { return JSON.stringify(jobFittingInput) !== JSON.stringify(fittingInput()); }
      catch { return true; }
    }

    // Keep the original source string separate: do not repeatedly stringify
    // megabytes of image data just to compare small settings objects.
    function key(value) {
      const { imageData, ...settings } = value;
      return { imageData, settings: JSON.stringify(settings) };
    }
    function same(a, b) {
      return !!a && !!b && a.imageData === b.imageData && a.settings === b.settings;
    }
    function currentKey() {
      try { return key(input()); } catch { return null; }
    }

    function clearPrepared(message) {
      prepared = null;
      ui.foreground.hidden = true;
      ui.image.removeAttribute("src");
      ui.info.textContent = "";
      if (phase === "preparing" && requestController) requestController.abort();
      if (phase === "idle" && usable && message) status(message);
    }

    function syncInput() {
      syncScheduled = false;
      ui.seedColorRow.hidden = ui.seedMode.value !== "color";
      const next = currentKey();
      if (!same(next, observed) && (next || observed)) {
        clearPrepared(next ? "图片或前景设置已更改，请重新预览；也可直接拟合，程序会先更新前景。" : "请先在上方上传一张原图。");
      }
      observed = next;
      updateButtons();
    }
    function scheduleSync() {
      if (!syncScheduled) {
        syncScheduled = true;
        queueMicrotask(syncInput);
      }
    }

    function localURL(value, label) {
      if (typeof value !== "string" || !value) throw new Error(`服务没有返回${label}地址。`);
      const url = new URL(value, location.href);
      if (url.origin !== location.origin || !["http:", "https:"].includes(url.protocol)) {
        throw new Error(`${label}地址不是当前本机服务地址，已停止载入。`);
      }
      return url.href;
    }

    async function api(path, options = {}) {
      if (!usable) throw new Error("请通过启动脚本打开本地服务，再使用前景拟合。");
      let response;
      try {
        response = await fetch(path, { credentials: "same-origin", cache: "no-store", ...options });
      } catch (error) {
        if (error.name === "AbortError") throw error;
        throw new Error(`无法连接本地服务：${error.message}。请检查启动窗口是否仍在运行。`);
      }
      const text = await response.text();
      let data;
      try { data = JSON.parse(text); } catch {
        const detail = text.replace(/\s+/g, " ").slice(0, 180);
        throw new Error(`本地接口返回非 JSON 响应（HTTP ${response.status}）${detail ? `：${detail}` : ""}`);
      }
      if (!response.ok) {
        const detail = data && (data.error || data.message);
        throw new Error(`HTTP ${response.status}：${typeof detail === "string" ? detail : JSON.stringify(detail || data)}`);
      }
      if (!data || typeof data !== "object" || Array.isArray(data)) throw new Error("本地接口响应格式无效。");
      return data;
    }

    function post(path, body, signal) {
      return api(path, {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body), signal,
      });
    }

    async function prepareInput(value) {
      const inputKey = key(value);
      phase = "preparing";
      updateButtons();
      status(value.removeBackground ? "正在本机提取前景并生成透明预览…" : "正在本机准备原图与透明通道预览…");
      requestController = new AbortController();
      let data;
      try {
        data = await post("/api/prepare", value, requestController.signal);
      } finally {
        requestController = null;
      }
      if (!same(inputKey, currentKey())) throw new Error("处理期间图片或设置已更改，请重新预览或拟合。");
      if (typeof data.token !== "string" || !data.token) throw new Error("本地服务未返回可用的前景编号。");
      const foregroundURL = localURL(data.foregroundUrl, "前景预览");
      // Validate any supplied mask URL too; it is not used to clip the result.
      if (data.maskUrl) localURL(data.maskUrl, "前景蒙版");
      ui.image.src = foregroundURL;
      ui.foreground.hidden = false;
      try {
        await ui.image.decode();
      } catch {
        throw new Error("前景预览图片未能载入，请检查本地服务并重新预览。");
      }
      if (cancellationRequested) throw new DOMException("已取消预览请求。", "AbortError");
      if (!same(inputKey, currentKey())) throw new Error("图片或设置已更改，请重新预览或拟合。");
      prepared = { token: data.token, key: inputKey, backgroundLayers: backgroundLayersFrom(data) };
      let detail = value.removeBackground ? "边缘泛洪前景预览已更新" : "原图预览已更新；未开启额外去背";
      if (Number.isFinite(data.foregroundFraction) && data.foregroundFraction >= 0 && data.foregroundFraction <= 1) {
        detail += ` · 保留区域 ${(data.foregroundFraction * 100).toFixed(1)}%`;
      }
      ui.info.textContent = `${detail}。棋盘格表示透明区域；请检查主体是否被误删。`;
      return prepared;
    }

    function resetProgress() {
      ui.progress.hidden = true;
      ui.progress.removeAttribute("value");
    }

    function finish(message, error = false) {
      phase = "idle";
      jobId = null;
      jobLimits = null;
      cancellationRequested = false;
      clearTimeout(pollTimer);
      pollTimer = null;
      resetProgress();
      updateButtons();
      status(message, error);
    }

    function progressMessage(data) {
      const progress = data.progress && typeof data.progress === "object" ? data.progress : {};
      const parts = [data.status === "queued" ? "任务排队中" : "正在拟合前景"];
      if (Number.isFinite(progress.layer) && Number.isFinite(progress.total) && progress.total > 0) {
        parts.push(`${progress.layer} / ${progress.total} 层`);
        ui.progress.max = progress.total;
        ui.progress.value = Math.max(0, Math.min(progress.layer, progress.total));
      } else {
        ui.progress.removeAttribute("value");
      }
      if (typeof progress.message === "string" && progress.message) parts.push(progress.message);
      if (cancellationRequested) parts.push("已请求取消，等待服务确认");
      return parts.join(" · ");
    }

    async function poll(id) {
      if (jobId !== id) return;
      try {
        const data = await api(`/api/jobs/${encodeURIComponent(id)}`);
        if (jobId !== id) return;
        const receivedLimits = limitsFrom(data);
        if (receivedLimits) { jobLimits = receivedLimits; updateBudgetSummary(); }
        if (data.status === "complete") {
          const previewURL = localURL(data.previewUrl, "结果预览");
          const changed = !same(jobInput, currentKey()) || fittingChanged();
          ui.frame.src = previewURL;
          ui.open.href = previewURL;
          ui.result.hidden = false;
          finish(changed ? "拟合完成，结果使用启动时的图片与设置；当前设置已更改。" : "拟合完成。可查看分层、复制字符并打开摆放参考。实际游戏显示仍需校准。");
          return;
        }
        if (data.status === "failed") { finish(`拟合失败：${data.error || "服务未提供错误详情。"}`, true); return; }
        if (data.status === "cancelled") { finish("任务已由本地服务取消。"); return; }
        if (!["queued", "running"].includes(data.status)) throw new Error(`未知任务状态：${String(data.status)}`);
        status(progressMessage(data));
        ui.progress.hidden = false;
      } catch (error) {
        if (jobId !== id) return;
        // Keep the real job and cancellation control: a dropped polling
        // connection does not mean that the server cancelled or finished it.
        status(`读取进度失败：${error.message}。1 秒后重试，可尝试取消任务。`, true);
      }
      if (jobId === id) pollTimer = setTimeout(() => poll(id), 1000);
    }

    async function cancelJob() {
      cancellationRequested = true;
      if (phase === "preparing") {
        if (requestController) requestController.abort();
        status("正在取消前景预览请求…");
        return;
      }
      if (!jobId) { status("已记录取消请求，等待任务编号后发送取消。"); return; }
      const id = jobId;
      phase = "cancelling";
      updateButtons();
      try {
        const data = await post(`/api/jobs/${encodeURIComponent(id)}/cancel`, {});
        if (jobId !== id) return;
        if (data.status === "cancelled") { finish("任务已由本地服务取消。"); return; }
        phase = "running";
        status("已向本地服务请求取消，等待任务状态确认。");
      } catch (error) {
        if (jobId !== id) return;
        phase = "running";
        cancellationRequested = false;
        status(`取消请求失败：${error.message}`, true);
      }
      updateButtons();
    }

    ui.prepare.addEventListener("click", async () => {
      if (phase !== "idle") return;
      try {
        cancellationRequested = false;
        await prepareInput(input());
        phase = "idle";
        updateButtons();
        status("前景预览已准备好。确认主体完整后，可开始拟合。");
      } catch (error) {
        phase = "idle";
        updateButtons();
        status(error.name === "AbortError" ? (cancellationRequested ? "已取消预览请求。" : "图片或设置已更改，请重新预览。") : error.message, error.name !== "AbortError");
        cancellationRequested = false;
      }
    });

    ui.generate.addEventListener("click", async () => {
      if (phase !== "idle" || jobId) return;
      try {
        const fitting = fittingInput();
        jobLimits = null;
        cancellationRequested = false;
        const value = input();
        const inputKey = key(value);
        if (!prepared || !same(prepared.key, inputKey)) await prepareInput(value);
        if (!same(inputKey, currentKey()) || !prepared) throw new Error("图片或设置已更改，请重新开始拟合。");
        validatePreparedBudget(fitting);
        if (cancellationRequested) { finish("已取消，未启动拟合任务。"); return; }
        jobInput = inputKey;
        jobFittingInput = fitting;
        phase = "starting";
        updateButtons();
        ui.result.hidden = true;
        ui.frame.removeAttribute("src");
        ui.open.removeAttribute("href");
        ui.progress.hidden = false;
        ui.progress.removeAttribute("value");
        status("前景已确认，正在提交本机拟合任务…");
        const data = await post("/api/generate", { token: prepared.token, ...fitting });
        if (typeof data.jobId !== "string" || !data.jobId) throw new Error("本地服务未返回任务编号，无法确认任务是否启动。");
        jobLimits = limitsFrom(data);
        jobId = data.jobId;
        phase = "running";
        updateButtons();
        if (cancellationRequested) await cancelJob();
        if (jobId) await poll(jobId);
      } catch (error) {
        finish(error.name === "AbortError" ? (cancellationRequested ? "已取消，未启动拟合任务。" : "图片或设置已更改，请重新开始拟合。") : error.message, error.name !== "AbortError");
      }
    });

    ui.cancel.addEventListener("click", cancelJob);
    ui.image.addEventListener("error", () => {
      prepared = null;
      updateButtons();
      status("前景图片未能载入，请检查本地服务，并重新预览。", true);
    });
    for (const event of ["input", "change", "click", "pointerup"]) document.addEventListener(event, scheduleSync);
    window.addEventListener("pjsk:input-loading", () => {
      loadingImage = true;
      clearPrepared("正在载入新的原图…");
      updateButtons();
    });
    window.addEventListener("pjsk:input-loaded", () => { loadingImage = false; scheduleSync(); });
    window.addEventListener("pjsk:rendered", scheduleSync);
    window.addEventListener("pjsk:input-load-error", () => {
      loadingImage = false;
      clearPrepared();
      updateButtons();
      status("原图未能载入，请重新选择图片。", true);
    });
    window.addEventListener("pagehide", () => { clearTimeout(pollTimer); if (requestController) requestController.abort(); });

    observed = currentKey();
    updateButtons();
    if (!usable) {
      status(location.protocol === "file:"
        ? "请通过启动脚本打开本地服务，再使用前景拟合。直接双击 HTML 只能使用原有浏览器参考功能。"
        : "前景拟合仅连接本机服务。请通过启动脚本打开 127.0.0.1 或 localhost 页面。", true);
    }
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", main);
  else main();
})();
