// =====================================================================
// VIEW 3: PAPER QUANT BOT, KEV.AI GATES, LEARNING STATS & GEMINI ADVISORY
// =====================================================================

async function loadBotDashboard() {
    try {
        const resp = await axios.get('/api/bot/status');
        const data = resp.data;
        if (!data.success) return;

        if (data.autopilot) {
            const badge = document.getElementById('bot-state-badge');
            const btnAuto = document.getElementById('btn-toggle-autopilot');
            const topPill = document.getElementById('topbar-bot-pill');
            const cdEl = document.getElementById('bot-countdown');
            const intSelect = document.getElementById('bot-interval-select');

            if (intSelect && data.autopilot.interval_seconds) {
                intSelect.value = String(data.autopilot.interval_seconds);
            }

            if (data.autopilot.enabled) {
                if (badge) {
                    badge.innerHTML = '<span class="pulse-dot"></span> AUTOPILOT ACTIVE';
                    badge.style.color = '#3fb950';
                }
                if (btnAuto) {
                    btnAuto.innerHTML = '🟢 Auto-Pilot: ON';
                    btnAuto.style.background = '#238636';
                }
                if (topPill) {
                    topPill.innerHTML = '<span class="pulse-dot"></span> BOT & KEV.AI: ACTIVE';
                    topPill.classList.add('status-online');
                }
            } else {
                if (badge) {
                    badge.innerHTML = 'STANDBY (PAUSED)';
                    badge.style.color = '#8b949e';
                }
                if (btnAuto) {
                    btnAuto.innerHTML = '⏸️ Auto-Pilot: PAUSED';
                    btnAuto.style.background = '#30363d';
                }
                if (topPill && !liveAutopilotActive) {
                    topPill.innerHTML = 'BOT & KEV.AI: PAUSED';
                    topPill.classList.remove('status-online');
                }
            }

            if (cdEl) cdEl.textContent = `${data.autopilot.next_scan_seconds}s`;
        }

        const tbody = document.getElementById('active-positions-tbody');
        tbody.innerHTML = '';

        if (!data.active_positions || data.active_positions.length === 0) {
            tbody.innerHTML = `
                <tr>
                    <td colspan="12" style="text-align: center; color: var(--text-muted); padding: 30px;">
                        No active bracket positions open. Bot is monitoring for high-conviction signals.
                    </td>
                </tr>
            `;
        } else {
            data.active_positions.forEach(p => {
                const tr = document.createElement('tr');
                const prec = getAssetPrecisionConfig(p.entry_price).precision;
                const sideColor = p.side === 'BUY' || p.side === 'LONG' ? '#3fb950' : '#f85149';
                const durationHours = p.duration_hours;
                const hoursPct = Math.min(100, (durationHours / 12.0) * 100);

                tr.innerHTML = `
                    <td><code style="color: #58a6ff;">${p.position_id}</code></td>
                    <td>${renderBotAssetBadge(p.symbol, p)}</td>
                    <td><strong style="color: ${sideColor};">${p.side}</strong></td>
                    <td>${p.quantity}</td>
                    <td>${formatAssetPrice(p.entry_price, prec)}</td>
                    <td style="color: #f85149;">${formatAssetPrice(p.stop_loss, prec)}</td>
                    <td style="color: #3fb950;">${formatAssetPrice(p.take_profit, prec)}</td>
                    <td>${p.duration_minutes}m</td>
                    <td>
                        <div style="width: 100px; background: #30363d; height: 6px; border-radius: 3px; overflow: hidden; margin-bottom: 2px;">
                            <div style="width: ${hoursPct}%; background: ${hoursPct > 80 ? '#f85149' : '#58a6ff'}; height: 100%;"></div>
                        </div>
                        <span style="font-size: 10px; color: var(--text-muted);">${durationHours}/12h</span>
                    </td>
                    <td>
                        <button class="btn-table-action" style="color: #f85149;" onclick="closeBotPosition('${p.position_id}', ${p.entry_price})">Flatten</button>
                    </td>
                `;
                tbody.appendChild(tr);
            });
        }

        if (data.last_cycle && data.last_cycle.decisions && data.last_cycle.decisions.length > 0) {
            renderScanDecisions(data.last_cycle);
        }

        loadLearningStats();
        if (data.paper_report) {
            renderPaperTradingReport(data.paper_report);
            loadGeminiAssessment();
        }
    } catch (err) {
        const isTransient = !err || !err.response || err.code === 'ERR_NETWORK' || err.code === 'ECONNABORTED';
        if (isTransient) {
            console.warn('Bot status refresh deferred (transient connection):', err && err.message ? err.message : err);
        } else {
            console.error('Failed to load bot status:', err);
        }
    }
}

