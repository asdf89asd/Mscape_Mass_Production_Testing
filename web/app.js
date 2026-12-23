// Jetson 多型号自动化产测上位机前端逻辑
const THEME_STORAGE_KEY = "mscape_theme";

function getCurrentTheme() {
  return document.documentElement.dataset.theme === "dark" ? "dark" : "light";
}

function updateThemeToggleButton() {
  const isDark = getCurrentTheme() === "dark";
  const btn = document.getElementById("btnThemeToggle");
  if (btn) {
    btn.title = isDark ? "当前：暗色模式（点击切换浅色）" : "当前：浅色模式（点击切换暗色）";
    btn.setAttribute("aria-pressed", isDark ? "true" : "false");
  }
}

function applyTheme(theme, persist = true) {
  const next = theme === "dark" ? "dark" : "light";
  document.documentElement.dataset.theme = next;
  if (persist) {
    try { localStorage.setItem(THEME_STORAGE_KEY, next); } catch (_e) {}
  }
  updateThemeToggleButton();
}

function toggleTheme() {
  applyTheme(getCurrentTheme() === "dark" ? "light" : "dark", true);
}

let currentProfile = null;
let currentProfileId = "";
let allProfiles = [];
let allProfileSeries = [];
let cfgFilterSeries = "ALL";
let lastUsbSnapshot = null;
let availableSerialPorts = [];
let availableCanIfaces = [];
let availableEthIfaces = [];
let activeTab = "overview";
let logAfterSeq = 0;
let logTotalLines = 0;
let fileTargetInputId = "";
let audioMuted = false;

const ITEM_ORDER = [
  "gpio", "rs485", "rs232",
  "spi", "i2c", "can", "usb", "audio", "ethernet", "wifi"
];
const ITEM_NAMES = {
  gpio: "(1) GPIO 跑马灯测试",
  rs485: "(2) RS485 双向回环",
  rs232: "(2) RS232 自回环",
  spi: "(3) SPI 设备真实读数",
  i2c: "(4) I2C & 0x3C OLED 点亮",
  can: "(5) CAN/CANFD 分组测试",
  usb: "(9) USB 识别与速率校验",
  audio: "(10) 扬声器音频测试",
  ethernet: "(11) ETH 网口检测",
  wifi: "(12) WiFi 连通测试"
};

async function api(url, opts = {}) {
  const res = await fetch(url, {
    headers: { "Content-Type": "application/json" },
    ...opts,
  });
  const text = await res.text();
  let data = {};
  try {
    data = text ? JSON.parse(text) : {};
  } catch (e) {
    if (!res.ok) throw new Error(`HTTP ${res.status}: ${text.slice(0, 120) || "服务返回非 JSON 内容"}`);
    throw new Error("响应解析失败: " + e.message);
  }
  if (!res.ok && !data.error) throw new Error(`HTTP ${res.status}`);
  return data;
}

function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

// ==================== 初始化与导航 ====================
function setUiDensity(mode) {
  document.body.classList.remove("density-compact", "density-large");
  if (mode === "compact") document.body.classList.add("density-compact");
  else if (mode === "large") document.body.classList.add("density-large");
  try { localStorage.setItem("jft_density", mode); } catch (e) {}
  document.querySelectorAll("#densitySeg .seg-btn").forEach(b => {
    b.classList.toggle("active", b.dataset.density === mode);
  });
}

async function init() {
  updateThemeToggleButton();
  try {
    const savedDensity = localStorage.getItem("jft_density") || "auto";
    setUiDensity(savedDensity);
  } catch (e) {}
  setupNav();
  initLogDrawerResizer();
  onD435ModeChange();
  try {
    const h = await api("/api/health");
    const rb = document.getElementById("rootBadge");
    rb.textContent = h.is_root ? "ROOT 权限已就绪" : "非 ROOT (部分硬件受限)";
    rb.className = "nav-badge " + (h.is_root ? "badge-pass" : "badge-warn");
    if (h.version) {
      document.getElementById("verBadge").textContent = "v" + h.version;
      document.getElementById("footerAppVer").textContent = "v" + h.version;
    }
    if (h.deb_info) updateDebFooter(h.deb_info);
    if (h.branding) applyBrandingToUI(h.branding);
  } catch (e) {
    document.getElementById("healthDot").style.background = "#ef4444";
  }

  try {
    await loadProfileList("");
  } catch (e) {
    console.error("加载型号列表失败:", e);
  }
  await Promise.allSettled([
    refreshSysinfoAndDevices(),
    refreshEnvStatus(true),
    scanSerialPorts(),
    scanSpi(),
    scanCan(),
    refreshStress(),
    refreshUsb(),
    refreshAudio(),
    refreshEthernet(),
    refreshWifi(),
    refreshReports(),
  ]);

  // 立即拉取一次日志与运行状态，并启动后台定时轮询
  pollLogs();
  pollRunnerStatus();
  setInterval(pollLogs, 1000);
  setInterval(pollRunnerStatus, 900);
  setInterval(() => {
    if (activeTab === "usb" && document.getElementById("usbAutoPoll").checked) {
      refreshUsb();
    }
    if (activeTab === "audio") {
      refreshAudioPlaybackOnly();
    }
    if (envTaskRunning || activeTab === "env") {
      refreshEnvStatus(false);
    }
    if (activeTab === "stress" && document.getElementById("jtopAutoPoll")?.checked) {
      refreshStressAndJtop();
    }
    if (activeTab === "dmesg" && document.getElementById("dmesgAutoPoll")?.checked) {
      pollDmesgIncremental();
    }
  }, 1500);
}

function toggleTopCfgMenu(ev) {
  if (ev) ev.stopPropagation();
  const dd = document.getElementById("topCfgDropdown");
  if (!dd) return;
  const open = dd.style.display === "none" || !dd.style.display;
  dd.style.display = open ? "block" : "none";
}

function closeTopCfgMenu() {
  const dd = document.getElementById("topCfgDropdown");
  if (dd) dd.style.display = "none";
}

document.addEventListener("click", (ev) => {
  const wrap = document.getElementById("topCfgMenuWrap");
  const dd = document.getElementById("topCfgDropdown");
  if (dd && wrap && !wrap.contains(ev.target)) {
    dd.style.display = "none";
  }
});

function switchTab(tabName) {
  const el = document.querySelector(`#sidebarNav .nav-item[data-tab="${tabName}"]`);
  if (el) {
    el.click();
    return;
  }
  const targetSec = document.getElementById("tab-" + tabName);
  if (!targetSec) return;
  document.querySelectorAll("#sidebarNav .nav-item").forEach(n => n.classList.remove("active"));
  document.querySelectorAll(".section").forEach(s => s.classList.remove("active"));
  activeTab = tabName;
  targetSec.classList.add("active");
  const logDrawerEl = document.getElementById("logDrawer");
  if (logDrawerEl) {
    logDrawerEl.style.display = (activeTab === "overview" || activeTab === "config") ? "none" : "";
  }
  if (activeTab === "config") renderConfigCenter();
}

function setupNav() {
  document.querySelectorAll("#sidebarNav .nav-item").forEach(el => {
    el.addEventListener("click", () => {
      document.querySelectorAll("#sidebarNav .nav-item").forEach(n => n.classList.remove("active"));
      document.querySelectorAll(".section").forEach(s => s.classList.remove("active"));
      el.classList.add("active");
      activeTab = el.dataset.tab;
      document.getElementById("tab-" + activeTab).classList.add("active");
      const logDrawerEl = document.getElementById("logDrawer");
      if (logDrawerEl) {
        logDrawerEl.style.display = activeTab === "overview" ? "none" : "";
      }
      if (activeTab === "sysinfo") refreshSysinfoAndDevices();
      if (activeTab === "config") renderConfigCenter();
      if (activeTab === "usb") refreshUsb();
      if (activeTab === "ethernet") refreshEthernet();
      if (activeTab === "wifi") refreshWifi();
      if (activeTab === "audio") refreshAudio();
      if (activeTab === "stress") refreshStressAndJtop();
      if (activeTab === "env") refreshEnvStatus(true);
      if (activeTab === "dmesg") reloadDmesgFull();
      if (activeTab === "topology") refreshTopology();
      if (activeTab === "reports") refreshReports();
    });
  });
}

// ==================== 多型号配置管理（默认未配置 -> 选择或导入型号） ====================
function _syncModelSelectorUI() {
  const sel = document.getElementById("profileSelect");
  const badge = document.getElementById("activeModelBadge");
  const hasModel = Boolean(currentProfile);
  if (sel) {
    sel.value = currentProfileId || "";
    sel.classList.toggle("model-selected", hasModel);
  }
  if (badge) {
    if (hasModel) {
      badge.className = "nav-badge badge-pass";
      badge.textContent = "✓ " + (currentProfile.model || currentProfileId);
    } else {
      badge.className = "nav-badge badge-idle";
      badge.textContent = "未配置";
    }
  }
  const isRunning = Boolean(lastRunnerState?.running);
  const bOnce = document.getElementById("btnSuiteOnce");
  const bLoop = document.getElementById("btnSuiteLoop");
  if (bOnce) bOnce.disabled = isRunning || !hasModel;
  if (bLoop) bLoop.disabled = isRunning || !hasModel;
}

async function loadProfileList(selectId = "") {
  const data = await api("/api/profiles");
  allProfiles = data.profiles || [];
  allProfileSeries = data.series_list || [];
  if (cfgFilterSeries !== "ALL" && !allProfileSeries.includes(cfgFilterSeries)) {
    cfgFilterSeries = "ALL";
  }

  // 顶部配置菜单徽标显示当前已保存的配置文件总数
  const navCfgBadge = document.getElementById("nav-badge-config");
  if (navCfgBadge) {
    navCfgBadge.className = "nav-badge badge-idle";
    navCfgBadge.textContent = `${allProfiles.length}份`;
  }
  const topCfgBadge = document.getElementById("topCfgCountBadge");
  if (topCfgBadge) {
    topCfgBadge.textContent = `${allProfiles.length}份`;
  }

  // 顶部下拉框按「系列 · 机型」分组，方便区分同机型的不同硬件版本（如 N210-A1.0 / N210-A1.2）
  const sel = document.getElementById("profileSelect");
  const groups = new Map();
  allProfiles.forEach(p => {
    const key = `${p.series || "自定义系列"} · ${p.product || p.model}`;
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key).push(p);
  });
  let optHtml = `<option value="">-- 请选择测试型号 (未配置) --</option>`;
  groups.forEach((items, label) => {
    optHtml += `<optgroup label="${esc(label)}">` +
      items.map(p => `<option value="${esc(p.id)}">${esc(p.model)}</option>`).join("") +
      `</optgroup>`;
  });
  sel.innerHTML = optHtml;
  sel.onchange = () => loadProfile(sel.value);

  if (selectId && allProfiles.some(p => p.id === selectId)) {
    sel.value = selectId;
    await loadProfile(selectId);
  } else {
    sel.value = "";
    currentProfile = null;
    currentProfileId = "";
    _syncModelSelectorUI();
    renderAllFromProfile();
  }
  renderTopModelPicker();
  renderProfileManagerList();
}

const topPickerExpandedSeries = new Set();
const topPickerExpandedProducts = new Set();

function toggleTopModelPicker(ev) {
  if (ev) ev.stopPropagation();
  const menu = document.getElementById("topModelPickerMenu");
  if (!menu) return;
  const willOpen = menu.style.display === "none" || !menu.style.display;
  if (willOpen) {
    renderTopModelPicker();
    menu.style.display = "block";
  } else {
    menu.style.display = "none";
  }
}

function toggleTopPickerSeries(ev, seriesName) {
  if (ev) ev.stopPropagation();
  if (topPickerExpandedSeries.has(seriesName)) {
    topPickerExpandedSeries.delete(seriesName);
  } else {
    topPickerExpandedSeries.add(seriesName);
  }
  renderTopModelPicker();
}

function toggleTopPickerProduct(ev, prodKey) {
  if (ev) ev.stopPropagation();
  if (topPickerExpandedProducts.has(prodKey)) {
    topPickerExpandedProducts.delete(prodKey);
  } else {
    topPickerExpandedProducts.add(prodKey);
  }
  renderTopModelPicker();
}

async function selectTopModelOption(ev, pid) {
  if (ev) ev.stopPropagation();
  const menu = document.getElementById("topModelPickerMenu");
  if (menu) menu.style.display = "none";
  const sel = document.getElementById("profileSelect");
  if (sel) sel.value = pid || "";
  await loadProfile(pid || "");
  renderTopModelPicker();
  renderProfileManagerList();
}

function renderTopModelPicker() {
  const labelEl = document.getElementById("topModelPickerLabel");
  const menuEl = document.getElementById("topModelPickerMenu");
  if (labelEl) {
    const cur = allProfiles.find(p => p.id === currentProfileId);
    labelEl.textContent = cur ? `${cur.series} / ${cur.model}` : "-- 请选择测试型号 (未配置) --";
  }
  if (!menuEl) return;

  const seriesMap = new Map();
  allProfileSeries.forEach(s => {
    if (!seriesMap.has(s)) seriesMap.set(s, new Map());
  });
  allProfiles.forEach(p => {
    const s = p.series || "自定义系列";
    const prod = p.product || p.model;
    if (!seriesMap.has(s)) seriesMap.set(s, new Map());
    const prodMap = seriesMap.get(s);
    if (!prodMap.has(prod)) prodMap.set(prod, []);
    prodMap.get(prod).push(p);
  });

  const rows = [];
  rows.push(
    `<div onclick="selectTopModelOption(event, '')" style="padding:6px 8px;border-radius:5px;cursor:pointer;font-size:12px;color:${!currentProfileId ? "var(--accent)" : "var(--muted)"};background:${!currentProfileId ? "var(--accent-soft)" : "transparent"};margin-bottom:4px;">-- 请选择测试型号 (未配置) --</div>`
  );

  seriesMap.forEach((prodMap, seriesName) => {
    let total = 0;
    prodMap.forEach(revs => { total += revs.length; });
    const sOpen = topPickerExpandedSeries.has(seriesName);
    rows.push(
      `<div data-skey="${esc(seriesName)}" onclick="toggleTopPickerSeries(event, this.dataset.skey)" style="display:flex;align-items:center;justify-content:space-between;padding:6px 8px;border-radius:5px;cursor:pointer;font-size:12.5px;font-weight:600;color:var(--text);background:var(--panel-alt);border:1px solid var(--border-subtle);margin-top:4px;user-select:none;">` +
      `<span>${sOpen ? "▾ 📂" : "▸ 📁"} ${esc(seriesName)}</span>` +
      `<span style="font-size:11px;color:var(--muted);font-weight:400;">${total}份</span>` +
      `</div>`
    );
    if (sOpen) {
      if (!prodMap.size) {
        rows.push(`<div style="padding:5px 18px;font-size:11.5px;color:var(--muted);">暂无型号配置</div>`);
      } else {
        prodMap.forEach((revs, prodName) => {
          const prodKey = `${seriesName}||${prodName}`;
          const pOpen = topPickerExpandedProducts.has(prodKey);
          rows.push(
            `<div data-pkey="${esc(prodKey)}" onclick="toggleTopPickerProduct(event, this.dataset.pkey)" style="display:flex;align-items:center;justify-content:space-between;padding:5px 8px 5px 18px;border-radius:5px;cursor:pointer;font-size:12px;color:var(--text-secondary);margin-top:2px;user-select:none;">` +
            `<span>${pOpen ? "▾ 📂" : "▸ 📁"} ${esc(prodName)}</span>` +
            `<span style="font-size:11px;color:var(--muted);">${revs.length}</span>` +
            `</div>`
          );
          if (pOpen) {
            revs.forEach(p => {
              const isAct = p.id === currentProfileId;
              rows.push(
                `<div data-pid="${esc(p.id)}" onclick="selectTopModelOption(event, this.dataset.pid)" style="display:flex;align-items:center;justify-content:space-between;padding:5px 10px 5px 34px;border-radius:5px;cursor:pointer;font-size:12px;color:${isAct ? "var(--accent)" : "var(--text)"};background:${isAct ? "var(--accent-soft)" : "transparent"};">` +
                `<span>📄 ${esc(p.model)}</span>` +
                `${isAct ? `<span style="font-size:10.5px;color:var(--accent);">当前</span>` : ""}` +
                `</div>`
              );
            });
          }
        });
      }
    }
  });

  menuEl.innerHTML = rows.join("");
}

document.addEventListener("click", (ev) => {
  const picker = document.getElementById("topModelPicker");
  const menu = document.getElementById("topModelPickerMenu");
  if (menu && picker && !picker.contains(ev.target)) {
    menu.style.display = "none";
  }
});

const cfgExpandedSeries = new Set();
const cfgExpandedProducts = new Set();

function toggleCfgSeriesFold(seriesKey) {
  if (cfgExpandedSeries.has(seriesKey)) {
    cfgExpandedSeries.delete(seriesKey);
  } else {
    cfgExpandedSeries.add(seriesKey);
  }
  renderProfileManagerList();
}

function toggleCfgProductFold(prodKey) {
  if (cfgExpandedProducts.has(prodKey)) {
    cfgExpandedProducts.delete(prodKey);
  } else {
    cfgExpandedProducts.add(prodKey);
  }
  renderProfileManagerList();
}

function setAllCfgFoldersExpanded(expand) {
  cfgExpandedSeries.clear();
  cfgExpandedProducts.clear();
  if (expand) {
    allProfileSeries.forEach(s => cfgExpandedSeries.add(s));
    allProfiles.forEach(p => {
      const s = p.series || "自定义系列";
      const prod = p.product || p.model;
      cfgExpandedSeries.add(s);
      cfgExpandedProducts.add(`${s}||${prod}`);
    });
  }
  renderProfileManagerList();
}

function setCfgSeriesFilter(series) {
  cfgFilterSeries = series || "ALL";
  if (cfgFilterSeries !== "ALL") {
    cfgExpandedSeries.add(cfgFilterSeries);
  }
  renderProfileManagerList();
}

function renderProfileManagerList() {
  const tabsEl = document.getElementById("cfgSeriesTabs");
  const bodyEl = document.getElementById("cfgProfileLibBody");
  const cntBadge = document.getElementById("cfgLibCountBadge");
  if (!bodyEl) return;

  if (cntBadge) cntBadge.textContent = `${allProfiles.length} 份`;

  // 1. 渲染系列快速筛选胶囊 + 全部展开/折叠按钮
  if (tabsEl) {
    const counts = {};
    allProfiles.forEach(p => {
      const s = p.series || "自定义系列";
      counts[s] = (counts[s] || 0) + 1;
    });
    const pills = [
      { key: "ALL", label: `全部 (${allProfiles.length})` },
      ...allProfileSeries.map(s => ({ key: s, label: `${s} (${counts[s] || 0})` })),
    ];
    tabsEl.innerHTML = pills.map(it =>
      `<button type="button" class="cfg-series-pill ${cfgFilterSeries === it.key ? "active" : ""}" data-series="${esc(it.key)}" onclick="setCfgSeriesFilter(this.dataset.series)">${esc(it.label)}</button>`
    ).join("") +
      `<button type="button" class="cfg-series-pill" style="margin-left:auto;" onclick="setAllCfgFoldersExpanded(true)">📂 全部展开</button>` +
      `<button type="button" class="cfg-series-pill" onclick="setAllCfgFoldersExpanded(false)">📁 全部折叠</button>`;
  }

  // 2. 按系列 + 关键字过滤
  const kw = (document.getElementById("cfgSearchInput")?.value || "").trim().toLowerCase();
  const filtered = allProfiles.filter(p => {
    if (cfgFilterSeries !== "ALL" && (p.series || "自定义系列") !== cfgFilterSeries) return false;
    if (!kw) return true;
    const hay = `${p.model} ${p.product} ${p.series} ${p.filename} ${p.rel_path || ""} ${p.description}`.toLowerCase();
    return hay.includes(kw);
  });

  // 3. 构建「系列 -> 型号 -> 版本 JSON」两级目录树（保留空的顶级系列目录如 T系列）
  const seriesMap = new Map();
  const visibleSeries = cfgFilterSeries === "ALL" ? allProfileSeries : [cfgFilterSeries];
  if (!kw) {
    visibleSeries.forEach(s => {
      if (!seriesMap.has(s)) seriesMap.set(s, new Map());
    });
  }
  filtered.forEach(p => {
    const s = p.series || "自定义系列";
    const prod = p.product || p.model;
    if (!seriesMap.has(s)) seriesMap.set(s, new Map());
    const prodMap = seriesMap.get(s);
    if (!prodMap.has(prod)) prodMap.set(prod, []);
    prodMap.get(prod).push(p);
  });

  if (!seriesMap.size) {
    bodyEl.innerHTML = `<div class="text-muted" style="padding:14px;grid-column:1/-1;text-align:center;">未找到匹配的配置文件，可清除搜索条件或点击上方「📥 批量导入 (.json)」/「➕ 新建空白型号」。</div>`;
    return;
  }

  const html = [];
  seriesMap.forEach((prodMap, seriesName) => {
    let seriesCount = 0;
    prodMap.forEach(revs => { seriesCount += revs.length; });
    const seriesOpen = Boolean(kw) || cfgExpandedSeries.has(seriesName);

    const prodCards = [];
    prodMap.forEach((revs, prodName) => {
      const prodKey = `${seriesName}||${prodName}`;
      const prodOpen = Boolean(kw) || cfgExpandedProducts.has(prodKey);
      const revRows = prodOpen ? revs.map(p => {
        const isAct = p.id === currentProfileId;
        const s = p.summary || {};
        const usbChip = s.usb_ports_count > 0
          ? `USB 固定${s.usb_ports_count}口`
          : (s.usb3_expected > 0 ? `USB3×${s.usb3_expected}` : "");
        const chips = [
          `GPIO ${s.gpio_count ?? 0}组`,
          `485 ${s.rs485_count ?? 0}组`,
          s.rs232_count ? `232 ${s.rs232_count}组` : "",
          s.spi_enabled === false ? "SPI 关" : `SPI ${s.spi_device_count || "自扫"}`,
          `CAN ${s.can_count ?? 0}组`,
          usbChip,
        ].filter(Boolean);
        return `
          <div class="cfg-rev-row ${isAct ? "is-active" : ""}">
            <div class="cfg-rev-top">
              <div class="cfg-rev-ident">
                <b style="color:var(--text-strong);font-size:13px;">📄 ${esc(p.model)}</b>
                <span class="mono text-muted" style="font-size:11px;">${esc(p.rel_path || p.filename)}</span>
                ${isAct ? `<span class="nav-badge badge-pass">当前生效</span>` : ""}
              </div>
              <div class="cfg-rev-actions">
                <button class="${isAct ? "btn-success" : "btn-primary"} btn-sm" data-pid="${esc(p.id)}" onclick="selectProfileFromLib(this.dataset.pid, false)" title="将此配置文件设为当前测试型号">${isAct ? "✓ 已选用" : "📌 选用"}</button>
                <button class="btn-sm" data-pid="${esc(p.id)}" onclick="selectProfileFromLib(this.dataset.pid, true)" title="打开下方可视化表单修改参数">✏️ 编辑</button>
                <button class="btn-sm" data-pid="${esc(p.id)}" onclick="openDeriveProfileModal(this.dataset.pid)" title="基于此文件复制生成新配置（如 N210-A1D2-7.2.1）">📋 复制新版</button>
                <button class="btn-sm" data-pid="${esc(p.id)}" onclick="openProfileDiffModal(this.dataset.pid)" title="与其他配置对比 GPIO/COM/CAN/USB 等差异">⚖️ 对比</button>
                <button class="btn-sm" data-pid="${esc(p.id)}" onclick="exportProfileById(this.dataset.pid)" title="导出此配置文件 (.json)">⬇</button>
                <button class="btn-danger btn-sm" data-pid="${esc(p.id)}" onclick="deleteProfileById(this.dataset.pid)" title="删除此配置文件">🗑</button>
              </div>
            </div>
            <div class="cfg-summary-chips">
              ${chips.map(c => `<span class="cfg-chip">${esc(c)}</span>`).join("")}
              ${p.mtime ? `<span class="text-muted" style="font-size:10.5px;margin-left:auto;">${esc(p.mtime)}</span>` : ""}
            </div>
            ${p.description ? `<div class="cfg-rev-desc" title="${esc(p.description)}">${esc(p.description)}</div>` : ""}
          </div>
        `;
      }).join("") : "";

      prodCards.push(`
        <div class="cfg-product-card" style="margin-top:8px;">
          <div class="cfg-product-head" style="cursor:pointer;user-select:none;" data-pkey="${esc(prodKey)}" onclick="toggleCfgProductFold(this.dataset.pkey)">
            <div class="cfg-product-title">
              <span style="display:inline-block;width:16px;color:var(--muted);">${prodOpen ? "▾" : "▸"}</span>
              <span>${prodOpen ? "📂" : "📁"} ${esc(prodName)}</span>
            </div>
            <span class="nav-badge badge-idle">${revs.length} 份版本</span>
          </div>
          ${prodOpen ? `<div>${revRows}</div>` : ""}
        </div>
      `);
    });

    const emptyTip = `<div class="text-muted" style="padding:10px 14px;font-size:12px;">该系列下暂无型号配置，可点击上方「📥 批量导入」或「➕ 新建空白型号」添加。</div>`;
    html.push(`
      <div class="cfg-product-card" style="grid-column:1/-1;">
        <div class="cfg-product-head" style="cursor:pointer;user-select:none;" data-skey="${esc(seriesName)}" onclick="toggleCfgSeriesFold(this.dataset.skey)">
          <div class="cfg-product-title">
            <span style="display:inline-block;width:16px;color:var(--muted);">${seriesOpen ? "▾" : "▸"}</span>
            <span class="cfg-series-tag">${seriesOpen ? "📂" : "📁"} ${esc(seriesName)}</span>
            <span class="text-muted" style="font-size:12px;">${prodMap.size} 个型号</span>
          </div>
          <span class="nav-badge badge-idle">${seriesCount} 份配置</span>
        </div>
        ${seriesOpen ? `<div style="padding:4px 8px 8px;">${prodCards.length ? prodCards.join("") : emptyTip}</div>` : ""}
      </div>
    `);
  });
  bodyEl.innerHTML = html.join("");
}

async function selectProfileFromLib(pid, scrollToEditor = false) {
  if (!pid) return;
  await loadProfile(pid);
  renderProfileManagerList();
  if (scrollToEditor) {
    const ed = document.getElementById("cfgEditorBody");
    if (ed) ed.scrollIntoView({ behavior: "smooth", block: "start" });
  }
}

