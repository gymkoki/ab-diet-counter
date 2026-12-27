# アカウント（メールアドレスだけ・パスワードなし）の回帰テスト（オーナー指示 2026-12-27）。
#
# 「なるべく少ない情報でアカウントを作れるように」「万が一情報が流出しても被害を最小限に」「セキュリティも万全に」。
#
# 守る約束：
#   ①入れるのはメールアドレスだけ。ログインのたびに6桁のコードをメールで送る。パスワードは預からない
#   ②メールアドレスはそのまま保存しない（鍵つきのハッシュだけ）。DB・バックアップにアドレスが残らない
#   ③初めてのアドレスは「今の端末の user_id に結びつける」だけ。登録済みのアドレスなら、その記録と通行証を返す
#   ④コードの入力ミス・メールの送信は回数を制限する。登録の有無を他人に教えない
#   ⑤合言葉が有効なあいだ、新しい登録は合言葉を通った端末だけ。他人の記録には結びつけられない
#   ⑥会員に案内するまで（ACCOUNT_UI_ENABLED オフ）は新しい登録を受け付けない（登録済みの人はログインできる）
#   ⑦以前の「メール＋パスワード」のアカウントは、ハッシュの形へ移して元のアドレスとパスワードを消す
import datetime
import json
import os
import re
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app as m  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ADMIN = {"X-Admin-Password": m.ADMIN_PASSWORD}
EMAIL = "Hanako@Example.com"


def _exec(sql, params=()):
    conn = m._get_conn()
    try:
        cur = conn.cursor()
        cur.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


def _q(sql, params=()):
    conn = m._get_conn()
    try:
        cur = conn.cursor()
        cur.execute(sql, params)
        return cur.fetchall()
    finally:
        conn.close()


@pytest.fixture
def mails(monkeypatch):
    """送ったメール（宛先・件名・本文）を記録する。本物の Gmail には送らない。"""
    sent = []
    monkeypatch.setattr(m, "_send_account_mail", lambda email, subject, body: sent.append((email, subject, body)))
    return sent


def _clean():
    for t in ("email_accounts", "email_login_codes", "accounts", "account_pending", "account_reset_codes",
              "member_devices", "gym_roster"):
        _exec(f"DELETE FROM {t}")
    _exec(f"DELETE FROM daily_b_count WHERE user_id LIKE {m.PH}", ("acc-%",))
    m._login_fails.clear()
    m._mail_sends.clear()


@pytest.fixture
def client(mails, monkeypatch):
    m.init_db()
    m.app.config["TESTING"] = True
    monkeypatch.setattr(m, "ACCOUNT_UI_ENABLED", True)   # 登録の流れを試すテストは、受付をオンにして行う
    _clean()
    with m.app.test_client() as c:
        yield c
    _clean()


def _code(mails):
    return re.search(r"確認コード：(\d{6})", mails[-1][2]).group(1)


def _login(c, mails, uid, email=EMAIL, token=None):
    """コードを送ってもらい、届いたコードで確かめる。応答を返す。"""
    assert c.post("/api/account/code", json={"email": email}).status_code == 200
    headers = {"X-Device-Token": token} if token else {}
    return c.post("/api/account/verify", json={"user_id": uid, "email": email, "code": _code(mails)}, headers=headers)


def _record(uid, date="2026-10-01"):
    _exec(f"INSERT INTO daily_b_count (user_id, date, b_count, created_at) VALUES ({m.PH},{m.PH},3,{m.PH})",
          (uid, date, date))


# ── ① ② ③ 登録・ログイン ─────────────────────────────────────
def test_register_binds_current_records_and_keeps_only_a_hash(client, mails):
    _record("acc-1")
    r = _login(client, mails, "acc-1")
    d = r.get_json()
    assert r.status_code == 200 and d["user_id"] == "acc-1" and d["token"]
    assert mails[0][0] == "hanako@example.com"                     # その場で入れたアドレスへ送る（小文字にそろえる）
    rows = _q("SELECT email_hash, user_id FROM email_accounts")
    assert rows == [(m._email_hash(EMAIL), "acc-1")]
    assert "example.com" not in rows[0][0] and len(rows[0][0]) == 64   # アドレスそのものは残さない
    assert _q("SELECT COUNT(*) FROM daily_b_count WHERE user_id='acc-1'")[0][0] == 1   # 記録は動かさない
    st = client.get("/api/account/status?user_id=acc-1").get_json()
    assert st["registered"] is True and "email" not in st


