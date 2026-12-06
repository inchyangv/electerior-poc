"""로컬 운영 대시보드. 조회와 사람이 선택한 검토·송부 기록을 제공한다."""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import mimetypes
from pathlib import Path
import re
import secrets
import sqlite3
import threading
import time
from urllib.parse import quote, unquote, urlsplit

from . import automation, cases, config, monitor, priority, scope

ROOT = Path(__file__).resolve().parent.parent
STATIC = Path(__file__).with_name("dashboard_static")
NID = re.compile(r"[A-Za-z0-9_-]+")
REPORT = re.compile(r"\d{4}-\d{2}-\d{2}\.(html|md)")
DRAFTS = {"review.md", "opinion.txt", "report_pps.txt", "baseline.txt"} | {
    f"{name}.{ext}" for name in ("letter_agency", "letter_sme", "letter_pps", "opinion_letter")
    for ext in ("md", "docx")
}
ATTACHMENTS = {".pdf", ".hwp", ".hwpx", ".doc", ".docx", ".xls", ".xlsx", ".xlsb",
               ".ppt", ".pptx", ".txt", ".zip", ".7z", ".rar", ".png", ".jpg", ".jpeg"}


class ReadStore(cases.Store):
    """조회 메서드만 재사용한다. 스키마 생성·마이그레이션은 실행하지 않는다."""

    def __init__(self, path: Path):
        self.path = path
        self.db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA query_only = ON")


def read_json(path: Path) -> dict:
    if not path.exists():
        return {}
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError("JSON object expected")
    return value


def file_url(relative: str) -> str:
    return "/files/" + quote(relative, safe="/")


def allowed_file(data: Path, relative: str) -> Path:
    """공문·근거 첨부·일일 보고만 공개한다. 상위 이동과 symlink 탈출을 거부한다."""
    parts = relative.split("/")
    if any(p in ("", ".", "..") or "\\" in p or "\0" in p for p in parts):
        raise FileNotFoundError
    valid = (len(parts) == 2 and parts[0] == "daily" and REPORT.fullmatch(parts[1]))
    if len(parts) >= 3 and parts[0] == "letters" and NID.fullmatch(parts[1]):
        valid = (len(parts) == 3 and parts[2] in DRAFTS) or (
            len(parts) >= 4 and parts[2] == "attachments" and Path(parts[-1]).suffix.lower() in ATTACHMENTS)
    if not valid:
        raise FileNotFoundError
    path = data.joinpath(*parts).resolve()
    if not path.is_relative_to(data.resolve()) or not path.is_file():
        raise FileNotFoundError
    # data 아래의 다른 폴더로 향하는 링크도 공개 대상을 늘리지 않는다.
    if path != data.resolve().joinpath(*parts):
        raise FileNotFoundError
    return path


def documents(data: Path, nid: str) -> list[dict]:
    if not NID.fullmatch(nid):
        return []
    folder = data / "letters" / nid
    paths = [folder / name for name in sorted(DRAFTS)]
    attachments = folder / "attachments"
    if attachments.is_dir() and not attachments.is_symlink():
        paths.extend(sorted(attachments.rglob("*")))
    out = []
    for path in paths:
        relative = path.relative_to(data).as_posix()
        try:
            safe = allowed_file(data, relative)
        except (OSError, ValueError):
            continue
        out.append({"name": path.relative_to(folder).as_posix(), "url": file_url(relative),
                    "size": safe.stat().st_size, "kind": "근거 원본" if "attachments" in path.parts else "공문·메모"})
    return out


def case_row(case: dict, finding: dict, now: datetime | None = None) -> dict:
    p = priority.compute(case, finding, now=now)
    return {"nid": case["nid"], "title": case.get("title") or case["nid"],
            "agency": case.get("agency") or "기관 미상", "status": case["status"],
            "grade": finding.get("grade") or case.get("grade") or "-",
            "level": p["level"], "why": p["why"], "missing": p["missing"], "ok": p["ok"],
            "hours": p["hours_left"], "deadline": p["deadline"],
            "time_left": priority.fmt_hours(p["hours_left"]), "held": bool(case.get("held")),
            "updated": case.get("updated") or "", "outcome": case.get("outcome") or "", "kind": case.get("kind") or "공문"}


