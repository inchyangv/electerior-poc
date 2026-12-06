"""공고 첨부문서 → 텍스트 추출기.

지원: HWP(5.x, 배포용 문서 포함), HWPX, PDF, DOC, DOCX, XLSX, XLS, PPTX, TXT/HTML, ZIP(재귀),
스캔 PDF·그림(TIF/JPG/PNG)은 tesseract 가 있으면 OCR(g2b.ocr).
모든 함수는 실패 시 예외를 던지고, extract_bytes()가 이를 잡아 ExtractResult.error 에 담는다.
도면·대형 도면 스캔처럼 텍스트 추출 대상이 아닌 파일은 실패가 아니라 skipped=True(사유는 note)로 남긴다.
"""
from __future__ import annotations

# 파싱 결과 캐시(data/parse_cache)의 버전. 추출 결과(텍스트·오류·skipped·partial)가 달라지는 수정을 하면
# 이 값을 바꾼다. 바꾸면 다음 실행에서 공고 전체를 다시 파싱한다(수천 건이면 2시간 이상).
# 로그·주석·성능처럼 결과가 같은 수정에는 바꾸지 않는다. g2b/ocr.py 의 OCR 결과 변경도 여기서 올린다.
PARSER_VERSION = "2026-12-06b"  # 압축 멤버 이름 NFC — 12-06: 7z·rar 압축(bsdtar) 풀기, 12-04: xlsb·기타 OOXML·xlsx XML 대체

import contextvars
import io
import re
import struct
import shutil
import subprocess
import tempfile
import zipfile
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from xml.etree import ElementTree as ET

from . import ocr

# ---------------------------------------------------------------- 결과 타입


@dataclass
class ExtractResult:
    name: str
    kind: str = ""
    text: str = ""
    error: str = ""
    children: list["ExtractResult"] = field(default_factory=list)
    skipped: bool = False  # 대상 아님(도면 등) — 실패로 세지 않는다
    note: str = ""  # 건너뛴 사유, OCR 여부 등
    partial: bool = False  # 일부만 읽음(OCR 쪽수 상한, 크기·예산 초과로 건너뛴 ZIP 멤버, OCR 못 한 쪽) — note 에 사유

    def all_text(self) -> str:
        parts = [self.text] if self.text else []
        parts += [c.all_text() for c in self.children]
        return "\n".join(p for p in parts if p)

    def incomplete(self) -> bool:
        """이 파일(하위 포함)에 읽지 못한 부분이 있는가 — 탐지·발송 쪽이 '불완전'으로 다루라는 신호."""
        return any(n.partial or n.error for n in self.flat())

    def flat(self):
        yield self
        for c in self.children:
            yield from c.flat()


# ---------------------------------------------------------------- 형식 판별

OLE_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_IMAGE_MAGIC = [
    (b"\x89PNG\r\n\x1a\n", "png"), (b"\xff\xd8\xff", "jpg"), (b"II*\x00", "tif"), (b"MM\x00*", "tif"),
    (b"GIF87a", "gif"), (b"GIF89a", "gif"),
]


def sniff(data: bytes, name: str = "") -> str:
    ext = Path(name).suffix.lower().lstrip(".")
    if data[:8] == OLE_MAGIC:
        import olefile

        try:
            ole = olefile.OleFileIO(io.BytesIO(data))
            names = {"/".join(e) for e in ole.listdir()}
            ole.close()
        except Exception:
            names = set()
        if "FileHeader" in names:
            return "hwp"
        if "Workbook" in names or "Book" in names:
            return "xls"
        if "WordDocument" in names:
            return "doc"
        return ext or "ole"
    if data[:4] == b"PK\x03\x04":
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                names = set(z.namelist())
        except zipfile.BadZipFile:
            return ext or "zip"
        if any(n.startswith("Contents/section") for n in names) or "Contents/content.hpf" in names:
            return "hwpx"
        if "word/document.xml" in names:
            return "docx"
        if "xl/workbook.xml" in names:
            return "xlsx"
        if "xl/workbook.bin" in names:
            return "xlsb"  # 바이너리 엑셀. 압축으로 풀면 내부 부품마다 '미지원 형식'이 된다
        if any(n.startswith("ppt/slides/") for n in names):
            return "pptx"
        if "[Content_Types].xml" in names:
            return "ooxml"  # 그 밖의 오피스 문서(vsdx 등). 압축으로 풀지 않고 파일 하나로 센다
        return "zip"
    for magic, kind in ARCHIVE_MAGIC:
        if data.startswith(magic):
            return kind
    if data[:5] == b"%PDF-":
        return "pdf"
    for magic, kind in _IMAGE_MAGIC:
        if data.startswith(magic):
            return kind
    if data[:17].startswith(b"HWP Document File"):
        return "hwp3"
    head = data[:2000].lstrip().lower()
    if head.startswith(b"<?xml") and b"<hwpml" in head:
        return "hml"
    if head.startswith((b"<!doctype html", b"<html")):
        return "html"
    return ext or "bin"


