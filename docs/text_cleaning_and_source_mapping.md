# 텍스트 정제·원문 위치 연결 규칙

- 정제 규칙·매핑 버전: `cleaning_rules_version=0.1.0`, `mapping_version=0.1.0`
- 기준: [공통 문서 구조](common_document_structure.md) `0.1.0`,
  입출력 계약 `0.1.1`, 결과 스키마 `1.0.0`
- 상태: 원문 보존 정제·매핑·복원 구현. 검수된 반복 구간 입력 제외를 제공하며 분할·청크 원문 복원은 별도 분할 모듈에서 제공한다.

## 1. 범위와 보존 원칙

정제본은 공통 문서 구조의 `elements[].text`와 `source_spans`를 변경하지 않는 별도 뷰다.
원문은 파서/OCR이 제공한 문자열이며, 원본 파일 바이트나 OCR 이전의 글자를
복원했다는 뜻이 아니다. 제목·문단·표·셀·부모 참조·읽기 순서·페이지·좌표는
원문 구조 객체에서 그대로 유지한다. 원문으로 돌아가는 매핑 없는 정제본을 사용하지 않는다.

정제는 **문자열 요소 하나 안에서만** 수행한다. 서로 다른 문단·셀·표·페이지의
문자열을 합치거나 중복으로 판단해 하나로 만들지 않는다. 이미 페이지를 넘는
문단은 원문 구조의 여러 source_span을 유지한다. `text=null`인 컨테이너에는 정제 뷰를
만들지 않는다. 빈 문자열과 정제 후 빈 셀도 구조에서 삭제하지 않는다.

날짜·기간 값 추출, OCR 오탈자 자동 교정, 의미 요약·의역은 이 작업의 범위 밖이다.
모델 입력의 문서 직렬화·구분자와 청크 크기·겹침·분할은
[문서 분할 기준](document_chunking_rules.md)과 전처리 모듈 구현에서 다룬다.

## 2. 규칙과 적용 순서

기본 순서는 줄바꿈 통일 → NFC → 가로 공백 → 줄 끝 공백 → 연속 빈 줄 정리다.
각 단계의 매핑을 합성해 **최초 원문 구조 객체의 인덱스**로 연결한다. 앞 단계 정제본의
인덱스를 원문 인덱스인 것처럼 저장하지 않는다. 규칙 적용 전후가 같으면 copy다.

`whitespace_mode=prose`는 파서가 일반 문장임을 확인했거나 검수된 적용 문맥이다.
고정폭 정렬·코드·양식·미확인 평문은 `preserve`로 취급한다. prose 여부의 실제
판정 근거는 파싱/OCR 연동과 전처리 모듈 구현에서 확인하며, 형식이나 공백 개수만으로 추정하지 않는다.
이 문맥은 정제 뷰의 메타데이터이며 기존 원문 구조 필드를 추가·변경하는 요구가 아니다.

| 규칙 ID | 처리와 전제 | 입력 → 출력 예시 | 보존·주의 사항 |
|---|---|---|---|
| `line_endings` | CRLF와 단독 CR을 LF로 통일 | `가\r\n나\r다` → `가\n나\n다` | 실제 줄 경계는 남긴다. 페이지·셀 경계를 합치지 않는다 |
| `nfc` | Unicode NFC만 적용 | `가`(자모 2개) → `가`(1개) | NFKC, 숫자·기호·단위 치환, 대소문자 변환은 하지 않는다. `① ㎏ ２０２６`은 유지 |
| `horizontal_space` | prose에서 U+0020·TAB·NBSP의 연속 구간을 U+0020 하나로 | `신청서\t  1부` → `신청서 1부` | 단어 사이 공백을 없애지 않는다. preserve의 정렬 공백·탭과 줄 앞 들여쓰기는 유지 |
| `trailing_space` | prose에서 줄 끝/요소 끝의 U+0020·TAB·NBSP 구간 삭제 | `제출  \n` → `제출\n` | 앞 들여쓰기는 유지. 원문에 없는 글자나 공백을 삽입하지 않는다 |
| `blank_lines` | prose에서 LF 3개 이상을 2개로 축약 | `안내\n\n\n조건` → `안내\n\n조건` | 빈 줄 한 개의 경계는 남긴다. preserve에서는 축약하지 않는다 |
| `line_wrap_preserve` | 줄바꿈 의미가 불명확하면 유지 | `신청서를\n제출한다` → 동일 | 줄을 붙이거나 어절·하이픈을 임의로 복원하지 않는다. soft-wrap 판정은 파싱/OCR 연동과 전처리 구현에서 보정 |
| `duplicate_preserve` | 같은 문구도 원래 요소·위치를 유지 | 서로 다른 문단의 `신청서 제출` 두 번 → 각각 유지 | 반복 의무·정정·대상별 조건일 수 있다. 머리말·꼬리말도 현재는 삭제하지 않는다 |
| `suspect_preserve` | 깨진 문자·해석 불명 제어 문자·OCR 의심 글자 유지, issues에 표시 | `접수 � O0\u200b` → 동일 | U+FFFD, U+0000, ZWSP, 요소 내부 BOM을 일괄 제거하지 않는다. O/0 등을 추정 교정하지 않는다 |

