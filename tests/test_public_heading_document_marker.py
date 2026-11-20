from oa_knowledge.archive_classification import ArchiveRules
from oa_knowledge.source_library import _external_evidence
from test_archive_classification import specification


def test_misplaced_document_marker_is_corrected_only_with_an_independent_signature():
    name = '澄川市星浦区、澄川开发区合成联席会议办公室'
    bad = '澄川市星浦区、澄川开发区文件合成联席会议办公室'
    body = bad+'\n关于合成事项的通知\n合成正文\n'+name+'\n2026年11月5日'
    found = _external_evidence(ArchiveRules(specification()), '', [], [body])
    assert {n for n, _ in found} == {name}


def test_unconfirmed_layout_text_does_not_create_a_fictitious_institution():
    body = '澄川市星浦区、澄川开发区文件合成联席会议办公室\n关于合成事项的通知\n2026年11月5日'
    assert not _external_evidence(ArchiveRules(specification()), '', [], [body])


def test_registered_institution_may_legitimately_contain_document_word():
    spec = specification()
    name = '澄川市合成文件管理办公室'
    spec['mappings']['external_organizations'].append(dict(id='E2', name=name, issuer_name_pattern=name))
    assert (name, False) in _external_evidence(ArchiveRules(spec), name+'关于合成事项的通知', [], [])
