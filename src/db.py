import sqlite3
import json
import os
import time
from contextlib import contextmanager

# Racine du projet (le module vit dans src/ mais la BDD reste à la racine).
BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB_PATH = os.path.join(BASE, 'cleanflick.db')

_HISTORY_KNOWN = {'id', 'op', 'date', 'from_path', 'from_name', 'to_path', 'to_name'}
_SQL_BATCH = 900

_SCHEMA = [
    '''CREATE TABLE IF NOT EXISTS history (
        id TEXT PRIMARY KEY,
        op TEXT,
        date TEXT,
        from_path TEXT,
        from_name TEXT,
        to_path TEXT,
        to_name TEXT,
        extra TEXT
    )''',
    'CREATE INDEX IF NOT EXISTS idx_history_date_id ON history(date DESC, id DESC)',
    'CREATE INDEX IF NOT EXISTS idx_history_op ON history(op)',
    '''CREATE TABLE IF NOT EXISTS search_cache (
        key TEXT PRIMARY KEY,
        media_type TEXT,
        results_json TEXT,
        loaded_at INTEGER
    )''',
    '''CREATE TABLE IF NOT EXISTS file_search_cache (
        fkey TEXT PRIMARY KEY,
        file_path TEXT,
        size INTEGER,
        mtime INTEGER,
        media_type TEXT,
        results_json TEXT,
        loaded_at INTEGER
    )''',
    '''CREATE TABLE IF NOT EXISTS details_cache (
        kind TEXT PRIMARY KEY,
        id TEXT,
        details_json TEXT,
        loaded_at INTEGER
    )''',
    '''CREATE TABLE IF NOT EXISTS omdb_cache (
        imdb_id TEXT PRIMARY KEY,
        rating TEXT,
        data_json TEXT,
        loaded_at INTEGER
    )''',
    # Migration douce : colonne ajoutée après coup aux bases existantes.
    'ALTER TABLE omdb_cache ADD COLUMN data_json TEXT',
    '''CREATE TABLE IF NOT EXISTS omdb_episode_cache (
        key TEXT PRIMARY KEY,
        rating TEXT,
        data_json TEXT,
        loaded_at INTEGER
    )''',
    '''CREATE TABLE IF NOT EXISTS series_episodes_cache (
        series_id TEXT PRIMARY KEY,
        data_json TEXT,
        loaded_at INTEGER
    )''',
    '''CREATE TABLE IF NOT EXISTS series_meta_cache (
        tvdb_id TEXT PRIMARY KEY,
        imdb_id TEXT,
        data_json TEXT,
        loaded_at INTEGER
    )''',
    '''CREATE TABLE IF NOT EXISTS series_seasons_cache (
        series_id TEXT PRIMARY KEY,
        data_json TEXT,
        loaded_at INTEGER
    )''',
    '''CREATE TABLE IF NOT EXISTS series_detail_cache (
        tvdb_id TEXT PRIMARY KEY,
        folder TEXT,
        data_json TEXT,
        loaded_at INTEGER
    )''',
    '''CREATE TABLE IF NOT EXISTS story_cache (
        key TEXT PRIMARY KEY,
        plot TEXT,
        source TEXT,
        loaded_at INTEGER
    )''',
    '''CREATE TABLE IF NOT EXISTS usage_counters (
        service TEXT PRIMARY KEY,
        total INTEGER,
        day TEXT,
        day_count INTEGER
    )''',
    '''CREATE TABLE IF NOT EXISTS media_duration_cache (
        path TEXT PRIMARY KEY,
        size INTEGER,
        mtime INTEGER,
        minutes INTEGER,
        loaded_at INTEGER
    )''',
    '''CREATE TABLE IF NOT EXISTS media_probe_cache (
        path TEXT PRIMARY KEY,
        size INTEGER,
        mtime INTEGER,
        probe TEXT,
        loaded_at INTEGER
    )''',
    '''CREATE TABLE IF NOT EXISTS folder_size_cache (
        path TEXT PRIMARY KEY,
        mtime INTEGER,
        size INTEGER,
        loaded_at INTEGER
    )''',
    '''CREATE TABLE IF NOT EXISTS library_file_size_cache (
        path TEXT PRIMARY KEY,
        parent TEXT NOT NULL,
        size INTEGER NOT NULL,
        mtime INTEGER NOT NULL,
        is_video INTEGER NOT NULL DEFAULT 0,
        scan_id INTEGER NOT NULL DEFAULT 0
    )''',
    'CREATE INDEX IF NOT EXISTS idx_library_file_size_parent ON library_file_size_cache(parent)',
    'CREATE INDEX IF NOT EXISTS idx_library_file_size_size ON library_file_size_cache(size)',
    '''CREATE TABLE IF NOT EXISTS app_meta (
        key TEXT PRIMARY KEY,
        value TEXT
    )''',
]