# ---------------------------------------------------------------- HWP 5.x

TAG_DISTRIBUTE_DOC_DATA = 16 + 12  # HWPTAG_BEGIN + 12
TAG_PARA_TEXT = 16 + 51

# 문단 텍스트 제어문자: 뒤에 14바이트(7 WCHAR) 부가정보가 붙는 것들
_EXT_CTRL = {1, 2, 3, 4, 5, 6, 7, 8, 9, 11, 12, 14, 15, 16, 17, 18, 19, 20, 21, 22, 23}
_CHAR_CTRL = {0, 10, 13, 24, 25, 26, 27, 28, 29, 30, 31}


def _iter_records(buf: bytes):
    pos, n = 0, len(buf)
    while pos + 4 <= n:
        (hdr,) = struct.unpack_from("<I", buf, pos)
        pos += 4
        tag, size = hdr & 0x3FF, (hdr >> 20) & 0xFFF
        if size == 0xFFF:
            if pos + 4 > n:
                break
            (size,) = struct.unpack_from("<I", buf, pos)
            pos += 4
        yield tag, buf[pos : pos + size]
        pos += size


def _para_text(payload: bytes) -> str:
    out = []
    i, n = 0, len(payload) - 1
    while i < n:
        (ch,) = struct.unpack_from("<H", payload, i)
        i += 2
        if ch >= 32:
            out.append(chr(ch))
        elif ch == 9:  # 탭 (확장 제어 형식)
            out.append("\t")
            i += 14
        elif ch in (10, 13):
            out.append("\n")
        elif ch in (30, 31):  # 묶음 빈칸 / 고정폭 빈칸
            out.append(" ")
        elif ch == 24:  # 하이픈
            out.append("-")
        elif ch in _EXT_CTRL:
            i += 14
    text = "".join(out)
    # 깨진 서로게이트 방지
    return text.encode("utf-16", "surrogatepass").decode("utf-16", "replace")


def _msvc_rand(seed: int):
    while True:
        seed = (seed * 214013 + 2531011) & 0xFFFFFFFF
        yield (seed >> 16) & 0x7FFF


def _decrypt_viewtext(stream: bytes) -> bytes:
    """배포용 문서(ViewText) 복호화: 첫 레코드의 256바이트에서 AES-128 키를 유도."""
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    (hdr,) = struct.unpack_from("<I", stream, 0)
    tag, size = hdr & 0x3FF, (hdr >> 20) & 0xFFF
    if tag != TAG_DISTRIBUTE_DOC_DATA or size != 256:
        raise ValueError("배포용 문서 헤더 레코드가 아님")
    data = bytearray(stream[4:260])
    (seed,) = struct.unpack_from("<I", data, 0)
    rnd = _msvc_rand(seed)
    i = 0
    while i < 256:
        val = next(rnd) & 0xFF
        cnt = (next(rnd) & 0xF) + 1
        for _ in range(cnt):
            if i >= 256:
                break
            if i >= 4:
                data[i] ^= val
            i += 1
    off = 4 + (seed & 0xF)
    key = bytes(data[off : off + 16])
    enc = stream[260:]
    enc = enc[: len(enc) - (len(enc) % 16)]
    dec = Cipher(algorithms.AES(key), modes.ECB()).decryptor()
    return dec.update(enc) + dec.finalize()


def _inflate(buf: bytes) -> bytes:
    d = zlib.decompressobj(-15)
    out = d.decompress(buf, MAX_ZIP_MEMBER + 1)
    if len(out) > MAX_ZIP_MEMBER or d.unconsumed_tail:
        raise ValueError(f"HWP 압축 스트림 해제 크기 초과(>{MAX_ZIP_MEMBER:,}B)로 읽지 않음")
    out += d.flush()
    _charge(len(out), "HWP 압축 스트림")
    return out


