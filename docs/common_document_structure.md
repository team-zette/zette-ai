# 공통 문서 구조 정의

- 내부 구조 버전: `document_structure_version=0.1.0`
- 기준: 입출력 계약 `0.1.1`, 결과 스키마 `1.0.0`
- 상태: 공통 구조 변환, 정제·매핑·복원, 검수된 반복 구간 입력 제외, 분할·청크 원문 복원 구현. [실제 대표 문서 비교](../evaluation/README.md#전처리-전후-비교)를 검증했다.

## 1. 목적과 경계

PDF·DOCX·HWP·이미지에서 확보한 제목·문단·표·셀과 원문 위치를 같은 구조로
전달한다. 이 구조는 AI 내부의 파싱/OCR 이후 중간 산출물이다.
[`성공 결과 계약`](success_result_contract.md)의 여섯 추출 필드나 백엔드 응답
봉투를 대체하지 않으며, 기존 계약과 정답표 스키마를 변경하지 않는다.

공통 문서 구조에는 파서/OCR이 제공한 문자열을 그대로 보존한다.
공백·줄바꿈·Unicode 정제와 문자 위치 연결은
[텍스트 정제·원문 위치 매핑](text_cleaning_and_source_mapping.md),
분할 기준·청크 크기·겹침은 [문서 분할 기준](document_chunking_rules.md)에서 정의한다.
구조 변환은 `preprocessing.build_common_document()`, 정제·매핑은
`preprocessing.clean_document()`로 적용한다. 분할·청크 원문 복원도 제공한다.
실제 대표 문서의 원문·위치 보존 비교 결과는 [평가 기록](../evaluation/README.md#전처리-전후-비교)에 있다.

원문은 업로드 파일의 바이트 문자열이 아니라 **파서가 추출하거나 OCR이 인식한
텍스트**를 뜻한다. OCR 오인식이나 파서가 이미 잃은 구조를 복원했다고 보지 않는다.
확보하지 못한 제목 종류·계층·문단 번호·페이지·표 격자·좌표를 추측하지 않는다.

## 2. 최상위 객체

| 필드 | 타입 | 의미 |
|---|---|---|
| `document_structure_version` | 문자열 | 내부 구조의 독립 버전 `0.1.0` |
| `file_type` | 열거값 | 실제 감지 형식 `pdf`, `docx`, `hwp`, `image` |
| `order_status` | 열거값 | `reported`: 파서가 보고한 읽기 순서, `unknown`: 수집 순서만 유지 |
| `surfaces` | 배열 | 확보한 원본 페이지·이미지 좌표계. 모르면 빈 배열 |
| `elements` | 배열 | 제목·문단·표·셀을 담는 평탄한 부모 참조 목록 |
| `ocr_warnings` | 배열(선택) | PDF 파서가 보고한 OCR 경고와 확인된 페이지·파서 참조. 경고가 없으면 생략 |

분석 작업·시도 식별자와 파일 해시는 상위 실행 문맥에서 유지한다. 중간 객체의
내부 ID를 `analysis_job_id`, `attempt_id` 또는 원본 파일 해시로 사용하지 않는다.
내부 구조 버전은 `contract_schema_version`, `result_schema_version`, 실행 코드의
`preprocessing_version`과 별개다.

## 3. 구조 요소

각 요소는 다음 필드를 모두 갖는다. 선택적으로 알 수 없는 값은 생략하지 않고
`null`로, 확보하지 못한 목록은 `[]`로 기록한다.

| 필드 | 타입 | 규칙 |
|---|---|---|
| `element_id` | 문자열 | 한 중간 객체 안에서 고유한 내부 키. 원본 위치가 아님 |
| `source_ref` | 문자열 | 해당 입력 파서 노드 참조. 같은 실행의 합성 입력과 추적 가능 |
| `parent_id` | 문자열 또는 null | 최상위는 null, 셀은 표를, 셀 내부 문단은 셀을 참조 |
| `kind` | 열거값 | `heading`, `paragraph`, `table`, `cell` |
| `text` | 문자열 또는 null | 제목·문단·직접 텍스트 셀은 원문 문자열. 컨테이너는 null |
| `heading_level` | 양의 정수 또는 null | 파서가 확인한 제목 계층만 기록 |
| `grid` | 객체 또는 null | 셀의 `row`, `column`, `row_span`, `column_span` |
| `source_spans` | 배열 | 텍스트 조각 또는 컨테이너에 대응하는 확보된 원문 위치 |

- 최상위 요소는 제목·문단·표다. 표의 자식은 셀이고, 셀의 자식은 문단·제목·표일
  수 있다. ID 참조는 모두 존재해야 하며 순환 참조를 허용하지 않는다.
- 부모는 자식보다 먼저 나온다. 같은 부모의 자식 순서는 입력 순서를 유지한다.
  `order_status=unknown`일 때 이 배열 순서를 확정된 시각적 읽기 순서로 쓰지 않는다.
- 표의 `text`는 null이다. 셀은 직접 `text`를 갖거나, `text=null`인 컨테이너로서
  내부 문단·중첩 표를 갖는다. 컨테이너에 자식 텍스트를 중복 저장하지 않는다.
- 빈 셀은 `text=""`이며 누락된 셀과 다르다. OCR에서 표 구조를 확보하지 못하면
  확인된 문단으로 남기고 가짜 표·셀·제목을 만들지 않는다.
- `grid`는 셀에만 허용한다. 행·열은 0부터, span은 1부터 시작한다. 병합 셀은
  좌상단 앵커 한 개와 span으로 표현하고, 덮이는 칸을 빈 셀로 추가하지 않는다.
  확인되지 않은 격자는 null이며 배열 순서로 행·열을 만들어 채우지 않는다.
- 파서의 원본 식별자가 없다면 어댑터가 `source_ref`를 발급할 수 있다. 이 경우도
  입력 어댑터 안의 참조일 뿐 원본 문단·표 번호나 사용자에게 보여줄 위치가 아니다.

### 3.1 PDF `ocr_warnings`

PDF 파서가 페이지별로 제공한 `ocr_warnings`는 공통 구조의 선택적 최상위
`ocr_warnings` 배열로 그대로 보존한다. 각 항목은 파서 경고의 기존 필드를
삭제·변경하지 않고, 공통 구조가 확인한 다음 메타데이터를 추가한다.

| 필드 | 의미 |
|---|---|
| `page` | 경고가 기록된 파서 페이지의 1 기반 번호. 파서 페이지가 유효하지 않으면 `null` |
| `source_refs` | 확인 가능한 입력 파서 참조 배열. `NUMERIC_CONFLICT`는 고유하게 식별되는 native/OCR 블록을, 그 밖의 페이지 수준 경고는 `pages[N]`을 참조 |

`source_refs`의 `pages[N].blocks[M]`는 공통 구조 어댑터가 발급한 입력 배열
참조이며 사용자에게 보여줄 문단 번호나 최종 결과 `source_location`이 아니다.
경고 텍스트가 여러 블록과 일치해 블록을 특정할 수 없을 때는 블록 참조를
추측하지 않고 페이지 참조만 남긴다. 경고의 위치·원인·신뢰도와 숫자 충돌의
실제 판정 또는 채택 값은 추가하지 않는다. 경고가 없는 PDF에는 이 필드를
추가하지 않아 기존 출력 형태를 유지한다.

## 4. 위치와 문자 범위

### 4.1 `source_spans`

각 항목은 `text_range`, `extraction_method`, `position`을 가진다.

| 필드 | 규칙 |
|---|---|
| `text_range` | 문자열 요소는 `{start, end}`. 해당 요소 `text`의 0 기반 Unicode 코드 포인트 반열린 구간 `[start, end)` |
| `extraction_method` | `text`(파서 텍스트), `ocr`(인식 텍스트), `unknown` |
| `position` | 아래 위치 객체. 확인하지 못한 필드는 모두 null |

문자 범위는 UTF-8 바이트나 UTF-16 코드 유닛의 인덱스가 아니다. JSON의 `\n`은
디코딩 후 한 문자다. 서로 다른 문자열을 구분자 없이 합쳐 하나의 원문으로
취급하지 않는다. 문자열 요소의 범위들은 입력 텍스트를 순서대로 빠짐없이,
겹치지 않게 덮는다. 빈 문자열의 범위는 `[0, 0)` 한 개를 허용한다.
컨테이너의 `text_range`는 null이다. 컨테이너 위치를 확보하지 못했다면
`source_spans=[]`로 두고 자식의 위치를 사용한다.

페이지를 넘는 문단과 혼합 PDF는 요소 하나에 여러 span을 둔다. span마다 페이지,
추출 방식과 영역을 따로 보존한다. 여러 페이지를 하나의 임의 영역으로 합치지
않는다. 텍스트 정제 과정에서 별도 정제 뷰가 추가되더라도 이 `text`와 범위를 덮어쓰지 않는다.

### 4.2 `position`

| 필드 | 타입 | 의미 |
|---|---|---|
| `surface_id` | 문자열 또는 null | 확보한 원본 페이지/이미지 좌표계 참조 |
| `page` | 양의 정수 또는 null | 원본 파일에서 확인한 1 기반 페이지 번호 |
| `section` | 문자열 또는 null | 파서가 제공한 절 이름·절 식별자 |
| `paragraph_index` | 0 이상 정수 또는 null | 파서가 보고한 문단 번호 |
| `table_index` | 0 이상 정수 또는 null | 파서가 보고한 표 번호 |
| `cell` | 문자열 또는 null | 확보한 셀 주소(예: `A1`, `A1:B1`) |
| `region` | 객체 또는 null | `{x, y, width, height}`. 해당 surface 좌표계의 영역 |
| `note` | 문자열 또는 null | 확보하지 못한 위치·변환 손실에 대한 설명 |

문단·표 번호의 범위는 PDF는 페이지 안, DOCX는 문서 안, HWP는 `section` 안이다.
0 기반으로 변환할 때는 파서가 보고한 번호의 기준과 범위를 확인해야 한다.
번호 범위를 확인하지 못하면 null로 두고 note에 기록한다. 셀 내부 문단도 같은
범위의 파서 문단 번호를 사용하며, 그런 번호가 없다면 null이다.
셀 주소와 격자는 보고된 구조에서 확인 가능한 경우에만 연결한다.

입력 위치는 **해당 요소와 span마다** 확인한다. 부모의 페이지를 여러 페이지에
걸친 모든 자식에게 일괄 복사하지 않는다. 내부 요소 순번을 문단 번호로 사용하거나
DOCX·HWP의 논리적 절을 페이지 번호로 바꾸지 않는다. 위치가 전혀 없더라도
원문 텍스트와 span을 남기고 위치 필드는 모두 null, note에 이유를 기록한다.

### 4.3 `surfaces`와 영역

surface는 `surface_id`, `kind`(`page` 또는 `image`), `page`, `width`, `height`,
`unit`(`point` 또는 `pixel`)을 가진다. 크기는 양수이며 좌표의 원점은 원본
페이지/이미지의 좌상단, x는 오른쪽, y는 아래쪽이다. `region`의 x·y는 0 이상,
너비·높이는 양수이며 surface 경계를 넘지 않아야 한다. `surface_id`는 고유하다.
페이지 surface의 page는 원본 페이지 번호, 단일 업로드 이미지의 page는 null이다.

영역이 있으면 surface 참조가 필수다. PDF 텍스트 영역의 point 좌표와 렌더링
이미지의 pixel 좌표는 서로 다른 surface에 둔다. 같은 원본 페이지라면 page만
같을 수 있다. 해당 page와 surface.page는 일치해야 한다.
surface 자체의 순번을 페이지로 쓰지 않는다.

OCR 전 회전·크기 변경·잘라내기가 있었다면 확인된 역변환으로 원본 좌표계에
되돌린 영역만 기록한다. 역변환을 확인할 수 없으면 region은 null로 두고 note에
그 이유를 기록한다. 이 설계는 좌표 변환 알고리즘이나 OCR 엔진을 정하지 않는다.
원래 좌표계를 해석할 수 없다면 입력 fixture/파서 진단에 원래 값을 남기고,
공통 구조에는 검증되지 않은 좌표를 넣지 않는다.

## 5. 기존 결과 계약과의 연결

`source_spans.position`은 기존 `source_location`을 그대로 복제한 객체가 아니다.
여러 위치·문자 범위·좌표계를 보존하기 위한 내부 표현이다. 최종 추출의 최소
연속 인용문이 어느 span에 속하는지 확인한 뒤 아래와 같이 투영한다.

| 확보된 위치 | 결과의 `locator_type` | 처리 |
|---|---|---|
| PDF 텍스트/표 + 페이지 | `pdf_text` / `pdf_table` | 확인된 페이지·문단·표·셀만 복사 |
| DOCX 문단 / 표 셀 | `docx_paragraph` / `docx_table_cell` | 페이지는 미확보 시 null, 확보된 문단·표·셀만 복사 |
| HWP 절·문단·표·셀 | `hwp_section` | 확인한 section과 세부 위치만 복사 |
| 이미지 또는 스캔 PDF의 원본 pixel 영역 | `image_region` | `image_region={x,y,width,height,unit:"pixel"}`. PDF는 확인된 page도 보존 |
| 활용 가능한 위치 없음 | `document_scope` | page·문단·표·셀·영역·locator_text는 null, location_note에 이유 |

결과의 `source_location`은 정답표 스키마가 요구하는 아홉 속성을 모두 포함한다.
문단·표 번호를 사용하면 [`schema_guide.md`](../evaluation/schemas/schema_guide.md)의
위치 규칙에 따라 `location_note`에 추출기 기준 0 기반 번호임과 번호 범위
(PDF: 페이지 안, DOCX: 문서 안, HWP: 절 안)를 적는다. 원래 위치의 note도 보존한다.
내부 `element_id`, `source_ref`, 문자 범위를 `locator_text`에 넣어 원본 위치인
것처럼 표현하지 않는다. 원본 좌표계 없는 point→pixel 변환도 하지 않는다.
PDF point 영역은 내부에 남고 기존 결과 계약에서는 페이지·문단·표·셀만 전달하며,
location_note에 영역을 내부에만 보존했음을 적는다.

결과 계약은 항목당 위치 객체 하나만 허용한다. 최소 인용문을 한 span에서 고를
수 있으면 그 위치를 사용한다. 여러 span이 반드시 필요한 경우 공통으로 확인된
원본 위치까지만 전달하고 잃은 세부 위치를 location_note에 명시한다. 공통 위치가
없으면 document_scope로 낮춘다. 첫 페이지/셀을 전체 근거 위치로 가장하지 않는다.
다중 위치를 결과에 추가하는 변경은 후속 계약 협의 사항이다.

**위치 미확보와 정보 부재를 구분한다.** 위치가 없어도 인용문이 있으면
`evidence_quote`를 보존하며 위치 문제만으로 `item_status=not_found`로 바꾸지
않는다. document_scope로 낮춘 위치 미확보 항목은 `review_required=true`,
`review_reasons=["other"]`와 구체적인 `review_note`로 위치 확인 필요를 알린다.
원문 정보 자체가 없을 때의 not_found 및 근거 부족 판정은 기존 결과 계약을 따른다.

## 6. 합성 입출력 예시와 확인 방법

[`examples/common_documents/`](examples/common_documents/)의 파일은 모두 새로 만든
합성 문구이며 실제 원본·비공개 정답을 사용하지 않는다. `input`은 특정 라이브러리의
실행 결과가 아닌 **파서 어댑터가 확보했다고 가정한 최소 fixture**다. 실제 파서의
외부 입력 API를 확정하거나 실제 형식 파싱 성공을 증명하는 자료가 아니다.

fixture의 `nodes[].type`은 title/text/table/cell이며 output에서 각각
heading/paragraph/table/cell이 된다. `ref`·`parent_ref`를 내부 ID 참조로 연결하고,
`positions`의 start/end와 위치를 `source_spans`로 옮긴다. text·heading_level·grid와
확보된 위치는 그대로 보존한다. container의 start/end는 null이다.
`contract_projections`는 특정 span의 인용문·위치를 결과 계약으로 옮긴 부분 예시다.
완전한 여섯 필드 추출 결과나 성공 봉투가 아니다.

| 파일 | 확인 사례 |
|---|---|
| [`pdf.json`](examples/common_documents/pdf.json) | 텍스트/OCR 혼합, 페이지를 넘는 문단, PDF 표·셀, point/pixel 구분 |
| [`docx.json`](examples/common_documents/docx.json) | 페이지 없음, 문단·표, 가로 병합 셀, 빈 셀, 셀 내부 문단 |
| [`hwp.json`](examples/common_documents/hwp.json) | 논리적 절·문단·표·셀, 페이지·좌표 없음, 제목 계층 모름 |
| [`image.json`](examples/common_documents/image.json) | 원본 pixel 영역과 역변환 불명으로 영역을 사용할 수 없는 텍스트 |
| [`unknown_location.json`](examples/common_documents/unknown_location.json) | PDF라도 페이지가 없으면 null, 읽기 순서 모름, 원문 인용은 유지 |

```bash
.venv/bin/python docs/validators/validate_common_document_examples.py
```

이 검증은 fixture와 출력 간 문자열·위치 보존, 부모 참조·문자 범위·격자·영역의
정합성과 기존 source_location 스키마 호환성을 확인한다.
`validate_case()`는 원문 구조를 검사하고 `load_documents()`는 외부 참조·인라인
fixture를 읽어 같은 검사를 적용한다. 정제·분할 검증기는 이 함수를 공유하며,
모듈을 import하는 것만으로 CLI 검사나 파일 읽기를 실행하지 않는다.
검증의 공통 범위와 한계는 아래 공통 정책을 따른다.

## 7. 데이터 수명과 후속 확인

<a id="shared-policies"></a>

### 공통 적용 범위와 데이터 수명

공통 문서 구조·텍스트 정제·문서 분할 문서는 내부 데이터와 변환 규칙의 설계다.
파서 출력의 공통 구조 변환과 합성 검증을 제공한다. Gemini 연동의 구현
완료를 뜻하지 않는다. 설계 버전과 입출력 계약·결과 스키마 버전은 별도로 관리한다.
후속 문서는 이 원문 구조를 참조하고, 정제 뷰·청크·매핑을 별도로 보존한다.

중간 객체에는 전체 추출 텍스트가 포함되므로 민감한 임시 분석 데이터로
취급한다. AI 내부 원문 객체뿐 아니라 정제본·매핑·청크·직렬화 텍스트에도 같은 수명을
적용한다. 공개 예시·로그·운영 통계·학습/평가 데이터에 사용자 중간 객체를
복제하지 않는다. AI가 생성한 중간 객체와 파일은 성공·실패·예외·시간초과·
취소 등 각 실행 종료 시 AI가 정리하고 재시도에 재사용하지 않는다. 업로드
원본과 백엔드 임시 파일의 관리·삭제는 백엔드 책임이며, 재시도 입력도 백엔드가
다시 제공한다. 삭제 완료 확인과 실패 처리는 미결이다. 최종 결과에는 계약에서
허용한 최소 근거와 위치만 전달한다.
운영 책임은 [AI 모듈 계약](ai_module_contract.md), 공개·비공개 예시 관리 범위는
[평가 데이터 관리 정책](../evaluation/README.md#데이터-관리-정책)을 따른다.

### 공통 검증 범위와 한계

검증 데이터는 합성 예시다. 구조·문자 범위·출처 연결·계약 호환성과 잘못된
예시의 거부를 확인하며, 실제 파서/OCR 정확도·Gemini 추출 정확도·토큰 절감·
처리 성능은 검증하지 않는다. 실제 근거·데이터셋 검증과 합성 설계 검증을 구분하고,
모델 연동과 운영 전처리 구현 시 실제 출력·사용량·처리시간으로 별도 검증한다.

### 기능별 후속 확인

구조 정의 이후 다음 기능별 확인과 보정이 필요하다.

- 파싱/OCR 연동·전처리 모듈 구현: 실제 파서별 노드 종류·읽기 순서·번호 범위, HWP 절 식별자, 표 병합과
  중첩 구조 제공 여부, PDF/OCR 원본 좌표 변환 가능성, 파서·OCR 버전 기록 방식.
- PDF `ocr_warnings`의 후속 소비: Gemini 추출·결합·검증 단계에서 경고를 어떤
  검토 신호로 사용할지, 숫자 충돌 시 어느 값을 채택할지는 미결이다. 이번
  전처리 단계에서는 경고를 전달하고 판단하지 않는다.
- [텍스트 정제·원문 매핑](text_cleaning_and_source_mapping.md): 정제 문자열과 보존 원문 사이의 문자 매핑, OCR 오류·중복·깨진 문자 처리.
- [문서 분할](document_chunking_rules.md)·전처리 모듈 구현: 문장·문단·표 경계에 따른 분할과 구체적인 청크 크기·겹침.
- 결과 결합·검증과 연동 계약 협의: 여러 원문 위치가 필요한 최종 근거의 표현 확장과 세부 검토 정책.

## 8. 실행용 파서 연동

```python
from parser.document_parser import parse_document
from preprocessing import build_common_document

parsed = parse_document("samples/test.pdf")
document = build_common_document(parsed)
```

성공 입력은 위 공통 객체를 반환하며 실패 입력은 기존 실패 응답을 깊은 복사로
전달한다. 입력을 수정하거나 가변 객체를 공유하지 않는다. 결과는 메모리에서만
유지하고 파일 저장·로그 출력·외부 분석 결과 통합은 수행하지 않는다.

- PDF의 `coordinate_system`은 회전 전 cropbox 크기의 point 좌표계다.
  기존 native 및 역회전된 OCR bbox 모두 이 좌표계를 사용한다. OCR pixel 좌표를
  임의로 만들지 않는다. 경계 밖 영역은 null과 사유로 남긴다.
- PDF 페이지의 `ocr_warnings`는 페이지·확인 가능한 블록/페이지 참조와 함께
  전달한다. `NUMERIC_CONFLICT`를 해결하거나 `PARTIAL_OCR_FAILURE`의 누락
  내용을 복원하지 않는다.
- 이미지의 `coordinate_system`은 디코딩한 원본 raster 크기의 pixel 좌표계다.
  RGB 변환은 크기를 바꾸지 않는다. 기존 `result.page=1`은 유지하지만 공통 구조의
  단일 이미지 page는 null이다.
- DOCX는 기존 `text`·`blocks`를 유지하고 `structure_nodes`를 추가한다.
  본문 XML 순회 순서, 스타일 상속/직접 개요 수준, 실제 표 격자·병합을 사용한다.
  문단·표 번호는 각각 문서 안 XML 선행 순회 기준 0 기반이며 빈 문단·중첩 표와
  병합 continuation의 빈 문단도 센다.
  기존 `blocks.location`의 최상위 문단·표 번호와 별개다. 구조 노드의 문자열은
  문단 양끝 공백도 보존한다. 기존 평탄화 결과의 구분자는 원문으로 만들지 않는다.
  빈 셀은 빈 문자열, 내용이 있는 셀은 자식 문단·표를 가진 컨테이너다.
  불완전한 격자, 고아 세로 병합, 내용이 있는 병합 continuation 및 구형 hMerge는
  해당 표의 격자를 null로 낮추고 모든 셀 텍스트를 보존한다.
- HWP는 기존 `SectionN/paragraph_M`에서 절 이름과 절 안 텍스트 레코드 기준
  0 기반 번호를 연결한다. 표·제목·페이지를 추정하지 않는다.
- DOCX 구조 노드만 읽기 순서를 reported로 표시한다. PDF 좌표 정렬, 이미지 OCR,
  HWP 레코드 및 기존 DOCX 평탄화 블록은 수집 순서를 유지하고 unknown으로 둔다.
  이전 파서 출력에 좌표 크기가 없으면 영역을 사용하지 않는다.

[실행용 합성 입출력](examples/parser_document_structures.json)은 네 형식의
실제 파서 응답 필드에 맞춘 최소 예시다. 기존 설계 fixture와 별도로 관리한다.

```bash
python -m pip install -r requirements.txt
python -m pip install pytest
python -m pytest -q
python docs/validators/validate_common_document_examples.py
```

합성 파일 검증은 회전 0/90/180/270도 혼합 PDF의 실제 렌더링과 모의 OCR,
DOCX 병합·빈 셀·중첩 순서와 기존 반환값, 이미지 크기와 모의 OCR,
HWP 모의 OLE 스트림의 실제 레코드 해석과 절별 번호를 확인한다.
기존 회전 PDF 테스트는 Pillow 내장 폰트를 대체 사용해 실제 Tesseract OCR도
검증한다. Python 3.12.16에서 전체 pytest 218건과 기존 공개 검증기 6개가 통과했다.
실제 문서 3건과 별도 HWP의 보존·복원 비교는 [평가 기록](../evaluation/README.md#전처리-전후-비교)에 있다. OCR 품질·모델 성능 평가는 후속 범위다.

기존 설계 검증은 합성 입출력 5건·위치 투영 11건과 오류 예시 6건을 포함한다.
원문 손실, 임의 페이지, 순환 부모, 병합 중복, 영역 초과, Unicode 범위 누락,
위치 검토 신호 누락을 거부한다. 번호 기준 설명과 형식별 투영 비교, 부모 존재
검사를 적용하며 구조·정제·분할 검증기가 공통 fixture 로더를 공유한다.
