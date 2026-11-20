import hashlib
import json
from sqlalchemy import select
from sqlalchemy.orm import Session
from oa_knowledge.db.models import ArchiveClassificationPlan, ArchivedFile, OAItem, OAManifestItem, ParseArtifact
from oa_knowledge.source_library import classify_library_item, source_directory
from test_archive_classification import specification
from test_source_markdown_service import _seed


def setup_case(tmp_path, title, body):
    settings, engine, source_id, _ = _seed(tmp_path)
    with Session(engine) as db:
        source=db.get(ArchivedFile,source_id)
        source.original_name='合成附件.pdf'
        item=db.get(OAItem,source.oa_item_id);item.title=title
        row=OAManifestItem(oa_item_key=item.oa_item_key,workitem_id_text='-90001',title=title,
            initiated_at=item.initiated_at,list_page=1,processing_status='downloaded')
        db.add(row)
        raw=json.dumps(specification(),ensure_ascii=False)
        db.add(ArchiveClassificationPlan(version='synthetic',spec_json=raw,source_sha256=hashlib.sha256(raw.encode()).hexdigest(),active=True))
        artifact=db.scalar(select(ParseArtifact))
        path=settings.cache_root/artifact.output_relpath;path.write_text(body,encoding='utf8')
        artifact.product_sha256=hashlib.sha256(path.read_bytes()).hexdigest()
        db.commit()
    return settings,engine


def test_resource_submission_requires_own_named_filled_sheet(tmp_path):
    title = '关于报送合成园区资源梳理表的事项'
    settings, engine = setup_case(tmp_path, title, '| 合成园区资源梳理表 |\n| 1 | 合成类别 | 融资租赁 | 金融服务 |')
    with Session(engine) as db:
        row = db.scalar(select(OAManifestItem))
        source = db.scalar(select(ArchivedFile))
        assert classify_library_item(db, settings, row)['archive_category_id'] == 'UNKNOWN'
        source.original_name = '合成园区资源梳理表（合成租赁）.xlsx'
        db.flush()
        assert classify_library_item(db, settings, row)['archive_category_id'] == 'SELF'


def test_registered_company_letterhead_with_formal_notice_is_source(tmp_path):
    settings, engine = setup_case(tmp_path, '合成通知', '# 合成集团\n\n关于合成事项的通知\n正文内容')
    with Session(engine) as db:
        from oa_knowledge.source_library import _corporate_evidence
        from oa_knowledge.archive_classification import ArchiveRules
        plan = db.scalar(select(ArchiveClassificationPlan))
        matches = _corporate_evidence(ArchiveRules(json.loads(plan.spec_json)), '', ['# 合成集团\n关于合成事项的通知\n正文'])
        assert len(matches) == 1 and matches[0][0] == 'GROUP'


def test_foreign_affairs_group_in_title_requires_matching_official_body_filename():
    from oa_knowledge.archive_classification import ArchiveRules
    from oa_knowledge.source_library import _external_evidence

    rules = ArchiveRules(specification())
    issuer = '澄川市新型冠状病毒肺炎疫情防控指挥部办公室外事港澳台组'
    caption = f'{issuer}关于开展合成督导工作的通知'
    title = f'【8月31日】{caption}'
    assert (issuer, False) in _external_evidence(rules, title, [f'（正文）{caption}.ceb'], [])
    assert (issuer, False) not in _external_evidence(rules, title, [f'（附件）{caption}.ceb'], [])
    assert (issuer, False) not in _external_evidence(rules, title, [f'（正文）{caption}（修订）.ceb'], [])


def test_foreign_affairs_reminder_uses_issuing_office_not_upstream_authority():
    from oa_knowledge.archive_classification import ArchiveRules
    from oa_knowledge.source_library import _external_evidence

    rules = ArchiveRules(specification())
    body = (
        '【温馨提示】接市委外办通知，按照中央港澳办要求，启用新版港澳系统。\n'
        '一、请将出访材料报送我办。\n二、合成要求。\n如有疑问，请咨询区委外办合成人。'
    )
    assert _external_evidence(rules, '温馨提示', [], [body]) == [('区委外办', True)]
    assert not _external_evidence(rules, '温馨提示', [], [body.replace('报送我办', '请自行留存')])
    assert not _external_evidence(rules, '其他提示', [], [body])


def test_national_security_poster_uses_repeated_publisher_imprint():
    from oa_knowledge.archive_classification import ArchiveRules
    from oa_knowledge.source_library import _external_evidence

    rules = ArchiveRules(specification())
    title = '2099年全民国家安全教育日宣传海报'
    body = (
        '## 2099年415海报/合成一.jpg\n4·15全民国家安全教育日\n国安宣工作室\n'
        '## 2099年415海报/合成二.jpg\n合成宣传文字\n国安宣工作室\n'
    )
    assert _external_evidence(rules, title, [], [body]) == [('国安宣工作室', True)]
    assert not _external_evidence(rules, title, [], [body.replace('2099年415', '2098年415')])
    assert not _external_evidence(rules, title, [], [body.replace('国安宣工作室', '合成工作室', 1)])


