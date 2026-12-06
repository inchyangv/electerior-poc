"""시정 요청 사건 대장(SQLite: data/cases.db) + 수정 여부 확인(3단계).

  python -m g2b cases list [--status 검토대기]
  python -m g2b cases show <공고번호-차수>
  python -m g2b cases open <공고번호-차수>       # 탐지 결과로 사건 등록 → 검토대기(초안 생성)
  python -m g2b cases sent <공고번호-차수> [--via 문서24] [--note ...]
                                                # 사람이 review 에서 승인하고, 직접 송부한 뒤 기록
  python -m g2b cases verify [--nid ...] [--max 5]   # 송부·확인중 사건의 공고를 다시 열어 수정 여부 판정
  python -m g2b cases diff <이전 차수 id> <새 차수 id>  # 로컬 텍스트로 차이 요약(네트워크 없음)
  python -m g2b cases migrate                   # data/cases.json → data/cases.db (처음 열 때 자동)

상태: 탐지 → 검토대기 → 승인 | 기각 → 송부 → 확인중 → 종결(정정됨/취소됨/미수정 마감)
- '승인'은 review 에서 사람이, 또는 send.enabled=true 일 때 정책(send.py, 행위자 auto-policy)이 한다.
- '송부'는 승인된 건만: 사람이 직접 보내고 cases sent 로 기록하거나, send.py 가 이메일 전송에 성공했을 때.
- 이 모듈은 직접 전송하지 않는다(전송은 g2b/send.py 한 곳).
"""
from __future__ import annotations

import argparse
import difflib
import json
import re
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
CASES = DATA / "cases.json"          # 예전 형식(이전 후에도 지우지 않음)
DB = DATA / "cases.db"
RECHECK = DATA / "recheck"
TEXT = DATA / "text" / "g2b"
RAW = DATA / "raw"
DETAIL = DATA / "detail"
FINDINGS = DATA / "findings_g2b.json"

# ---------------------------------------------------------------- 상태 기계

STATES = ("탐지", "검토대기", "승인", "기각", "송부", "확인중", "종결")
OUTCOMES = ("정정됨", "취소됨", "미수정 마감")
TRANSITIONS: dict[str | None, set[str]] = {
    None: {"탐지"},
    "탐지": {"검토대기"},
    "검토대기": {"승인", "기각"},
    "승인": {"송부"},
    "송부": {"확인중"},
    "확인중": {"종결"},
    "기각": set(),
    "종결": set(),
}
HUMAN_ONLY = {"승인", "송부"}  # transition() 으로는 갈 수 없고 approve()/auto_approve()/mark_sent() 로만
AUTO_ACTOR = "auto-policy"
ACTIVE = ("송부", "확인중")    # verify 대상


class TransitionError(Exception):
    pass


class SendReserved(Exception):
    """발송 예약 거부: 이미 보냈거나(보내는 중·결과 불명 포함) 일일 한도에 닿음."""


# 실제 수신자 발송에서 '보낸 것'으로 보는 상태: 보내는 중(sending), 보냄(sent), 결과 불명(unknown — 사람이 해소)
ACTIVE_SEND = ("sending", "sent", "unknown")


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _norm(s: str) -> str:
    from .evidence import norm

    return norm(s)


SCHEMA = """
CREATE TABLE IF NOT EXISTS cases (
  nid TEXT PRIMARY KEY, biz_no TEXT, base_order TEXT, grade TEXT, title TEXT, agency TEXT,
  evidence TEXT, status TEXT NOT NULL, outcome TEXT, deadline TEXT, docno TEXT, letter_dir TEXT,
  created TEXT, updated TEXT, sent_at TEXT, sent_via TEXT, last_check TEXT, last_verdict TEXT, note TEXT
);
CREATE TABLE IF NOT EXISTS history (
  id INTEGER PRIMARY KEY AUTOINCREMENT, nid TEXT NOT NULL, at TEXT NOT NULL,
  from_status TEXT, to_status TEXT, action TEXT, actor TEXT, reason TEXT, detail TEXT
);
CREATE TABLE IF NOT EXISTS checks (
  id INTEGER PRIMARY KEY AUTOINCREMENT, nid TEXT NOT NULL, at TEXT NOT NULL,
  rows TEXT, verdict TEXT, diff TEXT
);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS sends (
  id INTEGER PRIMARY KEY AUTOINCREMENT, nid TEXT NOT NULL, at TEXT NOT NULL, mode TEXT NOT NULL,
  recipient TEXT, bcc TEXT, message_id TEXT, sha256 TEXT, status TEXT NOT NULL, error TEXT, eml TEXT
);
CREATE INDEX IF NOT EXISTS ix_sends_nid ON sends(nid);
CREATE UNIQUE INDEX IF NOT EXISTS ux_sends_active ON sends(nid) WHERE mode='smtp' AND status IN ('sending','sent','unknown');
CREATE TABLE IF NOT EXISTS docno_seq (year INTEGER PRIMARY KEY, seq INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS ix_cases_biz ON cases(biz_no);
CREATE INDEX IF NOT EXISTS ix_hist_nid ON history(nid);
"""


