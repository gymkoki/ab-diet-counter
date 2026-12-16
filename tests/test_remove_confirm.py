# 写真・記録の×（🗑）を押したら「削除しますか？」を出し、「はい」のときだけ消す回帰テスト
# （オーナー指示 2026-12-12：アプリで撮った写真はカメラロールに無いので、×の押し間違いで消えると戻せない）。
import os
import re

INDEX = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "templates", "index.html")


def _html():
    with open(INDEX, encoding="utf-8") as f:
        return f.read()


def test_buttons_ask_before_removing():
    html = _html()
    assert "onclick=\"removeItem(" not in html, "×・🗑からいきなり消さない"
    assert re.search(r'class="th-remove" onclick="confirmRemoveItem\(', html), "写真の×"
    assert re.search(r'class="result-delete-btn" onclick="confirmRemoveItem\(', html), "結果カードの🗑"


def test_dialog_has_yes_and_no():
    html = _html()
    i = html.index('id="remove-confirm-overlay"')
    block = html[i:i + 1600]
    assert "削除しますか？" in block
    assert 'onclick="doRemoveConfirmed()"' in block and "はい" in block
    assert "いいえ" in block and 'onclick="closeRemoveConfirm()"' in block


def test_only_yes_removes():
    html = _html()
    fn = html[html.index("function confirmRemoveItem"):html.index("function removeItem(")]
    open_part = fn[:fn.index("function closeRemoveConfirm")]
    assert "removeItem(" not in open_part.replace("confirmRemoveItem(", ""), "確認を出すだけで消さない"
    yes = fn[fn.index("function doRemoveConfirmed"):]
    assert "removeItem(t.mealId, t.itemId)" in yes
    close = fn[fn.index("function closeRemoveConfirm"):fn.index("function doRemoveConfirmed")]
    assert "removeItem(" not in close, "「いいえ」・外側のタップでは消さない"
