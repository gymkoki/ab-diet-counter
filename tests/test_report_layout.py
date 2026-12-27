# デイリーレポートの並び順の回帰テスト。
# オーナー指示（2026-08）：昨日の推定コストとクレジット残高はレポートの一番上に載せる。

import os
import re

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPORT = os.path.join(ROOT, "report", "send_report.py")


def _read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def test_credit_section_is_placed_first_in_body():
    """クレジット状況が本文の最初のブロックに置かれていること。"""
    src = _read(REPORT)
    body_at = src.index('<div class="body">')
    credit_at = src.index("{credit_section}", body_at)
    stats_at = src.index("{_usage_section(data)}", body_at)   # 1. 利用統計（2026-12-27 に関数へ）
    assert credit_at < stats_at, "クレジット状況が利用統計より下にあります"


def test_credit_section_appears_only_once():
    """移動漏れで二重に表示されないこと。"""
    src = _read(REPORT)
    assert src.count("{credit_section}") == 1, "クレジット状況が複数箇所に出ています"


def test_credit_heading_has_no_stale_number():
    """先頭に移動したので「6.」の通し番号が残っていないこと。"""
    src = _read(REPORT)
    assert "6. Claude API クレジット状況" not in src, "古い通し番号が残っています"


def test_cross_reference_points_upward():
    """古い「下の 6. クレジット状況を参照」が残っていないこと。
    （その参照を持っていた「5. システム・運用状況」は 2026-10-01 にレポートから外した）"""
    src = _read(REPORT)
    assert "下の「6. Claude API クレジット状況」を参照" not in src


def test_credit_section_shows_yesterday_cost_only():
    """最上部にはこの1週間のコストを出し（2026-12-27 に週次へ。以前は昨日）、クレジット残高は出さないこと（オーナー指示 2026-10-03）。"""
    src = _read(REPORT)
    start = src.index("def _credit_section")
    block = src[start:src.index("def fetch_credit_estimate", start)]
    assert "この1週間の推定コスト" in block and "この1週間のコスト" in block and "昨日のコスト（" not in block
    assert "kpi-lbl\">💳 クレジット残高" not in block
    assert "⏳ 残り日数の目安" not in block and "🔁 次の自動チャージ" not in block
