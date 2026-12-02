import json
from datetime import date
from types import SimpleNamespace

import pytest

from g2b import automation, ops, pipeline


def test_progress_distinguishes_current_run_from_same_day_old_result(tmp_path):
    data = tmp_path / "data"
    daily = data / "daily"
    daily.mkdir(parents=True)
    (daily / "last_run.json").write_text(json.dumps({"run_id": "old", "report_html": "old.html"}))
    with pipeline.run_lock(data / "run.lock"), automation.track(daily / "current_run.json", SimpleNamespace()) as progress:
        def collecting():
            state = automation.status(data=data, with_scheduler=False)
            assert state["running"] and state["current"]["phase"] == "수집"
            assert not state["last_result_is_current"]
            return {"new": 3}
        pipeline.run_step("수집", collecting)
        result = {"run_id": automation.run_id(), "failed": [], "report_html": "new.html", "today_count": 2}
        (daily / "last_run.json").write_text(json.dumps(result))
        progress.complete(result)
    state = automation.status(data=data, with_scheduler=False)
    assert state["state"] == "completed" and state["last_result_is_current"]
    assert state["current"]["steps"][0]["status"] == "성공"


def test_crash_and_killed_process_do_not_reuse_old_success(tmp_path):
    daily = tmp_path / "daily"
    daily.mkdir()
    (daily / "last_run.json").write_text(json.dumps({"run_id": "previous", "report_html": "old.html", "open_report": True}))
    with pytest.raises(RuntimeError):
        with automation.track(daily / "current_run.json", SimpleNamespace()):
            raise RuntimeError("실행 중 오류")
    state = automation.status(data=tmp_path, with_scheduler=False)
    assert state["state"] == "failed" and not state["last_result_is_current"]
    title, message, report = automation.notification(daily / "last_run.json", state["current"]["run_id"], 1)
    assert "실패" in title and "이번 실행" in message and report == ""
    current = state["current"]
    current["state"] = "running"
    (daily / "current_run.json").write_text(json.dumps(current))
    assert automation.status(data=tmp_path, with_scheduler=False)["state"] == "interrupted"


def test_partial_failure_and_collect_alert_are_visible(tmp_path):
    for issue in ({"failed": ["탐지"]}, {"collect_alerts": ["수집 실패율 초과"]}):
        with automation.track(tmp_path / "current.json", SimpleNamespace()) as progress:
            progress.complete(issue)
        assert json.loads((tmp_path / "current.json").read_text())["state"] == "attention"


def test_start_does_not_restart_an_active_job(tmp_path, monkeypatch):
    monkeypatch.setattr(automation, "ROOT", tmp_path)
    (tmp_path / "data").mkdir()
    monkeypatch.setattr(automation, "scheduler", lambda: pytest.fail("실행 중인 작업을 다시 시작하려고 함"))
    with pipeline.run_lock(tmp_path / "data/run.lock"):
        assert automation.start()["result"] == "already_running"


def test_start_requires_matching_project_and_never_uses_kill_flag(tmp_path, monkeypatch):
    monkeypatch.setattr(automation, "ROOT", tmp_path)
    monkeypatch.setattr(automation, "scheduler", lambda: {"registered": True, "project_matches": False})
    with pytest.raises(RuntimeError, match="등록되지"):
        automation.start()
    monkeypatch.setattr(automation, "scheduler", lambda: {"registered": True, "project_matches": True, "running": False})
    calls = []
    monkeypatch.setattr(automation.subprocess, "run", lambda command, **kw:
                        calls.append(command) or SimpleNamespace(returncode=0, stdout="123", stderr=""))
    assert automation.start()["result"] == "started"
    assert calls[0][:3] == ["launchctl", "kickstart", "-p"] and "-k" not in calls[0]


def test_catchup_after_computer_has_been_off():
    state = {"collect": {"last_complete": "2026-12-01"}}
    assert ops.collect_window(state, 1, 7, date(2026, 12, 4)) == 3
    assert ops.collect_window(state, 1, 7, date(2026, 12, 20)) == 7
    assert ops.collect_window(state, 14, 7, date(2026, 12, 20)) == 14


def test_notifications_match_run_and_skip_duplicate_job(tmp_path):
    path = tmp_path / "last.json"
    path.write_text(json.dumps({"run_id": "current", "today_count": 2, "review_count": 3,
                               "report_html": "current.html", "open_report": True}))
    title, message, report = automation.notification(path, "current", 0)
    assert "실패" not in title and "추천 2건 · 검토 3건" in message and report == "current.html"
    assert automation.notification(path, "other", 75)[2] == ""
    assert "진행 중" in automation.notification(path, "other", 75)[1]


def test_launchd_startup_does_not_show_previous_run_as_completed(tmp_path, monkeypatch):
    daily = tmp_path / "daily"
    daily.mkdir()
    (daily / "current_run.json").write_text(json.dumps({"run_id": "old", "state": "completed", "phase": "완료"}))
    (daily / "last_run.json").write_text(json.dumps({"run_id": "old"}))
    monkeypatch.setattr(automation, "scheduler", lambda: {"running": True, "project_matches": True})
    result = automation.status(data=tmp_path)
    assert result["running"] and result["state"] == "running" and not result["last_result_is_current"]
    assert result["phase"] == "실행기 시작·마무리"
