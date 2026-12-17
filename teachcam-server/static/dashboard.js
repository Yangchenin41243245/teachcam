// TeachCam 儀表板
const css = getComputedStyle(document.documentElement);
const v = (name) => css.getPropertyValue(name).trim();
const SERIES = [1, 2, 3, 4, 5, 6, 7, 8].map((i) => v(`--series-${i}`));
const SURFACE = v('--surface-1');
const GRID = v('--grid');
const TEXT2 = v('--text-secondary');
const CRITICAL = v('--status-critical');

Chart.defaults.color = TEXT2;
Chart.defaults.font.family = getComputedStyle(document.body).fontFamily;
Chart.defaults.font.size = 12;
Chart.defaults.animation = false;
Chart.defaults.plugins.legend.display = false;
Object.assign(Chart.defaults.plugins.tooltip, {
  backgroundColor: '#2c2c2c', borderColor: '#3a3a3a', borderWidth: 1,
  titleColor: '#efefef', bodyColor: '#efefef', padding: 10, boxPadding: 4,
});

let config = null;        // /api/config
let colorOf = {};         // 類別 → 顏色（依 labels.txt 順序固定，不隨排名變動）
let range = '1h';
const deviceCards = {};   // device → { el, chart }

const pct = (x, d = 0) => (x == null ? '–' : `${(x * 100).toFixed(d)}%`);
const fmtTime = (ts, withDate) => {
  const d = new Date(ts * 1000);
  const hm = d.toLocaleTimeString('zh-TW', { hour12: false, hour: '2-digit', minute: '2-digit' });
  return withDate ? `${d.getMonth() + 1}/${d.getDate()} ${hm}` : hm;
};
const esc = (s) => String(s).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
const WARN_SVG = '<svg class="warn-icon" width="18" height="18" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="M12 2 1 21h22L12 2zm1 15h-2v2h2v-2zm0-7h-2v5h2v-5z"/></svg>';

const gridScale = (extra = {}) => ({
  grid: { color: GRID, drawTicks: false }, border: { display: false }, ticks: { padding: 6 }, ...extra,
});

async function getJSON(url) {
  const r = await fetch(url, { cache: 'no-store' });
  if (!r.ok) throw new Error(`HTTP ${r.status}`);
  return r.json();
}

function setServerStatus(ok) {
  document.getElementById('server-status').innerHTML = ok
    ? `<span class="dot" style="background:${v('--status-good')}"></span>伺服器運作中`
    : `<span class="dot" style="background:${CRITICAL}"></span>無法連線伺服器`;
}

// ── 即時監控 ───────────────────────────────────────────────
function createDeviceCard(dev) {
  const el = document.createElement('div');
  el.className = 'card device';
  el.innerHTML = `
    <img alt="最新影像">
    <div>
      <div class="head"><strong>${esc(dev)}</strong><span class="badge"></span></div>
      <div class="top"></div>
      <div class="bars">${config.labels.map((lb) => `
        <div class="bar-row" data-label="${esc(lb)}">
          <span>${esc(lb)}</span>
          <div class="bar-track"><div class="bar-fill" style="background:${colorOf[lb]};width:0"></div></div>
          <span class="val">–</span>
        </div>`).join('')}
      </div>
      <div class="stats"><span>FPS <b class="fps">–</b></span><span>延遲 <b class="lat">–</b></span><span>更新 <b class="upd">–</b></span></div>
    </div>
    <div class="spark"><canvas></canvas></div>`;
  const chart = new Chart(el.querySelector('canvas'), {
    type: 'line',
    data: {
      datasets: config.labels.map((lb) => ({
        label: lb, data: [], borderColor: colorOf[lb], backgroundColor: colorOf[lb],
        borderWidth: 2, pointRadius: 0, pointHoverRadius: 4, tension: 0.25,
      })),
    },
    options: {
      maintainAspectRatio: false,
      interaction: { mode: 'index', intersect: false },
      scales: {
        x: gridScale({ type: 'linear', min: -60, max: 0, ticks: { callback: (x) => (x === 0 ? '現在' : `${-x}s`), stepSize: 10 } }),
        y: gridScale({ min: 0, max: 1, ticks: { callback: (y) => pct(y), stepSize: 0.5 } }),
      },
      plugins: {
        tooltip: {
          callbacks: {
            title: (items) => `${(-items[0].parsed.x).toFixed(1)} 秒前`,
            label: (it) => ` ${it.dataset.label}: ${pct(it.parsed.y, 1)}`,
          },
        },
      },
    },
  });
  return { el, chart };
}