def test_no_password_is_asked_or_stored(client, mails):
    r = client.post("/api/account/code", json={"email": EMAIL, "password": "secret-pass"})
    assert r.status_code == 200
    html = open(os.path.join(ROOT, "templates", "index.html"), encoding="utf-8").read()
    card = html[html.index('id="account-card"'):html.index("</div>\n  {% endif %}", html.index('id="account-card"'))]
    assert 'type="password"' not in card and "パスワードは要りません" in card


def test_backup_contains_no_plain_email(client, mails):
    _login(client, mails, "acc-1")
    dump = m.build_db_backup_json()
    assert "hanako@example.com" not in dump.lower()
    assert "email_accounts" in m._BACKUP_TABLES and "accounts" not in m._BACKUP_TABLES


def test_login_on_another_device_returns_same_records_and_shares_pass(client, mails):
    first = _login(client, mails, "acc-1").get_json()
    m._mail_sends.clear()
    r = _login(client, mails, "acc-new-phone", email="  HANAKO@example.com ")   # 大文字・空白の違いは同じ人
    d = r.get_json()
    assert r.status_code == 200 and d["user_id"] == "acc-1"
    assert d["token"] == first["token"]                              # 前の端末を締め出さない
    assert _q("SELECT COUNT(*) FROM email_accounts")[0][0] == 1


def test_fullwidth_email_is_the_same_account(client, mails):
    _login(client, mails, "acc-1")
    m._mail_sends.clear()
    d = _login(client, mails, "acc-2", email="ｈａｎａｋｏ＠ｅｘａｍｐｌｅ．ｃｏｍ").get_json()
    assert d["user_id"] == "acc-1"


def test_code_request_looks_the_same_for_known_and_unknown(client, mails):
    _login(client, mails, "acc-1")
    m._mail_sends.clear()
    a = client.post("/api/account/code", json={"email": EMAIL}).get_json()
    b = client.post("/api/account/code", json={"email": "nobody@example.com"}).get_json()
    assert a == b


def test_invalid_email_is_refused(client, mails):
    assert client.post("/api/account/code", json={"email": "not-an-email"}).status_code == 400
    assert mails == []


# ── ④ 回数の制限 ─────────────────────────────────────────
def test_wrong_code_gives_up_after_too_many_tries(client, mails):
    client.post("/api/account/code", json={"email": EMAIL})
    good = _code(mails)
    wrong = "000000" if good != "000000" else "111111"
    for _ in range(m.ACCOUNT_CODE_MAX_ATTEMPTS):
        r = client.post("/api/account/verify", json={"user_id": "acc-1", "email": EMAIL, "code": wrong})
        assert r.status_code == 400
    m._login_fails.clear()
    r = client.post("/api/account/verify", json={"user_id": "acc-1", "email": EMAIL, "code": good})
    assert r.status_code == 400                                       # 正しいコードでも、もう使えない
    assert _q("SELECT COUNT(*) FROM email_accounts")[0][0] == 0


def test_code_is_single_use_and_expires(client, mails):
    _login(client, mails, "acc-1")
    code = _code(mails)
    r = client.post("/api/account/verify", json={"user_id": "acc-1", "email": EMAIL, "code": code})
    assert r.status_code == 400                                       # 1回使ったコードはもう使えない
    m._mail_sends.clear()
    client.post("/api/account/code", json={"email": EMAIL})
    past = (datetime.datetime.now(m.JST) - datetime.timedelta(minutes=1)).isoformat()
    _exec("UPDATE email_login_codes SET expires_at=" + m.PH, (past,))
    r = client.post("/api/account/verify", json={"user_id": "acc-1", "email": EMAIL, "code": _code(mails)})
    assert r.status_code == 400


def test_ip_is_locked_after_many_wrong_codes(client, mails):
    for i in range(m.ACCOUNT_LOGIN_MAX_FAILS):
        client.post("/api/account/verify", json={"user_id": "acc-1", "email": f"x{i}@example.com", "code": "123456"})
    r = _login(client, mails, "acc-1")
    assert r.status_code == 429


