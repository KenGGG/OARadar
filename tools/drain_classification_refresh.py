"""Bounded fresh-code drain for local classification refresh delivery only."""
import argparse
from pathlib import Path

from oa_knowledge.ops.classification_refresh import drain_classification_refresh


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--limit', type=int, default=25)
    args = parser.parse_args()
    drain_classification_refresh(Path('config.yaml').resolve(), args.limit)


if __name__ == '__main__':
    main()
