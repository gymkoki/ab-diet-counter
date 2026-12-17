# 「計算し直す」の並び（オーナー指示 2026-12-17）：会員の声「②（文章で訂正）しか使わないのに、
# 間違えて①（食材とBカウントの直接追加）に入力してしまう」。文章で訂正を上に置き、開いたらその欄に入力できるようにする。
import os

INDEX = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "templates", "index.html")


def _html():
    with open(INDEX, encoding="utf-8") as f:
        return f.read()


def test_text_correction_comes_first():
    html = _html()
    i = html.index('<div class="recalc-form" id="recalc-form-')
    form = html[i:html.index("</div>` : ''}", i)]
    assert form.index('class="recalc-textarea"') < form.index('class="recalc-food-input"'), "文章で訂正が上"
    assert form.index("🔄 再計算する") < form.index("➕ Bカウントを追加")
    assert "または食材とBカウントを直接追加" in form


def test_opening_focuses_the_text_box():
    html = _html()
    fn = html[html.index("function toggleRecalcForm"):html.index("function addManualFoodB")]
    assert "recalc-text-${mealId}-${itemId}" in fn and "recalc-food-${mealId}-${itemId}" not in fn
