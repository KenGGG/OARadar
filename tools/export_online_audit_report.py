"""Export confidential audit evidence and a repair worklist to ignored data/reports."""
import argparse
from pathlib import Path

from oa_knowledge.ops.online_audit_report import export_online_audit_report


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--output-directory', type=Path)
    args = parser.parse_args()
    export_online_audit_report(Path(__file__).resolve().parents[1] / 'config.yaml', args.output_directory)


if __name__ == '__main__':
    main()
