"""수집 묶음(g2b/browser.py) 시험 — 네트워크·브라우저 없이 도는 것만."""
import json
from datetime import datetime

import pytest

from g2b import browser as b


def test_payload_defaults_and_item():
    p = b._search_payload("냉난방기", "20261101", "20261130", 2, 100)["dlSrchParamM"]
    assert p["bizNm"] == "냉난방기" and p["currentPage"] == 2 and p["recordCountPerPage"] == "100"
    assert p["prcmBsneAreaCd"] == b.AREA_GOODS and p["dtlsItemNo"] == "" and "pbancSrchItm03" not in p
    q = b._search_payload("", "20261129", "20261130", 1, 100, item_no="4010180601")["dlSrchParamM"]
    assert q["dtlsItemNo"] == "4010180601" and q["bizNm"] == "" and q["dtlsItemNm"] == ""
    r = b._search_payload("", "", "", 1, 10, biz_no="R26BK01847073")["dlSrchParamM"]
    assert r["bizNo"] == "R26BK01847073"


def test_since_and_date_range():
    assert b.parse_since("1d") == 1 and b.parse_since("7") == 7 and b.parse_since("2w") == 14
    with pytest.raises(ValueError):
        b.parse_since("yesterday")
    now = datetime(2026, 11, 30, 7, 30)
    assert b.date_range(1, now=now) == ("20261129", "20261130")
    assert b.date_range(None, months=1, now=now) == ("20261031", "20261130")


def test_queries():
    assert b._queries(1, None, None) == [("since:1d", "", "", "")]
    assert b._queries(None, ["전자칠판"], None) == [("전자칠판", "전자칠판", "", "")]
    assert b._queries(None, None, ["4010180601"]) == [("품명:4010180601", "", "4010180601", "")]
    assert b._queries(1, None, None, ["R26BK01864924-001"]) == [("공고:R26BK01864924-001", "", "", "R26BK01864924-001")]
    assert len(b._queries(1, ["a", "b"], ["1", "2"])) == 4
    with pytest.raises(ValueError):
        b._queries(None, None, None)


ITEM = {
    "bizNo": "R26BK01863971", "bizOrd": "000", "bizNm": "조정체험장 조성사업&#40;관급&#41;",
    "prcmMaagSeNm": "공공", "hghrkPbadmsStdInstCd": "6480000", "dmstUntyGrpNo": "IN0100000030602",
    "dmstUntyGrpNm": "경상남도 진주시", "pbancInstUntyGrpNo": "IN0100000030602", "pbancInstUntyGrpNm": "경상남도 진주시",
    "pbancPstgDt": "20261129182440", "bidCtrtMthdNm": "수의계약", "pbancSrchItm03": "59090909",
    "dtlsItemNm": "빌딩자동제어장치", "pbancSrchItm11": "등록공고",
}


def test_to_meta_keeps_old_keys_and_adds_org():
    m = b.to_meta(ITEM, "since:1d")
    old = ["bidNtceNo", "bidNtceOrd", "bidNtceNm", "dminsttNm", "ntceInsttNm", "bidNtceDt", "cntrctCnclsMthdNm",
           "presmptPrce", "itemNm", "noticeKind", "searchKeyword", "bidNtceDtlUrl"]
    assert all(k in m for k in old)
    assert m["bidNtceNm"] == "조정체험장 조성사업(관급)"
    assert (m["maagSe"], m["upperInstCd"], m["dminsttCd"]) == ("공공", "6480000", "IN0100000030602")


def test_kind_names():
    base = "https://www.g2b.go.kr/pn/pnp/pnpe/"
    assert b.kind_name(base + "ItemBidPbac/selectItemAnncMngV.do") == "표준"
    assert b.kind_name(base + "x/selectMasPbancInfoList.do") == "다수공급자"
    assert b.kind_name("https://www.g2b.go.kr/nn/nnb/nnba/selectBidPbancDetl.do") == "민간"
    assert b.kind_name(base + "UntyBidPbanc/selectLinkInstBidPbancDtl.do") == "연계기관(첨부 없음)"
    assert b.kind_name(base + "x/selectCnstPbancDtl.do").startswith("기타(")