async function toggleAutopilot() {
    try {
        const resp = await axios.post('/api/bot/autopilot/toggle', {});
        if (resp.data.success) {
            showStatus('success', resp.data.message);
            loadBotDashboard();
        }
    } catch (err) {
        showStatus('error', 'Failed to toggle autopilot');
    }
}

async function updateAutopilotInterval(seconds) {
    try {
        const resp = await axios.post('/api/bot/autopilot/toggle', { interval_seconds: parseInt(seconds) });
        if (resp.data.success) {
            showStatus('success', `Autopilot scan interval set to ${seconds}s`);
            loadBotDashboard();
        }
    } catch (err) {
        showStatus('error', 'Failed to update interval');
    }
}

function renderScanDecisions(cycleData) {
    const tbody = document.getElementById('scan-decisions-tbody');
    if (!tbody) return;
    tbody.innerHTML = '';

    const timeBadge = document.getElementById('scan-time-badge');
    if (timeBadge && cycleData.timestamp) {
        timeBadge.textContent = `Last Scan: ${cycleData.timestamp.replace('T', ' ').slice(0, 19)} UTC (${cycleData.evaluated_count} coins evaluated)`;
    }

    cycleData.decisions.forEach(d => {
        const tr = document.createElement('tr');
        const verdictBadge = d.approved ?
            '<span class="badge-regime regime-bull">APPROVED</span>' :
            '<span class="badge-regime regime-bear">VETOED</span>';

        const gateOrTicket = d.approved ?
            `<span style="color: #3fb950; font-weight: 700;">Qty: ${d.ticket.quantity} | Notional: $${d.ticket.notional_usd.toFixed(2)}</span>` :
            `<code style="color: #f85149;">${d.veto_gate || 'VETO'}</code>`;

        let advNotes = d.adversarial_notes || '';
        if (advNotes.includes('NANO_CONFLUENCE_CONFIRMED')) {
            advNotes = '<div style="margin-bottom: 3px;"><span class="badge" style="background: rgba(0, 230, 118, 0.2); color: #00E676; border: 1px solid rgba(0,230,118,0.4); font-size: 10px; font-weight: 800; padding: 2px 5px; border-radius: 3px; display: inline-block;">⚡ NANO CONFLUENCE (+20%)</span></div>' + advNotes;
        } else if (advNotes.includes('NANO_CONFLICT_WARNING')) {
            advNotes = '<div style="margin-bottom: 3px;"><span class="badge" style="background: rgba(255, 34, 85, 0.2); color: #ff3366; border: 1px solid rgba(255,34,85,0.4); font-size: 10px; font-weight: 800; padding: 2px 5px; border-radius: 3px; display: inline-block;">⚠️ NANO CONFLICT (-30%)</span></div>' + advNotes;
        }

        const top10Universe = ['BTCUSDT', 'ETHUSDT', 'SOLUSDT', 'BNBUSDT', 'ADAUSDT', 'AVAXUSDT', 'DOGEUSDT', 'LINKUSDT', 'NEARUSDT', 'SUIUSDT'];
        const isScoutedPrey = !top10Universe.includes(d.symbol) || advNotes.includes('TIGER');
        const scoutBadge = isScoutedPrey ? '<span class="badge" style="background: rgba(255, 152, 0, 0.2); color: #ff9800; font-size: 9px; padding: 1px 4px; border-radius: 3px; margin-left: 4px; font-weight: 800;">🐅 SCOUTED</span>' : '';

        tr.innerHTML = `
            <td><strong>${d.symbol}</strong>${scoutBadge}</td>
            <td>${d.side}</td>
            <td>${verdictBadge}</td>
            <td>${gateOrTicket}</td>
            <td style="font-size: 11px; max-width: 320px;">${d.reason}</td>
            <td style="font-size: 11px; color: var(--text-muted); max-width: 250px;">${advNotes}</td>
        `;
        tbody.appendChild(tr);
    });

    const g1 = document.getElementById('gate-1-badge');
    const g2 = document.getElementById('gate-2-badge');
    const g3 = document.getElementById('gate-3-badge');
    const g4 = document.getElementById('gate-4-badge');
    const g5 = document.getElementById('gate-5-badge');
    const g6 = document.getElementById('gate-6-badge');

    if (g1) g1.textContent = 'PASS: CLEAR';
    if (g2 && cycleData.breadth_pct) g2.textContent = `PASS: ${cycleData.breadth_pct} (${cycleData.macro_regime})`;

    const vetoGates = cycleData.decisions.map(d => d.veto_gate).filter(Boolean);
    if (g3) g3.textContent = vetoGates.includes('GATE_3_FEE_HURDLE') ? 'AUDIT: 0.04% FILTER ACTIVE' : 'PASS: NET EDGE >= 0.04%';
    if (g4) g4.textContent = vetoGates.includes('GATE_2_FUNDING_DRAG') ? 'AUDIT: CARRY SPIKE FILTERED' : 'PASS: FAVORABLE CARRY';
    if (g5) g5.textContent = vetoGates.includes('GATE_5_KELLY_SIZING') ? 'AUDIT: KELLY CONSTRAINED' : 'PASS: ρ < 0.85';
    if (g6) g6.textContent = vetoGates.includes('GATE_4_RR_RATIO') ? 'AUDIT: RR < 2.0 FILTERED' : 'PASS: RR >= 2.0';
}