async function exportProfileById(pid) {
  if (!pid) return;
  try {
    const prof = (currentProfile && currentProfileId === pid)
      ? JSON.parse(JSON.stringify(currentProfile))
      : await api("/api/profiles/" + encodeURIComponent(pid));
    delete prof._id;
    const blob = new Blob([formatCompactProfileJson(prof)], { type: "application/json;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `${prof.model || pid}.json`;
    a.click();
    setTimeout(() => URL.revokeObjectURL(url), 3000);
  } catch (e) {
    alert("导出配置文件失败: " + e.message);
  }
}

async function deleteProfileById(pid) {
  if (!pid) return;
  const info = allProfiles.find(p => p.id === pid);
  const label = info ? `${info.model} (${info.filename})` : `${pid}.json`;
  if (!confirm(`确定要永久删除配置文件 [${label}] 吗？`)) return;
  try {
    const res = await api("/api/profiles/delete", {
      method: "POST",
      body: JSON.stringify({ id: pid }),
    });
    if (res.ok) {
      const nextSel = (currentProfileId === pid) ? "" : currentProfileId;
      await loadProfileList(nextSel);
      alert(`✅ 已删除配置文件 [${label}]`);
    } else {
      alert("删除失败: " + (res.error || "未找到该配置文件"));
    }
  } catch (e) {
    alert("删除失败: " + e.message);
  }
}

function _extractPureProductJS(fullName) {
  const full = String(fullName || "").trim();
  if (!full) return "";
  const m = full.match(/^(AGX-Thor|AGX-Orin|AGX-Xavier|Orin-NX|Orin-Nano|Xavier-NX|Jetson-Nano|Jetson-TX2)(?:-|$)/i);
  if (m) return m[1];
  return full.includes("-") ? full.split("-")[0].trim() : full;
}

function onDeriveModelNameInput() {
  const full = (document.getElementById("deriveNewModel")?.value || "").trim();
  const prodEl = document.getElementById("deriveProduct");
  if (prodEl && full) {
    prodEl.value = _extractPureProductJS(full);
  }
}

function openDeriveProfileModal(baseId = "") {
  const chosenId = baseId || currentProfileId || (allProfiles[0] ? allProfiles[0].id : "");
  if (!chosenId) return alert("暂无可复制的基准配置文件，请先导入或新建一个配置文件！");
  const base = allProfiles.find(p => p.id === chosenId) || { id: chosenId, model: chosenId, series: "N系列", product: _extractPureProductJS(chosenId), description: "" };
  const suggestedName = `${base.model}-New`;

  _setModalWide(false);
  document.getElementById("modalTitle").textContent = `📋 复制生成新配置（基准：${base.model}）`;
  document.getElementById("modalBody").innerHTML = `
    <div style="display:flex;flex-direction:column;gap:10px;">
      <div class="text-muted" style="font-size:12px;">
        将完整复制 <b style="color:var(--text-strong)">${esc(base.model)}</b>（${esc(base.filename || base.id + ".json")}）的全部 GPIO / COM / SPI / I2C / CAN / USB / ETH 配置，生成一份新的独立配置文件并立即打开编辑。
      </div>
      <input type="hidden" id="deriveBaseId" value="${esc(base.id)}" />
      <label>新配置文件名称（如 N210-A1D2-7.2.1）:<br>
        <input type="text" id="deriveNewModel" value="${esc(suggestedName)}" placeholder="如 N210-A1D2-7.2.1" style="width:100%;margin-top:4px;" oninput="onDeriveModelNameInput()">
      </label>
      <div class="row">
        <label style="flex:1;">产品系列:<br><input type="text" id="deriveSeries" value="${esc(base.series || "")}" placeholder="如 N系列" style="width:100%;margin-top:4px;"></label>
        <label style="flex:1;">主型号分类（自动取纯型号，不含后缀）:<br><input type="text" id="deriveProduct" value="${esc(base.product || _extractPureProductJS(base.model))}" placeholder="如 N210" style="width:100%;margin-top:4px;"></label>
      </div>
      <label>备注说明（可选）:<br>
        <input type="text" id="deriveDesc" value="" placeholder="例如：JT 7.2.1 版本，较上一版调整了第3组GPIO" style="width:100%;margin-top:4px;">
      </label>
      <label style="font-size:12px;color:var(--text-secondary);">
        <input type="checkbox" id="deriveOverwrite"> 若同名配置文件已存在则覆盖
      </label>
      <div class="row" style="justify-content:flex-end;margin-top:6px;">
        <button class="btn-sm" onclick="closeModal()">取消</button>
        <button class="btn-success btn-sm" onclick="submitDeriveProfile()">✔ 生成新配置文件并打开编辑</button>
      </div>
    </div>
  `;
  document.getElementById("modalBackdrop").classList.add("open");
}

async function submitDeriveProfile() {
  const baseId = document.getElementById("deriveBaseId")?.value || "";
  const newModel = (document.getElementById("deriveNewModel")?.value || "").trim();
  const series = (document.getElementById("deriveSeries")?.value || "").trim();
  const product = (document.getElementById("deriveProduct")?.value || "").trim();
  const desc = (document.getElementById("deriveDesc")?.value || "").trim();
  const overwrite = Boolean(document.getElementById("deriveOverwrite")?.checked);

  if (!newModel) return alert("请填写新配置文件名称（如 N210-A1D2-7.2.1）");
  try {
    const res = await api("/api/profiles/derive", {
      method: "POST",
      body: JSON.stringify({
        base_id: baseId,
        model: newModel,
        series,
        product,
        description: desc,
        overwrite,
      }),
    });
    if (!res.ok) return alert("复制生成失败: " + (res.error || "未知错误"));
    closeModal();
    await loadProfileList(res.profile._id);
    alert(`✅ 已复制生成新配置文件 [${res.profile.model}] (${res.profile._id}.json)，归类在 [${res.profile.product}] 下，现在可直接修改差异项并保存！`);
    const ed = document.getElementById("cfgEditorBody");
    if (ed) ed.scrollIntoView({ behavior: "smooth", block: "start" });
  } catch (e) {
    alert("复制生成失败: " + e.message);
  }
}

function openProfileDiffModal(idA = "", idB = "") {
  if (allProfiles.length < 2) return alert("当前配置文件少于 2 份，无法进行差异对比！");
  const firstId = idA || currentProfileId || allProfiles[0].id;
  let secondId = idB;
  if (!secondId || secondId === firstId) {
    const curItem = allProfiles.find(p => p.id === firstId);
    // 优先匹配同机型的另一个硬件版本（如 N210-A1.0 对比 N210-A1.2），找不到则选另一份
    const sibling = curItem && allProfiles.find(p => p.id !== firstId && p.product === curItem.product);
    const other = sibling || allProfiles.find(p => p.id !== firstId);
    secondId = other ? other.id : firstId;
  }

  const optsHtml = (selected) => allProfiles.map(p =>
    `<option value="${esc(p.id)}" ${p.id === selected ? "selected" : ""}>[${esc(p.series)}] ${esc(p.model)} (${esc(p.filename)})</option>`
  ).join("");

  _setModalWide(true);
  document.getElementById("modalTitle").textContent = "⚖️ 配置文件硬件差异对比";
  document.getElementById("modalBody").innerHTML = `
    <div class="row" style="margin-bottom:10px;">
      <label style="flex:1;">版本 A（基准）:<br>
        <select id="diffSelectA" style="width:100%;margin-top:4px;" onchange="runProfileDiffNow()">${optsHtml(firstId)}</select>
      </label>
      <label style="flex:1;">版本 B（对比）:<br>
        <select id="diffSelectB" style="width:100%;margin-top:4px;" onchange="runProfileDiffNow()">${optsHtml(secondId)}</select>
      </label>
      <button class="btn-primary btn-sm" style="align-self:flex-end;" onclick="runProfileDiffNow()">🔄 立即对比</button>
    </div>
    <div id="diffResultBox" class="text-muted">正在对比中...</div>
  `;
  document.getElementById("modalBackdrop").classList.add("open");
  runProfileDiffNow();
}

async function runProfileDiffNow() {
  const idA = document.getElementById("diffSelectA")?.value || "";
  const idB = document.getElementById("diffSelectB")?.value || "";
  const box = document.getElementById("diffResultBox");
  if (!box) return;
  if (!idA || !idB) return;
  if (idA === idB) {
    box.innerHTML = `<div class="cfg-diff-same-bar">请选择两份不同的配置文件进行对比。</div>`;
    return;
  }
  box.innerHTML = `<div class="text-muted">正在读取并比对硬件配置...</div>`;
  try {
    const res = await api("/api/profiles/diff", {
      method: "POST",
      body: JSON.stringify({ id_a: idA, id_b: idB }),
    });
    if (!res.ok) {
      box.innerHTML = `<div class="text-fail">对比失败: ${esc(res.error || "未知错误")}</div>`;
      return;
    }
    const ma = res.model_a?.model || idA;
    const mb = res.model_b?.model || idB;
    const sameMods = res.same_modules || [];
    const sameHtml = sameMods.length
      ? `<div class="cfg-diff-same-bar"><b style="color:var(--green);">✓ 完全一致的模块：</b>${sameMods.map(m => `<span class="nav-badge badge-pass">${esc(m)}</span>`).join("")}</div>`
      : "";

    if (res.identical) {
      box.innerHTML = `${sameHtml}<div class="card" style="text-align:center;color:var(--green);border-color:var(--green-bd);">🎉 <b>${esc(ma)}</b> 与 <b>${esc(mb)}</b> 的全部硬件测试配置完全一致，无差异！</div>`;
      return;
    }

    const rowsHtml = (res.diffs || []).map(d => `
      <tr>
        <td><b>${esc(d.module)}</b></td>
        <td>${esc(d.field)}</td>
        <td class="mono diff-val-a">${esc(d.val_a)}</td>
        <td class="mono diff-val-b">${esc(d.val_b)}</td>
      </tr>
    `).join("");

    box.innerHTML = `
      ${sameHtml}
      <div style="margin-bottom:6px;font-size:12.5px;color:var(--amber);">共发现 <b>${res.diff_count}</b> 处硬件配置差异：</div>
      <div style="overflow-x:auto;max-height:420px;overflow-y:auto;">
        <table class="cfg-diff-table">
          <thead>
            <tr>
              <th style="width:92px;">模块</th>
              <th style="width:140px;">配置项</th>
              <th>${esc(ma)} (A)</th>
              <th>${esc(mb)} (B)</th>
            </tr>
          </thead>
          <tbody>${rowsHtml}</tbody>
        </table>
      </div>
    `;
  } catch (e) {
    box.innerHTML = `<div class="text-fail">对比失败: ${esc(e.message)}</div>`;
  }
}

async function loadProfile(pid) {
  if (!pid) {
    currentProfile = null;
    currentProfileId = "";
    _syncModelSelectorUI();
    document.getElementById("profileDescText").textContent = "当前未选择型号，请在顶部选择主板型号或点击「📥 导入配置」载入配置文件。";
    document.querySelectorAll("#sidebarNav .nav-badge").forEach(el => {
      if (el.id !== "nav-badge-env" && el.id !== "nav-badge-config" && el.id !== "nav-badge-stress" && el.id !== "nav-badge-dmesg") {
        el.dataset.tested = "0";
        el.className = "nav-badge badge-idle";
        el.textContent = "-";
      }
    });
    renderAllFromProfile();
    renderProfileManagerList();
    return;
  }
  try {
    currentProfile = await api("/api/profiles/" + encodeURIComponent(pid));
    currentProfileId = currentProfile._id || pid;
    _syncModelSelectorUI();
    document.getElementById("profileDescText").textContent = `[${currentProfile.model}] ${currentProfile.description || ""}`;
    document.querySelectorAll("#sidebarNav .nav-badge").forEach(el => { el.dataset.tested = "0"; });
    renderAllFromProfile();
    renderProfileManagerList();
  } catch (e) {
    console.error("加载型号失败:", e);
    alert("加载型号配置失败: " + e.message);
  }
}

let availableSpiDevices = [];
let runnerLiveModel = "";

function renderAllFromProfile() {
  const hasModel = Boolean(currentProfile);
  document.getElementById("noModelBanner").style.display = hasModel ? "none" : "block";
  document.getElementById("profileSummaryCard").style.display = hasModel ? "block" : "none";
  renderConfigCenter();

  if (!hasModel) {
    renderOverviewTable(lastRunnerState, true);
    renderParallelStreams(lastRunnerState, lastStreamsMap);
    document.getElementById("gpioTableBody").innerHTML = `<tr><td colspan="7" class="text-muted">请先在顶部选择测试型号，或在「型号配置中心」导入配置文件</td></tr>`;
    document.getElementById("gpioLedGrid").innerHTML = `<div class="text-muted">未选择型号</div>`;
    document.getElementById("rs485TableBody").innerHTML = `<tr><td colspan="7" class="text-muted">未选择型号</td></tr>`;
    document.getElementById("rs232TableBody").innerHTML = `<tr><td colspan="5" class="text-muted">未选择型号</td></tr>`;
    document.getElementById("canGroupsBody").innerHTML = `<tr><td colspan="5" class="text-muted">未选择型号</td></tr>`;
    document.getElementById("canProfilesBody").innerHTML = `<tr><td colspan="6" class="text-muted">未选择型号</td></tr>`;
    document.getElementById("spiModelBadge").textContent = "未选择型号";
    document.getElementById("i2cModelBadge").textContent = "未选择型号";
    const usbFixedEl = document.getElementById("usbFixedPortsBody");
    if (usbFixedEl) usbFixedEl.innerHTML = `<tr><td colspan="7" class="text-muted">请先在顶部选择测试型号，或先导入配置文件</td></tr>`;
    return;
  }

  const safeCall = (fn) => { try { fn(); } catch (e) { console.error(e); } };
  safeCall(renderProfileHardwareSummary);
  safeCall(syncOverviewAgingInputsFromProfile);
  safeCall(() => renderOverviewTable(lastRunnerState, true));
  safeCall(() => renderParallelStreams(lastRunnerState, lastStreamsMap));
  safeCall(renderGpioSection);
  safeCall(renderSerialSection);
  safeCall(renderSpiSection);
  safeCall(renderI2cConfig);
  safeCall(renderCanSection);
  safeCall(renderUsbConfig);
  safeCall(renderEthConfig);
  safeCall(renderWifiConfig);
  safeCall(updateSidebarProfileHints);
  if (currentProfile.stress) {
    const cs = document.getElementById("customStressPath");
    const gs = document.getElementById("gmslScriptPath");
    if (cs) cs.value = currentProfile.stress.custom_script || "";
    if (gs) gs.value = currentProfile.stress.gmsl_script || "";
  }
  if (currentProfile.audio) {
    const af = document.getElementById("audioFilePath");
    if (af) af.value = currentProfile.audio.audio_file || "";
  }
}

function renderProfileHardwareSummary() {
  if (!currentProfile) return;
  const p = currentProfile;
  document.getElementById("profileSummaryTitle").textContent = `当前型号 [${p.model}] 硬件配置速览（切换顶部型号即时联动）`;

  const gpioList = p.gpio?.groups || [];
  const gpioEn = gpioList.filter(g => g.enabled !== false).length;
  const gpioModeTxt = p.gpio?.mode === "number" ? "形式2-内核编号" : "形式1-引脚名";

  const rs485List = (p.serial?.rs485_groups || []).filter(g => g.enabled !== false);
  const rs232List = (p.serial?.rs232_groups || []).filter(g => g.enabled !== false);
  const rs485Desc = rs485List.length
    ? rs485List.map(g => `${(g.port_a||"").replace("/dev/","")}↔${(g.port_b||"").replace("/dev/","")}`).join(", ")
    : "未启用";

  const spiOn = p.spi?.enabled !== false;
  const spiDevs = (p.spi?.devices || []).map(d => d.replace("/dev/", "")).join(", ");
  const spiDesc = !spiOn ? "未配备 / 默认关闭" : (spiDevs || (p.spi?.auto_scan ? "自动扫描全部 spidev" : "无"));

  const oledBusTxt = (p.i2c?.oled_buses || []).length ? `i2c-${p.i2c.oled_buses.join(",")}` : "全总线自动扫描";
  const gmslTxt = p.i2c?.check_gmsl ? `GMSL i2c-${(p.i2c.gmsl_buses || []).join(",")}` : "无GMSL校验";

  const canGrps = (p.can?.groups || []).filter(g => g.enabled !== false);
  const canDesc = canGrps.length ? canGrps.map(g => `${g.tx}↔${g.rx}`).join(", ") : "未启用";

  const usbPortsActive = (p.usb?.ports || []).filter(x => x.enabled !== false && x.path);
  let usbExp = "实时监控(不限数量)";
  if (usbPortsActive.length) {
    usbExp = `固定 ${usbPortsActive.length} 个物理口逐口校验`;
  } else if ((p.usb?.expected_usb3_count || 0) > 0 || (p.usb?.expected_usb2_count || 0) > 0) {
    const parts = [];
    if ((p.usb?.expected_usb3_count || 0) > 0) parts.push(`USB3+ ×${p.usb.expected_usb3_count}`);
    if ((p.usb?.expected_usb2_count || 0) > 0) parts.push(`USB2/键鼠 ×${p.usb.expected_usb2_count}`);
    usbExp = `数量校验: ${parts.join(" / ")}`;
  }
  const per = p.peripherals || {};
  const perDesc = [per.expect_wifi ? "WiFi" : "", per.expect_nvme ? "NVMe" : "", per.expect_5g ? `5G(${per.modem_5g_keyword||""})` : ""].filter(Boolean).join(" / ") || "基础检测";

  const cards = [
    ["(1) GPIO DI/DO", `${gpioEn}/${gpioList.length} 组 · ${gpioModeTxt}`],
    ["(2) RS485 差分", `${rs485List.length} 组 · ${rs485Desc}`],
    ["(2) RS232 自回环", `${rs232List.length} 组启用 (共 ${(p.serial?.rs232_groups || []).length} 组配置)`],
    ["(3) SPI 设备", spiDesc],
    ["(4) I2C OLED/GMSL", `${p.i2c?.oled_addr || "0x3C"} (${oledBusTxt}) · ${gmslTxt}`],
    ["(5) CAN / CANFD", `${canGrps.length} 组 · ${canDesc}`],
    ["(9) USB 校验标准", usbExp],
    ["(8) 期望外设", perDesc],
  ];
  document.getElementById("profileHardwareSummary").innerHTML = cards.map(([k, v]) => `
    <div class="kpi"><div class="kpi-label">${esc(k)}</div><div class="kpi-val" style="font-size:12.5px">${esc(v)}</div></div>
  `).join("");
}

function updateSidebarProfileHints() {
  if (!currentProfile) return;
  const setHint = (id, text, cls = "badge-idle") => {
    const el = document.getElementById(id);
    if (!el) return;
    if (el.dataset.tested === "1") return;
    el.className = "nav-badge " + cls;
    el.textContent = text;
  };
  const gCnt = (currentProfile.gpio?.groups || []).length;
  const r485Cnt = (currentProfile.serial?.rs485_groups || []).length;
  const spiOn = currentProfile.spi?.enabled !== false;
  const spiCnt = (currentProfile.spi?.devices || []).length;
  const canCnt = (currentProfile.can?.groups || []).length;
  const usbPortsCnt = (currentProfile.usb?.ports || []).filter(x => x.enabled !== false && x.path).length;
  const usbExp = currentProfile.usb?.expected_usb3_count || 0;

  setHint("nav-badge-gpio", `${gCnt}组`);
  setHint("nav-badge-rs485", `${r485Cnt}组`);
  setHint("nav-badge-spi", spiOn ? (spiCnt ? `${spiCnt}口` : "自扫") : "无", spiOn ? "badge-idle" : "badge-idle");
  setHint("nav-badge-can", `${canCnt}组`);
  setHint("nav-badge-usb", usbPortsCnt > 0 ? `固定${usbPortsCnt}口` : (usbExp > 0 ? `×${usbExp}` : "实时"));
}

async function saveCurrentProfile() {
  if (!currentProfile) return alert("请先在顶部选择测试型号，或先导入/新建型号配置！");
  try {
    syncOverviewAgingCfg();
    const res = await api("/api/profiles/save", {
      method: "POST",
      body: JSON.stringify({ id: currentProfileId, profile: currentProfile }),
    });
    if (res.ok) {
      await loadProfileList(res.profile?._id || currentProfileId);
      alert(`✅ 配置 [${currentProfile.model}] 已永久保存！`);
    } else alert("保存失败: " + (res.error || "未知错误"));
  } catch (e) {
    alert("保存失败: " + e.message);
  }
}

async function saveAsNewProfile() {
  if (!currentProfile) return alert("请先在顶部选择测试型号，再另存为新机型！");
  const newName = prompt("请输入新机型名称（如 N300-A1）：", currentProfile.model + "-Copy");
  if (!newName || !newName.trim()) return;
  const copy = JSON.parse(JSON.stringify(currentProfile));
  copy.model = newName.trim();
  const desc = prompt("请输入该机型说明（可选）：", copy.description || "");
  if (desc !== null) copy.description = desc;
  try {
    const res = await api("/api/profiles/save", {
      method: "POST",
      body: JSON.stringify({ id: newName.trim(), profile: copy }),
    });
    if (res.ok) {
      await loadProfileList(res.profile._id);
      alert(`✅ 已新建机型配置 [${newName.trim()}]！`);
    } else {
      alert("另存失败: " + (res.error || "未知错误"));
    }
  } catch (e) {
    alert("另存失败: " + e.message);
  }
}

async function deleteCurrentProfile() {
  if (!currentProfile || !currentProfileId) return alert("请先选择要删除的型号配置！");
  if (!confirm(`确定要永久删除型号配置 [${currentProfile.model}] (${currentProfileId}.json) 吗？`)) return;
  try {
    const res = await api("/api/profiles/delete", {
      method: "POST",
      body: JSON.stringify({ id: currentProfileId }),
    });
    if (res.ok) {
      const oldName = currentProfile.model;
      await loadProfileList("");
      alert(`✅ 已删除型号配置 [${oldName}]`);
    } else {
      alert("删除失败: " + (res.error || "未找到该配置文件"));
    }
  } catch (e) {
    alert("删除失败: " + e.message);
  }
}

function formatCompactProfileJson(data, indent = 2) {
  const isScalar = (v) => v === null || typeof v !== "object";
  const isFlatObj = (v) => v && typeof v === "object" && !Array.isArray(v) && Object.values(v).every(isScalar);
  const isScalarArr = (v) => Array.isArray(v) && v.every(isScalar);

  function dump(obj, level) {
    const pad = " ".repeat(indent * level);
    const childPad = " ".repeat(indent * (level + 1));
    if (Array.isArray(obj)) {
      if (!obj.length) return "[]";
      if (isScalarArr(obj)) {
        const single = JSON.stringify(obj);
        if (single.length <= 110) return single;
      }
      const lines = ["["];
      obj.forEach((item, idx) => {
        const comma = idx < obj.length - 1 ? "," : "";
        const txt = isFlatObj(item) ? JSON.stringify(item) : dump(item, level + 1);
        lines.push(`${childPad}${txt}${comma}`);
      });
      lines.push(`${pad}]`);
      return lines.join("\n");
    }
    if (obj && typeof obj === "object") {
      const entries = Object.entries(obj);
      if (!entries.length) return "{}";
      if (level >= 2 && isFlatObj(obj)) return JSON.stringify(obj);
      const lines = ["{"];
      entries.forEach(([k, v], idx) => {
        const comma = idx < entries.length - 1 ? "," : "";
        lines.push(`${childPad}${JSON.stringify(k)}: ${dump(v, level + 1)}${comma}`);
      });
      lines.push(`${pad}}`);
      return lines.join("\n");
    }
    return JSON.stringify(obj);
  }
  return dump(data, 0) + "\n";
}

function exportProfileJson() {
  if (!currentProfile) return alert("请先在顶部选择测试型号，再导出配置 JSON！");
  const copy = JSON.parse(JSON.stringify(currentProfile));
  delete copy._id;
  const blob = new Blob([formatCompactProfileJson(copy)], { type: "application/json;charset=utf-8" });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = `${currentProfile.model || "profile"}.json`;
  a.click();
  setTimeout(() => URL.revokeObjectURL(url), 3000);
}

// ==================== 全局执行引擎 & 总览（支持多接口真并行老化 + 实时分窗流） ====================
const STANDARD_AGING_ITEMS = ["gpio", "rs485", "spi", "i2c", "can", "audio", "ethernet"];
let overviewComMode = "rs485";
let pendingSuiteItems = [...STANDARD_AGING_ITEMS];
let expandedStreamKey = "";
let lastRunnerState = null;
let lastStreamsMap = {};

function _getDefaultSuiteItems() {
  if (currentProfile && Array.isArray(currentProfile.suite_items) && currentProfile.suite_items.length) {
    return currentProfile.suite_items;
  }
  return pendingSuiteItems.length ? pendingSuiteItems : STANDARD_AGING_ITEMS.map(k => (k === "rs485" ? overviewComMode : k));
}

function syncOverviewAgingInputsFromProfile() {
  if (!currentProfile) return;
  const eth = currentProfile.ethernet || {};
  const audio = currentProfile.audio || {};
  const elMode = document.getElementById("ovEthMode");
  const elIp = document.getElementById("ovEthServerIp");
  const elPort = document.getElementById("ovEthPort");
  const elDur = document.getElementById("ovEthDur");
  const elAudio = document.getElementById("ovAudioFile");
  if (elMode) elMode.value = (eth.aging_mode || "tcp").toLowerCase();
  if (elIp) elIp.value = eth.iperf_server_ip || "";
  if (elPort) elPort.value = eth.iperf_port || 5201;
  if (elDur) elDur.value = eth.iperf_duration_s || 5;
  if (elAudio) elAudio.value = audio.audio_file || "";

  // 根据配置推断当前默认 COM 口模式（默认 RS485，若仅勾选 rs232 则切到 RS232）
  const sItems = currentProfile.suite_items || [];
  if (sItems.includes("rs232") && !sItems.includes("rs485")) {
    overviewComMode = "rs232";
  } else {
    overviewComMode = "rs485";
  }
  document.querySelectorAll("#ovComModeSeg .seg-btn").forEach(b => {
    b.classList.toggle("active", b.dataset.com === overviewComMode);
  });
}

function syncOverviewAgingCfg() {
  const modeVal = document.getElementById("ovEthMode")?.value || "tcp";
  const ipVal = (document.getElementById("ovEthServerIp")?.value || "").trim();
  const portVal = Number(document.getElementById("ovEthPort")?.value || 5201);
  const durVal = Number(document.getElementById("ovEthDur")?.value || 5);
  const af = (document.getElementById("ovAudioFile")?.value || "").trim();

  // 同步回 (11) ETH 与 (10) 扬声器页面输入框，保证多页参数一致
  const ethIpEl = document.getElementById("iperfServerIp");
  const ethPortEl = document.getElementById("iperfPort");
  const ethDurEl = document.getElementById("iperfDur");
  if (ethIpEl && ipVal) ethIpEl.value = ipVal;
  if (ethPortEl) ethPortEl.value = portVal;
  if (ethDurEl) ethDurEl.value = durVal;
  const tabAudioEl = document.getElementById("audioFilePath");
  if (tabAudioEl) tabAudioEl.value = af;

  if (!currentProfile) return;
  currentProfile.ethernet = currentProfile.ethernet || {};
  currentProfile.ethernet.aging_mode = modeVal;
  currentProfile.ethernet.iperf_server_ip = ipVal;
  currentProfile.ethernet.iperf_port = portVal;
  currentProfile.ethernet.iperf_duration_s = durVal;
  currentProfile.audio = currentProfile.audio || {};
  currentProfile.audio.audio_file = af;
}

function setOverviewComMode(mode) {
  overviewComMode = (mode === "rs232") ? "rs232" : "rs485";
  document.querySelectorAll("#ovComModeSeg .seg-btn").forEach(b => {
    b.classList.toggle("active", b.dataset.com === overviewComMode);
  });
  const chk485 = document.querySelector('.suite-chk[value="rs485"]');
  const chk232 = document.querySelector('.suite-chk[value="rs232"]');
  if (chk485) chk485.checked = (overviewComMode === "rs485");
  if (chk232) chk232.checked = (overviewComMode === "rs232");
  syncSuiteItems();
  renderParallelStreams(lastRunnerState, lastStreamsMap);
}

function selectStandardAgingPreset() {
  const preset = new Set(["gpio", overviewComMode, "spi", "i2c", "can", "audio", "ethernet"]);
  document.querySelectorAll(".suite-chk").forEach(c => {
    c.checked = preset.has(c.value);
  });
  syncSuiteItems();
  renderParallelStreams(lastRunnerState, lastStreamsMap);
}

function setStreamGridCols(cols) {
  const grid = document.getElementById("parallelStreamsGrid");
  if (grid) {
    grid.classList.remove("cols-2", "cols-3");
    if (cols === "2") grid.classList.add("cols-2");
    if (cols === "3") grid.classList.add("cols-3");
  }
  document.querySelectorAll("#streamColsSeg .seg-btn").forEach(b => {
    b.classList.toggle("active", b.dataset.cols === cols);
  });
}

function toggleExpandStream(key) {
  expandedStreamKey = (expandedStreamKey === key) ? "" : key;
  renderParallelStreams(lastRunnerState, lastStreamsMap);
}

async function clearSingleStream(key) {
  try {
    await api("/api/logs/clear_channel", { method: "POST", body: JSON.stringify({ channel: key }) });
    lastStreamsMap[key] = [];
    renderParallelStreams(lastRunnerState, lastStreamsMap);
  } catch (e) {
    alert("清空分窗失败: " + e.message);
  }
}

async function clearAllStreamWindows() {
  try {
    await api("/api/logs/clear_channel", { method: "POST", body: JSON.stringify({ channel: "" }) });
    lastStreamsMap = {};
    renderParallelStreams(lastRunnerState, lastStreamsMap);
  } catch (e) {
    alert("清空分窗失败: " + e.message);
  }
}

function renderParallelStreams(runnerState = null, streamsMap = null) {
  const grid = document.getElementById("parallelStreamsGrid");
  if (!grid) return;
  const st = runnerState || lastRunnerState;
  const smap = streamsMap || lastStreamsMap || {};
  const stats = st?.stats || {};
  const activeSet = new Set(st?.active_items || []);

  // 决定要显示的接口分窗列表：正在运行时显示参与的接口，待机时显示当前勾选的接口
  let keys = [];
  if (st?.running && (st.selected_items || []).length) {
    keys = st.selected_items;
  } else {
    const checked = Array.from(document.querySelectorAll(".suite-chk:checked")).map(c => c.value);
    keys = checked.length ? checked : _getDefaultSuiteItems();
  }

  if (!keys.length) {
    grid.innerHTML = `<div class="text-muted" style="padding:10px;">未勾选任何测试接口，请在上方勾选参与测试的接口。</div>`;
    return;
  }

  const autoScroll = document.getElementById("streamAutoScroll")?.checked !== false;

  // 若分窗结构集合变化则重建 DOM，否则仅增量更新每个窗口内容以保持滚动位置与丝滑体验
  const sig = keys.join(",") + "|" + expandedStreamKey;
  if (grid.dataset.sig !== sig) {
    grid.dataset.sig = sig;
    grid.innerHTML = keys.map(key => `
      <div class="stream-card ${expandedStreamKey === key ? "is-expanded" : ""}" id="scard-${key}">
        <div class="stream-head">
          <div class="stream-title">
            <span class="stream-dot"></span>
            <span>${esc(ITEM_NAMES[key] || key)}</span>
          </div>
          <div class="row" style="gap:5px;">
            <span class="mono" style="font-size:11px" id="sstat-${key}">0/0</span>
            <button class="btn-ghost btn-sm" style="padding:1px 6px;font-size:10.5px" onclick="clearSingleStream('${key}')">清空</button>
            <button class="btn-ghost btn-sm" style="padding:1px 6px;font-size:10.5px" onclick="toggleExpandStream('${key}')">${expandedStreamKey === key ? "还原" : "放大"}</button>
          </div>
        </div>
        <div class="stream-body" id="sbody-${key}"></div>
        <div class="stream-foot mono" id="sfoot-${key}">待机 - 等待启动数据流</div>
      </div>
    `).join("");
  }

  for (const key of keys) {
    const card = document.getElementById("scard-" + key);
    const statEl = document.getElementById("sstat-" + key);
    const bodyEl = document.getElementById("sbody-" + key);
    const footEl = document.getElementById("sfoot-" + key);
    if (!card || !bodyEl) continue;

    const itemSt = stats[key];
    const isRun = Boolean(st?.running && (activeSet.has(key) || itemSt?.running));
    card.classList.toggle("is-running", isRun);
    card.classList.toggle("is-pass", !isRun && itemSt?.last_passed === true);
    card.classList.toggle("is-fail", !isRun && itemSt?.last_passed === false);

    if (statEl) {
      const p = itemSt?.pass || 0;
      const f = itemSt?.fail || 0;
      const r = itemSt?.rounds || 0;
      statEl.innerHTML = `<span class="text-pass">${p}通</span>/<span class="text-fail">${f}败</span> · R${r}`;
    }
    if (footEl) {
      footEl.textContent = isRun
        ? `⚡ 并行运行中 | ${itemSt?.last_detail || "正在收发实时数据流..."}`
        : (itemSt?.last_detail ? `[${(itemSt.last_ts || "").slice(11, 19)}] ${itemSt.last_detail}` : "待机 - 等待启动数据流");
    }

    const lines = smap[key] || [];
    const lastSeq = lines.length ? lines[lines.length - 1].seq : 0;
    const prevKey = `${lines.length}:${lastSeq}`;
    if (bodyEl.dataset.rev !== prevKey) {
      bodyEl.dataset.rev = prevKey;
      if (!lines.length) {
        bodyEl.innerHTML = `<div class="text-muted">暂无 [${esc(ITEM_NAMES[key] || key)}] 实时数据流...</div>`;
      } else {
        bodyEl.innerHTML = lines.map(item =>
          `<div class="stream-line log-${esc(item.level || 'INFO')}">[${esc((item.ts || "").slice(11, 23))}] ${esc(item.message)}</div>`
        ).join("");
        if (autoScroll) bodyEl.scrollTop = bodyEl.scrollHeight;
      }
    }
  }
}

function renderOverviewTable(runnerState = null, syncChecks = false) {
  const tbody = document.getElementById("overviewTableBody");
  if (!tbody) return;
  const enabledSet = new Set(_getDefaultSuiteItems());
  const stats = runnerState?.stats || {};
  const activeSet = new Set(runnerState?.active_items || []);

  // 首次加载时一次性构建 10 行固定 DOM，后续 900ms 轮询仅增量更新单元格，防止勾选弹回与按钮点击丢失
  if (tbody.dataset.built !== "1") {
    tbody.dataset.built = "1";
    tbody.innerHTML = ITEM_ORDER.map(key => `
      <tr id="ov-row-${key}">
        <td><input type="checkbox" class="suite-chk" id="ov-chk-${key}" value="${key}" ${enabledSet.has(key) ? "checked" : ""} onchange="syncSuiteItems();renderParallelStreams()"></td>
        <td><b>${esc(ITEM_NAMES[key])}</b></td>
        <td id="ov-badge-${key}"><span class="nav-badge badge-idle">未测</span></td>
        <td id="ov-cnt-${key}">0 / 0</td>
        <td class="mono" style="font-size:11.5px" id="ov-det-${key}">-</td>
        <td>
          <button class="btn-primary btn-sm" onclick="runSingleItem('${key}', false)">单次</button>
          <button class="btn-warn btn-sm" onclick="runSingleItem('${key}', true)">持续</button>
        </td>
      </tr>
    `).join("");
  } else if (syncChecks) {
    for (const key of ITEM_ORDER) {
      const chk = document.getElementById("ov-chk-" + key);
      if (chk) chk.checked = enabledSet.has(key);
    }
  }

  let checkedTotal = 0;
  let passItems = 0;
  let failItems = 0;
  let pendingItems = 0;
  let totalPassCount = 0;
  let totalFailCount = 0;

  for (const key of ITEM_ORDER) {
    const st = stats[key];
    const chkEl = document.getElementById("ov-chk-" + key);
    const isChecked = chkEl ? chkEl.checked : enabledSet.has(key);
    const isRunningNow = Boolean(runnerState?.running && (activeSet.has(key) || st?.running || runnerState.current_item === key));
    let badgeHtml = `<span class="nav-badge badge-idle">未测</span>`;
    if (isRunningNow) {
      badgeHtml = `<span class="nav-badge badge-run">并行运行中</span>`;
    } else if (st && st.last_passed === true) {
      badgeHtml = `<span class="nav-badge badge-pass">通过</span>`;
    } else if (st && st.last_passed === false) {
      badgeHtml = `<span class="nav-badge badge-fail">未通过</span>`;
    }
    const cntHtml = st ? `<span class="text-pass">${st.pass}</span> / <span class="text-fail">${st.fail}</span>` : "0 / 0";
    const detText = st?.last_detail || "-";

    if (isChecked) {
      checkedTotal += 1;
      if (st && st.last_passed === true) {
        passItems += 1;
      } else if (st && st.last_passed === false) {
        failItems += 1;
      } else {
        pendingItems += 1;
      }
    }
    if (st) {
      totalPassCount += Number(st.pass || 0);
      totalFailCount += Number(st.fail || 0);
    }

    const badgeEl = document.getElementById("ov-badge-" + key);
    const cntEl = document.getElementById("ov-cnt-" + key);
    const detEl = document.getElementById("ov-det-" + key);
    if (badgeEl && badgeEl.innerHTML !== badgeHtml) badgeEl.innerHTML = badgeHtml;
    if (cntEl && cntEl.innerHTML !== cntHtml) cntEl.innerHTML = cntHtml;
    if (detEl && detEl.textContent !== detText) detEl.textContent = detText;
  }

  const totalEl = document.getElementById("ovTotalItems");
  const passEl = document.getElementById("ovPassItems");
  const failEl = document.getElementById("ovFailItems");
  const pendEl = document.getElementById("ovPendingAndTotal");
  if (totalEl) totalEl.textContent = `${checkedTotal} 项`;
  if (passEl) passEl.textContent = `${passItems} 项`;
  if (failEl) failEl.textContent = `${failItems} 项`;
  if (pendEl) pendEl.innerHTML = `${pendingItems} 项 · <span class="text-pass">${totalPassCount}</span> / <span class="text-fail">${totalFailCount}</span>`;
}

function syncSuiteItems() {
  const checked = Array.from(document.querySelectorAll(".suite-chk:checked")).map(c => c.value);
  pendingSuiteItems = checked;
  if (!currentProfile) return;
  currentProfile.suite_items = checked;
}

function toggleAllSuiteItems(checked) {
  document.querySelectorAll(".suite-chk").forEach(c => c.checked = checked);
  syncSuiteItems();
  renderParallelStreams(lastRunnerState, lastStreamsMap);
}

async function startSuite(loop) {
  if (!currentProfile) return alert("请先在顶部下拉框选择测试型号，或导入型号配置文件！");
  syncSuiteItems();
  syncOverviewAgingCfg();
  const items = currentProfile.suite_items || [];
  if (!items.length) return alert("请至少勾选一项测试项目！");
  const maxRounds = loop ? Number(document.getElementById("suiteMaxRounds").value || 0) : 1;
  const intervalS = Number(document.getElementById("suiteInterval").value || 2);
  const parallel = document.getElementById("suiteParallelChk")?.checked !== false;
  try {
    const res = await api("/api/runner/start", {
      method: "POST",
      body: JSON.stringify({ items, profile: currentProfile, loop, max_rounds: maxRounds, interval_s: intervalS, parallel }),
    });
    if (!res.ok) alert(res.error || "启动失败");
  } catch (e) {
    alert("启动测试失败: " + e.message);
  }
  pollRunnerStatus();
}

async function runSingleItem(itemKey, loop, opts = {}) {
  if (!currentProfile) return alert("请先在顶部下拉框选择测试型号，或导入型号配置文件！");
  syncOverviewAgingCfg();
  const runProfile = JSON.parse(JSON.stringify(currentProfile));
  if (itemKey === "ethernet" && opts.ethMode) {
    runProfile.ethernet = runProfile.ethernet || {};
    runProfile.ethernet.aging_mode = opts.ethMode;
  }
  const maxRounds = loop ? Number(document.getElementById("suiteMaxRounds").value || 0) : 1;
  const intervalS = Number(document.getElementById("suiteInterval").value || 1.5);
  try {
    const res = await api("/api/runner/start", {
      method: "POST",
      body: JSON.stringify({ items: [itemKey], profile: runProfile, loop, max_rounds: maxRounds, interval_s: intervalS, parallel: false }),
    });
    if (!res.ok) alert(res.error || "启动失败");
  } catch (e) {
    alert("启动单项测试失败: " + e.message);
  }
  pollRunnerStatus();
}

async function stopRunner() {
  const badge = document.getElementById("runnerStatusBadge");
  badge.className = "nav-badge badge-fail";
  badge.textContent = "正在立即中止...";
  try {
    await api("/api/runner/stop", { method: "POST" });
  } catch (e) {}
  setTimeout(pollRunnerStatus, 300);
}

async function pollRunnerStatus() {
  try {
    let st = null;
    if (activeTab === "overview") {
      const checked = Array.from(document.querySelectorAll(".suite-chk:checked")).map(c => c.value);
      const queryItems = (lastRunnerState?.running && (lastRunnerState.selected_items || []).length)
        ? lastRunnerState.selected_items
        : (checked.length ? checked : _getDefaultSuiteItems());
      const pack = await api("/api/runner/streams?items=" + encodeURIComponent(queryItems.join(",")) + "&limit=65");
      st = pack.status;
      lastStreamsMap = pack.streams || {};
    } else {
      st = await api("/api/runner/status");
    }
    lastRunnerState = st;

    const badge = document.getElementById("runnerStatusBadge");
    const hasModel = Boolean(currentProfile);
    document.getElementById("btnSuiteOnce").disabled = st.running || !hasModel;
    document.getElementById("btnSuiteLoop").disabled = st.running || !hasModel;
    document.getElementById("btnStopAll").disabled = false;

    const activeList = st.active_items || [];
    if (st.running) {
      badge.className = st.stopping ? "nav-badge badge-fail" : "nav-badge badge-run";
      badge.textContent = st.stopping
        ? "正在终止测试..."
        : (st.parallel && activeList.length > 1
            ? `⚡ 并行老化中 (${activeList.length}口并发 · 第${st.round}轮)`
            : `运行中 · 第${st.round}轮 · ${ITEM_NAMES[st.current_item] || st.current_item || "..."}`);
    } else {
      badge.className = "nav-badge badge-idle";
      badge.textContent = st.finished_at ? `已停止/完成 (${st.round}轮)` : "待机";
    }

    const modeMap = {
      suite_parallel_loop: "⚡ 全功能并行持续老化",
      suite_parallel_once: "⚡ 全功能并行一次测试",
      suite_loop: "全功能顺序老化",
      suite_once: "全功能顺序测试",
      single_loop: "单项持续测试",
      single_once: "单项单次测试",
    };
    document.getElementById("ovMode").textContent = modeMap[st.mode] || st.mode || "待机";
    document.getElementById("ovRound").textContent = st.max_rounds > 0 ? `${st.round} / ${st.max_rounds}` : `${st.round}`;
    document.getElementById("ovCurrent").textContent = activeList.length > 1
      ? `并发 ${activeList.length} 路: ${activeList.map(k => k.toUpperCase()).join(", ")}`
      : (ITEM_NAMES[st.current_item] || "-");
    document.getElementById("ovReport").textContent = st.last_report || "-";

    renderOverviewTable(st);
    if (activeTab === "overview") {
      renderParallelStreams(st, lastStreamsMap);
    }
    updateNavBadges(st);

    // 同步实时模块结果展示（仅当运行中的型号与当前选中型号一致时覆盖实时指示灯，避免切换型号后被旧数据盖掉）
    runnerLiveModel = st.model || "";
    if (st.gpio_live && st.gpio_live.length && runnerLiveModel === currentProfile?.model) renderGpioLeds(st.gpio_live);
    if (st.results?.spi?.devices && runnerLiveModel === currentProfile?.model) renderSpiResults(st.results.spi.devices);
    if (st.results?.i2c?.buses) renderI2cTable(st.results.i2c.buses);
    if (st.results?.can?.results) renderCanResults(st.results.can.results);
  } catch (e) {}
}

function updateNavBadges(st) {
  const stats = st.stats || {};
  const activeSet = new Set(st.active_items || []);
  if (st.model && currentProfile && st.model !== currentProfile.model) return;
  for (const key of Object.keys(stats)) {
    const domKey = (key === "rs232") ? "rs485" : key;
    const el = document.getElementById("nav-badge-" + domKey);
    if (!el) continue;
    el.dataset.tested = "1";
    const isRun = Boolean(st.running && (activeSet.has(key) || stats[key].running || st.current_item === key));
    if (isRun) {
      el.className = "nav-badge badge-run"; el.textContent = "测";
    } else if (stats[key].last_passed === true) {
      el.className = "nav-badge badge-pass"; el.textContent = "OK";
    } else if (stats[key].last_passed === false) {
      el.className = "nav-badge badge-fail"; el.textContent = "ERR";
    }
  }
}

// ==================== (7)(8) 版本信息 & 设备 ====================
async function refreshSysinfoAndDevices() {
  try {
    const [info, devs] = await Promise.all([
      api("/api/sysinfo"),
      api("/api/devices?profile=" + encodeURIComponent(currentProfileId || "")),
    ]);
    const gpuFreqStr = info.gpu_freq?.cur_mhz != null
      ? `${info.gpu_freq.cur_mhz} / ${info.gpu_freq.max_mhz || "-"} MHz`
      : "未知";
    const cudaCoresStr = info.cuda?.cuda_cores ? `${info.cuda.cuda_cores} 核 (SM:${info.cuda.sm_count}, CC ${info.cuda.compute_capability})` : "未获取到";
    const socSuffix = info.soc_name && info.soc_name !== "Unknown"
      ? ` (${info.soc_name}${info.module_hint ? " · " + info.module_hint : ""})`
      : "";
    const kpis = [
      ["Jetson 型号 / SoC", `${info.jetson_model}${socSuffix}`],
      ["JetPack / L4T", info.jetpack_version],
      ["Ubuntu 版本", info.ubuntu_version],
      ["内核 / 功耗模式", `${info.kernel_version} | ${info.power_mode}`],
      ["CPU 核心 / 频率", `${info.cpu.cores} 核 (${info.cpu.avg_freq_mhz || "-"} MHz)`],
      ["CUDA 版本 / 核心数", `CUDA ${info.cuda.version} | ${cudaCoresStr}`],
      ["GPU 型号 / 频率", `${info.cuda.gpu_name} | ${gpuFreqStr}`],
      ["内存 / GPU温度", `${info.memory.used_gb || "-"} / ${info.memory.total_gb || "-"} GB | ${info.gpu_freq?.temp_c || "-"}°C`],
    ];
    document.getElementById("sysinfoKpis").innerHTML = kpis.map(([k, v]) => `
      <div class="kpi"><div class="kpi-label">${esc(k)}</div><div class="kpi-val" style="font-size:13px">${esc(v)}</div></div>
    `).join("");

    // 同步更新总览页顶部的「基础版本与已加载主要设备」常驻展示条（非测试勾选框）
    const ethUp = (devs.ethernets || []).filter(e => e.link).length;
    const wifiObj = (devs.wifis || [])[0];
    const nvmeObj = (devs.disks || []).find(d => d.is_nvme);
    const baseCards = [
      ["Jetson / 系统", `${info.jetson_model} · ${info.ubuntu_version}`],
      ["CPU / CUDA / GPU", `${info.cpu.cores}核 · CUDA ${info.cuda.version}(${info.cuda.cuda_cores || "-"}核) · GPU ${info.gpu_freq?.cur_mhz || "-"}MHz`],
      ["网口 / WiFi / 蓝牙", `ETH ${ethUp}/${(devs.ethernets || []).length} UP · WiFi ${wifiObj ? wifiObj.iface + "(" + (wifiObj.ip || "无IP") + ")" : "无"} · 蓝牙 ${(devs.bluetooth || []).length}`],
      ["NVMe 硬盘 / 5G 模组", `${nvmeObj ? nvmeObj.name + " " + nvmeObj.size_gb + "GB" : "未检测到NVMe"} · 5G ${(devs.modems_5g || []).length ? "已识别" : "无"}`],
    ];
    const ovBase = document.getElementById("overviewBaseInfoGrid");
    if (ovBase) {
      ovBase.innerHTML = baseCards.map(([k, v]) => `
        <div class="kpi"><div class="kpi-label">${esc(k)}</div><div class="kpi-val" style="font-size:12.5px">${esc(v)}</div></div>
      `).join("");
    }

    // 网卡 / WiFi / 蓝牙
    let netHtml = "<b>以太网卡:</b><br>";
    netHtml += devs.ethernets.length
      ? devs.ethernets.map(e => `• <span class="mono">${esc(e.iface)}</span> [${e.link ? '<span class="text-pass">UP</span>' : '<span class="text-fail">DOWN</span>'} ${esc(e.speed)}] ${esc(e.model)} (${esc(e.driver)}) ${esc(e.ip)}`).join("<br>")
      : "<span class='text-muted'>无</span>";
    netHtml += "<br><br><b>WiFi 模块:</b><br>";
    netHtml += devs.wifis.length
      ? devs.wifis.map(w => `• <span class="mono">${esc(w.iface)}</span> [${w.link ? '<span class="text-pass">UP</span>' : 'DOWN'}] ${esc(w.model)} (${esc(w.driver)}) ${esc(w.ip)}`).join("<br>")
      : "<span class='text-fail'>未检测到 WiFi</span>";
    netHtml += "<br><br><b>蓝牙模块:</b><br>";
    netHtml += devs.bluetooth.length
      ? devs.bluetooth.map(b => `• ${esc(b.device)} (${esc(b.address)}) [${esc(b.state)}]`).join("<br>")
      : "<span class='text-muted'>未检测到蓝牙</span>";
    document.getElementById("devNetContainer").innerHTML = netHtml;

    // 磁盘 & 5G
    let dHtml = "<b>存储磁盘 (含 NVMe):</b><br>";
    dHtml += devs.disks.length
      ? devs.disks.map(d => `• <span class="mono">${esc(d.name)}</span> [${esc(d.tran.toUpperCase())}] ${d.size_gb} GB | ${esc(d.model)} | 挂载: ${esc(d.mountpoints.join(", ") || "未挂载")}`).join("<br>")
      : "<span class='text-muted'>无</span>";
    dHtml += "<br><br><b>5G 模块:</b><br>";
    dHtml += devs.modems_5g.length
      ? devs.modems_5g.map(m => `• ${esc(m.usb_desc)}<br>&nbsp;&nbsp;<span class="text-muted">串口: ${esc((m.ports || []).join(", ") || "-")}</span>`).join("<br>")
      : "<span class='text-muted'>未检测到 5G 模块</span>";
    document.getElementById("devDisk5gContainer").innerHTML = dHtml;

    document.getElementById("pciTableBody").innerHTML = (devs.pci_devices || []).map(p => `
      <tr><td class="mono">${esc(p.slot)}</td><td>${esc(p.class)}</td><td>${esc(p.name)}</td><td class="mono">${esc(p.driver || "-")}</td></tr>
    `).join("");
  } catch (e) {}
}

// ==================== (1) GPIO 跑马灯 ====================
function setGpioMode(mode) {
  if (!currentProfile) return alert("请先在顶部选择测试型号，或导入型号配置！");
  currentProfile.gpio = currentProfile.gpio || { groups: [] };
  currentProfile.gpio.mode = mode;
  renderGpioSection();
  renderProfileHardwareSummary();
}

function syncGpioCfg() {
  if (!currentProfile) return;
  currentProfile.gpio = currentProfile.gpio || { groups: [] };
  currentProfile.gpio.settle_ms = Number(document.getElementById("gpioSettleMs").value || 100);
  currentProfile.gpio.marquee_delay_ms = Number(document.getElementById("gpioMarqueeMs").value || 200);
}

function renderGpioSection() {
  if (!currentProfile?.gpio) return;
  const g = currentProfile.gpio;
  document.querySelectorAll("#gpioModeSeg .seg-btn").forEach(b => {
    b.classList.toggle("active", b.dataset.mode === (g.mode || "name"));
  });
  document.getElementById("gpioSettleMs").value = g.settle_ms ?? 100;
  document.getElementById("gpioMarqueeMs").value = g.marquee_delay_ms ?? 200;

  const tbody = document.getElementById("gpioTableBody");
  tbody.innerHTML = g.groups.map((grp, idx) => `
    <tr>
      <td><input type="checkbox" ${grp.enabled !== false ? "checked" : ""} onchange="currentProfile.gpio.groups[${idx}].enabled=this.checked;renderGpioLeds()"></td>
      <td><b>组 ${idx}</b> (DO${idx}/DI${idx})</td>
      <td><input type="text" value="${esc(grp.do_name || '')}" style="width:95px" onchange="currentProfile.gpio.groups[${idx}].do_name=this.value"></td>
      <td><input type="number" value="${grp.do_num ?? ''}" style="width:82px" onchange="currentProfile.gpio.groups[${idx}].do_num=this.value?Number(this.value):null"></td>
      <td><input type="text" value="${esc(grp.di_name || '')}" style="width:95px" onchange="currentProfile.gpio.groups[${idx}].di_name=this.value"></td>
      <td><input type="number" value="${grp.di_num ?? ''}" style="width:82px" onchange="currentProfile.gpio.groups[${idx}].di_num=this.value?Number(this.value):null"></td>
      <td>
        <button class="btn-success btn-sm" onclick="manualGpioGroup(${idx}, 1)">DO=1 读DI</button>
        <button class="btn-sm" onclick="manualGpioGroup(${idx}, 0)">DO=0 读DI</button>
      </td>
    </tr>
  `).join("");
  renderGpioLeds();
}

function renderGpioLeds(liveGroups = null) {
  const gMode = currentProfile?.gpio?.mode || "name";
  const groups = liveGroups || (currentProfile?.gpio?.groups || []).map((g, i) => ({
    id: i, enabled: g.enabled !== false,
    do_label: gMode === "number" ? `#${g.do_num}` : (g.do_name || `#${g.do_num}`),
    di_label: gMode === "number" ? `#${g.di_num}` : (g.di_name || `#${g.di_num}`),
    do_val: null, di_val: null, status: g.enabled === false ? "SKIP" : "IDLE",
  }));
  document.getElementById("gpioLedGrid").innerHTML = groups.map(g => {
    let cls = "";
    if (!g.enabled || g.status === "SKIP") cls = "led-skip";
    else if (g.status === "FAIL") cls = "led-fail";
    else if (g.do_val === 1 || g.status === "PASS" || g.status === "HIGH_OK") cls = "led-on";
    return `
      <div class="led-card">
        <div style="font-weight:700">组 ${g.id}</div>
        <div class="led-bulb ${cls}"></div>
        <div class="mono" style="font-size:11px">DO: ${esc(g.do_label)} = ${g.do_val ?? '-'}</div>
        <div class="mono" style="font-size:11px">DI: ${esc(g.di_label)} = ${g.di_val ?? '-'}</div>
        <div style="margin-top:4px;font-size:11px" class="${g.status==='PASS'?'text-pass':g.status==='FAIL'?'text-fail':'text-muted'}">${esc(g.status)}</div>
      </div>
    `;
  }).join("");
}

function addGpioGroup() {
  if (!currentProfile) return alert("请先在顶部选择测试型号，或导入型号配置！");
  currentProfile.gpio = currentProfile.gpio || { mode: "name", groups: [] };
  const gs = currentProfile.gpio.groups || (currentProfile.gpio.groups = []);
  if (gs.length >= 8) return alert("最多支持 8 组 DI/DO！");
  const id = gs.length;
  gs.push({ id, enabled: true, do_name: `DO.0${id}`, do_num: null, di_name: `DI.0${id}`, di_num: null });
  renderGpioSection();
  renderProfileHardwareSummary();
  updateSidebarProfileHints();
}

function removeGpioGroup() {
  if (!currentProfile) return alert("请先在顶部选择测试型号，或导入型号配置！");
  const gs = currentProfile.gpio?.groups || [];
  if (gs.length <= 1) return alert("至少保留 1 组 DI/DO");
  gs.pop();
  renderGpioSection();
  renderProfileHardwareSummary();
  updateSidebarProfileHints();
}

async function manualGpioGroup(idx, level) {
  if (!currentProfile?.gpio?.groups?.[idx]) return alert("请先选择测试型号！");
  const grp = currentProfile.gpio.groups[idx];
  const mode = currentProfile.gpio.mode || "name";
  try {
    const rOut = await api("/api/gpio/set", {
      method: "POST",
      body: JSON.stringify({ mode, pin_name: grp.do_name, pin_num: grp.do_num, chip: grp.do_chip, line: grp.do_line, level }),
    });
    if (rOut.error) return alert("DO 设置失败: " + rOut.error);
    const rIn = await api("/api/gpio/get", {
      method: "POST",
      body: JSON.stringify({ mode, pin_name: grp.di_name, pin_num: grp.di_num, chip: grp.di_chip, line: grp.di_line }),
    });
    if (rIn.error) return alert("DI 读取失败: " + rIn.error);
    alert(`组 ${idx}: DO(${rOut.name}/#${rOut.num})=${level} -> DI(${rIn.name}/#${rIn.num})=${rIn.level} (${rIn.level === level ? "匹配 PASS" : "不匹配 FAIL"})`);
  } catch (e) {
    alert("操作失败: " + e.message);
  }
}

async function showGpioCatalogModal() {
  try {
    const data = await api("/api/gpio/catalog");
    _setModalWide(false);
    document.getElementById("modalTitle").textContent = `系统 GPIO 映射表 (/sys/kernel/debug/gpio，共 ${data.pin_count || 0} 脚)`;
    let html = `<div style="margin-bottom:8px;"><b>控制器:</b> ${(data.chips || []).map(c => `${esc(c.chip)} [${c.base}-${c.end}]`).join(" | ") || "无"}</div>`;
    html += `<input type="text" placeholder="输入关键字筛选引脚名或编号（如 PQ / 512）..." style="width:100%;margin-bottom:8px" oninput="filterGpioModal(this.value)">`;
    html += `<div id="gpioModalList" style="display:grid;grid-template-columns:repeat(3,1fr);gap:6px;">` +
      ((data.pins || []).length
        ? data.pins.map(p => `<div class="chip gpio-pin-item" data-q="${esc(p.name.toLowerCase())} ${p.num}"><b>${esc(p.name)}</b> = #${p.num}</div>`).join("")
        : `<div class="text-muted" style="grid-column:1/-1">当前系统未暴露 /sys/kernel/debug/gpio（需要 root 权限或 Linux 环境）</div>`) +
      `</div>`;
    document.getElementById("modalBody").innerHTML = html;
    document.getElementById("modalBackdrop").classList.add("open");
  } catch (e) {
    alert("读取系统 GPIO 映射表失败: " + e.message);
  }
}
function filterGpioModal(q) {
  q = q.trim().toLowerCase();
  document.querySelectorAll(".gpio-pin-item").forEach(el => {
    el.style.display = (!q || el.dataset.q.includes(q)) ? "" : "none";
  });
}

// ==================== (2) COM 串口 ====================
async function scanSerialPorts() {
  try {
    const data = await api("/api/serial/ports");
    availableSerialPorts = data.ports || [];
    document.getElementById("serialPortsChips").innerHTML = availableSerialPorts.length
      ? availableSerialPorts.map(p => `<span class="chip" title="${esc(p.desc)}"><b>${esc(p.device)}</b> <span class="text-muted">${esc(p.desc)}</span></span>`).join("")
      : `<span class="text-muted">未扫描到串口设备</span>`;

    const cuteSel = document.getElementById("cutePort");
    const prev = cuteSel.value;
    cuteSel.innerHTML = availableSerialPorts.length
      ? availableSerialPorts.map(p => `<option value="${esc(p.device)}">${esc(p.device)} (${esc(p.desc)})</option>`).join("")
      : `<option value="">(未检测到串口)</option>`;
    if (prev) cuteSel.value = prev;
    renderSerialSection();
  } catch (e) {
    console.error("扫描串口失败:", e);
  }
}

function syncSerialCfg() {
  if (!currentProfile) return;
  const s = currentProfile.serial;
  s.baudrate = Number(document.getElementById("serialBaud").value);
  s.rs485_level = Number(document.getElementById("rs485Level").value);
  s.rs232_level = Number(document.getElementById("rs232Level").value);
  s.gpio_mode = document.getElementById("serialGpioMode").value;
}

function _portDatalistOptions(val) {
  const list = [...new Set([val, ...availableSerialPorts.map(p => p.device)].filter(Boolean))];
  return list.map(d => `<option value="${esc(d)}" ${d === val ? "selected" : ""}>${esc(d)}</option>`).join("");
}

function renderSerialSection() {
  if (!currentProfile?.serial) return;
  const s = currentProfile.serial;
  document.getElementById("serialBaud").value = String(s.baudrate || 115200);
  document.getElementById("rs485Level").value = String(s.rs485_level ?? 0);
  document.getElementById("rs232Level").value = String(s.rs232_level ?? 1);
  document.getElementById("serialGpioMode").value = s.gpio_mode || "name";

  document.getElementById("rs485TableBody").innerHTML = (s.rs485_groups || []).map((g, idx) => `
    <tr>
      <td><input type="checkbox" ${g.enabled !== false ? "checked" : ""} onchange="currentProfile.serial.rs485_groups[${idx}].enabled=this.checked;renderProfileHardwareSummary()"></td>
      <td><input type="text" value="${esc(g.name || '')}" style="width:125px" onchange="currentProfile.serial.rs485_groups[${idx}].name=this.value"></td>
      <td><select onchange="currentProfile.serial.rs485_groups[${idx}].port_a=this.value;renderProfileHardwareSummary()">${_portDatalistOptions(g.port_a)}</select></td>
      <td>
        <input type="text" value="${esc(g.gpio_a_name || '')}" placeholder="引脚名" style="width:72px" onchange="currentProfile.serial.rs485_groups[${idx}].gpio_a_name=this.value">
        <input type="number" value="${g.gpio_a_num ?? ''}" placeholder="编号" style="width:62px" onchange="currentProfile.serial.rs485_groups[${idx}].gpio_a_num=this.value?Number(this.value):null">
      </td>
      <td><select onchange="currentProfile.serial.rs485_groups[${idx}].port_b=this.value;renderProfileHardwareSummary()">${_portDatalistOptions(g.port_b)}</select></td>
      <td>
        <input type="text" value="${esc(g.gpio_b_name || '')}" placeholder="引脚名" style="width:72px" onchange="currentProfile.serial.rs485_groups[${idx}].gpio_b_name=this.value">
        <input type="number" value="${g.gpio_b_num ?? ''}" placeholder="编号" style="width:62px" onchange="currentProfile.serial.rs485_groups[${idx}].gpio_b_num=this.value?Number(this.value):null">
      </td>
      <td>
        <button class="btn-sm" onclick="setSerialGroupLevel('rs485', ${idx}, 0)">设低(0)</button>
        <button class="btn-sm" onclick="setSerialGroupLevel('rs485', ${idx}, 1)">设高(1)</button>
        <button class="btn-danger btn-sm" onclick="currentProfile.serial.rs485_groups.splice(${idx},1);renderSerialSection();renderProfileHardwareSummary();updateSidebarProfileHints()">删</button>
      </td>
    </tr>
  `).join("");

  const rs232List = s.rs232_groups || [];
  document.getElementById("rs232TableBody").innerHTML = rs232List.length ? rs232List.map((g, idx) => `
    <tr>
      <td><input type="checkbox" ${g.enabled !== false ? "checked" : ""} onchange="currentProfile.serial.rs232_groups[${idx}].enabled=this.checked;renderProfileHardwareSummary()"></td>
      <td><input type="text" value="${esc(g.name || '')}" style="width:140px" onchange="currentProfile.serial.rs232_groups[${idx}].name=this.value"></td>
      <td><select onchange="currentProfile.serial.rs232_groups[${idx}].port=this.value">${_portDatalistOptions(g.port)}</select></td>
      <td>
        <input type="text" value="${esc(g.gpio_name || '')}" placeholder="引脚名" style="width:82px" onchange="currentProfile.serial.rs232_groups[${idx}].gpio_name=this.value">
        <input type="number" value="${g.gpio_num ?? ''}" placeholder="编号" style="width:72px" onchange="currentProfile.serial.rs232_groups[${idx}].gpio_num=this.value?Number(this.value):null">
      </td>
      <td>
        <button class="btn-sm" onclick="setSerialGroupLevel('rs232', ${idx}, 1)">设高(1)</button>
        <button class="btn-sm" onclick="setSerialGroupLevel('rs232', ${idx}, 0)">设低(0)</button>
        <button class="btn-danger btn-sm" onclick="currentProfile.serial.rs232_groups.splice(${idx},1);renderSerialSection();renderProfileHardwareSummary()">删</button>
      </td>
    </tr>
  `).join("") : `<tr><td colspan="5" class="text-muted">当前型号 [${esc(currentProfile.model)}] 默认未配置 RS232 自回环组，如需测试可点击右上角「➕ 添加232组」</td></tr>`;
}

function addRs485Group() {
  if (!currentProfile) return alert("请先在顶部选择测试型号，或导入型号配置！");
  currentProfile.serial = currentProfile.serial || {};
  currentProfile.serial.rs485_groups = currentProfile.serial.rs485_groups || [];
  const n = currentProfile.serial.rs485_groups.length + 1;
  currentProfile.serial.rs485_groups.push({
    name: `RS485 组${n}`, enabled: true,
    port_a: availableSerialPorts[0]?.device || "/dev/ttyTHS1", gpio_a_name: "", gpio_a_num: null,
    port_b: availableSerialPorts[1]?.device || "/dev/ttyTHS2", gpio_b_name: "", gpio_b_num: null,
  });
  renderSerialSection();
  renderProfileHardwareSummary();
  updateSidebarProfileHints();
}

function addRs232Group() {
  if (!currentProfile) return alert("请先在顶部选择测试型号，或导入型号配置！");
  currentProfile.serial = currentProfile.serial || {};
  currentProfile.serial.rs232_groups = currentProfile.serial.rs232_groups || [];
  const n = currentProfile.serial.rs232_groups.length + 1;
  currentProfile.serial.rs232_groups.push({
    name: `RS232-${n} 自回环`, enabled: true,
    port: availableSerialPorts[0]?.device || "/dev/ttyTHS1", gpio_name: "", gpio_num: null,
  });
  renderSerialSection();
  renderProfileHardwareSummary();
  updateSidebarProfileHints();
}

async function setSerialGroupLevel(kind, idx, level) {
  if (!currentProfile?.serial) return alert("请先选择测试型号！");
  const mode = currentProfile.serial.gpio_mode || "name";
  const reqs = [];
  if (kind === "rs485") {
    const g = currentProfile.serial.rs485_groups?.[idx];
    if (!g) return;
    if (g.gpio_a_name || g.gpio_a_num != null || g.gpio_a_chip != null) {
      reqs.push({ label: "端口A", body: { gpio_mode: mode, gpio_name: g.gpio_a_name, gpio_num: g.gpio_a_num, chip: g.gpio_a_chip, line: g.gpio_a_line, level } });
    }
    if (g.gpio_b_name || g.gpio_b_num != null || g.gpio_b_chip != null) {
      reqs.push({ label: "端口B", body: { gpio_mode: mode, gpio_name: g.gpio_b_name, gpio_num: g.gpio_b_num, chip: g.gpio_b_chip, line: g.gpio_b_line, level } });
    }
  } else {
    const g = currentProfile.serial.rs232_groups?.[idx];
    if (!g) return;
    if (g.gpio_name || g.gpio_num != null || g.gpio_chip != null) {
      reqs.push({ label: g.name || "串口", body: { gpio_mode: mode, gpio_name: g.gpio_name, gpio_num: g.gpio_num, chip: g.gpio_chip, line: g.gpio_line, level } });
    }
  }
  if (!reqs.length) {
    return alert("该组尚未配置模式控制 GPIO 引脚名或内核号，无需电平切换。");
  }
  const msgs = [];
  let hasErr = false;
  for (const item of reqs) {
    try {
      const r = await api("/api/serial/mode_level", { method: "POST", body: JSON.stringify(item.body) });
      if (r.ok) msgs.push(`${item.label}(${r.name}/#${r.num}) -> ${level}`);
      else { hasErr = true; msgs.push(`${item.label} 失败: ${r.error || "未知错误"}`); }
    } catch (e) {
      hasErr = true;
      msgs.push(`${item.label} 异常: ${e.message}`);
    }
  }
  alert((hasErr ? "⚠ 部分电平设置失败:\n" : "✅ 电平切换成功:\n") + msgs.join("\n"));
}

async function sendCutecom() {
  const port = document.getElementById("cutePort").value;
  const out = document.getElementById("cuteOutput");
  if (!port) {
    out.textContent = "[ERROR] 请先选择可用的串口设备";
    return;
  }
  out.textContent = `正在向 ${port} 收发数据...`;
  try {
    const res = await api("/api/serial/cutecom", {
      method: "POST",
      body: JSON.stringify({
        port,
        baudrate: Number(document.getElementById("cuteBaud").value),
        data: document.getElementById("cuteInput").value,
        hex: document.getElementById("cuteHex").checked,
        crlf: document.getElementById("cuteCrlf").checked,
        wait_ms: Number(document.getElementById("cuteWait").value || 300),
      }),
    });
    if (!res.ok) {
      out.textContent = `[ERROR] ${res.error}`;
    } else {
      out.textContent = `[TX ${res.tx_len}B] HEX: ${res.tx_hex}\n[RX ${res.rx_len}B] HEX: ${res.rx_hex || "(无回包)"}\n[RX TEXT] ${res.rx_text || ""}`;
    }
  } catch (e) {
    out.textContent = `[ERROR] 请求异常: ${e.message}`;
  }
}

// ==================== (3) SPI ====================
function renderSpiSection() {
  if (!currentProfile?.spi) return;
  const s = currentProfile.spi;
  const enabled = s.enabled !== false;
  document.getElementById("spiEnabledChk").checked = enabled;
  document.getElementById("spiAutoScanChk").checked = s.auto_scan !== false;
  document.getElementById("spiSpeedHz").value = s.speed_hz || 2000000;
  document.getElementById("spiDevicesInput").value = (s.devices || []).join(", ");
  document.getElementById("spiRawSpeed").value = s.speed_hz || 2000000;

  const badge = document.getElementById("spiModelBadge");
  badge.className = "nav-badge " + (enabled ? "badge-pass" : "badge-idle");
  badge.textContent = enabled ? `${currentProfile.model}: 已启用 (${(s.devices || []).length || "自动扫描"})` : `${currentProfile.model}: 该型号默认无 SPI`;

  // 合并本机扫描设备与型号配置设备展示
  const cfgList = s.devices || [];
  const mergedPaths = [...new Set([...cfgList, ...availableSpiDevices.map(d => d.path)])];
  if (mergedPaths.length) {
    document.getElementById("spiRawDev").innerHTML = mergedPaths.map(p => `<option value="${esc(p)}">${esc(p)}</option>`).join("");
  }
  if (!enabled) {
    document.getElementById("spiTableBody").innerHTML = `<tr><td colspan="7" class="text-muted">当前型号 [${esc(currentProfile.model)}] 配置为不测 SPI（如需测试可勾选上方「启用本型号 SPI 测试」或点扫描）</td></tr>`;
    return;
  }
  const showList = (s.auto_scan !== false && availableSpiDevices.length) ? availableSpiDevices.map(d => d.path) : (cfgList.length ? cfgList : availableSpiDevices.map(d => d.path));
  renderSpiResults(showList.map(p => ({
    path: p,
    backend: cfgList.includes(p) ? "型号配置" : "系统扫描",
    chip_id: "-", temp_c: "-", humidity_pct: "-", pressure_hpa: "-", valid: null,
    detail: "点击「单次读取」获取真实值",
  })));
}

function syncSpiCfg() {
  if (!currentProfile) return;
  const s = currentProfile.spi;
  s.enabled = document.getElementById("spiEnabledChk").checked;
  s.auto_scan = document.getElementById("spiAutoScanChk").checked;
  s.speed_hz = Number(document.getElementById("spiSpeedHz").value || 2000000);
  s.devices = document.getElementById("spiDevicesInput").value
    .split(/[,，\s]+/).map(x => x.trim()).filter(Boolean);
  renderSpiSection();
  renderProfileHardwareSummary();
  updateSidebarProfileHints();
}

async function scanSpi() {
  try {
    const data = await api("/api/spi/scan");
    availableSpiDevices = data.devices || [];
    if (!currentProfile) {
      const sel = document.getElementById("spiRawDev");
      if (sel) {
        sel.innerHTML = availableSpiDevices.length
          ? availableSpiDevices.map(d => `<option value="${esc(d.path)}">${esc(d.path)}</option>`).join("")
          : `<option value="">(未发现 /dev/spidev*)</option>`;
      }
      renderSpiResults(availableSpiDevices.map(d => ({
        path: d.path, backend: "系统扫描", chip_id: "-", temp_c: "-", humidity_pct: "-", pressure_hpa: "-", valid: null, detail: "请先选择型号后点击单次读取",
      })));
      return;
    }
    renderSpiSection();
  } catch (e) {
    console.error("扫描 SPI 失败:", e);
  }
}

function renderSpiResults(items) {
  document.getElementById("spiTableBody").innerHTML = items.length
    ? items.map(i => `
      <tr>
        <td class="mono"><b>${esc(i.path)}</b></td>
        <td>${esc(i.backend || "-")}</td>
        <td class="mono">${esc(i.chip_id || "-")}</td>
        <td>${i.temp_c ?? "-"}</td>
        <td>${i.humidity_pct ?? "-"}</td>
        <td>${i.pressure_hpa ?? "-"}</td>
        <td class="${i.valid === true ? 'text-pass' : i.valid === false ? 'text-fail' : 'text-muted'}">${esc(i.detail || "-")}</td>
      </tr>
    `).join("")
    : `<tr><td colspan="7" class="text-muted">未发现 /dev/spidev* 设备</td></tr>`;
}

async function runSpiRaw() {
  const path = document.getElementById("spiRawDev").value;
  const outEl = document.getElementById("spiRawOut");
  if (!path) {
    outEl.textContent = "失败: 当前无可用的 /dev/spidev* 设备";
    return;
  }
  try {
    const res = await api("/api/spi/raw", {
      method: "POST",
      body: JSON.stringify({
        path,
        speed_hz: Number(document.getElementById("spiRawSpeed").value || 2000000),
        tx_hex: document.getElementById("spiRawTx").value,
      }),
    });
    outEl.textContent = res.ok
      ? `[${res.path} via ${res.backend}] TX: ${res.tx_hex}  =>  RX: ${res.rx_hex}  (回环一致: ${res.loopback_match ? "是" : "否"})`
      : `失败: ${res.error}`;
  } catch (e) {
    outEl.textContent = `失败: ${e.message}`;
  }
}

// ==================== (4) I2C ====================
function renderI2cConfig() {
  if (!currentProfile?.i2c) return;
  const ic = currentProfile.i2c;
  document.getElementById("i2cOledAddr").value = ic.oled_addr || "0x3C";
  document.getElementById("i2cOledBuses").value = (ic.oled_buses || []).join(", ");
  document.getElementById("i2cOledText").value = ic.oled_text || "OLED PASS";
  document.getElementById("i2cCheckGmsl").checked = Boolean(ic.check_gmsl);
  document.getElementById("i2cGmslBuses").value = (ic.gmsl_buses || []).join(", ");
  const badge = document.getElementById("i2cModelBadge");
  const ob = (ic.oled_buses || []).length ? `OLED: i2c-${ic.oled_buses.join(",")}` : "OLED: 全总线自动扫";
  const gb = ic.check_gmsl ? ` | GMSL: i2c-${(ic.gmsl_buses || []).join(",")}` : " | 无GMSL";
  badge.className = "nav-badge badge-pass";
  badge.textContent = `${currentProfile.model}: ${ob}${gb}`;
}
function syncI2cCfg() {
  if (!currentProfile) return;
  currentProfile.i2c = currentProfile.i2c || {};
  const ic = currentProfile.i2c;
  ic.oled_addr = document.getElementById("i2cOledAddr").value.trim() || "0x3C";
  ic.oled_buses = document.getElementById("i2cOledBuses").value
    .split(/[,，\s]+/).map(x => x.trim()).filter(x => /^\d+$/.test(x)).map(Number);
  ic.oled_text = document.getElementById("i2cOledText").value;
  ic.check_gmsl = document.getElementById("i2cCheckGmsl").checked;
  ic.gmsl_buses = document.getElementById("i2cGmslBuses").value
    .split(/[,，\s]+/).map(x => x.trim()).filter(x => /^\d+$/.test(x)).map(Number);
  renderI2cConfig();
  renderProfileHardwareSummary();
}

async function scanI2c() {
  document.getElementById("i2cTableBody").innerHTML = `<tr><td colspan="4" class="text-muted">正在扫描全部 I2C 总线，请稍候...</td></tr>`;
  try {
    const data = await api("/api/i2c/scan");
    renderI2cTable(data.buses || []);
  } catch (e) {
    document.getElementById("i2cTableBody").innerHTML = `<tr><td colspan="4" class="text-fail">扫描 I2C 失败: ${esc(e.message)}</td></tr>`;
  }
}

function renderI2cTable(buses) {
  document.getElementById("i2cTableBody").innerHTML = buses.length ? buses.map(b => {
    const chips = b.devices.length
      ? b.devices.map(d => {
          const cls = (d.addr === "0x3C" || d.addr === "0x3D") ? "chip chip-3c" : (d.status === "UU" ? "chip chip-uu" : "chip");
          return `<span class="${cls}">${d.addr}${d.status === "UU" ? "(UU)" : ""}</span>`;
        }).join("")
      : `<span class="text-muted">无设备</span>`;
    return `
      <tr>
        <td class="mono"><b>${esc(b.path)}</b></td>
        <td>${esc(b.name)}</td>
        <td>${chips}</td>
        <td>${b.has_3c ? `<button class="btn-success btn-sm" onclick="lightOledBus(${b.bus})">点亮 OLED</button>` : `<button class="btn-sm" onclick="lightOledBus(${b.bus})">试探点亮</button>`}</td>
      </tr>
    `;
  }).join("") : `<tr><td colspan="4" class="text-muted">未检测到 /dev/i2c-* 总线</td></tr>`;
}

async function lightOledBus(bus) {
  const addr = (document.getElementById("i2cOledAddr")?.value || "0x3C").trim() || "0x3C";
  try {
    const res = await api("/api/i2c/oled", {
      method: "POST",
      body: JSON.stringify({ bus, addr, text: document.getElementById("i2cOledText").value || "OLED OK" }),
    });
    alert(res.ok ? `✅ ${res.detail}` : `❌ 点亮失败: ${res.detail || res.error}`);
  } catch (e) {
    alert("❌ 点亮请求失败: " + e.message);
  }
}

// ==================== (5) CAN / CANFD ====================
async function scanCan() {
  try {
    const data = await api("/api/can/interfaces");
    availableCanIfaces = data.interfaces || [];
    document.getElementById("canInterfacesBox").innerHTML = availableCanIfaces.length
      ? availableCanIfaces.map(c => `<span class="chip"><b>${esc(c.iface)}</b> [${esc(c.state)}]</span>`).join("")
      : `<span class="text-muted">未检测到 can* 接口</span>`;
    renderCanSection();
  } catch (e) {
    console.error("扫描 CAN 失败:", e);
  }
}

function syncCanCfg() {
  if (!currentProfile) return;
  currentProfile.can = currentProfile.can || { groups: [], profiles: [] };
  currentProfile.can.frame_count = Number(document.getElementById("canFrameCount").value || 10);
  currentProfile.can.timeout_s = Number(document.getElementById("canTimeout").value || 1.0);
}

function _canSelect(val) {
  const list = [...new Set([val, "can0", "can1", "can2", "can3", ...availableCanIfaces.map(c => c.iface)].filter(Boolean))];
  return list.map(n => `<option value="${n}" ${n === val ? "selected" : ""}>${n}</option>`).join("");
}

function renderCanSection() {
  if (!currentProfile?.can) return;
  const c = currentProfile.can;
  document.getElementById("canFrameCount").value = c.frame_count ?? 10;
  document.getElementById("canTimeout").value = c.timeout_s ?? 1.0;

  document.getElementById("canGroupsBody").innerHTML = (c.groups || []).map((g, i) => `
    <tr>
      <td><input type="checkbox" ${g.enabled !== false ? "checked" : ""} onchange="currentProfile.can.groups[${i}].enabled=this.checked;renderProfileHardwareSummary()"></td>
      <td><input type="text" value="${esc(g.name)}" style="width:115px" onchange="currentProfile.can.groups[${i}].name=this.value"></td>
      <td><select onchange="currentProfile.can.groups[${i}].tx=this.value;renderProfileHardwareSummary()">${_canSelect(g.tx)}</select></td>
      <td><select onchange="currentProfile.can.groups[${i}].rx=this.value;renderProfileHardwareSummary()">${_canSelect(g.rx)}</select></td>
      <td><button class="btn-danger btn-sm" onclick="currentProfile.can.groups.splice(${i},1);renderCanSection();renderProfileHardwareSummary();updateSidebarProfileHints()">✕</button></td>
    </tr>
  `).join("");

  document.getElementById("canProfilesBody").innerHTML = (c.profiles || []).map((p, i) => `
    <tr>
      <td><input type="checkbox" ${p.enabled !== false ? "checked" : ""} onchange="currentProfile.can.profiles[${i}].enabled=this.checked"></td>
      <td><input type="text" value="${esc(p.label)}" style="width:110px" onchange="currentProfile.can.profiles[${i}].label=this.value"></td>
      <td><input type="checkbox" ${p.fd ? "checked" : ""} onchange="currentProfile.can.profiles[${i}].fd=this.checked;renderCanSection()"></td>
      <td><input type="number" value="${p.bitrate}" style="width:88px" onchange="currentProfile.can.profiles[${i}].bitrate=Number(this.value)"></td>
      <td><input type="number" value="${p.dbitrate || 0}" ${p.fd ? "" : "disabled"} style="width:88px" onchange="currentProfile.can.profiles[${i}].dbitrate=Number(this.value)"></td>
      <td><button class="btn-danger btn-sm" onclick="currentProfile.can.profiles.splice(${i},1);renderCanSection()">✕</button></td>
    </tr>
  `).join("");
}

function addCanGroup() {
  if (!currentProfile) return alert("请先在顶部选择测试型号，或导入型号配置！");
  currentProfile.can = currentProfile.can || { groups: [], profiles: [] };
  currentProfile.can.groups = currentProfile.can.groups || [];
  if (currentProfile.can.groups.length >= 3) return alert("最多支持添加 3 组 CAN 测试！");
  const idx = currentProfile.can.groups.length;
  const pairs = [["can0", "can1"], ["can2", "can3"], ["can0", "can2"]];
  const [a, b] = pairs[idx] || ["can0", "can1"];
  currentProfile.can.groups.push({ name: `组${idx + 1} (${a} <-> ${b})`, enabled: true, tx: a, rx: b });
  renderCanSection();
  renderProfileHardwareSummary();
  updateSidebarProfileHints();
}

function addCanProfile() {
  if (!currentProfile) return alert("请先在顶部选择测试型号，或导入型号配置！");
  currentProfile.can = currentProfile.can || { groups: [], profiles: [] };
  currentProfile.can.profiles = currentProfile.can.profiles || [];
  currentProfile.can.profiles.push({ label: "CANFD 500K/2M", fd: true, bitrate: 500000, dbitrate: 2000000, enabled: true });
  renderCanSection();
}

function renderCanResults(records) {
  document.getElementById("canResultBody").innerHTML = records.map(r => `
    <tr>
      <td><b>${esc(r.profile)}</b></td>
      <td>${esc(r.group)}</td>
      <td class="${r.passed ? 'text-pass' : 'text-fail'}">${r.passed ? "通过" : "失败"}</td>
      <td class="mono">${esc(r.detail)}</td>
    </tr>
  `).join("");
}

// ==================== (6) 压力测试 & 嵌入式 jtop 实时监控 ====================
let gpuSelectInitialized = false;

function onGpuStressSelectChange() {
  const val = document.getElementById("gpuStressSelect")?.value || "";
  const row = document.getElementById("customScriptRow");
  if (row) row.style.display = val === "__custom__" ? "flex" : "none";
}

function refreshStressAndJtop() {
  refreshStress();
  refreshJtop();
}

async function refreshStress() {
  try {
    const st = await api("/api/stress/status");
    document.getElementById("stressCpuCores").textContent = `${st.cpu_cores} 核 CPU`;
    document.getElementById("d435StatusText").textContent = st.d435_devices.length
      ? `已连接: ${st.d435_devices[0]}`
      : (st.has_realsense_viewer ? "realsense-viewer 已就绪" : "未安装 realsense-viewer");
    document.getElementById("videoDevicesBox").textContent = `视频节点: ${st.video_devices.length ? st.video_devices.join(", ") : "无"}`;

    // 自动填充并默认选中匹配当前芯片的内置 GPU 压测程序
    const gpuBins = st.builtin_gpu_bins;
    const sel = document.getElementById("gpuStressSelect");
    if (sel && gpuBins && !gpuSelectInitialized) {
      gpuSelectInitialized = true;
      sel.innerHTML = (gpuBins.items || []).map(b =>
        `<option value="${esc(b.id)}" ${b.recommended ? "selected" : ""}>${esc(b.label)}${b.exists ? "" : " (缺失)"}</option>`
      ).join("") + `<option value="__custom__">自定义外部脚本 (.sh / .py)</option>`;
      onGpuStressSelectChange();
    }

    const entries = Object.entries(st.active_tasks || {});
    const compact = document.getElementById("stressTasksCompact");
    const hint = document.getElementById("stressElapsedHint");
    const nb = document.getElementById("nav-badge-stress");
    if (entries.length) {
      const maxS = Math.max(...entries.map(([, t]) => Math.round(t.elapsed_s || 0)));
      const mm = String(Math.floor(maxS / 60)).padStart(2, "0");
      const ss = String(maxS % 60).padStart(2, "0");
      if (hint) {
        hint.className = "mono text-pass";
        hint.textContent = `🔥 烤机中 (${entries.length} 项 · ${mm}:${ss})`;
      }
      if (nb) { nb.className = "nav-badge badge-run"; nb.textContent = "烤机"; }
      if (compact) {
        compact.innerHTML = entries.map(([tag, t]) =>
          `<div class="row" style="justify-content:space-between;">
             <span>• <b>[${esc(tag)}]</b> ${esc(t.cmd)} (PID ${t.pid}, ${t.elapsed_s}s)</span>
             <button class="btn-danger btn-sm" style="padding:1px 6px;font-size:10.5px" onclick="stopStress('${esc(tag)}')">停</button>
           </div>`
        ).join("");
      }
    } else {
      if (hint) { hint.className = "mono text-muted"; hint.textContent = "状态: 待机"; }
      if (nb) { nb.className = "nav-badge badge-idle"; nb.textContent = "jtop"; }
      if (compact) compact.innerHTML = `<span class="text-muted">暂无运行中的压测或相机进程</span>`;
    }
  } catch (e) {}
}

async function startCpuStress() {
  try {
    const res = await api("/api/stress/cpu/start", {
      method: "POST",
      body: JSON.stringify({
        workers: Number(document.getElementById("stressWorkers").value || 0),
        duration_s: Number(document.getElementById("stressDuration").value || 0),
      }),
    });
    if (!res.ok) alert(res.error || "启动 CPU 压测失败");
  } catch (e) {
    alert("启动 CPU 压测失败: " + e.message);
  }
  refreshStressAndJtop();
}

async function startGpuStress() {
  const selVal = document.getElementById("gpuStressSelect").value;
  if (selVal === "__custom__") {
    return runStressScript("custom_script", "customStressPath", document.getElementById("customStressTerm").checked);
  }
  try {
    const res = await api("/api/stress/gpu/start", {
      method: "POST",
      body: JSON.stringify({
        binary_id: selVal,
        loop: document.getElementById("gpuLoopChk").checked,
        duration_s: Number(document.getElementById("stressDuration").value || 0),
      }),
    });
    if (!res.ok) alert(res.error || "启动 GPU 压测失败");
  } catch (e) {
    alert("启动 GPU 压测失败: " + e.message);
  }
  refreshStressAndJtop();
}

async function startDualStress() {
  const selVal = document.getElementById("gpuStressSelect").value;
  if (selVal === "__custom__") {
    await startCpuStress();
    await runStressScript("custom_script", "customStressPath", document.getElementById("customStressTerm").checked);
    return;
  }
  try {
    const res = await api("/api/stress/dual/start", {
      method: "POST",
      body: JSON.stringify({
        workers: Number(document.getElementById("stressWorkers").value || 0),
        duration_s: Number(document.getElementById("stressDuration").value || 0),
        binary_id: selVal,
        loop: document.getElementById("gpuLoopChk").checked,
      }),
    });
    if (!res.ok) alert(res.error || "双烤启动失败");
  } catch (e) {
    alert("双烤启动失败: " + e.message);
  }
  refreshStressAndJtop();
}

async function stopStress(tag) {
  try {
    await api("/api/stress/stop", { method: "POST", body: JSON.stringify({ tag }) });
  } catch (e) {
    alert("停止压测失败: " + e.message);
  }
  refreshStressAndJtop();
}

function onD435ModeChange() {
  const mode = document.getElementById("d435ModeSelect")?.value || "auto";
  const isAuto = mode === "auto";
  const prioEl = document.getElementById("d435PrioritySelect");
  const irEl = document.getElementById("d435EnableIr");
  if (prioEl) prioEl.disabled = !isAuto;
  if (irEl) irEl.disabled = !isAuto;
}

async function launchD435() {
  const mode = document.getElementById("d435ModeSelect")?.value || "auto";
  const priority = document.getElementById("d435PrioritySelect")?.value || "resolution";
  const enableIr = Boolean(document.getElementById("d435EnableIr")?.checked);
  const fullscreen = document.getElementById("d435FullscreenChk")?.checked !== false;
  try {
    const res = await api("/api/stress/d435", {
      method: "POST",
      body: JSON.stringify({
        cmd: "realsense-viewer",
        mode,
        priority,
        enable_ir: enableIr,
        fullscreen,
      }),
    });
    if (!res.ok) alert(res.error || "启动 D435 预览失败");
  } catch (e) {
    alert("启动 D435 失败: " + e.message);
  }
  refreshStress();
}

async function runStressScript(tag, inputId, inTerminal) {
  const path = document.getElementById(inputId).value.trim();
  if (!path) return alert("请先选择或填写脚本路径！");
  if (currentProfile?.stress) {
    if (tag === "gmsl_script") currentProfile.stress.gmsl_script = path;
    if (tag === "custom_script") currentProfile.stress.custom_script = path;
  }
  try {
    const res = await api("/api/stress/script", {
      method: "POST",
      body: JSON.stringify({ tag, path, in_terminal: inTerminal }),
    });
    if (!res.ok) alert(res.error || "脚本启动失败");
  } catch (e) {
    alert("脚本执行失败: " + e.message);
  }
  refreshStress();
}

// ==================== (9) USB 实时监控、固定物理口抓取与双模式校验 ====================
function _usbModeSelectHtml(mode) {
  const m = String(mode || "usb3").toLowerCase();
  return [
    ["usb3", "USB3.0+ (≥5000M)"],
    ["usb2", "USB2.0 兼容(键鼠/U盘)"],
    ["usb2_hs", "USB2.0 高速(≥480M)"],
  ].map(([val, label]) => `<option value="${val}" ${m === val ? "selected" : ""}>${label}</option>`).join("");
}

function renderUsbConfig() {
  if (!currentProfile) return;
  const u = currentProfile.usb || {};
  const e3 = document.getElementById("usbExpectedCnt");
  const e2 = document.getElementById("usbExpected2Cnt");
  const ig = document.getElementById("usbIgnoreKeywords");
  if (e3) e3.value = u.expected_usb3_count ?? 0;
  if (e2) e2.value = u.expected_usb2_count ?? 0;
  if (ig) ig.value = Array.isArray(u.ignore_keywords) ? u.ignore_keywords.join(", ") : (u.ignore_keywords || "");
  renderUsbFixedPortsTable();
}

function syncUsbCfg() {
  if (!currentProfile) return;
  currentProfile.usb = currentProfile.usb || {};
  currentProfile.usb.expected_usb3_count = Number(document.getElementById("usbExpectedCnt")?.value || 0);
  currentProfile.usb.expected_usb2_count = Number(document.getElementById("usbExpected2Cnt")?.value || 0);
  const igRaw = document.getElementById("usbIgnoreKeywords")?.value || "";
  currentProfile.usb.ignore_keywords = igRaw.split(/[,，;\s]+/).map(s => s.trim()).filter(Boolean);
  renderProfileHardwareSummary();
  updateSidebarProfileHints();
  renderConfigCenter();
}

function renderUsbFixedPortsTable() {
  const tbody = document.getElementById("usbFixedPortsBody");
  const badge = document.getElementById("usbModeBadge");
  if (!tbody) return;
  if (!currentProfile) {
    tbody.innerHTML = `<tr><td colspan="7" class="text-muted">请先在顶部选择测试型号，再配置或抓取固定物理 USB 口</td></tr>`;
    if (badge) { badge.className = "nav-badge badge-idle"; badge.textContent = "未选型号"; }
    return;
  }
  const u = currentProfile.usb || {};
  const ports = u.ports || [];
  const activeCnt = ports.filter(p => p.enabled !== false && (p.path || "").trim()).length;
  if (badge) {
    if (activeCnt > 0) {
      badge.className = "nav-badge badge-pass";
      badge.textContent = `固定物理口模式 (${activeCnt} 口)`;
    } else {
      badge.className = "nav-badge badge-idle";
      badge.textContent = "数量兜底模式";
    }
  }
  if (!ports.length) {
    tbody.innerHTML = `<tr><td colspan="7" class="text-muted">尚未绑定固定物理 USB 口（当前使用顶部数量兜底模式）。插满面板待测 USB 口后，点击右上角「🎯 一键抓取当前外接口」即可 10 秒自动生成！</td></tr>`;
    return;
  }

  const minSpd = Number(u.min_speed_mbps || 5000);
  const byPath = {};
  ((lastUsbSnapshot && lastUsbSnapshot.devices) || []).forEach(d => {
    if (!d.is_hub && d.path) byPath[d.path] = d;
  });

  tbody.innerHTML = ports.map((p, idx) => {
    const mainP = (p.path || "").trim();
    const compP = (p.companion_path || "").trim();
    const dev = (mainP && byPath[mainP]) || (compP && byPath[compP]) || null;
    const mode = String(p.mode || "usb3").toLowerCase();
    let liveHtml = `<span class="nav-badge badge-idle">未接入设备</span>`;
    if (dev) {
      const spd = Number(dev.speed_mbps || 0);
      let ok = spd > 0;
      if (mode === "usb3") ok = spd >= minSpd;
      else if (mode === "usb2_hs") ok = spd >= 480;
      liveHtml = ok
        ? `<span class="nav-badge badge-pass">✓ ${esc(String(dev.speed_mbps))}M</span> <span style="font-size:11.5px;color:var(--text-secondary);">[${esc(dev.path)}] ${esc(dev.desc)}</span>`
        : `<span class="nav-badge badge-fail">✗ 降速 ${esc(String(dev.speed_mbps))}M</span> <span style="font-size:11.5px;color:var(--red);">[${esc(dev.path)}] ${esc(dev.desc)}</span>`;
    }
    return `
      <tr>
        <td><input type="checkbox" ${p.enabled !== false ? "checked" : ""} onchange="usbEditPort(${idx}, 'enabled', this.checked)"></td>
        <td><input type="text" value="${esc(p.name || ("USB" + (idx + 1)))}" style="width:96px" onchange="usbEditPort(${idx}, 'name', this.value)"></td>
        <td><input type="text" class="mono" value="${esc(mainP)}" placeholder="如 2-2.1" style="width:92px" onchange="usbEditPort(${idx}, 'path', this.value)"></td>
        <td><input type="text" class="mono" value="${esc(compP)}" placeholder="如 1-2.1" style="width:92px" onchange="usbEditPort(${idx}, 'companion_path', this.value)"></td>
        <td><select onchange="usbEditPort(${idx}, 'mode', this.value)">${_usbModeSelectHtml(mode)}</select></td>
        <td>${liveHtml}</td>
        <td><button class="btn-danger btn-sm" onclick="usbDeletePortRow(${idx})">✕</button></td>
      </tr>
    `;
  }).join("");
}

function usbEditPort(idx, field, val) {
  if (!currentProfile?.usb?.ports?.[idx]) return;
  const p = currentProfile.usb.ports[idx];
  if (field === "enabled") p.enabled = Boolean(val);
  else p[field] = String(val || "").trim();
  renderUsbFixedPortsTable();
  renderProfileHardwareSummary();
  updateSidebarProfileHints();
  renderConfigCenter();
}

function usbAddPortRow() {
  if (!currentProfile) return alert("请先在顶部选择测试型号！");
  currentProfile.usb = currentProfile.usb || {};
  currentProfile.usb.ports = currentProfile.usb.ports || [];
  const n = currentProfile.usb.ports.length + 1;
  currentProfile.usb.ports.push({ name: `USB${n}`, enabled: true, path: "", companion_path: "", mode: "usb3" });
  renderUsbFixedPortsTable();
  renderProfileHardwareSummary();
  updateSidebarProfileHints();
  renderConfigCenter();
}

function usbDeletePortRow(idx) {
  if (!currentProfile?.usb?.ports) return;
  currentProfile.usb.ports.splice(idx, 1);
  renderUsbFixedPortsTable();
  renderProfileHardwareSummary();
  updateSidebarProfileHints();
  renderConfigCenter();
}

function usbClearPorts() {
  if (!currentProfile) return alert("请先在顶部选择测试型号！");
  if (!confirm("确定清空固定物理口列表，切换回按期望数量兜底校验吗？")) return;
  currentProfile.usb = currentProfile.usb || {};
  currentProfile.usb.ports = [];
  renderUsbFixedPortsTable();
  renderProfileHardwareSummary();
  updateSidebarProfileHints();
  renderConfigCenter();
}

async function openUsbCaptureModal() {
  if (!currentProfile) return alert("请先在顶部选择一个测试型号，再抓取固定物理口写入该型号配置！");
  await refreshUsb();
  const devs = ((lastUsbSnapshot && lastUsbSnapshot.devices) || []).filter(d => !d.is_hub);
  if (!devs.length) {
    return alert("当前未检测到任何外接 USB 设备！\n请先将面板待测 USB 口全部插上设备（U盘/移动硬盘/键鼠均可），再点击「🎯 一键抓取固定口」。");
  }

  _setModalWide(true);
  document.getElementById("modalTitle").textContent = `🎯 一键抓取当前在线外接口 → 写入 [${currentProfile.model}]`;
  const rowsHtml = devs.map((d, i) => {
    const isInt = Boolean(d.internal_hint);
    const defMode = d.is_usb3 ? "usb3" : "usb2";
    return `
      <tr class="usb-cap-row" data-idx="${i}">
        <td><input type="checkbox" id="usbCapChk_${i}" ${isInt ? "" : "checked"}></td>
        <td><input type="text" id="usbCapName_${i}" value="USB${i + 1}" style="width:86px"></td>
        <td class="mono"><input type="text" id="usbCapPath_${i}" value="${esc(d.path)}" style="width:84px"></td>
        <td class="mono"><input type="text" id="usbCapComp_${i}" value="${esc(d.companion_path || "")}" placeholder="选填" style="width:84px"></td>
        <td>
          <b>${esc(d.desc)}</b>
          ${isInt ? `<span class="nav-badge badge-fail" style="margin-left:4px;">${esc(d.internal_hint)}</span>` : ""}
          <div class="text-muted" style="font-size:11px;">${esc((d.classes || []).join(", "))} · ${esc(d.vid_pid || "")}</div>
        </td>
        <td><span class="nav-badge ${d.is_usb3 ? "badge-pass" : "badge-idle"}">${esc(String(d.speed_mbps))}M (${esc(d.proto_label || "")})</span></td>
        <td><select id="usbCapMode_${i}">${_usbModeSelectHtml(defMode)}</select></td>
      </tr>
    `;
  }).join("");

  document.getElementById("modalBody").innerHTML = `
    <div style="display:flex;flex-direction:column;gap:10px;">
      <div class="text-muted" style="font-size:12px;">
        已自动过滤所有 Root Hub / 板载 Hub 芯片，并对疑似板载内部模块（5G/蓝牙）默认取消勾选。请核对要测试的面板口、修改口名与协议要求后点击确认：
      </div>
      <div style="overflow-x:auto;max-height:380px;overflow-y:auto;">
        <table>
          <thead>
            <tr><th style="width:42px">选中</th><th style="width:96px">口名称</th><th style="width:94px">物理路径</th><th style="width:94px">伴生路径</th><th>当前设备</th><th style="width:128px">实测速率</th><th style="width:170px">要求协议</th></tr>
          </thead>
          <tbody>${rowsHtml}</tbody>
        </table>
      </div>
      <div class="row" style="justify-content:flex-end;">
        <button class="btn-sm" onclick="closeModal()">取消</button>
        <button class="btn-success btn-sm" onclick="applyUsbCaptureSelection(${devs.length})">✔ 写入当前型号固定口列表</button>
      </div>
    </div>
  `;
  document.getElementById("modalBackdrop").classList.add("open");
}

function applyUsbCaptureSelection(totalCount) {
  if (!currentProfile) return;
  const picked = [];
  for (let i = 0; i < totalCount; i++) {
    const chk = document.getElementById(`usbCapChk_${i}`);
    if (!chk || !chk.checked) continue;
    const path = (document.getElementById(`usbCapPath_${i}`)?.value || "").trim();
    if (!path) continue;
    picked.push({
      name: (document.getElementById(`usbCapName_${i}`)?.value || `USB${picked.length + 1}`).trim(),
      enabled: true,
      path,
      companion_path: (document.getElementById(`usbCapComp_${i}`)?.value || "").trim(),
      mode: document.getElementById(`usbCapMode_${i}`)?.value || "usb3",
    });
  }
  if (!picked.length) return alert("请至少勾选 1 个需要测试的物理 USB 口！");
  currentProfile.usb = currentProfile.usb || {};
  currentProfile.usb.ports = picked;
  closeModal();
  renderUsbFixedPortsTable();
  renderProfileHardwareSummary();
  updateSidebarProfileHints();
  renderConfigCenter();
  alert(`✅ 已将 ${picked.length} 个固定物理 USB 口写入 [${currentProfile.model}]！\n请点击「💾 保存到型号」永久写入磁盘。`);
}

async function refreshUsb() {
  try {
    const snap = await api("/api/usb/snapshot");
    lastUsbSnapshot = snap;
    const s = snap.stats || {};
    document.getElementById("usbKpis").innerHTML = [
      ["USB 控制器数", (snap.controllers || []).length],
      ["在线外接设备(去Hub)", s.external_devices ?? s.total_devices ?? 0],
      ["USB 3.0+ 设备 (≥5000M)", s.usb3_devices ?? 0],
      ["USB 2.0/键鼠 (<5000M)", s.usb2_devices ?? 0],
    ].map(([k, v]) => `<div class="kpi"><div class="kpi-label">${k}</div><div class="kpi-val">${v}</div></div>`).join("");

    document.getElementById("usbDevicesBody").innerHTML = (snap.devices || []).length ? snap.devices.map(d => {
      const pathCell = d.path
        ? `<b>${esc(d.path)}</b>` + (d.companion_path ? `<div class="text-muted" style="font-size:10.5px;">伴生: ${esc(d.companion_path)}</div>` : "")
        : `Bus${d.bus} · Port${d.port}`;
      const tags = [
        d.is_hub ? `<span class="nav-badge badge-idle" style="margin-left:4px;">Hub</span>` : "",
        d.internal_hint ? `<span class="nav-badge badge-fail" style="margin-left:4px;">${esc(d.internal_hint)}</span>` : "",
      ].filter(Boolean).join("");
      return `
      <tr>
        <td class="mono">${pathCell}</td>
        <td class="mono">${esc(d.controller)} (Bus${d.bus})</td>
        <td class="mono">${esc(d.vid_pid)}</td>
        <td><b>${esc(d.desc)}</b>${tags}</td>
        <td class="text-muted">${esc((d.classes || []).join(", "))} / ${esc((d.drivers || []).join(", "))}</td>
        <td><span class="nav-badge ${d.is_usb3 ? 'badge-pass' : 'badge-idle'}">${esc(String(d.speed_mbps))}M (${esc(d.proto_label || (d.is_usb3 ? "USB3+" : "USB2"))})</span></td>
      </tr>
    `;
    }).join("") : `<tr><td colspan="6" class="text-muted">当前未检测到在线 USB 设备</td></tr>`;

    document.getElementById("usbHistoryBody").innerHTML = (snap.history || []).length
      ? snap.history.map(h => `
        <tr>
          <td class="mono">${esc(h.ts)}</td>
          <td class="${h.action === '接入' ? 'text-pass' : 'text-fail'}">${esc(h.action)}</td>
          <td class="mono">${esc(h.key)}</td>
          <td>${esc(h.desc)}</td>
          <td>${h.speed_mbps}M</td>
        </tr>
      `).join("")
      : `<tr><td colspan="5" class="text-muted">等待插拔 USB 设备以记录事件...</td></tr>`;

    renderUsbFixedPortsTable();
  } catch (e) {
    console.error("刷新 USB 失败:", e);
  }
}

async function clearUsbHistory() {
  try {
    await api("/api/usb/clear_history", { method: "POST" });
    refreshUsb();
  } catch (e) {
    alert("清空 USB 历史失败: " + e.message);
  }
}

// ==================== (10) 扬声器 / 音频 ====================
function syncAudioCfg() {
  const af = (document.getElementById("audioFilePath")?.value || "").trim();
  const ovAudio = document.getElementById("ovAudioFile");
  if (ovAudio) ovAudio.value = af;
  if (!currentProfile) return;
  currentProfile.audio = currentProfile.audio || {};
  currentProfile.audio.audio_file = af;
}

async function refreshAudio() {
  try {
    const info = await api("/api/audio/info");
    const sinkSel = document.getElementById("audioSinkSelect");
    const prevSink = sinkSel.value;
    sinkSel.innerHTML = `<option value="">默认输出 (${esc(info.default_sink || "系统默认")})</option>` +
      (info.sinks || []).map(s => `<option value="${esc(s.name)}">${esc(s.name)} [${esc(s.state)}]</option>`).join("");
    if (prevSink) sinkSel.value = prevSink;

    const alsaSel = document.getElementById("audioAlsaSelect");
    const prevAlsa = alsaSel.value;
    alsaSel.innerHTML = `<option value="">自动选择 (推荐 Pulse/PipeWire)</option>` +
      (info.alsa_cards || []).map(c => `<option value="${esc(c.alsa_hw)}">${esc(c.alsa_hw)} - ${esc(c.dev_name)}</option>`).join("");
    if (prevAlsa) alsaSel.value = prevAlsa;

    document.getElementById("audioVolumeSlider").value = info.volume;
    document.getElementById("audioVolText").textContent = `${info.volume}%` + (info.muted ? " (静音)" : "");
    audioMuted = info.muted;

    document.getElementById("alsaCardsBody").innerHTML = (info.alsa_cards || []).length
      ? info.alsa_cards.map(c => `<tr><td>${c.card}</td><td>${esc(c.card_name)}</td><td>${c.device}</td><td>${esc(c.dev_name)}</td><td class="mono">${esc(c.alsa_hw)}</td></tr>`).join("")
      : `<tr><td colspan="5" class="text-muted">未检测到 ALSA 播放声卡</td></tr>`;

    renderAudioPlayback(info.playback);
  } catch (e) {
    console.error("刷新音频信息失败:", e);
  }
}

async function refreshAudioPlaybackOnly() {
  try {
    const info = await api("/api/audio/info");
    renderAudioPlayback(info.playback);
  } catch (e) {}
}

function renderAudioPlayback(pb) {
  const box = document.getElementById("audioActiveBox");
  if (!pb || !pb.playing) {
    box.innerHTML = `<span class="text-muted">当前状态：空闲（未在播放）</span>`;
  } else {
    box.innerHTML = `
      <div>状态：<span class="text-pass">正在播放 (${pb.elapsed_s}s)</span></div>
      <div>调用程序：<b>${esc(pb.player)}</b> (PID: ${pb.pid})</div>
      <div>输出声卡/设备：<b>${esc(pb.device)}</b></div>
      <div>音源文件：${esc(pb.file)}</div>
    `;
  }
}

async function playAudio() {
  syncAudioCfg();
  try {
    const res = await api("/api/audio/play", {
      method: "POST",
      body: JSON.stringify({
        audio_file: document.getElementById("audioFilePath").value.trim(),
        sink: document.getElementById("audioSinkSelect").value,
        alsa_hw: document.getElementById("audioAlsaSelect").value,
        volume: Number(document.getElementById("audioVolumeSlider").value),
      }),
    });
    if (!res.passed) alert("播放失败: " + (res.detail || res.error || "未知错误"));
  } catch (e) {
    alert("播放请求失败: " + e.message);
  }
  refreshAudio();
}

async function stopAudio() {
  try {
    await api("/api/audio/stop", { method: "POST" });
  } catch (e) {
    alert("停止播放失败: " + e.message);
  }
  refreshAudio();
}

async function applyAudioVolume() {
  const vol = Number(document.getElementById("audioVolumeSlider").value);
  try {
    const res = await api("/api/audio/volume", {
      method: "POST",
      body: JSON.stringify({ volume: vol, sink: document.getElementById("audioSinkSelect").value }),
    });
    if (res.ok) {
      document.getElementById("audioVolText").textContent = `${vol}%` + (audioMuted ? " (静音)" : "");
    }
  } catch (e) {
    alert("调节音量失败: " + e.message);
  }
}

async function toggleAudioMute() {
  audioMuted = !audioMuted;
  try {
    await api("/api/audio/volume", {
      method: "POST",
      body: JSON.stringify({ volume: Number(document.getElementById("audioVolumeSlider").value), sink: document.getElementById("audioSinkSelect").value, mute: audioMuted }),
    });
    refreshAudio();
  } catch (e) {
    audioMuted = !audioMuted;
    alert("切换静音失败: " + e.message);
  }
}

// ==================== (11) ETH & iperf3 ====================
function renderEthConfig() {
  if (!currentProfile?.ethernet) return;
  const e = currentProfile.ethernet;
  document.getElementById("ethPingTarget").value = e.ping_target || "223.5.5.5";
  document.getElementById("ethPingCount").value = e.ping_count || 5;
  document.getElementById("iperfServerIp").value = e.iperf_server_ip || "10.10.1.89";
  document.getElementById("iperfPort").value = e.iperf_port || 5201;
  document.getElementById("iperfDur").value = e.iperf_duration_s || 10;
  document.getElementById("iperfParallel").value = e.iperf_parallel || 4;
}
function syncEthCfg() {
  const ipVal = document.getElementById("iperfServerIp").value.trim();
  const portVal = Number(document.getElementById("iperfPort").value || 5201);
  const durVal = Number(document.getElementById("iperfDur").value || 10);
  const ovIp = document.getElementById("ovEthServerIp");
  const ovPort = document.getElementById("ovEthPort");
  const ovDur = document.getElementById("ovEthDur");
  if (ovIp) ovIp.value = ipVal;
  if (ovPort) ovPort.value = portVal;
  if (ovDur) ovDur.value = durVal;

  if (!currentProfile) return;
  currentProfile.ethernet = currentProfile.ethernet || {};
  const e = currentProfile.ethernet;
  e.ping_target = document.getElementById("ethPingTarget").value;
  e.ping_count = Number(document.getElementById("ethPingCount").value || 5);
  e.iperf_server_ip = ipVal;
  e.iperf_port = portVal;
  e.iperf_duration_s = durVal;
  e.iperf_parallel = Number(document.getElementById("iperfParallel").value || 4);
}

async function refreshEthernet() {
  try {
    const data = await api("/api/network/eth");
    availableEthIfaces = data.interfaces || [];
    const defIp = document.getElementById("iperfServerIp").value || "10.10.1.89";
    const defPort = Number(document.getElementById("iperfPort").value || 5201);

    document.getElementById("ethTableBody").innerHTML = availableEthIfaces.length ? availableEthIfaces.map((e, i) => `
      <tr>
        <td><input type="checkbox" class="eth-iperf-chk" data-iface="${esc(e.iface)}" ${e.link ? "checked" : ""}></td>
        <td class="mono"><b>${esc(e.iface)}</b></td>
        <td>${e.link ? '<span class="nav-badge badge-pass">LINK UP</span>' : '<span class="nav-badge badge-fail">DOWN</span>'}</td>
        <td>${esc(e.speed)} / ${esc(e.duplex)}</td>
        <td class="mono">${esc(e.ip || "-")}</td>
        <td class="mono text-muted">${esc(e.mac)} (${esc(e.driver)})</td>
        <td>
          <input type="text" id="eth-peer-${esc(e.iface)}" value="${esc(defIp)}" style="width:110px"> :
          <input type="number" id="eth-port-${esc(e.iface)}" value="${defPort + i}" style="width:62px">
        </td>
        <td>
          <button class="btn-sm" onclick="pingOneEth('${esc(e.iface)}')">Ping</button>
          <button class="btn-primary btn-sm" onclick="runOneEthIperf('${esc(e.iface)}')">单口打流</button>
        </td>
      </tr>
    `).join("") : `<tr><td colspan="8" class="text-muted">未检测到有线以太网口</td></tr>`;

    const srvs = data.iperf_servers || [];
    document.getElementById("iperfServerList").innerHTML = srvs.length
      ? srvs.map(s => `<div class="row" style="justify-content:space-between;margin-bottom:6px">
          <span class="mono text-pass">● ${esc(s.bind_ip)}:${s.port} (PID ${s.pid}, ${s.uptime_s}s)</span>
          <button class="btn-danger btn-sm" onclick="stopIperfServer('${esc(s.id)}')">停止</button>
        </div>`).join("")
      : `<span class="text-muted">暂无运行中的 iperf3 服务端</span>`;
  } catch (e) {
    console.error("刷新网口失败:", e);
  }
}

async function pingOneEth(iface) {
  const target = document.getElementById("ethPingTarget").value;
  const count = Number(document.getElementById("ethPingCount").value || 5);
  try {
    const res = await api("/api/network/ping", { method: "POST", body: JSON.stringify({ iface, target, count }) });
    alert((res.passed ? "✅ " : "❌ ") + (res.detail || res.error));
  } catch (e) {
    alert("❌ Ping 请求失败: " + e.message);
  }
}

function _buildIperfTask(iface) {
  const dir = document.getElementById("iperfDir").value;
  return {
    iface,
    server_ip: document.getElementById(`eth-peer-${iface}`)?.value || document.getElementById("iperfServerIp").value,
    port: Number(document.getElementById(`eth-port-${iface}`)?.value || document.getElementById("iperfPort").value || 5201),
    duration_s: Number(document.getElementById("iperfDur").value || 10),
    parallel: Number(document.getElementById("iperfParallel").value || 4),
    protocol: document.getElementById("iperfProto").value,
    reverse: dir === "rx",
    bidir: dir === "bidir",
  };
}

async function runOneEthIperf(iface) {
  await _execIperfBatch([_buildIperfTask(iface)]);
}

async function runSelectedEthIperf() {
  const chks = Array.from(document.querySelectorAll(".eth-iperf-chk:checked"));
  if (!chks.length) return alert("请先勾选至少一个网口！");
  await _execIperfBatch(chks.map(c => _buildIperfTask(c.dataset.iface)));
}

async function _execIperfBatch(tasks) {
  const box = document.getElementById("iperfClientResults");
  box.innerHTML = `<span class="nav-badge badge-run">正在并发打流 (${tasks.length} 路)，请等待 ${tasks[0].duration_s}s ...</span>`;
  try {
    const res = await api("/api/network/iperf/client", { method: "POST", body: JSON.stringify({ tasks }) });
    box.innerHTML = `
      <div style="margin-bottom:6px" class="${res.passed ? 'text-pass' : 'text-fail'}"><b>${esc(res.detail || res.error || "打流完成")}</b></div>
      ${(res.results || []).map(r => `<div class="mono" style="font-size:11.5px">${esc(r.iface)} (${esc(r.bind_ip || 'auto')}) -> ${esc(r.server)}: <span class="${r.passed ? 'text-pass' : 'text-fail'}">${esc(r.detail || r.error)}</span></div>`).join("")}
    `;
  } catch (e) {
    box.innerHTML = `<div class="text-fail"><b>打流请求异常: ${esc(e.message)}</b></div>`;
  }
}

async function startIperfServer() {
  try {
    const res = await api("/api/network/iperf/server/start", {
      method: "POST",
      body: JSON.stringify({
        bind_ip: document.getElementById("srvBindIp").value.trim(),
        port: Number(document.getElementById("srvPort").value || 5201),
      }),
    });
    if (!res.ok) alert("启动失败: " + (res.error || "未知错误"));
  } catch (e) {
    alert("启动 iperf3 服务端失败: " + e.message);
  }
  refreshEthernet();
}

async function stopIperfServer(id) {
  try {
    await api("/api/network/iperf/server/stop", { method: "POST", body: JSON.stringify({ id }) });
  } catch (e) {
    alert("停止 iperf3 服务端失败: " + e.message);
  }
  refreshEthernet();
}

// ==================== (12) WiFi ====================
function renderWifiConfig() {
  if (!currentProfile?.wifi) return;
  const w = currentProfile.wifi;
  document.getElementById("wifiSsid").value = w.ssid || "";
  document.getElementById("wifiPass").value = w.password || "";
  document.getElementById("wifiPingTarget").value = w.ping_target || "www.baidu.com";
  document.getElementById("wifiIperfIp").value = w.iperf_server_ip || "10.10.1.89";
  document.getElementById("wifiIperfPort").value = w.iperf_port || 5201;
  document.getElementById("wifiIperfDur").value = w.iperf_duration_s || 10;
}
function syncWifiCfg() {
  if (!currentProfile) return;
  currentProfile.wifi = currentProfile.wifi || {};
  const w = currentProfile.wifi;
  w.ssid = document.getElementById("wifiSsid").value;
  w.password = document.getElementById("wifiPass").value;
  w.ping_target = document.getElementById("wifiPingTarget").value;
  w.iperf_server_ip = document.getElementById("wifiIperfIp").value;
  w.iperf_port = Number(document.getElementById("wifiIperfPort").value || 5201);
  w.iperf_duration_s = Number(document.getElementById("wifiIperfDur").value || 10);
}

function selectWifiSsid(ssid) {
  const el = document.getElementById("wifiSsid");
  if (el) el.value = ssid || "";
  syncWifiCfg();
}

async function refreshWifi() {
  try {
    const st = await api("/api/network/wifi");
    document.getElementById("wifiStatusBox").innerHTML = st.iface
      ? `网卡: <b>${esc(st.iface)}</b> | 已连 SSID: <b class="text-pass">${esc(st.connected_ssid || "未连接")}</b> | 信号: ${esc(st.signal || "-")}% | IP: <b>${esc(st.ip || "-")}</b>`
      : `<span class="text-fail">未检测到 WiFi 网卡</span>`;
  } catch (e) {
    console.error("刷新 WiFi 状态失败:", e);
  }
}

async function scanWifi() {
  document.getElementById("wifiScanBody").innerHTML = `<tr><td colspan="6" class="text-muted">正在扫描周边热点...</td></tr>`;
  try {
    const data = await api("/api/network/wifi/scan");
    const nets = data.networks || [];
    document.getElementById("wifiScanBody").innerHTML = nets.length ? nets.map(n => `
      <tr>
        <td>${n.active ? '<span class="nav-badge badge-pass">已连接</span>' : '-'}</td>
        <td><b>${esc(n.ssid)}</b></td>
        <td>${esc(n.signal)}%</td>
        <td>${esc(n.security || "开放")}</td>
        <td>${esc(n.freq)}</td>
        <td><button class="btn-sm" data-ssid="${esc(n.ssid)}" onclick="selectWifiSsid(this.dataset.ssid)">选择</button></td>
      </tr>
    `).join("") : `<tr><td colspan="6" class="text-muted">未扫描到周边 WiFi 热点</td></tr>`;
  } catch (e) {
    document.getElementById("wifiScanBody").innerHTML = `<tr><td colspan="6" class="text-fail">扫描热点失败: ${esc(e.message)}</td></tr>`;
  }
}

async function connectWifiNow() {
  syncWifiCfg();
  const ssid = (document.getElementById("wifiSsid")?.value || "").trim();
  const password = document.getElementById("wifiPass")?.value || "";
  if (!ssid) return alert("请先填写或选择一个 WiFi SSID！");
  try {
    const res = await api("/api/network/wifi/connect", {
      method: "POST",
      body: JSON.stringify({ ssid, password }),
    });
    alert(res.ok ? `✅ 已连接 ${res.connected_ssid} (IP: ${res.ip})` : `❌ 连接失败: ${res.error}`);
    refreshWifi();
  } catch (e) {
    alert("❌ 连接 WiFi 请求失败: " + e.message);
  }
}

async function pingWifiNow() {
  try {
    const st = await api("/api/network/wifi");
    if (!st.iface) return alert("未检测到 WiFi 网卡");
    const res = await api("/api/network/ping", {
      method: "POST",
      body: JSON.stringify({ iface: st.iface, target: document.getElementById("wifiPingTarget").value, count: 5 }),
    });
    alert((res.passed ? "✅ " : "❌ ") + (res.detail || res.error));
  } catch (e) {
    alert("❌ WiFi Ping 失败: " + e.message);
  }
}

async function runWifiIperf(reverse) {
  syncWifiCfg();
  const serverIp = (document.getElementById("wifiIperfIp")?.value || "").trim();
  const port = Number(document.getElementById("wifiIperfPort")?.value || 5201);
  const dur = Number(document.getElementById("wifiIperfDur")?.value || 10);
  if (!serverIp) return alert("请填写 iperf3 服务端 IP！");
  const box = document.getElementById("wifiIperfResult");
  try {
    const st = await api("/api/network/wifi");
    if (!st.iface) return alert("未检测到 WiFi 网卡");
    box.textContent = "正在执行 WiFi iperf3 打流...";
    const res = await api("/api/network/iperf/client", {
      method: "POST",
      body: JSON.stringify({
        tasks: [{
          iface: st.iface,
          server_ip: serverIp,
          port,
          duration_s: dur,
          parallel: 4,
          protocol: "tcp",
          reverse,
        }],
      }),
    });
    box.innerHTML = `<span class="${res.passed ? 'text-pass' : 'text-fail'}">${esc(res.detail || res.error)}</span>`;
  } catch (e) {
    box.innerHTML = `<span class="text-fail">打流异常: ${esc(e.message)}</span>`;
  }
}

// ==================== 离线环境安装与联网更新 ====================
let envTaskRunning = false;
let latestOnlineDownloadUrl = "";

async function refreshEnvStatus(checkNet = false) {
  try {
    const data = await api(`/api/env/status?net=${checkNet ? 1 : 0}`);
    document.getElementById("verBadge").textContent = "v" + data.app_version;

    if (checkNet && data.network) {
      const nb = document.getElementById("netModeBadge");
      if (data.network.online) {
        nb.className = "nav-badge badge-pass";
        nb.textContent = `已联网 (可更新)`;
      } else {
        nb.className = "nav-badge badge-idle";
        nb.textContent = "纯离线模式";
      }
    }

    const eb = document.getElementById("nav-badge-env");
    if (eb) {
      eb.className = "nav-badge " + (data.summary.all_ready ? "badge-pass" : "badge-fail");
      eb.textContent = `${data.summary.ready}/${data.summary.total}`;
    }

    if (data.deb_info) updateDebFooter(data.deb_info);
    if (data.branding) applyBrandingToUI(data.branding);

    const debLabel = data.deb_info?.installed
      ? `${data.deb_info.package} (${data.deb_info.version})`
      : `v${data.app_version} (${data.deb_info?.status || "绿色目录"})`;

    const kpis = [
      ["当前系统标识", `${data.distro.distro_key} (${data.distro.pretty})`],
      ["上位机 / DEB 包版本", `v${data.app_version} | ${debLabel}`],
      ["网络状态", checkNet ? (data.network.online ? `在线 (${data.network.latency_ms}ms)` : "离线模式（不影响离线安装与测试）") : document.getElementById("netModeBadge").textContent],
      ["环境体检状态", `${data.summary.ready} / ${data.summary.total} 就绪` + (data.summary.missing_required ? ` (缺 ${data.summary.missing_required} 必需项)` : " (全部可用)")],
    ];
    document.getElementById("envKpis").innerHTML = kpis.map(([k, v]) => `
      <div class="kpi"><div class="kpi-label">${esc(k)}</div><div class="kpi-val" style="font-size:13px">${esc(v)}</div></div>
    `).join("");

    // 本地离线包下拉框
    const sel = document.getElementById("offlineBundleSelect");
    const prev = sel.value;
    const bundles = data.offline_bundles || [];
    sel.innerHTML = bundles.length
      ? bundles.map(b => `<option value="${esc(b.name)}">${esc(b.name)} (${b.deb_count} deb, ${b.size_mb}MB)</option>`).join("")
      : `<option value="">(暂无本地离线包，可先在联网机点下方采集)</option>`;
    if (prev && bundles.some(b => b.name === prev)) sel.value = prev;
    else if (data.matched_bundle) sel.value = data.matched_bundle;

    document.getElementById("offlineBundleInfo").textContent = data.matched_bundle
      ? `✅ 已自动匹配当前系统离线包：offline_packages/${data.matched_bundle}`
      : `当前目录中暂未发现完全匹配 ${data.distro.distro_key} 的离线包（已有包：${bundles.map(b => b.name).join(", ") || "无"}）`;

    // 更新源配置回显（仅在未编辑时更新）
    if (checkNet && data.update_config) {
      document.getElementById("updMode").value = data.update_config.update_mode || "http";
      document.getElementById("updManifestUrl").value = data.update_config.manifest_url || "";
    }

    // 后台任务进度条
    const task = data.task || {};
    envTaskRunning = Boolean(task.running);
    const banner = document.getElementById("envTaskBanner");
    if (task.running || (task.message && task.message !== "空闲")) {
      banner.style.display = "block";
      banner.style.borderColor = task.running ? "var(--amber)" : (task.last_ok === false ? "var(--red)" : "var(--green)");
      document.getElementById("envTaskMsg").textContent = task.message;
      document.getElementById("envTaskPct").textContent = `${task.progress || 0}%`;
      document.getElementById("envTaskBar").style.width = `${task.progress || 0}%`;
    } else {
      banner.style.display = "none";
    }

    // 12 项依赖体检表
    document.getElementById("envChecksBody").innerHTML = (data.checks || []).map(c => {
      let badge = `<span class="nav-badge badge-pass">已安装</span>`;
      if (c.status === "FALLBACK") badge = `<span class="nav-badge badge-run">内置兜底可用</span>`;
      else if (c.status === "MISSING") badge = `<span class="nav-badge badge-fail">缺失</span>`;
      return `
        <tr>
          <td class="mono"><b>${esc(c.name)}</b></td>
          <td>${esc(c.module)}</td>
          <td>${badge}</td>
          <td class="text-muted">${esc(c.detail)}</td>
        </tr>
      `;
    }).join("");
  } catch (e) {}
}

async function installOfflineEnv() {
  const bundle = document.getElementById("offlineBundleSelect").value;
  if (!bundle) return alert("当前未选择可用的本地离线包目录！");
  try {
    const res = await api("/api/env/install_offline", { method: "POST", body: JSON.stringify({ bundle }) });
    if (!res.ok) return alert(res.error || "启动失败");
    envTaskRunning = true;
    refreshEnvStatus(false);
  } catch (e) {
    alert("启动离线安装失败: " + e.message);
  }
}

async function collectOfflinePkgs() {
  if (!confirm("将从当前联网系统自动下载全部产测核心 .deb 依赖并保存到 offline_packages/ 目录，是否继续？")) return;
  try {
    const res = await api("/api/env/collect_offline", { method: "POST", body: JSON.stringify({}) });
    if (!res.ok) return alert(res.error || "采集失败");
    envTaskRunning = true;
    refreshEnvStatus(false);
  } catch (e) {
    alert("启动采集失败: " + e.message);
  }
}

async function updateOnlineEnv() {
  try {
    const res = await api("/api/env/update_online", { method: "POST", body: JSON.stringify({}) });
    if (!res.ok) return alert(res.error || "启动失败");
    envTaskRunning = true;
    refreshEnvStatus(false);
  } catch (e) {
    alert("启动在线更新失败: " + e.message);
  }
}

async function saveUpdateCfg() {
  const mode = document.getElementById("updMode").value;
  const url = document.getElementById("updManifestUrl").value.trim();
  try {
    const res = await api("/api/update/config", { method: "POST", body: JSON.stringify({ update_mode: mode, manifest_url: url }) });
    if (res.ok) alert("✅ 更新源配置已保存！");
    else alert("保存失败: " + (res.error || "未知错误"));
  } catch (e) {
    alert("保存更新源失败: " + e.message);
  }
}

async function checkAppUpdate() {
  const mode = document.getElementById("updMode").value;
  const url = document.getElementById("updManifestUrl").value.trim();
  const box = document.getElementById("updateCheckResult");
  box.textContent = "正在联网检查更新...";
  try {
    const res = await api("/api/update/check", { method: "POST", body: JSON.stringify({ update_mode: mode, manifest_url: url }) });
    box.innerHTML = `<span class="${res.has_update ? 'text-pass' : 'text-muted'}">${esc(res.message || "")}${res.changelog ? "\n" + esc(res.changelog) : ""}</span>`;
    latestOnlineDownloadUrl = res.download_url || "";
    document.getElementById("btnApplyOnlineUpdate").style.display = res.has_update ? "inline-block" : "none";
  } catch (e) {
    box.innerHTML = `<span class="text-fail">检查更新失败: ${esc(e.message)}</span>`;
  }
}

async function applyOnlineUpdate() {
  if (!confirm("确认拉取新版本覆盖升级？（您的 profiles/ 机型配置与 logs/ 报告会完整保留）")) return;
  try {
    const res = await api("/api/update/apply", {
      method: "POST",
      body: JSON.stringify({ mode: document.getElementById("updMode").value, download_url: latestOnlineDownloadUrl }),
    });
    alert(res.ok ? `✅ ${res.message}` : `❌ ${res.error || res.message}`);
    refreshEnvStatus(true);
  } catch (e) {
    alert("❌ 拉取更新失败: " + e.message);
  }
}

async function applyLocalTarUpdate() {
  const path = document.getElementById("localUpdateTar").value.trim();
  if (!path) return alert("请先选择本地新版本 .tar.gz 升级包！");
  try {
    const res = await api("/api/update/apply", { method: "POST", body: JSON.stringify({ local_tar: path }) });
    alert(res.ok ? `✅ ${res.message}` : `❌ ${res.error || res.message}`);
    refreshEnvStatus(true);
  } catch (e) {
    alert("❌ 离线升级失败: " + e.message);
  }
}

async function restartTesterServer() {
  if (!confirm("确定要重启上位机服务吗？重启约需 2 秒，随后页面将自动刷新。")) return;
  try {
    await api("/api/update/restart", { method: "POST" });
    setTimeout(() => location.reload(), 2500);
  } catch (e) {
    alert("重启服务请求失败: " + e.message);
  }
}

// ==================== 历史报告 & 黑匣子崩溃取证 & 日志 & 文件浏览器 ====================
async function refreshBlackboxStatus() {
  try {
    const bb = await api("/api/blackbox/status?tail=25");
    const banner = document.getElementById("crashAlertBanner");
    if (banner) {
      if (bb.unclean_detected && bb.latest_forensics) {
        banner.style.display = "block";
        const top = (bb.latest_forensics.findings || [])[0] || {};
        const prevTs = bb.latest_forensics.prev_session?.last_seen_ts || "未知时间";
        const rsn = bb.latest_forensics.reset_reason?.meaning || "";
        document.getElementById("crashAlertSummary").textContent =
          `上次心跳停止于 ${prevTs} | 硬件复位: ${rsn} | 初步研判: ${top.cause || "请查看报告"}`;
      } else {
        banner.style.display = "none";
      }
    }

    const badge = document.getElementById("bbRecBadge");
    if (badge) {
      badge.className = "nav-badge " + (bb.recording ? "badge-pass" : "badge-idle");
      badge.textContent = bb.recording ? `黑匣子记录中 (每${bb.interval_s}s fsync · 已记${bb.sample_count}条)` : "黑匣子未启动";
    }
    const jst = bb.journal_status || {};
    const btnJ = document.getElementById("btnEnableJournal");
    if (btnJ) btnJ.style.display = jst.persistent_enabled ? "none" : "inline-flex";

    const kpiBox = document.getElementById("blackboxKpis");
    if (kpiBox) {
      const rr = bb.reset_reason || {};
      const kpis = [
        ["硬件复位原因 (PMC)", `${rr.raw || "N/A"} · ${(rr.meaning || "").split("—")[0]}`],
        ["系统持久化日志 (journald)", jst.persistent_enabled ? `已开启 (可见 ${jst.boot_count_visible || 0} 次启动)` : "未开启 (建议点击右上开启)"],
        ["上次开机日志 (-b -1)", jst.has_prev_boot_log ? "可用（重启可溯源）" : "暂无历史启动记录"],
        ["最新取证报告", bb.latest_forensics?.report_file || "尚无异常崩溃报告"],
      ];
      kpiBox.innerHTML = kpis.map(([k, v]) => `
        <div class="kpi"><div class="kpi-label">${esc(k)}</div><div class="kpi-val" style="font-size:12px">${esc(v)}</div></div>
      `).join("");
    }

    const fBox = document.getElementById("blackboxFindingsBox");
    const rep = bb.latest_forensics;
    if (fBox) {
      if (rep && (rep.findings || []).length) {
        fBox.innerHTML = rep.findings.map(f => {
          const border = f.severity === "HIGH" ? "var(--red)" : (f.severity === "WARN" ? "var(--amber)" : "var(--accent)");
          return `<div class="sub-strip" style="border-color:${border};flex-direction:column;align-items:flex-start;gap:3px;">
            <div><b>[${esc(f.severity)}] 研判: ${esc(f.cause)}</b> ${rep.report_file ? `<button class="btn-sm" style="margin-left:8px" data-file="${esc(rep.report_file)}" onclick="previewReportFile(this.dataset.file)">👁 预览取证 JSON</button>` : ""}</div>
            <div class="text-muted" style="font-size:12px">建议: ${esc(f.advice)}</div>
          </div>`;
        }).join("");
      } else {
        fBox.innerHTML = `<div class="text-muted" style="font-size:12px">黑匣子正在后台持续同步落盘硬件温度/电压/功耗与运行日志；若压测中途发生意外断电或重启，下次开机将自动抓取硬件复位码、pstore 与 journalctl -b -1 并在此弹出研判报告。</div>`;
      }
    }

    const tbody = document.getElementById("blackboxTelemetryBody");
    const tel = (rep && rep.auto_triggered && (rep.telemetry_before_crash || []).length)
      ? rep.telemetry_before_crash
      : (bb.recent_telemetry || []);
    if (tbody) {
      tbody.innerHTML = tel.length
        ? tel.slice().reverse().map(s => `
          <tr>
            <td class="mono">${esc((s.ts || "").slice(11, 19))}</td>
            <td class="mono">${s.cpu_pct ?? "-"}% / ${s.gpu_pct ?? "-"}%</td>
            <td class="mono" style="color:${(s.max_temp_c || 0) >= 85 ? 'var(--red)' : 'var(--text)'}">${s.max_temp_c != null ? s.max_temp_c + "°C" : "-"}</td>
            <td class="mono">${s.total_power_w != null ? s.total_power_w + "W" : "-"}</td>
            <td class="mono">${s.ram_pct ?? "-"}%</td>
            <td>${esc((s.active_tasks || []).join(", ") || "空闲")}</td>
          </tr>
        `).join("")
        : `<tr><td colspan="6" class="text-muted">暂无遥测记录</td></tr>`;
    }

    const errBox = document.getElementById("blackboxPrevErrBox");
    if (errBox && rep) {
      const blocks = [];
      if ((rep.pstore_ramoops || []).length) {
        blocks.push("=== /sys/fs/pstore (Kernel Panic 残存) ===\n" + rep.pstore_ramoops.map(p => `[${p.file}]\n${p.tail}`).join("\n"));
      }
      if ((rep.prev_boot_errors || []).length) {
        blocks.push("=== journalctl -b -1 严重错误/警告 ===\n" + rep.prev_boot_errors.slice(-40).join("\n"));
      } else if ((rep.prev_boot_tail || []).length) {
        blocks.push("=== journalctl -b -1 关机前尾部轨迹 ===\n" + rep.prev_boot_tail.slice(-30).join("\n"));
      }
      if ((rep.last_reboots || []).length) {
        blocks.push("=== last -x 开关机记录 ===\n" + rep.last_reboots.join("\n"));
      }
      errBox.textContent = blocks.length ? blocks.join("\n\n") : "上次启动暂无可读取的 journalctl -b -1 或 pstore 记录（请确认已开启持久化日志）。";
    }
  } catch (e) {}
}

async function triggerCrashForensics() {
  try {
    const res = await api("/api/blackbox/collect", { method: "POST", body: "{}" });
    if (res.ok) {
      await refreshReports();
      alert("✅ 已完成重启/崩溃取证并保存至 logs/" + (res.report?.report_file || ""));
    } else {
      alert("采集失败: " + (res.error || "未知错误"));
    }
  } catch (e) {
    alert("采集取证失败: " + e.message);
  }
}

async function dismissCrashAlert() {
  try {
    await api("/api/blackbox/dismiss", { method: "POST", body: "{}" });
  } catch (e) {}
  const banner = document.getElementById("crashAlertBanner");
  if (banner) banner.style.display = "none";
}

async function enablePersistentJournal() {
  try {
    const res = await api("/api/blackbox/enable_journal", { method: "POST", body: "{}" });
    if (res.ok) {
      alert("✅ 已开启 systemd 持久化系统日志 (/var/log/journal)！以后发生异常断电重启均可追溯崩溃前系统与内核日志。");
      await refreshBlackboxStatus();
    } else {
      alert("开启失败: " + (res.error || ""));
    }
  } catch (e) {
    alert("开启持久化日志失败: " + e.message);
  }
}

async function previewReportFile(filename) {
  if (!filename) return;
  try {
    const resp = await fetch("/logs/" + encodeURIComponent(filename));
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    const text = await resp.text();
    _setModalWide(true);
    document.getElementById("modalTitle").textContent = `预览日志 / 报告: ${filename}`;
    document.getElementById("modalBody").innerHTML = `
      <div class="row" style="justify-content:space-between;margin-bottom:8px;">
        <span class="text-muted">文件大小: ${(text.length / 1024).toFixed(1)} KB</span>
        <a class="btn btn-primary btn-sm" href="/logs/${encodeURIComponent(filename)}" download="${esc(filename)}">⬇ 下载到本地</a>
      </div>
      <pre class="mono" style="background:var(--code-bg);color:var(--code-fg);border:1px solid var(--border);border-radius:6px;padding:10px;max-height:66vh;overflow:auto;font-size:11.5px;line-height:1.5;white-space:pre-wrap;word-break:break-all;">${esc(text.slice(0, 200000))}${text.length > 200000 ? "\n\n... (文件过大，仅预览前 200KB，请点击右上角下载完整文件)" : ""}</pre>
    `;
    document.getElementById("modalBackdrop").classList.add("open");
  } catch (e) {
    alert("读取报告失败: " + e.message);
  }
}

async function refreshReports() {
  try {
    await refreshBlackboxStatus();
    const data = await api("/api/reports");
    document.getElementById("reportsTableBody").innerHTML = (data.files || []).length
      ? data.files.map(f => `
        <tr>
          <td class="mono">${esc(f.name)}</td>
          <td>${(f.size / 1024).toFixed(1)} KB</td>
          <td>
            <button class="btn-primary btn-sm" data-file="${esc(f.name)}" onclick="previewReportFile(this.dataset.file)">👁 预览</button>
            <a class="btn btn-sm" href="/logs/${encodeURIComponent(f.name)}" download="${esc(f.name)}">⬇ 下载</a>
          </td>
        </tr>
      `).join("")
      : `<tr><td colspan="3" class="text-muted">暂无历史测试报告</td></tr>`;
  } catch (e) {
    console.error("刷新历史报告失败:", e);
  }
}

async function pollLogs() {
  try {
    const data = await api("/api/logs?after=" + logAfterSeq);
    if (!data.items || !data.items.length) return;
    logAfterSeq = data.last_seq;
    const body = document.getElementById("logBody");
    const frag = document.createDocumentFragment();
    for (const item of data.items) {
      const div = document.createElement("div");
      div.className = `log-line log-${item.level}`;
      div.textContent = `[${item.ts}] [${item.level}] [${item.module}] ${item.message}`;
      frag.appendChild(div);
      logTotalLines++;
    }
    body.appendChild(frag);
    document.getElementById("logCount").textContent = `(${logTotalLines} 条)`;
    if (document.getElementById("logAutoScroll").checked) {
      body.scrollTop = body.scrollHeight;
    }
  } catch (e) {}
}

async function clearLogs() {
  try {
    await api("/api/logs/clear", { method: "POST" });
  } catch (e) {}
  document.getElementById("logBody").innerHTML = "";
  logTotalLines = 0;
  document.getElementById("logCount").textContent = "(0 条)";
}

const DEFAULT_LOG_DRAWER_HEIGHT = 235;
let savedLogDrawerHeight = DEFAULT_LOG_DRAWER_HEIGHT;

function _clampLogHeight(h) {
  const maxH = Math.max(200, Math.round(window.innerHeight * 0.72));
  return Math.max(92, Math.min(maxH, Math.round(h)));
}

function initLogDrawerResizer() {
  const drawer = document.getElementById("logDrawer");
  const handle = document.getElementById("logResizer");
  if (!drawer || !handle) return;

  try {
    const raw = Number(localStorage.getItem("jft_log_drawer_height"));
    if (raw >= 92) savedLogDrawerHeight = _clampLogHeight(raw);
  } catch (e) {}
  drawer.style.height = savedLogDrawerHeight + "px";

  let dragging = false;
  let startY = 0;
  let startH = savedLogDrawerHeight;

  const getClientY = (ev) => (ev.touches && ev.touches[0] ? ev.touches[0].clientY : ev.clientY);

  const onStart = (ev) => {
    ev.preventDefault();
    ev.stopPropagation();
    dragging = true;
    startY = getClientY(ev);
    if (drawer.classList.contains("collapsed")) {
      drawer.classList.remove("collapsed");
      startH = 92;
      drawer.style.height = startH + "px";
    } else {
      startH = drawer.getBoundingClientRect().height || savedLogDrawerHeight;
    }
    handle.classList.add("dragging");
    document.body.classList.add("resizing-log-drawer");
  };

  const onMove = (ev) => {
    if (!dragging) return;
    const dy = startY - getClientY(ev);
    const nextH = _clampLogHeight(startH + dy);
    drawer.style.height = nextH + "px";
    savedLogDrawerHeight = nextH;
  };

  const onEnd = () => {
    if (!dragging) return;
    dragging = false;
    handle.classList.remove("dragging");
    document.body.classList.remove("resizing-log-drawer");
    try {
      localStorage.setItem("jft_log_drawer_height", String(savedLogDrawerHeight));
    } catch (e) {}
  };

  handle.addEventListener("mousedown", onStart);
  window.addEventListener("mousemove", onMove);
  window.addEventListener("mouseup", onEnd);

  handle.addEventListener("touchstart", onStart, { passive: false });
  window.addEventListener("touchmove", onMove, { passive: true });
  window.addEventListener("touchend", onEnd);

  // 双击拖拽条快速恢复默认高度
  handle.addEventListener("dblclick", (ev) => {
    ev.stopPropagation();
    drawer.classList.remove("collapsed");
    savedLogDrawerHeight = DEFAULT_LOG_DRAWER_HEIGHT;
    drawer.style.height = DEFAULT_LOG_DRAWER_HEIGHT + "px";
    try {
      localStorage.removeItem("jft_log_drawer_height");
    } catch (e) {}
  });
}

function toggleLogDrawer() {
  const drawer = document.getElementById("logDrawer");
  if (!drawer) return;
  drawer.classList.toggle("collapsed");
  if (!drawer.classList.contains("collapsed")) {
    drawer.style.height = _clampLogHeight(savedLogDrawerHeight) + "px";
  }
}

function _setModalWide(isWide) {
  const m = document.querySelector("#modalBackdrop .modal");
  if (m) m.classList.toggle("modal-wide", Boolean(isWide));
}

async function openFileBrowser(targetInputId, startDir = "") {
  fileTargetInputId = targetInputId;
  _setModalWide(false);
  try {
    await loadFileDir(startDir);
    document.getElementById("modalBackdrop").classList.add("open");
  } catch (e) {
    alert("打开文件浏览器失败: " + e.message);
  }
}

async function loadFileDir(dir) {
  const data = await api("/api/files/browse?dir=" + encodeURIComponent(dir || ""));
  document.getElementById("modalTitle").textContent = `浏览本机文件: ${data.path || "/"}`;
  if (data.ok === false && data.error) {
    document.getElementById("modalBody").innerHTML = `<div class="text-fail" style="padding:10px">${esc(data.error)}</div>`;
    return;
  }
  let html = `<div class="file-row" data-path="${esc(data.parent || "/")}" onclick="loadFileDir(this.dataset.path)"><b>⬆ .. (返回上级目录)</b></div>`;
  html += (data.entries || []).map(e => e.is_dir
    ? `<div class="file-row" data-path="${esc(e.path)}" onclick="loadFileDir(this.dataset.path)"><span>📁 ${esc(e.name)}</span><span class="text-muted">目录</span></div>`
    : `<div class="file-row" data-path="${esc(e.path)}" onclick="pickFile(this.dataset.path)"><span>📄 ${esc(e.name)}</span><span class="text-muted">${(e.size/1024).toFixed(1)} KB</span></div>`
  ).join("");
  document.getElementById("modalBody").innerHTML = html;
}

function pickFile(path) {
  const el = document.getElementById(fileTargetInputId);
  if (el) el.value = path;
  if (fileTargetInputId === "ovAudioFile") syncOverviewAgingCfg();
  if (fileTargetInputId === "audioFilePath") syncAudioCfg();
  closeModal();
}

function closeModal() {
  document.getElementById("modalBackdrop").classList.remove("open");
  _setModalWide(false);
}

// ==================== 型号配置中心（唯一 JSON 格式 · 一页式可视化表单编辑） ====================
function _syncViewsAfterConfigEdit(reRenderConfigTables = false) {
  if (!currentProfile) return;
  const safeCall = (fn) => { try { fn(); } catch (e) { console.error(e); } };
  safeCall(renderProfileHardwareSummary);
  safeCall(syncOverviewAgingInputsFromProfile);
  safeCall(renderGpioSection);
  safeCall(renderSerialSection);
  safeCall(renderSpiSection);
  safeCall(renderI2cConfig);
  safeCall(renderCanSection);
  safeCall(renderUsbConfig);
  safeCall(renderEthConfig);
  safeCall(updateSidebarProfileHints);
  if (reRenderConfigTables) safeCall(renderConfigCenter);
  else {
    safeCall(loadBulkGpioText);
    safeCall(refreshConfigJsonEditor);
  }
}

function _parseChipLine(val) {
  const s = String(val || "").trim();
  if (!s) return [null, null];
  const m = s.match(/(\d+)\s*[:：,\s\/]\s*(\d+)/);
  if (!m) return [null, null];
  return [Number(m[1]), Number(m[2])];
}

function _fmtChipLine(chip, line) {
  if (chip == null || line == null || chip === "" || line === "") return "";
  return `${chip}:${line}`;
}

function toggleBulkGpioPanel() {
  const p = document.getElementById("cfgGpioBulkPanel");
  if (!p) return;
  const show = p.style.display === "none";
  p.style.display = show ? "flex" : "none";
  if (show) loadBulkGpioText();
}

function renderConfigCenter() {
  const tip = document.getElementById("cfgNoModelTip");
  const body = document.getElementById("cfgEditorBody");
  if (!tip || !body) return;
  if (!currentProfile) {
    tip.style.display = "block";
    body.style.display = "none";
    return;
  }
  tip.style.display = "none";
  body.style.display = "block";

  const p = currentProfile;
  p.gpio = p.gpio || { mode: "name", groups: [] };
  p.serial = p.serial || { baudrate: 115200, rs485_level: 0, rs232_level: 1, gpio_mode: "name", rs485_groups: [], rs232_groups: [] };
  p.spi = p.spi || { enabled: true, auto_scan: true, devices: [], speed_hz: 2000000 };
  p.i2c = p.i2c || { oled_addr: "0x3C", oled_buses: [], check_gmsl: false, gmsl_buses: [], oled_text: "TEST PASS" };
  p.can = p.can || { frame_count: 10, timeout_s: 1.0, groups: [], profiles: [] };
  p.usb = p.usb || { expected_usb3_count: 0 };
  p.peripherals = p.peripherals || {};
  p.ethernet = p.ethernet || {};

  // 1. 基本信息
  const editBadge = document.getElementById("cfgEditingBadge");
  if (editBadge) editBadge.textContent = `${p.model || currentProfileId} (${currentProfileId}.json)`;
  const elSer = document.getElementById("cfgModelSeries");
  const elProd = document.getElementById("cfgModelProduct");
  if (elSer) elSer.value = p.series || "";
  if (elProd) elProd.value = p.product || "";
  document.getElementById("cfgModelName").value = p.model || "";
  document.getElementById("cfgModelDesc").value = p.description || "";
  document.getElementById("cfgGpioMode").value = p.gpio.mode || "name";

  // 2. GPIO DI/DO 表
  const gGroups = p.gpio.groups || [];
  document.getElementById("cfgGpioTableBody").innerHTML = gGroups.length ? gGroups.map((g, idx) => `
    <tr>
      <td><input type="checkbox" ${g.enabled !== false ? "checked" : ""} onchange="cfgEditGpio(${idx}, 'enabled', this.checked)"></td>
      <td><b>组 ${idx}</b></td>
      <td><input type="text" value="${esc(g.do_name || "")}" placeholder="如 PQ.04" style="width:86px" onchange="cfgEditGpio(${idx}, 'do_name', this.value)"></td>
      <td><input type="number" value="${g.do_num ?? ""}" placeholder="如 677" style="width:74px" onchange="cfgEditGpio(${idx}, 'do_num', this.value)"></td>
      <td><input type="text" value="${esc(_fmtChipLine(g.do_chip, g.do_line))}" placeholder="如 2:106" style="width:74px" onchange="cfgEditGpio(${idx}, 'do_cl', this.value)"></td>
      <td><input type="text" value="${esc(g.di_name || "")}" placeholder="如 PB.07" style="width:86px" onchange="cfgEditGpio(${idx}, 'di_name', this.value)"></td>
      <td><input type="number" value="${g.di_num ?? ""}" placeholder="如 555" style="width:74px" onchange="cfgEditGpio(${idx}, 'di_num', this.value)"></td>
      <td><input type="text" value="${esc(_fmtChipLine(g.di_chip, g.di_line))}" placeholder="如 1:13" style="width:74px" onchange="cfgEditGpio(${idx}, 'di_cl', this.value)"></td>
      <td><button class="btn-danger btn-sm" onclick="cfgDeleteGpioGroup(${idx})">✕</button></td>
    </tr>
  `).join("") : `<tr><td colspan="9" class="text-muted">暂无 GPIO 组，点击右上角「➕ 添加一组」</td></tr>`;

  // 3. COM 口 (RS485 / RS232)
  document.getElementById("cfgSerialBaud").value = String(p.serial.baudrate || 115200);
  document.getElementById("cfgRs485Level").value = String(p.serial.rs485_level ?? 0);
  document.getElementById("cfgRs232Level").value = String(p.serial.rs232_level ?? 1);
  document.getElementById("cfgSerialGpioMode").value = p.serial.gpio_mode || "name";

  const r485 = p.serial.rs485_groups || [];
  document.getElementById("cfgRs485TableBody").innerHTML = r485.length ? r485.map((g, idx) => `
    <tr>
      <td><input type="checkbox" ${g.enabled !== false ? "checked" : ""} onchange="cfgEditRs485(${idx}, 'enabled', this.checked)"></td>
      <td><input type="text" value="${esc(g.name || "")}" style="width:125px" onchange="cfgEditRs485(${idx}, 'name', this.value)"></td>
      <td><select onchange="cfgEditRs485(${idx}, 'port_a', this.value)">${_portDatalistOptions(g.port_a)}</select></td>
      <td>
        <input type="text" value="${esc(g.gpio_a_name || "")}" placeholder="引脚名" style="width:68px" onchange="cfgEditRs485(${idx}, 'gpio_a_name', this.value)">
        <input type="number" value="${g.gpio_a_num ?? ""}" placeholder="编号" style="width:62px" onchange="cfgEditRs485(${idx}, 'gpio_a_num', this.value)">
      </td>
      <td><select onchange="cfgEditRs485(${idx}, 'port_b', this.value)">${_portDatalistOptions(g.port_b)}</select></td>
      <td>
        <input type="text" value="${esc(g.gpio_b_name || "")}" placeholder="引脚名" style="width:68px" onchange="cfgEditRs485(${idx}, 'gpio_b_name', this.value)">
        <input type="number" value="${g.gpio_b_num ?? ""}" placeholder="编号" style="width:62px" onchange="cfgEditRs485(${idx}, 'gpio_b_num', this.value)">
      </td>
      <td><button class="btn-danger btn-sm" onclick="cfgDeleteRs485Group(${idx})">✕</button></td>
    </tr>
  `).join("") : `<tr><td colspan="7" class="text-muted">未配置 RS485 组，点击右上角「➕ 加485组」</td></tr>`;

  const r232 = p.serial.rs232_groups || [];
  document.getElementById("cfgRs232TableBody").innerHTML = r232.length ? r232.map((g, idx) => `
    <tr>
      <td><input type="checkbox" ${g.enabled !== false ? "checked" : ""} onchange="cfgEditRs232(${idx}, 'enabled', this.checked)"></td>
      <td><input type="text" value="${esc(g.name || "")}" style="width:135px" onchange="cfgEditRs232(${idx}, 'name', this.value)"></td>
      <td><select onchange="cfgEditRs232(${idx}, 'port', this.value)">${_portDatalistOptions(g.port)}</select></td>
      <td>
        <input type="text" value="${esc(g.gpio_name || "")}" placeholder="引脚名" style="width:76px" onchange="cfgEditRs232(${idx}, 'gpio_name', this.value)">
        <input type="number" value="${g.gpio_num ?? ""}" placeholder="编号" style="width:68px" onchange="cfgEditRs232(${idx}, 'gpio_num', this.value)">
      </td>
      <td><button class="btn-danger btn-sm" onclick="cfgDeleteRs232Group(${idx})">✕</button></td>
    </tr>
  `).join("") : `<tr><td colspan="5" class="text-muted">未配置 RS232 组，如需测试点击右上角「➕ 加232组」</td></tr>`;

  // 4. SPI & I2C
  document.getElementById("cfgSpiEnabled").checked = p.spi.enabled !== false;
  document.getElementById("cfgSpiAutoScan").checked = p.spi.auto_scan !== false;
  document.getElementById("cfgSpiSpeedHz").value = p.spi.speed_hz || 2000000;
  document.getElementById("cfgSpiDevices").value = (p.spi.devices || []).join(", ");
  document.getElementById("cfgI2cOledAddr").value = p.i2c.oled_addr || "0x3C";
  document.getElementById("cfgI2cOledBuses").value = (p.i2c.oled_buses || []).join(", ");
  document.getElementById("cfgI2cOledText").value = p.i2c.oled_text || "TEST PASS";
  document.getElementById("cfgI2cCheckGmsl").checked = Boolean(p.i2c.check_gmsl);
  document.getElementById("cfgI2cGmslBuses").value = (p.i2c.gmsl_buses || []).join(", ");

  // 5. USB / 外设 / ETH
  document.getElementById("cfgUsbExpected").value = p.usb.expected_usb3_count ?? 0;
  const elU2 = document.getElementById("cfgUsb2Expected");
  if (elU2) elU2.value = p.usb.expected_usb2_count ?? 0;
  const elUIg = document.getElementById("cfgUsbIgnore");
  if (elUIg) elUIg.value = Array.isArray(p.usb.ignore_keywords) ? p.usb.ignore_keywords.join(", ") : (p.usb.ignore_keywords || "");
  const usbBadge = document.getElementById("cfgUsbFixedBadge");
  if (usbBadge) {
    const fCnt = (p.usb.ports || []).filter(x => x.enabled !== false && x.path).length;
    usbBadge.className = fCnt > 0 ? "nav-badge badge-pass" : "nav-badge badge-idle";
    usbBadge.textContent = fCnt > 0 ? `已绑 ${fCnt} 个固定口` : "数量兜底模式";
  }
  document.getElementById("cfgPerWifi").checked = p.peripherals.expect_wifi !== false;
  document.getElementById("cfgPerNvme").checked = p.peripherals.expect_nvme !== false;
  document.getElementById("cfgPer5g").checked = Boolean(p.peripherals.expect_5g);
  document.getElementById("cfgPer5gKey").value = p.peripherals.modem_5g_keyword || "RM500U-CNV";
  document.getElementById("cfgEthMode").value = (p.ethernet.aging_mode || "tcp").toLowerCase();
  document.getElementById("cfgEthServerIp").value = p.ethernet.iperf_server_ip || "";
  document.getElementById("cfgEthPort").value = p.ethernet.iperf_port || 5201;
  document.getElementById("cfgEthDur").value = p.ethernet.iperf_duration_s || 5;

  // 6 & 7. CAN 分组 & 波特率
  document.getElementById("cfgCanFrameCount").value = p.can.frame_count ?? 10;
  document.getElementById("cfgCanTimeout").value = p.can.timeout_s ?? 1.0;

  const canGrps = p.can.groups || [];
  document.getElementById("cfgCanGroupsBody").innerHTML = canGrps.length ? canGrps.map((g, i) => `
    <tr>
      <td><input type="checkbox" ${g.enabled !== false ? "checked" : ""} onchange="cfgEditCanGroup(${i}, 'enabled', this.checked)"></td>
      <td><input type="text" value="${esc(g.name || "")}" style="width:115px" onchange="cfgEditCanGroup(${i}, 'name', this.value)"></td>
      <td><select onchange="cfgEditCanGroup(${i}, 'tx', this.value)">${_canSelect(g.tx)}</select></td>
      <td><select onchange="cfgEditCanGroup(${i}, 'rx', this.value)">${_canSelect(g.rx)}</select></td>
      <td><button class="btn-danger btn-sm" onclick="cfgDeleteCanGroup(${i})">✕</button></td>
    </tr>
  `).join("") : `<tr><td colspan="5" class="text-muted">暂无 CAN 分组，点击「➕ 添加分组」</td></tr>`;

  const canProfs = p.can.profiles || [];
  document.getElementById("cfgCanProfilesBody").innerHTML = canProfs.length ? canProfs.map((cp, i) => `
    <tr>
      <td><input type="checkbox" ${cp.enabled !== false ? "checked" : ""} onchange="cfgEditCanProfile(${i}, 'enabled', this.checked)"></td>
      <td><input type="text" value="${esc(cp.label || "")}" style="width:105px" onchange="cfgEditCanProfile(${i}, 'label', this.value)"></td>
      <td><input type="checkbox" ${cp.fd ? "checked" : ""} onchange="cfgEditCanProfile(${i}, 'fd', this.checked)"></td>
      <td><input type="number" value="${cp.bitrate}" style="width:82px" onchange="cfgEditCanProfile(${i}, 'bitrate', this.value)"></td>
      <td><input type="number" value="${cp.dbitrate || 0}" ${cp.fd ? "" : "disabled"} style="width:82px" onchange="cfgEditCanProfile(${i}, 'dbitrate', this.value)"></td>
      <td><button class="btn-danger btn-sm" onclick="cfgDeleteCanProfile(${i})">✕</button></td>
    </tr>
  `).join("") : `<tr><td colspan="6" class="text-muted">暂无波特率方案</td></tr>`;

  loadBulkGpioText();
  refreshConfigJsonEditor();
}

function syncQuickModelMeta() {
  if (!currentProfile) return;
  const ser = (document.getElementById("cfgModelSeries")?.value || "").trim();
  const prod = (document.getElementById("cfgModelProduct")?.value || "").trim();
  if (ser) currentProfile.series = ser;
  if (prod) currentProfile.product = prod;
  currentProfile.model = document.getElementById("cfgModelName").value.trim() || currentProfile.model;
  currentProfile.description = document.getElementById("cfgModelDesc").value;
  const editBadge = document.getElementById("cfgEditingBadge");
  if (editBadge) editBadge.textContent = `${currentProfile.model || currentProfileId} (${currentProfileId}.json)`;
  document.getElementById("profileDescText").textContent = `[${currentProfile.model}] ${currentProfile.description || ""}`;
  _syncModelSelectorUI();
  _syncViewsAfterConfigEdit(false);
}

function cfgSetGpioMode(mode) {
  if (!currentProfile) return;
  currentProfile.gpio = currentProfile.gpio || { groups: [] };
  currentProfile.gpio.mode = mode === "number" ? "number" : "name";
  _syncViewsAfterConfigEdit(false);
}

function cfgEditGpio(idx, field, val) {
  if (!currentProfile?.gpio?.groups?.[idx]) return;
  const g = currentProfile.gpio.groups[idx];
  if (field === "enabled") g.enabled = Boolean(val);
  else if (field === "do_num" || field === "di_num") g[field] = val !== "" ? Number(val) : null;
  else if (field === "do_cl") {
    const [c, l] = _parseChipLine(val);
    if (c != null && l != null) { g.do_chip = c; g.do_line = l; } else { delete g.do_chip; delete g.do_line; }
  } else if (field === "di_cl") {
    const [c, l] = _parseChipLine(val);
    if (c != null && l != null) { g.di_chip = c; g.di_line = l; } else { delete g.di_chip; delete g.di_line; }
  } else {
    g[field] = String(val || "").trim();
  }
  _syncViewsAfterConfigEdit(false);
}

function cfgAddGpioGroup() {
  if (!currentProfile) return alert("请先选择或新建一个测试型号！");
  addGpioGroup();
  renderConfigCenter();
}

function cfgRemoveGpioGroup() {
  if (!currentProfile) return alert("请先选择测试型号！");
  removeGpioGroup();
  renderConfigCenter();
}

function cfgDeleteGpioGroup(idx) {
  if (!currentProfile?.gpio?.groups) return;
  if (currentProfile.gpio.groups.length <= 1) return alert("至少保留 1 组 DI/DO");
  currentProfile.gpio.groups.splice(idx, 1);
  currentProfile.gpio.groups.forEach((g, i) => { g.id = i; });
  _syncViewsAfterConfigEdit(true);
}

function cfgSyncSerialMeta() {
  if (!currentProfile) return;
  currentProfile.serial = currentProfile.serial || {};
  currentProfile.serial.baudrate = Number(document.getElementById("cfgSerialBaud").value || 115200);
  currentProfile.serial.rs485_level = Number(document.getElementById("cfgRs485Level").value || 0);
  currentProfile.serial.rs232_level = Number(document.getElementById("cfgRs232Level").value || 1);
  currentProfile.serial.gpio_mode = document.getElementById("cfgSerialGpioMode").value || "name";
  _syncViewsAfterConfigEdit(false);
}

function cfgEditRs485(idx, field, val) {
  if (!currentProfile?.serial?.rs485_groups?.[idx]) return;
  const g = currentProfile.serial.rs485_groups[idx];
  if (field === "enabled") g.enabled = Boolean(val);
  else if (field === "gpio_a_num" || field === "gpio_b_num") g[field] = val !== "" ? Number(val) : null;
  else g[field] = val;
  _syncViewsAfterConfigEdit(false);
}

function cfgDeleteRs485Group(idx) {
  if (!currentProfile?.serial?.rs485_groups) return;
  currentProfile.serial.rs485_groups.splice(idx, 1);
  _syncViewsAfterConfigEdit(true);
}

function cfgAddRs485Group() {
  if (!currentProfile) return alert("请先选择或新建测试型号！");
  addRs485Group();
  renderConfigCenter();
}

function cfgEditRs232(idx, field, val) {
  if (!currentProfile?.serial?.rs232_groups?.[idx]) return;
  const g = currentProfile.serial.rs232_groups[idx];
  if (field === "enabled") g.enabled = Boolean(val);
  else if (field === "gpio_num") g.gpio_num = val !== "" ? Number(val) : null;
  else g[field] = val;
  _syncViewsAfterConfigEdit(false);
}

function cfgDeleteRs232Group(idx) {
  if (!currentProfile?.serial?.rs232_groups) return;
  currentProfile.serial.rs232_groups.splice(idx, 1);
  _syncViewsAfterConfigEdit(true);
}

function cfgAddRs232Group() {
  if (!currentProfile) return alert("请先选择或新建测试型号！");
  addRs232Group();
  renderConfigCenter();
}

function cfgSyncSpiI2c() {
  if (!currentProfile) return;
  currentProfile.spi = currentProfile.spi || {};
  currentProfile.spi.enabled = document.getElementById("cfgSpiEnabled").checked;
  currentProfile.spi.auto_scan = document.getElementById("cfgSpiAutoScan").checked;
  currentProfile.spi.speed_hz = Number(document.getElementById("cfgSpiSpeedHz").value || 2000000);
  currentProfile.spi.devices = document.getElementById("cfgSpiDevices").value.split(/[,，\s]+/).map(s => s.trim()).filter(Boolean);

  currentProfile.i2c = currentProfile.i2c || {};
  currentProfile.i2c.oled_addr = document.getElementById("cfgI2cOledAddr").value.trim() || "0x3C";
  currentProfile.i2c.oled_buses = document.getElementById("cfgI2cOledBuses").value.split(/[,，\s]+/).map(s => s.trim()).filter(x => /^\d+$/.test(x)).map(Number);
  currentProfile.i2c.oled_text = document.getElementById("cfgI2cOledText").value;
  currentProfile.i2c.check_gmsl = document.getElementById("cfgI2cCheckGmsl").checked;
  currentProfile.i2c.gmsl_buses = document.getElementById("cfgI2cGmslBuses").value.split(/[,，\s]+/).map(s => s.trim()).filter(x => /^\d+$/.test(x)).map(Number);
  _syncViewsAfterConfigEdit(false);
}

function cfgSyncUsbPerEth() {
  if (!currentProfile) return;
  currentProfile.usb = currentProfile.usb || {};
  currentProfile.usb.expected_usb3_count = Number(document.getElementById("cfgUsbExpected").value || 0);
  currentProfile.usb.expected_usb2_count = Number(document.getElementById("cfgUsb2Expected")?.value || 0);
  const igRaw = document.getElementById("cfgUsbIgnore")?.value || "";
  currentProfile.usb.ignore_keywords = igRaw.split(/[,，;\s]+/).map(s => s.trim()).filter(Boolean);
  currentProfile.peripherals = currentProfile.peripherals || {};
  currentProfile.peripherals.expect_wifi = document.getElementById("cfgPerWifi").checked;
  currentProfile.peripherals.expect_nvme = document.getElementById("cfgPerNvme").checked;
  currentProfile.peripherals.expect_5g = document.getElementById("cfgPer5g").checked;
  currentProfile.peripherals.modem_5g_keyword = document.getElementById("cfgPer5gKey").value.trim();
  currentProfile.ethernet = currentProfile.ethernet || {};
  currentProfile.ethernet.aging_mode = document.getElementById("cfgEthMode").value || "tcp";
  currentProfile.ethernet.iperf_server_ip = document.getElementById("cfgEthServerIp").value.trim();
  currentProfile.ethernet.iperf_port = Number(document.getElementById("cfgEthPort").value || 5201);
  currentProfile.ethernet.iperf_duration_s = Number(document.getElementById("cfgEthDur").value || 5);
  _syncViewsAfterConfigEdit(false);
}

function cfgSyncCanMeta() {
  if (!currentProfile) return;
  currentProfile.can = currentProfile.can || { groups: [], profiles: [] };
  currentProfile.can.frame_count = Number(document.getElementById("cfgCanFrameCount").value || 10);
  currentProfile.can.timeout_s = Number(document.getElementById("cfgCanTimeout").value || 1.0);
  _syncViewsAfterConfigEdit(false);
}

function cfgEditCanGroup(idx, field, val) {
  if (!currentProfile?.can?.groups?.[idx]) return;
  currentProfile.can.groups[idx][field] = field === "enabled" ? Boolean(val) : val;
  _syncViewsAfterConfigEdit(false);
}

function cfgDeleteCanGroup(idx) {
  if (!currentProfile?.can?.groups) return;
  currentProfile.can.groups.splice(idx, 1);
  _syncViewsAfterConfigEdit(true);
}

function cfgAddCanGroup() {
  if (!currentProfile) return alert("请先选择或新建测试型号！");
  addCanGroup();
  renderConfigCenter();
}

function cfgEditCanProfile(idx, field, val) {
  if (!currentProfile?.can?.profiles?.[idx]) return;
  const p = currentProfile.can.profiles[idx];
  if (field === "enabled" || field === "fd") {
    p[field] = Boolean(val);
    _syncViewsAfterConfigEdit(field === "fd");
  } else if (field === "bitrate" || field === "dbitrate") {
    p[field] = Number(val || 0);
    _syncViewsAfterConfigEdit(false);
  } else {
    p[field] = val;
    _syncViewsAfterConfigEdit(false);
  }
}

function cfgDeleteCanProfile(idx) {
  if (!currentProfile?.can?.profiles) return;
  currentProfile.can.profiles.splice(idx, 1);
  _syncViewsAfterConfigEdit(true);
}

function cfgAddCanProfile() {
  if (!currentProfile) return alert("请先选择或新建测试型号！");
  addCanProfile();
  renderConfigCenter();
}

function quickSetGpioCount(n) {
  if (!currentProfile) return;
  currentProfile.gpio = currentProfile.gpio || { mode: "name", groups: [] };
  const gs = currentProfile.gpio.groups || [];
  while (gs.length < n && gs.length < 8) {
    const id = gs.length;
    gs.push({ id, enabled: true, do_name: `DO.0${id}`, do_num: null, di_name: `DI.0${id}`, di_num: null });
  }
  if (gs.length > n) gs.length = n;
  currentProfile.gpio.groups = gs;
  renderAllFromProfile();
}

function loadBulkGpioText() {
  if (!currentProfile) return;
  const box = document.getElementById("cfgGpioBulkBox");
  if (!box) return;
  const lines = (currentProfile.gpio?.groups || []).map(g => {
    const base = `${g.do_name || ""}, ${g.do_num ?? ""}, ${g.di_name || ""}, ${g.di_num ?? ""}`;
    if (g.do_chip != null && g.do_line != null && g.di_chip != null && g.di_line != null) {
      return `${base}, ${g.do_chip}, ${g.do_line}, ${g.di_chip}, ${g.di_line}`;
    }
    return base;
  });
  box.value = lines.join("\n");
}

function applyBulkGpioText() {
  if (!currentProfile) return;
  const raw = document.getElementById("cfgGpioBulkBox").value;
  const lines = raw.split(/\r?\n/).map(l => l.trim()).filter(Boolean);
  if (!lines.length) return alert("请输入至少一行 GPIO 配置！");
  const groups = [];
  lines.slice(0, 8).forEach((ln, idx) => {
    const parts = ln.split(/[,，\t]+/).map(s => s.trim());
    const item = {
      id: idx,
      enabled: true,
      do_name: parts[0] || `DO.0${idx}`,
      do_num: parts[1] && /^\d+$/.test(parts[1]) ? Number(parts[1]) : null,
      di_name: parts[2] || `DI.0${idx}`,
      di_num: parts[3] && /^\d+$/.test(parts[3]) ? Number(parts[3]) : null,
    };
    if (parts[4] && /^\d+$/.test(parts[4]) && parts[5] && /^\d+$/.test(parts[5])) {
      item.do_chip = Number(parts[4]);
      item.do_line = Number(parts[5]);
    }
    if (parts[6] && /^\d+$/.test(parts[6]) && parts[7] && /^\d+$/.test(parts[7])) {
      item.di_chip = Number(parts[6]);
      item.di_line = Number(parts[7]);
    }
    groups.push(item);
  });
  currentProfile.gpio.groups = groups;
  renderAllFromProfile();
  alert(`✅ 已自动识别并更新为 ${groups.length} 组 GPIO DI/DO！点击「💾 保存」可写入唯一 JSON 文件。`);
}

function refreshConfigJsonEditor() {
  if (!currentProfile) return;
  const el = document.getElementById("cfgJsonTextarea");
  if (!el) return;
  const copy = JSON.parse(JSON.stringify(currentProfile));
  delete copy._id;
  el.value = formatCompactProfileJson(copy);
}

async function copyConfigJson() {
  const el = document.getElementById("cfgJsonTextarea");
  if (!el || !el.value.trim()) return alert("暂无可复制的 JSON 内容！");
  try {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      await navigator.clipboard.writeText(el.value);
    } else {
      el.select();
      document.execCommand("copy");
    }
    alert("✅ 已复制当前型号的紧凑 JSON 配置到剪贴板！");
  } catch (e) {
    alert("复制失败，请手动全选复制: " + e.message);
  }
}

async function applyConfigJsonEditor() {
  if (!currentProfile) return;
  try {
    const rawText = document.getElementById("cfgJsonTextarea").value;
    const res = await api("/api/profiles/import", {
      method: "POST",
      body: JSON.stringify({ content: rawText, filename: (currentProfileId || currentProfile.model || "custom") + ".json" }),
    });
    if (!res.ok) return alert("应用失败: " + (res.error || ""));
    await loadProfileList(res.profile._id);
    const s = res.summary;
    alert(`✅ JSON 配置校验通过（兼容 // 注释）并已自动识别组数！\n型号: ${s.model}\nGPIO: ${s.gpio_count} 组 (${s.gpio_mode})\nRS485: ${s.rs485_count} 组 | RS232: ${s.rs232_count} 组\nSPI: ${s.spi_enabled ? "启用(" + s.spi_device_count + "口)" : "关闭"} | CAN: ${s.can_count} 组`);
  } catch (e) {
    alert("JSON 格式有误，请检查括号或逗号: " + e.message);
  }
}

async function handleImportProfileFile(input) {
  const files = Array.from(input.files || []);
  if (!files.length) return;
  input.value = "";

  // 支持单文件与一次多选批量导入多份 .json 配置文件
  const okList = [];
  const errList = [];
  let lastOkId = "";
  for (const file of files) {
    try {
      const content = await file.text();
      const res = await api("/api/profiles/import", {
        method: "POST",
        body: JSON.stringify({ content, filename: file.name }),
      });
      if (res.ok) {
        lastOkId = res.profile._id;
        okList.push({ file: file.name, profile: res.profile, summary: res.summary });
      } else {
        errList.push(`${file.name}: ${res.error || "未知错误"}`);
      }
    } catch (e) {
      errList.push(`${file.name}: ${e.message}`);
    }
  }

  if (okList.length) {
    await loadProfileList(lastOkId);
  }

  if (files.length === 1 && okList.length === 1) {
    const s = okList[0].summary;
    const p = okList[0].profile;
    alert(
      `✅ 已成功导入配置文件 [${s.model}] (${p._id}.json)！\n` +
      `归类：${p.series || "-"} → ${p.product || "-"}\n\n` +
      `• GPIO DI/DO：自动识别 ${s.gpio_count} 组 (${s.gpio_mode === "number" ? "形式2-内核编号" : "形式1-引脚名"})\n` +
      `• RS485 差分：${s.rs485_count} 组 | RS232 自回环：${s.rs232_count} 组\n` +
      `• SPI：${s.spi_enabled ? "启用 (" + (s.spi_device_count || "自动扫描") + ")" : "未启用"}\n` +
      `• CAN 分组：${s.can_count} 组 | USB：${s.usb_ports_count > 0 ? "固定" + s.usb_ports_count + "口" : ("USB3期望 " + (s.usb3_expected || "不限"))}`
    );
  } else {
    const lines = [];
    if (okList.length) {
      lines.push(`✅ 成功导入 ${okList.length} 份配置文件（已永久保存）：`);
      okList.forEach(it => {
        const s = it.summary;
        lines.push(`  • ${s.model}（GPIO ${s.gpio_count}组 / 485 ${s.rs485_count}组 / CAN ${s.can_count}组）`);
      });
    }
    if (errList.length) {
      lines.push(`\n❌ 导入失败 ${errList.length} 份：`);
      errList.forEach(msg => lines.push(`  • ${msg}`));
    }
    alert(lines.join("\n"));
  }
}

function downloadJsonTemplate() {
  const a = document.createElement("a");
  a.href = "/api/profiles/template";
  a.download = "jetson_model_template.json";
  a.click();
}

const MINIMAL_JSON_EXAMPLE = `{
  // 支持直接保留 // 中文注释导入上位机！
  "model": "N210-A1D2-7.2.1",
  "series": "N系列",
  "product": "N210", // 纯主型号分类名（不含后缀）
  "description": "N210 产测配置示例",
  "gpio": {
    "mode": "name",
    "groups": [
      // ▼ 新增 GPIO 组：复制下面任意一整行，id 顺延
      {"id": 0, "enabled": true, "do_name": "PQ.04", "do_num": 452, "di_name": "PA.01", "di_num": 349},
      {"id": 1, "enabled": true, "do_name": "PN.02", "do_num": 434, "di_name": "PA.02", "di_num": 350}
    ]
  },
  "serial": {
    "baudrate": 115200, "rs485_level": 0, "rs232_level": 1, "gpio_mode": "name",
    "rs485_groups": [
      // ▼ 新增 RS485 组：复制下面一整行
      {"name": "组1 (COM1 <-> COM2)", "enabled": true, "port_a": "/dev/ttyTHS1", "gpio_a_name": "PAA.04", "gpio_a_num": 320, "port_b": "/dev/ttyTHS4", "gpio_b_name": "PBB.01", "gpio_b_num": 325}
    ],
    "rs232_groups": []
  },
  "spi": {"enabled": true, "auto_scan": true, "devices": ["/dev/spidev0.0"], "speed_hz": 2000000, "mode": 0, "sensor": "bme280"},
  "i2c": {"oled_addr": "0x3C", "oled_buses": [], "check_gmsl": false, "gmsl_buses": [], "oled_text": "N210 OK"},
  "can": {
    "groups": [{"name": "组1 (can0 <-> can1)", "enabled": true, "tx": "can0", "rx": "can1"}],
    "profiles": [{"label": "CANFD 1M/5M", "fd": true, "bitrate": 1000000, "dbitrate": 5000000, "enabled": true}]
  },
  "usb": {
    "expected_usb3_count": 4, "expected_usb2_count": 0, "min_speed_mbps": 5000,
    "ignore_keywords": ["RM500", "Bluetooth"],
    "ports": [] // 推荐在 USB 页插满后点「🎯 一键抓取固定口」自动填入
  }
}`;

function openJsonGuideModal() {
  _setModalWide(true);
  document.getElementById("modalTitle").textContent = "📖 型号配置文件 (.json) 填写说明（已支持 // 注释）";
  document.getElementById("modalBody").innerHTML = `
    <div style="display:flex;flex-direction:column;gap:10px;font-size:12.5px;">
      <div class="sub-strip" style="justify-content:space-between;margin:0;">
        <span><b>好消息：</b>已支持直接保留 <span class="mono">// 中文注释</span> 和尾逗号导入！点右侧下载的模板内已标好每项「新增组复制哪一行」。</span>
        <div class="row">
          <button class="btn-sm" onclick="copyMinimalJsonExample()">📋 复制带注释示例</button>
          <button class="btn-primary btn-sm" onclick="downloadJsonTemplate()">⬇ 下载带注释模板</button>
        </div>
      </div>
      <div style="overflow-x:auto;">
        <table>
          <thead><tr><th style="width:92px;">模块</th><th style="width:170px;">核心字段</th><th>填写说明</th></tr></thead>
          <tbody>
            <tr><td><b>纯主型号归类</b></td><td class="mono">model / series / product</td><td>如 <span class="mono">model="N210-A1D2-7.2.1"</span>、<span class="mono">product="N210"</span>；按纯主型号归类，不拆多余后缀文件夹。</td></tr>
            <tr><td><b>GPIO</b></td><td class="mono">mode / groups[]</td><td><span class="mono">mode</span> 填 <span class="mono">"name"</span> 或 <span class="mono">"number"</span>；加组直接复制一整行；Thor 可追加 <span class="mono">do_chip/do_line/di_chip/di_line</span>。</td></tr>
            <tr><td><b>COM 串口</b></td><td class="mono">rs485_groups / rs232_groups</td><td><span class="mono">rs485_level</span> 填 0 或 1；Orin 多为 <span class="mono">/dev/ttyTHS*</span>、Thor 多为 <span class="mono">/dev/ttyAMA*</span>；加组复制一整行。</td></tr>
            <tr><td><b>SPI / I2C</b></td><td class="mono">spi.enabled / oled_buses</td><td>无 SPI 设 <span class="mono">"enabled": false</span>；<span class="mono">oled_buses</span> 写 <span class="mono">[]</span> 全总线自扫；无 GMSL 设 <span class="mono">"check_gmsl": false</span>。</td></tr>
            <tr><td><b>CAN</b></td><td class="mono">groups[] / profiles[]</td><td><span class="mono">tx/rx</span> 填 <span class="mono">can0/can1</span> 或 <span class="mono">can2/can3</span>；加组或加波特率直接复制一整行。</td></tr>
            <tr><td><b>USB 固定口</b></td><td class="mono">ports[] / expected_usb3_count</td><td>推荐在 USB 页插满后点「🎯 一键抓取固定口」自动生成 <span class="mono">ports[]</span>；留空则按 USB3/USB2 数量兜底并排除内部关键词。</td></tr>
          </tbody>
        </table>
      </div>
      <details>
        <summary style="cursor:pointer;color:var(--accent);font-weight:600;user-select:none;">👀 展开查看带 // 注释的最小可导入示例</summary>
        <pre class="mono" style="margin-top:6px;background:var(--code-bg);color:var(--code-fg);border:1px solid var(--border);border-radius:6px;padding:8px;max-height:220px;overflow:auto;font-size:11px;line-height:1.45;">${esc(MINIMAL_JSON_EXAMPLE)}</pre>
      </details>
    </div>
  `;
  document.getElementById("modalBackdrop").classList.add("open");
}

async function copyMinimalJsonExample() {
  try {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      await navigator.clipboard.writeText(MINIMAL_JSON_EXAMPLE);
    } else {
      const ta = document.createElement("textarea");
      ta.value = MINIMAL_JSON_EXAMPLE;
      document.body.appendChild(ta);
      ta.select();
      document.execCommand("copy");
      document.body.removeChild(ta);
    }
    alert("✅ 已复制最小可导入 JSON 示例到剪贴板！");
  } catch (e) {
    alert("复制失败: " + e.message);
  }
}