class Store:
    def __init__(self, path: str | Path = DB):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(self.path), timeout=30)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        cols = {r[1] for r in self.db.execute("PRAGMA table_info(cases)")}
        if "auto_hold" not in cols:  # 자동 승인 보류 사유(S-1)
            self.db.execute("ALTER TABLE cases ADD COLUMN auto_hold TEXT")
            self.db.commit()
        for col in ("kind", "opinion_deadline", "linked_nid", "priority", "priority_why",  # S-6, R-7
                    "held", "letter_sha", "latest_nid", "check_error", "reply_due", "scope_excluded", "scope_kind"):
            if col not in cols:
                self.db.execute(f"ALTER TABLE cases ADD COLUMN {col} TEXT")
                self.db.commit()
        if "provider_id" not in {r[1] for r in self.db.execute("PRAGMA table_info(sends)")}:  # S-3
            self.db.execute("ALTER TABLE sends ADD COLUMN provider_id TEXT")
            self.db.commit()
        if "detail" not in {r[1] for r in self.db.execute("PRAGMA table_info(checks)")}:
            self.db.execute("ALTER TABLE checks ADD COLUMN detail TEXT")
            self.db.commit()

    def close(self):
        self.db.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    # ---- 조회
    @staticmethod
    def _row(r) -> dict | None:
        if r is None:
            return None
        d = dict(r)
        d["evidence"] = json.loads(d["evidence"] or "[]")
        return d

    def get(self, nid: str) -> dict | None:
        return self._row(self.db.execute("SELECT * FROM cases WHERE nid=?", (nid,)).fetchone())

    def by_biz(self, biz_no: str) -> list[dict]:
        return [self._row(r) for r in self.db.execute("SELECT * FROM cases WHERE biz_no=?", (biz_no,))]

    def list(self, status: str | tuple | None = None, *, include_excluded: bool = False) -> list[dict]:
        if status is None:
            rows = self.db.execute("SELECT * FROM cases ORDER BY created, nid")
        else:
            st = (status,) if isinstance(status, str) else tuple(status)
            rows = self.db.execute(f"SELECT * FROM cases WHERE status IN ({','.join('?' * len(st))}) ORDER BY created, nid", st)
        return [self._row(r) for r in rows if include_excluded or not r["scope_excluded"]]

    def history(self, nid: str) -> list[dict]:
        return [dict(r) for r in self.db.execute("SELECT * FROM history WHERE nid=? ORDER BY id", (nid,))]

    def checks(self, nid: str) -> list[dict]:
        return [dict(r) for r in self.db.execute("SELECT * FROM checks WHERE nid=? ORDER BY id", (nid,))]

    def counts(self) -> dict[str, int]:
        return {r[0]: r[1] for r in self.db.execute("SELECT status, COUNT(*) FROM cases WHERE COALESCE(scope_excluded, '')='' GROUP BY status")}

    # ---- 기록
    def _hist(self, nid, frm, to, action, actor, reason="", detail=None, at=None):
        self.db.execute(
            "INSERT INTO history(nid, at, from_status, to_status, action, actor, reason, detail) VALUES (?,?,?,?,?,?,?,?)",
            (nid, at or _now(), frm, to, action, actor, reason, json.dumps(detail, ensure_ascii=False) if detail else None),
        )

    def create(self, nid: str, finding: dict, *, actor: str = "system", deadline: str = "", note: str = "",
               at: str | None = None) -> dict:
        """'탐지' 상태로 등록. 이미 있으면 TransitionError."""
        if self.get(nid):
            raise TransitionError(f"{nid}: 이미 등록된 사건입니다.")
        no, order = nid.rsplit("-", 1)
        m = finding.get("meta") or {}
        t = at or _now()
        with self.db:
            self.db.execute(
                "INSERT INTO cases(nid, biz_no, base_order, grade, title, agency, evidence, status, deadline, created, updated, note)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (nid, no, order, finding.get("grade"), m.get("bidNtceNm"), m.get("dminsttNm") or m.get("ntceInsttNm"),
                 json.dumps(evidence_keys(finding), ensure_ascii=False), "탐지", deadline, t, t, note),
            )
            self._hist(nid, None, "탐지", "등록", actor, note, at=t)
        return self.get(nid)

    def _move(self, nid: str, to: str, *, action: str, actor: str, reason: str = "", outcome: str | None = None,
              detail=None, extra: dict | None = None):
        c = self.get(nid)
        if not c:
            raise TransitionError(f"{nid}: 사건이 없습니다.")
        frm = c["status"]
        if to not in TRANSITIONS.get(frm, set()):
            raise TransitionError(f"{nid}: '{frm}' → '{to}' 전이는 허용되지 않습니다.")
        if to == "종결" and outcome not in OUTCOMES:
            raise TransitionError(f"{nid}: 종결 사유는 {OUTCOMES} 중 하나여야 합니다(받은 값: {outcome}).")
        sets = {"status": to, "updated": _now(), **(extra or {})}
        if to == "종결":
            sets["outcome"] = outcome
        with self.db:
            # 읽은 상태가 그대로일 때만 바꾼다(다른 실행이 먼저 기각·승인했으면 덮어쓰지 않음)
            cur = self.db.execute(f"UPDATE cases SET {', '.join(k + '=?' for k in sets)} WHERE nid=? AND status=?",
                                  (*sets.values(), nid, frm))
            if cur.rowcount != 1:
                raise TransitionError(f"{nid}: 다른 실행이 먼저 상태를 바꿨습니다('{frm}' 이 아님) — 다시 판단합니다.")
            self._hist(nid, frm, to, action, actor, reason, detail)
        return self.get(nid)

    def transition(self, nid: str, to: str, *, actor: str = "system", reason: str = "", outcome: str | None = None,
                   detail=None) -> dict:
        """자동 처리용 전이. 승인·송부는 여기서 할 수 없다."""
        if to in HUMAN_ONLY:
            raise TransitionError(f"{nid}: '{to}' 은 사람만 기록할 수 있습니다(review / cases sent).")
        return self._move(nid, to, action="상태 변경", actor=actor, reason=reason, outcome=outcome, detail=detail)

    def approve(self, nid: str, *, reviewer: str, reason: str = "", docno: str = "", letter_sha: str = "") -> dict:
        """review 명령에서만 부른다. 사람 보류는 승인으로 풀린다. letter_sha: 승인한 초안의 해시(발송 직전 대조)."""
        if not reviewer:
            raise TransitionError("승인자는 비울 수 없습니다.")
        extra = {"held": None}
        if docno:
            extra["docno"] = docno
        if letter_sha:
            extra["letter_sha"] = letter_sha
        return self._move(nid, "승인", action="승인", actor=f"review:{reviewer}", reason=reason, extra=extra)

    def auto_approve(self, nid: str, *, reason: str, docno: str = "", letter_sha: str = "") -> dict:
        """정책 기반 자동 승인(send.py 만 부른다). 이력 행위자는 auto-policy 로 사람 승인과 구분한다. 사람 보류 건은 거부."""
        c = self.get(nid)
        if c and c.get("held"):
            raise TransitionError(f"{nid}: 사람이 보류한 사건은 자동 승인하지 않습니다({c['held']}).")
        extra = {}
        if docno:
            extra["docno"] = docno
        if letter_sha:
            extra["letter_sha"] = letter_sha
        return self._move(nid, "승인", action="자동 승인", actor=AUTO_ACTOR, reason=reason, extra=extra or None)

    def approved_by(self, nid: str) -> str | None:
        """마지막 승인 행위자(review:… 또는 auto-policy)."""
        rows = [h for h in self.history(nid) if h["to_status"] == "승인"]
        return rows[-1]["actor"] if rows else None

    # ---- 발송 기록
    def add_send(self, nid: str, *, mode: str, status: str, recipient: str = "", bcc: str = "", message_id: str = "",
                 sha256: str = "", error: str = "", eml: str = ""):
        with self.db:
            cur = self.db.execute("INSERT INTO sends(nid, at, mode, recipient, bcc, message_id, sha256, status, error, eml)"
                                  " VALUES (?,?,?,?,?,?,?,?,?,?)",
                                  (nid, _now(), mode, recipient, bcc, message_id, sha256, status, error, eml))
        return cur.lastrowid

    def reserve_send(self, nid: str, *, mode: str, day: str, limit: int, recipient: str = "", bcc: str = "",
                     message_id: str = "", sha256: str = "", error: str = "") -> int:
        """기발송 확인·일일 한도 확인·'sending' 기록을 한 쓰기 트랜잭션으로(동시 실행 사이에서도 원자적).
        실제 발송(mode='smtp')은 사건당 활성 기록 하나(유일 색인)."""
        try:
            self.db.execute("BEGIN IMMEDIATE")
            if mode == "smtp" and self.db.execute(
                    f"SELECT 1 FROM sends WHERE nid=? AND mode='smtp' AND status IN ({','.join('?' * len(ACTIVE_SEND))})",
                    (nid, *ACTIVE_SEND)).fetchone():
                raise SendReserved("이미 발송 기록 있음(보내는 중·결과 불명 포함)")
            n = self.db.execute(f"SELECT COUNT(*) FROM sends WHERE mode=? AND status IN ({','.join('?' * len(ACTIVE_SEND))}) AND at LIKE ?",
                                (mode, *ACTIVE_SEND, day + "%")).fetchone()[0]
            if n >= int(limit):
                raise SendReserved(f"일일 한도 {limit}건")
            cur = self.db.execute("INSERT INTO sends(nid, at, mode, recipient, bcc, message_id, sha256, status, error, eml)"
                                  " VALUES (?,?,?,?,?,?,?,?,?,?)",
                                  (nid, _now(), mode, recipient, bcc, message_id, sha256, "sending", error, ""))
            self.db.commit()
            return cur.lastrowid
        except sqlite3.IntegrityError:
            self.db.rollback()
            raise SendReserved("이미 발송 기록 있음(다른 실행)") from None
        except BaseException:
            self.db.rollback()
            raise

    def complete_send(self, send_id: int, nid: str, *, actor: str, via: str, note: str = "", provider_id: str = "",
                      status: str = "sent") -> dict:
        """전송 성공 기록과 송부 전이를 한 트랜잭션으로. 사건이 승인 상태가 아니면 발송 기록만 남기고 이력에 적는다."""
        c = self.get(nid)
        with self.db:
            self.db.execute("UPDATE sends SET status=?, error=?, at=?, provider_id=COALESCE(NULLIF(?, ''), provider_id) WHERE id=?",
                            (status, note[:500], _now(), provider_id, send_id))
            cur = self.db.execute("UPDATE cases SET status='송부', updated=?, sent_at=?, sent_via=? WHERE nid=? AND status='승인'",
                                  (_now(), _now(), via, nid))
            if cur.rowcount == 1:
                self._hist(nid, "승인", "송부", "송부 기록", actor, note)
            else:
                self._hist(nid, c["status"] if c else None, c["status"] if c else None, "발송됨(상태 전이 불가)", actor,
                           f"메일은 보냈으나 사건 상태가 '{c['status'] if c else '-'}' — 사람 확인 필요")
        return self.get(nid)

    def update_send(self, send_id: int, *, status: str, error: str = "", provider_id: str = ""):
        """provider_id: 발송 서비스가 준 메시지 ID(Resend 응답 id 등)."""
        with self.db:
            self.db.execute("UPDATE sends SET status=?, error=?, at=?, provider_id=COALESCE(NULLIF(?, ''), provider_id) WHERE id=?",
                            (status, error, _now(), provider_id, send_id))

    def sends(self, nid: str | None = None) -> list[dict]:
        q, a = ("SELECT * FROM sends WHERE nid=? ORDER BY id", (nid,)) if nid else ("SELECT * FROM sends ORDER BY id", ())
        return [dict(r) for r in self.db.execute(q, a)]

    def was_sent(self, nid: str) -> bool:
        # 'sending'(전송 시작 후 결과 기록 전 중단)도 보낸 것으로 본다 — 이중 발송보다 사람 확인이 낫다
        return self.db.execute(f"SELECT 1 FROM sends WHERE nid=? AND mode='smtp' AND status IN ({','.join('?' * len(ACTIVE_SEND))})",
                               (nid, *ACTIVE_SEND)).fetchone() is not None

    def sent_count_on(self, day: str) -> int:
        return self.db.execute(f"SELECT COUNT(*) FROM sends WHERE mode='smtp' AND status IN ({','.join('?' * len(ACTIVE_SEND))}) AND at LIKE ?",
                               (*ACTIVE_SEND, day + "%")).fetchone()[0]

    def redirect_count_on(self, day: str) -> int:
        """시험 전환(redirect) 발송 건수 — 실제 발송 한도와 따로 센다."""
        return self.db.execute("SELECT COUNT(*) FROM sends WHERE mode='redirect' AND status IN ('sent','sending') AND at LIKE ?",
                               (day + "%",)).fetchone()[0]

    def redirected_same(self, nid: str, sha256: str) -> bool:
        """같은 내용을 이미 시험 주소로 보냈는지(실제 발송 여부에는 영향 없음)."""
        return self.db.execute("SELECT 1 FROM sends WHERE nid=? AND mode='redirect' AND status IN ('sent','sending') AND sha256=?",
                               (nid, sha256)).fetchone() is not None

    def note_event(self, nid: str, action: str, *, actor: str, reason: str = ""):
        """상태를 바꾸지 않는 이력(보류·수동 송부 필요 등)."""
        c = self.get(nid)
        with self.db:
            self._hist(nid, c["status"], c["status"], action, actor, reason)

    def reject(self, nid: str, *, reviewer: str, reason: str) -> dict:
        if not reason:
            raise TransitionError("기각 사유를 적어야 합니다.")
        return self._move(nid, "기각", action="기각", actor=f"review:{reviewer}", reason=reason)

    def hold(self, nid: str, *, reviewer: str, reason: str = "") -> dict:
        """보류: 상태는 검토대기 그대로, 사람 보류 표시(held)를 남겨 자동 승인·발송에서 뺀다. 해제는 unhold 또는 승인."""
        c = self.get(nid)
        if not c or c["status"] != "검토대기":
            raise TransitionError(f"{nid}: 검토대기 건만 보류할 수 있습니다.")
        with self.db:
            self.db.execute("UPDATE cases SET held=?, updated=? WHERE nid=?",
                            (f"{reviewer}: {reason or '보류'}"[:300], _now(), nid))
            self._hist(nid, "검토대기", "검토대기", "보류", f"review:{reviewer}", reason)
        return self.get(nid)

    def unhold(self, nid: str, *, reviewer: str, reason: str = "") -> dict:
        c = self.get(nid)
        if not c or not c.get("held"):
            raise TransitionError(f"{nid}: 보류된 사건이 아닙니다.")
        with self.db:
            self.db.execute("UPDATE cases SET held=NULL, updated=? WHERE nid=?", (_now(), nid))
            self._hist(nid, c["status"], c["status"], "보류 해제", f"review:{reviewer}", reason)
        return self.get(nid)

    def mark_sent(self, nid: str, *, actor: str, via: str = "", note: str = "") -> dict:
        """사람이 직접 송부한 뒤 기록. 승인 상태이고 승인 이력이 있어야 한다."""
        c = self.get(nid)
        if not c:
            raise TransitionError(f"{nid}: 사건이 없습니다.")
        if c["status"] != "승인":
            raise TransitionError(f"{nid}: 승인되지 않은 건은 송부로 기록할 수 없습니다(현재 '{c['status']}'). 먼저 review 에서 승인하세요.")
        if not any(h["to_status"] == "승인" and ((h["actor"] or "").startswith("review:") or h["actor"] == AUTO_ACTOR)
                   for h in self.history(nid)):
            raise TransitionError(f"{nid}: 승인 이력(review 또는 auto-policy)이 없습니다.")
        return self._move(nid, "송부", action="송부 기록", actor=actor, reason=note,
                          extra={"sent_at": _now(), "sent_via": via})

    def add_check(self, nid: str, rows, verdict: str, diff=None, *, result=None):
        with self.db:
            self.db.execute("INSERT INTO checks(nid, at, rows, verdict, diff, detail) VALUES (?,?,?,?,?,?)",
                            (nid, _now(), json.dumps(rows, ensure_ascii=False), verdict,
                             json.dumps(diff, ensure_ascii=False) if diff else None,
                             json.dumps(result, ensure_ascii=False) if result else None))
            self.db.execute("UPDATE cases SET last_check=?, last_verdict=?, check_error=? WHERE nid=?",
                            (_now(), verdict, (result or {}).get("error"), nid))

    def reply(self, nid: str, *, actor: str, note: str, reference: str = ""):
        c = self.get(nid)
        if not c or c["status"] not in (*ACTIVE, "종결"):
            raise TransitionError("송부 이후 사건에 회신을 기록할 수 있습니다.")
        if not note.strip():
            raise TransitionError("회신 내용을 적어야 합니다.")
        with self.db:
            self._hist(nid, c["status"], c["status"], "회신 기록", actor, note,
                       detail={"reference": reference})

    def filed(self, nid: str, *, actor: str, via: str, ref: str = ""):
        """공식 접수 경로(문서24·등기우편·국민신문고 등) 송부 기록 — 이메일과 따로 남긴다. 상태는 바꾸지 않는다."""
        c = self.get(nid)
        if not c or c["status"] not in (*ACTIVE, "종결"):
            raise TransitionError(f"{nid}: 송부 이후 사건에만 공식 접수를 기록할 수 있습니다(승인 상태면 `cases sent --via 문서24`).")
        if not via:
            raise TransitionError("경로(--via)를 적어야 합니다.")
        with self.db:
            self._hist(nid, c["status"], c["status"], "공식 접수 기록", actor, f"{via} {ref}".strip(),
                       detail={"via": via, "ref": ref})

    def set(self, nid: str, **fields):
        if fields:
            with self.db:
                self.db.execute(f"UPDATE cases SET {', '.join(k + '=?' for k in fields)} WHERE nid=?", (*fields.values(), nid))

    def next_docno_seq(self, year: int) -> int:
        with self.db:
            r = self.db.execute("SELECT seq FROM docno_seq WHERE year=?", (year,)).fetchone()
            seq = (r[0] if r else 0) + 1
            self.db.execute("INSERT OR REPLACE INTO docno_seq(year, seq) VALUES (?,?)", (year, seq))
        return seq

    def meta_get(self, key):
        r = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return r[0] if r else None

    def meta_set(self, key, value):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?,?)", (key, value))


