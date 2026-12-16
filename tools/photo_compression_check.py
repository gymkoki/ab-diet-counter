"""食事写真の端末側の縮小・圧縮を変えたときに、AIの推定と費用が変わらないかを確かめるスクリプト。
（オーナー指示 2026-12-16：「長辺1280px・JPEG品質80に縮小してから送る。10枚程度で前後を比べて」）

流れ（アプリと同じ処理を通す）：
  ① 元の写真 → 実際のブラウザで index.html の compressImage()（旧：長辺1568・品質85／新：長辺1280・品質80）
  ② → サーバーの prepare_image_for_api()（長辺1024・品質85にそろえる）＝ AI が実際に見る画像
  ③ → /analyze（ANALYSIS_PROMPT・本番と同じモデル）で解析し、Bカウント・タンパク質・野菜を比べる

AIの揺らぎ（同じ画像でも毎回少し違う）と区別するため、旧設定は2回解析し
「旧1回目 vs 旧2回目」（揺らぎ）と「旧1回目 vs 新」（設定の差）を並べる。

使い方：
  python3 tools/photo_compression_check.py <写真のフォルダ> [--no-ai] [--out <作業フォルダ>]

  ・ANTHROPIC_API_KEY があれば③まで行う（1枚3回の解析＋トークン数の確認。10枚でおよそ30回）。
    無ければ①②（送信量・AIが見る画像の大きさと画質の差）だけ。
  ・会員の写真を使うときは、リポジトリの外のフォルダを指定すること（リポジトリは公開）。
    結果の表にも写真そのものは出さない（ファイル名と数字だけ）。
"""
import argparse
import base64
import io
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

# 本番のDBや課金の設定に触れないよう、ローカルの SQLite だけを使う。
# app.py は読み込み時に .env を override=True で読み直すため、先に .env を（上書きせずに）読んでから
# DB・課金の設定を外し、app の読み直しを止める（止めないと外した設定が戻り、そのDBに接続してしまう）。
import dotenv  # noqa: E402
dotenv.load_dotenv(os.path.join(ROOT, ".env"), override=False)   # APIキーなどは .env のものを使ってよい
for _k in ("DATABASE_URL", "STRIPE_SECRET_KEY", "STRIPE_WEBHOOK_SECRET", "BILLING_START"):
    os.environ.pop(_k, None)
dotenv.load_dotenv = lambda *a, **k: False

import app as m  # noqa: E402
assert not m._DATABASE_URL, "比較スクリプトが本番のDBを見ている"
from PIL import Image  # noqa: E402

# 1ドルあたりの円（費用の目安の換算用）
JPY_PER_USD = float(os.environ.get("JPY_PER_USD", "150"))
# 解析モデルの入力単価（$/100万トークン）。Sonnet 5 / 5.5 とも $2
INPUT_USD_PER_MTOK = {"claude-sonnet-5": 2.0, "claude-sonnet-5-5": 2.0}


def _psnr(a_bytes, b_bytes):
    """AIが見る2枚の画像の差（PSNR・dB）。大きいほど同じ。40dB以上は見た目でほぼ区別できない。"""
    import numpy as np
    a = Image.open(io.BytesIO(a_bytes)).convert("RGB")
    b = Image.open(io.BytesIO(b_bytes)).convert("RGB")
    if a.size != b.size:
        b = b.resize(a.size, Image.LANCZOS)
    x = np.asarray(a, dtype=np.float64)
    y = np.asarray(b, dtype=np.float64)
    mse = float(((x - y) ** 2).mean())
    return float("inf") if mse == 0 else 10 * math.log10(255.0 ** 2 / mse)


def _ai_input(path):
    """サーバーと同じ処理で、AIに渡す画像（JPEGのバイト列）を作る。"""
    with open(path, "rb") as f:
        b64, _media = m.prepare_image_for_api(f.read(), "image/jpeg")
    return base64.b64decode(b64)


