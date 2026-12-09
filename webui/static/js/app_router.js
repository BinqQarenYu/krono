// =====================================================================
// Global App Router, Clock, Toast & Binance Real-Time WebSocket Stream
// =====================================================================
let currentActiveView = 'dashboard';
let liveAutopilotActive = true;
let dashPortfolioViewMode = 'LIVE';
let currentAssetPrecision = 2;

const getAssetPrecisionConfig = (price) => window.KronosUI.getAssetPrecisionConfig(price);
const formatAssetPrice = (val, precision) =>
    window.KronosUI.formatAssetPrice(val, precision !== undefined ? precision : currentAssetPrecision);

window._neonActiveSymbols = new Set(['BTCUSDT', 'ETHUSDT', 'LINKUSDT']);

window.openNeonCandlesticks = function (symbol) {
    if (typeof switchAppView === 'function') {
        switchAppView('neon');
    }
    if (typeof window.setNeonCandlestickSymbol === 'function') {
        window.setNeonCandlestickSymbol(symbol);
    }
};

const resolveBotBadgeInfo = (item, symbol) => window.KronosUI.resolveBotBadgeInfo(item, symbol);
const renderBotTagBadge = (item, symbol) => window.KronosUI.renderBotTagBadge(item, symbol);
const renderBotAssetBadge = (symbol, item) => window.KronosUI.renderBotAssetBadge(symbol, item);

function switchAppView(viewName) {
    currentActiveView = viewName;
    document.querySelectorAll('.app-view').forEach(el => { el.style.display = 'none'; });
    document.querySelectorAll('.nav-tab').forEach(el => el.classList.remove('active'));

    if (viewName === 'swarm') {
        const target = document.getElementById('view-dashboard');
        const tab = document.getElementById('tab-swarm');
        if (target) target.style.display = 'block';
        if (tab) tab.classList.add('active');
        const swarmDeck = document.getElementById('swarmDeck');
        if (swarmDeck) {
            if (swarmDeck.classList.contains('collapsed')) {
                swarmDeck.classList.remove('collapsed');
                const btnCollapse = document.getElementById('btnCollapseSwarm');
                if (btnCollapse) btnCollapse.textContent = '[ - ] Collapse';
            }
            setTimeout(() => {
                if (typeof window.resizeSwarmCanvas === 'function') window.resizeSwarmCanvas();
                if (typeof window.resetSwarmView === 'function') window.resetSwarmView();
                swarmDeck.scrollIntoView({ behavior: 'smooth', block: 'start' });
            }, 50);
        }
        if (typeof loadMacroOverview === 'function') loadMacroOverview();
        return;
    }

    if (viewName !== 'forecaster' && typeof window.leavePureKronosDash === 'function') {
        window.leavePureKronosDash();
    }

    const target = document.getElementById(`view-${viewName}`);
    const tab = document.getElementById(`tab-${viewName}`);
    if (target) target.style.display = 'block';
    if (tab) tab.classList.add('active');

    if (viewName === 'forecaster') {
        setTimeout(() => {
            if (typeof window.enterPureKronosDash === 'function') {
                window.enterPureKronosDash();
            }
        }, 30);
    } else if (viewName === 'dashboard') {
        if (typeof loadMacroOverview === 'function') loadMacroOverview();
        setTimeout(() => {
            if (typeof window.resizeSwarmCanvas === 'function') window.resizeSwarmCanvas();
            if (typeof window.refreshYearlyMatrix === 'function') window.refreshYearlyMatrix(false);
        }, 50);
    } else if (viewName === 'bot') {
        if (typeof loadBotDashboard === 'function') loadBotDashboard();
    } else if (viewName === 'live') {
        if (typeof loadLiveDashboard === 'function') loadLiveDashboard();
    } else if (viewName === 'scalper') {
        if (typeof loadScalperPage === 'function') loadScalperPage();
    } else if (viewName === 'tiger') {
        if (typeof initTigerRadar === 'function') initTigerRadar();
        if (typeof fetchTigerRadarData === 'function') fetchTigerRadarData();
    } else if (viewName === 'neon') {
        if (typeof window.loadNeonStrategy === 'function') window.loadNeonStrategy();
        setTimeout(() => {
            if (typeof window.resizeNeonCandlestickChart === 'function') {
                window.resizeNeonCandlestickChart();
            }
        }, 100);
    }
}

