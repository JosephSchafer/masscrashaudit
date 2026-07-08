"""Build tiny synthetic dispatch-log PDFs for edge cases the real fixtures lack.

These PDFs are hand-assembled (no external PDF library) so their extracted text
layer is deterministic: each authored line comes back from ``extract_text()`` as
its own line, in order. That lets us fixture the cases the three real Scituate
PDFs happen not to contain:

  - a bare ``M V A -`` entry (subtype -> 'Unspecified'),
  - an MVA whose location line falls on the NEXT page, with a page footer and a
    repeated header interleaved in between,
  - a bare ``Location:`` label,
  - an image-only PDF (a page with zero text objects) -> 'unparseable'.

Kept in ``tests/fixtures/`` and committed so re-runs are byte-stable.
"""
from __future__ import annotations

import io
from pathlib import Path


def _esc(text: str) -> str:
    return text.replace("\\", r"\\").replace("(", r"\(").replace(")", r"\)")


def _content_stream(lines: list[str]) -> bytes:
    """A text-showing content stream: one authored line per PDF text line."""
    parts = ["BT", "/F1 10 Tf", "12 TL", "1 0 0 1 40 760 Tm"]
    for index, line in enumerate(lines):
        if index == 0:
            parts.append(f"({_esc(line)}) Tj")
        else:
            parts.append(f"T* ({_esc(line)}) Tj")
    parts.append("ET")
    return "\n".join(parts).encode("latin-1")


def build_pdf(pages: list[list[str]]) -> bytes:
    """Assemble a minimal multi-page PDF from ``pages`` (each a list of lines).

    A page with an empty line list renders no text objects -- an 'image-only'
    stand-in that ``extract_text()`` returns empty for.
    """
    obj_num = 4  # 1 catalog, 2 pages, 3 font
    page_obj_nums: list[int] = []
    content_streams: dict[int, bytes] = {}
    page_content: dict[int, int] = {}

    for lines in pages:
        content_num = obj_num
        obj_num += 1
        page_num = obj_num
        obj_num += 1
        content_streams[content_num] = _content_stream(lines) if lines else b""
        page_content[page_num] = content_num
        page_obj_nums.append(page_num)

    out = io.BytesIO()
    out.write(b"%PDF-1.6\n")
    offsets: dict[int, int] = {}

    def write_obj(num: int, body: bytes) -> None:
        offsets[num] = out.tell()
        out.write(f"{num} 0 obj\n".encode())
        out.write(body)
        out.write(b"\nendobj\n")

    write_obj(1, b"<< /Type /Catalog /Pages 2 0 R >>")
    kids = " ".join(f"{num} 0 R" for num in page_obj_nums)
    write_obj(2, f"<< /Type /Pages /Count {len(page_obj_nums)} /Kids [{kids}] >>".encode())
    write_obj(3, b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    for page_num, content_num in page_content.items():
        write_obj(
            page_num,
            (
                "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
                "/Resources << /Font << /F1 3 0 R >> >> "
                f"/Contents {content_num} 0 R >>"
            ).encode(),
        )
    for content_num, stream in content_streams.items():
        write_obj(
            content_num,
            f"<< /Length {len(stream)} >>\nstream\n".encode() + stream + b"\nendstream",
        )

    xref_pos = out.tell()
    size = obj_num
    out.write(f"xref\n0 {size}\n".encode())
    out.write(b"0000000000 65535 f \n")
    for num in range(1, size):
        out.write(f"{offsets.get(num, 0):010d} 00000 n \n".encode())
    out.write(
        f"trailer\n<< /Size {size} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode()
    )
    return out.getvalue()


def write_pdf(path: Path, pages: list[list[str]]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(build_pdf(pages))
    return path


# ---------------------------------------------------------------- fixture specs

_HEADER = "  Dispatch Log  From: 05/01/2024  Thru: 05/07/2024     0000 - 2359    Printed: 05/08/2024"


def synthetic_specs() -> dict[str, list[list[str]]]:
    """Named synthetic PDFs -> their page/line layout."""
    return {
        # Bare 'M V A -' (no subtype) plus a bare 'Location:' label.
        "syn_bare_mva.pdf": [
            [
                "  Scituate Police Department Page:   1",
                _HEADER,
                "              Time    Call    Reason",
                "For Date: 05/01/2024  -  Wednesday",
                "                0800 Building Check",
                "  Location/Address:    FRONT ST",
                "                1200 M V A -",
                "  Location:    ST MARYS PARKING LOT",
                "                1530 Medical Aid",
                "  Vicinity of:    COUNTRY WAY",
            ],
        ],
        # MVA whose location line is on the NEXT page; a footer + repeated header
        # + column header sit between the time line and the location line.
        "syn_page_break.pdf": [
            [
                "  Scituate Police Department Page:   1",
                _HEADER,
                "              Time    Call    Reason",
                "For Date: 05/02/2024  -  Thursday",
                "                0930 Traffic - Complaint",
                "  Location/Address:    GANNETT RD",
                "                1415 M V A - Personal Injury",
            ],
            [
                "  Scituate Police Department Page:   2",
                _HEADER,
                "              Time    Call    Reason",
                "  Location/Address:    [SCI 551] CHIEF JUSTICE CUSHING HWY + BOOTH HILL RD",
                "        Refer To Arrest:      24-4926-A-AR",
                "                1600 Alarm - Burglar",
                "  Location/Address:    HATHERLY RD",
            ],
        ],
        # Image-only page: zero text objects -> unparseable.
        "syn_image_only.pdf": [[]],
    }
