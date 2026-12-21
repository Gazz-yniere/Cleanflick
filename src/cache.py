"""Caches de recherche : empreintes fichiers + worker de rafraîchissement.

Le worker (optionnel, `cache_refresh_days > 0`) re-réinterroge les API
(TVDB/OMDb) pour les entrées plus vieilles que le délai. 0 = jamais."""
import json
import os
import re
import time
import threading
import hashlib
import logging

from . import db, state
from .api import omdb

logger = logging.getLogger(__name__)


def file_fingerprint(file_path):
    """Compute the cache fingerprint for a file (path + size + mtime)."""
    try:
        if file_path and os.path.exists(file_path):
            fsize = os.path.getsize(file_path)
            fmtime = int(os.path.getmtime(file_path))
            return {
                'fkey': hashlib.md5(f"{os.path.abspath(file_path)}|{fsize}|{fmtime}".encode('utf-8')).hexdigest(),
                'abspath': os.path.abspath(file_path),
                'size': fsize,
                'mtime': fmtime,
            }
    except Exception:
        pass
    return None


def file_cache_lookup(file_path):
    """Return the cached file search results for a path, or None."""
    fp = file_fingerprint(file_path)
    if not fp:
        return None
    try:
        return db.file_cache_get(fp['fkey'])
    except Exception:
        return None


def file_cache_store(file_path, media_type, results):
    """Persist search results against a file fingerprint."""
    fp = file_fingerprint(file_path)
    if not fp:
        return
    try:
        db.file_cache_set(fp['fkey'], fp['abspath'], fp['size'], fp['mtime'], media_type, results)
    except Exception:
        pass


def params_cache_key(params):
    return hashlib.md5(json.dumps(params, sort_keys=True, ensure_ascii=False).encode('utf-8')).hexdigest()


# ── Cache auto-refresh (optionnel, en fond) ───────────────────────────────────
# Par défaut le cache est permanent : les infos sont cherchées une fois, puis
# servies sans requête API. Si cache_refresh_days > 0, un worker en fond
# re-réinterroge les API (TVDB/OMDb) pour les entrées plus vieilles que le
# délai. 0 = jamais.
_refresh_lock = threading.Lock()
_refresh_running = False

# Préchauffage serveur des médias non encore recherchés. Les clés de file sont
# les empreintes de fichiers : un même fichier ne peut donc déclencher deux
# recherches concurrentes après un scan ou l'ouverture de la bibliothèque.
_MEDIA_QUEUE = {}
_MEDIA_QUEUE_LOCK = threading.Lock()
_MEDIA_WORKER = None
_SERIES_QUEUE = set()
# Espacement entre deux éléments traités par le worker média : évite que le
# préchauffage (et la relance après coupure de quota OMDb) n'enchaîne les
# appels API dos-à-dos.
_MEDIA_ITEM_SPACING = 0.1


def enqueue_media_files(paths, include_cached=False):
    """Programme les recherches manquantes sans bloquer la requête HTTP."""
    global _MEDIA_WORKER
    if not paths:
        return
    with _MEDIA_QUEUE_LOCK:
        for path in paths:
            fp = file_fingerprint(path)
            if not fp:
                continue
            parent = os.path.dirname(path)
            for _ in range(4):
                match = re.search(r'\[tvdbid-([0-9]+)\]', os.path.basename(parent), re.I)
                if match:
                    _SERIES_QUEUE.add(match.group(1).lower())
                    break
                next_parent = os.path.dirname(parent)
                if next_parent == parent:
                    break
                parent = next_parent
            if not include_cached and file_cache_lookup(path) is not None:
                continue
            media = state.scanner._infer_media_type(os.path.basename(path))
            title = state.scanner._extract_title(os.path.basename(path), media)
            year = state.scanner._extract_year(os.path.basename(path))
            season = episode = None
            if media == 'tv':
                probe = type('MediaProbe', (), {'season': None, 'episode': None})()
                state.scanner._extract_episode_info(os.path.basename(path), probe)
                season, episode = probe.season, probe.episode
            _MEDIA_QUEUE[fp['fkey']] = {
                'path': path, 'media_type': media, 'title': title, 'year': year,
                'season': season, 'episode': episode,
            }
        if (_MEDIA_QUEUE or _SERIES_QUEUE) and (_MEDIA_WORKER is None or not _MEDIA_WORKER.is_alive()):
            _MEDIA_WORKER = threading.Thread(target=_media_worker_loop, daemon=True)
            _MEDIA_WORKER.start()


