#!/usr/bin/env python3
"""Report-only released-artifact compatibility pilot. Docker runs only on explicit invocation."""
import argparse
from datetime import datetime, timezone
import hashlib
from ipaddress import IPv4Address, IPv4Network
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import uuid

if __package__:
    from .inside import PROMPTS, UPGRADE_PROMPTS, PASSWORD, SOURCE_DATE, RECALL_DATE, UPGRADE_RECALL_DATE
else:
    from inside import PROMPTS, UPGRADE_PROMPTS, PASSWORD, SOURCE_DATE, RECALL_DATE, UPGRADE_RECALL_DATE

ROOT = Path(__file__).resolve().parents[1]
UI = 'ghcr.io/open-webui/open-webui@sha256:d6c085678f7e3f474aa2a92ac9831cb68759dcfd951de250ebbb37dac5cd0255'
ADAPTER = 'ghcr.io/memrok-com/reverie-openwebui@sha256:58932d1336f75614a63ac06b49150a4dc6606d4d1e0cdf90aba5eb20cbe974d1'
TOKEN = 'synthetic-only-pilot-never-use-in-production-00000000'


def image_pair(ui_digest, adapter_digest):
    for digest in (ui_digest, adapter_digest):
        if not re.fullmatch(r'sha256:[a-f0-9]{64}', digest):
            raise ValueError('each image requires a full lowercase sha256 digest')
    return (UI.split('@')[0] + '@' + ui_digest, ADAPTER.split('@')[0] + '@' + adapter_digest)


def compose(ui=UI, adapter=ADAPTER):
    """No inherited Compose configuration, host credentials, or production volumes."""
    guard = {'networks': ['private'], 'cap_drop': ['ALL'],
             'security_opt': ['no-new-privileges:true'], 'pids_limit': 256}
    return {'services': {
        'ui': {**guard, 'image': ui, 'platform': 'linux/amd64', 'pull_policy': 'never',
            'mem_limit': '3g',
            'environment': {
                'ENABLE_OLLAMA_API': 'false', 'ENABLE_OPENAI_API': 'true',
                'OPENAI_API_BASE_URL': 'http://fixture:8000/v1',
                'OPENAI_API_KEY': 'synthetic-not-a-secret', 'DEFAULT_USER_ROLE': 'user',
                'ENABLE_SIGNUP': 'true', 'ENABLE_PERSISTENT_CONFIG': 'false',
                'ENABLE_VERSION_UPDATE_CHECK': 'false', 'ENABLE_TITLE_GENERATION': 'false',
                'ENABLE_TAGS_GENERATION': 'false', 'ENABLE_FOLLOW_UP_GENERATION': 'false',
                'ENABLE_AUTOCOMPLETE_GENERATION': 'false', 'OFFLINE_MODE': 'true',
                'HF_HUB_OFFLINE': '1', 'DO_NOT_TRACK': 'true', 'RAG_EMBEDDING_ENGINE': 'openai',
                'WEBUI_SECRET_KEY': 'synthetic-only-pilot-session-signing-key',
                'REVERIE_ADAPTER_TOKEN': TOKEN, 'REVERIE_ADAPTER_URL': 'http://adapter:8766',
                'REVERIE_REFLECTION_URL': 'http://fixture:8000/v1/chat/completions',
                'REVERIE_REFLECTION_MODEL': 'synthetic-companion',
                'REVERIE_REFLECTION_REASONING_EFFORT': 'none'},
            'volumes': ['ui_data:/app/backend/data',
                {'type': 'bind', 'source': str(ROOT/'compatibility/inside.py'),
                 'target': '/pilot/inside.py', 'read_only': True}],
            'depends_on': ['adapter', 'fixture']},
        'adapter': {**guard, 'image': adapter, 'platform': 'linux/amd64', 'pull_policy': 'never',
            'user': '10001:10001', 'read_only': True, 'mem_limit': '256m',
            'environment': {'REVERIE_ADAPTER_TOKEN': TOKEN}, 'volumes': ['engine_data:/data']},
        'fixture': {**guard, 'image': UI, 'platform': 'linux/amd64', 'pull_policy': 'never',
            'entrypoint': ['python3', '-B', '/pilot/fixture.py'], 'read_only': True,
            'healthcheck': {'disable': True}, 'mem_limit': '128m',
            'volumes': [{'type': 'bind', 'source': str(ROOT/'demo/fixture.py'),
                         'target': '/pilot/fixture.py', 'read_only': True}]}},
        'networks': {'private': {'internal': True}}, 'volumes': {'ui_data': {}, 'engine_data': {}}}


