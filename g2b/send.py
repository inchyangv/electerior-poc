"""공문 이메일 발송(S-1~S-3). 외부로 전송하는 코드는 이 파일에만 있다.

채널: config.toml [send] channel = "resend"(기본, 이메일 발송 API) | "smtp".

  python -m g2b send --check [--nid ID ...]       # 자동 승인 조건 점검(보류 사유 출력, 전송 없음)
  python -m g2b send --dry-run [--nid ID ...]     # 전송하지 않고 data/outbox/<id>/*.eml 로 쓴다(꺼져 있어도 됨)
  python -m g2b send --test-to ADDR --nid ID      # 지정 주소로만 시험 전송(사건 상태 그대로)
  python -m g2b send [--nid ID ...] [--yes]       # 승인된 사건 전송 → 송부(시험 수신 전환 중이면 전환 주소로만)
  python -m g2b send --log                        # 발송 기록

불변식
- config.toml [send] enabled 가 true 가 아니면 어떤 경로로도 전송하지 않는다(SmtpTransport 가 만들어지지 않음).
- 시험 수신 전환(.env G2B_SEND_REDIRECT_TO)이 있으면 실제 수신자는 그 주소 하나뿐이다. 원래 수신자·bcc 에는 어떤 경우에도
  가지 않는다(메시지·봉투·전송 직전 세 곳에서 확인). 이때는 사건 상태를 바꾸지 않고 기록은 mode='redirect'.
- 실제 발송은 발신 명의·담당자·연락처가 모두 있어야 하고, 같은 사건은 한 번만 보낸다(sends: 시각·수신자·Message-ID·해시).
- 자동 승인은 보류 사유가 하나도 없을 때만(require_llm 이면 LLM 이 위반 가능성 '높음'), 이력 행위자 'auto-policy'.
- 비밀은 .env 에서만: RESEND_API_KEY, G2B_SMTP_PASSWORD(없으면 macOS Keychain g2b-smtp).
- Resend 시험 발신 주소(@resend.dev)로는 실제 수신자에게 보내지 않는다(Resend 가 계정 소유자 주소로만 허용).
"""
from __future__ import annotations

import argparse
import getpass
import hashlib
import json
import mimetypes
import re
import sys
from datetime import date, datetime
from email.message import EmailMessage
from email.utils import formatdate, getaddresses, make_msgid
from pathlib import Path

from . import cases as C
from . import config as _config
from . import letter

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
OUTBOX = DATA / "outbox"
from .recipients import ADDRESS as EMAIL  # noqa: E402 — 주소 규칙은 recipients 와 하나로
OUTSIDE = getattr(letter, "OUTSIDE", re.compile(r"^(사전규격|발주계획)"))
LEVEL_HIGH = "높음"
RESEND_API = "https://api.resend.com"
RESEND_MAX_ATTACH_MB = 29      # Resend 한도 40MB 는 base64 인코딩 뒤 기준 → 원본 약 29MB
USER_AGENT = "g2b-notice-checker/1.0"
IDEMPOTENCY_HEADER = "X-G2B-Idempotency-Key"  # 전송 수단에 넘기는 내부 헤더(실제 메일에는 넣지 않음)
mimetypes.add_type("application/x-hwp", ".hwp")
mimetypes.add_type("application/hwp+zip", ".hwpx")


class SendDisabled(Exception):
    pass


class SendError(Exception):
    pass


class SendRejected(SendError):
    """확실히 보내지지 않은 실패(연결 전·인증·수신 거부·4xx) — 다시 시도해도 중복이 아니다."""


class SendUnknown(SendError):
    """보냈는지 알 수 없는 실패(데이터 전송 뒤 끊김·시간 초과·5xx) — 자동으로 다시 보내지 않고 사람이 확인한다."""


def _classify_failure(e: BaseException) -> str:
    """'rejected'(안 보내짐) | 'unknown'(보냈을 수도 있음)."""
    import smtplib
    import socket
    import ssl
    import urllib.error

    if isinstance(e, SendUnknown):
        return "unknown"
    if isinstance(e, (SendRejected, SendDisabled)):
        return "rejected"
    if isinstance(e, SendError):  # 전송 수단에 넘기기 전 검사(설정·주소·봉투)
        return "rejected"
    if isinstance(e, (smtplib.SMTPAuthenticationError, smtplib.SMTPSenderRefused, smtplib.SMTPRecipientsRefused,
                      smtplib.SMTPConnectError, smtplib.SMTPHeloError, ConnectionRefusedError, socket.gaierror,
                      ssl.SSLCertVerificationError)):
        return "rejected"
    if isinstance(e, urllib.error.HTTPError):
        return "unknown" if e.code >= 500 or e.code == 409 else "rejected"
    if isinstance(e, urllib.error.URLError) and isinstance(getattr(e, "reason", None), (ConnectionRefusedError, socket.gaierror)):
        return "rejected"
    return "unknown"  # 시간 초과·연결 끊김 등은 서버가 받았을 수 있다


# ---------------------------------------------------------------- 수신 주소


def valid_email(s: str) -> bool:
    from .recipients import valid_address

    return valid_address(s or "")


def mask_text(s: str) -> str:
    """로그·요약용: 문자열 안의 이메일 주소를 가린다."""
    from .recipients import find_addresses

    s = str(s or "")
    for addr, _, _ in sorted(find_addresses(s), key=lambda x: -x[1]):
        s = s.replace(addr, _config.mask("addr", addr))
    return s


def redirect_of(cfg: _config.Config) -> str:
    """시험 수신 전환 주소(없으면 ""). 형식이 틀리거나 .env 를 읽지 못했으면 전송 자체를 막는다(fail-closed)."""
    if getattr(cfg.send, "env_error", ""):
        raise SendError(f".env 를 읽지 못해 시험 수신 전환 설정을 확인할 수 없음 — 발송 전체 거부({cfg.send.env_error})")
    r = (cfg.send.redirect_to or "").strip()
    if r and not valid_email(r):
        raise SendError("G2B_SEND_REDIRECT_TO 형식이 이메일 주소가 아닙니다 — 전송하지 않습니다.")
    return r


def recipient_info(nid: str, finding: dict | None, cfg: _config.Config) -> dict:
    """수신 주소와 근거(g2b.recipients.resolve). 나라장터 담당자 정보 → 공고 문서 → config [send.recipients]."""
    from . import recipients

    try:
        return recipients.resolve(nid, finding, cfg)
    except Exception as e:  # noqa: BLE001 — 주소 결정 오류는 '주소 없음'으로(보내지 않음)
        return {"email": "", "source_kind": "", "source": "", "auto_ok": False, "why": f"주소 결정 오류: {e}",
                "candidates": [], "domain_ok": False, "domain_why": "", "personal": False, "role": ""}


def recipient(nid: str, finding: dict | None, cfg: _config.Config) -> tuple[str, str]:
    """(원래 수신 주소, 근거 설명). 없으면 ("", "")."""
    r = recipient_info(nid, finding, cfg)
    return (r["email"], r["why"]) if r["email"] and valid_email(r["email"]) else ("", "")


