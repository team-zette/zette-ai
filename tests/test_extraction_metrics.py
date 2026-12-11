"""실제 결과를 사용하지 않는 매칭·분모·날짜·근거 경계 검증."""

from copy import deepcopy
import json
from pathlib import Path

import pytest

from ai.evaluate_extraction import FIELD_NAMES
from evaluation.extraction_metrics import EvaluationInputError, evaluate_extractions


FIXTURE = Path(__file__).resolve().parents[1] / "evaluation/examples/synthetic_example.json"


def sample():
    label = json.loads(FIXTURE.read_text())
    scopes = {i["item_id"]: f"scope:{i['item_id']}" for items in label["fields"].values() for i in items}
    case = {
        "document_id": label["document"]["document_id"], "source_sha256": "a" * 64,
        "evaluation_origin": "synthetic", "split": "development", "review_status": "confirmed",
        "label": label, "scopes": scopes,
    }
    outcome = {
        "document_id": case["document_id"], "source_sha256": case["source_sha256"],
        "evaluation_origin": "synthetic", "status": "success", "scopes": deepcopy(scopes),
        "attempts": [{"schema_version": label["schema_version"], "fields": deepcopy(label["fields"])}],
    }
    return case, outcome


def score(case, outcome=None, **kwargs):
    return evaluate_extractions(cases=[case], outcomes=[] if outcome is None else [outcome], evaluation_origin="synthetic", **kwargs)


def items(outcome, field):
    return outcome["attempts"][-1]["fields"][field]


def test_perfect_and_reordered_input_is_deterministic_and_does_not_mutate():
    case, outcome = sample()
    original = deepcopy((case, outcome))
    result = score(case, outcome)
    assert result["micro"]["tp"] == 10
    assert result["micro"]["f1"]["value"] == 1
    assert result["macro_f1"]["value"] == 1
    assert result["complete_documents"]["numerator"] == 1
    assert result["evidence_precision"]["value"] == 1
    assert result["evidence_recall"]["value"] == 1
    assert result["unsupported_value_rate"]["value"] == 0
    assert result["performance_evaluation"] is False
    assert (case, outcome) == original
    for field in FIELD_NAMES:
        items(outcome, field).reverse()
    assert score(case, outcome) == result
    assert "evidence_quote" not in json.dumps(result)


def test_duplicate_prediction_is_fp_and_cannot_recover_same_evidence_twice():
    case, outcome = sample()
    duplicate = deepcopy(items(outcome, "eligibility_conditions")[0])
    duplicate["item_id"] = "EL-002"
    items(outcome, "eligibility_conditions").append(duplicate)
    outcome["scopes"]["EL-002"] = case["scopes"]["EL-001"]
    report = score(case, outcome)
    assert report["micro"]["tp"] == 10
    assert report["micro"]["fp"] == 1
    assert report["evidence_recall"]["numerator"] == 10
    assert report["complete_documents"]["numerator"] == 0
    # 중복은 FP이지만 환각이라고 자동 단정하지 않는다.
    assert report["unsupported_value_rate"]["status"] == "pending_adjudication"


def test_qualifier_change_is_fp_and_fn_and_review_uses_scope_pair():
    case, outcome = sample()
    target = items(outcome, "eligibility_conditions")[0]
    target["normalized_value"]["condition"] = "원문에 없는 조건"
    target.update(review_required=True, review_reasons=["other"], review_note="합성 검토")
    report = score(case, outcome)
    assert report["fields"]["eligibility_conditions"]["tp"] == 0
    assert report["fields"]["eligibility_conditions"]["fp"] == 1
    assert report["fields"]["eligibility_conditions"]["fn"] == 1
    assert report["review_required"]["fp"] == 1
    assert report["unsupported_value_rate"]["unknown"] == 1
    outcome["assessments"] = {"EL-001": {"review_status": "confirmed", "value_supported": False, "evidence_supported": False}}
    report = score(case, outcome)
    assert report["unsupported_value_rate"]["numerator"] == 1
    assert report["unsupported_value_rate"]["value"] == .1


