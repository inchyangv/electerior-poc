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
GAP = 1.2  # 나라장터 요청 사이 최소 간격(초)
MAX_ATTEMPT_LINES = 3  # 같은 공고를 실패로 기록한 줄이 이만큼 쌓이면 더 시도하지 않는다

_TAG = re.compile(r"<[^>]+>")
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
    return _TAG.sub("", s).strip()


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
        self._last_req = 0.0
        self.page.on("response", self._on_response)
        self.page.route("**" + SEARCH_URL, self._route_search)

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

    # ---- 검색
    def search(self, keyword: str, start: str, end: str, limit: int = 100, item_no: str = "") -> list[dict]:
        if not self.page.url.startswith(HOME):
            self._home()
        out, page, rows = [], 1, 100
        while len(out) < limit:
            payload = _search_payload(keyword, start, end, page, rows, item_no=item_no)
            self._pace()
            status, text = self.page.evaluate(
                """async ([url, pl, menu]) => { const r = await fetch(url, {method:'POST',
                    headers:{'Content-Type':'application/json;charset=UTF-8','Menu-Info':menu,'Usr-Id':'null','submissionid':'totalSrchList'},
                    body: JSON.stringify(pl)}); return [r.status, await r.text()] }""",
                [SEARCH_URL, payload, SEARCH_MENU],
            )
            if status != 200:
                raise RuntimeError(f"검색 실패 {status}: {text[:200]}")
            data = json.loads(text)
            items = data.get("dlTotalSrchL") or []
            out += items
            total = (data.get("dlSetParamM") or {}).get("totalSize", 0)
            if not items or page * rows >= total:
                break
            page += 1
        return out[:limit]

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
            head = re.sub(r"\s+", "", clean(items[0].get("bizNm")))[:8] if items else ""
            self.page.wait_for_function(  # 목록이 새 응답으로 다시 그려질 때까지(이전 목록 행을 누르지 않게)
                """h => { const e=document.querySelector("[id$='grdTotalSrch_0_bizNm']");
                           return e && e.offsetParent && e.innerText.replace(/\\s+/g, '').includes(h) }""",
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
        return result

    def _fetch(self, biz_no: str, biz_ord: str, dest: Path, result: dict):
        nid = result["id"]
        lst = self._show_in_list(biz_no)
        if not lst:
            self._ready = False
            result["error"] = "검색 결과에 공고가 나타나지 않음"
            return
        idx = next((i for i, it in enumerate(lst) if it.get("bizNo") == biz_no and it.get("bizOrd") == biz_ord), None)
        if idx is None:
            idx = next((i for i, it in enumerate(lst) if it.get("bizOrd") == biz_ord), 0)
        row = lst[idx] if idx < len(lst) else {}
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
        result["kind"] = "표준" if std else kind_name(details[0][0])
        detail = dict(std) if std else {"_raw": [{"url": u, "data": d} for u, d in details]}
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
            with self.page.expect_download(timeout=90000) as dl:
                self.page.evaluate("id => document.getElementById(id).click()", btn_id)
            d = dl.value
            name = d.suggested_filename or f"download{n}.bin"
            if source == "공고":
                if name.lower() == "download.zip":
                    name = f"첨부{n}.zip"
            else:  # 발주계획 등 공고 밖 첨부는 출처를 파일명 앞에 붙인다
                name = f"{source}{n}.zip" if name.lower() == "download.zip" else f"{source}_{name}"
            d.save_as(dest / name)
            if name not in result["downloads"]:
                result["downloads"].append(name)
        except PWTimeout:
            result["error"] += f"{source} 다운로드 시간 초과({n}); "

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


def _queries(since_days, keywords, items) -> list[tuple[str, str, str]]:
    """(라벨, 검색어, 세부품명번호) 목록."""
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


def collect(since_days=None, keywords=None, items=None, months=3, per_keyword=None, limit=None,
            headless=True, dry_run=False, log=print) -> dict:
    """공고 검색 → 새 공고만 상세·첨부 수집 → data/notices.jsonl 에 한 줄씩 추가.

    반환: {"new", "failed", "skipped", "searched", "candidates", "attach_state", "kinds", "ids", "failed_ids", ...}
    """
    for it in items or []:
        if not re.fullmatch(r"\d{10}", str(it)):
            raise ValueError(f"세부품명번호는 10자리 숫자: {it!r}")
    queries = _queries(since_days, keywords, items)
    s, e = date_range(since_days, months)
    seen, _ = load_seen(NOTICES)
    DATA.mkdir(exist_ok=True)
    summary = {"period": [s, e], "queries": [q[0] for q in queries], "searched": 0, "candidates": 0,
               "new": 0, "failed": 0, "skipped": 0, "skipped_cancel": 0, "pending": 0,
               "attach_state": Counter(), "kinds": Counter(), "ids": [], "failed_ids": [], "dry_run": dry_run}
    t_start = time.time()
    g = G2B(headless=headless)
    total_fetched = 0
    try:
        for label, kw, item in queries:
            if limit is not None and total_fetched >= limit:
                break
            found = g.search(kw, s, e, limit=300 if kw else 5000, item_no=item)
            cands = [it for it in found if "취소" not in clean(it.get("pbancSrchItm11"))]
            summary["searched"] += len(found)
            summary["skipped_cancel"] += len(found) - len(cands)
            summary["candidates"] += len(cands)
            log(f"[{label}] {s}~{e} 검색 {len(found)}건, 후보 {len(cands)}건", flush=True)
            done = 0
            for it in cands:
                meta = to_meta(it, label)
                nid = f"{meta['bidNtceNo']}-{meta['bidNtceOrd']}"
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
                        r = g.fetch_notice(meta["bidNtceNo"], meta["bidNtceOrd"])
                    except Exception as ex:  # noqa: BLE001
                        r = {"id": nid, "files": 0, "downloads": [], "kind": "",
                             "error": f"{type(ex).__name__}: {str(ex)[:150]}",
                             "attach_state": ATTACH_FAIL, "attach_note": "수집 오류"}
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
                meta["fetch"] = r
                with NOTICES.open("a") as fh:
                    fh.write(json.dumps(meta, ensure_ascii=False) + "\n")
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
    finally:
        g.close()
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
    a = ap.parse_args(argv)
    since = parse_since(a.since) if a.since else None
    if since is None and not a.keywords and not a.items:
        ap.error("--since, --keywords, --items 중 하나는 필요하다")
    bad = [i for i in a.items or [] if not re.fullmatch(r"\d{10}", i)]
    if bad:
        ap.error(f"세부품명번호는 10자리 숫자(8자리 분류번호는 검색되지 않음): {bad}")
    per = a.per_keyword
    if per is None and a.keywords and since is None and not a.items:
        per = 5  # 기존 동작
    r = collect(since_days=since, keywords=a.keywords, items=a.items, months=a.months, per_keyword=per,
                limit=a.limit, headless=not a.headed, dry_run=a.dry_run)
    print(f"요약: 신규 {r['new']} · 실패 {r['failed']} · 건너뜀(이미 받음) {r['skipped']} · "
          f"취소공고 제외 {r['skipped_cancel']} · 남음 {r['pending']} · 첨부 {r['attach_state']} · {r['elapsed_sec']}초")
    return r


if __name__ == "__main__":
    main()
