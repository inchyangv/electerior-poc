"""공문 이메일 발송(S-1). 외부로 전송하는 코드는 이 파일에만 있다.

  python -m g2b send --dry-run [--nid ID ...]     # 전송하지 않고 data/outbox/<id>/*.eml 로 쓴다(꺼져 있어도 됨)
  python -m g2b send --check [--nid ID ...]       # 자동 승인 조건 점검(보류 사유 출력, 전송 없음)
  python -m g2b send --test-to ADDR --nid ID      # 지정 주소로만 시험 전송(사건 상태 그대로) — send.enabled=true 필요
  python -m g2b send [--nid ID ...] [--yes]       # 승인된 사건 전송 → 송부 — send.enabled=true 필요
  python -m g2b send --log                        # 발송 기록

불변식
- config.toml [send] enabled 가 true 가 아니면 어떤 경로로도 전송하지 않는다(SmtpTransport 가 만들어지지 않음).
- 발신 명의·담당자·연락처가 config 에 모두 있어야 전송한다.
- 같은 사건은 한 번만 보낸다(sends 테이블: 시각·수신자·Message-ID·파일 해시).
- 자동 승인은 보류 사유가 하나도 없을 때만, 이력 행위자 'auto-policy' 로 남는다.
- 비밀번호는 환경변수 G2B_SMTP_PASSWORD → macOS Keychain(g2b-smtp) 에서만 읽는다.
"""
from __future__ import annotations

import argparse
import getpass
import hashlib
import mimetypes
import re
import sys
from datetime import date, datetime
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from pathlib import Path

from . import cases as C
from . import config as _config
from . import letter

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
OUTBOX = DATA / "outbox"
EMAIL = re.compile(r"^[A-Za-z0-9._%+'-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+$")


class SendDisabled(Exception):
    pass


class SendError(Exception):
    pass


# ---------------------------------------------------------------- 수신 주소


def valid_email(s: str) -> bool:
    return bool(s and EMAIL.match(s.strip()) and "*" not in s)


def recipient(nid: str, finding: dict | None, cfg: _config.Config) -> tuple[str, str]:
    """(주소, 출처). 공고 contact.email → [send.recipients] 의 기관명·dminsttCd 순. 없으면 ("", "")."""
    ci = letter.contact(nid)
    if valid_email(ci.get("email", "")):
        return ci["email"].strip(), "공고 수요기관 담당자 이메일"
    notice = letter.load_notice(nid)
    meta = (finding or {}).get("meta") or {}
    keys = [meta.get("dminsttNm"), notice.get("dminsttNm"), ci.get("inst"), notice.get("dminsttCd")]
    for k in keys:
        addr = cfg.send.recipients.get(str(k or "").strip()) if k else None
        if addr and valid_email(addr):
            return addr.strip(), f"config [send.recipients] '{k}'"
    return "", ""


# ---------------------------------------------------------------- 자동 승인 조건(순수 함수)


def _today() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def hours_left(deadline: str | None, now: datetime) -> float | None:
    dl = C.parse_dt(deadline)
    return None if dl is None else (dl - now).total_seconds() / 3600


