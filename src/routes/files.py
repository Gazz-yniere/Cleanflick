"""Routes de gestion de fichiers : déplacement, renommage, restauration, historique."""
import os
import re
import time
import uuid
import logging
from pathlib import Path

from flask import Blueprint, jsonify, request

from .. import state
from .. import db
from .. import library
from .. import naming
from ..auth import login_required
from ..history import (load_history_entry, load_history_page,
                       load_reverted_history_ids, path_existence_statuses,
                       save_history, append_history)
from ..utils import (_move_path, _run_file_op, _ensure_dir, _series_folder_name,
                     _safe_path_component, _refresh_scan_snapshot, _migrate_file_cache)

logger = logging.getLogger(__name__)
bp = Blueprint('files', __name__)


def _history_entry(op, from_path, from_name, to_path, to_name, **extra):
    return {'id': str(uuid.uuid4()), 'op': op,
            'date': time.strftime('%Y-%m-%d %H:%M:%S'),
            'from_path': from_path, 'from_name': from_name,
            'to_path': to_path, 'to_name': to_name, **extra}


@bp.route('/api/rename', methods=['POST'])
@login_required
def api_rename():
    d = request.json
    old_path = Path(d.get('path'))
    new_name = d.get('new_name')
    try:
        new_path = old_path.parent / new_name
        _move_path(str(old_path), str(new_path))
        # Les sous-titres du fichier suivent le renommage (même stem) : ils
        # restent groupés sur l'entrée parent (extra.subs) pour que le revert
        # du film les ramène d'un coup, au lieu d'une ligne par sous-titre.
        subs = [{'from_path': old_sub, 'from_name': os.path.basename(old_sub),
                 'to_path': new_sub, 'to_name': os.path.basename(new_sub)}
                for old_sub, new_sub in library.rename_subtitles_for_video(
                    str(new_path), new_name, old_name=old_path.name)]
        append_history(_history_entry('rename', str(old_path), old_path.name,
                                      str(new_path), new_name, subs=subs))
        _refresh_scan_snapshot()
        _migrate_file_cache(str(old_path), str(new_path))
        return jsonify({"success": True, "new_path": str(new_path), "new_name": new_name})
    except Exception as e:
        return jsonify({"success": False, "message": str(e)}), 400


