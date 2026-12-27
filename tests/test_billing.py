"""有料化（月額1,100円・Stripe）の回帰テスト（オーナー指示 2026-10-13）。

ここで固定する不変条件：
  ①Stripeの鍵が無い／開始日前／緊急停止中は、誰も止めない・会員に何も表示しない
  ②開始日以降、既存の会員（開始日前に記録がある人）は申し込まないと解析できない（無料期間なし）
  ③初めて使う人は、最初に使った日から7日間は無料（2026-10-31 に3日→7日）
  ④申し込み済み（active / trialing / past_due）は使える。解約で期間が終わったら止まる
  ⑤判定中にDBが壊れていても止めない
  ⑥AIを呼ぶ4つの入口すべてで、AIを呼ぶ前に止める
  ⑦Stripeからの通知は署名を確かめ、支払い状況に反映する
  ⑧申し込みは利用規約・プライバシーポリシーへの同意が必須
  ⑨特商法・規約・プライバシーのページが開ける／管理APIは管理者だけ
"""
import datetime
import io
import json
import os
import re
import sys
import types

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("ANTHROPIC_API_KEY", "sk-ant-dummy")
os.environ.setdefault("ADMIN_PASSWORD", "testpw")

import app as m  # noqa: E402

ADMIN = {"X-Admin-Password": m.ADMIN_PASSWORD}
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
START = datetime.date(2026, 11, 1)


def _reset():
    m.init_db()
    conn = m._get_conn()
    try:
        cur = conn.cursor()
        for t in ("billing_accounts", "daily_b_count", "daily_weight", "daily_meals",
                  "daily_nutrition", "usage_log", "email_accounts"):
            cur.execute(f"DELETE FROM {t}")
        cur.execute("DELETE FROM settings WHERE key IN ('billing_preorder_open','billing_disabled','legal_business_info')")
        conn.commit()
    finally:
        conn.close()


def _account(uid, email="member@example.com"):
    """お申し込みはアカウントから（2026-11-10）。テスト用にアカウントを1つ作る（メールはハッシュだけ・2026-12-27）。"""
    conn = m._get_conn()
    try:
        cur = conn.cursor()
        cur.execute(f"INSERT INTO email_accounts (email_hash,user_id,created_at) "
                    f"VALUES ({m.PH},{m.PH},'x')", (m._email_hash(email), uid))
        conn.commit()
    finally:
        conn.close()


@pytest.fixture
def on(monkeypatch):
    """Stripe の鍵あり・開始日 2026-11-01 の状態にする。"""
    _reset()
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_dummy")
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_test")
    monkeypatch.setattr(m, "BILLING_START", START.isoformat())
    yield
    _reset()


def _record(uid, date):
    conn = m._get_conn()
    try:
        cur = conn.cursor()
        cur.execute(f"INSERT INTO daily_b_count (user_id,date,b_count,created_at) VALUES ({m.PH},{m.PH},{m.PH},{m.PH})",
                    (uid, date.isoformat(), 3.0, date.isoformat()))
        conn.commit()
    finally:
        conn.close()


# ── ① 何もしない条件 ──────────────────────────────────────
def test_off_without_stripe_key():
    _reset()
    st = m.billing_state("u-x", today=datetime.date(2026, 12, 1))
    assert st["state"] == "off" and st["required"] is False and st["enabled"] is False


def test_off_without_webhook_secret(on, monkeypatch):
    """Webhook が無いと支払いが記録されず払った会員まで止まるので、片方だけなら何もしない。"""
    monkeypatch.delenv("STRIPE_WEBHOOK_SECRET")
    _record("u-old", datetime.date(2026, 9, 1))
    assert m.billing_state("u-old", today=datetime.date(2026, 11, 2))["state"] == "off"


def test_off_before_start(on):
    _record("u-old", datetime.date(2026, 9, 1))
    st = m.billing_state("u-old", today=datetime.date(2026, 10, 31))
    assert st["state"] == "off" and not st["required"]


def test_off_when_emergency_stopped(on):
    m._set_setting(m.BILLING_DISABLED_KEY, "1")
    _record("u-old", datetime.date(2026, 9, 1))
    assert m.billing_state("u-old", today=datetime.date(2026, 11, 2))["state"] == "off"


