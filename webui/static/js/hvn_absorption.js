(function () {
    'use strict';

    let hvnPollTimer = null;
    let hvnContraActive = false;
    let hvnRealityScope = 'CONTRA_OFF'; // Strictly isolated: 'CONTRA_OFF' | 'CONTRA_ON' (never merged)
    let lastBrokerSnapshot = null;

    window.setHvnRealityScope = function (scope) {
        hvnRealityScope = scope === 'CONTRA_OFF' ? 'CONTRA_OFF' : 'CONTRA_ON';
        if (lastBrokerSnapshot) {
            renderPaperRealityAssessment(lastBrokerSnapshot);
        }
    };

    function renderHvnContraButton(active) {
        hvnContraActive = Boolean(active);
        const btn = document.getElementById('hvn-contra-btn');
        const txt = document.getElementById('hvn-contra-btn-text');
        if (btn) {
            btn.classList.toggle('active', hvnContraActive);
            btn.setAttribute('aria-pressed', hvnContraActive ? 'true' : 'false');
        }
        if (txt) {
            txt.textContent = hvnContraActive ? 'CONTRA: ON' : 'CONTRA: OFF';
        }
    }

    function esc(str) {
        return String(str ?? '')
            .replace(/&/g, '&amp;')
            .replace(/</g, '&lt;')
            .replace(/>/g, '&gt;');
    }

    function fmtTime(tsMs) {
        if (!tsMs) return '--:--:--';
        return new Date(Number(tsMs)).toISOString().slice(11, 19);
    }

    function setBar(barId, labelId, pct) {
        const val = Math.max(0, Math.min(100, Number(pct || 0)));
        const bar = document.getElementById(barId);
        const lbl = document.getElementById(labelId);
        if (bar) bar.style.width = `${val.toFixed(1)}%`;
        if (lbl) lbl.textContent = `${val.toFixed(0)}%`;
    }

    function renderStateBadge(state, enabled) {
        const badge = document.getElementById('hvn-state-badge');
        const toggleBtn = document.getElementById('hvn-toggle-btn');
        if (badge) {
            badge.textContent = state || 'SCANNING';
            if (!enabled || state === 'DISABLED') {
                badge.className = 'badge-regime regime-chop';
            } else if (state === 'ABSORPTION_DETECTED' || state === 'IN_POSITION') {
                badge.className = 'badge-regime regime-bull';
            } else if (state && state.startsWith('PAUSED')) {
                badge.className = 'badge-regime regime-bear';
            } else {
                badge.className = 'badge-regime regime-chop';
            }
        }
        if (toggleBtn) {
            toggleBtn.textContent = enabled ? 'Disable Engine' : 'Enable Engine';
            toggleBtn.className = enabled ? 'btn-secondary btn-sm' : 'btn-primary btn-sm';
        }
    }

    function renderLadder(telemetry, paper) {
        const container = document.getElementById('hvn-ladder-strip');
        if (!container) return;
        const ladder = telemetry.ladder || {};
        const wall = ladder.active_dom_wall;
        const rows = [];
        const isTriLens = Boolean(paper && paper.tri_lens_mode);
        const smc = (paper && paper.smc_rebel) || null;
        const openPositions = (paper && paper.broker && Array.isArray(paper.broker.open_positions)) ? paper.broker.open_positions : [];
        const focusPos = openPositions.find((p) => p.symbol === telemetry.symbol);

        if (isTriLens && smc) {
            if (wall && wall.side === 'ASK') {
                rows.push(`<div class="hvn-ladder-row is-res"><span>NANO ASK WALL (${wall.wall_multiplier}x${wall.is_spoofed ? ' · SPOOF' : ''})</span><span>$${esc(wall.price)} · Score ${wall.dom_score}</span></div>`);
            }
            rows.push(`<div class="hvn-ladder-row is-res"><span>72H VAH / TRAP CEILING</span><span>VAH $${esc(smc.vah_72h)} · Trap $${esc(smc.trap_level || smc.vah_72h)}</span></div>`);
            rows.push(`<div class="hvn-ladder-row is-mid"><span>LAST / 72H POC (${esc(telemetry.symbol)} · ${esc(smc.regime)})</span><span>$${esc(smc.last_price || telemetry.last_price || '0')} · POC $${esc(smc.poc_72h)}</span></div>`);
            rows.push(`<div class="hvn-ladder-row is-sup"><span>72H VAL / SWEEP FLOOR</span><span>VAL $${esc(smc.val_72h)} · Sweep $${esc(smc.sweep_level || smc.val_72h)}</span></div>`);
            if (wall && wall.side === 'BID') {
                rows.push(`<div class="hvn-ladder-row is-sup"><span>NANO BID WALL (${wall.wall_multiplier}x${wall.is_spoofed ? ' · SPOOF' : ''})</span><span>$${esc(wall.price)} · Score ${wall.dom_score}</span></div>`);
            }
            if (focusPos) {
                rows.push(`<div class="hvn-ladder-row is-mid"><span>OPEN ${esc(focusPos.direction)} (${esc(focusPos.setup_tag || 'SMC')})</span><span>Entry $${esc(focusPos.entry_price)} | SL $${esc(focusPos.stop_loss)} | TP $${esc(focusPos.take_profit)}</span></div>`);
            } else {
                rows.push(`<div class="hvn-ladder-row is-mid"><span>TRI-LENS STATUS</span><span>FLAT — 15s Micro-Scalps Disabled (Zero Noise Churn)</span></div>`);
            }
            container.innerHTML = rows.join('');
            return;
        }

        const res = ladder.nearest_resistance_hvn;
        const sup = ladder.nearest_support_hvn;
        const sig = ladder.last_signal;
        if (wall && wall.side === 'ASK') {
            rows.push(`<div class="hvn-ladder-row is-res"><span>ASK WALL (${wall.wall_multiplier}x)</span><span>$${esc(wall.price)} · Score ${wall.dom_score}</span></div>`);
        }
        if (res) {
            rows.push(`<div class="hvn-ladder-row is-res"><span>HVN RESISTANCE (Z=${res.z_score})</span><span>$${esc(res.price_low)} – $${esc(res.price_high)}</span></div>`);
        }
        rows.push(`<div class="hvn-ladder-row is-mid"><span>LAST / MID (${esc(telemetry.symbol)})</span><span>$${esc(telemetry.last_price || '0')}</span></div>`);
        if (sup) {
            rows.push(`<div class="hvn-ladder-row is-sup"><span>HVN SUPPORT (Z=${sup.z_score})</span><span>$${esc(sup.price_low)} – $${esc(sup.price_high)}</span></div>`);
        }
        if (wall && wall.side === 'BID') {
            rows.push(`<div class="hvn-ladder-row is-sup"><span>BID WALL (${wall.wall_multiplier}x)</span><span>$${esc(wall.price)} · Score ${wall.dom_score}</span></div>`);
        }
        if (sig) {
            rows.push(`<div class="hvn-ladder-row is-mid"><span>ACTIVE ${esc(sig.direction)} PLAN</span><span>Entry $${esc(sig.entry_price)} | SL $${esc(sig.stop_loss)} | TP $${esc(sig.take_profit)} (${esc(sig.reward_risk_ratio)}R)</span></div>`);
        }

        container.innerHTML = rows.join('');
    }

    function renderAuditLog(entries) {
        const el = document.getElementById('hvn-audit-feed');
        if (!el) return;
        if (!Array.isArray(entries) || !entries.length) {
            el.innerHTML = '<div class="hvn-audit-row"><span class="hvn-audit-tag tag-info">INFO</span><span>Awaiting live order-book &amp; trade-tape ticks...</span></div>';
            return;
        }
        el.innerHTML = entries.map((e) => {
            const tagCls = `tag-${String(e.outcome || 'info').toLowerCase()}`;
            return `<div class="hvn-audit-row"><span class="hvn-audit-tag ${tagCls}">${esc(e.outcome)}</span><span><strong>${fmtTime(e.timestamp_ms)}</strong> · ${esc(e.message)}</span></div>`;
        }).join('');
    }

    function renderConfig(cfg) {
        if (!cfg) return;
        const bind = (id, val, lblId, suffix) => {
            const el = document.getElementById(id);
            if (el && document.activeElement !== el) el.value = String(val);
            if (lblId) {
                const lbl = document.getElementById(lblId);
                if (lbl) lbl.textContent = `${val}${suffix || ''}`;
            }
        };
        bind('hvn-cfg-mode', cfg.mode);
        bind('hvn-cfg-preset', cfg.preset);
        bind('hvn-cfg-symbol', cfg.symbol);
        bind('hvn-cfg-zscore', cfg.hvn_z_score, 'hvn-lbl-zscore', '');
        bind('hvn-cfg-dom-mult', cfg.dom_wall_multiplier, 'hvn-lbl-dom-mult', 'x');
        bind('hvn-cfg-absorp', cfg.absorption_efficiency_min, 'hvn-lbl-absorp', '');
        bind('hvn-cfg-rr', cfg.min_rr_ratio, 'hvn-lbl-rr', 'R');
        bind('hvn-cfg-target-rr', cfg.target_rr_ratio || '1.4', 'hvn-lbl-target-rr', 'R');
        bind('hvn-cfg-atr-buf', cfg.atr_buffer_factor || '0.75', 'hvn-lbl-atr-buf', 'x');
        bind('hvn-cfg-risk', (Number(cfg.max_risk_per_trade_pct) * 100).toFixed(2), 'hvn-lbl-risk', '%');
        renderHvnContraButton(Boolean(cfg.contra_mode));
    }

    function renderPaperStatus(paper) {
        if (!paper) return;
        const wsEl = document.getElementById('hvn-paper-ws-status');
        const eqEl = document.getElementById('hvn-paper-equity');
        const frEl = document.getElementById('hvn-paper-friction');
        const pfEl = document.getElementById('hvn-paper-perf');
        const posEl = document.getElementById('hvn-paper-pos');
        const metaEl = document.getElementById('hvn-paper-stream-meta');

        if (wsEl) {
            const mtCount = paper.miniticker_updates || 0;
            wsEl.textContent = paper.connected
                ? `LIVE WS (${paper.ticks_received} ticks / ${paper.depth_updates} L2 / ${mtCount} basket)`
                : paper.running
                ? 'CONNECTING...'
                : 'OFFLINE (PC STANDBY)';
            wsEl.className = `sub-metric-val ${paper.connected ? 'text-pos' : ''}`;
        }
        if (metaEl) {
            const feeLbl = (paper.broker && paper.broker.fee_mode) || 'MAKER_EDGE';
            metaEl.textContent = `Binance Public WS (${paper.stream_depth}) · Fee: ${feeLbl} · Capture: ${paper.record_capture ? `${paper.capture_lines || 0} lines` : 'OFF (Zero Disk Bloat)'}`;
        }
        const b = paper.broker || {};
        if (eqEl) {
            const uPnl = Number(b.unrealized_pnl_usd || 0);
            const uTxt = uPnl !== 0 ? ` · uPnL $${b.unrealized_pnl_usd}` : '';
            eqEl.textContent = `$${b.equity_usd || '1000.00'} ($${b.realized_net_pnl_usd || '0.00'}${uTxt})`;
            eqEl.className = `sub-metric-val ${Number(b.realized_net_pnl_usd || 0) >= 0 ? 'text-pos' : 'text-neg'}`;
        }
        if (frEl) {
            frEl.textContent = `$${b.total_fees_usd || '0.0000'} / $${b.total_slippage_usd || '0.0000'}`;
        }
        if (pfEl) {
            pfEl.textContent = `${b.win_rate_pct || 0}% · ${b.profit_factor || 0}x (${b.trades_count || 0} trades)`;
        }
        if (posEl) {
            const openList = Array.isArray(b.open_positions) ? b.open_positions : (b.open_position ? [b.open_position] : []);
            const ce = b.cluster_exposure || {};
            if (openList.length > 0) {
                posEl.textContent = openList.map((p) => `${p.symbol} ${p.direction} @ $${p.entry_price} ($${p.unrealized_pnl_usd})`).join(' | ');
                const sumU = openList.reduce((acc, p) => acc + Number(p.unrealized_pnl_usd || 0), 0);
                posEl.className = `sub-metric-val ${sumU >= 0 ? 'text-pos' : 'text-neg'}`;
            } else if (b.pending_order) {
                posEl.textContent = `PENDING BBO (${b.pending_orders_count || 1} · ${b.latency_ms}ms)`;
            } else {
                posEl.textContent = `FLAT (Crypto ${ce.CRYPTO || 0}/1 · Metals ${ce.METALS || 0}/1)`;
                posEl.className = 'sub-metric-val';
            }
        }
        lastBrokerSnapshot = b;
        renderSmcRebelStatus(paper.smc_rebel, paper.nanoscope_status, paper.api_backoff);
        renderBasketRadar(paper.basket_radar, paper.shadow_watchlist);
        renderPaperRealityAssessment(b);
    }

    function renderSmcRebelStatus(smc, nano, backoff) {
        if (!smc) return;
        const badge = document.getElementById('hvn-smc-regime-badge');
        const cbEl = document.getElementById('hvn-smc-cb-status');
        const emaEl = document.getElementById('hvn-smc-ema800');
        const vaEl = document.getElementById('hvn-smc-va');
        const indEl = document.getElementById('hvn-smc-ind');
        const atrEl = document.getElementById('hvn-smc-atr');
        const nanoEl = document.getElementById('hvn-nano-status');
        const distEl = document.getElementById('hvn-smc-trigger-dist');
        const apiEl = document.getElementById('hvn-api-backoff-badge');

        if (badge) {
            badge.textContent = smc.regime || 'WARMING_UP';
            if (smc.regime === 'BULL_REBEL') {
                badge.className = 'badge-regime regime-bull';
            } else if (smc.regime === 'BEAR_SHORT') {
                badge.className = 'badge-regime regime-bear';
            } else {
                badge.className = 'badge-regime regime-chop';
            }
        }
        if (apiEl) {
            if (backoff && backoff.active) {
                apiEl.textContent = `API BACKOFF (${backoff.remaining_sec}s)`;
                apiEl.className = 'badge-regime regime-bear';
            } else {
                apiEl.textContent = 'API: OK (SHARED CACHE)';
                apiEl.className = 'badge-regime regime-bull';
            }
        }
        if (cbEl) {
            cbEl.textContent = smc.circuit_breaker_tripped
                ? `BREAKER TRIPPED: ${smc.circuit_breaker_reason}`
                : 'Circuit Breakers: ARMED (-2.5% Daily / -6.0% Max DD)';
            cbEl.style.color = smc.circuit_breaker_tripped ? '#fca5a5' : 'var(--text-secondary)';
        }
        if (emaEl) {
            const dirPerm = smc.regime === 'BULL_REBEL' ? 'LONGS ONLY' : smc.regime === 'BEAR_SHORT' ? 'SHORTS ONLY' : 'CASH';
            emaEl.textContent = `$${smc.ema800 || '0'} (${smc.ema800_slope || 'FLAT'} · ${dirPerm})`;
        }
        if (vaEl) vaEl.textContent = `POC $${smc.poc_72h || '0'} · VAH $${smc.vah_72h || '0'} · VAL $${smc.val_72h || '0'}`;
        if (indEl) indEl.textContent = `ADX ${smc.adx14 ?? 0} · RSI ${smc.rsi14 ?? 50}`;
        if (atrEl) atrEl.textContent = `$${smc.atr14 || '0'} (${smc.bars_loaded || 0} bars)`;
        if (nanoEl && nano) {
            nanoEl.textContent = `${nano.status_label} (DOM ${nano.dom_score ?? 0})`;
            nanoEl.className = `sub-metric-val ${nano.is_spoofed ? 'text-neg' : (nano.dom_score >= 0.6 ? 'text-pos' : 'text-amber')}`;
        }
        if (distEl) {
            distEl.textContent = `[${smc.symbol || 'ETHUSDT'}] Next Trigger: ${smc.next_trigger_summary || 'Warming up 1h bars...'}`;
        }
    }

    function renderBasketRadar(radar, watchlist) {
        const tbody = document.getElementById('hvn-basket-radar-tbody');
        const wlEl = document.getElementById('hvn-shadow-watchlist');
        if (wlEl && Array.isArray(watchlist) && watchlist.length) {
            wlEl.textContent = `Cluster Guard: Max 1 CRYPTO + Max 1 METALS open (2 total) · Click any row to inspect L2 DOM · Shadow Watchlist (not traded): ${watchlist.join(', ')}`;
        }
        if (!tbody) return;
        if (!Array.isArray(radar) || !radar.length) {
            tbody.innerHTML = '<tr><td colspan="8" style="text-align:center; color:var(--text-secondary);">Awaiting 1h Tri-Lens basket evaluation...</td></tr>';
            return;
        }
        tbody.innerHTML = radar.map((row) => {
            const regCls = row.regime === 'BULL_REBEL' ? 'text-pos' : row.regime === 'BEAR_SHORT' ? 'text-neg' : 'text-amber';
            const posCls = String(row.position_state || '').startsWith('OPEN') ? 'text-cyan' : '';
            const focusStyle = row.is_focused ? 'background:rgba(56,189,248,0.10);' : '';
            const clusColor = row.cluster === 'METALS' ? '#fcd34d' : '#7dd3fc';
            return `
                <tr style="cursor:pointer; ${focusStyle}" onclick="focusHvnSymbol('${esc(row.symbol)}')" title="Click to focus live L2 DOM & chart on ${esc(row.symbol)}">
                    <td><strong>${esc(row.symbol)}</strong>${row.is_focused ? ' ●' : ''}</td>
                    <td style="color:${clusColor}; font-weight:600;">${esc(row.cluster || 'CRYPTO')}</td>
                    <td>$${esc(row.last_price || '0')}</td>
                    <td class="${regCls}"><strong>${esc(row.regime || 'WARMING_UP')}</strong></td>
                    <td>$${esc(row.val_72h)} / $${esc(row.poc_72h)} / $${esc(row.vah_72h)}</td>
                    <td>${row.adx14 ?? 0} / ${row.rsi14 ?? 50}</td>
                    <td style="font-size:11px; max-width:300px;">${esc(row.next_trigger_summary || '--')}</td>
                    <td class="${posCls}">${esc(row.position_state || 'FLAT')}</td>
                </tr>
            `;
        }).join('');
    }

    window.focusHvnSymbol = async function (symbol) {
        const sel = document.getElementById('hvn-cfg-symbol');
        if (sel) sel.value = symbol;
        const resp = await fetch('/api/hvn-absorption/config', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ symbol }),
        });
        const data = await resp.json();
        applyTelemetry(data);
        loadHvnAbsorption();
    };

    window.resetHvnPaperSession = async function () {
        const resp = await fetch('/api/hvn-absorption/paper/reset', { method: 'POST' });
        const data = await resp.json();
        applyTelemetry(data);
        if (typeof window.showToast === 'function' && data && data.success) {
            window.showToast('HVN paper session reset to clean $1000.00 (legacy ledger archived).', 'info');
        }
    };

    function renderPaperRealityAssessment(b) {
        const isContraOnScope = hvnRealityScope === 'CONTRA_ON';
        const ra = isContraOnScope
            ? (b.reality_assessment_contra_on || b.reality_assessment)
            : (b.reality_assessment_contra_off || b.reality_assessment);
        const recentTrades = Array.isArray(b.recent_trades)
            ? b.recent_trades.filter((t) => Boolean(t.contra_mode) === isContraOnScope)
            : [];
        const scopeSel = document.getElementById('hvn-reality-scope');
        if (scopeSel && document.activeElement !== scopeSel) {
            scopeSel.value = hvnRealityScope;
        }
        const verdictEl = document.getElementById('hvn-reality-verdict');
        const headEl = document.getElementById('hvn-reality-headline');
        const wilsonEl = document.getElementById('hvn-reality-wilson');
        const taxEl = document.getElementById('hvn-reality-friction-tax');
        const stressEl = document.getElementById('hvn-reality-stressed');
        const beEl = document.getElementById('hvn-reality-breakeven');
        const ddEl = document.getElementById('hvn-reality-dd');
        const warnEl = document.getElementById('hvn-reality-warnings');
        const tbody = document.getElementById('hvn-paper-trades-tbody');
        if (!verdictEl) return;

        if (ra) {
            verdictEl.textContent = ra.verdict || 'AWAITING_TRADES';
            if (ra.verdict === 'LIVE_CANDIDATE_MICRO_ONLY') {
                verdictEl.className = 'badge-regime regime-bull';
            } else if (ra.verdict === 'UNPROVEN_SAMPLE' || ra.verdict === 'AWAITING_TRADES') {
                verdictEl.className = 'badge-regime regime-chop';
            } else {
                verdictEl.className = 'badge-regime regime-bear';
            }
            if (headEl) headEl.textContent = ra.headline || '';
            if (wilsonEl) {
                wilsonEl.textContent = `${ra.wilson_wr_lower_pct ?? 0}% LCB (raw ${ra.raw_win_rate_pct ?? 0}% · ${ra.trades_count || 0}/${ra.min_trades_required || 20})`;
                wilsonEl.className = `sub-metric-val ${Number(ra.wilson_wr_lower_pct || 0) >= 50 && (ra.trades_count || 0) >= 20 ? 'text-pos' : 'text-amber'}`;
            }
            if (taxEl) {
                const netNum = Number(ra.net_pnl_usd || 0);
                taxEl.textContent = `$${ra.gross_pnl_usd || '0.00'} → $${ra.net_pnl_usd || '0.00'} (${ra.friction_tax_pct ?? 0}% tax)`;
                taxEl.className = `sub-metric-val ${netNum > 0 ? 'text-pos' : netNum < 0 ? 'text-neg' : ''}`;
            }
            if (stressEl) {
                const sNum = Number(ra.stressed_net_pnl_usd || 0);
                stressEl.textContent = `$${ra.stressed_net_pnl_usd || '0.00'} (PF ${ra.stressed_profit_factor ?? 0}x)`;
                stressEl.className = `sub-metric-val ${sNum > 0 && Number(ra.stressed_profit_factor || 0) >= 1.25 ? 'text-pos' : 'text-neg'}`;
            }
            if (beEl) {
                if (ra.breakeven_wr_pct !== null && ra.breakeven_wr_pct !== undefined) {
                    const edge = Number(ra.edge_margin_pct || 0);
                    beEl.textContent = `BE ${ra.breakeven_wr_pct}% (${edge >= 0 ? '+' : ''}${edge}% LCB edge)`;
                    beEl.className = `sub-metric-val ${edge > 0 ? 'text-pos' : 'text-neg'}`;
                } else {
                    beEl.textContent = (ra.trades_count || 0) > 0 ? 'Untested (0 losses)' : 'Untested';
                    beEl.className = 'sub-metric-val text-amber';
                }
            }
            if (ddEl) {
                ddEl.textContent = `${ra.max_consecutive_losses || 0}L · ${ra.max_drawdown_pct ?? 0}% (Worst $${ra.worst_trade_usd || '0.00'})`;
                ddEl.className = `sub-metric-val ${Number(ra.max_drawdown_pct || 0) > 8.0 ? 'text-neg' : ''}`;
            }
            if (warnEl) {
                const blockers = (ra.hard_blockers || []).map((msg) => `<div style="color:#fca5a5;">[BLOCKER] ${esc(msg)}</div>`);
                const warns = (ra.warnings || []).map((msg) => `<div style="color:#fcd34d;">[WARN] ${esc(msg)}</div>`);
                warnEl.innerHTML = [...blockers, ...warns].join('');
            }
        }

        if (tbody) {
            if (!Array.isArray(recentTrades) || !recentTrades.length) {
                const lbl = isContraOnScope ? 'CONTRA: ON' : 'CONTRA: OFF';
                tbody.innerHTML = `<tr><td colspan="8" style="text-align:center; color:var(--text-secondary);">No closed ${lbl} paper trades in session yet.</td></tr>`;
            } else {
                tbody.innerHTML = recentTrades.map((t) => {
                    const netVal = Number(t.net_pnl_usd || 0);
                    const fric = (Number(t.fees_usd || 0) + Number(t.slippage_usd || 0)).toFixed(4);
                    const setupLbl = t.setup_tag || 'SMC';
                    const nanoLbl = t.nano_tag || 'SHADOW';
                    return `
                        <tr>
                            <td>${fmtTime(t.closed_ts_ms)}</td>
                            <td class="${t.direction === 'LONG' ? 'text-pos' : 'text-neg'}"><strong>${esc(t.symbol)}</strong> · ${esc(t.direction)}</td>
                            <td style="font-size:11px;">${esc(setupLbl)} · <span class="text-amber">${esc(nanoLbl)}</span></td>
                            <td>$${esc(t.entry_price)} → $${esc(t.exit_price)}</td>
                            <td>$${esc(t.gross_pnl_usd)}</td>
                            <td class="text-amber">$${fric}</td>
                            <td class="${netVal >= 0 ? 'text-pos' : 'text-neg'}">$${esc(t.net_pnl_usd)}</td>
                            <td>${esc(t.exit_reason)}</td>
                        </tr>
                    `;
                }).join('');
            }
        }
    }

    function renderValidation(val) {
        const tbody = document.getElementById('hvn-ablation-tbody');
        const badge = document.getElementById('hvn-validation-badge');
        const srcEl = document.getElementById('hvn-validation-source');
        if (!tbody || !val) return;
        if (val.mode === 'TRI_LENS_1H_WALKFORWARD' && Array.isArray(val.basket)) {
            if (srcEl) {
                srcEl.textContent = `Source: ${val.data_source || 'TRI_LENS_1H_WALKFORWARD'}`;
            }
            if (badge) {
                badge.textContent = val.verdict || 'PASS';
                badge.className = val.verdict === 'PASS' ? 'badge-regime regime-bull' : 'badge-regime regime-bear';
            }
            tbody.innerHTML = val.basket.map((r) => {
                const fm = r.full_metrics || {};
                const om = r.oos_metrics || {};
                return `
                    <tr>
                        <td><strong>${esc(r.symbol)}</strong></td>
                        <td>1h Walk-Forward (${r.bars_analyzed || 0}b)</td>
                        <td>${esc(r.fee_mode || 'MAKER_EDGE')}</td>
                        <td>OOS ${om.trades || 0}t</td>
                        <td>${fm.trades || 0}</td>
                        <td>${fm.win_rate_pct ?? 0}%</td>
                        <td>${fm.profit_factor ?? 0}x</td>
                        <td>${fm.return_pct ?? 0}% (DD ${fm.max_drawdown_pct ?? 0}%)</td>
                        <td class="${r.verdict === 'PASS' ? 'text-pos' : 'text-neg'}">${esc(r.verdict || 'REJECT')}</td>
                    </tr>
                `;
            }).join('');
            return;
        }
        if (srcEl && val.data_source) {
            srcEl.textContent = `Source: ${val.data_source} (${val.total_events || 0} events)`;
        }
        if (badge) {
            badge.textContent = val.verdict || (val.passed_gate ? 'PASSED' : 'REJECTED');
            badge.className = val.passed_gate ? 'badge-regime regime-bull' : 'badge-regime regime-bear';
        }
        const rows = (val.matrix || []).filter((r) => r.split_name !== 'In-Sample (70%)' || r.latency_ms === 25);
        tbody.innerHTML = rows.map((r) => `
            <tr>
                <td>${esc(r.label)}</td>
                <td>${esc(r.split_name)}</td>
                <td>${esc(r.fee_tier || 'VIP0')}</td>
                <td>${r.latency_ms}ms</td>
                <td>${r.trades}</td>
                <td>${r.win_rate_pct}%</td>
                <td>${r.profit_factor}x</td>
                <td>${r.sharpe_ratio}</td>
                <td class="${r.accepted ? 'text-pos' : 'text-neg'}">${esc(r.status || (r.accepted ? 'PASS' : 'REJECT'))}</td>
            </tr>
        `).join('');
    }

    function applyTelemetry(data) {
        if (!data || !data.telemetry) return;
        const t = data.telemetry;
        const p = data.paper || null;
        const badgeState = (p && p.tri_lens_mode && p.smc_rebel) ? `TRI-LENS · ${p.smc_rebel.regime}` : t.state;
        renderStateBadge(badgeState, t.enabled);
        const r = t.readiness || {};
        setBar('hvn-bar-gate1', 'hvn-pct-gate1', r.hvn_proximity_pct);
        setBar('hvn-bar-gate2', 'hvn-pct-gate2', r.dom_wall_score_pct);
        setBar('hvn-bar-gate3', 'hvn-pct-gate3', r.footprint_absorption_pct);
        renderLadder(t, p);
        renderAuditLog(t.audit_log);
        renderConfig(t.config);
        if (p) renderPaperStatus(p);
        if (data.validation) renderValidation(data.validation);
    }

    window.startHvnPaperStream = async function () {
        const latency_ms = Number(document.getElementById('hvn-paper-latency')?.value || 25);
        const fee_mode = document.getElementById('hvn-paper-feemode')?.value || 'TAKER';
        const record_capture = Boolean(document.getElementById('hvn-paper-record')?.checked);
        const resp = await fetch('/api/hvn-absorption/paper/start', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ latency_ms, fee_mode, record_capture }),
        });
        const data = await resp.json();
        applyTelemetry(data);
    };

    window.stopHvnPaperStream = async function () {
        const resp = await fetch('/api/hvn-absorption/paper/stop', { method: 'POST' });
        const data = await resp.json();
        applyTelemetry(data);
    };

    window.loadHvnAbsorption = async function () {
        try {
            const resp = await fetch('/api/hvn-absorption/status');
            if (!resp.ok) return;
            const data = await resp.json();
            applyTelemetry(data);
        } catch (err) {
            console.warn('HVN Absorption telemetry fetch failed:', err);
        }
    };

    window.toggleHvnAbsorption = async function () {
        const badge = document.getElementById('hvn-state-badge');
        const currentlyDisabled = badge && badge.textContent === 'DISABLED';
        const resp = await fetch('/api/hvn-absorption/config', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ enabled: currentlyDisabled }),
        });
        const data = await resp.json();
        applyTelemetry(data);
    };

    window.toggleHvnContraMode = async function () {
        const nextState = !hvnContraActive;
        const resp = await fetch('/api/hvn-absorption/config', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ contra_mode: nextState }),
        });
        const data = await resp.json();
        applyTelemetry(data);
        if (typeof window.showToast === 'function' && data && data.success) {
            window.showToast(
                nextState
                    ? 'HVN CONTRA ACTIVATED: Same guardrails, flipped bet (SHORT <-> LONG).'
                    : 'HVN CONTRA DISABLED: Standard order-flow reversion restored.',
                nextState ? 'warning' : 'info'
            );
        }
    };

    window.applyHvnPreset = async function (preset) {
        const resp = await fetch('/api/hvn-absorption/config', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ preset, apply_preset: true }),
        });
        const data = await resp.json();
        applyTelemetry(data);
    };

    window.saveHvnParameters = async function () {
        const riskPct = Number(document.getElementById('hvn-cfg-risk')?.value || 1.0) / 100.0;
        const payload = {
            mode: document.getElementById('hvn-cfg-mode')?.value || 'AUTO_ADAPTIVE',
            symbol: document.getElementById('hvn-cfg-symbol')?.value || 'BTCUSDT',
            hvn_z_score: Number(document.getElementById('hvn-cfg-zscore')?.value || 1.5),
            dom_wall_multiplier: Number(document.getElementById('hvn-cfg-dom-mult')?.value || 3.0),
            absorption_efficiency_min: Number(document.getElementById('hvn-cfg-absorp')?.value || 1.35),
            min_rr_ratio: String(document.getElementById('hvn-cfg-rr')?.value || '1.2'),
            target_rr_ratio: String(document.getElementById('hvn-cfg-target-rr')?.value || '1.4'),
            atr_buffer_factor: String(document.getElementById('hvn-cfg-atr-buf')?.value || '0.75'),
            max_risk_per_trade_pct: riskPct.toFixed(4),
        };
        const resp = await fetch('/api/hvn-absorption/config', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload),
        });
        const data = await resp.json();
        applyTelemetry(data);
    };

    window.flattenHvnAbsorption = async function () {
        const resp = await fetch('/api/hvn-absorption/flatten', { method: 'POST' });
        const data = await resp.json();
        applyTelemetry(data);
    };

    window.runHvnValidation = async function () {
        const resp = await fetch('/api/hvn-absorption/validate', { method: 'POST' });
        const data = await resp.json();
        if (data && data.validation) renderValidation(data.validation);
    };

    window.startHvnPolling = function () {
        window.loadHvnAbsorption();
        if (!hvnPollTimer) {
            hvnPollTimer = setInterval(window.loadHvnAbsorption, 2500);
        }
    };
})();
