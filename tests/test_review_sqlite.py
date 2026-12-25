"""Exercise the two real scan passes with synthetic findings, never live state."""
import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest
from contextlib import closing

SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'
DB = 'profiles/demo/state.db'
LARGE = '.agent-state-backup-large-files'
GH = 'github-refresh-token'
SG = 'sourcegraph-access-token'


def digest(data):
    return hashlib.sha256(data).hexdigest()


class ReviewTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)
        self.root = self.work / 'mirror'
        self.parts = self.root / LARGE / (DB + '.parts')
        self.parts.mkdir(parents=True)
        self.gh = 'gh' + 'r_' + 'X8a2' * 9
        self.blob = 'ABCD' * 250 + self.gh + 'FE02' * 250
        self.oid = digest(b'example')[:40]
        self.pin = {DB: {GH: {'value': digest(self.gh.encode()), 'container': digest(self.blob.encode())},
                         SG: {'value': digest(self.oid.encode()), 'occurrences': 3}}}
        self.records = [dict(RuleID=GH, Secret=self.gh), dict(RuleID=SG, Secret=self.oid)]
        self.build()

    def build(self, extra='', command='git rev-parse HEAD', linked=True, blob=None, role='assistant', wrong_session=False):
        db = self.work / 'test.db'
        db.unlink(missing_ok=True)
        with closing(sqlite3.connect(db)) as c:
            c.execute('CREATE TABLE messages(id INTEGER PRIMARY KEY, session_id, role, content, tool_name, tool_call_id, tool_calls, codex_reasoning_items)')
            c.execute('CREATE TABLE state_meta(key, value)')
            c.execute('INSERT INTO messages VALUES(1,1,?, ?,NULL,NULL,NULL,?)', (role, extra, json.dumps([dict(type='reasoning', encrypted_content=blob or self.blob)])))
            for i in [2, 4]:
                call = dict(id=str(i), function=dict(name='terminal', arguments=json.dumps(dict(command=command))))
                c.execute('INSERT INTO messages VALUES(?,1,?,NULL,NULL,NULL,?,NULL)', (i, 'assistant', json.dumps([call])))
                result = json.dumps(dict(output=self.oid+'\n', exit_code=0))
                c.execute('INSERT INTO messages VALUES(?,?,?,?,?,?,NULL,NULL)', (i+1, 2 if wrong_session else 1, 'tool', result, 'terminal', str(i) if linked else 'other'))
            c.execute('INSERT INTO state_meta VALUES(1,?)', (self.oid,))
            c.commit()
        data = db.read_bytes()
        parts = []
        for i, block in enumerate([data[:4096], data[4096:]]):
            part = self.parts / f'part-{i:05d}'
            part.write_bytes(block)
            parts.append(part.relative_to(self.root).as_posix())
        for record in self.records:
            record['File'] = str(self.root / parts[1])
        self.manifest = self.root / LARGE / 'manifest.json'
        self.manifest.write_text(json.dumps(dict(version=1, files=[dict(path=DB, size=len(data), sha256=digest(data), parts=parts)])))

    def exercise(self, expected, final=None, error=1):
        before = {p: p.read_bytes() for p in self.parts.iterdir()}
        (self.work / '.reviewed-sqlite.json').write_text(json.dumps(self.pin))
        (self.work / 'first').write_text(json.dumps(self.records))
        (self.work / 'second').write_text(json.dumps(self.records if final is None else final))
        (self.work / 'calls').write_text('')
        scanner = self.work / 'scanner'
        scanner.write_text('#!/bin/bash\nset -eu\nwhile [[ "$1" != --report-path ]]; do shift; done\nif [[ -s calls ]]; then cp second "$2"; else cp first "$2"; fi\nprintf x >>calls\nexit '+str(error)+'\n')
        scanner.chmod(0o700)
        source = (SCRIPTS / 'backup.sh').read_text()
        funcs = source[source.index('redact_gitleaks_findings() {'):source.index('run_trufflehog_once() {')]
        # Confine legacy diagnostic redirects to the fixture as well.
        funcs = funcs.replace('/tmp/agent_state_backup_', './agent_state_backup_')
        shell = '''set -euo pipefail
export TMPDIR="$PWD"
SCRIPT_DIR="$1"; SKILL_DIR=$PWD; INCLUDES_FILE=$PWD/includes; BACKUP_DIR=$PWD/mirror; NEW_SECRET_FINDINGS=0
ensure_gitleaks() { printf '%s' "$PWD/scanner"; }
fail() { exit 1; }
''' + funcs + '\nrun_gitleaks_clean\n'
        result = subprocess.run(['bash','-s','--',str(SCRIPTS)], input=shell, text=True, capture_output=True, cwd=self.work)
        self.assertEqual(before, {p: p.read_bytes() for p in self.parts.iterdir()})
        for secret in (self.gh,self.oid):
            self.assertNotIn(secret, result.stdout+result.stderr)
        self.assertEqual(result.returncode, expected, result.stderr)
        if expected == 0:
            self.assertEqual((self.work / 'calls').read_text(), 'xx')

    def test_confirmed_context_survives_both_scans(self):
        self.exercise(0)

    def test_extra_standalone_copy_blocks(self):
        for secret in (self.gh, self.oid):
            with self.subTest(secret_length=len(secret)):
                self.build(extra=secret)
                self.exercise(1)

    def test_unrelated_or_unlinked_git_output_blocks(self):
        for opts in [dict(command='git status'), dict(linked=False), dict(wrong_session=True), dict(command='git rev-parse HEAD; printf '+self.oid)]:
            self.build(**opts)
            self.exercise(1)

    def test_changed_container_or_wrong_role_blocks(self):
        self.build(blob=self.blob+'AAAA')
        self.exercise(1)
        self.build(role='user')
        self.exercise(1)

    def test_missing_pins_or_wrong_digest_blocks(self):
        self.pin[DB][GH]['value'] = '0'*64
        self.exercise(1)
        self.pin.clear()
        self.exercise(1)

    def test_new_final_finding_blocks(self):
        self.exercise(1, self.records + [dict(self.records[0], RuleID='other')])
        self.assertEqual((self.work / 'calls').read_text(), 'xx')

    def test_integrity_or_part_mismatch_blocks(self):
        self.records[0]['File'] = str(self.parts/'part-00000')
        self.exercise(1)
        self.build()
        (self.parts/'part-00000').write_bytes(b'broken')
        self.exercise(1)

    def test_wrong_rule_or_unreviewed_candidate_blocks(self):
        for more in [dict(RuleID='other'), dict(Secret=self.gh[:-1]+'Z')]:
            self.records.append(dict(self.records[0], **more))
            self.exercise(1)
            self.records.pop()

    def test_duplicate_across_parts_blocks(self):
        # An extra copy can straddle two chunks in an unreferenced page.
        first = self.parts/'part-00000'
        second = self.parts/'part-00001'
        raw = first.read_bytes() + second.read_bytes()
        size = len(raw)
        raw += self.gh.encode()
        first.write_bytes(raw[:size+20])
        second.write_bytes(raw[size+20:])
        for record in self.records:
            record['File'] = str(first)
        m = json.loads(self.manifest.read_text())
        m['files'][0].update(size=len(raw), sha256=digest(raw))
        self.manifest.write_text(json.dumps(m))
        self.exercise(1)

    def test_wal_blocks_review(self):
        wal = self.root / (DB+'-wal')
        wal.parent.mkdir(parents=True)
        wal.write_bytes(b'pending transaction')
        self.exercise(1)

    def test_scanner_error_does_not_count_as_clean(self):
        self.exercise(1,error=2)
        self.exercise(1,final=[])

    def test_mixed_text_redaction_preserved(self):
        item = self.root / 'notes.txt'
        item.write_text('note: synthetic-value')
        self.records.append(dict(File='notes.txt', RuleID='test', Secret='synthetic-value'))
        self.exercise(0,self.records[:2])
        self.assertIn('REDACTED_BY_AGENT_STATE_BACKUP', item.read_text())
