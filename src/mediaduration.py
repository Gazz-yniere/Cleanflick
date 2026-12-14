"""Lecture de la durée d'un fichier vidéo en Python pur (sans ffprobe).

Compatible conteneur Docker (aucune dépendance externe). Ne lit que
l'en-tête du fichier, jamais l'intégralité en mémoire.
Supporte : MP4/M4V (box moov/mvhd), MKV/WebM (EBML Segment/Info/Duration),
AVI (RIFF hdrl/avih).
"""
import os
import struct


def _u32(b, off):
    return int.from_bytes(b[off:off + 4], 'big')


def _le32(b, off):
    return int.from_bytes(b[off:off + 4], 'little')


def _read_tail(f, fsize, head_size=1 << 20, tail_size=1 << 20):
    head = f.read(min(fsize, head_size))
    tail = b''
    if fsize > head_size:
        f.seek(fsize - tail_size)
        tail = f.read(tail_size)
    return head, tail


def _read_tail_at(path, fsize, tail_size):
    """Relecture des derniers octets d'un fichier (moov/durée en fin)."""
    tail_size = min(tail_size, fsize)
    with open(path, 'rb') as f:
        f.seek(fsize - tail_size)
        return f.read(tail_size)


def _box_header(buf, i, limit):
    """(taille, taille_en_tetes) du box ISO à l'offset i ; None si tronqué.
    size==1 → boîte 64 bits larges, size==0 → box jusqu'à la fin du buffer."""
    if i + 8 > limit:
        return None
    size = _u32(buf, i)
    if size == 1:
        if i + 16 > limit:
            return None
        return int.from_bytes(buf[i + 8:i + 16], 'big'), 16
    if size == 0:
        return limit - i, 8
    return size, 8


# ── MP4 / M4V ───────────────────────────────────────────────────────────────
def _mp4_from_buffer(buf):
    n = len(buf)
    i = 0
    while i + 8 <= n:
        box = _box_header(buf, i, n)
        if box is None:
            return None
        size, hdr = box
        if buf[i + 4:i + 8] == b'moov':
            return _parse_moov(buf, i + hdr, min(i + size, n))
        i += size
    return None


def _parse_moov(buf, start, end):
    i = start
    while i + 8 <= end:
        box = _box_header(buf, i, end)
        if box is None:
            return None
        size, hdr = box
        if buf[i + 4:i + 8] == b'mvhd':
            return _parse_mvhd(buf, i + hdr, min(i + size, end))
        i += size
    return None


def _parse_mvhd(buf, start, end):
    if start >= end:
        return None
    version = buf[start]
    if version == 1:
        ts = _u32(buf, start + 20)
        dur = int.from_bytes(buf[start + 24:start + 32], 'big')
    else:
        ts = _u32(buf, start + 12)
        dur = _u32(buf, start + 16)
    if ts and dur:
        return dur / ts
    return None


def _mp4_backward(path, fsize, window=8 << 20):
    """Remonte les boxes depuis la fin du fichier (moov en fin, mp4 streaming)."""
    with open(path, 'rb') as f:
        pos = fsize - 8
        while pos >= 0 and fsize - pos <= window:
            f.seek(pos)
            hdr = f.read(8)
            if len(hdr) < 8:
                break
            size = int.from_bytes(hdr[0:4], 'big')
            typ = hdr[4:8]
            if 8 <= size <= fsize - pos:
                if typ == b'moov':
                    f.seek(pos)
                    moov = f.read(size)
                    d = _parse_moov(moov, 8, size)
                    if d is not None:
                        return d
                pos -= size
            else:
                pos -= 8
    return None


def _read_mp4(path, fsize):
    with open(path, 'rb') as f:
        head = f.read(min(fsize, 1 << 20))
    d = _mp4_from_buffer(head)
    if d is not None:
        return d
    # moov probablement en fin de fichier (mp4 optimisé streaming).
    tail = _read_tail_at(path, fsize, 8 << 20)
    tail_size = len(tail)
    idx = 0
    while True:
        i = tail.find(b'moov', idx)
        if i < 0:
            break
        if i >= 4:
            size = int.from_bytes(tail[i - 4:i], 'big')
            if 8 <= size <= tail_size and i - 4 + size <= len(tail):
                d = _parse_moov(tail, i + 4, i - 4 + size)
                if d is not None:
                    return d
        idx = i + 1
    return _mp4_backward(path, fsize)


