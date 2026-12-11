from dataclasses import dataclass, field
from pathlib import Path
import re
import struct
import zlib

import olefile

from parser.errors import ParserError

PARA_HEADER, PARA_TEXT, CTRL_HEADER, LIST_HEADER, TABLE = 66, 67, 71, 72, 77
TABLE_CONTROL = b" lbt"
MAX_TRACKED_CELLS = 512


def _section_records(data):
    offset = 0
    while offset + 4 <= len(data):
        header = struct.unpack_from("<I", data, offset)[0]
        offset += 4
        size = header >> 20
        if size == 0xFFF:
            if offset + 4 > len(data):
                raise ParserError("손상된 HWP 레코드입니다.", reason="CORRUPTED_FILE")
            size = struct.unpack_from("<I", data, offset)[0]
            offset += 4
        if offset + size > len(data):
            raise ParserError("손상된 HWP 레코드입니다.", reason="CORRUPTED_FILE")
        yield header & 0x3FF, (header >> 10) & 0x3FF, data[offset:offset + size]
        offset += size


@dataclass
class _Table:
    index: int
    level: int
    rows: int = 0
    columns: int = 0
    cells: list = field(default_factory=list)
    captions: list = field(default_factory=list)
    current: list | None = None
    remaining: int = 0
    paragraph_open: bool = False
    valid: bool = True

    def read(self, tag, level, payload):
        if not self.valid:
            return
        if tag == CTRL_HEADER and payload[:4] == TABLE_CONTROL:
            # Nested controls need separate ownership and reading order.
            self.valid = False
        elif level == self.level + 1:
            self.paragraph_open = False
            if tag == TABLE:
                if self.rows or len(payload) < 20 or self.remaining:
                    self.valid = False
                    return
                self.rows, self.columns = struct.unpack_from("<HH", payload, 4)
                self.valid = bool(self.rows and self.columns and len(payload) >= 20 + 2 * self.rows)
                self.current = None
            elif tag == LIST_HEADER:
                self._start_list(payload)
            elif tag == PARA_HEADER:
                if self.current is None or self.remaining == 0:
                    self.valid = False
                else:
                    self.remaining -= 1
                    self.paragraph_open = True

    def _start_list(self, payload):
        if self.remaining:
            self.valid = False
            return
        if not self.rows and len(payload) == 22:
            self.current = self.captions
        elif self.rows and len(payload) in {38, 47} and len(self.cells) < MAX_TRACKED_CELLS:
            # Common HWP 5 list-header layout: 8-byte prefix, then cell
            # column, row and spans. Unknown variants keep flat text.
            column, row, column_span, row_span = struct.unpack_from("<4H", payload, 8)
            if not (column_span and row_span and column + column_span <= self.columns
                    and row + row_span <= self.rows):
                self.valid = False
                return
            self.current = []
            self.cells.append((row, column, row_span, column_span, self.current))
        else:
            self.valid = False
            return
        self.remaining = struct.unpack_from("<H", payload)[0]

    def finish(self, section):
        if not self.valid or self.remaining or not self.cells:
            return None
        if sum(rs * cs for _, _, rs, cs, _ in self.cells) != self.rows * self.columns:
            return None
        rectangles = []
        for row, col, rs, cs, _ in self.cells:
            if any(row < r1 and r0 < row + rs and col < c1 and c0 < col + cs
                   for r0, c0, r1, c1 in rectangles):
                return None
            rectangles.append((row, col, row + rs, col + cs))
        cells = []
        for row, col, rs, cs, blocks in self.cells:
            grid = {"row": row, "column": col, "row_span": rs, "column_span": cs}
            for block in blocks:
                block.update(table_index=self.index, grid=grid)
            cells.append({**grid, "paragraphs": [block["location"] for block in blocks]})
        for block in self.captions:
            block["table_index"] = self.index
        return {"table_index": self.index, "section": section, "rows": self.rows, "columns": self.columns,
                "cells": cells, "captions": [block["location"] for block in self.captions]}


