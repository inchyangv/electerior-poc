"""생성된 공문 목록 → data/letters/공문목록.md

사건 대장(data/cases.db)과 공문 폴더(data/letters/<id>/)를 읽어 한 장으로 정리한다. 네트워크·LLM 호출 없음.
운영 중(직접생산 범위) → 범위 밖 이력 → 기각 순, 같은 묶음 안에서는 추천 → 검토 → 참고, 마감 임박순.

    .venv/bin/python scripts/letters_index.py      # 또는 make letters
"""
from __future__ import annotations

import sqlite3
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
LETTERS = DATA / "letters"
OUT = LETTERS / "공문목록.md"
PRI = {"추천": 0, "검토": 1, "참고": 2}
FILES = (("letter_agency.md", "기관 공문"), ("letter_agency.docx", "DOCX"), ("letter_sme.md", "중기청 신고"),
         ("letter_sme.docx", "DOCX"), ("opinion.txt", "사전규격 의견"), ("review.md", "검토 메모"))


def _cell(s, n: int = 60) -> str:
    s = " ".join(str(s or "").split()).replace("|", "／")
    return s if len(s) <= n else s[: n - 1] + "…"


def _deadline(s: str | None) -> tuple[str, str]:
    """(표시, 남은 기간)."""
    if not s:
        return "-", "미상"
    try:
        dt = datetime.strptime(s[:19], "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return s, ""
    days = (dt.date() - datetime.now().date()).days
    return dt.strftime("%m-%d %H:%M"), ("지남" if dt < datetime.now() else f"D-{days}")


def _links(nid: str) -> str:
    d = LETTERS / nid
    out = [f"[{label}]({nid}/{name})" for name, label in FILES if (d / name).exists()]
    if (d / "attachments").is_dir() and any((d / "attachments").iterdir()):
        out.append(f"[근거 첨부]({nid}/attachments/)")
    return " · ".join(out) or "공문 없음"


def rows(db: Path) -> list[dict]:
    con = sqlite3.connect(db)
    con.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in con.execute("select * from cases")]
    finally:
        con.close()


def render(cases: list[dict]) -> str:
    active = [c for c in cases if not c.get("scope_excluded") and c["status"] != "기각"]
    excluded = [c for c in cases if c.get("scope_excluded") and c["status"] != "기각"]
    rejected = [c for c in cases if c["status"] == "기각"]
    key = lambda c: (PRI.get(c.get("priority") or "", 3), c.get("deadline") or "9999")  # noqa: E731
    sent = [c for c in cases if c.get("sent_at")]
    count = lambda xs, p: sum(1 for c in xs if c.get("priority") == p)  # noqa: E731
    with_letter = sum(1 for c in cases if (LETTERS / c["nid"] / "letter_agency.md").exists())

    L = [
        "# 생성된 공문 목록",
        "",
        f"{datetime.now():%Y-%m-%d %H:%M} 생성 · `scripts/letters_index.py`(매일 실행 끝에 자동 갱신, 수동은 `make letters`).",
        "공문은 모두 **초안**이다. 보내기 전에 원문과 대조하고 `make review`로 승인한다. 이 파일은 저장소에 넣지 않는다.",
        "",
        "| 구분 | 건수 |",
        "|---|---|",
        f"| 운영 중(직접생산 범위) | {len(active)} — 추천 {count(active, '추천')} · 검토 {count(active, '검토')} · 참고 {count(active, '참고')} |",
        f"| 범위 밖 이력(운영 목록 제외, 보존) | {len(excluded)} |",
        f"| 기각 | {len(rejected)} |",
        f"| 공문 초안이 있는 사건 | {with_letter} / {len(cases)} |",
        f"| 실제 송부 기록 | {len(sent)} |",
        "",
        "남은 기간은 입찰 마감 기준이다. `지남`이면 시정 요청 실익이 거의 없다. 파일 링크는 이 폴더 기준 상대 경로다.",
    ]

    def table(title: str, xs: list[dict], why: bool = True):
        L.extend(["", f"## {title} ({len(xs)}건)", ""])
        if not xs:
            L.append("없음")
            return
        L.append("| 우선 | 공고번호 | 등급 | 기관 | 공고명 | 마감 | 남음 | 상태 | " + ("사유 | " if why else "") + "파일 |")
        L.append("|---|---|---|---|---|---|---|---|" + ("---|" if why else "") + "---|")
        for c in sorted(xs, key=key):
            dl, left = _deadline(c.get("deadline"))
            st = c["status"] + (f" · 송부 {c['sent_at'][:10]}" if c.get("sent_at") else "") + (
                f" · {c['last_verdict']}" if c.get("last_verdict") else "")
            reason = c.get("priority_why") if why else ""
            L.append(f"| {c.get('priority') or '-'} | `{c['nid']}` | {c.get('grade') or '-'} | {_cell(c.get('agency'), 24)} | "
                     f"{_cell(c.get('title'), 48)} | {dl} | {left} | {_cell(st, 30)} | "
                     + (f"{_cell(reason, 70)} | " if why else "") + f"{_links(c['nid'])} |")

    table("운영 중", active)
    L.extend(["", "<details><summary>범위 밖 이력·기각 펼치기</summary>"])
    table("범위 밖 이력", excluded, why=False)
    if excluded:
        L.extend(["", "범위 밖 사유: " + "; ".join(sorted({_cell(c['scope_excluded'], 50) for c in excluded}))])
    table("기각", rejected, why=False)
    L.extend(["", "</details>", ""])
    return "\n".join(L)


def main() -> int:
    db = DATA / "cases.db"
    if not db.exists():
        print(f"사건 대장 없음: {db}", file=sys.stderr)
        return 1
    LETTERS.mkdir(parents=True, exist_ok=True)
    OUT.write_text(render(rows(db)))
    print(f"→ {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
