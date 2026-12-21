// ── Vue grille de la bibliothèque ────────────────────────────────────────────
// La grille est l'unique vue : elle liste TOUS les films (fichiers) et séries
// (dossiers [tvdbid-…]) de la bibliothèque, avec posters : /api/library/flat.
// Deux sections dépliables (Films / Séries), chacune avec sa grille de posters ;
// les filtres/tri de la barre latérale s'appliquent (client-side).
const LIB_GRID_CACHE_KEY = 'cleanflick_lib_flat_cache_v1';
const LIB_GRID_PAGE_SIZE = 60;
// 2,4 M car. : le payload plat porte désormais media + durée des séries (~2,03 M
// pour 2 882 items) ; la limite doit le contenir pour que le cache instantané
// survive. Version 2 : les caches v1 (sans media) sont jetés au premier chargement.
const LIB_GRID_CACHE_MAX_CHARS = 2_400_000;
function readLibGridCache() {
    try {
        const raw = localStorage.getItem(LIB_GRID_CACHE_KEY);
        if (!raw) return null;
        if (raw.length > LIB_GRID_CACHE_MAX_CHARS) {
            try { localStorage.removeItem(LIB_GRID_CACHE_KEY); } catch (e) {}
            return null;
        }
        const cache = JSON.parse(raw);
        if (cache?.version !== 2 || !Array.isArray(cache.items) || !Number.isFinite(cache.ts)) {
            try { localStorage.removeItem(LIB_GRID_CACHE_KEY); } catch (e) {}
            return null;
        }
        return cache;
    } catch (e) {
        try { localStorage.removeItem(LIB_GRID_CACHE_KEY); } catch (removeError) {}
        return null;
    }
}
const _cachedLibGrid = readLibGridCache();
let libFlatItems = _cachedLibGrid
    ? _cachedLibGrid.items.map(it => ({ ...it, _imdb: (it.meta && it.meta.imdb) || '', _tvdb: (it.meta && it.meta.tvdb) || '' }))
    : null;
let libGridVisibleItems = { movie: [], series: [] };
let libGridRenderedCount = { movie: 0, series: 0 };
let libGridExpanded = new Set();   // tvdb_id des séries ouvertes (expandées in-line dans la grille)
let libGridExpandedSeasons = new Map(); // tvdb_id -> numéro de saison ouverte (ou absent)
const _gridDetailCache = new Map();     // tvdb_id -> réponse API /api/library/series (détail)
let _gridLoaded = !!_cachedLibGrid;
let _gridTs = _cachedLibGrid?.ts || 0;
let _gridRenderSig = null;
let _gridVisibleSig = null;
let _gridFlags = null;  // Map path → {noMeta, dup} sur les items plats affichés
let _gridFilterTimer = null;
let _gridLoadObserver = null;
const LIB_GRID_TTL = 60_000;
let _gridFetchSeq = 0;
let _gridFetchPromise = null;
let _gridFetchController = null;
let _gridCacheSaveTimer = null;

function scheduleLibGridCacheSave() {
    if (_gridCacheSaveTimer || !libFlatItems) return;
    _gridCacheSaveTimer = setTimeout(() => {
        _gridCacheSaveTimer = null;
        try {
            const raw = JSON.stringify({ version: 2, ts: _gridTs || Date.now(), items: libFlatItems });
            if (raw.length > LIB_GRID_CACHE_MAX_CHARS) {
                try { localStorage.removeItem(LIB_GRID_CACHE_KEY); } catch (e) {}
                return;
            }
            try {
                localStorage.setItem(LIB_GRID_CACHE_KEY, raw);
            } catch (e) {
                if (!(e?.name === 'QuotaExceededError' || e?.code === 22 || e?.code === 1014)) return;
                for (const key of ['cleanflick_history_cache_v1']) {
                    try { localStorage.removeItem(key); } catch (removeError) {}
                    try {
                        localStorage.setItem(LIB_GRID_CACHE_KEY, raw);
                        return;
                    } catch (retryError) {}
                }
            }
        } catch (e) {}
    }, 350);
}

function libGridSortInfo(item) {
    const m = item.meta || {};
    const rating = parseFloat(m.rating);
    let year = -1;
    const d = String(m.date || '');
    if (/^\d{4}/.test(d)) year = parseInt(d.slice(0, 4), 10);
    else if (m.year) { const y = parseInt(m.year, 10); if (!isNaN(y) && y > 0) year = y; }
    return { name: item.name, size: item.size ?? 0, rating: isNaN(rating) ? -1 : rating, year };
}

function libGridCmp(a, b) {
    const A = libGridSortInfo(a), B = libGridSortInfo(b);
    let c;
    if (libSortKey === 'size') c = A.size - B.size;
    else if (libSortKey === 'rating') c = A.rating - B.rating;
    else c = A.name.localeCompare(B.name, undefined, { numeric: true, sensitivity: 'base' });
    if (c === 0) c = A.name.localeCompare(B.name, undefined, { numeric: true, sensitivity: 'base' });
    return libSortDir === 'desc' ? -c : c;
}

function libGridItemVisible(item) {
    if (libFilter !== 'all') {
        if (libFilter === 'valid' && item.valid !== true) return false;
        if (libFilter === 'invalid' && item.valid !== false) return false;
    }
    const meta = item.meta || {};
    if (libGenreFilter.size) {
        const genres = String(meta.genres || '').split(',').map(g => g.trim().toLowerCase());
        for (const g of libGenreFilter) if (!genres.includes(g.toLowerCase())) return false;
    }
    if (libAgeRange) {
        const idx = AGE_BUCKETS.indexOf(ageBucket(meta.certification || ''));
        if (idx < libAgeRange[0] || idx > libAgeRange[1]) return false;
    }
    if (libSizeRange && (item.size < libSizeRange[0] || item.size > libSizeRange[1])) return false;
    if (libRatingRange) {
        const r = parseFloat(meta.rating);
        if (isNaN(r) || r < libRatingRange[0] || r > libRatingRange[1]) return false;
    }
    if (libDateRange) {
        let y = -1;
        const d = String(meta.date || '');
        if (/^\d{4}/.test(d)) y = parseInt(d.slice(0, 4), 10);
        else if (meta.year) y = parseInt(meta.year, 10) || -1;
        if (y < libDateRange[0] || y > libDateRange[1]) return false;
    }
    // « Manquants » = la série n'est pas complète : il manque des épisodes
    // déjà sortis (ep_present < ep_total) OU il en reste à venir (ep_upcoming,
    // série pas finie). Les deux cas comptent ; la carte distingue rouge
    // (déjà sortis manquants) et jaune (à venir).
    if (libMissingOnly && !(item.type === 'series'
        && ((item.ep_present != null && item.ep_total > 0 && item.ep_present < item.ep_total)
            || item.ep_upcoming > 0))) return false;
    if (libNoMetaOnly || libDupOnly) {
        const f = _gridFlags ? _gridFlags.get(item.path) : null;
        if (libNoMetaOnly && !(f && f.noMeta)) return false;
        if (libDupOnly && !(f && f.dup > 1)) return false;
    }
    if (libSearchQuery !== '') {
        const title = String(meta.title || '');
        const hay = libNormSearch(item.name + ' ' + title);
        if (!hay.includes(libNormSearch(libSearchQuery))) return false;
    }
    return true;
}