def get_conn():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


@contextmanager
def _conn():
    """Connexion SQLite fermée systématiquement, quel que soit le chemin."""
    conn = get_conn()
    try:
        yield conn
    finally:
        conn.close()


def init_db():
    with _conn() as conn:
        cur = conn.cursor()
        # Improve concurrency for multiple connections
        try:
            cur.execute('PRAGMA journal_mode=WAL;')
            cur.execute('PRAGMA synchronous=NORMAL;')
        except Exception:
            pass
        for sql in _SCHEMA:
            try:
                cur.execute(sql)
            except Exception:
                # Seule l'ALTER TABLE de migration peut échouer sur base neuve.
                if not sql.startswith('ALTER TABLE'):
                    raise
        conn.commit()


def _expired(row, max_age_seconds):
    """True si loaded_at de la ligne dépasse max_age_seconds (None = jamais)."""
    return (max_age_seconds is not None
            and int(time.time()) - int(row['loaded_at'] or 0) > max_age_seconds)


def _search_cache_get(table, key_col, key, max_age_seconds):
    """Lecture d'un cache de recherche ({media_type, results}) par clé."""
    with _conn() as conn:
        cur = conn.cursor()
        cur.execute(f'SELECT media_type, results_json, loaded_at FROM {table} WHERE {key_col} = ?', (key,))
        r = cur.fetchone()
    if not r or _expired(r, max_age_seconds):
        return None
    try:
        return {'media_type': r['media_type'], 'results': json.loads(r['results_json'] or '[]')}
    except Exception:
        return None


def _series_cache_get(table, series_id, max_age):
    with _conn() as conn:
        cur = conn.cursor()
        cur.execute(f'SELECT data_json, loaded_at FROM {table} WHERE series_id = ?', (series_id.lower(),))
        r = cur.fetchone()
    if not r:
        return None
    if max_age is not None and r['loaded_at'] and (time.time() - r['loaded_at']) > max_age:
        return None
    try:
        return json.loads(r['data_json'] or '{}')
    except Exception:
        return None


def _series_cache_set(table, series_id, data):
    with _conn() as conn:
        cur = conn.cursor()
        cur.execute(f'INSERT OR REPLACE INTO {table} (series_id, data_json, loaded_at) VALUES (?, ?, ?)', (
            series_id.lower(), json.dumps(data, ensure_ascii=False), int(time.time())
        ))
        conn.commit()


def _select_in_batches(conn, query, items, row_fn):
    """SELECT … IN ({ph}) par lots de 900 ; row_fn(row) -> (clé, valeur)."""
    out = {}
    items = list(dict.fromkeys(items or []))
    for offset in range(0, len(items), _SQL_BATCH):
        batch = items[offset:offset + _SQL_BATCH]
        cur = conn.cursor()
        cur.execute(query.replace('{ph}', ','.join('?' for _ in batch)), batch)
        for row in cur.fetchall():
            key, value = row_fn(row)
            out[key] = value
    return out


def _json_table(cur, query, key_col):
    """Table clé → JSON parsé ; les lignes corrompues sont ignorées."""
    cur.execute(query)
    out = {}
    for r in cur.fetchall():
        try:
            out[r[key_col]] = json.loads(r['data_json'] or '{}')
        except Exception:
            continue
    return out


def add_history(entry: dict):
    with _conn() as conn:
        cur = conn.cursor()
        extra = {k: v for k, v in entry.items() if k not in _HISTORY_KNOWN}
        cur.execute('''INSERT OR REPLACE INTO history (id, op, date, from_path, from_name, to_path, to_name, extra)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?)''', (
            entry.get('id'), entry.get('op'), entry.get('date'), entry.get('from_path'), entry.get('from_name'),
            entry.get('to_path'), entry.get('to_name'), json.dumps(extra, ensure_ascii=False)
        ))
        conn.commit()


def add_history_batch(entries):
    """Insère plusieurs entrées d'historique en une seule transaction (commit
    unique) — bien plus rapide qu'un commit par entrée sur un partage réseau."""
    if not entries:
        return
    with _conn() as conn:
        cur = conn.cursor()
        for entry in entries:
            extra = {k: v for k, v in entry.items() if k not in _HISTORY_KNOWN}
            cur.execute('''INSERT OR REPLACE INTO history (id, op, date, from_path, from_name, to_path, to_name, extra)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?)''', (
                entry.get('id'), entry.get('op'), entry.get('date'), entry.get('from_path'),
                entry.get('from_name'), entry.get('to_path'), entry.get('to_name'),
                json.dumps(extra, ensure_ascii=False)))
        conn.commit()