def _image_tokens(client, model, jpeg_bytes):
    """画像1枚ぶんの入力トークン数（count_tokens の差分で測る）。"""
    b64 = base64.standard_b64encode(jpeg_bytes).decode()
    text = {"type": "text", "text": "x"}
    with_img = client.messages.count_tokens(model=model, messages=[{"role": "user", "content": [
        {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": b64}}, text]}])
    without = client.messages.count_tokens(model=model, messages=[{"role": "user", "content": [text]}])
    return with_img.input_tokens - without.input_tokens


def _analyze(flask_client, path):
    """アプリの /analyze をそのまま呼ぶ（端末で縮小済みの写真を送る＝会員の送信と同じ）。"""
    with open(path, "rb") as f:
        res = flask_client.post("/analyze", data={"image": (io.BytesIO(f.read()), os.path.basename(path), "image/jpeg")},
                                content_type="multipart/form-data")
    body = res.get_json(silent=True) or {}
    if res.status_code != 200 or "error" in body:
        return {"error": f"{res.status_code} {str(body.get('error'))[:60]}"}
    return {"b": body.get("total_b_count"), "p": body.get("total_protein_g"), "v": body.get("total_veg_g"),
            "foods": [str(fd.get("name") or "")[:20] for fd in body.get("foods") or [] if isinstance(fd, dict)]}


def _fmt(v, nd=1):
    return "—" if v is None else (f"{v:.{nd}f}" if isinstance(v, float) else str(v))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("photos")
    ap.add_argument("--out", default=None)
    ap.add_argument("--no-ai", action="store_true")
    args = ap.parse_args()

    out = args.out or tempfile.mkdtemp(prefix="photo-compress-")
    subprocess.run(["node", os.path.join(ROOT, "tools", "photo_compression_browser.js"), args.photos, out], check=True)
    with open(os.path.join(out, "manifest.json"), encoding="utf-8") as f:
        manifest = json.load(f)
    v_old, v_new = manifest["variants"]["old"], manifest["variants"]["new"]

    use_ai = bool(os.environ.get("ANTHROPIC_API_KEY")) and not args.no_ai
    model = m._analysis_model()
    client = m.get_client() if use_ai else None
    flask_client = None
    if use_ai:
        m.MEMBER_GATE_START = "2099-01-01"   # ローカルの確認用（合言葉の通行証なしで /analyze を通す）
        m.init_db()
        flask_client = m.app.test_client()

    rows = []
    for p in manifest["photos"]:
        po, pn = os.path.join(out, p["out"]["old"]["file"]), os.path.join(out, p["out"]["new"]["file"])
        ai_o, ai_n = _ai_input(po), _ai_input(pn)
        row = {
            "name": p["name"], "orig_kb": p["original_bytes"] / 1024,
            "up_old_kb": p["out"]["old"]["bytes"] / 1024, "up_new_kb": p["out"]["new"]["bytes"] / 1024,
            "ai_old_px": Image.open(io.BytesIO(ai_o)).size, "ai_new_px": Image.open(io.BytesIO(ai_n)).size,
            "psnr": _psnr(ai_o, ai_n),
        }
        if use_ai:
            row["tok_old"] = _image_tokens(client, model, ai_o)
            row["tok_new"] = _image_tokens(client, model, ai_n)
            row["old1"] = _analyze(flask_client, po)
            row["old2"] = _analyze(flask_client, po)
            row["new"] = _analyze(flask_client, pn)
        rows.append(row)
        print(f"  done: {p['name']}", file=sys.stderr)

    print(f"### 縮小の設定\n- 旧：長辺 {v_old['maxSide']}px・JPEG 品質 {v_old['quality']}\n"
          f"- 新：長辺 {v_new['maxSide']}px・JPEG 品質 {v_new['quality']}\n"
          f"- サーバーは受け取った写真を長辺 {m.MAX_IMAGE_DIMENSION}px・品質 {m.JPEG_QUALITY} にそろえてから AI に渡す\n")
    print("### 送信量と、AIが見る画像\n")
    print("| 写真 | 元 KB | 送信 旧 KB | 送信 新 KB | 減少 | AIが見る画像 旧 | 新 | 旧と新の差 PSNR |")
    print("|---|---:|---:|---:|---:|---|---|---:|")
    for r in rows:
        print(f"| {r['name']} | {r['orig_kb']:.0f} | {r['up_old_kb']:.0f} | {r['up_new_kb']:.0f} | "
              f"{(1 - r['up_new_kb'] / r['up_old_kb']) * 100:.0f}% | {r['ai_old_px'][0]}×{r['ai_old_px'][1]} | "
              f"{r['ai_new_px'][0]}×{r['ai_new_px'][1]} | {r['psnr']:.1f} dB |")
    tot_o = sum(r["up_old_kb"] for r in rows)
    tot_n = sum(r["up_new_kb"] for r in rows)
    if rows:
        print(f"\n送信量の合計：旧 {tot_o:.0f} KB → 新 {tot_n:.0f} KB（{(1 - tot_n / tot_o) * 100:.0f}% 減）。"
              f"AIが見る画像の大きさが同じ写真：{sum(r['ai_old_px'] == r['ai_new_px'] for r in rows)}/{len(rows)} 枚。"
              f"PSNR の平均 {sum(r['psnr'] for r in rows) / len(rows):.1f} dB。")

    if not use_ai:
        print("\n（AIでの解析の比較は、ANTHROPIC_API_KEY が無いため行っていない）")
        return

    print(f"\n### AIの推定（{model}）：旧1回目／旧2回目（同じ画像の揺らぎ）／新\n")
    print("| 写真 | 画像トークン 旧 | 新 | B 旧1 | 旧2 | 新 | タンパク質g 旧1 | 旧2 | 新 | 野菜g 旧1 | 旧2 | 新 |")
    print("|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
    diffs = {"b": [[], []], "p": [[], []], "v": [[], []]}
    for r in rows:
        o1, o2, n = r["old1"], r["old2"], r["new"]
        cells = []
        for k in ("b", "p", "v"):
            cells += [_fmt(o1.get(k)), _fmt(o2.get(k)), _fmt(n.get(k))]
            if all(isinstance(x.get(k), (int, float)) for x in (o1, o2, n)):
                diffs[k][0].append(abs(o2[k] - o1[k]))
                diffs[k][1].append(abs(n[k] - o1[k]))
        print(f"| {r['name']} | {r['tok_old']} | {r['tok_new']} | " + " | ".join(cells) + " |")
        for tag, x in (("旧1", o1), ("旧2", o2), ("新", n)):
            if "error" in x:
                print(f"|  ↳ {tag} 失敗：{x['error']} |||||||||||||")
    print("\n| 項目 | 揺らぎ（旧1と旧2の差の平均） | 設定の差（旧1と新の差の平均） |\n|---|---:|---:|")
    for k, label in (("b", "Bカウント"), ("p", "タンパク質 g"), ("v", "野菜 g")):
        a, b = diffs[k]
        if a:
            print(f"| {label} | {sum(a) / len(a):.2f} | {sum(b) / len(b):.2f} |")
    dt = [r["tok_new"] - r["tok_old"] for r in rows]
    price = INPUT_USD_PER_MTOK.get(model, 2.0)
    avg_dt = sum(dt) / len(dt)
    print(f"\n画像トークンの差（新 − 旧）の平均：{avg_dt:+.1f} トークン/枚 → "
          f"1回の解析あたり {avg_dt * price / 1e6 * JPY_PER_USD:+.3f} 円（入力 ${price}/100万トークン・1ドル{JPY_PER_USD:.0f}円）。")


if __name__ == "__main__":
    main()
