from types import SimpleNamespace
import json
import importlib.util
from pathlib import Path

spec = importlib.util.spec_from_file_location('ready_repairs', Path(__file__).parents[1]/'tools/drain_ready_delivery_repairs.py')
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def task(stage, identity='delivery-repair-v1:synthetic'):
    return SimpleNamespace(stage=stage, idempotency_key=identity, payload_json=json.dumps({'repair_file_ids':[1]}))


def test_never_claims_unfinished_parse_or_oa_tasks():
    assert not module.ready(task('parse'), {1:'queued'})
    assert not module.ready(task('parse'), {1:'failed'})
    assert not module.ready(task('done_capture_and_archive'), {1:'completed'})
    assert not module.ready(task('classify', 'ordinary-task'), {})


def test_ready_products_follow_normal_local_stages():
    assert module.ready(task('parse'), {1:'completed'})
    assert module.ready(task('parse'), {1:'skipped'})
    assert module.ready(task('index_publish'), {})


def test_operator_parse_permission_is_limited_to_named_repair_tasks():
    selected = task('parse')
    selected.id = 55
    assert module.ready(selected, {1:'queued'}, parse_task_ids=(55,))
    assert not module.ready(selected, {1:'queued'}, parse_task_ids=(56,))
    assert not module.ready(task('done_capture_and_archive'), {}, parse_task_ids=(55,))
