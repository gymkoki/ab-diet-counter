# 週次レポート（オーナー指示 2026-12-27：「毎日『ABダイエットデイリーレポート』が届くが、あまり意味をなしていないので
# 週次レポートに変更して」）の回帰テスト。
#  ・送るのは毎週月曜 8:00 JST（GitHub Actions の cron は日曜 23:00 UTC）
#  ・件名・見出しは「週次レポート」と対象期間（直近7日・昨日まで）
#  ・「1. 利用統計」・最上部のコスト・お菓子の特別ルール・こまめポイントは7日間のまとめ
import datetime
import json
import os

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WORKFLOW = os.path.join(ROOT, ".github", "workflows", "daily-report.yml")


def _read(p):
    with open(p, encoding="utf-8") as f:
        return f.read()


def test_workflow_runs_once_a_week_on_monday_morning():
    wf = _read(WORKFLOW)
    assert "cron: '0 23 * * 0'" in wf, "日曜 23:00 UTC＝月曜 8:00 JST に週1回"
    assert "cron: '0 23 * * *'" not in wf, "毎日の送信に戻さない"
    assert "workflow_dispatch" in wf, "手動のテスト送信は残す"


# ── サーバー：直近7日のまとめ ──────────────────────────────
@pytest.fixture
def client():
    import app as m
    m.app.config["TESTING"] = True
    m.init_db()
    with m.app.test_client() as c:
        yield c, m


def _admin(c):
    import app as m
    import base64
    tok = base64.b64encode(f"admin:{m.ADMIN_PASSWORD}".encode()).decode()
    return {"Authorization": f"Basic {tok}"}


def test_report_data_has_weekly_summary(client):
    c, m = client
    now = datetime.datetime.now(m.JST)
    days = [(now - datetime.timedelta(days=i)).strftime("%Y-%m-%d") for i in range(1, 8)]
    old = (now - datetime.timedelta(days=9)).strftime("%Y-%m-%d")
    today = now.strftime("%Y-%m-%d")
    conn = m._get_conn()
    try:
        cur = conn.cursor()
        for t in ("usage_log", "action_log", "daily_nutrition", "daily_meals"):
            cur.execute(f"DELETE FROM {t}")
        # wk1 は3日・wk2 は1日使った（実人数は2人）。9日前・今日の分は数えない
        for d in days[:3]:
            cur.execute(f"INSERT INTO usage_log (user_id, created_at) VALUES ({m.PH},{m.PH})", ("wk1", f"{d}T12:00:00"))
        cur.execute(f"INSERT INTO usage_log (user_id, created_at) VALUES ({m.PH},{m.PH})", ("wk2", f"{days[6]}T09:00:00"))
        cur.execute(f"INSERT INTO usage_log (user_id, created_at) VALUES ({m.PH},{m.PH})", ("wk3", f"{old}T09:00:00"))
        cur.execute(f"INSERT INTO usage_log (user_id, created_at) VALUES ({m.PH},{m.PH})", ("wk3", f"{today}T09:00:00"))
        for uid, action, d in (("wk1", "photo", days[0]), ("wk1", "text", days[1]), ("wk2", "copy", days[6]),
                               ("wk3", "photo", old)):
            cur.execute(f"INSERT INTO action_log (user_id, action, created_at) VALUES ({m.PH},{m.PH},{m.PH})",
                        (uid, action, f"{d}T12:00:00"))
        conn.commit()
    finally:
        conn.close()
    r = c.get("/api/admin/report-data", headers=_admin(c))
    assert r.status_code == 200
    wk = r.get_json()["weekly"]
    assert wk["start"] == days[-1] and wk["end"] == days[0] and wk["days"] == 7
    assert wk["users"] == 2 and wk["analyses"] == 4
    assert wk["est_cost_jpy"] == round(4 * m.COST_PER_ANALYSIS_JPY)
    assert (wk["photo"], wk["text"], wk["copy"]) == (1, 1, 1)
    assert wk["recorders"] == 2 and wk["records"] == 3
    assert "wk1" not in json.dumps(wk), "会員のIDは返さない"


# ── メール ─────────────────────────────────────────────



def _sr():
    import sys
    pytest.importorskip("matplotlib", reason="matplotlib 未インストール")
    sys.path.insert(0, os.path.join(ROOT, "report"))
    import send_report
    return send_report


WEEK = {"start": "2026-12-21", "end": "2026-12-27", "days": 7, "users": 31, "analyses": 412,
        "est_cost_jpy": 1648, "cost_per_analysis": 4, "records": 520, "recorders": 29,
        "photo": 300, "text": 120, "copy": 100}


