"""Poll stable Open WebUI releases; propose updates, never merge or deploy."""
import argparse
import base64
from dataclasses import dataclass
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import tempfile
from typing import Any, Literal, overload
from urllib.parse import quote
from zipfile import BadZipFile, ZipFile
from zlib import error as ZlibError

from .intake import IntakeError, JOURNEY, object_json
from .pilot import image_pair
from .promotion import pair_record

REPO = 'memrok-com/reverie-openwebui'
REPO_ID = 1469823243
UPSTREAM = 'open-webui/open-webui'
STACK = 'MichaelSchmidle/stacksmith'
OVERLAY = 'openwebui/docker-compose.reverie.yml'
WORKFLOW = 429153855
WORKFLOW_PATH = '.github/workflows/compatibility.yml'
TITLE = 'compatibility-qualification-'
VERSION = r'(?:0|[1-9][0-9]{0,5})(?:\.(?:0|[1-9][0-9]{0,5})){2}'
DIGEST = r'sha256:[a-f0-9]{64}'
SHA = r'[a-f0-9]{40}'
NONCE = r'[a-f0-9]{32}'
UI, ADAPTER = (ref.split('@')[0] for ref in image_pair('sha256:' + '0'*64, 'sha256:' + '0'*64))
BLOCKERS = JOURNEY | {
    'unsupported-version': 'The released adapter’s version preflight refused this Open WebUI version. Runtime was not tested.',
    'persisted-native-bundle-differs': 'The installed Functions or preset do not match the candidate bundle. An explicit migration must be qualified; replacing container images alone does not update them.',
}


class WatchError(Exception):
    pass


class NoEvidence(WatchError):
    pass


def need(ok, message):
    if not ok:
        raise WatchError(message)


def matches(pattern, value):
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def positive(value):
    return type(value) is int and 0 < value < 10**16


def version_key(value):
    need(matches('v' + VERSION, value), 'expected a stable version tag')
    return tuple(map(int, value[1:].split('.')))


class GitHub:
    def call(self, repo, path, *, method='GET', data=None, pages=False, raw=False, missing=False) -> Any:
        return self.request(f'repos/{repo}/{path}', method=method, data=data, pages=pages, raw=raw, missing=missing)

    def request(self, endpoint, *, method='GET', data=None, pages=False, raw=False, missing=False) -> Any:
        cmd = ['gh', 'api', '--hostname', 'github.com', '--method', method,
               '-H', 'X-GitHub-Api-Version: 2026-03-10', endpoint]
        if pages:
            cmd += ['--paginate', '--slurp']
        if data is not None:
            cmd += ['--input', '-']
        try:
            p = subprocess.run(cmd, input=json.dumps(data).encode() if data is not None else b'',
                               capture_output=True, timeout=30, env=os.environ | {'GH_PROMPT_DISABLED': '1'})
        except (OSError, subprocess.SubprocessError):
            raise WatchError('GitHub request outcome unavailable; reconcile before retry') from None
        if p.returncode:
            if missing and method == 'GET' and re.search(rb'\(HTTP 404\)\r?$', p.stderr, re.M):
                return None
            raise WatchError('GitHub rejected or could not confirm the requested operation')
        if raw:
            return p.stdout
        return json.loads(p.stdout) if p.stdout.strip() else None

    def registry(self, image, tag):
        try:
            value = subprocess.check_output(['docker', 'buildx', 'imagetools', 'inspect',
                                             f'{image}:{tag}', '--format', '{{.Manifest.Digest}}'],
                                            timeout=35, stderr=subprocess.PIPE).decode('ascii').strip()
        except (OSError, UnicodeError, subprocess.SubprocessError):
            raise WatchError('versioned registry image unavailable') from None
        need(matches(DIGEST, value), 'registry did not return an immutable digest')
        return f'{image}@{value}'

    def commit_overlay(self, branch, expected_head, target, title):
        need(matches('reverie-owui/v' + VERSION, branch) and matches(SHA, expected_head),
             'invalid compare-and-swap target for Stacksmith overlay')
        reply = self.request('graphql', method='POST', data={
            'query': '''mutation($input: CreateCommitOnBranchInput!) {
              createCommitOnBranch(input: $input) { commit { oid } }
            }''',
            'variables': {'input': {'branch': {'repositoryNameWithOwner': STACK, 'branchName': branch},
                                    'expectedHeadOid': expected_head, 'message': {'headline': title},
                                    'fileChanges': {'additions': [{'path': OVERLAY,
                                        'contents': base64.b64encode(target.encode()).decode('ascii')}]}}},
        })
        result = reply['data']['createCommitOnBranch']['commit']['oid']
        need(not reply.get('errors') and matches(SHA, result), 'Stacksmith branch commit not confirmed')
        return result


