"""Export confidential audit evidence and a repair worklist to ignored data/reports."""
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlencode
from zoneinfo import ZoneInfo
import json
import sqlite3
import argparse

from oa_knowledge.config import load_settings
from oa_knowledge.source_roles import AUDIT_ATTACHMENT_ROLES


LABELS = {'matched': '本轮清单一致', 'missing_download': '数量差异待核实（非下载失败）',
          'inventory_mismatch': '附件标识不一致', 'historical_retained': '本地历史保留',
          'access_failed': '核验未成功', 'content_unverified': '内容未核实',
          'pending': '尚未核验', 'running': '正在核验', 'depth_limit_reached': '达到十层上限'}


def disposition(row):
    if row['excluded']:
        return '规则排除', '无需补下载；保留核验结果，只有用户调整排除规则后才进入下载与转换。', '不自动下载'
    status, error = row['status'], row.get('error_detail') or ''
    if not row['in_latest_inventory']:
        return '历史范围确认', '先从最新已办清单确认事项是否仍可见，再检查权限或历史归档；不据此删除本地文件。', '人工确认范围'
    if status == 'matched':
        return '已核验', '本轮数量与标识一致；不代表全部文件内容已重新比对。', '保留'
    if status in {'pending', 'running'}:
        return '等待在线复核', '系统正在按修正后的识别规则定点复核；本地已有文件继续保留，无需重复下载。', '后台继续核验'
    if status == 'missing_download':
        return 'P1 疑似缺件', '已有补采记录但本轮仍提示缺件。先确认是否多视图重复计数，再按真实 OA 附件标识补下载；校验文件并归档后，重新在线核验。', '自动采集＋人工确认'
    if status == 'access_failed' and 'identity is ambiguous' in error:
        return 'P2 在线视图映射待核实', '这不是下载失败。面板截断名称、正文控件等可能指向同一附件；先核对本地文件、完整名称和真实标识，唯一映射成立才合并显示入口。', '修正识别方法＋在线复核'
    if status == 'access_failed' and 'inventory is unavailable' in error:
        return 'P1 清单未确认', '从 OA 已办列表进入真实详情，确认页面类型及附件控件是否加载。读取真实详情链接、等待控件并重试；只有显式无附件证据才能记为零附件。', '适配代码＋重新在线核验'
    if status == 'access_failed':
        return 'P1 核验失败', '按错误原因重试该事项；超时可有限重试，登录或权限问题需确认后再继续。失败记录不得当作零附件。', '有限重试＋人工检查'
    if status == 'inventory_mismatch':
        return 'P2 标识差异', '逐附件核对真实标识、名称、容器和版本，必要时下载到临时区比对 SHA256；仅确认别名时修复映射，新增或变更内容单独留存后再核验。', '逐附件复核'
    if status == 'historical_retained':
        return 'P3 历史保留', '先确认线上当前版本已完整保存。不同版本保留；只有名称、来源、实际内容与引用关系均证明重复时才保留一份正确文件。', '人工确认后修复'
    return 'P1 待核验', '保留断点并继续核验；深度达到十层且仍有子项时保留 depth_limit_reached，不得标记完成。', '继续核验'