def hwp_text(data: bytes) -> str:
    import olefile

    ole = olefile.OleFileIO(io.BytesIO(data))
    try:
        header = ole.openstream("FileHeader").read()
        flags = struct.unpack_from("<I", header, 36)[0]
        compressed, encrypted, distributed = flags & 1, flags & 2, flags & 4
        if encrypted:
            raise ValueError("암호 설정된 HWP")
        root = "ViewText" if distributed else "BodyText"
        sections = sorted(
            (e for e in ole.listdir() if len(e) == 2 and e[0] == root and e[1].startswith("Section")),
            key=lambda e: int(e[1][7:]),
        )
        if not sections:
            raise ValueError(f"{root} 섹션 없음")
        paras: list[str] = []
        for entry in sections:
            raw = ole.openstream(entry).read()
            if distributed:
                raw = _decrypt_viewtext(raw)
            if compressed:
                raw = _inflate(raw)
            for tag, payload in _iter_records(raw):
                if tag == TAG_PARA_TEXT:
                    t = _para_text(payload).strip("\n")
                    if t.strip():
                        paras.append(t)
        return "\n".join(paras)
    finally:
        ole.close()


# ---------------------------------------------------------------- XML 계열


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _xml_paragraph_text(xml: bytes, para_tag: str, text_tags: set[str], tab_tags: set[str] = frozenset()) -> str:
    """para_tag 단위로 줄을 나누고 text_tags 의 텍스트를 이어붙인다(표 셀 포함)."""
    lines: list[str] = []
    stack: list[list[str]] = []
    for ev, el in ET.iterparse(io.BytesIO(xml), events=("start", "end")):
        name = _local(el.tag)
        if ev == "start":
            if name == para_tag:
                stack.append([])
        else:
            if name in text_tags and stack:
                stack[-1].append("".join(el.itertext()))
            elif name in tab_tags and stack:
                stack[-1].append("\t")
            elif name == para_tag and stack:
                s = "".join(stack.pop()).strip()
                if s:
                    lines.append(s)
                el.clear()
    return "\n".join(lines)


def hwpx_text(data: bytes) -> str:
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        names = sorted(
            (n for n in z.namelist() if re.fullmatch(r"Contents/section\d+\.xml", n)),
            key=lambda n: int(re.search(r"\d+", n).group()),
        )
        if not names:
            raise ValueError("HWPX 섹션 없음")
        return "\n".join(_hwpx_section(_zread(z, n)) for n in names)


def _hwpx_section(xml: bytes) -> str:
    # 문단(hp:p)이 표 셀 안에 중첩되므로, 가장 안쪽 문단부터 줄로 내보낸다.
    lines: list[str] = []
    stack: list[list[str]] = []
    for ev, el in ET.iterparse(io.BytesIO(xml), events=("start", "end")):
        name = _local(el.tag)
        if ev == "start":
            if name == "p":
                stack.append([])
            continue
        if name == "t" and stack:
            # hp:t 안의 직접 텍스트 + 자식 tail 만 (중첩 문단 텍스트는 이미 처리됨)
            buf = [el.text or ""]
            for ch in el:
                if _local(ch.tag) == "tab":
                    buf.append("\t")
                buf.append(ch.tail or "")
            stack[-1].append("".join(buf))
        elif name == "p" and stack:
            s = "".join(stack.pop()).strip()
            if s:
                lines.append(s)
    return "\n".join(lines)


def hml_text(data: bytes) -> str:
    root = ET.fromstring(data)
    lines = []
    for p in root.iter("P"):
        s = "".join("".join(c.itertext()) for c in p.iter("CHAR")).strip()
        if s:
            lines.append(s)
    return "\n".join(lines)


def docx_text(data: bytes) -> str:
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        parts = ["word/document.xml"] + sorted(
            n for n in z.namelist() if re.fullmatch(r"word/(header|footer|footnotes|endnotes)\d*\.xml", n)
        )
        return "\n".join(_xml_paragraph_text(_zread(z, p), "p", {"t"}, {"tab"}) for p in parts if p in z.namelist())


def pptx_text(data: bytes) -> str:
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        slides = sorted(
            (n for n in z.namelist() if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)),
            key=lambda n: int(re.search(r"\d+", n).group()),
        )
        return "\n".join(_xml_paragraph_text(_zread(z, s), "p", {"t"}) for s in slides)


