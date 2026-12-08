"""Upgrade evidence must refer to the source retained from the starting pair."""
import copy
import hashlib
import unittest
from pathlib import Path
from unittest.mock import patch

from compatibility import pilot
from test_compatibility import evidence


class PromotionTests(unittest.TestCase):
    def test_explicit_pair_selects_both_exact_repositories(self):
        ui, adapter = 'sha256:' + 'a' * 64, 'sha256:' + 'b' * 64
        manifest = pilot.compose(*pilot.image_pair(ui, adapter))
        self.assertEqual(manifest['services']['ui']['image'], 'ghcr.io/open-webui/open-webui@' + ui)
        self.assertEqual(manifest['services']['adapter']['image'], 'ghcr.io/memrok-com/reverie-openwebui@' + adapter)
        for malformed in ('latest', adapter.upper(), adapter + '\n', 'example.invalid/a@' + adapter):
            with self.assertRaises(ValueError):
                pilot.image_pair(ui, malformed)

    def test_upgrade_requires_exact_old_source_and_new_reply_from_retained_memory(self):
        before = evidence()
        after = copy.deepcopy(before)
        after['chats']['later']['at'] = 1719878400000
        for i, key in enumerate(('ordinary', 'later')):
            after['chats'][key]['chat'] += '-new'
            after['fixture'][0 if i == 0 else 2]['promptHash'] = hashlib.sha256(
                pilot.UPGRADE_PROMPTS[key].encode()).hexdigest()
        self.assertEqual(pilot.evaluate_upgrade(before, after)[0], 'tested/pass')
        same_day = copy.deepcopy(after)
        same_day['chats']['later']['at'] = before['chats']['later']['at']
        self.assertEqual(pilot.evaluate_upgrade(before, same_day), ('indeterminate', 'wrong-folder-or-story-dates'))
        for where, key, wrong in [('source', 'reply', 'different'), ('source', 'published', False),
                                  ('later', 'chat', 'later'), ('ordinary', 'chat', 'ordinary'),
                                  ('later', 'memorySources', [])]:
            changed = copy.deepcopy(after)
            changed['chats'][where][key] = wrong
            self.assertNotEqual(pilot.evaluate_upgrade(before, changed)[0], 'tested/pass')

    def test_a_failed_or_unclean_run_cannot_issue_a_receipt(self):
        from compatibility import promotion
        base = pilot.image_pair('sha256:' + 'a'*64, 'sha256:' + 'b'*64)
        target = pilot.image_pair('sha256:' + 'c'*64, 'sha256:' + 'd'*64)
        good = {'ui': target[0], 'adapter': target[1], 'platform': 'linux/amd64',
                'status': 'tested/pass', 'cleanup': 'scoped-compose-down-completed',
                'upgrade': 'not-tested'}
        upgrade = dict(good, upgrade='tested/pass', from_ui=base[0], from_adapter=base[1])
        with patch.object(promotion, 'run', side_effect=[good, upgrade]) as run:
            receipt = promotion.qualify(base, target, Path('/synthetic'))
            self.assertEqual(receipt['baseline'], dict(ui=base[0], adapter=base[1]))
            self.assertEqual(receipt['candidate'], dict(ui=target[0], adapter=target[1]))
            self.assertEqual(run.call_args_list[1].kwargs['starting'], base)
            self.assertIs(run.call_args_list[1].kwargs['prove_recovery'], True)
            self.assertEqual(receipt['recovery'], 'not-tested')
        recovered = dict(upgrade, restore={'status': 'tested/pass'})
        with patch.object(promotion, 'run', side_effect=[good, recovered]):
            self.assertEqual(promotion.qualify(base, target, Path('/synthetic'))['recovery'], 'pass')
        changed_bundle = dict(upgrade, status='incompatible', check='persisted-native-bundle-differs')
        with patch.object(promotion, 'run', side_effect=[good, changed_bundle]):
            with self.assertRaises(promotion.Blocked) as blocked:
                promotion.qualify(base, target, Path('/synthetic'))
            self.assertEqual(blocked.exception.receipt['check'], 'persisted-native-bundle-differs')
        for bad in (dict(upgrade, cleanup='failed'), dict(upgrade, from_ui=target[0]),
                    dict(upgrade, upgrade='not-tested'), dict(upgrade, status='incompatible')):
            with patch.object(promotion, 'run', side_effect=[good, bad]):
                with self.assertRaises(ValueError):
                    promotion.qualify(base, target, Path('/synthetic'))

    def test_journey_blocker_needs_independent_repeat_and_matching_healthy_control(self):
        from compatibility import promotion
        base = pilot.image_pair('sha256:' + 'a'*64, 'sha256:' + 'b'*64)
        target = pilot.image_pair('sha256:' + 'c'*64, 'sha256:' + 'd'*64)
        point = 'published-memory-not-recalled'
        first = {'ui': target[0], 'adapter': target[1], 'platform': 'linux/amd64',
                 'status': 'incompatible', 'check': point, 'project': 'first',
                 'cleanup': 'scoped-compose-down-completed', 'upgrade': 'not-tested'}
        repeat = dict(first, project='repeat')
        control = dict(first, ui=base[0], adapter=base[1], status='tested/pass', project='control')
        with patch.object(promotion, 'run', side_effect=[first, repeat, control]):
            with self.assertRaises(promotion.Blocked) as blocked:
                promotion.qualify(base, target, Path('/synthetic'))
            self.assertEqual(blocked.exception.receipt['check'], point)
        for repeated, controlled in ((first, control), (dict(repeat, check='recall-context-contract'), control),
                                     (repeat, dict(control, status='indeterminate')), (repeat, first)):
            with patch.object(promotion, 'run', side_effect=[first, repeated, controlled]):
                with self.assertRaisesRegex(ValueError, 'fresh install:') as incomplete:
                    promotion.qualify(base, target, Path('/synthetic'))
                self.assertNotIsInstance(incomplete.exception, promotion.Blocked)