def local_time(value, zone):
    if not value:
        return value
    stamp = datetime.fromisoformat(value)
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp.astimezone(ZoneInfo(zone)).isoformat()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--output-directory', type=Path)
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    settings = load_settings(root / 'config.yaml')
    now = datetime.now(ZoneInfo(settings.app.timezone))
    db = sqlite3.connect(settings.database_path.as_uri() + '?mode=ro', uri=True)
    db.row_factory = sqlite3.Row
    db.execute('BEGIN')
    run = dict(db.execute('SELECT * FROM online_audit_runs ORDER BY id DESC LIMIT 1').fetchone())
    for field in ('started_at', 'finished_at', 'created_at', 'updated_at', 'pause_requested_at'):
        run[field] = local_time(run.get(field), settings.app.timezone)
    job = dict(db.execute('SELECT * FROM operation_jobs WHERE id=?', (run['job_id'],)).fetchone())
    inventory = dict(db.execute("SELECT * FROM operation_jobs WHERE job_type='done_inventory' AND status='completed' ORDER BY id DESC LIMIT 1").fetchone())
    keys = set(json.loads(inventory['parameters_json']).get('keys', []))
    source_total = json.loads(inventory['parameters_json']).get('source_total', inventory['progress_total'])
    local_files = defaultdict(list)
    for file in db.execute('SELECT o.oa_item_key,f.attachment_key,f.original_name,f.file_role,f.source_container_key,f.download_status,f.local_relpath,f.sha256,f.size_bytes FROM files f JOIN oa_items o ON o.id=f.oa_item_id'):
        value = dict(file)
        local_files[value.pop('oa_item_key')].append(value)
    rows = []
    for source in db.execute('''SELECT a.*, m.processing_status,m.matched_exclusion_keyword,
        o.id archive_item_id,o.archive_relpath FROM online_audit_items a
        LEFT JOIN oa_manifest_items m ON m.id=a.manifest_item_id
        LEFT JOIN oa_items o ON o.oa_item_key=a.oa_item_key WHERE a.run_id=? ORDER BY a.id''', (run['id'],)):
        row = dict(source)
        for field in ('started_at', 'finished_at'):
            row[field] = local_time(row.get(field), settings.app.timezone)
        row['excluded'] = row['processing_status'] == 'skipped' or bool(row['matched_exclusion_keyword'])
        row['in_latest_inventory'] = row['oa_item_key'] in keys
        row['result_label'] = LABELS.get(row['status'], row['status'])
        row['priority'], row['repair_method'], row['owner'] = disposition(row)
        row['local_files'] = local_files[row['oa_item_key']]
        present = [f for f in row['local_files'] if f['file_role'] in AUDIT_ATTACHMENT_ROLES and f['download_status'] == 'verified' and f['local_relpath'] and
                   (settings.data_root / f['local_relpath']).is_file()]
        row['local_present_verified_files'] = len(present)
        row['download_state'] = f"本地已有 {len(present)} 份已归档且存在的文件；与在线核验状态分开统计"
        if row['status'] == 'access_failed' and 'identity is ambiguous' in (row['error_detail'] or ''):
            row['result_label'] = '在线视图映射待核实（不是下载失败）'
        for key in ['online_evidence_json', 'local_evidence_json']:
            row[key.removesuffix('_json')] = json.loads(row.pop(key) or '[]')
        query = urlencode({'method': 'summary', 'openFrom': 'listDone', 'affairId': row['workitem_id_text'] or '', 'showTab': '1'})
        row['oa_url_used_by_audit'] = f"{settings.browser.base_url.rstrip('/')}/seeyon/collaboration/collaboration.do?{query}" if row['workitem_id_text'] else None
        row['local_detail_url'] = f"http://127.0.0.1:{settings.web.port}/#view=done&item={row['archive_item_id']}" if row['archive_item_id'] else None
        row['repair_acceptance'] = '重新在线核验通过；如涉及文件补采或替换，还需实际文件完整性、MD 交付和分类记录通过。'
        row['repair_state'] = '本轮清单通过，未重新比对全部字节' if row['status'] == 'matched' else '按规则排除下载' if row['excluded'] else '在线核验待继续，不代表本地下载失败'
        rows.append(row)
    tasks = [dict(r) for r in db.execute('SELECT id,logical_item_key,stage,status,error_code,last_error,payload_json FROM pipeline_tasks')]
    inventory_id = inventory['id']
    daily_tasks = [t for t in tasks if json.loads(t['payload_json']).get('daily_inventory_job_id') == inventory_id]
    unresolved = [r for r in rows if not r['excluded'] and r['status'] != 'matched']
    status_counts = Counter(r['status'] for r in rows)
    eligible_counts = Counter(r['status'] for r in rows if not r['excluded'])
    failures = Counter(r['error_detail'] for r in rows if r['status'] == 'access_failed')
    summary = {'generated_at': now.isoformat(), 'timezone': settings.app.timezone,
               'audit': {k: v for k, v in run.items() if k != 'current_oa_item_key'},
               'verification_mode': json.loads(job['parameters_json']).get('inventory_only') and 'online_detail_inventory_not_file_bytes' or 'content',
               'latest_online_total': source_total, 'latest_inventory_job_id': inventory_id,
               'local_rows_outside_latest_inventory': sum(not r['in_latest_inventory'] for r in rows),
               'status_counts': dict(status_counts), 'eligible_status_counts': dict(eligible_counts),
               'excluded_items': sum(r['excluded'] for r in rows), 'unresolved_eligible_items': len(unresolved),
               'error_reasons': dict(failures),
               'latest_daily_delivery': {'enqueued': len(daily_tasks), 'completed': sum(t['status'] == 'completed' for t in daily_tasks)},
               'failed_delivery_tasks': [{k: v for k, v in t.items() if k != 'payload_json'} for t in tasks if t['status'] == 'failed']}
    db.rollback()
    db.close()
    assert sum(status_counts.values()) == run['total_items'] == len(rows)
    assert len(rows) == sum(r['excluded'] for r in rows) + eligible_counts['matched'] + len(unresolved)
    report_root = (settings.data_root / 'reports' / 'online-attachment-audit').resolve()
    folder = args.output_directory.resolve() if args.output_directory else report_root / now.strftime('%Y%m%d-%H%M%S')
    if not folder.is_relative_to(report_root) or folder == report_root:
        raise ValueError('Report output must be a child of the local audit report directory')
    folder.mkdir(parents=True, exist_ok=bool(args.output_directory))
    payload = {'summary': summary, 'items': rows}
    (folder / 'audit-evidence.json').write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding='utf8')
    (folder / 'repair-worklist.json').write_text(json.dumps(unresolved, ensure_ascii=False, indent=2), encoding='utf8')
    html = HTML.replace('__PAYLOAD__', json.dumps(payload, ensure_ascii=False).replace('<', '\\u003c'))
    (folder / 'report.html').write_text(html, encoding='utf8')
    print(json.dumps({'report': str(folder / 'report.html'), 'all_items': len(rows), 'repair_items': len(unresolved), 'excluded': summary['excluded_items']}, ensure_ascii=False))


