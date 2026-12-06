"""사건 대장의 확인 이력·회신·다음 조치를 CLI와 일일 보고에 표시한다."""
from __future__ import annotations

import json
from datetime import datetime, timedelta

from . import cases as C


def rows(store: C.Store, *, now: datetime | None = None, reply_days: int = 14) -> list[dict]:
    now = now or datetime.now()
    out = []
    for c in store.list():
        if c["status"] not in (*C.ACTIVE, "종결") and not c.get("last_check"):
            continue
        checks = store.checks(c["nid"])
        check = checks[-1] if checks else {}
        diff = json.loads(check["diff"]) if check.get("diff") else None
        hist = store.history(c["nid"])
        replies = [h for h in hist if h["action"] == "회신 기록"]
        reminders = [h["action"] for h in hist if (h["action"] or "").startswith("리마인드")]
        filed = [h["reason"] for h in hist if h["action"] == "공식 접수 기록"]
        via = c.get("sent_via") or ""
        if via and not via.startswith("email:"):
            filed = [via] + filed  # 직접 송부(문서24·우편 등)로 기록한 경우
        email_only = bool(via.startswith("email:") and not filed)
        sent = C.parse_dt(c.get("sent_at"))
        written_due = C.parse_dt(c.get("reply_due"))
        due = (written_due + timedelta(days=1, microseconds=-1) if written_due else
               sent + timedelta(days=reply_days) if sent and reply_days > 0 else None)
        overdue = bool(due and now > due and not replies and c["status"] in C.ACTIVE)
        verdict = c.get("last_verdict") or "아직 확인하지 않음"
        if c["status"] == "종결":
            action = f"종결 기록 보관({c.get('outcome') or '-'})"
        elif c.get("check_error") or verdict.startswith("확인불가"):
            action = "조회·첨부 오류 확인 후 재확인"
        elif verdict.startswith("정정 추정"):
            action = "변경 전후 원문 대조 후 시정 여부 확정"
        elif "문구 유지" in verdict:
            action = "문제 문구 유지 — 기관 회신 확인 및 추가 시정 요청 검토"
        elif email_only and c["status"] in C.ACTIVE:
            action = f"이메일만 보냄 — 문서24로 공식 송부 후 `cases filed {c['nid']} --via 문서24 --ref 접수번호`"
        elif reminders and reminders[-1].endswith("초안(수동 송부 필요)"):
            action = f"{reminders[-1].split(' 초안')[0]} 초안을 직접 보내고 `cases remind-sent {c['nid']} --via …`"
        elif overdue:
            action = "회신 기한 경과 — 기관 회신 확인"
        elif c["status"] not in C.ACTIVE:
            action = "송부 전 확인 — 최신 공고로 공문 검토"
        else:
            action = "정정·취소 공고 및 기관 회신 계속 확인"
        out.append({"nid": c["nid"], "title": c.get("title") or "", "agency": c.get("agency") or "",
                    "status": C.label(c), "latest_nid": c.get("latest_nid") or "", "deadline": c.get("deadline") or "",
                    "sent_at": c.get("sent_at") or "", "sent_via": c.get("sent_via") or "",
                    "checked_at": c.get("last_check") or "", "verdict": verdict, "error": c.get("check_error") or "",
                    "reply_due": due.strftime("%Y-%m-%d") if due else "", "reply_overdue": overdue,
                    "reply": replies[-1]["reason"] if replies else "", "reply_count": len(replies),
                    "reminders": reminders, "filed": filed, "email_only": email_only,
                    "diff": C.format_diff(diff), "action": action,
                    "cmd": f"python -m g2b cases show {c['nid']}"})
    out.sort(key=lambda r: (r["status"].startswith("종결"), not bool(r["error"] or r["reply_overdue"] or "정정 추정" in r["verdict"]),
                             r["checked_at"], r["nid"]))
    return out


def markdown(items: list[dict]) -> list[str]:
    lines = ["", f"## 시정 모니터링 {len(items)}건", ""]
    if not items:
        return lines + ["송부 기록 후 매일 최신 공고와 대조합니다. 직접 보냈다면 `python -m g2b cases sent <공고번호-차수> --via 문서24`로 기록하세요."]
    for r in items:
        lines += [f"### {r['nid']} · {r['title']}", "", f"- 상태: {r['status']} / 최근 판정: {r['verdict']}",
                  f"- 송부: {r['sent_at'] or '송부 전'} {r['sent_via']} / 마지막 확인: {r['checked_at'] or '없음'}",
                  f"- 최신 차수: {r['latest_nid'] or '미확인'} / 입찰 마감: {r['deadline'] or '미상'}",
                  f"- 다음 조치: {r['action']}"]
        if r["error"]:
            lines.append(f"- 확인 오류: {r['error']}")
        if r["reply_due"]:
            lines.append(f"- 회신 확인 예정일: {r['reply_due']}" + (" (기한 경과)" if r["reply_overdue"] else ""))
        if r["reply"]:
            lines.append(f"- 최근 회신: {r['reply']}")
        lines.append(f"- 공식 접수: {' / '.join(r['filed']) if r.get('filed') else '기록 없음'}")
        if r.get("reminders"):
            lines.append(f"- 재요청: {' → '.join(r['reminders'])}")
        lines += [f"  {line}" for line in r["diff"]]
        lines += [f"- 이력·근거: `{r['cmd']}`", ""]
    return lines
