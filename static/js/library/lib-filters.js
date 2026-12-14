// ── Bibliothèque : filtres, facettes, sliders, enrichissement, actions ───────

// Tranches d'âge : les certifications brutes (OMDb/TVDB) sont hétérogènes
// (MPAA, TV ratings, « N/A », « Unrated »…). On les regroupe en buckets
// compréhensibles ; les données brutes ne sont pas modifiées.
const AGE_BUCKETS = [
    'Tous publics',
    '7 et +',
    '10 et +',
    '13 et +',
    '16 et +',
    'Adultes',
    'Non classé',
];
const AGE_BUCKET_MAP = {
    'G': 'Tous publics', 'TV-G': 'Tous publics', 'TV-Y': 'Tous publics',
    'PG': '7 et +', 'TV-PG': '7 et +', 'TV-Y7': '7 et +', 'TV-Y7-FV': '7 et +',
    '10': '10 et +', '10+': '10 et +', '10 years and up': '10 et +',
    '12': '13 et +', '12+': '13 et +', '13': '13 et +', '13+': '13 et +',
    '13 years and up': '13 et +', '12 years and up': '13 et +', '14': '13 et +',
    'PG-13': '13 et +', 'TV-14': '13 et +', 'MA-17': '13 et +',
    '16': '16 et +', '16+': '16 et +', '16 years and up': '16 et +',
    '15 years and up': '16 et +', '15': '16 et +',
    'R': 'Adultes', 'NC-17': 'Adultes', 'TV-MA': 'Adultes', '18': 'Adultes', '18+': 'Adultes',
    'N/A': 'Non classé', 'NR': 'Non classé', 'Not Rated': 'Non classé', 'Unrated': 'Non classé',
};
function ageBucket(cert) {
    if (!cert) return '';
    const c = String(cert).trim();
    const key = c.toLowerCase().replace(/\s+/g, ' ');
    if (AGE_BUCKET_MAP[c] !== undefined) return AGE_BUCKET_MAP[c];
    if (AGE_BUCKET_MAP[key] !== undefined) return AGE_BUCKET_MAP[key];
    const m = c.match(/^(\d{1,2})\+?$/);
    if (m) {
        const n = parseInt(m[1], 10);
        if (n <= 7) return 'Tous publics';
        if (n <= 10) return '7 et +';
        if (n <= 13) return '13 et +';
        if (n <= 16) return '16 et +';
        return 'Adultes';
    }
    return 'Non classé';
}

// ── Drapeaux qualité : sans info TVDB + doublons ────────────────────────────
// noMeta : pas de jacket en cache → l'enrichissement TVDB n'a rien donné
// (le cas typique : titre de fichier trompeur, aucun enregistrement matché).
// dup : même clé d'identité (id IMDb/TVDB du nom ou titre normalisé + année)
// que d'autres entrées → exemplaires en double.
let libNoMetaOnly = false;
let libDupOnly = false;

function toggleLibNoMetaFilter() {
    libNoMetaOnly = !libNoMetaOnly;
    document.getElementById('lib-filter-nometa')?.classList.toggle('active', libNoMetaOnly);
    updateLibFacetButtons();
    scheduleApplyLibFilter();
}
function toggleLibDupFilter() {
    libDupOnly = !libDupOnly;
    document.getElementById('lib-filter-dup')?.classList.toggle('active', libDupOnly);
    updateLibFacetButtons();
    scheduleApplyLibFilter();
}

function libEntryKey(entry) {
    const name = entry.name || '';
    let m = name.match(/\[imdb(?:id)?-(tt?\d+)\]/i);
    if (m) return 'imdb:' + m[1].toLowerCase();
    m = name.match(/\[tvdbid-(\d+)\]/i);
    if (m) return 'tvdb:' + m[1];
    const meta = entry.meta || {};
    let title = String(meta.title || name).toLowerCase()
        .replace(/\.[a-z0-9]{2,5}$/i, '')
        .replace(/\(\d{4}\)/g, ' ')
        .replace(/\[[^\]]*\]/g, ' ')
        .replace(/[^a-z0-9]+/g, ' ').trim();
    const y = meta.year || (name.match(/\((\d{4})\)/) || [])[1] || '';
    return 'tt:' + title + '|' + y;
}

