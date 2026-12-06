"""연계기관 공고의 원문 수집 — 기관 자체 전자조달 사이트에서 상세·첨부를 받는다.

나라장터는 연계기관 공고의 요약만 보여 주고 첨부·품목은 기관 시스템에 둔다(전체의 약 19%, 지금까지 '판단 불가').
robots.txt 가 허용하고 로그인 없이 공개된 네 곳만 받는다(2026-12-02 조사, docs/연계기관_조사.md):

  코레일 ebid.korail.com · 한수원 ebiz.khnp.co.kr · K-water ebid.kwater.or.kr · LH ebid.lh.or.kr

KEPCO SRM(한전·한전KPS·발전사)과 국방전자조달(d2b)은 robots.txt 가 전체 수집을 금지해 받지 않는다.

받은 파일은 data/raw/<공고번호>/ 에 나라장터 첨부와 같은 방식으로 두고, notices.jsonl 에 같은 공고의 새 줄
(fetch.kind = "기관원문(<기관>)", attach_state)을 덧붙인다. 탐지는 이 줄을 보고 '판단 불가'에서 뺀다.

    python -m g2b linked [--limit 60] [--nid ID ...] [--list]
"""
from __future__ import annotations

import json
import re
import time
from html import unescape
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse

from .cli import DATA, NOTICES, RAW, _load_notices, load_detail, notice_id

UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131 Safari/537.36"
PAUSE = 2.0  # 같은 사이트 요청 간격(초)
MAX_FILE = 50 * 1024 * 1024
TIMEOUT = 40
KIND_PREFIX = "기관원문"
SITES = {"ebid.korail.com": "코레일", "ebiz.khnp.co.kr": "한수원", "ebid.kwater.or.kr": "K-water", "ebid.lh.or.kr": "LH"}
BLOCKED = {"srm.kepco.net": "KEPCO SRM — robots.txt 전체 금지", "www.d2b.go.kr": "국방전자조달 — robots.txt 전체 금지"}


class LinkedError(Exception):
    pass


# ---------------------------------------------------------------- 공통

def link_of(detail: dict) -> str:
    """나라장터 연계기관 상세(_raw)의 기관 공고 링크."""
    for r in (detail or {}).get("_raw") or []:
        m = ((r or {}).get("data") or {}).get("dlUntyBidPbancM") or {}
        for k in ("linkInstPbncUrl", "linkInstPbancLnkUrl"):
            u = unescape(str(m.get(k) or "")).strip()
            if u:
                return u
    return ""


def site_of(url: str) -> tuple[str, str]:
    """(사이트 이름, 막힌 사유). 지원하지 않으면 ("", "")."""
    host = urlparse(url).hostname or ""
    return SITES.get(host, ""), BLOCKED.get(host, "")


def is_linked(meta: dict) -> bool:
    return str((meta.get("fetch") or {}).get("kind") or "").startswith("연계기관")


def _session():
    import requests

    s = requests.Session()
    s.headers.update({"User-Agent": UA, "Accept-Language": "ko-KR,ko;q=0.9"})
    return s


def _safe_name(name: str) -> str:
    name = re.sub(r"[\\/:*?\"<>|\x00-\x1f]", "_", unescape(name or "").strip())[:150]
    return name or "첨부"


def _filename_from(resp, fallback: str) -> str:
    cd = resp.headers.get("Content-Disposition", "")
    m = re.search(r"filename\*=(?:UTF-8'')?([^;]+)", cd, re.I) or re.search(r'filename="?([^";]+)"?', cd, re.I)
    if m:
        raw = m.group(1).strip()
        try:
            name = unquote(raw, encoding="utf-8")
        except Exception:  # noqa: BLE001
            name = raw
        if re.search(r"[\x80-\xff]", name) and not re.search(r"[가-힣]", name):
            try:  # 서버가 UTF-8 바이트를 latin-1 헤더로 보낸 경우
                name = name.encode("latin-1").decode("utf-8")
            except (UnicodeEncodeError, UnicodeDecodeError):
                pass
        return _safe_name(name)
    return _safe_name(fallback)


