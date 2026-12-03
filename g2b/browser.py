"""별도 Chromium(Playwright)으로 나라장터 화면을 조작해 공고를 검색하고 첨부파일을 내려받는다.

- 검색: 화면이 쓰는 통합검색 요청을 같은 브라우저 세션 안에서 호출
- 상세: 화면의 검색 요청을 공고번호 조회로 바꿔 목록에 띄우고 행을 클릭해 상세 팝업을 연다.
  메인 화면은 처음 한 번만 열고, 이후에는 팝업을 닫고 검색 화면의 [검색] 버튼으로 다음 공고를 띄운다.
- 첨부: 상세 팝업의 '전체선택 → 다운로드' 버튼으로 받는다
로그인 없이 공개 화면만 사용한다.

  python -m g2b collect --since 1d                         # 최근 1일 물품 공고 전체(검색어 없음)
  python -m g2b collect --items 4010180601 --months 1      # 세부품명번호로 검색
  python -m g2b collect --keywords 냉난방기 전자칠판 --months 3 --per-keyword 5
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import os
import subprocess
import sys
import tempfile
import zlib
import signal
import threading
import unicodedata
import html
import json
import re
import time
import zipfile
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
RAW = DATA / "raw"
DETAIL = DATA / "detail"
NOTICES = DATA / "notices.jsonl"
HOME = "https://www.g2b.go.kr/"
SEARCH_URL = "/fi/fiu/fiua/UntySrch/srchBidPbanc.do"
SEARCH_MENU = '{"menuNo":"13670","menuCangVal":"FIUA002_01","bsneClsfCd":"%EC%97%85130020","scrnNo":"03850"}'
AREA_GOODS = "조070001"  # 물품(내자)
GAP = 1.5  # 나라장터 요청 사이 최소 간격(초)
MAX_ATTEMPT_LINES = 3
# 실행 상한(감사 25): 브라우저 안 fetch, 다운로드 시작·완료, 공고 1건. 전체 실행은 collect(max_seconds=)
FETCH_TIMEOUT_MS = 60_000          # fetch 한 번(AbortController)
FETCH_MAX_BYTES = 50 * 1024 * 1024  # 응답 본문 상한
DOWNLOAD_START_TIMEOUT_MS = 90_000  # 다운로드 시작 이벤트까지
DOWNLOAD_DONE_TIMEOUT = 300         # 다운로드 시작 후 저장 완료까지(초)
NOTICE_TIMEOUT = 600                # 공고(또는 사전규격) 1건 전체(초)
MAX_WORKERS = 4                     # 병렬 수집 작업자 상한(나라장터 부하)


class CollectTimeout(Exception):
    """deadline() 이 시간 초과로 던진다. label 로 어느 상한인지 구분."""

    def __init__(self, label: str, seconds: float):
        super().__init__(f"{label} 시간 초과({seconds:g}초)")
        self.label, self.seconds = label, seconds


_DEADLINES: list = []  # (마감 시각, label, 초) — 중첩 가능, 가장 이른 것으로 타이머를 맞춘다


def _arm():
    if not _DEADLINES:
        signal.setitimer(signal.ITIMER_REAL, 0)
        return
    at, _, _ = min(_DEADLINES, key=lambda x: x[0])
    signal.setitimer(signal.ITIMER_REAL, max(0.001, at - time.time()))


def _on_alarm(signum, frame):
    if not _DEADLINES:
        return
    at, label, sec = min(_DEADLINES, key=lambda x: x[0])
    if time.time() + 0.002 >= at:
        # 중간의 넓은 except 가 삼켜도 다시 울리도록 1초 뒤로 다시 맞춘 다음 던진다
        signal.setitimer(signal.ITIMER_REAL, 1.0)
        raise CollectTimeout(label, sec)
    _arm()


@contextlib.contextmanager
def deadline(seconds, label: str):
    """seconds 안에 끝나지 않으면 블록 안(블로킹 호출 포함)에 CollectTimeout 을 던진다.

    SIGALRM 을 쓰므로 주 스레드에서만 동작한다(그 밖에서는 상한 없이 그대로 실행).
    """
    if not seconds or seconds <= 0 or threading.current_thread() is not threading.main_thread() \
            or not hasattr(signal, "SIGALRM"):
        yield
        return
    entry = (time.time() + float(seconds), label, float(seconds))
    prev = signal.getsignal(signal.SIGALRM)
    if prev is not _on_alarm:
        signal.signal(signal.SIGALRM, _on_alarm)
    _DEADLINES.append(entry)
    _arm()
    try:
        yield
    finally:
        _DEADLINES.remove(entry)
        _arm()
        if not _DEADLINES and prev is not _on_alarm:
            signal.signal(signal.SIGALRM, prev or signal.SIG_DFL)


_CTRL = re.compile(r"[\x00-\x1f\x7f]")


def safe_filename(name: str | None, fallback: str, max_bytes: int = 200) -> str:
    """서버가 제안한 파일명을 저장용으로: 경로 구분자·'..'·제어문자 제거, 앞쪽 점 제거, 길이 제한(확장자 유지)."""
    n = unicodedata.normalize("NFC", str(name or ""))
    n = _CTRL.sub("", n).replace("/", "_").replace("\\", "_")
    n = re.sub(r"\.{2,}", ".", n).strip().lstrip(". ")
    if not n or n in (".", ".."):
        n = fallback
    if len(n.encode()) > max_bytes:
        stem, dot, ext = n.rpartition(".")
        ext = f".{ext}" if dot and len(ext.encode()) <= 16 else ""
        stem = stem if ext else n
        while len((stem + ext).encode()) > max_bytes:
            stem = stem[:-1]
        n = stem + ext
    return n  # 같은 공고를 실패로 기록한 줄이 이만큼 쌓이면 더 시도하지 않는다

# 사전규격공개: 발주 → 발주목록 화면(PRCA001_04)의 '사전규격공개' 검색과 상세(PRVA004_02)
PRESPEC_LIST_URL = "/pr/prc/prca/OderReq/selectOderReqList.do"
PRESPEC_LIST_MENU = '{"menuNo":"13713","menuCangVal":"PRCA001_04","bsneClsfCd":"%EC%97%85130025","scrnNo":"00963"}'
PRESPEC_DETAIL = "selectBfSpec.do"  # /pn/pnz/pnza/BfSpec/selectBfSpec.do {"dlParamM":{"bfSpecRegNo":...}}
PRESPEC_PREFIX = "PS-"  # notices.jsonl 의 bidNtceNo 앞에 붙여 본 공고와 id 가 겹치지 않게
ORDER_MENU_LINK = "mf_wfm_gnb_wfm_gnbMenu_genDepth1_0_genDepth2_0_btn_menuLvl2"  # 발주 > 발주목록

_TAG = re.compile(r"<[^>]+>")
# 화면 innerText·JS \s 와 맞추려고 지우는 보이지 않는 문자(BOM·폭 없는 공백)
_INVISIBLE = re.compile("[\ufeff\u200b\u200c\u200d\u2060]")


def _match_key(s: str) -> str:
    """목록 행 비교 키. JS 의 /\\s+/ 는 BOM 도 지우므로 Python 쪽도 같이 지운다."""
    return re.sub(r"\s+", "", _INVISIBLE.sub("", s or ""))


# 목록·첨부목록·공고 종류별 상세 조회(일반/공사/용역/다수공급자/민간/연계기관)
DETAIL_URL = re.compile(
    r"srchBidPbanc\.do|selectUntyAtchFileList\.do|/pn/pnp/pnp[en]/[^?]*(AnncMngV|PbancInfoList|PbancDtl|BidPbancDtl)[^?/]*\.do|/nn/nnb/[^?]*Detl\.do"
)
_DETAIL_ONLY = re.compile(r"AnncMngV|PbancInfoList|PbancDtl|BidPbancDtl|Detl\.do")
# 상세 팝업이 함께 부르는 부가 조회(발주계획·업무진행·계약요청). 상세 파일에 같이 남긴다.
_EXTRA = {
    "selectOderPlan.do": "_oderPlan",
    "srchWorkPrgs.do": "_workPrgs",
    "srchDmndSttusSql.do": "_ctrtDmnd",
}
_IGNORE = re.compile(r"kupload|fileUpload\.do|serverTime|suffix\.txt")

# 상세 엔드포인트 → 사람이 읽는 공고 종류
KIND_NAMES = {
    "selectItemAnncMngV.do": "표준",
    "selectMasPbancInfoList.do": "다수공급자",
    "selectBidPbancDetl.do": "민간",
    "selectLinkInstBidPbancDtl.do": "연계기관(첨부 없음)",
}
ATTACH_OK, ATTACH_NONE, ATTACH_FAIL = "받음", "원래 없음", "받지 못함"


def clean(s) -> str:
    """응답의 이중 이스케이프된 HTML을 평문으로."""
    if s is None:
        return ""
    s = html.unescape(html.unescape(str(s)))
    s = re.sub(r"(?i)<br\s*/?>|</p>", "\n", s)
    return _INVISIBLE.sub("", _TAG.sub("", s)).strip()


def _search_payload(keyword: str, start: str, end: str, page: int, rows: int, biz_no: str = "",
                    item_no: str = "") -> dict:
    """통합검색(입찰공고) 요청 본문. item_no 는 10자리 세부품명번호(dtlsItemNo)."""
    p = {
        "currentPage": page, "recordCountPerPage": str(rows), "srchSeCd": "", "saveTime": "",
        "untySrchSeCd": "", "bizNm": keyword, "bizNo": biz_no, "mindCd": "", "mindNm": "",
        "prcmMaagSeCd": "", "bizYmdDiv": "pbancDt", "bizYmd": "",
        "startBizYmd": start, "endBizYmd": end,
        "pbancInstUntyGrpNo": "", "pbancInstUntyGrpNm": "", "dmstUntyGrpNo": "", "dmstUntyGrpNm": "",
        "prcmBsneAreaCd": AREA_GOODS, "frcpYn": "N", "laseYn": "N", "rsrvYn": "N", "ctrtTyCd": "",
        "startInptDt": "", "endInptDt": "", "startPbancPstgDt": "", "endPbancPstgDt": "",
        "bidCtrtMthdCd": "", "slpRDdlnExclYn": "", "dtlsItemNo": item_no, "dtlsItemNm": "",
        "oderSrchItm01": "", "startPbancSrchItm03": "", "endPbancSrchItm03": "",
        "startPbancSrchItm02": "", "endPbancSrchItm02": "",
    }
    for i in range(1, 6):
        p[f"dmndSrchItm{i:02d}"] = ""
    for i in range(1, 16):
        p[f"pbancSrchItm{i:02d}"] = ""
        p[f"ctrtSrchItm{i:02d}"] = ""
    p.pop("pbancSrchItm03")
    return {"dlSrchParamM": p}


def _prespec_payload(start: str, end: str, page: int, rows: int, prespec_no: str = "", goods: bool = True) -> dict:
    """발주목록 화면의 사전규격공개(srchTy 0002) 검색 본문. goods=True 면 물품(prcmBsneSeCd 01)만."""
    p = {"srchTy": "0002", "srchTyNm": "", "bizNm": "", "tkcgSe": "", "picNm": "", "stepCd": "", "prssCd": "",
         "oderInstUntyGrpNo": "", "oderInstUntyGrpNm": "", "pbancInstUntyGrpNo": "", "pbancInstUntyGrpNm": "",
         "instSearchRangeYn": "", "pbancSearchRangeYn": "", "prgrsBgngYmd": start, "prgrsEndYmd": end,
         "currentPage": page, "recordCountPerPage": str(rows), "preSrchTy": "", "oderPlanPgstCd": "", "myPrnmYn": "",
         "dtlsPrnmNo": "", "dtlsPrnm": "", "itemClsfNo": "", "itemCfnm": "", "itemIdnfNm": "", "hskCd": "", "hskNm": "",
         "prcmBsneSeCd": "01" if goods else "", "ctknSeCd": "", "swBizTrgtYn": "", "specRlsYn": "",
         "bfSpecRegNo": prespec_no, "oderStYm": "", "oderEdYm": "", "lgdngCd": "", "extlPbfnCtrtDmndNo": "",
         "extlPbfnAsetDmndNoVal": ""}
    return {"dlOderReqSrchM": p}


def _dt14(s) -> str:
    """'2026/11/30 15:14' · '2026-11-30 15:13:59' → '20261130151400'."""
    d = re.sub(r"\D", "", str(s or ""))
    return (d + "000000")[:14] if len(d) >= 8 else ""


def prespec_meta(row: dict, detail: dict, label: str) -> dict:
    """사전규격 목록 항목 + 상세(selectBfSpec 응답) → notices.jsonl 한 줄(기존 키 + stage 등)."""
    m = detail.get("dlBfSpecM") or {}
    no = m.get("bfSpecRegNo") or row.get("oderPlanNo") or ""
    items = detail.get("dlBfSpecItemL") or []
    deadline = clean(m.get("opnnRegDdlnDt"))
    return {
        "bidNtceNo": PRESPEC_PREFIX + no, "bidNtceOrd": "000",
        "bidNtceNm": clean(m.get("bfSpecNm") or row.get("bizNm")),
        "dminsttNm": clean(m.get("dmstUntyGrpNm") or row.get("oderInstUntyGrpNm")),
        "ntceInsttNm": clean(m.get("pbancInstUntyGrpNm")),
        "bidNtceDt": _dt14(m.get("specRlsDt") or row.get("prcsYmd")),
        "cntrctCnclsMthdNm": "", "presmptPrce": str(m.get("alotBgtPrspAmt") or row.get("bgtSumAmt") or ""),
        "itemNm": ",".join(clean(i.get("dtlsPrnmNm")) for i in items),
        "noticeKind": "사전규격", "searchKeyword": label, "bidNtceDtlUrl": "",
        "maagSe": "공공", "upperInstCd": "", "dminsttCd": m.get("dmstUntyGrpNo") or row.get("oderInstUntyGrpNo") or "",
        "ntceInsttCd": m.get("pbancInstUntyGrpNo") or "",
        "stage": "사전규격", "prespecNo": no, "linkKey": no, "oderPlanNo": m.get("oderPlanNo") or "",
        "opinionDeadline": deadline, "opinionDeadlineDt": _dt14(deadline),
        "opinionCount": len(detail.get("dlBfSpecOpnnL") or []) if "dlBfSpecOpnnL" in detail else row.get("bfSpecOpnnCnt"),
        "itemNos": [i.get("dtlsPrnmNo") for i in items if i.get("dtlsPrnmNo")],
        "contact": {"inst": clean(m.get("pbancInstUntyGrpNm") or m.get("dmstUntyGrpNm")),
                    "dept": clean(row.get("tkcgDeptNm")), "name": clean(m.get("pbancBsneNm") or row.get("picNm")),
                    "tel": "" if clean(m.get("pbancBsneTel")) in ("", "-") else clean(m.get("pbancBsneTel")),
                    "fax": "", "email": "", "pbanc": {}},
    }


def link_from_notice_detail(detail: dict) -> dict:
    """본 공고 상세에서 사전규격·발주계획 연결 번호."""
    m = detail.get("dmItemMap") or {}
    w = detail.get("_workPrgs") or {}
    pre = m.get("bfSpecRegNo") or w.get("bfSpecRegNo") or ""
    plan = m.get("oderPlanUntyNo") or w.get("oderPlanNo") or (detail.get("_oderPlan") or {}).get("oderPlanNo") or ""
    return {"prespecNo": pre, "oderPlanNo": plan, "linkKey": pre}


def date_range(since_days: int | None = None, months: int = 3, now: datetime | None = None) -> tuple[str, str]:
    """검색 기간(YYYYMMDD, YYYYMMDD). since_days 가 있으면 오늘-N일 ~ 오늘."""
    end = now or datetime.now()
    start = end - timedelta(days=since_days) if since_days is not None else end - timedelta(days=30 * months)
    return start.strftime("%Y%m%d"), end.strftime("%Y%m%d")


def parse_since(s: str) -> int:
    """'1d', '3', '2w' → 일수."""
    m = re.fullmatch(r"\s*(\d+)\s*([dw]?)\s*", str(s).lower())
    if not m:
        raise ValueError(f"--since 형식은 1d, 7d, 2w 처럼: {s!r}")
    n = int(m.group(1))
    return n * 7 if m.group(2) == "w" else n


def kind_name(endpoint_url: str) -> str:
    ep = endpoint_url.rsplit("/", 1)[-1].split("?")[0]
    return KIND_NAMES.get(ep, f"기타({ep})")


def contact_from_detail(detail: dict) -> dict:
    """표준 상세의 dmItemList2(수요기관 담당) + dmItemMap(공고 담당) → contact."""
    out = {"inst": "", "dept": "", "name": "", "tel": "", "fax": "", "email": "", "pbanc": {}}
    l2 = (detail.get("dmItemList2") or [{}])[0] or {}
    tel = lambda v: "" if clean(v) in ("", "-", "--") else clean(v)  # noqa: E731
    out.update(inst=clean(l2.get("dmstUntyGrpNm")), dept=clean(l2.get("deptNm")), name=clean(l2.get("picNm")),
               tel=tel(l2.get("tlphNo")), fax=tel(l2.get("faxNo")), email=clean(l2.get("eml")))
    m = detail.get("dmItemMap") or {}
    if m:
        out["pbanc"] = {"inst": clean(m.get("pbancInstUntyGrpNm")), "dept": clean(m.get("pbancPicDeptNm")),
                        "name": clean(m.get("pbancPicNm")), "tel": tel(m.get("pbancPicTlphNo"))}
        if not out["inst"]:
            out["inst"] = clean(m.get("dmstUntyGrpNm"))
    if not any(v for k, v in out.items() if k != "pbanc"):  # 비표준: 응답에서 담당자 항목을 찾아본다
        found = {}

        def walk(o):
            if isinstance(o, dict):
                for k, v in o.items():
                    if isinstance(v, (dict, list)):
                        walk(v)
                    elif v and k not in found:
                        found[k] = v
            elif isinstance(o, list):
                for v in o:
                    walk(v)

        walk(detail.get("_raw") or [])
        pick = lambda *ks: next((clean(found[k]) for k in ks if found.get(k)), "")  # noqa: E731
        out.update(inst=pick("dmstUntyGrpNm", "dmstNm", "dminsttNm", "oderInstUntyGrpNm"),
                   dept=pick("deptNm", "dmstDeptNm", "picDeptNm", "pbancPicDeptNm"),
                   name=pick("picNm", "dmstPicNm", "pbancPicNm", "crdrNm"),
                   tel=tel(pick("tlphNo", "picTlphNo", "dmstTlphNo", "pbancPicTlphNo")),
                   email=pick("eml", "email"))
    return out


def classify_attach(kind: str, files: int, downloads: list, error: str, detail: dict,
                    got: int | None = None) -> tuple[str, str]:
    """(attach_state, 사유). 첨부 0개를 '받지 못함'과 '원래 없음'으로 나눈다. got: 실제 받은 파일 수(압축 안 포함)."""
    m = detail.get("dmItemMap") or {}
    if error:
        return ATTACH_FAIL, f"수집 오류: {error}"
    if kind.startswith("연계기관"):
        return ATTACH_FAIL, "연계기관 공고: 첨부가 원문 시스템에 있음(나라장터에 없음)"
    if files and downloads:
        if got is not None and got < files:
            return ATTACH_OK, f"일부만 받음({got}/{files})"
        return ATTACH_OK, ""
    if files:
        return ATTACH_FAIL, f"첨부 목록 {files}개가 있으나 내려받지 못함"
    if m.get("itemPbancUntyAtchFileNo"):
        return ATTACH_FAIL, "첨부 번호가 있으나 첨부 목록 응답이 없음"
    plan = detail.get("_oderPlan") or {}
    if plan.get("bfSpecRegList") or plan.get("dlSpecRlsRcrtPritmL"):
        return ATTACH_FAIL, "사전규격이 있음(사전규격 첨부는 수집하지 않음)"
    if m.get("ctrtDmndRcptNo") or (detail.get("_ctrtDmnd") or {}).get("bizNo"):
        return ATTACH_FAIL, "조달청 대행: 규격서가 계약요청 단계 자료에 있고 공개 화면에 첨부가 없음"
    if kind == "표준" or kind in ("다수공급자", "민간"):
        why = "공고에 첨부가 등록되지 않음"
        if plan:
            why += "(발주계획에도 첨부 없음)"
        return ATTACH_NONE, why
    return ATTACH_FAIL, f"첨부 여부를 판단하지 못한 공고 종류: {kind}"


def attach_complete(files: int, got: int | None, downloads: list, error: str, state: str | None = None) -> bool:
    """첨부를 빠짐없이 받았는지(감사 13). 상태 값('받음' 등)은 그대로 두고 이 값을 따로 남긴다."""
    if error or state == ATTACH_FAIL:
        return False
    if not files:
        return True  # 원래 없음
    return bool(downloads) and got is not None and got >= files


def detail_identity(detail: dict) -> tuple:
    """상세 응답에 적힌 (공고번호, 차수). 알 수 없으면 (None, None) — 감사 18."""
    m = detail.get("dmItemMap") or {}
    if m.get("bidPbancNo"):
        return m.get("bidPbancNo"), m.get("bidPbancOrd")
    for x in detail.get("_raw") or []:
        u = ((x.get("data") or {}).get("dlUntyBidPbancM")) or {}
        no_ord = u.get("bidPbancUntyNoOrd") or ""
        if "-" in no_ord:
            no, _, od = no_ord.rpartition("-")
            return no, od
    return None, None


def _count_zip(path: Path) -> int | None:
    try:
        with zipfile.ZipFile(path) as z:
            return sum(1 for i in z.infolist() if not i.is_dir())
    except (zipfile.BadZipFile, OSError):
        return None


class G2B:
    def __init__(self, headless: bool = True):
        from playwright.sync_api import sync_playwright

        self._pw = sync_playwright().start()
        self.browser = self._pw.chromium.launch(headless=headless)
        self.ctx = self.browser.new_context(
            locale="ko-KR", viewport={"width": 1500, "height": 1100}, accept_downloads=True
        )
        self.page = self.ctx.new_page()
        self._resp: list = []
        self._last_resp = 0.0
        self._override: dict | None = None
        self._ready = False  # 검색 결과 화면이 떠 있어 [검색] 버튼을 다시 쓸 수 있는지
        self._broken = False  # 시간 초과로 끊겨 브라우저를 다시 띄워야 하는지
        self._last_req = 0.0
        self.page.on("response", self._on_response)
        self.page.route("**" + SEARCH_URL, self._route_search)
        self._ps_override: str | None = None
        self._ps_ready = False  # 발주목록 화면이 사전규격공개 검색 상태로 떠 있는지
        self.page.route("**" + PRESPEC_LIST_URL, self._route_prespec)

    def close(self):
        self.browser.close()
        self._pw.stop()

    # ---- 내부 훅
    def _on_response(self, r):
        if r.request.resource_type in ("xhr", "fetch") and not _IGNORE.search(r.url):
            self._last_resp = time.time()
            try:
                self._resp.append((r.url, r.request.post_data, r.json()))
            except Exception:  # noqa: BLE001
                pass

    def _route_prespec(self, route, request):
        if self._ps_override and request.post_data:
            try:
                d = json.loads(request.post_data)
                d["dlOderReqSrchM"].update(bfSpecRegNo=self._ps_override, prgrsBgngYmd="", prgrsEndYmd="")
                return route.continue_(post_data=json.dumps(d, ensure_ascii=False))
            except (json.JSONDecodeError, KeyError, TypeError):
                pass
        route.continue_()

    def _route_search(self, route, request):
        if self._override is not None and request.post_data:
            route.continue_(post_data=json.dumps(self._override, ensure_ascii=False))
        else:
            route.continue_()

    def _pace(self):
        """요청 간격을 GAP 초 이상으로."""
        wait = GAP - (time.time() - self._last_req)
        if wait > 0:
            time.sleep(wait)
        self._last_req = time.time()

    def _home(self):
        self._pace()
        self.page.goto(HOME, wait_until="networkidle", timeout=90000)
        self.page.wait_for_timeout(1500)
        self._ready = False
        self._ps_ready = False

    def _post_json(self, url: str, payload: dict, menu: str, sid: str) -> dict:
        """화면과 같은 머리글로 같은 세션 안에서 POST. AbortController 시간 상한과 본문 크기 상한을 둔다."""
        script = """async ([url, pl, menu, sid, ms, cap]) => {
            const ac = new AbortController(); const t = setTimeout(() => ac.abort(), ms);
            try {
              const r = await fetch(url, {method:'POST', signal: ac.signal,
                  headers:{'Content-Type':'application/json;charset=UTF-8','Menu-Info':menu,'Usr-Id':'null','submissionid':sid},
                  body: JSON.stringify(pl)});
              const rd = r.body.getReader(); const parts = []; let n = 0;
              for (;;) { const {done, value} = await rd.read(); if (done) break;
                         n += value.length; if (n > cap) { ac.abort(); return [-1, 'too large']; } parts.push(value); }
              const buf = new Uint8Array(n); let o = 0; for (const p of parts) { buf.set(p, o); o += p.length; }
              return [r.status, new TextDecoder('utf-8').decode(buf)];
            } catch (e) { return [0, e && e.name == 'AbortError' ? 'timeout' : String(e)]; }
            finally { clearTimeout(t); } }"""
        with deadline(FETCH_TIMEOUT_MS / 1000 + 15, "브라우저 요청"):
            status, text = self.page.evaluate(script, [url, payload, menu, sid, FETCH_TIMEOUT_MS, FETCH_MAX_BYTES])
        if status == 0:
            raise RuntimeError(f"요청 시간 초과 또는 실패({url}): {str(text)[:120]}" if text != "timeout"
                               else f"요청 시간 초과({FETCH_TIMEOUT_MS // 1000}초, {url})")
        if status == -1:
            raise RuntimeError(f"응답이 너무 큼(>{FETCH_MAX_BYTES} 바이트, {url})")
        if status != 200:
            raise RuntimeError(f"요청 실패 {status}({url}): {str(text)[:200]}")
        return json.loads(text)

    # ---- 검색
    def search(self, keyword: str, start: str, end: str, limit: int = 100, item_no: str = "",
               biz_no: str = "") -> list[dict]:
        if not self.page.url.startswith(HOME):
            self._home()
        out, page, rows = [], 1, 100
        while len(out) < limit:
            payload = _search_payload(keyword, start, end, page, rows, biz_no=biz_no, item_no=item_no)
            self._pace()
            data = self._post_json(SEARCH_URL, payload, SEARCH_MENU, "totalSrchList")
            items = data.get("dlTotalSrchL") or []
            out += items
            total = (data.get("dlSetParamM") or {}).get("totalSize", 0)
            if not items or page * rows >= total:
                break
            page += 1
        return out[:limit]

    # ---- 사전규격
    def search_prespec(self, start: str, end: str, limit: int = 5000, goods: bool = True) -> list[dict]:
        """사전규격공개 목록(화면이 부르는 요청을 같은 세션에서 호출)."""
        if not self.page.url.startswith(HOME):
            self._home()
        out, page, rows = [], 1, 100
        while len(out) < limit:
            self._pace()
            items = self._post_json(PRESPEC_LIST_URL, _prespec_payload(start, end, page, rows, goods=goods),
                                    PRESPEC_LIST_MENU, "mf_wfm_container_smSearchOderReqLstList").get("dlOderReqL") or []
            out += items
            if not items or items[-1].get("nextRowYn") != "Y":
                break
            page += 1
        return out[:limit]

    def _open_prespec_list(self):
        """발주 > 발주목록 화면을 열고 '사전규격공개' 검색 유형을 고른다."""
        if not self.page.url.startswith(HOME) or not self.page.locator("#" + ORDER_MENU_LINK).count():
            self._home()
        self.page.evaluate("""() => [...document.querySelectorAll("button[id$='_close']")]
            .filter(e => e.offsetParent && /poup/.test(e.id)).forEach(b => b.click())""")
        self._pace()
        self.page.evaluate("id => document.getElementById(id).click()", ORDER_MENU_LINK)
        self.page.wait_for_selector("#mf_wfm_container_radSrchTy_input_1", state="attached", timeout=30000)
        self._quiet(2.0, 20)  # 화면이 열리며 보내는 기본 검색이 끝날 때까지(늦게 온 응답이 목록을 덮지 않게)
        self.page.evaluate("() => document.getElementById('mf_wfm_container_radSrchTy_input_1').click()")
        self._quiet(1.5, 10)
        self._ps_ready = True

    def _quiet(self, gap: float, cap: float):
        """XHR 응답이 gap 초 동안 없을 때까지(최대 cap 초) 기다린다."""
        t0 = time.time()
        self.page.wait_for_timeout(500)
        while time.time() - t0 < cap and time.time() - self._last_resp < gap:
            self.page.wait_for_timeout(300)

    def fetch_prespec(self, prespec_no: str) -> dict:
        """사전규격 상세 화면을 열고 첨부(규격서)를 받는다.

        반환: id, files, downloads, error, kind='사전규격', attach_state, attach_note, screen_files, zip_files,
              screen_deadline(화면의 의견등록마감일시), detail(selectBfSpec 응답), row(목록 항목)
        """
        from playwright.sync_api import TimeoutError as PWTimeout

        nid = f"{PRESPEC_PREFIX}{prespec_no}-000"
        dest = RAW / nid
        result = {"id": nid, "files": 0, "downloads": [], "error": "", "kind": "사전규격", "attach_state": "",
                  "attach_note": ""}
        try:
            if not self._ps_ready or not self.page.locator("#mf_wfm_container_btnS0001").count() \
                    or not self.page.locator("#mf_wfm_container_radSrchTy_input_1").count():
                self._open_prespec_list()
            self._ps_override = prespec_no
            n0 = len(self._resp)
            try:
                self._pace()
                self.page.evaluate("() => document.getElementById('mf_wfm_container_btnS0001').click()")
                t0 = time.time()
                lst = None
                while time.time() - t0 < 25 and lst is None:
                    self.page.wait_for_timeout(300)
                    lst = next((d for u, pd, d in self._resp[n0:]
                                if PRESPEC_LIST_URL in u and prespec_no in (pd or "")), None)
            finally:
                self._ps_override = None
            rows = (lst or {}).get("dlOderReqL") or []
            row = next((r for r in rows if r.get("oderPlanNo") == prespec_no), None)
            if row is None:
                self._ps_ready = False
                result["error"] = "사전규격 목록에 나타나지 않음"
                return result
            result["row"] = row
            # 목록 행의 '사업명' 칸을 누른다(그리드가 새 응답으로 다시 그려진 뒤)
            self.page.wait_for_function(
                """n => [...document.querySelectorAll("[id^='mf_wfm_container_gridView1_cell_0_']")]
                        .some(e => (e.textContent || '').trim() == n)""", arg=prespec_no, timeout=15000)
            self._resp.clear()
            self._pace()
            clicked = self.page.evaluate(
                """name => { const cells=[...document.querySelectorAll("[id^='mf_wfm_container_gridView1_cell_0_']")];
                    const norm = t => t.replace(/\\s+/g, '');
                    const ok = e => { const t = norm(e.innerText || ''); return t.length >= 6 && norm(name).startsWith(t.slice(0, 10)); };
                    const c12 = document.getElementById('mf_wfm_container_gridView1_cell_0_12');
                    const c = (c12 && ok(c12)) ? c12 : (cells.find(ok) || c12);
                    if (!c) return false; c.click(); return true }""", clean(row.get("bizNm")))
            if not clicked:
                result["error"] = "사전규격 목록 행을 누르지 못함"
                return result
            t0 = time.time()
            det = None
            while time.time() - t0 < 30:
                self.page.wait_for_timeout(300)
                det = next((d for u, _, d in self._resp if PRESPEC_DETAIL in u), None)
                if det and time.time() - self._last_resp > 1.8:
                    break
            if not det:
                self._ps_ready = False
                result["error"] = "사전규격 상세 응답 없음"
                return result
            got = (det.get("dlBfSpecM") or {}).get("bfSpecRegNo")
            if got and got != prespec_no:  # 감사 18 과 같은 검사
                self._ps_ready = False
                result["error"] = f"상세 사전규격번호 불일치(요청 {prespec_no}, 상세 {got})"
                return result
            result["detail"] = det
            result["screen_deadline"] = self.page.evaluate(
                """() => { // 화면 순서대로 잎 요소를 훑어 '의견등록마감일시' 다음에 나오는 첫 일시
                    const leaves = [...document.querySelectorAll("#mf_wfm_container *")].filter(e => !e.children.length);
                    const norm = e => (e.textContent || e.value || '').replace(/\\s+/g, ' ').trim();
                    const i = leaves.findIndex(e => norm(e).replace(/ /g, '') == '의견등록마감일시');
                    if (i < 0) return '';
                    const hit = leaves.slice(i + 1, i + 30).find(e => /^\\d{4}\\/\\d{2}\\/\\d{2} \\d{2}:\\d{2}$/.test(norm(e)));
                    return hit ? norm(hit) : '' }""")
            groups = _attach_groups(self._resp)
            files = [f for gr in groups for f in gr["files"]]
            result["files"] = len(files)
            result["sources"] = dict(Counter(gr["source"] for gr in groups for _ in gr["files"]))
            dest.mkdir(parents=True, exist_ok=True)
            screen = 0
            for n, gr in enumerate([gr for gr in groups if gr["files"] and gr["prefix"]], 1):
                if not self._reveal(gr["prefix"] + "btnFileDown"):
                    result["error"] += "첨부 다운로드 버튼이 보이지 않음; "
                    continue
                screen += self._check_all(gr["prefix"])
                self._download(gr["prefix"] + "btnFileDown", n, "공고", dest, result)
            zips = 0
            for name in result["downloads"]:
                zc = _count_zip(dest / name) if name.lower().endswith(".zip") else None
                zips += zc if zc is not None else 1
            result["screen_files"], result["zip_files"] = screen, zips
            if result["error"]:
                result["attach_state"], result["attach_note"] = ATTACH_FAIL, f"수집 오류: {result['error']}"
            elif files:
                result["attach_state"] = ATTACH_OK
                if zips < len(files):
                    result["attach_note"] = f"일부만 받음({zips}/{len(files)})"
            else:
                result["attach_state"], result["attach_note"] = ATTACH_NONE, "사전규격에 첨부가 등록되지 않음"
            result["attach_complete"] = attach_complete(len(files), zips, result["downloads"], result["error"],
                                                        result["attach_state"])
            # 목록으로 돌아가 다음 건을 준비
            self._pace()
            back = self.page.evaluate("""() => { const b = document.getElementById('mf_wfm_container_btnList');
                                                if (b) { b.click(); return true } return false }""")
            self.page.wait_for_timeout(1500)
            self._ps_ready = bool(back) and bool(self.page.evaluate(
                "() => { const r = document.getElementById('mf_wfm_container_radSrchTy_input_1'); return !!(r && r.checked) }"))
        except PWTimeout as ex:
            self._ps_ready = False
            result["error"] = result["error"] or f"시간 초과: {str(ex)[:120]}"
            result["attach_state"], result["attach_note"] = ATTACH_FAIL, f"수집 오류: {result['error']}"
        except Exception:
            self._ps_ready = False
            raise
        if not result["attach_state"]:
            result["attach_state"], result["attach_note"] = ATTACH_FAIL, f"수집 오류: {result['error']}"
        if result["error"]:
            result["attach_complete"] = False
        result.setdefault("attach_complete", False)
        return result

    # ---- 기관 유형
    def lookup_inst(self, name: str, unty_grp_no: str, cache: dict | None = None) -> dict:
        """수요기관 검색(공개 화면의 기관 찾기)으로 기관 유형을 조회. 못 찾으면 instType 이 빈 dict.

        cache(통합번호 → 결과)를 주면 먼저 보고, 조회 결과를 채운다.
        """
        if cache is not None and unty_grp_no in cache:
            return cache[unty_grp_no]
        name = clean(name)
        out = {k: "" for k in INST_KEYS}
        if not name or not unty_grp_no:
            return out
        if not self.page.url.startswith(HOME):
            self._home()
        for page in (1, 2, 3):
            self._pace()
            rows = self._post_json(INST_URL, {"dlParamM": {"recordCountPerPage": "100", "currentPage": page, "dmstCd": "",
                                                         "dmstNm": name, "cvlnDemaYn": "Y"}},
                                   INST_MENU, "FUUB008_01_wframe_popupCnts_sbmfnSrch").get("dlDmstSrchL") or []
            hit = pick_inst(rows, unty_grp_no)
            if hit:
                out = inst_from_row(hit)
                break
            if not rows or rows[-1].get("nextRowYn") != "Y":
                break
        if cache is not None:
            cache[unty_grp_no] = out
        return out

    # ---- 상세 + 첨부
    def _close_detail(self):
        self.page.evaluate(
            """() => { const b=[...document.querySelectorAll("button[id$='_close']")]
                 .filter(e => e.offsetParent && /^FIUA027_01/.test(e.id)); b.reverse().forEach(x => x.click()); }"""
        )
        self.page.wait_for_timeout(400)

    def _show_in_list(self, biz_no: str) -> list[dict]:
        """화면 목록에 해당 공고번호만 띄운다. 목록 응답 항목 반환."""
        self._override = _search_payload("", "", "", 1, 10, biz_no=biz_no)
        try:
            n0 = len(self._resp)
            if self._ready and self.page.locator("[id$='btnS0001']").count():
                self._close_detail()
                self._pace()
                self.page.evaluate("() => document.querySelector(\"[id$='btnS0001']\").click()")
            else:
                if not self.page.url.startswith(HOME) or not self.page.locator("[id$='btnBidPbancDtlSrch']").count():
                    self._home()
                self._pace()
                self.page.locator("[id$='btnBidPbancDtlSrch']").click()
            t0 = time.time()
            got = None
            while time.time() - t0 < 25 and got is None:
                self.page.wait_for_timeout(300)
                got = next((d for u, pd, d in self._resp[n0:]
                            if "srchBidPbanc.do" in u and biz_no in (pd or "")), None)
            if got is None:
                return []
            items = got.get("dlTotalSrchL") or []
            head = _match_key(clean(items[0].get("bizNm")))[:8] if items else ""
            self.page.wait_for_function(  # 목록이 새 응답으로 다시 그려질 때까지(이전 목록 행을 누르지 않게)
                """h => { const e=document.querySelector("[id$='grdTotalSrch_0_bizNm']");
                           return e && e.offsetParent && e.innerText.replace(/[\\s\\u200b\\u200c\\u200d\\u2060]+/g, '').includes(h) }""",
                arg=head, timeout=15000)
            self.page.wait_for_timeout(400)
            self._ready = True
            return got.get("dlTotalSrchL") or []
        finally:
            self._override = None

    def fetch_notice(self, biz_no: str, biz_ord: str = "000") -> dict:
        """공고 상세를 열고 첨부를 전부 내려받는다. 결과 요약 dict 반환.

        키: id, files, downloads, error, kind(사람이 읽는 종류), attach_state, attach_note,
            screen_files(화면 첨부 목록의 행 수), zip_files(받은 압축 안 파일 수), org(기관 정보), contact
        """
        from playwright.sync_api import TimeoutError as PWTimeout

        nid = f"{biz_no}-{biz_ord}"
        dest = RAW / nid
        result = {"id": nid, "files": 0, "downloads": [], "error": "", "kind": "", "attach_state": "",
                  "attach_note": ""}
        try:
            self._fetch(biz_no, biz_ord, dest, result)
        except PWTimeout as ex:
            self._ready = False
            result["error"] = result["error"] or f"시간 초과: {str(ex)[:120]}"
        except Exception:
            self._ready = False
            raise
        if result["error"] and (not result["kind"] or not result["attach_state"]):
            result["attach_state"], result["attach_note"] = ATTACH_FAIL, f"수집 오류: {result['error']}"
        result.setdefault("attach_complete", False)
        if result["error"]:
            result["attach_complete"] = False
        return result

    def _fetch(self, biz_no: str, biz_ord: str, dest: Path, result: dict):
        nid = result["id"]
        lst = self._show_in_list(biz_no)
        if not lst:
            self._ready = False
            result["error"] = "검색 결과에 공고가 나타나지 않음"
            return
        idx = next((i for i, it in enumerate(lst) if it.get("bizNo") == biz_no and it.get("bizOrd") == biz_ord), None)
        if idx is None:  # 감사 18: 다른 행을 열어 이 id 로 저장하지 않는다
            orders = sorted({str(it.get("bizOrd")) for it in lst if it.get("bizNo") == biz_no})
            result["available_orders"] = orders
            result["error"] = (f"요청한 공고번호·차수가 목록에 없음(목록의 차수: {', '.join(orders)})" if orders
                               else "요청한 공고번호가 목록에 없음")
            return
        row = lst[idx]
        result["org"] = org_from_item(row)

        before = set(self.page.evaluate(
            """() => [...document.querySelectorAll("input[id$='btnFileDown']")].map(e => e.id)"""
        ))
        self._resp.clear()
        self._pace()
        self.page.evaluate("i => document.querySelector(`[id$='grdTotalSrch_${i}_bizNm']`).click()", idx)
        # 상세 응답 대기: 상세 응답이 온 뒤 응답이 1.8초 이상 끊기면 다 온 것으로 본다
        t0 = time.time()
        details = []
        while time.time() - t0 < 30:
            self.page.wait_for_timeout(300)
            details = [(u, d) for u, _, d in self._resp if DETAIL_URL.search(u) and _DETAIL_ONLY.search(u)]
            if details and time.time() - self._last_resp > 1.8 and time.time() - t0 > 3:
                break
        if not details:
            self._ready = False
            result["error"] = "상세 화면 응답 없음"
            return
        std = next((d for u, d in details if "selectItemAnncMngV.do" in u), None)
        detail = dict(std) if std else {"_raw": [{"url": u, "data": d} for u, d in details]}
        got_no, got_ord = detail_identity(detail)
        if (got_no is not None and got_no != biz_no) or (got_ord is not None and got_ord != biz_ord):
            self._ready = False
            result["error"] = f"상세 공고번호·차수 불일치(요청 {biz_no}-{biz_ord}, 상세 {got_no}-{got_ord})"
            return
        result["kind"] = "표준" if std else kind_name(details[0][0])
        for u, _, d in self._resp:
            for ep, key in _EXTRA.items():
                if ep in u and key not in detail:
                    if key == "_oderPlan":
                        detail[key] = d.get("dlOderPlanM") or {}
                    elif key == "_workPrgs":
                        detail[key] = (d.get("dlWorkPrgsL") or [{}])[0]
                    else:
                        detail[key] = (d.get("dlTotalSrchL") or [{}])[0]
        if result["kind"].startswith("연계기관"):
            m = (details[0][1] or {}).get("dlUntyBidPbancM") or {}
            result["origin_url"] = m.get("linkInstPbncUrl") or m.get("linkInstPbancLnkUrl") or ""

        groups = _attach_groups(self._resp)
        files = [f for gr in groups for f in gr["files"]]
        result["files"] = len(files)
        result["sources"] = dict(Counter(gr["source"] for gr in groups for _ in gr["files"]))
        result["contact"] = contact_from_detail(detail)
        result["link"] = link_from_notice_detail(detail)
        detail["_org"] = {**result["org"], "contact": result["contact"]}
        dest.mkdir(parents=True, exist_ok=True)
        self._save_detail(nid, detail, files, dest)

        # 첨부 묶음(공고·발주계획 등)마다: 접힌 구역 펼치기 → 머리줄 전체선택 → 다운로드
        screen, zips, done_prefix = 0, 0, set()
        for n, gr in enumerate([gr for gr in groups if gr["files"] and gr["prefix"]], 1):
            prefix = gr["prefix"]
            done_prefix.add(prefix)
            if not self._reveal(prefix + "btnFileDown"):
                result["error"] += f"{gr['source']} 첨부 다운로드 버튼이 보이지 않음; "
                continue
            screen += self._check_all(prefix)
            self._download(prefix + "btnFileDown", n, gr["source"], dest, result)
        # 응답과 짝지을 수 없던 첨부 그리드(예외적): 화면에 보이는 것만 예전 방식으로
        btn_ids = self.page.evaluate(
            """() => [...document.querySelectorAll("[id*='popupCnts'] input[id$='btnFileDown']")]
                    .filter(e => e.offsetParent).map(e => e.id)"""
        )
        for n, bid in enumerate([b for b in btn_ids if b not in before and b[: -len("btnFileDown")] not in done_prefix],
                                len(done_prefix) + 1):
            checked = self._check_all(bid[: -len("btnFileDown")])
            if checked:
                screen += checked
                self._download(bid, n, "공고", dest, result)
        for name in result["downloads"]:
            zc = _count_zip(dest / name) if name.lower().endswith(".zip") else None
            zips += zc if zc is not None else 1
        result["screen_files"] = screen
        result["zip_files"] = zips
        result["attach_state"], result["attach_note"] = classify_attach(
            result["kind"], result["files"], result["downloads"], result["error"], detail, zips)
        result["attach_complete"] = attach_complete(result["files"], zips, result["downloads"], result["error"],
                                                    result["attach_state"])

    def _reveal(self, btn_id: str) -> bool:
        """접힌 구역(예: 발주계획) 안의 버튼이면 그 구역의 '펼치기' 토글을 눌러 보이게 한다."""
        for _ in range(4):
            state = self.page.evaluate(
                """id => { const btn = document.getElementById(id); if (!btn) return 'none';
                    if (btn.offsetParent) return 'ok';
                    const tg = [...document.querySelectorAll("[id^='FIUA027_01'] [id$='btnModuleToggle']")]
                      .filter(t => t.offsetParent && /펼치기/.test(t.innerText || t.value || ''))
                      .filter(t => { let a = t; for (let i = 0; i < 6 && a; i++) { a = a.parentElement;
                                     if (a && a.contains(btn)) return true; } return false; });
                    tg.forEach(t => t.click()); return tg.length ? 'clicked' : 'stuck' }""", btn_id)
            if state == "ok":
                return True
            if state in ("none", "stuck"):
                return False
            self.page.wait_for_timeout(1000)
        return False

    def _check_all(self, prefix: str) -> int:
        """첨부 그리드 머리줄의 전체선택을 누른다(화면에 그려지지 않은 행까지 선택됨). 그리드 행 수 반환."""
        return self.page.evaluate(
            """p => { const grid = document.getElementById(p + 'grdFile'); if (!grid) return 0;
                const h = [...grid.querySelectorAll("input[type=checkbox]")].find(c => /header__CHK/.test(c.id));
                const rows = [...document.querySelectorAll(`input[type=checkbox][id^='G_${p}grdFile']`)];
                if (h) { if (!h.checked) h.click(); } else { rows.forEach(c => { if (!c.checked) c.click(); }); }
                let n = rows.length;
                try { const c = (window.$p && $p.getComponentById) ? $p.getComponentById(p + 'grdFile') : null;
                      if (c && c.getRowCount) n = c.getRowCount(); } catch (e) {}
                return n }""", prefix)

    def _download(self, btn_id: str, n: int, source: str, dest: Path, result: dict):
        from playwright.sync_api import TimeoutError as PWTimeout

        try:
            self._pace()
            with self.page.expect_download(timeout=DOWNLOAD_START_TIMEOUT_MS) as dl:
                self.page.evaluate("id => document.getElementById(id).click()", btn_id)
            d = dl.value
        except PWTimeout:
            result["error"] += f"{source} 다운로드 시간 초과({n}); "
            return
        name = safe_filename(d.suggested_filename, f"download{n}.bin")
        if source == "공고":
            if name.lower() == "download.zip":
                name = f"첨부{n}.zip"
        else:  # 발주계획 등 공고 밖 첨부는 출처를 파일명 앞에 붙인다
            name = f"{source}{n}.zip" if name.lower() == "download.zip" else f"{source}_{name}"
        name = safe_filename(name, f"download{n}.bin")
        path = dest / name
        if path.resolve().parent != dest.resolve():  # 폴더 밖 쓰기 방지(이중 확인)
            result["error"] += f"{source} 첨부 파일명이 안전하지 않음({n}); "
            return
        try:
            with deadline(DOWNLOAD_DONE_TIMEOUT, "다운로드 완료"):
                d.save_as(path)
        except CollectTimeout as ex:
            if ex.label != "다운로드 완료":
                raise
            with contextlib.suppress(Exception), deadline(10, "다운로드 취소"):
                d.cancel()
            self._broken = True  # 브라우저 상태를 믿을 수 없으니 호출한 쪽이 새로 띄운다
            result["error"] += f"{source} 다운로드 완료 시간 초과({n}, {DOWNLOAD_DONE_TIMEOUT}초); "
            return
        if name not in result["downloads"]:
            result["downloads"].append(name)

    def _save_detail(self, nid: str, detail: dict, files: list[dict], dest: Path):
        DETAIL.mkdir(parents=True, exist_ok=True)
        extra_lines = _extra_lines(detail)
        if "_raw" in detail:  # 비표준 공고: 응답의 문자열 값을 모두 평문으로 남긴다
            detail["_files"] = files
            (DETAIL / f"{nid}.json").write_text(json.dumps(detail, ensure_ascii=False, indent=1))
            out, seen = [], set()

            def walk(o, key=""):
                if isinstance(o, dict):
                    for k, v in o.items():
                        walk(v, k)
                elif isinstance(o, list):
                    for v in o:
                        walk(v, key)
                elif isinstance(o, str) and 2 <= len(o) <= 4000 and not re.fullmatch(r"[\w+/=.:-]{40,}", o):
                    t = clean(o)
                    if t and t not in seen and re.search(r"[가-힣]", t):
                        seen.add(t)
                        out.append(f"{key}: {t}")

            walk(detail["_raw"])
            (dest / "00_공고상세.txt").write_text("\n".join(out + extra_lines))
            return
        m = dict(detail.get("dmItemMap") or {})
        m.pop("elctSgntVal", None)
        slim = {k: v for k, v in detail.items() if k != "dmItemMap"}
        slim["dmItemMap"] = m
        slim["_files"] = files
        (DETAIL / f"{nid}.json").write_text(json.dumps(slim, ensure_ascii=False, indent=1))
        # 탐지기가 읽을 수 있게 구조화 항목을 평문으로 남긴다
        lines = [
            f"공고명: {clean(m.get('bidPbancNm'))}",
            f"계약방법: {clean(m.get('bidCtrtMthdNm'))} / 낙찰방법: {clean(m.get('scsbdMthdNm'))}",
            f"제조여부: {clean(m.get('mnftrItemLmtYnNm'))}",
            f"제조제한내용: {clean(m.get('mnftrItemLmtCn'))}",
            f"업종제한: {clean(m.get('intpLmtCn'))}",
            f"물품분류제한: {clean(m.get('itemClsfBdngLmtAtrbNm'))}",
        ]
        for it in detail.get("dmItemItemList") or []:
            lines.append(
                f"품목: {clean(it.get('dtlsPrnmNm'))} ({it.get('dtlsPrnmNo')}) "
                f"수량 {it.get('prchsDtlItemQty')} {clean(it.get('prchsDtlItemUntValNm'))} / 규격: {clean(it.get('itemDtlSpecCn'))}"
            )
        (dest / "00_공고상세.txt").write_text("\n".join(lines + extra_lines))


def _extra_lines(detail: dict) -> list[str]:
    """발주계획(있으면)의 규격·수의계약 사유를 평문으로."""
    p = detail.get("_oderPlan") or {}
    if not p:
        return []
    out = [f"발주계획: {p.get('oderPlanNo', '')} {clean(p.get('bizNm'))} ({clean(p.get('prcmMthoSeCdNm'))})"]
    for k, label in (("itemSpecCn", "발주계획 규격"), ("itemUsagCn", "발주계획 용도"), ("pvctRsn", "수의계약 사유")):
        if clean(p.get(k)):
            out.append(f"{label}: {clean(p.get(k))}")
    return out


ATTACH_SOURCES = {"PBANC_BID_PBANC": "공고", "DMND_ODER_PLAN": "발주계획", "PBANC_BF_SPEC": "사전규격"}


def _attach_groups(resp: list) -> list[dict]:
    """selectUntyAtchFileList 응답들 → 첨부 묶음 [{prefix, source, untyAtchFileNo, files}].

    요청 본문의 kuploadId('wq_uuid_123_kupload_holder_upload')로 화면의 다운로드 버튼('wq_uuid_123_btnFileDown')을 찾는다.
    """
    out, seen_f = [], set()
    for u, pd, d in resp:
        if "selectUntyAtchFileList.do" not in u:
            continue
        try:
            m = json.loads(pd or "{}").get("dlUntyAtchFileM") or {}
        except (json.JSONDecodeError, AttributeError):
            m = {}
        kid = m.get("kuploadId") or ""
        prefix = kid[: -len("kupload_holder_upload")] if kid.endswith("kupload_holder_upload") else ""
        files = []
        for f in (d or {}).get("dlUntyAtchFileL") or []:
            k = (f.get("untyAtchFileNo"), f.get("atchFileSqno"), f.get("orgnlAtchFileNm"))
            if k not in seen_f:
                seen_f.add(k)
                files.append(f)
        tbl = m.get("tblNm") or ""
        # 표 이름을 모르는 경우: 대문자 표 이름(예: 계약 쪽)은 그대로, 그 밖(민간 공고의 'c' 등)은 공고 첨부로 본다
        source = ATTACH_SOURCES.get(tbl) or (tbl if re.fullmatch(r"[A-Z][A-Z0-9_]{3,}", tbl) else "공고")
        out.append({"prefix": prefix, "source": source,
                    "untyAtchFileNo": m.get("untyAtchFileNo") or "", "files": files})
    return out


def org_from_item(it: dict) -> dict:
    """검색 응답 항목의 기관 구분 정보."""
    return {
        "maagSe": clean(it.get("prcmMaagSeNm")),
        "upperInstCd": it.get("hghrkPbadmsStdInstCd") or "",
        "dminsttCd": it.get("dmstUntyGrpNo") or "",
        "ntceInsttCd": it.get("pbancInstUntyGrpNo") or "",
    }


# ---- 기관 유형(수요기관 검색 화면의 기관 정보)
# maagSe(검색 응답 prcmMaagSeNm)는 '조달관리구분'으로, 공고가 공공조달(나라장터 표준·연계기관 공고)인지
# 민간(나라장터 민간 이용 공고, /nn/ 엔드포인트)인지를 뜻한다. 기관이 공공기관인지가 아니다.
# 기관 유형은 수요기관 검색(selectDmstSrchList.do)의 jrdtSeCd(소관구분)·grpSeCd(단체구분)로 판단한다.
INST_URL = "/fu/fuu/fuub/DmstUntyDtl/selectDmstSrchList.do"
INST_MENU = '{"menuNo":"03170","menuCangVal":"FUUB008_01","bsneClsfCd":"%EC%97%85130024","scrnNo":"00588"}'
INST_CACHE = DATA / "inst_types.json"
JRDT_SE = {  # 공통코드 소11FU000 '소관구분코드'
    "소110001": "국가기관", "소110002": "지방자치단체", "소110003": "교육기관", "소110004": "공기업",
    "소110005": "준정부기관", "소110006": "기타공공기관", "소110007": "지방공기업", "소110008": "기타기관",
    "소110009": "정부투자기관", "소110010": "지자체 출자출연기관",
}
GRP_SE = {"단030004": "업체", "단030005": "기관", "단030006": "민간수요자", "단030007": "외자업체"}  # 단03FU000
INST_KEYS = ("instType", "instTypeNm", "instGrpSe", "instGrpSeNm", "instCd")


def inst_from_row(row: dict) -> dict:
    """수요기관 검색 응답 한 줄 → 기관 유형 항목."""
    j, g = row.get("jrdtSeCd") or "", row.get("grpSeCd") or ""
    return {"instType": j, "instTypeNm": JRDT_SE.get(j, ""), "instGrpSe": g, "instGrpSeNm": GRP_SE.get(g, ""),
            "instCd": row.get("instCd") or ""}


def pick_inst(rows: list, unty_grp_no: str) -> dict | None:
    """검색 결과 중 수요기관 통합번호(dmstUntyGrpNo)가 같은 줄. 없으면 None."""
    return next((r for r in rows or [] if r.get("untyGrpNo") == unty_grp_no), None)


def _load_inst_cache(path: Path | None = None) -> dict:
    path = INST_CACHE if path is None else path
    try:
        return json.loads(path.read_text()) if path.exists() else {}
    except (OSError, json.JSONDecodeError):
        return {}


@contextlib.contextmanager
def _file_lock(path: Path):
    """여러 수집 프로세스(--workers)가 같은 파일을 쓸 때 쓰는 배타 잠금(path + '.lock')."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(str(path) + ".lock", "a") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def _save_inst_cache(cache: dict, path: Path | None = None):
    """디스크에 있는 캐시와 합쳐 저장한다(동시에 도는 다른 작업자가 넣은 기관을 지우지 않게)."""
    path = INST_CACHE if path is None else path
    with _file_lock(path):
        merged = {**_load_inst_cache(path), **cache}
        tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(merged, ensure_ascii=False, indent=1))
        tmp.replace(path)


