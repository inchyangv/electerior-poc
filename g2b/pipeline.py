"""일일 파이프라인.

  python -m g2b run [--since 1d] [--no-collect] [--no-scan] [--no-llm] [--no-verify]

단계: 증분 수집 → 탐지 → (선택) LLM 2차 판정 → 신규 후보를 검토대기로 등록 + 공문 초안
      → 발송(send.enabled=true 일 때만 정책 자동 승인 + 이메일) → 송부·확인중 사건 수정 확인 → 일일 요약

- 단계 하나가 실패해도 다음 단계가 돈다. 실패와 '미적용'(다른 모듈이 아직 없음)은 요약에 적는다.
- data/run.lock 으로 동시 실행을 막는다.
- 사건은 공고번호 기준으로 한 번만 등록된다(재실행해도 중복 없음).
- 승인·송부는 '발송' 단계(g2b/send.py)만 한다. send.enabled 가 false(기본)면 점검만 하고 보내지 않는다.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import time
import traceback
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from . import cases as C
from . import grades as G

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
LOCK = DATA / "run.lock"
DAILY = DATA / "daily"
LAST = DAILY / "last_run.json"


class Locked(Exception):
    pass


@contextmanager
def run_lock(path: Path = LOCK):
    path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(path, "a+")
    try:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            fh.seek(0)
            raise Locked(f"다른 실행이 진행 중입니다({path}: {fh.read().strip()})")
        fh.seek(0)
        fh.truncate()
        fh.write(f"pid={os.getpid()} started={datetime.now():%Y-%m-%d %H:%M:%S}\n")
        fh.flush()
        yield
    finally:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        finally:
            fh.close()


def parse_since(s: str | None) -> int | None:
    if not s:
        return None
    m = re.fullmatch(r"\s*(\d+)\s*d?\s*", s)
    if not m:
        raise argparse.ArgumentTypeError(f"--since 는 '1d', '3d' 형식입니다: {s}")
    return int(m.group(1))


# ---------------------------------------------------------------- 단계


class Step:
    def __init__(self, name: str):
        self.name, self.status, self.message, self.data, self.seconds = name, "건너뜀", "", {}, 0.0

    def as_dict(self):
        return {"name": self.name, "status": self.status, "message": self.message, "seconds": round(self.seconds, 1), "data": self.data}


def run_step(name: str, fn, *args, **kw) -> Step:
    st = Step(name)
    t0 = time.time()
    try:
        r = fn(*args, **kw)
        r = r if isinstance(r, dict) else {}
        st.status = r.pop("_status", "성공")
        st.message = r.pop("_message", "")
        st.data = r
    except Exception as e:  # noqa: BLE001 — 단계 격리
        st.status, st.message = "실패", f"{type(e).__name__}: {e}"
        st.data = {"traceback": traceback.format_exc()[-2000:]}
    st.seconds = time.time() - t0
    print(f"[{name}] {st.status} {st.message}", flush=True)
    return st


def step_collect(since_days: int | None):
    try:
        from . import browser
    except ImportError as e:
        return {"_status": "미적용", "_message": f"browser 모듈을 불러오지 못함({e})"}
    fn = getattr(browser, "collect", None)
    if fn is None:
        return {"_status": "미적용", "_message": "browser.collect() 없음(수집 묶음 C-1 미반영)"}
    r = fn(since_days=since_days)
    if not isinstance(r, dict):
        return {"result": str(r)}
    msg = ", ".join(f"{k} {r[k]}" for k in ("new", "failed", "skipped", "pending") if k in r)
    st = "부분 실패" if r.get("failed") else "성공"
    keep = {k: r[k] for k in ("new", "failed", "skipped", "skipped_cancel", "pending", "searched", "candidates",
                              "attach_state", "failed_ids", "period", "elapsed_sec") if k in r}
    return {"_status": st, "_message": msg, **keep}


def step_scan():
    from . import cli

    cli.cmd_scan(argparse.Namespace(llm=False))
    f = C._findings()
    by: dict[str, int] = {}
    att: dict[str, int] = {}
    for v in f.values():
        by[v.get("grade", "-")] = by.get(v.get("grade", "-"), 0) + 1
        k = v.get("attach_state") or "미기록"
        att[k] = att.get(k, 0) + 1
    und = sum(1 for v in f.values() if v.get("undecidable"))
    return {"_message": f"공고 {len(f)}건, 판단 불가 {und}건", "notices": len(f), "by_grade": by, "attach": att, "undecidable": und}


def step_llm():
    from . import cli

    r = cli.apply_llm()
    st = r.pop("status")
    return {"_status": st, "_message": r.pop("reason", "") or f"판정 {r.get('judged')}건, 실패 {r.get('failed')}건", **r}


def select_candidates(findings: dict) -> tuple[list[str], list[dict]]:
    """(등록할 공고, 등록하지 않은 후보와 사유)."""
    reg, skipped = [], []
    for nid, v in sorted(findings.items()):
        g = v.get("grade", "-")
        if g in G.AUTO_CASE:
            reg.append(nid)
        elif g in G.CASE_IF_PUBLIC:
            inst = v.get("institution")
            if inst is None:
                skipped.append({"nid": nid, "grade": g, "reason": "기관 판정 미적용(g2b.institution 없음) — 수동 검토"})
            elif inst.get("public") is True:
                reg.append(nid)
            else:
                skipped.append({"nid": nid, "grade": g, "reason": f"공공기관 여부 {inst.get('public')}: {inst.get('reason', '')}"})
        elif g not in ("-", "B", "C") and g not in G.ORDER:
            skipped.append({"nid": nid, "grade": g, "reason": "알 수 없는 등급 — 등록 안 함"})
        elif g == "P":
            skipped.append({"nid": nid, "grade": g, "reason": "모델 단독 지정(P) — 자동 등록 대상 아님"})
    return reg, skipped


def step_register(store: C.Store):
    findings = C._findings()
    reg, skipped = select_candidates(findings)
    new, existing = [], 0
    for nid in reg:
        r = C.register(store, nid, findings[nid], actor="pipeline")
        if r["registered"]:
            new.append(r)
        else:
            existing += 1
    return {"_message": f"신규 등록 {len(new)}건, 기존 {existing}건, 미등록 후보 {len(skipped)}건",
            "new": new, "existing": existing, "skipped": skipped}


def step_send(store: C.Store, cfg=None, transport_factory=None):
    from . import config as _config
    from . import send

    cfg = cfg if cfg is not None else _config.load()
    kw = {"transport_factory": transport_factory} if transport_factory else {}
    r = send.auto_policy(store, cfg, C._findings(), **kw)
    msg = (f"발송 {len(r['sent'])}건, 보류 {len(r['held'])}건, 수동 송부 필요 {len(r['manual'])}건, 실패 {len(r['failed'])}건"
           if r["enabled"] else f"자동 발송 꺼짐 — 점검만(보류 {len(r['held'])}건, 수동 송부 필요 {len(r['manual'])}건)")
    st = "부분 실패" if r["failed"] else ("성공" if r["enabled"] else "꺼짐")
    return {"_status": st, "_message": msg, **r}


def step_verify(store: C.Store, limit: int = 20):
    active = store.list(C.ACTIVE)
    if not active:
        return {"_message": "확인할 사건 없음", "results": []}
    res = C.verify(store, limit=limit)
    bad = [r for r in res if r.get("error")]
    return {"_status": "부분 실패" if bad else "성공", "_message": f"{len(res)}건 확인, 오류 {len(bad)}건", "results": res}


# ---------------------------------------------------------------- 요약


def summary_md(day: str, started: str, steps: list[Step], store: C.Store, args) -> str:
    L = [f"# 일일 요약 {day}", "", f"- 실행: {started} ~ {datetime.now():%H:%M:%S}",
         f"- 옵션: since={args.since or '-'} collect={'아니오' if args.no_collect else '예'} llm={'아니오' if args.no_llm else '선택'} verify={'아니오' if args.no_verify else '예'}",
         "", "## 단계", "", "| 단계 | 결과 | 내용 | 초 |", "|---|---|---|---|"]
    for s in steps:
        L.append(f"| {s.name} | {s.status} | {s.message.replace('|', '/')[:200]} | {s.seconds:.0f} |")
    fails = [s for s in steps if s.status in ("실패", "부분 실패")]
    if fails:
        L += ["", "### 실패 상세", ""]
        for s in fails:
            L += [f"- {s.name}: {s.message}"]
            tb = s.data.get("traceback")
            if tb:
                L += ["", "```", tb.strip()[-1200:], "```", ""]
    sd = {s.name: s for s in steps}
    scan = sd.get("탐지")
    if scan and scan.data.get("by_grade"):
        by = scan.data["by_grade"]
        L += ["", "## 탐지", "", f"공고 {scan.data.get('notices')}건: " + " / ".join(f"{g} {by[g]}" for g in G.all_seen(by) if g in by)]
        if scan.data.get("attach"):
            L.append("첨부: " + " / ".join(f"{k} {v}" for k, v in scan.data["attach"].items())
                     + f" — 판단 불가(탐지 제외) {scan.data.get('undecidable', 0)}건")
    col = sd.get("수집")
    if col and col.data.get("attach_state"):
        L += ["", "## 수집", "", f"신규 {col.data.get('new')} / 실패 {col.data.get('failed')} / 남음 {col.data.get('pending', '-')}"
              + " — 첨부 " + " / ".join(f"{k} {v}" for k, v in col.data["attach_state"].items())]
        if col.data.get("failed_ids"):
            L.append("실패: " + ", ".join(col.data["failed_ids"][:20]))
    reg = sd.get("등록")
    if reg and reg.status != "실패":
        L += ["", "## 신규 검토대기", ""]
        for r in reg.data.get("new", []):
            c = store.get(r["nid"])
            d = r.get("letter_dir") or ""
            d = str(Path(d).relative_to(ROOT)) if d and Path(d).is_relative_to(ROOT) else (d or "초안 없음")
            L.append(f"- [{c['grade']}] {r['nid']} {c['title']} / {c['agency']} → {d} {r.get('note') or ''}")
        if not reg.data.get("new"):
            L.append("- 없음")
        if reg.data.get("skipped"):
            L += ["", "### 등록하지 않은 후보", ""]
            L += [f"- [{x['grade']}] {x['nid']}: {x['reason']}" for x in reg.data["skipped"]]
    snd = sd.get("발송")
    if snd and snd.status not in ("실패", "건너뜀"):
        L += ["", "## 발송", "", "자동 발송: " + ("켜짐" if snd.data.get("enabled") else "꺼짐(send.enabled=false) — 아래는 켜면 어떻게 될지 점검한 결과")]
        for key, title in (("sent", "발송됨"), ("manual", "수동 송부 필요"), ("held", "보류"), ("failed", "실패")):
            items = snd.data.get(key) or []
            if items:
                L += ["", f"### {title} {len(items)}건", ""]
                L += [f"- {x['nid']}: {' / '.join(x['reasons'])}" for x in items]
    ver = sd.get("수정 확인")
    if ver and ver.data.get("results"):
        L += ["", "## 수정 확인", ""]
        for r in ver.data["results"]:
            L.append(f"- {r['nid']}: {r.get('verdict')}" + (f" → 종결({r['close']})" if r.get("applied") else "") + (f" {r.get('error')}" if r.get("error") else ""))
            L += ["  " + x for x in C.format_diff(r.get("diff"))]
    cnt = store.counts()
    L += ["", "## 사건 현황", "", " / ".join(f"{k} {v}" for k, v in cnt.items()) or "사건 없음"]
    pend = store.list("검토대기")
    if pend:
        L += ["", f"검토대기 {len(pend)}건 — `python -m g2b review` 로 검토하세요. (이 도구는 송부하지 않습니다.)"]
    missing = [s.name for s in steps if s.status == "미적용"]
    if missing:
        L += ["", "미적용 단계: " + ", ".join(f"{s.name}({s.message})" for s in steps if s.status == "미적용")]
    return "\n".join(L) + "\n"


def run(args) -> dict:
    day = datetime.now().strftime("%Y-%m-%d")
    started = datetime.now().strftime("%H:%M:%S")
    steps: list[Step] = []
    with run_lock(Path(args.lock) if getattr(args, "lock", None) else LOCK):
        if args.no_collect:
            steps.append(Step("수집"))
            steps[-1].message = "--no-collect"
        else:
            steps.append(run_step("수집", step_collect, parse_since(args.since)))
        if args.no_scan:
            steps.append(Step("탐지"))
            steps[-1].message = "--no-scan"
        else:
            steps.append(run_step("탐지", step_scan))
        if args.no_llm:
            steps.append(Step("LLM 판정"))
            steps[-1].message = "--no-llm"
        else:
            steps.append(run_step("LLM 판정", step_llm))
        store = C.open_store(args.db) if getattr(args, "db", None) else C.open_store()
        try:
            steps.append(run_step("등록", step_register, store))
            if getattr(args, "no_send", False):
                steps.append(Step("발송"))
                steps[-1].message = "--no-send"
            else:
                steps.append(run_step("발송", step_send, store, getattr(args, "send_cfg", None),
                                      getattr(args, "transport_factory", None)))
            if args.no_verify:
                steps.append(Step("수정 확인"))
                steps[-1].message = "--no-verify"
            else:
                steps.append(run_step("수정 확인", step_verify, store))
            out_dir = Path(args.out) if getattr(args, "out", None) else DAILY
            out_dir.mkdir(parents=True, exist_ok=True)
            md = summary_md(day, started, steps, store, args)
            path = out_dir / f"{day}.md"
            path.write_text(md)
            pending = len(store.list("검토대기"))
        finally:
            store.close()
    failed = [s.name for s in steps if s.status in ("실패", "부분 실패")]
    snd = next((s for s in steps if s.name == "발송"), None)
    sd_ = snd.data if snd else {}
    last = {"day": day, "finished": datetime.now().isoformat(timespec="seconds"), "summary": str(path),
            "pending": pending, "failed": failed, "send_enabled": bool(sd_.get("enabled")),
            "sent": len(sd_.get("sent") or []), "manual": len(sd_.get("manual") or []),
            "steps": [s.as_dict() for s in steps]}
    for s in last["steps"]:
        s["data"].pop("traceback", None)
    (out_dir / "last_run.json").write_text(json.dumps(last, ensure_ascii=False, indent=1, default=str))
    print(f"→ {path}\n검토대기 {pending}건, 실패 {len(failed)}단계 {failed or ''}")
    return last


def add_args(ap: argparse.ArgumentParser):
    ap.add_argument("--since", default="1d", help="증분 수집 기간(예: 1d, 3d)")
    ap.add_argument("--no-collect", action="store_true", help="수집 단계를 건너뜀(시험·개발용)")
    ap.add_argument("--no-scan", action="store_true", help="탐지를 다시 돌리지 않고 기존 findings 사용")
    ap.add_argument("--no-llm", action="store_true")
    ap.add_argument("--no-send", action="store_true", help="발송 단계를 건너뜀")
    ap.add_argument("--no-verify", action="store_true", help="나라장터 재확인을 건너뜀")
    ap.add_argument("--out", help=argparse.SUPPRESS)
    ap.add_argument("--db", help=argparse.SUPPRESS)
    ap.add_argument("--lock", help=argparse.SUPPRESS)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="g2b run", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    add_args(ap)
    a = ap.parse_args(argv)
    try:
        last = run(a)
    except Locked as e:
        print(f"중단: {e}")
        raise SystemExit(75)
    raise SystemExit(1 if last["failed"] else 0)


if __name__ == "__main__":
    main()