def build_snapshot(data: Path, *, with_scheduler: bool = True, now: datetime | None = None) -> dict:
    now = now or datetime.now()
    # 쓰는 중인 JSON을 빈 결과로 오인하지 않도록 먼저 검증한다.
    read_json(data / "daily/current_run.json")
    read_json(data / "daily/last_run.json")
    findings = read_json(data / "findings_g2b.json")
    if any(not isinstance(v, dict) for v in findings.values()):
        raise ValueError("Invalid finding record")
    run = automation.status(data=data, with_scheduler=with_scheduler)
    current, last = run["current"], run["last_result"]
    rows, monitoring = [], []
    excluded = 0
    if (data / "cases.db").exists():
        with ReadStore(data / "cases.db") as store:
            # 전체 요청을 같은 DB 스냅샷에서 읽는다.
            store.db.execute("BEGIN")
            for case in store.list(include_excluded=True):
                finding = findings.get(case["nid"], {})
                frozen = case.get("scope_kind") and case["status"] in (*cases.ACTIVE, "종결")
                if case.get("scope_excluded") or not (scope.included(finding) or frozen):
                    excluded += 1
                    continue
                rows.append(case_row(case, finding, now))
            visible = {r["nid"] for r in rows}
            # 일일 보고·CLI 와 같은 회신 기한([letter] reply_days, 0이면 기한 없음)을 쓴다
            monitoring = [r for r in monitor.rows(store, now=now, reply_days=config.load().letter.reply_days)
                          if r["nid"] in visible]
    rows.sort(key=lambda r: (r["status"] not in ("검토대기", "승인"),
                            *priority.sort_key({"level": r["level"], "hours_left": r["hours"]})))
    queue = [r for r in rows if r["status"] in ("검토대기", "승인")]
    levels = Counter(r["level"] for r in queue)
    undecidable = []
    for nid, finding in findings.items():
        if finding.get("undecidable"):
            meta = finding.get("meta") or {}
            undecidable.append({"nid": nid, "title": meta.get("bidNtceNm") or nid,
                                "agency": meta.get("dminsttNm") or meta.get("ntceInsttNm") or "기관 미상",
                                "reason": str(finding["undecidable"])})
    reasons = Counter(r["reason"] for r in undecidable)
    reports = []
    for path in sorted((data / "daily").glob("*.html"), reverse=True):
        if REPORT.fullmatch(path.name):
            try:
                allowed_file(data, f"daily/{path.name}")
            except (OSError, ValueError):
                continue
            reports.append({"day": path.stem, "url": file_url(f"daily/{path.name}")})
    report_url = None
    if run["last_result_is_current"] and last.get("report_html"):
        name = Path(last["report_html"]).name
        report_url = next((r["url"] for r in reports if f"{r['day']}.html" == name), None)
    schedule = run.get("schedule") or {}
    result = {"generated_at": now.isoformat(timespec="seconds"),
              "data_updated_at": datetime.fromtimestamp((data / "findings_g2b.json").stat().st_mtime).isoformat(timespec="seconds")
              if (data / "findings_g2b.json").exists() else None,
              "run": {"state": run["state"], "running": run["running"], "phase": run["phase"],
                      "started": current.get("started"), "finished": current.get("finished"),
                      "steps": current.get("steps") or [], "last_result_is_current": run["last_result_is_current"],
                      "report_url": report_url,
                      "result": {k: last.get(k) for k in ("finished", "today_count", "review_count", "failed")}
                      if run["last_result_is_current"] else None,
                      "schedule": {k: schedule.get(k) for k in ("registered", "project_matches", "hour", "minute")}},
              "counts": {"notices": len(findings), "in_scope": sum(scope.included(v) for v in findings.values()),
                         "undecidable": len(undecidable), "queue": len(queue), "recommended": levels["추천"],
                         "review": levels["검토"], "reference": levels["참고"], "excluded": excluded,
                         "monitoring": sum(r["status"] in cases.ACTIVE for r in rows),
                         "closed": sum(r["status"] == "종결" for r in rows)},
              "cases": rows, "monitoring": monitoring, "reports": reports,
              "undecidable_reasons": [{"reason": k, "count": v} for k, v in reasons.most_common()],
              "undecidable": undecidable}
    return result


