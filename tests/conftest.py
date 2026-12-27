"""テスト共通のヘルパー。

体重を1週間以上記録していない人は食事の解析ができない（オーナー指示 2026-09）。
そのため「解析そのもの」を試すテストは、この入口で弾かれないように
体重を1件入れてから叩く必要がある。その準備をここにまとめる。
"""
import datetime
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as m  # noqa: E402


def seed_weight(uid, days_ago=0, weight=70.0):
    """uid の体重記録を days_ago 日前の日付で1件入れる。入れた日付を返す。"""
    m.init_db()
    date = (datetime.datetime.now(m.JST).date()
            - datetime.timedelta(days=days_ago)).isoformat()
    ts = datetime.datetime.now(m.JST).isoformat()
    with m._db_lock:
        conn = m._get_conn()
        try:
            cur = conn.cursor()
            cur.execute(f"DELETE FROM daily_weight WHERE user_id={m.PH} AND date={m.PH}",
                        (uid, date))
            cur.execute(
                f"INSERT INTO daily_weight (user_id, date, weight, created_at) "
                f"VALUES ({m.PH},{m.PH},{m.PH},{m.PH})",
                (uid, date, weight, ts))
            conn.commit()
        finally:
            conn.close()
    return date


def clear_weight(uid):
    """uid の体重記録を全部消す（＝解析が止まる状態にする）。"""
    m.init_db()
    with m._db_lock:
        conn = m._get_conn()
        try:
            cur = conn.cursor()
            cur.execute(f"DELETE FROM daily_weight WHERE user_id={m.PH}", (uid,))
            conn.commit()
        finally:
            conn.close()


# ── 会員限定ゲート（2026-09-15〜）─────────────────────────────
# 解析系のテストは「合言葉」を通っていない端末として実行されるため、
# 開始日を過ぎるとゲートで弾かれて一斉に落ちてしまう。
# 既定ではゲートを無効（開始日をはるか未来に）にしておき、
# ゲート自体を試すテストだけが明示的に有効化する。
import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _member_gate_disabled_by_default(monkeypatch):
    monkeypatch.setattr(m, "MEMBER_GATE_START", "2099-01-01", raising=False)


# ── 有料化（2026-11-01〜）────────────────────────────────────
# 開始日を過ぎても解析系のテストが「申し込みが必要」で落ちないよう、
# 既定では Stripe の鍵を外しておく（＝課金の判定は何もしない）。
# 課金を試すテスト（tests/test_billing.py）だけが鍵と開始日を明示的に入れる。
@pytest.fixture(autouse=True)
def _billing_disabled_by_default(monkeypatch):
    monkeypatch.delenv("STRIPE_SECRET_KEY", raising=False)
    monkeypatch.delenv("STRIPE_WEBHOOK_SECRET", raising=False)


# ── アカウント（メールアドレスだけ・2026-12-27）──────────────────────
# メールアドレスのハッシュに使う鍵。本番では Render の環境変数に入れる。テストでは決まった値を入れておく
# （鍵が無いときの振る舞いを試すテストだけが外す）。
@pytest.fixture(autouse=True)
def _email_hash_key(monkeypatch):
    monkeypatch.setenv("EMAIL_HASH_KEY", "test-email-hash-key-0123456789abcdef")


def unlock_device(uid, token="test-token"):
    """uid の端末を「合言葉を通過済み」にする。"""
    m.init_db()
    ts = datetime.datetime.now(m.JST).isoformat()
    with m._db_lock:
        conn = m._get_conn()
        try:
            cur = conn.cursor()
            cur.execute(f"DELETE FROM member_devices WHERE user_id={m.PH}", (uid,))
            cur.execute(
                f"INSERT INTO member_devices (user_id, token, activated_at) "
                f"VALUES ({m.PH},{m.PH},{m.PH})", (uid, token, ts))
            conn.commit()
        finally:
            conn.close()
    return token


def clear_devices():
    """認証済み端末を全部消す。"""
    m.init_db()
    with m._db_lock:
        conn = m._get_conn()
        try:
            cur = conn.cursor()
            cur.execute("DELETE FROM member_devices")
            conn.commit()
        finally:
            conn.close()


@pytest.fixture(autouse=True)
def _no_revenue_autostart(monkeypatch):
    """レポートの集計（/api/admin/report-data）を叩くテストで、本物のAIに収益の提案を
    作らせに行かないようにする（別スレッドで外部へ通信してしまうため）。試すテストだけ True にする。"""
    monkeypatch.setattr(m, "REVENUE_PROPOSAL_AUTOSTART", False, raising=False)
