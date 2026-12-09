// OpticBench Interactive Web UI

// Automatically attach per-process local session token (from injected <meta>) to all /api/* requests
(function installOpticBenchFetchAuth() {
  const origFetch = window.fetch.bind(window);
  window.fetch = function (input, init) {
    try {
      const url = typeof input === "string" ? input : (input && input.url) || "";
      if (url.startsWith("/api/") || url.startsWith(window.location.origin + "/api/")) {
        const meta = document.querySelector('meta[name="ob-session-token"]');
        const token = meta ? meta.getAttribute("content") : "";
        if (token) {
          const nextInit = Object.assign({}, init || {});
          const headers = new Headers(nextInit.headers || (input instanceof Request ? input.headers : undefined));
          if (!headers.has("X-OpticBench-Token")) {
            headers.set("X-OpticBench-Token", token);
          }
          nextInit.headers = headers;
          return origFetch(input, nextInit);
        }
      }
    } catch (e) {}
    return origFetch(input, init);
  };
})();

// Register built-in Chinese locale for Plotly toolbar (zero external CDN dependency)
const PLOTLY_ZH_CN = {
  moduleType: "locale",
  name: "zh-CN",
  dictionary: {
    "Autoscale": "自动适配坐标",
    "Box Select": "矩形框选",
    "Click to enter Plot title": "点击编辑标题",
    "Click to enter X axis title": "点击编辑 X 轴标题",
    "Click to enter Y axis title": "点击编辑 Y 轴标题",
    "Compare data on hover": "悬停对比同轴数据",
    "Double-click on legend to isolate one trace": "双击图例仅显示该项",
    "Double-click to zoom back out": "双击还原视野",
    "Download plot as a png": "导出为 PNG 图片",
    "Download plot": "下载图表",
    "Lasso Select": "套索选择",
    "Pan": "拖拽平移",
    "Reset": "重置",
    "Reset axes": "复原坐标轴",
    "Reset camera to default": "重置视角",
    "Reset view": "重置视图",
    "Reset views": "重置所有视图",
    "Show closest data on hover": "悬停显示最近数据",
    "Snapshot succeeded": "图片导出成功",
    "Sorry, there was a problem downloading your snapshot!": "图片导出失败",
    "Taking snapshot - this may take a few seconds": "正在导出图片...",
    "Toggle Spike Lines": "切换十字参考线",
    "Toggle show closest data on hover": "切换悬停数据提示",
    "Zoom": "框选放大",
    "Zoom in": "放大视图",
    "Zoom out": "缩小视图",
  },
  format: {
    days: ["星期日", "星期一", "星期二", "星期三", "星期四", "星期五", "星期六"],
    shortDays: ["周日", "周一", "周二", "周三", "周四", "周五", "周六"],
    months: ["一月", "二月", "三月", "四月", "五月", "六月", "七月", "八月", "九月", "十月", "十一月", "十二月"],
    shortMonths: ["1月", "2月", "3月", "4月", "5月", "6月", "7月", "8月", "9月", "10月", "11月", "12月"],
    date: "%Y/%m/%d",
  },
};
if (typeof Plotly !== "undefined" && typeof Plotly.register === "function") {
  Plotly.register(PLOTLY_ZH_CN);
}

const PLOTLY_CONFIG = {
  responsive: true,
  scrollZoom: true,
  displaylogo: false,
  locale: "zh-CN",
  modeBarButtonsToRemove: ["select2d", "lasso2d"],
};

// Zemax-style distinct marker shapes per wavelength so overlapping hits stay distinguishable
const SPOT_WAVE_MARKERS = [
  { symbol: "cross-thin", size: 8.5, lineWidth: 1.5, open: true },
  { symbol: "square-open", size: 6.8, lineWidth: 1.35, open: true },
  { symbol: "triangle-up", size: 4.8, lineWidth: 0, open: false },
  { symbol: "diamond-open", size: 6.5, lineWidth: 1.3, open: true },
  { symbol: "x-thin", size: 7.5, lineWidth: 1.4, open: true },
  { symbol: "circle-open", size: 6.0, lineWidth: 1.3, open: true },
];

const METRIC_META = {
  rms_spot_um: { label: "RMS 弥散斑 (µm)", defaultOn: true },
  bfl_mm: { label: "后截距 / 焦移 (mm)", defaultOn: true },
  strehl: { label: "Strehl 比 (峰值光强)", defaultOn: true },
  field_curvature_t_mm: { label: "子午场曲 T (mm)", defaultOn: false },
  field_curvature_s_mm: { label: "弧矢场曲 S (mm)", defaultOn: false },
  astigmatism_mm: { label: "像散 |T-S| (mm)", defaultOn: false },
  distortion_pct: { label: "畸变 (%)", defaultOn: false },
  mtf_t: { label: "子午 MTF (T)", defaultOn: false },
  mtf_s: { label: "弧矢 MTF (S)", defaultOn: false },
  huygens_main_lobe_um: { label: "惠更斯主瓣半径 (µm)", defaultOn: false },
  wavefront_rms_waves: { label: "波前 RMS (λ)", defaultOn: false },
  wavefront_pv_waves: { label: "波前 PV (λ)", defaultOn: false },
  focal_shift_um: { label: "色焦移范围 (µm)", defaultOn: false },
  encircled_80_um: { label: "80% 包围能量半径 (µm)", defaultOn: false },
  effl_mm: { label: "有效焦距 EFFL (mm)", defaultOn: false },
  relative_illumination: { label: "边缘相对照度", defaultOn: false },
};

const FIDELITY_BADGES = {
  exact_vendor: { text: "厂商真实处方", cls: "bg-emerald-900/70 text-emerald-300 border border-emerald-700/50" },
  user_zmx: { text: "用户导入 ZMX", cls: "bg-sky-900/70 text-sky-300 border border-sky-700/50" },
  paraxial_ideal: { text: "理想近似", cls: "bg-amber-900/70 text-amber-300 border border-amber-700/50" },
  formula_approx: { text: "公式近似", cls: "bg-orange-900/70 text-orange-300 border border-orange-700/50" },
};

let state = {
  presets: [],
  spec: null,
  lastAnalysis: null,
  lastSweepJob: null,
  activeSweepMetric: null,
  sweepPollTimer: null,
  elCounter: 10,
  lastUploadedZmx: null,
  layoutData: null,
  spotData: null,
  metricPacks: [],
  metricResults: [],
  chromMetricsCatalog: [],
  lastChromJob: null,
  chromPollTimer: null,
  activeChromView: null,
};

function waveToColor(um) {
  if (!um) return "#38bdf8";
  const nm = um * 1000;
  if (nm < 430) return "#a855f7"; // violet (405nm)
  if (nm < 475) return "#3b82f6"; // blue (450nm)
  if (nm < 505) return "#06b6d4"; // cyan (488nm)
  if (nm < 565) return "#22c55e"; // green (532nm)
  if (nm < 605) return "#eab308"; // yellow
  if (nm < 645) return "#f97316"; // orange-red
  return "#ef4444";               // deep red (660nm+)
}

const FIELD_COLORS = ["#38bdf8", "#22c55e", "#f59e0b", "#ec4899", "#a855f7", "#ef4444"];

function getPlotOptions() {
  const boxRaw = document.getElementById("optSpotBoxUm")?.value?.trim();
  const boxNum = boxRaw ? Number(boxRaw) : null;
  return {
    layout_rays: Number(document.getElementById("optLayoutRays").value) || 9,
    layout_color: document.getElementById("optLayoutColor").value || "wave",
    layout_fold: false,
    spot_mode: document.getElementById("optSpotMode").value || "scatter",
    spot_pattern: document.getElementById("optSpotPattern")?.value || "hexapolar",
    spot_rings: Number(document.getElementById("optSpotRings").value) || 6,
    spot_density_rays: 201,
    spot_density_scale: document.getElementById("optSpotScale").value || "sqrt",
    spot_ref: document.getElementById("optSpotRef").value || "chief",
    spot_box_um: (boxNum && boxNum > 0) ? boxNum : null,
    field_index: Number(document.getElementById("optSpotField")?.value) || 0,
    enable_wave_layer: false,
  };
}

const FIELD_TYPE_META = {
  angle: { label: "物方视场角", short: "视场角", unit: "°", zemax: "Angle (deg)" },
  object_height: { label: "物高", short: "物高", unit: "mm", zemax: "Object Height (mm)" },
  paraxial_image_height: { label: "近轴像高", short: "近轴像高", unit: "mm", zemax: "Paraxial Image Height (mm)" },
  real_image_height: { label: "实际像高", short: "实际像高", unit: "mm", zemax: "Real Image Height (mm)" },
};

function getFieldTypeInfo(ft) {
  return FIELD_TYPE_META[ft] || FIELD_TYPE_META.angle;
}

function syncSpotFieldSelector() {
  const fields = state.spec?.source?.fields;
  if (!fields) return;
  const fInfo = getFieldTypeInfo(state.spec?.source?.field_type);
  const unit = fInfo.unit;
  const html = fields.map((f, i) => {
    const coord = f.x ? `(${f.x}, ${f.y})${unit}` : `${f.y}${unit}`;
    return `<option value="${i}">视场 ${i + 1} (${fInfo.short}): ${coord}</option>`;
  }).join("");
  ["optSpotField", "chromField"].forEach(id => {
    const sel = document.getElementById(id);
    if (!sel) return;
    const prev = Number(sel.value) || 0;
    sel.innerHTML = html;
    sel.value = String(Math.min(prev, Math.max(0, fields.length - 1)));
  });
}

function updateSourceFieldType(newType) {
  state.spec.source.field_type = newType;
  if (newType === "object_height" && String(state.spec.source.object_distance_mm).toLowerCase() === "inf") {
    state.spec.source.object_distance_mm = 100;
    showWarnings(["已切换为「物高 (mm)」视场：无穷远物距不支持物高视场，已自动将物距设为 100 mm（可自行修改）。"]);
  }
  renderBench();
}

function rerenderLayoutAspect() {
  if (state.layoutData) {
    renderNativeLayoutPlot("layoutPlotly", state.layoutData);
  }
}

function onSpotModeChange() {
  const mode = document.getElementById("optSpotMode").value;
  const isPsf = mode === "psf" || mode === "density";
  document.getElementById("optSpotPattern")?.classList.toggle("hidden", isPsf);
  document.getElementById("optSpotRings")?.classList.toggle("hidden", isPsf);
  document.getElementById("optSpotRef")?.classList.toggle("hidden", isPsf);
  document.getElementById("optSpotScale")?.classList.toggle("hidden", !isPsf);
  document.getElementById("optSpotBoxUm")?.classList.toggle("hidden", !isPsf);
  document.getElementById("btnRebinSpot")?.classList.toggle("hidden", !isPsf);
  refreshNativePlot("spot");
}

function recolorDensityHeatmap() {
  if (state.spotData && (state.spotData.mode === "psf" || state.spotData.mode === "density")) {
    state.spotData.scale = document.getElementById("optSpotScale").value || "sqrt";
    renderNativeSpotPlot("spotPlotly", state.spotData);
  }
}

async function refreshNativePlot(which) {
  if (!state.spec) return;
  showError(null);
  const url = which === "layout" ? "/api/plot-data/layout" : "/api/plot-data/spot";
  const spotBadge = document.getElementById("spotMetaBadge");
  if (which === "spot" && spotBadge) {
    spotBadge.textContent = document.getElementById("optSpotMode")?.value === "psf" ? "惠更斯衍射计算中..." : "光线追迹中...";
  }
  try {
    const r = await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ spec: state.spec, options: getPlotOptions() }),
    });
    const d = await r.json();
    if (!r.ok) throw new Error(d.detail || "数据绘图失败");
    if (which === "layout") {
      state.layoutData = d;
      renderNativeLayoutPlot("layoutPlotly", d);
    } else {
      state.spotData = d;
      renderNativeSpotPlot("spotPlotly", d);
    }
  } catch (e) {
    showError(e.message);
  }
}

function renderNativeLayoutPlot(divId, data) {
  if (!data) return;
  const badge = document.getElementById("layoutProjBadge");
  if (badge && divId === "layoutPlotly") {
    badge.textContent = data.projection_note || "YZ 截面";
    badge.className = data.yz_planar
      ? "badge bg-slate-800 text-sky-300"
      : "badge bg-amber-900/80 text-amber-200 border border-amber-600/60";
  }

  const traces = [];

  // 1. Translucent glass / liquid polygons
  (data.polygons || []).forEach(poly => {
    const isLiq = poly.kind === "liquid";
    traces.push({
      x: poly.z_mm,
      y: poly.y_mm,
      type: "scatter",
      mode: "lines",
      fill: "toself",
      fillcolor: isLiq ? "rgba(6, 182, 212, 0.22)" : "rgba(56, 189, 248, 0.16)",
      line: { color: isLiq ? "rgba(34, 211, 238, 0.55)" : "rgba(125, 211, 252, 0.65)", width: 1 },
      name: `${poly.glass} (${isLiq ? "液体" : "玻璃"})`,
      hoverinfo: "name",
      showlegend: false,
    });
  });

  // 2. Optical surface boundary curves
  (data.surfaces || []).forEach(s => {
    const isIma = s.type === "image";
    traces.push({
      x: s.z_mm,
      y: s.y_mm,
      type: "scatter",
      mode: "lines",
      line: {
        color: isIma ? "#10b981" : (s.is_stop ? "#f59e0b" : "#cbd5e1"),
        width: isIma ? 2 : 1.5,
        dash: isIma ? "dash" : "solid",
      },
      name: isIma ? "像面 IMA" : `S${s.surf_num} ${s.glass_after || ""}`,
      hovertemplate: `S${s.surf_num} (${s.element_id})<br>z=%{x:.3f} mm<br>y=%{y:.3f} mm<extra></extra>`,
      showlegend: false,
    });
  });

  // 3. Meridional rays (grouped cleanly in legend by wave or field)
  const seenLegend = new Set();
  (data.rays || []).forEach(ray => {
    const key = data.color_by === "wave" ? `λ=${Math.round(ray.wave_um * 1000)}nm` : `视场 #${ray.field_idx + 1}`;
    const color = data.color_by === "wave" ? waveToColor(ray.wave_um) : FIELD_COLORS[ray.field_idx % FIELD_COLORS.length];
    const showLeg = !seenLegend.has(key);
    seenLegend.add(key);
    traces.push({
      x: ray.z_mm,
      y: ray.y_mm,
      type: "scatter",
      mode: "lines",
      line: { color, width: 1.2 },
      name: key,
      legendgroup: key,
      showlegend: showLeg,
      hovertemplate: `${key} (Py=${ray.py})<br>z=%{x:.4f} mm<br>y=%{y:.4f} mm<extra></extra>`,
    });
  });

  // Compute clean Z bounds for true 1:1 Zemax-style framing
  let zMin = Infinity, zMax = -Infinity, yMaxAbs = 0;
  (data.surfaces || []).forEach(s => {
    (s.z_mm || []).forEach(z => { if (z < zMin) zMin = z; if (z > zMax) zMax = z; });
    (s.y_mm || []).forEach(y => { if (Math.abs(y) > yMaxAbs) yMaxAbs = Math.abs(y); });
  });
  (data.rays || []).forEach(r => {
    (r.z_mm || []).forEach(z => { if (z < zMin) zMin = z; if (z > zMax) zMax = z; });
    (r.y_mm || []).forEach(y => { if (Math.abs(y) > yMaxAbs) yMaxAbs = Math.abs(y); });
  });
  const zSpan = Number.isFinite(zMax - zMin) && (zMax - zMin) > 1e-6 ? (zMax - zMin) : 100;
  const zPad = zSpan * 0.04;
  const aspectMode = document.getElementById("optLayoutAspect")?.value || "equal";
  const yAxisCfg = {
    title: "高度 Y (mm)",
    gridcolor: "#1e293b",
    zerolinecolor: "#475569",
  };
  if (aspectMode === "equal") {
    yAxisCfg.scaleanchor = "x";
    yAxisCfg.scaleratio = 1;
  }

  const layout = {
    paper_bgcolor: "#020617",
    plot_bgcolor: "#0b1120",
    font: { color: "#cbd5e1", size: 11 },
    margin: { t: 36, r: 16, b: 42, l: 54 },
    xaxis: {
      title: "光轴 Z (mm)",
      gridcolor: "#1e293b",
      zerolinecolor: "#334155",
      range: Number.isFinite(zMin) ? [zMin - zPad, zMax + zPad] : undefined,
    },
    yaxis: yAxisCfg,
    legend: { orientation: "h", y: 1.12, x: 0, bgcolor: "rgba(0,0,0,0)", font: { size: 11 } },
    dragmode: "zoom",
  };
  Plotly.newPlot(divId, traces, layout, PLOTLY_CONFIG);
}

function renderNativeSpotPlot(divId, data) {
  if (!data) return;
  const badge = document.getElementById("spotMetaBadge");
  const footer = document.getElementById("spotFooterNote");
  const traces = [];

  // Determine symmetric square half-width so the spot box matches Zemax's clean 1:1 square
  let maxAbs = 0;
  if (data.mode === "psf" || data.mode === "density") {
    maxAbs = (Number(data.box_um) || 100) / 2.0;
  } else {
    (data.series || []).forEach(s => {
      (s.x_um || []).forEach(v => { if (Math.abs(v) > maxAbs) maxAbs = Math.abs(v); });
      (s.y_um || []).forEach(v => { if (Math.abs(v) > maxAbs) maxAbs = Math.abs(v); });
    });
    if (data.airy_um && data.airy_um > maxAbs) maxAbs = data.airy_um;
    maxAbs = maxAbs > 1e-6 ? maxAbs * 1.14 : 10.0;
  }

  const layout = {
    paper_bgcolor: "#020617",
    plot_bgcolor: "#0b1120",
    font: { color: "#cbd5e1", size: 11 },
    margin: { t: 42, r: 20, b: 42, l: 55 },
    xaxis: {
      title: "X (µm)",
      range: [-maxAbs, maxAbs],
      gridcolor: "#1e293b",
      zerolinecolor: "#475569",
      scaleanchor: "y",
      scaleratio: 1,
      constrain: "domain",
    },
    yaxis: {
      title: "Y (µm)",
      range: [-maxAbs, maxAbs],
      gridcolor: "#1e293b",
      zerolinecolor: "#475569",
      constrain: "domain",
    },
    legend: { orientation: "h", y: 1.14, x: 0, bgcolor: "rgba(0,0,0,0)", font: { size: 11 } },
    dragmode: "zoom",
  };

  const fieldTag = (state.spec?.source?.fields?.length || 1) > 1 ? `视场#${(data.field_idx ?? 0) + 1} · ` : "";

  if (data.mode === "psf" || data.mode === "density") {
    const rawZ = data.z_2d || [];
    const scale = data.scale || "sqrt";
    const mappedZ = rawZ.map(row =>
      row.map(v => {
        const val = Math.max(0, Number(v) || 0);
        if (scale === "log") return Math.log10(1 + val * 100);
        if (scale === "sqrt") return Math.sqrt(val);
        return val;
      })
    );
    traces.push({
      x: data.x_um,
      y: data.y_um,
      z: mappedZ,
      type: "heatmap",
      colorscale: "Inferno",
      zsmooth: data.mode === "psf" ? "best" : false,
      colorbar: { title: scale === "log" ? "log10" : (scale === "sqrt" ? "√I" : "I"), thickness: 12 },
      hovertemplate: "x=%{x:.2f} µm<br>y=%{y:.2f} µm<br>归一化光强=%{z:.3g}<extra></extra>",
    });
    if (badge && divId === "spotPlotly") {
      if (data.mode === "psf") {
        const wNm = data.wave_um ? `λ=${Math.round(data.wave_um * 1000)}nm · ` : "";
        const fwhmTxt = data.fwhm_um != null ? ` · 主瓣FWHM=${data.fwhm_um.toFixed(2)}µm` : "";
        badge.textContent = `${fieldTag}${wNm}框 ${Number(data.box_um).toFixed(1)}µm${fwhmTxt}`;
      } else {
        const oob = data.out_of_box_fraction != null ? ` · 框外 ${(data.out_of_box_fraction * 100).toFixed(1)}%` : "";
        badge.textContent = `${fieldTag}框 ${data.box_um}µm · 格 ${data.bin_size_um}µm${oob}`;
      }
    }
  } else {
    const totalPts = (data.series || []).reduce((acc, s) => acc + (s.x_um?.length || 0), 0);
    // Use crisp SVG scatter for <=4000 pts so Zemax-style open symbols (+, □, △) render razor-sharp
    const traceType = totalPts <= 4000 ? "scatter" : "scattergl";
    (data.series || []).forEach((s, idx) => {
      const col = waveToColor(s.wave_um);
      const sym = SPOT_WAVE_MARKERS[idx % SPOT_WAVE_MARKERS.length];
      const markerCfg = traceType === "scatter"
        ? {
            symbol: sym.symbol,
            size: sym.size,
            color: col,
            opacity: 0.9,
            line: sym.lineWidth > 0 ? { color: col, width: sym.lineWidth } : { width: 0 },
          }
        : { color: col, size: 3.5, opacity: 0.85 };
      traces.push({
        x: s.x_um,
        y: s.y_um,
        type: traceType,
        mode: "markers",
        marker: markerCfg,
        name: `${Math.round(s.wave_um * 1000)}nm (${s.rms_um != null ? s.rms_um.toFixed(1) : "?"}µm)`,
        hovertemplate: `${Math.round(s.wave_um * 1000)}nm<br>x=%{x:.2f} µm<br>y=%{y:.2f} µm<extra></extra>`,
      });
    });
    if (badge && divId === "spotPlotly") {
      const pat = data.pattern === "grid" ? "网格" : "六角";
      const failPct = data.unknown_fail_fraction != null && data.unknown_fail_fraction > 0
        ? ` · 未追通 ${(data.unknown_fail_fraction * 100).toFixed(1)}%`
        : "";
      const decNote = data.display_decimated ? " · 显示抽稀" : "";
      badge.textContent = `${fieldTag}${pat} ${data.total_valid}/${data.total_launched} 线${failPct}${decNote}`;
    }
  }

  // Overlay Airy disk ONLY when physically applicable (never for axicon / afocal!)
  if (data.airy_um && data.airy_um > 0) {
    const th = Array.from({ length: 73 }, (_, i) => (i * 2 * Math.PI) / 72);
    traces.push({
      x: th.map(t => data.airy_um * Math.cos(t)),
      y: th.map(t => data.airy_um * Math.sin(t)),
      type: "scatter",
      mode: "lines",
      line: { color: "#f8fafc", width: 1.2, dash: "dot" },
      name: `艾里圆 r=${data.airy_um.toFixed(2)}µm`,
      hoverinfo: "name",
    });
  }

  // Show Airy applicability note cleanly below the plot canvas (never colliding with legend!)
  if (footer && divId === "spotPlotly") {
    if (data.airy_note) {
      footer.textContent = `ℹ ${data.airy_note}`;
      footer.classList.remove("hidden");
    } else {
      footer.textContent = "";
      footer.classList.add("hidden");
    }
  }

  Plotly.newPlot(divId, traces, layout, PLOTLY_CONFIG);
}

function openFullscreenNative(which) {
  document.getElementById("fullscreenPlotModal").classList.remove("hidden");
  document.getElementById("fsPlotTitle").textContent = which === "layout" ? "2D 光路追迹（全屏数据空间交互）" : "点列图 / 光斑密度热图（全屏数据空间交互）";
  setTimeout(() => {
    if (which === "layout" && state.layoutData) renderNativeLayoutPlot("fsPlotly", state.layoutData);
    else if (which === "spot" && state.spotData) renderNativeSpotPlot("fsPlotly", state.spotData);
  }, 50);
}

function closeFullscreenPlot() {
  document.getElementById("fullscreenPlotModal").classList.add("hidden");
  Plotly.purge("fsPlotly");
}

async function init() {
  loadAiConfig();
  await Promise.all([pollHealth(), loadMetricPacks(), loadChromMetricsCatalog(), loadPresets(), loadLocalUpdateStatus()]);
  syncChromRangeFromSource();
  setInterval(pollHealth, 5000);
}

let _lastKnownInstanceId = null;

async function pollHealth() {
  try {
    const r = await fetch("/api/health");
    const d = await r.json();
    if (d && d.instance_id) _lastKnownInstanceId = d.instance_id;
    const dot = document.getElementById("engineDot");
    const txt = document.getElementById("engineStatusText");
    if (d.lensbench_scanning) {
      dot.className = "w-2 h-2 rounded-full bg-sky-400 animate-pulse";
      txt.textContent = "正在扫描本机 lb.exe...";
      txt.title = "正在自动检索本地磁盘查找 LensBench (lb.exe)";
    } else if (d.engine_ready) {
      dot.className = "w-2 h-2 rounded-full bg-emerald-400";
      txt.textContent = `LensBench ${d.server_info?.version || ""} 就绪`;
      txt.title = `LensBench 常驻引擎已就绪（路径：${d.lensbench_exe || "—"}，点击可重新扫描或修改）`;
    } else if (d.engine_warming) {
      dot.className = "w-2 h-2 rounded-full bg-amber-400 animate-pulse";
      const secs = Math.round(Number(d.engine_warmup_elapsed_s || 0));
      txt.textContent = secs > 0 ? `LensBench 冷启动预热中 (${secs}s)` : "LensBench 冷启动预热中...";
      txt.title = `LensBench 首次冷启动约需 30~45 秒（路径：${d.lensbench_exe || "—"}）`;
    } else if (!d.lensbench_exists) {
      dot.className = "w-2 h-2 rounded-full bg-rose-500";
      txt.textContent = "未找到 lb.exe（点击扫描）";
      txt.title = "未在本机定位到 LensBench (lb.exe)，点击此按钮自动扫描整机或手动指定路径";
    } else if (d.lensbench_breaker_open) {
      dot.className = "w-2 h-2 rounded-full bg-rose-500";
      txt.textContent = "LensBench 离线（点击排查）";
      txt.title = d.lensbench_breaker_reason || "LensBench 当前不可用，点击检查路径或重新扫描";
    } else {
      dot.className = "w-2 h-2 rounded-full bg-amber-400 animate-pulse";
      txt.textContent = "LensBench 后台预热中...";
      txt.title = d.lensbench_exe ? `路径：${d.lensbench_exe}` : "";
    }
    if (typeof d.zemax_enabled === "boolean") {
      applyZemaxFeatureUI({
        enabled: d.zemax_enabled,
        installed: !!d.zemax_installed,
        detected_path: d.zemax_detected_path || null,
        env_override: d.zemax_env_override ?? null,
        source: d.zemax_source || "auto",
      });
    }
    const zDot = document.getElementById("zemaxTabDot");
    if (zDot) {
      zDot.className = d.zemax_connected
        ? "w-2 h-2 rounded-full bg-emerald-400"
        : "w-2 h-2 rounded-full bg-slate-500";
    }
    const cat = d.catalog || {};
    document.getElementById("catalogCountText").textContent = `现货库 ${(cat.supported || 0).toLocaleString()} 件`;
    // Populate vendor filter once
    const vSel = document.getElementById("catVendor");
    if (vSel.options.length <= 1 && Array.isArray(cat.vendors)) {
      cat.vendors.forEach(v => {
        const opt = document.createElement("option");
        opt.value = v.vendor;
        opt.textContent = `${v.vendor} (${v.supported})`;
        vSel.appendChild(opt);
      });
    }
  } catch (e) {
    document.getElementById("engineStatusText").textContent = "后端连接中...";
  }
}

async function loadPresets() {
  const r = await fetch("/api/presets");
  const d = await r.json();
  state.presets = d.presets || [];
  const sel = document.getElementById("presetSelect");
  sel.innerHTML = "";
  state.presets.forEach((p, idx) => {
    const opt = document.createElement("option");
    opt.value = idx;
    opt.textContent = p.label;
    sel.appendChild(opt);
  });
  if (state.presets.length > 0) {
    state.spec = structuredClone(state.presets[1]?.spec || state.presets[0].spec);
    sel.value = state.presets.length > 1 ? "1" : "0";
    renderBench();
    refreshAllSweepAxes();
  }
}

function loadSelectedPreset() {
  const idx = Number(document.getElementById("presetSelect").value);
  if (state.presets[idx]) {
    state.spec = structuredClone(state.presets[idx].spec);
    renderBench();
    refreshAllSweepAxes();
    syncChromRangeFromSource();
  }
}

