import json
import yaml
from sqlalchemy.orm import Session
from oa_knowledge.db.models import PipelineTask
from oa_knowledge.platform_lock import lock_exclusive
from test_source_markdown_service import _seed


def test_reload_finishes_current_task_and_leaves_next_task_unclaimed(tmp_path,monkeypatch):
    import oa_knowledge.local_delivery_worker as delivery
    settings,engine,_,_=_seed(tmp_path)
    config=tmp_path/'config.yaml';config.write_text(yaml.safe_dump({'app':{'data_root':str(settings.data_root)}}),encoding='utf8')
    with Session(engine)as db:
        for n in range(2):
            db.add(PipelineTask(queue_name='markdown_delivery',priority=n,logical_item_key=f'done:synthetic-{n}',
                stage='classify',status='local_queued',idempotency_key=f'synthetic-reload-{n}',payload_json=json.dumps({'local_delivery':True})))
        db.commit()
    calls=[]
    class Worker:
        def __init__(self,*args,**kwargs):self.engine=engine;self.owner='worker-synthetic';self.settings=settings
        def _execute_pipeline_task(self,task):
            with Session(engine)as db:
                row=db.get(PipelineTask,task.id);row.status='completed';row.lease_owner=None;db.commit()
            calls.append(task.id)
    monkeypatch.setattr(delivery,'OperationWorker',Worker)
    assert delivery.run(config,code_fingerprint=lambda:'new'if calls else'loaded',settle_seconds=0) is True
    assert len(calls)==1
    with Session(engine)as db:
        rows=db.query(PipelineTask).order_by(PipelineTask.id).all()
        assert [r.status for r in rows]==['completed','local_queued']
        assert rows[1].lease_owner is None
    # The replacement can acquire the same lock after the old worker returns.
    with (settings.runtime_root/'local-delivery.lock').open('a+')as lock:
        lock_exclusive(lock.fileno())


def test_replacement_keeps_config_and_uses_fresh_bytecode_cache(tmp_path,monkeypatch):
    from types import SimpleNamespace
    import subprocess
    import sys
    import oa_knowledge.local_delivery_worker as delivery
    runtime=tmp_path/'runtime';runtime.mkdir()
    config=tmp_path/'synthetic.yaml';config.write_text('synthetic: true')
    monkeypatch.setattr(sys,'argv',['local-delivery',str(config)])
    monkeypatch.setattr(delivery,'run',lambda path:True)
    monkeypatch.setattr(delivery,'load_settings',lambda path:SimpleNamespace(runtime_root=runtime))
    monkeypatch.setattr(delivery,'package_fingerprint',lambda:'a'*64)
    calls=[]
    monkeypatch.setattr(subprocess,'Popen',lambda args,**kwargs:calls.append((args,kwargs)))
    delivery.main()
    args,options=calls[0]
    assert args[-1]==str(config.resolve()) and args[4]=='oa_knowledge.local_delivery_worker'
    assert options['cwd']==str(config.parent)
    assert options['env']['PYTHONPYCACHEPREFIX']==str(runtime/'code-cache'/('a'*16))