def append_notice(meta: dict, path: Path | None = None):
    """notices.jsonl 에 한 줄 추가. 병렬 수집에서 줄이 섞이지 않게 잠근다."""
    path = NOTICES if path is None else path
    line = json.dumps(meta, ensure_ascii=False) + "\n"
    with _file_lock(path), path.open("a") as fh:
        fh.write(line)


def shard_of(nid: str, n: int) -> int:
    """공고 id → 작업자 번호(0..n-1). 프로세스와 실행이 달라도 같은 값(crc32)."""
    return zlib.crc32(nid.encode()) % n


def parse_shard(s: str) -> tuple[int, int]:
    m = re.fullmatch(r"(\d+)/(\d+)", s or "")
    if not m or not (0 <= int(m.group(1)) < int(m.group(2))):
        raise ValueError(f"--shard 는 k/n 형식(0 <= k < n): {s!r}")
    return int(m.group(1)), int(m.group(2))


def to_meta(it: dict, keyword: str) -> dict:
    return {
        "bidNtceNo": it.get("bizNo"), "bidNtceOrd": it.get("bizOrd"),
        "bidNtceNm": clean(it.get("bizNm")),
        "dminsttNm": clean(it.get("dmstUntyGrpNm")), "ntceInsttNm": clean(it.get("pbancInstUntyGrpNm")),
        "bidNtceDt": it.get("pbancPstgDt"), "cntrctCnclsMthdNm": clean(it.get("bidCtrtMthdNm")),
        "presmptPrce": it.get("pbancSrchItm03"), "itemNm": clean(it.get("dtlsItemNm")),
        "noticeKind": clean(it.get("pbancSrchItm11")), "searchKeyword": keyword, "bidNtceDtlUrl": "",
        **org_from_item(it),
    }