async function refreshLive() {
  let data;
  try {
    data = await getJSON('/api/live');
    setServerStatus(true);
  } catch {
    setServerStatus(false);
    return;
  }
  const container = document.getElementById('devices');
  if (data.devices.length === 0) {
    if (!container.querySelector('.empty')) {
      container.innerHTML = '<div class="card empty">尚無裝置連線。在手機 App 開始串流後，畫面會出現在這裡。</div>';
      for (const k of Object.keys(deviceCards)) delete deviceCards[k];
    }
    return;
  }
  container.querySelector('.empty')?.remove();

  const seen = new Set();
  for (const d of data.devices) {
    seen.add(d.device);
    let card = deviceCards[d.device];
    if (!card) {
      card = deviceCards[d.device] = createDeviceCard(d.device);
      container.appendChild(card.el);
    }
    const { el, chart } = card;
    const badge = el.querySelector('.badge');
    badge.className = `badge${d.online ? ' online' : ''}`;
    badge.innerHTML = `<span class="dot" style="background:${d.online ? v('--status-good') : TEXT2}"></span>${d.online ? '串流中' : '離線'}`;

    // 最高類別
    const top = config.labels.reduce((a, b) => (d.probs[a] >= d.probs[b] ? a : b));
    const isAlert = top === config.alert_label && d.probs[top] >= config.alert_threshold;
    const topEl = el.querySelector('.top');
    topEl.className = `top${isAlert ? ' alert' : ''}`;
    topEl.innerHTML = `${isAlert ? WARN_SVG : ''}${esc(top)} <span class="muted" style="font-size:15px;font-weight:400">${pct(d.probs[top], 1)}</span>`;

    for (const row of el.querySelectorAll('.bar-row')) {
      const p = d.probs[row.dataset.label] ?? 0;
      row.querySelector('.bar-fill').style.width = `${(p * 100).toFixed(1)}%`;
      row.querySelector('.val').textContent = pct(p, 1);
    }
    el.querySelector('.fps').textContent = d.fps.toFixed(1);
    el.querySelector('.lat').textContent = `${d.latency_ms.toFixed(0)} ms`;
    el.querySelector('.upd').textContent = new Date(d.ts * 1000).toLocaleTimeString('zh-TW', { hour12: false });

    if (d.online) el.querySelector('img').src = `/api/frame/${encodeURIComponent(d.device)}?t=${d.ts}`;

    chart.data.datasets.forEach((ds, i) => {
      ds.data = d.history.map((h) => ({ x: h.ts - data.now, y: h.p[i] }));
    });
    chart.update();
  }
  for (const k of Object.keys(deviceCards)) {
    if (!seen.has(k)) {
      deviceCards[k].chart.destroy();
      deviceCards[k].el.remove();
      delete deviceCards[k];
    }
  }
}

// ── 歷史分析 ───────────────────────────────────────────────
let timelineChart, alertsChart, shareChart, histChart;