async function triggerBotScan() {
    const btn = document.getElementById('bot-scan-btn');
    btn.disabled = true;
    btn.textContent = '⏳ Scanning Universe...';
    showStatus('info', 'Executing scan across Top-10 universe through KEV.ai 6-Point Gate...');

    try {
        const resp = await axios.post('/api/bot/scan', { account_equity: 10000.00 });
        const data = resp.data;
        if (!data.success) {
            showStatus('error', data.error || 'Scan failed');
            return;
        }

        document.getElementById('scan-time-badge').textContent = `Last Scan: ${data.timestamp.replace('T', ' ').slice(0, 19)} UTC`;
        showStatus('success', `Scan complete: Evaluated ${data.evaluated_count} coins. Dispatched ${data.dispatched_count} approved brackets.`);

        const tbody = document.getElementById('scan-decisions-tbody');
        tbody.innerHTML = '';

        data.decisions.forEach(d => {
            const tr = document.createElement('tr');
            const verdictBadge = d.approved ?
                '<span class="badge-regime regime-bull">APPROVED</span>' :
                '<span class="badge-regime regime-bear">VETOED</span>';

            const gateOrTicket = d.approved ?
                `<span style="color: #3fb950; font-weight: 700;">Qty: ${d.ticket.quantity} | Notional: $${d.ticket.notional_usd}</span>` :
                `<code style="color: #f85149;">${d.veto_gate || 'VETO'}</code>`;

            tr.innerHTML = `
                <td><strong>${d.symbol}</strong></td>
                <td>${d.side}</td>
                <td>${verdictBadge}</td>
                <td>${gateOrTicket}</td>
                <td style="font-size: 11px; max-width: 320px;">${d.reason}</td>
                <td style="font-size: 11px; color: var(--text-muted); max-width: 250px;">${d.adversarial_notes}</td>
            `;
            tbody.appendChild(tr);
        });

        loadBotDashboard();
    } catch (err) {
        console.error('Scan error:', err);
        showStatus('error', 'Market scan request failed');
    } finally {
        btn.disabled = false;
        btn.textContent = '⚡ Run Instant Market Scan';
    }
}

