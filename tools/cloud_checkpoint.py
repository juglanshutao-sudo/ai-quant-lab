"""Save a paper ledger across Codex tasks on a separate private Git branch."""
import argparse
from contextlib import closing
import gzip
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
REF = 'refs/heads/paper-state'


def git(*args, data=None):
    return subprocess.run(['git', *args], cwd=ROOT, input=data,
                          stdout=subprocess.PIPE, check=True).stdout


def engine(db, *args):
    subprocess.run([sys.executable, '-m', 'quant_lab.cloud_paper', '--db', str(db), *args],
                   cwd=ROOT, check=True, stdout=subprocess.DEVNULL)


def private_origin():
    url = git('remote', 'get-url', '--push', 'origin').decode().strip()
    if url != git('remote', 'get-url', 'origin').decode().strip():
        raise ValueError('Origin fetch and push destinations differ')
    match = re.fullmatch(r'(?:https://github\.com/|git@github\.com:)([\w.-]+/[\w.-]+)', url)
    if not match:
        raise ValueError('A private github.com origin is required')
    name = match[1].removesuffix('.git')
    visibility = subprocess.check_output(
        ['gh', 'repo', 'view', name, '--json', 'visibility', '--jq', '.visibility'],
        cwd=ROOT, text=True).strip()
    if visibility != 'PRIVATE':
        raise ValueError('The account checkpoint requires a private repository')


def remote_head():
    data = git('ls-remote', '--refs', 'origin', REF).split()
    if not data:
        return None
    git('fetch', '--quiet', '--no-tags', 'origin', REF)
    return git('rev-parse', 'FETCH_HEAD').decode().strip()


def get_meta(commit):
    return json.loads(git('show', f'{commit}:checkpoint.json'))


def require_live(snap):
    with closing(sqlite3.connect(snap)) as conn:
        row = conn.execute("SELECT payload FROM events WHERE kind='state' ORDER BY seq DESC LIMIT 1").fetchone()
    if not row or json.loads(row[0]).get('mode') != 'live':
        raise ValueError('Private paper checkpoints require a live-mode virtual account')


def verify_prefix(snap, parent):
    previous = get_meta(parent)
    with closing(sqlite3.connect(snap)) as conn:
        row = conn.execute('SELECT hash FROM events WHERE seq=?', (previous['seq'],)).fetchone()
    if not row or row[0] != previous['head']:
        raise ValueError('Remote account diverged or is newer. Restore it to a new path before continuing.')
    return previous['seq']


def run(operation, db):
    if operation == 'save':
        private_origin()
    parent = remote_head()
    with tempfile.TemporaryDirectory() as directory:
        snap = Path(directory) / 'snapshot.sqlite'
        if operation == 'start':
            if db.exists():
                engine(db, 'backup', '--out', str(snap))
                require_live(snap)
                if parent:
                    verify_prefix(snap, parent)
                return 'Resumed verified local account'
            if not parent:
                engine(db, 'init', '--mode', 'live')
                return 'Initialized fresh virtual accounts'
            operation = 'restore'
        if operation == 'restore':
            if not parent:
                raise ValueError('No checkpoint exists on origin/paper-state')
            meta = get_meta(parent)
            raw = gzip.decompress(git('show', f'{parent}:ledger.sqlite.gz'))
            if hashlib.sha256(raw).hexdigest() != meta['sha256']:
                raise ValueError('Checkpoint integrity check failed')
            snap.write_bytes(raw)
            require_live(snap)
            engine(db, 'restore', '--from', str(snap))
            return parent

        engine(db, 'backup', '--out', str(snap))
        require_live(snap)
        with closing(sqlite3.connect(snap)) as conn:
            seq, head = conn.execute('SELECT seq,hash FROM events ORDER BY seq DESC LIMIT 1').fetchone()
        if parent and seq == verify_prefix(snap, parent):
            return parent
        raw = snap.read_bytes()
        meta = {'seq': seq, 'head': head, 'sha256': hashlib.sha256(raw).hexdigest()}
        files = {'checkpoint.json': json.dumps(meta).encode(), 'ledger.sqlite.gz': gzip.compress(raw, mtime=0)}
        entries = []
        for name, contents in files.items():
            blob = git('hash-object', '-w', '--stdin', data=contents).strip()
            entries.append(b'100644 blob ' + blob + b'\t' + name.encode() + b'\n')
        tree = git('mktree', data=b''.join(entries)).decode().strip()
        parents = ['-p', parent] if parent else []
        commit = git('-c', 'user.name=Paper Account', '-c', 'user.email=paper@localhost.invalid',
                     'commit-tree', tree, *parents, '-m', f'Paper account event {seq}').decode().strip()
        # Normal fast-forward push rejects competing writers, including concurrent initial saves.
        git('push', 'origin', f'{commit}:{REF}')
        return commit


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('operation', choices=['start', 'save', 'restore'])
    parser.add_argument('--db', type=Path, required=True)
    args = parser.parse_args()
    print(run(args.operation, args.db.resolve()))
