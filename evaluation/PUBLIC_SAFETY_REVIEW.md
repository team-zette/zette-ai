# 공개 안전성 검토

이 문서는 평가 산출물의 공개 후보 분류를 기록합니다. 공개 다운로드 가능성과
재배포 허용 여부는 별개로 판단했으며, 이용 조건이 명확하지 않거나 원문을
포함한 데이터는 비공개로 분류했습니다.

## A: 즉시 공개 가능

- `schemas/answer_key.schema.json`, `schemas/schema_guide.md`: 구조와 규칙만 포함
- `validators/validation_helpers.py`, `validators/validate_examples.py`,
  `validators/validate_dataset.py`: 원문·정답값을 포함하지 않는 검증 로직
- `examples/synthetic_example.json`, `examples/synthetic_notice.txt`,
  `examples/edge_case_examples.json`: 실재 기관·개인과 무관한 합성 데이터
- `examples/extraction_prompt_examples.json`: 가상 기관의 합성 문단·위치와
  수작업 날짜 후보·예상 응답. 실제 원본·정답·개인정보를 사용하지 않음
- `documents/document_registry.csv`: 출처 URL, 이용 근거, 해시와 요약 메타데이터
- `labels/label_manifest.csv`: 문서별 집계만 포함한 공개 통계
- `scripts/extract_evidence.py`: 비공개 경로를 입력으로 받는 범용 추출 로직
- `validation_baseline.py`, `schemas/validation_label.schema.json`,
  `examples/validation_scenarios.json`: 실제 문서·응답을 포함하지 않는 V1 기준선과
  원문 검증 라벨의 구조·동결 도구 및 합성 예시
- `README.md`, 루트 `README.md`, `.gitignore`, `requirements.txt`

## B: 수정 후 공개 가능

- 기존 검증기와 추출기: 이전 작업 번호 기반 경로와 실제 Y01 예시 의존성을
  기능 중심 `evaluation/` 경로 및 합성 예시로 교체함
- 루트·평가 README와 스키마 가이드: 공개/비공개 데이터 경계와 실행 명령을
  현재 구조에 맞게 수정함

## C: 비공개 유지

- `documents/originals/`: 외부 기관 원문 13건(기존 12건·신규 공개 포스터 1건). 공개 다운로드 가능 여부와 별개로
  재배포 조건이 일관되게 확인되지 않음
- `labels/ground_truth/`: 원문 인용과 라벨 초안 325항목(기존 309·신규 16), 검수 JSON·HTML 포함
- `evidence_text/`: 원문의 상당 부분을 복원할 수 있는 추출 텍스트 포함
- `examples/Y01_youth_moving_brokerage_support_answer.json`: 실제 원문 인용과 정답 포함
- `scripts/build_labels.py`: 실제 12건의 원문값·정규화값·근거를 하드코딩함
- `validation_baselines/`, `labels/validation/`, `validation_reports/`: 원시 모델
  응답·결합 추적·원문 검증 라벨·측정 결과를 포함할 수 있는 비공개 자산

위 파일은 삭제하거나 내용을 임의 변경하지 않고 로컬에 보존하며 `.gitignore`로
공개 업로드를 차단합니다. 실제 라벨의 경로 메타데이터만 현재 디렉터리 구조에
맞게 갱신합니다.

비공개 기준선·검증 라벨 도구는 프로젝트 내부의 정확한 역할 경로만 허용하고,
외부의 같은 이름 디렉터리·심볼릭 링크·경로 순회·기존 묶음 덮어쓰기를 거부합니다.
이는 코드로 확정 가능한 저장 경계와 무결성 보호만 다룹니다. 운영 업로드 AES-256
정책은 유지하며 개발용 공개 평가 자료의 모든 편입에 암호화 증거를 요구하지 않습니다.
이용 조건과 불필요한 개인정보·민감정보 제외를 확인하고 별도 보호 자료는 보호 조건을
충족한 뒤 편입합니다. AI 담당자 2명 접근 원칙과 실제 설정 확인 여부는 구분합니다.
평가·최종 제출 완료 후 보존 필요성을 재검토하며 이 문서가 설정 적용 증거는 아닙니다.

## D: 추가 확인 필요

- 검수·불일치 기록: 실제 원문·정답·개인 연락처를 포함할 수 있으므로
  기존 labels/ground_truth/ 내에서 비공개로 관리하고 공개 Git에 포함하지 않음
- 외부 기관 원문의 재배포: 각 출처의 최신 이용 조건과 라이선스를 별도로
  확인하기 전에는 공개 대상에 포함하지 않음

## 민감정보 검사 결과

- 실제 API 키, GitHub 토큰, OAuth 비밀값, 비밀번호, 개인 로컬 절대 경로는
  공개 후보에서 발견되지 않음
- 실제 원본과 근거 추출본에서 이메일·전화번호 형식이 발견되었으나 외부 기관
  문서의 공개 연락처 여부를 일괄 확정할 수 없어 해당 파일 전체를 비공개 유지함
- `.env` 실제 설정은 기존 규칙으로 제외되며 `.env.example`만 공개함