async function createBlankModelNow() {
  const name = prompt("请输入新型号名称（如 N300-A1）：", "New-Model");
  if (!name || !name.trim()) return;
  try {
    const res = await api("/api/profiles/import", {
      method: "POST",
      body: JSON.stringify({ content: JSON.stringify({ model: name.trim(), description: "新建自定义型号" }), filename: name.trim() + ".json" }),
    });
    if (res.ok) await loadProfileList(res.profile._id);
    else alert("新建失败: " + (res.error || "未知错误"));
  } catch (e) {
    alert("新建型号失败: " + e.message);
  }
}

// ==================== 品牌 Logo / 名称 & DEB 版本号显示 ====================
function updateDebFooter(deb) {
  const el = document.getElementById("footerDebVer");
  if (!el || !deb) return;
  el.textContent = deb.installed ? `${deb.package} (${deb.version})` : `${deb.version} (${deb.status})`;
}

function applyBrandingToUI(b) {
  if (!b) return;
  const title = b.app_title || "Jetson 产测上位机";
  const sub = b.app_subtitle || "";
  const comp = b.company_name || "";
  document.title = title;
  document.getElementById("brandTitle").textContent = title;
  const subEl = document.getElementById("brandSubtitle");
  subEl.textContent = sub;
  subEl.style.display = (b.show_subtitle !== false && sub) ? "block" : "none";
  const logoEl = document.getElementById("brandLogo");
  if (b.logo_path) {
    logoEl.src = b.logo_path;
    const fav = document.getElementById("faviconLink");
    if (fav) fav.href = b.logo_path;
  }
  logoEl.style.display = b.show_logo !== false ? "block" : "none";
  document.getElementById("footerCompany").textContent = comp;

  // 回填编辑框
  const eT = document.getElementById("brandEditTitle");
  if (eT) {
    eT.value = title;
    document.getElementById("brandEditSub").value = sub;
    document.getElementById("brandEditCompany").value = comp;
    document.getElementById("brandEditShowLogo").checked = b.show_logo !== false;
  }
}

