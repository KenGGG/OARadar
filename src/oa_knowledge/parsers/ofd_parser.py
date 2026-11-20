"""Conservative local OFD extraction, with bounded full-page scan OCR."""
from pathlib import Path, PurePosixPath
import posixpath
import re
import math
import zipfile
import xml.etree.ElementTree as ET

from oa_knowledge.parsers.router import ParseResult

VERSION = 'ofd-text-v3.9-windows-ocr'


def _full_page_scan(content, document):
    """Only a single upright full-page raster can bypass an OFD renderer."""
    def nodes(root, tag):
        return [n for n in root.iter() if n.tag.split('}')[-1] == tag]
    images = nodes(content, 'ImageObject')
    if len(images) != 1 or any(nodes(content, tag) for tag in ('TextObject','PathObject','CompositeObject')):
        return None
    if nodes(content, 'Clips') or nodes(content, 'Clip'):
        return None
    image = images[0]
    if any(n.get('Clip') or n.get('Clips') or (n is not image and n.get('CTM')) for n in content.iter()):
        return None
    boxes = nodes(content, 'PhysicalBox') or nodes(document, 'PhysicalBox')
    if not boxes:
        return None
    try:
        box = [float(v) for v in boxes[0].text.split()]
        boundary = [float(v) for v in image.attrib['Boundary'].split()]
        matrix = [float(v) for v in image.attrib['CTM'].split()]
        if len(box)!=4 or len(boundary)!=4 or len(matrix)!=6 or not all(math.isfinite(v) for v in box+boundary+matrix):
            return None
        if min(box[2:]) <= 0 or min(boundary[2:]) <= 0:
            return None
        # Scanned pages can have small margins or scanner overscan. Still
        # require a single upright image covering nearly the entire page.
        if any(abs(a-b) > size * .05 for a, b, size in zip(box, boundary, box[2:]*2)):
            return None
        expected = [boundary[2],0,0,boundary[3],0,0]
        if any(abs(a-b)>.1 for a,b in zip(matrix,expected)):
            return None
    except (KeyError, ValueError, AttributeError):
        return None
    return image


def _page_text(root):
    """Reassemble horizontal runs by baseline, retaining XML order otherwise.

    Do not guess geometry for rotated, transformed, vertical or incomplete
    objects. Those retain the original lossless text extraction.
    """
    codes = [node for node in root.iter() if node.tag.split('}')[-1] == 'TextCode']
    original = '\n'.join(''.join(node.itertext()) for node in codes).strip()
    parents = {child: parent for parent in root.iter() for child in parent}
    runs = []
    try:
        for code in codes:
            owner = parents.get(code)
            if owner is None or owner.tag.split('}')[-1] != 'TextObject':
                return original
            ancestor = owner
            while ancestor is not None:
                if ancestor.get('CTM') or ancestor.get('ReadDirection', '0') != '0' or ancestor.get('CharDirection', '0') != '0':
                    return original
                ancestor = parents.get(ancestor)
            boundary = [float(v) for v in owner.attrib['Boundary'].split()]
            if len(boundary) != 4 or not all(math.isfinite(v) for v in boundary):
                return original
            x, y, width, height = boundary
            dx, dy = float(code.attrib['X']), float(code.attrib['Y'])
            size = float(owner.get('Size', height))
            if not all(math.isfinite(v) for v in (dx, dy, size)) or min(width, height, size) <= 0:
                return original
            # A run with changing vertical advances may span several rows.
            # Keep its text intact rather than assigning all of it one baseline.
            if any(float(v) != 0 for v in code.get('DeltaY', '').split() if v != 'g'):
                return original
            value = ''.join(code.itertext())
            if '\n' in value or '\r' in value:
                return original
            runs.append((y + dy, x + dx, x + width, size, value))
    except (KeyError, ValueError):
        return original
    lines = []
    for run in sorted(runs, key=lambda r: (r[0], r[1])):
        if lines and abs(run[0] - lines[-1][0][0]) <= min(run[3], lines[-1][0][3]) * .15:
            lines[-1].append(run)
        else:
            lines.append([run])
    result = []
    for line in lines:
        parts, right, previous_size = [], None, None
        for _, left, end, size, value in sorted(line, key=lambda r: r[1]):
            if right is not None and left - right > min(size, previous_size) * .8:
                parts.append(' ')
            parts.append(value)
            right, previous_size = max(right or end, end), size
        result.append(''.join(parts))
    return '\n'.join(result).strip()


