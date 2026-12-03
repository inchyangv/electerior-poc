"""병렬 수집(--workers): 작업 분할, 요약 합산, 파일 잠금, 파이프라인 연결. 나라장터에 접속하지 않는다."""
import json
import multiprocessing as mp

import pytest

from g2b import browser


def test_shard_is_stable_and_covers_all():
    ids = [f"R26BK0{n:07d}-000" for n in range(2000)]
    for n in (2, 3, 4):
        groups = [[i for i in ids if browser.shard_of(i, n) == k] for k in range(n)]
        assert sum(map(len, groups)) == len(ids)
        assert all(len(g) > len(ids) / n * 0.8 for g in groups)  # 한쪽으로 몰리지 않음
    assert browser.shard_of("R26BK01864924-001", 3) == browser.shard_of("R26BK01864924-001", 3)


@pytest.mark.parametrize("bad", ["", "3/3", "1", "-1/2", "a/b"])
def test_parse_shard_rejects(bad):
    with pytest.raises(ValueError):
        browser.parse_shard(bad)


def test_parse_shard_ok():
    assert browser.parse_shard("2/4") == (2, 4)


def test_merge_summaries():
    a = {"searched": 100, "candidates": 95, "skipped_cancel": 5, "new": 30, "failed": 1, "skipped": 2, "pending": 0,
         "attach_state": {"ok": 25, "none": 6}, "kinds": {"일반": 31}, "ids": ["a"], "failed_ids": ["x"],
         "period": ["20261201", "20261203"]}
    b = {"searched": 100, "candidates": 95, "skipped_cancel": 5, "new": 28, "failed": 0, "skipped": 3, "pending": 4,
         "attach_state": {"ok": 28}, "kinds": {"일반": 27, "연계": 1}, "ids": ["b"], "failed_ids": [],
         "budget_hit": True, "note": "상한"}
    r = browser.merge_summaries([a, b, {"error": "작업자 2 요약 없음(종료 코드 1)"}])
    assert (r["new"], r["failed"], r["skipped"], r["pending"]) == (58, 1, 5, 4)
    assert (r["searched"], r["candidates"], r["skipped_cancel"]) == (100, 95, 5)
    assert r["attach_state"] == {"ok": 53, "none": 6} and r["kinds"] == {"일반": 58, "연계": 1}
    assert r["ids"] == ["a", "b"] and r["budget_hit"] and r["period"] == ["20261201", "20261203"]
    assert r["errors"] == ["작업자 2 요약 없음(종료 코드 1)"] and r["workers"] == 3


def _writer(path, k, n):
    for i in range(n):
        browser.append_notice({"bidNtceNo": f"W{k}", "bidNtceOrd": f"{i:03d}", "pad": "가" * 3000}, path)


def test_append_notice_lines_do_not_interleave(tmp_path):
    path = tmp_path / "notices.jsonl"
    ps = [mp.Process(target=_writer, args=(path, k, 40)) for k in range(4)]
    for p in ps:
        p.start()
    for p in ps:
        p.join()
    lines = path.read_text().splitlines()
    assert len(lines) == 160
    assert all(json.loads(x)["pad"] == "가" * 3000 for x in lines)


def test_inst_cache_save_merges_with_disk(tmp_path):
    path = tmp_path / "inst.json"
    browser._save_inst_cache({"기관A": {"instType": "국가기관"}}, path)
    browser._save_inst_cache({"기관B": {"instType": "지자체"}}, path)  # 다른 작업자가 A 를 모르고 저장
    assert set(json.loads(path.read_text())) == {"기관A", "기관B"}


def test_collect_parallel_single_worker_falls_back(monkeypatch):
    seen = {}
    monkeypatch.setattr(browser, "collect", lambda **kw: seen.update(kw) or {"new": 1})
    assert browser.collect_parallel(1, since_days=1, limit=10) == {"new": 1}
    assert seen["limit"] == 10 and seen["since_days"] == 1
    seen.clear()
    browser.collect_parallel(3, since_days=1, stage="prespec")  # 사전규격은 나누지 않음
    assert seen["stage"] == "prespec"


