import io
from typing import Any

import pypdf
from PIL import Image, ImageOps
from reportlab.lib.pagesizes import A4
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas

A4_WIDTH, A4_HEIGHT = A4  # 595.27, 841.89 pts


class PDFEditError(ValueError):
    """Raised when a PDF edit operation or asset is invalid."""


def _page_dimensions(page: pypdf.PageObject) -> tuple[float, float]:
    """Return (width, height) in points for a pypdf PageObject."""
    try:
        box = page.mediabox
        w = float(box.width)
        h = float(box.height)
        if w > 0 and h > 0:
            return w, h
    except Exception:
        pass
    return A4_WIDTH, A4_HEIGHT


def _create_image_overlay(
    image_bytes: bytes,
    page_width: float,
    page_height: float,
    x_pct: float,
    y_pct: float,
    w_pct: float,
    h_pct: float,
) -> pypdf.PageObject:
    """Render an image onto a transparent PDF page matching (page_width, page_height)."""
    try:
        img = Image.open(io.BytesIO(image_bytes))
        img = ImageOps.exif_transpose(img)
        if img.mode not in ("RGB", "RGBA"):
            img = img.convert("RGBA")
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        buf.seek(0)
        reader = ImageReader(buf)
    except Exception as exc:
        raise PDFEditError(f"Invalid image file: {exc}") from exc

    pt_w = max(1.0, float(w_pct) * page_width)
    pt_h = max(1.0, float(h_pct) * page_height)
    pt_x = float(x_pct) * page_width
    # UI coordinates are top-left; PDF coordinates are bottom-left.
    pt_y = page_height - (float(y_pct) * page_height) - pt_h

    overlay_buf = io.BytesIO()
    c = canvas.Canvas(overlay_buf, pagesize=(page_width, page_height))
    c.drawImage(reader, pt_x, pt_y, width=pt_w, height=pt_h, mask="auto")
    c.showPage()
    c.save()
    overlay_buf.seek(0)

    return pypdf.PdfReader(overlay_buf).pages[0]


def _validate_normalized_rect(op: dict[str, Any]) -> tuple[float, float, float, float]:
    try:
        x = float(op["x"])
        y = float(op["y"])
        w = float(op["w"])
        h = float(op["h"])
    except (KeyError, TypeError, ValueError) as exc:
        raise PDFEditError("Image operation requires numeric x, y, w, h coordinates.") from exc

    if w <= 0 or h <= 0:
        raise PDFEditError("Image width and height must be greater than 0.")
    if x < -1.0 or y < -1.0 or x > 2.0 or y > 2.0 or w > 2.0 or h > 2.0:
        raise PDFEditError("Image coordinates are out of reasonable bounds.")
    return x, y, w, h


def apply_pdf_edits(
    pdf_bytes: bytes,
    operations: list[dict[str, Any]],
    assets: dict[str, bytes] | None = None,
) -> bytes:
    """
    Apply sequential edit operations to a PDF and return the resulting PDF bytes.

    Supported operations:
      - {"type": "add_blank", "index": int, "width": float?, "height": float?}
      - {"type": "delete", "page_index": int}
      - {"type": "insert_pdf", "index": int, "file_key": str, "pages": list[int]?}
      - {"type": "add_image", "page_index": int, "image_key": str,
         "x": float, "y": float, "w": float, "h": float}
    """
    assets = assets or {}
    try:
        src_reader = pypdf.PdfReader(io.BytesIO(pdf_bytes))
    except Exception as exc:
        raise PDFEditError(f"Invalid PDF file: {exc}") from exc

    if len(src_reader.pages) == 0:
        raise PDFEditError("The uploaded PDF has no pages.")

    writer = pypdf.PdfWriter()
    for page in src_reader.pages:
        writer.add_page(page)

    for op in operations:
        op_type = op.get("type")

        if op_type == "add_blank":
            idx = int(op.get("index", len(writer.pages)))
            if idx < 0 or idx > len(writer.pages):
                raise PDFEditError(f"add_blank index {idx} out of range (0..{len(writer.pages)}).")

            ref_page = writer.pages[idx - 1] if idx > 0 else writer.pages[0]
            default_w, default_h = _page_dimensions(ref_page)
            w = float(op["width"]) if op.get("width") else default_w
            h = float(op["height"]) if op.get("height") else default_h

            blank = pypdf.PageObject.create_blank_page(width=w, height=h)
            writer.insert_page(blank, index=idx)

        elif op_type == "delete":
            idx = int(op.get("page_index", -1))
            if idx < 0 or idx >= len(writer.pages):
                raise PDFEditError(f"delete page_index {idx} out of range (0..{len(writer.pages) - 1}).")
            if len(writer.pages) <= 1:
                raise PDFEditError("Cannot delete the last remaining page of the PDF.")
            del writer.pages[idx]

        elif op_type == "insert_pdf":
            idx = int(op.get("index", len(writer.pages)))
            if idx < 0 or idx > len(writer.pages):
                raise PDFEditError(f"insert_pdf index {idx} out of range (0..{len(writer.pages)}).")

            file_key = op.get("file_key")
            if not file_key or file_key not in assets:
                raise PDFEditError(f"Missing PDF asset '{file_key}' for insert_pdf.")

            try:
                extra_reader = pypdf.PdfReader(io.BytesIO(assets[file_key]))
            except Exception as exc:
                raise PDFEditError(f"Invalid inserted PDF '{file_key}': {exc}") from exc

            selected = op.get("pages")
            if selected is None:
                page_indices = list(range(len(extra_reader.pages)))
            else:
                page_indices = [int(p) for p in selected]

            for offset, src_idx in enumerate(page_indices):
                if src_idx < 0 or src_idx >= len(extra_reader.pages):
                    raise PDFEditError(f"Inserted PDF page index {src_idx} out of range.")
                writer.insert_page(extra_reader.pages[src_idx], index=idx + offset)

        elif op_type == "add_image":
            idx = int(op.get("page_index", -1))
            if idx < 0 or idx >= len(writer.pages):
                raise PDFEditError(f"add_image page_index {idx} out of range (0..{len(writer.pages) - 1}).")

            image_key = op.get("image_key")
            if not image_key or image_key not in assets:
                raise PDFEditError(f"Missing image asset '{image_key}' for add_image.")

            x, y, w, h = _validate_normalized_rect(op)
            target_page = writer.pages[idx]
            if getattr(target_page, "rotation", 0):
                target_page.transfer_rotation_to_content()

            pw, ph = _page_dimensions(target_page)
            overlay_page = _create_image_overlay(assets[image_key], pw, ph, x, y, w, h)
            target_page.merge_page(overlay_page)

        elif op_type == "move":
            from_idx = int(op.get("from_index", -1))
            to_idx = int(op.get("to_index", -1))
            n = len(writer.pages)
            if from_idx < 0 or from_idx >= n or to_idx < 0 or to_idx >= n:
                raise PDFEditError(f"move indices ({from_idx} -> {to_idx}) out of range (0..{n - 1}).")
            if from_idx != to_idx:
                moved_page = writer.pages[from_idx]
                del writer.pages[from_idx]
                writer.insert_page(moved_page, index=to_idx)

        else:
            raise PDFEditError(f"Unsupported edit operation: {op_type!r}")

    out_buf = io.BytesIO()
    writer.write(out_buf)
    out_buf.seek(0)
    return out_buf.read()

