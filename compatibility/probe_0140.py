"""One-off local image diagnostic. No registry writes or promotion receipt."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys

from .pilot import UI, run

RELEASED = ('ghcr.io/memrok-com/reverie-openwebui@'
            'sha256:35f2e16c52f1e7fd8ceb6596cfe803f142f37813527cdc4b6c664726cef9b60f')
TARGET = ('ghcr.io/open-webui/open-webui@'
          'sha256:91698f9fdb11b70a07db780f95a1d4dd06ffdfa36a0830424bb0ff4312e12c10')
LOCAL = 'reverie-0140-diagnostic:local'


def docker(*args):
    return subprocess.check_output(['docker', '--context', 'default', *args], timeout=900)


def candidate(root):
    docker('pull', '--platform', 'linux/amd64', RELEASED)
    source = docker('run', '--rm', '--network', 'none', '--read-only',
                    '--entrypoint', 'cat', RELEASED, '/package/install.py')
    if source.count(b'0.13.4') != 3:
        raise ValueError('unexpected version guard or package metadata')
    layer = root / 'layer'
    layer.mkdir()
    modified = source.replace(b'0.13.4', b'0.14.0')
    (layer / 'install.py').write_bytes(modified)
    (layer / 'Dockerfile').write_text(f'FROM {RELEASED}\nCOPY install.py /package/install.py\n')
    print(docker('build', '--network', 'none', '--tag', LOCAL, str(layer)).decode(), flush=True)
    image_id = docker('image', 'inspect', '--format', '{{.Id}}', LOCAL).decode().strip()
    released_tree = docker('run', '--rm', '--network', 'none', '--read-only',
                           '--entrypoint', 'tar', RELEASED, '-C', '/package', '-cf', '-', 'functions')
    candidate_tree = docker('run', '--rm', '--network', 'none', '--read-only',
                            '--entrypoint', 'tar', LOCAL, '-C', '/package', '-cf', '-', 'functions')
    if released_tree != candidate_tree:
        raise ValueError('native Functions changed')
    identity = {'release': RELEASED, 'target': TARGET, 'image_id': image_id,
                'functions_sha256': hashlib.sha256(released_tree).hexdigest(),
                'source_install_sha256': hashlib.sha256(source).hexdigest(),
                'candidate_install_sha256': hashlib.sha256(modified).hexdigest()}
    (root / 'identity.json').write_text(json.dumps(identity) + '\n')
    print(json.dumps(identity), flush=True)
    return image_id


def main(root):
    root.mkdir(exist_ok=False)
    image_id = candidate(root)
    ok = True
    for phase, starting in (('fresh', None), ('upgrade', (UI, RELEASED))):
        result = run(root / phase, TARGET, LOCAL, starting=starting, local_adapter_id=image_id)
        verdict = {k: result.get(k) for k in ('status', 'check', 'upgrade', 'restore', 'cleanup')}
        print(phase, json.dumps(verdict), flush=True)
        ok &= (result['status'] == 'tested/pass'
               and result['cleanup'] == 'scoped-compose-down-completed'
               and result['upgrade'] == ('tested/pass' if starting else 'not-tested')
               and (starting is None or result.get('restore', {}).get('status') == 'tested/pass'))
    return 0 if ok else 1


if __name__ == '__main__':
    sys.exit(main(Path(sys.argv[1])))
