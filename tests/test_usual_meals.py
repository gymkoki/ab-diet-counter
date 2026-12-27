# 「いつもの」（よく記録した食事の上位3件をワンタップで記録）の回帰テスト（オーナー指示 2026-11-17）。
#
# 「食事記録画面の上部に『いつもの』エリアを作り、過去30日でよく記録した食事の上位3件をワンタップで
#   今日の記録に追加できるように（AI解析は走らせずコピーご飯と同じ保存処理を使う）」。
#
# 守りたい不変条件：
#   ①アルバムに解析結果をまるごと残す（AI解析なしで同じ記録を作れるように）
#   ②同じ料理の記録をまとめて回数を数え、2回以上の上位3件を返す。30日より前は数えない
#   ③いちばん新しい記録の解析結果を返す。導入前の行（結果が無い）は内訳から作り、栄養は端末で補う
#   ④自分の分しか返らない
#   ⑤アプリ：上部のボタンはAIを呼ばずに記録を足す（/analyze 系を呼ばない）
import datetime
import json
import os
import re
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import app as m  # noqa: E402

PREFIX = "usual-"
INDEX = os.path.join(ROOT, "templates", "index.html")


def _exec(sql, params=()):
    with m._db_lock:
        conn = m._get_conn()
        try:
            cur = conn.cursor()
            cur.execute(sql, params)
            conn.commit()
        finally:
            conn.close()


@pytest.fixture
def db():
    m.init_db()

    def clean():
        for t in ("meal_album", "daily_meals"):
            _exec(f"DELETE FROM {t} WHERE user_id LIKE {m.PH}", (PREFIX + "%",))
    clean()
    yield
    clean()


def _day(n):
    return (datetime.datetime.now(m.JST).date() - datetime.timedelta(days=n)).isoformat()


def _item(iid, names, b, protein=10, veg=50):
    return {"id": iid, "result": {
        "foods": [{"name": nm, "category": "B" if b else "A", "b_count": b / len(names),
                   "kcal_per_serving": 200, "protein_g": protein, "veg_g": veg} for nm in names],
        "total_b_count": b, "total_protein_g": protein * len(names), "total_veg_g": veg * len(names),
        "clarify": {"q": "一時データ"}}}


def _save(uid, date, *items):
    m._save_meal_album(uid, date, {"food": {"items": list(items)}})


def _get(uid):
    m.app.config["TESTING"] = True
    with m.app.test_client() as c:
        r = c.get(f"/api/usual-meals?user_id={uid}")
    assert r.status_code == 200
    return r.get_json()["meals"]


# ── ①②③ ────────────────────────────────────────────────
def test_top3_by_count_with_full_result(db):
    uid = PREFIX + "a"
    for d in range(5):      # 納豆ご飯 5回
        _save(uid, _day(d), _item(d * 10 + 1, ["納豆", "ご飯"], 1), _item(d * 10 + 2, ["サラダチキン"], 0))
    for d in range(3):      # カレー 3回、サラダチキンは5回
        _save(uid, _day(d), _item(d * 10 + 1, ["納豆", "ご飯"], 1), _item(d * 10 + 2, ["サラダチキン"], 0),
              _item(d * 10 + 3, ["カレーライス"], 2))
    _save(uid, _day(1), _item(14, ["納豆", "ご飯"], 1), _item(12, ["サラダチキン"], 0),
          _item(13, ["カレーライス"], 2), _item(19, ["ラーメン"], 2.5))   # ラーメンは1回だけ
    meals = _get(uid)
    # 同じ回数（5回ずつ）なら最近記録したほうが先。ラーメン（1回）は入らない
    assert [mm["name"] for mm in meals] == ["サラダチキン", "納豆・ご飯", "カレーライス"]
    assert [mm["count"] for mm in meals] == [5, 5, 3]
    natto = meals[1]
    r = natto["result"]
    assert r["total_b_count"] == 1 and r["total_protein_g"] == 20 and not natto["needs_nutrition"]
    assert "clarify" not in r, "確認用の一時データまで残っている"


def test_one_time_meals_and_old_records_are_not_usual(db):
    uid = PREFIX + "b"
    _save(uid, _day(0), _item(1, ["ラーメン"], 2.5))
    _save(uid, _day(m.USUAL_MEALS_DAYS + 2), _item(2, ["ラーメン"], 2.5))   # 30日より前
    _save(uid, _day(m.USUAL_MEALS_DAYS + 3), _item(3, ["ラーメン"], 2.5))
    assert _get(uid) == []


def test_latest_record_is_used(db):
    """同じ料理でBを訂正したら、新しいほうの結果で記録する。"""
    uid = PREFIX + "c"
    _save(uid, _day(3), _item(1, ["カレーライス"], 3))
    _save(uid, _day(0), _item(2, ["カレーライス"], 2))
    assert _get(uid)[0]["result"]["total_b_count"] == 2


def test_rows_before_this_change_still_work(db):
    """解析結果を残す前の行（result が NULL）は、食材の内訳から作り、栄養は端末で推定する。"""
    uid = PREFIX + "d"
    for d in range(2):
        _save(uid, _day(d), _item(d + 1, ["カレーライス"], 2))
    _exec(f"UPDATE meal_album SET result=NULL WHERE user_id={m.PH}", (uid,))
    mm = _get(uid)[0]
    assert mm["needs_nutrition"] is True
    assert mm["result"]["total_b_count"] == 2
    assert mm["result"]["foods"][0]["name"] == "カレーライス"


def test_only_own_meals(db):
    _save(PREFIX + "e", _day(0), _item(1, ["カレーライス"], 2))
    _save(PREFIX + "e", _day(1), _item(2, ["カレーライス"], 2))
    assert _get(PREFIX + "f") == []
    assert _get(PREFIX + "e")[0]["name"] == "カレーライス"


def test_no_user_id():
    m.app.config["TESTING"] = True
    with m.app.test_client() as c:
        assert c.get("/api/usual-meals").get_json()["meals"] == []


# ── ⑤ アプリ ────────────────────────────────────────────────
def _html():
    with open(INDEX, encoding="utf-8") as f:
        return f.read()


def _fn(name):
    return re.search(r"\nfunction " + name + r"\(.*?\n\}", _html(), re.S).group(0)


def test_app_shows_usual_meals_at_the_top():
    html = _html()
    assert "/api/usual-meals" in html
    assert "いつもの" in _fn("renderCopyTop3")
    build = re.search(r"function buildPanel\(m\) \{.*?\n\}", html, re.S).group(0)
    assert build.index('id="copytop3-${m.id}"') < build.index('class="rec-grid"'), "「いつもの」が写真ボタンより下にある"


def test_one_tap_does_not_call_ai():
    body = _fn("quickAddUsualMeal")
    assert "/analyze" not in body and "/reanalyze" not in body and "fetchAnalyze" not in body
    assert "logAction('copy')" in body and "saveState()" in body
