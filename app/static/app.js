/* 指纹浏览器工作台 - 前端逻辑（Phase 2） */
"use strict";

const API = "/api/v1";
const $ = (s) => document.querySelector(s);
const $$ = (s) => [...document.querySelectorAll(s)];

let profiles = [];
let tasks = [];
let editingId = null;      // 环境编辑
let editingTaskId = null;  // 任务编辑
let currentRunId = null;   // 运行详情
let currentRunTaskId = null; // 待运行的任务
let logOffset = 0;
let profileSearch = "";
let profileStatusFilter = "all";

/* ------------------------------------------------ 通用 */

function apiKey() { return localStorage.getItem("fpwb_api_key") || ""; }

async function api(method, path, body, retry = true) {
  const headers = { "Content-Type": "application/json" };
  if (apiKey()) headers["X-API-Key"] = apiKey();
  const resp = await fetch(API + path, {
    method, headers,
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  const json = await resp.json().catch(() => ({ code: -1, msg: "响应解析失败" }));
  if (resp.status === 401 && json.code === 40100 && retry && !path.startsWith("/auth/verify")) {
    const key = prompt("本服务已开启 API Key 认证，请输入密钥：");
    if (key !== null) {
      localStorage.setItem("fpwb_api_key", key.trim());
      return api(method, path, body, false);
    }
  }
  if (json.code !== 0) throw new Error(json.msg || `code=${json.code}`);
  return json.data;
}

let toastTimer = null;
function toast(msg, type = "ok", duration = 3600) {
  const el = $("#toast");
  el.textContent = msg;
  el.className = `toast ${type}`;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.add("hidden"), duration);
}

function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

function downloadJson(data, filename) {
  const blob = new Blob([JSON.stringify(data, null, 2)], { type: "application/json" });
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = filename;
  a.click();
  URL.revokeObjectURL(a.href);
}

/* ------------------------------------------------ 页签 */

const TAB_META = {
  env: { title: "环境管理", subtitle: "统一管理浏览器环境、自动化任务与风控状态" },
  tasks: { title: "RPA 任务", subtitle: "按步骤运行自动化流程，并保留截图、抽取结果与运行记录" },
  schedules: { title: "调度计划", subtitle: "让任务按固定时刻或间隔稳定运行，状态一目了然" },
  matrix: { title: "矩阵风控", subtitle: "扫描指纹分布与重复特征，提前发现环境关联风险" },
  logs: { title: "审计日志", subtitle: "集中查看环境、浏览器、任务与认证相关的操作记录" },
  settings: { title: "系统设置", subtitle: "配置团队权限、代理、启动首页、同步、备份与浏览器内核" },
};

function updateShellHeading(tab) {
  const meta = TAB_META[tab] || TAB_META.env;
  const title = $("#shellTitle");
  const subtitle = $("#shellSubtitle");
  if (title) title.textContent = meta.title;
  if (subtitle) subtitle.textContent = meta.subtitle;
}

$$("nav.tabs button").forEach((btn) =>
  btn.addEventListener("click", () => {
    $$("nav.tabs button").forEach((b) => b.classList.remove("active"));
    $$(".tab-panel").forEach((p) => p.classList.remove("active"));
    btn.classList.add("active");
    updateShellHeading(btn.dataset.tab);
    $(`#tab-${btn.dataset.tab}`).classList.add("active");
    if (btn.dataset.tab === "tasks") loadTasks().catch(() => {});
    if (btn.dataset.tab === "schedules") loadSchedules().catch(() => {});
    if (btn.dataset.tab === "matrix") loadMatrix().catch(() => {});
    if (btn.dataset.tab === "logs") { logOffset = 0; loadLogs().catch(() => {}); }
    if (btn.dataset.tab === "settings") loadSettings().catch(() => {});
  }));

/* ------------------------------------------------ 环境管理 */

async function loadStatus() {
  const s = await api("GET", "/status");
  $("#ver").textContent = `v${s.version} · Phase ${s.phase}`;
  $("#kernelBadges").innerHTML = [
    badge("Camoufox", s.kernels.camoufox.available),
    badge("fp-chromium", s.kernels["fp-chromium"].available),
    badge("Chromium", s.kernels.chromium.available),
    badge("WebKit", s.kernels.webkit?.available),
    s.security.api_key_enabled ? '<span class="badge ok">API Key ✔</span>' : "",
    s.sync.server_enabled ? '<span class="badge ok">同步服务器 ✔</span>' : "",
  ].join("");
  $("#runningCount").textContent = `${profiles.filter((p) => p.running).length} 个环境运行中`;
  const kernelList = [s.kernels.camoufox, s.kernels["fp-chromium"], s.kernels.chromium, s.kernels.webkit];
  const availableKernels = kernelList.filter((k) => k && k.available).length;
  const healthEl = $("#serviceHealth");
  const healthText = $("#headerHealthText");
  if (healthEl && healthText) {
    const healthy = s.kernel_health?.status === "ok";
    healthEl.classList.toggle("is-warn", !healthy);
    healthText.textContent = healthy
      ? `服务在线 · ${availableKernels}/4 个内核可用`
      : `服务在线 · ${s.kernel_health?.note || "内核需要关注"}`;
  }
  $("#aboutBox").innerHTML = `
    <div class="item"><div class="k">版本</div><div class="v">v${esc(s.version)}（Phase ${s.phase}）</div></div>
    <div class="item"><div class="k">Camoufox 内核</div><div class="v">${s.kernels.camoufox.available ? "已安装 ✔" : "未安装"}</div></div>
    <div class="item"><div class="k">fp-chromium 内核</div><div class="v">${s.kernels["fp-chromium"].available ? "已安装 ✔" : "未安装"}</div></div>
    <div class="item"><div class="k">WebKit 内核</div><div class="v">${s.kernels.webkit?.available ? "已安装 ✔" : "未安装"}</div></div>`;
  const fpErr = s.kernels["fp-chromium"].error;
  const wkErr = s.kernels.webkit?.error;
  $("#kernelGuide").innerHTML = `
    <b>fp-chromium</b>（真实 Chromium 指纹伪装 + CDP 自动化）：
    ${s.kernels["fp-chromium"].available
      ? `已安装：<span class="mono">${esc(s.kernels["fp-chromium"].path)}</span>`
      : `从 <a href="https://github.com/adryfish/fingerprint-chromium/releases" target="_blank" style="color:var(--primary)">GitHub Releases</a> 下载 Windows 版并解压，
         设置环境变量 <code>FPWB_FPCHROMIUM</code> 指向 chrome.exe，或放入项目的 <code>tools/fp-chromium/</code> 目录后重启服务。`}
    <br><b>WebKit</b>（真 WebKit 引擎，iOS 指纹的正解）：
    ${s.kernels.webkit?.available
      ? `已安装：<span class="mono">${esc(s.kernels.webkit.path)}</span>`
      : `运行 <code>python -m playwright install webkit</code> 安装。${wkErr ? `（${esc(wkErr)}）` : ""}`}
    <br><b>Camoufox</b> 未安装时运行 <code>python -m camoufox fetch</code>。`;
}

function badge(name, okFlag) {
  return `<span class="badge ${okFlag ? "ok" : "down"}">${name} ${okFlag ? "✔" : "未安装"}</span>`;
}

async function loadProfiles() {
  profiles = await api("GET", "/profiles");
  renderEnvironmentOverview();
  renderRows();
  $("#runningCount").textContent = `${profiles.filter((p) => p.running).length} 个环境运行中`;
  updateBatchBar();
}

function renderEnvironmentOverview() {
  const running = profiles.filter((p) => p.running).length;
  const mobile = profiles.filter((p) => ["android", "ios"].includes(p.target_os)).length;
  const healthy = profiles.filter((p) => (p.fingerprint_summary?.health?.score ?? 100) >= 90).length;
  const values = {
    "#overviewTotal": profiles.length,
    "#overviewRunning": running,
    "#overviewMobile": mobile,
    "#overviewHealthy": healthy,
  };
  Object.entries(values).forEach(([selector, value]) => {
    const el = $(selector);
    if (el) el.textContent = value;
  });
}

function visibleProfiles() {
  const query = profileSearch.trim().toLowerCase();
  return profiles.filter((p) => {
    const mobile = ["android", "ios"].includes(p.target_os);
    if (profileStatusFilter === "running" && !p.running) return false;
    if (profileStatusFilter === "stopped" && p.running) return false;
    if (profileStatusFilter === "mobile" && !mobile) return false;
    if (profileStatusFilter === "desktop" && mobile) return false;
    if (!query) return true;
    const fp = p.fingerprint_summary || {};
    const haystack = [p.name, p.group_name, p.target_os, p.kernel,
      p.proxy?.host, fp.manufacturer, fp.device_model, fp.user_agent].join(" ").toLowerCase();
    return haystack.includes(query);
  });
}

function healthCell(fp) {
  const h = fp?.health || { score: 100, warnings: [] };
  const cls = h.score >= 90 ? "h-good" : h.score >= 70 ? "h-mid" : "h-bad";
  const title = (h.warnings || []).join("\n") || "一致性检查通过";
  return `<span class="health ${cls}" title="${esc(title)}">${h.score}${h.warnings?.length ? " ⚠" : ""}</span>`;
}

function renderRows() {
  const tbody = $("#profileRows");
  const rows = visibleProfiles();
  const countEl = $("#profileResultCount");
  if (countEl) countEl.textContent = profileSearch || profileStatusFilter !== "all"
    ? `显示 ${rows.length} / ${profiles.length} 个环境`
    : `共 ${profiles.length} 个环境`;
  if (!profiles.length) {
    tbody.innerHTML = '<tr><td colspan="10" class="empty">还没有环境，点击「新建环境」或「批量新建」开始</td></tr>';
    return;
  }
  if (!rows.length) {
    tbody.innerHTML = '<tr><td colspan="10" class="empty">没有匹配的环境，试试调整搜索或筛选条件</td></tr>';
    return;
  }
  tbody.innerHTML = rows.map((p) => {
    const proxy = p.proxy
      ? `<span class="mono">${esc(p.proxy.scheme)}://${esc(p.proxy.host)}:${p.proxy.port}</span>`
      : '<span class="muted">直连</span>';
    const fs = p.fingerprint_summary || {};
    const ua = fs.user_agent || (fs.kernel_driven ? "Chrome 系指纹 · 由内核种子实时驱动" : "—");
    const uaShort = ua.length > 40 ? ua.slice(0, 40) + "…" : ua;
    const mode = p.fingerprint_summary?.mode || "";
    return `<tr data-id="${p.id}">
      <td><input type="checkbox" class="row-check" data-id="${p.id}"></td>
      <td title="${esc(p.notes)}"><b>${esc(p.name)}</b></td>
      <td>${esc(p.group_name)}</td>
      <td><span class="tag ${p.kernel}">${p.kernel}</span></td>
      <td>${esc(p.target_os)}</td>
      <td>${proxy}</td>
      <td>
        <div class="mono" title="${esc(ua)}">${esc(uaShort)}</div>
        <span class="tag ${(p.fingerprint_summary?.mode || "").includes("预设") ? "preset" : "generate"}" style="margin-top:2px">${esc(mode)}</span>
      </td>
      <td>${healthCell(p.fingerprint_summary)}</td>
      <td><span class="status ${p.running ? "running" : ""}"><span class="dot"></span>${p.running ? "运行中" : "已停止"}</span>${p.running && p.emulation === "reconnecting" ? '<span class="emu-warn" title="移动端仿真通道正在自动重连：期间新建标签页会裸奔（宿主 GPU/触屏/桌面媒体查询）">⚠ 仿真重连中</span>' : ""}${p.running && p.emulation === "degraded" ? '<span class="emu-warn" title="移动端仿真读数校验失败：通道在线但补丁/设备仿真未生效（maxTouchPoints/pointer 为宿主值），请检查代理与内核版本">⚠ 仿真未生效</span>' : ""}</td>
      <td>
        <button class="btn small primary" data-act="start" ${p.running ? "disabled" : ""}>启动</button>
        <button class="btn small" data-act="stop" ${p.running ? "" : "disabled"}>停止</button>
        <button class="btn small" data-act="readiness">体检</button>
        <button class="btn small" data-act="edit">编辑</button>
        <button class="btn small" data-act="fp">指纹</button>
        <button class="btn small danger" data-act="del">删除</button>
      </td>
    </tr>`;
  }).join("");
}

$("#profileSearch")?.addEventListener("input", (e) => {
  profileSearch = e.target.value;
  renderRows();
});
$("#profileStatusFilter")?.addEventListener("change", (e) => {
  profileStatusFilter = e.target.value;
  renderRows();
});

$("#btnQuickRefresh")?.addEventListener("click", async () => {
  const btn = $("#btnQuickRefresh");
  btn.classList.add("spinning");
  try {
    await Promise.all([loadProfiles(), loadStatus()]);
    toast("数据已刷新");
  } catch (e) { toast(`刷新失败：${e.message}`, "err"); }
  finally { setTimeout(() => btn.classList.remove("spinning"), 260); }
});

/* ------------------------------------------------ 批量操作 */

function selectedIds() {
  return $$(".row-check:checked").map((c) => c.dataset.id);
}

function updateBatchBar() {
  const ids = selectedIds();
  $("#batchBar").classList.toggle("show", ids.length > 0);
  $("#batchCount").textContent = `已选 ${ids.length} 项`;
}

$("#checkAll").addEventListener("change", (e) => {
  $$(".row-check").forEach((c) => { c.checked = e.target.checked; });
  updateBatchBar();
});

$("#profileRows").addEventListener("change", (e) => {
  if (e.target.classList.contains("row-check")) updateBatchBar();
});

$("#btnBatchClear").addEventListener("click", () => {
  $$(".row-check").forEach((c) => { c.checked = false; });
  $("#checkAll").checked = false;
  updateBatchBar();
});

$("#btnBatchStart").addEventListener("click", async () => {
  const ids = selectedIds();
  toast(`正在批量启动 ${ids.length} 个环境（逐个拉起，请耐心等待）…`);
  const r = await api("POST", "/browser/start-batch", { profile_ids: ids });
  toast(`批量启动完成：成功 ${r.started}/${ids.length}`);
  await Promise.all([loadProfiles(), loadStatus()]);
});

$("#btnBatchStop").addEventListener("click", async () => {
  const ids = selectedIds();
  const r = await api("POST", "/browser/stop-batch", { profile_ids: ids });
  toast(`批量停止完成：${r.stopped}/${ids.length}`);
  await Promise.all([loadProfiles(), loadStatus()]);
});

$("#btnBatchDelete").addEventListener("click", async () => {
  const ids = selectedIds();
  if (!confirm(`确定删除选中的 ${ids.length} 个环境？数据将一并删除，不可恢复。`)) return;
  const r = await api("POST", "/profiles/batch-delete", { profile_ids: ids });
  toast(`已删除 ${r.deleted}/${ids.length} 个环境`);
  await loadProfiles();
});

$("#btnBatchExport").addEventListener("click", async () => {
  const ids = selectedIds();
  const exports = [];
  for (const id of ids) exports.push(await api("GET", `/profiles/${id}/export`));
  downloadJson(exports, `fpwb-profiles-${ids.length}.json`);
  toast(`已导出 ${ids.length} 个环境`);
});

/* ------------------------------------------------ 环境就绪度体检 */

const VENDOR_NAMES = { cloudflare: "Cloudflare", google: "Google", geetest: "极验", yidun: "易盾" };

async function runReadiness(id) {
  $("#readinessTitle").textContent = "";
  $("#readinessBody").innerHTML =
    '<p class="muted">检测中（约 10~40 秒）：实测网络出口、时区、语言、WebRTC、自动化标记与指纹稳定性…</p>';
  $("#readinessModal").classList.remove("hidden");
  try {
    const r = await api("POST", `/profiles/${id}/readiness`);
    const statusIcon = { pass: '<span class="pill ok">✔ 通过</span>',
                         warn: '<span class="pill warn">⚠ 建议</span>',
                         fail: '<span class="pill err">✘ 风险</span>',
                         skip: '<span class="pill muted">未检测</span>' };
    const verdictColor = { ready: "var(--ok)", needs_work: "var(--warn)", danger: "var(--danger)" };
    const verdictPill = { ready: "success", needs_work: "warn", danger: "failed" };
    const login = r.login_readiness || null;
    $("#readinessTitle").textContent = `${r.profile_name} · ${r.kernel} · 预设 ${r.preset} · ${r.checked_at.replace("T", " ").slice(0, 19)}`;
    $("#readinessBody").innerHTML = `
      <div class="kv" style="margin-bottom:12px">
        <div class="item"><div class="k">综合得分</div>
          <div class="v" style="font-size:26px;color:${verdictColor[r.verdict]}">${r.score}<span style="font-size:14px;color:var(--muted)">/100</span></div></div>
        <div class="item"><div class="k">结论</div><div class="v"><span class="pill ${verdictPill[r.verdict]}" style="font-size:13px">${r.verdict_label}</span></div></div>
      </div>
      ${login ? `<div class="card" style="margin-bottom:12px;padding:10px 14px">
        <b>登录子评分</b>：<span style="color:${verdictColor[login.verdict]}">${login.score}/100</span>
        <span class="pill ${verdictPill[login.verdict]}" style="margin-left:6px">${esc(login.verdict_label)}</span>
      </div>` : ""}
      <table class="list"><thead><tr><th style="width:80px">状态</th><th>检测项</th><th>详情 / 整改建议</th><th>关联风控</th></tr></thead>
      <tbody>${r.checks.map((c) => `<tr>
        <td>${statusIcon[c.status]}</td>
        <td><b>${{ip_reachable: "网络出口", ip_continuity: "出口连续性", ip_history: "出口历史连续性", tz_match: "时区一致性", locale_match: "语言一致性",
                   webrtc_leak: "WebRTC 泄露", webdriver: "自动化标记", canvas_stable: "Canvas 稳定性",
                   webgl_sane: "WebGL 渲染器", fonts_render: "字体渲染", ip_quality: "出口质量",
                   audio_stable: "Audio 稳定性", ua_chips: "UA-CH", screen_sane: "屏幕参数",
                   media_devices: "媒体设备", webgpu: "WebGPU", adblock_active: "广告拦截",
                   plugins_sane: "插件列表", hw_sane: "硬件参数", turnstile_reachable: "验证域可达",
                   ua_consistency: "UA 交叉一致性", mobile_surface: "移动触控面",
                   https_transport: "HTTPS 探测",
                   storage_ready: "登录存储能力", auth_surface: "OAuth 登录能力面",
                   android_integrity: "Android 设备完整性",
                   proxy_path_consistency: "代理出口一致性",
                   profile_continuity: "环境连续性",
                   emulation_channel: "移动仿真通道", headless_mode: "启动模式"}[c.id] || c.id}</b></td>
        <td>${esc(c.detail)}${c.advice ? `<br><span class="muted">建议：${esc(c.advice)}</span>` : ""}</td>
        <td>${c.vendors.map((v) => `<span class="tag">${VENDOR_NAMES[v] || v}</span>`).join(" ")}</td>
      </tr>`).join("")}</tbody></table>`;
  } catch (e) {
    $("#readinessBody").innerHTML = `<p style="color:var(--danger)">检测失败：${esc(e.message)}</p>`;
  }
}

/* ------------------------------------------------ 环境表单 */

/* 移动端目标 OS 的内核约束（与后端 models._mobile_kernel_pairing 同口径）：
   - android：仅 fp-chromium（WebKit 引擎扮 Android Chrome 会在 window.chrome、
     UA-CH、Blink 独有接口上立刻穿帮）
   - ios：fp-chromium 或 webkit；webkit 是真 WebKit 引擎，Safari 的 JS 面/媒体/
     字体/CSS 天然同源，是 iOS 的正解，故选中 iOS 时默认切到它 */
function allowedMobileKernels(os) {
  return os === "ios" ? ["fp-chromium", "webkit"] : ["fp-chromium"];
}

/* 移动端目标 OS 下的内核兜底：当前内核不合法时切到该 OS 的首选内核。
   返回是否发生了切换（调用方决定是否提示）。 */
function enforceMobileKernel(os) {
  const allowed = allowedMobileKernels(os);
  const cur = $("#kernelSelect").value;
  if (allowed.includes(cur)) return false;
  $("#kernelSelect").value = allowed[0];
  return true;
}
function isMobileTargetOs() {
  return ["android", "ios"].includes($("#targetOsSelect").value);
}

/* 移动端机型库（/api/v1/mobile-devices）懒加载缓存 */
let mobileLibrary = null;

async function ensureMobileLibrary() {
  if (mobileLibrary) return mobileLibrary;
  mobileLibrary = await api("GET", "/mobile-devices");
  return mobileLibrary;
}

/* 按当前目标 OS 填充品牌下拉（Apple/Samsung/Google/Xiaomi/OnePlus/Honor/Huawei） */
function fillMobileBrands() {
  const sel = $("#mobileBrandSelect");
  const os = $("#targetOsSelect").value;
  const prev = sel.value;
  sel.innerHTML = '<option value="">随机（按在网权重抽取）</option>';
  if (!mobileLibrary || !["android", "ios"].includes(os)) return;
  const byBrand = {};
  (mobileLibrary.devices || [])
    .filter((d) => d.platform === os)
    .forEach((d) => { byBrand[d.brand] = (byBrand[d.brand] || 0) + 1; });
  Object.keys(byBrand).sort().forEach((b) => {
    const opt = document.createElement("option");
    opt.value = b;
    opt.textContent = `${b}（${byBrand[b]} 款机型）`;
    sel.appendChild(opt);
  });
  sel.value = prev;
}

/* 按当前平台与品牌填充具体机型；空值保留按权重随机。 */
function fillMobileModels(restoreModel) {
  const sel = $("#mobileModelSelect");
  const os = $("#targetOsSelect").value;
  const brand = $("#mobileBrandSelect").value;
  const prev = typeof restoreModel === "string" ? restoreModel : sel.value;
  sel.innerHTML = '<option value="">随机（按品牌/平台权重抽取）</option>';
  if (!mobileLibrary || !["android", "ios"].includes(os)) return;
  (mobileLibrary.devices || [])
    .filter((d) => d.platform === os && (!brand || d.brand === brand))
    .sort((a, b) => String(a.market_name).localeCompare(String(b.market_name), "zh-CN"))
    .forEach((d) => {
      const opt = document.createElement("option");
      // market_name 是摘要与指纹中保存的稳定人类可读机型名；型号代码放在提示中。
      opt.value = d.market_name;
      opt.textContent = `${d.market_name}（${d.model}）`;
      sel.appendChild(opt);
    });
  if ([...sel.options].some((o) => o.value === prev)) sel.value = prev;
}

/* 按当前平台、品牌与具体机型填充系统版本池；空值保留机型默认。 */
function fillMobileVersions(restoreVersion) {
  const sel = $("#mobileVersionSelect");
  const os = $("#targetOsSelect").value;
  const brand = $("#mobileBrandSelect").value;
  const model = $("#mobileModelSelect").value;
  const prev = typeof restoreVersion === "string" ? restoreVersion : sel.value;
  sel.innerHTML = '<option value="">机型默认（按指纹模式取）</option>';
  if (!mobileLibrary || !["android", "ios"].includes(os)) return;
  // 版本池按机型定义：未选定具体机型时没有可枚举的版本
  const dev = (mobileLibrary.devices || []).find(
    (d) => d.platform === os && d.market_name === model && (!brand || d.brand === brand));
  if (!dev) {
    sel.disabled = true;
    return;
  }
  sel.disabled = false;
  (dev.versions || []).forEach((v) => {
    const opt = document.createElement("option");
    opt.value = v;
    opt.textContent = v;
    sel.appendChild(opt);
  });
  if ([...sel.options].some((o) => o.value === prev)) sel.value = prev;
}

/* 机型库中按（当前平台, 机型名）找机型；品牌优先精确匹配，找不到再退化。
   机型库未加载或未选具体机型时返回 null（= 形态未知，按随机处理）。 */
function mobileDeviceFor(model) {
  if (!mobileLibrary || !model) return null;
  const os = $("#targetOsSelect").value;
  const brand = $("#mobileBrandSelect").value;
  const devs = (mobileLibrary.devices || [])
    .filter((d) => d.platform === os && d.market_name === model);
  return devs.find((d) => !brand || d.brand === brand) || devs[0] || null;
}

/* 桌面模式开关（F-235）只在「iOS 平板 + Safari」这一组合下成立：
   iPadOS 桌面模式就是 Safari「请求桌面网站」的行为，Chrome iOS 没有对应形态，
   手机也没有。机型未定时形态未知，先不显示。 */
// 用户在本次弹窗里对「桌面模式」的显式选择；null = 没动过，按机型默认（开）。
// 打开弹窗时由回显值重置，换机型/换口径时不清空——勾选是用户的意图，不该被
// 一次无关的下拉变更悄悄翻回去。
let desktopUserChoice = null;

function syncMobileDesktopState() {
  const os = $("#targetOsSelect").value;
  const browser = $("#mobileBrowserSelect").value || "safari";
  const dev = mobileDeviceFor($("#mobileModelSelect").value);
  const applicable = os === "ios" && browser === "safari"
    && !!dev && dev.type === "tablet";
  $("#mobileDesktopWrap").style.display = applicable ? "" : "none";
  // 缺省与引擎一致：iPad + Safari 的默认形态**就是**桌面模式（真机默认如此）
  $("#mobileDesktopCheck").checked = applicable
    && (desktopUserChoice === null ? true : !!desktopUserChoice);
}

/* 表单实际下发的桌面模式值：
   - 非 iOS，或机型随机（形态未知）→ null，让服务端与引擎按机型取默认；
   - 已选手机 / 已选 Chrome 口径 → false。桌面模式只对「iPad + Safari」成立，
     而从 iPad 桌面档案改成 iPhone / chrome_ios 时，开关会藏起来、用户无从关闭；
     此时若留 null，服务端会拿着已存的 true 按生效值校验，报「桌面模式只适用于
     iPad」/「只用于 Safari 口径」，而 UI 上根本没有能改的地方；
   - 已选 iPad + Safari → 开关当前状态。 */
function mobileDesktopValue() {
  const os = $("#targetOsSelect").value;
  if (os !== "ios") return null;
  const dev = mobileDeviceFor($("#mobileModelSelect").value);
  if (!dev) return null;
  const browser = $("#mobileBrowserSelect").value || "safari";
  if (dev.type !== "tablet" || browser !== "safari") return false;
  return $("#mobileDesktopCheck").checked;
}

async function syncMobileOptionState(restoreBrand, restoreBrowser, restoreModel,
                                     restoreVersion) {
  const f = $("#profileForm");
  const mobile = isMobileTargetOs();
  const ios = $("#targetOsSelect").value === "ios";
  $("#mobileHint").style.display = mobile ? "" : "none";
  $("#mobileBrandWrap").style.display = mobile ? "" : "none";
  $("#mobileModelWrap").style.display = mobile ? "" : "none";
  $("#mobileVersionWrap").style.display = mobile ? "" : "none";
  // 浏览器口径仅 iOS 可选（Android 恒为 Chrome）
  $("#mobileBrowserWrap").style.display = ios ? "" : "none";
  if (!mobile) {
    $("#mobileBrandSelect").value = "";
    $("#mobileModelSelect").value = "";
    $("#mobileBrowserSelect").value = "safari";
    $("#mobileVersionSelect").value = "";
    $("#mobileVersionSelect").disabled = true;
    syncMobileDesktopState();
    return;
  }
  enforceMobileKernel(ios ? "ios" : "android");
  if (typeof restoreBrowser === "string" && ios) {
    $("#mobileBrowserSelect").value = restoreBrowser;
  } else if (!ios) {
    $("#mobileBrowserSelect").value = "safari";
  }
  try {
    await ensureMobileLibrary();
  } catch (e) {
    syncMobileDesktopState();  // 机型库加载失败：形态未知，开关也不该停在上一份档案的状态
    return; // 机型库加载失败：保持"随机"选项可用
  }
  fillMobileBrands();
  // 注意：本函数也作为 change 事件处理器，事件对象不是品牌值
  if (typeof restoreBrand === "string") {
    $("#mobileBrandSelect").value = restoreBrand;
  }
  fillMobileModels(restoreModel);
  fillMobileVersions(restoreVersion);
  syncMobileDesktopState();
}

function openProfileModal(profile, batchMode = false) {
  editingId = profile ? profile.id : null;
  $("#profileModalTitle").textContent = batchMode ? "批量新建环境"
    : profile ? `编辑环境：${profile.name}` : "新建环境";
  $("#regenRow").style.display = profile && !batchMode ? "" : "none";
  $("#batchCountWrap").style.display = batchMode ? "" : "none";
  const f = $("#profileForm");
  f.reset();
  f.querySelector('[name=proxy_scheme]').value = "http";
    if (profile) {
      f.kernel.value = profile.kernel;
      f.target_os.value = profile.target_os;
      f.fingerprint_mode.value = (profile.fingerprint_summary?.mode || "").includes("预设") ? "preset" : "generate";
      f.group_name.value = profile.group_name;
      f.name.value = profile.name;
      f.notes.value = profile.notes;
      const l = profile.launch || {};
      f.preset.value = l.preset || "standard";
      f.headless.checked = !!l.headless;
      f.geoip.checked = l.geoip !== false;
      f.humanize.checked = l.humanize !== false;
      f.block_webrtc.checked = !!l.block_webrtc;
      f.disable_coop.checked = !!l.disable_coop;
      f.disable_adblock.checked = !!l.disable_adblock;
      f.locale.value = l.locale || "";
      f.timezone.value = l.timezone || "";
      f.start_url.value = l.start_url || "about:blank";
    if (profile.proxy_full) {
      f.proxy_scheme.value = profile.proxy_full.scheme;
      f.proxy_host.value = profile.proxy_full.host;
      f.proxy_port.value = profile.proxy_full.port;
      f.proxy_username.value = profile.proxy_full.username || "";
      f.proxy_password.value = profile.proxy_full.password || "";
    }
  }
  $("#proxyResult").textContent = "";
  // 编辑移动端环境时恢复其机型品牌（品牌变化会触发重新生成指纹）
  const _sum = profile && !batchMode ? (profile.fingerprint_summary || {}) : null;
  // 打开弹窗就等于「用户还没选过桌面模式」：只有平板上回显的布尔才代表
  // 一次真实选择。手机档案回显的 false 只是「手机没有这个形态」，
  // 若记成用户意图，之后改选 iPad 会继承成关闭——而 iPad 的缺省是开。
  desktopUserChoice = _sum && _sum.device_type === "tablet"
    && typeof _sum.desktop_mode === "boolean" ? _sum.desktop_mode : null;
  syncMobileOptionState(
    _sum ? (_sum.manufacturer || "") : "",
    _sum ? (_sum.browser_kind || "safari") : "safari",
    _sum ? (_sum.device_model || "") : "",
    _sum ? (_sum.os_version || "") : "",
  );
  $("#profileModal").classList.remove("hidden");
}

function collectProfileForm() {
  const f = $("#profileForm");
  const fd = new FormData(f);
  const launch = {
    preset: fd.get("preset"),
    headless: fd.get("headless") === "on",
    geoip: fd.get("geoip") === "on",
    humanize: fd.get("humanize") === "on",
    block_webrtc: fd.get("block_webrtc") === "on",
    disable_coop: fd.get("disable_coop") === "on",
    disable_adblock: fd.get("disable_adblock") === "on",
    locale: fd.get("locale").trim() || null,
    timezone: fd.get("timezone").trim() || null,
    start_url: fd.get("start_url").trim() || "about:blank",
  };
  let proxy = null;
  if (fd.get("proxy_host").trim()) {
    proxy = {
      scheme: fd.get("proxy_scheme"),
      host: fd.get("proxy_host").trim(),
      port: Number(fd.get("proxy_port")),
      username: fd.get("proxy_username") || null,
      password: fd.get("proxy_password") || null,
    };
  }
  return {
    mode: fd.get("batch_count") && fd.get("batch_count") !== "" && $("#batchCountWrap").style.display !== "none" ? "batch" : "single",
    count: Number(fd.get("batch_count")) || 1,
    body: {
      name: fd.get("name").trim(),
      group_name: fd.get("group_name").trim() || "默认分组",
      notes: fd.get("notes"),
      kernel: fd.get("kernel"),
      target_os: fd.get("target_os"),
      fingerprint_mode: fd.get("fingerprint_mode"),
      // 移动端机型品牌（仅 android/ios；空值 = 按在网权重随机）
      manufacturer: isMobileTargetOs() ? (fd.get("manufacturer") || null) : null,
      // 移动端具体机型（仅 android/ios；空值 = 按品牌/平台权重随机）
      device_model: isMobileTargetOs() ? (fd.get("device_model") || null) : null,
      // 浏览器口径（仅 iOS；Android 恒为 chrome，由后端归一化）
      browser: $("#targetOsSelect").value === "ios" ? (fd.get("browser") || null) : null,
      // 系统版本钉住（仅 android/ios；空值 = 按机型版本池的 preset/generate 取）
      os_version: isMobileTargetOs() ? (fd.get("os_version") || null) : null,
      // iPadOS 桌面模式（F-235）：取值规则见 mobileDesktopValue()——
      // 非 iOS / 形态随机留 null，手机与 chrome_ios 显式给 false。
      desktop_mode: mobileDesktopValue(),
      proxy, launch,
    },
    regen: fd.get("regen_fingerprint") === "on",
  };
}

$("#btnNew").addEventListener("click", () => openProfileModal(null, false));
$("#btnBatchNew").addEventListener("click", () => openProfileModal(null, true));

// 移动端目标 OS 的内核/指纹模式联动（选中即自动切换，改回也恢复自由选择）
$("#targetOsSelect").addEventListener("change", syncMobileOptionState);
$("#mobileBrandSelect").addEventListener("change", () => {
  fillMobileModels();
  syncMobileDesktopState();
});
// 机型决定版本池：换机型后旧版本可能已不适用，回到"机型默认"
// 机型同时决定设备形态（手机/平板），桌面模式开关随之显隐
$("#mobileModelSelect").addEventListener("change", () => {
  fillMobileVersions("");
  syncMobileDesktopState();
});
// 浏览器口径决定 iPad 有没有桌面形态（CriOS 没有）
$("#mobileBrowserSelect").addEventListener("change", syncMobileDesktopState);
// 记下用户的显式选择：之后换机型/换口径回来时，别把用户关掉的又自动打开
$("#mobileDesktopCheck").addEventListener("change", () => {
  desktopUserChoice = $("#mobileDesktopCheck").checked;
});
$("#kernelSelect").addEventListener("change", () => {
  const os = $("#targetOsSelect").value;
  if (!isMobileTargetOs()) return;
  if (enforceMobileKernel(os)) {
    toast(os === "ios" ? "iOS 目标 OS 仅支持 fp-chromium 或 webkit 内核"
                       : "Android 目标 OS 仅支持 fp-chromium 内核");
  }
});

$("#profileForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const { mode, count, body, regen } = collectProfileForm();
  try {
    if (mode === "batch") {
      const r = await api("POST", "/profiles/batch", { count, template: body });
      toast(`已批量创建 ${r.count} 个环境`);
    } else if (editingId) {
      if (!body.proxy) body.clear_proxy = true;
      if (regen) body.regen_fingerprint = true;
      await api("PUT", `/profiles/${editingId}`, body);
      toast("环境已更新");
    } else {
      await api("POST", "/profiles", body);
      toast("环境已创建");
    }
    $("#profileModal").classList.add("hidden");
    await loadProfiles();
  } catch (err) {
    toast(`保存失败：${err.message}`, "err");
  }
});