class Dashboard:
    def __init__(self, data: Path, *, with_scheduler: bool = True, read_only: bool = False):
        self.data = data.resolve()
        self.with_scheduler = with_scheduler
        self.lock = threading.Lock()
        self.cached = None
        self.cached_at = 0.0
        self.read_only = read_only
        self.csrf_token = secrets.token_urlsafe(32)

    def snapshot(self) -> dict:
        with self.lock:
            if self.cached is None or time.monotonic() - self.cached_at > 5:
                self.cached = build_snapshot(self.data, with_scheduler=self.with_scheduler)
                self.cached_at = time.monotonic()
            return self.cached

    def detail(self, nid: str) -> dict:
        from . import dashboard_actions

        if not NID.fullmatch(nid):
            raise FileNotFoundError
        if not (self.data / "cases.db").exists():
            raise FileNotFoundError
        v = read_json(self.data / "findings_g2b.json").get(nid) or {}
        llm = v.get("llm") or {}
        history = []
        with ReadStore(self.data / "cases.db") as store:
            store.db.execute("BEGIN")
            case = store.get(nid)
            frozen = case and case.get("scope_kind") and case["status"] in (*cases.ACTIVE, "종결")
            if not case or case.get("scope_excluded") or not (scope.included(v) or frozen):
                raise FileNotFoundError
            row = case_row(case, v)
            revision = dashboard_actions.revision(store, case, v, self.data)
            for h in store.history(nid):
                history.append({k: h.get(k) for k in ("at", "action", "from_status", "to_status", "reason")})
        quotes = [{"source": name, "text": text, "kind": "직접생산 참가자격"}
                  for name, text in scope.direct_quotes(v)]
        quotes.extend({"source": h.get("source") or "", "text": h.get("snippet") or "", "kind": "규칙 탐지 근거"}
                      for h in v.get("hits") or [] if h.get("snippet"))
        quotes.extend({"source": q.get("file") or "", "text": q.get("text") or "", "kind": "AI 인용 근거"}
                      for q in llm.get("quotes") or [] if q.get("text"))
        return {**row, "quotes": quotes, "documents": documents(self.data, nid), "history": history,
                "revision": revision, "csrf_token": self.csrf_token,
                "actions": [] if self.read_only else dashboard_actions.available(case), "read_only": self.read_only,
                "llm": {k: llm.get(k) for k in ("verdict", "ok", "agree", "n_votes", "reason", "reasoning")},
                "counter_signals": v.get("counter_signals") or []}

    def act(self, nid: str, payload: dict) -> dict:
        from .dashboard_actions import ActionError, perform

        if self.read_only:
            raise ActionError("조회 전용으로 실행 중입니다.", 403)
        with self.lock:
            try:
                return perform(self.data, nid, payload)
            finally:
                self.cached = None


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address: tuple, dashboard: Dashboard):
        self.dashboard = dashboard
        super().__init__(address, Handler)