function libEntryNoMeta(entry, metaOverride) {
    const meta = metaOverride || entry.meta || {};
    const poster = meta.poster;
    return !(poster && poster !== 'N/A');
}

// Map pure path → {noMeta, dup} pour un ensemble d'entrées sœurs.
function libComputeFlagMap(entries) {
    const counts = new Map();
    entries.forEach(e => {
        const k = libEntryKey(e);
        counts.set(k, (counts.get(k) || 0) + 1);
    });
    const out = new Map();
    entries.forEach(e => {
        out.set(e.path, { noMeta: libEntryNoMeta(e), dup: counts.get(libEntryKey(e)) || 1 });
    });
    return out;
}

// ── Recherche par chaîne (nom de fichier/dossier ou titre) ──────────────────
// Normalisation : minuscules, accents retirés, extension du fichier retirée.
function libNormSearch(s) {
    return String(s || '')
        .normalize('NFD').replace(/[\u0300-\u036f]/g, '')
        .replace(/\.[a-z0-9]{2,5}$/i, '')
        .toLowerCase();
}
function libSearchInput(v) {
    libSearchQuery = String(v || '').trim();
    updateLibFacetButtons();
    scheduleApplyLibFilter();
}

// La grille est l'unique vue : tous les filtres de la barre latérale se
// résument à re-rendre la grille (libGridItemVisible lit le même état).
function applyLibFilter() {
    applyLibGridFilter();
}

// ── Facettes (genre) + sliders de plage (âge / taille / note) ───────────────
let _filterDebounceTimer = null;
function scheduleApplyLibFilter() {
    if (_filterDebounceTimer) clearTimeout(_filterDebounceTimer);
    _filterDebounceTimer = setTimeout(() => {
        _filterDebounceTimer = null;
        requestAnimationFrame(applyLibFilter);
    }, 90);
}
// Facettes en cache : calculées une fois par chargement de la liste plate,
// les panneaux / sliders sont rendus depuis ce cache → ouverture instantanée.
const _libFacetCache = { genres: null, size: null, year: null };
let _libSizeRangeLoaded = false;
let _libSizeRangeRequest = false;

// Facettes depuis la liste plate (même source que la grille) : genres des
// metas, domaine des années de sortie.
function collectLibFacets() {
    const genres = new Set();
    const years = [];
    (libFlatItems || []).forEach(it => {
        const m = it.meta || {};
        const si = libGridSortInfo(it);
        if (si.year > 0) years.push(si.year);
        if (m.genres) String(m.genres).split(',').forEach(g => { g = g.trim(); if (g) genres.add(g); });
    });
    years.sort((a, b) => a - b);
    _libFacetCache.genres = genres;
    _libFacetCache.year = years.length ? [years[0], years[years.length - 1]] : null;
    renderLibFacetList('lib-genre-list', genres, libGenreFilter);
    updateLibFacetButtons();
    libSizeRender();
    libDateRender();
}

function loadLibSizeRange() {
    if (_libSizeRangeLoaded || _libSizeRangeRequest) return;
    _libSizeRangeRequest = true;
    fetch('/api/library/size-range')
        .then(response => {
            if (!response.ok) throw new Error(`HTTP ${response.status}`);
            return response.json();
        })
        .then(data => {
            if (data.ready) {
                _libFacetCache.size = data.count ? [data.min, data.max] : null;
                _libSizeRangeLoaded = true;
                libSizeRender();
                return;
            }
            if (data.error) throw new Error(data.error);
            setTimeout(loadLibSizeRange, data.loading ? 750 : 1500);
        })
        .catch(error => {
            const host = document.getElementById('lib-size-slider');
            if (host) host.innerHTML = `<div class="lib-slider-empty">${esc(error.message)}</div>`;
            console.error('Library size range unavailable:', error);
        })
        .finally(() => { _libSizeRangeRequest = false; });
}

function renderLibFacetList(listId, values, selected) {
    const list = document.getElementById(listId);
    if (!list) return;
    const vals = [...values].sort((a, b) => a.localeCompare(b, undefined, { sensitivity: 'base' }));
    list.innerHTML = vals.map(v =>
        `<label class="lib-facet-item"><input type="checkbox" value="${esc(v)}" ${selected.has(v) ? 'checked' : ''}> ${esc(v)}</label>`
    ).join('');
    list.querySelectorAll('input[type=checkbox]').forEach(cb => {
        cb.addEventListener('change', () => {
            if (cb.checked) selected.add(cb.value); else selected.delete(cb.value);
            updateLibFacetButtons();
            applyLibFilter();
        });
    });
}

