"""검토대기 사건 검토(승인 게이트) — 우선순위(추천 → 검토 → 참고, 마감 임박) 순.

  python -m g2b review                          # 대화형: 승인(a)·승인+발송(s)·기각(r)·보류(h)·다음(n)·끝(q)
  python -m g2b review --list                   # 검토대기 목록(우선순위 순)
  python -m g2b review --show <id>              # 한 건 상세
  python -m g2b review --approve <id> [--send] [--reason ...]   # --send: 자동 발송 가능한 주소면 바로 발송
  python -m g2b review --reject <id> --reason ...
  python -m g2b review --hold <id> [--reason ...]
  python -m g2b review --reject-stale [--yes]   # 지금 탐지 결과로는 후보가 아닌 검토대기 건 일괄 기각

승인하면 문서번호를 매기고(config.toml 규칙이 있을 때) 초안을 다시 만든다. 승인 뒤에는 `python -m g2b send --nid <id>` 로 이메일 발송(send.enabled=true 일 때)하거나,
사람이 직접 보낸 뒤 `python -m g2b cases sent <id>` 로 기록한다.
"""
from __future__ import annotations

import argparse
import getpass
import json
import sys
from datetime import date
from pathlib import Path

from . import cases as C
from . import config as _config
from . import letter


def _finding(nid: str, findings: dict | None = None) -> dict | None:
    f = findings if findings is not None else C._findings()
    return f.get(nid)


def confidence_lines(v: dict, indent: str = "") -> list[str]:
    """탐지 신뢰도·근거 신호·반대 신호(detect). 검토 화면·일일 요약 공용."""
    if not v or not v.get("confidence"):
        return [f"{indent}탐지 신뢰도: 없음(다시 scan 필요)"]
    L = [f"{indent}탐지 신뢰도: {v['confidence']} ({float(v.get('confidence_score') or 0):.2f})"]
    if v.get("reasons"):
        L.append(f"{indent}  근거 신호: " + " / ".join(map(str, v["reasons"]))[:300])
    if v.get("counter_signals"):
        L.append(f"{indent}  반대 신호: " + " / ".join(map(str, v["counter_signals"]))[:300])
    return L


def describe(c: dict, v: dict | None, p: dict | None = None) -> list[str]:
    from . import priority

    p = p or priority.compute(c, v)
    L = [f"■ {c['nid']}  [{c['grade']}]  {C.label(c)}" + (f"  ({c['kind']})" if c.get("kind") and c["kind"] != "공문" else ""),
         f"  우선순위: {p['level']} — {' / '.join(p['why'])}  ({priority.fmt_hours(p['hours_left'])})",
         f"  공고명: {c['title']}", f"  수요기관: {c['agency']}", f"  입찰 마감: {c.get('deadline') or '-'}"]
    L += [f"  판정 기준: {x}" for x in priority.policy_lines(p)]
    if c.get("kind") == "사전규격 의견":
        L.append(f"  의견 마감: {c.get('opinion_deadline') or '미상'} — 수동 등록 필요(opinion.txt 를 나라장터 의견란에)")
    if v:
        for h in letter._quotes(v)[:3]:
            L.append(f"  인용: [{h.get('source')}] {letter.hit_tag(h)} — {h.get('snippet', '')[:180]}")
        dq = letter._direct_quote(v)
        if dq:
            L.append(f"  직접생산: [{dq[0]}] {dq[1][:150]}")
        L += confidence_lines(v, indent="  ")
        inst = v.get("institution")
        if inst:
            L.append(f"  기관 판정: 공공={inst.get('public')} {inst.get('regime')} {inst.get('kind')} — {inst.get('reason')}")
        llm = v.get("llm")
        if llm:
            if llm.get("verdict"):
                L.append(f"  LLM 판정(참고): {llm.get('verdict')} / 신뢰도 {llm.get('confidence')}"
                         + (f" / 정당 사유: {', '.join(map(str, llm.get('legit_reasons') or []))}" if llm.get("legit_reasons") else "")
                         + ("" if llm.get("ok") else f" / 판정 버림: {llm.get('reason', '')}"))
                if llm.get("reasoning"):
                    L.append(f"    {str(llm['reasoning'])[:300]}")
            else:
                L.append("  LLM 판정(참고): " + json.dumps(llm, ensure_ascii=False)[:400])
        else:
            L.append("  LLM 판정: 없음")
    else:
        L.append("  (현재 탐지 결과에 이 공고가 없음 — 인용문은 초안 폴더에서 확인)")
    d = c.get("letter_dir") or str(letter.OUT / c["nid"])
    L.append(f"  초안: {d}/letter_agency.md · review.md · attachments/")
    if c.get("note"):
        L.append(f"  메모: {c['note']}")
    return L