@bp.route('/api/move', methods=['POST'])
@login_required
def api_move():
    d = request.get_json(silent=True) or {}
    if not isinstance(d, dict):
        return jsonify({"success": False, "message": "Requête de déplacement invalide"}), 400
    path = d.get('path')
    if not isinstance(path, str) or not path.strip():
        return jsonify({"success": False, "message": "Chemin source manquant"}), 400
    old_path = Path(path)
    try:
        source_is_file = old_path.is_file()
    except (OSError, ValueError):
        source_is_file = False
    if not source_is_file:
        return jsonify({"success": False, "message": "Fichier source introuvable"}), 400

    media_type = d.get('media_type') or d.get('type')
    if not media_type:
        source_path = os.path.normcase(os.path.abspath(str(old_path)))
        media_type = next(
            (file.media_type for file in state.scanned_files
             if os.path.normcase(os.path.abspath(file.path)) == source_path),
            None,
        )
    if not isinstance(media_type, str) or media_type not in {'movie', 'tv'}:
        return jsonify({"success": False, "message": "Type de média absent ou invalide"}), 400

    requested_name = d.get('new_name')
    new_name = old_path.name if requested_name is None else requested_name
    if (not isinstance(new_name, str) or not new_name or new_name in {'.', '..'}
            or new_name != new_name.rstrip(' .')
            or re.search(r'[<>:"/\\|?*\x00-\x1f]', new_name)
            or new_name.split('.')[0].upper() in {
                'CON', 'PRN', 'AUX', 'NUL',
                *(f'COM{i}' for i in range(1, 10)),
                *(f'LPT{i}' for i in range(1, 10)),
            }):
        return jsonify({"success": False, "message": "Nom de fichier destination invalide"}), 400

    output_root = (state.config.get('_tv_output_path') or state.config.get('tv_output_path')
                   if media_type == 'tv'
                   else state.config.get('_movie_output_path') or state.config.get('movie_output_path'))
    if not isinstance(output_root, str) or not output_root.strip():
        return jsonify({"success": False, "message": "Dossier de destination non configuré"}), 400
    job_id = str(uuid.uuid4())

    if media_type == 'tv':
        series_name = d.get('series_name')
        folder_source = ''
        # Priorité au format série : nom du dossier rendu depuis
        # `series_folder_format` avec les métas de l'aperçu du front,
        # complétées par le cache série (title/year/traductions).
        series_meta = d.get('series') if isinstance(d.get('series'), dict) else {}
        tvdb_id = str(series_meta.get('tvdbid') or '').strip()
        details = {k: v for k, v in series_meta.items() if v not in (None, '')}
        if tvdb_id:
            try:
                cached = (db.series_meta_get(tvdb_id.lower()) or {}).get('data') or {}
            except Exception:
                cached = {}
            for key in ('title', 'year', 'original_title', 'imdbid', 'imdb', 'tmdbid', 'tmdb'):
                details.setdefault(key, cached.get(key) or '')
            if not details.get('translations'):
                details['translations'] = cached.get('translations') or {}
        if tvdb_id:
            folder_source = naming.series_folder(details)
        if not folder_source:
            folder_source = series_name.strip() if isinstance(series_name, str) else ''
        if not folder_source:
            folder_source = _series_folder_name(new_name)
        try:
            folder_name = _safe_path_component(folder_source)
        except ValueError as e:
            return jsonify({"success": False, "message": str(e)}), 400
        target_dir = Path(output_root) / folder_name
    else:
        target_dir = Path(output_root)

    new_path = target_dir / new_name
    if os.path.normcase(os.path.abspath(str(old_path))) == os.path.normcase(os.path.abspath(str(new_path))):
        return jsonify({"success": False, "message": "La source est déjà dans le dossier destination"}), 409
    if os.path.lexists(new_path):
        return jsonify({"success": False, "message": "Un fichier du même nom existe déjà dans la destination"}), 409

    try:
        _ensure_dir(str(target_dir))
    except Exception as e:
        return jsonify({"success": False, "message": f"Impossible de créer le dossier destination: {e}"}), 400

    try:
        file_size = _run_file_op(job_id, str(old_path), str(new_path), {
            'id': job_id, 'op': 'move',
            'date': time.strftime('%Y-%m-%d %H:%M:%S'),
            'from_path': str(old_path), 'from_name': old_path.name,
            'to_path': str(new_path), 'to_name': new_name,
        })
    except (OSError, RuntimeError) as e:
        return jsonify({"success": False, "message": f"Impossible de démarrer le déplacement: {e}"}), 400
    return jsonify({"success": True, "job_id": job_id, "file_size": file_size, "new_path": str(new_path), "new_name": new_name})


@bp.route('/api/move-progress/<job_id>')
@login_required
def api_move_progress(job_id):
    prog = state.move_progress.get(job_id)
    if prog is None:
        return jsonify({'finished': True, 'percent': 0, 'copied': 0, 'file_size': 0,
                        'speed': 0, 'eta': 0, 'elapsed': 0,
                        'error': "Opération de déplacement inconnue",
                        'verified': False, 'source_exists': None, 'target_exists': None}), 404
    # Worker bloqué (partage réseau mort, thread tué par un redémarrage) : la
    # progression gèle sans jamais finir — on signale l'arrêt au front au lieu
    # de laisser le pourcentage figé à jamais.
    updated = prog.get('updated') or 0
    if not prog.get('finished') and updated and time.time() - updated > 30:
        stall_s = int(time.time() - updated)
        resp = {k: prog.get(k) for k in ('percent', 'copied', 'file_size', 'speed', 'eta', 'elapsed', 'phase')}
        resp.update({'finished': True, 'verified': False,
                     'error': f"Déplacement bloqué : aucune activité depuis {stall_s}s "
                              "(partage réseau inaccessible ou serveur redémarré en pleine copie)"})
        return jsonify(resp)
    resp = {k: prog.get(k) for k in ('finished', 'percent', 'copied', 'file_size', 'speed', 'eta', 'elapsed', 'error', 'phase', 'new_path', 'new_name', 'verified', 'source_exists', 'target_exists')}
    return jsonify(resp)


