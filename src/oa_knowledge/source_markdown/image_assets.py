"""Stage referenced parser images with portable Windows path budgets."""
import os
from pathlib import Path
import shutil
from oa_knowledge.markdown_export.publisher import IMAGE_LINK


def _path_units(path):
    return len(str(path).encode('utf-16-le')) // 2


def stage_parser_images(body, parsed_path, destination, assets, *, windows=None):
    windows = os.name == 'nt' if windows is None else windows
    entries = []
    for link in sorted(set(IMAGE_LINK.findall(body))):
        if link.startswith('data:'):
            continue
        relative = Path(link)
        if relative.is_absolute() or '..' in relative.parts:
            raise ValueError('unsafe parser image path')
        child = (parsed_path.parent / relative).resolve()
        child.relative_to(parsed_path.parent.resolve())
        if child.suffix.lower() not in {'.png', '.jpg', '.jpeg', '.gif', '.webp', '.svg', '.bmp', '.tif', '.tiff'} or not child.is_file():
            continue
        entries.append((link, relative, child))
    final_assets = destination.with_name(destination.name.removesuffix('.md') + '.assets')
    compact = windows and any(_path_units(final_assets / relative) > 240
        or _path_units(destination.parent / '.md-XXXXXXXX' / 'a' / relative) > 240
        for _, relative, _ in entries)
    replacements = {}
    for number, (link, relative, child) in enumerate(entries, 1):
        if compact:
            relative = Path(f'{number:x}{child.suffix.lower()}')
        if windows and (_path_units(final_assets / relative) > 259
                        or _path_units(destination.parent / '.md-XXXXXXXX' / 'a' / relative) > 259):
            raise ValueError('published_image_path_limit')
        target = assets / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(child, target)
        replacements[link] = relative.as_posix()
    def replace(match):
        original = match.group(1)
        changed = replacements.get(original)
        return match.group(0).replace('(' + original + ')', '(' + changed + ')') if changed else match.group(0)
    return IMAGE_LINK.sub(replace, body)
