// ── Navigation ────────────────────────────────────────────────────────────────
let scanEventSource = null;
let _appInitializing = true;

const SIDEBAR_KEY = 'cleanflick_sidebar';

function switchTab(tab, e) {
    if (e) e.preventDefault();
    if (Object.keys(pendingConfigChanges).length > 0) {
        const cfg = { ...pendingConfigChanges };
        pendingConfigChanges = {};
        if (configSaveTimer) clearTimeout(configSaveTimer);
        saveConfig(cfg);
    }
    document.querySelectorAll('.section').forEach(el => el.classList.remove('active'));
    document.querySelectorAll('.nav-link').forEach(el => el.classList.remove('active'));
    document.getElementById(tab)?.classList.add('active');
    document.querySelector(`.nav-link[data-tab="${tab}"]`)?.classList.add('active');
    try { localStorage.setItem(LIB_TAB_KEY, tab); } catch (err) {}
    if (window.innerWidth <= 900) document.getElementById('sidebar')?.classList.remove('mobile-open');
    if (tab === 'files' && !_appInitializing) scanFiles(false);
    if (tab === 'config') loadConfig();
    if (tab === 'history') loadHistory(false, false);
    if (tab === 'library') {
        // La grille se re-rend depuis son cache TTL si déjà chargée.
        if (typeof loadLibGrid === 'function') loadLibGrid();
    }
}

// ── Sidebar : rail réduit (bureau) / superposition dépliable (petit écran) ───
function toggleSidebar() {
    const sidebar = document.getElementById('sidebar');
    if (window.innerWidth <= 900) {
        sidebar?.classList.toggle('mobile-open');
        return;
    }
    const collapsed = document.querySelector('.container')?.classList.toggle('sidebar-collapsed');
    try { localStorage.setItem(SIDEBAR_KEY, collapsed ? 'collapsed' : 'expanded'); } catch (err) {}
    sidebar?.querySelector('.sidebar-toggle')
        ?.setAttribute('aria-label', collapsed ? 'Expand sidebar' : 'Collapse sidebar');
}

function initSidebar() {
    try {
        if (localStorage.getItem(SIDEBAR_KEY) === 'collapsed') {
            document.querySelector('.container')?.classList.add('sidebar-collapsed');
        }
    } catch (err) {}
    const sidebar = document.getElementById('sidebar');
    if (!sidebar) return;
    // Tap sur le rail (hors lien/bouton) : déplie/replie la superposition mobile.
    sidebar.addEventListener('click', (e) => {
        if (window.innerWidth > 900 || e.target.closest('a, button')) return;
        sidebar.classList.toggle('mobile-open');
    });
    // Tap hors sidebar : referme la superposition mobile.
    document.addEventListener('click', (e) => {
        if (window.innerWidth <= 900 && !e.target.closest('.sidebar')) {
            sidebar.classList.remove('mobile-open');
        }
    });
}

// ── Init ──────────────────────────────────────────────────────────────────────
// No periodic auto-scan is enabled. A new file discovery on disk is not observable
// from the browser runtime itself, so the page is initialized with a one-shot scan only.

document.addEventListener('DOMContentLoaded', () => {
    if (typeof applyTranslations === 'function') applyTranslations();
    initConfigAutoSave();
    loadApiUsage();
    initLibSliders();
    initSidebar();
    if (typeof updateLibTypeButtons === 'function') updateLibTypeButtons();

    const savedTab = localStorage.getItem(LIB_TAB_KEY);
    if (savedTab && ['files', 'library', 'history', 'config'].includes(savedTab)) {
        switchTab(savedTab);
    }
    _appInitializing = false;

    if (window.EventSource) {
        try {
            scanEventSource = new EventSource('/api/scan/events');
            scanEventSource.addEventListener('message', (event) => {
                try {
                    const data = JSON.parse(event.data || '{}');
                    if (data.event === 'scan-refresh') {
                        scanFiles();
                    } else if (data.event === 'library-refresh') {
                        if (data.new_path && typeof updateRenamedLibrarySeries === 'function') {
                            updateRenamedLibrarySeries(
                                data.old_path, data.new_path, data.new_name, data.meta, data.tvdbid
                            );
                        } else {
                            refreshLibrary();
                        }
                    } else if (data.event === 'usage-refresh') {
                        loadApiUsage();
                    }
                } catch (e) {
                    console.warn('Bad scan refresh payload', e);
                }
            });
            scanEventSource.onerror = () => {
                console.warn('Scan refresh stream disconnected');
            };
        } catch (e) {
            console.warn('Scan refresh SSE unavailable', e);
        }
    }

    fetch('/api/config')
        .then(r => { if (r.status === 401) { window.location='/login'; throw new Error('401'); } return r.json(); })
        .then(cfg => {
            if (cfg.movie_format) globalConfig.movie_format = cfg.movie_format;
            if (cfg.tv_format)    globalConfig.tv_format    = cfg.tv_format;
            if (cfg.series_folder_format) globalConfig.series_folder_format = cfg.series_folder_format;
            if (cfg.tv_output_path) globalConfig.tv_output_path = cfg.tv_output_path;
            // Initial scan: populate the table but preserve previews if present
            if (document.getElementById('files')?.classList.contains('active') && !_filesScanLoaded) scanFiles(false);
        })
        .catch(e => { if (!e.message.includes('401')) {
            if (document.getElementById('files')?.classList.contains('active') && !_filesScanLoaded) scanFiles(false);
        } });
});