# ── MKV / WebM (EBML) ───────────────────────────────────────────────────────
def _ebml_read_vint(b, off):
    lead = b[off]
    mask = 0x80
    length = 1
    while mask and not (lead & mask):
        mask >>= 1
        length += 1
    value = lead & (mask - 1)
    for k in range(1, length):
        value = (value << 8) | b[off + k]
    return value, length


# Un ID EBML est un Vint : le décodage retire le bit de marque et les bits
# de longueur qui précèdent, d'où ces valeurs attendues (masquées) et non
# l'ID brut (ex. 0x4489 se compare à 0x489, 0x18538067 à 0x8538067).
_EID_SEGMENT = 0x08538067
_EID_INFO    = 0x0549A966
_EID_TCS     = 0x000AD7B1
_EID_DUR     = 0x00000489
_EID_CLUSTER = 0x00F43B675
_EID_TC      = 0x00000067


def _mkv_from_buffer(buf):
    n = len(buf)
    # Recherche de l'élément Segment
    i = 0
    while i < n:
        try:
            eid, elen = _ebml_read_vint(buf, i)
            size, slen = _ebml_read_vint(buf, i + elen)
        except Exception:
            return (None, 1000000)
        hdrlen = elen + slen
        if eid == _EID_SEGMENT:
            return _parse_segment(buf, i + hdrlen, min(n, i + hdrlen + size) if size < (1 << 50) else n)
        if size >= (1 << 50):
            return (None, 1000000)
        i += hdrlen + size
    return (None, 1000000)


def _parse_segment(buf, start, end):
    timecode_scale = 1000000
    duration = None
    i = start
    while i < end:
        try:
            eid, elen = _ebml_read_vint(buf, i)
            size, slen = _ebml_read_vint(buf, i + elen)
        except Exception:
            break
        hdrlen = elen + slen
        data_start = i + hdrlen
        data_end = data_start + size
        if data_end > len(buf):
            break
        if eid == _EID_INFO:
            j = data_start
            while j < data_end:
                try:
                    feid, fel = _ebml_read_vint(buf, j)
                    fsize, fsl = _ebml_read_vint(buf, j + fel)
                except Exception:
                    break
                fhdr = fel + fsl
                fdata = j + fhdr
                if feid == _EID_TCS:  # TimecodeScale
                    v = int.from_bytes(buf[fdata:fdata + fsize], 'big')
                    if v:
                        timecode_scale = v
                elif feid == _EID_DUR:  # Duration (float secondes, souvent 8 octets)
                    if fsize == 8:
                        duration = struct.unpack('>d', buf[fdata:fdata + fsize])[0]
                    elif fsize == 4:
                        duration = struct.unpack('>f', buf[fdata:fdata + fsize])[0]
                    else:
                        duration = int.from_bytes(buf[fdata:fdata + fsize], 'big')
                if fdata + fsize <= j:
                    break  # taille mal lue : on évite une boucle infinie
                j = fdata + fsize
            return (duration, timecode_scale)
        if size == 0:
            break
        i = data_end
    return (None, timecode_scale)


def _mkv_last_cluster_timecode(tail):
    """Timecode (unités TimecodeScale) du dernier cluster, pour les MKV sans Duration."""
    last = -1
    idx = 0
    while True:
        i = tail.find(b'\x1f\x43\xb6\x75', idx)  # Cluster
        if i < 0:
            break
        last = i
        idx = i + 1
    if last < 0:
        return None
    n = len(tail)
    i = last + 4
    # sauter le vint de taille du cluster
    try:
        _, slen = _ebml_read_vint(tail, i)
        i += slen
    except Exception:
        return None
    while i + 2 <= n:
        try:
            eid, elen = _ebml_read_vint(tail, i)
            size, szlen = _ebml_read_vint(tail, i + elen)
        except Exception:
            break
        hdrlen = elen + szlen
        if eid == _EID_TC and 0 < size <= 8:  # Timecode
            return int.from_bytes(tail[i + hdrlen:i + hdrlen + size], 'big')
        i += hdrlen + size
    return None


