"""첨부 파싱 + 탐지 → 보고서, 첨부 다시 받기.

  python -m g2b scan [--llm]      # data/raw/<공고번호-차수>/ 전체 검사(--llm: A/T/M/P/B 후보에 LLM 2차 판정)
  python -m g2b scan-dir <폴더>   # 직접 받은 파일 폴더 검사
  python -m g2b refetch --list | --missing-state | --nid ID ... [--limit N]   # 첨부를 새 방식으로 다시 받기(나라장터 접속)
"""
from __future__ import annotations

import argparse
import csv
import re
import time
import json
from dataclasses import asdict
from datetime import datetime
from pathlib import Path

from . import detect, extract, institution
from . import grades as G

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
NOTICES = DATA / "notices.jsonl"
RAW = DATA / "raw"
TEXT = DATA / "text"
META_FIELDS = ["bidNtceNm", "ntceInsttNm", "dminsttNm", "bidNtceDt", "cntrctCnclsMthdNm", "presmptPrce", "bidNtceDtlUrl", "stage"]


def notice_id(item: dict) -> str:
    return f"{item.get('bidNtceNo', 'unknown')}-{item.get('bidNtceOrd', '000')}"


def _load_notices() -> dict[str, dict]:
    out = {}
    if NOTICES.exists():
        for line in NOTICES.read_text().splitlines():
            if line.strip():
                it = json.loads(line)
                out[notice_id(it)] = it
    return out


PARSE_CACHE = DATA / "parse_cache"


def _folder_signature(folder: Path) -> list:
    """첨부 파일 구성과 파서 버전(extract.PARSER_VERSION)이 그대로인지 판별하는 값."""
    sig = [[p.name, p.stat().st_size, p.stat().st_mtime_ns] for p in sorted(folder.iterdir()) if p.is_file()]
    # 파일 수정 시각이 아니라 파서 버전으로 판단한다. 수정 시각을 쓰면 결과가 같은 수정(로그·주석)에도
    # 캐시 전체가 무효가 되어 탐지가 2시간 이상 걸렸다(2026-12-02).
    return [sig, [f"parser:{extract.PARSER_VERSION}"]]


def _cache_path(folder: Path, text_dir: Path) -> Path:
    return PARSE_CACHE / f"{text_dir.parent.name}__{folder.name}.json"


def _cache_fresh(folder: Path, text_dir: Path) -> bool:
    """파싱 캐시가 지금 첨부 구성·파서 버전과 맞는지."""
    cache = _cache_path(folder, text_dir)
    if not cache.exists():
        return False
    try:
        return json.loads(cache.read_text()).get("sig") == _folder_signature(folder)
    except (OSError, ValueError):
        return False


def _scan_folder(folder: Path, text_dir: Path):
    """파싱 결과를 공고 단위로 캐시한다. 첨부나 파서가 바뀌지 않았으면 다시 파싱하지 않는다."""
    cache = _cache_path(folder, text_dir)
    sig = _folder_signature(folder)
    if cache.exists():
        try:
            c = json.loads(cache.read_text())
            if c.get("sig") == sig:
                return [tuple(d) for d in c["docs"]], c["stats"]
        except (ValueError, KeyError):
            pass
    docs, stats = _parse_folder(folder, text_dir)
    PARSE_CACHE.mkdir(parents=True, exist_ok=True)
    tmp = cache.with_name(cache.name + ".tmp")  # 병렬 파싱 중 중단돼도 반쯤 쓴 캐시가 남지 않게
    tmp.write_text(json.dumps({"sig": sig, "docs": docs, "stats": stats}, ensure_ascii=False))
    tmp.replace(cache)
    return docs, stats


def _warm_one(folder: str, text_dir: str, cache_dir: str = "") -> str:
    """프로세스 풀 작업: 폴더 하나를 파싱해 캐시에 넣는다. 실패는 문자열로 돌려준다(탐지 루프가 다시 시도)."""
    global PARSE_CACHE
    if cache_dir:
        PARSE_CACHE = Path(cache_dir)
    try:
        _scan_folder(Path(folder), Path(text_dir))
        return ""
    except Exception as e:  # noqa: BLE001 — 한 공고의 실패가 나머지를 막지 않게
        return f"{Path(folder).name}: {type(e).__name__}: {str(e)[:160]}"


def _parse_workers() -> int:
    import os

    env = os.environ.get("G2B_PARSE_WORKERS")
    if env and env.strip().isdigit():
        return max(1, int(env))
    try:
        from . import config

        return max(1, int(config.load().run.parse_workers))
    except Exception:  # noqa: BLE001
        return 1


def prewarm_parse_cache(folders: list[Path], tag: str, workers: int | None = None, log=print, force: bool = False) -> dict:
    """캐시가 없거나 오래된 폴더만 여러 프로세스로 미리 파싱한다. 탐지 루프는 그 뒤 캐시만 읽는다.
    파서 버전이 바뀐 날 전체 재파싱(4천여 건, 순차 2시간 이상)을 줄이려는 것이다. 결과(캐시 내용)는 순차 파싱과 같다."""
    import os
    from concurrent.futures import ProcessPoolExecutor, as_completed

    workers = workers or _parse_workers()
    stale = [f for f in folders if not _cache_fresh(f, TEXT / tag / f.name)]
    out = {"stale": len(stale), "workers": workers, "errors": []}
    if workers <= 1 or len(stale) < 8:
        if force:  # --warm-cache: 병렬이 아니어도 지금 갱신한다
            out["errors"] = [e for e in (_warm_one(str(f), str(TEXT / tag / f.name)) for f in stale) if e]
        return out
    workers = min(workers, max(1, (os.cpu_count() or 2) - 1))
    out["workers"] = workers
    t0 = time.time()
    log(f"  파싱 캐시 갱신: {len(stale)}건, 프로세스 {workers}개")
    done = 0
    with ProcessPoolExecutor(max_workers=workers) as ex:
        futs = [ex.submit(_warm_one, str(f), str(TEXT / tag / f.name), str(PARSE_CACHE)) for f in stale]
        for fut in as_completed(futs):
            done += 1
            try:
                err = fut.result()
            except Exception as e:  # noqa: BLE001 — 작업 프로세스가 죽은 경우 등
                err = f"{type(e).__name__}: {str(e)[:160]}"
            if err:
                out["errors"].append(err)
            if done % 500 == 0:
                log(f"  파싱 캐시 {done}/{len(stale)} ({time.time() - t0:.0f}초)")
    out["seconds"] = round(time.time() - t0, 1)
    log(f"  파싱 캐시 갱신 끝: {len(stale)}건 {out['seconds']}초, 오류 {len(out['errors'])}건(탐지 단계에서 다시 시도)")
    return out


