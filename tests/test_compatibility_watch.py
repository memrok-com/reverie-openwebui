"""Exercise the complete decision loop against a stateful, network-free forge."""
import base64
import hashlib
import io
import json
from pathlib import Path
import tempfile
from typing import Any
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from compatibility import promotion as qualify
from compatibility import watch as w

HEAD = '1'*40
MAIN = '2'*40
BLOB = '3'*40
CANDIDATE_COMMIT = '4'*40
BASE = w.image_pair('sha256:'+'1'*64, 'sha256:'+'2'*64)
TARGET = w.image_pair('sha256:'+'3'*64, 'sha256:'+'4'*64)
ORIGINAL = (f'services:\n  open-webui:\n    # Open WebUI main build of the v0.13.4 commit (abc).\n'
            f'    image: {BASE[0]}\n    environment:\n      KEY: ${{KEY}}\n\n'
            f'  reverie:\n    # Reverie v0.1.2 (Linux amd64).\n    image: {BASE[1]}\n'
            '    restart: unless-stopped\n\nvolumes:\n  data:\n')
RUN_ID = 101
BRANCH = 'reverie-owui/v0.14.0'
ISSUE = f'https://github.com/{w.REPO}/issues/11'
PR = f'https://github.com/{w.STACK}/pull/7'
DISPATCH = f'actions/workflows/{w.WORKFLOW}/dispatches'


def encoded(path, content, sha=BLOB):
    return dict(type='file', path=path, size=len(content.encode()), sha=sha,
                encoding='base64', content=base64.b64encode(content.encode()).decode())


def zipped(filename, value):
    memory = io.BytesIO()
    with ZipFile(memory, 'w') as archive:
        archive.writestr(filename, json.dumps(value))
    return memory.getvalue()