/* ------------------------------------------------ 环境行操作 */

async function startProfile(id) {
  toast("正在启动环境（首次启动约 30~60 秒）…");
  try {
    const info = await api("POST", "/browser/start", { profile_id: id });
    if (info.kernel === "chromium" && info.ws_endpoint) {
      toast(`已启动，CDP 端点：${info.ws_endpoint}`);
    } else toast("环境已启动");
  } catch (e) {
    // 「已在运行 / 正在启动中」是重复点击的必然结果，不是启动失败。
    if (/已在运行|正在启动中/.test(e.message)) toast(e.message, "ok");
    else toast(`启动失败：${e.message}`, "err");
  }
  await Promise.all([loadProfiles(), loadStatus()]);
}

async function stopProfile(id) {
  try {
    await api("POST", "/browser/stop", { profile_id: id });
    toast("环境已停止");
  } catch (e) { toast(`停止失败：${e.message}`, "err"); }
  await Promise.all([loadProfiles(), loadStatus()]);
}

async function showFingerprint(id) {
  try {
    const p = await api("GET", `/profiles/${id}`);
    $("#fpDetail").textContent = JSON.stringify({
      摘要: p.fingerprint_summary,
      指纹: p.fingerprint,
    }, null, 2);
    $("#fpModal").classList.remove("hidden");
  } catch (e) { toast(`读取指纹失败：${e.message}`, "err"); }
}