def _read_mkv(path, fsize):
    with open(path, 'rb') as f:
        head, _ = _read_tail(f, fsize)
    duration, tc_scale = _mkv_from_buffer(head)
    if duration:
        return duration * tc_scale / 1e9
    # Repli : dernier cluster (la durée n'est pas stockée dans l'en-tête).
    tail = _read_tail_at(path, fsize, 4 << 20)
    tc = _mkv_last_cluster_timecode(tail)
    if tc:
        return tc * tc_scale / 1e9
    return None


# ── AVI (RIFF) ───────────────────────────────────────────────────────────────
def _parse_avih(buf, off):
    micro = _le32(buf, off)
    total = _le32(buf, off + 16)
    if micro and total:
        return total * micro / 1e6
    return None


def _avi_from_buffer(buf):
    n = len(buf)
    if n < 12 or buf[0:4] != b'RIFF' or buf[8:12] != b'AVI ':
        return None
    i = 12
    while i + 8 <= n:
        fourcc = buf[i:i + 4]
        size = _le32(buf, i + 4)
        data = i + 8
        if fourcc == b'LIST':
            if size == 0 or size >= (1 << 30):
                break
            lst = buf[data:data + 4] if data + 4 <= n else b''
            if lst == b'hdrl':
                j = data + 4
                hend = min(n, data + 4 + size)
                while j + 8 <= hend:
                    cfourcc = buf[j:j + 4]
                    csize = _le32(buf, j + 4)
                    if cfourcc == b'avih':
                        return _parse_avih(buf, j + 8)
                    j += 8 + csize + (csize & 1)
                return None
            i = data + 4 + size + (size & 1)
            continue
        if fourcc == b'movi' or size == 0 or size >= (1 << 30):
            break
        i = data + size + (size & 1)
    return None


def _read_avi(path, fsize):
    with open(path, 'rb') as f:
        head, _ = _read_tail(f, fsize, tail_size=1 << 16)
    return _avi_from_buffer(head)


# ── API publique ─────────────────────────────────────────────────────────────
def get_duration_seconds(path):
    """Renvoie la durée en secondes (float) ou None si non lisible."""
    try:
        fsize = os.path.getsize(path)
        if fsize <= 0:
            return None
        ext = os.path.splitext(path)[1].lower()
        if ext in ('.mp4', '.m4v', '.mov', '.ts'):
            return _read_mp4(path, fsize)
        if ext in ('.mkv', '.webm'):
            return _read_mkv(path, fsize)
        if ext in ('.avi',):
            return _read_avi(path, fsize)
    except Exception:
        return None
    return None


def get_duration_minutes(path):
    s = get_duration_seconds(path)
    if not s or s <= 0:
        return None
    minutes = int(round(s / 60.0))
    # Borne de sécurité : au-delà de 10 h, considérer le parse comme invalide.
    if minutes <= 0 or minutes > 600:
        return None
    return minutes


# ── Probe des pistes (résolution, codecs, langues) ───────────────────────────
# Même principe que la durée : Python pur, en-têtes seulement. Renvoie
# {'video': {'width','height','codec'}, 'audio': [{'codec','lang','channels'}],
#  'subs': [{'codec','lang'}]} ou None si le conteneur n'est pas sondable.

# IDs EBML décodés (bit de marque retiré, cf. _EID_SEGMENT).
_EID_TRACKS  = 0x654AE6B   # Tracks        (brut 16 54 AE 6B)
_EID_TRACK   = 0x2E        # TrackEntry    (brut AE)
_EID_TTYPE   = 0x03        # TrackType     (brut 83)
_EID_CODEC   = 0x06        # CodecID       (brut 86)
_EID_LANG    = 0x282       # Language      (brut 42 82)
_EID_PWIDTH  = 0x30        # PixelWidth    (brut B0)
_EID_PHEIGHT = 0x3A        # PixelHeight   (brut BA)
_EID_CHANS   = 0x1F        # Channels      (brut 9F)