def _parse_folder(folder: Path, text_dir: Path):
    """폴더 하나(=공고 하나)의 모든 파일을 파싱. (docs, 파싱 통계) 반환."""
    docs, stats = [], {"files": 0, "ok": 0, "errors": [], "skipped": [], "ocr": [], "partial": []}
    for p in sorted(folder.iterdir()):
        if not p.is_file() or p.name.endswith(("_ERROR.txt", ".part")) or p.name.startswith("."):
            continue
        res = extract.extract_file(p)
        # 사전규격·발주계획 첨부(공고 밖)는 출처 앞에 단계 이름을 붙여 공고 본문과 구분한다
        outside = re.match(r"^(사전규격|발주계획)", p.name)
        for node in res.flat():
            name = node.name
            if outside and not name.startswith(outside.group(1)):
                name = f"{outside.group(1)}/{name}"
            # 일부만 읽음(OCR 쪽수 상한, 예산 초과로 건너뛴 멤버 등) — ZIP 은 자기 사유가 있을 때만(자식 때문이면 자식이 따로 남음)
            if getattr(node, "partial", False) and not node.error and (node.kind != "zip" or getattr(node, "note", "")):
                stats["partial"].append(f"{name}: {getattr(node, 'note', '') or '일부만 읽음'}")
            if node.kind == "zip" and not node.error:
                continue
            if getattr(node, "skipped", False):  # 도면·이미지 전용 등 '대상 아님'(파싱 실패가 아님)
                stats["skipped"].append(f"{name}: {getattr(node, 'note', '') or '대상 아님'}")
                continue
            stats["files"] += 1
            if (getattr(node, "note", "") or "").startswith("OCR") and not node.error:
                stats["ocr"].append(name)
            if node.error:
                stats["errors"].append(f"{name}: {node.error}")
            elif node.text.strip():
                stats["ok"] += 1
                docs.append((name, node.text))
        text_dir.mkdir(parents=True, exist_ok=True)
        (text_dir / (p.name + ".txt")).write_text(res.all_text())
    if text_dir.is_dir():  # 원본에서 사라진 파일의 텍스트 캐시는 지운다(옛 근거가 판정에 섞이지 않게)
        current = {p.name + ".txt" for p in folder.iterdir() if p.is_file()}
        for t in text_dir.glob("*.txt"):
            if t.name not in current:
                t.unlink()
    return docs, stats


def _write_report(rows: list[dict], findings: dict, out_csv: Path, out_json: Path):
    from . import scope

    for row in rows:
        v = scope.apply(findings[row["공고번호"]])
        row["등급"] = v["grade"]
        row["탐지범위"] = v["detection_scope"]["reason"]
    rows.sort(key=lambda r: (G.order(r["등급"]), r["공고번호"]))
    with out_csv.open("w", newline="", encoding="utf-8-sig") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)
    out_json.write_text(json.dumps(findings, ensure_ascii=False, indent=1))
    keys = G.all_seen(r["등급"] for r in rows)
    by = {g: sum(r["등급"] == g for r in rows) for g in keys}
    perr = sum(r["파싱실패"] for r in rows)
    pall = sum(r["파일수"] for r in rows)
    pskip = sum(r.get("대상아님", 0) for r in rows)
    pocr = sum(r.get("OCR", 0) for r in rows)
    print(f"공고 {len(rows)}건: " + " / ".join(f"{g if g != '-' else '해당없음'} {by[g]}" for g in keys))
    print(f"파일 {pall}개 중 파싱 실패 {perr}개, OCR {pocr}개 / 대상 아님(별도) {pskip}개")
    att = {s: sum(r.get("첨부상태") == s for r in rows) for s in ATTACH_STATES}
    att["미기록"] = sum(not r.get("첨부상태") for r in rows)
    und = sum(bool(r.get("판단불가")) for r in rows)
    print("첨부: " + " / ".join(f"{k} {v}" for k, v in att.items()) + f" — 판단 불가(탐지 제외) {und}건")
    out_md = out_csv.with_suffix(".md")
    out_md.write_text(_summary_md(rows, by, pall, perr, pskip, pocr, att, und))
    print(f"→ {out_md}\n→ {out_csv}\n→ {out_json}")




def competition_items(nid: str) -> tuple[list[str], float]:
    """공고 상세의 세부품명번호를 경쟁제품 지정 목록과 대조. (경쟁제품명 목록, 추정가격) 반환."""
    from . import competition

    _COMP = competition.load()
    dp = DATA / "detail" / f"{nid}.json"
    if not dp.exists():
        return [], 0.0
    d = json.loads(dp.read_text())
    names = []
    for it in d.get("dmItemItemList") or []:
        no = str(it.get("dtlsPrnmNo") or "")
        if no in _COMP:
            names.append(f"{_COMP[no]['name']}({no})")
    price = (d.get("dmItemMap") or {}).get("prspPrce") or 0
    if not price:  # 연계기관 상세(_raw)의 추정가격
        for r in d.get("_raw") or []:
            m = ((r or {}).get("data") or {}).get("dlUntyBidPbancM") or {}
            if m.get("bidPrspPrce"):
                price = m["bidPrspPrce"]
                break
    try:
        price = float(str(price or 0).replace(",", ""))
    except ValueError:
        price = 0.0
    return sorted(set(names)), price


_CODE10 = re.compile(r"(?<!\d)(\d{10})(?!\d)")
_CODE_CUE = re.compile(r"세부\s*품명|품명\s*번호|분류\s*번호|물품\s*분류|G2B|식별")


def competition_from_text(docs: list[tuple[str, str]]) -> list[str]:
    """공고상세에 품목이 없는 공고(연계기관 원문 등): 문서에 적힌 10자리 세부품명번호를 경쟁제품 목록과 대조.
    번호 앞 60자 안에 '세부품명·분류번호·G2B' 같은 말이 있을 때만 센다(전화·계좌번호 등 우연 일치 방지)."""
    from . import competition

    _COMP = competition.load()
    names = set()
    for _, t in docs:
        for m in _CODE10.finditer(t or ""):
            no = m.group(1)
            if no in _COMP and _CODE_CUE.search(t[max(0, m.start() - 60): m.start()]):
                names.add(f"{_COMP[no]['name']}({no})")
    return sorted(names)