STD = {
    "dmItemMap": {"pbancInstUntyGrpNm": "조달청 부산지방조달청", "pbancPicDeptNm": "자재구매과", "pbancPicNm": "천**",
                  "pbancPicTlphNo": "-", "ctrtDmndRcptNo": "R26DC00264586", "itemPbancUntyAtchFileNo": ""},
    "dmItemList2": [{"dmstUntyGrpNm": "울산광역시버스운송사업조합", "deptNm": "관리부", "picNm": "박**",
                     "tlphNo": "-", "faxNo": "-", "eml": "a@b.kr"}],
}


def test_contact_from_standard_detail():
    c = b.contact_from_detail(STD)
    assert (c["inst"], c["dept"], c["name"], c["tel"], c["email"]) == ("울산광역시버스운송사업조합", "관리부", "박**", "", "a@b.kr")
    assert c["pbanc"]["dept"] == "자재구매과" and c["pbanc"]["inst"] == "조달청 부산지방조달청"


def test_contact_from_raw_detail():
    raw = {"_raw": [{"url": "u", "data": {"dlUntyBidPbancM": {"dmstNm": "육군사관학교", "crdrNm": "육군사관학교"}}}]}
    c = b.contact_from_detail(raw)
    assert c["inst"] == "육군사관학교"


@pytest.mark.parametrize("kind,files,dls,err,detail,state", [
    ("표준", 3, ["첨부1.zip"], "", {"dmItemMap": {"itemPbancUntyAtchFileNo": "x"}}, "받음"),
    ("표준", 3, [], "", {"dmItemMap": {"itemPbancUntyAtchFileNo": "x"}}, "받지 못함"),
    ("표준", 0, [], "", {"dmItemMap": {"itemPbancUntyAtchFileNo": "x"}}, "받지 못함"),
    ("표준", 0, [], "", {"dmItemMap": {"itemPbancUntyAtchFileNo": ""}}, "원래 없음"),
    ("표준", 0, [], "", {"dmItemMap": {}, "_oderPlan": {"oderPlanNo": "R26DD1", "bfSpecRegList": []}}, "원래 없음"),
    ("표준", 0, [], "", {"dmItemMap": {}, "_oderPlan": {"bfSpecRegList": [{"bfSpecRegNo": "1"}]}}, "받지 못함"),
    ("표준", 0, [], "", STD, "받지 못함"),  # 조달청 대행(계약요청)
    ("연계기관(첨부 없음)", 0, [], "", {"_raw": []}, "받지 못함"),
    ("표준", 2, ["a.zip"], "다운로드 시간 초과(2); ", {}, "받지 못함"),
])
def test_classify_attach(kind, files, dls, err, detail, state):
    assert b.classify_attach(kind, files, dls, err, detail)[0] == state


def test_load_seen_retries_failures(tmp_path):
    p = tmp_path / "notices.jsonl"
    rows = [
        {"bidNtceNo": "A", "bidNtceOrd": "000", "fetch": {"error": ""}},
        {"bidNtceNo": "B", "bidNtceOrd": "000", "fetch": {"error": "상세 화면 응답 없음", "retry": True}},
        {"bidNtceNo": "C", "bidNtceOrd": "000", "fetch": {"error": "x", "retry": True}},
        {"bidNtceNo": "C", "bidNtceOrd": "000", "fetch": {"error": ""}},  # 나중 줄이 성공
    ] + [{"bidNtceNo": "D", "bidNtceOrd": "000", "fetch": {"error": "x", "retry": True}}] * b.MAX_ATTEMPT_LINES
    p.write_text("\n".join(json.dumps(r) for r in rows) + "\n\n")
    seen, fails = b.load_seen(p)
    assert seen == {"A-000", "C-000", "D-000"}
    assert fails["B-000"] == 1


def test_is_retryable():
    assert b._is_retryable({"error": "검색 결과에 공고가 나타나지 않음", "kind": ""})
    assert b._is_retryable({"error": "다운로드 시간 초과(1); ", "kind": "표준"})
    assert not b._is_retryable({"error": "", "kind": "표준"})