def test_unparsed_forwarded_word_requires_matching_letter_and_dated_issuer(tmp_path):
    from types import SimpleNamespace
    from zipfile import ZipFile
    from oa_knowledge.archive.integrity import sha256_file
    from oa_knowledge.archive_classification import ArchiveRules
    from oa_knowledge.source_library import _unparsed_forwarded_word_issuer

    rules = ArchiveRules(specification())
    caption = '关于商请协助开展合成项目的函'
    title = f'（转发）{caption}（由合成人员原发）'
    path = tmp_path / 'originals' / 'synthetic.docx'
    path.parent.mkdir()
    settings = SimpleNamespace(data_root=tmp_path)
    source = SimpleNamespace(download_status='verified', file_role='official_body',
                             original_name=caption + '.docx', local_relpath='originals/synthetic.docx')

    def write_document(lines):
        paragraphs = ''.join(f'<w:p><w:r><w:t>{line}</w:t></w:r></w:p>' for line in lines)
        document = ('<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                    f'<w:body>{paragraphs}</w:body></w:document>')
        with ZipFile(path, 'w') as package:
            package.writestr('word/document.xml', document)
        source.sha256 = sha256_file(path)

    opening = [caption[:-3], caption[-3:], '各单位：', '请予协助。']
    signoff = ['合成监管局', '2099年1月2日']
    write_document(opening + signoff)
    assert _unparsed_forwarded_word_issuer(settings, rules, title, source) == '合成监管局'
    assert not _unparsed_forwarded_word_issuer(settings, rules, caption, source)
    source.sha256 = '0' * 64
    assert not _unparsed_forwarded_word_issuer(settings, rules, title, source)
    write_document(opening + ['附件1'] + signoff)
    assert not _unparsed_forwarded_word_issuer(settings, rules, title, source)


def test_joint_district_cover_binds_native_html_to_notice(tmp_path):
    from types import SimpleNamespace
    from oa_knowledge.archive.integrity import sha256_file
    from oa_knowledge.archive_classification import ArchiveRules
    from oa_knowledge.source_library import _joint_district_cover_issuers

    rules = ArchiveRules(specification())
    caption = '关于配合巡视工作提供合成资料的通知'
    label = '区委、党工委、管委会（文电法规处承办）'
    path = tmp_path / 'originals' / 'synthetic.htm'
    path.parent.mkdir()
    path.write_text(f'<table><tr><td>公文交换表</td></tr><tr><td>文件标题</td><td>{caption}</td></tr>'
                    f'<tr><td>来文单位</td><td>{label}</td><td></td><td>拟文单位</td><td>文电法规处</td></tr></table>',
                    encoding='utf-8')
    source = SimpleNamespace(download_status='verified', file_role='official_attachment',
                             original_name=label + '-文件呈批表.htm', local_relpath='originals/synthetic.htm',
                             sha256=sha256_file(path))
    settings = SimpleNamespace(data_root=tmp_path)
    assert len(_joint_district_cover_issuers(settings, rules, '【特提件】' + caption, source)) == 3
    assert not _joint_district_cover_issuers(settings, rules, caption.replace('合成', '另一'), source)
    source.sha256 = '0' * 64
    assert not _joint_district_cover_issuers(settings, rules, caption, source)


def test_municipal_approval_cover_requires_explicit_incoming_agency():
    from oa_knowledge.archive_classification import ArchiveRules
    from oa_knowledge.source_library import _municipal_approval_cover_issuer

    rules = ArchiveRules(specification())
    caption = '合成同志在《合成报告》“合成议题”上的批示'
    title = f'【文件传阅】{caption}（由合成人员原发）'
    filename = caption + ' - 文件呈批表.pdf'
    table_caption = caption.replace('“', '"').replace('”', '"')
    body = ('文件呈批表\n<table>'
            f'<tr><td>文件标题</td><td>{table_caption}</td></tr>'
            '<tr><td>来文文号</td><td>合成批[2099]1号</td></tr>'
            '<tr><td>来文单位</td><td>市委办公厅</td></tr></table>')
    assert _municipal_approval_cover_issuer(rules, title, filename, body) == '中共澄川市委办公厅'
    assert not _municipal_approval_cover_issuer(rules, title, filename, body.replace('来文单位', '抄送单位'))
    assert not _municipal_approval_cover_issuer(rules, title, filename, body.replace('合成议题', '另一议题'))
    forwarded = body.replace('>市委办公厅</td></tr></table>', '>合成同志处</td></tr>'
                             f'<tr><td colspan="4">【内容摘要】市委办公厅转来{table_caption}。</td></tr></table>')
    assert _municipal_approval_cover_issuer(rules, title, filename, forwarded, dispatch_code='合成批〔2099〕1号') == '中共澄川市委办公厅'
    assert not _municipal_approval_cover_issuer(rules, title, filename, forwarded)
    assert not _municipal_approval_cover_issuer(rules, title, filename, forwarded, dispatch_code='合成批〔2099〕2号')


def test_external_reporting_category_requires_relay_and_matching_scope():
    from oa_knowledge.archive_classification import ArchiveRules
    from oa_knowledge.source_library import _external_reporting_category

    rules = ArchiveRules(specification())
    caption = '关于填报区属国企涉税务问题清单的通知'
    title = caption + '（由合成人员原发）'
    body = '| 区属国企涉税务问题清单 | 涉及的税种 |'
    assert _external_reporting_category(rules, title, [body], None)
    assert not _external_reporting_category(rules, caption, [body], None)
    assert not _external_reporting_category(rules, title, [body.replace('区属国企', '合成公司')], None)
    audit_title = '（急）梳理提供审计相关材料（由合成人员原发）'
    request = ('请各企业梳理提供2023年上级部门专项审计（外单位）、国资局及其他监管单位开展的检查报告，'
               '以及整改报告和佐证材料，9月16日前提交。')
    assert _external_reporting_category(rules, audit_title, [], request)
    assert not _external_reporting_category(rules, audit_title, [], request.replace('上级部门专项审计（外单位）、国资局及其他监管单位', '公司内部'))


def test_government_circulation_category_requires_matching_document():
    from oa_knowledge.archive_classification import ArchiveRules
    from oa_knowledge.source_library import _government_circulation_category

    rules = ArchiveRules(specification())
    caption = '关于明确合成同志负责工作的通知'
    title = f'【文件传阅】{caption}（由合成人员原发）'
    body = ('发文呈批表\n<table>'
            f'<tr><td>文件标题</td><td>{caption}</td></tr>'
            '<tr><td>经开发区党工委、区委同意，明确工作分工。</td></tr>'
            '</table>\n文电法规科')
    assert _government_circulation_category(rules, title, [body])
    assert not _government_circulation_category(rules, title, [])
    assert not _government_circulation_category(rules, title, [body.replace('合成同志', '其他同志')])
    assert not _government_circulation_category(rules, title, [body.replace('开发区党工委、区委', '公司办公室')])


def test_government_circulation_meeting_decision_requires_circulation_and_issuance():
    from oa_knowledge.archive_classification import ArchiveRules
    from oa_knowledge.source_library import _government_circulation_category

    rules = ArchiveRules(specification())
    caption = '关于研究合成事项的会议议定事项'
    body = ('发文呈批表\n<table>'
            f'<tr><td>文件标题</td><td>{caption}</td></tr>'
            '<tr><td>办文编号</td><td>埔委议定事项[2099]1号</td></tr>'
            '<tr><td>此议定事项业经合成同志同意，现予以印发。</td></tr></table>')
    assert _government_circulation_category(rules, '【文件传阅】' + caption, [body])
    assert not _government_circulation_category(rules, caption, [body])
    assert not _government_circulation_category(rules, '【文件传阅】' + caption, [body.replace('现予以印发', '拟呈报审批')])


def test_district_workbook_contact_requires_explicit_sender_in_follow_up():
    from oa_knowledge.archive_classification import ArchiveRules
    from oa_knowledge.source_library import _district_workbook_request_contact

    rules = ArchiveRules(specification())
    quote = ('接省国资委通知，根据国务院国资委、省政府专项工作要求，'
             '请填报《工作进度表》，通过OA及合政通报给区国资局经办人员。'
             '（联系人：合成人；联系电话：12345678）')
    initial = '来文称：' + quote
    follow_up = '国资局合政通转来通知，称，' + quote
    assert _district_workbook_request_contact(rules, initial) == ('合成人', '12345678')
    assert _district_workbook_request_contact(rules, follow_up, explicit_sender=True) == ('合成人', '12345678')
    assert not _district_workbook_request_contact(rules, initial, explicit_sender=True)
    assert not _district_workbook_request_contact(rules, follow_up.replace('报给区国资局', '报给其他单位'), explicit_sender=True)


def test_district_inspection_issuer_requires_first_person_request_and_same_assigned_item():
    from oa_knowledge.archive_classification import ArchiveRules
    from oa_knowledge.source_library import _district_inspection_request_issuer

    rules = ArchiveRules(specification())
    caption = '合成资本保值增值情况'
    title = f'【巡视-4月10日】关于填报《{caption}》的通知（由合成人员原发）'
    filename = f'17-1 {caption}.jpg'
    item = f'6.{caption}（填报附件1）；（区国资局）'
    body = f'| {item} |\n| --- |'
    request = ('接省委巡视组第十七批调阅材料通知：请各集团于4月10日上午10:00前通过OA报送我局，'
               f'也可先行报送统评考核科。资料清单如下：{item}')
    assert _district_inspection_request_issuer(rules, title, filename, body, request) == '澄川开发区国资局'
    assert not _district_inspection_request_issuer(rules, title, filename, body, request.replace('我局', '区局'))
    assert not _district_inspection_request_issuer(rules, title, filename, body, request.replace('4月10日', '4月11日'))
    assert not _district_inspection_request_issuer(rules, title, filename, body.replace('区国资局', '其他机构'), request)


def test_exchange_notice_drafting_agency_requires_matching_caption_and_deadline():
    from oa_knowledge.archive_classification import ArchiveRules
    from oa_knowledge.source_library import _exchange_notice_drafting_agency

    rules = ArchiveRules(specification())
    caption = '关于合成事项公开挂牌处置的通知'
    title = f'【4月10日】{caption}（由合成人员原发）'
    companion = f'文件分送表（{caption}）.ofd'
    body = ('## 基础信息\n<table>'
            f'<tr><td>文件标题</td><td colspan="5">(转发)文件分送表({caption})</td></tr>'
            '<tr><td>拟文单位</td><td>合成监管局</td><td>来文单位</td><td></td></tr>'
            '<tr><td>交换类型</td><td>外部文</td></tr>'
            '<tr><td>内容摘要</td><td>请于2099年4月10日下班前将意见书面报告我局。</td></tr></table>')
    assert _exchange_notice_drafting_agency(rules, title, '公文交换表.png', companion, body) == '合成监管局'
    assert not _exchange_notice_drafting_agency(rules, title, '公文交换表.png', companion, body.replace('4月10日', '4月11日'))
    assert not _exchange_notice_drafting_agency(rules, title, '公文交换表.png', '文件分送表（另一事项）.ofd', body)
    assert not _exchange_notice_drafting_agency(rules, title, '公文交换表.png', companion, body.replace('来文单位</td><td>', '来文单位</td><td>合成其他局'))


def test_audit_relay_uses_explicit_sender_and_preserves_unmapped_audit_office():
    from oa_knowledge.archive_classification import ArchiveRules
    from oa_knowledge.source_library import _external_evidence

    spec = specification()
    spec['mappings']['external_organizations'][0]['issuer_name_pattern'] = '区国资局'
    rules = ArchiveRules(spec)
    relay = '您好。区国资局来文称，接市国资委通知，请提交合成材料。'
    assert ('合成监管局', True) in _external_evidence(rules, '关于报送审计相关材料的通知', [], [relay])
    assert ('合成监管局', True) not in _external_evidence(
        rules, '关于报送审计相关材料的通知', [], [relay.replace('来文称', '负责收集')])
    notice = '（二次办理）省审计厅紧急通知，要求补充提交相关材料。'
    assert ('省审计厅', True) in _external_evidence(rules, '合成审计资料需求清单', [], [notice])
    assert ('省审计厅', True) not in _external_evidence(rules, '合成会议纪要', [], [notice])


def test_audit_statistics_notice_requires_year_and_printed_audit_bureau():
    from oa_knowledge.archive_classification import ArchiveRules
    from oa_knowledge.source_library import _external_evidence

    rules = ArchiveRules(specification())
    title = '关于开展2025年度合成样表校对的通知'
    body = (
        '## 关于开展 2025 年度内部审计\n## 统计工作的通知\n区属各有关单位:\n'
        '合成正文。\n请请核验2025年合成样表。\n合成附件。\n'
        '澄川市星浦区审计局\n合成印章。'
    )
    expected = ('澄川市星浦区审计局', True)
    assert expected in _external_evidence(rules, title, [], [body])
    assert expected not in _external_evidence(rules, title.replace('2025', '2024'), [], [body])
    assert expected not in _external_evidence(rules, title, [], [body.replace('澄川市星浦区审计局', '')])


def test_regulatory_rating_uses_explicit_alliance_notice():
    from oa_knowledge.archive_classification import ArchiveRules
    from oa_knowledge.source_library import _external_evidence

    rules = ArchiveRules(specification())
    title = '监管评级初评结果，如有意见请在周一前反馈给联盟秘书处'
    body = '收联盟通知，我司2025年度监管评级省局初评结果为合成值。\n省局主要扣分项如下：'
    assert ('联盟', True) in _external_evidence(rules, title, [], [body])
    assert not _external_evidence(rules, title, [], [body.removeprefix('收联盟通知，')])


def test_leadership_instruction_uses_office_from_title_bound_routing_form():
    from oa_knowledge.archive_classification import ArchiveRules
    from oa_knowledge.source_library import _external_evidence

    rules = ArchiveRules(specification())
    title = '合成人同志在《合成报》上所作批示'
    body = (
        f'<table><tr><td>标题</td><td>{title}</td></tr>'
        '<tr><td>编号</td><td>合成批〔2025〕9号</td></tr>'
        '<tr><td>批示内容: 合成说明</td><td>拟办意见: 合成办理</td></tr></table>\n'
        '## 领导批示办理表\n紧急程度: 密级:\n中共澄川市委办公厅文电处\n来源:《合成报》'
    )
    expected = ('中共澄川市委办公厅文电处', True)
    assert expected in _external_evidence(rules, title, [], [body])
    assert expected not in _external_evidence(rules, '另一条合成批示', [], [body])
    assert expected not in _external_evidence(rules, title, [], [body.replace('合成批〔2025〕9号', '无')])


def test_appliance_subsidy_invitation_requires_dated_seal():
    from oa_knowledge.archive_classification import ArchiveRules
    from oa_knowledge.source_library import _external_evidence

    rules = ArchiveRules(specification())
    title = '关于邀请参加合成家电补贴活动的函'
    body = (
        f'# {title}\n区属各单位、街镇、企事业单位:\n合成正文。\n专此函达。\n'
        '<details>\n<summary>seal</summary>\n澄川市星浦区商务号\n</details>\n2025年3月4日'
    )
    assert ('澄川市星浦区商务局', True) in _external_evidence(rules, title, [], [body])
    assert not _external_evidence(rules, title, [], [body.rsplit('\n', 1)[0]])
    assert not _external_evidence(rules, title, [], [body.replace('<summary>seal</summary>', '')])


def test_split_special_work_issuer_requires_caption_and_date():
    from oa_knowledge.archive_classification import ArchiveRules
    from oa_knowledge.source_library import _external_evidence

    rules = ArchiveRules(specification())
    for title, audience, first, second, issuer in [
        ('关于开展《反有组织犯罪法》合成宣传活动的通知', '各成员单位',
         '中共澄川市星浦区委平安星浦建设', '领导小组办公室（代章）',
         '中共澄川市星浦区委平安星浦建设领导小组办公室'),
        ('合成的为基层减负工作机制若干措施', '各区委、区政府，市直局以上单位',
         '市层面整治形式主义', '为基层减负专项工作机制',
         '市层面整治形式主义为基层减负专项工作机制'),
    ]:
        body = f'# {title}\n{audience}：\n合成正文。\n{first}\n{second}\n2025年3月4日'
        assert (issuer, True) in _external_evidence(rules, title, [], [body])
        assert (issuer, True) not in _external_evidence(rules, title + '（合成修订稿）', [], [body])
        assert (issuer, True) not in _external_evidence(rules, title, [], [body.rsplit('\n', 1)[0]])


def test_rural_task_force_uses_heading_with_dated_seal_on_behalf():
    from oa_knowledge.archive_classification import ArchiveRules
    from oa_knowledge.source_library import _external_evidence

    name = '星浦区“百县千镇万村高质量发展工程”乡村振兴专班'
    caption = f'关于调整{name}总召集人的通知'
    body = (
        f'# {name}\n## {caption}\n区委示例工作组成员单位，各镇街，各区属国企：\n'
        '合成正文。\n“百县千镇万村高质量发展工程”\n乡村振兴专班办公室（代章）\n2025年2月3日'
    )
    rules = ArchiveRules(specification())
    assert (name, True) in _external_evidence(rules, caption, [], [body])
    assert (name, True) not in _external_evidence(rules, '其他通知', [], [body])
    assert (name, True) not in _external_evidence(rules, caption, [], [body.rsplit('\n', 1)[0]])


def test_obituary_uses_joint_signature_only_for_matching_person():
    from oa_knowledge.archive_classification import ArchiveRules
    from oa_knowledge.source_library import _external_evidence

    names = ('中共澄川市星浦区委老干部局', '中共澄川开发区工委老干部局')
    body = (
        '## 讣告\n合成人同志因病逝世。\n合成人同志遗体告别仪式另行安排。\n谨此讣告。\n'
        + ' '.join(names)
    )
    rules = ArchiveRules(specification())
    assert set(_external_evidence(rules, '讣告（合成人）', [], [body])) == {(name, True) for name in names}
    assert not _external_evidence(rules, '讣告（另一人）', [], [body])


def test_exhibition_invitation_uses_host_confirmed_by_seal():
    from oa_knowledge.archive_classification import ArchiveRules
    from oa_knowledge.source_library import _external_evidence

    title = '“合成历史文化特展”邀请函'
    body = (
        '## 邀请函\n## 区属各单位:\n由澄川合成博物馆主办的“合成历史文化特展”。\n'
        '恭请拨冗光临！\n<details>\n<summary>seal</summary>\n澄川合成博物馆\n123456789\n</details>'
    )
    rules = ArchiveRules(specification())
    assert ('澄川合成博物馆', True) in _external_evidence(rules, title, [], [body])
    assert not _external_evidence(rules, title, [], [body.replace('主办', '协办')])
    assert not _external_evidence(rules, '“其他历史文化特展”邀请函', [], [body])


def test_split_decree_and_issuing_group_require_matching_caption():
    from oa_knowledge.archive_classification import ArchiveRules
    from oa_knowledge.source_library import _external_evidence

    rules = ArchiveRules(specification())
    decree = '中华人民共和国国务院令\n第9号\n《合成条例》经国务院会议通过，现予公布。\n总理 合成人\n2025年2月3日\n合成条例'
    assert ('国务院', True) in _external_evidence(rules, '合成条例', [], [decree])
    assert ('国务院', True) not in _external_evidence(rules, '其他条例', [], [decree])

    title = '澄川开发区 澄川市星浦区合成事务防控领导小组（指挥部）关于印发《合成方案》的通知'
    notice = (
        f'{title}\n区属各单位：\n合成正文。\n澄川开发区 澄川市星浦区合成事务\n'
        '防控领导小组（指挥部）办公室（代章）\n2025年2月3日'
    )
    name = '澄川开发区、澄川市星浦区合成事务防控领导小组（指挥部）'
    assert (name, True) in _external_evidence(rules, '此件为准 ' + title, [], [notice])
    assert (name, True) not in _external_evidence(rules, title, [], [notice.rsplit('\n', 1)[0]])


def test_news_dateline_requires_matching_item_title():
    from oa_knowledge.archive_classification import ArchiveRules
    from oa_knowledge.source_library import _external_evidence

    rules = ArchiveRules(specification())
    title = '关于合成园区启用的报道'
    article = (
        f'# {title}\n2025-03-04 09:30 来源：新华社\n'
        '合成园区启用\n新华社合成市3月4日电 合成报道正文。'
    )
    assert ('新华社', True) in _external_evidence(rules, title, [], [article])
    assert ('新华社', True) not in _external_evidence(rules, '合成会议纪要', [], [article])
    assert ('新华社', True) not in _external_evidence(rules, title, [], [article.replace('新华社合成市3月4日电', '')])


def test_approval_cover_sender_requires_matching_item_title(tmp_path):
    title = '关于合成事项的批示'
    cover = (
        '文 件 呈 批 表\n密级：普通\n'
        '<table><tr><td>文件标题</td><td colspan="3">关于合成事项的批示</td></tr>'
        '<tr><td>来文单位</td><td colspan="3">合成监管局</td></tr></table>'
    )
    settings, engine = setup_case(tmp_path, title, cover)
    with Session(engine) as db:
        enable_external_routing(db)
        source = db.scalar(select(ArchivedFile))
        source.original_name = '合成区办公室_文件呈批表.pdf'
        source.file_role = 'official_attachment'
        db.flush()
        row = db.scalar(select(OAManifestItem))
        assert classify_library_item(db, settings, row)['source_organizations'] == ['合成监管局']
        row.title = '关于另一合成事项的批示'
        assert classify_library_item(db, settings, row)['needs_review']


def test_approval_cover_identifies_handling_office_for_instruction(tmp_path):
    from test_internal_body_source import enable_external_routing
    settings, engine = setup_case(tmp_path, '合成批示', '⽂ 件 呈 批 表\n密级：普通')
    with Session(engine) as db:
        enable_external_routing(db)
        plan = db.scalar(select(ArchiveClassificationPlan))
        spec = json.loads(plan.spec_json)
        spec['mappings']['external_organizations'][0].update(name='合成区办公室', issuer_name_pattern='合成区办公室')
        plan.spec_json = json.dumps(spec)
        source = db.scalar(select(ArchivedFile))
        source.original_name = '（合成区办公室）文电法规科_文件呈批表.pdf'
        source.file_role = 'official_attachment'
        db.flush()
        row = db.scalar(select(OAManifestItem))
        assert classify_library_item(db, settings, row)['source_organizations'] == ['合成区办公室']


def test_company_reference_does_not_become_letterhead(tmp_path):
    settings, engine = setup_case(tmp_path, '合成材料', '正文')
    with Session(engine) as db:
        from oa_knowledge.source_library import _corporate_evidence
        from oa_knowledge.archive_classification import ArchiveRules
        plan = db.scalar(select(ArchiveClassificationPlan))
        assert not _corporate_evidence(ArchiveRules(json.loads(plan.spec_json)), '', ['参考附件\n合成集团\n关于合成事项的通知'])


def test_registered_external_letterhead_and_iso_signature_are_evidence():
    from oa_knowledge.source_library import _external_evidence
    from oa_knowledge.archive_classification import ArchiveRules
    rules = ArchiveRules(specification())
    assert ('合成监管局', False) in _external_evidence(rules, '合成监管局关于合成事项的通知', [], [])
    body = '\n'.join(['合成正文段落']*18 + ['合成监管局', '2026-10-31'])
    assert ('合成监管局', True) in _external_evidence(rules, '', [], [body])
    assert not _external_evidence(rules, '', [], ['根据合成监管局通知办理；正文提及合成监管局。'])


def test_district_report_opening_identifies_the_reporting_agency():
    from oa_knowledge.source_library import _external_evidence
    from oa_knowledge.archive_classification import ArchiveRules
    rules = ArchiveRules(specification())
    heading = '## 关于 2025 年 8 月星浦区合成服务工作情况的通报'
    audience = '各示例单位：'
    opening = '区合成服务局对全区服务运行开展监测，现将本月合成服务工作情况通报如下：'
    assert _external_evidence(rules, '', [], ['\n'.join([heading, audience, opening])]) == [('星浦区合成服务局', True)]
    assert not _external_evidence(rules, '', [], ['\n'.join([heading, audience, '根据' + opening])])
    assert not _external_evidence(rules, '', [], ['\n'.join([heading, '内部参考：', opening])])


def test_registered_agency_explicit_relay_label_identifies_incoming_source():
    from oa_knowledge.source_library import _external_evidence
    from oa_knowledge.archive_classification import ArchiveRules
    rules = ArchiveRules(specification())
    label = '【合成监管局通过合政通发来附表并要求】请填报合成表格。'
    assert _external_evidence(rules, '', [], [label]) == [('合成监管局', True)]
    assert not _external_evidence(rules, '', [], ['背景说明\n' + label])
    assert not _external_evidence(rules, '', [], [label.replace('发来附表并要求', '收到附表')])
    assert not _external_evidence(rules, '', [], [label.replace('合成监管局', '合成集团')])
    assert _external_evidence(rules, '', [], ['【9月27日】关于合成事项的通知\n' + label.replace('合政通发来附表', '微信转发来材料')]) == [('合成监管局', True)]
    assert not _external_evidence(rules, '', [], ['【合成监管局通过合政通转发来附表】接合成上级机关通知，请办理。'])


def test_corporate_rename_requires_matching_notice_and_explicit_issuer():
    from oa_knowledge.source_library import _external_evidence
    from oa_knowledge.archive_classification import ArchiveRules
    rules = ArchiveRules(specification())
    previous = '合成旧名有限公司'
    caption = '关于' + previous + '更名为合成新名有限公司的公告'
    title = '【文件传阅】' + caption + '（由合成人原发）'
    assert _external_evidence(rules, title, [], [caption + '\n' + previous + '\n2025年1月1日']) == [(previous, True)]
    assert not _external_evidence(rules, title, [], [caption])
    assert not _external_evidence(rules, title, [], ['关于合成事项的公告\n' + previous + '\n2025年1月1日'])


def test_meeting_filing_and_secretariat_imprint_prove_registered_office():
    from oa_knowledge.source_library import _external_evidence
    from oa_knowledge.archive_classification import ArchiveRules
    spec = specification()
    name = '澄川市合成区人民政府办公室'
    spec['mappings']['external_organizations'][0].update(name=name, issuer_name_pattern=name + '|区政府办公室')
    rules = ArchiveRules(spec)
    filing = '区政府办会务科 办文编号：示例会议纪要[2025]7 号'
    assert _external_evidence(rules, '会议议定事项（示例会议纪要[2025]7号）', [], [filing]) == [(name, True)]
    assert not _external_evidence(rules, '会议议定事项（示例会议纪要[2025]8号）', [], [filing])
    imprint = name + '秘书科 2025 年 7 月 1 日印发'
    assert _external_evidence(rules, '合成会议纪要', [], [imprint]) == [(name, True)]
    assert not _external_evidence(rules, '合成参考资料', [], [imprint])


def test_speech_dispatch_uses_registered_imprint_after_distribution():
    from oa_knowledge.source_library import _external_evidence
    from oa_knowledge.archive_classification import ArchiveRules
    spec = specification()
    name = '中共合成区委办公室'
    spec['mappings']['external_organizations'][0].update(name=name, issuer_name_pattern=name)
    rules = ArchiveRules(spec)
    title = '【工作通报】合成同志在会议上的讲话'
    imprint = name + '综合处印发'
    assert _external_evidence(rules, title, [], ['正文\n分送：区属各单位\n' + imprint]) == [(name, True)]
    assert not _external_evidence(rules, title, [], ['正文\n' + imprint])
    assert _external_evidence(rules, title.replace('【工作通报】', '（工作通报04）'), [],
                              ['正文\n分送：区属各单位\n' + name + '综合科印发']) == [(name, True)]


def test_municipal_task_force_formal_heading_identifies_issuer():
    from oa_knowledge.source_library import _external_evidence
    from oa_knowledge.archive_classification import ArchiveRules
    rules = ArchiveRules(specification())
    name = '澄川市合成项目工作专班'
    assert (name, False) in _external_evidence(rules, '', [], [name + '关于印发合成方案的通知'])
    assert not _external_evidence(rules, '', [], ['根据' + name + '要求办理。'])


def test_abbreviated_task_office_requires_dated_signature():
    from oa_knowledge.source_evidence import abbreviated_party_signatures
    date = r'20\d{2}年'
    name = '区合成帮扶合作工作领导小组办公室'
    assert set(abbreviated_party_signatures([name, '2025年7月1日印发'], date)) == {(name, True)}
    assert not abbreviated_party_signatures([name, '合成联系方式'], date)


def test_development_office_party_letterhead_identifies_issuing_body():
    from oa_knowledge.source_library import _external_evidence
    from oa_knowledge.archive_classification import ArchiveRules
    rules = ArchiveRules(specification())
    name = '中共新合澄川知识城开发建设办公室党组'
    assert {n for n, _ in _external_evidence(rules, '', [], [name + '文件\n关于合成工作的通知'])} == {name}
    assert not _external_evidence(rules, '', [], ['根据' + name + '要求办理。'])


def test_external_group_seal_notice_requires_own_party_seal():
    from oa_knowledge.source_library import _external_evidence
    from oa_knowledge.archive_classification import ArchiveRules
    rules = ArchiveRules(specification())
    name = '合成文化（合成）发展集团有限公司'
    title = '合成示例集团关于启用党委印章的函'
    body = name + '文件\n' + title + '\n各有关单位：\n启用中国共产党' + name + '委员会印章。'
    assert _external_evidence(rules, title, [], [body]) == [(name, True)]
    assert not _external_evidence(rules, title, [], [body.replace('启用中国共产党', '启用其他机构')])


def test_external_group_notice_requires_letterhead_number_and_matching_caption():
    from oa_knowledge.source_library import _external_evidence
    from oa_knowledge.archive_classification import ArchiveRules
    rules = ArchiveRules(specification())
    name = '合成产业投资集团有限公司'
    caption = '合成产投集团关于印发《合成资产管理制度》的通知'
    body = name + '文件\n合产投〔2025〕1号\n' + caption
    assert _external_evidence(rules, '【文件传阅】' + caption, [], [body]) == [(name, True)]
    assert not _external_evidence(rules, '合成参考材料', [], [body])


def test_thank_you_letter_recognizes_two_office_letterhead_names():
    from oa_knowledge.source_library import _external_evidence
    from oa_knowledge.archive_classification import ArchiveRules
    rules = ArchiveRules(specification())
    header = '中共澄川开发区工作委员会办公室 中共澄川市星浦区委员会办公室'
    assert {name for name, _ in _external_evidence(rules, '', [], [header + '\n感谢信'])} == {
        '澄川开发区工委办公室', '星浦区委办公室',
    }


def test_red_cross_office_dated_signature_keeps_full_name():
    from oa_knowledge.source_library import _external_evidence
    from oa_knowledge.archive_classification import ArchiveRules
    rules = ArchiveRules(specification())
    name = '澄川市合成区红十字会机关'
    # Use a configured jurisdiction with a synthetic document.
    name = name.replace('澄川市合成区', '星浦区')
    assert (name, True) in _external_evidence(rules, '', [], ['合成正文\n' + name + '\n2025年7月1日'])
    assert not _external_evidence(rules, '', [], ['请报送至' + name + '。'])


def test_rural_office_literal_abbreviation_is_retained_in_signature():
    from oa_knowledge.source_library import _external_evidence
    from oa_knowledge.archive_classification import ArchiveRules
    rules = ArchiveRules(specification())
    name = '星浦区委乡村振兴办'
    assert (name, True) in _external_evidence(rules, '', [], ['合成正文\n' + name + '\n2025年7月1日'])
    assert not _external_evidence(rules, '', [], ['根据' + name + '要求办理。'])


def test_health_center_letterhead_retains_parenthetical_name():
    from oa_knowledge.source_library import _external_evidence
    from oa_knowledge.archive_classification import ArchiveRules
    rules = ArchiveRules(specification())
    name = '合成市疾病预防控制中心（合成市卫生监督所）'
    body = name + '文件\n合疾控报〔2025〕1号\n签发人：合成人'
    assert _external_evidence(rules, name + '关于合成事项的报告', [], [body]) == [(name, True)]
    assert not _external_evidence(rules, '合成参考资料', [], [body])


def test_command_office_group_letterhead_preserves_full_issuer():
    from oa_knowledge.source_library import _external_evidence
    from oa_knowledge.archive_classification import ArchiveRules
    rules = ArchiveRules(specification())
    name = '澄川市合成疫情防控指挥部办公室疫情防控组'
    assert {issuer for issuer, _ in _external_evidence(rules, '', [], [name + '文件\n合成正文'])} == {name}
    assert not _external_evidence(rules, '', [], ['根据' + name + '要求办理。'])


def test_union_appeal_requires_both_closing_names_and_matching_heading():
    from oa_knowledge.source_library import _external_evidence
    from oa_knowledge.archive_classification import ArchiveRules
    rules = ArchiveRules(specification())
    title = '关于开展合成活动的倡议书'
    body = title + '\n各基层工会：\n' + '合成正文。\n' * 18 + '澄川开发区总工会\n澄川市星浦区总工会'
    assert _external_evidence(rules, title, [], [body]) == [('澄川开发区总工会', True), ('澄川市星浦区总工会', True)]
    assert not _external_evidence(rules, title, [], [body.replace('各基层工会', '参考单位')])


def test_government_order_requires_matching_number_and_promulgation():
    from oa_knowledge.source_library import _external_evidence
    from oa_knowledge.archive_classification import ArchiveRules
    rules = ArchiveRules(specification())
    title = '《合成规定》（合成市人民政府令第204号）'
    body = '合成市人民政府令\n第 204 号\n《合成规定》已经市人民政府常务会议通过，现予公布。'
    assert _external_evidence(rules, title, [], [body]) == [('合成市人民政府', True)]
    assert not any(verified for _, verified in _external_evidence(rules, title.replace('204', '205'), [], [body]))


def test_network_office_short_names_canonicalize_to_same_issuer():
    from oa_knowledge.source_library import _external_evidence
    from oa_knowledge.archive_classification import ArchiveRules
    rules = ArchiveRules(specification())
    title = '星浦区委网信办关于合成事项的通知'
    found = _external_evidence(rules, title, [], ['合成正文\n中共澄川市星浦区委网信办\n2025年7月1日'])
    assert {name for name, _ in found} == {'星浦区委网信办'}
    assert ('星浦区委网信办', True) in found
    assert not _external_evidence(rules, '', [], ['根据星浦区委网信办要求办理。'])


def test_rectification_report_uses_literal_dated_office_signature():
    from oa_knowledge.source_library import _external_evidence
    from oa_knowledge.archive_classification import ArchiveRules
    rules = ArchiveRules(specification())
    title = '合成涉整改工单情况周报'
    name = '区整改工作领导小组办公室'
    body = title + '\n合成正文。\n2025年7月1日\n' + name
    assert _external_evidence(rules, title, [], [body]) == [(name, True)]
    assert not _external_evidence(rules, title, [], [body.replace('2025年7月1日', '合成说明')])


def test_park_committee_short_heading_requires_dated_full_signature():
    from oa_knowledge.source_library import _external_evidence
    from oa_knowledge.archive_classification import ArchiveRules
    rules = ArchiveRules(specification())
    title = '合成（新区）产业园管委会关于加强联系的函'
    name = '合成（新区）产业园管理委员会'
    body = title + '\n各单位：\n' + name
    assert _external_evidence(rules, '【文件传阅】' + title, [], [body + '\n2025年7月1日']) == [(name, True)]
    assert not _external_evidence(rules, title, [], [body])


def test_joint_school_notice_uses_both_names_from_numbered_heading():
    from oa_knowledge.source_library import _external_evidence
    from oa_knowledge.archive_classification import ArchiveRules
    rules = ArchiveRules(specification())
    title = '党校关于调整合成工作分工的通知'
    body = ('澄浦校〔2025〕1号\n中共澄川开发区工委党校 中共澄川市星浦区委党校关于调整合成工作分工的通知\n'
            + '合成正文。\n' * 18 + '星浦区委党校办公室')
    assert _external_evidence(rules, title, [], [body]) == [('中共澄川开发区工委党校', True), ('中共澄川市星浦区委党校', True)]
    assert not _external_evidence(rules, title, [], [body.replace('澄浦校', '合成编号')])


def test_dual_jurisdiction_command_requires_matching_dated_short_signature():
    from oa_knowledge.source_library import _external_evidence
    from oa_knowledge.archive_classification import ArchiveRules
    rules = ArchiveRules(specification())
    title = '关于征集合成项目需求的通知'
    body = '澄川市星浦区 澄川开发区 “合成工程”指挥部办公室\n' + title + '\n各单位：\n星浦区“合成工程”指挥部办公室\n2025年7月1日'
    assert _external_evidence(rules, title, [], [body]) == [('澄川市星浦区、澄川开发区“合成工程”指挥部办公室', True)]
    assert not _external_evidence(rules, title, [], [body.replace('2025年7月1日', '联系人')])


def test_seminar_editor_note_and_dated_imprint_confirm_alliance():
    from oa_knowledge.source_library import _external_evidence
    from oa_knowledge.archive_classification import ArchiveRules
    rules = ArchiveRules(specification())
    title = '合成产业专题研讨'
    body = title + '\n编者按：合成产业联盟和合成研究院组织会议。\n合成产业联盟秘书处 2025年7月1日印发'
    assert _external_evidence(rules, '【公告】' + title, [], [body]) == [('合成产业联盟', True)]
    assert not _external_evidence(rules, title, [], [body.replace('编者按：', '参会单位：')])


def test_bank_personnel_notice_requires_dated_matching_signature():
    from oa_knowledge.source_library import _external_evidence
    from oa_knowledge.archive_classification import ArchiveRules
    rules = ArchiveRules(specification())
    name = '中国合成银行合成省分行'
    body = name + '任免通知\n合省任〔2025〕1号\n关于合成人员任职的通知\n合成下级分行：\n' + name
    assert _external_evidence(rules, '关于合成人员任职的通知', [], [body + '\n2025年7月1日']) == [(name, True)]
    assert not _external_evidence(rules, '关于合成人员任职的通知', [], [body])
    legal = name.replace('银行', '银行股份有限公司')
    closing = body.removesuffix(name) + legal + '\n合成识别杂行\n2025年7月1日'
    assert not _external_evidence(rules, '关于合成人员任职的通知', [], [closing])
    assert _external_evidence(rules, '关于合成人员任职的通知', [], [closing + '\n' + name + '办公室']) == [(legal, True)]


def test_minutes_require_distribution_and_dated_imprint():
    from oa_knowledge.source_library import _external_evidence
    from oa_knowledge.archive_classification import ArchiveRules
    spec = specification()
    name = '中共合成区委办公室'
    spec['mappings']['external_organizations'][0].update(name=name, issuer_name_pattern=name)
    rules = ArchiveRules(spec)
    body = '分送：区属各单位\n' + name + '文电法规处\n2025年7月1日印发'
    assert _external_evidence(rules, '合成会议纪要', [], [body]) == [(name, True)]
    assert not _external_evidence(rules, '合成会议纪要', [], [body.replace('分送', '参加')])


def test_supervision_report_keeps_literal_dated_imprint():
    from oa_knowledge.source_library import _external_evidence
    from oa_knowledge.archive_classification import ArchiveRules
    rules = ArchiveRules(specification())
    title = '【星浦督查〔2025〕第2期】合成工作要点进展情况专报'
    imprint = '开发区党政办、区委办督查督办科'
    body = '合成工作要点进展情况专报\n开发区党政办对合成工作要点落实情况进行跟踪督办。\n' + imprint
    assert _external_evidence(rules, title, [], [body + '\n2025年7月1日印发']) == [(imprint, True)]
    assert not _external_evidence(rules, title, [], [body])


def test_body_signature_beats_title_document_code(tmp_path):
    settings,engine=setup_case(tmp_path,'合集〔2026〕1号 文件','正文\n合成监管局\n2026年10月1日')
    with Session(engine) as db:
        result=classify_library_item(db,settings,db.scalar(select(OAManifestItem)))
        assert result['archive_category_id']=='EXTERNAL'
        assert source_directory(result).parts[0]=='03_外部机构来文'


def test_trailing_external_code_beats_reference_attachments(tmp_path):
    settings,engine=setup_case(tmp_path,'【文件传阅】关于印发《合成指引》的通知【合监通〔2026〕16号】(由某人原发)','发文单位：合成集团\n发文单位：合成租赁')
    with Session(engine)as db:
        enable_external_routing(db)
        plan=db.scalar(select(ArchiveClassificationPlan));spec=json.loads(plan.spec_json)
        spec['source_priority']={'primary_external_document_code':True}
        spec['mappings']['external_organizations'][0]['document_code_pattern']='合监(?:干|通)?'
        plan.spec_json=json.dumps(spec,ensure_ascii=False);db.flush()
        result=classify_library_item(db,settings,db.scalar(select(OAManifestItem)))
        assert result['archive_category_id']=='EXTERNAL'
        assert result['archive_agency']=='合成监管局' and not result['needs_review']


def test_combined_publications_use_first_series_even_with_annex_issuers(tmp_path):
    settings,engine=setup_case(tmp_path,'【文件传阅】合成信息第18期 合成学习选刊第3期(由某人原发)','发文单位：合成集团\n发文单位：合成监管局')
    with Session(engine)as db:
        enable_external_routing(db)
        plan=db.scalar(select(ArchiveClassificationPlan));spec=json.loads(plan.spec_json)
        spec['source_priority']={'combined_publication':'first_title_series'}
        plan.spec_json=json.dumps(spec,ensure_ascii=False);db.flush()
        result=classify_library_item(db,settings,db.scalar(select(OAManifestItem)))
        assert result['archive_category_id']=='PUBLICATION' and result['archive_series']=='合成信息'
        assert result['related_publication_series']==['合成学习选刊']


def test_group_primary_document_code_resolves_annex_conflict(tmp_path):
    settings,engine=setup_case(tmp_path,'合成通知','合集〔2026〕12号-关于合成事项\n发文单位：合成监管局\n发文单位：合成租赁')
    with Session(engine)as db:
        plan=db.scalar(select(ArchiveClassificationPlan));spec=json.loads(plan.spec_json)
        spec['source_priority']={'primary_group_document_code':True}
        plan.spec_json=json.dumps(spec);db.flush()
        result=classify_library_item(db,settings,db.scalar(select(OAManifestItem)))
        assert result['archive_category_id']=='GROUP' and result['archive_organization']=='合成集团'


def test_company_board_package_keeps_group_reference_documents_as_references(tmp_path):
    settings,engine=setup_case(tmp_path,'合成租赁第三届董事会会议材料','合集〔2026〕12号-关于参考规定\n发文单位：合成集团\n发文单位：合成监管局')
    with Session(engine)as db:
        enable_external_routing(db)
        plan=db.scalar(select(ArchiveClassificationPlan));spec=json.loads(plan.spec_json)
        spec['source_priority']={'primary_group_document_code':True};plan.spec_json=json.dumps(spec);db.flush()
        assert classify_library_item(db,settings,db.scalar(select(OAManifestItem)))['archive_category_id']=='SELF'


def test_company_board_title_resolves_reference_attachment_conflict(tmp_path):
    settings,engine=setup_case(tmp_path,'合成租赁第三届董事会会议材料','发文单位：合成集团\n发文单位：合成监管局')
    with Session(engine)as db:
        enable_external_routing(db)
        result=classify_library_item(db,settings,db.scalar(select(OAManifestItem)))
        assert result['archive_category_id']=='SELF'


def test_group_minutes_heading_without_dated_signature(tmp_path):
    settings,engine=setup_case(tmp_path,'专题会议纪要','合成集团专题会议纪要\n〔2026〕1号\n合成会议正文')
    with Session(engine)as db:
        enable_external_routing(db)
        assert classify_library_item(db,settings,db.scalar(select(OAManifestItem)))['archive_category_id']=='GROUP'


def test_sender_affiliation_and_counterparty_do_not_determine_source(tmp_path):
    settings,engine=setup_case(tmp_path,'关于与合成集团合作事项','客户提到合成集团董事会会议材料。')
    with Session(engine)as db:
        enable_external_routing(db)
        row=db.scalar(select(OAManifestItem));row.sender='合成集团'
        assert classify_library_item(db,settings,row)['archive_category_id']=='UNKNOWN'


def test_learning_title_requires_real_study_text(tmp_path):
    settings,engine=setup_case(tmp_path,'第一议题学习材料','签到表')
    with Session(engine)as db:
        plan=db.scalar(select(ArchiveClassificationPlan));spec=json.loads(plan.spec_json)
        spec['learning_materials']={'series':'合成学习资料','title_pattern':'第一议题学习材料','body_pattern':'合成理论正文'}
        plan.spec_json=json.dumps(spec);db.flush()
        assert classify_library_item(db,settings,db.scalar(select(OAManifestItem)))['archive_category_id']=='UNKNOWN'
        artifact=db.scalar(select(ParseArtifact));path=settings.cache_root/artifact.output_relpath
        path.write_text('合成理论正文'*100,encoding='utf8');artifact.product_sha256=hashlib.sha256(path.read_bytes()).hexdigest();db.flush()
        assert classify_library_item(db,settings,db.scalar(select(OAManifestItem)))['archive_category_id']=='PUBLICATION'


def enable_external_routing(db):
    plan=db.scalar(select(ArchiveClassificationPlan));spec=json.loads(plan.spec_json)
    spec['external_routing']={'enabled':True,'transmission_fallback':True,'agency_labels':{'合成监管局':'合成监管局'}}
    plan.spec_json=json.dumps(spec,ensure_ascii=False);db.flush()


def test_external_directory_contains_region_and_agency(tmp_path):
    settings,engine=setup_case(tmp_path,'合监〔2026〕1号 关于合成通知','合监〔2026〕1号')
    with Session(engine) as db:
        enable_external_routing(db)
        result=classify_library_item(db,settings,db.scalar(select(OAManifestItem)))
        assert source_directory(result).parts[1:3]==('其他机构','合成监管局')


def test_transmission_routes_unknown_to_external_with_agency_review(tmp_path):
    settings,engine=setup_case(tmp_path,'【文件传阅】关于合成活动的通知','无机构信息')
    with Session(engine) as db:
        enable_external_routing(db)
        result=classify_library_item(db,settings,db.scalar(select(OAManifestItem)))
        assert result['archive_category_id']=='EXTERNAL'
        assert result['archive_agency']=='机构待确认' and result['needs_review']


def test_transmission_does_not_override_known_group(tmp_path):
    settings,engine=setup_case(tmp_path,'【文件传阅】合集〔2026〕1号 关于合成事项','合集〔2026〕1号')
    with Session(engine) as db:
        enable_external_routing(db)
        assert classify_library_item(db,settings,db.scalar(select(OAManifestItem)))['archive_category_id']=='GROUP'


def test_original_sender_routes_unknown_but_preserves_specific_source(tmp_path):
    settings,engine=setup_case(tmp_path,'关于合成活动的通知（由某人原发）','无机构信息')
    with Session(engine)as db:
        enable_external_routing(db)
        plan=db.scalar(select(ArchiveClassificationPlan));spec=json.loads(plan.spec_json)
        spec['external_routing']['original_sender_fallback']=True
        plan.spec_json=json.dumps(spec);db.flush()
        row=db.scalar(select(OAManifestItem))
        result=classify_library_item(db,settings,row)
        assert result['archive_category_id']=='EXTERNAL' and result['needs_review']
        row.title='合成集团关于合成活动的通知(由某人原发)';db.flush()
        assert classify_library_item(db,settings,row)['archive_category_id']=='GROUP'


def test_external_center_heading_resolves_agency(tmp_path):
    settings,engine=setup_case(tmp_path,'澄川市合成网络通报中心关于合成预警的通报(由某人原发)','合成预警正文')
    with Session(engine)as db:
        enable_external_routing(db)
        result=classify_library_item(db,settings,db.scalar(select(OAManifestItem)))
        assert result['archive_category_id']=='EXTERNAL'
        assert result['archive_agency']=='合成网络通报中心'


def test_generic_government_signature_with_annex_resolves_agency(tmp_path):
    settings,engine=setup_case(tmp_path,'关于合成事项的通知','合成正文\n澄川市星浦区合成事务局\n2026 年 10 月 1 日\n附件\n'+'合成表格\n'*30)
    with Session(engine) as db:
        enable_external_routing(db)
        result=classify_library_item(db,settings,db.scalar(select(OAManifestItem)))
        assert result['archive_category_id']=='EXTERNAL'
        assert result['archive_region']=='星浦区' and result['archive_agency']=='合成事务局'
        assert result['source_organization_verified']


def test_cited_government_department_is_not_issuer(tmp_path):
    settings,engine=setup_case(tmp_path,'合成材料','根据澄川市星浦区合成事务局要求执行。')
    with Session(engine) as db:
        enable_external_routing(db)
        assert classify_library_item(db,settings,db.scalar(select(OAManifestItem)))['archive_category_id']=='UNKNOWN'


def test_group_party_office_is_not_government_agency(tmp_path):
    settings,engine=setup_case(tmp_path,'【文件传阅】关于合成事项的通知','中共合成集团委员会\n2026 年 10 月 1 日')
    with Session(engine) as db:
        enable_external_routing(db)
        assert classify_library_item(db,settings,db.scalar(select(OAManifestItem)))['archive_category_id']=='GROUP'


def test_company_with_geographical_prefix_is_not_government(tmp_path):
    settings,engine=setup_case(tmp_path,'合成材料','澄川开发区合成集团有限公司办公室\n2026 年 10 月 1 日')
    with Session(engine) as db:
        enable_external_routing(db)
        assert classify_library_item(db,settings,db.scalar(select(OAManifestItem)))['archive_category_id']=='UNKNOWN'


def test_signature_before_long_annex_is_recognized(tmp_path):
    settings,engine=setup_case(tmp_path,'合成通知','正文\n合成监管局\n2026 年 10 月 1 日\n附件\n'+'合成表格\n'*80)
    with Session(engine) as db:
        result=classify_library_item(db,settings,db.scalar(select(OAManifestItem)))
        assert result['archive_category_id']=='EXTERNAL'
        assert result['classification_source']=='body_issuer_label'


def test_directory_uses_original_title_date_and_collision_number(tmp_path):
    from datetime import datetime
    settings,engine=setup_case(tmp_path,'关于合成材料的通知','无明确来源')
    with Session(engine) as db:
        row=db.scalar(select(OAManifestItem));row.initiated_at=datetime(2026,10,14)
        db.flush()
        first=classify_library_item(db,settings,row)
        assert source_directory(first).name=='2026-10-14_关于合成材料的通知'
        twin=OAManifestItem(oa_item_key='done:twin',workitem_id_text='-90002',title=row.title,
            initiated_at=row.initiated_at,list_page=1,processing_status='downloaded')
        db.add(twin);db.flush()
        second=classify_library_item(db,settings,twin)
        assert source_directory(second).name=='2026-10-14_关于合成材料的通知_2'


def test_attachment_only_delivery_needs_no_index(tmp_path):
    from oa_knowledge.source_library import publish_library_index
    from oa_knowledge.source_markdown.service import publish_active_artifact
    from oa_knowledge.web.delivery_facts import delivery_facts
    settings,engine=setup_case(tmp_path,'合监〔2026〕1号 关于合成材料的通知','合监〔2026〕1号\n合成正文')
    with Session(engine) as db:
        plan=db.scalar(select(ArchiveClassificationPlan));spec=json.loads(plan.spec_json)
        spec['delivery']={'attachments_only':True};plan.spec_json=json.dumps(spec)
        db.flush()
        source=db.scalar(select(ArchivedFile));record=publish_active_artifact(db,settings,source.id)
        manifest=db.scalar(select(OAManifestItem));item=db.scalar(select(OAItem))
        directory,remaining=publish_library_index(db,settings,item,manifest,classify_library_item(db,settings,manifest))
        assert remaining==0
        assert directory==(settings.workspace_root/record.markdown_relpath).parent
        assert not list(settings.markdown_root.rglob('_index.md'))
        assert delivery_facts(db,item)['status']=='complete'
        assert delivery_facts(db,item)['index_status']=='not_required'
        db.commit()
    from oa_knowledge.web.console_views import markdown_outputs_list
    page=markdown_outputs_list(settings,category='EXTERNAL')
    assert page['item_total']==1
    assert page['items'][0]['archive_category_id']=='EXTERNAL'
    assert markdown_outputs_list(settings,category='SELF')['item_total']==0


def test_company_project_keeps_external_contracts_in_company_item(tmp_path):
    settings,engine=setup_case(tmp_path,'客户直租项目风险评审报告','发文单位：合成监管局\n合成合同附件')
    with Session(engine) as db:
        result=classify_library_item(db,settings,db.scalar(select(OAManifestItem)))
        assert result['archive_category_id']=='SELF'
        assert len(source_directory(result).parts)==3


def test_formal_body_code_enriches_unknown_oa_heading(tmp_path):
    settings,engine=setup_case(tmp_path,'合成材料','合监〔2026〕1号\n关于合成任职的通知')
    with Session(engine) as db:
        result=classify_library_item(db,settings,db.scalar(select(OAManifestItem)))
        assert result['archive_category_id']=='EXTERNAL'


def test_citation_and_sender_do_not_establish_source(tmp_path):
    settings,engine=setup_case(tmp_path,'合成材料','根据合监〔2026〕1号执行。正文提到合成监管局。')
    with Session(engine) as db:
        row=db.scalar(select(OAManifestItem));row.sender='合成监管局'
        result=classify_library_item(db,settings,row)
        assert result['archive_category_id']=='UNKNOWN'
        assert source_directory(result).parts[0]=='05_待确认'


def test_wrong_product_hash_is_not_source_evidence(tmp_path):
    settings,engine=setup_case(tmp_path,'合成材料','发文单位：合成监管局')
    with Session(engine) as db:
        db.scalar(select(ParseArtifact)).product_sha256='0'*64
        result=classify_library_item(db,settings,db.scalar(select(OAManifestItem)))
        assert result['archive_category_id']=='UNKNOWN'


def test_publication_uses_source_directory_and_types_only_as_tags(tmp_path):
    import yaml
    from oa_knowledge.source_markdown.service import publish_active_artifact
    from oa_knowledge.source_library import publish_library_index
    settings,engine=setup_case(tmp_path,'合监〔2026〕1号 关于合成人员任职的通知','合监〔2026〕1号\n关于合成人员任职的通知')
    with Session(engine) as db:
        source=db.scalar(select(ArchivedFile));source.original_name='关于合成人员任职的通知.pdf'
        original=settings.data_root/source.local_relpath;before=original.read_bytes()
        record=publish_active_artifact(db,settings,source.id)
        assert record.markdown_relpath.startswith('03_外部机构来文/')
        assert '任免通知/' not in record.markdown_relpath
        content=(settings.workspace_root/record.markdown_relpath).read_text(encoding='utf8')
        metadata=yaml.safe_load(content[4:].split('\n---\n',1)[0])
        assert metadata['tags']==['任免通知']
        manifest=db.scalar(select(OAManifestItem));item=db.scalar(select(OAItem))
        decision=classify_library_item(db,settings,manifest)
        index,remaining=publish_library_index(db,settings,item,manifest,decision)
        assert index.parent==(settings.workspace_root/record.markdown_relpath).parent
        assert remaining==0
        assert original.read_bytes()==before


def test_pipeline_uses_five_sources_without_legacy_private_configuration(tmp_path):
    from types import SimpleNamespace
    from oa_knowledge.web.worker import OperationWorker
    settings,engine=setup_case(tmp_path,'合成材料','无明确来源的合成正文')
    calls=[]
    queue=SimpleNamespace(advance=lambda *args,**kwargs:calls.append(args),complete=lambda *args:None)
    worker=SimpleNamespace(settings=settings,engine=engine,owner='synthetic-worker',production_queue=queue)
    task=SimpleNamespace(id=90001,logical_item_key='done:synthetic')
    OperationWorker._pipeline_classify(worker,task)
    assert calls==[(90001,'synthetic-worker','index_publish')]


def test_index_escapes_literal_filename_markdown(tmp_path):
    from oa_knowledge.source_library import publish_library_index
    settings,engine=setup_case(tmp_path,'合成材料','无明确来源的合成正文')
    with Session(engine) as db:
        source=db.scalar(select(ArchivedFile));source.original_name='合成材料[1](1).pdf'
        item=db.scalar(select(OAItem));manifest=db.scalar(select(OAManifestItem))
        decision=classify_library_item(db,settings,manifest)
        index,_=publish_library_index(db,settings,item,manifest,decision)
        assert r'\[1\](1)' in index.read_text(encoding='utf8')
