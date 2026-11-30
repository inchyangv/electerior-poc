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


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _norm(s: str) -> str:
    return re.sub(r"\s+", "", s)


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

    def list(self, status: str | tuple | None = None) -> list[dict]:
        if status is None:
            rows = self.db.execute("SELECT * FROM cases ORDER BY created, nid")
        else:
            st = (status,) if isinstance(status, str) else tuple(status)
            rows = self.db.execute(f"SELECT * FROM cases WHERE status IN ({','.join('?' * len(st))}) ORDER BY created, nid", st)
        return [self._row(r) for r in rows]

    def history(self, nid: str) -> list[dict]:
        return [dict(r) for r in self.db.execute("SELECT * FROM history WHERE nid=? ORDER BY id", (nid,))]

    def checks(self, nid: str) -> list[dict]:
        return [dict(r) for r in self.db.execute("SELECT * FROM checks WHERE nid=? ORDER BY id", (nid,))]

    def counts(self) -> dict[str, int]:
        return {r[0]: r[1] for r in self.db.execute("SELECT status, COUNT(*) FROM cases GROUP BY status")}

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
            self.db.execute(f"UPDATE cases SET {', '.join(k + '=?' for k in sets)} WHERE nid=?", (*sets.values(), nid))
            self._hist(nid, frm, to, action, actor, reason, detail)
        return self.get(nid)

    def transition(self, nid: str, to: str, *, actor: str = "system", reason: str = "", outcome: str | None = None,
                   detail=None) -> dict:
        """자동 처리용 전이. 승인·송부는 여기서 할 수 없다."""
        if to in HUMAN_ONLY:
            raise TransitionError(f"{nid}: '{to}' 은 사람만 기록할 수 있습니다(review / cases sent).")
        return self._move(nid, to, action="상태 변경", actor=actor, reason=reason, outcome=outcome, detail=detail)

    def approve(self, nid: str, *, reviewer: str, reason: str = "", docno: str = "") -> dict:
        """review 명령에서만 부른다."""
        if not reviewer:
            raise TransitionError("승인자는 비울 수 없습니다.")
        return self._move(nid, "승인", action="승인", actor=f"review:{reviewer}", reason=reason,
                          extra={"docno": docno} if docno else None)

    def auto_approve(self, nid: str, *, reason: str, docno: str = "") -> dict:
        """정책 기반 자동 승인(send.py 만 부른다). 이력 행위자는 auto-policy 로 사람 승인과 구분한다."""
        return self._move(nid, "승인", action="자동 승인", actor=AUTO_ACTOR, reason=reason,
                          extra={"docno": docno} if docno else None)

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

    def update_send(self, send_id: int, *, status: str, error: str = ""):
        with self.db:
            self.db.execute("UPDATE sends SET status=?, error=?, at=? WHERE id=?", (status, error, _now(), send_id))

    def sends(self, nid: str | None = None) -> list[dict]:
        q, a = ("SELECT * FROM sends WHERE nid=? ORDER BY id", (nid,)) if nid else ("SELECT * FROM sends ORDER BY id", ())
        return [dict(r) for r in self.db.execute(q, a)]

    def was_sent(self, nid: str) -> bool:
        # 'sending'(전송 시작 후 결과 기록 전 중단)도 보낸 것으로 본다 — 이중 발송보다 사람 확인이 낫다
        return self.db.execute("SELECT 1 FROM sends WHERE nid=? AND mode='smtp' AND status IN ('sent','sending')",
                               (nid,)).fetchone() is not None

    def sent_count_on(self, day: str) -> int:
        return self.db.execute("SELECT COUNT(*) FROM sends WHERE mode='smtp' AND status IN ('sent','sending') AND at LIKE ?",
                               (day + "%",)).fetchone()[0]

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
        """보류: 상태는 검토대기 그대로, 이력만 남긴다."""
        c = self.get(nid)
        if not c or c["status"] != "검토대기":
            raise TransitionError(f"{nid}: 검토대기 건만 보류할 수 있습니다.")
        with self.db:
            self._hist(nid, "검토대기", "검토대기", "보류", f"review:{reviewer}", reason)
        return c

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

    def add_check(self, nid: str, rows, verdict: str, diff=None):
        with self.db:
            self.db.execute("INSERT INTO checks(nid, at, rows, verdict, diff) VALUES (?,?,?,?,?)",
                            (nid, _now(), json.dumps(rows, ensure_ascii=False), verdict,
                             json.dumps(diff, ensure_ascii=False) if diff else None))
            self.db.execute("UPDATE cases SET last_check=?, last_verdict=? WHERE nid=?", (_now(), verdict, nid))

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
    return f"종결({c['outcome']})" if c["status"] == "종결" and c.get("outcome") else c["status"]


