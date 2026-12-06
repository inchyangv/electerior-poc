"""D-4: 라벨 파일 형식과 채점 로직. 원문 데이터가 있으면 핵심 사례를 실제로 재판정한다."""
from pathlib import Path

import pytest

from g2b import evalset

DOC = evalset.load_labels()
LABELS = DOC["labels"]
GRADES = set("ATSMPBC-")


def test_labels_well_formed():
    ids = [lab["id"] for lab in LABELS]
    assert len(ids) == len(set(ids)) >= 25
    for lab in LABELS:
        assert lab["expect"] in GRADES and set(lab["accept"]) <= GRADES and lab["expect"] in lab["accept"]
        assert lab["evidence"] and lab["category"]
    by = {lab["id"]: lab["expect"] for lab in LABELS}
    assert by["R26BK01744198-000"] == "A" and by["R26BK01863166-000"] == "T"
    assert sum(lab["category"].startswith("오탐") for lab in LABELS) >= 8


def test_score_counts():
    labels = [{"id": "a", "expect": "A", "accept": ["A"], "category": "x"},
              {"id": "b", "expect": "-", "accept": ["-", "C"], "category": "x"},
              {"id": "c", "expect": "M", "accept": ["M"], "category": "x"},
              {"id": "d", "expect": "T", "accept": ["T"], "category": "x"}]
    s = evalset.score(labels, {"a": "A", "b": "A", "c": "-", "d": "C"})
    assert s["공문대상(A·T)"] == {"tp": 1, "fp": 1, "fn": 1, "precision": 0.5, "recall": 0.5}
    assert s["M"]["recall"] == 0.0 and s["M"]["precision"] is None
    assert s["등급일치"]["맞음"] == 1 and len(s["불일치"]) == 3


KEY = ["R26BK01863166-000", "R26BK01861344-000", "R26BK01843814-000", "R26BK01830157-000", "R26BK01724745-000"]


@pytest.mark.parametrize("nid", KEY)
def test_regression_on_collected_notices(nid):
    if not (evalset.DATA / "raw" / nid).is_dir():
        pytest.skip("이 공고의 수집 데이터 없음")
    lab = next(lab for lab in LABELS if lab["id"] == nid)
    assert evalset.grade_notice(nid)["grade"] in lab["accept"]


def test_splits_scored_separately():
    labels = [{"id": "a", "expect": "A", "accept": ["A"], "category": "x", "split": "dev"},
              {"id": "b", "expect": "-", "accept": ["-"], "category": "x", "split": "holdout_a"},
              {"id": "c", "expect": "T", "accept": ["T"], "category": "x", "split": "holdout_b"}]
    res = evalset.score_splits(labels, {"a": "A", "b": "A", "c": "T"}, conf={"a": "high", "b": "low", "c": "high"})
    assert set(res) >= {"all", "dev", "holdout", "holdout_a", "holdout_b"}
    assert res["holdout"]["공문대상(A·T)"]["precision"] == 0.5
    assert res["holdout"]["자동발송(A·T+공공+high)"]["precision"] == 1.0
    assert res["dev"]["공문대상(A·T)"]["tp"] == 1


def test_llm_eval_metrics(tmp_path, monkeypatch):
    from g2b import llm_judge
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setattr(llm_judge, "_claude_bin", lambda: None)
    labels = [{"id": "a", "expect": "A", "accept": ["A"], "category": "x", "split": "dev"},
              {"id": "b", "expect": "-", "accept": ["-"], "category": "오탐: x", "split": "day1"},
              {"id": "c", "expect": "S", "accept": ["S"], "category": "x", "split": "dev"},
              {"id": "d", "expect": "-", "accept": ["-"], "category": "x", "split": "dev"}]
    rows = {"a": {"grade": "A"}, "b": {"grade": "A"}, "c": {"grade": "-"}, "d": {"grade": "-"}}
    assert evalset.llm_eval(labels, rows, tmp_path / "r.json")["status"] == "미적용"
    assert [l["id"] for l in evalset.llm_select(labels, rows)] == ["a", "b", "c"]
    answers = {"a": {"ok": True, "verdict": "위반 가능성 높음", "confidence": "high", "seconds": 3},
               "b": {"ok": True, "verdict": "위반 가능성 낮음", "confidence": "high", "seconds": 5},
               "c": None}
    monkeypatch.setattr(llm_judge, "available", lambda: True)
    monkeypatch.setattr(llm_judge, "judge", lambda nid, v, docs, use_cache=True: answers[nid])
    monkeypatch.setattr(evalset, "read_docs", lambda folder: ([], {}))
    r = evalset.llm_eval(labels, rows, tmp_path / "r.json")
    assert (r["llm"]["tp"], r["llm"]["fp"], r["llm"]["fn"]) == (1, 0, 1)
    assert (r["rule_ATS"]["tp"], r["rule_ATS"]["fp"]) == (1, 1)
    assert (r["rule_ATS_and_llm"]["tp"], r["rule_ATS_and_llm"]["fp"]) == (1, 0)
    assert r["failed"] == ["c"] and r["seconds_mean"] == 4.0


def test_every_label_has_split():
    assert {lab["split"] for lab in LABELS} <= {"dev", "holdout_a", "holdout_b", "holdout2", "day1", "week", "recall", "fresh", "blind1202", "blind1204", "blind1206"}


def test_recall_labels_have_half_and_stratum():
    rec = [lab for lab in LABELS if lab["split"] == "recall"]
    assert rec and all(lab["half"] == evalset.recall_half(lab["id"]) and lab["stratum"] in ("A", "B", "C") for lab in rec)
    assert len({lab["id"] for lab in LABELS}) == len(LABELS)  # 다른 split 과 겹치지 않음
    a = [lab for lab in rec if evalset.in_split(lab, "recall_a")]
    b = [lab for lab in rec if evalset.in_split(lab, "recall_b")]
    assert len(a) + len(b) == len(rec) and a and b
