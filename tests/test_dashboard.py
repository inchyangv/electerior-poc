import hashlib
from http.client import HTTPConnection
import json
from pathlib import Path
import threading

import pytest

from g2b import cases, dashboard


@pytest.fixture
def data_dir(tmp_path):
    data = tmp_path / "data"
    (data / "daily").mkdir(parents=True)
    included = {"grade": "M", "competition_items": ["책상"], "meta": {"bidNtceNm": "테스트 공고"}}
    outside = {"grade": "S", "meta": {"bidNtceNm": "일반 상표 지정"}}
    (data / "findings_g2b.json").write_text(json.dumps({"test-000": included, "outside-000": outside,
        "unknown-000": {"undecidable": "원문 없음", "meta": {"bidNtceNm": "<script>공고</script>"}}}))
    with cases.Store(data / "cases.db") as store:
        store.create("test-000", included, deadline="2099-12-31 12:00")
        store.transition("test-000", "검토대기")
        store.create("outside-000", outside)
        store.transition("outside-000", "검토대기")
    (data / "daily/current_run.json").write_text(json.dumps({"run_id": "new", "state": "attention"}))
    (data / "daily/last_run.json").write_text(json.dumps({"run_id": "new", "today_count": 0, "review_count": 1,
        "report_html": str(data / "daily/2026-12-06.html"), "failed": ["LLM 판정"]}))
    (data / "daily/2026-12-06.html").write_text("<!doctype html><p>report</p>")
    folder = data / "letters/test-000"
    (folder / "attachments").mkdir(parents=True)
    (folder / "letter_sme.md").write_text("공문 초안")
    (folder / "attachments/근거.pdf").write_bytes(b"%PDF-fixture")
    (folder / "evidence.json").write_text('{"internal":"not public"}')
    return data


def test_dashboard_uses_current_priority_and_excludes_outside_scope_without_writing(data_dir):
    paths = [data_dir / "cases.db", data_dir / "findings_g2b.json"]
    before = {p: hashlib.sha256(p.read_bytes()).digest() for p in paths}
    result = dashboard.build_snapshot(data_dir, with_scheduler=False)
    assert result["counts"] == {"notices": 3, "in_scope": 1, "undecidable": 1, "queue": 1,
                                 "recommended": 0, "review": 1, "reference": 0, "excluded": 1,
                                 "monitoring": 0, "closed": 0}
    assert [r["nid"] for r in result["cases"]] == ["test-000"]
    assert "예외 사유" in result["cases"][0]["missing"][0]
    assert result["run"]["last_result_is_current"]
    assert result["run"]["result"]["failed"] == ["LLM 판정"]
    assert result["run"]["report_url"] == "/files/daily/2026-12-06.html"
    assert {p: hashlib.sha256(p.read_bytes()).digest() for p in paths} == before
    with dashboard.ReadStore(data_dir / "cases.db") as store:
        with pytest.raises(__import__("sqlite3").OperationalError, match="readonly"):
            store.db.execute("DELETE FROM cases")


@pytest.mark.parametrize("state", ["running", "failed", "interrupted"])
@pytest.mark.parametrize("run_id", ["new", "different"])
def test_old_report_never_becomes_current_result(data_dir, state, run_id):
    (data_dir / "daily/current_run.json").write_text(json.dumps({"run_id": run_id, "state": state}))
    result = dashboard.build_snapshot(data_dir, with_scheduler=False)
    assert not result["run"]["last_result_is_current"]
    assert result["run"]["result"] is None
    assert result["run"]["report_url"] is None
    assert len(result["reports"]) == 1  # 지난 보고 목록에만 남긴다.


def test_missing_data_is_empty_and_does_not_create_database(tmp_path):
    data = tmp_path / "absent"
    result = dashboard.build_snapshot(data, with_scheduler=False)
    assert result["counts"]["notices"] == 0
    assert result["run"]["state"] == "idle"
    assert not data.exists()