def hold_reasons(case: dict, v: dict | None, cfg: _config.Config, *, now: datetime, to: str,
                 sent_today: int, letter_ok: bool = True) -> list[str]:
    """자동 승인하지 않을 사유 목록. 비어 있어야만 자동 승인한다."""
    sc = cfg.send
    R = []
    if not sc.enabled:
        R.append("자동 발송 꺼짐(send.enabled=false)")
    if v is None:
        return R + ["현재 탐지 결과에 없음"]
    g = v.get("grade") or case.get("grade")
    if g not in (sc.auto_grades or []):
        R.append(f"등급 {g} 은 자동 발송 대상 아님(auto_grades={list(sc.auto_grades or [])})")
    miss = cfg.sender_missing()
    if miss:
        R.append("발신 정보 없음: " + ", ".join(miss))
    if not (sc.smtp_host and sc.smtp_from):
        R.append("SMTP 설정 없음(smtp_host·smtp_from)")
    if not to:
        R.append("수신 주소 없음 — 수동 송부 필요")
    h = hours_left(case.get("deadline"), now)
    if h is None:
        R.append("입찰 마감일 미상")
    elif h < float(sc.min_hours_before_deadline):
        R.append(f"입찰 마감까지 {h:.0f}시간 — {sc.min_hours_before_deadline}시간 미만")
    if sent_today >= int(sc.daily_limit):
        R.append(f"일일 한도 {sc.daily_limit}건 도달")
    inst = v.get("institution")
    if not inst or inst.get("public") is not True:
        R.append(f"기관 판정 public={None if not inst else inst.get('public')} — 판로지원법 적용 대상 확인 필요")
    elif re.search(r"추정|보이는|대조 필요", f"{inst.get('kind', '')} {inst.get('reason', '')}"):
        R.append("기관 판정이 이름 기준 추정 — 공공기관 지정 목록 대조 후 사람이 승인해야 함")
    quotes = letter._quotes(v)
    if any(h.get("compat") for h in quotes):
        R.append("인용 근거에 호환·연동 문맥(compat)")
    srcs = [h.get("source", "") for h in quotes]
    if srcs and all(letter.OUTSIDE.match(s or "") for s in srcs):
        R.append("인용이 사전규격·발주계획 첨부에서만 나옴(공고 본문 아님)")
    llm = v.get("llm") or {}
    if llm.get("ok") and llm.get("정당 사유 가능성") == "높음":
        R.append("LLM 판정: 정당 사유 가능성 높음")
    if v.get("parse_errors"):
        R.append(f"읽지 못한 첨부 {len(v['parse_errors'])}건")
    if v.get("undecidable"):
        R.append(f"판단 불가: {v['undecidable']}")
    if not letter_ok:
        R.append("공문 초안(letter_agency.md) 없음")
    return R


# ---------------------------------------------------------------- 메시지


def _subject(body: str, nid: str) -> str:
    m = re.search(r"^제목\s+(.+)$", body, re.M)
    return (m.group(1).strip() if m else f"입찰공고 시정 요청 ({nid})")[:200]


def build_message(nid: str, cfg: _config.Config, to: str, *, folder: Path | None = None,
                  subject_prefix: str = "", bcc: str | None = None) -> tuple[EmailMessage, str, list[str]]:
    """(메시지, 내용 해시, 용량 때문에 뺀 파일). 본문은 공문 텍스트, 첨부는 DOCX + attachments/."""
    folder = folder or (letter.OUT / nid)
    md = folder / "letter_agency.md"
    if not md.exists():
        raise SendError(f"{nid}: 공문 초안 없음({md})")
    body = md.read_text()
    files = [p for p in [folder / "letter_agency.docx"] if p.exists()]
    att_dir = folder / "attachments"
    if att_dir.is_dir():
        files += sorted(p for p in att_dir.iterdir() if p.is_file())
    cap = float(cfg.send.max_attach_mb) * 1024 * 1024
    used, keep, omitted = 0, [], []
    for p in files:
        n = p.stat().st_size
        if used + n > cap and p.suffix != ".docx":
            omitted.append(p.name)
            continue
        used += n
        keep.append(p)
    text = body
    if omitted:
        text += "\n\n※ 메일 용량 제한으로 다음 근거 파일은 첨부하지 못했습니다. 요청하시면 따로 보내드리겠습니다: " + ", ".join(omitted)
    h = hashlib.sha256(text.encode())
    msg = EmailMessage()
    sender = cfg.send.smtp_from
    msg["From"] = f"{cfg.sender.name} <{sender}>" if cfg.sender.name and sender else sender
    msg["To"] = to
    bcc = cfg.send.bcc if bcc is None else bcc
    if bcc:
        msg["Bcc"] = bcc
    msg["Subject"] = subject_prefix + _subject(body, nid)
    msg["Date"] = formatdate(localtime=True)
    domain = sender.split("@", 1)[1] if "@" in sender else "localhost"
    msg["Message-ID"] = make_msgid(idstring=re.sub(r"[^A-Za-z0-9-]", "", nid), domain=domain)
    msg["X-G2B-Case"] = nid
    msg.set_content(text)
    for p in keep:
        data = p.read_bytes()
        h.update(p.name.encode())
        h.update(data)
        ctype, _ = mimetypes.guess_type(p.name)
        maintype, subtype = (ctype or "application/octet-stream").split("/", 1)
        msg.add_attachment(data, maintype=maintype, subtype=subtype, filename=p.name)
    return msg, h.hexdigest(), omitted


# ---------------------------------------------------------------- 전송 수단


