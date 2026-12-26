const $ = (id) => document.getElementById(id);
let renpyItems = [];
let activeTaskId = null;
let progressTimer = null;
let activePicked = [];
let unityKeys = new Set();

async function api(path, body) {
  const opt = body === undefined
    ? { method: "GET" }
    : { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) };
  const res = await fetch(path, opt);
  return res.json();
}

function setStatus(text, cls) {
  $("statusText").textContent = text;
  $("dot").className = "dot " + (cls || "");
}

function outlineColorOption(value) {
  const v = String(value || "").trim().toLowerCase();
  if (["light", "white", "浅色", "白色", "白", "白边"].includes(v)) return "light";
  if (v.startsWith("#")) {
    let h = v.slice(1);
    if (h.length === 8) h = h.slice(0, 6);
    if (h.length === 3) h = h.split("").map(c => c + c).join("");
    if (/^[0-9a-f]{6}$/.test(h)) {
      const r = parseInt(h.slice(0, 2), 16), g = parseInt(h.slice(2, 4), 16), b = parseInt(h.slice(4, 6), 16);
      return (r * 299 + g * 587 + b * 114) / 1000 >= 128 ? "light" : "dark";
    }
  }
  return "dark";
}

function providerLabelHint() {
  const p = $("provider").value;
  const hints = {
    lmstudio: "请求本机 LM Studio / OpenAI 兼容接口的 /chat/completions；支持自定义提示词与术语表。",
    google: "谷歌网页翻译免费端点 translate.googleapis.com（无需 API Key，可能限流）。中国大陆一般无法直连，请在「网络代理」填写本机代理，或改用微软免费接口；不支持提示词/术语表，[变量]{标签} 控制符会自动保护。",
    microsoft: "微软 Edge 翻译免鉴权端点 edge.microsoft.com/translate/translatetext（无需 API Key，可能限流或变更；旧 translate/auth 令牌接口已被微软关停）。一般可直接连接；不支持提示词/术语表，[变量]{标签} 控制符会自动保护。"
  };
  $("providerHint").textContent = hints[p] || hints.lmstudio;
  const dis = p !== "lmstudio";
  ["lmUrl", "model", "temp"].forEach(id => { $(id).disabled = dis; });
}
$("provider").onchange = providerLabelHint;

function fillConfig(cfg) {
  $("provider").value = ["lmstudio", "google", "microsoft"].includes(cfg.provider) ? cfg.provider : "lmstudio";
  $("httpProxy").value = cfg.http_proxy || "";
  $("lmUrl").value = cfg.lmstudio_url || "";
  $("model").value = cfg.model || "";
  $("srcLang").value = cfg.source_lang || "ja";
  $("tgtLang").value = cfg.target_lang || "zh-CN";
  $("temp").value = cfg.temperature ?? 0.2;
  $("conc").value = cfg.concurrency ?? 2;
  $("mock").checked = !!cfg.mock;
  $("gamePath").value = cfg.game_path || "";
  $("engine").value = cfg.engine || "renpy";
  $("fontPath").value = cfg.font_path || "C:\\Windows\\Fonts\\msyh.ttc";
  $("fontSize").value = cfg.font_size ?? 28;
  $("choiceFontSize").value = cfg.choice_font_size ?? 28;
  $("fontOffset").value = cfg.font_size_offset ?? 0;
  $("outlineSize").value = cfg.outline_size ?? 2;
  $("outlineColor").value = outlineColorOption(cfg.outline_color);
  $("forceLang").checked = cfg.force_language !== false;
  $("wrapUi").checked = cfg.wrap_ui_strings !== false;
  $("translateNames").checked = cfg.translate_names === true;
  $("langToggle").checked = cfg.lang_toggle !== false;
  $("langToggleKey").value = cfg.lang_toggle_key || "F8";
  $("keyPreview").textContent = $("langToggleKey").value || "F8";
  providerLabelHint();
  renderGlossary(cfg.glossary || []);
}

function readConfig() {
  return {
    provider: $("provider").value,
    http_proxy: $("httpProxy").value.trim(),
    lmstudio_url: $("lmUrl").value.trim(),
    model: $("model").value.trim(),
    source_lang: $("srcLang").value,
    target_lang: $("tgtLang").value,
    temperature: Number($("temp").value || 0.2),
    concurrency: Number($("conc").value || 2),
    mock: $("mock").checked,
    game_path: $("gamePath").value.trim(),
    engine: $("engine").value,
    font_path: $("fontPath").value.trim(),
    font_size: Number($("fontSize").value || 28),
    font_size_offset: Number($("fontOffset").value || 0),
    choice_font_size: Number($("choiceFontSize").value || 28),
    outline_size: Number($("outlineSize").value || 0),
    outline_color: $("outlineColor").value === "light" ? "light" : "dark",
    force_language: $("forceLang").checked,
    wrap_ui_strings: $("wrapUi").checked,
    translate_names: $("translateNames").checked,
    lang_toggle: $("langToggle").checked,
    lang_toggle_key: $("langToggleKey").value.trim() || "F8"
  };
}

