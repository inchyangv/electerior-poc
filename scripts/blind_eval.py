"""블라인드 측정: 최근 실행에서 받은 공고로 층화 표본을 뽑아, 모델 결과 없이 원문만으로 라벨을 붙이고 채점한다.

    .venv/bin/python scripts/blind_eval.py sample --name blind1209 [--run-id 실행ID] [--related 60] [--other 30]
        → data/eval/blind/<이름>/ 에 sample.json, packets/NNN_<공고번호>.txt, batch1~4.txt, GUIDE.md
    (라벨러 — 사람 또는 에이전트 — 가 GUIDE.md 대로 packets 를 읽고 out*.jsonl 을 쓴다. 모델 결과는 보여 주지 않는다)
    .venv/bin/python scripts/blind_eval.py score --name blind1209      # 층 가중 재현율·정밀도, 놓친 것·오탐 목록
    .venv/bin/python scripts/blind_eval.py import --name blind1209     # tests/eval/labels.json 에 split 으로 추가

층: cand(현재 모델 후보 — 직접생산 범위 안이고 등급이 있거나 AI 선별 통과) 전부 / related(직접생산 문구 또는 경쟁제품
품목이 있지만 후보 아님) 무작위 N / other(그 밖, 판단 가능) 무작위 N. 판단 불가(첨부 없음)는 뺀다.
재현율은 층 크기로 가중해 전체 공고 기준으로 추정한다. 처음 채점한 값만 '독립 측정'이다 — 그 표본을 보고 규칙을 고치면
이후 값은 개발용이다.
"""
from __future__ import annotations

import argparse
import json
import random
import re
import shutil
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from g2b import cli, scope  # noqa: E402

BLIND = ROOT / "data" / "eval" / "blind"
LABELS = ROOT / "tests" / "eval" / "labels.json"


def _run_ids(run_id: str | None) -> list[str]:
    """실행 로그에서 그 실행이 새로 받은 공고 번호. run_id 가 없으면 가장 최근 로그의 마지막 실행."""
    logs = sorted((ROOT / "data" / "logs").glob("run-2*.log"))
    for lp in reversed(logs):
        text = lp.read_text(errors="replace")
        runs = re.findall(r"===== \S+ \S+ 시작 \((\w+)\) =====", text)
        if not runs:
            continue
        rid = run_id or runs[-1]
        if f"({rid})" not in text:
            continue
        seg = text.split(f"({rid})", 1)[1].split("[수집]", 1)[0]
        ids = list(dict.fromkeys(re.findall(r"^  (\S+?) \[", seg, re.M)))
        if ids:
            return ids
    raise SystemExit("그 실행의 수집 목록을 로그에서 찾지 못했다(--run-id 확인)")


def _stratum(f: dict) -> str:
    if f.get("undecidable"):
        return "und"
    if scope.included(f) and (f.get("grade", "-") != "-" or f.get("screened")):
        return "cand"
    if f.get("direct_prod") or f.get("competition_items"):
        return "related"
    return "other"


def _packet(nid: str, notices: dict, comp: dict) -> str:
    m = notices.get(nid, {})
    d = cli.load_detail(nid)
    dm = d.get("dmItemMap") or {}
    items = []
    for it in d.get("dmItemItemList") or []:
        no = str(it.get("dtlsPrnmNo") or "")
        items.append(f"{it.get('dtlsPrnmNm')}({no})" + (" — 중소기업자간 경쟁제품 지정 품목(목록)" if no in comp else ""))
    _, price = cli.competition_items(nid)
    docs, _ = cli._scan_folder(cli.RAW / nid, cli.TEXT / "g2b" / nid)
    text_items = cli.competition_from_text(docs) if not items else []
    head = [f"공고번호: {nid}", f"공고명: {m.get('bidNtceNm')}", f"수요기관: {m.get('dminsttNm')} / 공고기관: {m.get('ntceInsttNm')}",
            f"계약방법: {m.get('cntrctCnclsMthdNm')} / 표준계약방법: {dm.get('stdCtrtMthdNm')} / 낙찰방법: {dm.get('scsbdMthdNm')}"
            f" / 낙찰 세부기준: {dm.get('scsbdMthdDtlsNm')}",
            f"추정가격: {price or '미상'} / 게시: {m.get('bidNtceDt')}",
            f"제조여부: {dm.get('mnftrItemLmtYnNm')} / 제조제한: {dm.get('mnftrItemLmtCn')}",
            "품목: " + ("; ".join(items) or ("; ".join(t + " — 경쟁제품(원문 번호)" for t in text_items)) or "(정보 없음)"),
            "", "===== 첨부·상세 원문 (파일별, 길면 잘림) ====="]
    body, total = [], 0
    for name, t in docs:
        t = t[:20000]
        total += len(t)
        body.append(f"\n--- [{name}] (총량 초과로 생략) ---" if total > 90000 else f"\n--- [{name}] ---\n{t}")
    return "\n".join(head + body)


