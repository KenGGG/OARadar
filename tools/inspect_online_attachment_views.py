"""Read OA attachment view metadata into ignored runtime storage; no downloads."""
import argparse
from dataclasses import asdict
from pathlib import Path
from datetime import datetime, timezone
import json
import os

from sqlalchemy.orm import Session
from oa_knowledge.config import load_settings
from oa_knowledge.db.engine import create_db_engine
from oa_knowledge.db.models import OnlineAuditItem
from oa_knowledge.resources import ResourceCoordinator
from oa_knowledge.collector.browser import BrowserSession, LoginState
from oa_knowledge.collector.detail import CollaborationDetailAdapter


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--item-id', type=int, required=True)
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    settings = load_settings(root / 'config.yaml')
    engine = create_db_engine(settings.database_path)
    owner = f'worker-{os.getpid()}'
    coordinator = ResourceCoordinator(engine)
    lease = coordinator.acquire('oa_browser', owner, ttl_seconds=600, uses_local_gpu=False)
    if lease is None:
        raise RuntimeError('OA browser is busy; retry after the current batch')
    try:
        with Session(engine) as db:
            item = db.get(OnlineAuditItem, args.item_id)
            workitem = item.workitem_id_text
        with BrowserSession(settings, headed=False) as browser:
            if browser.login_with_saved_credentials(30) != LoginState.AUTHENTICATED:
                raise RuntimeError('OA login needs attention')
            capture = CollaborationDetailAdapter(browser.page, inventory_only=True).capture_direct(
                browser.base_url, workitem, max_depth=10, total_timeout_seconds=120, download_timeout_seconds=30)
            def metadata(attachments):
                return [{k: v for k, v in asdict(a).items() if k != 'content'} for a in attachments]
            result = {'item_id': args.item_id, 'observed_at': datetime.now(timezone.utc).isoformat(),
                      'attachments': metadata(capture.attachments),
                      'related': [{'key': c.container_key, 'attachments': metadata(c.attachments)} for c in capture.related_containers]}
            path = settings.runtime_root / f'audit-view-inspection-{args.item_id}.json'
            path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf8')
            print(json.dumps({'item_id': args.item_id, 'root_entries': len(capture.attachments), 'report': str(path)}))
    finally:
        coordinator.release(lease, owner)
        engine.dispose()


if __name__ == '__main__':
    main()
