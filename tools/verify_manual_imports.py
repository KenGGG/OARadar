"""Verify imported originals; optionally bind uniquely named live OA file IDs."""
import argparse
from datetime import datetime, timezone
from pathlib import Path
import hashlib
import json
import sqlite3
import subprocess

from oa_knowledge.config import load_settings
from oa_knowledge.collector.detail import attachment_filename_identity
from oa_knowledge.runtime_paths import resolve_original_path


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--inspection', type=Path)
    args = parser.parse_args()
    settings = load_settings(Path(__file__).resolve().parents[1] / 'config.yaml')
    receipt = json.loads((settings.runtime_root / 'manual-rar-import-report.json').read_text(encoding='utf8'))
    db = sqlite3.connect(settings.database_path, timeout=30)
    db.row_factory = sqlite3.Row
    results = []
    records = {}
    for entry in receipt['files']:
        rows = list(db.execute('''SELECT f.* FROM files f JOIN oa_items o ON o.id=f.oa_item_id
            WHERE o.oa_item_key=? AND f.original_name=?''', (receipt['oa_item_key'], entry['name'])))
        if len(rows) != 1:
            raise ValueError('Imported file association must be unique')
        row = rows[0]
        path = resolve_original_path(settings, row['local_relpath'])
        before = path.stat()
        with path.open('rb') as source:
            digest = hashlib.file_digest(source, 'sha256').hexdigest()
        checksum_ok = digest == entry['sha256'] == row['sha256'] and before.st_size == entry['size_bytes'] == row['size_bytes']
        test = subprocess.run([r'C:\Program Files\7-Zip\7z.exe', 't', '-bso0', '-bse0', '-bsp0', '-p-', str(path)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=900)
        after = path.stat()
        valid = checksum_ok and test.returncode == 0 and (before.st_size, before.st_mtime_ns) == (after.st_size, after.st_mtime_ns)
        results.append({'file_id': row['id'], 'name': entry['name'], 'local_relpath': row['local_relpath'],
                        'bytes': after.st_size, 'sha256': digest, 'checksum_ok': checksum_ok,
                        'archive_test_ok': test.returncode == 0, 'valid': valid})
        records[entry['name']] = dict(row)
        print(json.dumps({'files_checked': len(results), 'valid': valid}), flush=True)
    bindings = []
    if args.inspection:
        if not all(r['valid'] for r in results):
            raise ValueError('Do not bind invalid imported files')
        capture = json.loads(args.inspection.read_text(encoding='utf8'))
        item = db.execute('SELECT oa_item_key FROM online_audit_items WHERE id=?', (capture['item_id'],)).fetchone()
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(capture['observed_at'])).total_seconds()
        if not item or item['oa_item_key'] != receipt['oa_item_key'] or age > 3600 or capture['related']:
            raise ValueError('Live evidence does not uniquely describe this imported item')
        real = [a for a in capture['attachments'] if not a['attachment_key'].startswith(('cap4:', 'cap4-widget:'))]
        for name, row in records.items():
            identity = attachment_filename_identity(name)
            keys = {a['attachment_key'] for a in real if attachment_filename_identity(a['filename']) == identity}
            if len(keys) != 1 or '...' in identity:
                raise ValueError('Every imported file needs a unique full-name live OA ID')
            new_key = next(iter(keys))
            if not row['attachment_key'].startswith('manual-import:') and row['attachment_key'] != new_key:
                raise ValueError('A genuine existing OA ID changed; preserve it for review')
            bindings.append({'file_id': row['id'], 'previous_key': row['attachment_key'], 'online_key': new_key})
        db.execute('BEGIN IMMEDIATE')
        for binding in bindings:
            row = db.execute('SELECT * FROM files WHERE id=?', (binding['file_id'],)).fetchone()
            if row['attachment_key'] != binding['previous_key']:
                raise ValueError('Archive identity changed during verification')
            if db.execute('SELECT id FROM files WHERE oa_item_id=? AND attachment_key=? AND id!=?',
                          (row['oa_item_id'], binding['online_key'], row['id'])).fetchone():
                raise ValueError('Canonical ID already belongs to a different record')
            db.execute('UPDATE files SET attachment_key=? WHERE id=?', (binding['online_key'], row['id']))
        # The live metadata and independently verified imported bytes now have
        # the same six real IDs. Correct the inventory result, not the files.
        audit = db.execute('SELECT * FROM online_audit_items WHERE id=?', (capture['item_id'],)).fetchone()
        if audit['status'] == 'running':
            raise ValueError('Wait for the current inspection of this item to finish')
        visible = {a['attachment_key'] for a in real}
        if visible != {b['online_key'] for b in bindings}:
            raise ValueError('Live inventory contains additional files; do not mark complete')
        from oa_knowledge.online_audit import fingerprint_attachments, serialize_attachment_evidence
        current = list(db.execute('SELECT f.* FROM files f JOIN oa_items o ON o.id=f.oa_item_id WHERE o.oa_item_key=?', (receipt['oa_item_key'],)))
        local = [(r['file_role'], r['attachment_key'], r['size_bytes'], r['sha256']) for r in current]
        online = [(a['file_role'], a['attachment_key'], a['size_bytes'], None) for a in real]
        inventory_hash, content_hash = fingerprint_attachments(local)
        db.execute('''UPDATE online_audit_items SET status='matched',recognized_attachments=?,database_attachments=?,
            downloaded_attachments=?,local_inventory_sha256=?,local_content_sha256=?,
            local_evidence_json=?,online_evidence_json=?,comparison_reason='inventory_only:manual_import_ids_bound',
            error_code=NULL,error_detail=NULL,finished_at=? WHERE id=?''',
            (len(visible), len(current), len(current), inventory_hash, content_hash,
             serialize_attachment_evidence(local), serialize_attachment_evidence(online),
             datetime.fromisoformat(capture['observed_at']).astimezone(timezone.utc).replace(tzinfo=None).isoformat(' '), audit['id']))
        grouped = dict(db.execute('SELECT status,count(*) FROM online_audit_items WHERE run_id=? GROUP BY status', (audit['run_id'],)))
        completed = sum(n for status,n in grouped.items() if status not in {'pending','running'})
        mismatch = sum(n for status,n in grouped.items() if status not in {'pending','running','matched','access_failed'})
        db.execute('UPDATE online_audit_runs SET completed_items=?,matched_items=?,mismatch_items=?,access_failed_items=? WHERE id=?',
                   (completed, grouped.get('matched',0), mismatch, grouped.get('access_failed',0), audit['run_id']))
        sequence = db.execute('SELECT coalesce(max(sequence),0)+1 FROM online_audit_events WHERE run_id=?', (audit['run_id'],)).fetchone()[0]
        db.execute('''INSERT INTO online_audit_events (run_id,item_id,sequence,event_type,level,message,details_json,created_at)
            VALUES (?,?,?,?,?,?,?,?)''', (audit['run_id'],audit['id'],sequence,'manual_import_inventory_confirmed','info',
            'Imported originals verified against live named OA IDs; no original replaced',
            json.dumps({'files':len(bindings),'changed_ids':sum(b['previous_key']!=b['online_key'] for b in bindings)}),
            datetime.now(timezone.utc).replace(tzinfo=None).isoformat(' ')))
        db.commit()
    result = {'checked_at': datetime.now(timezone.utc).isoformat(), 'oa_item_key': receipt['oa_item_key'],
              'files': results, 'all_valid': all(r['valid'] for r in results),
              'total_bytes': sum(r['bytes'] for r in results), 'bindings': bindings,
              'originals_replaced_or_deleted': False}
    path = settings.runtime_root / 'manual-import-current-verification.json'
    path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf8')
    print(json.dumps({'manual_files': len(results), 'all_valid': result['all_valid'], 'identity_bindings': len(bindings)}))
    db.close()


if __name__ == '__main__':
    main()
