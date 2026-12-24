"""Local code fingerprints for cache identity and safe worker reloads."""
from dataclasses import dataclass
from functools import lru_cache
import hashlib
from pathlib import Path
from time import monotonic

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
    """Reuse unchanged package hashes and periodically catch metadata-preserving edits."""
    files = []
    for path in sorted(PACKAGE.rglob('*.py')):
        metadata = path.stat()
        files.append((path, metadata.st_size, metadata.st_mtime_ns, metadata.st_ctime_ns))
    return _package_digest(PACKAGE, tuple(files), int(monotonic() // 300))


@lru_cache(maxsize=1)
def _package_digest(root, files, _interval):
    return fingerprint(root, (record[0] for record in files))


def classifier_fingerprint() -> str:
    names = ('archive_classification.py', 'archive_patterns.py', 'source_evidence.py', 'source_header_evidence.py',
             'markdown_classification.py', 'source_markdown/service.py', 'source_markdown/image_assets.py',
             'markdown_export/publisher.py', 'classification/regional.py', 'classification/document_layout.py',
             'classification/private_config.py', 'classification/schemas.py', 'code_revision.py')
    paths = [PACKAGE / name for name in names]
    package_dir = PACKAGE / 'source_library'
    if package_dir.is_dir():
        paths.extend(sorted(p for p in package_dir.glob('*.py')))
    else:
        paths.append(PACKAGE / 'source_library.py')
    return fingerprint(PACKAGE, paths)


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