def label(c: dict) -> str:
    if c.get("scope_excluded"):
        return f"범위 제외(기존 상태: {c['status']})"
    return f"종결({c['outcome']})" if c["status"] == "종결" and c.get("outcome") else c["status"]


# ---------------------------------------------------------------- cases.json 이전


def migrate_json(store: Store, path: Path = CASES) -> dict:
    """예전 cases.json 을 옮긴다. 이미 있는 사건은 건너뛴다(여러 번 돌려도 같음)."""
    out = {"moved": [], "skipped": []}
    if not path.exists():
        return out
    old = json.loads(path.read_text())
    for nid, v in old.items():
        cur = store.get(nid)
        if cur and not (cur["status"] == "탐지" and str(cur.get("note") or "").startswith("cases.json 이전")):
            out["skipped"].append(nid)
            continue
        if cur:  # 지난번 이전이 중간에 멈춘 사건 — 지우고 처음부터 다시
            _purge(store, nid)
        try:
            _migrate_one(store, nid, v)
        except BaseException:
            _purge(store, nid)  # 반쯤 옮긴 사건을 남기지 않는다(다음 실행에서 다시)
            raise
        out["moved"].append(nid)
    store.meta_set("migrated_cases_json", _now())
    return out


def _purge(store: Store, nid: str):
    with store.db:
        for t in ("cases", "history", "checks"):
            store.db.execute(f"DELETE FROM {t} WHERE nid=?", (nid,))


def _migrate_one(store: Store, nid: str, v: dict):
    """사건 하나를 옮긴다(실패하면 migrate_json 이 지우고 다음에 다시)."""
    opened = (v.get("opened") or _now())
    opened = opened if len(opened) > 16 else opened + ":00"
    f = {"grade": v.get("grade"), "meta": {"bidNtceNm": v.get("title"), "dminsttNm": v.get("agency")}, "hits": []}
    store.create(nid, f, actor="migration", at=opened, note=f"cases.json 이전(기존 상태: {v.get('status')})")
    store.set(nid, evidence=json.dumps(v.get("evidence") or [], ensure_ascii=False), deadline=local_deadline(nid))
    store.transition(nid, "검토대기", actor="migration", reason=f"기존 상태 '{v.get('status')}'")
    if v.get("sent"):  # 예전 대장에서 사람이 송부로 기록한 건
        store._move(nid, "승인", action="승인", actor="review:migration", reason="cases.json 에 송부 기록이 있어 승인으로 간주")
        store._move(nid, "송부", action="송부 기록", actor="migration", extra={"sent_at": v["sent"]})
    for h in v.get("history") or []:
        with store.db:
            store.db.execute("INSERT INTO checks(nid, at, rows, verdict, diff) VALUES (?,?,?,?,?)",
                             (nid, h.get("at"), json.dumps(h.get("rows"), ensure_ascii=False), h.get("verdict"), None))
    if v.get("last_check"):
        store.set(nid, last_check=v["last_check"], last_verdict=(v.get("history") or [{}])[-1].get("verdict"))


def open_store(path: str | Path = DB) -> Store:
    s = Store(path)
    if Path(path) == DB and s.meta_get("migrated_cases_json") is None and CASES.exists():
        r = migrate_json(s)
        if r["moved"]:
            print(f"cases.json → cases.db 이전: {len(r['moved'])}건")
    return s


def get_docno(nid: str) -> str | None:
    if not DB.exists():
        return None
    with Store(DB) as s:
        c = s.get(nid)
        return c.get("docno") if c else None


# ---------------------------------------------------------------- 판정(순수 함수)


def evidence_keys(v: dict) -> list[str]:
    from .evidence import keys

    return keys(v)


def judge(case: dict, base_order: str, rows: list[dict], text: str | None) -> str:
    """rows: 같은 공고번호의 검색 결과(차수·공고종류). text: 최신 차수 첨부 전체 텍스트."""
    if not rows:
        return "확인불가"
    latest = max(rows, key=lambda r: r["order"])
    if "취소" in latest["kind"]:
        return "취소됨"
    if latest["order"] <= base_order:
        return "미수정"
    if text is None:
        return "확인불가"
    t = _norm(text)
    remain = [k for k in case["evidence"] if k in t]
    return "정정됨(문구 유지)" if remain else "정정됨(문구 삭제)"


def parse_dt(s: str | None) -> datetime | None:
    if not s:
        return None
    digits = re.sub(r"\D", "", str(s))
    for fmt, n in (("%Y%m%d%H%M%S", 14), ("%Y%m%d%H%M", 12), ("%Y%m%d", 8)):
        if len(digits) >= n:
            try:
                return datetime.strptime(digits[:n], fmt)
            except ValueError:
                continue
    return None


def _norm_map(text: str) -> tuple[str, list[int]]:
    """공백을 뺀 문자열과, 각 글자의 원문 위치."""
    chars, idx = [], []
    for i, ch in enumerate(text):
        for normalized in _norm(ch):
            chars.append(normalized)
            idx.append(i)
    return "".join(chars), idx


def _orig(text: str, idx: list[int], a: int, b: int) -> str:
    if not idx or a >= len(idx):
        return ""
    b = min(max(b, a + 1), len(idx))
    return re.sub(r"\s+", " ", text[idx[a] : idx[b - 1] + 1]).strip()