def load_seen(path: Path | None = None) -> tuple[set, Counter]:
    """(건너뛸 공고 id, 실패 기록 줄 수). 마지막 줄이 재시도 가능한 실패면 건너뛰지 않는다."""
    path = NOTICES if path is None else path
    last, fails = {}, Counter()
    if path.exists():
        for line in path.read_text().splitlines():
            if not line.strip():
                continue
            try:
                j = json.loads(line)
            except json.JSONDecodeError:
                continue
            nid = f"{j.get('bidNtceNo')}-{j.get('bidNtceOrd')}"
            last[nid] = j
            if (j.get("fetch") or {}).get("retry"):
                fails[nid] += 1
    seen = {nid for nid, j in last.items()
            if not (j.get("fetch") or {}).get("retry") or fails[nid] >= MAX_ATTEMPT_LINES}
    return seen, fails


def save_prespec(nid: str, meta: dict, detail: dict, row: dict):
    """사전규격 상세를 data/detail/<id>.json 과 data/raw/<id>/00_공고상세.txt 로 남긴다."""
    DETAIL.mkdir(parents=True, exist_ok=True)
    dest = RAW / nid
    dest.mkdir(parents=True, exist_ok=True)
    out = dict(detail)
    out["_row"] = row
    out["_org"] = {k: meta.get(k) for k in ("maagSe", "upperInstCd", "dminsttCd", "ntceInsttCd", *INST_KEYS, "contact")}
    out["_stage"] = "사전규격"
    (DETAIL / f"{nid}.json").write_text(json.dumps(out, ensure_ascii=False, indent=1))
    m = detail.get("dlBfSpecM") or {}
    lines = [
        f"사전규격명: {clean(m.get('bfSpecNm'))}",
        "단계: 사전규격 공개(입찰공고 전)",
        f"사전규격등록번호: {m.get('bfSpecRegNo', '')} / 발주계획번호: {m.get('oderPlanNo') or ''}",
        f"수요기관: {clean(m.get('dmstUntyGrpNm'))} / 공고기관: {clean(m.get('pbancInstUntyGrpNm'))}",
        f"업무구분: {clean(m.get('prcmBsneSeCdNm'))} / 배정예산: {m.get('alotBgtPrspAmt') or ''}원",
        f"공개일시: {clean(m.get('specRlsDt'))} / 의견등록마감일시: {clean(m.get('opnnRegDdlnDt'))}",
        f"납품기한: {m.get('dlvgdsTermYmd') or ''} / 수의계약대상: {clean(m.get('pvctTrgtYnNm'))} {clean(m.get('pvctRsn'))}".rstrip(),
        f"등록된 의견: {len(detail.get('dlBfSpecOpnnL') or [])}건",
    ]
    for it in detail.get("dlBfSpecItemL") or []:
        lines.append(f"품목: {clean(it.get('dtlsPrnmNm'))} ({it.get('dtlsPrnmNo')}) 수량 {it.get('itemQty')} / 분류: {clean(it.get('itemCfnm'))}")
    for o in detail.get("dlBfSpecOpnnL") or []:
        vals = [clean(v) for k, v in o.items() if isinstance(v, str) and re.search(r"[가-힣]", clean(v))]
        if vals:
            lines.append("의견: " + " / ".join(vals)[:1000])
    (dest / "00_공고상세.txt").write_text("\n".join(lines))