def _save(resp, dest: Path, fallback: str) -> str:
    """응답을 파일로. 크기 상한을 넘으면 다 받기 전에 끊는다(LH 도면 zip 은 수백 MB)."""
    if resp.status_code != 200:
        raise LinkedError(f"첨부 HTTP {resp.status_code}")
    size = int(resp.headers.get("Content-Length") or 0)
    if size > MAX_FILE:
        resp.close()
        raise LinkedError(f"첨부가 너무 큼({size // 1024 // 1024}MB)")
    buf = bytearray()
    for chunk in resp.iter_content(1 << 16):
        buf += chunk
        if len(buf) > MAX_FILE:
            resp.close()
            raise LinkedError(f"첨부가 너무 큼({MAX_FILE // 1024 // 1024}MB 넘음)")
    data = bytes(buf)
    if data[:15].lstrip().lower().startswith((b"<!doctype html", b"<html")):
        raise LinkedError("첨부 대신 HTML 응답")
    name = _filename_from(resp, fallback)
    dest.mkdir(parents=True, exist_ok=True)
    p = dest / name
    i = 2
    while p.exists() and p.read_bytes() != data:
        p = dest / f"{Path(name).stem}_{i}{Path(name).suffix}"
        i += 1
    p.write_bytes(data)
    return p.name


def _write_detail(dest: Path, site: str, lines: list[str]):
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "01_기관상세.txt").write_text(f"[{site} 공고 상세]\n" + "\n".join(x for x in lines if x and x.strip()))


# ---------------------------------------------------------------- 코레일

def _korail(s, url: str, dest: Path) -> dict:
    q = parse_qs(urlparse(url).query)
    inv, st = (q.get("zzbidinv") or [""])[0], (q.get("zzstnum") or ["00"])[0]
    if not inv:
        raise LinkedError("코레일 링크에 공고번호 없음")
    base = "http://ebid.korail.com"

    def rfc(fn: str, extra: list[dict]):
        p = [{"value_string": inv, "name": "I_ZBIDINV"}, {"value_string": st, "name": "I_ZESTNUMM"}] + extra
        r = s.post(f"{base}/comnRfc.do", data={"p": json.dumps(p, ensure_ascii=False), "fn": json.dumps({"ZFUNCNM": fn})},
                   timeout=TIMEOUT, headers={"Referer": url})
        if r.status_code != 200:
            raise LinkedError(f"코레일 상세 HTTP {r.status_code}")
        j = r.json()
        d = json.loads(j["data"]) if isinstance(j.get("data"), str) else j
        return {x.get("name"): x.get("value") for x in d.get("itab") or []}

    info = rfc("ZMME_EBID_INFO_0010F", [])
    time.sleep(PAUSE)
    lines = []
    for k, v in info.items():
        if isinstance(v, list):
            if k == "ET_DOCLIST":
                continue
            for row in v[:30]:
                if isinstance(row, dict):
                    vals = [f"{a}={b}" for a, b in row.items() if isinstance(b, (str, int)) and str(b).strip()]
                    if vals and re.search(r"[가-힣]", " ".join(vals)):
                        lines.append(f"{k}: " + " / ".join(vals)[:500])
        elif isinstance(v, (str, int)) and str(v).strip():
            lines.append(f"{k}: {v}")
    try:
        items = rfc("ZMME_EBID_INFO_0011", [{"value_string": "1", "name": "I_ZZINTIND1"}])
        for k, v in items.items():
            if isinstance(v, list):
                for row in v[:50]:
                    if isinstance(row, dict):
                        lines.append("품목: " + " / ".join(f"{a}={b}" for a, b in row.items() if str(b).strip())[:400])
        time.sleep(PAUSE)
    except Exception as e:  # noqa: BLE001 — 품목 표가 없어도 첨부는 받는다
        lines.append(f"(품목 조회 실패: {type(e).__name__})")
    _write_detail(dest, "코레일", lines)
    docs = info.get("ET_DOCLIST") or []
    got, errs = [], []
    for d in docs:
        try:
            r = s.get(f"{base}/file/fileDownload.do", params={"doknr": d.get("doknr"), "fileidx": d.get("flidx")},
                      timeout=TIMEOUT, headers={"Referer": url}, stream=True)
            got.append(_save(r, dest, d.get("filnm") or "첨부"))
        except Exception as e:  # noqa: BLE001
            errs.append(f"{d.get('filnm')}: {e}")
        time.sleep(PAUSE)
    return {"listed": len(docs), "downloads": got, "errors": errs}