def test_broken_start_date_disables(on, monkeypatch):
    monkeypatch.setattr(m, "BILLING_START", "2026-13-40")
    assert m._billing_active(datetime.date(2027, 1, 1)) is False


# ── ② 既存の会員は無料期間なし ─────────────────────────────
def test_existing_member_must_pay_from_start(on):
    _record("u-old", datetime.date(2026, 9, 1))
    st = m.billing_state("u-old", today=START)
    assert st["state"] == "required" and st["required"] is True


# ── ③ 初めての人は7日間無料 ───────────────────────────────
def test_new_user_gets_seven_free_days(on):
    assert m.BILLING_TRIAL_DAYS == 7, "無料期間はオーナー指示で7日間（2026-10-31）"
    first = datetime.date(2026, 11, 5)
    _record("u-new", first)
    for d in range(7):
        st = m.billing_state("u-new", today=first + datetime.timedelta(days=d))
        assert st["state"] == "trial", f"{d}日目なのに無料期間ではない"
        assert st["trial_ends"] == "2026-11-12"
    assert m.billing_state("u-new", today=first + datetime.timedelta(days=7))["state"] == "required"


def test_brand_new_user_without_records_starts_trial_today(on):
    st = m.billing_state("u-blank", today=datetime.date(2026, 11, 10))
    assert st["state"] == "trial"
    # 2回目以降も同じ日を起点にする（開くたびに無料期間が延びない）
    assert m.billing_state("u-blank", today=datetime.date(2026, 11, 16))["state"] == "trial"
    assert m.billing_state("u-blank", today=datetime.date(2026, 11, 17))["state"] == "required"


# ── ④ 申し込み済みは使える ────────────────────────────────
@pytest.mark.parametrize("status,allowed", [
    ("active", True), ("trialing", True), ("past_due", True),
    ("canceled", False), ("unpaid", False), ("incomplete_expired", False),
])
def test_subscription_status(on, status, allowed):
    _record("u-sub", datetime.date(2026, 9, 1))
    m._upsert_billing("u-sub", customer_id="cus_1", subscription_id="sub_1", status=status,
                      current_period_end="2026-12-01T00:00:00+09:00", cancel_at_period_end=0)
    st = m.billing_state("u-sub", today=datetime.date(2026, 11, 2))
    assert (st["state"] == "subscribed") is allowed
    assert st["required"] is (not allowed)
    assert st["can_manage"] is True


def test_preorder_only_when_owner_opens_it(on):
    _record("u-old", datetime.date(2026, 9, 1))
    assert m.billing_state("u-old", today=datetime.date(2026, 10, 25))["state"] == "off"
    m._set_setting(m.BILLING_PREORDER_KEY, "1")
    st = m.billing_state("u-old", today=datetime.date(2026, 10, 25))
    assert st["state"] == "preorder" and st["required"] is False


# ── ⑤ DBが壊れていても止めない ─────────────────────────────
def test_db_error_does_not_block(on, monkeypatch):
    monkeypatch.setattr(m, "_billing_active", lambda today=None: True)

    def boom(*a, **k):
        raise RuntimeError("db down")
    monkeypatch.setattr(m, "billing_state", boom)
    with m.app.test_request_context():
        assert m._billing_blocked("u-any") is None


# ── ⑥ AIを呼ぶ入口で止める ─────────────────────────────────
@pytest.mark.parametrize("path,form", [
    ("/analyze", {"image": (io.BytesIO(b"x"), "a.jpg")}),
    ("/reanalyze", {"correction": "白米→75g"}),
    ("/analyze-text", {"text": "カレー"}),
    ("/estimate-nutrition", {"text": "カレー"}),
])
def test_ai_endpoints_blocked_before_calling_ai(on, monkeypatch, path, form):
    monkeypatch.setattr(m, "_billing_active", lambda today=None: True)
    _record("u-old", datetime.date(2026, 9, 1))
    called = {"n": 0}

    def fake_client():
        called["n"] += 1
        return None
    monkeypatch.setattr(m, "get_client", fake_client)
    with m.app.test_client() as c:
        r = c.post(path, data=dict(form, user_id="u-old"), content_type="multipart/form-data")
    assert r.status_code == 402, f"{path} が止まっていない"
    assert r.get_json()["billing_required"] is True
    assert called["n"] == 0, f"{path} が止める前にAIの準備をしている"


