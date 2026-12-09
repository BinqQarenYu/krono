/* ============================================================================
   PURE KRONOS-AI BOT DASHBOARD CLIENT (BOT-08 / #view-forecaster)
   Wired cleanly to /api/kronos-bot/* endpoints with zero alert/confirm calls.
   ============================================================================ */

(function () {
  'use strict';

  const kbState = {
    active: false,
    selectedSymbol: 'BTCUSDT',
    activeTab: 'positions',
    showPaths: true,
    showBracket: true,
    botSnapshot: null,
    symbolSnapshot: null,
    pollTimer: null,
    countdownTimer: null,
    lastChartGeom: null,
  };

  const kbEsc = (val) => (window.KronosUI ? window.KronosUI.escapeHtml(val) : String(val ?? ''));

  function kbNotify(msg, type) {
    if (window.KronosUI) {
      window.KronosUI.notifyUser(msg, type || 'info');
    } else if (typeof window.showStatus === 'function') {
      window.showStatus(type || 'info', msg);
    } else {
      const ov = document.getElementById('kb-chart-overlay');
      if (ov) ov.textContent = msg;
    }
  }

  function fmtNum(val, digits) {
    const n = Number(val);
    if (!Number.isFinite(n)) return '--';
    return n.toLocaleString('en-US', {
      minimumFractionDigits: digits,
      maximumFractionDigits: digits,
    });
  }

  const fmtPriceSmart = (val) => (window.KronosUI ? window.KronosUI.fmtPriceSmart(val) : String(val ?? '--'));

  function fmtCountdown(secTotal) {
    const s = Math.max(0, Math.floor(Number(secTotal) || 0));
    const mm = String(Math.floor(s / 60)).padStart(2, '0');
    const ss = String(s % 60).padStart(2, '0');
    return `${mm}:${ss}`;
  }

  async function kbFetchJson(url, options) {
    const res = await fetch(url, options);
    const data = await res.json().catch(() => ({}));
    if (!res.ok && data && data.error) {
      throw new Error(data.error);
    }
    return data;
  }

  async function refreshKronosBotState(alsoSymbol) {
    try {
      const data = await kbFetchJson('/api/kronos-bot/state');
      const s = (data && data.state) || data;
      if (s && s.bot_state) {
        kbState.botSnapshot = s;
        renderCommandBar(s);
        renderWatchlist(s);
        renderDrawer(s);
      }
      if (alsoSymbol !== false) {
        await loadSymbolDetail(kbState.selectedSymbol);
      }
    } catch (err) {
      kbNotify(`Pure Kronos state sync error: ${err.message || err}`, 'error');
    }
  }

  async function loadSymbolDetail(sym) {
    const targetSym = String(sym || kbState.selectedSymbol || 'BTCUSDT').toUpperCase();
    kbState.selectedSymbol = targetSym;
    try {
      const snap = await kbFetchJson(`/api/kronos-bot/symbol/${encodeURIComponent(targetSym)}`);
      kbState.symbolSnapshot = snap;
      renderHero(snap);
      renderConeChart();
    } catch (err) {
      const ov = document.getElementById('kb-chart-overlay');
      if (ov) ov.textContent = `Unable to load ${targetSym}: ${err.message || err}`;
    }
  }

  function renderCommandBar(s) {
    const pill = document.getElementById('kb-state-pill');
    const modelChip = document.getElementById('kb-model-chip');
    const nextCloseEl = document.getElementById('kb-next-close');
    const eqChip = document.getElementById('kb-equity-chip');
    const modeSel = document.getElementById('kb-model-mode');
    const runBtn = document.getElementById('kb-btn-run-cycle');
    const autoBtn = document.getElementById('kb-btn-autotrade');

    const loaded = s.model_status && s.model_status.any_loaded;
    const stateLabel = String(s.bot_state || 'UNLOADED_FLAT').replace(/_/g, ' ');

    if (pill) {
      pill.className = 'kb-state-pill';
      if (s.bot_state === 'DAILY_HALTED') pill.classList.add('state-err');
      else if (s.auto_trade && loaded) pill.classList.add('state-ok');
      else if (loaded) pill.classList.add('state-idle');
      else pill.classList.add('state-warn');
      pill.innerHTML = `<span class="kb-dot"></span> ${kbEsc(stateLabel)}`;
    }

    if (modelChip) {
      const models = (s.model_status && s.model_status.loaded_models) || [];
      modelChip.textContent = models.length
        ? `Models: ${models.map((m) => m.name.replace('NeoQuasar/', '')).join(' + ')}`
        : 'No Model Loaded (Fail-Closed FLAT)';
    }

    if (nextCloseEl) {
      nextCloseEl.textContent = `Next 1h close: ${fmtCountdown(s.next_candle_close_sec)}`;
    }

    if (eqChip && s.account) {
      const modeTag = s.execution_mode || 'PC_PAPER';
      eqChip.textContent = `${modeTag} · $${fmtNum(s.account.equity_usd, 2)} · Slots ${s.account.open_slots}/${s.account.max_slots}`;
    }

    if (modeSel && s.config && s.config.model_mode) {
      modeSel.value = s.config.model_mode;
    }

    if (runBtn) {
      runBtn.disabled = !loaded || Boolean(s.cycle_running);
    }

    if (autoBtn) {
      autoBtn.textContent = `Auto-Trade: ${s.auto_trade ? 'ON' : 'OFF'}`;
      autoBtn.className = s.auto_trade ? 'kb-btn kb-btn-success' : 'kb-btn';
    }
  }

  function renderWatchlist(s) {
    const body = document.getElementById('kb-watchlist-body');
    if (!body) return;
    const rows = Array.isArray(s.watchlist) ? s.watchlist : [];
    if (!rows.length) {
      body.innerHTML = '<div style="padding:14px;color:#64748b;font-size:12px;">No symbols in watchlist.</div>';
      return;
    }

    body.innerHTML = rows
      .map((row) => {
        const sym = String(row.symbol || '');
        const activeCls = sym === kbState.selectedSymbol ? ' active' : '';
        const dir = String(row.direction || 'FLAT').toUpperCase();
        const badgeCls = dir === 'LONG' ? 'kb-badge-long' : dir === 'SHORT' ? 'kb-badge-short' : 'kb-badge-flat';
        const evPct = (Number(row.ev_net_pct || 0) * 100).toFixed(2);
        const evColor = Number(row.ev_net_pct || 0) > 0 ? '#34d399' : '#94a3b8';
        const qualDot = row.qualified ? '<span style="color:#34d399;font-size:10px;">● QUAL</span>' : `<span style="color:#64748b;font-size:10px;">${kbEsc(row.veto_reason || 'IDLE')}</span>`;

        return `
          <div class="kb-wl-row${activeCls}" onclick="window.selectPureKronosSymbol('${kbEsc(sym)}')">
            <div>
              <div class="kb-mono" style="font-size:12px;font-weight:700;color:#f8fafc;">${kbEsc(sym)} ${row.in_position ? '<span style="color:#38bdf8;font-size:10px;">[POS]</span>' : ''}</div>
              <div>${qualDot}</div>
            </div>
            <div style="text-align:right;">
              <div class="kb-mono" style="font-size:11.5px;color:#cbd5e1;">$${fmtPriceSmart(row.spot_price)}</div>
              <div style="display:flex;align-items:center;justify-content:flex-end;gap:6px;margin-top:2px;">
                <span class="kb-mono" style="font-size:10.5px;color:${evColor};">${Number(row.ev_net_pct || 0) > 0 ? '+' : ''}${evPct}%</span>
                <span class="kb-badge ${badgeCls}" style="padding:1px 6px;font-size:9.5px;">${kbEsc(dir)}</span>
              </div>
            </div>
          </div>
        `;
      })
      .join('');
  }

  function renderHero(snap) {
    const titleEl = document.getElementById('kb-hero-title');
    const provEl = document.getElementById('kb-hero-provenance');
    const verdictEl = document.getElementById('kb-hero-verdict');
    const ticketBtn = document.getElementById('kb-btn-paper-ticket');
    const gatesRow = document.getElementById('kb-gates-row');

    const pdirEl = document.getElementById('kb-val-pdir');
    const ptpEl = document.getElementById('kb-val-ptp');
    const evEl = document.getElementById('kb-val-ev');
    const rrEl = document.getElementById('kb-val-rr');
    const dispEl = document.getElementById('kb-val-disp');
    const ageEl = document.getElementById('kb-val-age');

    const sym = (snap && snap.symbol) || kbState.selectedSymbol;
    const ev = snap && snap.evaluation;
    const lastBar = (snap && snap.last_closed_bar_utc) || 'Awaiting closed bars';

    if (titleEl) titleEl.textContent = `${sym} · Closed 1H: ${lastBar}`;

    if (!ev) {
      if (provEl) provEl.textContent = 'Source: UNLOADED / NO SCAN YET (fail-closed FLAT)';
      if (verdictEl) {
        verdictEl.className = 'kb-badge kb-badge-flat';
        verdictEl.textContent = 'IDLE · AWAITING SCAN';
      }
      if (ticketBtn) {
        ticketBtn.disabled = true;
        ticketBtn.textContent = 'Paper Ticket Blocked (IDLE)';
      }
      [pdirEl, ptpEl, evEl, rrEl, dispEl, ageEl].forEach((el) => {
        if (el) el.textContent = '--';
      });
      if (gatesRow) {
        gatesRow.innerHTML = '<span class="kb-gate-pill">Load Kronos model &amp; run scan cycle to evaluate 6 entry gates</span>';
      }
      return;
    }

    if (provEl) {
      const modelsStr = Array.isArray(ev.model_ids) && ev.model_ids.length ? ev.model_ids.join(' + ') : ev.provenance;
      provEl.textContent = `Source: ${ev.provenance} (${modelsStr}) · Latency ${ev.latency_ms || 0}ms`;
      provEl.style.color = ev.provenance === 'NEURAL' ? '#38bdf8' : '#fbbf24';
    }

    if (verdictEl) {
      const dir = String(ev.direction || 'FLAT').toUpperCase();
      verdictEl.className = `kb-badge ${dir === 'LONG' ? 'kb-badge-long' : dir === 'SHORT' ? 'kb-badge-short' : 'kb-badge-flat'}`;
      verdictEl.textContent = ev.qualified ? `QUALIFIED ${dir}` : `VETOED · ${ev.veto_reason || 'FLAT'}`;
    }

    if (ticketBtn) {
      const canBuy = Boolean(ev.qualified && ev.provenance === 'NEURAL' && !ev.stale);
      ticketBtn.disabled = !canBuy;
      ticketBtn.textContent = canBuy ? `Execute Paper ${ev.direction} Ticket` : `Paper Ticket Blocked (${ev.veto_reason || 'UNQUALIFIED'})`;
    }

    if (pdirEl) pdirEl.textContent = `${(Number(ev.p_dir || 0) * 100).toFixed(1)}% ${ev.direction || ''}`;
    if (ptpEl) ptpEl.textContent = `${(Number(ev.p_tp || 0) * 100).toFixed(0)}% / ${(Number(ev.p_sl || 0) * 100).toFixed(0)}%`;
    if (evEl) {
      const evPct = Number(ev.ev_net_pct || 0) * 100;
      evEl.textContent = `${evPct >= 0 ? '+' : ''}${evPct.toFixed(2)}%`;
      evEl.style.color = evPct > 0 ? '#34d399' : '#f87171';
    }
    if (rrEl) rrEl.textContent = `${Number(ev.rr_ratio || 0).toFixed(2)}R`;
    if (dispEl) dispEl.textContent = `${Number(ev.dispersion_ratio || 0).toFixed(2)}x`;
    if (ageEl) ageEl.textContent = `${ev.age_sec || 0}s / ${ev.ttl_sec || 180}s${ev.stale ? ' (STALE)' : ''}`;

    if (gatesRow) {
      const gates = Array.isArray(ev.gates) ? ev.gates : [];
      gatesRow.innerHTML = gates.length
        ? gates
            .map(
              (g) =>
                `<span class="kb-gate-pill ${g.passed ? 'kb-gate-pass' : 'kb-gate-fail'}" title="${kbEsc(g.detail || '')}">${g.passed ? '✓' : '✕'} ${kbEsc(g.name)}</span>`
            )
            .join('')
        : '<span class="kb-gate-pill">No gate telemetry returned</span>';
    }
  }

  function renderConeChart() {
    const host = document.getElementById('kb-canvas-host');
    const cStatic = document.getElementById('kb-canvas-static');
    const cCross = document.getElementById('kb-canvas-crosshair');
    const overlay = document.getElementById('kb-chart-overlay');
    if (!host || !cStatic || !cCross) return;

    const dpr = Math.min(2, window.devicePixelRatio || 1);
    const w = Math.max(320, host.clientWidth || 720);
    const h = Math.max(240, host.clientHeight || 360);

    cStatic.width = Math.floor(w * dpr);
    cStatic.height = Math.floor(h * dpr);
    cCross.width = Math.floor(w * dpr);
    cCross.height = Math.floor(h * dpr);

    const ctx = cStatic.getContext('2d');
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, w, h);

    const snap = kbState.symbolSnapshot;
    const candles = snap && Array.isArray(snap.candles) ? snap.candles.slice(-72) : [];
    const ev = snap && snap.evaluation;
    const cone = ev && Array.isArray(ev.cone) ? ev.cone : [];

    if (!candles.length) {
      if (overlay) overlay.textContent = 'Awaiting closed Binance 1H candles...';
      return;
    }

    let minP = Infinity;
    let maxP = -Infinity;
    for (const c of candles) {
      if (c.low < minP) minP = c.low;
      if (c.high > maxP) maxP = c.high;
    }
    for (const pt of cone) {
      const p10 = Number(pt.p10);
      const p90 = Number(pt.p90);
      if (Number.isFinite(p10) && p10 < minP) minP = p10;
      if (Number.isFinite(p90) && p90 > maxP) maxP = p90;
    }
    if (kbState.showBracket && ev && ev.qualified) {
      [Number(ev.entry_price), Number(ev.stop_loss), Number(ev.take_profit)].forEach((v) => {
        if (Number.isFinite(v) && v > 0) {
          if (v < minP) minP = v;
          if (v > maxP) maxP = v;
        }
      });
    }

    const padVal = (maxP - minP) * 0.08 || maxP * 0.01;
    minP -= padVal;
    maxP += padVal;

    const pad = { left: 14, right: 70, top: 18, bottom: 24 };
    const plotW = w - pad.left - pad.right;
    const plotH = h - pad.top - pad.bottom;
    const totalCols = candles.length + (cone.length || 12);

    const xOf = (idx) => pad.left + (idx / Math.max(1, totalCols - 1)) * plotW;
    const yOf = (p) => pad.top + ((maxP - p) / Math.max(1e-9, maxP - minP)) * plotH;

    // Gridlines & price labels
    ctx.strokeStyle = 'rgba(51, 65, 85, 0.35)';
    ctx.fillStyle = '#94a3b8';
    ctx.font = '10.5px monospace';
    ctx.lineWidth = 1;
    for (let i = 0; i <= 4; i++) {
      const frac = i / 4;
      const py = pad.top + frac * plotH;
      const pv = maxP - frac * (maxP - minP);
      ctx.beginPath();
      ctx.moveTo(pad.left, py);
      ctx.lineTo(pad.left + plotW, py);
      ctx.stroke();
      ctx.fillText(fmtPriceSmart(pv), pad.left + plotW + 6, py + 3);
    }

    // Divider line between history and neural forecast horizon
    const splitX = xOf(candles.length - 1);
    ctx.save();
    ctx.setLineDash([4, 4]);
    ctx.strokeStyle = 'rgba(56, 189, 248, 0.45)';
    ctx.beginPath();
    ctx.moveTo(splitX, pad.top);
    ctx.lineTo(splitX, pad.top + plotH);
    ctx.stroke();
    ctx.restore();

    // Draw candles
    const barW = Math.max(2, Math.min(8, (plotW / totalCols) * 0.65));
    candles.forEach((c, idx) => {
      const cx = xOf(idx);
      const isUp = c.close >= c.open;
      const col = isUp ? '#34d399' : '#f87171';
      ctx.strokeStyle = col;
      ctx.fillStyle = col;
      ctx.beginPath();
      ctx.moveTo(cx, yOf(c.high));
      ctx.lineTo(cx, yOf(c.low));
      ctx.stroke();
      const topY = yOf(Math.max(c.open, c.close));
      const botY = yOf(Math.min(c.open, c.close));
      ctx.fillRect(cx - barW / 2, topY, barW, Math.max(1.5, botY - topY));
    });

    // Draw sample paths if enabled
    const lastClose = candles[candles.length - 1].close;
    const baseIdx = candles.length - 1;
    if (kbState.showPaths && ev && Array.isArray(ev.sample_close_paths)) {
      ctx.strokeStyle = 'rgba(56, 189, 248, 0.16)';
      ctx.lineWidth = 1;
      ev.sample_close_paths.slice(0, 16).forEach((path) => {
        ctx.beginPath();
        ctx.moveTo(xOf(baseIdx), yOf(lastClose));
        path.forEach((pStr, stepIdx) => {
          const v = Number(pStr);
          if (Number.isFinite(v)) ctx.lineTo(xOf(baseIdx + stepIdx + 1), yOf(v));
        });
        ctx.stroke();
      });
    }

    // Draw p10-p90 and p25-p75 probability cone
    if (cone.length) {
      const pts = [{ idx: baseIdx, p10: lastClose, p25: lastClose, p50: lastClose, p75: lastClose, p90: lastClose }].concat(
        cone.map((c, i) => ({
          idx: baseIdx + i + 1,
          p10: Number(c.p10),
          p25: Number(c.p25),
          p50: Number(c.p50),
          p75: Number(c.p75),
          p90: Number(c.p90),
        }))
      );

      // Outer p10..p90
      ctx.fillStyle = 'rgba(56, 189, 248, 0.12)';
      ctx.beginPath();
      pts.forEach((p, i) => (i === 0 ? ctx.moveTo(xOf(p.idx), yOf(p.p90)) : ctx.lineTo(xOf(p.idx), yOf(p.p90))));
      for (let i = pts.length - 1; i >= 0; i--) ctx.lineTo(xOf(pts[i].idx), yOf(pts[i].p10));
      ctx.closePath();
      ctx.fill();

      // Inner p25..p75
      ctx.fillStyle = 'rgba(56, 189, 248, 0.22)';
      ctx.beginPath();
      pts.forEach((p, i) => (i === 0 ? ctx.moveTo(xOf(p.idx), yOf(p.p75)) : ctx.lineTo(xOf(p.idx), yOf(p.p75))));
      for (let i = pts.length - 1; i >= 0; i--) ctx.lineTo(xOf(pts[i].idx), yOf(pts[i].p25));
      ctx.closePath();
      ctx.fill();

      // Median p50 line
      ctx.strokeStyle = '#38bdf8';
      ctx.lineWidth = 2;
      ctx.beginPath();
      pts.forEach((p, i) => (i === 0 ? ctx.moveTo(xOf(p.idx), yOf(p.p50)) : ctx.lineTo(xOf(p.idx), yOf(p.p50))));
      ctx.stroke();
    }

    // Draw Entry / SL / TP brackets
    if (kbState.showBracket && ev && Number(ev.entry_price) > 0 && ev.direction !== 'FLAT') {
      const lines = [
        { label: 'TP', price: Number(ev.take_profit), color: '#34d399' },
        { label: 'ENTRY', price: Number(ev.entry_price), color: '#38bdf8' },
        { label: 'SL', price: Number(ev.stop_loss), color: '#f87171' },
      ];
      ctx.save();
      ctx.setLineDash([5, 3]);
      ctx.font = '10px monospace';
      lines.forEach((ln) => {
        if (!Number.isFinite(ln.price) || ln.price <= 0) return;
        const ly = yOf(ln.price);
        ctx.strokeStyle = ln.color;
        ctx.beginPath();
        ctx.moveTo(splitX, ly);
        ctx.lineTo(pad.left + plotW, ly);
        ctx.stroke();
        ctx.fillStyle = ln.color;
        ctx.fillText(`${ln.label} ${fmtPriceSmart(ln.price)}`, splitX + 6, ly - 3);
      });
      ctx.restore();
    }

    if (overlay) {
      overlay.textContent = `${snap.symbol} · ${candles.length} closed 1H bars + ${cone.length}h Kronos cone`;
    }

    kbState.lastChartGeom = { pad, plotW, plotH, minP, maxP, totalCols, candles, cone, w, h, dpr };
  }

  function renderDrawer(s) {
    const body = document.getElementById('kb-drawer-body');
    if (!body) return;
    const tab = kbState.activeTab || 'positions';

    if (tab === 'positions') {
      const openPos = Array.isArray(s.active_positions) ? s.active_positions : [];
      const closed = Array.isArray(s.closed_trades) ? s.closed_trades : [];

      const openHtml = openPos.length
        ? `<table class="kb-table"><thead><tr><th>Symbol</th><th>Dir</th><th>Entry</th><th>Mark</th><th>SL / TP</th><th>Notional</th><th>uPnL</th><th>Note</th></tr></thead><tbody>${openPos
            .map(
              (p) =>
                `<tr><td class="kb-mono">${kbEsc(p.symbol)}</td><td>${kbEsc(p.direction)}</td><td class="kb-mono">$${fmtPriceSmart(p.entry_price)}</td><td class="kb-mono">$${fmtPriceSmart(p.last_mark_price)}</td><td class="kb-mono">$${fmtPriceSmart(p.stop_loss)} / $${fmtPriceSmart(p.take_profit)}</td><td class="kb-mono">$${fmtNum(p.notional_usd, 2)}</td><td class="kb-mono" style="color:${Number(p.unrealized_pnl_usd) >= 0 ? '#34d399' : '#f87171'};">$${fmtNum(p.unrealized_pnl_usd, 2)}</td><td>${kbEsc(p.last_alignment_note)}</td></tr>`
            )
            .join('')}</tbody></table>`
        : '<div style="color:#64748b;font-size:12px;margin-bottom:10px;">No active Pure Kronos positions.</div>';

      const closedHtml = closed.length
        ? `<h4 style="margin:12px 0 6px;font-size:11px;color:#94a3b8;">RECENT CLOSED TRADES (${closed.length})</h4><table class="kb-table"><thead><tr><th>Symbol</th><th>Dir</th><th>Entry → Exit</th><th>Reason</th><th>Fees</th><th>Net PnL</th><th>Equity</th></tr></thead><tbody>${closed
            .slice(0, 15)
            .map(
              (t) =>
                `<tr><td class="kb-mono">${kbEsc(t.symbol)}</td><td>${kbEsc(t.direction)}</td><td class="kb-mono">$${fmtPriceSmart(t.entry_price)} → $${fmtPriceSmart(t.exit_price)}</td><td>${kbEsc(t.exit_reason)}</td><td class="kb-mono">$${fmtNum(t.fees_and_funding_usd, 4)}</td><td class="kb-mono" style="color:${Number(t.net_pnl_usd) >= 0 ? '#34d399' : '#f87171'};">$${fmtNum(t.net_pnl_usd, 2)}</td><td class="kb-mono">$${fmtNum(t.equity_after_usd, 2)}</td></tr>`
            )
            .join('')}</tbody></table>`
        : '';

      body.innerHTML = openHtml + closedHtml;
      return;
    }

    if (tab === 'audit') {
      const logs = Array.isArray(s.audit_log) ? s.audit_log : [];
      body.innerHTML = logs.length
        ? `<table class="kb-table"><thead><tr><th>UTC</th><th>Event</th><th>Details</th></tr></thead><tbody>${logs
            .map(
              (l) =>
                `<tr><td class="kb-mono" style="white-space:nowrap;">${kbEsc(l.ts_utc)}</td><td><span class="kb-chip">${kbEsc(l.type)}</span></td><td>${kbEsc(l.message)}</td></tr>`
            )
            .join('')}</tbody></table>`
        : '<div style="color:#64748b;font-size:12px;">No audit events recorded yet.</div>';
      return;
    }

    // Lab tab (Calibration + Replay + Knobs)
    const cal = s.calibration || {};
    const cfg = s.config || {};
    body.innerHTML = `
      <div style="display:flex;flex-wrap:wrap;gap:12px;margin-bottom:12px;">
        <span class="kb-chip kb-mono">Trades: ${kbEsc(cal.trades_count || 0)}</span>
        <span class="kb-chip kb-mono">Win Rate: ${kbEsc(cal.win_rate_pct || '0.00')}%</span>
        <span class="kb-chip kb-mono">Profit Factor: ${kbEsc(cal.profit_factor || '0.00')}</span>
        <span class="kb-chip kb-mono">Net PnL: $${kbEsc(cal.net_pnl_usd || '0.00')}</span>
        <span class="kb-chip kb-mono">Brier Score: ${cal.brier_score != null ? kbEsc(cal.brier_score) : '--'}</span>
      </div>
      <div class="kb-knobs-grid">
        <label class="kb-field">Horizon (1H bars)<input id="kb-knob-horizon" type="number" min="4" max="48" value="${kbEsc(cfg.horizon_bars || 12)}"></label>
        <label class="kb-field">Temperature<input id="kb-knob-temp" type="number" step="0.05" min="0.3" max="1.5" value="${kbEsc(cfg.temperature || 0.85)}"></label>
        <label class="kb-field">Min Consensus<input id="kb-knob-cons" type="number" step="0.02" min="0.5" max="0.95" value="${kbEsc(cfg.min_consensus || '0.68')}"></label>
        <label class="kb-field">Min Net EV (dec)<input id="kb-knob-ev" type="number" step="0.001" min="0.001" max="0.05" value="${kbEsc(cfg.min_net_ev_pct || '0.0050')}"></label>
        <label class="kb-field">Min R:R Ratio<input id="kb-knob-rr" type="number" step="0.1" min="1.0" max="5.0" value="${kbEsc(cfg.min_rr_ratio || '1.60')}"></label>
      </div>
      <div style="display:flex;flex-wrap:wrap;gap:8px;align-items:center;">
        <button type="button" class="kb-btn kb-btn-primary" onclick="window.kbSaveKnobs()">Save Kronos Knobs</button>
        <input id="kb-replay-ts" type="text" class="kb-select kb-mono" style="width:210px;" value="2026-03-01T00:00:00Z" placeholder="YYYY-MM-DDTHH:MM:SSZ">
        <button type="button" class="kb-btn" onclick="window.kbRunReplay()">Run Causal Replay</button>
        <span id="kb-replay-result" class="kb-mono" style="font-size:11px;color:#94a3b8;"></span>
      </div>
    `;
  }

  function setupCrosshair() {
    const cCross = document.getElementById('kb-canvas-crosshair');
    if (!cCross || cCross.dataset.kbWired) return;
    cCross.dataset.kbWired = '1';
    cCross.addEventListener('mousemove', (e) => {
      const g = kbState.lastChartGeom;
      if (!g) return;
      const rect = cCross.getBoundingClientRect();
      const mx = e.clientX - rect.left;
      const my = e.clientY - rect.top;
      const ctx = cCross.getContext('2d');
      ctx.setTransform(g.dpr, 0, 0, g.dpr, 0, 0);
      ctx.clearRect(0, 0, g.w, g.h);
      if (mx < g.pad.left || mx > g.pad.left + g.plotW || my < g.pad.top || my > g.pad.top + g.plotH) return;
      ctx.save();
      ctx.setLineDash([3, 3]);
      ctx.strokeStyle = 'rgba(148, 163, 184, 0.55)';
      ctx.beginPath();
      ctx.moveTo(mx, g.pad.top);
      ctx.lineTo(mx, g.pad.top + g.plotH);
      ctx.moveTo(g.pad.left, my);
      ctx.lineTo(g.pad.left + g.plotW, my);
      ctx.stroke();
      const price = g.maxP - ((my - g.pad.top) / g.plotH) * (g.maxP - g.minP);
      ctx.fillStyle = '#0f172a';
      ctx.fillRect(g.pad.left + g.plotW + 2, my - 9, 64, 18);
      ctx.fillStyle = '#38bdf8';
      ctx.font = '10.5px monospace';
      ctx.fillText(fmtPriceSmart(price), g.pad.left + g.plotW + 6, my + 4);
      ctx.restore();
    });
    cCross.addEventListener('mouseleave', () => {
      const g = kbState.lastChartGeom;
      if (!g) return;
      const ctx = cCross.getContext('2d');
      ctx.setTransform(g.dpr, 0, 0, g.dpr, 0, 0);
      ctx.clearRect(0, 0, g.w, g.h);
    });
  }

  window.enterPureKronosDash = function () {
    kbState.active = true;
    setupCrosshair();
    refreshKronosBotState(true);
    if (!kbState.pollTimer) {
      kbState.pollTimer = setInterval(() => {
        if (kbState.active && !document.hidden) refreshKronosBotState(true);
      }, 15000);
    }
    if (!kbState.countdownTimer) {
      kbState.countdownTimer = setInterval(() => {
        if (kbState.active && kbState.botSnapshot && kbState.botSnapshot.next_candle_close_sec > 0) {
          kbState.botSnapshot.next_candle_close_sec -= 1;
          const el = document.getElementById('kb-next-close');
          if (el) el.textContent = `Next 1h close: ${fmtCountdown(kbState.botSnapshot.next_candle_close_sec)}`;
        }
      }, 1000);
    }
  };

  window.leavePureKronosDash = function () {
    kbState.active = false;
  };

  window.selectPureKronosSymbol = function (sym) {
    loadSymbolDetail(sym);
    if (kbState.botSnapshot) renderWatchlist(kbState.botSnapshot);
  };

  window.kbLoadModel = async function () {
    const modeEl = document.getElementById('kb-model-mode');
    const mode = modeEl ? modeEl.value : 'two_stage';
    kbNotify(`Loading Pure Kronos (${mode}) weights...`, 'info');
    try {
      const res = await kbFetchJson('/api/kronos-bot/load-model', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ model_mode: mode }),
      });
      if (res && res.state) {
        kbState.botSnapshot = res.state;
        renderCommandBar(res.state);
        renderWatchlist(res.state);
        renderDrawer(res.state);
      }
      kbNotify(res.message || 'Models loaded.', 'success');
    } catch (err) {
      kbNotify(`Load failed: ${err.message || err}`, 'error');
    }
  };

  window.kbRunCycle = async function () {
    kbNotify('Running Pure Kronos 9-pair scan cycle...', 'info');
    try {
      const res = await kbFetchJson('/api/kronos-bot/cycle', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({}),
      });
      await refreshKronosBotState(true);
      kbNotify(res.success ? 'Pure Kronos scan cycle completed.' : res.error || 'Cycle failed', res.success ? 'success' : 'error');
    } catch (err) {
      kbNotify(`Scan cycle error: ${err.message || err}`, 'error');
    }
  };

  window.kbStartLivePaper = async function () {
    kbNotify('Starting Pure Kronos Live Paper Bot...', 'info');
    try {
      const res = await kbFetchJson('/api/kronos-bot/control', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ action: 'start_live_paper' }),
      });
      await refreshKronosBotState(true);
      kbNotify(res.success ? 'Live Paper Bot active & scanned.' : res.error || 'Start error', res.success ? 'success' : 'error');
    } catch (err) {
      kbNotify(`Start error: ${err.message || err}`, 'error');
    }
  };

  window.kbToggleAutoTrade = async function () {
    const currentlyOn = Boolean(kbState.botSnapshot && kbState.botSnapshot.auto_trade);
    try {
      const res = await kbFetchJson('/api/kronos-bot/control', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ action: 'auto_trade', enabled: !currentlyOn }),
      });
      if (res && res.state) {
        kbState.botSnapshot = res.state;
        renderCommandBar(res.state);
        renderDrawer(res.state);
      }
      kbNotify(`Hourly Auto-Trade ${!currentlyOn ? 'ENABLED' : 'PAUSED'}.`, 'info');
    } catch (err) {
      kbNotify(`Toggle failed: ${err.message || err}`, 'error');
    }
  };

  window.kbFlattenAll = async function () {
    try {
      const res = await kbFetchJson('/api/kronos-bot/control', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ action: 'flatten' }),
      });
      await refreshKronosBotState(true);
      kbNotify(`Flattened ${res.closed_count || 0} Pure Kronos position(s).`, 'success');
    } catch (err) {
      kbNotify(`Flatten error: ${err.message || err}`, 'error');
    }
  };

  window.kbResetPaper = async function () {
    try {
      const res = await kbFetchJson('/api/kronos-bot/control', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ action: 'reset_paper' }),
      });
      await refreshKronosBotState(true);
      if (res && res.success) kbNotify('Reset Pure Kronos paper account to $200.00.', 'success');
    } catch (err) {
      kbNotify(`Reset error: ${err.message || err}`, 'error');
    }
  };

  window.kbExecutePaperTicket = async function () {
    try {
      const res = await kbFetchJson('/api/kronos-bot/paper-order', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ symbol: kbState.selectedSymbol }),
      });
      await refreshKronosBotState(true);
      kbNotify(res.message || 'Paper ticket executed.', 'success');
    } catch (err) {
      kbNotify(`Order rejected: ${err.message || err}`, 'error');
    }
  };

  window.kbToggleChartOpt = function (opt) {
    if (opt === 'paths') kbState.showPaths = !kbState.showPaths;
    if (opt === 'bracket') kbState.showBracket = !kbState.showBracket;
    const pBtn = document.getElementById('kb-tog-paths');
    const bBtn = document.getElementById('kb-tog-bracket');
    if (pBtn) pBtn.className = kbState.showPaths ? 'kb-btn kb-btn-primary' : 'kb-btn';
    if (bBtn) bBtn.className = kbState.showBracket ? 'kb-btn kb-btn-primary' : 'kb-btn';
    renderConeChart();
  };

  window.kbSwitchTab = function (tab) {
    kbState.activeTab = tab || 'positions';
    document.querySelectorAll('.kb-tab-btn').forEach((btn) => {
      btn.classList.toggle('active', btn.dataset.tab === kbState.activeTab);
    });
    if (kbState.botSnapshot) renderDrawer(kbState.botSnapshot);
  };

  window.kbSaveKnobs = async function () {
    const knobs = {
      model_mode: (document.getElementById('kb-model-mode') || {}).value,
      horizon_bars: Number((document.getElementById('kb-knob-horizon') || {}).value),
      temperature: Number((document.getElementById('kb-knob-temp') || {}).value),
      min_consensus: (document.getElementById('kb-knob-cons') || {}).value,
      min_net_ev_pct: (document.getElementById('kb-knob-ev') || {}).value,
      min_rr_ratio: (document.getElementById('kb-knob-rr') || {}).value,
    };
    try {
      const res = await kbFetchJson('/api/kronos-bot/control', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ action: 'knobs', knobs }),
      });
      if (res && res.state) kbState.botSnapshot = res.state;
      kbNotify('Updated Pure Kronos knobs.', 'success');
    } catch (err) {
      kbNotify(`Knob update failed: ${err.message || err}`, 'error');
    }
  };

  window.kbRunReplay = async function () {
    const ts = ((document.getElementById('kb-replay-ts') || {}).value || '').trim();
    const out = document.getElementById('kb-replay-result');
    if (out) out.textContent = 'Running causal replay...';
    try {
      const res = await kbFetchJson('/api/kronos-bot/replay', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ symbol: kbState.selectedSymbol, start_date: ts }),
      });
      if (out) {
        out.textContent = `Replay @ ${res.decision_timestamp}: ${res.actual_inside_p10_p90_count}/${res.actual_total_bars} bars inside p10..p90`;
      }
      if (res.evaluation && Array.isArray(res.historical_candles)) {
        kbState.symbolSnapshot = {
          symbol: res.symbol,
          last_closed_bar_utc: `${res.decision_timestamp} (REPLAY)`,
          candles: res.historical_candles,
          evaluation: res.evaluation,
        };
        renderHero(kbState.symbolSnapshot);
        renderConeChart();
      }
    } catch (err) {
      if (out) out.textContent = `Replay error: ${err.message || err}`;
    }
  };
})();
