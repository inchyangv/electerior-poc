"""오피스 형식 판별과 엑셀 읽기: xlsb, 기타 OOXML, openpyxl 이 못 읽는 xlsx."""
import pytest
import io
import zipfile

from g2b import extract as X


def _zip(files: dict) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for n, d in files.items():
            z.writestr(n, d)
    return buf.getvalue()


def test_xlsb_is_not_expanded_as_zip(monkeypatch):
    data = _zip({"[Content_Types].xml": "<Types/>", "xl/workbook.bin": b"\x00", "xl/_rels/workbook.bin.rels": "<x/>"})
    assert X.sniff(data, "내역서.xlsb") == "xlsb"
    monkeypatch.setitem(X._HANDLERS, "xlsb", lambda d: "셀")
    r = X.extract_bytes(data, "내역서.xlsb")
    assert r.kind == "xlsb" and not r.children  # 내부 부품을 파일로 세지 않는다


def test_other_ooxml_is_one_file():
    data = _zip({"[Content_Types].xml": "<Types/>", "visio/document.xml": "<x/>"})
    assert X.sniff(data, "도면.vsdx") == "ooxml"
    r = X.extract_bytes(data, "도면.vsdx")
    assert not r.children


SHEET = ('<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>'
         '<row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1"><v>12000000</v></c></row>'
         '<row r="2"><c r="A2" t="inlineStr"><is><t>직접생산확인증명서</t></is></c></row>'
         '</sheetData></worksheet>')
SST = ('<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
       '<si><t>품명</t></si></sst>')


def test_xlsx_falls_back_to_sheet_xml_when_openpyxl_fails():
    # workbook.xml 과 관계 파일이 없어 openpyxl 은 열지 못한다
    data = _zip({"[Content_Types].xml": "<Types/>", "xl/workbook.xml": "<broken", "xl/sharedStrings.xml": SST,
                 "xl/worksheets/sheet1.xml": SHEET})
    text = X.xlsx_text(data)
    assert "품명\t12000000" in text and "직접생산확인증명서" in text


def test_xlsx_fallback_failure_raises_original():
    data = _zip({"[Content_Types].xml": "<Types/>", "xl/workbook.xml": "<broken"})
    try:
        X.xlsx_text(data)
    except Exception as e:  # noqa: BLE001
        assert "시트 XML" not in str(e)  # 대체 경로의 오류가 아니라 처음 오류를 낸다
    else:
        raise AssertionError("실패해야 함")


@pytest.mark.skipif(not __import__("shutil").which("bsdtar"), reason="bsdtar 없음")
def test_7z_archive_members_are_read(tmp_path):
    import subprocess

    from g2b import extract

    (tmp_path / "in").mkdir()
    (tmp_path / "in" / "규격서.txt").write_text("직접생산확인증명서를 소지한 자\n삼성전자 LS27A600")
    arc = tmp_path / "a.7z"
    subprocess.run(["bsdtar", "--format", "7zip", "-cf", str(arc), "-C", str(tmp_path / "in"), "규격서.txt"], check=True)
    r = extract.extract_bytes(arc.read_bytes(), "첨부.7z")
    assert r.kind == "7z" and not r.partial and "LS27A600" in r.all_text()
