// ── History ───────────────────────────────────────────────────────────────────
const HISTORY_PAGE_SIZE = 100;
const HISTORY_CACHE_KEY = 'cleanflick_history_cache_v2';
const HISTORY_CACHE_MAX_CHARS = 350_000;
let _historyRequestId = 0;
let _historyHasMore = false;
function readHistoryCache() {
    try {
        const raw = localStorage.getItem(HISTORY_CACHE_KEY);
        if (!raw) return null;
        if (raw.length > HISTORY_CACHE_MAX_CHARS) {
            try { localStorage.removeItem(HISTORY_CACHE_KEY); } catch (e) {}
            return null;
        }
        const cache = JSON.parse(raw);
        if (cache?.version !== 2 || !Array.isArray(cache.entries) || !Number.isFinite(cache.ts)) {
            try { localStorage.removeItem(HISTORY_CACHE_KEY); } catch (e) {}
            return null;
        }
        return cache;
    } catch (e) {
        try { localStorage.removeItem(HISTORY_CACHE_KEY); } catch (removeError) {}
        return null;
    }
}
const _cachedHistory = readHistoryCache();
window._historyEntries = _cachedHistory?.entries || [];
_historyHasMore = !!_cachedHistory?.hasMore;
let _historyLoaded = !!_cachedHistory;
let _historyUpdatedAt = _cachedHistory?.ts || 0;
let _historyController = null;
let _historyPromise = null;
const HISTORY_CACHE_TTL = 30_000;

function saveHistoryCache() {
    try {
        const entries = window._historyEntries || [];
        let cachedEntries = entries;
        let raw;
        const makeRaw = list => JSON.stringify({
            version: 2,
            ts: _historyUpdatedAt || Date.now(),
            hasMore: _historyHasMore || list.length < entries.length,
            entries: list,
        });
        raw = makeRaw(cachedEntries);
        while (raw.length > HISTORY_CACHE_MAX_CHARS && cachedEntries.length > 1) {
            cachedEntries = cachedEntries.slice(0, Math.max(1, Math.floor(cachedEntries.length * 0.8)));
            raw = makeRaw(cachedEntries);
        }
        if (raw.length > HISTORY_CACHE_MAX_CHARS) {
            try { localStorage.removeItem(HISTORY_CACHE_KEY); } catch (e) {}
            return;
        }
        try {
            localStorage.setItem(HISTORY_CACHE_KEY, raw);
        } catch (e) {
            if (!(e?.name === 'QuotaExceededError' || e?.code === 22 || e?.code === 1014)) return;
            for (const key of ['cleanflick_lib_tree_cache', 'cleanflick_lib_flat_cache_v1']) {
                try { localStorage.removeItem(key); } catch (removeError) {}
                try {
                    localStorage.setItem(HISTORY_CACHE_KEY, raw);
                    return;
                } catch (retryError) {}
            }
        }
    } catch (e) {}
}

// Bloc dossier › nom : le dossier en petit au-dessus du nom, tooltip du chemin
// complet — sans ça on ne voit pas d'où vient ni où va le fichier.
function histPathBlock(path, name, cls) {
    const raw = String(path || '');
    const sep = Math.max(raw.lastIndexOf('\\'), raw.lastIndexOf('/'));
    const dir = sep >= 0 ? raw.slice(0, sep + 1) : '';
    const base = sep >= 0 ? raw.slice(sep + 1) : raw;
    return `<div class="hist-path ${cls}" title="${esc(raw)}">`
        + `<span class="hist-dir">${esc(dir)}</span>`
        + `<span class="hist-name">${esc(name || base)}</span></div>`;
}

function histStatusChip(e, i) {
    const reason = e.revert_reason ? ` title="${esc(e.revert_reason)}"` : '';
    if (e.revert_status === 'reverted')
        return `<span class="hist-status hist-status--reverted"${reason}><i class="mdi mdi-undo"></i> ${tr('hist_op_revert')}</span>`;
    if (e.revert_status === 'missing')
        return `<span class="hist-status hist-status--missing"${reason}><i class="mdi mdi-alert-circle"></i> ${tr('hist_file_missing')}</span>`;
    if (e.revert_status === 'conflict')
        return `<span class="hist-status hist-status--conflict"${reason}><i class="mdi mdi-alert"></i> ${tr('hist_status_conflict')}</span>`;
    if (e.revert_status === 'superseded') {
        // Chaîne suivie : lien vers l'opération qui a repris le fichier
        // (celle dont from_path == to_path de cette entrée), sur la même
        // ligne que le badge d'opération — pas de puce orpheline.
        const list = window._historyEntries || [];
        const t = list.findIndex(x => x !== e && x.from_path === e.to_path);
        const target = t >= 0 ? list[t] : null;
        const label = target
            ? `${tr('hist_status_superseded')} · ${{ rename: tr('hist_op_rename'), move: tr('hist_op_move'), revert: tr('hist_op_revert') }[target.op] || target.op} ${esc(target.date || '')}`
            : tr('hist_status_superseded');
        if (target)
            return `<button class="hist-status hist-status--superseded hist-chain" title="${esc(label)}" onclick="histChainTo(${t})"><i class="mdi mdi-link-variant"></i></button>`;
        return `<span class="hist-status hist-status--superseded" title="${esc(label)}"><i class="mdi mdi-link-variant"></i></span>`;
    }
    return '';
}

