"""毎食のアドバイスをやめ、上に「次の食事のひとこと」を2〜3行（オーナー指示 2026-12-31）。

AIは呼ばず、今日の合計と目標から作る。結果カードには result.advice を出さない。
"""
import json
import os
import re
import shutil
import subprocess

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HTML = open(os.path.join(ROOT, "templates", "index.html"), encoding="utf-8").read()


def _fn(name):
    m = re.search(r"function %s\(.*?\n\}\n" % re.escape(name), HTML, re.S)
    assert m, name
    return m.group(0)


def _lines(cases):
    if not shutil.which("node"):
        pytest.skip("node が無い")
    one = re.search(r"function _fmtTip\(n\) \{[^\n]*\}\n", HTML).group(0)
    src = one + _fn("nextMealSlot") + _fn("nextMealTipLines")
    js = src + "\nconsole.log(JSON.stringify(%s.map(c => nextMealTipLines(c))));" % json.dumps(cases)
    out = subprocess.run(["node", "-e", js], capture_output=True, text=True, timeout=20)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


B = {"min": 7, "max": 8}
PT = {"min": 73, "max": 97}


def _c(**k):
    base = {"net": 1.5, "protein": 8, "veg": 10, "recordCount": 1, "tgt": B, "pt": PT, "vegTarget": 350, "hour": 9}
    base.update(k)
    return base


def test_tip_is_at_most_three_lines_and_about_next_meal():
    morning, noon, over, done, empty = _lines([
        _c(),
        _c(net=6.5, protein=61, veg=20, hour=13),
        _c(net=9, hour=19),
        _c(net=7.5, protein=80, veg=360, hour=20),
        _c(recordCount=0),
    ])
    assert len(morning) == 3 and morning[0] == "昼と夜は1食B3まで。主食＋主菜でOK"
    assert noon == ["夜ごはんはBあと1.5回まで。主食＋主菜でOK", "タンパク質あと12g（ゆで卵・ヨーグルト）", "野菜あと330g（サラダ＋野菜のおかず）"]
    assert "オーバー" in over[0] and "主食なし" in over[0]
    assert done == ["目標達成！このあとはBあと0.5回まで"]
    assert empty == []
    for ls in (morning, noon, over):
        assert 1 <= len(ls) <= 3
        assert all(len(t) <= 24 for t in ls), ls


def test_no_target_still_gives_nutrient_tips():
    (ls,) = _lines([_c(tgt=None, protein=10, veg=360, hour=12)])
    assert ls == ["タンパク質あと63g（肉・魚を多めに）"]


def test_unset_targets_are_not_called_achieved():
    no_pt, no_tgt = _lines([_c(pt=None, protein=0, net=7.5, veg=360, hour=19), _c(tgt=None, protein=80, veg=360)])
    assert not any("達成" in t or "そろって" in t for t in no_pt + no_tgt)
    assert no_pt == ["夜ごはんはBあと0.5回。主食は少なめに"]
    assert no_tgt == ["設定で性別・目標・体重を入れると目安が出ます"]


def test_tip_hidden_on_other_tabs_and_refreshed_by_time():
    assert "header.compact #next-meal-tip { display: none; }" in HTML
    assert "document.addEventListener('visibilitychange', _nmtOnVisible);" in HTML
    assert "setInterval(refreshNextMealTip, 60000)" in HTML


def test_per_meal_advice_is_not_shown():
    assert "esc(item.result.advice)" not in HTML
    assert 'id="next-meal-tip"' in HTML and "renderNextMealTip(net, proteinTotal, vegTotal" in HTML


def test_no_late_const():
    assert "const _fmtTip" not in HTML