def latest(api, repo):
    release = api.call(repo, 'releases/latest')
    need(release['draft'] is False and release['prerelease'] is False, 'upstream release is not stable')
    version_key(release['tag_name'])
    return release


def listing(api, repo, path):
    pages = api.call(repo, path, pages=True)
    need(isinstance(pages, list) and pages and all(isinstance(p, list) for p in pages),
         'GitHub list response was incomplete')
    return [row for page in pages for row in page]


@overload
def branch_sha(api, repo, branch, *, missing: Literal[False] = False) -> str: ...


@overload
def branch_sha(api, repo, branch, *, missing: Literal[True]) -> str | None: ...


def branch_sha(api, repo, branch, *, missing=False) -> str | None:
    row = api.call(repo, 'git/ref/heads/' + quote(branch, safe='/'), missing=missing)
    if row is None:
        if missing:
            return None
        raise WatchError('required Git reference was not returned')
    need(row['ref'] == 'refs/heads/' + branch and row['object']['type'] == 'commit'
         and matches(SHA, row['object']['sha']), 'unexpected Git reference')
    return row['object']['sha']


def file_at(api, repo, path, ref):
    need(matches(SHA, ref), 'file lookup requires an immutable Git revision')
    row = api.call(repo, f'contents/{path}?ref={ref}')
    need(row['type'] == 'file' and row['path'] == path and row['encoding'] == 'base64'
         and type(row['size']) is int and 0 < row['size'] <= 200_000
         and matches(SHA, row['sha']), 'unexpected Git file')
    data = base64.b64decode(row['content'].replace('\n', ''), validate=True)
    need(len(data) == row['size'], 'Git file size mismatch')
    return row['sha'], data.decode('utf-8')


def pin_lines(name, comment, image, text):
    # The reviewed overlay deliberately puts each version comment and immutable
    # image adjacent, immediately under its one exact service key.
    pattern = (rf'^  {name}:\n    # {comment}(v{VERSION})[^\n]*\n'
               rf'    image: ({re.escape(image)}@{DIGEST})\n')
    hits = list(re.finditer(pattern, text, re.M))
    need(len(hits) == 1 and text.count('\n  ' + name + ':\n') == 1,
         'Stacksmith pin layout has changed; no automatic edit')
    rest = text[hits[0].end():]
    boundary = re.search(r'^[^ #\n]|^  [^ #\n]', rest, re.M)
    if boundary:
        rest = rest[:boundary.start()]
    need(re.search(r'^    (?:image\s*:|<<:)', rest, re.M) is None,
         'duplicate or merged service pin; no automatic edit')
    return hits[0]


def overlay_pins(text):
    need(text.startswith('services:\n') and '\r' not in text, 'unexpected Stacksmith overlay')
    return (pin_lines('open-webui', r'Open WebUI (?:main build of the )?', UI, text),
            pin_lines('reverie', 'Reverie ', ADAPTER, text))


