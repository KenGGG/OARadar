import pytest
from oa_knowledge.source_evidence import confirmed_study_compilation


@pytest.mark.parametrize('title,heading', [
    ('合成区党委常委会会议传达提纲汇编，请抓好学习贯彻落实', '合成区党委常委会会议\n传 达 提 纲 汇 编'),
    ('合成区常委同志第一次集中学习的材料', '集中学习材料'),
    ('合成区常委同志第一次集中学习的材料', '总书记关于合成理论的重要论述摘编'),
    ('关于转发主题教育民生实事典型案例汇编的通知', '主题教育民生实事\n典型案例汇编'),
    ('示例集中考试学习资料', '学习资料'),
])
def test_both_title_and_substantial_theory_document_confirm_study(title, heading):
    assert confirmed_study_compilation(title, [heading+'\n'+'党中央合成理论正文。'*50], '党中央')


@pytest.mark.parametrize('title,body', [
    ('合成区党委常委会会议传达提纲汇编', '参会回执\n'+'党中央合成文字。'*50),
    ('合成区党委常委会会议传达提纲汇编', '会议纪要\n传达提纲汇编\n'+'党中央合成文字。'*50),
    ('关于转发主题教育民生实事典型案例汇编的通知', '关于转发主题教育民生实事典型案例汇编的通知\n'+'党中央合成文字。'*50),
    ('业务软件培训学习资料', '学习资料\n'+'党中央合成文字。'*50),
    ('示例集中考试学习资料', '学习资料\n普通业务软件说明。'*50),
    ('示例集中考试学习资料', '学习资料\n党中央'),
    ('合成区党委常委会会议传达提纲汇编', '合成签到表\n'+'普通文字。'*100+'传达提纲党中央'),
])
def test_unconfirmed_or_administrative_documents_do_not_become_study(title, body):
    assert not confirmed_study_compilation(title, [body], '党中央')


@pytest.mark.parametrize('change', ['', 'title', 'contents', 'body'])
def test_speech_compilation_requires_cover_contents_and_substantial_study_text(change):
    caption = '习近平总书记对合成省系列重要讲话和重要指示精神摘编'
    title = f'【文件传阅】{caption}'
    paragraph = '党中央合成理论学习内容。' * 10
    cover = '# ' + caption if change != 'title' else '# 其他合成材料'
    contents = '## 目 录' if change != 'contents' else '## 会议安排'
    body = paragraph if change != 'body' else '普通文字'
    document = '\n'.join([
        '【学习资料】', cover, '合成学习办公室', '2024年5月', contents,
        '- 第一篇', '- 第二篇', '- 第三篇', '# 合成篇目', body, body,
    ])
    assert confirmed_study_compilation(title, [document], '党中央') == (not change)