function libGridPosterHtml(item) {
    const p = item.meta && item.meta.poster && item.meta.poster !== 'N/A' ? item.meta.poster : '';
    if (p) return `<img class="lib-card-poster" src="${esc(p)}" alt="" loading="lazy" referrerpolicy="no-referrer" onerror="this.style.display='none'">`;
    const icon = item.type === 'series' ? 'mdi-television-box-outline' : 'mdi-filmstrip';
    return `<div class="lib-card-poster lib-card-poster--ph"><i class="mdi ${icon}"></i></div>`;
}

// Fragments partagés carte compacte / head de la popin fiche série : badges,
// drapeaux, actions, titre et puces méta.
function libCardDecor(item, tvdb, opts = {}) {
    const meta = item.meta || {};
    // Badges comme dans la vue arbre : film = toujours (✓/⚠).
    // Série = compteur d'épisodes en haut à gauche (vert/orange/rouge).
    let left = '';
    if (item.type === 'movie') {
        // Le ✓ ne dit rien (l'état valide est le cas normal) : seul le ⚠
        // signale un problème ; les films sans info se trouvent via le filtre.
        left = item.valid === false
            ? `<span class="lib-badge lib-badge--warn lib-card-badge"><i class="mdi mdi-alert"></i></span>`
            : '';
    } else {
        const pp = item.ep_present, tt = item.ep_total, up = item.ep_upcoming;
        if (pp != null && tt > 0) {
            // Rouge = manquant ; jaune = à venir (TBA) ; les deux = rouge + jaune.
            const cls = (pp < tt) ? ' lib-card-count--missing' : ((up > 0) ? ' lib-card-count--upcoming' : '');
            let counts = `<span class="lib-card-count${cls}" title="${pp}/${tt} ${tr('lib_episodes')}${up > 0 ? ` · ${up} à venir` : ''}">${pp}/${tt}</span>`;
            if (up > 0) counts += `<span class="lib-card-count lib-card-count--upcoming" title="${up} ${tr('lib_episodes')} à venir">${up} <i class="mdi mdi-clock-outline"></i></span>`;
            left = `<span class="lib-card-counts">${counts}</span>`;
        } else if (item.valid === false) {
            left = `<span class="lib-badge lib-badge--warn lib-card-badge"><i class="mdi mdi-alert"></i></span>`;
        }
    }
    const searchBtn = `<button class="lib-card-search" title="${esc(tr('lib_search_tvdb'))}" onclick="libCardSearch(event, this)"><i class="mdi mdi-magnify"></i></button>`;
    const tvdbLink = (item.type === 'series' && tvdb)
        ? `<a class="lib-card-tvdb" href="/api/library/tvdb-link/${esc(tvdb)}" target="_blank" rel="noopener noreferrer" title="Ouvrir la série sur TVDB"><i class="mdi mdi-open-in-new"></i></a>` : '';
    const fl = _gridFlags ? _gridFlags.get(item.path) : null;
    const flags = (fl && (fl.noMeta || fl.dup > 1))
        ? `<span class="lib-card-flags">${fl.noMeta ? `<i class="mdi mdi-information-outline" title="${esc(tr('lib_flag_nometa'))}"></i>` : ''}${fl.dup > 1 ? `<i class="mdi mdi-content-copy" title="${esc(tr('lib_flag_dup'))} ×${fl.dup}"></i>` : ''}</span>`
        : '';
    const sizeChip = item.size ? `<span class="chip chip-size">${esc(formatBytes(item.size))}</span>` : '';
    const title = libDisplayTitle(item.name, meta.title);
    return { left, flags, actions: `${searchBtn}${tvdbLink}`, sizeChip, title, meta: `${metaChips(meta, opts)}${sizeChip}` };
}

function libCardHtml(item, i, opts = {}) {
    const tvdb = String((item.meta || {}).tvdb || '');
    const imdb = String((item.meta || {}).imdb || '').toLowerCase();
    const clickAttr = ` onclick="libGridOpen${item.type === 'series' ? 'Series' : 'Movie'}(event, this)"`;
    const decor = libCardDecor(item, tvdb, opts);
    const open = (libGridExpanded.has(tvdb)
        || (item.type === 'movie' && imdb && libGridExpanded.has(imdb))) ? ' lib-card--open' : '';
    return `
        <div class="lib-card${open}" data-path="${esc(item.path)}" data-tvdb="${esc(tvdb)}" data-i="${i}"${clickAttr}>
        ${decor.left}
        ${decor.flags}
        <div class="lib-card-actions">${decor.actions}</div>
        ${libGridPosterHtml(item)}
        <div class="lib-card-body">
            <div class="lib-card-title" title="${esc(decor.title)}">${esc(decor.title)}</div>
            <div class="lib-card-meta">${decor.meta}</div>
        </div>
        </div>`;
}

function libCardSearch(ev, btn) {
    ev.stopPropagation();
    const path = btn.closest('.lib-card')?.dataset.path;
    const item = libFlatItems ? libFlatItems.find(it => it.path === path) : null;
    if (!item) return;
    if (item.type === 'series') libManualSearchFolder(item.path, item.name);
    else libManualSearch(item.path);
}

// ── Fiche série / film : popin modal au-dessus de la grille ───────────────────
// Le clic sur une carte (série ou film) ouvre une popin au lieu d'expandrer la
// carte dans la grille : la grille ne reflowe plus (aucun saut de ligne, aucun
// trou laissé dans la rangée), la fiche vit dans un dialog par-dessus. Une
// seule fiche ouverte à la fois ; la carte ouverte garde un liseré accent
// jusqu'à la fermeture. Language modal partagé avec core/modal.js (backdrop,
// Échap, animation) : la fermeture par backdrop/Échap nettoie l'état ouvert via
// un MutationObserver sur .active.
const _gridMovieDetailCache = new Map();

function ensureLibDetailModal() {
    let m = document.getElementById('lib-detail-modal');
    if (m) return m;
    m = document.createElement('div');
    m.className = 'modal lib-detail-modal';
    m.id = 'lib-detail-modal';
    m.innerHTML = `<div class="modal-content lib-detail-content" tabindex="-1" role="dialog" aria-modal="true">
        <div class="lib-detail-head"></div>
        <div class="lib-detail-body"></div>
    </div>`;
    document.body.appendChild(m);
    new MutationObserver(() => {
        if (!m.classList.contains('active')) libDetailTeardown();
    }).observe(m, { attributes: true, attributeFilter: ['class'] });
    // Molette : seule la liste interne visée scrolle (épisodes, similaires,
    // saisons) ; partout ailleurs le scroll de la page/grille derrière est
    // bloqué pour que la popin reste stable sous la souris.
    m.addEventListener('wheel', ev => {
        const scroller = ev.target && ev.target.closest
            ? ev.target.closest('.lib-sd-eps, .lib-movie-body, .lib-movie-similar, .lib-sd-seasons')
            : null;
        if (scroller) {
            const canY = scroller.scrollHeight > scroller.clientHeight + 1;
            const canX = scroller.scrollWidth > scroller.clientWidth + 1;
            const horiz = Math.abs(ev.deltaX) > Math.abs(ev.deltaY);
            if ((horiz && canX) || (!horiz && canY)) { ev.stopPropagation(); return; }
        }
        ev.preventDefault();
        ev.stopPropagation();
    }, { passive: false });
    return m;
}