def _history_row_to_item(row):
    extra = {}
    try:
        extra = json.loads(row['extra'] or '{}')
    except Exception:
        extra = {}
    return {
        'id': row['id'], 'op': row['op'], 'date': row['date'],
        'from_path': row['from_path'], 'from_name': row['from_name'],
        'to_path': row['to_path'], 'to_name': row['to_name'],
        **extra
    }


def get_history(limit=None, offset=0):
    with _conn() as conn:
        cur = conn.cursor()
        query = 'SELECT * FROM history ORDER BY date DESC, id DESC'
        if limit is not None:
            query += ' LIMIT ? OFFSET ?'
            cur.execute(query, (limit, offset))
        elif offset:
            query += ' LIMIT -1 OFFSET ?'
            cur.execute(query, (offset,))
        else:
            cur.execute(query)
        rows = cur.fetchall()
    return [_history_row_to_item(row) for row in rows]


def get_history_entry(entry_id):
    with _conn() as conn:
        cur = conn.cursor()
        cur.execute('SELECT * FROM history WHERE id = ?', (entry_id,))
        row = cur.fetchone()
    return _history_row_to_item(row) if row else None


def get_reverted_history_ids(entry_ids=None):
    if entry_ids is not None:
        entry_ids = list(dict.fromkeys(str(entry_id) for entry_id in entry_ids if entry_id))
        if not entry_ids:
            return set()
    with _conn() as conn:
        cur = conn.cursor()
        if entry_ids is None:
            cur.execute("SELECT extra FROM history WHERE op = 'revert'")
        else:
            try:
                placeholders = ','.join('?' for _ in entry_ids)
                cur.execute(
                    "SELECT extra FROM history WHERE op = 'revert' "
                    f"AND CASE WHEN json_valid(extra) "
                    f"THEN json_extract(extra, '$.revert_of') END IN ({placeholders})",
                    entry_ids,
                )
            except sqlite3.OperationalError as e:
                if 'json_' not in str(e).lower() and 'json ' not in str(e).lower():
                    raise
                cur.execute("SELECT extra FROM history WHERE op = 'revert'")
        rows = cur.fetchall()
    reverted_ids = set()
    for row in rows:
        try:
            revert_of = json.loads(row['extra'] or '{}').get('revert_of')
            if revert_of:
                reverted_ids.add(revert_of)
        except (TypeError, ValueError):
            continue
    return reverted_ids


def clear_history():
    with _conn() as conn:
        conn.execute('DELETE FROM history')
        conn.commit()


def cache_get(key: str, max_age_seconds: int = None):
    return _search_cache_get('search_cache', 'key', key, max_age_seconds)


def cache_set(key: str, media_type: str, results: list):
    with _conn() as conn:
        cur = conn.cursor()
        cur.execute('INSERT OR REPLACE INTO search_cache (key, media_type, results_json, loaded_at) VALUES (?, ?, ?, ?)', (
            key, media_type, json.dumps(results, ensure_ascii=False), int(time.time())
        ))
        conn.commit()


def file_cache_get(fkey: str, max_age_seconds: int = None):
    return _search_cache_get('file_search_cache', 'fkey', fkey, max_age_seconds)


def file_cache_set(fkey: str, file_path: str, size: int, mtime: int, media_type: str, results: list):
    with _conn() as conn:
        cur = conn.cursor()
        cur.execute('INSERT OR REPLACE INTO file_search_cache (fkey, file_path, size, mtime, media_type, results_json, loaded_at) VALUES (?, ?, ?, ?, ?, ?, ?)', (
            fkey, file_path, int(size), int(mtime), media_type, json.dumps(results, ensure_ascii=False), int(time.time())
        ))
        conn.commit()


def file_cache_migrate(old_fkey: str, new_fkey: str, new_file_path: str, size: int, mtime: int, old_name: str = None):
    with _conn() as conn:
        cur = conn.cursor()
        cur.execute('SELECT file_path, results_json, media_type FROM file_search_cache WHERE fkey = ?', (old_fkey,))
        r = cur.fetchone()
        if not r:
            return False
        # N'émigre que si le nom du fichier n'a pas changé (sinon le résultat ne correspond plus)
        if old_name and os.path.basename(r['file_path']) != old_name:
            return False
        cur.execute('INSERT OR REPLACE INTO file_search_cache (fkey, file_path, size, mtime, media_type, results_json, loaded_at) VALUES (?, ?, ?, ?, ?, ?, ?)', (
            new_fkey, new_file_path, int(size), int(mtime), r['media_type'], r['results_json'], int(time.time())
        ))
        cur.execute('DELETE FROM file_search_cache WHERE fkey = ? AND fkey != ?', (old_fkey, new_fkey))
        conn.commit()
        return True


