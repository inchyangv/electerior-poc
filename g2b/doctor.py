"""운영 점검: python -m g2b doctor

의존 도구(Chromium, tesseract kor, pdftotext), .env·config.toml, 발송 준비, 마지막 실행 결과, launchd 등록, 디스크 사용량,
로그 보존, 원본(data/raw) 정리 제안을 한 번에 본다. 아무것도 고치거나 지우지 않는다. 문제가 하나라도 있으면 종료 코드 1.
"""
from __future__ import annotations

import fcntl
import importlib
import json
import os
import plistlib
import shutil
import subprocess
import time
from datetime import datetime
from pathlib import Path

from . import config as _config
from . import ops

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
LABEL = "com.electerior.g2b.daily"
PLIST = Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"

OK, WARN, BAD = "정상", "주의", "문제"


class Report:
    def __init__(self):
        self.rows: list[tuple[str, str, str]] = []

    def add(self, level: str, item: str, detail: str = ""):
        self.rows.append((level, item, detail))

    def print(self):
        cur = None
        for level, item, detail in self.rows:
            sec = item.split(":", 1)[0]
            if sec != cur:
                print(f"\n[{sec}]")
                cur = sec
            mark = {OK: "  ✓", WARN: "  !", BAD: "  ✗"}[level]
            print(f"{mark} {item.split(':', 1)[-1].strip():28} {detail}")
        n_bad = sum(1 for r in self.rows if r[0] == BAD)
        n_warn = sum(1 for r in self.rows if r[0] == WARN)
        print(f"\n문제 {n_bad} · 주의 {n_warn} · 정상 {len(self.rows) - n_bad - n_warn}")
        return n_bad


def llm_backend() -> dict:
    """llm_judge.backend_info() 가 있으면 그것, 없으면 API 키 유무만."""
    try:
        from . import llm_judge

        fn = getattr(llm_judge, "backend_info", None)
        if fn:
            return fn()
    except Exception as e:  # noqa: BLE001
        return {"backend": None, "available": False, "detail": f"확인 실패: {e}"}
    key = bool(os.environ.get("ANTHROPIC_API_KEY"))
    return {"backend": "api" if key else None, "available": key, "detail": "ANTHROPIC_API_KEY" + (" 있음" if key else " 없음")}