function renderLogs(logs) {
  $("logs").innerHTML = logs.map(l =>
    `<div class="line ${l.level}"><span class="time">${l.time}</span>${escapeHtml(l.message)}</div>`
  ).join("");
}

function escapeHtml(s) {
  return String(s).replace(/[&<>"]/g, c => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;"
  }[c]));
}

function renderGlossary(items) {
  $("glossList").innerHTML = items.map(g =>
    `<span class="chip"><b>${escapeHtml(g.src)}</b> → ${escapeHtml(g.dst)}<span data-id="${escapeHtml(g.id || "")}">×</span></span>`
  ).join("") || '<span class="hint">还没有术语，添加后翻译会自动带上固定译法。</span>';
  $("glossList").querySelectorAll("span[data-id]").forEach(el => {
    el.onclick = async () => {
      await api("/api/glossary/delete", { id: el.dataset.id });
      const r = await api("/api/config");
      renderGlossary(r.config.glossary || []);
    };
  });
}

async function refreshStatus() {
  try {
    const r = await api("/api/status");
    const cacheName = (r.cache && r.cache.name) ? "（" + r.cache.name + "）" : "（默认）";
    setStatus("服务正常 · 缓存 " + r.cache.total + " 条" + cacheName + " · 排队 " + r.pending, "on");
    renderLogs(r.logs || []);
    $("cacheStat").textContent = "缓存条目: " + r.cache.total + " · 当前游戏: " + ((r.cache && r.cache.name) || "默认");
    $("unityPending").textContent = "待翻译: " + r.pending;
  } catch (e) {
    setStatus("服务不可用", "off");
  }
}

async function init() {
  const r = await api("/api/status");
  fillConfig(r.config);
  renderLogs(r.logs || []);
  setStatus("服务正常", "on");
  const p = await api("/api/prompt");
  $("promptBox").value = p.template || "";
  refreshStatus();
  setInterval(refreshStatus, 2500);
}

$("saveCfg").onclick = async () => {
  const r = await api("/api/config", readConfig());
  fillConfig(r.config);
  $("modelList").textContent = "配置已保存。";
};

$("testCfg").onclick = async () => {
  const cfg = readConfig();
  await api("/api/config", cfg);
  const r = await api("/api/config/test", {});
  if (r.mock) {
    $("modelList").textContent = "模拟模式：不请求任何接口（当前译文为「【模拟译文】+原文」）。";
  } else if (r.ok) {
    $("modelList").textContent = "连接成功：" +
      ((r.models || []).join(", ") || "未列出（LM Studio 通常接受任意模型名）") +
      (r.sample !== undefined ? " · 测试 Hello → " + r.sample : "");
  } else {
    $("modelList").textContent = "连接失败: " + (r.error || "");
  }
};

$("scanGame").onclick = async () => {
  const cfg = readConfig();
  await api("/api/config", cfg);
  const r = await api("/api/game/scan", { path: cfg.game_path, engine: cfg.engine });
  $("scanResult").textContent = r.ok
    ? `识别成功：${r.engine} · .rpy ${r.rpy_count || 0} 个 · .rpa ${r.rpa_count || 0} 个` + (r.note ? " · " + r.note : "")
    : "识别失败: " + (r.error || "未知原因");
};

$("extractBtn").onclick = async () => {
  const cfg = readConfig();
  const r = await api("/api/renpy/extract", {
    path: cfg.game_path,
    include_rpyc: $("includeRpyc").checked,
    translate_names: cfg.translate_names
  });
  renpyItems = r.items || [];
  renderRenpy();
};

function rowLabel(it, allowNames) {
  if (it.kind === "character") return allowNames ? (it.kind_label || "角色名") : "角色名(不翻译)";
  return it.kind_label || it.kind || "";
}

