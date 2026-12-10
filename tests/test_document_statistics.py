
from ai.document_statistics import build_document_statistics


def test_pdf_statistics():
    parsed = {
        "status": "success",
        "file_type": "pdf",
        "pages": [
            {"ocr_attempted": False},
            {"ocr_attempted": True},
            {"ocr_attempted": True},
        ],
    }

    document_input = {
        "paragraphs": [{}, {}, {}, {}],
    }

    assert build_document_statistics(
        parsed, document_input
    ) == {
        "page_count": 3,
        "table_count": None,
        "paragraph_count": 4,
        "ocr_page_count": 2,
    }


def test_docx_statistics():
    parsed = {
        "status": "success",
        "file_type": "docx",
        "result": {
            "structure_nodes": [
                {"kind": "paragraph"},
                {"kind": "table"},
                {"kind": "cell"},
                {"kind": "table"},
                {"kind": "paragraph"},
            ],
        },
    }

    result = build_document_statistics(
        parsed, {"paragraphs": [{}, {}]}
    )

    assert result == {
        "page_count": None,
        "table_count": 2,
        "paragraph_count": 2,
        "ocr_page_count": 0,
    }


def test_docx_without_tables():
    parsed = {
        "status": "success",
        "file_type": "docx",
        "result": {
            "structure_nodes": [
                {"kind": "paragraph"},
            ],
        },
    }

    result = build_document_statistics(
        parsed, {"paragraphs": [{}]}
    )

    assert result["table_count"] == 0


def test_hwp_statistics():
    parsed = {
        "status": "success",
        "file_type": "hwp",
        "result": {},
    }

    assert build_document_statistics(
        parsed, {"paragraphs": [{}]}
    ) == {
        "page_count": None,
        "table_count": None,
        "paragraph_count": 1,
        "ocr_page_count": 0,
    }


def test_image_statistics():
    parsed = {
        "status": "success",
        "file_type": "image",
        "result": {},
    }

    assert build_document_statistics(
        parsed, {"paragraphs": [{}, {}]}
    ) == {
        "page_count": 1,
        "table_count": None,
        "paragraph_count": 2,
        "ocr_page_count": 1,
    }


def test_unknown_statistics_are_not_zero():
    parsed = {
        "status": "success",
        "file_type": "docx",
        "result": {},
    }

    result = build_document_statistics(parsed, {})

    assert result["page_count"] is None
    assert result["table_count"] is None
    assert result["paragraph_count"] is None


def test_missing_ocr_information():
    parsed = {
        "status": "success",
        "file_type": "pdf",
        "pages": [{}],
    }

    result = build_document_statistics(parsed, {})

    assert result["page_count"] == 1
    assert result["ocr_page_count"] is None


def test_failed_parsing():
    parsed = {"status": "failure"}

    assert build_document_statistics(
        parsed, {}
    ) == {
        "page_count": None,
        "table_count": None,
        "paragraph_count": None,
        "ocr_page_count": None,
    }