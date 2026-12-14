"""Recherche TVDB : requête complémentaire par id IMDb du nom + déduplication."""
from src import db
from src.api.tvdb import TVDBAPIHandler


class _FakeClient:
    def __init__(self, by_query):
        self.by_query = by_query
        self.calls = []

    def search(self, q, type=None):
        self.calls.append((q, type))
        return self.by_query.get(q, [])


def _raw(rid, name, year, imdb=''):
    return {'id': rid, 'name': name, 'first_air_date': f'{year}-05-01',
            'remote_ids': [{'id': imdb, 'sourceName': 'IMDB'}] if imdb else []}


def _handler(by_query, tmp_path, monkeypatch):
    monkeypatch.setattr(db, 'DB_PATH', str(tmp_path / 'usage.db'))
    db.init_db()
    h = TVDBAPIHandler.__new__(TVDBAPIHandler)
    h.client = _FakeClient(by_query)
    return h


def test_search_merges_imdb_query_and_dedups(tmp_path, monkeypatch):
    # Nom de fichier porteur de tt0443272 mais titre trompeur (« In The Air ») :
    # la requête par id IMDb doit faire remonter le bon enregistrement.
    h = _handler({
        'In The Air': [_raw(1, 'In The Air', 2009)],
        'tt0443272': [_raw(1, 'In The Air', 2009),
                      _raw(1579, 'Up in the Air', 2009, imdb='tt0443272')],
    }, tmp_path, monkeypatch)
    res = h.search_movie('In The Air', 2009, 'tt0443272')
    ids = [r['id'] for r in res]
    assert ids[0] == 1579          # l'id IMDb du nom remonte en tête
    assert ids.count(1) == 1       # dédupliqué entre les deux requêtes
    assert h.client.calls[0][0] == 'In The Air'
    assert h.client.calls[1][0] == 'tt0443272'


def test_search_without_imdb_single_query(tmp_path, monkeypatch):
    h = _handler({'Wild France': [_raw(452979, 'Wild France', 2013)]}, tmp_path, monkeypatch)
    res = h.search_series('Wild France')
    assert [r['id'] for r in res] == [452979]
    assert len(h.client.calls) == 1