# ---------------------------------------------------------------- 스프레드시트 / PDF / 기타


def xlsx_text(data: bytes) -> str:
    import warnings

    import openpyxl

    # 인쇄 영역·머리글 같은 서식 경고는 추출 결과와 무관하다(읽기 전용 모드는 시트를 읽는 중에도 경고 — 모듈 단위로 끈다)
    warnings.filterwarnings("ignore", category=UserWarning, module="openpyxl")

    with zipfile.ZipFile(io.BytesIO(data)) as z:
        for info in z.infolist():
            _charge(info.file_size, f"내부 문서 {info.filename}")
    try:
        wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        out = []
        for ws in wb.worksheets:
            out.append(f"[시트] {ws.title}")
            for row in ws.iter_rows(values_only=True):
                cells = [str(c).strip() for c in row if c is not None and str(c).strip()]
                if cells:
                    out.append("\t".join(cells))
        return "\n".join(out)
    except Exception:  # noqa: BLE001 — 비표준 파일. 시트 XML 을 직접 읽어 본다(그것도 실패하면 처음 오류)
        try:
            return _xlsx_xml_text(data)
        except Exception:  # noqa: BLE001
            pass
        raise


def _xlsx_xml_text(data: bytes) -> str:
    """openpyxl 이 못 읽는 xlsx(비표준 속성·이름 정의 등): 공유 문자열과 시트 XML 의 셀 값만 직접 읽는다.
    크기 예산은 xlsx_text 가 이미 차감했다."""
    import xml.etree.ElementTree as ET

    ns = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        names = z.namelist()
        shared = []
        if "xl/sharedStrings.xml" in names:
            for si in ET.fromstring(z.read("xl/sharedStrings.xml")).findall("m:si", ns):
                shared.append("".join(t.text or "" for t in si.iter(f"{{{ns['m']}}}t")))
        sheets = sorted((n for n in names if re.fullmatch(r"xl/worksheets/sheet\d+\.xml", n)),
                        key=lambda n: int(re.search(r"(\d+)", n.rsplit("/", 1)[1]).group(1)))
        out = []
        for n in sheets:
            out.append(f"[시트] {n.rsplit('/', 1)[1][:-4]}")
            for row in ET.fromstring(z.read(n)).iter(f"{{{ns['m']}}}row"):
                cells = []
                for c in row.findall("m:c", ns):
                    t = c.get("t")
                    if t == "inlineStr":
                        v = "".join(x.text or "" for x in c.iter(f"{{{ns['m']}}}t"))
                    else:
                        ve = c.find("m:v", ns)
                        v = ve.text if ve is not None else ""
                        if t == "s" and v:
                            try:
                                v = shared[int(v)]
                            except (ValueError, IndexError):
                                v = ""
                    if v and v.strip():
                        cells.append(v.strip())
                if cells:
                    out.append("\t".join(cells))
    if not sheets:
        raise ValueError("xlsx 에 시트 XML 이 없음")
    return "\n".join(out)


def xlsb_text(data: bytes) -> str:
    from pyxlsb import open_workbook

    with zipfile.ZipFile(io.BytesIO(data)) as z:
        for info in z.infolist():
            _charge(info.file_size, f"내부 문서 {info.filename}")
    out = []
    with open_workbook(io.BytesIO(data)) as wb:
        for name in wb.sheets:
            out.append(f"[시트] {name}")
            with wb.get_sheet(name) as sh:
                for row in sh.rows():
                    cells = [str(c.v).strip() for c in row if c.v is not None and str(c.v).strip()]
                    if cells:
                        out.append("\t".join(cells))
    return "\n".join(out)


def xls_text(data: bytes) -> str:
    import xlrd

    wb = xlrd.open_workbook(file_contents=data, verbosity=0, logfile=io.StringIO())
    out = []
    for sh in wb.sheets():
        out.append(f"[시트] {sh.name}")
        for r in range(sh.nrows):
            cells = [str(v).strip() for v in sh.row_values(r) if str(v).strip()]
            if cells:
                out.append("\t".join(cells))
    return "\n".join(out)


class Skip(Exception):
    """텍스트 추출 대상이 아님(도면 등). 실패가 아니다."""


class NoTextLayer(ValueError):
    pass


