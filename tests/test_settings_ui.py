"""設定画面は「目標」と「Bカウントのめやす」が主役（オーナー指示 2026-12-31）。"""
import json
import os
import re
import shutil
import subprocess

import pytest

INDEX = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "templates", "index.html")


def _html():
    return open(INDEX, encoding="utf-8").read()


def _fn(name):
    return re.search(r"function " + name + r"\(.*?\n\}", _html(), re.S).group(0)


def test_order_and_folds():
    html = _html()
    ids = ["profile-summary-card", "b-guide", "copymeal-card", "account-card", "link-card", "feedback-card"]
    pos = [html.index(f'id="{i}"') for i in ids]
    assert pos == sorted(pos)
    for i in ids[2:]:
        assert re.search(rf'<div class="setting-card set-fold" id="{i}">\s*<details>\s*<summary>', html), i


def test_every_guide_to_account_opens_the_fold():
    """お知らせ・合言葉の画面・申し込みから案内したとき、畳んだままにしない。"""
    html = _html()
    assert html.count("openSettingFold('account-card')") == 4
    assert "getElementById('account-card');" not in html
    assert "d.open = true" in _fn("openSettingFold")


@pytest.mark.skipif(not shutil.which("node"), reason="node が無い")
def test_goal_today_text():
    js = "const fmtCount=n=>String(n);" + _fn("goalTodayText") + """
const m={min:7,max:8}, c={min:0,max:6}, u={min:8,max:Infinity};
console.log(JSON.stringify([[null,1],[m,null],[m,undefined],[m,3],[m,8],[c,7.5],[u,5],[u,9]].map(a=>goalTodayText(...a))));"""
    r = json.loads(subprocess.run(["node", "-e", js], capture_output=True, text=True, check=True).stdout)
    assert [x["over"] for x in r] == [False] * 5 + [True, False, False]
    assert "性別と目標を選ぶ" in r[0]["text"] and "まだ記録がありません" in r[1]["text"] and r[2]["text"] == ""
    assert [x["text"] for x in r[3:]] == [
        "今日は B3：あとB5までOK", "今日は B8：目標ぴったりです", "今日は B7.5：B1.5 食べ過ぎです",
        "今日は B5：目標まで あとB3", "今日は B9：目標達成です"]
