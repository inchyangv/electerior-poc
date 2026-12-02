"""예전 다운로드 방식으로 받아 첨부가 빠졌을 수 있는 공고를 새 방식으로 다시 받는다(1회용 보정).

notices.jsonl 에 fetch.attach_state 가 없는 행이 대상이다. 연계기관 공고는 첨부가 없으므로 건너뛴다.
다시 받은 결과는 같은 공고의 새 줄로 덧붙인다(마지막 줄이 유효).
"""
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from g2b.browser import G2B, NOTICES  # noqa: E402

last = {}
for line in NOTICES.read_text().splitlines():
    if line.strip():
        j = json.loads(line)
        last[f"{j['bidNtceNo']}-{j['bidNtceOrd']}"] = j
todo = [j for j in last.values()
        if "attach_state" not in j["fetch"] and "LinkInst" not in str(j["fetch"].get("kind"))]
print(f"대상 {len(todo)}건", flush=True)
g = G2B()
ok = fail = 0
try:
    for i, meta in enumerate(todo, 1):
        nid = f"{meta['bidNtceNo']}-{meta['bidNtceOrd']}"
        try:
            r = g.fetch_notice(meta["bidNtceNo"], meta["bidNtceOrd"])
        except Exception as ex:  # noqa: BLE001
            r = {"error": f"{type(ex).__name__}: {str(ex)[:120]}"}
        if r.get("error"):
            fail += 1
            print(f"  {i}/{len(todo)} {nid} 실패: {r['error'][:100]}", flush=True)
        else:
            ok += 1
            new = dict(meta)
            new["fetch"] = {k: v for k, v in r.items() if k not in ("org", "contact")}
            for k in ("org", "contact"):
                if r.get(k):
                    new[k] = r[k]
            with NOTICES.open("a") as fh:
                fh.write(json.dumps(new, ensure_ascii=False) + "\n")
            if i % 20 == 0:
                print(f"  {i}/{len(todo)} 진행 (성공 {ok}, 실패 {fail})", flush=True)
        time.sleep(1.2)
finally:
    g.close()
print(f"완료: 성공 {ok}, 실패 {fail}", flush=True)