NID_RE = re.compile(r"[A-Z0-9]{8,}-\d{3}")


def _queries(since_days, keywords, items, nids=None) -> list[tuple[str, str, str, str]]:
    """(라벨, 검색어, 세부품명번호, 공고 id) 목록. nids 가 있으면 공고 id 하나당 공고번호 검색 하나."""
    if nids:
        return [(f"공고:{n}", "", "", n) for n in nids]
    return [(*q, "") for q in _queries_kw(since_days, keywords, items)]


def _queries_kw(since_days, keywords, items) -> list[tuple[str, str, str]]:
    keywords, items = list(keywords or []), list(items or [])
    if keywords and items:
        return [(f"{k}+품명:{i}", k, i) for k in keywords for i in items]
    if keywords:
        return [(k, k, "") for k in keywords]
    if items:
        return [(f"품명:{i}", "", i) for i in items]
    if since_days is not None:
        return [(f"since:{since_days}d", "", "")]
    raise ValueError("--since, --keywords, --items 중 하나는 필요하다")


def _is_retryable(r: dict) -> bool:
    e = r.get("error") or ""
    return bool(e) and (not r.get("kind") or "시간 초과" in e or "Error" in e)


def _close_quietly(g):
    with contextlib.suppress(Exception), deadline(30, "브라우저 닫기"):
        g.close()