# ---------------------------------------------------------------- cases.json 이전


def migrate_json(store: Store, path: Path = CASES) -> dict:
    """예전 cases.json 을 옮긴다. 이미 있는 사건은 건너뛴다(여러 번 돌려도 같음)."""
    out = {"moved": [], "skipped": []}
    if not path.exists():
        return out
    old = json.loads(path.read_text())
    for nid, v in old.items():
        if store.get(nid):
            out["skipped"].append(nid)
            continue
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
        out["moved"].append(nid)
    store.meta_set("migrated_cases_json", _now())
    return out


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
    """수정 여부를 대조할 핵심 문자열: 브랜드 강제 문구 주변, 모델명."""
    keys = []
    for h in v["hits"]:
        if h["models"]:
            keys += h["models"][:2]
        elif h.get("mandate"):
            i = h["snippet"].find(h["matched"])
            keys.append(h["snippet"][max(0, i - 12) : i + len(h["matched"]) + 18])
    out = []
    for k in keys:
        k = _norm(k)
        if len(k) >= 5 and k not in out:
            out.append(k)
    return out[:8]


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
        if not ch.isspace():
            chars.append(ch)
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
    removed, added = [], []
    for tag, a1, a2, b1, b2 in sm.get_opcodes():
        if tag in ("replace", "delete"):
            removed += pl[a1:a2]
        if tag in ("replace", "insert"):
            added += nl[b1:b2]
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
        "removed_sample": [x[:200] for x in removed[:5]],
        "added_sample": [x[:200] for x in added[:5]],
    }


def assess(case: dict, rows: list[dict], new_text: str | None = None, prev_text: str | None = None,
           *, now: datetime | None = None, deadline: str | None = None) -> dict:
    """수정 확인 판정(네트워크 없음).

    case: {"evidence": [...], "base_order": "000", "deadline": "YYYY-MM-DD HH:MM:SS"}
    rows: 같은 공고번호의 검색 결과 [{"order","kind"}]
    new_text: 최신 차수 텍스트(새 차수가 있을 때), prev_text: 기준 차수 텍스트
    deadline: 최신 차수의 입찰 마감(없으면 case 의 것)
    반환: {"verdict", "close": 종결 사유 또는 None, "diff": 차이 요약 또는 None, "latest": 최신 차수}
    """
    now = now or datetime.now()
    base = case.get("base_order") or "000"
    dl = parse_dt(deadline or case.get("deadline"))
    passed = bool(dl and now > dl)
    v = judge(case, base, rows, new_text)
    if v.startswith("정정됨") and not case.get("evidence"):
        v = "정정됨(대조 문구 없음)"  # 무엇이 빠졌는지 판단할 근거가 없으면 종결하지 않는다
    latest = max(rows, key=lambda r: r["order"])["order"] if rows else None
    out = {"verdict": v, "close": None, "diff": None, "latest": latest, "deadline_passed": passed}
    if v == "취소됨":
        out["close"] = "취소됨"
    elif v == "정정됨(문구 삭제)":
        out["close"] = "정정됨"
    elif v == "미수정" and passed:
        out["verdict"], out["close"] = "미수정 마감", "미수정 마감"
    elif v == "정정됨(문구 유지)" and passed:
        out["verdict"], out["close"] = "미수정 마감", "미수정 마감"
        out["note"] = "정정공고가 나왔으나 문제 문구가 남은 채 마감"
    if new_text is not None and prev_text is not None:
        out["diff"] = diff_summary(prev_text, new_text, case.get("evidence") or [])
    return out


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