async function exportProfile(id) {
  const p = profiles.find((x) => x.id === id);
  if (!confirm(`导出「${p.name}」？（含数据目录归档时文件较大且包含 Cookie，请妥善保管）\n\n确定=含数据目录归档\n取消=仅配置与指纹`)) {
    const data = await api("GET", `/profiles/${id}/export?include_data=false`);
    downloadJson(data, `fpwb-${p.name}.json`);
  } else {
    const data = await api("GET", `/profiles/${id}/export?include_data=true`);
    downloadJson(data, `fpwb-${p.name}-full.json`);
  }
  toast("已导出");
}

$("#profileRows").addEventListener("click", (e) => {
  const btn = e.target.closest("button[data-act]");
  if (!btn || btn.disabled) return;
  const id = btn.closest("tr").dataset.id;
  const p = profiles.find((x) => x.id === id);
  const act = btn.dataset.act;
  if (act === "start") startProfile(id);
  else if (act === "stop") stopProfile(id);
  else if (act === "readiness") runReadiness(id);
  else if (act === "edit") openProfileModal(p);
  else if (act === "fp") showFingerprint(id);
  else if (act === "export") exportProfile(id);
  else if (act === "del") {
    if (confirm(`确定删除环境「${p.name}」？不可恢复。`)) {
      api("DELETE", `/profiles/${id}`).then(() => { toast("已删除"); loadProfiles(); })
        .catch((err) => toast(`删除失败：${err.message}`, "err"));
    }
  }
});