def _resolve_current_path(entry, history):
    """Position actuelle du fichier sur le disque, chaîne résolue.

    Part de `to_path` de l'entrée et suit les transitions from_path → to_path
    des entrées postérieures (un second rename ou move a pu déplacer le
    fichier depuis) : tant que la destination d'une entrée suivante existe,
    on suit sa chaîne. Boucle protégée par un jeu d'ids vus.
    """
    current = entry.get('to_path') or ''
    # Pas de retour anticipé sur to_path absent : c'est justement le cas où le
    # fichier a été déplacé depuis — la chaîne se suit quand même depuis la
    # dernière position connue (une entrée postérieure dont from_path == current).
    if not current:
        return current
    by_from = {}
    for h in history:
        by_from.setdefault(h.get('from_path'), []).append(h)
    seen = {entry.get('id')}
    for _ in range(len(history) + 1):
        nxt = None
        for h in by_from.get(current, []):
            if h.get('id') in seen:
                continue
            if os.path.exists(h.get('to_path') or ''):
                nxt = h
                break
        if not nxt:
            break
        seen.add(nxt.get('id'))
        current = nxt['to_path']
    return current


@bp.route('/api/revert', methods=['POST'])
@login_required
def api_revert():
    d = request.json
    entry_id = d.get('id')
    entry = load_history_entry(entry_id)
    if not entry:
        return jsonify({"success": False, "message": "Entrée introuvable"}), 404

    # Chaîne résolue : le fichier a pu être renommé/déplacé depuis l'opération
    # enregistrée ; on repart de sa position réelle, pas de to_path figé.
    page = load_history_page(500, 0)
    src = _resolve_current_path(entry, page)
    if not src or not os.path.exists(src):
        return jsonify({"success": False, "message": "Fichier introuvable sur le disque"}), 400

    dst = entry['from_path']
    if os.path.exists(dst):
        # La place d'origine est occupée : on n'écrase pas aveuglément.
        return jsonify({"success": False, "conflict": True,
                        "message": f"La place d'origine est occupée par un autre fichier: {dst}"}), 409

    try:
        _ensure_dir(os.path.dirname(dst))
    except Exception as e:
        return jsonify({"success": False, "message": f"Impossible de créer le dossier d'origine: {e}"}), 400

    same_dir = os.path.dirname(os.path.abspath(src)) == os.path.dirname(os.path.abspath(dst))

    revert_entry = _history_entry('revert', src, os.path.basename(src), dst, entry['from_name'],
                                  revert_of=entry_id,
                                  revert_of_op=entry.get('op'),
                                  revert_of_date=entry.get('date'))

    def _restore_subs():
        """Ramène chaque sous-titre groupé sur l'entrée parent, par sa chaîne."""
        restored = 0
        for sub in entry.get('subs') or []:
            sub_current = _resolve_current_path(sub, page)
            if not sub_current or not os.path.exists(sub_current):
                continue
            sub_dst = sub.get('from_path')
            if not sub_dst or os.path.exists(sub_dst):
                continue
            try:
                _ensure_dir(os.path.dirname(sub_dst))
                _move_path(sub_current, sub_dst)
                restored += 1
            except Exception:
                logger.exception('revert: sous-titre non restauré %s', sub_current)
        return restored

    if same_dir:
        # Rename dans le même dossier : opération synchrone, snapshot mis à jour immédiatement
        try:
            _move_path(src, dst)
            revert_entry['subs_restored'] = _restore_subs()
            append_history(revert_entry)
            _refresh_scan_snapshot()
            return jsonify({"success": True, "job_id": revert_entry['id'],
                            "from_path": dst, "from_name": entry['from_name'],
                            "subs_restored": revert_entry['subs_restored']})
        except Exception as e:
            return jsonify({"success": False, "message": str(e)}), 400
    else:
        # Déplacement cross-dossier : opération asynchrone avec progress
        revert_entry['subs_restored'] = _restore_subs()
        job_id = str(uuid.uuid4())
        file_size = _run_file_op(job_id, src, dst, revert_entry)
        return jsonify({"success": True, "job_id": job_id, "file_size": file_size,
                        "from_path": dst, "from_name": entry['from_name'],
                        "subs_restored": revert_entry['subs_restored']})