_MKV_CODEC = {
    'V_MPEG4/ISO/AVC': 'H264', 'V_MPEGH/ISO/HEVC': 'HEVC', 'V_MPEG4/ISO/ASP': 'MPEG4',
    'V_VP8': 'VP8', 'V_VP9': 'VP9', 'V_AV1': 'AV1', 'V_MS/VWFC/WMV': 'WMV',
    'A_AAC': 'AAC', 'A_DTS': 'DTS', 'A_DTS/ES': 'DTS', 'A_FLAC': 'FLAC',
    'A_OPUS': 'OPUS', 'A_VORBIS': 'VORBIS', 'A_MP3/MPEG': 'MP3', 'A_AC3': 'AC3',
    'A_EAC3': 'EAC3', 'A_TRUEHD': 'TRUEHD', 'A_DTS/HDX': 'DTS-HD',
    'S_TEXT/UTF8': 'SRT', 'S_TEXT/ASS': 'ASS', 'S_HDMV/PGS': 'PGS', 'S_SRT': 'SRT',
}


def _ebml_elem(buf, i, end):
    """(eid, data_start, data_end) de l'élément EBML à l'offset i, ou None."""
    try:
        eid, elen = _ebml_read_vint(buf, i)
        size, slen = _ebml_read_vint(buf, i + elen)
    except Exception:
        return None
    ds = i + elen + slen
    # Taille inconnue (Segment streaming) ou réelle mais supérieure au buffer
    # lu (tête de fichier) : on borne à la fin du buffer plutôt que de
    # renoncer, sinon un MKV courant ne se parcourt jamais.
    size = end - ds if size >= (1 << 50) else min(size, end - ds)
    return eid, ds, ds + size


def _ebml_str(buf, ds, de):
    return buf[ds:de].decode('utf-8', 'replace').strip('\x00 ').strip()


def _mkv_parse_track(buf, ds, de):
    t = {'type': None, 'codec': None, 'lang': None, 'w': 0, 'h': 0, 'ch': 0}
    i = ds
    while i < de:
        el = _ebml_elem(buf, i, de)
        if el is None:
            break
        eid, es, ee = el
        if eid == _EID_TTYPE and ee - es <= 4:
            t['type'] = int.from_bytes(buf[es:ee], 'big')
        elif eid == _EID_CODEC:
            t['codec'] = _ebml_str(buf, es, ee)
        elif eid == _EID_LANG and ee - es >= 3:
            t['lang'] = _ebml_str(buf, es, es + 3).lower()
        elif eid == _EID_PWIDTH and ee - es <= 4:
            t['w'] = int.from_bytes(buf[es:ee], 'big')
        elif eid == _EID_PHEIGHT and ee - es <= 4:
            t['h'] = int.from_bytes(buf[es:ee], 'big')
        elif eid == _EID_CHANS and ee - es <= 4:
            t['ch'] = int.from_bytes(buf[es:ee], 'big')
        i = ee
    return t


def _mkv_scan_fields(buf, ds, de):
    """Repli brute : signatures brutes (PixelWidth/PixelHeight/Channels/
    Language) dans le contenu d'un TrackEntry, pour les encodeurs dont le
    parcours vint se désynchronise. Rend (champ, valeur) plausibles."""
    seg = buf[ds:de]
    n = len(seg)
    for i in range(n):
        b = seg[i]
        if b not in (0xB0, 0xBA, 0x9F, 0x22):
            continue
        lead = seg[i + 1] if i + 1 < n else 0
        if not (lead & 0x80):
            continue
        size = lead & 0x7F
        if not (1 <= size <= 4) or i + 2 + size > n:
            continue
        val = seg[i + 2:i + 2 + size]
        if b == 0xB0 and size == 2:
            w = int.from_bytes(val, 'big')
            if 16 <= w <= 8192:
                yield ('w', w)
        elif b == 0xBA and size == 2:
            h = int.from_bytes(val, 'big')
            if 16 <= h <= 8192:
                yield ('h', h)
        elif b == 0x9F and size == 1 and val[0] in (1, 2, 3, 4, 6, 8):
            yield ('ch', val[0])
        elif b == 0x22 and size in (3, 4) and all(97 <= c <= 122 for c in val):
            yield ('lang', val[:3].decode())


