async function fetchAlphaState() {
  const res = await fetch('/api/alpha/state');
  if (!res.ok) return;
  const data = await res.json();
  renderState(data);
}

function drawEloChart(history) {
  const canvas = document.getElementById('elo-canvas');
  if (!canvas) return;
  const ctx = canvas.getContext('2d');
  const w = canvas.width, h = canvas.height;
  ctx.clearRect(0, 0, w, h);

  const pts = (history || []).map((item) => parseFloat(item.elo || '1200'));
  if (pts.length === 0) return;
  const minY = Math.min(...pts) - 15;
  const maxY = Math.max(...pts) + 15;
  const span = Math.max(1, maxY - minY);

  ctx.strokeStyle = '#22d3ee';
  ctx.lineWidth = 2;
  ctx.beginPath();
  pts.forEach((v, i) => {
    const x = pts.length === 1 ? w / 2 : 24 + (i / (pts.length - 1)) * (w - 48);
    const y = h - 22 - ((v - minY) / span) * (h - 44);
    if (i === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
  });
  ctx.stroke();

  ctx.fillStyle = '#fbbf24';
  pts.forEach((v, i) => {
    const x = pts.length === 1 ? w / 2 : 24 + (i / (pts.length - 1)) * (w - 48);
    const y = h - 22 - ((v - minY) / span) * (h - 44);
    ctx.beginPath();
    ctx.arc(x, y, 4, 0, Math.PI * 2);
    ctx.fill();
  });
}

function escHtml(str) {
  return window.KronosUI ? window.KronosUI.escapeHtml(str) : String(str ?? '');
}

function renderState(data) {
  const ns = data.north_star || {};
  if (document.getElementById('ns-raw-ret')) {
    document.getElementById('ns-raw-ret').textContent = `${ns.raw_fleet_net_return_pct ?? '0.00'}%`;
    document.getElementById('ns-alpha-ret').textContent = `${ns.alpha_filtered_net_return_pct ?? '0.00'}%`;
    const deltaVal = parseFloat(ns.alpha_edge_delta_pct || '0');
    const deltaEl = document.getElementById('ns-edge-delta');
    deltaEl.textContent = `${deltaVal >= 0 ? '+' : ''}${deltaVal.toFixed(2)}%`;
    deltaEl.style.color = deltaVal >= 0 ? '#34d399' : '#f87171';
    document.getElementById('ns-pf').textContent = `${ns.alpha_profit_factor ?? '0.00'}x`;
    document.getElementById('ns-dd').textContent = `${ns.alpha_max_drawdown_pct ?? '0.00'}%`;
    const stNum = ns.stage_number || 1;
    document.getElementById('stage-1-pill').className = `pill ${stNum >= 1 ? 'pill-green' : ''}`;
    document.getElementById('stage-2-pill').className = `pill ${stNum >= 2 ? 'pill-green' : ''}`;
    document.getElementById('stage-3-pill').className = `pill ${stNum >= 3 ? 'pill-gold' : ''}`;
  }

  const champ = data.active_champion || {};
  document.getElementById('hdr-gen').textContent = champ.generation_id || 'ALPHA_Gen_1';
  document.getElementById('hdr-elo').textContent = `ELO ${champ.elo_rating || '1200.00'}`;
  const dwEl = document.getElementById('hdr-darwin');
  if (dwEl && data.darwin_alignment) {
    const da = data.darwin_alignment;
    dwEl.textContent = `Darwin ${da.execution_ring_count}/12 · ${da.enforcement_mode}`;
  }
  const stEl = document.getElementById('hdr-status');
  stEl.textContent = data.training_paused ? 'TRAINING PAUSED' : 'TRAINING ACTIVE';
  stEl.className = `pill ${data.training_paused ? 'pill-red' : 'pill-green'}`;
  document.getElementById('btn-pause').textContent = data.training_paused ? 'Resume Training' : 'Pause Training';

  document.getElementById('q1-champ').textContent = champ.generation_id || '—';
  document.getElementById('q1-elo-val').textContent = champ.elo_rating || '1200.00';
  document.getElementById('q1-peak-elo').textContent = data.peak_elo || '1200.00';
  document.getElementById('q1-sortino').textContent = champ.oos_sortino || '0';
  document.getElementById('q1-exp-delta').textContent = `Δ Expectancy: ${(parseFloat(data.expectancy_delta_pct || '0') * 100).toFixed(2)}%`;
  drawEloChart(data.elo_history);

  const nm = data.neural_mastery || {};
  const ent = parseFloat(nm.policy_entropy || '1');
  const rmse = parseFloat(nm.value_calibration_rmse || '0');
  const par = parseFloat(nm.live_paper_parity_pct || '100');
  document.getElementById('q2-entropy').textContent = ent.toFixed(4);
  document.getElementById('bar-entropy').style.width = `${Math.min(100, Math.max(0, ent * 100))}%`;
  document.getElementById('q2-rmse').textContent = rmse.toFixed(4);
  document.getElementById('bar-rmse').style.width = `${Math.min(100, Math.max(5, rmse * 1000))}%`;
  document.getElementById('q2-parity').textContent = `${par.toFixed(2)}%`;
  document.getElementById('q2-parity-badge').textContent = nm.parity_drift_flagged ? `DRIFT ALERT (${par.toFixed(1)}%)` : `Parity: ${par.toFixed(2)}%`;
  document.getElementById('bar-parity').style.width = `${Math.min(100, Math.max(0, par))}%`;

  const prov = nm.provenance || {};
  const cnts = prov.counts || {};
  document.getElementById('prov-live').textContent = cnts.LIVE ?? 0;
  document.getElementById('prov-paper').textContent = cnts.REALISTIC_PAPER ?? 0;
  document.getElementById('prov-ghost').textContent = cnts.GHOST_BLOCKED ?? 0;
  document.getElementById('prov-legacy').textContent = prov.quarantined_legacy_count ?? 0;
  document.getElementById('prov-clusters').textContent = prov.episode_cluster_count ?? 0;

  const botsEl = document.getElementById('prov-fleet-bots');
  if (botsEl && Array.isArray(nm.fleet_bots)) {
    botsEl.innerHTML = nm.fleet_bots
      .map((b) => `<span style="padding:2px 7px;border-radius:4px;background:#0d1320;border:1px solid #243049;color:#cbd5e1;">${escHtml(b.bot_label || b.bot_id)}: <strong style="color:#38bdf8;">${b.live_trades ?? 0}L</strong> / <strong style="color:#34d399;">${b.paper_trades ?? 0}P</strong></span>`)
      .join('');
  }

  const feed = document.getElementById('msg-feed');
  const msgs = data.messages || [];
  if (msgs.length === 0) {
    feed.innerHTML = '<div class="msg-empty">No milestones emitted yet. Ask ALPHA below.</div>';
  } else {
    feed.innerHTML = msgs.slice().reverse().map((m) => `
      <div class="msg-item ${escHtml(m.severity)}">
        <div class="msg-meta"><span>${escHtml(m.category)} &middot; ${escHtml(m.provider_used)} (${escHtml(m.model_used)})</span><span>${escHtml((m.timestamp_utc || '').slice(11, 19))}Z</span></div>
        <strong>${escHtml(m.title)}</strong>
        <p>${escHtml(m.body)}</p>
      </div>
    `).join('');
  }

  const ph = data.provider_health || {};
  const gem = ph.gemini || {};
  const oll = ph.ollama || {};
  document.getElementById('prov-gem-model').textContent = gem.model || 'gemini-3.8-flash';
  document.getElementById('prov-gem-status').textContent = gem.status || '—';
  document.getElementById('prov-gem-quota').textContent = `${gem.rpm_used ?? 0}/${gem.rpm_limit ?? 10} | ${gem.rpd_used ?? 0}/${gem.rpd_limit ?? 200}`;
  document.getElementById('prov-gem-429').textContent = gem.http_429_count ?? 0;
  document.getElementById('prov-oll-model').textContent = oll.model || 'qwen3:4b';
  document.getElementById('prov-oll-status').textContent = oll.status || '—';
  document.getElementById('prov-oll-lat').textContent = `${oll.last_latency_ms ?? 0} ms`;
  document.getElementById('prov-oll-failovers').textContent = oll.failovers_handled ?? 0;
}

async function postControl(url, body) {
  const res = await fetch(url, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body || {}),
  });
  const data = await res.json();
  document.getElementById('ctrl-toast').textContent = res.ok ? `Action applied: ${JSON.stringify(data).slice(0, 110)}` : `Error: ${data.error}`;
  await fetchAlphaState();
}