def _extract_section(data, section, blocks, tables, table_index):
    paragraph_index = 0
    table = None
    for tag, level, payload in _section_records(data):
        if table and level <= table.level:
            confirmed = table.finish(section)
            if confirmed:
                tables.append(confirmed)
            table = None
        if table:
            table.read(tag, level, payload)
        elif tag == CTRL_HEADER and payload[:4] == TABLE_CONTROL:
            table = _Table(table_index, level)
            table_index += 1
        if tag != PARA_TEXT:
            continue
        paragraph_index += 1
        if len(payload) % 2:
            raise ParserError("손상된 HWP 문단 데이터입니다.", reason="CORRUPTED_FILE")
        text = decode_hwp_paragraph(payload)
        block = {"text": text, "location": f"{section}/paragraph_{paragraph_index}"}
        if text:
            blocks.append(block)
        if table and table.valid and level == table.level + 2 and table.paragraph_open:
            table.paragraph_open = False
            if text:
                table.current.append(block)
    if table:
        confirmed = table.finish(section)
        if confirmed:
            tables.append(confirmed)
    return table_index

def decode_hwp_paragraph(payload: bytes) -> str:
    """HWP 제어 코드를 건너뛰고 UTF-16 텍스트를 추출한다."""

    chars = []
    i = 0

    extended_controls = {
        0x0001, 0x0002, 0x0003,
        0x000B, 0x000C,
        0x000E, 0x000F,
        0x0010, 0x0011, 0x0012,
        0x0013, 0x0014, 0x0015,
        0x0016, 0x0017,
    }

    while i + 1 < len(payload):
        code = struct.unpack_from("<H", payload, i)[0]

        # 확장 제어 문자: 총 16바이트
        if code in extended_controls:
            if i + 16 > len(payload):
                raise ParserError(
                    "손상된 HWP 제어 문자 데이터입니다.",
                    reason="CORRUPTED_FILE",
                )

            i += 16
            continue

        if code == 0x0009:
            chars.append("\t")

        elif code in (0x000A, 0x000D):
            chars.append("\n")

        elif 0xD800 <= code <= 0xDBFF:
            # UTF-16 상위 서로게이트
            if i + 3 < len(payload):
                next_code = struct.unpack_from(
                    "<H", payload, i + 2
                )[0]

                if 0xDC00 <= next_code <= 0xDFFF:
                    codepoint = (
                        0x10000
                        + ((code - 0xD800) << 10)
                        + (next_code - 0xDC00)
                    )

                    chars.append(chr(codepoint))
                    i += 4
                    continue

            # 짝이 없는 상위 서로게이트
            chars.append("\uFFFD")

        elif 0xDC00 <= code <= 0xDFFF:
            # 짝이 없는 하위 서로게이트
            chars.append("\uFFFD")

        elif code >= 0x0020:
            chars.append(chr(code))

        i += 2

    return "".join(chars).strip()


def extract_hwp_text(file_path: str) -> dict:
    """HWP 5.x 문서의 본문 텍스트를 섹션별로 추출한다."""

    path = Path(file_path)

    if not path.is_file():
        raise FileNotFoundError(
            f"파일을 찾을 수 없습니다: {file_path}"
        )

    if not olefile.isOleFile(str(path)):
        raise ParserError(
            "올바른 HWP 파일이 아닙니다.",
            reason="CORRUPTED_FILE",
        )

    blocks = []
    tables = []
    table_index = 0

    try:
        with olefile.OleFileIO(str(path)) as hwp:
            header = hwp.openstream("FileHeader").read()

            if (
                len(header) < 37
                or header[:17] != b"HWP Document File"
            ):
                raise ParserError(
                    "지원하지 않거나 손상된 HWP 형식입니다.",
                    reason="CORRUPTED_FILE",
                )

            if header[36] & 0x02:
                raise ParserError(
                    "암호화된 HWP 파일은 지원하지 않습니다.",
                    reason="PASSWORD_PROTECTED",
                )

            is_compressed = bool(header[36] & 0x01)

            sections = sorted(
                (
                    item
                    for item in hwp.listdir()
                    if len(item) == 2
                    and item[0] == "BodyText"
                    and re.fullmatch(r"Section\d+", item[1])
                ),
                key=lambda item: int(item[1][7:]),
            )

            if not sections:
                raise ParserError(
                    "HWP 본문 섹션을 찾을 수 없습니다.",
                    reason="CORRUPTED_FILE",
                )

            for section_path in sections:
                section_name = section_path[1]
                data = hwp.openstream(section_path).read()

                if is_compressed:
                    data = zlib.decompress(data, -15)

                table_index = _extract_section(data, section_name, blocks, tables, table_index)

        return {
            "text": "\n".join(
                block["text"] for block in blocks
            ),
            "blocks": blocks,
            "tables": tables,
        }

    except (OSError, zlib.error, struct.error, KeyError) as exc:
        raise ParserError(
            "HWP 파일을 읽거나 압축 해제할 수 없습니다.",
            reason="CORRUPTED_FILE",
        ) from exc