def diff_summary(prev_text: str, new_text: str, evidence: list[str], ctx: int = 40, anchor: int = 12) -> dict:
    """이전 차수와 새 차수 텍스트의 차이 요약.

    문제 문구(evidence)마다: 이전에 있었는지, 새 차수에 남았는지, 빠졌다면 그 자리(앞뒤 문맥 사이)에 무엇이 들어갔는지.
    그리고 줄 단위로 빠진 줄·새로 생긴 줄 수와 표본.
    """
    pn, pidx = _norm_map(prev_text or "")
    nn, nidx = _norm_map(new_text or "")
    items = []
    for key in evidence:
        k = _norm(key)
        it = {"key": k, "before": k in pn, "after": k in nn, "before_ctx": "", "after_ctx": "", "replaced_with": None}
        i = pn.find(k)
        if i >= 0:
            it["before_ctx"] = _orig(prev_text, pidx, max(0, i - ctx), i + len(k) + ctx)
            j = nn.find(k)
            if j >= 0:
                it["after_ctx"] = _orig(new_text, nidx, max(0, j - ctx), j + len(k) + ctx)
            else:
                # 앞뒤 문맥을 닻으로 새 차수에서 같은 자리를 찾는다
                # 닻이 다른 변경과 겹칠 수 있어 긴 것부터 짧은 것까지 시도한다
                a = b = -1
                left = right = ""
                for n in sorted({anchor, 8, 6, 4}, reverse=True):
                    left = pn[max(0, i - n) : i]
                    a = nn.find(left) if len(left) >= 4 else -1
                    if a >= 0:
                        break
                for n in sorted({anchor, 8, 6, 4}, reverse=True):
                    right = pn[i + len(k) : i + len(k) + n]
                    b = nn.find(right, a + len(left) if a >= 0 else 0) if len(right) >= 4 else -1
                    if b >= 0:
                        break
                if a >= 0 and b >= 0 and b - (a + len(left)) <= 600:
                    s, e = a + len(left), b
                    it["replaced_with"] = _orig(new_text, nidx, s, e) if e > s else ""
                    it["after_ctx"] = _orig(new_text, nidx, max(0, a - ctx), b + len(right) + ctx)
                elif a >= 0:
                    it["after_ctx"] = _orig(new_text, nidx, a, a + len(left) + 2 * ctx)
                    it["replaced_with"] = None  # 오른쪽 문맥까지 바뀌어 대응 구간을 특정하지 못함
        items.append(it)

    def lines(t):
        return [re.sub(r"\s+", " ", x).strip() for x in (t or "").splitlines() if x.strip()]

    pl, nl = lines(prev_text), lines(new_text)
    sm = difflib.SequenceMatcher(None, pl, nl, autojunk=False)
    ns = lambda x: re.sub(r"\s+", "", x)  # noqa: E731
    in_new = {ns(x) for x in nl}
    in_prev = {ns(x) for x in pl}
    removed, added, changes, moved = [], [], [], 0
    for tag, a1, a2, b1, b2 in sm.get_opcodes():
        if tag == "equal":
            continue
        r = [x for x in pl[a1:a2] if ns(x) not in in_new]  # 다른 곳에 그대로 있는 줄 = 순서만 바뀜(압축 파일 안 순서 등)
        a = [x for x in nl[b1:b2] if ns(x) not in in_prev]
        moved += (a2 - a1 - len(r)) + (b2 - b1 - len(a))
        rj, aj = " ".join(r), " ".join(a)
        if ns(rj) == ns(aj):  # 띄어쓰기·줄바꿈만 바뀜
            continue
        removed += r
        added += a
        # 어절 단위로 실제로 바뀐 부분만 뽑는다(줄 나눔이 달라도 같은 문장이면 차이만 남김)
        rt, at = rj.split(), aj.split()
        for t2, x1, x2, y1, y2 in difflib.SequenceMatcher(None, [ns(t) for t in rt], [ns(t) for t in at], autojunk=False).get_opcodes():
            if t2 == "equal":
                continue
            before, after = " ".join(rt[x1:x2]), " ".join(at[y1:y2])
            if ns(before) == ns(after):
                continue
            ctx = " ".join(rt[max(0, x1 - 6):x2 + 6]) if rt else " ".join(at[max(0, y1 - 6):y2 + 6])
            changes.append({"before": before[:300], "after": after[:300], "context": ctx[:300]})
    present_before = [x for x in items if x["before"]]
    status = ("문구 삭제" if present_before and not any(x["after"] for x in present_before)
              else "문구 유지" if any(x["after"] for x in present_before)
              else "대조 불가(이전 차수에서 문구를 찾지 못함)")
    return {
        "status": status,
        "evidence": items,
        "same": prev_text == new_text or pn == nn,
        "removed_lines": len(removed),
        "added_lines": len(added),
        "moved_lines": moved,
        "changes": changes[:30],
        "removed_sample": [x[:200] for x in removed[:5]],
        "added_sample": [x[:200] for x in added[:5]],
    }


MIN_TEXT = 50  # 새 차수 텍스트가 이보다 짧으면(빈 파일·읽기 실패) 판정하지 않는다


def _requirement_hits(text: str) -> list:
    """새 차수 텍스트에 남은 요구 규격 지정(다른 상표·모델로 바뀐 경우 포함)."""
    try:
        from . import detect

        f = detect.analyze([("새 차수", text)])
    except Exception:  # noqa: BLE001
        return []
    return [h for h in f.hits if getattr(h, "role", "requirement") == "requirement"
            and (h.models or h.mandate) and not h.equiv and not getattr(h, "local_equiv", False)]


def _equiv_near(text: str, keys: list[str], window: int = 80) -> bool:
    try:
        from .detect import EQUIV
    except ImportError:
        return False
    nn, idx = _norm_map(text)
    for k in keys:
        i = nn.find(k)
        if i >= 0 and idx:
            a, b = idx[max(0, i - window)], idx[min(len(idx) - 1, i + len(k) + window)]
            if EQUIV.search(text[a:b + 1]):
                return True
    return False


def assess(case: dict, rows: list[dict], new_text: str | None = None, prev_text: str | None = None,
           *, now: datetime | None = None, deadline: str | None = None) -> dict:
    """수정 확인 판정(네트워크 없음). 보수적으로: 자동 종결은 결과가 분명할 때만.

    - 취소공고 → 종결(취소됨)
    - 정정이 아예 없고 마감이 지남 → 종결(미수정 마감)
    - 정정이 있으면 자동 종결하지 않는다: 문구가 빠졌으면 '정정 추정', 남았으면 '문구 유지'로 적고 사람이 `cases close` 로 종결.
      새 차수 텍스트가 비었거나 짧으면(읽기 실패), 기준 차수에서 근거 문구를 못 찾으면 '확인불가'.
    반환: {"verdict", "close": 자동 종결 사유 또는 None, "diff", "latest"}
    """
    now = now or datetime.now()
    base = case.get("base_order") or "000"
    dl = parse_dt(deadline or case.get("deadline"))
    passed = bool(dl and now > dl)
    ev = case.get("evidence") or []
    latest_row = max(rows, key=lambda r: r["order"]) if rows else None
    out = {"verdict": "확인불가", "close": None, "diff": None, "latest": latest_row["order"] if latest_row else None,
           "deadline_passed": passed}
    changed_in_place = bool(new_text and prev_text and _norm(new_text) != _norm(prev_text))
    if not rows:
        out["verdict"] = "확인불가"
    elif latest_row["order"] < base:
        out["verdict"] = "확인불가(검색 결과가 기준 차수보다 오래됨)"
    elif "취소" in (latest_row.get("kind") or ""):
        out["verdict"], out["close"] = "취소됨", "취소됨"
    elif latest_row["order"] == base and not changed_in_place:
        out["verdict"] = "미수정 마감" if passed else "미수정"
        out["close"] = "미수정 마감" if passed else None
    elif new_text is None or len(_norm(new_text)) < MIN_TEXT:
        out["verdict"] = "확인불가(새 차수 텍스트 없음·비어 있음 — 첨부 읽기 확인)"
    elif case.get("grade") == "M":
        from . import detect, scope

        current = {"direct_prod": [f"[최신 공고] {s}" for s in detect.find_direct_prod(new_text)]}
        out["verdict"] = ("정정 추정(직접생산 확인 요구 추가 — 적용 품목·예외 사유 사람 확인)"
                          if scope.direct_quotes(current) else "정정됨(직접생산 확인 요구 미확인 — 사람 확인)")
    elif not ev:
        out["verdict"] = "정정됨(대조 문구 없음)"
    elif not prev_text or not all(_norm(k) in _norm(prev_text) for k in ev):
        out["verdict"] = "확인불가(기준 차수에서 근거 문구를 찾지 못함)"
    else:
        t = _norm(new_text)
        remain = [k for k in ev if k in t]
        if not remain:
            other = _requirement_hits(new_text)
            out["verdict"] = ("정정 추정 — 다른 상표·모델 지정이 있음(사람 확인)" if other
                              else "정정 추정(문구 삭제 확인 — 사람 확인)")
        elif _equiv_near(new_text, remain):
            out["verdict"] = "정정 추정 — 문구는 남았으나 동등 이상 허용이 붙음(사람 확인)"
        else:
            out["verdict"] = "정정됨(문구 유지)" + (" — 마감 지남(사람 확인)" if passed else "")
    if new_text is not None and prev_text is not None:
        out["diff"] = diff_summary(prev_text, new_text, ev)
    return out


def reconcile_sends(store: "Store") -> list[str]:
    """메일 성공 기록은 있는데 사건이 승인에 머문 경우(기록 사이 중단) 다시 보내지 않고 송부로 맞춘다."""
    fixed = []
    for c in store.list("승인"):
        rows = [r for r in store.sends(c["nid"]) if r["mode"] == "smtp" and r["status"] == "sent"]
        if not rows:
            continue
        try:
            store._move(c["nid"], "송부", action="송부 기록(복구)", actor="reconcile",
                        reason=f"발송 기록 {rows[-1]['at']} {rows[-1].get('message_id') or ''}",
                        extra={"sent_at": rows[-1]["at"], "sent_via": f"email:{rows[-1].get('recipient') or ''}"})
            fixed.append(c["nid"])
        except TransitionError:
            continue
    return fixed


def format_diff(d: dict) -> list[str]:
    if not d:
        return []
    L = [f"차이 요약: {d['status']} / 빠진 줄 {d['removed_lines']} · 새 줄 {d['added_lines']}" + (" (텍스트 동일)" if d.get("same") else "")]
    for it in d["evidence"]:
        if not it["before"]:
            L.append(f"  - '{it['key'][:30]}': 이전 차수에서 찾지 못함")
        elif it["after"]:
            L.append(f"  - '{it['key'][:30]}': 그대로 남음 — {it['after_ctx'][:160]}")
        else:
            rep = it["replaced_with"]
            what = ("(빈칸 — 문구만 삭제)" if rep == "" else f"'{rep[:160]}'" if rep else "(주변 문맥도 바뀌어 대응 구간을 특정하지 못함)")
            L.append(f"  - '{it['key'][:30]}': 빠짐 → 그 자리: {what}")
            if it["after_ctx"]:
                L.append(f"      새 문맥: {it['after_ctx'][:200]}")
    for x in d.get("removed_sample", [])[:3]:
        L.append(f"  − {x[:160]}")
    for x in d.get("added_sample", [])[:3]:
        L.append(f"  + {x[:160]}")
    return L


# ---------------------------------------------------------------- 텍스트 읽기(로컬)


def local_text(nid: str) -> str | None:
    """수집·재확인으로 이미 받은 공고의 텍스트. 캐시(data/text) → 원본(data/raw, data/recheck/raw) 순."""
    for d in (TEXT / nid, RECHECK / "text" / nid):
        if d.is_dir():
            parts = [p.read_text(errors="replace") for p in sorted(d.glob("*.txt"))]
            if parts:
                return "\n".join(parts)
    for d in (RAW / nid, RECHECK / "raw" / nid):
        if d.is_dir() and any(d.iterdir()):
            from . import extract

            parts = []
            for p in sorted(d.iterdir()):
                if p.is_file() and not p.name.endswith((".part", "_ERROR.txt")) and not p.name.startswith("."):
                    parts.append(extract.extract_file(p).all_text())
            return "\n".join(parts)
    return None