def enqueue_media_roots(roots, include_cached=False):
    """Parcourt les racines hors requête HTTP puis alimente la file média."""
    roots = [r for r in (roots or []) if r]
    if not roots:
        return

    def _walk():
        from .library import VIDEO_EXT
        paths = []
        for root in roots:
            try:
                for folder, _dirs, files in os.walk(root):
                    paths.extend(os.path.join(folder, name) for name in files
                                 if os.path.splitext(name)[1].lower() in VIDEO_EXT)
            except OSError:
                continue
        enqueue_media_files(paths, include_cached=include_cached)

    threading.Thread(target=_walk, daemon=True).start()


def _process_media_item(item):
    path = item['path']
    file_cached = file_cache_lookup(path)
    from .api.tvdb import TVDBAPIHandler
    item_imdb = TVDBAPIHandler.imdb_from_name(os.path.basename(path))
    params = {
        'type': item['media_type'], 'title': item['title'], 'year': item['year'],
    }
    key = params_cache_key(params)
    cached = db.cache_get(key)
    results = (file_cached or {}).get('results', []) if file_cached else (cached or {}).get('results', [])
    # Cache existant mais sans le résultat correspondant à l'ID IMDb du nom de
    # fichier (association ratée) : on re-recherche pour corriger l'ordre.
    poisoned = bool(item_imdb and results
                    and not any(str(r.get('imdb_id') or '').strip().lower() == item_imdb for r in results))
    if poisoned:
        results = []
    if not cached and not file_cached:
        if item['media_type'] == 'tv':
            results = state.api_handler.search_tv(item['title'], item['year'], item_imdb)
        else:
            results = state.api_handler.search_movie(item['title'], item['year'], item_imdb)
    elif poisoned:
        # Le cache était pollué (voir plus haut) : re-recherche avec l'ID IMDb.
        if item['media_type'] == 'tv':
            results = state.api_handler.search_tv(item['title'], item['year'], item_imdb)
        else:
            results = state.api_handler.search_movie(item['title'], item['year'], item_imdb)
    # Le cache TVDB peut exister avant le cache OMDb (interruption, ancienne
    # version) : l'enrichissement doit quand même être repris sans nouvelle
    # recherche TVDB.
    omdb.fetch_omdb_ratings(results[:1])
    if item['media_type'] == 'tv' and item.get('season') and item.get('episode') and results:
        top = results[0]
        omdb.fetch_omdb_episode(top.get('imdb_id', ''), top.get('title', item['title']),
                                top.get('year', item['year']), item['season'], item['episode'])
    if item['media_type'] == 'tv' and results:
        tvdb_id = (results[0].get('id_tvdb') or results[0].get('id') or '')
        if tvdb_id:
            _SERIES_QUEUE.add(str(tvdb_id).lower())
    if not cached and not file_cached:
        db.cache_set(key, item['media_type'], results)
    elif poisoned:
        db.cache_set(key, item['media_type'], results)
    file_cache_store(path, item['media_type'], results)
    try:
        from . import duration
        duration.get_duration(path, non_blocking=True)
    except Exception:
        pass


