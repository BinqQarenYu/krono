function esc(s) {
  return String(s ?? '')
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
}

function drawRegimeGrid(slots, thresholds) {
  const canvas = document.getElementById('regime-canvas');
  if (!canvas) return;
  const ctx = canvas.getContext('2d');
  const w = canvas.width, h = canvas.height;
  const pad = 28;
  ctx.clearRect(0, 0, w, h);

  const tx = parseFloat(thresholds?.tau_x || '0.35');
  const ty = parseFloat(thresholds?.tau_y || '0.55');
  const mapX = (x) => pad + ((x + 1) / 2) * (w - 2 * pad);
  const mapY = (y) => (h - pad) - y * (h - 2 * pad);

  // Shade 4 regime cells
  const yCut = mapY(ty);
  const xNeg = mapX(-tx), xPos = mapX(tx);
  // Cell C (top center: low |x|, high y)
  ctx.fillStyle = 'rgba(248, 113, 113, 0.12)';
  ctx.fillRect(xNeg, pad, xPos - xNeg, yCut - pad);
  // Cell D (top left & right: high |x|, high y)
  ctx.fillStyle = 'rgba(251, 191, 36, 0.10)';
  ctx.fillRect(pad, pad, xNeg - pad, yCut - pad);
  ctx.fillRect(xPos, pad, (w - pad) - xPos, yCut - pad);
  // Cell B (bottom center: low |x|, low y)
  ctx.fillStyle = 'rgba(34, 211, 238, 0.10)';
  ctx.fillRect(xNeg, yCut, xPos - xNeg, (h - pad) - yCut);
  // Cell A (bottom left & right: high |x|, low y)
  ctx.fillStyle = 'rgba(52, 211, 153, 0.10)';
  ctx.fillRect(pad, yCut, xNeg - pad, (h - pad) - yCut);
  ctx.fillRect(xPos, yCut, (w - pad) - xPos, (h - pad) - yCut);

  // Threshold lines
  ctx.strokeStyle = 'rgba(139, 155, 184, 0.45)';
  ctx.setLineDash([4, 4]);
  ctx.beginPath();
  ctx.moveTo(pad, yCut); ctx.lineTo(w - pad, yCut);
  ctx.moveTo(xNeg, pad); ctx.lineTo(xNeg, h - pad);
  ctx.moveTo(xPos, pad); ctx.lineTo(xPos, h - pad);
  ctx.moveTo(mapX(0), pad); ctx.lineTo(mapX(0), h - pad);
  ctx.stroke();
  ctx.setLineDash([]);

  // Cell labels
  ctx.fillStyle = '#8b9bb8';
  ctx.font = '10px monospace';
  ctx.fillText('CELL C (TOXIC CHOP)', xNeg + 16, pad + 14);
  ctx.fillText('CELL B (RANGE)', xNeg + 26, h - pad - 8);
  ctx.fillText('CELL A (TREND -)', pad + 6, h - pad - 8);
  ctx.fillText('CELL A (TREND +)', xPos + 8, h - pad - 8);
  ctx.fillText('CELL D (IMPULSE)', xPos + 8, pad + 14);

  const colorMap = {
    CELL_A_TREND: '#34d399',
    CELL_B_RANGE: '#22d3ee',
    CELL_D_VOL_IMPULSE: '#fbbf24',
    CELL_C_TOXIC_CHOP: '#f87171',
  };

  (slots || []).forEach((s) => {
    const px = mapX(Math.max(-1, Math.min(1, parseFloat(s.x_t || '0'))));
    const py = mapY(Math.max(0, Math.min(1, parseFloat(s.y_t || '1'))));
    const col = colorMap[s.cell_micro] || '#8b9bb8';
    ctx.beginPath();
    ctx.arc(px, py, s.stage === 'EXECUTION_RING' ? 5 : 3.5, 0, Math.PI * 2);
    ctx.fillStyle = col;
    ctx.fill();
    if (s.stage === 'EXECUTION_RING') {
      ctx.strokeStyle = '#fbbf24';
      ctx.lineWidth = 1.6;
      ctx.stroke();
      ctx.fillStyle = '#e6edf7';
      ctx.font = '9px monospace';
      ctx.fillText(s.symbol.replace('USDT', ''), px + 6, py + 3);
    }
  });
}