async function saveBrandingText() {
  try {
    const res = await api("/api/branding/save", {
      method: "POST",
      body: JSON.stringify({
        app_title: document.getElementById("brandEditTitle").value.trim() || "Jetson 产测上位机",
        app_subtitle: document.getElementById("brandEditSub").value.trim(),
        company_name: document.getElementById("brandEditCompany").value.trim(),
        show_logo: document.getElementById("brandEditShowLogo").checked,
        show_subtitle: Boolean(document.getElementById("brandEditSub").value.trim()),
      }),
    });
    if (res.ok) {
      applyBrandingToUI(res.branding);
      alert("✅ 品牌名称设置已保存并立即生效！");
    } else {
      alert("保存失败: " + (res.error || "未知错误"));
    }
  } catch (e) {
    alert("保存品牌设置失败: " + e.message);
  }
}

function uploadBrandLogo(input) {
  const file = input.files?.[0];
  if (!file) return;
  input.value = "";
  const reader = new FileReader();
  reader.onload = async () => {
    try {
      const res = await api("/api/branding/logo", {
        method: "POST",
        body: JSON.stringify({ data_url: reader.result, filename: file.name }),
      });
      if (res.ok) {
        applyBrandingToUI(res.branding);
        alert("✅ Logo 已上传并立即生效！");
      } else {
        alert("上传失败: " + (res.error || ""));
      }
    } catch (e) {
      alert("上传失败: " + e.message);
    }
  };
  reader.readAsDataURL(file);
}

