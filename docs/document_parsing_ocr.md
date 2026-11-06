# 문서 파싱 및 OCR 모듈 구현 현황

## 1. 작업 목적

사용자가 업로드한 PDF, 이미지, DOCX, HWP 파일에서 텍스트를 추출하고, 가능한 범위에서 원문 위치 정보를 보존한다.

추출된 텍스트는 이후 NLP 전처리 및 Gemini 기반 실행사항 추출 파이프라인에 전달할 예정이다.

## 2. 파일 형식별 처리 방식

| 파일 형식 | 처리 도구 | 구현 상태 |
|---|---|---|
| 일반 PDF | PyMuPDF | 기본 추출 완료 |
| 스캔 PDF | PyMuPDF + Tesseract OCR | 기본 추출 완료 |
| PNG/JPG/JPEG | Pillow + Tesseract OCR | 기본 추출 완료 |
| DOCX | python-docx | 문단·표 추출 완료 |
| HWP | olefile + zlib | HWP 5.x 기본 본문 추출 완료 |
| HWPX | 미정 | 미지원 |
| TXT 및 기타 | 없음 | 미지원 |

스캔 PDF는 텍스트 블록이 없는 페이지에 OCR을 적용한다.

## 3. 주요 코드

- `parser/pdf_parser.py`: PDF 텍스트 추출 및 스캔 페이지 OCR
- `parser/image_ocr.py`: 이미지 한글·영문 OCR
- `parser/docx_parser.py`: DOCX 문단·표 추출
- `parser/hwp_parser.py`: HWP 본문 섹션·문단 추출
- `parser/document_parser.py`: 파일 형식 분기 및 기본 오류 처리

공통 진입점은 `parse_document(file_path)`이다.

## 4. 실행 환경

- Python 3.12
- `requirements.txt`의 Python 의존성 설치
- Windows Tesseract OCR 별도 설치
- Tesseract 한국어(`kor`) 및 영어(`eng`) 언어 데이터 필요

설치 명령어:

```powershell
python -m pip install -r requirements.txt
```

현재 이미지 OCR 모듈은 Windows Tesseract 설치 경로를 사용하므로 다른 운영체제에서는 경로 설정을 수정해야 한다.

## 5. 실행 방법

프로젝트 루트에서 다음 명령어를 실행한다.

```powershell
python -c "from parser.document_parser import parse_document; r=parse_document('samples/test.pdf'); print(r)"
```

테스트 파일은 로컬에 별도로 준비해야 하며, 실제 원본 문서는 Git 저장소에 포함하지 않는다.

## 6. 통합 테스트 결과

| 테스트 | 결과 |
|---|---|
| 일반 PDF | success |
| 스캔 PDF | success |
| PNG 이미지 | success |
| DOCX | success |
| HWP | success |
| 손상된 PDF | PARSING_FAILED |
| 손상된 DOCX | PARSING_FAILED |
| 암호화 PDF | PARSING_FAILED |
| 미지원 TXT | UNSUPPORTED_FILE_TYPE |

총 9개 기본 실행 테스트에서 예상 결과를 확인했다.

## 7. 현재 한계 및 후속 작업

- OCR에서 일부 한글 띄어쓰기와 문장 구조가 부정확할 수 있다.
- PDF에 이미지와 텍스트가 섞여 있는 경우 OCR 적용 기준을 개선해야 한다.
- DOCX의 표 위치 식별자와 복잡한 문서 구조 처리를 보완해야 한다.
- HWP 특수 제어 코드·표·본문 누락 여부에 대한 추가 검증이 필요하다.
- HWPX 지원 여부는 별도 협의가 필요하다.
- 암호화 파일과 손상 파일의 오류 원인을 더 구체적으로 구분할 필요가 있다.
- 파일 크기 제한(25MB), 실제 파일 형식 검사, 실행 시간 제한 등은 추가 구현이 필요하다.
- 현재 파서의 성공·실패 결과는 내부 테스트용이며, 최종 AI 결과 JSON Schema와 직접 호환되지 않는다.

## 8. 다음 작업과의 연계

파싱 결과를 NLP 전처리 및 문서 구조화 모듈에 전달하고, 이후 Gemini 추출 결과의 근거 위치 정보와 연결한다.

최종 성공·실패 응답은 기존 AI 입출력 계약을 준수하도록 통합 단계에서 변환한다.