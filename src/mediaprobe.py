"""Sonde média par fichier : pistes (résolution, codecs, langues) + tags nom.

`mediaduration.probe_tracks` fait le parse binaire des en-têtes ; ce module
gère la mise en cache par fichier (mémoire + base, invalidée si taille/mtime
change) et la fusion avec les tags extraits du nom de fichier, qui sert de
repli quand le conteneur n'est pas sondable."""
import json
import os
import re
import logging

from . import db, mediaduration

logger = logging.getLogger(__name__)

_PROBE_CACHE = {}
_PROBE_CACHE_KEY = object()  # sentinelle : absent du cache
# Version du format de probe : incrémenter invalide les caches en base dont
# le parse binaire a évolué (sinon un ancien {} reste collé pour toujours).
_PROBE_VERSION = 2

# Codes langue Matroska/ISO → libellés d'affichage courts.
_LANG = {
    'fre': 'FR', 'fra': 'FR', 'eng': 'EN', 'spa': 'ES', 'ger': 'DE', 'deu': 'DE',
    'ita': 'IT', 'jpn': 'JA', 'jpa': 'JA', 'chi': 'ZH', 'zho': 'ZH', 'kor': 'KO',
    'por': 'PT', 'rus': 'RU', 'ara': 'AR', 'dut': 'NL', 'nld': 'NL', 'swe': 'SV',
    'pol': 'PL', 'tur': 'TR', 'hin': 'HI', 'tam': 'TA', 'tel': 'TE', 'thi': 'TH',
    'heb': 'HE', 'nor': 'NO', 'dan': 'DA', 'fin': 'FI', 'ces': 'CS', 'slk': 'SK',
    'hun': 'HU', 'ell': 'EL', 'kat': 'KA', 'mac': 'MK', 'bul': 'BG', 'ron': 'RO',
}

_CHANNELS = {1: '1.0', 2: '2.0', 6: '5.1', 8: '7.1'}


def _lang(code):
    if not code:
        return ''
    return _LANG.get(str(code).lower(), str(code).upper()[:3])


def res_label(height):
    if not height:
        return ''
    if height >= 2160:
        return '2160p'
    if height >= 1440:
        return '1440p'
    if height >= 1080:
        return '1080p'
    if height >= 720:
        return '720p'
    if height >= 480:
        return '480p'
    return '480p-'


def parse_media_tags(name):
    """Tags média du nom de fichier : repli quand le probe ne rend rien."""
    t = {}
    m = re.search(r'\b(2160|1440|1080|720|480)\s*[pi]\b', name, re.I)
    if m:
        t['res'] = m.group(1) + 'p'
    m = re.search(r'WEB-?DL|WEB\s*Rip|WEBRip|BluRay|BDRip|HDTV|DVDRip|HDRip|STREAM', name, re.I)
    if m:
        raw = m.group(0).upper().replace(' ', '')
        t['source'] = 'WEB-DL' if raw.startswith('WEB') and 'RIP' not in raw else raw
    m = re.search(r'\b(X264|X265|H\.?264|H\.?265|HEVC|AVC|AV1|VP9)\b', name, re.I)
    if m:
        raw = m.group(1).upper().replace('.', '')
        t['vcodec'] = {'X264': 'H264', 'X265': 'HEVC', 'H264': 'H264', 'H265': 'HEVC',
                       'HEVC': 'HEVC', 'AVC': 'H264', 'AV1': 'AV1', 'VP9': 'VP9'}[raw]
    m = re.search(r'\b(8|10)\s*[- ]?bit\b', name, re.I)
    if m:
        t['depth'] = m.group(1) + 'bit'
    m = re.search(r'DTS-?HD|TRUEHD|ATMOS|E-?AC-?3|AC-?3|AAC|FLAC|OPUS|MP3|DDP', name, re.I)
    if m:
        raw = m.group(0).upper().replace('-', '')
        t['acodec'] = {'DTSHD': 'DTS-HD', 'TRUEHD': 'TrueHD', 'ATMOS': 'Atmos',
                       'EAC3': 'EAC3', 'AC3': 'AC3', 'DDP': 'EAC3', 'AAC': 'AAC',
                       'FLAC': 'FLAC', 'OPUS': 'OPUS', 'MP3': 'MP3'}[raw]
    m = re.search(r'\b(5\.1|7\.1|2\.0)\b', name)
    if m:
        t['channels'] = m.group(1)
    return t


def _merge(probe, path):
    """Sonde binaire → champs d'affichage ; None/vide = rien à afficher."""
    out = {}
    if not probe:
        return out
    v = probe.get('video') or {}
    if v.get('height'):
        out['res'] = res_label(v['height'])
    if v.get('codec'):
        out['vcodec'] = v['codec']
    aud = probe.get('audio') or []
    if aud:
        langs = sorted({_lang(a.get('lang')) for a in aud if a.get('lang')})
        ch = max((a.get('channels') or 0) for a in aud)
        parts = [a.get('codec') or '' for a in aud[:1]]
        if langs:
            parts.append('/'.join(langs))
        if ch:
            parts.append(_CHANNELS.get(ch, f'{ch}ch'))
        out['audio'] = ' '.join(p for p in parts if p)
    subs = probe.get('subs') or []
    if subs:
        langs = sorted({_lang(s.get('lang')) for s in subs if s.get('lang')})
        out['subs'] = '/'.join(langs) if langs else f'{len(subs)} pistes'
    return out


def media_for(path, size, mtime):
    """Champs média d'un fichier vidéo : tags du nom + probe en cache.
    Ne bloque jamais longtemps : le parse binaire ne lit que des en-têtes."""
    tags = parse_media_tags(os.path.basename(path))
    if not mtime:
        return tags
    key = (path, mtime)
    cached = _PROBE_CACHE.get(key, _PROBE_CACHE_KEY)
    if cached is _PROBE_CACHE_KEY:
        cached = None
        try:
            row = db.media_probe_get(path)
            if row and row.get('size') == size and row.get('mtime') == mtime:
                cached = json.loads(row['probe']) if row.get('probe') else {}
                if cached.get('v') != _PROBE_VERSION:
                    cached = None
        except Exception:
            cached = None
        if cached is None:
            try:
                cached = _merge(mediaduration.probe_tracks(path), path)
            except Exception:
                cached = {}
            try:
                db.media_probe_set(path, json.dumps(dict(cached, v=_PROBE_VERSION), ensure_ascii=False), size, mtime)
            except Exception:
                pass
        _PROBE_CACHE[key] = cached
    out = dict(tags)
    for k, v in cached.items():
        if k != 'v' and v:
            out[k] = v
    return out
