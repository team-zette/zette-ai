from pathlib import Path
from zipfile import BadZipFile

from docx import Document
from docx.opc.constants import RELATIONSHIP_TYPE as RT
from docx.opc.exceptions import PackageNotFoundError
from docx.oxml.ns import qn
from lxml import etree

from parser.errors import ParserError


_TEXTBOX = qn("w:txbxContent")
_ALTERNATE = "{http://schemas.openxmlformats.org/markup-compatibility/2006}AlternateContent"
_SDT = qn("w:sdt")
_SDT_CONTENT = qn("w:sdtContent")
_HIDDEN = {_ALTERNATE, qn("w:del"), qn("w:moveFrom")}


def _children(container):
    """Traverse the displayed contents of block-level content controls."""
    for child in container:
        if child.tag == _SDT:
            content = child.find(_SDT_CONTENT)
            if content is not None:
                yield from _children(content)
        else:
            yield child


def _visible_nodes(container, *, stop):
    pending = list(reversed(container))
    while pending:
        node = pending.pop()
        if node.tag in _HIDDEN:
            # Skip revision deletions and unselected compatibility branches.
            continue
        if node.tag == _SDT:
            content = node.find(_SDT_CONTENT)
            if content is not None:
                pending.extend(reversed(content))
            continue
        yield node
        if node.tag != stop:
            pending.extend(reversed(node))


def _paragraph_content(container):
    """Visit textboxes at their XML anchor, without merging their lines into host text."""
    for child in _children(container):
        yield child
        if child.tag != qn("w:p"):
            continue
        for node in _visible_nodes(child, stop=_TEXTBOX):
            if node.tag == _TEXTBOX:
                yield from _paragraph_content(node)


def _story_parts(document):
    """Read each explicitly referenced internal part once, including across sections."""
    part = document.part
    yield None, document.element.body
    seen = set()
    reference_types = {qn("w:headerReference"): ("header", RT.HEADER),
                       qn("w:footerReference"): ("footer", RT.FOOTER)}
    roots = {"header": qn("w:hdr"), "footer": qn("w:ftr")}
    for properties in document.element.body.xpath("./w:sectPr | ./w:p/w:pPr/w:sectPr"):
        for reference in properties:
            if reference.tag not in reference_types:
                continue
            kind, relationship_type = reference_types[reference.tag]
            rel = part.rels.get(reference.get(qn("r:id")))
            if rel is None or rel.is_external or rel.reltype != relationship_type:
                continue
            target = rel.target_part
            if target.partname in seen or getattr(getattr(target, "element", None), "tag", None) != roots[kind]:
                continue
            seen.add(target.partname)
            yield str(target.partname), target.element


def _get_text(paragraph, *, strip: bool = True) -> str:
    """w:p 요소에서 텍스트를 추출하고 탭과 줄바꿈을 유지한다."""
    parts = []
    for node in _visible_nodes(paragraph, stop=_TEXTBOX):
        if node.tag == qn("w:t"):
            parts.append(node.text or "")
        elif (
            node.tag == qn("w:tab")
            and node.getparent() is not None
            and node.getparent().tag == qn("w:r")
        ):
            parts.append("\t")
        elif node.tag == qn("w:br"):
            parts.append("\n")
    text = "".join(parts)
    return text.strip() if strip else text


def _extract_row(row, location_prefix: str, row_index: int, blocks: list) -> None:
    """행 안의 문단과 중첩 표를 실제 작성 순서대로 추출한다."""
    base = f"{location_prefix}_row_{row_index}"
    segment = []
    emitted = 0

    def flush() -> None:
        nonlocal emitted
        if any(segment):
            location = base if emitted == 0 else f"{base}_cont_{emitted}"
            blocks.append({
                "type": "table_row",
                "text": " | ".join(segment),
                "location": location,
            })
            emitted += 1
        segment.clear()

    for cell_index, cell in enumerate((node for node in _children(row) if node.tag == qn("w:tc")), start=1):
        texts = []
        nested_count = 0
        for child in _paragraph_content(cell):
            if child.tag == qn("w:p"):
                text = _get_text(child)
                if text:
                    texts.append(text)
            elif child.tag == qn("w:tbl"):
                nested_count += 1
                segment.append(" ".join(texts))
                texts = []
                flush()
                _extract_table(
                    child,
                    f"{base}_cell_{cell_index}_table_{nested_count}",
                    blocks,
                )
        if texts or nested_count == 0:
            segment.append(" ".join(texts))
    flush()


def _extract_table(table, location_prefix: str, blocks: list) -> None:
    """표의 행을 순서대로 처리하고 중첩 표는 재귀적으로 추출한다."""
    for row_index, row in enumerate((node for node in _children(table) if node.tag == qn("w:tr")), start=1):
        _extract_row(row, location_prefix, row_index, blocks)


def extract_docx_text(file_path: str) -> dict:
    """DOCX에서 문단과 표의 텍스트를 원문 순서대로 추출한다."""
    path = Path(file_path)
    if not path.is_file():
        raise FileNotFoundError(f"파일을 찾을 수 없습니다: {file_path}")
    if path.suffix.lower() != ".docx":
        raise ParserError("DOCX 파일만 지원합니다.")

    try:
        document = Document(str(path))
    except (
        PackageNotFoundError,
        BadZipFile,
        KeyError,
        etree.XMLSyntaxError,
    ) as exc:
        raise ParserError(
            "DOCX 파일이 손상되었거나 읽을 수 없습니다.",
            reason="CORRUPTED_FILE",
        ) from exc
    except OSError as exc:
        raise ParserError(
            "DOCX 파일을 읽을 수 없습니다.",
            reason="FILE_READ_ERROR",
        ) from exc

    stories = list(_story_parts(document))
    blocks = []
    for section, root in stories:
        _extract_blocks(root, section, blocks)
    return {
        "text": "\n".join(block["text"] for block in blocks),
        "blocks": blocks,
        "structure_nodes": _structure_nodes(document, stories),
    }


