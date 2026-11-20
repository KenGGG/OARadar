"""Offline topic coverage audit. OA evidence and item decisions stay in data/."""
from __future__ import annotations

import argparse
import json
from collections import Counter
from pathlib import Path

from local_classification_audit import ROOT, inventory, load_documents, primary_candidates
from oa_knowledge.classification.internal_classification import classify_by_content


def audit_items(items):
    records = []
    for item in items:
        if item.get('excluded') or '内部事项呈批表' not in item['title']:
            continue
        title_result = classify_by_content(item['title'], ())
        ranked, reason, uncertain = primary_candidates(item, allow_model=False)
        docs, issues = load_documents(item, ranked[:1])
        if item.get('official_body_expected') and (not ranked or ranked[0].get('source_role') != 'official_body'):
            uncertain = True
            issues.append('official_body_md_unavailable')
        result = title_result
        if result is None and docs and not uncertain:
            result = classify_by_content(item['title'], tuple(d['text'] for d in docs))
        status = ('title_candidate' if title_result else
                  'primary_uncertain' if uncertain else
                  'no_verified_text' if not docs else
                  'body_candidate' if result else 'topic_unresolved')
        records.append({'key': str(item['key']), 'status': status,
                        'category': result.business_category if result else None,
                        'evidence': result.evidence if result else None,
                        'primary_reason': reason, 'issues': issues,
                        'sources': [{'path': d['path'], 'sha256': d['sha256'], 'scope': d['scope']} for d in docs]})
    return records


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--historical-inventory', type=Path)
    args = parser.parse_args()
    items = (json.loads(args.historical_inventory.read_text(encoding='utf8'))
             if args.historical_inventory else inventory())
    records = audit_items(items)
    summary = {'inventory_kind': 'historical' if args.historical_inventory else 'current_readonly',
               'statuses': dict(Counter(r['status'] for r in records)),
               'note': 'Coverage candidates only; not validated accuracy or adopted decisions.'}
    output = ROOT / 'data/reports/internal-topic-audit'
    output.mkdir(parents=True, exist_ok=True)
    (output / 'records.json').write_text(json.dumps(records, ensure_ascii=False, indent=2), encoding='utf8')
    (output / 'summary.json').write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding='utf8')
    print(json.dumps(summary, ensure_ascii=True))


if __name__ == '__main__':
    main()
