// ── Bibliothèque : état global, méta, tri, warm, renommage ────────────────────
// La grille (lib-view.js) est l'unique vue de la bibliothèque. Ce fichier garde
// l'état partagé avec la barre latérale (filtres, facettes, tri), les puces
// méta utilisées par les cartes, et les actions globales (rafraîchissement,
// renommage de série).

let libFilter = 'all';
const LIB_TYPE_KEY = 'cleanflick_lib_type';
// Deux types seulement : Films ou Séries (plus de « Tous »). Le choix est
// persisté ; la grille ne garde que la section correspondante.
let libTypeFilter = (function () {
    try { return localStorage.getItem(LIB_TYPE_KEY) === 'tv' ? 'tv' : 'movie'; }
    catch (e) { return 'movie'; }
})();
let libSearchQuery = '';
let libGenreFilter = new Set();
let libAgeRange = null;      // [iMin, iMax] indices AGE_BUCKETS, ou null
let libSizeRange = null;     // [minOctets, maxOctets], ou null
let libRatingRange = null;   // [min, max] 0-10, ou null
let libDateRange = null;     // [anneeMin, anneeMax], ou null
let libMissingOnly = false;
const LIB_TAB_KEY = 'cleanflick_active_tab';

// ── Métadonnées : affichage ──────────────────────────────────────────────────
function metaChips(meta, opts = {}) {
    const isEp = !!(meta && meta.episode);
    const chips = [];
    if (meta) {
        if (isEp) chips.push(`<span class="chip chip-ep">${esc(meta.episode)}${meta.episode_name ? ' ' + esc(meta.episode_name) : ''}</span>`);
        if (!isEp && meta.rating != null && meta.rating !== '') chips.push(`<span class="chip chip-rating">★ ${esc(meta.rating)}</span>`);
        if (meta.episode_rating != null && meta.episode_rating !== '') chips.push(`<span class="chip chip-rating">★ ${esc(meta.episode_rating)}</span>`);
        if (isEp) {
            if (meta.episode_date) chips.push(`<span class="chip chip-epdate">ép. ${esc(meta.episode_date.slice(0, 10))}</span>`);
            if (opts.dur_pending) chips.push(`<span class="chip chip-runtime chip-duration-pending"><span class="lib-spinner lib-spinner--chip"></span> min</span>`);
            else if (meta.episode_runtime) chips.push(`<span class="chip chip-runtime">${esc(meta.episode_runtime)}</span>`);
        } else {
            const date = meta.date || '';
            if (date.length > 4) chips.push(`<span class="chip chip-date">${esc(date.slice(0, 10))}</span>`);
            else if (meta.year) chips.push(`<span class="chip chip-date">${esc(String(meta.year))}</span>`);
            if (opts.dur_pending) chips.push(`<span class="chip chip-runtime chip-duration-pending"><span class="lib-spinner lib-spinner--chip"></span> min</span>`);
            else if (meta.runtime) chips.push(`<span class="chip chip-runtime">${esc(meta.runtime)}</span>`);
        }
        if (meta.certification) chips.push(`<span class="chip chip-cert">${esc(meta.certification)}</span>`);
        if (meta.genres) {
            // opts.maxGenres borne la liste (bandeaux similaires) pour éviter
            // les méta à rallonge ; sans option, tous les genres.
            const gens = String(meta.genres).split(',').map(g => g.trim()).filter(Boolean);
            gens.slice(0, opts.maxGenres || gens.length).forEach(v =>
                chips.push(`<span class="chip chip-genre">${esc(v)}</span>`));
        }
    } else if (opts.dur_pending) {
        chips.push(`<span class="chip chip-runtime chip-duration-pending"><span class="lib-spinner lib-spinner--chip"></span> min</span>`);
    }
    return chips.join('');
}

// ── Titre d'affichage standardisé ────────────────────────────────────────────
// Nom de base du dossier (avant « (… »/« [… ») : « Pokemon - (Pokemon) [tvdbid-21025] »
// -> « Pokemon ». Repli : meta.title, puis le nom brut nettoyé.
function libDisplayTitle(name, metaTitle) {
    const s = String(name || '').trim();
    const m = s.match(/^(.*?)\s*[\(\[]/);
    const base = (m ? m[1] : s).replace(/[-–]\s*$/, '').replace(/\s{2,}/g, ' ').trim();
    return base || (metaTitle ? String(metaTitle).trim() : '') || s;
}

// ── Tri ──────────────────────────────────────────────────────────────────────
let libSortKey = 'name';
let libSortDir = 'asc';

function setLibSort(key) {
    if (libSortKey === key) {
        libSortDir = libSortDir === 'asc' ? 'desc' : 'asc';
    } else {
        libSortKey = key;
        libSortDir = 'asc';
    }
    updateLibSortButtons();
    reSortLib();
}

function updateLibSortButtons() {
    const keys = ['name', 'size', 'rating'];
    keys.forEach(k => {
        const btn = document.getElementById(`lib-sort-${k}`);
        if (!btn) return;
        btn.classList.toggle('active', libSortKey === k);
        const icon = btn.querySelector('i');
        if (!icon) return;
        if (libSortKey === k) {
            icon.className = libSortDir === 'asc' ? 'mdi mdi-sort-ascending' : 'mdi mdi-sort-descending';
        } else {
            icon.className = 'mdi mdi-sort';
        }
    });
}

function reSortLib() {
    applyLibGridFilter();
}

// Pré-calcule en BDD le détail des séries visibles (jackets de saison,
// épisodes, probes média) pour que le premier affichage soit instantané.
// Une fois par page, puis forcée à chaque rafraîchissement de bibliothèque.
let _libWarmSent = false;
function scheduleLibSeriesWarm(force) {
    if (_libWarmSent && !force) return;
    const ids = new Set();
    if (typeof libFlatItems !== 'undefined' && libFlatItems) {
        libFlatItems.forEach(it => { if (it.type === 'series' && it._tvdb) ids.add(String(it._tvdb)); });
    }
    if (!ids.size) return;
    _libWarmSent = true;
    postJSON('/api/library/warm-series', { ids: [...ids], lang: currentLang }).catch(() => {});
}

function refreshLibrary() {
    if (typeof loadLibGrid === 'function') loadLibGrid(true);
}

function updateRenamedLibrarySeries(oldPath, newPath, name, meta, tvdbid) {
    if (!newPath) return;
    const newName = name || newPath.replace(/[\\/]+$/, '').split(/[\\/]/).pop() || '';
    const updatedMeta = { ...(meta || {}) };
    if (tvdbid || updatedMeta.tvdbid) updatedMeta.tvdb = String(tvdbid || updatedMeta.tvdbid);
    if (updatedMeta.imdbid) updatedMeta.imdb = updatedMeta.imdbid;
    if (updatedMeta.tmdbid) updatedMeta.tmdb = updatedMeta.tmdbid;
    if (typeof updateLibGridSeriesTile === 'function')
        updateLibGridSeriesTile(oldPath, newPath, newName, updatedMeta, tvdbid);
    // La liste plate a changé : persister dans le cache de la grille.
    if (typeof scheduleLibGridCacheSave === 'function') scheduleLibGridCacheSave();
}