"""Run production source classification on a private SQLite backup only."""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from oa_knowledge.config import load_settings
from oa_knowledge.archive_classification import CLASSIFIER_REVISION, library_result_priority
from oa_knowledge.db.models import ArchiveClassificationPlan, ArchiveClassificationResult, OAManifestItem, ClassificationDecision, TitleScreeningOverride
from oa_knowledge.source_library import classify_library_item, directory_names, CLASSIFIER_IMPLEMENTATION_SHA256

ROOT = Path(__file__).resolve().parents[1]
SNAPSHOTS = ROOT / 'data/reports/source-snapshot'


def verify_results(run: Path, expected=None):
    summary = json.loads((run / 'summary.json').read_text(encoding='utf8'))
    if expected is not None and summary != expected:
        raise ValueError('Saved audit summary differs from the completed run')
    counts = summary['counts']
    if any(key.startswith('error:') for key in counts):
        raise ValueError('Audit contains classification errors')
    if 'provenance' in summary:
        saved = json.loads((run / 'provenance.json').read_text(encoding='utf8'))
        if summary['provenance'] != saved:
            raise ValueError('Audit provenance mismatch')
    observed = Counter()
    with (run / 'decisions.jsonl').open(encoding='utf8') as stream:
        for line in stream:
            decision = json.loads(line)
            observed[decision['result']['archive_category_id']] += 1
    if observed != Counter(counts) or observed.total() != summary.get('target_count', observed.total()):
        raise ValueError('Audit decisions do not match the saved summary')


