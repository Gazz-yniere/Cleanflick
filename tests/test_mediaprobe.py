"""Sonde média : parse binaire MKV/MP4, tags du nom de fichier, cache par fichier."""
from src import db, mediaduration, mediaprobe


def _vint(n):
    """Vint de taille EBML (1 octet pour < 128)."""
    return bytes([0x80 | n])


def _elem(raw_id, data):
    return raw_id + _vint(len(data)) + data


def _box(typ, content):
    return (len(content) + 8).to_bytes(4, 'big') + typ + content


def _lang2(code):
    """Code langue ISO-639 sur 3 caractères de 5 bits, packés sur 2 octets."""
    vals = [(ord(c) - 0x60) for c in code]
    packed = (vals[0] << 10) | (vals[1] << 5) | vals[2]
    return packed.to_bytes(2, 'big')


def _mkv_buffer():
    video = (_elem(b'\x83', b'\x01') + _elem(b'\x86', b'V_MPEG4/ISO/AVC')
             + _elem(b'\x42\x82', b'fre') + _elem(b'\xb0', (1920).to_bytes(2, 'big'))
             + _elem(b'\xba', (1080).to_bytes(2, 'big')))
    audio = (_elem(b'\x83', b'\x02') + _elem(b'\x86', b'A_AAC')
             + _elem(b'\x42\x82', b'eng') + _elem(b'\x9f', b'\x02'))
    subs = _elem(b'\x83', b'\x03') + _elem(b'\x86', b'S_TEXT/UTF8') + _elem(b'\x42\x82', b'fre')
    tracks = _elem(b'\xae', video) + _elem(b'\xae', audio) + _elem(b'\xae', subs)
    segment = _elem(b'\x18\x53\x80\x67', _elem(b'\x16\x54\xae\x6b', tracks))
    return _elem(b'\x1a\x45\xdf\xa3', b'') + segment


def _mp4_buffer():
    def hdlr(kind):
        return _box(b'hdlr', b'\x00' * 8 + kind + b'\x00' * 12)

    def mdhd(lang):
        body = bytearray(24)
        body[20:22] = _lang2(lang)
        return _box(b'mdhd', bytes(body))

    # stsd est un FullBox : version/flags puis entry_count puis les entries.
    def stsd(fourcc, entry):
        return _box(b'stsd', b'\x00' * 4 + (1).to_bytes(4, 'big') + bytes(entry))

    def stsd_video(fourcc, w, h):
        entry = bytearray(28)
        entry[4:8] = fourcc
        entry[24:26] = w.to_bytes(2, 'big')
        entry[26:28] = h.to_bytes(2, 'big')
        return stsd(fourcc, entry)

    def stsd_audio(fourcc, ch):
        entry = bytearray(38)
        entry[4:8] = fourcc
        entry[26:28] = ch.to_bytes(2, 'big')
        return stsd(fourcc, entry)

    def stsd_sub(fourcc):
        entry = bytearray(8)
        entry[4:8] = fourcc
        return stsd(fourcc, entry)

    def trak(kind, fourcc, lang, w=0, h=0, ch=None):
        if kind == b'vide':
            st = stsd_video(fourcc, w, h)
        elif kind == b'soun':
            st = stsd_audio(fourcc, ch)
        else:
            st = stsd_sub(fourcc)
        minf = _box(b'minf', _box(b'stbl', st))
        return _box(b'trak', _box(b'mdia', hdlr(kind) + mdhd(lang) + minf))

    moov = (_box(b'moov',
                 trak(b'vide', b'avc1', 'fre', 1920, 1080)
                 + trak(b'soun', b'mp4a', 'eng', ch=6)
                 + trak(b'subt', b'tx3g', 'fre')))
    return _box(b'ftyp', b'isom') + moov


def test_mkv_probe_tracks():
    probe = mediaduration._mkv_probe(_mkv_buffer())
    assert probe['video'] == {'width': 1920, 'height': 1080, 'codec': 'H264'}
    assert probe['audio'] == [{'codec': 'AAC', 'lang': 'eng', 'channels': 2}]
    assert probe['subs'] == [{'codec': 'SRT', 'lang': 'fre'}]


def test_mp4_probe_tracks():
    probe = mediaduration._mp4_probe(_mp4_buffer())
    assert probe['video'] == {'width': 1920, 'height': 1080, 'codec': 'H264'}
    assert probe['audio'] == [{'codec': 'AAC', 'lang': 'eng', 'channels': 6}]
    assert probe['subs'] == [{'codec': 'tx3g', 'lang': 'fre'}]


def test_merge_display_fields():
    probe = mediaduration._mkv_probe(_mkv_buffer())
    out = mediaprobe._merge(probe, 'x.mkv')
    assert out['res'] == '1080p'
    assert out['vcodec'] == 'H264'
    assert out['audio'] == 'AAC EN 2.0'
    assert out['subs'] == 'FR'


def test_parse_media_tags():
    tags = mediaprobe.parse_media_tags('Show S01E02 1080p WEB-DL x265 10bit AAC 5.1.mkv')
    assert tags['res'] == '1080p'
    assert tags['source'] == 'WEB-DL'
    assert tags['vcodec'] == 'HEVC'
    assert tags['depth'] == '10bit'
    assert tags['acodec'] == 'AAC'
    assert tags['channels'] == '5.1'


def test_media_for_cache_per_file(tmp_path, monkeypatch):
    monkeypatch.setattr(db, 'DB_PATH', str(tmp_path / 'probe.db'))
    db.init_db()
    path = tmp_path / 'ep.mkv'
    path.write_bytes(_mkv_buffer())
    size = path.stat().st_size
    mtime = int(path.stat().st_mtime)
    media = mediaprobe.media_for(str(path), size, mtime)
    assert media['res'] == '1080p'
    assert media['audio'] == 'AAC EN 2.0'
    row = db.media_probe_get(str(path))
    assert row and row['size'] == size and row['mtime'] == mtime
    # Second appel : cache mémoire, même résultat.
    assert mediaprobe.media_for(str(path), size, mtime)['res'] == '1080p'
