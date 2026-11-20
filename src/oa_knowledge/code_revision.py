"""Local code fingerprints for cache identity and safe worker reloads."""
from dataclasses import dataclass
import hashlib
from pathlib import Path

PACKAGE = Path(__file__).resolve().parent


def fingerprint(root: Path, paths) -> str:
    digest = hashlib.sha256()
    for path in sorted(paths):
        digest.update(path.relative_to(root).as_posix().encode())
        digest.update(b'\0')
        digest.update(path.read_bytes())
        digest.update(b'\0')
    return digest.hexdigest()


def package_fingerprint() -> str:
    return fingerprint(PACKAGE, PACKAGE.rglob('*.py'))


def classifier_fingerprint() -> str:
    names = ('archive_classification.py', 'archive_patterns.py', 'source_library.py', 'source_evidence.py', 'source_header_evidence.py',
             'markdown_classification.py', 'source_markdown/service.py', 'source_markdown/image_assets.py',
             'markdown_export/publisher.py', 'code_revision.py')
    return fingerprint(PACKAGE, [PACKAGE / name for name in names])


@dataclass
class CodeChangeMonitor:
    loaded: str
    settle_seconds: float = 2.0
    pending: str | None = None
    pending_since: float = 0.0

    def ready(self, observed: str, now: float) -> bool:
        if observed == self.loaded:
            self.pending = None
            return False
        if observed != self.pending:
            self.pending, self.pending_since = observed, now
            return False
        return now - self.pending_since >= self.settle_seconds