def details_get(kind: str, id: str, max_age_seconds: int = None):
    with _conn() as conn:
        cur = conn.cursor()
        cur.execute('SELECT details_json, loaded_at FROM details_cache WHERE kind = ?', (f"{kind}:{id}",))
        r = cur.fetchone()
    if not r or _expired(r, max_age_seconds):
        return None
    try:
        return json.loads(r['details_json'] or '{}')
    except Exception:
        return None


def details_set(kind: str, id: str, details: dict):
    with _conn() as conn:
        cur = conn.cursor()
        cur.execute('INSERT OR REPLACE INTO details_cache (kind, id, details_json, loaded_at) VALUES (?, ?, ?, ?)', (
            f"{kind}:{id}", id, json.dumps(details, ensure_ascii=False), int(time.time())
        ))
        conn.commit()


def omdb_get(imdb_id: str):
    with _conn() as conn:
        cur = conn.cursor()
        cur.execute('SELECT rating, data_json FROM omdb_cache WHERE imdb_id = ?', (imdb_id.lower(),))
        r = cur.fetchone()
    if not r:
        return None
    try:
        return json.loads(r['data_json'] or '{}') or {'imdbRating': r['rating']}
    except Exception:
        return {'imdbRating': r['rating']}


def omdb_set(imdb_id: str, data: dict):
    with _conn() as conn:
        cur = conn.cursor()
        cur.execute('INSERT OR REPLACE INTO omdb_cache (imdb_id, rating, data_json, loaded_at) VALUES (?, ?, ?, ?)', (
            imdb_id.lower(), data.get('imdbRating', '') or '', json.dumps(data, ensure_ascii=False), int(time.time())
        ))
        conn.commit()


def omdb_all():
    with _conn() as conn:
        return _json_table(conn.cursor(), 'SELECT imdb_id, data_json FROM omdb_cache', 'imdb_id')


def folder_size_get(path: str, mtime: int):
    with _conn() as conn:
        cur = conn.cursor()
        cur.execute('SELECT size FROM folder_size_cache WHERE path = ? AND mtime = ?', (path, mtime))
        r = cur.fetchone()
    if not r:
        return None
    return {'size': r['size']}


def folder_size_set(path: str, size, mtime):
    with _conn() as conn:
        cur = conn.cursor()
        cur.execute('INSERT OR REPLACE INTO folder_size_cache (path, mtime, size, loaded_at) VALUES (?, ?, ?, ?)', (
            path, mtime, size, int(time.time())
        ))
        conn.commit()


def omdb_episode_get(key: str):
    with _conn() as conn:
        cur = conn.cursor()
        cur.execute('SELECT data_json FROM omdb_episode_cache WHERE key = ?', (key.lower(),))
        r = cur.fetchone()
    if not r:
        return None
    try:
        return json.loads(r['data_json'] or '{}')
    except Exception:
        return {}


def library_file_sizes_get(paths):
    """Return cached sizes for a set of media paths in bounded SQL batches."""
    with _conn() as conn:
        return _select_in_batches(
            conn,
            'SELECT path, size, mtime, is_video FROM library_file_size_cache WHERE path IN ({ph})',
            paths,
            lambda row: (row['path'], {'size': row['size'], 'mtime': row['mtime'],
                                       'is_video': bool(row['is_video'])}),
        )


def library_file_sizes_set(entries, scan_id=0):
    """Persist file sizes in one transaction; scan_id marks a full index pass."""
    if not entries:
        return
    with _conn() as conn:
        cur = conn.cursor()
        cur.executemany('''
            INSERT INTO library_file_size_cache (path, parent, size, mtime, is_video, scan_id)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(path) DO UPDATE SET
                parent = excluded.parent,
                size = excluded.size,
                mtime = excluded.mtime,
                is_video = excluded.is_video,
                scan_id = CASE WHEN excluded.scan_id = 0
                               THEN library_file_size_cache.scan_id
                               ELSE excluded.scan_id END
        ''', [
            (entry['path'], entry['parent'], int(entry['size']), int(entry['mtime']),
             int(bool(entry.get('is_video'))), int(scan_id))
            for entry in entries
        ])
        conn.commit()


