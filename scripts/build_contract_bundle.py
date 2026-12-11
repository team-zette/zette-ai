
import json
from pathlib import Path

from jsonschema import Draft202012Validator


ROOT = Path(__file__).resolve().parents[1]

SUCCESS_SCHEMA_PATH = (
    ROOT
    / "docs/schemas/legacy/analysis_success-0.1.1.schema.json"
)

ANSWER_KEY_SCHEMA_PATH = (
    ROOT
    / "evaluation/schemas/answer_key.schema.json"
)

OUTPUT_PATH = (
    ROOT
    / "docs/schemas/legacy/analysis_success-0.1.1.bundle.schema.json"
)

NAMESPACE = "answer_key_v1"


def load_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def rewrite_answer_refs(value):
    if isinstance(value, dict):
        result = {}

        for key, child in value.items():
            if key == "$ref":
                if not child.startswith("#/$defs/"):
                    raise ValueError(
                        f"지원하지 않는 참조: {child}"
                    )

                result[key] = (
                    f"#/$defs/{NAMESPACE}"
                    + child[1:]
                )
            else:
                result[key] = rewrite_answer_refs(child)

        return result

    if isinstance(value, list):
        return [
            rewrite_answer_refs(item)
            for item in value
        ]

    return value


def check_internal_refs(value, root):
    if isinstance(value, dict):
        if "$ref" in value:
            ref = value["$ref"]

            if not ref.startswith("#/"):
                raise ValueError(
                    f"외부 참조가 남아 있습니다: {ref}"
                )

            target = root

            for part in ref[2:].split("/"):
                part = part.replace("~1", "/").replace("~0", "~")
                target = target[part]

        for child in value.values():
            check_internal_refs(child, root)

    elif isinstance(value, list):
        for child in value:
            check_internal_refs(child, root)


def build_bundle():
    success_schema = load_json(SUCCESS_SCHEMA_PATH)
    answer_schema = load_json(ANSWER_KEY_SCHEMA_PATH)

    expected_ref = (
        answer_schema["$id"]
        + "#/properties/fields"
    )

    fields_schema = (
        success_schema["properties"]
        ["analysis_result"]["properties"]["fields"]
    )

    if fields_schema != {"$ref": expected_ref}:
        raise ValueError(
            "기존 성공 스키마의 참조 구조가 변경되었습니다."
        )

    if NAMESPACE in success_schema["$defs"]:
        raise ValueError("스키마 정의 이름이 충돌합니다.")

    success_schema["$defs"][NAMESPACE] = {
        "$defs": rewrite_answer_refs(
            answer_schema["$defs"]
        ),
        "properties": {
            "fields": rewrite_answer_refs(
                answer_schema["properties"]["fields"]
            )
        },
    }

    success_schema["properties"]["analysis_result"][
        "properties"
    ]["fields"] = {
        "$ref": (
            f"#/$defs/{NAMESPACE}/properties/fields"
        )
    }

    version = success_schema["properties"][
    "contract_schema_version"
    ]["const"]

    success_schema["$id"] = (
        "https://example.local/schemas/"
        f"analysis-success-{version}.bundle.json"
    )

    Draft202012Validator.check_schema(success_schema)

    check_internal_refs(
        success_schema,
        success_schema,
    )

    OUTPUT_PATH.write_text(
        json.dumps(
            success_schema,
            ensure_ascii=False,
            indent=2,
        ) + "\n",
        encoding="utf-8",
    )

    print("PASS: 통합 JSON Schema 생성 완료")
    print("PASS: JSON Schema 문법 검증 완료")
    print("PASS: 모든 $ref 내부 참조 확인 완료")
    print(f"Output: {OUTPUT_PATH}")


if __name__ == "__main__":
    build_bundle()