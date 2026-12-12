"""파서 문자열을 수정하지 않고 확보된 구조와 위치만 연결한다."""

from copy import deepcopy
import math
import re


def _position(**values):
    position = dict.fromkeys((
        "surface_id", "page", "section", "paragraph_index", "table_index",
        "cell", "region", "note",
    ))
    position.update(values)
    return position


def _region(box, surface):
    if surface is None or not isinstance(box, (list, tuple)) or len(box) != 4:
        return None
    if not all(type(v) in (int, float) and math.isfinite(v) for v in box):
        return None
    x0, y0, x1, y1 = box
    if not (0 <= x0 < x1 <= surface["width"] and
            0 <= y0 < y1 <= surface["height"]):
        return None
    return {"x": x0, "y": y0, "width": x1 - x0, "height": y1 - y0}


def _address(grid):
    def column_name(number):
        name = ""
        number += 1
        while number:
            number, remainder = divmod(number - 1, 26)
            name = chr(65 + remainder) + name
        return name
    row, column = grid["row"], grid["column"]
    start = f"{column_name(column)}{row + 1}"
    end = (f"{column_name(column + grid['column_span'] - 1)}"
           f"{row + grid['row_span']}")
    return start if start == end else f"{start}:{end}"


def _warning_source_refs(page_index, part, warning):
    """경고가 가리키는 파서 페이지·블록 참조를 확인 가능한 범위에서 만든다."""
    if isinstance(warning.get("source_refs"), list):
        refs = [ref for ref in warning["source_refs"]
                if isinstance(ref, str) and ref]
        if refs:
            return refs

    if isinstance(warning.get("source_ref"), str) and warning["source_ref"]:
        return [warning["source_ref"]]

    blocks = part.get("blocks", [])
    refs = []
    for text_key, source in (("native_text", "native"), ("ocr_text", "ocr")):
        text = warning.get(text_key)
        if not isinstance(text, str):
            continue
        matches = [index for index, block in enumerate(blocks)
                   if block.get("source") == source and
                   block.get("text") == text]
        # 같은 문자열이 여러 번 있으면 어느 블록인지 추측하지 않는다.
        if len(matches) == 1:
            refs.append(f"pages[{page_index}].blocks[{matches[0]}]")

    return refs or [f"pages[{page_index}]"]


def _common_ocr_warnings(pages):
    """PDF 페이지 경고를 원문 페이지와 파서 참조에 연결해 깊은 복사한다."""
    warnings = []
    for page_index, part in enumerate(pages):
        raw_warnings = part.get("ocr_warnings", [])
        if not isinstance(raw_warnings, list):
            continue
        page = part.get("page") if type(part.get("page")) is int else None
        for raw_warning in raw_warnings:
            if not isinstance(raw_warning, dict):
                # 현재 PDF 파서는 객체만 내보내지만, 알 수 없는 경고도 버리지 않는다.
                warnings.append(deepcopy(raw_warning))
                continue
            warning = deepcopy(raw_warning)
            warning.setdefault("page", page)
            warning["source_refs"] = _warning_source_refs(
                page_index, part, raw_warning)
            warnings.append(warning)
    return warnings