# ---------------------------------------------------------------- 채널 준비 상태


def channel_missing(cfg: _config.Config) -> list[str]:
    """선택한 채널로 보내는 데 빠진 설정(비밀은 환경변수에서 확인)."""
    sc = cfg.send
    miss = [] if sc.mail_from else ["보내는 주소(G2B_MAIL_FROM)"]
    if sc.channel == "resend":
        if not _config.resend_api_key():
            miss.append("RESEND_API_KEY")
    elif sc.channel == "smtp":
        if not sc.smtp_host:
            miss.append("G2B_SMTP_HOST")
    else:
        miss.append(f"알 수 없는 채널 '{sc.channel}'(resend|smtp)")
    return miss


def testing_sender(cfg: _config.Config) -> bool:
    """Resend 시험 발신 주소(onboarding@resend.dev 등) — 계정 소유자 주소로만 보낼 수 있다."""
    return cfg.send.mail_from.strip().lower().rstrip(">").endswith("@resend.dev")


# ---------------------------------------------------------------- 자동 승인 조건(순수 함수)


def _today() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def hours_left(deadline: str | None, now: datetime) -> float | None:
    dl = C.parse_dt(deadline)
    return None if dl is None else (dl - now).total_seconds() / 3600


def _quotes(v: dict) -> list[dict]:
    """보류 판단에 쓰는 인용: 요구 규격(role=requirement)으로 쓰인 언급만(가격 출처·예시·발주기관 상호 등 제외)."""
    hits = v.get("hits") or []
    req = [h for h in hits if h.get("role", "requirement") == "requirement"]
    try:
        return letter._quotes({**v, "hits": req or hits})
    except Exception:  # noqa: BLE001
        return req or hits


def llm_consent(llm: dict | None, evidence_hash: str | None = None) -> tuple[bool, str]:
    """실제 자동 승인에 대한 LLM 동의. llm_judge.auto_send_ok 가 있으면 그것을 따른다. (동의, 동의하지 않는 사유).
    판정은 근거 텍스트 해시(evidence_hash)에 묶인다 — 원문이 바뀌었으면 예전 동의를 쓰지 않는다."""
    if not isinstance(llm, dict) or not llm:
        return False, "LLM 판정 없음(require_llm — LLM 백엔드 필요)"
    if evidence_hash is not None and llm.get("evidence_hash") != evidence_hash:
        return False, "LLM 판정이 지금 근거와 다름(원문 변경 또는 해시 없음) — 다시 판정 필요"
    if llm.get("ok") is not True:
        return False, f"LLM 판정 무효({llm.get('reason', '검증 실패')})"
    try:
        from .llm_judge import auto_send_ok
    except ImportError:
        auto_send_ok = None
    if auto_send_ok is not None:
        if auto_send_ok(llm):
            return True, ""
        why = []
        if llm.get("verdict") and llm.get("verdict") != "위반 가능성 높음":
            why.append(f"판정 '{llm.get('verdict')}'")
        if llm.get("confidence") and llm.get("confidence") != "high":
            why.append(f"LLM 신뢰도 {llm.get('confidence')}")
        if llm.get("legit_reasons"):
            why.append("정당 사유: " + ", ".join(map(str, llm["legit_reasons"]))[:120])
        return False, "LLM 동의 안 함(" + ("; ".join(why) or "auto_send_ok=False") + ")"
    ok, vio, _ = llm_levels(llm)  # 예전 형식
    return (True, "") if vio == LEVEL_HIGH else (False, f"LLM 위반 가능성 '{vio}' — '높음'일 때만 자동 승인")


def llm_levels(llm: dict | None) -> tuple[bool, str | None, str | None]:
    """(검증 통과 여부, 위반 가능성, 정당 사유 가능성). 필드 이름이 늘거나 바뀌어도 읽도록 방어적으로."""
    if not isinstance(llm, dict):
        return False, None, None
    ok = llm.get("ok") is True
    vio = llm.get("위반 가능성") or llm.get("violation_likelihood") or llm.get("violation")
    jus = llm.get("정당 사유 가능성") or llm.get("justification_likelihood") or llm.get("justification")
    return ok, vio, jus


