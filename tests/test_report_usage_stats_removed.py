"""デイリーレポートの「📊 1. 利用統計 & 食事記録」の欄を載せない（オーナー指示 2026-12-27：「この箇所はいらないので削除して」）。

消したもの：デイリー利用者数・食事分析回数・推定API費用・記録件数（📸/📝）・記録した人数のカード。
メール版（report/send_report.py）とアプリ内テスト送信版（app.py の _build_report_html）の両方。
API の費用は最上部のコストのカード（この1週間／今月／1日あたり。2026-12-27 に週次へ）に残っている。
"""
import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _read(p):
    with open(os.path.join(ROOT, p), encoding="utf-8") as f:
        return f.read()


def test_mail_report_has_no_usage_stats_section():
    src = _read("report/send_report.py")
    body = src[src.index('<div class="body">'):]
    for word in ("1. 利用統計", "デイリー利用者数", "食事分析回数", "記録した人数", "食事記録（📸=写真"):
        assert word not in body, f"消した「{word}」が戻っている"
    assert "{credit_section}" in body, "最上部のコストのカードは残す"


def test_in_app_report_has_no_usage_stats_section():
    src = _read("app.py")
    fn = src[src.index("def _build_report_html("):]
    fn = fn[:fn.index("\ndef ", 10)]
    for word in ("📊 利用統計", "デイリー利用者", "食事分析回数", "記録した人数"):
        assert word not in fn, f"アプリ内テスト送信版に「{word}」が戻っている"
