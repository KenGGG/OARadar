def test_legacy_worker_command_claims_v2_tasks(config_file, monkeypatch):
    from sqlalchemy.orm import Session
    from typer.testing import CliRunner
    from oa_knowledge.cli import app
    from oa_knowledge.config import load_settings
    from oa_knowledge.db.engine import create_db_engine
    from oa_knowledge.db.migrate import upgrade_database
    from oa_knowledge.db.models import ArchivedFile, MarkdownTask, OAItem
    from oa_knowledge.production_pipeline import ProductionQueue
    from oa_knowledge.web.worker import OperationWorker

    settings = load_settings(config_file)
    upgrade_database(settings.database_path)
    engine = create_db_engine(settings.database_path)
    try:
        with Session(engine) as session:
            item = OAItem(oa_item_key="legacy-synthetic", source_channel="done", title="Synthetic item")
            session.add(item)
            session.flush()
            source = ArchivedFile(oa_item_id=item.id, attachment_key="synthetic",
                                  original_name="synthetic.txt", file_role="direct_attachment",
                                  source_container_key="synthetic", download_status="verified")
            session.add(source)
            session.flush()
            legacy = MarkdownTask(source_file_id=source.id, schema_version="1", status="queued")
            session.add(legacy)
            session.flush()
            legacy_id = legacy.id
            session.commit()
        task_id = ProductionQueue(engine).enqueue("markdown_delivery", "synthetic", "classify",
                                                  "synthetic-compatibility", payload={"local_delivery": True})
        handled = []
        monkeypatch.setattr(OperationWorker, "_execute_pipeline_task", lambda self, task: handled.append(task.id))
        result = CliRunner().invoke(app, ["markdown-worker", "--once", "--config", str(config_file)])
        assert result.exit_code == 0, result.exception
        assert handled == [task_id]
        with Session(engine) as session:
            assert session.get(MarkdownTask, legacy_id).status == "queued"
    finally:
        engine.dispose()