def library_file_sizes_range():
    with _conn() as conn:
        cur = conn.cursor()
        cur.execute('SELECT MIN(size), MAX(size), COUNT(*) FROM library_file_size_cache WHERE is_video = 1 AND size > 0')
        row = cur.fetchone()
    return {'min': row[0], 'max': row[1], 'count': row[2]}


def library_file_size_sum_direct(parent):
    with _conn() as conn:
        cur = conn.cursor()
        cur.execute('SELECT SUM(size), COUNT(*) FROM library_file_size_cache WHERE parent = ?', (parent,))
        row = cur.fetchone()
    return {'size': row[0] or 0, 'count': row[1]} if row[1] else None


def library_file_size_sums_direct(parents):
    parents = [os.path.abspath(path) for path in (parents or []) if path]
    with _conn() as conn:
        return _select_in_batches(
            conn,
            'SELECT parent, SUM(size) AS total_size FROM library_file_size_cache '
            'WHERE parent IN ({ph}) GROUP BY parent',
            parents,
            lambda row: (row['parent'], row['total_size'] or 0),
        )


def library_file_sizes_delete_unseen(root, scan_id):
    prefix = os.path.abspath(root).rstrip(os.sep) + os.sep
    with _conn() as conn:
        cur = conn.cursor()
        cur.execute(
            'DELETE FROM library_file_size_cache WHERE substr(path, 1, ?) = ? AND scan_id != ?',
            (len(prefix), prefix, int(scan_id)),
        )
        conn.commit()
        return cur.rowcount


def library_file_sizes_delete_under(path):
    prefix = os.path.abspath(path).rstrip(os.sep)
    if not prefix:
        return
    with _conn() as conn:
        conn.execute(
            'DELETE FROM library_file_size_cache WHERE path = ? OR substr(path, 1, ?) = ?',
            (prefix, len(prefix + os.sep), prefix + os.sep),
        )
        conn.commit()


def library_file_size_migrate(old_path, new_path, size, mtime):
    new_path = os.path.abspath(new_path)
    old_path = os.path.abspath(old_path)
    is_video = os.path.splitext(new_path)[1].lower() in {
        '.mkv', '.mp4', '.avi', '.mov', '.wmv', '.m4v', '.ts', '.flv', '.webm',
    }
    with _conn() as conn:
        cur = conn.cursor()
        cur.execute('DELETE FROM library_file_size_cache WHERE path = ?', (old_path,))
        cur.execute('DELETE FROM media_duration_cache WHERE path = ?', (new_path,))
        cur.execute('''
            INSERT OR REPLACE INTO library_file_size_cache (path, parent, size, mtime, is_video, scan_id)
            VALUES (?, ?, ?, ?, ?, 0)
        ''', (new_path, os.path.dirname(new_path), int(size), int(mtime), int(is_video)))
        cur.execute('UPDATE media_duration_cache SET path = ?, size = ?, mtime = ? WHERE path = ?',
                    (new_path, int(size), int(mtime), old_path))
        conn.commit()


def library_file_sizes_move_under(old_path, new_path):
    old_path = os.path.abspath(old_path).rstrip(os.sep)
    new_path = os.path.abspath(new_path).rstrip(os.sep)
    old_prefix, new_prefix = old_path + os.sep, new_path + os.sep
    with _conn() as conn:
        cur = conn.cursor()
        cur.execute(
            'DELETE FROM library_file_size_cache WHERE path = ? OR substr(path, 1, ?) = ?',
            (new_path, len(new_prefix), new_prefix),
        )
        for table in ('media_duration_cache', 'media_probe_cache', 'folder_size_cache'):
            cur.execute(
                f'DELETE FROM {table} WHERE path = ? OR substr(path, 1, ?) = ?',
                (new_path, len(new_prefix), new_prefix),
            )
        for table, column in (
            ('library_file_size_cache', 'path'),
            ('media_duration_cache', 'path'),
            ('media_probe_cache', 'path'),
            ('folder_size_cache', 'path'),
        ):
            cur.execute(
                f'UPDATE {table} SET {column} = ? || substr({column}, ?) '
                f'WHERE {column} = ? OR substr({column}, 1, ?) = ?',
                (new_path, len(old_path) + 1, old_path, len(old_prefix), old_prefix),
            )
        cur.execute(
            'UPDATE library_file_size_cache SET parent = ? || substr(parent, ?) '
            'WHERE parent = ? OR substr(parent, 1, ?) = ?',
            (new_path, len(old_path) + 1, old_path, len(old_prefix), old_prefix),
        )
        conn.commit()


