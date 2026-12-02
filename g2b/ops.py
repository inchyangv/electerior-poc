"""운영 감시(R-5): 수집 건전성 점검, 밀린 수집 이어받기, 실행 이력·연속 실패, 로그 보존, 원본 용량 정책 제안.

판정 함수는 네트워크 없이 시험할 수 있는 순수 함수다. 원본(data/raw)은 지우지 않는다 — 압축·정리는 제안만 한다.
"""
from __future__ import annotations

import json
import statistics
import time
from datetime import date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
STATE = DATA / "run_state.json"
HISTORY = DATA / "daily" / "run_history.jsonl"
LOGS = DATA / "logs"


# ---------------------------------------------------------------- 상태 파일


def load_state(path: Path | None = None) -> dict:
    path = path or STATE
    try:
        return json.loads(path.read_text()) if path.exists() else {}
    except (OSError, ValueError):
        return {}


def save_state(state: dict, path: Path | None = None):
    path = path or STATE
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1))
    tmp.replace(path)


def load_history(path: Path | None = None, limit: int = 60) -> list[dict]:
    path = path or HISTORY
    if not path.exists():
        return []
    out = []
    for line in path.read_text().splitlines()[-limit:]:
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


def append_history(entry: dict, path: Path | None = None):
    path = path or HISTORY
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False, default=str) + "\n")


# ---------------------------------------------------------------- 밀린 수집 이어받기


def collect_window(state: dict, since_days: int | None, max_backlog_days: int, today: date | None = None) -> int | None:
    """검색 기간(일). 지난 실행이 상한·시간 예산 때문에 다 받지 못했으면 그날부터 다시 훑는다(이미 받은 공고는 collect 가 건너뜀)."""
    if since_days is None:
        return None
    today = today or date.today()
    collect = state.get("collect") or {}
    dates = [(collect.get("backlog_since"), 1), (collect.get("last_complete"), 0)]
    window = since_days
    for since, overlap in dates:
        if not since:
            continue
        try:
            gap = (today - date.fromisoformat(since)).days + overlap
        except ValueError:
            gap = since_days
        window = max(window, min(gap, max_backlog_days))
    return window


def update_backlog(state: dict, *, window_days: int | None, complete: bool, today: date | None = None) -> dict:
    """complete: 이번 실행이 기간 안의 새 공고를 다 받았는지(pending 0, 예산 안 넘김)."""
    today = today or date.today()
    c = dict(state.get("collect") or {})
    if complete:
        c.pop("backlog_since", None)
        c["last_complete"] = today.isoformat()
    elif window_days:
        start = (today - timedelta(days=window_days - 1)).isoformat()
        c["backlog_since"] = min(c.get("backlog_since") or start, start)
    return {**state, "collect": c}


class BudgetExceeded(Exception):
    pass


def budget_log(deadline: float, sink=print):
    """collect(log=…) 에 넘기는 기록 함수. 시간 예산을 넘으면 다음 공고로 넘어가기 전에 멈춘다."""
    def log(*a, **k):
        sink(*a, **k)
        if time.time() > deadline:
            raise BudgetExceeded(f"수집 시간 예산 초과({datetime.now():%H:%M})")
    return log


# ---------------------------------------------------------------- 수집 건전성