def approved_document_hashes(nid: str, folder: Path | None = None) -> dict:
    """승인 시점의 공문·신고서·의견·검토 메모 해시(대시보드 DRAFTS 와 같은 목록). 링크·폴더는 넣지 않는다."""
    import hashlib

    from .dashboard import DRAFTS

    d = folder or (letter.OUT / nid)
    return {name: hashlib.sha256((d / name).read_bytes()).hexdigest() for name in sorted(DRAFTS)
            if (d / name).is_file() and not (d / name).is_symlink()}


def approve(store: C.Store, nid: str, *, reviewer: str, reason: str = "", cfg: _config.Config | None = None,
            findings: dict | None = None, stamp: bool = True) -> dict:
    """stamp: 승인한 문서 전체의 해시를 '승인 문서 확인' 이력으로 남긴다. 대시보드는 자체 검사 뒤 직접 남기므로 False.
    이 기록이 있어야 CLI 로 승인한 사건(사전규격 의견처럼 기관 공문이 없는 사건 포함)도 대시보드에서 송부 기록을 남길 수 있다."""
    cfg = cfg if cfg is not None else _config.load()
    c = store.get(nid)
    if not c:
        raise C.TransitionError(f"{nid}: 사건이 없습니다.")
    if c["status"] != "검토대기":
        raise C.TransitionError(f"{nid}: 검토대기 건만 승인할 수 있습니다(현재 '{C.label(c)}').")
    docno = c.get("docno") or ""
    if not docno and cfg.letter.docno_format:
        docno = cfg.docno(store.next_docno_seq(date.today().year), nid)
    v = _finding(nid, findings)
    from . import scope

    if c.get("scope_excluded") or not scope.included(v):
        raise C.TransitionError(scope.OUTSIDE)
    if v and v.get("grade") in letter.TYPE_BY_GRADE and c.get("kind") != "사전규격 의견":
        try:  # 문서번호·회신 기한과 현재 근거를 넣는다. 실패한 초안은 승인하지 않는다.
            p = letter.write_letters(nid, v, letter.targets_for(v.get("grade"), cfg), cfg, docno=docno)
            store.set(nid, letter_dir=p["dir"])
            C.sync_draft_evidence(store, nid, Path(p["dir"]))
        except Exception as e:  # noqa: BLE001
            raise C.TransitionError(f"초안 재생성 실패: {type(e).__name__}: {e} — 검토대기를 유지합니다.") from e
    from .send import letter_sha

    # 승인한 초안의 해시를 남긴다 — 발송 직전에 대조해 승인 뒤 바뀐 초안은 보내지 않는다
    store.approve(nid, reviewer=reviewer, reason=reason, docno=docno, letter_sha=letter_sha(nid))
    if stamp:
        files = approved_document_hashes(nid)
        if files:
            with store.db:
                store._hist(nid, "승인", "승인", "승인 문서 확인", f"review:{reviewer}",
                            "승인한 공문·검토 자료의 내용을 기록했습니다.", detail={"files": files})
    return store.get(nid)


def reject_stale(store: C.Store, *, reviewer: str, yes: bool = False, findings: dict | None = None) -> int:
    """규칙이 바뀌어 지금은 후보가 아닌 검토대기 사건을 기각(사유: 현재 등급·제외 사유)."""
    from .pipeline import stale_pending

    f = findings if findings is not None else C._findings()
    stale = stale_pending(store, f)
    if not stale:
        print("더 이상 후보가 아닌 검토대기 건이 없습니다.")
        return 0
    for x in stale:
        print(f"  {x['nid']}: 등록 당시 {x['was']} → 현재 {x['now']} {x['why'][:100]}")
    if not yes:
        if not sys.stdin.isatty():
            raise SystemExit("확인 입력을 받을 수 없습니다. --yes 를 붙이세요.")
        if input(f"{len(stale)}건을 기각합니다 [y/N] ").strip().lower() not in ("y", "yes", "예"):
            print("취소했습니다.")
            return 0
    for x in stale:
        store.reject(x["nid"], reviewer=reviewer,
                     reason=f"더 이상 후보 아님: 등록 당시 {x['was']} → 현재 {x['now']}" + (f" ({x['why'][:150]})" if x["why"] else ""))
    return len(stale)


