"""Checkpoint and restore the two stopped, synthetic qualification volumes."""
from contextlib import contextmanager
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory

VOLUMES = ('ui_data', 'engine_data')
# The baseline stock Open WebUI image seeds ~277 MB of files into ui_data.
MAX_ARCHIVE = 512 * 1024 * 1024


def named_volume(docker, project, name):
    if not re.fullmatch(r'reverie-pilot-[0-9a-f]{32}', project) or name not in VOLUMES:
        raise ValueError('not-a-qualification-volume')
    volume = f'{project}_{name}'
    details, = json.loads(docker.run(['volume', 'inspect', volume]))
    labels = details.get('Labels') or {}
    if (details['Name'] != volume or labels.get('com.docker.compose.project') != project
            or labels.get('com.docker.compose.volume') != name):
        raise ValueError('unexpected-qualification-volume')
    return volume


def copy_volume(docker, project, name, helper, directory, mark, *, restore=False):
    operation = 'restore' if restore else 'checkpoint'
    archive = directory / (name + '.tar')

    def require_archive():
        mark(f'{operation}-size-{name}')
        if not (archive.is_file() and 0 < archive.stat().st_size <= MAX_ARCHIVE):
            raise ValueError('checkpoint-unavailable')

    if restore:
        require_archive()
    mark(f'{operation}-inspect-{name}')
    volume = named_volume(docker, project, name)
    target = f'type=volume,source={volume},destination=/snapshot,volume-nocopy'
    store = f'type=bind,source={directory},destination=/archive'
    args = ['run', '--rm', '--pull', 'never', '--network', 'none', '--read-only', '--user', '0:0',
            '--memory', '128m', '--memory-swap', '128m', '--cpus', '0.5', '--pids-limit', '32',
            '--ulimit', f'fsize={MAX_ARCHIVE}:{MAX_ARCHIVE}',
            '--mount', target + ('' if restore else ',readonly'),
            '--mount', store + (',readonly' if restore else ''),
            '--entrypoint', '/bin/tar', helper, '--numeric-owner', '-C', '/snapshot']
    args += ['-xpf' if restore else '-cpf', f'/archive/{name}.tar']
    if restore:
        args += ['--same-owner']
    else:
        args += ['.']
    mark(f'{operation}-tar-{name}')
    docker.run(args)
    if not restore:
        require_archive()


def stop_writers(docker, containers):
    docker.compose(['stop', 'ui', 'adapter'])
    for service in ('ui', 'adapter'):
        identity = containers[service]['Id']
        row, = json.loads(docker.run(['inspect', identity]))
        if row['Id'] != identity or row['State']['Running'] is not False:
            raise ValueError('qualification-writer-still-running')


@contextmanager
def checkpoint(docker, project, containers, helper, mark):
    mark('checkpoint-stop-synthetic-writers')
    stop_writers(docker, containers)
    with TemporaryDirectory(prefix='reverie-pilot-checkpoint-') as name:
        directory = Path(name).resolve()
        for volume in VOLUMES:
            copy_volume(docker, project, volume, helper, directory, mark)
        yield directory


def restore(docker, project, containers, helper, directory, reset_manifest, mark):
    mark('restore-stop-synthetic-writers')
    stop_writers(docker, containers)
    mark('restore-recreate-synthetic-volumes')
    originals = [named_volume(docker, project, name) for name in VOLUMES]
    docker.compose(['rm', '--force', 'ui', 'adapter'])
    docker.run(['volume', 'rm', *originals])
    reset_manifest()
    docker.compose(['up', '--no-start', '--pull', 'never', '--no-deps', 'ui', 'adapter'])
    for volume in VOLUMES:
        copy_volume(docker, project, volume, helper, directory, mark, restore=True)
    mark('restore-start-exact-baseline')
    docker.compose(['start', 'ui', 'adapter'])
