"""D-3: 키 없이 프롬프트 조립·인용 검증·응답 처리를 시험한다(실제 API 호출 없음)."""
import json
from types import SimpleNamespace

from g2b import llm_judge as J

DOCS = [
    ("시방서(공기조화기)_보완본.hwp",
     "2) Control Kit의 각 부품은 KS 규격품 동등 이상의 제품을 사용하고, LG전자 부품 승인 규격을 만족하는 제품을 사용한다.\n"
     "③ 양끝단의 전선과 단자 사이의 접속강도 및 발거력은 LG전자 규격 LG(68)- E-8007에 준하여 제작한다."),
    ("공고서.hwpx", "「중소기업제품 구매촉진 및 판로지원에 관한 법률」 제9조에 따라 직접생산확인증명서[공기조화기(4010170901)]를 소지한 자."),
]
FINDING = {
    "meta": {"bidNtceNm": "공기조화기 구매", "dminsttNm": "한국식품산업클러스터진흥원"},
    "grade": "A",
    "competition_items": [],
    "direct_prod": ["[공고서.hwpx] 제9조에 따라 직접생산확인증명서[공기조화기(4010170901)]를 소지한 자."],
    "hits": [{"brand": "LG", "models": ["E-8007"], "source": "시방서(공기조화기)_보완본.hwp",
              "snippet": "접속강도 및 발거력은 LG전자 규격 LG(68)- E-8007에 준하여 제작한다."}],
}


def answer(quotes, v="높음", j="낮음"):
    return json.dumps({"violation_likelihood": v, "justification_likelihood": j, "reasoning": "근거", "quotes": quotes},
                      ensure_ascii=False)


def test_unavailable_without_key(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert J.available() is False
    assert J.judge("R1", FINDING, DOCS) is None


def test_prompt_contains_excerpts_with_file_names():
    p = J.build_prompt("R26BK01744198-000", FINDING, DOCS)
    assert "[파일: 시방서(공기조화기)_보완본.hwp]" in p and "LG(68)- E-8007" in p
    assert "[파일: 공고서.hwpx]" in p and "직접생산확인증명서" in p
    assert "탐지 등급: A" in p and "LG E-8007" in p


def test_excerpt_limit():
    long = [("규격서.hwp", "가나다 " * 50000 + "삼성전자 모니터 지정" + " 라마바" * 50000)]
    f = {"hits": [{"source": "규격서.hwp", "snippet": "삼성전자 모니터 지정"}]}
    ex = J.build_excerpts(f, long, limit=3500)
    assert sum(len(c) for _, c in ex) <= 3500 and "삼성전자" in ex[0][1]


def test_m_grade_without_hits_uses_notice_head():
    ex = J.build_excerpts({"hits": [], "direct_prod": []}, [("입찰공고문.hwp", "공고 본문"), ("기타.xlsx", "x")])
    assert [n for n, _ in ex] == ["입찰공고문.hwp"]


def test_verify_quotes_whitespace_tolerant_and_rejects_fabrication():
    good, bad = J.verify_quotes([
        {"file": "시방서(공기조화기)_보완본.hwp", "text": "LG전자 부품 승인 규격을   만족하는 제품을 사용한다"},
        {"file": "공고서.hwpx", "text": "반드시 LG 제품만 납품하여야 한다"},
        {"file": "공고서.hwpx", "text": "LG"},
    ], DOCS)
    assert len(good) == 1 and good[0]["verified"] == "파일 일치"
    assert [b["why"] for b in bad] == ["원문에 없음", "너무 짧음"]


def test_quote_found_in_other_file_is_kept_but_marked():
    good, bad = J.verify_quotes([{"file": "규격서.hwp", "text": "직접생산확인증명서[공기조화기(4010170901)]를 소지한 자"}], DOCS)
    assert not bad and good[0]["file"] == "공고서.hwpx" and "다른 파일" in good[0]["verified"]


def test_parse_and_verify_discards_on_any_bad_quote():
    ok = J.parse_and_verify(answer([{"file": "공고서.hwpx", "text": "직접생산확인증명서[공기조화기(4010170901)]를 소지한 자"}]), DOCS)
    assert ok["ok"] and ok["위반 가능성"] == "높음" and len(ok["인용문"]) == 1
    bad = J.parse_and_verify(answer([{"file": "공고서.hwpx", "text": "직접생산확인증명서[공기조화기(4010170901)]를 소지한 자"},
                                     {"file": "공고서.hwpx", "text": "지어낸 문장은 원문에 없다"}]), DOCS)
    assert not bad["ok"] and "버림" in bad["reason"]
    assert not J.parse_and_verify(answer([]), DOCS)["ok"]
    assert not J.parse_and_verify("not json", DOCS)["ok"]
    assert not J.parse_and_verify(answer([{"file": "공고서.hwpx", "text": "직접생산확인증명서[공기조화기"}], v="매우높음"), DOCS)["ok"]


class FakeClient:
    def __init__(self, text, stop="end_turn"):
        self.calls = []
        self.text, self.stop = text, stop
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self.create))

    def create(self, **kw):
        self.calls.append(kw)
        return SimpleNamespace(stop_reason=self.stop, model=kw["model"], _request_id="req_test",
                               content=[SimpleNamespace(type="thinking", thinking=""), SimpleNamespace(type="text", text=self.text)])


def test_judge_with_injected_client_request_shape():
    c = FakeClient(answer([{"file": "시방서(공기조화기)_보완본.hwp", "text": "LG전자 규격 LG(68)- E-8007에 준하여 제작한다."}]))
    r = J.judge("R26BK01744198-000", FINDING, DOCS, client=c)
    assert r["ok"] and r["request_id"] == "req_test"
    kw = c.calls[0]
    assert kw["model"] == "claude-opus-5-5"
    assert kw["output_config"]["format"]["type"] == "json_schema"
    assert kw["output_config"]["format"]["schema"]["additionalProperties"] is False
    assert kw["fallbacks"] == "default" and "server-side-fallback-2026-07-01" in kw["betas"]
    assert "temperature" not in kw and "thinking" not in kw


def test_judge_refusal_and_truncation_are_not_judgements():
    assert J.judge("R1", FINDING, DOCS, client=FakeClient("", stop="refusal"))["ok"] is False
    assert J.judge("R1", FINDING, DOCS, client=FakeClient("{", stop="max_tokens"))["ok"] is False


def test_judge_api_error_does_not_raise():
    class Boom:
        beta = SimpleNamespace(messages=SimpleNamespace(create=lambda **k: (_ for _ in ()).throw(RuntimeError("down"))))
    r = J.judge("R1", FINDING, DOCS, client=Boom())
    assert r["ok"] is False and "API 오류" in r["reason"]