def test_extra_lines_from_order_plan():
    lines = b._extra_lines({"_oderPlan": {"oderPlanNo": "R26DD20940521", "bizNm": "관급자재", "prcmMthoSeCdNm": "자체조달",
                                          "itemSpecCn": "내역서 참조", "pvctRsn": "농공단지 입주공장 생산품"}})
    assert lines[0].startswith("발주계획: R26DD20940521") and "수의계약 사유: 농공단지 입주공장 생산품" in lines


def test_cases_imports_still_work():
    from g2b.browser import G2B, RAW, _search_payload, clean  # noqa: F401
    assert clean("&amp;#40;주&amp;#41;") == "(주)"


def test_main_requires_mode():
    with pytest.raises(SystemExit):
        b.main([])


def test_attach_groups_maps_kupload_to_button_and_source():
    def req(kid, tbl, no):
        return json.dumps({"dlUntyAtchFileM": {"untyAtchFileNo": no, "tblNm": tbl, "kuploadId": kid}})
    resp = [
        ("https://x/fs/fsc/fscb/UntyAtchFile/selectUntyAtchFileList.do",
         req("wq_uuid_4338_kupload_holder_upload", "DMND_ODER_PLAN", "p1"),
         {"dlUntyAtchFileL": [{"untyAtchFileNo": "p1", "atchFileSqno": 1, "orgnlAtchFileNm": "사양서.hwpx"}]}),
        ("https://x/fs/fsc/fscb/UntyAtchFile/selectUntyAtchFileList.do",
         req("wq_uuid_5721_kupload_holder_upload", "PBANC_BID_PBANC", "a1"),
         {"dlUntyAtchFileL": [{"untyAtchFileNo": "a1", "atchFileSqno": i, "orgnlAtchFileNm": f"{i}.hwp"} for i in (1, 2)]}),
        ("https://x/fs/fsc/fscb/UntyAtchFile/selectUntyAtchFileList.do",  # 같은 묶음 중복 응답
         req("wq_uuid_9_kupload_holder_upload", "PBANC_BID_PBANC", "a1"),
         {"dlUntyAtchFileL": [{"untyAtchFileNo": "a1", "atchFileSqno": 1, "orgnlAtchFileNm": "1.hwp"}]}),
        ("https://x/pn/selectItemAnncMngV.do", None, {}),
    ]
    g = b._attach_groups(resp)
    assert [(x["prefix"], x["source"], len(x["files"])) for x in g] == [
        ("wq_uuid_4338_", "발주계획", 1), ("wq_uuid_5721_", "공고", 2), ("wq_uuid_9_", "공고", 0)]


def test_classify_partial_download():
    st, note = b.classify_attach("표준", 6, ["첨부1.zip"], "", {}, got=5)
    assert st == "받음" and "5/6" in note


def test_attach_source_unknown_table():
    resp = [("u/selectUntyAtchFileList.do", json.dumps({"dlUntyAtchFileM": {"tblNm": "c", "kuploadId": "x_kupload_holder_upload"}}),
             {"dlUntyAtchFileL": [{"untyAtchFileNo": "1"}]}),
            ("u/selectUntyAtchFileList.do", json.dumps({"dlUntyAtchFileM": {"tblNm": "CTRT_X", "kuploadId": "y_kupload_holder_upload"}}),
             {"dlUntyAtchFileL": [{"untyAtchFileNo": "2"}]})]
    assert [x["source"] for x in b._attach_groups(resp)] == ["공고", "CTRT_X"]


class _FakeG2B:
    """브라우저 없이 collect 흐름을 시험하는 가짜. 'BAD' 공고는 매번 실패."""
    calls: list = []

    def __init__(self, headless=True):
        self._ready = True

    def search(self, kw, s, e, limit=100, item_no=""):
        rows = [dict(ITEM, bizNo=n, bizOrd="000") for n in ("A1", "BAD", "C1")]
        return rows + [dict(ITEM, bizNo="X", pbancSrchItm11="취소공고")]

    def fetch_notice(self, no, od):
        _FakeG2B.calls.append(no)
        if no == "BAD":
            return {"id": f"{no}-{od}", "files": 0, "downloads": [], "error": "상세 화면 응답 없음", "kind": "",
                    "attach_state": "받지 못함", "attach_note": "수집 오류"}
        return {"id": f"{no}-{od}", "files": 1, "downloads": ["첨부1.zip"], "error": "", "kind": "표준",
                "attach_state": "받음", "attach_note": "", "org": {}, "contact": {"dept": "회계과"}}

    def close(self):
        pass


