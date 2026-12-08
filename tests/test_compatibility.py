"""Offline checks for the report-only pilot; these do not execute Docker."""
import copy
import hashlib
import json
import sys
import unittest
from unittest.mock import MagicMock, Mock, call, patch

import install
from compatibility import inside, pilot


def evidence():
    return {'chats': {
        'ordinary': {'chat': 'ordinary', 'reply': 'o', 'completed': True, 'folder': None, 'record': False},
        'source': {'chat': 'source', 'reply': 's', 'completed': True, 'folder': 'folder',
                   'record': True, 'published': True, 'at': 1717200000000,
                   'memorySources': [], 'reflectionHash': 'saved-source-hash'},
        'later': {'chat': 'later', 'reply': 'l', 'completed': True, 'folder': 'folder',
                  'record': True, 'at': 1719792000000, 'memorySources': ['source']}},
        'fixture': [{'kind': 'reply', 'promptHash': hashlib.sha256(prompt.encode()).hexdigest(),
                     'hasCompassRecall': key == 'later', 'hasUncertainRecall': key == 'later',
                     'hasInspectorCopy': False} for key, prompt in pilot.PROMPTS.items()] + [
                         {'kind': 'reflection', 'sourceHash': 'saved-source-hash',
                          'messageIds': ['m1', 'm2'], 'reasoningOffRequested': True}]}