def test_other_comparator_preserves_strict_relation_and_unit():
    case, outcome = sample()
    truth = case["label"]["fields"]["eligibility_conditions"][0]
    truth["normalized_value"].update(
        attribute="합성 점수 제한", comparator="other", value="37 미만", unit="점",
    )
    items(outcome, "eligibility_conditions")[0] = deepcopy(truth)
    exact = score(case, outcome)
    assert exact["fields"]["eligibility_conditions"]["tp"] == 1
    assert exact["schema_final"]["value"] == 1

    # 엄격 미만을 이하로 바꿔도 같은 수치라는 이유로 매칭하지 않는다.
    prediction = items(outcome, "eligibility_conditions")[0]["normalized_value"]
    prediction.update(comparator="at_most", value="37")
    changed = score(case, outcome)["fields"]["eligibility_conditions"]
    assert (changed["tp"], changed["fp"], changed["fn"]) == (0, 1, 1)

    # 평가기는 단위·관계 문자열을 보존하며 임의의 의미 변환을 하지 않는다.
    prediction.update(comparator="other", value="37점 미만", unit=None)
    changed = score(case, outcome)["fields"]["eligibility_conditions"]
    assert (changed["tp"], changed["fp"], changed["fn"]) == (0, 1, 1)


def test_different_valid_quote_needs_original_adjudication():
    case, outcome = sample()
    items(outcome, "eligibility_conditions")[0]["evidence_quote"] = "다른 합성 인용"
    report = score(case, outcome)
    assert report["micro"]["tp"] == 10
    assert report["evidence_precision"]["unknown"] == 1
    assert report["evidence_precision"]["value"] is None
    assert report["evidence_recall"]["numerator"] == 9
    assert report["complete_documents"]["numerator"] == 0
    outcome["assessments"] = {"EL-001": {"review_status": "confirmed", "evidence_supported": True}}
    assert score(case, outcome)["complete_documents"]["numerator"] == 1


@pytest.mark.parametrize("status", ["failure", "timeout", "missing", "invalid_schema", "invalid_semantic"])
def test_failed_documents_stay_in_all_gold_and_document_denominators(status):
    case, outcome = sample()
    if status in {"failure", "timeout"}:
        outcome["status"] = status
        outcome["attempts"] = []
    elif status == "invalid_schema":
        outcome["attempts"] = [None]
    elif status == "invalid_semantic":
        items(outcome, "eligibility_conditions")[0]["item_id"] = "EL-002"
        items(outcome, "required_actions")[0]["normalized_value"]["dependency_item_ids"] = ["DOC-999"]
    result = score(case, None if status == "missing" else outcome)
    assert result["micro"]["fn"] == 10
    assert result["failure_rate"]["numerator"] == 1
    assert result["failure_rate"]["denominator"] == 1
    assert result["complete_documents"]["denominator"] == 1
    assert result["date_exact_match"]["final_deadlines"]["denominator"] == 2
    assert result["date_exact_match"]["final_deadlines"]["numerator"] == 0
    assert result["review_required"]["fn"] == 1
    assert result["evidence_recall"]["value"] == 0
    assert result["micro"]["precision"]["value"] is None


def test_first_response_and_final_response_schema_rates_are_separate():
    case, outcome = sample()
    outcome["attempts"].insert(0, None)
    report = score(case, outcome)
    assert report["schema_first"]["value"] == 0
    assert report["schema_final"]["value"] == 1
    assert report["failure_rate"]["value"] == 0
    assert report["documents"][0]["attempt_count"] == 2