function renderBench() {
  const track = document.getElementById("benchTrack");
  track.innerHTML = "";
  const spec = state.spec;
  if (!spec) return;

  // 1. Source Card
  const src = spec.source;
  const srcDiv = document.createElement("div");
  srcDiv.className = "min-w-[240px] max-w-[260px] card-sub p-3 flex flex-col gap-2 border-sky-700/60 shrink-0";
  srcDiv.innerHTML = `
    <div class="flex items-center justify-between">
      <span class="font-semibold text-xs text-sky-300">☀ 光源 (Source)</span>
      <span class="badge bg-sky-900/70 text-sky-200">起点</span>
    </div>
    <div class="space-y-1.5 text-xs">
      <div>
        <label class="text-[11px] text-slate-400">波长 (µm，逗号分隔多波长)</label>
        <input class="inp w-full" value="${src.wavelengths_um.join(", ")}" onchange="updateSourceWaves(this.value)" />
      </div>
      <div class="grid grid-cols-2 gap-1.5">
        <div>
          <label class="text-[11px] text-slate-400">孔径类型</label>
          <select class="inp w-full" onchange="state.spec.source.aperture_type=this.value; renderBench()">
            ${["EPD", "NA", "FNO", "float"].map(t => `<option value="${t}" ${src.aperture_type === t ? "selected" : ""}>${t}</option>`).join("")}
          </select>
        </div>
        <div>
          <label class="text-[11px] text-slate-400">孔径值</label>
          <input type="number" step="any" class="inp w-full" value="${src.aperture_value}" onchange="state.spec.source.aperture_value=Number(this.value)" />
        </div>
      </div>
      <div class="grid grid-cols-2 gap-1.5">
        <div>
          <label class="text-[11px] text-slate-400">物距 (mm 或 inf)</label>
          <input class="inp w-full" value="${src.object_distance_mm}" onchange="state.spec.source.object_distance_mm = this.value.trim().toLowerCase()==='inf' ? 'inf' : Number(this.value); renderBench()" />
        </div>
        <div>
          <label class="text-[11px] text-slate-400">视场类型 (Zemax)</label>
          <select class="inp w-full" onchange="updateSourceFieldType(this.value)" title="Zemax 视场定义方式：物方视场角(°)、物高(mm)、近轴像高(mm)、实际像高(mm)">
            ${Object.entries(FIELD_TYPE_META).map(([k, info]) => `<option value="${k}" ${(src.field_type || "angle") === k ? "selected" : ""}>${info.short} (${info.unit})</option>`).join("")}
          </select>
        </div>
      </div>
      <div>
        <label class="text-[11px] text-slate-400">${getFieldTypeInfo(src.field_type).label} Y (${getFieldTypeInfo(src.field_type).unit}，逗号分隔多视场)</label>
        <input class="inp w-full" value="${src.fields.map(f => f.y).join(", ")}" onchange="updateSourceFields(this.value)" />
      </div>
      <div class="flex items-center gap-3 pt-1 text-[11px] text-slate-300">
        <label class="flex items-center gap-1 cursor-pointer">
          <input type="checkbox" ${src.afocal_image ? "checked" : ""} onchange="state.spec.source.afocal_image=this.checked" /> 无焦像方
        </label>
        <label class="flex items-center gap-1 cursor-pointer">
          <input type="checkbox" ${src.telecentric ? "checked" : ""} onchange="state.spec.source.telecentric=this.checked" /> 物方远心
        </label>
      </div>
    </div>
  `;
  track.appendChild(srcDiv);

  // 2. Element Cards
  spec.elements.forEach((el, idx) => {
    const arrow = document.createElement("div");
    arrow.className = "flex flex-col items-center justify-center shrink-0 w-16 gap-1";
    arrow.innerHTML = `
      <span class="text-[10px] text-slate-400">${idx === 0 ? "前距" : "空气隙"}</span>
      <input type="number" step="any" class="inp w-14 text-center text-[11px] py-0.5" value="${el.spacing_before_mm}"
        onchange="state.spec.elements[${idx}].spacing_before_mm=Number(this.value)" />
      <span class="text-slate-500 text-sm">──▶</span>
    `;
    track.appendChild(arrow);

    const fb = FIDELITY_BADGES[el.fidelity] || FIDELITY_BADGES.formula_approx;
    const pose = el.pose || { dx_mm: 0, dy_mm: 0, tx_deg: 0, ty_deg: 0, tz_deg: 0, order: "decenter_then_tilt", pivot: "element_center" };
    el.pose = pose;
    const hasPose = Math.abs(pose.dx_mm) + Math.abs(pose.dy_mm) + Math.abs(pose.tx_deg) + Math.abs(pose.ty_deg) > 1e-9;

    const card = document.createElement("div");
    card.className = "min-w-[235px] max-w-[255px] card-sub p-3 flex flex-col gap-2 shrink-0";
    card.innerHTML = `
      <div class="flex items-start justify-between gap-1">
        <div class="text-xs font-semibold text-slate-100 leading-snug line-clamp-2" title="${escapeHtml(el.name)}">${idx + 1}. ${escapeHtml(el.name)}</div>
        <button onclick="removeElement(${idx})" class="text-slate-500 hover:text-red-400 text-xs shrink-0" title="删除">✕</button>
      </div>
      <div class="flex flex-wrap items-center gap-1">
        <span class="badge ${fb.cls}">${fb.text}</span>
        ${el.flipped ? '<span class="badge bg-sky-900/70 text-sky-200">已翻转</span>' : ""}
        ${hasPose ? '<span class="badge bg-amber-900/70 text-amber-200">含偏心/倾斜</span>' : ""}
      </div>
      <div class="flex items-center gap-1.5 text-[11px]">
        <button onclick="toggleFlip(${idx})" class="btn btn-ghost py-1 px-2 text-[11px] flex-1">⇄ 翻转</button>
        <button onclick="moveElement(${idx}, -1)" class="btn btn-ghost py-1 px-2 text-[11px]" ${idx === 0 ? "disabled" : ""}>←</button>
        <button onclick="moveElement(${idx}, 1)" class="btn btn-ghost py-1 px-2 text-[11px]" ${idx === spec.elements.length - 1 ? "disabled" : ""}>→</button>
        <label class="flex items-center gap-1 text-slate-300 ml-1 cursor-pointer">
          <input type="checkbox" ${el.is_stop ? "checked" : ""} onchange="setStop(${idx}, this.checked)" /> 光阑
        </label>
      </div>
      <details class="text-[11px] bg-slate-900/70 rounded p-1.5 border border-slate-800" ${hasPose ? "open" : ""}>
        <summary class="cursor-pointer text-slate-400">偏心 / 倾斜位姿设置</summary>
        <div class="grid grid-cols-2 gap-1.5 mt-1.5">
          <div><label class="text-[10px] text-slate-500">dx (mm)</label><input type="number" step="0.05" class="inp w-full py-0.5 text-xs" value="${pose.dx_mm}" onchange="state.spec.elements[${idx}].pose.dx_mm=Number(this.value)" /></div>
          <div><label class="text-[10px] text-slate-500">dy (mm)</label><input type="number" step="0.05" class="inp w-full py-0.5 text-xs" value="${pose.dy_mm}" onchange="state.spec.elements[${idx}].pose.dy_mm=Number(this.value)" /></div>
          <div><label class="text-[10px] text-slate-500">tx (°)</label><input type="number" step="0.1" class="inp w-full py-0.5 text-xs" value="${pose.tx_deg}" onchange="state.spec.elements[${idx}].pose.tx_deg=Number(this.value)" /></div>
          <div><label class="text-[10px] text-slate-500">ty (°)</label><input type="number" step="0.1" class="inp w-full py-0.5 text-xs" value="${pose.ty_deg}" onchange="state.spec.elements[${idx}].pose.ty_deg=Number(this.value)" /></div>
        </div>
      </details>
    `;
    track.appendChild(card);
  });

  // Arrow to Chamber / Image Plane
  const endArrow = document.createElement("div");
  endArrow.className = "flex flex-col items-center justify-center shrink-0 w-10 text-slate-500";
  endArrow.innerHTML = `<span class="text-sm">──▶</span>`;
  track.appendChild(endArrow);

  // 3. Imaging Environment & Image Plane Card (Star Feature!)
  const ip = spec.image_plane;
  const ch = ip.chamber || { mode: "air", air_gap_before_mm: 20, wall: { material: "SILICA", thickness_mm: 1, tilt_x_deg: 0, tilt_y_deg: 0 }, medium: "WATER", depth_in_medium_mm: 5 };
  ip.chamber = ch;
  if (!ch.wall) ch.wall = { material: "SILICA", thickness_mm: 1, tilt_x_deg: 0, tilt_y_deg: 0 };

  const ipDiv = document.createElement("div");
  ipDiv.className = "min-w-[285px] max-w-[310px] card-sub p-3 flex flex-col gap-2 border-emerald-700/60 shrink-0";
  ipDiv.innerHTML = `
    <div class="flex items-center justify-between">
      <span class="font-semibold text-xs text-emerald-300">🧪 成像环境与像面</span>
      <span class="badge bg-emerald-900/70 text-emerald-200">终点</span>
    </div>
    <div class="grid grid-cols-3 gap-1 text-[11px]">
      <button onclick="setChamberMode('air')" class="py-1 rounded ${ch.mode === "air" ? "bg-emerald-600 text-white" : "bg-slate-800 text-slate-300"}">空气</button>
      <button onclick="setChamberMode('dish_liquid')" class="py-1 rounded ${ch.mode === "dish_liquid" ? "bg-emerald-600 text-white" : "bg-slate-800 text-slate-300"}">皿+溶液</button>
      <button onclick="setChamberMode('immersion')" class="py-1 rounded ${ch.mode === "immersion" ? "bg-emerald-600 text-white" : "bg-slate-800 text-slate-300"}">直接液浸</button>
    </div>

    ${ch.mode === "air" ? `
      <div class="space-y-1.5 text-xs">
        <div class="flex items-center justify-between">
          <label class="flex items-center gap-1.5 cursor-pointer text-slate-200">
            <input type="checkbox" ${ip.auto_focus ? "checked" : ""} onchange="state.spec.image_plane.auto_focus=this.checked; renderBench()" /> 自动找最佳焦点
          </label>
        </div>
        ${!ip.auto_focus ? `
          <div>
            <label class="text-[11px] text-slate-400">像面距离 (mm)</label>
            <input type="number" step="any" class="inp w-full" value="${ip.distance_mm}" onchange="state.spec.image_plane.distance_mm=Number(this.value)" />
          </div>
        ` : ""}
      </div>
    ` : ""}

    ${ch.mode === "dish_liquid" ? `
      <div class="space-y-1.5 text-xs">
        <div class="grid grid-cols-2 gap-1.5">
          <div>
            <label class="text-[11px] text-slate-400">池前空气距 (mm)</label>
            <input type="number" step="any" class="inp w-full" value="${ch.air_gap_before_mm}" onchange="state.spec.image_plane.chamber.air_gap_before_mm=Number(this.value)" />
          </div>
          <div>
            <label class="text-[11px] text-slate-400">皿壁厚度 (mm)</label>
            <input type="number" step="0.05" class="inp w-full" value="${ch.wall.thickness_mm}" onchange="state.spec.image_plane.chamber.wall.thickness_mm=Number(this.value)" />
          </div>
        </div>
        <div class="grid grid-cols-2 gap-1.5">
          <div>
            <label class="text-[11px] text-slate-400">皿壁/窗片材料</label>
            <select class="inp w-full" onchange="state.spec.image_plane.chamber.wall.material=this.value; renderBench()">
              ${[
                ["SILICA", "熔石英 (SILICA)"],
                ["N-BK7", "N-BK7 玻璃"],
                ["POLYSTYR", "聚苯乙烯培养皿"],
                ["PMMA", "亚克力 (PMMA)"],
                ["FEP", "FEP 薄膜 (n≈1.344)"],
                ["custom", "自定义折射率"],
              ].map(([v, l]) => `<option value="${v}" ${ch.wall.material === v ? "selected" : ""}>${l}</option>`).join("")}
            </select>
          </div>
          <div>
            <label class="text-[11px] text-slate-400">内部溶液介质</label>
            <select class="inp w-full" onchange="state.spec.image_plane.chamber.medium=this.value; renderBench()">
              ${[
                ["WATER", "水 / PBS (1.333)"],
                ["GLYCEROL", "甘油 (1.471)"],
                ["CARGILLE_TYPE_FF", "荧光浸油 FF (1.479)"],
                ["CARGILLE_TYPE_A", "浸油 Type A (1.515)"],
                ["custom", "自定义溶液 n"],
              ].map(([v, l]) => `<option value="${v}" ${ch.medium === v ? "selected" : ""}>${l}</option>`).join("")}
            </select>
          </div>
        </div>
        ${ch.medium === "custom" ? `
          <div class="grid grid-cols-2 gap-1.5">
            <div><label class="text-[11px] text-slate-400">溶液折射率 nd</label><input type="number" step="0.005" class="inp w-full" value="${ch.custom_medium_nd || 1.45}" onchange="state.spec.image_plane.chamber.custom_medium_nd=Number(this.value)" /></div>
            <div><label class="text-[11px] text-slate-400">阿贝数 vd(可选)</label><input type="number" step="1" class="inp w-full" value="${ch.custom_medium_vd || ""}" onchange="state.spec.image_plane.chamber.custom_medium_vd=this.value?Number(this.value):null" /></div>
          </div>
        ` : ""}
        <div class="grid grid-cols-2 gap-1.5">
          <div><label class="text-[11px] text-slate-400">皿壁倾斜 tx (°)</label><input type="number" step="0.2" class="inp w-full" value="${ch.wall.tilt_x_deg || 0}" onchange="state.spec.image_plane.chamber.wall.tilt_x_deg=Number(this.value)" /></div>
          <div><label class="text-[11px] text-slate-400">皿壁倾斜 ty (°)</label><input type="number" step="0.2" class="inp w-full" value="${ch.wall.tilt_y_deg || 0}" onchange="state.spec.image_plane.chamber.wall.tilt_y_deg=Number(this.value)" /></div>
        </div>
        <div class="flex items-center justify-between pt-1">
          <label class="flex items-center gap-1 cursor-pointer text-slate-200 text-[11px]">
            <input type="checkbox" ${ip.auto_focus ? "checked" : ""} onchange="state.spec.image_plane.auto_focus=this.checked; renderBench()" /> 液内自动寻焦
          </label>
          ${!ip.auto_focus ? `<input type="number" step="any" class="inp w-20 text-xs" value="${ch.depth_in_medium_mm}" title="液内深度 mm" onchange="state.spec.image_plane.chamber.depth_in_medium_mm=Number(this.value)" />` : ""}
        </div>
      </div>
    ` : ""}

    ${ch.mode === "immersion" ? `
      <div class="space-y-1.5 text-xs">
        <div>
          <label class="text-[11px] text-slate-400">直浸液体介质</label>
          <select class="inp w-full" onchange="state.spec.image_plane.chamber.medium=this.value; renderBench()">
            ${[
              ["WATER", "水浸 (WATER)"],
              ["GLYCEROL", "甘油浸 (GLYCEROL)"],
              ["CARGILLE_TYPE_FF", "荧光浸油 FF"],
              ["IMMOIL_ISO8036", "ISO 8036 标准浸油"],
              ["custom", "自定义折射率 n"],
            ].map(([v, l]) => `<option value="${v}" ${ch.medium === v ? "selected" : ""}>${l}</option>`).join("")}
          </select>
        </div>
        <label class="flex items-center gap-1.5 cursor-pointer text-slate-200 text-[11px]">
          <input type="checkbox" ${ip.auto_focus ? "checked" : ""} onchange="state.spec.image_plane.auto_focus=this.checked; renderBench()" /> 液内自动寻焦
        </label>
        ${!ip.auto_focus ? `<div><label class="text-[11px] text-slate-400">液内深度 (mm)</label><input type="number" step="any" class="inp w-full" value="${ch.depth_in_medium_mm}" onchange="state.spec.image_plane.chamber.depth_in_medium_mm=Number(this.value)" /></div>` : ""}
      </div>
    ` : ""}
  `;
  track.appendChild(ipDiv);
  syncSpotFieldSelector();
}

function updateSourceWaves(str) {
  const arr = str.split(/[,;\s]+/).map(Number).filter(v => !Number.isNaN(v) && v > 0);
  if (arr.length > 0) {
    state.spec.source.wavelengths_um = arr;
    if (Array.isArray(state.spec.source.wavelength_weights)) {
      const oldW = state.spec.source.wavelength_weights;
      state.spec.source.wavelength_weights = arr.map((_, i) => (i < oldW.length && oldW[i] > 0 ? oldW[i] : 1.0));
    }
    state.spec.source.primary_index = Math.min(state.spec.source.primary_index, arr.length - 1);
  }
}

function updateSourceFields(str) {
  const arr = str.split(/[,;\s]+/).map(Number).filter(v => !Number.isNaN(v));
  if (arr.length > 0) {
    state.spec.source.fields = arr.map(y => ({ x: 0, y, weight: 1 }));
    syncSpotFieldSelector();
  }
}

function setChamberMode(mode) {
  state.spec.image_plane.chamber.mode = mode;
  renderBench();
  refreshAllSweepAxes();
}

function toggleFlip(idx) {
  state.spec.elements[idx].flipped = !state.spec.elements[idx].flipped;
  renderBench();
}

function setStop(idx, checked) {
  state.spec.elements.forEach((e, i) => { e.is_stop = checked ? (i === idx) : false; });
  renderBench();
}

function moveElement(idx, delta) {
  const j = idx + delta;
  if (j < 0 || j >= state.spec.elements.length) return;
  const arr = state.spec.elements;
  [arr[idx], arr[j]] = [arr[j], arr[idx]];
  renderBench();
  refreshAllSweepAxes();
}

function removeElement(idx) {
  state.spec.elements.splice(idx, 1);
  renderBench();
  refreshAllSweepAxes();
}

// ---------- Add Element Modal & Catalog ----------
function openAddElementModal(tab) {
  document.getElementById("addModal").classList.remove("hidden");
  switchAddTab(tab || "stock");
  if (tab === "stock") searchCatalog();
}

function closeAddElementModal() {
  document.getElementById("addModal").classList.add("hidden");
}

function switchAddTab(tab) {
  ["stock", "basic", "upload", "web"].forEach(t => {
    const pane = document.getElementById(`tab${t[0].toUpperCase() + t.slice(1)}`);
    const btn = document.getElementById(`tabBtn${t[0].toUpperCase() + t.slice(1)}`);
    if (pane) pane.classList.toggle("hidden", t !== tab);
    if (btn) btn.className = `btn text-xs ${t === tab ? "btn-primary" : "btn-ghost"}`;
  });
}

function onCatCategoryChange() {
  const cat = document.getElementById("catCategory").value;
  if (cat === "axicon" || cat === "mirror" || cat === "window") {
    document.getElementById("catEfl").value = "";
    document.getElementById("catDia").value = "";
    searchCatalog();
  }
}

async function searchCatalog() {
  const params = new URLSearchParams();
  const cat = document.getElementById("catCategory").value;
  const efl = document.getElementById("catEfl").value;
  const dia = document.getElementById("catDia").value;
  const vendor = document.getElementById("catVendor").value;
  const q = document.getElementById("catQuery").value;
  if (cat && cat !== "all") params.set("category", cat);
  if (efl) params.set("efl", efl);
  if (dia) params.set("dia", dia);
  if (vendor && vendor !== "all") params.set("vendor", vendor);
  if (q) params.set("q", q);
  params.set("limit", "30");

  const wrap = document.getElementById("catResults");
  wrap.innerHTML = `<div class="text-slate-400 p-2">检索中...</div>`;
  const r = await fetch(`/api/catalog/search?${params.toString()}`);
  const d = await r.json();
  const items = d.items || [];
  if (!items.length) {
    wrap.innerHTML = `<div class="text-slate-400 p-2">未找到匹配型号，请放宽焦距/直径条件或切换到「物镜/基础件」使用近似透镜。</div>`;
    return;
  }
  wrap.innerHTML = "";
  items.forEach(item => {
    const row = document.createElement("div");
    row.className = "card-sub p-2.5 flex items-center justify-between gap-2 hover:border-sky-500/70";
    row.innerHTML = `
      <div class="min-w-0">
        <div class="font-semibold text-slate-100 truncate">
          <span class="text-sky-300">${escapeHtml(item.vendor)}</span> ${escapeHtml(item.part_no)}
          <span class="text-slate-400 font-normal">(${escapeHtml(item.category_label)})</span>
        </div>
        <div class="text-[11px] text-slate-400 truncate">
          f=${escapeHtml(item.efl_mm ?? "?")} mm | BFL=${escapeHtml(item.bfl_mm ?? "?")} mm (λ=${escapeHtml(item.ref_wavelength_um)}µm) | Ø${escapeHtml(item.diameter_mm ?? "?")} mm | 玻璃: ${escapeHtml(item.primary_glass || "-")}
        </div>
      </div>
      <button class="btn btn-emerald py-1 px-2.5 text-xs shrink-0">＋ 加入</button>
    `;
    row.querySelector("button").onclick = () => addStockItemToBench(item);
    wrap.appendChild(row);
  });
}

function refreshVendorOptions(cat) {
  if (!cat) return;
  const sup = cat.supported || 0;
  const cntEl = document.getElementById("catalogCountText");
  if (cntEl) {
    cntEl.textContent = sup <= 10 ? `内置基础库 ${sup} 件（点「添加元件」导入厂商库）` : `现货库 ${sup.toLocaleString()} 件`;
  }
  const vSel = document.getElementById("catVendor");
  if (!vSel || !Array.isArray(cat.vendors)) return;
  const prev = vSel.value || "all";
  vSel.innerHTML = `<option value="all">全部厂商 (${cat.vendors.length})</option>` + cat.vendors.map(v =>
    `<option value="${escapeHtml(v.vendor)}">${escapeHtml(v.vendor)} (${v.supported})</option>`
  ).join("");
  if (Array.from(vSel.options).some(o => o.value === prev)) vSel.value = prev;
}

async function uploadCatalogZmf(inp) {
  if (!inp.files.length) return;
  const st = document.getElementById("catalogUpdateStatus");
  st.textContent = "正在解析并入库，请稍候...";
  const fd = new FormData();
  fd.append("file", inp.files[0]);
  try {
    const r = await fetch("/api/catalog/upload-zmf", { method: "POST", body: fd });
    const d = await r.json();
    if (!r.ok) throw new Error(d.detail || "导入失败");
    st.textContent = `✓ 已导入 ${d.supported}/${d.total} 件可用元件！当前总库 ${d.stats?.supported?.toLocaleString() || "?"} 件`;
    refreshVendorOptions(d.stats);
    searchCatalog();
  } catch (e) {
    st.textContent = `❌ ${e.message}`;
  } finally {
    inp.value = "";
  }
}

async function syncLocalStockcat() {
  const st = document.getElementById("catalogUpdateStatus");
  const btn = document.getElementById("btnSyncStockcat");
  btn.disabled = true;
  st.textContent = "正在扫描并同步本机 Zemax Stockcat...";
  try {
    const r = await fetch("/api/catalog/import-all-local-zmf", { method: "POST" });
    const d = await r.json();
    if (!r.ok) throw new Error(d.detail || "同步失败");
    st.textContent = `✓ 同步完成！当前共 ${d.stats?.vendors?.length || 0} 家厂商，${d.stats?.supported?.toLocaleString() || 0} 件可用元件`;
    refreshVendorOptions(d.stats);
    searchCatalog();
  } catch (e) {
    st.textContent = `❌ ${e.message}`;
  } finally {
    btn.disabled = false;
  }
}

function addStockItemToBench(item) {
  state.elCounter += 1;
  state.spec.elements.push({
    id: `el_${state.elCounter}`,
    name: `${item.vendor} ${item.part_no} (f=${item.efl_mm}mm, Ø${item.diameter_mm}mm)`,
    kind: item.fidelity === "user_zmx" ? "custom_zmx" : "stock_zmf",
    fidelity: item.fidelity,
    catalog_ref: {
      vendor: item.vendor,
      part_no: item.part_no,
      source_file: item.source_file,
      source_sha256: item.source_sha256,
      ref_wavelength_um: item.ref_wavelength_um,
      catalog_efl_mm: item.efl_mm,
      catalog_bfl_mm: item.bfl_mm,
    },
    spacing_before_mm: state.spec.elements.length === 0 ? 0 : 25,
    flipped: false,
    is_stop: false,
    pose: { dx_mm: 0, dy_mm: 0, tx_deg: 0, ty_deg: 0, tz_deg: 0, order: "decenter_then_tilt", pivot: "element_center" },
    surfaces: item.surfaces,
    catalogs: item.catalogs || [],
  });
  closeAddElementModal();
  renderBench();
  refreshAllSweepAxes();
}

function addBasicElement(kind) {
  state.elCounter += 1;
  const id = `el_${state.elCounter}`;
  const sp = state.spec.elements.length === 0 ? 0 : 25;
  let el = { id, kind, spacing_before_mm: sp, flipped: false, is_stop: false, pose: { dx_mm: 0, dy_mm: 0, tx_deg: 0, ty_deg: 0, tz_deg: 0, order: "decenter_then_tilt", pivot: "element_center" }, surfaces: [], catalogs: [] };

  if (kind === "paraxial_objective") {
    const mag = Number(document.getElementById("objMag").value);
    const tube = Number(document.getElementById("objTubeF").value);
    const na = Number(document.getElementById("objNa").value);
    el.name = `理想 ${mag}x 物镜 (f=${(tube / mag).toFixed(1)}mm, NA=${na})`;
    el.fidelity = "paraxial_ideal";
    el.params = { mag, tube_f_mm: tube, na };
  } else if (kind === "formula_approx") {
    const shape = document.getElementById("approxShape").value;
    const mat = document.getElementById("approxMat").value;
    const f = Number(document.getElementById("approxF").value);
    const d = Number(document.getElementById("approxD").value);
    el.name = `近似 ${shape} f=${f}mm Ø${d}mm (${mat})`;
    el.fidelity = "formula_approx";
    el.params = { shape, material: mat, f_mm: f, diameter_mm: d };
  } else if (kind === "axicon") {
    const deg = Number(document.getElementById("axDeg").value);
    const t = Number(document.getElementById("axThick").value);
    const d = Number(document.getElementById("axDia").value);
    el.name = `熔石英轴锥镜 (底角 ${deg}°, Ø${d}mm)`;
    el.fidelity = "formula_approx";
    el.params = { base_angle_deg: deg, thickness_mm: t, diameter_mm: d, material: "SILICA" };
  } else if (kind === "plate") {
    const t = Number(document.getElementById("plateT").value);
    el.name = `熔石英平板 (${t}mm)`;
    el.fidelity = "exact_vendor";
    el.params = { thickness_mm: t, material: "SILICA", diameter_mm: 25.4 };
  } else if (kind === "stop") {
    const d = Number(document.getElementById("stopD").value);
    el.name = `孔径光阑 (Ø${d}mm)`;
    el.fidelity = "exact_vendor";
    el.is_stop = true;
    el.clear_semi_dia_mm = d / 2;
    el.params = { diameter_mm: d };
  } else if (kind === "paraxial_lens") {
    const f = Number(document.getElementById("thinF").value);
    el.name = `理想薄透镜 (f=${f}mm)`;
    el.fidelity = "paraxial_ideal";
    el.params = { f_mm: f, diameter_mm: 25.4 };
  }
  state.spec.elements.push(el);
  closeAddElementModal();
  renderBench();
  refreshAllSweepAxes();
}

async function uploadZmx() {
  const fileInp = document.getElementById("zmxFileInput");
  const st = document.getElementById("uploadStatus");
  const prevBox = document.getElementById("uploadPreviewBox");
  if (!fileInp.files.length) { st.textContent = "请先选择一个 .zmx 文件"; return; }
  const fd = new FormData();
  fd.append("file", fileInp.files[0]);
  st.textContent = "正在解析并识别光学元件...";
  prevBox.classList.add("hidden");
  state.lastUploadedZmx = null;

  const r = await fetch("/api/catalog/upload-zmx", { method: "POST", body: fd });
  const d = await r.json();
  if (!r.ok) { st.textContent = `解析失败：${d.detail || r.statusText}`; return; }
  state.lastUploadedZmx = d;
  st.textContent = "";

  const sys = d.system;
  const item = d.item;
  prevBox.classList.remove("hidden");
  const header = document.getElementById("uploadPreviewHeader");
  const list = document.getElementById("uploadPreviewList");
  const chNote = document.getElementById("uploadChamberNote");
  const btnSys = document.getElementById("btnImportAsSystem");

  if (sys && sys.element_count >= 1) {
    const src = sys.spec.source;
    header.textContent = `识别到 ${sys.element_count} 个独立光学元件 · 光源 ${src.aperture_type}=${src.aperture_value}, 波长 [${src.wavelengths_um.join(", ")}] µm`;
    list.innerHTML = sys.summary.map((e, i) => `
      <div class="flex items-center justify-between bg-slate-900/70 px-2 py-1 rounded">
        <span><b class="text-sky-300">${i + 1}.</b> ${escapeHtml(e.name)} ${e.is_stop ? '<span class="badge bg-amber-900/70 text-amber-200 ml-1">光阑</span>' : ""}</span>
        <span class="text-slate-400">前距 ${escapeHtml(e.spacing_before_mm)} mm · ${escapeHtml(e.surfaces)}面</span>
      </div>
    `).join("");
    if (sys.detected_chamber_note) {
      chNote.classList.remove("hidden");
      chNote.textContent = `🧪 ${sys.detected_chamber_note}`;
    } else {
      chNote.classList.add("hidden");
    }
    btnSys.classList.remove("hidden");
  } else {
    header.textContent = `识别为单个元件：${item.part_no} (f=${item.efl_mm ?? "?"}mm, Ø${item.diameter_mm ?? "?"}mm)`;
    list.innerHTML = item.supported
      ? `<div class="text-slate-400">表面数：${escapeHtml(item.surfaces.length)}，玻璃：${escapeHtml(item.primary_glass || "-")}</div>`
      : `<div class="text-red-300">包含暂不支持的面型/指令：${escapeHtml(item.unsupported_reason)}</div>`;
    chNote.classList.add("hidden");
    btnSys.classList.add("hidden");
  }
}

function applyUploadedAsSystem() {
  const sys = state.lastUploadedZmx?.system;
  if (!sys) return;
  state.spec = structuredClone(sys.spec);
  closeAddElementModal();
  renderBench();
  refreshAllSweepAxes();
  syncChromRangeFromSource();
  runAnalyze();
}

function applyUploadedAsSingle() {
  const item = state.lastUploadedZmx?.item;
  if (!item) return;
  if (!item.supported) {
    document.getElementById("uploadStatus").textContent = `暂不支持导入为单元件：${item.unsupported_reason}`;
    return;
  }
  addStockItemToBench(item);
}

// ---------- Analysis & Air-vs-Chamber Comparison ----------
function showError(msg) {
  const box = document.getElementById("errorBox");
  if (!msg) { box.classList.add("hidden"); box.textContent = ""; return; }
  box.classList.remove("hidden");
  box.textContent = msg;
}

function showWarnings(list) {
  const box = document.getElementById("warningsBox");
  if (!list || !list.length) { box.classList.add("hidden"); box.innerHTML = ""; return; }
  box.classList.remove("hidden");
  box.innerHTML = list.map(w => `<div>⚠ ${escapeHtml(w)}</div>`).join("");
}

function fmtNum(v, digits = 3) {
  if (v === null || v === undefined || Number.isNaN(Number(v))) return "—";
  return Number(v).toFixed(digits);
}

async function runAnalyze() {
  showError(null);
  const btn = document.getElementById("btnAnalyze");
  btn.disabled = true;
  btn.textContent = "计算中...";
  try {
    const r = await fetch("/api/analyze", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ spec: state.spec, options: getPlotOptions() }),
    });
    const d = await r.json();
    if (!r.ok) throw new Error(d.detail || "分析失败");
    state.lastAnalysis = d;
    renderAnalysisResult(d);
  } catch (e) {
    showError(e.message);
  } finally {
    btn.disabled = false;
    btn.textContent = "▶ 运行体检";
  }
}

