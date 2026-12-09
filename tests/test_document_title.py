
from ai.document_title import extract_document_title


def make_element(
    text,
    kind="paragraph",
    heading=None,
    page=1,
    parent=None,
):
    return {
        "text": text,
        "kind": kind,
        "heading_level": heading,
        "parent_id": parent,
        "source_spans": [
            {"position": {"page": page}}
        ],
    }


def test_pdf_title():
    document = {
        "file_type": "pdf",
        "elements": [
            make_element("2027학년도 장학금 신청 안내"),
            make_element("신청 자격"),
        ],
    }

    assert extract_document_title(document) == (
        "2027학년도 장학금 신청 안내"
    )


def test_docx_heading():
    document = {
        "file_type": "docx",
        "elements": [
            make_element(
                "2027년 인턴 모집 공고",
                kind="heading",
                heading=1,
            ),
        ],
    }

    assert extract_document_title(document) == (
        "2027년 인턴 모집 공고"
    )


def test_image_title():
    document = {
        "file_type": "image",
        "elements": [
            make_element("교환학생 모집 안내"),
        ],
    }

    assert extract_document_title(document) == (
        "교환학생 모집 안내"
    )


def test_hwp_title():
    document = {
        "file_type": "hwp",
        "elements": [
            make_element("청년 지원사업 신청 공고"),
        ],
    }

    assert extract_document_title(document) == (
        "청년 지원사업 신청 공고"
    )


def test_english_title():
    document = {
        "file_type": "pdf",
        "elements": [
            make_element("Scholarship Notice"),
        ],
    }

    assert extract_document_title(document) == (
        "Scholarship Notice"
    )


def test_missing_title():
    document = {
        "file_type": "pdf",
        "elements": [
            make_element("신청 자격"),
            make_element("제출 서류"),
        ],
    }

    assert extract_document_title(document) is None


def test_second_page_excluded():
    document = {
        "file_type": "pdf",
        "elements": [
            make_element("모집 공고", page=2),
        ],
    }

    assert extract_document_title(document) is None


def test_table_content_excluded():
    document = {
        "file_type": "docx",
        "elements": [
            make_element(
                "장학금 모집 공고",
                parent="table_1",
            ),
        ],
    }

    assert extract_document_title(document) is None


def test_long_title_excluded():
    document = {
        "file_type": "pdf",
        "elements": [
            make_element("모집 공고" + "가" * 256),
        ],
    }

    assert extract_document_title(document) is None


def test_empty_document():
    assert extract_document_title(
        {"file_type": "pdf", "elements": []}
    ) is None

def test_notice_number_is_not_document_title():
    document = {
        "file_type": "hwp",
        "elements": [
            make_element(
                "서울미래인재재단 공고 제2026-23호"
            ),
            make_element(
                "2026년 하반기 서울인재대학장학금 장학생 선발 공고"
            ),
        ],
    }

    assert extract_document_title(document) == (
        "2026년 하반기 서울인재대학장학금 장학생 선발 공고"
    )


def test_notice_number_only_returns_none():
    document = {
        "file_type": "hwp",
        "elements": [
            make_element("서울미래인재재단 공고 제2026-23호")
        ],
    }

    assert extract_document_title(document) is None