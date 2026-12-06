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
def run_lock(path: Path = LOCK, wait: float = 0):
    """실행 잠금. wait 초 동안 잠금이 풀리기를 기다린다(0이면 바로 Locked).
    정기 실행은 기다린다: 대시보드의 승인·기록이나 상태 확인이 잠깐 잡은 잠금 때문에 그날 실행을 건너뛰지 않게."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(path, "a+")
    try:
        t_end = time.time() + max(0.0, float(wait))
        while True:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.time() >= t_end:
                    fh.seek(0)
                    raise Locked(f"다른 실행이 진행 중입니다({path}: {fh.read().strip()})")
                time.sleep(min(0.5, max(0.05, t_end - time.time())))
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
    from . import automation

    automation.step(name)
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
    automation.step(name, st.as_dict())
    return st


def _notice_lines() -> int:
    p = DATA / "notices.jsonl"
    try:
        return sum(1 for line in p.read_text().splitlines() if line.strip()) if p.exists() else 0
    except OSError:
        return 0


def step_collect(since_days: int | None, run_cfg=None, collect_fn=None, history=None):
    """증분 수집(본 공고 → 사전규격). 상한(max_new·prespec_max)과 시간 예산(time_budget_min, 두 단계 공유)을 넘으면
    멈추고, 밀린 기간은 다음 실행이 넓혀 이어받는다. 시간 예산은 collect(max_seconds=) 로 넘긴다."""
    from . import config as _config
    from . import ops

    rc = run_cfg or _config.load().run
    if collect_fn is None:
        try:
            from . import browser
        except ImportError as e:
            return {"_status": "미적용", "_message": f"browser 모듈을 불러오지 못함({e})"}
        collect_fn = getattr(browser, "collect", None)
        if collect_fn is None:
            return {"_status": "미적용", "_message": "browser.collect() 없음"}
        workers = max(1, min(int(getattr(rc, "collect_workers", 1) or 1), getattr(browser, "MAX_WORKERS", 1)))
        if workers > 1 and hasattr(browser, "collect_parallel"):
            import functools
            collect_fn = functools.partial(browser.collect_parallel, workers)
    state = ops.load_state()
    window = ops.collect_window(state, since_days, int(rc.max_backlog_days))
    deadline = time.time() + float(rc.time_budget_min) * 60
    before = _notice_lines()

    import inspect

    try:
        params = inspect.signature(collect_fn).parameters
        has_var = any(p.kind == p.VAR_KEYWORD for p in params.values())
    except (TypeError, ValueError):
        params, has_var = {}, True

    def call(**kw):
        args = {"since_days": window, "log": ops.budget_log(deadline), "max_seconds": max(1, int(deadline - time.time())), **kw}
        args = {k: v for k, v in args.items() if has_var or k in params}  # 예전 collect 는 없는 인자를 빼고 부른다
        if "stage" in kw and "stage" not in args:
            return {"note": "collect 가 stage 를 받지 않음 — 사전규격 수집 미적용"}
        return collect_fn(**args)

    try:
        r = call(limit=int(rc.max_new))
    except ops.BudgetExceeded as e:
        r = {"new": max(0, _notice_lines() - before), "failed": 0, "pending": None, "searched": None,
             "budget_hit": True, "note": str(e)}
    if not isinstance(r, dict):
        r = {"result": str(r)}
    r["budget_hit"] = bool(r.get("budget_hit"))
    pre = {}
    if not r["budget_hit"] and int(rc.prespec_max) > 0 and time.time() < deadline:
        try:
            pre = call(limit=int(rc.prespec_max), stage="prespec") or {}
        except ops.BudgetExceeded as e:
            pre = {"budget_hit": True, "note": str(e)}
        except Exception as e:  # noqa: BLE001 — 사전규격 실패가 본 공고 수집 결과를 버리지 않게
            pre = {"error": f"{type(e).__name__}: {e}"}
    complete = not r["budget_hit"] and not r.get("pending") and not pre.get("budget_hit") and not pre.get("pending")
    ops.save_state(ops.update_backlog(state, window_days=window, complete=complete))
    keep = {k: r[k] for k in ("new", "failed", "skipped", "skipped_cancel", "pending", "searched", "candidates",
                              "attach_state", "kinds", "failed_ids", "period", "elapsed_sec", "budget_hit", "note") if k in r}
    keep["window_days"] = window
    keep["prespec"] = {k: pre[k] for k in ("new", "failed", "pending", "searched", "budget_hit", "note", "error") if k in pre}
    keep["alerts"] = ops.assess_collect(r, history or [], status="성공", fail_rate=float(rc.alert_fail_rate))
    if pre.get("error"):
        keep["alerts"].append(f"사전규격 수집 실패: {pre['error'][:120]}")
    msg = ", ".join(f"{k} {r[k]}" for k in ("new", "failed", "skipped", "pending") if r.get(k) is not None)
    msg += f" (검색 {window}일" + (", 밀린 기간 이어받기" if since_days and window and window > since_days else "") + ")"
    if pre:
        msg += f" / 사전규격 새 {pre.get('new', 0)}건" + (f", 남은 {pre['pending']}" if pre.get("pending") else "")
    if r["budget_hit"] or pre.get("budget_hit"):
        msg += " — 시간 예산 도달, 다음 실행이 이어받음"
    elif r.get("pending"):
        msg += f" — 상한 {rc.max_new}건 도달, 남은 {r['pending']}건은 다음 실행이 이어받음"
    st = "부분 실패" if r.get("failed") or keep["alerts"] else "성공"
    return {"_status": st, "_message": msg, **keep}


def step_linked(run_cfg=None):
    """연계기관 공고의 원문을 기관 사이트(코레일·한수원·K-water·LH)에서 받는다. KEPCO SRM·d2b 는 robots.txt 금지라 받지 않는다."""
    import os

    limit = int(getattr(run_cfg, "linked_max", 60) if run_cfg is not None else 60)
    if limit <= 0 or os.environ.get("G2B_LINKED") == "0":
        return {"_status": "건너뜀", "_message": "linked_max = 0" if limit <= 0 else "G2B_LINKED=0"}
    from . import linked

    budget = int(float(getattr(run_cfg, "linked_budget_min", 30) if run_cfg is not None else 30) * 60)
    r = linked.run(limit=limit, max_seconds=budget)
    sites = ", ".join(f"{k} {v['received']}" for k, v in r["by_site"].items())
    msg = (f"받음 {r['received']}, 첨부 없음 {r['none']}, 실패 {r['failed']} (대상 {r['eligible']}"
           + (f", 다음 실행으로 {r['skipped_cap'] + r['skipped_budget']}" if r["skipped_cap"] + r["skipped_budget"] else "")
           + f"; robots 금지로 제외 {r['blocked']}, 미지원 {r['unsupported']})" + (f" — {sites}" if sites else ""))
    st = "부분 실패" if r["failed"] and r["failed"] > r["received"] else "성공"
    return {"_status": st, "_message": msg, **r}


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


def step_screen(limit: int = 300, cached_only: bool = False, deadline: float | None = None):
    """LLM 선별(재현율 보강): 규칙 등급 '-'·C 공고 → 사전 필터 → 작은 모델 선별 → 통과분을 S 후보(screened)로.
    탐지가 findings 를 새로 쓰므로 매 실행 다시 적용(캐시). 2회 판정은 다음 LLM 판정 단계가 한다."""
    from . import cli

    r = cli.apply_screen(limit=limit, cached_only=cached_only, deadline=deadline)
    st = r.pop("status")
    if st != "적용":
        return {"_status": st, "_message": r.pop("reason", ""), **r}
    msg = (f"선별 {r.get('screened', 0)}건 → 통과 {r.get('passed', 0)}건"
           f" (사전 필터 {r.get('prefilter', 0)}/{r.get('eligible', 0)}건, 캐시 {r.get('cached', 0)}, 새 호출 {r.get('called', 0)})"
           + (f", 실패 {r['failed']}건" if r.get("failed") else "")
           + (f", 하루 상한({limit}) 때문에 미룬 {r['skipped_cap']}건" if r.get("skipped_cap") else "")
           + (f", 시간 예산 초과로 미룬 {r['skipped_budget']}건" if r.get("skipped_budget") else "")
           + (f", 캐시 없어 건너뜀 {r['skipped_uncached']}건(--llm-cached-only)" if r.get("skipped_uncached") else ""))
    return {"_status": "부분 실패" if r.get("failed") else "성공", "_message": msg, **r}


def step_llm(limit: int = 40, cached_only: bool = False, deadline: float | None = None, grades=None):
    """LLM 2차 판정: 하루 limit 건, 추천 가능성 높은 순, 캐시 재사용, 건당 실패는 건너뜀. grades: 대상 등급(v2 는 M 만)."""
    from . import cli

    r = cli.apply_llm(limit=limit, cached_only=cached_only, deadline=deadline, **({"grades": grades} if grades else {}))
    st = r.pop("status")
    if st != "적용":
        return {"_status": st, "_message": r.pop("reason", ""), **r}
    msg = (f"판정 {r.get('judged', 0)}건(캐시 {r.get('cached', 0)}, 새 호출 {r.get('called', 0)}), 실패 {r.get('failed', 0)}건"
           + (f", 상한({limit}) 때문에 미룬 {r['skipped_cap']}건" if r.get("skipped_cap") else "")
           + (f"(오늘 새 호출 {r['day_used']}건으로 하루 상한 도달)" if r.get("day_used") is not None else "")
           + (f", 캐시 없어 건너뜀 {r['skipped_uncached']}건(--llm-cached-only)" if r.get("skipped_uncached") else "")
           + (f", 시간 예산 초과로 미룬 {r['skipped_budget']}건" if r.get("skipped_budget") else "")
           + (f" — {r['aborted']}" if r.get("aborted") else ""))
    return {"_status": "실패" if r.get("aborted") else "부분 실패" if r.get("failed") else "성공", "_message": msg, **r}


def step_v2(limit: int = 400, cached_only: bool = False, deadline: float | None = None):
    """v2 추출(G2B_MODEL=v2): 판단 가능한 규격 문서가 있는 공고 → 1차 넓은 추출 → 2차 확인 추출 2회 → 결정 규칙."""
    from . import cli

    r = cli.apply_v2(limit=limit, cached_only=cached_only, deadline=deadline)
    st = r.pop("status")
    if st != "적용":
        return {"_status": st, "_message": r.pop("reason", ""), **r}
    msg = (f"대상 {r.get('eligible', 0)}건 중 추출 {r.get('done', 0)}건(새 호출 {r.get('new_calls', 0)}회) → 2차 {r.get('confirmed', 0)}건,"
           f" 위반 일치 {r.get('violation', 0)}건, 경계 {r.get('border', 0)}건"
           + (f", 실패 {r['failed']}건" if r.get("failed") else "")
           + (f", 상한({limit}) 때문에 미룬 {r['skipped_cap']}건" if r.get("skipped_cap") else "")
           + (f", 시간 예산 초과로 미룬 {r['skipped_budget']}건" if r.get("skipped_budget") else "")
           + (f", 캐시 없어 건너뜀 {r['skipped_uncached']}건(--llm-cached-only)" if r.get("skipped_uncached") else ""))
    return {"_status": "부분 실패" if r.get("failed") else "성공", "_message": msg, **r}


def step_policy():
    """판정 기준 신호(g2b/policy.py): 후보마다 원문에서 수의계약 유형·품목 범주·강제+동등 병존·선정 절차·사전규격 전용 근거·
    보조사업 대행·설치 지침·기존 설비 문장을 뽑아 findings 에 남긴다. 우선순위(priority)가 이것으로 기준을 적용한다."""
    from . import policy

    r = policy.apply_all()
    sig = ", ".join(f"{k} {n}" for k, n in sorted(r["by_signal"].items()))
    return {"_message": f"후보 {r['candidates']}건(새로 계산 {r['computed']}, 그대로 {r['kept']}) — 신호: {sig or '없음'}", **r}


def step_scope():
    import csv
    from . import cli, scope

    findings = C._findings()
    for v in findings.values():
        scope.apply(v)
    C.FINDINGS.write_text(json.dumps(findings, ensure_ascii=False, indent=1))
    report = C.FINDINGS.with_name("report_g2b.csv")
    if report.exists():
        with report.open(encoding="utf-8-sig", newline="") as fh:
            rows = [row for row in csv.DictReader(fh) if row["공고번호"] in findings]
        for row in rows:
            for key in ("파일수", "파싱실패", "대상아님", "OCR"):
                row[key] = int(row.get(key) or 0)
        if rows:
            cli._write_report(rows, findings, report, C.FINDINGS)
    included = sum(scope.included(v) for v in findings.values())
    return {"_message": f"직접생산 관련 {included}건 / 전체 {len(findings)}건(일반 상표 지정 제외)",
            "total": len(findings), "included": included, "outside": len(findings) - included,
            "candidates": sum(scope.included(v) and v.get("grade") in (*G.AUTO_CASE, *G.CASE_IF_PUBLIC) for v in findings.values())}


def step_evidence():
    from . import cli, evidence, scope

    findings = C._findings()
    checked, missing, failed = 0, [], []
    for nid, v in findings.items():
        if not scope.included(v) or v.get("grade") not in ("A", "T", "S", "B") or v.get("undecidable"):
            continue
        try:
            docs = cli._docs_from_cache(nid, title=(v.get("meta") or {}).get("bidNtceNm") or "")
            prepared = evidence.validate_ai(v, docs)
            # 정책 신호도 공문과 같은 출처로 다시 계산하도록 한다.
            if prepared.get("screen") != v.get("screen") or prepared.get("llm") != v.get("llm"):
                prepared.pop("policy_signals", None)
            findings[nid] = prepared
            checked += 1
            if not evidence.quotes(prepared):
                missing.append(nid)
        except Exception as e:
            failed.append({"nid": nid, "error": f"{type(e).__name__}: {e}"})
    C.FINDINGS.write_text(json.dumps(findings, ensure_ascii=False, indent=1))
    return {"_status": "부분 실패" if failed else "성공", "_message": f"원문 대조 {checked}건, 인용 근거 없음 {len(missing)}건, 오류 {len(failed)}건",
            "checked": checked, "missing": missing, "failed": failed}


def v2_ok(v: dict) -> tuple[bool, str]:
    """v2 로 올린 후보의 사건 등록 조건: 2차 추출 2회 일치 위반 + 공공 True + 기관 근거 list/nara."""
    from .priority import CONFIRMED

    fin = (v.get("v2") or {}).get("final") or {}
    inst = v.get("institution") or {}
    if not (fin.get("level") == "위반" and fin.get("agree")):
        return False, f"v2 후보 — 결론 {fin.get('level')}"
    if inst.get("public") is not True or inst.get("basis") not in CONFIRMED:
        return False, f"v2 후보 — 공공 확인 안 됨({inst.get('public')}, {inst.get('basis')})"
    return True, ""


def screened_ok(v: dict) -> tuple[bool, str]:
    """LLM 선별로 올라온 S 후보의 사건 등록 조건: LLM 2회 일치 '위반 가능성 높음' + 공공 True + 기관 근거 list/nara."""
    from .priority import CONFIRMED, llm_agrees_high

    llm = v.get("llm") or {}
    inst = v.get("institution") or {}
    if not llm_agrees_high(llm):
        return False, f"LLM 선별 후보 — LLM 판정 {llm.get('verdict') or '없음'}{'' if llm.get('agree') is not False else '(엇갈림)'}"
    if inst.get("public") is not True:
        return False, f"LLM 선별 후보 — 공공기관 여부 {inst.get('public')}: {str(inst.get('reason', ''))[:80]}"
    if inst.get("basis") not in CONFIRMED:
        return False, f"LLM 선별 후보 — 공공 근거가 이름 추정({inst.get('basis')})"
    return True, ""


def select_candidates(findings: dict) -> tuple[list[str], list[dict]]:
    """(등록할 공고, 등록하지 않은 후보와 사유)."""
    reg, skipped = [], []
    from . import prespec, scope

    for nid, v in sorted(findings.items()):
        g = v.get("grade", "-")
        if not scope.included(v):
            if g != "-" or v.get("grade_outside_scope"):
                skipped.append({"nid": nid, "grade": g, "reason": scope.OUTSIDE})
            continue
        if prespec.is_prespec(v.get("meta")) or v.get("stage") == prespec.STAGE:
            if g in prespec.GRADES:
                reg.append(nid)  # 사전규격 의견 사건
            elif g not in ("-", "B", "C"):
                skipped.append({"nid": nid, "grade": g, "reason": "사전규격 단계 — A·T·S 만 의견 사건으로 등록"})
            continue
        if v.get("v2_promoted"):  # v2 추출로 올린 후보: 엄격한 조건을 다 갖춘 것만 등록
            ok, why = v2_ok(v)
            if ok and g in G.AUTO_CASE:
                reg.append(nid)
            else:
                skipped.append({"nid": nid, "grade": g, "reason": why or f"v2 후보 — 등급 {g}"})
            continue
        if v.get("screened"):  # LLM 선별 후보: 엄격한 조건을 다 갖춘 것만 등록, 나머지는 요약의 참고 목록에만
            ok, why = screened_ok(v)
            if ok and g in G.AUTO_CASE:
                reg.append(nid)
            else:
                skipped.append({"nid": nid, "grade": g, "reason": why or f"LLM 선별 후보 — 등급 {g}"})
            continue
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


def step_register(store: C.Store, cfg=None):
    from . import scope

    findings = C._findings()
    scoped = scope.reconcile(store, findings)
    reg, skipped = select_candidates(findings)
    new, existing, refreshed, errors = [], 0, [], []
    for nid in reg:
        r = C.register(store, nid, findings[nid], actor="pipeline", cfg=cfg)
        if r["registered"]:
            new.append(r)
            if (r.get("note") or "").startswith("초안 생성 실패"):
                errors.append({"nid": nid, "error": r["note"]})
        else:
            existing += 1
            repaired = C.refresh_pending(store, nid, findings[nid], cfg=cfg)
            if repaired.get("refreshed"):
                refreshed.append(nid)
            if repaired.get("error"):
                errors.append(repaired)
    return {"_status": "부분 실패" if errors else "성공",
            "_message": f"신규 등록 {len(new)}건, 기존 {existing}건, 초안 갱신 {len(refreshed)}건, 초안 오류 {len(errors)}건, 미등록 후보 {len(skipped)}건",
            "new": new, "existing": existing, "skipped": skipped, "refreshed": refreshed, "draft_errors": errors,
            "scope": scoped}


def step_send(store: C.Store, cfg=None, transport_factory=None):
    from . import config as _config
    from . import send

    cfg = cfg if cfg is not None else _config.load()
    kw = {"transport_factory": transport_factory} if transport_factory else {}
    r = send.auto_policy(store, cfg, C._findings(), **kw)
    if not r["enabled"]:
        msg = f"자동 발송 꺼짐 — 점검만(보류 {len(r['held'])}건, 수동 송부 필요 {len(r['manual'])}건)"
    elif r.get("redirect"):
        msg = f"시험 전환 — 시험 주소로 {len(r['redirected'])}건, 보류 {len(r['held'])}건, 실패 {len(r['failed'])}건(상태 변화 없음)"
    else:
        msg = f"발송 {len(r['sent'])}건, 보류 {len(r['held'])}건, 수동 송부 필요 {len(r['manual'])}건, 실패 {len(r['failed'])}건"
    st = "부분 실패" if r["failed"] else ("성공" if r["enabled"] else "꺼짐")
    return {"_status": st, "_message": msg, **r}


def digest_text(day: str, store: C.Store, steps: list, ops_info: dict, findings: dict) -> tuple[str, str]:
    """(제목, 본문). 신규 후보마다 등급·신뢰도·기관·마감·핵심 인용 1개·보류 사유, 수집 이상, 사전규격 의견 마감."""
    from . import letter

    sd = {s.name: s for s in steps}
    reg = sd.get("등록")
    new = [r["nid"] for r in (reg.data.get("new") or [])] if reg else []
    snd = (sd.get("발송").data if sd.get("발송") else {}) or {}
    items = {x["nid"]: x for k in ("sent", "redirected", "held", "manual", "failed") for x in (snd.get(k) or [])}
    redirected = {x["nid"] for x in snd.get("redirected") or []}
    pend = len(store.list("검토대기"))
    cards = ops_info.get("cards") or []
    today_ = [c for c in cards if c["level"] == "추천"]
    subject = f"[나라장터 점검] {day} 후보 {len(new)}건 · 검토대기 {pend}건 · 오늘 볼 것 {len(today_)}건"
    L = [f"나라장터 공고 점검 {day}", ""]
    al = ops_info.get("collect_alerts") or []
    L.append("수집 이상: " + (" / ".join(al) if al else "없음"))
    L += ["", f"오늘 볼 것 {len(today_)}건(추천: 규칙 후보 + 공공 확인 + LLM 위반 가능성 높음 + 마감 전)"]
    for i, c in enumerate(today_, 1):
        L += [f"  {i}. [{c['grade']}] {c['title']} — {c['agency']} · {c['time_left']}", f"     {' / '.join(c['ok'])}"]
        if c["quote"]:
            L.append(f"     인용: [{c['quote']['source']}] “{c['quote']['text'][:140]}”")
        L.append(f"     승인: {c['cmd']}")
    rv = [c for c in cards if c["level"] == "검토"]
    if rv:
        L += ["", f"검토 {len(rv)}건(조건 일부 빠짐)"] + [f"  - [{c['grade']}] {c['nid']} {c['title'][:36]} — {' / '.join(c['missing'])}" for c in rv[:15]]
    up = ops_info.get("prespec_upcoming") or []
    if up:
        L += ["", "사전규격 의견 — 수동 등록 필요(마감 임박순)"]
        L += [f"  - {x['nid']} {x['title']} / {x['agency']} — 마감 {x['deadline'] or '미상'}" for x in up[:10]]
    L += ["", f"신규 후보 {len(new)}건"]
    for i, nid in enumerate(new, 1):
        c = store.get(nid) or {}
        v = findings.get(nid) or {}
        q = (letter._quotes(v) or [{}])[0] if v.get("hits") else {}
        it = items.get(nid) or {}
        L += ["", f"{i}. [{c.get('grade')}] {nid} {c.get('title') or ''}" + (f" ({c['kind']})" if c.get("kind") not in (None, "공문") else ""),
              f"   기관: {c.get('agency') or '-'} / 입찰 마감: {c.get('deadline') or '-'} / 신뢰도: {v.get('confidence', '-')} {float(v.get('confidence_score') or 0):.2f}"]
        if q:
            L.append(f"   인용: [{q.get('source')}] {letter.hit_tag(q)} \"…{(q.get('snippet') or '')[:160]}…\"")
        if v.get("counter_signals"):
            L.append("   반대 신호: " + " / ".join(map(str, v["counter_signals"]))[:200])
        real = it.get("real_holds")
        L.append("   실제 자동 발송: " + ("조건 충족" if real == [] else "보류 — " + " / ".join(real or ["점검 안 됨"]))[:400])
        L.append("   시험 공문: " + ("이 메일과 별도로 시험 주소로 보냄" if nid in redirected else "보내지 않음 — " + " / ".join(it.get("reasons") or ["-"]))[:300])
    older = [x for x in (snd.get("redirected") or []) if x["nid"] not in new]
    if older:
        L += ["", f"오늘 시험 주소로 보낸 공문(신규 외) {len(older)}건"]
        for x in older:
            c = store.get(x["nid"]) or {}
            L.append(f"  - [{c.get('grade')}] {x['nid']} {(c.get('title') or '')[:40]} — 실제 발송: "
                     + ("조건 충족" if x.get("real_holds") == [] else "보류 " + " / ".join(x.get("real_holds") or [])[:160]))
    L += ["", f"검토대기 {pend}건 — python -m g2b review", "일일 요약 파일: data/daily/" + day + ".md"]
    return subject, "\n".join(L) + "\n"


def step_digest(store: C.Store, day: str, steps: list, ops_info: dict, cfg=None, transport_factory=None):
    """발송이 켜져 있고 시험 수신 전환 주소가 있으면 일일 요약 메일을 보낸다(G2B_DIGEST_TO, 없으면 전환 주소)."""
    from . import config as _config
    from . import send

    cfg = cfg if cfg is not None else _config.load()
    if cfg.send.enabled is not True or not cfg.send.redirect_to:
        return {"_status": "건너뜀", "_message": "발송 꺼짐 또는 시험 수신 전환 주소 없음"}
    subject, body = digest_text(day, store, steps, ops_info, C._findings())
    transport = (transport_factory or send.make_transport)(cfg)
    r = send.send_digest(store, cfg, transport, subject, body, day)
    st = {"sent": "성공", "already": "성공", "off": "건너뜀"}.get(r["result"], "실패")
    return {"_status": st, "_message": f"{r['detail']} — {subject}", "subject": subject, "result": r["result"]}


def step_verify(store: C.Store, limit: int = 20, auto_close: bool = False):
    from . import prespec

    pre = prespec.verify(store)  # 사전규격 의견 ↔ 본 공고(로컬 데이터만)
    active = [c for c in store.list(C.ACTIVE) if c.get("kind") != prespec.KIND]
    if not active:
        return {"_message": f"확인할 사건 없음(사전규격 의견 {len(pre)}건 점검)", "results": [], "prespec": pre}
    res = C.verify(store, [c["nid"] for c in active], limit=limit, auto_close=auto_close)
    bad = [r for r in res if r.get("error")]
    closed = [r for r in res if r.get("applied")]
    return {"_status": "부분 실패" if bad else "성공",
            "_message": f"{len(res)}건 확인, 종결 {len(closed)}건, 오류 {len(bad)}건", "results": res, "closed": closed,
            "prespec": pre}


# ---------------------------------------------------------------- 요약


def stale_pending(store: C.Store, findings: dict) -> list[dict]:
    """검토대기인데 지금 탐지 결과로는 후보가 아닌 사건(규칙이 바뀌었거나 공고가 바뀜) — 사람이 기각할지 판단."""
    reg, _ = select_candidates(findings)
    reg = set(reg)
    out = []
    for c in store.list("검토대기"):
        v = findings.get(c["nid"])
        if c["nid"] not in reg:
            out.append({"nid": c["nid"], "was": c["grade"], "now": (v or {}).get("grade", "없음"),
                        "why": (v or {}).get("m_excluded") or (v or {}).get("undecidable") or ""})
    return out


def summary_md(day: str, started: str, steps: list[Step], store: C.Store, args, ops_info: dict | None = None) -> str:
    ops_info = ops_info or {}
    L = [f"# 일일 요약 {day}", "", f"- 실행: {started} ~ {datetime.now():%H:%M:%S}",
         f"- 옵션: since={args.since or '-'} collect={'아니오' if args.no_collect else '예'} llm={'아니오' if args.no_llm else '선택'} verify={'아니오' if args.no_verify else '예'}"]
    alerts = ops_info.get("collect_alerts") or []
    if alerts:
        L += ["", "## ⚠ 수집 이상", ""] + [f"- {a}" for a in alerts] + \
             ["", "화면 구조·요청 형식이 바뀌면 조용히 0건이 될 수 있다. `data/logs/run-*.log` 와 `python -m g2b doctor` 를 확인한다."]
    cards = ops_info.get("cards") or []
    today = [c for c in cards if c["level"] == "추천"]
    review_ = [c for c in cards if c["level"] == "검토"]
    refer = [c for c in cards if c["level"] == "참고"]
    L += ["", f"## 오늘 볼 것 {len(today)}건", ""]
    if not today:
        L.append("- 추천 건 없음(검토 목록은 아래)")
    for i, c in enumerate(today, 1):
        L += [f"### {i}. [{c['grade']}] {c['title']}" + (f" ({c['kind']})" if c["kind"] != "공문" else ""),
              f"- {c['nid']} · {c['agency']} · {c['deadline_kind']} {c['deadline'] or '미상'}({c['time_left']})",
              f"- 추천 사유: {' / '.join(c['ok'])}"]
        if c.get("policy"):
            L.append(f"- 적용 기준: {' / '.join(c['policy'])}")
        if c["quote"]:
            L.append(f"- 인용: [{c['quote']['source']}] ({c['quote']['tag']}) “{c['quote']['text']}”")
        if c["llm"]:
            L.append(f"- LLM: {c['llm']}")
        if c["counter"]:
            L.append(f"- 반대 신호: {' / '.join(map(str, c['counter']))[:200]}")
        L += [f"- 초안: `{c['draft']}`", f"- 승인: `{c['cmd']}`", ""]
    if review_:
        L += ["", f"## 검토 {len(review_)}건(조건 일부 빠짐 또는 판정 기준 — docs/판정기준.md)", ""]
        L += [f"- [{c['grade']}] {c['nid']} {c['title'][:40]} / {c['agency'][:20]} — {c['time_left']} — {' / '.join(c['missing'])}"
              for c in review_]
    if refer:
        passed = [c for c in refer if c["hours"] is not None and c["hours"] < 0]
        L += ["", f"## 참고 {len(refer)}건(마감 지남 {len(passed)}건 포함 — 접어 둠)", "", "<details><summary>펼치기</summary>", ""]
        L += [f"- [{c['grade']}] {c['nid']} {c['title'][:40]} — {' / '.join(c['why'])[:120]}" for c in refer]
        L += ["", "</details>"]
    up = ops_info.get("prespec_upcoming") or []
    if up:
        L += ["", "## 사전규격 의견 — 수동 등록 필요(마감 임박순)", ""]
        L += [f"- {x['nid']} {x['title']} / {x['agency']} — 마감 {x['deadline'] or '미상'}"
              + (f" (D-{x['days']})" if x["days"] is not None and x["days"] >= 0 else " (마감 지남)" if x["days"] is not None else "")
              + f" [{x['status']}] → data/letters/{x['nid']}/opinion.txt" for x in up]
    if ops_info.get("consecutive_failures", 0) >= 2:
        L += ["", f"**연속 {ops_info['consecutive_failures']}회 실패·이상** — 자동 실행 결과를 믿기 전에 원인을 확인해야 한다."]
    if ops_info.get("llm_alert"):
        L += ["", f"**{ops_info['llm_alert']}** — 그동안 새 후보는 '검토'(LLM 판정 없음)로만 올라온다."]
    L += ["", "## 단계", "", "| 단계 | 결과 | 내용 | 초 |", "|---|---|---|---|"]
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
        from .review import confidence_lines

        L += ["", "## 신규 검토대기", ""]
        fnd = C._findings()
        for r in reg.data.get("new", []):
            c = store.get(r["nid"])
            d = r.get("letter_dir") or ""
            d = str(Path(d).relative_to(ROOT)) if d and Path(d).is_relative_to(ROOT) else (d or "초안 없음")
            L.append(f"- [{c['grade']}] {r['nid']} {c['title']} / {c['agency']} → {d} {r.get('note') or ''}")
            L += confidence_lines(fnd.get(r["nid"]) or {}, indent="  - ")
        if not reg.data.get("new"):
            L.append("- 없음")
        if reg.data.get("skipped"):
            L += ["", "### 등록하지 않은 후보", ""]
            L += [f"- [{x['grade']}] {x['nid']}: {x['reason']}" for x in reg.data["skipped"]]
    snd = sd.get("발송")
    if snd and snd.status not in ("실패", "건너뜀"):
        mode = ("꺼짐(send.enabled=false) — 아래는 켜면 어떻게 될지 점검한 결과" if not snd.data.get("enabled")
                else "시험 수신 전환(G2B_SEND_REDIRECT_TO) — 원래 수신자에게는 보내지 않음, 사건 상태 그대로" if snd.data.get("redirect")
                else "켜짐(실제 수신자)")
        L += ["", "## 발송", "", "자동 발송: " + mode]
        for key, title in (("sent", "발송됨"), ("redirected", "시험 주소로 보냄"), ("manual", "수동 송부 필요"),
                           ("held", "보류"), ("failed", "실패")):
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
    rem = sd.get("재요청")
    if rem and rem.data:
        from . import follow

        L += follow.markdown(rem.data)
    cnt = store.counts()
    from . import monitor

    L += monitor.markdown(ops_info.get("monitoring") or [])
    L += ["", "## 사건 현황", "", " / ".join(f"{k} {v}" for k, v in cnt.items()) or "사건 없음"]
    pend = store.list("검토대기")
    if pend:
        L += ["", f"검토대기 {len(pend)}건 — `python -m g2b review` 로 검토하세요."]
    stale = ops_info.get("stale") or []
    if stale:
        L += ["", f"### 검토대기 중 지금은 후보가 아닌 사건 {len(stale)}건(기각 검토)", ""]
        L += [f"- {x['nid']}: 등록 당시 {x['was']} → 현재 {x['now']} {x['why'][:120]}" for x in stale]
    if ops_info.get("pruned_logs"):
        L += ["", f"오래된 실행 로그 {len(ops_info['pruned_logs'])}개 정리(보존 {ops_info.get('log_keep_days')}일)."]
    missing = [s.name for s in steps if s.status == "미적용"]
    if missing:
        L += ["", "미적용 단계: " + ", ".join(f"{s.name}({s.message})" for s in steps if s.status == "미적용")]
    return "\n".join(L) + "\n"


def run(args) -> dict:
    from . import automation

    out = Path(args.out) if getattr(args, "out", None) else DAILY
    with run_lock(Path(args.lock) if getattr(args, "lock", None) else LOCK, wait=float(getattr(args, "lock_wait", 0) or 0)):
        with automation.track(out / "current_run.json", args) as progress:
            result = _run(args)
            progress.complete(result)
            return result


def _run(args) -> dict:
    from . import automation
    day = datetime.now().strftime("%Y-%m-%d")
    started = datetime.now().strftime("%H:%M:%S")
    steps: list[Step] = []
    from . import config as _config
    from . import ops

    full_cfg = _config.load(getattr(args, "config", None))
    run_cfg = full_cfg.run
    # 범위 설정: [run] send / verify 가 꺼져 있으면 해당 단계를 건너뛴다(명령줄 --no-send/--no-verify 와 같음)
    scope = getattr(getattr(args, "send_cfg", None), "run", None) or run_cfg  # 시험이 넘긴 설정이 있으면 그것을 따른다
    if not getattr(scope, "send", False):
        args.no_send = True
    if not getattr(scope, "verify", False):
        args.no_verify = True
    if getattr(args, "config", None) and getattr(args, "send_cfg", None) is None:
        args.send_cfg = full_cfg
    hist = ops.load_history(Path(args.history)) if getattr(args, "history", None) else ops.load_history()
    if args.no_collect:
        steps.append(Step("수집"))
        steps[-1].message = "--no-collect"
    else:
        steps.append(run_step("수집", step_collect, parse_since(args.since), run_cfg,
                              getattr(args, "collect_fn", None), [h.get("collect") or {} for h in hist]))
    if args.no_collect:
        steps.append(Step("연계기관 원문"))
        steps[-1].message = "--no-collect"
    else:
        steps.append(run_step("연계기관 원문", step_linked, run_cfg))
    if args.no_scan:
        steps.append(Step("탐지"))
        steps[-1].message = "--no-scan"
    else:
        steps.append(run_step("탐지", step_scan))
    steps.append(run_step("탐지 범위", step_scope))
    llm_deadline = time.time() + float(getattr(run_cfg, "llm_budget_min", 60)) * 60  # 선별·판정 공유
    cached_only = bool(getattr(args, "llm_cached_only", False))
    from . import v2 as _v2

    use_v2 = _v2.active(full_cfg)
    if use_v2:  # v2: 정규식 사전 필터·선별 대신 구조화 추출 + 결정 규칙(M 은 아래 LLM 판정이 v1 그대로)
        if args.no_llm or getattr(args, "no_screen", False):
            steps.append(Step("v2 추출"))
            steps[-1].message = "--no-llm" if args.no_llm else "--no-screen"
        else:
            steps.append(run_step("v2 추출", step_v2, int(getattr(run_cfg, "extract_max", 400)), cached_only, llm_deadline))
    elif args.no_llm or getattr(args, "no_screen", False):
        steps.append(Step("LLM 선별"))
        steps[-1].message = "--no-llm" if args.no_llm else "--no-screen"
    else:
        steps.append(run_step("LLM 선별", step_screen, int(getattr(run_cfg, "screen_max", 300)), cached_only, llm_deadline))
    if args.no_llm:
        steps.append(Step("LLM 판정"))
        steps[-1].message = "--no-llm"
    else:
        steps.append(run_step("LLM 판정", step_llm, int(run_cfg.llm_max), cached_only, llm_deadline,
                              ("M",) if use_v2 else None))
    steps.append(run_step("근거 확인", step_evidence))
    steps.append(run_step("판정 기준", step_policy))
    store = C.open_store(args.db) if getattr(args, "db", None) else C.open_store()
    try:
        steps.append(run_step("등록", step_register, store, full_cfg))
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
            steps.append(run_step("수정 확인", step_verify, store, limit=int(run_cfg.verify_max),
                                  auto_close=bool(full_cfg.follow.auto_close)))
        from . import follow

        from . import sme_batch

        steps.append(run_step("지방중기청 묶음", sme_batch.step, store, full_cfg))
        steps.append(run_step("재요청", follow.run, store, getattr(args, "send_cfg", None) or full_cfg,
                              transport_factory=getattr(args, "transport_factory", None),
                              send_ok=not getattr(args, "no_send", False)))
        out_dir = Path(args.out) if getattr(args, "out", None) else DAILY
        out_dir.mkdir(parents=True, exist_ok=True)
        col = steps[0]
        alerts = list(col.data.get("alerts") or []) if col.status not in ("건너뜀", "미적용") else []
        if col.status == "실패":
            alerts = ops.assess_collect(None, [], status="실패")
        failed_now = [s.name for s in steps if s.status in ("실패", "부분 실패")]
        consec = ops.consecutive_failures(hist + [{"failed": failed_now, "collect_alerts": alerts}])
        llm_step = next((x for x in steps if x.name == "LLM 판정"), None)
        llm_now = {k: (llm_step.data or {}).get(k) for k in ("judged", "failed")} if llm_step else {}
        llm_streak = ops.llm_failure_streak(hist + [{"llm": llm_now}])
        llm_alert = (f"LLM 판정 연속 실패 {llm_streak}회 — Claude 로그인 만료·API 키·네트워크 확인(doctor)"
                     if llm_streak >= 2 else "")
        pruned = []
        if not getattr(args, "out", None):  # 시험(임시 출력)에서는 실제 로그를 건드리지 않는다
            try:
                pruned = ops.prune_logs(int(run_cfg.log_keep_days))
            except OSError:
                pruned = []
        from . import prespec

        from . import priority
        from . import monitor

        ranked = priority.rank(store, C._findings())
        priority.save(store, ranked)
        send_cfg = getattr(args, "send_cfg", None) or full_cfg
        ops_info = {"collect_alerts": alerts, "consecutive_failures": consec, "pruned_logs": pruned,
                    "cards": [priority.card(r, send_cfg) for r in ranked], "llm_alert": llm_alert, "llm_now": llm_now,
                    "prespec_upcoming": prespec.upcoming(store),
                    "monitoring": monitor.rows(store, reply_days=full_cfg.letter.reply_days),
                    "log_keep_days": run_cfg.log_keep_days, "stale": stale_pending(store, C._findings())}
        if getattr(args, "no_send", False):
            steps.append(Step("요약 메일"))
            steps[-1].message = "--no-send"
        else:
            steps.append(run_step("요약 메일", step_digest, store, day, steps, ops_info, getattr(args, "send_cfg", None),
                                  getattr(args, "transport_factory", None)))
        automation.step("보고서")
        md = summary_md(day, started, steps, store, args, ops_info)
        path = out_dir / f"{day}.md"
        path.write_text(md)
        html_ok = False
        try:
            from . import report_html

            scan = next((x for x in steps if x.name == "탐지"), None)
            stats = (scan.data.get("by_grade") if scan and scan.data else None) or {}
            (out_dir / f"{day}.html").write_text(report_html.render(
                day, ops_info.get("cards") or [], steps=steps, alerts=ops_info.get("collect_alerts"),
                monitoring=ops_info.get("monitoring"),
                stats=stats, upcoming=ops_info.get("prespec_upcoming"), consecutive=ops_info.get("consecutive_failures", 0)))
            html_ok = True
        except Exception as e:  # noqa: BLE001 — HTML 실패가 실행을 막지 않게
            print(f"경고: HTML 보고 생성 실패 {type(e).__name__}: {e}")
            failure = Step("HTML 보고")
            failure.status, failure.message = "실패", f"{type(e).__name__}: {e}"
            steps.append(failure)
        pending = len(store.list("검토대기"))
    finally:
        store.close()
    failed = [s.name for s in steps if s.status in ("실패", "부분 실패")]
    snd = next((s for s in steps if s.name == "발송"), None)
    sd_ = snd.data if snd else {}
    last = {"run_id": automation.run_id(), "day": day, "finished": datetime.now().isoformat(timespec="seconds"), "summary": str(path),
            "pending": pending, "failed": failed, "send_enabled": bool(sd_.get("enabled")),
            "send_redirect": bool(sd_.get("redirect")), "redirected": len(sd_.get("redirected") or []),
            "sent": len(sd_.get("sent") or []), "manual": len(sd_.get("manual") or []),
            "collect_alerts": ops_info["collect_alerts"], "consecutive_failures": ops_info["consecutive_failures"],
            "report_html": str(out_dir / f"{day}.html") if html_ok else "", "open_report": bool(run_cfg.open_report),
            "llm_alert": ops_info.get("llm_alert") or "",
            "today_count": sum(1 for c in ops_info.get("cards") or [] if c["level"] == "추천"),
            "review_count": sum(1 for c in ops_info.get("cards") or [] if c["level"] == "검토"),
            "steps": [s.as_dict() for s in steps]}
    hist_entry = {"day": day, "finished": last["finished"], "failed": failed, "collect_alerts": ops_info["collect_alerts"],
                  "collect": ops.collect_summary(steps[0].data if steps[0].status not in ("건너뜀", "미적용") else None),
                  "pending": pending, "llm": ops_info.get("llm_now") or {}}
    ops.append_history(hist_entry, Path(args.history) if getattr(args, "history", None) else
                       (out_dir / "run_history.jsonl" if getattr(args, "out", None) else ops.HISTORY))
    for s in last["steps"]:
        s["data"].pop("traceback", None)
    (out_dir / "last_run.json").write_text(json.dumps(last, ensure_ascii=False, indent=1, default=str))
    print(f"→ {path}\n검토대기 {pending}건, 실패 {len(failed)}단계 {failed or ''}")
    return last


def add_args(ap: argparse.ArgumentParser):
    ap.add_argument("--since", default="1d", help="증분 수집 기간(예: 1d, 3d)")
    ap.add_argument("--no-collect", action="store_true", help="수집 단계를 건너뜀(시험·개발용)")
    ap.add_argument("--no-scan", action="store_true", help="탐지를 다시 돌리지 않고 기존 findings 사용")
    ap.add_argument("--no-llm", action="store_true", help="LLM 판정 단계를 건너뜀(선별 포함)")
    ap.add_argument("--no-screen", action="store_true", help="LLM 선별 단계를 건너뜀(규칙 후보만 판정)")
    ap.add_argument("--llm-cached-only", action="store_true", help="LLM 은 캐시에 있는 판정만 씀(새 호출 없음 — 시험·개발용)")
    ap.add_argument("--no-send", action="store_true", help="발송 단계를 건너뜀")
    ap.add_argument("--no-verify", action="store_true", help="나라장터 재확인을 건너뜀")
    ap.add_argument("--out", help=argparse.SUPPRESS)
    ap.add_argument("--db", help=argparse.SUPPRESS)
    ap.add_argument("--lock", help=argparse.SUPPRESS)
    ap.add_argument("--lock-wait", type=float, default=0,
                    help="다른 작업(대시보드 승인·기록 등)이 실행 잠금을 잡고 있으면 이 초만큼 기다림(정기 실행은 300)")
    ap.add_argument("--history", help=argparse.SUPPRESS)
    ap.add_argument("--config", help="config.toml 경로(기본: 저장소 루트)")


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