def prune_snapshots(root: Path, *, apply: bool) -> tuple[int, int]:
    if root.resolve() != root:
        raise ValueError('Snapshot root must be a direct absolute path')
    count = total = 0
    for run in root.iterdir():
        snapshot = run / 'audit.db'
        if (not re.fullmatch(r'\d{8}T\d{12}', run.name) or snapshot.resolve() != snapshot
                or not snapshot.is_file() or any(run.glob('audit.db-*'))):
            continue
        verify_results(run)
        size = snapshot.stat().st_size
        if apply:
            snapshot.unlink()
        count += 1
        total += size
    return count, total


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--preview-retention', action='store_true', help='Calculate eligible snapshot count and size')
    mode.add_argument('--prune-snapshots', action='store_true', help='Apply retention without running an audit')
    parser.add_argument('--limit', type=int, default=0)
    parser.add_argument('--keys-json', type=Path, help='Private JSON list of textual OA keys to audit')
    parser.add_argument('--include-review', action='store_true', help='Include partially classified items still requiring review')
    parser.add_argument('--include-resolved', action='store_true', help='Audit all eligible automatic items, including already classified items')
    args = parser.parse_args()
    if args.preview_retention or args.prune_snapshots:
        count, size = prune_snapshots(SNAPSHOTS, apply=args.prune_snapshots)
        print(json.dumps({'snapshots': count, 'bytes': size, 'applied': args.prune_snapshots}))
        return
    keys = None
    if args.keys_json:
        values = json.loads(args.keys_json.read_text(encoding='utf8'))
        if not isinstance(values, list) or not all(isinstance(value, str) for value in values):
            raise ValueError('keys-json must contain a list of text identifiers')
        keys = set(values)
    settings = load_settings(ROOT / 'config.yaml')
    output = SNAPSHOTS / datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%f')
    output.mkdir(parents=True)
    snapshot = output / 'audit.db'
    with closing(sqlite3.connect((ROOT / 'runtime/state/oa.db').as_uri() + '?mode=ro', uri=True)) as source:
        with closing(sqlite3.connect(snapshot)) as target:
            source.backup(target)
    engine = create_engine('sqlite:///' + snapshot.as_posix())
    counts = Counter()
    review = Counter()
    differences = Counter()
    with Session(engine) as db, (output / 'decisions.jsonl').open('w', encoding='utf8') as stream:
        plan = db.scalar(select(ArchiveClassificationPlan).where(ArchiveClassificationPlan.active.is_(True)))
        if plan is None:
            raise ValueError('No active classification plan')
        provenance = {'classifier_revision': CLASSIFIER_REVISION,
                      'classifier_implementation_sha256': CLASSIFIER_IMPLEMENTATION_SHA256, 'plan_id': plan.id,
                      'plan_source_sha256': plan.source_sha256,
                      'source_database': 'runtime/state/oa.db',
                      'snapshot_created_at': datetime.now(timezone.utc).isoformat()}
        (output / 'provenance.json').write_text(json.dumps(provenance, indent=2), encoding='utf8')
        latest = {}
        for record in db.scalars(select(ArchiveClassificationResult).where(
                ArchiveClassificationResult.plan_id == plan.id).order_by(ArchiveClassificationResult.id)):
            value = json.loads(record.result_json)
            previous = latest.get(record.oa_item_key, {})
            if library_result_priority(value) >= library_result_priority(previous):
                latest[record.oa_item_key] = value
        rows = list(db.scalars(select(OAManifestItem).order_by(OAManifestItem.id)))
        names = directory_names(rows)
        targets = [r for r in rows if latest.get(r.oa_item_key, {}).get('archive_category_id') == 'UNKNOWN'
                   or (args.include_review and latest.get(r.oa_item_key, {}).get('needs_review') is True)]
        if args.include_resolved:
            manual = set(db.scalars(select(TitleScreeningOverride.oa_item_key)))
            manual.update(db.scalars(select(ClassificationDecision.oa_item_key).where(
                ClassificationDecision.is_current.is_(True), ClassificationDecision.manual_locked.is_(True))))
            targets = [r for r in rows if r.processing_status in {'downloaded','no_attachment'}
                       and not r.matched_exclusion_keyword and r.oa_item_key not in manual]
        if keys is not None:
            targets = [r for r in targets if r.oa_item_key in keys]
        if args.limit:
            targets = targets[:args.limit]
        for number, row in enumerate(targets, 1):
            try:
                result = classify_library_item(db, settings, row, plan=plan, names=names)
                previous = latest.get(row.oa_item_key, {})
                changed = any(previous.get(field) != result.get(field) for field in (
                    'archive_category_id','archive_organization','archive_series','archive_agency','needs_review'))
                if changed:
                    differences['changed'] += 1
                    if previous and not previous.get('needs_review', True):
                        differences['previously_resolved_changed'] += 1
                    if previous.get('needs_review', True) and not result.get('needs_review', True):
                        differences['newly_resolved'] += 1
                counts[result['archive_category_id']] += 1
                review['needs_review' if result.get('needs_review', True) else 'resolved_candidate'] += 1
                stream.write(json.dumps({'key': str(row.oa_item_key), 'result': result,
                                         'previous_result': previous,
                                         'classifier_revision': CLASSIFIER_REVISION}, ensure_ascii=False) + '\n')
            except Exception as exc:
                counts['error:' + type(exc).__name__] += 1
                db.rollback()
            if number % 25 == 0:
                db.commit()
                stream.flush()
                print(json.dumps({'processed': number, 'counts': dict(counts)}), flush=True)
        db.commit()
    engine.dispose()
    summary = {'scope': 'all eligible automatic stored items' if args.include_resolved else 'stored UNKNOWN and review items' if args.include_review else 'stored UNKNOWN items',
               'requested_keys': len(keys) if keys is not None else None,
               'target_count': len(targets), 'counts': dict(counts), 'review': dict(review),
               'differences': dict(differences), 'provenance': provenance}
    (output / 'summary.json').write_text(json.dumps(summary, indent=2), encoding='utf8')
    verify_results(output, expected=summary)
    snapshot.unlink()
    print(json.dumps(summary), flush=True)


if __name__ == '__main__':
    main()