document.getElementById('ask-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  const input = document.getElementById('ask-input');
  const btn = document.getElementById('ask-submit');
  const statusEl = document.getElementById('ask-status');
  const provEl = document.getElementById('ask-provider');
  const q = input.value.trim();
  if (!q) return;
  input.value = '';
  btn.disabled = true;
  statusEl.textContent = `ALPHA is reasoning (${provEl.value === 'GEMINI_VIP' ? 'Gemini VIP -> Ollama failover' : 'Local Ollama qwen3:4b'})...`;
  try {
    const res = await fetch('/api/alpha/ask', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ question: q, provider: provEl.value }),
    });
    const data = await res.json();
    if (!res.ok) {
      statusEl.textContent = `Ask error: ${data.error || res.status}`;
    } else {
      const m = data.message || {};
      statusEl.textContent = `Answered via ${m.provider_used || 'AI'} (${m.model_used || ''})`;
    }
  } catch (err) {
    statusEl.textContent = `Network error: ${err.message}`;
  } finally {
    btn.disabled = false;
    await fetchAlphaState();
  }
});

document.getElementById('btn-train').addEventListener('click', () => postControl('/api/alpha/control/train', {}));
document.getElementById('btn-pause').addEventListener('click', () => postControl('/api/alpha/control/pause', {}));
document.getElementById('btn-quarantine').addEventListener('click', () => postControl('/api/alpha/control/quarantine', {}));
document.getElementById('btn-rollback').addEventListener('click', () => postControl('/api/alpha/control/rollback', {}));

fetchAlphaState();
if (window.KronosUI && window.KronosUI.registerPollTask) {
  window.KronosUI.registerPollTask('alpha-brain-state', fetchAlphaState, 10000, { viewElId: 'view-alpha' });
} else {
  setInterval(() => { if (!document.hidden) fetchAlphaState(); }, 10000);
}