def hold_reasons(case: dict, v: dict | None, cfg: _config.Config, *, now: datetime, to: str,
                 sent_today: int, letter_ok: bool = True, redirect: bool = False, rinfo: dict | None = None) -> list[str]:
    """자동 처리하지 않을 사유. 비어 있어야만 자동 승인(redirect=False) 또는 시험 전환 발송(redirect=True)한다.

    시험 전환에서는 수신 주소·발신 정보·LLM 동의 조건을 보지 않는다(원래 수신자에게 가지 않으므로)."""
    sc = cfg.send
    R = []
    if not sc.enabled:
        R.append("자동 발송 꺼짐(send.enabled=false)")
    if v is None:
        return R + ["현재 탐지 결과에 없음"]
    from . import scope

    if case.get("scope_excluded") or not scope.included(v):
        return R + [scope.OUTSIDE]
    g = v.get("grade") or case.get("grade")
    if g not in (sc.auto_grades or []):
        R.append(f"등급 {g} 은 자동 발송 대상 아님(auto_grades={list(sc.auto_grades or [])})")
    if case.get("kind") == "사전규격 의견":
        return R + ["사전규격 의견 — 나라장터 의견란에 수동 등록 필요(이메일 발송 대상 아님)"]
    if case.get("held"):
        R.append(f"사람이 보류함({case['held']}) — review 에서 승인하거나 보류를 풀어야 함")
    if v.get("parse_partial"):
        R.append(f"첨부 일부만 읽음({len(v['parse_partial'])}건: {str(v['parse_partial'][0])[:80]}) — 안 읽은 쪽에 예외·동등 허용이 있을 수 있음")
    inc = v.get("attach_incomplete") or ("일부만" in str(v.get("attach_note") or "") and v.get("attach_note"))
    if inc:
        R.append(f"첨부 불완전({inc}) — 빠진 첨부에 예외·동등 허용 조항이 있을 수 있음")
    if not redirect:
        miss = cfg.sender_missing()
        if miss:
            R.append("발신 정보 없음: " + ", ".join(miss))
    miss = channel_missing(cfg)
    if miss:
        R.append(f"발송 설정 없음({sc.channel}): " + ", ".join(miss))
    if not redirect and testing_sender(cfg):
        R.append("발신 주소가 Resend 시험 주소 — 발신 도메인 인증 전에는 실제 수신자에게 보낼 수 없음")
    if not to and not redirect:
        R.append("수신 주소 없음 — 수동 송부 필요")
    elif to and not redirect and rinfo is not None and not rinfo.get("auto_ok"):
        R.append(f"수신 주소 자동 발송 불가 — {rinfo.get('why', '')[:160]}")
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
    quotes = _quotes(v)
    if any(h.get("compat") for h in quotes):
        R.append("인용 근거에 호환·연동 문맥(compat)")
    srcs = [h.get("source", "") for h in quotes]
    if srcs and all(OUTSIDE.match(s or "") for s in srcs):
        R.append("인용이 사전규격·발주계획 첨부에서만 나옴(공고 본문 아님)")
    ok, vio, jus = llm_levels(v.get("llm"))
    if ok and jus == LEVEL_HIGH:
        R.append("LLM 판정: 정당 사유 가능성 높음")
    if sc.require_llm and not redirect:
        agree, why = llm_consent(v.get("llm"), v.get("evidence_hash") or "")
        if not agree:
            R.append(why)
    if not redirect:
        conf = v.get("confidence")
        if conf != "high":
            cs = v.get("counter_signals") or []
            R.append(f"탐지 신뢰도 {conf or '없음(다시 scan 필요)'}"
                     + (f" {v.get('confidence_score', 0):.2f}" if conf else "")
                     + (f" — 반대 신호: {' / '.join(map(str, cs))[:160]}" if cs else ""))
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
                  subject_prefix: str = "", bcc: str | None = None, md_name: str = "letter_agency.md",
                  docx_name: str = "letter_agency.docx", extra: tuple = (),
                  evidence_files: bool = True) -> tuple[EmailMessage, str, list[str]]:
    """(메시지, 내용 해시, 용량 때문에 뺀 파일). 본문은 공문 텍스트, 첨부는 DOCX + attachments/.

    시험 수신 전환 중이면 to·bcc 를 무시하고 전환 주소로만 보내는 메시지를 만든다(원래 수신자는 본문 맨 위와 X-Original-To)."""
    redirect = redirect_of(cfg)
    folder = folder or (letter.OUT / nid)
    md = folder / md_name
    if not md.exists():
        raise SendError(f"{nid}: 공문 초안 없음({md})")
    body = md.read_text()
    letter_docx = folder / docx_name
    required = [letter_docx] if letter_docx.exists() else []
    required += [folder / n for n in extra if (folder / n).is_file()]  # 재요청: 당초 공문 DOCX 등
    att_dir = folder / "attachments"
    names = current_attachments(folder) if evidence_files else []  # 이번 초안이 인용한 첨부만(옛 사본 제외)
    evidence = [att_dir / n for n in names if (att_dir / n).is_file()]
    cap_mb = float(cfg.send.max_attach_mb)
    if cfg.send.channel == "resend":
        cap_mb = min(cap_mb, RESEND_MAX_ATTACH_MB)
    cap = cap_mb * 1024 * 1024
    used = sum(p.stat().st_size for p in required)
    if required and used > max(cap, RESEND_MAX_ATTACH_MB * 1024 * 1024 if cfg.send.channel != "resend" else cap):
        raise SendRejected(f"{nid}: 공문 DOCX 만으로 첨부 상한을 넘음 — 보내지 않음")
    keep, omitted = list(required), []
    for p in evidence:  # 근거 파일은 .docx 라도 상한을 지킨다(필수 공문 DOCX 만 예외)
        n = p.stat().st_size
        if used + n > cap:
            omitted.append(p.name)
            continue
        used += n
        keep.append(p)
    text = body
    if omitted:
        text += "\n\n※ 메일 용량 제한으로 다음 근거 파일은 첨부하지 못했습니다. 요청하시면 따로 보내드리겠습니다: " + ", ".join(omitted)
    h = hashlib.sha256(text.encode())
    original = to
    if redirect:
        text = (f"[시험 발송] 원래 수신자: {original or '(주소 없음 — 수동 송부 대상)'} — 이 메일은 시험 수신 주소로만 보냈습니다.\n"
                f"{'=' * 60}\n\n" + text)
        to, bcc, subject_prefix = redirect, "", "[시험] " + subject_prefix.replace("[시험] ", "")
    msg = EmailMessage()
    sender = cfg.send.mail_from
    msg["From"] = f"{cfg.sender.name} <{sender}>" if cfg.sender.name and sender else sender
    msg["To"] = to
    bcc = cfg.send.bcc if bcc is None else bcc
    if bcc:
        msg["Bcc"] = bcc
    if redirect:
        msg["X-Original-To"] = original or "(없음)"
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


def current_attachments(folder: Path) -> list[str]:
    """초안 폴더의 manifest.json 이 적은 현재 첨부 목록. manifest 가 없으면(예전 초안) 폴더의 파일 전부."""
    man = folder / "manifest.json"
    if man.exists():
        try:
            return [str(x) for x in json.loads(man.read_text()).get("attachments") or []]
        except (OSError, ValueError):
            return []
    d = folder / "attachments"
    return sorted(p.name for p in d.iterdir() if p.is_file()) if d.is_dir() else []


def letter_sha(nid: str, folder: Path | None = None) -> str:
    """승인 대상 초안(letter_agency.md)의 해시 — 승인 뒤 바뀌면 발송하지 않는다."""
    md = (folder or (letter.OUT / nid)) / "letter_agency.md"
    return hashlib.sha256(md.read_bytes()).hexdigest() if md.exists() else ""


def envelope(cfg: _config.Config, msg: EmailMessage) -> list[str]:
    """실제 SMTP 봉투 수신자. 시험 전환 중이면 전환 주소 하나뿐(메시지 헤더와 다르면 전송 거부).
    요약 메일(X-G2B-Kind: digest)은 .env 의 요약 메일 주소 하나에만 간다."""
    redirect = redirect_of(cfg)
    heads = [a for _, a in getaddresses(msg.get_all("To", []) + msg.get_all("Cc", []) + msg.get_all("Bcc", [])) if a]
    if msg.get("X-G2B-Kind") == "digest":
        d = digest_to(cfg)
        if not d or heads != [d]:
            raise SendError("요약 메일 수신자가 .env 의 요약 메일 주소와 다름 — 전송 거부")
        return [d]
    if redirect:
        if heads != [redirect]:
            raise SendError(f"시험 전환 중인데 메시지 수신자가 전환 주소와 다름 — 전송 거부({len(heads)}개)")
        return [redirect]
    return heads


# ---------------------------------------------------------------- 전송 수단


