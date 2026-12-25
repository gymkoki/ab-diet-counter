# kcal → Bカウントの換算表（オーナー指示 2026-12-25）。
#   「100カロリー未満だったらB0回／100から200だとB0.5回／200から400だとB1回／400から800だとB2回。
#    このルールは他でも適用してください」。800を超えたら400kcalごとに+1（オーナーが選んだ）。
#   A食材の線引き（1人前の標準が120kcal未満ならA食材）は変えない（オーナーが選んだ）。
#   食材の行の計算式（reason）は画面に出さない（「250gとかの計算はよく分からんので消していい」）。
import json
import os
import shutil
import subprocess
import tempfile

import pytest

import app as m

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INDEX = os.path.join(ROOT, "templates", "index.html")
TABLE = [(0, 0), (99, 0), (100, 0.5), (150, 0.5), (200, 0.5), (201, 1), (400, 1), (401, 2), (800, 2),
         (801, 3), (1200, 3), (1201, 4), (1600, 4), (1601, 5)]


def _html():
    with open(INDEX, encoding="utf-8") as f:
        return f.read()


@pytest.mark.parametrize("kcal,b", TABLE)
def test_server_table(kcal, b):
    assert m._b_from_kcal(kcal) == b


@pytest.mark.skipif(shutil.which("node") is None, reason="node が見つからないためスキップ")
def test_app_uses_the_same_table():
    html = _html()
    src = html[html.index("function bFromKcal"):]
    src = src[:src.index("\n}\n") + 3]
    ex = html[html.index("function kcalToExBCount"):]
    ex = ex[:ex.index("\n}\n") + 3]
    js = src + ex + f"console.log(JSON.stringify({{b: {json.dumps([k for k, _ in TABLE])}.map(bFromKcal), ex: [99, 100, 199].map(kcalToExBCount)}}));"
    with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as tmp:
        tmp.write(js)
        path = tmp.name
    try:
        out = json.loads(subprocess.run(["node", path], capture_output=True, text=True, check=True).stdout)
    finally:
        os.unlink(path)
    assert out["b"] == [b for _, b in TABLE], "アプリ（量ボタン・寿司・ジュース）とサーバーが同じ表"
    assert out["ex"] == [0, 0.5, 0.5], "運動で相殺するBも100kcalから0.5"


def test_prompt_uses_the_new_table():
    P = m.ANALYSIS_PROMPT
    assert "実際のカロリーが100kcal未満       → 0カウント" in P
    assert "実際のカロリーが100〜200kcal      → 0.5カウント" in P
    assert "実際のカロリーが400〜800kcal      → 2カウント" in P
    assert "800kcalを超える   → 400kcalごとに +1" in P
    assert "600kcal超→2.5" not in P and "120〜200" not in P, "古い換算が残っていない"
    # A食材の線引きは120kcalのまま
    assert "A食材：1人前の標準カロリーが120kcal未満 → Bカウント0" in P


def test_sweet_daily_rule_starts_at_100():
    assert m.SWEET_DAY_HALF_KCAL == 100 and m._day_sweet_bonus_b(100) == 0.5 and m._day_sweet_bonus_b(99) == 0


def test_food_row_hides_the_calculation():
    html = _html()
    fn = html[html.index("function buildFoodRows"):]
    fn = fn[:fn.index("\n}\n")]
    assert "esc(food.reason)" not in fn, "食材の行に計算式（reason）を出さない"


def test_prompt_examples_between_100_and_120_are_not_b0():
    """100〜119kcalの例を「→0」「B0」と書かない（Codex 指摘 PR #281：コーラ250ml・スポーツドリンクが古い表のままだった）。"""
    import re
    bad = []
    for line in m.ANALYSIS_PROMPT.split("\n"):
        if any(w in line for w in ("未満", "A食材", "矛盾", "丸めない")):   # 禁止・悪い例の説明は除く
            continue
        for mt in re.finditer(r"(1[01]\d)kcal", line):
            if re.search(r"→\s*(?:B)?0(?![.\d])|B0(?![.\d])", line[mt.end():mt.end() + 40]):
                bad.append(line.strip())
    assert not bad, bad


@pytest.mark.skipif(shutil.which("node") is None, reason="node が見つからないためスキップ")
def test_quantity_button_rescales_items_saved_with_the_old_table():
    """旧表で保存した「もち1個・110kcal・B0」を2倍にしたらB1（Codex 指摘 PR #281：0×2でB0のままだった）。"""
    html = _html()
    js = ""
    for name in ("function bFromKcal", "function legacyBFromKcal", "function isBananaOnly", "function bananaPieces",
                 "function bananaB", "function scaledBCount"):
        src = html[html.index(name):]
        js += src[:src.index("\n}\n") + 3]
    js += ("const f = {name:'もち', category:'B', reason:''};"
           "console.log(JSON.stringify([scaledBCount(f, {b_count:0, kcal_per_serving:110, amount:'1個'}, 2),"
           " scaledBCount(f, {b_count:0.5, kcal_per_serving:110, amount:'1個'}, 2),"
           " scaledBCount({name:'ごま油', category:'B', reason:''}, {b_count:0.5, kcal_per_serving:90, amount:''}, 2)]));")
    with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as tmp:
        tmp.write(js)
        path = tmp.name
    try:
        res = subprocess.run(["node", path], capture_output=True, text=True)
        assert res.returncode == 0, res.stderr
        out = json.loads(res.stdout)
    finally:
        os.unlink(path)
    assert out == [1, 1, 1], "旧表・新表の記録はkcalから付け直し、例外（最低B0.5）の項目は掛け算のまま"