function initHistoryCharts() {
  document.getElementById('legend-timeline').innerHTML = config.labels
    .map((lb) => `<span><i style="background:${colorOf[lb]}"></i>${esc(lb)}</span>`).join('');

  timelineChart = new Chart(document.getElementById('chart-timeline'), {
    type: 'bar',
    data: {
      labels: [],
      datasets: config.labels.map((lb) => ({
        label: lb, data: [], backgroundColor: colorOf[lb],
        borderColor: SURFACE, borderWidth: { top: 2 }, borderSkipped: 'bottom', categoryPercentage: 0.9, barPercentage: 0.95,
      })),
    },
    options: {
      maintainAspectRatio: false,
      interaction: { mode: 'index', intersect: false },
      scales: {
        x: gridScale({ stacked: true, grid: { display: false }, ticks: { maxRotation: 0, autoSkipPadding: 16 } }),
        y: gridScale({ stacked: true, beginAtZero: true, ticks: { precision: 0 } }),
      },
      plugins: {
        tooltip: {
          callbacks: {
            footer: (items) => `合計 ${items.reduce((s, it) => s + it.parsed.y, 0)} 幀`,
          },
        },
      },
    },
  });

  alertsChart = new Chart(document.getElementById('chart-alerts'), {
    type: 'bar',
    data: { labels: [], datasets: [{ label: '警報', data: [], backgroundColor: colorOf[config.alert_label] ?? SERIES[0], borderRadius: { topLeft: 4, topRight: 4 }, borderSkipped: 'bottom' }] },
    options: {
      maintainAspectRatio: false,
      scales: {
        x: gridScale({ grid: { display: false }, ticks: { maxRotation: 0, autoSkipPadding: 16 } }),
        y: gridScale({ beginAtZero: true, ticks: { precision: 0 } }),
      },
      plugins: { tooltip: { callbacks: { label: (it) => ` ${it.parsed.y} 次警報` } } },
    },
  });

  shareChart = new Chart(document.getElementById('chart-share'), {
    type: 'bar',
    data: { labels: config.labels, datasets: [{ data: [], backgroundColor: config.labels.map((lb) => colorOf[lb]), borderRadius: { topRight: 4, bottomRight: 4 }, borderSkipped: 'left', barPercentage: 0.6 }] },
    options: {
      indexAxis: 'y',
      maintainAspectRatio: false,
      scales: {
        x: gridScale({ min: 0, max: 1, ticks: { callback: (x) => pct(x), stepSize: 0.25 } }),
        y: gridScale({ grid: { display: false }, ticks: { color: v('--text-primary') } }),
      },
      plugins: { tooltip: { callbacks: { label: (it) => ` ${pct(it.parsed.x, 1)}（${shareChart._counts?.[it.dataIndex] ?? 0} 幀）` } } },
    },
  });

  histChart = new Chart(document.getElementById('chart-hist'), {
    type: 'bar',
    data: {
      labels: Array.from({ length: 10 }, (_, i) => `${i * 10}–${i * 10 + 10}%`),
      datasets: [{ data: [], backgroundColor: SERIES[0], borderRadius: { topLeft: 4, topRight: 4 }, borderSkipped: 'bottom', barPercentage: 0.9, categoryPercentage: 0.95 }],
    },
    options: {
      maintainAspectRatio: false,
      scales: {
        x: gridScale({ grid: { display: false } }),
        y: gridScale({ beginAtZero: true, ticks: { precision: 0 } }),
      },
      plugins: { tooltip: { callbacks: { title: (items) => `信心度 ${items[0].label}`, label: (it) => ` ${it.parsed.y} 幀` } } },
    },
  });
}

