from copy import deepcopy

from ai.extraction_normalizer import (
    _complete_deadlines_from_actions,
    _complete_documents_from_actions,
    _linked_deadline_ids,
    _propagate_conflicts_to_actions,
)
from ai.extraction_validator import _conflict_dependency_errors


ISO_1 = "2027-05-10T17:00:00+09:00"
ISO_2 = "2027-05-11T17:00:00+09:00"


def _exact(iso=ISO_1):
    return {
        "date_type": "exact_datetime",
        "start_iso": iso,
        "end_iso": iso,
        "timezone": "Asia/Seoul",
        "precision": "minute",
        "conflict_values": [],
        "relative_to_event": None,
        "offset_value": None,
        "offset_unit": None,
        "boundary": None,
    }


def _conflict():
    value = _exact()
    value.update(
        date_type="conflict",
        start_iso=None,
        end_iso=None,
        conflict_values=[ISO_1, ISO_2],
    )
    return value


def _paragraph(input_index, original_index, text):
    return {
        "input_index": input_index,
        "text": text,
        "source_location": {"paragraph_index": original_index},
    }


def _action(original_index, quote, *, action="신청서 제출", due_date=None):
    return {
        "item_id": "ACT-001",
        "item_status": "present",
        "source_value": quote,
        "evidence_quote": quote,
        "source_location": {"paragraph_index": original_index},
        "normalized_value": {
            "action": action,
            "due_date": deepcopy(due_date),
            "dependency_item_ids": [],
        },
        "review_required": False,
        "review_reasons": [],
        "review_note": None,
    }


def _deadline(item_id, original_index, quote, value=None):
    return {
        "item_id": item_id,
        "item_status": "present",
        "source_value": quote,
        "evidence_quote": quote,
        "source_location": {"paragraph_index": original_index},
        "normalized_value": deepcopy(value if value is not None else _exact()),
        "review_required": False,
        "review_reasons": [],
        "review_note": None,
    }


def _output(action, deadlines=None):
    return {
        "fields": {
            "required_actions": [action],
            "required_documents": [],
            "final_deadlines": list(deadlines or []),
        }
    }


def test_original_paragraph_number_is_not_used_as_input_array_index():
    text = "신청자는 신청서를 제출해야 합니다."
    paragraphs = [_paragraph(0, 20, text)]
    output = _output(_action(20, text))

    _complete_documents_from_actions(output, paragraphs)

    document = output["fields"]["required_documents"][0]
    assert document["normalized_value"]["requiredness"] == "required"


def test_referenced_deadline_uses_input_index_when_original_numbers_differ():
    action_text = "신청서를 제출해야 하며 기한은 아래 일정에 따릅니다."
    deadline_text = "신청서 제출 마감은 2027년 5월 10일 17:00입니다."
    paragraphs = [
        _paragraph(0, 10, action_text),
        _paragraph(1, 30, deadline_text),
    ]
    action = _action(10, action_text, due_date=_exact())
    deadline = _deadline("DL-001", 30, deadline_text)

    assert _linked_deadline_ids(action, [deadline], paragraphs) == ["DL-001"]

    output = _output(action, [deadline])
    _complete_deadlines_from_actions(output, paragraphs)
    assert [item["item_id"] for item in output["fields"]["final_deadlines"]] == [
        "DL-001"
    ]


def test_duplicate_text_does_not_override_wrong_or_missing_location():
    text = "신청자는 신청서를 제출해야 합니다."
    paragraphs = [
        _paragraph(0, 10, text),
        _paragraph(1, 20, text),
    ]

    for original_index in (None, 999):
        output = _output(_action(original_index, text))
        _complete_documents_from_actions(output, paragraphs)
        assert output["fields"]["required_documents"] == []


def test_same_conflict_dates_do_not_link_different_obligations():
    application = "신청서 제출 마감은 2027년 5월 10일 또는 5월 11일입니다."
    supplement = "보완서류 제출 마감은 2027년 5월 10일 또는 5월 11일입니다."
    paragraphs = [
        _paragraph(0, 10, application),
        _paragraph(1, 20, supplement),
    ]
    action = _action(10, application, due_date=_conflict())
    action["normalized_value"]["dependency_item_ids"] = ["DL-001"]
    deadlines = [
        _deadline("DL-001", 10, application, _conflict()),
        _deadline("DL-002", 20, supplement, _conflict()),
    ]
    output = _output(action, deadlines)

    _propagate_conflicts_to_actions(output, paragraphs)

    assert action["normalized_value"]["dependency_item_ids"] == ["DL-001"]

    action["normalized_value"]["dependency_item_ids"].append("DL-002")
    assert _conflict_dependency_errors(output, paragraphs)

    combined = f"{application} {supplement}"
    combined_paragraphs = [_paragraph(0, 10, combined)]
    combined_action = _action(10, combined, due_date=_conflict())
    supplement_deadline = _deadline("DL-002", 10, supplement, _conflict())
    assert _linked_deadline_ids(
        combined_action,
        [supplement_deadline],
        combined_paragraphs,
    ) == []

    particle_text = (
        "신청서를 2027년 5월 10일 또는 5월 11일까지 제출하며, "
        "보완서류를 2027년 5월 10일 또는 5월 11일까지 제출합니다."
    )
    particle_paragraphs = [_paragraph(0, 10, particle_text)]
    particle_action = _action(10, particle_text, due_date=_conflict())
    whole_paragraph_deadline = _deadline(
        "DL-002",
        10,
        particle_text,
        _conflict(),
    )
    assert _linked_deadline_ids(
        particle_action,
        [whole_paragraph_deadline],
        particle_paragraphs,
    ) == []


def test_same_obligation_real_conflicts_remain_linked():
    first = "신청서 제출 마감은 2027년 5월 10일입니다."
    second = "신청서 제출 마감은 2027년 5월 11일입니다."
    paragraphs = [
        _paragraph(0, 10, first),
        _paragraph(1, 20, second),
    ]
    action = _action(10, first, due_date=_conflict())
    action["normalized_value"]["dependency_item_ids"] = ["DL-001"]
    deadlines = [
        _deadline("DL-001", 10, first, _conflict()),
        _deadline("DL-002", 20, second, _conflict()),
    ]
    output = _output(action, deadlines)

    _propagate_conflicts_to_actions(output, paragraphs)

    assert action["normalized_value"]["dependency_item_ids"] == ["DL-001", "DL-002"]
    assert action["normalized_value"]["due_date"]["date_type"] == "conflict"
    assert _conflict_dependency_errors(output, paragraphs) == []


def test_ambiguous_obligation_or_source_does_not_expand_conflict_links():
    text = "제출 마감은 2027년 5월 10일 또는 5월 11일입니다."
    paragraphs = [
        _paragraph(0, 10, text),
        _paragraph(1, 20, text),
    ]
    action = _action(10, text, action="서류 제출", due_date=_conflict())
    action["normalized_value"]["dependency_item_ids"] = ["DL-001"]
    deadlines = [
        _deadline("DL-001", 10, text, _conflict()),
        _deadline("DL-002", 999, text, _conflict()),
    ]
    output = _output(action, deadlines)

    _propagate_conflicts_to_actions(output, paragraphs)

    assert action["normalized_value"]["dependency_item_ids"] == ["DL-001"]

    action["normalized_value"]["dependency_item_ids"].append("DL-002")
    assert _conflict_dependency_errors(output, paragraphs)
