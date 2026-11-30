"""P-1·P-2: OCR(선택), 구형 .doc, 도면 '대상 아님', 파일 단위 실패 격리. tesseract 없이도 통과해야 한다."""
import io
import zipfile
from pathlib import Path

import pytest

from g2b import extract, ocr

FX = Path(__file__).parent / "fixtures"


def _png(w=200, h=80, text=False):
    Image = pytest.importorskip("PIL.Image")
    im = Image.new("L", (w, h), 255)
    if text:
        from PIL import ImageDraw
        ImageDraw.Draw(im).text((10, 10), "MODEL ZR310KCE", fill=0)
    buf = io.BytesIO()
    im.save(buf, "PNG")
    return buf.getvalue()


@pytest.fixture
def no_ocr(monkeypatch):
    monkeypatch.setattr(ocr, "status", lambda: (False, "tesseract 언어 데이터 없음: kor"))


@pytest.fixture
def fake_ocr(monkeypatch, tmp_path):
    monkeypatch.setattr(ocr, "status", lambda: (True, "가짜"))
    monkeypatch.setenv("G2B_OCR_CACHE", str(tmp_path / "cache"))
    calls = []

    def run(img):
        calls.append(img)
        return "삼성전자 LS27A600 OCR 본문"
    monkeypatch.setattr(ocr, "_run_tesseract", run)
    return calls


def test_doc_legacy_word():
    r = extract.extract_file(FX / "sample.doc")
    assert r.kind == "doc" and not r.error and not r.skipped
    assert "구형 워드 문서 시험" in r.text and "LS27A600" in r.text


def test_doc_pure_python_parser_without_textutil():
    t = extract.doc_text_pure((FX / "sample.doc").read_bytes())
    assert "삼성전자 모니터 LS27A600 1대" in t


def test_dwg_is_skipped_not_failed():
    r = extract.extract_bytes(b"AC1032\x00\x00 binary", "조명기구 상세도.dwg")
    assert r.skipped and not r.error and "도면" in r.note


def test_drawing_named_image_is_skipped(no_ocr):
    r = extract.extract_bytes(_png(), "중동한라1/115, 117동 평면도 1층.png")
    assert r.kind == "png" and r.skipped and not r.error


def test_large_format_scan_is_skipped(no_ocr):
    r = extract.extract_bytes(_png(6622, 100), "부천여월2/0001.tif")
    assert r.skipped and "대형 도면" in r.note


def test_image_without_ocr_is_failure_with_reason(no_ocr):
    r = extract.extract_bytes(_png(), "내역서_하드디스크.jpg")
    assert r.kind == "png" and not r.skipped and "OCR 불가" in r.error and "kor" in r.error


def test_scanned_pdf_without_ocr_is_failure(no_ocr, monkeypatch):
    monkeypatch.setattr(extract, "pdf_text", lambda d: (_ for _ in ()).throw(extract.NoTextLayer("x")))
    r = extract.extract_bytes(b"%PDF-1.4 scanned", "수의계약 사유서.pdf")
    assert "OCR 불가" in r.error and not r.skipped
    r = extract.extract_bytes(b"%PDF-1.4 scanned", "4. 도면(수배전반).pdf")
    assert r.skipped and not r.error


def test_image_ocr_and_cache(fake_ocr):
    data = _png()
    r = extract.extract_bytes(data, "내역서.png")
    assert not r.error and "LS27A600" in r.text and r.note.startswith("OCR")
    r2 = extract.extract_bytes(data, "내역서.png")
    assert r2.text == r.text and r2.note == "OCR 캐시" and len(fake_ocr) == 1


def test_scanned_pdf_ocr_page_limit(fake_ocr, monkeypatch):
    import shutil
    if not shutil.which("pdftoppm"):
        pytest.skip("pdftoppm 없음")
    Image = pytest.importorskip("PIL.Image")
    pages = [Image.new("L", (100, 100), 255) for _ in range(4)]
    buf = io.BytesIO()
    pages[0].save(buf, "PDF", save_all=True, append_images=pages[1:])
    monkeypatch.setenv("G2B_OCR_MAX_PAGES", "2")
    r = extract.extract_bytes(buf.getvalue(), "내역서.pdf")
    assert not r.error and r.note.startswith("OCR") and len(fake_ocr) == 2


@pytest.mark.skipif(not ocr.available(), reason="tesseract kor+eng 없음")
def test_real_tesseract(tmp_path, monkeypatch):
    monkeypatch.setenv("G2B_OCR_CACHE", str(tmp_path))
    r = extract.extract_bytes(_png(400, 60, text=True), "모델.png")
    # 작은 합성 그림이라 글자 하나쯤은 틀리게 읽힌다(예: ZR310 → ZRa10). OCR 이 돌아 글자를 냈는지만 본다.
    assert not r.error and r.note.startswith("OCR") and "MODEL" in r.text.replace(" ", "").upper()


def test_one_bad_file_does_not_block_others(monkeypatch):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("깨진.hwp", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 600)  # OLE 머리만 있는 쓰레기
        z.writestr("규격서.txt", "삼성 모니터")
        z.writestr("도면.dwg", b"AC1032")
        z.writestr("이상한.hwpx", b"PK\x03\x04broken")
    r = extract.extract_bytes(buf.getvalue(), "첨부.zip")
    by = {c.name: c for c in r.children}
    assert by["깨진.hwp"].error and by["이상한.hwpx"].error
    assert by["규격서.txt"].text == "삼성 모니터" and by["도면.dwg"].skipped
    assert "삼성 모니터" in r.all_text()


def test_unexpected_exception_in_handler_is_isolated(monkeypatch):
    monkeypatch.setitem(extract._HANDLERS, "txt", lambda d: 1 / 0)
    r = extract.extract_bytes(b"hello", "a.txt")
    assert r.error.startswith("ZeroDivisionError")


def test_sniff_images():
    assert extract.sniff(b"\xff\xd8\xff\xe0rest", "x.bin") == "jpg"
    assert extract.sniff(b"II*\x00rest", "0001.tif") == "tif"
