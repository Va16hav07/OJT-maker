import io
import json
import unittest

import pypdf
from fastapi.testclient import TestClient
from PIL import Image
from reportlab.pdfgen import canvas

from main import app
from pdf_editor import PDFEditError, apply_pdf_edits


def _make_sample_pdf(num_pages: int = 3, size=(400, 600)) -> bytes:
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=size)
    for i in range(num_pages):
        c.drawString(50, 500, f"Sample Page {i + 1}")
        c.showPage()
    c.save()
    buf.seek(0)
    return buf.read()


def _make_sample_png(color=(255, 0, 0, 180), size=(40, 20)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGBA", size, color).save(buf, format="PNG")
    buf.seek(0)
    return buf.read()


class TestPDFEditor(unittest.TestCase):
    def test_add_blank_page_and_delete_page(self):
        pdf = _make_sample_pdf(num_pages=2, size=(500, 700))
        out = apply_pdf_edits(
            pdf,
            [
                {"type": "add_blank", "index": 1},
                {"type": "delete", "page_index": 0},
            ],
        )
        reader = pypdf.PdfReader(io.BytesIO(out))
        self.assertEqual(len(reader.pages), 2)
        self.assertAlmostEqual(float(reader.pages[0].mediabox.width), 500.0, places=1)
        self.assertEqual(reader.pages[0].extract_text().strip(), "")
        self.assertIn("Sample Page 2", reader.pages[1].extract_text())

    def test_cannot_delete_last_remaining_page(self):
        pdf = _make_sample_pdf(num_pages=1)
        with self.assertRaises(PDFEditError):
            apply_pdf_edits(pdf, [{"type": "delete", "page_index": 0}])

    def test_insert_pdf_pages(self):
        main_pdf = _make_sample_pdf(num_pages=2)
        extra_pdf = _make_sample_pdf(num_pages=2)
        out = apply_pdf_edits(
            main_pdf,
            [{"type": "insert_pdf", "index": 1, "file_key": "extra", "pages": [1]}],
            assets={"extra": extra_pdf},
        )
        reader = pypdf.PdfReader(io.BytesIO(out))
        self.assertEqual(len(reader.pages), 3)
        self.assertIn("Sample Page 1", reader.pages[0].extract_text())
        self.assertIn("Sample Page 2", reader.pages[1].extract_text())
        self.assertIn("Sample Page 2", reader.pages[2].extract_text())

    def test_add_image_overlay(self):
        pdf = _make_sample_pdf(num_pages=1)
        png = _make_sample_png()
        out = apply_pdf_edits(
            pdf,
            [
                {
                    "type": "add_image",
                    "page_index": 0,
                    "image_key": "sig",
                    "x": 0.1,
                    "y": 0.2,
                    "w": 0.3,
                    "h": 0.15,
                }
            ],
            assets={"sig": png},
        )
        reader = pypdf.PdfReader(io.BytesIO(out))
        self.assertEqual(len(reader.pages), 1)
        self.assertGreaterEqual(len(reader.pages[0].images), 1)

    def test_move_page(self):
        pdf = _make_sample_pdf(num_pages=3)
        out = apply_pdf_edits(pdf, [{"type": "move", "from_index": 0, "to_index": 2}])
        reader = pypdf.PdfReader(io.BytesIO(out))
        self.assertEqual(len(reader.pages), 3)
        self.assertIn("Sample Page 2", reader.pages[0].extract_text())
        self.assertIn("Sample Page 3", reader.pages[1].extract_text())
        self.assertIn("Sample Page 1", reader.pages[2].extract_text())

    def test_editor_endpoints(self):
        client = TestClient(app)

        res_home = client.get("/")
        self.assertEqual(res_home.status_code, 200)
        self.assertIn("/ojt", res_home.text)
        self.assertIn("/editor", res_home.text)

        res_ojt = client.get("/ojt")
        self.assertEqual(res_ojt.status_code, 200)
        self.assertIn("OJT Journal Maker", res_ojt.text)

        res_page = client.get("/editor")
        self.assertEqual(res_page.status_code, 200)
        self.assertIn("Standalone PDF Editor", res_page.text)

        pdf = _make_sample_pdf(num_pages=2)
        png = _make_sample_png()
        ops = [
            {"type": "add_blank", "index": 2},
            {
                "type": "add_image",
                "page_index": 2,
                "image_key": "img_1",
                "x": 0.25,
                "y": 0.25,
                "w": 0.5,
                "h": 0.2,
            },
        ]
        res = client.post(
            "/pdf/edit",
            data={
                "operations": json.dumps(ops),
                "asset_keys": json.dumps(["img_1"]),
            },
            files=[
                ("pdf_file", ("sample.pdf", pdf, "application/pdf")),
                ("assets", ("sig.png", png, "image/png")),
            ],
        )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.headers["content-type"], "application/pdf")
        reader = pypdf.PdfReader(io.BytesIO(res.content))
        self.assertEqual(len(reader.pages), 3)
        self.assertGreaterEqual(len(reader.pages[2].images), 1)


if __name__ == "__main__":
    unittest.main()