async function closeBotPosition(positionId, exitPrice) {
    try {
        const resp = await axios.post('/api/bot/close-position', {
            position_id: positionId,
            exit_price: exitPrice
        });
        if (resp.data.success) {
            showStatus('success', `Position ${positionId} flattened at market.`);
            loadBotDashboard();
        }
    } catch (err) {
        showStatus('error', 'Failed to close position');
    }
}

async function flattenAllPositions() {
    const ok = await window.showAppConfirm({
        title: 'Emergency Flatten Paper Positions',
        message: 'Are you sure you want to emergency flatten all active positions?',
        confirmText: 'Flatten All',
        danger: true,
    });
    if (!ok) return;
    const rows = document.querySelectorAll('#active-positions-tbody tr');
    for (const r of rows) {
        const btn = r.querySelector('button');
        if (btn) btn.click();
    }
}

let _learningStatsInFlight = false;
async function loadLearningStats(retryCount = 0) {
    if (_learningStatsInFlight && retryCount === 0) return;
    _learningStatsInFlight = true;
    try {
        const resp = await axios.get('/api/learning/stats', { timeout: 8000 });
        const data = resp.data;
        if (!data || !data.success) return;

        const brierEl = document.getElementById('dash-brier-val');
        const throttleEl = document.getElementById('dash-throttle-val');
        const calibEl = document.getElementById('dash-calib-status');
        if (brierEl && typeof data.brier_score === 'number') {
            brierEl.textContent = `${data.brier_score.toFixed(4)} BS`;
        }
        if (throttleEl && typeof data.confidence_multiplier === 'number') {
            throttleEl.textContent = `${data.confidence_multiplier.toFixed(2)}x Capital`;
        }
        if (calibEl && data.status) {
            calibEl.textContent = `Status: ${data.status}`;
        }

        const tbody = document.getElementById('learning-log-tbody');
        if (!tbody) return;
        tbody.innerHTML = '';

        if (!data.recent_outcomes || data.recent_outcomes.length === 0) {
            tbody.innerHTML = `
                <tr>
                    <td colspan="8" style="text-align: center; color: var(--text-muted); padding: 20px;">
                        No closed trade post-mortems logged yet in SQLite lessons.db.
                    </td>
                </tr>
            `;
        } else {
            data.recent_outcomes.forEach(o => {
                const tr = document.createElement('tr');
                const pnlColor = o.pnl_usd >= 0 ? '#3fb950' : '#f85149';
                tr.innerHTML = `
                    <td><code>${o.trade_id}</code></td>
                    <td><strong>${o.symbol}</strong></td>
                    <td>${o.side}</td>
                    <td>${(o.confidence * 100).toFixed(0)}%</td>
                    <td>${o.hit === 1 ? '<span style="color: #3fb950;">HIT (WIN)</span>' : '<span style="color: #f85149;">MISS (LOSS)</span>'}</td>
                    <td style="color: ${pnlColor}; font-weight: 700;">${o.pnl_usd >= 0 ? '+' : ''}$${o.pnl_usd.toFixed(2)}</td>
                    <td><span class="badge-regime">${o.exit_reason}</span></td>
                    <td style="color: var(--text-muted); font-size: 11px;">${o.timestamp.replace('T', ' ').slice(0, 19)}</td>
                `;
                tbody.appendChild(tr);
            });
        }
    } catch (err) {
        const isTransient = !err || !err.response || err.code === 'ERR_NETWORK' || err.code === 'ECONNABORTED';
        if (isTransient && retryCount < 2) {
            _learningStatsInFlight = false;
            setTimeout(() => loadLearningStats(retryCount + 1), 1200 * (retryCount + 1));
            return;
        }
        if (isTransient) {
            console.warn('Learning stats refresh deferred (transient connection):', err && err.message ? err.message : err);
        } else {
            console.error('Failed to load learning stats:', err);
        }
    } finally {
        _learningStatsInFlight = false;
    }
}