def test_ai_endpoints_pass_when_billing_off(monkeypatch):
    _reset()
    called = {"n": 0}
    monkeypatch.setattr(m, "get_client", lambda: called.__setitem__("n", called["n"] + 1) or None)
    with m.app.test_client() as c:
        r = c.post("/analyze-text", data={"text": "カレー", "user_id": "u-x"})
    assert r.status_code != 402 and called["n"] == 1


# ── ⑦ Stripeからの通知 ────────────────────────────────────
class _FakeStripe:
    def __init__(self, event, sub=None, fail_sig=False):
        self._event, self._sub, self._fail = event, sub, fail_sig
        outer = self

        class Webhook:
            @staticmethod
            def construct_event(payload, sig, secret):
                if outer._fail or secret != "whsec_test":
                    raise ValueError("bad signature")
                return outer._event

        class Subscription:
            @staticmethod
            def retrieve(sid):
                return outer._sub

        self.Webhook, self.Subscription = Webhook, Subscription


def _post_webhook(monkeypatch, fake):
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_test")
    monkeypatch.setattr(m, "_stripe_lib", lambda: fake)
    with m.app.test_client() as c:
        return c.post("/api/stripe/webhook", data=b"{}", headers={"Stripe-Signature": "t=1,v1=x"})


def test_webhook_rejects_bad_signature(on, monkeypatch):
    r = _post_webhook(monkeypatch, _FakeStripe({}, fail_sig=True))
    assert r.status_code == 400


def test_webhook_checkout_completed_activates(on, monkeypatch):
    period_end = int(datetime.datetime(2026, 12, 1, tzinfo=m.JST).timestamp())
    sub = {"id": "sub_9", "customer": "cus_9", "status": "active", "cancel_at_period_end": False,
           "metadata": {"user_id": "u-pay"},
           "items": {"data": [{"current_period_end": period_end}]}}
    event = {"type": "checkout.session.completed", "data": {"object": {
        "client_reference_id": "u-pay", "customer": "cus_9", "subscription": "sub_9",
        "customer_details": {"email": "pay@example.com"}}}}
    r = _post_webhook(monkeypatch, _FakeStripe(event, sub))
    assert r.status_code == 200
    row = m._billing_row("u-pay")
    assert row["status"] == "active" and row["customer_id"] == "cus_9"
    assert not row["email"]          # 支払いのメールアドレスは Stripe が持つ。こちらには残さない（2026-12-27）
    assert row["current_period_end"].startswith("2026-12-01")
    _record("u-pay", datetime.date(2026, 9, 1))
    assert m.billing_state("u-pay", today=datetime.date(2026, 11, 2))["state"] == "subscribed"


def test_webhook_subscription_deleted_stops_access(on, monkeypatch):
    m._upsert_billing("u-c", customer_id="cus_c", subscription_id="sub_c", status="active")
    event = {"type": "customer.subscription.deleted", "data": {"object": {
        "id": "sub_c", "customer": "cus_c", "status": "canceled", "metadata": {}}}}
    assert _post_webhook(monkeypatch, _FakeStripe(event)).status_code == 200
    assert m._billing_row("u-c")["status"] == "canceled"


# ── ⑧ 申し込み ────────────────────────────────────────────
class _FakeCheckout:
    def __init__(self):
        self.params = None
        outer = self

        class Session:
            @staticmethod
            def create(**kw):
                outer.params = kw
                return types.SimpleNamespace(url="https://checkout.stripe.com/c/test")

        self.checkout = types.SimpleNamespace(Session=Session)


def test_checkout_requires_consent(on, monkeypatch):
    monkeypatch.setattr(m, "_billing_active", lambda today=None: True)
    with m.app.test_client() as c:
        r = c.post("/api/billing/checkout", json={"user_id": "u-1", "agree": False})
    assert r.status_code == 400 and "同意" in r.get_json()["error"]