class Handler(BaseHTTPRequestHandler):
    server_version = "G2BLocal"

    def log_message(self, fmt, *args):
        pass  # 공고명·문서 경로를 액세스 로그에 기록하지 않는다.

    def respond(self, status: int, body: bytes, content_type: str, *, download: str = "", report: bool = False):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'"
                         if report else "default-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'")
        if download:
            self.send_header("Content-Disposition", "attachment; filename*=UTF-8''" + quote(download, safe=""))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def json(self, value, status=200):
        self.respond(status, json.dumps(value, ensure_ascii=False).encode(), "application/json; charset=utf-8")

    def local_request(self) -> bool:
        port = self.server.server_port
        allowed = {f"127.0.0.1:{port}", f"localhost:{port}"}
        if port == 80:
            allowed.update(("127.0.0.1", "localhost"))
        host = self.headers.get("Host", "").lower()
        origin = self.headers.get("Origin")
        # 사용자가 외부 페이지에서 로컬 링크를 누르는 최상위 이동은 허용한다.
        user_navigation = (self.headers.get("Sec-Fetch-Mode") == "navigate"
                           and self.headers.get("Sec-Fetch-Dest") == "document"
                           and self.headers.get("Sec-Fetch-User") == "?1")
        return (host in allowed and (not origin or origin == f"http://{host}")
                and (self.headers.get("Sec-Fetch-Site") != "cross-site" or user_navigation))

    def do_GET(self):
        if not self.local_request():
            return self.json({"error": "로컬 대시보드 주소로 접속해 주세요."}, 403)
        try:
            path = unquote(urlsplit(self.path).path)
            if path == "/api/dashboard":
                return self.json(self.server.dashboard.snapshot())
            if path.startswith("/api/cases/"):
                return self.json(self.server.dashboard.detail(path.removeprefix("/api/cases/")))
            if path.startswith("/files/"):
                relative = path.removeprefix("/files/")
                attachment_index = re.fullmatch(r"letters/([A-Za-z0-9_-]+)/attachments/", relative)
                if attachment_index:
                    nid = attachment_index[1]
                    docs = [d for d in documents(self.server.dashboard.data, nid) if d["kind"] == "근거 원본"]
                    if not docs:
                        raise FileNotFoundError
                    body = ('<!doctype html><html lang="ko"><meta charset="utf-8">'
                            '<meta name="viewport" content="width=device-width,initial-scale=1">'
                            '<title>근거 원본</title><h1>근거 원본</h1><ul>'
                            + "".join(f'<li><a href="{escape(d["url"], quote=True)}">{escape(d["name"])}</a></li>' for d in docs)
                            + '</ul></html>')
                    return self.respond(200, body.encode(), "text/html; charset=utf-8", report=True)
                file = allowed_file(self.server.dashboard.data, relative)
                ext = file.suffix.lower()
                mime = "text/plain; charset=utf-8" if ext in (".md", ".txt") else mimetypes.guess_type(file.name)[0] or "application/octet-stream"
                return self.respond(200, file.read_bytes(), mime,
                                    download=file.name if ext not in (".html", ".md", ".txt", ".pdf") else "",
                                    report=ext == ".html")
            assets = {"/": "index.html", "/app.css": "app.css", "/app.js": "app.js", "/favicon.svg": "favicon.svg"}
            if path not in assets:
                raise FileNotFoundError
            asset = STATIC / assets[path]
            mime = {".html": "text/html", ".css": "text/css", ".js": "text/javascript", ".svg": "image/svg+xml"}[asset.suffix]
            return self.respond(200, asset.read_bytes(), mime + "; charset=utf-8")
        except FileNotFoundError:
            self.json({"error": "문서 또는 사건을 찾을 수 없습니다."}, 404)
        except (OSError, ValueError, sqlite3.Error, KeyError, TypeError):
            self.json({"error": "운영 데이터를 읽지 못했습니다. 파일 갱신 중일 수 있으므로 잠시 후 새로고침해 주세요."}, 503)
        except Exception as exc:  # noqa: BLE001 — 예상 밖 형식의 수집 데이터 등에도 응답 없이 끊지 않는다
            self.log_error("조회 처리 오류: %s: %s", type(exc).__name__, exc)
            self.json({"error": "화면 자료를 만드는 중 오류가 났습니다. 터미널의 대시보드 로그를 확인해 주세요."}, 500)

    do_HEAD = do_GET

    def do_POST(self):
        from .dashboard_actions import ActionError

        if not self.local_request() or self.headers.get("Origin") != f"http://{self.headers.get('Host')}":
            return self.json({"error": "로컬 대시보드 화면에서 변경해 주세요."}, 403)
        if not secrets.compare_digest(self.headers.get("X-G2B-CSRF", "").encode(), self.server.dashboard.csrf_token.encode()):
            return self.json({"error": "페이지를 새로고침한 뒤 다시 시도해 주세요."}, 403)
        match = re.fullmatch(r"/api/cases/([A-Za-z0-9_-]+)/actions", urlsplit(self.path).path)
        if not match:
            return self.json({"error": "지원하지 않는 변경 경로입니다."}, 405)
        if self.headers.get_content_type() != "application/json" or self.headers.get("Transfer-Encoding"):
            return self.json({"error": "JSON 요청만 지원합니다."}, 415)
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if size <= 0 or size > 16384:
                return self.json({"error": "요청 크기를 확인해 주세요."}, 413)
            self.connection.settimeout(10)
            payload = json.loads(self.rfile.read(size))
            result = self.server.dashboard.act(match[1], payload)
            return self.json(result)
        except ActionError as exc:
            self.json({"error": str(exc)}, exc.status)
        except FileNotFoundError:
            self.json({"error": "사건 또는 공문 파일을 찾을 수 없습니다."}, 404)
        except (ValueError, TypeError):
            self.json({"error": "요청 형식을 확인해 주세요."}, 400)
        except (OSError, sqlite3.Error):
            self.json({"error": "변경을 완료하지 못했습니다. 최신 처리 이력을 확인한 뒤 다시 시도해 주세요."}, 503)
        except Exception as exc:  # noqa: BLE001 — DB 는 되돌아간다. 응답 없이 끊지 않고 이력 확인을 안내한다
            self.log_error("변경 처리 오류: %s: %s", type(exc).__name__, exc)
            self.json({"error": "변경 중 예상하지 못한 오류가 났습니다. 저장되지 않았을 수 있으니 처리 이력을 확인해 주세요."}, 500)

    def unsupported_write(self):
        self.json({"error": "지원하지 않는 요청입니다."}, 405)

    do_PUT = unsupported_write
    do_DELETE = unsupported_write
    do_PATCH = unsupported_write


def main(argv=None):
    ap = argparse.ArgumentParser(description="직접생산 점검 로컬 대시보드")
    ap.add_argument("--port", type=int, default=8765, help="로컬 포트(기본 8765)")
    ap.add_argument("--read-only", action="store_true", help="조회 전용으로 실행(검토·송부 기록 비활성화)")
    args = ap.parse_args(argv)
    if not 1 <= args.port <= 65535:
        ap.error("포트는 1~65535 사이여야 합니다.")
    try:
        server = Server(("127.0.0.1", args.port), Dashboard(ROOT / "data", read_only=args.read_only))
    except OSError as exc:
        ap.exit(1, f"대시보드를 시작하지 못했습니다: {exc}\n다른 포트: make dashboard PORT=8766\n")
    print(f"로컬 대시보드: http://127.0.0.1:{server.server_port}\n종료하려면 Ctrl+C를 누르세요.", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
