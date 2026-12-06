"""지방중소벤처기업청 주간 일괄 신고: 승인한 경쟁제품(M) 사건을 관할 청별로 묶어 신고서 한 부씩 만든다.

- 대상: 등급 M, 승인 이후(승인·송부·확인중), 범위 안, 아직 지방중기청에 신고하지 않은 사건
- 관할: 수요기관 소재지(letter.sme_office — 기관명이 시·도로 시작할 때만). 못 정하면 '관할 미정' 묶음(사람이 청을 고른다)
- 결과: data/reports/sme/<날짜>/<청>.md·.docx, 붙임으로 사건별 letter_sme.docx 사본, batch.json(포함 사건)
- 보내기: 문서24로 청마다 1부(약관상 자동 발송 불가). 보낸 뒤 `python -m g2b sme-batch --mark-sent <폴더> --via 문서24`
  → 승인 상태 사건은 송부로 옮기고(이때부터 수정 확인), 이미 송부한 사건은 이력만 남긴다.
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
from datetime import date, datetime
from pathlib import Path

from . import cases as C

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "data" / "reports" / "sme"
DRAFTED = "지방중기청 일괄 신고 초안"
SENT = "지방중기청 일괄 신고 송부"
UNKNOWN = "관할 미정"


def _reported(store: C.Store, nid: str) -> bool:
    return any(h["action"] == SENT for h in store.history(nid))


def pending(store: C.Store) -> list[dict]:
    out = []
    for c in store.list(("승인", *C.ACTIVE)):
        if c.get("grade") != "M" or c.get("scope_excluded") or c.get("kind") == "사전규격 의견":
            continue
        if _reported(store, c["nid"]):
            continue
        out.append(c)
    return out


def _fmt(d) -> str:
    return f"{d.year}. {d.month}. {d.day}."


def _won(v) -> str:
    try:
        return f"{float(v):,.0f}원" if float(v) else "미상"
    except (TypeError, ValueError):
        return "미상"


def build(store: C.Store, cfg, *, today: date | None = None, out_root: Path | None = None) -> dict:
    """청별 신고서를 만든다. 반환 {"dir", "groups": {청: {"md", "docx", "nids"}}}"""
    from . import letter

    today = today or date.today()
    items = pending(store)
    if not items:
        return {"dir": "", "groups": {}}
    findings = C._findings()
    groups: dict[str, list[dict]] = {}
    for c in items:
        hit = letter.sme_office(c.get("agency") or "")
        groups.setdefault(f"{hit[0]}({hit[1]})" if hit else UNKNOWN, []).append(c)
    folder = (out_root or OUT) / today.isoformat()
    folder.mkdir(parents=True, exist_ok=True)
    s = cfg.sender
    res = {"dir": str(folder), "groups": {}}
    for office, cs in sorted(groups.items()):
        name = re.sub(r"[^\w가-힣]+", "_", office.split("(")[0]).strip("_") or "unknown"
        att = folder / f"{name}_붙임"
        att.mkdir(exist_ok=True)
        L = [s.org or "(발신 기관명)", "", f"수신  {office if office != UNKNOWN else '관할 지방중소벤처기업청장(공공구매 담당 과장)'}", "(경유)",
             f"제목  공공기관 입찰공고의 중소기업자간 경쟁제품 관련 법령 위반 의심 사항 일괄 신고({len(cs)}건, {_fmt(today)})",
             letter.RULE,
             "1. 아래 공공기관 입찰공고에서 중소기업자간 경쟁제품을 구매하면서 중소기업자간 경쟁입찰이나 직접생산 확인을 적용하지 않은 것으로 "
             "보이는 사항을 확인하여 신고하오니, 「중소기업제품 구매촉진 및 판로지원에 관한 법률」 제21조 및 「중소기업제품 공공구매제도 "
             "운영요령」 제42조에 따라 사실 확인과 개선 권고 등 필요한 조치를 하여 주시기 바랍니다.",
             "2. 신고 대상"]
        for i, c in enumerate(sorted(cs, key=lambda x: (x.get("deadline") or "9999", x["nid"]))):
            v = findings.get(c["nid"]) or {}
            m = v.get("meta") or {}
            no, order = c["nid"].rsplit("-", 1)
            comp = ", ".join(v.get("competition_items") or []) or "-"
            mark = letter._ITEM[i] if i < len(letter._ITEM) else str(i + 1)
            L.append(f"  {mark}. {c.get('agency') or m.get('dminsttNm') or ''} — {c.get('title') or m.get('bidNtceNm') or ''}")
            L.append(f"    공고번호 {no}(차수 {order}) / 품목 {comp} / 추정가격 {_won(m.get('presmptPrce') or v.get('price'))}"
                     f" / 입찰 마감 {c.get('deadline') or '미상'}")
            src = Path(c.get("letter_dir") or "") / "letter_sme.docx"
            if src.is_file():
                shutil.copy2(src, att / f"{i + 1:02d}_{c['nid']}_신고서.docx")
        L += ["3. 관계 법령",
              f"  가. {letter.LAW['compete'][0]}: {letter.LAW['compete'][1]}",
              f"  나. {letter.LAW['direct'][0]}: {letter.LAW['direct'][1]}",
              "4. 요청 사항",
              "  가. 위 공공기관에 대한 사실 확인 및 개선 권고(입찰 마감 전인 건은 입찰절차 중지 명령 검토)",
              "  나. 처리 결과 통지",
              f"붙임  건별 신고서 {len(cs)}부.  끝.", "",
              f"                {s.name or '(발신 명의)'}", "━" * 40,
              f"{s.person or '(담당자)'}", f"시행  ({_fmt(today)})    접수",
              f"우 {s.address or '(주소)'}", f"{('전화번호 ' + s.phone) if s.phone else '(연락처)'} / {s.email or ''}", letter.RULE]
        text = "\n".join(L) + "\n"
        md = folder / f"{name}.md"
        md.write_text(text)
        docx = folder / f"{name}.docx"
        letter.write_docx(text, docx)
        nids = [c["nid"] for c in cs]
        for n in nids:
            store.note_event(n, DRAFTED, actor="sme-batch", reason=str(md))
        res["groups"][office] = {"md": str(md), "docx": str(docx), "nids": nids, "attachments": str(att)}
    (folder / "batch.json").write_text(json.dumps(res, ensure_ascii=False, indent=1))
    return res


def mark_sent(store: C.Store, folder: Path, *, via: str, actor: str, office: str | None = None) -> list[str]:
    """문서24 등으로 보낸 뒤 기록. office 를 주면 그 청 묶음만."""
    b = json.loads((Path(folder) / "batch.json").read_text())
    done = []
    for off, g in b["groups"].items():
        if office and office not in off:
            continue
        for nid in g["nids"]:
            c = store.get(nid)
            if not c or _reported(store, nid):
                continue
            if c["status"] == "승인":
                store.mark_sent(nid, actor=actor, via=f"지방중기청 신고({via})", note=off)
            store.note_event(nid, SENT, actor=actor, reason=f"{off} {via}")
            done.append(nid)
    return done


def due(store: C.Store, *, weekday: int = 0, now: datetime | None = None) -> bool:
    """자동 실행에서 주 1회(기본 월요일) 또는 지난 묶음 뒤 7일이 지나면 만든다."""
    now = now or datetime.now()
    last = store.meta_get("sme_batch_last")
    if last and (now - datetime.fromisoformat(last)).days < 7 and now.weekday() != weekday:
        return False
    if last and last[:10] == now.date().isoformat():
        return False
    return now.weekday() == weekday or not last or (now - datetime.fromisoformat(last)).days >= 7


def step(store: C.Store, cfg, *, now: datetime | None = None) -> dict:
    """파이프라인 단계: 주 1회 묶음 초안."""
    now = now or datetime.now()
    n = len(pending(store))
    if not due(store, now=now):
        return {"_status": "건너뜀", "_message": f"이번 주 묶음 이미 만듦 또는 월요일 아님(대기 {n}건)", "pending": n}
    if not n:
        store.meta_set("sme_batch_last", now.isoformat(timespec="seconds"))
        return {"_status": "성공", "_message": "신고할 승인 M 사건 없음", "pending": 0}
    r = build(store, cfg, today=now.date())
    store.meta_set("sme_batch_last", now.isoformat(timespec="seconds"))
    msg = ", ".join(f"{k} {len(g['nids'])}건" for k, g in r["groups"].items())
    return {"_status": "성공", "_message": f"지방중기청 일괄 신고 초안 {len(r['groups'])}부 — {msg} → {r['dir']}", **r}


def main(argv=None):
    from . import config

    ap = argparse.ArgumentParser(prog="g2b sme-batch", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--list", action="store_true", help="신고 대기 M 사건과 관할 청만 보기")
    ap.add_argument("--mark-sent", metavar="DIR", help="보낸 묶음 폴더(data/reports/sme/날짜)")
    ap.add_argument("--office", help="--mark-sent 에서 이 청 묶음만(예: 강원)")
    ap.add_argument("--via", default="문서24")
    a = ap.parse_args(argv)
    cfg = config.load()
    import getpass

    from . import letter

    with C.open_store() as s:
        if a.list:
            for c in pending(s):
                hit = letter.sme_office(c.get("agency") or "")
                print(f"{c['nid']} [{C.label(c)}] {(c.get('agency') or '')[:24]} → {hit[0] if hit else UNKNOWN}")
            return 0
        if a.mark_sent:
            done = mark_sent(s, Path(a.mark_sent), via=a.via, actor=f"human:{getpass.getuser()}", office=a.office)
            print(f"{len(done)}건 지방중기청 신고 송부 기록({a.via}). 이후 매일 수정 확인.")
            return 0
        r = build(s, cfg)
        if not r["groups"]:
            print("신고할 승인 M 사건이 없습니다(승인은 `python -m g2b review`).")
            return 0
        for off, g in r["groups"].items():
            print(f"{off}: {len(g['nids'])}건 → {g['docx']}")
        print(f"문서24로 청마다 보낸 뒤: python -m g2b sme-batch --mark-sent {r['dir']} --via 문서24")
    return 0