// ==================== (6) 嵌入式 jtop 实时系统与电压电流监控 ====================
async function refreshJtop() {
  try {
    const d = await api("/api/diag/jtop");
    const cores = d.cpu.cores || [];
    const validFreqs = cores.map(c => c.freq_mhz).filter(x => x != null);
    const avgGhz = validFreqs.length ? (validFreqs.reduce((a, b) => a + b, 0) / validFreqs.length / 1000).toFixed(2) + " GHz" : "-";
    const gpuFreq = d.gpu.cur_mhz != null ? `${d.gpu.cur_mhz} MHz` : "-";
    const fan0 = (d.fans || [])[0];
    const fanTxt = fan0 ? (fan0.rpm != null ? `${fan0.rpm} RPM` : `PWM ${fan0.pwm_pct}%`) : "自动温控";

    const setBar = (id, pct, critColor = "") => {
      const el = document.getElementById(id);
      if (!el) return;
      const v = Math.max(0, Math.min(100, Number(pct) || 0));
      el.style.width = v + "%";
      if (critColor) el.style.background = critColor;
    };

    document.getElementById("jtKpiCpu").textContent = `${d.cpu.total_pct}%`;
    document.getElementById("jtKpiCpuSub").textContent = `${avgGhz} · ${d.cpu.core_count}核`;
    setBar("jtBarCpu", d.cpu.total_pct, d.cpu.total_pct >= 88 ? "var(--red)" : "var(--accent)");

    document.getElementById("jtKpiGpu").textContent = `${d.gpu.util_pct}%`;
    document.getElementById("jtKpiGpuSub").textContent = `${gpuFreq}${d.gpu.temp_c != null ? " · " + d.gpu.temp_c + "°C" : ""}`;
    setBar("jtBarGpu", d.gpu.util_pct, d.gpu.util_pct >= 88 ? "var(--amber)" : "#22d3ee");

    document.getElementById("jtKpiRam").textContent = `${d.memory.ram_pct}%`;
    document.getElementById("jtKpiRamSub").textContent = `${d.memory.ram_used_gb}/${d.memory.ram_total_gb} GB`;
    setBar("jtBarRam", d.memory.ram_pct, "#a78bfa");

    const pwrVal = d.total_power_w != null ? d.total_power_w : 0;
    document.getElementById("jtKpiPwr").textContent = d.total_power_w != null ? `${d.total_power_w} W` : "-";
    document.getElementById("jtKpiPwrSub").textContent = `${d.power_mode} · ${fanTxt}`;
    setBar("jtBarPwr", Math.min(100, pwrVal), pwrVal > 60 ? "var(--amber)" : "var(--green)");

    document.getElementById("jtopLoadText").textContent = `Load: ${d.load_avg} | ${d.ts}`;

    document.getElementById("jtopCpuCoresGrid").innerHTML = cores.map(c => {
      const cls = c.usage_pct >= 90 ? "bar-crit" : (c.usage_pct >= 65 ? "bar-high" : "");
      return `
        <div class="core-box">
          <div class="row" style="justify-content:space-between;font-size:11.5px;">
            <b>${esc(c.name)}</b>
            <span class="mono">${c.usage_pct}%</span>
          </div>
          <div class="bar-track"><div class="bar-fill ${cls}" style="width:${c.usage_pct}%"></div></div>
          <div class="mono text-muted" style="font-size:10.5px;margin-top:3px;">${c.freq_mhz ?? "-"} MHz</div>
        </div>
      `;
    }).join("");

    const rails = d.power_rails || [];
    const rcEl = document.getElementById("jtopRailCount");
    if (rcEl) rcEl.textContent = `${rails.length} 路电源轨`;
    document.getElementById("jtopPowerBody").innerHTML = rails.length
      ? rails.map(r => `
        <tr>
          <td style="font-family:inherit;font-weight:600">${esc(r.channel)}</td>
          <td style="text-align:right">${r.voltage_v != null ? `${r.voltage_v.toFixed(2)}V` : "-"}</td>
          <td style="text-align:right">${r.current_ma != null ? `${r.current_ma}` : "-"}</td>
          <td style="text-align:right;font-weight:700;color:${(r.power_w || 0) > 20 ? 'var(--amber)' : 'var(--green)'}">${r.power_w != null ? `${r.power_w.toFixed(2)}W` : "-"}</td>
        </tr>
      `).join("")
      : `<tr><td colspan="4" class="text-muted">当前平台未暴露 hwmon/INA3221 电压电流节点</td></tr>`;

    const fans = d.fans || [];
    document.getElementById("jtopFansBox").innerHTML = fans.length
      ? fans.map(f => `<span class="chip" style="font-size:11px">🌀 ${esc(f.name)}: ${f.rpm != null ? f.rpm + " RPM" : ""}${f.pwm_pct != null ? f.pwm_pct + "%" : ""}</span>`).join("")
      : `<span class="text-muted" style="font-size:11px">风扇: 自动温控</span>`;

    const thermals = d.thermals || [];
    const pillBox = document.getElementById("jtopThermalPills");
    if (pillBox) {
      pillBox.innerHTML = thermals.map(t => {
        if (t.pmic_dummy) {
          return `<span class="thermal-pill" title="Jetson Orin/Xavier PMIC 硬件固定门限寄存器，非真实过热" style="border-color:var(--border-strong);color:var(--text-muted)">${esc(t.zone)}: ${t.temp_c}°C (门限)</span>`;
        }
        const col = t.temp_c >= 82 ? "var(--red)" : (t.temp_c >= 68 ? "var(--amber)" : "var(--green)");
        return `<span class="thermal-pill" style="border-color:${col};color:${col}">${esc(t.zone)}: ${t.temp_c}°C</span>`;
      }).join("");
    }
  } catch (e) {}
}

