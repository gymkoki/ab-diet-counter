"""結果カードの見出しは「1食目」「2食目」…（オーナー指示 2026-12-31）。"""
import os
import re

INDEX = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "templates", "index.html")


def test_result_card_title_counts_meals():
    html = open(INDEX, encoding="utf-8").read()
    fn = re.search(r"function renderResults\(mealId\) \{.*?\n\}", html, re.S).group(0)
    assert "${idx + 1}食目</span>" in fn
    # 古い記録が1食目（番号を振ってから、表示だけ新しい順にする）
    assert "sort((a, b) => a.id - b.id)" in fn
    assert "}).reverse().join('')" in fn
