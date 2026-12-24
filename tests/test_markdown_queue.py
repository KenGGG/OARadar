"""The retired queue must never receive new local delivery work."""
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from oa_knowledge.db.models import MarkdownTask, PipelineTask
from oa_knowledge.web.workflow_views import enqueue_local_retry
from test_workflow_console import local_db, seed_done


def test_local_delivery_enqueues_only_pipeline_tasks(local_db):
    _, engine = local_db
    with Session(engine) as session:
        item, _, _, _ = seed_done(session)
        for expected in (True, False):
            assert enqueue_local_retry(session, item.id)["enqueued"] is expected
        assert session.scalar(select(func.count()).select_from(PipelineTask)) == 1
        assert session.scalar(select(func.count()).select_from(MarkdownTask)) == 0
