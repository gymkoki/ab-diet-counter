"""ジムのプランの契約者リスト（Excel）との照合の回帰テスト（オーナー指示 2026-12-27）。

「月に1回程度、ジムのプランを契約している人の名前とメールアドレスを Excel で送るので、それに含まれている人は
無料で使えるように。それ以外の人を有料会員の対象に」。
ここで固定する約束：
  ①Excel（.xlsx）と CSV から、メールアドレスの形のセルだけを読む。名前・ファイルそのものは保存しない
  ②リストにはハッシュだけを保存する（アドレスそのものは残さない）。取り込むたびに丸ごと置き換える
  ③アドレスが1件も読めないファイルでは置き換えない（間違えたファイルで全員を有料にしない）
  ④リストにあるアドレスで登録した人は、有料化後も無料（"gym"）。それ以外・リストから外れた人は有料の対象
  ⑤管理APIは管理者だけ。鍵が無いときは取り込まない。管理画面にもアドレスは出さない
  ⑥照会に失敗しても、非会員と取り違えて解析を止めない
"""
import csv
import datetime
import io
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("ANTHROPIC_API_KEY", "sk-ant-dummy")
os.environ.setdefault("ADMIN_PASSWORD", "testpw")

import app as m  # noqa: E402
from conftest import unlock_device  # noqa: E402

ADMIN = {"X-Admin-Password": m.ADMIN_PASSWORD}
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _reset():
    m.init_db()
    conn = m._get_conn()
    try:
        cur = conn.cursor()
        for t in ("gym_roster", "email_accounts", "billing_accounts", "member_devices", "daily_b_count", "user_profile"):
            cur.execute(f"DELETE FROM {t}")
        cur.execute(f"DELETE FROM settings WHERE key={m.PH}", (m.GYM_ROSTER_META_KEY,))
        conn.commit()
    finally:
        conn.close()


@pytest.fixture(autouse=True)
def clean():
    _reset()
    yield
    _reset()


@pytest.fixture
def billing_on(monkeypatch):
    """有料化が始まった状態（Stripe の鍵あり・開始日を過ぎている・合言葉の時期も過ぎている）。"""
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_dummy")
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_test")
    monkeypatch.setattr(m, "BILLING_START", "2020-01-01")
    monkeypatch.setattr(m, "MEMBER_GATE_START", "2020-01-01")


def _xlsx(rows):
    import openpyxl
    wb = openpyxl.Workbook()
    ws = wb.active
    for r in rows:
        ws.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _upload(c, data, name="members.xlsx"):
    return c.post("/api/admin/gym-roster", headers=ADMIN, content_type="multipart/form-data",
                  data={"file": (io.BytesIO(data), name)})


def _account(uid, email):
    conn = m._get_conn()
    try:
        cur = conn.cursor()
        cur.execute(f"INSERT INTO email_accounts (email_hash, user_id, created_at) VALUES ({m.PH},{m.PH},'2026-12-01')",
                    (m._email_hash(email), uid))
        conn.commit()
    finally:
        conn.close()


def _record(uid, date=datetime.date(2019, 12, 1)):
    conn = m._get_conn()
    try:
        cur = conn.cursor()
        cur.execute(f"INSERT INTO daily_b_count (user_id,date,b_count,created_at) VALUES ({m.PH},{m.PH},{m.PH},{m.PH})",
                    (uid, date.isoformat(), 3.0, date.isoformat()))
        conn.commit()
    finally:
        conn.close()


def _roster():
    conn = m._get_conn()
    try:
        cur = conn.cursor()
        cur.execute("SELECT email_hash FROM gym_roster")
        return [r[0] for r in cur.fetchall()]
    finally:
        conn.close()


ROWS = [["氏名", "メールアドレス", "プラン"],
        ["山田 花子", "Hanako@Example.com", "メールプラン"],
        ["佐藤 一郎", " ichiro@example.jp ", "メールプラン"],
        ["鈴木 次郎", "", "メールプラン"],
        ["メモ", "連絡先：jiro@example.net（携帯）", None]]


