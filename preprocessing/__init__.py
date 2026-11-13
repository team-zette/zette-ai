"""파서 출력의 구조 변환·정제·원문 근거 복원."""

from preprocessing.document_structure import build_common_document
from preprocessing.document_chunking import chunk_document, recover_chunk
from preprocessing.input_selection import select_model_input
from preprocessing.text_cleaning import (
    clean_document, recover_source, repair_mapping, validate_mapping,
)


def preprocess_document(parsed: dict, *, document_id: str,
                        prose_contexts: dict[str, str] | None = None) -> dict:
    """파서 응답을 공통 원문과 정제 뷰로 연결하고 기존 실패는 전달한다."""
    return clean_document(build_common_document(parsed), document_id=document_id,
                          prose_contexts=prose_contexts)


__all__ = ["build_common_document", "clean_document", "preprocess_document",
           "recover_source", "repair_mapping", "validate_mapping", "select_model_input",
           "chunk_document", "recover_chunk"]