def test_checkout_creates_monthly_1100_yen(on, monkeypatch):
    _account("u-1")
    fake = _FakeCheckout()
    monkeypatch.setattr(m, "_stripe_lib", lambda: fake)
    monkeypatch.setattr(m, "_billing_active", lambda today=None: True)
    with m.app.test_client() as c:
        r = c.post("/api/billing/checkout", json={"user_id": "u-1", "agree": True})
    assert r.status_code == 200 and r.get_json()["url"].startswith("https://checkout.stripe.com")
    p = fake.params
    pd = p["line_items"][0]["price_data"]
    assert p["mode"] == "subscription" and pd["currency"] == "jpy"
    assert pd["unit_amount"] == 1100 and pd["recurring"]["interval"] == "month"
    assert p["client_reference_id"] == "u-1"
    assert "解約" in p["custom_text"]["submit"]["message"]


def _future_start(monkeypatch):
    """「開始日前」を試すテスト用に、開始日を常に未来へ置く（固定の START は 2026-11-01 を過ぎると過去になる）。"""
    future = datetime.datetime.now(m.JST).date() + datetime.timedelta(days=30)
    monkeypatch.setattr(m, "BILLING_START", future.isoformat())
    return future


def test_checkout_closed_before_start_unless_preorder(on, monkeypatch):
    _future_start(monkeypatch)
    with m.app.test_client() as c:
        r = c.post("/api/billing/checkout", json={"user_id": "u-1", "agree": True})
    assert r.status_code == 403


def test_preorder_first_charge_on_start_date(on, monkeypatch):
    _account("u-1")
    fake = _FakeCheckout()
    monkeypatch.setattr(m, "_stripe_lib", lambda: fake)
    monkeypatch.setattr(m, "_billing_preorder_open", lambda today=None: True)
    start = _future_start(monkeypatch)
    with m.app.test_client() as c:
        r = c.post("/api/billing/checkout", json={"user_id": "u-1", "agree": True})
    assert r.status_code == 200
    trial_end = fake.params["subscription_data"]["trial_end"]
    assert datetime.datetime.fromtimestamp(trial_end, m.JST).date() == start


# ── ⑨ ページと管理API ─────────────────────────────────────
@pytest.mark.parametrize("page,text", [
    ("tokushoho", "特定商取引法に基づく表記"), ("terms", "利用規約"), ("privacy", "プライバシーポリシー"),
])
def test_legal_pages_render(page, text):
    _reset()
    with m.app.test_client() as c:
        r = c.get(f"/legal/{page}")
    body = r.get_data(as_text=True)
    assert r.status_code == 200 and text in body
    assert "1,100円" in body or page == "privacy"


def test_tokushoho_shows_owner_info_and_disclosure_note():
    _reset()
    m._set_setting(m.LEGAL_INFO_KEY, json.dumps({"seller_name": "テスト事業者", "manager_name": "奥松",
                                                 "email": "info@example.com"}))
    with m.app.test_client() as c:
        body = c.get("/legal/tokushoho").get_data(as_text=True)
    assert "テスト事業者" in body and "奥松" in body and "info@example.com" in body
    assert "ご請求があれば遅滞なく開示いたします" in body   # 住所・電話が空欄のとき
    _reset()


def test_privacy_discloses_foreign_providers():
    _reset()
    with m.app.test_client() as c:
        body = c.get("/legal/privacy").get_data(as_text=True)
    for name in ("Anthropic", "Stripe", "アメリカ合衆国"):
        assert name in body


def test_admin_billing_api_requires_admin():
    _reset()
    with m.app.test_client() as c:
        assert c.get("/api/admin/billing").status_code == 404
        assert c.post("/api/admin/billing/settings", json={"disabled": True}).status_code == 404
        r = c.get("/api/admin/billing", headers=ADMIN)
        assert r.status_code == 200 and r.get_json()["price_jpy"] == 1100


# ── 会員の画面：開始前は何も出ない ──────────────────────────
def test_member_ui_hidden_until_enabled():
    html = open(os.path.join(ROOT, "templates", "index.html"), encoding="utf-8").read()
    assert re.search(r'id="billing-overlay" style="display:none', html)
    assert re.search(r'id="billing-card" style="display:none', html)
    # state が off のときはカードを隠し、申し込み画面は required のときだけ自動で出す
    assert "if (!st || st.state === 'off') { card.style.display = 'none'; return; }" in html
    assert "if (_billingState && _billingState.required) openBillingOverlay(false);" in html