def test_rule_unsupported_fields_remain_fn_and_supported_scope_is_separate():
    case, outcome = sample()
    for field in set(FIELD_NAMES) - {"periods", "final_deadlines"}:
        outcome["attempts"][-1]["fields"][field] = []
    outcome["scopes"] = {i["item_id"]: case["scopes"][i["item_id"]] for field in ("periods", "final_deadlines") for i in items(outcome, field)}
    result = score(case, outcome, supported_fields=["periods", "final_deadlines"])
    assert result["micro"]["tp"] == 3
    assert result["micro"]["fn"] == 7
    assert result["supported_scope"]["micro"]["f1"]["value"] == 1
    assert result["micro"]["recall"]["value"] == .3
    assert result["schema_final"]["value"] == 0
    assert result["failure_rate"]["value"] == 1


@pytest.mark.parametrize("status", ["not_found", "insufficient_evidence", "not_applicable"])
def test_absence_and_insufficient_evidence_are_independent_gold_items(status):
    case, outcome = sample()
    truth = case["label"]["fields"]["eligibility_conditions"][0]
    truth.update(item_status=status, normalized_value=None)
    if status == "insufficient_evidence":
        truth.update(review_required=True, review_reasons=["evidence_insufficient"], review_note="합성 부족 근거")
    else:
        truth.update(source_value=None, evidence_quote=None)
        truth["source_location"] = {k: None for k in truth["source_location"]}
        truth["source_location"].update(locator_type="document_scope", location_note="합성 문서 전체 검토")
    outcome["attempts"][-1]["fields"]["eligibility_conditions"] = [deepcopy(truth)]
    result = score(case, outcome)
    assert result["complete_documents"]["value"] == 1
    assert result["micro"]["tp"] == 10
    assert result["unsupported_value_rate"]["denominator"] == 9


DATE_TYPES = ["exact_date", "exact_datetime", "date_range", "open_ended", "ongoing", "first_come_first_served", "time_unspecified", "ambiguous", "conflict", "relative_deadline"]


def date_item(kind):
    case, _ = sample()
    item = deepcopy(case["label"]["fields"]["final_deadlines"][0])
    item.update(review_required=False, review_reasons=[], review_note=None)
    value = dict(date_type=kind, start_iso=None, end_iso=None, timezone=None, precision="date", conflict_values=[], notes=None)
    if kind in {"exact_date", "time_unspecified"}:
        value.update(start_iso="2026-11-20", end_iso="2026-11-20")
    elif kind == "exact_datetime":
        value.update(start_iso="2026-11-20T17:00:00+09:00", end_iso="2026-11-20T17:00:00+09:00", precision="minute", timezone="Asia/Seoul")
    elif kind == "date_range":
        value.update(start_iso="2026-11-01", end_iso="2026-11-20")
    elif kind == "open_ended":
        value.update(start_iso="2026-11", precision="month")
    elif kind == "conflict":
        value.update(conflict_values=["2026-11-20", "2026-11-21"], precision="unknown")
    elif kind == "ambiguous":
        value.update(precision="unknown")
    elif kind == "relative_deadline":
        value.update(relative_to_event="선정 통보", offset_value=5, offset_unit="business_day", boundary="within")
    if kind in {"time_unspecified", "conflict", "ambiguous"}:
        item.update(review_required=True, review_reasons=[{"time_unspecified": "date_incomplete", "conflict": "conflicting_source", "ambiguous": "ambiguous_source"}[kind]], review_note="합성 날짜 검토")
    item["normalized_value"] = value
    return item


@pytest.mark.parametrize("kind", DATE_TYPES)
def test_all_date_special_types_and_wrong_date_are_scored(kind):
    case, outcome = sample()
    truth = date_item(kind)
    case["label"]["fields"]["final_deadlines"][0] = truth
    outcome["attempts"][-1]["fields"]["final_deadlines"][0] = deepcopy(truth)
    assert score(case, outcome)["date_exact_match"]["final_deadlines"]["value"] == 1
    wrong = items(outcome, "final_deadlines")[0]
    wrong["source_value"] = "다른 불확실 표현" if kind == "ambiguous" else truth["source_value"]
    if kind == "relative_deadline":
        wrong["normalized_value"]["offset_unit"] = "day"
    elif kind != "ambiguous":
        # 동일 날짜라도 마감 대상이 다르면 일치로 인정하지 않는다.
        outcome["scopes"][wrong["item_id"]] = "different-deadline-purpose"
    assert score(case, outcome)["date_exact_match"]["final_deadlines"]["numerator"] == 1