def test_collect_retry_skip_and_summary(tmp_path, monkeypatch):
    monkeypatch.setattr(b, "G2B", _FakeG2B)
    monkeypatch.setattr(b, "NOTICES", tmp_path / "notices.jsonl")
    monkeypatch.setattr(b, "DATA", tmp_path)
    monkeypatch.setattr(b.time, "sleep", lambda s: None)
    _FakeG2B.calls = []
    r = b.collect(since_days=1, log=lambda *a, **k: None)
    assert (r["new"], r["failed"], r["skipped"], r["skipped_cancel"]) == (2, 1, 0, 1)
    assert _FakeG2B.calls == ["A1", "BAD", "BAD", "C1"]  # 실패는 1회 재시도
    rows = [json.loads(x) for x in (tmp_path / "notices.jsonl").read_text().splitlines()]
    assert rows[0]["contact"]["inst"] == "경상남도 진주시" and rows[0]["maagSe"] == "공공"
    assert rows[1]["fetch"]["retry"] is True
    _FakeG2B.calls = []
    r2 = b.collect(since_days=1, log=lambda *a, **k: None)  # 다시 돌리면 성공분은 건너뛰고 실패분만 다시
    assert r2["skipped"] == 2 and _FakeG2B.calls == ["BAD", "BAD"]
    b.collect(since_days=1, log=lambda *a, **k: None)  # 실패 줄이 MAX_ATTEMPT_LINES(3)개가 됨
    _FakeG2B.calls = []
    r4 = b.collect(since_days=1, log=lambda *a, **k: None)
    assert r4["skipped"] == 3 and _FakeG2B.calls == []


E1_ROWS = [
    {"untyGrpNo": "IN0100000112519", "instCd": "M049704", "grpSeCd": "단030006", "grpNm": "주식회사 E1", "jrdtSeCd": None},
    {"untyGrpNo": "IN0100000112681", "instCd": "ZT03978", "grpSeCd": "단030005", "grpNm": "주식회사 E1",
     "jrdtSeCd": "소110008", "hghrkInstCd": "ZT03978"},
]


def test_pick_inst_and_codes():
    hit = b.pick_inst(E1_ROWS, "IN0100000112681")
    assert b.inst_from_row(hit) == {"instType": "소110008", "instTypeNm": "기타기관", "instGrpSe": "단030005",
                                    "instGrpSeNm": "기관", "instCd": "ZT03978"}
    assert b.pick_inst(E1_ROWS, "IN0000000000000") is None
    assert b.JRDT_SE["소110002"] == "지방자치단체" and len(b.JRDT_SE) == 10


def test_correction_rows(tmp_path, monkeypatch):
    monkeypatch.setattr(b, "DETAIL", tmp_path)
    (tmp_path / "OLD-000.json").write_text(json.dumps({"dmItemMap": {"dmstUntyGrpNo": "IN0100000112681"}}))
    last = {
        "OLD-000": {"bidNtceNo": "OLD", "bidNtceOrd": "000", "dminsttNm": "주식회사 E1", "fetch": {"kind": "표준"}},
        "NEW-000": {"bidNtceNo": "NEW", "bidNtceOrd": "000", "dminsttCd": "IN0100000112681", "maagSe": "공공",
                    "instType": "소110008"},
        "PRV-000": {"bidNtceNo": "PRV", "bidNtceOrd": "000", "fetch": {"kind": "selectBidPbancDetl.do"}},
    }
    calls = []

    def lookup(name, code):
        calls.append((name, code))
        return b.inst_from_row(b.pick_inst(E1_ROWS, code) or {})

    rows = b.correction_rows(last, lookup)
    assert calls == [("주식회사 E1", "IN0100000112681")]
    assert len(rows) == 2
    old = rows[0]
    assert (old["dminsttCd"], old["maagSe"], old["instTypeNm"]) == ("IN0100000112681", "공공", "기타기관")
    assert "instType" in old["_corrected"] and old["fetch"] == {"kind": "표준"}
    assert rows[1]["maagSe"] == "민간" and rows[1]["_corrected"] == ["maagSe"]


