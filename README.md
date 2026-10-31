# zette-ai
제때(Zette) AI — 공공문서 실행사항 추출·일정 관리 서비스


## AI 개발 환경 설정

### 1. Python 버전
- Python 3.12.1

### 2. 가상환경 생성

```powershell
python -m venv .venv
```

### 3. 가상환경 활성화 (Windows PowerShell)

```powershell
.\.venv\Scripts\Activate.ps1
```

### 4. 패키지 설치

```powershell
python -m pip install -r requirements.txt
```

기본 테스트 코드는 Python 표준 라이브러리를 사용하며, 평가 검증에는
`requirements.txt`의 `jsonschema` 패키지가 필요합니다.

### 5. 환경변수 설정

`.env.example`을 복사하여 `.env` 파일을 생성합니다.

```powershell
Copy-Item .env.example .env
```

실제 API 키는 `.env`에만 입력합니다.

### 6. 테스트 실행

```powershell
python main.py
```

정상 실행 시 `status: success`가 포함된 JSON이 출력됩니다.

## macOS 환경 설정

기존 Windows PowerShell 절차와 동일한 프로젝트 루트에서 실행합니다.

```bash
python3 --version
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
cp .env.example .env
python main.py
```

## 평가 기능

`evaluation/`은 JSON Schema v1.0.0, 공개 합성 예시, 공통 검증 코드와
비공개 실제 데이터셋용 검증기를 관리합니다. 데이터 배치와 공개·비공개
정책은 [`evaluation/README.md`](evaluation/README.md)를 참고하세요.

공개 합성 예시는 원본 문서 없이 검증할 수 있습니다.

```bash
python evaluation/validators/validate_examples.py
```

실제 데이터셋 검증에는 Git에서 제외된 원본 12건과 정답 라벨 12건이
필요합니다.

```bash
python evaluation/validators/validate_dataset.py
```

## AI 모듈 계약

백엔드와 AI 모듈의 책임 경계, 동기·비동기 연동안, 후속 협의 항목은
[`docs/ai_module_contract.md`](docs/ai_module_contract.md)에 정리되어 있습니다.
성공 결과의 상세 구조와 예시는
[`docs/success_result_contract.md`](docs/success_result_contract.md)를 참고하세요.
실패 오류군, 재시도·재업로드 신호와 예시는
[`docs/failure_result_contract.md`](docs/failure_result_contract.md)를 참고하세요.
확정된 계약 인덱스와 검증 결과는
[`docs/contract_v0.1.md`](docs/contract_v0.1.md)에 정리되어 있습니다.

### 7. 주요 파일

- `main.py`: 테스트 실행 코드
- `samples/sample.txt`: 가상 테스트 문서
- `requirements.txt`: Python 패키지 목록
- `.env.example`: 환경변수 예시
- `evaluation/`: 문서 정보 추출 평가 스키마와 검증 도구
- `docs/ai_module_contract.md`: AI 모듈 입출력 범위와 책임 경계 초안
- `docs/success_result_contract.md`: 성공 결과·근거·실행 메타데이터 계약
- `docs/failure_result_contract.md`: 실패·오류·예외와 후속 판단 신호 계약
- `docs/contract_v0.1.md`: 입출력 계약 `v0.1` 인덱스와 최종 검증 결과
