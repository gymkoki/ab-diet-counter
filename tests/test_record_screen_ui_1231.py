"""記録画面を見やすくする（オーナー指示 2026-12-31：画像の「新案」で）。
① 目標の範囲の帯（.gm-zone）をやめ、目標は数字の横に「/ 4回以内」（.gm-of）。棒は目標（上限）で満タン
② 今日の記録が0件のときだけ、キーラン君と「今日の1枚目を記録しよう」
③ こまめポイントの朝・昼・夜のチップとキーラン君を一回り大きく（数字は「◯pt」だけ：test_meal_points）
④ 選んでいるタブ（食事・運動・体重/日記）はオレンジの文字＋下線
"""
import os
import re

INDEX = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "templates", "index.html")


def _html():
    return open(INDEX, encoding="utf-8").read()


def test_goal_zone_band_is_hidden_and_target_is_next_to_value():
    html = _html()
    assert ".gm-zone { display: none; }" in html
    assert re.search(r"\.gm-tgt \{ display: none;", html)
    paint = re.search(r"function _paintGoalMeter\(.*?\n\}", html, re.S).group(0)
    assert "_setGoalOf(el, ofText)" in paint
    assert "top * 1.25" not in paint, "目盛りが目標の1.25倍のまま（棒が目標で満タンにならない）"
    rgm = re.search(r"function renderGoalMeters\(.*?\n\}", html, re.S).group(0)
    assert rgm.count("ofText:") == 3
    setof = re.search(r"function _setGoalOf\(.*?\n\}", html, re.S).group(0)
    assert "'/ ' + text" in setof


def test_empty_state_only_when_no_records_today():
    html = _html()
    build = re.search(r"function buildPanel\(m\) \{.*?\n\}", html, re.S).group(0)
    assert 'id="empty-${m.id}"' in build and "chara-kieran.webp" in build
    assert "今日の1枚目を記録しよう" in build
    fe = re.search(r"function renderFoodEmpty\(\) \{.*?\n\}", html, re.S).group(0)
    assert "currentDate() === getTodayJST()" in fe and "n === 0" in fe
    upd = re.search(r"function updateDailyTotal\(\) \{.*?\n\}", html, re.S).group(0)
    assert "renderFoodEmpty();" in upd
    # 写真・文章を足した直後（解析中・体重待ち）にも消す（Codex 指摘）
    strip = re.search(r"function renderStrip\(mealId\) \{.*?\n\}", html, re.S).group(0)
    assert "renderFoodEmpty()" in strip


def test_admin_still_shows_sticker_winners():
    """管理画面：特別メッセージの動画欄は隠すが、100ポイントのステッカー達成者の一覧は出す（Codex 指摘）。"""
    admin = open(os.path.join(os.path.dirname(INDEX), "admin.html"), encoding="utf-8").read()
    assert '<div id="special-msg-now" style="display:none">' not in admin
    fn = re.search(r"async function loadSpecialMessage\(\) \{.*?\n  \}", admin, re.S).group(0)
    assert "stickerList(d)" in fn and "撮影準備中" not in fn


def test_meal_point_chips_are_bigger():
    html = _html()
    assert ".mpt .mpt-chip { font-size:16px;" in html
    assert ".mpt .mpt-sticker img { width:36px; height:36px;" in html


def test_active_tab_is_orange_with_underline():
    html = _html()
    m = re.search(r"\.rsub-btn\.active \{([^}]*)\}", html)
    assert m and "color:var(--primary)" in m.group(1) and "inset 0 -3px 0 var(--primary)" in m.group(1)
