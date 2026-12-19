"""Thin wrapper: score the 50-patient experiment with the repaired scorer.

Keeps run_trajectory3_pilot untouched and binds this experiment's runner script
into the frozen code-hash set.
"""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import run_trajectory3_pilot as pilot
import run_trajectory50_experiment as r50
import score_trajectory_experiment as scorer

# The scoring run must bind the 50-case runner as well as the frozen shared code.
pilot.code_hashes = r50.code_hashes

EXPERIMENT = r50.OUT
DEFAULT_OUT = r50.ROOT / 'data/experiments/trajectory50_scoring_20261012_v1'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('stage', choices=['run', 'report'])
    parser.add_argument('--experiment-dir', type=Path, default=EXPERIMENT)
    parser.add_argument('--output-dir', type=Path, default=DEFAULT_OUT)
    args = parser.parse_args()
    if args.experiment_dir.resolve() == args.output_dir.resolve():
        raise ValueError('SCORING_OUTPUT_MUST_BE_SEPARATE')
    if args.stage == 'run':
        import asyncio
        asyncio.run(scorer.run(args.experiment_dir, args.output_dir))
    else:
        scorer.report(args.experiment_dir, args.output_dir)


if __name__ == '__main__':
    main()