가로 공백 규칙에서 **줄 앞**은 문자열 시작 또는 줄바꿈 바로 뒤에서 첫 비공백
문자 전까지다. 이 구간은 축약하지 않는다. 공백만 있는 줄/셀의 공백은 prose의
trailing_space로 삭제할 수 있지만 줄바꿈과 셀 자체는 남는다.

의미가 불명확한 중복 문구는 후보로 표시할 수 있으나 추출 입력에서 제외하지
않는다. 검수된 반복 머리말·꼬리말은 §10의 별도 입력 선택 단계에서 위치와 반복 역할을
확인한 경우에만 제외한다. 표의 열·행·병합 셀·날짜·부정 표현·의무 표현은 반복 횟수나
유사도만으로 제거하지 않는다.

`suspect_preserve`는 관련 원문 범위와 `text_corruption_suspected` 이슈를 남긴다.
실행용 구현은 TAB·CR·LF를 제외한 Unicode 제어 문자(Cc)와 고립 서로게이트(Cs)도
같은 이슈로 표시한다. O/0 등 모양만 유사한 글자는 오류로 단정하지 않는다.
목록에 없는 문자는 자동 삭제·수정하지 않는다.
원래 파서가 문자를 이미 잃었으면 정제로 채우지 않는다.

## 3. 정제 뷰와 매핑 표현

별도 매핑 산출물의 최상위에는 `cleaning_rules_version`, `mapping_version`을 둔다.
실행 시에는 상위 작업·시도·원문 구조 객체와 함께 연결한다. 내부 ID와 버전이 같은
다른 실행의 텍스트를 잘못 연결하지 않도록 같은 실행 범위에서만 참조한다.

| 뷰 필드 | 의미 |
|---|---|
| `source.document_id`, `source.element_id` | 동일 실행의 원문 문서·문자열 요소 참조 |
| `context.whitespace_mode` | `prose` 또는 `preserve` |
| `output.cleaned_text` | 원문과 별도로 가진 정제 문자열 |
| `output.mapping_status` | `complete` 또는 `unavailable` |
| `output.mapping_note` | 연결 불가 시 필수 이유, 정상일 때 null |
| `output.segments` | 원문과 정제본을 연결하는 순서 있는 변환 구간 |
| `output.issues` | `{code, source_range}`. 의심 문자를 포함하는 원문 구간 |

segment는 `operation`, `rules`, `source_range`, `cleaned_range`를 가진다.
모든 범위는 0 기반 Unicode 코드 포인트의 반열린 구간 `[start, end)`이다.
바이트·UTF-16 코드 유닛·화면상 글자 수가 아니다. JSON 이스케이프는 디코딩한
문자열에서 센다. `가`와 emoji 예시에 이 차이를 명시적으로 확인한다.

| operation | 원문 길이 / 정제본 길이 | 연결 규칙 |
|---|---|---|
| `copy` | 동일한 양수 길이 | 내용이 같으며 문자별 1:1 대응. rules는 빈 배열 |
| `replace` | 둘 다 양수, 길이는 다를 수 있음 | rules를 적용한 결과와 정제 조각이 같아야 한다. 조각 전체가 하나의 변환 단위 |
| `delete` | 원문은 양수, 정제본은 0 | 삭제 위치와 소비한 원문 범위를 기록. 현재 삭제 규칙은 trailing_space만 허용 |

