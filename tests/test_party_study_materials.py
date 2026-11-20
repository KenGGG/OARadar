import json
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session
from oa_knowledge.db.models import ArchiveClassificationPlan, OAManifestItem
from oa_knowledge.source_library import classify_library_item
from test_source_library import setup_case


@pytest.mark.parametrize('title,body,learning', [
    ('【文件传阅】合成区党工委、区委常委会会议（第40次）学习材料', '总书记合成理论学习正文。'*40, True),
    ('合成公司党委会议学习资料', '党中央合成理论学习正文。'*40, True),
    ('合成区常委会会议学习材料', '会议签到表\n姓名 部门', False),
    ('业务软件培训学习资料', '总书记合成理论学习正文。'*40, False),
])
def test_party_meeting_study_requires_substantial_theory_body(tmp_path, title, body, learning):
    settings, engine = setup_case(tmp_path, title, body)
    with Session(engine) as db:
        plan = db.scalar(select(ArchiveClassificationPlan));spec=json.loads(plan.spec_json)
        spec['learning_materials']={'title_pattern':'主题党日学习材料','body_pattern':'总书记|党中央','series':'合成专题学习资料'}
        plan.spec_json=json.dumps(spec,ensure_ascii=False);db.flush()
        result=classify_library_item(db,settings,db.scalar(select(OAManifestItem)))
        assert (result['archive_category_id']=='PUBLICATION') is learning
        if learning:
            assert result['archive_series']=='合成专题学习资料' and not result['needs_review']