def _mkv_probe(buf):
    """Parcourt Segment → Tracks → TrackEntry d'un buffer MKV/EBML."""
    n = len(buf)
    tracks = None
    i = 0
    while i < n:
        el = _ebml_elem(buf, i, n)
        if el is None:
            return None
        eid, ds, de = el
        if eid == _EID_SEGMENT:
            j = ds
            while j < de:
                sub = _ebml_elem(buf, j, de)
                if sub is None:
                    break
                seid, sds, sde = sub
                if seid == _EID_TRACKS:
                    tracks = (sds, sde)
                    break
                j = sde
            break
        i = de
    if tracks is None:
        return None
    video, audio, subs = None, [], []
    j = tracks[0]
    while j < tracks[1]:
        el = _ebml_elem(buf, j, tracks[1])
        if el is None:
            break
        eid, ds, de = el
        if eid == _EID_TRACK:
            t = _mkv_parse_track(buf, ds, de)
            for field, value in _mkv_scan_fields(buf, ds, de):
                if not t.get(field):
                    t[field] = value
            codec = _MKV_CODEC.get(t['codec'] or '', (t['codec'] or '').upper() or None)
            # TrackType : 1 = vidéo, 2 = audio, 3 = sous-titres.
            if t['type'] == 1 or (t['type'] is None and t['w']):
                video = {'width': t['w'], 'height': t['h'], 'codec': codec}
            elif t['type'] == 2 or (t['type'] is None and t['ch']):
                audio.append({'codec': codec, 'lang': t['lang'], 'channels': t['ch']})
            elif t['type'] == 3 or (t['type'] is None and codec in ('SRT', 'ASS', 'PGS')):
                subs.append({'codec': codec, 'lang': t['lang']})
        j = de
    if not (video or audio or subs):
        return None
    return {'video': video, 'audio': audio, 'subs': subs}


def _read_mkv_probe(path, fsize):
    with open(path, 'rb') as f:
        head = f.read(min(fsize, 1 << 20))  # Tracks tient dans les en-têtes
    return _mkv_probe(head)


# ── MP4 : parcours moov → trak → tkhd/mdia ───────────────────────────────────
_MP4_VCODEC = {'avc1': 'H264', 'avc3': 'H264', 'hvc1': 'HEVC', 'hev1': 'HEVC',
               'mp4v': 'MPEG4', 'av01': 'AV1', 'vp09': 'VP9', 'vp08': 'VP8'}
_MP4_ACODEC = {'mp4a': 'AAC', 'ac-3': 'AC3', 'ec-3': 'EAC3', 'Opus': 'OPUS',
               'fLaC': 'FLAC', 'alac': 'ALAC', 'mp3 ': 'MP3', '.mp3': 'MP3'}
_MP4_CHANNELS = (1, 2, 3, 4, 6, 8)


def _box_iter(buf, start, end):
    i = start
    while i + 8 <= end:
        box = _box_header(buf, i, end)
        if box is None:
            return
        size, hdr = box
        if size < 8:
            return
        yield buf[i + 4:i + 8], i + hdr, min(i + size, end)
        i += size


def _mp4_lang(buf, ds, de):
    if de - ds < 2:
        return None
    version = buf[ds]
    off = ds + (32 if version == 1 else 20)
    if off + 2 > de:
        return None
    # Langue ISO-639 sur 15 bits répartis sur 2 octets (3 caractères de 5 bits).
    c1 = (buf[off] & 0x7C) >> 2
    c2 = ((buf[off] & 0x03) << 3) | ((buf[off + 1] & 0xE0) >> 5)
    c3 = buf[off + 1] & 0x1F
    return ''.join(chr(0x60 + c) for c in (c1, c2, c3)).lower()


