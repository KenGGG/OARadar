"""Library directory naming and optional index publishing helpers."""
from __future__ import annotations

import json
from pathlib import Path

from sqlalchemy import func, select

from oa_knowledge.archive.integrity import sha256_file
from oa_knowledge.archive_classification import CLASSIFIER_REVISION
from oa_knowledge.db.models import ArchiveClassificationPlan, ArchivedFile
from oa_knowledge.title_screening import safe_segment, title_hash


def attachment_only_library(session):
    plan = session.scalar(select(ArchiveClassificationPlan).where(ArchiveClassificationPlan.active.is_(True)))
    return bool(plan and json.loads(plan.spec_json).get('delivery', {}).get('attachments_only'))



def _readable_leaf(row):
    date = row.initiated_at.strftime('%Y-%m-%d') if row.initiated_at else '日期待确认'
    # Retain punctuation and the original wording; replace Windows-invalid
    # characters only. Full titles and textual OA IDs remain in metadata.
    return date + '_' + safe_segment(row.title, 100)



def directory_names(rows):
    """Resolve all date/title collisions once for a batch."""
    used_by_day, names = {}, {}
    for row in rows:
        day = row.initiated_at.date() if row.initiated_at else None
        used = used_by_day.setdefault(day, set())
        base = _readable_leaf(row)
        leaf, number = base, 1
        while leaf.casefold() in used:
            number += 1
            leaf = f'{base}_{number}'
        used.add(leaf.casefold())
        names[row.oa_item_key] = leaf
    return names



def item_directory_name(session, row):
    from oa_knowledge.db.models import OAManifestItem
    day = row.initiated_at.strftime('%Y-%m-%d') if row.initiated_at else None
    condition = func.date(OAManifestItem.initiated_at) == day if day else OAManifestItem.initiated_at.is_(None)
    peers = session.scalars(select(OAManifestItem).where(condition).order_by(OAManifestItem.id)).all()
    used = set()
    for peer in peers:
        base = _readable_leaf(peer)
        leaf, number = base, 1
        while leaf.casefold() in used:
            number += 1
            leaf = f'{base}_{number}'
        used.add(leaf.casefold())
        if peer.oa_item_key == row.oa_item_key:
            return leaf
    return _readable_leaf(row)



def source_directory(decision: dict) -> Path:
    """A source directory ends in initiation date and original OA title."""
    if not decision.get("virtual_archive_path"):
        raise ValueError("excluded items have no active library directory")
    return Path(decision["virtual_archive_path"])



def publish_library_index(session, settings, item, manifest, decision):
    import os
    import yaml
    from urllib.parse import quote
    from oa_knowledge.db.models import MarkdownExport
    from oa_knowledge.markdown_export.render import SCHEMA_VERSION
    from oa_knowledge.source_markdown.publication import publish_in_transaction
    from oa_knowledge.source_roles import MARKDOWN_SOURCE_ROLES
    files=list(session.scalars(select(ArchivedFile).where(ArchivedFile.oa_item_id==item.id,
        ArchivedFile.file_role.in_(MARKDOWN_SOURCE_ROLES)).order_by(ArchivedFile.id)))
    exports={record.source_file_id:record for record in session.scalars(select(MarkdownExport).where(
        MarkdownExport.oa_item_id==item.id,MarkdownExport.document_kind=='attachment'))}
    if attachment_only_library(session):
        # Completion is a database fact, independent of a generated index.
        remaining = sum(not (exports.get(source.id) and exports[source.id].status == 'success'
            and (settings.workspace_root / exports[source.id].markdown_relpath).is_file()
            and sha256_file(settings.workspace_root / exports[source.id].markdown_relpath) == exports[source.id].markdown_sha256)
            for source in files)
        if not files and not manifest.no_attachment_confirmed:
            remaining += 1
        if manifest.processing_status not in {'downloaded','no_attachment'}:
            remaining += 1
        return settings.markdown_root / source_directory(decision), remaining
    destination=settings.markdown_root/source_directory(decision)/'_index.md'
    from oa_knowledge.markdown_classification import classify_document
    heading_type=classify_document(item.title)
    tags=set()if heading_type.needs_review else {heading_type.document_type}
    lines=[]; remaining=0
    for source in files:
        exported=exports.get(source.id)
        display=(source.original_name or '').replace('\\','\\\\').replace('[',r'\[').replace(']',r'\]')
        original=settings.data_root/source.local_relpath if source.local_relpath else None
        original_link=quote(os.path.relpath(original,destination.parent).replace(os.sep,'/'),safe='/') if original else None
        if exported and exported.status=='success':
            target=settings.workspace_root/exported.markdown_relpath
            if target.is_file() and sha256_file(target)==exported.markdown_sha256:
                metadata=yaml.safe_load(target.read_text(encoding='utf8')[4:].split('\n---\n',1)[0])
                tags.update(metadata.get('tags',[]))
                link=quote(os.path.relpath(target,destination.parent).replace(os.sep,'/'),safe='/')
                lines.append(f'- [{display}]({link})'+(f' · [原件]({original_link})'if original_link else ''))
                continue
        remaining+=1
        status=exported.status if exported else '待转换'
        lines.append(f'- {display}：{status}'+(f' · [原件]({original_link})'if original_link else ''))
    if not files:
        lines.append('- 无附件（已确认）。'if manifest.no_attachment_confirmed else '- 附件清单尚未确认。')
        remaining+=not manifest.no_attachment_confirmed
    complete=remaining==0 and manifest.processing_status in {'downloaded','no_attachment'}
    metadata={key:decision.get(key)for key in ('archive_category_id','archive_organization','archive_series',
        'archive_region','archive_year','source_organizations','classification_version','classification_source',
        'classification_reason','classification_status','needs_review','virtual_archive_path','library_revision')}
    metadata.update(title=item.title,oa_item_key=str(item.oa_item_key),source_channel='done',managed_by='oaradar',
        tags=sorted(tags),archive_status=manifest.processing_status,delivery_status='complete'if complete else'incomplete',
        initiated_at=item.initiated_at.isoformat()if item.initiated_at else None)
    text='---\n'+yaml.safe_dump(metadata,allow_unicode=True,sort_keys=False).rstrip()+'\n---\n\n# '+item.title+'\n\n## 附件\n\n'+'\n'.join(lines)+'\n'
    relative=destination.relative_to(settings.workspace_root).as_posix()
    record=session.scalar(select(MarkdownExport).where(MarkdownExport.oa_item_id==item.id,
        MarkdownExport.document_kind=='item_index',MarkdownExport.schema_version==SCHEMA_VERSION))
    old_relpath=record.markdown_relpath if record else None
    old_sha256=record.markdown_sha256 if record else None
    if (record and record.status == 'success' and old_relpath == relative and old_sha256 == title_hash(text)
            and destination.is_file() and sha256_file(destination) == old_sha256):
        return destination, remaining
    if record is None:
        record=MarkdownExport(oa_item_id=item.id,document_kind='item_index',schema_version=SCHEMA_VERSION,
            source_relpath=item.archive_relpath or '',source_sha256=title_hash(item.oa_item_key),
            markdown_relpath=relative,parse_engine='item_index',parse_engine_version=CLASSIFIER_REVISION,
            parse_config_hash=decision['classification_version'])
        session.add(record)
    record.markdown_relpath=relative
    record.status='success'
    publish_in_transaction(session, settings, record, text, old_relpath=old_relpath, old_sha256=old_sha256)
    return destination,remaining