def test_code_mails_are_rate_limited(client, mails):
    assert client.post("/api/account/code", json={"email": EMAIL}).status_code == 200
    assert client.post("/api/account/code", json={"email": EMAIL}).status_code == 429   # 60秒あけないと送らない
    assert len(mails) == 1


def test_code_mails_are_limited_per_ip(client, mails):
    for i in range(m.ACCOUNT_MAIL_MAX_PER_IP):
        assert client.post("/api/account/code", json={"email": f"p{i}@example.com"}).status_code == 200
    assert client.post("/api/account/code", json={"email": "last@example.com"}).status_code == 429


# ── ⑤ 他人の記録に結びつけない ────────────────────────────────
def test_register_needs_member_pass_while_gate_is_on(client, mails, monkeypatch):
    monkeypatch.setattr(m, "MEMBER_GATE_START", "2020-01-01")
    r = _login(client, mails, "acc-1")
    assert r.status_code == 403 and r.get_json().get("unlock_required")
    assert _q("SELECT COUNT(*) FROM email_accounts")[0][0] == 0


def test_cannot_register_someone_elses_records(client, mails):
    from conftest import unlock_device
    unlock_device("acc-owner", "owner-token")
    assert _login(client, mails, "acc-owner").status_code == 403
    m._mail_sends.clear()
    assert _login(client, mails, "acc-owner", token="wrong").status_code == 403
    m._mail_sends.clear()
    assert _login(client, mails, "acc-owner", token="owner-token").status_code == 200


def test_old_records_without_pass_cannot_be_claimed_after_billing(client, mails, monkeypatch):
    monkeypatch.setattr(m, "BILLING_START", "2026-11-01")
    monkeypatch.setattr(m, "_member_gate_active", lambda today=None: False)
    _record("acc-old", "2026-10-01")
    assert _login(client, mails, "acc-old").status_code == 403


def test_same_device_with_another_email_is_refused(client, mails):
    _login(client, mails, "acc-1")
    m._mail_sends.clear()
    r = _login(client, mails, "acc-1", email="other@example.com",
               token=_q("SELECT token FROM member_devices WHERE user_id='acc-1'")[0][0])
    assert r.status_code == 409


# ── ⑥ 受付前 ─────────────────────────────────────────────
def test_hidden_until_enabled(client, mails, monkeypatch):
    monkeypatch.setattr(m, "ACCOUNT_UI_ENABLED", False)
    assert client.post("/api/account/code", json={"email": EMAIL}).status_code == 200
    assert mails == []                                              # 登録の無いアドレスには送らない
    m.app.jinja_env.cache = {}
    with m.app.test_client() as c:
        html = c.get("/").get_data(as_text=True)
    assert 'id="account-card"' not in html


def test_existing_accounts_still_log_in_while_hidden(client, mails, monkeypatch):
    _login(client, mails, "acc-1")
    monkeypatch.setattr(m, "ACCOUNT_UI_ENABLED", False)
    m._mail_sends.clear()
    d = _login(client, mails, "acc-other").get_json()
    assert d["user_id"] == "acc-1"


def test_missing_or_short_key_stops_accounts(client, mails, monkeypatch):
    monkeypatch.setenv("EMAIL_HASH_KEY", "short")
    assert client.post("/api/account/code", json={"email": EMAIL}).status_code == 503
    monkeypatch.delenv("EMAIL_HASH_KEY")
    assert client.post("/api/account/code", json={"email": EMAIL}).status_code == 503
    assert client.post("/api/account/verify", json={"user_id": "a", "email": EMAIL, "code": "123456"}).status_code == 503
    assert mails == []


def test_old_password_endpoints_are_gone(client):
    for path in ("/api/account/register", "/api/account/login", "/api/account/password-reset/request"):
        assert client.post(path, json={}).status_code in (404, 405)


# ── ⑦ 以前のアカウントを移す ──────────────────────────────────
def test_password_accounts_are_migrated_and_erased(client, mails):
    _exec(f"INSERT INTO accounts (email, user_id, password_hash, created_at, updated_at) "
          f"VALUES ({m.PH},{m.PH},'pbkdf2:x','2026-11-20','2026-11-20')", ("old@example.com", "acc-old-acc"))
    m.init_db()
    assert _q("SELECT COUNT(*) FROM accounts")[0][0] == 0             # 元のアドレスとパスワードは消える
    assert _q("SELECT user_id FROM email_accounts") == [("acc-old-acc",)]
    d = _login(client, mails, "acc-some-phone", email="old@example.com").get_json()
    assert d["user_id"] == "acc-old-acc"                              # 同じアドレスのコードでログインできる