def test_usage_section_shows_the_week():
    s = _sr()
    html = s._usage_section({"weekly": WEEK, "meal_summary": {"count": 70, "photo": 50, "text": 20, "users": 12},
                             "daily_users": 12, "daily_analyses": 60, "cost_per_analysis": 4})
    assert "この1週間（12/21〜12/27）" in html
    assert ">31<" in html and ">412<" in html and "¥1,648" in html and ">520<" in html and ">29<" in html
    assert "操作：📸300 / 📝120 / 🍚コピー100" in html and "記録は1日平均 74件" in html
    assert "デイリー利用者数" not in html


def test_usage_section_falls_back_to_the_day_on_an_old_server():
    s = _sr()
    html = s._usage_section({"report_date": "2026-12-27", "meal_summary": {"count": 70, "photo": 50, "text": 20, "users": 12},
                             "daily_users": 12, "daily_analyses": 60, "est_cost_jpy": 240, "cost_per_analysis": 4})
    assert "2026-12-27" in html and ">12<" in html and "¥240" in html


def test_title_and_subject_say_weekly():
    s = _sr()
    src = _read(os.path.join(ROOT, "report", "send_report.py"))
    assert "🏋️ ABダイエット 週次レポート" in src and "ABダイエット デイリーレポート</h1>" not in src
    assert 'subject = f"[ABダイエット] 週次レポート {report_period(data)}"' in src
    assert s.report_period({"weekly": WEEK, "report_date": "2026-12-27"}) == "12/21〜12/27"
    assert s.report_period({"report_date": "2026-12-27"}) == "2026-12-27"


def test_sweet_rule_and_points_sum_the_week():
    s = _sr()
    trend = [{"date": f"2026-12-{d}", "recorded": 10, "measured": 10, "applied": 2, "half": 1, "full": 1}
             for d in range(21, 28)]
    sr_html = s._sweet_rule_section({"date": "2026-12-27", "day": trend[-1], "trend": trend,
                                     "half_kcal": 100, "full_kcal": 200}, weekly=True)
    assert "この1週間に適用された（のべ）" in sr_html and "14人日" in sr_html and "70人日中" in sr_html
    assert "12/21〜12/27" in sr_html
    mp = {"date": "2026-12-27", "earned": 3, "goal": 10, "holders": 20, "unlocked": 5, "top": [],
          "trend": [{"date": f"2026-12-{d}", "earned": 4} for d in range(21, 28)]}
    mp_html = s._mame_points_section(mp, 12, weekly=True)
    assert "この1週間に獲得されたポイント" in mp_html and "28pt" in mp_html and "昨日こまめポイント" not in mp_html


def test_credit_card_is_the_week():
    s = _sr()
    html = s._credit_section({"status": "ok", "usd_jpy": 150, "spend_7d_usd": 7.0, "spend_7d_avg_usd": 1.0,
                              "spend_month_usd": 20.0}, 0)
    assert "この1週間のコスト（実額）" in html and "¥1,050" in html


def test_deleted_record_is_not_counted_as_a_recorder(client):
    """写真を記録してから消した人（明細が空）は、記録件数にも記録した人数にも入れない（Codex 指摘 PR #285）。
    内訳は操作の回数なので、消した分も「操作」として残る。"""
    c, m = client
    now = datetime.datetime.now(m.JST)
    d = (now - datetime.timedelta(days=1)).strftime("%Y-%m-%d")
    conn = m._get_conn()
    try:
        cur = conn.cursor()
        for t in ("usage_log", "action_log", "daily_nutrition", "daily_meals"):
            cur.execute(f"DELETE FROM {t}")
        cur.execute(f"INSERT INTO action_log (user_id, action, created_at) VALUES ({m.PH},{m.PH},{m.PH})",
                    ("wkdel", "photo", f"{d}T12:00:00"))
        cur.execute(f"INSERT INTO daily_meals (user_id, date, payload, created_at) VALUES ({m.PH},{m.PH},{m.PH},{m.PH})",
                    ("wkdel", d, json.dumps({"food": {"items": []}}), f"{d}T12:05:00"))
        conn.commit()
    finally:
        conn.close()
    wk = c.get("/api/admin/report-data", headers=_admin(c)).get_json()["weekly"]
    assert wk["records"] == 0 and wk["recorders"] == 0
    assert wk["photo"] == 1


def test_credit_uses_the_japan_date():
    """月曜8時（JST）はUTCではまだ日曜。コストの「この1週間」を本文の対象期間（月〜日）にそろえる（Codex 指摘 PR #285）。"""
    src = _read(os.path.join(ROOT, "report", "send_report.py"))
    assert "build_credit_info(today=datetime.datetime.now(JST).date()" in src
