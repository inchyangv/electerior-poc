"""codex 감사(docs/기록/감사_codex_2026-11-30.md) 항목별 회귀 시험. 실제 네트워크·메일 없음(SMTP·HTTP 가짜)."""
import json
import os
import smtplib
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from g2b import cases as C
from g2b import config, letter, review, send

NOW = datetime(2026, 12, 1, 9, 0)
FAR = (NOW + timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S")
NID = "R26BK00000001-000"
ME = "tester@example.net"


def finding(**kw):
    v = {
        "grade": "A",
        "meta": {"bidNtceNm": "공기조화기 구매", "dminsttNm": "한국○○진흥원", "ntceInsttNm": "조달청", "bidNtceDt": "20261120"},
        "direct_prod": ["[공고서.hwpx] 직접생산확인증명서를 소지한 자"], "mfg_only": True, "competition_items": [],
        "hits": [{"brand": "LG", "matched": "LG", "models": ["E-8007"], "equiv": False, "compat": False, "mandate": False,
                  "snippet": "LG전자 규격 LG(68)- E-8007에 준하여 제작한다.", "source": "시방서.hwp"}],
        "parse_errors": [], "institution": {"public": True, "regime": "국가", "kind": "공공기관", "reason": "", "basis": "list"},
        "llm": {"ok": True, "verdict": "위반 가능성 높음", "confidence": "high", "legit_reasons": [], "agree": True, "n_votes": 2,
                "위반 가능성": "높음", "정당 사유 가능성": "낮음", "evidence_hash": "H1"},
        "evidence_hash": "H1",
        "confidence": "high", "confidence_score": 0.9, "reasons": ["직접생산 요구 + 규격서 모델 지정"], "counter_signals": [],
    }
    v.update(kw)
    return v


def cfg(enabled=True, **kw):
    sc = dict(enabled=enabled, smtp_host="smtp.example.org", mail_from="sender@example.org", channel="smtp", bcc="", recipients={})
    sc.update(kw)
    return config.Config(sender=config.Sender(name="○○협동조합 이사장", person="홍길동", phone="02-000-0000"),
                         send=config.SendCfg(**sc))


class FakeTransport:
    def __init__(self, exc=None, after_accept=False):
        self.sent, self.exc, self.after_accept = [], exc, after_accept

    def send(self, msg):
        if self.exc and not self.after_accept:
            raise self.exc
        self.sent.append(msg)
        if self.exc and self.after_accept:  # 서버가 받은 뒤 응답을 잃음
            e, self.exc = self.exc, None
            raise e


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("시험에서 실제 SMTP 연결 시도")

    monkeypatch.setattr(smtplib, "SMTP", boom)
    monkeypatch.setattr(smtplib, "SMTP_SSL", boom)
    for k in list(os.environ):
        if k.startswith("G2B_") or k in ("ANTHROPIC_API_KEY", "RESEND_API_KEY"):
            monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(config, "ENV_ERROR", "", raising=False)


@pytest.fixture
def env(tmp_path, monkeypatch):
    for mod, name, sub in ((letter, "OUT", "letters"), (letter, "RAW", "raw"), (letter, "DETAIL", "detail"),
                           (C, "DETAIL", "detail"), (send, "OUTBOX", "outbox")):
        monkeypatch.setattr(mod, name, tmp_path / sub)
    notices = tmp_path / "notices.jsonl"
    notices.write_text(json.dumps({"bidNtceNo": "R26BK00000001", "bidNtceOrd": "000", "dminsttNm": "한국○○진흥원",
                                   "contact": {"inst": "한국○○진흥원", "email": "buyer@agency.example.kr"}}, ensure_ascii=False) + "\n")
    monkeypatch.setattr(letter, "NOTICES", notices)
    from g2b import recipients

    monkeypatch.setattr(recipients, "NOTICES", notices)
    recipients.reset_cache()
    (tmp_path / "detail").mkdir()
    (tmp_path / "detail" / f"{NID}.json").write_text(json.dumps(
        {"dmItemMap": {"slprRcptDdlnDt": FAR}, "dmItemList2": [{"dmstUntyGrpNm": "한국○○진흥원", "eml": "buyer@agency.example.kr"}]}))
    monkeypatch.setattr(config, "DEFAULT_PATH", tmp_path / "config.toml")
    monkeypatch.setattr(send, "latest_version", lambda c, **k: {"ok": True, "latest": c.get("base_order") or "000", "kind": "등록공고"})
    store = C.Store(tmp_path / "cases.db")
    yield store, tmp_path
    store.close()
    recipients.reset_cache()


def pending(store, v=None, nid=NID):
    v = v or finding()
    store.create(nid, v, actor="test")
    store.set(nid, deadline=FAR)
    letter.write_letters(nid, v, ("agency",), config.Config())
    store.transition(nid, "검토대기", actor="test")
    return v


def policy(store, c, findings, t):
    return send.auto_policy(store, c, findings, transport_factory=lambda x: t, now=NOW)


# ---------------------------------------------------------------- 01 .env 읽기 실패 → 발송 전체 거부


def test_01_unreadable_env_fails_closed(tmp_path, monkeypatch, env):
    store, _ = env
    p = tmp_path / ".env"
    p.write_text(f"G2B_SEND_REDIRECT_TO={ME}\n")
    real = Path.read_text

    def deny(self, *a, **k):
        if self == p:
            raise PermissionError("권한 없음")
        return real(self, *a, **k)

    monkeypatch.setattr(Path, "read_text", deny)
    environ = {}
    config.load_dotenv(p, environ=environ)
    assert config.ENV_ERROR  # 읽기 실패를 기록
    c = config.load(tmp_path / "none.toml", env=environ)
    assert c.send.env_error
    c.send.enabled, c.send.smtp_host, c.send.mail_from = True, "h", "a@b.org"
    c.sender = config.Sender(name="n", person="p", phone="1")
    v = pending(store)
    review.approve(store, NID, reviewer="kim", cfg=c, findings={NID: v})
    t = FakeTransport()
    r = send.deliver(store, NID, c, t, actor="send:kim", finding=v, now=NOW)
    assert r["result"] == "refused" and t.sent == [] and ".env" in r["detail"]
    with pytest.raises(send.SendError):
        send.make_transport(c)


# ---------------------------------------------------------------- 02 동시 발송 예약


def test_02_reservation_is_atomic_across_connections(env):
    store, tmp = env
    other = C.Store(tmp / "cases.db")
    a = store.reserve_send(NID, mode="smtp", day="2026-12-01", limit=5, recipient="x@y.kr")
    with pytest.raises(C.SendReserved):
        other.reserve_send(NID, mode="smtp", day="2026-12-01", limit=5, recipient="x@y.kr")
    assert a
    # 일일 한도: 다른 사건이라도 한도 1 이면 두 번째 예약 거부
    with pytest.raises(C.SendReserved):
        other.reserve_send("R26BK00000099-000", mode="smtp", day=C._now()[:10], limit=1, recipient="z@y.kr")
    other.close()


def test_02_stale_check_cannot_double_send(env, monkeypatch):
    store, _ = env
    v = pending(store)
    review.approve(store, NID, reviewer="kim", cfg=cfg(), findings={NID: v})
    t = FakeTransport()
    assert send.deliver(store, NID, cfg(), t, actor="send:kim", finding=v, now=NOW)["result"] == "sent"
    store.set(NID, status="승인")  # 다른 실행이 아직 승인 상태로 본 상황
    monkeypatch.setattr(C.Store, "was_sent", lambda self, nid: False)  # 오래된 확인 결과
    r = send.deliver(store, NID, cfg(), t, actor="send:kim", finding=v, now=NOW)
    assert r["result"] in ("already", "refused") and len(t.sent) == 1


# ---------------------------------------------------------------- 03 결과 불명·부분 성공


def test_03_unknown_outcome_is_not_retried(env):
    store, _ = env
    v = pending(store)
    review.approve(store, NID, reviewer="kim", cfg=cfg(), findings={NID: v})
    t = FakeTransport(exc=TimeoutError("응답 없음"), after_accept=True)
    r = send.deliver(store, NID, cfg(), t, actor="send:kim", finding=v, now=NOW)
    assert r["result"] == "unknown" and len(t.sent) == 1
    assert store.was_sent(NID)  # 다시 보내지 않는다
    r2 = send.deliver(store, NID, cfg(), t, actor="send:kim", finding=v, now=NOW)
    assert r2["result"] == "already" and len(t.sent) == 1
    assert [s["status"] for s in store.sends(NID) if s["mode"] == "smtp"] == ["unknown"]


def test_03_definite_rejection_can_retry(env):
    store, _ = env
    v = pending(store)
    review.approve(store, NID, reviewer="kim", cfg=cfg(), findings={NID: v})
    t = FakeTransport(exc=send.SendRejected("수신 거부"))
    assert send.deliver(store, NID, cfg(), t, actor="send:kim", finding=v, now=NOW)["result"] == "failed"
    assert not store.was_sent(NID)
    t2 = FakeTransport()
    assert send.deliver(store, NID, cfg(), t2, actor="send:kim", finding=v, now=NOW)["result"] == "sent"


def test_03_smtp_bcc_refused_is_partial_success(env, monkeypatch):
    store, _ = env
    pending(store)

    class S:
        def __init__(self, *a, **k):
            pass

        def starttls(self, context=None):
            pass

        def send_message(self, msg, to_addrs=None):
            return {"copy@example.org": (550, b"no")}  # To 는 수락, Bcc 만 거부

        def quit(self):
            pass

    monkeypatch.setattr(smtplib, "SMTP", S)
    c = cfg(bcc="copy@example.org")
    tr = send.SmtpTransport(c, password="")
    msg, _, _ = send.build_message(NID, c, "buyer@agency.example.kr")
    r = tr.send(msg)  # 예외 없이 부분 성공 정보
    assert isinstance(r, dict) and r["refused"] == ["copy@example.org"]


def test_03_smtp_error_after_data_is_unknown(env, monkeypatch):
    store, _ = env
    pending(store)

    class S:
        def __init__(self, *a, **k):
            pass

        def starttls(self, context=None):
            pass

        def send_message(self, msg, to_addrs=None):
            raise smtplib.SMTPServerDisconnected("연결 끊김")

        def quit(self):
            pass

    monkeypatch.setattr(smtplib, "SMTP", S)
    tr = send.SmtpTransport(cfg(), password="")
    msg, _, _ = send.build_message(NID, cfg(), "buyer@agency.example.kr")
    with pytest.raises(send.SendUnknown):
        tr.send(msg)


# ---------------------------------------------------------------- 04 동시 상태 변경


def test_04_conditional_transition_does_not_override_rejection(env, monkeypatch):
    store, tmp = env
    pending(store)
    stale = store.get(NID)
    other = C.Store(tmp / "cases.db")
    other.reject(NID, reviewer="kim", reason="오탐")
    other.close()
    real_get = C.Store.get
    calls = {"n": 0}

    def get_once_stale(self, nid):
        calls["n"] += 1
        return stale if calls["n"] == 1 else real_get(self, nid)

    monkeypatch.setattr(C.Store, "get", get_once_stale)
    with pytest.raises(C.TransitionError):
        store.auto_approve(NID, reason="정책")
    monkeypatch.setattr(C.Store, "get", real_get)
    assert store.get(NID)["status"] == "기각"
    assert not any(h["to_status"] == "승인" for h in store.history(NID))


# ---------------------------------------------------------------- 05 사람 보류


def test_05_human_hold_blocks_auto_approval(env):
    store, _ = env
    v = pending(store)
    store.hold(NID, reviewer="kim", reason="보내지 말고 담당자 확인")
    t = FakeTransport()
    r = policy(store, cfg(), {NID: v}, t)
    assert t.sent == [] and store.get(NID)["status"] == "검토대기"
    assert any("보류" in x for x in r["held"][0]["reasons"])
    store.unhold(NID, reviewer="kim")
    policy(store, cfg(), {NID: v}, t)
    assert len(t.sent) == 1


# ---------------------------------------------------------------- 06 최신 차수 확인


def test_06_newer_order_or_cancel_blocks_send(env, monkeypatch):
    store, _ = env
    v = pending(store)
    monkeypatch.setattr(send, "latest_version", lambda c, **k: {"ok": True, "latest": "001", "kind": "변경공고"})
    t = FakeTransport()
    r = policy(store, cfg(), {NID: v}, t)
    assert t.sent == [] and store.get(NID)["status"] == "검토대기"
    assert any("최신 차수 001" in x for x in r["held"][0]["reasons"])
    monkeypatch.setattr(send, "latest_version", lambda c, **k: {"ok": False, "error": "조회 실패"})
    r = policy(store, cfg(), {NID: v}, t)
    assert t.sent == [] and any("최신 차수 확인 실패" in x for x in r["held"][0]["reasons"])  # 확인 못 하면 보내지 않음
    review.approve(store, NID, reviewer="kim", cfg=cfg(), findings={NID: v})
    monkeypatch.setattr(send, "latest_version", lambda c, **k: {"ok": True, "latest": "001", "kind": "취소공고"})
    r = send.deliver(store, NID, cfg(), t, actor="send:kim", finding=v, now=NOW)
    assert r["result"] == "refused" and "취소" in r["detail"] and t.sent == []


def test_06_local_newer_order_is_seen_without_network(env, monkeypatch):
    store, tmp = env
    with open(tmp / "notices.jsonl", "a") as fh:
        fh.write(json.dumps({"bidNtceNo": "R26BK00000001", "bidNtceOrd": "001", "noticeKind": "변경공고"}) + "\n")
    monkeypatch.setattr(send, "latest_version", send.__dict__["_latest_version_impl"])
    r = send.latest_version({"nid": NID, "biz_no": "R26BK00000001", "base_order": "000"}, remote=None, notices_path=tmp / "notices.jsonl")
    assert r["ok"] and r["latest"] == "001"


# ---------------------------------------------------------------- 07 LLM 동의는 근거 해시에 묶임


def test_07_llm_consent_requires_matching_evidence_hash(env):
    store, _ = env
    v = finding(evidence_hash="H2")  # 원문이 바뀜, llm 은 H1 기준
    pending(store, v)
    t = FakeTransport()
    r = policy(store, cfg(), {NID: v}, t)
    assert t.sent == [] and any("LLM" in x for x in r["held"][0]["reasons"])


def test_07_scan_does_not_carry_llm_when_text_changed():
    from g2b import cli

    prev = {"grade": "A", "hits": [{}], "llm": {"ok": True, "evidence_hash": "H1"}, "evidence_hash": "H1"}
    assert cli.carry_llm(prev, "A", 1, "H1") == prev["llm"]
    assert cli.carry_llm(prev, "A", 1, "H2") is None


# ---------------------------------------------------------------- 08·09·10 수신 주소


def test_08_other_agency_gov_domain_not_auto(monkeypatch):
    from g2b import recipients as R

    monkeypatch.setattr(R, "_learned", lambda: ({"서울특별시": {"seoul.go.kr"}}, {}))
    inst = {"public": True, "regime": "지방", "kind": "지방자치단체", "basis": "list"}
    c = R.extract([("공고.hwp", "계약담당자 이메일 seoul-buyer@busan.go.kr")], agency="서울특별시", inst=inst)
    assert c and not c[0]["domain_ok"]
    c = R.extract([("공고.hwp", "민원 문의: 타기관 담당자 other@korea.kr")], agency="서울특별시", inst=inst)
    assert not c or not c[0]["domain_ok"]
    c = R.extract([("공고.hwp", "서울특별시 계약담당자 이메일 buyer@seoul.go.kr")], agency="서울특별시", inst=inst)
    assert c[0]["domain_ok"]


def test_09_unverified_nonstandard_contact_email_not_auto(monkeypatch):
    from g2b import recipients as R

    class Cfg:
        class send:  # noqa: N801
            recipients, agency_domains = {}, {}

    f = {"meta": {"dminsttNm": "서울특별시"}, "institution": {"public": True, "kind": "지방자치단체", "basis": "list"}}
    r = R.resolve("X-000", f, Cfg, contact={"email": "vendor@unrelated.test", "inst": "서울특별시"}, notice={}, texts=[],
                  detail={"_raw": [{"x": 1}]})
    assert r["email"] == "vendor@unrelated.test" and not r["auto_ok"]
    r = R.resolve("X-000", f, Cfg, contact={"email": "buyer@seoul.go.kr"}, notice={}, texts=[],
                  detail={"dmItemList2": [{"eml": "buyer@seoul.go.kr"}]})
    assert r["auto_ok"]


def test_10_quote_in_local_part_is_not_truncated():
    from g2b import recipients as R

    c = R.extract([("공고.hwp", "계약담당자 이메일 o'connor@seoul.go.kr")], agency="서울특별시",
                  inst={"public": True, "kind": "지방자치단체"})
    assert all(x["email"] != "connor@seoul.go.kr" for x in c)
    assert send.valid_email("o'connor@seoul.go.kr") is R.valid_address("o'connor@seoul.go.kr")


# ---------------------------------------------------------------- 13 일부 첨부만 받음


def test_13_partial_attachments_hold(env):
    store, _ = env
    v = finding(attach_state="받음", attach_note="일부만 받음(1/3)")
    pending(store, v)
    t = FakeTransport()
    r = policy(store, cfg(), {NID: v}, t)
    assert t.sent == [] and any("일부만" in x for x in r["held"][0]["reasons"])


# ---------------------------------------------------------------- 15 초안 재생성 실패


def test_15_draft_regeneration_failure_blocks_send(env, monkeypatch):
    store, _ = env
    v = pending(store)
    monkeypatch.setattr(letter, "write_letters", lambda *a, **k: (_ for _ in ()).throw(OSError("디스크 오류")))
    t = FakeTransport()
    r = policy(store, cfg(), {NID: v}, t)
    assert t.sent == [] and store.get(NID)["status"] == "검토대기"
    assert any("초안" in x for x in (r["failed"] + r["held"])[0]["reasons"])


def test_15_letter_changed_after_approval_is_refused(env):
    store, tmp = env
    v = pending(store)
    review.approve(store, NID, reviewer="kim", cfg=cfg(), findings={NID: v})
    md = tmp / "letters" / NID / "letter_agency.md"
    md.write_text(md.read_text() + "\n(승인 후 몰래 바뀐 문장)")
    t = FakeTransport()
    r = send.deliver(store, NID, cfg(), t, actor="send:kim", finding=v, now=NOW)
    assert r["result"] == "refused" and "승인 후" in r["detail"] and t.sent == []


# ---------------------------------------------------------------- 16·19 수정 확인 판정 보수화


def test_16_empty_new_text_is_not_deletion():
    case = {"evidence": ["LS27A600"], "base_order": "000"}
    rows = [{"order": "000", "kind": "등록공고"}, {"order": "001", "kind": "변경공고"}]
    r = C.assess(case, rows, "", "모니터 LS27A600 1대", now=NOW)
    assert r["close"] is None and r["verdict"].startswith("확인불가")


def test_16_evidence_missing_in_base_is_not_deletion():
    case = {"evidence": ["LS27A600"], "base_order": "000"}
    rows = [{"order": "000", "kind": "등록공고"}, {"order": "001", "kind": "변경공고"}]
    r = C.assess(case, rows, "모니터 32형 " * 20, "기준 차수 텍스트에 모델이 없음 " * 10, now=NOW)
    assert r["close"] is None


def test_19_deletion_is_presumed_not_auto_closed():
    case = {"evidence": ["LS27A600"], "base_order": "000"}
    rows = [{"order": "000", "kind": "등록공고"}, {"order": "001", "kind": "변경공고"}]
    new = "모니터 LS27A700 제품에 한함. " * 5
    r = C.assess(case, rows, new, "모니터 LS27A600 1대. " * 5, now=NOW)
    assert r["close"] is None and "추정" in r["verdict"]  # 다른 모델로 바뀐 경우도 자동 종결하지 않음
    r = C.assess(case, rows, "모니터 LS27A600 또는 동등 이상 제품 허용. " * 5, "모니터 LS27A600 1대. " * 5,
                 now=NOW + timedelta(days=30), deadline="2026-12-02")
    assert r["close"] is None  # 문구가 남아도 정정이 있었으면 자동 '미수정 마감' 하지 않음
    r = C.assess(case, [{"order": "000", "kind": "등록공고"}], None, None, now=NOW + timedelta(days=30), deadline="2026-12-02")
    assert r["close"] == "미수정 마감"  # 정정 자체가 없었던 경우만 자동 종결
    r = C.assess(case, rows[:1] + [{"order": "001", "kind": "취소공고"}], None, None, now=NOW)
    assert r["close"] == "취소됨"


# ---------------------------------------------------------------- 20 발송 기록과 송부 전이


def test_20_send_record_and_status_move_together(env, monkeypatch):
    store, _ = env
    v = pending(store)
    review.approve(store, NID, reviewer="kim", cfg=cfg(), findings={NID: v})
    real = C.Store._hist

    def boom(self, nid, frm, to, action, *a, **k):
        if action == "송부 기록":
            raise RuntimeError("중단")
        return real(self, nid, frm, to, action, *a, **k)

    monkeypatch.setattr(C.Store, "_hist", boom)
    t = FakeTransport()
    with pytest.raises(RuntimeError):
        send.deliver(store, NID, cfg(), t, actor="send:kim", finding=v, now=NOW)
    monkeypatch.setattr(C.Store, "_hist", real)
    # 한 트랜잭션이라 '보냄' 기록만 남고 사건이 승인에 머무는 반쪽 상태가 생기지 않는다(보내는 중 기록이 재발송을 막음)
    assert [s["status"] for s in store.sends(NID) if s["mode"] == "smtp"] == ["sending"] and store.was_sent(NID)
    assert store.get(NID)["status"] == "승인" and len(t.sent) == 1


def test_20_reconcile_legacy_split_state(env):
    store, _ = env
    v = pending(store)
    review.approve(store, NID, reviewer="kim", cfg=cfg(), findings={NID: v})
    sid = store.add_send(NID, mode="smtp", status="sent", recipient="buyer@agency.example.kr")  # 예전 코드가 남긴 반쪽 상태
    assert store.get(NID)["status"] == "승인" and sid
    fixed = C.reconcile_sends(store)
    assert fixed == [NID] and store.get(NID)["status"] == "송부"
    assert C.reconcile_sends(store) == []


# ---------------------------------------------------------------- 21 확인 순환


def test_21_verify_rotates_oldest_checked_first(env):
    store, _ = env
    for i in range(22):
        nid = f"R26BK000001{i:02d}-000"
        store.create(nid, finding(), actor="t")
        store.transition(nid, "검토대기", actor="t")
        store.approve(nid, reviewer="k")
        store.mark_sent(nid, actor="human:k")

    class R:
        def __init__(self):
            self.seen = []

        def orders(self, biz):
            self.seen.append(biz)
            return []

        def fetch(self, *a):
            return None

        def close(self):
            pass

    r1, r2 = R(), R()
    C.verify(store, limit=20, remote=r1, now=NOW)
    C.verify(store, limit=20, remote=r2, now=NOW)
    assert len(set(r1.seen) | set(r2.seen)) == 22


# ---------------------------------------------------------------- 23 사라진 파일의 사본


def test_23_removed_source_text_is_cleaned(tmp_path, monkeypatch):
    from g2b import cli

    monkeypatch.setattr(cli, "PARSE_CACHE", tmp_path / "pc")
    folder = tmp_path / "raw" / "X-000"
    folder.mkdir(parents=True)
    (folder / "a.txt").write_text("삼성 LS27A600")
    (folder / "b.txt").write_text("다른 문서")
    td = tmp_path / "text" / "X-000"
    cli._scan_folder(folder, td)
    (folder / "a.txt").unlink()
    cli._scan_folder(folder, td)
    assert not (td / "a.txt.txt").exists() and (td / "b.txt.txt").exists()


def test_23_message_attaches_only_current_manifest(env):
    store, tmp = env
    v = pending(store)
    att = tmp / "letters" / NID / "attachments"
    att.mkdir(parents=True, exist_ok=True)
    (att / "옛사본.hwp").write_bytes(b"old")
    letter.write_letters(NID, v, ("agency",), config.Config())  # 다시 만들면 인용하지 않는 옛 사본은 빠진다
    msg, _, _ = send.build_message(NID, cfg(), "a@b.kr")
    assert "옛사본.hwp" not in [p.get_filename() for p in msg.iter_attachments()]


# ---------------------------------------------------------------- 24 마이그레이션 재개


def test_24_migration_resumes_after_partial_failure(env, monkeypatch, tmp_path):
    store, _ = env
    p = tmp_path / "cases.json"
    p.write_text(json.dumps({"MIG-000": {"grade": "A", "title": "t", "agency": "a", "evidence": ["X"], "status": "초안",
                                         "opened": "2026-11-30 02:04", "history": []}}, ensure_ascii=False))
    real = C.local_deadline
    monkeypatch.setattr(C, "local_deadline", lambda nid: (_ for _ in ()).throw(RuntimeError("중단")))
    with pytest.raises(RuntimeError):
        C.migrate_json(store, p)
    monkeypatch.setattr(C, "local_deadline", real)
    r = C.migrate_json(store, p)
    assert r["moved"] == ["MIG-000"] and store.get("MIG-000")["status"] == "검토대기"


# ---------------------------------------------------------------- 26 .docx 용량 상한


def test_26_evidence_docx_respects_cap(env):
    store, tmp = env
    pending(store)
    att = tmp / "letters" / NID / "attachments"
    att.mkdir(parents=True, exist_ok=True)
    (att / "evidence.docx").write_bytes(b"x" * 400_000)
    man = tmp / "letters" / NID / "manifest.json"
    if man.exists():
        m = json.loads(man.read_text())
        m["attachments"] = sorted(set(m.get("attachments", [])) | {"evidence.docx"})
        man.write_text(json.dumps(m, ensure_ascii=False))
    msg, _, omitted = send.build_message(NID, cfg(max_attach_mb=0.2), "a@b.kr")
    assert "evidence.docx" in omitted


# ---------------------------------------------------------------- 27 개인정보 노출


def test_27_settings_masks_sender_personal_fields():
    st = dict(config.env_status({"G2B_SENDER_PHONE": "010-1234-5678", "G2B_SENDER_ADDRESS": "서울시 어딘가 1",
                                 "G2B_SENDER_NAME": "○○조합"}))
    assert "1234" not in st["G2B_SENDER_PHONE"] and "어딘가" not in st["G2B_SENDER_ADDRESS"]


def test_27_log_and_detail_mask_addresses():
    assert "buyer@agency" not in send.mask_text("시험 주소로 보냄(원래 수신자: buyer@agency.example.kr)")


# ---------------------------------------------------------------- 29 --check 와 실제 정책 일치


def test_29_check_uses_same_redirect_rule(env):
    store, _ = env
    v = finding(grade="S", confidence="medium")
    pending(store, v)
    c = cfg(redirect_to=ME)
    rep = send.check_report(store, c, {NID: v}, now=NOW)
    t = FakeTransport()
    r = policy(store, c, {NID: v}, t)
    assert (rep[0]["redirect_ok"]) == (len(t.sent) == 1)