def build_common_document(parsed: dict) -> dict:
    """parse_document 성공값을 공통 객체로, 실패값을 변경 없이 복사한다.

    반환 객체는 입력과 가변 객체를 공유하지 않는다. 전체 원문은 메모리에서만
    사용하며 저장·로깅·최종 분석 응답으로의 투영은 이 함수의 책임이 아니다.
    """
    if parsed.get("status") == "failure":
        return deepcopy(parsed)
    if parsed.get("status") != "success":
        raise ValueError("파서 성공 또는 실패 응답이 필요합니다.")
    file_type = parsed.get("file_type")
    if file_type not in {"pdf", "image", "docx", "hwp"}:
        raise ValueError("지원하지 않는 파서 형식입니다.")
    output = {"document_structure_version": "0.1.0", "file_type": file_type,
              "order_status": "unknown", "surfaces": [], "elements": []}
    if file_type == "pdf":
        ocr_warnings = _common_ocr_warnings(parsed.get("pages", []))
        if ocr_warnings:
            output["ocr_warnings"] = ocr_warnings

    def add(ref, text, position, method="text", kind="paragraph",
            parent=None, heading=None, grid=None):
        element = {"element_id": f"element_{len(output['elements'])}",
                   "source_ref": ref, "parent_id": parent, "kind": kind,
                   "text": text, "heading_level": heading, "grid": deepcopy(grid),
                   "source_spans": [{
                       "text_range": None if text is None else
                       {"start": 0, "end": len(text)},
                       "extraction_method": method, "position": position,
                   }]}
        output["elements"].append(element)
        return element["element_id"]

    if file_type in {"pdf", "image"}:
        parts = parsed["pages"] if file_type == "pdf" else [parsed["result"]]
        if file_type == "image" and parts[0].get("ocr_warnings"):
            output["ocr_warnings"] = _common_ocr_warnings(parts)
        for index, part in enumerate(parts):
            page = part.get("page") if file_type == "pdf" else None
            if type(page) is not int or page < 1:
                page = None
            coords = part.get("coordinate_system", {})
            expected = ("point", "unrotated_page") if file_type == "pdf" else (
                "pixel", "original_image")
            surface = None
            if ((coords.get("unit"), coords.get("space")) == expected
                    and (file_type == "image" or page is not None)
                    and all(type(coords.get(key)) in (int, float) and
                            math.isfinite(coords[key]) and coords[key] > 0
                            for key in ("width", "height"))):
                surface = {"surface_id": f"surface_{index}",
                           "kind": "page" if file_type == "pdf" else "image",
                           "page": page, "width": coords["width"],
                           "height": coords["height"], "unit": coords["unit"]}
                if part.get("display_orientation_verified") is True:
                    surface["display_orientation_verified"] = True
                output["surfaces"].append(surface)
            prefix = f"pages[{index}]" if file_type == "pdf" else "result"
            blocks = part.get("blocks", [])
            if not blocks and isinstance(part.get("text"), str):
                blocks = [{"text": part["text"]}]
                prefix += ".text_fallback"
            for number, block in enumerate(blocks):
                region = _region(block.get("bbox"), surface)
                method = "ocr" if file_type == "image" else {
                    "native": "text", "ocr": "ocr"}.get(block.get("source"), "unknown")
                note = "문단 번호·제목·표 구조와 읽기 순서는 미확인이다."
                if region is None:
                    note += " 좌표계 또는 영역이 미확인/범위 밖이므로 영역을 사용하지 않는다."
                add(f"{prefix}.blocks[{number}]", block["text"], _position(
                    page=page, surface_id=surface["surface_id"] if region else None,
                    region=region, note=note), method)
    elif file_type == "docx" and "structure_nodes" in parsed["result"]:
        output["order_status"] = "reported"
        ids = {}
        cell_addresses = {}
        for node in parsed["result"]["structure_nodes"]:
            parent = node["parent_ref"]
            if parent is not None and parent not in ids:
                raise ValueError("DOCX 부모 노드는 자식보다 먼저 있어야 합니다.")
            grid = node.get("grid")
            note = "페이지 미확보. 문단·표 번호는 문서 안 XML 순회 기준 0 기반이다."
            if node["kind"] == "cell" and grid is None:
                note += " 표 격자·병합을 확인할 수 없다."
            cell_address = _address(grid) if grid else None
            if node["kind"] in {"paragraph", "heading"}:
                cell_address = cell_addresses.get(parent)
            elif node["kind"] == "cell":
                cell_addresses[node["ref"]] = cell_address
            ids[node["ref"]] = add(
                f"result.structure_nodes/{node['ref']}", node["text"],
                _position(section=node.get("section"),
                          paragraph_index=node.get("paragraph_index"),
                          table_index=node.get("table_index"),
                          cell=cell_address, note=note),
                kind=node["kind"], parent=ids.get(parent),
                heading=node.get("heading_level"), grid=grid)
    else:
        result = parsed["result"]
        blocks = result.get("blocks", [])
        if not blocks and isinstance(result.get("text"), str):
            blocks = [{"text": result["text"]}]
        for index, block in enumerate(blocks):
            position = _position(note="페이지·구조·읽기 순서는 미확인이다.")
            location = block.get("location", "")
            if file_type == "hwp":
                match = re.fullmatch(r"(Section\d+)/paragraph_([1-9]\d*)", location)
                if match:
                    position.update(section=match[1], paragraph_index=int(match[2]) - 1)
                    position["note"] += " 문단 번호는 절 안 텍스트 레코드 기준 0 기반이다."
                if "table_index" in block:
                    grid = block.get("grid")
                    position.update(table_index=block["table_index"], cell=_address(grid) if grid else None)
                    position["note"] = "페이지 미확보. 표·셀 위치 및 절 안 문단 번호를 본문 레코드에서 확인했다."
            else:
                match = re.fullmatch(r"paragraph_([1-9]\d*)", location)
                if match:
                    position["paragraph_index"] = int(match[1]) - 1
                    position["note"] += " 문단 번호는 문서 본문 최상위 문단 기준 0 기반이다."
                if block.get("type") == "table_row":
                    position["note"] += " 평탄화된 행에서 표·셀을 추정하지 않는다."
            add(f"result.blocks[{index}]", block["text"], position)
    return output
