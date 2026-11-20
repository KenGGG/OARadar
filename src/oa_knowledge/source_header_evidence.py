"""Read locally verified header extractions bound to protected originals."""
from pathlib import Path
import re
import json
import hashlib
from oa_knowledge.archive.integrity import sha256_file
from oa_knowledge.runtime_paths import resolve_original_path


def cached_header_record(settings, source_sha):
    if not isinstance(source_sha,str) or not re.fullmatch(r'[a-f0-9]{64}',source_sha):
        return None
    try:
        root=settings.data_root.resolve()
        path=(root/'verified-header-evidence'/source_sha/'header.json').resolve();path.relative_to(root)
        if not path.is_file() or path.stat().st_size>128*1024:return None
        record=json.loads(path.read_text(encoding='utf8'))
        return record if isinstance(record,dict) and record.get('source_sha256')==source_sha else None
    except (OSError,ValueError):
        return None


def header_cache_signature(settings, source_sha):
    record=cached_header_record(settings,source_sha)
    if record is None:return None
    image_digest=None
    try:
        root=settings.data_root.resolve();image=(root/record['page_image_relpath']).resolve();image.relative_to(root)
        if image.is_file() and image.stat().st_size<=20*1024**2:image_digest=sha256_file(image)
    except (OSError,ValueError,KeyError,TypeError):pass
    return hashlib.sha256(json.dumps([record,image_digest],ensure_ascii=False,sort_keys=True).encode()).hexdigest()


def verified_primary_headers(settings, files, payload, preferred_ids, normalize_issuer, *, method='visual_header'):
    if not preferred_ids:
        return None
    records = payload.get('verified_attachment_headers') if method == 'visual_header' and payload.get('source') in {'oa_body_preview','verified_local_body'} else None
    if records is None:
        records=[]
        for f in files:
            if f.id not in preferred_ids:continue
            cached=cached_header_record(settings,f.sha256)
            if cached is None:return None
            records.append({**cached,'file_id':str(f.id)})
    if not isinstance(records,list) or not records or len(records)>8:
        return None
    by_id={str(f.id):f for f in files};accepted=[];names=[];seen=set()
    for record in records:
        if (not isinstance(record,dict) or record.get('method') != method or record.get('verified') is not True
                or type(record.get('page')) is not int or not 1 <= record['page'] <= 1000
                or (method == 'visual_header' and record['page'] != 1)):
            return None
        identity=record.get('file_id');f=by_id.get(identity) if isinstance(identity,str) else None
        if f is None or f.id not in preferred_ids or f.download_status!='verified' or record.get('source_sha256')!=f.sha256:
            return None
        values=record.get('issuers')
        if not isinstance(values,list) or not 1<=len(values)<=8 or not all(isinstance(n,str) and 2<=len(n)<=160 for n in values):
            return None
        relative=record.get('page_image_relpath');digest=record.get('page_image_sha256')
        if not isinstance(relative,str) or not isinstance(digest,str) or not re.fullmatch(r'[a-f0-9]{64}',digest):
            return None
        try:
            root=settings.data_root.resolve();image=(root/relative).resolve();image.relative_to(root)
            if Path(relative).is_absolute() or not image.is_file() or image.stat().st_size>20*1024**2 or sha256_file(image)!=digest:
                return None
            original=resolve_original_path(settings,f.local_relpath)
            if not original.is_file() or sha256_file(original)!=f.sha256:
                return None
            from PIL import Image
            with Image.open(image) as pixels:
                if pixels.width*pixels.height>40_000_000:return None
                pixels.verify()
        except (OSError,ValueError):
            return None
        resolved=[normalize_issuer(name) for name in values]
        if not all(resolved):return None
        names.extend(resolved);seen.add(f.id)
        accepted.append({k:record[k] for k in ('file_id','source_sha256','page','page_image_relpath','page_image_sha256','method')})
    if seen != set(preferred_ids):
        return None
    return {'names':list(dict.fromkeys(names)), 'proofs':accepted, 'file_ids':[str(n) for n in sorted(seen)],
            'fingerprint':hashlib.sha256(json.dumps(records,ensure_ascii=False,sort_keys=True).encode()).hexdigest()}
