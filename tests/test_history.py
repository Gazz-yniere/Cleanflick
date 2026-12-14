import time

from src import history


def _wait_job(app_client, job_id):
    """Attend la fin d'un job de déplacement asynchrone (revert cross-dossier)."""
    prog = {}
    for _ in range(80):
        prog = app_client.get(f'/api/move-progress/{job_id}').get_json()
        if prog.get('finished'):
            return prog
        time.sleep(0.05)
    return prog


def test_history_path_status_cache_supports_explicit_refresh(tmp_path):
    path = str(tmp_path / 'entry.mkv')
    with open(path, 'wb') as media:
        media.write(b'x')
    history.invalidate_path_statuses()

    assert history.path_existence_statuses([path]) == {path: True}
    tmp_path.joinpath('entry.mkv').unlink()

    assert history.path_existence_statuses([path]) == {path: True}
    assert history.path_existence_statuses([path], refresh=True) == {path: False}
    history.invalidate_path_statuses()


def test_history_path_status_invalidation(tmp_path):
    path_obj = tmp_path / 'entry.mkv'
    path_obj.write_bytes(b'x')
    path = str(path_obj)
    history.invalidate_path_statuses()

    assert history.path_existence_statuses([path]) == {path: True}
    path_obj.unlink()
    history.invalidate_path_statuses([path])

    assert history.path_existence_statuses([path]) == {path: False}
    history.invalidate_path_statuses()


def test_history_endpoint_reuses_statuses_and_force_refreshes(
        app_client, tmp_path, monkeypatch):
    from src import db

    paths = [str(tmp_path / f'{name}.mkv') for name in ('from', 'to')]
    with open(paths[1], 'wb') as media:
        media.write(b'x')
    db.add_history({
        'id': 'status-cache', 'op': 'move', 'date': '2026-01-01',
        'from_path': paths[0], 'from_name': 'from.mkv',
        'to_path': paths[1], 'to_name': 'to.mkv',
    })
    history.invalidate_path_statuses()
    checks = []
    original_check = history._path_exists

    def counted_check(path):
        checks.append(path)
        return original_check(path)

    monkeypatch.setattr(history, '_path_exists', counted_check)

    first = app_client.get('/api/history?limit=100&offset=0')
    assert first.status_code == 200
    assert first.get_json()[0]['revert_status'] == 'available'
    assert len(checks) == 2

    second = app_client.get('/api/history?limit=100&offset=0')
    assert second.status_code == 200
    assert len(checks) == 2

    refreshed = app_client.get('/api/history?limit=100&offset=0&refresh=1')
    assert refreshed.status_code == 200
    assert len(checks) == 4
    history.invalidate_path_statuses()


def test_rename_groups_subtitles_on_parent_entry(app_client, tmp_path):
    from src import db

    src = tmp_path / 'old.mkv'
    src.write_bytes(b'x')
    sub = tmp_path / 'old.srt'
    sub.write_bytes(b'x')
    history.invalidate_path_statuses()

    resp = app_client.post('/api/rename', json={'path': str(src), 'new_name': 'new.mkv'})
    assert resp.status_code == 200
    assert resp.get_json()['success'] is True

    rows = db.get_history(10, 0)
    renames = [r for r in rows if r['op'] == 'rename']
    # Une seule ligne pour le film : les sous-titres suivent en extra.subs.
    assert len(renames) == 1
    subs = renames[0].get('subs') or []
    assert len(subs) == 1
    assert subs[0]['to_path'].endswith('new.srt')
    assert (tmp_path / 'new.srt').exists()
    history.invalidate_path_statuses()