def test_offset_equivalence_and_no_invented_time_for_unspecified_date():
    case, outcome = sample()
    truth = date_item("exact_datetime")
    case["label"]["fields"]["final_deadlines"][0] = truth
    converted = deepcopy(truth)
    converted["normalized_value"].update(start_iso="2026-11-20T08:00:00Z", end_iso="2026-11-20T08:00:00Z", timezone="UTC")
    outcome["attempts"][-1]["fields"]["final_deadlines"][0] = converted
    assert score(case, outcome)["micro"]["fn"] == 0
    case["label"]["fields"]["final_deadlines"][0] = date_item("time_unspecified")
    assert score(case, outcome)["fields"]["final_deadlines"]["fn"] == 1


def test_renumbering_groups_and_dependencies_does_not_change_values():
    case, outcome = sample()
    fields = outcome["attempts"][-1]["fields"]
    mapping = {i["item_id"]: i["item_id"].split("-")[0] + f"-{n + 100:03d}" for n, i in enumerate(i for values in fields.values() for i in values)}
    outcome["scopes"] = {mapping[k]: v for k, v in outcome["scopes"].items()}
    for field, values in fields.items():
        for item in values:
            item["item_id"] = mapping[item["item_id"]]
            normalized = item["normalized_value"]
            if field == "required_actions":
                normalized["dependency_item_ids"] = [mapping[k] for k in normalized["dependency_item_ids"]]
            if field == "required_documents":
                for k in ("alternative_group_id", "alternative_bundle_id", "alternative_clause_id"):
                    normalized[k] = "renamed:" + normalized[k]
    assert score(case, outcome)["complete_documents"]["value"] == 1
    fields["required_documents"][0]["normalized_value"]["alternative_set_operator"] = "all_of"
    # 그룹 내 불일치는 의미 검증 실패다.
    assert score(case, outcome)["failure_rate"]["value"] == 1


@pytest.mark.parametrize("change, reason", [("locked", "locked_split"), ("unconfirmed", "unconfirmed_split"), ("review", "unconfirmed_human_review")])
def test_unreviewed_and_locked_labels_are_excluded_with_reasons(change, reason):
    case, outcome = sample()
    if change == "review":
        case["review_status"] = "unconfirmed"
    else:
        case["split"] = change
    report = score(case, outcome)
    assert report["evaluated_documents"] == 0
    assert report["excluded_documents"][0]["reason"] == reason
    assert report["micro"]["f1"]["value"] is None
    assert report["macro_f1"]["included_fields"] == 0


def test_explicit_item_exclusion_preserves_reason_and_denominators():
    case, outcome = sample()
    case["excluded_items"] = {"EL-001": "합성 불일치 미합의"}
    result = score(case, outcome)
    assert result["micro"]["tp"] == 9
    assert result["documents"][0]["excluded_predictions"] == ["EL-001"]
    assert result["documents"][0]["excluded_items"] == case["excluded_items"]
    assert result["fields"]["eligibility_conditions"]["f1"]["status"] == "not_applicable"
    assert result["macro_f1"]["included_fields"] == 5


@pytest.mark.parametrize("invalid", ["duplicate_cases", "duplicate_outcomes", "unknown_document", "hash", "origin", "bad_label", "scope", "assessment"])
def test_invalid_inputs_fail_without_printing_source_values(invalid):
    case, outcome = sample()
    cases, outcomes = [case], [outcome]
    if invalid == "duplicate_cases":
        cases *= 2
    elif invalid == "duplicate_outcomes":
        outcomes *= 2
    elif invalid == "unknown_document":
        outcome["document_id"] = "unknown"
    elif invalid == "hash":
        outcome["source_sha256"] = "b" * 64
    elif invalid == "origin":
        outcome["evaluation_origin"] = "actual"
    elif invalid == "bad_label":
        case["label"]["fields"]["periods"] = []
    elif invalid == "scope":
        case["scopes"]["DL-002"] = case["scopes"]["DL-001"]
    elif invalid == "assessment":
        outcome["assessments"] = {"EL-001": {"evidence_supported": True}}
    with pytest.raises(EvaluationInputError):
        evaluate_extractions(cases=cases, outcomes=outcomes, evaluation_origin="synthetic")


