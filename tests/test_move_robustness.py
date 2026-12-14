"""Robustesse des déplacements : temporaires orphelins purgés, blocage signalé."""
import os
import time

import pytest

from src import state
from src.utils import _make_progress, _run_file_op, _sweep_partial_files


def test_sweep_removes_old_partials_keeps_recent_and_real_files(tmp_path):
    old = tmp_path / '.Movie.mkv.abc123.partial'
    old.write_bytes(b'x')
    new = tmp_path / '.Movie2.mkv.def456.partial'
    new.write_bytes(b'x')
    keep = tmp_path / 'Movie.mkv'
    keep.write_bytes(b'x')
    past = time.time() - 3600
    os.utime(old, (past, past))
    assert _sweep_partial_files(str(tmp_path), older_than_sec=60) == 1
    assert not old.exists()
    assert new.exists() and keep.exists()


def test_sweep_missing_dir_is_silent(tmp_path):
    assert _sweep_partial_files(str(tmp_path / 'nope'), older_than_sec=0) == 0


def test_run_file_op_sweeps_stale_partials_before_copying(app_client, tmp_path):
    src = tmp_path / 'in' / 'Movie.mkv'
    src.parent.mkdir()
    src.write_bytes(b'y' * 100)
    dst_dir = tmp_path / 'out'
    dst_dir.mkdir()
    stale = dst_dir / '.Movie.mkv.stale.partial'
    stale.write_bytes(b'z')
    past = time.time() - 3600
    os.utime(stale, (past, past))

    job_id = 'job-sweep'
    _run_file_op(job_id, str(src), str(dst_dir / 'Movie.mkv'),
                 {'id': job_id, 'op': 'move'})
    deadline = time.time() + 10
    while time.time() < deadline and not state.move_progress[job_id].get('finished'):
        time.sleep(0.05)
    prog = state.move_progress[job_id]
    assert prog['finished'] and not prog.get('error')
    assert not stale.exists()
    assert (dst_dir / 'Movie.mkv').exists() and not src.exists()
    state.move_progress.pop(job_id, None)


def test_progress_reports_stalled_worker(app_client):
    job = 'stall-job'
    state.move_progress[job] = _make_progress(100)
    state.move_progress[job].update({'phase': 'copying', 'finished': False,
                                     'updated': time.time() - 60})
    data = app_client.get(f'/api/move-progress/{job}').get_json()
    assert data['finished'] is True
    assert 'bloqué' in data['error']
    state.move_progress.pop(job, None)


def test_progress_fresh_worker_not_stalled(app_client):
    job = 'fresh-job'
    state.move_progress[job] = _make_progress(100)
    state.move_progress[job].update({'phase': 'copying', 'finished': False,
                                     'updated': time.time()})
    data = app_client.get(f'/api/move-progress/{job}').get_json()
    assert data['finished'] is False
    state.move_progress.pop(job, None)


def test_progress_unknown_job_404(app_client):
    data = app_client.get('/api/move-progress/missing-job').get_json()
    assert data['finished'] is True and data['verified'] is False


def test_move_retries_after_transient_copy_failure(monkeypatch, tmp_path):
    # Coupure SMB au fsync de la première tentative : la seconde doit réussir.
    import os as _os
    from src.utils import _move_path
    src = tmp_path / 'a.mkv'
    src.write_bytes(b'x' * 100)
    dst_dir = tmp_path / 'out'
    dst_dir.mkdir()
    dst = dst_dir / 'a.mkv'
    state.move_progress['retry-ok'] = _make_progress(100)
    real_fsync = _os.fsync
    calls = {'n': 0}

    def flaky_fsync(fd):
        calls['n'] += 1
        if calls['n'] == 1:
            raise OSError(5, 'shared connection interrupted')
        return real_fsync(fd)

    monkeypatch.setattr(_os, 'fsync', flaky_fsync)
    try:
        _move_path(str(src), str(dst), job_id='retry-ok')
    finally:
        state.move_progress.pop('retry-ok', None)
    assert dst.exists() and not src.exists()
    assert not list(dst_dir.glob('*.partial'))


def test_move_gives_up_after_three_attempts(monkeypatch, tmp_path):
    import os as _os
    from src.utils import _move_path
    src = tmp_path / 'a.mkv'
    src.write_bytes(b'x' * 100)
    dst_dir = tmp_path / 'out'
    dst_dir.mkdir()
    dst = dst_dir / 'a.mkv'
    state.move_progress['retry-fail'] = _make_progress(100)

    def dead_fsync(fd):
        raise OSError(5, 'shared connection interrupted')

    monkeypatch.setattr(_os, 'fsync', dead_fsync)
    try:
        with pytest.raises(OSError, match='shared connection interrupted'):
            _move_path(str(src), str(dst), job_id='retry-fail')
    finally:
        state.move_progress.pop('retry-fail', None)
    assert src.exists() and not dst.exists()
    assert not list(dst_dir.glob('*.partial'))


def test_move_path_reports_temp_vanished_mid_copy(monkeypatch, tmp_path):
    # Temporaire supprimé de l'extérieur pendant la copie (balayage, redémarrage) :
    # message clair au lieu d'un ENOENT cryptique sur le chemin .partial.
    import os as _os
    from src.utils import _move_path
    src = tmp_path / 'a.mkv'
    src.write_bytes(b'x' * 100)
    dst_dir = tmp_path / 'out'
    dst_dir.mkdir()
    dst = dst_dir / 'a.mkv'
    state.move_progress['temp-vanish'] = _make_progress(100)
    flag = {'set': False}
    real_fsync = _os.fsync
    real_lexists = _os.path.lexists

    def lie_about_temp(path):
        # Sous Windows le handle est ouvert jusqu'à la sortie du with : dès que
        # la copie est finie, on supprime réellement le partiel (comme le ferait
        # un balayage externe) et on ment sur lexists pour déclencher le garde.
        if flag['set'] and str(path).endswith('.partial'):
            if real_lexists(path):
                try:
                    _os.remove(path)
                except OSError:
                    pass
            return False
        return real_lexists(path)

    def after_copy(fd):
        real_fsync(fd)
        flag['set'] = True

    monkeypatch.setattr(_os.path, 'lexists', lie_about_temp)
    monkeypatch.setattr(_os, 'fsync', after_copy)
    try:
        with pytest.raises(OSError, match='temporaire a disparu'):
            _move_path(str(src), str(dst), job_id='temp-vanish')
    finally:
        state.move_progress.pop('temp-vanish', None)