def test_preorder_sentence_only_before_start(monkeypatch):
    _reset()
    monkeypatch.setattr(m, "BILLING_START", "2099-11-01")
    with m.app.test_client() as c:
        assert "より前にお申し込みの場合" in c.get("/legal/tokushoho").get_data(as_text=True)
    monkeypatch.setattr(m, "BILLING_START", "2020-11-01")
    with m.app.test_client() as c:
        assert "より前にお申し込みの場合" not in c.get("/legal/tokushoho").get_data(as_text=True)


# ── ⑩ サービス紹介ページ（Stripeの審査用） ───────────────────
def test_service_page_is_public_and_shows_price_and_cancellation():
    """審査の担当者が合言葉なしで、何を・いくらで・どう解約できるかを確かめられること。"""
    _reset()
    m._set_setting(m.LEGAL_INFO_KEY, json.dumps({"seller_name": "テスト事業者", "email": "info@example.com"}))
    with m.app.test_client() as c:
        r = c.get("/service")
    body = r.get_data(as_text=True)
    assert r.status_code == 200
    assert "月額 1,100円" in body and "（税込）" in body
    assert "7日間、無料" in body and "解約" in body
    assert "テスト事業者" in body and "info@example.com" in body
    for href in ("/legal/tokushoho", "/legal/terms", "/legal/privacy"):
        assert f'href="{href}"' in body
    _reset()


def test_member_app_does_not_link_service_page():
    """会員のアプリからはリンクしない（有料化の告知にならないように）。"""
    html = open(os.path.join(ROOT, "templates", "index.html"), encoding="utf-8").read()
    assert "/service" not in html


# ── ⑪ 有料化の延期（オーナー指示 2026-10-31「まだやめとく。明日以降も普段通り使えるように」） ──
def test_start_date_defaults_to_undecided():
    """既定の開始日は「未定」。日付を入れ直さない限り、Stripe の鍵があっても課金は始まらない。"""
    src = open(os.path.join(ROOT, "app.py"), encoding="utf-8").read()
    assert re.search(r'BILLING_START\s*=\s*os\.environ\.get\("BILLING_START",\s*""\)', src)


@pytest.fixture
def postponed(monkeypatch):
    """本番と同じく Stripe の鍵・Webhook がそろっていて、開始日が未定の状態。"""
    _reset()
    monkeypatch.setenv("STRIPE_SECRET_KEY", "rk_live_dummy")
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_live")
    monkeypatch.setattr(m, "BILLING_START", "")
    yield
    _reset()


def test_postponed_nobody_is_blocked_on_or_after_nov_1(postponed, monkeypatch):
    _record("u-old", datetime.date(2026, 9, 1))
    for day in (datetime.date(2026, 11, 1), datetime.date(2026, 12, 15)):
        assert m._billing_active(day) is False
        st = m.billing_state("u-old", today=day)
        assert st["state"] == "off" and st["required"] is False and st["start_date"] is None
    called = {"n": 0}
    monkeypatch.setattr(m, "get_client", lambda: called.__setitem__("n", called["n"] + 1) or None)
    with m.app.test_client() as c:
        r = c.post("/analyze-text", data={"text": "カレー", "user_id": "u-old"})
    assert r.status_code != 402 and called["n"] == 1


def test_postponed_preview_shows_nothing_and_cannot_subscribe(postponed, monkeypatch):
    """未定のまま申し込むと、その場で請求される申し込みになってしまうので受け付けない（オーナーの画面確認でも）。"""
    fake = _FakeCheckout()
    monkeypatch.setattr(m, "_stripe_lib", lambda: fake)
    assert m.billing_state("u-owner", preview=True)["state"] == "off"
    with m.app.test_client() as c:
        r = c.post("/api/billing/checkout", json={"user_id": "u-owner", "agree": True, "preview": True})
    assert r.status_code == 403 and fake.params is None


def test_postponed_preorder_switch_does_nothing(postponed):
    m._set_setting(m.BILLING_PREORDER_KEY, "1")
    assert m._billing_preorder_open(datetime.date(2026, 10, 31)) is False


def test_admin_card_says_postponed():
    html = open(os.path.join(ROOT, "templates", "admin.html"), encoding="utf-8").read()
    assert "延期中（開始日は未定" in html


def test_revenue_prompt_knows_billing_is_postponed():
    assert "開始は延期中" in m.REVENUE_PROPOSAL_PROMPT
    assert "2026-11-01から月額" not in m.REVENUE_PROPOSAL_PROMPT