def test_invalid_data_is_an_error_instead_of_zero_counts(data_dir):
    (data_dir / "findings_g2b.json").write_text("{")
    with pytest.raises(ValueError):
        dashboard.build_snapshot(data_dir, with_scheduler=False)


def test_detail_lists_only_review_files_and_rejects_excluded_case(data_dir):
    app = dashboard.Dashboard(data_dir, with_scheduler=False)
    detail = app.detail("test-000")
    assert {d["name"] for d in detail["documents"]} == {"letter_sme.md", "attachments/근거.pdf"}
    assert detail["history"]
    for nid in ("outside-000", "../cases.db", "unknown-000"):
        with pytest.raises(FileNotFoundError):
            app.detail(nid)


@pytest.mark.parametrize("path", ["../.env", "cases.db", "daily/last_run.json", "letters/test-000/evidence.json",
                                  "letters/test-000/../../cases.db", "letters/test-000/attachments/attack.html",
                                  "letters/test-000/attachments/a\\b.pdf", "daily/2026-12-06.html\0"])
def test_file_allowlist_blocks_internal_files_and_traversal(data_dir, path):
    with pytest.raises((FileNotFoundError, ValueError)):
        dashboard.allowed_file(data_dir, path)


def test_symlinks_cannot_expose_files_even_inside_data_directory(data_dir):
    folder = data_dir / "letters/test-000"
    (folder / "review.md").symlink_to(data_dir / "cases.db")
    with pytest.raises(FileNotFoundError):
        dashboard.allowed_file(data_dir, "letters/test-000/review.md")
    secret = data_dir.parent / "private.pdf"
    secret.write_bytes(b"secret")
    (folder / "attachments/private.pdf").symlink_to(secret)
    with pytest.raises(FileNotFoundError):
        dashboard.allowed_file(data_dir, "letters/test-000/attachments/private.pdf")


@pytest.fixture
def server(data_dir):
    server = dashboard.Server(("127.0.0.1", 0), dashboard.Dashboard(data_dir, with_scheduler=False))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server
    server.shutdown()
    server.server_close()
    thread.join(timeout=3)


def request(server, path, *, method="GET", headers=None, body=None):
    connection = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
    try:
        connection.request(method, path, headers=headers or {}, body=body)
        response = connection.getresponse()
        return response.status, dict(response.getheaders()), response.read()
    finally:
        connection.close()


def test_http_serves_ui_api_and_documents_but_rejects_writes_and_remote_origins(server):
    status, headers, body = request(server, "/")
    assert status == 200 and b'<html lang="ko">' in body
    assert "frame-ancestors 'none'" in headers["Content-Security-Policy"]
    assert request(server, "/app.js")[0] == 200
    assert request(server, "/api/dashboard")[0] == 200
    assert request(server, "/files/letters/test-000/letter_sme.md")[2].decode() == "공문 초안"
    assert request(server, "/files/daily/2026-12-06.html")[0] == 200
    status, headers, body = request(server, "/files/letters/test-000/attachments/")
    assert status == 200 and "근거.pdf" in body.decode()
    assert "evidence.json" not in body.decode()
    assert "default-src 'none'" in headers["Content-Security-Policy"]
    assert "sandbox" not in headers["Content-Security-Policy"]  # 일일 보고의 공문 다운로드를 허용한다.
    assert request(server, "/api/dashboard", method="POST")[0] == 403
    assert request(server, "/api/dashboard", headers={"Host": "evil.example"})[0] == 403
    assert request(server, "/api/dashboard", headers={"Origin": "https://evil.example"})[0] == 403
    assert request(server, "/", headers={"Sec-Fetch-Site": "cross-site"})[0] == 403
    assert request(server, "/", headers={"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate",
                                         "Sec-Fetch-Dest": "document", "Sec-Fetch-User": "?1"})[0] == 200
    assert request(server, "/files/%2e%2e/.env")[0] == 404
    assert request(server, "/files/cases.db")[0] == 404
    assert request(server, "/api/cases/outside-000")[0] == 404
    assert request(server, "/", method="HEAD")[2] == b""