def _restart(g, headless=True):
    """시간 초과로 상태를 믿을 수 없게 된 브라우저를 닫고 새로 띄운다."""
    _close_quietly(g)
    return G2B(headless=headless)


def collect(since_days=None, keywords=None, items=None, months=3, per_keyword=None, limit=None,
            headless=True, dry_run=False, log=print, stage="notice", prespec_nos=None, max_seconds=None,
            shard: tuple[int, int] | None = None, nids: list[str] | None = None) -> dict:
    """공고 검색 → 새 공고만 상세·첨부 수집 → data/notices.jsonl 에 한 줄씩 추가.

    max_seconds: 전체 실행 시간 상한(초). 넘으면 진행 중인 공고를 끊고 budget_hit=True 로 돌아온다.
    shard: (k, n) 이면 shard_of(id, n) == k 인 공고만 받는다(collect_parallel 의 작업자 하나).
    nids: 공고 id(공고번호-차수) 목록. 공고번호로 검색해 그 차수만 받는다(평가셋 원문 복원 등). 기간은 months.
    반환: {"new", "failed", "skipped", "searched", "candidates", "attach_state", "kinds", "ids", "failed_ids", ...}
    """
    if stage == "prespec":
        return collect_prespec(since_days=since_days, months=months, limit=limit, headless=headless,
                               dry_run=dry_run, log=log, prespec_nos=prespec_nos, max_seconds=max_seconds)
    for it in items or []:
        if not re.fullmatch(r"\d{10}", str(it)):
            raise ValueError(f"세부품명번호는 10자리 숫자: {it!r}")
    for n in nids or []:
        if not NID_RE.fullmatch(str(n)):
            raise ValueError(f"공고 id 는 공고번호-차수(예: R26BK01864924-000): {n!r}")
    if nids and shard:  # 자기 몫만 검색한다
        nids = [n for n in nids if shard_of(n, shard[1]) == shard[0]]
    queries = _queries(since_days, keywords, items, nids)
    s, e = date_range(None if nids else since_days, months)
    seen, _ = load_seen(NOTICES)
    DATA.mkdir(exist_ok=True)
    summary = {"period": [s, e], "queries": [q[0] for q in queries], "searched": 0, "candidates": 0,
               "new": 0, "failed": 0, "skipped": 0, "skipped_cancel": 0, "pending": 0, "other_shard": 0,
               "attach_state": Counter(), "kinds": Counter(), "ids": [], "failed_ids": [], "dry_run": dry_run}
    t_start = time.time()
    g = G2B(headless=headless)
    total_fetched = 0
    inst_cache = _load_inst_cache()
    run_limit = contextlib.ExitStack()
    try:
        run_limit.enter_context(deadline(max_seconds, "실행"))
        for label, kw, item, want in queries:
            if limit is not None and total_fetched >= limit:
                break
            if want and want in seen:
                summary["skipped"] += 1
                continue
            if want:
                no, ord_ = want.split("-")
                rows = g.search("", s, e, limit=100, biz_no=no)
                found = [it for it in rows if f"{it.get('bizNo')}-{it.get('bizOrd')}" == want]
                same = [it for it in rows if it.get("bizNo") == no]
                if not found and same:
                    # 검색은 최신 차수만 주고, 공개 화면은 예전 차수 상세를 열지 않는다(실측). 최신 차수로 대신 받지 않는다.
                    latest = max(same, key=lambda it: str(it.get("bizOrd")))
                    kind = clean(latest.get("pbancSrchItm11"))
                    summary.setdefault("not_found", []).append(want)
                    summary.setdefault("newer_order", {})[want] = f"{latest.get('bizOrd')} {kind}".strip()
                    log(f"[{label}] 예전 차수는 공개 화면에서 열 수 없음 — 최신 차수 {latest.get('bizOrd')}({kind})", flush=True)
                    continue
                if not found:
                    summary.setdefault("not_found", []).append(want)
                    log(f"[{label}] 검색 결과 없음({s}~{e})", flush=True)
                    continue
            else:
                found = g.search(kw, s, e, limit=300 if kw else 5000, item_no=item)
            cands = [it for it in found if want or "취소" not in clean(it.get("pbancSrchItm11"))]
            summary["searched"] += len(found)
            summary["skipped_cancel"] += len(found) - len(cands)
            summary["candidates"] += len(cands)
            if not want:
                log(f"[{label}] {s}~{e} 검색 {len(found)}건, 후보 {len(cands)}건", flush=True)
            done = 0
            for it in cands:
                meta = to_meta(it, label)
                nid = f"{meta['bidNtceNo']}-{meta['bidNtceOrd']}"
                if shard and shard_of(nid, shard[1]) != shard[0]:
                    summary["other_shard"] += 1
                    continue
                if nid in seen:
                    summary["skipped"] += 1
                    continue
                if (per_keyword is not None and done >= per_keyword) or (limit is not None and total_fetched >= limit):
                    summary["pending"] += 1
                    continue
                if dry_run:
                    summary["pending"] += 1
                    seen.add(nid)
                    continue
                r = None
                for attempt in (1, 2):  # 실패 시 1회 재시도(메인 화면부터 다시)
                    try:
                        with deadline(NOTICE_TIMEOUT, "공고"):
                            r = g.fetch_notice(meta["bidNtceNo"], meta["bidNtceOrd"])
                    except CollectTimeout as ex:
                        if ex.label != "공고":
                            raise
                        r = {"id": nid, "files": 0, "downloads": [], "kind": "",
                             "error": f"공고 1건 시간 초과({NOTICE_TIMEOUT}초)",
                             "attach_state": ATTACH_FAIL, "attach_note": "수집 오류", "attach_complete": False}
                        g = _restart(g, headless)
                    except Exception as ex:  # noqa: BLE001
                        r = {"id": nid, "files": 0, "downloads": [], "kind": "",
                             "error": f"{type(ex).__name__}: {str(ex)[:150]}",
                             "attach_state": ATTACH_FAIL, "attach_note": "수집 오류", "attach_complete": False}
                    if getattr(g, "_broken", False):
                        g = _restart(g, headless)
                    if not _is_retryable(r) or attempt == 2:
                        break
                    log(f"  {nid} 재시도: {r['error']}", flush=True)
                    g._ready = False
                    time.sleep(3)
                if attempt == 2:
                    r["attempts"] = 2
                if _is_retryable(r):
                    r["retry"] = True
                meta["contact"] = r.pop("contact", {}) or {}
                if meta["contact"] and not meta["contact"].get("inst"):
                    meta["contact"]["inst"] = meta.get("dminsttNm") or ""
                org = r.pop("org", None) or {}
                for k, v in org.items():  # 검색 목록에 없던 값만 상세 조회 결과로 채운다
                    if v and not meta.get(k):
                        meta[k] = v
                if r.get("origin_url"):
                    meta["bidNtceDtlUrl"] = r["origin_url"]
                link = r.pop("link", None) or {}
                if link.get("prespecNo") or link.get("oderPlanNo"):
                    meta.update(link)
                meta["stage"] = "입찰공고"
                try:
                    meta.update(g.lookup_inst(meta.get("dminsttNm"), meta.get("dminsttCd"), inst_cache))
                except Exception as ex:  # noqa: BLE001 — 기관 조회 실패가 수집을 막지 않게
                    log(f"  {nid} 기관 유형 조회 실패: {type(ex).__name__}: {str(ex)[:100]}", flush=True)
                meta["fetch"] = r
                append_notice(meta)
                seen.add(nid)
                done += 1
                total_fetched += 1
                summary["attach_state"][r.get("attach_state") or "?"] += 1
                summary["kinds"][r.get("kind") or "?"] += 1
                if r.get("error"):
                    summary["failed"] += 1
                    summary["failed_ids"].append(nid)
                else:
                    summary["new"] += 1
                    summary["ids"].append(nid)
                log(f"  {nid} [{r.get('kind')}/{r.get('attach_state')}] 목록 {r['files']} 화면 {r.get('screen_files', '-')}"
                    f" 받음 {r['downloads']} {r['error']} | {meta['bidNtceNm'][:40]}", flush=True)
    except CollectTimeout as ex:
        if ex.label != "실행":
            raise
        summary["budget_hit"] = True
        summary["note"] = f"실행 시간 상한({max_seconds}초) 도달 — 남은 공고는 다음 실행에서"
        log(f"  {summary['note']}", flush=True)
    finally:
        run_limit.close()
        _close_quietly(g)
        if inst_cache and not dry_run:
            _save_inst_cache(inst_cache)
    summary["attach_state"] = dict(summary["attach_state"])
    summary["kinds"] = dict(summary["kinds"])
    summary["elapsed_sec"] = round(time.time() - t_start, 1)
    return summary


