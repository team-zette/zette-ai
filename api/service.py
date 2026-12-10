import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory

from fastapi import UploadFile

from api.file_validation import (
    FileFormatError,
    validate_file_format,
)
SUPPORTED_EXTENSIONS = {
    ".pdf",
    ".docx",
    ".hwp",
    ".png",
    ".jpg",
    ".jpeg",
}

MAX_FILE_SIZE = 25 * 1024 * 1024
CHUNK_SIZE = 1024 * 1024


class FileInputError(Exception):
    pass


async def save_uploaded_file(
    file: UploadFile,
    temp_dir: str,
) -> dict:
    original_filename = file.filename or ""
    extension = Path(original_filename).suffix.lower()

    if extension not in SUPPORTED_EXTENSIONS:
        raise FileInputError(
            "지원하지 않는 파일 형식입니다."
        )

    file_path = Path(temp_dir) / f"document{extension}"

    sha256 = hashlib.sha256()
    size_bytes = 0

    with file_path.open("wb") as output:
        while chunk := await file.read(CHUNK_SIZE):
            size_bytes += len(chunk)

            if size_bytes > MAX_FILE_SIZE:
                raise FileInputError(
                    "파일 크기 제한을 초과했습니다."
                )

            sha256.update(chunk)
            output.write(chunk)

    if size_bytes == 0:
        raise FileInputError("빈 파일입니다.")

    try:
        validate_file_format(file_path, extension)

    except FileFormatError as exc:
        raise FileInputError(str(exc)) from exc

    return {
        "file_path": str(file_path),
        "original_filename": original_filename,
        "extension": extension,
        "content_type": file.content_type,
        "size_bytes": size_bytes,
        "sha256": sha256.hexdigest(),
    }


async def inspect_upload(file: UploadFile) -> dict:
    with TemporaryDirectory(prefix="zette_ai_") as temp_dir:
        saved = await save_uploaded_file(file, temp_dir)

        return {
            key: value
            for key, value in saved.items()
            if key != "file_path"
        }
FILE_TYPE_MAP = {
    ".pdf": ("pdf", "application/pdf"),
    ".docx": (
        "docx",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ),
    ".hwp": ("hwp", "application/x-hwp"),
    ".png": ("image", "image/png"),
    ".jpg": ("image", "image/jpeg"),
    ".jpeg": ("image", "image/jpeg"),
}


def build_request_context(metadata) -> dict:
    return {
        "analysis_job_id": metadata.analysis_job_id,
        "attempt_id": metadata.attempt_id,
        "ai_execution_id": None,
    }


def build_file_metadata(saved: dict) -> dict:
    file_type, media_type = FILE_TYPE_MAP[saved["extension"]]

    return {
        "original_filename": saved["original_filename"],
        "declared_media_type": (
            saved["content_type"] or "application/octet-stream"
        ),
        "detected_file_type": file_type,
        "detected_media_type": media_type,
        "sha256": saved["sha256"],
    }
from starlette.concurrency import run_in_threadpool

from api.schemas import AnalysisMetadata
from ai.analysis_execution import execute_document_analysis
from extraction import ExtractionInputConfig


async def analyze_uploaded_file(
    file: UploadFile,
    metadata: AnalysisMetadata,
    system_instruction: str,
    input_config: ExtractionInputConfig,
) -> dict:

    with TemporaryDirectory(prefix="zette_ai_") as temp_dir:
        saved = await save_uploaded_file(file, temp_dir)

        request_context = build_request_context(metadata)
        file_metadata = build_file_metadata(saved)

        result = await run_in_threadpool(
            execute_document_analysis,
            file_path=saved["file_path"],
            document_id=metadata.analysis_job_id,
            request_context=request_context,
            file_metadata=file_metadata,
            system_instruction=system_instruction,
            input_config=input_config,
            deadline_at=metadata.deadline_at,
            hybrid=True,
            current_contract_enabled=False,
            deployed_contract_enabled=True,
        )

        return result