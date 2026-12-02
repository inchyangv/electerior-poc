"""D-4: 라벨 파일 형식과 채점 로직. 원문 데이터가 있으면 핵심 사례를 실제로 재판정한다."""
from pathlib import Path

import pytest

from g2b import evalset

DOC = evalset.load_labels()
LABELS = DOC["labels"]
GRADES = set("ATMPBC-")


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


@pytest.mark.skipif(not (evalset.DATA / "raw" / KEY[0]).is_dir(), reason="수집 데이터 없음")
@pytest.mark.parametrize("nid", KEY)
def test_regression_on_collected_notices(nid):
    lab = next(lab for lab in LABELS if lab["id"] == nid)
    assert evalset.grade_notice(nid)["grade"] in lab["accept"]