def local_deadline(nid: str) -> str:
    for d in (DETAIL, RECHECK / "detail"):
        p = d / f"{nid}.json"
        if p.exists():
            try:
                m = json.loads(p.read_text()).get("dmItemMap") or {}
                if m.get("slprRcptDdlnDt"):
                    return str(m["slprRcptDdlnDt"])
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
        """data/recheck/raw/<id>/ 로 받는다(수집 데이터 data/raw 를 건드리지 않음)."""
        nid = f"{biz_no}-{order}"
        b = self.browser
        old = (getattr(b, "RAW", None), getattr(b, "DETAIL", None))
        b.RAW, b.DETAIL = RECHECK / "raw", RECHECK / "detail"
        try:
            self._wait()
            r = self.g.fetch_notice(biz_no, order)
        finally:
            b.RAW, b.DETAIL = old
        if r.get("error") and not r.get("downloads"):
            print(f"  {nid}: 받기 실패 {r.get('error')}")
        # 검색 목록에는 최신 차수만 나와서, 이전 차수를 요청하면 최신 차수가 열린다 — 차수가 다르면 버린다
        got = fetched_order(RECHECK / "detail" / f"{nid}.json")
        if got and got != order:
            import shutil

            real = f"{biz_no}-{got}"
            for base in (RECHECK / "raw", RECHECK / "detail"):
                src = base / (nid if base.name == "raw" else f"{nid}.json")
                dst = base / (real if base.name == "raw" else f"{real}.json")
                if src.exists():
                    if dst.exists():
                        shutil.rmtree(src) if src.is_dir() else src.unlink()
                    else:
                        src.rename(dst)
            print(f"  {nid}: 화면이 차수 {got} 를 열었습니다(이전 차수는 공개 검색으로 받을 수 없음) — {real} 로 저장")
            return None
        txt = local_text(nid)
        if txt is not None:
            (RECHECK / "text").mkdir(parents=True, exist_ok=True)
            d = RECHECK / "text" / nid
            d.mkdir(exist_ok=True)
            (d / "all.txt").write_text(txt)
        return txt


def fetched_order(detail_path: Path) -> str | None:
    try:
        m = json.loads(detail_path.read_text()).get("dmItemMap") or {}
    except (OSError, json.JSONDecodeError):
        return None
    return m.get("bidPbancOrd")


def check_case(store: Store, c: dict, remote, *, now: datetime | None = None, record: bool = True) -> dict:
    """사건 하나를 재확인. 송부·확인중이면 상태를 옮기고, 그 밖의 상태면 확인 기록만 남긴다."""
    nid = c["nid"]
    no, base = c["biz_no"], c["base_order"]
    rows = remote.orders(no)
    if rows is None:
        res = {"verdict": "확인불가", "close": None, "diff": None, "latest": None, "error": "검색 실패"}
        rows = []
    else:
        new_text = prev_text = None
        deadline = c.get("deadline") or local_deadline(nid)
        latest = max(rows, key=lambda r: r["order"]) if rows else None
        if latest and latest["order"] > base and "취소" not in latest["kind"]:
            lid = f"{no}-{latest['order']}"
            new_text = local_text(lid)
            if new_text is None:
                new_text = remote.fetch(no, latest["order"])
            prev_text = local_text(nid)
            deadline = local_deadline(lid) or deadline
        res = assess({**c, "deadline": deadline}, rows, new_text, prev_text, now=now, deadline=deadline)
    res["applied"] = False
    if record:
        store.add_check(nid, rows, res["verdict"], res.get("diff"))
        if c["status"] not in ACTIVE:
            res["note"] = (res.get("note") or "") + f"송부 전({c['status']}) — 확인 기록만 남김"
        if c["status"] == "송부":
            store.transition(nid, "확인중", actor="verify", reason="첫 재확인")
            c = store.get(nid)
        if c["status"] == "확인중" and res.get("close"):
            store.transition(nid, "종결", actor="verify", outcome=res["close"], reason=res["verdict"],
                             detail={"rows": rows, "note": res.get("note")})
            res["applied"] = True
    return res