def _summary_md(rows, by, pall, perr, pskip=0, pocr=0, att=None, und=0) -> str:
    L = [f"# 탐지 요약 ({datetime.now():%Y-%m-%d %H:%M})", "",
         f"공고 {len(rows)}건, 파일 {pall}개(파싱 실패 {perr}개, OCR로 읽음 {pocr}개), 대상 아님(도면 등) {pskip}개 별도", "",
         "등급: " + " / ".join(f"{g} {by[g]}" for g in by), ""]
    if att:
        L += ["첨부: " + " / ".join(f"{k} {v}" for k, v in att.items()) + f" — 판단 불가(탐지 제외) {und}건", ""]
    for g in [k for k in by if k != "-"]:
        sel = [r for r in rows if r["등급"] == g]
        if not sel and g not in G.DESC:
            continue
        L += [f"## {g} — {G.desc(g)}: {len(sel)}건", ""]
        for r in sel:
            L += [f"- **{r['공고번호']}** {r['공고명']} / {r['수요기관']}",
                  f"  - 브랜드: {r['브랜드'] or '-'} / 모델: {r['모델'] or '-'} / 경쟁제품: {r['경쟁제품'] or '-'}"]
            if r.get("신뢰도"):
                L.append(f"  - 신뢰도: {r['신뢰도']}" + (f" / 근거 신호: {r['근거신호'][:200]}" if r.get("근거신호") else ""))
            if r.get("반대신호"):
                L.append(f"  - 반대 신호: {r['반대신호'][:260]}")
            if r["근거1"]:
                L.append(f"  - 근거: {r['근거1'][:260]}")
            if r.get("M사유"):
                L.append(f"  - M 사유: {r['M사유']}")
        L.append("")
    sel = [r for r in rows if r.get("판단불가")]
    if sel:
        L += [f"## 판단 불가(첨부 없음·연계기관 — 탐지 제외): {len(sel)}건", ""]
        L += [f"- {r['공고번호']} {r['공고명']} / {r['수요기관']}: {r['판단불가']}" for r in sel]
        L.append("")
    return "\n".join(L)


def _row(nid: str, meta: dict, f: detect.Finding, stats: dict) -> dict:
    req = [h for h in f.hits if getattr(h, "role", "requirement") == "requirement"] or f.hits  # 요구 규격 근거 우선
    top = [h for h in req if h.models][:3] or req[:3]
    return {
        "등급": f.grade,
        "공고번호": nid,
        "공고명": meta.get("bidNtceNm", ""),
        "수요기관": meta.get("dminsttNm", ""),
        "공고일": meta.get("bidNtceDt", ""),
        "계약방법": meta.get("cntrctCnclsMthdNm", ""),
        "직접생산요구": "Y" if f.direct_prod else "",
        "제조업체제한": "Y" if f.mfg_only else "",
        "경쟁제품": ", ".join(getattr(f, "comp", [])),
        "추정가격": int(getattr(f, "price", 0)),
        "브랜드": ", ".join(f.brands) or ("(모델단독)" if any(getattr(h, "model_only", False) for h in f.hits) else ""),
        "모델": ", ".join(sorted({m for h in f.hits for m in h.models})[:8]),
        "근거1": " | ".join(f"[{h.source}] {h.snippet}" for h in top[:1]),
        "근거2": " | ".join(f"[{h.source}] {h.snippet}" for h in top[1:2]),
        "직접생산문구": (f.direct_prod_snippets or [""])[0],
        "파일수": stats["files"],
        "파싱실패": len(stats["errors"]),
        "대상아님": len(stats.get("skipped", [])),
        "일부만읽음": len(stats.get("partial", [])),
        "OCR": len(stats.get("ocr", [])),
        "M사유": getattr(f, "m_reason", "") if f.grade == "M" or getattr(f, "m_reason", "") else "",
        "신뢰도": f"{getattr(f, 'confidence', '')} {getattr(f, 'confidence_score', 0):.2f}".strip(),
        "근거신호": " / ".join(getattr(f, "reasons", []) or []),
        "반대신호": " / ".join(getattr(f, "counter_signals", []) or []),
        "URL": meta.get("bidNtceDtlUrl", ""),
    }


def load_detail(nid: str) -> dict:
    dp = DATA / "detail" / f"{nid}.json"
    try:
        return json.loads(dp.read_text()) if dp.exists() else {}
    except (OSError, json.JSONDecodeError):
        return {}


def classify_institution(meta: dict, detail: dict) -> dict:
    """기관 유형 판정(g2b.institution). 오류가 나도 M 판정을 막지 않게 '미상'으로."""
    try:
        return institution.classify(meta, detail)
    except Exception as e:  # noqa: BLE001 — 판정 모듈 오류는 M 판정을 막지 않는다
        return {"public": None, "regime": None, "kind": "오류", "reason": f"{type(e).__name__}: {e}"}


ATTACH_STATES = ("받음", "원래 없음", "받지 못함")


def attach_status(meta: dict, detail: dict) -> tuple[str, str, str]:
    """(attach_state, 사유, 공고 종류). 수집 묶음이 기록한 값을 쓰고, 예전 행은 browser.classify_attach 로 같은 기준 분류."""
    fetch = meta.get("fetch") or {}
    kind = fetch.get("kind") or ""
    if kind.endswith(".do"):  # 예전 행: 엔드포인트 이름
        from .browser import kind_name

        kind = kind_name(kind)
    if not kind and detail.get("dmItemMap"):
        kind = "표준"
    if fetch.get("attach_state"):
        return fetch["attach_state"], fetch.get("attach_note", ""), kind
    if not meta:
        return "", "", kind
    from .browser import classify_attach

    try:
        st, note = classify_attach(kind, int(fetch.get("files") or 0), fetch.get("downloads") or [],
                                   fetch.get("error") or "", detail)
    except Exception as e:  # noqa: BLE001
        return "", f"분류 오류 {e}", kind
    return st, note, kind