// ==================== (7) 智能内核日志诊断 (dmesg -w) ====================
let dmesgLastSeq = 0;
let dmesgDisplayedLines = [];
const DMESG_CAT_NAMES = {
  usb: "USB", net: "网络/PCIe", storage: "存储/5G", bus: "I2C/SPI/CAN", camera: "相机/GPU", power: "电源/温控", system: "系统"
};

function _dmesgQueryUrl(afterSeq) {
  const cat = document.getElementById("dmesgCatFilter")?.value || "all";
  const sev = document.getElementById("dmesgSevFilter")?.value || "all";
  const imp = document.getElementById("dmesgOnlyImportant")?.checked ? "1" : "0";
  const q = document.getElementById("dmesgSearchInput")?.value || "";
  return `/api/diag/dmesg?after=${afterSeq}&category=${encodeURIComponent(cat)}&severity=${encodeURIComponent(sev)}&important=${imp}&q=${encodeURIComponent(q)}`;
}

function _renderDmesgCounts(counts) {
  if (!counts) return;
  const nb = document.getElementById("nav-badge-dmesg");
  if (nb) {
    nb.className = "nav-badge " + (counts.err > 0 ? "badge-fail" : (counts.warn > 0 ? "badge-run" : "badge-pass"));
    nb.textContent = counts.err > 0 ? `${counts.err}错` : (counts.warn > 0 ? `${counts.warn}警` : "正常");
  }
  const bc = counts.by_cat || {};
  const cards = [
    ["🔴 严重错误 (点击筛选)", counts.err, () => { document.getElementById("dmesgSevFilter").value = "ERR"; document.getElementById("dmesgCatFilter").value = "all"; reloadDmesgFull(); }],
    ["🟡 重要警告 (点击筛选)", counts.warn, () => { document.getElementById("dmesgSevFilter").value = "WARN"; document.getElementById("dmesgCatFilter").value = "all"; reloadDmesgFull(); }],
    ["🔌 USB / 🌐 网卡/PCIe 异常", `USB:${bc.usb || 0} · NET:${bc.net || 0}`, () => { document.getElementById("dmesgSevFilter").value = "all"; document.getElementById("dmesgCatFilter").value = (bc.usb || 0) >= (bc.net || 0) ? "usb" : "net"; reloadDmesgFull(); }],
    ["⚙️ 总线(I2C/CAN) / 💾 存储异常", `BUS:${bc.bus || 0} · DISK:${bc.storage || 0}`, () => { document.getElementById("dmesgSevFilter").value = "all"; document.getElementById("dmesgCatFilter").value = (bc.bus || 0) >= (bc.storage || 0) ? "bus" : "storage"; reloadDmesgFull(); }],
  ];
  const box = document.getElementById("dmesgCountKpis");
  box.innerHTML = cards.map(([k, v], idx) => `
    <div class="kpi" style="cursor:pointer" data-dm-idx="${idx}"><div class="kpi-label">${esc(k)}</div><div class="kpi-val">${esc(v)}</div></div>
  `).join("");
  box.querySelectorAll(".kpi").forEach((el, idx) => { el.onclick = cards[idx][2]; });
}