def send_options(store: C.Store, nid: str, cfg: _config.Config, findings: dict) -> dict:
    """승인 화면에서 보여 줄 발송 선택지: {can_send, redirect, to, why, manual: [안내 줄]}"""
    from . import send

    c = store.get(nid) or {}
    v = (findings or {}).get(nid)
    out = {"can_send": False, "redirect": "", "to": "", "why": "", "manual": []}
    if c.get("kind") == "사전규격 의견":
        out["manual"] = [f"사전규격 의견은 이메일로 보내지 않는다: data/letters/{nid}/opinion.txt 를 나라장터 사전규격 의견란에 붙여 넣은 뒤",
                         f"  python -m g2b cases sent {nid} --via \"나라장터 사전규격 의견\""]
        return out
    try:
        out["redirect"] = send.redirect_of(cfg)
    except send.SendError as e:
        out["manual"] = [f"발송 불가: {e}"]
        return out
    ri = send.recipient_info(nid, v, cfg)
    out["to"], out["why"] = ri.get("email") or "", ri.get("why") or ""
    enabled = cfg.send.enabled is True and not send.channel_missing(cfg)
    if enabled and (out["redirect"] or ri.get("auto_ok")):
        out["can_send"] = True
    sme = (v or {}).get("grade") == "M"
    if not out["can_send"] or sme:
        if sme:
            out["manual"].append(f"M 건은 지방중소벤처기업청 신고용 공문이 기본: data/letters/{nid}/letter_sme.md — 관할 지방중기청에 문서24 등으로 접수")
        elif not enabled:
            out["manual"].append("이메일 발송이 꺼져 있거나 설정이 빠짐(config.toml [send] enabled·.env) — 아래 방법으로 직접 보낸다")
        if out["to"] and not ri.get("auto_ok"):
            out["manual"].append(f"찾은 주소 {_config.mask('to', out['to'])}: {out['why'][:120]} — 확인했다면 python -m g2b send --nid {nid}")
        elif not out["to"]:
            out["manual"].append("수신 이메일 없음 — 문서24(docu.gov.kr)·국민신문고·팩스 등으로 접수")
        out["manual"].append(f"접수한 뒤: python -m g2b cases sent {nid} --via 문서24")
    return out


def approve_and_maybe_send(store: C.Store, nid: str, *, reviewer: str, cfg: _config.Config, findings: dict,
                           send_now: bool, reason: str = "", transport=None) -> list[str]:
    """승인 한 번으로: 승인 → (선택) 바로 발송 또는 수동 접수 안내. 출력할 줄을 돌려준다."""
    from . import send

    opts = send_options(store, nid, cfg, findings)
    c2 = approve(store, nid, reviewer=reviewer, reason=reason, cfg=cfg, findings=findings)
    L = [f"  → 승인. 문서번호 {c2.get('docno') or '(빈칸)'}"]
    if getattr(cfg.letter, "route", "report") == "report" and not send_now:
        folder = c2.get("letter_dir") or f"data/letters/{nid}"
        L += [f"  다음(신고 경로): ① 조달청 신고센터(자체조달 불법사항, 본인인증)에 {folder}/report_pps.txt 내용을 붙여 넣고 "
              "letter_pps.docx·근거 파일 첨부",
              f"     ② 신고 후 기록: python -m g2b cases sent {nid} --via 조달청신고 --yes"]
        if c2.get("grade") == "M":
            L.append("     ③ M 건은 월요일 지방중기청 묶음 신고서에 자동 포함(python -m g2b sme-batch --list)")
        L.append(f"     (기관에 직접 보내려면 python -m g2b send --nid {nid} 또는 letter_agency.docx 를 문서24로)")
        return L
    if send_now and opts["can_send"]:
        if opts["redirect"]:
            L.append(f"  ※ 시험 수신 전환 중: 실제로는 {_config.mask('to', opts['redirect'])} 로만 가고 사건 상태는 '승인' 그대로입니다.")
        r = send.deliver(store, nid, cfg, transport or send.make_transport(cfg), actor=f"send:{reviewer}",
                         finding=(findings or {}).get(nid))
        L.append(f"  → 발송 {r['result']}: {send.mask_text(r['detail'])}")
        return L
    if send_now and not opts["can_send"]:
        L.append("  → 바로 보낼 수 없습니다(자동 발송 가능한 주소가 아니거나 발송이 꺼짐).")
    L += ["  " + x for x in opts["manual"]] if opts["manual"] else (
        [f"  보내려면: python -m g2b send --nid {nid}"] if opts["can_send"] else [])
    return L