// Nettoyage de l'état ouvert (liserés + clés) : appelé à la fermeture quelle
// que soit la porte (croix, backdrop, Échap, re-render).
function libDetailTeardown() {
    document.querySelectorAll('.lib-card--open').forEach(c => c.classList.remove('lib-card--open'));
    libGridExpanded.clear();
    libGridExpandedSeasons.clear();
}

function libDetailShow(mode, key, headHtml, bodyHtml) {
    const m = ensureLibDetailModal();
    const content = m.querySelector('.lib-detail-content');
    content.dataset.mode = mode;
    content.dataset.key = key;
    content.querySelector('.lib-detail-head').innerHTML = headHtml;
    content.querySelector('.lib-detail-body').innerHTML = bodyHtml;
    m.classList.add('active');
    content.focus({ preventScroll: true });
}

function libDetailClose() {
    libDetailTeardown();
    closeModal('lib-detail-modal');
}

// Head partagé série/film, une seule rangée de tête : titre en gros, puis (à
// droite du titre) les chips épisodes présents/total + manquants/à venir pour
// les séries, puis — alignés à droite sur la même ligne — la note, les boutons
// recherche/manquants/lien TVDB et la croix de fermeture, tous en 30 px dans la
// langue .btn-small/.close-btn du reste du site. En dessous : ligne méta
// (genres, date, cert, durée, taille, sonde média) puis casting.
function libDetailHeadHtml(item, key) {
    const decor = libCardDecor(item, key);
    const meta = item.meta || {};
    const p = meta.poster && meta.poster !== 'N/A' ? meta.poster : '';
    const poster = p
        ? `<img class="lib-detail-poster" src="${esc(p)}" alt="" referrerpolicy="no-referrer" onerror="this.style.display='none'">`
        : `<div class="lib-detail-poster lib-card-poster--ph"><i class="mdi ${item.type === 'series' ? 'mdi-television-box-outline' : 'mdi-filmstrip'}"></i></div>`;
    const rating = meta.rating != null && meta.rating !== ''
        ? `<span class="chip chip-rating lib-detail-rating">★ ${esc(meta.rating)}</span>` : '';
    const isSeries = item.type === 'series';
    const metas = libDetailMetaChips(item);
    const close = `<button class="close-btn lib-detail-close" title="${esc(tr('lib_detail_close'))}" onclick="libDetailClose()"><i class="mdi mdi-close"></i></button>`;
    return `${poster}
        <div class="lib-detail-headinfo">
            <div class="lib-detail-titlerow">
                ${isSeries ? '' : decor.left}
                <div class="lib-card-title" title="${esc(decor.title)}">${esc(decor.title)}</div>
                <div class="lib-detail-headsub">
                    ${decor.flags}
                    ${isSeries ? libDetailEpsChips(item) : ''}
                    ${rating}
                </div>
                <span class="lib-detail-actions">${libDetailActionsHtml(item)}</span>
                ${close}
            </div>
            ${metas.genres ? `<div class="lib-detail-metaline">${metas.genres}</div>` : ''}
            ${metas.tech ? `<div class="lib-detail-metaline">${metas.tech}</div>` : ''}
            <div class="lib-detail-casting"></div>
        </div>`;
}

// Rangée épisodes d'une série sous la note : présents/total, puis compte
// manquants (rouge) et à venir (jaune) quand ils existent.
function libDetailEpsChips(item) {
    const pp = item.ep_present, tt = item.ep_total, up = item.ep_upcoming || 0;
    if (pp == null || !tt) return '';
    const miss = Math.max(0, tt - pp);
    const cls = miss > 0 ? ' lib-card-count--missing' : (up > 0 ? ' lib-card-count--upcoming' : '');
    let html = `<span class="lib-card-count${cls}" title="${pp}/${tt} ${esc(tr('lib_episodes'))}">${pp}/${tt}</span>`;
    if (miss > 0) html += `<span class="lib-card-count lib-card-count--missing" title="${miss} ${esc(tr('lib_missing_episodes'))}">${miss}</span>`;
    if (up > 0) html += `<span class="lib-card-count lib-card-count--upcoming" title="${up} ${esc(tr('lib_upcoming_episodes'))}">${up}</span>`;
    return `<span class="lib-card-counts">${html}</span>`;
}

// Ligne méta de la popin sur DEUX rangées : genres seuls sur la première, puis
// date de sortie, cert, durée, taille et sonde média (résolution/source/
// profondeur/codec/audio/sous-titres) sur la seconde — chips de la même langue
// que l'arbre et les lignes d'épisodes ; la note est au titre.
function libDetailMetaChips(item) {
    const meta = item.meta || {};
    const genres = [];
    String(meta.genres || '').split(',').forEach(v => {
        v = v.trim(); if (v) genres.push(`<span class="chip chip-genre">${esc(v)}</span>`);
    });
    const tech = [];
    const date = meta.date ? String(meta.date) : '';
    if (date.length > 4) tech.push(`<span class="chip chip-date">${esc(date.slice(0, 10))}</span>`);
    else if (meta.year) tech.push(`<span class="chip chip-date">${esc(String(meta.year))}</span>`);
    if (meta.certification) tech.push(`<span class="chip chip-cert">${esc(meta.certification)}</span>`);
    if (meta.runtime) tech.push(`<span class="chip chip-runtime">${esc(meta.runtime)}</span>`);
    if (item.size) tech.push(`<span class="chip chip-size">${esc(formatBytes(item.size))}</span>`);
    const media = item.media;
    if (media) {
        const txt = [media.res, media.source, media.depth, media.vcodec, media.audio, media.subs]
            .filter(Boolean).map(esc).join(' · ');
        if (txt) tech.push(`<span class="chip chip-media" title="Fichier média">${txt}</span>`);
    }
    return {genres: genres.join(''), tech: tech.join('')};
}

// Boutons d'action du head (même ligne que la note) : recherche TVDB et lien
// TVDB — séries ET films, classes .btn-small comme les lignes de l'arbre ; le
// lien film passe kind=movie à l'endpoint. Les infos manquants/à venir vivent
// dans les pills de la rangée titre (libDetailEpsChips), pas ici.
function libDetailActionsHtml(item) {
    const search = `<button class="btn-small search" title="${esc(tr('lib_search_tvdb'))}" onclick="libDetailSearch(event)"><i class="mdi mdi-magnify"></i></button>`;
    const tvdb = libItemTvdb(item);
    const isSeries = item.type === 'series';
    const link = tvdb
        ? `<a class="btn-small lib-tvdb-link" href="/api/library/tvdb-link/${esc(tvdb)}${isSeries ? '' : '?kind=movie'}" target="_blank" rel="noopener noreferrer" title="${isSeries ? 'Ouvrir la série' : 'Ouvrir le film'} sur TVDB"><i class="mdi mdi-open-in-new"></i></a>`
        : '';
    return search + link;
}

