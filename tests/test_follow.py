"""전체 흐름: 탐지 → 공문 초안 → 승인·발송 → 수정 확인 → 재요청(리마인드) → 시정 확인 자동 종결. 외부 접속 없음."""
from datetime import datetime, timedelta

import pytest

from g2b import cases as C
from g2b import config, follow, pipeline, review, send

from test_workflow import AFTER, BEFORE, NID, Remote, env, finding  # noqa: F401 — 같은 가상 공고·저장소 fixture

AGENCY_TO = "contract@sen.go.kr"


class FakeTransport:
    def __init__(self):
        self.msgs = []

    def send(self, msg):
        self.msgs.append(msg)
        return {"id": f"fake-{len(self.msgs)}", "refused": []}


class Unchanged(Remote):
    def __init__(self):
        super().__init__(text=BEFORE, order="000")

    def orders(self, biz):
        return [{"order": "000", "kind": "등록공고"}]


def cfg_on(**send_kw) -> config.Config:
    c = config.Config()
    c.sender.name, c.sender.org, c.sender.person, c.sender.phone = "○○조합 이사장", "○○조합", "홍길동", "02-000-0000"
    c.send.enabled, c.send.channel, c.send.mail_from = True, "smtp", "notice@example.org"
    c.send.check_latest, c.send.require_llm = False, False
    c.send.recipients = {"서울특별시교육청": AGENCY_TO}
    c.letter.reply_days = 14
    for k, v in send_kw.items():
        setattr(c.send, k, v)
    return c


def _sent_days_ago(store, days):
    store.set(NID, sent_at=(datetime.now() - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%S"))


def _send_first_letter(store, cfg, tr):
    pipeline.step_register(store, cfg)
    review.approve(store, NID, reviewer="tester", cfg=cfg, findings={NID: finding()})
    r = send.deliver(store, NID, cfg, tr, actor="human:tester", finding=finding())
    assert r["result"] == "sent", r
    assert store.get(NID)["status"] == "송부"


def test_full_lifecycle_email_reminder_then_auto_close(env):
    store, root = env
    cfg, tr = cfg_on(), FakeTransport()
    _send_first_letter(store, cfg, tr)
    assert tr.msgs[0]["To"] == AGENCY_TO

    # 모니터링: 아직 그대로 → 미수정, 송부 직후라 재요청하지 않음
    res = C.verify(store, remote=Unchanged(), auto_close=True)[0]
    assert res["verdict"].startswith(follow.NOT_FIXED) and store.get(NID)["status"] == "확인중"
    r = follow.run(store, cfg, transport_factory=lambda c: tr)
    assert not r["sent"] and any("이후" in x["why"] for x in r["skipped"])

    # 8일이 지나도 미수정 → 1차 재요청을 같은 주소로
    _sent_days_ago(store, 8)
    C.verify(store, remote=Unchanged(), auto_close=True)
    r = follow.run(store, cfg, transport_factory=lambda c: tr)
    assert [x["n"] for x in r["sent"]] == [1]
    m = tr.msgs[-1]
    assert m["To"] == AGENCY_TO and "[재요청]" in m["Subject"]
    names = sorted(p.get_filename() for p in m.iter_attachments())
    assert names == ["letter_agency.docx", "reminder_1.docx"]
    body = (root / "letters" / NID / "reminder_1.md").read_text()
    assert "다시 확인한 결과" in body and "끝." in body and store.get(NID)["reply_due"]
    assert any(s["mode"] == "remind" and s["status"] == "sent" for s in store.sends(NID))

    # 같은 날 다시 돌려도 중복 발송 없음
    assert not follow.run(store, cfg, transport_factory=lambda c: tr)["sent"]

    # 기관이 정정 → 시정 확인되면 자동 종결
    res = C.verify(store, remote=Remote(), auto_close=True)[0]
    assert res["applied"] and store.get(NID)["status"] == "종결" and store.get(NID)["outcome"] == "정정됨"
    assert not follow.plan(store, cfg)["due"]


def test_no_auto_close_when_ambiguous(env):
    store, root = env
    cfg, tr = cfg_on(), FakeTransport()
    _send_first_letter(store, cfg, tr)
    other = AFTER + "\n납품물품: 대한정밀 ZX-1000 제품으로 납품한다."
    res = C.verify(store, remote=Remote(text=other), auto_close=True)[0]
    assert not res["applied"] and store.get(NID)["status"] == "확인중"


def test_manual_path_drafts_once_and_records_human_send(env):
    store, root = env
    cfg = cfg_on()
    pipeline.step_register(store, cfg)
    review.approve(store, NID, reviewer="tester", cfg=cfg, findings={NID: finding()})
    store.mark_sent(NID, actor="human:tester", via="문서24")
    _sent_days_ago(store, 8)
    C.verify(store, remote=Unchanged())
    off = cfg_on(enabled=False)
    r = follow.run(store, off)
    assert [x["n"] for x in r["manual"]] == [1] and (root / "letters" / NID / "reminder_1.docx").exists()
    again = follow.run(store, off)
    assert not again["manual"] and again["manual_pending"][0]["n"] == 1  # 초안을 날마다 새로 만들지 않음
    assert follow.mark_sent(store, NID, actor="human:tester", via="문서24") == 1
    with pytest.raises(C.TransitionError):
        follow.mark_sent(store, NID, actor="human:tester")
    nxt = follow.plan(store, off)
    assert not nxt["due"] and any("2차" in x["why"] for x in nxt["skipped"])


def test_reply_near_deadline_and_max_stop_reminders(env):
    store, root = env
    cfg = cfg_on(enabled=False)
    pipeline.step_register(store, cfg)
    review.approve(store, NID, reviewer="tester", cfg=cfg, findings={NID: finding()})
    store.mark_sent(NID, actor="human:tester", via="문서24")
    _sent_days_ago(store, 30)
    C.verify(store, remote=Unchanged())
    soon = (datetime.now() + timedelta(hours=10)).strftime("%Y%m%d%H%M%S")
    store.set(NID, deadline=soon)
    assert follow.plan(store, cfg)["near_deadline"]
    store.set(NID, deadline="20991231100000")
    store.reply(NID, actor="human:tester", note="검토 중이라는 회신")
    assert any("회신" in x["why"] for x in follow.plan(store, cfg)["skipped"])
    cfg.follow.skip_if_reply = False
    cfg.follow.remind_max = 0
    assert any("모두 함" in x["why"] for x in follow.plan(store, cfg)["skipped"])


def test_redirect_mode_sends_reminder_only_to_test_address(env, monkeypatch):
    store, root = env
    cfg, tr = cfg_on(), FakeTransport()
    _send_first_letter(store, cfg, tr)
    _sent_days_ago(store, 8)
    C.verify(store, remote=Unchanged())
    cfg.send.redirect_to = "me@example.org"
    r = follow.run(store, cfg, transport_factory=lambda c: tr)
    assert [x["n"] for x in r["test"]] == [1] and not r["sent"]
    assert tr.msgs[-1]["To"] == "me@example.org" and tr.msgs[-1]["Subject"].startswith("[시험]")
    cfg.send.redirect_to = ""
    assert follow.plan(store, cfg)["due"][0]["n"] == 1  # 시험 발송은 실제 재요청 횟수에 넣지 않음