function libFacetSelectAll(kind, on) {
    const sel = libGenreFilter;
    sel.clear();
    const list = document.getElementById('lib-genre-list');
    if (list) list.querySelectorAll('input[type=checkbox]').forEach(cb => { cb.checked = !!on; if (on) sel.add(cb.value); });
    updateLibFacetButtons();
    applyLibFilter();
}

function updateLibFacetButtons() {
    document.getElementById('lib-search')?.closest('.lib-side-search')?.classList.toggle('active', libSearchQuery !== '');
    const genreSection = document.getElementById('lib-genre-section');
    const genreCount = document.getElementById('lib-genre-count');
    if (genreSection) genreSection.classList.toggle('active', libGenreFilter.size > 0);
    if (genreCount) {
        genreCount.textContent = String(libGenreFilter.size);
        genreCount.hidden = libGenreFilter.size === 0;
    }
    let activeCount = libGenreFilter.size;
    if (libAgeRange) activeCount++;
    if (libSizeRange) activeCount++;
    if (libRatingRange) activeCount++;
    if (libDateRange) activeCount++;
    const advancedCount = document.getElementById('lib-advanced-count');
    if (advancedCount) {
        advancedCount.textContent = String(activeCount);
        advancedCount.hidden = activeCount === 0;
    }
    document.querySelector('#lib-age-slider')?.closest('.lib-side-slider')?.classList.toggle('active', libAgeRange !== null);
    document.querySelector('#lib-size-slider')?.closest('.lib-side-slider')?.classList.toggle('active', libSizeRange !== null);
    document.querySelector('#lib-rating-slider')?.closest('.lib-side-slider')?.classList.toggle('active', libRatingRange !== null);
    document.querySelector('#lib-date-slider')?.closest('.lib-side-slider')?.classList.toggle('active', libDateRange !== null);
    const m = document.getElementById('lib-filter-missing');
    if (m) m.classList.toggle('active', libMissingOnly);
    const nm = document.getElementById('lib-filter-nometa');
    if (nm) nm.classList.toggle('active', libNoMetaOnly);
    const dp = document.getElementById('lib-filter-dup');
    if (dp) dp.classList.toggle('active', libDupOnly);
}

function setLibFilter(f) {
    libFilter = f;
    updateLibFilterButton();
    applyLibFilter();
}

// Onglets Films/Séries : le type actif ne garde que la section correspondante
// de la grille.
function setLibTypeFilter(t) {
    libTypeFilter = t;
    try { localStorage.setItem(LIB_TYPE_KEY, t); } catch (e) {}
    updateLibTypeButtons();
    applyLibGridFilter();
}

function updateLibTypeButtons() {
    document.querySelectorAll('.lib-type-toggle .filter-btn').forEach(b =>
        b.classList.toggle('active', b.dataset.libType === libTypeFilter));
}

function updateLibFilterButton() {
    const select = document.getElementById('lib-filter');
    if (select) select.value = libFilter;
}

function resetLibFilters() {
    libFilter = 'all';
    libSearchQuery = '';
    libGenreFilter.clear();
    libAgeRange = null;
    libSizeRange = null;
    libRatingRange = null;
    libDateRange = null;
    libMissingOnly = false;
    libNoMetaOnly = false;
    libDupOnly = false;

    const search = document.getElementById('lib-search');
    if (search) search.value = '';
    document.querySelectorAll('#lib-genre-list input[type=checkbox]').forEach(input => { input.checked = false; });
    document.getElementById('lib-advanced-filters').open = false;

    updateLibFilterButton();
    updateLibFacetButtons();
    libAgeSliderSync();
    libRatingSliderSync();
    libSizeRender();
    libDateRender();
    applyLibFilter();
}

