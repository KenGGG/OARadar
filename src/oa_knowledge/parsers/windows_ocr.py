"""Checkpointed Windows OCR of a local image, with no network dependency."""
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess


def image_text(data: bytes, output: Path) -> str:
    if os.name != 'nt':
        raise RuntimeError('ofd_local_ocr_unavailable')
    from PIL import Image
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    script = Path(__file__).with_name('windows_ocr.ps1')
    identity = {'image_sha256': hashlib.sha256(data).hexdigest(),
                'script_sha256': hashlib.sha256(script.read_bytes()).hexdigest(),
                'preparation': 'rgb-thumbnail-2400-v1'}
    result, checkpoint = output/'result.json', output/'checkpoint.json'
    current = False
    if result.is_file() and checkpoint.is_file():
        try:
            saved = json.loads(checkpoint.read_text(encoding='utf8'))
            current = (saved.get('identity') == identity and saved.get('result_sha256') ==
                       hashlib.sha256(result.read_bytes()).hexdigest())
        except (OSError, ValueError):
            pass
    if not current:
        with Image.open(io.BytesIO(data)) as opened:
            if opened.width * opened.height > 40_000_000:
                raise RuntimeError('ofd_scan_image_size_limit')
            opened.load()
            image = opened.convert('RGB')
            image.thumbnail((2400, 2400))
            image.save(output/'image.png')
        try:
            subprocess.run(['powershell.exe', '-NoProfile', '-NonInteractive',
                '-ExecutionPolicy', 'Bypass', '-File', str(script),
                '-ImagePath', str((output/'image.png').resolve()),
                '-OutputJson', str(result.resolve())], check=True, capture_output=True,
                timeout=120, creationflags=subprocess.CREATE_NO_WINDOW)
        except (subprocess.SubprocessError, OSError) as exc:
            raise RuntimeError('ofd_local_ocr_failed') from exc
        checkpoint.write_text(json.dumps({'identity': identity,
            'result_sha256': hashlib.sha256(result.read_bytes()).hexdigest()}), encoding='utf8')
    payload = json.loads(result.read_text(encoding='utf-8-sig'))
    lines = payload.get('lines')
    if not isinstance(lines, list) or not all(isinstance(line, str) for line in lines):
        raise RuntimeError('ofd_local_ocr_invalid_result')
    return '\n'.join(lines)