def attach_incomplete(meta: dict) -> str:
    """일부 첨부만 받은 공고(수집 쪽 fetch.attach_complete=False, 예전 행은 attach_note '일부만 받음…')."""
    f = meta.get("fetch") or {}
    if f.get("attach_complete") is False:
        return f.get("attach_note") or "첨부 일부만 받음"
    note = str(f.get("attach_note") or "")
    return note if note.startswith("일부만 받음") else ""


def evidence_hash(docs: list, title: str, agency: str) -> str:
    """판정 근거(문서 텍스트·공고명·기관) 해시 — LLM 판정을 이 값에 묶는다."""
    import hashlib

    h = hashlib.sha256()
    for name, text in docs:
        h.update(str(name).encode())
        h.update(b"\0")
        h.update(str(text).encode())
        h.update(b"\1")
    h.update(f"{title}\0{agency}".encode())
    return h.hexdigest()[:32]


def carry_llm(prev: dict, grade: str, n_hits: int, ehash: str) -> dict | None:
    """이전 LLM 판정은 근거 해시가 같을 때만 이어 쓴다(원문이 바뀌면 다시 판정)."""
    llm = (prev or {}).get("llm")
    if not llm or llm.get("evidence_hash") != ehash or (prev or {}).get("evidence_hash") != ehash:
        return None
    return llm


def undecidable(state: str, kind: str, note: str, has_text: bool = True) -> str:
    """탐지 대상에서 뺄 사유(없으면 빈 문자열).
    has_text=False: 원문 폴더에서 읽은 문서가 하나도 없음(첨부 0개에 공고상세도 없음). 수집 기록(meta)이 없는 예전 행은
    attach_state 가 비어 '받음'으로 취급되던 것 — recall 표본에서 8건이 판단 가능으로 잘못 셈(N-10).
    공고상세만 있고 첨부가 원래 없는 공고('원래 없음')는 공고상세의 품목·규격으로 판단할 수 있어 그대로 둔다."""
    if not has_text:
        return "원문 없음 — 첨부와 공고상세 텍스트가 모두 없음" + (f"({note})" if note else "")
    if kind.startswith("연계기관"):
        return f"연계기관 공고 — {note or '첨부가 원문 시스템에 있음'}"
    if state == "받지 못함":
        return f"첨부를 받지 못함 — {note}"
    return ""


def _analyze_one(folder: Path, meta: dict, tag: str) -> tuple[dict, dict, int]:
    """공고 하나를 파싱(캐시)·탐지한다. (보고서 행, findings 항목, 탐지 hit 수) — 이전 LLM 판정 유지는 호출한 쪽이 한다.
    다른 공고와 공유하는 상태가 없어 프로세스 풀에서 병렬로 돌린다(_scan)."""
    nid = folder.name
    docs, stats = _scan_folder(folder, TEXT / tag / nid)
    if meta.get("bidNtceNm"):
        docs.append(("공고명", meta["bidNtceNm"]))
    f = detect.analyze(docs, title=meta.get("bidNtceNm", ""), agency=meta.get("dminsttNm", "") or "")
    detail = load_detail(nid)
    a_state, a_note, a_kind = attach_status(meta, detail)
    undec = undecidable(a_state, a_kind, a_note, has_text=any((t or "").strip() for n, t in docs if n != "공고명"))
    raw_grade = f.grade
    if undec:
        f.grade = "-"  # 근거 문서가 빠졌으니 등급을 매기지 않는다('판단 불가'로 따로 셈)
        f.confidence, f.confidence_score = "low", 0.0
        f.counter_signals = list(getattr(f, "counter_signals", []) or []) + [f"판단 불가: {undec}"]
    comp, price = competition_items(nid)
    if not comp and str((meta.get("fetch") or {}).get("kind") or "").startswith("기관원문"):
        comp = competition_from_text(docs)
    # M: 경쟁제품인데 중소기업자간 경쟁·직접생산 요구가 없음(규칙은 detect.m_candidate)
    body = " ".join(t for _, t in docs)
    title = meta.get("bidNtceNm", "") or ""
    inst = classify_institution(meta, detail)
    is_m, m_reason = (False, "") if undec else detect.m_candidate(f, comp, price, body, title, inst, detail=detail, docs=docs)
    if is_m:
        f.grade = "M"
    f.m_reason = m_reason
    f.comp, f.price = comp, price
    row = _row(nid, meta, f, stats)
    row["첨부상태"], row["판단불가"] = a_state, undec
    row["첨부불완전"] = attach_incomplete(meta)
    fd = {
        "meta": {k: meta.get(k) for k in META_FIELDS},
        "grade": f.grade,
        "direct_prod": f.direct_prod_snippets,
        "mfg_only": f.mfg_only,
        "competition_items": comp,
        "price": price,
        "hits": [asdict(h) for h in f.hits],
        "parse_errors": stats["errors"],
        # 탐지 신뢰도(detect): 자동 발송은 confidence == "high" 일 때만
        "confidence": getattr(f, "confidence", "low"),
        "confidence_score": getattr(f, "confidence_score", 0.0),
        "reasons": list(getattr(f, "reasons", []) or []),
        "counter_signals": list(getattr(f, "counter_signals", []) or []),
        "doc_types": dict(getattr(f, "doc_types", {}) or {}),
    }
    if stats.get("skipped"):
        fd["parse_skipped"] = stats["skipped"]
    if stats.get("partial"):
        fd["parse_partial"] = stats["partial"]
    if inst:
        fd["institution"] = inst
    if m_reason:
        fd["m_reason"] = m_reason
        if not is_m:
            fd["m_excluded"] = m_reason
    if a_state:
        fd["attach_state"] = a_state
        fd["attach_note"] = a_note
    fd["fetch_kind"] = a_kind
    if undec:
        fd["undecidable"] = undec
        if raw_grade != "-":
            fd["grade_raw"] = raw_grade
    ehash = evidence_hash(docs, title, meta.get("dminsttNm", "") or "")
    fd["evidence_hash"] = ehash
    inc = attach_incomplete(meta)
    if inc:
        fd["attach_incomplete"] = inc
    return row, fd, len(f.hits)


