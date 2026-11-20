"""Publish and verify a reviewed private classification candidate batch locally."""
from __future__ import annotations

import argparse
import hashlib
import json
from collections import Counter
from pathlib import Path

import yaml
from sqlalchemy import select
from sqlalchemy.orm import Session

from oa_knowledge.archive_classification import CLASSIFIER_REVISION
from oa_knowledge.config import load_settings
from oa_knowledge.db.engine import create_db_engine
from oa_knowledge.db.models import ArchivedFile, ClassificationDecision, OAItem, OAManifestItem, TitleScreeningOverride
from oa_knowledge.source_library import classify_library_item, publish_library_index, source_directory
from oa_knowledge.source_markdown.service import _active_artifact, publish_active_artifact
from oa_knowledge.source_roles import MARKDOWN_SOURCE_ROLES


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--candidates-json', type=Path, required=True)
    parser.add_argument('--report', type=Path, required=True)
    args = parser.parse_args()
    candidates = json.loads(args.candidates_json.read_text(encoding='utf8'))
    if not isinstance(candidates, list) or not all(isinstance(v, dict) and isinstance(v.get('key'), str) and isinstance(v.get('result'), dict) for v in candidates):
        raise ValueError('Expected private candidates with textual keys and result objects')
    settings = load_settings(Path(__file__).resolve().parents[1] / 'config.yaml')
    engine = create_db_engine(settings.database_path)
    counts, issues, unavailable = Counter(), [], []
    try:
        for number, candidate in enumerate(candidates, 1):
            key = candidate['key']
            try:
                with Session(engine) as db:
                    db.connection().exec_driver_sql('BEGIN IMMEDIATE')
                    if (db.scalar(select(TitleScreeningOverride.id).where(TitleScreeningOverride.oa_item_key == key))
                            or db.scalar(select(ClassificationDecision.id).where(ClassificationDecision.oa_item_key == key,
                                ClassificationDecision.is_current.is_(True), ClassificationDecision.manual_locked.is_(True)))):
                        counts['manual_skipped'] += 1
                        continue
                    row = db.scalar(select(OAManifestItem).where(OAManifestItem.oa_item_key == key))
                    decision = classify_library_item(db, settings, row)
                    fields = ('archive_category_id', 'archive_organization', 'archive_agency', 'archive_series')
                    if decision.get('needs_review', True) or any(decision.get(f) != candidate['result'].get(f) for f in fields):
                        issues.append({'key': key, 'issue': 'new_evidence_changes_decision'})
                        db.rollback()
                        continue
                    item = db.scalar(select(OAItem).where(OAItem.oa_item_key == key))
                    if item is None:
                        counts['no_archived_item'] += 1
                        db.commit()
                        continue
                    directory = (settings.markdown_root / source_directory(decision)).resolve()
                    files = db.scalars(select(ArchivedFile).where(
                        ArchivedFile.oa_item_id == item.id, ArchivedFile.download_status == 'verified',
                        ArchivedFile.file_role.in_(MARKDOWN_SOURCE_ROLES)))
                    for source in files:
                        if _active_artifact(db, source) is None:
                            unavailable.append({'key': key, 'file_id': source.id, 'issue': 'no_active_artifact'})
                            continue
                        record = publish_active_artifact(db, settings, source.id, library_decision=decision)
                        path = settings.workspace_root / record.markdown_relpath
                        raw = path.read_bytes()
                        header = yaml.safe_load(raw.decode('utf8').split('\n---\n', 1)[0].removeprefix('---\n'))
                        if (record.status != 'success' or hashlib.sha256(raw).hexdigest() != record.markdown_sha256
                                or not path.resolve().is_relative_to(directory)
                                or header.get('library_revision') != CLASSIFIER_REVISION
                                or header.get('library_implementation_sha256') != decision.get('library_implementation_sha256')
                                or any(header.get(f) != decision.get(f) for f in (*fields, 'needs_review'))):
                            issues.append({'key': key, 'file_id': source.id, 'issue': 'export_verification_failed'})
                        else:
                            counts['exports_verified'] += 1
                    publish_library_index(db, settings, item, row, decision)
                    db.commit()
                    counts['items_refreshed'] += 1
            except Exception as exc:
                # Private local report only; stdout remains aggregate counts.
                issues.append({'key': key, 'issue': type(exc).__name__, 'error_detail': str(exc)[:3000]})
            if number % 25 == 0:
                print(json.dumps({'processed': number, 'counts': dict(counts), 'issues': len(issues)}), flush=True)
    finally:
        engine.dispose()
    report = {'revision': CLASSIFIER_REVISION, 'counts': dict(counts), 'issues': issues, 'unavailable_sources': unavailable}
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf8')
    print(json.dumps({'counts': dict(counts), 'issues': len(issues), 'unavailable_sources': len(unavailable)}))
    return int(bool(issues))


if __name__ == '__main__':
    raise SystemExit(main())