PS_DETAIL = {
    "dlBfSpecM": {"bfSpecRegNo": "R26BD00308807", "oderPlanNo": None, "bfSpecNm": "[긴급] 신일중 냉난방기 구매 및 설치",
                  "dmstUntyGrpNo": "IN0100000000001", "dmstUntyGrpNm": "서울특별시교육청 신일중학교",
                  "pbancInstUntyGrpNm": "서울특별시교육청 신일중학교", "pbancBsneNm": "김**", "pbancBsneTel": "-",
                  "alotBgtPrspAmt": 50000000, "opnnRegDdlnDt": "2026/12/03 23:59", "specRlsDt": "2026/11/30 15:12",
                  "prcmBsneSeCdNm": "물품&#40;내자&#41;"},
    "dlBfSpecItemL": [{"dtlsPrnmNo": "4010178702", "dtlsPrnmNm": "냉난방기", "itemQty": 3, "itemCfnm": "에어컨"}],
    "dlBfSpecOpnnL": [],
}


def test_prespec_payload():
    p = b._prespec_payload("20261127", "20261130", 2, 100)["dlOderReqSrchM"]
    assert (p["srchTy"], p["prcmBsneSeCd"], p["currentPage"], p["prgrsBgngYmd"]) == ("0002", "01", 2, "20261127")
    assert b._prespec_payload("", "", 1, 10, prespec_no="R26BD1", goods=False)["dlOderReqSrchM"]["bfSpecRegNo"] == "R26BD1"


def test_prespec_meta_keys_and_id():
    row = {"oderPlanNo": "R26BD00308807", "tkcgDeptNm": "행정실", "bfSpecOpnnCnt": 0}
    m = b.prespec_meta(row, PS_DETAIL, "사전규격:3d")
    assert f"{m['bidNtceNo']}-{m['bidNtceOrd']}" == "PS-R26BD00308807-000"
    assert (m["stage"], m["prespecNo"], m["linkKey"], m["opinionDeadline"], m["opinionDeadlineDt"]) == (
        "사전규격", "R26BD00308807", "R26BD00308807", "2026/12/03 23:59", "20261203235900")
    assert m["bidNtceDt"] == "20261130151200" and m["presmptPrce"] == "50000000" and m["itemNos"] == ["4010178702"]
    assert m["contact"]["dept"] == "행정실" and m["contact"]["tel"] == "" and m["opinionCount"] == 0
    for k in ("bidNtceNm", "dminsttNm", "ntceInsttNm", "cntrctCnclsMthdNm", "itemNm", "noticeKind", "searchKeyword",
              "bidNtceDtlUrl", "maagSe", "upperInstCd", "dminsttCd"):
        assert k in m


def test_save_prespec(tmp_path, monkeypatch):
    monkeypatch.setattr(b, "RAW", tmp_path / "raw")
    monkeypatch.setattr(b, "DETAIL", tmp_path / "detail")
    meta = b.prespec_meta({"oderPlanNo": "R26BD00308807"}, PS_DETAIL, "x")
    b.save_prespec("PS-R26BD00308807-000", meta, PS_DETAIL, {})
    txt = (tmp_path / "raw" / "PS-R26BD00308807-000" / "00_공고상세.txt").read_text()
    assert "의견등록마감일시: 2026/12/03 23:59" in txt and "품목: 냉난방기 (4010178702) 수량 3" in txt
    d = json.loads((tmp_path / "detail" / "PS-R26BD00308807-000.json").read_text())
    assert d["_stage"] == "사전규격" and d["dlBfSpecM"]["bfSpecRegNo"] == "R26BD00308807"