def detail_deadline(detail: dict | None) -> str:
    """상세 정보의 입찰 마감(slprRcptDdlnDt). 일반 공고는 dmItemMap, 연계기관 공고는 _raw 의
    selectLinkInstBidPbancDtl 응답(dlUntyBidPbancM)에 있다. 없으면 ""."""
    d = detail or {}
    m = d.get("dmItemMap") or {}
    if m.get("slprRcptDdlnDt"):
        return str(m["slprRcptDdlnDt"])
    for item in d.get("_raw") or []:
        data = (item or {}).get("data") if isinstance(item, dict) else None
        for v in (data or {}).values() if isinstance(data, dict) else ():
            if isinstance(v, dict) and v.get("slprRcptDdlnDt"):
                return str(v["slprRcptDdlnDt"])
    return ""


def local_deadline(nid: str) -> str:
    for d in (DETAIL, RECHECK / "detail"):
        p = d / f"{nid}.json"
        if p.exists():
            try:
                dl = detail_deadline(json.loads(p.read_text()))
                if dl:
                    return dl
            except (OSError, json.JSONDecodeError):
                pass
    return ""


# ---------------------------------------------------------------- 나라장터 재확인(네트워크)


class Remote:
    """공개 화면으로 공고 차수 목록을 조회하고, 필요하면 새 차수 첨부를 data/recheck/ 에 받는다."""

    GAP = 1.2  # 요청 간격(초)

    def __init__(self):
        from . import browser

        self.browser = browser
        self.g = browser.G2B()
        self._t = 0.0
        self.requests = 0

    def close(self):
        self.g.close()

    def _wait(self):
        dt = time.time() - self._t
        if dt < self.GAP:
            time.sleep(self.GAP - dt)
        self._t = time.time()
        self.requests += 1

    def orders(self, biz_no: str) -> list[dict] | None:
        b = self.browser
        if not self.g.page.url.startswith(getattr(b, "HOME", "https://www.g2b.go.kr/")):
            self.g._home()
        self._wait()
        url = getattr(b, "SEARCH_URL", "/fi/fiu/fiua/UntySrch/srchBidPbanc.do")
        menu = getattr(b, "SEARCH_MENU", '{"menuNo":"13670","menuCangVal":"FIUA002_01","bsneClsfCd":"%EC%97%85130020","scrnNo":"03850"}')
        status, text = self.g.page.evaluate(
            """async ([url, pl, menu]) => { const r = await fetch(url, {method:'POST',
                headers:{'Content-Type':'application/json;charset=UTF-8','Menu-Info':menu,'Usr-Id':'null','submissionid':'totalSrchList'},
                body: JSON.stringify(pl)}); return [r.status, await r.text()] }""",
            [url, b._search_payload("", "", "", 1, 20, biz_no=biz_no), menu],
        )
        if status != 200:
            return None
        rows = []
        for it in json.loads(text).get("dlTotalSrchL") or []:
            if it.get("bizNo") == biz_no:
                rows.append({"order": it.get("bizOrd"), "kind": b.clean(it.get("pbancSrchItm11"))})
        return rows

    def fetch(self, biz_no: str, order: str) -> str | None:
        """이번 조회에서 완전히 받은 원문만 대조한다. 실패 시 이전 캐시로 성공을 가장하지 않는다."""
        import shutil
        import tempfile
        from . import cli

        nid = f"{biz_no}-{order}"
        b = self.browser
        RECHECK.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="fetch-", dir=RECHECK) as tmp:
            root = Path(tmp)
            old = b.RAW, b.DETAIL
            b.RAW, b.DETAIL = root / "raw", root / "detail"
            try:
                self._wait()
                r = self.g.fetch_notice(biz_no, order)
            finally:
                b.RAW, b.DETAIL = old
            if r.get("error") or r.get("attach_complete") is not True:
                raise RuntimeError(f"{nid}: 첨부 수집 불완전 — {r.get('error') or r.get('attach_note') or '완전성 미확인'}")
            dp = root / "detail" / f"{nid}.json"
            detail = json.loads(dp.read_text())
            got_no, got_order = b.detail_identity(detail)
            if got_no != biz_no or got_order != order:
                raise RuntimeError(f"{nid}: 상세 공고번호·차수 확인 불가({got_no}-{got_order})")
            docs, stats = cli._parse_folder(root / "raw" / nid, root / "text" / nid)
            if stats.get("errors") or stats.get("partial"):
                raise RuntimeError(f"{nid}: 첨부 읽기 불완전 — " + "; ".join((stats.get("errors") or []) + (stats.get("partial") or []))[:300])
            txt = "\n\n".join(f"[{name}]\n{text}" for name, text in docs)
            if len(_norm(txt)) < MIN_TEXT:
                raise RuntimeError(f"{nid}: 대조할 원문 텍스트가 부족함")
            for kind in ("raw", "text"):
                dst = RECHECK / kind / nid
                dst.parent.mkdir(parents=True, exist_ok=True)
                # 이 디렉터리는 재확인 전용 캐시다. 새 다운로드가 검증된 뒤에만 교체한다.
                if dst.exists():
                    shutil.rmtree(dst)
                shutil.move(str(root / kind / nid), dst)
            (RECHECK / "detail").mkdir(exist_ok=True)
            shutil.copy2(dp, RECHECK / "detail" / dp.name)
            self.last_fetched = nid
            self.last_deadline = detail_deadline(detail)
            return txt


def fetched_order(detail_path: Path) -> str | None:
    try:
        m = json.loads(detail_path.read_text()).get("dmItemMap") or {}
    except (OSError, json.JSONDecodeError):
        return None
    return m.get("bidPbancOrd")


# 시정이 분명한 판정(자동 종결 대상): 문제 문구가 빠지고 다른 상표·모델 지정이 없음, 또는 M 공고에 직접생산 확인 요구가 추가됨.
# '다른 지정이 있음'·'동등 이상이 붙음'·'요구 미확인'은 사람이 본다.
CLEAR_FIX = ("정정 추정(문구 삭제 확인", "정정 추정(직접생산 확인 요구 추가")


MODEL_TOKEN = re.compile(r"(?<![A-Za-z0-9])[A-Z]{1,6}[-_ ]?\d{2,}[A-Z0-9-]*(?![A-Za-z0-9])")


def new_model_tokens(prev_text: str, new_text: str) -> list[str]:
    """새 차수에만 있는 모델 번호 같은 표기(다른 상표·모델로 바꿔 지정했을 수 있음 — 자동 종결하지 않는다)."""
    old = set(MODEL_TOKEN.findall(prev_text or ""))
    return sorted({t for t in MODEL_TOKEN.findall(new_text or "") if t not in old})


def check_case(store: Store, c: dict, remote, *, now: datetime | None = None, record: bool = True,
               auto_close: bool = False) -> dict:
    """사건 하나를 재확인. 송부·확인중이면 상태를 옮기고, 그 밖의 상태면 확인 기록만 남긴다.
    auto_close: 시정이 분명하면(CLEAR_FIX) '정정됨'으로 자동 종결(follow.auto_close)."""
    nid = c["nid"]
    no, base = c["biz_no"], c["base_order"]
    new_text = prev_text = None
    rows = remote.orders(no)
    if rows is None:
        res = {"verdict": "확인불가", "close": None, "diff": None, "latest": None, "error": "검색 실패"}
        rows = []
    else:
        new_text = prev_text = None
        deadline = c.get("deadline") or local_deadline(nid)
        latest = max(rows, key=lambda r: r["order"]) if rows else None
        if latest and latest["order"] >= base and "취소" not in latest["kind"]:
            lid = f"{no}-{latest['order']}"
            new_text = remote.fetch(no, latest["order"])
            snapshot = Path(c["letter_dir"]) / "baseline.txt" if c.get("letter_dir") else None
            prev_text = snapshot.read_text() if snapshot and snapshot.exists() else local_text(nid)
            deadline = getattr(remote, "last_deadline", "") or local_deadline(lid) or deadline
            if new_text is None or len(_norm(new_text)) < MIN_TEXT:
                raise RuntimeError(f"{lid}: 최신 원문 확인 실패 — 이전 캐시로 시정 여부를 판단하지 않음")
        res = assess({**c, "deadline": deadline}, rows, new_text, prev_text, now=now, deadline=deadline)
        res["deadline"] = deadline
        if res["verdict"].startswith("확인불가"):
            res["error"] = res["verdict"]
    res["applied"] = False
    if record:
        if res.get("latest") and res["latest"] >= base:
            store.set(nid, latest_nid=f"{no}-{res['latest']}")
        if res.get("deadline"):
            store.set(nid, deadline=res["deadline"])
        if c["status"] not in ACTIVE:
            res["note"] = (res.get("note") or "") + f"송부 전({c['status']}) — 확인 기록만 남김"
        if c["status"] == "송부":
            store.transition(nid, "확인중", actor="verify", reason="첫 재확인")
            c = store.get(nid)
        if auto_close and not res.get("close") and res.get("verdict", "").startswith(CLEAR_FIX):
            fresh = new_model_tokens(prev_text or "", new_text or "")
            if fresh:
                res["note"] = (res.get("note") or "") + f"자동 종결 안 함: 새 차수에 새 모델 표기({', '.join(fresh[:3])}) — 사람 확인"
            else:
                res["close"] = "정정됨"
                res["note"] = (res.get("note") or "") + "자동 종결: 시정 확인(follow.auto_close)"
        if c["status"] == "확인중" and res.get("close"):
            store.transition(nid, "종결", actor="verify", outcome=res["close"], reason=res["verdict"],
                             detail={"rows": rows, "note": res.get("note")})
            res["applied"] = True
        store.add_check(nid, rows, res["verdict"], res.get("diff"), result=res)
    return res