// ── Slider double poignée (2 <input type=range> superposés) ─────────────────
function createDualSlider(host, cfg) {
    host.innerHTML = `
        <div class="dual-slider__values">
            <span class="dual-slider__val dual-slider__val--lo"></span>
            <span class="dual-slider__val dual-slider__val--hi"></span>
        </div>
        <div class="dual-slider__track">
            <div class="dual-slider__fill"></div>
            <input type="range" class="dual-slider__range dual-slider__range--lo">
            <input type="range" class="dual-slider__range dual-slider__range--hi">
        </div>
        <div class="dual-slider__ticks"></div>`;
    const lo = host.querySelector('.dual-slider__range--lo');
    const hi = host.querySelector('.dual-slider__range--hi');
    const fill = host.querySelector('.dual-slider__fill');
    const valLo = host.querySelector('.dual-slider__val--lo');
    const valHi = host.querySelector('.dual-slider__val--hi');
    const step = cfg.step || 1;
    const pct = v => ((v - cfg.min) / (cfg.max - cfg.min)) * 100;
    function sync() {
        const l = Math.min(lo.valueAsNumber, hi.valueAsNumber);
        const h = Math.max(lo.valueAsNumber, hi.valueAsNumber);
        fill.style.left = pct(l) + '%';
        fill.style.width = (pct(h) - pct(l)) + '%';
        valLo.textContent = cfg.format(l);
        valHi.textContent = cfg.format(h);
    }
    function onChange() {
        sync();
        const l = Math.min(lo.valueAsNumber, hi.valueAsNumber);
        const h = Math.max(lo.valueAsNumber, hi.valueAsNumber);
        cfg.onChange(l, h);
    }
    lo.min = hi.min = cfg.min;
    lo.max = hi.max = cfg.max;
    lo.step = hi.step = step;
    lo.value = cfg.lo;
    hi.value = cfg.hi;
    lo.addEventListener('input', onChange);
    hi.addEventListener('input', onChange);
    if (cfg.ticks) host.querySelector('.dual-slider__ticks').innerHTML = cfg.ticks.map(t => `<span>${esc(t)}</span>`).join('');
    sync();
    return {
        set(loV, hiV) {
            lo.value = loV;
            hi.value = hiV;
            sync();
            cfg.onChange(Math.min(loV, hiV), Math.max(loV, hiV));
        },
    };
}

// Un seul passage par frame pendant le drag : les valeurs intermédiaires sont
// ignorées pour que l'interface reste fluide.
let _libFilterFrame = 0;
function throttledApplyLibFilter() {
    if (_libFilterFrame) return;
    _libFilterFrame = requestAnimationFrame(() => { _libFilterFrame = 0; applyLibFilter(); });
}

// ── Slider tranche d'âge : 6 positions, 1 position = 1 tranche (step = 1). ──
const AGE_SLIDER_TICKS = ['Tous', '7+', '10+', '13+', '16+', '18+'];
let libAgeSliderCtl = null;
const libAgeSliderCfg = {
    min: 0, max: 5, lo: 0, hi: 5, step: 1,
    ticks: AGE_SLIDER_TICKS,
    format: v => AGE_SLIDER_TICKS[Math.min(5, Math.max(0, Math.round(v)))] || '',
    onChange: (l, h) => {
        const a = Math.round(l), b = Math.round(h);
        libAgeRange = (a === 0 && b === 5) ? null : [a, b];
        updateLibFacetButtons();
        throttledApplyLibFilter();
    },
};
function libAgeSliderSync() {
    const [a, b] = libAgeRange || [0, 5];
    if (libAgeSliderCtl) libAgeSliderCtl.set(a, b);
}
function libAgeReset() {
    libAgeRange = null;
    libAgeSliderSync();
}

// ── Slider note : 0–10, pas 0.5 ─────────────────────────────────────────────
let libRatingSliderCtl = null;
const libRatingSliderCfg = {
    min: 0, max: 10, lo: 0, hi: 10, step: 0.5,
    format: v => (Math.round(v * 2) / 2).toFixed(1).replace('.', ','),
    onChange: (l, h) => {
        libRatingRange = (l === 0 && h === 10) ? null : [l, h];
        updateLibFacetButtons();
        throttledApplyLibFilter();
    },
};
function libRatingSliderSync() {
    const [l, h] = libRatingRange || [0, 10];
    if (libRatingSliderCtl) libRatingSliderCtl.set(l, h);
}
function libRatingReset() {
    libRatingRange = null;
    libRatingSliderSync();
}

