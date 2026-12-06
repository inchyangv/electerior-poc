"""송부 뒤 후속 조치: 시정되지 않은 사건에 재요청(리마인드) 공문을 만들고 보낸다.

흐름: 송부 → 수정 확인(cases.verify, 매일) → 미수정이 이어지면 재요청 1차·2차 → 시정이 분명하면 자동 종결(cases.check_case)
→ 마감까지 미수정이면 '미수정 마감' 종결.

재요청 조건(모두):
- 사건이 송부·확인중이고 범위 안, 사전규격 의견이 아님
- 마지막 수정 확인이 '미수정' 또는 '문구 유지'이고, 그 확인이 최근(2일 안)이다
- 기관 회신이 기록되지 않았다(follow.skip_if_reply)
- 입찰 마감까지 follow.remind_min_hours 넘게 남았다(마감 임박이면 지방중기청 신고 검토로 표시만)
- 마지막 송부·재요청 뒤 follow.remind_after_days(1차)·remind_interval_days(2차~)가 지났고 remind_max 미만

보내는 방법: 발송이 켜져 있고 처음 공문을 이메일로 보냈으면 같은 주소로 보낸다(시험 전환 중이면 전환 주소로만).
그 밖에는 data/letters/<id>/reminder_<n>.md·.docx 초안만 만들고 '수동 송부 필요'로 표시한다.
사람이 직접 보냈으면 `python -m g2b cases remind-sent <id> --via 문서24` 로 기록한다.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta
from pathlib import Path

from . import cases as C

DELIVERED = re.compile(r"^리마인드 (\d+)차 (?:발송|송부 기록)$")
TEST_SENT = re.compile(r"^리마인드 (\d+)차 시험 발송$")
DRAFTED = re.compile(r"^리마인드 (\d+)차 초안\(수동 송부 필요\)$")
NOT_FIXED = ("미수정", "정정됨(문구 유지)")
FRESH_DAYS = 2
REPORT_WAIT_DAYS = 10  # 조달청 자체조달 불법사항 신고: 법령 위반이면 10일 안에 시정 요구(신고센터 안내)


def _fmt(d: datetime) -> str:
    return f"{d.year}. {d.month}. {d.day}."


def events(store: C.Store, nid: str) -> dict:
    """{"delivered": [(n, at)], "test": [(n, at)], "drafted": [(n, at)], "replies": int}"""
    out = {"delivered": [], "test": [], "drafted": [], "replies": 0}
    for h in store.history(nid):
        a = h.get("action") or ""
        for key, pat in (("delivered", DELIVERED), ("test", TEST_SENT), ("drafted", DRAFTED)):
            m = pat.match(a)
            if m:
                out[key].append((int(m.group(1)), h["at"]))
        if a == "회신 기록":
            out["replies"] += 1
    return out


def plan(store: C.Store, cfg, *, now: datetime | None = None, test_mode: bool = False) -> dict:
    """재요청 대상과 건너뛴 사유. 네트워크·파일 쓰기 없음.
    반환 {"due": [{nid, n, last}], "manual_pending": [{nid, n}], "skipped": [{nid, why}], "near_deadline": [...]}"""
    now = now or datetime.now()
    f = cfg.follow
    out = {"due": [], "manual_pending": [], "skipped": [], "near_deadline": [], "escalate": []}
    if not f.remind:
        return out
    for c in store.list(C.ACTIVE):
        nid = c["nid"]
        if c.get("scope_excluded") or c.get("kind") == "사전규격 의견":
            continue
        verdict = c.get("last_verdict") or ""
        if not verdict.startswith(NOT_FIXED):
            if verdict:
                out["skipped"].append({"nid": nid, "why": f"최근 확인 '{verdict[:30]}' — 재요청 대상 아님"})
            continue
        checked = C.parse_dt(c.get("last_check"))
        if not checked or now - checked > timedelta(days=FRESH_DAYS):
            out["skipped"].append({"nid": nid, "why": "최근 수정 확인 없음 — 확인 뒤 재요청"})
            continue
        ev = events(store, nid)
        via = " ".join([c.get("sent_via") or ""] + [h["reason"] or "" for h in store.history(nid) if h["action"] in ("공식 접수 기록", "지방중기청 일괄 신고 송부")])
        if re.search(r"조달청|중기청|신고", via) and not via.startswith("email:"):
            # 신고 건: 기관에 재요청하지 않는다. 조달청은 10일 안에 시정 요구 — 그 뒤에도 미수정이면 다음 단계
            sent = C.parse_dt(c.get("sent_at"))
            if sent and now - sent >= timedelta(days=REPORT_WAIT_DAYS):
                out["escalate"].append({"nid": nid, "why": f"신고 {REPORT_WAIT_DAYS}일 경과·미수정 — 신고센터 처리 결과 조회"
                                        " → 국민신문고 고충민원" + (" · 지방중기청 신고 여부 확인" if c.get("grade") == "M" else "")})
            continue
        if ev["replies"] and f.skip_if_reply:
            out["skipped"].append({"nid": nid, "why": "기관 회신 기록 있음 — 사람이 판단"})
            continue
        dl = C.parse_dt(c.get("deadline"))
        if dl and (dl - now).total_seconds() / 3600 < float(f.remind_min_hours):
            out["near_deadline"].append({"nid": nid, "deadline": c.get("deadline"),
                                         "why": "입찰 마감 임박 — 재요청 대신 지방중기청 신고(--to sme)·이의신청 검토"})
            continue
        done = ev["test"] if test_mode else ev["delivered"]
        n = len(done) + 1
        if n > int(f.remind_max):
            out["skipped"].append({"nid": nid, "why": f"재요청 {f.remind_max}회 모두 함 — 국민신문고 고충민원·소극행정 신고(M이면 지방중기청 신고) 검토"})
            continue
        drafted_open = [x for x in ev["drafted"] if x[0] == n]
        if drafted_open and not test_mode:
            out["manual_pending"].append({"nid": nid, "n": n, "drafted_at": drafted_open[-1][1]})
            continue
        last = max([C.parse_dt(at) for _, at in done] + [C.parse_dt(c.get("sent_at"))], key=lambda d: d or datetime.min)
        wait = int(f.remind_after_days if n == 1 else f.remind_interval_days)
        if not last:
            out["skipped"].append({"nid": nid, "why": "송부 일시 없음"})
            continue
        if now - last < timedelta(days=wait):
            out["skipped"].append({"nid": nid, "why": f"{n}차 재요청은 {(last + timedelta(days=wait)):%Y-%m-%d} 이후"})
            continue
        out["due"].append({"nid": nid, "n": n, "last": last.strftime("%Y-%m-%d %H:%M")})
    return out


def write_reminder(store: C.Store, c: dict, n: int, cfg, *, now: datetime | None = None) -> Path:
    """당초 공문(letter_agency.md)의 두문·결문을 그대로 쓰고 본문만 재요청으로 바꾼 초안. reminder_<n>.md·.docx"""
    from . import letter

    now = now or datetime.now()
    folder = Path(c.get("letter_dir") or (letter.OUT / c["nid"]))
    src = (folder / "letter_agency.md").read_text()
    lines = src.splitlines()
    ti = next(i for i, x in enumerate(lines) if x.startswith("제목"))
    end = next(i for i, x in enumerate(lines) if x.rstrip().endswith("끝."))
    title = re.sub(r"^제목\s+", "", lines[ti]).strip()
    rule = lines[ti + 1] if ti + 1 < len(lines) and set(lines[ti + 1].strip()) <= set("─━-") else letter.RULE
    tail = lines[end + 1:]
    sent = C.parse_dt(c.get("sent_at")) or now
    docno = c.get("docno") or ""
    no, order = c["nid"].rsplit("-", 1)
    latest = c.get("latest_nid") or c["nid"]
    lorder = latest.rsplit("-", 1)[1]
    days = int(getattr(cfg.letter, "reply_days", 0) or 0) or 7
    due = now + timedelta(days=min(days, 7))
    dl = C.parse_dt(c.get("deadline"))
    if dl and dl - timedelta(days=1) < due:
        due = max(now, dl - timedelta(days=1))
    rel = f"{docno}({_fmt(sent)})" if docno else f"{_fmt(sent)} 송부 공문"
    body = [
        f"제목  [재요청{'' if n == 1 else f' {n}차'}] {title}",
        rule,
        f"1. 관련: {rel} 「{title}」",
        f"2. 위 문서로 시정을 요청한 귀 기관의 입찰공고(공고번호 {no}, 차수 {order})를 {_fmt(now)} 다시 확인한 결과, "
        f"최신 공고(차수 {lorder})에서도 요청한 사항이 시정되지 않았고 회신도 받지 못하였습니다.",
        "3. 입찰 마감" + (f"({dl:%Y. %-m. %-d. %H:%M})" if dl else "") + " 전에 정정공고하여 주시거나, "
        f"정정하지 않는 사유를 {_fmt(due)}까지 회신하여 주시기 바랍니다.",
        "4. 시정되지 않으면 「중소기업제품 구매촉진 및 판로지원에 관한 법률」 제21조에 따른 관할 지방중소벤처기업청 신고 등 "
        "후속 절차를 검토하게 됨을 알려드립니다." if c.get("grade") == "M" else
        "4. 시정되지 않으면 관계 법령에 따른 이의신청 또는 조달청 신고 등 후속 절차를 검토하게 됨을 알려드립니다.",
        "붙임  당초 공문 사본 1부.  끝.",
    ]
    tail = [re.sub(r"\(\d{4}\. \d{1,2}\. \d{1,2}\.\)", f"({_fmt(now)})", x) if x.startswith("시행") else x for x in tail]
    text = "\n".join(lines[:ti] + body + tail) + "\n"
    md = folder / f"reminder_{n}.md"
    md.write_text(text)
    letter.write_docx(text, folder / f"reminder_{n}.docx")
    store.set(c["nid"], reply_due=due.strftime("%Y-%m-%d"))
    return md


def _original_recipient(store: C.Store, nid: str) -> str:
    rows = [r for r in store.sends(nid) if r["mode"] == "smtp" and r["status"] == "sent" and r.get("recipient")]
    return rows[-1]["recipient"] if rows else ""


def run(store: C.Store, cfg, *, transport_factory=None, now: datetime | None = None, send_ok: bool = True) -> dict:
    """재요청 대상마다 초안을 만들고, 보낼 수 있으면 보낸다. send_ok=False(--no-send)면 초안만."""
    from . import send as S

    now = now or datetime.now()
    redirect = ""
    if send_ok and cfg.send.enabled is True:
        try:
            redirect = S.redirect_of(cfg)
        except S.SendError as e:
            return {"_status": "실패", "_message": f"발송 설정 오류: {e}", "sent": [], "manual": [], "failed": []}
    p = plan(store, cfg, now=now, test_mode=bool(redirect))
    res = {"sent": [], "test": [], "manual": [], "failed": [], **p}
    transport = None
    for item in p["due"]:
        nid, n = item["nid"], item["n"]
        c = store.get(nid)
        try:
            md = write_reminder(store, c, n, cfg, now=now)
        except (OSError, StopIteration, ValueError) as e:
            res["failed"].append({"nid": nid, "n": n, "detail": f"초안 실패: {type(e).__name__}: {e}"})
            continue
        to = _original_recipient(store, nid)
        can_send = send_ok and cfg.send.enabled is True and (redirect or (to and not cfg.sender_missing()))
        if not can_send:
            store.note_event(nid, f"리마인드 {n}차 초안(수동 송부 필요)", actor="follow",
                             reason=f"{md.name} — " + ("발송 꺼짐" if cfg.send.enabled is not True or not send_ok
                                                     else "처음 공문을 이메일로 보내지 않음"))
            res["manual"].append({"nid": nid, "n": n, "draft": str(md)})
            continue
        sid = None
        try:
            transport = transport or (transport_factory or S.make_transport)(cfg)
            msg, digest, _ = S.build_message(nid, cfg, to, folder=md.parent, md_name=md.name,
                                             docx_name=md.with_suffix(".docx").name, extra=("letter_agency.docx",),
                                             evidence_files=False)
            sid = store.reserve_send(nid, mode="redirect" if redirect else "remind", day=S._today(),
                                     limit=int(cfg.send.daily_limit), recipient=redirect or to,
                                     message_id=msg["Message-ID"], sha256=digest, error=f"리마인드 {n}차")
            r = S._guarded_send(cfg, transport, msg, idem=f"g2b-remind/{nid}/{n}" + (f"/{digest[:12]}" if redirect else ""))
        except C.SendReserved as e:
            res["failed"].append({"nid": nid, "n": n, "detail": f"한도: {e}"})
            continue
        except Exception as e:  # noqa: BLE001 — 한 건 실패가 나머지를 막지 않게
            if sid is not None:
                S._send_outcome(store, sid, e)
            res["failed"].append({"nid": nid, "n": n, "detail": f"{type(e).__name__}: {e}"})
            continue
        store.update_send(sid, status="sent", error=f"리마인드 {n}차", provider_id=r.get("id") or "")
        if redirect:
            store.note_event(nid, f"리마인드 {n}차 시험 발송", actor="follow", reason=f"시험 주소로만 — {md.name}")
            res["test"].append({"nid": nid, "n": n})
        else:
            store.note_event(nid, f"리마인드 {n}차 발송", actor="follow", reason=f"{md.name} → {to}")
            res["sent"].append({"nid": nid, "n": n})
    msg = (f"재요청 발송 {len(res['sent'])}건, 시험 발송 {len(res['test'])}건, 수동 송부 필요 {len(res['manual'])}건"
           f"(밀린 초안 {len(p['manual_pending'])}건), 마감 임박 {len(p['near_deadline'])}건, 신고 후속 {len(p['escalate'])}건, 실패 {len(res['failed'])}건")
    res["_status"] = "부분 실패" if res["failed"] else "성공"
    res["_message"] = msg
    return res


def mark_sent(store: C.Store, nid: str, *, actor: str, via: str = "") -> int:
    """사람이 직접 보낸 재요청 기록. 가장 최근의 미송부 초안 차수를 송부로 적는다."""
    c = store.get(nid)
    if not c or c["status"] not in C.ACTIVE:
        raise C.TransitionError(f"{nid}: 송부·확인중 사건만 재요청 송부를 기록할 수 있습니다.")
    ev = events(store, nid)
    sent = {n for n, _ in ev["delivered"]}
    open_ = [n for n, _ in ev["drafted"] if n not in sent]
    if not open_:
        raise C.TransitionError(f"{nid}: 보내지 않은 재요청 초안이 없습니다.")
    n = max(open_)
    store.note_event(nid, f"리마인드 {n}차 송부 기록", actor=actor, reason=via or "경로 미기재")
    return n


def markdown(res: dict) -> list[str]:
    """일일 요약용."""
    if not res:
        return []
    L = ["", "## 재요청(리마인드)", ""]
    for k, head in (("sent", "보냄"), ("test", "시험 주소로 보냄"), ("manual", "초안 — 직접 보내고 `cases remind-sent <id> --via …`")):
        for x in res.get(k) or []:
            L.append(f"- {head}: {x['nid']} {x['n']}차" + (f" → `{x['draft']}`" if x.get("draft") else ""))
    for x in res.get("manual_pending") or []:
        L.append(f"- 아직 안 보낸 초안: {x['nid']} {x['n']}차(초안 {x['drafted_at']}) — `data/letters/{x['nid']}/reminder_{x['n']}.md`")
    for x in res.get("near_deadline") or []:
        L.append(f"- 마감 임박 미수정: {x['nid']}(마감 {x['deadline']}) — {x['why']}")
    for x in res.get("escalate") or []:
        L.append(f"- 신고 후속: {x['nid']} — {x['why']}")
    for x in res.get("failed") or []:
        L.append(f"- 실패: {x['nid']} {x['n']}차 — {x['detail']}")
    if len(L) == 3:
        L.append("- 오늘 재요청할 사건 없음")
    return L