// Recherche TVDB depuis le head de la popin (le bouton de carte lit sa carte ;
// ici on résout l'item par la clé du dialog : path pour un film, tvdb pour une
// série).
function libDetailSearch(ev) {
    ev.stopPropagation();
    const content = document.querySelector('#lib-detail-modal .lib-detail-content');
    if (!content) return;
    const item = content.dataset.mode === 'series'
        ? (libFlatItems || []).find(it => it.type === 'series' && libItemTvdb(it) === content.dataset.key)
        : (libFlatItems || []).find(it => it.path === content.dataset.key);
    if (!item) return;
    if (item.type === 'series') libManualSearchFolder(item.path, item.name);
    else libManualSearch(item.path);
}

// tvdb d'un item plat (meta, attribut interne, ou nom de dossier/fichier).
function libItemTvdb(item) {
    const meta = item.meta || {};
    let tv = String(meta.tvdb || item._tvdb || '');
    if (!tv) {
        const m = String(item.name || '').match(/\[tvdbid-(\d+)\]/i);
        if (m) tv = m[1];
    }
    return tv;
}

// imdb d'une série : meta de l'item plat d'abord, sinon le détail série (cache)
// qui expose meta.imdb (colonne BDD) — la fiche série s'en sert pour la fiche
// OMDb (casting/histoire) quand l'item plat n'a pas encore d'imdb enrichi.
function libSeriesImdb(item, tvdb) {
    const direct = String((item.meta || {}).imdb || '').toLowerCase();
    if (direct) return direct;
    const d = _gridDetailCache.get(tvdb);
    return String(((d && d.meta) || {}).imdb || '').toLowerCase();
}

// Colonne casting à droite de la jaquette (head de la popin) : remplie dès que
// la fiche OMDb (cache imdb+langue) porte des acteurs ; vide = colonne masquée.
function libDetailFillCasting(item, imdb) {
    const content = document.querySelector('#lib-detail-modal .lib-detail-content');
    if (!content) return;
    const col = content.querySelector('.lib-detail-casting');
    if (!col) return;
    const id = String(imdb || (item.meta || {}).imdb || '').toLowerCase();
    const d = id ? _gridMovieDetailCache.get(id + '|' + currentLang) : null;
    const actors = (d && d.actors) || [];
    col.innerHTML = actors.length
        ? `<h4>${esc(tr('lib_movie_cast'))}</h4><div class="lib-detail-casting-list">${actors.map(a => `<span>${esc(a)}</span>`).join('')}</div>`
        : '';
}

function libGridOpenSeries(ev, el) {
    ev.stopPropagation();
    const card = el.closest('.lib-card');
    if (!card) return;
    const item = libFlatItems ? libFlatItems.find(it => it.path === card.dataset.path) : null;
    if (!item) return;
    libOpenSeriesFor(item, card);
}



function libOpenSeriesFor(item, card) {
    const tvdb = libItemTvdb(item);
    if (!tvdb) return;
    document.querySelectorAll('.lib-card--open').forEach(c => c.classList.remove('lib-card--open'));
    libGridExpanded.clear();
    libGridExpandedSeasons.clear();
    libGridExpanded.add(tvdb);
    if (card) card.classList.add('lib-card--open');
    // Ouverture par défaut sur la saison 1 (si connue).
    const d = _gridDetailCache.get(tvdb);
    const seasons = (d && d.seasons) || [];
    const first = seasons.length ? Math.min(...seasons.map(s => s.number)) : 1;
    libGridExpandedSeasons.set(tvdb, first);
    libDetailShow('series', tvdb, libDetailHeadHtml(item, tvdb),
        '<div class="lib-series-story lib-movie-sec"></div><div class="lib-sd-seasons"></div><div class="lib-sd-eps"></div><div class="lib-sd-similar"></div>');
    libDetailUpdateSeriesBody(tvdb);
    libDetailUpdateSeriesStory(tvdb, item);
    if (_gridDetailCache.has(tvdb)) return;
    fetch(`/api/library/series/${encodeURIComponent(tvdb)}`)
        .then(r => r.json())
        .then(data => {
            if (!libGridExpanded.has(tvdb)) return;
            _gridDetailCache.set(tvdb, data);
            // Recaler la saison ouverte par défaut sur la saison 1 réelle.
            const s1 = (data.seasons || []).map(s => s.number).sort((a, b) => a - b)[0];
            if (s1 != null) libGridExpandedSeasons.set(tvdb, s1);
            libDetailUpdateSeriesBody(tvdb);
            // meta.imdb connu maintenant : casting + histoire de la série.
            libDetailUpdateSeriesStory(tvdb, item);
        })
        .catch(() => {
            if (!libGridExpanded.has(tvdb)) return;
            _gridDetailCache.set(tvdb, { error: true, seasons: [] });
            libDetailUpdateSeriesBody(tvdb);
        });
}

function libDetailUpdateSeriesBody(tvdb) {
    const content = document.querySelector('#lib-detail-modal .lib-detail-content');
    if (!content || content.dataset.mode !== 'series' || content.dataset.key !== tvdb) return;
    const seasons = content.querySelector('.lib-detail-body > .lib-sd-seasons');
    const eps = content.querySelector('.lib-detail-body > .lib-sd-eps');
    const sim = content.querySelector('.lib-detail-body > .lib-sd-similar');
    if (seasons) seasons.innerHTML = libSeasonsHtml(tvdb);
    if (sim) sim.innerHTML = libSeriesSimilarHtml(tvdb);
    if (eps) {
        eps.innerHTML = libEpsHtml(tvdb);
        eps.classList.remove('lib-sd-eps--swap');
        void eps.offsetWidth;
        eps.classList.add('lib-sd-eps--swap');
    }
}

// ── Fiche film : histoire + casting (OMDb) + similaires de la bibliothèque ────
function libGridOpenMovie(ev, el) {
    ev.stopPropagation();
    const card = el.closest('.lib-card');
    if (!card) return;
    const item = libFlatItems ? libFlatItems.find(it => it.path === card.dataset.path) : null;
    if (!item) return;
    libOpenMovieFor(item, card);
}



function libOpenMovieFor(item, card) {
    document.querySelectorAll('.lib-card--open').forEach(c => c.classList.remove('lib-card--open'));
    libGridExpanded.clear();
    libGridExpandedSeasons.clear();
    const imdb = String((item.meta || {}).imdb || '').toLowerCase();
    if (imdb) libGridExpanded.add(imdb);
    if (card) card.classList.add('lib-card--open');
    libDetailShow('movie', item.path, libDetailHeadHtml(item, imdb),
        '<div class="lib-movie-body"><div class="lib-sd-eps-empty"><span class="lib-spinner"></span></div></div>');
    const ck = imdb + '|' + currentLang;
    const cached = imdb ? _gridMovieDetailCache.get(ck) : null;
    if (cached) { libDetailUpdateMovieBody(item.path); return; }
    if (!imdb) { libDetailUpdateMovieBody(item.path); return; }
    const tvdbQ = encodeURIComponent(String((item.meta || {}).tvdb || ''));
    fetch(`/api/library/movie/${encodeURIComponent(imdb)}?lang=${encodeURIComponent(currentLang)}&tvdb=${tvdbQ}&type=movie`)
        .then(r => r.json())
        .then(data => { _gridMovieDetailCache.set(ck, data); libDetailUpdateMovieBody(item.path); })
        .catch(() => { _gridMovieDetailCache.set(ck, { error: true }); libDetailUpdateMovieBody(item.path); });
}

