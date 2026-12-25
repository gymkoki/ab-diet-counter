"""p 値は補正しない（オーナー指示 2026-12-25）。

「減量成功群と失敗群で摂取カロリーの違いを調べるなら t 検定1回、野菜も1回。
なぜ2回分で補正するのか」。項目ごとに別の問いとして2群を比べるので、
Holm 補正はやめて、各項目の t 検定の p 値をそのまま出す・判定する。
"""
import os
import app as m
import diet_stats as ds

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _metric(r):
    return {"key": "x", "label": "摂取カロリー", "unit": "kcal", "digits": 0, "per": "1日あたり",
            "group_names": ["減量群", "増量群"], "diff": -224.0, "p": 0.013, "g": -0.82,
            "effect": "大きい差", "loss_members": 6, "gain_members": 6,
            "loss": {"n": 6}, "gain": {"n": 6}, **r}


def test_summary_uses_raw_p():
    s = m._diet_metric_sentence(_metric({"significant": True}))
    assert "p=0.013" in s and "有意な差" in s


def test_significance_is_judged_on_raw_p():
    """補正していれば有意にならない p 値の組でも、各項目の p<0.05 なら有意と判定する。"""
    a = [1600, 1650, 1700, 1620, 1680, 1640]
    b = [1750, 1800, 1700, 1780, 1820, 1760]
    p = ds.welch_ttest(a, b)["p"]
    assert p < 0.05
    src = open(os.path.join(ROOT, "app.py"), encoding="utf-8").read()
    assert "ds.holm(" not in src, "p 値の Holm 補正が戻っています"
    assert 'r["significant"] = r["p"] is not None and r["p"] < 0.05' in src


def test_admin_shows_uncorrected_p():
    html = open(os.path.join(ROOT, "templates", "admin.html"), encoding="utf-8").read()
    assert "Holm" not in html and "p_holm" not in html
    assert "補正なし" in html
