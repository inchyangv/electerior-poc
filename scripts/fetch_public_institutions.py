"""판로지원법 제2조제2호 '공공기관' 판정에 쓰는 공식 목록을 받아 g2b/refdata/public_institutions.json 에 저장.

  .venv/bin/python scripts/fetch_public_institutions.py            # 전부 받기
  .venv/bin/python scripts/fetch_public_institutions.py --only alio cleaneye

받는 목록(모두 로그인·인증키 없이 공개된 것)
  alio       알리오 공공기관 지정 현황(공운법 제5조 공기업·준정부기관·기타공공기관)   → 제2조제2호라목
  cleaneye   클린아이 지방공기업 설립현황(지방공사·지방공단)                        → 마목
             클린아이 지방출자·출연기관 현황(판로지원법 열거 밖 — 공공기관 아님 판정용)
  univ       공공데이터포털 교육부 대학알리미(학교별 설립구분: 국립·공립·사립 등)       → 아목(국립·공립 교육기관)
  bjd        공공데이터포털 국토교통부 법정동코드(시도·시군구 명칭)                   → 나목(지방자치단체)·사목(시도 교육청)
  law        판로지원법 시행령 제2조제1항이 열거한 특별법 법인(data/law/판로지원법_시행령.txt) → 다목

요청 간격은 1초 이상. 받지 못한 목록은 이전 파일의 값을 그대로 두고 실패를 기록한다.
"""
from __future__ import annotations

import argparse
import csv
import html
import io
import json
import re
import sys
import time
import urllib.parse
import urllib.request
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "g2b" / "refdata" / "public_institutions.json"
UA = {"User-Agent": "Mozilla/5.0 (g2b public-institution list fetcher)"}

ALIO_PAGE = "https://www.alio.go.kr/guide/publicAgencyList.do"
ALIO_API = "https://www.alio.go.kr/organ/findOrganApbaList.json"
CLEANEYE_PUB = "https://www.cleaneye.go.kr/siteGuide/pubCompStatus.do"
CLEANEYE_IPT = "https://www.cleaneye.go.kr/siteGuide/iptCompStatus.do"
DATA_GO = "https://www.data.go.kr"
UNIV_PK = ("15163924", "uddi:a850d2f9-33fc-491b-943c-a7d34b9151c4")  # 교육부_대학알리미_신입생 충원 현황_대학_학과별
BJD_PK = ("15123287", "uddi:d6c67241-a722-48c4-8041-d66ff243cf57")   # 국토교통부_법정동코드