function startLiveClock() {
    const tickClock = () => {
        const el = document.getElementById('topbar-clock');
        if (el) el.textContent = new Date().toISOString().replace('T', ' ').slice(0, 19) + ' UTC';
    };
    tickClock();
    if (window.KronosUI && window.KronosUI.registerPollTask) {
        window.KronosUI.registerPollTask('topbar-clock', tickClock, 1000);
    } else {
        setInterval(() => {
            if (!document.hidden) tickClock();
        }, 1000);
    }
}

function showStatus(type, message) {
    const container = document.getElementById('status-container');
    if (!container) return;
    const toast = document.createElement('div');
    toast.className = `status ${type}`;
    toast.style.boxShadow = '0 4px 12px rgba(0,0,0,0.4)';
    toast.style.marginBottom = '8px';
    toast.textContent = message;
    container.appendChild(toast);
    setTimeout(() => {
        toast.remove();
    }, 4000);
}

// Real-Time Binance Futures WebSocket Stream (Sub-Second Live Prices)
let binanceWs = null;
let binanceWsPrices = {};

function initBinanceWebSocket() {
    try {
        if (binanceWs) {
            try { binanceWs.close(); } catch (e) {}
        }
        const wsUrl = 'wss://fstream.binance.com/ws/!miniTicker@arr';
        binanceWs = new WebSocket(wsUrl);

        binanceWs.onopen = function () {
            console.log('⚡ Connected to Binance Futures Real-Time WebSocket stream');
            const wsPill = document.getElementById('topbar-ws-pill');
            if (wsPill) {
                wsPill.style.display = 'inline-flex';
                wsPill.innerHTML = '<span class="pulse-dot" style="background: #00E676;"></span> REALTIME STREAM';
                wsPill.style.borderColor = 'rgba(0, 230, 118, 0.4)';
                wsPill.style.color = '#00E676';
            }
        };

        binanceWs.onmessage = function (event) {
            try {
                const data = JSON.parse(event.data);
                if (Array.isArray(data)) {
                    handleBinanceMiniTickers(data);
                }
            } catch (err) {
                console.warn('Error handling WS message:', err);
            }
        };

        binanceWs.onerror = function (err) {
            console.warn('Binance WebSocket error:', err);
        };

        binanceWs.onclose = function () {
            console.warn('Binance WebSocket disconnected, reconnecting in 3s...');
            const wsPill = document.getElementById('topbar-ws-pill');
            if (wsPill) {
                wsPill.innerHTML = '<span class="pulse-dot" style="background: #f85149;"></span> WS RECONNECTING';
                wsPill.style.borderColor = 'rgba(248, 81, 73, 0.4)';
                wsPill.style.color = '#f85149';
            }
            setTimeout(initBinanceWebSocket, 3000);
        };
    } catch (e) {
        console.error('Failed to create Binance WebSocket:', e);
    }
}

