# 食材の行・食事のカードのタンパク質と野菜は、絵文字ではなく文字で出す（オーナー指示 2026-12-27）。
#
# 「タンパク質12グラム、野菜45グラムというのが分かりにくいので、絵文字ではなく『タンパク質』や『野菜』と文字で表示して」。
# 以前は「🥩12g」「🥗45g」のように絵文字と数字だけで、何の量か分かりにくかった。
import os
import re

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INDEX = os.path.join(ROOT, "templates", "index.html")


def _html():
    with open(INDEX, encoding="utf-8") as f:
        return f.read()


def test_no_emoji_only_amounts():
    """「🥩${…}g」「🥗${…}g」のように絵文字だけで量を出している所が無い。"""
    html = _html()
    assert not re.search(r"🥩\$\{", html), "タンパク質の量を絵文字だけで出している"
    assert not re.search(r"🥗\$\{", html), "野菜の量を絵文字だけで出している"


def test_food_rows_and_cards_say_the_words():
    html = _html()
    rows = re.search(r"function buildFoodRows\(.*?\n\}", html, re.S).group(0)
    # 「タンパク / 質12g」のように途中で折り返さない
    assert '<span style="white-space:nowrap">タンパク質${Math.round(food.protein_g)}g</span>' in rows
    assert '<span style="white-space:nowrap">野菜${Math.round(food.veg_g)}g</span>' in rows
    assert '<span class="ic-macro ic-pro">タンパク質${pr}g</span>' in html
    assert '<span class="ic-macro ic-veg">野菜${vg}g</span>' in html
