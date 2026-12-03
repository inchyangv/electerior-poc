"""일일 보고 HTML(data/daily/YYYY-MM-DD.html) — 외부 리소스 없는 한 파일, 밝은/어두운 테마.

맨 위 '오늘 볼 것'(추천) 카드: 공고명, 기관, 마감까지 남은 시간, 등급·추천 사유, 핵심 인용문과 출처 파일, LLM 판단 요지,
공문 초안 경로, 승인 명령 한 줄. 그 아래 검토·참고(접힘), 수집·탐지 수치와 이상 여부.
"""
from __future__ import annotations

from html import escape
from urllib.parse import quote

CSS = """
:root{--bg:#f7f7f5;--card:#fff;--ink:#1d1d1b;--muted:#6b6b66;--line:#e3e2dc;--accent:#1f5fbf;--warn:#b54708;--warnbg:#fff4e5;
--ok:#1a7f37;--chip:#eef2f8;--code:#f1f1ee}
@media (prefers-color-scheme: dark){:root{--bg:#141414;--card:#1e1e1e;--ink:#ecece8;--muted:#a3a39c;--line:#333;--accent:#7fb0ff;
--warn:#ffb86b;--warnbg:#3a2a14;--ok:#7ee2a0;--chip:#253044;--code:#2a2a2a}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.55 -apple-system,BlinkMacSystemFont,
"Apple SD Gothic Neo","Malgun Gothic",sans-serif}main{max-width:960px;margin:0 auto;padding:24px 16px 64px}
h1{font-size:22px;margin:0 0 4px}h2{font-size:17px;margin:28px 0 10px}.sub{color:var(--muted);font-size:13px}
.alert{background:var(--warnbg);color:var(--warn);border:1px solid var(--warn);border-radius:10px;padding:10px 14px;margin:14px 0}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:16px 18px;margin:12px 0}
.card h3{font-size:16px;margin:0 0 6px}.meta{color:var(--muted);font-size:13px;margin-bottom:8px}
.chip{display:inline-block;background:var(--chip);border-radius:999px;padding:1px 9px;font-size:12px;margin:0 4px 4px 0}
.due{font-weight:600;color:var(--warn)}.q{border-left:3px solid var(--accent);padding:4px 10px;margin:8px 0;font-size:14px}
.q .src{color:var(--muted);font-size:12px}.llm{font-size:14px;margin:6px 0}.policy{font-size:13px;margin:6px 0}.counter{font-size:13px;color:var(--warn)}
code{background:var(--code);border-radius:6px;padding:2px 6px;font-size:13px;word-break:break-all}
.cmd{display:block;margin-top:8px;padding:8px 10px}table{border-collapse:collapse;width:100%;font-size:13px}
td,th{border-bottom:1px solid var(--line);padding:6px 8px;text-align:left;vertical-align:top}th{color:var(--muted);font-weight:500}
details{margin:8px 0}summary{cursor:pointer;color:var(--accent)}.none{color:var(--muted)}
pre{white-space:pre-wrap;overflow-wrap:anywhere;font-size:13px}
"""


def _e(x) -> str:
    return escape(str(x if x is not None else ""))


def _card(c: dict) -> str:
    q = c.get("quote") or {}
    parts = [f'<div class="card"><h3>[{_e(c["grade"])}] {_e(c["title"])}'
             + (f' <span class="chip">{_e(c["kind"])}</span>' if c.get("kind") not in (None, "공문") else "") + "</h3>",
             f'<div class="meta">{_e(c["agency"])} · {_e(c["nid"])} · {_e(c["deadline_kind"])} {_e(c["deadline"] or "미상")} '
             f'<span class="due">({_e(c["time_left"])})</span></div>',
             "<div>" + "".join(f'<span class="chip">{_e(x)}</span>' for x in c.get("ok") or []) + "</div>"]
    if q:
        parts.append(f'<div class="q">“{_e(q.get("text"))}”<div class="src">{_e(q.get("source"))} · {_e(q.get("tag"))}</div></div>')
    if c.get("policy"):
        parts.append('<div class="policy">판정 기준: ' + " / ".join(_e(x) for x in c["policy"]) + "</div>")
    if c.get("llm"):
        parts.append(f'<div class="llm">LLM: {_e(c["llm"])}</div>')
    if c.get("counter"):
        parts.append(f'<div class="counter">반대 신호: {_e(" / ".join(map(str, c["counter"])))}</div>')
    parts.append(f'<div class="meta">초안: <code>{_e(c["draft"])}</code></div>')
    if c["draft"].startswith("data/letters/"):
        path = "../" + c["draft"][5:]
        if path.endswith(".md"):
            parts.append(f'<a href="{quote(path[:-3] + ".docx", safe="/")}">공문 DOCX 열기</a> · '
                         f'<a href="{quote(path.rsplit("/", 1)[0] + "/review.md", safe="/")}">검토 메모</a>')
            if c.get("has_attachments"):
                parts.append(f' · <a href="{quote(path.rsplit("/", 1)[0] + "/attachments/", safe="/")}">근거 원본</a>')
    parts.append(f'<code class="cmd">{_e(c["cmd"])}</code></div>')
    return "\n".join(parts)