// Saut sur la ligne correspondante de la chaîne + flash pour la repérer.
function histChainTo(i) {
    const row = document.querySelector(`tr[data-hist-idx="${i}"]`);
    if (!row) return;
    row.scrollIntoView({ behavior: 'smooth', block: 'center' });
    row.classList.remove('hist-row-flash');
    void row.offsetWidth;
    row.classList.add('hist-row-flash');
    setTimeout(() => row.classList.remove('hist-row-flash'), 1500);
}

function toggleHistSubs(i, btn) {
    const row = document.querySelector(`tr[data-hist-idx="${i}"] .hist-subs`);
    if (!row) return;
    row.hidden = !row.hidden;
    btn.classList.toggle('open', !row.hidden);
}

function renderHistoryEntries(entries, startIndex) {
    const tbody = document.getElementById('history-tbody');
    const markup = entries.map((e, index) => {
            const i = startIndex + index;
            const opLabel = { rename: tr('hist_op_rename'), move: tr('hist_op_move'), revert: tr('hist_op_revert') }[e.op] || e.op;
            const opClass = { rename: 'op-rename', move: 'op-move', revert: 'op-revert' }[e.op] || 'op-rename';

            // Bouton de revert seulement quand il est encore possible ; les
            // états bloquants (conflit, introuvable) vivent en chip avec raison.
            let actionHtml = '';
            if (e.can_revert) {
                actionHtml = `<button class="btn-small revert" title="${tr('btn_revert')}" onclick="revertEntry(${i})"><i class="mdi mdi-undo"></i></button>`;
            }

            const subs = Array.isArray(e.subs) ? e.subs : [];
            const subsHtml = subs.length ? `
                <button class="hist-subs-toggle" onclick="toggleHistSubs(${i}, this)"><i class="mdi mdi-chevron-down"></i> ${tr('hist_subs_more').replace('{n}', String(subs.length))}</button>
                <div class="hist-subs" hidden>${subs.map(s => `<div class="hist-sub-row">${histPathBlock(s.from_path, s.from_name, 'hist-path--from')}<span class="hist-arrow">→</span>${histPathBlock(s.to_path, s.to_name, 'hist-path--to')}</div>`).join('')}</div>` : '';

            const revertLink = e.op === 'revert' && e.revert_of ? `
                <div class="hist-revert-link"><i class="mdi mdi-undo-variant"></i> ${tr('hist_revert_of')} ${
                    { rename: tr('hist_op_rename'), move: tr('hist_op_move'), revert: tr('hist_op_revert') }[e.revert_of_op] || e.revert_of_op || ''
                } ${esc(e.revert_of_date || '')}</div>` : '';

            const statusLine = `<div class="hist-name-section">
                ${histPathBlock(e.from_path, e.from_name, 'hist-path--from')}
                <div class="hist-arrow">→</div>
                ${histPathBlock(e.to_path, e.to_name, 'hist-path--to')}
                ${revertLink}
                ${subsHtml}
            </div>`;

            return `<tr data-hist-idx="${i}">
                <td class="hist-date">${esc(e.date)}</td>
                <td class="hist-ops"><div class="hist-ops-in"><span class="hist-op ${opClass}">${opLabel}</span>${histStatusChip(e, i)}</div></td>
                <td class="hist-combined">${statusLine}</td>
                <td class="hist-actions"><div id="hist-prog-${i}">${actionHtml}</div></td>
            </tr>`;
        }).join('');
    if (startIndex === 0) tbody.innerHTML = markup;
    else tbody.insertAdjacentHTML('beforeend', markup);
}