def _pdftotext_pages(data: bytes) -> list[str] | None:
    """pdftotext 로 쪽별 텍스트(폼피드로 구분). pdftotext 가 없거나 실패하면 None."""
    try:
        p = subprocess.run(["pdftotext", "-layout", "-enc", "UTF-8", "-", "-"], input=data, capture_output=True, timeout=120)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return None
    if p.returncode != 0:
        return None
    pages = p.stdout.decode("utf-8", "replace").split("\f")
    if pages and not pages[-1].strip():
        pages = pages[:-1]  # 마지막 폼피드 뒤 빈 조각
    return pages


def _pdf_page_count(data: bytes) -> int | None:
    try:
        from pypdf import PdfReader

        return len(PdfReader(io.BytesIO(data)).pages)
    except Exception:  # noqa: BLE001
        return None


def pdf_text_pages(data: bytes, name: str) -> tuple[str, str, bool]:
    """PDF 를 쪽 단위로 읽는다. (텍스트, 메모, 일부만 읽었는지).

    - 모든 쪽에 텍스트 레이어가 없으면 NoTextLayer(스캔본 → OCR 경로)
    - 일부 쪽만 비어 있으면(혼합 PDF) 그 쪽만 OCR. OCR 을 못 하거나 쪽수 상한을 넘으면 partial
    """
    pages = _pdftotext_pages(data)
    if pages is None:
        return pdf_text(data), "", False
    empty = [i for i, t in enumerate(pages) if not t.strip()]
    if len(empty) == len(pages):
        raise NoTextLayer("텍스트 레이어 없는 PDF(스캔본) — OCR 필요")
    if not empty:
        return "\n".join(pages), "", False
    ok, why = ocr.status()
    if not ok:
        return "\n".join(pages), f"텍스트 없는 {len(empty)}쪽 미판독({why})", True
    got, note = ocr.pdf_pages_text(data, empty)
    for i, t in got.items():
        pages[i] = t
    left = len(empty) - len(got)
    return "\n".join(pages), note + (f", 상한으로 {left}쪽 미판독" if left else ""), bool(left)


def pdf_text(data: bytes) -> str:
    """텍스트 레이어만 읽는다. 없으면 NoTextLayer(→ extract_bytes 가 OCR 시도)."""
    try:
        p = subprocess.run(
            ["pdftotext", "-layout", "-enc", "UTF-8", "-", "-"],
            input=data, capture_output=True, timeout=120,
        )
        if p.returncode == 0 and p.stdout.strip():
            return p.stdout.decode("utf-8", "replace")
    except (FileNotFoundError, subprocess.TimeoutExpired):
        pass
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(data))
    text = "\n".join((pg.extract_text() or "") for pg in reader.pages)
    if not text.strip():
        raise NoTextLayer("텍스트 레이어 없는 PDF(스캔본) — OCR 필요")
    return text


# ---------------------------------------------------------------- DOC (Word 97-2003)


def doc_text(data: bytes) -> str:
    """구형 .doc: macOS textutil 이 있으면 그것을, 없거나 실패하면 순수 파이썬 조각표(piece table) 해석."""
    if shutil.which("textutil"):
        try:
            return doc_text_textutil(data)
        except Exception:  # noqa: BLE001 — 순수 파이썬으로 재시도
            pass
    return doc_text_pure(data)


def doc_text_textutil(data: bytes) -> str:
    with tempfile.TemporaryDirectory() as td:
        src = Path(td) / "in.doc"
        src.write_bytes(data)
        p = subprocess.run(["textutil", "-convert", "txt", "-stdout", str(src)], capture_output=True, timeout=120)
        if p.returncode != 0:
            raise ValueError(f"textutil 실패: {p.stderr.decode('utf-8', 'replace')[:200]}")
        text = p.stdout.decode("utf-8", "replace")
        if not text.strip():
            raise ValueError("textutil 결과 없음")
        return text


