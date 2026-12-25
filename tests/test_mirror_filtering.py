from pathlib import Path
import json
import os
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
MARKER = '  python3 - "$SOURCE_DIR" "$BACKUP_DIR" "$EXCLUDES_FILE" "$INCLUDES_FILE" <<\'PY\'\n'


def mirror_code():
    return (ROOT / 'scripts/backup.sh').read_text().split(MARKER, 1)[1].split('\nPY\n', 1)[0]


class MirrorFilteringTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.src = self.root / 'source'
        self.dst = self.root / 'backup'
        self.src.mkdir()
        self.dst.mkdir()
        self.excludes = self.root / 'excludes'
        self.includes = self.root / 'includes'
        self.excludes.write_text('')
        self.includes.write_text('')

    def put(self, name, text='data'):
        p = self.src / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
        return p

    def run_mirror(self, prefix='', env=None):
        return subprocess.run([sys.executable, '-', str(self.src), str(self.dst), str(self.excludes), str(self.includes)], input=prefix + mirror_code(), text=True, capture_output=True, env=env)

    def test_gitignore_before_copy_and_includes_override(self):
        self.put('.gitignore', '*.log\nignored/\n!keep.log\n')
        self.put('drop.log')
        self.put('keep.log')
        self.put('ignored/no.txt')
        self.put('ignored/force.txt')
        self.includes.write_text('ignored/force.txt\n')
        result = self.run_mirror()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.dst / 'drop.log').exists())
        self.assertFalse((self.dst / 'ignored/no.txt').exists())
        self.assertTrue((self.dst / 'keep.log').exists())
        self.assertTrue((self.dst / 'ignored/force.txt').exists())

    def test_cache_scratch_is_pruned_before_rules_and_ignores_includes(self):
        self.put('cache/keep.txt', 'keep this sibling')
        self.put('cache/scratch/forced.txt', 'never back this up')
        outside_rule = self.root / 'outside.gitignore'
        outside_rule.write_text('*\n')
        scratch_rule = self.src / 'cache/scratch/.gitignore'
        scratch_rule.write_text('*\n')
        scratch_rule.unlink()
        scratch_rule.symlink_to(outside_rule)
        self.includes.write_text('cache/scratch/forced.txt\n')

        result = self.run_mirror()

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.dst / 'cache/keep.txt').read_text(), 'keep this sibling')
        self.assertFalse((self.dst / 'cache/scratch').exists())
        audit = (self.dst / 'excluded.txt').read_text()
        self.assertIn('excluded by hard exclusions: cache/scratch/', audit)

    def test_git_failure_preserves_destination(self):
        (self.dst / 'previous').write_text('last good backup')
        self.put('new')
        env = dict(os.environ, PATH=str(self.root / 'no-programs'))
        result = self.run_mirror(env=env)
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue((self.dst / 'previous').exists(), 'preflight failure destroyed backup')
        self.assertFalse((self.dst / 'new').exists())

    def test_unreadable_rules_fail_before_cleanup(self):
        self.put('nested/.gitignore', '*.secret\n').chmod(0)
        self.put('nested/key.secret')
        (self.dst / 'previous').write_text('good')
        result = self.run_mirror()
        self.assertNotEqual(result.returncode, 0, 'unreadable rule file must fail closed even as root')
        self.assertTrue((self.dst / 'previous').exists())

    def test_native_gitignore_semantics(self):
        self.put('.gitignore', '/root-only\n*.log\n!keep.log\ndir-only/\na/**/secret\n\\#literal\n\\!literal\nspace\\ \nline?break\n')
        self.put('nested/.gitignore', '/local\n!keep.log\n')
        rejected = ['root-only', 'drop.log', 'nested/drop.log', 'dir-only/a',
                    'a/secret', 'a/b/c/secret', '#literal', '!literal', 'space ',
                    'line\nbreak', 'nested/local']
        kept = ['nested/root-only', 'keep.log', 'nested/keep.log', 'other/local',
                'other/dir-only', 'space', 'a/b/not-secret', 'normal name']
        for name in rejected + kept:
            self.put(name)
        result = self.run_mirror()
        self.assertEqual(result.returncode, 0, result.stderr)
        for name in rejected:
            self.assertFalse((self.dst / name).exists(), name)
        for name in kept:
            self.assertTrue((self.dst / name).exists(), name)

    def test_tracked_files_and_external_git_configuration(self):
        subprocess.run(['git', 'init', '--quiet', '--template=', str(self.src)], check=True)
        self.put('tracked.log')
        subprocess.run(['git', '-C', str(self.src), 'add', 'tracked.log'], check=True)
        self.put('.gitignore', '*.log\n')
        self.put('machine-only')
        (self.src / '.git/info').mkdir(exist_ok=True)
        (self.src / '.git/info/exclude').write_text('machine-only\n')
        global_rules = self.root / 'global-ignore'
        global_rules.write_text('machine-only\n')
        config = self.root / 'global-config'
        config.write_text('[core]\n excludesFile = ' + str(global_rules) + '\n')
        env = dict(os.environ, GIT_DIR='/not/a/repository', GIT_WORK_TREE='/invalid',
                   GIT_CONFIG_GLOBAL=str(config), GIT_CONFIG_COUNT='1',
                   GIT_CONFIG_KEY_0='core.excludesFile', GIT_CONFIG_VALUE_0=str(global_rules))
        result = self.run_mirror(env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.dst / 'tracked.log').exists())
        self.assertTrue((self.dst / 'machine-only').exists())
        self.assertTrue((self.src / '.git/index').exists())

    def test_custom_pruning_hard_excludes_and_constant_process_count(self):
        self.put('.gitignore', '*.log\n')
        self.put('pruned/.gitignore', 'irrelevant').chmod(0)
        self.put('pruned/secret')
        self.put('ignored/force.log')
        self.put('.git/config')
        self.put('__pycache__/x.py')
        self.put('bad.pyc')
        for i in range(250):
            self.put('many/file-%d' % i)
        self.excludes.write_text('pruned/\nignored/\n')
        self.includes.write_text('ignored/force.log\n.git/config\n__pycache__/x.py\nbad.pyc\n')
        prefix = '''import subprocess, atexit
_processes = []
_original_popen = subprocess.Popen
def counted_popen(args, *a, **kw):
    _processes.append(args)
    return _original_popen(args, *a, **kw)
subprocess.Popen = counted_popen
atexit.register(lambda: print('PROCESSES=' + str(len(_processes))))
'''
        result = self.run_mirror(prefix)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('PROCESSES=2', result.stdout)
        self.assertFalse((self.dst / 'pruned').exists())
        self.assertTrue((self.dst / 'ignored/force.log').exists())
        for name in ['.git/config', '__pycache__/x.py', 'bad.pyc']:
            self.assertFalse((self.dst / name).exists(), name)

    def test_symlinks_do_not_read_outside_source(self):
        outside = self.root / 'outside'
        outside.mkdir()
        (outside / '.gitignore').write_text('*\n')
        (outside / 'secret').write_text('outside')
        (self.src / 'external-dir').symlink_to(outside, target_is_directory=True)
        (self.src / 'external-file').symlink_to(outside / 'secret')
        result = self.run_mirror()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.dst / 'external-dir/secret').exists())
        self.assertTrue((self.dst / 'external-file').is_symlink())
        self.assertEqual(os.readlink(self.dst / 'external-file'), str(outside / 'secret'))
        (self.src / '.gitignore').symlink_to(outside / '.gitignore')
        (self.dst / 'previous').write_text('good')
        result = self.run_mirror()
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue((self.dst / 'previous').exists())

    def test_custom_filter_matches_legacy(self):
        import ast
        import fnmatch
        tree = ast.parse(mirror_code())
        functions = [n for n in tree.body if isinstance(n, ast.FunctionDef)
                     and n.name in ('pattern_matches', 'skip_reason')]
        namespace = dict(Path=Path, fnmatch=fnmatch, src=self.src,
                         skip_parts={'.git', '__pycache__'}, skip_suffixes={'.pyc', '.pyo'})
        exec(compile(ast.Module(body=functions, type_ignores=[]), '<filters>', 'exec'), namespace)
        match = namespace['pattern_matches']

        def legacy(p, patterns, includes):
            rel = p.relative_to(self.src)
            if any(x in {'.git', '__pycache__'} for x in rel.parts) or p.suffix in {'.pyc', '.pyo'}:
                return ('hard', None)
            if any(match(x, rel, p.is_dir()) for x in includes):
                return None
            if p.is_dir():
                s = rel.as_posix().rstrip('/')
                for x in includes:
                    pat = x.strip().lstrip('/').rstrip('/')
                    if pat and (pat == s or pat.startswith(s + '/')):
                        return None
            for x in patterns:
                if match(x, rel, p.is_dir()):
                    return ('exclude', x)
            return None

        names = ['plain', 'foo/bar', 'foo/baz.txt', 'nested/foo/value', '.git/config',
                 '__pycache__/x', 'a.pyc', 'a.pyo', 'x.log', 'a space', 'foo-other/value']
        for name in names:
            self.put(name)
        paths = list(self.src.rglob('*'))
        rules = ['', '/', 'foo/', '/foo/bar', '*.txt', '**/value', 'foo/*', 'a space', '*.log']
        count = 0
        for rule in rules:
            for includes in [[], ['foo/bar'], ['*.txt'], ['foo/'], ['.git/config', 'a.pyc']]:
                namespace.update(patterns=[rule], include_patterns=includes)
                for path in paths:
                    self.assertEqual(namespace['skip_reason'](path), legacy(path, [rule], includes), (rule, includes, path))
                    count += 1
        print('LEGACY_EQUAL_CASES=' + str(count))

    def test_git_worker_failure_preserves_destination(self):
        import shutil
        real_git = shutil.which('git')
        self.assertIsNotNone(real_git)
        bindir = self.root / 'bin'
        bindir.mkdir()
        fake = bindir / 'git'
        fake.write_text('#!/bin/sh\nif [ "$1" = init ]; then exec "' + real_git + '" "$@"; fi\nexit 42\n')
        fake.chmod(0o755)
        self.put('file')
        (self.dst / 'previous').write_text('good')
        result = self.run_mirror(env=dict(os.environ, PATH=str(bindir)))
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue((self.dst / 'previous').exists())

    def test_ignored_payload_is_never_copied_and_chunking_still_works(self):
        self.put('.gitignore', 'ignored-big\n')
        self.put('ignored-big', 'ignore this payload' * 20)
        self.put('kept-big', 'keep this payload' * 20)
        prefix = '''import shutil
_original_copy = shutil.copy2
def guarded_copy(source, destination, *args, **kwargs):
    if source.name == 'ignored-big':
        raise AssertionError('ignored payload reached copy')
    return _original_copy(source, destination, *args, **kwargs)
shutil.copy2 = guarded_copy
'''
        env = dict(os.environ, AGENT_STATE_BACKUP_LARGE_THRESHOLD='64', AGENT_STATE_BACKUP_CHUNK_SIZE='32')
        result = self.run_mirror(prefix, env)
        self.assertEqual(result.returncode, 0, result.stderr)
        manifest = json.loads((self.dst / '.agent-state-backup-large-files/manifest.json').read_text())
        self.assertEqual([x['path'] for x in manifest['files']], ['kept-big'])
        restored = b''.join((self.dst / p).read_bytes() for p in manifest['files'][0]['parts'])
        self.assertEqual(restored, (self.src / 'kept-big').read_bytes())
        self.assertFalse((self.dst / 'ignored-big').exists())

    def test_gitignore_exclusion_has_accurate_audit_label(self):
        self.put('.gitignore', '*.log\n')
        self.put('drop.log')
        result = self.run_mirror()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('excluded by .gitignore:', (self.dst / 'excluded.txt').read_text())

    def test_nested_destination_is_not_selected_as_source(self):
        self.dst = self.src / 'backup'
        self.dst.mkdir()
        (self.dst / 'old').write_text('old')
        self.put('new')
        result = self.run_mirror()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.dst / 'new').read_text(), 'data')
        self.assertFalse((self.dst / 'backup').exists(), 'must not select the previous backup')

    def test_filter_has_linear_stat_budget(self):
        self.excludes.write_text(''.join('unused-%d/\n' % i for i in range(1035)))
        for i in range(100):
            self.put('file-%d' % i)
        prefix = '''from pathlib import Path
import atexit, json
_count = [0]
_original = Path.is_dir
def counted(self):
    _count[0] += 1
    return _original(self)
Path.is_dir = counted
atexit.register(lambda: print('STAT_COUNT=' + str(_count[0])))
'''
        result = self.run_mirror(prefix)
        self.assertEqual(result.returncode, 0, result.stderr)
        count = int(result.stdout.split('STAT_COUNT=')[1].strip())
        print('OPTIMIZED_STAT_COUNT=' + str(count))
        self.assertLess(count, 1000, result.stdout)
        self.assertTrue((self.dst / 'file-99').exists())


if __name__ == '__main__':
    unittest.main()