def _extract_blocks(root, section, blocks):
    paragraph_index = 0
    table_index = 0
    prefix = "" if section is None else f"{section}/"
    for element in _paragraph_content(root):
        if element.tag == qn("w:p"):
            paragraph_index += 1
            text = _get_text(element)
            if text:
                blocks.append({
                    "type": "paragraph",
                    "text": text,
                    "location": f"{prefix}paragraph_{paragraph_index}",
                })
        elif element.tag == qn("w:tbl"):
            table_index += 1
            _extract_table(element, f"{prefix}table_{table_index}", blocks)



def _outline_level(paragraph, document):
    """직접 속성 또는 스타일 상속으로 확인된 개요 수준만 사용한다."""
    from docx.text.paragraph import Paragraph

    properties = [paragraph.find(qn("w:pPr"))]
    style = Paragraph(paragraph, document).style
    seen = set()
    while style is not None and style.style_id not in seen:
        seen.add(style.style_id)
        properties.append(style.element.find(qn("w:pPr")))
        style = style.base_style
    for prop in properties:
        level = None if prop is None else prop.find(qn("w:outlineLvl"))
        if level is not None:
            value = level.get(qn("w:val"), "")
            return int(value) + 1 if value in {str(i) for i in range(9)} else None
    return None


def _has_cell_content(cell):
    return any(
        child.tag == qn("w:tbl") or
        (child.tag == qn("w:p") and _get_text(child, strip=False))
        for child in _paragraph_content(cell)
    )


def _table_cells(table):
    """XML 격자·병합을 확인한다. 불완전한 표는 텍스트를 남기고 격자를 낮춘다."""
    entries = []
    active = {}
    valid = True
    grid = table.find(qn("w:tblGrid"))
    columns = 0 if grid is None else len(grid.findall(qn("w:gridCol")))
    def integer(node, default):
        nonlocal valid
        if node is None:
            return default
        try:
            return int(node.get(qn("w:val")))
        except (TypeError, ValueError):
            valid = False
            return default

    for row_index, row in enumerate((node for node in _children(table) if node.tag == qn("w:tr"))):
        before = row.find(qn("w:trPr") + "/" + qn("w:gridBefore"))
        after = row.find(qn("w:trPr") + "/" + qn("w:gridAfter"))
        column = integer(before, 0)
        next_active = {}
        for cell in (node for node in _children(row) if node.tag == qn("w:tc")):
            span = cell.find(qn("w:tcPr") + "/" + qn("w:gridSpan"))
            width = integer(span, 1)
            merge = cell.find(qn("w:tcPr") + "/" + qn("w:vMerge"))
            horizontal = cell.find(qn("w:tcPr") + "/" + qn("w:hMerge"))
            key = (column, width)
            entry = {"xml": cell, "grid": {
                "row": row_index, "column": column,
                "row_span": 1, "column_span": width,
            }, "covered": False}
            entries.append(entry)
            if width < 1 or column < 0 or horizontal is not None:
                valid = False
            if merge is not None:
                value = merge.get(qn("w:val"), "continue")
                if value == "restart":
                    next_active[key] = entry
                elif value == "continue" and key in active:
                    # 실제 내용이 있는 continuation은 병합으로 숨기지 않는다.
                    if _has_cell_content(cell):
                        valid = False
                    else:
                        anchor = active[key]
                        anchor["grid"]["row_span"] += 1
                        entry["covered"] = True
                        next_active[key] = anchor
                else:
                    valid = False
            column += width
        omitted = integer(after, 0)
        if columns == 0 or omitted < 0 or column + omitted != columns:
            valid = False
        active = next_active
    if not valid:
        for entry in entries:
            entry["grid"] = None
            entry["covered"] = False
    return [entry for entry in entries if not entry["covered"]]


def _structure_nodes(document, stories) -> list[dict]:
    nodes = []
    paragraph_numbers = {node: index for index, node in enumerate(
        (p for _, root in stories for p in root.iter(qn("w:p"))))}
    table_numbers = {node: index for index, node in enumerate(
        (t for _, root in stories for t in root.iter(qn("w:tbl"))))}

    def add(kind, parent, text=None, **metadata):
        node = {"ref": f"node_{len(nodes)}", "parent_ref": parent,
                "kind": kind, "text": text, **metadata}
        nodes.append(node)
        return node

    def walk(container, section, parent=None, table_number=None):
        for child in _paragraph_content(container):
            if child.tag == qn("w:p"):
                level = _outline_level(child, document)
                add("heading" if level else "paragraph", parent,
                    _get_text(child, strip=False), heading_level=level,
                    paragraph_index=paragraph_numbers[child], table_index=table_number,
                    section=section)
            elif child.tag == qn("w:tbl"):
                number = table_numbers[child]
                table = add("table", parent, table_index=number, section=section)
                for entry in _table_cells(child):
                    cell = entry["xml"]
                    empty = not _has_cell_content(cell)
                    node = add("cell", table["ref"], "" if empty else None,
                               table_index=number, grid=entry["grid"], section=section)
                    if not empty:
                        walk(cell, section, node["ref"], number)
    for section, root in stories:
        walk(root, section)
    return nodes
