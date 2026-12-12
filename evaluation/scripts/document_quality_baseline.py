"""Offline document diagnostics and scoring of adjudicated historical results."""

import argparse
import hashlib
import json
import time
import unicodedata
from pathlib import Path

from ai.gemini_input import serialize_gemini_input
from extraction.input_adapter import ExtractionInputConfig, adapt_extraction_input
from parser.document_parser import parse_document
from preprocessing.document_structure import build_common_document


def char_count(value):
    return len(json.dumps(value, ensure_ascii=False))


def canonical(text):
    return "".join(unicodedata.normalize("NFC", text).split())


def input_breakdown(data, *, compact=False):
    options = {"separators": (",", ":")} if compact else {}

    def size(value):
        return len(json.dumps(value, ensure_ascii=False, **options))

    paragraphs = data["paragraphs"]
    total = size(data)
    groups = {
        "paragraph_text_literals": sum(size(p["text"]) for p in paragraphs),
        "paragraph_locations": sum(size(p["source_location"]) for p in paragraphs if "source_location" in p),
        "date_candidates": size(data["date_candidates"]),
        "coverage": size(data.get("coverage")),
    }
    groups["paragraph_other_and_framing"] = (
        size(paragraphs) - groups["paragraph_text_literals"] - groups["paragraph_locations"]
    )
    groups["top_level_other_and_framing"] = total - sum(groups.values())
    return total, {
        key: {"chars": n, "percent": round(100 * n / total, 2)} for key, n in groups.items()
    }


def compare_gemini_input(data):
    full_wire = serialize_gemini_input(data, adapted=True, mode="full")
    compact_wire = serialize_gemini_input(data, adapted=True, mode="compact")
    full = json.loads(full_wire)
    compact = json.loads(compact_wire)

    def semantic_input(value):
        return {
            **value,
            **{
                key: [{k: v for k, v in row.items() if k != "source_location"} for row in value[key]]
                for key in ("paragraphs", "date_candidates")
            },
        }

    if full != data or semantic_input(full) != semantic_input(compact):
        raise ValueError("Gemini input changed text, references, date candidates, or coverage")
    full_size, full_parts = input_breakdown(full)
    compact_size, compact_parts = input_breakdown(compact, compact=True)
    if (full_size, compact_size) != (len(full_wire), len(compact_wire)):
        raise ValueError("Measured size differs from the transmitted JSON")
    return {
        "full_chars": full_size,
        "compact_chars": compact_size,
        "reduction_percent": round(100 * (full_size - compact_size) / full_size, 2),
        "full_breakdown": full_parts,
        "compact_breakdown": compact_parts,
        "same_text_references_date_values_and_coverage": True,
    }


def scan_metrics(source, gold, *, compare_input=False):
    started = time.perf_counter()
    parsed = parse_document(str(source))
    parse_ms = round((time.perf_counter() - started) * 1000, 2)
    result = parsed.get("result") or {}
    if parsed["status"] != "success":
        return {"status": parsed["status"], "parse_ms": parse_ms}
    pages = parsed.get("pages", [])
    blocks = result.get("blocks", []) or [block for page in pages for block in page["blocks"]]
    raw = [block["text"] for block in blocks]
    ocr = raw if parsed["file_type"] == "image" else [
        block["text"] for block in blocks if block.get("source") == "ocr"
    ]
    started = time.perf_counter()
    common = build_common_document(parsed)
    adapted = adapt_extraction_input(
        common, document_id="quality-baseline",
        config=ExtractionInputConfig(budget=100_000, measure=len, timezone_name="Asia/Seoul"),
    )
    data = adapted.document_input
    paragraphs = data["paragraphs"]
    model_text = [p["text"] for p in paragraphs]
    total, breakdown = input_breakdown(data)
    anchors = {}
    for field in gold.values():
        for unit in field["units"]:
            if "anchor" not in unit:
                continue
            anchor = canonical(unit["anchor"])
            found_raw = any(anchor in canonical(block) for block in raw)
            found_input = any(anchor in canonical(p) for p in model_text)
            anchors[unit["id"]] = {"parser": found_raw, "model_input": found_input}
    unprobed = [unit["id"] for field in gold.values() for unit in field["units"] if not unit.get("anchor")]
    return {
        "status": adapted.status, "parse_ms": parse_ms,
        "common_and_preprocessing_ms": round((time.perf_counter() - started) * 1000, 2),
        "parser_blocks": len(raw), "parser_text_chars": sum(map(len, raw)),
        "parser_json_chars": char_count(parsed),
        "ocr_blocks": len(ocr), "ocr_text_chars": sum(map(len, ocr)),
        "ocr_ms": result.get("ocr_duration_ms", sum(p.get("ocr_duration_ms", 0) for p in pages)),
        "ocr_pass_count": result.get("ocr_pass_count"),
        "model_paragraphs": len(paragraphs), "preprocessed_text_chars": sum(map(len, model_text)),
        "date_candidates": len(data["date_candidates"]), "model_json_chars": total,
        "model_json_breakdown": breakdown,
        "serialized_common_document_chars": char_count(common),
        "anchor_probes": anchors, "units_without_anchor_probe": unprobed,
        **({"gemini_input_comparison": compare_gemini_input(data)}
           if compare_input and adapted.status == "ready" else {}),
    }