function _appendDmesgItems(items, reset = false) {
  const con = document.getElementById("dmesgConsole");
  if (reset) {
    con.innerHTML = "";
    dmesgDisplayedLines = [];
  }
  if (!items || !items.length) {
    if (reset) con.innerHTML = `<div class="text-muted">当前过滤条件下暂无异常内核日志（可取消勾选「仅看重点告警」查看完整 dmesg 流）</div>`;
    return;
  }
  const frag = document.createDocumentFragment();
  for (const it of items) {
    const div = document.createElement("div");
    div.className = `dmesg-row dmesg-${it.severity}`;
    const tag = `[${it.severity}][${DMESG_CAT_NAMES[it.category] || it.category}]`;
    const lineTxt = `${it.ktime ? "[" + it.ktime + "] " : ""}${tag} ${it.text}`;
    div.textContent = lineTxt;
    frag.appendChild(div);
    dmesgDisplayedLines.push(lineTxt);
  }
  con.appendChild(frag);
  if (document.getElementById("dmesgAutoScroll")?.checked) {
    con.scrollTop = con.scrollHeight;
  }
}

async function reloadDmesgFull() {
  try {
    const data = await api(_dmesgQueryUrl(0));
    dmesgLastSeq = data.last_seq || 0;
    _renderDmesgCounts(data.counts);
    _appendDmesgItems(data.items, true);
  } catch (e) {}
}

