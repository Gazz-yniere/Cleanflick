"""Vérifie la syntaxe de tout le JavaScript du projet via `node --check`.

Un seul juge de paix : le parseur Node lui-même (pas de comptage de
accolades maison, sujet aux templates imbriqués, regex et divisions).
"""
import os
import subprocess
import sys

base = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'static', 'js')

failed = False
count = 0
for root, _dirs, files in os.walk(base):
    for name in sorted(files):
        if not name.endswith('.js'):
            continue
        path = os.path.join(root, name)
        count += 1
        rel = os.path.relpath(path, os.path.dirname(base))
        proc = subprocess.run(['node', '--check', path], capture_output=True, text=True)
        if proc.returncode == 0:
            print(f'{rel}: OK')
        else:
            failed = True
            print(f'{rel}: SYNTAX ERROR\n{proc.stderr.strip()}')

print(f'{count} fichiers vérifiés')
sys.exit(1 if failed else 0)