class SmtpTransport:
    """실제 SMTP. send.enabled 가 true 가 아니면 만들 수 없다."""

    def __init__(self, cfg: _config.Config, password: str | None = None):
        sc = cfg.send
        if sc.enabled is not True:
            raise SendDisabled("send.enabled=false — 전송하지 않습니다.")
        if not (sc.smtp_host and sc.smtp_from):
            raise SendError("SMTP 설정 없음(smtp_host·smtp_from)")
        self.cfg = sc
        self.password = password if password is not None else _config.smtp_password()
        if sc.smtp_user and not self.password:
            raise SendError("SMTP 비밀번호 없음(G2B_SMTP_PASSWORD 또는 Keychain g2b-smtp)")

    def send(self, msg: EmailMessage):
        import smtplib
        import ssl

        sc = self.cfg
        ctx = ssl.create_default_context()
        if int(sc.smtp_port) == 465:
            srv = smtplib.SMTP_SSL(sc.smtp_host, int(sc.smtp_port), timeout=60, context=ctx)
        else:
            srv = smtplib.SMTP(sc.smtp_host, int(sc.smtp_port), timeout=60)
        try:
            if int(sc.smtp_port) != 465 and sc.starttls:
                srv.starttls(context=ctx)
            if sc.smtp_user:
                srv.login(sc.smtp_user, self.password)
            refused = srv.send_message(msg)
            if refused:
                raise SendError(f"수신 거부: {refused}")
        finally:
            try:
                srv.quit()
            except Exception:  # noqa: BLE001
                pass


def make_transport(cfg: _config.Config):
    return SmtpTransport(cfg)


# ---------------------------------------------------------------- 동작


def write_eml(store: C.Store, nid: str, cfg: _config.Config, *, out: Path | None = None, finding: dict | None = None) -> Path:
    """전송 없이 .eml 파일만 쓴다(send.enabled 와 무관)."""
    to, _ = recipient(nid, finding, cfg)
    msg, digest, omitted = build_message(nid, cfg, to or "undisclosed-recipients:;")
    d = (out or OUTBOX) / nid
    d.mkdir(parents=True, exist_ok=True)
    path = d / f"{datetime.now():%Y%m%d-%H%M%S}.eml"
    path.write_bytes(msg.as_bytes())
    if store.get(nid):
        store.add_send(nid, mode="dry-run", status="written", recipient=to, bcc=cfg.send.bcc,
                       message_id=msg["Message-ID"], sha256=digest, eml=str(path))
    return path


def deliver(store: C.Store, nid: str, cfg: _config.Config, transport, *, actor: str,
            finding: dict | None = None, now: datetime | None = None) -> dict:
    """승인된 사건 하나를 전송하고 성공하면 송부로 기록한다. 반환 {"nid","result","detail"}.
    result: sent | already | manual | refused | failed | limit"""
    now = now or datetime.now()
    if cfg.send.enabled is not True:
        raise SendDisabled("send.enabled=false — 전송하지 않습니다.")
    c = store.get(nid)
    if not c:
        return {"nid": nid, "result": "refused", "detail": "사건 없음"}
    if store.was_sent(nid):
        return {"nid": nid, "result": "already", "detail": "이미 발송 기록 있음 — 다시 보내지 않음"}
    if c["status"] != "승인":
        return {"nid": nid, "result": "refused", "detail": f"승인 상태가 아님({C.label(c)})"}
    miss = cfg.sender_missing()
    if miss:
        return {"nid": nid, "result": "refused", "detail": "발신 정보 없음: " + ", ".join(miss)}
    if store.sent_count_on(_today()) >= int(cfg.send.daily_limit):
        return {"nid": nid, "result": "limit", "detail": f"일일 한도 {cfg.send.daily_limit}건"}
    to, src = recipient(nid, finding, cfg)
    if not to:
        store.set(nid, note="수동 송부 필요: 수신 이메일 없음")
        store.note_event(nid, "수동 송부 필요", actor=actor, reason="수신 이메일 없음(contact.email·send.recipients)")
        store.add_send(nid, mode="smtp", status="no-recipient")
        return {"nid": nid, "result": "manual", "detail": "수신 이메일 없음 — 수동 송부 필요(상태는 승인 유지)"}
    try:
        msg, digest, omitted = build_message(nid, cfg, to)
    except SendError as e:
        return {"nid": nid, "result": "refused", "detail": str(e)}
    sid = store.add_send(nid, mode="smtp", status="sending", recipient=to, bcc=cfg.send.bcc,
                         message_id=msg["Message-ID"], sha256=digest)
    try:
        transport.send(msg)
    except Exception as e:  # noqa: BLE001 — 실패하면 송부로 기록하지 않는다(다음 실행에서 재시도)
        store.update_send(sid, status="failed", error=f"{type(e).__name__}: {e}"[:500])
        return {"nid": nid, "result": "failed", "detail": f"{type(e).__name__}: {e}"}
    store.update_send(sid, status="sent")
    store.mark_sent(nid, actor=actor, via=f"email:{to}", note=f"Message-ID {msg['Message-ID']} ({src})"
                    + (f"; 용량 때문에 뺀 첨부 {len(omitted)}개" if omitted else ""))
    return {"nid": nid, "result": "sent", "detail": f"{to} ({src})", "to": to, "message_id": msg["Message-ID"]}


