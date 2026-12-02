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
        "llm": {"ok": True, "verdict": "위반 가능성 높음", "confidence": "high", "legit_reasons": [], "agree": True, "n_votes": 2, "evidence_hash": "H1",
                "위반 가능성": "높음", "정당 사유 가능성": "낮음", "판단 근거": "", "인용문": []},
        "confidence": "high", "confidence_score": 0.9, "reasons": ["직접생산 요구 + 규격서 모델 지정"], "counter_signals": [],
        "evidence_hash": "H1",
    }
    v.update(kw)
    return v


def cfg(enabled=True, **send_kw):
    sc = dict(enabled=enabled, smtp_host="smtp.example.org", mail_from="sender@example.org", smtp_user="",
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
            raise self.fail if isinstance(self.fail, BaseException) else send.SendRejected("연결 실패(가짜)")
        self.sent.append(msg)


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("시험에서 실제 SMTP 연결 시도")

    monkeypatch.setattr(smtplib, "SMTP", boom)
    monkeypatch.setattr(smtplib, "SMTP_SSL", boom)
    import os

    for k in list(os.environ):  # 개발자 셸·.env 의 값이 시험에 섞이지 않게
        if k.startswith("G2B_") or k in ("ANTHROPIC_API_KEY", "RESEND_API_KEY"):
            monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("RESEND_API_KEY", "re_test_only")  # 가짜 키(실제 API 호출 없음)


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
    from g2b import recipients

    monkeypatch.setattr(recipients, "NOTICES", notices)
    monkeypatch.setattr(recipients, "DATA", tmp_path)
    recipients.reset_cache()
    std_detail(tmp_path, NID, "buyer@agency.example.kr")
    monkeypatch.setattr(config, "DEFAULT_PATH", tmp_path / "config.toml")
    # 발송 직전 최신 차수 확인은 시험에서 가짜로(나라장터 접속 금지)
    monkeypatch.setattr(send, "latest_version", lambda c, **k: {"ok": True, "latest": c.get("base_order") or "000", "kind": "등록공고"})
    store = C.Store(tmp_path / "cases.db")
    yield store, tmp_path
    store.close()
    recipients.reset_cache()


def add_att(tmp_path, nid, name, data):
    """초안을 만든 뒤 근거 파일을 더하는 시험용 — manifest 에도 올린다(목록에 없는 파일은 첨부하지 않으므로)."""
    folder = tmp_path / "letters" / nid
    (folder / "attachments").mkdir(parents=True, exist_ok=True)
    (folder / "attachments" / name).write_bytes(data)
    man = folder / "manifest.json"
    m = json.loads(man.read_text()) if man.exists() else {}
    m["attachments"] = sorted(set(m.get("attachments") or []) | {name})
    man.write_text(json.dumps(m, ensure_ascii=False))


def std_detail(tmp_path, nid, email):
    """표준 상세(수요기관 담당자 항목에 이메일)."""
    d = tmp_path / "detail"
    d.mkdir(exist_ok=True)
    (d / f"{nid}.json").write_text(json.dumps({"dmItemMap": {}, "dmItemList2": [{"dmstUntyGrpNm": "한국○○진흥원", "eml": email}]}))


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
    # 기본 설정은 발송 단계 자체를 건너뛴다([run] send = false)
    assert {s["name"]: s["status"] for s in last["steps"]}["발송"] in ("꺼짐", "건너뜀")
    md = (tmp / "daily" / f"{last['day']}.md").read_text()
    assert "| 발송 | 건너뜀 |" in md or ("## 발송" in md and "꺼짐" in md)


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
    (finding(), {"mail_from": ""}, FAR, "발송 설정 없음"),
    (finding(), {"channel": "smtp", "smtp_host": ""}, FAR, "G2B_SMTP_HOST"),
    (finding(), {"mail_from": "onboarding@resend.dev"}, FAR, "Resend 시험 주소"),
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


def test_discarded_llm_verdict_does_not_block_when_llm_not_required(env):
    store, _ = env
    v = finding(llm={"ok": False, "정당 사유 가능성": "높음", "reason": "인용 검증 실패"})
    pending(store, v)
    t = FakeTransport()
    run_policy(store, cfg(require_llm=False), {NID: v}, t)
    assert len(t.sent) == 1


@pytest.mark.parametrize("llm,needle", [
    (None, "LLM 판정 없음"),
    ({"ok": False, "reason": "인용 검증 실패", "verdict": "위반 가능성 높음", "confidence": "high", "evidence_hash": "H1"}, "LLM 판정 무효"),
    ({"ok": True, "verdict": "판단 보류", "confidence": "high", "legit_reasons": [], "evidence_hash": "H1"}, "판정 '판단 보류'"),
    ({"ok": True, "verdict": "위반 가능성 높음", "confidence": "medium", "legit_reasons": [], "evidence_hash": "H1"}, "LLM 동의 안 함"),
    ({"ok": True, "verdict": "위반 가능성 높음", "confidence": "high", "legit_reasons": ["기존 설비 호환"], "agree": True,
      "n_votes": 2, "evidence_hash": "H1"}, "정당 사유: 기존 설비 호환"),
    ({**finding()["llm"], "evidence_hash": "OLD"}, "LLM 판정이 지금 근거와 다름"),
])
def test_require_llm_blocks_auto_approval(env, llm, needle):
    store, _ = env
    v = finding(llm=llm)
    pending(store, v)
    t = FakeTransport()
    r, _ = run_policy(store, cfg(), {NID: v}, t)
    assert t.sent == [] and store.get(NID)["status"] == "검토대기"
    assert needle in " ".join(r["held"][0]["reasons"])


def test_llm_consent_uses_auto_send_ok(env, monkeypatch):
    from g2b import llm_judge

    store, _ = env
    v = finding()
    pending(store, v)
    monkeypatch.setattr(llm_judge, "auto_send_ok", lambda llm: False)
    t = FakeTransport()
    r, _ = run_policy(store, cfg(), {NID: v}, t)
    assert t.sent == [] and "LLM 동의 안 함" in " ".join(r["held"][0]["reasons"])
    monkeypatch.setattr(llm_judge, "auto_send_ok", lambda llm: True)
    run_policy(store, cfg(), {NID: v}, t)
    assert len(t.sent) == 1


@pytest.mark.parametrize("conf,needle", [("medium", "탐지 신뢰도 medium"), ("low", "탐지 신뢰도 low"),
                                         (None, "탐지 신뢰도 없음")])
def test_detection_confidence_must_be_high(env, conf, needle):
    store, _ = env
    v = finding(confidence=conf, counter_signals=["여러 제조사 열거"])
    if conf is None:
        v.pop("confidence")
    pending(store, v)
    t = FakeTransport()
    r, _ = run_policy(store, cfg(), {NID: v}, t)
    reasons = " ".join(r["held"][0]["reasons"])
    assert t.sent == [] and needle in reasons and ("여러 제조사 열거" in reasons or conf is None)


def test_confidence_and_llm_not_applied_to_redirect(env):
    store, _ = env
    v = finding(confidence="low", llm=None)
    pending(store, v)
    t = FakeTransport()
    r, _ = run_policy(store, rcfg(), {NID: v}, t)
    assert len(t.sent) == 1 and t.sent[0]["To"] == ME


def test_non_requirement_hits_do_not_trigger_compat_hold(env):
    store, _ = env
    v = finding()
    v["hits"].append({**v["hits"][0], "compat": True, "role": "price_source", "source": "내역서.xlsx", "models": []})
    pending(store, v)
    t = FakeTransport()
    run_policy(store, cfg(), {NID: v}, t)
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
    (tmp / "detail" / f"{NID}.json").unlink()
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
    addr, why = send.recipient(NID, v, cfg())
    assert addr == "buyer@agency.example.kr" and "나라장터" in why
    (tmp / "notices.jsonl").write_text(json.dumps({"bidNtceNo": "R26BK00000001", "bidNtceOrd": "000",
                                                   "dminsttCd": "B551234", "contact": {"email": "조**@x"}}) + "\n")
    assert send.recipient(NID, v, cfg(recipients={"한국○○진흥원": "a@x.kr"}))[0] == "a@x.kr"
    assert send.recipient(NID, v, cfg(recipients={"B551234": "b@x.kr"}))[0] == "b@x.kr"
    assert send.recipient(NID, v, cfg()) == ("", "")


def test_daily_limit(env):
    store, tmp = env
    vs = {}
    lines = []
    for i in range(3):
        nid = f"R26BK0000001{i}-000"
        vs[nid] = pending(store, finding(), nid=nid)
        lines.append(json.dumps({"bidNtceNo": nid[:-4], "bidNtceOrd": "000", "dminsttNm": "한국○○진흥원",
                                 "contact": {"inst": "한국○○진흥원", "email": f"buyer{i}@agency.example.kr"}}))
        std_detail(tmp, nid, f"buyer{i}@agency.example.kr")
    (tmp / "notices.jsonl").write_text("\n".join(lines) + "\n")
    t = FakeTransport()
    r, _ = run_policy(store, cfg(daily_limit=2), vs, t)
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
    assert "입찰공고 직접생산 관련 확인 및 시정 요청" in msg["Subject"] and msg["Message-ID"]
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
    # 확실히 안 보내진 실패(연결 전 거부)만 다시 시도한다. 결과 불명은 test_audit_fixes 의 03 참고
    r, _ = run_policy(store, cfg(), {NID: v}, FakeTransport(fail=send.SendRejected("연결 거부(가짜)")))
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
    v = pending(store)
    review.approve(store, NID, reviewer="kim", cfg=config.Config(), findings={NID: v})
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
    add_att(tmp, NID, "큰파일.pdf", b"x" * 2_000_000)
    add_att(tmp, NID, "작은파일.hwp", b"y" * 1000)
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


# ---------------------------------------------------------------- 시험 수신 전환(redirect)

ME = "tester@example.net"


def rcfg(**kw):
    return cfg(redirect_to=ME, **kw)


def _all_rcpts(msgs):
    out = []
    for m in msgs:
        out += send.envelope(rcfg(), m)
        out += [a for _, a in email.utils.getaddresses(m.get_all("To", []) + m.get_all("Cc", []) + m.get_all("Bcc", []))]
    return set(out)


def test_redirect_never_reaches_original_recipient(env):
    store, _ = env
    v = pending(store)
    t = FakeTransport()
    # 파이프라인(자동), 사람 승인 후 send, --test-to 모든 경로
    run_policy(store, rcfg(), {NID: v}, t)
    review.approve(store, NID, reviewer="kim", cfg=rcfg(), findings={NID: v})
    send.deliver(store, NID, rcfg(), t, actor="send:kim", finding=v, now=NOW)
    send.send_test(store, NID, rcfg(), t, "someone@else.org")
    assert len(t.sent) == 3 and _all_rcpts(t.sent) == {ME}
    for m in t.sent:
        assert m["Subject"].startswith("[시험] ") and not m["Subject"].startswith("[시험] [시험]")
        assert m["Bcc"] is None
    assert t.sent[0]["X-Original-To"] == "buyer@agency.example.kr"
    assert "원래 수신자: buyer@agency.example.kr" in t.sent[0].get_body().get_content().splitlines()[0]
    assert t.sent[2]["X-Original-To"] == "someone@else.org"


def test_redirect_does_not_change_state_and_does_not_block_real_send(env):
    store, _ = env
    v = pending(store)
    t = FakeTransport()
    r, _ = run_policy(store, rcfg(), {NID: v}, t)
    assert [x["nid"] for x in r["redirected"]] == [NID] and r["sent"] == []
    assert store.get(NID)["status"] == "검토대기"
    assert not any(h["to_status"] in ("승인", "송부") for h in store.history(NID))
    assert [s["mode"] for s in store.sends(NID) if s["status"] == "sent"] == ["redirect"]
    assert not store.was_sent(NID)
    # 같은 내용은 파이프라인이 다시 보내지 않는다
    run_policy(store, rcfg(), {NID: v}, t)
    assert len(t.sent) == 1
    # 전환을 끄면 실제 발송이 가능하다
    t2 = FakeTransport()
    run_policy(store, cfg(), {NID: v}, t2)
    assert len(t2.sent) == 1 and t2.sent[0]["To"] == "buyer@agency.example.kr" and store.get(NID)["status"] == "송부"


def test_redirect_allows_missing_recipient_sender_and_llm(env):
    store, tmp = env
    (tmp / "notices.jsonl").write_text("")
    (tmp / "detail" / f"{NID}.json").unlink()
    v = pending(store, finding(llm=None))
    c = rcfg()
    c.sender = config.Sender()  # 발신 명의 없음
    t = FakeTransport()
    r, _ = run_policy(store, c, {NID: v}, t)
    assert len(t.sent) == 1 and t.sent[0]["To"] == ME and t.sent[0]["X-Original-To"] == "(없음)"
    assert "(발신 명의)" in t.sent[0].get_body().get_content()


def test_redirect_sends_ats_copy_but_reports_real_holds(env):
    store, _ = env
    v = pending(store, _with_hit(compat=True))
    t = FakeTransport()
    r, _ = run_policy(store, rcfg(), {NID: v}, t)
    assert len(t.sent) == 1 and t.sent[0]["To"] == ME  # 검토용 시험 사본은 보낸다
    assert "compat" in " ".join(r["redirected"][0]["real_holds"])  # 실제 발송이었다면 막혔을 사유
    t2 = FakeTransport()
    v2 = finding(grade="B")
    pending(store, v2, nid="R26BK00000002-000")
    r, _ = run_policy(store, rcfg(), {"R26BK00000002-000": v2}, t2)
    held = {x["nid"]: x for x in r["held"]}
    assert t2.sent == [] and "시험 발송은" in " ".join(held["R26BK00000002-000"]["reasons"])
    t3 = FakeTransport()
    r, calls = run_policy(store, rcfg(enabled=False), {NID: v}, t3)
    assert calls == [] and t3.sent == []
    with pytest.raises(send.SendDisabled):
        send.deliver(store, NID, rcfg(enabled=False), t, actor="send:kim")


def test_redirect_envelope_mismatch_is_refused(env):
    store, _ = env
    pending(store)
    msg, _, _ = send.build_message(NID, cfg(), "buyer@agency.example.kr")  # 전환 없이 만든 메시지
    t = FakeTransport()
    with pytest.raises(send.SendError):
        send._guarded_send(rcfg(), t, msg)
    assert t.sent == []


def test_invalid_redirect_blocks_everything(env):
    store, _ = env
    v = pending(store)
    t = FakeTransport()
    r = send.auto_policy(store, cfg(redirect_to="not-an-address"), {NID: v}, transport_factory=lambda c: t, now=NOW)
    assert t.sent == [] and r["failed"] and store.get(NID)["status"] == "검토대기"


def test_smtp_transport_uses_redirect_envelope(env, monkeypatch):
    """실제 SmtpTransport 코드 경로: 봉투 수신자는 전환 주소 하나(소켓 대신 가짜 SMTP 클래스)."""
    store, _ = env
    pending(store)
    seen = {}

    class FakeSMTP:
        def __init__(self, host, port, local_hostname=None, timeout=None):
            seen["host"] = (host, port, local_hostname)

        def starttls(self, context=None):
            seen["tls"] = True

        def login(self, u, p):
            seen["login"] = (u, p)

        def send_message(self, msg, to_addrs=None):
            seen["rcpt"] = to_addrs
            return {}

        def quit(self):
            pass

    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    c = rcfg(channel="smtp", smtp_user="u", bcc="copy@example.org")
    tr = send.SmtpTransport(c, password="pw")
    msg, _, _ = send.build_message(NID, c, "buyer@agency.example.kr")
    tr.send(msg)
    assert seen["rcpt"] == [ME] and seen["tls"] and seen["login"] == ("u", "pw")
    assert seen["host"][2] == "example.org"  # EHLO 이름 = 보내는 주소 도메인


# ---------------------------------------------------------------- .env


def test_parse_dotenv():
    text = '# c\nexport A=1\nB="two words"\nC=\'x # y\'\nD=plain # comment\nE=\nbad line\nF = sp \n'
    assert config.parse_dotenv(text) == {"A": "1", "B": "two words", "C": "x # y", "D": "plain", "E": "", "F": "sp"}


def test_load_dotenv_does_not_override_existing(tmp_path):
    p = tmp_path / ".env"
    p.write_text("G2B_SMTP_HOST=from-file\nG2B_SMTP_USER=u\nG2B_SMTP_FROM=\n")
    env = {"G2B_SMTP_HOST": "from-shell"}
    loaded = config.load_dotenv(p, environ=env)
    assert env == {"G2B_SMTP_HOST": "from-shell", "G2B_SMTP_USER": "u"} and loaded == ["G2B_SMTP_USER"]


def test_env_overrides_config_toml(tmp_path):
    p = tmp_path / "config.toml"
    p.write_text('[sender]\nname = "toml"\n[send]\nsmtp_host = "toml-host"\nsmtp_port = 25\nredirect_to = "x@toml.org"\n')
    c = config.load(p, env={})
    assert c.send.smtp_host == "toml-host" and c.send.redirect_to == ""  # 전환 주소는 config.toml 에서 받지 않음
    c = config.load(p, env={"G2B_SMTP_HOST": "env-host", "G2B_SMTP_PORT": "2525", "G2B_SENDER_NAME": "env",
                            "G2B_SEND_REDIRECT_TO": ME, "G2B_SMTP_STARTTLS": "false"})
    assert (c.send.smtp_host, c.send.smtp_port, c.sender.name, c.send.redirect_to, c.send.starttls) == \
        ("env-host", 2525, "env", ME, False)
    assert c.send.enabled is False  # 켜는 것은 config.toml 에서만
    assert config.load(p, env={"G2B_SEND_ENABLED": "true"}).send.enabled is False


def test_env_example_lists_every_mapped_key():
    root = config.ROOT
    keys = set(config.parse_dotenv((root / ".env.example").read_text()))
    assert set(config.ENV_MAP) | set(config.OTHER_ENV) <= keys
    assert all(v == "" for v in config.parse_dotenv((root / ".env.example").read_text()).values())


# ---------------------------------------------------------------- Resend(HTTP 가짜 / 로컬 소켓)

import base64  # noqa: E402
import io  # noqa: E402
import threading  # noqa: E402
import urllib.error  # noqa: E402
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer  # noqa: E402


class FakeOpener:
    def __init__(self, resp=None, error=None):
        self.reqs, self.resp, self.error = [], resp or {"id": "49a3999c-0000-0000-0000-000000000001"}, error

    def __call__(self, req, timeout=None):
        self.reqs.append(req)
        if self.error:
            raise self.error
        return io.BytesIO(json.dumps(self.resp).encode())


def body_of(req):
    return json.loads(req.data.decode())


def resend_tr(c, opener):
    return send.ResendTransport(c, api_key="re_test_only", opener=opener)


def test_resend_request_format_and_provider_id(env):
    store, tmp = env
    v = pending(store)
    review.approve(store, NID, reviewer="kim", cfg=cfg(), findings={NID: v})
    add_att(tmp, NID, "시방서(공기조화기).hwp", b"HWP-BYTES")  # 첨부는 초안 해시(공문 본문)에 들어가지 않는다
    op = FakeOpener()
    r = send.deliver(store, NID, cfg(), resend_tr(cfg(), op), actor="send:kim", finding=v, now=NOW)
    assert r["result"] == "sent" and store.get(NID)["status"] == "송부"
    req = op.reqs[0]
    assert req.full_url == "https://api.resend.com/emails" and req.get_method() == "POST"
    h = {k.lower(): v for k, v in req.header_items()}
    assert h["authorization"] == "Bearer re_test_only" and h["content-type"] == "application/json"
    assert h["user-agent"].startswith("g2b-") and h["idempotency-key"] == f"g2b-letter/{NID}"
    b = body_of(req)
    assert b["to"] == ["buyer@agency.example.kr"] and b["bcc"] == ["copy@example.org"]
    assert b["from"].endswith("<sender@example.org>") and "입찰공고 직접생산 관련 확인 및 시정 요청" in b["subject"]
    assert "제목" in b["text"] and "X-G2B-Idempotency-Key" not in json.dumps(b)
    names = {a["filename"]: a for a in b["attachments"]}
    assert "letter_agency.docx" in names
    assert base64.b64decode(names["시방서(공기조화기).hwp"]["content"]) == b"HWP-BYTES"
    assert names["시방서(공기조화기).hwp"]["content_type"] == "application/x-hwp"
    row = [s for s in store.sends(NID) if s["mode"] == "smtp"][0]  # mode 'smtp' = 실제 수신자 발송 기록
    assert row["status"] == "sent" and row["provider_id"] == "49a3999c-0000-0000-0000-000000000001"


def test_resend_redirect_request_has_no_original_recipient_field(env):
    store, _ = env
    v = pending(store)
    op = FakeOpener()
    c = rcfg()
    send.deliver(store, NID, c, resend_tr(c, op), actor="send:kim", finding=v, now=NOW)
    b = body_of(op.reqs[0])
    assert b["to"] == [ME] and "bcc" not in b and "cc" not in b and "reply_to" not in b
    # 원래 수신자는 받는 쪽 필드 어디에도 없다(본문 맨 위·X-Original-To 안내에만 적힌다 — S-2 요구)
    for field in ("to", "cc", "bcc", "reply_to", "from"):
        assert "buyer@agency.example.kr" not in json.dumps(b.get(field, ""))
    assert b["headers"]["X-Original-To"] == "buyer@agency.example.kr" and b["subject"].startswith("[시험] ")
    h = {k.lower(): v for k, v in op.reqs[0].header_items()}
    assert h["idempotency-key"].startswith(f"g2b-redirect/{NID}/")
    assert store.get(NID)["status"] == "검토대기"


def test_resend_http_error_is_recorded_and_state_kept(env):
    store, _ = env
    v = pending(store)
    review.approve(store, NID, reviewer="kim", cfg=cfg(), findings={NID: v})
    err = urllib.error.HTTPError("https://api.resend.com/emails", 403, "Forbidden", {},
                                 io.BytesIO(b'{"statusCode":403,"name":"validation_error","message":"You can only send testing emails to your own email address"}'))
    r = send.deliver(store, NID, cfg(), resend_tr(cfg(), FakeOpener(error=err)), actor="send:kim", finding=v, now=NOW)
    assert r["result"] == "failed" and "403 validation_error" in r["detail"]
    assert store.get(NID)["status"] == "승인" and not store.was_sent(NID)


def test_resend_testing_sender_only_for_redirect(env):
    store, _ = env
    v = pending(store)
    c = cfg(mail_from="onboarding@resend.dev")
    review.approve(store, NID, reviewer="kim", cfg=c, findings={NID: v})
    op = FakeOpener()
    assert send.deliver(store, NID, c, resend_tr(c, op), actor="send:kim", finding=v, now=NOW)["result"] == "refused"
    assert op.reqs == []
    c2 = rcfg(mail_from="onboarding@resend.dev")
    assert send.deliver(store, NID, c2, resend_tr(c2, op), actor="send:kim", finding=v, now=NOW)["result"] == "redirected"
    assert body_of(op.reqs[0])["to"] == [ME]


def test_resend_requires_key_https_and_enabled(monkeypatch):
    monkeypatch.delenv("RESEND_API_KEY", raising=False)
    with pytest.raises(send.SendError):
        send.ResendTransport(cfg())
    with pytest.raises(send.SendError):
        send.ResendTransport(cfg(), api_key="k", base_url="http://api.example.com")
    with pytest.raises(send.SendDisabled):
        send.ResendTransport(cfg(enabled=False), api_key="k")
    assert send.ResendTransport(cfg(), api_key="k", base_url="http://127.0.0.1:9").url == "http://127.0.0.1:9/emails"
    assert isinstance(send.make_transport(cfg(channel="smtp")), send.SmtpTransport)
    monkeypatch.setenv("RESEND_API_KEY", "k")
    assert isinstance(send.make_transport(cfg()), send.ResendTransport)


def test_resend_attachment_cap(env, monkeypatch):
    store, tmp = env
    pending(store)
    att = tmp / "letters" / NID / "attachments"
    att.mkdir(parents=True, exist_ok=True)
    add_att(tmp, NID, "큰파일.pdf", b"x" * 300_000)
    monkeypatch.setattr(send, "RESEND_MAX_ATTACH_MB", 0.2)  # Resend 한도가 설정값보다 작으면 그쪽을 따른다
    msg, _, omitted = send.build_message(NID, cfg(max_attach_mb=50), "a@x.kr")
    assert omitted == ["큰파일.pdf"] and "용량 제한" in msg.get_body().get_content()


def test_resend_over_real_local_socket(env):
    """로컬 127.0.0.1 가짜 HTTP 서버로 실제 소켓 경로(urllib)를 지난다. resend.com 에는 접속하지 않는다."""
    store, _ = env
    v = pending(store)
    got = {}

    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            got["path"], got["headers"] = self.path, dict(self.headers)
            got["body"] = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            out = b'{"id":"local-0001"}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        c = rcfg()
        tr = send.ResendTransport(c, api_key="re_test_only", base_url=f"http://127.0.0.1:{srv.server_port}")
        r = send.deliver(store, NID, c, tr, actor="send:kim", finding=v, now=NOW)
    finally:
        srv.shutdown()
    assert r["result"] == "redirected" and got["path"] == "/emails"
    assert got["headers"]["Authorization"] == "Bearer re_test_only" and got["body"]["to"] == [ME]
    assert [s["provider_id"] for s in store.sends(NID) if s["mode"] == "redirect"] == ["local-0001"]


# ---------------------------------------------------------------- 수신 주소 추출(recipients)

from g2b import recipients  # noqa: E402

GOV = {"public": True, "regime": "지방", "kind": "교육청·공립학교", "reason": ""}
PUB = {"public": True, "regime": "국가", "kind": "공공기관", "reason": ""}


def test_extract_prefers_contract_contact_and_skips_noise(monkeypatch):
    monkeypatch.setattr(recipients, "_learned", lambda: ({"○○고등학교": {"korea.kr", "school.go.kr"}}, {}))
    text = ("전자세금계산서 전용 전자우편주소 yn1737@hometax.go.kr 입니다. "
            "관련단체 한국건설기술연구원 E-mail : kcsc@kict.re.kr 홈페이지 webmaster@school.go.kr "
            "규격 문의 담당자 박○○ E-mail : spec@school.go.kr "
            "입찰 관련 문의: ○○고등학교 계약담당자 김○○ (이메일 buyer@korea.kr) 개인 문의 kim@naver.com")
    c = recipients.extract([("공고문.hwp", text)], agency="○○고등학교", inst=GOV)
    emails = [x["email"] for x in c]
    assert "yn1737@hometax.go.kr" not in emails and "kcsc@kict.re.kr" not in emails and "webmaster@school.go.kr" not in emails
    top = c[0]
    assert top["email"] == "buyer@korea.kr" and top["role"] == "contract" and top["domain_ok"]
    naver = next(x for x in c if x["email"] == "kim@naver.com")
    assert naver["personal"] and not naver["domain_ok"]


def test_regulation_documents_are_skipped():
    c = recipients.extract([("KCS 기준.hwp", "문의 담당 a@korea.kr")], agency="x", inst=GOV,
                           doc_types={"KCS 기준.hwp": "regulation"})
    assert c == []


def test_domain_match_rules(monkeypatch):
    monkeypatch.setattr(recipients, "_learned", lambda: ({"한국기계연구원": {"kimm.re.kr"}, "○○시": {"korea.kr"}}, {}))
    assert recipients.domain_match("x@kimm.re.kr", agency="한국기계연구원", inst=PUB)[0]
    assert not recipients.domain_match("x@kict.re.kr", agency="한국기계연구원", inst=PUB)[0]
    # 공용 메일(korea.kr)은 이 기관이 쓰는 도메인이어도 문맥에 기관 이름이 있어야 한다
    assert recipients.domain_match("x@korea.kr", agency="○○시", inst={**GOV, "kind": "지방자치단체"}, context="○○시 계약 담당")[0]
    assert not recipients.domain_match("x@korea.kr", agency="○○시", inst={**GOV, "kind": "지방자치단체"}, context="민원 문의")[0]
    assert not recipients.domain_match("x@korea.kr", agency="한국기계연구원", inst=PUB, context="한국기계연구원")[0]
    assert not recipients.domain_match("x@busan.go.kr", agency="○○시", inst={**GOV, "kind": "지방자치단체"})[0]  # 다른 기관의 go.kr
    assert not recipients.domain_match("x@gmail.com", agency="○○시", inst=GOV)[0]
    assert recipients.domain_match("x@ekr.or.kr", agency="한국농어촌공사", inst=PUB,
                                   extra={"한국농어촌공사": ["ekr.or.kr"]})[0]


class _Cfg:
    class send:  # noqa: N801
        recipients = {"○○시": "manual@city.go.kr"}
        agency_domains = {}


def test_resolve_order_and_auto_ok(monkeypatch):
    monkeypatch.setattr(recipients, "_learned", lambda: ({"○○시": {"korea.kr"}}, {}))
    f = {"meta": {"dminsttNm": "○○시"}, "institution": {**GOV, "kind": "지방자치단체"}}
    std = {"dmItemList2": [{"eml": "a@city.go.kr"}]}
    r = recipients.resolve("X-000", f, _Cfg, contact={"email": "a@city.go.kr"}, notice={}, texts=[], detail=std)
    assert r["source_kind"] == "g2b_contact" and r["auto_ok"]
    r = recipients.resolve("X-000", f, _Cfg, contact={"email": "a@city.go.kr"}, notice={}, texts=[], detail={})
    assert r["source_kind"] == "g2b_contact" and not r["auto_ok"]  # 표준 담당자 항목에서 확인 안 됨
    r = recipients.resolve("X-000", f, _Cfg, contact={"email": "me@gmail.com"}, notice={}, texts=[],
                           detail={"dmItemList2": [{"eml": "me@gmail.com"}]})
    assert r["source_kind"] == "g2b_contact" and not r["auto_ok"] and r["personal"]
    r = recipients.resolve("X-000", f, _Cfg, contact={}, notice={}, texts=[("공고.hwp", "○○시 계약담당자 이메일 c@korea.kr")], detail={})
    assert r["source_kind"] == "document" and r["email"] == "c@korea.kr" and r["auto_ok"] and "공고 문서" in r["source"]
    r = recipients.resolve("X-000", f, _Cfg, contact={}, notice={}, texts=[("공고.hwp", "c@korea.kr")], detail={})  # 담당자 문맥 없음
    assert r["source_kind"] == "config" and not r["auto_ok"]  # 문맥 없는 주소는 고르지 않고 config 로
    r = recipients.resolve("X-000", f, _Cfg, contact={}, notice={}, texts=[], detail={})
    assert r["source_kind"] == "config" and r["email"] == "manual@city.go.kr" and not r["auto_ok"]


def test_unverified_document_address_holds_auto(env):
    store, tmp = env
    (tmp / "notices.jsonl").write_text("")
    (tmp / "detail" / f"{NID}.json").unlink()
    v = pending(store)
    att = tmp / "letters" / NID
    t = FakeTransport()
    import g2b.recipients as R

    orig = R.notice_texts
    R.notice_texts = lambda nid: [("공고.hwp", "입찰 관련 문의: 계약담당자 (이메일 c@unknown-agency.or.kr)")]
    try:
        r, _ = run_policy(store, cfg(), {NID: v}, t)
    finally:
        R.notice_texts = orig
    assert t.sent == [] and "수신 주소 자동 발송 불가" in " ".join(r["held"][0]["reasons"]) and att.exists()


# ---------------------------------------------------------------- 등급 S, 요약 메일, 사전규격 발송 제외


def test_grade_s_auto_send_only_when_allowed_and_llm_agrees(env):
    store, _ = env
    v = finding(grade="S")
    pending(store, v)
    t = FakeTransport()
    r, _ = run_policy(store, cfg(), {NID: v}, t)  # 기본 auto_grades=A,T
    assert t.sent == [] and "등급 S 은 자동 발송 대상 아님" in " ".join(r["held"][0]["reasons"])
    # 실제 탐지기는 S 를 최대 medium 으로 낸다 → auto_grades 에 넣어도 신뢰도 조건에서 보류된다
    vr = finding(grade="S", confidence="medium")
    r, _ = run_policy(store, cfg(auto_grades=["A", "T", "S"]), {NID: vr}, t)
    assert t.sent == [] and "탐지 신뢰도 medium" in " ".join(r["held"][0]["reasons"])
    # 아래는 가정(S 가 high 가 될 경우) — 게이트가 LLM 동의를 요구하는지만 본다
    v2 = finding(grade="S", llm={"ok": True, "verdict": "판단 보류", "confidence": "high", "legit_reasons": [], "evidence_hash": "H1"})
    r, _ = run_policy(store, cfg(auto_grades=["A", "T", "S"]), {NID: v2}, t)
    assert t.sent == [] and "LLM 동의 안 함" in " ".join(r["held"][0]["reasons"])
    run_policy(store, cfg(auto_grades=["A", "T", "S"]), {NID: v}, t)
    assert len(t.sent) == 1 and store.get(NID)["status"] == "송부"


def test_digest_goes_only_to_env_digest_address(env):
    store, _ = env
    t = FakeTransport()
    c = rcfg(digest_to="digest@example.net")
    r = send.send_digest(store, c, t, "[나라장터 점검] 2026-12-01 후보 1건 · 검토대기 1건", "본문", "2026-12-01")
    assert r["result"] == "sent" and t.sent[0]["To"] == "digest@example.net"
    assert send.send_digest(store, c, t, "[나라장터 점검] 2026-12-01 후보 1건 · 검토대기 1건", "본문", "2026-12-01")["result"] == "already"
    assert send.send_digest(store, rcfg(), t, "s", "b", "2026-12-02")["result"] == "sent" and t.sent[-1]["To"] == ME  # 기본은 전환 주소
    assert send.send_digest(store, cfg(), t, "s", "b", "2026-12-03")["result"] == "off"  # 전환 주소 없으면 보내지 않음
    assert send.send_digest(store, rcfg(enabled=False), t, "s", "b", "2026-12-04")["result"] == "off"
    bad = send.build_digest(c, "s", "b", "x")
    del bad["To"]
    bad["To"] = "someone@agency.go.kr"
    with pytest.raises(send.SendError):
        send._guarded_send(c, t, bad)


def test_prespec_case_is_never_emailed(env):
    store, _ = env
    v = pending(store)
    store.set(NID, kind="사전규격 의견")
    review.approve(store, NID, reviewer="kim", cfg=cfg(), findings={NID: v})
    t = FakeTransport()
    assert send.deliver(store, NID, cfg(), t, actor="send:kim", finding=v, now=NOW)["result"] == "manual"
    assert send.deliver(store, NID, rcfg(), t, actor="send:kim", finding=v, now=NOW)["result"] == "manual"
    assert t.sent == [] and store.get(NID)["status"] == "승인"
