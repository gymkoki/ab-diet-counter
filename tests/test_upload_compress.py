# 食事写真は端末で長辺1280px・JPEG品質80に縮小してから送る回帰テスト（オーナー指示 2026-12-16）。
# サーバーはさらに長辺1024pxにそろえてからAIへ渡すため、AIが見る画像（＝費用・精度）は変わらず、送信量だけが減る。
import os
import re
import shutil
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app as m  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _html():
    with open(os.path.join(ROOT, "templates", "index.html"), encoding="utf-8") as f:
        return f.read()


def test_upload_size_and_quality():
    s = _html()
    assert re.search(r"const UPLOAD_MAX_SIDE = 1280;", s)
    assert re.search(r"const UPLOAD_JPEG_QUALITY = 0\.8;", s)
    body = re.search(r"function compressImage\(file\) \{.*?\n\}\n", s, re.S).group(0)
    assert "const MAX = UPLOAD_MAX_SIDE;" in body
    assert "let q = UPLOAD_JPEG_QUALITY;" in body
    assert "1568" not in body


def test_server_still_downsizes_below_upload_size():
    """端末の縮小（1280）はサーバーの縮小（1024）より大きい＝AIに渡る画像の大きさは端末の設定に左右されない。"""
    s = _html()
    up = int(re.search(r"const UPLOAD_MAX_SIDE = (\d+);", s).group(1))
    assert m.MAX_IMAGE_DIMENSION <= up


@pytest.mark.skipif(shutil.which("node") is None, reason="node が無い")
def test_browser_harness_finds_compress_function():
    """比較スクリプト（tools/photo_compression_browser.js）が index.html の compressImage を取り出せる。"""
    js = open(os.path.join(ROOT, "tools", "photo_compression_browser.js"), encoding="utf-8").read()
    pat = re.search(r"html\.match\((/.*/)\);", js).group(1)
    code = f"const html=require('fs').readFileSync({os.path.join(ROOT, 'templates', 'index.html')!r},'utf8');" \
           f"const m=html.match({pat});process.stdout.write(m?m[1]+','+m[2]:'none');"
    out = subprocess.run(["node", "-e", code], capture_output=True, text=True).stdout
    assert out == "1280,0.8"
