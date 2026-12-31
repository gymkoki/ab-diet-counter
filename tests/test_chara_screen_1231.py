# 採点タブを「食べ過ぎかどうかが分かる・こまめに記録する」画面にした回帰テスト（オーナー指示 2026-12-31：
# 「アプリの目的は、こまめに開きながら痩せていくことと、Bカウントをざっくり理解して食べ過ぎかどうかが分かること」）。
import json
import subprocess

from test_chara_min_meals import _extract, _html, needs_node

CUT = {"min": 0, "max": 4, "label": "4回以内"}
KEEP = {"min": 5, "max": 6, "label": "5〜6回"}


def _node(expr):
    src = "\n".join([
        "const MIN_MEALS_FOR_FULL_SCORE = 3, CHARA_KIKI_MAX_SCORE = 29, VEG_TARGET_G = 350;",
        "let log = {}, goal = {min:0,max:4};",
        "function getGoalTarget() { return goal; } function getProfile() { return {}; }",
        "function getWeightLog() { return log; } function currentDate() { return '2026-12-31'; }",
        _extract(r"function fmtCount\(.*?\n\}"),
        _extract(r"function overeatVerdict\(.*?\n\}"),
        _extract(r"function overeatPips\(.*?\n\}"),
        _extract(r"function charaAdvice\(.*?\n\}"),
        _extract(r"function weightChange\(.*?\n\}"),
        _extract(r"function calendarBKind\(.*?\n\}"),
        f"console.log(JSON.stringify({expr}));",
    ])
    r = subprocess.run(["node", "-e", src], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def _verdict(net, count, tgt, day_over):
    # Infinity は JSON にできないので max=None を読み替える
    t = json.dumps(tgt).replace("null", "Infinity") if tgt else "null"
    return _node(f"overeatVerdict({net},{count},{t},{json.dumps(day_over)})")


@needs_node
def test_verdict():
    assert _verdict(0, 0, CUT, False)["kind"] == "none"
    assert _verdict(2, 2, CUT, False) == {"kind": "ok", "badge": "いまのところOKです", "main": "あと B 2回まで"}
    assert _verdict(4, 3, CUT, False)["kind"] == "just"
    over = _verdict(5.5, 3, CUT, False)
    assert over["kind"] == "over" and over["main"] == "B 1.5回オーバー"
    assert _verdict(5, 1, CUT, True)["kind"] == "over", "記録が少なくても、超えていれば食べ過ぎ"
    assert _verdict(3, 3, KEEP, False)["kind"] == "ok"
    assert _verdict(3, 3, KEEP, True)["kind"] == "low"
    bulk = {"min": 8, "max": None, "label": "8回以上"}
    assert _verdict(12, 3, bulk, True)["kind"] == "ok", "増量の人を食べ過ぎにしない"
    assert _verdict(3, 3, None, True)["badge"] == "目標がまだありません"


@needs_node
def test_few_records_day_is_not_called_ok():
    """1日が終わっても記録が2回以下なら「食べ過ぎではない」と言い切らない（記録漏れを見逃すため）。"""
    assert _verdict(1, 2, CUT, True)["kind"] == "unsure"
    assert _verdict(1, 3, CUT, True)["kind"] == "ok"


@needs_node
def test_pips_show_over_in_red():
    html = _node(f"overeatPips(5.5, {json.dumps(CUT)})")
    assert html.count("ov-pip ") == 6 and html.count("ov-pip over") == 2 and html.count("half") == 1


@needs_node
def test_next_action_has_a_destination():
    base = "count:3,tooFewMeals:false,bLocked:false,bOver:false,pGoal:80,protein:80,veg:350,rPct:100,pPct:100,vPct:100"
    go = lambda extra: _node(f"charaAdvice({{{base},{extra}}})")["go"]
    assert go("count:0") == "food"
    assert go("count:2,tooFewMeals:true,bOver:true") == "food"
    assert go("bOver:true") == "exercise"
    assert go("rPct:75") == "food"
    assert go("rPct:100") == "weight", "食事が満点なら体重の記録へ"
    html = _html()
    for k in ("food:", "exercise:", "weight:", "settings:"):
        assert k in _extract(r"const CHARA_NEXT_LABEL = .*?;")
    assert 'onclick="onCharaNext()"' in html


@needs_node
def test_weight_change_and_calendar():
    assert _node("weightChange({'2026-12-01':60})") is None
    assert _node("weightChange({'2026-12-30':58.4,'2026-10-03':60.2})") == {"from": "2026-10-03", "diff": -1.8}
    t = json.dumps(CUT)
    assert _node(f"[calendarBKind(4,70,{t}),calendarBKind(5,29,{t}),calendarBKind(2,29,{t}),calendarBKind(2,70,null)]") \
        == ["ok", "over", "", ""], "記録が足りない日を「目標どおり」に数えない"


def test_order_of_the_screen():
    """食べ過ぎか → つぎにやること → 体重 → キャラ → 点数 → カレンダー の順。"""
    html = _html()
    pos = [html.index(f'id="{i}"') for i in ("ov-card", "chara-next-btn", "chara-weight", "chara-stage",
                                              "chara-score-num", "chara-cal-grid")]
    assert pos == sorted(pos)
    assert "B1回 ＝ ごはん茶わん1杯くらい" in html
    assert "chara-cap" in html, "内訳が良いのに29点になる理由を出す"