async function pollDmesgIncremental() {
  try {
    const data = await api(_dmesgQueryUrl(dmesgLastSeq));
    dmesgLastSeq = data.last_seq || dmesgLastSeq;
    _renderDmesgCounts(data.counts);
    if (data.items && data.items.length) {
      _appendDmesgItems(data.items, false);
    }
  } catch (e) {}
}

async function clearDmesgView() {
  try {
    await api("/api/diag/dmesg/clear", { method: "POST" });
  } catch (e) {}
  dmesgLastSeq = 0;
  _appendDmesgItems([], true);
  reloadDmesgFull();
}

function exportDmesgLog() {
  if (!dmesgDisplayedLines.length) {
    return alert("当前视图暂无可导出的内核日志！");
  }
  const blob = new Blob([dmesgDisplayedLines.join("\n")], { type: "text/plain;charset=utf-8" });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = `jetson_dmesg_${new Date().toISOString().slice(0,19).replace(/[:T]/g, "-")}.log`;
  a.click();
  setTimeout(() => URL.revokeObjectURL(url), 3000);
}

// ==================== (8) PCIe & USB 链路与驱动拓扑 ====================
let lastTopoData = null;
let topoFilter = "all";

function setTopoFilter(f, btn) {
  topoFilter = f;
  document.querySelectorAll("#topoFilterSeg .seg-btn").forEach(b => b.classList.remove("active"));
  if (btn) btn.classList.add("active");
  renderTopology();
}

async function refreshTopology() {
  try {
    lastTopoData = await api("/api/diag/topology");
    renderTopology();
  } catch (e) {}
}

function _matchTopoFilter(item, kind) {
  if (topoFilter === "all") return true;
  if (topoFilter === "issue") return Boolean(item.driver_missing || item.link_downgraded);
  const cat = (item.category || "").toLowerCase();
  if (topoFilter === "net") return cat.includes("wifi") || cat.includes("以太网");
  if (topoFilter === "modem_bt") return cat.includes("5g") || cat.includes("蓝牙");
  if (topoFilter === "storage") return cat.includes("存储") || cat.includes("nvme");
  return true;
}

function renderTopology() {
  if (!lastTopoData) return;
  const pciList = (lastTopoData.pci?.devices || []).filter(d => _matchTopoFilter(d, "pci"));
  const usbList = (lastTopoData.usb?.devices || []).filter(d => _matchTopoFilter(d, "usb"));

  document.getElementById("topoPciBody").innerHTML = pciList.length
    ? pciList.map(d => {
      const drvHtml = d.driver
        ? `<span class="nav-badge badge-pass mono">${esc(d.driver)}</span>`
        : (d.driver_missing ? `<span class="nav-badge badge-fail">⚠ 未绑定驱动</span>` : `<span class="text-muted">-</span>`);
      const lnkHtml = d.lnk_sta !== "-"
        ? `<span class="mono">${esc(d.lnk_cap)} → <b class="${d.link_downgraded ? 'text-fail' : 'text-pass'}">${esc(d.lnk_sta)}</b>${d.link_downgraded ? ' (⚠降速/降宽)' : ''}</span>`
        : `<span class="text-muted">-</span>`;
      return `
        <tr>
          <td class="mono"><b>${esc(d.slot)}</b></td>
          <td><span class="chip">${esc(d.category)}</span></td>
          <td>${esc(d.name)}</td>
          <td>${drvHtml}</td>
          <td>${lnkHtml}</td>
          <td class="mono">${d.nodes.length ? d.nodes.map(n => `<span class="chip chip-3c">${esc(n)}</span>`).join("") : "-"}</td>
        </tr>
      `;
    }).join("")
    : `<tr><td colspan="6" class="text-muted">当前筛选条件下无匹配 PCIe 设备</td></tr>`;

  document.getElementById("topoUsbBody").innerHTML = usbList.length
    ? usbList.map(u => {
      const drvHtml = u.drivers.length
        ? u.drivers.map(dr => `<span class="nav-badge badge-pass mono" style="margin:1px">${esc(dr)}</span>`).join(" ")
        : `<span class="nav-badge badge-fail">⚠ 无驱动</span>`;
      const is3 = Number(u.speed_mbps) >= 5000;
      return `
        <tr>
          <td class="mono"><b>${esc(u.sys_path)}</b> <span class="text-muted">(Bus${u.bus}/Dev${u.dev})</span></td>
          <td><span class="chip">${esc(u.category)}</span></td>
          <td><span class="mono text-muted">${esc(u.vid_pid)}</span> <b>${esc(u.name)}</b></td>
          <td>${drvHtml}<div class="text-muted mono" style="font-size:10.5px">${esc((u.interfaces || []).join(", "))}</div></td>
          <td><span class="nav-badge ${is3 ? 'badge-pass' : 'badge-idle'}">${esc(u.speed_mbps)}M</span> <span class="text-muted">${esc(u.max_power)}</span></td>
          <td class="mono">${u.nodes.length ? u.nodes.map(n => `<span class="chip chip-3c">${esc(n)}</span>`).join("") : "-"}</td>
        </tr>
      `;
    }).join("")
    : `<tr><td colspan="6" class="text-muted">当前筛选条件下无匹配 USB 设备</td></tr>`;

  document.getElementById("rawLspciPre").textContent = lastTopoData.pci?.raw_lspci || "";
  document.getElementById("rawLsusbPre").textContent = (lastTopoData.usb?.raw_tree || "") + "\n\n" + (lastTopoData.usb?.raw_lsusb || "");
}

window.addEventListener("DOMContentLoaded", init);