@dataclass(frozen=True)
class Plan:
    ui_tag: str
    adapter_tag: str
    baseline: tuple
    candidate: tuple
    base_sha: str
    blob: str
    original: str

    def inputs(self) -> dict[str, str]:
        digests = [ref.split('@', 1)[1] for ref in (*self.baseline, *self.candidate)]
        return dict(zip(('from_ui', 'from_adapter', 'to_ui', 'to_adapter'), digests))

    def key(self, workflow_head):
        return hashlib.sha256(json.dumps([self.ui_tag, self.adapter_tag, self.blob, self.inputs(), workflow_head],
                                         sort_keys=True).encode()).hexdigest()

    def render(self):
        result = self.original
        names = ('open-webui', 'reverie')
        comments = (f'Open WebUI {self.ui_tag}.', f'Reverie {self.adapter_tag} (Linux amd64).')
        edits = zip(overlay_pins(result), names, comments, self.candidate)
        for hit, name, comment, image in sorted(edits, key=lambda x: x[0].start(), reverse=True):
            result = (result[:hit.start()] + f'  {name}:\n    # {comment}\n    image: {image}\n' + result[hit.end():])
        need(tuple(hit[2] for hit in overlay_pins(result)) == self.candidate, 'generated pins did not round trip')
        return result


def discover(api):
    upstream = latest(api, UPSTREAM)['tag_name']
    base = branch_sha(api, STACK, 'main')
    blob, text = file_at(api, STACK, OVERLAY, base)
    ui_pin, adapter_pin = overlay_pins(text)
    if version_key(upstream) <= version_key(ui_pin[1]):
        return None
    release = latest(api, REPO)
    adapter_tag = release['tag_name']
    published = re.findall(rf'^Immutable pin: `({re.escape(ADAPTER)}@{DIGEST})`$', release['body'] or '', re.M)
    need(len(published) == 1, 'Reverie release has no unique immutable image pin')
    adapter = api.registry(ADAPTER, adapter_tag)
    need(published[0] == adapter, 'Reverie release pin differs from its versioned registry tag')
    target = api.registry(UI, upstream[1:])
    need(target != ui_pin[2], 'new Open WebUI tag resolves to the already pinned bytes')
    return Plan(upstream, adapter_tag, (ui_pin[2], adapter_pin[2]), (target, adapter), base, blob, text)


def run_identity(row, entry):
    need(positive(row['id']) and (entry['run'] is None or row['id'] == entry['run'])
         and row['workflow_id'] == WORKFLOW and row['path'] == WORKFLOW_PATH
         and row['event'] == 'workflow_dispatch' and row['head_branch'] == 'main'
         and row['display_title'] == TITLE + entry['nonce'] and row['head_sha'] == entry['head']
         and row['repository']['id'] == row['head_repository']['id'] == REPO_ID
         and positive(row['run_attempt']), 'run identity does not match the dispatch reservation')


def artifact(api, run, prefix, filename):
    name = f'{prefix}-{run["run_attempt"]}'
    pages = api.call(REPO, f'actions/runs/{run["id"]}/artifacts?name={name}&per_page=100', pages=True)
    rows = [row for page in pages for row in page['artifacts']]
    if not pages or any(page['total_count'] != len(rows) for page in pages) or len(rows) != 1:
        raise NoEvidence('missing or ambiguous same-attempt evidence')
    row = rows[0]
    origin = row.get('workflow_run') or {}
    if not (row['name'] == name and row['expired'] is False and positive(row['id'])
            and positive(row['size_in_bytes']) and row['size_in_bytes'] <= 8192
            and matches(DIGEST, row.get('digest')) and origin.get('id') == run['id']
            and origin.get('repository_id') == REPO_ID and origin.get('head_sha') == run['head_sha']):
        raise NoEvidence('artifact did not bind to the reserved run')
    raw = api.call(REPO, f'actions/artifacts/{row["id"]}/zip', raw=True)
    if len(raw) != row['size_in_bytes'] or 'sha256:' + hashlib.sha256(raw).hexdigest() != row['digest']:
        raise NoEvidence('artifact archive checksum did not match')
    try:
        with ZipFile(io.BytesIO(raw)) as z:
            if z.namelist() == [filename] and z.getinfo(filename).file_size <= 4096:
                return object_json(z.read(filename), 4096)
    except (ValueError, RuntimeError, OSError, EOFError, BadZipFile, ZlibError, IntakeError):
        pass
    raise NoEvidence('artifact archive did not match the evidence format')