// ── Slider taille : domaine [min, max] des tailles chargées, échelle log,
//    ~100 positions (step calculé sur le domaine log). Rendu depuis le cache
//    facettes : aucun parcours de l'arbre ici. ───────────────────────────────
function libSizeShowEmpty() {
    const host = document.getElementById('lib-size-slider');
    if (host) host.innerHTML = `<div class="lib-slider-empty">${tr('lib_filter_no_range')}</div>`;
}
function libSizeShowLoading() {
    const host = document.getElementById('lib-size-slider');
    if (host) host.innerHTML = `<div class="lib-slider-empty"><span class="lib-spinner"></span> ${tr('lib_filter_loading_range')}</div>`;
}
function libSizeRender() {
    const host = document.getElementById('lib-size-slider');
    if (!host) return;
    if (!_libSizeRangeLoaded) {
        libSizeShowLoading();
        loadLibSizeRange();
        return;
    }
    const range = _libFacetCache.size;
    if (!range) {
        libSizeShowEmpty();
        return;
    }
    const lo = range[0];
    const hi = range[1];
    const loL = Math.max(0, Math.log10(lo));
    const hiL = Math.log10(Math.max(hi, lo * 10));
    const span = hiL - loL;
    const step = span / 100;
    const snap = v => Math.min(hiL, Math.max(loL, loL + Math.round((v - loL) / step) * step));
    const cur = libSizeRange || [lo, hi];
    createDualSlider(host, {
        min: loL, max: hiL, step,
        lo: snap(Math.log10(Math.max(cur[0], 1))),
        hi: snap(Math.log10(Math.max(cur[1], 1))),
        format: v => formatBytes(Math.round(Math.pow(10, v))),
        onChange: (l, h) => {
            const minB = Math.round(Math.pow(10, l));
            const maxB = Math.round(Math.pow(10, h));
            libSizeRange = (minB <= lo && maxB >= hi) ? null : [minB, maxB];
            updateLibFacetButtons();
            throttledApplyLibFilter();
        },
    });
}
function libSizeReset() {
    libSizeRange = null;
    libSizeRender();
}

// ── Slider date : domaine [anneeMin, anneeMax] des années de sortie connues. ─
function libDateRender() {
    const host = document.getElementById('lib-date-slider');
    if (!host) return;
    const range = _libFacetCache.year;
    if (!range) {
        host.innerHTML = `<div class="lib-slider-empty">${tr('lib_filter_no_range')}</div>`;
        return;
    }
    const lo = range[0];
    const hi = range[1];
    const cur = libDateRange || [lo, hi];
    createDualSlider(host, {
        min: lo, max: hi, step: 1,
        lo: Math.min(Math.max(cur[0], lo), hi),
        hi: Math.min(Math.max(cur[1], lo), hi),
        format: v => String(Math.round(v)),
        onChange: (l, h) => {
            const a = Math.round(l), b = Math.round(h);
            libDateRange = (a <= lo && b >= hi) ? null : [a, b];
            updateLibFacetButtons();
            throttledApplyLibFilter();
        },
    });
}
function libDateReset() {
    libDateRange = null;
    libDateRender();
}

function initLibSliders() {
    const ageHost = document.getElementById('lib-age-slider');
    if (ageHost && !libAgeSliderCtl) libAgeSliderCtl = createDualSlider(ageHost, libAgeSliderCfg);
    const ratingHost = document.getElementById('lib-rating-slider');
    if (ratingHost && !libRatingSliderCtl) libRatingSliderCtl = createDualSlider(ratingHost, libRatingSliderCfg);
    libAgeSliderSync();
    libRatingSliderSync();
    libSizeRender();
    libDateRender();
}

// ── Enrichissement OMDb en arrière-plan (non bloquant) ───────────────────────
// Les films ont un ID IMDb dans leur nom ; les séries n'ont que l'ID TVDB :
// le serveur résout TVDB → IMDb (1 requête TVDB, mise en cache) puis enrichit.
// Les résultats sont appliqués à la liste plate de la grille
// (window.libGridApplyEnrich).
let enrichQueue = [];
let tvdbEnrichQueue = [];
let enrichRunning = false;

function enqueueLibraryEnrich(ids, tvdbIds) {
    enrichQueue = enrichQueue.concat(ids || []);
    tvdbEnrichQueue = tvdbEnrichQueue.concat(tvdbIds || []);
    flushEnrichQueue();
}