function handleBinanceMiniTickers(tickers) {
    tickers.forEach(t => {
        const sym = t.s;
        const price = parseFloat(t.c);
        const open = parseFloat(t.o);
        binanceWsPrices[sym] = price;

        const priceCell = document.getElementById(`macro-price-${sym}`);
        if (priceCell) {
            const oldPrice = parseFloat(priceCell.getAttribute('data-price') || '0');
            if (price !== oldPrice) {
                priceCell.setAttribute('data-price', price);
                const prec = getAssetPrecisionConfig(price).precision;
                priceCell.textContent = formatAssetPrice(price, prec);
                priceCell.style.transition = 'color 0.2s';
                priceCell.style.color = price >= oldPrice ? '#3fb950' : '#f85149';
                setTimeout(() => { priceCell.style.color = ''; }, 500);
            }
        }

        const changeCell = document.getElementById(`macro-change-${sym}`);
        if (changeCell && open > 0) {
            const chgPct = ((price - open) / open) * 100;
            changeCell.textContent = `${chgPct >= 0 ? '+' : ''}${chgPct.toFixed(2)}%`;
            changeCell.style.color = chgPct >= 0 ? '#3fb950' : '#f85149';
        }

        const posRows = document.querySelectorAll(`tr[data-pos-symbol="${sym}"]`);
        posRows.forEach(row => {
            const entry = parseFloat(row.getAttribute('data-entry-price') || '0');
            const amt = parseFloat(row.getAttribute('data-pos-amt') || '0');
            const side = (row.getAttribute('data-side') || 'BUY').toUpperCase();
            const lev = parseFloat(row.getAttribute('data-leverage') || '1');
            const isLong = side === 'BUY' || side === 'LONG';

            if (entry > 0 && Math.abs(amt) > 0) {
                const notional = Math.abs(amt) * price;
                const pnl = isLong ? (price - entry) * Math.abs(amt) : (entry - price) * Math.abs(amt);
                const priceGain = isLong ? ((price - entry) / entry * 100) : ((entry - price) / entry * 100);
                const margin = lev > 0 ? notional / lev : notional;
                const netRoi = margin > 0 ? ((pnl - (notional * 0.0008)) / margin * 100) : 0;

                const markCell = row.querySelector('.pos-cell-mark');
                if (markCell) markCell.textContent = `$${formatAssetPrice(price, getAssetPrecisionConfig(price).precision)}`;

                const notionalCell = row.querySelector('.pos-cell-notional');
                if (notionalCell) notionalCell.textContent = `$${notional.toFixed(2)}`;

                const gainCell = row.querySelector('.pos-cell-pricegain');
                if (gainCell) {
                    gainCell.textContent = `${priceGain >= 0 ? '+' : ''}${priceGain.toFixed(2)}%`;
                    gainCell.style.color = priceGain >= 0 ? '#3fb950' : '#f85149';
                }

                const pnlCell = row.querySelector('.pos-cell-pnl');
                if (pnlCell) {
                    pnlCell.textContent = `${pnl >= 0 ? '+' : ''}$${pnl.toFixed(2)}`;
                    pnlCell.style.color = pnl >= 0 ? '#3fb950' : '#f85149';
                }

                const roiCell = row.querySelector('.pos-cell-netroi');
                if (roiCell) {
                    const badge = roiCell.querySelector('.badge-regime');
                    if (badge) {
                        badge.textContent = `${netRoi >= 0 ? '+' : ''}${netRoi.toFixed(2)}%`;
                        const col = netRoi >= 0 ? '#3fb950' : '#f85149';
                        badge.style.color = col;
                        badge.style.borderColor = col;
                        badge.style.background = netRoi >= 0 ? 'rgba(63, 185, 80, 0.12)' : 'rgba(248, 81, 73, 0.12)';
                    }
                }
            }
        });
    });
}

document.addEventListener('DOMContentLoaded', function () {
    startLiveClock();
    initBinanceWebSocket();
    if (typeof loadMacroOverview === 'function') loadMacroOverview();
    if (typeof loadBotDashboard === 'function') loadBotDashboard();
    if (typeof loadLiveDashboard === 'function') loadLiveDashboard();

    if (window._INITIAL_VIEW === 'scalper' || window.location.pathname.includes('/scalper') || window.location.hash === '#scalper') {
        setTimeout(() => { switchAppView('scalper'); }, 100);
    } else if (window._INITIAL_VIEW === 'tiger' || window.location.pathname.includes('/tiger') || window.location.hash === '#tiger') {
        setTimeout(() => { switchAppView('tiger'); }, 100);
    }

    const fastPoll = () => {
        if (currentActiveView === 'live') {
            if (typeof loadLiveDashboard === 'function') loadLiveDashboard();
        } else if (currentActiveView === 'bot') {
            if (typeof loadBotDashboard === 'function') loadBotDashboard();
        } else if (currentActiveView === 'scalper') {
            if (typeof loadScalperTelemetry === 'function') loadScalperTelemetry();
        } else if (currentActiveView === 'tiger') {
            if (typeof fetchTigerRadarData === 'function') fetchTigerRadarData();
        } else if (liveAutopilotActive) {
            if (typeof loadLiveDashboard === 'function') loadLiveDashboard();
        }
    };
    const macroPoll = () => {
        if (typeof loadMacroOverview === 'function') loadMacroOverview();
        if (typeof updateStormProtocolUI === 'function') updateStormProtocolUI();
        if (typeof updateAntiBloatUI === 'function') updateAntiBloatUI();
    };

    if (window.KronosUI && window.KronosUI.registerPollTask) {
        window.KronosUI.registerPollTask('terminal-fast', fastPoll, 3000);
        window.KronosUI.registerPollTask('terminal-macro', macroPoll, 5000);
    } else {
        setInterval(() => { if (!document.hidden) fastPoll(); }, 3000);
        setInterval(() => { if (!document.hidden) macroPoll(); }, 5000);
    }
});
