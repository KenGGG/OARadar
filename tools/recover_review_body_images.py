"""Read bounded, same-origin OA body images using the default saved login."""
import argparse
import hashlib
import html
from html.parser import HTMLParser
import io
import json
from pathlib import Path
import re
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit, urlunsplit

from PIL import Image
from sqlalchemy import select
from sqlalchemy.orm import Session
from oa_knowledge.collector.browser import BrowserSession, LoginState
from oa_knowledge.config import load_settings
from oa_knowledge.db.engine import create_db_engine
from oa_knowledge.db.models import OperationJob, TitleReviewEvidence
from oa_knowledge.resources import ResourceCoordinator

ROOT = Path(__file__).resolve().parents[1]


def body_images(body, origin, context_path='/seeyon'):
    class Images(HTMLParser):
        def __init__(self):
            super().__init__(convert_charrefs=True)
            self.sources = []
        def handle_starttag(self, tag, attrs):
            if tag.lower() == 'img':
                value = dict(attrs).get('src')
                if value:
                    self.sources.append(value)
    parser = Images(); parser.feed(html.unescape(body).replace('\xa0', ' '))
    base = urlsplit(origin)
    found = {}
    for value in parser.sources:
        url = urljoin(origin.rstrip('/') + '/', value)
        parsed = urlsplit(url); query = parse_qs(parsed.query)
        if ((parsed.scheme, parsed.netloc) != (base.scheme, base.netloc)
                or parsed.path != context_path.rstrip('/') + '/fileUpload.do'
                or parsed.username or parsed.password or parsed.fragment
                or query.get('method') != ['showRTE']):
            continue
        ids = query.get('fileId', [])
        if len(ids) != 1 or not re.fullmatch(r'-?\d{1,30}', ids[0]):
            continue
        dates = query.get('createDate', [])
        if dates and (len(dates) != 1 or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', dates[0])):
            continue
        # Fetch the original read-only image, excluding display thumbnail sizes
        # and all unrelated query parameters from the stored HTML.
        parameters = {'method':'showRTE', 'fileId':ids[0], 'type':'image'}
        if dates:
            parameters['createDate'] = dates[0]
        url = urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode(parameters), ''))
        found.setdefault((ids[0], dates[0] if dates else ''), {'file_id_text': ids[0], 'url': url})
    if len(found) > 5:
        raise ValueError('body_image_limit_reached')
    return list(found.values())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--targets-json', type=Path, required=True)
    args = parser.parse_args()
    targets = json.loads(args.targets_json.read_text(encoding='utf8'))
    if not isinstance(targets, list) or len(targets) > 20:
        raise ValueError('bounded target list required')
    settings = load_settings(ROOT / 'config.yaml')
    engine = create_db_engine(settings.database_path)
    requests, results = [], []
    output = settings.data_root / 'reports/classification-goal-1104/body-image-recovery'
    output.mkdir(parents=True, exist_ok=True)
    with Session(engine) as db:
        if db.scalar(select(OperationJob.id).where(OperationJob.status.in_(('queued', 'running')))):
            raise RuntimeError('OA operation already active')
        for target in targets:
            key = target['key']
            if not isinstance(key, str):
                raise ValueError('textual OA key required')
            evidence = db.scalar(select(TitleReviewEvidence).where(TitleReviewEvidence.oa_item_key == key)
                                 .order_by(TitleReviewEvidence.id.desc()).limit(1))
            if evidence is None:
                continue
            payload = json.loads(evidence.payload_json)
            if payload.get('source') != 'oa_body_preview' or payload.get('body_truncated'):
                continue
            for item in body_images(payload.get('body', ''), settings.browser.base_url, settings.browser.context_path):
                requests.append({**item, 'key': key, 'evidence_id': evidence.id})
    coordinator = ResourceCoordinator(engine)
    import os
    owner = 'worker-' + str(os.getpid())
    lease = coordinator.acquire('oa_browser', owner, ttl_seconds=600, uses_local_gpu=False)
    if lease is None:
        raise RuntimeError('default OA browser is busy')
    try:
        print(json.dumps({'stage':'starting_default_browser','images':len(requests)}), flush=True)
        with BrowserSession(settings) as browser:
            print(json.dumps({'stage':'default_saved_login'}), flush=True)
            if browser.login_with_saved_credentials(30) != LoginState.AUTHENTICATED:
                raise RuntimeError('default_login_auth_required')
            for request in requests:
                try:
                    if not coordinator.heartbeat(lease, owner, ttl_seconds=600):
                        raise RuntimeError('browser_lease_lost')
                    response = browser.context.request.get(request['url'], max_redirects=0, timeout=30000)
                    if response.status != 200:
                        raise RuntimeError('body_image_http_status')
                    length = response.headers.get('content-length')
                    if length and int(length) > 20 * 1024**2:
                        raise RuntimeError('body_image_size_limit')
                    data = response.body()
                    if len(data) > 20 * 1024**2:
                        raise RuntimeError('body_image_size_limit')
                    with Image.open(io.BytesIO(data)) as original:
                        original.verify()
                    with Image.open(io.BytesIO(data)) as original:
                        if original.width * original.height > 40_000_000:
                            raise RuntimeError('body_image_pixel_limit')
                        token = hashlib.sha256((request['key'] + ':' + request['file_id_text']).encode()).hexdigest()[:24]
                        folder = output / token / hashlib.sha256(data).hexdigest()[:16]
                        folder.mkdir(parents=True, exist_ok=True)
                        (folder / 'original.image').write_bytes(data)
                        original.convert('RGB').save(folder / 'image.png')
                    results.append({k: request[k] for k in ('key', 'evidence_id', 'file_id_text')} |
                        {'source_sha256': hashlib.sha256(data).hexdigest(),
                         'image_relpath': (folder / 'image.png').relative_to(settings.data_root).as_posix(), 'status': 'saved'})
                except Exception as exc:
                    results.append({'key':request['key'], 'evidence_id':request['evidence_id'],
                                    'file_id_text':request['file_id_text'], 'status':'failed', 'reason':type(exc).__name__})
    finally:
        coordinator.release(lease, owner)
        engine.dispose()
    (output / 'manifest.json').write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding='utf8')
    print(json.dumps({'requested':len(requests), 'saved':sum(r['status']=='saved' for r in results)}))


if __name__ == '__main__':
    main()