// Histoire d'une série dans la popin : même source OMDb (par imdb de la série)
// que les films, dans la langue du site ; section masquée sans plot.
function libDetailUpdateSeriesStory(tvdb, item) {
    const content = document.querySelector('#lib-detail-modal .lib-detail-content');
    if (!content || content.dataset.mode !== 'series' || content.dataset.key !== tvdb) return;
    const sec = content.querySelector('.lib-detail-body > .lib-series-story');
    if (!sec) return;
    const imdb = libSeriesImdb(item, tvdb);
    const ck = imdb + '|' + currentLang;
    const d = imdb ? _gridMovieDetailCache.get(ck) : null;
    if (!d) {
        sec.innerHTML = '';
        if (imdb) {
            const tvdbQ = encodeURIComponent(String((item.meta || {}).tvdb || item._tvdb || ''));
            fetch(`/api/library/movie/${encodeURIComponent(imdb)}?lang=${encodeURIComponent(currentLang)}&tvdb=${tvdbQ}&type=series`)
                .then(r => r.json())
                .then(data => { _gridMovieDetailCache.set(ck, data); libDetailUpdateSeriesStory(tvdb, item); })
                .catch(() => {});
        }
        return;
    }
    const plot = d.error ? '' : (d.plot || '');
    sec.innerHTML = plot ? `<h4>${esc(tr('lib_movie_story'))}</h4><p>${esc(plot)}</p>` : '';
    libDetailFillCasting(item, imdb);
}

// Similaires : films de la bibliothèque partageant au moins un genre, triés par
// nombre de genres communs puis note — zéro requête, calcul client instantané.
function libSimilarMovies(item) {
    if (!item || !libFlatItems) return [];
    const genres = String((item.meta || {}).genres || '').split(',').map(g => g.trim().toLowerCase()).filter(Boolean);
    if (!genres.length) return [];
    return libFlatItems
        .filter(it => it.type === 'movie' && it.path !== item.path)
        .map(it => ({
            it,
            overlap: String((it.meta || {}).genres || '').split(',')
                .map(g => g.trim().toLowerCase()).filter(g => genres.includes(g)).length,
        }))
        .filter(x => x.overlap > 0)
        .sort((a, b) => b.overlap - a.overlap
            || (parseFloat(b.it.meta && b.it.meta.rating) || 0) - (parseFloat(a.it.meta && a.it.meta.rating) || 0))
        .slice(0, 6)
        .map(x => x.it);
}

// Similaires séries : même calcul que les films (recouvrement de genres),
// restreint aux séries de la bibliothèque.
function libSimilarSeries(item) {
    if (!item || !libFlatItems) return [];
    const genres = String((item.meta || {}).genres || '').split(',').map(g => g.trim().toLowerCase()).filter(Boolean);
    if (!genres.length) return [];
    return libFlatItems
        .filter(it => it.type === 'series' && it.path !== item.path)
        .map(it => ({
            it,
            overlap: String((it.meta || {}).genres || '').split(',')
                .map(g => g.trim().toLowerCase()).filter(g => genres.includes(g)).length,
        }))
        .filter(x => x.overlap > 0)
        .sort((a, b) => b.overlap - a.overlap
            || (parseFloat(b.it.meta && b.it.meta.rating) || 0) - (parseFloat(a.it.meta && a.it.meta.rating) || 0))
        .slice(0, 6)
        .map(x => x.it);
}

function libSeriesSimilarHtml(tvdb) {
    const item = libFlatItems ? libFlatItems.find(it => it.type === 'series' && libItemTvdb(it) === tvdb) : null;
    const similar = libSimilarSeries(item);
    if (!similar.length) return '';
    return `<div class="lib-movie-sec"><h4>${esc(tr('lib_series_similar'))}</h4>`
        + `<div class="lib-movie-similar">${similar.map((it, i) => libCardHtml(it, i, {maxGenres: 3})).join('')}</div></div>`;
}

function libDetailUpdateMovieBody(path) {
    const content = document.querySelector('#lib-detail-modal .lib-detail-content');
    if (!content || content.dataset.mode !== 'movie' || content.dataset.key !== path) return;
    const body = content.querySelector('.lib-detail-body');
    const item = libFlatItems ? libFlatItems.find(it => it.path === path) : null;
    const imdb = item ? String((item.meta || {}).imdb || '').toLowerCase() : '';
    const d = imdb ? _gridMovieDetailCache.get(imdb + '|' + currentLang) : null;
    if (!d) {
        body.innerHTML = '<div class="lib-movie-body"><div class="lib-sd-eps-empty"><span class="lib-spinner"></span></div></div>';
        return;
    }
    const plot = d.error ? '' : (d.plot || '');
    const similar = libSimilarMovies(item);
    let html = '<div class="lib-movie-body">';
    if (plot) html += `<div class="lib-movie-sec"><h4>${esc(tr('lib_movie_story'))}</h4><p>${esc(plot)}</p></div>`;
    if (similar.length) html += `<div class="lib-movie-sec"><h4>${esc(tr('lib_movie_similar'))}</h4><div class="lib-movie-similar">${similar.map((it, i) => libCardHtml(it, i, {maxGenres: 3})).join('')}</div></div>`;
    if (!plot && !similar.length) html += `<div class="lib-sd-eps-empty">${esc(tr('lib_grid_empty'))}</div>`;
    html += '</div>';
    body.innerHTML = html;
    libDetailFillCasting(item, imdb);
}

function libGridReplaceCard(oldCard, html) {
    const frag = document.createElement('div');
    frag.innerHTML = html;
    const next = frag.firstElementChild;
    if (!next) return null;
    oldCard.replaceWith(next);
    return next;
}