def assess_collect(result: dict | None, history: list[dict], *, status: str, weekday: int | None = None,
                   fail_rate: float = 0.3) -> list[str]:
    """수집 이상 신호(없으면 빈 목록). result: browser.collect 반환값, history: 이전 실행의 collect 요약들."""
    A = []
    if status in ("건너뜀", "미적용"):
        return A
    if status == "실패" or result is None:
        return ["수집 단계 실패 — 로그 확인"]
    weekday = date.today().weekday() if weekday is None else weekday
    if result.get("searched") is None:  # 시간 예산으로 중간에 멈춘 실행 — 검색 건수를 모른다
        searched = None
    else:
        searched = int(result.get("searched") or 0)
    if searched == 0 and weekday < 5:
        A.append("검색 결과 0건(평일) — 나라장터 화면 구조나 검색 요청 형식이 바뀌었을 수 있음")
    past = [h.get("searched") for h in history if isinstance(h.get("searched"), int) and h.get("searched") > 0]
    if searched and len(past) >= 3 and searched < 0.2 * statistics.median(past[-14:]):
        A.append(f"검색 건수 급감: {searched}건(최근 중앙값 {statistics.median(past[-14:]):.0f}건)")
    tried = int(result.get("new") or 0) + int(result.get("failed") or 0)
    if tried >= 5 and int(result.get("failed") or 0) / tried >= fail_rate:
        A.append(f"상세·첨부 수집 실패율 {int(result['failed']) / tried:.0%}({result['failed']}/{tried})")
    att = result.get("attach_state") or {}
    n_att = sum(att.values())
    if n_att >= 5:
        miss = att.get("받지 못함", 0) / n_att
        base = [h.get("attach_miss_rate") for h in history if isinstance(h.get("attach_miss_rate"), (int, float))]
        ref = statistics.median(base[-14:]) if len(base) >= 3 else 0.35
        if miss >= ref + 0.25:
            A.append(f"첨부 '받지 못함' 비율 급증 {miss:.0%}(평소 {ref:.0%})")
    kinds = result.get("kinds") or {}
    n_k = sum(kinds.values())
    odd = sum(v for k, v in kinds.items() if str(k).startswith("기타") or k in ("?", ""))
    if n_k >= 5 and odd / n_k >= 0.3:
        A.append(f"상세 응답 형식 변화 의심: 알 수 없는 공고 종류 {odd}/{n_k}건")
    return A


def collect_summary(result: dict | None) -> dict:
    """이력에 남길 수집 요약."""
    if not result:
        return {}
    att = result.get("attach_state") or {}
    n = sum(att.values())
    return {"searched": result.get("searched"), "new": result.get("new"), "failed": result.get("failed"),
            "pending": result.get("pending"), "attach_miss_rate": round(att.get("받지 못함", 0) / n, 3) if n else None,
            "budget_hit": bool(result.get("budget_hit"))}


def llm_failure_streak(history: list[dict]) -> int:
    """LLM 판정이 하나도 안 되고 실패만 있은 실행이 끝에서부터 몇 번 이어졌는지(로그인 만료·키 문제 신호)."""
    n = 0
    for h in reversed(history):
        e = h.get("llm") or {}
        if int(e.get("failed") or 0) > 0 and int(e.get("judged") or 0) == 0:
            n += 1
        else:
            break
    return n


def consecutive_failures(history: list[dict]) -> int:
    n = 0
    for h in reversed(history):
        if h.get("failed") or h.get("collect_alerts"):
            n += 1
        else:
            break
    return n


# ---------------------------------------------------------------- 보존·용량


def prune_logs(keep_days: int, logs: Path | None = None, now: float | None = None) -> list[str]:
    """data/logs/run-*.log 중 보존 기간이 지난 것만 지운다(launchd 로그·다른 파일은 두지 않음)."""
    logs = logs or LOGS
    now = now or time.time()
    out = []
    if keep_days <= 0 or not logs.is_dir():
        return out
    for p in logs.glob("run-*.log"):
        if now - p.stat().st_mtime > keep_days * 86400:
            p.unlink()
            out.append(p.name)
    return out


def dir_size(p: Path) -> int:
    total = 0
    if not p.exists():
        return 0
    for f in p.rglob("*"):
        try:
            if f.is_file():
                total += f.stat().st_size
        except OSError:
            continue
    return total


def raw_suggestions(store, raw: Path = DATA / "raw", older_days: int = 30) -> list[dict]:
    """종결·기각된 지 오래된 사건의 원본 폴더 — 압축 보관 후보(제안만, 지우지 않음)."""
    out = []
    cutoff = datetime.now() - timedelta(days=older_days)
    for c in store.list(("종결", "기각")):
        try:
            upd = datetime.strptime((c.get("updated") or "")[:19], "%Y-%m-%d %H:%M:%S")
        except ValueError:
            continue
        if upd > cutoff:
            continue
        d = raw / c["nid"]
        if d.exists():
            out.append({"nid": c["nid"], "status": c["status"], "updated": c["updated"], "bytes": dir_size(d)})
    return out


def human_bytes(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.1f}{unit}" if unit != "B" else f"{int(n)}B"
        n /= 1024
    return f"{n:.1f}TB"