function flushEnrichQueue() {
    if (enrichRunning || (!enrichQueue.length && !tvdbEnrichQueue.length)) return;
    enrichRunning = true;
    const imdbIds = [...new Set(enrichQueue.splice(0, 120))];
    const tvdbIds = [...new Set(tvdbEnrichQueue.splice(0, 120))];
    postJSON('/api/library/enrich', { imdb_ids: imdbIds, tvdb_ids: tvdbIds })
        .then(d => { if (d.results) applyEnrichResults(d.results); })
        .catch(() => {})
        .finally(() => {
            enrichRunning = false;
            if (enrichQueue.length || tvdbEnrichQueue.length) setTimeout(flushEnrichQueue, 300);
        });
}

function applyEnrichResults(results) {
    if (window.libGridApplyEnrich) window.libGridApplyEnrich(results);
}

// ── Actions : recherche, renommage de série ──────────────────────────────────
function libManualSearchFolder(folderPath, folderName) {
    const title = String(folderName || '')
        .replace(/\.[^.]+$/, '')
        .replace(/\s*\[(?:imdb(?:id)?|tvdbid|tmdb(?:id)?)-[^\]]+\]/gi, '')
        .replace(/\s*\(\d{4}\)/, '')
        .replace(/[._]+/g, ' ')
        .replace(/\s+/g, ' ').trim();
    openManualSearchModal(title, { folderPath, fromLibrary: true });
}

function libRenameFolder(folderPath, result, episodeOrder) {
    const folderBase = folderPath.replace(/[\\/]+$/, '').split(/[\\/]/).pop() || '';
    const payload = {
        path: folderPath,
        tvdbid: String(result.id || ''),
        title: result.title || '',
        year: result.year || '',
        imdb: result.imdb_id || '',
        tmdb: result.tmdb_id || '',
        tvdb_slug: result.tvdb_slug || '',
        poster: result.poster || '',
        genres: result.genres || '',
        certification: result.certification || '',
        episode_order: episodeOrder || '',
        translations: result.translations || {},
    };
    // Étape 1 : dry-run serveur (aucun fichier déplacé) pour lister les
    // modifications prévues dans la popup de confirmation.
    postJSON('/api/library/rename-folder-series', { ...payload, dry_run: true })
        .then(data => {
            if (!data.success) { alert(`✗ ${data.message}`); return; }
            window._pendingSeriesRename = { payload, folderPath, folderBase,
                                            renames: data.renames || [], folder: data.folder };
            const canApply = (data.renames || []).length > 0
                || !!(data.folder && !data.folder.error);
            showLibRenameConfirm(folderBase, data.renames || [], data.folder, canApply);
        })
        .catch(e => alert(`✗ ${e.message}`));
}

function showLibRenameConfirm(folderBase, renames, folderNote, canApply) {
    const title = document.getElementById('libRenameConfirmTitle');
    const body = document.getElementById('libRenameConfirmBody');
    title.textContent = tr('lib_rename_confirm_title') + ' — ' + folderBase;
    const applyBtn = document.getElementById('libRenameApplyBtn');
    if (!canApply) {
        // Rien à faire : popup simple OK/Annuler, pas de bouton Renommer.
        body.innerHTML = `<div class="lib-rename-summary">${esc(tr('lib_rename_no_changes'))}</div>`;
        if (applyBtn) applyBtn.style.display = 'none';
        document.getElementById('libRenameConfirmModal').classList.add('active');
        return;
    }
    if (applyBtn) applyBtn.style.display = '';
    const total = renames.length;
    const subtitleExts = new Set(['.srt', '.sub', '.ass', '.ssa', '.vtt', '.idx']);
    const videoRenames = renames.filter(r => !subtitleExts.has((r.to.match(/\.[^.]+$/) || [''])[0].toLowerCase()));
    const subtitleRenames = renames.filter(r => subtitleExts.has((r.to.match(/\.[^.]+$/) || [''])[0].toLowerCase()));
    const renderRenameSection = (label, items) => {
        if (!items.length) return '';
        return `<section class="lib-rename-section">
            <h3>${esc(label)} <span class="lib-rename-count">${items.length}</span></h3>
            <div class="lib-rename-columns"><span>${esc(tr('lib_rename_before'))}</span><span>${esc(tr('lib_rename_after'))}</span></div>
            <div class="lib-rename-list">${items.map(r =>
                `<div class="lib-rename-item">
                    <span class="lib-rename-from" title="${esc(r.from)}">${esc(r.from)}</span>
                    <span class="lib-rename-sep"><i class="mdi mdi-arrow-right"></i></span>
                    <span class="lib-rename-to" title="${esc(r.to)}">${esc(r.to)}</span>
                </div>`).join('')}</div>
        </section>`;
    };
    let html = `<div class="lib-rename-preview">
        <i class="mdi mdi-eye-outline"></i>
        <div><strong>${esc(tr('lib_rename_preview'))}</strong><span>${esc(tr('lib_rename_preview_hint'))}</span></div>
        ${total ? `<span class="lib-rename-total">${total} ${esc(tr('lib_rename_items_count'))}</span>` : ''}
    </div>`;
    if (folderNote && !folderNote.error) {
        html += `<section class="lib-rename-section">
            <h3>${esc(tr('lib_rename_folder_label'))}</h3>
            <div class="lib-rename-folder">
                <div><span>${esc(tr('lib_rename_before'))}</span><s title="${esc(folderNote.from)}">${esc(folderNote.from)}</s></div>
                <span class="lib-rename-sep"><i class="mdi mdi-arrow-right"></i></span>
                <div><span>${esc(tr('lib_rename_after'))}</span><strong title="${esc(folderNote.to)}">${esc(folderNote.to)}</strong></div>
            </div>
        </section>`;
    }
    html += renderRenameSection(tr('lib_rename_episodes'), videoRenames);
    html += renderRenameSection(tr('lib_rename_subtitles'), subtitleRenames);
    body.innerHTML = html;
    document.getElementById('libRenameConfirmModal').classList.add('active');
}

