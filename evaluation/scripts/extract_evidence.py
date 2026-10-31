#!/usr/bin/env python3
"""비공개 라벨링을 위한 PDF, DOCX, HWP 근거 텍스트 추출기."""

from __future__ import annotations

import json
import re
import struct
import sys
import zlib
from pathlib import Path

import pdfplumber
from docx import Document
from PIL import Image


ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "evaluation" / "documents" / "originals"
OUTPUT = ROOT / "evaluation" / "evidence_text"


def clean_text(text: str) -> str:
    """추출 문자열에서 제어 문자와 반복 공백을 정리한다."""
    text = text.replace("\x00", "")
    text = re.sub(r"[\x01-\x08\x0b\x0c\x0e-\x1f]", " ", text)
    return re.sub(r"[ \t]+", " ", text).strip()


def extract_pdf(path: Path) -> dict:
    """PDF 페이지별 텍스트를 추출한다."""
    pages = []
    with pdfplumber.open(path) as document:
        for number, page in enumerate(document.pages, 1):
            pages.append({"page": number, "text": page.extract_text() or ""})
    return {"kind": "pdf", "pages": pages}


def extract_docx(path: Path) -> dict:
    """DOCX 문단과 표 셀 텍스트를 추출한다."""
    document = Document(path)
    paragraphs = [
        {"paragraph_index": index, "text": paragraph.text}
        for index, paragraph in enumerate(document.paragraphs)
        if paragraph.text.strip()
    ]
    tables = []
    for table_index, table in enumerate(document.tables):
        rows = []
        for row_index, row in enumerate(table.rows):
            rows.append({
                "row_index": row_index,
                "cells": [cell.text for cell in row.cells],
            })
        tables.append({"table_index": table_index, "rows": rows})
    return {"kind": "docx", "paragraphs": paragraphs, "tables": tables}


def extract_hwp(path: Path) -> dict:
    """HWP BodyText 섹션의 문단 텍스트를 추출한다."""
    try:
        import olefile
    except ImportError as error:
        raise RuntimeError("olefile 패키지가 필요합니다") from error

    ole = olefile.OleFileIO(path)
    header = ole.openstream("FileHeader").read()
    compressed = bool(struct.unpack_from("<I", header, 36)[0] & 1)
    section_names = sorted(
        ("/".join(parts) for parts in ole.listdir() if parts and parts[0] == "BodyText"),
        key=lambda name: int(re.search(r"(\d+)$", name).group(1)),
    )
    sections = []
    for section_index, name in enumerate(section_names):
        data = ole.openstream(name).read()
        if compressed:
            data = zlib.decompress(data, -15)
        offset = 0
        paragraphs = []
        paragraph_index = 0
        while offset + 4 <= len(data):
            header_value = struct.unpack_from("<I", data, offset)[0]
            offset += 4
            tag_id = header_value & 0x3FF
            size = (header_value >> 20) & 0xFFF
            if size == 0xFFF:
                if offset + 4 > len(data):
                    break
                size = struct.unpack_from("<I", data, offset)[0]
                offset += 4
            payload = data[offset:offset + size]
            offset += size
            if tag_id == 67:
                text = clean_text(payload.decode("utf-16le", errors="ignore"))
                if text:
                    paragraphs.append({"paragraph_index": paragraph_index, "text": text})
                    paragraph_index += 1
        sections.append({"section_index": section_index, "paragraphs": paragraphs})
    return {"kind": "hwp", "compressed": compressed, "sections": sections}


def extract_image(path: Path) -> dict:
    """이미지의 공개 가능한 기하 메타데이터만 추출한다."""
    with Image.open(path) as image:
        return {"kind": "image", "width": image.width, "height": image.height, "mode": image.mode}


def main() -> None:
    """지원 형식의 원본을 순회해 비공개 근거 텍스트를 만든다."""
    OUTPUT.mkdir(parents=True, exist_ok=True)
    for path in sorted(SOURCE.iterdir()):
        suffix = path.suffix.lower()
        if suffix == ".pdf":
            result = extract_pdf(path)
        elif suffix == ".docx":
            result = extract_docx(path)
        elif suffix == ".hwp":
            result = extract_hwp(path)
        elif suffix in {".jpg", ".jpeg", ".png"}:
            result = extract_image(path)
        else:
            continue
        result["source_file"] = path.name
        output_path = OUTPUT / f"{path.stem}.json"
        output_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"{path.name} -> {output_path.name}")


if __name__ == "__main__":
    main()
