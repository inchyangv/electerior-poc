"""연계기관 원문 수집(g2b/linked.py) — 네트워크 없음."""
import json

import pytest

from g2b import cli, competition, linked


def _detail(url):
    return {"_raw": [{"url": "x", "data": {"dlUntyBidPbancM": {"linkInstPbancLnkUrl": url, "bidPrspPrce": "25000000"}}}]}


def test_link_and_site():
    assert linked.link_of(_detail("http://ebid.korail.com/popup/bidDetailPopup.do?zzbidinv=1-01&amp;zzstnum=00")).endswith("zzstnum=00")
    assert linked.site_of("http://ebid.korail.com/x")[0] == "코레일"
    assert linked.site_of("https://ebid.kwater.or.kr/fz?bidno=B1")[0] == "K-water"
    # robots.txt 전체 금지 사이트는 받지 않는다
    site, blocked = linked.site_of("http://srm.kepco.net")
    assert site == "" and "robots" in blocked
    assert "robots" in linked.site_of("http://www.d2b.go.kr/pdb/bid/x.do")[1]


@pytest.mark.parametrize("res,state", [
    ({"listed": 2, "downloads": ["a.hwp", "b.pdf"], "errors": [], "error": ""}, "받음"),
    ({"listed": 0, "downloads": [], "errors": [], "error": ""}, "원래 없음"),
    ({"listed": 2, "downloads": [], "errors": ["x"], "error": ""}, "받지 못함"),
    ({"listed": 0, "downloads": [], "errors": [], "error": "ConnectionError"}, "받지 못함"),
])
def test_record_appends_notice_line(tmp_path, monkeypatch, res, state):
    nf = tmp_path / "notices.jsonl"
    monkeypatch.setattr(linked, "NOTICES", nf)
    meta = {"bidNtceNo": "9259673", "bidNtceOrd": "01", "fetch": {"kind": "연계기관(첨부 없음)", "attach_state": "받지 못함"}}
    t = {"nid": "9259673-01", "meta": meta, "link": "http://ebid.korail.com/x", "site": "코레일"}
    assert linked.record(t, {**res, "site": "코레일", "link": t["link"]}) == state
    row = json.loads(nf.read_text().splitlines()[-1])
    assert row["fetch"]["kind"] == "기관원문(코레일)" and row["fetch"]["attach_state"] == state
    # 기관원문으로 받은 공고는 더 이상 '연계기관 — 판단 불가'가 아니다
    st, note, kind = cli.attach_status(row, {})
    assert not linked.is_linked(row)
    if state == "받음":
        assert cli.undecidable(st, kind, note, has_text=True) == ""


def test_competition_from_text_needs_cue(monkeypatch):
    monkeypatch.setattr(competition, "_cache", {"4617162201": {"name": "영상감시장치"}})
    assert cli.competition_from_text([("공고문", "세부품명번호 4617162201 영상감시장치")]) == ["영상감시장치(4617162201)"]
    assert cli.competition_from_text([("공고문", "문의 전화 4617162201")]) == []


def test_linked_price_from_raw(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "DATA", tmp_path)
    monkeypatch.setattr(competition, "_cache", {})
    (tmp_path / "detail").mkdir()
    (tmp_path / "detail" / "X-00.json").write_text(json.dumps(_detail("http://ebid.lh.or.kr/x")))
    assert cli.competition_items("X-00") == ([], 25000000.0)


def test_pipeline_step_skips_without_network(monkeypatch):
    from g2b import pipeline

    monkeypatch.setenv("G2B_LINKED", "0")
    assert pipeline.step_linked()["_status"] == "건너뜀"


def test_retry_until_max_attempts():
    f = {"fetch": {"kind": "기관원문(코레일)", "retry": True}}
    assert linked.needs_fetch(f, 0) and linked.needs_fetch(f, 2)
    assert not linked.needs_fetch(f, linked.MAX_ATTEMPTS)
    assert not linked.needs_fetch({"fetch": {"kind": "기관원문(코레일)", "retry": False}})
    assert linked.needs_fetch({"fetch": {"kind": "연계기관(첨부 없음)"}})


class _Resp:
    def __init__(self, size, body=b"x"):
        self.status_code, self.headers, self._body = 200, {"Content-Length": str(size)}, body

    def iter_content(self, n):
        yield self._body

    def close(self):
        self.closed = True


def test_save_rejects_large_without_download(tmp_path):
    with pytest.raises(linked.LinkedError):
        linked._save(_Resp(linked.MAX_FILE + 1), tmp_path, "big.zip")
    assert linked._save(_Resp(3, b"%PDF"), tmp_path, "a.pdf") == "a.pdf"
