from pathlib import Path
from zipfile import ZipFile, BadZipFile

import olefile


class FileFormatError(ValueError):
    """실제 파일 형식과 확장자가 일치하지 않는 경우."""


def _is_docx(path: Path) -> bool:
    try:
        with ZipFile(path) as archive:
            names = set(archive.namelist())

            return {
                "[Content_Types].xml",
                "_rels/.rels",
                "word/document.xml",
            }.issubset(names)

    except (BadZipFile, OSError, ValueError):
        return False


def _is_hwp(path: Path) -> bool:
    try:
        if not olefile.isOleFile(str(path)):
            return False

        with olefile.OleFileIO(str(path)) as document:
            if not document.exists("FileHeader"):
                return False

            with document.openstream("FileHeader") as stream:
                header = stream.read(37)

            return (
                len(header) >= 37
                and header.startswith(b"HWP Document File")
            )

    except (OSError, ValueError):
        return False


def validate_file_format(
    file_path: str | Path,
    extension: str,
) -> None:
    """파일 시그니처와 주요 내부 구조를 검증한다."""

    path = Path(file_path)
    extension = extension.lower()

    with path.open("rb") as file:
        header = file.read(1024)

    if extension == ".pdf":
        valid = b"%PDF-" in header

    elif extension == ".png":
        valid = header.startswith(
            b"\x89PNG\r\n\x1a\n"
        )

    elif extension in {".jpg", ".jpeg"}:
        valid = header.startswith(b"\xff\xd8\xff")

    elif extension == ".docx":
        valid = _is_docx(path)

    elif extension == ".hwp":
        valid = _is_hwp(path)

    else:
        valid = False

    if not valid:
        raise FileFormatError(
            "파일 확장자와 실제 파일 형식이 일치하지 "
            "않거나 지원하지 않는 파일 구조입니다."
        )