def media_durs_get_many(paths):
    with _conn() as conn:
        return _select_in_batches(
            conn,
            'SELECT path, size, mtime, minutes FROM media_duration_cache WHERE path IN ({ph})',
            paths,
            lambda row: (row['path'], {'size': row['size'], 'mtime': row['mtime'],
                                       'minutes': row['minutes']}),
        )


def media_dur_get(path: str):
    with _conn() as conn:
        cur = conn.cursor()
        cur.execute('SELECT size, mtime, minutes FROM media_duration_cache WHERE path = ?', (path,))
        r = cur.fetchone()
    if not r:
        return None
    return {'size': r['size'], 'mtime': r['mtime'], 'minutes': r['minutes']}


def media_dur_set(path: str, minutes, size, mtime):
    with _conn() as conn:
        cur = conn.cursor()
        cur.execute('INSERT OR REPLACE INTO media_duration_cache (path, size, mtime, minutes, loaded_at) VALUES (?, ?, ?, ?, ?)', (
            path, size, mtime, minutes, int(time.time())
        ))
        conn.commit()


def media_probe_get(path: str):
    with _conn() as conn:
        cur = conn.cursor()
        cur.execute('SELECT size, mtime, probe FROM media_probe_cache WHERE path = ?', (path,))
        r = cur.fetchone()
    if not r:
        return None
    return {'size': r['size'], 'mtime': r['mtime'], 'probe': r['probe']}


def media_probe_set(path: str, probe_json, size, mtime):
    with _conn() as conn:
        cur = conn.cursor()
        cur.execute('INSERT OR REPLACE INTO media_probe_cache (path, size, mtime, probe, loaded_at) VALUES (?, ?, ?, ?, ?)', (
            path, size, mtime, probe_json, int(time.time())
        ))
        conn.commit()


def omdb_episode_set(key: str, data: dict):
    with _conn() as conn:
        cur = conn.cursor()
        cur.execute('INSERT OR REPLACE INTO omdb_episode_cache (key, rating, data_json, loaded_at) VALUES (?, ?, ?, ?)', (
            key.lower(), data.get('imdbRating', '') or '', json.dumps(data, ensure_ascii=False), int(time.time())
        ))
        conn.commit()


def omdb_episode_all():
    with _conn() as conn:
        return _json_table(conn.cursor(), 'SELECT key, data_json FROM omdb_episode_cache', 'key')


def series_episodes_get(series_id: str, max_age: int = None):
    return _series_cache_get('series_episodes_cache', series_id, max_age)


def series_episodes_set(series_id: str, data: dict):
    _series_cache_set('series_episodes_cache', series_id, data)
    # Le détail de série dépend de la liste d'épisodes : on l'invalide pour
    # qu'il soit reconstruit, sinon la popin garde l'ancienne liste (6 h).
    with _conn() as conn:
        conn.cursor().execute('DELETE FROM series_detail_cache WHERE tvdb_id = ?', (str(series_id),))
        conn.commit()


def series_episodes_loaded_at(series_id: str):
    """Horodatage du cache d'épisodes (None si absent) ; sert à juger si un
    détail de série est plus vieux que la liste d'épisodes qui le compose."""
    with _conn() as conn:
        cur = conn.cursor()
        cur.execute('SELECT loaded_at FROM series_episodes_cache WHERE series_id = ?', (str(series_id).lower(),))
        r = cur.fetchone()
    return r['loaded_at'] if r else None


def series_seasons_get(series_id: str, max_age: int = None):
    return _series_cache_get('series_seasons_cache', series_id, max_age)


def series_seasons_set(series_id: str, data: dict):
    _series_cache_set('series_seasons_cache', series_id, data)


def series_meta_get(tvdb_id: str):
    with _conn() as conn:
        cur = conn.cursor()
        cur.execute('SELECT imdb_id, data_json, loaded_at FROM series_meta_cache WHERE tvdb_id = ?', (str(tvdb_id).lower(),))
        r = cur.fetchone()
    if not r:
        return None
    try:
        data = json.loads(r['data_json'] or '{}')
    except Exception:
        data = {}
    return {'imdb_id': r['imdb_id'] or '', 'data': data, 'loaded_at': r['loaded_at'] or 0}


def series_meta_set(tvdb_id: str, imdb_id: str, data: dict):
    with _conn() as conn:
        cur = conn.cursor()
        cur.execute('INSERT OR REPLACE INTO series_meta_cache (tvdb_id, imdb_id, data_json, loaded_at) VALUES (?, ?, ?, ?)', (
            str(tvdb_id).lower(), (imdb_id or '').strip().lower(), json.dumps(data or {}, ensure_ascii=False), int(time.time())
        ))
        conn.commit()