def test_multiple_documents_micro_macro_and_failure_denominators():
    first, output = sample()
    second = deepcopy(first)
    second["document_id"] = "synthetic-missing"
    second["label"]["document"]["document_id"] = second["document_id"]
    report = evaluate_extractions(cases=[second, first], outcomes=[output], evaluation_origin="synthetic")
    assert report["micro"]["tp"] == 10
    assert report["micro"]["fn"] == 10
    assert report["micro"]["f1"]["value"] == pytest.approx(2 / 3)
    assert report["macro_f1"]["value"] == pytest.approx(2 / 3)
    assert report["failure_rate"]["value"] == .5
    assert report["complete_documents"]["value"] == .5


def test_current_unverified_output_is_not_an_absence_match_or_confirmed_gold():
    case, outcome = sample()
    outcome["attempts"][-1]["schema_version"] = "1.1.0"
    item = items(outcome, "eligibility_conditions")[0]
    item.update(item_status="unverified", source_value=None, normalized_value=None, evidence_quote=None,
                review_required=True, review_reasons=["incomplete_coverage"], review_note="합성 미확인")
    item["source_location"] = {k: None for k in item["source_location"]}
    item["source_location"].update(locator_type="document_scope", location_note="합성 미확인")
    report = score(case, outcome)
    assert report["schema_final"]["value"] == 1
    assert report["fields"]["eligibility_conditions"]["fp"] == 1
    assert report["fields"]["eligibility_conditions"]["fn"] == 1
    case["label"]["schema_version"] = "1.1.0"
    case["label"]["fields"]["eligibility_conditions"][0] = deepcopy(item)
    with pytest.raises(EvaluationInputError, match="unverified"):
        score(case, outcome)


def test_nfc_whitespace_array_order_and_null_notes_are_representation_only():
    case, outcome = sample()
    target = items(outcome, "eligibility_conditions")[0]
    target["normalized_value"]["condition"] = " 신청일   기준 가상시 거주 청년 \n"
    items(outcome, "required_actions")[0]["normalized_value"]["dependency_item_ids"].reverse()
    items(outcome, "periods")[0]["normalized_value"]["notes"] = "추가 설명"
    assert score(case, outcome)["complete_documents"]["value"] == 1


def test_cli_synthetic_roundtrip_and_existing_output_protection(tmp_path, capsys):
    from ai.evaluate_extraction import _run_metrics_cli

    case, outcome = sample()
    source, output = tmp_path / "input.json", tmp_path / "result.json"
    source.write_text(json.dumps({"evaluation_origin": "synthetic", "cases": [case], "outcomes": [outcome]}))
    assert _run_metrics_cli([str(source), "--output", str(output)]) == 0
    report = json.loads(output.read_text())
    assert report["micro"]["f1"]["value"] == 1
    assert _run_metrics_cli([str(source), "--output", str(output)]) == 1
    assert json.loads(output.read_text()) == report
    assert "evidence_quote" not in capsys.readouterr().out


