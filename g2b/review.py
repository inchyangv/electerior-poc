"""검토대기 사건 검토(승인 게이트).

  python -m g2b review                          # 대화형: 한 건씩 보여주고 승인(a)·기각(r)·보류(h)·건너뜀(s)·끝(q)
  python -m g2b review --list                   # 검토대기 목록만
  python -m g2b review --show <id>              # 한 건 상세
  python -m g2b review --approve <id> [--reason ...]
  python -m g2b review --reject <id> --reason ...
  python -m g2b review --hold <id> [--reason ...]

승인하면 문서번호를 매기고(config.toml 규칙이 있을 때) 초안을 다시 만든다. 승인 뒤에는 `python -m g2b send --nid <id>` 로 이메일 발송(send.enabled=true 일 때)하거나,
사람이 직접 보낸 뒤 `python -m g2b cases sent <id>` 로 기록한다.
"""
from __future__ import annotations

import argparse
import getpass
import json
import sys
from datetime import date

from . import cases as C
from . import config as _config
from . import letter


def _finding(nid: str, findings: dict | None = None) -> dict | None:
    f = findings if findings is not None else C._findings()
    return f.get(nid)


def describe(c: dict, v: dict | None) -> list[str]:
    L = [f"■ {c['nid']}  [{c['grade']}]  {C.label(c)}", f"  공고명: {c['title']}", f"  수요기관: {c['agency']}",
         f"  입찰 마감: {c.get('deadline') or '-'}"]
    if v:
        for h in letter._quotes(v)[:3]:
            L.append(f"  인용: [{h.get('source')}] {letter.hit_tag(h)} — {h.get('snippet', '')[:180]}")
        dq = letter._direct_quote(v)
        if dq:
            L.append(f"  직접생산: [{dq[0]}] {dq[1][:150]}")
        inst = v.get("institution")
        if inst:
            L.append(f"  기관 판정: 공공={inst.get('public')} {inst.get('regime')} {inst.get('kind')} — {inst.get('reason')}")
        llm = v.get("llm")
        if llm:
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


def approve(store: C.Store, nid: str, *, reviewer: str, reason: str = "", cfg: _config.Config | None = None,
            findings: dict | None = None) -> dict:
    cfg = cfg if cfg is not None else _config.load()
    c = store.get(nid)
    if not c:
        raise C.TransitionError(f"{nid}: 사건이 없습니다.")
    if c["status"] != "검토대기":
        raise C.TransitionError(f"{nid}: 검토대기 건만 승인할 수 있습니다(현재 '{C.label(c)}').")
    docno = c.get("docno") or ""
    if not docno and cfg.letter.docno_format:
        docno = cfg.docno(store.next_docno_seq(date.today().year), nid)
    c = store.approve(nid, reviewer=reviewer, reason=reason, docno=docno)
    v = _finding(nid, findings)
    if v and v.get("grade") in letter.TYPE_BY_GRADE:
        try:  # 문서번호·회신 기한을 넣어 초안을 다시 만든다
            targets = ("agency", "sme") if v.get("grade") == "M" else ("agency",)
            p = letter.write_letters(nid, v, targets, cfg, docno=docno)
            store.set(nid, letter_dir=p["dir"])
        except Exception as e:  # noqa: BLE001
            print(f"  경고: 초안 재생성 실패 {type(e).__name__}: {e}")
    return store.get(nid)


def interactive(store: C.Store, reviewer: str, cfg: _config.Config):
    pend = store.list("검토대기")
    if not pend:
        print("검토대기 건이 없습니다.")
        return
    f = C._findings()
    print(f"검토대기 {len(pend)}건. a=승인  r=기각  h=보류  s=건너뜀  q=끝\n")
    for c in pend:
        print("\n".join(describe(c, f.get(c["nid"]))))
        while True:
            try:
                ans = input("  선택 [a/r/h/s/q]: ").strip().lower()
            except EOFError:
                print()
                return
            if ans == "q":
                return
            if ans in ("s", ""):
                break
            if ans == "a":
                why = input("  승인 메모(선택): ").strip()
                c2 = approve(store, c["nid"], reviewer=reviewer, reason=why, cfg=cfg, findings=f)
                print(f"  → 승인. 문서번호 {c2.get('docno') or '(빈칸)'}. 직접 송부한 뒤: python -m g2b cases sent {c['nid']}")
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
            print("  a, r, h, s, q 중 하나를 입력하세요.")
        print()


def main(argv=None):
    ap = argparse.ArgumentParser(prog="g2b review", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--list", action="store_true")
    g.add_argument("--show", metavar="ID")
    g.add_argument("--approve", metavar="ID")
    g.add_argument("--reject", metavar="ID")
    g.add_argument("--hold", metavar="ID")
    ap.add_argument("--reason", default="")
    ap.add_argument("--reviewer", default=None, help="기본: 현재 사용자 이름")
    ap.add_argument("--config", default=None)
    a = ap.parse_args(argv)
    reviewer = a.reviewer or getpass.getuser()
    cfg = _config.load(a.config)
    with C.open_store() as s:
        try:
            if a.list:
                pend = s.list("검토대기")
                for c in pend:
                    print(f"{c['grade'] or '':2} {c['nid']} | {(c['title'] or '')[:45]} | {c['agency']} | 마감 {c.get('deadline') or '-'}")
                print(f"검토대기 {len(pend)}건")
            elif a.show:
                c = s.get(a.show)
                if not c:
                    raise SystemExit(f"{a.show}: 사건이 없습니다.")
                print("\n".join(describe(c, _finding(a.show))))
            elif a.approve:
                c = approve(s, a.approve, reviewer=reviewer, reason=a.reason, cfg=cfg)
                print(f"{a.approve} 승인(문서번호 {c.get('docno') or '빈칸'}). 직접 송부한 뒤: python -m g2b cases sent {a.approve}")
            elif a.reject:
                s.reject(a.reject, reviewer=reviewer, reason=a.reason)
                print(f"{a.reject} 기각: {a.reason}")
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