def verify(store: Store, nids: list[str] | None = None, *, limit: int = 20, remote=None, now=None,
           auto_close: bool = False) -> list[dict]:
    """송부·확인중 사건(또는 지정한 사건)을 재확인. remote 를 주면 그것을 쓴다(시험용)."""
    todo = [store.get(n) for n in nids] if nids else store.list(ACTIVE)
    # 한 번도 확인 안 한 사건 → 오래전에 확인한 사건 순(앞의 사건이 계속 차례를 막지 않게)
    todo = sorted([c for c in todo if c and not c.get("scope_excluded")], key=lambda c: (c.get("last_check") is not None, c.get("last_check") or ""))[:limit]
    if not todo:
        return []
    own = remote is None
    remote = remote or Remote()
    out = []
    try:
        for c in todo:
            try:
                r = check_case(store, c, remote, now=now, auto_close=auto_close)
            except Exception as e:  # noqa: BLE001 — 한 건 실패가 나머지를 막지 않게
                r = {"verdict": "확인불가", "error": f"{type(e).__name__}: {e}"}
                store.add_check(c["nid"], [], r["verdict"], result=r)  # 실패 사유도 이력으로 보존하고 다음 사건 진행
            r["nid"] = c["nid"]
            out.append(r)
    finally:
        if own:
            remote.close()
    return out


# ---------------------------------------------------------------- 등록(파이프라인·수동 공용)


def register(store: Store, nid: str, finding: dict, *, actor: str, make_letter: bool = True, cfg=None) -> dict:
    """탐지 → (초안 생성) → 검토대기. 이미 있거나 같은 공고번호의 사건이 있으면 등록하지 않는다."""
    from . import scope

    scope.require(finding)
    no = nid.rsplit("-", 1)[0]
    if store.get(nid):
        return {"nid": nid, "registered": False, "reason": "이미 등록됨"}
    if store.by_biz(no):
        return {"nid": nid, "registered": False, "reason": f"같은 공고번호 사건 있음({store.by_biz(no)[0]['nid']})"}
    from . import prespec

    pre = prespec.is_prespec(finding.get("meta"))
    store.create(nid, finding, actor=actor, deadline=local_deadline(nid))
    note, letter_dir, odl = "", "", ""
    if make_letter:
        try:
            if pre:  # 사전규격: 공문 대신 규격 의견서(나라장터 의견 등록은 수동)
                p = prespec.write_opinion(nid, finding)
                odl = p.get("deadline") or ""
            else:
                from . import letter

                p = letter.write_letters(nid, finding, letter.targets_for(finding.get("grade"), cfg), cfg)
            letter_dir = p["dir"]
        except Exception as e:  # noqa: BLE001
            note = f"초안 생성 실패: {type(e).__name__}: {e}"
    if pre:
        note = (note + "; " if note else "") + "수동 등록 필요(나라장터 사전규격 의견란)"
    store.set(nid, letter_dir=letter_dir, note=note or None, kind=prespec.KIND if pre else "공문",
              opinion_deadline=odl or None, scope_kind=scope.assess(finding)["kind"])
    if letter_dir and not pre:
        sync_draft_evidence(store, nid, Path(letter_dir))
    store.transition(nid, "검토대기", actor=actor, reason=note or "초안 생성")
    return {"nid": nid, "registered": True, "letter_dir": letter_dir, "note": note}


def sync_draft_evidence(store: Store, nid: str, folder: Path):
    """공문에 보존한 원문 근거와 사건의 대조 문구를 맞춘다."""
    manifest = folder / "manifest.json"
    if manifest.exists():
        m = json.loads(manifest.read_text())
        if "evidence_keys" in m:
            store.set(nid, evidence=json.dumps(m["evidence_keys"], ensure_ascii=False))
        if "reply_due" in m:
            store.set(nid, reply_due=m["reply_due"] or None)


def refresh_pending(store: Store, nid: str, finding: dict, *, cfg=None) -> dict:
    """검토대기의 오래된 초안·생성 실패를 복구한다. 승인된 문서와 대조 기준은 보존한다."""
    from . import config, letter, prespec, scope

    if not scope.included(finding):
        return {"nid": nid, "refreshed": False, "reason": scope.OUTSIDE}

    cfg = cfg or config.load()

    c = store.get(nid)
    if not c or c["status"] != "검토대기" or c.get("kind") == prespec.KIND:
        return {"nid": nid, "refreshed": False}
    folder = Path(c["letter_dir"]) if c.get("letter_dir") else letter.OUT / nid
    try:
        manifest = json.loads((folder / "manifest.json").read_text())
    except (OSError, ValueError):
        manifest = {}
    valid = (manifest.get("draft_fingerprint") == letter.draft_fingerprint(finding, cfg)
             and manifest.get("letters") and all((folder / n).is_file() for n in manifest["letters"])
             and (folder / "evidence.json").is_file() and (folder / "baseline.txt").is_file())
    if valid:
        return {"nid": nid, "refreshed": False}
    try:
        p = letter.write_letters(nid, finding, letter.targets_for(finding.get("grade"), cfg), cfg, out_root=folder.parent)
        store.set(nid, letter_dir=p["dir"], grade=finding.get("grade"), deadline=local_deadline(nid) or c.get("deadline"))
        sync_draft_evidence(store, nid, Path(p["dir"]))
        if (c.get("note") or "").startswith("초안 생성 실패:"):
            store.set(nid, note=None)
        store.note_event(nid, "초안 갱신", actor="pipeline", reason="원문 근거·붙임·시정 대조 기준 갱신")
        return {"nid": nid, "refreshed": True}
    except Exception as e:
        return {"nid": nid, "refreshed": False, "error": f"{type(e).__name__}: {e}"}


# ---------------------------------------------------------------- 명령


def _findings() -> dict:
    return json.loads(FINDINGS.read_text()) if FINDINGS.exists() else {}


def cmd_open(a):
    f = _findings()
    if a.nid not in f:
        raise SystemExit(f"{a.nid}: 탐지 결과에 없습니다.")
    with open_store() as s:
        r = register(s, a.nid, f[a.nid], actor="cli")
        print(a.nid, "등록" if r["registered"] else f"등록 안 함: {r['reason']}", r.get("letter_dir", ""), r.get("note", ""))


def cmd_sent(a):
    import getpass

    with open_store() as s:
        c = s.get(a.nid)
        if not c:
            raise SystemExit(f"{a.nid}: 사건이 없습니다.")
        if c["status"] != "승인":
            raise SystemExit(f"{a.nid}: 현재 '{label(c)}' — 승인된 건만 송부로 기록할 수 있습니다. 먼저 `python -m g2b review` 에서 승인하세요.")
        if not a.yes:
            if not sys.stdin.isatty():
                raise SystemExit("확인 입력을 받을 수 없습니다. 직접 송부했다면 --yes 를 붙여 다시 실행하세요.")
            ans = input(f"{a.nid} 공문을 직접 송부했습니까? 송부로 기록합니다 [y/N] ").strip().lower()
            if ans not in ("y", "yes", "예", "ㅇ"):
                print("취소했습니다.")
                return
        s.mark_sent(a.nid, actor=f"human:{getpass.getuser()}", via=a.via or "", note=a.note or "")
        print(f"{a.nid} 송부 기록({a.via or '경로 미기재'}). 이후 매일 수정 여부를 확인합니다.")


def cmd_list(a):
    with open_store() as s:
        rows = s.list(a.status) if a.status else s.list()
        for c in rows:
            print(f"{label(c):14} {c['grade'] or '':2} {c['nid']} | {(c['title'] or '')[:40]} | 마감 {c.get('deadline') or '-'} | 확인 {c.get('last_check') or '-'} {c.get('last_verdict') or ''}")
        if not rows:
            print("사건이 없습니다.")


def cmd_show(a):
    with open_store() as s:
        c = s.get(a.nid)
        if not c:
            raise SystemExit(f"{a.nid}: 사건이 없습니다.")
        for k, v in c.items():
            print(f"{k:13} {v}")
        print("\n이력:")
        for h in s.history(a.nid):
            print(f"  {h['at']} {h['from_status'] or '-'} → {h['to_status']} [{h['action']}] {h['actor']} {h['reason'] or ''}")
            if h.get("detail") and h["action"] == "회신 기록":
                print(f"    근거: {json.loads(h['detail']).get('reference') or '-'}")
        print("\n확인 기록:")
        for ch in s.checks(a.nid):
            print(f"  {ch['at']} {ch['verdict']} {ch['rows']}")
            if ch["diff"]:
                print("\n".join("    " + x for x in format_diff(json.loads(ch["diff"]))))
            if ch.get("detail") and json.loads(ch["detail"]).get("error"):
                print("    오류: " + json.loads(ch["detail"])["error"])


def cmd_monitor(a):
    from . import config, monitor

    with open_store() as s:
        items = monitor.rows(s, reply_days=config.load().letter.reply_days)
    print(json.dumps(items, ensure_ascii=False, indent=2) if a.json else "\n".join(monitor.markdown(items)))


def cmd_reply(a):
    import getpass

    with open_store() as s:
        s.reply(a.nid, actor=f"human:{getpass.getuser()}", note=a.note, reference=a.reference or "")
    print(f"{a.nid} 회신 기록. 시정 종결은 원문 대조 후 cases close로 확정하세요.")


def cmd_verify(a):
    with open_store() as s:
        from . import config

        res = verify(s, a.nid or None, limit=a.max, auto_close=bool(config.load().follow.auto_close))
        if not res:
            print("확인할 사건이 없습니다.")
        for r in res:
            close = ("→ 종결(" + r["close"] + ")" if r.get("applied") else f"(종결 사유 해당: {r['close']})") if r.get("close") else ""
            print(f"{r['verdict']:16} {r['nid']} 최신 차수={r.get('latest')} {close} {r.get('note', '')} {r.get('error', '')}")
            for line in format_diff(r.get("diff")):
                print("   ", line)


def cmd_diff(a):
    prev, new = local_text(a.prev), local_text(a.new)
    if prev is None or new is None:
        raise SystemExit(f"로컬 텍스트 없음: {a.prev if prev is None else a.new}")
    ev = a.key or []
    if not ev:
        f = _findings().get(a.prev) or _findings().get(a.new)
        if f:
            ev = evidence_keys(f)
    with open_store() as s:
        c = s.get(a.prev)
        if c and not a.key:
            ev = c["evidence"]
    print("\n".join(format_diff(diff_summary(prev, new, ev))))


