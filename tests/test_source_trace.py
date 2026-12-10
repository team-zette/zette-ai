from ai.schedule_context import resolve_item_paragraph_index


def make_data():
    location = {
        "locator_type": "pdf_text",
        "page": 1,
        "paragraph_index": None,
    }

    paragraphs = [
        {
            "input_index": 0,
            "text": "신청 자격: 대학 재학생",
            "source_location": location.copy(),
        },
        {
            "input_index": 1,
            "text": "신청 자격: 대학 재학생",
            "source_location": location.copy(),
        },
    ]

    item = {
        "item_id": "EL-001",
        "source_location": location.copy(),
        "evidence_quote": "대학 재학생",
    }

    return item, paragraphs


def test_ambiguous_without_trace():
    item, paragraphs = make_data()

    assert resolve_item_paragraph_index(
        item, paragraphs
    ) is None


def test_valid_source_trace():
    item, paragraphs = make_data()

    assert resolve_item_paragraph_index(
        item, paragraphs, {"EL-001": 1}
    ) == 1


def test_invalid_trace_index():
    item, paragraphs = make_data()

    assert resolve_item_paragraph_index(
        item, paragraphs, {"EL-001": 99}
    ) is None


def test_trace_quote_mismatch():
    item, paragraphs = make_data()
    paragraphs[1]["text"] = "신청 자격: 대학원생"

    assert resolve_item_paragraph_index(
        item, paragraphs, {"EL-001": 1}
    ) is None


def test_trace_location_mismatch():
    item, paragraphs = make_data()
    paragraphs[1]["source_location"]["page"] = 2

    assert resolve_item_paragraph_index(
        item, paragraphs, {"EL-001": 1}
    ) is None


def test_invalid_trace_type():
    item, paragraphs = make_data()

    assert resolve_item_paragraph_index(
        item, paragraphs, {"EL-001": True}
    ) is None