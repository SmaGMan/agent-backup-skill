"""Verified Docker Hub layer projection. No docker daemon, unpacking or image execution."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
import zipfile

ACCEPT = ', '.join(('application/vnd.oci.image.index.v1+json',
                    'application/vnd.docker.distribution.manifest.list.v2+json',
                    'application/vnd.oci.image.manifest.v1+json',
                    'application/vnd.docker.distribution.manifest.v2+json'))
DEFAULT_CACHE = '/opt/data/git/hermes-image-baselines'
ROOT = 'opt/hermes/'
STAMP = ROOT + 'install-stamp.json'
PROVENANCE = 'etc/hermes/image-provenance.json'


def sha(data):
    return hashlib.sha256(data).hexdigest()


def validate_digest(value):
    if not isinstance(value, str) or not re.fullmatch(r'sha256:[a-f0-9]{64}', value):
        raise ValueError('invalid Docker digest')
    return value


class Registry:
    def __init__(self, repo, auth):
        self.url = f'https://registry-1.docker.io/v2/{repo}/'
        self.token = auth(repo)

    def download(self, kind, ref, dest, descriptor=None):
        expected = validate_digest(descriptor['digest']) if descriptor else None
        if ref.startswith('sha256:'):
            expected = validate_digest(ref)
        req = urllib.request.Request(self.url + kind + '/' + ref, headers={'Accept': ACCEPT})
        # Do not forward the registry token to the blob CDN on a redirect.
        req.add_unredirected_header('Authorization', 'Bearer ' + self.token)
        digest = hashlib.sha256()
        size = descriptor['size'] if descriptor else None
        with urllib.request.urlopen(req, timeout=120) as response:
            while chunk := response.read(1024 * 1024):
                dest.write(chunk)
                digest.update(chunk)
                if dest.tell() > (size if size is not None else 16 * 1024**2):
                    raise ValueError('oversized Docker object')
        actual = 'sha256:' + digest.hexdigest()
        if (expected and actual != expected) or (size is not None and dest.tell() != size):
            raise ValueError('Docker digest or size mismatch: ' + ref)
        dest.seek(0)
        return actual

    def metadata(self, kind, ref, descriptor=None):
        with tempfile.TemporaryFile() as fp:
            digest = self.download(kind, ref, fp, descriptor)
            return json.load(fp), digest


def clean(name):
    path = PurePosixPath(name)
    if path.is_absolute() or '..' in path.parts:
        raise ValueError('unsafe Docker layer path')
    return path.as_posix()


def merge_layer(tree, stream, excluded):
    # Whiteouts only affect lower layers, even if they follow new entries in tar order.
    items, remove, directories = {}, set(), set()
    with tarfile.open(fileobj=stream, mode='r:*') as archive:
        if sys.version_info >= (3, 13):
            setattr(archive, 'stream', True)
        for entry in archive:
            path = clean(entry.name)
            parent, _, name = path.rpartition('/')
            if name.startswith('.wh.'):
                target = parent if name == '.wh..wh..opq' else (parent + '/' + name[4:]).lstrip('/')
                if not target or target in ('opt', 'opt/hermes', 'etc', 'etc/hermes', PROVENANCE) or target.startswith(ROOT):
                    remove.add(target)
                continue
            if path in ('opt', 'opt/hermes', 'etc', 'etc/hermes') and not entry.isdir():
                raise ValueError('unexpected image ancestor type')
            if path not in (STAMP, PROVENANCE):
                if not path.startswith(ROOT):
                    continue
                rel = path[len(ROOT):]
                if excluded(rel, is_dir=entry.isdir()) or any(
                        excluded(str(p), is_dir=True) for p in PurePosixPath(rel).parents if p.parts):
                    continue
            if entry.isdir():
                directories.add(path)
                continue
            if entry.issym():
                items[path] = ('120000', os.fsencode(entry.linkname))
            elif entry.islnk():
                target = clean(entry.linkname)
                pair = items.get(target, tree.get(target))
                if not pair or pair[0] == '120000':
                    raise ValueError('unsupported image hardlink: ' + path)
                items[path] = pair
            elif entry.isfile():
                fp = archive.extractfile(entry)
                if fp is None:
                    raise ValueError('missing image payload')
                items[path] = ('100755' if entry.mode & stat.S_IXUSR else '100644', fp.read())
            else:
                raise ValueError('unsupported Docker entry: ' + path)
    for key in list(tree):
        if key in directories or key in remove or '' in remove:
            del tree[key]
            continue
        parent = key.rpartition('/')[0]
        while parent:
            if parent in remove or parent in items:
                del tree[key]
                break
            parent = parent.rpartition('/')[0]
    tree.update(items)


def fetch(identity, stamp, auth, excluded):
    client = Registry(identity['repo'], auth)
    ref, arch = identity['ref'], identity['arch']
    doc, index = client.metadata('manifests', ref)
    manifest = index
    if 'manifests' in doc:
        matches = [d for d in doc['manifests'] if d.get('platform', {}).get('os') == 'linux'
                   and d['platform'].get('architecture') == arch]
        if len(matches) != 1:
            raise ValueError('expected one Docker manifest for linux/' + arch)
        desc = matches[0]
        doc, manifest = client.metadata('manifests', validate_digest(desc['digest']), desc)
    desc = doc['config']
    config, config_hash = client.metadata('blobs', validate_digest(desc['digest']), desc)
    if config.get('os') != 'linux' or config.get('architecture') != arch:
        raise ValueError('wrong Docker platform')
    labels = config.get('config', {}).get('Labels') or {}
    revision = identity['revision']
    if labels.get('org.opencontainers.image.revision', revision).lower() != revision:
        raise ValueError('Docker revision label mismatch')
    tree = {}
    for descriptor in doc['layers']:
        with tempfile.TemporaryFile() as stream:
            client.download('blobs', validate_digest(descriptor['digest']), stream, descriptor)
            merge_layer(tree, stream, excluded)
    if STAMP not in tree or tree[STAMP][0] == '120000' or json.loads(tree.pop(STAMP)[1]) != stamp:
        raise ValueError('Docker install stamp mismatch; verify the image digest')
    if PROVENANCE in tree:
        mode, payload = tree.pop(PROVENANCE)
        if mode == '120000' or json.loads(payload)['revision'].lower() != revision:
            raise ValueError('Docker image provenance mismatch')
    if not tree:
        raise ValueError('empty Docker baseline')
    meta = dict(manifest_digest=manifest, config_digest=config_hash, index_digest=index,
                image_created=config.get('created'), image_platform='linux/' + arch,
                docker_repo=identity['repo'], docker_tag=ref, image_files=len(tree))
    return meta, {p[len(ROOT):]: v for p, v in tree.items()}


def checksum(fp):
    digest = hashlib.sha256()
    while chunk := fp.read(1024 * 1024):
        digest.update(chunk)
    fp.seek(0)
    return digest.hexdigest()


def baseline(source, info, repo, auth, excluded, policy):
    stamp = json.loads((source / 'install-stamp.json').read_bytes())
    if stamp['commit'].lower() != info['revision'] or stamp.get('distribution') != 'docker':
        raise ValueError('expected matching Docker install stamp')
    ref = os.environ.get('HERMES_PATCH_IMAGE_DIGEST')
    if ref is not None:
        validate_digest(ref)
    else:
        ref = 'v' + str(stamp.get('baseVersion', '')).lstrip('v')
        if not re.fullmatch(r'v[0-9][A-Za-z0-9_.-]{0,125}', ref) or not stamp.get('builtAt'):
            raise ValueError('missing Docker build identity; set HERMES_PATCH_IMAGE_DIGEST')
    if not re.fullmatch(r'[a-z0-9][a-z0-9._-]*(/[a-z0-9][a-z0-9._-]*)+', repo):
        raise ValueError('invalid Docker Hub repository')
    machine = os.uname().machine
    arch = {'aarch64': 'arm64', 'x86_64': 'amd64'}.get(machine, machine)
    identity = dict(schema=3, repo=repo, ref=ref, arch=arch, revision=info['revision'],
                    stamp=sha(json.dumps(stamp, sort_keys=True).encode()), policy=policy)
    cache = Path(os.environ.get('HERMES_PATCH_IMAGE_CACHE', DEFAULT_CACHE))
    cache.mkdir(mode=0o700, parents=True, exist_ok=True)
    key = sha(json.dumps(identity, sort_keys=True).encode())
    pointer = cache / (key + '.json')
    if not pointer.exists():
        meta, tree = fetch(identity, stamp, auth, excluded)
        with tempfile.TemporaryDirectory(dir=cache) as tmp:
            packed = Path(tmp) / 'payload.zip'
            with zipfile.ZipFile(packed, 'w', compression=zipfile.ZIP_DEFLATED) as z:
                index = {}
                for n, (path, (mode, data)) in enumerate(sorted(tree.items())):
                    index[path] = [mode, sha(data), str(n)]
                    z.writestr(str(n), data)
                z.writestr('index', json.dumps(dict(identity=identity, meta=meta, files=index)))
            with packed.open('rb') as fp:
                digest = checksum(fp)
            packed.replace(cache / (digest + '.zip'))
            pin = Path(tmp) / 'pin'
            pin.write_text(json.dumps({'sha256': digest, 'manifest': meta['manifest_digest']}))
            pin.replace(pointer)
    pin = json.loads(pointer.read_bytes())
    digest = pin['sha256']
    validate_digest('sha256:' + digest)
    with (cache / (digest + '.zip')).open('rb') as fp:
        if checksum(fp) != digest:
            raise ValueError('corrupt Docker cache: ' + str(pointer))
        with zipfile.ZipFile(fp) as z:
            record = json.loads(z.read('index'))
            meta = record['meta']
            if record['identity'] != identity or meta['manifest_digest'] != pin['manifest']:
                raise ValueError('unexpected Docker cache identity')
            info.update(meta, method='docker_image', revision_method=info['method'])
            return compare(source, z, record['files'], excluded)


def live_files(source, excluded):
    def fail(error):
        raise error
    for root, dirs, files in os.walk(source, onerror=fail):
        for name in dirs[:]:
            path = Path(root) / name
            if excluded(path.relative_to(source).as_posix(), is_dir=True):
                dirs.remove(name)
            elif path.is_symlink():
                dirs.remove(name)
                files.append(name)
        for name in files:
            path = Path(root) / name
            rel = path.relative_to(source).as_posix()
            if excluded(rel):
                continue
            mode = path.lstat().st_mode
            if stat.S_ISLNK(mode):
                yield rel, ('120000', os.fsencode(os.readlink(path)))
            elif stat.S_ISREG(mode):
                with open(path, 'rb', opener=lambda p, flags: os.open(p, flags | os.O_NOFOLLOW)) as fp:
                    yield rel, ('100755' if mode & stat.S_IXUSR else '100644', fp.read())
            else:
                raise ValueError('unsupported live file: ' + rel)


def compare(source, archive, index, excluded):
    changes = {}
    missing = set(index)
    for path, (mode, data) in live_files(source, excluded):
        missing.discard(path)
        if path not in index or index[path][:2] != [mode, sha(data)]:
            changes[path] = (mode, data)
    added = sorted(changes.keys() - index.keys())
    modified = sorted(changes.keys() & index.keys())
    old = {p: (index[p][0], archive.read(index[p][2])) for p in modified + sorted(missing)}
    diff = image_diff(old, changes) if old or changes else b''
    return added, modified, sorted(missing), diff


def image_diff(before, after):
    # No checkout, filters, EOL conversion, symlink traversal or scratch path collisions.
    with tempfile.TemporaryDirectory(prefix='hermes-image-diff-') as tmp:
        env = dict(PATH=os.environ['PATH'], HOME=tmp, GIT_CONFIG_NOSYSTEM='1',
                   GIT_CONFIG_GLOBAL=os.devnull, GIT_ATTR_NOSYSTEM='1')

        def git(*args, data=b''):
            return subprocess.run(['git', '-c', 'core.ignorecase=false', *args], input=data,
                                  cwd=tmp, env=env, capture_output=True, check=True).stdout

        def tree(files):
            git('read-tree', '--empty')
            records = bytearray()
            for name, (mode, content) in sorted(files.items()):
                blob = git('hash-object', '-w', '--stdin', data=content).strip()
                records.extend(mode.encode() + b' ' + blob + b'\t' + os.fsencode(name) + b'\0')
            git('update-index', '-z', '--index-info', data=bytes(records))
            return git('write-tree').strip().decode('ascii')

        git('init', '-q', '--template=')
        patch = git('diff', '--binary', '--full-index', '--no-renames', '--no-ext-diff',
                    '--no-textconv', '--no-color', tree(before), tree(after), '--')
        if not patch:
            raise RuntimeError('image differences produced an empty patch')
        return patch
