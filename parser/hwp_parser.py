from pathlib import Path
import re
import struct
import zlib

import olefile

from parser.errors import ParserError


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

                offset = 0
                paragraph_index = 0

                while offset + 4 <= len(data):
                    record_header = struct.unpack_from(
                        "<I", data, offset
                    )[0]
                    offset += 4

                    tag_id = record_header & 0x3FF
                    size = (record_header >> 20) & 0xFFF

                    if size == 0xFFF:
                        if offset + 4 > len(data):
                            raise ParserError(
                                "손상된 HWP 레코드입니다.",
                                reason="CORRUPTED_FILE",
                            )

                        size = struct.unpack_from(
                            "<I", data, offset
                        )[0]
                        offset += 4

                    if offset + size > len(data):
                        raise ParserError(
                            "손상된 HWP 레코드입니다.",
                            reason="CORRUPTED_FILE",
                        )

                    payload = data[offset:offset + size]
                    offset += size

                    # HWPTAG_PARA_TEXT = 67
                    if tag_id != 67:
                        continue

                    paragraph_index += 1

                    if len(payload) % 2:
                        raise ParserError(
                            "손상된 HWP 문단 데이터입니다.",
                            reason="CORRUPTED_FILE",
                        )

                    text = decode_hwp_paragraph(payload)

                    if text:
                        blocks.append({
                            "text": text,
                            "location": (
                                f"{section_name}/paragraph_{paragraph_index}"
                            ),
                        })

        return {
            "text": "\n".join(
                block["text"] for block in blocks
            ),
            "blocks": blocks,
        }

    except (OSError, zlib.error, struct.error, KeyError) as exc:
        raise ParserError(
            "HWP 파일을 읽거나 압축 해제할 수 없습니다.",
            reason="CORRUPTED_FILE",
        ) from exc