function renderAnalysisResult(d) {
  document.getElementById("benchHashBadge").textContent = `模型 #${d.spec_sha256}`;
  document.getElementById("evidenceText").textContent = d.evidence_ids?.length ? `证据 ID: ${d.evidence_ids.slice(0, 4).join(", ")}` : "";
  document.getElementById("lensCodePre").textContent = d.lens_text || "";
  showWarnings(d.warnings || []);

  const resById = {};
  (d.metric_results || []).forEach(r => { resById[r.metric_id] = r; });
  const par = d.paraxial?.data || {};
  const polyRms = d.spot?.data?.poly_rms || [];
  const rms0 = Array.isArray(polyRms) && polyRms.length ? polyRms[0] : (d.spot?.data?.rms?.[0]?.[0] ?? null);
  const strehl = d.psf?.data?.strehl ?? d.psf?.data?.peak;
  const shifts = d.focal_shift?.data?.shift_um;
  const fshift = Array.isArray(shifts) && shifts.length ? (Math.max(...shifts) - Math.min(...shifts)) : (d.focal_shift?.data?.range_um ?? d.focal_shift?.data?.max_shift_um);

  const fmtKpi = (mid, fallbackVal, unit, digits = 3) => {
    const r = resById[mid];
    if (r && r.status === "not_applicable") {
      return { val: "不适用", title: r.reason || "当前系统类型不适用此口径", muted: true };
    }
    const v = (r && r.status === "ok" && r.value !== null && r.value !== undefined) ? r.value : fallbackVal;
    if (v === null || v === undefined || Number.isNaN(Number(v))) return { val: "—", title: "", muted: true };
    return { val: `${Number(v).toFixed(digits)}${unit ? " " + unit : ""}`, title: "", muted: false };
  };

  const cards = [
    ["有效焦距 EFFL", fmtKpi("effl_mm", par.EFFL, "mm", 3)],
    ["后截距 BFL", fmtKpi("bfl_mm", par.BFL, "mm", 3)],
    ["系统总长 TOTR", { val: `${fmtNum(par.TOTR, 2)} mm`, title: "", muted: false }],
    ["轴上 RMS 斑", fmtKpi("rms_spot_um", rms0, "µm", 2)],
    ["Strehl 比", fmtKpi("strehl", strehl, "", 4)],
    ["色焦移范围", (state.spec?.source?.wavelengths_um?.length || 1) > 1 ? fmtKpi("focal_shift_um", fshift, "µm", 1) : { val: "单波长", title: "", muted: true }],
  ];
  document.getElementById("metricsCards").innerHTML = cards.map(([k, info]) => `
    <div class="card-sub p-2.5" title="${info.title || ""}">
      <div class="text-[11px] text-slate-400">${k}</div>
      <div class="text-base font-bold ${info.muted ? "text-slate-400" : "text-slate-100"} mt-0.5">${info.val}</div>
    </div>
  `).join("");

  if (d.layout_data) {
    state.layoutData = d.layout_data;
    renderNativeLayoutPlot("layoutPlotly", d.layout_data);
  }
  if (d.spot_data) {
    state.spotData = d.spot_data;
    renderNativeSpotPlot("spotPlotly", d.spot_data);
  }
  if (Array.isArray(d.metric_results)) {
    state.metricResults = d.metric_results;
    renderMetricPacksPanel();
  }

  const rawParts = [
    "=== CHECK ===\n" + (d.check?.text || ""),
    "=== PARAXIAL ===\n" + (d.paraxial?.text || ""),
    "=== SPOT ===\n" + (d.spot?.text || ""),
    "=== FIELD CURVATURE ===\n" + (d.field_curvature?.text || ""),
    "=== MTF ===\n" + (d.mtf?.text || ""),
    "=== PSF ===\n" + (d.psf?.text || ""),
  ];
  document.getElementById("rawReportPre").textContent = rawParts.join("\n\n");
}

async function runCompareChamber() {
  showError(null);
  const btn = document.getElementById("btnCompare");
  btn.disabled = true;
  btn.textContent = "对比计算中...";
  try {
    const r = await fetch("/api/compare-chamber", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(state.spec),
    });
    const d = await r.json();
    if (!r.ok) throw new Error(d.detail || "对比失败");
    renderAnalysisResult(d.chamber.full);
    const box = document.getElementById("compareBox");
    box.classList.remove("hidden");
    const rows = [
      ["有效焦距 EFFL (mm)", "effl_mm"],
      ["后截距 / 焦点深度 BFL (mm)", "bfl_mm"],
      ["总长 TOTR (mm)", "totr_mm"],
      ["轴上 RMS 弥散斑 (µm)", "rms_spot_um"],
      ["Strehl 比", "strehl"],
      ["色焦移 (µm)", "focal_shift_um"],
    ];
    document.getElementById("compareTable").innerHTML = `
      <table class="w-full text-left border-collapse">
        <thead><tr class="border-b border-slate-700 text-slate-400">
          <th class="py-1.5">指标</th><th class="py-1.5">纯空气基线</th><th class="py-1.5">当前样品环境</th><th class="py-1.5">环境引入偏差 (Δ)</th>
        </tr></thead>
        <tbody>
          ${rows.map(([label, key]) => {
            const va = d.air.summary[key], vc = d.chamber.summary[key], vd = d.delta_chamber_minus_air[key];
            const sign = vd > 0 ? "+" : "";
            return `<tr class="border-b border-slate-800">
              <td class="py-1.5 text-slate-300">${label}</td>
              <td class="py-1.5">${fmtNum(va, 4)}</td>
              <td class="py-1.5 text-emerald-300 font-medium">${fmtNum(vc, 4)}</td>
              <td class="py-1.5 font-mono ${vd ? "text-amber-300" : "text-slate-500"}">${vd !== null && vd !== undefined ? sign + fmtNum(vd, 4) : "—"}</td>
            </tr>`;
          }).join("")}
        </tbody>
      </table>
    `;
  } catch (e) {
    showError(e.message);
  } finally {
    btn.disabled = false;
    btn.textContent = "⚖ 空气 vs 样品环境";
  }
}

async function exportZmx() {
  showError(null);
  const r = await fetch("/api/export-zmx", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(state.spec),
  });
  if (!r.ok) { const d = await r.json(); showError(d.detail || "导出失败"); return; }
  const blob = await r.blob();
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url; a.download = "opticbench_export.zmx"; a.click();
  URL.revokeObjectURL(url);
}

async function toggleLensCodeModal(show) {
  const modal = document.getElementById("lensCodeModal");
  if (!show) { modal.classList.add("hidden"); return; }
  const r = await fetch("/api/compile", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(state.spec),
  });
  const d = await r.json();
  document.getElementById("lensCodePre").textContent = r.ok ? d.lens_text : `编译错误: ${d.detail}`;
  modal.classList.remove("hidden");
}

// ---------- Extensible Metric Packs & Custom Pack Conversion ----------
async function loadMetricPacks() {
  try {
    const r = await fetch("/api/metrics/packs");
    const d = await r.json();
    state.metricPacks = d.packs || [];
    // Sync dynamic labels into METRIC_META so sweep charts get clean names
    state.metricPacks.forEach(p => {
      (p.metrics || []).forEach(m => {
        METRIC_META[m.id] = { label: `${m.name}${m.unit ? ` (${m.unit})` : ""}`, defaultOn: m.default_on };
      });
    });
    renderMetricsCheckboxes();
    renderMetricPacksPanel();
  } catch (e) {
    console.warn("loadMetricPacks failed:", e);
  }
}

let _activeMetricRule = null;

async function openMetricRuleModal(metricId) {
  const modal = document.getElementById("metricRuleModal");
  if (!modal) return;
  document.getElementById("metricRuleTitle").textContent = `加载指标规则：${metricId} ...`;
  document.getElementById("metricRuleCode").textContent = "正在读取计算与读取规则...";
  const symWrap = document.getElementById("metricRuleSymbolsWrap");
  const symBody = document.getElementById("metricRuleSymbolsBody");
  if (symWrap) symWrap.classList.add("hidden");
  if (symBody) symBody.innerHTML = "";
  modal.classList.remove("hidden");
  try {
    const r = await fetch(`/api/metrics/rules?metric_id=${encodeURIComponent(metricId)}`);
    const d = await r.json();
    if (!r.ok || !d.rule) throw new Error(d.detail || "未找到规则");
    const rule = d.rule;
    _activeMetricRule = rule;
    document.getElementById("metricRuleTitle").textContent = `${rule.name} (${rule.unit || "无量纲"})`;
    document.getElementById("metricRulePackBadge").textContent = rule.pack_name || rule.pack;
    document.getElementById("metricRuleFormula").textContent = rule.formula || "—";
    document.getElementById("metricRuleSource").textContent = rule.data_source || "—";
    document.getElementById("metricRuleWave").textContent = rule.wavelength_policy || "—";
    document.getElementById("metricRuleApp").textContent = rule.applicability || "—";
    document.getElementById("metricRuleIdTag").textContent = `ID: ${rule.metric_id}`;
    if (symWrap && symBody && Array.isArray(rule.symbols) && rule.symbols.length > 0) {
      symBody.innerHTML = rule.symbols.map(s => `
        <tr class="hover:bg-slate-900/50">
          <td class="py-1.5 px-2.5 font-mono text-cyan-200 align-top break-words">${escapeHtml(s.symbol || "")}</td>
          <td class="py-1.5 px-2.5 text-slate-200 align-top leading-relaxed">${escapeHtml(s.meaning || "")}</td>
          <td class="py-1.5 px-2.5 font-mono text-slate-400 align-top whitespace-nowrap">${escapeHtml(s.unit || "无量纲")}</td>
        </tr>
      `).join("");
      symWrap.classList.remove("hidden");
    }
    document.getElementById("metricRuleCode").textContent = rule.python_code || "# 无代码";
  } catch (e) {
    _activeMetricRule = null;
    document.getElementById("metricRuleCode").textContent = `读取失败: ${e.message}`;
  }
}

function closeMetricRuleModal() {
  document.getElementById("metricRuleModal")?.classList.add("hidden");
}

function copyMetricRuleCode(btn) {
  if (!_activeMetricRule?.python_code) return;
  copyTextSafe(_activeMetricRule.python_code, btn);
}

function exportMetricRules(packId, metricId) {
  const params = new URLSearchParams();
  if (packId) params.set("pack_id", packId);
  if (metricId) params.set("metric_id", metricId);
  const qs = params.toString();
  window.open(`/api/metrics/rules/export${qs ? "?" + qs : ""}`, "_blank");
}

function exportCurrentMetricRule() {
  if (!_activeMetricRule) return;
  exportMetricRules(null, _activeMetricRule.metric_id);
}

function askAiToVerifyMetricRule() {
  if (!_activeMetricRule) return;
  const r = _activeMetricRule;
  closeMetricRuleModal();
  const drawer = document.getElementById("aiDrawer");
  if (drawer && drawer.classList.contains("hidden")) {
    toggleAiDrawer();
  }
  const inp = document.getElementById("aiInput");
  if (inp) {
    inp.value = `请调用工具读取指标「${r.name}」(${r.metric_id}) 的计算与读取规则源码，结合当前光路判断这个指标的定义、单位、分波长口径和底层取数逻辑是否准确，有没有潜在偏差？`;
    autoResizeAiInput(inp);
    inp.focus();
  }
}

function _renderPackCardsHtml(pack, resById) {
  return (pack.metrics || []).map(m => {
    const r = resById[m.id];
    const status = r ? r.status : "pending";
    const qual = (r && r.qualifiers) || {};
    let valHtml = `<span class="text-slate-500">—</span>`;
    let waveBreakHtml = "";
    let subHtml = `<span class="text-slate-500">${escapeHtml(m.description || "")}</span>`;
    if (status === "ok" && r.value !== null && r.value !== undefined) {
      let mainModeTag = "";
      if (Array.isArray(qual.per_wavelength) && qual.per_wavelength.length >= 2 && m.id !== "bessel_geo_overlap_span_mm" && m.id !== "bessel_geo_chromatic_shift_um" && m.id !== "focal_shift_um") {
        if (qual.value_mode === "polychromatic") {
          mainModeTag = `<span class="ml-1 text-[10px] font-normal text-slate-400">(复色)</span>`;
        } else if (qual.primary_wave_nm) {
          mainModeTag = `<span class="ml-1 text-[10px] font-normal text-slate-400">(@${escapeHtml(String(qual.primary_wave_nm))}nm)</span>`;
        }
      }
      valHtml = `<span class="text-sky-200 font-bold text-sm">${fmtNum(r.value, 4)} <span class="text-[11px] font-normal text-slate-400">${escapeHtml(m.unit || "")}</span>${mainModeTag}</span>`;

      if (m.id === "bessel_geo_overlap_span_mm" && qual.overlap_start_mm !== null && qual.overlap_start_mm !== undefined && qual.overlap_end_mm !== null && qual.overlap_end_mm !== undefined) {
        const ratioTxt = qual.overlap_ratio_pct !== null && qual.overlap_ratio_pct !== undefined ? ` · 重叠率 ${qual.overlap_ratio_pct}%` : "";
        waveBreakHtml = `<div class="text-[10px] text-emerald-300/90 bg-emerald-950/40 border border-emerald-800/50 rounded px-1.5 py-0.5 font-mono">公共区间 [${fmtNum(qual.overlap_start_mm, 3)}, ${fmtNum(qual.overlap_end_mm, 3)}] mm${escapeHtml(ratioTxt)}</div>`;
      } else if (Array.isArray(qual.per_wavelength) && qual.per_wavelength.length >= 2) {
        const pwUnit = qual.per_wavelength_unit ? ` ${qual.per_wavelength_unit}` : (m.unit ? ` ${m.unit}` : "");
        const chips = qual.per_wavelength.map(pw => {
          const vTxt = (pw.value !== null && pw.value !== undefined) ? fmtNum(pw.value, 3) : "—";
          const cls = pw.is_primary
            ? "bg-sky-950/80 border-sky-700/70 text-sky-200 font-semibold"
            : "bg-slate-950/80 border-slate-700/70 text-slate-300";
          return `<span class="inline-block px-1.5 py-0.5 rounded border ${cls} font-mono text-[10px]">${escapeHtml(String(pw.wave_nm))}nm: ${escapeHtml(vTxt)}</span>`;
        }).join("");
        waveBreakHtml = `<div class="flex flex-wrap gap-1 pt-0.5" title="各波长分项实测值 (${escapeHtml(pwUnit.trim())})">${chips}</div>`;
      }

      if (m.caveat) subHtml = `<span class="text-amber-300/80">注: ${escapeHtml(m.caveat)}</span>`;
    } else if (status === "not_applicable") {
      valHtml = `<span class="badge bg-slate-800 text-slate-400">不适用</span>`;
      subHtml = `<span class="text-slate-400">${escapeHtml(r.reason || "")}</span>`;
    } else if (status === "failed") {
      valHtml = `<span class="badge bg-red-950 text-red-300">缺测</span>`;
      subHtml = `<span class="text-red-300/80">${escapeHtml(r.reason || "")}</span>`;
    }
    const ruleBtn = `<button type="button" onclick="openMetricRuleModal('${escapeHtml(m.id)}')" class="shrink-0 text-[10px] px-1.5 py-0.5 rounded bg-slate-800 hover:bg-sky-700 text-slate-300 hover:text-white border border-slate-700 transition" title="查看/导出该指标的计算公式、底层读取路径与 Python 规则代码">规则</button>`;
    const delBtn = pack.kind === "user_custom"
      ? `<button onclick="deleteCustomMetric('${escapeHtml(m.id)}')" class="text-slate-500 hover:text-red-400 ml-1" title="删除自定义指标">✕</button>`
      : "";
    return `
      <div class="bg-slate-900/80 border border-slate-800 rounded-lg p-2 flex flex-col justify-between gap-1">
        <div class="flex items-start justify-between gap-1">
          <div class="font-medium text-slate-200 leading-tight">
            ${escapeHtml(m.name)}
            ${m.is_legacy ? '<span class="badge bg-amber-900/70 text-amber-200 ml-1">对照</span>' : ""}
            ${m.layer === "wave" ? '<span class="badge bg-cyan-900/70 text-cyan-200 ml-1">波动层</span>' : ""}
          </div>
          <div class="flex items-center gap-0.5 shrink-0">${ruleBtn}${delBtn}</div>
        </div>
        <div>${valHtml}</div>
        ${waveBreakHtml}
        <div class="text-[10px] leading-snug line-clamp-2">${subHtml}</div>
      </div>
    `;
  }).join("");
}

function renderMetricPacksPanel() {
  const genWrap = document.getElementById("generalMetricContainer");
  const specWrap = document.getElementById("metricPacksContainer");
  const specBadge = document.getElementById("specializedPacksBadge");
  if (!specWrap) return;
  if (!state.metricPacks.length) {
    if (genWrap) genWrap.innerHTML = `<div class="text-slate-500">指标注册表加载中...</div>`;
    specWrap.innerHTML = `<div class="text-slate-500">指标注册表加载中...</div>`;
    return;
  }
  const resById = {};
  (state.metricResults || []).forEach(r => { resById[r.metric_id] = r; });

  const generalPack = state.metricPacks.find(p => p.id === "general");
  const specialPacks = state.metricPacks.filter(p => p.id !== "general");

  // 1. Render General Imaging Metrics FIRST (above specialized packs)
  if (genWrap && generalPack) {
    genWrap.innerHTML = `<div class="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-5 gap-2">${_renderPackCardsHtml(generalPack, resById)}</div>`;
  }

  // 2. Render Specialized Packs inside the collapsible section BELOW general metrics
  if (specBadge) {
    const names = specialPacks.map(p => p.name.replace(/专项评价包|专项包/g, "").trim()).slice(0, 3).join(" / ");
    specBadge.textContent = `共 ${specialPacks.length} 个专项包${names ? " · " + names : ""}（点击展开）`;
  }
  specWrap.textContent = "";
  specialPacks.forEach(pack => {
    const kindBadge = pack.kind === "builtin" ? "内置专项包" : (pack.kind === "imported_pack" ? "已导入专项包" : "我的自定义/AI");
    const box = document.createElement("div");
    box.className = "border border-slate-800 rounded-lg p-2.5 space-y-2 bg-slate-950/60";

    const head = document.createElement("div");
    head.className = "flex flex-wrap items-center justify-between gap-2";

    const left = document.createElement("div");
    left.className = "flex items-center gap-2";
    const nameEl = document.createElement("span");
    nameEl.className = "font-semibold text-slate-100";
    nameEl.textContent = String(pack.name || "");
    const badgeEl = document.createElement("span");
    badgeEl.className = "badge bg-violet-950 text-violet-300 border border-violet-700/50";
    badgeEl.textContent = `${kindBadge} v${String(pack.version || "")}`;
    left.appendChild(nameEl);
    left.appendChild(badgeEl);

    const descEl = document.createElement("span");
    descEl.className = "text-[11px] text-slate-400";
    descEl.textContent = String(pack.description || "");

    head.appendChild(left);
    head.appendChild(descEl);

    const grid = document.createElement("div");
    grid.className = "grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-4 gap-2";
    grid.innerHTML = _renderPackCardsHtml(pack, resById);

    box.appendChild(head);
    box.appendChild(grid);
    specWrap.appendChild(box);
  });
}

async function runBesselWaveLayer() {
  if (!state.spec) return;
  showError(null);
  const btn = document.getElementById("btnBesselWave");
  btn.disabled = true;
  btn.textContent = "🌊 多 z 面惠更斯积分计算中...";
  try {
    const r = await fetch("/api/metrics/evaluate", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ spec: state.spec, pack_ids: ["bessel_beam"], enable_wave_layer: true, wave_z_planes: 7 }),
    });
    const d = await r.json();
    if (!r.ok) throw new Error(d.detail || "波动层计算失败");
    const updated = new Map((state.metricResults || []).map(x => [x.metric_id, x]));
    (d.results || []).forEach(x => updated.set(x.metric_id, x));
    state.metricResults = Array.from(updated.values());
    renderMetricPacksPanel();
  } catch (e) {
    showError(e.message);
  } finally {
    btn.disabled = false;
    btn.textContent = "🌊 计算贝塞尔波动层 (多 z 面 PSF)";
  }
}

async function deleteCustomMetric(mid) {
  await fetch(`/api/metrics/custom/${mid}`, { method: "DELETE" });
  await loadMetricPacks();
}

function openConvertPackModal() {
  document.getElementById("convPackStatus").textContent = "";
  document.getElementById("convertPackModal").classList.remove("hidden");
}
function closeConvertPackModal() {
  document.getElementById("convertPackModal").classList.add("hidden");
}

async function doConvertPack(mode) {
  const st = document.getElementById("convPackStatus");
  st.textContent = "正在打包验证...";
  try {
    const r = await fetch("/api/metrics/packs/convert", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        pack_id: document.getElementById("convPackId").value.trim(),
        pack_name: document.getElementById("convPackName").value.trim(),
        description: document.getElementById("convPackDesc").value.trim(),
        install_locally: true,
      }),
    });
    const d = await r.json();
    if (!r.ok) throw new Error(d.detail || "打包失败");
    // Download .obpack.json
    const jBlob = new Blob([JSON.stringify(d.pack_json, null, 2)], { type: "application/json;charset=utf-8" });
    const a1 = document.createElement("a");
    a1.href = URL.createObjectURL(jBlob);
    a1.download = `${d.pack_json.pack_id}.obpack.json`;
    a1.click();
    if (mode === "py") {
      const pBlob = new Blob([d.python_plugin_code], { type: "text/x-python;charset=utf-8" });
      const a2 = document.createElement("a");
      a2.href = URL.createObjectURL(pBlob);
      a2.download = `${d.pack_json.pack_id}_pack.py`;
      a2.click();
    }
    st.textContent = `✓ 已安装到本机专项包列表并开始下载！`;
    await loadMetricPacks();
  } catch (e) {
    st.textContent = `失败: ${e.message}`;
  }
}

async function importMetricPackFile(inp) {
  if (!inp.files.length) return;
  showError(null);
  const fd = new FormData();
  fd.append("file", inp.files[0]);
  try {
    const r = await fetch("/api/metrics/packs/import", { method: "POST", body: fd });
    const d = await r.json();
    if (!r.ok) throw new Error(d.detail || "导入失败");
    await loadMetricPacks();
    const det = document.getElementById("specializedPacksDetails");
    if (det) det.open = true;
  } catch (e) {
    showError(e.message);
  } finally {
    inp.value = "";
  }
}

// ---------- Chromatic Aberration Spectral Analysis (1nm-step curves) ----------
async function loadChromMetricsCatalog() {
  try {
    const r = await fetch("/api/chromatic/metrics");
    const d = await r.json();
    state.chromMetricsCatalog = d.metrics || [];
    renderChromMetricsCheckboxes();
  } catch (e) {
    console.warn("loadChromMetricsCatalog failed:", e);
  }
}

function renderChromMetricsCheckboxes() {
  const grid = document.getElementById("chromMetricsGrid");
  if (!grid || !state.chromMetricsCatalog.length) return;
  const groups = [
    ["focus", "焦点 / 位置色差"],
    ["quality", "点斑 / 像质色差（固定参考像面）"],
    ["aberration", "高阶像差色差"],
    ["bessel", "轴锥 / 贝塞尔无衍射色差"],
  ];
  const html = [];
  groups.forEach(([gk, glabel]) => {
    const items = state.chromMetricsCatalog.filter(m => m.group === gk);
    if (!items.length) return;
    html.push(`<div class="col-span-2 sm:col-span-3 text-[10px] font-semibold text-amber-300/90 pt-1">${glabel}</div>`);
    items.forEach(m => {
      html.push(`
        <label class="flex items-center gap-1.5 cursor-pointer text-slate-300" title="${m.description || ""}">
          <input type="checkbox" class="chrom-metric-cb" value="${m.id}" ${m.default_on ? "checked" : ""} />
          <span class="truncate">${m.name}</span>
        </label>
      `);
    });
  });
  grid.innerHTML = html.join("");
}

function selectChromPreset(preset) {
  const sets = {
    standard: ["axial_focal_shift_um", "rms_spot_um", "geo_spot_um", "effl_mm", "lateral_shift_um"],
    aberration: ["axial_focal_shift_um", "rms_spot_um", "geo_spot_um", "wavefront_rms_waves", "strehl", "longitudinal_sa_mm"],
    bessel: ["axial_focal_shift_um", "bessel_center_shift_um", "bessel_wd_mm", "bessel_span_mm", "bessel_cone_angle_deg", "rms_spot_um", "geo_spot_um"],
  };
  const chosen = new Set(sets[preset] || sets.standard);
  document.querySelectorAll(".chrom-metric-cb").forEach(cb => {
    cb.checked = chosen.has(cb.value);
  });
}

function syncChromRangeFromSource() {
  const waves = state.spec?.source?.wavelengths_um || [];
  if (!waves.length) return;
  const nm = waves.map(w => Math.round(w * 10000) / 10);
  const pIdx = Math.min(state.spec.source.primary_index || 0, nm.length - 1);
  const refNm = nm[pIdx];
  let wmin = Math.min(...nm);
  let wmax = Math.max(...nm);
  if (wmax - wmin < 5) {
    wmin = Math.max(350, Math.round(refNm - 80));
    wmax = Math.round(refNm + 80);
  }
  const elMin = document.getElementById("chromWmin");
  const elMax = document.getElementById("chromWmax");
  const elRef = document.getElementById("chromRef");
  if (elMin) elMin.value = wmin;
  if (elMax) elMax.value = wmax;
  if (elRef) elRef.value = refNm;
  updateChromPointsBadge();

  // Auto-select bessel chromatic preset if system contains an axicon
  const hasAx = (state.spec?.elements || []).some(e =>
    e.kind === "axicon" || (e.surfaces || []).some(s => (s.surface_type || "").toLowerCase() === "axicon" || (s.conic != null && s.conic < -1.01))
  );
  if (hasAx) selectChromPreset("bessel");
}

function updateChromPointsBadge() {
  const wmin = Number(document.getElementById("chromWmin")?.value);
  const wmax = Number(document.getElementById("chromWmax")?.value);
  const step = Number(document.getElementById("chromStep")?.value);
  const badge = document.getElementById("chromPointsBadge");
  if (!badge) return;
  if (!Number.isFinite(wmin) || !Number.isFinite(wmax) || !Number.isFinite(step) || step <= 0 || wmax <= wmin) {
    badge.textContent = "参数无效";
    return;
  }
  const n = Math.round((wmax - wmin) / step) + 1;
  badge.textContent = `${n} 个波长点${n > 601 ? " (超出上限601)" : ""}`;
}

function getChromMetricMeta(mid) {
  return state.chromMetricsCatalog.find(m => m.id === mid) || { id: mid, name: mid, unit: "" };
}

async function startChromaticAnalysis() {
  showError(null);
  const metrics = Array.from(document.querySelectorAll(".chrom-metric-cb:checked")).map(c => c.value);
  if (!metrics.length) { showError("请至少勾选一个色差观测指标"); return; }
  const req = {
    spec: state.spec,
    wmin_nm: Number(document.getElementById("chromWmin").value) || 405,
    wmax_nm: Number(document.getElementById("chromWmax").value) || 660,
    step_nm: Number(document.getElementById("chromStep").value) || 1,
    ref_nm: Number(document.getElementById("chromRef").value) || null,
    field_index: Number(document.getElementById("chromField")?.value) || 0,
    metrics,
    spot_rings: Number(document.getElementById("chromRings")?.value) || 6,
  };
  const r = await fetch("/api/chromatic", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(req),
  });
  const job = await r.json();
  if (!r.ok) { showError(job.detail || "提交色差分析失败"); return; }
  state.lastChromJob = job;
  document.getElementById("chromProgressWrap").classList.remove("hidden");
  document.getElementById("btnCancelChrom").classList.remove("hidden");
  document.getElementById("btnStartChrom").disabled = true;
  pollChromaticJob(job.job_id);
}

async function pollChromaticJob(jobId) {
  if (state.chromPollTimer) clearTimeout(state.chromPollTimer);
  const r = await fetch(`/api/chromatic/${jobId}`);
  const job = await r.json();
  state.lastChromJob = job;
  const pct = job.total_waves ? Math.round((job.completed_waves / job.total_waves) * 100) : 0;
  document.getElementById("chromProgressBar").style.width = `${pct}%`;
  document.getElementById("chromProgressPct").textContent = `${pct}% (${job.completed_waves}/${job.total_waves} 波长)`;
  document.getElementById("chromProgressLabel").textContent = `色差光谱计算 (${job.job_id}): ${job.status}`;

  if (job.status === "queued" || job.status === "running") {
    state.chromPollTimer = setTimeout(() => pollChromaticJob(jobId), 300);
    return;
  }
  document.getElementById("btnCancelChrom").classList.add("hidden");
  document.getElementById("btnStartChrom").disabled = false;
  if (job.status === "failed") { showError(`色差分析失败: ${job.error}`); return; }
  if (job.status === "done" && job.result) {
    document.getElementById("btnExportChromCsv").classList.remove("hidden");
    renderChromaticResult(job.result);
  }
}

async function cancelChromaticAnalysis() {
  if (!state.lastChromJob) return;
  await fetch(`/api/chromatic/${state.lastChromJob.job_id}/cancel`, { method: "POST" });
}