function renderRenpy() {
  const tbody = $("renpyTable").querySelector("tbody");
  const allowNames = $("translateNames").checked;
  tbody.innerHTML = renpyItems.map((it, i) => {
    const skip = it.kind === "character" && !allowNames;
    return `
    <tr${skip ? ' class="skip"' : ""}>
      <td><input type="checkbox" class="pick" data-i="${i}" ${skip ? "disabled" : "checked"} style="width:auto"></td>
      <td>${escapeHtml(rowLabel(it, allowNames))}</td>
      <td>${escapeHtml(it.file)}:${it.line}</td>
      <td>${escapeHtml(it.text)}</td>
      <td><input class="dst" data-i="${i}" value="${escapeHtml(it.translation || "")}" placeholder="可直接编辑译文" title="翻译后可直接在此修改译文"></td>
    </tr>
  `;
  }).join("");
  const counts = {};
  renpyItems.forEach(x => {
    const label = rowLabel(x, allowNames);
    counts[label] = (counts[label] || 0) + 1;
  });
  $("renpyCount").textContent = `共 ${renpyItems.length} 条 · ` +
    Object.entries(counts).map(([k, v]) => `${k} ${v}`).join(" / ");
  tbody.querySelectorAll(".dst").forEach(el => {
    el.oninput = () => { renpyItems[Number(el.dataset.i)].translation = el.value; };
  });
}

function showProgress(p) {
  $("progressBox").classList.remove("hidden");
  $("progressPct").textContent = (p.percent || 0) + "%";
  $("progressFill").style.width = (p.percent || 0) + "%";
  $("progressFill").classList.toggle("stopped", p.status === "stopped");
  const statusText = { running: "翻译中", finished: "已完成", stopped: "已停止", error: "出错" }[p.status] || p.status;
  $("progressLabel").textContent = statusText;
  $("progressMeta").textContent =
    `已处理 ${p.done || 0} / ${p.total || 0} 条 · 缓存 ${p.cached || 0} · 失败 ${p.failed || 0}` +
    (p.elapsed ? ` · 用时 ${p.elapsed}s` : "");
}

function setTranslating(on) {
  $("translateBtn").disabled = on;
  $("translateBtn").textContent = on ? "翻译中…" : "批量翻译选中文本";
  $("stopBtn").disabled = !on;
  $("applyBtn").disabled = on;
}

async function pollProgress() {
  if (!activeTaskId) return;
  try {
    const p = await api("/api/renpy/translate/progress?task_id=" + encodeURIComponent(activeTaskId));
    if (!p.ok) { showProgress({ status: "error", percent: 0, done: 0, total: 0, failed: 1 }); return finishBatch(); }
    showProgress(p);
    if (p.status === "finished" || p.status === "stopped" || p.status === "error") {
      const r = await api("/api/renpy/translate/result?task_id=" + encodeURIComponent(activeTaskId));
      (r.results || []).forEach((res, i) => {
        if (res && activePicked[i]) activePicked[i].translation = res.text || "";
      });
      renderRenpy();
      finishBatch();
    }
  } catch (e) {
    finishBatch();
  }
}

function finishBatch() {
  if (progressTimer) { clearInterval(progressTimer); progressTimer = null; }
  activeTaskId = null;
  activePicked = [];
  setTranslating(false);
  refreshStatus();
}

$("translateBtn").onclick = async () => {
  const allowNames = $("translateNames").checked;
  const picked = Array.from($("renpyTable").querySelectorAll(".pick"))
    .filter(el => el.checked)
    .map(el => renpyItems[Number(el.dataset.i)])
    .filter(it => allowNames || it.kind !== "character");
  if (!picked.length) return alert(allowNames ? "请先勾选要翻译的文本" : "没有可翻译的文本（角色名已设为不翻译）");
  setTranslating(true);
  activePicked = picked;
  showProgress({ status: "running", percent: 0, done: 0, total: picked.length, cached: 0, failed: 0 });
  try {
    const r = await api("/api/renpy/translate/batch", {
      items: picked.map(p => ({ text: p.text, kind: p.kind })),
      translate_names: allowNames,
      path: readConfig().game_path,
      async: true
    });
    if (!r.ok) throw new Error(r.error || "启动失败");
    activeTaskId = r.task_id;
    progressTimer = setInterval(pollProgress, 250);
    pollProgress();
  } catch (e) {
    finishBatch();
    alert("启动翻译失败: " + (e.message || e));
  }
};

$("stopBtn").onclick = async () => {
  if (!activeTaskId) return;
  $("stopBtn").disabled = true;
  $("progressLabel").textContent = "正在停止…";
  await api("/api/renpy/translate/stop", { task_id: activeTaskId });
};