function updateLibGridSeriesTile(oldPath, newPath, name, meta, tvdbid) {
    if (!libFlatItems) return;
    const id = String(tvdbid || meta.tvdb || meta.tvdbid || '');
    const item = libFlatItems.find(candidate => candidate.type === 'series'
        && (candidate.path === oldPath || candidate.path === newPath
            || (id && String(candidate._tvdb || candidate.meta?.tvdb || '') === id)));
    if (!item) return;
    const card = [...document.querySelectorAll('.lib-card[data-path]')].find(candidate =>
        candidate.dataset.path === oldPath || candidate.dataset.path === newPath
        || (id && candidate.dataset.tvdb === id));
    const previousId = String(item._tvdb || item.meta?.tvdb || '');
    const nextMeta = { ...(item.meta || {}) };
    if (id && previousId && id !== previousId) {
        ['rating', 'date', 'genres', 'certification', 'runtime', 'poster', 'imdb', 'imdbid', 'tmdb', 'tmdbid']
            .forEach(key => delete nextMeta[key]);
    }
    item.path = newPath;
    item.name = name;
    item.meta = { ...nextMeta, ...meta };
    if (id) {
        item._tvdb = id;
        item.meta.tvdb = id;
    }
    item._imdb = item.meta.imdb || '';
    if (id && previousId && id !== previousId) {
        libGridExpanded.delete(previousId);
        libGridExpandedSeasons.delete(previousId);
    }

    const visible = libFlatItems.filter(libGridItemVisible).sort(libGridCmp);
    const seriesItems = visible.filter(candidate => candidate.type === 'series');
    libGridVisibleItems = {
        movie: visible.filter(candidate => candidate.type === 'movie'),
        series: seriesItems,
    };
    _gridVisibleSig = visible.map(candidate => candidate.path).join('|');
    const count = Math.min(libGridRenderedCount.series, seriesItems.length);
    const index = seriesItems.indexOf(item);
    const grid = card?.parentElement
        || document.querySelector('#library-grid .lib-grid-section[data-key="series"] .lib-grid');
    if (!grid) {
        _gridRenderSig = null;
        return;
    }
    _gridRenderSig = [libSortKey, libSortDir, _gridVisibleSig].join('¦');
    const findCard = candidate => [...document.querySelectorAll('.lib-card[data-path]')].find(element =>
        element.dataset.path === candidate.path
        || (candidate._tvdb && element.dataset.tvdb === String(candidate._tvdb)));
    const createCard = (candidate, itemIndex) => {
        const wrapper = document.createElement('div');
        wrapper.innerHTML = libCardHtml(candidate, itemIndex);
        return wrapper.firstElementChild;
    };
    const insertCard = (element, itemIndex) => {
        const next = seriesItems.slice(itemIndex + 1, count).map(findCard).find(Boolean);
        if (next) grid.insertBefore(element, next);
        else grid.appendChild(element);
    };
    const updateLoadMore = () => {
        const button = grid.parentElement?.querySelector('.lib-grid-load-more');
        if (!button) return;
        const shown = Math.min(libGridRenderedCount.series, seriesItems.length);
        if (shown >= seriesItems.length) button.remove();
        else button.textContent = `${tr('lib_grid_load_more')} (${shown}/${seriesItems.length})`;
    };
    if (card && index < 0) {
        card.remove();
        libGridRenderedCount.series = Math.min(Math.max(0, count - 1), seriesItems.length);
        if (!seriesItems.length) grid.closest('.lib-grid-section')?.remove();
        updateLoadMore();
        return;
    }
    if (card && index >= count) {
        card.remove();
        const promotedIndex = count - 1;
        const promoted = seriesItems[promotedIndex];
        if (promoted && !findCard(promoted)) {
            const element = createCard(promoted, promotedIndex);
            if (element) grid.appendChild(element);
        }
        return;
    }
    const updatedCard = card
        ? libGridReplaceCard(card, libCardHtml(item, index))
        : (index >= 0 && index < count ? createCard(item, index) : null);
    if (updatedCard) insertCard(updatedCard, index);
    if (!card && updatedCard && count > 0) {
        const last = findCard(seriesItems[count - 1]);
        if (last && last !== updatedCard) last.remove();
    }
    if (updatedCard) collectGridEnrich([item]);
    collectGridEnrich([item]);
}

function libGridOpenSeason(ev, tvdb, num) {
    ev.stopPropagation();
    if (!libGridExpanded.has(tvdb)) return;
    const cur = libGridExpandedSeasons.get(tvdb);
    if (cur === num) libGridExpandedSeasons.delete(tvdb);
    else libGridExpandedSeasons.set(tvdb, num);
    // Mise à jour ciblée dans la popin (pas de re-render global : évite le
    // clignotement des posters) — classes des saisons + liste d'épisodes.
    const content = document.querySelector('#lib-detail-modal .lib-detail-content');
    if (!content || content.dataset.mode !== 'series' || content.dataset.key !== tvdb) { renderLibGrid(); return; }
    const openSeason = libGridExpandedSeasons.get(tvdb);
    content.querySelectorAll('.lib-sd-season').forEach(b => {
        b.classList.toggle('lib-sd-season--active', parseInt(b.dataset.season, 10) === openSeason);
    });
    const eps = content.querySelector('.lib-detail-body > .lib-sd-eps');
    if (eps) {
        eps.innerHTML = libEpsHtml(tvdb);
        eps.classList.remove('lib-sd-eps--swap');
        void eps.offsetWidth;
        eps.classList.add('lib-sd-eps--swap');
    }
}

function libSeasonRowHtml(tvdb, season, openSeason) {
    const p = season.poster && season.poster !== 'N/A' ? season.poster : '';
    const jacket = p
        ? `<img class="lib-sd-season-jacket" src="${esc(p)}" alt="" loading="lazy" referrerpolicy="no-referrer" onerror="this.style.visibility='hidden'">`
        : `<div class="lib-sd-season-jacket lib-sd-season-jacket--ph"><i class="mdi mdi-television-play"></i></div>`;
    const counts = [`<span class="lib-sd-count">${season.present}/${season.total}</span>`];
    if (season.missing > 0) counts.push(`<span class="lib-sd-count lib-sd-count--missing" title="${season.missing} ${tr('lib_episodes')} manquants">${season.missing} <i class="mdi mdi-alert-circle-outline"></i></span>`);
    if (season.upcoming > 0) counts.push(`<span class="lib-sd-count lib-sd-count--upcoming" title="${season.upcoming} ${tr('lib_episodes')} à venir">${season.upcoming} <i class="mdi mdi-clock-outline"></i></span>`);
    return `<button class="lib-sd-season${openSeason === season.number ? ' lib-sd-season--active' : ''}" data-season="${season.number}" onclick="libGridOpenSeason(event, '${esc(tvdb)}', ${season.number})">
        ${jacket}
        <span class="lib-sd-season-info">
            <span class="lib-sd-season-name">${esc(tr('lib_grid_season'))} ${esc(season.number)}</span>
            <span class="lib-sd-counts">${counts.join('')}</span>
        </span>
    </button>`;
}

