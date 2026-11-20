"""Plan workspace cleanup or apply the narrowly scoped parse retention rule."""
import argparse
import json
import re
import os
import shutil
import sqlite3
import subprocess
import time
from pathlib import Path

from oa_knowledge.archive.integrity import sha256_file
from oa_knowledge.config import load_settings


def tree_info(path):
    size, newest, links = 0, 0, False
    if path.is_file():
        info = path.stat()
        return info.st_size, info.st_mtime, path.is_symlink()
    def walk_error(exc):
        nonlocal links
        links = True

    for base, dirs, files in os.walk(path, followlinks=False, onerror=walk_error):
        base = Path(base)
        for name in list(dirs):
            child = base / name
            if child.is_symlink() or child.is_junction():
                links = True
                dirs.remove(name)
        for name in files:
            child = base / name
            if child.is_symlink():
                links = True
                continue
            try:
                info = child.stat()
                size += info.st_size
                newest = max(newest, info.st_mtime)
            except OSError:
                links = True
    return size, newest, links


def database_parse_references(db):
    # Include embedded paths in JSON (evidence, queues, manifests) and direct
    # paths in every table, including records for retired artifacts.
    jobs, contents = set(), set()
    artifact = re.compile(r'artifact-(\d+)\b', re.I)
    parent = re.compile(r'(?:^|/)parse/+(\d+)\b(?!/+artifact-\d+\b)', re.I)
    for table, in db.execute("SELECT name FROM sqlite_master WHERE type='table'"):
        quoted = '"' + table.replace('"', '""') + '"'
        cols = ['"' + col.replace('"', '""') + '"' for _, col, typ, *_ in db.execute(
            f'PRAGMA table_info({quoted})') if any(t in typ.upper() for t in ('TEXT', 'CHAR', 'JSON', 'CLOB'))]
        if not cols:
            continue
        for row in db.execute(f'SELECT {",".join(cols)} FROM {quoted}'):
            for value in row:
                if not isinstance(value, str):
                    continue
                if 'artifact-' in value.lower():
                    jobs.update(artifact.findall(value))
                if 'parse' in value.lower():
                    contents.update(parent.findall(value.replace(chr(92), '/')))
    return jobs, contents


def parse_candidates(settings, root, *, apply):
    base = settings.parse_work_root / 'parse'
    if base != base.resolve() or not base.is_relative_to(root):
        raise ValueError('Unexpected parse cache location')
    published = set()
    # Also protect explicit cache links in previously published or edited Markdown.
    from urllib.parse import unquote
    for doc in settings.markdown_root.rglob('*.md'):
        body = unquote(doc.read_text(encoding='utf-8-sig', errors='replace'))
        published.update(re.findall(r'artifact-(\d+)\b', body, re.I))
    entries = []
    cutoff = time.time() - 2 * 86400
    mode = 'rw' if apply else 'ro'
    db = sqlite3.connect(settings.database_path.as_uri() + '?mode=' + mode, uri=True)
    try:
        # Keep job state and publication references stable through deletion.
        db.execute('BEGIN IMMEDIATE' if apply else 'BEGIN')
        referenced, parents = database_parse_references(db)
        referenced.update(published)
        rows = db.execute("""SELECT p.id, f.content_object_id, f.local_relpath, f.sha256
            FROM parse_jobs p JOIN files f ON f.id=p.file_id
            JOIN content_objects c ON c.id=f.content_object_id AND c.sha256=f.sha256
            WHERE p.status='completed' AND f.download_status='verified'""")
        for job, content, relpath, digest in rows:
            if str(job) in referenced or str(content) in parents or not relpath:
                continue
            path = base / str(content) / f'artifact-{job}'
            if not path.is_dir() or path.resolve() != path:
                continue
            source = (settings.data_root / relpath).resolve()
            if not source.is_relative_to(settings.originals_root) or not source.is_file():
                continue
            size, newest, links = tree_info(path)
            if links or newest > cutoff or sha256_file(source) != digest:
                continue
            if apply:
                shutil.rmtree(path)
            entries.append((path, size))
    finally:
        db.close()
    return entries


