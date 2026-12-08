"""Fail closed at each boundary of synthetic volume recovery."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from compatibility import recovery


PROJECT = 'reverie-pilot-' + '1' * 32
VOLUME = PROJECT + '_ui_data'


class RecoveryTests(unittest.TestCase):
    def test_scoped_volume_is_copied_with_bounded_archive_and_distinct_steps(self):
        docker, mark = Mock(), Mock()
        labels = {'com.docker.compose.project': PROJECT, 'com.docker.compose.volume': 'ui_data'}
        metadata = json.dumps([{'Name': VOLUME, 'Labels': labels}]).encode()
        with TemporaryDirectory() as name:
            directory = Path(name)
            archive = directory / 'ui_data.tar'

            def run(args):
                if args[:2] == ['volume', 'inspect']:
                    self.assertEqual(args[2], VOLUME)
                    return metadata
                self.assertEqual(args[0], 'run')
                self.assertIn('fsize=536870912:536870912', args)
                self.assertIn('type=volume,source=' + VOLUME + ',destination=/snapshot,volume-nocopy,readonly', args)
                self.assertEqual(args[-3:], ['-cpf', '/archive/ui_data.tar', '.'])
                archive.write_bytes(b'synthetic archive')
                return b''

            docker.run.side_effect = run
            recovery.copy_volume(docker, PROJECT, 'ui_data', 'pinned-helper', directory, mark)
            self.assertEqual([call.args[0] for call in mark.call_args_list], [
                'checkpoint-inspect-ui_data', 'checkpoint-tar-ui_data', 'checkpoint-size-ui_data'])

    def test_restore_refuses_missing_archive_and_unlabelled_volume_before_helper(self):
        docker, mark = Mock(), Mock()
        with TemporaryDirectory() as name:
            directory = Path(name)
            self.assertRaises(ValueError, recovery.copy_volume, docker, PROJECT, 'ui_data',
                              'pinned-helper', directory, mark, restore=True)
            docker.run.assert_not_called()
            docker.run.return_value = json.dumps([{'Name': VOLUME, 'Labels': {}}]).encode()
            self.assertRaises(ValueError, recovery.copy_volume, docker, PROJECT, 'ui_data',
                              'pinned-helper', directory, mark)
            docker.run.assert_called_once_with(['volume', 'inspect', VOLUME])