# ---------------------------------------------------------------- 한수원

def _khnp(s, url: str, dest: Path) -> dict:
    url = url.replace("http://", "https://", 1)
    r = s.get(url, timeout=TIMEOUT)
    if r.status_code != 200:
        raise LinkedError(f"한수원 상세 HTTP {r.status_code}")
    html = r.text
    time.sleep(PAUSE)
    text = re.sub(r"<script.*?</script>|<style.*?</style>", " ", html, flags=re.S | re.I)
    text = unescape(re.sub(r"<[^>]+>", "\n", text))
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    _write_detail(dest, "한수원", lines[:800])
    ids = list(dict.fromkeys(re.findall(r"downFn\('([^']+)'\)", html)))
    got, errs = [], []
    for fid in ids:
        try:
            rr = s.get("https://ebiz.khnp.co.kr/download/groupwareLink.do", params={"id": fid}, timeout=TIMEOUT,
                       headers={"Referer": url}, stream=True)
            got.append(_save(rr, dest, fid))
        except Exception as e:  # noqa: BLE001
            errs.append(f"{fid}: {e}")
        time.sleep(PAUSE)
    return {"listed": len(ids), "downloads": got, "errors": errs}


# ---------------------------------------------------------------- K-water

def _kwater(s, url: str, dest: Path) -> dict:
    q = parse_qs(urlparse(url).query)
    no = (q.get("bidno") or q.get("tndrPbanno") or [""])[0]
    if not no:
        raise LinkedError("K-water 링크에 공고번호 없음")
    base = "https://ebid.kwater.or.kr"
    body = {"dmaSearchData": {"tndrPbanno": no, "imtPblancYn": "N"}, "ktagTokenField": "BID_savedToken", "BID_savedToken": None}
    r = s.post(f"{base}/bidpblanc/bidpblancsttus/selectBidPblancDtl.do", json=body, timeout=TIMEOUT,
               headers={"Referer": f"{base}/", "Content-Type": "application/json;charset=UTF-8"})
    if r.status_code != 200:
        raise LinkedError(f"K-water 상세 HTTP {r.status_code}")
    d = (r.json() or {}).get("data") or {}
    time.sleep(PAUSE)
    t = d.get("tndrPblanc") or {}
    lines = [f"{k}: {re.sub(r'<[^>]+>', ' ', unescape(str(v)))}" for k, v in t.items() if v not in (None, "")]
    _write_detail(dest, "K-water", lines)
    files = d.get("atchflList") or []
    got, errs = [], []
    for f in files:
        try:
            xv = json.dumps({"atchflId": f.get("atchflId"), "fileSeq": f.get("fileSeq")}, separators=(",", ":"))
            rr = s.get(f"{base}/sc/file/downloadAtchFileOne.do?xmlValue={quote(xv)}", timeout=TIMEOUT,
                       headers={"Referer": f"{base}/"}, stream=True)
            got.append(_save(rr, dest, f.get("docFileNm") or "첨부"))
        except Exception as e:  # noqa: BLE001
            errs.append(f"{f.get('docFileNm')}: {e}")
        time.sleep(PAUSE)
    return {"listed": len(files), "downloads": got, "errors": errs}


# ---------------------------------------------------------------- LH