function renderPaperTradingReport(rep) {
    if (!rep) return;

    const dashLastTrade = document.getElementById('dash-last-trade-desc');
    const botLastTrade = document.getElementById('bot-last-trade-desc');
    if (rep.last_paper_trade) {
        const lt = rep.last_paper_trade;
        const isWin = lt.result === 'WIN';
        const pColor = isWin ? '#3fb950' : (lt.result === 'LOSS' ? '#f85149' : '#d29922');
        const sideColor = (lt.side === 'BUY' || lt.side === 'LONG') ? '#3fb950' : '#f85149';
        const tradeSummaryHtml = `<strong>${lt.symbol}</strong> <span style="color: ${sideColor}; font-weight: 700;">${lt.side}</span> | Entry: $${lt.entry_price} &rarr; Exit: $${lt.exit_price} | PnL: <strong style="color: ${pColor};">${lt.realized_pnl_usd >= 0 ? '+' : ''}$${lt.realized_pnl_usd.toFixed(2)} (${lt.return_pct >= 0 ? '+' : ''}${lt.return_pct.toFixed(2)}%)</strong> | <span class="badge-regime ${isWin ? 'regime-bull' : 'regime-bear'}" style="font-size: 10px;">${lt.result}</span> <span style="color: var(--text-muted); font-size: 11px;">(${lt.reason})</span>`;
        if (dashLastTrade) dashLastTrade.innerHTML = tradeSummaryHtml;
        if (botLastTrade) botLastTrade.innerHTML = tradeSummaryHtml;
    } else {
        const openCount = rep.active_positions_count || (rep.open_positions ? rep.open_positions.length : 0);
        const awaitHtml = `Awaiting initial exit trigger... (Active open bracket positions: ${openCount})`;
        if (dashLastTrade) dashLastTrade.textContent = awaitHtml;
        if (botLastTrade) botLastTrade.textContent = awaitHtml;
    }

    const botEquity = document.getElementById('bot-equity-val');
    if (botEquity) {
        botEquity.textContent = `$${rep.current_equity.toFixed(2)} USD`;
        botEquity.style.color = rep.current_equity >= rep.initial_equity ? '#2ea043' : '#f85149';
    }
    const botWinLossBadge = document.getElementById('bot-paper-winloss-badge');
    if (botWinLossBadge) {
        botWinLossBadge.textContent = `${rep.winning_trades} Wins vs ${rep.losing_trades} Losses (Win Rate: ${rep.win_rate_pct.toFixed(1)}%)`;
    }

    const botTbody = document.getElementById('bot-closed-trades-tbody');
    const drawPaperRows = (list) => {
        if (!list || list.length === 0) {
            const emptyRow = `
                <tr>
                    <td colspan="13" style="text-align: center; color: var(--text-muted); padding: 20px;">
                        No closed paper trades yet. Autopilot is evaluating universe for high-conviction micro signals.
                    </td>
                </tr>
            `;
            if (botTbody) botTbody.innerHTML = emptyRow;
            return;
        }
        let rowsHtml = '';
        list.forEach(t => {
            const realPnl = Number(t.realized_pnl_usd || 0);
            const retPct = Number(t.return_pct || 0);
            const outcomeStr = String(t.result || t.outcome || (realPnl > 0 ? 'WIN' : realPnl < 0 ? 'LOSS' : 'EVEN')).toUpperCase();
            const isWin = outcomeStr === 'WIN';
            const resBadge = isWin ?
                '<span class="badge-regime regime-bull" style="font-size: 11px;">WIN</span>' :
                '<span class="badge-regime regime-bear" style="font-size: 11px;">LOSS</span>';
            const pnlColor = isWin ? '#3fb950' : '#f85149';
            const sideColor = (t.side === 'BUY' || t.side === 'LONG') ? '#3fb950' : '#f85149';
            const dt = new Date(t.close_time || t.entry_time || Date.now());
            const timeStr = isNaN(dt.getTime()) ? '--' : dt.toISOString().replace('T', ' ').slice(0, 19);
            const feeVal = Number(t.fee_usd || 0).toFixed(2);
            const grossVal = Number(t.gross_pnl_usd !== undefined ? t.gross_pnl_usd : realPnl);
            const grossColor = grossVal >= 0 ? '#3fb950' : '#f85149';

            const isScalp = Boolean(t.is_scalp || t.trade_type === 'SCALP' || t.bot_id === 'LIGHTNING' || (t.position_id && String(t.position_id).startsWith('SCALP')));
            const rowClass = isScalp ? ' class="trade-row-scalp"' : '';
            const botBadgeHtml = renderBotTagBadge(t, t.symbol);
            const bInfo = resolveBotBadgeInfo(t, t.symbol);
            const symHtml = `<strong onclick="window.openNeonCandlesticks('${t.symbol}')" style="cursor: pointer; color: ${bInfo.color};">${t.symbol}</strong>`;
            rowsHtml += `
                <tr${rowClass}>
                    <td style="font-family: var(--font-mono); color: var(--text-muted);">${timeStr}</td>
                    <td>${botBadgeHtml}</td>
                    <td>${symHtml}</td>
                    <td><strong style="color: ${sideColor};">${t.side}</strong></td>
                    <td style="font-family: var(--font-mono);">${t.entry_price}</td>
                    <td style="font-family: var(--font-mono);">${t.exit_price}</td>
                    <td>${t.quantity}</td>
                    <td style="font-family: var(--font-mono); color: #8b949e;">-$${feeVal}</td>
                    <td style="font-family: var(--font-mono); color: ${grossColor};">${grossVal >= 0 ? '+' : ''}$${grossVal.toFixed(2)}</td>
                    <td style="font-weight: 700; color: ${pnlColor}; font-family: var(--font-mono);">${realPnl >= 0 ? '+' : ''}$${realPnl.toFixed(2)}</td>
                    <td style="color: ${pnlColor}; font-family: var(--font-mono);">${retPct >= 0 ? '+' : ''}${retPct.toFixed(2)}%</td>
                    <td>${resBadge}</td>
                    <td style="font-size: 11px; color: var(--text-secondary);">${t.reason || t.exit_reason || '--'}</td>
                </tr>
            `;
        });
        if (botTbody) botTbody.innerHTML = rowsHtml;
    };

    drawPaperRows(rep.closed_trades || []);
    axios.get('/api/trades/consolidated', { params: { mode: 'PAPER', limit: 60 }, timeout: 5000 })
        .then((res) => {
            if (res.data && res.data.success && Array.isArray(res.data.trades) && res.data.trades.length > 0) {
                drawPaperRows(res.data.trades);
            }
        })
        .catch(() => {});
}