def _analyze_task(args: tuple) -> tuple:
    """프로세스 풀 작업. 실패는 (nid, None, 오류) 로 돌려주고 호출한 쪽이 순차로 다시 시도한다."""
    folder, meta, tag, data_dirs = args
    if data_dirs:
        _set_data_dirs(data_dirs)
    try:
        return (Path(folder).name, _analyze_one(Path(folder), meta, tag), "")
    except Exception as e:  # noqa: BLE001
        return (Path(folder).name, None, f"{type(e).__name__}: {str(e)[:160]}")


def _data_dirs() -> dict:
    return {"DATA": str(DATA), "RAW": str(RAW), "TEXT": str(TEXT), "PARSE_CACHE": str(PARSE_CACHE)}


def _set_data_dirs(d: dict) -> None:
    g = globals()
    for k, v in d.items():
        g[k] = Path(v)


def _analyze_all(folders: list[Path], notices: dict, tag: str, workers: int | None = None, log=print) -> dict:
    """공고별 탐지를 여러 프로세스로 나눠 돌린다. {nid: (행, findings 항목, hit 수)}.
    공고 수가 적거나 프로세스가 1개면 빈 dict(호출한 쪽이 순차로 처리). 실패한 공고도 빠지며 순차로 다시 시도된다.
    탐지는 매 실행 저장된 공고 전체를 다시 보므로(공고 1건 약 0.13초) 쌓일수록 순차로는 수 시간이 걸린다."""
    import os
    from concurrent.futures import ProcessPoolExecutor

    workers = workers or _parse_workers()
    workers = min(workers, max(1, (os.cpu_count() or 2) - 1))
    if workers <= 1 or len(folders) < 50:
        return {}
    t0 = time.time()
    dirs = _data_dirs()
    out, errors = {}, []
    try:
        with ProcessPoolExecutor(max_workers=workers) as ex:
            tasks = ((str(f), notices.get(f.name, {}), tag, dirs) for f in folders)
            for nid, res, err in ex.map(_analyze_task, tasks, chunksize=16):
                if res is None:
                    errors.append(f"{nid}: {err}")
                else:
                    out[nid] = res
    except Exception as e:  # noqa: BLE001 — 풀 자체가 깨지면 받은 것까지만 쓰고 나머지는 순차로
        errors.append(f"프로세스 풀: {type(e).__name__}: {str(e)[:160]}")
    log(f"  탐지 병렬 {len(out)}/{len(folders)}건, 프로세스 {workers}개, {time.time() - t0:.0f}초"
        + (f", 순차로 다시 할 것 {len(folders) - len(out)}건({errors[0]})" if errors else ""))
    return out


def _scan(folders: list[Path], notices: dict, tag: str):
    rows, findings = [], {}
    old_path = DATA / f"findings_{tag}.json"
    try:
        old = json.loads(old_path.read_text()) if old_path.exists() else {}
    except (OSError, json.JSONDecodeError):
        old = {}
    if tag != "local":
        prewarm_parse_cache(folders, tag)
    results = _analyze_all(folders, notices, tag)
    for folder in folders:
        nid = folder.name
        row, fd, n_hits = results.get(nid) or _analyze_one(folder, notices.get(nid, {}), tag)
        rows.append(row)
        kept = carry_llm(old.get(nid) or {}, fd["grade"], n_hits, fd["evidence_hash"])
        if kept:
            fd["llm"] = kept  # 근거가 그대로일 때만 이전 LLM 판정을 유지(재호출 비용 절약)
        findings[nid] = fd
    if not rows:
        print("검사할 폴더가 없습니다.")
        return
    _write_report(rows, findings, DATA / f"report_{tag}.csv", DATA / f"findings_{tag}.json")


def cmd_scan(a):
    folders = sorted(p for p in RAW.iterdir() if p.is_dir()) if RAW.exists() else []
    if getattr(a, "warm_cache", False):
        r = prewarm_parse_cache(folders, "g2b", workers=getattr(a, "workers", 0) or None, force=True)
        print(f"오래된 캐시 {r['stale']}건, 오류 {len(r['errors'])}건" + "".join(f"\n  {e}" for e in r["errors"][:20]))
        return
    _scan(folders, _load_notices(), "g2b")
    if getattr(a, "llm", False):
        print(apply_llm())


def _docs_from_cache(nid: str, tag: str = "g2b", title: str = "") -> list[tuple[str, str]]:
    """LLM 에 줄 문서: 탐지와 똑같은 문서 목록(_scan_folder — 파싱 캐시를 쓰고, 없으면 파싱) + 공고명.
    ZIP 안 문서 이름이 그대로 남아 인용 검증·발췌가 탐지 근거와 맞는다(감사 22)."""
    folder = RAW / nid
    docs = list(_scan_folder(folder, TEXT / tag / nid)[0]) if folder.is_dir() else []
    if title:
        docs.append(("공고명", title))
    return docs


def _llm_order(nid: str, v: dict) -> tuple:
    """추천이 될 가능성이 높은 순: 마감 전 > 마감 지남·미상, A·T·S > M > P·B, 공식 공공 확인 > 그 밖,
    같은 조건이면 마감이 가까운 순(하루 상한에 걸려도 곧 마감되는 공고가 밀리지 않게)."""
    from datetime import datetime

    from .cases import local_deadline, parse_dt

    g = v.get("grade")
    gk = 0 if g in ("A", "T", "S") else 1 if g == "M" else 2
    inst = v.get("institution") or {}
    ik = 0 if inst.get("public") is True and inst.get("basis") in ("list", "nara") else 1 if inst.get("public") is True else 2
    dl = parse_dt(local_deadline(nid))
    dk = 0 if dl and dl > datetime.now() else 1
    return (dk, gk, ik, dl.timestamp() if dl and not dk else float("inf"), nid)


def _screen_order(nid: str, v: dict) -> tuple:
    """선별 순서: 마감 전 > 공식 공공 확인 > 마감 임박순(밀린 첫 실행에서도 곧 마감되는 공고부터 본다)."""
    from .cases import local_deadline, parse_dt

    dl = parse_dt(local_deadline(nid))
    o = _llm_order(nid, v)
    dk, ik = o[0], o[2]
    return (dk, ik, dl.timestamp() if dl else float("inf"), nid)