def decision(api, plan, run):
    expected = dict(schema=1, platform='linux/amd64', baseline=pair_record(plan.baseline),
                    candidate=pair_record(plan.candidate))
    if run['conclusion'] == 'success':
        expected.update(kind='pair-upgrade', fresh_install='pass', retained_state='pass',
                        cleanup='complete', recovery='pass')
        actual = artifact(api, run, 'compatibility-qualification', 'qualification.json')
        if type(actual.get('schema')) is int and actual == expected:
            return 'qualified'
        raise NoEvidence('no exact-pair fresh, upgrade and recovery pass')
    if run['conclusion'] == 'failure':
        actual = artifact(api, run, 'compatibility-blocker', 'blocker.json')
        for code in BLOCKERS:
            version = plan.ui_tag[1:] if code == 'unsupported-version' else None
            if type(actual.get('schema')) is int and actual == dict(expected, check=code, version=version):
                return code
    raise NoEvidence('run ended without a determinate compatibility result')


def issue_url(number):
    need(positive(number), 'invalid issue id')
    return f'https://github.com/{REPO}/issues/{number}'


def blocker_issue(api, plan, code, evidence, *, write):
    title = f'Qualify and support Open WebUI {plan.ui_tag[1:]}'
    marker = f'<!-- reverie-upstream:{plan.ui_tag} -->'
    issue_path = 'issues?state=all&per_page=100'
    if plan.ui_tag == 'v0.14.0':
        one = api.call(REPO, 'issues/11')
        need(one['number'] == 11 and one['url'] == f'https://api.github.com/repos/{REPO}/issues/11'
             and one['title'] == title and 'pull_request' not in one, 'existing 0.14.0 issue identity changed')
        candidates = [one]
    else:
        candidates = [i for i in listing(api, REPO, issue_path) if 'pull_request' not in i
                      and (i.get('title') == title or marker in (i.get('body') or ''))]
    need(len(candidates) <= 1, 'more than one issue claims this release')
    identity = hashlib.sha256(json.dumps([plan.baseline, plan.candidate, code]).encode()).hexdigest()
    finding = f'<!-- reverie-blocker:{identity} -->'
    body = (f'{BLOCKERS[code]}\n\n'
            f'- Starting pins: `{plan.baseline[0]}` and `{plan.baseline[1]}`\n'
            f'- Candidate pins: `{plan.candidate[0]}` and `{plan.candidate[1]}`\n'
            f'- [Qualification run]({evidence})\n\n{finding}')
    if not candidates:
        if not write:
            return f'would open one Reverie issue for {plan.ui_tag}'
        created = api.call(REPO, 'issues', method='POST',
                           data=dict(title=title, body=body+'\n'+marker, labels=[], assignees=[]))
        number = created['number']
        url = issue_url(number)
        checked = api.call(REPO, f'issues/{number}')
        need(checked['html_url'] == url and checked['title'] == title and checked['body'] == body+'\n'+marker,
             'created issue did not match readback')
        return url
    issue = candidates[0]
    number = issue['number']
    url = issue_url(number)
    need(issue['html_url'] == url, 'existing issue URL did not match')
    path = f'issues/{number}/comments'
    if (issue['state'] != 'open' or finding in (issue.get('body') or '')
            or any(finding in (c.get('body') or '') for c in listing(api, REPO, path+'?per_page=100'))):
        return url
    if write:
        comment = api.call(REPO, path, method='POST', data={'body': body})
        comment_id = comment['id']
        need(positive(comment_id), 'invalid issue comment id')
        checked = api.call(REPO, f'issues/comments/{comment_id}')
        need(checked['issue_url'] == f'https://api.github.com/repos/{REPO}/issues/{number}'
             and checked['id'] == comment_id and checked['body'] == body, 'issue comment did not match readback')
    return url


