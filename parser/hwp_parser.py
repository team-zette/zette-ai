
from pathlib import Path
import re
import struct
import zlib

import olefile


def decode_hwp_paragraph(payload: bytes) -> str:
    """HWP 문단의 제어 코드를 건너뛰고 일반 텍스트를 추출한다."""

    chars = []
    i = 0

    # 추가 데이터를 포함하는 HWP 제어 문자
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

        if code in extended_controls:
            # 확장 제어 문자는 총 8 UTF-16 코드 단위(16바이트)
            i += 16
            continue

        if code == 0x0009:
            chars.append("\t")
        elif code in (0x000A, 0x000D):
            chars.append("\n")
        elif code >= 0x0020:
            chars.append(chr(code))

        i += 2

    return "".join(chars).strip()


def extract_hwp_text(file_path: str) -> dict:
    """HWP 5.x 문서의 본문 텍스트를 섹션별로 추출한다."""

    path = Path(file_path)

    if not path.is_file():
        raise FileNotFoundError(f"파일을 찾을 수 없습니다: {file_path}")

    if not olefile.isOleFile(str(path)):
        raise ValueError("올바른 HWP 파일이 아닙니다.")

    blocks = []

    try:
        with olefile.OleFileIO(str(path)) as hwp:
            header = hwp.openstream("FileHeader").read()

            if header[:17] != b"HWP Document File":
                raise ValueError("지원하지 않는 HWP 형식입니다.")

            if header[36] & 0x02:
                raise ValueError("암호화된 HWP 파일은 지원하지 않습니다.")

            is_compressed = bool(header[36] & 0x01)

            sections = sorted(
                (
                    item for item in hwp.listdir()
                    if len(item) == 2
                    and item[0] == "BodyText"
                    and re.fullmatch(r"Section\d+", item[1])
                ),
                key=lambda item: int(item[1][7:]),
            )

            if not sections:
                raise ValueError("HWP 본문 섹션을 찾을 수 없습니다.")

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
                            raise ValueError("손상된 HWP 레코드입니다.")
                        size = struct.unpack_from(
                            "<I", data, offset
                        )[0]
                        offset += 4

                    if offset + size > len(data):
                        raise ValueError("손상된 HWP 레코드입니다.")

                    payload = data[offset:offset + size]
                    offset += size

                    # HWPTAG_PARA_TEXT = 67
                    if tag_id != 67:
                        continue

                    paragraph_index += 1

                    if len(payload) % 2:
                        continue

                    text = decode_hwp_paragraph(payload)

                    if text:
                        blocks.append({
                            "text": text,
                            "location": (
                                f"{section_name}/paragraph_{paragraph_index}"
                            ),
                        })

        return {
            "text": "\n".join(b["text"] for b in blocks),
            "blocks": blocks,
        }

    except (OSError, zlib.error, struct.error) as exc:
        raise ValueError(
            "HWP 파일을 읽거나 압축 해제할 수 없습니다."
        ) from exc