def send_test(store: C.Store, nid: str, cfg: _config.Config, transport, addr: str) -> dict:
    """지정 주소로만 시험 전송. 사건 상태는 바꾸지 않는다."""
    if cfg.send.enabled is not True:
        raise SendDisabled("send.enabled=false — 시험 전송도 하지 않습니다.")
    if not valid_email(addr):
        raise SendError(f"주소 형식이 아님: {addr}")
    msg, digest, _ = build_message(nid, cfg, addr, subject_prefix="[시험] ", bcc="")
    sid = store.add_send(nid, mode="test", status="sending", recipient=addr, message_id=msg["Message-ID"], sha256=digest)
    try:
        transport.send(msg)
    except Exception as e:  # noqa: BLE001
        store.update_send(sid, status="failed", error=str(e)[:500])
        raise
    store.update_send(sid, status="sent")
    return {"nid": nid, "result": "test-sent", "to": addr, "message_id": msg["Message-ID"]}


def _approve_auto(store: C.Store, nid: str, v: dict, cfg: _config.Config, reason: str):
    docno = ""
    if cfg.letter.docno_format:
        docno = cfg.docno(store.next_docno_seq(date.today().year), nid)
    store.auto_approve(nid, reason=reason, docno=docno)
    try:  # 문서번호·회신 기한을 넣어 초안을 다시 만든다
        p = letter.write_letters(nid, v, ("agency",), cfg, docno=docno)
        store.set(nid, letter_dir=p["dir"])
    except Exception as e:  # noqa: BLE001
        store.note_event(nid, "초안 재생성 실패", actor=C.AUTO_ACTOR, reason=str(e))


def auto_policy(store: C.Store, cfg: _config.Config, findings: dict, *, transport_factory=make_transport,
                now: datetime | None = None) -> dict:
    """검토대기 사건 중 정책 조건을 모두 만족한 것만 자동 승인 → 전송 → 송부.
    꺼져 있으면 점검만 하고 전송 수단을 만들지 않는다."""
    now = now or datetime.now()
    day = _today()  # 발송 기록 시각과 같은 시계(실제 시계)로 센다
    out = {"enabled": cfg.send.enabled is True, "sent": [], "held": [], "manual": [], "failed": []}
    transport = None
    pend = sorted(store.list("검토대기"), key=lambda c: c.get("deadline") or "9999")
    # 앞서 자동 승인됐으나 전송에 실패해 승인으로 남은 건도 다시 보낸다(사람이 승인한 건은 사람이 send 로 보낸다)
    retry = [c for c in store.list("승인") if store.approved_by(c["nid"]) == C.AUTO_ACTOR and not store.was_sent(c["nid"])]
    for c in pend + retry:
        nid = c["nid"]
        v = findings.get(nid)
        to, _ = recipient(nid, v, cfg) if v else ("", "")
        letter_ok = (letter.OUT / nid / "letter_agency.md").exists()
        R = hold_reasons(c, v, cfg, now=now, to=to, sent_today=store.sent_count_on(day), letter_ok=letter_ok)
        if R:
            text = "; ".join(R)
            if c.get("auto_hold") != text:
                store.set(nid, auto_hold=text)
                if out["enabled"]:
                    store.note_event(nid, "자동 승인 보류", actor=C.AUTO_ACTOR, reason=text)
            (out["manual"] if any("수동 송부" in r for r in R) and len(R) == 1 else out["held"]).append({"nid": nid, "reasons": R})
            continue
        if transport is None:
            try:
                transport = transport_factory(cfg)
            except Exception as e:  # noqa: BLE001 — 승인 전에 실패하므로 상태는 그대로
                out["failed"].append({"nid": nid, "reasons": [f"전송 준비 실패: {type(e).__name__}: {e}"]})
                break
        if c["status"] == "검토대기":
            _approve_auto(store, nid, v, cfg, reason="정책 조건 충족(S-1)")
        store.set(nid, auto_hold=None)
        r = deliver(store, nid, cfg, transport, actor=C.AUTO_ACTOR, finding=v, now=now)
        bucket = {"sent": "sent", "manual": "manual", "limit": "held", "already": "held"}.get(r["result"], "failed")
        out[bucket].append({"nid": nid, "reasons": [r["detail"]]})
    return out