def _evidence_from_text(nid: str) -> list[str]:
    """사건·탐지 결과가 없는 차수: 받은 텍스트에 탐지기를 돌려 대조 문구를 만든다."""
    f = _findings().get(nid)
    if f and evidence_keys(f):
        return evidence_keys(f)
    from dataclasses import asdict

    from . import detect

    docs = []
    for d in (TEXT / nid, RECHECK / "text" / nid):
        docs += [(p.name, p.read_text(errors="replace")) for p in sorted(d.glob("*.txt"))] if d.is_dir() else []
    fd = detect.analyze(docs, agency=(_findings().get(nid) or {}).get("meta", {}).get("dminsttNm") or "")
    return evidence_keys({"hits": [asdict(h) for h in fd.hits]})


def cmd_probe(a):
    """사건 없이 한 공고의 차수 목록을 조회하고, 이전·최신 차수를 받아(없으면) 차이를 요약한다."""
    no, base = a.nid.rsplit("-", 1)
    r = Remote()
    try:
        rows = r.orders(no) or []
        print("차수 목록:", [(x["order"], x["kind"]) for x in rows])
        if not rows:
            return
        latest = max(rows, key=lambda x: x["order"])["order"]
        texts = {}
        for o in sorted({base, latest}):
            nid = f"{no}-{o}"
            texts[o] = local_text(nid)
            if texts[o] is None:
                print(f"  {nid} 받는 중(data/recheck/)…")
                texts[o] = r.fetch(no, o)
        ev = a.key or _evidence_from_text(a.nid)
        print("대조 문구:", ev)
        case = {"evidence": ev, "base_order": base, "deadline": local_deadline(f"{no}-{latest}") or local_deadline(a.nid)}
        res = assess(case, rows, texts.get(latest) if latest > base else None, texts.get(base))
        print(f"판정: {res['verdict']}" + (f" → 종결 사유 {res['close']}" if res.get("close") else "") + f" (마감 {case['deadline'] or '-'})")
        print("\n".join(format_diff(res.get("diff"))))
        print(f"요청 {r.requests}회")
    finally:
        r.close()


# ---------------------------------------------------------------- 실제 정정공고 훑기(평가용)

SCHEDULE_KEYS = ("slprRcptBgngDt", "slprRcptDdlnDt", "onbsPrnmntDt", "bidQlfcRegDt", "bidDepoPayTermDt")
PRICE_KEYS = ("prspPrce", "alotBgtAmt", "bizAmt", "vatAmt")
QUAL_KEYS = ("mnftrItemLmtYn", "mnftrItemLmtCn", "intpLmtCn", "lcnsLmtYn", "rgnLmtYn", "rgnLmtYnNm", "prfmncLmtYn",
             "itemClsfLmtYn", "itemClsfBdngLmtAtrbNm", "jintCtrtCmnMthoNm", "lrcoPtcpLmtExcpYn", "smrlCmptItemYn")
METHOD_KEYS = ("bidCtrtMthdNm", "stdCtrtMthdNm", "scsbdMthdNm", "scsbdMthdDtlsNm", "pnprDcsnMthoNm")
SPEC_WORDS = re.compile(r"규격|사양|모델|시방|성능|용량|크기|치수|재질|품목|수량|동등|제조사|상표")
QUAL_WORDS = re.compile(r"자격|직접생산|중소기업|면허|업종|지역\s*제한|실적|제한경쟁")
DATE_ONLY = re.compile(r"^[\s\d.:년월일시분()~\-/·,]*(?:까지|부터)?[\s\d.:년월일시분()~\-/·,]*$")


def _detail(path: Path) -> dict:
    try:
        return json.loads(path.read_text()) if path.exists() else {}
    except (OSError, ValueError):
        return {}


def classify_change(prev_detail: dict, new_detail: dict, diff: dict | None) -> dict:
    """정정 내용 분류(순수 함수). 상세 응답 항목 차이 + 첨부 본문 차이.

    반환: {"categories": [...], "fields": {항목: (이전, 새)}, "files_added": [...], "files_removed": [...]}"""
    pm, nm = prev_detail.get("dmItemMap") or {}, new_detail.get("dmItemMap") or {}
    cats, fields = [], {}

    def chk(keys, cat):
        hit = False
        for k in keys:
            a, b = pm.get(k), nm.get(k)
            if (a or b) and str(a) != str(b):
                fields[k] = (a, b)
                hit = True
        if hit and cat not in cats:
            cats.append(cat)

    chk(SCHEDULE_KEYS, "일정")
    chk(PRICE_KEYS, "금액")
    chk(QUAL_KEYS, "참가자격")
    chk(METHOD_KEYS, "계약·낙찰방법")
    chk(("bidPbancNm",), "공고명")
    items = lambda d: sorted((str(i.get("dtlsPrnmNo")), str(i.get("prchsDtlItemQty")), str(i.get("itemDtlSpecCn")))  # noqa: E731
                             for i in (d.get("dmItemItemList") or []))
    if prev_detail and new_detail and items(prev_detail) != items(new_detail):
        cats.append("품목·수량")
        fields["dmItemItemList"] = (len(items(prev_detail)), len(items(new_detail)))
    fn = lambda d: {str(f.get("orgnlAtchFileNm") or f.get("atchFileNm") or f.get("fileNm") or "") for f in (d.get("_files") or [])} - {""}  # noqa: E731
    fa, fb = fn(prev_detail), fn(new_detail)
    added, removed = sorted(fb - fa), sorted(fa - fb)
    if prev_detail and new_detail and (added or removed):
        cats.append("첨부 추가" if added and not removed else "첨부 삭제" if removed and not added else "첨부 교체")
    if diff:
        ch = diff.get("changes")
        if ch is None:  # 예전 형식
            ch = [{"before": x, "after": "", "context": x} for x in (diff.get("removed_sample") or [])] + \
                 [{"before": "", "after": x, "context": x} for x in (diff.get("added_sample") or [])]
        # 바뀐 어절 자체로 먼저 분류하고, 모호하면 문맥으로(참가자격 문장 안의 '제시 규격' 같은 상투어에 끌려가지 않게)
        body = []
        for c in ch:
            frag = f"{c.get('before', '')} {c.get('after', '')}".strip()
            if not frag or DATE_ONLY.match(frag):
                if frag:
                    body.append("일정")
                continue
            # 표 머리글은 '규 격'·'제 품 사 양'처럼 글자 사이를 띄우는 경우가 많아 공백을 뺀 문자열로 본다
            ctx = re.sub(r"\s+", "", c.get("context", ""))
            frag = re.sub(r"\s+", "", frag)
            if QUAL_WORDS.search(frag) or (not SPEC_WORDS.search(frag) and QUAL_WORDS.search(ctx)):
                body.append("참가자격")
            elif SPEC_WORDS.search(frag) or SPEC_WORDS.search(ctx):
                body.append("규격(본문)")
            else:
                body.append("본문 기타")
        if diff.get("same") or (not ch and not diff.get("added_lines") and not diff.get("removed_lines")):
            cats.append("첨부 본문 같음")
        for b in ("참가자격", "규격(본문)", "일정", "본문 기타"):
            if b in body and b not in cats:
                cats.append(b if b != "일정" else "일정(본문)")
        if diff.get("status") == "문구 삭제":
            cats.append("문제 문구 삭제")
    return {"categories": cats or ["변화 확인 안 됨"], "fields": fields, "files_added": added, "files_removed": removed}


def scan_revisions(*, max_search: int = 800, max_fetch: int = 30, out: Path | None = None, remote=None,
                   notices: dict | None = None, log=print) -> dict:
    """차수 000 으로 받은 공고를 공고번호로 다시 검색해 새 차수가 올라온 것을 찾고(이어하기 가능),
    새 차수를 받아(상한 max_fetch) 처음 받은 텍스트와 비교한다. 결과: out/revision_scan.json, out/revision_pairs.md"""
    out = out or (DATA / "eval")
    out.mkdir(parents=True, exist_ok=True)
    sp = out / "revision_scan.json"
    st = json.loads(sp.read_text()) if sp.exists() else {"checked": {}, "pairs": {}}
    if notices is None:
        notices = {}
        for line in (DATA / "notices.jsonl").read_text().splitlines():
            if line.strip():
                j = json.loads(line)
                notices[f"{j['bidNtceNo']}-{j['bidNtceOrd']}"] = j
    targets = sorted({n.rsplit("-", 1)[0] for n in notices if n.endswith("-000") and n.startswith("R")})
    own = remote is None
    searched = 0
    try:
        for biz in targets:
            if biz in st["checked"]:
                continue
            if searched >= max_search:
                break
            if remote is None:
                remote = Remote()
            try:
                rows = remote.orders(biz)
            except Exception as e:  # noqa: BLE001 — 한 건 실패로 멈추지 않는다
                rows = None
                log(f"  {biz} 검색 실패: {type(e).__name__}: {str(e)[:80]}")
            searched += 1
            st["checked"][biz] = {"rows": rows, "at": _now()}
            if searched % 25 == 0:
                sp.write_text(json.dumps(st, ensure_ascii=False, indent=1))
                log(f"  검색 {searched}건 / 새 차수 {sum(1 for v in st['checked'].values() if _newer(v.get('rows')))}건")
        sp.write_text(json.dumps(st, ensure_ascii=False, indent=1))
        fetched = 0
        findings = _findings()
        for biz, v in st["checked"].items():
            latest = _newer(v.get("rows"))
            if not latest or biz in st["pairs"]:
                continue
            base = f"{biz}-000"
            if "취소" in latest["kind"]:
                st["pairs"][biz] = {"base": base, "latest": latest, "verdict": "취소됨", "categories": ["취소"],
                                    "title": (notices.get(base) or {}).get("bidNtceNm"),
                                    "agency": (notices.get(base) or {}).get("dminsttNm")}
                continue
            lid = f"{biz}-{latest['order']}"
            new_text = local_text(lid)
            if new_text is None:
                if fetched >= max_fetch:  # 상한은 새로 받아야 할 때만 센다(이미 받은 차수는 그대로 대조)
                    continue
                if remote is None:
                    remote = Remote()
                new_text = remote.fetch(biz, latest["order"])
                fetched += 1
            prev_text = local_text(base)
            f = findings.get(base) or {}
            ev = evidence_keys(f)
            nd = _detail(RECHECK / "detail" / f"{lid}.json") or _detail(DETAIL / f"{lid}.json")
            dl = detail_deadline(nd) or local_deadline(base)
            res = assess({"evidence": ev, "base_order": "000", "deadline": dl}, [{"order": "000", "kind": "등록공고"}, latest],
                         new_text, prev_text, deadline=dl) if new_text is not None and prev_text is not None else None
            cls = classify_change(_detail(DETAIL / f"{base}.json"), nd, (res or {}).get("diff"))
            st["pairs"][biz] = {"base": base, "latest": latest, "grade": f.get("grade"), "evidence": ev,
                                "verdict": (res or {}).get("verdict", "텍스트 없음"), "close": (res or {}).get("close"),
                                "diff": (res or {}).get("diff"), **cls,
                                "title": (notices.get(base) or {}).get("bidNtceNm"), "agency": (notices.get(base) or {}).get("dminsttNm")}
            sp.write_text(json.dumps(st, ensure_ascii=False, indent=1, default=str))
            log(f"  {lid}: {st['pairs'][biz]['verdict']} {cls['categories']}")
    finally:
        if own and remote is not None:
            remote.close()
    sp.write_text(json.dumps(st, ensure_ascii=False, indent=1, default=str))
    (out / "revision_pairs.md").write_text(revision_report(st))
    return st


