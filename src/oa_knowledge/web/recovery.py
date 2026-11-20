"""User-facing recovery instructions, derived from durable item facts."""


def recovery_hint(archive_status, delivery, *, active=False, blocked=False):
    if archive_status == 'auth_required':
        return {'stage': '原件采集', 'reason': 'OA 登录需要确认', 'next_step': '前往 OA 采集打开浏览器，登录后继续原件采集。'}
    if archive_status == 'depth_limit_reached':
        return {'stage': '附件核验', 'reason': '容器层级超过 10 层', 'next_step': '人工核对深层附件；未补齐证据前保持待复核。'}
    if delivery.get('reason') == '未发现附件，但缺少无附件确认，请重新核对归档':
        return {'stage': '附件核验', 'reason': delivery['reason'], 'next_step': '在原件归档中核对附件清单。'}
    if active:
        return {'stage': '任务处理', 'reason': '任务正在排队或执行', 'next_step': '等待当前任务完成，页面会自动更新。'}
    if blocked:
        return {'stage': '异常处理', 'reason': '错误不能自动恢复', 'next_step': '查看最近处理记录的错误原因，修复配置或原件后再继续。'}
    if archive_status not in {'downloaded', 'no_attachment'}:
        return {'stage': '原件归档', 'reason': '原件尚未完成核验', 'next_step': '先恢复原件归档；Markdown 重试不会重新抓取 OA。'}
    if delivery['status'] == 'needs_review':
        return {'stage': '来源复核', 'reason': delivery.get('source_review_reason') or delivery.get('reason'), 'next_step': '先预览正文，核对发文单位、落款或正式文号；证据不足可保持待复核。'}
    if delivery['unsupported']:
        return {'stage': '附件转换', 'reason': '存在不支持的附件格式', 'next_step': '查看附件格式和转换记录；补充格式支持后再重试本地交付。'}
    if delivery['status'] == 'complete':
        return {'stage': '交付完成', 'reason': '所需交付证据已齐全', 'next_step': '可预览或下载资料，无需重复提交。'}
    return {'stage': 'Markdown 交付', 'reason': delivery.get('reason'), 'next_step': '确认本地转换服务正常后，重试本地交付。'}
