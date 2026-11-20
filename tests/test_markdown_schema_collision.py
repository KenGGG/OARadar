from sqlalchemy.orm import Session

from oa_knowledge.source_markdown.service import publish_active_artifact
from test_source_markdown_service import _seed


def test_new_schema_does_not_claim_historical_export_path(tmp_path):
    settings, engine, source_id, _ = _seed(tmp_path)
    with Session(engine) as db:
        old = publish_active_artifact(db, settings, source_id)
        old.schema_version = 'synthetic-historical'
        db.commit()
        old_path = old.markdown_relpath
        current = publish_active_artifact(db, settings, source_id)
        db.commit()
        assert current.id != old.id
        assert current.markdown_relpath != old_path
        assert old.markdown_relpath == old_path
        assert publish_active_artifact(db, settings, source_id).id == current.id
    engine.dispose()