_SUM_KEYS = ("searched", "candidates", "new", "failed", "skipped", "skipped_cancel", "pending", "other_shard")


def merge_summaries(parts: list[dict]) -> dict:
    """작업자별 collect 요약을 하나로. 검색 건수는 작업자마다 같은 검색을 했으므로 최댓값을 쓴다."""
    out = {"new": 0, "failed": 0, "skipped": 0, "pending": 0, "attach_state": Counter(), "kinds": Counter(),
           "ids": [], "failed_ids": [], "workers": len(parts)}
    for r in parts:
        for k in ("new", "failed", "pending"):
            out[k] += int(r.get(k) or 0)
        for k in ("attach_state", "kinds"):
            out[k].update(r.get(k) or {})
        out["ids"] += r.get("ids") or []
        if r.get("not_found"):
            out.setdefault("not_found", []).extend(r["not_found"])
        out["failed_ids"] += r.get("failed_ids") or []
        if r.get("budget_hit"):
            out["budget_hit"] = True
            out["note"] = r.get("note")
        if r.get("period"):
            out["period"] = r["period"]
        if r.get("dry_run"):
            out["dry_run"] = True
    # 이미 받은 공고·취소공고·검색 수는 작업자 모두가 같은 목록을 보므로 작업자 수만큼 겹친다.
    # 건너뜀은 자기 몫만 세므로 합하고, 나머지는 한 작업자 값을 쓴다.
    out["skipped"] = sum(int(r.get("skipped") or 0) for r in parts)
    for k in ("searched", "candidates", "skipped_cancel"):
        out[k] = max((int(r.get(k) or 0) for r in parts), default=0)
    out["attach_state"] = dict(out["attach_state"])
    out["kinds"] = dict(out["kinds"])
    out["errors"] = [r["error"] for r in parts if r.get("error")]
    return out