def test_link_from_notice_detail():
    d = {"dmItemMap": {"bfSpecRegNo": "R26BD00304393", "oderPlanUntyNo": "R26DD20939541"}}
    assert b.link_from_notice_detail(d) == {"prespecNo": "R26BD00304393", "oderPlanNo": "R26DD20939541",
                                            "linkKey": "R26BD00304393"}
    d2 = {"dmItemMap": {}, "_workPrgs": {"bfSpecRegNo": "R26BD1", "oderPlanNo": "R26DD1"}}
    assert b.link_from_notice_detail(d2)["linkKey"] == "R26BD1"
    assert b.link_from_notice_detail({})["linkKey"] == ""


# ---------------------------------------------------------------- 감사(codex 2026-11-30) 수집 항목

import time as _time

_real_sleep = _time.sleep


class _FakePage:
    """page.evaluate 만 흉내. on_click(인덱스)이 불리면 상세 응답을 넣는다."""

    def __init__(self, g, on_click=None, eval_result=None):
        self.g, self.on_click, self.clicks, self.eval_result, self.scripts = g, on_click, [], eval_result, []
        self.url = b.HOME

    def evaluate(self, script, arg=None):
        self.scripts.append((script, arg))
        if "grdTotalSrch_${i}_bizNm" in script:
            self.clicks.append(arg)
            if self.on_click:
                self.on_click(arg)
            return None
        if self.eval_result is not None:
            return self.eval_result(script, arg)
        return []

    def wait_for_timeout(self, ms):
        pass


def _bare_g2b(tmp_path, monkeypatch, lst, on_click=None):
    monkeypatch.setattr(b, "RAW", tmp_path / "raw")
    monkeypatch.setattr(b, "DETAIL", tmp_path / "detail")
    g = b.G2B.__new__(b.G2B)
    g._resp, g._last_resp, g._last_req, g._ready, g._ps_ready = [], 0.0, 0.0, True, True
    g.page = _FakePage(g, on_click)
    monkeypatch.setattr(b, "GAP", 0)
    g._show_in_list = lambda no: lst
    return g


def test_audit18_missing_exact_row_is_failure_not_other_row(tmp_path, monkeypatch):
    # 000 을 요청했는데 목록에 001 만 있으면 다른 행을 열지 말고 실패로
    g = _bare_g2b(tmp_path, monkeypatch, [{"bizNo": "BID", "bizOrd": "001", "bizNm": "x"}])
    r = g.fetch_notice("BID", "000")
    assert r["error"] and "차수" in r["error"] and r["attach_state"] == "받지 못함"
    assert g.page.clicks == [] and not (tmp_path / "detail" / "BID-000.json").exists()
    assert r.get("available_orders") == ["001"]


def test_audit18_detail_number_mismatch_is_not_saved(tmp_path, monkeypatch):
    # 목록 행은 맞았는데 열린 상세가 다른 공고·차수면 저장하지 않는다
    def on_click(i):
        g._resp.append(("https://x/pn/pnp/pnpe/ItemBidPbac/selectItemAnncMngV.do", None,
                        {"dmItemMap": {"bidPbancNo": "BID", "bidPbancOrd": "001"}, "dmItemList2": []}))
    g = _bare_g2b(tmp_path, monkeypatch, [{"bizNo": "BID", "bizOrd": "000", "bizNm": "x"}], on_click)
    r = g.fetch_notice("BID", "000")
    assert "상세 공고번호" in r["error"] and r["attach_state"] == "받지 못함"
    assert not (tmp_path / "detail" / "BID-000.json").exists() and "contact" not in r


def test_audit18_detail_number_check_helper():
    assert b.detail_identity({"dmItemMap": {"bidPbancNo": "A", "bidPbancOrd": "001"}}) == ("A", "001")
    raw = {"_raw": [{"url": "u", "data": {"dlUntyBidPbancM": {"bidPbancUntyNoOrd": "2026LCN1-02"}}}]}
    assert b.detail_identity(raw) == ("2026LCN1", "02")
    assert b.detail_identity({"_raw": []}) == (None, None)  # 알 수 없으면 검사하지 않음


