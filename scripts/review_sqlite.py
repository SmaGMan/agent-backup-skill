"""Validate explicitly reviewed findings on a private copy of a chunked DB.

Input is a nonempty Gitleaks findings report (exit 1). Only the ephemeral
report is filtered. Never learn approvals from the source or modify DB bytes.
"""
import base64
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import sys
import tempfile
from contextlib import closing

LARGE = '.agent-state-backup-large-files'
GH = 'github-refresh-token'
SG = 'sourcegraph-access-token'


def require(condition):
    if not condition:
        raise ValueError('review condition not met')


def sha(text):
    return hashlib.sha256(text.encode('ascii')).hexdigest()


def codex_context(conn, value, pin):
    require(re.fullmatch(r'ghr_[a-zA-Z0-9]{36}', value))
    rows = conn.execute('''SELECT codex_reasoning_items FROM messages
        WHERE role='assistant' AND instr(codex_reasoning_items, ?) > 0''', (value,))
    (raw,), = rows
    items = json.loads(raw)
    require(isinstance(items, list) and raw.count(value) == 1)
    blob, = [item['encrypted_content'] for item in items if item.get('type') == 'reasoning'
             and value in (item.get('encrypted_content') or '')]
    require(len(blob) >= 1024 and 0 < blob.index(value) < len(blob) - len(value))
    require(sha(blob) == pin['container'])
    require(base64.urlsafe_b64encode(base64.urlsafe_b64decode(blob)).decode() == blob)


def git_context(conn, value, pin):
    require(re.fullmatch('[a-f0-9]{40}', value))
    # Account for the pinned number of literal copies, including metadata.
    count = 0
    for query in ('SELECT content, tool_calls FROM messages', 'SELECT value FROM state_meta'):
        for row in conn.execute(query):
            count += sum(text.count(value) for text in row if isinstance(text, str))
    require(count == pin['occurrences'])
    evidence = set()
    results = conn.execute('''SELECT id, session_id, tool_call_id, content FROM messages
        WHERE role='tool' AND tool_name='terminal' AND instr(content, ?) > 0''', (value,))
    for mid, sid, tid, content in results:
        if not tid:
            continue
        try:
            result = json.loads(content)
        except ValueError:
            continue
        if not isinstance(result, dict) or result.get('exit_code') != 0:
            continue
        if value not in result.get('output', '').splitlines():
            continue
        calls = conn.execute('''SELECT tool_calls FROM messages WHERE id < ? AND session_id = ?
            AND role='assistant' AND instr(tool_calls, ?) > 0 ORDER BY id DESC LIMIT 1''',
                             (mid, sid, tid)).fetchone()
        for call in json.loads(calls[0]) if calls else []:
            fn = call.get('function', {})
            if call.get('id') != tid or fn.get('name') != 'terminal':
                continue
            args = fn['arguments']
            if isinstance(args, str):
                args = json.loads(args)
            if value not in json.dumps(args) and re.search(
                    r'\bgit\s+(?:-C\s+\S+\s+)?rev-parse\s+HEAD\b', args['command']):
                evidence.add(tid)
    require(len(evidence) >= 2)


def verify_db(root, name, pins, candidates):
    manifest_path = root / LARGE / 'manifest.json'
    require(manifest_path.resolve(strict=True) == manifest_path)
    manifest = json.loads(manifest_path.read_bytes())
    require(manifest['version'] == 1)
    entry, = [f for f in manifest['files'] if f['path'] == name]
    # No attempts to reconcile sidecar transactions or inspect the live profile.
    for suffix in ('', '-wal', '-journal'):
        require(not (root / (name + suffix)).exists())
        if suffix:
            require(not any(f['path'] == name + suffix for f in manifest['files']))
    parts = entry['parts']
    require(parts and parts == [f'{LARGE}/{name}.parts/part-{i:05d}' for i in range(len(parts))])
    with tempfile.TemporaryDirectory(prefix='backup-review-') as tmp:
        db = Path(tmp) / 'snapshot.db'
        checksum = hashlib.sha256()
        counts = {rule: 0 for rule in candidates}
        # Both supported values are 40 ASCII bytes. Count straddling copies too.
        tail = b''
        with db.open('xb') as out:
            for path in parts:
                part = root / path
                require(part.resolve(strict=True) == part and part.is_file())
                data = part.read_bytes()
                checksum.update(data)
                out.write(data)
                for rule, (value, reported) in candidates.items():
                    needle = value.encode('ascii')
                    require(len(needle) == 40)
                    occurrences = data.count(needle)
                    if path in reported:
                        require(occurrences > 0)
                    counts[rule] += occurrences + (tail + data[:39]).count(needle)
                tail = (tail + data[-39:])[-39:]
        require(db.stat().st_size == entry['size'] and checksum.hexdigest() == entry['sha256'])
        with closing(sqlite3.connect(db.as_uri() + '?mode=ro&immutable=1', uri=True)) as conn:
            conn.execute('PRAGMA trusted_schema=OFF')
            conn.execute('PRAGMA query_only=ON')
            conn.execute('PRAGMA temp_store=MEMORY')
            require(conn.execute('PRAGMA integrity_check').fetchall() == [('ok',)])
            for rule, (value, reported) in candidates.items():
                require(reported.issubset(parts))
                require(counts[rule] == (1 if rule == GH else pins[rule]['occurrences']))
                (codex_context if rule == GH else git_context)(conn, value, pins[rule])


def review(root, policy, report):
    findings = json.loads(report.read_bytes())
    require(isinstance(findings, list) and findings and all(isinstance(f, dict) for f in findings))
    if not policy.exists():
        return 0
    require(not policy.is_symlink() and policy.is_file())
    reviewed = json.loads(policy.read_bytes())
    accepted = set()
    for name, pins in reviewed.items():
        require(re.fullmatch(r'profiles/[a-zA-Z0-9_-]+/state\.db', name))
        candidates = {}
        for i, finding in enumerate(findings):
            rule = finding.get('RuleID')
            if rule not in (GH, SG) or rule not in pins:
                continue
            path = Path(finding['File'])
            if path.is_absolute():
                path = path.relative_to(root)
            if path.parent != Path(LARGE, name + '.parts'):
                continue
            value = finding['Secret']
            require(sha(value) == pins[rule]['value'])
            known, reported = candidates.setdefault(rule, (value, set()))
            require(value == known)
            reported.add(path.as_posix())
            accepted.add(i)
        if candidates:
            verify_db(root, name, pins, candidates)
    if accepted:
        remaining = [row for i, row in enumerate(findings) if i not in accepted]
        # Only a successfully validated temporary report may reach the next step.
        report.write_text(json.dumps(remaining), encoding='utf-8')
    return len(accepted)


if __name__ == '__main__':
    try:
        print(review(Path(sys.argv[1]).resolve(), Path(sys.argv[2]), Path(sys.argv[3])))
    except Exception:
        raise SystemExit('SQLite finding or scanner report not verified; refusing backup') from None
