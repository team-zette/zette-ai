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

현재 테스트 코드는 Python 기본 라이브러리만 사용합니다.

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

### 7. 주요 파일

- `main.py`: 테스트 실행 코드
- `samples/sample.txt`: 가상 테스트 문서
- `requirements.txt`: Python 패키지 목록
- `.env.example`: 환경변수 예시
