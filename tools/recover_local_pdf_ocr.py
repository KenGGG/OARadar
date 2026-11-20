"""Recover private PDF text with installed Windows OCR; no network or models."""
import argparse
import hashlib
import json
import subprocess
from pathlib import Path

import fitz

ROOT = Path(__file__).resolve().parents[1]
DATA = (ROOT / 'data').resolve()


def private_path(value):
    path = Path(value).resolve()
    path.relative_to(DATA)
    return path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--manifest', required=True, type=Path)
    parser.add_argument('--page-budget', type=int, default=100)
    args = parser.parse_args()
    manifest = private_path(args.manifest)
    inventory = json.loads(manifest.read_text(encoding='utf8'))
    processed = 0
    summaries = []
    for record in inventory['members']:
        source = private_path(record['source'])
        digest = hashlib.sha256(source.read_bytes()).hexdigest()
        if digest != record['source_sha256']:
            raise ValueError('source_hash_changed')
        output = source.parent / 'windows-ocr' / source.stem / digest[:16]
        output.mkdir(parents=True, exist_ok=True)
        texts = []
        with fitz.open(source) as document:
            total = len(document)
            for index, page in enumerate(document):
                result_path = output / f'page-{index+1:04d}.json'
                if not result_path.is_file():
                    if processed >= args.page_budget:
                        break
                    image_path = output / f'page-{index+1:04d}.png'
                    scale = min(3, 2400 / max(page.rect.width, page.rect.height))
                    page.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False).save(image_path)
                    subprocess.run(['powershell.exe', '-NoProfile', '-ExecutionPolicy', 'Bypass',
                        '-File', str(ROOT / 'tools/ocr_local_image.ps1'),
                        '-ImagePath', str(image_path), '-OutputJson', str(result_path)],
                        check=True, timeout=120, capture_output=True)
                    processed += 1
                value = json.loads(result_path.read_text(encoding='utf-8-sig'))
                texts.append('\n'.join(value.get('lines', [])))
                print(json.dumps({'file_id': source.parent.name, 'page': index+1,
                    'total_pages': total, 'characters': len(texts[-1])}), flush=True)
        product = output / 'document.md'
        product.write_text('\n\n'.join(f'## 第 {n+1} 页\n\n{text}'
                                      for n, text in enumerate(texts)), encoding='utf8')
        summary = {'source': str(source), 'source_sha256': digest,
                   'product': str(product), 'pages': total, 'pages_read': len(texts),
                   'page_characters': [len(text) for text in texts],
                   'status': 'partial' if len(texts) != total else
                             'low_text_review' if any(len(t.strip()) < 20 for t in texts) else 'text_recovered'}
        (output / 'summary.json').write_text(json.dumps(summary, indent=2), encoding='utf8')
        summaries.append(summary)
        if processed >= args.page_budget:
            break
    (manifest.parent / 'windows-ocr-summary.json').write_text(json.dumps(summaries, indent=2), encoding='utf8')
    print(json.dumps({'new_pages_processed': processed, 'documents_visited': len(summaries)}), flush=True)


if __name__ == '__main__':
    main()