def doc_text_pure(data: bytes) -> str:
    """Word 97+ 바이너리: FIB → CLX(조각표) → 본문 문자열. 필드 코드 지시문은 버린다."""
    import olefile

    ole = olefile.OleFileIO(io.BytesIO(data))
    try:
        wd = ole.openstream("WordDocument").read()
        (ident, nfib) = struct.unpack_from("<HH", wd, 0)
        if ident != 0xA5EC:
            raise ValueError("Word 문서 아님")
        flags = struct.unpack_from("<H", wd, 0x0A)[0]
        if flags & 0x0100:
            raise ValueError("암호 설정된 DOC")
        table = "1Table" if flags & 0x0200 else "0Table"
        if not ole.exists(table):
            raise ValueError(f"{table} 스트림 없음")
        tbl = ole.openstream(table).read()
    finally:
        ole.close()
    fc_clx, lcb_clx = struct.unpack_from("<II", wd, 0x01A2)
    clx = tbl[fc_clx : fc_clx + lcb_clx]
    i = 0
    while i < len(clx) and clx[i] == 0x01:  # Prc(서식) 건너뛰기
        (cb,) = struct.unpack_from("<H", clx, i + 1)
        i += 3 + cb
    if i >= len(clx) or clx[i] != 0x02:
        raise ValueError("조각표(Pcdt) 없음")
    (lcb,) = struct.unpack_from("<I", clx, i + 1)
    plc = clx[i + 5 : i + 5 + lcb]
    n = (len(plc) - 4) // 12
    cps = struct.unpack_from(f"<{n + 1}I", plc, 0)
    out = []
    for k in range(n):
        (fc,) = struct.unpack_from("<I", plc, 4 * (n + 1) + 8 * k + 2)
        cnt = cps[k + 1] - cps[k]
        if fc & 0x40000000:
            off = (fc & 0x3FFFFFFF) // 2
            out.append(wd[off : off + cnt].decode("cp1252", "replace"))
        else:
            out.append(wd[fc : fc + 2 * cnt].decode("utf-16-le", "replace"))
    raw = "".join(out)
    # 필드: 0x13 지시문 0x14 결과 0x15 → 결과만 남긴다
    raw = re.sub(r"\x13[^\x13\x14\x15]*\x14", "", raw)
    raw = re.sub(r"\x13[^\x13\x14\x15]*\x15", "", raw)
    raw = raw.replace("\x15", "").replace("\x07", "\t").replace("\r", "\n").replace("\x0b", "\n").replace("\x0c", "\n")
    raw = re.sub(r"[\x00-\x08\x0e-\x1f]", "", raw)
    if not raw.strip():
        raise ValueError("DOC 본문 없음")
    return raw


# ---------------------------------------------------------------- 도면·그림 / OCR

DRAWING_EXT = {"dwg", "dxf", "dgn", "dwf", "dwfx", "skp", "ifc", "rvt", "3dm", "stp", "step", "igs"}
IMAGE_KINDS = {"png", "jpg", "jpeg", "tif", "tiff", "gif", "bmp"}
DRAWING_NAME = re.compile(r"도면|평면도|배치도|입면도|단면도|상세도|계통도|결선도|투시도|조감도|전개도|\bDWG\b", re.I)
LARGE_FORMAT_PX = 6000  # A3 300dpi = 4960px. 이보다 큰 스캔 그림은 대형 도면으로 본다


def _image_size(data: bytes) -> tuple[int, int] | None:
    try:
        from PIL import Image
    except ImportError:
        return None
    try:
        with Image.open(io.BytesIO(data)) as im:
            return im.size
    except Exception:  # noqa: BLE001
        return None


def image_text(data: bytes, name: str, kind: str) -> tuple[str, str]:
    if DRAWING_NAME.search(name):
        raise Skip("도면 그림(파일명) — 대상 아님")
    size = _image_size(data)
    if size and max(size) >= LARGE_FORMAT_PX:
        raise Skip(f"대형 도면 스캔 추정({size[0]}x{size[1]}) — 대상 아님")
    from . import ocr

    return ocr.image_text(data, kind)


def scanned_pdf_text(data: bytes, name: str) -> tuple[str, str]:
    if DRAWING_NAME.search(name):
        raise Skip("텍스트 레이어 없는 도면 PDF — 대상 아님")
    from . import ocr

    ok, why = ocr.status()
    if not ok:
        raise NoTextLayer(f"텍스트 레이어 없는 PDF(스캔본) — OCR 불가({why})")
    return ocr.pdf_text(data)


