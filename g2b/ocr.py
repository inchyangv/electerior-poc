"""tesseract OCR(선택 기능). 없거나 한국어 데이터가 없으면 available() 이 False.

환경변수
  G2B_OCR=0                 OCR 끄기
  G2B_TESSERACT             tesseract 실행 파일 경로(기본: PATH, /opt/homebrew/bin, /usr/local/bin)
  G2B_OCR_LANGS             언어(기본 kor+eng). 모든 언어 데이터가 있어야 사용한다.
  G2B_OCR_MAX_PAGES         PDF 쪽수 상한(기본 10)
  G2B_OCR_CACHE             캐시 폴더(기본 data/ocr_cache). 파일 해시+언어+쪽수 상한 단위로 캐시한다.
"""
from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import tempfile
from functools import lru_cache
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TIMEOUT = 180  # 쪽당


def _tesseract() -> str | None:
    p = os.environ.get("G2B_TESSERACT")
    if p:
        return p if Path(p).exists() else None
    for c in (shutil.which("tesseract"), "/opt/homebrew/bin/tesseract", "/usr/local/bin/tesseract"):
        if c and Path(c).exists():
            return c
    return None


def langs() -> str:
    return os.environ.get("G2B_OCR_LANGS", "kor+eng")


def max_pages() -> int:
    try:
        return max(1, int(os.environ.get("G2B_OCR_MAX_PAGES", "10")))
    except ValueError:
        return 10


def cache_dir() -> Path:
    return Path(os.environ.get("G2B_OCR_CACHE", ROOT / "data" / "ocr_cache"))


@lru_cache(maxsize=8)
def _installed_langs(exe: str) -> frozenset[str]:
    try:
        p = subprocess.run([exe, "--list-langs"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return frozenset()
    lines = (p.stdout + p.stderr).splitlines()
    return frozenset(x.strip() for x in lines if x.strip() and " " not in x.strip() and not x.endswith(":"))


def status() -> tuple[bool, str]:
    """(사용 가능 여부, 사유)."""
    if os.environ.get("G2B_OCR", "1") == "0":
        return False, "OCR 꺼짐(G2B_OCR=0)"
    exe = _tesseract()
    if not exe:
        return False, "tesseract 없음"
    have = _installed_langs(exe)
    missing = [x for x in langs().split("+") if x not in have]
    if missing:
        return False, f"tesseract 언어 데이터 없음: {','.join(missing)}"
    return True, f"tesseract {langs()}"


def available() -> bool:
    return status()[0]


def _cache_path(data: bytes, kind: str) -> Path:
    h = hashlib.sha256(data).hexdigest()
    return cache_dir() / f"{h[:2]}/{h}.{langs()}.p{max_pages()}.{kind}.txt"


def _run_tesseract(img: Path) -> str:
    p = subprocess.run(
        [_tesseract(), str(img), "stdout", "-l", langs(), "--psm", "3"],
        capture_output=True, timeout=TIMEOUT,
    )
    if p.returncode != 0:
        raise RuntimeError(f"tesseract 실패: {p.stderr.decode('utf-8', 'replace')[:200]}")
    return p.stdout.decode("utf-8", "replace")


def _cached(data: bytes, kind: str, fn) -> tuple[str, str]:
    ok, why = status()
    if not ok:
        raise RuntimeError(f"OCR 불가({why})")
    cp = _cache_path(data, kind)
    if cp.exists():
        return cp.read_text(), "OCR 캐시"
    text = fn()
    cp.parent.mkdir(parents=True, exist_ok=True)
    cp.write_text(text)
    return text, f"OCR({langs()})"


def image_text(data: bytes, ext: str) -> tuple[str, str]:
    """그림 파일 OCR. (텍스트, 메모) 반환. 실패 시 예외."""
    def run():
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / f"in.{ext or 'png'}"
            p.write_bytes(data)
            return _run_tesseract(p)
    return _cached(data, "img", run)


def pdf_text(data: bytes) -> tuple[str, str]:
    """스캔 PDF OCR(앞 max_pages()쪽). pdftoppm(poppler) 필요."""
    def run():
        if not shutil.which("pdftoppm"):
            raise RuntimeError("pdftoppm 없음(스캔 PDF OCR 불가)")
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "in.pdf"
            src.write_bytes(data)
            subprocess.run(
                ["pdftoppm", "-r", "200", "-gray", "-f", "1", "-l", str(max_pages()), "-png", str(src), str(Path(td) / "pg")],
                check=True, capture_output=True, timeout=TIMEOUT * 2,
            )
            pages = sorted(Path(td).glob("pg*.png"))
            if not pages:
                raise RuntimeError("PDF 쪽 그림 변환 실패")
            return "\n\f\n".join(_run_tesseract(pg) for pg in pages)
    return _cached(data, "pdf", run)


def pdf_pages_text(data: bytes, pages: list[int]) -> tuple[dict[int, str], str]:
    """혼합 PDF 에서 텍스트 레이어가 없는 쪽만 OCR(쪽 번호는 0부터). (쪽→텍스트, 메모). 쪽수 상한은 max_pages()."""
    pages = sorted(pages)[: max_pages()]
    out: dict[int, str] = {}
    for i in pages:
        def run(i=i):
            if not shutil.which("pdftoppm"):
                raise RuntimeError("pdftoppm 없음(스캔 PDF OCR 불가)")
            with tempfile.TemporaryDirectory() as td:
                src = Path(td) / "in.pdf"
                src.write_bytes(data)
                subprocess.run(["pdftoppm", "-r", "200", "-gray", "-f", str(i + 1), "-l", str(i + 1), "-png", str(src),
                                str(Path(td) / "pg")], check=True, capture_output=True, timeout=TIMEOUT * 2)
                imgs = sorted(Path(td).glob("pg*.png"))
                return _run_tesseract(imgs[0]) if imgs else ""
        out[i], _ = _cached(data + f"#page{i}".encode(), "page", run)
    return out, f"OCR({langs()}) {len(out)}쪽"