def apply_llm(findings_path: Path | None = None, grades=G.LLM, only: set[str] | None = None, limit: int = 40,
              cached_only: bool = False, deadline: float | None = None) -> dict:
    """후보에 LLM 2차 판정을 붙인다(등급은 바꾸지 않음). 판정은 근거 해시(evidence_hash)에 묶는다.

    - 실행당 limit 건(새 호출·캐시 모두 셈), 추천 가능성이 높은 순(_llm_order).
    - 하루 새 호출도 limit 건(data/llm_cache/judge_usage.json, 같은 날 여러 번 실행해도). 넘으면 캐시 판정만 쓴다.
    - 근거 해시가 같은 기존 판정은 그대로 두고, 다르면 다시 판정(llm_judge 캐시가 있으면 호출 없이 재검증).
    - cached_only: 캐시에 있는 것만(새 호출 없음) — 시험·개발용.
    - 건당 실패는 건너뛰고 센다.
    - deadline(time.time() 기준): LLM 단계 시간 예산(선별과 공유)을 넘으면 남은 것은 다음 실행으로(skipped_budget).
    반환: {"status", "reason", "judged", "cached", "called", "failed", "skipped_cap", "skipped_uncached", "skipped_budget"}"""
    from . import llm_judge, scope

    try:
        if not llm_judge.available():
            return {"status": "미적용", "reason": "LLM 사용 불가(백엔드 없음)", "judged": 0, "failed": 0}
    except Exception as e:  # noqa: BLE001
        return {"status": "미적용", "reason": f"available() 오류 {e}", "judged": 0, "failed": 0}
    fp = findings_path or (DATA / "findings_g2b.json")
    findings = json.loads(fp.read_text())
    todo = [(nid, v) for nid, v in findings.items()
            if v.get("grade") in grades and (only is None or nid in only) and not v.get("undecidable")
            and scope.included(v)
            and not ((v.get("llm") or {}).get("evidence_hash") and v["llm"]["evidence_hash"] == v.get("evidence_hash"))]
    todo.sort(key=lambda x: _llm_order(*x))
    st = {"judged": 0, "cached": 0, "called": 0, "failed": 0, "skipped_cap": 0, "skipped_uncached": 0, "skipped_budget": 0}
    blocked = []
    saved = _block_llm_calls(blocked) if cached_only else {}
    usage = _judge_usage()
    config_fail = 0
    day_blocked = False
    try:
        for nid, v in todo:
            if st["judged"] + st["failed"] >= limit:
                st["skipped_cap"] += 1
                continue
            if not cached_only and not day_blocked and usage["calls"] >= limit:
                saved = {**_block_llm_calls(blocked), **saved}  # 하루 새 호출 상한 — 이제부터 캐시만
                day_blocked = True
                st["day_used"] = usage["calls"]
            if deadline is not None and time.time() > deadline:
                st["skipped_budget"] += 1
                continue
            docs = _docs_from_cache(nid, title=(v.get("meta") or {}).get("bidNtceNm") or "")
            n_blocked = len(blocked)
            try:
                r = llm_judge.judge(nid, v, docs)
            except Exception as e:  # noqa: BLE001
                st["failed"] += 1
                print(f"  LLM 판정 실패 {nid}: {type(e).__name__}: {e}")
                continue
            if not r:
                if day_blocked and len(blocked) > n_blocked:
                    st["skipped_cap"] += 1  # 하루 새 호출 상한(실패 아님)
                elif cached_only and len(blocked) > n_blocked:
                    st["skipped_uncached"] += 1  # 캐시에 없는 판정이 있어 건너뜀(실패 아님)
                else:
                    st["failed"] += 1
                    err = getattr(llm_judge, "LAST_ERROR", "") or ""
                    if llm_judge.CONFIG_ERROR.search(err):
                        # 실행 전에 거부된 설정 오류(구버전 CLI·로그인 등)는 상한에 넣지 않고, 3번 이어지면 그날 판정을 멈춘다
                        config_fail += 1
                        if config_fail >= 3:
                            st["aborted"] = f"설정 오류로 판정 중단: {err[:160]} — doctor 확인"
                            print(f"  {st['aborted']}")
                            break
                    elif not day_blocked and not cached_only:
                        config_fail = 0
                        _judge_usage(add=1, usage=usage)  # 실패해도 호출은 썼다
                continue
            config_fail = 0
            r["evidence_hash"] = v.get("evidence_hash")
            v["llm"] = r
            st["judged"] += 1
            st["cached" if r.get("cached") else "called"] += 1
            if not r.get("cached"):
                _judge_usage(add=1, usage=usage)
    finally:
        for fn, f0 in saved.items():
            setattr(llm_judge, fn, f0)
    fp.write_text(json.dumps(findings, ensure_ascii=False, indent=1))
    return {"status": "적용", "reason": "", **st}


def _judge_usage(add: int = 0, usage: dict | None = None) -> dict:
    """LLM 2차 판정의 오늘 새 호출 건수(공고 기준). add 만큼 더해 저장한다. 날짜가 바뀌면 0 부터."""
    from . import llm_judge

    p = llm_judge.CACHE / "judge_usage.json"
    day = time.strftime("%Y-%m-%d")
    if usage is None or usage.get("day") != day:
        try:
            usage = json.loads(p.read_text()) if p.exists() else {}
        except ValueError:
            usage = {}
        if usage.get("day") != day:
            usage = {"day": day, "calls": 0}
    if add:
        usage["calls"] += add
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(usage))
    return usage


def _block_llm_calls(blocked: list) -> dict:
    """캐시 전용 모드: 실제 호출 함수를 막는다(복원용 원래 함수 dict 반환)."""
    from . import llm_judge

    def _block(*a, **k):
        blocked.append(1)
        return None, {"error": "캐시 전용 모드 — 호출하지 않음"}

    saved = {}
    for fn in ("_call_cli", "_call_api"):
        if hasattr(llm_judge, fn):
            saved[fn] = getattr(llm_judge, fn)
            setattr(llm_judge, fn, _block)
    # 캐시 미스에서 실제 호출용 잠금·간격·클라이언트 생성도 건너뛴다.
    saved["_with_lock"] = llm_judge._with_lock
    saved["CACHE_ONLY"] = llm_judge.CACHE_ONLY
    llm_judge._with_lock = lambda fn: _block()
    llm_judge.CACHE_ONLY = True
    return saved


