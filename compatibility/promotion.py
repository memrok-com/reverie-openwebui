"""Read-only qualification of a pinned deployment pair; never promotes it."""
import argparse
import json
import re
from pathlib import Path

from .intake import JOURNEY
from .pilot import image_pair, run


def pair_record(pair):
    return dict(ui=pair[0], adapter=pair[1])


class Blocked(ValueError):
    def __init__(self, baseline, candidate, check, version=None):
        super().__init__(check)
        self.receipt = {'schema': 1, 'platform': 'linux/amd64', 'baseline': pair_record(baseline),
                        'candidate': pair_record(candidate), 'check': check, 'version': version}


def qualify(baseline, candidate, directory):
    def bound(report):
        return (report.get('cleanup') == 'scoped-compose-down-completed'
                and report.get('platform') == 'linux/amd64'
                and (report.get('ui'), report.get('adapter')) == candidate)

    def require(phase, report, upgrade):
        if not (bound(report) and report.get('status') == 'tested/pass' and report.get('upgrade') == upgrade):
            raise ValueError(f"{phase}: {report.get('status')} / {report.get('check')} / {report.get('cleanup')}")

    fresh = run(directory/'fresh', *candidate)
    bootstrap = fresh.get('bootstrap') or {}
    version = bootstrap.get('version')
    if (bound(fresh) and fresh.get('status') == 'incompatible'
            and fresh.get('check') == 'unsupported-version' and fresh.get('upgrade') == 'not-tested'
            and bootstrap.get('status') == 'incompatible' and bootstrap.get('check') == 'unsupported-version'
            and isinstance(version, str) and re.fullmatch(r'[0-9]+\.[0-9]+\.[0-9]+', version)):
        raise Blocked(baseline, candidate, 'unsupported-version', version)
    check = fresh.get('check')
    if bound(fresh) and fresh.get('status') == 'incompatible' and check in JOURNEY:
        # A browser regression needs repeat evidence and a healthy starting
        # pair. Do not equate timeouts or failed setup with incompatibility.
        repeat = run(directory/'repeat', *candidate)
        control = run(directory/'control', *baseline)
        if (bound(repeat) and repeat.get('status') == 'incompatible' and repeat.get('check') == check
                and fresh.get('project') and repeat.get('project') and fresh['project'] != repeat['project']
                and (control.get('ui'), control.get('adapter')) == baseline
                and control.get('platform') == 'linux/amd64' and control.get('status') == 'tested/pass'
                and control.get('cleanup') == 'scoped-compose-down-completed'):
            raise Blocked(baseline, candidate, check)
    require('fresh install', fresh, 'not-tested')
    upgrade = run(directory/'upgrade', *candidate, starting=baseline, prove_recovery=True)
    if (upgrade.get('from_ui'), upgrade.get('from_adapter')) != baseline:
        raise ValueError('retained state: unexpected starting pair')
    if (bound(upgrade) and upgrade.get('status') == 'incompatible'
            and upgrade.get('check') == 'persisted-native-bundle-differs'):
        raise Blocked(baseline, candidate, 'persisted-native-bundle-differs')
    require('retained state', upgrade, 'tested/pass')
    return {'schema': 1, 'platform': 'linux/amd64',
            'kind': 'baseline-recreation' if baseline == candidate else 'pair-upgrade',
            'baseline': pair_record(baseline), 'candidate': pair_record(candidate),
            'fresh_install': 'pass', 'retained_state': 'pass', 'cleanup': 'complete',
            'recovery': 'pass' if (upgrade.get('restore') or {}).get('status') == 'tested/pass' else 'not-tested'}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for flag in ('from-ui', 'from-adapter', 'to-ui', 'to-adapter'):
        parser.add_argument('--' + flag, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--validate-only', action='store_true')
    args = parser.parse_args()
    try:
        baseline = image_pair(args.from_ui, args.from_adapter)
        candidate = image_pair(args.to_ui, args.to_adapter)
        if args.validate_only:
            return
        args.output.mkdir(parents=True, exist_ok=False)
        receipt = qualify(baseline, candidate, args.output)
    except Blocked as error:
        (args.output/'blocker.json').write_text(json.dumps(error.receipt, sort_keys=True) + '\n')
        parser.exit(1, str(error) + '\n')
    except ValueError as error:
        parser.error(str(error))
    encoded = json.dumps(receipt, sort_keys=True) + '\n'
    (args.output/'qualification.json').write_text(encoded)
    print(encoded, end='')


if __name__ == '__main__':
    main()
