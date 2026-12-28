"""「今日のB合計」の目標を横棒で出し、多すぎ・少なすぎを赤で知らせる（オーナー指示 2026-12-27）。

- B・タンパク質・野菜の3本の横棒（#gm-b / #gm-protein / #gm-veg）。
- 多すぎ：B は目標の上限を超えたら、タンパク質は上限の1.5倍を超えたら。野菜は多すぎを出さない。
- 少なすぎ：目標（下限）の6割未満。朝のうちに赤が出ないよう、今日なら20時以降・過去の日だけで判定する。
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
    assert m, f"{name} が見つかりません"
    return m.group(0)


def _alerts(cases):
    if not shutil.which("node"):
        pytest.skip("node が無い")
    src = "\n".join(_fn(n) for n in ("GOAL_UNDER_RATIO", "PROTEIN_OVER_RATIO", "goalAlertKind"))
    js = src + "\nconst cases = %s;\nconsole.log(JSON.stringify(cases.map(c => goalAlertKind(...c))));" % json.dumps(cases)
    out = subprocess.run(["node", "-e", js], capture_output=True, text=True, timeout=20)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def test_meters_are_in_header():
    for i in ("gm-b", "gm-protein", "gm-veg"):
        assert f'id="{i}"' in HTML
    assert 'class="gm-track"' in HTML and "renderGoalMeters(net, proteinTotal, vegTotal" in HTML
    # 以前の文字だけの行（protein-bar / veg-bar）は置き換えた
    assert 'id="protein-bar"' not in HTML and 'id="veg-bar"' not in HTML


def test_alert_rules():
    b = {"min": 7, "max": 8}
    cut = {"min": 0, "max": 6}
    p = {"min": 77, "max": 102}
    v = {"min": 350}
    cases = [
        ["b", 8, b, False],        # 上限ちょうどは問題なし
        ["b", 8.5, b, False],      # 上限超え → 多すぎ（時間に関係なく）
        ["b", 3.5, b, False],      # 日中は少なくても出さない
        ["b", 3.5, b, True],       # 1日の終わりに6割未満 → 少なすぎ
        ["b", 5, b, True],         # 6割以上なら出さない
        ["b", 0.5, cut, True],     # 減量（下限0）は少なすぎを出さない
        ["b", 6.5, cut, False],    # 減量の上限超え
        ["protein", 150, p, False],
        ["protein", 160, p, False],  # 102×1.5＝153 を超えた
        ["protein", 40, p, True],
        ["protein", 40, p, False],
        ["veg", 2000, v, False],   # 野菜は多すぎを出さない
        ["veg", 100, v, True],
        ["veg", 250, v, True],
    ]
    got = _alerts(cases)
    assert got == [None, "over", None, "under", None, None, "over",
                   None, "over", "under", None, None, "under", None]


def test_no_late_const_for_thresholds():
    """updateDailyTotal は読み込み中にも呼ばれるので、しきい値を後ろの const にしない。"""
    for name in ("GOAL_UNDER_CHECK_HOUR", "GOAL_UNDER_RATIO", "PROTEIN_OVER_RATIO"):
        assert f"const {name}" not in HTML


def test_b_total_is_a_meter_row_without_emoji():
    """今日のB合計もタンパク質・野菜と同じ1行＋横棒。大きな数字と絵文字は出さない（オーナー指示 2026-12-27）。"""
    assert 'class="daily-total-bar"' not in HTML and "daily-total-num" not in HTML
    m = re.search(r'<div class="goal-meter" id="gm-b"[^>]*>.*?</div>\s*</div>', HTML, re.S)
    assert m and 'id="daily-total-count"' in m.group(0) and 'id="daily-total-label"' in m.group(0)
    assert "hidden" not in m.group(0).split(">", 1)[0]
    for e in ("🍽️", "🥩", "🥗"):
        head = HTML[HTML.index('<div class="goal-meters"'):HTML.index('id="ex-deduct-bar"')]
        assert e not in head


def test_three_columns_and_no_alert_without_records():
    """オーナー指示 2026-12-28：3つを横に並べる。記録0件でも出すが、赤い知らせは記録がある日だけ。"""
    assert "grid-template-columns: repeat(3, minmax(0, 1fr))" in HTML
    assert "const judge = recordCount > 0;" in HTML
    assert "judge && goalAlertKind('protein'" in HTML and "judge && goalAlertKind('veg'" in HTML
