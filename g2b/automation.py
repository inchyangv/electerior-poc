"""로컬 자동 실행 제어와 Work 에이전트용 상태 조회. 외부 발송은 하지 않는다."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
import fcntl
import json
import os
from pathlib import Path
import plistlib
import subprocess
import sys
from uuid import uuid4

ROOT = Path(__file__).resolve().parent.parent
LABEL = "com.electerior.g2b.daily"
PLIST = Path.home() / "Library/LaunchAgents" / f"{LABEL}.plist"
_CURRENT = ContextVar("g2b_run_progress", default=None)


def _read(path: Path) -> dict:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


class Progress:
    def __init__(self, path: Path, args):
        self.path = path
        self.data = {"run_id": os.environ.get("G2B_RUN_ID") or uuid4().hex, "pid": os.getpid(), "started": _now(), "state": "running",
                     "phase": "준비", "steps": [], "mode": {k: bool(getattr(args, k, False)) for k in
                     ("no_collect", "no_scan", "no_llm", "llm_cached_only", "no_send", "no_verify")}}
        self.save()

    def save(self):
        self.data["updated"] = _now()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=2))
        tmp.replace(self.path)

    def complete(self, result: dict):
        attention = result.get("failed") or result.get("collect_alerts") or result.get("llm_alert")
        self.data.update(state="attention" if attention else "completed", phase="완료", finished=_now(),
                         failed=result.get("failed") or [], report_html=result.get("report_html"),
                         today_count=result.get("today_count", 0), pending=result.get("pending", 0))
        self.save()


@contextmanager
def track(path: Path, args):
    progress = Progress(path, args)
    token = _CURRENT.set(progress)
    try:
        yield progress
    except BaseException as exc:
        progress.data.update(state="failed", finished=_now(), error=f"{type(exc).__name__}: {exc}")
        progress.save()
        raise
    finally:
        _CURRENT.reset(token)


def run_id() -> str:
    current = _CURRENT.get()
    return current.data["run_id"] if current else ""


def step(name: str, result: dict | None = None):
    current = _CURRENT.get()
    if current:
        current.data["phase"] = name
        if result:
            current.data["steps"].append({k: result[k] for k in ("name", "status", "message", "seconds")})
        current.save()


def running(lock: Path) -> bool:
    if not lock.exists():
        return False
    with lock.open() as fh:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    return False


def scheduler() -> dict:
    out = {"installed": False, "registered": False, "project_matches": False, "running": False}
    if sys.platform != "darwin":
        return {**out, "error": "launchd 자동 실행은 macOS에서 사용합니다. 다른 환경은 g2b run을 실행하세요."}
    try:
        pl = plistlib.loads(PLIST.read_bytes())
        cal = pl.get("StartCalendarInterval") or {}
        args = pl.get("ProgramArguments") or []
        out.update(installed=True, project_matches=str(ROOT / "scripts/run_daily.sh") in args,
                   hour=cal.get("Hour"), minute=cal.get("Minute"), path=str(PLIST))
        p = subprocess.run(["launchctl", "print", f"gui/{os.getuid()}/{LABEL}"], capture_output=True, text=True, timeout=10)
        info = {}
        for line in p.stdout.splitlines():
            key, sep, value = line.strip().partition(" = ")
            if sep:
                info.setdefault(key, value)
        out.update(registered=p.returncode == 0, running=info.get("state") == "running",
                   pid=info.get("pid"), last_exit=info.get("last exit code"))
    except (OSError, ValueError, plistlib.InvalidFileException, subprocess.TimeoutExpired) as exc:
        out["error"] = str(exc)
    return out


def status(*, data: Path | None = None, with_scheduler: bool = True) -> dict:
    data = data or ROOT / "data"
    current = _read(data / "daily/current_run.json")
    last = _read(data / "daily/last_run.json")
    sched = scheduler() if with_scheduler else {}
    locked = running(data / "run.lock")
    busy = locked or bool(sched.get("running") and sched.get("project_matches"))
    state = "running" if busy else current.get("state") or "idle"
    if not busy and state == "running":
        state = "interrupted"  # 강제 종료·재부팅 후 남은 진행 파일은 실행 중으로 보지 않는다.
    current_result = bool(current.get("run_id") and current["run_id"] == last.get("run_id")
                          and state in ("completed", "attention"))
    result = {"state": state, "running": busy, "current": current,
              "phase": current.get("phase", "준비") if locked else "실행기 시작·마무리" if busy else current.get("phase", ""),
              "last_result_is_current": current_result,
              "last_result": {k: last.get(k) for k in ("run_id", "finished", "failed", "collect_alerts", "llm_alert",
                              "today_count", "review_count", "pending", "report_html", "summary")},
              "log": str(data / "logs" / f"run-{datetime.now():%Y-%m-%d}.log")}
    if with_scheduler:
        result["schedule"] = sched
    return result


def start() -> dict:
    if running(ROOT / "data/run.lock"):
        return {"result": "already_running", "message": "이미 실행 중입니다. 기존 실행을 계속 확인하세요."}
    sched = scheduler()
    if not (sched["registered"] and sched["project_matches"]):
        raise RuntimeError("이 프로젝트의 자동 실행이 등록되지 않았습니다. make install-launchd 후 다시 실행하세요.")
    if sched["running"]:
        return {"result": "already_running", "message": "자동 실행기가 이미 시작됐습니다."}
    # -k 없이 시작한다. 진행 중인 수집을 종료하거나 재시작하지 않는다.
    p = subprocess.run(["launchctl", "kickstart", "-p", f"gui/{os.getuid()}/{LABEL}"],
                       capture_output=True, text=True, timeout=15)
    if p.returncode:
        raise RuntimeError(p.stderr.strip() or "launchd 시작 실패")
    return {"result": "started", "pid": p.stdout.strip(), "message": "전체 실행을 백그라운드로 시작했습니다.",
            "status_command": ".venv/bin/python -m g2b automation status --json"}


def notification(path: Path, expected_id: str, rc: int) -> tuple[str, str, str]:
    """같은 날의 과거 성공 보고를 이번 실패의 성공 알림으로 재사용하지 않는다."""
    title = "나라장터 직접생산 점검"
    if rc == 75:
        return title, "다른 실행이 진행 중이라 건너뜀", ""
    last = _read(path)
    if not expected_id or last.get("run_id") != expected_id:
        return title + " — 실행 실패", f"이번 실행의 보고서가 없습니다(종료 코드 {rc}). 로그를 확인하세요.", ""
    fail = last.get("failed") or []
    alerts = last.get("collect_alerts") or []
    parts = [f"추천 {last.get('today_count', 0)}건 · 검토 {last.get('review_count', 0)}건",
             f"실패 {len(fail)}단계" if fail else "실패 없음"]
    if alerts:
        parts.append("수집 이상: " + alerts[0])
    if last.get("llm_alert"):
        parts.append(last["llm_alert"])
    if rc or fail or alerts or last.get("llm_alert"):
        title += " — 확인 필요"
    return title, " / ".join(parts), last.get("report_html", "") if last.get("open_report") else ""


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("status", "start"))
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        result = start() if args.action == "start" else status()
    except (RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
        parser.exit(1, str(exc) + "\n")
    if args.json or args.action == "start":
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    labels = {"running": "실행 중", "completed": "완료", "attention": "완료·확인 필요", "failed": "실패",
              "interrupted": "중단됨", "idle": "대기"}
    sched = result.get("schedule") or {}
    print("상태: " + labels.get(result["state"], result["state"]))
    if result["running"]:
        print("현재 단계: " + result["phase"])
    if sched.get("registered") and sched.get("project_matches"):
        print(f"자동 실행: 매일 {sched['hour']:02}:{sched['minute']:02} (이 Mac의 시간대)")
    else:
        print("자동 실행: 미등록 또는 다른 프로젝트 — make install-launchd")
    last = result["last_result"]
    if last.get("finished"):
        print(f"마지막 보고: {last['finished']} · 추천 {last.get('today_count', 0)}건 · 검토 {last.get('review_count') or 0}건")
        print("보고서: " + str(last.get("report_html") or ""))
    if result["state"] in ("interrupted", "failed"):
        print("이번 실행은 완료되지 않았습니다. 마지막 보고는 이전 결과일 수 있습니다.")
    print("로그: " + result["log"])