def _media_worker_loop():
    while True:
        with _MEDIA_QUEUE_LOCK:
            fkey, item = next(iter(_MEDIA_QUEUE.items()), (None, None))
            if fkey:
                _MEDIA_QUEUE.pop(fkey, None)
                series_id = None
            else:
                series_id = next(iter(_SERIES_QUEUE), None)
                if series_id:
                    _SERIES_QUEUE.remove(series_id)
        if not item:
            if not series_id:
                return
            try:
                from . import library
                cached_episodes = db.series_episodes_get(series_id)
                episodes = (cached_episodes or {}).get('episodes') or []
                if not episodes or len(episodes) >= 500:
                    library.tvdb_series_episodes(series_id)
                # OMDb GLOBAL de la série (note, date, genres, cert, poster) :
                # 1 requête max en parallèle (lock mémoire dans ensure_series_omdb).
                omdb.ensure_series_omdb(series_id)
            except Exception as e:
                logger.warning(f"Series metadata preload failed for {series_id}: {e}")
            time.sleep(_MEDIA_ITEM_SPACING)
            continue
        try:
            _process_media_item(item)
        except Exception as e:
            logger.warning(f"Media metadata preload failed for {item.get('path')}: {e}")
        time.sleep(_MEDIA_ITEM_SPACING)


def _schedule_omdb_quota_retry():
    if not omdb.quota_retry_due():
        return
    roots = [state.config.get('_input_path'), state.config.get('_movie_output_path'),
             state.config.get('_tv_output_path')]
    omdb.mark_quota_retry_scheduled()
    enqueue_media_roots(roots, include_cached=True)


_PREWARM_LOCK = threading.Lock()
_PREWARM_DONE = False


def start_media_prewarm():
    """Au démarrage : parcourt les bibliothèques en fond et alimente le worker
    (recherches manquantes + OMDb global des séries). Ne relance rien si
    déjà lancé (tests, reloader Flask)."""
    global _PREWARM_DONE
    with _PREWARM_LOCK:
        if _PREWARM_DONE:
            return
        _PREWARM_DONE = True
    roots = [state.config.get('_movie_output_path'), state.config.get('_tv_output_path')]
    enqueue_media_roots(roots)


# ── Nettoyage de la BDD (caches orphelins) ────────────────────────────────────
_PURGE_LOCK = threading.Lock()
_PURGE_RUNNING = False
_PURGE_MIN_INTERVAL = 6 * 3600  # 6 h entre deux purges automatiques
_PURGE_KEY = 'last_cache_purge'


def _purge_due(force=False):
    if force:
        return True
    try:
        last = float(db.meta_get(_PURGE_KEY, 0) or 0)
        return time.time() - last >= _PURGE_MIN_INTERVAL
    except Exception:
        return True


def run_purge_background(force=False):
    """Lance la purge des caches orphelins en thread de fond (1 max).
    `force` saute le gard-fou temporel (purge manuelle). True si lancée."""
    global _PURGE_RUNNING
    with _PURGE_LOCK:
        if _PURGE_RUNNING:
            return False
        if not _purge_due(force):
            return False
        _PURGE_RUNNING = True

    def _run():
        global _PURGE_RUNNING
        try:
            roots = [state.config.get('_movie_output_path'), state.config.get('_tv_output_path')]
            res = db.purge_stale_cache(roots)
            db.meta_set(_PURGE_KEY, str(int(time.time())))
            logger.info(f"[Purge cache] {res}")
        except Exception as e:
            logger.warning(f"Cache purge failed: {e}")
        finally:
            with _PURGE_LOCK:
                _PURGE_RUNNING = False

    threading.Thread(target=_run, daemon=True).start()
    return True


def _refresh_days():
    try:
        return max(0, int(state.config.get('cache_refresh_days') or 0))
    except (TypeError, ValueError):
        return 0


def _fetch_search_cache_row(table, key_col, key, cols):
    conn = db.get_conn()
    try:
        cur = conn.cursor()
        cur.execute(f'SELECT {cols} FROM {table} WHERE {key_col} = ?', (key,))
        return cur.fetchone()
    finally:
        conn.close()