HTML = r'''<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>在线附件核验与修复报告</title>
<style>body{font:15px/1.7 system-ui,sans-serif;color:#263d35;background:#f4f6f3;margin:0}main{max-width:1200px;margin:auto;padding:30px 24px}h1{margin:0;font-size:28px}h2{margin:25px 0 8px;font-size:20px}p{margin:7px 0}.box{background:white;border:1px solid #dbe3dd;border-radius:10px;padding:20px;margin:16px 0}.note{background:#fff6df}.metrics{display:grid;grid-template-columns:repeat(4,1fr);gap:12px}.metrics div{padding:12px;background:#eef4ef;border-radius:6px}.metrics b{display:block;font-size:25px}table{width:100%;border-collapse:collapse}td,th{padding:10px;text-align:left;border-bottom:1px solid #e4e9e4;vertical-align:top}th{background:#edf3ee}small{color:#64766a}input,select,button{font:inherit;padding:8px;border:1px solid #b9cbbf;border-radius:5px;background:white}input{min-width:260px}button{cursor:pointer}nav{display:flex;gap:10px;flex-wrap:wrap;align-items:center}a{color:#12674b}pre{white-space:pre-wrap;overflow-wrap:anywhere;font-size:12px;background:#f4f6f3;padding:12px;max-height:500px;overflow:auto}details>summary{cursor:pointer;color:#12674b}#rows td:first-child{max-width:380px}footer{margin-top:20px}@media(max-width:700px){.metrics{grid-template-columns:repeat(2,1fr)}.scroll{overflow:auto}main{padding:20px 12px}}@media print{nav,button{display:none}.box{break-inside:avoid}body{background:white}}</style>
<main><h1>在线附件核验与修复报告</h1><p id="date"></p><small>机密 · 仅限本机查看。本报告没有远程脚本、字体或自动网络请求；点击 OA 链接时才打开来源页面。</small>
<section class="box note"><b>核验结束 ≠ 所有事项已修复。</b><p>本轮逐个打开 OA 详情核对附件数量与标识，未重新比对全部文件字节。报告是数据库的一致性快照；不同事项的线上采集时间不同。附件内容是否相同，不能仅凭数量、名称或标识推定。</p><p>按规则排除的事项不自动补下载、转换或分类。原始“差异数”包含这些排除记录，不能全部当成人工修复任务。</p></section>
<h2>一、核验结论</h2><div id="metrics" class="metrics"></div><p id="scope"></p><section class="box"><table><thead><tr><th>结果</th><th>下载范围内</th><th>已排除范围</th></tr></thead><tbody id="counts"></tbody></table><p id="delivery"></p><p>当前报告只列清单证据。JSON 中保留附件标识、记录中的 SHA256、相对归档路径及核验时间，未重新计算文件哈希。</p></section>
<h2>二、按顺序修复</h2><section class="box"><ol>
<li><b>先恢复执行链路（已实施）。</b>浏览器资源忙时重新排队；每批结束前释放浏览器；保存断点；修复补采后进入本地转换队列的衔接；守护本地交付进程。每天 02:00 自动同步，电脑必须开机并登录保存 OA 登录的账户。瞬时进程错误有限重试，显式暂停与认证失败不强制绕过。</li>
<li><b>疑似缺件：先确认，再补采。</b>逐个从 OA 列表进入详情，排除控件与链接重复显示。只下载确认缺少的真实附件；下载后检查格式、大小、SHA256 与完整性，保留正确原件；重新核验并检查 MD、分类交付。</li>
<li><b>清单未确认：修复读取方法。</b>核对真实详情链接、页面类型、控件加载和关联容器。拿不到清单不能记为零附件；有显式无附件证据才可确认无附件。重新在线采集后才能关闭问题。</li>
<li><b>标识歧义与差异：逐附件建立证据。</b>先核对名称、所在容器与真实标识。唯一映射才可修复别名；必要时下载到临时区比对真实 SHA256。不同真实标识、历史版本不能仅凭同名或同数量合并。</li>
<li><b>历史保留：不批量删除。</b>先确认当前线上文件完整；仅确认重复时保留一份正确文件，并检查数据库与解析引用。真实历史版本继续保留。</li>
<li><b>转换失败与分类待确认。</b>Word 转 PDF 错误应检查原文件可打开性、Office 转换与输出权限；压缩包内不支持的成员需保留清单并单独处理，不绕过安全限制。来源不明确的分类继续待确认，不猜测归类。</li>
<li><b>最后闭环。</b>修复台账记录修复前后证据、操作、时间和结果。所有问题必须重新在线核验，必要时验证实际字节；仍有失败、歧义或深度上限的事项不得标记已修复。</li>
</ol><p>建议先处理“疑似缺件”和“清单未确认”，再处理标识映射，最后检查历史保留。涉及删除、合并或替换时，先形成逐附件证据；本报告不会自动删除或修改任何 OA 记录。</p></section>
<h2>三、执行问题与转换异常</h2><section class="box"><div id="errors"></div><div id="taskErrors"></div></section>
<h2>四、逐事项清单与修复台账</h2><nav><input id="search" aria-label="搜索标题或事项标识" placeholder="搜索标题或事项标识"><select id="filter" aria-label="筛选"><option value="repair">下载范围内待跟进</option><option value="all">全部事项</option><option value="excluded">按规则排除</option><option value="matched">本轮清单一致</option><option value="missing_download">疑似缺件</option><option value="access_failed">核验未成功</option><option value="inventory_mismatch">标识差异</option><option value="historical_retained">历史保留</option></select><span id="total"></span></nav><section class="box scroll"><table><thead><tr><th>事项 / 核验地址</th><th>本轮结果</th><th>线上 / 本地</th><th>修复方法与证据</th></tr></thead><tbody id="rows"></tbody></table></section><nav><button id="prev">上一页</button><span id="page"></span><button id="next">下一页</button></nav><footer><a href="audit-evidence.json">完整机器可读证据 JSON</a> · <a href="repair-worklist.json">待修复清单 JSON</a><p>报告仅存于 data/reports，受 Git 忽略规则保护。请勿上传至 GitHub 或外部网盘。</p></footer></main>
<script>
const payload=__PAYLOAD__,s=payload.summary,items=payload.items;
const labels={matched:'清单一致',missing_download:'疑似缺件',inventory_mismatch:'标识差异',historical_retained:'历史保留',access_failed:'核验未成功',content_unverified:'未核实／排除',pending:'待核验',running:'核验中',depth_limit_reached:'深度上限'};
const put=(id,text)=>document.getElementById(id).textContent=text;
put('date','生成：'+s.generated_at+' · 时区 '+s.timezone+' · 核验批次 '+s.audit.id+' · 批次状态 '+s.audit.status);
for(const [label,value] of [['已检查 / 总计',s.audit.completed_items+' / '+s.audit.total_items],['本轮清单一致',s.status_counts.matched||0],['下载范围待跟进',s.unresolved_eligible_items],['按规则排除',s.excluded_items]]){const e=document.createElement('div');e.textContent=label;const b=document.createElement('b');b.textContent=value;e.append(b);document.getElementById('metrics').append(e)}
put('scope','最新线上清单 '+s.latest_online_total+' 条；本轮本地核验范围 '+s.audit.total_items+' 条；其中 '+s.local_rows_outside_latest_inventory+' 条不在最新线上清单中，需单独确认历史范围。');
for(const [key,count] of Object.entries(s.status_counts)){const tr=document.createElement('tr');for(const value of [labels[key]||key,s.eligible_status_counts[key]||0,count-(s.eligible_status_counts[key]||0)]){const td=document.createElement('td');td.textContent=value;tr.append(td)}document.getElementById('counts').append(tr)}
put('delivery','本轮完整清单同步后，自动交付队列已完成 '+s.latest_daily_delivery.completed+' / '+s.latest_daily_delivery.enqueued+' 项（事项交付记录口径，不等同于全部历史附件转换成功）。');
for(const [error,count] of Object.entries(s.error_reasons)){const p=document.createElement('p');p.textContent=count+' 条：'+error;document.getElementById('errors').append(p)}
for(const task of s.failed_delivery_tasks){const p=document.createElement('p');p.textContent='历史交付任务 #'+task.id+'，阶段 '+task.stage+'：'+(task.last_error||task.error_code);document.getElementById('taskErrors').append(p)}
let page=1;const size=40;let filtered=[];
function render(){const q=document.getElementById('search').value.trim().toLowerCase(),f=document.getElementById('filter').value;filtered=items.filter(r=>(!q||(r.title+' '+r.oa_item_key).toLowerCase().includes(q))&&(f==='all'||f==='repair'&&!r.excluded&&r.status!=='matched'||f==='excluded'&&r.excluded||r.status===f));const pages=Math.max(1,Math.ceil(filtered.length/size));page=Math.min(page,pages);put('total','共 '+filtered.length+' 条');put('page',page+' / '+pages);const body=document.getElementById('rows');body.replaceChildren();for(const r of filtered.slice((page-1)*size,page*size)){const tr=document.createElement('tr'),a=document.createElement('td'),b=document.createElement('td'),c=document.createElement('td'),d=document.createElement('td');const strong=document.createElement('strong');strong.textContent=r.title;a.append(strong);const id=document.createElement('p');id.textContent=r.oa_item_key;a.append(id);for(const [label,url] of [['打开本轮 OA 地址',r.oa_url_used_by_audit],['本机归档详情',r.local_detail_url]]){if(!url)continue;const link=document.createElement('a');link.textContent=label;link.href=url;link.target='_blank';link.rel='noopener noreferrer';a.append(link,document.createElement('br'))}b.textContent=r.priority+' · '+r.result_label+' · '+r.repair_state;c.textContent=(r.recognized_attachments??'未确认')+' / '+r.local_present_verified_files;const download=document.createElement('p');download.textContent=r.download_state;b.append(download);const p=document.createElement('p');p.textContent=r.repair_method;d.append(p);const details=document.createElement('details'),summary=document.createElement('summary'),pre=document.createElement('pre');summary.textContent='查看逐附件证据、时间与错误';pre.textContent=JSON.stringify({online:r.online_evidence,local:r.local_evidence,local_files:r.local_files,archive_relpath:r.archive_relpath,checked_at:r.finished_at,error:r.error_detail,acceptance:r.repair_acceptance},null,2);details.append(summary,pre);d.append(details);tr.append(a,b,c,d);body.append(tr)}document.getElementById('prev').disabled=page<=1;document.getElementById('next').disabled=page>=pages}
for(const id of ['search','filter'])document.getElementById(id).addEventListener('input',()=>{page=1;render()});document.getElementById('prev').onclick=()=>{page--;render()};document.getElementById('next').onclick=()=>{page++;render()};render();
</script></html>'''


if __name__ == '__main__':
    main()