function loadHistory(loadMore = false, force = true) {
    const tbody = document.getElementById('history-tbody');
    const button = document.getElementById('history-load-more');
    const entries = window._historyEntries || [];
    if (!loadMore && _historyLoaded) {
        if (entries.length) {
            tbody.innerHTML = '';
            renderHistoryEntries(entries, 0);
        } else {
            tbody.innerHTML = `<tr><td colspan="4" class="empty-state">${tr('hist_empty')}</td></tr>`;
        }
        if (button) {
            button.hidden = !_historyHasMore;
            button.disabled = false;
        }
        if (!force && Date.now() - _historyUpdatedAt < HISTORY_CACHE_TTL)
            return Promise.resolve(entries);
    }
    if (_historyPromise && !force) return _historyPromise;
    if (_historyController) _historyController.abort();
    const controller = new AbortController();
    _historyController = controller;
    const offset = loadMore ? entries.length : 0;
    const requestId = ++_historyRequestId;
    if (!loadMore) {
        if (!_historyLoaded) {
            window._historyEntries = [];
            _historyHasMore = false;
            if (button) button.hidden = true;
            tbody.innerHTML = `<tr><td colspan="4" class="empty-state">${tr('searching')}</td></tr>`;
        }
    } else if (button) {
        button.disabled = true;
    }

    const promise = fetch(`/api/history?limit=${HISTORY_PAGE_SIZE}&offset=${offset}`, { signal: controller.signal })
        .then(r => {
            if (!r.ok) throw new Error(`HTTP ${r.status}`);
            return r.json().then(data => ({ data, hasMore: r.headers.get('X-History-Has-More') === 'true' }));
        })
        .then(({ data, hasMore }) => {
            if (requestId !== _historyRequestId) return;
            if (!loadMore) window._historyEntries = [];
            const startIndex = window._historyEntries.length;
            window._historyEntries.push(...data);
            _historyHasMore = hasMore;
            _historyLoaded = true;
            _historyUpdatedAt = Date.now();
            saveHistoryCache();
            if (!window._historyEntries.length) {
                tbody.innerHTML = `<tr><td colspan="4" class="empty-state">${tr('hist_empty')}</td></tr>`;
            } else {
                renderHistoryEntries(data, startIndex);
            }
            if (button) {
                button.hidden = !_historyHasMore;
                button.disabled = false;
            }
        })
        .catch(e => {
            if (requestId !== _historyRequestId) return;
            if (e.name === 'AbortError') return;
            if (button) button.disabled = false;
            if (!loadMore && !_historyLoaded) tbody.innerHTML = `<tr><td colspan="4" class="empty-state">Erreur: ${esc(e.message)}</td></tr>`;
        })
        .finally(() => {
            if (requestId === _historyRequestId) {
                _historyController = null;
                _historyPromise = null;
            }
        });
    _historyPromise = promise;
    return promise;
}

async function revertEntry(i) {
    const entry = window._historyEntries?.[i];
    if (!entry) return;
    const progEl = document.getElementById(`hist-prog-${i}`);
    const setProg = html => { if (progEl) progEl.innerHTML = html; };
    setProg(`<span style="color:#e67e22">◌ ${tr('searching')}</span>`);
    try {
        const data = await postJSON('/api/revert', { id: entry.id });
        if (!data.success) throw new Error(data.message);
        // Revert cross-dossier asynchrone : on suit la progression jusqu'à
        // finished au lieu d'un ✓ immédiat qui ment sur l'état réel.
        if (data.job_id && data.file_size) {
            for (let t = 0; t < 75; t++) {
                await new Promise(res => setTimeout(res, 400));
                const p = await fetch(`/api/move-progress/${data.job_id}`).then(r => r.json()).catch(() => null);
                if (!p) break;
                if (!p.finished) {
                    setProg(`<span style="color:#e67e22">◌ ${p.percent || 0}%</span>`);
                    continue;
                }
                if (p.error) throw new Error(p.error);
                break;
            }
        }
        setProg(`<span style="color:#27ae60">✓ ${tr('hist_reverted')}</span>`);
        // Toujours rescanner après un revert pour mettre à jour le tableau des fichiers
        setTimeout(() => {
            loadHistory();
            scanFiles();
        }, 600);
    } catch(e) {
        setProg(`<span style="color:#e74c3c">✗ ${esc(e.message)}</span>`);
    }
}

function clearHistory() {
    document.getElementById('confirmClearModal').classList.add('active');
}

function confirmClearHistory() {
    closeModal('confirmClearModal');
    fetch('/api/history/clear', { method: 'POST' })
        .then(() => loadHistory())
        .catch(e => alert(`Erreur: ${e.message}`));
}