def apply_screen(findings_path: Path | None = None, limit: int = 300, cached_only: bool = False,
                 deadline: float | None = None) -> dict:
    """LLM 선별(재현율 보강): 규칙 등급 '-'·C 공고 → 사전 필터(호출 없음) → 작은 모델 선별 → 통과하면 S 후보(screened)로 올린다.

    - 2회 판정은 여기서 하지 않는다 — 다음 LLM 판정 단계(apply_llm)가 S 로서 같은 상한·순서로 판정한다.
    - 탐지(cmd_scan)가 findings 를 새로 쓰므로 실행마다 다시 적용한다(선별 결과는 llm_cache 에 있어 다시 부르지 않음).
    - limit: 하루 선별 호출 상한(새 호출만 셈, 날짜별 data/llm_cache/screen_usage.json). deadline: time.time() 기준 마감.
    - 사전규격·판단 불가·마감 지난 공고는 건너뛴다. 건당 실패는 건너뛰고 센다.
    반환: {"status", "reason", "eligible", "prefilter", "screened", "cached", "called", "passed", "failed",
           "skipped_cap", "skipped_budget", "skipped_uncached", "passed_ids"}"""
    import time as _time
    from datetime import datetime

    from . import llm_judge, prespec, screen, scope
    from .cases import local_deadline, parse_dt

    try:
        if not llm_judge.available():
            return {"status": "미적용", "reason": "LLM 사용 불가(백엔드 없음)", "screened": 0, "passed": 0, "failed": 0}
    except Exception as e:  # noqa: BLE001
        return {"status": "미적용", "reason": f"available() 오류 {e}", "screened": 0, "passed": 0, "failed": 0}
    fp = findings_path or (DATA / "findings_g2b.json")
    findings = json.loads(fp.read_text())
    now = datetime.now()
    todo = []
    for nid, v in findings.items():
        if not scope.included(v):
            continue
        if v.get("grade") not in ("-", "C") or v.get("undecidable") or v.get("screened"):
            continue
        if prespec.is_prespec(v.get("meta")) or v.get("stage") == prespec.STAGE:
            continue
        dl = parse_dt(local_deadline(nid))
        if dl and dl < now:
            continue
        todo.append((nid, v))
    todo.sort(key=lambda x: _screen_order(*x))
    st = {"eligible": len(todo), "prefilter": 0, "screened": 0, "cached": 0, "called": 0, "passed": 0, "failed": 0,
          "skipped_cap": 0, "skipped_budget": 0, "skipped_uncached": 0, "passed_ids": []}
    blocked: list = []
    saved = _block_llm_calls(blocked) if cached_only else {}
    try:
        for nid, v in todo:
            docs = _docs_from_cache(nid, title=(v.get("meta") or {}).get("bidNtceNm") or "")
            ok, _why = screen.prefilter(v, docs)
            if not ok:
                continue
            st["prefilter"] += 1
            if deadline is not None and _time.time() > deadline:
                st["skipped_budget"] += 1
                continue
            cnt: dict = {}
            n_blocked = len(blocked)
            try:
                r = screen.run(nid, v, docs, judge=False, cap=limit, stats=cnt)
            except Exception as e:  # noqa: BLE001
                st["failed"] += 1
                print(f"  LLM 선별 실패 {nid}: {type(e).__name__}: {e}")
                continue
            sc = r.get("screen")
            if sc is None:
                if cnt.get("capped"):
                    st["skipped_cap"] += 1
                elif cached_only and len(blocked) > n_blocked:
                    st["skipped_uncached"] += 1
                else:
                    st["failed"] += 1
                continue
            st["screened"] += 1
            st["cached" if sc.get("cached") else "called"] += 1
            if r.get("promote"):
                findings[nid] = screen.promote(v, r)
                findings[nid]["screen"] = {k: sc.get(k) for k in ("item", "brand", "model", "file", "quote", "quote_verified")}
                st["passed"] += 1
                st["passed_ids"].append(nid)
    finally:
        for fn, f0 in saved.items():
            setattr(llm_judge, fn, f0)
    fp.write_text(json.dumps(findings, ensure_ascii=False, indent=1))
    return {"status": "적용", "reason": "", **st}


def apply_v2(findings_path: Path | None = None, limit: int = 400, cached_only: bool = False,
             deadline: float | None = None) -> dict:
    """v2 추출(G2B_MODEL=v2): 대상 공고(extractor.eligible) → 1차 넓은 추출 → 2차 확인 추출 2회 → 결정 규칙 → findings[nid]['v2'].

    - 규칙 A·T·S 는 1차를 건너뛴다. M·판단 불가·사전규격·마감 지난 공고는 건너뛴다.
    - 탐지(cmd_scan)가 findings 를 새로 쓰므로 실행마다 다시 적용한다(추출은 llm_cache 에 있어 다시 부르지 않음).
    - limit: 하루 새 추출 호출 상한(data/llm_cache/extract_usage.json). deadline: time.time() 기준 마감.
    반환: {"status", "reason", "eligible", "done", "new_calls", "confirmed", "violation", "border", "failed",
           "skipped_cap", "skipped_budget", "skipped_uncached", "violation_ids"}"""
    import time as _time
    from datetime import datetime

    from . import extractor, llm_judge, prespec, v2, scope
    from .cases import local_deadline, parse_dt

    try:
        if not llm_judge.available():
            return {"status": "미적용", "reason": "LLM 사용 불가(백엔드 없음)", "done": 0, "failed": 0}
    except Exception as e:  # noqa: BLE001
        return {"status": "미적용", "reason": f"available() 오류 {e}", "done": 0, "failed": 0}
    fp = findings_path or (DATA / "findings_g2b.json")
    findings = json.loads(fp.read_text())
    now = datetime.now()
    todo = []
    for nid, v in findings.items():
        if not scope.included(v):
            continue
        if v.get("grade") == "M" or v.get("undecidable"):
            continue
        if prespec.is_prespec(v.get("meta")) or v.get("stage") == prespec.STAGE:
            continue
        dl = parse_dt(local_deadline(nid))
        if dl and dl < now:
            continue
        todo.append((nid, v))
    todo.sort(key=lambda x: _screen_order(*x))
    st = {"eligible": 0, "done": 0, "new_calls": 0, "confirmed": 0, "violation": 0, "border": 0, "failed": 0,
          "skipped_cap": 0, "skipped_budget": 0, "skipped_uncached": 0, "violation_ids": []}
    blocked: list = []
    saved = _block_llm_calls(blocked) if cached_only else {}
    try:
        for nid, v in todo:
            docs = _docs_from_cache(nid, title=(v.get("meta") or {}).get("bidNtceNm") or "")
            ok, _why = extractor.eligible(v, docs)
            if not ok:
                continue
            st["eligible"] += 1
            if deadline is not None and _time.time() > deadline:
                st["skipped_budget"] += 1
                continue
            n_blocked = len(blocked)
            try:
                r = v2.run(nid, v, docs, cap=limit)
            except Exception as e:  # noqa: BLE001
                st["failed"] += 1
                print(f"  v2 추출 실패 {nid}: {type(e).__name__}: {e}")
                continue
            if r.get("stage") == "실패":
                if r.get("capped"):
                    st["skipped_cap"] += 1
                elif cached_only and len(blocked) > n_blocked:
                    st["skipped_uncached"] += 1
                else:
                    st["failed"] += 1
                continue
            r["evidence_hash"] = v.get("evidence_hash")
            st["done"] += 1
            st["new_calls"] += r.get("new_calls", 0)
            fin = r.get("final") or {}
            if r.get("stage") == "2차":
                st["confirmed"] += 1
            if fin.get("level") == "위반" and fin.get("agree"):
                st["violation"] += 1
                st["violation_ids"].append(nid)
            elif fin.get("level") in ("위반", "경계"):
                st["border"] += 1
            findings[nid] = v2.apply_to_finding(v, r)
    finally:
        for fn, f0 in saved.items():
            setattr(llm_judge, fn, f0)
    fp.write_text(json.dumps(findings, ensure_ascii=False, indent=1))
    return {"status": "적용", "reason": "", **st}


