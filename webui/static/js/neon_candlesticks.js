(function () {
    'use strict';

    const ALERTS_STORAGE_KEY = 'neon_cs_pattern_alerts_enabled';
    const ALERT_COOLDOWN_MS = 15 * 60 * 1000;
    const ALERT_POLL_MS = 60 * 1000;

    let csState = {
        symbol: 'BTCUSDT',
        interval: '1h',
        mode: 'OFF', // 'OFF' | 'VETO_CONFIRM' | 'DIRECT_TRIGGER'
        filter: 'ALL', // 'ALL' | 'ACTIVE' | 'BULLISH' | 'BEARISH' | 'INDECISION' | 'TIER_1'
        alertsEnabled: false,
        data: null,
        loading: false,
    };

    const notifiedCooldownMap = new Map();
    let alertPollTimer = null;
    let top5ResizeObserver = null;
    let top5ResizeRaf = null;
    let top5LastWidth = 0;

    function readSavedAlertsPref() {
        try {
            return window.localStorage && window.localStorage.getItem(ALERTS_STORAGE_KEY) === 'true';
        } catch (_) {
            return false;
        }
    }

    function saveAlertsPref(enabled) {
        try {
            if (window.localStorage) {
                window.localStorage.setItem(ALERTS_STORAGE_KEY, enabled ? 'true' : 'false');
            }
        } catch (_) {
            // Ignore storage restrictions
        }
    }

    const escapeHtml = (str) => (window.KronosUI ? window.KronosUI.escapeHtml(str) : String(str ?? ''));

    function setText(id, text) {
        const el = document.getElementById(id);
        if (el) el.textContent = text;
    }

    function fmtUsd(val, showSign) {
        const n = Number(val || 0);
        const sign = showSign ? (n > 0 ? '+' : n < 0 ? '-' : '') : n < 0 ? '-' : '';
        return `${sign}$${Math.abs(n).toLocaleString('en-US', {
            minimumFractionDigits: 2,
            maximumFractionDigits: 2,
        })}`;
    }

    function fmtBiasLabel(label) {
        return String(label || 'NEUTRAL').replace(/_/g, ' ');
    }

    function fmtGateAction(action) {
        const map = {
            CONFIRM_LONG: 'CONFIRM LONG',
            CONFIRM_SHORT: 'CONFIRM SHORT',
            VETO_LONG_KNIFE: 'VETO LONG (KNIFE)',
            VETO_SHORT_SQUEEZE: 'VETO SHORT (SQUEEZE)',
            POST_MAKER_LIMIT: 'ROUTE MAKER LIMIT',
            TIGHTEN_STOP_DOJI: 'TIGHTEN SL (DOJI)',
            NEUTRAL_PASS: 'NEUTRAL PASS',
        };
        return map[action] || String(action || 'NEUTRAL PASS');
    }

    function gateToneClass(action) {
        if (action === 'CONFIRM_LONG' || action === 'POST_MAKER_LIMIT') return 'text-pos';
        if (action === 'VETO_LONG_KNIFE' || action === 'CONFIRM_SHORT') return 'text-neg';
        if (action === 'VETO_SHORT_SQUEEZE') return 'text-cyan';
        if (action === 'TIGHTEN_STOP_DOJI') return 'text-amber';
        return 'text-secondary';
    }

    function scoreToneClass(score) {
        if (score >= 14) return 'text-pos';
        if (score <= -14) return 'text-neg';
        return 'text-amber';
    }

    function syncControls() {
        const symSel = document.getElementById('neon-cs-symbol');
        if (symSel) symSel.value = csState.symbol;

        ['15m', '1h', '4h'].forEach((tf) => {
            const btn = document.getElementById(`neon-cs-tf-${tf}`);
            if (btn) btn.classList.toggle('active', csState.interval === tf);
        });

        ['OFF', 'VETO_CONFIRM', 'DIRECT_TRIGGER'].forEach((m) => {
            const btn = document.getElementById(`neon-cs-mode-${m}`);
            if (btn) btn.classList.toggle('active', csState.mode === m);
        });

        ['ALL', 'ACTIVE', 'BULLISH', 'BEARISH', 'INDECISION', 'TIER_1'].forEach((f) => {
            const btn = document.getElementById(`neon-cs-filter-${f}`);
            if (btn) btn.classList.toggle('active', csState.filter === f);
        });

        const alertBtn = document.getElementById('neon-cs-alerts-toggle');
        if (alertBtn) {
            const permDenied = typeof window.Notification !== 'undefined' && window.Notification.permission === 'denied';
            alertBtn.setAttribute('aria-pressed', csState.alertsEnabled ? 'true' : 'false');
            alertBtn.className = csState.alertsEnabled ? 'btn-primary btn-sm' : 'btn-secondary btn-sm';
            alertBtn.textContent = csState.alertsEnabled
                ? permDenied
                    ? 'Pattern Alerts: Toast Only'
                    : 'Pattern Alerts: ON'
                : 'Enable Pattern Alerts';
        }

        const exportBtn = document.getElementById('neon-cs-export-csv-btn');
        if (exportBtn) {
            const hasData = Boolean(csState.data && Array.isArray(csState.data.patterns) && csState.data.patterns.length > 0);
            exportBtn.disabled = csState.loading || !hasData;
        }
    }

    function stopAlertPolling() {
        if (alertPollTimer) {
            clearInterval(alertPollTimer);
            alertPollTimer = null;
        }
    }

    function startAlertPolling() {
        stopAlertPolling();
        if (!csState.alertsEnabled) return;
        alertPollTimer = setInterval(() => {
            if (document.hidden || !csState.alertsEnabled || csState.loading) return;
            loadNeonCandlesticks({ silent: true });
        }, ALERT_POLL_MS);
    }

    /**
     * Triggers a browser Notification API alert (with in-app toast mirror) for a
     * detected high-probability Tier-1 candlestick pattern.
     */
    function triggerPatternNotification(alertInfo) {
        if (!alertInfo || !alertInfo.symbol || !alertInfo.patternName) return false;

        const now = Date.now();
        const dedupeKey = `${alertInfo.symbol}:${alertInfo.interval || csState.interval}:${alertInfo.patternId || alertInfo.patternName}:${alertInfo.barsAgo ?? 0}`;
        const lastSent = notifiedCooldownMap.get(dedupeKey) || 0;
        if (!alertInfo.force && now - lastSent < ALERT_COOLDOWN_MS) {
            return false;
        }
        notifiedCooldownMap.set(dedupeKey, now);

        const biasTag = alertInfo.bias || 'SIGNAL';
        const hitStr = alertInfo.hitRatePct > 0 ? `${alertInfo.hitRatePct}% 3-bar hit` : 'Tier-1 Core';
        const scoreSign = Number(alertInfo.compositeScore || 0) > 0 ? '+' : '';
        const title = `NEON ${alertInfo.symbol} (${alertInfo.interval || csState.interval}) · ${alertInfo.patternName}`;
        const body = `${biasTag} · ${hitStr} · Bias ${scoreSign}${alertInfo.compositeScore ?? 0} · Action: ${fmtGateAction(alertInfo.gateAction)}`;

        let browserSent = false;
        if (typeof window.Notification !== 'undefined' && window.Notification.permission === 'granted') {
            try {
                const notif = new window.Notification(title, {
                    body,
                    tag: dedupeKey,
                    silent: false,
                });
                notif.onclick = function () {
                    try {
                        window.focus();
                    } catch (_) {
                        // Ignore focus restrictions
                    }
                    setNeonCandlestickSymbol(alertInfo.symbol);
                    notif.close();
                };
                browserSent = true;
            } catch (err) {
                console.warn('Browser Notification dispatch failed:', err);
            }
        }

        if (typeof window.showKronosToast === 'function') {
            const toastType = alertInfo.bias === 'BEARISH' ? 'error' : 'success';
            window.showKronosToast(`${title} — ${fmtGateAction(alertInfo.gateAction)} (${hitStr})`, toastType);
        }

        return browserSent;
    }

    /**
     * Evaluates all 5 Core Tier-1 assets in fleet_summaries and dispatches browser
     * notifications when a high-probability pattern is active.
     */
    function checkTier1HighProbPatternAlerts(payload) {
        if (!csState.alertsEnabled || !payload || !Array.isArray(payload.fleet_summaries)) return 0;

        let dispatched = 0;
        for (const symSummary of payload.fleet_summaries) {
            const hpList = Array.isArray(symSummary.high_prob_patterns) ? symSummary.high_prob_patterns : [];
            if (hpList.length > 0) {
                const top = hpList[0];
                triggerPatternNotification({
                    symbol: symSummary.symbol,
                    interval: symSummary.interval || payload.interval,
                    patternId: top.id,
                    patternName: top.name,
                    bias: top.bias,
                    barsAgo: top.bars_ago,
                    hitRatePct: top.hit_rate_pct,
                    compositeScore: symSummary.composite_score,
                    gateAction: symSummary.gate_action,
                });
                dispatched += 1;
            } else if (Math.abs(Number(symSummary.composite_score || 0)) >= 26 && symSummary.top_pattern_bias !== 'NONE') {
                triggerPatternNotification({
                    symbol: symSummary.symbol,
                    interval: symSummary.interval || payload.interval,
                    patternId: symSummary.top_pattern_name,
                    patternName: symSummary.top_pattern_name,
                    bias: symSummary.top_pattern_bias,
                    barsAgo: symSummary.top_pattern_bars_ago ?? 0,
                    hitRatePct: 0,
                    compositeScore: symSummary.composite_score,
                    gateAction: symSummary.gate_action,
                });
                dispatched += 1;
            }
        }
        return dispatched;
    }

    async function toggleNeonPatternAlerts() {
        if (csState.alertsEnabled) {
            csState.alertsEnabled = false;
            saveAlertsPref(false);
            stopAlertPolling();
            syncControls();
            if (typeof window.showKronosToast === 'function') {
                window.showKronosToast('Tier-1 Candlestick Pattern Alerts disabled.', 'info');
            }
            return;
        }

        if (typeof window.Notification === 'undefined') {
            csState.alertsEnabled = true;
            saveAlertsPref(true);
            syncControls();
            startAlertPolling();
            if (typeof window.showKronosToast === 'function') {
                window.showKronosToast(
                    'Browser Notification API is unavailable here — Pattern Alerts enabled with in-app toast notifications.',
                    'info'
                );
            }
            if (csState.data) checkTier1HighProbPatternAlerts(csState.data);
            return;
        }

        let permission = window.Notification.permission;
        if (permission === 'default') {
            try {
                permission = await window.Notification.requestPermission();
            } catch (err) {
                console.warn('Notification permission request failed:', err);
                permission = window.Notification.permission || 'denied';
            }
        }

        if (permission === 'granted') {
            csState.alertsEnabled = true;
            saveAlertsPref(true);
            syncControls();
            startAlertPolling();
            if (typeof window.showKronosToast === 'function') {
                window.showKronosToast(
                    'Pattern Alerts enabled. Browser notifications will fire when high-probability Tier-1 formations appear.',
                    'success'
                );
            }
            if (csState.data) {
                checkTier1HighProbPatternAlerts(csState.data);
            } else {
                loadNeonCandlesticks();
            }
        } else if (permission === 'denied') {
            csState.alertsEnabled = true;
            saveAlertsPref(true);
            syncControls();
            startAlertPolling();
            if (typeof window.showKronosToast === 'function') {
                window.showKronosToast(
                    'Browser notifications are blocked in site settings — falling back to live in-app toast alerts for Tier-1 patterns.',
                    'error'
                );
            }
            if (csState.data) checkTier1HighProbPatternAlerts(csState.data);
        } else {
            // User dismissed permission prompt without granting
            csState.alertsEnabled = false;
            saveAlertsPref(false);
            syncControls();
            if (typeof window.showKronosToast === 'function') {
                window.showKronosToast('Notification permission was dismissed. Click Enable Pattern Alerts to try again.', 'info');
            }
        }
    }

    function renderModeBenchmarks(benchmarks) {
        const host = document.getElementById('neon-cs-ab-grid');
        if (!host) return;
        if (!Array.isArray(benchmarks) || !benchmarks.length) {
            host.innerHTML = '<div class="neon-ai-empty-state">A/B decision-mode benchmarks unavailable.</div>';
            return;
        }

        host.innerHTML = benchmarks
            .map((b) => {
                const isActive = csState.mode === b.mode;
                const mcPnl = Number(b.mc_p50_pnl_usd ?? b.net_pnl_usd ?? 0);
                const mcDelta = Number(b.delta_mc_p50_vs_off_usd ?? b.delta_pnl_vs_off_usd ?? 0);
                const pnlCls = mcPnl >= 0 ? 'text-pos' : 'text-neg';
                const deltaCls = mcDelta > 0 ? 'text-pos' : mcDelta < 0 ? 'text-neg' : 'text-muted';
                const deltaLabel =
                    b.mode === 'OFF'
                        ? 'Baseline'
                        : `${fmtUsd(mcDelta, true)} vs Off`;
                const recTag = b.recommended ? ' · Recommended' : '';
                const modeLabel =
                    b.mode === 'VETO_CONFIRM'
                        ? 'Veto & Maker Gate'
                        : b.mode === 'DIRECT_TRIGGER'
                        ? 'Raw Top-25 Trigger'
                        : 'Candlesticks Off';

                return `<div class="neon-cs-ab-col ${isActive ? 'is-selected' : ''}">
                    <div class="neon-cs-ab-top">
                        <div>
                            <div class="neon-cs-ab-title">${escapeHtml(modeLabel)}<span class="text-cyan">${recTag}</span></div>
                            <div class="neon-cs-ab-sub">${escapeHtml(b.role_summary)}</div>
                        </div>
                        <button type="button" class="${isActive ? 'btn-primary' : 'btn-secondary'} btn-sm" onclick="setNeonCandlestickMode('${b.mode}')">
                            ${isActive ? 'Active in Sim' : 'Apply to Sim'}
                        </button>
                    </div>
                    <div class="neon-cs-ab-metrics">
                        <div class="neon-cs-ab-kpi">
                            <span class="neon-eq-stat-lbl">250-Path MC Median (P50)</span>
                            <span class="mono ${pnlCls}"><strong>${fmtUsd(mcPnl, true)}</strong> <span class="${deltaCls}" style="font-size:11px;">(${deltaLabel})</span></span>
                        </div>
                        <div class="neon-cs-ab-kpi">
                            <span class="neon-eq-stat-lbl">MC P(Win) / Hero WR &amp; PF</span>
                            <span class="mono"><strong>${b.mc_win_prob_pct ?? 0}% P(Win)</strong> · ${b.win_rate_pct}% WR · ${b.profit_factor}x PF</span>
                        </div>
                        <div class="neon-cs-ab-kpi">
                            <span class="neon-eq-stat-lbl">Fee Drag / Slippage</span>
                            <span class="mono ${b.fee_drag_pct > 45 ? 'text-neg' : 'text-secondary'}">${b.fee_drag_pct}% drag · ${b.fee_bps}f / ${b.slippage_bps}s bps (${b.trades} tr)</span>
                        </div>
                        <div class="neon-cs-ab-kpi">
                            <span class="neon-eq-stat-lbl">MC Median DD / Fidelity</span>
                            <span class="mono">-${b.mc_median_dd_pct ?? b.max_drawdown_pct}% DD · ${b.calibration_score_pct}/100 fidelity</span>
                        </div>
                    </div>
                </div>`;
            })
            .join('');
    }

    function renderFleetStrip(summaries) {
        const host = document.getElementById('neon-cs-fleet-strip');
        if (!host) return;
        if (!Array.isArray(summaries) || !summaries.length) {
            host.innerHTML = '';
            return;
        }
        host.innerHTML = summaries
            .map((s) => {
                const active = s.symbol === csState.symbol;
                const scCls = scoreToneClass(s.composite_score);
                const gCls = gateToneClass(s.gate_action);
                const sign = s.composite_score > 0 ? '+' : '';
                return `<button type="button" class="neon-cs-fleet-btn ${active ? 'active' : ''}" onclick="setNeonCandlestickSymbol('${escapeHtml(s.symbol)}')">
                    <div class="neon-cs-fleet-row">
                        <strong class="mono">${escapeHtml(s.symbol.replace('USDT', ''))}</strong>
                        <span class="mono ${scCls}"><strong>${sign}${s.composite_score}</strong></span>
                    </div>
                    <div class="neon-cs-fleet-gate mono ${gCls}">${escapeHtml(fmtGateAction(s.gate_action))}</div>
                    <div class="neon-cs-fleet-pat">${escapeHtml(s.top_pattern_name)}</div>
                </button>`;
            })
            .join('');
    }

    function renderPatternsTable(patterns) {
        const tbody = document.getElementById('neon-cs-tbody');
        if (!tbody) return;
        if (!Array.isArray(patterns) || !patterns.length) {
            tbody.innerHTML = '<tr><td colspan="9" class="empty-cell">No candlestick scan data loaded.</td></tr>';
            return;
        }

        const filtered = patterns.filter((p) => {
            if (csState.filter === 'ACTIVE') return p.detected_recently;
            if (csState.filter === 'BULLISH') return p.bias === 'BULLISH';
            if (csState.filter === 'BEARISH') return p.bias === 'BEARISH';
            if (csState.filter === 'INDECISION') return p.bias === 'INDECISION';
            if (csState.filter === 'TIER_1') return p.tier === 'TIER_1_CORE';
            return true;
        });

        // Sort active detections first, then by rank
        const sorted = [...filtered].sort((a, b) => {
            if (a.detected_recently !== b.detected_recently) return a.detected_recently ? -1 : 1;
            if (a.detected_recently && b.detected_recently) {
                return Math.abs(b.active_score) - Math.abs(a.active_score);
            }
            return a.rank - b.rank;
        });

        if (!sorted.length) {
            tbody.innerHTML = `<tr><td colspan="9" class="empty-cell">No patterns matched filter "${escapeHtml(csState.filter)}" on ${escapeHtml(csState.symbol)} (${escapeHtml(csState.interval)}).</td></tr>`;
            return;
        }

        tbody.innerHTML = sorted
            .map((p) => {
                const biasCls =
                    p.bias === 'BULLISH' ? 'text-pos' : p.bias === 'BEARISH' ? 'text-neg' : 'text-amber';
                const biasBadgeCls =
                    p.bias === 'BULLISH'
                        ? 'neon-cs-bias-bull'
                        : p.bias === 'BEARISH'
                        ? 'neon-cs-bias-bear'
                        : 'neon-cs-bias-indecision';
                const biasIcon =
                    p.bias === 'BULLISH' ? '▲' : p.bias === 'BEARISH' ? '▼' : '◆';
                const tierLabel =
                    p.tier === 'TIER_1_CORE'
                        ? 'Tier-1 Core'
                        : p.tier === 'VETO_ONLY'
                        ? 'Veto / Filter'
                        : 'Tier-2';
                const liveHtml = p.detected_recently
                    ? `<strong class="${biasCls}">${p.bars_ago === 0 ? 'LIVE BAR' : `${p.bars_ago} bar${p.bars_ago > 1 ? 's' : ''} ago`}</strong> · ${p.latest_vol_ratio ?? 1}x vol · ${p.latest_body_atr ?? 0} ATR`
                    : '<span class="text-muted">Inactive (5 bars)</span>';

                const hitCls =
                    p.occurrences_512 === 0
                        ? 'text-muted'
                        : p.forward_3bar_hit_rate_pct >= 55
                        ? 'text-pos'
                        : p.forward_3bar_hit_rate_pct < 45
                        ? 'text-neg'
                        : 'text-amber';
                const hitText = p.occurrences_512 > 0 ? `${p.forward_3bar_hit_rate_pct}%` : '--';
                const atrMoveText =
                    p.occurrences_512 > 0
                        ? `${p.avg_3bar_move_atr >= 0 ? '+' : ''}${p.avg_3bar_move_atr} ATR`
                        : '--';

                const confScore = Number(p.confidence_score ?? 0);
                const confTier = p.confidence_tier || 'NO_SAMPLE';
                const confCls =
                    confTier === 'HIGH'
                        ? 'text-pos'
                        : confTier === 'MODERATE'
                        ? 'text-cyan'
                        : confTier === 'LOW'
                        ? confScore < 38
                            ? 'text-neg'
                            : 'text-amber'
                        : 'text-muted';
                const barColor =
                    confTier === 'HIGH'
                        ? '#34d399'
                        : confTier === 'MODERATE'
                        ? '#38bdf8'
                        : confTier === 'LOW'
                        ? confScore < 38
                            ? '#f87171'
                            : '#fbbf24'
                        : '#64748b';

                let heatmapCls = 'conf-heatmap-none';
                let dynamicHeatStyle = '';
                if (confTier !== 'NO_SAMPLE') {
                    if (confTier === 'HIGH' || confScore >= 65) {
                        heatmapCls = 'conf-heatmap-high';
                    } else if (confTier === 'MODERATE' || confScore >= 50) {
                        heatmapCls = 'conf-heatmap-mod';
                    } else if (confScore >= 38) {
                        heatmapCls = 'conf-heatmap-low';
                    } else {
                        heatmapCls = 'conf-heatmap-fail';
                    }
                    const clampedScore = Math.max(0, Math.min(100, confScore));
                    dynamicHeatStyle = `background: linear-gradient(90deg, ${barColor}26 0%, ${barColor}14 ${clampedScore}%, rgba(255, 255, 255, 0.02) ${Math.min(100, clampedScore + 20)}%); border-color: ${barColor}4d;`;
                }

                const confLabel = confTier === 'NO_SAMPLE' ? 'N/A' : confTier === 'MODERATE' ? 'MOD' : confTier;
                const confHtml =
                    confTier === 'NO_SAMPLE'
                        ? `<div class="neon-cs-conf-heatmap conf-heatmap-none">
                            <span class="text-muted" style="font-size:11px;font-weight:600;">-- · N/A</span>
                        </div>`
                        : `<div class="neon-cs-conf-heatmap ${heatmapCls}" style="${dynamicHeatStyle}" title="Confidence Score: ${confScore.toFixed(1)}% (${confTier} tier based on 512-bar Bayesian win rate)">
                            <div class="neon-cs-conf-top">
                                <strong class="neon-cs-conf-score ${confCls}">${confScore.toFixed(1)}%</strong>
                                <span class="neon-cs-conf-tier-tag ${confCls}">${confLabel}</span>
                            </div>
                            <div class="neon-cs-conf-bar-bg">
                                <div class="neon-cs-conf-bar-fill" style="width:${Math.max(4, Math.min(100, confScore)).toFixed(1)}%; background:${barColor};"></div>
                            </div>
                        </div>`;

                return `<tr class="${p.detected_recently ? 'neon-cs-row-active' : ''}">
                    <td class="mono text-muted">#${String(p.rank).padStart(2, '0')}</td>
                    <td>
                        <strong>${escapeHtml(p.name)}</strong>
                        <div class="text-muted" style="font-size:11px;white-space:normal;max-width:290px;">${escapeHtml(p.description)}</div>
                    </td>
                    <td class="neon-cs-bias-cell">
                        <span class="badge-regime neon-cs-bias-badge ${biasBadgeCls}">
                            <span class="bias-indicator">${biasIcon}</span>
                            <span>${escapeHtml(p.bias)}</span>
                        </span>
                    </td>
                    <td class="mono text-secondary">${escapeHtml(p.family)} · ${tierLabel}</td>
                    <td class="mono">${liveHtml}</td>
                    <td class="mono">${p.occurrences_512} <span class="text-muted">(${p.avg_rel_volume}x vol)</span></td>
                    <td class="mono ${hitCls}"><strong>${hitText}</strong> <span class="text-muted">(${atrMoveText})</span></td>
                    <td class="mono">${confHtml}</td>
                    <td class="text-secondary" style="font-size:11.5px;white-space:normal;">${escapeHtml(p.neon_role)}</td>
                </tr>`;
            })
            .join('');
    }

    function renderCandlestickPanel(payload) {
        if (!payload) return;
        csState.data = payload;
        const s = payload.selected_summary || {};
        const benchmarks = payload.mode_benchmarks || [];

        const alertSuffix = csState.alertsEnabled ? ' · Tier-1 Alerts: ON (60s)' : '';
        setText(
            'neon-cs-subtitle',
            `${payload.selected_symbol} · ${payload.interval} (${s.bars_analyzed || 512} tail bars) · ATR ${s.atr_14_pct ?? 0}% · Rel Vol ${s.rel_volume ?? 1}x SMA20${alertSuffix}`
        );

        const biasEl = document.getElementById('neon-cs-score');
        if (biasEl) {
            const sign = Number(s.composite_score || 0) > 0 ? '+' : '';
            biasEl.textContent = `${sign}${s.composite_score ?? 0} · ${fmtBiasLabel(s.bias_label)}`;
            biasEl.className = `neon-eq-stat-val ${scoreToneClass(Number(s.composite_score || 0))}`;
        }
        setText('neon-cs-score-sub', `Last Close $${Number(s.last_close || 0).toLocaleString('en-US', { maximumFractionDigits: 4 })} · ATR ${s.atr_14_pct ?? 0}%`);

        const gateEl = document.getElementById('neon-cs-gate');
        if (gateEl) {
            gateEl.textContent = fmtGateAction(s.gate_action);
            gateEl.className = `neon-eq-stat-val ${gateToneClass(s.gate_action)}`;
        }
        setText('neon-cs-gate-sub', s.gate_reason || '--');

        setText(
            'neon-cs-counts',
            `${s.bullish_active_count ?? 0} Bull · ${s.bearish_active_count ?? 0} Bear · ${s.indecision_active_count ?? 0} Doji`
        );
        setText('neon-cs-counts-sub', 'Detected inside last 5 closed bars');

        const topEl = document.getElementById('neon-cs-top-pat');
        if (topEl) {
            topEl.textContent = s.top_pattern_name || 'None';
            topEl.className = `neon-eq-stat-val ${
                s.top_pattern_bias === 'BULLISH'
                    ? 'text-pos'
                    : s.top_pattern_bias === 'BEARISH'
                    ? 'text-neg'
                    : 'text-secondary'
            }`;
        }
        setText(
            'neon-cs-top-pat-sub',
            s.top_pattern_bars_ago !== null && s.top_pattern_bars_ago !== undefined
                ? `${s.top_pattern_bias} · ${s.top_pattern_bars_ago === 0 ? 'Current closed bar' : `${s.top_pattern_bars_ago} bars ago`}`
                : 'Awaiting high-volume candle trigger'
        );

        const vetoBm = benchmarks.find((b) => b.mode === 'VETO_CONFIRM');
        const trigBm = benchmarks.find((b) => b.mode === 'DIRECT_TRIGGER');
        const edgeEl = document.getElementById('neon-cs-edge-delta');
        if (edgeEl && vetoBm) {
            const vDelta = Number(vetoBm.delta_mc_p50_vs_off_usd ?? vetoBm.delta_pnl_vs_off_usd ?? 0);
            edgeEl.textContent = `${fmtUsd(vDelta, true)} MC P50 (Veto)`;
            edgeEl.className = `neon-eq-stat-val ${vDelta >= 0 ? 'text-pos' : 'text-neg'}`;
        }
        if (vetoBm && trigBm) {
            const tDelta = Number(trigBm.delta_mc_p50_vs_off_usd ?? trigBm.delta_pnl_vs_off_usd ?? 0);
            setText(
                'neon-cs-edge-sub',
                `Veto P(Win) ${vetoBm.mc_win_prob_pct ?? 0}% vs Raw Top-25: ${fmtUsd(tDelta, true)} (${trigBm.mc_win_prob_pct ?? 0}% P(Win), ${trigBm.fee_drag_pct}% fee drag)`
            );
        }

        renderModeBenchmarks(benchmarks);
        renderFleetStrip(payload.fleet_summaries);
        renderPatternsTable(payload.patterns);
        renderTop5WinRateChart(payload.patterns, payload);
        syncControls();
        if (csState.alertsEnabled) {
            checkTier1HighProbPatternAlerts(payload);
        }
    }

    /**
     * Renders a compact D3.js horizontal bar chart beneath the candlestick table showing
     * the 512-bar win rate percentage of the top 5 most frequently detected patterns.
     */
    function renderTop5WinRateChart(patterns, payload) {
        const host = document.getElementById('neon-cs-top5-chart');
        const tooltipEl = document.getElementById('neon-cs-top5-tooltip');
        if (!host) return;

        if (typeof window.d3 === 'undefined') {
            host.innerHTML = '<div class="neon-ai-empty-state">D3.js library unavailable for win-rate bar chart.</div>';
            return;
        }

        const list = Array.isArray(patterns) ? patterns : [];
        const top5 = [...list]
            .filter((p) => Number(p.occurrences_512 || 0) > 0)
            .sort((a, b) => {
                const diffOcc = Number(b.occurrences_512 || 0) - Number(a.occurrences_512 || 0);
                if (diffOcc !== 0) return diffOcc;
                const diffWr = Number(b.forward_3bar_hit_rate_pct || 0) - Number(a.forward_3bar_hit_rate_pct || 0);
                if (diffWr !== 0) return diffWr;
                return Number(a.rank || 99) - Number(b.rank || 99);
            })
            .slice(0, 5);

        const sym = (payload && payload.selected_symbol) || csState.symbol;
        const tf = (payload && payload.interval) || csState.interval;

        if (!top5.length) {
            setText('neon-cs-top5-chart-meta', `${sym} · ${tf} · No detected pattern samples in 512-bar window`);
            host.innerHTML = '<div class="neon-ai-empty-state">No patterns detected in the 512-bar lookback window.</div>';
            return;
        }

        const totalOcc = top5.reduce((acc, p) => acc + Number(p.occurrences_512 || 0), 0);
        setText(
            'neon-cs-top5-chart-meta',
            `${sym} · ${tf} · Top 5 frequency leader set (${totalOcc} total hits in 512 bars) · Dashed line = 50% breakeven`
        );

        const d3 = window.d3;
        const containerWidth = Math.max(320, Math.floor(host.clientWidth || 720));
        top5LastWidth = containerWidth;

        const isCompact = containerWidth < 540;
        const margin = {
            top: 12,
            right: isCompact ? 82 : 108,
            bottom: 26,
            left: isCompact ? 132 : 186,
        };
        const barSlot = 31;
        const innerHeight = top5.length * barSlot;
        const height = innerHeight + margin.top + margin.bottom;
        const innerWidth = Math.max(120, containerWidth - margin.left - margin.right);

        d3.select(host).selectAll('*').remove();

        const svg = d3
            .select(host)
            .append('svg')
            .attr('viewBox', `0 0 ${containerWidth} ${height}`)
            .attr('width', containerWidth)
            .attr('height', height);

        const g = svg.append('g').attr('transform', `translate(${margin.left},${margin.top})`);

        const x = d3.scaleLinear().domain([0, 100]).range([0, innerWidth]);
        const y = d3
            .scaleBand()
            .domain(top5.map((d) => d.name))
            .range([0, innerHeight])
            .padding(0.32);

        // Subtle vertical gridlines (0, 25, 50, 75, 100%)
        const xTicks = [0, 25, 50, 75, 100];
        g.append('g')
            .attr('class', 'neon-cs-d3-grid')
            .selectAll('line')
            .data(xTicks)
            .join('line')
            .attr('x1', (d) => x(d))
            .attr('x2', (d) => x(d))
            .attr('y1', 0)
            .attr('y2', innerHeight)
            .attr('stroke', (d) => (d === 50 ? 'rgba(148, 163, 184, 0.55)' : 'rgba(148, 163, 184, 0.12)'))
            .attr('stroke-width', (d) => (d === 50 ? 1.25 : 1))
            .attr('stroke-dasharray', (d) => (d === 50 ? '4,3' : '2,3'));

        // Background track per bar
        g.selectAll('.neon-cs-d3-track')
            .data(top5)
            .join('rect')
            .attr('class', 'neon-cs-d3-track')
            .attr('x', 0)
            .attr('y', (d) => y(d.name))
            .attr('width', innerWidth)
            .attr('height', y.bandwidth())
            .attr('rx', 3)
            .attr('fill', 'rgba(148, 163, 184, 0.08)');

        const barColor = (d) => {
            const wr = Number(d.forward_3bar_hit_rate_pct || 0);
            if (wr >= 55) return '#3fb950';
            if (wr < 45) return '#f85149';
            return '#d29922';
        };

        const biasDotColor = (bias) => {
            if (bias === 'BULLISH') return '#3fb950';
            if (bias === 'BEARISH') return '#f85149';
            return '#d29922';
        };

        const hideTooltip = () => {
            if (tooltipEl) {
                tooltipEl.classList.remove('is-visible');
                tooltipEl.setAttribute('aria-hidden', 'true');
            }
        };

        const showTooltip = (event, d) => {
            if (!tooltipEl) return;
            const wr = Number(d.forward_3bar_hit_rate_pct || 0).toFixed(1);
            const conf = Number(d.confidence_score || 0).toFixed(1);
            const atr = Number(d.avg_3bar_move_atr || 0);
            const atrSign = atr >= 0 ? '+' : '';
            const biasCls = d.bias === 'BULLISH' ? 'text-pos' : d.bias === 'BEARISH' ? 'text-neg' : 'text-amber';

            tooltipEl.innerHTML = `
                <div class="neon-cs-d3-tt-title">${escapeHtml(d.name)}</div>
                <div class="neon-cs-d3-tt-row"><span>Bias</span><strong class="${biasCls}">${escapeHtml(d.bias)}</strong></div>
                <div class="neon-cs-d3-tt-row"><span>512-Bar Detections</span><strong>${Number(d.occurrences_512 || 0)}×</strong></div>
                <div class="neon-cs-d3-tt-row"><span>3-Bar Win Rate</span><strong>${wr}%</strong></div>
                <div class="neon-cs-d3-tt-row"><span>Confidence Score</span><strong>${conf} (${escapeHtml(d.confidence_tier || 'N/A')})</strong></div>
                <div class="neon-cs-d3-tt-row"><span>Avg 3-Bar Move</span><strong>${atrSign}${atr} ATR</strong></div>
            `;

            const shellRect = host.parentElement.getBoundingClientRect();
            const rawX = event.clientX - shellRect.left + 12;
            const rawY = event.clientY - shellRect.top - 10;
            const maxLeft = Math.max(8, shellRect.width - 235);
            tooltipEl.style.left = `${Math.min(maxLeft, Math.max(8, rawX))}px`;
            tooltipEl.style.top = `${Math.max(4, rawY)}px`;
            tooltipEl.classList.add('is-visible');
            tooltipEl.setAttribute('aria-hidden', 'false');
        };

        // Win-rate bars
        const bars = g
            .selectAll('.neon-cs-d3-bar')
            .data(top5)
            .join('rect')
            .attr('class', 'neon-cs-d3-bar')
            .attr('x', 0)
            .attr('y', (d) => y(d.name))
            .attr('height', y.bandwidth())
            .attr('rx', 3)
            .attr('fill', barColor)
            .attr('width', 0)
            .on('mouseenter', showTooltip)
            .on('mousemove', showTooltip)
            .on('mouseleave', hideTooltip);

        bars.transition()
            .duration(420)
            .ease(d3.easeCubicOut)
            .attr('width', (d) => Math.max(2, x(Math.min(100, Math.max(0, Number(d.forward_3bar_hit_rate_pct || 0))))));

        // Left Y-axis pattern labels with directional bias indicator dot
        const yLabels = g
            .selectAll('.neon-cs-d3-ygroup')
            .data(top5)
            .join('g')
            .attr('class', 'neon-cs-d3-ygroup')
            .attr('transform', (d) => `translate(0,${y(d.name) + y.bandwidth() / 2})`);

        yLabels
            .append('circle')
            .attr('cx', -12)
            .attr('cy', 0)
            .attr('r', 3.2)
            .attr('fill', (d) => biasDotColor(d.bias));

        const maxChars = isCompact ? 16 : 24;
        yLabels
            .append('text')
            .attr('class', 'neon-cs-d3-ylabel')
            .attr('x', -20)
            .attr('dy', '0.35em')
            .attr('text-anchor', 'end')
            .text((d) => {
                const name = String(d.name || '');
                return name.length > maxChars ? `${name.slice(0, maxChars - 1)}…` : name;
            });

        // Right-side value labels: "62.5% (24×)"
        g.selectAll('.neon-cs-d3-vallabel')
            .data(top5)
            .join('text')
            .attr('class', 'neon-cs-d3-vallabel')
            .attr('x', innerWidth + 8)
            .attr('y', (d) => y(d.name) + y.bandwidth() / 2)
            .attr('dy', '0.35em')
            .attr('fill', barColor)
            .text((d) => `${Number(d.forward_3bar_hit_rate_pct || 0).toFixed(1)}% (${Number(d.occurrences_512 || 0)}×)`);

        // X-axis bottom percentage labels
        const xAxis = d3
            .axisBottom(x)
            .tickValues(xTicks)
            .tickSize(4)
            .tickFormat((d) => `${d}%`);

        g.append('g')
            .attr('class', 'neon-cs-d3-axis')
            .attr('transform', `translate(0,${innerHeight})`)
            .call(xAxis);

        // Attach ResizeObserver once so switching into the NEON tab or resizing redraws cleanly
        if (!top5ResizeObserver && typeof window.ResizeObserver !== 'undefined') {
            top5ResizeObserver = new window.ResizeObserver(() => {
                const w = Math.floor(host.clientWidth || 0);
                if (w > 120 && Math.abs(w - top5LastWidth) >= 12 && csState.data && csState.data.patterns) {
                    if (top5ResizeRaf) cancelAnimationFrame(top5ResizeRaf);
                    top5ResizeRaf = requestAnimationFrame(() => {
                        renderTop5WinRateChart(csState.data.patterns, csState.data);
                    });
                }
            });
            top5ResizeObserver.observe(host);
        }
    }

    async function loadNeonCandlesticks(opts) {
        if (opts && typeof opts === 'object') {
            if (opts.symbol) csState.symbol = String(opts.symbol).toUpperCase();
            if (opts.interval) csState.interval = String(opts.interval).toLowerCase();
            if (opts.mode) csState.mode = String(opts.mode).toUpperCase();
        }
        const silent = Boolean(opts && opts.silent);
        const btn = document.getElementById('neon-cs-scan-btn');
        if (btn && !silent) {
            btn.disabled = true;
            btn.textContent = 'Scanning...';
        }
        csState.loading = true;
        syncControls();

        try {
            const sim = typeof window.getLatestNeonWinSimulation === 'function' ? window.getLatestNeonWinSimulation() : null;
            const params = new URLSearchParams({
                symbol: csState.symbol,
                interval: csState.interval,
                mode: csState.mode,
                scenario: (sim && sim.scenario) || 'REALISTIC_LIVE_FRICTION',
                initial_equity: String((sim && sim.initial_equity_usd) || 1000),
                horizon_days: String((sim && sim.horizon_days) || 90),
                seed: String((sim && sim.seed) || 20261121),
                include_benchmarks: 'true',
            });
            const resp = await axios.get(`/api/neon/candlesticks?${params.toString()}`, { timeout: 15000 });
            if (resp.data && resp.data.success && resp.data.candlesticks) {
                renderCandlestickPanel(resp.data.candlesticks);
            } else {
                throw new Error((resp.data && resp.data.error) || 'Candlestick scan failed.');
            }
        } catch (err) {
            console.warn('NEON Candlestick Engine error:', err);
            if (typeof window.showKronosToast === 'function') {
                window.showKronosToast('Top 25 Candlestick scan failed.', 'error');
            }
        } finally {
            csState.loading = false;
            if (btn) {
                btn.disabled = false;
                btn.textContent = 'Scan Candles';
            }
            syncControls();
        }
    }

    function setNeonCandlestickSymbol(sym) {
        loadNeonCandlesticks({ symbol: sym });
    }

    function setNeonCandlestickInterval(tf) {
        loadNeonCandlesticks({ interval: tf });
    }

    function setNeonCandlestickFilter(filterKey) {
        csState.filter = filterKey || 'ALL';
        syncControls();
        if (csState.data && csState.data.patterns) {
            renderPatternsTable(csState.data.patterns);
        }
    }

    function setNeonCandlestickMode(mode, skipWinSimTrigger) {
        const norm = mode === 'VETO_CONFIRM' ? 'VETO_CONFIRM' : mode === 'DIRECT_TRIGGER' ? 'DIRECT_TRIGGER' : 'OFF';
        csState.mode = norm;
        syncControls();
        if (csState.data && csState.data.mode_benchmarks) {
            renderModeBenchmarks(csState.data.mode_benchmarks);
        }
        if (!skipWinSimTrigger && typeof window.runNeonWinSimulationUI === 'function') {
            window.runNeonWinSimulationUI({ candlestickMode: norm });
        }
    }

    function syncCandlestickFromWinSim(sim) {
        if (!sim) return;
        if (sim.candlestick_mode && sim.candlestick_mode !== csState.mode) {
            csState.mode = sim.candlestick_mode;
            syncControls();
            if (csState.data && csState.data.mode_benchmarks) {
                renderModeBenchmarks(csState.data.mode_benchmarks);
            }
        }
    }

    function escapeCsvCell(value) {
        if (value === null || value === undefined) return '';
        let str = String(value);
        // Prevent CSV formula injection on non-numeric text starting with =, @, tab, or CR
        if (typeof value === 'string' && /^[=@\t\r]/.test(str)) {
            str = `'${str}`;
        }
        if (/[",\r\n]/.test(str)) {
            return `"${str.replace(/"/g, '""')}"`;
        }
        return str;
    }

    function toCsvRow(cells) {
        return cells.map(escapeCsvCell).join(',');
    }

    /**
     * Builds an RFC 4180 CSV string containing the 512-bar Top 25 candlestick pattern backtest
     * metrics, the 3-mode A/B decision benchmark comparison, and the Core Tier-1 fleet summary.
     */
    function buildNeonCandlesticksCsv(payload, filterKey) {
        if (!payload || !Array.isArray(payload.patterns) || !payload.patterns.length) {
            return null;
        }

        const activeFilter = filterKey || csState.filter || 'ALL';
        const sym = payload.selected_symbol || csState.symbol || 'BTCUSDT';
        const tf = payload.interval || csState.interval || '1h';
        const mode = csState.mode || 'OFF';
        const summary = payload.selected_summary || {};
        const barsAnalyzed = summary.bars_analyzed || 512;
        const exportedAtUtc = new Date().toISOString();

        const filteredPatterns = payload.patterns.filter((p) => {
            if (activeFilter === 'ACTIVE') return p.detected_recently;
            if (activeFilter === 'BULLISH') return p.bias === 'BULLISH';
            if (activeFilter === 'BEARISH') return p.bias === 'BEARISH';
            if (activeFilter === 'INDECISION') return p.bias === 'INDECISION';
            if (activeFilter === 'TIER_1') return p.tier === 'TIER_1_CORE';
            return true;
        });

        // Fall back to all 25 patterns if the active UI filter yields zero rows
        const patternList = filteredPatterns.length ? filteredPatterns : payload.patterns;
        const usedFallbackAll = filteredPatterns.length === 0 && activeFilter !== 'ALL';

        const sortedPatterns = [...patternList].sort((a, b) => {
            if (a.detected_recently !== b.detected_recently) return a.detected_recently ? -1 : 1;
            if (a.detected_recently && b.detected_recently) {
                return Math.abs(b.active_score) - Math.abs(a.active_score);
            }
            return a.rank - b.rank;
        });

        const lines = [];

        // Section 1: 512-Bar Candlestick Pattern Backtest Results
        lines.push(
            toCsvRow([
                'Symbol',
                'Interval',
                'Bars_Analyzed',
                'Active_Decision_Mode',
                'Filter_Applied',
                'Rank',
                'Pattern_ID',
                'Pattern_Name',
                'Bias',
                'Family',
                'Tier',
                'Detected_Recently_5Bars',
                'Bars_Ago',
                'Active_Score',
                'Latest_Vol_Ratio',
                'Latest_Body_ATR',
                'Occurrences_512',
                'Avg_Rel_Volume',
                'Forward_3Bar_Hit_Rate_Pct',
                'Avg_3Bar_Move_ATR',
                'Confidence_Score',
                'Confidence_Tier',
                'NEON_Gate_Role',
                'Description',
                'Exported_At_UTC',
            ])
        );

        for (const p of sortedPatterns) {
            lines.push(
                toCsvRow([
                    sym,
                    tf,
                    barsAnalyzed,
                    mode,
                    usedFallbackAll ? 'ALL (Filter Empty Fallback)' : activeFilter,
                    p.rank ?? '',
                    p.id ?? '',
                    p.name ?? '',
                    p.bias ?? '',
                    p.family ?? '',
                    p.tier ?? '',
                    p.detected_recently ? 'TRUE' : 'FALSE',
                    p.bars_ago !== null && p.bars_ago !== undefined ? p.bars_ago : '',
                    p.active_score ?? 0,
                    p.latest_vol_ratio !== null && p.latest_vol_ratio !== undefined ? p.latest_vol_ratio : '',
                    p.latest_body_atr !== null && p.latest_body_atr !== undefined ? p.latest_body_atr : '',
                    p.occurrences_512 ?? 0,
                    p.avg_rel_volume ?? 0,
                    p.forward_3bar_hit_rate_pct ?? 0,
                    p.avg_3bar_move_atr ?? 0,
                    p.confidence_score ?? 0,
                    p.confidence_tier ?? 'NO_SAMPLE',
                    p.neon_role ?? '',
                    p.description ?? '',
                    exportedAtUtc,
                ])
            );
        }

        // Section 2: 3-Mode Empirical A/B Backtest Comparison (Binance VIP0 Friction)
        const benchmarks = Array.isArray(payload.mode_benchmarks) ? payload.mode_benchmarks : [];
        if (benchmarks.length) {
            lines.push('');
            lines.push(toCsvRow(['SECTION', '3-MODE CANDLESTICK A/B BACKTEST BENCHMARKS (IDENTICAL SEED · BINANCE VIP0 FRICTION)']));
            lines.push(
                toCsvRow([
                    'Mode',
                    'Recommended',
                    'MC_P50_PnL_USD',
                    'Delta_MC_P50_vs_Off_USD',
                    'MC_Win_Prob_Pct',
                    'Hero_Win_Rate_Pct',
                    'Profit_Factor',
                    'Fee_Drag_Pct',
                    'Fee_Bps',
                    'Slippage_Bps',
                    'Trades',
                    'MC_Median_DD_Pct',
                    'Calibration_Score_Pct',
                    'Role_Summary',
                ])
            );

            for (const b of benchmarks) {
                lines.push(
                    toCsvRow([
                        b.mode ?? '',
                        b.recommended ? 'TRUE' : 'FALSE',
                        b.mc_p50_pnl_usd ?? b.net_pnl_usd ?? 0,
                        b.delta_mc_p50_vs_off_usd ?? b.delta_pnl_vs_off_usd ?? 0,
                        b.mc_win_prob_pct ?? 0,
                        b.win_rate_pct ?? 0,
                        b.profit_factor ?? 0,
                        b.fee_drag_pct ?? 0,
                        b.fee_bps ?? 0,
                        b.slippage_bps ?? 0,
                        b.trades ?? 0,
                        b.mc_median_dd_pct ?? b.max_drawdown_pct ?? 0,
                        b.calibration_score_pct ?? 0,
                        b.role_summary ?? '',
                    ])
                );
            }
        }

        // Section 3: Core Tier-1 Universe Snapshot
        const fleet = Array.isArray(payload.fleet_summaries) ? payload.fleet_summaries : [];
        if (fleet.length) {
            lines.push('');
            lines.push(toCsvRow(['SECTION', 'CORE TIER-1 UNIVERSE LIVE CANDLE SUMMARY']));
            lines.push(
                toCsvRow([
                    'Symbol',
                    'Interval',
                    'Last_Close',
                    'ATR_14_Pct',
                    'Rel_Volume_SMA20',
                    'Composite_Score',
                    'Bias_Label',
                    'Gate_Action',
                    'Gate_Reason',
                    'Top_Pattern',
                    'Top_Pattern_Bias',
                    'Bullish_Active',
                    'Bearish_Active',
                    'Indecision_Active',
                ])
            );

            for (const f of fleet) {
                lines.push(
                    toCsvRow([
                        f.symbol ?? '',
                        f.interval || tf,
                        f.last_close ?? 0,
                        f.atr_14_pct ?? 0,
                        f.rel_volume ?? 1,
                        f.composite_score ?? 0,
                        f.bias_label ?? '',
                        f.gate_action ?? '',
                        f.gate_reason ?? '',
                        f.top_pattern_name ?? 'None',
                        f.top_pattern_bias ?? 'NONE',
                        f.bullish_active_count ?? 0,
                        f.bearish_active_count ?? 0,
                        f.indecision_active_count ?? 0,
                    ])
                );
            }
        }

        return {
            csv: `\uFEFF${lines.join('\r\n')}`,
            patternCount: sortedPatterns.length,
            benchmarkCount: benchmarks.length,
            usedFallbackAll,
            symbol: sym,
            interval: tf,
            mode,
        };
    }

    function exportNeonCandlesticksCsv() {
        if (!csState.data || !Array.isArray(csState.data.patterns) || !csState.data.patterns.length) {
            if (typeof window.showKronosToast === 'function') {
                window.showKronosToast('Run a candlestick scan first before exporting CSV results.', 'info');
            }
            return false;
        }

        const built = buildNeonCandlesticksCsv(csState.data, csState.filter);
        if (!built) return false;

        const now = new Date();
        const pad2 = (n) => String(n).padStart(2, '0');
        const stamp = `${now.getUTCFullYear()}${pad2(now.getUTCMonth() + 1)}${pad2(now.getUTCDate())}_${pad2(now.getUTCHours())}${pad2(now.getUTCMinutes())}${pad2(now.getUTCSeconds())}Z`;
        const safeSym = String(built.symbol).replace(/[^A-Z0-9_-]/gi, '');
        const safeTf = String(built.interval).replace(/[^a-z0-9_-]/gi, '');
        const safeMode = String(built.mode).toLowerCase().replace(/[^a-z0-9_-]/gi, '');
        const filename = `neon_candlestick_backtest_${safeSym}_${safeTf}_${safeMode}_${stamp}.csv`;

        try {
            const blob = new Blob([built.csv], { type: 'text/csv;charset=utf-8;' });
            const url = URL.createObjectURL(blob);
            const a = document.createElement('a');
            a.href = url;
            a.download = filename;
            a.style.display = 'none';
            document.body.appendChild(a);
            a.click();
            document.body.removeChild(a);
            setTimeout(() => {
                try {
                    URL.revokeObjectURL(url);
                } catch (_) {
                    // Ignore revoke cleanup errors
                }
            }, 1500);

            if (typeof window.showKronosToast === 'function') {
                const extra = built.benchmarkCount > 0 ? ` + ${built.benchmarkCount} A/B benchmarks` : '';
                const fallbackNote = built.usedFallbackAll ? ' (filter empty, exported all 25)' : '';
                window.showKronosToast(
                    `Exported ${built.patternCount} candlestick backtest rows${extra} (${built.symbol} ${built.interval})${fallbackNote}.`,
                    'success'
                );
            }
            return true;
        } catch (err) {
            console.warn('Candlestick CSV export failed:', err);
            if (typeof window.showKronosToast === 'function') {
                window.showKronosToast('Failed to export candlestick backtest CSV.', 'error');
            }
            return false;
        }
    }

    document.addEventListener('DOMContentLoaded', () => {
        const savedEnabled = readSavedAlertsPref();
        if (savedEnabled) {
            const hasGranted = typeof window.Notification === 'undefined' || window.Notification.permission === 'granted';
            if (hasGranted) {
                csState.alertsEnabled = true;
                startAlertPolling();
            } else {
                csState.alertsEnabled = false;
                saveAlertsPref(false);
            }
        }
        syncControls();
    });

    window.loadNeonCandlesticks = loadNeonCandlesticks;
    window.setNeonCandlestickSymbol = setNeonCandlestickSymbol;
    window.setNeonCandlestickInterval = setNeonCandlestickInterval;
    window.setNeonCandlestickFilter = setNeonCandlestickFilter;
    window.setNeonCandlestickMode = setNeonCandlestickMode;
    window.syncCandlestickFromWinSim = syncCandlestickFromWinSim;
    window.toggleNeonPatternAlerts = toggleNeonPatternAlerts;
    window.triggerNeonPatternNotification = triggerPatternNotification;
    window.renderNeonTop5WinRateChart = renderTop5WinRateChart;
    window.buildNeonCandlesticksCsv = buildNeonCandlesticksCsv;
    window.exportNeonCandlesticksCsv = exportNeonCandlesticksCsv;
})();