class SmtpTransport:
    """실제 SMTP. send.enabled 가 true 가 아니면 만들 수 없다."""

    def __init__(self, cfg: _config.Config, password: str | None = None):
        sc = cfg.send
        if sc.enabled is not True:
            raise SendDisabled("send.enabled=false — 전송하지 않습니다.")
        if not (sc.smtp_host and sc.mail_from):
            raise SendError("SMTP 설정 없음(G2B_SMTP_HOST·G2B_MAIL_FROM)")
        self.cfg = cfg
        self.password = password if password is not None else _config.smtp_password()
        if sc.smtp_user and not self.password:
            raise SendError("SMTP 비밀번호 없음(.env G2B_SMTP_PASSWORD 또는 Keychain g2b-smtp)")

    def send(self, msg: EmailMessage):
        import smtplib
        import ssl

        sc = self.cfg.send
        del msg[IDEMPOTENCY_HEADER]
        rcpt = envelope(self.cfg, msg)  # 시험 전환이면 전환 주소 하나만
        ctx = ssl.create_default_context(cafile=sc.cafile or None)
        port = int(sc.smtp_port)
        # EHLO 이름: 보내는 주소의 도메인. 지정하지 않으면 socket.getfqdn() 이 macOS 에서 수십 초 걸린다.
        helo = sc.mail_from.split("@", 1)[1].rstrip(">") if "@" in sc.mail_from else "localhost"
        srv = (smtplib.SMTP_SSL(sc.smtp_host, port, local_hostname=helo, timeout=60, context=ctx) if port == 465
               else smtplib.SMTP(sc.smtp_host, port, local_hostname=helo, timeout=60))
        to_addrs = [a for _, a in getaddresses(msg.get_all("To", [])) if a]
        try:
            if port != 465 and sc.starttls:
                srv.starttls(context=ctx)
            if sc.smtp_user:
                srv.login(sc.smtp_user, self.password)
            try:
                refused = srv.send_message(msg, to_addrs=rcpt)
            except smtplib.SMTPRecipientsRefused as e:  # 모든 수신자 거부 — 보내지지 않음
                raise SendRejected(f"수신 거부: {list(e.recipients)}") from None
            except (smtplib.SMTPSenderRefused, smtplib.SMTPHeloError) as e:
                raise SendRejected(f"{type(e).__name__}: {e}") from None
            except (smtplib.SMTPDataError, smtplib.SMTPServerDisconnected, OSError) as e:
                # 메시지를 넘기는 중·뒤의 오류 — 서버가 받았을 수 있다
                raise SendUnknown(f"{type(e).__name__}: {e}") from None
            refused = list((refused or {}).keys())
            if refused and all(a in refused for a in to_addrs):
                raise SendRejected(f"수신자(To) 거부: {refused}")
        finally:
            try:
                srv.quit()
            except Exception:  # noqa: BLE001
                pass
        return {"id": msg["Message-ID"], "refused": refused}  # 일부(Bcc 등)만 거부되면 부분 성공


class ResendTransport:
    """Resend 이메일 API(POST {base}/emails). 표준 라이브러리 HTTP 만 쓴다.

    인증 Authorization: Bearer <RESEND_API_KEY>, User-Agent 필수, Idempotency-Key(24시간, 256자 이하),
    첨부는 base64 content(인코딩 뒤 총 40MB 이하). 응답 {"id": ...} 의 id 를 돌려준다.
    G2B_RESEND_API_URL 로 기준 주소를 바꿀 수 있다(시험용 로컬 서버는 http://127.0.0.1 만 허용)."""

    def __init__(self, cfg: _config.Config, api_key: str | None = None, base_url: str | None = None,
                 opener=None):
        import os
        from urllib.parse import urlparse

        sc = cfg.send
        if sc.enabled is not True:
            raise SendDisabled("send.enabled=false — 전송하지 않습니다.")
        if not sc.mail_from:
            raise SendError("보내는 주소 없음(G2B_MAIL_FROM)")
        self.cfg = cfg
        self.key = api_key if api_key is not None else _config.resend_api_key()
        if not self.key:
            raise SendError("RESEND_API_KEY 없음(.env)")
        base = (base_url or os.environ.get("G2B_RESEND_API_URL") or RESEND_API).rstrip("/")
        u = urlparse(base)
        if u.scheme != "https" and not (u.scheme == "http" and u.hostname in ("127.0.0.1", "localhost", "::1")):
            raise SendError(f"Resend 주소는 https 여야 합니다(로컬 시험만 http): {base}")
        self.url = base + "/emails"
        self.opener = opener

    def payload(self, msg: EmailMessage) -> tuple[dict, dict]:
        """(JSON 본문, HTTP 헤더). 시험 전환이면 to 는 전환 주소 하나, bcc 없음."""
        import base64

        envelope(self.cfg, msg)  # 전환 확인(다르면 SendError)
        addr = lambda name: [a for _, a in getaddresses(msg.get_all(name, [])) if a]  # noqa: E731
        body = {"from": msg["From"], "to": addr("To"), "subject": msg["Subject"],
                "text": msg.get_body(("plain",)).get_content()}
        if addr("Cc"):
            body["cc"] = addr("Cc")
        if addr("Bcc"):
            body["bcc"] = addr("Bcc")
        extra = {k: msg[k] for k in ("X-Original-To", "X-G2B-Case") if msg[k]}
        if extra:
            body["headers"] = extra
        atts = []
        for part in msg.iter_attachments():
            atts.append({"filename": part.get_filename(), "content_type": part.get_content_type(),
                         "content": base64.b64encode(part.get_payload(decode=True)).decode("ascii")})
        if atts:
            body["attachments"] = atts
        headers = {"Authorization": f"Bearer {self.key}", "Content-Type": "application/json",
                   "User-Agent": USER_AGENT}
        if msg[IDEMPOTENCY_HEADER]:
            headers["Idempotency-Key"] = msg[IDEMPOTENCY_HEADER][:256]
        return body, headers

    def send(self, msg: EmailMessage) -> str:
        import json as _json
        import urllib.error
        import urllib.request

        body, headers = self.payload(msg)
        req = urllib.request.Request(self.url, data=_json.dumps(body, ensure_ascii=False).encode(), headers=headers,
                                     method="POST")
        open_ = self.opener or urllib.request.urlopen
        try:
            with open_(req, timeout=60) as r:
                data = _json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            try:
                err = _json.loads(e.read() or b"{}")
            except ValueError:
                err = {}
            msg_ = f"Resend {e.code} {err.get('name', '')}: {err.get('message', e.reason)}"
            # 4xx(409 동시 요청 제외)는 받지 않은 것, 5xx·409 는 처리 여부를 알 수 없다
            raise (SendUnknown if e.code >= 500 or e.code == 409 else SendRejected)(msg_) from None
        except urllib.error.URLError as e:
            import socket

            if isinstance(e.reason, (ConnectionRefusedError, socket.gaierror)):
                raise SendRejected(f"Resend 연결 실패: {e.reason}") from None
            raise SendUnknown(f"Resend 응답 없음: {e.reason}") from None
        except (TimeoutError, OSError) as e:
            raise SendUnknown(f"Resend 응답 없음: {type(e).__name__}: {e}") from None
        if not data.get("id"):
            raise SendError(f"Resend 응답에 id 없음: {str(data)[:200]}")
        return data["id"]


def make_transport(cfg: _config.Config):
    if cfg.send.channel == "smtp":
        return SmtpTransport(cfg)
    if cfg.send.channel == "resend":
        return ResendTransport(cfg)
    raise SendError(f"알 수 없는 채널 '{cfg.send.channel}'(resend|smtp)")


def _guarded_send(cfg: _config.Config, transport, msg: EmailMessage, idem: str = "") -> str:
    """어떤 전송 수단(가짜 포함)에도 넘기기 전에 시험 전환을 확인한다. 전송 수단이 준 메시지 ID(없으면 "")."""
    envelope(cfg, msg)
    if idem:
        del msg[IDEMPOTENCY_HEADER]
        msg[IDEMPOTENCY_HEADER] = idem
    r = transport.send(msg)
    if isinstance(r, dict):
        return r
    return {"id": r if isinstance(r, str) else "", "refused": []}


