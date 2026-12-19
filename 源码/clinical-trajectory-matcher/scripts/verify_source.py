"""Read and validate the configured MySQL source without changing the source table."""

import argparse
import json
from pathlib import Path

from clinical_matcher.config import Settings
from clinical_matcher.ingest import MySQLSource


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--patients', type=int, default=6000)
    parser.add_argument('--offset', type=int, default=0)
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()

    source = MySQLSource(Settings.load())
    profile = source.profile()
    if not profile.get('available'):
        raise SystemExit(profile.get('reason', '源表不可用'))
    rows, report = source.read(args.patients, 100000, args.offset, True)
    result = {
        'profile': profile,
        'read_report': report,
        'scope': '只读检查源表、状态与可投影日期病程；不会写源表、不会调用模型。',
    }
    body = json.dumps(result, ensure_ascii=False, indent=2)
    if args.output:
        args.output.write_text(body + '\n')
    print(body)


if __name__ == '__main__':
    main()
