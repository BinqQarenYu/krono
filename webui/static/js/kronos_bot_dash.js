/**
 * webui/static/js/kronos_bot_dash.js — Dedicated 1-to-1 Controller for the Pure Kronos-AI Dashboard.
 *
 * Guarantees:
 * - Zero fake/hard-coded metrics, zero synthetic fallback candles, zero HVN/BOT-07 coupling.
 * - Single-flight polling + AbortController cancellation on symbol switch + symbol match check.
 * - Pauses all timers/polling when leaving the Neural Forecaster view.
 * - Layered canvas rendering (static candles + real p10-p90 cone + bracket vs RAF crosshair).
 * - Signal-derived confirmation-gated paper order execution.
 */

(function () {
    'use strict';

    const kbState = {
        visible: false,
        activeSymbol: 'BTCUSDT',
        activeTab: 'positions',
        showSamplePaths: true,
        showBracket: true,
        botState: null,
        symbolDetail: null,
        replayData: null,
        heartbeatTimer: null,
        clockTimer: null,
        stateAbort: null,
        detailAbort: null,
        stateInFlight: false,
        detailInFlight: false,
        nextCloseSec: 0,
        lastCrosshair: null,
        rafPending: false,
        resizeObserver: null,
        layoutMeta: null,
        yZoom: 1.0,
        yPanFrac: 0.0,
        xZoom: 1.0,
        xPanSlots: 0.0,
        dragMode: null,
        dragStartX: 0,
        dragStartY: 0,
        dragStartZoom: 1.0,
        dragStartPan: 0.0,
        dragStartXZoom: 1.0,
        dragStartXPan: 0.0,
        staticRafPending: false,
    };

    function $(id) {
        return document.getElementById(id);
    }

    function notify(type, msg) {
        if (typeof window.showStatus === 'function') {
            window.showStatus(type, msg);
        } else {
            console.log(`[KronosBot:${type}]`, msg);
        }
    }

    function fmtNum(val, decimals = 2) {
        const n = Number(val);
        if (!Number.isFinite(n)) return '--';
        if (Math.abs(n) > 0 && Math.abs(n) < 0.01) return n.toFixed(6);
        if (Math.abs(n) > 0 && Math.abs(n) < 1) return n.toFixed(4);
        return n.toLocaleString(undefined, { minimumFractionDigits: decimals, maximumFractionDigits: decimals });
    }

    function fmtPct(frac, digits = 2) {
        const n = Number(frac);
        if (!Number.isFinite(n)) return '--';
        const pct = n * 100;
        return `${pct >= 0 ? '+' : ''}${pct.toFixed(digits)}%`;
    }

    function fmtTimer(sec) {
        const s = Math.max(0, Math.floor(sec));
        const m = Math.floor(s / 60);
        const r = s % 60;
        return `${String(m).padStart(2, '0')}:${String(r).padStart(2, '0')}`;
    }

    // -------------------------------------------------------------------------
    // Lifecycle: Start on view enter, pause cleanly on view exit
    // -------------------------------------------------------------------------
    window.enterPureKronosDash = function () {
        kbState.visible = true;
        bindEventsOnce();
        fetchBotState();
        fetchSymbolDetail(kbState.activeSymbol);

        if (kbState.heartbeatTimer) clearInterval(kbState.heartbeatTimer);
        kbState.heartbeatTimer = setInterval(() => {
            if (kbState.visible) fetchBotState();
        }, 5000);

        if (kbState.clockTimer) clearInterval(kbState.clockTimer);
        kbState.clockTimer = setInterval(() => {
            if (!kbState.visible) return;
            if (kbState.nextCloseSec > 0) kbState.nextCloseSec--;
            const el = $('kb-next-close');
            if (el) el.textContent = `Next 1h close: ${fmtTimer(kbState.nextCloseSec)}`;
        }, 1000);
    };

    window.leavePureKronosDash = function () {
        kbState.visible = false;
        if (kbState.heartbeatTimer) { clearInterval(kbState.heartbeatTimer); kbState.heartbeatTimer = null; }
        if (kbState.clockTimer) { clearInterval(kbState.clockTimer); kbState.clockTimer = null; }
        if (kbState.stateAbort) { kbState.stateAbort.abort(); kbState.stateAbort = null; }
        if (kbState.detailAbort) { kbState.detailAbort.abort(); kbState.detailAbort = null; }
    };

    window.selectPureKronosSymbol = function (symbol) {
        const clean = String(symbol || 'BTCUSDT').toUpperCase().trim();
        kbState.activeSymbol = clean;
        kbState.replayData = null;
        renderWatchlist();
        fetchSymbolDetail(clean);
    };

    // -------------------------------------------------------------------------
    // API Calls (Single-Flight + Cancellation)
    // -------------------------------------------------------------------------
    async function fetchBotState() {
        if (kbState.stateInFlight) return;
        kbState.stateInFlight = true;
        kbState.stateAbort = new AbortController();
        try {
            const res = await fetch('/api/kronos-bot/state', { signal: kbState.stateAbort.signal });
            const data = await res.json();
            if (data && data.success && data.state) {
                kbState.botState = data.state;
                kbState.nextCloseSec = Number(data.state.next_candle_close_sec || 0);
                renderCommandBar();
                renderWatchlist();
                renderActiveTab();
                syncKnobsOnce(data.state.config);
            }
        } catch (err) {
            if (err.name !== 'AbortError') {
                const pill = $('kb-state-pill');
                if (pill) {
                    pill.className = 'kb-state-pill state-danger';
                    pill.innerHTML = '<span class="kb-dot"></span> BACKEND UNREACHABLE';
                }
            }
        } finally {
            kbState.stateInFlight = false;
        }
    }

    async function fetchSymbolDetail(symbol) {
        const reqSym = String(symbol || kbState.activeSymbol).toUpperCase();
        if (kbState.detailAbort) kbState.detailAbort.abort();
        kbState.detailAbort = new AbortController();
        kbState.detailInFlight = true;
        setChartOverlay('loading', `Loading closed 1h Binance Futures candles for ${reqSym}...`);
        try {
            const res = await fetch(`/api/kronos-bot/symbol/${encodeURIComponent(reqSym)}`, {
                signal: kbState.detailAbort.signal,
            });
            const data = await res.json();
            // Drop stale responses if user switched symbol while in flight
            if (reqSym !== kbState.activeSymbol) return;
            if (!res.ok || !data.success) {
                kbState.symbolDetail = data;
                renderHeroCard();
                setChartOverlay('error', data.error || `Failed to load closed candles for ${reqSym}.`);
                return;
            }
            kbState.symbolDetail = data;
            setChartOverlay('hidden', '');
            renderHeroCard();
            renderStaticChartLayer();
        } catch (err) {
            if (err.name !== 'AbortError') {
                setChartOverlay('error', `Network error loading ${reqSym}: ${err.message}`);
            }
        } finally {
            kbState.detailInFlight = false;
        }
    }

    // -------------------------------------------------------------------------
    // Controls & Actions (Zero Dead Clicks)
    // -------------------------------------------------------------------------
    window.kbStartLivePaper = async function () {
        const btn = $('kb-btn-start-live-paper');
        if (btn) { btn.disabled = true; btn.textContent = 'Starting Bot...'; }
        try {
            notify('info', 'Starting Pure Kronos Live Paper Bot (loading Two-Stage models + scanning live Binance Futures)...');
            const res = await fetch('/api/kronos-bot/control', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ action: 'start_live_paper' }),
            });
            const data = await res.json();
            if (!res.ok || !data.success) {
                notify('error', data.error || 'Could not start live paper bot.');
                return;
            }
            kbState.botState = data.state;
            kbState.replayData = null;
            notify('success', 'Pure Kronos Live Paper Bot is ACTIVE (hourly auto-scan + 15s live mark monitor).');
            renderCommandBar();
            renderWatchlist();
            renderActiveTab();
            await fetchSymbolDetail(kbState.activeSymbol);
        } catch (err) {
            notify('error', `Start failed: ${err.message}`);
        } finally {
            if (btn) { btn.disabled = false; btn.textContent = '▶ Start Live Paper Bot'; }
        }
    };

    window.kbResetPaper = async function () {
        if (!window.confirm('Reset Pure Kronos PC Paper account cleanly to $200.00?')) return;
        try {
            const res = await fetch('/api/kronos-bot/control', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ action: 'reset_paper' }),
            });
            const data = await res.json();
            if (!res.ok || !data.success) {
                notify('error', data.error || 'Reset failed.');
                return;
            }
            kbState.botState = data.state;
            renderCommandBar();
            renderWatchlist();
            renderActiveTab();
            notify('success', 'Paper account reset to $200.00.');
        } catch (err) {
            notify('error', err.message);
        }
    };

    window.kbLoadModel = async function () {
        const mode = $('kb-model-mode')?.value || 'two_stage';
        const btn = $('kb-btn-load-model');
        if (btn) { btn.disabled = true; btn.textContent = 'Loading...'; }
        try {
            notify('info', `Loading real Pure Kronos weights (${mode})...`);
            const res = await fetch('/api/kronos-bot/load-model', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ model_mode: mode }),
            });
            const data = await res.json();
            if (!res.ok || !data.success) {
                notify('error', data.error || 'Model load failed.');
                return;
            }
            kbState.botState = data.state;
            notify('success', data.message || 'Model loaded.');
            renderCommandBar();
            renderWatchlist();
            renderActiveTab();
        } catch (err) {
            notify('error', `Model load error: ${err.message}`);
        } finally {
            if (btn) { btn.disabled = false; btn.textContent = 'Load Model'; }
        }
    };

    window.kbRunCycle = async function () {
        const btn = $('kb-btn-run-cycle');
        if (btn) { btn.disabled = true; btn.textContent = 'Running Kronos...'; }
        try {
            notify('info', 'Running Pure Kronos multi-path scan across watchlist...');
            const res = await fetch('/api/kronos-bot/cycle', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({}),
            });
            const data = await res.json();
            if (!res.ok || !data.success) {
                notify('error', data.error || 'Scan cycle failed.');
                return;
            }
            kbState.botState = data.state;
            kbState.replayData = null;
            notify('success', `Pure Kronos scan finished in ${(data.state.last_cycle_ms / 1000).toFixed(1)}s.`);
            renderCommandBar();
            renderWatchlist();
            renderActiveTab();
            await fetchSymbolDetail(kbState.activeSymbol);
        } catch (err) {
            notify('error', `Cycle error: ${err.message}`);
        } finally {
            if (btn) { btn.disabled = false; btn.textContent = 'Run Cycle Now'; }
        }
    };

    window.kbToggleAutoTrade = async function () {
        const cur = Boolean(kbState.botState && kbState.botState.auto_trade);
        try {
            const res = await fetch('/api/kronos-bot/control', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ action: 'auto_trade', enabled: !cur }),
            });
            const data = await res.json();
            if (!res.ok || !data.success) {
                notify('error', data.error || 'Failed to toggle auto-trade.');
                return;
            }
            kbState.botState = data.state;
            renderCommandBar();
            renderActiveTab();
            notify('success', `Hourly Auto-Trade ${!cur ? 'ENABLED' : 'PAUSED'}.`);
        } catch (err) {
            notify('error', err.message);
        }
    };

    window.kbFlattenAll = async function () {
        const openCount = kbState.botState?.account?.open_slots || 0;
        if (openCount === 0) {
            notify('info', 'No open Pure Kronos paper positions to flatten.');
            return;
        }
        if (!window.confirm(`Flatten all ${openCount} active Pure Kronos paper position(s) at current mark?`)) return;
        try {
            const res = await fetch('/api/kronos-bot/control', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ action: 'flatten' }),
            });
            const data = await res.json();
            if (!res.ok || !data.success) {
                notify('error', data.error || 'Flatten failed.');
                return;
            }
            kbState.botState = data.state;
            notify('success', `Flattened ${data.closed_count} position(s).`);
            renderCommandBar();
            renderWatchlist();
            renderActiveTab();
            fetchSymbolDetail(kbState.activeSymbol);
        } catch (err) {
            notify('error', err.message);
        }
    };

    window.kbExecutePaperTicket = async function () {
        const ev = kbState.symbolDetail?.evaluation;
        if (!ev || !ev.qualified || ev.provenance !== 'NEURAL' || ev.stale) {
            notify('error', 'Order blocked: requires a fresh, qualified NEURAL Kronos signal.');
            return;
        }
        const ok = window.confirm(
            `Confirm Pure Kronos PAPER Ticket?\n\n` +
            `Symbol: ${ev.symbol}\n` +
            `Side: ${ev.direction} (derived from Kronos cone)\n` +
            `Entry: ${ev.entry_price}\n` +
            `Stop-Loss: ${ev.stop_loss}\n` +
            `Take-Profit: ${ev.take_profit}\n` +
            `P(dir): ${ev.p_dir} | Net EV: ${fmtPct(ev.first_passage?.ev_net_pct)} | R:R ${ev.rr_ratio}:1`
        );
        if (!ok) return;

        try {
            const res = await fetch('/api/kronos-bot/paper-order', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ symbol: ev.symbol }),
            });
            const data = await res.json();
            if (!res.ok || !data.success) {
                notify('error', data.error || 'Paper order rejected.');
                return;
            }
            kbState.botState = data.state;
            notify('success', data.message || 'Paper ticket executed.');
            renderCommandBar();
            renderWatchlist();
            renderActiveTab();
            fetchSymbolDetail(ev.symbol);
        } catch (err) {
            notify('error', err.message);
        }
    };

    window.kbApplyKnobs = async function () {
        const knobs = {
            model_mode: $('kb-knob-mode')?.value,
            horizon_bars: Number($('kb-knob-horizon')?.value || 12),
            stage_a_samples: Number($('kb-knob-samples')?.value || 16),
            stage_b_samples: Number($('kb-knob-samples')?.value || 16),
            temperature: Number($('kb-knob-temp')?.value || 0.85),
            min_consensus: $('kb-knob-pdir')?.value || '0.68',
            min_net_ev_pct: $('kb-knob-ev')?.value || '0.0050',
            min_rr_ratio: $('kb-knob-rr')?.value || '1.60',
        };
        try {
            const res = await fetch('/api/kronos-bot/control', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ action: 'knobs', knobs }),
            });
            const data = await res.json();
            if (!res.ok || !data.success) {
                notify('error', data.error || 'Failed to update knobs.');
                return;
            }
            kbState.botState = data.state;
            renderCommandBar();
            renderActiveTab();
            notify('success', 'Pure Kronos parameters updated.');
        } catch (err) {
            notify('error', err.message);
        }
    };

    window.kbRunReplay = async function () {
        const startDate = $('kb-replay-date')?.value;
        if (!startDate) {
            notify('error', 'Select a historical UTC date/time first.');
            return;
        }
        const btn = $('kb-btn-replay');
        if (btn) { btn.disabled = true; btn.textContent = 'Replaying...'; }
        try {
            const res = await fetch('/api/kronos-bot/replay', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ symbol: kbState.activeSymbol, start_date: startDate }),
            });
            const data = await res.json();
            if (!res.ok || !data.success) {
                notify('error', data.error || 'Replay failed.');
                return;
            }
            kbState.replayData = data;
            const summary = $('kb-replay-summary');
            if (summary) {
                summary.textContent =
                    `Replay @ ${data.decision_timestamp} UTC | Verdict: ${data.evaluation.direction} ` +
                    `(P=${data.evaluation.p_dir}, EV=${fmtPct(data.evaluation.first_passage?.ev_net_pct)}) | ` +
                    `Actuals inside p10-p90: ${data.actual_inside_p10_p90_count}/${data.actual_total_bars}`;
            }
            renderStaticChartLayer();
            notify('success', 'Historical causal replay rendered on main chart.');
        } catch (err) {
            notify('error', err.message);
        } finally {
            if (btn) { btn.disabled = false; btn.textContent = 'Run Causal Replay'; }
        }
    };

    window.kbClearReplay = function () {
        kbState.replayData = null;
        const summary = $('kb-replay-summary');
        if (summary) summary.textContent = '';
        renderStaticChartLayer();
    };

    window.kbSwitchTab = function (tabName) {
        kbState.activeTab = tabName;
        document.querySelectorAll('.kb-tab-btn').forEach(b => {
            b.classList.toggle('active', b.dataset.tab === tabName);
        });
        renderActiveTab();
    };

    window.kbToggleChartOpt = function (opt) {
        if (opt === 'paths') kbState.showSamplePaths = !kbState.showSamplePaths;
        if (opt === 'bracket') kbState.showBracket = !kbState.showBracket;
        const btn = $(opt === 'paths' ? 'kb-tog-paths' : 'kb-tog-bracket');
        if (btn) btn.style.opacity = (opt === 'paths' ? kbState.showSamplePaths : kbState.showBracket) ? '1' : '0.45';
        renderStaticChartLayer();
    };

    // -------------------------------------------------------------------------
    // Rendering: Zone 1 (Command Bar), Zone 2 (Watchlist), Zone 3 (Hero)
    // -------------------------------------------------------------------------
    let knobsSynced = false;
    function syncKnobsOnce(cfg) {
        if (knobsSynced || !cfg) return;
        knobsSynced = true;
        if ($('kb-model-mode')) $('kb-model-mode').value = cfg.model_mode || 'two_stage';
        if ($('kb-knob-mode')) $('kb-knob-mode').value = cfg.model_mode || 'two_stage';
        if ($('kb-knob-horizon')) $('kb-knob-horizon').value = cfg.horizon_bars;
        if ($('kb-knob-samples')) $('kb-knob-samples').value = cfg.stage_a_samples;
        if ($('kb-knob-temp')) $('kb-knob-temp').value = cfg.temperature;
        if ($('kb-knob-pdir')) $('kb-knob-pdir').value = cfg.min_consensus;
        if ($('kb-knob-ev')) $('kb-knob-ev').value = cfg.min_net_ev_pct;
        if ($('kb-knob-rr')) $('kb-knob-rr').value = cfg.min_rr_ratio;
    }

    function renderCommandBar() {
        const st = kbState.botState;
        if (!st) return;

        const pill = $('kb-state-pill');
        if (pill) {
            const clsMap = {
                ACTIVE_LIVE: 'state-active',
                ACTIVE_PAPER: 'state-active',
                READY_STANDBY: 'state-ready',
                UNLOADED_FLAT: 'state-warn',
                DAILY_HALTED: 'state-danger',
            };
            pill.className = `kb-state-pill ${clsMap[st.bot_state] || 'state-warn'}`;
            pill.innerHTML = `<span class="kb-dot"></span> ${st.bot_state.replace(/_/g, ' ')}`;
        }

        const loaded = st.model_status?.loaded_models || [];
        const modelChip = $('kb-model-chip');
        if (modelChip) {
            modelChip.textContent = loaded.length
                ? loaded.map(m => `${m.name} (${m.params} · ${m.device})`).join(' + ')
                : (st.warmup_in_progress ? 'Warming up Kronos weights...' : 'No Model Loaded (Fail-Closed FLAT)');
        }

        const eqChip = $('kb-equity-chip');
        if (eqChip && st.account) {
            eqChip.textContent = `${st.execution_mode} · $${st.account.equity_usd} · Slots ${st.account.open_slots}/${st.account.max_slots}`;
        }

        const autoBtn = $('kb-btn-autotrade');
        if (autoBtn) {
            autoBtn.textContent = st.auto_trade ? 'Auto-Trade: ON' : 'Auto-Trade: OFF';
            autoBtn.className = st.auto_trade ? 'kb-btn kb-btn-success' : 'kb-btn';
        }

        const cycleBtn = $('kb-btn-run-cycle');
        if (cycleBtn) {
            const anyLoaded = Boolean(st.model_status?.any_loaded);
            cycleBtn.disabled = !anyLoaded || st.cycle_running;
            cycleBtn.title = anyLoaded ? 'Run multi-path Kronos scan across watchlist' : 'Load a Kronos model first';
        }
    }

    function renderWatchlist() {
        const host = $('kb-watchlist-body');
        if (!host) return;
        const rows = kbState.botState?.watchlist || [];
        if (!rows.length) {
            host.innerHTML = '<div style="padding:16px;color:#64748b;font-size:12px;">Awaiting bot state...</div>';
            return;
        }
        host.innerHTML = rows.map((r, idx) => {
            const isAct = r.symbol === kbState.activeSymbol;
            const dirCls = r.direction === 'LONG' ? 'kb-badge-long' : (r.direction === 'SHORT' ? 'kb-badge-short' : 'kb-badge-flat');
            let statusBadge = `<span class="kb-badge kb-badge-veto">${r.veto_reason}</span>`;
            if (r.in_position) statusBadge = '<span class="kb-badge kb-badge-pos">IN POS</span>';
            else if (r.qualified) statusBadge = `<span class="kb-badge kb-badge-qual">#${idx + 1} QUALIFIED</span>`;

            return `
                <div class="kb-wl-row ${isAct ? 'active' : ''}" onclick="selectPureKronosSymbol('${r.symbol}')">
                    <div>
                        <div class="kb-wl-sym kb-mono">${r.symbol.replace('USDT', '')}</div>
                        <div class="kb-mono" style="font-size:10px;color:#64748b;">$${fmtNum(r.spot_price)}</div>
                    </div>
                    <div class="kb-wl-metrics kb-mono">
                        <div>P(dir) ${Number(r.p_dir || 0).toFixed(2)} · P(TP) ${Number(r.p_tp || 0).toFixed(2)}</div>
                        <div>EV ${fmtPct(r.ev_net_pct)} · R:R ${Number(r.rr_ratio || 0).toFixed(2)}</div>
                    </div>
                    <div style="display:flex;flex-direction:column;align-items:flex-end;gap:4px;">
                        <span class="kb-badge ${dirCls}">${r.direction}</span>
                        ${statusBadge}
                    </div>
                </div>
            `;
        }).join('');
    }

    function renderHeroCard() {
        const det = kbState.symbolDetail;
        const ev = det?.evaluation;
        const sym = kbState.activeSymbol;

        const titleEl = $('kb-hero-title');
        if (titleEl) {
            const lastBar = det?.last_closed_bar_utc ? `Last closed 1h: ${det.last_closed_bar_utc} UTC` : 'No closed bar loaded';
            titleEl.textContent = `${sym} · ${lastBar}`;
        }

        const verdictEl = $('kb-hero-verdict');
        const provEl = $('kb-hero-provenance');
        const orderBtn = $('kb-btn-paper-ticket');

        if (!ev) {
            if (verdictEl) { verdictEl.className = 'kb-badge kb-badge-flat'; verdictEl.textContent = 'IDLE · AWAITING SCAN'; }
            if (provEl) provEl.textContent = 'Provenance: UNLOADED / IDLE';
            ['kb-val-pdir', 'kb-val-ptp', 'kb-val-ev', 'kb-val-rr', 'kb-val-disp', 'kb-val-age'].forEach(id => {
                if ($(id)) $(id).textContent = '--';
            });
            if ($('kb-gates-row')) $('kb-gates-row').innerHTML = '<span class="kb-gate-pill">Load Kronos model &amp; run scan cycle to evaluate 6 gates</span>';
            if (orderBtn) {
                orderBtn.disabled = true;
                orderBtn.title = 'Run a Pure Kronos scan cycle first';
            }
            return;
        }

        const dirCls = ev.qualified
            ? (ev.direction === 'LONG' ? 'kb-badge-long' : 'kb-badge-short')
            : 'kb-badge-flat';
        if (verdictEl) {
            verdictEl.className = `kb-badge ${dirCls}`;
            verdictEl.textContent = ev.qualified ? `QUALIFIED ${ev.direction}` : `NO TRADE (${ev.veto_reason})`;
        }

        if (provEl) {
            const models = (ev.model_ids || []).join(' + ') || 'none';
            const staleTag = ev.stale ? ' · STALE' : '';
            provEl.textContent = `Source: ${ev.provenance} (${models})${staleTag}`;
            provEl.style.color = ev.provenance === 'NEURAL' && !ev.stale ? '#34d399' : '#fbbf24';
        }

        if ($('kb-val-pdir')) $('kb-val-pdir').textContent = `${(Number(ev.p_dir) * 100).toFixed(1)}% (${ev.direction})`;
        if ($('kb-val-ptp')) {
            const fp = ev.first_passage;
            $('kb-val-ptp').textContent = fp ? `${(Number(fp.p_tp) * 100).toFixed(0)}% / ${(Number(fp.p_sl) * 100).toFixed(0)}%` : '--';
        }
        if ($('kb-val-ev')) {
            const evVal = ev.first_passage ? Number(ev.first_passage.ev_net_pct) : 0;
            $('kb-val-ev').textContent = ev.first_passage ? fmtPct(evVal) : '--';
            $('kb-val-ev').style.color = evVal > 0 ? '#34d399' : '#f87171';
        }
        if ($('kb-val-rr')) $('kb-val-rr').textContent = `${Number(ev.rr_ratio || 0).toFixed(2)}:1`;
        if ($('kb-val-disp')) $('kb-val-disp').textContent = Number(ev.dispersion_ratio || 0).toFixed(2);
        if ($('kb-val-age')) {
            $('kb-val-age').textContent = `${ev.age_sec}s / ${ev.ttl_sec}s`;
            $('kb-val-age').style.color = ev.stale ? '#f87171' : (ev.age_sec > ev.ttl_sec * 0.7 ? '#fbbf24' : '#34d399');
        }

        const gatesEl = $('kb-gates-row');
        if (gatesEl) {
            gatesEl.innerHTML = (ev.gates || []).map(g => `
                <span class="kb-gate-pill ${g.passed ? 'pass' : 'fail'}" title="${g.detail}">
                    ${g.passed ? '✓' : '✕'} ${g.name}
                </span>
            `).join('');
        }

        if (orderBtn) {
            const canExec = Boolean(ev.qualified && ev.provenance === 'NEURAL' && !ev.stale);
            orderBtn.disabled = !canExec;
            orderBtn.textContent = canExec
                ? `Execute Paper ${ev.direction} Ticket (${ev.symbol})`
                : `Paper Ticket Blocked (${ev.stale ? 'STALE' : ev.veto_reason})`;
            orderBtn.title = canExec
                ? `Entry ${ev.entry_price} | SL ${ev.stop_loss} | TP ${ev.take_profit}`
                : `Blocked: ${ev.stale ? 'Signal expired past TTL' : ev.veto_reason}`;
        }
    }

    // -------------------------------------------------------------------------
    // Rendering: Zone 4 Layered Canvas (Real Candles + Real Quantile Cone + Bracket)
    // -------------------------------------------------------------------------
    function setChartOverlay(state, message) {
        const el = $('kb-chart-overlay');
        if (!el) return;
        if (state === 'hidden') {
            el.classList.remove('visible');
            el.textContent = '';
        } else {
            el.classList.add('visible');
            el.innerHTML = `<div style="font-weight:700;color:${state === 'error' ? '#f87171' : '#38bdf8'};">${state.toUpperCase()}</div><div>${message}</div>`;
        }
    }

    function renderStaticChartLayer() {
        const canvas = $('kb-canvas-static');
        const host = $('kb-canvas-host');
        if (!canvas || !host) return;

        const dpr = window.devicePixelRatio || 1;
        const w = host.clientWidth || 760;
        const h = host.clientHeight || 360;
        canvas.width = Math.floor(w * dpr);
        canvas.height = Math.floor(h * dpr);

        const ctx = canvas.getContext('2d');
        ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
        ctx.clearRect(0, 0, w, h);

        const activeSource = kbState.replayData
            ? {
                candles: kbState.replayData.historical_candles || [],
                actuals: kbState.replayData.actual_candles || [],
                ev: kbState.replayData.evaluation,
            }
            : {
                candles: kbState.symbolDetail?.candles || [],
                actuals: [],
                ev: kbState.symbolDetail?.evaluation,
            };

        const candles = activeSource.candles.slice(-84);
        const ev = activeSource.ev;
        const cone = (ev && Array.isArray(ev.cone)) ? ev.cone : [];
        const actuals = activeSource.actuals || [];

        if (!candles.length) {
            setChartOverlay('empty', 'No closed candles available for this symbol.');
            return;
        }

        const padL = 12, padR = 74, padT = 18, padB = 26;
        const chartW = Math.max(100, w - padL - padR);
        const chartH = Math.max(100, h - padT - padB);
        const horizonCount = Math.max(cone.length, actuals.length, 12);
        const totalSlots = candles.length + horizonCount + 2;
        const xZoom = Math.max(0.35, Math.min(8.0, kbState.xZoom || 1.0));
        const stepX = (chartW / totalSlots) * xZoom;

        // Compute strict price bounds across real candles, real cone, actuals, and bracket
        let minP = Infinity, maxP = -Infinity;
        candles.forEach(c => { if (c.low < minP) minP = c.low; if (c.high > maxP) maxP = c.high; });
        cone.forEach(pt => {
            const lo = Number(pt.p10), hi = Number(pt.p90);
            if (lo < minP) minP = lo;
            if (hi > maxP) maxP = hi;
        });
        actuals.forEach(c => { if (c.low < minP) minP = c.low; if (c.high > maxP) maxP = c.high; });
        if (kbState.showBracket && ev && ev.direction !== 'FLAT') {
            [ev.entry_price, ev.stop_loss, ev.take_profit].forEach(v => {
                const n = Number(v);
                if (n > 0) { if (n < minP) minP = n; if (n > maxP) maxP = n; }
            });
        }
        const baseSpan = Math.max(maxP - minP, minP * 0.004) * 1.16;
        const baseMid = (maxP + minP) * 0.5;
        const yZoom = Math.max(0.15, Math.min(12.0, kbState.yZoom || 1.0));
        const zoomedSpan = baseSpan / yZoom;
        const panOffset = (kbState.yPanFrac || 0) * zoomedSpan;
        minP = baseMid - zoomedSpan * 0.5 + panOffset;
        maxP = baseMid + zoomedSpan * 0.5 + panOffset;

        const yOf = (price) => padT + ((maxP - price) / (maxP - minP)) * chartH;
        const xOf = (idx) => (padL + chartW) - (totalSlots - (idx + 0.5) - (kbState.xPanSlots || 0)) * stepX;

        kbState.layoutMeta = { padL, padR, padT, padB, chartW, chartH, minP, maxP, stepX, totalSlots, candles, cone, w, h };

        // Grid + right price axis
        ctx.strokeStyle = 'rgba(30, 41, 59, 0.7)';
        ctx.lineWidth = 1;
        ctx.font = '10.5px JetBrains Mono, monospace';
        ctx.fillStyle = '#64748b';
        ctx.textAlign = 'left';
        for (let i = 0; i <= 5; i++) {
            const p = minP + ((maxP - minP) * i) / 5;
            const y = yOf(p);
            ctx.beginPath();
            ctx.moveTo(padL, y);
            ctx.lineTo(padL + chartW, y);
            ctx.stroke();
            ctx.fillText(fmtNum(p, 2), padL + chartW + 6, y + 3);
        }

        // Clip chart content strictly to plot region so zoomed/panned bars never bleed over axes
        ctx.save();
        ctx.beginPath();
        ctx.rect(padL, padT, chartW, chartH);
        ctx.clip();

        // Divider between historical closed bars and forecast horizon
        const splitX = xOf(candles.length - 0.5);
        ctx.save();
        ctx.strokeStyle = 'rgba(148, 163, 184, 0.35)';
        ctx.setLineDash([4, 4]);
        ctx.beginPath();
        ctx.moveTo(splitX, padT);
        ctx.lineTo(splitX, padT + chartH);
        ctx.stroke();
        ctx.restore();

        // Draw real closed candlesticks
        const bodyW = Math.max(2, stepX * 0.62);
        candles.forEach((c, i) => {
            const x = xOf(i);
            const up = c.close >= c.open;
            const col = up ? '#10b981' : '#f43f5e';
            ctx.strokeStyle = col;
            ctx.fillStyle = col;
            ctx.beginPath();
            ctx.moveTo(x, yOf(c.high));
            ctx.lineTo(x, yOf(c.low));
            ctx.stroke();
            const top = yOf(Math.max(c.open, c.close));
            const bot = yOf(Math.min(c.open, c.close));
            ctx.fillRect(x - bodyW / 2, top, bodyW, Math.max(1.5, bot - top));
        });

        // Draw REAL Kronos multi-path quantile cone (p10-p90 outer, p25-p75 inner, p50 median)
        if (cone.length > 0) {
            const lastX = xOf(candles.length - 1);
            const lastY = yOf(candles[candles.length - 1].close);

            // Outer p10-p90 polygon
            ctx.beginPath();
            ctx.moveTo(lastX, lastY);
            cone.forEach((pt, i) => ctx.lineTo(xOf(candles.length + i), yOf(Number(pt.p90))));
            for (let i = cone.length - 1; i >= 0; i--) ctx.lineTo(xOf(candles.length + i), yOf(Number(cone[i].p10)));
            ctx.closePath();
            ctx.fillStyle = 'rgba(56, 189, 248, 0.14)';
            ctx.fill();

            // Inner p25-p75 polygon
            ctx.beginPath();
            ctx.moveTo(lastX, lastY);
            cone.forEach((pt, i) => ctx.lineTo(xOf(candles.length + i), yOf(Number(pt.p75))));
            for (let i = cone.length - 1; i >= 0; i--) ctx.lineTo(xOf(candles.length + i), yOf(Number(cone[i].p25)));
            ctx.closePath();
            ctx.fillStyle = 'rgba(56, 189, 248, 0.24)';
            ctx.fill();

            // Individual sampled paths (real Kronos rollouts)
            if (kbState.showSamplePaths && ev && Array.isArray(ev.sample_close_paths)) {
                ctx.strokeStyle = 'rgba(250, 204, 21, 0.24)';
                ctx.lineWidth = 1;
                ev.sample_close_paths.forEach(path => {
                    ctx.beginPath();
                    ctx.moveTo(lastX, lastY);
                    path.forEach((p, i) => ctx.lineTo(xOf(candles.length + i), yOf(Number(p))));
                    ctx.stroke();
                });
            }

            // Bold p50 median line
            ctx.strokeStyle = '#38bdf8';
            ctx.lineWidth = 2.2;
            ctx.beginPath();
            ctx.moveTo(lastX, lastY);
            cone.forEach((pt, i) => ctx.lineTo(xOf(candles.length + i), yOf(Number(pt.p50))));
            ctx.stroke();

            // Horizon H vertical time-stop line
            const endX = xOf(candles.length + cone.length - 1);
            ctx.save();
            ctx.strokeStyle = 'rgba(250, 204, 21, 0.45)';
            ctx.setLineDash([3, 3]);
            ctx.beginPath();
            ctx.moveTo(endX, padT);
            ctx.lineTo(endX, padT + chartH);
            ctx.stroke();
            ctx.fillStyle = '#facc15';
            ctx.fillText(`H+${cone.length}`, endX - 12, padT + 11);
            ctx.restore();
        }

        // In Replay Mode: overlay actual realized candles on top of the cone
        if (actuals.length > 0) {
            actuals.forEach((c, i) => {
                const x = xOf(candles.length + i);
                ctx.strokeStyle = '#f59e0b';
                ctx.fillStyle = c.close >= c.open ? 'rgba(245, 158, 11, 0.85)' : 'rgba(234, 88, 12, 0.85)';
                ctx.beginPath();
                ctx.moveTo(x, yOf(c.high));
                ctx.lineTo(x, yOf(c.low));
                ctx.stroke();
                const top = yOf(Math.max(c.open, c.close));
                const bot = yOf(Math.min(c.open, c.close));
                ctx.fillRect(x - bodyW / 2, top, bodyW, Math.max(2, bot - top));
            });
        }

        // Draw Cone-Derived Bracket (Entry / TP / SL)
        if (kbState.showBracket && ev && ev.direction !== 'FLAT' && Number(ev.entry_price) > 0) {
            const startX = xOf(candles.length - 1);
            const endX = padL + chartW;
            const drawLevel = (price, color, label) => {
                const y = yOf(Number(price));
                ctx.save();
                ctx.strokeStyle = color;
                ctx.lineWidth = 1.3;
                ctx.setLineDash([5, 3]);
                ctx.beginPath();
                ctx.moveTo(startX, y);
                ctx.lineTo(endX, y);
                ctx.stroke();
                ctx.fillStyle = color;
                ctx.fillText(`${label} ${fmtNum(price, 2)}`, startX + 6, y - 4);
                ctx.restore();
            };
            drawLevel(ev.take_profit, '#34d399', 'TP');
            drawLevel(ev.entry_price, '#cbd5e1', 'ENTRY');
            drawLevel(ev.stop_loss, '#fb7185', 'SL');
        }
        ctx.restore();

        // Bottom Time Axis (TradingView-style adaptive candle timestamps)
        const barSec = candles.length >= 2 && candles[candles.length - 1].time && candles[candles.length - 2].time
            ? Math.max(60, candles[candles.length - 1].time - candles[candles.length - 2].time)
            : 3600;
        const lastCandleTime = candles[candles.length - 1].time || Math.floor(Date.now() / 1000);
        const timeOfIdx = (idx) => {
            if (idx >= 0 && idx < candles.length && candles[idx].time) return candles[idx].time;
            return lastCandleTime + (idx - (candles.length - 1)) * barSec;
        };
        const fmtAxisTime = (epochSec, includeDate) => {
            const d = new Date(epochSec * 1000);
            const mm = String(d.getMonth() + 1).padStart(2, '0');
            const dd = String(d.getDate()).padStart(2, '0');
            const hh = String(d.getHours()).padStart(2, '0');
            const mi = String(d.getMinutes()).padStart(2, '0');
            return includeDate ? `${mm}-${dd} ${hh}:${mi}` : `${hh}:${mi}`;
        };

        ctx.save();
        ctx.strokeStyle = 'rgba(51, 65, 85, 0.75)';
        ctx.lineWidth = 1;
        ctx.beginPath();
        ctx.moveTo(padL, padT + chartH);
        ctx.lineTo(padL + chartW, padT + chartH);
        ctx.stroke();

        ctx.font = '10px JetBrains Mono, monospace';
        ctx.fillStyle = '#64748b';
        ctx.textAlign = 'center';
        const minTickPx = 78;
        const tickStride = Math.max(1, Math.ceil(minTickPx / Math.max(1, stepX)));
        let prevDay = -1;
        for (let idx = 0; idx < totalSlots; idx += tickStride) {
            const x = xOf(idx);
            if (x < padL + 24 || x > padL + chartW - 24) continue;
            const tSec = timeOfIdx(idx);
            const dayNum = new Date(tSec * 1000).getDate();
            const showDate = (prevDay === -1 || dayNum !== prevDay);
            prevDay = dayNum;
            ctx.beginPath();
            ctx.moveTo(x, padT + chartH);
            ctx.lineTo(x, padT + chartH + 4);
            ctx.stroke();
            ctx.fillStyle = idx >= candles.length ? '#38bdf8' : '#64748b';
            ctx.fillText(fmtAxisTime(tSec, showDate), x, padT + chartH + 16);
        }
        ctx.restore();
    }

    function renderCrosshairLayer() {
        kbState.rafPending = false;
        const canvas = $('kb-canvas-crosshair');
        const meta = kbState.layoutMeta;
        if (!canvas || !meta) return;

        const dpr = window.devicePixelRatio || 1;
        if (canvas.width !== Math.floor(meta.w * dpr) || canvas.height !== Math.floor(meta.h * dpr)) {
            canvas.width = Math.floor(meta.w * dpr);
            canvas.height = Math.floor(meta.h * dpr);
        }
        const ctx = canvas.getContext('2d');
        ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
        ctx.clearRect(0, 0, meta.w, meta.h);

        const pos = kbState.lastCrosshair;
        if (!pos) return;
        const { padL, padT, chartW, chartH, minP, maxP } = meta;
        if (pos.x < padL || pos.x > padL + chartW || pos.y < padT || pos.y > padT + chartH) return;

        ctx.strokeStyle = 'rgba(148, 163, 184, 0.45)';
        ctx.lineWidth = 1;
        ctx.setLineDash([3, 3]);
        ctx.beginPath();
        ctx.moveTo(pos.x, padT);
        ctx.lineTo(pos.x, padT + chartH);
        ctx.moveTo(padL, pos.y);
        ctx.lineTo(padL + chartW, pos.y);
        ctx.stroke();

        const price = maxP - ((pos.y - padT) / chartH) * (maxP - minP);
        ctx.fillStyle = '#1e293b';
        ctx.fillRect(padL + chartW + 2, pos.y - 9, 68, 18);
        ctx.fillStyle = '#f8fafc';
        ctx.font = '10.5px JetBrains Mono, monospace';
        ctx.textAlign = 'left';
        ctx.fillText(fmtNum(price, 2), padL + chartW + 6, pos.y + 3);

        // Bottom time pill for hovered candle slot
        const { stepX, totalSlots, candles } = meta;
        if (candles && candles.length && stepX > 0) {
            const slotFloat = totalSlots - ((padL + chartW - pos.x) / stepX) + (kbState.xPanSlots || 0) - 0.5;
            const slotIdx = Math.round(slotFloat);
            const barSec = candles.length >= 2 && candles[candles.length - 1].time && candles[candles.length - 2].time
                ? Math.max(60, candles[candles.length - 1].time - candles[candles.length - 2].time)
                : 3600;
            const lastT = candles[candles.length - 1].time || Math.floor(Date.now() / 1000);
            const tSec = (slotIdx >= 0 && slotIdx < candles.length && candles[slotIdx].time)
                ? candles[slotIdx].time
                : lastT + (slotIdx - (candles.length - 1)) * barSec;
            const d = new Date(tSec * 1000);
            const label = `${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')} ${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`;
            const pillW = 82;
            const pillX = Math.max(padL, Math.min(padL + chartW - pillW, pos.x - pillW * 0.5));
            ctx.fillStyle = '#1e293b';
            ctx.fillRect(pillX, padT + chartH + 2, pillW, 18);
            ctx.fillStyle = '#f8fafc';
            ctx.font = '10px JetBrains Mono, monospace';
            ctx.textAlign = 'center';
            ctx.fillText(label, pillX + pillW * 0.5, padT + chartH + 14);
        }
    }

    // -------------------------------------------------------------------------
    // Rendering: Zone 5 Bottom 3-Tab Operational Drawer (Lazy-Rendered)
    // -------------------------------------------------------------------------
    function renderActiveTab() {
        const body = $('kb-drawer-body');
        if (!body || !kbState.botState) return;
        const st = kbState.botState;

        if (kbState.activeTab === 'positions') {
            const active = st.active_positions || [];
            const closed = st.closed_trades || [];
            const activeHtml = active.length
                ? `<table class="kb-table kb-mono">
                    <thead><tr><th>Symbol</th><th>Dir</th><th>Entry</th><th>Mark</th><th>SL / TP</th><th>Notional</th><th>uPnL</th><th>Status</th></tr></thead>
                    <tbody>${active.map(p => `
                        <tr>
                            <td><strong>${p.symbol}</strong></td>
                            <td><span class="kb-badge ${p.direction === 'LONG' ? 'kb-badge-long' : 'kb-badge-short'}">${p.direction}</span></td>
                            <td>${p.entry_price}</td>
                            <td>${p.last_mark_price}</td>
                            <td>${p.stop_loss} / ${p.take_profit}</td>
                            <td>$${p.notional_usd}</td>
                            <td style="color:${Number(p.unrealized_pnl_usd) >= 0 ? '#34d399' : '#f87171'};">$${p.unrealized_pnl_usd}</td>
                            <td>${p.last_alignment_note}</td>
                        </tr>`).join('')}
                    </tbody></table>`
                : '<div style="color:#64748b;font-size:12px;margin-bottom:10px;">No open Pure Kronos positions (0 / ' + st.account.max_slots + ' slots).</div>';

            const closedHtml = closed.length
                ? `<div style="font-size:11px;font-weight:700;color:#94a3b8;margin:10px 0 4px;">RECENT CLOSED PAPER TRADES</div>
                   <table class="kb-table kb-mono">
                    <thead><tr><th>Symbol</th><th>Dir</th><th>Entry -> Exit</th><th>Reason</th><th>Pred P(TP)</th><th>Fees</th><th>Net PnL</th></tr></thead>
                    <tbody>${closed.slice(0, 15).map(t => `
                        <tr>
                            <td>${t.symbol}</td>
                            <td>${t.direction}</td>
                            <td>${t.entry_price} → ${t.exit_price}</td>
                            <td>${t.exit_reason}</td>
                            <td>${t.p_tp_predicted}</td>
                            <td>$${t.fees_and_funding_usd}</td>
                            <td style="color:${Number(t.net_pnl_usd) >= 0 ? '#34d399' : '#f87171'};">$${t.net_pnl_usd}</td>
                        </tr>`).join('')}
                    </tbody></table>`
                : '<div style="color:#64748b;font-size:11.5px;">No closed trades recorded yet.</div>';

            body.innerHTML = activeHtml + closedHtml;
        } else if (kbState.activeTab === 'audit') {
            const logs = st.audit_log || [];
            body.innerHTML = logs.length
                ? logs.map(e => `
                    <div class="kb-audit-row kb-mono">
                        <span style="color:#64748b;min-width:145px;">${e.ts_utc}</span>
                        <span class="kb-badge kb-badge-flat" style="min-width:110px;text-align:center;">${e.type}</span>
                        <span style="color:#e2e8f0;">${e.message}</span>
                    </div>`).join('')
                : '<div style="color:#64748b;font-size:12px;">No audit events recorded yet.</div>';
        } else if (kbState.activeTab === 'lab') {
            const cal = st.calibration || {};
            const cfg = st.config || {};
            body.innerHTML = `
                <div class="kb-hero-stats" style="margin-bottom:12px;">
                    <div class="kb-stat-box"><div class="kb-stat-lbl">Closed Trades</div><div class="kb-stat-val kb-mono">${cal.trades_count || 0}</div></div>
                    <div class="kb-stat-box"><div class="kb-stat-lbl">Win Rate</div><div class="kb-stat-val kb-mono">${cal.win_rate_pct || '0.00'}%</div></div>
                    <div class="kb-stat-box"><div class="kb-stat-lbl">Profit Factor</div><div class="kb-stat-val kb-mono">${cal.profit_factor || '0.00'}</div></div>
                    <div class="kb-stat-box"><div class="kb-stat-lbl">Net PnL</div><div class="kb-stat-val kb-mono">$${cal.net_pnl_usd || '0.00'}</div></div>
                    <div class="kb-stat-box"><div class="kb-stat-lbl">Brier Score</div><div class="kb-stat-val kb-mono">${cal.brier_score ?? 'N/A'}</div></div>
                    <div class="kb-stat-box"><div class="kb-stat-lbl">Pred vs Real TP</div><div class="kb-stat-val kb-mono">${cal.avg_pred_p_tp} / ${cal.realized_tp_rate}</div></div>
                </div>
                <div style="display:flex;flex-wrap:wrap;gap:8px;align-items:flex-end;margin-bottom:12px;padding-bottom:10px;border-bottom:1px solid #1e293b;">
                    <div class="kb-field">
                        <label>Causal Replay Cutoff (UTC ISO)</label>
                        <input id="kb-replay-date" type="datetime-local" />
                    </div>
                    <button id="kb-btn-replay" class="kb-btn kb-btn-primary" onclick="kbRunReplay()">Run Causal Replay</button>
                    <button class="kb-btn" onclick="kbClearReplay()">Clear Replay</button>
                    <span id="kb-replay-summary" class="kb-mono" style="font-size:11px;color:#facc15;"></span>
                </div>
                <div class="kb-knobs-grid">
                    <div class="kb-field"><label>Model Mode</label>
                        <select id="kb-knob-mode">
                            <option value="two_stage" ${cfg.model_mode === 'two_stage' ? 'selected' : ''}>Two-Stage (Mini→Small)</option>
                            <option value="mini" ${cfg.model_mode === 'mini' ? 'selected' : ''}>Kronos-mini (4.1M)</option>
                            <option value="small" ${cfg.model_mode === 'small' ? 'selected' : ''}>Kronos-small (24.7M)</option>
                        </select>
                    </div>
                    <div class="kb-field"><label>Horizon (bars)</label><input id="kb-knob-horizon" type="number" min="4" max="48" value="${cfg.horizon_bars || 12}"></div>
                    <div class="kb-field"><label>Sample Paths (N)</label><input id="kb-knob-samples" type="number" min="8" max="64" value="${cfg.stage_a_samples || 16}"></div>
                    <div class="kb-field"><label>Temperature (T)</label><input id="kb-knob-temp" type="number" step="0.05" min="0.3" max="1.5" value="${cfg.temperature || 0.85}"></div>
                    <div class="kb-field"><label>Min P(dir)</label><input id="kb-knob-pdir" type="text" value="${cfg.min_consensus || '0.68'}"></div>
                    <div class="kb-field"><label>Min Net EV</label><input id="kb-knob-ev" type="text" value="${cfg.min_net_ev_pct || '0.0050'}"></div>
                    <div class="kb-field"><label>Min R:R</label><input id="kb-knob-rr" type="text" value="${cfg.min_rr_ratio || '1.60'}"></div>
                </div>
                <button class="kb-btn kb-btn-primary" onclick="kbApplyKnobs()">Apply Pure Kronos Knobs</button>
            `;
        }
    }

    // -------------------------------------------------------------------------
    // Bind Canvas Pointer & Resize Observers Once
    // -------------------------------------------------------------------------
    let eventsBound = false;
    function bindEventsOnce() {
        if (eventsBound) return;
        eventsBound = true;

        const scheduleStaticRender = () => {
            if (!kbState.staticRafPending) {
                kbState.staticRafPending = true;
                requestAnimationFrame(() => {
                    kbState.staticRafPending = false;
                    renderStaticChartLayer();
                    renderCrosshairLayer();
                });
            }
        };

        const host = $('kb-canvas-host');
        const cross = $('kb-canvas-crosshair');
        if (cross) {
            cross.addEventListener('mousedown', (e) => {
                if (!kbState.visible || !kbState.layoutMeta || e.button !== 0) return;
                const rect = cross.getBoundingClientRect();
                const mx = e.clientX - rect.left;
                const my = e.clientY - rect.top;
                const { padL, padT, chartW, chartH } = kbState.layoutMeta;
                kbState.dragStartX = e.clientX;
                kbState.dragStartY = e.clientY;
                kbState.dragStartZoom = kbState.yZoom || 1.0;
                kbState.dragStartPan = kbState.yPanFrac || 0.0;
                kbState.dragStartXZoom = kbState.xZoom || 1.0;
                kbState.dragStartXPan = kbState.xPanSlots || 0.0;
                if (mx >= padL + chartW) {
                    kbState.dragMode = 'yzoom';
                    cross.style.cursor = 'ns-resize';
                } else if (my >= padT + chartH) {
                    kbState.dragMode = 'xzoom';
                    cross.style.cursor = 'ew-resize';
                } else {
                    kbState.dragMode = 'pan';
                    cross.style.cursor = 'grabbing';
                }
                e.preventDefault();
            });

            window.addEventListener('mousemove', (e) => {
                if (!kbState.dragMode || !kbState.layoutMeta) return;
                const dx = e.clientX - kbState.dragStartX;
                const dy = e.clientY - kbState.dragStartY;
                if (kbState.dragMode === 'yzoom') {
                    // Drag UP zooms in vertically, drag DOWN zooms out
                    const factor = Math.exp(-dy * 0.008);
                    kbState.yZoom = Math.max(0.15, Math.min(12.0, kbState.dragStartZoom * factor));
                    scheduleStaticRender();
                } else if (kbState.dragMode === 'xzoom') {
                    // Drag RIGHT zooms in horizontally (wider candles), drag LEFT zooms out
                    const factor = Math.exp(dx * 0.006);
                    kbState.xZoom = Math.max(0.35, Math.min(8.0, kbState.dragStartXZoom * factor));
                    scheduleStaticRender();
                } else if (kbState.dragMode === 'pan') {
                    // TradingView style: drag left/right + up/down pans both axes smoothly
                    const chartH = Math.max(100, kbState.layoutMeta.chartH);
                    const stepX = Math.max(1, kbState.layoutMeta.stepX);
                    kbState.xPanSlots = kbState.dragStartXPan + (dx / stepX);
                    kbState.yPanFrac = kbState.dragStartPan + (dy / chartH);
                    scheduleStaticRender();
                }
            });

            window.addEventListener('mouseup', () => {
                if (!kbState.dragMode) return;
                kbState.dragMode = null;
                cross.style.cursor = 'crosshair';
            });

            cross.addEventListener('wheel', (e) => {
                if (!kbState.visible || !kbState.layoutMeta) return;
                const rect = cross.getBoundingClientRect();
                const mx = e.clientX - rect.left;
                const { padL, chartW } = kbState.layoutMeta;
                e.preventDefault();
                const factor = Math.exp(-e.deltaY * 0.0015);
                if (mx >= padL + chartW || e.shiftKey) {
                    // Vertical zoom on right price axis or Shift+Wheel
                    kbState.yZoom = Math.max(0.15, Math.min(12.0, (kbState.yZoom || 1.0) * factor));
                } else {
                    // Horizontal zoom anywhere on main chart or bottom axis (TradingView style)
                    kbState.xZoom = Math.max(0.35, Math.min(8.0, (kbState.xZoom || 1.0) * factor));
                }
                scheduleStaticRender();
            }, { passive: false });

            cross.addEventListener('dblclick', () => {
                if (!kbState.visible) return;
                kbState.xZoom = 1.0;
                kbState.xPanSlots = 0.0;
                kbState.yZoom = 1.0;
                kbState.yPanFrac = 0.0;
                scheduleStaticRender();
            });

            cross.addEventListener('mousemove', (e) => {
                if (!kbState.visible) return;
                const rect = cross.getBoundingClientRect();
                const mx = e.clientX - rect.left;
                const my = e.clientY - rect.top;
                if (!kbState.dragMode && kbState.layoutMeta) {
                    const { padL, padT, chartW, chartH } = kbState.layoutMeta;
                    if (mx >= padL + chartW) {
                        cross.style.cursor = 'ns-resize';
                    } else if (my >= padT + chartH) {
                        cross.style.cursor = 'ew-resize';
                    } else {
                        cross.style.cursor = 'crosshair';
                    }
                }
                kbState.lastCrosshair = { x: mx, y: my };
                if (!kbState.rafPending) {
                    kbState.rafPending = true;
                    requestAnimationFrame(renderCrosshairLayer);
                }
            });
            cross.addEventListener('mouseleave', () => {
                kbState.lastCrosshair = null;
                if (!kbState.rafPending) {
                    kbState.rafPending = true;
                    requestAnimationFrame(renderCrosshairLayer);
                }
            });
        }
        if (host && window.ResizeObserver) {
            kbState.resizeObserver = new ResizeObserver(() => {
                if (kbState.visible) requestAnimationFrame(renderStaticChartLayer);
            });
            kbState.resizeObserver.observe(host);
        }
    }
})();
