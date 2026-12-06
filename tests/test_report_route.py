"""신고 경로(기본): 조달청 신고서·양식 문구, 지방중기청 주간 일괄 신고, 신고 뒤 후속 조치. 외부 접속 없음."""
import json
from datetime import date, datetime, timedelta

from g2b import cases as C
from g2b import config, follow, letter, pipeline, review, sme_batch

from test_follow import Unchanged
from test_workflow import NID, env, finding  # noqa: F401


def m_finding(agency="강원특별자치도 강릉시"):
    return {"grade": "M", "direct_prod": [], "hits": [], "competition_items": ["책상(5610170301)"], "price": 4.5e7,
            "meta": {"bidNtceNm": "사무용 책상 구매", "dminsttNm": agency, "presmptPrce": "45000000", "bidNtceDt": "20261201100000"},
            "institution": {"public": True, "kind": "지방자치단체"}}


def test_default_targets_are_report_route():
    assert letter.targets_for("S", config.Config()) == ("pps", "agency")
    assert letter.targets_for("M", config.Config()) == ("pps", "agency", "sme")
    c = config.Config()
    c.letter.route = "agency"
    assert letter.targets_for("M", c) == ("agency", "sme")


def test_pps_report_letter_and_form_text(env):
    store, root = env
    cfg = config.Config()
    cfg.sender.org, cfg.sender.name, cfg.sender.person, cfg.sender.phone = "○○조합", "○○조합 이사장", "홍길동", "02-000-0000"
    pipeline.step_register(store, cfg)
    folder = root / "letters" / NID
    pps = (folder / "letter_pps.md").read_text()
    assert "수신  조달청장(구매협력과장)" in pps and "자체조달 불법사항 신고" in pps
    assert "「전자조달의 이용 및 촉진에 관한 법률」 제13조제2항" in pps and "KKK-8300" in pps
    form = (folder / "report_pps.txt").read_text()
    assert "srchUnfairTyCd=4002" in form and "[신고 대상 기관] 서울특별시교육청" in form and "○○조합" in form
    assert (folder / "letter_pps.docx").exists() and (folder / "letter_agency.md").exists()
    lines = review.approve_and_maybe_send(store, NID, reviewer="t", cfg=cfg, findings={NID: finding()}, send_now=False)
    assert any("report_pps.txt" in x for x in lines) and any("--via 조달청신고" in x for x in lines)


def test_sme_weekly_batch_groups_by_office_and_marks_sent(env, tmp_path):
    store, root = env
    ids = {"R26BK09000001-000": "강원특별자치도 강릉시", "R26BK09000002-000": "강원특별자치도 원주시",
           "R26BK09000003-000": "서울특별시 중구", "R26BK09000004-000": "한국환경공단"}
    fs = {n: m_finding(a) for n, a in ids.items()}
    C.FINDINGS.write_text(json.dumps(fs, ensure_ascii=False))
    for n, f in fs.items():
        C.register(store, n, f, actor="test", make_letter=False)
        store.approve(n, reviewer="t")
    cfg = config.Config()
    r = sme_batch.build(store, cfg, today=date(2026, 12, 7), out_root=tmp_path)
    g = r["groups"]
    assert sorted(len(x["nids"]) for x in g.values()) == [1, 1, 2]
    assert "강원지방중소벤처기업청장(지역정책과장)" in g and sme_batch.UNKNOWN in g
    text = open(g["강원지방중소벤처기업청장(지역정책과장)"]["md"]).read()
    assert "일괄 신고(2건" in text and "R26BK09000001" in text and "판로지원" in text and text.count("공고번호") == 2
    done = sme_batch.mark_sent(store, tmp_path / "2026-12-07", via="문서24", actor="human:t", office="강원")
    assert sorted(done) == ["R26BK09000001-000", "R26BK09000002-000"]
    assert store.get("R26BK09000001-000")["status"] == "송부" and "지방중기청" in store.get("R26BK09000001-000")["sent_via"]
    assert {c["nid"] for c in sme_batch.pending(store)} == {"R26BK09000003-000", "R26BK09000004-000"}


def test_batch_runs_weekly(env):
    store, _ = env
    mon = datetime(2026, 12, 7, 8)
    assert sme_batch.due(store, now=mon)
    store.meta_set("sme_batch_last", mon.isoformat())
    assert not sme_batch.due(store, now=mon + timedelta(hours=3))
    assert not sme_batch.due(store, now=mon + timedelta(days=2))
    assert sme_batch.due(store, now=mon + timedelta(days=7))


def test_reported_case_escalates_instead_of_agency_reminder(env):
    store, root = env
    cfg = config.Config()
    pipeline.step_register(store, cfg)
    review.approve(store, NID, reviewer="t", cfg=cfg, findings={NID: finding()})
    store.mark_sent(NID, actor="human:t", via="조달청신고")
    store.set(NID, sent_at=(datetime.now() - timedelta(days=11)).strftime("%Y-%m-%dT%H:%M:%S"))
    C.verify(store, remote=Unchanged())
    p = follow.plan(store, cfg)
    assert not p["due"] and p["escalate"] and "국민신문고" in p["escalate"][0]["why"]