function libEpRowHtml(ep) {
    const icon = ep.state === 'present' ? 'mdi-check' : (ep.state === 'upcoming' ? 'mdi-clock-outline' : 'mdi-minus');
    const label = `S${String(ep.s).padStart(2, '0')}E${String(ep.e).padStart(2, '0')}`;
    const size = ep.files && ep.files.length ? esc(formatBytes(ep.files.reduce((a, f) => a + (f.size || 0), 0))) : '';
    const rating = ep.rating ? `<span class="chip chip-rating">★ ${esc(ep.rating)}</span>` : '';
    const runtime = ep.runtime ? `<span class="chip chip-runtime">${esc(ep.runtime)}</span>` : '';
    const date = ep.airdate ? `<span class="chip chip-epdate">${esc(ep.airdate)}</span>` : '';
    const filename = ep.files && ep.files.length ? esc(ep.files[0].name) : '';
    // Média du premier fichier : résolution/source/codec, audio, sous-titres.
    const media = ep.files && ep.files.length ? ep.files[0].media : null;
    const mediaTxt = media
        ? [media.res, media.source, media.depth, media.vcodec, media.audio, media.subs].filter(Boolean).map(esc).join(' · ')
        : '';
    const mediaChip = mediaTxt ? `<span class="chip chip-media" title="Fichier média">${mediaTxt}</span>` : '';
    return `<div class="lib-ep-row lib-ep-row--${ep.state}" title="${esc(ep.title || '')}${filename ? ' — ' + filename : ''}">
        <i class="mdi ${icon} lib-ep-state"></i>
        <span class="lib-ep-label">${label}</span>
        <span class="lib-ep-title">${esc(ep.title || '')}</span>
        <span class="lib-ep-chips">${mediaChip}${rating}${runtime}${date}</span>
        ${size ? `<span class="lib-ep-size">${size}</span>` : ''}
    </div>`;
}

function libSeasonsHtml(tvdb) {
    const d = _gridDetailCache.get(tvdb);
    if (!d) return `<div class="lib-sd-eps-empty"><span class="lib-spinner"></span></div>`;
    if (d.error) return `<div class="lib-sd-eps-empty">${esc(tr('lib_grid_empty'))}</div>`;
    const seasons = d.seasons || [];
    const openSeason = libGridExpandedSeasons.get(tvdb);
    return seasons.length
        ? seasons.map(s => libSeasonRowHtml(tvdb, s, openSeason)).join('')
        : `<div class="lib-sd-eps-empty">${esc(tr('lib_grid_empty'))}</div>`;
}

function libEpsHtml(tvdb) {
    const d = _gridDetailCache.get(tvdb);
    if (!d || d.error) return '';
    const openSeason = libGridExpandedSeasons.get(tvdb);
    if (openSeason == null) return '';
    const season = (d.seasons || []).find(s => s.number === openSeason);
    if (!season) return '';
    const eps = season.episodes || [];
    // La jacket et les comptes vivent dans la colonne des saisons (à gauche) ;
    // la liste d'épisodes commence directement par ses lignes.
    if (!eps.length) return `<div class="lib-sd-eps-empty">${esc(tr('lib_grid_empty'))}</div>`;
    return eps.map(libEpRowHtml).join('');
}

// Sections toujours dépliées : le titre porte l'icône, le libellé et le compte,
// sans comportement repliable.
function libGridSectionHtml(labelHtml, items, key) {
    const emptyLabel = key === 'movie' ? 'lib_grid_empty_movies' : 'lib_grid_empty_series';
    const count = Math.min(libGridRenderedCount[key] || LIB_GRID_PAGE_SIZE, items.length);
    libGridRenderedCount[key] = count;
    const body = items.length
        ? `<div class="lib-grid">${items.slice(0, count).map((it, i) => libCardHtml(it, i)).join('')}</div>
            ${libGridLoadMoreButton(key, count, items.length)}`
        : `<div class="lib-grid"><div class="empty-state">${tr(emptyLabel)}</div></div>`;
    return `<section class="lib-grid-section" data-key="${key}">
        <div class="lib-grid-section-head">
            ${labelHtml}
            <span class="lib-grid-section-count">${items.length}</span>
        </div>
        <div class="lib-grid-section-body">${body}</div>
    </section>`;
}

function libGridSeriesSectionHtml(series) {
    const count = Math.min(libGridRenderedCount.series || LIB_GRID_PAGE_SIZE, series.length);
    libGridRenderedCount.series = count;
    return `<section class="lib-grid-section" data-key="series">
        <div class="lib-grid-section-head">
            <i class="mdi mdi-television"></i> ${tr('lib_grid_series')}
            <span class="lib-grid-section-count">${series.length}</span>
        </div>
        <div class="lib-grid-section-body">
            <div class="lib-grid">${series.slice(0, count).map((it, i) => libCardHtml(it, i)).join('')}</div>
            ${libGridLoadMoreButton('series', count, series.length)}
        </div>
    </section>`;
}

function libGridLoadMoreButton(key, count, total) {
    if (count >= total) return '';
    return `<button type="button" class="btn btn-secondary lib-grid-load-more" data-grid-key="${key}" onclick="libGridLoadMore('${key}')">
        ${esc(tr('lib_grid_load_more'))} (${count}/${total})
    </button>`;
}

function observeLibGridLoadMore(container) {
    if (typeof IntersectionObserver === 'undefined') return;
    if (!_gridLoadObserver) {
        _gridLoadObserver = new IntersectionObserver(entries => {
            entries.forEach(entry => {
                if (!entry.isIntersecting) return;
                _gridLoadObserver.unobserve(entry.target);
                libGridLoadMore(entry.target.dataset.gridKey);
            });
        }, { rootMargin: '400px 0px' });
    }
    container.querySelectorAll('.lib-grid-load-more').forEach(button => _gridLoadObserver.observe(button));
}

function libGridLoadMore(key) {
    const items = libGridVisibleItems[key] || [];
    const section = document.querySelector(`#library-grid .lib-grid-section[data-key="${key}"]`);
    const grid = section?.querySelector('.lib-grid');
    const button = section?.querySelector('.lib-grid-load-more');
    if (!grid || !button || button.disabled) return;
    button.disabled = true;
    _gridLoadObserver?.unobserve(button);

    const start = libGridRenderedCount[key];
    const end = Math.min(start + LIB_GRID_PAGE_SIZE, items.length);
    const nextItems = items.slice(start, end);
    const html = nextItems.map((item, index) => libCardHtml(item, start + index)).join('');
    grid.insertAdjacentHTML('beforeend', html);
    libGridRenderedCount[key] = end;
    collectGridEnrich(nextItems);

    if (end >= items.length) button.remove();
    else {
        button.textContent = `${tr('lib_grid_load_more')} (${end}/${items.length})`;
        button.disabled = false;
        if (_gridLoadObserver) _gridLoadObserver.observe(button);
    }
}

function renderLibGrid() {
    const container = document.getElementById('library-grid');
    if (!container) return;
    if (!libFlatItems) return;
    _gridFlags = libComputeFlagMap(libFlatItems);
    scheduleLibSeriesWarm();
    const visible = libFlatItems.filter(libGridItemVisible).sort(libGridCmp);
    // Signature du contenu affiché : si identique au rendu précédent, on ne
    // reconstruit pas le DOM (pas de rechargement des posters / clignotement).
    const sig = [libSortKey, libSortDir, libTypeFilter, visible.map(it => it.path).join('|')].join('¦');
    if (sig === _gridRenderSig) return;
    _gridRenderSig = sig;
    const visibleSig = visible.map(it => it.path).join('|');
    if (visibleSig !== _gridVisibleSig) libGridRenderedCount = { movie: 0, series: 0 };
    _gridVisibleSig = visibleSig;
    const movies = libTypeFilter === 'tv' ? [] : visible.filter(it => it.type === 'movie');
    const series = libTypeFilter === 'movie' ? [] : visible.filter(it => it.type === 'series');
    libGridVisibleItems = { movie: movies, series };
    _gridLoadObserver?.disconnect();
    if (!libFlatItems.length) {
        container.innerHTML = `<div class="empty-state">${tr('lib_grid_empty')}</div>`;
        return;
    }
    if (!movies.length && !series.length) {
        container.innerHTML = `<div class="empty-state lib-grid-empty">
            <span>${esc(tr('lib_grid_no_matches'))}</span>
            <button class="btn btn-secondary" onclick="resetLibFilters()">${esc(tr('lib_filter_reset'))}</button>
        </div>`;
        return;
    }
    let html = '';
    if (movies.length) {
        html += libGridSectionHtml(`<i class="mdi mdi-movie"></i> ${tr('lib_grid_movies')}`, movies, 'movie');
    }
    if (series.length) {
        // Séries ouvertes : cartes expandées in-line dans la grille (pleine
        // largeur, saisons + épisodes en dessous) ; les autres restent cliquables.
        html += libGridSeriesSectionHtml(series);
    }
    container.innerHTML = html;
    observeLibGridLoadMore(container);
    collectGridEnrich();
}

