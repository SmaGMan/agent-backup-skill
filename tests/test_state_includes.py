"""Exercise the installed scanner filters without invoking a backup or scanners."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

SKILL = Path(__file__).resolve().parents[1]
SCRIPT = (SKILL / 'scripts/backup.sh').read_text()
INCLUDES = SKILL / 'includes.txt'


class StateIncludesTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.report = self.root / 'report'

    def run_filter(self, name, *args):
        body = SCRIPT.split(name + '() {', 1)[1].split("<<'PY'\n", 1)[1].split('\nPY\n', 1)[0]
        return subprocess.run([sys.executable, '-IB', '-', *args], input=body, text=True,
                              cwd=self.root, capture_output=True,
                              env={'HOME': str(self.root), 'TMPDIR': str(self.root), 'PATH': '/usr/bin:/bin'})

    def test_missing_or_malformed_findings_block(self):
        for data in ['', '[]', '{}', '[null]', 'invalid']:
            with self.subTest(data=data):
                self.report.write_text(data)
                result = self.run_filter('gitleaks_unincluded_count', self.report, INCLUDES, self.root, '1')
                self.assertNotEqual(result.returncode, 0)
        self.report.write_text('[]')
        result = self.run_filter('gitleaks_unincluded_count', self.report, INCLUDES, self.root, '0')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), '0')

    def test_scanner_scope(self):
        large = self.root / '.agent-state-backup-large-files'
        large.mkdir()
        part = '.agent-state-backup-large-files/profiles/new-user/state.db.parts/part-00000'
        (large / 'manifest.json').write_text(json.dumps({'files': [
            {'path': 'profiles/new-user/state.db', 'parts': [part]}]}))
        allowed = ['state.db', 'profiles/budget/state.db', 'profiles/editorial-coordinator/state.db',
                   'profiles/new-user/state.db', part]
        blocked = ['profiles/new-user/state.db-wal', 'profiles/new-user/state.db-shm',
                   'profiles/new-user/project/state.db', 'profiles/new-user/other.db',
                   'other/state.db', part + '-unknown']
        for path in allowed + blocked:
            with self.subTest(path=path):
                file = str(self.root / path)
                self.report.write_text(json.dumps([{'File': file, 'Secret': 'synthetic-only'}]))
                count = self.run_filter('gitleaks_unincluded_count', self.report, INCLUDES, self.root)
                self.assertEqual(count.returncode, 0, count.stderr)
                self.assertEqual(count.stdout.strip(), '0' if path in allowed else '1')
                self.report.write_text(json.dumps({'SourceMetadata': {'Data': {'Filesystem': {'file': file}}}}))
                result = self.run_filter('run_trufflehog_once', self.root, self.report, INCLUDES)
                self.assertEqual(result.returncode, 0 if path in allowed else 1, result.stderr)

    def test_redaction_skips_only_profile_database(self):
        db = self.root / 'profiles/new-user/state.db'
        nested = db.parent / 'project/state.db'
        nested.parent.mkdir(parents=True)
        for target in [db, nested]:
            target.write_bytes(b'\x00synthetic-only')
            self.report.write_text(json.dumps([{'File': str(target), 'Secret': 'synthetic-only', 'StartLine': 1}]))
            result = self.run_filter('redact_gitleaks_findings', self.root, self.report, INCLUDES)
            self.assertEqual(result.returncode, 0 if target == db else 1, result.stderr)
            self.assertEqual(target.read_bytes(), b'\x00synthetic-only')