def stack_pr(api, plan, evidence, *, write):
    # Re-read main immediately before making any change. Never apply evidence
    # for one starting pair to a newer deployment revision with different pins.
    main = branch_sha(api, STACK, 'main')
    need(file_at(api, STACK, OVERLAY, main) == (plan.blob, plan.original), 'Stacksmith overlay changed after qualification')
    branch = 'reverie-owui/' + plan.ui_tag
    version_key(plan.ui_tag)
    title = f'Pin Open WebUI {plan.ui_tag} and Reverie {plan.adapter_tag}'
    body = (f'Pin both images from [the exact pair qualification]({evidence}). '
            'Fresh install, retained-state upgrade and synthetic recovery passed on Linux amd64.\n\n'
            'This changes only the opt-in Reverie overlay. Before deploying, verify the live starting '
            'pair and a recoverable checkpoint of both live volumes. This qualification did not use live data.')
    target = plan.render()
    query = f'pulls?state=all&head={quote(STACK.split("/")[0]+":"+branch, safe="")}&per_page=100'
    existing = listing(api, STACK, query)
    need(len(existing) <= 1, 'more than one Stacksmith PR claims the promotion branch')
    if not existing and not write:
        return f'would open a Stacksmith PR for {plan.ui_tag}'
    head = branch_sha(api, STACK, branch, missing=True)
    if head is None and not existing:
        api.call(STACK, 'git/refs', method='POST', data={'ref': 'refs/heads/'+branch, 'sha': main})
        head = branch_sha(api, STACK, branch)
        need(head == main, 'new promotion branch has an unexpected head')
    if not existing and head == main:
        commit = api.commit_overlay(branch, main, target, title)
        head = branch_sha(api, STACK, branch)
        need(head == commit, 'Stacksmith branch advanced after the pin commit')
    need(head is not None and file_at(api, STACK, OVERLAY, head)[1] == target,
         'promotion branch contains different pins; no automatic overwrite')
    compare = api.call(STACK, f'compare/{main}...{head}')
    need(compare['total_commits'] == 1 and [f['filename'] for f in compare['files']] == [OVERLAY],
         'promotion branch includes unrelated changes')
    need(file_at(api, STACK, OVERLAY, branch_sha(api, STACK, 'main')) == (plan.blob, plan.original),
         'Stacksmith overlay changed while preparing promotion')
    row = existing[0] if existing else api.call(STACK, 'pulls', method='POST', data={
        'title': title, 'body': body, 'head': branch, 'base': 'main', 'draft': False, 'maintainer_can_modify': False})
    number = row['number']
    need(positive(number), 'invalid Stacksmith PR id')
    pr = api.call(STACK, f'pulls/{number}')
    url = f'https://github.com/{STACK}/pull/{number}'
    need(pr['html_url'] == url and pr['head']['ref'] == branch and pr['head']['sha'] == head
         and pr['head']['repo']['full_name'].lower() == STACK.lower() and pr['base']['ref'] == 'main'
         and pr['base']['repo']['full_name'].lower() == STACK.lower() and pr['changed_files'] == 1,
         'Stacksmith PR did not match readback')
    if not existing:
        need(pr['title'] == title and pr['body'] == body and pr['draft'] is False,
             'created Stacksmith PR metadata did not match readback')
    return url if pr['state'] == 'open' else f'{url} is closed; no automatic reopening'


