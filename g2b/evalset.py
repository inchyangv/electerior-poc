"""평가셋: tests/eval/labels.json 의 확정 판정과 탐지 결과를 비교해 정밀도·재현율을 낸다.

  python -m g2b eval                         # data/raw 원문을 다시 파싱·탐지해 라벨과 비교
  python -m g2b eval --findings data/findings_g2b.json   # 이미 만든 findings 파일을 채점(옛 규칙 기준선)
  python -m g2b eval --all                   # 라벨 밖 공고까지 전부 돌려 등급 분포도 남김(느림)

결과는 data/eval/eval-<시각>.json 에 남긴다(data/report_g2b.*, data/findings_g2b.json 은 건드리지 않음).
지표
  - 공문 대상(A·T): 라벨 expect 가 A/T 이면 양성. 예측이 A/T 이면 양성 예측.
  - M, P: 같은 방식의 등급별 정밀도·재현율.
  - 등급 일치: 예측이 accept 목록 안에 있는 비율.
  - 기관 판정: institution 라벨이 있는 건에서 classify()["public"] 일치율.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime
from pathlib import Path

from . import detect, extract, institution

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
LABELS = ROOT / "tests" / "eval" / "labels.json"
OUT = DATA / "eval"


def load_labels(path: Path = LABELS) -> dict:
    doc = json.loads(Path(path).read_text())
    for lab in doc["labels"]:
        lab.setdefault("accept", [lab["expect"]])
    return doc


def _notices() -> dict[str, dict]:
    out = {}
    p = DATA / "notices.jsonl"
    if p.exists():
        for line in p.read_text().splitlines():
            if line.strip():
                it = json.loads(line)
                out[f"{it.get('bidNtceNo', 'unknown')}-{it.get('bidNtceOrd', '000')}"] = it
    return out


def _detail(nid: str) -> dict | None:
    p = DATA / "detail" / f"{nid}.json"
    return json.loads(p.read_text()) if p.exists() else None


_COMP: dict | None = None


def competition_items(detail: dict | None) -> tuple[list[str], float]:
    """세부품명번호를 경쟁제품 지정 목록과 대조(cli.competition_items 와 같은 규칙)."""
    global _COMP
    if _COMP is None:
        p = DATA / "competition_products_2026.json"
        _COMP = json.loads(p.read_text()) if p.exists() else {}
    if not detail:
        return [], 0.0
    names = []
    for it in detail.get("dmItemItemList") or []:
        no = str(it.get("dtlsPrnmNo") or "")
        if no in _COMP:
            names.append(f"{_COMP[no]['name']}({no})")
    price = (detail.get("dmItemMap") or {}).get("prspPrce") or 0
    return sorted(set(names)), float(price or 0)


def read_docs(folder: Path) -> tuple[list[tuple[str, str]], dict]:
    """cli._scan_folder 와 같은 방식으로 폴더의 첨부를 파싱(텍스트 파일은 쓰지 않음)."""
    docs, stats = [], {"files": 0, "ok": 0, "skipped": 0, "ocr": 0, "errors": []}
    for p in sorted(folder.iterdir()):
        if not p.is_file() or p.name.endswith(("_ERROR.txt", ".part")) or p.name.startswith("."):
            continue
        for node in extract.extract_file(p).flat():
            if node.kind == "zip" and not node.error:
                continue
            stats["files"] += 1
            if node.skipped:
                stats["skipped"] += 1
            elif node.error:
                stats["errors"].append(f"{node.name}: {node.error}")
            elif node.text.strip():
                stats["ok"] += 1
                stats["ocr"] += node.note.startswith("OCR")
                docs.append((node.name, node.text))
    return docs, stats


def grade_notice(nid: str, notices: dict | None = None) -> dict:
    """공고 하나를 원문에서 다시 판정. 등급·기관 판정·근거 요약."""
    notices = notices if notices is not None else _notices()
    meta = notices.get(nid, {})
    folder = DATA / "raw" / nid
    if not folder.is_dir():
        return {"id": nid, "grade": None, "error": "원문 폴더 없음"}
    docs, stats = read_docs(folder)
    title = meta.get("bidNtceNm", "")
    if title:
        docs.append(("공고명", title))
    f = detect.analyze(docs, title=title)
    detail = _detail(nid)
    inst = institution.classify(meta, detail)
    comp, price = competition_items(detail)
    body = " ".join(t for _, t in docs)
    is_m, why = detect.m_candidate(f, comp, price, body, title, inst)
    if is_m:
        f.grade = "M"
    f.m_reason = why
    return {
        "id": nid, "grade": f.grade, "m_reason": why, "institution": inst,
        "brands": f.brands, "models": sorted({m for h in f.hits for m in h.models})[:8],
        "evidence": [f"[{h.source}] {h.snippet[:200]}" for h in (f.hits[:2])],
        "files": stats["files"], "skipped": stats["skipped"], "ocr": stats["ocr"], "parse_errors": len(stats["errors"]),
    }


def _prf(tp: int, fp: int, fn: int) -> dict:
    p = tp / (tp + fp) if tp + fp else None
    r = tp / (tp + fn) if tp + fn else None
    return {"tp": tp, "fp": fp, "fn": fn, "precision": p, "recall": r}


def score(labels: list[dict], pred: dict[str, str | None], positive=("A", "T"),
          inst_pred: dict[str, dict] | None = None) -> dict:
    """labels 와 예측 등급(pred: id → 등급)을 비교."""
    res: dict = {"n": len(labels)}
    pos = set(positive)

    def binary(is_pos_label, is_pos_pred):
        tp = fp = fn = 0
        for lab in labels:
            g = pred.get(lab["id"])
            yl, yp = is_pos_label(lab), is_pos_pred(g)
            tp += yl and yp
            fp += (not yl) and yp
            fn += yl and not yp
        return _prf(tp, fp, fn)

    res["공문대상(A·T)"] = binary(lambda l: l["expect"] in pos, lambda g: g in pos)
    for gr in ("M", "P"):
        res[gr] = binary(lambda l, gr=gr: l["expect"] == gr, lambda g, gr=gr: g == gr)
    ok = [lab["id"] for lab in labels if pred.get(lab["id"]) in lab["accept"]]
    res["등급일치"] = {"맞음": len(ok), "전체": len(labels), "비율": len(ok) / len(labels) if labels else None}
    res["불일치"] = [
        {"id": lab["id"], "기대": lab["expect"], "허용": lab["accept"], "예측": pred.get(lab["id"]), "분류": lab["category"]}
        for lab in labels if pred.get(lab["id"]) not in lab["accept"]
    ]
    if inst_pred is not None:
        il = [lab for lab in labels if "institution" in lab]
        hit = [lab["id"] for lab in il if inst_pred.get(lab["id"], {}).get("public") == lab["institution"]["public"]]
        res["기관판정"] = {"맞음": len(hit), "전체": len(il),
                       "불일치": [lab["id"] for lab in il if lab["id"] not in hit]}
    return res


def _fmt(x):
    return "-" if x is None else f"{x:.2f}"


def print_score(s: dict, title: str):
    print(f"== {title} (라벨 {s['n']}건)")
    for k in ("공문대상(A·T)", "M", "P"):
        v = s[k]
        print(f"  {k:<10} 정밀도 {_fmt(v['precision'])}  재현율 {_fmt(v['recall'])}  (TP {v['tp']} FP {v['fp']} FN {v['fn']})")
    g = s["등급일치"]
    print(f"  등급 일치  {g['맞음']}/{g['전체']} = {_fmt(g['비율'])}")
    if "기관판정" in s:
        k = s["기관판정"]
        print(f"  기관 판정  {k['맞음']}/{k['전체']}" + (f"  불일치 {k['불일치']}" if k["불일치"] else ""))
    for m in s["불일치"]:
        print(f"  ✗ {m['id']} 기대 {m['기대']}(허용 {','.join(m['허용'])}) 예측 {m['예측']} — {m['분류']}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="g2b eval", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--labels", default=str(LABELS))
    ap.add_argument("--findings", help="원문을 다시 돌리지 않고 이 findings JSON 의 grade 를 채점")
    ap.add_argument("--all", action="store_true", help="라벨 밖 공고까지 전부 판정해 등급 분포를 남김")
    ap.add_argument("--out", default=str(OUT))
    a = ap.parse_args(argv if argv is not None else sys.argv[1:])

    doc = load_labels(Path(a.labels))
    labels = doc["labels"]
    positive = tuple(doc.get("positive_grades", ["A", "T"]))
    out = {"at": datetime.now().isoformat(timespec="seconds"), "labels": a.labels}
    if a.findings:
        fj = json.loads(Path(a.findings).read_text())
        pred = {k: v.get("grade") for k, v in fj.items()}
        s = score(labels, pred, positive)
        print_score(s, f"findings: {a.findings}")
        out.update(source=a.findings, score=s)
    else:
        notices = _notices()
        ids = [lab["id"] for lab in labels]
        if a.all:
            ids += sorted(p.name for p in (DATA / "raw").iterdir() if p.is_dir() and p.name not in ids)
        rows = {}
        for i, nid in enumerate(ids, 1):
            rows[nid] = grade_notice(nid, notices)
            print(f"\r  {i}/{len(ids)} {nid} {rows[nid]['grade']}   ", end="", file=sys.stderr)
        print(file=sys.stderr)
        pred = {k: v["grade"] for k, v in rows.items()}
        s = score(labels, pred, positive, inst_pred={k: v["institution"] for k, v in rows.items()})
        print_score(s, "현재 규칙(원문 재판정)")
        if a.all:
            dist = {g: sum(v["grade"] == g for v in rows.values()) for g in "ATMPBC-"}
            print("  전체 분포: " + " / ".join(f"{g} {n}" for g, n in dist.items()))
            print(f"  파일 {sum(v.get('files', 0) for v in rows.values())}개: 실패 {sum(v.get('parse_errors', 0) for v in rows.values())}"
                  f", 대상 아님 {sum(v.get('skipped', 0) for v in rows.values())}, OCR {sum(v.get('ocr', 0) for v in rows.values())}")
            out["distribution"] = dist
        out.update(source="raw", score=s, rows=rows)
    od = Path(a.out)
    od.mkdir(parents=True, exist_ok=True)
    fp = od / f"eval-{datetime.now():%Y%m%d-%H%M%S}.json"
    fp.write_text(json.dumps(out, ensure_ascii=False, indent=1, default=str))
    print(f"→ {fp}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