def _get(url: str, data: bytes | None = None, headers: dict | None = None, timeout: int = 120) -> bytes:
    req = urllib.request.Request(url, data=data, headers={**UA, **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def fetch_alio() -> dict:
    items, page, total = [], 1, None
    while True:
        body = json.dumps({"pageNo": page, "apbaNa": ""}).encode()
        d = json.loads(_get(ALIO_API, body, {"Content-Type": "application/json"}))
        ol = d["data"]["organList"]
        total = ol["page"]["totalPage"]
        for it in ol["result"]:
            items.append({"name": it["apbaNa"], "type": it["typeNa"], "ministry": it.get("jidtNa"),
                          "parent": it.get("parnApbaNa"), "id": it["apbaId"]})
        if page >= total:
            break
        page += 1
        time.sleep(1.0)
    return {"source": ALIO_PAGE, "api": ALIO_API, "as_of": date.today().isoformat(),
            "as_of_note": "알리오 현재 지정 현황(조회일 기준)", "count": len(items), "items": items}


def _cleaneye_table(url: str) -> tuple[str, list[dict]]:
    s = _get(url).decode("utf-8", "replace")
    m = re.search(r"(\d{4}\.\d{2}\.\d{2})\.?\s*기준", re.sub(r"<[^>]+>", " ", s))
    as_of = m.group(1).replace(".", "-") if m else ""
    out, region = [], ""
    for tr in re.findall(r"<tr>(.*?)</tr>", s, re.S):
        cells = [(tag, re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", c))).strip())
                 for tag, c in re.findall(r"<(th|td)[^>]*>(.*?)</\1>", tr, re.S)]
        rg = re.search(r'scope="rowgroup"[^>]*>(.*?)</th>', tr, re.S)
        if rg:
            region = re.sub(r"<[^>]+>|\s+", "", rg.group(1))
        tds = [c for t, c in cells if t == "td"]
        ths = [c for t, c in cells if t == "th"]
        if len(tds) >= 2 and ths:
            typ = ths[-1]
            for name in re.split(r"\s*,\s*", tds[-1]):
                if name:
                    out.append({"name": name, "type": typ, "region": region})
    return as_of, out


def fetch_cleaneye() -> dict:
    as_of, pub = _cleaneye_table(CLEANEYE_PUB)
    time.sleep(1.0)
    as_of2, ipt = _cleaneye_table(CLEANEYE_IPT)
    pub = [x for x in pub if x["type"] in ("공사", "공단")]
    return {
        "local_enterprises": {"source": CLEANEYE_PUB, "as_of": as_of, "count": len(pub), "items": pub,
                              "note": "지방공기업법에 따른 지방공사·지방공단(직영기업은 지자체 자체라 제외)"},
        "local_invested": {"source": CLEANEYE_IPT, "as_of": as_of2, "count": len(ipt), "items": ipt,
                           "note": "지방자치단체 출자·출연기관 — 판로지원법 제2조제2호 열거에 없음"},
    }


def _data_go_file(pk: str, detail_pk: str) -> tuple[bytes, str, str]:
    body = urllib.parse.urlencode({"publicDataDetailPk": detail_pk, "publicDataPk": pk, "atchFileId": "",
                                   "fileDetailSn": "1", "publicDataTyCode": "PR0051"}).encode()
    d = json.loads(_get(f"{DATA_GO}/tcs/dss/selectFileDataDownload.do", body))
    info = d.get("dataSetFileDetailInfo") or {}
    if not d.get("atchFileId"):
        raise RuntimeError(f"첨부 파일 없음: {pk}")
    time.sleep(1.0)
    data = _get(f"{DATA_GO}/cmm/cmm/fileDownload.do?atchFileId={d['atchFileId']}&fileDetailSn={d['fileDetailSn']}&dataNm=x",
                timeout=600)
    return data, info.get("dataNm") or "", str(info.get("updtDt") or info.get("registDt") or "")[:10]


def _csv_rows(data: bytes):
    for enc in ("utf-8-sig", "cp949"):
        try:
            return list(csv.reader(io.StringIO(data.decode(enc))))
        except UnicodeDecodeError:
            continue
    raise RuntimeError("CSV 인코딩 판별 실패")


def fetch_univ() -> dict:
    data, name, upd = _data_go_file(*UNIV_PK)
    rows = _csv_rows(data)
    h = rows[0]
    iy, iname, ifound, itype = h.index("공시연도"), h.index("학교명"), h.index("설립구분"), h.index("학교종류")
    latest = max(r[iy] for r in rows[1:] if len(r) > iy)
    seen = {}
    for r in rows[1:]:
        if len(r) > ifound and r[iy] == latest:
            seen[r[iname]] = {"name": r[iname], "founding": r[ifound], "kind": r[itype]}
    items = sorted(seen.values(), key=lambda x: x["name"])
    return {"source": f"{DATA_GO}/data/{UNIV_PK[0]}/fileData.do", "dataset": name, "as_of": upd,
            "year": latest, "count": len(items), "items": items,
            "note": "4년제 대학(대학알리미). 전문대학은 포함되지 않음"}


def fetch_bjd() -> dict:
    data, name, upd = _data_go_file(*BJD_PK)
    rows = _csv_rows(data)
    sido, sigungu = set(), set()
    for r in rows[1:]:
        if len(r) < 3 or r[2] != "존재":
            continue
        code, nm = r[0], r[1].split()
        if code.endswith("00000000"):
            sido.add(nm[0])
        elif code.endswith("00000") and len(nm) >= 2:
            sigungu.add(" ".join(nm[:2]))
    return {"source": f"{DATA_GO}/data/{BJD_PK[0]}/fileData.do", "dataset": name, "as_of": upd,
            "count": len(sido) + len(sigungu), "sido": sorted(sido), "sigungu": sorted(sigungu),
            "note": "현존 법정동의 시도·시군구 명칭. 시군구에는 자치구가 아닌 일반구(예: 수원시 장안구)도 포함"}


def fetch_law() -> dict:
    p = ROOT / "data" / "law" / "판로지원법_시행령.txt"
    t = p.read_text() if p.exists() else ""
    m = re.search(r"제2조\(정의\)\s*①(.*?)②", t, re.S)
    names = re.findall(r"「[^」]+」에 따른 ([^\n(]+?)(?:\(|\n)", m.group(1)) if m else []
    names = [re.sub(r"\s+", "", n).rstrip(".") for n in names]
    return {"source": "data/law/판로지원법_시행령.txt 제2조제1항", "as_of": "", "count": len(names), "items": names}


FETCHERS = {"alio": fetch_alio, "cleaneye": fetch_cleaneye, "univ": fetch_univ, "bjd": fetch_bjd, "law": fetch_law}


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", nargs="+", choices=list(FETCHERS))
    a = ap.parse_args(argv)
    old = json.loads(OUT.read_text()) if OUT.exists() else {}
    out = dict(old)
    out.setdefault("lists", {})
    out["fetched_at"] = date.today().isoformat()
    out["failures"] = {}
    for key in a.only or FETCHERS:
        try:
            r = FETCHERS[key]()
            if key == "cleaneye":
                out["lists"].update(r)
            else:
                out["lists"][key] = r
            n = r["count"] if "count" in r else {k: v["count"] for k, v in r.items()}
            print(f"{key}: {n}", file=sys.stderr)
        except Exception as e:  # noqa: BLE001
            out["failures"][key] = f"{type(e).__name__}: {e}"
            print(f"{key}: 실패 {e}", file=sys.stderr)
        time.sleep(1.0)
    out["not_covered"] = {
        "가목 국가기관": "공식 목록 없음 — 기관명 규칙(중앙행정기관·소속기관·군부대 명칭) 추정",
        "바목 지방의료원": "공식 목록 없음 — 기관명 규칙(○○의료원) 추정",
        "아목 국립·공립 초중등학교·전문대학": "공식 목록 없음 — 교육청 소속 학교는 공립·사립 구분 불가(추정)",
    }
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(out, ensure_ascii=False, indent=1) + "\n")
    print(f"→ {OUT}", file=sys.stderr)


if __name__ == "__main__":
    main()