def cmd_scan_dir(a):
    base = Path(a.path).resolve()
    subs = sorted(p for p in base.iterdir() if p.is_dir())
    _scan(subs or [base], {}, "local")


# ---------------------------------------------------------------- 첨부 다시 받기(예전 scripts/backfill_attachments.py)


def refetch_targets(notices: dict[str, dict], nids: list[str] | None = None, missing_state: bool = False) -> list[dict]:
    """다시 받을 공고(notices.jsonl 의 마지막 줄 기준). missing_state: 예전 방식으로 받아 attach_state 가 없는 행.
    연계기관 공고는 첨부가 나라장터에 없으므로 뺀다."""
    if nids:
        return [notices[n] for n in nids if n in notices]
    if not missing_state:
        return []
    out = []
    for j in notices.values():
        f = j.get("fetch") or {}
        if "attach_state" in f:
            continue
        if "LinkInst" in str(f.get("kind")) or str(f.get("kind") or "").startswith("연계기관"):
            continue
        out.append(j)
    return out


def cmd_refetch(a):
    import time

    todo = refetch_targets(_load_notices(), a.nid, a.missing_state)[: a.limit]
    print(f"대상 {len(todo)}건")
    if a.list or not todo:
        for j in todo:
            print(f"  {notice_id(j)} {(j.get('bidNtceNm') or '')[:40]} kind={(j.get('fetch') or {}).get('kind')}")
        return
    from .browser import G2B

    g, ok, fail = G2B(), 0, 0
    try:
        for i, meta in enumerate(todo, 1):
            nid = notice_id(meta)
            try:
                r = g.fetch_notice(meta["bidNtceNo"], meta["bidNtceOrd"])
                avail = sorted(str(x) for x in (r.get("available_orders") or []))
                if r.get("error") and avail and avail[-1] > str(meta["bidNtceOrd"]):
                    # 요청한 차수가 목록에 없고 차수가 올라갔다 — 최신 차수를 새 행으로 받는다
                    print(f"  {nid}: 차수 {meta['bidNtceOrd']} 없음 → 최신 {avail[-1]} 받음", flush=True)
                    meta = {**meta, "bidNtceOrd": avail[-1]}
                    nid = notice_id(meta)
                    time.sleep(1.2)
                    r = g.fetch_notice(meta["bidNtceNo"], meta["bidNtceOrd"])
            except Exception as ex:  # noqa: BLE001 — 한 건 실패가 나머지를 막지 않게
                r = {"error": f"{type(ex).__name__}: {str(ex)[:120]}"}
            if r.get("error"):
                fail += 1
                print(f"  {i}/{len(todo)} {nid} 실패: {r['error'][:100]}", flush=True)
                continue
            ok += 1
            new = dict(meta)
            new["fetch"] = {k: v for k, v in r.items() if k not in ("org", "contact")}
            for k in ("org", "contact"):
                if r.get(k):
                    new[k] = r[k]
            with NOTICES.open("a") as fh:  # 같은 공고의 새 줄로 덧붙인다(마지막 줄이 유효)
                fh.write(json.dumps(new, ensure_ascii=False) + "\n")
            print(f"  {i}/{len(todo)} {nid} {r.get('attach_state')} 파일 {r.get('files')}개", flush=True)
            time.sleep(1.2)
    finally:
        g.close()
    print(f"성공 {ok}, 실패 {fail} — 다음: python -m g2b scan")


def add_parsers(sub):
    s = sub.add_parser("scan", help="수집된 공고 전체를 파싱·탐지")
    s.add_argument("--llm", action="store_true", help="A/T/M/B 후보에 LLM 2차 판정(키·모듈 없으면 건너뜀)")
    s.add_argument("--warm-cache", action="store_true",
                   help="탐지 결과는 그대로 두고 오래된 파싱 캐시만 병렬로 갱신(PARSER_VERSION 을 올린 뒤 정기 실행 전에)")
    s.add_argument("--workers", type=int, default=0, help="--warm-cache 프로세스 수(기본 [run] parse_workers)")
    s.set_defaults(fn=cmd_scan)
    d = sub.add_parser("scan-dir", help="직접 받은 파일 폴더를 파싱·탐지")
    d.add_argument("path")
    d.set_defaults(fn=cmd_scan_dir)
    r = sub.add_parser("refetch", help="첨부를 새 방식으로 다시 받기(나라장터 접속)")
    g = r.add_mutually_exclusive_group(required=True)
    g.add_argument("--missing-state", action="store_true", help="attach_state 가 없는 예전 수집분")
    g.add_argument("--nid", nargs="+")
    r.add_argument("--list", action="store_true", help="대상만 보여 주고 접속하지 않음")
    r.add_argument("--limit", type=int, default=1000)
    r.set_defaults(fn=cmd_refetch)