def series_detail_get(tvdb_id: str):
    """Détail de série pré-calculé (saisons + jackets + épisodes + média)."""
    with _conn() as conn:
        cur = conn.cursor()
        cur.execute('SELECT folder, data_json, loaded_at FROM series_detail_cache WHERE tvdb_id = ?', (str(tvdb_id),))
        r = cur.fetchone()
    if not r:
        return None
    try:
        data = json.loads(r['data_json'] or '{}')
    except Exception:
        data = {}
    return {'folder': r['folder'] or '', 'data': data, 'loaded_at': r['loaded_at'] or 0}


def series_detail_set(tvdb_id: str, folder: str, data: dict):
    with _conn() as conn:
        cur = conn.cursor()
        cur.execute('INSERT OR REPLACE INTO series_detail_cache (tvdb_id, folder, data_json, loaded_at) VALUES (?, ?, ?, ?)', (
            str(tvdb_id), folder or '', json.dumps(data or {}, ensure_ascii=False), int(time.time())
        ))
        conn.commit()


def story_get(key: str):
    """Description persistée (clé « tvdb|imdb : langue ») ; None si absente."""
    with _conn() as conn:
        cur = conn.cursor()
        cur.execute('SELECT plot FROM story_cache WHERE key = ?', (key,))
        r = cur.fetchone()
    return r['plot'] if r else None


def story_set(key: str, plot: str, source: str):
    with _conn() as conn:
        cur = conn.cursor()
        cur.execute('INSERT OR REPLACE INTO story_cache (key, plot, source, loaded_at) VALUES (?, ?, ?, ?)', (
            key, plot or '', source or '', int(time.time())
        ))
        conn.commit()


def series_meta_all():
    with _conn() as conn:
        cur = conn.cursor()
        cur.execute('SELECT tvdb_id, imdb_id, data_json FROM series_meta_cache')
        out = {}
        for r in cur.fetchall():
            try:
                out[r['tvdb_id']] = {'imdb_id': r['imdb_id'] or '', 'data': json.loads(r['data_json'] or '{}')}
            except Exception:
                continue
    return out


def library_metadata_snapshot():
    """Load the metadata maps used by library rendering from one DB snapshot."""
    with _conn() as conn:
        cur = conn.cursor()
        cur.execute('SELECT file_path, media_type, results_json, loaded_at FROM file_search_cache')
        basename_map = {}
        for row in cur.fetchall():
            try:
                base = os.path.basename(row['file_path'])
                if base not in basename_map or (row['loaded_at'] or 0) > (basename_map[base]['loaded_at'] or 0):
                    basename_map[base] = {
                        'media_type': row['media_type'],
                        'results': json.loads(row['results_json'] or '[]'),
                        'loaded_at': row['loaded_at'],
                    }
            except (TypeError, ValueError):
                continue

        cur.execute('SELECT imdb_id, data_json, rating FROM omdb_cache')
        omdb_map = {}
        for row in cur.fetchall():
            try:
                omdb_map[row['imdb_id']] = (
                    json.loads(row['data_json'] or '{}') or {'imdbRating': row['rating']}
                )
            except (TypeError, ValueError):
                omdb_map[row['imdb_id']] = {'imdbRating': row['rating']}

        cur.execute('SELECT tvdb_id, imdb_id, data_json FROM series_meta_cache')
        series_meta = {}
        for row in cur.fetchall():
            try:
                series_meta[row['tvdb_id']] = {
                    'imdb_id': row['imdb_id'] or '',
                    'data': json.loads(row['data_json'] or '{}'),
                }
            except (TypeError, ValueError):
                continue
        series_imdb = {key: value['imdb_id'] for key, value in series_meta.items()}

        episode_omdb = _json_table(cur, 'SELECT key, data_json FROM omdb_episode_cache', 'key')

        return {
            'basename_map': basename_map,
            'omdb_map': omdb_map,
            'series_meta': series_meta,
            'series_imdb': series_imdb,
            'episode_omdb': episode_omdb,
        }


def refresh_due(table: str, refresh_days: int, now: float = None) -> list:
    """Clés d'une table de cache (search_cache, file_search_cache, details_cache,
    series_episodes_cache, OMDb et métadonnées de séries) dont loaded_at est
    plus vieux que refresh_days.
    Les entrées sans loaded_at sont exclues. now permet de tester."""
    if not refresh_days or refresh_days <= 0:
        return []
    if now is None:
        now = time.time()
    cutoff = int(now) - int(refresh_days * 86400)
    col = {'search_cache': 'key', 'file_search_cache': 'fkey',
           'details_cache': 'kind', 'series_episodes_cache': 'series_id',
           'omdb_cache': 'imdb_id', 'omdb_episode_cache': 'key',
           'series_meta_cache': 'tvdb_id'}[table]
    with _conn() as conn:
        cur = conn.cursor()
        try:
            cur.execute(f'SELECT {col}, loaded_at FROM {table} WHERE loaded_at IS NOT NULL AND loaded_at <= ?', (cutoff,))
            return [r[0] for r in cur.fetchall()]
        except Exception:
            return []