def _refresh_search_row(r, store):
    """Re-cherche un titre périmé (TVDB puis OMDb) et réécrit le cache via
    store(results, row). Ne lève jamais : les échecs sont journalisés."""
    if not r:
        return
    try:
        results = json.loads(r['results_json'] or '[]')
    except Exception:
        return
    if not results:
        return
    first = results[0]
    title = first.get('title', '')
    if not title:
        return
    try:
        if r['media_type'] == 'tv':
            res = state.api_handler.search_tv(title)
        else:
            res = state.api_handler.search_movie(title, first.get('year'))
    except Exception as e:
        logger.warning(f"Cache refresh search failed for {title!r}: {e}")
        return
    if not res:
        return
    omdb.fetch_omdb_ratings(res[:3])
    omdb.attach_omdb(res)
    try:
        store(res, r)
    except Exception:
        pass


def _refresh_search_key(key):
    try:
        if key not in db.refresh_due('search_cache', _refresh_days()):
            return
        r = _fetch_search_cache_row('search_cache', 'key', key, 'media_type, results_json')
    except Exception:
        return
    _refresh_search_row(r, lambda res, row: db.cache_set(key, row['media_type'], res))


def _refresh_file_cache(fkey):
    try:
        if fkey not in db.refresh_due('file_search_cache', _refresh_days()):
            return
        r = _fetch_search_cache_row('file_search_cache', 'fkey', fkey,
                                    'file_path, media_type, results_json')
    except Exception:
        return
    if not r:
        return
    fp = file_fingerprint(r['file_path'])
    if not fp or fp['fkey'] != fkey:
        return
    _refresh_search_row(
        r,
        lambda res, row: db.file_cache_set(fkey, fp['abspath'], fp['size'], fp['mtime'],
                                           row['media_type'], res),
    )


def _refresh_details(kind, cid):
    try:
        rows = db.refresh_due('details_cache', _refresh_days(), now=time.time())
    except Exception:
        return
    if f"{kind}:{cid}" not in rows:
        return
    try:
        if kind == 'tv':
            m = re.match(r'^(\d+):s(\d+)e(\d+)$', cid)
            if not m:
                return
            tv_id, season, episode = int(m.group(1)), int(m.group(2)), int(m.group(3))
            details = state.api_handler.get_tv_details(str(tv_id), season, episode)
            if details.get('title') and season and episode:
                omdb.fetch_omdb_episode(details.get('imdbid') or details.get('imdb') or '', details.get('title'), details.get('year'), season, episode)
        else:
            details = state.api_handler.get_movie_details(cid)
    except Exception as e:
        logger.warning(f"Cache refresh details failed for {kind}:{cid}: {e}")
        return
    try:
        db.details_set(kind, cid, details)
    except Exception:
        pass


# Cadence du rafraîchissement dédié des séries en cours : une fois par semaine.
_ONGOING_EPISODE_REFRESH_DAYS = 7

# État du rafraîchissement dédié des séries en cours, lu par la ligne
# « Paramètres → utilisation API » pour savoir si quelque chose tourne.
_episode_refresh_status = {
    'running': False, 'total': 0, 'done': 0, 'current': '',
    'last_run': 0, 'last_error': '',
}


def episode_refresh_status():
    """Copie de l'état du rafraîchissement des séries en cours (pour l'UI)."""
    return dict(_episode_refresh_status)


def _refresh_series_episodes(series_id):
    """Re-récupère la liste d'épisodes d'une série (1 requête TVDB, force=True).

    Une série terminée (statut TVDB 'Ended', lu dans le cache — aucune requête
    de plus) n'aura jamais de nouvel épisode : elle est ignorée."""
    try:
        meta = db.series_meta_get(str(series_id)) or {}
        status = str((meta.get('data') or {}).get('status') or '').lower()
    except Exception:
        status = ''
    if status == 'ended':
        return
    from .library import tvdb_series_episodes
    # force=True : la liste en cache serait renvoyée telle quelle (aucune
    # date d'expiration), sans quoi le rafraîchissement ne ferait rien.
    tvdb_series_episodes(series_id, force=True)