# ---------------------------------------------------------------- 동작


def write_eml(store: C.Store, nid: str, cfg: _config.Config, *, out: Path | None = None, finding: dict | None = None) -> Path:
    """전송 없이 .eml 파일만 쓴다(send.enabled 와 무관). 시험 전환 중이면 전환된 모양으로."""
    to, _ = recipient(nid, finding, cfg)
    msg, digest, omitted = build_message(nid, cfg, to or "undisclosed-recipients:;")
    d = (out or OUTBOX) / nid
    d.mkdir(parents=True, exist_ok=True)
    path = d / f"{datetime.now():%Y%m%d-%H%M%S}.eml"
    path.write_bytes(msg.as_bytes())
    if store.get(nid):
        store.add_send(nid, mode="dry-run", status="written", recipient=msg["To"], bcc=msg["Bcc"] or "",
                       message_id=msg["Message-ID"], sha256=digest, eml=str(path))
    return path


def _send_outcome(store: C.Store, sid: int, e: BaseException) -> dict:
    """전송 예외 → 발송 기록 상태. 확실히 안 보내진 실패만 'failed'(다시 시도 가능), 나머지는 'unknown'(사람 확인)."""
    kind = _classify_failure(e)
    detail = f"{type(e).__name__}: {e}"
    if kind == "rejected":
        store.update_send(sid, status="failed", error=mask_text(detail)[:500])
        return {"result": "failed", "detail": detail}
    store.update_send(sid, status="unknown", error=mask_text("결과 불명 — 서버가 받았을 수 있어 다시 보내지 않음: " + detail)[:500])
    return {"result": "unknown", "detail": "보냈는지 알 수 없음 — 다시 보내지 않음. 받은편지함·서비스 기록 확인 후 "
                                           f"`python -m g2b send --resolve <id> sent|failed` ({detail})"}


def _latest_version_impl(c: dict, *, remote=None, notices_path: Path | None = None, use_remote: bool = True) -> dict:
    """사건 공고의 최신 차수·종류. 로컬 수집분(notices.jsonl)을 먼저 보고, use_remote 면 나라장터 검색 1회.
    반환 {ok, latest, kind, source} — 확인하지 못하면 ok=False(발송 측은 보류한다)."""
    biz = c.get("biz_no") or c["nid"].rsplit("-", 1)[0]
    base = c.get("base_order") or c["nid"].rsplit("-", 1)[1]
    best = {"order": base, "kind": ""}
    np_ = notices_path or (DATA / "notices.jsonl")
    if np_.exists():
        for line in np_.read_text().splitlines():
            if not line.strip():
                continue
            try:
                j = json.loads(line)
            except ValueError:
                continue
            if j.get("bidNtceNo") == biz and str(j.get("bidNtceOrd") or "") > best["order"]:
                best = {"order": str(j["bidNtceOrd"]), "kind": j.get("noticeKind") or ""}
    if best["order"] > base:
        return {"ok": True, "latest": best["order"], "kind": best["kind"], "source": "수집분"}
    if not use_remote:
        return {"ok": True, "latest": base, "kind": "", "source": "수집분(원격 확인 생략)"}
    own = remote is None
    try:
        remote = remote or C.Remote()
        rows = remote.orders(biz)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}
    finally:
        if own and remote is not None:
            try:
                remote.close()
            except Exception:  # noqa: BLE001
                pass
    if rows is None:
        return {"ok": False, "error": "나라장터 검색 실패"}
    if not rows:
        return {"ok": False, "error": "나라장터 검색 결과에 공고 없음"}
    lt = max(rows, key=lambda r: r["order"])
    return {"ok": True, "latest": lt["order"], "kind": lt.get("kind") or "", "source": "나라장터"}


latest_version = _latest_version_impl


def version_hold(c: dict, cfg: _config.Config) -> str:
    """발송 직전 최신 차수 확인. 막을 사유(없으면 "")."""
    lv = latest_version(c, use_remote=bool(getattr(cfg.send, "check_latest", True)))
    if not lv.get("ok"):
        return f"최신 차수 확인 실패 — 보내지 않음({lv.get('error', '')})"
    base = c.get("base_order") or c["nid"].rsplit("-", 1)[1]
    if "취소" in (lv.get("kind") or ""):
        return f"공고가 취소됨(최신 차수 {lv.get('latest')} {lv.get('kind')}) — 보내지 않음"
    if lv.get("latest") and lv["latest"] > base:
        return f"최신 차수 {lv['latest']}({lv.get('kind') or '변경'}) 가 나옴 — 새 차수로 다시 탐지·검토 필요"
    return ""


def _redirect_deliver(store: C.Store, nid: str, cfg: _config.Config, transport, *, finding: dict | None,
                      skip_same: bool) -> dict:
    """시험 전환 발송: 상태 변화 없음, 발신 정보·수신 주소 불필요, 기록 mode='redirect'."""
    redirect = redirect_of(cfg)
    original, _ = recipient(nid, finding, cfg)
    try:
        msg, digest, _ = build_message(nid, cfg, original)
    except SendError as e:
        return {"nid": nid, "result": "refused", "detail": str(e)}
    if skip_same and store.redirected_same(nid, digest):
        return {"nid": nid, "result": "already", "detail": "같은 내용을 이미 시험 주소로 보냄"}
    try:
        sid = store.reserve_send(nid, mode="redirect", day=_today(), limit=int(cfg.send.daily_limit), recipient=redirect,
                                 message_id=msg["Message-ID"], sha256=digest, error="원래 수신자: (가림)")
    except C.SendReserved as e:
        return {"nid": nid, "result": "limit", "detail": f"시험 발송 {e}"}
    try:
        r = _guarded_send(cfg, transport, msg, idem=f"g2b-redirect/{nid}/{digest[:16]}")
    except Exception as e:  # noqa: BLE001
        return {"nid": nid, **_send_outcome(store, sid, e)}
    store.update_send(sid, status="sent", error="원래 수신자: (가림)", provider_id=r.get("id") or "")
    return {"nid": nid, "result": "redirected", "detail": f"시험 주소로 보냄(원래 수신자: {'있음' if original else '없음'})",
            "message_id": msg["Message-ID"]}


