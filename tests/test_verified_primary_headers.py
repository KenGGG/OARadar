import json
import pytest
from PIL import Image
from sqlalchemy import select
from sqlalchemy.orm import Session
from oa_knowledge.db.models import ArchivedFile, OAManifestItem, TitleReviewEvidence
from oa_knowledge.source_library import classify_library_item
from oa_knowledge.archive.integrity import sha256_file
from test_source_library import setup_case
from test_library_review_evidence import add_preview
from test_internal_body_source import enable_external_routing


def test_authoritative_copy_prefix_preserves_exact_title_match():
    from types import SimpleNamespace
    from oa_knowledge.source_library import _title_primary_file_ids
    source = SimpleNamespace(id=1, download_status='verified', file_role='direct_attachment',
                             original_name='（以此为准）关于合成事项的函.pdf')
    assert _title_primary_file_ids([source], '【传阅】关于合成事项的函（由合成人原发）') == {1}
    assert not _title_primary_file_ids([source], '关于其他事项的函')
    source.original_name = '（以此为准）合成函[2025]7号---关于合成事项的函（盖章版）.pdf'
    assert _title_primary_file_ids([source], '【1月28日】关于合成事项的函（由合成人原发）') == {1}
    source.original_name = '（盖章后）关于合成事项的函.pdf'
    assert _title_primary_file_ids([source], '关于合成事项的函（由合成人原发）') == {1}
    source.original_name = '（盖章后）附件：关于合成事项的函.pdf'
    assert not _title_primary_file_ids([source], '关于合成事项的函')


def test_submission_title_matches_only_one_verified_report():
    from types import SimpleNamespace
    from oa_knowledge.source_library import _title_primary_file_ids

    title = '关于向合成集团报送我司2025年合成工作完成情况的报告'
    report = SimpleNamespace(id=1, download_status='verified', file_role='direct_attachment',
                             original_name='2025年合成工作完成情况的报告V2.docx')
    reference = SimpleNamespace(id=2, download_status='verified', file_role='direct_attachment',
                                original_name='关于报送合成工作完成情况的通知.pdf')
    assert _title_primary_file_ids([report, reference], title) == {1}
    reference.original_name = '2025年合成工作完成情况的报告V3.pdf'
    assert not _title_primary_file_ids([report, reference], title)
    report.download_status = 'failed'
    assert _title_primary_file_ids([report, reference], title) == {2}


@pytest.mark.parametrize('caption', [
    '合成监管局关于报送区人大第123号代表建议答复的函',
    '合成监管局关于合成业务办理情况的函',
])
def test_numbered_cover_over_embedded_issuer(tmp_path, caption):
    title = f'【文件传阅】{caption}(由合成人原发)'
    body = f'# 合成监管局\nB类\n合监函〔2025〕7号\n# {caption}\n发文单位：合成集团'
    settings, engine = setup_case(tmp_path, title, body)
    with Session(engine) as db:
        enable_external_routing(db)
        result = classify_library_item(db, settings, db.scalar(select(OAManifestItem)))
        assert result['source_organizations'] == ['合成监管局']
        assert result['library_primary_basis'] == 'numbered_letter_cover'
        assert not result['needs_review']


def header_case(tmp_path, **change):
    settings,engine=setup_case(tmp_path,'合成来文','合成主文')
    proof=settings.data_root/'synthetic-header.png';proof.parent.mkdir(parents=True,exist_ok=True)
    Image.new('RGB',(100,100),'white').save(proof)
    with Session(engine) as db:
        enable_external_routing(db)
        f=db.scalar(select(ArchivedFile));f.file_role='official_body'
        record=dict(file_id=str(f.id),source_sha256=f.sha256,page=1,
                    page_image_relpath=proof.relative_to(settings.data_root).as_posix(),page_image_sha256=sha256_file(proof),
                    method='visual_header',verified=True,issuers=['澄川市合成局','澄川市另一合成办公室'])
        record.update(change)
        row=db.scalar(select(OAManifestItem));add_preview(db,row,'',source='verified_local_body',verified_attachment_headers=[record])
        db.commit()
    return settings,engine,proof


@pytest.mark.parametrize("method", ["visual_header", "visual_seal", "visual_imprint"])
def test_item_dossier_binds_header_to_verified_primary_and_invalidates_on_image_change(tmp_path, method):
    from sqlalchemy.orm import sessionmaker
    from oa_knowledge.classification.evidence_dossier import DatabaseEvidenceDossierLoader, dossier_material_signature
    from oa_knowledge.classification.per_item_classifier import classify_dossier
    from oa_knowledge.classification.private_config import load_private_classification_config
    from oa_knowledge.web.workflow_views import update_item_classification
    from test_classification_private_config import _write_private_config

    settings, engine, proof = header_case(tmp_path, issuers=["SRA"])
    settings.classification_private_dir = _write_private_config(tmp_path / "private")
    config = load_private_classification_config(settings.classification_private_dir).config
    try:
        with Session(engine) as db:
            item_id = db.scalar(select(ArchivedFile)).oa_item_id
            if method != "visual_header":
                preview = db.scalar(select(TitleReviewEvidence))
                payload = json.loads(preview.payload_json)
                record = payload.pop("verified_attachment_headers")[0]
                record.update(method=method, page=2)
                cache = settings.data_root / "verified-header-evidence" / record["source_sha256"] / "header.json"
                cache.parent.mkdir(parents=True)
                cache.write_text(json.dumps(record), encoding="utf-8")
                preview.payload_json = json.dumps(payload)
                db.commit()
        update_item_classification(settings, item_id, content_origin="external", business_category=None,
                                   canonical_issuer="Synthetic Records Authority", reason="synthetic seed", engine=engine)
        loader = DatabaseEvidenceDossierLoader(sessionmaker(engine), settings, config)
        dossier = loader("done:synthetic")
        assert dossier.verified_header_issuers == ("SRA",)
        proposal = classify_dossier(dossier, config)
        assert proposal.canonical_issuer == "Synthetic Records Authority"
        assert proposal.origin_evidence_source == ("document_header" if method == "visual_header" else method)
        signature = dossier_material_signature(dossier)
        assert dossier_material_signature(loader("done:synthetic", load_text=False)) == signature
        proof.write_bytes(b"synthetic changed page")
        changed = loader("done:synthetic", load_text=False)
        assert changed.verified_header_issuers == ()
        assert dossier_material_signature(changed) != signature
    finally:
        engine.dispose()


