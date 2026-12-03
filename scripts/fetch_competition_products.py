"""공공구매종합정보망의 중소기업자간 경쟁제품 지정 목록을 g2b/refdata/competition_products_2026.json 으로 저장(저장소에 넣는다)."""
import json, re
from playwright.sync_api import sync_playwright
with sync_playwright() as p:
    b = p.chromium.launch(headless=True)
    page = b.new_context(locale="ko-KR").new_page()
    page.goto("https://www.smpp.go.kr/prd/prdinfo/smlpzbtwncmptprd/SelectSmlpzBtwnCmptprdListVw.do", wait_until="networkidle", timeout=90000)
    page.wait_for_timeout(2000)
    rows = page.evaluate("""() => [...document.querySelectorAll('table tr')].map(tr => [...tr.cells].map(c => c.innerText.trim()))""")
    b.close()
out = {}
for r in rows:
    for i, c in enumerate(r):
        if re.fullmatch(r"\d{10}", c):
            out[c] = {"name": r[i+1] if i+1 < len(r) else "", "note": r[i+2] if i+2 < len(r) else ""}
if len(out) < 100:
    raise SystemExit(f"목록이 {len(out)}개뿐 — 화면 구조가 바뀌었는지 확인(저장하지 않음)")
json.dump(out, open("g2b/refdata/competition_products_2026.json","w"), ensure_ascii=False, indent=0)
print(len(out))
for k in ("4511189301","4010178702","4010180601","4321150701","5512190301","4617162201"): print(k, out.get(k))