def _newer(rows):
    if not rows:
        return None
    latest = max(rows, key=lambda r: r["order"])
    return latest if latest["order"] > "000" else None


def revision_report(st: dict) -> str:
    checked = st.get("checked") or {}
    pairs = st.get("pairs") or {}
    fail = sum(1 for v in checked.values() if v.get("rows") is None)
    newer = [b for b, v in checked.items() if _newer(v.get("rows"))]
    cnt: dict[str, int] = {}
    for p in pairs.values():
        for c in p.get("categories") or []:
            cnt[c] = cnt.get(c, 0) + 1
    L = ["# 실제 정정공고 대조(평가용)", "", f"- 다시 검색한 차수 000 공고: {len(checked)}건(검색 실패 {fail}건)",
         f"- 그 사이 새 차수가 올라온 공고: {len(newer)}건, 대조한 쌍: {len(pairs)}건",
         "- 유형 분포: " + (" / ".join(f"{k} {v}" for k, v in sorted(cnt.items(), key=lambda x: -x[1])) or "-"), "",
         "- 참고: 검색 목록은 공고의 최신 차수만 보여 주므로, 처음 받은 뒤 경과가 짧은 공고(대부분 1~2일)는 정정 쌍이 적게 나온다.", ""]
    for nid, note in (st.get("notes") or {}).items():
        L.append(f"- 사람 판정 {nid}: {note}")
    L += ["", "| 공고 | 차수 | 공고명 / 기관 | 판정 | 바뀐 것 | 상세 항목 차이 | 본문 차이(표본) |", "|---|---|---|---|---|---|---|"]
    for biz, p in sorted(pairs.items()):
        lt = p.get("latest") or {}
        fields = "; ".join(f"{k}: {a} → {b}" for k, (a, b) in list((p.get("fields") or {}).items())[:4])
        d = p.get("diff") or {}
        if d.get("changes") is not None:
            sample = " / ".join(f"「{c['before'][:50]}」→「{c['after'][:50]}」" for c in d["changes"][:3])
            if d.get("moved_lines"):
                sample += f" (순서만 바뀐 줄 {d['moved_lines']}개 제외)"
        else:
            sample = " / ".join(["−" + x[:60] for x in (d.get("removed_sample") or [])[:2]] + ["+" + x[:60] for x in (d.get("added_sample") or [])[:2]])
        files = ""
        if p.get("files_added") or p.get("files_removed"):
            files = f" 첨부 +{len(p.get('files_added') or [])}/−{len(p.get('files_removed') or [])}"
        cell = lambda x: str(x).replace("|", "/").replace("\n", " ")  # noqa: E731
        L.append(f"| {p['base']} | {lt.get('order')} {lt.get('kind', '')} | {cell((p.get('title') or '')[:40])} / {cell((p.get('agency') or '')[:20])} "
                 f"| {p.get('verdict')}{' → ' + p['close'] if p.get('close') else ''} | {', '.join(p.get('categories') or [])}{files} "
                 f"| {cell(fields)[:200]} | {cell(sample)[:220]} |")
    return "\n".join(L) + "\n"


def cmd_scan_revisions(a):
    st = scan_revisions(max_search=a.max_search, max_fetch=a.max_fetch)
    print(f"→ {DATA / 'eval' / 'revision_pairs.md'} (검색 {len(st['checked'])}건, 쌍 {len(st['pairs'])}건)")


def cmd_filed(a):
    import getpass

    with open_store() as s:
        s.filed(a.nid, actor=f"human:{getpass.getuser()}", via=a.via, ref=a.ref)
    print(f"{a.nid} 공식 접수 기록({a.via} {a.ref}).")


def cmd_remind(a):
    from . import config, follow

    cfg = config.load()
    with open_store() as s:
        r = follow.run(s, cfg) if a.run else follow.plan(s, cfg)
    if a.run:
        print(r["_message"])
    print("\n".join(follow.markdown(r)[2:]) or "재요청할 사건 없음")
    for x in r.get("skipped") or []:
        print(f"  건너뜀 {x['nid']}: {x['why']}")


def cmd_remind_sent(a):
    import getpass

    from . import follow

    with open_store() as s:
        n = follow.mark_sent(s, a.nid, actor=f"human:{getpass.getuser()}", via=a.via)
    print(f"{a.nid} 재요청 {n}차 송부 기록({a.via or '경로 미기재'}).")


def cmd_close(a):
    import getpass

    with open_store() as s:
        c = s.get(a.nid)
        if not c:
            raise SystemExit(f"{a.nid}: 사건이 없습니다.")
        if c["status"] == "송부":
            s.transition(a.nid, "확인중", actor=f"human:{getpass.getuser()}", reason="사람 확인")
        s.transition(a.nid, "종결", actor=f"human:{getpass.getuser()}", outcome=a.outcome, reason=a.reason or "사람 확인")
        print(f"{a.nid} 종결({a.outcome})")


def cmd_migrate(a):
    with Store(DB) as s:
        r = migrate_json(s)
        print(f"이전 {len(r['moved'])}건 {r['moved']}, 건너뜀 {len(r['skipped'])}건")


def main():
    ap = argparse.ArgumentParser(prog="g2b cases", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("open", help="탐지 결과로 사건 등록 → 검토대기")
    s.add_argument("nid")
    s.set_defaults(fn=cmd_open)
    s = sub.add_parser("sent", help="승인된 건을 사람이 직접 송부한 뒤 기록")
    s.add_argument("nid")
    s.add_argument("--via", help="송부 경로(문서24, 국민신문고, 이메일, 팩스 등)")
    s.add_argument("--note")
    s.add_argument("--yes", action="store_true", help="확인 질문 없이 기록(직접 송부를 마친 경우)")
    s.set_defaults(fn=cmd_sent)
    s = sub.add_parser("list")
    s.add_argument("--status", choices=STATES)
    s.set_defaults(fn=cmd_list)
    s = sub.add_parser("show")
    s.add_argument("nid")
    s.set_defaults(fn=cmd_show)
    s = sub.add_parser("monitor", help="시정 확인·회신·다음 조치 조회(네트워크 없음)")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_monitor)
    s = sub.add_parser("reply", help="기관 회신과 접수번호·근거 경로 기록")
    s.add_argument("nid")
    s.add_argument("--note", required=True)
    s.add_argument("--reference", help="접수번호, 회신 문서 경로 또는 URL")
    s.set_defaults(fn=cmd_reply)
    s = sub.add_parser("verify", help="송부·확인중 사건 재확인(나라장터 접속)")
    s.add_argument("--nid", nargs="+", help="지정한 사건만(송부 전 사건은 기록만 남기고 상태는 그대로)")
    s.add_argument("--max", type=int, default=20)
    s.set_defaults(fn=cmd_verify)
    s = sub.add_parser("diff", help="두 차수의 로컬 텍스트 차이 요약")
    s.add_argument("prev")
    s.add_argument("new")
    s.add_argument("--key", nargs="+", help="대조할 문구(기본: 사건·탐지 결과의 evidence)")
    s.set_defaults(fn=cmd_diff)
    s = sub.add_parser("probe", help="사건 없이 한 공고의 정정 여부·차이 확인(나라장터 접속)")
    s.add_argument("nid", help="기준 차수 id(예: R26BK01861351-000)")
    s.add_argument("--key", nargs="+")
    s.set_defaults(fn=cmd_probe)
    s = sub.add_parser("scan-revisions", help="차수 000 공고의 새 차수를 찾아 대조(평가용, 나라장터 접속)")
    s.add_argument("--max-search", type=int, default=800)
    s.add_argument("--max-fetch", type=int, default=30)
    s.set_defaults(fn=cmd_scan_revisions)
    s = sub.add_parser("filed", help="이메일로 보낸 사건을 문서24 등 공식 경로로도 보낸 뒤 기록(접수번호)")
    s.add_argument("nid")
    s.add_argument("--via", required=True, help="문서24, 국민신문고, 등기우편 등")
    s.add_argument("--ref", default="", help="접수번호·신청번호")
    s.set_defaults(fn=cmd_filed)
    s = sub.add_parser("remind", help="재요청(리마인드) 대상 보기 — --run 이면 초안 작성·발송(발송 설정을 따름)")
    s.add_argument("--run", action="store_true")
    s.set_defaults(fn=cmd_remind)
    s = sub.add_parser("remind-sent", help="직접 보낸 재요청 공문 기록")
    s.add_argument("nid")
    s.add_argument("--via", default="")
    s.set_defaults(fn=cmd_remind_sent)
    s = sub.add_parser("close", help="정정 추정·문구 유지 사건을 사람이 확인하고 종결")
    s.add_argument("nid")
    s.add_argument("--outcome", required=True, choices=OUTCOMES)
    s.add_argument("--reason", default="")
    s.set_defaults(fn=cmd_close)
    s = sub.add_parser("migrate", help="cases.json → cases.db")
    s.set_defaults(fn=cmd_migrate)
    a = ap.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