function applyLibGridFilter() {
    if (!_gridLoaded) return;
    // Debounce : pendant le drag des sliders, un seul re-render à la fin
    // (le sig check de renderLibGrid évite de plus les rebuilds inutiles).
    if (_gridFilterTimer) return;
    _gridFilterTimer = setTimeout(() => { _gridFilterTimer = null; renderLibGrid(); }, 120);
}

function loadLibGrid(force) {
    if (libFlatItems && !force && Date.now() - _gridTs < LIB_GRID_TTL) {
        collectLibFacets();
        renderLibGrid();
        return Promise.resolve(libFlatItems);
    }
    if (_gridFetchPromise && !force) return _gridFetchPromise;
    if (_gridFetchController) _gridFetchController.abort();
    const controller = new AbortController();
    _gridFetchController = controller;
    const seq = ++_gridFetchSeq;
    const grid = document.getElementById('library-grid');
    if (libFlatItems) renderLibGrid();
    else if (grid) grid.innerHTML = `<div class="skeleton-grid">${'<div class="skeleton skeleton-card"></div>'.repeat(8)}</div>`;
    const promise = fetch('/api/library/flat', { signal: controller.signal })
        .then(r => {
            if (!r.ok) throw new Error(`HTTP ${r.status}`);
            if (!(r.headers.get('content-type') || '').includes('application/json'))
                throw new Error(tr('lib_grid_invalid_response'));
            return r.json();
        })
        .then(data => {
            if (seq !== _gridFetchSeq) return;
            if (!Array.isArray(data.items)) throw new Error(tr('lib_grid_invalid_response'));
            libFlatItems = data.items.map(it => ({ ...it, _imdb: (it.meta && it.meta.imdb) || '', _tvdb: (it.meta && it.meta.tvdb) || '' }));
            _gridLoaded = true;
            _gridTs = Date.now();
            scheduleLibGridCacheSave();
            _gridRenderSig = null;
            _gridVisibleSig = null;
            collectLibFacets();
            renderLibGrid();
        })
        .catch(error => {
            if (seq !== _gridFetchSeq) return;
            if (error.name === 'AbortError') return;
            console.error('Library grid load failed:', error);
            if (!libFlatItems && grid) grid.innerHTML = `<div class="message error lib-grid-load-error">
                <strong>${esc(tr('lib_grid_load_error'))}</strong>
                <small>${esc(error.message)}</small>
                <button class="btn btn-secondary" onclick="loadLibGrid(true)">${esc(tr('btn_refresh_library'))}</button>
            </div>`;
        })
        .finally(() => {
            if (seq === _gridFetchSeq) {
                _gridFetchPromise = null;
                _gridFetchController = null;
            }
        });
    _gridFetchPromise = promise;
    return promise;
}

// Enrichissement (note/genres/poster manquants) des items de la grille :
// file throttlée commune à l'arbre (120 IDs/120 TVDB par batch + délai).
function collectGridEnrich(items) {
    if (!libFlatItems) return;
    const candidates = items || [
        ...libGridVisibleItems.movie.slice(0, libGridRenderedCount.movie),
        ...libGridVisibleItems.series.slice(0, libGridRenderedCount.series),
    ];
    const ids = [];
    const tvdbIds = [];
    for (const it of candidates) {
        const m = it.meta || {};
        if (it.type === 'series') {
            if (it._tvdb && !m.rating) tvdbIds.push(it._tvdb);
        } else if (it._imdb && !m.rating) {
            ids.push(it._imdb);
        }
    }
    if (ids.length || tvdbIds.length) enqueueLibraryEnrich(ids, tvdbIds);
}

// Appliqué par applyEnrichResults (lib-enrich.js) : met à jour la liste plate.
window.libGridApplyEnrich = (results) => {
    if (!libFlatItems) return;
    const changed = [];
    libFlatItems.forEach(it => {
        let en = null;
        if (it._imdb && results[it._imdb]) en = results[it._imdb];
        if (it._tvdb && results['tvdb:' + it._tvdb]) en = results['tvdb:' + it._tvdb];
        if (!en) return;
        const m = it.meta || {};
        if (en.imdb) { m.imdb = en.imdb; it._imdb = en.imdb; }
        if (en.rating) m.rating = en.rating;
        if (en.date) m.date = en.date;
        if (en.genres) m.genres = en.genres;
        if (en.certification) m.certification = en.certification;
        if (en.runtime && !m.runtime) m.runtime = en.runtime;
        if (en.poster && !m.poster) m.poster = en.poster;
        it.meta = m;
        changed.push(it);
    });
    if (!changed.length) return;
    scheduleLibGridCacheSave();
    // Les drapeaux dépendent de la meta (poster/note) : recalculer avant de
    // re-rendre les cartes touchées pour que « sans info » s'efface.
    _gridFlags = libComputeFlagMap(libFlatItems);
    // Update in-place des cartes touchées (pas de re-render global).
    for (const it of changed) {
        const card = document.querySelector(`.lib-card[data-path="${CSS.escape(it.path)}"]`);
        if (!card) continue;
        libGridReplaceCard(card, libCardHtml(it, card.dataset.i || 0));
    }
    // Head de la popin ouverte : rafraîchi avec la meta enrichie.
    const content = document.querySelector('#lib-detail-modal .lib-detail-content');
    if (content) {
        const open = libFlatItems.find(x => x.path === content.dataset.key);
        if (open) {
            const key = content.dataset.mode === 'series'
                ? String((open.meta && open.meta.tvdb) || open._tvdb || '')
                : String((open.meta && open.meta.imdb) || '').toLowerCase();
            if (key) libDetailRefreshHead(open, key, content.dataset.mode);
        }
    }
};

function libDetailRefreshHead(item, key, mode) {
    const content = document.querySelector('#lib-detail-modal .lib-detail-content');
    if (!content || content.dataset.mode !== mode || content.dataset.key !== key) return;
    content.querySelector('.lib-detail-head').innerHTML = libDetailHeadHtml(item, key);
}

document.addEventListener('DOMContentLoaded', () => {
    loadLibGrid();
});
