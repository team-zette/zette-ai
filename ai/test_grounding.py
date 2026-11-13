import json
from pathlib import Path

from ai.gemini_extractor import validate_extraction_result
from ai.extraction_validator import validate_grounding

ROOT = Path(__file__).resolve().parents[1]

path = ROOT / "evaluation/examples/extraction_prompt_examples.json"
data = json.loads(path.read_text(encoding="utf-8"))

for example in data["examples"]:
    result = example["expected_response"]
    document_input = example["input"]

    validate_extraction_result(result)
    validate_grounding(result, document_input)

    print(f"PASS: {example['example_id']}")

print("모든 합성 예시 검증 완료!")

from copy import deepcopy

# 첫 번째 정상 예시를 복사
example = data["examples"][0]

# 1. 존재하지 않는 인용문 테스트
bad_quote = deepcopy(example["expected_response"])

bad_quote["fields"]["eligibility_conditions"][0][
    "evidence_quote"
] = "원문에 존재하지 않는 가짜 문장입니다."

try:
    validate_grounding(bad_quote, example["input"])
except ValueError:
    print("PASS: 원문에 없는 인용 거부")
else:
    raise AssertionError("FAIL: 잘못된 인용이 통과했습니다.")


# 2. 잘못된 문단 위치 테스트
bad_location = deepcopy(example["expected_response"])

bad_location["fields"]["eligibility_conditions"][0][
    "source_location"
]["paragraph_index"] = 9999

try:
    validate_grounding(bad_location, example["input"])
except ValueError:
    print("PASS: 잘못된 문단 위치 거부")
else:
    raise AssertionError("FAIL: 잘못된 위치가 통과했습니다.")