def test_audit13_partial_download_sets_attach_complete_false():
    assert b.attach_complete(6, 5, ["첨부1.zip"], "") is False
    assert b.attach_complete(6, 6, ["첨부1.zip"], "") is True
    assert b.attach_complete(0, 0, [], "") is True        # 원래 없음
    assert b.attach_complete(2, 2, ["a.zip"], "다운로드 시간 초과") is False
    assert b.attach_complete(3, None, ["a.zip"], "") is False  # 받은 수를 모르면 완전하다고 하지 않는다


def test_audit13_state_values_unchanged():
    # 하위 코드(cli.ATTACH_STATES 집계·undecidable)가 세 값만 알므로 상태 값은 그대로 둔다
    st, note = b.classify_attach("표준", 3, ["files.zip"], "", {}, 1)
    assert st in (b.ATTACH_OK, b.ATTACH_NONE, b.ATTACH_FAIL) and "1/3" in note


@pytest.mark.parametrize("raw,expect_ok", [
    ("../../etc/passwd", True), ("..\\..\\x.hwp", True), ("a/b/c.pdf", True), ("\x00\x1fnull.hwp", True),
    ("..", True), ("", True), ("정상 파일(1).hwpx", True), ("가" * 400 + ".hwp", True), (".hidden", True),
])
def test_audit_safe_filename(raw, expect_ok):
    n = b.safe_filename(raw, "download1.bin")
    assert n and "/" not in n and "\\" not in n and n not in (".", "..") and not n.startswith(".")
    assert not any(ord(c) < 32 for c in n) and len(n.encode()) <= 200
    if raw == "정상 파일(1).hwpx":
        assert n == raw
    if raw.endswith(".hwp") and len(raw) > 300:
        assert n.endswith(".hwp")


class _FakeDownload:
    def __init__(self, name, delay=0.0):
        self.suggested_filename, self.delay, self.saved, self.cancelled = name, delay, None, False

    def save_as(self, path):
        _real_sleep(self.delay)
        self.saved = path
        path.write_bytes(b"x")

    def cancel(self):
        self.cancelled = True


class _ExpectCtx:
    def __init__(self, d):
        self.value = d

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _dl_g2b(tmp_path, monkeypatch, d):
    g = _bare_g2b(tmp_path, monkeypatch, [])
    g.page.expect_download = lambda timeout=None: _ExpectCtx(d)
    return g


def test_audit_download_name_cannot_escape_folder(tmp_path, monkeypatch):
    d = _FakeDownload("../../escape.txt")
    g = _dl_g2b(tmp_path, monkeypatch, d)
    dest = tmp_path / "raw" / "N-000"
    dest.mkdir(parents=True)
    res = {"downloads": [], "error": ""}
    g._download("btn", 1, "발주계획", dest, res)
    assert d.saved.resolve().parent == dest.resolve()
    assert not (tmp_path / "escape.txt").exists() and not (tmp_path / "raw" / "escape.txt").exists()
    assert res["downloads"] == [d.saved.name] and d.saved.name.startswith("발주계획_")


def test_audit25_download_completion_has_deadline(tmp_path, monkeypatch):
    monkeypatch.setattr(b, "DOWNLOAD_DONE_TIMEOUT", 0.3)
    d = _FakeDownload("slow.zip", delay=3)
    g = _dl_g2b(tmp_path, monkeypatch, d)
    dest = tmp_path / "raw" / "N-000"
    dest.mkdir(parents=True)
    res = {"downloads": [], "error": ""}
    t0 = _time.time()
    g._download("btn", 1, "공고", dest, res)
    assert _time.time() - t0 < 2 and "완료 시간 초과" in res["error"] and res["downloads"] == []
    assert d.cancelled and g._broken


def test_audit25_deadline_interrupts_blocking_call():
    t0 = _time.time()
    with pytest.raises(b.CollectTimeout):
        with b.deadline(0.2, "시험"):
            _real_sleep(3)
    assert _time.time() - t0 < 1.5
    with b.deadline(5, "바깥"):  # 중첩: 안쪽이 끝나면 바깥 마감이 되살아난다
        with b.deadline(1, "안쪽"):
            pass
        with pytest.raises(b.CollectTimeout):
            with b.deadline(0.2, "다시"):
                _real_sleep(2)