async function resetPaperTrading() {
    const ok = await window.showAppConfirm({
        title: 'Reset Paper Trading Account',
        message: 'Reset paper trading account back to $200.00 USDT starting balance and clear paper trade history?',
        confirmText: 'Reset $200.00',
        danger: true,
    });
    if (!ok) return;
    try {
        const resp = await axios.post('/api/bot/paper-reset', { equity: 200.00 });
        if (resp.data.success) {
            showStatus('success', resp.data.message);
            renderPaperTradingReport(resp.data.paper_report);
            loadBotDashboard();
            if (typeof loadMacroOverview === 'function') loadMacroOverview();
        }
    } catch (err) {
        showStatus('error', 'Failed to reset paper trading account.');
    }
}

async function loadGeminiAssessment() {
    try {
        const res = await axios.get('/api/gemini/assessment');
        if (!res.data || !res.data.success) return;

        const { available, model, auto_apply, assessment, active_sweetspot } = res.data;

        const statusPill = document.getElementById('gemini-status-pill');
        if (statusPill) {
            statusPill.textContent = available ? `● ${model.toUpperCase()}: ACTIVE (FREE TIER)` : '● GEMINI API: OFFLINE';
            statusPill.className = available ? 'status-pill status-online' : 'status-pill status-offline';
        }

        const toggle = document.getElementById('gemini-auto-apply-toggle');
        if (toggle) toggle.checked = !!auto_apply;

        if (assessment) {
            renderGeminiAssessmentCard(assessment);
        } else if (active_sweetspot) {
            const valRR = document.getElementById('gemini-val-rr');
            const valFee = document.getElementById('gemini-val-fee');
            const valRisk = document.getElementById('gemini-val-risk');
            if (valRR) valRR.textContent = `${active_sweetspot.rr_hurdle_ratio.toFixed(2)}:1`;
            if (valFee) valFee.textContent = `${active_sweetspot.fee_hurdle_pct.toFixed(2)}%`;
            if (valRisk) valRisk.textContent = `${active_sweetspot.risk_budget_pct.toFixed(2)}%`;
        }
    } catch (err) {
        console.warn('Could not load Gemini assessment:', err);
    }
}