def save(path, state):
    with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, delete=False) as f:
        name = f.name
        try:
            json.dump(state, f, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
            os.replace(name, path)
            fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        finally:
            Path(name).unlink(missing_ok=True)


def load(path):
    state = json.loads(path.read_text()) if path.exists() else {}
    need(type(state) is dict, 'invalid watcher ledger')
    for key, entry in state.items():
        need(matches(r'[a-f0-9]{64}', key) and type(entry) is dict
             and set(entry) == {'nonce', 'head', 'run', 'attempt', 'written'}
             and matches(NONCE, entry['nonce']) and matches(SHA, entry['head'])
             and (entry['run'] is None or positive(entry['run']))
             and (entry['attempt'] is None or positive(entry['attempt'])) and type(entry['written']) is bool,
             'invalid watcher reservation')
    return state


def poll(api, path, *, dispatch=False, write=False):
    plan = discover(api)
    if plan is None:
        return None
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with path.with_suffix(path.suffix+'.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        state = load(path)
        head = branch_sha(api, REPO, 'main')
        key = plan.key(head)
        if key not in state:
            if not dispatch:
                return f'Would qualify Open WebUI {plan.ui_tag} with Reverie {plan.adapter_tag}; {plan.inputs()}.'
            _, workflow = file_at(api, REPO, WORKFLOW_PATH, head)
            need(re.search(r'^      qualification_correlation:$', workflow, re.M),
                 'qualification correlation is not on the default branch yet')
            entry = state[key] = dict(nonce=secrets.token_hex(16), head=head, run=None, attempt=None, written=False)
            save(path, state)  # No retry of an ambiguous dispatch without exact nonce reconciliation.
            result = api.call(REPO, f'actions/workflows/{WORKFLOW}/dispatches', method='POST', data={
                'ref': 'main', 'inputs': {**plan.inputs(), 'qualification_correlation': entry['nonce']}})
            if result and positive(result.get('workflow_run_id')):
                entry['run'] = result['workflow_run_id']
                save(path, state)
            return f'Qualification requested for Open WebUI {plan.ui_tag} with Reverie {plan.adapter_tag}.'
        entry = state[key]
        if entry['run'] is None:
            result = api.call(REPO, f'actions/workflows/{WORKFLOW}/runs?event=workflow_dispatch&branch=main&per_page=100')
            rows = [r for r in result['workflow_runs'] if r['display_title'] == TITLE + entry['nonce']]
            need(len(rows) == 1, 'dispatch unconfirmed or ambiguous; no duplicate sent')
            run_identity(rows[0], entry)
            entry['run'] = rows[0]['id']
            save(path, state)
        run = api.call(REPO, f'actions/runs/{entry["run"]}')
        run_identity(run, entry)
        if run['status'] != 'completed':
            return None
        attempt = run['run_attempt']
        if entry['attempt'] == attempt and (entry['written'] or not write):
            return None
        evidence = f'https://github.com/{REPO}/actions/runs/{run["id"]}/attempts/{attempt}'
        try:
            outcome = decision(api, plan, run)
        except NoEvidence as exc:
            message = f'Open WebUI {plan.ui_tag}: qualification incomplete ({exc}). No promotion. [CI]({evidence})'
            write = True  # A repeat of the same indeterminate attempt has no additional effect.
        else:
            new_plan = discover(api)
            if new_plan is None or new_plan.key(branch_sha(api, REPO, 'main')) != key:
                # Compare the release, image bytes, and exact starting overlay again.
                raise WatchError('candidate or Stacksmith base changed; nothing published')
            link = (stack_pr(api, plan, evidence, write=write) if outcome == 'qualified'
                    else blocker_issue(api, plan, outcome, evidence, write=write))
            message = f'Open WebUI {plan.ui_tag}: {outcome}. {link}. [CI]({evidence})'
        entry.update(attempt=attempt, written=write)
        save(path, state)
        return message


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--state', type=Path, required=True)
    parser.add_argument('--dispatch', action='store_true', help='allow pinned Actions dispatches')
    parser.add_argument('--write', action='store_true', help='also publish a blocker issue or a qualified pin PR')
    args = parser.parse_args()
    if args.write and not args.dispatch:
        parser.error('--write requires --dispatch')
    os.umask(0o077)
    try:
        result = poll(GitHub(), args.state, dispatch=args.dispatch, write=args.write)
    except (WatchError, ValueError, OSError, KeyError, TypeError) as exc:
        print(f'Reverie update check failed: {exc if isinstance(exc, WatchError) else "invalid response or local I/O"}', file=sys.stderr)
        return 1
    if result:
        print(result)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