# ---------------------------------------------------------------- 명령


def main(argv=None):
    ap = argparse.ArgumentParser(prog="g2b send", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--nid", nargs="+")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--dry-run", action="store_true", help="전송 없이 data/outbox/ 에 .eml")
    g.add_argument("--test-to", metavar="ADDR", help="지정 주소로만 시험 전송(상태 변화 없음)")
    g.add_argument("--check", action="store_true", help="자동 승인 조건 점검만")
    g.add_argument("--log", action="store_true", help="발송 기록")
    ap.add_argument("--yes", action="store_true", help="실제 전송 확인 질문 생략")
    ap.add_argument("--config", default=None)
    a = ap.parse_args(argv)
    cfg = _config.load(a.config)
    findings = C._findings()
    with C.open_store() as s:
        if a.log:
            for r in s.sends(a.nid[0] if a.nid and len(a.nid) == 1 else None):
                print(f"{r['at']} {r['mode']:7} {r['status']:12} {r['nid']} → {r['recipient'] or '-'} {r['message_id'] or ''} {r['error'] or ''}")
            return
        if a.check:
            todo = [s.get(n) for n in a.nid] if a.nid else s.list(("검토대기", "승인"))
            now = datetime.now()
            for c in [c for c in todo if c]:
                v = findings.get(c["nid"])
                to, src = recipient(c["nid"], v, cfg)
                R = hold_reasons(c, v, cfg, now=now, to=to, sent_today=s.sent_count_on(now.strftime("%Y-%m-%d")),
                                 letter_ok=(letter.OUT / c["nid"] / "letter_agency.md").exists())
                print(f"{c['nid']} [{c['grade']}] {C.label(c)} 수신: {to or '없음'} {('(' + src + ')') if src else ''}")
                print("   " + ("자동 승인 가능" if not R else "보류: " + " / ".join(R)))
            return
        if a.dry_run:
            todo = a.nid or [c["nid"] for c in s.list(("검토대기", "승인"))]
            for nid in todo:
                try:
                    p = write_eml(s, nid, cfg, finding=findings.get(nid))
                    print(p)
                except SendError as e:
                    print(f"{nid}: {e}")
            return
        if cfg.send.enabled is not True:
            raise SystemExit("send.enabled=false — 전송하지 않습니다. 미리보기는 --dry-run, 켜는 법은 README '자동 발송'.")
        transport = make_transport(cfg)
        if a.test_to:
            if not a.nid or len(a.nid) != 1:
                raise SystemExit("--test-to 는 --nid 하나와 함께 쓴다.")
            print(send_test(s, a.nid[0], cfg, transport, a.test_to))
            return
        todo = a.nid or [c["nid"] for c in s.list("승인")]
        if not todo:
            print("승인된 사건이 없습니다.")
            return
        if not a.yes:
            if not sys.stdin.isatty():
                raise SystemExit("확인 입력을 받을 수 없습니다. --yes 를 붙이세요.")
            if input(f"{len(todo)}건을 이메일로 보냅니다 {todo} [y/N] ").strip().lower() not in ("y", "yes", "예"):
                print("취소했습니다.")
                return
        for nid in todo:
            r = deliver(s, nid, cfg, transport, actor=f"send:{getpass.getuser()}", finding=findings.get(nid))
            print(f"{r['result']:8} {nid} {r['detail']}")


if __name__ == "__main__":
    main()