$("applyBtn").onclick = async () => {
  const cfg = readConfig();
  if (!renpyItems.some(x => x.translation)) return alert("还没有译文，请先翻译");
  // 角色名即使不翻译也要带上 needs_wrap 项：保留 Character(_("Name")) 包裹
  const items = renpyItems.filter(x =>
    x.translation || (x.kind === "character" && x.needs_wrap));
  const r = await api("/api/renpy/apply", {
    path: cfg.game_path, lang: $("tlLang").value.trim() || "schinese", items,
    font_path: cfg.font_path, font_size: cfg.font_size,
    font_size_offset: cfg.font_size_offset,
    choice_font_size: cfg.choice_font_size,
    outline_size: cfg.outline_size,
    outline_color: cfg.outline_color,
    force_language: cfg.force_language, wrap_ui_strings: cfg.wrap_ui_strings,
    lang_toggle: cfg.lang_toggle, lang_toggle_key: cfg.lang_toggle_key,
    translate_names: cfg.translate_names
  });
  const wrap = r.wrapped || {};
  alert(r.ok
    ? `已写入 ${r.count} 条译文（跳过 ${r.skipped} 条控制符校验失败）。\n` +
      `对白字号：${cfg.font_size}（偏移 ${cfg.font_size_offset}）· 对话选择框字号：${cfg.choice_font_size} · 文字描边：${(cfg.outline_size || 0) > 0 ? cfg.outline_size + "px（" + (cfg.outline_color === "light" ? "浅色/白边" : "深色/黑边") + "）" : "关闭"} · 角色名：保留游戏原始字号未改动\n` +
      `角色名：${cfg.translate_names ? "照常翻译" :
        `不翻译（跳过 ${r.names_skipped || 0} 条，保留 _() 包裹）`}\n` +
      `游戏内切换：${cfg.lang_toggle ? "按 " + cfg.lang_toggle_key + " 切换中文/原语言" : "未开启"}\n` +
      `界面文本包裹：${wrap.count || 0} 处（原脚本已备份）\n文件：\n${r.files.join("\n")}`
    : "写入失败: " + r.error);
};

$("manualTranslate").onclick = async () => {
  const text = $("manualText").value.trim();
  if (!text) return;
  const r = await api("/api/translate", { text });
  if (r.status === "done") {
    alert("译文: " + r.text);
  } else {
    unityKeys.add(r.key);
    alert("已排队，稍后可在日志中查看结果。key=" + r.key);
  }
};

$("refreshUnity").onclick = async () => {
  const r = await api("/api/unity/jobs", {});
  const tbody = $("unityTable").querySelector("tbody");
  tbody.innerHTML = (r.jobs || []).map(j => `
    <tr><td>${escapeHtml(j.status)}</td><td>${escapeHtml(j.source || "")}</td><td>${escapeHtml(j.text || j.error || "")}</td></tr>
  `).join("");
  $("unityPending").textContent = "待翻译: " + r.pending;
};

$("glossAdd").onclick = async () => {
  const src = $("glossSrc").value.trim(), dst = $("glossDst").value.trim();
  if (!src || !dst) return;
  const r = await api("/api/glossary/add", { src, dst });
  renderGlossary(r.glossary);
  $("glossSrc").value = ""; $("glossDst").value = "";
};

$("savePrompt").onclick = async () => {
  const template = $("promptBox").value;
  if (!template.trim()) return alert("提示词不能为空");
  const r = await api("/api/prompt/save", { template });
  $("promptMsg").textContent = r.ok ? "已保存；缓存不会被自动清空，旧缓存仍会命中，如需重译请手动清空当前游戏缓存。" : "保存失败";
  if (!r.ok) alert(r.error || "保存失败");
};

$("resetPrompt").onclick = async () => {
  if (!confirm("确定恢复为默认提示词？当前编辑的内容会被覆盖。")) return;
  const r = await api("/api/prompt/reset", {});
  $("promptBox").value = r.template || "";
  $("promptMsg").textContent = "已恢复默认提示词；缓存不会被自动清空，旧缓存仍会命中，如需重译请手动清空当前游戏缓存。";
};

$("clearCache").onclick = async () => {
  if (!confirm("确定清空当前游戏的译文缓存？（其它游戏的缓存不受影响）")) return;
  await api("/api/cache/clear", {});
  refreshStatus();
};

$("langToggleKey").oninput = () => {
  $("keyPreview").textContent = $("langToggleKey").value.trim() || "F8";
};

$("translateNames").onchange = () => {
  if (!$("translateNames").checked) {
    // 关闭翻译角色名时清掉角色名已翻的译文，避免禁用行里仍残留中文
    renpyItems.forEach(x => { if (x.kind === "character") x.translation = ""; });
  }
  if (renpyItems.length) renderRenpy();
};

document.querySelectorAll(".tab").forEach(tab => {
  tab.onclick = () => {
    document.querySelectorAll(".tab").forEach(t => t.classList.remove("active"));
    document.querySelectorAll(".tabpane").forEach(p => p.classList.add("hidden"));
    tab.classList.add("active");
    $("tab-" + tab.dataset.tab).classList.remove("hidden");
    if (tab.dataset.tab === "unity") $("refreshUnity").click();
  };
});

init();