def collect_parallel(workers: int, since_days=None, keywords=None, items=None, months=3, per_keyword=None,
                     limit=None, headless=True, dry_run=False, log=print, max_seconds=None, stage="notice",
                     prespec_nos=None, nids=None) -> dict:
    """작업자(브라우저) workers 개로 나눠 수집한다. 공고 id 의 crc32 로 나누므로 작업자끼리 겹치지 않는다.

    각 작업자는 별도 프로세스(python -m g2b collect --shard k/n)다. 사전규격(stage=prespec)과 workers<=1 은
    기존 collect 로 한 번에 받는다. limit 는 작업자 수로 나눠(올림) 넘긴다. 반환 형식은 collect 와 같다.
    """
    if workers <= 1 or stage != "notice":
        return collect(since_days=since_days, keywords=keywords, items=items, months=months, per_keyword=per_keyword,
                       limit=limit, headless=headless, dry_run=dry_run, log=log, stage=stage,
                       prespec_nos=prespec_nos, max_seconds=max_seconds, nids=nids)
    t_start = time.time()
    per_limit = None if limit is None else max(1, -(-int(limit) // workers))
    per_kw = None if per_keyword is None else max(1, -(-int(per_keyword) // workers))
    tmpdir = Path(tempfile.mkdtemp(prefix="g2b-collect-"))
    nid_file = None
    if nids:
        nid_file = tmpdir / "nids.txt"
        nid_file.write_text("\n".join(nids) + "\n")
    procs = []
    for k in range(workers):
        out = tmpdir / f"w{k}.json"
        cmd = [sys.executable, "-m", "g2b", "collect", "--shard", f"{k}/{workers}", "--summary-json", str(out)]
        if nid_file:
            cmd += ["--nids-file", str(nid_file), "--months", str(months)]
        elif since_days is not None:
            cmd += ["--since", f"{int(since_days)}d"]
        else:
            cmd += ["--months", str(months)]
        if keywords:
            cmd += ["--keywords", *keywords]
        if items:
            cmd += ["--items", *items]
        if per_kw is not None:
            cmd += ["--per-keyword", str(per_kw)]
        if per_limit is not None:
            cmd += ["--limit", str(per_limit)]
        if max_seconds:
            cmd += ["--max-seconds", str(int(max_seconds))]
        if dry_run:
            cmd.append("--dry-run")
        if not headless:
            cmd.append("--headed")
        p = subprocess.Popen(cmd, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1,
                             env={**os.environ, "PYTHONUNBUFFERED": "1"})
        procs.append((k, p, out))
        time.sleep(2)  # 메인 화면 첫 접속을 조금씩 어긋나게

    def pump(k, p):
        for line in p.stdout:
            try:
                log(f"[w{k}] {line.rstrip()}", flush=True)
            except Exception:  # noqa: BLE001 — 시간 예산 초과 등은 주 스레드가 처리
                pass

    threads = [threading.Thread(target=pump, args=(k, p), daemon=True) for k, p, _ in procs]
    for t in threads:
        t.start()
    parts = []
    try:
        for k, p, out in procs:
            rc = p.wait()
            try:
                parts.append(json.loads(out.read_text()))
            except (OSError, json.JSONDecodeError):
                parts.append({"error": f"작업자 {k} 요약 없음(종료 코드 {rc})"})
    finally:
        for _, p, _ in procs:
            if p.poll() is None:
                p.terminate()
                try:
                    p.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    p.kill()
        for t in threads:
            t.join(timeout=5)
    r = merge_summaries(parts)
    r["elapsed_sec"] = round(time.time() - t_start, 1)
    r["dry_run"] = dry_run
    for e in r["errors"]:
        log(f"  {e}", flush=True)
    return r


def _dminstt_from_detail(nid: str) -> str:
    """옛 행에 dminsttCd 가 없을 때 data/detail 에서 수요기관 통합번호를 찾는다."""
    p = DETAIL / f"{nid}.json"
    try:
        d = json.loads(p.read_text())
    except (OSError, json.JSONDecodeError):
        return ""
    c = (d.get("dmItemMap") or {}).get("dmstUntyGrpNo") or ((d.get("dmItemList2") or [{}])[0] or {}).get("dmstUntyGrpNo")
    for x in d.get("_raw") or []:
        m = (x.get("data") or {}).get("dlUntyBidPbancM") or {}
        c = c or m.get("dmstUntyGrpNo") or m.get("oderInstUntyGrpNo")
    return c or ""


def correction_rows(last_rows: dict, lookup) -> list[dict]:
    """기관 유형이 없는 마지막 줄들에 대해 보정 줄을 만든다. lookup(name, untyGrpNo) -> dict.

    보정 줄 = 마지막 줄 복사 + instType 등 + (없던) dminsttCd, maagSe + _corrected(바뀐 키 목록).
    maagSe 는 공고 종류에서 다시 계산한다(민간 공고 → '민간', 그 밖 → '공공').
    """
    out = []
    for nid, r in last_rows.items():
        if r.get("instType"):
            continue
        new = dict(r)
        changed = []
        if not new.get("dminsttCd"):
            c = _dminstt_from_detail(nid)
            if c:
                new["dminsttCd"] = c
                changed.append("dminsttCd")
        if not new.get("maagSe"):
            kind = (r.get("fetch") or {}).get("kind") or ""
            new["maagSe"] = "민간" if kind in ("민간", "selectBidPbancDetl.do") else "공공"
            changed.append("maagSe")
        info = lookup(new.get("dminsttNm") or "", new.get("dminsttCd") or "") if new.get("dminsttCd") else {}
        if info and info.get("instType"):
            new.update(info)
            changed += list(INST_KEYS)
        if changed:
            new["_corrected"] = changed
            out.append(new)
    return out


def backfill_inst(headless=True, limit=None, log=print) -> dict:
    """notices.jsonl 의 기존 행에 기관 유형을 붙인 보정 줄을 덧붙인다(기존 줄은 그대로)."""
    last = {}
    if NOTICES.exists():
        for line in NOTICES.read_text().splitlines():
            if line.strip():
                try:
                    j = json.loads(line)
                except json.JSONDecodeError:
                    continue
                last[f"{j.get('bidNtceNo')}-{j.get('bidNtceOrd')}"] = j
    todo = {k: v for k, v in last.items() if not v.get("instType")}
    if limit is not None:
        todo = dict(list(todo.items())[:limit])
    cache = _load_inst_cache()
    g = G2B(headless=headless)
    try:
        rows = correction_rows(todo, lambda n, c: g.lookup_inst(n, c, cache))
    finally:
        g.close()
        _save_inst_cache(cache)
    with NOTICES.open("a") as fh:
        for r in rows:
            fh.write(json.dumps(r, ensure_ascii=False) + "\n")
    dist = Counter(r.get("instTypeNm") or "(못 찾음)" for r in rows)
    log(f"보정 줄 {len(rows)}개 추가 (대상 {len(todo)}건) · 기관 유형 {dict(dist)}")
    return {"targets": len(todo), "appended": len(rows), "instTypeNm": dict(dist)}


def collect_prespec(since_days=None, months=3, limit=None, headless=True, dry_run=False, log=print,
                    prespec_nos=None, max_seconds=None) -> dict:
    """사전규격공개(물품) 수집. 저장 형식은 본 공고와 같고 id 는 'PS-<사전규격등록번호>-000'."""
    s, e = date_range(since_days if since_days is not None else None, months)
    seen, _ = load_seen(NOTICES)
    DATA.mkdir(exist_ok=True)
    summary = {"stage": "사전규격", "period": [s, e], "searched": 0, "candidates": 0, "new": 0, "failed": 0,
               "skipped": 0, "skipped_cancel": 0, "pending": 0, "attach_state": Counter(), "kinds": Counter(),
               "ids": [], "failed_ids": [], "dry_run": dry_run, "deadline_mismatch": []}
    t_start = time.time()
    g = G2B(headless=headless)
    inst_cache = _load_inst_cache()
    done = 0
    run_limit = contextlib.ExitStack()
    try:
        run_limit.enter_context(deadline(max_seconds, "실행"))
        if prespec_nos:
            rows = [{"oderPlanNo": n} for n in prespec_nos]
            label = "사전규격:지정"
        else:
            rows = g.search_prespec(s, e)
            label = f"사전규격:{since_days}d" if since_days is not None else f"사전규격:{months}m"
        summary["searched"] = summary["candidates"] = len(rows)
        log(f"[{label}] {s}~{e} 사전규격(물품) {len(rows)}건", flush=True)
        for row in rows:
            no = row.get("oderPlanNo") or ""
            nid = f"{PRESPEC_PREFIX}{no}-000"
            if nid in seen:
                summary["skipped"] += 1
                continue
            if dry_run or (limit is not None and done >= limit):
                summary["pending"] += 1
                continue
            r = None
            for attempt in (1, 2):
                try:
                    with deadline(NOTICE_TIMEOUT, "공고"):
                        r = g.fetch_prespec(no)
                except CollectTimeout as ex:
                    if ex.label != "공고":
                        raise
                    r = {"id": nid, "files": 0, "downloads": [], "kind": "사전규격",
                         "error": f"사전규격 1건 시간 초과({NOTICE_TIMEOUT}초)", "attach_state": ATTACH_FAIL,
                         "attach_note": "수집 오류", "attach_complete": False}
                    g = _restart(g, headless)
                except Exception as ex:  # noqa: BLE001
                    r = {"id": nid, "files": 0, "downloads": [], "kind": "사전규격", "error": f"{type(ex).__name__}: {str(ex)[:150]}",
                         "attach_state": ATTACH_FAIL, "attach_note": "수집 오류", "attach_complete": False}
                if getattr(g, "_broken", False):
                    g = _restart(g, headless)
                if not r.get("error") or attempt == 2:
                    break
                log(f"  {nid} 재시도: {r['error']}", flush=True)
                g._ps_ready = False
                time.sleep(3)
            det = r.pop("detail", None)
            lrow = r.pop("row", None) or row
            if det:
                meta = prespec_meta(lrow, det, label)
            else:
                meta = {"bidNtceNo": PRESPEC_PREFIX + no, "bidNtceOrd": "000", "bidNtceNm": clean(row.get("bizNm")),
                        "dminsttNm": clean(row.get("oderInstUntyGrpNm")), "ntceInsttNm": "", "bidNtceDt": _dt14(row.get("prcsYmd")),
                        "cntrctCnclsMthdNm": "", "presmptPrce": str(row.get("bgtSumAmt") or ""), "itemNm": "",
                        "noticeKind": "사전규격", "searchKeyword": label, "bidNtceDtlUrl": "", "stage": "사전규격",
                        "prespecNo": no, "linkKey": no, "dminsttCd": row.get("oderInstUntyGrpNo") or ""}
            if r.get("error"):
                r["retry"] = True
            if det and r.get("screen_deadline") is not None:
                r["deadline_match"] = r["screen_deadline"] == meta.get("opinionDeadline")
                if not r["deadline_match"]:
                    summary["deadline_mismatch"].append(nid)
            try:
                meta.update(g.lookup_inst(meta.get("dminsttNm"), meta.get("dminsttCd"), inst_cache))
            except Exception as ex:  # noqa: BLE001
                log(f"  {nid} 기관 유형 조회 실패: {type(ex).__name__}: {str(ex)[:100]}", flush=True)
            if det:
                save_prespec(nid, meta, det, lrow)
            meta["fetch"] = r
            with NOTICES.open("a") as fh:
                fh.write(json.dumps(meta, ensure_ascii=False) + "\n")
            seen.add(nid)
            done += 1
            summary["attach_state"][r.get("attach_state") or "?"] += 1
            summary["kinds"]["사전규격"] += 1
            if r.get("error"):
                summary["failed"] += 1
                summary["failed_ids"].append(nid)
            else:
                summary["new"] += 1
                summary["ids"].append(nid)
            log(f"  {nid} [{r.get('attach_state')}] 목록 {r['files']} 화면 {r.get('screen_files', '-')} 받은 {r.get('zip_files', '-')}"
                f" 마감 {meta.get('opinionDeadline', '')}(화면 {r.get('screen_deadline', '-')}) {r['error']} | {meta['bidNtceNm'][:36]}",
                flush=True)
    except CollectTimeout as ex:
        if ex.label != "실행":
            raise
        summary["budget_hit"] = True
        summary["note"] = f"실행 시간 상한({max_seconds}초) 도달 — 남은 사전규격은 다음 실행에서"
        log(f"  {summary['note']}", flush=True)
    finally:
        run_limit.close()
        _close_quietly(g)
        if inst_cache and not dry_run:
            _save_inst_cache(inst_cache)
    summary["attach_state"] = dict(summary["attach_state"])
    summary["kinds"] = dict(summary["kinds"])
    summary["elapsed_sec"] = round(time.time() - t_start, 1)
    return summary


def main(argv=None):
    ap = argparse.ArgumentParser(prog="g2b collect", description="나라장터 물품 공고 수집(공개 화면)")
    ap.add_argument("--keywords", nargs="+", help="공고명 검색어")
    ap.add_argument("--items", nargs="+", help="세부품명번호(10자리, 예: 4010180601)")
    ap.add_argument("--since", help="최근 N일(예: 1d, 7d, 2w). 검색어·품명 없이 쓰면 물품 공고 전체")
    ap.add_argument("--months", type=int, default=3, help="--since 가 없을 때 검색 기간(개월)")
    ap.add_argument("--per-keyword", type=int, default=None,
                    help="검색어(또는 품명)당 새로 받을 공고 수. 기본: --keywords 만 쓰면 5, 그 밖에는 제한 없음")
    ap.add_argument("--limit", type=int, default=None, help="이번 실행에서 새로 받을 공고 수 상한")
    ap.add_argument("--dry-run", action="store_true", help="검색만 하고 받을 공고·건너뛸 공고 수만 보여준다")
    ap.add_argument("--headed", action="store_true")
    ap.add_argument("--stage", choices=["notice", "prespec"], default="notice",
                    help="notice: 입찰공고(기본), prespec: 사전규격공개(물품)")
    ap.add_argument("--prespec-nos", nargs="+", help="--stage prespec 에서 받을 사전규격등록번호(예: R26BD00304393)")
    ap.add_argument("--workers", type=int, default=1,
                    help="동시에 띄울 브라우저 수(입찰공고만). 2~4 권장. 나라장터 부하를 생각해 4를 넘기지 않는다")
    ap.add_argument("--nids", nargs="+", help="공고 id(공고번호-차수) 목록만 받는다. 기간은 --months(기본 3, 넓히려면 12)")
    ap.add_argument("--nids-file", help="공고 id 를 한 줄에 하나씩 적은 파일")
    ap.add_argument("--shard", help=argparse.SUPPRESS)          # 내부용: 작업자 k/n
    ap.add_argument("--summary-json", help=argparse.SUPPRESS)   # 내부용: 요약을 파일로
    ap.add_argument("--max-seconds", type=int, default=None, help="전체 실행 시간 상한(초)")
    ap.add_argument("--backfill-inst", action="store_true",
                    help="수집 없이, 기존 notices.jsonl 행에 기관 유형(instType)을 붙인 보정 줄만 덧붙인다")
    a = ap.parse_args(argv)
    if a.backfill_inst:
        return backfill_inst(headless=not a.headed, limit=a.limit)
    since = parse_since(a.since) if a.since else None
    if a.stage == "prespec":
        r = collect(since_days=since, months=a.months, limit=a.limit, headless=not a.headed, dry_run=a.dry_run,
                    stage="prespec", prespec_nos=a.prespec_nos)
        print(f"요약(사전규격): 신규 {r['new']} · 실패 {r['failed']} · 건너뜀(이미 받음) {r['skipped']} · 남음 {r['pending']}"
              f" · 첨부 {r['attach_state']} · 마감 불일치 {len(r['deadline_mismatch'])} · {r['elapsed_sec']}초")
        return r
    nids = list(a.nids or [])
    if a.nids_file:
        nids += [x.strip() for x in Path(a.nids_file).read_text().splitlines() if x.strip()]
    nids = list(dict.fromkeys(nids))
    bad_n = [n for n in nids if not NID_RE.fullmatch(n)]
    if bad_n:
        ap.error(f"공고 id 는 공고번호-차수(예: R26BK01864924-000): {bad_n[:3]}")
    if since is None and not a.keywords and not a.items and not nids:
        ap.error("--since, --keywords, --items, --nids 중 하나는 필요하다")
    bad = [i for i in a.items or [] if not re.fullmatch(r"\d{10}", i)]
    if bad:
        ap.error(f"세부품명번호는 10자리 숫자(8자리 분류번호는 검색되지 않음): {bad}")
    per = a.per_keyword
    if per is None and a.keywords and since is None and not a.items:
        per = 5  # 기존 동작
    if a.workers > MAX_WORKERS:
        ap.error(f"--workers 는 {MAX_WORKERS} 이하")
    if a.shard:
        try:
            shard = parse_shard(a.shard)
        except ValueError as e:
            ap.error(str(e))
        r = collect(since_days=since, keywords=a.keywords, items=a.items, months=a.months, per_keyword=per,
                    limit=a.limit, headless=not a.headed, dry_run=a.dry_run, max_seconds=a.max_seconds, shard=shard,
                    nids=nids or None)
    else:
        r = collect_parallel(a.workers, since_days=since, keywords=a.keywords, items=a.items, months=a.months,
                             per_keyword=per, limit=a.limit, headless=not a.headed, dry_run=a.dry_run,
                             max_seconds=a.max_seconds, nids=nids or None)
    if a.summary_json:
        Path(a.summary_json).write_text(json.dumps(r, ensure_ascii=False))
    print(f"요약: 신규 {r['new']} · 실패 {r['failed']} · 건너뜀(이미 받음) {r['skipped']} · "
          f"취소공고 제외 {r['skipped_cancel']} · 남음 {r['pending']} · 첨부 {r['attach_state']} · {r['elapsed_sec']}초"
          + (f" · 검색 안 됨 {len(r['not_found'])}" if r.get("not_found") else ""))
    return r


if __name__ == "__main__":
    main()
