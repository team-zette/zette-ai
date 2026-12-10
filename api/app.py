from fastapi import FastAPI, File, Form, UploadFile, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from api.schemas import AnalysisMetadata
from api.service import analyze_uploaded_file, FileInputError

from ai.gemini_extractor import load_system_prompt
from extraction import ExtractionInputConfig, PreprocessingMode


app = FastAPI(
    title="Zette AI API",
    description="Zette 문서 분석 내부 API",
    version="0.1.1",
)


def reject_request(message: str, status_code: int = 400):
    return JSONResponse(
        status_code=status_code,
        content={
            "code": "REQUEST_REJECTED",
            "message": message,
        },
    )


@app.exception_handler(RequestValidationError)
async def request_validation_handler(
    request: Request,
    exc: RequestValidationError,
):
    return reject_request("필수 요청 정보가 누락되었거나 올바르지 않습니다.")


@app.get("/health")
def health_check():
    return {"status": "ok"}


@app.post("/api/v1/analyze")
async def analyze(
    file: UploadFile = File(...),
    metadata: str = Form(...),
):
    try:
        if not file.filename or not file.filename.strip():
            return reject_request("원본 파일명이 필요합니다.")

        try:
            request_metadata = AnalysisMetadata.model_validate_json(
                metadata
            )
        except ValidationError:
            return reject_request("metadata 형식이 올바르지 않습니다.")

        system_instruction = load_system_prompt()

        input_config = ExtractionInputConfig(
            preprocessing_mode=PreprocessingMode.ON,
            budget=100_000,
            measure=len,
            timezone_name=request_metadata.timezone,
            partial_coverage_contract_enabled=False,
        )

        result = await analyze_uploaded_file(
            file=file,
            metadata=request_metadata,
            system_instruction=system_instruction,
            input_config=input_config,
        )

        return JSONResponse(
            status_code=200,
            content=result,
        )

    except FileInputError as exc:
        return reject_request(str(exc))

    except Exception:
        return JSONResponse(
            status_code=500,
            content={
                "code": "INTERNAL_ERROR",
                "message": "AI 서비스 내부 오류가 발생했습니다.",
            },
        )

    finally:
        await file.close()