def verify(store: Store, nids: list[str] | None = None, *, limit: int = 20, remote=None, now=None) -> list[dict]:
    """송부·확인중 사건(또는 지정한 사건)을 재확인. remote 를 주면 그것을 쓴다(시험용)."""
    todo = [store.get(n) for n in nids] if nids else store.list(ACTIVE)
    todo = [c for c in todo if c][:limit]
    if not todo:
        return []
    own = remote is None
    remote = remote or Remote()
    out = []
    try:
        for c in todo:
            try:
                r = check_case(store, c, remote, now=now)
            except Exception as e:  # noqa: BLE001 — 한 건 실패가 나머지를 막지 않게
                r = {"verdict": "확인불가", "error": f"{type(e).__name__}: {e}"}
            r["nid"] = c["nid"]
            out.append(r)
    finally:
        if own:
            remote.close()
    return out


# ---------------------------------------------------------------- 등록(파이프라인·수동 공용)


def register(store: Store, nid: str, finding: dict, *, actor: str, make_letter: bool = True) -> dict:
    """탐지 → (초안 생성) → 검토대기. 이미 있거나 같은 공고번호의 사건이 있으면 등록하지 않는다."""
    no = nid.rsplit("-", 1)[0]
    if store.get(nid):
        return {"nid": nid, "registered": False, "reason": "이미 등록됨"}
    if store.by_biz(no):
        return {"nid": nid, "registered": False, "reason": f"같은 공고번호 사건 있음({store.by_biz(no)[0]['nid']})"}
    store.create(nid, finding, actor=actor, deadline=local_deadline(nid))
    note, letter_dir = "", ""
    if make_letter:
        try:
            from . import letter

            p = letter.write_letters(nid, finding, ("agency", "sme") if finding.get("grade") == "M" else ("agency",))
            letter_dir = p["dir"]
        except Exception as e:  # noqa: BLE001
            note = f"초안 생성 실패: {type(e).__name__}: {e}"
    store.set(nid, letter_dir=letter_dir, note=note or None)
    store.transition(nid, "검토대기", actor=actor, reason=note or "초안 생성")
    return {"nid": nid, "registered": True, "letter_dir": letter_dir, "note": note}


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
        print("\n확인 기록:")
        for ch in s.checks(a.nid):
            print(f"  {ch['at']} {ch['verdict']} {ch['rows']}")
            if ch["diff"]:
                print("\n".join("    " + x for x in format_diff(json.loads(ch["diff"]))))


def cmd_verify(a):
    with open_store() as s:
        res = verify(s, a.nid or None, limit=a.max)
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
    if f and f.get("hits"):
        return evidence_keys(f)
    from dataclasses import asdict

    from . import detect

    docs = []
    for d in (TEXT / nid, RECHECK / "text" / nid):
        docs += [(p.name, p.read_text(errors="replace")) for p in sorted(d.glob("*.txt"))] if d.is_dir() else []
    fd = detect.analyze(docs)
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
    s = sub.add_parser("migrate", help="cases.json → cases.db")
    s.set_defaults(fn=cmd_migrate)
    a = ap.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