def _mp4_probe(buf):
    """Parcourt moov → trak de un buffer ISO-BMFF ; classé par handler hdlr."""
    tracks = []
    for mtype, mds, mde in _box_iter(buf, 0, len(buf)):
        if mtype != b'moov':
            continue
        for ttype, tds, tde in _box_iter(buf, mds, mde):
            if ttype != b'trak':
                continue
            t = {'handler': None, 'lang': None, 'fourcc': None, 'channels': 0, 'w': 0, 'h': 0}
            for ktype, kds, kde in _box_iter(buf, tds, tde):
                if ktype == b'mdia':
                    for mtype2, mds2, mde2 in _box_iter(buf, kds, kde):
                        if mtype2 == b'hdlr' and mde2 - mds2 >= 12:
                            t['handler'] = buf[mds2 + 8:mds2 + 12]
                        elif mtype2 == b'mdhd':
                            t['lang'] = _mp4_lang(buf, mds2, mde2)
                        elif mtype2 == b'minf':
                            for itype, ids, ide in _box_iter(buf, mds2, mde2):
                                if itype != b'stbl':
                                    continue
                                for stype, sds, sde in _box_iter(buf, ids, ide):
                                    if stype != b'stsd' or sde - sds < 12:
                                        continue
                                    # stsd est un FullBox : version/flags puis
                                    # entry_count, puis les sample entries.
                                    count = _u32(buf, sds + 4)
                                    es = sds + 8
                                    for _ in range(max(0, min(count, 4))):
                                        box = _box_header(buf, es, sde)
                                        if box is None:
                                            break
                                        esize, _hdr = box
                                        t['fourcc'] = buf[es + 4:es + 8]
                                        # Sample entry : reserved(6)+dref(2) puis les
                                        # champs propres ; vidéo : width/height 16 bits
                                        # à +24/+26 ; audio : channels 16 bits à +26.
                                        if t['handler'] == b'vide' and es + 28 <= sde:
                                            t['w'] = int.from_bytes(buf[es + 24:es + 26], 'big')
                                            t['h'] = int.from_bytes(buf[es + 26:es + 28], 'big')
                                        elif t['handler'] == b'soun' and es + 28 <= sde:
                                            # Channels standard à +26 ; certains
                                            # encodeurs omettent un champ et le
                                            # placent à +24 : valeur plausible d'abord.
                                            c26 = int.from_bytes(buf[es + 26:es + 28], 'big')
                                            c24 = int.from_bytes(buf[es + 24:es + 26], 'big')
                                            t['channels'] = c26 if c26 in _MP4_CHANNELS else (
                                                c24 if c24 in _MP4_CHANNELS else 0)
                                        es += max(8, esize)
            tracks.append(t)
    video, audio, subs = None, [], []
    for t in tracks:
        fourcc = (t['fourcc'] or b'').decode('ascii', 'replace')
        if t['handler'] == b'vide':
            video = {'width': t['w'], 'height': t['h'],
                     'codec': _MP4_VCODEC.get(fourcc)}
        elif t['handler'] == b'soun':
            audio.append({'codec': _MP4_ACODEC.get(fourcc),
                          'lang': t['lang'], 'channels': t['channels']})
        elif t['handler'] == b'subt':
            subs.append({'codec': fourcc, 'lang': t['lang']})
    if not (video or audio or subs):
        return None
    return {'video': video, 'audio': audio, 'subs': subs}


def probe_tracks(path):
    """Pistes média d'un fichier vidéo (en-têtes uniquement) ou None."""
    try:
        fsize = os.path.getsize(path)
        if fsize <= 0:
            return None
        ext = os.path.splitext(path)[1].lower()
        if ext in ('.mkv', '.webm'):
            return _read_mkv_probe(path, fsize)
        if ext in ('.mp4', '.m4v', '.mov'):
            with open(path, 'rb') as f:
                head = f.read(min(fsize, 1 << 20))
            res = _mp4_probe(head)
            if res is None:
                # moov en fin de fichier (mp4 streaming) : localiser le box moov
                # dans la queue avant de parser (le buffer ne commence pas sur un box).
                tail = _read_tail_at(path, fsize, 2 << 20)
                idx = tail.find(b'moov')
                while idx >= 4:
                    size = _u32(tail, idx - 4)
                    if 8 <= size <= len(tail) - (idx - 4):
                        res = _mp4_probe(tail[idx - 4: idx - 4 + size])
                        break
                    idx = tail.find(b'moov', idx + 1)
            return res
    except Exception:
        return None
    return None