def main():
    root = Path.cwd().resolve()
    settings = load_settings(root / 'config.yaml')
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--preview-parse', action='store_true')
    mode.add_argument('--apply-parse', action='store_true')
    args = parser.parse_args()
    if args.preview_parse or args.apply_parse:
        free = shutil.disk_usage(settings.cache_root).free
        entries = parse_candidates(settings, root, apply=args.apply_parse)
        print(json.dumps({'applied': args.apply_parse, 'directories': len(entries),
                          'bytes': sum(size for _, size in entries),
                          'volume_free_delta': shutil.disk_usage(settings.cache_root).free - free}))
        return
    tracked = subprocess.check_output(['git', 'ls-files', '-z']).decode('utf8').split('\0')
    protected = [root / p for p in tracked if p]
    plan, skipped = [], []
    cutoff = time.time() - 2 * 86400
    def add(path, reason, require_old=False):
        path = path.resolve()
        if not path.is_relative_to(root) or any(t == path or t.is_relative_to(path) for t in protected):
            raise ValueError('Cleanup target is outside workspace or contains tracked files')
        size, newest, links = tree_info(path)
        if links or (require_old and newest > cutoff):
            skipped.append({'path': str(path), 'reason': 'recent_or_linked'})
            return
        plan.append({'path': str(path), 'reason': reason, 'bytes': size})
    for name in ['.pytest_cache', '.coverage', '.ruff_cache']:
        path = root / name
        if path.exists():
            add(path, 'regenerable_test_cache')
    for top in ['src', 'tests', 'tools', 'scripts']:
        for path in (root / top).rglob('__pycache__'):
            add(path, 'python_bytecode_cache')
    runtime = root / 'runtime'
    for path in runtime.iterdir():
        if path.is_dir() and path.name.startswith(('test-', 'repair-probe', 'publication-acl-smoke', 'longpath-check')):
            # Preserve any test profile that might hold locally saved logins.
            sensitive = any(p.name in {'Login Data', 'Cookies', 'Local State'} or p.name.startswith('browser-profile') for p in path.rglob('*'))
            if sensitive:
                skipped.append({'path': str(path), 'reason': 'possible_browser_profile'})
            else:
                add(path, 'old_test_scratch', require_old=True)
        elif path.is_file() and path.suffix == '.log':
            add(path, 'old_log', require_old=True)
    installer = runtime / 'tools/downloads'
    if (runtime / 'tools/libreoffice').is_dir() and installer.is_dir():
        add(installer, 'installed_libreoffice_download_cache', require_old=True)
    orphan_names = []
    for path, size in parse_candidates(settings, root, apply=False):
        plan.append({'path': str(path), 'reason': 'unreferenced_completed_parse_scratch', 'bytes': size})
        orphan_names.append(path.relative_to(settings.parse_work_root / 'parse').as_posix())
    uv = root / '.uv-cache'
    uv_size = tree_info(uv)[0] if uv.exists() else 0
    status = subprocess.check_output(['git', 'status', '--porcelain', '-z']).decode('utf8')
    report = {'workspace': str(root), 'planned': plan, 'skipped': skipped,
              'planned_bytes': sum(r['bytes'] for r in plan), 'uv_cache_bytes_before': uv_size,
              'disk_free_before': shutil.disk_usage(root).free, 'git_status_before': status,
              'orphan_parse_directories': orphan_names,
              'protected': ['data', 'runtime/state', 'browser profiles', 'active parse artifacts', '.venv', '.mineru', 'source and uncommitted work']}
    output = settings.runtime_root / 'workspace-cleanup-report.json'
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf8')
    print(json.dumps({'targets': len(plan), 'bytes': report['planned_bytes'],
                      'orphan_parse_directories': len(orphan_names), 'uv_cache_bytes': uv_size, 'report': str(output)}))


if __name__ == '__main__':
    main()