def deliver(store: C.Store, nid: str, cfg: _config.Config, transport, *, actor: str,
            finding: dict | None = None, now: datetime | None = None, skip_same: bool = False) -> dict:
    """사건 하나를 전송한다. 반환 {"nid","result","detail"}.

    시험 전환 중: 상태와 무관하게 전환 주소로만 보내고 상태는 그대로(result=redirected).
    실제 발송: 승인 건만. 발송 직전에 최신 차수·취소를 확인하고, 승인한 초안과 지금 초안이 같은지 대조한다.
    기발송 확인·한도·예약은 한 트랜잭션(reserve_send), 성공 기록과 송부 전이도 한 트랜잭션(complete_send).
    result: sent | already | manual | refused | failed(안 보내짐, 재시도 가능) | unknown(결과 불명, 재시도 안 함) | limit"""
    if cfg.send.enabled is not True:
        raise SendDisabled("send.enabled=false — 전송하지 않습니다.")
    c = store.get(nid)
    if not c:
        return {"nid": nid, "result": "refused", "detail": "사건 없음"}
    from . import scope

    if c.get("kind") == "사전규격 의견":
        return {"nid": nid, "result": "manual", "detail": "사전규격 의견 — 나라장터 의견란에 수동 등록 필요"}
    try:
        red = redirect_of(cfg)
    except SendError as e:
        return {"nid": nid, "result": "refused", "detail": str(e)}
    if red:
        if c.get("scope_excluded") or not scope.included(finding or C._findings().get(nid)):
            return {"nid": nid, "result": "refused", "detail": scope.OUTSIDE}
        return _redirect_deliver(store, nid, cfg, transport, finding=finding, skip_same=skip_same)
    if store.was_sent(nid):
        return {"nid": nid, "result": "already", "detail": "이미 발송 기록 있음(보내는 중·결과 불명 포함) — 다시 보내지 않음"}
    if c.get("scope_excluded") or not scope.included(finding or C._findings().get(nid)):
        return {"nid": nid, "result": "refused", "detail": scope.OUTSIDE}
    if c["status"] != "승인":
        return {"nid": nid, "result": "refused", "detail": f"승인 상태가 아님({C.label(c)})"}
    miss = cfg.sender_missing()
    if miss:
        return {"nid": nid, "result": "refused", "detail": "발신 정보 없음: " + ", ".join(miss)}
    if testing_sender(cfg):
        return {"nid": nid, "result": "refused",
                "detail": "발신 주소가 Resend 시험 주소(@resend.dev) — 발신 도메인 인증 후 G2B_MAIL_FROM 을 바꾸세요"}
    if c.get("letter_sha") and c["letter_sha"] != letter_sha(nid):
        return {"nid": nid, "result": "refused", "detail": "초안이 승인 후 바뀜 — 다시 승인 필요(review)"}
    vh = version_hold(c, cfg)
    if vh:
        store.note_event(nid, "발송 보류", actor=actor, reason=vh)
        return {"nid": nid, "result": "refused", "detail": vh}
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
    try:
        sid = store.reserve_send(nid, mode="smtp", day=_today(), limit=int(cfg.send.daily_limit), recipient=to,
                                 bcc=cfg.send.bcc, message_id=msg["Message-ID"], sha256=digest)
    except C.SendReserved as e:
        return {"nid": nid, "result": "limit" if "한도" in str(e) else "already", "detail": str(e)}
    try:
        # 멱등 키는 사건 단위(Resend 24시간). 결과 불명은 로컬 'unknown' 기록이 그 뒤의 재발송을 막는다.
        r = _guarded_send(cfg, transport, msg, idem=f"g2b-letter/{nid}")
    except Exception as e:  # noqa: BLE001
        return {"nid": nid, **_send_outcome(store, sid, e)}
    note = f"Message-ID {msg['Message-ID']} ({src})" + (f"; 용량 때문에 뺀 첨부 {len(omitted)}개" if omitted else "")
    if r.get("refused"):
        note += f"; 일부 수신자 거부: {len(r['refused'])}곳(Bcc 등)"
    store.complete_send(sid, nid, actor=actor, via=f"email:{to}", note=note, provider_id=r.get("id") or "")
    return {"nid": nid, "result": "sent", "detail": f"{_config.mask('to', to)} ({src})", "to": to,
            "message_id": msg["Message-ID"], "refused": r.get("refused") or []}


def send_test(store: C.Store, nid: str, cfg: _config.Config, transport, addr: str) -> dict:
    """지정 주소로만 시험 전송. 사건 상태는 바꾸지 않는다. 시험 전환 중이면 addr 대신 전환 주소로."""
    if cfg.send.enabled is not True:
        raise SendDisabled("send.enabled=false — 시험 전송도 하지 않습니다.")
    if not valid_email(addr):
        raise SendError(f"주소 형식이 아님: {addr}")
    msg, digest, _ = build_message(nid, cfg, addr, subject_prefix="[시험] ", bcc="")
    real = envelope(cfg, msg)[0]
    sid = store.add_send(nid, mode="test", status="sending", recipient=real, message_id=msg["Message-ID"], sha256=digest)
    try:
        r = _guarded_send(cfg, transport, msg, idem=f"g2b-test/{nid}/{msg['Message-ID'].strip('<>')[:60]}")
    except Exception as e:  # noqa: BLE001
        _send_outcome(store, sid, e)
        raise
    store.update_send(sid, status="sent", provider_id=r.get("id") or "")
    return {"nid": nid, "result": "test-sent", "to": real, "message_id": msg["Message-ID"]}


def _approve_auto(store: C.Store, nid: str, v: dict, cfg: _config.Config, reason: str):
    """초안을 먼저 다시 만들고(실패하면 승인하지 않음), 그 초안의 해시로 자동 승인한다."""
    docno = ""
    if cfg.letter.docno_format:
        docno = cfg.docno(store.next_docno_seq(date.today().year), nid)
    try:  # 문서번호·회신 기한을 넣어 초안을 다시 만든다 — 실패하면 옛 초안으로 보내지 않는다
        p = letter.write_letters(nid, v, ("agency",), cfg, docno=docno)
    except Exception as e:  # noqa: BLE001
        store.note_event(nid, "초안 재생성 실패", actor=C.AUTO_ACTOR, reason=str(e))
        raise SendRejected(f"초안 재생성 실패 — 승인·발송하지 않음({type(e).__name__}: {e})") from None
    store.auto_approve(nid, reason=reason, docno=docno, letter_sha=letter_sha(nid))
    store.set(nid, letter_dir=p["dir"])
    C.sync_draft_evidence(store, nid, Path(p["dir"]))


REDIRECT_GRADES = ("A", "T", "S")  # 시험 전환 중 검토용으로 공문을 보내는 등급


def redirect_holds(c: dict, v: dict | None, cfg: _config.Config, *, letter_ok: bool, sent_today: int) -> list[str]:
    """시험 전환 발송을 막는 사유: 꺼짐·발송 설정·등급·초안·일일 한도·사전규격(수동)만 본다.
    그 밖의 보류 사유(신뢰도·수신 주소·LLM 등)는 실제 발송을 막는 사유로 요약 메일에 적는다."""
    R = []
    if cfg.send.enabled is not True:
        R.append("자동 발송 꺼짐(send.enabled=false)")
    miss = channel_missing(cfg)
    if miss:
        R.append(f"발송 설정 없음({cfg.send.channel}): " + ", ".join(miss))
    if c.get("kind") == "사전규격 의견":
        R.append("사전규격 의견 — 나라장터 의견란에 수동 등록 필요(이메일 발송 대상 아님)")
    g = (v or {}).get("grade") or c.get("grade")
    if g not in REDIRECT_GRADES:
        R.append(f"등급 {g} — 시험 발송은 {'·'.join(REDIRECT_GRADES)} 만")
    if not letter_ok:
        R.append("공문 초안(letter_agency.md) 없음")
    if sent_today >= int(cfg.send.daily_limit):
        R.append(f"시험 발송 일일 한도 {cfg.send.daily_limit}건 도달")
    return R


