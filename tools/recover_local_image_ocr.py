"""Checkpointed, local Windows OCR for private extracted JPG attachments."""
import argparse
import hashlib
import json
import subprocess
from collections import Counter
from pathlib import Path

from PIL import Image, ImageOps

ROOT = Path(__file__).resolve().parents[1]


def image_sources(root):
    return sorted(path for path in root.glob('*/member-*')
                  if path.is_file() and path.suffix.lower() in {'.jpg', '.jpeg'})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', required=True, type=Path)
    args = parser.parse_args()
    root = args.root.resolve()
    root.relative_to((ROOT / 'data').resolve())
    rows, counts = [], Counter()
    for source in image_sources(root):
        digest = hashlib.sha256(source.read_bytes()).hexdigest()
        output = source.parent / 'image-ocr' / source.stem / digest[:16]
        output.mkdir(parents=True, exist_ok=True)
        result = output / 'result.json'
        if not result.is_file():
            with Image.open(source) as original:
                image = ImageOps.exif_transpose(original).convert('RGB')
                image.thumbnail((2400, 2400))
                image.save(output / 'image.png')
            subprocess.run(['powershell.exe', '-NoProfile', '-ExecutionPolicy', 'Bypass',
                '-File', str(ROOT / 'tools/ocr_local_image.ps1'),
                '-ImagePath', str(output / 'image.png'), '-OutputJson', str(result)],
                check=True, capture_output=True, timeout=120)
        payload = json.loads(result.read_text(encoding='utf-8-sig'))
        text = '\n'.join(payload.get('lines', []))
        (output / 'document.md').write_text(text, encoding='utf8')
        status = 'text_recovered' if len(text.strip()) >= 20 else 'low_text_review'
        rows.append({'source': str(source), 'source_sha256': digest,
                     'product': str(output / 'document.md'), 'characters': len(text), 'status': status})
        counts[status] += 1
        print(json.dumps({'processed': len(rows), 'counts': dict(counts)}), flush=True)
    (root / 'image-ocr-summary.json').write_text(json.dumps({'counts': dict(counts), 'members': rows}, indent=2), encoding='utf8')


if __name__ == '__main__':
    main()