def _refresh_omdb(imdb_id):
    try:
        imdb = str(imdb_id).strip().lower()
        if imdb:
            omdb.fetch_omdb_single(imdb, force=True)
    except Exception as e:
        logger.warning(f"Cache refresh OMDb failed for {imdb_id}: {e}")


def _refresh_omdb_episode(cache_key):
    match = re.match(r'^([^:]+):y([^:]+):s(\d+)e(\d+)$', str(cache_key or '').lower())
    if not match:
        return
    imdb, year, season, episode = match.groups()
    try:
        data = db.omdb_episode_get(cache_key) or {}
        title = data.get('Series') or data.get('Title') or ''
        if title:
            omdb.fetch_omdb_episode(imdb, title, year, int(season), int(episode), force=True)
    except Exception as e:
        logger.warning(f"Cache refresh OMDb episode failed for {cache_key}: {e}")


def _refresh_series_meta(tvdb_id):
    try:
        imdb = omdb.resolve_series_imdb(tvdb_id, force=True)
        if imdb:
            omdb.fetch_omdb_single(imdb, is_series=True, force=True)
    except Exception as e:
        logger.warning(f"Cache refresh series metadata failed for {tvdb_id}: {e}")


def start_cache_refresh_worker():
    global _refresh_running
    with _refresh_lock:
        if _refresh_running:
            return
        _refresh_running = True

    def _cache_refresh_worker():
        def _refresh_details_cid(cid):
            kind, _, cid2 = cid.partition(':')
            if cid2:
                _refresh_details(kind, cid2)

        refreshers = (
            ('search_cache', _refresh_search_key),
            ('file_search_cache', _refresh_file_cache),
            ('details_cache', _refresh_details_cid),
            ('omdb_cache', _refresh_omdb),
            ('omdb_episode_cache', _refresh_omdb_episode),
            ('series_meta_cache', _refresh_series_meta),
        )

        while True:
            days = _refresh_days()
            if days > 0:
                try:
                    for table, refresh in refreshers:
                        for key in db.refresh_due(table, days)[:25]:
                            refresh(key)
                except Exception as e:
                    logger.warning(f"Cache refresh worker error: {e}")
            # Séries en cours : liste d'épisodes re-récupérée une fois par
            # semaine (option dédiée), jamais pour une série terminée — cela
            # limite les requêtes TVDB aux seules séries qui grandissent.
            # Pas de plafond par passage : la cadence de 7 jours borne déjà le
            # total hebdomadaire, et le filtre « Ended » dans
            # _refresh_series_episodes ne laisse passer que les séries en cours.
            # Important pour un serveur allumé à la demande : un seul réveil
            # doit pouvoir rafraîchir toutes les séries en cours.
            if state.config.get('refresh_ongoing_episodes'):
                st = _episode_refresh_status
                try:
                    keys = db.refresh_due('series_episodes_cache', _ONGOING_EPISODE_REFRESH_DAYS)
                    st['running'] = True
                    st['total'] = len(keys)
                    st['done'] = 0
                    st['current'] = ''
                    st['last_error'] = ''
                    for key in keys:
                        st['current'] = str(key)
                        _refresh_series_episodes(key)
                        st['done'] += 1
                    st['running'] = False
                    st['last_run'] = int(time.time())
                except Exception as e:
                    st['running'] = False
                    st['last_error'] = str(e)
                    logger.warning(f"Ongoing episodes refresh error: {e}")
            _schedule_omdb_quota_retry()
            time.sleep(300)

    threading.Thread(target=_cache_refresh_worker, daemon=True).start()
