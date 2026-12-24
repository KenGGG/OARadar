"""Synthetic regressions for evidence ordering across classification stages."""
from sqlalchemy import select
from sqlalchemy.orm import Session

from oa_knowledge.archive_classification import ArchiveRules
from oa_knowledge.db.models import ArchiveClassificationResult, OAManifestItem
from oa_knowledge.source_library import classifier
from oa_knowledge.source_library.corporate import _corporate_evidence
from test_archive_classification import specification
from test_source_library import setup_case


def test_screening_and_cached_results_stop_before_later_stages(tmp_path, monkeypatch):
    settings, engine = setup_case(tmp_path, "合成事项", "发文单位：合成监管局")

    def unexpected(*args, **kwargs):
        raise AssertionError("classification continued past a terminal stage")

    with Session(engine) as session:
        row = session.scalar(select(OAManifestItem))
        with monkeypatch.context() as patch:
            patch.setattr(classifier, "_load_sources", unexpected)
            classifier.classify_library_item(session, settings, row, "skip")
        assert session.scalar(select(ArchiveClassificationResult)) is None
        first = classifier.classify_library_item(session, settings, row)
        session.commit()
        monkeypatch.setattr(classifier, "_body_issuers", unexpected)
        assert classifier.classify_library_item(session, settings, row) == first
        assert len(list(session.scalars(select(ArchiveClassificationResult)))) == 1
    engine.dispose()


def test_corporate_candidates_preserve_title_then_attachment_order():
    rules = ArchiveRules(specification())
    bodies = ["# 合成集团\n关于合成事项的通知\n正文", "# 合成租赁\n关于合成事项的通知\n正文"]
    candidates = _corporate_evidence(rules, "合成租赁董事会", bodies + bodies)
    assert [(category, record["id"]) for category, record in candidates] == [("SELF", "S"), ("GROUP", "G")]


def test_native_external_evidence_precedes_links_and_omits_ocr(monkeypatch):
    rules = ArchiveRules(specification())
    docs = classifier._Documents(
        bodies=["合成正文", "合成识别文本"], ocr={"合成识别文本"},
        joint_issuers=("合成联合机构",), drafting_agency="合成拟文单位",
        inspection_issuer="合成巡视机构", approval_issuers={"合成签批单位"},
    )
    links = classifier._Links(edoc_issuers=("合成公文交换机构",))

    def native(rules, title, filenames, bodies):
        assert bodies == ["合成正文"]
        return [("合成正文机构", False)]

    def selected():
        hints, _ = classifier._native_external_hints(rules, "合成事项", docs, links)
        return hints

    monkeypatch.setattr(classifier, "_external_evidence", native)
    assert selected() == [("合成正文机构", False)]
    monkeypatch.setattr(classifier, "_external_evidence", lambda *args: [])
    assert selected() == [("合成公文交换机构", True)]
    links.edoc_issuers = ()
    assert selected() == [("合成联合机构", True)]
    docs.joint_issuers = ()
    assert selected() == [("合成拟文单位", True)]
    docs.drafting_agency = None
    assert selected() == [("合成巡视机构", True)]
    docs.inspection_issuer = None
    assert selected() == [("合成签批单位", True)]
    docs.approval_issuers.add("合成其他单位")
    assert selected() == []
