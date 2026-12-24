"""Read-only, local audit of alternate attachment views; no OA traffic."""
from pathlib import Path

from oa_knowledge.ops.attachment_duplicates import audit_attachment_duplicates


def main():
    audit_attachment_duplicates(Path('config.yaml'))


if __name__ == '__main__':
    main()