function renderChromaticResult(res) {
  document.getElementById("chromResultWrap").classList.remove("hidden");
  const stats = res.summary?.metric_stats || {};
  const cards = [];

  if (stats.axial_focal_shift_um) {
    const s = stats.axial_focal_shift_um;
    cards.push([
      res.summary?.is_axicon ? "最大中心位置色移 (PV)" : "最大轴向色焦移 (PV)",
      `${fmtNum(s.pv_range, 2)} µm`,
      `${s.min_nm}nm (${fmtNum(s.min, 1)}) → ${s.max_nm}nm (${fmtNum(s.max, 1)})`,
    ]);
  }
  if (res.dl_dof_um != null) {
    cards.push(["衍射极限焦深 (4λF#²)", `${fmtNum(res.dl_dof_um, 2)} µm`, `参考波长 ${res.ref_nm} nm`]);
  }
  if (stats.rms_spot_um) {
    const s = stats.rms_spot_um;
    cards.push(["RMS 弥散斑波段范围", `${fmtNum(s.min, 2)} ~ ${fmtNum(s.max, 2)} µm`, `最优 @${s.min_nm}nm · 最差 @${s.max_nm}nm`]);
  }
  if (stats.bessel_span_mm) {
    const s = stats.bessel_span_mm;
    cards.push(["无衍射长度色差 (PV)", `${fmtNum(s.pv_range * 1000, 1)} µm`, `基准 @${s.at_ref_nm}nm: ${fmtNum(s.at_ref, 3)} mm`]);
  }
  if (stats.bessel_wd_mm) {
    const s = stats.bessel_wd_mm;
    cards.push(["工作距离色差 (PV)", `${fmtNum(s.pv_range * 1000, 1)} µm`, `基准 @${s.at_ref_nm}nm: ${fmtNum(s.at_ref, 3)} mm`]);
  }
  if (res.seidel_summary && res.seidel_summary.LCA_mm != null && cards.length < 5) {
    cards.push([
      "三阶赛德尔色差 (LCA / TCA)",
      `${fmtNum(res.seidel_summary.LCA_mm * 1000, 1)} µm`,
      `垂轴 TCA: ${fmtNum((res.seidel_summary.TCA_mm || 0) * 1000, 2)} µm`,
    ]);
  }
  document.getElementById("chromSummaryCards").innerHTML = cards.slice(0, 5).map(([k, v, sub]) => `
    <div class="card-sub p-2.5 border-amber-800/30">
      <div class="text-[11px] text-slate-400">${k}</div>
      <div class="text-base font-bold text-amber-200 mt-0.5">${v}</div>
      <div class="text-[10px] text-slate-400 mt-0.5 truncate" title="${sub}">${sub}</div>
    </div>
  `).join("");

  // Build metric tabs + built-in longitudinal / lateral color tabs
  const mKeys = Object.keys(res.series || {});
  const tabs = mKeys.map(k => ({ id: k, label: getChromMetricMeta(k).name }));
  if (res.longitudinal_curve) tabs.push({ id: "__longitudinal__", label: "📐 纵向球色差(随光瞳)" });
  if (res.lateral_color_curve) tabs.push({ id: "__lateral_color__", label: "📐 垂轴色差(随视场)" });

  state.activeChromView = tabs[0]?.id || null;
  document.getElementById("chromMetricTabs").innerHTML = tabs.map(t => `
    <button onclick="selectChromView('${t.id}')" id="chrTab_${t.id}" class="btn text-xs py-1 px-2.5 ${t.id === state.activeChromView ? "bg-amber-600 text-white" : "btn-ghost"}">
      ${t.label}
    </button>
  `).join("");

  const ovSel = document.getElementById("chromOverlaySelect");
  ovSel.innerHTML = `<option value="">无（单指标视图）</option>` + mKeys.map(k => {
    const m = getChromMetricMeta(k);
    return `<option value="${k}">${m.name}${m.unit ? ` (${m.unit})` : ""}</option>`;
  }).join("");

  renderActiveChromPlot();
}

function selectChromView(viewId) {
  state.activeChromView = viewId;
  document.querySelectorAll("[id^='chrTab_']").forEach(btn => {
    const active = btn.id === `chrTab_${viewId}`;
    btn.className = `btn text-xs py-1 px-2.5 ${active ? "bg-amber-600 text-white" : "btn-ghost"}`;
  });
  renderActiveChromPlot();
}

function renderActiveChromPlot() {
  const res = state.lastChromJob?.result;
  if (!res || !state.activeChromView) return;
  const viewId = state.activeChromView;
  const noteEl = document.getElementById("chromNoteBanner");
  const ovSel = document.getElementById("chromOverlaySelect");

  // Special Diagnostic View 1: Longitudinal Spherical-Chromatic Aberration dz(Py)
  if (viewId === "__longitudinal__" && res.longitudinal_curve) {
    noteEl.classList.add("hidden");
    const lc = res.longitudinal_curve;
    const traces = (lc.dz_mm || []).map((dzArr, idx) => {
      const wUm = (lc.waves_um || [])[idx] || 0.532;
      return {
        x: dzArr,
        y: lc.pupil,
        type: "scatter",
        mode: "lines+markers",
        line: { color: waveToColor(wUm), width: 2.2 },
        marker: { size: 4 },
        name: `λ=${Math.round(wUm * 1000)}nm`,
        hovertemplate: `λ=${Math.round(wUm * 1000)}nm<br>焦移 dz=%{x:.4f} mm<br>光瞳 Py=%{y:.2f}<extra></extra>`,
      };
    });
    Plotly.newPlot("chromPlot", traces, {
      paper_bgcolor: "#020617",
      plot_bgcolor: "#0b1120",
      font: { color: "#cbd5e1", size: 11 },
      margin: { t: 44, r: 28, b: 48, l: 60 },
      title: { text: "纵向球色差（各波长不同光瞳高度相对像面焦移）", font: { size: 13 } },
      xaxis: { title: "相对像面焦移 dz (mm)", gridcolor: "#1e293b", zerolinecolor: "#64748b" },
      yaxis: { title: "归一化光瞳高度 Py", range: [0, 1.02], gridcolor: "#1e293b" },
      legend: { orientation: "h", y: 1.08, x: 0, bgcolor: "rgba(0,0,0,0)" },
    }, PLOTLY_CONFIG);
    return;
  }

  // Special Diagnostic View 2: Lateral Color dy(field)
  if (viewId === "__lateral_color__" && res.lateral_color_curve) {
    noteEl.classList.add("hidden");
    const lc = res.lateral_color_curve;
    const unit = lc.field_type === "angle" ? "°" : "mm";
    const traces = (lc.dy_um || []).map((dyArr, idx) => {
      const wUm = (lc.waves_um || [])[idx] || 0.532;
      return {
        x: lc.field,
        y: dyArr,
        type: "scatter",
        mode: "lines+markers",
        line: { color: waveToColor(wUm), width: 2.2 },
        marker: { size: 4 },
        name: `λ=${Math.round(wUm * 1000)}nm`,
        hovertemplate: `λ=${Math.round(wUm * 1000)}nm<br>视场=%{x:.2f}${unit}<br>垂轴色差=%{y:.2f} µm<extra></extra>`,
      };
    });
    const shapes = [];
    if (lc.airy_um && lc.airy_um > 0 && lc.field?.length) {
      const fMax = Math.max(...lc.field);
      shapes.push(
        { type: "line", x0: 0, x1: fMax, y0: lc.airy_um, y1: lc.airy_um, line: { color: "#10b981", width: 1.2, dash: "dot" } },
        { type: "line", x0: 0, x1: fMax, y0: -lc.airy_um, y1: -lc.airy_um, line: { color: "#10b981", width: 1.2, dash: "dot" } },
      );
    }
    Plotly.newPlot("chromPlot", traces, {
      paper_bgcolor: "#020617",
      plot_bgcolor: "#0b1120",
      font: { color: "#cbd5e1", size: 11 },
      margin: { t: 44, r: 28, b: 48, l: 60 },
      title: { text: `垂轴色差随视场变化${lc.airy_um ? `（绿色虚线: ±艾里半径 ${lc.airy_um.toFixed(2)}µm）` : ""}`, font: { size: 13 } },
      xaxis: { title: `视场 (${unit})`, gridcolor: "#1e293b" },
      yaxis: { title: "相对主波长像高差 Δy (µm)", gridcolor: "#1e293b", zerolinecolor: "#64748b" },
      shapes,
      legend: { orientation: "h", y: 1.08, x: 0, bgcolor: "rgba(0,0,0,0)" },
    }, PLOTLY_CONFIG);
    return;
  }

  // Standard 1nm Spectral Curve View (with optional Dual-Axis Overlay!)
  const meta1 = getChromMetricMeta(viewId);
  const y1 = res.series?.[viewId] || [];
  const note = res.metric_notes?.[viewId];
  if (note) {
    noteEl.textContent = `ℹ ${note}`;
    noteEl.classList.remove("hidden");
  } else {
    noteEl.classList.add("hidden");
  }

  const label1 = `${meta1.name}${meta1.unit ? ` (${meta1.unit})` : ""}`;
  const traces = [{
    x: res.waves_nm,
    y: y1,
    type: "scatter",
    mode: res.waves_nm.length <= 60 ? "lines+markers" : "lines",
    line: { color: "#f59e0b", width: 2.5 },
    marker: { size: 4 },
    name: label1,
    hovertemplate: `λ=%{x:.1f} nm<br>${meta1.name}=%{y:.4g} ${meta1.unit || ""}<extra></extra>`,
  }];

  const shapes = [];
  // Reference wavelength vertical dashed line
  if (res.ref_nm != null) {
    shapes.push({
      type: "line",
      x0: res.ref_nm, x1: res.ref_nm,
      y0: 0, y1: 1, yref: "paper",
      line: { color: "#38bdf8", width: 1.2, dash: "dash" },
    });
  }
  // Diffraction-limit depth-of-focus tolerance band (±2λF#² = ±dl_dof_um/2) on axial focal shift!
  if (viewId === "axial_focal_shift_um" && res.dl_dof_um != null && res.dl_dof_um > 0 && res.waves_nm.length) {
    const halfDof = res.dl_dof_um / 2.0;
    shapes.push({
      type: "rect",
      x0: res.waves_nm[0], x1: res.waves_nm[res.waves_nm.length - 1],
      y0: -halfDof, y1: halfDof,
      fillcolor: "rgba(16, 185, 129, 0.14)",
      line: { color: "rgba(16, 185, 129, 0.55)", width: 1, dash: "dot" },
    });
  }

  const layout = {
    paper_bgcolor: "#020617",
    plot_bgcolor: "#0b1120",
    font: { color: "#cbd5e1", size: 11 },
    margin: { t: 46, r: 65, b: 48, l: 65 },
    title: {
      text: `${label1} 光谱色差曲线（${res.waves_nm[0]}–${res.waves_nm[res.waves_nm.length - 1]} nm · 步长 ${res.summary?.step_nm || 1} nm · 参考 ${res.ref_nm} nm）`,
      font: { size: 13 },
    },
    xaxis: { title: "波长 λ (nm)", gridcolor: "#1e293b" },
    yaxis: { title: label1, gridcolor: "#1e293b", zerolinecolor: "#475569", titlefont: { color: "#fbbf24" } },
    shapes,
    legend: { orientation: "h", y: 1.1, x: 0, bgcolor: "rgba(0,0,0,0)" },
  };

  // Optional second right-axis overlay curve
  const ovId = ovSel?.value;
  if (ovId && ovId !== viewId && res.series?.[ovId]) {
    const meta2 = getChromMetricMeta(ovId);
    const label2 = `${meta2.name}${meta2.unit ? ` (${meta2.unit})` : ""}`;
    traces.push({
      x: res.waves_nm,
      y: res.series[ovId],
      type: "scatter",
      mode: res.waves_nm.length <= 60 ? "lines+markers" : "lines",
      yaxis: "y2",
      line: { color: "#34d399", width: 2.2 },
      marker: { size: 4 },
      name: label2,
      hovertemplate: `λ=%{x:.1f} nm<br>${meta2.name}=%{y:.4g} ${meta2.unit || ""}<extra></extra>`,
    });
    layout.yaxis2 = {
      title: label2,
      overlaying: "y",
      side: "right",
      showgrid: false,
      titlefont: { color: "#34d399" },
      tickfont: { color: "#34d399" },
    };
  }

  Plotly.newPlot("chromPlot", traces, layout, PLOTLY_CONFIG);
}

function exportChromaticCsv() {
  const res = state.lastChromJob?.result;
  if (!res) return;
  const mKeys = Object.keys(res.series || {});
  const lines = [["wavelength_nm", ...mKeys].join(",")];
  (res.waves_nm || []).forEach((w, i) => {
    lines.push([w, ...mKeys.map(k => res.series[k][i] ?? "")].join(","));
  });
  const blob = new Blob([lines.join("\n")], { type: "text/csv;charset=utf-8" });
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = `opticbench_chromatic_${res.waves_nm[0]}_${res.waves_nm[res.waves_nm.length - 1]}nm.csv`;
  a.click();
}

// ---------- Automated 1D / 2D Sweep ----------
function renderMetricsCheckboxes() {
  const grid = document.getElementById("sweepMetricsGrid");
  if (!grid) return;
  if (state.metricPacks.length) {
    const html = [];
    state.metricPacks.forEach(p => {
      html.push(`<div class="col-span-2 text-[10px] font-semibold text-violet-300 pt-1">${p.name}</div>`);
      (p.metrics || []).forEach(m => {
        html.push(`
          <label class="flex items-center gap-1.5 cursor-pointer text-slate-300" title="${m.description || ""}">
            <input type="checkbox" class="sweep-metric-cb" value="${m.id}" ${m.default_on ? "checked" : ""} />
            <span class="truncate">${m.name}</span>
          </label>
        `);
      });
    });
    grid.innerHTML = html.join("");
    return;
  }
  grid.innerHTML = Object.entries(METRIC_META).map(([k, m]) => `
    <label class="flex items-center gap-1.5 cursor-pointer text-slate-300">
      <input type="checkbox" class="sweep-metric-cb" value="${k}" ${m.defaultOn ? "checked" : ""} />
      <span class="truncate">${m.label}</span>
    </label>
  `).join("");
}

function refreshAllSweepAxes() {
  [1, 2].forEach(n => {
    const tSel = document.getElementById(`ax${n}Target`);
    const prev = tSel.value;
    const opts = [];
    (state.spec?.elements || []).forEach((el, i) => {
      opts.push([`element:${el.id}`, `元件 ${i + 1}: ${el.name.slice(0, 18)}`]);
    });
    opts.push(["chamber", "成像环境 (皿/溶液)"]);
    opts.push(["source", "光源参数"]);
    opts.push(["image_plane", "像面位置"]);
    tSel.innerHTML = opts.map(([v, l]) => `<option value="${escapeHtml(v)}">${escapeHtml(l)}</option>`).join("");
    if (prev && opts.some(([v]) => v === prev)) tSel.value = prev;
    refreshSweepAxisOptions(n);
  });
}

function refreshSweepAxisOptions(n) {
  const tVal = document.getElementById(`ax${n}Target`).value;
  const pSel = document.getElementById(`ax${n}Param`);
  let opts = [];
  if (tVal.startsWith("element:")) {
    opts = [
      ["pose.ty_deg", "Y 倾斜 ty (°)"],
      ["pose.tx_deg", "X 倾斜 tx (°)"],
      ["pose.dx_mm", "X 偏心 dx (mm)"],
      ["pose.dy_mm", "Y 偏心 dy (mm)"],
      ["spacing_before_mm", "前空气隙 (mm)"],
    ];
  } else if (tVal === "chamber") {
    opts = [
      ["air_gap_before_mm", "池前空气距 (mm)"],
      ["custom_medium_nd", "溶液折射率 nd"],
      ["wall.thickness_mm", "皿壁厚度 (mm)"],
      ["wall.tilt_y_deg", "皿壁倾斜 ty (°)"],
      ["wall.tilt_x_deg", "皿壁倾斜 tx (°)"],
      ["depth_in_medium_mm", "液内像面深度 (mm)"],
    ];
  } else if (tVal === "source") {
    opts = [
      ["wavelength_um", "主波长 (µm)"],
      ["aperture_value", "孔径值 (EPD/NA)"],
      ["object_distance_mm", "物距 (mm)"],
    ];
  } else {
    opts = [["distance_mm", "像面距离 / 离焦 (mm)"]];
  }
  pSel.innerHTML = opts.map(([v, l]) => `<option value="${v}">${l}</option>`).join("");
}

function toggleAxis2() {
  const on = document.getElementById("ax2Enable").checked;
  const box = document.getElementById("ax2Fields");
  box.classList.toggle("opacity-40", !on);
  box.classList.toggle("pointer-events-none", !on);
}

function readAxisFromUi(n) {
  const tRaw = document.getElementById(`ax${n}Target`).value;
  const param = document.getElementById(`ax${n}Param`).value;
  const start = Number(document.getElementById(`ax${n}Start`).value);
  const stop = Number(document.getElementById(`ax${n}Stop`).value);
  const steps = Number(document.getElementById(`ax${n}Steps`).value);
  if (tRaw.startsWith("element:")) {
    return { target: "element", element_id: tRaw.slice(8), param, start, stop, steps };
  }
  return { target: tRaw, element_id: null, param, start, stop, steps };
}

function showSweepBanner(kind, msg) {
  const box = document.getElementById("sweepStatusBanner");
  if (!box) return;
  if (!msg) {
    box.classList.add("hidden");
    box.textContent = "";
    return;
  }
  box.classList.remove("hidden");
  if (kind === "error") {
    box.className = "rounded-lg p-2.5 text-xs bg-red-950/75 border border-red-700/70 text-red-200";
  } else if (kind === "warn") {
    box.className = "rounded-lg p-2.5 text-xs bg-amber-950/60 border border-amber-700/60 text-amber-200";
  } else {
    box.className = "rounded-lg p-2.5 text-xs bg-sky-950/60 border border-sky-700/60 text-sky-200";
  }
  box.textContent = msg;
}

function formatApiErrorDetail(detail, fallback) {
  if (!detail) return fallback;
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail)) {
    return detail.map(d => {
      const loc = Array.isArray(d.loc) ? d.loc.join(".") : "";
      return loc ? `${loc}: ${d.msg || JSON.stringify(d)}` : (d.msg || JSON.stringify(d));
    }).join("；");
  }
  return typeof detail === "object" ? JSON.stringify(detail) : String(detail);
}

async function startSweep() {
  showError(null);
  showSweepBanner(null, null);
  const metrics = Array.from(document.querySelectorAll(".sweep-metric-cb:checked")).map(c => c.value);
  if (!metrics.length) {
    showSweepBanner("error", "请至少勾选一个观测指标后再启动扫描。");
    return;
  }
  const ax1 = readAxisFromUi(1);
  if (!ax1.target || !ax1.param || Number.isNaN(ax1.start) || Number.isNaN(ax1.stop) || Number.isNaN(ax1.steps) || ax1.steps < 2) {
    showSweepBanner("error", "扫描因素 1 参数不合法（请检查起点、终点与点数 ≥ 2）。");
    return;
  }
  const ax2 = document.getElementById("ax2Enable").checked ? readAxisFromUi(2) : null;
  if (ax2 && (Number.isNaN(ax2.start) || Number.isNaN(ax2.stop) || Number.isNaN(ax2.steps) || ax2.steps < 2)) {
    showSweepBanner("error", "扫描因素 2 参数不合法（请检查起点、终点与点数 ≥ 2）。");
    return;
  }
  const engine = document.getElementById("sweepEngine")?.value || "auto";
  const req = {
    spec: state.spec,
    axis1: ax1,
    axis2: ax2,
    metrics,
    mtf_freq_lpmm: Number(document.getElementById("sweepMtfFreq").value) || 30,
    engine,
  };
  const btnStart = document.getElementById("btnStartSweep");
  btnStart.disabled = true;
  document.getElementById("sweepProgressWrap").classList.remove("hidden");
  document.getElementById("sweepProgressBar").style.width = "2%";
  document.getElementById("sweepProgressPct").textContent = "提交中...";
  document.getElementById("sweepProgressLabel").textContent = `正在提交扫描任务（引擎: ${engine}）...`;
  try {
    const r = await fetch("/api/sweeps", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(req),
    });
    const job = await r.json().catch(() => ({}));
    if (!r.ok) {
      const msg = formatApiErrorDetail(job.detail, `提交扫描失败 (HTTP ${r.status})`);
      showSweepBanner("error", msg);
      showError(msg);
      document.getElementById("sweepProgressWrap").classList.add("hidden");
      btnStart.disabled = false;
      return;
    }
    state.lastSweepJob = job;
    document.getElementById("btnCancelSweep").classList.remove("hidden");
    pollSweepJob(job.job_id);
  } catch (err) {
    const msg = `扫描请求异常：${err?.message || err}`;
    showSweepBanner("error", msg);
    showError(msg);
    document.getElementById("sweepProgressWrap").classList.add("hidden");
    btnStart.disabled = false;
  }
}

async function pollSweepJob(jobId) {
  if (state.sweepPollTimer) clearTimeout(state.sweepPollTimer);
  try {
    const r = await fetch(`/api/sweeps/${jobId}`);
    const job = await r.json().catch(() => ({}));
    if (!r.ok) {
      throw new Error(formatApiErrorDetail(job.detail, `轮询状态失败 (HTTP ${r.status})`));
    }
    state.lastSweepJob = job;
    const pct = job.total_points ? Math.round((job.completed_points / job.total_points) * 100) : 0;
    document.getElementById("sweepProgressBar").style.width = `${pct}%`;
    document.getElementById("sweepProgressPct").textContent = `${pct}% (${job.completed_points}/${job.total_points})`;
    const engTag = job.engine_used ? ` [${job.engine_used}]` : "";
    document.getElementById("sweepProgressLabel").textContent = `任务 ${job.job_id}${engTag} 状态: ${job.status}`;
    if (job.notice) {
      showSweepBanner("info", `ℹ ${job.notice}`);
    }

    if (job.status === "queued" || job.status === "running") {
      state.sweepPollTimer = setTimeout(() => pollSweepJob(jobId), 400);
      return;
    }
    document.getElementById("btnCancelSweep").classList.add("hidden");
    document.getElementById("btnStartSweep").disabled = false;
    if (job.status === "failed") {
      const msg = `扫描失败：${job.error || "未知错误"}`;
      showSweepBanner("error", msg);
      showError(msg);
      return;
    }
    if (job.status === "cancelled") {
      showSweepBanner("warn", "扫描已取消。");
      return;
    }
    if (job.status === "done" && job.result) {
      document.getElementById("btnExportCsv").classList.remove("hidden");
      const failedPts = job.result.failed_points || 0;
      const errs = job.result.point_errors || [];
      if (failedPts > 0) {
        showSweepBanner("warn", `扫描完成（引擎: ${job.result.engine_used || job.engine_used}），但有 ${failedPts}/${job.total_points} 个点无有效数据。${errs.length ? "原因: " + errs[0] : ""}`);
      } else if (!job.notice) {
        showSweepBanner("info", `✓ 扫描完成（引擎: ${job.result.engine_used || job.engine_used}，共 ${job.result.ok_points || job.total_points} 个有效点）。`);
      }
      renderSweepResult(job.result);
    }
  } catch (err) {
    document.getElementById("btnCancelSweep").classList.add("hidden");
    document.getElementById("btnStartSweep").disabled = false;
    const msg = `扫描轮询异常：${err?.message || err}`;
    showSweepBanner("error", msg);
    showError(msg);
  }
}

async function cancelSweep() {
  if (!state.lastSweepJob) return;
  await fetch(`/api/sweeps/${state.lastSweepJob.job_id}/cancel`, { method: "POST" });
}

function renderSweepResult(res) {
  const wrap = document.getElementById("sweepResultWrap");
  wrap.classList.remove("hidden");
  const mKeys = Object.keys(res.metrics || {});
  if (!mKeys.length) return;
  state.activeSweepMetric = mKeys[0];
  const tabs = document.getElementById("sweepMetricTabs");
  tabs.innerHTML = mKeys.map(k => `
    <button onclick="plotSweepMetric('${k}')" id="swTab_${k}" class="btn text-xs py-1 px-2.5 ${k === state.activeSweepMetric ? "btn-primary" : "btn-ghost"}">
      ${METRIC_META[k]?.label || k}
    </button>
  `).join("");
  plotSweepMetric(state.activeSweepMetric);
}

function _build3dWireframeMeshTraces(xArr, yArr, zGrid, xTitle, yTitle, zTitle) {
  // Replicate MATLAB mesh(X, Y, Z, 'FaceAlpha', 0): colored wireframe grid lines in 3D space
  const lx = [], ly = [], lz = [];
  const ny = yArr.length, nx = xArr.length;
  // Lines along X for each constant Y row
  for (let j = 0; j < ny; j++) {
    const row = zGrid[j] || [];
    for (let i = 0; i < nx; i++) {
      lx.push(xArr[i]);
      ly.push(yArr[j]);
      lz.push(row[i] ?? null);
    }
    lx.push(null); ly.push(null); lz.push(null);
  }
  // Lines along Y for each constant X column
  for (let i = 0; i < nx; i++) {
    for (let j = 0; j < ny; j++) {
      const row = zGrid[j] || [];
      lx.push(xArr[i]);
      ly.push(yArr[j]);
      lz.push(row[i] ?? null);
    }
    lx.push(null); ly.push(null); lz.push(null);
  }
  const finiteZ = lz.filter(v => typeof v === "number" && Number.isFinite(v));
  const cmin = finiteZ.length ? Math.min(...finiteZ) : 0;
  const cmax = finiteZ.length ? Math.max(...finiteZ) : 1;
  return [
    {
      type: "scatter3d",
      mode: "lines",
      x: lx,
      y: ly,
      z: lz,
      line: {
        width: 2.6,
        color: lz.map(v => (typeof v === "number" ? v : cmin)),
        colorscale: "Viridis",
        cmin,
        cmax,
        colorbar: { title: zTitle, len: 0.78, thickness: 14 },
      },
      hovertemplate: `${escapeHtml(xTitle)}: %{x:.4g}<br>${escapeHtml(yTitle)}: %{y:.4g}<br>${escapeHtml(zTitle)}: %{z:.4g}<extra></extra>`,
      showlegend: false,
    },
  ];
}

function plotSweepMetric(mKey) {
  const res = state.lastSweepJob?.result;
  if (!res) return;
  state.activeSweepMetric = mKey;
  Object.keys(res.metrics).forEach(k => {
    const b = document.getElementById(`swTab_${k}`);
    if (b) b.className = `btn text-xs py-1 px-2.5 ${k === mKey ? "btn-primary" : "btn-ghost"}`;
  });
  const label = METRIC_META[mKey]?.label || mKey;
  const xBaseLabel = `${res.axis1.element_id || res.axis1.target}.${res.axis1.param}`;
  const ctrl2d = document.getElementById("sweep2dControls");
  const plotEl = document.getElementById("sweepPlot");
  if (ctrl2d) ctrl2d.classList.toggle("hidden", res.mode !== "2d");

  const layoutBase = {
    paper_bgcolor: "#020617",
    plot_bgcolor: "#0f172a",
    font: { color: "#e2e8f0", size: 12 },
    margin: { t: 42, r: 30, b: 50, l: 65 },
  };
  if (res.mode === "1d") {
    if (plotEl) plotEl.style.height = "380px";
    Plotly.newPlot("sweepPlot", [{
      x: res.x,
      y: res.metrics[mKey],
      type: "scatter",
      mode: "lines+markers",
      line: { color: "#38bdf8", width: 2.5 },
      marker: { size: 6 },
    }], {
      ...layoutBase,
      title: `${label} 随 ${xBaseLabel} 变化`,
      xaxis: { title: xBaseLabel, gridcolor: "#1e293b" },
      yaxis: { title: label, gridcolor: "#1e293b" },
    }, PLOTLY_CONFIG);
  } else {
    const yBaseLabel = `${res.axis2.element_id || res.axis2.target}.${res.axis2.param}`;
    const viewMode = document.getElementById("sweep2dViewMode")?.value || "mesh3d";
    const useDelta = !!document.getElementById("sweep2dDeltaAxis")?.checked;
    const hasNomX = typeof res.nominal_x === "number" && Number.isFinite(res.nominal_x);
    const hasNomY = typeof res.nominal_y === "number" && Number.isFinite(res.nominal_y);
    const xVals = (useDelta && hasNomX) ? res.x.map(v => Number((v - res.nominal_x).toFixed(5))) : res.x;
    const yVals = (useDelta && hasNomY) ? res.y.map(v => Number((v - res.nominal_y).toFixed(5))) : res.y;
    const xTitle = (useDelta && hasNomX) ? `Δ ${xBaseLabel} (名义 ${res.nominal_x})` : xBaseLabel;
    const yTitle = (useDelta && hasNomY) ? `Δ ${yBaseLabel} (名义 ${res.nominal_y})` : yBaseLabel;
    const zGrid = res.metrics[mKey];

    if (viewMode === "heatmap") {
      if (plotEl) plotEl.style.height = "400px";
      Plotly.newPlot("sweepPlot", [{
        x: xVals,
        y: yVals,
        z: zGrid,
        type: "heatmap",
        colorscale: "Viridis",
        colorbar: { title: label },
      }], {
        ...layoutBase,
        title: `${label} 二维敏感度热图`,
        xaxis: { title: xTitle },
        yaxis: { title: yTitle },
      }, PLOTLY_CONFIG);
    } else if (viewMode === "surface3d") {
      if (plotEl) plotEl.style.height = "500px";
      Plotly.newPlot("sweepPlot", [{
        type: "surface",
        x: xVals,
        y: yVals,
        z: zGrid,
        colorscale: "Viridis",
        colorbar: { title: label, len: 0.78, thickness: 14 },
        contours: {
          x: { show: true, color: "rgba(226,232,240,0.45)", width: 1.5 },
          y: { show: true, color: "rgba(226,232,240,0.45)", width: 1.5 },
          z: { show: false },
        },
        hovertemplate: `${escapeHtml(xTitle)}: %{x:.4g}<br>${escapeHtml(yTitle)}: %{y:.4g}<br>${escapeHtml(label)}: %{z:.4g}<extra></extra>`,
      }], {
        ...layoutBase,
        margin: { t: 44, r: 20, b: 18, l: 20 },
        title: `${label} 三维曲面变化`,
        scene: {
          xaxis: { title: xTitle, gridcolor: "#334155", backgroundcolor: "#0b1220", showbackground: true },
          yaxis: { title: yTitle, gridcolor: "#334155", backgroundcolor: "#0b1220", showbackground: true },
          zaxis: { title: label, gridcolor: "#334155", backgroundcolor: "#0b1220", showbackground: true },
          // Equivalent to MATLAB view(45, 30)
          camera: { eye: { x: 1.55, y: -1.55, z: 1.05 } },
          aspectmode: "cube",
        },
      }, PLOTLY_CONFIG);
    } else {
      // Default: 3D wireframe mesh (MATLAB mesh(X, Y, Z, 'FaceAlpha', 0) + view(45, 30))
      if (plotEl) plotEl.style.height = "500px";
      const traces = _build3dWireframeMeshTraces(xVals, yVals, zGrid, xTitle, yTitle, label);
      Plotly.newPlot("sweepPlot", traces, {
        ...layoutBase,
        margin: { t: 44, r: 20, b: 18, l: 20 },
        title: `${label} 三维网格曲面（Mesh 透明线框）`,
        scene: {
          xaxis: { title: xTitle, gridcolor: "#334155", backgroundcolor: "#0b1220", showbackground: true },
          yaxis: { title: yTitle, gridcolor: "#334155", backgroundcolor: "#0b1220", showbackground: true },
          zaxis: { title: label, gridcolor: "#334155", backgroundcolor: "#0b1220", showbackground: true },
          camera: { eye: { x: 1.55, y: -1.55, z: 1.05 } },
          aspectmode: "cube",
        },
      }, PLOTLY_CONFIG);
    }
  }
}