function confirmLibRename() {
    const pending = window._pendingSeriesRename;
    if (!pending) { closeModal('libRenameConfirmModal'); return; }
    window._pendingSeriesRename = null;
    closeModal('libRenameConfirmModal');
    // Exécution réelle (le parsing TVDB + 2e passe se poursuit en arrière-plan
    // et déclenche un refresh SSE à la fin).
    postJSON('/api/library/rename-folder-series', pending.payload)
        .then(data => {
            if (!data.success) { alert(`✗ ${data.message}`); return; }
            updateRenamedLibrarySeries(
                pending.folderPath, data.new_path, data.new_name,
                pending.payload, data.tvdbid
            );
        })
        .catch(e => alert(`✗ ${e.message}`));
}

function libManualSearch(filePath) {
    const filename = filePath.replace(/\\/g, '/').split('/').pop() || '';
    const tvRoot = globalConfig.tv_output_path || '';
    const isTv = (tvRoot && filePath.startsWith(tvRoot)) || /[Ss]\d{2}[Ee]\d{2}/.test(filename);
    const m = filename.match(/[Ss](\d{1,2})[Ee](\d{1,3})/);
    const season = m ? parseInt(m[1], 10) : 1;
    const episode = m ? parseInt(m[2], 10) : 1;
    // Extraire le titre proprement : supprimer extension, année, IDs, titre traduit entre parenthèses
    const cleanedTitle = filename
        .replace(/\.[^.]+$/, '')
        .replace(/\s*\[(?:imdb(?:id)?|tvdbid|tmdb(?:id)?)-[^\]]+\]/gi, '')
        .replace(/\s*-\s*\([^)]+\)\s*$/, '')
        .replace(/\s*\(\d{4}\)/, '')
        .replace(/\s*[Ss]\d{2}[Ee]\d{2}.*/i, '')
        .replace(/\s*\d+x\d{2}.*/i, '')
        .replace(/[\s\-]+$/, '')
        .replace(/\s+/g, ' ').trim();
    const fakeFile = { path: filePath, filename, media_type: isTv ? 'tv' : 'movie',
                       title: cleanedTitle, season, episode };
    if (!allFiles.find(f => f.path === filePath)) allFiles.push(fakeFile);
    openManualSearchModal(cleanedTitle, { filePath, fromLibrary: true });
}

// ── Filtre « manquants » ─────────────────────────────────────────────────────
// Les cartes de la grille calculent elles-mêmes leurs compteurs depuis le
// payload plat (ep_present/ep_total) : le filtre n'a que basculer l'état.
function toggleLibMissingFilter() {
    libMissingOnly = !libMissingOnly;
    updateLibFacetButtons();
    applyLibFilter();
}