class PilotTests(unittest.TestCase):
    def test_release_policy_distinguishes_legacy_refusal_from_functional_probe(self):
        legacy = {'open_webui': '0.13.4'}
        functional = dict(legacy, open_webui_policy='functional')
        for package, version, status, check in (
            (legacy, {'version': '0.13.4'}, 'ready', None),
            (legacy, {'version': '0.14.0'}, 'incompatible', 'unsupported-version'),
            (functional, {'version': '0.14.0'}, 'ready', None),
            (functional, {}, 'indeterminate', 'host-version-unavailable'),
            (dict(legacy, open_webui_policy='unknown'), {'version': '0.14.0'},
             'indeterminate', 'unknown-installer-policy'),
        ):
            with self.subTest(package=package, version=version):
                installer = Mock()
                installer.bundle.return_value = package
                installer.reported_version.side_effect = install.reported_version
                responses = [version, {}, {'role': 'admin', 'token': 'admin-session'},
                             {}, {'role': 'user', 'id': 'synthetic-player'}, {'id': 'synthetic-companion'}]
                with patch.dict(sys.modules, {'install': installer}), patch.object(sys, 'path', sys.path[:]), \
                        patch.object(inside, 'api', side_effect=responses) as api:
                    result = inside.bootstrap()
                self.assertEqual((result['status'], result.get('check')), (status, check))
                if status == 'ready':
                    installer.apply.assert_called_once()
                else:
                    installer.apply.assert_not_called()
                    api.assert_called_once_with('/api/version')

    def test_collector_reads_normalized_chat_history_through_owner_api(self):
        history = {'messages': {
            'u': {'id': 'u', 'role': 'user', 'content': inside.PROMPTS['source']},
            'a': {'id': 'a', 'role': 'assistant', 'parentId': 'u', 'done': True, 'content': 'Fixture reply'},
        }}
        response = {'id': 'chat', 'user_id': 'player', 'folder_id': 'folder', 'chat': {'history': history}}
        connection = MagicMock()
        connection.__enter__.return_value = connection
        connection.execute.side_effect = [[('chat', 'a', '{"at":42}')], [('chat', 'a')]]

        def open_provenance(filename, *, uri):
            self.assertEqual(filename, 'file:/app/backend/data/reverie.sqlite?mode=ro')
            self.assertTrue(uri)
            return connection

        fixture = MagicMock()
        fixture.__enter__.return_value.read.return_value = b'[]'
        with patch.object(inside, 'api', side_effect=[
                {'id': 'player', 'role': 'user', 'token': 'synthetic'}, [{'id': 'chat'}], response]) as request, \
                patch.object(inside.sqlite3, 'connect', side_effect=open_provenance), \
                patch.object(inside, 'urlopen', return_value=fixture):
            source = inside.collect()['chats']['source']
        self.assertEqual(request.call_args_list[1:], [
            call('/api/v1/chats/?page=1&include_folders=true&include_pinned=true', token='synthetic'),
            call('/api/v1/chats/chat', token='synthetic'),
        ])
        self.assertEqual((source['chat'], source['reply'], source['folder']), ('chat', 'a', 'folder'))
        self.assertTrue(source['completed'] and source['record'] and source['published'])

    def test_collector_rejects_chat_identity_mismatch_before_provenance_read(self):
        with patch.object(inside, 'api', side_effect=[
                {'id': 'player', 'role': 'user', 'token': 'synthetic'}, [{'id': 'chat'}],
                {'id': 'chat', 'user_id': 'other'}]), patch.object(inside.sqlite3, 'connect') as connect:
            with self.assertRaisesRegex(ValueError, 'synthetic-chat-identity'):
                inside.collect()
        connect.assert_not_called()

    def test_bootstrap_grants_player_read_on_stock_base_model_before_install(self):
        installer = Mock()
        installer.bundle.return_value = {'open_webui': '0.13.4'}
        timeline = Mock()
        timeline.attach_mock(installer.apply, 'install')
        timeline.api.side_effect = [
            {'version': '0.13.4'}, {}, {'role': 'admin', 'token': 'admin-session'},
            {}, {'role': 'user', 'id': 'synthetic-player'}, {'id': 'synthetic-companion'},
        ]
        with patch.dict(sys.modules, {'install': installer}), patch.object(sys, 'path', sys.path[:]), \
                patch.object(inside, 'api', timeline.api):
            self.assertEqual(inside.bootstrap()['status'], 'ready')
        registration, installation = timeline.mock_calls[-2:]
        self.assertEqual(registration.args[0], '/api/v1/models/create')
        self.assertEqual(registration.args[2], 'admin-session')
        model = registration.args[1]
        self.assertEqual(model['id'], 'synthetic-companion')
        self.assertIsNone(model.get('base_model_id'))
        self.assertEqual(model['access_grants'], [
            {'principal_type': 'user', 'principal_id': 'synthetic-player', 'permission': 'read'},
        ])
        self.assertEqual(installation[0], 'install')

    def test_complete_evidence_passes(self):
        self.assertEqual(pilot.evaluate(evidence())[0], 'tested/pass')

    def test_missing_evidence_never_passes(self):
        baseline = evidence()
        for key in baseline['chats']:
            value = copy.deepcopy(baseline)
            del value['chats'][key]
            self.assertEqual(pilot.evaluate(value)[0], 'indeterminate')
        for field in ('published', 'record', 'reflectionHash'):
            value = copy.deepcopy(baseline)
            del value['chats']['source'][field]
            self.assertEqual(pilot.evaluate(value)[0], 'indeterminate')
        for index in range(len(baseline['fixture'])):
            value = copy.deepcopy(baseline)
            del value['fixture'][index]
            self.assertEqual(pilot.evaluate(value)[0], 'indeterminate')

    def test_provider_reply_alone_cannot_establish_saved_completion(self):
        value = evidence()
        value['chats']['later']['completed'] = False
        self.assertEqual(pilot.evaluate(value)[0], 'indeterminate')

    def test_wrong_date_or_folder_is_incomplete_test(self):
        for field, wrong in (('at', 0), ('folder', 'other')):
            value = evidence()
            value['chats']['later'][field] = wrong
            self.assertEqual(pilot.evaluate(value)[0], 'indeterminate')

    def test_bound_completed_recall_mismatch_is_incompatible(self):
        for change in ('missing-memory', 'missing-provider-recall', 'missing-uncertainty', 'inspector-leaked'):
            value = evidence()
            if change == 'missing-memory':
                value['chats']['later']['memorySources'] = []
            elif change == 'missing-provider-recall':
                value['fixture'][2]['hasCompassRecall'] = False
            elif change == 'missing-uncertainty':
                value['fixture'][2]['hasUncertainRecall'] = False
            else:
                value['fixture'][2]['hasInspectorCopy'] = True
            self.assertEqual(pilot.evaluate(value)[0], 'incompatible', change)

    def test_ordinary_contamination_is_incompatible(self):
        value = evidence()
        value['fixture'][0]['hasCompassRecall'] = True
        self.assertEqual(pilot.evaluate(value)[0], 'incompatible')

    def test_reflection_from_other_branch_does_not_count(self):
        for key, wrong in (('sourceHash', 'other'), ('messageIds', ['m1']), ('reasoningOffRequested', False)):
            value = evidence()
            value['fixture'][-1][key] = wrong
            self.assertEqual(pilot.evaluate(value)[0], 'indeterminate')

    def test_manifest_has_only_scoped_resources_and_pinned_artifacts(self):
        manifest = pilot.compose()
        self.assertEqual(manifest['volumes'], {'ui_data': {}, 'engine_data': {}})
        self.assertEqual(manifest['networks'], {'private': {'internal': True}})
        for service in manifest['services'].values():
            self.assertEqual(service['platform'], 'linux/amd64')
            self.assertIn(service['image'], (pilot.UI, pilot.ADAPTER))
            self.assertEqual(service['pull_policy'], 'never')
            self.assertEqual(service['networks'], ['private'])
            self.assertNotIn('build', service)
            self.assertNotIn('env_file', service)
            self.assertNotIn('docker.sock', json.dumps(service))
            self.assertNotIn('container_name', service)
            self.assertNotIn('privileged', service)
            self.assertNotIn('ports', service)
        self.assertEqual(manifest['services']['adapter']['volumes'], ['engine_data:/data'])

    def test_browser_url_is_bound_to_the_disposable_ui_network(self):
        key = 'reverie-pilot-test_private'
        metadata = {'NetworkSettings': {'Networks': {key: {'IPAddress': '172.18.0.4'}}}}
        self.assertEqual(pilot.ui_url(metadata, 'reverie-pilot-test'), 'http://172.18.0.4:8080')
        for address in ('', '8.8.8.8', '127.0.0.1', '172.18.0.4/path'):
            metadata['NetworkSettings']['Networks'][key]['IPAddress'] = address
            with self.assertRaises(ValueError):
                pilot.ui_url(metadata, 'reverie-pilot-test')
        with self.assertRaises(ValueError):
            pilot.ui_url(metadata, 'a-different-project')

    def test_docker_environment_does_not_inherit_host_secrets(self):
        from pathlib import Path
        docker = pilot.Docker(Path('/tmp/empty-config'), 'project', Path('/tmp/compose.json'))
        self.assertEqual(set(docker.env), {'PATH', 'HOME'})
        self.assertEqual(docker.base[1:], ['--config', '/tmp/empty-config', '--context', 'default'])


if __name__ == '__main__':
    unittest.main()