function exportSweepCsv() {
  const res = state.lastSweepJob?.result;
  if (!res) return;
  const mKeys = Object.keys(res.metrics);
  let lines = [];
  if (res.mode === "1d") {
    lines.push([res.axis1.param, ...mKeys].join(","));
    res.x.forEach((xv, i) => {
      lines.push([xv, ...mKeys.map(k => res.metrics[k][i] ?? "")].join(","));
    });
  } else {
    lines.push([res.axis1.param, res.axis2.param, ...mKeys].join(","));
    res.y.forEach((yv, j) => {
      res.x.forEach((xv, i) => {
        lines.push([xv, yv, ...mKeys.map(k => res.metrics[k][j][i] ?? "")].join(","));
      });
    });
  }
  const blob = new Blob([lines.join("\n")], { type: "text/csv;charset=utf-8" });
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = `opticbench_sweep_${state.lastSweepJob.job_id}.csv`;
  a.click();
}

// ---------- AI Assistant Drawer ----------
function toggleAiDrawer() {
  const drawer = document.getElementById("aiDrawer");
  drawer.classList.toggle("hidden");
  // Resize Plotly plots after layout width changes
  setTimeout(() => {
    ["layoutPlotly", "spotPlotly", "chromPlot", "sweepPlot", "zCorePlotMain", "zPopAxialHeatmap", "zPopAxialCurves", "zPopSlice2d", "zPopSlice1d"].forEach(id => {
      const el = document.getElementById(id);
      if (el && el.data) Plotly.Plots.resize(el);
    });
  }, 60);
}

function toggleAiConfig() {
  document.getElementById("aiConfigBox").classList.toggle("hidden");
}

function toggleAiKeyVisibility() {
  const inp = document.getElementById("aiApiKey");
  inp.type = inp.type === "password" ? "text" : "password";
}

function autoResizeAiInput(el) {
  if (!el) return;
  el.style.height = "auto";
  el.style.height = Math.min(Math.max(el.scrollHeight, 38), 160) + "px";
}

function handleAiInputKeydown(event) {
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
    event.preventDefault();
    sendAiChat();
  }
}

function updateAiConnBadge(ok, label) {
  const b = document.getElementById("aiConnBadge");
  if (!b) return;
  if (ok === true) {
    b.className = "badge bg-emerald-900/70 text-emerald-300 border border-emerald-700/60";
    b.textContent = label || "API 已连";
  } else if (ok === false) {
    b.className = "badge bg-red-900/70 text-red-300 border border-red-700/60";
    b.textContent = label || "连接失败";
  } else {
    b.className = "badge bg-slate-800 text-slate-400";
    b.textContent = label || "离线规则";
  }
}

function setAiConfigStatus(kind, text) {
  const box = document.getElementById("aiConfigStatus");
  if (!box) return;
  if (!text) {
    box.classList.add("hidden");
    box.textContent = "";
    return;
  }
  box.classList.remove("hidden");
  if (kind === "ok") {
    box.className = "rounded-md p-2 text-[11px] leading-relaxed break-words select-text bg-emerald-950/70 border border-emerald-700/60 text-emerald-200";
  } else if (kind === "err") {
    box.className = "rounded-md p-2 text-[11px] leading-relaxed break-words select-text bg-red-950/70 border border-red-700/70 text-red-200";
  } else {
    box.className = "rounded-md p-2 text-[11px] leading-relaxed break-words select-text bg-slate-900 border border-slate-700 text-slate-300";
  }
  box.textContent = text;
}

let aiPrevSpecBackup = null;
let aiChatHistory = [];

function clearAiChatHistory() {
  aiChatHistory = [];
  window._aiSessionId = null;
  const box = document.getElementById("aiMessages");
  if (box) {
    box.innerHTML = `<div class="bg-slate-800/80 rounded-lg p-2.5 text-slate-300 leading-relaxed select-text">已开启新对话（保留当前光路与已安装的专项包）。直接告诉我需要搭建、仿真、分析或定制指标包的需求即可。</div>`;
  }
}

let _aiStoredConfig = { api_base: "", model: "", has_api_key: false, key_masked: "" };

async function loadAiConfig() {
  const autoApply = localStorage.getItem("ob_ai_auto_apply");
  const autoCb = document.getElementById("aiAutoApplyBuild");
  if (autoCb) autoCb.checked = autoApply === null ? true : autoApply === "1";

  // Migrate any legacy plaintext key out of localStorage into OS-protected Windows DPAPI store
  const legacyBase = localStorage.getItem("ob_ai_base") || "";
  const legacyKey = localStorage.getItem("ob_ai_key") || "";
  const legacyModel = localStorage.getItem("ob_ai_model") || "";
  const legacyEffort = localStorage.getItem("ob_ai_reasoning_effort") || "auto";
  if (legacyKey || legacyBase || legacyModel) {
    try {
      const mr = await fetch("/api/ai/config", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          api_base: legacyBase,
          api_key: legacyKey || null,
          keep_existing_key: !legacyKey,
          model: legacyModel,
          reasoning_effort: legacyEffort,
        }),
      });
      if (mr.ok) {
        localStorage.removeItem("ob_ai_key");
        localStorage.removeItem("ob_ai_base");
        localStorage.removeItem("ob_ai_model");
      }
    } catch (e) {}
  }

  try {
    const r = await fetch("/api/ai/config");
    if (r.ok) {
      _aiStoredConfig = await r.json();
    }
  } catch (e) {}

  const base = _aiStoredConfig.api_base || "";
  const model = _aiStoredConfig.model || "";
  const effort = _aiStoredConfig.reasoning_effort || legacyEffort || "auto";
  document.getElementById("aiApiBase").value = base;
  document.getElementById("aiApiKey").value = "";
  document.getElementById("aiApiKey").placeholder = _aiStoredConfig.has_api_key
    ? `已通过本机加密存储 (${_aiStoredConfig.key_masked})，留空则沿用`
    : "API Key (sk-...，本地 Ollama 可留空)";
  document.getElementById("aiModel").value = model;
  const effSel = document.getElementById("aiReasoningEffort");
  if (effSel) effSel.value = effort;
  if (base && (_aiStoredConfig.has_api_key || base.includes("127.0.0.1") || base.includes("localhost"))) {
    updateAiConnBadge(true, model || "已配置");
  } else {
    updateAiConnBadge(null, "离线规则");
  }
}

function saveAiAutoApply() {
  const cb = document.getElementById("aiAutoApplyBuild");
  if (cb) localStorage.setItem("ob_ai_auto_apply", cb.checked ? "1" : "0");
}

