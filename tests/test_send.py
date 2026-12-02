"""S-1 정책 기반 자동 승인 + 이메일 발송. SMTP 는 가짜로 바꾸고 실제 네트워크를 쓰지 않는다."""
import email
import json
import smtplib
from datetime import datetime, timedelta

import pytest

from g2b import cases as C
from g2b import config, letter, pipeline, review, send

NOW = datetime(2026, 12, 1, 9, 0)
FAR = (NOW + timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S")
NID = "R26BK00000001-000"


def finding(**kw):
    v = {
        "grade": "A",
        "meta": {"bidNtceNm": "공기조화기 구매", "dminsttNm": "한국○○진흥원", "ntceInsttNm": "조달청", "bidNtceDt": "20261120"},
        "direct_prod": ["[공고서.hwpx] 직접생산확인증명서를 소지한 자"],
        "mfg_only": True,
        "competition_items": [],
        "hits": [{"brand": "LG", "matched": "LG", "models": ["E-8007"], "equiv": False, "compat": False, "mandate": False,
                  "snippet": "LG전자 규격 LG(68)- E-8007에 준하여 제작한다.", "source": "시방서.hwp"}],
        "parse_errors": [],
        "institution": {"public": True, "regime": "국가", "kind": "공공기관", "reason": ""},
    }
    v.update(kw)
    return v


def cfg(enabled=True, **send_kw):
    sc = dict(enabled=enabled, smtp_host="smtp.example.org", smtp_from="sender@example.org", smtp_user="",
              bcc="copy@example.org", recipients={})
    sc.update(send_kw)
    return config.Config(
        sender=config.Sender(name="○○협동조합 이사장", person="홍길동", phone="02-000-0000"),
        send=config.SendCfg(**sc),
    )


class FakeTransport:
    def __init__(self, fail=False):
        self.sent, self.fail = [], fail

    def send(self, msg):
        if self.fail:
            raise OSError("연결 실패(가짜)")
        self.sent.append(msg)


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("시험에서 실제 SMTP 연결 시도")

    monkeypatch.setattr(smtplib, "SMTP", boom)
    monkeypatch.setattr(smtplib, "SMTP_SSL", boom)
    monkeypatch.delenv("G2B_SMTP_PASSWORD", raising=False)


@pytest.fixture
def env(tmp_path, monkeypatch):
    for mod, name, sub in ((letter, "OUT", "letters"), (letter, "RAW", "raw"), (letter, "DETAIL", "detail"),
                           (C, "DETAIL", "detail"), (send, "OUTBOX", "outbox")):
        monkeypatch.setattr(mod, name, tmp_path / sub)
    notices = tmp_path / "notices.jsonl"
    notices.write_text(json.dumps({"bidNtceNo": "R26BK00000001", "bidNtceOrd": "000", "dminsttNm": "한국○○진흥원",
                                   "dminsttCd": "B551234",
                                   "contact": {"inst": "한국○○진흥원", "dept": "경영지원부", "name": "조**",
                                               "email": "buyer@agency.example.kr"}}, ensure_ascii=False) + "\n")
    monkeypatch.setattr(letter, "NOTICES", notices)
    monkeypatch.setattr(config, "DEFAULT_PATH", tmp_path / "config.toml")
    store = C.Store(tmp_path / "cases.db")
    yield store, tmp_path
    store.close()


def pending(store, v=None, nid=NID, deadline=FAR):
    v = v or finding()
    store.create(nid, v, actor="test")
    store.set(nid, deadline=deadline)
    if v["grade"] in letter.TYPE_BY_GRADE:
        letter.write_letters(nid, v, ("agency",), config.Config())
    store.transition(nid, "검토대기", actor="test")
    return v


def run_policy(store, c, findings, transport):
    calls = []

    def factory(cfg_):
        calls.append(1)
        return transport

    r = send.auto_policy(store, c, findings, transport_factory=factory, now=NOW)
    return r, calls


# ---------------------------------------------------------------- 꺼져 있으면 어떤 경로로도 전송 없음


def test_disabled_sends_nothing_by_any_path(env):
    store, tmp = env
    v = pending(store)
    c = cfg(enabled=False)
    t = FakeTransport()
    r, calls = run_policy(store, c, {NID: v}, t)
    assert calls == [] and t.sent == [] and r["sent"] == [] and not r["enabled"]
    assert store.get(NID)["status"] == "검토대기"
    assert "자동 발송 꺼짐" in store.get(NID)["auto_hold"]
    with pytest.raises(send.SendDisabled):
        send.SmtpTransport(c)
    review.approve(store, NID, reviewer="kim", cfg=c, findings={NID: v})  # 사람이 승인해도
    with pytest.raises(send.SendDisabled):
        send.deliver(store, NID, c, t, actor="send:kim")
    with pytest.raises(send.SendDisabled):
        send.send_test(store, NID, c, t, "me@example.org")
    assert t.sent == [] and store.get(NID)["status"] == "승인" and not store.was_sent(NID)


def test_enabled_must_be_boolean_true(tmp_path):
    p = tmp_path / "config.toml"
    p.write_text('[send]\nenabled = "true"\n')
    assert config.load(p).send.enabled is False
    p.write_text("[send]\nenabled = true\n")
    assert config.load(p).send.enabled is True
    assert config.load(tmp_path / "none.toml").send.enabled is False


def test_cli_refuses_real_send_when_disabled(env, monkeypatch):
    store, _ = env
    pending(store)
    monkeypatch.setattr(send, "make_transport", lambda c: pytest.fail("전송 수단을 만들면 안 됨"))
    monkeypatch.setattr(C, "open_store", lambda *a, **k: C.Store(store.path))
    with pytest.raises(SystemExit):
        send.main(["--nid", NID, "--yes"])
    with pytest.raises(SystemExit):
        send.main(["--nid", NID, "--test-to", "me@example.org"])


def test_pipeline_with_default_config_sends_nothing(env, monkeypatch):
    store, tmp = env
    v = pending(store)
    fp = tmp / "findings.json"
    fp.write_text(json.dumps({NID: v}, ensure_ascii=False))
    monkeypatch.setattr(C, "FINDINGS", fp)
    t = FakeTransport()
    a = pipeline.argparse.Namespace(since="1d", no_collect=True, no_scan=True, no_llm=True, no_verify=True,
                                    out=str(tmp / "daily"), db=str(store.path), lock=str(tmp / "run.lock"),
                                    transport_factory=lambda c: pytest.fail("꺼져 있는데 전송 수단 생성"))
    last = pipeline.run(a)
    assert last["send_enabled"] is False and last["sent"] == 0 and t.sent == []
    assert {s["name"]: s["status"] for s in last["steps"]}["발송"] == "꺼짐"
    md = (tmp / "daily" / f"{last['day']}.md").read_text()
    assert "## 발송" in md and "꺼짐" in md


# ---------------------------------------------------------------- 발신 정보·보류 사유


def test_incomplete_sender_blocks_send(env):
    store, _ = env
    v = pending(store)
    c = cfg()
    c.sender.person = ""
    t = FakeTransport()
    r, calls = run_policy(store, c, {NID: v}, t)
    assert t.sent == [] and calls == [] and store.get(NID)["status"] == "검토대기"
    assert any("발신 정보 없음: 담당자" in x for x in r["held"][0]["reasons"])
    review.approve(store, NID, reviewer="kim", cfg=c, findings={NID: v})
    assert send.deliver(store, NID, c, t, actor="send:kim", now=NOW)["result"] == "refused" and t.sent == []


def _with_hit(**h):
    v = finding()
    v["hits"] = [{**v["hits"][0], **h}]
    return v


@pytest.mark.parametrize("v,cf,deadline,needle", [
    (_with_hit(compat=True), {}, FAR, "compat"),
    (_with_hit(source="사전규격/시방서.hwp"), {}, FAR, "사전규격"),
    (finding(institution={"public": None, "regime": None, "kind": "미상", "reason": ""}), {}, FAR, "public=None"),
    (finding(institution={"public": False, "regime": "기타", "kind": "사립대", "reason": ""}), {}, FAR, "public=False"),
    ({**finding(), "institution": None}, {}, FAR, "public=None"),
    (finding(llm={"ok": True, "위반 가능성": "중간", "정당 사유 가능성": "높음"}), {}, FAR, "LLM"),
    (finding(parse_errors=["a.pdf: 암호"]), {}, FAR, "읽지 못한 첨부"),
    (finding(), {}, (NOW + timedelta(hours=10)).strftime("%Y-%m-%d %H:%M:%S"), "마감까지"),
    (finding(), {}, "", "마감일 미상"),
    (finding(grade="M"), {}, FAR, "자동 발송 대상 아님"),
    (finding(grade="B"), {}, FAR, "자동 발송 대상 아님"),
    (finding(grade="P"), {}, FAR, "자동 발송 대상 아님"),
    (finding(undecidable="첨부를 받지 못함"), {}, FAR, "판단 불가"),
    (finding(), {"smtp_host": ""}, FAR, "SMTP 설정 없음"),
])
def test_any_hold_reason_blocks_auto_approval(env, v, cf, deadline, needle):
    store, _ = env
    pending(store, v, deadline=deadline)
    t = FakeTransport()
    r, _ = run_policy(store, cfg(**cf), {NID: v}, t)
    assert t.sent == [] and store.get(NID)["status"] == "검토대기"
    reasons = " ".join(r["held"][0]["reasons"]) if r["held"] else " ".join(r["manual"][0]["reasons"])
    assert needle in reasons
    assert not any(h["actor"] == C.AUTO_ACTOR and h["to_status"] == "승인" for h in store.history(NID))


def test_llm_low_justification_or_discarded_verdict_does_not_block(env):
    store, _ = env
    v = finding(llm={"ok": False, "정당 사유 가능성": "높음", "reason": "인용 검증 실패"})
    pending(store, v)
    t = FakeTransport()
    r, _ = run_policy(store, cfg(), {NID: v}, t)
    assert len(t.sent) == 1


def test_m_needs_public_true_even_when_allowed(env):
    store, _ = env
    v = finding(grade="M", institution={"public": None, "regime": None, "kind": "미상", "reason": ""})
    pending(store, v)
    t = FakeTransport()
    run_policy(store, cfg(auto_grades=["A", "T", "M"]), {NID: v}, t)
    assert t.sent == []


def test_no_recipient_means_manual(env, monkeypatch):
    store, tmp = env
    (tmp / "notices.jsonl").write_text("")
    v = pending(store)
    t = FakeTransport()
    r, _ = run_policy(store, cfg(), {NID: v}, t)
    assert t.sent == [] and r["manual"] and "수동 송부 필요" in r["manual"][0]["reasons"][0]
    # 사람이 승인한 건을 보내려 해도 주소가 없으면 '수동 송부 필요', 상태는 승인 유지
    review.approve(store, NID, reviewer="kim", cfg=cfg(), findings={NID: v})
    res = send.deliver(store, NID, cfg(), t, actor="send:kim", finding=v, now=NOW)
    assert res["result"] == "manual" and store.get(NID)["status"] == "승인" and t.sent == []


def test_recipient_order(env):
    store, tmp = env
    v = finding()
    assert send.recipient(NID, v, cfg()) == ("buyer@agency.example.kr", "공고 수요기관 담당자 이메일")
    (tmp / "notices.jsonl").write_text(json.dumps({"bidNtceNo": "R26BK00000001", "bidNtceOrd": "000",
                                                   "dminsttCd": "B551234", "contact": {"email": "조**@x"}}) + "\n")
    assert send.recipient(NID, v, cfg(recipients={"한국○○진흥원": "a@x.kr"}))[0] == "a@x.kr"
    assert send.recipient(NID, v, cfg(recipients={"B551234": "b@x.kr"}))[0] == "b@x.kr"
    assert send.recipient(NID, v, cfg()) == ("", "")


def test_daily_limit(env):
    store, _ = env
    vs = {}
    for i in range(3):
        nid = f"R26BK0000001{i}-000"
        vs[nid] = pending(store, finding(), nid=nid)
    t = FakeTransport()
    r, _ = run_policy(store, cfg(daily_limit=2, recipients={"한국○○진흥원": "a@x.kr"}), vs, t)
    assert len(t.sent) == 2 and len(r["held"]) == 1 and "일일 한도" in " ".join(r["held"][0]["reasons"])


# ---------------------------------------------------------------- 자동 승인 경로·이중 발송


def test_auto_policy_happy_path_records_auto_policy(env):
    store, _ = env
    v = pending(store)
    t = FakeTransport()
    r, calls = run_policy(store, cfg(), {NID: v}, t)
    assert [x["nid"] for x in r["sent"]] == [NID] and calls == [1]
    c = store.get(NID)
    assert c["status"] == "송부" and c["sent_via"] == "email:buyer@agency.example.kr"
    hist = [(h["to_status"], h["actor"]) for h in store.history(NID)]
    assert ("승인", "auto-policy") in hist and ("송부", "auto-policy") in hist
    msg = t.sent[0]
    assert msg["To"] == "buyer@agency.example.kr" and msg["Bcc"] == "copy@example.org"
    assert "입찰공고 규격 관련 시정 요청" in msg["Subject"] and msg["Message-ID"]
    names = [p.get_filename() for p in msg.iter_attachments()]
    assert "letter_agency.docx" in names
    row = [s for s in store.sends(NID) if s["mode"] == "smtp"][0]
    assert row["status"] == "sent" and row["message_id"] == msg["Message-ID"] and len(row["sha256"]) == 64


def test_no_double_send(env):
    store, _ = env
    v = pending(store)
    t = FakeTransport()
    run_policy(store, cfg(), {NID: v}, t)
    run_policy(store, cfg(), {NID: v}, t)
    assert len(t.sent) == 1
    assert send.deliver(store, NID, cfg(), t, actor="send:kim", now=NOW)["result"] == "already"
    assert len(t.sent) == 1


def test_interrupted_send_is_not_retried_automatically(env):
    store, _ = env
    v = pending(store)
    review.approve(store, NID, reviewer="kim", cfg=cfg(), findings={NID: v})
    store.add_send(NID, mode="smtp", status="sending", recipient="buyer@agency.example.kr")  # 결과 기록 전 중단
    t = FakeTransport()
    assert send.deliver(store, NID, cfg(), t, actor="send:kim", now=NOW)["result"] == "already" and t.sent == []


def test_transport_failure_keeps_approved_and_retries_once(env):
    store, _ = env
    v = pending(store)
    r, _ = run_policy(store, cfg(), {NID: v}, FakeTransport(fail=True))
    assert r["failed"] and store.get(NID)["status"] == "승인" and not store.was_sent(NID)
    t = FakeTransport()
    run_policy(store, cfg(), {NID: v}, t)
    run_policy(store, cfg(), {NID: v}, t)
    assert len(t.sent) == 1 and store.get(NID)["status"] == "송부"


def test_transport_setup_failure_does_not_approve(env):
    store, _ = env
    v = pending(store)

    def factory(c):
        raise send.SendError("SMTP 비밀번호 없음")

    r = send.auto_policy(store, cfg(), {NID: v}, transport_factory=factory, now=NOW)
    assert r["failed"] and store.get(NID)["status"] == "검토대기"


# ---------------------------------------------------------------- 사람 승인 경로·시험 전송·미리보기


def test_human_review_path_still_works(env):
    store, _ = env
    v = pending(store)
    review.approve(store, NID, reviewer="kim", cfg=cfg(), findings={NID: v})
    assert store.approved_by(NID) == "review:kim"
    t = FakeTransport()
    # 자동 정책은 사람이 승인한 건을 대신 보내지 않는다
    run_policy(store, cfg(), {NID: v}, t)
    assert t.sent == []
    res = send.deliver(store, NID, cfg(), t, actor="send:kim", finding=v, now=NOW)
    assert res["result"] == "sent" and store.get(NID)["status"] == "송부"
    assert [h["actor"] for h in store.history(NID) if h["to_status"] == "송부"] == ["send:kim"]


def test_manual_sent_record_path_still_works(env):
    store, _ = env
    pending(store)
    review.approve(store, NID, reviewer="kim", cfg=config.Config(), findings={})
    store.mark_sent(NID, actor="human:kim", via="문서24")
    assert store.get(NID)["status"] == "송부"


def test_send_requires_approval(env):
    store, _ = env
    pending(store)
    t = FakeTransport()
    assert send.deliver(store, NID, cfg(), t, actor="send:kim", now=NOW)["result"] == "refused" and t.sent == []


def test_test_to_does_not_change_state(env):
    store, _ = env
    v = pending(store)
    t = FakeTransport()
    r = send.send_test(store, NID, cfg(), t, "me@example.org")
    assert r["result"] == "test-sent" and t.sent[0]["To"] == "me@example.org" and t.sent[0]["Bcc"] is None
    assert t.sent[0]["Subject"].startswith("[시험] ")
    assert store.get(NID)["status"] == "검토대기" and not store.was_sent(NID)


def test_dry_run_writes_eml_without_transport_even_when_disabled(env):
    store, tmp = env
    pending(store)
    p = send.write_eml(store, NID, cfg(enabled=False))
    assert p.exists() and p.parent == tmp / "outbox" / NID
    m = email.message_from_bytes(p.read_bytes())
    assert m["To"] == "buyer@agency.example.kr" and m["X-G2B-Case"] == NID
    assert store.get(NID)["status"] == "검토대기" and not store.was_sent(NID)


def test_attachment_size_cap(env):
    store, tmp = env
    v = pending(store)
    att = tmp / "letters" / NID / "attachments"
    att.mkdir(parents=True, exist_ok=True)
    (att / "큰파일.pdf").write_bytes(b"x" * 2_000_000)
    (att / "작은파일.hwp").write_bytes(b"y" * 1000)
    c = cfg(max_attach_mb=1)
    msg, digest, omitted = send.build_message(NID, c, "a@x.kr")
    names = [p.get_filename() for p in msg.iter_attachments()]
    assert "큰파일.pdf" in omitted and "작은파일.hwp" in names and "용량 제한" in msg.get_body().get_content()


def test_password_never_from_config(tmp_path, monkeypatch):
    p = tmp_path / "config.toml"
    p.write_text('[send]\nsmtp_password = "secret"\npassword = "secret"\n')
    c = config.load(p)
    assert not hasattr(c.send, "smtp_password") and not hasattr(c.send, "password")
    monkeypatch.setenv("G2B_SMTP_PASSWORD", "from-env")
    assert config.smtp_password() == "from-env"