def test_cli_actual_private_path_and_symlink_boundary(tmp_path, monkeypatch, capsys):
    import ai.evaluate_extraction as cli

    monkeypatch.setattr(cli, "ROOT", tmp_path)
    case, outcome = sample()
    case["evaluation_origin"] = outcome["evaluation_origin"] = "actual"
    case["label"]["document"]["sha256"] = case["source_sha256"]
    source = tmp_path / "input.json"
    source.write_text(json.dumps({"evaluation_origin": "actual", "cases": [case], "outcomes": [outcome]}))
    public_output = tmp_path / "public.json"
    assert cli._run_metrics_cli([str(source)]) == 1
    assert cli._run_metrics_cli([str(source), "--output", str(public_output)]) == 1
    assert not public_output.exists()
    private_root = tmp_path / "evaluation/validation_reports"
    private_root.mkdir(parents=True)
    output = private_root / "result.json"
    assert cli._run_metrics_cli([str(source), "--output", str(output)]) == 0
    report = json.loads(output.read_text())
    assert report["performance_evaluation"] is True
    assert "documents" not in capsys.readouterr().out
    link = private_root / "link"
    link.symlink_to(tmp_path, target_is_directory=True)
    assert cli._run_metrics_cli([str(source), "--output", str(link / "leak.json")]) == 1
    assert not (tmp_path / "leak.json").exists()


def test_all_items_excluded_do_not_create_a_complete_document():
    case, outcome = sample()
    case["excluded_items"] = {key: "합성 제외" for key in case["scopes"]}
    report = score(case, outcome)
    assert report["complete_documents"]["denominator"] == 0
    assert report["complete_documents"]["value"] is None
    assert report["micro"]["f1"]["value"] is None


def test_duplicate_group_member_is_only_one_fp():
    case, outcome = sample()
    duplicate = deepcopy(items(outcome, "required_documents")[0])
    duplicate["item_id"] = "DOC-004"
    items(outcome, "required_documents").append(duplicate)
    outcome["scopes"]["DOC-004"] = outcome["scopes"]["DOC-001"]
    report = score(case, outcome)
    field = report["fields"]["required_documents"]
    assert (field["tp"], field["fp"], field["fn"]) == (3, 1, 0)
    assert report["fields"]["required_actions"]["fn"] == 0


@pytest.mark.parametrize("remove_prediction", [True, False])
def test_excluded_group_member_and_references_do_not_affect_included_items(remove_prediction):
    case, outcome = sample()
    case["excluded_items"] = {"DOC-003": "합성 미합의 서류"}
    if remove_prediction:
        items(outcome, "required_documents").pop()
        del outcome["scopes"]["DOC-003"]
        items(outcome, "required_actions")[0]["normalized_value"]["dependency_item_ids"].remove("DOC-003")
    report = score(case, outcome)
    assert report["micro"]["tp"] == 9
    assert report["micro"]["fp"] == report["micro"]["fn"] == 0
    assert report["complete_documents"]["value"] == 1


def test_nested_ambiguous_action_date_preserves_original_expression():
    case, outcome = sample()
    target = case["label"]["fields"]["required_actions"][0]
    target["normalized_value"]["due_date"] = date_item("ambiguous")["normalized_value"]
    target.update(review_required=True, review_reasons=["ambiguous_source"], review_note="합성 모호한 기한")
    outcome["attempts"][-1]["fields"]["required_actions"][0] = deepcopy(target)
    assert score(case, outcome)["micro"]["fn"] == 0
    items(outcome, "required_actions")[0]["source_value"] = "다른 행동 기한 표현"
    assert score(case, outcome)["fields"]["required_actions"]["fn"] == 1


def test_dependency_field_and_scope_cannot_be_swapped():
    case, outcome = sample()
    for scopes in (case["scopes"], outcome["scopes"]):
        scopes["DOC-001"] = "eligibility_conditions"
        scopes["EL-001"] = "required_documents"
    references = items(outcome, "required_actions")[0]["normalized_value"]["dependency_item_ids"]
    references[references.index("DOC-001")] = "EL-001"
    report = score(case, outcome)
    assert report["fields"]["required_actions"]["fn"] == 1
    assert report["complete_documents"]["value"] == 0


def test_actual_label_requires_full_document_metadata():
    case, outcome = sample()
    case["evaluation_origin"] = outcome["evaluation_origin"] = "actual"
    case["label"]["document"] = {"sha256": case["source_sha256"]}
    with pytest.raises(EvaluationInputError, match="메타데이터"):
        evaluate_extractions(cases=[case], outcomes=[outcome], evaluation_origin="actual")
