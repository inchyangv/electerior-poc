"use strict";

const $ = (id) => document.getElementById(id);
const esc = (value) => String(value ?? "").replace(/[&<>"']/g, (c) => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const num = (value) => Number(value || 0).toLocaleString("ko-KR");
const dateTime = (value) => value ? String(value).replace("T", " ").slice(0, 16) : "기록 없음";
const badge = (text, tone = "") => `<span class="badge ${tone}">${esc(text)}</span>`;
const levelBadge = (level) => badge(level, {"추천":"green","검토":"amber","참고":""}[level] || "");
const empty = (title, text = "") => `<div class="empty"><strong>${esc(title)}</strong>${esc(text)}</div>`;
const views = {
  overview: ["운영 현황", "검토할 공고와 실행 상태를 함께 확인하세요."],
  cases: ["검토 대기열", "공고별 근거와 빠진 조건을 확인하고 공문 초안을 열어보세요."],
  coverage: ["수집·판단 불가", "원문을 확보하지 못한 공고와 판단이 어려운 사유를 확인하세요."],
  monitor: ["시정 추적", "송부 기록이 있는 사건의 정정 여부와 다음 조치를 확인하세요."],
  reports: ["일일 보고", "날짜별로 저장된 실행 결과를 확인하세요."]
};
let data = null;
let page = 1;
let coveragePage = 1;
let fetching = false;
let detailRequest = 0;
let activeCase = null;
let savingAction = false;
const pageSize = 15;

function navigate() {
  const key = location.hash.slice(1).split("?")[0];
  const view = views[key] ? key : "overview";
  for (const name of Object.keys(views)) $("view-" + name).hidden = name !== view;
  document.querySelectorAll("[data-nav]").forEach((a) => {
    a.classList.toggle("active", a.dataset.nav === view);
    if (a.dataset.nav === view) a.setAttribute("aria-current", "page");
    else a.removeAttribute("aria-current");
  });
  $("breadcrumb").textContent = views[view][0];
  $("page-title").textContent = views[view][0];
  $("page-description").textContent = views[view][1];
  document.title = views[view][0] + " · 직접생산 점검";
}

function renderOverview() {
  const c = data.counts;
  const run = data.run;
  const state = {
    idle: ["실행 기록이 없습니다", "neutral", "·"],
    running: ["점검을 진행하고 있습니다", "neutral", "↻"],
    completed: ["점검을 완료했습니다", "good", "✓"],
    attention: ["완료된 실행에서 확인할 문제가 있습니다", "", "!"],
    failed: ["이번 실행이 실패했습니다", "bad", "!"],
    interrupted: ["이번 실행이 중단됐습니다", "bad", "!"]
  }[run.state] || ["실행 상태를 확인해 주세요", "neutral", "!"];
  let message;
  if (run.running) message = `현재 단계: ${run.phase || "준비"}. 아래 목록은 저장된 데이터이며 실행 중 갱신될 수 있습니다.`;
  else if (run.last_result_is_current) {
    const result = run.result;
    message = `${dateTime(result.finished)} 보고 기준 · 추천 ${num(result.today_count)}건 · 검토 ${num(result.review_count)}건`;
    if (result.failed?.length) message += ` · 실패 단계: ${result.failed.join(", ")}`;
  } else message = "이번 실행에 대응하는 완료 보고가 없습니다. 아래 목록은 현재 저장된 데이터입니다.";
  $("run-banner").className = "run-banner " + state[1];
  $("run-banner").innerHTML = `<span class="banner-symbol" aria-hidden="true">${state[2]}</span><div class="banner-content"><strong>${state[0]}</strong><p>${esc(message)}</p></div>${run.report_url ? `<a class="banner-link" href="${esc(run.report_url)}" target="_blank" rel="noopener">실행 보고 열기</a>` : ""}`;
  const metrics = [
    ["추천", c.recommended, "현재 대기열에서 확인할 공고", "cases", "추천"],
    ["검토 필요", c.review, `추천·검토·참고를 합친 대기열 ${num(c.queue)}건`, "cases", "검토"],
    ["판단 불가", c.undecidable, "원문 확보와 수집 경로 확인", "coverage", ""],
    ["시정 추적", c.monitoring, `송부·확인중 사건 · 종결 ${num(c.closed)}건`, "monitor", ""]
  ];
  $("metrics").innerHTML = metrics.map(([label, value, note, view, level]) => `<a class="metric" href="#${view}" ${level ? `data-level="${level}"` : ""}><span class="label">${label}</span><div class="metric-value">${num(value)}<small>건</small></div><small>${esc(note)}</small></a>`).join("");
  const priority = data.cases.filter((r) => ["검토대기", "승인"].includes(r.status) && r.level !== "참고").slice(0, 5);
  $("priority-list").innerHTML = priority.map((r) => `<button type="button" class="queue-card" data-case="${esc(r.nid)}"><div class="queue-card-top">${levelBadge(r.level)}${badge(r.grade)}<span class="due">${esc(r.time_left)}</span></div><div class="queue-card-title">${esc(r.title)}</div><div class="queue-card-meta">${esc(r.agency)} · ${esc(r.nid)}</div></button>`).join("") || empty("지금 우선 확인할 공고가 없습니다", "대기열에서 참고로 분류된 공고도 확인할 수 있습니다.");
  const coverage = [["직접생산 관련", c.in_scope, ""], ["판단 불가", c.undecidable, "amber"]];
  $("coverage-summary").innerHTML = `<div class="coverage-total"><strong>${num(c.notices)}</strong><span>건의 공고</span></div><div class="coverage-bars">${coverage.map(([label, value, tone]) => `<div class="coverage-row"><div class="coverage-label"><span>${label}</span><strong>${num(value)}건</strong></div><div class="bar-track"><div class="bar-fill ${tone}" data-ratio="${c.notices ? Math.min(value / c.notices, 1) : 0}"></div></div></div>`).join("")}</div>`;
  document.querySelectorAll("[data-ratio]").forEach((bar) => {bar.style.transform = `scaleX(${bar.dataset.ratio})`;});
  $("run-period").textContent = run.started ? `${dateTime(run.started)} 시작${run.finished && !run.running ? ` · ${dateTime(run.finished)} 종료` : ""}` : "자동 실행을 마치면 단계별 결과가 표시됩니다.";
  const sched = run.schedule;
  $("schedule").textContent = sched.registered && sched.project_matches ? `매일 ${String(sched.hour ?? 0).padStart(2,"0")}:${String(sched.minute ?? 0).padStart(2,"0")} 예약` : "자동 실행 등록 미확인";
  $("steps").innerHTML = run.steps.map((s) => {
    const failed = /실패|오류/.test(s.status);
    const good = s.status === "성공";
    return `<details class="step"><summary><span class="step-icon ${failed ? "failed" : ""}" aria-hidden="true">${good ? "✓" : failed ? "!" : "·"}</span><span class="step-name">${esc(s.name)}</span>${badge(s.status, failed ? "amber" : good ? "green" : "")}<span class="step-description">${esc(s.message)}</span><span class="step-time">${num(Math.round(s.seconds || 0))}초</span></summary><p>${esc(s.message)}</p></details>`;
  }).join("") || empty("표시할 실행 단계가 없습니다");
  $("nav-count").textContent = num(c.queue);
}

function paginate(rows, current) {
  const pages = Math.max(1, Math.ceil(rows.length / pageSize));
  current = Math.min(Math.max(1, current), pages);
  return {rows: rows.slice((current - 1) * pageSize, current * pageSize), current, pages};
}

function pager(target, total, p, type) {
  $(target).innerHTML = `<span>총 ${num(total)}건</span><div class="pagination-controls"><button type="button" data-pager="${type}" data-delta="-1" ${p.current <= 1 ? "disabled" : ""}>이전</button><span>${p.current} / ${p.pages}</span><button type="button" data-pager="${type}" data-delta="1" ${p.current >= p.pages ? "disabled" : ""}>다음</button></div>`;
}

function renderCases() {
  if (!data) return;
  const query = $("case-search").value.trim().toLowerCase();
  const level = $("level-filter").value;
  const status = $("status-filter").value;
  const grade = $("grade-filter").value;
  const rows = data.cases.filter((r) => (!level || r.level === level) && (!grade || r.grade === grade) &&
    (!status || (status === "queue" ? ["검토대기", "승인"].includes(r.status) : r.status === status)) &&
    (!query || `${r.title} ${r.agency} ${r.nid}`.toLowerCase().includes(query)));
  const p = paginate(rows, page); page = p.current;
  $("case-table").innerHTML = rows.length ? `<div class="table-wrap"><table><thead><tr><th scope="col">우선순위</th><th scope="col">공고</th><th scope="col">기관</th><th scope="col">마감</th><th scope="col">상태·검토 사유</th></tr></thead><tbody>${p.rows.map((r) => `<tr><td>${levelBadge(r.level)}<div class="row-id">유형 ${esc(r.grade)}</div></td><td class="title-cell"><button type="button" class="title-button" data-case="${esc(r.nid)}">${esc(r.title)}</button><div class="row-id">${esc(r.nid)}</div></td><td class="agency-cell">${esc(r.agency)}</td><td class="nowrap"><span class="${r.hours !== null && r.hours >= 0 && r.hours <= 48 ? "due" : ""}">${esc(r.time_left)}</span><div class="row-id">${esc(r.deadline || "마감 미상")}</div></td><td><div>${badge(r.status)} ${r.held ? badge("보류", "amber") : ""}</div><div class="reason-text">${esc(r.why[0] || "")}</div></td></tr>`).join("")}</tbody></table></div>` : empty("조건에 맞는 공고가 없습니다", "검색어 또는 필터를 변경해 주세요.");
  pager("case-pagination", rows.length, p, "cases");
}

function renderCoverage() {
  if (!data) return;
  $("reason-cards").innerHTML = data.undecidable_reasons.map((r) => `<div class="reason-card"><strong>${num(r.count)}<small> 건</small></strong><p>${esc(r.reason)}</p></div>`).join("");
  const query = $("coverage-search").value.trim().toLowerCase();
  const rows = data.undecidable.filter((r) => !query || `${r.title} ${r.agency} ${r.nid} ${r.reason}`.toLowerCase().includes(query));
  const p = paginate(rows, coveragePage); coveragePage = p.current;
  $("coverage-table").innerHTML = rows.length ? `<div class="table-wrap"><table><thead><tr><th scope="col">공고</th><th scope="col">기관</th><th scope="col">판단 불가 사유</th></tr></thead><tbody>${p.rows.map((r) => `<tr><td class="title-cell">${esc(r.title)}<div class="row-id">${esc(r.nid)}</div></td><td class="agency-cell">${esc(r.agency)}</td><td class="reason-text">${esc(r.reason)}</td></tr>`).join("")}</tbody></table></div>` : empty("표시할 판단 불가 공고가 없습니다");
  pager("coverage-pagination", rows.length, p, "coverage");
}

function renderMonitoring() {
  $("monitor-list").innerHTML = data.monitoring.map((r) => `<article class="panel monitor-card">${badge(r.status, "blue")} ${r.reply_overdue ? badge("회신 기한 경과", "amber") : ""}<h2><button type="button" class="title-button" data-case="${esc(r.nid)}">${esc(r.title)}</button></h2><div class="muted">${esc(r.agency)} · ${esc(r.nid)}</div><div class="monitor-meta"><span>송부: ${esc(dateTime(r.sent_at))}</span><span>마지막 확인: ${esc(dateTime(r.checked_at))}</span><span>회신 기한: ${esc(r.reply_due || "미정")}</span></div><p><strong>최근 판정</strong> · ${esc(r.verdict)}</p><p><strong>다음 조치</strong> · ${esc(r.action)}</p>${r.error ? `<p class="error-box">${esc(r.error)}</p>` : ""}${r.reply ? `<p><strong>최근 회신</strong> · ${esc(r.reply)}</p>` : ""}${r.diff?.length ? `<details><summary>변경 내용</summary>${r.diff.map((line) => `<p>${esc(line)}</p>`).join("")}</details>` : ""}</article>`).join("") || `<div class="panel">${empty("아직 시정을 추적할 사건이 없습니다", "공문을 검토하고 직접 송부한 뒤 송부 기록을 남기면, 일일 실행에서 최신 공고와 대조합니다.")}</div>`;
}

function renderReports() {
  $("report-list").innerHTML = data.reports.map((r) => `<div class="report-row"><span class="report-day">${esc(r.day)}</span>${r.url === data.run.report_url ? badge("최근 실행 보고", "green") : ""}<a href="${esc(r.url)}" target="_blank" rel="noopener">보고서 열기</a></div>`).join("") || empty("아직 저장된 일일 보고가 없습니다", "자동 실행을 마치면 날짜별 보고가 생성됩니다.");
}

async function fetchJSON(url) {
  const response = await fetch(url, {cache: "no-store", signal: AbortSignal.timeout(15000)});
  const value = await response.json();
  if (!response.ok) throw new Error(value.error || "데이터를 불러오지 못했습니다.");
  return value;
}

let refreshAgain = false;
async function refresh() {
  // 갱신 중에 다시 요청되면(변경 직후 등) 끝난 뒤 한 번 더 불러온다. 그냥 건너뛰면 다음 주기(30초)까지 예전 목록이 남는다.
  if (fetching) { refreshAgain = true; return; }
  fetching = true; $("refresh").disabled = true;
  try {
    data = await fetchJSON("/api/dashboard");
    $("connection-error").hidden = true;
    $("loading").hidden = true;
    $("content").hidden = false;
    $("sync-time").textContent = `${data.generated_at.slice(11, 19)} 갱신`;
    $("sync-time").title = "탐지 데이터 저장 시각: " + dateTime(data.data_updated_at);
    renderOverview(); renderCases(); renderCoverage(); renderMonitoring(); renderReports();
  } catch (error) {
    $("connection-error").textContent = `데이터 연결을 확인해 주세요. ${error.message}${data ? " 화면에는 마지막으로 불러온 데이터가 남아 있습니다." : " 서버가 실행 중인지 확인한 뒤 새로고침해 주세요."}`;
    $("connection-error").hidden = false;
    $("loading").hidden = true;
    $("sync-time").textContent = "갱신 실패";
  } finally {
    fetching = false; $("refresh").disabled = false;
    if (refreshAgain) { refreshAgain = false; refresh(); }
  }
}

const actionLabels = {approve:"승인",reject:"기각",hold:"보류",unhold:"보류 해제",sent:"수동 송부 기록",reply:"기관 회신 기록",filed:"공식 접수 기록"};

function actionPanel(r) {
  if (r.read_only) return '<section class="detail-section"><p class="muted">조회 전용으로 실행 중입니다.</p></section>';
  if (!r.actions.length) return "";
  return `<section class="detail-section actions-panel"><h3>검토·처리 기록</h3><form id="action-form"><div class="action-fields"><label for="case-action">처리할 작업<select id="case-action" required><option value="">작업을 선택하세요</option>${r.actions.map((a) => `<option value="${a}">${actionLabels[a]}</option>`).join("")}</select></label><p id="action-help" class="muted">실제 검토하거나 처리한 내용을 기록합니다.</p><label id="via-field" for="action-via" hidden>송부·접수 경로<input id="action-via" type="text" maxlength="100" list="delivery-routes" placeholder="예: 문서24, 국민신문고" disabled><datalist id="delivery-routes"><option value="문서24"><option value="국민신문고"><option value="조달청신고"><option value="등기우편"><option value="이메일"><option value="팩스"></datalist></label><label id="reference-field" for="action-reference" hidden>접수번호 또는 문서 위치<input id="action-reference" type="text" maxlength="300" placeholder="접수번호 또는 회신 문서를 찾을 수 있는 정보" disabled></label><label for="action-reason"><span id="reason-label">메모</span><textarea id="action-reason" rows="3" maxlength="2000" placeholder="검토 사유 또는 처리 내용을 적어주세요."></textarea></label><label id="confirmation-field" class="action-check" hidden><input id="action-confirmed" type="checkbox"><span id="confirmation-label"></span></label></div><div id="action-error" class="error-box" role="alert" hidden></div><button type="button" id="reload-detail" hidden>최신 내용 다시 열기</button><div class="action-submit-row"><span class="muted">선택한 작업을 사건 이력에 저장합니다.</span><button type="submit" id="save-action" class="primary-button" disabled>기록 저장</button></div></form></section>`;
}

function configureAction() {
  const action = $("case-action").value;
  const helps = {
    approve:"승인하면 현재 근거와 문서번호를 반영해 공문을 다시 만듭니다. 승인 후 생성된 파일을 내려받아 사용하세요. 외부 송부는 별도로 진행합니다.",
    reject:"기각 사유를 남기고 검토 대기열에서 제외합니다. 기존 근거와 이력은 보존됩니다.",
    hold:"검토대기 상태를 유지하고 자동 승인 대상에서 제외합니다.",
    unhold:"사람이 설정한 보류를 해제합니다. 이후 자동 처리 대상에 포함될 수 있습니다.",
    sent:"이미 직접 보낸 공문을 기록합니다. 이후 일일 실행에서 최신 공고와 대조합니다.",
    reply:"기관에서 실제로 받은 회신을 기록합니다. 시정 여부는 최신 원문과 대조해 확인합니다.",
    filed:"송부 후 확인한 공식 접수 경로와 접수번호를 기록합니다."
  };
  $("action-help").textContent = action === "approve" && activeCase.kind === "사전규격 의견" ? "검토한 의견 초안을 승인합니다. 승인 후 나라장터 의견란에 직접 등록하고 송부 기록을 남기세요." : helps[action] || "실제 검토하거나 처리한 내용을 기록합니다.";
  $("via-field").hidden = !["sent", "filed"].includes(action);
  $("action-via").disabled = $("via-field").hidden;
  $("action-via").required = !$("via-field").hidden;
  $("reference-field").hidden = !["reply", "filed"].includes(action);
  $("action-reference").disabled = $("reference-field").hidden;
  $("reason-label").textContent = action === "reject" ? "기각 사유 (필수)" : action === "reply" ? "기관 회신 내용 (필수)" : "메모 (선택)";
  $("action-reason").required = ["reject", "reply"].includes(action);
  $("confirmation-field").hidden = !["approve", "sent"].includes(action);
  $("action-confirmed").required = !$("confirmation-field").hidden;
  $("action-confirmed").checked = false;
  $("confirmation-label").textContent = action === "sent" ? "승인된 공문을 실제로 송부했습니다." : activeCase.grade === "M" ? "공문과 원문을 검토하고, 직접생산 확인의 적용 대상과 예외 사유를 확인했습니다." : "공문 초안과 원문 근거를 검토했고 승인합니다.";
  $("save-action").textContent = action ? actionLabels[action] + " 저장" : "기록 저장";
  $("save-action").disabled = !action || savingAction;
  $("action-error").hidden = true;
  $("reload-detail").hidden = true;
}

async function saveAction(event) {
  event.preventDefault();
  if (savingAction || !activeCase || !$("action-form").reportValidity()) return;
  const reviewed = activeCase;
  const action = $("case-action").value;
  const payload = {action, revision: reviewed.revision, reason: $("action-reason").value,
    via: $("action-via").disabled ? "" : $("action-via").value,
    reference: $("action-reference").disabled ? "" : $("action-reference").value,
    confirmed: $("action-confirmed").checked};
  savingAction = true;
  $("save-action").disabled = true;
  $("save-action").textContent = "저장 중입니다…";
  $("action-error").hidden = true;
  try {
    const response = await fetch(`/api/cases/${encodeURIComponent(reviewed.nid)}/actions`, {
      method:"POST", headers:{"Content-Type":"application/json", "X-G2B-CSRF":reviewed.csrf_token},
      body:JSON.stringify(payload), signal:AbortSignal.timeout(90000)
    });
    const result = await response.json();
    if (!response.ok) {
      const error = new Error(result.error || "기록을 저장하지 못했습니다.");
      error.status = response.status;
      throw error;
    }
    $("action-toast").textContent = `${reviewed.nid} · ${result.message}`;
    $("action-toast").hidden = false;
    await refresh();
    if ($("case-dialog").open && activeCase?.nid === reviewed.nid) await openCase(reviewed.nid, result.message);
  } catch (error) {
    if ($("action-error") && activeCase?.nid === reviewed.nid) {
      $("action-error").textContent = error.status ? error.message : "저장 결과를 확인하지 못했습니다. 최신 처리 이력을 확인한 뒤 다시 진행해 주세요.";
      $("action-error").hidden = false;
      $("reload-detail").hidden = false;
    }
  } finally {
    savingAction = false;
    if ($("save-action")) {
      const selected = $("case-action").value;
      $("save-action").textContent = selected ? actionLabels[selected] + " 저장" : "기록 저장";
      $("save-action").disabled = !selected;
    }
  }
}

async function openCase(nid, message = "") {
  const request = ++detailRequest;
  activeCase = null;
  $("case-detail").innerHTML = '<h2 id="detail-title">공고 상세</h2>' + empty("근거와 공문을 불러오고 있습니다");
  if (!$("case-dialog").open) $("case-dialog").showModal();
  try {
    const r = await fetchJSON("/api/cases/" + encodeURIComponent(nid));
    if (request !== detailRequest || !$("case-dialog").open) return;
    activeCase = r;
    const llm = r.llm;
    const llmText = llm.verdict ? `${llm.verdict}${llm.n_votes ? ` · ${llm.n_votes}회 판정` : ""}${llm.agree === false ? " · 판정 엇갈림" : ""}${llm.ok === false ? " · 검증 미통과" : ""}` : "AI 판정이 없습니다.";
    const list = (items) => `<ul>${items.map((item) => `<li>${esc(item)}</li>`).join("")}</ul>`;
    $("case-detail").innerHTML = `${levelBadge(r.level)} ${badge("유형 " + r.grade)} ${badge(r.status)}<h2 id="detail-title">${esc(r.title)}</h2><p class="muted">${esc(r.agency)} · ${esc(r.nid)}</p><p class="muted">입찰 마감: ${esc(r.deadline || "미상")} · ${esc(r.time_left)}</p>${r.grade === "M" ? '<div class="detail-section notice">직접생산 확인의 적용 대상과 예외 사유를 먼저 확인하세요. 확인 요구 문구의 부재만으로 위반을 확정하지 않습니다.</div>' : ""}<section class="detail-section"><h3>검토 사유</h3>${list(r.why)}${r.ok.length ? `<details><summary>확인된 조건</summary>${list(r.ok)}</details>` : ""}</section><section class="detail-section"><h3>AI 판정</h3><p>${esc(llmText)}</p>${llm.reason ? `<p class="muted">${esc(llm.reason)}</p>` : ""}${llm.reasoning ? `<p>${esc(llm.reasoning)}</p>` : ""}${r.counter_signals.length ? `<h3>함께 확인할 문맥</h3>${list(r.counter_signals)}` : ""}</section><section class="detail-section"><h3>원문 인용 근거</h3>${r.quotes.map((q) => `<blockquote>${esc(q.text)}<div class="quote-source">${esc(q.kind)} · ${esc(q.source)}</div></blockquote>`).join("") || '<p class="muted">인용 근거가 없습니다. 공문과 원본 첨부에서 적용 여부를 확인하세요.</p>'}</section><section class="detail-section"><h3>공문 초안·근거 파일</h3><div class="document-grid">${r.documents.map((doc) => `<a class="document" href="${esc(doc.url)}" target="_blank" rel="noopener">${esc(doc.name)}<small>${esc(doc.kind)} · ${num(Math.ceil(doc.size / 1024))} KB</small></a>`).join("") || '<p class="muted">생성된 파일이 없습니다.</p>'}</div></section><section class="detail-section"><h3>처리 이력</h3>${r.history.slice().reverse().map((h) => `<div class="history-row">${esc(h.action)}${h.to_status ? ` · ${esc(h.to_status)}` : ""}<small>${esc(dateTime(h.at))}</small>${h.reason ? `<p>${esc(h.reason)}</p>` : ""}</div>`).join("") || '<p class="muted">처리 이력이 없습니다.</p>'}</section>`;
    const historySection = $("case-detail").lastElementChild;
    historySection.insertAdjacentHTML("beforebegin", actionPanel(r));
    if (message) $("case-detail").insertAdjacentHTML("afterbegin", `<div class="notice" role="status">${esc(message)}</div>`);
    if ($("action-form")) {
      $("case-action").addEventListener("change", configureAction);
      $("action-form").addEventListener("submit", saveAction);
      $("reload-detail").addEventListener("click", () => openCase(nid));
    }
  } catch (error) {
    if (request === detailRequest) $("case-detail").innerHTML = '<h2 id="detail-title">공고 상세</h2>' + empty("공고를 불러오지 못했습니다", error.message);
  }
}

$("today").textContent = new Intl.DateTimeFormat("ko-KR", {year:"numeric",month:"long",day:"numeric",weekday:"long"}).format(new Date());
$("refresh").addEventListener("click", refresh);
$("close-dialog").addEventListener("click", () => $("case-dialog").close());
$("case-dialog").addEventListener("click", (event) => {
  const box = $("case-dialog").getBoundingClientRect();
  if (event.target === $("case-dialog") && (event.clientX < box.left || event.clientX > box.right || event.clientY < box.top || event.clientY > box.bottom)) $("case-dialog").close();
});
for (const id of ["case-search", "level-filter", "status-filter", "grade-filter"]) $(id).addEventListener(id === "case-search" ? "input" : "change", () => {page = 1; renderCases();});
$("coverage-search").addEventListener("input", () => {coveragePage = 1; renderCoverage();});
document.addEventListener("click", (event) => {
  const caseButton = event.target.closest("[data-case]");
  if (caseButton) openCase(caseButton.dataset.case);
  const levelLink = event.target.closest("[data-level]");
  if (levelLink) {$("level-filter").value = levelLink.dataset.level; $("status-filter").value = "queue"; page = 1; renderCases();}
  const pageButton = event.target.closest("[data-pager]");
  if (pageButton) {
    if (pageButton.dataset.pager === "cases") {page += Number(pageButton.dataset.delta); renderCases();}
    else {coveragePage += Number(pageButton.dataset.delta); renderCoverage();}
  }
});
window.addEventListener("hashchange", navigate);
document.addEventListener("visibilitychange", () => {if (!document.hidden) refresh();});
navigate();
refresh();
setInterval(() => {if (!document.hidden) refresh();}, 30000);
