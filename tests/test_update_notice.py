"""アプリ内「アップデートお知らせ」の回帰テスト。

方針（CLAUDE.md）：お知らせを出すのはオーナーから明示的に指示があったときだけ。
そのとき No. と NOTICE_KEY を必ずセットで更新する（片方だけ変えると
既存の端末に出ない／同じ内容が二度出る、といった事故になる）。

オーナー指示 2026-08：コツ（TODAY'S TIP）はアプリ起動時ではなく、
写真の栄養解析が終わったタイミングで表示する。お知らせの上には重ねない。
"""
import os
import re

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _html():
    with open(os.path.join(ROOT, "templates", "index.html"), encoding="utf-8") as f:
        return f.read()


def test_notice_number_and_key_are_in_sync():
    """No.NN と NOTICE_KEY の版番号がずれていないこと。

    NOTICE_KEY を上げ忘れると、既存の会員には新しいお知らせが表示されない。
    """
    html = _html()
    no = re.search(r"最新アップデート No\.(\d+)", html)
    key = re.search(r"NOTICE_KEY\s*=\s*'ab-diet-notice-v(\d+)'", html)
    assert no, "お知らせの No. が見つかりません"
    assert key, "NOTICE_KEY が見つかりません"
    # 版番号の対応は No.NN ↔ v(NN+2)（過去の経緯でずれているが、差は一定に保つ）
    assert int(key.group(1)) - int(no.group(1)) == 2, (
        f"No.{no.group(1)} と NOTICE_KEY v{key.group(1)} の対応がずれています。"
        "お知らせを更新するときは両方を1つずつ上げてください"
    )


def test_notice_body_is_not_empty():
    """本文が空のまま公開されないこと。"""
    html = _html()
    m = re.search(r'最新アップデート No\.\d+</div>\s*<div[^>]*>(.*?)</div>\s*<div[^>]*>（',
                  html, re.S)
    assert m, "お知らせ本文が見つかりません"
    text = re.sub(r"<[^>]+>", "", m.group(1)).strip()
    assert len(text) >= 30, "お知らせ本文が短すぎます"


def test_daily_tip_never_covers_the_notice():
    """お知らせが出ている間は、コツをその上に重ねないこと。"""
    html = _html()
    m = re.search(r"function maybeShowDailyTip\(\)\s*\{(.*?)\n\}", html, re.S)
    assert m, "maybeShowDailyTip が見つかりません"
    body = m.group(1)
    assert "update-notice-overlay" in body, \
        "お知らせ表示中にコツを見送る処理が入っていません"


def test_notice_36_asks_for_one_photo_per_meal():
    """お知らせ No.36（オーナー指示 2026-10-03）：
    食材をなるべく1枚にまとめて撮影してほしいこと、その理由（AI料金は写真1枚ごと）を伝える。"""
    html = _html()
    m = re.search(r"最新アップデート No\.(\d+)", html)
    assert m and int(m.group(1)) >= 36
    if int(m.group(1)) != 36:
        return   # 次のお知らせに入れ替わったら、この検査は役目を終える
    body = html[m.start(): html.index("（奥松）", m.start())]
    assert "食材をまとめて1枚の写真に収まるように" in body, "お願いの本文が入っていない"
    assert "写真1枚ごと" in body and "料金" in body, "まとめて撮ってほしい理由（料金）が伝わらない"


def test_notice_37_asks_to_record_everything():
    """お知らせ No.37（オーナー指示 2026-10-10）：
    減量できている方は1日約5回・苦戦中の方は約3回写真をアップしていたこと、
    記録した分しかBカウントが数えられないこと、文章入力でもよいので正確に記録してほしいことを伝える。"""
    html = _html()
    m = re.search(r"最新アップデート No\.(\d+)", html)
    assert m and int(m.group(1)) >= 37
    if int(m.group(1)) != 37:
        return   # 次のお知らせに入れ替わったら、この検査は役目を終える
    body = html[m.start(): html.index("（奥松）", m.start())]
    text = re.sub(r"<[^>]+>", "", body)
    assert "減量できている方は1日に約5回" in text and "苦戦している方は約3回" in text
    assert "記録した分しかBカウントが数えられない" in text
    assert "文章での入力" in text and "正確に" in text
    assert "1枚にまとめて" in text, "No.36（1枚にまとめて撮影）と食い違って読めてしまう"


def test_notice_38_daily_total_matters():
    """お知らせ No.38（オーナー指示 2026-10-13「全体へのお知らせ」）：
    1食ではなく1日・1週間・1ヶ月の平均摂取量がポイントなので、食事写真をこまめにアップすると減量が決まりやすい。"""
    html = _html()
    m = re.search(r"最新アップデート No\.(\d+)", html)
    assert m and int(m.group(1)) >= 38
    if int(m.group(1)) != 38:
        return   # 次のお知らせに入れ替わったら、この検査は役目を終える
    body = html[m.start(): html.index("（奥松）", m.start())]
    text = re.sub(r"<[^>]+>", "", body)
    assert "全体へのお知らせ" in text
    assert "1日のトータル量" in text
    assert "1日単位、ひいては1週間、1ヶ月単位の平均摂取量" in text
    assert "食事写真をこまめにアップする" in text and "減量が決まりやすい" in text