def render(day: str, cards: list[dict], *, steps: list | None = None, alerts: list[str] | None = None,
           stats: dict | None = None, upcoming: list[dict] | None = None, consecutive: int = 0,
           monitoring: list[dict] | None = None) -> str:
    today = [c for c in cards if c["level"] == "추천"]
    review = [c for c in cards if c["level"] == "검토"]
    refer = [c for c in cards if c["level"] == "참고"]
    H = ["<!doctype html><html lang='ko'><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>",
         f"<title>나라장터 점검 {_e(day)}</title><style>{CSS}</style></head><body><main>",
         f"<h1>나라장터 직접생산 점검 {_e(day)}</h1>",
         '<p class="sub">직접생산 요구와 규격의 충돌 · 경쟁제품의 직접생산 확인 요구 누락 의심</p>',
         f'<div class="sub">오늘 볼 것 {len(today)}건 · 검토 {len(review)}건 · 참고 {len(refer)}건</div>']
    for a in alerts or []:
        H.append(f'<div class="alert">수집 이상: {_e(a)}</div>')
    if consecutive >= 2:
        H.append(f'<div class="alert">연속 {consecutive}회 실패·이상 — 결과를 믿기 전에 로그 확인</div>')
    H.append(f"<h2>오늘 볼 것 {len(today)}건</h2>")
    H += [_card(c) for c in today] or ['<p class="none">추천 건 없음 — 아래 검토 목록 참고</p>']
    if upcoming:
        H.append("<h2>사전규격 의견 — 수동 등록 필요(마감 임박순)</h2><table><tr><th>공고</th><th>기관</th><th>의견 마감</th></tr>")
        H += [f"<tr><td>{_e(x['title'])}<br><span class='sub'>{_e(x['nid'])}</span></td><td>{_e(x['agency'])}</td>"
              f"<td>{_e(x['deadline'] or '미상')}</td></tr>" for x in upcoming]
        H.append("</table>")
    if review:
        H.append(f"<h2>검토 {len(review)}건 <span class='sub'>조건 일부 빠짐 또는 판정 기준</span></h2><table><tr><th>공고</th><th>남은 시간</th><th>빠진 것</th></tr>")
        H += [f"<tr><td>[{_e(c['grade'])}] {_e(c['title'])}<br><span class='sub'>{_e(c['agency'])} · {_e(c['nid'])}</span></td>"
              f"<td>{_e(c['time_left'])}</td><td>{_e(' / '.join(c['missing']))}</td></tr>" for c in review]
        H.append("</table>")
    for c in review:
        H.append(f'<details><summary>{_e(c["nid"])} 근거·공문 보기</summary>{_card(c)}</details>')
    if refer:
        H.append(f"<details><summary>참고 {len(refer)}건(마감 지남·공공 아님·LLM 낮음 등) 펼치기</summary><table>")
        H += [f"<tr><td>[{_e(c['grade'])}] {_e(c['title'])}<br><span class='sub'>{_e(c['nid'])}</span></td>"
              f"<td>{_e(' / '.join(c['why']))}</td></tr>" for c in refer]
        H.append("</table></details>")
    H.append(f"<h2>시정 모니터링 {len(monitoring or [])}건</h2>")
    if not monitoring:
        H.append('<p class="none">직접 보낸 공문을 cases sent로 기록하면 매일 최신 공고와 대조합니다.</p>')
    for r in monitoring or []:
        H += [f'<div class="card"><h3>{_e(r["title"])}</h3>',
              f'<div class="meta">{_e(r["agency"])} · {_e(r["nid"])} · {_e(r["status"])}</div>',
              f'<p><strong>{_e(r["verdict"])}</strong><br>{_e(r["action"])}</p>',
              f'<div class="meta">송부 {_e(r["sent_at"] or "송부 전")} · 확인 {_e(r["checked_at"] or "없음")}<br>'
              f'최신 차수 {_e(r["latest_nid"] or "미확인")} · 입찰 마감 {_e(r["deadline"] or "미상")}</div>']
        if r["error"]:
            H.append(f'<div class="alert">{_e(r["error"])}</div>')
        if r["reply_due"]:
            H.append(f'<p>회신 확인 예정일 {_e(r["reply_due"])}' + (' <span class="due">기한 경과</span>' if r["reply_overdue"] else '') + '</p>')
        if r["reply"]:
            H.append(f'<p>최근 회신: {_e(r["reply"])}</p>')
        if r["diff"]:
            H.append('<details><summary>변경 전후 근거</summary><pre>' + _e("\n".join(r["diff"])) + '</pre></details>')
        H.append(f'<code class="cmd">{_e(r["cmd"])}</code></div>')
    H.append("<h2>실행</h2><table><tr><th>단계</th><th>결과</th><th>내용</th></tr>")
    for s in steps or []:
        H.append(f"<tr><td>{_e(s.name)}</td><td>{_e(s.status)}</td><td>{_e(s.message)}</td></tr>")
    H.append("</table>")
    if stats:
        H.append("<h2>탐지</h2><p>" + " · ".join(f"{_e(k)} {_e(v)}" for k, v in stats.items()) + "</p>")
    H.append("</main></body></html>")
    return "\n".join(H)