def test_audit25_browser_fetch_uses_abort_and_size_cap(tmp_path, monkeypatch):
    g = _bare_g2b(tmp_path, monkeypatch, [])
    g.page.eval_result = lambda script, arg: [0, "timeout"]
    with pytest.raises(RuntimeError, match="시간 초과"):
        g._post_json("/x.do", {"a": 1}, "{}", "sid")
    script, arg = g.page.scripts[-1]
    assert "AbortController" in script and arg[4] == b.FETCH_TIMEOUT_MS and arg[5] == b.FETCH_MAX_BYTES
    g.page.eval_result = lambda script, arg: [-1, "too large"]
    with pytest.raises(RuntimeError, match="응답이 너무 큼"):
        g._post_json("/x.do", {}, "{}", "sid")
    g.page.eval_result = lambda script, arg: [200, '{"ok": 1}']
    assert g._post_json("/x.do", {}, "{}", "sid") == {"ok": 1}


class _SlowFakeG2B(_FakeG2B):
    instances = 0

    def __init__(self, headless=True):
        super().__init__(headless)
        _SlowFakeG2B.instances += 1

    def fetch_notice(self, no, od):
        if no == "BAD":
            _real_sleep(5)  # 끝나지 않는 공고
        return super().fetch_notice(no, od)


def test_audit25_notice_and_run_deadlines(tmp_path, monkeypatch):
    monkeypatch.setattr(b, "G2B", _SlowFakeG2B)
    monkeypatch.setattr(b, "NOTICES", tmp_path / "notices.jsonl")
    monkeypatch.setattr(b, "DATA", tmp_path)
    monkeypatch.setattr(b, "NOTICE_TIMEOUT", 0.3)
    monkeypatch.setattr(b.time, "sleep", lambda s: None)
    _SlowFakeG2B.instances, _FakeG2B.calls = 0, []
    t0 = _time.time()
    r = b.collect(since_days=1, log=lambda *a, **k: None)
    assert _time.time() - t0 < 3
    assert (r["new"], r["failed"]) == (2, 1) and "BAD-000" in r["failed_ids"]
    assert _SlowFakeG2B.instances >= 2  # 시간 초과 뒤 브라우저를 새로 띄움
    rows = [json.loads(x) for x in (tmp_path / "notices.jsonl").read_text().splitlines()]
    bad = [x for x in rows if x["bidNtceNo"] == "BAD"][0]["fetch"]
    assert "시간 초과" in bad["error"] and bad["retry"] is True
    # 전체 실행 상한
    monkeypatch.setattr(b, "NOTICE_TIMEOUT", 30)
    (tmp_path / "notices.jsonl").unlink()
    t0 = _time.time()
    r2 = b.collect(since_days=1, log=lambda *a, **k: None, max_seconds=0.4)
    assert _time.time() - t0 < 3 and r2["budget_hit"] and "실행 시간 상한" in r2["note"]


def test_audit25_deadline_refires_if_swallowed():
    # 중간의 넓은 except 가 시간 초과를 한 번 삼켜도 다시 울려 결국 블록을 끝낸다
    t0 = _time.time()
    with pytest.raises(b.CollectTimeout):
        with b.deadline(0.2, "실행"):
            try:
                _real_sleep(3)
            except Exception:  # noqa: BLE001
                pass
            _real_sleep(5)
    assert _time.time() - t0 < 3


def test_clean_strips_bom_and_zero_width():
    # 나라장터 제목 앞에 BOM 이 붙은 공고(R26BK01869594 등)가 목록 대기에서 시간 초과로 실패했다
    assert b.clean("﻿차량 탑재용 산업용 카메라") == "차량 탑재용 산업용 카메라"
    assert b.clean("A​B") == "AB"


def test_match_key_agrees_with_js_whitespace_rule():
    # JS /\s/ 는 U+FEFF 를 포함하지만 Python \s 는 포함하지 않는다 → 같은 키가 나와야 한다
    assert b._match_key("﻿차량 탑재형 RTK") == "차량탑재형RTK"
