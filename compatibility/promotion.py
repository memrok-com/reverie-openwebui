"""Read-only qualification of a pinned deployment pair; never promotes it."""
import argparse
import json
from pathlib import Path

from .pilot import image_pair, run


def qualify(baseline, candidate, directory):
    def require(phase, report, upgrade):
        if (report.get('status') != 'tested/pass'
                or report.get('upgrade') != upgrade
                or report.get('cleanup') != 'scoped-compose-down-completed'
                or report.get('platform') != 'linux/amd64'
                or (report.get('ui'), report.get('adapter')) != candidate):
            raise ValueError(f"{phase}: {report.get('status')} / {report.get('check')} / {report.get('cleanup')}")

    fresh = run(directory/'fresh', *candidate)
    require('fresh install', fresh, 'not-tested')
    upgrade = run(directory/'upgrade', *candidate, starting=baseline)
    require('retained state', upgrade, 'tested/pass')
    if (upgrade.get('from_ui'), upgrade.get('from_adapter')) != baseline:
        raise ValueError('retained state: unexpected starting pair')
    return {'schema': 1, 'platform': 'linux/amd64',
            'kind': 'baseline-recreation' if baseline == candidate else 'pair-upgrade',
            'baseline': dict(ui=baseline[0], adapter=baseline[1]),
            'candidate': dict(ui=candidate[0], adapter=candidate[1]),
            'fresh_install': 'pass', 'retained_state': 'pass', 'cleanup': 'complete'}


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
    except ValueError as error:
        parser.error(str(error))
    encoded = json.dumps(receipt, sort_keys=True) + '\n'
    (args.output/'qualification.json').write_text(encoded)
    print(encoded, end='')


if __name__ == '__main__':
    main()
