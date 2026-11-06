import struct
import pytest
from parser.errors import ParserError
from parser.hwp_parser import decode_hwp_paragraph, extract_hwp_text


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