def interactive(store: C.Store, reviewer: str, cfg: _config.Config):
    from . import priority

    f = C._findings()
    ranked = priority.rank(store, f, statuses=("검토대기",))
    if not ranked:
        print("검토대기 건이 없습니다.")
        return
    n_rec = sum(1 for r in ranked if r["p"]["level"] == "추천")
    print(f"검토대기 {len(ranked)}건(추천 {n_rec}건 먼저). a=승인  s=승인+발송  r=기각  h=보류  n=다음  q=끝\n")
    for row in ranked:
        c = row["case"]
        print("\n".join(describe(c, f.get(c["nid"]), row["p"])))
        opts = send_options(store, c["nid"], cfg, f)
        if opts["can_send"]:
            print(f"  s 를 고르면 바로 보냅니다 → {_config.mask('to', opts['redirect'] or opts['to'])}"
                  + (" (시험 수신 전환: 상태는 승인 그대로)" if opts["redirect"] else ""))
        while True:
            try:
                ans = input("  선택 [a/s/r/h/n/q]: ").strip().lower()
            except EOFError:
                print()
                return
            if ans == "q":
                return
            if ans in ("n", ""):
                break
            if ans in ("a", "s"):
                if ans == "s" and not opts["can_send"]:
                    print("  바로 보낼 수 없는 건입니다 — a 로 승인만 하고 안내를 따르세요.")
                    continue
                why = input("  승인 메모(선택): ").strip()
                for line in approve_and_maybe_send(store, c["nid"], reviewer=reviewer, cfg=cfg, findings=f,
                                                   send_now=(ans == "s"), reason=why):
                    print(line)
                break
            if ans == "r":
                why = input("  기각 사유(필수): ").strip()
                if not why:
                    print("  사유가 없어 기각하지 않았습니다.")
                    continue
                store.reject(c["nid"], reviewer=reviewer, reason=why)
                print("  → 기각")
                break
            if ans == "h":
                why = input("  보류 메모(선택): ").strip()
                store.hold(c["nid"], reviewer=reviewer, reason=why)
                print("  → 보류(검토대기 유지)")
                break
            print("  a, s, r, h, n, q 중 하나를 입력하세요.")
        print()


def main(argv=None):
    ap = argparse.ArgumentParser(prog="g2b review", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--list", action="store_true")
    g.add_argument("--show", metavar="ID")
    g.add_argument("--approve", metavar="ID")
    g.add_argument("--reject", metavar="ID")
    g.add_argument("--hold", metavar="ID")
    g.add_argument("--unhold", metavar="ID", help="사람 보류 해제(자동 처리 대상으로 되돌림)")
    g.add_argument("--reject-stale", action="store_true", help="지금 탐지 결과로는 후보가 아닌 검토대기 건을 일괄 기각")
    ap.add_argument("--yes", action="store_true", help="--reject-stale 확인 질문 생략")
    ap.add_argument("--send", action="store_true", help="--approve 와 함께: 자동 발송 가능한 주소면 바로 발송")
    ap.add_argument("--reason", default="")
    ap.add_argument("--reviewer", default=None, help="기본: 현재 사용자 이름")
    ap.add_argument("--config", default=None)
    a = ap.parse_args(argv)
    reviewer = a.reviewer or getpass.getuser()
    cfg = _config.load(a.config)
    with C.open_store() as s:
        try:
            if a.list:
                from . import priority

                ranked = priority.rank(s, C._findings(), statuses=("검토대기",))
                for r in ranked:
                    c, p = r["case"], r["p"]
                    pn = (p.get("policy") or {}).get("nos") or []
                    print(f"{p['level']} {c['grade'] or '':2} {c['nid']} | {(c['title'] or '')[:40]} | {(c['agency'] or '')[:20]} | "
                          f"{priority.fmt_hours(p['hours_left'])} | " + (f"[기준 {','.join(map(str, pn))}] " if pn else "")
                          + f"{' / '.join(p['why'])[:80]}")
                cnt = {lv: sum(1 for r in ranked if r["p"]["level"] == lv) for lv in priority.LEVELS}
                print(f"검토대기 {len(ranked)}건 — " + " / ".join(f"{k} {v}" for k, v in cnt.items()))
            elif a.show:
                c = s.get(a.show)
                if not c:
                    raise SystemExit(f"{a.show}: 사건이 없습니다.")
                print("\n".join(describe(c, _finding(a.show))))
            elif a.approve:
                print(a.approve)
                for line in approve_and_maybe_send(s, a.approve, reviewer=reviewer, cfg=cfg, findings=C._findings(),
                                                   send_now=a.send, reason=a.reason):
                    print(line)
            elif a.reject:
                s.reject(a.reject, reviewer=reviewer, reason=a.reason)
                print(f"{a.reject} 기각: {a.reason}")
            elif a.reject_stale:
                n = reject_stale(s, reviewer=reviewer, yes=a.yes)
                print(f"기각 {n}건")
            elif a.unhold:
                s.unhold(a.unhold, reviewer=reviewer, reason=a.reason)
                print(f"{a.unhold} 보류 해제")
            elif a.hold:
                s.hold(a.hold, reviewer=reviewer, reason=a.reason)
                print(f"{a.hold} 보류")
            else:
                if not sys.stdin.isatty():
                    raise SystemExit("대화형 검토는 터미널에서 실행하세요(비대화형: --list / --approve / --reject / --hold).")
                interactive(s, reviewer, cfg)
        except C.TransitionError as e:
            raise SystemExit(f"오류: {e}")


if __name__ == "__main__":
    main()