async function refreshStats() {
  let s;
  try { s = await getJSON(`/api/stats?range=${range}`); } catch { return; }
  const multiDay = s.buckets.length && (s.buckets.at(-1) - s.buckets[0]) > 86400;
  const tLabels = s.buckets.map((b) => fmtTime(b, multiDay));

  timelineChart.data.labels = tLabels;
  timelineChart.data.datasets.forEach((ds) => { ds.data = s.series[ds.label] ?? []; });
  timelineChart.update();

  alertsChart.data.labels = tLabels;
  alertsChart.data.datasets[0].data = s.alerts;
  alertsChart.update();
  const mins = s.bucket_s / 60;
  document.getElementById('alerts-sub').textContent = `每 ${mins >= 60 ? `${mins / 60} 小時` : `${mins} 分鐘`}`;

  const total = s.summary.frames || 0;
  const counts = config.labels.map((lb) => s.totals[lb] ?? 0);
  shareChart._counts = counts;
  shareChart.data.datasets[0].data = counts.map((n) => (total ? n / total : 0));
  shareChart.update();

  histChart.data.datasets[0].data = s.confidence_hist;
  histChart.update();

  const sm = s.summary;
  document.getElementById('kpi-frames').textContent = sm.frames.toLocaleString();
  document.getElementById('kpi-ratio').textContent = pct(sm.alert_ratio, 1);
  const ev = document.getElementById('kpi-events');
  ev.className = `value${sm.events ? ' critical' : ''}`;
  ev.innerHTML = `${sm.events ? WARN_SVG : ''}${sm.events.toLocaleString()}`;
  document.getElementById('kpi-conf').textContent = pct(sm.avg_conf, 1);
  document.getElementById('kpi-latency').textContent = sm.avg_latency_ms == null ? '–' : `${sm.avg_latency_ms.toFixed(0)} ms`;
}

async function refreshEvents() {
  let evs;
  try { evs = await getJSON('/api/events?limit=30'); } catch { return; }
  const body = document.getElementById('events-body');
  if (!evs.length) {
    body.innerHTML = '<tr><td colspan="5" class="muted" style="padding:20px">尚無警報</td></tr>';
    return;
  }
  body.innerHTML = evs.map((e) => `
    <tr>
      <td>${e.snapshot ? `<img src="/snapshots/${encodeURIComponent(e.snapshot)}" alt="快照" loading="lazy">` : '<span class="muted">–</span>'}</td>
      <td class="num">${new Date(e.ts * 1000).toLocaleString('zh-TW', { hour12: false })}</td>
      <td>${esc(e.device)}</td>
      <td>${WARN_SVG.replace('width="18" height="18"', 'width="14" height="14" style="vertical-align:-2px;margin-right:4px"')}${esc(e.label)}</td>
      <td class="num">${pct(e.prob, 1)}</td>
    </tr>`).join('');
}

// ── 啟動 ──────────────────────────────────────────────────
async function main() {
  try {
    config = await getJSON('/api/config');
  } catch {
    setServerStatus(false);
    setTimeout(main, 3000);
    return;
  }
  config.labels.forEach((lb, i) => { colorOf[lb] = SERIES[i % SERIES.length]; });
  document.getElementById('model-meta').textContent =
    `模型 ${config.model}・警報條件 ${config.alert_label} ≥ ${pct(config.alert_threshold)}`;
  document.getElementById('kpi-ratio-label').textContent = `${config.alert_label} 比例`;

  initHistoryCharts();

  document.getElementById('range-seg').addEventListener('click', (e) => {
    const btn = e.target.closest('button');
    if (!btn) return;
    range = btn.dataset.range;
    for (const b of e.currentTarget.querySelectorAll('button')) b.classList.toggle('active', b === btn);
    document.getElementById('export-btn').href = `/api/export.csv?range=${range}`;
    refreshStats();
  });

  const lightbox = document.getElementById('lightbox');
  document.getElementById('events-body').addEventListener('click', (e) => {
    if (e.target.tagName === 'IMG') {
      lightbox.querySelector('img').src = e.target.src;
      lightbox.style.display = 'flex';
    }
  });
  lightbox.addEventListener('click', () => { lightbox.style.display = 'none'; });

  refreshLive(); refreshStats(); refreshEvents();
  setInterval(refreshLive, 1000);
  setInterval(refreshStats, 10000);
  setInterval(refreshEvents, 5000);
}

main();