def _lh(s, url: str, dest: Path) -> dict:
    url = url.replace("http://", "https://", 1)
    base = "https://ebid.lh.or.kr"
    r = s.get(url, timeout=TIMEOUT)
    if r.status_code != 200:
        raise LinkedError(f"LH 상세 HTTP {r.status_code}")
    r.encoding = r.encoding if r.encoding and r.encoding.lower() != "iso-8859-1" else r.apparent_encoding
    html = r.text
    time.sleep(PAUSE)
    text = re.sub(r"<script.*?</script>|<style.*?</style>", " ", html, flags=re.S | re.I)
    text = unescape(re.sub(r"<[^>]+>", "\n", text))
    _write_detail(dest, "LH", [ln.strip() for ln in text.splitlines() if ln.strip()][:800])
    calls = re.findall(r"fn_dds_open\(\s*'([^']*)'\s*,\s*'([^']*)'\s*,\s*'([^']*)'\s*,\s*'([^']*)'\s*\)", html)
    got, errs = [], []
    for _typ, saved, _svr, clnt in dict.fromkeys(calls):
        try:
            rr = s.post(f"{base}/ebid.framework.download.dev", timeout=TIMEOUT, headers={"Referer": url}, stream=True,
                        data={"download.filespec": "bidinfo", "download.filename": clnt, "download.savedname": saved})
            got.append(_save(rr, dest, clnt or saved))
        except Exception as e:  # noqa: BLE001
            errs.append(f"{clnt}: {e}")
        time.sleep(PAUSE)
    return {"listed": len(calls), "downloads": got, "errors": errs}


FETCHERS = {"코레일": _korail, "한수원": _khnp, "K-water": _kwater, "LH": _lh}


# ---------------------------------------------------------------- 대상·실행

MAX_ATTEMPTS = 3


def _attempts() -> dict[str, int]:
    """공고별 기관원문 수집 실패(재시도 표시) 줄 수."""
    from collections import Counter

    c: Counter = Counter()
    if NOTICES.exists():
        for line in NOTICES.read_text().splitlines():
            if KIND_PREFIX in line and '"retry": true' in line:
                try:
                    j = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if (j.get("fetch") or {}).get("retry"):
                    c[notice_id(j)] += 1
    return dict(c)


def needs_fetch(meta: dict, attempts: int = 0) -> bool:
    """아직 연계기관(첨부 없음)이거나, 기관원문 수집이 일시 오류로 실패해 재시도 횟수가 남은 공고."""
    f = meta.get("fetch") or {}
    if is_linked(meta):
        return True
    return str(f.get("kind") or "").startswith(KIND_PREFIX) and bool(f.get("retry")) and attempts < MAX_ATTEMPTS


def targets(notices: dict | None = None, nids: list[str] | None = None) -> list[dict]:
    """받을 공고: 아직 연계기관(첨부 없음)이거나 재시도할 공고 중 기관 링크가 지원 사이트인 것. 최근 게시 순."""
    notices = _load_notices() if notices is None else notices
    tries = _attempts()
    out = []
    for nid, meta in notices.items():
        if nids and nid not in nids:
            continue
        if not nids and not needs_fetch(meta, tries.get(nid, 0)):
            continue
        detail = load_detail(nid)
        link = link_of(detail)
        site, blocked = site_of(link)
        out.append({"nid": nid, "meta": meta, "link": link, "site": site, "blocked": blocked,
                    "closed": _closed(detail)})
    out.sort(key=lambda x: str(x["meta"].get("bidNtceDt") or ""), reverse=True)
    out.sort(key=lambda x: x["closed"])  # 마감이 지난 공고는 상한을 차지하지 않게 뒤로(안정 정렬이라 그 안에서는 최근 게시 순)
    return out


def _closed(detail: dict | None) -> bool:
    """입찰 마감(slprRcptDdlnDt)이 이미 지났는지. 모르면 False(앞에 둔다)."""
    from datetime import datetime

    from .cases import detail_deadline, parse_dt

    d = parse_dt(detail_deadline(detail))
    return bool(d and d < datetime.now())


def fetch_one(t: dict, session=None) -> dict:
    s = session or _session()
    dest = RAW / t["nid"]
    res = {"site": t["site"], "link": t["link"], "downloads": [], "listed": 0, "errors": [], "error": ""}
    try:
        res.update(FETCHERS[t["site"]](s, t["link"], dest))
    except Exception as e:  # noqa: BLE001 — 사이트 하나의 실패가 나머지를 막지 않게
        res["error"] = f"{type(e).__name__}: {str(e)[:160]}"
    return res


