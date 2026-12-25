"""Exercise the patch CLI against local registry responses, never the backup."""
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile
import unittest
from unittest import mock

SCRIPT = Path(__file__).resolve().parents[1] / 'scripts' / 'generate-hermes-patch.py'
spec = importlib.util.spec_from_file_location('generator', SCRIPT)
assert spec and spec.loader
g = importlib.util.module_from_spec(spec)
spec.loader.exec_module(g)


def encoded(data):
    return json.dumps(data).encode()


def layer(files):
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode='w:gz') as archive:
        for path, data in files.items():
            info = tarfile.TarInfo('opt/hermes/' + path)
            if isinstance(data, str):
                info.type = tarfile.SYMTYPE
                info.linkname = data
                data = b''
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return stream.getvalue()


class ImagePatch(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.source = self.root / 'install'
        self.source.mkdir()
        self.cache = self.root / 'cache'
        self.out = self.root / 'out'
        self.stamp = dict(commit='1' * 40, distribution='docker', builtAt='2026-01-02T00:00:00Z', baseVersion='1.2.3')
        self.files = {'install-stamp.json': encoded(self.stamp), 'pm-runtime/run': b'packaged\n',
                      'setup.ps1': b'echo original\r\n', 'link': 'pm-runtime', 'tool': b'run\n'}
        for name, value in self.files.items():
            p = self.source / name
            p.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(value, bytes):
                p.write_bytes(value)
                p.chmod(0o644)
            else:
                p.symlink_to(value)
        self.responses = {'token': encoded({'token': 'fixture'})}
        self.publish()
        self.calls = []
        for ctx in (mock.patch.dict(os.environ, {'PATH': os.environ['PATH'], 'HOME': tmp.name,
                    'HERMES_PATCH_IMAGE_CACHE': str(self.cache)}, clear=True),
                    mock.patch.object(g.urllib.request, 'urlopen', side_effect=self.fetch),
                    mock.patch.object(g, 'ensure_repo', side_effect=AssertionError('used raw Git, not Docker'))):
            ctx.start()
            self.addCleanup(ctx.stop)

    def publish(self, arch=None, layers=None):
        def put(data):
            digest = 'sha256:' + hashlib.sha256(data).hexdigest()
            self.responses[digest] = data
            return {'digest': digest, 'size': len(data)}
        machine = os.uname().machine
        arch = arch or {'x86_64': 'amd64', 'aarch64': 'arm64'}.get(machine, machine)
        config = put(encoded({'architecture': arch, 'os': 'linux', 'config': {}}))
        descriptors = [put(data) for data in (layers or [layer(self.files)])]
        self.last = descriptors[-1]['digest']
        manifest = put(encoded({'schemaVersion': 2, 'config': config, 'layers': descriptors}))
        self.digest = manifest['digest']
        manifest['platform'] = {'os': 'linux', 'architecture': arch}
        self.responses['v1.2.3'] = encoded({'schemaVersion': 2, 'manifests': [manifest]})

    def fetch(self, req, **kwargs):
        key = (req if isinstance(req, str) else req.full_url).split('?')[0].split('/')[-1]
        self.calls.append(key)
        return io.BytesIO(self.responses[key])

    def generate(self, *extra):
        status = self.root / 'status.json'
        self.assertEqual(g.main(['--source-dir', str(self.source), '--baseline', 'image',
                                 '--output-dir', str(self.out), '--status-file', str(status), '--quiet', *extra]), 0)
        result = json.loads(status.read_text())
        self.patch = Path(result['patch_path'])
        self.manifest = Path(result['manifest_path']).read_text()
        return [result[k] for k in ('added', 'modified', 'deleted')]

    def test_build_files_match_image_and_second_run_is_offline(self):
        self.assertEqual(self.generate(), [0, 0, 0])
        self.assertIn(self.digest, self.manifest)
        self.assertIn(self.last, self.calls)
        self.calls.clear()
        self.assertEqual(self.generate(), [0, 0, 0])
        self.assertEqual(self.calls, [])

    def test_patch_applies_to_image_bytes_with_links_modes_and_binary(self):
        clean = shutil.copytree(self.source, self.root / 'clean', symlinks=True)
        (self.source / 'pm-runtime/run').write_bytes(b'local a/base/foo\n')
        (self.source / 'setup.ps1').write_bytes(b'echo changed\r\n')
        (self.source / 'tool').chmod(0o755)
        (self.source / 'link').unlink()
        (self.source / 'link').symlink_to('absent')
        (self.source / 'new file').write_bytes(b'\x00\xff')
        self.publish(layers=[layer(dict(self.files, deleted=b'old\n'))])
        (clean / 'deleted').write_bytes(b'old\n')
        self.assertEqual(self.generate(), [1, 4, 1])
        for flags in (['--check'], []):
            subprocess.run(['git', 'apply', '--whitespace=nowarn', *flags, str(self.patch)], cwd=clean,
                           check=True, env=dict(os.environ, GIT_CEILING_DIRECTORIES=str(self.root)))
        self.assertFalse((clean / 'deleted').exists())
        self.assertEqual(os.readlink(clean / 'link'), 'absent')
        self.assertTrue((clean / 'tool').stat().st_mode & 0o100)
        for name in ['new file', 'pm-runtime/run', 'setup.ps1']:
            self.assertEqual((clean / name).read_bytes(), (self.source / name).read_bytes())

    def test_whiteouts_overlay_and_existing_exclusions(self):
        lower = layer({'gone': b'old', 'pm-runtime/obsolete': b'old', 'tool': b'old'})
        upper = layer({**self.files, '.wh.gone': b'', 'pm-runtime/.wh..wh..opq': b'',
                       'tools/ignore': b'ignore', 'uv-cache/foo': b'ignore'})
        self.publish(layers=[lower, upper])
        (self.source / 'tools').mkdir()
        (self.source / 'tools/other').write_bytes(b'ignored')
        self.assertEqual(self.generate(), [0, 0, 0])

    def test_corrupt_layer_does_not_replace_previous_patch(self):
        self.responses[self.last] = b'x' * len(self.responses[self.last])
        self.out.mkdir()
        previous = self.out / 'prior.patch'
        previous.write_bytes(b'preserve')
        with self.assertRaisesRegex(ValueError, 'digest'):
            self.generate()
        self.assertEqual(previous.read_bytes(), b'preserve')
        self.assertEqual(list(self.out.iterdir()), [previous])
        self.assertFalse(list(self.cache.glob('*.json')))

    def test_bad_cache_fails_closed(self):
        self.generate()
        next(self.cache.glob('*.zip')).write_bytes(b'broken')
        self.calls.clear()
        with self.assertRaisesRegex(ValueError, 'corrupt'):
            self.generate()
        self.assertFalse(self.calls)

    def test_platform_mismatch(self):
        self.publish(arch='wrong')
        with self.assertRaisesRegex(ValueError, 'linux/'):
            self.generate()
        self.assertNotIn(self.last, self.calls)

    def test_changed_stamp_invalidates_same_revision(self):
        self.generate()
        original = self.patch
        self.stamp['builtAt'] = '2026-01-03T00:00:00Z'
        self.files['install-stamp.json'] = encoded(self.stamp)
        (self.source / 'install-stamp.json').write_bytes(self.files['install-stamp.json'])
        with self.assertRaisesRegex(ValueError, 'stamp mismatch'):
            self.generate()
        self.publish()
        self.assertEqual(self.generate(), [0, 0, 0])
        self.assertNotEqual(original, self.patch)
        self.assertTrue(original.exists())

    def test_explicit_digest_separates_same_stamp_rebuild(self):
        self.generate()
        self.publish(layers=[layer(dict(self.files, replacement=b'missing'))])
        self.calls.clear()
        with mock.patch.dict(os.environ, {'HERMES_PATCH_IMAGE_DIGEST': self.digest}):
            self.assertEqual(self.generate(), [0, 0, 1])
            self.assertNotIn('v1.2.3', self.calls)

    def test_traversal_is_rejected(self):
        self.publish(layers=[layer({**self.files, '../outside': b'unsafe'})])
        with self.assertRaisesRegex(ValueError, 'unsafe'):
            self.generate()

    def test_excluded_directory_has_same_scope_on_both_sides(self):
        self.publish(layers=[layer({**self.files, 'old.orig/inside.py': b'ignored'})])
        (self.source / 'old.orig').mkdir()
        (self.source / 'old.orig/inside.py').write_bytes(b'ignored')
        self.assertEqual(self.generate(), [0, 0, 0])

    def test_shared_runtime_workspace_is_not_pruned_with_desktop(self):
        self.publish(layers=[layer({**self.files, 'apps/shared/main.ts': b'old', 'apps/desktop/main.ts': b'ignored'})])
        shared = self.source / 'apps/shared'
        shared.mkdir(parents=True)
        (shared / 'main.ts').write_bytes(b'changed')
        self.assertEqual(self.generate(), [0, 1, 0])
        self.assertIn(b'apps/shared/main.ts', self.patch.read_bytes())