/* ------------------------------------------------ 导入 */

$("#btnImport").addEventListener("click", () => {
  $("#importFile").value = "";
  $("#importModal").classList.remove("hidden");
});

$("#btnDoImport").addEventListener("click", async () => {
  const file = $("#importFile").files[0];
  if (!file) { toast("请选择 JSON 文件", "err"); return; }
  try {
    const raw = JSON.parse(await file.text());
    const list = Array.isArray(raw) ? raw : [raw];
    let count = 0;
    for (const item of list) {
      await api("POST", "/profiles/import", item);
      count++;
    }
    toast(`成功导入 ${count} 个环境`);
    $("#importModal").classList.add("hidden");
    await loadProfiles();
  } catch (e) {
    toast(`导入失败：${e.message}`, "err");
  }
});

/* ------------------------------------------------ 代理测试 */

function proxyProbeFeedback(r) {
  const geoLabel = [r.country, r.city, r.timezone].filter(Boolean).join(" · ");
  const parts = [];
  if (r.exit_ip) parts.push(`探测出口 ${r.exit_ip}${geoLabel ? `（${geoLabel}）` : ""}`);
  const geoErrors = r.geo_errors || [];
  if (r.ok) {
    if (r.transport_detail) parts.push(r.transport_detail);
    if (geoErrors.length) parts.push(`GeoIP ${geoErrors.join("，")}`);
  } else {
    parts.push(r.error || r.transport_detail || "出口探测未完成");
  }
  if (typeof r.latency_ms === "number") parts.push(`耗时 ${r.latency_ms} ms`);

  let type = "ok";
  if (r.https_ok === false || (!r.ok && r.https_ok === undefined)) type = "err";
  else if (!r.ok || r.transport_warning || geoErrors.length) type = "warn";
  return { detail: parts.join("。"), type };
}

async function testProxyFromForm() {
  const f = $("#profileForm");
  const host = f.proxy_host.value.trim();
  const box = $("#proxyResult");
  if (!host) { box.textContent = "请先填写代理地址"; box.className = "proxy-result bad"; return; }
  box.textContent = "测试中…"; box.className = "proxy-result";
  try {
    const r = await api("POST", "/proxy/test", {
      proxy: {
        scheme: f.proxy_scheme.value, host,
        port: Number(f.proxy_port.value),
        username: f.proxy_username.value || null,
        password: f.proxy_password.value || null,
      },
    });
    const { detail, type } = proxyProbeFeedback(r);
    box.textContent = detail;
    box.className = `proxy-result ${({ ok: "good", warn: "warn", err: "bad" })[type]}`;
  } catch (e) { box.textContent = `✘ ${e.message}`; box.className = "proxy-result bad"; }
}

$("#btnTestProxyInForm").addEventListener("click", testProxyFromForm);
$("#btnProxyTest").addEventListener("click", async () => {
  toast("直连测试中…");
  try {
    const r = await api("POST", "/proxy/test", { proxy: null });
    const { detail, type } = proxyProbeFeedback(r);
    toast(`直连测试 · ${detail}`, type, 6500);
  } catch (e) { toast(`测试失败：${e.message}`, "err"); }
});

$("#btnProxyRefresh").addEventListener("click", async () => {
  const btn = $("#btnProxyRefresh");
  if (btn.disabled) return;
  const running = profiles.filter((p) => p.running).length;
  if (running && !confirm(
    `当前有 ${running} 个环境正在运行。刷新代理可能中断连接。确认现在刷新？`
  )) return;
  btn.disabled = true;
  btn.classList.add("spinning");
  toast("刷新代理中…");
  try {
    const r = await api("POST", "/proxy/refresh");
    if (r.status_code == null) {
      toast(r.error || "刷新接口未返回响应", "err", 6500);
      return;
    }
    const parts = [`供应商刷新接口返回 HTTP ${r.status_code}`];
    if (r.response_warning) parts.push(r.response_warning);
    let type = !r.ok ? "err" : r.response_warning ? "warn" : "ok";
    if (r.ok) {
      if (typeof r.probe_ok === "boolean" || (r.probe_ok === undefined && r.exit_ip)) {
        const { detail, type: probeType } = proxyProbeFeedback({
          ...r, ok: r.probe_ok ?? true, error: r.probe_error,
        });
        parts.push(detail);
        if (probeType !== "ok") type = "warn";
      } else if (r.probe_error) {
        parts.push(r.probe_error);
        type = "warn";
      } else if (r.transport_detail) {
        parts.push(r.transport_detail);
      }
      if (r.proxy_warning) {
        parts.push(r.proxy_warning);
        type = "warn";
      } else if (r.ip_type) {
        parts.push(`出口类型 ${r.ip_type}`);
      }
    } else {
      parts.push("本次未探测出口");
    }
    toast(parts.join("。"), type, 6500);
  } catch (e) { toast(`刷新失败：${e.message}`, "err"); }
  finally {
    btn.disabled = false;
    setTimeout(() => btn.classList.remove("spinning"), 260);
  }
});

/* ------------------------------------------------ 一键解析代理 */

function isPortLike(v) {
  return /^\d+$/.test(v) && Number(v) >= 1 && Number(v) <= 65535;
}

function splitHostPort(s) {
  const i = s.lastIndexOf(":");
  if (i < 0) return { host: s, port: "" };
  const host = s.slice(0, i), port = s.slice(i + 1);
  return isPortLike(port) ? { host, port } : { host: s, port: "" };
}

function splitUserPass(s) {
  const i = s.indexOf(":");
  return i < 0 ? { username: s, password: "" } : { username: s.slice(0, i), password: s.slice(i + 1) };
}

function normalizeScheme(sch) {
  if (!sch) return null;
  sch = sch.toLowerCase();
  if (sch === "socks5h") return "socks5";
  if (sch === "socks4a") return "socks4";
  return ["http", "https", "socks5", "socks4"].includes(sch) ? sch : null;
}