def test_notice_40_gently_asks_for_more_photos():
    """お知らせ No.40（オーナー指示 2026-10-31）：減量に苦戦している場合は、写真のアップ数を増やすと
    より正確な栄養状況が分かるので、多めに食事写真をアップしてほしい。優しく温かみのある文章で。"""
    html = _html()
    m = re.search(r"最新アップデート No\.(\d+)", html)
    assert m and int(m.group(1)) >= 40
    if int(m.group(1)) != 40:
        return   # 次のお知らせに入れ替わったら、この検査は役目を終える
    body = html[m.start(): html.index("（奥松）", m.start())]
    text = re.sub(r"<[^>]+>", "", body)
    assert "体重が思うように減らない" in text
    assert "いつもより多めにアップ" in text and "栄養の状況をより正確に" in text
    assert "1枚にまとめて" in text, "No.36（1回の食事は1枚に）と食い違って読めてしまう"
    assert 'id="notice-photo-text"' in body, "前回のお知らせ（No.39）の数字が消えている"


def test_notice_41_shows_points_left_to_sticker():
    """お知らせ No.41（オーナー指示 2026-12-01）：「100ポイントでシールゲットまで、あとどれくらいまでをイラスト化して
    お知らせに出して。キーラン君のステッカーが100ポイントでもらえますという旨」。"""
    html = _html()
    m = re.search(r"最新アップデート No\.(\d+)", html)
    assert m and int(m.group(1)) >= 41
    if int(m.group(1)) != 41:
        return   # 次のお知らせに入れ替わったら、この検査は役目を終える
    body = html[m.start(): html.index("（奥松）", m.start())]
    assert "100ポイントたまると、キーラン君のステッカーをプレゼント" in body
    assert 'id="notice-sticker-card"' in body and 'id="notice-sticker-grid"' in body
    assert "chara-kieran" in body, "キーラン君のイラスト"
    assert "ジムのスタッフにお声かけください" in body
    assert "fillNoticeStickerCard();" in html
    fn = html[html.index("function _drawNoticeStickerCard"):html.index("async function fillNoticePhotoStats")]
    assert "g - p" in fn and "100ポイント達成" in fn, "あと何ポイントか／達成したときの表示"
    assert "/api/meal-points" in fn and "mergeMealPoints" in fn, "サーバーの最新のポイントで描き直す"


def test_notice_42_announces_delete_confirm_fix():
    """お知らせ No.42（オーナー指示 2026-12-12）：アプリで撮った写真の×を押し間違えても消えないよう、
    「削除しますか？」の確認を出す修正をしたことを全体に知らせる。"""
    html = _html()
    m = re.search(r"最新アップデート No\.(\d+)", html)
    assert m and int(m.group(1)) >= 42
    if int(m.group(1)) != 42:
        return   # 次のお知らせに入れ替わったら、この検査は役目を終える
    body = html[m.start(): html.index("（奥松）", m.start())]
    assert "修正しました" in body and "削除しますか？" in body and "「はい」を押したときだけ" in body


def test_notice_43_in_person_members_only():
    """お知らせ No.43（オーナー指示 2026-12-16）：対面トレーニング会員限定に調整中であること、
    対面の月額プランでない方は後日これまでどおりには使えなくなるが、有料で続けられる形を準備中であること、
    日程は後日知らせること。オーナーが確認した文面のとおりに出す。"""
    html = _html()
    m = re.search(r"最新アップデート No\.(\d+)", html)
    assert m and int(m.group(1)) >= 43
    if int(m.group(1)) != 43:
        return   # 次のお知らせに入れ替わったら、この検査は役目を終える
    body = html[m.start(): html.index("（奥松）", m.start())]
    text = re.sub(r"<[^>]+>", "", body)
    for phrase in ("ABダイエットアプリのご利用について（今後のご案内）",
                   "リオールジムで対面トレーニングを受けていただいている会員さま限定",
                   "対面トレーニングの月額プランをご契約でない方",
                   "これまでどおりの形ではアプリをご利用いただけなくなる予定",
                   "有料のサービスとしてご継続いただける形",
                   "具体的な日程や内容は、決まり次第あらためてお知らせします。",
                   "それまでは、これまでどおりご利用いただけます。",
                   "「修正希望・ご要望」からお気軽にお問い合わせください"):
        assert phrase in text, f"「{phrase}」が入っていない"


def test_notice_44_asks_members_to_register_email():
    """お知らせ No.44（オーナー指示 2026-12-27「アップデートを知らせて」）：メールアドレスの登録のお願い。
    パスワード不要・今のスマホの記録はそのまま・ジム会員様はジムのアドレスで・当面無料、を伝え、登録の欄へ移るボタンを付ける。"""
    html = _html()
    m = re.search(r"最新アップデート No\.(\d+)", html)
    assert m and int(m.group(1)) >= 44
    if int(m.group(1)) != 44:
        return   # 次のお知らせに入れ替わったら、この検査は役目を終える
    body = html[m.start(): html.index("（奥松）", m.start())]
    text = re.sub(r"<[^>]+>", "", body)
    for phrase in ("メールアドレスのご登録のお願い", "パスワードは要りません", "今お使いのスマホの記録は、そのまま残ります",
                   "ジムに登録しているメールアドレス", "当面の間は無料でご利用いただけます"):
        assert phrase in text, f"「{phrase}」が入っていない"
    assert 'onclick="goRegisterEmail()"' in html and "function goRegisterEmail()" in html
