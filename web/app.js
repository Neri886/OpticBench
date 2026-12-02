// OpticBench Interactive Web UI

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

function syncSpotFieldSelector() {
  const fields = state.spec?.source?.fields;
  if (!fields) return;
  const isAngle = String(state.spec.source.object_distance_mm).toLowerCase() === "inf";
  const unit = isAngle ? "°" : "mm";
  const html = fields.map((f, i) => {
    const coord = f.x ? `(${f.x}, ${f.y})${unit}` : `${f.y}${unit}`;
    return `<option value="${i}">视场 ${i + 1}: ${coord}</option>`;
  }).join("");
  ["optSpotField", "chromField"].forEach(id => {
    const sel = document.getElementById(id);
    if (!sel) return;
    const prev = Number(sel.value) || 0;
    sel.innerHTML = html;
    sel.value = String(Math.min(prev, Math.max(0, fields.length - 1)));
  });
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
  await Promise.all([pollHealth(), loadMetricPacks(), loadChromMetricsCatalog(), loadPresets()]);
  syncChromRangeFromSource();
  setInterval(pollHealth, 5000);
}

async function pollHealth() {
  try {
    const r = await fetch("/api/health");
    const d = await r.json();
    const dot = document.getElementById("engineDot");
    const txt = document.getElementById("engineStatusText");
    if (d.engine_ready) {
      dot.className = "w-2 h-2 rounded-full bg-emerald-400";
      txt.textContent = `LensBench ${d.server_info?.version || ""} 就绪`;
    } else {
      dot.className = "w-2 h-2 rounded-full bg-amber-400 animate-pulse";
      txt.textContent = "LensBench 后台预热中...";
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
          <input class="inp w-full" value="${src.object_distance_mm}" onchange="state.spec.source.object_distance_mm = this.value.trim().toLowerCase()==='inf' ? 'inf' : Number(this.value)" />
        </div>
        <div>
          <label class="text-[11px] text-slate-400">视场 Y (逗号分隔)</label>
          <input class="inp w-full" value="${src.fields.map(f => f.y).join(", ")}" onchange="updateSourceFields(this.value)" />
        </div>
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
        <div class="text-xs font-semibold text-slate-100 leading-snug line-clamp-2" title="${el.name}">${idx + 1}. ${el.name}</div>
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
  ["stock", "basic", "upload"].forEach(t => {
    document.getElementById(`tab${t[0].toUpperCase() + t.slice(1)}`).classList.toggle("hidden", t !== tab);
    const btn = document.getElementById(`tabBtn${t[0].toUpperCase() + t.slice(1)}`);
    btn.className = `btn text-xs ${t === tab ? "btn-primary" : "btn-ghost"}`;
  });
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
          <span class="text-sky-300">${item.vendor}</span> ${item.part_no}
          <span class="text-slate-400 font-normal">(${item.category_label})</span>
        </div>
        <div class="text-[11px] text-slate-400 truncate">
          f=${item.efl_mm ?? "?"} mm | BFL=${item.bfl_mm ?? "?"} mm (λ=${item.ref_wavelength_um}µm) | Ø${item.diameter_mm ?? "?"} mm | 玻璃: ${item.primary_glass || "-"}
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
  document.getElementById("catalogCountText").textContent = `现货库 ${(cat.supported || 0).toLocaleString()} 件`;
  const vSel = document.getElementById("catVendor");
  if (!vSel || !Array.isArray(cat.vendors)) return;
  const prev = vSel.value || "all";
  vSel.innerHTML = `<option value="all">全部厂商 (${cat.vendors.length})</option>` + cat.vendors.map(v =>
    `<option value="${v.vendor}">${v.vendor} (${v.supported})</option>`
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
    header.textContent = `识别到 ${sys.element_count} 个独立光学元件 · 光源 EPD=${src.aperture_value}mm, 波长 [${src.wavelengths_um.join(", ")}] µm`;
    list.innerHTML = sys.summary.map((e, i) => `
      <div class="flex items-center justify-between bg-slate-900/70 px-2 py-1 rounded">
        <span><b class="text-sky-300">${i + 1}.</b> ${e.name} ${e.is_stop ? '<span class="badge bg-amber-900/70 text-amber-200 ml-1">光阑</span>' : ""}</span>
        <span class="text-slate-400">前距 ${e.spacing_before_mm} mm · ${e.surfaces}面</span>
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
      ? `<div class="text-slate-400">表面数：${item.surfaces.length}，玻璃：${item.primary_glass || "-"}</div>`
      : `<div class="text-red-300">包含暂不支持的面型/指令：${item.unsupported_reason}</div>`;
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
  box.innerHTML = list.map(w => `<div>⚠ ${w}</div>`).join("");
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

function _renderPackCardsHtml(pack, resById) {
  return (pack.metrics || []).map(m => {
    const r = resById[m.id];
    const status = r ? r.status : "pending";
    let valHtml = `<span class="text-slate-500">—</span>`;
    let subHtml = `<span class="text-slate-500">${m.description || ""}</span>`;
    if (status === "ok" && r.value !== null && r.value !== undefined) {
      valHtml = `<span class="text-sky-200 font-bold text-sm">${fmtNum(r.value, 4)} <span class="text-[11px] font-normal text-slate-400">${m.unit || ""}</span></span>`;
      if (m.caveat) subHtml = `<span class="text-amber-300/80">注: ${m.caveat}</span>`;
    } else if (status === "not_applicable") {
      valHtml = `<span class="badge bg-slate-800 text-slate-400">不适用</span>`;
      subHtml = `<span class="text-slate-400">${r.reason || ""}</span>`;
    } else if (status === "failed") {
      valHtml = `<span class="badge bg-red-950 text-red-300">缺测</span>`;
      subHtml = `<span class="text-red-300/80">${r.reason || ""}</span>`;
    }
    const delBtn = pack.kind === "user_custom"
      ? `<button onclick="deleteCustomMetric('${m.id}')" class="text-slate-500 hover:text-red-400 ml-1" title="删除自定义指标">✕</button>`
      : "";
    return `
      <div class="bg-slate-900/80 border border-slate-800 rounded-lg p-2 flex flex-col justify-between gap-1">
        <div class="flex items-start justify-between gap-1">
          <div class="font-medium text-slate-200 leading-tight">
            ${m.name}
            ${m.is_legacy ? '<span class="badge bg-amber-900/70 text-amber-200 ml-1">旧口径对照</span>' : ""}
            ${m.layer === "wave" ? '<span class="badge bg-cyan-900/70 text-cyan-200 ml-1">波动层</span>' : ""}
          </div>
          ${delBtn}
        </div>
        <div>${valHtml}</div>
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
  specWrap.innerHTML = specialPacks.map(pack => {
    const kindBadge = pack.kind === "builtin" ? "内置专项包" : (pack.kind === "imported_pack" ? "已导入专项包" : "我的自定义/AI");
    return `
      <div class="border border-slate-800 rounded-lg p-2.5 space-y-2 bg-slate-950/60">
        <div class="flex flex-wrap items-center justify-between gap-2">
          <div class="flex items-center gap-2">
            <span class="font-semibold text-slate-100">${pack.name}</span>
            <span class="badge bg-violet-950 text-violet-300 border border-violet-700/50">${kindBadge} v${pack.version}</span>
          </div>
          <span class="text-[11px] text-slate-400">${pack.description || ""}</span>
        </div>
        <div class="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-4 gap-2">${_renderPackCardsHtml(pack, resById)}</div>
      </div>
    `;
  }).join("");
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
    tSel.innerHTML = opts.map(([v, l]) => `<option value="${v}">${l}</option>`).join("");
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

async function startSweep() {
  showError(null);
  const metrics = Array.from(document.querySelectorAll(".sweep-metric-cb:checked")).map(c => c.value);
  if (!metrics.length) { showError("请至少勾选一个观测指标"); return; }
  const req = {
    spec: state.spec,
    axis1: readAxisFromUi(1),
    axis2: document.getElementById("ax2Enable").checked ? readAxisFromUi(2) : null,
    metrics,
    mtf_freq_lpmm: Number(document.getElementById("sweepMtfFreq").value) || 30,
  };
  const r = await fetch("/api/sweeps", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(req),
  });
  const job = await r.json();
  if (!r.ok) { showError(job.detail || "提交扫描失败"); return; }
  state.lastSweepJob = job;
  document.getElementById("sweepProgressWrap").classList.remove("hidden");
  document.getElementById("btnCancelSweep").classList.remove("hidden");
  document.getElementById("btnStartSweep").disabled = true;
  pollSweepJob(job.job_id);
}

async function pollSweepJob(jobId) {
  if (state.sweepPollTimer) clearTimeout(state.sweepPollTimer);
  const r = await fetch(`/api/sweeps/${jobId}`);
  const job = await r.json();
  state.lastSweepJob = job;
  const pct = job.total_points ? Math.round((job.completed_points / job.total_points) * 100) : 0;
  document.getElementById("sweepProgressBar").style.width = `${pct}%`;
  document.getElementById("sweepProgressPct").textContent = `${pct}% (${job.completed_points}/${job.total_points})`;
  document.getElementById("sweepProgressLabel").textContent = `任务 ${job.job_id} 状态: ${job.status}`;

  if (job.status === "queued" || job.status === "running") {
    state.sweepPollTimer = setTimeout(() => pollSweepJob(jobId), 400);
    return;
  }
  document.getElementById("btnCancelSweep").classList.add("hidden");
  document.getElementById("btnStartSweep").disabled = false;
  if (job.status === "failed") { showError(`扫描失败: ${job.error}`); return; }
  if (job.status === "done" && job.result) {
    document.getElementById("btnExportCsv").classList.remove("hidden");
    renderSweepResult(job.result);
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

function plotSweepMetric(mKey) {
  const res = state.lastSweepJob?.result;
  if (!res) return;
  state.activeSweepMetric = mKey;
  Object.keys(res.metrics).forEach(k => {
    const b = document.getElementById(`swTab_${k}`);
    if (b) b.className = `btn text-xs py-1 px-2.5 ${k === mKey ? "btn-primary" : "btn-ghost"}`;
  });
  const label = METRIC_META[mKey]?.label || mKey;
  const xLabel = `${res.axis1.element_id || res.axis1.target}.${res.axis1.param}`;
  const layoutBase = {
    paper_bgcolor: "#020617",
    plot_bgcolor: "#0f172a",
    font: { color: "#e2e8f0", size: 12 },
    margin: { t: 40, r: 30, b: 50, l: 65 },
  };
  if (res.mode === "1d") {
    Plotly.newPlot("sweepPlot", [{
      x: res.x,
      y: res.metrics[mKey],
      type: "scatter",
      mode: "lines+markers",
      line: { color: "#38bdf8", width: 2.5 },
      marker: { size: 6 },
    }], {
      ...layoutBase,
      title: `${label} 随 ${xLabel} 变化`,
      xaxis: { title: xLabel, gridcolor: "#1e293b" },
      yaxis: { title: label, gridcolor: "#1e293b" },
    }, PLOTLY_CONFIG);
  } else {
    const yLabel = `${res.axis2.element_id || res.axis2.target}.${res.axis2.param}`;
    Plotly.newPlot("sweepPlot", [{
      x: res.x,
      y: res.y,
      z: res.metrics[mKey],
      type: "heatmap",
      colorscale: "Viridis",
      colorbar: { title: label },
    }], {
      ...layoutBase,
      title: `${label} 二维敏感度热图`,
      xaxis: { title: xLabel },
      yaxis: { title: yLabel },
    }, PLOTLY_CONFIG);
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
  document.getElementById("aiDrawer").classList.toggle("hidden");
}
function toggleAiConfig() {
  document.getElementById("aiConfigBox").classList.toggle("hidden");
}
function loadAiConfig() {
  document.getElementById("aiApiBase").value = localStorage.getItem("ob_ai_base") || "";
  document.getElementById("aiApiKey").value = localStorage.getItem("ob_ai_key") || "";
  document.getElementById("aiModel").value = localStorage.getItem("ob_ai_model") || "";
}
function saveAiConfig() {
  localStorage.setItem("ob_ai_base", document.getElementById("aiApiBase").value.trim());
  localStorage.setItem("ob_ai_key", document.getElementById("aiApiKey").value.trim());
  localStorage.setItem("ob_ai_model", document.getElementById("aiModel").value.trim());
  toggleAiConfig();
}

async function sendAiChat() {
  const inp = document.getElementById("aiInput");
  const msg = inp.value.trim();
  if (!msg) return;
  inp.value = "";
  const box = document.getElementById("aiMessages");
  box.innerHTML += `<div class="bg-sky-900/50 rounded-lg p-2.5 text-slate-100 ml-6">${msg}</div>`;
  box.scrollTop = box.scrollHeight;

  const r = await fetch("/api/ai/chat", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      message: msg,
      spec: state.spec,
      api_base: localStorage.getItem("ob_ai_base") || null,
      api_key: localStorage.getItem("ob_ai_key") || null,
      model: localStorage.getItem("ob_ai_model") || null,
      last_analysis: state.lastAnalysis ? {
        spec_sha256: state.lastAnalysis.spec_sha256,
        evidence_ids: state.lastAnalysis.evidence_ids,
        paraxial: state.lastAnalysis.paraxial?.data,
        spot: state.lastAnalysis.spot?.data,
      } : null,
    }),
  });
  const d = await r.json();
  const replyDiv = document.createElement("div");
  replyDiv.className = "bg-slate-800/80 rounded-lg p-2.5 text-slate-200 space-y-2 whitespace-pre-wrap";
  replyDiv.textContent = r.ok ? d.reply : `请求失败: ${d.detail}`;

  if (r.ok && d.proposal && d.proposal.proposal_type === "custom_metric") {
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
    (d.proposal.groups || []).forEach(g => {
      const first = (g.candidates || [])[0];
      if (!first) return;
      const btn = document.createElement("button");
      btn.className = "btn btn-primary text-xs w-full mt-1";
      btn.textContent = `＋ 加入 ${g.role}: ${first.vendor} ${first.part_no} (f=${first.efl_mm}mm)`;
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

init();