def record(t: dict, res: dict):
    """notices.jsonl 에 같은 공고의 새 줄을 덧붙인다(마지막 줄이 유효)."""
    meta = dict(t["meta"])
    old = dict(meta.get("fetch") or {})
    got = res["downloads"]
    if res["error"] or (res["listed"] and not got):
        state, note = "받지 못함", f"{t['site']} 원문 수집 실패: {res['error'] or '; '.join(res['errors'])[:160]}"
    elif not res["listed"]:
        state, note = "원래 없음", f"{t['site']} 공고에 첨부 없음(기관 상세만)"
    else:
        state, note = "받음", f"{t['site']} 기관 사이트에서 받음"
    complete = bool(got) and not res["errors"]
    meta["fetch"] = {**{k: v for k, v in old.items() if k not in ("error",)},
                     "kind": f"{KIND_PREFIX}({t['site']})", "linked_from": old.get("kind"), "linked_url": t["link"],
                     "attach_state": state, "attach_note": note if complete or state != "받음" else f"일부만 받음 — {note}",
                     "attach_complete": complete if state == "받음" else state == "원래 없음",
                     "files": res["listed"], "downloads": got, "error": res["error"],
                     "linked_at": time.strftime("%Y-%m-%dT%H:%M:%S"), "retry": bool(res["error"])}
    with NOTICES.open("a") as fh:
        fh.write(json.dumps(meta, ensure_ascii=False) + "\n")
    return state


def run(limit: int = 60, max_seconds: int = 1800, nids: list[str] | None = None, log=print) -> dict:
    """지원 사이트의 연계기관 공고를 최대 limit 건, max_seconds 안에서 받는다."""
    todo = targets(nids=nids)
    st = {"eligible": 0, "fetched": 0, "received": 0, "none": 0, "failed": 0, "blocked": 0, "unsupported": 0,
          "skipped_cap": 0, "skipped_budget": 0, "by_site": {}}
    t0 = time.time()
    s = _session()
    for t in todo:
        if t["blocked"]:
            st["blocked"] += 1
            continue
        if not t["site"]:
            st["unsupported"] += 1
            continue
        st["eligible"] += 1
        if st["fetched"] >= limit:
            st["skipped_cap"] += 1
            continue
        if time.time() - t0 > max_seconds:
            st["skipped_budget"] += 1
            continue
        res = fetch_one(t, s)
        state = record(t, res)
        st["fetched"] += 1
        key = {"받음": "received", "원래 없음": "none"}.get(state, "failed")
        st[key] += 1
        bs = st["by_site"].setdefault(t["site"], {"received": 0, "none": 0, "failed": 0})
        bs[key] += 1
        log(f"  {t['nid']} [{t['site']}] {state} 첨부 {len(res['downloads'])}/{res['listed']}"
            + (f" 오류 {res['error'] or res['errors'][:1]}" if res["error"] or res["errors"] else ""), flush=True)
    st["seconds"] = round(time.time() - t0, 1)
    return st


def cmd_linked(a):
    if a.list:
        rows = targets(nids=a.nid or None)
        from collections import Counter

        c = Counter(t["site"] or (t["blocked"] and "막힘") or "미지원" for t in rows)
        print(f"대상 {len(rows)}건: " + ", ".join(f"{k} {v}" for k, v in c.most_common()))
        for t in rows[:40]:
            print(f"  {t['nid']} {t['site'] or t['blocked'] or '미지원'} {(t['meta'].get('bidNtceNm') or '')[:40]}")
        return
    print(run(limit=a.limit, nids=a.nid or None))


def add_parsers(sub):
    p = sub.add_parser("linked", help="연계기관 공고 원문을 기관 사이트에서 받기(코레일·한수원·K-water·LH)")
    p.add_argument("--limit", type=int, default=60, help="한 번에 받을 공고 수(기본 60)")
    p.add_argument("--nid", nargs="*", help="특정 공고만")
    p.add_argument("--list", action="store_true", help="대상만 보기(접속 안 함)")
    p.set_defaults(fn=cmd_linked)


__all__ = ["run", "targets", "fetch_one", "record", "link_of", "site_of", "cmd_linked", "add_parsers", "DATA", "notice_id"]
