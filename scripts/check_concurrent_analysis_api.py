import argparse
import json
import statistics
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import httpx

from check_live_analysis_api import validate_response


def request_analysis(path, base_url, barrier):
    job_id = f"concurrent-{uuid4().hex[:12]}"

    barrier.wait(timeout=30)

    now = datetime.now(timezone.utc)
    metadata = {
        "analysis_job_id": job_id,
        "attempt_id": "attempt-001",
        "requested_at": now.isoformat(),
        "result_schema_version": "1.0.0",
        "language": "ko",
        "timezone": "Asia/Seoul",
        "deadline_at": (
            now + timedelta(minutes=3)
        ).isoformat(),
    }

    started = time.perf_counter()

    try:
        with path.open("rb") as file:
            response = httpx.post(
                f"{base_url.rstrip('/')}/api/v1/analyze",
                files={
                    "file": (
                        path.name,
                        file,
                        "application/pdf",
                    )
                },
                data={"metadata": json.dumps(metadata)},
                timeout=190.0,
            )

        elapsed = time.perf_counter() - started

        if response.status_code != 200:
            return {
                "job_id": job_id,
                "status": "http_error",
                "http_status": response.status_code,
                "elapsed_sec": round(elapsed, 3),
                "contract_valid": False,
            }

        result = response.json()
        schema_valid = validate_response(result)
        context = result.get("request_context", {})
        execution = result.get("execution_metadata", {})

        context_valid = all(
            context.get(key) == metadata[key]
            for key in ("analysis_job_id", "attempt_id")
        )

        return {
            "job_id": job_id,
            "status": result.get("status"),
            "http_status": response.status_code,
            "elapsed_sec": round(elapsed, 3),
            "contract_valid": (
                schema_valid
                and context_valid
                and elapsed <= 180
            ),
            "ai_duration_ms": execution.get(
                "total_duration_ms"
            ),
            "gemini_calls": execution.get(
                "inference_call_count"
            ),
            "input_tokens": execution.get("input_tokens"),
            "usage_status": execution.get("usage_status"),
            "error_code": result.get("error", {}).get("code"),
        }

    except Exception as exc:
        return {
            "job_id": job_id,
            "status": "client_error",
            "elapsed_sec": round(
                time.perf_counter() - started, 3
            ),
            "contract_valid": False,
            "error_code": type(exc).__name__,
        }


def read_memory(pid):
    command = (
        f"$p = Get-Process -Id {pid} -ErrorAction Stop; "
        'Write-Output "$($p.WorkingSet64),'
        '$($p.PrivateMemorySize64)"'
    )

    output = subprocess.check_output(
        ["powershell.exe", "-NoProfile", "-Command", command],
        text=True,
        timeout=10,
    ).strip()

    working, private = map(int, output.split(","))

    return {
        "working_set_mb": round(working / 1048576, 2),
        "private_memory_mb": round(private / 1048576, 2),
    }


def monitor_memory(pid, stop, samples):
    while not stop.is_set():
        try:
            samples.append(read_memory(pid))
        except Exception as exc:
            print("Memory sampling error:", type(exc).__name__)

        stop.wait(0.5)


def run_batch(path, base_url, pid, concurrency):
    baseline = read_memory(pid)
    samples = [baseline]
    stop = threading.Event()

    monitor = threading.Thread(
        target=monitor_memory,
        args=(pid, stop, samples),
        daemon=True,
    )

    barrier = threading.Barrier(concurrency)
    monitor.start()
    started = time.perf_counter()

    try:
        with ThreadPoolExecutor(
            max_workers=concurrency
        ) as executor:
            futures = [
                executor.submit(
                    request_analysis,
                    path,
                    base_url,
                    barrier,
                )
                for _ in range(concurrency)
            ]

            results = [future.result() for future in futures]

        elapsed = time.perf_counter() - started

    finally:
        stop.set()
        monitor.join()

    samples.append(read_memory(pid))

    return {
        "concurrency": concurrency,
        "batch_duration_sec": round(elapsed, 3),
        "success_count": sum(
            r["status"] == "success" for r in results
        ),
        "contract_pass_count": sum(
            r["contract_valid"] for r in results
        ),
        "mean_response_sec": round(
            statistics.mean(
                r["elapsed_sec"] for r in results
            ), 3
        ),
        "max_response_sec": max(
            r["elapsed_sec"] for r in results
        ),
        "baseline_memory": baseline,
        "peak_working_set_mb": max(
            s["working_set_mb"] for s in samples
        ),
        "peak_private_memory_mb": max(
            s["private_memory_mb"] for s in samples
        ),
        "memory_sample_count": len(samples),
        "requests": results,
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("file")
    parser.add_argument("--pid", type=int, required=True)
    parser.add_argument(
        "--concurrency", type=int,
        choices=[1, 2, 3], required=True
    )
    parser.add_argument("--repeat", type=int, default=3)
    parser.add_argument(
        "--base-url", default="http://127.0.0.1:8001"
    )
    args = parser.parse_args()

    path = Path(args.file)

    if not path.is_file():
        raise FileNotFoundError(path)

    batches = []

    for index in range(args.repeat):
        print(
            f"\n===== C{args.concurrency} "
            f"RUN {index + 1} ====="
        )

        batch = run_batch(
            path,
            args.base_url,
            args.pid,
            args.concurrency,
        )

        batches.append(batch)
        print(json.dumps(batch, indent=2))

        if index + 1 < args.repeat:
            time.sleep(3)

    output = path.parent / (
        f"concurrency_{args.concurrency}_results.json"
    )

    output.write_text(
        json.dumps(batches, indent=2),
        encoding="utf-8",
    )

    print("\n===== SUMMARY =====")
    print("Total requests:", args.repeat * args.concurrency)
    print("Success:", sum(b["success_count"] for b in batches))
    print(
        "Contract pass:",
        sum(b["contract_pass_count"] for b in batches),
    )
    print(
        "Mean response sec:",
        round(statistics.mean(
            b["mean_response_sec"] for b in batches
        ), 3),
    )
    print(
        "Peak working set MB:",
        max(b["peak_working_set_mb"] for b in batches),
    )
    print(
        "Peak private memory MB:",
        max(b["peak_private_memory_mb"] for b in batches),
    )
    print("Saved:", output)


if __name__ == "__main__":
    main()