텍스트 정제 매핑에는 원문 없는 insert 연산을 두지 않는다. LF를 빈 문자열로 지우는 줄 연결,
모델용 표 구분자·설명 문구 삽입도 하지 않는다. 후속 직렬화가 합성 문자를 만들면
원문 없는 구간임을 별도 표시하고 근거 인용으로 사용하지 않아야 한다.

complete 매핑의 segment는 두 문자열을 처음부터 끝까지 순서대로 빠짐없이,
겹침 없이 덮는다. 원문·정제 범위의 다음 start는 각각 앞 end와 같아야 한다.
`text=""`인 원문은 정제본도 `""`, segments는 빈 배열이다. 공백 셀이 전부
삭제된 경우에는 delete 구간이 원문 전체를 소비한다.

NFC는 한글 자모 결합·결합 문자 재배열·일부 문자의 길이 증가도 고려한다.
변환기가 실제 소비한 원문 범위를 하나의 replace 단위로 기록한다. 경계를
확정할 수 없으면 검증 가능한 더 큰 연속 범위로 묶고, 그 안의 부분 선택은
아래 expanded 처리한다. 문자열 검색이나 diff의 첫 일치만으로 위치를 정하지 않는다.

여러 정제 단계가 같은 구간에 작용하면 원문 기준 매핑을 합성해 해당 구간의
rules에 적용 순서를 기록한다. 인접한 copy는 합칠 수 있지만 서로 독립된 replace를
무조건 합치면 근거 범위가 넓어지므로 검증 가능한 최소 변환 단위를 유지한다.

## 4. 정제본에서 원문 근거 복원

추출 후보는 정제 문자열과 함께 `document_id`, `element_id`, 정제 범위 `[a,b)`를
가져야 한다. 범위가 없거나, 다른 요소·실행을 가리키거나, 같은 문구가 반복되어
대상을 하나로 정할 수 없으면 첫 문자열 일치를 임의로 선택하지 않는다.
이미 알려진 요소·원문을 사용해 다시 근거를 확인하거나 연결 불가로 처리한다.

1. complete 매핑인지, `0 <= a < b <= len(cleaned_text)`인지 확인한다.
2. 선택 구간과 겹치는 copy는 겹친 길이만큼 1:1로 원문 범위를 계산한다.
   replace는 일부만 선택해도 그 변환 단위의 원문 범위 전체로 되돌린다.
3. 선택 구간 **내부**(`a < 삭제 지점 < b`)의 delete도 포함한다. 시작·끝 경계에
   붙은 삭제는 최소 인용에 필요하지 않으므로 제외한다. 원문 범위 사이를 줄이거나
   구분자를 삽입하지 않고 하나의 연속 원문 조각으로 복원한다.
4. 모든 선택이 copy 안이거나 replace 단위 전체를 선택했으면
   `mapping_precision=exact`다. replace의 일부 선택으로 원문 범위를 넓혔으면
   `expanded`다. exact는 정제본과 원문의 글자가 동일하다는 뜻이 아니라 선택
   경계를 원문에서 확정했다는 뜻이다.
5. 복원된 원문 범위를 원문 구조의 source_spans와 교차시켜 `source_fragments`를 만든다.
   각 fragment는 `span_index`와 원문 `text_range`를 갖고 해당 span의 position을
   참조한다. 문자 수 비율로 원래 영역을 잘라 문자별 bbox를 만들어내지 않는다.
6. `evidence_quote`에는 정제 문자열 대신 **복원된 최소 연속 원문**을 쓴다.
   expanded인 경우 넓어진 원문이 실제 값을 뒷받침하는지 다시 확인하고,
   `normalization_uncertain` 검토 신호를 준다. 이것을 값 확정의 증거로 자동 승인하지 않는다.

같은 문구라도 원래 요소와 범위가 다르면 서로 다른 출처다. 원문 인용을
`strip()`하거나 NFC로 다시 바꾸어 최종 evidence_quote에 넣지 않는다.
다른 요소·셀의 조각을 이어 붙인 문자열을 연속 원문 인용으로 만들지 않는다.