def test_http_returns_503_when_operating_file_is_temporarily_invalid(server, data_dir):
    (data_dir / "findings_g2b.json").write_text("broken")
    status, _, body = request(server, "/api/dashboard")
    assert status == 503
    assert "error" in json.loads(body)


def test_sent_case_remains_visible_after_requirement_is_removed(data_dir):
    with cases.Store(data_dir / "cases.db") as store:
        # 실제 송부 없이, 정정 확인 이후의 저장 상태를 재현한다.
        store.db.execute("UPDATE cases SET status='확인중', scope_kind='requirement_conflict', last_verdict='정정 추정' WHERE nid='test-000'")
        store.db.commit()
    (data_dir / "findings_g2b.json").write_text(json.dumps({"test-000": {"grade": "-"}}))
    result = dashboard.build_snapshot(data_dir, with_scheduler=False)
    assert result["counts"]["monitoring"] == 1
    assert result["counts"]["queue"] == 0
    assert result["monitoring"][0]["nid"] == "test-000"


@pytest.fixture
def draft_env(data_dir, monkeypatch):
    from g2b import cli, config, letter, send

    for name, value in {"OUT": data_dir / "letters", "RAW": data_dir / "raw", "DETAIL": data_dir / "detail",
                        "NOTICES": data_dir / "notices.jsonl"}.items():
        monkeypatch.setattr(letter, name, value)
    monkeypatch.setattr(config, "load", lambda *a, **kw: config.Config())
    monkeypatch.setattr(cli, "_docs_from_cache", lambda *a, **kw: [("규격서.txt", "책상 구매 규격과 계약 조건입니다.")])
    monkeypatch.setattr(send, "deliver", lambda *a, **kw: pytest.fail("대시보드는 외부 발송을 호출하면 안 됨"))


def action_request(server, action, *, detail=None, headers=None, **fields):
    detail = detail or json.loads(request(server, "/api/cases/test-000")[2])
    payload = {"action": action, "revision": detail["revision"], **fields}
    auth = {"Origin": f"http://127.0.0.1:{server.server_port}", "X-G2B-CSRF": detail["csrf_token"],
            "Content-Type": "application/json", **(headers or {})}
    status, _, body = request(server, "/api/cases/test-000/actions", method="POST", headers=auth,
                              body=json.dumps(payload).encode())
    return status, json.loads(body)


def test_http_human_workflow_and_correction_tracking(server, data_dir, draft_env):
    assert action_request(server, "hold", reason="예외 사유 확인")[0] == 200
    detail = json.loads(request(server, "/api/cases/test-000")[2])
    assert detail["held"] and "unhold" in detail["actions"]
    assert action_request(server, "unhold")[0] == 200
    assert action_request(server, "approve", confirmed=True, reason="적용 대상과 근거 검토")[0] == 200
    with dashboard.ReadStore(data_dir / "cases.db") as store:
        approved = store.get("test-000")
        assert approved["status"] == "승인" and approved["letter_sha"]
        assert approved["scope_kind"] == "missing_requirement"
    assert (data_dir / "letters/test-000/letter_sme.docx").exists()
    assert action_request(server, "sent", confirmed=True, via="문서24", reason="시험 사건의 송부 기록")[0] == 200
    assert action_request(server, "filed", via="문서24", reference="접수-123")[0] == 200
    assert action_request(server, "reply", reason="기관에서 검토 중이라는 회신", reference="회신-456")[0] == 200
    snapshot = json.loads(request(server, "/api/dashboard")[2])
    assert snapshot["counts"]["queue"] == 0
    assert snapshot["counts"]["monitoring"] == 1
    assert snapshot["monitoring"][0]["reply_count"] == 1
    assert "접수-123" in " ".join(snapshot["monitoring"][0]["filed"])