def auto_policy(store: C.Store, cfg: _config.Config, findings: dict, *, transport_factory=make_transport,
                now: datetime | None = None) -> dict:
    """파이프라인 발송 단계.

    - 꺼짐: 점검만, 전송 수단을 만들지 않는다.
    - 시험 전환: 검토대기의 A·T·S 공문을 전환 주소로 보낸다(초안이 바뀌지 않으면 사건당 1회, 일일 한도).
      승인·상태 변화 없음. 실제 발송이었다면 막혔을 사유는 결과의 real_holds 에 남긴다(요약 메일용).
    - 실제: 조건을 모두 만족한 검토대기 건만 자동 승인 → 전송 → 송부. 자동 승인 뒤 전송에 실패한 건은 재시도.
    결과의 모든 항목에 real_holds(실제 자동 발송 보류 사유)를 붙인다."""
    now = now or datetime.now()
    try:
        redirect = bool(redirect_of(cfg))
    except SendError as e:
        return {"enabled": cfg.send.enabled is True, "redirect": True, "sent": [], "redirected": [], "held": [],
                "manual": [], "failed": [{"nid": "-", "reasons": [str(e)]}]}
    out = {"enabled": cfg.send.enabled is True, "redirect": redirect, "sent": [], "redirected": [], "held": [],
           "manual": [], "failed": [], "reconciled": C.reconcile_sends(store)}
    transport = None
    pend = sorted(store.list("검토대기"), key=lambda c: c.get("deadline") or "9999")
    retry = [] if redirect else [c for c in store.list("승인")
                                 if store.approved_by(c["nid"]) == C.AUTO_ACTOR and not store.was_sent(c["nid"])]
    for c in pend + retry:
        nid = c["nid"]
        v = findings.get(nid)
        ri = recipient_info(nid, v, cfg) if v else {"email": "", "auto_ok": False}
        to = ri["email"] if valid_email(ri.get("email", "")) else ""
        letter_ok = (letter.OUT / nid / "letter_agency.md").exists()
        real = hold_reasons(c, v, cfg, now=now, to=to, sent_today=store.sent_count_on(_today()), letter_ok=letter_ok,
                            redirect=False, rinfo=ri)
        if redirect:
            R = redirect_holds(c, v, cfg, letter_ok=letter_ok, sent_today=store.redirect_count_on(_today()))
        else:
            R = real
        item = {"nid": nid, "reasons": R, "real_holds": real}
        if R:
            text = "; ".join(R)
            if c.get("auto_hold") != text and not redirect:
                store.set(nid, auto_hold=text)
                if out["enabled"]:
                    store.note_event(nid, "자동 승인 보류", actor=C.AUTO_ACTOR, reason=text)
            only_manual = len(R) == 1 and "수동" in R[0]
            (out["manual"] if only_manual else out["held"]).append(item)
            continue
        if transport is None:
            try:
                transport = transport_factory(cfg)
            except Exception as e:  # noqa: BLE001 — 승인 전에 실패하므로 상태는 그대로
                out["failed"].append({**item, "reasons": [f"전송 준비 실패: {type(e).__name__}: {e}"]})
                break
        if redirect:
            r = deliver(store, nid, cfg, transport, actor=C.AUTO_ACTOR, finding=v, now=now, skip_same=True)
            bucket = {"redirected": "redirected", "already": "held", "limit": "held"}.get(r["result"], "failed")
            out[bucket].append({**item, "reasons": [r["detail"]]})
            continue
        vh = version_hold(c, cfg)  # 승인 전에 최신 차수·취소 확인(확인 못 하면 보류)
        if vh:
            store.set(nid, auto_hold=vh)
            out["held"].append({**item, "reasons": [vh]})
            continue
        if c["status"] == "검토대기":
            try:
                _approve_auto(store, nid, v, cfg, reason="정책 조건 충족(S-1)")
            except SendRejected as e:  # 초안 재생성 실패 — 승인·발송 안 함
                out["failed"].append({**item, "reasons": [str(e)]})
                continue
            except C.TransitionError as e:  # 그 사이 사람이 기각·보류함
                out["held"].append({**item, "reasons": [str(e)]})
                continue
        store.set(nid, auto_hold=None)
        r = deliver(store, nid, cfg, transport, actor=C.AUTO_ACTOR, finding=v, now=now)
        bucket = {"sent": "sent", "manual": "manual", "limit": "held", "already": "held"}.get(r["result"], "failed")
        out[bucket].append({**item, "reasons": [r["detail"]]})
    return out


def check_report(store: C.Store, cfg: _config.Config, findings: dict, *, cases: list | None = None,
                 now: datetime | None = None) -> list[dict]:
    """--check 와 실제 auto_policy 가 같은 판정을 쓰도록 한 곳에서 계산한다."""
    now = now or datetime.now()
    out = []
    for c in cases if cases is not None else store.list(("검토대기", "승인")):
        v = findings.get(c["nid"])
        ri = recipient_info(c["nid"], v, cfg) if v else {"email": "", "auto_ok": False, "why": "", "candidates": []}
        to = ri["email"] if valid_email(ri.get("email", "")) else ""
        lo = (letter.OUT / c["nid"] / "letter_agency.md").exists()
        real = hold_reasons(c, v, cfg, now=now, to=to, sent_today=store.sent_count_on(_today()), letter_ok=lo, rinfo=ri)
        rh = redirect_holds(c, v, cfg, letter_ok=lo, sent_today=store.redirect_count_on(_today()))
        out.append({"case": c, "finding": v, "rinfo": ri, "to": to, "real_holds": real,
                    "redirect_holds": rh, "redirect_ok": not rh})
    return out


# ---------------------------------------------------------------- 일일 요약 메일


def digest_to(cfg: _config.Config) -> str:
    """요약 메일 수신 주소: .env G2B_DIGEST_TO → 시험 수신 전환 주소. 둘 다 사용자 본인 주소(.env)."""
    d = (getattr(cfg.send, "digest_to", "") or "").strip() or (cfg.send.redirect_to or "").strip()
    return d if valid_email(d) else ""


def build_digest(cfg: _config.Config, subject: str, body: str, day: str) -> EmailMessage:
    msg = EmailMessage()
    sender = cfg.send.mail_from
    msg["From"] = f"나라장터 점검 <{sender}>" if sender else sender
    msg["To"] = digest_to(cfg)
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=True)
    domain = sender.split("@", 1)[1].rstrip(">") if "@" in sender else "localhost"
    msg["Message-ID"] = make_msgid(idstring=f"digest-{day}", domain=domain)
    msg["X-G2B-Kind"] = "digest"
    msg.set_content(body)
    return msg


