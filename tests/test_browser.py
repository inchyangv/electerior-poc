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
    assert b._queries(1, None, None) == [("since:1d", "", "")]
    assert b._queries(None, ["전자칠판"], None) == [("전자칠판", "전자칠판", "")]
    assert b._queries(None, None, ["4010180601"]) == [("품명:4010180601", "", "4010180601")]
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
