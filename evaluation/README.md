# Evaluation

Zette AI의 문서 정보 추출 결과를 검증하기 위한 평가 데이터셋과 도구를 관리합니다.

## 데이터셋 현황

| 구분 | 학교 | 청년 | 기업 | 합계 |
|---|---:|---:|---:|---:|
| PDF | 1 | 1 | 1 | 3 |
| DOCX | 1 | 1 | 1 | 3 |
| HWP | 1 | 1 | 1 | 3 |
| 이미지 | 1 | 1 | 1 | 3 |
| 합계 | 4 | 4 | 4 | 12 |

- 정답 라벨: 총 309개 항목
- JSON Schema: v1.0.0
- 핵심 필드: 신청 자격, 기간, 최종 마감일, 제출서류, 신청 방법, 필수 행동

## 디렉터리 구조

| 디렉터리 | 용도 |
|---|---|
| `documents/` | 공개 등록표와 비공개 `originals/` 원본 관리 |
| `schemas/` | 정답표 JSON Schema와 작성 지침 |
| `labels/` | 공개 항목 통계와 비공개 `ground_truth/` 정답 라벨 관리 |
| `examples/` | 공개 가능한 합성 예시 |
| `validators/` | 정답표의 구조·의미·무결성 검사 |
| `scripts/` | 공개 안전성 검사를 통과한 범용 도구와 비공개 생성 코드 관리 |
| `evidence_text/` | 원문에서 추출한 근거 텍스트 |

## 데이터 관리 정책

공개 GitHub에는 평가 코드, 스키마, 문서 등록표, 통계 및 공개 가능한 합성 예시만 포함합니다.

외부 기관 원본 문서, 실제 정답 라벨, 원문 추출 텍스트는 Git에서 제외하고 접근 권한이 제한된 별도 저장 공간에 관리합니다.

`examples/synthetic_example.json`과 `examples/synthetic_notice.txt`는 가상의
기관·사업만으로 작성한 공개 검증용 데이터입니다. 실제 정답표 309개 항목을
대체하거나 실제 문서의 내용을 재현하지 않습니다. 기존
`edge_case_examples.json`도 스키마 특수 상태를 보여 주는 합성 데이터입니다.

`examples/extraction_prompt_examples.json`은 프롬프트 검토를 위한 합성 입력과
수작업 예상 응답 3건입니다. 전체 문단·원문 위치·수작업 날짜 후보를 함께 포함하며,
실제 Gemini 호출이나 규칙 추출기의 결과가 아닙니다. 사용 방법과 사례별 확인 사항은
[`프롬프트 문서`](../docs/extraction_prompt.md#합성-입력과-예상-응답)를 참고하세요.
공개 예시 검증 명령은 이 파일의 예상 응답 구조·의미 규칙·인용 위치·날짜 후보
대응도 검사합니다. 입력용 예시 형식은 운영 공통 문서 구조를 확정하지 않습니다.
`python docs/validators/validate_contract_examples.py`는 예상 응답을 기존 합성
메타데이터의 동기·비동기 성공 봉투 6건에 넣어 계약 연결을 검사합니다.
실제 파일이나 모델 호출을 실행하거나 측정한 결과가 아닙니다.

`examples/date_rule_examples.json`은 날짜 규칙 PoC용 공개 합성 표현 60건(기존 45건·추가 회귀 15건)과
수작업 예상 후보다. 기존 프롬프트의 수작업 날짜 후보와 구분하며 실제
평가 문서·Gemini 응답은 포함하지 않는다. 원문·실행 결과·미지원 범위는
[규칙 PoC 문서](../docs/extraction_prompt.md#날짜기간-규칙-추출-poc)에 기록한다.
아래 테스트로 추출값·원문 문자 범위·기존 날짜 스키마와 의미 규칙을 확인한다.
이 fixture는 기존 `validate_examples.py`의 검사 대상에 자동 포함되지 않는다.

```bash
.venv/bin/python -m unittest discover -s tests -p 'test_date_rules.py' -v
```

실제 정답 내용을 하드코딩한 `scripts/build_labels.py`와 실제 Y01 정답 예시는
로컬에 보존하되 Git 공개 대상에서 제외합니다. 파일별 판단과 조치는
[`PUBLIC_SAFETY_REVIEW.md`](PUBLIC_SAFETY_REVIEW.md)에 기록합니다.

실제 평가 데이터는 내부 공유본의 동일한 버전을 사용하며, 원본 SHA-256과 등록표·정답표의 참조 일치 여부를 검사합니다.

## 환경 설정

프로젝트 루트에서 의존성을 설치합니다.

```bash
pip install -r requirements.txt
```

기본 `requirements.txt`는 공개/비공개 검증기에 필요한 의존성만 설치합니다.
비공개 원문에서 근거 텍스트를 다시 추출할 때는 파일 형식에 따라
`pdfplumber`, `python-docx`, `Pillow`, `olefile`을 별도로 설치해야 합니다.

## 검증 실행

공개용 합성 예시 검증:

```bash
python evaluation/validators/validate_examples.py
```

실제 데이터셋 검증:

```bash
python evaluation/validators/validate_dataset.py
```

실제 데이터셋 검증은 비공개 원본 문서를 `documents/originals/`, 정답 라벨을
`labels/ground_truth/`에 배치한 후 실행해야 합니다. 파일이 없거나 12건보다
적으면 검증기는 성공으로 처리하지 않고 필요한 데이터가 누락되었다고 종료합니다.

## 평가 활용

정답 라벨은 AI 추출 결과를 평가하기 위한 기준 데이터입니다.

Gemini 단독, 규칙 기반 처리, 전체 파이프라인 등의 추출 결과와 비교할 수 있도록 관리합니다.

현재 완료된 범위는 초기 평가 데이터셋 구축과 검증이며, AI 추출 성능의 실측 평가 결과는 포함하지 않습니다.