def parse_with_ofd(file_path, output_dir, *, profile_version='legacy', ocr_image=None):
    output = Path(output_dir)
    output.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(file_path) as archive:
        members = {info.filename: info for info in archive.infolist()}
        if len(members) != len(archive.infolist()):
            raise RuntimeError('ofd_duplicate_member')
        if len(members) > 10000 or sum(info.file_size for info in members.values()) > 512 * 1024**2:
            raise RuntimeError('ofd_expansion_limit')

        def path(base, relative):
            value = str(relative or '').replace('\\', '/')
            if value.startswith('/') or re.match(r'^[a-zA-Z]:', value):
                raise RuntimeError('ofd_unsafe_reference')
            target = posixpath.normpath(posixpath.join(base, value))
            if len(PurePosixPath(target).parts) > 10:
                raise RuntimeError('depth_limit_reached')
            if '..' in PurePosixPath(target).parts or target not in members:
                raise RuntimeError('ofd_missing_or_unsafe_reference')
            return target

        def read(name, *, image=False):
            info = members[name]
            if info.flag_bits & 1:
                raise RuntimeError('ofd_encrypted_member')
            if info.file_size > (80 if image else 32) * 1024**2:
                raise RuntimeError('ofd_member_size_limit')
            return archive.read(name)

        def xml(name):
            data = read(name)
            if b'<!DOCTYPE' in data.upper() or b'<!ENTITY' in data.upper():
                raise RuntimeError('ofd_unsafe_xml')
            return ET.fromstring(data)

        def nodes(root, name):
            return [node for node in root.iter() if node.tag.split('}')[-1] == name]

        root = xml('OFD.xml')
        documents = nodes(root, 'DocRoot')
        if len(documents) != 1:
            raise RuntimeError('ofd_multiple_documents_need_review')
        document_path = path('', documents[0].text)
        base = posixpath.dirname(document_path)
        document = xml(document_path)
        annotations = {}
        for reference in nodes(document, 'Annotations'):
            index_path = path(base, reference.text)
            index = xml(index_path)
            for page in nodes(index, 'Page'):
                contents, images = [], []
                for reference in nodes(page, 'FileLoc'):
                    note = xml(path(posixpath.dirname(index_path), reference.text))
                    images.extend(nodes(note, 'ImageObject') + nodes(note, 'CompositeObject'))
                    contents.extend(''.join(node.itertext()) for node in nodes(note, 'TextCode'))
                annotations[page.get('PageID')] = ('\n'.join(contents), images)
        media, image_units = {}, {}
        for kind in ('PublicRes', 'DocumentRes'):
            for reference in nodes(document, kind):
                resource_path = path(base, reference.text)
                resource = xml(resource_path)
                resource_base = posixpath.normpath(posixpath.join(posixpath.dirname(resource_path), resource.get('BaseLoc', '')))
                for unit in nodes(resource, 'CompositeGraphicUnit'):
                    images = nodes(unit, 'ImageObject')
                    if len(images) == 1 and all(
                            node.tag.split('}')[-1] in {'CompositeGraphicUnit', 'Content', 'PageBlock', 'ImageObject'}
                            for node in unit.iter()):
                        image_units[unit.get('ID')] = images[0].get('ResourceID')
                for entry in nodes(resource, 'MultiMedia'):
                    values = nodes(entry, 'MediaFile')
                    if entry.get('Type') == 'Image' and len(values) == 1:
                        media[entry.get('ID')] = path(resource_base, values[0].text)
        pages = nodes(document, 'Page')
        if not pages:
            raise RuntimeError('ofd_no_pages')
        sections, image_count, ocr_pages = [], 0, []
        for number, page in enumerate(pages, 1):
            content = xml(path(base, page.get('BaseLoc')))
            if nodes(content, 'CompositeObject'):
                raise RuntimeError('ofd_composite_objects_need_review')
            text = _page_text(content)
            blank = not text and all(node.tag.split('}')[-1] in {'Page', 'Area', 'PhysicalBox', 'Content', 'Layer', 'PageBlock'}
                                     for node in content.iter())
            if blank:
                text = '（原件空白页）'
            elif not text or '\ufffd' in text or re.search('[\ue000-\uf8ff]', text):
                scan = _full_page_scan(content, document) if not text else None
                if scan is None or ocr_image is None:
                    raise RuntimeError('ofd_page_requires_ocr')
                if len(pages) > 100:
                    raise RuntimeError('ofd_ocr_page_limit')
                source = media.get(scan.get('ResourceID'))
                if not source:
                    raise RuntimeError('ofd_image_resource_missing')
                text = ocr_image(read(source), output/'ocr'/f'page-{number:04d}')
                no_body = any(re.fullmatch(r'[（(]此页无正文[）)]', re.sub(r'\s+', '', line))
                              for line in text.splitlines())
                if (len(text.strip()) < 40 and not no_body) or '\ufffd' in text or re.search('[\ue000-\uf8ff]', text):
                    raise RuntimeError('ofd_page_ocr_low_quality')
                if no_body and len(text.strip()) < 40:
                    text = '（此页无正文）'
                ocr_pages.append(number)
            lines = [f'## 第 {number} 页', text]
            annotation, annotation_images = annotations.pop(page.get('ID'), ('', []))
            if annotation or annotation_images:
                if '\ufffd' in annotation or re.search('[\ue000-\uf8ff]', annotation):
                    raise RuntimeError('ofd_annotation_requires_ocr')
                lines.extend(['### 原文批注', annotation])
            for image in [*nodes(content, 'ImageObject'), *annotation_images]:
                resource_id = image.get('ResourceID')
                if image.tag.split('}')[-1] == 'CompositeObject':
                    resource_id = image_units.get(resource_id)
                    if not resource_id:
                        raise RuntimeError('ofd_annotation_images_need_review')
                source = media.get(resource_id)
                if not source:
                    raise RuntimeError('ofd_image_resource_missing')
                data = read(source, image=True)
                # Pillow validates actual bytes; unsupported image encodings
                # must not disappear silently from the delivered document.
                import io
                from PIL import Image
                with Image.open(io.BytesIO(data)) as opened:
                    if opened.width * opened.height > 80_000_000:
                        raise RuntimeError('ofd_image_pixel_limit')
                    opened.load()
                    image_count += 1
                    destination = output / 'images' / f'image-{image_count}.png'
                    destination.parent.mkdir(exist_ok=True)
                    opened.save(destination, format='PNG')
                label = '原文批注图片' if image in annotation_images else '原文图片'
                lines.append(f'![{label}](images/{destination.name})')
            sections.append('\n\n'.join(lines))
        if any(text or images for text, images in annotations.values()):
            raise RuntimeError('ofd_annotation_page_missing')
    text = '\n\n'.join(sections)
    if ocr_pages:
        text = '<!-- source-text: local-windows-ocr -->\n\n' + text
    target = output / 'document.md'
    target.write_text(text, encoding='utf8')
    return ParseResult(target, 'ofd', VERSION, 0.85 if ocr_pages else 0.9,
                       warnings=['local_windows_ocr_text'] if ocr_pages else [], text_length=len(text),
                       image_count=image_count, profile_version=profile_version)
