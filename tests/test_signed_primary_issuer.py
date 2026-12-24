from oa_knowledge.source_library import _signed_primary_issuer


def test_report_byline_requires_matching_cover_and_date():
    body = '# 示例报告\n示例市人民法院\n（2026年1月）'
    assert _signed_primary_issuer('示例报告.pdf', body) == '示例市人民法院'
    assert _signed_primary_issuer('另一报告.pdf', body) is None
    assert _signed_primary_issuer('示例报告.pdf', body.replace('（2026年1月）', '牵头单位')) is None


def test_notice_seal_requires_matching_dated_signature():
    body = ('# 示例通知\n示例市示范区文化\n2026年1月2日\n'
            '<details>\n<summary>seal</summary>\n示例市示范区文化局\n12345678\n</details>')
    assert _signed_primary_issuer('示例通知.doc', body) == '示例市示范区文化局'
    assert _signed_primary_issuer('示例通知.doc', body.replace('文化\n', '财政\n')) is None


def test_enterprise_committee_cannot_supply_public_agency_byline():
    body = '# 示例报告\n示例市示范集团有限公司委员会\n（2026年1月）'
    assert _signed_primary_issuer('示例报告.pdf', body) is None