def test_revert_follows_chain_after_later_move(app_client, tmp_path):
    from src import db

    origin = tmp_path / 'origin' / 'file.mkv'
    landed = tmp_path / 'landed' / 'file.mkv'
    moved = tmp_path / 'moved' / 'file.mkv'
    for p in (landed, moved):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b'x')
    history.invalidate_path_statuses()

    db.add_history({'id': 'e1', 'op': 'move', 'date': '2026-01-01',
                    'from_path': str(origin), 'from_name': 'file.mkv',
                    'to_path': str(landed), 'to_name': 'file.mkv'})
    db.add_history({'id': 'e2', 'op': 'move', 'date': '2026-01-02',
                    'from_path': str(landed), 'from_name': 'file.mkv',
                    'to_path': str(moved), 'to_name': 'file.mkv'})

    listed = app_client.get('/api/history?limit=100&offset=0&refresh=1').get_json()
    e1 = next(r for r in listed if r['id'] == 'e1')
    # Chaîne suivie : le fichier vit ailleurs que où e1 l'avait laissé.
    assert e1['revert_status'] == 'superseded'
    assert e1['revert_current'] == str(moved)

    resp = app_client.post('/api/revert', json={'id': 'e1'})
    assert resp.status_code == 200
    body = resp.get_json()
    assert body['success'] is True
    prog = _wait_job(app_client, body['job_id'])
    assert prog.get('error') is None
    assert not moved.exists()
    assert origin.exists()
    history.invalidate_path_statuses()


def test_revert_recreates_missing_origin_dir(app_client, tmp_path):
    from src import db

    landed = tmp_path / 'landed' / 'file.mkv'
    landed.parent.mkdir(parents=True, exist_ok=True)
    landed.write_bytes(b'x')
    origin = tmp_path / 'gone' / 'file.mkv'
    history.invalidate_path_statuses()

    db.add_history({'id': 'e3', 'op': 'move', 'date': '2026-01-01',
                    'from_path': str(origin), 'from_name': 'file.mkv',
                    'to_path': str(landed), 'to_name': 'file.mkv'})

    resp = app_client.post('/api/revert', json={'id': 'e3'})
    assert resp.status_code == 200
    prog = _wait_job(app_client, resp.get_json()['job_id'])
    assert prog.get('error') is None
    assert origin.exists()
    history.invalidate_path_statuses()


def test_revert_conflict_when_origin_occupied(app_client, tmp_path):
    from src import db

    origin = tmp_path / 'origin' / 'other.mkv'
    landed = tmp_path / 'landed' / 'file.mkv'
    for p in (origin, landed):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b'x')
    history.invalidate_path_statuses()

    # La place d'origine est occupée par un autre fichier que le nôtre.
    db.add_history({'id': 'e4', 'op': 'move', 'date': '2026-01-01',
                    'from_path': str(origin), 'from_name': 'other.mkv',
                    'to_path': str(landed), 'to_name': 'file.mkv'})

    listed = app_client.get('/api/history?limit=100&offset=0&refresh=1').get_json()
    e4 = next(r for r in listed if r['id'] == 'e4')
    assert e4['revert_status'] == 'conflict'
    assert e4['can_revert'] is False

    resp = app_client.post('/api/revert', json={'id': 'e4'})
    assert resp.status_code == 409
    assert resp.get_json()['conflict'] is True
    # Rien n'est écrasé ni déplacé.
    assert landed.exists()
    assert origin.exists()
    history.invalidate_path_statuses()


def test_revert_missing_when_file_nowhere(app_client, tmp_path):
    from src import db

    landed = tmp_path / 'landed' / 'file.mkv'
    history.invalidate_path_statuses()

    db.add_history({'id': 'e5', 'op': 'rename', 'date': '2026-01-01',
                    'from_path': str(tmp_path / 'a.mkv'), 'from_name': 'a.mkv',
                    'to_path': str(landed), 'to_name': 'file.mkv'})

    listed = app_client.get('/api/history?limit=100&offset=0&refresh=1').get_json()
    e5 = next(r for r in listed if r['id'] == 'e5')
    assert e5['revert_status'] == 'missing'

    resp = app_client.post('/api/revert', json={'id': 'e5'})
    assert resp.status_code == 400
    history.invalidate_path_statuses()