def test_collect_parallel_spawns_shards(monkeypatch, tmp_path):
    cmds = []

    class FakeProc:
        def __init__(self, cmd, **kw):
            cmds.append(cmd)
            out = cmd[cmd.index("--summary-json") + 1]
            k = int(cmd[cmd.index("--shard") + 1].split("/")[0])
            with open(out, "w") as fh:
                json.dump({"new": k + 1, "searched": 50, "candidates": 48, "ids": [f"id{k}"]}, fh)
            self.stdout = iter([f"작업자 {k} 시작\n"])

        def wait(self, timeout=None):
            return 0

        def poll(self):
            return 0

    monkeypatch.setattr(browser.subprocess, "Popen", FakeProc)
    monkeypatch.setattr(browser.time, "sleep", lambda s: None)
    logs = []
    r = browser.collect_parallel(3, since_days=2, limit=10, max_seconds=600,
                                 log=lambda m, flush=False: logs.append(m))
    assert r["new"] == 6 and r["searched"] == 50 and sorted(r["ids"]) == ["id0", "id1", "id2"]
    assert [c[c.index("--shard") + 1] for c in cmds] == ["0/3", "1/3", "2/3"]
    assert all(c[c.index("--limit") + 1] == "4" for c in cmds)  # 10/3 올림
    assert all("--since" in c and c[c.index("--since") + 1] == "2d" for c in cmds)
    assert any("[w1] 작업자 1 시작" == m for m in logs)


def test_step_collect_uses_parallel_when_configured(monkeypatch, tmp_path):
    from g2b import config as cfgmod
    from g2b import ops, pipeline

    monkeypatch.setattr(ops, "STATE", tmp_path / "run_state.json")
    called = {}

    def fake_parallel(workers, **kw):
        called["workers"] = workers
        called.update(kw)
        return {"new": 3, "failed": 0, "pending": 0, "searched": 3}

    monkeypatch.setattr(browser, "collect_parallel", fake_parallel)
    r = pipeline.step_collect(1, cfgmod.RunCfg(collect_workers=9, time_budget_min=10), None, [])
    assert called["workers"] == browser.MAX_WORKERS and called["limit"] == 1200 and r["new"] == 3


def test_collect_parallel_passes_nids_file(monkeypatch):
    cmds = []

    class FakeProc:
        def __init__(self, cmd, **kw):
            cmds.append(cmd)
            with open(cmd[cmd.index("--summary-json") + 1], "w") as fh:
                json.dump({"new": 1, "not_found": ["X"] if "0/2" in cmd else []}, fh)
            self.stdout = iter([])

        def wait(self, timeout=None):
            return 0

        def poll(self):
            return 0

    monkeypatch.setattr(browser.subprocess, "Popen", FakeProc)
    monkeypatch.setattr(browser.time, "sleep", lambda s: None)
    r = browser.collect_parallel(2, nids=["R26BK01744198-000", "R26BK01864924-001"], months=6,
                                 log=lambda *a, **k: None)
    assert r["new"] == 2 and r["not_found"] == ["X"]
    for c in cmds:
        f = c[c.index("--nids-file") + 1]
        assert open(f).read().split() == ["R26BK01744198-000", "R26BK01864924-001"]
        assert "--since" not in c and c[c.index("--months") + 1] == "6"


def test_collect_nids_validates_and_shards(monkeypatch):
    with pytest.raises(ValueError):
        browser.collect(nids=["../etc"], dry_run=True)

    searched = []

    class FakeG2B:
        def __init__(self, headless=True):
            pass

        def search(self, kw, s, e, limit=100, item_no="", biz_no=""):
            searched.append(biz_no)
            return [{"bizNo": biz_no, "bizOrd": "000"}]

    monkeypatch.setattr(browser, "G2B", FakeG2B)
    monkeypatch.setattr(browser, "_close_quietly", lambda g: None)
    monkeypatch.setattr(browser, "load_seen", lambda path=None: (set(), None))
    ids = [f"R26BK0{n:07d}-000" for n in range(20)]
    r = browser.collect(nids=ids, dry_run=True, shard=(1, 3))
    mine = [i.split("-")[0] for i in ids if browser.shard_of(i, 3) == 1]
    assert searched == mine and r["pending"] == len(mine)


def test_collect_nids_old_order_is_not_replaced_by_latest(monkeypatch, tmp_path):
    class FakeG2B:
        def __init__(self, headless=True):
            pass

        def search(self, kw, s, e, limit=100, item_no="", biz_no=""):
            return [{"bizNo": biz_no, "bizOrd": "001", "bizNm": "변경된 공고", "pbancSrchItm11": "변경공고"}]

        def fetch_notice(self, no, ord_):
            raise AssertionError("최신 차수로 대신 받으면 안 됨")

    monkeypatch.setattr(browser, "G2B", FakeG2B)
    monkeypatch.setattr(browser, "_close_quietly", lambda g: None)
    monkeypatch.setattr(browser, "NOTICES", tmp_path / "notices.jsonl")
    monkeypatch.setattr(browser, "DATA", tmp_path)
    monkeypatch.setattr(browser, "_load_inst_cache", lambda: {})
    r = browser.collect(nids=["R26BK01864495-000"], log=lambda *a, **k: None)
    assert r["new"] == 0 and r["not_found"] == ["R26BK01864495-000"]
    assert r["newer_order"] == {"R26BK01864495-000": "001 변경공고"}
    assert not (tmp_path / "notices.jsonl").exists()