def send_digest(store: C.Store, cfg: _config.Config, transport, subject: str, body: str, day: str) -> dict:
    """요약 메일 전송. 발송이 켜져 있고 시험 수신 전환 주소가 있을 때만. 같은 날 같은 내용은 한 번만."""
    if cfg.send.enabled is not True:
        return {"result": "off", "detail": "발송 꺼짐"}
    if not redirect_of(cfg):
        return {"result": "off", "detail": "시험 수신 전환 주소 없음 — 요약 메일 보내지 않음"}
    to = digest_to(cfg)
    if not to:
        return {"result": "off", "detail": "요약 메일 주소 없음"}
    key = f"digest-{day}"
    digest = hashlib.sha256((subject + body).encode()).hexdigest()
    if store.redirected_same(key, digest) or any(r["sha256"] == digest and r["status"] in ("sent", "unknown") for r in store.sends(key)):
        return {"result": "already", "detail": "같은 요약을 이미 보냄"}
    msg = build_digest(cfg, subject, body, day)
    sid = store.add_send(key, mode="digest", status="sending", recipient=to, message_id=msg["Message-ID"], sha256=digest)
    try:
        r = _guarded_send(cfg, transport, msg, idem=f"g2b-digest/{day}/{digest[:16]}")
    except Exception as e:  # noqa: BLE001
        return _send_outcome(store, sid, e)
    store.update_send(sid, status="sent", provider_id=r.get("id") or "")
    return {"result": "sent", "detail": "요약 메일 보냄", "message_id": msg["Message-ID"]}


# ---------------------------------------------------------------- 명령


def main(argv=None):
    ap = argparse.ArgumentParser(prog="g2b send", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--nid", nargs="+")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--dry-run", action="store_true", help="전송 없이 data/outbox/ 에 .eml")
    g.add_argument("--test-to", metavar="ADDR", help="지정 주소로만 시험 전송(상태 변화 없음)")
    g.add_argument("--check", action="store_true", help="자동 승인 조건 점검만")
    g.add_argument("--log", action="store_true", help="발송 기록")
    g.add_argument("--resolve", nargs=2, metavar=("ID", "sent|failed"), help="결과 불명 발송을 사람이 확인해 기록")
    ap.add_argument("--yes", action="store_true", help="전송 확인 질문 생략")
    ap.add_argument("--config", default=None)
    ap.add_argument("--db", default=None, help=argparse.SUPPRESS)
    a = ap.parse_args(argv)
    cfg = _config.load(a.config)
    findings = C._findings()
    redirect = redirect_of(cfg)
    if redirect and not (a.log or a.check):
        print(f"시험 수신 전환 중: 모든 발송은 {_config.mask('to', redirect)} 로만 갑니다(사건 상태 변화 없음).")
    with (C.Store(a.db) if a.db else C.open_store()) as s:
        if a.log:
            for r in s.sends(a.nid[0] if a.nid and len(a.nid) == 1 else None):
                print(f"{r['at']} {r['mode']:8} {r['status']:12} {r['nid']} → {_config.mask('to', r['recipient'] or '') or '-'} "
                      f"{r['message_id'] or ''} {mask_text(r['error'] or '')}")
            return
        if a.resolve:
            nid, outcome = a.resolve
            rows = [r for r in s.sends(nid) if r["mode"] == "smtp" and r["status"] == "unknown"]
            if not rows:
                raise SystemExit(f"{nid}: 결과 불명(unknown) 발송 기록이 없습니다.")
            if outcome == "failed":
                s.update_send(rows[-1]["id"], status="failed", error="사람 확인: 받지 않음 — 다시 보낼 수 있음")
                print(f"{nid}: 받지 않은 것으로 기록(다시 보낼 수 있음)")
            else:
                s.complete_send(rows[-1]["id"], nid, actor=f"human:{getpass.getuser()}", via=f"email:{rows[-1]['recipient']}",
                                note="사람 확인: 상대가 받음")
                print(f"{nid}: 받은 것으로 기록 → 송부")
            return
        if a.check:
            todo = [s.get(n) for n in a.nid] if a.nid else s.list(("검토대기", "승인"))
            for row in check_report(s, cfg, findings, cases=[c for c in todo if c]):
                c, v, ri, to = row["case"], row["finding"], row["rinfo"], row["to"]
                cur = (v or {}).get("grade", "-")
                print(f"{c['nid']} [{c['grade']}{'→' + cur if cur != c['grade'] else ''}] {C.label(c)} "
                      f"신뢰도 {(v or {}).get('confidence', '-')} 수신: {_config.mask('to', to) or '없음'}")
                print(f"   주소 근거: {mask_text(ri.get('why') or '-')}" + (" [자동 발송 가능 주소]" if ri.get("auto_ok") else ""))
                for cand in (ri.get("candidates") or [])[:3]:
                    if cand["email"] != to:
                        print(f"   후보: {_config.mask('to', cand['email'])} ({cand['role']}, {cand['domain_why']})")
                R = row["real_holds"]
                print("   실제 자동 승인: " + ("가능" if not R else "보류 — " + " / ".join(R)))
                if redirect:
                    print("   시험 전환 발송: " + ("대상" if row["redirect_ok"] else "보류 — " + " / ".join(row["redirect_holds"])))
            return
        if a.dry_run:
            todo = a.nid or [c["nid"] for c in s.list(("검토대기", "승인"))]
            for nid in todo:
                try:
                    print(write_eml(s, nid, cfg, finding=findings.get(nid)))
                except SendError as e:
                    print(f"{nid}: {e}")
            return
        if cfg.send.enabled is not True:
            raise SystemExit("send.enabled=false — 전송하지 않습니다. 미리보기는 --dry-run, 켜는 법은 README '발송'.")
        transport = make_transport(cfg)
        if a.test_to:
            if not a.nid or len(a.nid) != 1:
                raise SystemExit("--test-to 는 --nid 하나와 함께 쓴다.")
            r = send_test(s, a.nid[0], cfg, transport, a.test_to)
            print(f"test-sent {r['nid']} → {_config.mask('to', r['to'])} {r['message_id']}")
            return
        todo = a.nid or [c["nid"] for c in s.list("승인")]
        if not todo:
            print("보낼 사건이 없습니다(--nid 로 지정하거나 review 에서 승인).")
            return
        if not a.yes:
            if not sys.stdin.isatty():
                raise SystemExit("확인 입력을 받을 수 없습니다. --yes 를 붙이세요.")
            where = "시험 주소로" if redirect else "이메일로"
            if input(f"{len(todo)}건을 {where} 보냅니다 {todo} [y/N] ").strip().lower() not in ("y", "yes", "예"):
                print("취소했습니다.")
                return
        for nid in todo:
            r = deliver(s, nid, cfg, transport, actor=f"send:{getpass.getuser()}", finding=findings.get(nid))
            print(f"{r['result']:10} {nid} {r['detail']}")


if __name__ == "__main__":
    main()