### 구체적인 복원 예

원문 `신청서  1부`에서 `[3,5)`의 공백 두 개를 정제 `[3,4)` 공백 한 개로 바꾸면
정제본은 `신청서 1부`다. 정제 `[4,6)`의 `1부`는 원문 `[5,7)`로,
정제 전체 `[0,6)`은 원문 `[0,7)`인 `신청서  1부`로 돌아간다.

원문 `가` → 정제 `가`의 전체 선택은 원문 자모 두 개로 복원한다.
NFC로 U+0344 한 문자가 U+0308·U+0301 두 문자로 변하는 예에서 정제본의 첫
문자만 선택하면 원문 U+0344 전체로 범위가 넓어지므로 expanded다.

## 5. 연결 불가·정보 손실과 결과 계약

문자 매핑과 원본 위치 확보 여부는 독립적으로 판단한다.

| 상황 | 처리 |
|---|---|
| 원문 문자 매핑은 exact, 페이지·좌표는 미확보 | 인용문은 유지. [원문 위치 연결 규칙](common_document_structure.md#5-기존-결과-계약과의-연결)에 따라 `document_scope`, 구체적 location_note, `review_required=true`, 사유 `other` |
| 한 원문 span에 연결됨 | 확보된 위치를 그대로 사용. 문단·표 번호를 쓰면 0 기반·번호 범위 설명 유지 |
| 여러 페이지/영역 span에 걸침 | 내부 fragment를 모두 보존. 공통으로 확인된 위치만 최종 계약에 전달하고 잃은 세부 위치를 location_note에 기록 |
| 원문 위치가 일부만 있음 | 확보한 fragment와 미확보 사유를 각각 보존. 알려진 한 페이지를 전체 근거 위치로 쓰지 않음 |
| 정제 매핑 자체가 없음/유실/검증 실패 | `mapping_status=unavailable`, segments=[], mapping_note 필수. 해당 정제본은 추출에 사용하지 않고 보존 원문으로 되돌아감 |
| 빈 정제본·빈 범위 | 인용 후보로 쓰지 않음. 빈 셀은 유지. 한 요소가 비었다는 이유로 필드 전체를 not_found로 판정하지 않음 |
| 깨진 문자/OCR 오류가 값을 불확실하게 함 | 원문을 유지하고 관련 후보를 재검토. 근거는 있으나 값 확정이 어려우면 기존 계약의 insufficient_evidence·evidence_insufficient 사용 |

`mapping_status`, `mapping_precision`, issues의 코드와 source_fragments는 **내부
매핑 정보**이며 기존 결과 계약에 새 필드·새 item_status·새 검토 코드를 추가하지
않는다. `source_value`도 기존 계약의 원문값 의미를 지킨다. 정규화된 날짜·업무
값은 후속 추출의 normalized_value 영역이며 정제본 문자열과 혼동하지 않는다.

매핑 없는 정제본에서 얻은 값에 가짜 evidence_quote를 붙이거나, 위치를 못 찾았다는
이유만으로 not_found를 만들지 않는다. 보존 원문에서 근거를 다시 확인하지 못하면
해당 값을 검증된 성공 항목으로 내보내지 않고 기존 출력 검증 경로로 보낸다.
원문·인용이 있는 insufficient_evidence와 원문 근거 자체가 없는 경우를 구분한다.

공백·빈 줄 축약과 NFC는 정제본의 모양·길이 정보를 잃는다. 이 정보는 원문과
변환 구간에 남으므로 매핑 보존 시에만 복원할 수 있다. 파서가 잃은 글자·위치,
OCR 인식 정확도, 실물 문서의 문자별 좌표는 이 규칙으로 복원할 수 없다.

## 6. 합성 예시와 검증

[`text_cleaning_examples.json`](examples/text_cleaning_examples.json)은 규칙별
입출력·매핑과 원문 복원 질의를 담는다. 새 합성 DOCX 요소와 공통 문서 구조의 공개 합성
PDF·DOCX·이미지·위치 미확보 예시만 참조한다. 외부 정제본의 매핑 유실, 반복
문구의 다른 출처, Unicode 길이 변화, 페이지를 넘는 원문 연결을 함께 확인한다.

```bash
.venv/bin/python docs/validators/validate_text_cleaning_examples.py
```

검증기는 운영 정제기가 아닌 **설계 예시 검증기**다. 원문 객체는 읽기만 하며,
변환 구간의 연속성·허용 규칙·문자 내용·원문 복원·source_span 연결과 실패 처리를
검사한다. 공통 문서 fixture 로딩·구조 검사는 구조 검증기의 `load_documents()`를
공유한다. 분할 검증기는 이 모듈의 `validate_view()`와 `recover_source()`를 재사용해
정제·원문 연결 규칙을 중복 구현하지 않는다. 공통 검증 한계는
[공통 정책](common_document_structure.md#shared-policies)을 따른다.

## 7. 후속 확인과 데이터 수명

- 파싱/OCR 연동·전처리 모듈 구현: prose와 고정폭·양식의 구분 근거, soft-wrap, 반복 머리말·꼬리말의 실제
  위치·역할, OCR 이상 문자 판별과 엔진별 위치 제공 범위를 확인한다.
- 실행용 정제 구현은 단계별 매핑 합성·NFC 단위·매핑 불일치 시 재구성을 제공한다.
  실제 문서의 매핑 저장 비용·성능과 전체 파이프라인 수명 관리는 후속 검증한다.
- 문서 분할·직렬화 구현은 원본 요소·범위를 참조하고 합성 구간의 근거 인용을 거부한다.
  운영 청크 크기·겹침·모델별 계측과 실제 문서 성능은 아직 확정·검증하지 않았다.
- 결과 결합·검증과 연동 계약 협의: 여러 원문 위치와 expanded 근거의 상세 결합·검토 정책을 확인한다.

원문·정제본·매핑에는 [공통 임시 분석 데이터 정책](common_document_structure.md#shared-policies)을
적용한다. AI가 생성한 원문 객체·정제본·매핑은 각 실행 종료 시 정리하고,
최종 결과에는 최소 근거·위치만 전달한다. 재시도 입력은 백엔드가 다시 제공한다.

## 8. 실행용 정제·복원 API

실행 코드는 `preprocessing/text_cleaning.py`에 있으며 설계 예시 검증기를 import하지
않는다. 기존 설계 fixture·복원 기대값을 테스트에서 재사용한다. 공통 구조가 있으면
`clean_document()`를, 파서 응답부터 연결하려면 `preprocess_document()`를 사용한다.

```python
from preprocessing import preprocess_document, recover_source

# document_id는 같은 실행·시도 안의 문서 키이며 실행마다 새 키를 사용한다.
result = preprocess_document(parsed, document_id="attempt-unique/document")
# 실패 응답은 기존 형태이므로 성공 산출물에 대해서만 views를 사용한다.
if result.get("status") != "failure" and result["views"]:
    view = result["views"][0]
    if view["output"]["mapping_status"] == "complete" and view["output"]["cleaned_text"]:
        evidence = recover_source(
            result, document_id=result["document_id"],
            element_id=view["source"]["element_id"],
            cleaned_range={"start": 0, "end": 1},
        )
```

반환 객체는 `document_id`, 보존 원문의 깊은 복사 `document`, 두 버전 필드,
문자열 요소별 `views`를 가진다. null 컨테이너에는 뷰를 만들지 않고 빈 문자열은
빈 매핑으로 유지한다. 입력 원문·입력 매핑·원래 위치 객체를 수정하지 않는다.
반복 문구는 각 요소와 범위에 그대로 남긴다. 파일 저장·로그·외부 응답 통합은 하지 않는다.

`document.elements`의 `element_id`, `source_ref`, `parent_id`, `text`, `source_spans`는
공통 구조에서 받은 값을 그대로 보존한다. 뷰는 `source.document_id`·`source.element_id`로
같은 실행의 원본 요소를 참조하며 별도 원본 ID를 발급하지 않는다. 텍스트가 없는 표·셀도
원본 객체의 계층에 남는다. 이 참조는 향후 분류 결과 등을 원본 문단에 연결하는 데 사용할
수 있지만 모델 도입·종류·학습 방식은 미확정이며 현재 분류 필드나 모델 기능은 제공하지 않는다.
요소 ID는 문서 객체 안의 키이므로 재파싱·다른 실행 사이의 영구 ID로 사용하지 않는다.


기본값은 `preserve`다. `prose_contexts={element_id: "검수한 일반 문장 판정 근거"}`를
명시한 요소에만 공백 규칙을 적용한다. 빈 근거·미존재 요소·컨테이너 지정은 거부한다.
이 근거는 뷰의 `context.basis`에 남긴다. 파일 형식이나 반복 공백 수로 일반 문장을
추정하지 않으며 현재 파서에는 일반 문장 자동 판별을 추가하지 않는다.

NFC 단위는 정준 분해의 선두 결합 클래스와 경계 합성 여부를 사용한다. 한글 L/V/T,
결합 문자 재배열, 분해 후 길이가 늘어나는 문자를 함께 처리한다. 독립적으로 정규화되는
불변 접두·접미부는 copy로 남기며 경계가 불확실하면 단위 전체를 보존한다.
출력 문자마다 최초 원문 범위를 추적하고, 서로 겹치는 원문 범위를 한 변환 단위로 묶는다.
공백 삭제 뒤 빈 줄 축약이 작용하면 삭제된 내부 공백까지 포함한 연속 원문 범위와
`line_endings → trailing_space → blank_lines` 등 실제 적용 이력을 보존한다.
최종 공백 삭제는 `trailing_space`만으로 표현한다. 변환 규칙의 전체 참조 계산,
원문 기준 재계산, 범위의 연속성·전체 덮임을 검사한다.

`validate_mapping(view, element)`는 정합성을 확인하고 오류 시 원문을 포함하지 않는
ValueError를 낸다. `repair_mapping(view, element, document_id=...)`는 원문에서 다시
만든 정제 문자열이 기존 문자열과 정확히 같을 때만 매핑을 복구한다. 다르거나 출처·문맥을
확인할 수 없으면 기존 뷰의 복사에 `mapping_status=unavailable`, `segments=[]`, 사유를
남긴다. **unavailable 뷰는 분할·추출 입력으로 사용하지 않는다.** 원문으로 새 뷰를
만들어도 기존 선택 오프셋을 새 문자열에 옮기지 말고 추출부터 다시 수행해야 한다.

`recover_source()`는 같은 문서·요소 참조를 요구하고 잘못된/빈 범위는 거부한다.
복원 전에 매핑을 재검증하고 필요한 경우 위 재구성을 시도한다. 재구성 여부는
`mapping_rebuilt`로 표시한다. 범위의 첫 문자열 일치를 검색하지 않는다.
복원 결과는 §4의 원문 범위·인용·정밀도 외에 각 fragment의 원래 `position`과
`extraction_method` 복사, `review_required/reasons/note`를 제공한다. expanded에는
`normalization_uncertain`, 위치 미확보·부분 확보에는 `other`를 사용한다.
손상된 source_span 범위는 위치로 사용하지 않되 문자 매핑이 확인된 원문 인용은 유지한다.
이는 내부 검토 신호이며 최종 결과 계약 투영이나 값 자동 확정을 수행하지 않는다.

## 9. 실행 검증

```bash
python -m pytest tests/test_text_cleaning.py -q
python -m pytest -q
python docs/validators/validate_text_cleaning_examples.py
```

기존 설계 예시의 정제 21건과 관련 복원 질의를 실행 코드로 대조한다. 별도 외부 매핑
유실 예시는 손상 매핑의 재구성·사용 금지 테스트로 확인한다. 기존 예시 파일의
`runtime_cases`에는 복합 줄 규칙, 결합 문자 재배열, NFC 독립 접두부, 미확인 정렬의
합성 입출력과 원문 복원 기대값을 추가했다.

빈 요소·공백 셀·emoji·제어 문자·고립 서로게이트·다중 페이지·부분 위치·반복 문구·
삭제 경계·NFC 부분 선택·다른 실행/요소 참조·입력 불변성·손상 매핑·긴 반복 문서와
고정 seed Unicode 조합을 회귀 검증한다. 기존 설계 검증기의 정제 22건·복원 질의 32건과
잘못된 예시 14건 거부 검증도 유지한다. 실제 문서 전후 비교와 Gemini 입력량·정확도·
성능 평가는 후속 범위다.

## 10. 검수된 반복 머리말·꼬리말의 입력 제외

`select_model_input(cleaned, template=..., enabled=True)`는 `document`와 `views`를
그대로 깊은 복사하고 별도 `input_selection.entries`에 요소 전체의 선택 상태를 남긴다.
문자열을 합치거나 청크를 만들지 않는다. 각 항목은 기존 `source` 문서·요소 참조,
`cleaned_range`, `role`, `exclusion`, `note`를 갖는다. role은 `body`, `empty`,
`excluded`, `deferred`다. 매핑 검증 실패는 on/off 모두 deferred로 남기며 입력으로
사용하지 않는다. 정제 문자열 자체가 없거나 문자열이 아니면 범위를 추정하지 않고
`cleaned_range=null`인 deferred로 남긴다. 외부 성공·실패 계약은 변경하지 않고
파서 실패는 그대로 전달한다.

호출자가 현재 문서에 맞는 템플릿을 명시적으로 선택한다. 양식을 자동 감지하지 않는다.
템플릿은 `template_id`, `reviewed=true`, 비어 있지 않은 `review_basis`, `rules`를 가진다.
각 규칙은 고유 `rule_id`, `meaning_free=true`, 정제 후 전체 문구 `cleaned_text`,
`edge`(top/bottom), 원본 surface 높이 대비 영역 비율 `fraction`(0 초과 0.5 이하)을 가진다.
비율은 해당 원본 좌표계에서 비교하는 영역 기준이며 문자의 bbox를 추정하는 값이 아니다.
의미 없는 문구라는 판단은 검수자의 책임이다. 날짜·신청 조건·서류 등 의미 정보는
등록하지 않는다. 깨진 문자 이슈가 있는 요소는 등록 문구여도 제외하지 않는다.

제외 조건은 다음을 모두 만족해야 한다.

- 검증된 정제 매핑의 전체 요소 문구가 등록 문구와 정확히 일치한다. 부분 일치·유사도·정규식은 쓰지 않는다.
- PDF 최상위 제목/문단이며 모든 원본 span의 영역이 검증된 page surface 안에 있고 지정 상하단에 완전히 포함된다. 삭제된 끝 공백의 원본 span도 확인한다.
- 각 요소의 span들은 같은 원본 페이지에 속한다. 같은 규칙으로 서로 다른 원본 페이지 두 개 이상에서 확인된다. surface 개수나 요소 개수로 페이지 수를 대체하지 않는다.

표·셀, DOCX·HWP의 논리적 위치, 단일 이미지, 여러 페이지에 걸친 요소,
미확보·경계 밖·부분 포함 영역은 보존한다. 원래 좌표계로 복원됐다는 전제는
공통 구조 어댑터의 surface 계약을 따른다. 이 단계에서 좌표 역변환을 추정하지 않는다.
중복 규칙은 템플릿 순서상 처음 적용된 규칙으로 한 번만 제외한다.

excluded에는 템플릿/규칙 ID·검수 근거·규칙 복사·확인된 페이지 목록과
`recover_source()`의 원문 인용·범위·위치 조각을 남긴다. 정제 뷰와 원본은 보존되므로
제외를 끄면 같은 본문 범위가 다시 body가 된다. 등록 템플릿이 없으면 제외하지 않는다.
`enabled=False`는 템플릿 적용을 끈다. 승인되지 않은 템플릿을 켜면 ValueError로 거부한다.

[합성 파서 예시](examples/parser_document_structures.json)의 반복 안내 사례에
`selection_template`과 `expected_excluded`를 함께 기록했다.

```python
from preprocessing import select_model_input

selected = select_model_input(cleaned, template=reviewed_template)
# 후속 입력은 entries의 body만 선택한다. excluded/deferred는 입력에 넣지 않는다.
```

```bash
python -m pytest tests/test_input_selection.py -q
```

on/off 비교, 본문의 동일 문구·혼합 블록·날짜·조건·서류·깨진 문자 보존,
원문 전체 span 확인, 서로 다른 페이지 집계, 원문·뷰 불변성, 제외 원문 복원과
합성 다중 페이지 PDF의 실제 파서 연동을 검증한다.
