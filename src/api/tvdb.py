"""Client TVDB (tvdb_v4_official) : recherche, détails, épisodes."""
import re
import logging
import threading
import time
from typing import Dict, List, Optional

import tvdb_v4_official

from .. import db

logger = logging.getLogger(__name__)

# Garde-fou de débit : espèce minimale entre deux appels TVDB pour que les
# rafales (pré-remplissage, warm, renommage, pagination) n'enchaînent pas trop
# vite et ne déclenchent pas de 429 côté TVDB.
_TVDB_MIN_INTERVAL = 0.2
_tvdb_slot_lock = threading.Lock()
_tvdb_next_slot = [0.0]


def _tvdb_throttle():
    """Attend le prochain créneau TVDB (min _TVDB_MIN_INTERVAL entre appels)."""
    with _tvdb_slot_lock:
        now = time.monotonic()
        slot = max(now, _tvdb_next_slot[0])
        _tvdb_next_slot[0] = slot + _TVDB_MIN_INTERVAL
        if slot > now:
            time.sleep(slot - now)


class TVDBAPIHandler:
    def __init__(self, api_key: str, pin: Optional[str] = None):
        self.api_key = api_key
        self.pin = pin
        self._localized_episode_cache = {}
        try:
            self.client = tvdb_v4_official.TVDB(api_key, pin=pin) if pin else tvdb_v4_official.TVDB(api_key)
            logger.info("TVDB API client initialized")
        except Exception as e:
            logger.error(f"Failed to initialize TVDB client: {e}")
            raise

    # ── Helpers ──────────────────────────────────────────────────────────────

    @staticmethod
    def _ids_from(ids) -> tuple[str, str]:
        imdb = next((r['id'] for r in ids if r.get('sourceName') == 'IMDB'), '')
        tmdb = next((r['id'] for r in ids if 'TheMovieDB' in r.get('sourceName', '')), '')
        return imdb, tmdb

    def _remote_ids(self, data: dict) -> tuple[str, str]:
        return self._ids_from(data.get('remoteIds') or data.get('remote_ids', []))

    def _cert(self, data: dict) -> str:
        ratings = data.get('contentRatings') or []
        for cr in ratings:
            if cr.get('country') in ('usa', 'us', 'USA'):
                return cr.get('name', '')
        return ratings[0].get('name', '') if ratings else ''

    def _poster(self, data: dict, poster_type: int) -> str:
        p = data.get('image', '')
        if not p:
            for art in data.get('artworks', []):
                if art.get('type') == poster_type:
                    return art.get('image', '')
        return p

    @staticmethod
    def _slug(data: dict):
        return (data.get('slug') or data.get('seriesSlug') or data.get('series_slug')
                or data.get('url', '').rstrip('/').split('/')[-1])

    @staticmethod
    def _status(data: dict) -> str:
        st = data.get('status')
        return st.get('name', '') if isinstance(st, dict) else ''

    @staticmethod
    def _people(data: dict, lead_types, actor_limit=None):
        """(premiers rôles de lead_types, acteurs) depuis la liste 'characters'."""
        lead, actors = [], []
        for ch in (data.get('characters') or []):
            ptype, name = ch.get('peopleType', ''), ch.get('personName', '') or ch.get('name', '')
            if not name:
                continue
            if ptype in lead_types:
                lead.append(name)
            elif ptype in ('Actor', 'Actress') and (actor_limit is None or len(actors) < actor_limit):
                actors.append(name)
        return lead, actors

    def _normalize_year(self, year) -> Optional[int]:
        try:
            return int(year) if year not in (None, '', 'None') else None
        except (TypeError, ValueError):
            return None

    # ── Search ───────────────────────────────────────────────────────────────

    def _parse_search_result(self, result: dict, media_type: str) -> dict:
        air_time = result.get('first_air_time') or result.get('first_air_date', '')
        year = result.get('year') or (air_time.split('-')[0] if air_time else None)
        year = self._normalize_year(year)
        tvdb_id = result.get('tvdb_id') or result.get('id')
        remote_ids = result.get('remote_ids', [])
        imdb, tmdb = self._ids_from(remote_ids)
        return {
            'id': tvdb_id, 'id_tvdb': str(tvdb_id),
            'tvdb_slug': self._slug(result),
            'imdb_id': imdb, 'tmdb_id': tmdb,
            'remote_ids': remote_ids,
            'title': result.get('name', ''), 'year': year,
            'date': air_time,
            'score': result.get('score'), 'source': 'tvdb', 'type': result.get('type', media_type),
            'overview': result.get('overview', ''),
            'poster': result.get('image_url', ''),
            'translations': result.get('translations', {}),
        }

    @staticmethod
    def imdb_from_name(name: str) -> str:
        """Extrait l'ID IMDb d'un nom de fichier : « ... [imdb-tt12345678] ... »."""
        m = re.search(r'\[imdb(?:id)?-(tt?\d+)\]', str(name or ''), re.I)
        return m.group(1).lower() if m else ''

    @staticmethod
    def _reorder_by_imdb(results: List[Dict], imdb_id: str) -> List[Dict]:
        """Place en tête le résultat dont l'ID IMDb correspond (id extrait du nom
        de fichier). Si aucun ne correspond, la liste est inchangée."""
        imdb = str(imdb_id or '').strip().lower()
        if not imdb or not results:
            return results
        idx = next((i for i, r in enumerate(results)
                    if str(r.get('imdb_id') or '').strip().lower() == imdb), None)
        if idx is None or idx == 0:
            return results
        picked = results[:idx] + results[idx + 1:]
        return [results[idx]] + picked

    def _search(self, title: str, year: Optional[int], imdb_id: str,
                media_type: str, label: str, extra=None) -> List[Dict]:
        """Recherche TVDB commune aux séries et aux films ; `extra(item, raw)`
        ajoute les champs spécifiques (réalisateur, genres) aux films."""
        try:
            logger.info(f"[TVDB API] → recherche {label} « {title} » (année {year or '-'}, imdb={imdb_id or '-'})")
            results = []
            filtered = []
            seen_ids = set()
            # Le titre seul ne matche pas toujours le bon enregistrement (nom de
            # fichier tronqué ou traduit) ; l'id IMDb du nom de fichier, quand il
            # existe, est interrogé en complément et dédupliqué par id.
            queries = [title] + ([imdb_id] if imdb_id else [])
            for q in queries:
                _tvdb_throttle()
                data = self.client.search(q, type=media_type) or []
                db.usage_bump('tvdb')
                for r in data[:50]:
                    try:
                        item = self._parse_search_result(r, media_type)
                        if extra:
                            extra(item, r)
                        rid = str(item.get('id') or '')
                        if rid:
                            if rid in seen_ids:
                                continue
                            seen_ids.add(rid)
                        results.append(item)
                        if year and item['year'] and abs(item['year'] - year) > 1:
                            continue
                        filtered.append(item)
                    except Exception as e:
                        logger.debug(f"Error parsing {media_type} result: {e}")
            picked = filtered or results
            picked = self._reorder_by_imdb(picked, imdb_id)
            head = (f" → {imdb_id} en tête" if imdb_id and picked
                    and str(picked[0].get('imdb_id') or '').lower() == str(imdb_id).lower() else '')
            logger.info(f"[TVDB API] ← {label} « {title} » : {len(picked)} résultat(s)" + head)
            return picked
        except Exception as e:
            logger.error(f"{media_type.capitalize()} search error: {e}")
            return []

    def search_series(self, title: str, year: Optional[int] = None, imdb_id: str = '') -> List[Dict]:
        return self._search(title, year, imdb_id, 'series', 'série')

    def search_movie(self, title: str, year: Optional[int] = None, imdb_id: str = '') -> List[Dict]:
        def _movie_extra(item, r):
            item['director'] = r.get('director', '')
            item['genres'] = ', '.join(r['genres']) if isinstance(r.get('genres'), list) else ''
        return self._search(title, year, imdb_id, 'movie', 'film', _movie_extra)

    # ── Auto search ──────────────────────────────────────────────────────────

    def _looks_like_tv(self, title='', filename='', season=None, episode=None) -> bool:
        if season or episode:
            return True
        patterns = [r'[Ss]\d{1,2}[Ee]\d{1,2}', r'\b\d{1,2}x\d{2}\b', r'\bsea?son\s*\d+\b', r'\bepisode\s*\d+\b']
        return any(re.search(p, f"{title} {filename}", re.IGNORECASE) for p in patterns)

    def _score(self, results, title, year) -> int:
        if not results:
            return -1
        score = len(results)
        top = results[0]
        if str(top.get('title', '')).strip().lower() == str(title or '').strip().lower():
            score += 3
        if year and top.get('year'):
            try:
                if abs(int(top['year']) - int(year)) <= 1:
                    score += 2
            except (TypeError, ValueError):
                pass
        return score

    def search_auto(self, title, year=None, filename='', season=None, episode=None, media_hint='') -> Dict:
        year = self._normalize_year(year)
        imdb_id = self.imdb_from_name(filename)
        movies = self.search_movie(title, year, imdb_id)
        series = self.search_series(title, year, imdb_id)
        is_tv = self._looks_like_tv(title, filename, season, episode)

        ms = self._score(movies, title, year) + (1 if media_hint == 'movie' else 0)
        ss = self._score(series, title, year) + (5 if is_tv else 0) + (1 if media_hint == 'tv' else 0)

        if ss > ms:
            if series:
                return {'media_type': 'tv', 'results': series}
            if movies:
                return {'media_type': 'movie', 'results': movies}
        elif ms > ss:
            if movies:
                return {'media_type': 'movie', 'results': movies}
            if series:
                return {'media_type': 'tv', 'results': series}
        if is_tv and series:
            return {'media_type': 'tv', 'results': series}
        if movies:
            return {'media_type': 'movie', 'results': movies}
        if series:
            return {'media_type': 'tv', 'results': series}
        return {'media_type': 'tv' if is_tv else 'movie', 'results': []}

    def _translation_for(self, translations: Dict[str, str], lang: str) -> str:
        """Titre traduit pour une langue (code 2 ou 3 lettres) depuis un dict
        de traductions clé en code 3 lettres."""
        if not translations or not lang:
            return ''
        from ..naming import _LANG_MAP
        lang = str(lang).lower()
        code = _LANG_MAP.get(lang, lang)
        return translations.get(code) or translations.get(lang) or ''

    def _fetch_translations(self, media_method: str, media_id: int, original_language: str) -> Dict[str, str]:
        """Récupère les titres traduits (langue originale + anglais) via l'endpoint
        de traduction TVDB, quand la recherche n'a pas fourni de « translations ».
        Renvoie un dict {code_3lettres: titre}."""
        out: Dict[str, str] = {}
        langs = [lang for lang in (original_language or '', 'en') if lang]
        # L'endpoint TVDB attend des codes ISO 639-2/T à 3 lettres.
        from ..naming import _LANG_MAP
        for lang in dict.fromkeys(langs):
            code = _LANG_MAP.get(lang, lang)
            if len(code) != 3:
                continue
            try:
                logger.info(f"[TVDB API] → traduction {media_method} id={media_id} ({code})")
                _tvdb_throttle()
                res = getattr(self.client, media_method)(media_id, code)
                db.usage_bump('tvdb')
                name = (res or {}).get('name', '')
                if name:
                    out[code] = name
            except Exception as e:
                logger.debug(f"TVDB translation fetch ({media_method} {media_id} {code}) : {e}")
        return out

    # ── Details ──────────────────────────────────────────────────────────────

    def _details_ids(self, media_id: int, data: dict, sd: Dict, trans_method: str):
        """(imdb, tmdb, traductions) avec replis sur search_data puis endpoint traduction."""
        imdb, tmdb = self._remote_ids(data)
        imdb = imdb or sd.get('imdb_id', '')
        tmdb = tmdb or sd.get('tmdb_id', '')
        translations = sd.get('translations', {})
        if not translations:
            translations = self._fetch_translations(trans_method, media_id, data.get('originalLanguage', ''))
        return imdb, tmdb, translations

    def get_series_details(self, series_id: int, search_data: Dict = None) -> Dict:
        try:
            logger.info(f"[TVDB API] → détails série id={series_id}")
            _tvdb_throttle()
            s = self.client.get_series_extended(series_id)
            db.usage_bump('tvdb')
            imdb, tmdb, translations = self._details_ids(series_id, s, search_data or {},
                                                         'get_series_translation')

            first_aired = s.get('firstAired') or s.get('first_air_date') or s.get('first_air_time', '')
            year = first_aired[:4] if first_aired else s.get('year', '')
            genres = [g.get('name', '') for g in s.get('genres', [])]

            network = ''
            for co in (s.get('companies') or []):
                if isinstance(co, dict):
                    ctype = co.get('companyType', {}).get('companyTypeName', '') if isinstance(co.get('companyType'), dict) else ''
                    if 'network' in ctype.lower() or not network:
                        network = co.get('name', '')
                        if 'network' in ctype.lower():
                            break

            creators, actors = self._people(s, ('Creator', 'ShowRunner'), actor_limit=5)

            real_seasons = [x for x in (s.get('seasons') or []) if x.get('type', {}).get('type') == 'official']
            season_count = len(real_seasons) or len(s.get('seasons') or [])

            details = {
                'id': series_id, 'tvdbid': str(series_id),
                'tvdb_slug': self._slug(s),
                'imdbid': imdb, 'imdb': imdb, 'tmdbid': tmdb, 'tmdb': tmdb,
                'title': s.get('name', ''), 'n': s.get('name', ''),
                'original_title': self._translation_for(translations, s.get('originalLanguage', 'en')) or s.get('name', ''),
                'translations': translations,
                'year': str(year) if year else '', 'y': str(year) if year else '',
                'startdate': first_aired,
                'genres': ', '.join(genres), 'genre': genres[0] if genres else '',
                'certification': self._cert(s),
                'language': s.get('originalLanguage', ''),
                'country': s.get('originalCountry', ''),
                'network': network,
                'status': self._status(s),
                'season_count': season_count, 'sc': season_count,
                'season_types': s.get('seasonTypes') or [],
                'score': s.get('score'), 'rating': None,
                'director': ', '.join(creators),
                'actors': actors, 'actor': actors[0] if actors else '',
                'poster': self._poster(s, 2),
                'overview': '', 'source': 'tvdb',
            }
            logger.info(f"[TVDB API] ← série id={series_id} : « {details['title']} » ({details['year']}) → imdb={details.get('imdbid') or '-'}")
            return details
        except Exception as e:
            logger.error(f"Series details error: {e}")
            return {'id': series_id, 'tvdbid': str(series_id), 'title': '', 'year': '', 'source': 'tvdb'}

    def get_movie_details(self, movie_id: int, search_data: Dict = None) -> Dict:
        try:
            logger.info(f"[TVDB API] → détails film id={movie_id}")
            _tvdb_throttle()
            m = self.client.get_movie_extended(movie_id)
            db.usage_bump('tvdb')
            wikidata = next((r['id'] for r in (m.get('remoteIds') or []) if r.get('sourceName') == 'Wikidata'), '')
            imdb, tmdb, translations = self._details_ids(movie_id, m, search_data or {},
                                                         'get_movie_translation')

            year = m.get('year')
            releases = m.get('releases', [])
            if not year and releases:
                year = releases[0].get('date', '')[:4] or None
            release_date = releases[0].get('date', '') if releases else ''

            genres = [g.get('name', '') for g in m.get('genres', [])]
            studio = next((co.get('name', '') for co in (m.get('companies') or []) if isinstance(co, dict)), '')
            directors, actors = self._people(m, ('Director',))

            details = {
                'id': movie_id, 'tvdbid': str(movie_id),
                'tvdb_slug': self._slug(m),
                'imdbid': imdb, 'imdb': imdb, 'tmdbid': tmdb, 'tmdb': tmdb,
                'wikidataid': wikidata,
                'title': m.get('name', ''), 'n': m.get('name', ''),
                'original_title': self._translation_for(translations, m.get('originalLanguage', 'en')) or m.get('name', ''),
                'translations': translations,
                'year': str(year) if year else '', 'y': str(year) if year else '',
                'release_date': release_date, 'd': release_date,
                'runtime': m.get('runtime'), 'score': m.get('score'), 'rating': None,
                'genres': ', '.join(genres), 'genre': genres[0] if genres else '',
                'certification': self._cert(m),
                'language': m.get('originalLanguage', ''),
                'country': m.get('originalCountry', ''),
                'studio': studio,
                'director': ', '.join(directors),
                'actors': actors, 'actor': actors[0] if actors else '',
                'poster': self._poster(m, 14),
                'overview': '', 'source': 'tvdb',
                'status': self._status(m),
            }
            logger.info(f"[TVDB API] ← film id={movie_id} : « {details['title']} » ({details['year']}) → imdb={imdb or '-'}")
            return details
        except Exception as e:
            logger.error(f"Movie details error: {e}")
            return {'id': movie_id, 'tvdbid': str(movie_id), 'title': '', 'year': '', 'source': 'tvdb'}

    def get_series_episodes(self, series_id: int, season: Optional[int] = None, page: int = 0,
                            season_type: str = 'default', lang: str = None) -> Dict:
        try:
            cache_key = (series_id, season, page, season_type, lang)
            cache = getattr(self, '_localized_episode_cache', None)
            if cache is None:
                cache = self._localized_episode_cache = {}
            cached = cache.get(cache_key) if lang else None
            if cached and time.time() - cached[0] < 86400:
                return cached[1]

            def _cache(response):
                if lang and response['episodes']:
                    cache[cache_key] = (time.time(), response)

            logger.info(f"[TVDB API] → épisodes série id={series_id}")
            all_episodes = []
            current_page = page
            total_pages = 1
            seen_next = set()
            # Ne pas limiter arbitrairement les séries longues (Pokémon, etc.)
            # à 20 pages : TVDB fournit le nombre réel de pages dans la réponse.
            # Le plafond protège seulement une réponse API incohérente.
            while current_page < 100:
                kwargs = {'season_type': season_type, 'page': current_page}
                if lang:
                    kwargs['lang'] = lang
                _tvdb_throttle()
                result = self.client.get_series_episodes(series_id, **kwargs)
                db.usage_bump('tvdb')
                found_season = False
                for ep in result.get('episodes', []):
                    ep_season = ep.get('seasonNumber')
                    if season is not None:
                        if ep_season == season:
                            found_season = True
                            all_episodes.append(self._parse_episode(ep))
                        elif ep_season > season and found_season:
                            response = {'series_id': series_id, 'episodes': all_episodes, 'source': 'tvdb'}
                            _cache(response)
                            return response
                    else:
                        all_episodes.append(self._parse_episode(ep))
                total_pages = result.get('totalPages') or result.get('total_pages')
                links = getattr(getattr(self.client, 'request', None), 'links', None) or {}
                next_link = links.get('next') if isinstance(links, dict) else None
                if total_pages is not None:
                    has_next = current_page < int(total_pages) - 1
                else:
                    has_next = bool(next_link) and next_link not in seen_next
                if not has_next:
                    break
                if next_link:
                    seen_next.add(next_link)
                current_page += 1
            logger.info(f"[TVDB API] ← épisodes série id={series_id} : {len(all_episodes)} épisode(s) récupéré(s)")
            response = {'series_id': series_id, 'episodes': all_episodes, 'source': 'tvdb'}
            _cache(response)
            return response
        except Exception as e:
            logger.error(f"Series episodes error: {e}")
            return {'series_id': series_id, 'episodes': [], 'source': 'tvdb'}

    def get_series_seasons(self, series_id: int, max_age: int = 86400) -> Dict:
        """Liste des saisons officielles d'une série avec leur poster.
        Cache 24h (BDD) : le premier appel fait 1 get_series_extended +
        1 get_season_extended par saison sans image ; les suivants coûtent 0 requête."""
        cached = db.series_seasons_get(str(series_id), max_age)
        if cached and cached.get('seasons'):
            return cached
        try:
            _tvdb_throttle()
            s = self.client.get_series_extended(series_id)
            db.usage_bump('tvdb')
            out = []
            for x in s.get('seasons') or []:
                stype = (x.get('type') or {}).get('type', '')
                if stype and stype != 'official':
                    continue
                num = x.get('number')
                if num is None:
                    continue
                sid = x.get('id')
                poster = x.get('image', '') or ''
                year = x.get('year', '')
                if not poster and sid:
                    try:
                        _tvdb_throttle()
                        se = self.client.get_season_extended(sid)
                        db.usage_bump('tvdb')
                        poster = se.get('image', '') or ''
                        year = se.get('year', '') or year
                    except Exception:
                        pass
                out.append({'number': int(num), 'id': sid, 'poster': poster, 'year': str(year) if year else ''})
            out.sort(key=lambda r: r['number'])
            data = {'seasons': out}
            db.series_seasons_set(str(series_id), data)
            return data
        except Exception as e:
            logger.warning(f"Series seasons fetch error for {series_id}: {e}")
            return {'seasons': (cached or {}).get('seasons', [])}

    def _parse_episode(self, ep: dict) -> dict:
        s, e = ep.get('seasonNumber'), ep.get('number')
        return {
            'id': ep.get('id'), 'tvdbid': str(ep.get('id')),
            'season': s, 's': s, 'episode': e, 'e': e,
            'absolute': ep.get('absoluteNumber'),
            'sxe': f"{s}x{str(e).zfill(2)}" if s and e else None,
            's00e00': f"S{str(s).zfill(2)}E{str(e).zfill(2)}" if s and e else None,
            'title': ep.get('name', ''), 't': ep.get('name', ''),
            'episode_title': ep.get('name', ''),
            'overview': ep.get('overview', ''),
            'airdate': ep.get('aired', ''), 'd': ep.get('aired', ''),
            'runtime': ep.get('runtime'),
            'rating': round(ep.get('score', 0) / 10, 1) if ep.get('score') else None,
            'score': ep.get('score'), 'source': 'tvdb',
            **(({'image': ep['image'], 'poster': ep['image']}) if 'image' in ep else {}),
        }