def cmd_sample(a):
    out = BLIND / a.name
    if out.exists() and any(out.iterdir()) and not a.force:
        raise SystemExit(f"{out} 가 이미 있다(--force 로 덮어쓰기)")
    F = json.loads((ROOT / "data" / "findings_g2b.json").read_text())
    have = {x["id"] for x in json.loads(LABELS.read_text())["labels"]}
    src = (Path(a.ids_file).read_text().split() if a.ids_file else _run_ids(a.run_id))
    ids = [n for n in dict.fromkeys(src) if n in F and n not in have]
    groups: dict[str, list[str]] = {}
    for n in ids:
        groups.setdefault(_stratum(F[n]), []).append(n)
    rnd = random.Random(a.seed)
    sample = {"cand": groups.get("cand", []),
              "related": rnd.sample(groups.get("related", []), min(a.related, len(groups.get("related", [])))),
              "other": rnd.sample(groups.get("other", []), min(a.other, len(groups.get("other", []))))}
    order = [n for v in sample.values() for n in v]
    rnd.shuffle(order)  # 라벨러가 층을 알 수 없게 섞는다
    pk = out / "packets"
    if pk.exists():
        shutil.rmtree(pk)
    pk.mkdir(parents=True)
    notices = cli._load_notices()
    from g2b import competition
    comp = competition.load()
    names = []
    for i, n in enumerate(order, 1):
        name = f"{i:03d}_{n}.txt"
        (pk / name).write_text(_packet(n, notices, comp))
        names.append(name)
    k = max(1, -(-len(names) // a.batches))
    for b in range(a.batches):
        (out / f"batch{b + 1}.txt").write_text("\n".join(names[b * k:(b + 1) * k]) + "\n")
    shutil.copy(ROOT / "scripts" / "blind" / "GUIDE.md", out / "GUIDE.md")
    (out / "sample.json").write_text(json.dumps({"population": {k2: len(v) for k2, v in groups.items()}, "sample": sample,
                                                 "seed": a.seed, "run_id": a.run_id, "ids_file": a.ids_file}, ensure_ascii=False, indent=1))
    print(f"모집단 {len(ids)}건 {dict((k2, len(v)) for k2, v in groups.items())} → 표본 {len(order)}건 "
          f"(cand {len(sample['cand'])}, related {len(sample['related'])}, other {len(sample['other'])})")
    print(f"→ {out}  라벨러에게 GUIDE.md 와 batch*.txt 를 주고 out<번호>.jsonl 을 받는다")


def _labels(out: Path) -> dict:
    labels = {}
    for p in sorted(out.glob("out*.jsonl")):
        for line in p.read_text().splitlines():
            if line.strip():
                j = json.loads(line)
                labels[j["id"]] = j
    return labels


def cmd_score(a):
    out = BLIND / a.name
    meta = json.loads((out / "sample.json").read_text())
    F = json.loads((Path(a.findings) if a.findings else ROOT / "data" / "findings_g2b.json").read_text())
    strat = {n: k for k, v in meta["sample"].items() for n in v}
    w = {k: meta["population"].get(k, 0) / len(v) for k, v in meta["sample"].items() if v}
    labels = _labels(out)
    rows = []
    for n, lab in labels.items():
        if n not in strat:
            continue
        f = F.get(n, {})
        cand = scope.included(f) and (f.get("grade", "-") != "-" or f.get("screened"))
        pos = lab["scope"] in ("conflict", "missing") and lab["verdict"] in ("위반", "경계")
        rows.append({"id": n, "s": strat[n], "label": lab["scope"], "verdict": lab["verdict"], "pos": pos, "cand": bool(cand),
                     "grade": f.get("grade", "-"), "why": lab.get("why", "")})
    print(f"라벨 {len(rows)}/{len(strat)}건")
    res = {}
    for typ in ("all", "conflict", "missing"):
        sel = [r for r in rows if r["pos"] and (typ == "all" or r["label"] == typ)]
        tp = sum(w[r["s"]] for r in sel if r["cand"])
        fn = sum(w[r["s"]] for r in sel if not r["cand"])
        rec = tp / (tp + fn) if tp + fn else None
        res[typ] = rec
        print(f"[{typ}] 양성 {len(sel)}건(잡음 {sum(r['cand'] for r in sel)}) · 층 가중 재현율 "
              + (f"{rec:.2f}" if rec is not None else "-") + f" (추정 양성 {tp + fn:.0f}건)")
    cands = [r for r in rows if r["cand"]]
    if cands:
        print(f"모델 후보 {len(cands)}건 중 양성 {sum(r['pos'] for r in cands)} → 정밀도 {sum(r['pos'] for r in cands) / len(cands):.2f}")
    print("\n놓친 양성:")
    for r in rows:
        if r["pos"] and not r["cand"]:
            print(f"  [{r['s']}] {r['id']} {r['label']}/{r['verdict']} 모델 {r['grade']} — {r['why'][:100]}")
    print("\n후보인데 라벨 음성:")
    for r in cands:
        if not r["pos"]:
            print(f"  {r['id']} 모델 {r['grade']} 라벨 {r['label']}/{r['verdict']} — {r['why'][:100]}")


def cmd_import(a):
    out = BLIND / a.name
    meta = json.loads((out / "sample.json").read_text())
    strat = {n: k for k, v in meta["sample"].items() for n in v}
    L = json.loads(LABELS.read_text())
    have = {x["id"] for x in L["labels"]}
    new = []
    for n, j in _labels(out).items():
        if n in have:
            continue
        sc, vd = j["scope"], j["verdict"]
        if sc == "missing":
            exp, acc = "M", ["M"]
        elif sc == "conflict":
            exp, acc = ("A", ["A", "T", "S"]) if vd == "위반" else ("S", ["A", "T", "S", "B", "-"])
        else:
            exp, acc = "-", ["-", "C", "B", "P"]
        new.append({"id": n, "expect": exp, "accept": acc, "category": f"{a.name} {strat.get(n)}: {sc}/{vd}",
                    "evidence": j.get("evidence") or "(근거 인용 없음) " + (j.get("why") or ""), "split": a.name,
                    "blind_check": "블라인드 라벨(모델 결과 미제공, 원문만) — 직접생산 범위 기준", "note": j.get("note", ""),
                    "labeled_at": a.date, "policy_expect": j.get("policy_expect", ""),
                    "policy_rule": ",".join(map(str, j.get("rules") or [])), "policy_why": j.get("why", "")})
    L["labels"] += new
    LABELS.write_text(json.dumps(L, ensure_ascii=False, indent=1))
    print(f"{len(new)}건 추가 → {LABELS} (split {a.name}). g2b/evalset.py 의 SPLITS 와 tests/test_evalset.py 의 split 목록에도 추가한다")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("sample")
    s.add_argument("--name", required=True)
    s.add_argument("--run-id")
    s.add_argument("--ids-file", help="모집단 공고 id 목록 파일(실행 로그 대신). 따로 돌린 collect 로 받은 공고를 잴 때")
    s.add_argument("--related", type=int, default=60)
    s.add_argument("--other", type=int, default=30)
    s.add_argument("--batches", type=int, default=4)
    s.add_argument("--seed", type=int, default=20261202)
    s.add_argument("--force", action="store_true")
    s.set_defaults(fn=cmd_sample)
    c = sub.add_parser("score")
    c.add_argument("--name", required=True)
    c.add_argument("--findings", help="다른 findings 파일로 채점(기본 data/findings_g2b.json)")
    c.set_defaults(fn=cmd_score)
    i = sub.add_parser("import")
    i.add_argument("--name", required=True)
    i.add_argument("--date", default=__import__("datetime").date.today().isoformat())
    i.set_defaults(fn=cmd_import)
    a = ap.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