# ── ① ② 取り込み ─────────────────────────────────────────
def test_xlsx_import_reads_only_emails_and_keeps_hashes():
    with m.app.test_client() as c:
        r = _upload(c, _xlsx(ROWS))
    d = r.get_json()
    assert r.status_code == 200 and d["roster_count"] == 3
    hashes = _roster()
    assert sorted(hashes) == sorted(m._email_hash(e) for e in ("hanako@example.com", "ichiro@example.jp", "jiro@example.net"))
    dump = m.build_db_backup_json()
    for secret in ("hanako@example.com", "山田", "佐藤", "鈴木"):
        assert secret not in dump                                     # アドレスも名前も残らない
    assert "gym_roster" in m._BACKUP_TABLES


def test_csv_import_in_shift_jis():
    buf = io.StringIO()
    w = csv.writer(buf)
    for row in ROWS[:3]:
        w.writerow(row)
    with m.app.test_client() as c:
        r = _upload(c, buf.getvalue().encode("cp932"), name="members.csv")
    assert r.status_code == 200 and r.get_json()["roster_count"] == 2


def test_import_replaces_the_whole_list():
    with m.app.test_client() as c:
        _upload(c, _xlsx(ROWS))
        r = _upload(c, _xlsx([["名前", "メール"], ["山田 花子", "hanako@example.com"]]))
    assert r.get_json()["roster_count"] == 1 and _roster() == [m._email_hash("hanako@example.com")]


# ── ③ 間違えたファイル ─────────────────────────────────────
def test_file_without_emails_does_not_wipe_the_list():
    with m.app.test_client() as c:
        _upload(c, _xlsx(ROWS))
        r = _upload(c, _xlsx([["名前"], ["山田 花子"]]))
        r2 = _upload(c, b"not an excel file at all", name="broken.xlsx")
    assert r.status_code == 400 and len(_roster()) == 3
    assert r2.status_code == 400 and len(_roster()) == 3


# ── ④ 無料・有料 ─────────────────────────────────────────
def test_listed_member_is_free_and_others_pay(billing_on):
    _record("u-gym"); _record("u-other")
    _account("u-gym", "hanako@example.com")
    _account("u-other", "someone@example.com")
    with m.app.test_client() as c:
        _upload(c, _xlsx(ROWS))
        st = c.get("/api/billing/status?user_id=u-gym").get_json()
        other = c.get("/api/billing/status?user_id=u-other").get_json()
    assert st["state"] == "gym" and st["required"] is False and st["gym"]["member"] is True
    assert other["state"] == "required" and other["required"] is True
    assert m._billing_blocked("u-gym") is None


def test_member_dropped_from_the_list_starts_to_pay(billing_on):
    _record("u-gym")
    _account("u-gym", "ichiro@example.jp")
    with m.app.test_client() as c:
        _upload(c, _xlsx(ROWS))
        assert m.billing_state("u-gym")["state"] == "gym"
        _upload(c, _xlsx([["メール"], ["hanako@example.com"]]))
    assert m.billing_state("u-gym")["state"] == "required"


def test_gym_member_can_analyze_after_billing_starts(billing_on, monkeypatch):
    _record("u-gym")
    _account("u-gym", "hanako@example.com")
    tok = unlock_device("u-gym", "tok-gym")
    called = {"n": 0}
    monkeypatch.setattr(m, "get_client", lambda: called.__setitem__("n", called["n"] + 1) or None)
    with m.app.test_client() as c:
        _upload(c, _xlsx(ROWS))
        r = c.post("/analyze-text", data={"text": "カレー", "user_id": "u-gym"}, headers={"X-Device-Token": tok})
    assert r.status_code not in (402, 403) and called["n"] == 1