function renderDarwin(data) {
  const wsEl = document.getElementById('dw-ws-pill');
  wsEl.textContent = data.ws_connected ? 'WS: !ticker@arr LIVE (0 REST)' : 'WS: RECONNECTING';
  wsEl.className = `pill ${data.ws_connected ? 'pill-green' : 'pill-red'}`;

  const modeEl = document.getElementById('dw-mode-pill');
  modeEl.textContent = `MODE: ${data.enforcement_mode}${data.enforcement_active ? ' (ACTIVE)' : ' (WARMING)'}`;
  modeEl.className = `pill ${data.enforcement_mode === 'ENFORCE' ? 'pill-green' : 'pill-amber'}`;
  document.getElementById('btn-toggle-mode').textContent =
    data.enforcement_mode === 'ENFORCE' ? 'Switch to ADVISORY Mode' : 'Switch to ENFORCE Mode';

  const tide = (parseFloat(data.btc_tide_1m_pct || '0') * 100).toFixed(3);
  document.getElementById('dw-btc-pill').textContent = `BTC 1m Tide: ${tide}%`;
  document.getElementById('dw-frames-tag').textContent = `WS Frames: ${data.frames_received ?? 0}`;

  const f = data.funnel || {};
  const cc = f.cell_counts || {};
  const sc = f.stage_counts || {};
  document.getElementById('f-obs').textContent = `${f.active_arena_count ?? 0} / ${f.observation_pool_cap ?? 50}`;
  document.getElementById('f-ring').textContent = `${f.execution_ring_count ?? 0} / ${f.execution_ring_cap ?? 12}`;
  document.getElementById('f-ca').textContent = cc.CELL_A_TREND ?? 0;
  document.getElementById('f-cb').textContent = cc.CELL_B_RANGE ?? 0;
  document.getElementById('f-cd').textContent = cc.CELL_D_VOL_IMPULSE ?? 0;
  document.getElementById('f-cc').textContent = cc.CELL_C_TOXIC_CHOP ?? 0;
  document.getElementById('f-bench').textContent = sc.COOLDOWN_BENCH ?? 0;

  drawRegimeGrid(data.slots, data.regime_thresholds);

  const bm = data.bot_routing || {};
  document.getElementById('bot-matrix').innerHTML = Object.entries(bm).map(([bot, info]) => `
    <div class="bot-row ${info.isolated ? 'isolated' : ''}">
      <div>
        <strong>${esc(bot)}</strong>
        <div style="color:#8b9bb8;font-size:0.68rem;">Plane: ${esc(info.plane)} &middot; Habitat: ${esc((info.cells || []).join(', ') || 'AIR-GAPPED')}</div>
      </div>
      <div class="bot-cands">${info.isolated ? 'LIVE AWS ONLY' : esc((info.candidates || []).join(', ') || 'Warming / Awaiting Cell')}</div>
    </div>
  `).join('');

  const tbody = document.getElementById('slots-tbody');
  const slots = data.slots || [];
  if (!slots.length) {
    tbody.innerHTML = '<tr><td colspan="10" class="muted-cell">Awaiting live Binance !ticker@arr frames...</td></tr>';
  } else {
    tbody.innerHTML = slots.slice(0, 30).map((s) => `
      <tr>
        <td><strong>${esc(s.symbol)}</strong></td>
        <td>${esc(s.stage)}</td>
        <td>${esc(s.cell_micro.replace('CELL_', ''))}</td>
        <td>${esc(s.x_t)}</td>
        <td>${esc(s.y_t)}</td>
        <td>${(parseFloat(s.ev_net_pct || '0') * 100).toFixed(2)}%</td>
        <td>${esc(s.r_drag)}</td>
        <td>${esc(s.opportunity_score)}</td>
        <td>${esc(s.warmup_micro)}</td>
        <td>${esc((s.assigned_bots || []).join(',')) || '—'}</td>
      </tr>
    `).join('');
  }

  const sg = data.stream_guard || {};
  document.getElementById('dw-sg-zone').textContent = `ZONE: ${sg.zone || 'GREEN'}`;
  document.getElementById('sg-weight').textContent = `${sg.used_weight_1m ?? 0} / ${sg.weight_cap_1m ?? 2400}`;
  document.getElementById('sg-streams').textContent = `${sg.active_streams_count ?? 1} / ${sg.max_ws_streams ?? 1024}`;
  document.getElementById('sg-rdrag').textContent = `<= ${data.regime_thresholds?.max_r_drag || '0.30'}`;

  const champs = data.champions || {};
  document.getElementById('champ-list').innerHTML = Object.entries(champs).map(([k, v]) => `
    <div class="champ-item">
      <strong>${esc(k)}</strong>
      <div style="color:#8b9bb8;">${esc(v.genome_id)} &middot; Kelly ${esc(v.kelly_fraction)} &middot; Promos ${esc(v.promotions)}</div>
    </div>
  `).join('');
}

async function fetchDarwin() {
  const res = await fetch('/api/darwin/state');
  if (res.ok) renderDarwin(await res.json());
}

document.getElementById('btn-toggle-mode').addEventListener('click', async () => {
  const res = await fetch('/api/darwin/control/mode', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' });
  const d = await res.json();
  document.getElementById('dw-toast').textContent = res.ok ? `Mode updated -> ${d.enforcement_mode} (Active: ${d.enforcement_active})` : `Error: ${d.error}`;
  await fetchDarwin();
});

document.getElementById('btn-advance-bar').addEventListener('click', async () => {
  const res = await fetch('/api/darwin/control/advance', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' });
  const d = await res.json();
  document.getElementById('dw-toast').textContent = res.ok ? `Bar advanced: ${(d.swaps || []).length} swap(s), ${(d.ws_frames || []).length} WS frame(s).` : `Error: ${d.error}`;
  await fetchDarwin();
});

fetchDarwin();
if (window.KronosUI && window.KronosUI.registerPollTask) {
  window.KronosUI.registerPollTask('darwin-arena-state', fetchDarwin, 5000, { viewElId: 'view-darwin' });
} else {
  setInterval(() => { if (!document.hidden) fetchDarwin(); }, 5000);
}