def test_full_primary_header_overrides_incomplete_parser_names_and_is_hash_bound(tmp_path):
    settings,engine,proof=header_case(tmp_path)
    with Session(engine) as db:
        row=db.scalar(select(OAManifestItem));result=classify_library_item(db,settings,row)
        assert result['source_organizations']==['澄川市合成局','澄川市另一合成办公室']
        assert result['classification_source']=='verified_primary_header' and result['library_primary_basis']=='verified_header'
        assert not result['needs_review']
        db.commit()
        proof.write_bytes(b'changed')
        changed=classify_library_item(db,settings,row)
        assert changed['classification_source']!='verified_primary_header' and changed['needs_review']


@pytest.mark.parametrize('change', [dict(source_sha256='0'*64),dict(page_image_sha256='0'*64),
    dict(file_id='99999'),dict(verified=False),dict(page=2),dict(method='unverified_ocr'),
    dict(issuers=['合成人']),dict(page_image_relpath='../outside.png')])
def test_invalid_or_unbound_header_fact_never_changes_source(tmp_path,change):
    settings,engine,proof=header_case(tmp_path,**change)
    with Session(engine) as db:
        result=classify_library_item(db,settings,db.scalar(select(OAManifestItem)))
        assert result['classification_source']!='verified_primary_header' and result['needs_review']


def test_a_reference_attachment_cannot_supply_the_primary_header(tmp_path):
    settings,engine,proof=header_case(tmp_path)
    with Session(engine) as db:
        db.scalar(select(ArchivedFile)).file_role='official_attachment';db.commit()
        result=classify_library_item(db,settings,db.scalar(select(OAManifestItem)))
        assert result['classification_source']!='verified_primary_header'


def test_content_bound_header_survives_a_new_body_review_and_reuses_current_file_identity(tmp_path):
    settings,engine,proof=header_case(tmp_path)
    with Session(engine) as db:
        preview=db.scalar(select(TitleReviewEvidence));record=json.loads(preview.payload_json)['verified_attachment_headers'][0]
        record['file_id']='old-copy-identity'
        cache=settings.data_root/'verified-header-evidence'/record['source_sha256']/'header.json'
        cache.parent.mkdir(parents=True);cache.write_text(json.dumps(record),encoding='utf8')
        row=db.scalar(select(OAManifestItem));add_preview(db,row,'新读取的合成正文')
        db.commit()
        result=classify_library_item(db,settings,row)
        assert result['classification_source']=='verified_primary_header'
        assert result['library_primary_file_ids']==[str(db.scalar(select(ArchivedFile)).id)]


def test_explicitly_invalid_current_fact_does_not_fall_back_to_an_older_cache(tmp_path):
    settings,engine,proof=header_case(tmp_path)
    with Session(engine) as db:
        preview=db.scalar(select(TitleReviewEvidence));payload=json.loads(preview.payload_json);record=payload['verified_attachment_headers'][0]
        cache=settings.data_root/'verified-header-evidence'/record['source_sha256']/'header.json'
        cache.parent.mkdir(parents=True);cache.write_text(json.dumps(record),encoding='utf8')
        payload['verified_attachment_headers'][0]['verified']=False;preview.payload_json=json.dumps(payload);db.commit()
        result=classify_library_item(db,settings,db.scalar(select(OAManifestItem)))
        assert result['classification_source']!='verified_primary_header'


@pytest.mark.parametrize('method', ['visual_seal', 'visual_imprint'])
def test_verified_later_page_requires_matching_method_and_image(tmp_path, method):
    from oa_knowledge.source_header_evidence import verified_primary_headers
    settings, engine, proof = header_case(tmp_path)
    with Session(engine) as db:
        source = db.scalar(select(ArchivedFile))
        preview = db.scalar(select(TitleReviewEvidence))
        record = json.loads(preview.payload_json)['verified_attachment_headers'][0]
        record.update(method=method, page=2, issuers=['合成租赁'])
        cache = settings.data_root / 'verified-header-evidence' / source.sha256 / 'header.json'
        cache.parent.mkdir(parents=True)
        cache.write_text(json.dumps(record), encoding='utf8')
        args = (settings, [source], {}, {source.id}, lambda name: name)
        assert verified_primary_headers(*args) is None
        assert verified_primary_headers(*args, method=method)['names'] == ['合成租赁']
        proof.write_bytes(b'changed')
        assert verified_primary_headers(*args, method=method) is None