function renderGeminiAssessmentCard(assessment) {
    const diagEl = document.getElementById('gemini-regime-diag');
    if (diagEl) diagEl.textContent = assessment.regime_diagnosis || 'Regime diagnosis complete.';

    const edgeEl = document.getElementById('gemini-edge-summary');
    if (edgeEl) edgeEl.textContent = assessment.market_edge_summary || 'Parameters tuned to current market volatility.';

    const itemsEl = document.getElementById('gemini-action-items');
    if (itemsEl && assessment.action_items) {
        itemsEl.innerHTML = '';
        assessment.action_items.forEach(item => {
            const li = document.createElement('li');
            li.textContent = item;
            itemsEl.appendChild(li);
        });
    }

    const valRR = document.getElementById('gemini-val-rr');
    if (valRR) valRR.textContent = `${Number(assessment.sweetspot_rr_ratio).toFixed(2)}:1`;

    const valFee = document.getElementById('gemini-val-fee');
    if (valFee) valFee.textContent = `${Number(assessment.sweetspot_fee_hurdle_pct).toFixed(2)}%`;

    const valRisk = document.getElementById('gemini-val-risk');
    if (valRisk) valRisk.textContent = `${Number(assessment.sweetspot_risk_budget_pct).toFixed(2)}%`;

    const valEma = document.getElementById('gemini-val-ema');
    if (valEma) valEma.textContent = `${assessment.sweetspot_fast_ema} / ${assessment.sweetspot_slow_ema}`;

    const confEl = document.getElementById('gemini-confidence-pill');
    if (confEl && assessment.confidence_score) {
        confEl.textContent = `Confidence: ${(Number(assessment.confidence_score) * 100).toFixed(1)}%`;
    }

    const lastEl = document.getElementById('gemini-last-assessed');
    if (lastEl && assessment.timestamp) {
        try {
            const dt = new Date(assessment.timestamp);
            lastEl.textContent = dt.toTimeString().slice(0, 8) + ' UTC';
        } catch (e) {
            lastEl.textContent = 'Recently';
        }
    }
}

async function triggerGeminiAssessment() {
    const btn = document.getElementById('btn-run-gemini-assess');
    if (btn) {
        btn.disabled = true;
        btn.textContent = '⏳ Evaluating Market...';
    }
    showStatus('info', 'Executing strategic meta-assessment with Gemini Free Tier...');

    try {
        const res = await axios.post('/api/gemini/assess');
        if (res.data && res.data.success) {
            showStatus('success', 'Gemini Strategic Assessment complete! New sweetspot identified.');
            renderGeminiAssessmentCard(res.data.assessment);
        } else {
            showStatus('error', res.data.error || 'Strategic assessment failed.');
        }
    } catch (err) {
        showStatus('error', 'Error calling Gemini Assessment endpoint: ' + (err.response?.data?.error || err.message));
    } finally {
        if (btn) {
            btn.disabled = false;
            btn.textContent = '⚡ Run Assessment Now';
        }
    }
}

async function applyGeminiSweetspot() {
    try {
        const res = await axios.post('/api/gemini/apply-sweetspot');
        if (res.data && res.data.success) {
            showStatus('success', res.data.message || 'Sweetspot parameters applied to KEV.ai!');
            if (typeof loadMacroOverview === 'function') loadMacroOverview();
        } else {
            showStatus('error', res.data.error || 'Failed to apply sweetspot.');
        }
    } catch (err) {
        showStatus('error', 'Failed to apply sweetspot: ' + err.message);
    }
}

async function toggleGeminiAutoApply(enabled) {
    try {
        const res = await axios.post('/api/gemini/toggle-auto-apply', { auto_apply: enabled });
        if (res.data && res.data.success) {
            showStatus('info', `Gemini Auto-Apply Sweetspot is now ${enabled ? 'ENABLED' : 'PAUSED'}.`);
        }
    } catch (err) {
        showStatus('error', 'Could not toggle auto-apply.');
    }
}