_usage_listener = None


def usage_set_listener(fn):
    """Callback appelé après chaque usage_bump (pour le temps réel UI)."""
    global _usage_listener
    _usage_listener = fn


def usage_bump(service: str):
    today = time.strftime('%Y-%m-%d')
    with _conn() as conn:
        cur = conn.cursor()
        cur.execute('SELECT total, day, day_count FROM usage_counters WHERE service = ?', (service,))
        r = cur.fetchone()
        if not r:
            cur.execute('INSERT INTO usage_counters (service, total, day, day_count) VALUES (?, ?, ?, ?)',
                        (service, 1, today, 1))
        elif r['day'] == today:
            cur.execute('UPDATE usage_counters SET total = total + 1, day_count = day_count + 1 WHERE service = ?', (service,))
        else:
            cur.execute('UPDATE usage_counters SET total = total + 1, day = ?, day_count = 1 WHERE service = ?', (today, service))
        conn.commit()
    if _usage_listener:
        try:
            _usage_listener(service)
        except Exception:
            pass


def usage_get():
    with _conn() as conn:
        cur = conn.cursor()
        cur.execute('SELECT service, total, day, day_count FROM usage_counters')
        out = {}
        for r in cur.fetchall():
            out[r['service']] = {'total': r['total'], 'day': r['day'], 'day_count': r['day_count']}
    return out


def purge_stale_cache(roots=None) -> dict:
    """Nettoie les caches de la BDD : supprime les entrées qui ne correspondent
    plus à rien sur le disque.
    - file_search_cache : fichier supprimé (fkey mort)
    - series_meta_cache / series_episodes_cache : [tvdbid-XXX] absent des dossiers
    - media_duration_cache / folder_size_cache : chemin supprimé
    `roots` : list of library root paths to scan for tvdb ids.
    Renvoie {'table': nb_supprimés, ...} + {'scanned_series_dirs': n}."""
    out = {}
    with _conn() as conn:
        cur = conn.cursor()
        # ── file_search_cache : chemins morts ──
        cur.execute('SELECT fkey, file_path FROM file_search_cache')
        dead_fkeys = [r['fkey'] for r in cur.fetchall() if not r['file_path'] or not os.path.exists(r['file_path'])]
        if dead_fkeys:
            cur.executemany('DELETE FROM file_search_cache WHERE fkey = ?', [(k,) for k in dead_fkeys])
        out['file_search_cache'] = len(dead_fkeys)
        # ── series : jamais purgées. La base agrège les séries au fil de
        # l'eau ; changer le dossier d'une bibliothèque ajoute, n'efface pas.
        scanned_dirs = 0
        for root in (roots or []):
            if not root or not os.path.isdir(root):
                continue
            for _dirpath, _dirnames, _filenames in os.walk(root):
                scanned_dirs += 1
        out['series_meta_cache'] = 0
        out['series_episodes_cache'] = 0
        # ── durées + tailles de dossiers : chemins morts ──
        for table in ('media_duration_cache', 'media_probe_cache', 'folder_size_cache'):
            cur.execute(f'SELECT path FROM {table}')
            stale = [r[0] for r in cur.fetchall() if not r[0] or not os.path.exists(r[0])]
            if stale:
                cur.executemany(f'DELETE FROM {table} WHERE path = ?', [(k,) for k in stale])
            out[table] = len(stale)
        out['scanned_series_dirs'] = scanned_dirs
        conn.commit()
    return out


def meta_get(key: str, default=None):
    with _conn() as conn:
        cur = conn.cursor()
        try:
            cur.execute('SELECT value FROM app_meta WHERE key = ?', (key,))
            r = cur.fetchone()
            return r['value'] if r else default
        except Exception:
            return default


def meta_set(key: str, value):
    with _conn() as conn:
        cur = conn.cursor()
        try:
            cur.execute('INSERT OR REPLACE INTO app_meta (key, value) VALUES (?, ?)', (key, str(value)))
            conn.commit()
        except Exception:
            pass


# Initialize DB on import
try:
    init_db()
except Exception:
    pass
