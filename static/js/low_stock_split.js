/* global fetch, sessionStorage, window, document */
/* ============================================================
   Low-stock split (modern theme v3)
   - Renders its OWN markup (.ls-* classes styled in _low_stock_split.html)
   - Search is built in: it filters the loaded data and re-renders,
     so it never depends on the markup.
   - Same public API as before: LowStockSplit.init({ rootId, category })
   - Re-fetches automatically after a background sync (ox:data-synced)
   ============================================================ */
(function () {
    'use strict';

    const LOW_STOCK_SPLIT = {};
    const state = { data: null, q: '', category: 'all', rootId: null, bound: false };

    function escapeHtml(str) {
        if (str === null || str === undefined) return '';
        return String(str).replace(/[&<>"']/g, function (m) {
            return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[m];
        });
    }

    // i18n shim: falls back to the given string if window.t is absent.
    function _t(key, fallback) {
        if (typeof window.t === 'function') {
            const out = window.t(key);
            if (out && out !== key) return out;
        }
        return fallback || key;
    }

    function categoryTargetPage(category) {
        return (category && String(category).toLowerCase() === 'screen')
            ? '/products/screens'
            : '/products';
    }

    // ---------- search ----------
    function matches(item, q) {
        if (!q) return true;
        const hay = [
            item.name, item.brand, item.category,
            item.batch_id != null ? 'batch ' + item.batch_id + ' #' + item.batch_id : ''
        ].join(' ').toLowerCase();
        return q.split(/\s+/).filter(Boolean).every(function (w) { return hay.indexOf(w) !== -1; });
    }

    // ---------- rows ----------
    function batchRow(b, out) {
        const page = categoryTargetPage(b.category);
        const qty = Number(b.remaining_quantity) || 0;
        return `
            <div class="ls-row" data-nav="${page}"
                 data-product="${escapeHtml(b.name)}"
                 data-category="${escapeHtml(b.category)}"
                 data-batch-id="${b.batch_id}">
                <span class="ls-ico ${out ? 'out' : 'low'}"><i class="fas fa-box"></i></span>
                <span class="ls-main">
                    <strong>${escapeHtml(b.name)}</strong>
                    <span class="ls-brand">${b.brand ? '(' + escapeHtml(b.brand) + ')' : ''}</span>
                    <span class="ls-sub">Batch #${b.batch_id} · ${qty} left · ${escapeHtml(b.category)}</span>
                </span>
                <span class="ls-qty ${out ? 'out' : 'low'}">${qty}</span>
            </div>`;
    }

    function productRow(p, out) {
        const page = categoryTargetPage(p.category);
        const qty = Number(p.total_remaining) || 0;
        const bc = Number(p.batch_count) || 0;
        return `
            <div class="ls-row" data-nav="${page}"
                 data-product="${escapeHtml(p.name)}"
                 data-category="${escapeHtml(p.category)}">
                <span class="ls-ico ${out ? 'out' : 'low'}"><i class="fas fa-cubes"></i></span>
                <span class="ls-main">
                    <strong>${escapeHtml(p.name)}</strong>
                    <span class="ls-brand">${p.brand ? '(' + escapeHtml(p.brand) + ')' : ''}</span>
                    <span class="ls-sub">${qty} total · ${bc} batch${bc !== 1 ? 'es' : ''} · ${escapeHtml(p.category)}</span>
                </span>
                <span class="ls-qty ${out ? 'out' : 'low'}">${qty}</span>
            </div>`;
    }

    function section(title, all, rowFn, out, noneText) {
        const shown = all.filter(function (i) { return matches(i, state.q); });
        const count = state.q ? (shown.length + ' / ' + all.length) : String(all.length);
        return {
            shown: shown.length,
            html: `
            <div class="ls-section">
                <div class="ls-section-title ${out ? 'out' : 'low'}">
                    <span>${title}</span><span class="ls-count">${count}</span>
                </div>
                <div class="ls-list">
                    ${shown.length
                        ? shown.map(function (i) { return rowFn(i, out); }).join('')
                        : `<div class="ls-none">${state.q && all.length ? 'No match' : noneText}</div>`}
                </div>
            </div>`
        };
    }

    function renderSplit(data) {
        const bl = data.batch_level || { low_stock: [], out_of_stock: [] };
        const pl = data.product_level || { low_stock: [], out_of_stock: [] };

        const L = {
            batchLevel:   _t('products.low_stock.batch_level',   '📦 Batch Level'),
            productLevel: _t('products.low_stock.product_level', '📦 Product Level'),
            lowBatches:   _t('products.low_stock.low_batches',   '⚠️ Low Stock Batches'),
            outBatches:   _t('products.low_stock.out_batches',   '📭 Out of Stock Batches'),
            lowProducts:  _t('products.low_stock.low_products',  '⚠️ Low Stock Products'),
            outProducts:  _t('products.low_stock.out_products',  '📭 Out of Stock Products'),
            none:         _t('products.low_stock.none',          'None'),
        };

        const a = section(L.lowBatches,  bl.low_stock || [],    batchRow,   false, L.none);
        const b = section(L.outBatches,  bl.out_of_stock || [], batchRow,   true,  L.none);
        const c = section(L.lowProducts, pl.low_stock || [],    productRow, false, L.none);
        const d = section(L.outProducts, pl.out_of_stock || [], productRow, true,  L.none);

        const total = (bl.low_stock || []).length + (bl.out_of_stock || []).length +
                      (pl.low_stock || []).length + (pl.out_of_stock || []).length;
        const visible = a.shown + b.shown + c.shown + d.shown;

        return {
            total: total,
            visible: visible,
            html: `
            <div class="ls-cols">
                <div class="ls-col">
                    <h3 class="ls-col-title">${L.batchLevel}</h3>
                    ${a.html}${b.html}
                </div>
                <div class="ls-col">
                    <h3 class="ls-col-title">${L.productLevel}</h3>
                    ${c.html}${d.html}
                </div>
            </div>`
        };
    }

    // ---------- paint (data + current search) ----------
    function paint() {
        const body = document.getElementById('lowStockSplitBody');
        const countEl = document.getElementById('lowStockVisibleCount');
        const noMatch = document.getElementById('lowStockNoMatch');
        const clear = document.getElementById('lowStockSearchClear');
        if (!body || !state.data) return;

        const out = renderSplit(state.data);
        body.innerHTML = out.html;

        if (clear) clear.classList.toggle('show', !!state.q);
        if (noMatch) noMatch.classList.toggle('show', !!state.q && out.total > 0 && out.visible === 0);
        if (countEl) {
            if (out.total > 0) {
                countEl.style.display = '';
                countEl.textContent = (state.q ? out.visible + ' / ' + out.total : out.total) + ' items';
            } else {
                countEl.style.display = 'none';
            }
        }
    }

    // ---------- events ----------
    function bind(root) {
        if (state.bound) return;
        state.bound = true;

        // Row clicks (delegated, so re-rendering never loses them)
        root.addEventListener('click', function (e) {
            const el = e.target.closest('.ls-row');
            if (!el) return;
            const page = el.dataset.nav;
            const product = el.dataset.product;
            const batchId = el.dataset.batchId;

            sessionStorage.setItem('autoOpenProduct', product);
            sessionStorage.setItem('autoOpenBatches', 'true');
            if (batchId) sessionStorage.setItem('autoHighlightBatch', batchId);
            else sessionStorage.removeItem('autoHighlightBatch');

            if (window.location.pathname === page) {
                if (typeof window.triggerAutoOpenInline === 'function') window.triggerAutoOpenInline();
                else window.location.reload();
            } else {
                window.location.href = page;
            }
        });

        // Search
        const input = document.getElementById('lowStockSearch');
        const clear = document.getElementById('lowStockSearchClear');
        if (input) {
            input.addEventListener('input', function () {
                state.q = input.value.trim().toLowerCase();
                paint();
            });
            input.addEventListener('keydown', function (e) {
                if (e.key === 'Escape') { input.value = ''; state.q = ''; paint(); }
            });
        }
        if (clear) {
            clear.addEventListener('click', function () {
                if (input) { input.value = ''; input.focus(); }
                state.q = '';
                paint();
            });
        }

        // Retry button (error state)
        root.addEventListener('click', function (e) {
            if (e.target.closest('.ls-retry')) load();
        });

        // Refresh after a background sync / coming back online
        window.addEventListener('ox:data-synced', function () { load(true); });
        window.addEventListener('online', function () { load(true); });
    }

    // ---------- data ----------
    async function fetchSplit(category) {
        const url = `/api/low_stock/split?category=${encodeURIComponent(category || 'all')}`;
        const res = await fetch(url, { credentials: 'include' });
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const json = await res.json();
        if (!json.success) throw new Error(json.error || 'Unknown error');
        return json;
    }

    async function load(silent) {
        const body = document.getElementById('lowStockSplitBody');
        const subtitle = document.getElementById('lowStockSplitSubtitle');
        try {
            const data = await fetchSplit(state.category);
            state.data = data;
            paint();
            if (subtitle) {
                const catLabel = state.category === 'all'
                    ? _t('products.low_stock.cat_all', 'Screens + Accessories')
                    : state.category;
                subtitle.textContent = `${catLabel} · threshold ≤ ${data.threshold}`;
            }
        } catch (e) {
            console.warn('Low stock split failed:', e);
            if (silent && state.data) return; // keep showing the last good data
            if (body) {
                const errMsg = _t('products.low_stock.error', 'Could not load low stock data.');
                body.innerHTML = `
                    <div class="ls-error">
                        ⚠️ ${errMsg} ${escapeHtml(e.message || '')}
                        <button type="button" class="ls-retry">Retry</button>
                    </div>`;
            }
        }
    }

    LOW_STOCK_SPLIT.init = async function (opts) {
        const root = document.getElementById(opts.rootId);
        if (!root) return;
        state.rootId = opts.rootId;
        state.category = opts.category || root.dataset.category || 'all';
        bind(root);
        await load(false);
    };

    LOW_STOCK_SPLIT.refresh = function () { return load(true); };

    window.LowStockSplit = LOW_STOCK_SPLIT;
})();