function renderAiMarkdownSafe(mdText) {
  const lines = String(mdText || "").replace(/\r\n/g, "\n").split("\n");
  const fmtInline = s => escapeHtml(s)
    .replace(/\*\*(.+?)\*\*/g, '<strong class="text-slate-100 font-semibold">$1</strong>')
    .replace(/`([^`]+)`/g, '<code class="px-1 py-0.5 rounded bg-slate-900 text-sky-300 font-mono text-[11px]">$1</code>');

  const out = [];
  let inList = false;
  for (const raw of lines) {
    const line = raw.trimEnd();
    if (!line.trim()) {
      if (inList) { out.push("</ul>"); inList = false; }
      continue;
    }
    const hMatch = line.match(/^#{1,4}\s+(.+)$/);
    if (hMatch) {
      if (inList) { out.push("</ul>"); inList = false; }
      out.push(`<div class="font-semibold text-violet-300 text-[12px] pt-1">${fmtInline(hMatch[1])}</div>`);
      continue;
    }
    const liMatch = line.match(/^\s*(?:[-*•]|\d+\.)\s+(.+)$/);
    if (liMatch) {
      if (!inList) { out.push('<ul class="list-disc pl-4 space-y-0.5 text-slate-200">'); inList = true; }
      out.push(`<li>${fmtInline(liMatch[1])}</li>`);
      continue;
    }
    if (inList) { out.push("</ul>"); inList = false; }
    out.push(`<p class="text-slate-200">${fmtInline(line)}</p>`);
  }
  if (inList) out.push("</ul>");
  return out.join("");
}

function applyAiBenchBuild(newSpec, runCheckAfter = false) {
  if (!newSpec) return;
  if (state.spec) aiPrevSpecBackup = structuredClone(state.spec);
  state.spec = structuredClone(newSpec);
  renderBench();
  refreshAllSweepAxes();
  syncChromRangeFromSource();
  if (zemaxState.activeTab === "zemax") {
    switchMainTab("bench");
  }
  if (runCheckAfter) {
    runAnalyze();
  }
}

function undoAiBenchBuild(btnEl) {
  if (!aiPrevSpecBackup) return;
  state.spec = structuredClone(aiPrevSpecBackup);
  aiPrevSpecBackup = null;
  renderBench();
  refreshAllSweepAxes();
  syncChromRangeFromSource();
  if (btnEl) {
    btnEl.disabled = true;
    btnEl.textContent = "✓ 已恢复原光路";
  }
}

function saveAiReasoningEffort() {
  const effSel = document.getElementById("aiReasoningEffort");
  if (effSel) localStorage.setItem("ob_ai_reasoning_effort", effSel.value || "auto");
}

function getAiReasoningEffort() {
  const effSel = document.getElementById("aiReasoningEffort");
  return (effSel && effSel.value) || localStorage.getItem("ob_ai_reasoning_effort") || "auto";
}

async function testAiConfig(saveOnSuccess = false) {
  const base = document.getElementById("aiApiBase").value.trim();
  const key = document.getElementById("aiApiKey").value.trim();
  const model = document.getElementById("aiModel").value.trim();
  const btnTest = document.getElementById("btnAiTest");
  const btnSave = document.getElementById("btnAiSave");

  // If user cleared all fields and clicked save -> clear back to offline rule mode
  if (saveOnSuccess && !base && !key && !model) {
    clearAiConfig();
    return;
  }

  btnTest.disabled = true;
  btnSave.disabled = true;
  setAiConfigStatus("info", "⏳ 正在发送测试请求验证 API Base / Key / Model 连通性...");
  try {
    const r = await fetch("/api/ai/test", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ api_base: base, api_key: key, model, reasoning_effort: getAiReasoningEffort() }),
    });
    const d = await r.json();
    if (!r.ok || !d.ok) {
      const errMsg = d.error || d.detail || "连接失败，请检查配置";
      setAiConfigStatus("err", `✕ ${errMsg}`);
      updateAiConnBadge(false, "连接异常");
      return false;
    }
    setAiConfigStatus("ok", `✓ ${d.message || "连接成功"}${saveOnSuccess ? "（已通过本机 DPAPI 加密保存）" : ""}`);
    updateAiConnBadge(true, d.model || model || "API 已连");
    if (saveOnSuccess) {
      const sr = await fetch("/api/ai/config", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          api_base: base,
          api_key: key || null,
          keep_existing_key: !key,
          model,
          reasoning_effort: getAiReasoningEffort(),
        }),
      });
      if (sr.ok) {
        _aiStoredConfig = await sr.json();
        document.getElementById("aiApiKey").value = "";
        document.getElementById("aiApiKey").placeholder = _aiStoredConfig.has_api_key
          ? `已通过本机加密存储 (${_aiStoredConfig.key_masked})，同服务留空可沿用`
          : "API Key (sk-...，本地 Ollama 可留空)";
        localStorage.removeItem("ob_ai_key");
      }
    }
    return true;
  } catch (e) {
    setAiConfigStatus("err", `✕ 无法请求本地后端检测接口：${e.message}`);
    updateAiConnBadge(false, "连接异常");
    return false;
  } finally {
    btnTest.disabled = false;
    btnSave.disabled = false;
  }
}

async function saveAiConfig() {
  await testAiConfig(true);
}

async function clearAiConfig() {
  localStorage.removeItem("ob_ai_base");
  localStorage.removeItem("ob_ai_key");
  localStorage.removeItem("ob_ai_model");
  try {
    await fetch("/api/ai/config", { method: "DELETE" });
  } catch (e) {}
  _aiStoredConfig = { api_base: "", model: "", has_api_key: false, key_masked: "" };
  document.getElementById("aiApiBase").value = "";
  document.getElementById("aiApiKey").value = "";
  document.getElementById("aiApiKey").placeholder = "API Key (sk-...，本地 Ollama 可留空)";
  document.getElementById("aiModel").value = "";
  setAiConfigStatus("info", "已清空本机加密 API 配置，当前使用内置离线光学规则助手。");
  updateAiConnBadge(null, "离线规则");
}

async function copyTextSafe(text, btnEl) {
  let ok = false;
  try {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      await navigator.clipboard.writeText(text);
      ok = true;
    }
  } catch (e) {
    ok = false;
  }
  if (!ok) {
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.focus();
    ta.select();
    try {
      ok = document.execCommand("copy");
    } catch (e) {
      ok = false;
    }
    document.body.removeChild(ta);
  }
  if (btnEl) {
    const orig = btnEl.textContent;
    btnEl.textContent = ok ? "✓ 已复制" : "复制失败";
    setTimeout(() => { btnEl.textContent = orig; }, 1400);
  }
}

async function applyAiUiSync(uiSync, replyDiv) {
  if (!uiSync || typeof uiSync !== "object") return { syncedZemax: false, syncedBench: false };
  let syncedZemax = false;
  let syncedBench = false;

  if (uiSync.bench_spec) {
    applyAiBenchBuild(uiSync.bench_spec, false);
    syncedBench = true;
  }
  if (uiSync.lensbench_analysis) {
    try { renderAnalysisResult(uiSync.lensbench_analysis); } catch (e) {}
  }
  if (uiSync.chamber_compare) {
    try {
      const d = uiSync.chamber_compare;
      if (d.chamber && d.chamber.full) renderAnalysisResult(d.chamber.full);
      const box = document.getElementById("compareBox");
      if (box) box.classList.remove("hidden");
      const rows = [
        ["有效焦距 EFFL (mm)", "effl_mm"],
        ["后截距 / 焦点深度 BFL (mm)", "bfl_mm"],
        ["总长 TOTR (mm)", "totr_mm"],
        ["轴上 RMS 弥散斑 (µm)", "rms_spot_um"],
        ["Strehl 比", "strehl"],
        ["色焦移 (µm)", "focal_shift_um"],
      ];
      const tbl = document.getElementById("compareTable");
      if (tbl) {
        tbl.innerHTML = `<table class="w-full text-left border-collapse">
          <thead><tr class="border-b border-slate-700 text-slate-400">
            <th class="py-1.5">指标</th><th class="py-1.5">纯空气基线</th><th class="py-1.5">当前样品环境</th><th class="py-1.5">偏差 (Δ)</th>
          </tr></thead><tbody>
          ${rows.map(([label, key]) => {
            const va = d.air?.summary?.[key], vc = d.chamber?.summary?.[key], vd = d.delta_chamber_minus_air?.[key];
            const sign = vd > 0 ? "+" : "";
            return `<tr class="border-b border-slate-800">
              <td class="py-1.5 text-slate-300">${label}</td>
              <td class="py-1.5">${fmtNum(va, 4)}</td>
              <td class="py-1.5 text-emerald-300 font-medium">${fmtNum(vc, 4)}</td>
              <td class="py-1.5 font-mono ${vd ? "text-amber-300" : "text-slate-500"}">${vd != null ? sign + fmtNum(vd, 4) : "—"}</td>
            </tr>`;
          }).join("")}</tbody></table>`;
      }
    } catch (e) {}
  }
  if (uiSync.chromatic_result) {
    try { renderChromaticResult(uiSync.chromatic_result); } catch (e) {}
  }
  if (uiSync.sweep_result) {
    try { renderSweepResult(uiSync.sweep_result); } catch (e) {}
  }
  if (uiSync.metric_packs_updated || uiSync.metric_results) {
    try {
      await loadMetricPacks();
      if (Array.isArray(uiSync.metric_results) && uiSync.metric_results.length) {
        const merged = new Map((state.metricResults || []).map(x => [x.metric_id, x]));
        uiSync.metric_results.forEach(item => merged.set(item.metric_id, item));
        state.metricResults = Array.from(merged.values());
      }
      renderMetricPacksPanel();
      if (uiSync.metric_packs_updated) {
        const det = document.getElementById("specializedPacksDetails");
        if (det) det.open = true;
      }
    } catch (e) {}
  }
  if (uiSync.zemax_status) {
    try { updateZemaxStatusUI(uiSync.zemax_status); } catch (e) {}
  }
  if (uiSync.zemax_core_result) {
    try {
      const zres = uiSync.zemax_core_result;
      zemaxState.coreResult = zres;
      renderZemaxCoreSummary(zres);
      renderZemaxComparison(zres);
      document.getElementById("zCorePlotWrap").classList.remove("hidden");
      const firstTab = zres.spot ? "spot" : zres.wavefront ? "wavefront" : zres.huygens_psf ? "huygens_psf" : zres.mtf ? "mtf" : "chromatic";
      switchZemaxCorePlotTab(firstTab);
      syncedZemax = true;
    } catch (e) {}
  }
  if (uiSync.zemax_pop_result) {
    try {
      zemaxState.popResult = uiSync.zemax_pop_result;
      renderZemaxPopResults(uiSync.zemax_pop_result);
      syncedZemax = true;
    } catch (e) {}
  }

  // Quick navigation pills when AI updated Zemax / specialized pack
  const navBar = document.createElement("div");
  navBar.className = "flex flex-wrap gap-1.5 pt-1";
  if (syncedZemax && zemaxState.enabled) {
    const btnZ = document.createElement("button");
    btnZ.className = "btn bg-indigo-600 hover:bg-indigo-700 text-white text-[11px] py-1 px-2";
    btnZ.textContent = "↗ 切到 Zemax 深度仿真面板查看结果";
    btnZ.onclick = () => switchMainTab("zemax");
    navBar.appendChild(btnZ);
  }
  if (uiSync.metric_packs_updated) {
    const badge = document.createElement("span");
    badge.className = "badge bg-violet-950 text-violet-200 border border-violet-700/60 py-1 px-2";
    badge.textContent = `✓ 已热加载专项包：${uiSync.metric_packs_updated.pack_name}`;
    navBar.appendChild(badge);
  }
  if (uiSync.catalog_updated) {
    try { await loadHealth(); } catch (e) {}
    const badge = document.createElement("span");
    badge.className = "badge bg-emerald-950 text-emerald-200 border border-emerald-700/60 py-1 px-2";
    badge.textContent = "✓ 联网模型已永久加入本地元件库";
    navBar.appendChild(badge);
  }
  if (uiSync.harness_updated) {
    const badge = document.createElement("span");
    badge.className = "badge bg-sky-950 text-sky-200 border border-sky-700/60 py-1 px-2";
    badge.textContent = "✓ Harness 技能已保存并热生效";
    navBar.appendChild(badge);
  }
  if (navBar.childNodes.length && replyDiv) {
    replyDiv.appendChild(navBar);
  }
  return { syncedZemax, syncedBench };
}

let _activeAiRun = null;

async function cancelAiChat() {
  if (!_activeAiRun) return;
  const run = _activeAiRun;
  run.cancelledByUser = true;
  const btnStop = document.getElementById("btnAiStop");
  if (btnStop) {
    btnStop.disabled = true;
    btnStop.textContent = "停止中...";
  }
  try {
    await fetch(`/api/ai/chat/cancel/${encodeURIComponent(run.runId)}`, { method: "POST" });
  } catch (e) {}
  // Give backend up to 2.5s to return partial results gracefully; otherwise abort fetch to unlock UI
  setTimeout(() => {
    if (_activeAiRun === run && run.controller) {
      try { run.controller.abort(); } catch (e) {}
    }
  }, 2500);
}

function _renderAiPendingStatus(pendingDiv, st) {
  if (!pendingDiv || !st || !st.found) return;
  const elapsed = typeof st.elapsed_s === "number" ? `${st.elapsed_s.toFixed(0)}s` : "";
  const label = st.current_label || "AI 正在处理中...";
  const head = `<div class="flex items-center justify-between gap-2 text-slate-200 not-italic font-medium">
    <span>⏳ ${escapeHtml(label)}</span>
    <span class="text-[11px] text-slate-400 font-mono">${escapeHtml(elapsed)}</span>
  </div>`;
  const steps = Array.isArray(st.steps_done) ? st.steps_done : [];
  let body = "";
  if (steps.length) {
    const rows = steps.slice(-6).map(t => {
      const mark = t.ok ? `<span class="text-emerald-400">✓</span>` : `<span class="text-rose-400">✗</span>`;
      const ms = typeof t.elapsed_ms === "number" ? (t.elapsed_ms >= 1000 ? `${(t.elapsed_ms / 1000).toFixed(1)}s` : `${t.elapsed_ms}ms`) : "";
      return `<div class="text-[11px] text-slate-400 flex items-center justify-between gap-2">
        <span class="truncate">${mark} ${escapeHtml(t.label || t.tool)} · ${escapeHtml(t.brief || t.summary || "")}</span>
        <span class="shrink-0 font-mono text-[10px] text-slate-500">${escapeHtml(ms)}</span>
      </div>`;
    }).join("");
    body = `<div class="mt-1.5 pt-1.5 border-t border-slate-700/60 space-y-0.5 not-italic">${rows}</div>`;
  }
  pendingDiv.innerHTML = head + body;
}

async function sendAiChat() {
  const inp = document.getElementById("aiInput");
  const btnSend = document.getElementById("btnAiSend");
  const btnStop = document.getElementById("btnAiStop");
  const msg = inp.value.trim();
  if (!msg || _activeAiRun) return;
  inp.value = "";
  autoResizeAiInput(inp);

  const box = document.getElementById("aiMessages");
  const userDiv = document.createElement("div");
  userDiv.className = "bg-sky-900/50 rounded-lg p-2.5 text-slate-100 ml-6 whitespace-pre-wrap break-words select-text";
  userDiv.textContent = msg;
  box.appendChild(userDiv);

  const pendingDiv = document.createElement("div");
  pendingDiv.className = "bg-slate-800/60 rounded-lg p-2.5 text-slate-400 italic";
  pendingDiv.textContent = "⏳ AI 正在思考并调用光学工具执行...";
  box.appendChild(pendingDiv);
  box.scrollTop = box.scrollHeight;

  const runId = `airun-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 7)}`;
  const controller = new AbortController();
  const runState = { runId, controller, cancelledByUser: false, timer: null };
  _activeAiRun = runState;

  btnSend.disabled = true;
  if (btnStop) {
    btnStop.disabled = false;
    btnStop.textContent = "■ 停止";
    btnStop.classList.remove("hidden");
  }

  runState.timer = setInterval(async () => {
    if (_activeAiRun !== runState) return;
    try {
      const sr = await fetch(`/api/ai/chat/status/${encodeURIComponent(runId)}`);
      if (sr.ok) {
        const st = await sr.json();
        _renderAiPendingStatus(pendingDiv, st);
        box.scrollTop = box.scrollHeight;
      }
    } catch (e) {}
  }, 900);

  const autoApply = !!(document.getElementById("aiAutoApplyBuild")?.checked);
  let r, d;
  try {
    r = await fetch("/api/ai/chat", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      signal: controller.signal,
      body: JSON.stringify({
        message: msg,
        spec: state.spec,
        api_base: document.getElementById("aiApiBase")?.value.trim() || _aiStoredConfig.api_base || null,
        api_key: document.getElementById("aiApiKey")?.value.trim() || null,
        model: document.getElementById("aiModel")?.value.trim() || _aiStoredConfig.model || null,
        reasoning_effort: getAiReasoningEffort(),
        allow_auto_apply: autoApply,
        session_id: window._aiSessionId || null,
        run_id: runId,
        history: aiChatHistory.slice(-8),
        last_analysis: state.lastAnalysis ? {
          spec_sha256: state.lastAnalysis.spec_sha256,
          evidence_ids: state.lastAnalysis.evidence_ids,
          paraxial: state.lastAnalysis.paraxial?.data,
          spot: state.lastAnalysis.spot?.data,
        } : null,
      }),
    });
    d = await r.json();
  } catch (e) {
    r = { ok: false };
    if (runState.cancelledByUser || e.name === "AbortError") {
      d = { detail: "已手动中止本轮 AI 执行。" };
    } else {
      d = { detail: `网络或后端请求失败: ${e.message}` };
    }
  } finally {
    if (runState.timer) clearInterval(runState.timer);
    if (_activeAiRun === runState) _activeAiRun = null;
    btnSend.disabled = false;
    if (btnStop) {
      btnStop.classList.add("hidden");
      btnStop.disabled = false;
      btnStop.textContent = "■ 停止";
    }
    pendingDiv.remove();
  }

  const replyText = r.ok ? d.reply : `请求失败: ${d.detail}`;
  if (r.ok) {
    if (d.session_id) window._aiSessionId = d.session_id;
    aiChatHistory.push({ role: "user", content: msg });
    aiChatHistory.push({ role: "assistant", content: replyText });
    if (aiChatHistory.length > 16) aiChatHistory = aiChatHistory.slice(-16);
  }

  const replyDiv = document.createElement("div");
  replyDiv.className = "bg-slate-800/80 rounded-lg p-2.5 text-slate-200 space-y-2 select-text";

  const headRow = document.createElement("div");
  headRow.className = "flex items-center justify-between text-[10px] text-slate-400 pb-1 border-b border-slate-700/60";
  const tagSpan = document.createElement("span");
  const effTag = r.ok && d.reasoning_effort && d.reasoning_effort !== "auto" ? ` · 思考:${d.reasoning_effort}` : "";
  const modeTag = d.mode === "llm_agent" ? " · Agent" : "";
  tagSpan.textContent = r.ok ? (d.mode && d.mode.startsWith("llm") ? `✦ ${d.model || "LLM"}${modeTag}${effTag}` : "✦ 内置规则助手") : "⚠ 请求异常";
  const copyBtn = document.createElement("button");
  copyBtn.type = "button";
  copyBtn.className = "text-slate-400 hover:text-sky-300 px-1.5 py-0.5 rounded hover:bg-slate-700/60 transition";
  copyBtn.textContent = "复制";
  copyBtn.onclick = () => copyTextSafe(replyText, copyBtn);
  headRow.appendChild(tagSpan);
  headRow.appendChild(copyBtn);
  replyDiv.appendChild(headRow);

  if (r.ok && d.reasoning_note) {
    const noteDiv = document.createElement("div");
    noteDiv.className = "text-[10px] text-amber-300/90 bg-amber-950/40 border border-amber-800/50 rounded px-2 py-1";
    noteDiv.textContent = `ℹ ${d.reasoning_note}`;
    replyDiv.appendChild(noteDiv);
  }

  // Active Skill Badges
  if (r.ok && Array.isArray(d.active_skills) && d.active_skills.length) {
    const skBar = document.createElement("div");
    skBar.className = "flex flex-wrap gap-1";
    d.active_skills.forEach(sn => {
      const sp = document.createElement("span");
      sp.className = "badge bg-emerald-950/70 text-emerald-300 border border-emerald-700/50 text-[10px]";
      sp.textContent = `📘 Skill: ${sn}`;
      skBar.appendChild(sp);
    });
    replyDiv.appendChild(skBar);
  }

  // Collapsible Tool Execution Trace
  if (r.ok && Array.isArray(d.tool_trace) && d.tool_trace.length) {
    const tDet = document.createElement("details");
    tDet.className = "rounded bg-slate-950/80 border border-sky-800/50 px-2 py-1.5";
    const tSum = document.createElement("summary");
    tSum.className = "cursor-pointer text-[11px] text-sky-300 font-medium select-none";
    const labels = d.tool_trace.map(t => `${t.ok ? "✓" : "✕"}${t.label}`).join(" → ");
    tSum.textContent = `🔧 已自动调用 ${d.tool_trace.length} 项工具：${labels}`;
    const tList = document.createElement("div");
    tList.className = "mt-1.5 pt-1.5 border-t border-slate-800 space-y-1 text-[10px]";
    d.tool_trace.forEach(t => {
      const row = document.createElement("div");
      row.className = "flex items-center justify-between gap-2 text-slate-300";
      row.innerHTML = `<span><span class="${t.ok ? "text-emerald-400" : "text-red-400"}">${t.ok ? "✓" : "✕"}</span> <strong>${escapeHtml(t.label)}</strong> · ${escapeHtml(t.brief || "")}</span><span class="text-slate-500 font-mono shrink-0">${t.elapsed_ms}ms</span>`;
      tList.appendChild(row);
    });
    tDet.appendChild(tSum);
    tDet.appendChild(tList);
    replyDiv.appendChild(tDet);
  }

  if (r.ok && d.reasoning) {
    const det = document.createElement("details");
    det.className = "rounded bg-slate-900/70 border border-slate-700/70 px-2 py-1.5";
    const sum = document.createElement("summary");
    sum.className = "cursor-pointer text-[11px] text-violet-300/90 font-medium select-none";
    sum.textContent = "💭 思考过程（点击展开）";
    const rBody = document.createElement("div");
    rBody.className = "mt-1.5 pt-1.5 border-t border-slate-800 text-[11px] text-slate-400 whitespace-pre-wrap break-words leading-relaxed select-text";
    rBody.textContent = d.reasoning;
    det.appendChild(sum);
    det.appendChild(rBody);
    replyDiv.appendChild(det);
  }

  const bodyDiv = document.createElement("div");
  bodyDiv.className = "space-y-1.5 break-words leading-relaxed select-text";
  bodyDiv.innerHTML = renderAiMarkdownSafe(replyText);
  replyDiv.appendChild(bodyDiv);

  // Sync tool outputs directly to the active workbench / Zemax / metric pack panels
  let syncInfo = { syncedZemax: false, syncedBench: false };
  if (r.ok && d.ui_sync && Object.keys(d.ui_sync).length) {
    syncInfo = await applyAiUiSync(d.ui_sync, replyDiv);
  }

  if (r.ok && d.proposal && d.proposal.proposal_type === "bench_build") {
    const p = d.proposal;
    const didAuto = syncInfo.syncedBench || autoApply;
    if (didAuto && !syncInfo.syncedBench) {
      applyAiBenchBuild(p.spec, false);
    }
    const card = document.createElement("div");
    card.className = "mt-2 p-2.5 rounded-lg bg-slate-900 border border-emerald-700/60 space-y-2";
    const stepsHtml = (p.steps || [])
      .map(
        (st, i) =>
          `<div class="flex items-start justify-between gap-2 text-[11px] bg-slate-950/70 rounded px-2 py-1">
            <div><span class="text-emerald-300 font-semibold">${i + 1}. ${escapeHtml(st.role)}</span> · <span class="text-slate-200">${escapeHtml(st.matched)}</span></div>
            <span class="text-slate-400 shrink-0 font-mono">距 ${st.spacing_mm}mm</span>
          </div>`
      )
      .join("");
    card.innerHTML = `
      <div class="flex items-center justify-between gap-2">
        <div class="font-semibold text-emerald-300 text-xs">${didAuto ? "✓ 已自动搭建到工作台" : "⚡ 光路搭建方案已就绪"}</div>
        <span class="badge bg-emerald-950 text-emerald-300">${p.mode === "append" ? "追加元件" : "整套搭台"}</span>
      </div>
      <div class="space-y-1">${stepsHtml}</div>
    `;
    const btnRow = document.createElement("div");
    btnRow.className = "flex gap-1.5 pt-0.5";
    if (didAuto) {
      const btnRun = document.createElement("button");
      btnRun.className = "btn btn-primary text-xs flex-1";
      btnRun.textContent = "▶ 立即体检预览";
      btnRun.onclick = () => runAnalyze();
      const btnUndo = document.createElement("button");
      btnUndo.className = "btn btn-ghost text-xs";
      btnUndo.textContent = "↩ 撤回";
      btnUndo.onclick = () => undoAiBenchBuild(btnUndo);
      btnRow.appendChild(btnRun);
      btnRow.appendChild(btnUndo);
    } else {
      const btnApply = document.createElement("button");
      btnApply.className = "btn btn-emerald text-xs flex-1";
      btnApply.textContent = "⚡ 一键搭到工作台并体检";
      btnApply.onclick = () => {
        applyAiBenchBuild(p.spec, true);
        btnApply.textContent = "✓ 已应用并开始体检";
      };
      btnRow.appendChild(btnApply);
    }
    card.appendChild(btnRow);
    replyDiv.appendChild(card);
  } else if (r.ok && d.proposal && d.proposal.proposal_type === "invalid") {
    const errCard = document.createElement("div");
    errCard.className = "mt-1 p-2 rounded bg-amber-950/50 border border-amber-700/60 text-[11px] text-amber-200";
    errCard.textContent = `⚠ ${d.proposal.error || "自动执行提案校验未通过"}`;
    replyDiv.appendChild(errCard);
  } else if (r.ok && d.proposal && d.proposal.proposal_type === "custom_metric") {
    const rec = d.proposal.recipe;
    const card = document.createElement("div");
    card.className = "mt-2 p-2 rounded bg-slate-900 border border-violet-700/60 space-y-1.5";
    card.innerHTML = `
      <div class="font-semibold text-violet-300">自定义指标配方：${rec.name} (${rec.unit || "无量纲"})</div>
      <div class="font-mono text-[10px] text-sky-300 break-all">${rec.source_kind}: ${rec.expression}</div>
    `;
    const btn = document.createElement("button");
    btn.className = "btn btn-emerald text-xs w-full";
    btn.textContent = "🧪 试算验真并加入专项指标面板";
    btn.onclick = async () => {
      btn.disabled = true;
      btn.textContent = "试算验真中...";
      const tr = await fetch("/api/metrics/custom", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ spec: state.spec, recipe: rec, save: true }),
      });
      const td = await tr.json();
      if (!tr.ok) {
        btn.disabled = false;
        btn.textContent = `❌ 验真失败: ${td.detail}`;
        return;
      }
      btn.textContent = `✓ 已加入！当前试算值 = ${td.trial_result.value} ${rec.unit || ""}`;
      await loadMetricPacks();
      const updated = new Map((state.metricResults || []).map(x => [x.metric_id, x]));
      updated.set(td.trial_result.metric_id, td.trial_result);
      state.metricResults = Array.from(updated.values());
      renderMetricPacksPanel();
      const det = document.getElementById("specializedPacksDetails");
      if (det) det.open = true;
    };
    card.appendChild(btn);
    replyDiv.appendChild(card);
  } else if (r.ok && d.proposal && d.proposal.proposal_type === "sweep_plan") {
    const btn = document.createElement("button");
    btn.className = "btn btn-emerald text-xs w-full mt-2";
    btn.textContent = `▶ 应用提案并填入扫描区：${d.proposal.summary}`;
    btn.onclick = () => applyAiSweepProposal(d.proposal.sweep);
    replyDiv.appendChild(btn);
  } else if (r.ok && d.proposal && d.proposal.proposal_type === "catalog_suggest") {
    const picks = (d.proposal.groups || []).map(g => (g.candidates || [])[0]).filter(Boolean);
    if (picks.length > 1) {
      const allBtn = document.createElement("button");
      allBtn.className = "btn btn-emerald text-xs w-full mt-1";
      allBtn.textContent = `⚡ 一键全部加入光路（共 ${picks.length} 件）`;
      allBtn.onclick = () => {
        picks.forEach(item => addStockItemToBench(item));
        allBtn.disabled = true;
        allBtn.textContent = `✓ 已全部加入工作台`;
      };
      replyDiv.appendChild(allBtn);
    }
    (d.proposal.groups || []).forEach(g => {
      const first = (g.candidates || [])[0];
      if (!first) return;
      const btn = document.createElement("button");
      btn.className = "btn btn-ghost text-xs w-full mt-1";
      btn.textContent = `＋ 单独加入 ${g.role}: ${first.vendor} ${first.part_no}${first.efl_mm ? ` (f=${first.efl_mm}mm)` : ""}`;
      btn.onclick = () => addStockItemToBench(first);
      replyDiv.appendChild(btn);
    });
  }
  box.appendChild(replyDiv);
  box.scrollTop = box.scrollHeight;
}

function applyAiSweepProposal(sw) {
  const ax1 = sw.axis1;
  document.getElementById("ax1Target").value = ax1.target === "element" ? `element:${ax1.element_id}` : ax1.target;
  refreshSweepAxisOptions(1);
  document.getElementById("ax1Param").value = ax1.param;
  document.getElementById("ax1Start").value = ax1.start;
  document.getElementById("ax1Stop").value = ax1.stop;
  document.getElementById("ax1Steps").value = ax1.steps;
  document.querySelectorAll(".sweep-metric-cb").forEach(cb => {
    cb.checked = (sw.metrics || []).includes(cb.value);
  });
  startSweep();
}

// ============================================================================
// Zemax OpticStudio (ZOS-API) Dual-Tab Deep Simulation Panel
// ============================================================================
const zemaxState = {
  enabled: true,
  installed: true,
  detectedPath: null,
  envOverride: null,
  source: "auto",
  activeTab: "bench",
  status: { connected: false, mode: "disconnected" },
  coreResult: null,
  corePlotTab: "spot",
  popResult: null,
  popJobId: null,
  popPollTimer: null,
  popSliceIndex: 0,
};

function applyZemaxFeatureUI(cfg) {
  if (!cfg) return;
  const enabled = !!cfg.enabled;
  const installed = !!cfg.installed;
  const envOverride = cfg.env_override ?? null;
  zemaxState.enabled = enabled;
  zemaxState.installed = installed;
  zemaxState.detectedPath = cfg.detected_path || null;
  zemaxState.envOverride = envOverride;
  zemaxState.source = cfg.source || "auto";

  const chk = document.getElementById("zemaxEnabledToggle");
  const wrap = document.getElementById("zemaxSwitchWrap");
  const lbl = document.getElementById("zemaxSwitchLabel");
  const tabBtn = document.getElementById("mainTabBtnZemax");
  if (chk) {
    chk.checked = enabled;
    chk.disabled = envOverride !== null;
  }
  if (lbl) {
    lbl.textContent = enabled ? "Zemax 开" : "Zemax 关";
  }
  if (wrap) {
    wrap.className = enabled
      ? "inline-flex items-center gap-1.5 px-2.5 py-1 rounded-lg bg-indigo-950/60 border border-indigo-600/70 text-xs text-indigo-200 cursor-pointer select-none hover:border-indigo-400 transition"
      : "inline-flex items-center gap-1.5 px-2.5 py-1 rounded-lg bg-slate-950 border border-slate-700 text-xs text-slate-400 cursor-pointer select-none hover:border-slate-500 transition";
    const detectDesc = installed
      ? `本机已检测到 OpticStudio${cfg.detected_path ? ` (${cfg.detected_path})` : ""}`
      : "未检测到本机 Zemax OpticStudio";
    const envDesc = envOverride !== null ? " · 已由环境变量 OPTICBENCH_ENABLE_ZEMAX 锁定" : "";
    wrap.title = `${enabled ? "Zemax 集成已开启" : "Zemax 集成已关闭（已隐藏 Zemax 页签与 AI 工具，扫描仅用 LensBench）"} · ${detectDesc}${envDesc}`;
  }
  if (tabBtn) {
    tabBtn.classList.toggle("hidden", !enabled);
  }
  if (!enabled && zemaxState.activeTab === "zemax") {
    switchMainTab("bench");
  }

  // Sync Section 4 sweep engine dropdown
  const engSel = document.getElementById("sweepEngine");
  const optAuto = document.getElementById("optSweepAuto");
  const optZ = document.getElementById("optSweepZemax");
  if (optZ) {
    optZ.disabled = !enabled;
    optZ.hidden = !enabled;
  }
  if (optAuto) {
    optAuto.textContent = enabled ? "引擎: 自动 (LB优先→Zemax)" : "引擎: LensBench（Zemax 已关闭）";
  }
  if (engSel && !enabled && engSel.value === "zemax") {
    engSel.value = "lensbench";
  }

  // Gentle notice inside Zemax tab if user forced it ON without local install
  const connSub = document.getElementById("zemaxConnSub");
  if (connSub && enabled && !installed && !zemaxState.status?.connected) {
    connSub.textContent = "未自动检测到本机 OpticStudio（可检查 ZEMAX_DIR 环境变量，或关闭顶栏「Zemax」开关）";
  }
}

async function toggleZemaxIntegration(enabled) {
  const chk = document.getElementById("zemaxEnabledToggle");
  if (chk) chk.disabled = true;
  try {
    const r = await fetch("/api/settings/zemax", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ enabled: !!enabled }),
    });
    const d = await r.json();
    if (!r.ok) throw new Error(d.detail || `HTTP ${r.status}`);
    applyZemaxFeatureUI(d);
    if (d.zemax_status) updateZemaxStatusUI(d.zemax_status);
    // Refresh Harness extensions list if modal is open
    const extModal = document.getElementById("harnessExtModal");
    if (extModal && !extModal.classList.contains("hidden")) {
      loadHarnessPlugins();
    }
  } catch (e) {
    if (chk) chk.checked = zemaxState.enabled;
    alert("切换 Zemax 开关失败：" + e.message);
  } finally {
    if (chk) chk.disabled = zemaxState.envOverride !== null;
  }
}

const ZEMAX_SPOT_SYMBOLS = ["cross-thin-open", "square-open", "triangle-up-open", "diamond-open", "x-thin-open", "circle-open"];

function switchMainTab(tab) {
  if (tab === "zemax" && !zemaxState.enabled) {
    tab = "bench";
  }
  zemaxState.activeTab = tab;
  const isZ = tab === "zemax";
  document.getElementById("viewBench").classList.toggle("hidden", isZ);
  document.getElementById("viewZemax").classList.toggle("hidden", !isZ);
  document.getElementById("benchTopActions").classList.toggle("hidden", isZ);

  const btnB = document.getElementById("mainTabBtnBench");
  const btnZ = document.getElementById("mainTabBtnZemax");
  btnB.className = isZ
    ? "px-3 py-1 rounded-md font-medium text-slate-300 hover:text-white transition"
    : "px-3 py-1 rounded-md font-medium bg-sky-600 text-white transition";
  btnZ.className = isZ
    ? "px-3 py-1 rounded-md font-medium bg-indigo-600 text-white flex items-center gap-1.5 transition"
    : "px-3 py-1 rounded-md font-medium text-slate-300 hover:text-white flex items-center gap-1.5 transition";

  if (isZ) {
    refreshZemaxStatus();
    setTimeout(() => {
      ["zCorePlotMain", "zPopAxialHeatmap", "zPopAxialCurves", "zPopSlice2d", "zPopSlice1d"].forEach(id => {
        const el = document.getElementById(id);
        if (el && el.data) Plotly.Plots.resize(el);
      });
    }, 60);
  }
}

function setZemaxError(msg) {
  const box = document.getElementById("zemaxErrBox");
  if (!msg) {
    box.classList.add("hidden");
    box.textContent = "";
  } else {
    box.classList.remove("hidden");
    box.textContent = msg;
  }
}

function escapeHtml(s) {
  return String(s ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function setZemaxWarnings(list) {
  const box = document.getElementById("zemaxWarnBox");
  if (!list || !list.length) {
    box.classList.add("hidden");
    box.innerHTML = "";
  } else {
    box.classList.remove("hidden");
    box.innerHTML = list.map(w => `<div>⚠ ${escapeHtml(String(w))}</div>`).join("");
  }
}

function updateZemaxStatusUI(info) {
  zemaxState.status = info || { connected: false, mode: "disconnected" };
  const connected = !!zemaxState.status.connected;
  const connDot = document.getElementById("zemaxConnDot");
  const tabDot = document.getElementById("zemaxTabDot");
  const sub = document.getElementById("zemaxConnSub");
  const btnConn = document.getElementById("btnZemaxConnect");
  const btnDisc = document.getElementById("btnZemaxDisconnect");
  const badge = document.getElementById("zemaxModelBadge");

  if (connected) {
    connDot.className = "w-2.5 h-2.5 rounded-full bg-emerald-400";
    if (tabDot) tabDot.className = "w-2 h-2 rounded-full bg-emerald-400";
    const modeLabel = zemaxState.status.mode === "extension" ? "交互扩展模式" : "Standalone 后台独立实例";
    sub.textContent = `已连接 OpticStudio (版本 ${zemaxState.status.version || "ZOS-API"} · ${modeLabel} · ${zemaxState.status.zemax_dir || ""})`;
    btnConn.classList.add("hidden");
    btnDisc.classList.remove("hidden");
  } else {
    connDot.className = "w-2.5 h-2.5 rounded-full bg-slate-500";
    if (tabDot) tabDot.className = "w-2 h-2 rounded-full bg-slate-500";
    sub.textContent = "未连接 · 按需启动，不占用日常打开速度与 OpticStudio 许可";
    btnConn.classList.remove("hidden");
    btnDisc.classList.add("hidden");
  }

  const sys = zemaxState.status.system;
  if (connected && sys) {
    const label = zemaxState.status.loaded_label || "默认空系统";
    const wavesStr = (sys.wavelengths || []).map(w => `${Math.round(w.wavelength_um * 1000)}nm`).join("/");
    badge.textContent = `当前模型：${label} · ${sys.num_surfaces} 面 · 孔径 ${sys.aperture_value ?? "-"} · 波长 ${wavesStr || "-"}`;
    populateZemaxSystemSelectors(sys);
  } else {
    badge.textContent = "尚未加载光路模型";
  }
}

function populateZemaxSystemSelectors(sys) {
  const waves = sys.wavelengths || [];
  const fields = sys.fields || [];
  const fillSel = (id, items, fmt) => {
    const sel = document.getElementById(id);
    if (!sel) return;
    const prev = sel.value;
    sel.innerHTML = "";
    items.forEach(it => {
      const opt = document.createElement("option");
      opt.value = String(it.index);
      opt.textContent = fmt(it);
      sel.appendChild(opt);
    });
    if (prev && [...sel.options].some(o => o.value === prev)) sel.value = prev;
  };
  fillSel("zCoreWave", waves, w => `λ${w.index}: ${(w.wavelength_um * 1000).toFixed(1)} nm${w.is_primary ? " *" : ""}`);
  fillSel("zPopWave", waves, w => `${(w.wavelength_um * 1000).toFixed(0)}nm`);
  fillSel("zCoreField", fields, f => `F${f.index}: (${f.x}, ${f.y})`);
  fillSel("zPopField", fields, f => `F${f.index}`);

  const endInp = document.getElementById("zPopEnd");
  if (endInp && sys.num_surfaces >= 2) {
    endInp.placeholder = String(sys.num_surfaces - 1);
    if (!endInp.value || parseInt(endInp.value, 10) >= sys.num_surfaces) {
      endInp.value = String(sys.num_surfaces - 1);
    }
  }
  const waistInp = document.getElementById("zPopWaist");
  const initWInp = document.getElementById("zPopInitWidth");
  if (waistInp && sys.aperture_value && parseFloat(waistInp.dataset.autoSet || "0") !== sys.aperture_value) {
    const r = Math.max(0.2, Number((sys.aperture_value / 2).toFixed(2)));
    waistInp.value = String(r);
    waistInp.dataset.autoSet = String(sys.aperture_value);
    if (initWInp) initWInp.value = String(Math.max(4.0, Number((r * 6).toFixed(1))));
  }
}

async function refreshZemaxStatus() {
  try {
    const r = await fetch("/api/zemax/status");
    const d = await r.json();
    updateZemaxStatusUI(d);
  } catch (e) {
    // ignore
  }
}

async function connectZemax() {
  setZemaxError("");
  setZemaxWarnings([]);
  const mode = document.getElementById("zemaxConnMode").value;
  const btn = document.getElementById("btnZemaxConnect");
  const dot = document.getElementById("zemaxConnDot");
  btn.disabled = true;
  btn.textContent = "⏳ 正在拉起 OpticStudio...";
  dot.className = "w-2.5 h-2.5 rounded-full bg-amber-400 animate-pulse";
  try {
    const r = await fetch("/api/zemax/connect", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ mode }),
    });
    const d = await r.json();
    if (!r.ok) throw new Error(d.detail || "连接失败");
    updateZemaxStatusUI(d);
    // Auto-sync current bench spec if available
    if (state.spec && state.spec.elements && state.spec.elements.length > 0 && mode === "standalone") {
      await syncBenchToZemax();
    }
  } catch (e) {
    setZemaxError(`连接 Zemax 失败：${e.message}`);
    updateZemaxStatusUI({ connected: false, mode: "disconnected" });
  } finally {
    btn.disabled = false;
    btn.textContent = "⚡ 连接 Zemax 引擎";
  }
}

async function disconnectZemax() {
  setZemaxError("");
  try {
    const r = await fetch("/api/zemax/disconnect", { method: "POST" });
    const d = await r.json();
    updateZemaxStatusUI(d);
  } catch (e) {
    setZemaxError(`断开失败：${e.message}`);
  }
}

async function syncBenchToZemax() {
  setZemaxError("");
  if (!zemaxState.status.connected) {
    setZemaxError("请先点击「连接 Zemax 引擎」再同步当前光路。");
    return;
  }
  const btn = document.getElementById("btnZemaxSync");
  btn.disabled = true;
  btn.textContent = "⏳ 正在导出并同步...";
  try {
    const r = await fetch("/api/zemax/sync-bench", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(state.spec),
    });
    const d = await r.json();
    if (!r.ok) throw new Error(d.detail || "同步失败");
    updateZemaxStatusUI(d);
  } catch (e) {
    setZemaxError(`同步光路失败：${e.message}`);
  } finally {
    btn.disabled = false;
    btn.textContent = "⇄ 从工作台同步当前光路";
  }
}

async function uploadZemaxFile(input) {
  setZemaxError("");
  const file = input.files && input.files[0];
  if (!file) return;
  if (!zemaxState.status.connected) {
    setZemaxError("请先点击「连接 Zemax 引擎」再加载本地 .zmx / .zos 文件。");
    input.value = "";
    return;
  }
  const fd = new FormData();
  fd.append("file", file);
  try {
    const r = await fetch("/api/zemax/load-file", { method: "POST", body: fd });
    const d = await r.json();
    if (!r.ok) throw new Error(d.detail || "加载文件失败");
    updateZemaxStatusUI(d);
  } catch (e) {
    setZemaxError(`加载文件失败：${e.message}`);
  } finally {
    input.value = "";
  }
}

async function openInOpticStudio() {
  setZemaxError("");
  try {
    const r = await fetch("/api/zemax/open-gui", { method: "POST" });
    const d = await r.json();
    if (!r.ok) throw new Error(d.detail || "打开失败");
  } catch (e) {
    setZemaxError(`无法拉起 OpticStudio：${e.message}`);
  }
}

// --- Section Z1: Core Native Analysis & LensBench Comparison ---
async function runZemaxCoreAnalysis() {
  setZemaxError("");
  setZemaxWarnings([]);
  if (!zemaxState.status.connected) {
    setZemaxError("请先点击「连接 Zemax 引擎」。");
    return;
  }
  const btn = document.getElementById("btnZemaxRunCore");
  btn.disabled = true;
  btn.textContent = "⏳ Zemax 计算中...";
  try {
    const compareLb = document.getElementById("zCompareLb").checked;
    const payload = {
      spec: compareLb ? state.spec : null,
      sync_from_spec: false,
      compare_lensbench: compareLb,
      field_index: parseInt(document.getElementById("zCoreField").value || "1", 10),
      wave_index: parseInt(document.getElementById("zCoreWave").value || "1", 10),
      include_spot: document.getElementById("zIncSpot").checked,
      include_wavefront: document.getElementById("zIncWf").checked,
      include_huygens: document.getElementById("zIncPsf").checked,
      include_mtf: document.getElementById("zIncMtf").checked,
      include_chromatic: document.getElementById("zIncChrom").checked,
      mtf_type: document.getElementById("zCoreMtfType").value,
      psf_sampling: parseInt(document.getElementById("zCorePsfSamp").value || "64", 10),
    };
    const r = await fetch("/api/zemax/core-analysis", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const d = await r.json();
    if (!r.ok) throw new Error(d.detail || "复核计算失败");
    zemaxState.coreResult = d;
    setZemaxWarnings(d.warnings || []);
    renderZemaxCoreSummary(d);
    renderZemaxComparison(d);
    document.getElementById("zCorePlotWrap").classList.remove("hidden");
    // Pick first available plot tab
    const firstTab = d.spot ? "spot" : d.wavefront ? "wavefront" : d.huygens_psf ? "huygens_psf" : d.mtf ? "mtf" : "chromatic";
    switchZemaxCorePlotTab(firstTab);
  } catch (e) {
    setZemaxError(`Zemax 核心复核失败：${e.message}`);
  } finally {
    btn.disabled = false;
    btn.textContent = "▶ 运行 Zemax 核心复核";
  }
}

function renderZemaxCoreSummary(d) {
  const s = d.summary || {};
  const wrap = document.getElementById("zCoreCards");
  wrap.classList.remove("hidden");
  const fmt = (v, u = "", dec = 3) => (v == null || Number.isNaN(v) ? "—" : `${Number(v).toFixed(dec)}${u ? " " + u : ""}`);
  const items = [
    ["有效焦距 EFFL", fmt(s.effl_mm, "mm", 3)],
    ["末面距 BFL", fmt(s.bfl_mm, "mm", 3)],
    ["RMS 光斑", fmt(s.rms_spot_um, "µm", 2)],
    ["波前 OPD RMS", fmt(s.opd_rms_waves, "λ", 4)],
    ["Strehl 比", fmt(s.strehl, "", 4)],
    ["MTF @ 50 (T/S)", s.mtf_50_t != null ? `${s.mtf_50_t.toFixed(3)} / ${(s.mtf_50_s ?? 0).toFixed(3)}` : "—"],
    ["色焦移 PV", fmt(s.chromatic_shift_pv_um, "µm", 2)],
  ];
  wrap.innerHTML = items
    .map(
      ([k, v]) => `
      <div class="card-sub p-2.5">
        <div class="text-[11px] text-slate-400">${k}</div>
        <div class="text-sm font-semibold text-indigo-200 mt-0.5 font-mono">${v}</div>
      </div>`
    )
    .join("");
}

function renderZemaxComparison(d) {
  const wrap = document.getElementById("zCompareWrap");
  const tbody = document.getElementById("zCompareTbody");
  const elapsed = document.getElementById("zCoreElapsed");
  elapsed.textContent = d.elapsed_s != null ? `耗时 ${d.elapsed_s} s` : "";
  const cmp = d.comparison;
  if (!cmp) {
    wrap.classList.add("hidden");
    return;
  }
  wrap.classList.remove("hidden");
  if (!cmp.ok || !Array.isArray(cmp.rows) || !cmp.rows.length) {
    tbody.innerHTML = `<tr><td colspan="5" class="py-2 px-2 text-amber-300 text-xs">⚠ ${escapeHtml(cmp.error || "LensBench 对照暂不可用（以上 Zemax 原生结果正常）")}</td></tr>`;
    return;
  }
  const fmtV = (v, u) => (v == null ? "—" : `${Number(v).toFixed(4)}${u ? " " + u : ""}`);
  tbody.innerHTML = cmp.rows
    .map(row => {
      let badgeCls = "text-slate-400";
      let relTxt = "—";
      if (row.rel_pct != null) {
        relTxt = `${row.rel_pct.toFixed(2)}%`;
        badgeCls = row.rel_pct <= 2.0 ? "text-emerald-400 font-medium" : row.rel_pct <= 10.0 ? "text-amber-300" : "text-orange-400 font-medium";
      }
      const diffTxt = row.diff == null ? "—" : `${row.diff >= 0 ? "+" : ""}${Number(row.diff).toFixed(4)}${row.unit ? " " + row.unit : ""}`;
      return `
        <tr>
          <td class="py-1.5 px-2 text-slate-200">${escapeHtml(row.label)}</td>
          <td class="py-1.5 px-2 text-right font-mono text-indigo-200">${fmtV(row.zemax, row.unit)}</td>
          <td class="py-1.5 px-2 text-right font-mono text-sky-200">${fmtV(row.lensbench, row.unit)}</td>
          <td class="py-1.5 px-2 text-right font-mono text-slate-300">${diffTxt}</td>
          <td class="py-1.5 px-2 text-right font-mono ${badgeCls}">${relTxt}</td>
        </tr>`;
    })
    .join("");
}

function switchZemaxCorePlotTab(tab) {
  zemaxState.corePlotTab = tab;
  const map = {
    spot: "zPlotTabSpot",
    wavefront: "zPlotTabWf",
    huygens_psf: "zPlotTabPsf",
    mtf: "zPlotTabMtf",
    chromatic: "zPlotTabChrom",
  };
  Object.entries(map).forEach(([k, id]) => {
    const el = document.getElementById(id);
    if (el) el.className = k === tab ? "btn btn-primary text-xs" : "btn btn-ghost text-xs";
  });
  renderZemaxCorePlot(tab);
}

function renderZemaxCorePlot(tab) {
  const d = zemaxState.coreResult;
  const divId = "zCorePlotMain";
  const footer = document.getElementById("zCorePlotFooter");
  if (!d) return;

  const darkBase = {
    paper_bgcolor: "#020617",
    plot_bgcolor: "#020617",
    font: { color: "#cbd5e1", size: 12 },
    margin: { l: 58, r: 24, t: 38, b: 46 },
  };

  if (tab === "spot") {
    const sp = d.spot;
    if (!sp || !sp.series || !sp.series.length) {
      Plotly.purge(divId);
      footer.textContent = "无点列图数据（请确认已勾选「点列图」并运行复核）。";
      return;
    }
    let maxR = 1.0;
    const traces = sp.series.map((s, idx) => {
      (s.x_um || []).forEach(v => { maxR = Math.max(maxR, Math.abs(v)); });
      (s.y_um || []).forEach(v => { maxR = Math.max(maxR, Math.abs(v)); });
      return {
        type: "scatter",
        mode: "markers",
        name: `${s.wave_nm} nm (RMS=${s.rms_um ?? "—"} µm)`,
        x: s.x_um,
        y: s.y_um,
        marker: {
          color: waveToColor(s.wave_um),
          symbol: ZEMAX_SPOT_SYMBOLS[idx % ZEMAX_SPOT_SYMBOLS.length],
          size: 7,
          line: { width: 1.2, color: waveToColor(s.wave_um) },
        },
      };
    });
    const shapes = [];
    if (sp.airy_um && sp.airy_um > 0 && sp.airy_um < maxR * 3) {
      maxR = Math.max(maxR, sp.airy_um);
      shapes.push({
        type: "circle",
        x0: -sp.airy_um, y0: -sp.airy_um, x1: sp.airy_um, y1: sp.airy_um,
        line: { color: "#e2e8f0", width: 1.2, dash: "dot" },
      });
    }
    const lim = maxR * 1.18;
    Plotly.newPlot(divId, traces, {
      ...darkBase,
      title: { text: `Zemax 原生 Hexapolar 点列图 · 视场 F${sp.field_index} (${sp.field_x}, ${sp.field_y})`, font: { size: 13 } },
      xaxis: { title: "X (µm)", range: [-lim, lim], zeroline: true, zerolinecolor: "#334155", gridcolor: "#1e293b" },
      yaxis: { title: "Y (µm)", range: [-lim, lim], scaleanchor: "x", scaleratio: 1, zeroline: true, zerolinecolor: "#334155", gridcolor: "#1e293b" },
      shapes,
      legend: { orientation: "h", y: 1.09, x: 0 },
    }, PLOTLY_CONFIG);
    const zTab = (sp.zemax_spot_table || []).map(r => `${r.wave_nm}nm: RMS=${r.rms_um ?? "—"}µm, GEO=${r.geo_um ?? "—"}µm`).join(" ｜ ");
    footer.textContent = `Zemax StandardSpot 读数：${zTab || "—"} ${sp.airy_um ? `｜ Airy 半径 = ${sp.airy_um} µm（虚线圆）` : ""}`;
    return;
  }

  if (tab === "wavefront") {
    const wf = d.wavefront;
    if (!wf) {
      Plotly.purge(divId);
      footer.textContent = "无波前图数据。";
      return;
    }
    Plotly.newPlot(divId, [{
      type: "heatmap",
      x: wf.x,
      y: wf.y,
      z: wf.z_waves,
      colorscale: "RdBu",
      reversescale: true,
      colorbar: { title: "OPD (λ)", titleside: "right" },
      hovertemplate: "Px=%{x:.3f}, Py=%{y:.3f}<br>OPD=%{z:.4f} λ<extra></extra>",
    }], {
      ...darkBase,
      title: { text: `Zemax 原生出瞳波前图 (OPD RMS=${wf.opd_rms_waves ?? "—"} λ, PV=${wf.opd_pv_waves ?? "—"} λ)`, font: { size: 13 } },
      xaxis: { title: "归一化光瞳 Px", gridcolor: "#1e293b" },
      yaxis: { title: "归一化光瞳 Py", scaleanchor: "x", scaleratio: 1, gridcolor: "#1e293b" },
    }, PLOTLY_CONFIG);
    footer.textContent = `光瞳网格 ${wf.nx}×${wf.ny}，波前 RMS = ${wf.opd_rms_waves ?? "—"} λ，峰谷值 PV = ${wf.opd_pv_waves ?? "—"} λ。`;
    return;
  }

  if (tab === "huygens_psf") {
    const hp = d.huygens_psf;
    if (!hp) {
      Plotly.purge(divId);
      footer.textContent = "无 Huygens PSF 数据。";
      return;
    }
    const p = hp.profile || {};
    Plotly.newPlot(divId, [{
      type: "heatmap",
      x: hp.x_um,
      y: hp.y_um,
      z: hp.z,
      colorscale: "Inferno",
      colorbar: { title: "相对强度" },
      hovertemplate: "X=%{x:.2f} µm, Y=%{y:.2f} µm<br>I=%{z:.5f}<extra></extra>",
    }], {
      ...darkBase,
      title: { text: `Zemax 原生 Huygens PSF (视窗 ${hp.box_um} µm, FWHM=${p.fwhm_x_um ?? "—"} µm)`, font: { size: 13 } },
      xaxis: { title: "X (µm)", gridcolor: "#1e293b" },
      yaxis: { title: "Y (µm)", scaleanchor: "x", scaleratio: 1, gridcolor: "#1e293b" },
    }, PLOTLY_CONFIG);
    footer.textContent = `步长 dx=${hp.dx_um} µm ｜ 峰值(Strehl)=${p.peak ?? "—"} ｜ FWHM_x=${p.fwhm_x_um ?? "—"} µm, FWHM_y=${p.fwhm_y_um ?? "—"} µm ｜ 旁瓣比=${p.sidelobe_ratio ?? "—"} ｜ 环数=${p.ring_count ?? 0}`;
    return;
  }

  if (tab === "mtf") {
    const mtf = d.mtf;
    if (!mtf || !mtf.series || !mtf.series.length) {
      Plotly.purge(divId);
      footer.textContent = "无 MTF 数据。";
      return;
    }
    const palette = ["#38bdf8", "#34d399", "#f472b6", "#fbbf24", "#a78bfa", "#fb7185"];
    const traces = [];
    mtf.series.forEach((s, idx) => {
      const col = palette[idx % palette.length];
      (s.curves || []).forEach((yArr, ci) => {
        const lbl = (s.labels && s.labels[ci]) || (ci === 0 ? "子午 T" : "弧矢 S");
        traces.push({
          type: "scatter",
          mode: "lines",
          name: `${s.description} - ${lbl}`,
          x: s.freq_lpmm,
          y: yArr,
          line: { color: col, width: 2, dash: ci % 2 === 1 ? "dash" : "solid" },
        });
      });
    });
    Plotly.newPlot(divId, traces, {
      ...darkBase,
      title: { text: `Zemax 原生 ${(mtf.type || "fft").toUpperCase()} MTF（实线=子午 T，虚线=弧矢 S）`, font: { size: 13 } },
      xaxis: { title: "空间频率 (lp/mm)", gridcolor: "#1e293b" },
      yaxis: { title: "调制传递函数 MTF", range: [0, 1.02], gridcolor: "#1e293b" },
      legend: { orientation: "h", y: -0.22 },
      margin: { l: 58, r: 24, t: 38, b: 82 },
    }, PLOTLY_CONFIG);
    footer.textContent = `共返回 ${mtf.series.length} 条视场序列。`;
    return;
  }

  if (tab === "chromatic") {
    const ch = d.chromatic;
    if (!ch || !ch.wave_nm || !ch.wave_nm.length) {
      Plotly.purge(divId);
      footer.textContent = "无色焦移曲线（需系统配置 ≥ 2 个波长）。";
      return;
    }
    const traces = [{
      type: "scatter",
      mode: "lines+markers",
      name: "Zemax 轴向色焦移",
      x: ch.wave_nm,
      y: ch.shift_um,
      line: { color: "#818cf8", width: 2.5 },
      marker: { size: 4 },
    }];
    const shapes = [];
    if (ch.dl_range_um) {
      shapes.push({
        type: "rect",
        xref: "paper", x0: 0, x1: 1,
        yref: "y", y0: -ch.dl_range_um / 2, y1: ch.dl_range_um / 2,
        fillcolor: "rgba(52, 211, 153, 0.14)",
        line: { width: 1, color: "rgba(52, 211, 153, 0.5)", dash: "dot" },
      });
    }
    Plotly.newPlot(divId, traces, {
      ...darkBase,
      title: { text: `Zemax 色焦移图 (PV=${ch.pv_um ?? "—"} µm${ch.dl_range_um ? `, 衍射极限带=${ch.dl_range_um} µm` : ""})`, font: { size: 13 } },
      xaxis: { title: "波长 (nm)", gridcolor: "#1e293b" },
      yaxis: { title: "焦点位移 (µm)", zeroline: true, zerolinecolor: "#475569", gridcolor: "#1e293b" },
      shapes,
    }, PLOTLY_CONFIG);
    footer.textContent = ch.description || `最大色焦移 PV = ${ch.pv_um ?? "—"} µm。`;
  }
}

// --- Section Z2: Physical Optics Propagation (POP) ---
function toggleZPopScanInputs() {
  const on = document.getElementById("zPopZScan").checked;
  document.getElementById("zPopZScanFields").classList.toggle("hidden", !on);
}

function applyZemaxPopPreset(kind) {
  if (kind === "bessel") {
    document.getElementById("zPopSampling").value = "256";
    document.getElementById("zPopDataType").value = "irradiance";
    document.getElementById("zPopBeamType").value = "gaussian";
    document.getElementById("zPopOutBox").value = "40";
    document.getElementById("zPopAutoResample").checked = true;
    document.getElementById("zPopAsp").checked = true;
    document.getElementById("zPopZScan").checked = true;
    document.getElementById("zPopDzStart").value = "-0.5";
    document.getElementById("zPopDzEnd").value = "0.5";
    document.getElementById("zPopNumPlanes").value = "11";
  } else {
    document.getElementById("zPopSampling").value = "128";
    document.getElementById("zPopDataType").value = "irradiance";
    document.getElementById("zPopBeamType").value = "gaussian";
    document.getElementById("zPopOutBox").value = "";
    document.getElementById("zPopAutoResample").checked = true;
    document.getElementById("zPopAsp").checked = false;
    document.getElementById("zPopZScan").checked = true;
    document.getElementById("zPopDzStart").value = "-0.2";
    document.getElementById("zPopDzEnd").value = "0.2";
    document.getElementById("zPopNumPlanes").value = "9";
  }
  toggleZPopScanInputs();
}

async function runZemaxPop() {
  setZemaxError("");
  setZemaxWarnings([]);
  if (!zemaxState.status.connected) {
    setZemaxError("请先点击「连接 Zemax 引擎」。");
    return;
  }
  const outBoxRaw = document.getElementById("zPopOutBox").value.trim();
  const endRaw = document.getElementById("zPopEnd").value.trim();
  const payload = {
    start_surface: parseInt(document.getElementById("zPopStart").value || "1", 10),
    end_surface: endRaw ? parseInt(endRaw, 10) : null,
    wave_index: parseInt(document.getElementById("zPopWave").value || "1", 10),
    field_index: parseInt(document.getElementById("zPopField").value || "1", 10),
    sampling: parseInt(document.getElementById("zPopSampling").value || "256", 10),
    beam_type: document.getElementById("zPopBeamType").value,
    waist_mm: parseFloat(document.getElementById("zPopWaist").value || "1.0"),
    init_width_mm: parseFloat(document.getElementById("zPopInitWidth").value || "6.0"),
    data_type: document.getElementById("zPopDataType").value,
    output_box_um: outBoxRaw ? parseFloat(outBoxRaw) : null,
    auto_resample_intermediate: document.getElementById("zPopAutoResample").checked,
    use_angular_spectrum: document.getElementById("zPopAsp").checked,
    z_scan: document.getElementById("zPopZScan").checked,
    dz_start_mm: parseFloat(document.getElementById("zPopDzStart").value || "-0.5"),
    dz_end_mm: parseFloat(document.getElementById("zPopDzEnd").value || "0.5"),
    num_planes: parseInt(document.getElementById("zPopNumPlanes").value || "11", 10),
  };

  document.getElementById("btnZemaxRunPop").disabled = true;
  document.getElementById("btnZemaxCancelPop").classList.remove("hidden");
  document.getElementById("zPopProgWrap").classList.remove("hidden");
  document.getElementById("zPopProgBar").style.width = "5%";
  document.getElementById("zPopProgMsg").textContent = "已提交 Zemax POP 计算任务...";
  document.getElementById("zPopProgPct").textContent = "0%";

  try {
    const r = await fetch("/api/zemax/pop", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const job = await r.json();
    if (!r.ok) throw new Error(job.detail || "POP 启动失败");
    zemaxState.popJobId = job.job_id;
    if (zemaxState.popPollTimer) clearInterval(zemaxState.popPollTimer);
    zemaxState.popPollTimer = setInterval(pollZemaxPopJob, 650);
  } catch (e) {
    setZemaxError(`POP 启动失败：${e.message}`);
    document.getElementById("btnZemaxRunPop").disabled = false;
    document.getElementById("btnZemaxCancelPop").classList.add("hidden");
  }
}

async function pollZemaxPopJob() {
  if (!zemaxState.popJobId) return;
  try {
    const r = await fetch(`/api/zemax/pop/${zemaxState.popJobId}`);
    const job = await r.json();
    if (!r.ok) throw new Error(job.detail || "查询失败");

    document.getElementById("zPopProgBar").style.width = `${Math.max(4, job.progress_pct || 0)}%`;
    document.getElementById("zPopProgMsg").textContent = `${job.message || "POP 运行中..."} (${job.elapsed_s ?? 0} s)`;
    document.getElementById("zPopProgPct").textContent = `${Math.round(job.progress_pct || 0)}%`;

    if (job.status === "done" || job.status === "cancelled" || job.status === "error") {
      clearInterval(zemaxState.popPollTimer);
      zemaxState.popPollTimer = null;
      document.getElementById("btnZemaxRunPop").disabled = false;
      document.getElementById("btnZemaxCancelPop").classList.add("hidden");
      if (job.status === "error") {
        setZemaxError(`POP 计算错误：${job.error || job.message}`);
        return;
      }
      if (job.result) {
        zemaxState.popResult = job.result;
        setZemaxWarnings(job.result.warnings || []);
        renderZemaxPopResults(job.result);
      }
    }
  } catch (e) {
    clearInterval(zemaxState.popPollTimer);
    zemaxState.popPollTimer = null;
    document.getElementById("btnZemaxRunPop").disabled = false;
    document.getElementById("btnZemaxCancelPop").classList.add("hidden");
    setZemaxError(`POP 状态轮询异常：${e.message}`);
  }
}

async function cancelZemaxPop() {
  if (!zemaxState.popJobId) return;
  try {
    await fetch(`/api/zemax/pop/${zemaxState.popJobId}/cancel`, { method: "POST" });
  } catch (e) {
    // ignore
  }
}

function renderZemaxPopResults(res) {
  const wrap = document.getElementById("zPopResultWrap");
  wrap.classList.remove("hidden");
  document.getElementById("btnZemaxPopCsv").classList.remove("hidden");

  const s = res.summary || {};
  const cards = [
    ["成功平面", `${s.planes_ok ?? 0} / ${s.planes_total ?? 0}`],
    ["最小主瓣 FWHM", s.min_fwhm_um != null ? `${s.min_fwhm_um.toFixed(2)} µm` : "—"],
    ["最高峰值辐照度", s.max_peak != null ? s.max_peak.toExponential(2) : "—"],
    ["平均第一旁瓣比", s.mean_sidelobe_ratio != null ? `${(s.mean_sidelobe_ratio * 100).toFixed(1)}%` : "—"],
    ["检测到最大同心环", `${s.max_ring_count ?? 0} 环`],
  ];
  document.getElementById("zPopSummaryCards").innerHTML = cards
    .map(
      ([k, v]) => `
      <div class="card-sub p-2.5">
        <div class="text-[11px] text-slate-400">${k}</div>
        <div class="text-sm font-semibold text-indigo-200 mt-0.5 font-mono">${v}</div>
      </div>`
    )
    .join("");

  const validPlanes = (res.planes || []).filter(p => p.ok);
  const axialWrap = document.getElementById("zPopAxialWrap");
  if (res.axial_section && validPlanes.length >= 2) {
    axialWrap.classList.remove("hidden");
    const ax = res.axial_section;
    Plotly.newPlot("zPopAxialHeatmap", [{
      type: "heatmap",
      x: ax.z_mm,
      y: ax.x_um,
      z: ax.intensity,
      colorscale: "Inferno",
      colorbar: { title: "I" },
      hovertemplate: "dz=%{x:.3f} mm<br>X=%{y:.2f} µm<br>I=%{z:.4g}<extra></extra>",
    }], {
      paper_bgcolor: "#020617",
      plot_bgcolor: "#020617",
      font: { color: "#cbd5e1", size: 11 },
      margin: { l: 54, r: 20, t: 18, b: 44 },
      xaxis: { title: "轴向离焦 dz (mm)", gridcolor: "#1e293b" },
      yaxis: { title: "径向位置 X (µm)", gridcolor: "#1e293b" },
    }, PLOTLY_CONFIG);

    const zs = validPlanes.map(p => p.z_offset_mm);
    const fwhms = validPlanes.map(p => p.fwhm_x_um);
    const peaks = validPlanes.map(p => p.peak);
    const sls = validPlanes.map(p => p.sidelobe_ratio != null ? p.sidelobe_ratio * 100 : null);
    Plotly.newPlot("zPopAxialCurves", [
      { type: "scatter", mode: "lines+markers", name: "FWHM (µm)", x: zs, y: fwhms, line: { color: "#38bdf8", width: 2.2 }, yaxis: "y" },
      { type: "scatter", mode: "lines+markers", name: "第一旁瓣比 (%)", x: zs, y: sls, line: { color: "#f472b6", width: 1.8, dash: "dot" }, yaxis: "y" },
      { type: "scatter", mode: "lines+markers", name: "峰值辐照度", x: zs, y: peaks, line: { color: "#fbbf24", width: 2.2 }, yaxis: "y2" },
    ], {
      paper_bgcolor: "#020617",
      plot_bgcolor: "#020617",
      font: { color: "#cbd5e1", size: 11 },
      margin: { l: 54, r: 58, t: 24, b: 44 },
      xaxis: { title: "轴向离焦 dz (mm)", gridcolor: "#1e293b" },
      yaxis: { title: "FWHM (µm) / 旁瓣比 (%)", gridcolor: "#1e293b" },
      yaxis2: { title: "峰值辐照度", overlaying: "y", side: "right", showgrid: false },
      legend: { orientation: "h", y: 1.12 },
    }, PLOTLY_CONFIG);
  } else {
    axialWrap.classList.add("hidden");
  }

  // Configure slice slider
  const slider = document.getElementById("zPopSliceSlider");
  const planes = res.planes || [];
  slider.min = "0";
  slider.max = String(Math.max(0, planes.length - 1));
  const midIdx = Math.floor(planes.length / 2);
  slider.value = String(midIdx);
  renderZemaxPopSlice(midIdx);
}

function stepZemaxPopSlice(delta) {
  const res = zemaxState.popResult;
  if (!res || !res.planes || !res.planes.length) return;
  const next = Math.max(0, Math.min(res.planes.length - 1, zemaxState.popSliceIndex + delta));
  document.getElementById("zPopSliceSlider").value = String(next);
  renderZemaxPopSlice(next);
}

function renderZemaxPopSlice(idx) {
  const res = zemaxState.popResult;
  if (!res || !res.planes || !res.planes[idx]) return;
  zemaxState.popSliceIndex = idx;
  const p = res.planes[idx];
  document.getElementById("zPopSliceLabel").textContent = `平面 ${idx + 1}/${res.planes.length} · dz = ${p.z_offset_mm >= 0 ? "+" : ""}${p.z_offset_mm.toFixed(3)} mm`;
  const meta = document.getElementById("zPopSliceMeta");
  if (!p.ok) {
    meta.textContent = `该平面计算未返回网格：${(p.messages || []).join("; ")}`;
    Plotly.purge("zPopSlice2d");
    Plotly.purge("zPopSlice1d");
    return;
  }
  meta.textContent = `视窗 ${p.box_um} µm (dx=${p.dx_um} µm) ｜ FWHM=${p.fwhm_x_um ?? "—"} µm ｜ 峰值=${p.peak?.toExponential(2)} ｜ 旁瓣比=${p.sidelobe_ratio != null ? (p.sidelobe_ratio * 100).toFixed(1) + "%" : "—"} ｜ 环数=${p.ring_count ?? 0}`;

  const isPhase = res.config?.data_type === "phase";
  Plotly.newPlot("zPopSlice2d", [{
    type: "heatmap",
    x: p.grid_x_um,
    y: p.grid_y_um,
    z: p.grid_z,
    colorscale: isPhase ? "RdBu" : "Inferno",
    colorbar: { title: isPhase ? "相位 (rad)" : "辐照度" },
    hovertemplate: "X=%{x:.2f} µm, Y=%{y:.2f} µm<br>值=%{z:.4g}<extra></extra>",
  }], {
    paper_bgcolor: "#020617",
    plot_bgcolor: "#020617",
    font: { color: "#cbd5e1", size: 11 },
    margin: { l: 52, r: 20, t: 24, b: 44 },
    title: { text: `2D POP ${isPhase ? "相位" : "辐照度"}分布 (dz=${p.z_offset_mm >= 0 ? "+" : ""}${p.z_offset_mm.toFixed(3)} mm)`, font: { size: 12 } },
    xaxis: { title: "X (µm)", gridcolor: "#1e293b" },
    yaxis: { title: "Y (µm)", scaleanchor: "x", scaleratio: 1, gridcolor: "#1e293b" },
  }, PLOTLY_CONFIG);

  Plotly.newPlot("zPopSlice1d", [
    { type: "scatter", mode: "lines", name: "X 中心截线", x: p.x_axis_um, y: p.profile_x, line: { color: "#38bdf8", width: 2 } },
    { type: "scatter", mode: "lines", name: "Y 中心截线", x: p.x_axis_um, y: p.profile_y, line: { color: "#f472b6", width: 1.6, dash: "dash" } },
  ], {
    paper_bgcolor: "#020617",
    plot_bgcolor: "#020617",
    font: { color: "#cbd5e1", size: 11 },
    margin: { l: 56, r: 20, t: 24, b: 44 },
    title: { text: "中心一维截线剖面（精确 FWHM & 旁瓣环读数）", font: { size: 12 } },
    xaxis: { title: "径向坐标 (µm)", gridcolor: "#1e293b" },
    yaxis: { title: isPhase ? "相位 (rad)" : "辐照度", gridcolor: "#1e293b" },
    legend: { orientation: "h", y: 1.12 },
  }, PLOTLY_CONFIG);
}

function exportZemaxPopCsv() {
  const res = zemaxState.popResult;
  if (!res || !res.planes || !res.planes.length) return;
  const header = ["plane_index", "z_offset_mm", "thickness_mm", "ok", "box_um", "dx_um", "peak", "fwhm_x_um", "fwhm_y_um", "sidelobe_ratio", "ring_count", "beam_width_x_um", "total_power_est"];
  const rows = [header.join(",")];
  res.planes.forEach(p => {
    rows.push(header.map(k => (p[k] == null ? "" : p[k])).join(","));
  });
  const blob = new Blob(["\ufeff" + rows.join("\n")], { type: "text/csv;charset=utf-8;" });
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = `opticbench_zemax_pop_${Date.now()}.csv`;
  a.click();
}

// =========================================================================
// ONLINE WEB OPTICAL SEARCH & MODEL DOWNLOAD/IMPORT
// =========================================================================
function setWebLensStatus(kind, text) {
  const box = document.getElementById("webLensStatus");
  if (!box) return;
  if (!text) { box.classList.add("hidden"); box.textContent = ""; return; }
  box.classList.remove("hidden");
  box.className = kind === "error"
    ? "rounded-md p-2 text-[11px] bg-red-950/70 border border-red-700/60 text-red-200"
    : kind === "ok"
      ? "rounded-md p-2 text-[11px] bg-emerald-950/70 border border-emerald-700/60 text-emerald-200"
      : "rounded-md p-2 text-[11px] bg-sky-950/60 border border-sky-700/60 text-sky-200";
  box.textContent = text;
}

async function runWebCatalogSearch() {
  const q = (document.getElementById("webLensQuery")?.value || "").trim();
  if (!q) { setWebLensStatus("error", "请输入要联网检索的镜头型号或关键词。"); return; }
  const btn = document.getElementById("btnWebSearch");
  const list = document.getElementById("webLensResults");
  btn.disabled = true;
  setWebLensStatus("info", `正在联网检索「${q}」...`);
  list.innerHTML = "";
  try {
    const r = await fetch("/api/catalog/web/search", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ query: q, max_results: 8, optics_bias: true }),
    });
    const d = await r.json();
    if (!r.ok || !d.ok) {
      setWebLensStatus("error", `搜索未返回有效结果：${(d.errors || [d.error || d.detail]).join("；")}`);
      return;
    }
    setWebLensStatus("ok", `✓ 搜索完成（来源: ${d.provider}，共 ${d.count} 条）。可点击「⬇ 尝试下载入库」直接解析该链接或厂商页内的 .zmx 模型。`);
    (d.results || []).forEach(item => {
      const card = document.createElement("div");
      card.className = "card-sub p-2.5 flex items-start justify-between gap-2";
      const info = document.createElement("div");
      info.className = "min-w-0 flex-1 space-y-0.5";
      const badge = item.is_direct_model
        ? `<span class="badge bg-emerald-900/70 text-emerald-200 mr-1">直链模型</span>`
        : `<span class="badge bg-slate-800 text-slate-300 mr-1">${escapeHtml(item.source || "web")}</span>`;
      info.innerHTML = `
        <div class="font-medium text-slate-100 truncate">${badge}${escapeHtml(item.title || item.url)}</div>
        <div class="text-[10px] text-sky-400 truncate">${escapeHtml(item.url)}</div>
        ${item.snippet ? `<div class="text-[11px] text-slate-400 line-clamp-2">${escapeHtml(item.snippet)}</div>` : ""}
      `;
      const act = document.createElement("button");
      act.className = "btn btn-emerald text-[11px] py-1 px-2 shrink-0";
      act.textContent = "⬇ 下载入库";
      act.onclick = () => importWebLensUrl(item.url);
      card.appendChild(info);
      card.appendChild(act);
      list.appendChild(card);
    });
  } catch (e) {
    setWebLensStatus("error", `联网搜索异常：${e.message}`);
  } finally {
    btn.disabled = false;
  }
}

async function importWebLensUrl(urlOverride) {
  const url = (urlOverride || document.getElementById("webLensDirectUrl")?.value || "").trim();
  if (!url) { setWebLensStatus("error", "请输入或选择一个公开的 http/https 链接。"); return; }
  const btn = document.getElementById("btnWebImport");
  if (btn) btn.disabled = true;
  setWebLensStatus("info", `正在下载并解析光学模型：${url} ...`);
  try {
    const r = await fetch("/api/catalog/web/import", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ url }),
    });
    const d = await r.json();
    if (!r.ok || !d.ok) {
      setWebLensStatus("error", d.error || formatApiErrorDetail(d.detail, "在线下载解析失败"));
      return;
    }
    setWebLensStatus("ok", `✓ ${d.message || "下载并入库成功！"}`);
    try { await loadHealth(); } catch (e) {}
    if (d.item && d.item.surfaces) {
      const list = document.getElementById("webLensResults");
      const box = document.createElement("div");
      box.className = "card-sub p-2.5 border-emerald-600/70 flex items-center justify-between gap-2";
      box.innerHTML = `<div class="text-emerald-200">✓ 新入库：<strong>${escapeHtml(d.item.vendor)} ${escapeHtml(d.item.part_no)}</strong>（Ø${d.item.diameter_mm ?? "—"}mm，f=${d.item.efl_mm ?? "—"}mm）</div>`;
      const addBtn = document.createElement("button");
      addBtn.className = "btn btn-primary text-xs py-1 px-2.5 shrink-0";
      addBtn.textContent = "＋ 立即加入当前光路";
      addBtn.onclick = () => { addStockItemToBench(d.item); closeAddElementModal(); };
      box.appendChild(addBtn);
      list.prepend(box);
    }
  } catch (e) {
    setWebLensStatus("error", `下载导入异常：${e.message}`);
  } finally {
    if (btn) btn.disabled = false;
  }
}

// =========================================================================
// HARNESS EXTENSIONS MODAL (PLUGINS / SKILLS / SESSIONS)
// =========================================================================
function openHarnessModal(tab = "plugins") {
  document.getElementById("harnessModal").classList.remove("hidden");
  switchHarnessTab(tab);
}

function closeHarnessModal() {
  document.getElementById("harnessModal").classList.add("hidden");
}

function switchHarnessTab(tab) {
  ["plugins", "skills", "sessions"].forEach(t => {
    const cap = t[0].toUpperCase() + t.slice(1);
    document.getElementById(`hTab${cap}`).classList.toggle("hidden", t !== tab);
    const btn = document.getElementById(`hTabBtn${cap}`);
    btn.className = `btn text-xs py-1 ${t === tab ? "btn-primary" : "btn-ghost"}`;
  });
  if (tab === "plugins") loadHarnessPlugins();
  if (tab === "skills") loadHarnessSkills();
  if (tab === "sessions") loadHarnessSessions();
}

async function loadHarnessPlugins() {
  const list = document.getElementById("harnessPluginList");
  list.innerHTML = `<div class="text-slate-400">正在读取已挂载插件...</div>`;
  try {
    const r = await fetch("/api/harness/plugins");
    const d = await r.json();
    if (d.plugins_dir) document.getElementById("harnessPluginsDir").textContent = d.plugins_dir;
    list.innerHTML = "";
    (d.plugins || []).forEach(p => {
      const card = document.createElement("div");
      card.className = "card-sub p-3 space-y-1.5";
      const kindBadge = p.kind === "core"
        ? `<span class="badge bg-sky-900/70 text-sky-200">内置核心</span>`
        : p.kind === "external_http"
          ? `<span class="badge bg-amber-900/70 text-amber-200">HTTP 插件</span>`
          : `<span class="badge bg-emerald-900/70 text-emerald-200">外部 Python</span>`;
      const toolsHtml = (p.tool_names || []).map(t => `<code class="px-1.5 py-0.5 rounded bg-slate-900 text-sky-300 text-[10px]">${escapeHtml(t)}</code>`).join(" ");
      card.innerHTML = `
        <div class="flex items-center justify-between gap-2">
          <div class="flex items-center gap-2 flex-wrap">
            ${kindBadge}
            <strong class="text-slate-100">${escapeHtml(p.name)}</strong>
            <span class="text-[10px] text-slate-500 font-mono">${escapeHtml(p.id)} v${escapeHtml(p.version)}</span>
          </div>
          <label class="inline-flex items-center gap-1.5 cursor-pointer text-[11px] ${p.loaded ? "text-emerald-300" : "text-slate-400"}">
            <input type="checkbox" ${p.loaded ? "checked" : ""} onchange="toggleHarnessPlugin('${escapeHtml(p.id)}', this.checked)" />
            <span>${p.loaded ? "已挂载" : "已卸载"}</span>
          </label>
        </div>
        <div class="text-slate-400">${escapeHtml(p.description || "")}</div>
        ${p.error ? `<div class="text-red-300 text-[11px]">⚠ 加载错误：${escapeHtml(p.error)}</div>` : ""}
        <div class="flex flex-wrap gap-1 pt-0.5">${toolsHtml || '<span class="text-slate-500 text-[10px]">无注册工具</span>'}</div>
      `;
      list.appendChild(card);
    });
  } catch (e) {
    list.innerHTML = `<div class="text-red-300">读取插件失败：${escapeHtml(e.message)}</div>`;
  }
}

async function toggleHarnessPlugin(pluginId, enabled) {
  await fetch(`/api/harness/plugins/${encodeURIComponent(pluginId)}/toggle`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ enabled }),
  });
  await loadHarnessPlugins();
  if (pluginId === "zemax-zosapi-plugin") {
    await pollHealth();
  }
}

async function reloadHarnessPlugins() {
  await fetch("/api/harness/plugins/reload", { method: "POST" });
  await loadHarnessPlugins();
}

function toggleNewSkillForm(force) {
  const f = document.getElementById("newSkillForm");
  const show = force !== undefined ? force : f.classList.contains("hidden");
  f.classList.toggle("hidden", !show);
  if (show) document.getElementById("skFormStatus").textContent = "";
}

async function loadHarnessSkills() {
  const list = document.getElementById("harnessSkillList");
  list.innerHTML = `<div class="text-slate-400">正在扫描 skills/*/SKILL.md ...</div>`;
  try {
    const r = await fetch("/api/harness/skills");
    const d = await r.json();
    if (d.skills_dir) document.getElementById("harnessSkillsDir").textContent = d.skills_dir;
    list.innerHTML = "";
    (d.skills || []).forEach(s => {
      const card = document.createElement("div");
      card.className = "card-sub p-3 space-y-1.5";
      const trigs = (s.triggers || []).map(t => `<span class="badge bg-violet-950/70 text-violet-200">${escapeHtml(t)}</span>`).join(" ");
      card.innerHTML = `
        <div class="flex items-center justify-between gap-2">
          <div class="flex items-center gap-2 flex-wrap">
            <code class="text-emerald-300 font-semibold">/${escapeHtml(s.name)}</code>
            <span class="text-slate-300">${escapeHtml(s.description)}</span>
          </div>
          <div class="flex items-center gap-2 shrink-0">
            <button onclick="editHarnessSkill('${escapeHtml(s.name)}')" class="btn btn-ghost text-[11px] py-0.5 px-2">编辑</button>
            ${s.source === "file" ? `<button onclick="deleteHarnessSkill('${escapeHtml(s.name)}')" class="btn btn-danger text-[11px] py-0.5 px-2">删除</button>` : ""}
            <label class="inline-flex items-center gap-1 cursor-pointer text-[11px] ${s.enabled ? "text-emerald-300" : "text-slate-500"}">
              <input type="checkbox" ${s.enabled ? "checked" : ""} onchange="toggleHarnessSkill('${escapeHtml(s.name)}', this.checked)" />
              <span>${s.enabled ? "启用" : "停用"}</span>
            </label>
          </div>
        </div>
        <div class="flex flex-wrap gap-1">${trigs}</div>
      `;
      list.appendChild(card);
    });
  } catch (e) {
    list.innerHTML = `<div class="text-red-300">读取技能失败：${escapeHtml(e.message)}</div>`;
  }
}

async function editHarnessSkill(name) {
  const r = await fetch(`/api/harness/skills/${encodeURIComponent(name)}`);
  if (!r.ok) return;
  const s = await r.json();
  document.getElementById("skName").value = s.name || "";
  document.getElementById("skDesc").value = s.description || "";
  document.getElementById("skTriggers").value = (s.triggers || []).join(", ");
  document.getElementById("skBody").value = s.body || "";
  toggleNewSkillForm(true);
}

async function saveHarnessSkill() {
  const name = document.getElementById("skName").value.trim();
  const description = document.getElementById("skDesc").value.trim();
  const triggers = document.getElementById("skTriggers").value.split(/[,，]/).map(s => s.trim()).filter(Boolean);
  const body = document.getElementById("skBody").value.trim();
  const st = document.getElementById("skFormStatus");
  st.textContent = "保存中...";
  const r = await fetch("/api/harness/skills", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ name, description, triggers, body }),
  });
  const d = await r.json().catch(() => ({}));
  if (!r.ok) {
    st.textContent = formatApiErrorDetail(d.detail, "保存失败");
    return;
  }
  st.textContent = "✓ 已保存并热生效";
  toggleNewSkillForm(false);
  await loadHarnessSkills();
}

async function toggleHarnessSkill(name, enabled) {
  await fetch(`/api/harness/skills/${encodeURIComponent(name)}/toggle`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ enabled }),
  });
  await loadHarnessSkills();
}

async function deleteHarnessSkill(name) {
  if (!confirm(`确认删除本地 Skill「${name}」？`)) return;
  await fetch(`/api/harness/skills/${encodeURIComponent(name)}`, { method: "DELETE" });
  await loadHarnessSkills();
}

async function reloadHarnessSkills() {
  await fetch("/api/harness/skills/reload", { method: "POST" });
  await loadHarnessSkills();
}

async function loadHarnessSessions() {
  const list = document.getElementById("harnessSessionList");
  list.innerHTML = `<div class="text-slate-400">加载会话日志中...</div>`;
  try {
    const r = await fetch("/api/harness/sessions");
    const d = await r.json();
    list.innerHTML = "";
    const sessions = d.sessions || [];
    if (!sessions.length) {
      list.innerHTML = `<div class="text-slate-500">暂无会话记录，发送一条 AI 对话即可自动生成 JSONL 追踪日志。</div>`;
      return;
    }
    sessions.forEach(s => {
      const btn = document.createElement("button");
      btn.className = "w-full text-left card-sub p-2 hover:border-sky-600/70 transition space-y-0.5";
      btn.innerHTML = `
        <div class="flex justify-between text-[11px]">
          <span class="font-mono text-sky-300">${escapeHtml(s.session_id)}</span>
          <span class="text-slate-500">${s.turns} 轮 · ${s.tool_calls} 工具</span>
        </div>
        <div class="text-slate-300 truncate">${escapeHtml(s.preview)}</div>
        <div class="text-[10px] text-slate-500">${escapeHtml(s.updated_at || "")}</div>
      `;
      btn.onclick = () => inspectHarnessSession(s.session_id);
      list.appendChild(btn);
    });
  } catch (e) {
    list.innerHTML = `<div class="text-red-300">读取会话失败：${escapeHtml(e.message)}</div>`;
  }
}

async function inspectHarnessSession(sid) {
  const pre = document.getElementById("harnessSessionDetail");
  pre.textContent = "加载轨迹中...";
  const r = await fetch(`/api/harness/sessions/${encodeURIComponent(sid)}`);
  const d = await r.json();
  pre.textContent = (d.events || []).map(ev => `[${ev.iso}] ${ev.type}: ${JSON.stringify(ev.data)}`).join("\n");
}

// =========================================================================
// LensBench `lb.exe` Auto-Discovery & Path Settings Modal
// =========================================================================
function _setLbBanner(tone, text) {
  const box = document.getElementById("lbModalBanner");
  if (!box) return;
  if (!text) {
    box.classList.add("hidden");
    box.textContent = "";
    return;
  }
  const styles = {
    info: "bg-sky-950/60 border-sky-700/70 text-sky-200",
    ok: "bg-emerald-950/60 border-emerald-700/70 text-emerald-200",
    warn: "bg-amber-950/60 border-amber-700/70 text-amber-200",
    err: "bg-red-950/60 border-red-700/70 text-red-200",
  };
  box.className = `rounded-lg p-2.5 text-xs leading-relaxed border ${styles[tone] || styles.info}`;
  box.textContent = text;
  box.classList.remove("hidden");
}

function _renderLensBenchModal(cfg) {
  if (!cfg) return;
  const badge = document.getElementById("lbModalBadge");
  const srcTag = document.getElementById("lbSourceTag");
  const curPath = document.getElementById("lbCurrentPath");
  const integrity = document.getElementById("lbIntegrityNote");
  const input = document.getElementById("lbPathInput");
  const candWrap = document.getElementById("lbCandidatesWrap");
  const candHdr = document.getElementById("lbCandidatesHeader");
  const candList = document.getElementById("lbCandidatesList");

  const srcLabels = {
    user: "来源：手动保存",
    env: "来源：LENSBENCH_EXE 环境变量",
    auto: "来源：整机自动发现（已记忆）",
    default: "来源：尚未定位",
  };
  if (srcTag) srcTag.textContent = srcLabels[cfg.source] || cfg.source || "—";
  if (curPath) curPath.textContent = cfg.exe_path || "未定位到 lb.exe";
  if (input && document.activeElement !== input) {
    input.value = cfg.user_path || cfg.exe_path || "";
  }

  if (badge) {
    if (cfg.scanning) {
      badge.textContent = "扫描中...";
      badge.className = "badge bg-sky-900 text-sky-200 shrink-0";
    } else if (cfg.engine_ready) {
      badge.textContent = `已就绪 ${cfg.server_info?.version || ""}`.trim();
      badge.className = "badge bg-emerald-900 text-emerald-200 shrink-0";
    } else if (cfg.engine_warming) {
      badge.textContent = "预热中...";
      badge.className = "badge bg-amber-900 text-amber-200 shrink-0";
    } else if (cfg.exists) {
      badge.textContent = cfg.breaker_open ? "离线（已熔断）" : "已找到，待连接";
      badge.className = "badge bg-amber-900 text-amber-200 shrink-0";
    } else {
      badge.textContent = "未找到";
      badge.className = "badge bg-rose-900 text-rose-200 shrink-0";
    }
  }

  if (integrity) {
    if (!cfg.exists) {
      integrity.textContent = "当前路径不存在，请点击「扫描本机查找 lb.exe」自动定位。";
      integrity.className = "text-[11px] text-rose-300";
    } else if (cfg.complete) {
      integrity.textContent = "✅ 运行环境目录完整（已检测到同级 engine/ 或 Python 运行库）。";
      integrity.className = "text-[11px] text-emerald-300";
    } else {
      const notes = Array.isArray(cfg.missing_notes) ? cfg.missing_notes.join("、") : "目录不完整";
      integrity.textContent = `⚠ 检测到 lb.exe，但运行目录可能不完整（${notes}），请确认完整拷贝了 bridge/ 目录。`;
      integrity.className = "text-[11px] text-amber-300";
    }
  }

  if (candWrap && candList) {
    candList.textContent = "";
    const scan = cfg.last_scan;
    const list = (scan && Array.isArray(scan.candidates)) ? scan.candidates : [];
    if (list.length > 0) {
      if (candHdr) {
        const extra = scan.elapsed_s != null ? `（耗时 ${scan.elapsed_s}s，扫描 ${scan.scanned_dirs || 0} 个目录）` : "";
        candHdr.textContent = `本机扫描到 ${list.length} 个候选路径${extra}`;
      }
      list.forEach(item => {
        const row = document.createElement("div");
        row.className = "px-2.5 py-2 flex items-center justify-between gap-2";
        const left = document.createElement("div");
        left.className = "min-w-0";
        const pDiv = document.createElement("div");
        pDiv.className = "font-mono text-[11px] text-slate-200 break-all";
        pDiv.textContent = String(item.path || "");
        const mDiv = document.createElement("div");
        mDiv.className = item.complete ? "text-[10px] text-emerald-400" : "text-[10px] text-amber-400";
        mDiv.textContent = item.complete
          ? "完整 bridge 运行环境"
          : `残缺警告：${(item.missing_notes || []).join("、")}`;
        left.appendChild(pDiv);
        left.appendChild(mDiv);

        const useBtn = document.createElement("button");
        useBtn.type = "button";
        useBtn.className = "btn btn-ghost text-[11px] shrink-0";
        const isCur = (cfg.exe_path || "").toLowerCase() === String(item.path || "").toLowerCase();
        useBtn.textContent = isCur ? "当前使用" : "选用此路径";
        useBtn.disabled = isCur;
        useBtn.onclick = () => saveLensBenchPath(String(item.path || ""));

        row.appendChild(left);
        row.appendChild(useBtn);
        candList.appendChild(row);
      });
      candWrap.classList.remove("hidden");
    } else {
      candWrap.classList.add("hidden");
    }
  }
}

async function loadLensBenchSettings() {
  try {
    const r = await fetch("/api/settings/lensbench");
    const d = await r.json();
    if (r.ok && d.ok) _renderLensBenchModal(d);
    return d;
  } catch (e) {
    _setLbBanner("err", `读取 LensBench 设置失败：${e.message}`);
    return null;
  }
}

async function openLensBenchModal() {
  const modal = document.getElementById("lensbenchModal");
  if (!modal) return;
  modal.classList.remove("hidden");
  _setLbBanner(null, "");
  await loadLensBenchSettings();
}

function closeLensBenchModal() {
  document.getElementById("lensbenchModal")?.classList.add("hidden");
}

async function scanLensBenchMachine() {
  const btn = document.getElementById("btnLbScanMachine");
  if (btn) {
    btn.disabled = true;
    btn.textContent = "🔍 正在全盘检索 lb.exe...";
  }
  _setLbBanner("info", "正在扫描本机固定磁盘（自动跳过系统无关目录），请稍候几秒...");
  try {
    const r = await fetch("/api/settings/lensbench/scan", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ deep_scan: true, apply_best: true }),
    });
    const d = await r.json();
    if (!r.ok || !d.ok) throw new Error(d.detail || d.error || `HTTP ${r.status}`);
    _renderLensBenchModal(d);
    const scan = d.last_scan || {};
    if (d.exists) {
      _setLbBanner("ok", `已自动定位并切换至：${d.exe_path}（耗时 ${scan.elapsed_s || 0}s），正在后台预热连接...`);
      pollHealth();
    } else {
      _setLbBanner("warn", `全盘扫描完成（耗时 ${scan.elapsed_s || 0}s，共检 ${scan.scanned_dirs || 0} 个目录），未找到 lb.exe。请确认本机已放置完整的 LensBench/bridge 目录或手动输入路径。`);
    }
  } catch (e) {
    _setLbBanner("err", `扫描失败：${e.message}`);
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.textContent = "🔍 扫描本机查找 lb.exe";
    }
  }
}

async function saveLensBenchPath(overridePath) {
  const input = document.getElementById("lbPathInput");
  const raw = typeof overridePath === "string" ? overridePath : (input?.value || "");
  if (!raw.trim()) {
    _setLbBanner("warn", "请先输入 lb.exe 或 bridge 目录的完整路径，或点击「扫描本机查找」。");
    return;
  }
  _setLbBanner("info", "正在保存路径并热重连 LensBench...");
  try {
    const r = await fetch("/api/settings/lensbench", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ exe_path: raw.trim() }),
    });
    const d = await r.json();
    if (!r.ok || !d.ok) throw new Error(d.detail || d.error || `HTTP ${r.status}`);
    _renderLensBenchModal(d);
    if (d.exists) {
      _setLbBanner("ok", `已保存路径并启动后台预热：${d.exe_path}`);
    } else {
      _setLbBanner("warn", `已保存，但该路径文件不存在：${d.exe_path}`);
    }
    pollHealth();
  } catch (e) {
    _setLbBanner("err", `保存失败：${e.message}`);
  }
}

async function resetLensBenchPath() {
  _setLbBanner("info", "正在清除手动路径并恢复自动发现...");
  try {
    const r = await fetch("/api/settings/lensbench", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ exe_path: null }),
    });
    const d = await r.json();
    if (!r.ok || !d.ok) throw new Error(d.detail || d.error || `HTTP ${r.status}`);
    _renderLensBenchModal(d);
    _setLbBanner(d.exists ? "ok" : "info", d.exists ? `已恢复自动发现：${d.exe_path}` : "已清除手动覆盖，请点击「扫描本机查找 lb.exe」。");
    pollHealth();
  } catch (e) {
    _setLbBanner("err", `重置失败：${e.message}`);
  }
}

// =========================================================================
// Version Check & Open-Source Read-Only Self-Updater (Static Feed / ZIP / Git)
// =========================================================================
let _updateState = { local: null, feed_url: "", last_check: null, last_apply: null };

function _renderUpdateCapsule() {
  const btn = document.getElementById("btnUpdateCapsule");
  const dot = document.getElementById("updateCapsuleDot");
  const lbl = document.getElementById("updateCapsuleLabel");
  if (!btn || !dot || !lbl) return;

  const local = _updateState.local || {};
  const chk = _updateState.last_check;
  const app = _updateState.last_apply;

  if (app && app.updated && app.restart_required) {
    dot.className = "w-2 h-2 rounded-full bg-sky-400 animate-pulse";
    lbl.textContent = "待重启生效";
    btn.className = "inline-flex items-center gap-1.5 px-2.5 py-1 rounded-full bg-sky-950/80 border border-sky-500 text-xs text-sky-200 hover:text-white transition";
    return;
  }

  if (chk && chk.has_update) {
    dot.className = "w-2 h-2 rounded-full bg-emerald-400 animate-pulse";
    lbl.textContent = (chk.mode === "release" || chk.mode === "feed") && chk.remote_version
      ? `新版本 v${chk.remote_version}`
      : `有 ${chk.behind_count || 1} 个更新`;
    btn.className = "inline-flex items-center gap-1.5 px-2.5 py-1 rounded-full bg-emerald-950/80 border border-emerald-500 text-xs text-emerald-200 hover:text-white transition";
    return;
  }

  if (chk && chk.ok === false) {
    dot.className = "w-2 h-2 rounded-full bg-amber-400";
    lbl.textContent = "检测异常";
    btn.className = "inline-flex items-center gap-1.5 px-2.5 py-1 rounded-full bg-slate-950 border border-amber-600/70 text-xs text-amber-200 hover:text-white transition";
    return;
  }

  const verTag = local.app_version ? ` v${local.app_version}` : "";
  dot.className = (local.mode === "release" || local.mode === "feed" || local.mode === "git")
    ? "w-2 h-2 rounded-full bg-emerald-500/80"
    : "w-2 h-2 rounded-full bg-sky-500/80";
  lbl.textContent = `更新${verTag}`;
  btn.className = "inline-flex items-center gap-1.5 px-2.5 py-1 rounded-full bg-slate-950 border border-slate-700 hover:border-sky-500 text-xs text-slate-300 hover:text-white transition";
}

function _setUpdateBanner(tone, text) {
  const box = document.getElementById("updateMessageBanner");
  if (!box) return;
  if (!text) {
    box.classList.add("hidden");
    box.textContent = "";
    return;
  }
  const styles = {
    info: "bg-sky-950/60 border-sky-700/70 text-sky-200",
    ok: "bg-emerald-950/60 border-emerald-700/70 text-emerald-200",
    warn: "bg-amber-950/60 border-amber-700/70 text-amber-200",
    err: "bg-red-950/60 border-red-700/70 text-red-200",
  };
  box.className = `rounded-lg p-2.5 text-xs leading-relaxed border ${styles[tone] || styles.info}`;
  box.textContent = text;
  box.classList.remove("hidden");
}

function _renderUpdateModalBody() {
  const local = _updateState.local || {};
  const chk = _updateState.last_check;
  const app = _updateState.last_apply;

  const modeBadge = document.getElementById("updateModeBadge");
  const verEl = document.getElementById("updateLocalVersion");
  const subEl = document.getElementById("updateLocalSubject");
  const remEl = document.getElementById("updateRemoteStatus");
  const repoWrap = document.getElementById("updateRepoLinkWrap");
  const feedInput = document.getElementById("updateFeedUrlInput");
  const commitsWrap = document.getElementById("updateCommitsWrap");
  const commitsList = document.getElementById("updateCommitsList");
  const changedWrap = document.getElementById("updateChangedWrap");
  const changedPre = document.getElementById("updateChangedFiles");
  const archiveGuide = document.getElementById("updateArchiveGuide");
  const btnApply = document.getElementById("btnApplyUpdates");
  const btnRestart = document.getElementById("btnRestartApp");

  if (modeBadge) {
    if (local.mode === "release") {
      modeBadge.textContent = chk && chk.channel_label ? `Releases · ${chk.channel_label}` : "GitHub Releases + 国内镜像";
    } else if (local.mode === "feed") {
      modeBadge.textContent = "自定义只读源";
    } else if (local.mode === "git") {
      modeBadge.textContent = `Git · ${local.branch || "main"}${local.dirty ? " (有本地修改)" : ""}`;
    } else {
      modeBadge.textContent = "离线包模式";
    }
  }
  if (verEl) {
    const shaPart = local.local_short_sha ? ` · ${local.local_short_sha}` : "";
    verEl.textContent = `v${local.app_version || "0.3.0"}${shaPart}`;
  }
  if (subEl) {
    const dt = local.local_date ? `${String(local.local_date).slice(0, 16)} · ` : "";
    subEl.textContent = `${dt}${local.local_subject || local.version_notes || "标准发行版本"}`;
  }
  if (feedInput && document.activeElement !== feedInput) {
    feedInput.value = _updateState.feed_url || "";
  }
  if (repoWrap) {
    repoWrap.textContent = "";
    const rUrl = local.remote_url || "";
    if (rUrl && /^https?:\/\//i.test(rUrl)) {
      const a = document.createElement("a");
      a.href = rUrl;
      a.target = "_blank";
      a.rel = "noopener noreferrer";
      a.className = "text-sky-400 hover:underline break-all";
      a.textContent = rUrl;
      repoWrap.appendChild(a);
    } else {
      repoWrap.textContent = "未绑定外部更新源（可使用离线 .zip 包升级）";
    }
  }
  if (archiveGuide) {
    archiveGuide.classList.toggle("hidden", local.mode === "release" || local.mode === "feed" || local.mode === "git");
  }

  if (remEl) {
    if (!chk) {
      remEl.textContent = local.mode === "archive"
        ? "未配置在线更新源；可展开下方高级选项导入离线 .zip 更新包。"
        : "点击「检查更新」自动检测最新发行版（直连不通将自动切换国内镜像）。";
    } else if (chk.ok === false) {
      remEl.textContent = chk.error || "检查更新失败";
    } else if (chk.has_update) {
      const ch = chk.channel_label ? ` · ${chk.channel_label}` : "";
      remEl.textContent = (chk.mode === "release" || chk.mode === "feed")
        ? `发现新版本 v${chk.remote_version || "—"}（${chk.remote_date || "最新发行"}${ch}）`
        : `落后远程 ${chk.behind_count} 个提交（最新：${chk.remote_short_sha || "—"}）`;
    } else {
      remEl.textContent = chk.message || "已是最新版本";
    }
  }

  // Pending commits / changelog list (DOM textContent only — XSS-safe)
  if (commitsWrap && commitsList) {
    commitsList.textContent = "";
    const list = (chk && Array.isArray(chk.pending_commits)) ? chk.pending_commits : [];
    if (list.length > 0) {
      list.forEach(c => {
        const row = document.createElement("div");
        row.className = "px-2.5 py-1.5 flex items-start gap-2";
        const sha = document.createElement("span");
        sha.className = "font-mono text-sky-300 shrink-0";
        sha.textContent = String(c.sha || "");
        const dt = document.createElement("span");
        dt.className = "font-mono text-slate-500 shrink-0";
        dt.textContent = String(c.date || "");
        const msg = document.createElement("span");
        msg.className = "text-slate-200 break-words";
        msg.textContent = String(c.subject || "");
        row.appendChild(sha);
        row.appendChild(dt);
        row.appendChild(msg);
        commitsList.appendChild(row);
      });
      commitsWrap.classList.remove("hidden");
    } else {
      commitsWrap.classList.add("hidden");
    }
  }

  // Applied changed files list
  if (changedWrap && changedPre) {
    if (app && app.updated && Array.isArray(app.changed_files) && app.changed_files.length > 0) {
      changedPre.textContent = app.changed_files.join("\n");
      changedWrap.classList.remove("hidden");
    } else {
      changedWrap.classList.add("hidden");
    }
  }

  // Action buttons visibility
  if (btnApply) {
    const showApply = (local.mode === "release" || local.mode === "feed" || local.mode === "git") && chk && chk.has_update;
    btnApply.classList.toggle("hidden", !showApply);
    btnApply.disabled = !(showApply && chk.can_auto_update);
    btnApply.textContent = (local.mode === "release" || local.mode === "feed") ? "⬇ 一键下载更新" : "⬇ 一键快进更新";
    btnApply.title = (chk && chk.block_reason) ? chk.block_reason : "只读下载并校验 SHA-256，保留本地 data/ 数据";
  }
  if (btnRestart) {
    const showRestart = !!(app && app.updated);
    btnRestart.classList.toggle("hidden", !showRestart);
    btnRestart.textContent = (app && app.restart_required) ? "↻ 立即重启应用生效" : "↻ 刷新页面生效";
  }

  _renderUpdateCapsule();
}

async function loadLocalUpdateStatus() {
  try {
    const r = await fetch("/api/system/update/status");
    if (!r.ok) return;
    const d = await r.json();
    _updateState.local = d.local || null;
    _updateState.feed_url = d.feed_url || "";
    if (d.last_check) _updateState.last_check = d.last_check;
    if (d.last_apply) _updateState.last_apply = d.last_apply;
    _renderUpdateCapsule();
  } catch (e) {}
}

async function openUpdateModal() {
  const modal = document.getElementById("updateModal");
  if (!modal) return;
  modal.classList.remove("hidden");
  _setUpdateBanner(null, "");
  await loadLocalUpdateStatus();
  _renderUpdateModalBody();
  // Auto-check on open when an online source (GitHub Releases / static feed / git) is active
  const mode = _updateState.local?.mode;
  const lastAt = _updateState.last_check?.checked_at || 0;
  if ((mode === "release" || mode === "feed" || mode === "git") && (!_updateState.last_check || (Date.now() / 1000 - lastAt) > 60)) {
    await checkForUpdatesNow();
  }
}

function closeUpdateModal() {
  document.getElementById("updateModal")?.classList.add("hidden");
}

async function saveUpdateFeedUrl() {
  const input = document.getElementById("updateFeedUrlInput");
  const url = (input?.value || "").trim();
  _setUpdateBanner("info", url ? "正在保存只读静态更新源..." : "正在清除静态更新源...");
  try {
    const r = await fetch("/api/system/update/config", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ feed_url: url }),
    });
    const d = await r.json();
    if (!r.ok || !d.ok) throw new Error(d.detail || d.error || `HTTP ${r.status}`);
    _updateState.local = d.local || _updateState.local;
    _updateState.feed_url = d.feed_url || "";
    _updateState.last_check = null;
    _renderUpdateModalBody();
    _setUpdateBanner("ok", url ? "已保存静态更新源，点击「检查更新」即可校验版本。" : "已清空静态更新源。");
  } catch (e) {
    _setUpdateBanner("err", `保存更新源失败：${e.message}`);
  }
}

async function checkForUpdatesNow() {
  const btn = document.getElementById("btnCheckUpdates");
  if (btn) {
    btn.disabled = true;
    btn.textContent = "🔍 正在检查更新...";
  }
  _setUpdateBanner("info", "正在只读检测远程版本清单，请稍候...");
  try {
    const r = await fetch("/api/system/update/check", { method: "POST" });
    const d = await r.json();
    if (!r.ok) throw new Error(d.detail || d.error || `HTTP ${r.status}`);
    if (d.local) _updateState.local = d.local;
    _updateState.last_check = d;
    if (d.ok === false) {
      _setUpdateBanner("err", d.error || "检查更新失败");
    } else if (d.has_update && d.can_auto_update) {
      _setUpdateBanner("ok", d.message || "发现可安装更新");
    } else if (d.has_update) {
      _setUpdateBanner("warn", d.message || "发现更新但本地有修改冲突");
    } else {
      _setUpdateBanner("info", d.message || "已是最新版本");
    }
  } catch (e) {
    _setUpdateBanner("err", `检查更新异常：${e.message}`);
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.textContent = "🔍 检查更新";
    }
    _renderUpdateModalBody();
  }
}

async function applyUpdatesNow() {
  const btnApply = document.getElementById("btnApplyUpdates");
  const btnCheck = document.getElementById("btnCheckUpdates");
  const installDeps = !!document.getElementById("updateInstallDepsCb")?.checked;
  if (btnApply) {
    btnApply.disabled = true;
    btnApply.textContent = "⬇ 正在应用更新...";
  }
  if (btnCheck) btnCheck.disabled = true;
  _setUpdateBanner("info", "正在安全下载/应用最新代码（严格保留本地 data/ 与 .venv/）...");
  try {
    const r = await fetch(`/api/system/update/apply?install_deps=${installDeps ? "true" : "false"}`, {
      method: "POST",
    });
    const d = await r.json();
    if (!r.ok || !d.ok) throw new Error(d.error || d.detail || `HTTP ${r.status}`);
    if (d.local) _updateState.local = d.local;
    _updateState.last_apply = d;
    _updateState.last_check = {
      ok: true,
      mode: d.mode || _updateState.local?.mode || "archive",
      checked_at: Date.now() / 1000,
      local: d.local,
      has_update: false,
      behind_count: 0,
      ahead_count: 0,
      can_auto_update: false,
      pending_commits: [],
      message: `已是最新版本（${d.new_short_sha || ""}）。`,
    };
    const extra = d.deps_note ? ` ${d.deps_note}` : "";
    _setUpdateBanner("ok", `${d.message || "更新完成"}${extra}`);
  } catch (e) {
    _setUpdateBanner("err", `应用更新失败：${e.message}`);
  } finally {
    if (btnCheck) btnCheck.disabled = false;
    _renderUpdateModalBody();
  }
}

async function uploadUpdateZipPackage(input) {
  const file = input?.files?.[0];
  if (!file) return;
  const installDeps = !!document.getElementById("updateInstallDepsCb")?.checked;
  const btnUp = document.getElementById("btnUploadUpdateZip");
  if (btnUp) {
    btnUp.disabled = true;
    btnUp.textContent = "📦 正在校验并解压...";
  }
  _setUpdateBanner("info", `正在校验离线更新包 ${file.name} 并安全覆盖代码（保留 data/）...`);
  try {
    const fd = new FormData();
    fd.append("file", file);
    const r = await fetch(`/api/system/update/upload?install_deps=${installDeps ? "true" : "false"}`, {
      method: "POST",
      body: fd,
    });
    const d = await r.json();
    if (!r.ok || !d.ok) throw new Error(d.detail || d.error || `HTTP ${r.status}`);
    if (d.local) _updateState.local = d.local;
    _updateState.last_apply = d;
    const extra = d.deps_note ? ` ${d.deps_note}` : "";
    _setUpdateBanner("ok", `${d.message || "离线更新完成"}${extra}`);
  } catch (e) {
    _setUpdateBanner("err", `离线包更新失败：${e.message}`);
  } finally {
    input.value = "";
    if (btnUp) {
      btnUp.disabled = false;
      btnUp.textContent = "📦 导入更新包 (.zip)";
    }
    _renderUpdateModalBody();
  }
}

async function restartAppAfterUpdate() {
  const app = _updateState.last_apply;
  if (app && app.updated && !app.restart_required) {
    window.location.reload();
    return;
  }
  const btn = document.getElementById("btnRestartApp");
  if (btn) {
    btn.disabled = true;
    btn.textContent = "↻ 正在重启...";
  }
  const prevId = _lastKnownInstanceId;
  _setUpdateBanner("info", "正在通知后端平滑重启，请稍候（桌面端将自动重新打开窗口，浏览器模式将自动刷新）...");
  try {
    const r = await fetch("/api/system/restart", { method: "POST" });
    const d = await r.json();
    if (!r.ok || !d.ok) throw new Error(d.detail || d.error || "重启请求被拒绝");
    _setUpdateBanner("ok", d.message || "正在重启...");
    // Poll /api/health for new instance_id (works cleanly in browser mode)
    const startMs = Date.now();
    const timer = setInterval(async () => {
      if (Date.now() - startMs > 25000) {
        clearInterval(timer);
        _setUpdateBanner("warn", "重启等待超时，请手动刷新页面或重新双击 OpticBench.vbs。");
        return;
      }
      try {
        const hr = await fetch("/api/health", { cache: "no-store" });
        if (hr.ok) {
          const hd = await hr.json();
          if (hd && hd.ok && hd.instance_id && hd.instance_id !== prevId) {
            clearInterval(timer);
            window.location.reload();
          }
        }
      } catch (_) {}
    }, 1000);
  } catch (e) {
    if (btn) {
      btn.disabled = false;
      btn.textContent = "↻ 立即重启应用生效";
    }
    _setUpdateBanner("err", `重启失败：${e.message}`);
  }
}

init();