// 支持：scheme://user:pass@host:port、user:pass@host:port、host:port@user:pass、
//      host:port:user:pass、user:pass:host:port、host:port
function parseProxyString(raw) {
  let s = (raw || "").trim();
  if (!s) return null;
  let scheme = null;
  const m = s.match(/^([a-zA-Z][a-zA-Z0-9+.\-]*):\/\//);
  if (m) { scheme = normalizeScheme(m[1]); s = s.slice(m[0].length); }
  s = s.split(/[\/?#]/)[0];   // 去掉路径/查询/片段
  if (!s) return null;

  let host = "", port = "", username = "", password = "";

  if (s.includes("@")) {
    const i = s.lastIndexOf("@");
    const left = s.slice(0, i), right = s.slice(i + 1);
    const leftHP = splitHostPort(left), rightHP = splitHostPort(right);
    if (leftHP.port && !rightHP.port) {
      host = leftHP.host; port = leftHP.port;                    // host:port@user:pass
      const up = splitUserPass(right); username = up.username; password = up.password;
    } else {
      const up = splitUserPass(left); username = up.username; password = up.password;
      host = rightHP.host; port = rightHP.port;                  // user:pass@host:port
    }
  } else {
    const parts = s.split(":");
    if (parts.length === 2) {
      host = parts[0]; port = parts[1];
    } else if (parts.length === 3 && isPortLike(parts[1])) {
      host = parts[0]; port = parts[1]; username = parts[2];
    } else if (parts.length === 4) {
      if (isPortLike(parts[1]) && !isPortLike(parts[3])) {
        host = parts[0]; port = parts[1]; username = parts[2]; password = parts[3];
      } else if (isPortLike(parts[3]) && !isPortLike(parts[1])) {
        username = parts[0]; password = parts[1]; host = parts[2]; port = parts[3];
      } else { return null; }
    } else { return null; }
  }

  host = (host || "").trim();
  if (!host || !isPortLike(String(port))) return null;
  return { scheme, host, port: Number(port), username, password };
}

function parseProxyFromForm() {
  const f = $("#profileForm"), box = $("#proxyResult");
  const raw = $("#proxyRawInput").value;
  if (!raw.trim()) { box.textContent = "请先粘贴代理链接"; box.className = "proxy-result bad"; return; }
  const p = parseProxyString(raw);
  if (!p) { box.textContent = "✘ 无法识别该代理格式，请检查后重试"; box.className = "proxy-result bad"; return; }
  if (p.scheme) f.proxy_scheme.value = p.scheme;
  f.proxy_host.value = p.host;
  f.proxy_port.value = p.port;
  f.proxy_username.value = p.username;
  f.proxy_password.value = p.password;
  box.textContent = `✔ 已解析：${f.proxy_scheme.value} ${p.host}:${p.port}${p.username ? "（含账号密码）" : "（无账号密码）"}`;
  box.className = "proxy-result good";
}

$("#btnParseProxyInForm").addEventListener("click", parseProxyFromForm);
$("#proxyRawInput").addEventListener("keydown", (e) => {
  if (e.key === "Enter") { e.preventDefault(); parseProxyFromForm(); }
});

/* ------------------------------------------------ 全局代理（设置页） */

function renderDefaultStartUrl(value) {
  const url = value || "about:blank";
  const input = $("#defaultStartUrl");
  const state = $("#defaultStartUrlState");
  if (input && document.activeElement !== input) input.value = url;
  if (state) state.textContent = url;
}

async function saveDefaultStartUrl(value = $("#defaultStartUrl").value.trim()) {
  const url = value || "about:blank";
  try {
    const r = await api("POST", "/settings", { default_start_url: url });
    renderDefaultStartUrl(r.default_start_url || url);
    $("#defaultStartUrlResult").textContent = "已保存，新启动的环境会使用该首页";
    toast("启动首页已保存");
  } catch (e) {
    $("#defaultStartUrlResult").textContent = `保存失败：${e.message}`;
    toast(`保存失败：${e.message}`, "err");
  }
}

$("#btnSaveDefaultStartUrl").addEventListener("click", () => saveDefaultStartUrl());
$("#btnResetDefaultStartUrl").addEventListener("click", () => saveDefaultStartUrl("about:blank"));
$("#defaultStartUrl").addEventListener("keydown", (e) => {
  if (e.key === "Enter") { e.preventDefault(); saveDefaultStartUrl(); }
});

function renderGlobalProxy(gp) {
  const has = !!gp;
  $("#gpState").textContent = has ? "已配置 ✅（新建环境默认继承 + 启动兜底）" : "未配置";
  $("#gpSummary").textContent = has
    ? `${gp.scheme}://${gp.host}:${gp.port}${gp.username ? "（含账号密码）" : ""}`
    : "-";
  if (!has) return;
  $("#gpScheme").value = gp.scheme || "http";
  $("#gpHost").value = gp.host || "";
  $("#gpPort").value = gp.port || "";
  $("#gpUser").value = gp.username || "";
  // 接口只回显掩码，密码框留空表示沿用原密码
  $("#gpPass").value = "";
}

function renderProxyRefreshState(settings) {
  const state = $("#proxyRefreshState");
  if (!state) return;
  state.textContent = settings?.proxy_refresh_configured
    ? `已配置 ✅（${settings.proxy_refresh_host || "地址已隐藏"}）`
    : "未配置";
}

function collectGlobalProxy() {
  const host = $("#gpHost").value.trim();
  if (!host) return null;
  return {
    scheme: $("#gpScheme").value,
    host,
    port: Number($("#gpPort").value),
    username: $("#gpUser").value.trim() || null,
    password: $("#gpPass").value || null,
  };
}

async function saveGlobalProxy() {
  const proxy = collectGlobalProxy();
  if (!proxy) { toast("请先填写代理地址", "err"); return; }
  if (!proxy.port) { toast("请填写有效端口", "err"); return; }
  try {
    const r = await api("POST", "/settings", { global_proxy: proxy });
    renderGlobalProxy(r.global_proxy);
    toast("全局代理已保存");
  } catch (e) { toast(`保存失败：${e.message}`, "err"); }
}

async function applyGlobalProxy(overwrite) {
  try {
    const r = await api("POST", "/settings/global-proxy/apply", { overwrite });
    $("#gpResult").textContent = `已更新 ${r.changed} 个环境`;
    await loadProfiles();
  } catch (e) { $("#gpResult").textContent = `失败：${e.message}`; }
}

async function clearGlobalProxy() {
  if (!confirm("确定清除全局代理？新建环境将不再自动继承。")) return;
  try {
    const r = await api("POST", "/settings", { clear_global_proxy: true });
    renderGlobalProxy(r.global_proxy);
    ["#gpRawInput", "#gpHost", "#gpPort", "#gpUser", "#gpPass"].forEach((s) => {
      const el = $(s); if (el) el.value = "";
    });
    $("#gpParseResult").textContent = "";
    $("#gpResult").textContent = "";
    toast("全局代理已清除");
  } catch (e) { toast(`失败：${e.message}`, "err"); }
}

$("#btnGpParse").addEventListener("click", () => {
  const box = $("#gpParseResult");
  const raw = $("#gpRawInput").value;
  if (!raw.trim()) { box.textContent = "请先粘贴代理链接"; box.className = "proxy-result bad"; return; }
  const p = parseProxyString(raw);
  if (!p) { box.textContent = "✘ 无法识别该代理格式，请检查后重试"; box.className = "proxy-result bad"; return; }
  if (p.scheme) $("#gpScheme").value = p.scheme;
  $("#gpHost").value = p.host;
  $("#gpPort").value = p.port;
  $("#gpUser").value = p.username;
  $("#gpPass").value = p.password;
  box.textContent = `✔ 已解析：${$("#gpScheme").value} ${p.host}:${p.port}${p.username ? "（含账号密码）" : "（无账号密码）"}`;
  box.className = "proxy-result good";
});
$("#gpRawInput").addEventListener("keydown", (e) => {
  if (e.key === "Enter") { e.preventDefault(); $("#btnGpParse").click(); }
});
$("#btnSaveGp").addEventListener("click", saveGlobalProxy);
$("#btnApplyGp").addEventListener("click", () => applyGlobalProxy(true));
$("#btnApplyGpFill").addEventListener("click", () => applyGlobalProxy(false));
$("#btnClearGp").addEventListener("click", clearGlobalProxy);

$("#btnSaveProxyRefresh").addEventListener("click", async () => {
  const input = $("#proxyRefreshUrl");
  const value = input.value.trim();
  if (!value) { toast("请先粘贴代理刷新地址", "err"); return; }
  $("#proxyRefreshResult").textContent = "保存中…";
  try {
    const s = await api("POST", "/settings", { proxy_refresh_url: value });
    input.value = "";
    renderProxyRefreshState(s);
    $("#proxyRefreshResult").textContent = "已保存（完整地址不会回显）";
    toast("代理刷新地址已保存");
  } catch (e) {
    $("#proxyRefreshResult").textContent = `保存失败：${e.message}`;
    toast(`保存失败：${e.message}`, "err");
  }
});

$("#btnClearProxyRefresh").addEventListener("click", async () => {
  if (!confirm("确定清除代理刷新地址？清除后首页按钮将不可用。")) return;
  try {
    const s = await api("POST", "/settings", { proxy_refresh_url: "" });
    $("#proxyRefreshUrl").value = "";
    renderProxyRefreshState(s);
    $("#proxyRefreshResult").textContent = "已清除";
    toast("代理刷新地址已清除");
  } catch (e) { toast(`清除失败：${e.message}`, "err"); }
});

/* ------------------------------------------------ 自检链接 */

async function loadDetectLinks() {
  try {
    const links = await api("GET", "/detect-links");
    $("#detectLinks").innerHTML = Object.entries(links)
      .map(([name, url]) => `<a href="${esc(url)}" target="_blank">${esc(name)}</a>`).join("");
  } catch (e) { toast(`加载链接失败：${e.message}`, "err"); }
}
$("#btnDetect").addEventListener("click", () => $("#detectModal").classList.remove("hidden"));

/* ------------------------------------------------ RPA 任务 */

const STEP_FIELDS = {
  navigate: [["url", "URL", true], ["timeout", "超时(ms)", false]],
  click: [["selector", "CSS 选择器", true], ["timeout", "超时(ms)", false]],
  type: [["selector", "CSS 选择器", true], ["text", "输入文本", true], ["press_enter", "回车提交", false, "check"]],
  press: [["key", "按键（如 Enter）", true]],
  wait: [["ms", "等待毫秒", true]],
  wait_for: [["selector", "CSS 选择器", true], ["timeout", "超时(ms)", false]],
  scroll: [["amount", "滚动像素（负为向上）", true]],
  screenshot: [["name", "截图名（可选）", false], ["full_page", "整页截图", false, "check"]],
  extract: [["selector", "CSS 选择器", true], ["attr", "属性名（留空取文本）", false], ["var", "存入变量名（可选）", false]],
  evaluate: [["expression", "JS 表达式", true, "textarea"], ["var", "存入变量名（可选）", false]],
  hover: [["selector", "CSS 选择器", true], ["timeout", "超时(ms)", false]],
  select: [["selector", "CSS 选择器", true], ["value", "选项值或文本", true]],
  upload: [["selector", "文件输入框选择器", true], ["path", "本地文件路径", true]],
  download: [["url", "下载地址（留空按回车触发）", false], ["timeout", "超时(ms)", false]],
  tab_open: [["url", "打开的 URL", false]],
  tab_switch: [["value", "标签页序号或标题包含文本", true]],
  tab_close: [],
  set_var: [["name", "变量名", true], ["value", "值（支持 {{var}} 引用）", false]],
  label: [["label", "标签名", true]],
  goto: [["label", "目标标签名", true]],
  if: [["var", "变量名", true], ["op", "比较方式", false, "select", [["equals", "等于"], ["contains", "包含"], ["exists", "已定义"]]], ["value", "比较值", false], ["then_goto", "成立时跳转标签", true], ["else_goto", "否则跳转标签（可选）", false]],
};

/* 通用高级字段：所有动作可配（label/goto/if/set_var 除外——语义冲突） */
const STEP_COMMON_FIELDS = new Set(["label", "goto", "if", "set_var"]);
const STEP_COMMON = [
  ["frame", "iframe 选择器（可选，限定步骤在 iframe 内执行）", "text"],
  ["retry", "失败重试(0-5)", "number"],
  ["on_error", "失败处置：abort=终止 / continue=继续 / goto:标签名", "text"],
];

const STEP_LABELS = {
  navigate: "打开页面", click: "点击", type: "输入文本", press: "按键",
  wait: "等待", wait_for: "等待元素", scroll: "滚动", screenshot: "截图",
  extract: "抽取数据", evaluate: "执行 JS",
  hover: "悬停", select: "下拉选择", upload: "上传文件", download: "下载文件",
  tab_open: "新标签页", tab_switch: "切换标签", tab_close: "关闭标签",
  set_var: "设置变量", label: "标签", goto: "跳转", if: "条件分支",
};

function stepFieldHtml(key, label, required, kind, val, options) {
  if (kind === "check") {
    return `<label class="checkbox w-s"><input type="checkbox" data-k="${key}" ${val ? "checked" : ""}>${label}</label>`;
  }
  if (kind === "textarea") {
    return `<label style="flex-basis:100%">${label}<textarea data-k="${key}" rows="2">${esc(val)}</textarea></label>`;
  }
  if (kind === "select") {
    const opts = (options || []).map(([v, l]) =>
      `<option value="${esc(v)}" ${String(val ?? "") === String(v) ? "selected" : ""}>${l}</option>`).join("");
    return `<label>${label}<select data-k="${key}"><option value="" ${!val ? "selected" : ""}></option>${opts}</select></label>`;
  }
  const type = kind === "number" ? "number" : "text";
  return `<label>${label}<input type="${type}" data-k="${key}" value="${esc(val)}" ${required ? `data-req="1" placeholder="必填"` : ""}></label>`;
}

function stepRowHtml(step = { action: "navigate" }) {
  const action = step.action || "navigate";
  const fields = STEP_FIELDS[action] || [];
  const params = fields.map(([key, label, required, kind, options]) =>
    stepFieldHtml(key, label, required, kind, step[key] ?? "", options)).join("");
  // 通用高级字段（frame / retry / on_error），折叠收纳避免喧宾夺主
  const common = STEP_COMMON_FIELDS.has(action) ? "" :
    `<details class="step-advanced"><summary>高级</summary><div class="step-params">` +
    STEP_COMMON.map(([key, label, kind]) =>
      stepFieldHtml(key, label, false, kind, step[key] ?? "")).join("") +
    `</div></details>`;
  return `<div class="step-row">
    <select class="step-action">
      ${Object.entries(STEP_LABELS).map(([v, l]) =>
        `<option value="${v}" ${v === action ? "selected" : ""}>${l}</option>`).join("")}
    </select>
    <div class="step-params">${params}</div>
    ${common}
    <button type="button" class="btn small danger step-del">✕</button>
  </div>`;
}

function renderStepEditor(steps) {
  $("#stepEditor").innerHTML = (steps && steps.length ? steps : [{}]).map((s) => stepRowHtml(s)).join("");
}

$("#stepEditor").addEventListener("change", (e) => {
  if (e.target.classList.contains("step-action")) {
    const row = e.target.closest(".step-row");
    // 切换动作时保留通用字段（selector/url 等）
    const kept = {};
    row.querySelectorAll("[data-k]").forEach((inp) => {
      if (inp.type === "checkbox") { if (inp.checked) kept[inp.dataset.k] = true; }
      else if (inp.value) kept[inp.dataset.k] = inp.value;
    });
    const tmp = document.createElement("div");
    tmp.innerHTML = stepRowHtml({ action: e.target.value, ...kept });
    row.replaceWith(tmp.firstChild);
  }
});

$("#stepEditor").addEventListener("click", (e) => {
  if (e.target.classList.contains("step-del")) {
    if ($$("#stepEditor .step-row").length <= 1) { toast("至少保留一个步骤", "err"); return; }
    e.target.closest(".step-row").remove();
  }
});

$("#btnAddStep").addEventListener("click", () => {
  $("#stepEditor").insertAdjacentHTML("beforeend", stepRowHtml());
});

function collectSteps() {
  return $$("#stepEditor .step-row").map((row) => {
    const step = { action: row.querySelector(".step-action").value };
    row.querySelectorAll("[data-k]").forEach((inp) => {
      const k = inp.dataset.k;
      if (inp.type === "checkbox") { if (inp.checked) step[k] = true; }
      else if (inp.value !== "") {
        step[k] = (k === "timeout" || k === "ms" || k === "amount" || k === "retry") ? Number(inp.value) : inp.value;
      }
    });
    return step;
  });
}

$("#btnNewTask").addEventListener("click", () => {
  editingTaskId = null;
  $("#taskModalTitle").textContent = "新建任务";
  $("#taskName").value = "";
  $("#taskNotes").value = "";
  $("#taskWebhook").value = "";
  renderStepEditor([]);
  $("#taskModal").classList.remove("hidden");
});

$("#taskSave").addEventListener("click", async () => {
  const name = $("#taskName").value.trim();
  if (!name) { toast("请填写任务名称", "err"); return; }
  const steps = collectSteps();
  const webhook = $("#taskWebhook").value.trim() || null;
  try {
    if (editingTaskId) await api("PUT", `/tasks/${editingTaskId}`, { name, notes: $("#taskNotes").value, steps, webhook_url: webhook });
    else await api("POST", "/tasks", { name, notes: $("#taskNotes").value, steps, webhook_url: webhook });
    toast("任务已保存");
    $("#taskModal").classList.add("hidden");
    await loadTasks();
  } catch (e) { toast(`保存失败：${e.message}`, "err"); }
});

async function loadTasks() {
  tasks = await api("GET", "/tasks");
  const tbody = $("#taskRows");
  tbody.innerHTML = tasks.length ? tasks.map((t) => `<tr data-id="${t.id}">
    <td><b>${esc(t.name)}</b></td>
    <td>${t.steps_count ?? t.steps.length}</td>
    <td class="muted">${esc(t.notes)}</td>
    <td class="mono">${esc(t.updated_at?.replace("T", " ").slice(0, 19))}</td>
    <td>
      <button class="btn small primary" data-act="run">运行</button>
      <button class="btn small" data-act="edit">编辑</button>
      <button class="btn small danger" data-act="del">删除</button>
    </td>
  </tr>`).join("") : '<tr><td colspan="5" class="empty">暂无任务，点击「新建任务」创建</td></tr>';
  await loadRuns();
}

$("#btnRefreshTasks").addEventListener("click", () => loadTasks().then(() => toast("已刷新")).catch((e) => toast(e.message, "err")));

$("#btnWarmupTpl").addEventListener("click", async () => {
  if (!confirm("创建「环境预热」任务模板？（访问中性高流量站点积累浏览历史与信誉）")) return;
  try {
    await api("POST", "/task-templates/warmup/create");
    toast("预热任务已创建，可在任务列表中对其运行（建议有头模式+人机化）");
    await loadTasks();
  } catch (e) { toast(e.message, "err"); }
});

$("#taskRows").addEventListener("click", (e) => {
  const btn = e.target.closest("button[data-act]");
  if (!btn) return;
  const id = btn.closest("tr").dataset.id;
  const t = tasks.find((x) => x.id === id);
  if (btn.dataset.act === "edit") {
    editingTaskId = id;
    $("#taskModalTitle").textContent = `编辑任务：${t.name}`;
    $("#taskName").value = t.name;
    $("#taskNotes").value = t.notes;
    $("#taskWebhook").value = t.webhook_url || "";
    renderStepEditor(t.steps);
    $("#taskModal").classList.remove("hidden");
  } else if (btn.dataset.act === "run") {
    currentRunTaskId = t.id;
    openRunModal(t);
  } else if (btn.dataset.act === "del") {
    if (confirm(`确定删除任务「${t.name}」？`)) {
      api("DELETE", `/tasks/${id}`).then(() => { toast("已删除"); loadTasks(); })
        .catch((err) => toast(`删除失败：${err.message}`, "err"));
    }
  }
});

/* ------------------------------------------------ 任务运行 */

function openRunModal(task) {
  $("#runModalTitle").textContent = `运行任务：${task.name}`;
  $("#runProfileList").innerHTML = profiles.map((p) => `
    <label class="checkbox"><input type="checkbox" value="${p.id}" class="run-p">
      ${esc(p.name)}（${esc(p.kernel)} / ${esc(p.target_os)}）</label>`).join("")
    || '<p class="muted">没有可选环境</p>';
  $("#runAutoClose").checked = true;
  $("#runVisible").checked = false;
  $("#runHumanize").checked = false;
  $("#runModal").classList.remove("hidden");
}

$("#btnDoRun").addEventListener("click", async () => {
  const ids = $$(".run-p:checked").map((c) => c.value);
  if (!ids.length) { toast("请选择至少一个环境", "err"); return; }
  try {
    const r = await api("POST", `/tasks/${currentRunTaskId}/run`, {
      profile_ids: ids,
      headless: !$("#runVisible").checked,
      auto_close: $("#runAutoClose").checked,
      humanize: $("#runHumanize").checked,
    });
    toast(`已提交 ${r.count} 个运行（Run: ${r.run_ids.join(", ")}）`);
    $("#runModal").classList.add("hidden");
    await loadRuns();
  } catch (e) { toast(`运行失败：${e.message}`, "err"); }
});

async function loadRuns() {
  const runs = await api("GET", "/task-runs?limit=50");
  const tbody = $("#runRows");
  tbody.innerHTML = runs.length ? runs.map((r) => `<tr data-id="${r.id}">
    <td class="mono">${esc(r.id)}</td>
    <td>${esc(r.task_name)}</td>
    <td>${esc(r.profile_name)}</td>
    <td><span class="pill ${{ success: "success", failed: "failed", running: "running", cancelled: "cancelled" }[r.status] || "muted"}">${{ success: "✔ 成功", failed: "✘ 失败", running: "⟳ 运行中", cancelled: "已取消" }[r.status] || esc(r.status)}</span></td>
    <td class="mono">${esc(r.started_at?.replace("T", " ").slice(0, 19))}</td>
    <td>
      <button class="btn small" data-act="detail">详情</button>
      ${r.status === "running" ? '<button class="btn small danger" data-act="cancel">取消</button>' : ""}
    </td>
  </tr>`).join("") : '<tr><td colspan="6" class="empty">暂无运行记录</td></tr>';
}

$("#runRows").addEventListener("click", (e) => {
  const btn = e.target.closest("button[data-act]");
  if (!btn) return;
  const id = btn.closest("tr").dataset.id;
  if (btn.dataset.act === "detail") showRunDetail(id);
  else if (btn.dataset.act === "cancel") {
    api("POST", `/task-runs/${id}/cancel`).then(() => { toast("已请求取消"); loadRuns(); })
      .catch((err) => toast(`取消失败：${err.message}`, "err"));
  }
});

async function showRunDetail(runId) {
  currentRunId = runId;
  await refreshRunDetail();
  $("#runDetailModal").classList.remove("hidden");
}

async function refreshRunDetail() {
  if (!currentRunId) return;
  const r = await api("GET", `/task-runs/${currentRunId}`);
  $("#runDetailId").textContent = `${r.id} · ${r.task_name} · ${r.profile_name}`;
  $("#runDetailBody").innerHTML = `
    <div class="kv">
      <div class="item"><div class="k">状态</div><div class="v run-status ${esc(r.status)}">${esc(r.status)}</div></div>
      <div class="item"><div class="k">开始</div><div class="v mono">${esc(r.started_at?.replace("T", " ").slice(0, 19))}</div></div>
      <div class="item"><div class="k">结束</div><div class="v mono">${esc(r.finished_at?.replace("T", " ").slice(0, 19) || "—")}</div></div>
      ${r.error ? `<div class="item"><div class="k">错误</div><div class="v" style="color:var(--danger)">${esc(r.error)}</div></div>` : ""}
    </div>
    ${(r.results || []).map((s) => `
      <div class="step-result s-${esc(s.status)}">
        <div class="head"><b>${STEP_LABELS[s.action] || esc(s.action)}</b>
          <span class="muted">#${s.index + 1}</span>
          <span class="${s.status === "ok" ? "" : "run-status " + esc(s.status)}">${s.status === "ok" ? "✔" : esc(s.status)}</span>
        </div>
        ${s.detail ? `<div class="muted" style="margin-top:4px">${esc(s.detail)}</div>` : ""}
        ${s.screenshot ? `<img src="${esc(s.screenshot)}" loading="lazy">` : ""}
        ${s.extracted ? `<div class="extracted"><b>抽取结果 (${s.extracted.length})：</b><br>${esc(s.extracted.join(" | "))}</div>` : ""}
        ${s.value !== undefined ? `<div class="extracted"><b>返回值：</b><br>${esc(JSON.stringify(s.value, null, 2))}</div>` : ""}
      </div>`).join("") || '<p class="muted">尚无步骤结果</p>'}`;
}

$("#btnRefreshRun").addEventListener("click", () => refreshRunDetail().catch((e) => toast(e.message, "err")));

/* ------------------------------------------------ 审计日志 */

async function loadLogs(append = false) {
  const action = $("#logFilter").value.trim();
  const qs = `/audit-logs?limit=50&offset=${logOffset}${action ? `&action=${encodeURIComponent(action)}` : ""}`;
  const logs = await api("GET", qs);
  // 结果列此前只有「成功 / 非成功」两档，降档审计的 warn 会被画成红色错误，
  // 与真正的失败（error/denied）混在一起看不出轻重。
  const RESULT_PILL = { ok: ["ok", "成功"], warn: ["warn", "需注意"] };
  const RESULT_UNKNOWN = ["err", null];
  const resultCell = (r) => {
    const [cls, label] = RESULT_PILL[r] || RESULT_UNKNOWN;
    return `<span class="pill ${cls}">${esc(label || r)}</span>`;
  };
  const rows = logs.map((l) => `<tr>
    <td class="mono">${esc(l.ts?.replace("T", " ").slice(0, 19))}</td>
    <td class="mono" style="color:var(--primary)">${esc(l.action)}</td>
    <td>${esc(l.target)}</td>
    <td class="muted">${esc(l.detail)}</td>
    <td>${resultCell(l.result)}</td>
  </tr>`);
  const tbody = $("#logRows");
  if (append) tbody.insertAdjacentHTML("beforeend", rows.join(""));
  else tbody.innerHTML = rows.join("") || '<tr><td colspan="5" class="empty">暂无日志</td></tr>';
  $("#btnMoreLogs").disabled = logs.length < 50;
}

$("#btnRefreshLogs").addEventListener("click", () => { logOffset = 0; loadLogs().catch((e) => toast(e.message, "err")); });
$("#logFilter").addEventListener("keydown", (e) => { if (e.key === "Enter") { logOffset = 0; loadLogs().catch(() => {}); } });
$("#btnMoreLogs").addEventListener("click", () => { logOffset += 50; loadLogs(true).catch(() => {}); });

/* ------------------------------------------------ 设置 */

async function loadSettings() {
  const s = await api("GET", "/settings");
  $("#keyState").textContent = s.api_key_enabled ? "已开启 🔒" : "未开启";
  $("#keyMasked").textContent = s.api_key_masked;
  $("#btnToggleKey").textContent = s.api_key_enabled ? "关闭认证" : "开启认证";
  $("#fullKeyHint").textContent = "";
  $("#btnToggleSyncServer").textContent = s.sync_server_enabled ? "关闭同步服务器" : "开启同步服务器";
  $("#syncTokenHint").textContent = s.sync_server_enabled ? `令牌：${s.sync_token_masked}` : "";
  if (document.activeElement !== $("#syncRemoteUrl")) $("#syncRemoteUrl").value = s.sync_remote_url || "";
  if (!s.sync_remote_configured) $("#syncRemoteToken").value = "";
  $("#autoSyncToggle").checked = !!s.auto_sync;
  renderDefaultStartUrl(s.default_start_url || "about:blank");
  $("#defaultStartUrlResult").textContent = "";
  renderGlobalProxy(s.global_proxy);
  renderProxyRefreshState(s);
  // 保存后清空输入框；已有配置不向页面回填完整 URL。
  if (document.activeElement !== $("#proxyRefreshUrl")) $("#proxyRefreshUrl").value = "";
  await Promise.all([loadMembers(), loadIdentity()]);
}

async function loadIdentity() {
  try {
    const me = await api("GET", "/me");
    $("#identityBadge").innerHTML =
      `身份：<b>${esc(me.name)}</b>（${me.role === "admin" ? "管理员" : "操作员"}）` +
      (me.auth_enabled ? "" : " · 认证未开启");
  } catch (e) { $("#identityBadge").textContent = ""; }
}

async function loadMembers() {
  try {
    const members = await api("GET", "/members");
    $("#memberRows").innerHTML = members.map((m) => `<tr data-id="${m.id}">
      <td><b>${esc(m.name)}</b></td>
      <td>${m.role === "admin" ? "admin（管理员）" : "operator（操作员）"}</td>
      <td class="mono">${esc(m.api_key_masked)}</td>
      <td>${m.enabled ? '<span class="pill ok">启用</span>' : '<span class="pill muted">停用</span>'}</td>
      <td>
        <button class="btn small" data-act="toggle">${m.enabled ? "停用" : "启用"}</button>
        <button class="btn small danger" data-act="del">删除</button>
      </td>
    </tr>`).join("");
  } catch (e) {
    $("#memberRows").innerHTML = `<tr><td colspan="5" class="empty muted">${esc(e.message)}</td></tr>`;
  }
}

$("#memberRows").addEventListener("click", async (e) => {
  const btn = e.target.closest("button[data-act]");
  if (!btn) return;
  const id = btn.closest("tr").dataset.id;
  try {
    if (btn.dataset.act === "toggle") { await api("POST", `/members/${id}/toggle`); await loadMembers(); }
    else if (btn.dataset.act === "del") {
      if (confirm("确定删除该成员？其密钥立即失效。")) {
        await api("DELETE", `/members/${id}`); await loadMembers();
      }
    }
  } catch (err) { toast(err.message, "err"); }
});

$("#btnAddMember").addEventListener("click", async () => {
  const name = $("#memberName").value.trim();
  if (!name) { toast("请填写成员名称", "err"); return; }
  try {
    const m = await api("POST", "/members", { name, role: $("#memberRole").value });
    $("#newMemberKey").textContent = `${name} 的密钥：${m.api_key}（仅显示一次，请复制保存）`;
    $("#memberName").value = "";
    await loadMembers();
  } catch (e) { toast(`添加失败：${e.message}`, "err"); }
});

$("#btnToggleKey").addEventListener("click", async () => {
  try {
    const s = await api("GET", "/settings");
    const enable = !s.api_key_enabled;
    if (enable && !confirm("开启后所有 API 请求都需要成员 X-API-Key，确认开启？")) return;
    const r = await api("POST", "/settings", { api_key_enabled: enable });
    if (enable) {
      $("#fullKeyHint").textContent = "本浏览器已沿用管理员密钥";
      toast("认证已开启");
    } else toast("认证已关闭");
    await Promise.all([loadSettings(), loadStatus(), loadIdentity()]);
  } catch (e) { toast(e.message, "err"); }
});

$("#btnRegenKey").addEventListener("click", async () => {
  if (!confirm("重新生成后旧管理员密钥立即失效，确认？")) return;
  const r = await api("POST", "/settings", { regenerate_key: true });
  localStorage.setItem("fpwb_api_key", r.api_key);
  $("#fullKeyHint").textContent = `新管理员密钥：${r.api_key}（已自动填入本浏览器）`;
  toast("管理员密钥已重新生成");
  await loadSettings();
});

$("#btnPairCode").addEventListener("click", async () => {
  try {
    const r = await api("POST", "/pair/create");
    $("#fullKeyHint").textContent =
      `插件配对码：${r.pairing_code}（${Math.round(r.expires_in / 60)} 分钟内有效，一次性）`;
    toast(`配对码 ${r.pairing_code} 已生成，请在插件中输入`);
  } catch (e) { toast(`生成失败：${e.message}`, "err"); }
});

$("#btnToggleSyncServer").addEventListener("click", async () => {
  const s = await api("GET", "/settings");
  const enable = !s.sync_server_enabled;
  if (enable && !confirm("开启后其它节点可用同步令牌向本机推拉环境配置，确认开启？")) return;
  const r = await api("POST", "/settings", { sync_server_enabled: enable });
  if (enable && r.sync_token) {
    $("#syncTokenHint").textContent = `新同步令牌：${r.sync_token}（请复制保存）`;
  }
  toast(enable ? "同步服务器已开启" : "同步服务器已关闭");
  await Promise.all([loadSettings(), loadStatus()]);
});

$("#btnRegenSyncToken").addEventListener("click", async () => {
  if (!confirm("重新生成后旧同步令牌立即失效，确认？")) return;
  const r = await api("POST", "/settings", { regenerate_sync_token: true });
  $("#syncTokenHint").textContent = `新同步令牌：${r.sync_token}（请复制保存）`;
  await loadSettings();
});

$("#btnSaveSyncRemote").addEventListener("click", async () => {
  try {
    const body = { sync_remote_url: $("#syncRemoteUrl").value.trim() };
    const token = $("#syncRemoteToken").value.trim();
    if (token) body.sync_remote_token = token;
    await api("POST", "/settings", body);
    $("#syncRemoteToken").value = "";
    toast("远端同步配置已保存");
    await loadSettings();
  } catch (e) { toast(e.message, "err"); }
});

$("#autoSyncToggle").addEventListener("change", async (e) => {
  const enable = e.target.checked;
  try {
    await api("POST", "/settings", { auto_sync: enable });
    toast(enable ? "已开启自动同步（每 30 分钟推送一次）" : "已关闭自动同步");
  } catch (err) {
    e.target.checked = !enable;
    toast(`设置失败：${err.message}`, "err");
  }
});

$("#btnSyncPush").addEventListener("click", async () => {
  $("#syncResult").textContent = "推送中…";
  try {
    const r = await api("POST", "/sync/push");
    $("#syncResult").textContent = `推送完成：新建 ${r.created} 更新 ${r.updated} 跳过 ${r.skipped}`;
    toast("推送完成");
  } catch (e) { $("#syncResult").textContent = ""; toast(`推送失败：${e.message}`, "err"); }
});

$("#btnSyncPull").addEventListener("click", async () => {
  if (!confirm("拉取会按最新修改合并本地环境（远端删除会同步删除本地），确认？")) return;
  $("#syncResult").textContent = "拉取中…";
  try {
    const r = await api("POST", "/sync/pull");
    $("#syncResult").textContent = `拉取完成：新建 ${r.created} 更新 ${r.updated} 删除 ${r.deleted}`;
    toast("拉取完成");
    await loadProfiles();
  } catch (e) { $("#syncResult").textContent = ""; toast(`拉取失败：${e.message}`, "err"); }
});

$("#btnBackup").addEventListener("click", async () => {
  const backup = await api("GET", "/system/backup");
  downloadJson(backup, `fpwb-backup-${new Date().toISOString().slice(0, 10)}.json`);
  toast(`已下载备份（${backup.count} 个环境）`);
});

$("#btnRestore").addEventListener("click", async () => {
  const file = $("#restoreFile").files[0];
  if (!file) { toast("请选择备份 JSON 文件", "err"); return; }
  if (!confirm("恢复将清空并重建现有全部环境（数据目录不保留），确认继续？")) return;
  try {
    const backup = JSON.parse(await file.text());
    const r = await api("POST", "/system/restore", backup);
    toast(`已恢复 ${r.restored} 个环境`);
    await Promise.all([loadProfiles(), loadStatus()]);
  } catch (e) { toast(`恢复失败：${e.message}`, "err"); }
});

/* ================================================================ Phase 3: 调度计划 */

let editingScheduleId = null;

async function loadSchedules() {
  const list = await api("GET", "/schedules");
  const tbody = $("#scheduleRows");
  if (!list.length) {
    tbody.innerHTML = '<tr><td colspan="8" class="empty">暂无调度计划，点击「新建调度」创建</td></tr>';
    return;
  }
  if (!tasks.length) { try { tasks = await api("GET", "/tasks"); } catch (e) {} }
  tbody.innerHTML = list.map((s) => {
    const task = tasks.find((t) => t.id === s.task_id);
    return `<tr data-id="${s.id}">
      <td><b>${esc(s.name)}</b></td>
      <td>${esc(task ? task.name : s.task_id)}</td>
      <td>${esc(s.describe || (s.kind === "daily" ? `每日 ${s.daily_time}` : `每 ${s.interval_minutes} 分钟`))}</td>
      <td>${s.profile_ids.length}</td>
      <td class="mono">${esc(s.last_run_at?.replace("T", " ").slice(0, 19) || "—")}</td>
      <td class="mono">${esc(s.next_run_at?.replace("T", " ").slice(5, 19) || "—")}</td>
      <td>${s.enabled ? '<span style="color:var(--ok)">启用</span>' : '<span class="muted">暂停</span>'}</td>
      <td>
        <button class="btn small primary" data-act="run">立即运行</button>
        <button class="btn small" data-act="toggle">${s.enabled ? "暂停" : "启用"}</button>
        <button class="btn small" data-act="edit">编辑</button>
        <button class="btn small danger" data-act="del">删除</button>
      </td>
    </tr>`;
  }).join("");
}

function openScheduleModal(schedule) {
  editingScheduleId = schedule ? schedule.id : null;
  $("#scheduleModalTitle").textContent = schedule ? `编辑调度：${schedule.name}` : "新建调度";
  $("#scheduleTask").innerHTML = tasks.map((t) =>
    `<option value="${t.id}" ${schedule && schedule.task_id === t.id ? "selected" : ""}>${esc(t.name)}</option>`).join("")
    || '<option value="">（请先创建 RPA 任务）</option>';
  $("#scheduleName").value = schedule ? schedule.name : "";
  $("#scheduleKind").value = schedule ? schedule.kind : "daily";
  $("#scheduleDailyTime").value = schedule?.daily_time || "01:30";
  $("#scheduleInterval").value = schedule?.interval_minutes || 60;
  $("#scheduleTimezone").value = schedule?.timezone || "";
  $$("#scheduleWeekdays input[type=checkbox]").forEach((c) =>
    c.checked = schedule ? (schedule.weekdays || []).includes(Number(c.value)) : false);
  $("#scheduleHeadless").checked = schedule ? schedule.headless : true;
  $("#scheduleAutoClose").checked = schedule ? schedule.auto_close : true;
  const selected = new Set(schedule ? schedule.profile_ids : []);
  $("#scheduleProfileList").innerHTML = profiles.map((p) => `
    <label class="checkbox"><input type="checkbox" value="${p.id}" class="sched-p" ${selected.has(p.id) ? "checked" : ""}>
      ${esc(p.name)}（${esc(p.kernel)}）</label>`).join("") || '<p class="muted">没有可选环境</p>';
  syncScheduleKindFields();
  $("#scheduleModal").classList.remove("hidden");
}

function syncScheduleKindFields() {
  const daily = $("#scheduleKind").value === "daily";
  $("#scheduleDailyWrap").style.display = daily ? "" : "none";
  $("#scheduleIntervalWrap").style.display = daily ? "none" : "";
  $("#scheduleTimezoneWrap").style.display = daily ? "" : "none";
  $("#scheduleWeekdayWrap").style.display = daily ? "" : "none";
}
$("#scheduleKind").addEventListener("change", syncScheduleKindFields);

$("#btnNewSchedule").addEventListener("click", async () => {
  if (!tasks.length) { try { tasks = await api("GET", "/tasks"); } catch (e) {} }
  openScheduleModal(null);
});
$("#btnRefreshSchedules").addEventListener("click", () => loadSchedules().then(() => toast("已刷新")).catch((e) => toast(e.message, "err")));

$("#scheduleSave").addEventListener("click", async () => {
  const name = $("#scheduleName").value.trim();
  if (!name) { toast("请填写调度名称", "err"); return; }
  const taskId = $("#scheduleTask").value;
  if (!taskId) { toast("请选择任务（先创建 RPA 任务）", "err"); return; }
  const ids = $$(".sched-p:checked").map((c) => c.value);
  if (!ids.length) { toast("请选择至少一个环境", "err"); return; }
  const body = {
    name, task_id: taskId, kind: $("#scheduleKind").value,
    daily_time: $("#scheduleKind").value === "daily" ? $("#scheduleDailyTime").value : null,
    interval_minutes: $("#scheduleKind").value === "interval" ? Number($("#scheduleInterval").value) : null,
    profile_ids: ids,
    headless: $("#scheduleHeadless").checked, auto_close: $("#scheduleAutoClose").checked,
    timezone: $("#scheduleKind").value === "daily" ? ($("#scheduleTimezone").value.trim() || null) : null,
    weekdays: $("#scheduleKind").value === "daily"
      ? $$("#scheduleWeekdays input[type=checkbox]:checked").map((c) => Number(c.value)) : [],
  };
  try {
    if (editingScheduleId) await api("PUT", `/schedules/${editingScheduleId}`, body);
    else await api("POST", "/schedules", body);
    toast("调度已保存");
    $("#scheduleModal").classList.add("hidden");
    await loadSchedules();
  } catch (e) { toast(`保存失败：${e.message}`, "err"); }
});

$("#scheduleRows").addEventListener("click", async (e) => {
  const btn = e.target.closest("button[data-act]");
  if (!btn) return;
  const id = btn.closest("tr").dataset.id;
  try {
    if (btn.dataset.act === "run") {
      const r = await api("POST", `/schedules/${id}/run-now`);
      toast(`已提交 ${r.submitted} 个运行，可在 RPA 任务页查看`);
    } else if (btn.dataset.act === "toggle") {
      const list = await api("GET", "/schedules");
      const s = list.find((x) => x.id === id);
      await api("PUT", `/schedules/${id}`, { enabled: !s.enabled });
      await loadSchedules();
    } else if (btn.dataset.act === "edit") {
      const list = await api("GET", "/schedules");
      openScheduleModal(list.find((x) => x.id === id));
    } else if (btn.dataset.act === "del") {
      if (confirm("确定删除该调度？")) { await api("DELETE", `/schedules/${id}`); await loadSchedules(); }
    }
  } catch (err) { toast(err.message, "err"); }
});

/* ================================================================ Phase 3: 矩阵风控 */

let lastMatrix = null;

async function loadMatrix() {
  lastMatrix = await api("GET", "/matrix/report");
    const m = lastMatrix;
    $("#matrixSummary").innerHTML =
      `共 <b>${m.total}</b> 个环境 · <span class="pill ok">健康 ${m.summary.clean}</span> ` +
      `<span class="pill warn">中危 ${m.summary.medium}</span> ` +
      `<span class="pill err">高危 ${m.summary.high}</span>`;
  // 代理会话复用不能靠重生成指纹修复；只在存在指纹类风险时显示批量
  // 重生成按钮，避免用户误以为点击后会解除出口/会话关联。
  const fingerprintRisks = m.risks.filter((r) => r.action === "regenerate");
  $("#btnRegenRisky").style.display = fingerprintRisks.length ? "" : "none";

  const distSection = (title, items) => {
    if (!items.length) return "";
    const max = items[0].count;
    return `<div class="settings-section"><h3>${title}</h3>` + items.slice(0, 8).map((it) => `
      <div class="matrix-bar-row">
        <span class="matrix-bar-label" title="${esc(it.value)}">${esc(String(it.value))}</span>
        <div class="matrix-bar-track">
          <div class="matrix-bar-fill" style="width:${(it.count / max) * 100}%"></div>
        </div>
        <b class="matrix-bar-count">${it.count}</b>
      </div>`).join("") + "</div>";
  };
  $("#matrixDist").innerHTML =
    distSection("操作系统", m.distribution.os) +
    distSection("GPU 渲染器", m.distribution.gpu) +
    distSection("屏幕分辨率", m.distribution.screen) +
    distSection("CPU 核心", m.distribution.hardware_concurrency);

  $("#matrixDups").innerHTML = m.duplicates.length
    ? m.duplicates.map((g) => `
      <div class="step-result s-failed">
        <div class="head"><b>⚠ ${g.size} 个环境共享低熵可见签名</b></div>
        <div class="muted" style="margin-top:4px">${esc(g.members.map((x) => x.name).join("、"))}</div>
        <div class="mono muted" style="margin-top:2px;font-size:11px">${esc(g.signature[1])} · ${esc(String(g.signature[2]).slice(0, 60))}</div>
        <div class="muted" style="margin-top:2px;font-size:11px">机型档案：${esc(g.members.map((x) => x.device_model || "未知").join("、"))}</div>
      </div>`).join("")
    : '<p class="muted" style="margin-bottom:12px">✔ 未发现指纹重复</p>';

  $("#matrixRisks").innerHTML = m.risks.length
    ? `<table class="list"><thead><tr><th>环境</th><th>风险</th><th>原因</th><th>操作</th></tr></thead><tbody>` +
      m.risks.map((r) => `<tr data-id="${r.profile_id}">
        <td><b>${esc(r.name)}</b></td>
        <td>${r.risk === "high" ? '<span class="pill failed">高危</span>' : '<span class="pill warn">中危</span>'}</td>
        <td class="muted">${esc(r.reason)}</td>
        <td>${r.action === "edit_proxy"
          ? '<button class="btn small primary" data-act="edit-proxy">编辑代理</button>'
          : '<button class="btn small primary" data-act="regen">重生成指纹</button>'}</td>
      </tr>`).join("") + "</tbody></table>"
    : '<p class="muted">✔ 全部环境指纹健康</p>';
}

$("#btnRefreshMatrix").addEventListener("click", () => loadMatrix().then(() => toast("扫描完成")).catch((e) => toast(e.message, "err")));

async function regenFingerprints(ids) {
  if (!confirm(`确定为 ${ids.length} 个环境重新生成指纹？（Cookie 保留，指纹焕新）`)) return;
  try {
    const r = await api("POST", "/matrix/regenerate", { profile_ids: ids });
    const okCount = r.filter((x) => x.ok).length;
    // 去重时若钉住的机型/版本在原机型池里找不到不撞车的组合，服务端会放开
    // 这两项（形态与桌面模式不动），并在 identity 字段回报。这是身份层面的
    // 变更，不能混在「已重生成 N 个」里悄悄过去。
    const relaxed = r.filter((x) => x.ok && x.identity);
    const failed = r.filter((x) => !x.ok);
    const parts = [`已重生成 ${okCount}/${ids.length} 个环境指纹`];
    if (relaxed.length) {
      const who = relaxed.slice(0, 3).map((x) => x.name || x.profile_id).join("、");
      parts.push(`${relaxed.length} 个为避开撞车放开了机型/版本（${who}${relaxed.length > 3 ? " 等" : ""}），形态与桌面模式未动——请确认机型是否仍合适`);
    }
    if (failed.length) {
      parts.push(`${failed.length} 个失败：${failed.map((x) => `${x.name || x.profile_id}（${x.error || "未知原因"}）`).join("；")}`);
    }
    toast(parts.join("；"), relaxed.length || failed.length ? "err" : undefined);
    await Promise.all([loadMatrix(), loadProfiles()]);
  } catch (e) { toast(e.message, "err"); }
}

$("#matrixRisks").addEventListener("click", (e) => {
  const btn = e.target.closest("button[data-act='regen']");
  if (btn) regenFingerprints([btn.closest("tr").dataset.id]);
  const proxyBtn = e.target.closest("button[data-act='edit-proxy']");
  if (proxyBtn) editProxyFromMatrix(proxyBtn.closest("tr").dataset.id);
});

async function editProxyFromMatrix(id) {
  try {
    const p = await api("GET", `/profiles/${id}`);
    // 代理会话风险要在环境配置里处理；直接打开编辑表单并保留其余指纹/启动项。
    const envTab = document.querySelector('nav.tabs button[data-tab="env"]');
    if (envTab) envTab.click();
    openProfileModal(p);
    toast("请为该环境配置独立且稳定的代理 session");
  } catch (e) { toast(`读取环境失败：${e.message}`, "err"); }
}

$("#btnRegenRisky").addEventListener("click", () => {
  if (!lastMatrix) return;
  regenFingerprints(lastMatrix.risks
    .filter((r) => r.action === "regenerate")
    .map((r) => r.profile_id));
});

/* ------------------------------------------------ 通用模态/初始化 */

$("#btnRefresh").addEventListener("click", () =>
  Promise.all([loadProfiles(), loadStatus()]).then(() => toast("已刷新")));

document.querySelectorAll("[data-close]").forEach((btn) =>
  btn.addEventListener("click", (e) => e.target.closest(".modal-backdrop").classList.add("hidden")));
document.querySelectorAll(".modal-backdrop").forEach((bd) =>
  bd.addEventListener("mousedown", (e) => { if (e.target === bd) bd.classList.add("hidden"); }));

(async function init() {
  try {
    await Promise.all([loadStatus(), loadProfiles(), loadDetectLinks(), loadSettings()]);
    setInterval(() => {
      loadProfiles().catch(() => {});
      loadStatus().catch(() => {});
      if ($("#tab-tasks").classList.contains("active")) loadRuns().catch(() => {});
    }, 5000);
  } catch (e) {
    toast(`初始化失败：${e.message}`, "err");
  }
})();
