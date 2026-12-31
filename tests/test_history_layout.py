# 履歴画面の作り直し（オーナー指示 2026-12-31）の回帰テスト。
#
# 「UIが見にくい。大事なのは、利用者がこまめにアプリを開いて実際に痩せるかどうか。平均年齢は54歳」。
# 体重の変化 → この7日間の記録 → グラフ → 平均 → 日ごと の順に並べ、文字を大きくした。

import json
import os
import re
import shutil
import subprocess

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
with open(os.path.join(ROOT, "templates", "index.html"), encoding="utf-8") as f:
    HTML = f.read()
VIEW = re.search(r'<div id="view-history".*?<!-- 履歴の編集モーダル -->', HTML, re.S).group(0)
TODAY = "2026-12-31"

needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node が見つからないためスキップ")


def _call(name, *args):
    fn = re.search(rf"\nfunction {name}\(.*?\n\}}", HTML, re.S).group(0)
    js = f"{fn}\nconsole.log(JSON.stringify({name}(...{json.dumps(args)})));"
    p = subprocess.run(["node", "-e", js], capture_output=True, text=True, timeout=30)
    assert p.returncode == 0, p.stderr
    return json.loads(p.stdout)


def _w(date, weight):
    return {"date": date, "weight": weight, "b_count": None}


def test_order_puts_result_and_habit_first():
    ids = ["hist-weight-summary", "hist-week", "weight-chart", "history-avg-grid", "history-list", "hist-add-date"]
    pos = [VIEW.index(f'id="{i}"') for i in ids]
    assert pos == sorted(pos)


@needs_node
def test_total_and_30day_weight_change():
    r = _call("historyWeightSummary",
              [_w("2026-12-30", 64.0), _w("2026-12-05", 64.5), _w("2026-10-01", 66.3)], TODAY, "cut")
    assert r["total"] == -2.3 and r["d30"] == -0.5 and r["good"] is True
    assert r["first"]["date"] == "2026-10-01" and r["last"]["date"] == "2026-12-30"


@needs_node
def test_good_change_depends_on_goal():
    up = [_w("2026-10-01", 60), _w("2026-12-30", 63)]
    assert _call("historyWeightSummary", up, TODAY, "cut")["good"] is False
    assert _call("historyWeightSummary", up, TODAY, "bulk")["good"] is True
    assert _call("historyWeightSummary", up, TODAY, "maintain")["good"] is False
    assert _call("historyWeightSummary", up, TODAY, None)["good"] is False


@needs_node
def test_weight_summary_with_little_data():
    assert _call("historyWeightSummary", [], TODAY, "cut") is None
    one = _call("historyWeightSummary", [_w("2026-12-30", 64)], TODAY, "cut")
    assert one["total"] is None and one["d30"] is None


@needs_node
def test_week_counts_records_per_day():
    daily = [{"date": "2026-12-30", "b_count": 3}, {"date": "2026-12-28", "b_count": 2},
             {"date": "2026-12-27", "b_count": 0}, {"date": "2026-12-20", "b_count": 5}]
    album = {"2026-12-30": [{}, {}, {}], "2026-12-26": [{}]}
    days = {d["date"]: d for d in _call("historyWeek", daily, album, TODAY, 0)}
    assert list(days) == [f"2026-12-{n}" for n in range(25, 32)]
    assert days["2026-12-30"]["n"] == 3 and days["2026-12-30"]["recorded"]
    assert days["2026-12-28"]["n"] == 0 and days["2026-12-28"]["recorded"], "Bだけの日も記録した日"
    assert not days["2026-12-27"]["recorded"], "運動だけでB0の日は食事の記録ではない"
    assert days["2026-12-26"]["recorded"]
    assert not days[TODAY]["recorded"] and days[TODAY]["isToday"]
    assert _call("historyWeek", daily, album, TODAY, 2)[-1]["n"] == 2, "今日は端末の記録がすぐ反映される"


def test_chart_separates_weight_and_b():
    chart = re.search(r"function renderWeightChart\(daily\) \{(.*?)\n\}", HTML, re.S).group(1)
    assert "体重の推移" in chart and "1日のBカウントの推移" in chart
    assert "isFinite(tgt.max)" in chart, "増量は上限が無い（Infinity）のでグラフが壊れる"
    assert min(int(n) for n in re.findall(r"size: (\d+)", chart)) >= 13


def test_recent_days_stay_open_across_month_change():
    paint = re.search(r"function _paintHistory\(daily\) \{(.*?)\n\}", HTML, re.S).group(1)
    assert "recentFrom" in paint and "curMonth" not in paint, "月初めに一覧が空になる作りに戻っている"


def _draw(pts):
    fn = re.search(r"\nfunction renderWeightChart\(daily\) \{.*?\n\}", HTML, re.S).group(0)
    js = f"""{fn}
const els = {{ 'weight-chart-wrap': {{style:{{}}}}, 'weight-chart': {{}} }};
const document = {{ getElementById: id => els[id] }};
const getGoalTarget = () => null, getProfile = () => null, fmtCount = String;
renderWeightChart({json.dumps(pts)});
console.log(els['weight-chart'].innerHTML);"""
    p = subprocess.run(["node", "-e", js], capture_output=True, text=True, timeout=30)
    assert p.returncode == 0, p.stderr
    return p.stdout


@needs_node
def test_dates_are_shown_whatever_was_recorded():
    """体重だけの期間でも日付が消えない（Codex の指摘 2026-12-31）。日付は1組だけ出す。"""
    def d(date, w, b):
        return {"date": date, "weight": w, "b_count": b}
    for w, b in ((64, None), (None, 4), (64, 4)):
        svg = _draw([d("2026-12-25", w, b), d("2026-12-31", w, b)])
        assert svg.count(">12/25<") == 1 and svg.count(">12/31<") == 1, (w, b)
        assert "NaN" not in svg and "Infinity" not in svg
