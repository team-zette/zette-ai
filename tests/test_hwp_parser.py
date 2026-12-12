import struct
from io import BytesIO

import pytest
from ai.gemini_input import serialize_gemini_input
from extraction import ExtractionInputConfig, adapt_extraction_input
from parser import hwp_parser
from parser.errors import ParserError
from parser.hwp_parser import decode_hwp_paragraph, extract_hwp_text
from preprocessing import build_common_document


def test_utf16_surrogate_pair():
    assert decode_hwp_paragraph('안내 😀 제출'.encode('utf-16-le')) == '안내 😀 제출'


def test_unpaired_surrogate():
    assert decode_hwp_paragraph(struct.pack('<H', 0xD83D)) == '\ufffd'


def test_truncated_extended_control():
    with pytest.raises(ParserError) as exc:
        decode_hwp_paragraph(struct.pack('<H', 0x0001))
    assert exc.value.reason == 'CORRUPTED_FILE'


def test_non_ole_file(tmp_path):
    bad = tmp_path / 'bad.hwp'
    bad.write_bytes(b'not an hwp')
    with pytest.raises(ParserError) as exc:
        extract_hwp_text(str(bad))
    assert exc.value.reason == 'CORRUPTED_FILE'


def test_missing_file(tmp_path):
    with pytest.raises(FileNotFoundError):
        extract_hwp_text(str(tmp_path / 'missing.hwp'))


def _record(tag, level, payload=b""):
    return struct.pack("<I", tag | (level << 10) | (len(payload) << 20)) + payload


def _paragraph(text, level=0):
    return _record(66, level) + _record(67, level + 1, text.encode("utf-16-le"))


def _table(rows, columns, cells, caption=None):
    header = _record(71, 1, b" lbt")
    if caption:
        header += _record(72, 2, struct.pack("<H", 1) + bytes(20)) + _paragraph(caption, 2)
    header += _record(77, 2, struct.pack("<IHH", 0, rows, columns) + bytes(12 + 2 * rows))
    for col, row, col_span, row_span, text in cells:
        header += _record(72, 2, struct.pack("<8H", 1, 0, 0, 0, col, row, col_span, row_span) + bytes(31))
        header += _paragraph(text, 2)
    return header


def _extract(records):
    blocks, tables = [], []
    hwp_parser._extract_section(records, "Section0", blocks, tables, 0)
    return blocks, tables


def test_hwp_merged_cell_caption_and_original_paragraph_order():
    records = _paragraph("앞 문단") + _table(2, 2, [
        (0, 0, 1, 2, "소득 증빙"), (1, 1, 1, 1, "해당자만 추가 제출"), (1, 0, 1, 1, "증명서 A 또는 B"),
    ], caption="제출 서류") + _paragraph("뒤 문단")
    blocks, [table] = _extract(records)
    assert [p["text"] for p in blocks] == [
        "앞 문단", "제출 서류", "소득 증빙", "해당자만 추가 제출", "증명서 A 또는 B", "뒤 문단",
    ]
    assert table["rows"] == table["columns"] == 2
    assert table["captions"] == ["Section0/paragraph_2"]
    assert table["cells"][0]["row_span"] == 2
    assert [c["row"] for c in table["cells"]] == [0, 1, 0]
    parsed = {"status": "success", "file_type": "hwp", "result": {"blocks": blocks, "tables": [table]}}
    adapted = adapt_extraction_input(
        build_common_document(parsed), document_id="hwp-table", config=ExtractionInputConfig(budget=100_000, measure=len),
    )
    assert adapted.status == "ready"
    paragraphs = adapted.document_input["paragraphs"]
    assert [p["text"] for p in paragraphs] == [p["text"] for p in blocks]
    for index, cell in {1: None, 2: "A1:A2", 3: "B2", 4: "B1"}.items():
        location = paragraphs[index]["source_location"]
        assert (location["locator_type"], location["section"], location["paragraph_index"]) == (
            "hwp_section", "Section0", index,
        )
        assert (location["table_index"], location["cell"]) == (0, cell)
    compact = serialize_gemini_input(adapted.document_input, adapted=True, mode="compact")
    assert '"cell":"A1:A2"' in compact and '"table_index":0' in compact


@pytest.mark.parametrize("coords", [[(0, 0), (0, 0)], [(0, 0), (2, 0)]])
def test_hwp_invalid_cell_topology_preserves_text_without_guessed_grid(coords):
    blocks, tables = _extract(_table(1, 2, [(col, row, 1, 1, "셀") for col, row in coords]))
    assert not tables
    assert [b["text"] for b in blocks] == ["셀", "셀"]
    assert all("table_index" not in b for b in blocks)


def test_hwp_truncated_table_record_raises_existing_corrupt_error():
    records = _table(1, 1, [(0, 0, 1, 1, "내용")])
    with pytest.raises(ParserError) as exc:
        _extract(records[:-1])
    assert exc.value.reason == "CORRUPTED_FILE"


def test_hwp_sections_are_ordered_and_table_ids_do_not_collide(monkeypatch, tmp_path):
    path = tmp_path / "mock.hwp"
    path.write_bytes(b"mock")
    streams = {
        "FileHeader": b"HWP Document File" + bytes(20),
        ("BodyText", "Section9"): _table(1, 1, [(0, 0, 1, 1, "두 번째")]),
        ("BodyText", "Section2"): _table(1, 1, [(0, 0, 1, 1, "첫 번째")]),
    }

    class MockOle:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return None

        def listdir(self):
            return [list(key) for key in streams if isinstance(key, tuple)]

        def openstream(self, key):
            return BytesIO(streams[tuple(key) if isinstance(key, list) else key])

    monkeypatch.setattr(hwp_parser.olefile, "isOleFile", lambda _: True)
    monkeypatch.setattr(hwp_parser.olefile, "OleFileIO", lambda _: MockOle())
    result = extract_hwp_text(str(path))
    assert [(b["location"], b["table_index"]) for b in result["blocks"]] == [
        ("Section2/paragraph_1", 0), ("Section9/paragraph_1", 1),
    ]