class Forge:
    def __init__(self):
        self.outcome = 'unsupported-version'
        self.writes = []
        self.run: dict[str, Any] = {}
        self.comments = []
        self.pr: dict[str, Any] = {}
        self.head = None
        self.text = ORIGINAL
        self.committed = ''
        self.tag = 'v0.14.0'
        self.installed_pin = TARGET[1]
        self.issue = dict(number=11, title='Qualify and support Open WebUI 0.14.0',
                          url=f'https://api.github.com/repos/{w.REPO}/issues/11', html_url=ISSUE,
                          state='open', body='Original findings')
        self.archive = None
        self.artifact_sha = None
        self.dispatch_without_id = False
        self.qualification_head = HEAD
        self.issue_listing = []

    def registry(self, image, tag):
        return TARGET[0] if image == w.UI else TARGET[1]

    def call(self, repo, path, *, method='GET', data: Any = None, pages=False, raw=False, missing=False) -> Any:
        if method != 'GET':
            self.writes.append((repo, path, method, data))
        if path == 'releases/latest':
            return dict(tag_name=self.tag if repo == w.UPSTREAM else 'v0.1.3', draft=False, prerelease=False,
                        body=f'Immutable pin: `{self.installed_pin}`\n')
        if path.startswith('git/ref/heads/'):
            branch = path.removeprefix('git/ref/heads/')
            sha = (self.qualification_head if repo == w.REPO else MAIN) if branch == 'main' else self.head
            return dict(ref='refs/heads/'+branch, object=dict(type='commit', sha=sha)) if sha else None
        if path.startswith('contents/'+w.OVERLAY+'?ref='):
            return encoded(w.OVERLAY, self.text if path.endswith(MAIN) else self.committed)
        if path.startswith('contents/'+w.WORKFLOW_PATH):
            return encoded(w.WORKFLOW_PATH, '      qualification_correlation:\n')
        if path == DISPATCH:
            self.run = dict(id=RUN_ID, repository=dict(id=w.REPO_ID), head_repository=dict(id=w.REPO_ID),
                            workflow_id=w.WORKFLOW, path=w.WORKFLOW_PATH, event='workflow_dispatch',
                            head_branch='main', display_title=w.TITLE+data['inputs']['qualification_correlation'],
                            head_sha=self.qualification_head, run_attempt=1, status='in_progress', conclusion=None)
            if self.dispatch_without_id:
                raise w.WatchError('ambiguous response')
            return dict(workflow_run_id=RUN_ID)
        if path.startswith(f'actions/workflows/{w.WORKFLOW}/runs?'):
            return dict(workflow_runs=[self.run] if self.run else [])
        if path == f'actions/runs/{RUN_ID}':
            return self.run.copy()
        if path.startswith(f'actions/runs/{RUN_ID}/artifacts?'):
            if self.archive is None:
                return [dict(total_count=0, artifacts=[])]
            prefix = 'compatibility-qualification' if self.outcome == 'qualified' else 'compatibility-blocker'
            row = dict(name=f'{prefix}-{self.run["run_attempt"]}', expired=False, id=12,
                       size_in_bytes=len(self.archive), digest=self.artifact_sha,
                       workflow_run=dict(id=RUN_ID, repository_id=w.REPO_ID, head_sha=self.qualification_head))
            return [dict(total_count=1, artifacts=[row])]
        if path == 'actions/artifacts/12/zip' and raw:
            return self.archive
        if path == 'issues/11':
            return self.issue.copy()
        if path == 'issues?state=all&per_page=100':
            return [self.issue_listing]
        if path == 'issues/11/comments?per_page=100':
            return [self.comments]
        if path == 'issues/11/comments' and method == 'POST':
            row = dict(id=20, issue_url=self.issue['url'], **data)
            self.comments.append(row)
            return row
        if path == 'issues/comments/20':
            return self.comments[-1]
        if path.startswith('pulls?'):
            return [[self.pr] if self.pr else []]
        if path == 'git/refs':
            assert data == {'ref': 'refs/heads/'+BRANCH, 'sha': MAIN}
            assert self.head is None
            self.head = MAIN
            return {}
        if path == f'compare/{MAIN}...{CANDIDATE_COMMIT}':
            return dict(total_commits=1, files=[dict(filename=w.OVERLAY)])
        if path == 'pulls' and method == 'POST':
            assert data['base'] == 'main' and data['head'] == BRANCH
            self.pr = dict(number=7, state='open', html_url=PR, changed_files=1, draft=False,
                           head=dict(ref=BRANCH, sha=self.head, repo=dict(full_name=w.STACK)),
                           base=dict(ref='main', repo=dict(full_name=w.STACK)),
                           title=data['title'], body=data['body'])
            return self.pr
        if path == 'pulls/7':
            return self.pr.copy()
        raise AssertionError((repo, path, method, pages, missing))

    def commit_overlay(self, branch, expected_head, target, title):
        assert branch == BRANCH and expected_head == self.head == MAIN
        self.writes.append((w.STACK, w.OVERLAY, 'CAS', title))
        self.head = CANDIDATE_COMMIT
        self.committed = target
        return self.head

    def complete(self, outcome, **overrides):
        self.outcome = outcome
        self.run.update(status='completed', conclusion='success' if outcome == 'qualified' else 'failure')
        receipt = dict(schema=1, platform='linux/amd64', baseline=qualify.pair_record(BASE),
                       candidate=qualify.pair_record(TARGET))
        if outcome == 'qualified':
            receipt.update(kind='pair-upgrade', fresh_install='pass', retained_state='pass', cleanup='complete', recovery='pass')
            filename = 'qualification.json'
        else:
            receipt.update(check=outcome, version='0.14.0')
            filename = 'blocker.json'
        self.archive = zipped(filename, receipt | overrides)
        self.artifact_sha = 'sha256:'+hashlib.sha256(self.archive).hexdigest()