def test_migration_waits_for_the_key(client, monkeypatch):
    monkeypatch.delenv("EMAIL_HASH_KEY")
    _exec(f"INSERT INTO accounts (email, user_id, password_hash, created_at, updated_at) "
          f"VALUES ({m.PH},{m.PH},'x','x','x')", ("wait@example.com", "acc-wait"))
    m.init_db()
    assert _q("SELECT COUNT(*) FROM accounts")[0][0] == 1             # 鍵が無いあいだは消さない（移せないため）


# ── 画面・規約・管理画面 ─────────────────────────────────────
def test_settings_card_and_gate_login(monkeypatch):
    html = open(os.path.join(ROOT, "templates", "index.html"), encoding="utf-8").read()
    assert "requestAccountCode()" in html and "verifyAccountCode()" in html
    assert "/api/account/code" in html and "/api/account/verify" in html
    assert "ジムに登録しているメールアドレス" in html
    assert "openAccountLoginFromGate()" in html
    for gone in ("registerAccount", "loginAccount", "requestPasswordReset", "submitGymRegister", "gym-overlay"):
        assert gone not in html


def test_privacy_policy_describes_hashed_email():
    legal = open(os.path.join(ROOT, "templates", "legal.html"), encoding="utf-8").read()
    assert "元に戻せない形に変換して保存" in legal and "パスワードはお預かりしません" in legal
    assert "本名" not in legal


def test_admin_sees_account_count(client, mails):
    _login(client, mails, "acc-1")
    d = client.get("/api/admin/member-gate", headers=ADMIN).get_json()
    assert d["accounts"] == 1


# ── Codex の指摘（2026-12-27）への対応 ────────────────────────
def test_code_survives_until_registration_is_allowed(client, mails, monkeypatch):
    """合言葉の入力を求められても、同じコードでやり直せる（コードを先に消さない）。"""
    from conftest import unlock_device
    monkeypatch.setattr(m, "MEMBER_GATE_START", "2020-01-01")
    client.post("/api/account/code", json={"email": EMAIL})
    code = _code(mails)
    r = client.post("/api/account/verify", json={"user_id": "acc-1", "email": EMAIL, "code": code})
    assert r.status_code == 403 and r.get_json().get("unlock_required")
    tok = unlock_device("acc-1", "tok-1")                         # 合言葉を入れた
    r = client.post("/api/account/verify", json={"user_id": "acc-1", "email": EMAIL, "code": code},
                    headers={"X-Device-Token": tok})
    assert r.status_code == 200 and r.get_json()["user_id"] == "acc-1"


def test_registered_record_without_pass_still_shows_login(client, mails):
    """連携コードなどで記録だけ切り替えた端末（通行証なし）には、ログインの欄を出す。"""
    tok = _login(client, mails, "acc-1").get_json()["token"]
    own = client.get("/api/account/status?user_id=acc-1", headers={"X-Device-Token": tok}).get_json()
    other = client.get("/api/account/status?user_id=acc-1").get_json()
    assert own["registered"] and own["this_device"] is True
    assert other["registered"] and other["this_device"] is False
    html = open(os.path.join(ROOT, "templates", "index.html"), encoding="utf-8").read()
    assert "d.this_device !== false" in html


def test_old_backup_accounts_are_restored_as_hashes(client):
    old = {"columns": ["email", "user_id", "password_hash", "created_at", "updated_at"],
           "rows": [["Old@Example.com", "acc-restored", "pbkdf2:x", "2026-11-20", "2026-11-20"]]}
    conn = m._get_conn()
    try:
        cur = conn.cursor()
        res = m._restore_legacy_accounts(cur, old)
        conn.commit()
    finally:
        conn.close()
    assert res["inserted"] == 1
    assert _q("SELECT email_hash, user_id FROM email_accounts") == [(m._email_hash("old@example.com"), "acc-restored")]
    assert _q("SELECT COUNT(*) FROM accounts")[0][0] == 0             # 平文は入れない
    src = open(os.path.join(ROOT, "app.py"), encoding="utf-8").read()
    assert "_restore_legacy_accounts(cur, (dump.get(\"tables\") or {}).get(\"accounts\"))" in src