@pytest.mark.parametrize("headers", [{"Origin": "https://other.example"}, {"Origin": ""},
                                    {"X-G2B-CSRF": "wrong"}, {"X-G2B-CSRF": ""},
                                    {"Sec-Fetch-Site": "cross-site"}])
def test_mutations_require_same_origin_and_csrf(server, data_dir, headers):
    assert action_request(server, "hold", headers=headers)[0] == 403
    with dashboard.ReadStore(data_dir / "cases.db") as store:
        assert not store.get("test-000")["held"]


def test_reject_requires_reason_and_leaves_audit_history(server, data_dir):
    assert action_request(server, "reject", reason="  ")[0] == 400
    assert action_request(server, "reject", reason="적용 대상이 아님을 원문에서 확인")[0] == 200
    detail = json.loads(request(server, "/api/cases/test-000")[2])
    assert detail["status"] == "기각" and not detail["actions"]
    assert detail["history"][-1]["action"] == "기각"
    assert action_request(server, "approve", confirmed=True)[0] == 409


@pytest.mark.parametrize("change", ["history", "finding", "document"])
def test_changed_evidence_or_state_requires_review_again(server, data_dir, change):
    detail = json.loads(request(server, "/api/cases/test-000")[2])
    if change == "history":
        with cases.Store(data_dir / "cases.db") as store:
            store.note_event("test-000", "별도 검토", actor="tester")
    elif change == "finding":
        path = data_dir / "findings_g2b.json"
        findings = json.loads(path.read_text())
        findings["test-000"]["evidence_hash"] = "new-evidence"
        path.write_text(json.dumps(findings))
    else:
        (data_dir / "letters/test-000/letter_sme.md").write_text("변경된 공문")
    status, body = action_request(server, "hold", detail=detail)
    assert status == 409 and "다시 확인" in body["error"]


def test_duplicate_submission_writes_one_event(server, data_dir):
    detail = json.loads(request(server, "/api/cases/test-000")[2])
    assert action_request(server, "hold", detail=detail, reason="확인 중")[0] == 200
    assert action_request(server, "hold", detail=detail, reason="확인 중")[0] == 409
    with dashboard.ReadStore(data_dir / "cases.db") as store:
        assert sum(h["action"] == "보류" for h in store.history("test-000")) == 1


def test_concurrent_requests_do_not_overwrite_each_other(data_dir):
    from concurrent.futures import ThreadPoolExecutor
    from g2b.dashboard_actions import ActionError

    app = dashboard.Dashboard(data_dir, with_scheduler=False)
    payload = {"action": "hold", "revision": app.detail("test-000")["revision"]}
    def hold():
        try:
            app.act("test-000", payload)
            return 200
        except ActionError as exc:
            return exc.status
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(lambda _: hold(), range(2))) == [200, 409]


def test_running_pipeline_blocks_actions(server, data_dir):
    from g2b import pipeline

    with pipeline.run_lock(data_dir / "run.lock"):
        assert action_request(server, "hold")[0] == 409


def test_failed_approval_rolls_back_all_database_changes(server, data_dir, draft_env, monkeypatch):
    from g2b import review

    def fail(store, nid, **kw):
        store.next_docno_seq(2099)
        store.set(nid, docno="must-not-persist")
        store.approve(nid, reviewer="test")
        raise cases.TransitionError("초안 실패")
    monkeypatch.setattr(review, "approve", fail)
    assert action_request(server, "approve", confirmed=True)[0] == 409
    with dashboard.ReadStore(data_dir / "cases.db") as store:
        c = store.get("test-000")
        assert c["status"] == "검토대기" and not c["docno"]
        assert not store.db.execute("SELECT * FROM docno_seq").fetchall()
        assert not any(h["action"] == "승인" for h in store.history("test-000"))


