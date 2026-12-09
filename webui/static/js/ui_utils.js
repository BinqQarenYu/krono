/* ============================================================================
   KRONOS SHARED UI UTILITIES, BOT CATALOG & IN-APP CONFIRMATION MODAL
   Single source of truth for escaping, precision/currency formatting,
   unified bot badge rendering, and zero-native-dialog confirmations.
   ============================================================================ */

(function (global) {
  'use strict';

  function escapeHtml(str) {
    return String(str == null ? '' : str)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function getAssetPrecisionConfig(price) {
    if (!price || isNaN(price)) return { precision: 2, minMove: 0.01 };
    const p = Math.abs(Number(price));
    if (p < 0.0001) return { precision: 8, minMove: 0.00000001 };
    if (p < 0.01) return { precision: 7, minMove: 0.0000001 };
    if (p < 1.0) return { precision: 5, minMove: 0.00001 };
    if (p < 50.0) return { precision: 4, minMove: 0.0001 };
    return { precision: 2, minMove: 0.01 };
  }

  function formatAssetPrice(val, precision) {
    if (val === undefined || val === null || isNaN(val)) return '--';
    const dec = typeof precision === 'number' ? precision : getAssetPrecisionConfig(Number(val)).precision;
    return Number(val).toFixed(dec);
  }

  function fmtUsd(val, showSign) {
    const num = Number(val || 0);
    const sign = showSign ? (num > 0 ? '+' : num < 0 ? '-' : '') : num < 0 ? '-' : '';
    return `${sign}$${Math.abs(num).toLocaleString('en-US', {
      minimumFractionDigits: 2,
      maximumFractionDigits: 2,
    })}`;
  }

  function fmtPrice(val) {
    const n = Number(val || 0);
    if (n >= 1000) return `$${n.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
    if (n >= 1) return `$${n.toFixed(4)}`;
    return `$${n.toFixed(6)}`;
  }

  function fmtPriceSmart(val) {
    const n = Number(val);
    if (!Number.isFinite(n) || n <= 0) return '--';
    if (n >= 1000) return n.toFixed(2);
    if (n >= 10) return n.toFixed(3);
    return n.toFixed(4);
  }

  // Canonical Bot Catalog Styles & Aliases (hydrated dynamically from /api/bots/catalog)
  const BOT_BADGE_STYLES = {
    MACRO: { label: 'BOT-01 MACRO', icon: '🌐', color: '#c084fc', bg: 'rgba(163, 113, 247, 0.16)', border: 'rgba(163, 113, 247, 0.45)' },
    LIGHTNING: { label: 'BOT-02 LIGHTNING', icon: '⚡', color: '#38bdf8', bg: 'rgba(56, 189, 248, 0.16)', border: 'rgba(56, 189, 248, 0.48)' },
    STALKING_TIGER: { label: 'BOT-03 TIGER', icon: '🐅', color: '#f59e0b', bg: 'rgba(245, 158, 11, 0.16)', border: 'rgba(245, 158, 11, 0.48)' },
    NEON: { label: 'BOT-04 NEON', icon: '🤖', color: '#f472b6', bg: 'rgba(236, 72, 153, 0.16)', border: 'rgba(236, 72, 153, 0.50)' },
    CAPITAL_RECYCLER: { label: 'BOT-05 RECYCLER', icon: '♻️', color: '#2dd4bf', bg: 'rgba(45, 212, 191, 0.15)', border: 'rgba(45, 212, 191, 0.45)' },
    ALPHA_BRAIN: { label: 'BOT-06 ALPHA', icon: '🧠', color: '#34d399', bg: 'rgba(52, 211, 153, 0.16)', border: 'rgba(52, 211, 153, 0.48)' },
    HVN_ABSORPTION: { label: 'BOT-07 HVN-ABS', icon: '🧱', color: '#fb923c', bg: 'rgba(251, 146, 60, 0.16)', border: 'rgba(251, 146, 60, 0.48)' },
    KRONOS_AI: { label: 'BOT-08 KRONOS-AI', icon: '🔮', color: '#22d3ee', bg: 'rgba(34, 211, 238, 0.16)', border: 'rgba(34, 211, 238, 0.50)' },
  };

  const BOT_BADGE_ALIASES = {
    MACRO_STORM: 'MACRO',
    PAPER_BOT: 'MACRO',
    SCALP: 'LIGHTNING',
    APEX_SCALPER: 'LIGHTNING',
    SCALP_LIVE_AUDIT: 'LIGHTNING',
    TIGER: 'STALKING_TIGER',
    NEON_READONLY: 'NEON',
    NEON_LIVE_AUDIT: 'NEON',
    RECYCLER: 'CAPITAL_RECYCLER',
    ALPHA: 'ALPHA_BRAIN',
    HVN: 'HVN_ABSORPTION',
    PURE_KRONOS: 'KRONOS_AI',
    KRONOS: 'KRONOS_AI',
  };

  if (typeof fetch === 'function') {
    fetch('/api/bots/catalog')
      .then((r) => (r.ok ? r.json() : null))
      .then((cat) => {
        if (!cat || !Array.isArray(cat.bots)) return;
        cat.bots.forEach((b) => {
          const canon = String(b.canonicalId || '').trim().toUpperCase();
          if (!canon) return;
          BOT_BADGE_STYLES[canon] = {
            label: b.label || canon,
            icon: b.icon || '🛰️',
            color: b.color || '#a7f3d0',
            bg: b.bg || 'rgba(16, 185, 129, 0.16)',
            border: b.border || 'rgba(16, 185, 129, 0.48)',
          };
          (b.aliases || []).forEach((a) => {
            const ak = String(a || '').trim().toUpperCase();
            if (ak) BOT_BADGE_ALIASES[ak] = canon;
          });
        });
        if (cat.aliases && typeof cat.aliases === 'object') {
          Object.assign(BOT_BADGE_ALIASES, cat.aliases);
        }
      })
      .catch(() => {});
  }

  function resolveBotBadgeInfo(item, symbol) {
    const meta = item || {};
    const raw = String(meta.bot_id || meta.bot_tag || meta.trade_type || '').trim().toUpperCase();
    let botKey = raw;
    if (!botKey) {
      if (meta.is_neon) botKey = 'NEON';
      else if (meta.is_scalp) botKey = 'LIGHTNING';
      else if (meta.is_macro) botKey = 'MACRO';
      else if (global._currentActiveScalpSymbol && symbol === global._currentActiveScalpSymbol) botKey = 'LIGHTNING';
      else if (global._neonActiveSymbols && global._neonActiveSymbols.has(symbol)) botKey = 'NEON';
      else botKey = 'MACRO';
    } else if (BOT_BADGE_ALIASES[botKey]) {
      botKey = BOT_BADGE_ALIASES[botKey];
    }

    if (BOT_BADGE_STYLES[botKey]) {
      return { botKey, ...BOT_BADGE_STYLES[botKey], label: meta.bot_label || BOT_BADGE_STYLES[botKey].label };
    }
    return {
      botKey,
      label: meta.bot_label || botKey.replace(/_/g, '-'),
      icon: '🛰️',
      color: '#a7f3d0',
      bg: 'rgba(16, 185, 129, 0.16)',
      border: 'rgba(16, 185, 129, 0.48)',
    };
  }

  function renderBotTagBadge(item, symbol) {
    const b = resolveBotBadgeInfo(item, symbol);
    return `<span class="badge-bot-unified" style="background: ${b.bg}; color: ${b.color}; border: 1px solid ${b.border}; font-size: 10px; font-weight: 800; padding: 2px 7px; border-radius: 4px; letter-spacing: 0.4px; white-space: nowrap; display: inline-flex; align-items: center; gap: 4px;">${b.icon} ${escapeHtml(b.label)}</span>`;
  }

  function renderBotAssetBadge(symbol, item) {
    const b = resolveBotBadgeInfo(item, symbol);
    const symSafe = escapeHtml(symbol);
    const targetFn =
      b.botKey === 'KRONOS_AI'
        ? `switchAppView('forecaster')`
        : `window.openNeonCandlesticks('${symSafe}')`;
    const title =
      b.botKey === 'KRONOS_AI'
        ? 'Open Neural Forecaster (BOT-08 KRONOS-AI)'
        : 'Click to view Live Candlesticks & Brackets on NEON Dashboard';
    const clickAttr = `onclick="${targetFn}" title="${title}" style="cursor: pointer; display: inline-flex; align-items: center;"`;
    return `<span class="pos-sym-group" ${clickAttr}><strong class="pos-symbol" style="color: ${b.color}; font-weight: 800; text-decoration: underline dotted ${b.border};">${symSafe}</strong><span style="background: ${b.bg}; color: ${b.color}; border: 1px solid ${b.border}; font-size: 10px; font-weight: 800; padding: 2px 7px; border-radius: 4px; margin-left: 6px; letter-spacing: 0.4px; vertical-align: middle;">${b.icon} ${escapeHtml(b.label)}</span></span>`;
  }

  // Non-blocking in-app Confirmation Modal (replaces browser alert/confirm inside iframe)
  function showAppConfirm(options) {
    const cfg = typeof options === 'string' ? { message: options } : options || {};
    const title = String(cfg.title || 'Confirm Action');
    const message = String(cfg.message || 'Proceed with this operation?');
    const confirmLabel = String(cfg.confirmText || 'Confirm');
    const cancelLabel = String(cfg.cancelText || 'Cancel');
    const danger = Boolean(cfg.danger);

    return new Promise((resolve) => {
      const overlay = document.createElement('div');
      overlay.setAttribute('role', 'dialog');
      overlay.setAttribute('aria-modal', 'true');
      overlay.style.cssText =
        'position:fixed;inset:0;z-index:99999;background:rgba(2,6,23,0.78);backdrop-filter:blur(4px);display:flex;align-items:center;justify-content:center;padding:16px;';

      const card = document.createElement('div');
      card.style.cssText =
        'width:min(460px,100%);background:#0d1117;border:1px solid rgba(56,189,248,0.32);border-radius:12px;padding:18px 20px;box-shadow:0 24px 60px rgba(0,0,0,0.65);color:#e2e8f0;font-family:var(--font-sans,system-ui,sans-serif);';

      const accent = danger ? '#f87171' : '#38bdf8';
      const confirmBg = danger ? 'rgba(185,28,28,0.85)' : 'rgba(14,116,144,0.85)';
      const confirmBorder = danger ? 'rgba(248,113,113,0.75)' : 'rgba(56,189,248,0.75)';

      card.innerHTML = `
        <div style="display:flex;align-items:center;gap:8px;margin-bottom:10px;">
          <span style="width:8px;height:8px;border-radius:50%;background:${accent};display:inline-block;"></span>
          <strong style="font-size:14px;color:#f8fafc;letter-spacing:0.02em;">${escapeHtml(title)}</strong>
        </div>
        <div style="font-size:12.5px;line-height:1.55;color:#cbd5e1;white-space:pre-line;margin-bottom:18px;">${escapeHtml(message)}</div>
        <div style="display:flex;justify-content:flex-end;gap:10px;">
          <button type="button" data-confirm-act="cancel" style="background:rgba(30,41,59,0.9);color:#cbd5e1;border:1px solid rgba(71,85,105,0.8);border-radius:6px;padding:7px 14px;font-size:12px;font-weight:600;cursor:pointer;">${escapeHtml(cancelLabel)}</button>
          <button type="button" data-confirm-act="ok" style="background:${confirmBg};color:#f8fafc;border:1px solid ${confirmBorder};border-radius:6px;padding:7px 16px;font-size:12px;font-weight:700;cursor:pointer;">${escapeHtml(confirmLabel)}</button>
        </div>
      `;

      overlay.appendChild(card);
      document.body.appendChild(overlay);

      let settled = false;
      function cleanup(result) {
        if (settled) return;
        settled = true;
        document.removeEventListener('keydown', onKey);
        overlay.remove();
        resolve(result);
      }
      function onKey(e) {
        if (e.key === 'Escape') cleanup(false);
        if (e.key === 'Enter') cleanup(true);
      }

      document.addEventListener('keydown', onKey);
      overlay.addEventListener('click', (e) => {
        if (e.target === overlay) cleanup(false);
      });
      card.querySelector('[data-confirm-act="cancel"]').addEventListener('click', () => cleanup(false));
      card.querySelector('[data-confirm-act="ok"]').addEventListener('click', () => cleanup(true));
      const okBtn = card.querySelector('[data-confirm-act="ok"]');
      if (okBtn) okBtn.focus();
    });
  }

  function notifyUser(message, type) {
    const kind = type || 'info';
    if (typeof global.showStatus === 'function') {
      global.showStatus(kind, message);
      return;
    }
    const container = document.getElementById('status-container');
    if (container) {
      const el = document.createElement('div');
      el.className = `status-message ${kind}`;
      el.textContent = message;
      container.appendChild(el);
      setTimeout(() => el.remove(), 4200);
    }
  }

  const _pollRegistry = new Map();
  let _pollVisWired = false;

  function _runPollEntry(entry) {
    if (entry.pauseWhenHidden !== false && document.hidden) return;
    if (entry.viewElId) {
      const el = document.getElementById(entry.viewElId);
      if (el && el.style.display === 'none') return;
    }
    try {
      entry.fn();
    } catch (_) {
      // keep polling resilient
    }
  }

  function registerPollTask(name, fn, intervalMs, options) {
    const opts = options || {};
    if (_pollRegistry.has(name)) {
      clearInterval(_pollRegistry.get(name).timerId);
    }
    const entry = {
      name,
      fn,
      intervalMs,
      pauseWhenHidden: opts.pauseWhenHidden !== false,
      viewElId: opts.viewElId || null,
      refreshOnVisible: opts.refreshOnVisible !== false,
      timerId: null,
    };
    entry.timerId = setInterval(() => _runPollEntry(entry), intervalMs);
    _pollRegistry.set(name, entry);

    if (!_pollVisWired) {
      _pollVisWired = true;
      document.addEventListener('visibilitychange', () => {
        if (!document.hidden) {
          _pollRegistry.forEach((e) => {
            if (e.refreshOnVisible) _runPollEntry(e);
          });
        }
      });
    }
    return () => {
      clearInterval(entry.timerId);
      _pollRegistry.delete(name);
    };
  }

  global.KronosUI = {
    escapeHtml,
    getAssetPrecisionConfig,
    formatAssetPrice,
    fmtUsd,
    fmtPrice,
    fmtPriceSmart,
    BOT_BADGE_STYLES,
    BOT_BADGE_ALIASES,
    resolveBotBadgeInfo,
    renderBotTagBadge,
    renderBotAssetBadge,
    showAppConfirm,
    notifyUser,
    registerPollTask,
  };

  global.showAppConfirm = showAppConfirm;
  global.resolveBotBadgeInfo = resolveBotBadgeInfo;
  global.renderBotTagBadge = renderBotTagBadge;
  global.renderBotAssetBadge = renderBotAssetBadge;
})(window);