@bp.route('/api/history')
@login_required
def api_history():
    try:
        limit = min(500, max(1, int(request.args.get('limit', 100))))
        offset = max(0, int(request.args.get('offset', 0)))
    except (TypeError, ValueError):
        return jsonify({"error": "Paramètres de pagination invalides"}), 400
    try:
        history = load_history_page(limit + 1, offset)
        reverted_ids = load_reverted_history_ids(e.get('id') for e in history)
        existence = path_existence_statuses(
            (e.get(key, '') for e in history[:limit] for key in ('to_path', 'from_path')),
            refresh=request.args.get('refresh') == '1',
        )
    except Exception:
        logger.exception('Error loading history status')
        return jsonify({"error": "Historique indisponible"}), 503
    has_more = len(history) > limit
    history = history[:limit]
    for e in history:
        is_reverted = e.get('id') in reverted_ids
        e['is_reverted'] = is_reverted
        if e.get('op') == 'revert':
            e['can_revert'] = False
            e['revert_status'] = 'done'
        elif is_reverted:
            e['can_revert'] = False
            e['revert_status'] = 'reverted'
        else:
            from_exists = existence.get(e.get('from_path', ''), False)
            current = _resolve_current_path(e, history)
            # existence hors cache : la chaîne peut sortir de la page chargée.
            current_exists = bool(current) and os.path.exists(current)
            e['revert_current'] = current
            if not current_exists:
                e['can_revert'] = False
                e['revert_status'] = 'missing'
                e['revert_reason'] = "Le fichier n'est plus sur le disque, à aucun point de la chaîne."
            elif current == e.get('from_path'):
                # déjà revenu à sa place (revert sans revert_of, ou doublon)
                e['can_revert'] = False
                e['revert_status'] = 'reverted'
                e['revert_reason'] = "Le fichier est déjà revenu à sa position d'origine."
            elif from_exists:
                # la place d'origine est occupée par un autre fichier
                e['can_revert'] = False
                e['revert_status'] = 'conflict'
                e['revert_reason'] = (f"La place d'origine est occupée par un autre fichier: "
                                      f"{e.get('from_path')}")
            elif current != e.get('to_path'):
                # chaîne suivie : le fichier existe mais plus où l'opération le laissait
                e['can_revert'] = True
                e['revert_status'] = 'superseded'
                e['revert_reason'] = f'Le fichier a été déplacé depuis: il se trouve actuellement dans {current}.'
            else:
                e['can_revert'] = True
                e['revert_status'] = 'available'
                e['revert_reason'] = ''
    response = jsonify(history)
    response.headers['X-History-Has-More'] = 'true' if has_more else 'false'
    return response


@bp.route('/api/history/clear', methods=['POST'])
@login_required
def api_history_clear():
    save_history([])
    return jsonify({'success': True})