def test_failed_approval_restores_regenerated_letters(server, data_dir, draft_env, monkeypatch):
    """승인 중 공문을 다시 만든 뒤 실패하면 DB 와 함께 공문 파일도 승인 전 내용으로 돌아간다."""
    from g2b import review

    folder = data_dir / "letters/test-000"
    before = {p.name: p.read_bytes() for p in folder.iterdir() if p.is_file()}

    def fail(store, nid, **kw):
        (folder / "letter_sme.md").write_text("문서번호가 매겨진 새 공문")
        (folder / "extra.md").write_text("새로 생긴 파일")
        raise cases.TransitionError("승인 기록 실패")
    monkeypatch.setattr(review, "approve", fail)
    assert action_request(server, "approve", confirmed=True)[0] == 409
    assert {p.name: p.read_bytes() for p in folder.iterdir() if p.is_file()} == before
    assert not list(data_dir.glob(".approve-backup-*"))


def test_confirmation_and_approved_document_hash_are_required(server, data_dir, draft_env):
    assert action_request(server, "approve")[0] == 400
    assert action_request(server, "approve", confirmed="true")[0] == 400
    assert action_request(server, "sent", confirmed=True, via="문서24")[0] == 409
    assert action_request(server, "approve", confirmed=True)[0] == 200
    assert action_request(server, "sent", confirmed=True)[0] == 400
    assert action_request(server, "sent", via="문서24")[0] == 400
    (data_dir / "letters/test-000/letter_agency.md").write_text("승인 후 변경")
    assert action_request(server, "sent", confirmed=True, via="문서24")[0] == 409


def test_read_only_mode_disables_actions(data_dir):
    from g2b.dashboard_actions import ActionError

    app = dashboard.Dashboard(data_dir, with_scheduler=False, read_only=True)
    detail = app.detail("test-000")
    assert detail["read_only"] and not detail["actions"]
    with pytest.raises(ActionError) as exc:
        app.act("test-000", {"action": "hold", "revision": detail["revision"]})
    assert exc.value.status == 403


@pytest.mark.parametrize("filename", ["letter_sme.md", "letter_pps.docx"])
def test_every_approved_letter_is_bound_to_manual_send(server, data_dir, draft_env, filename):
    assert action_request(server, "approve", confirmed=True)[0] == 200
    (data_dir / "letters/test-000" / filename).write_bytes(b"changed after approval")
    assert action_request(server, "sent", confirmed=True, via="문서24")[0] == 409


def test_prespec_opinion_can_be_recorded_without_agency_letter(server, data_dir, draft_env):
    with cases.Store(data_dir / "cases.db") as store:
        store.set("test-000", kind="사전규격 의견")
    (data_dir / "letters/test-000/opinion.txt").write_text("직접생산 관련 의견 초안")
    assert action_request(server, "approve", confirmed=True)[0] == 200
    assert action_request(server, "sent", confirmed=True, via="나라장터 사전규격 의견")[0] == 200


def test_cli_approved_prespec_case_can_be_recorded_as_sent(server, data_dir, draft_env):
    """CLI(review)로 승인한 사전규격 의견도 승인 문서 해시가 남아 대시보드에서 송부 기록을 남길 수 있고,
    승인 뒤 의견을 고치면 거부된다."""
    from g2b import review

    with cases.Store(data_dir / "cases.db") as store:
        store.set("test-000", kind="사전규격 의견")
    (data_dir / "letters/test-000/opinion.txt").write_text("직접생산 관련 의견 초안")
    with cases.Store(data_dir / "cases.db") as store:
        findings = json.loads((data_dir / "findings_g2b.json").read_text())
        review.approve(store, "test-000", reviewer="tester", reason="CLI 승인", findings=findings)
        assert any(h["action"] == "승인 문서 확인" for h in store.history("test-000"))
    (data_dir / "letters/test-000/opinion.txt").write_text("승인 뒤 고친 의견")
    assert action_request(server, "sent", confirmed=True, via="나라장터 사전규격 의견")[0] == 409
    (data_dir / "letters/test-000/opinion.txt").write_text("직접생산 관련 의견 초안")
    assert action_request(server, "sent", confirmed=True, via="나라장터 사전규격 의견")[0] == 200