def test_existing_subscription_is_still_shown_for_gym_member(billing_on):
    """先に月額プランへ申し込んだ人がジム会員になったら、契約が続いていることを画面に出す（請求が続くため）。"""
    _record("u-sub")
    _account("u-sub", "hanako@example.com")
    m._upsert_billing("u-sub", customer_id="cus_1", subscription_id="sub_1", status="active",
                      current_period_end="2026-12-20T00:00:00+09:00", cancel_at_period_end=0)
    with m.app.test_client() as c:
        _upload(c, _xlsx(ROWS))
        st = c.get("/api/billing/status?user_id=u-sub").get_json()
    assert st["state"] == "gym" and st["gym_subscription"] is True and st["can_manage"] is True
    html = open(os.path.join(ROOT, "templates", "index.html"), encoding="utf-8").read()
    assert "月額プランのお支払いが続いています" in html


# ── ⑤ 管理画面 ─────────────────────────────────────────
def test_admin_only_and_no_addresses_on_screen():
    _account("u-a", "hanako@example.com")
    conn = m._get_conn()
    try:
        conn.cursor().execute(f"INSERT INTO user_profile (user_id, display_name, updated_at) VALUES ({m.PH},'はなこ','x')", ("u-a",))
        conn.commit()
    finally:
        conn.close()
    with m.app.test_client() as c:
        assert c.get("/api/admin/gym-roster").status_code in (401, 404)
        r = c.post("/api/admin/gym-roster", content_type="multipart/form-data",
                   data={"file": (io.BytesIO(_xlsx(ROWS)), "m.xlsx")})
        assert r.status_code in (401, 404) and _roster() == []
        _upload(c, _xlsx(ROWS))
        d = c.get("/api/admin/gym-roster", headers=ADMIN).get_json()
    body = json.dumps(d, ensure_ascii=False)
    assert "@" not in body                                            # アドレスは画面に出さない
    assert d["roster_count"] == 3 and d["gym_matched"] == 1
    assert d["accounts"][0]["name"] == "はなこ" and d["accounts"][0]["gym"] is True


def test_import_needs_the_key(monkeypatch):
    monkeypatch.delenv("EMAIL_HASH_KEY")
    with m.app.test_client() as c:
        r = _upload(c, _xlsx(ROWS))
    assert r.status_code == 503 and _roster() == []


def test_admin_card_exists():
    admin = open(os.path.join(ROOT, "templates", "admin.html"), encoding="utf-8").read()
    assert "loadGymMembers()" in admin and "uploadGymRoster()" in admin and "/api/admin/gym-roster" in admin
    for gone in ("gym-signup-open", "saveGymCode", "本名"):
        assert gone not in admin[admin.index('id="gym-admin-card"'):admin.index("<!-- クレジット残高の基準 -->")]


# ── ⑥ 照会の失敗 ────────────────────────────────────────
def test_db_error_does_not_block(billing_on, monkeypatch):
    _record("u-any")

    def boom(uid):
        raise RuntimeError("db down")
    monkeypatch.setattr(m, "_is_gym_member", boom)
    assert m._gym_info_safe("u-any") == {"member": False}
    assert m._billing_blocked("u-any") is None
    with m.app.test_client() as c:
        assert c.get("/api/billing/status?user_id=u-any").get_json()["required"] is False


def test_roster_never_turns_part_of_a_cell_into_another_address():
    """「o'connor@…」を「connor@…」に切り出して別人を無料にしない。日本語がくっついたかたまりは取らない（Codex 指摘 2026-12-27）。"""
    rows = [["メール"], ["o'connor@example.com"], ["メールjiro@example.net"], ["mailto:taro@example.com"],
            ["花子 <hanako@example.com>, 次郎;jiro2@example.org"]]
    with m.app.test_client() as c:
        r = _upload(c, _xlsx(rows))
    assert r.status_code == 200
    got = set(_roster())
    want = {m._email_hash(e) for e in ("o'connor@example.com", "taro@example.com", "hanako@example.com", "jiro2@example.org")}
    assert got == want
    assert m._email_hash("connor@example.com") not in got and m._email_hash("jiro@example.net") not in got
