from pathlib import Path
import json

# 현재 프로젝트 폴더 위치
BASE_DIR = Path(__file__).resolve().parent

# 테스트 문서 경로
file_path = BASE_DIR / "samples" / "sample.txt"

# 문서 읽기
text = file_path.read_text(encoding="utf-8")

# 임시 테스트 응답 생성
result = {
    "status": "success",
    "filename": file_path.name,
    "text": text
}

# 결과 출력
print(json.dumps(result, ensure_ascii=False, indent=2))