def plain_text(data: bytes) -> str:
    for enc in ("utf-8", "cp949", "utf-16"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", "replace")


def html_text(data: bytes) -> str:
    s = plain_text(data)
    s = re.sub(r"(?is)<(script|style).*?</\1>", " ", s)
    s = re.sub(r"(?i)<(br|/p|/div|/tr|/li|/h\d)[^>]*>", "\n", s)
    s = re.sub(r"<[^>]+>", " ", s)
    import html

    return re.sub(r"[ \t]+", " ", html.unescape(s))


# ---------------------------------------------------------------- 진입점

_HANDLERS = {
    "hwp": hwp_text, "hwpx": hwpx_text, "hml": hml_text, "pdf": pdf_text,
    "doc": doc_text, "docx": docx_text, "pptx": pptx_text, "xlsx": xlsx_text, "xlsb": xlsb_text, "xls": xls_text,
    "txt": plain_text, "csv": plain_text, "html": html_text, "htm": html_text,
}
MAX_ZIP_MEMBER = 200 * 1024 * 1024  # 멤버 하나(ZIP 멤버, Office 내부 XML, HWP 압축 스트림 해제 결과)의 상한
MAX_TOTAL_UNZIP = 1024 * 1024 * 1024  # 한 첨부 파일(재귀 포함)에서 풀어 읽는 총량
MAX_MEMBERS = 5000  # 한 첨부 파일(재귀 포함)에서 읽는 ZIP 멤버 수
MAX_DEPTH = 3
_BUDGET: contextvars.ContextVar = contextvars.ContextVar("g2b_unzip_budget", default=None)


def _charge(nbytes: int, what: str) -> None:
    """해제 예산 차감. 넘으면 ValueError(크기·예산 초과) — 조용히 생략하지 않는다."""
    if nbytes > MAX_ZIP_MEMBER:
        raise ValueError(f"{what} 크기 초과({nbytes:,}B > {MAX_ZIP_MEMBER:,}B)로 읽지 않음")
    b = _BUDGET.get()
    if b is not None:
        if b["bytes"] + nbytes > MAX_TOTAL_UNZIP:
            raise ValueError(f"{what}: 해제 예산 초과(총 {MAX_TOTAL_UNZIP:,}B)로 읽지 않음")
        b["bytes"] += nbytes


def _zread(z: zipfile.ZipFile, name: str) -> bytes:
    """Office·HWPX 내부 문서 읽기(크기·예산 검사)."""
    info = z.getinfo(name)
    _charge(info.file_size, f"내부 문서 {name}")
    return z.read(info)


def _nfc(name: str) -> str:
    """압축 멤버 이름을 NFC 로. macOS 에서 만든 ZIP·bsdtar 로 푼 7z 는 한글이 자모로 나뉜 NFD 이름이라
    문서 이름으로 판단하는 규칙('일반조건'·'규정_' 등 detect.GENERIC_RULE_DOC)이 맞지 않았다(2026-12-06)."""
    import unicodedata

    return unicodedata.normalize("NFC", name)


def _zip_name(info: zipfile.ZipInfo) -> str:
    return _nfc(_zip_name_raw(info))


def _zip_name_raw(info: zipfile.ZipInfo) -> str:
    # 한국 관공서 ZIP은 파일명이 CP949인 경우가 많다(UTF-8 플래그 없음).
    if info.flag_bits & 0x800:
        return info.filename
    try:
        raw = info.filename.encode("cp437")
    except UnicodeEncodeError:
        return info.filename
    for enc in ("utf-8", "cp949"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return info.filename


ARCHIVE_MAGIC = ((b"7z\xbc\xaf\x27\x1c", "7z"), (b"Rar!\x1a\x07", "rar"))


def _bsdtar_members(data: bytes, kind: str) -> tuple[list[tuple[str, bytes]], bool]:
    """7z·rar 를 bsdtar(libarchive, macOS 기본 포함)로 임시 폴더에 풀어 (이름, 바이트) 목록과 일부 실패 여부를 돌려준다.
    bsdtar 는 기본값으로 절대 경로·'..' 경로를 풀지 않는다(경로 탈출 방지)."""
    tool = shutil.which("bsdtar")
    if not tool:
        raise ValueError(f"{kind} 압축을 풀 도구(bsdtar)가 없음")
    with tempfile.TemporaryDirectory() as td:
        arc, out = Path(td) / f"a.{kind}", Path(td) / "x"
        arc.write_bytes(data)
        out.mkdir()
        r = subprocess.run([tool, "-xf", str(arc), "-C", str(out)], capture_output=True, timeout=180)
        files = sorted(p for p in out.rglob("*") if p.is_file())
        if r.returncode != 0 and not files:
            raise ValueError(f"{kind} 풀기 실패: {r.stderr.decode(errors='replace').strip()[:200]}")
        return [(_nfc(str(p.relative_to(out))), p.read_bytes()) for p in files], r.returncode != 0


def extract_bytes(data: bytes, name: str = "", depth: int = 0) -> ExtractResult:
    if depth == 0 or _BUDGET.get() is None:
        token = _BUDGET.set({"bytes": 0, "members": 0})
        try:
            return _extract_bytes(data, name, depth)
        finally:
            _BUDGET.reset(token)
    return _extract_bytes(data, name, depth)


def _extract_bytes(data: bytes, name: str = "", depth: int = 0) -> ExtractResult:
    res = ExtractResult(name=name)
    try:
        res.kind = sniff(data, name)
        if res.kind == "zip":
            if depth >= MAX_DEPTH:
                raise ValueError("ZIP 중첩 한도 초과")
            budget = _BUDGET.get()
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                for info in z.infolist():
                    if info.is_dir():
                        continue
                    mname = _zip_name(info)
                    budget["members"] += 1
                    if budget["members"] > MAX_MEMBERS:
                        res.partial = True
                        res.children.append(ExtractResult(name=mname, error=f"멤버 수 상한({MAX_MEMBERS})을 넘어 읽지 않음"))
                        continue
                    try:
                        _charge(info.file_size, f"ZIP 멤버 {mname}")
                    except ValueError as e:
                        res.partial = True
                        res.children.append(ExtractResult(name=mname, error=str(e)))
                        continue
                    res.children.append(extract_bytes(z.read(info), mname, depth + 1))
            if any(c.partial or c.error for c in res.children):
                res.partial = True
                res.note = (res.note + " " if res.note else "") + "일부 멤버를 읽지 못함"
        elif res.kind in ("7z", "rar"):
            if depth >= MAX_DEPTH:
                raise ValueError("압축 중첩 한도 초과")
            budget = _BUDGET.get()
            members, broken = _bsdtar_members(data, res.kind)
            for mname, mdata in members:
                budget["members"] += 1
                if budget["members"] > MAX_MEMBERS:
                    res.partial = True
                    res.children.append(ExtractResult(name=mname, error=f"멤버 수 상한({MAX_MEMBERS})을 넘어 읽지 않음"))
                    continue
                try:
                    _charge(len(mdata), f"{res.kind} 멤버 {mname}")
                except ValueError as e:
                    res.partial = True
                    res.children.append(ExtractResult(name=mname, error=str(e)))
                    continue
                res.children.append(extract_bytes(mdata, mname, depth + 1))
            if broken or any(c.partial or c.error for c in res.children):
                res.partial = True
                res.note = (res.note + " " if res.note else "") + "일부 멤버를 읽지 못함"
        elif res.kind in DRAWING_EXT:
            raise Skip(f"도면 형식({res.kind}) — 대상 아님")
        elif res.kind in IMAGE_KINDS:
            res.text, res.note = image_text(data, name, res.kind)
        elif res.kind == "pdf":
            try:
                res.text, res.note, res.partial = pdf_text_pages(data, name)
            except NoTextLayer:
                res.text, res.note = scanned_pdf_text(data, name)
                total = _pdf_page_count(data)
                if total and total > ocr.max_pages():
                    res.partial = True
                    res.note += f" {ocr.max_pages()}/{total}쪽(쪽수 상한)"
        elif res.kind in _HANDLERS:
            res.text = _HANDLERS[res.kind](data)
        else:
            res.error = f"미지원 형식: {res.kind}"
    except Skip as e:
        res.skipped, res.note, res.text = True, str(e), ""
    except Exception as e:  # noqa: BLE001 — 파일 단위로 격리
        res.error = f"{type(e).__name__}: {e}"
    return res


def extract_file(path: str | Path) -> ExtractResult:
    p = Path(path)
    return extract_bytes(p.read_bytes(), p.name)


if __name__ == "__main__":
    import sys

    for arg in sys.argv[1:]:
        r = extract_file(arg)
        for node in r.flat():
            print(f"=== {node.name} [{node.kind}] chars={len(node.text)} {'SKIP ' if node.skipped else ''}{node.note} {node.error}")
        print(r.all_text()[:3000])
