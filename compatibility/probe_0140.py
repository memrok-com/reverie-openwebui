"""One-off local image diagnostic. No registry writes or promotion receipt."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys

from .pilot import run

RELEASED = ('ghcr.io/memrok-com/reverie-openwebui@'
            'sha256:35f2e16c52f1e7fd8ceb6596cfe803f142f37813527cdc4b6c664726cef9b60f')
TARGET = ('ghcr.io/open-webui/open-webui@'
          'sha256:91698f9fdb11b70a07db780f95a1d4dd06ffdfa36a0830424bb0ff4312e12c10')
START = ('ghcr.io/open-webui/open-webui@'
         'sha256:d6c085678f7e3f474aa2a92ac9831cb68759dcfd951de250ebbb37dac5cd0255')
PR_HEAD = '259d650e5ac2b909982046ee047983fd334304d1'
LOCAL = 'reverie-0140-diagnostic:local'


def docker(*args):
    return subprocess.check_output(['docker', '--context', 'default', *args], timeout=900)


def candidate(root):
    checkout = Path(__file__).resolve().parents[1]
    installer = (checkout / 'install.py').read_bytes()
    expected = {
        'install.py': 'b9906f309c449ddfa1673b8c85678c1f9367e6a1a4c38f41496c638333ea9c08',
        'compatibility/inside.py': 'b55d980d3bf2a65d67a7947584d75da8afb272dff54b49a8b6cd93b3ca6daf8d',
        'compatibility/browser.py': '06d071e226560eaab52088ee5e2a59c7588a7c4397fa6d49a5db9379dfe94dc6',
    }
    if any(hashlib.sha256((checkout / path).read_bytes()).hexdigest() != digest
           for path, digest in expected.items()):
        raise ValueError('diagnostic sources did not match the pinned draft')
    docker('pull', '--platform', 'linux/amd64', RELEASED)
    source = docker('run', '--rm', '--network', 'none', '--read-only',
                    '--entrypoint', 'cat', RELEASED, '/package/install.py')
    layer = root / 'layer'
    layer.mkdir()
    (layer / 'install.py').write_bytes(installer)
    (layer / 'Dockerfile').write_text(f'FROM {RELEASED}\nCOPY install.py /package/install.py\n')
    print(docker('build', '--network', 'none', '--tag', LOCAL, str(layer)).decode(), flush=True)
    image_id = docker('image', 'inspect', '--format', '{{.Id}}', LOCAL).decode().strip()
    released_tree = docker('run', '--rm', '--network', 'none', '--read-only',
                           '--entrypoint', 'tar', RELEASED, '-C', '/package', '-cf', '-', 'functions')
    candidate_tree = docker('run', '--rm', '--network', 'none', '--read-only',
                            '--entrypoint', 'tar', LOCAL, '-C', '/package', '-cf', '-', 'functions')
    if released_tree != candidate_tree:
        raise ValueError('native Functions changed')
    identity = {'release': RELEASED, 'starting_ui': START, 'target': TARGET, 'image_id': image_id,
                'pr_head': PR_HEAD, 'draft_source_hashes': expected,
                'functions_sha256': hashlib.sha256(released_tree).hexdigest(),
                'source_install_sha256': hashlib.sha256(source).hexdigest(),
                'candidate_install_sha256': hashlib.sha256(installer).hexdigest()}
    (root / 'identity.json').write_text(json.dumps(identity) + '\n')
    print(json.dumps(identity), flush=True)
    return image_id


def main(root):
    root.mkdir(exist_ok=False)
    image_id = candidate(root)
    fresh = run(root / 'fresh', TARGET, LOCAL, local_adapter_id=image_id)
    print('fresh', json.dumps({k: fresh.get(k) for k in ('status', 'check', 'cleanup')}), flush=True)
    upgrade = run(root / 'upgrade', TARGET, LOCAL, starting=(START, RELEASED), local_adapter_id=image_id)
    print('upgrade', json.dumps({k: upgrade.get(k) for k in ('status', 'check', 'upgrade', 'restore', 'cleanup')}), flush=True)
    ok = (all(r['status'] == 'tested/pass' and r['cleanup'] == 'scoped-compose-down-completed'
              for r in (fresh, upgrade)) and fresh['upgrade'] == 'not-tested'
          and upgrade['upgrade'] == 'tested/pass' and upgrade.get('restore', {}).get('status') == 'tested/pass')
    return 0 if ok else 1


if __name__ == '__main__':
    sys.exit(main(Path(sys.argv[1])))