def ratio(n, d):
    return round(n / d, 4) if d else None


def score(gold, history):
    """Use labeled semantic units, with explicit extra or contradicted predictions."""
    if history["status"] != "success":
        return {"status": history["status"]}
    fields = {}
    for name, field in gold.items():
        verdict = history["fields"].get(name)
        if verdict is None or field.get("review"):
            fields[name] = None
            continue
        expected = {unit["id"] for unit in field["units"]}
        hits = verdict.get("matched", [])
        if set(hits) - expected or len(set(hits)) != len(hits) or verdict["fp"] < 0:
            raise ValueError(f"Invalid manual adjudication for {name}")
        tp, fp, fn = len(hits), verdict["fp"], len(expected) - len(hits)
        fields[name] = {
            "tp": tp, "fp": fp, "fn": fn, "exact": not (fp or fn),
            "missing_units": sorted(expected - set(hits)),
            "precision": ratio(tp, tp + fp), "recall": ratio(tp, tp + fn),
            "f1": ratio(2 * tp, 2 * tp + fp + fn),
        }
    measured = [field for field in fields.values() if field is not None]
    tp, fp, fn = (sum(f[key] for f in measured) for key in ("tp", "fp", "fn"))
    dates = [fields[n] for n in ("periods", "final_deadlines") if gold[n]["units"] and fields[n] is not None]
    evidence = history.get("source_agreement")
    return {
        "status": "success", "fields": fields,
        "field_accuracy": ratio(sum(f["exact"] for f in measured), len(measured)),
        "scored_fields": len(measured), "precision": ratio(tp, tp + fp), "recall": ratio(tp, tp + fn),
        "tp": tp, "fp": fp, "fn": fn,
        "f1": ratio(2 * tp, 2 * tp + fp + fn),
        "critical_date_accuracy": ratio(sum(f["exact"] for f in dates), len(dates)),
        "critical_date_fields": len(dates),
        "source_agreement_rate": ratio(*evidence) if evidence is not None else None,
        "source_agreement_counts": evidence,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--sample-root", required=True, type=Path)
    parser.add_argument("--compare-gemini-input", action="store_true")
    args = parser.parse_args()
    manifest = json.loads(args.manifest.read_text(encoding="utf-8-sig"))
    reports = {}
    for case in manifest["cases"]:
        source = args.sample_root / case["path"]
        digest = hashlib.sha256(source.read_bytes()).hexdigest()
        if digest != case["sha256"]:
            raise ValueError(f"Fixture hash mismatch: {case['id']}")
        reports[case["id"]] = {
            "sha256": digest,
            "offline": scan_metrics(source, case["gold"], compare_input=args.compare_gemini_input),
            "historical": [
                {"job_id": row["job_id"], **score(case["gold"], row)}
                for row in case["history"]
            ],
        }
    print(json.dumps({"manifest_version": manifest["version"], "reports": reports},
                     ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
