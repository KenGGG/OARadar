from tools.recover_local_image_ocr import image_sources


def test_jpeg_members_are_included_without_descending_into_ocr_outputs(tmp_path):
    source = tmp_path / 'synthetic-archive'
    source.mkdir()
    for name in ['member-0000.jpg', 'member-0001.jpeg', 'member-0002.JPEG', 'member-0003.pdf', 'unrelated.jpg']:
        (source / name).write_bytes(b'synthetic enumeration fixture')
    outputs = source / 'image-ocr'
    outputs.mkdir()
    (outputs / 'member-0004.jpg').write_bytes(b'synthetic derived output')
    assert [p.name for p in image_sources(tmp_path)] == ['member-0000.jpg', 'member-0001.jpeg', 'member-0002.JPEG']