class WatchTests(unittest.TestCase):
    def setUp(self):
        path = self.enterContext(tempfile.TemporaryDirectory())
        self.ledger = Path(path)/'state.json'
        self.forge = Forge()

    def poll(self, dispatch=True, write=True):
        return w.poll(self.forge, self.ledger, dispatch=dispatch, write=write)

    def message(self, **options):
        value = self.poll(**options)
        assert value is not None
        return value

    def test_existing_0140_issue_adopted_and_same_evidence_not_posted_twice(self):
        self.poll()
        self.forge.complete('unsupported-version')
        self.assertIn(ISSUE, self.message())
        self.assertIsNone(self.poll())
        self.forge.run['run_attempt'] += 1
        self.assertIn(ISSUE, self.message())
        self.assertEqual([(x[0], x[1]) for x in self.forge.writes],
                         [(w.REPO, DISPATCH), (w.REPO, 'issues/11/comments')])
        self.assertIn('Runtime was not tested', self.forge.comments[0]['body'])
        self.assertEqual(self.forge.issue['body'], 'Original findings')

    def test_dry_result_can_be_published_once_later(self):
        self.assertIn('Would qualify', self.message(dispatch=False, write=False))
        self.assertFalse(self.forge.writes)
        self.poll(write=False)
        self.forge.complete('unsupported-version')
        self.assertIn(ISSUE, self.message(write=False))
        self.assertEqual(len(self.forge.writes), 1)
        self.assertIn(ISSUE, self.message())
        self.assertEqual(len(self.forge.writes), 2)

    def test_exact_qualification_opens_one_pr_and_preserves_surrounding_bytes(self):
        self.poll()
        self.forge.complete('qualified')
        self.assertIn(PR, self.message())
        self.forge.run['run_attempt'] += 1
        self.assertIn(PR, self.message())
        self.assertEqual([x[1] for x in self.forge.writes], [DISPATCH, 'git/refs', w.OVERLAY, 'pulls'])
        expected = (ORIGINAL.replace(BASE[0], TARGET[0]).replace(BASE[1], TARGET[1])
                    .replace('Open WebUI main build of the v0.13.4 commit (abc).', 'Open WebUI v0.14.0.')
                    .replace('Reverie v0.1.2', 'Reverie v0.1.3'))
        self.assertEqual(self.forge.committed, expected)
        self.assertFalse(self.forge.comments)

    def test_wrong_version_pair_missing_recovery_and_bad_archive_cannot_create_pr_or_issue(self):
        self.poll()
        for outcome, override in [('qualified', {'recovery': 'not-tested'}),
                                  ('qualified', {'baseline': qualify.pair_record(TARGET)}),
                                  ('unsupported-version', {'version': '0.14.1'}),
                                  ('infrastructure', {})]:
            self.forge.complete(outcome, **override)
            self.assertIn('qualification incomplete', self.message())
            self.forge.run['run_attempt'] += 1
        self.forge.complete('qualified')
        self.forge.artifact_sha = 'sha256:'+'0'*64
        self.assertIn('checksum', self.message())
        self.assertEqual(len(self.forge.writes), 1)

    def test_noop_and_registry_retag_refusal(self):
        self.forge.tag = 'v0.13.4'
        self.assertIsNone(self.poll())
        self.forge.installed_pin = BASE[1]
        self.forge.tag = 'v0.14.0'
        with self.assertRaisesRegex(w.WatchError, 'pin differs'):
            self.poll()
        self.assertFalse(self.forge.writes)

    def test_ambiguous_dispatch_is_reconciled_without_redispatch(self):
        self.forge.dispatch_without_id = True
        with self.assertRaisesRegex(w.WatchError, 'ambiguous'):
            self.poll()
        self.forge.complete('unsupported-version')
        self.assertIn(ISSUE, self.message())
        self.assertEqual([x[1] for x in self.forge.writes], [DISPATCH, 'issues/11/comments'])

    def test_unbound_run_cannot_do_anything(self):
        self.poll()
        self.forge.complete('qualified')
        for key, value in [('head_sha', MAIN), ('head_branch', BRANCH), ('workflow_id', 'wrong'),
                           ('display_title', w.TITLE+'0'*32), ('event', 'pull_request')]:
            good = self.forge.run[key]
            self.forge.run[key] = value
            with self.assertRaisesRegex(w.WatchError, 'run identity'):
                self.poll()
            self.forge.run[key] = good
        self.assertEqual(len(self.forge.writes), 1)

    def test_unexpected_stack_drift_fails_closed(self):
        plan = w.discover(self.forge)
        assert plan is not None
        self.forge.text += '# changed\n'
        with self.assertRaisesRegex(w.WatchError, 'overlay changed'):
            w.stack_pr(self.forge, plan, 'https://example.invalid/evidence', write=True)
        self.assertFalse(self.forge.writes)

    def test_unrelated_branch_not_overwritten(self):
        self.poll()
        self.forge.complete('qualified')
        self.forge.head = CANDIDATE_COMMIT
        self.forge.committed = ORIGINAL+'# concurrent change\n'
        with self.assertRaisesRegex(w.WatchError, 'no automatic overwrite'):
            self.poll()
        self.assertEqual(len(self.forge.writes), 1)

    def test_overlay_duplicate_and_branch_main_rejected(self):
        with self.assertRaisesRegex(w.WatchError, 'duplicate'):
            w.overlay_pins(ORIGINAL.replace('    environment:', '    image: surprise\n    environment:'))
        with patch.object(w.GitHub, 'request') as remote:
            with self.assertRaisesRegex(w.WatchError, 'compare-and-swap target'):
                w.GitHub().commit_overlay('main', MAIN, ORIGINAL, 'not allowed')
            remote.assert_not_called()

    def test_mismatch_refused_without_matching_report_identity(self):
        for actual, expected in [(None, ValueError), ('0.14.0', qualify.Blocked)]:
            report = dict(platform='linux/amd64', ui=TARGET[0], adapter=TARGET[1], status='incompatible',
                          check='unsupported-version', upgrade='not-tested', cleanup='scoped-compose-down-completed',
                          bootstrap=dict(status='incompatible', check='unsupported-version', version=actual))
            with patch.object(qualify, 'run', return_value=report):
                with self.assertRaises(expected) as ctx:
                    qualify.qualify(BASE, TARGET, Path('/synthetic'))
                self.assertIs(type(ctx.exception), expected)
