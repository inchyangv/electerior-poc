"""공문 근거 조문을 대조할 법령 원문을 국가법령정보센터에서 받아 data/law/ 에 저장."""
import sys
from playwright.sync_api import sync_playwright
TARGETS = {
 "판로지원법": "https://www.law.go.kr/법령/중소기업제품구매촉진및판로지원에관한법률",
 "판로지원법_시행령": "https://www.law.go.kr/법령/중소기업제품구매촉진및판로지원에관한법률시행령",
 "공공구매제도_운영요령": "https://www.law.go.kr/행정규칙/중소기업제품공공구매제도운영요령",
 "직접생산_확인기준": "https://www.law.go.kr/행정규칙/중소기업자간경쟁제품직접생산확인기준",
 "국가계약법": "https://www.law.go.kr/법령/국가를당사자로하는계약에관한법률",
 "국가계약법_시행령": "https://www.law.go.kr/법령/국가를당사자로하는계약에관한법률시행령",
 "지방계약법": "https://www.law.go.kr/법령/지방자치단체를당사자로하는계약에관한법률",
 "지방계약법_시행령": "https://www.law.go.kr/법령/지방자치단체를당사자로하는계약에관한법률시행령",
 "정부_입찰계약_집행기준": "https://www.law.go.kr/행정규칙/(계약예규)정부입찰ㆍ계약집행기준",
}
with sync_playwright() as p:
    b = p.chromium.launch(headless=True)
    page = b.new_context(locale="ko-KR").new_page()
    for name, url in TARGETS.items():
        try:
            page.goto(url, wait_until="networkidle", timeout=90000)
            page.wait_for_timeout(9000)
            best = ""
            for fr in page.frames:
                try: t = fr.inner_text("body")
                except Exception: t = ""
                if len(t) > len(best): best = t
            open(f"data/law/{name}.txt","w").write(best)
            print(name, len(best), best[:60].replace("\n"," "))
        except Exception as e:
            print(name, "FAIL", str(e)[:100])
    b.close()