def ui_url(metadata, project):
    """Use the private bridge IP from the just-inspected exact UI; publish no ports."""
    networks = metadata['NetworkSettings']['Networks']
    name = project + '_private'
    if set(networks) != {name}:
        raise ValueError('unexpected-ui-network')
    address = IPv4Address(networks[name]['IPAddress'])
    if not any(address in IPv4Network(cidr) for cidr in ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16')):
        raise ValueError('ui-address-not-private')
    return f'http://{address}:8080'


def evaluate(evidence, prompts=PROMPTS, *, recall_date=RECALL_DATE):
    """Pass requires independent persisted completion, publication and provider evidence."""
    chats = evidence.get('chats', {})
    if set(chats) != set(prompts) or any(not c.get('completed') for c in chats.values()):
        return 'indeterminate', 'missing-completed-native-chats'
    ordinary, source, later = (chats[k] for k in ('ordinary', 'source', 'later'))
    if len({c['chat'] for c in chats.values()}) != 3:
        return 'indeterminate', 'distinct-chats-required'
    if not source.get('published') or not source.get('record') or not later.get('record'):
        return 'indeterminate', 'missing-publication-or-provenance'
    replies = {e.get('promptHash'): e for e in evidence.get('fixture', []) if e.get('kind') == 'reply'}
    observed = [replies.get(hashlib.sha256(prompts[k].encode()).hexdigest()) for k in ('ordinary', 'source', 'later')]
    reflections = [e for e in evidence.get('fixture', []) if e.get('kind') == 'reflection']
    if not all(observed) or not reflections:
        return 'indeterminate', 'missing-provider-evidence'
    if not any(e.get('sourceHash') == source.get('reflectionHash')
               and e.get('messageIds') == ['m1', 'm2']
               and e.get('reasoningOffRequested') is True for e in reflections):
        return 'indeterminate', 'reflection-not-bound-to-saved-source'
    if ordinary.get('folder') or ordinary.get('record') or observed[0].get('hasCompassRecall'):
        return 'incompatible', 'ordinary-chat-isolation'
    def midnight(day):
        return int(datetime.fromisoformat(day).replace(tzinfo=timezone.utc).timestamp()) * 1000

    if (not source.get('folder') or source['folder'] != later.get('folder')
            or source.get('at') != midnight(SOURCE_DATE) or later.get('at') != midnight(recall_date)):
        return 'indeterminate', 'wrong-folder-or-story-dates'
    if source.get('memorySources') or observed[1].get('hasCompassRecall'):
        return 'incompatible', 'unexpected-initial-recall'
    if source['chat'] not in later.get('memorySources', []) or not observed[2].get('hasCompassRecall'):
        return 'incompatible', 'published-memory-not-recalled'
    if not observed[2].get('hasUncertainRecall') or observed[2].get('hasInspectorCopy'):
        return 'incompatible', 'recall-context-contract'
    return 'tested/pass', 'native-synthetic-install-chat-memorize-recall'


def evaluate_upgrade(before, after):
    old, new = before['chats'], after.get('chats', {})
    if old['source'] != new.get('source'):
        return 'incompatible', 'retained-source-changed'
    old_chats = {c['chat'] for c in old.values()}
    if any(key not in new or new[key]['chat'] in old_chats for key in ('ordinary', 'later')):
        return 'indeterminate', 'new-upgrade-chats-required'
    status, check = evaluate(after, UPGRADE_PROMPTS, recall_date=UPGRADE_RECALL_DATE)
    return status, 'native-synthetic-recreate-retain-recall' if status == 'tested/pass' else check


def source_comparison(before, after):
    expected = before['chats']['source']
    source = after['chats'].get('source')
    fields = ('chat', 'reply', 'folder', 'completed', 'reflectionHash',
              'record', 'published', 'at', 'memorySources')
    return {'source_observed': source is not None,
            'changed_fields': [key for key in fields if (source or {}).get(key) != expected.get(key)],
            'published': bool(source and source.get('published')),
            'provenance_record': bool(source and source.get('record')),
            'provider_recall_count': sum(r.get('hasCompassRecall') is True for r in after['fixture'])}


class Docker:
    def __init__(self, config, project, manifest):
        # Empty credential store, fixed local context, no inherited DOCKER/COMPOSE settings.
        self.env = {'PATH': os.environ.get('PATH', '/usr/bin:/bin'), 'HOME': str(config)}
        self.base = ['docker', '--config', str(config), '--context', 'default']
        self.prefix = ['compose', '--project-name', project, '--file', str(manifest)]

    def run(self, args, data=None, timeout=180):
        process = subprocess.run(self.base + args, input=data, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, env=self.env, timeout=timeout)
        if process.returncode:
            allowed = {'tar-no-space': b'No space left on device', 'tar-changed': b'file changed as we read it',
                       'container-executable': b'executable file not found', 'command-missing': b'not found',
                       'permission-denied': b'Permission denied', 'no-volume': b'no such volume',
                       'mount-rejected': b'invalid mount config', 'image-unavailable': b'No such image',
                       'archive-stdout': b'Cannot write', 'archive-error': b'tar:'}
            code = next((name for name, marker in allowed.items() if marker in process.stderr), 'docker-command-failed')
            raise RuntimeError(code)
        return process.stdout

    def compose(self, args, **kwargs):
        return self.run(self.prefix + args, **kwargs)

    def inside(self, mode):
        return json.loads(self.compose(['exec', '-T', 'ui', 'python3', '-B', '/pilot/inside.py', mode]))


def project_empty(docker, project):
    label = ['--filter', 'label=com.docker.compose.project=' + project]
    return not any(docker.run([kind, 'ls', '-q', *options, *label]).strip()
                   for kind, options in (('container', ['--all']), ('volume', []), ('network', [])))


def inspect_pair(docker, project, pair, image_ids):
    expected = dict(ui=pair[0], adapter=pair[1], fixture=UI)
    volumes = dict(ui=('ui_data', '/app/backend/data'), adapter=('engine_data', '/data'))
    containers = {}
    for service, ref in expected.items():
        cid = docker.compose(['ps', '-q', service]).decode().strip()
        actual = json.loads(docker.run(['inspect', cid]))[0]
        labels = actual['Config']['Labels']
        if (actual['Image'] != image_ids[ref] or
                labels.get('com.docker.compose.project') != project or
                labels.get('com.docker.compose.service') != service):
            raise RuntimeError('container-image-mismatch')
        if service in volumes:
            volume, target = volumes[service]
            if not any(m['Type'] == 'volume' and m['Name'] == f'{project}_{volume}'
                       and m['Destination'] == target for m in actual['Mounts']):
                raise RuntimeError('unexpected-fixture-volume')
        containers[service] = actual
    return containers


def ready_package(docker):
    for attempt in range(120):
        try:
            docker.compose(['exec', '-T', 'ui', 'python3', '-c',
                'from urllib.request import urlopen; urlopen("http://127.0.0.1:8080/api/version", timeout=2)'], timeout=5)
            break
        except (RuntimeError, subprocess.TimeoutExpired):
            if attempt == 119:
                raise RuntimeError('ui-readiness-timeout')
            time.sleep(2)
    docker.compose(['exec', '-T', 'ui', 'mkdir', '/tmp/compat-package'])
    package = docker.compose(['exec', '-T', 'adapter', 'tar', '-C', '/package', '-cf', '-', 'install.py', 'functions'])
    docker.compose(['exec', '-T', 'ui', 'tar', '--no-same-owner', '-C', '/tmp/compat-package', '-xf', '-'], data=package)
    return hashlib.sha256(package).hexdigest()


def snapshot_volume(docker, project, name, helper, archive=None):
    volume = f'{project}_{name}'
    details = json.loads(docker.run(['volume', 'inspect', volume]))[0]
    if details['Name'] != volume or details['Labels'].get('com.docker.compose.project') != project:
        raise RuntimeError('unexpected-snapshot-volume')
    mount = f'type=volume,source={volume},destination=/snapshot,volume-nocopy'
    args = ['run', '--rm', '--network', 'none', '--read-only', '--user', '0:0',
            '--pull', 'never', '--memory', '128m', '--pids-limit', '32',
            '--mount', mount + (',readonly' if archive is None else ''), '--entrypoint', '/bin/tar', helper,
            '--numeric-owner', '-C', '/snapshot']
    if archive is not None:
        args.insert(1, '-i')
        docker.run([*args, '-xpf', '-'], data=archive)
    else:
        return docker.run([*args, '-cpf', '-'])


def run(output, ui, adapter, *, starting=None, local_adapter_id=None):
    """Use isolated synthetic volumes; an upgrade never runs the clean installer twice."""
    output.mkdir(parents=True, exist_ok=False)
    output = output.resolve()
    project = 'reverie-pilot-' + uuid.uuid4().hex
    manifest = output/'compose.json'
    initial = starting or (ui, adapter)
    manifest.write_text(json.dumps(compose(*initial), indent=2) + '\n')
    report = {'status': 'indeterminate', 'check': 'not-started', 'project': project,
              'platform': 'linux/amd64', 'required_version': '0.13.4', 'ui': ui, 'adapter': adapter,
              'upgrade': 'not-tested', 'images': {}, 'cleanup': 'not-needed',
              'flow_sha256': hashlib.sha256((ROOT/'demo/flow.json').read_bytes()).hexdigest()}
    if starting is not None:
        report.update(from_ui=initial[0], from_adapter=initial[1])
    started = False
    step = 'docker-preflight'

    def checkpoint(name):
        nonlocal step
        step = name

    with tempfile.TemporaryDirectory(prefix='reverie-pilot-docker-') as config:
        docker = Docker(Path(config), project, manifest)
        try:
            # Refuse any pre-existing project resources, including stopped containers.
            if not project_empty(docker, project):
                raise RuntimeError('project-collision')
            step = 'digest-pull-and-inspect'
            for ref in dict.fromkeys((UI, ui, adapter, *initial)):
                local = local_adapter_id is not None and ref == adapter
                if not local:
                    docker.run(['pull', '--platform', 'linux/amd64', ref], timeout=900)
                metadata = json.loads(docker.run(['image', 'inspect', ref]))[0]
                expected_image = metadata['Id'] == local_adapter_id if local else ref in metadata['RepoDigests']
                if metadata['Architecture'] != 'amd64' or metadata['Os'] != 'linux' or not expected_image:
                    raise RuntimeError('image-identity-mismatch')
                report['images'][ref] = metadata['Id']
            started = True
            step = 'compose-start-and-image-identity'
            docker.compose(['up', '-d', '--pull', 'never'], timeout=300)
            before = inspect_pair(docker, project, initial, report['images'])
            step = 'ui-readiness-and-released-package-transfer'
            report['package_sha256'] = ready_package(docker)
            step = 'synthetic-bootstrap'
            bootstrap = docker.inside('bootstrap')
            report['bootstrap'] = bootstrap
            if bootstrap.get('status') != 'ready':
                report.update(status=bootstrap.get('status', 'indeterminate'), check=bootstrap.get('check', 'bootstrap-failed'))
            else:
                step = 'private-browser-target'
                base = ui_url(before['ui'], project)
                step = 'browser-import'
                if __package__:
                    from .browser import check
                else:
                    from browser import check
                diagnostic = report['browser_diagnostic'] = {}
                evidence = check(base, PROMPTS, PASSWORD,
                                 lambda: docker.inside('collect'), checkpoint, diagnostic)
                (output/'evidence.json').write_text(json.dumps(evidence, indent=2) + '\n')
                status, check_name = evaluate(evidence)
                if starting is None or status != 'tested/pass':
                    report.update(status=status, check=check_name)
                else:
                    step = 'starting-native-state'
                    native = docker.inside('native-state')
                    if native.get('status') != 'ready':
                        raise RuntimeError('starting-native-state-not-verified')
                    archives = None
                    if local_adapter_id:
                        step = 'checkpoint-stop-synthetic-writers'
                        docker.compose(['stop', 'ui', 'adapter'])
                        for service in ('ui', 'adapter'):
                            if json.loads(docker.run(['inspect', before[service]['Id']]))[0]['State']['Running']:
                                raise RuntimeError('snapshot-writer-still-running')
                        archives = {}
                        for name in ('ui_data', 'engine_data'):
                            step = 'checkpoint-copy-' + name
                            archives[name] = snapshot_volume(docker, project, name, initial[1])
                    step = 'recreate-exact-pair-with-retained-volumes'
                    manifest.write_text(json.dumps(compose(ui, adapter), indent=2) + '\n')
                    docker.compose(['up', '-d', '--pull', 'never', '--force-recreate',
                                    '--no-deps', 'ui', 'adapter'], timeout=300)
                    after = inspect_pair(docker, project, (ui, adapter), report['images'])
                    if (any(after[s]['Id'] == before[s]['Id'] for s in ('ui', 'adapter'))
                            or after['fixture']['Id'] != before['fixture']['Id']):
                        raise RuntimeError('unexpected-container-retention')
                    step = 'candidate-native-state'
                    report['candidate_package_sha256'] = ready_package(docker)
                    candidate = docker.inside('native-state')
                    if candidate.get('status') == 'incompatible':
                        report.update(status='incompatible', check=candidate['check'])
                    elif candidate != native:
                        report.update(status='incompatible', check='persisted-native-bundle-differs')
                    else:
                        base = ui_url(after['ui'], project)
                        upgrade_diagnostic = report['upgrade_browser_diagnostic'] = {}
                        if local_adapter_id:
                            step = 'read-post-upgrade-before-chat'
                            comparisons = report['source_comparisons'] = {}
                            comparisons['before_chat'] = source_comparison(evidence, docker.inside('collect-upgrade'))

                            def upgrade_checkpoint(name):
                                checkpoint(name)
                                if name == 'browser-recall-model':
                                    comparisons['after_ordinary_chat'] = source_comparison(
                                        evidence, docker.inside('collect-upgrade'))
                        else:
                            upgrade_checkpoint = checkpoint
                        upgraded = check(base, UPGRADE_PROMPTS, PASSWORD,
                            lambda: docker.inside('collect-upgrade'), upgrade_checkpoint, upgrade_diagnostic,
                            retained_folder=evidence['chats']['source']['folder'])
                        if local_adapter_id:
                            comparisons['after_recall_chat'] = source_comparison(evidence, upgraded)
                        (output/'upgrade-evidence.json').write_text(json.dumps(upgraded, indent=2) + '\n')
                        status, check_name = evaluate_upgrade(evidence, upgraded)
                        report.update(status=status, check=check_name, upgrade=status)
                        if archives is not None and status == 'tested/pass':
                            step = 'restore-original-pair-from-synthetic-checkpoint'
                            from .inside import RESTORE_PROMPTS

                            docker.compose(['rm', '--stop', '--force', 'ui', 'adapter'])
                            docker.run(['volume', 'rm', *(f'{project}_{name}' for name in archives)])
                            manifest.write_text(json.dumps(compose(*initial), indent=2) + '\n')
                            docker.compose(['up', '--no-start', '--pull', 'never', '--no-deps', 'ui', 'adapter'])
                            for name, archive in archives.items():
                                snapshot_volume(docker, project, name, initial[1], archive)
                            docker.compose(['start', 'ui', 'adapter'])
                            restored = inspect_pair(docker, project, initial, report['images'])
                            if restored['fixture']['Id'] != before['fixture']['Id']:
                                raise RuntimeError('restore-replaced-provider-fixture')
                            if ready_package(docker) != report['package_sha256']:
                                raise RuntimeError('restored-package-changed')
                            step = 'restored-native-and-chat-state'
                            if (docker.inside('native-state') != native
                                    or docker.inside('collect')['chats'] != evidence['chats']
                                    or set(docker.inside('collect-upgrade')['chats']) != {'source'}):
                                raise RuntimeError('pre-upgrade-state-not-restored')
                            step = 'restored-recall'
                            report['restore_browser_diagnostic'] = {}
                            recovered = check(ui_url(restored['ui'], project), RESTORE_PROMPTS,
                                PASSWORD, lambda: docker.inside('collect-restore'),
                                lambda name: checkpoint('restore-' + name), report['restore_browser_diagnostic'],
                                retained_folder=evidence['chats']['source']['folder'])
                            if recovered['chats'].get('source') != evidence['chats']['source']:
                                raise RuntimeError('restored-source-changed')
                            recovery_status, recovery_check = evaluate(
                                recovered, RESTORE_PROMPTS, recall_date=UPGRADE_RECALL_DATE)
                            report['restore'] = {'status': recovery_status, 'check': recovery_check}
        except KeyboardInterrupt:
            report.update(status='indeterminate', check='interrupted')
        except Exception as error:
            # Docker errors can contain registry/proxy information; do not persist their output.
            report.update(status='indeterminate', check=step)
            if local_adapter_id:
                report['diagnostic_error_type'] = type(error).__name__
                if (type(error) is RuntimeError and str(error) in {
                        'tar-no-space', 'tar-changed', 'container-executable', 'command-missing',
                        'permission-denied', 'no-volume', 'docker-command-failed', 'mount-rejected',
                        'image-unavailable', 'archive-stdout', 'archive-error',
                        'snapshot-writer-still-running', 'unexpected-snapshot-volume'}):
                    report['diagnostic_error_code'] = str(error)
        finally:
            if started:
                try:
                    docker.compose(['down', '--volumes', '--timeout', '15'], timeout=120)
                    if not project_empty(docker, project):
                        raise RuntimeError('project-resources-remain')
                    report['cleanup'] = 'scoped-compose-down-completed'
                except Exception:
                    report.update(status='indeterminate', cleanup='failed', check='scoped-cleanup-failed')
            (output/'result.json').write_text(json.dumps(report, indent=2) + '\n')
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True, help='New evidence directory; refuses overwrite')
    parser.add_argument('--ui-digest', default=UI.split('@', 1)[1])
    args = parser.parse_args()
    try:
        ui, adapter = image_pair(args.ui_digest, ADAPTER.split('@', 1)[1])
    except ValueError as error:
        parser.error(str(error))
    report = run(args.output, ui, adapter)
    print(json.dumps(report, indent=2))
    return {'tested/pass': 0, 'incompatible': 1, 'indeterminate': 2}[report['status']]


if __name__ == '__main__':
    sys.exit(main())