def login_expiry(info: dict, now: datetime | None = None) -> tuple[str, str]:
    """Claude 명령줄 로그인 만료일(llm_judge.backend_info() 가 주면). 14일 이내면 주의, 지났으면 문제."""
    raw = next((info.get(k) for k in ("login_expires", "expires_at", "token_expires", "auth_expires") if info.get(k)), None)
    if not raw:
        return OK, "정보 없음(llm_judge.backend_info() 가 만료일을 주지 않음)"
    try:
        exp = datetime.fromisoformat(str(raw).replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        return WARN, f"만료일 형식을 읽지 못함: {raw}"
    days = (exp - (now or datetime.now())).total_seconds() / 86400
    if days < 0:
        return BAD, f"{exp:%Y-%m-%d} 에 만료됨 — claude 로그인 다시 하기"
    return (WARN if days <= 14 else OK), f"{exp:%Y-%m-%d} ({days:.0f}일 남음)" + (" — 곧 만료, 다시 로그인" if days <= 14 else "")


def check_tools(r: Report):
    for mod, need in (("playwright", True), ("docx", True), ("pypdf", True), ("olefile", True), ("openpyxl", True),
                      ("anthropic", False)):
        try:
            importlib.import_module(mod)
            r.add(OK, f"도구: {mod}", "설치됨")
        except ImportError:
            r.add(BAD if need else WARN, f"도구: {mod}", "없음 — make setup" if need else "없음(LLM 판정 쓸 때 필요)")
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            exe = p.chromium.executable_path
        r.add(OK if Path(exe).exists() else BAD, "도구: Chromium",
              "있음" if Path(exe).exists() else "없음 — .venv/bin/playwright install chromium")
    except Exception as e:  # noqa: BLE001
        r.add(BAD, "도구: Chromium", f"확인 실패: {type(e).__name__}: {str(e)[:80]}")
    try:
        from . import ocr

        ok, msg = ocr.status()
        r.add(OK if ok else WARN, "도구: tesseract", msg + ("" if ok else " — 스캔본은 읽지 못함(brew install tesseract tesseract-lang)"))
    except Exception as e:  # noqa: BLE001
        r.add(WARN, "도구: tesseract", f"확인 실패: {e}")
    r.add(OK if shutil.which("pdftotext") else WARN, "도구: pdftotext",
          "있음" if shutil.which("pdftotext") else "없음 — pypdf 로 대신 읽음(brew install poppler 권장)")


def check_refdata(r: Report):
    from . import competition

    c = competition.info()
    if c["ok"]:
        r.add(OK, "기준 자료: 경쟁제품 목록", f"{c['count']}개 · {c['updated']} · {c['path']}")
    else:
        r.add(BAD, "기준 자료: 경쟁제품 목록", c["error"] + " — 없으면 M 판정이 하나도 나오지 않는다")


def check_settings(r: Report, cfg: _config.Config):
    env = _config.ENV_PATH
    if env.exists():
        mode = env.stat().st_mode & 0o777
        r.add(OK if mode & 0o077 == 0 else WARN, "설정: .env", "있음" + ("" if mode & 0o077 == 0 else f" — 권한 {oct(mode)} (chmod 600 권장)"))
    else:
        r.add(WARN, "설정: .env", "없음 — cp .env.example .env")
    r.add(OK if cfg.path else WARN, "설정: config.toml", cfg.path or "없음 — 기본값 사용(발송 꺼짐)")
    r.add(OK if cfg.run.verify else WARN, "설정: 시정 모니터링",
          f"켜짐 · 실행당 {cfg.run.verify_max}건, 송부·확인중 사건 대상" if cfg.run.verify
          else "꺼짐 — [run] verify = true로 송부 이후 추적을 켤 수 있음")
    sc = cfg.send
    from .send import channel_missing, testing_sender
    info = llm_backend()
    r.add(OK if info.get("available") else (WARN if sc.require_llm else OK), "설정: LLM 2차 판정",
          f"백엔드 {info.get('backend') or '없음'}(요청 {info.get('requested', 'auto')}) — {info.get('detail', '')}"
          + f" · 하루 상한 {cfg.run.llm_max}건"
          + ("" if info.get("available") or not sc.require_llm else " — 실제 자동 승인은 모두 보류(require_llm)"))
    level, msg = login_expiry(info)
    r.add(level, "설정: LLM 로그인 만료", msg)

    if not sc.enabled:
        r.add(OK, "발송: 상태", "꺼짐(send.enabled=false)")
        todo = [f"채널 {sc.channel}: " + ", ".join(m) for m in [channel_missing(cfg)] if m]
        if testing_sender(cfg):
            todo.append("보내는 주소가 @resend.dev — 실제 발송 전 인증한 도메인 주소로")
        miss = cfg.sender_missing()
        if miss:
            todo.append("발신 정보(.env G2B_SENDER_*): " + ", ".join(miss))
        r.add(OK if not todo else WARN, "발송: 켜기 전 준비",
              "모두 됨 — 시험 전환(G2B_SEND_REDIRECT_TO)을 넣고 [send] enabled = true" if not todo else " / ".join(todo))
        f = cfg.follow
        r.add(OK, "후속: 재요청·자동 종결",
              (f"재요청 송부 {f.remind_after_days}일 뒤·간격 {f.remind_interval_days}일·최대 {f.remind_max}회" if f.remind else "재요청 꺼짐")
              + (" · 시정 분명하면 자동 종결" if f.auto_close else " · 자동 종결 꺼짐")
              + " — 발송이 꺼져 있으면 재요청은 초안만")
    else:
        miss = channel_missing(cfg)
        r.add(BAD if miss else OK, "발송: 채널", f"{sc.channel}" + (f" — 빠짐: {', '.join(miss)}" if miss else " 준비됨"))
        if sc.redirect_to:
            r.add(WARN, "발송: 시험 수신 전환", "켜짐 — 모든 발송이 시험 주소로만 간다(실제 발송 전 비울 것)")
        else:
            r.add(OK, "발송: 시험 수신 전환", "꺼짐 — 실제 수신자에게 간다")
            if testing_sender(cfg):
                r.add(BAD, "발송: 보내는 주소", "Resend 시험 주소(@resend.dev) — 실제 수신자에게 보낼 수 없음")
            miss = cfg.sender_missing()
            r.add(BAD if miss else OK, "발송: 발신 정보", ("빠짐: " + ", ".join(miss)) if miss else "모두 있음")


def check_last_run(r: Report):
    from . import automation

    state = automation.status(data=DATA, with_scheduler=False)
    if state["state"] in ("failed", "interrupted"):
        r.add(BAD, "실행: 최근 작업 중단", f"{state['state']} — {state['current'].get('phase', '?')}, 이전 완료 보고와 구분 필요")
    elif state["running"]:
        r.add(OK, "실행: 진행 단계", state["current"].get("phase", "준비"))
    p = DATA / "daily" / "last_run.json"
    if not p.exists():
        r.add(WARN, "실행: 마지막 실행", "기록 없음")
        return
    try:
        j = json.loads(p.read_text())
    except ValueError:
        r.add(BAD, "실행: 마지막 실행", "last_run.json 을 읽지 못함")
        return
    fin = j.get("finished", "")
    try:
        age_h = (datetime.now() - datetime.fromisoformat(fin)).total_seconds() / 3600
    except ValueError:
        age_h = None
    r.add(WARN if age_h is None or age_h > 26 else OK, "실행: 마지막 실행",
          f"{fin}" + (f" ({age_h:.0f}시간 전)" if age_h is not None else "") + (" — 하루 넘게 안 돌았음" if age_h and age_h > 26 else ""))
    fail = j.get("failed") or []
    r.add(BAD if fail else OK, "실행: 실패 단계", ", ".join(fail) or "없음")
    al = j.get("collect_alerts") or []
    r.add(BAD if al else OK, "실행: 수집 이상", " / ".join(al) or "없음")
    c = int(j.get("consecutive_failures") or 0)
    r.add(BAD if c >= 2 else OK, "실행: 연속 실패·이상", f"{c}회")
    st = ops.load_state().get("collect") or {}
    if st.get("backlog_since"):
        r.add(WARN, "실행: 밀린 수집", f"{st['backlog_since']} 부터 다음 실행이 이어받음")
    lock = DATA / "run.lock"
    if lock.exists():
        with open(lock) as fh:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                r.add(OK, "실행: 잠금", "진행 중인 실행 없음")
            except BlockingIOError:
                r.add(WARN, "실행: 잠금", "지금 실행 중")


def check_launchd(r: Report):
    if not PLIST.exists():
        r.add(WARN, "자동 실행: plist", f"없음 — make install-launchd ({PLIST})")
    else:
        try:
            pl = plistlib.loads(PLIST.read_bytes())
            args = pl.get("ProgramArguments") or []
            ok = any(str(ROOT) in str(a) for a in args)
            cal = pl.get("StartCalendarInterval") or {}
            r.add(OK if ok else BAD, "자동 실행: plist",
                  f"매일 {cal.get('Hour', '?'):02}:{cal.get('Minute', 0):02}" + ("" if ok else f" — 다른 경로를 가리킴: {args}"))
        except Exception as e:  # noqa: BLE001
            r.add(BAD, "자동 실행: plist", f"읽기 실패: {e}")
    try:
        p = subprocess.run(["launchctl", "print", f"gui/{os.getuid()}/{LABEL}"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired) as e:
        r.add(WARN, "자동 실행: 등록", f"launchctl 확인 실패: {e}")
        return
    if p.returncode != 0:
        r.add(BAD if PLIST.exists() else WARN, "자동 실행: 등록", "launchd 에 등록 안 됨")
        return
    info = {}
    for line in p.stdout.splitlines():
        if "=" in line:
            k, _, v = line.strip().partition("=")
            info.setdefault(k.strip(), v.strip())
    code = info.get("last exit code", "")
    r.add(OK if code in ("0", "(never exited)", "") else WARN, "자동 실행: 등록",
          f"state={info.get('state', '?')} last exit code={code or '-'} runs={info.get('runs', '-')}")


def check_disk(r: Report, cfg: _config.Config):
    du = shutil.disk_usage(ROOT)
    free_gb = du.free / 1e9
    r.add(BAD if free_gb < 5 else (WARN if free_gb < 20 else OK), "디스크: 여유", f"{free_gb:.1f}GB")
    sizes = {name: ops.dir_size(DATA / name) for name in ("raw", "text", "parse_cache", "ocr_cache", "letters", "outbox", "logs", "detail")}
    raw_gb = sizes["raw"] / 1e9
    r.add(WARN if raw_gb > float(cfg.run.raw_warn_gb) else OK, "디스크: data 사용량",
          " / ".join(f"{k} {ops.human_bytes(v)}" for k, v in sizes.items()))
    logs = DATA / "logs"
    old = [p for p in logs.glob("run-*.log") if time.time() - p.stat().st_mtime > cfg.run.log_keep_days * 86400] if logs.is_dir() else []
    r.add(OK if not old else WARN, "디스크: 로그 보존", f"{cfg.run.log_keep_days}일 지난 실행 로그 {len(old)}개(다음 run 이 정리)")
    try:
        from . import cases as C

        with C.open_store() as s:
            sug = ops.raw_suggestions(s)
            cnt = s.counts()
        total = sum(x["bytes"] for x in sug)
        r.add(OK, "디스크: 원본 정리 제안", (f"종결·기각 후 30일 지난 사건 원본 {len(sug)}건 {ops.human_bytes(total)} — 압축 보관 후보(자동으로 지우지 않음)"
                                     if sug else "해당 없음"))
        r.add(OK, "사건: 현황", " / ".join(f"{k} {v}" for k, v in cnt.items()) or "없음")
    except Exception as e:  # noqa: BLE001
        r.add(WARN, "사건: 현황", f"확인 실패: {e}")


def main(argv=None) -> int:
    cfg = _config.load()
    r = Report()
    check_tools(r)
    check_refdata(r)
    check_settings(r, cfg)
    check_last_run(r)
    check_launchd(r)
    check_disk(r, cfg)
    return 1 if r.print() else 0
