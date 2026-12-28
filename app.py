import os
import io
import gc
import re
import gzip
import base64
import json
import time
import math
import random
import hmac
import hashlib
import secrets
import unicodedata
import datetime
import threading
import traceback
import smtplib
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.mime.base import MIMEBase
from email.header import Header
from email import encoders
from werkzeug.security import generate_password_hash, check_password_hash
from functools import wraps
from flask import Flask, render_template, request, jsonify, Response, send_from_directory
import anthropic
from dotenv import load_dotenv, set_key

try:
    from PIL import Image
except ImportError:
    Image = None

ENV_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
load_dotenv(ENV_PATH, override=True)
app = Flask(__name__)

# このプロセスが起動した時刻。/api/status と管理画面で「起動からの経過時間」を出し、
# ワーカーが頻繁に再起動していないか（＝アプリが度々応答不能になっていないか）を見るために使う。
_PROCESS_STARTED_AT = time.time()

# アップロード上限（メモリ保護）。巨大ファイルはここで413にして受け付けない。
# フロントは画像を圧縮して送るため通常は1MB未満。16MBは十分な余裕。
app.config["MAX_CONTENT_LENGTH"] = 16 * 1024 * 1024

# ── 起動高速化 ──
# index.html は1ファイル約300KBあり、無圧縮のままだとスマホ回線で
# ダウンロードに数秒かかり「開いてから数秒真っ白」の原因になる。
# gzip/brotli圧縮で約1/5に縮めて配信する（未インストール環境でも起動は継続）。
try:
    from flask_compress import Compress
    Compress(app)
except ImportError:
    pass
# 静的ファイル（キャラ画像・アイコン等）は30日キャッシュ。
# 更新時はURLの ?v= を変えて配信し直す運用のため長めでも安全。
app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 60 * 60 * 24 * 30


@app.errorhandler(Exception)
def _handle_uncaught_exception(e):
    """想定外の例外でも、HTMLの500ではなく必ずJSONの{error}を返す。
    フロントが `res.json()` でメッセージを読めるようにし、原因はログに残して後から追える。
    （例：解析前のDB書き込みや外部APIが一時的に落ちても、汎用500で終わらせない）"""
    from werkzeug.exceptions import HTTPException
    if isinstance(e, HTTPException):
        return e  # 404・405・413等はFlask標準の扱いのまま
    app.logger.error("Unhandled exception:\n%s", traceback.format_exc())
    return jsonify({
        "error": "サーバー側で一時的なエラーが発生しました。少し時間をおいて、もう一度お試しください。"
    }), 500

# ── 画像の縮小・圧縮（AI分析の高速化＋メモリ保護）──────────
# Claude Visionは画像サイズが大きいほど処理（トークン化）に時間がかかるため、
# 分析前に長辺を最大1024pxへ縮小し、JPEGで圧縮してから送信する。
# ※ 512pxでは「エクレアとアンパン」のような見た目が似た食品の細部が潰れ
#   誤認識が増えるため、1024pxへ引き上げて認識精度を優先する。
MAX_IMAGE_DIMENSION = 1024
JPEG_QUALITY = 85

# 復号時のメモリ暴走（画像爆弾）対策：この画素数を超える画像は展開しない。
if Image is not None:
    Image.MAX_IMAGE_PIXELS = 50_000_000  # 5000万画素（一般的なスマホ写真は十分収まる）


def repair_json(text: str) -> str:
    """トークン上限で切れたJSONを補修して返す。修復不能なら元のテキストを返す。"""
    # コードブロック除去
    if text.startswith("```"):
        lines = text.split("\n")[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        text = "\n".join(lines)

    # 末尾の不完全な food エントリを削除し、配列・オブジェクトを閉じる
    try:
        # まず foods 配列の最後の完全な } を探す
        last_close = text.rfind("},\n")
        if last_close == -1:
            last_close = text.rfind("}")
        if last_close != -1:
            text = text[:last_close + 1]
        # 閉じられていない文字列・配列・オブジェクトを補完
        open_brackets = text.count("[") - text.count("]")
        open_braces   = text.count("{") - text.count("}")
        # foods 配列を閉じ、total_b_count と advice を付加
        if open_brackets > 0:
            text += "]" * open_brackets
        if open_braces > 0:
            text += "}" * open_braces
        # total_b_count / advice がなければ付加
        parsed = json.loads(text)
        if "total_b_count" not in parsed:
            parsed["total_b_count"] = sum(
                f.get("b_count", 0) for f in parsed.get("foods", [])
            )
        if "total_protein_g" not in parsed:
            parsed["total_protein_g"] = sum(
                f.get("protein_g", 0) or 0 for f in parsed.get("foods", [])
            )
        if "total_veg_g" not in parsed:
            parsed["total_veg_g"] = sum(
                f.get("veg_g", 0) or 0 for f in parsed.get("foods", [])
            )
        if "total_fruit_g" not in parsed:
            parsed["total_fruit_g"] = sum(
                f.get("fruit_g", 0) or 0 for f in parsed.get("foods", [])
            )
        if "total_sweet_kcal" not in parsed:
            parsed["total_sweet_kcal"] = sum(
                f.get("sweet_kcal", 0) or 0 for f in parsed.get("foods", [])
            )
        if "advice" not in parsed:
            parsed["advice"] = "（分析データが多いため一部省略されました）"
        return json.dumps(parsed, ensure_ascii=False)
    except Exception:
        return text


class EmptyAIResponse(Exception):
    """AIの応答本文が空だったことを表す。detailに切り分け用の情報を持つ。"""
    def __init__(self, detail=""):
        super().__init__(detail)
        self.detail = detail


def parse_ai_result(response):
    """Claudeの応答から本文テキストを取り出してJSON(dict)にする。
    ・複数のテキストブロックを連結（先頭が空ブロックでも取りこぼさない）
    ・コードフェンス(```～)を除去
    ・本文が空なら EmptyAIResponse を送出
    ・JSONが途中で切れている等はrepair_jsonで補修してから読む"""
    blocks = getattr(response, "content", []) or []
    text = "".join(
        getattr(b, "text", "") for b in blocks
        if getattr(b, "type", None) == "text"
    ).strip()
    if not text:
        stop = getattr(response, "stop_reason", "?")
        types = ",".join(getattr(b, "type", "?") for b in blocks) or "none"
        raise EmptyAIResponse(f"stop={stop};blocks={types}")

    # AIが前置き文やコードフェンス(```json ～ ```)を付けてくることがあるため、
    # 本文のどこにあってもJSON本体だけを取り出す（先頭が{で始まらなくてもOK）。
    m = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    if m:
        text = m.group(1).strip()
    if not text.startswith("{"):
        s = text.find("{")
        e = text.rfind("}")
        if s != -1 and e != -1 and e > s:
            text = text[s:e + 1]

    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return json.loads(repair_json(text))


def _num(v):
    """値を数値化。None・空文字・非数値は0として扱う。"""
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


# ── 野菜量の安全網（オーナー指摘 2026-10-01）───────────────────────
# 水餃子5個＋ミニトマト2個ときゅうり数枚の小皿＋キャベツ・玉ねぎ・にんじんのスープが
# 「野菜230g」と出た（実際は100g程度）。プロンプトでも直したが、AIの見積もりは揺れるので、
# 明らかに過大になりやすい3つの型だけはサーバー側で上限をかける。
# ※会員が訂正した項目（reason に「訂正反映」）には一切手を出さない。
_VEG_FILLED_RE = re.compile(
    r"餃子|ギョーザ|ぎょうざ|ギョウザ|焼売|シュウマイ|しゅうまい|シューマイ|小籠包|春巻|"
    r"肉まん|豚まん|ワンタン|雲呑|ハンバーグ|メンチ|コロッケ|つくね")
# サラダや炒め物・定食などが同じ項目にまとめられていそうなら、上限は一切かけない
# （本物の野菜のおかずまで削ってしまわないため。上限をかけるのは「それ単体」の項目だけ）
_VEG_COMBINED_RE = re.compile(r"付け合わせ|付合せ|添え|サラダ|炒め|温野菜|おひたし|和え|"
                              r"定食|セット|盛り合わせ|盛合せ|プレート|弁当")
_VEG_CHERRY_RE = re.compile(r"ミニトマト|プチトマト|チェリートマト")
_VEG_SOUP_RE = re.compile(r"スープ|味噌汁|みそ汁|みそしる|吸い物|お吸物|ポタージュ|コンソメ|汁")
_VEG_HEARTY_SOUP_RE = re.compile(r"具だくさん|具沢山|豚汁|とん汁|けんちん|ポトフ|ミネストローネ|"
                                 r"ボルシチ|鍋|シチュー|野菜スープ|野菜たっぷり")
VEG_CHERRY_TOMATO_G = 15     # ミニトマト1個の上限
VEG_CHERRY_DEFAULT_MAX = 45  # 個数が読めないときの上限（≒3個）
VEG_SOUP_MAX = 70            # 普通の汁物の具の野菜の上限
VEG_HEARTY_SOUP_MAX = 150    # 具だくさんの汁物・鍋の上限


def _sanitize_veg(foods):
    """過大になりやすい野菜量に上限をかける。変えた項目には元の値を veg_adjusted_from に残す。"""
    for f in foods:
        if not isinstance(f, dict):
            continue
        veg = _num(f.get("veg_g"))
        if veg <= 0:
            continue
        if "訂正反映" in str(f.get("reason") or ""):
            continue      # 会員の訂正は尊重する
        name = str(f.get("name") or "")
        if _VEG_COMBINED_RE.search(name):
            continue      # 野菜のおかずが混ざっている項目は触らない
        cap = None
        if _VEG_FILLED_RE.search(name):
            cap = 0       # 包み物・タネに混ぜ込まれた野菜は数えない
        elif _VEG_CHERRY_RE.search(name):
            m = re.search(r"(\d+)\s*(?:個|粒|コ)", name)
            cap = int(m.group(1)) * VEG_CHERRY_TOMATO_G if m else VEG_CHERRY_DEFAULT_MAX
        elif _VEG_SOUP_RE.search(name) and "汁なし" not in name:
            cap = VEG_HEARTY_SOUP_MAX if _VEG_HEARTY_SOUP_RE.search(name) else VEG_SOUP_MAX
        if cap is not None and veg > cap:
            f["veg_adjusted_from"] = round(veg)
            f["veg_g"] = cap
    return foods


# ── 寿司のシャリ（オーナー指示 2026-10-13：「寿司はお菓子同様、特別ルール適用」） ──
# 1貫ずつではシャリが少なくB0でも、全部食べればご飯1〜2杯分になる。各寿司の項目に
# シャリの重量（sushi_rice_g）を持たせ、1日の合計で特別ルールを当てる（_day_sushi_bonus）。
# AIが sushi_rice_g を入れ忘れても、名前に「◯貫」があれば 1貫≒18g で補う。
SUSHI_RICE_PER_PIECE_G = 18       # 握り・軍艦1貫のシャリ（15〜20g）
SUSHI_RICE_KCAL_PER_G = 1.68      # 酢飯（白米＋すし酢）
_SUSHI_NAME_RE = re.compile(r"握り|(?<!お)にぎり|軍艦|寿司|鮨|すし|ずし|巻き|手巻|いなり|稲荷|ちらし")
_SUSHI_PIECES_RE = re.compile(r"(\d+(?:\.\d+)?)\s*貫")


def _fill_sushi_rice(foods):
    """寿司の項目に sushi_rice_g（シャリの重量g）を必ず持たせる。
    AIの値があればそれを使い、無ければ「◯貫」から推定する。寿司でない項目は触らない。"""
    import unicodedata
    for f in foods:
        if not isinstance(f, dict):
            continue
        v = f.get("sushi_rice_g")
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            f["sushi_rice_g"] = max(0, round(v))
            continue
        text = unicodedata.normalize("NFKC", f"{f.get('name') or ''} {f.get('amount') or ''}")
        if not _SUSHI_NAME_RE.search(text):
            continue
        mm = _SUSHI_PIECES_RE.search(text)
        if mm:
            f["sushi_rice_g"] = round(float(mm.group(1)) * SUSHI_RICE_PER_PIECE_G)


# ── 果物ジュースの1日累積ルール（オーナー指示 2026-11-08：「果物ジュースは寿司などの特別ルールを適用して、
#    1本ではなく、1日当たりの総カロリーに合わせてBカウントを追加」） ──
# 果汁100%の200mlは1本ではB0でも、何本も飲めば糖質はご飯並みになる。各ジュースの項目に
# 飲んだ分のkcal（juice_kcal）を持たせ、1日の合計で STEP2 を当てる（_day_juice_bonus）。
# 野菜だけのジュース・スムージー（トマトジュース・青汁など）はこれまでどおりA食材で対象外。
# AIが juice_kcal を入れ忘れても、名前が果物のジュースなら kcal_per_serving で補う。
_JUICE_DRINK_RE = re.compile(r"ジュース|スムージー|果汁|ネクター")
_JUICE_FRUIT_RE = re.compile(
    r"果汁|フルーツ|ミックスジュース|オレンジ|みかん|ミカン|蜜柑|りんご|リンゴ|林檎|アップル|ぶどう|ブドウ|葡萄|"
    r"グレープ|パイン|マンゴー|ピーチ|もも|桃|いちご|イチゴ|苺|ストロベリー|ベリー|キウイ|バナナ|メロン|"
    r"すいか|スイカ|ライチ|ゆず|柚子|グァバ|グアバ|アセロラ|ざくろ|ザクロ|プルーン")
# 果物味のお菓子・お酒・調味料はジュースではない
_JUICE_NOT_RE = re.compile(r"ゼリー|グミ|アイス|シャーベット|キャンディ|飴|ソース|ドレッシング|"
                           r"チューハイ|酎ハイ|サワー|カクテル|ワイン|梅酒")


def _is_fruit_juice_name(text):
    import unicodedata
    t = unicodedata.normalize("NFKC", str(text or ""))
    if not _JUICE_DRINK_RE.search(t) or _JUICE_NOT_RE.search(t):
        return False
    if "野菜" in t and not _JUICE_FRUIT_RE.search(t.replace("ミックスジュース", "")):
        return False      # 「野菜ミックスジュース」のような野菜だけのジュース
    return bool(_JUICE_FRUIT_RE.search(t))


def _fill_juice_kcal(foods):
    """果物ジュースの項目に juice_kcal（飲んだ分のkcal）を持たせる。
    AIの値があればそれを使い、無ければ名前が果物のジュースのとき kcal_per_serving を使う。"""
    for f in foods:
        if not isinstance(f, dict):
            continue
        v = f.get("juice_kcal")
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            f["juice_kcal"] = max(0, round(v))
            continue
        kcal = f.get("kcal_per_serving")
        if not isinstance(kcal, (int, float)) or isinstance(kcal, bool) or kcal <= 0:
            continue
        if _is_fruit_juice_name(f"{f.get('name') or ''} {f.get('amount') or ''}"):
            f["juice_kcal"] = round(kcal)


# ── バナナの本数でBを決める（会員の声 2026-10-24：「バナナ4分の1が、B0の時と0.5の時がある。統一して」） ──
# AIの判定がぶれても、バナナだけの項目は本数の早見表で付け直す：
#   1本未満（1/4本・半分）→ B0 ／ 1〜1.5本 → B0.5 ／ 2本以上 → B1（以降はkcalのSTEP2。ただし最低B1）
# 本数は name・amount の「1/4本」「4分の1」「半分」「1.5本」から読み、書いていなければ kcal ÷ 1本の目安。
# アプリの量ボタン（index.html の bananaPieces / bananaB）も同じ計算にすること。
BANANA_KCAL_PER_PIECE = 95
_BANANA_RE = re.compile(r"バナナ")
# 「バナナ」以外にこれしか書いていなければ、バナナだけの項目とみなす（チョコバナナ・バナナケーキ等は対象外）
_BANANA_ONLY_REST_RE = re.compile(
    r"[0-9.／/〜~約程度本個切れ枚gグラム分の小中大きめさ（）()\s・、,×xX]|半分|半本|カット|輪切り|スライス|"
    r"完熟|冷凍|皮むき|皮|むき|サイズ|房|生|果物")


def _is_banana_only(name):
    import unicodedata
    text = unicodedata.normalize("NFKC", str(name or ""))
    if text.count("バナナ") != 1:
        return False
    before, after = text.split("バナナ", 1)
    return not _BANANA_ONLY_REST_RE.sub("", before + after)


def _banana_pieces(text, kcal=None):
    """「1/4本」「4分の1」「半分」「1.5本」「2本」から本数を読む。読めなければ kcal から。"""
    import unicodedata
    t = unicodedata.normalize("NFKC", str(text or ""))
    mm = re.search(r"(\d+)\s*分の\s*(\d+)", t)
    if mm and float(mm.group(1)) > 0:
        return float(mm.group(2)) / float(mm.group(1))
    mm = re.search(r"(\d+)\s*/\s*(\d+)\s*本?", t)
    if mm and float(mm.group(2)) > 0:
        return float(mm.group(1)) / float(mm.group(2))
    if re.search(r"半分|半本", t):
        return 0.5
    mm = re.search(r"(\d+(?:\.\d+)?)\s*本", t)
    if mm:
        return float(mm.group(1))
    if isinstance(kcal, (int, float)) and not isinstance(kcal, bool) and kcal > 0:
        return kcal / BANANA_KCAL_PER_PIECE
    return None


def _banana_b(pieces, kcal=None):
    """本数 → Bカウント（早見表）。2本を超える量は kcal の STEP2 で（最低B1）。"""
    if pieces < 0.9:          # 1本未満（4分の1・半分・小さめの3/4本）
        return 0.0
    if pieces < 1.75:         # 1本・大きめ1本・1.5本
        return 0.5
    b = _b_from_kcal(kcal) if isinstance(kcal, (int, float)) else 1.0
    return max(1.0, b)


def _sanitize_banana(foods):
    """バナナだけの項目のBを早見表どおりに付け直す。会員の訂正（reason に「訂正反映」）には触らない。
    変えた項目には元の値を b_adjusted_from に残す。"""
    for f in foods:
        if not isinstance(f, dict) or not _is_banana_only(f.get("name")):
            continue
        if "訂正反映" in str(f.get("reason") or ""):
            continue
        kcal = f.get("kcal_per_serving")
        kcal = kcal if isinstance(kcal, (int, float)) and not isinstance(kcal, bool) else None
        pieces = _banana_pieces(f"{f.get('name') or ''} {f.get('amount') or ''}", kcal)
        if pieces is None:
            continue
        b = _banana_b(pieces, kcal)
        if _num(f.get("b_count")) != b:
            f["b_adjusted_from"] = f.get("b_count")
            f["b_count"] = b


# ── 鶏むね肉・ささみは A食材（B0）にそろえる（オーナー指摘 2026-11-17：「鳥むね肉がB食材カウントされる」） ──
# ルールは「鶏むね肉（皮なし）・ささみ＝A食材」「A食材はどれだけでも0カウント」。AIがまれに量の多い鶏むね肉に
# STEP2（kcal→B）を当てたり B に分類したりするため、**それだけの項目**を A・B0 に直す安全網。
# 揚げ物・皮つき・マヨやチーズ和え・親子丼などの料理、会員の訂正（「訂正反映」）には触らない。
# 名前から下の「そのままの鶏むね肉を表す語」を取り除いて何も残らないときだけ対象にする（残れば料理とみなす）。
_LEAN_CHICKEN_CORE = re.compile(r"(鶏むね|鶏胸|鶏ムネ|鳥むね|鳥胸|鳥ムネ|とりむね|むね肉|胸肉|ムネ肉|ささみ|ササミ|笹身|サラダチキン)")
_LEAN_CHICKEN_OK_TOKENS = (
    "サラダチキン", "鶏むね肉", "鶏胸肉", "鶏ムネ肉", "鶏むね", "鶏胸", "鶏ムネ",
    "鳥むね肉", "鳥胸肉", "鳥ムネ肉", "鳥むね", "鳥胸", "鳥ムネ", "とりむね", "むね肉", "胸肉", "ムネ肉", "むね",
    "ささみ", "ササミ", "笹身", "若鶏", "国産", "皮なし", "皮無し", "皮を除いた", "皮を取った", "皮取り",
    "低温調理", "蒸し鶏", "蒸し", "茹で", "ゆで", "ボイル", "焼き", "グリル", "塩麹", "塩", "ハーブ",
    "プレーン", "スモーク", "鶏肉", "鶏", "鳥", "とり", "チキン", "肉", "の", "グラム", "枚", "本", "切れ", "個",
)


def _is_lean_chicken_only(name):
    n = str(name or "")
    if not n or not _LEAN_CHICKEN_CORE.search(n):
        return False
    rest = re.sub(r"[\s　・、,()（）\[\]【】約〜~\-0-9０-９.gｇ]+", "", n)
    for t in _LEAN_CHICKEN_OK_TOKENS:
        rest = rest.replace(t, "")
    return rest == ""


def _sanitize_lean_chicken(foods):
    """そのままの鶏むね肉・ささみの項目を A食材・B0 に直す。変えた項目には元の値を b_adjusted_from に残す。"""
    for f in foods:
        if not isinstance(f, dict) or not _is_lean_chicken_only(f.get("name")):
            continue
        if "訂正反映" in str(f.get("reason") or ""):
            continue
        if _num(f.get("b_count")) != 0:
            f["b_adjusted_from"] = f.get("b_count")
            f["b_count"] = 0
        f["category"] = "A"
# ── かぼちゃは常にB食材・重さの早見表でBを決める（オーナー指摘 2026-11-11：「かぼちゃがA食材になったりB食材になったりする」） ──
# 野菜（A）と芋類（B）のどちらにも読めたうえ、小鉢1個がちょうど120kcal前後でAIの判定がぶれていた。
# かぼちゃだけの項目（煮物・蒸し・焼きなど）は category を "B" にそろえ、重さ × 0.9kcal/g の STEP2 で付け直す。
#   〜110g → B0 ／ 110〜220g → B0.5 ／ 220〜440g → B1（440g超はさらに STEP2。STEP2 の100kcal/200kcal/400kcalの境目に合わせた）
# 重さは name・amount の「◯g」「◯切れ（1切れ≒35g）」「小鉢」から読む。読めなければ category だけそろえる。
# サラダ・ポタージュ・天ぷら・コロッケ・プリンなど、ほかの材料が入る料理は対象外（料理全体のkcalで判定する）。
KABOCHA_KCAL_PER_G = 0.9
KABOCHA_PIECE_G = 35
KABOCHA_KOBACHI_G = 100
_KABOCHA_RE = re.compile(r"かぼちゃ|カボチャ|南瓜")
# 複数文字の語を**先に**取り除く（1文字の文字クラスが「グリル」の「グ」や「小鉢」の「小」を先に消して、
# 「リル」「鉢」が残ってしまわないように。Codex 指摘）。
_KABOCHA_ONLY_WORDS_RE = re.compile(
    r"小鉢|大盛り|大盛|大きめ|小さめ|程度|グラム|煮物|煮付け|煮つけ|含め煮|甘煮|うま煮|蒸し|焼き|グリル|ロースト|"
    r"ゆで|茹で|冷凍|皮付き|皮つき|ほくほく|西洋|日本|坊ちゃん|一口大|カット|スライス|角切り|切れ|切り")
_KABOCHA_ONLY_REST_RE = re.compile(r"[0-9.／/〜~約個枚g分の小中大煮塩皮（）()\s・、,×xX]")


def _is_kabocha_only(name):
    import unicodedata
    text = unicodedata.normalize("NFKC", str(name or ""))
    if not _KABOCHA_RE.search(text):
        return False
    rest = _KABOCHA_ONLY_WORDS_RE.sub("", _KABOCHA_RE.sub("", text))
    return not _KABOCHA_ONLY_REST_RE.sub("", rest)


def _kabocha_grams(text):
    """「120g」「4切れ」「小鉢」から重さ(g)を読む。読めなければ None。
    量ボタン（setFoodQty）が amount の最後に付ける「×2」「×0.5」の倍率も掛ける
    （訂正の再計算で、量ボタンで直した量が元に戻らないように。Codex 指摘）。"""
    import unicodedata
    t = unicodedata.normalize("NFKC", str(text or ""))
    factor = 1.0
    mf = re.search(r"[×xX]\s*(\d+(?:\.\d+)?)\s*$", t)
    if mf:
        factor = float(mf.group(1)) or 1.0
        t = t[:mf.start()]
    mm = re.search(r"(\d+(?:\.\d+)?)\s*(?:g|グラム)", t)
    if mm:
        return float(mm.group(1)) * factor
    mm = re.search(r"(\d+(?:\.\d+)?)\s*切れ", t)
    if mm:
        return float(mm.group(1)) * KABOCHA_PIECE_G * factor
    if "小鉢" in t:
        mk = re.search(r"小鉢\s*(\d+(?:\.\d+)?)\s*(?:個|杯|皿|つ)?", t)
        bowls = float(mk.group(1)) if mk and float(mk.group(1)) > 0 else 1.0
        return float(KABOCHA_KOBACHI_G) * bowls * (1.5 if "大盛" in t else 1.0) * factor
    return None


def _sanitize_kabocha(foods):
    """かぼちゃだけの項目を B食材にそろえ、重さが分かればBとkcalを早見表どおりに付け直す。
    会員の訂正（reason に「訂正反映」）には触らない。変えた値は *_adjusted_from に残す。"""
    for f in foods:
        if not isinstance(f, dict) or not _is_kabocha_only(f.get("name")):
            continue
        if "訂正反映" in str(f.get("reason") or ""):
            continue
        if f.get("category") != "B":
            f["category_adjusted_from"] = f.get("category")
            f["category"] = "B"
        grams = _kabocha_grams(f"{f.get('name') or ''} {f.get('amount') or ''}")
        if grams is None or grams <= 0:
            continue
        kcal = round(grams * KABOCHA_KCAL_PER_G)
        b = _b_from_kcal(kcal)
        if f.get("kcal_per_serving") != kcal:
            f["kcal_adjusted_from"] = f.get("kcal_per_serving")
            f["kcal_per_serving"] = kcal
        if _num(f.get("b_count")) != b:
            f["b_adjusted_from"] = f.get("b_count")
            f["b_count"] = b


def recompute_totals(result):
    """total_* を必ず foods の合計に一致させる。
    AIが返す合計値は内訳（各foodのb_count等）とまれに食い違うことがあるため、
    表示・日次集計の基準になる合計は常にサーバー側で内訳から再計算して整合させる。
    （例：白米B1＋温玉B0.5＋油B0.5 の内訳なのに total_b_count が3で返る、を防ぐ）
    野菜量は合計する前に _sanitize_veg で過大な見積もりに上限をかける。"""
    if not isinstance(result, dict):
        return result
    foods = result.get("foods")
    if isinstance(foods, list):
        _sanitize_veg(foods)
        _fill_sushi_rice(foods)
        _fill_juice_kcal(foods)
        _sanitize_banana(foods)
        _sanitize_lean_chicken(foods)
        _sanitize_kabocha(foods)
        # Bカウントは0.5刻み。浮動小数の誤差を除くため0.5単位に丸める。
        b_sum = sum(_num(f.get("b_count")) for f in foods)
        result["total_b_count"] = round(b_sum * 2) / 2
        result["total_protein_g"] = round(sum(_num(f.get("protein_g")) for f in foods))
        result["total_veg_g"] = round(sum(_num(f.get("veg_g")) for f in foods))
        result["total_fruit_g"] = round(sum(_num(f.get("fruit_g")) for f in foods))
        result["total_sweet_kcal"] = round(sum(_num(f.get("sweet_kcal")) for f in foods))
        result["total_sushi_rice_g"] = round(sum(_num(f.get("sushi_rice_g")) for f in foods))
        result["total_juice_kcal"] = round(sum(_num(f.get("juice_kcal")) for f in foods))
    return result


# 市販のパッケージ商品のカロリーをAIがWebで確認するためのツール（サーバー側で実行される）。
# 宣言しただけでは費用は発生せず、実際に検索したときだけ課金される（1,000回あたり$10）。
# 検索して良い場面はANALYSIS_PROMPT側で「商品名が写っていてカロリーが不確かなときだけ」に限定している。
WEB_SEARCH_TOOL = {"type": "web_search_20260209", "name": "web_search", "max_uses": 1}


def _remaining_timeout(deadline, requested=None):
    """締め切りまでの残り秒数を返す。呼び出し側がtimeoutを指定していれば短い方を採る。
    これにより「1回のAI呼び出しが、リクエスト全体の持ち時間を食い潰す」ことを防ぐ。"""
    left = None if deadline is None else max(1.0, deadline - time.monotonic())
    if requested is None:
        return left
    return requested if left is None else min(requested, left)


def _create_with_server_tools(client, deadline=None, **kwargs):
    """messages.create を呼ぶ。Web検索などサーバー側ツールの実行が途中で
    打ち切られた（stop_reason="pause_turn"）場合は、続きを自動で再開する。

    【重要】再開のたびにAPIを呼び直すため、締め切り(deadline)を必ず渡すこと。
    渡さないと「140秒 × 再開4回 ＝ 560秒」となり、gunicornの --timeout=300秒に
    引っかかってワーカーごと落ち、解析中の他の会員のリクエストまで巻き添えで
    失敗する（画面が99%のまま止まる原因になる）。"""
    requested = kwargs.pop("timeout", None)
    def _call(msgs):
        t = _remaining_timeout(deadline, requested)
        call_kwargs = {**kwargs, "messages": msgs}
        if t is not None:
            call_kwargs["timeout"] = t
        return client.messages.create(**call_kwargs)

    messages = list(kwargs.get("messages") or [])
    response = _call(messages)
    # pause_turn は「サーバー側ツールの実行途中で一区切りついた」状態。
    # そのまま返すと本文が未完成なので、同じ会話を送り直して続きを生成させる。
    for _ in range(3):
        if getattr(response, "stop_reason", None) != "pause_turn":
            break
        # 残り時間が乏しいときは再開せず、そこまでの応答で判断する
        if deadline is not None and deadline - time.monotonic() < 15.0:
            print("[SERVER-TOOL] 残り時間が少ないため、検索の再開を打ち切ります")
            break
        messages = messages + [{"role": "assistant", "content": response.content}]
        response = _call(messages)
    return response


# ── AI呼び出しの再試行設定 ────────────────────────────────────
# 方針（2026-08）：利用者に「混み合っています」と出さないため、サーバー側で粘る。
#  ・過負荷(529)やレート制限(429)はAPIが“即座に”エラーを返すので、待って再試行すれば
#    ほぼ回復する。ここで早々に諦めると、画面にエラーが出て利用者が撮り直す羽目になる。
#  ・一方タイムアウトは1回あたりクライアントtimeout(140秒)を丸ごと消費する。
#    そこで回数ではなく「総経過時間の予算」で管理し、gunicornの --timeout=300秒を
#    超えてワーカーが強制終了される（＝500/502）前に必ず自分で打ち切る。
RETRY_MAX_ATTEMPTS   = 6            # 過負荷が続くときに粘る上限回数
# 【重要】粘りすぎない（オーナー指摘 2026-08）。
# 235秒も粘ると、会員は画面の前で4分近く待たされたうえに結局エラーになる。
# 写真は端末に保存されていて、アプリを開き直せば自動で続きから計算するので、
# 早めに区切りをつけて返すほうが体感は良い。過負荷(529)はAPIが即座に返すため、
# 110秒あっても指数バックオフで4回前後は試せる。
RETRY_TIME_BUDGET_SEC = 110.0       # 再試行に使ってよい総時間（gunicorn 300秒に対する余裕）
RETRY_RESERVE_SEC     = 20.0        # 応答生成・送信ぶんの取り置き
RETRY_STATUS_CODES    = (429, 500, 502, 503, 529)

# ── 写真解析の速度上限（オーナー指示 2026-08：長くても60秒以内） ──────────
# 1回の試行を50秒で打ち切り、画面側の待ち時間の上限(60秒)に収まるようにする。
# max_tokens は実際の出力（多くても2000トークン程度）に対して十分な余裕を持たせつつ、
# AIが冗長に書き続けて生成時間が延びるのを防ぐ上限として効かせる。
# 内訳：写真のアップロード＋画像処理(〜10秒) ＋ AI呼び出し(最大45秒) ＋ 応答 ≒ 60秒。
ANALYZE_TIMEOUT_SEC      = 40.0   # AI呼び出し1回の上限
ANALYZE_TOTAL_BUDGET_SEC = 45.0   # 再試行を含めたAI呼び出しの合計上限
ANALYZE_MAX_TOKENS       = 4000   # 実際の出力は多くても2000程度。冗長化による遅延を防ぐ上限

# ── 「計算し直す」(/reanalyze)の速度上限（オーナー報告 2026-08-18） ───────
# 症状：訂正を入れても「解析に時間がかかって、なかなか反映されない」。
# 原因：写真解析(/analyze)から検索を外したときと同じで、訂正の再計算では
#   Web検索ツールを“常に”渡していた。そのためAIは「白米→75g」「焼き鳥→ねぎま塩」
#   のような家庭料理・居酒屋メニューの訂正でも検索を始め、1回の再計算で
#   APIとのやり取りが2〜4往復に増えていた。1回90秒の持ち時間を使い切ると
#   会員には「通信エラー」だけが残り、訂正が反映されない。
# 対策：検索が要る訂正（市販商品・店名を含むもの）だけ検索を許し、
#   それ以外は写真解析と同じ速さ（1回40秒・合計45秒）で返す。
REANALYZE_TIMEOUT_SEC             = 40.0   # 検索なしの再計算：AI呼び出し1回の上限
REANALYZE_TOTAL_BUDGET_SEC        = 45.0   # 検索なしの再計算：再試行を含めた合計上限
REANALYZE_SEARCH_TIMEOUT_SEC      = 55.0   # 検索ありの再計算：1回の上限（往復が増えるぶん長め）
REANALYZE_SEARCH_TOTAL_BUDGET_SEC = 90.0   # 検索ありの再計算：合計上限（端末側の120秒より短く）

# 訂正文に「市販のパッケージ商品・チェーン店の商品」を示す手がかりがあるか。
# ここに当てはまるときだけWeb検索を許可する（実測カロリーを調べる価値があるため）。
# 家庭料理・定食・居酒屋メニューの訂正では検索しても得るものが無く、待ち時間だけ増える。
_PRODUCT_HINT_WORDS = (
    # コンビニ・スーパー
    "セブン", "ローソン", "ファミマ", "ファミリーマート", "ミニストップ", "ヤマザキ",
    "コンビニ", "スーパー", "イオン", "業務スーパー", "コストコ", "無印", "成城石井",
    # チェーン店
    "マクドナルド", "マック", "モスバーガー", "ケンタッキー", "ケンタ", "KFC",
    "すき家", "吉野家", "松屋", "なか卯", "ココイチ", "サイゼ", "ガスト", "丸亀",
    "スタバ", "スターバックス", "ドトール", "コメダ", "ミスド", "サブウェイ",
    # メーカー・銘柄
    "明治", "森永", "グリコ", "ロッテ", "カルビー", "湖池屋", "ハーゲンダッツ",
    "井村屋", "ブルボン", "亀田", "山崎製パン", "ヤクルト", "アサヒ", "キリン", "サントリー",
    "カロリーメイト", "ソイジョイ", "ザバス", "ウイダー", "プロテインバー", "inバー",
    # 「商品として調べてほしい」ことが読み取れる言い回し
    "商品", "市販", "パッケージ", "メーカー", "栄養成分", "カロリー表示", "公式",
)


def _correction_needs_web_search(correction: str) -> bool:
    """訂正の再計算でWeb検索を許可してよいか（＝市販商品の話かどうか）。

    【重要】既定は「検索しない」。検索を付けるとAPIとのやり取りが2〜4往復に増え、
    再計算が目に見えて遅くなる（2026-08-18のオーナー報告の主因）。
    商品名で訂正されたときだけ、実測カロリーを調べる価値があるので許可する。"""
    text = correction or ""
    if not text:
        return False
    return any(w in text for w in _PRODUCT_HINT_WORDS)

# サーバー側で粘っても解析し切れなかったときに、はじめて会員に見せる文言。
# 「混み合っています／時間をおいて再試行してください」とは書かない：
# 写真は端末に保存済みで、アプリを開き直せば自動で解析を再開するため、
# 利用者に撮り直しややり直しの手間をかけさせない案内にする。
ANALYSIS_BUSY_MESSAGE = (
    "解析に少し時間がかかっています。写真は保存されているので、"
    "このままお待ちいただくか、アプリを開き直すと自動で続きから計算します。"
)


def _retry_wait_seconds(err, attempt):
    """次の再試行までの待ち時間（秒）。
    APIが Retry-After を返していればそれに従い、無ければ指数バックオフする。"""
    try:
        resp = getattr(err, "response", None)
        raw = resp.headers.get("retry-after") if resp is not None else None
        if raw:
            return max(0.5, min(20.0, float(raw)))
    except Exception:
        pass
    base = min(8.0, 1.0 * (2 ** attempt))       # 1s, 2s, 4s, 8s, 8s...
    return base + random.uniform(0, 0.4)        # 同時アクセスが重ならないよう軽く散らす


def create_and_parse(client, time_budget=None, **kwargs):
    """messages.create を呼び、失敗しても数回まで自動リトライしてからJSONを返す。
    ・空応答／JSONが壊れていた場合は生成し直す（AIの一時的なブレ対策）
    ・レート制限・過負荷(529)・一時的なサーバーエラーは少し待って再試行
    ・Web検索などサーバー側ツールの中断(pause_turn)は自動で再開する
    time_budget を渡すと、再試行を含めた総時間をその秒数以内に収める
    （写真解析は画面側の60秒制限に合わせて短くする）。
    返却前に total_* を内訳(foods)の合計へ揃え、合計と明細の食い違いを防ぐ。"""
    detail = ""
    last_json_err = None
    started = time.monotonic()
    # 思考オフの指定をモデルに合わせる（Sonnet 5.5 は disabled が 400 になる）
    allow_fallback = kwargs.pop("allow_fallback", True)
    if kwargs.get("thinking") == THINKING_OFF:
        kwargs["thinking"] = _thinking_off(kwargs.get("model"))
    # このリクエストで使ってよい締め切り。1回のAI呼び出しも、Web検索の再開も、
    # 必ずこの締め切りの中で終わらせる（gunicornに切られる前に自分で打ち切る）。
    budget = time_budget if time_budget else (RETRY_TIME_BUDGET_SEC - RETRY_RESERVE_SEC)
    deadline = started + budget
    for attempt in range(RETRY_MAX_ATTEMPTS):
        err = None
        try:
            response = _create_with_server_tools(client, deadline=deadline, **kwargs)
            # Sonnet 5.5 が安全上の理由で断ったとき（refusal・まれ）は、Sonnet 5 で1回だけ作り直す
            if (getattr(response, "stop_reason", None) == "refusal" and allow_fallback
                    and kwargs.get("model") != ANALYSIS_MODEL_FALLBACK):
                print(f"[REFUSAL] {kwargs.get('model')} が回答を断ったため {ANALYSIS_MODEL_FALLBACK} で作り直します")
                kwargs["model"] = ANALYSIS_MODEL_FALLBACK
                kwargs["thinking"] = _thinking_off(ANALYSIS_MODEL_FALLBACK)
                response = _create_with_server_tools(client, deadline=deadline, **kwargs)
            result = recompute_totals(parse_ai_result(response))
            # foods が無い等、想定外の形なら生成し直す
            if not isinstance(result, dict) or "foods" not in result:
                raise EmptyAIResponse("no-foods")
            # 遅いときだけログに残す（「99%で止まる」の調査用）
            took = time.monotonic() - started
            if took > 45.0:
                print(f"[SLOW-AI] 解析に {took:.1f}秒かかりました（試行{attempt + 1}回目）")
            return result
        except EmptyAIResponse as e:
            detail = e.detail
        except json.JSONDecodeError as e:
            last_json_err = e   # JSONが壊れていた → もう一度生成し直す
        except (anthropic.RateLimitError, anthropic.InternalServerError,
                anthropic.APITimeoutError, anthropic.APIConnectionError) as e:
            err = e  # 一時的なAPIエラーは待って再試行
        except anthropic.APIStatusError as e:
            # 529(過負荷) や 5xx など一時的なものだけ再試行。その他は即失敗させる。
            if getattr(e, "status_code", None) not in RETRY_STATUS_CODES:
                raise
            err = e
        # 次を試す時間が残っているか（締め切りを超える前に必ず自分で打ち切る）
        wait = _retry_wait_seconds(err, attempt)
        if time.monotonic() + wait >= deadline:
            elapsed = time.monotonic() - started
            print(f"[RETRY] 予算切れで打ち切り: attempt={attempt + 1} elapsed={elapsed:.1f}s")
            break
        print(f"[RETRY] {attempt + 1}回目が失敗。{wait:.1f}秒待って再試行します "
              f"({type(err).__name__ if err else detail or 'invalid-json'})")
        time.sleep(wait)
    # リトライしても駄目だった場合は、呼び出し側でエラー表示できるよう送出する
    if last_json_err is not None:
        raise last_json_err
    raise EmptyAIResponse(detail or "retry-exhausted")


def prepare_image_for_api(image_data: bytes, fallback_media_type: str):
    """画像を縮小・圧縮し、(base64文字列, media_type) を返す。
    大きな写真でもメモリを使いすぎないよう、JPEGは復号時点で目標サイズ付近まで
    間引き（draft）、処理後は画像・バッファを明示的に解放する。"""
    if Image is None:
        return base64.standard_b64encode(image_data).decode("utf-8"), fallback_media_type

    src = img = None
    try:
        src = Image.open(io.BytesIO(image_data))
        # JPEGは復号する時点で長辺 MAX_IMAGE_DIMENSION 付近まで間引く。
        # これで巨大写真でも全画素を展開せずに済み、メモリ急増を防ぐ。
        try:
            src.draft("RGB", (MAX_IMAGE_DIMENSION, MAX_IMAGE_DIMENSION))
        except Exception:
            pass
        img = src.convert("RGB")  # EXIF回転やCMYK/PNG透過を正規化

        if max(img.size) > MAX_IMAGE_DIMENSION:
            # thumbnail は元画像を破棄しながら縮小するため resize より省メモリ
            img.thumbnail((MAX_IMAGE_DIMENSION, MAX_IMAGE_DIMENSION), Image.LANCZOS)

        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=JPEG_QUALITY, optimize=True)
        data = buf.getvalue()
        buf.close()
        return base64.standard_b64encode(data).decode("utf-8"), "image/jpeg"
    except Exception:
        # 万が一画像処理に失敗した場合は元画像をそのまま使う
        return base64.standard_b64encode(image_data).decode("utf-8"), fallback_media_type
    finally:
        for _im in (img, src):
            try:
                if _im is not None:
                    _im.close()
            except Exception:
                pass
        gc.collect()  # 大きなビットマップを即解放してメモリ上限超過を防ぐ

# ── 利用ログDB（PostgreSQL 優先、なければ SQLite）──────────
_db_lock = threading.Lock()
JST = datetime.timezone(datetime.timedelta(hours=9))
BUILD_ID = "2026-07-11-ramen-min-b2"

import sqlite3   # SQLite は常にフォールバック用に読み込む
_DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "usage.db")

_DATABASE_URL = os.environ.get("DATABASE_URL", "")
if _DATABASE_URL:
    # Render は "postgres://" で渡してくる場合があるので修正
    _DATABASE_URL = _DATABASE_URL.replace("postgres://", "postgresql://", 1)

# 既定はSQLite。DATABASE_URLがあり、かつ実際に接続できたときだけPostgreSQLを使う。
# 【重要】本番の顧客データはPostgreSQL(Neon)側にある。Neonはコールドスタートで
# 起動直後の接続が失敗しやすいため、SQLiteへ即フォールバックすると空のローカルDBを
# 見てしまい「履歴が全部消えた」ように見える。実際にはデータはNeonに残っているので、
# ①起動時にリトライし、②起動後もPostgreSQLへ自動再接続（自己修復）する。
USE_PG = False
PH = "?"              # sqlite3 のプレースホルダ
_PG_AVAILABLE = False  # psycopg2 が import できたか
_last_pg_retry = 0.0

if _DATABASE_URL:
    try:
        import psycopg2
        _PG_AVAILABLE = True
    except Exception as _e:
        print(f"[DB][WARN] psycopg2 を読み込めません。SQLiteで継続します: {_e}")


def _try_connect_pg():
    """PostgreSQL への接続を1回試す。成功したら接続を返し、失敗したら None。"""
    global USE_PG, PH
    if not (_DATABASE_URL and _PG_AVAILABLE):
        return None
    try:
        conn = psycopg2.connect(_DATABASE_URL, connect_timeout=15)
        if not USE_PG:
            USE_PG = True
            PH = "%s"     # psycopg2 のプレースホルダ
            print("[DB] PostgreSQL に接続しました")
        return conn
    except Exception as _e:
        print(f"[DB][WARN] PostgreSQL に接続できません: {_e}")
        return None


# 起動時：Neonのコールドスタートを見越して数回リトライしてから判断する
if _DATABASE_URL and _PG_AVAILABLE:
    _RETRY_WAITS = [1, 2, 4, 8, 12]   # 最後の試行後は待たない
    for _attempt in range(len(_RETRY_WAITS) + 1):
        _c = _try_connect_pg()
        if _c is not None:
            _c.close()
            break
        if _attempt < len(_RETRY_WAITS):
            _wait = _RETRY_WAITS[_attempt]
            print(f"[DB] PostgreSQL 再試行 {_attempt + 1}/{len(_RETRY_WAITS)}（{_wait}秒後）")
            time.sleep(_wait)
    if not USE_PG:
        print("[DB][WARN] 起動時はPostgreSQLに接続できませんでした。"
              "SQLiteで暫定継続し、以降のリクエストで自動再接続を試みます。")


def _get_conn():
    global _last_pg_retry
    # まだPostgreSQLに繋がっていないが、DATABASE_URLはある場合、
    # 一定間隔で自動再接続を試みる（Neonが後から起き上がっても実データへ復帰できる）。
    if not USE_PG and _DATABASE_URL and _PG_AVAILABLE:
        now = time.time()
        if now - _last_pg_retry > 30:
            _last_pg_retry = now
            conn = _try_connect_pg()
            if conn is not None:
                return conn
    if USE_PG:
        return psycopg2.connect(_DATABASE_URL, connect_timeout=15)
    conn = sqlite3.connect(_DB_PATH, check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def init_db():
    conn = _get_conn()
    try:
        cur = conn.cursor()
        if USE_PG:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS usage_log (
                    id         SERIAL PRIMARY KEY,
                    user_id    TEXT   NOT NULL,
                    created_at TEXT   NOT NULL
                )
            """)
            # どの記録方法（写真／文章／Bだけ追加／コピーご飯）が使われたかの記録。
            # 食事の明細(daily_meals)は5日で自動削除されるため、それとは別に
            # 「いつ・誰が・どの方法で記録したか」だけを軽量に残す。
            cur.execute("""
                CREATE TABLE IF NOT EXISTS action_log (
                    id         SERIAL PRIMARY KEY,
                    user_id    TEXT   NOT NULL,
                    action     TEXT   NOT NULL,
                    created_at TEXT   NOT NULL
                )
            """)
            cur.execute("CREATE INDEX IF NOT EXISTS idx_action_log_created ON action_log (created_at)")
            cur.execute("""
                CREATE TABLE IF NOT EXISTS daily_b_count (
                    id          SERIAL PRIMARY KEY,
                    user_id     TEXT   NOT NULL,
                    date        TEXT   NOT NULL,
                    b_count     REAL   NOT NULL,
                    chara_score REAL,
                    created_at  TEXT   NOT NULL,
                    UNIQUE(user_id, date)
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS daily_weight (
                    id         SERIAL PRIMARY KEY,
                    user_id    TEXT   NOT NULL,
                    date       TEXT   NOT NULL,
                    weight     REAL   NOT NULL,
                    created_at TEXT   NOT NULL,
                    UNIQUE(user_id, date)
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS daily_meals (
                    id         SERIAL PRIMARY KEY,
                    user_id    TEXT   NOT NULL,
                    date       TEXT   NOT NULL,
                    payload    TEXT   NOT NULL,
                    created_at TEXT   NOT NULL,
                    UNIQUE(user_id, date)
                )
            """)
            # 1日ぶんの栄養サマリー（食事明細 daily_meals は5日で消えるが、こちらは残す）。
            # 「2kg以上減った人は何を食べていたか」のような振り返りが、
            # 直近5日ぶんしか見られないという問題を解消するために持つ。写真は入れない。
            cur.execute("""
                CREATE TABLE IF NOT EXISTS daily_nutrition (
                    id         SERIAL PRIMARY KEY,
                    user_id    TEXT   NOT NULL,
                    date       TEXT   NOT NULL,
                    meal_count INTEGER NOT NULL,
                    protein_g  REAL,
                    veg_g      REAL,
                    fruit_g    REAL,
                    created_at TEXT   NOT NULL,
                    UNIQUE(user_id, date)
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS daily_exercise (
                    id         SERIAL PRIMARY KEY,
                    user_id    TEXT   NOT NULL,
                    date       TEXT   NOT NULL,
                    ex_b_count REAL   NOT NULL,
                    created_at TEXT   NOT NULL,
                    UNIQUE(user_id, date)
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS user_profile (
                    user_id      TEXT    PRIMARY KEY,
                    display_name TEXT,
                    is_vip       BOOLEAN NOT NULL DEFAULT FALSE,
                    updated_at   TEXT    NOT NULL
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS staff_comments (
                    id         SERIAL PRIMARY KEY,
                    user_id    TEXT NOT NULL,
                    date       TEXT NOT NULL,
                    comment    TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
            """)
        else:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS usage_log (
                    id         INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id    TEXT    NOT NULL,
                    created_at TEXT    NOT NULL
                )
            """)
            # 記録方法の利用記録（PG側と同じ。daily_meals の5日削除に影響されない）
            cur.execute("""
                CREATE TABLE IF NOT EXISTS action_log (
                    id         INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id    TEXT    NOT NULL,
                    action     TEXT    NOT NULL,
                    created_at TEXT    NOT NULL
                )
            """)
            cur.execute("CREATE INDEX IF NOT EXISTS idx_action_log_created ON action_log (created_at)")
            cur.execute("""
                CREATE TABLE IF NOT EXISTS daily_b_count (
                    id          INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id     TEXT    NOT NULL,
                    date        TEXT    NOT NULL,
                    b_count     REAL    NOT NULL,
                    chara_score REAL,
                    created_at  TEXT    NOT NULL,
                    UNIQUE(user_id, date)
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS daily_weight (
                    id         INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id    TEXT    NOT NULL,
                    date       TEXT    NOT NULL,
                    weight     REAL    NOT NULL,
                    created_at TEXT    NOT NULL,
                    UNIQUE(user_id, date)
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS daily_meals (
                    id         INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id    TEXT    NOT NULL,
                    date       TEXT    NOT NULL,
                    payload    TEXT    NOT NULL,
                    created_at TEXT    NOT NULL,
                    UNIQUE(user_id, date)
                )
            """)
            # 1日ぶんの栄養サマリー（食事明細 daily_meals は5日で消えるが、こちらは残す）
            cur.execute("""
                CREATE TABLE IF NOT EXISTS daily_nutrition (
                    id         INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id    TEXT    NOT NULL,
                    date       TEXT    NOT NULL,
                    meal_count INTEGER NOT NULL,
                    protein_g  REAL,
                    veg_g      REAL,
                    fruit_g    REAL,
                    created_at TEXT    NOT NULL,
                    UNIQUE(user_id, date)
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS daily_exercise (
                    id         INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id    TEXT    NOT NULL,
                    date       TEXT    NOT NULL,
                    ex_b_count REAL    NOT NULL,
                    created_at TEXT    NOT NULL,
                    UNIQUE(user_id, date)
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS user_profile (
                    user_id      TEXT    PRIMARY KEY,
                    display_name TEXT,
                    is_vip       INTEGER NOT NULL DEFAULT 0,
                    updated_at   TEXT    NOT NULL
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS staff_comments (
                    id         INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id    TEXT NOT NULL,
                    date       TEXT NOT NULL,
                    comment    TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
            """)
        # メール設定を保存するテーブル
        cur.execute("""
            CREATE TABLE IF NOT EXISTS settings (
                key   TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
        """)
        # 3食こまめ記録ポイント（オーナー指示 2026-10-15）：朝・昼・夜それぞれの時間帯に
        # 記録できた日に1ポイント。1人1日1行（同じ日を何度送っても増えない）。
        cur.execute("""
            CREATE TABLE IF NOT EXISTS meal_points (
                user_id    TEXT NOT NULL,
                date       TEXT NOT NULL,
                created_at TEXT NOT NULL,
                PRIMARY KEY (user_id, date)
            )
        """)
        # 管理画面から消した体重の入力ミス（オーナー指示 2026-11-17）。同じ値が端末から送り直されて復活しないように残す。
        cur.execute("""
            CREATE TABLE IF NOT EXISTS weight_removed (
                user_id    TEXT NOT NULL,
                date       TEXT NOT NULL,
                weight     REAL NOT NULL,
                removed_at TEXT NOT NULL,
                PRIMARY KEY (user_id, date, weight)
            )
        """)
        # こまめポイントの「日付に付かない」ボーナス（はじめの3ステップ達成など。2026-11-08）。
        # meal_points は1人1日1行で「その日に3食記録できたか」の集計にも使うため、別の表に分ける。
        # 同じ理由（reason）では1人1回だけ。
        cur.execute("""
            CREATE TABLE IF NOT EXISTS meal_point_bonus (
                user_id    TEXT    NOT NULL,
                reason     TEXT    NOT NULL,
                points     INTEGER NOT NULL,
                created_at TEXT    NOT NULL,
                PRIMARY KEY (user_id, reason)
            )
        """)
        # こまめ記録ポイント100ポイントの「キーラン君ステッカープレゼント」を表示したか（オーナー指示 2026-11-17）。
        # 1人1行（主キー）＝表示できるのは1回だけ。ジムで渡したかどうかの管理には使わない。
        cur.execute("""
            CREATE TABLE IF NOT EXISTS meal_point_sticker (
                user_id    TEXT PRIMARY KEY,
                points     INTEGER NOT NULL,
                shown_at   TEXT NOT NULL
            )
        """)
        # アプリ内の1回だけのアンケート（オーナー指示 2026-11-10）。1人1アンケート1行。
        # status: shown=表示した（未回答）／skipped=答えずに閉じた／answered=回答した
        cur.execute("""
            CREATE TABLE IF NOT EXISTS survey_responses (
                user_id    TEXT NOT NULL,
                survey_id  TEXT NOT NULL,
                status     TEXT NOT NULL,
                choice     TEXT,
                comment    TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (user_id, survey_id)
            )
        """)
        # リオールジム会員限定化（2026-09-15〜）：合言葉を入れた端末を記録する。
        # 端末ごとに1行。token は端末が毎回の解析リクエストに付けてくる通行証。
        cur.execute("""
            CREATE TABLE IF NOT EXISTS member_devices (
                user_id      TEXT PRIMARY KEY,
                token        TEXT NOT NULL,
                activated_at TEXT NOT NULL
            )
        """)

        # 有料化（2026-11-01〜・Stripe）：会員(user_id)ごとの支払い状況。
        # Stripe からの通知(webhook)で更新する。カード情報はStripeが持ち、ここには保存しない。
        cur.execute("""
            CREATE TABLE IF NOT EXISTS billing_accounts (
                user_id              TEXT PRIMARY KEY,
                first_seen           TEXT,
                customer_id          TEXT,
                subscription_id      TEXT,
                status               TEXT,
                current_period_end   TEXT,
                cancel_at_period_end INTEGER,
                email                TEXT,
                updated_at           TEXT
            )
        """)

        # アカウント（メールアドレスだけ・オーナー指示 2026-12-27）：メールアドレスはそのまま持たず、
        # 鍵（環境変数 EMAIL_HASH_KEY）つきのハッシュだけを user_id に結びつける。パスワードは無い。
        cur.execute("""
            CREATE TABLE IF NOT EXISTS email_accounts (
                email_hash    TEXT PRIMARY KEY,
                user_id       TEXT NOT NULL UNIQUE,
                created_at    TEXT NOT NULL,
                last_login_at TEXT
            )
        """)
        # ログインの確認コード（メールで送る6桁。ハッシュだけを保存し、15分で無効）
        cur.execute("""
            CREATE TABLE IF NOT EXISTS email_login_codes (
                email_hash TEXT PRIMARY KEY,
                code_hash  TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                attempts   INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            )
        """)
        # ジムのプランの契約者リスト（オーナーが毎月取り込む Excel のメールアドレスを、同じ鍵でハッシュにしたもの）
        cur.execute("""
            CREATE TABLE IF NOT EXISTS gym_roster (
                email_hash  TEXT PRIMARY KEY,
                imported_at TEXT NOT NULL
            )
        """)

        # 会員本人が履歴から「その日に何を食べたか」を見返すための食事アルバム（会員の声 2026-10-14）。
        # daily_meals は5日で消えるため、小さなサムネ・料理名・Bだけを MEAL_ALBUM_RETAIN_DAYS 日残す。
        cur.execute("""
            CREATE TABLE IF NOT EXISTS meal_album (
                user_id    TEXT NOT NULL,
                date       TEXT NOT NULL,
                item_id    TEXT NOT NULL,
                slot       TEXT,
                thumb      TEXT,
                foods      TEXT,
                b_count    REAL,
                created_at TEXT NOT NULL,
                PRIMARY KEY (user_id, date, item_id)
            )
        """)

        # 以前のアカウント（メールアドレス＋パスワード。2026-11-10〜12-27）。新しい形（email_accounts）へ移したら
        # 中身は消す（_migrate_password_accounts）。移す前の古いDBのために、テーブルの定義だけは残しておく。
        cur.execute("""
            CREATE TABLE IF NOT EXISTS accounts (
                email         TEXT PRIMARY KEY,
                user_id       TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL,
                created_at    TEXT NOT NULL,
                updated_at    TEXT NOT NULL
            )
        """)
        # 登録の途中（メールの確認コード待ち）。確認できたら accounts へ移して消す
        cur.execute("""
            CREATE TABLE IF NOT EXISTS account_pending (
                user_id       TEXT PRIMARY KEY,
                email         TEXT NOT NULL,
                password_hash TEXT NOT NULL,
                code_hash     TEXT NOT NULL,
                expires_at    TEXT NOT NULL,
                attempts      INTEGER NOT NULL DEFAULT 0
            )
        """)
        # パスワード再設定の確認コード（メールで送る6桁。ハッシュだけを保存し、30分で無効）
        cur.execute("""
            CREATE TABLE IF NOT EXISTS account_reset_codes (
                email      TEXT PRIMARY KEY,
                code_hash  TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                attempts   INTEGER NOT NULL DEFAULT 0
            )
        """)
        # 端末連携コード（デスクトップ⇔スマホで同じ記録を共有するための一時コード）
        cur.execute("""
            CREATE TABLE IF NOT EXISTS link_codes (
                code       TEXT PRIMARY KEY,
                user_id    TEXT NOT NULL,
                expires_at TEXT NOT NULL
            )
        """)
        # ひとこと日記（体重/日記タブで入力・履歴に表示。1日1件・50字まで）
        cur.execute("""
            CREATE TABLE IF NOT EXISTS daily_diary (
                user_id    TEXT NOT NULL,
                date       TEXT NOT NULL,
                diary      TEXT NOT NULL,
                created_at TEXT NOT NULL,
                PRIMARY KEY (user_id, date)
            )
        """)
        # 修正希望・ご要望の受信箱（管理ダッシュボードから送信者本人へ個別に返信できる）
        # reply_text=管理者からの返信 / replied_at=返信日時 / read_at=本人がアプリで読んだ日時
        if USE_PG:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS feedback (
                    id         SERIAL PRIMARY KEY,
                    user_id    TEXT NOT NULL,
                    name       TEXT,
                    text       TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    reply_text TEXT,
                    replied_at TEXT,
                    read_at    TEXT
                )
            """)
        else:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS feedback (
                    id         INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id    TEXT NOT NULL,
                    name       TEXT,
                    text       TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    reply_text TEXT,
                    replied_at TEXT,
                    read_at    TEXT
                )
            """)

        # 個別の声かけメッセージ（AIが下書きを作り、オーナーが承認してから本人へ送る）
        # status: draft=未送信の下書き ／ sent=会員へ送信済み ／ discarded=送らないと判断
        # 会員に届くのは status='sent' のものだけ。承認前の下書きは本人には一切見えない。
        if USE_PG:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS coach_messages (
                    id         SERIAL PRIMARY KEY,
                    user_id    TEXT NOT NULL,
                    name       TEXT,
                    reason     TEXT,
                    message    TEXT NOT NULL,
                    status     TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    sent_at    TEXT,
                    read_at    TEXT
                )
            """)
        else:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS coach_messages (
                    id         INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id    TEXT NOT NULL,
                    name       TEXT,
                    reason     TEXT,
                    message    TEXT NOT NULL,
                    status     TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    sent_at    TEXT,
                    read_at    TEXT
                )
            """)
        conn.commit()
        # 既存DBへの列追加（デイリーレポートの目的別集計用／BMI表示用の身長）。列が既にあれば無視。
        for col in ("gender", "goal", "height_cm"):
            try:
                cur.execute(f"ALTER TABLE user_profile ADD COLUMN {col} TEXT")
                conn.commit()
            except Exception:
                conn.rollback()
        # 既存DBへの列追加（キャラカレンダー用：その日の進捗スコア）。列が既にあれば無視。
        try:
            cur.execute("ALTER TABLE daily_b_count ADD COLUMN chara_score REAL")
            conn.commit()
        except Exception:
            conn.rollback()
        # 既存DBへの列追加（減量群と増量群の比較用：1日の摂取カロリーとBカウント）。
        # 追加前の行は NULL のまま＝「未計測」として解析から外れる。列が既にあれば無視。
        for col in ("kcal", "b_count"):
            try:
                cur.execute(f"ALTER TABLE daily_nutrition ADD COLUMN {col} REAL")
                conn.commit()
            except Exception:
                conn.rollback()
        # 既存DBへの列追加（小鉢の数の比較用 2026-10-03）：その日の皿の数・B食材を含む皿の数・
        # 1品ではB0になった小さなB食材の数とkcal。追加前の行は NULL＝未計測。列が既にあれば無視。
        for col in ("dish_count", "b_dish_count", "small_b_count", "small_b_kcal"):
            try:
                cur.execute(f"ALTER TABLE daily_nutrition ADD COLUMN {col} REAL")
                conn.commit()
            except Exception:
                conn.rollback()
        # 既存DBへの列追加（デイリーレポート用 2026-10-07）：その日のお菓子・スイーツ・ジュースの
        # 1日累積ルールで足されたB（0／0.5／1）と、その元になった合計kcal。追加前の行は NULL＝未計測。
        for col in ("sweet_kcal", "sweet_bonus"):
            try:
                cur.execute(f"ALTER TABLE daily_nutrition ADD COLUMN {col} REAL")
                conn.commit()
            except Exception:
                conn.rollback()
        # 既存DBへの列追加（デイリーレポート用 2026-10-24）：その日に何の運動をしたか
        # （[{"type":"ウォーキング","min":30,...}] のJSON）。追加前の行と古いアプリからの保存は NULL＝内容不明。
        try:
            cur.execute("ALTER TABLE daily_exercise ADD COLUMN detail TEXT")
            conn.commit()
        except Exception:
            conn.rollback()
        # 既存DBへの列追加（会員の声 2026-11-11「過去の食事の、どの食材がBカウントだったのか遡っても見られるように」）：
        # 食事アルバムに、記録ごとの食材の内訳（[{"n":食材名,"b":B,"c":"A"/"B"}] のJSON）を残す。追加前の行は NULL。
        try:
            cur.execute("ALTER TABLE meal_album ADD COLUMN detail TEXT")
            conn.commit()
        except Exception:
            conn.rollback()
    finally:
        conn.close()
    # 支払いのメールアドレスは Stripe が持つので、こちらに残っている分は消す（2026-12-27・流出時の被害を小さく）
    try:
        conn = _get_conn()
        try:
            conn.cursor().execute("UPDATE billing_accounts SET email=NULL WHERE email IS NOT NULL")
            conn.commit()
        finally:
            conn.close()
    except Exception:
        pass
    # 以前の「メール＋パスワード」のアカウントを、メールのハッシュだけの形へ移す（鍵があるときだけ・何度呼んでも同じ）
    migrate = globals().get("_migrate_password_accounts")
    if migrate:
        migrate()


try:
    init_db()
except Exception as _e:
    # DB初期化に失敗してもアプリ自体は起動させる（記録は端末側にも保存されている）
    print(f"[DB][WARN] init_db に失敗しました: {_e}")


_VALID_GENDERS = ("male", "female")
_VALID_GOALS   = ("cut", "maintain", "bulk")


def _log_usage(uid):
    """利用ログを1件記録する。DBが一時的に落ちていても解析本体は続行できるよう、
    失敗しても例外を投げずに握りつぶす（記録はあくまで補助的な情報のため）。"""
    uid = (uid or "").strip()
    if not uid:
        return
    ts = datetime.datetime.now(JST).isoformat()
    try:
        with _db_lock:
            conn = _get_conn()
            try:
                cur = conn.cursor()
                cur.execute(
                    f"INSERT INTO usage_log (user_id, created_at) VALUES ({PH}, {PH})",
                    (uid, ts)
                )
                conn.commit()
            finally:
                conn.close()
    except Exception as e:
        app.logger.warning("usage_log insert failed (non-fatal): %s", e)


# ── 体重を記録していない人は食事解析を止める（オーナー指示 2026-09） ──────
# 「1週間に一度は体重を入力しないと、食事の解析ができない」。
# 窓は「今日から WEIGHT_GATE_MAX_AGE_DAYS 日前まで」。7日ちょうどの間隔で
# 記録している人（毎週月曜など）が引っかからないよう、7日前ぴったりは許可する。
# 進捗タブの誘導(hasRecentWeight)は直近7日間なので、ブロックの1日前から警告が出る。
WEIGHT_GATE_MAX_AGE_DAYS = 7

WEIGHT_GATE_MESSAGE = (
    "体重の記録が1週間以上ありません。ABダイエットは体重の変化を見ながら判定するため、"
    "食事の解析には体重の記録が必要です。"
    "「記録」タブの「⚖️ 体重/日記」から今日の体重を入力すると、すぐに解析を再開できます。"
)


def _has_recent_weight(uid, days=WEIGHT_GATE_MAX_AGE_DAYS):
    """直近 days 日以内に体重の記録があるか。

    【重要】DBが一時的に落ちているときは True を返す（＝解析を止めない）。
    判定できないことを理由に、記録している人まで使えなくしないため。"""
    uid = (uid or "").strip()
    if not uid:
        return False
    since = (datetime.datetime.now(JST).date()
             - datetime.timedelta(days=days)).isoformat()
    try:
        with _db_lock:
            conn = _get_conn()
            try:
                cur = conn.cursor()
                cur.execute(
                    f"SELECT 1 FROM daily_weight WHERE user_id={PH} AND date>={PH} "
                    f"AND weight>0 LIMIT 1",
                    (uid, since)
                )
                return cur.fetchone() is not None
            finally:
                conn.close()
    except Exception as e:
        app.logger.warning("weight gate check failed (allowing analysis): %s", e)
        return True


def _weight_gate_blocked(uid):
    """解析を止めるなら (JSONレスポンス, 403) を返す。問題なければ None。

    画面側は weight_required を見て、体重入力への案内を出す。

    【誰が対象か】user_id が付いているリクエストだけを止める。
    アプリは必ず user_id を送るので実運用では全員が対象になるが、
    万一 user_id が空のまま届いた場合に止めてしまうと、
    /api/daily-weight も user_id 必須なので体重を登録できず、
    その人が二度と解析できない詰み状態になる。判別できないものは通す。"""
    if not (uid or "").strip():
        return None
    if _has_recent_weight(uid):
        return None
    return jsonify({"error": WEIGHT_GATE_MESSAGE, "weight_required": True}), 403


# ══════════════════════════════════════════════════════════════
#  リオールジム会員限定化（オーナー指示 2026-09-14 / 開始 2026-09-15）
#
#  AIの解析コストが高く持続できないため、合言葉を入れた端末だけが使える形にする。
#
#  【設計の要点】
#  ・画面で止めるだけでは意味がない。/analyze などは URL を直接叩けてしまうため、
#    お金がかかる入口は必ずサーバー側で止める（ここが本丸）。
#  ・合言葉が通った端末には通行証(token)を配り、以後はそれを見る。
#    会員に毎回入力させない（オーナー指示：入力は端末ごとに最初の1回だけ）。
#  ・合言葉は3桁なので総当たりが現実的。IP単位で試行回数を制限する。
# ══════════════════════════════════════════════════════════════
# この日（JST）からゲートを有効にする。開始前は誰も止めない。
MEMBER_GATE_START = os.environ.get("MEMBER_GATE_START", "2026-09-15")
# 合言葉の初期値。運用中はダッシュボードから変更でき、その値が優先される。
MEMBER_PASSWORD_DEFAULT = os.environ.get("MEMBER_PASSWORD", "860")
MEMBER_PASSWORD_KEY = "member_password"

MEMBER_GATE_MESSAGE = (
    "9月15日（火）から、ABダイエットはリオールジムの会員様限定のサービスになりました。"
    "リオールジムからお送りしたメールに記載のパスワードを入力してください。"
)

# 合言葉が3桁（1000通り）しかないため、総当たり対策を必ず入れる。
# 同一IPから MEMBER_UNLOCK_MAX_FAILS 回失敗したら MEMBER_UNLOCK_LOCK_SEC 秒ロックする。
MEMBER_UNLOCK_MAX_FAILS  = 8
MEMBER_UNLOCK_WINDOW_SEC = 600     # 失敗を数える窓（10分）
MEMBER_UNLOCK_LOCK_SEC   = 900     # ロック時間（15分）
_unlock_fails = {}                 # ip -> [失敗時刻(epoch), ...]
_unlock_fails_lock = threading.Lock()


def _member_gate_active(today=None):
    """今日がゲート開始日以降か。日付の指定が壊れていたら「無効」に倒す
    （設定ミスで会員全員を締め出す方が事故として重いため）。"""
    try:
        start = datetime.date.fromisoformat(MEMBER_GATE_START)
    except ValueError:
        app.logger.warning("MEMBER_GATE_START が不正です: %r", MEMBER_GATE_START)
        return False
    return _gate_mode(today) == "passphrase"


def _gate_mode(today=None):
    """AIを使う入口の守り方。None＝開始前（誰も止めない）／"passphrase"＝合言葉／"account"＝アカウント。
    有料化が始まったら合言葉は使わず、アカウント＋その通行証で守る（オーナー指示 2026-11-10：
    アカウント制にしたら合言葉は残さない）。有料化の判定に失敗したときは、今までどおり合言葉で守る。"""
    try:
        start = datetime.date.fromisoformat(MEMBER_GATE_START)
    except ValueError:
        return None
    today = today or datetime.datetime.now(JST).date()
    if today < start:
        return None
    try:
        if _billing_active(today):
            return "account"
    except Exception as e:
        app.logger.warning("billing check in member gate failed: %s", e)
    return "passphrase"


def _member_password():
    """現在の合言葉。ダッシュボードで変更されていればそれを使う。

    ※ハッシュ化していないのは、オーナーが会員へ案内するために
      画面で読み返す必要があるため（もともとメールで平文配布する共有コード）。

    【重要】DBが読めなくても既定値で必ず答えを返す。ここで例外を上げると
    /api/unlock が落ち、会員が誰ひとり認証できなくなる（アプリが完全に使えなくなる）。"""
    try:
        saved = _get_setting(MEMBER_PASSWORD_KEY, "")
    except Exception as e:
        app.logger.warning("member password lookup failed (using default): %s", e)
        saved = ""
    return (saved or MEMBER_PASSWORD_DEFAULT).strip()


def _client_ip():
    fwd = (request.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
    return fwd or (request.remote_addr or "unknown")


def _unlock_locked_for(ip):
    """ロック中なら残り秒数、そうでなければ 0。"""
    now = time.time()
    with _unlock_fails_lock:
        fails = [t for t in _unlock_fails.get(ip, []) if now - t < MEMBER_UNLOCK_WINDOW_SEC]
        _unlock_fails[ip] = fails
        if len(fails) >= MEMBER_UNLOCK_MAX_FAILS:
            return int(MEMBER_UNLOCK_LOCK_SEC - (now - fails[-1]))
    return 0


def _record_unlock_fail(ip):
    with _unlock_fails_lock:
        _unlock_fails.setdefault(ip, []).append(time.time())


def _clear_unlock_fails(ip):
    with _unlock_fails_lock:
        _unlock_fails.pop(ip, None)


def _device_token(uid):
    """その端末の通行証。未登録なら None。DB障害時も None を返さず例外は握る。"""
    uid = (uid or "").strip()
    if not uid:
        return None
    try:
        conn = _get_conn()
        try:
            cur = conn.cursor()
            cur.execute(f"SELECT token FROM member_devices WHERE user_id={PH}", (uid,))
            row = cur.fetchone()
            return row[0] if row else None
        finally:
            conn.close()
    except Exception as e:
        app.logger.warning("member device lookup failed: %s", e)
        raise


def _is_unlocked(uid, token):
    """この端末は合言葉を通過済みか。

    【重要】DBが一時的に落ちているときは True（＝止めない）。
    体重ゲートと同じ考え方で、判定できないことを理由に会員を締め出さない。"""
    token = (token or "").strip()
    if not token:
        return False
    try:
        saved = _device_token(uid)
    except Exception:
        return True      # DB障害。通す。
    return bool(saved) and secrets.compare_digest(saved, token)


def _member_gate_blocked(uid, token=None):
    """合言葉が未入力の端末なら (JSONレスポンス, 403) を返す。問題なければ None。

    画面側は unlock_required を見て、合言葉の入力画面を出す。"""
    mode = _gate_mode()
    if mode is None:
        return None
    if token is None:
        token = request.headers.get("X-Device-Token", "")
    if mode == "account":
        # 有料化後：アカウント登録済みの記録で、その通行証を持つ端末だけ（新しいIDを作って無料期間を繰り返せないように）。
        # DBが読めないときは止めない（合言葉と同じ方針）。
        try:
            has_account = bool(_account_by_uid(uid))
        except Exception:
            return None
        if has_account and _is_unlocked(uid, token):
            return None
        return jsonify({"error": ACCOUNT_GATE_MESSAGE, "account_required": True}), 403
    if _is_unlocked(uid, token):
        return None
    return jsonify({"error": MEMBER_GATE_MESSAGE, "unlock_required": True}), 403


@app.route("/api/member-status")
def member_status():
    """画面側が起動時に見る。ゲートが有効か／この端末が通過済みかを返す。"""
    uid   = (request.args.get("user_id") or "").strip()
    token = (request.args.get("token") or request.headers.get("X-Device-Token") or "").strip()
    mode = _gate_mode()
    account_required = False
    if mode == "account":
        try:
            account_required = not (_account_by_uid(uid) and _is_unlocked(uid, token))
        except Exception:
            account_required = False
    return jsonify({
        "gate_active": mode == "passphrase",
        "unlocked":    _is_unlocked(uid, token),
        "account_required": account_required,
        "start_date":  MEMBER_GATE_START,
    })


@app.route("/api/unlock", methods=["POST"])
def member_unlock():
    """合言葉を確認し、正しければこの端末に通行証を発行する。"""
    data = request.get_json(silent=True) or {}
    uid   = (data.get("user_id") or "").strip()
    given = str(data.get("password") or "").strip()
    ip = _client_ip()

    locked = _unlock_locked_for(ip)
    if locked > 0:
        return jsonify({
            "error": f"入力を{MEMBER_UNLOCK_MAX_FAILS}回間違えたため、"
                     f"しばらく入力できません。約{max(1, locked // 60)}分後にもう一度お試しください。",
            "locked_sec": locked,
        }), 429

    if not uid:
        return jsonify({"error": "端末を識別できませんでした。アプリを開き直してください。"}), 400

    # 有料化後は合言葉を使わない。合言葉で通行証を出すと、IDを知っている人が他人として使えてしまうため、
    # 通行証はアカウントのログイン・登録からだけ受け取れるようにする（Codex 指摘 2026-11-10）。
    if _gate_mode() == "account":
        return jsonify({"error": ACCOUNT_GATE_MESSAGE, "account_required": True}), 403

    if not given or not secrets.compare_digest(given, _member_password()):
        _record_unlock_fail(ip)
        left = max(0, MEMBER_UNLOCK_MAX_FAILS - len(_unlock_fails.get(ip, [])))
        return jsonify({
            "error": "パスワードが違います。リオールジムからお送りしたメールをご確認ください。",
            "attempts_left": left,
        }), 401

    token = secrets.token_urlsafe(24)
    ts = datetime.datetime.now(JST).isoformat()
    try:
        with _db_lock:
            conn = _get_conn()
            try:
                cur = conn.cursor()
                cur.execute(f"DELETE FROM member_devices WHERE user_id={PH}", (uid,))
                cur.execute(
                    f"INSERT INTO member_devices (user_id, token, activated_at) "
                    f"VALUES ({PH},{PH},{PH})",
                    (uid, token, ts)
                )
                conn.commit()
            finally:
                conn.close()
    except Exception as e:
        app.logger.error("unlock save failed: %s", e)
        return jsonify({"error": "登録に失敗しました。時間をおいてお試しください。"}), 503

    _clear_unlock_fails(ip)
    return jsonify({"ok": True, "token": token})


# ══════════════════════════════════════════════════════════════
#  アカウント（メールアドレスだけ・パスワードなし）オーナー指示 2026-12-27
#  「なるべく少ない情報でアカウントを作れるように」「万が一情報が流出しても被害を最小限に」。
#  ・会員が入れるのはメールアドレスだけ。ログインのたびに、そのアドレスへ6桁のコードを送って本人を確かめる。
#    パスワードは預からない（＝漏れるパスワードが無い。使い回しの被害も出ない）。
#  ・メールアドレスはそのまま保存しない。鍵（環境変数 EMAIL_HASH_KEY）つきのハッシュ（HMAC-SHA256）だけを
#    email_accounts に残す。鍵はデータベースとは別の場所なので、DBやバックアップが丸ごと漏れてもアドレスは出ない。
#    コードのメールは、会員がその場で入れたアドレスへ送る（保存したものから送るのではない）。
#  ・記録はすべて端末で作った user_id に付いている。アカウント＝今の user_id にメールのハッシュを結びつけるだけで、
#    記録を移す処理は無い。機種変更・別の端末では同じアドレスでログインし、その user_id に切り替える
#    （画面側は adoptLinkedAccount() で、その端末にだけある記録も合流させる）。
#  ・ログインした端末には、その user_id の通行証を渡す（合言葉の代わり）。
#  ・有料化が始まったら合言葉は終わり、AIを使う入口は「アカウント＋その通行証」で守る（_member_gate_blocked）。
#  ・ジム会員（無料）は、オーナーが毎月取り込む Excel のメールアドレス（同じ鍵のハッシュ・gym_roster）と照合する。
#  ・確認コードはハッシュだけを保存する。メールアドレス・コードはログに出さない。
#  ・コードの入力ミス・メールの送信は回数を制限する（総当たり・メール爆撃の対策）。
#  ・以前の「メール＋パスワード」の accounts は、鍵があれば起動時にハッシュへ移し、元のアドレスとパスワードは消す
#    （_migrate_password_accounts。オーナー了承 2026-12-27）。
# ══════════════════════════════════════════════════════════════
# 会員に案内するまで、画面（設定の欄・合言葉の画面のログイン）を出さず、新しい登録も受け付けない
# （オーナー指示 2026-11-15：「会員登録や有料化など新しい取り組みは今日しないで」）。2026-12-27 から受付中（下の既定値）。
# すでに登録された人はログインできる（受付前でも、登録済みのアドレスにだけコードを送る）。
# 2026-12-27 オーナー指示「会員さんへの登録のお願いは今日から始めます」で既定をオンにした。
# 止めたいときは環境変数 ACCOUNT_UI_ENABLED=0（登録済みの人のログインは止まらない）。
ACCOUNT_UI_ENABLED = os.environ.get("ACCOUNT_UI_ENABLED", "1").strip() != "0"
ACCOUNT_KEY_MIN_LEN = 32             # EMAIL_HASH_KEY の最低の長さ（短い鍵は総当たりで破られうる）
ACCOUNT_CODE_TTL_MIN = 15            # ログインの確認コードの有効時間
ACCOUNT_CODE_MAX_ATTEMPTS = 5        # 1つの確認コードで間違えてよい回数
ACCOUNT_LOGIN_MAX_FAILS = 8          # 同じIPからのコードの入力ミスがこの回数に達したら一時ロック
ACCOUNT_LOGIN_WINDOW_SEC = 900
ACCOUNT_MAIL_MIN_GAP_SEC = 60        # 同じ宛先へ確認メールを送る間隔
ACCOUNT_MAIL_MAX_PER_EMAIL = 5       # 同じ宛先へ1時間に送る上限
ACCOUNT_MAIL_MAX_PER_IP = 20         # 同じIPから1時間に送る上限
ACCOUNT_GATE_MESSAGE = ("ご利用には、メールアドレスの登録（ログイン）が必要です。"
                        "設定の「📧 メールアドレスで登録・ログイン」からお手続きください。")
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_login_fails = {}                    # ip -> [失敗時刻(epoch), ...]
_login_fails_lock = threading.Lock()
_mail_sends = {}                     # ("email"|"ip", 値) -> [送信時刻(epoch), ...]
_mail_sends_lock = threading.Lock()


def _norm_email(v):
    """照合用にそろえる（全角・半角、大文字・小文字、前後の空白）。"""
    return unicodedata.normalize("NFKC", str(v or "")).strip().lower()


def _valid_email(email):
    return bool(email) and len(email) <= 254 and bool(_EMAIL_RE.match(email))


def _email_key():
    """メールアドレスのハッシュに使う鍵。未設定・短すぎるときは None（アカウントの登録・ログインを止める）。"""
    key = (os.environ.get("EMAIL_HASH_KEY") or "").strip()
    return key if len(key) >= ACCOUNT_KEY_MIN_LEN else None


def _email_hash(email):
    """メールアドレスの代わりに保存する値（鍵つきの HMAC-SHA256・16進）。鍵が無ければ例外。"""
    key = _email_key()
    if not key:
        raise RuntimeError("EMAIL_HASH_KEY is not set")
    return hmac.new(key.encode("utf-8"), _norm_email(email).encode("utf-8"), hashlib.sha256).hexdigest()


def _account_by_uid(uid):
    uid = (uid or "").strip()
    if not uid:
        return None
    conn = _get_conn()
    try:
        cur = conn.cursor()
        cur.execute(f"SELECT email_hash, user_id FROM email_accounts WHERE user_id={PH}", (uid,))
        r = cur.fetchone()
    finally:
        conn.close()
    return {"email_hash": r[0], "user_id": r[1]} if r else None


def _account_by_hash(eh):
    if not eh:
        return None
    conn = _get_conn()
    try:
        cur = conn.cursor()
        cur.execute(f"SELECT email_hash, user_id FROM email_accounts WHERE email_hash={PH}", (eh,))
        r = cur.fetchone()
    finally:
        conn.close()
    return {"email_hash": r[0], "user_id": r[1]} if r else None


def _migrate_password_accounts():
    """以前の「メール＋パスワード」のアカウントを、メールのハッシュだけの形へ移し、元のアドレスとパスワードを消す。
    鍵が無いあいだは何もしない（鍵を入れた次の起動で移す）。何度呼んでも同じ結果になる。"""
    if not _email_key():
        return
    try:
        with _db_lock:
            conn = _get_conn()
            try:
                cur = conn.cursor()
                cur.execute("SELECT email, user_id, created_at FROM accounts")
                rows = cur.fetchall()
                for email, uid, created in rows:
                    eh = _email_hash(email)
                    cur.execute(f"SELECT 1 FROM email_accounts WHERE email_hash={PH} OR user_id={PH}", (eh, uid))
                    if not cur.fetchone():
                        cur.execute(f"INSERT INTO email_accounts (email_hash, user_id, created_at, last_login_at) "
                                    f"VALUES ({PH},{PH},{PH},NULL)", (eh, uid, created))
                cur.execute("DELETE FROM accounts")
                cur.execute("DELETE FROM account_pending")
                cur.execute("DELETE FROM account_reset_codes")
                conn.commit()
            finally:
                conn.close()
        if rows:
            app.logger.warning("migrated %d password accounts to email hashes", len(rows))
    except Exception as e:
        app.logger.error("password account migration failed: %s", type(e).__name__)


def _login_locked(ip):
    now = time.time()
    with _login_fails_lock:
        fails = [t for t in _login_fails.get(ip, []) if now - t < ACCOUNT_LOGIN_WINDOW_SEC]
        _login_fails[ip] = fails
        return len(fails) >= ACCOUNT_LOGIN_MAX_FAILS


def _login_fail(ip):
    with _login_fails_lock:
        _login_fails.setdefault(ip, []).append(time.time())


def _mail_send_allowed(email_key, ip):
    """確認メールを送ってよいか（同じ宛先は60秒あけて1時間に5通まで・同じIPは1時間に20通まで）。
    送ってよければ記録して True。第三者が会員の受信箱へ大量に送ったり、届いたコードを次々に
    無効にしてログインを邪魔したりできないようにする。email_key は宛先のハッシュ（アドレスを手元に残さない）。"""
    now = time.time()
    with _mail_sends_lock:
        e = [t for t in _mail_sends.get(("email", email_key), []) if now - t < 3600]
        i = [t for t in _mail_sends.get(("ip", ip), []) if now - t < 3600]
        if (e and now - e[-1] < ACCOUNT_MAIL_MIN_GAP_SEC) or len(e) >= ACCOUNT_MAIL_MAX_PER_EMAIL \
                or len(i) >= ACCOUNT_MAIL_MAX_PER_IP:
            _mail_sends[("email", email_key)], _mail_sends[("ip", ip)] = e, i
            return False
        _mail_sends[("email", email_key)] = e + [now]
        _mail_sends[("ip", ip)] = i + [now]
        return True


def _device_token_for(uid):
    """その user_id の通行証。あれば同じものを返し（別の端末を締め出さない）、無ければ新しく作る。"""
    with _db_lock:
        conn = _get_conn()
        try:
            cur = conn.cursor()
            cur.execute(f"SELECT token FROM member_devices WHERE user_id={PH}", (uid,))
            row = cur.fetchone()
            if row and row[0]:
                return row[0]
            token = secrets.token_urlsafe(24)
            cur.execute(f"INSERT INTO member_devices (user_id, token, activated_at) VALUES ({PH},{PH},{PH})",
                        (uid, token, datetime.datetime.now(JST).isoformat()))
            conn.commit()
            return token
        finally:
            conn.close()


def _owns_uid(uid, token):
    """この端末がその user_id の持ち主か（アカウントを結びつけてよいか）。DBが読めなければ例外。
    ・通行証があるIDは、その通行証を持っていること（＝合言葉を通った本人の端末）。
    ・通行証の無いIDは、合言葉が有効なあいだは不可（先に合言葉）。有料化後は、新しく始めた人だけ可
      （開始日より前から記録がある会員のIDは、他人が知っていても乗っ取れないように不可）。"""
    saved = _device_token(uid)
    if saved:
        return bool(token) and secrets.compare_digest(saved, token)
    if _member_gate_active():
        return False
    start = _billing_start_date()
    first = _first_activity_date(uid)
    return not (start and first and first < start)


def _profile_brief(uid):
    try:
        conn = _get_conn()
        try:
            cur = conn.cursor()
            cur.execute(f"SELECT display_name, gender, goal FROM user_profile WHERE user_id={PH}", (uid,))
            p = cur.fetchone()
        finally:
            conn.close()
    except Exception:
        p = None
    return {"display_name": p[0] if p else None, "gender": p[1] if p else None, "goal": p[2] if p else None}


def _send_account_mail(email, subject, body):
    user, pw = _gmail_creds()
    if not user or not pw:
        raise RuntimeError("mail not configured")
    msg = MIMEText(body + "\n\nリオールジム ABダイエット", "plain", "utf-8")
    msg["Subject"] = Header(subject, "utf-8")
    msg["From"] = user
    msg["To"] = email
    _smtp_send(user, pw, email, msg.as_bytes())


def _code_ok(code, code_hash):
    return code.isdigit() and len(code) == 6 and check_password_hash(code_hash, code)


@app.route("/api/account/status")
def api_account_status():
    """この端末（user_id）が登録済みか、ジム会員として照合できたか。メールアドレスは持っていないので返さない。"""
    uid = (request.args.get("user_id") or "").strip()
    token = (request.headers.get("X-Device-Token") or request.args.get("token") or "").strip()
    try:
        acc = _account_by_uid(uid)
        gym = bool(acc) and _is_gym_member(uid)
    except Exception as e:
        app.logger.warning("account status failed: %s", type(e).__name__)
        return jsonify({"error": "読み込みに失敗しました"}), 503
    # 登録済みの記録でも、この端末が通行証を持っていなければログインの欄を出す
    # （連携コードで記録だけ切り替えた端末など。Codex 指摘 2026-12-27）
    return jsonify({"registered": bool(acc), "this_device": bool(acc) and _is_unlocked(uid, token),
                    "gym": gym, "enabled": ACCOUNT_UI_ENABLED, "ready": bool(_email_key())})


@app.route("/api/account/code", methods=["POST"])
def api_account_code():
    """ログイン（初めてなら登録）の確認コードをメールで送る。登録の有無は答えない（応答はいつも同じ）。"""
    data = request.get_json(silent=True) or {}
    email = _norm_email(data.get("email"))
    if not _valid_email(email):
        return jsonify({"error": "メールアドレスの形式が正しくありません。"}), 400
    if not _email_key():
        return jsonify({"error": "現在メールアドレスでのログインを準備中です。しばらくお待ちください。"}), 503
    ok_msg = {"ok": True, "message": "確認コードをメールで送りました。届いた6桁のコードを入力してください。"}
    try:
        eh = _email_hash(email)
        if not _mail_send_allowed(eh, _client_ip()):
            return jsonify({"error": "確認メールの送信が続いています。少し時間をおいてお試しください。"}), 429
        # 受付前（会員に案内する前）は、登録済みのアドレスにだけ送る（新しい登録はまだ受け付けない）
        if not ACCOUNT_UI_ENABLED and not _account_by_hash(eh):
            return jsonify(ok_msg)
        code = f"{secrets.randbelow(1000000):06d}"
        now = datetime.datetime.now(JST)
        expires = (now + datetime.timedelta(minutes=ACCOUNT_CODE_TTL_MIN)).isoformat()
        with _db_lock:
            conn = _get_conn()
            try:
                cur = conn.cursor()
                cur.execute(f"DELETE FROM email_login_codes WHERE email_hash={PH}", (eh,))
                cur.execute(f"INSERT INTO email_login_codes (email_hash, code_hash, expires_at, attempts, created_at) "
                            f"VALUES ({PH},{PH},{PH},0,{PH})", (eh, generate_password_hash(code), expires, now.isoformat()))
                conn.commit()
            finally:
                conn.close()
        _send_account_mail(email, "[ABダイエット] ログインの確認コード",
                           "ABダイエットのログイン（メールアドレスの登録）の確認コードです。\n\n"
                           f"確認コード：{code}\n\n"
                           f"アプリの画面にこの6桁を入力してください（{ACCOUNT_CODE_TTL_MIN}分間有効）。\n"
                           "このコードは誰にも教えないでください。リオールジムのスタッフがコードをお尋ねすることはありません。\n"
                           "お心当たりが無い場合は、このメールは破棄してください（何も変わりません）。")
    except Exception as e:
        app.logger.error("account code mail failed: %s", type(e).__name__)
        return jsonify({"error": "確認コードのメールを送れませんでした。時間をおいてもう一度お試しください。"}), 503
    return jsonify(ok_msg)


# 別の端末の記録を、ログインしたアカウントの記録へ合流させる（オーナー指示 2026-12-27：
# 「会員登録をした際に、もともとそれぞれのスマホに入れていたデータが消えないように、しっかり引き継がれるように」）。
# ・日ごとの記録は、アカウント側に無い日だけ移す（同じ日に両方あるときはアカウント側を残し、端末側も消さない）。
# ・履歴・ログ（解析の回数・操作の記録・運営からのメッセージなど）は、そのままアカウントの記録へ付け替える。
# ・プロフィールは、アカウント側で空の項目だけ端末側の値で埋める。
# ・支払い（billing_accounts）と通行証（member_devices）は動かさない。
_MERGE_KEYED_TABLES = {              # テーブル → user_id 以外で1件を決める列
    "daily_b_count": ("date",), "daily_weight": ("date",), "daily_meals": ("date",),
    "daily_nutrition": ("date",), "daily_exercise": ("date",), "daily_diary": ("date",),
    "meal_points": ("date",), "weight_removed": ("date", "weight"), "meal_album": ("date", "item_id"),
    "meal_point_bonus": ("reason",), "meal_point_sticker": (), "survey_responses": ("survey_id",),
}
_MERGE_LOG_TABLES = ("usage_log", "action_log", "staff_comments", "feedback", "coach_messages")
_MERGE_PROFILE_COLS = ("display_name", "gender", "goal", "height_cm")


def _merge_records(src, dst):
    """src の記録を dst へ合流させる。移した件数を返す。1つのテーブルで失敗しても、ほかは続ける。"""
    if not src or not dst or src == dst:
        return 0
    moved = 0
    with _db_lock:
        conn = _get_conn()
        try:
            cur = conn.cursor()
            # アカウント側に、合流を始める前から食事（明細かアルバム）があった日。この日のアルバムは元の記録に残す。
            # 合流の途中で移した行を数えないよう、先に決めておく（Codex 指摘 2026-12-27）
            meal_days = set()
            try:
                for t in ("daily_meals", "meal_album"):
                    cur.execute(f"SELECT DISTINCT date FROM {t} WHERE user_id={PH}", (dst,))
                    meal_days.update(r[0] for r in cur.fetchall())
            except Exception:
                conn.rollback()
            for tbl, keys in _MERGE_KEYED_TABLES.items():
                try:
                    cur.execute(f"SELECT * FROM {tbl} WHERE user_id={PH}", (src,))
                    cols = [d[0] for d in cur.description]
                    rows = cur.fetchall()
                    for row in rows:
                        rec = dict(zip(cols, row))
                        cond = " AND ".join(f"{k}={PH}" for k in keys)
                        params = [rec[k] for k in keys]
                        cur.execute(f"SELECT 1 FROM {tbl} WHERE user_id={PH}" + (f" AND {cond}" if cond else ""),
                                    [dst] + params)
                        if cur.fetchone():
                            continue            # アカウント側に同じ日の記録がある：どちらも消さずに残す
                        if tbl in ("meal_album", "daily_meals") and rec["date"] in meal_days:
                            # アカウント側にその日の食事（明細かアルバム）があった日は、明細もアルバムも元の記録に残す
                            # （明細とアルバムが食い違うと、保存や内訳の補完のときに片方の写真が消されるため。Codex 指摘 2026-12-27）
                            continue
                        if tbl == "daily_weight" and (_is_removed_weight(cur, dst, rec["date"], rec["weight"])
                                                      or _is_removed_weight(cur, src, rec["date"], rec["weight"])):
                            continue            # 運営が入力ミスとして消した体重は戻さない（Codex 指摘 2026-12-27）
                        use = [c for c in cols if c != "id"]
                        vals = [dst if c == "user_id" else rec[c] for c in use]
                        cur.execute(f"INSERT INTO {tbl} ({', '.join(use)}) VALUES ({', '.join([PH] * len(use))})", vals)
                        cur.execute(f"DELETE FROM {tbl} WHERE user_id={PH}" + (f" AND {cond}" if cond else ""),
                                    [src] + params)
                        moved += 1
                    conn.commit()
                except Exception as e:
                    conn.rollback()
                    app.logger.warning("merge %s failed: %s", tbl, type(e).__name__)
            for tbl in _MERGE_LOG_TABLES:
                try:
                    cur.execute(f"UPDATE {tbl} SET user_id={PH} WHERE user_id={PH}", (dst, src))
                    moved += max(0, cur.rowcount or 0)
                    conn.commit()
                except Exception as e:
                    conn.rollback()
                    app.logger.warning("merge %s failed: %s", tbl, type(e).__name__)
            try:
                cur.execute(f"SELECT {', '.join(_MERGE_PROFILE_COLS)}, is_vip FROM user_profile WHERE user_id={PH}", (src,))
                sp = cur.fetchone()
                if sp:
                    cur.execute(f"SELECT {', '.join(_MERGE_PROFILE_COLS)}, is_vip FROM user_profile WHERE user_id={PH}", (dst,))
                    dp = cur.fetchone()
                    ts = datetime.datetime.now(JST).isoformat()
                    if not dp:
                        cur.execute(f"INSERT INTO user_profile (user_id, {', '.join(_MERGE_PROFILE_COLS)}, is_vip, updated_at) "
                                    f"VALUES ({', '.join([PH] * (len(_MERGE_PROFILE_COLS) + 3))})", [dst] + list(sp) + [ts])
                    else:
                        fill = [(c, sp[i]) for i, c in enumerate(_MERGE_PROFILE_COLS) if dp[i] in (None, "") and sp[i] not in (None, "")]
                        for c, v in fill:
                            cur.execute(f"UPDATE user_profile SET {c}={PH}, updated_at={PH} WHERE user_id={PH}", (v, ts, dst))
                        if sp[-1] and not dp[-1]:
                            cur.execute(f"UPDATE user_profile SET is_vip={PH} WHERE user_id={PH}", (sp[-1], dst))
                    conn.commit()
            except Exception as e:
                conn.rollback()
                app.logger.warning("merge profile failed: %s", type(e).__name__)
        finally:
            conn.close()
    return moved


def _login_response(uid):
    try:
        token = _device_token_for(uid)
    except Exception as e:
        app.logger.error("account token failed: %s", type(e).__name__)
        token = None
    try:
        gym = _is_gym_member(uid)
    except Exception:
        gym = False
    return jsonify({"ok": True, "user_id": uid, "token": token, "gym": gym, "profile": _profile_brief(uid)})


@app.route("/api/account/verify", methods=["POST"])
def api_account_verify():
    """メールに届いたコードを確かめる。登録済みのアドレスならその記録へログイン、初めてならこの端末の記録で登録する。"""
    data = request.get_json(silent=True) or {}
    uid = (data.get("user_id") or "").strip()
    email = _norm_email(data.get("email"))
    code = str(data.get("code") or "").strip()
    ip = _client_ip()
    if _login_locked(ip):
        return jsonify({"error": "コードの入力ミスが続いたため、しばらくお待ちください（約15分）。"}), 429
    if not _email_key():
        return jsonify({"error": "現在メールアドレスでのログインを準備中です。しばらくお待ちください。"}), 503
    bad = jsonify({"error": "確認コードが違うか、期限が切れています。もう一度コードを送ってください。"}), 400
    try:
        eh = _email_hash(email)
        with _db_lock:
            conn = _get_conn()
            try:
                cur = conn.cursor()
                cur.execute(f"SELECT code_hash, expires_at, attempts FROM email_login_codes WHERE email_hash={PH}", (eh,))
                row = cur.fetchone()
                if not row or row[1] < datetime.datetime.now(JST).isoformat() or int(row[2]) >= ACCOUNT_CODE_MAX_ATTEMPTS:
                    _login_fail(ip)
                    return bad
                if not _code_ok(code, row[0]):
                    cur.execute(f"UPDATE email_login_codes SET attempts=attempts+1 WHERE email_hash={PH}", (eh,))
                    conn.commit()
                    _login_fail(ip)
                    return bad
            finally:
                conn.close()
        # コードは、ログイン・登録が成り立つと決まってから消す（合言葉の入力を求められた人が、同じコードでやり直せるように）
        ts = datetime.datetime.now(JST).isoformat()
        acc = _account_by_hash(eh)
        merge_from = None
        if acc:
            target = acc["user_id"]
            # この端末に別の記録があれば、あとでアカウントの記録へ合流させる（その記録の持ち主の端末で、
            # まだ別のアドレスに結びついていない記録だけ。他人の記録を取り込めないように）
            if uid and uid != target and not _account_by_uid(uid) \
                    and _owns_uid(uid, request.headers.get("X-Device-Token", "")):
                merge_from = uid
        else:
            # 初めてのアドレス：この端末の記録に結びつける（その記録の持ち主の端末だけ）
            if not ACCOUNT_UI_ENABLED:
                return jsonify({"error": "メールアドレスの登録は現在受け付けていません。"}), 403
            if not uid:
                return jsonify({"error": "端末を識別できませんでした。アプリを開き直してください。"}), 400
            if not _owns_uid(uid, request.headers.get("X-Device-Token", "")):
                if _member_gate_active():
                    return jsonify({"error": MEMBER_GATE_MESSAGE, "unlock_required": True}), 403
                return jsonify({"error": "この端末では登録できません。お手数ですがリオールジムのスタッフにお問い合わせください。"}), 403
            if _account_by_uid(uid):
                return jsonify({"error": "この端末の記録は、別のメールアドレスで登録済みです。"
                                         "登録したメールアドレスでログインしてください。"}), 409
            target = uid
        with _db_lock:
            conn = _get_conn()
            try:
                cur = conn.cursor()
                cur.execute(f"DELETE FROM email_login_codes WHERE email_hash={PH}", (eh,))
                if not cur.rowcount:
                    return bad          # 同時に送られた同じコードは1回だけ使える
                if acc:
                    cur.execute(f"UPDATE email_accounts SET last_login_at={PH} WHERE email_hash={PH}", (ts, eh))
                else:
                    cur.execute(f"INSERT INTO email_accounts (email_hash, user_id, created_at, last_login_at) "
                                f"VALUES ({PH},{PH},{PH},{PH})", (eh, target, ts, ts))
                conn.commit()
            finally:
                conn.close()
    except Exception as e:
        app.logger.error("account verify failed: %s", type(e).__name__)
        return jsonify({"error": "ログインできませんでした。時間をおいてもう一度お試しください。"}), 503
    if merge_from:
        try:
            _merge_records(merge_from, target)
        except Exception as e:      # 合流に失敗してもログインは止めない（端末の記録はそのまま残っている）
            app.logger.error("account merge failed: %s", type(e).__name__)
    # 成功しても、このIPの失敗の記録は消さない（自分のアカウントで成功を挟めばロックを避けられてしまうため）。
    return _login_response(target)


try:
    _migrate_password_accounts()
except Exception:
    pass


def _save_user_goal(uid, gender, goal):
    """会員の性別・目標(減量/維持/増量)を user_profile へ保存する（レポートの目的別集計用）。
    食事解析リクエストに毎回付いてくる値を随時保存するため、既存会員も
    プロフィールを保存し直さなくても次回の利用時に自動で反映される。"""
    uid    = (uid or "").strip()
    gender = gender if gender in _VALID_GENDERS else None
    goal   = goal   if goal   in _VALID_GOALS   else None
    if not uid or (gender is None and goal is None):
        return
    ts = datetime.datetime.now(JST).isoformat()
    try:
        with _db_lock:
            conn = _get_conn()
            try:
                cur = conn.cursor()
                if USE_PG:
                    cur.execute(
                        """INSERT INTO user_profile (user_id, gender, goal, updated_at)
                           VALUES (%s, %s, %s, %s)
                           ON CONFLICT (user_id) DO UPDATE SET
                             gender     = COALESCE(EXCLUDED.gender, user_profile.gender),
                             goal       = COALESCE(EXCLUDED.goal,   user_profile.goal),
                             updated_at = EXCLUDED.updated_at""",
                        (uid, gender, goal, ts)
                    )
                else:
                    cur.execute(
                        """INSERT INTO user_profile (user_id, gender, goal, updated_at)
                           VALUES (?, ?, ?, ?)
                           ON CONFLICT(user_id) DO UPDATE SET
                             gender     = COALESCE(excluded.gender, user_profile.gender),
                             goal       = COALESCE(excluded.goal,   user_profile.goal),
                             updated_at = excluded.updated_at""",
                        (uid, gender, goal, ts)
                    )
                conn.commit()
            finally:
                conn.close()
    except Exception:
        pass  # 集計用の付帯情報のため、保存に失敗しても解析処理は続行する


def _save_user_height(uid, height_cm):
    """会員の身長(cm)を user_profile へ保存する（ダッシュボードのBMI表示用）。
    身長は減量幅の目安に関わるため、管理画面で各会員のBMIを出せるようにする。
    値が無効・未入力のときは何もしない（既存値は消さない）。"""
    uid = (uid or "").strip()
    if not uid or height_cm is None or height_cm == "":
        return
    try:
        h = float(height_cm)
    except (TypeError, ValueError):
        return
    if h < 100 or h > 250:   # 明らかに不正な値は無視
        return
    h_str = str(round(h, 1))
    ts = datetime.datetime.now(JST).isoformat()
    try:
        with _db_lock:
            conn = _get_conn()
            try:
                cur = conn.cursor()
                if USE_PG:
                    cur.execute(
                        """INSERT INTO user_profile (user_id, height_cm, updated_at)
                           VALUES (%s, %s, %s)
                           ON CONFLICT (user_id) DO UPDATE SET
                             height_cm  = EXCLUDED.height_cm,
                             updated_at = EXCLUDED.updated_at""",
                        (uid, h_str, ts)
                    )
                else:
                    cur.execute(
                        """INSERT INTO user_profile (user_id, height_cm, updated_at)
                           VALUES (?, ?, ?)
                           ON CONFLICT(user_id) DO UPDATE SET
                             height_cm  = excluded.height_cm,
                             updated_at = excluded.updated_at""",
                        (uid, h_str, ts)
                    )
                conn.commit()
            finally:
                conn.close()
    except Exception:
        pass  # 付帯情報のため、保存に失敗しても処理は続行する


_backfill_done = False
_backfill_started = False  # バックグラウンド復元を二重起動しないためのフラグ


def _parse_meal_payload_total(payload):
    """daily_meals の payload から、その日の食事Bカウント合計を算出する。
    payload = { mealKey: { items: [ { result: { total_b_count: N } } ] } }。
    旧データの複数食事キー（breakfast/lunch/...）も合算する。"""
    try:
        data = json.loads(payload) if isinstance(payload, str) else payload
    except Exception:
        return 0.0
    if not isinstance(data, dict):
        return 0.0
    total = 0.0
    for _mk, mv in data.items():
        if not isinstance(mv, dict):
            continue
        items = mv.get("items")
        if not isinstance(items, list):
            continue
        for it in items:
            if not isinstance(it, dict):
                continue
            res = it.get("result")
            if isinstance(res, dict) and res.get("total_b_count") is not None:
                try:
                    total += float(res.get("total_b_count") or 0)
                except (TypeError, ValueError):
                    pass
    return total


def backfill_bcount_from_meals():
    """障害で取りこぼした日ごとのBカウントを、食事明細(daily_meals)から再計算して復元する。
    既存の daily_b_count は上書きせず、まだ無い(user_id, date)だけを補完する（非破壊）。
    PostgreSQL(本番データ)に接続しているときだけ実行する。"""
    global _backfill_done
    if _backfill_done or not USE_PG:
        return
    try:
        conn = _get_conn()
        try:
            cur = conn.cursor()
            cur.execute("SELECT user_id, date, payload FROM daily_meals")
            meal_rows = cur.fetchall()
            cur.execute("SELECT user_id, date, ex_b_count FROM daily_exercise")
            ex_map = {(r[0], r[1]): (r[2] or 0) for r in cur.fetchall()}
            cur.execute("SELECT user_id, date FROM daily_b_count")
            existing = {(r[0], r[1]) for r in cur.fetchall()}
            ts = datetime.datetime.now(JST).isoformat()
            inserted = 0
            for uid, date, payload in meal_rows:
                if (uid, date) in existing:
                    continue  # 既存の値は尊重して上書きしない
                food_total = _parse_meal_payload_total(payload)
                if food_total <= 0:
                    continue
                net = max(0.0, food_total - float(ex_map.get((uid, date), 0) or 0))
                cur.execute(
                    f"""INSERT INTO daily_b_count (user_id, date, b_count, created_at)
                        VALUES ({PH}, {PH}, {PH}, {PH})
                        ON CONFLICT (user_id, date) DO NOTHING""",
                    (uid, date, net, ts),
                )
                inserted += 1
            conn.commit()
            print(f"[BACKFILL] 食事明細から {inserted} 件のBカウント履歴を復元しました")
        finally:
            conn.close()
        _backfill_done = True
    except Exception as _e:
        print(f"[BACKFILL][WARN] Bカウント履歴の復元に失敗: {_e}")


# 起動時、本番DBに繋がっていれば取りこぼし分を自動復元する
try:
    backfill_bcount_from_meals()
except Exception as _e:
    print(f"[BACKFILL][WARN] 起動時復元に失敗: {_e}")

# ── 管理者認証 ──────────────────────────────────────────────
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "abDiet2024admin")

# 管理画面のURL。/admin だと推測されやすく会員に存在を知られてしまうため、
# 専用のパスにする（環境変数 ADMIN_URL_PATH で変更可能）。
# 旧 /admin 系のURLはすべて404になり、外からは存在が分からない。
ADMIN_URL_PATH = os.environ.get("ADMIN_URL_PATH", "reall-kanri").strip("/")
ADMIN_BASE = f"/{ADMIN_URL_PATH}"

# 食事解析に使うモデル。環境変数 ANALYSIS_MODEL で差し替え可能にしてあるため、
# 万一Sonnet 5で不具合が出てもRenderの環境変数に "claude-sonnet-4-6" を入れるだけで
# コード変更・再デプロイなしに即座に元へ戻せる。
ANALYSIS_MODEL = (os.environ.get("ANALYSIS_MODEL", "").strip() or "claude-sonnet-5")

# 思考（adaptive thinking）は使わない設定。
# Sonnet 5は thinking を省略すると自動で思考ONになり、出力トークン（＝コスト）が
# 大きく増える。また栄養推定のような max_tokens が小さい呼び出しでは、思考だけで
# 枠を使い切って回答が途中で切れる危険がある。従来のSonnet 4.6と同じ挙動に揃えるため
# 全ての解析で明示的にオフにする。
THINKING_OFF = {"type": "disabled"}

# ── 解析モデルの切り替え（オーナー指示 2026-11-28：「Sonnet 5.5 が同じ以上の精度なら、そのまま乗り換えて」）──
# 管理画面の「🤖 解析モデルの比較・切り替え」で、実際の会員の写真で Sonnet 5 と 5.5 を比べてから切り替える。
# 選んだモデルは settings の ANALYSIS_MODEL_SETTING_KEY に残り、再デプロイなしで全ての解析に効く
# （未設定・不正な値・DBが読めないときは環境変数 ANALYSIS_MODEL＝従来どおり）。
ANALYSIS_MODEL_FALLBACK = "claude-sonnet-5"        # 5.5 が断った（refusal）ときに1回だけ使う
ANALYSIS_MODEL_CHOICES = ("claude-sonnet-5", "claude-sonnet-5-5")
ANALYSIS_MODEL_SETTING_KEY = "analysis-model"
_analysis_model_cache = {"v": None, "at": 0.0}


def _analysis_model():
    """いま解析に使うモデル。settings を30秒だけ覚えておく（解析のたびにDBを読まない）。"""
    now = time.monotonic()
    if _analysis_model_cache["v"] and now - _analysis_model_cache["at"] < 30.0:
        return _analysis_model_cache["v"]
    try:
        v = (_get_setting(ANALYSIS_MODEL_SETTING_KEY, "") or "").strip()
    except Exception:
        v = ""
    model = v if v in ANALYSIS_MODEL_CHOICES else ANALYSIS_MODEL
    _analysis_model_cache.update(v=model, at=now)
    return model


def _thinking_off(model):
    """思考オフの指定をモデルに合わせる。Sonnet 5.5 は {"type": "disabled"} を受け付けない（400）ため、
    いちばん低い設定 {"type": "between_tools"}（考えずに答える・効果は従来の思考オフと同じ）を送る。"""
    return {"type": "between_tools"} if model == "claude-sonnet-5-5" else dict(THINKING_OFF)

# 食事分析1回あたりの概算コスト（円）。通常解析はSonnet 5（入力$3/出力$15。
# ただし2026-08-31までは導入価格 $2/$10）。画像1024px・思考オフ・出力約1300トークンで、
# 導入価格中は約¥3、9月以降は約¥4.5。ならして¥4を既定値とする。為替やモデルを変えたら調整。
COST_PER_ANALYSIS_JPY = float(os.environ.get("COST_PER_ANALYSIS_JPY", "4"))

def _is_admin_authed():
    """Basic認証（従来のデスクトップ向け）と X-Admin-Password ヘッダー
    （スマホ向け・管理画面のログインフォームが付与）の両方を受け付ける。"""
    auth = request.authorization
    if auth and auth.password == ADMIN_PASSWORD:
        return True
    if request.headers.get("X-Admin-Password") == ADMIN_PASSWORD:
        return True
    return False


def _admin_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if not _is_admin_authed():
            # 管理APIは未認証だと404を返す（401だと「管理APIが存在する」こと自体が
            # 分かってしまうため。管理画面のログインフォームは r.ok で判定するので
            # 404でも問題なく動く）。管理ページ（バックアップ等）はBasic認証を促す。
            if request.path.startswith("/api/"):
                return jsonify({"error": "not found"}), 404
            return Response(
                "認証が必要です",
                401,
                {"WWW-Authenticate": 'Basic realm="AB Diet Admin"'},
            )
        return f(*args, **kwargs)
    return decorated

ANALYSIS_PROMPT = """この写真に写っている食事・食材をすべて特定し、以下のルールに基づいてBカウントを計算してください。

━━━━━━━━━━━━━━━━━━━━━━━
■ 商品パッケージ・お菓子の判定方法【最優先】
━━━━━━━━━━━━━━━━━━━━━━━
市販のお菓子・スナック・パッケージ商品が写っている場合は、次の手順で判定する：

【手順1】まず商品名を読み、その食材が「A食材」か「B食材」かを判断する。

【手順2】**web_search ツールが使える場合に限り**、市販のパッケージ商品で正確なカロリーに
   自信がないときだけ、商品名＋「カロリー」を検索して実際の栄養成分（kcal）を確認する。
   （例の検索語：「セブンイレブン チョコバナナアイス カロリー」「オレオ ビッツサンド 1袋 カロリー」）
   - **ツールが渡されていないときは検索せず、そのまま手順3の推定に進む**（存在しないツールを呼ばない）。
   - 検索してよいのは「市販のパッケージ商品・コンビニ商品」で、商品名がはっきり読み取れるときだけ。
     手料理・家庭料理・定食・一般的な食材（ご飯・肉・野菜など）では**絶対に検索しない**。
     解析が何倍も遅くなり、待っている会員の迷惑になる。
   - 検索は1回の解析で最大1回まで。見つからなければすぐ手順3の推定に進む。
   - 調べた実測kcalを reason 欄に必ず残す（例：「公式サイトの表示 240kcal」）。

【手順3】カロリーは“目分量”にせず、銘柄が分かるものは「既知の内容量（g/ml）× カロリー密度」または栄養成分表示から必ず計算する。
   その計算結果（kcal）を reason 欄に残し、B食材については以下の基準でカウントする：
   (a) 100〜200kcal → B 0.5カウント
   (b) 200〜400kcal → B 1カウント
   (c) 400〜800kcal → B 2カウント
   (d) 800kcalを超える → 400kcalごとに +1（800〜1200kcal → B3、1200〜1600kcal → B4）
   ※ A食材はどれだけでも0カウント。

【手順4・最重要】パッケージ商品は「商品まるごと1つ」で1項目として数える。
   商品全体のkcalが分かっているなら、それを中身（アイス・チョコ・バナナ・クッキー…）に分解して
   個別にカウントしてはいけない。分解すると同じカロリーを何度も数えてしまい、Bカウントが実際の倍以上になる。
   - ❌ 誤り：チョコバナナアイス240kcalを「アイス」「チョコ」「バナナ」の3項目に分けて合計B2にする
   - ✅ 正しい：「チョコバナナアイス（240kcal）」の1項目だけを作り、240kcalは200〜400なので【B1】
   - 商品全体のkcalを、必ず 100／200／400／800 のしきい値にそのまま当てはめること。
     240kcal は 200〜400 の範囲なので B1 であり、B2 にはならない（B2は400kcalを超えたときだけ）。

補足：
1. パッケージに記載された栄養成分表示が写真から読み取れる場合は、その実際のkcal値を最優先で使う
2. 読み取れない場合も、商品名から実際のkcal（一般的に知られている値）が分かるものは、その知識を使って判定する
3. 「1袋（パッケージ全体）」と「1食分（栄養成分表示の基準）」の違いに注意すること
   - 栄養成分表示が「6枚あたり」「1食分」など1袋全体ではない単位の場合は、1袋全体の合計kcalを計算して使う
   - 例：オレオ ビッツサンドバニラクリーム（6枚=87kcalと表示されているが1袋全体は200kcal超）→ 1袋食べたなら200kcal超 → B1
4. kcalも商品名もまったく特定できない場合のみ、見た目から推定したkcalで判定する

【絶対ルール】食材カテゴリは「A食材」と「B食材」の2種類のみ。「Good B」「グッドB」「Good B食材」は存在しない。必ずAかBに分類すること。

━━━━━━━━━━━━━━━━━━━━━━━
■ STEP1：食材の分類
━━━━━━━━━━━━━━━━━━━━━━━

【肉・魚・豆・乳製品の分類ルール（100gあたりのカロリー密度で判定）】
- B食材：100gあたり200kcalを超える食材
- A食材：100gあたり200kcal以下の食材
  例）鯛は100gあたり約120kcal → A食材

肉・魚・豆・乳製品のA食材例（100gあたり200kcal以下）：
- 鶏むね肉（皮なし）・ささみ（100gあたり約100〜108kcal）← A食材
  ※ 鶏むね肉（皮なし）・ささみ・サラダチキンは**300gでも500gでもB0**（量が多くてもkcalからBを付けない＝STEP2を当てない）。
    Bが付くのは皮つき・揚げ物（唐揚げ・フライ・カツ・チキン南蛮）・マヨやたれ・油で調理した分だけ（その分を別の項目にする）。
- 鶏レバー・ハツ（100gあたり約120〜145kcal）← A食材
- 豚もも・牛もも・牛ヒレ（100gあたり約128〜176kcal）← A食材
- 白身魚全般・えび・いか・たこ・ホタテ・貝類（100gあたり約70〜100kcal）← A食材
- マグロ赤身・鯛・鯵・鰹（100gあたり約100〜120kcal）← A食材
- 鯖缶（水煮）（100gあたり約174kcal）← A食材
- 豆腐・こんにゃく（100gあたり約56〜70kcal）← A食材
- 牛乳（100gあたり約67kcal）← A食材

肉・魚・豆・乳製品のB食材例（100gあたり200kcal超）：
- 鶏もも肉（皮あり）（100gあたり約204kcal）← B食材
- 豚バラ（100gあたり約366kcal）← B食材
- 牛バラ・牛カルビ（輸入牛約338kcal／和牛約472kcal）← B食材
- ひき肉（合挽き・豚・牛）（100gあたり約200〜250kcal）← B食材
- 鮭・サーモン（100gあたり約218kcal）← B食材
- ブリ（100gあたり約257kcal）← B食材
- サバ（100gあたり約247kcal）← B食材
- サンマ・ウナギ（100gあたり約255〜318kcal）← B食材
- ツナ缶（油漬け）（100gあたり約267kcal）← B食材
- ベーコン（100gあたり約400kcal）・ウインナー（約319kcal）・生ハム（約243kcal）・ロースハム（約211kcal）← B食材
- チーズ各種（100gあたり約300〜400kcal）← B食材
- 卵（鶏卵・全卵）（100gあたり約142〜150kcal）← 200kcal以下だが【例外的にB食材】として扱う（脂質・コレステロールが多いため）

- 納豆（100gあたり約190〜200kcal）← 【例外的にB食材】として扱う

━━━━━━━━━━━━━━━━━━━━━━━
■ 肉の部位別カロリー基準表【日本食品標準成分表ベース・100gあたり・生】
━━━━━━━━━━━━━━━━━━━━━━━
【最重要】肉のカロリーは“だいたい”で決めず、必ず下表の値を使って
「実重量(g) × 表の値 ÷ 100」で計算し、その式を reason に残すこと。
部位が特定できるのに幅のある範囲から低い方を選ぶ（過小評価）のは禁止。
脂身つきか脂身なしか迷ったら、**脂身つき（高い方）**を使う。

〈豚肉〉※すべて脂身つき・生
- 豚バラ（三枚肉・バラ薄切り・豚トロ含む）＝ 366kcal　← 最も脂が多い。250〜280kcal等の低い値を使わないこと
- 豚ロース ＝ 248kcal ／ 豚肩ロース ＝ 237kcal
- 豚もも ＝ 171kcal ／ 豚ヒレ ＝ 118kcal
- 豚ひき肉 ＝ 209kcal

〈牛肉〉※脂身つき・生。和牛は輸入牛よりかなり高い
- 牛バラ・カルビ ＝ 輸入 338kcal ／ 和牛 472kcal
- 牛サーロイン ＝ 輸入 273kcal ／ 和牛 460kcal
- 牛肩ロース ＝ 輸入 221kcal ／ 和牛 380kcal
- 牛もも ＝ 輸入 148kcal ／ 和牛 235kcal
- 牛ヒレ ＝ 輸入 123kcal ／ 和牛 207kcal
- 牛ひき肉 ＝ 251kcal

〈鶏肉〉
- 鶏もも（皮つき）＝ 204kcal ／ 鶏もも（皮なし）＝ 113kcal
- 鶏むね（皮つき）＝ 133kcal ／ 鶏むね（皮なし）＝ 105kcal
- 鶏ささみ ＝ 98kcal ／ 鶏手羽先 ＝ 207kcal ／ 鶏ひき肉 ＝ 171kcal

〈加工肉〉※脂質が多く、見た目の薄さに反してカロリー密度が高い
- ベーコン（ばらベーコン）＝ 400kcal　← 豚バラの加工品。185kcal等の低い値を使わないこと
  ※ショルダーベーコン（赤身主体）は178kcalだが、写真から判別できない限り通常のベーコン400kcalで計算する
- ウインナーソーセージ ＝ 319kcal ／ 生ハム ＝ 243kcal ／ ロースハム ＝ 211kcal

【薄切り肉の重量の目安】豚バラ薄切り1枚 ≒ 10〜15g、しゃぶしゃぶ用1枚 ≒ 8〜12g。
例）肉うどんの豚バラ薄切り5〜6枚 ≒ 60g → 60g × 366 ÷ 100 ≒ 220kcal → 200kcal超 → B1

※【卵の特例】卵（鶏卵・全卵・ゆで卵・目玉焼き・卵焼き・スクランブルエッグ等）は、カロリー密度が200kcal以下でも必ずB食材として扱う。A食材にはしないこと。
  卵1個（約50g・約75kcal）を基準に、【食べた個数ぶんを必ず合算した合計kcal】でSTEP2を適用する。
  1個ずつ別々に判定して各100kcal未満→B0にしてはいけない（過小評価になる）。複数個は必ず1品にまとめて合計で判定する。
  ・1個（約75kcal）→ 100kcal未満 → B0
  ・2個（約150kcal）→ 100〜200kcal → B0.5
  ・3個（約225kcal）→ 200kcal超 → B1
  ・卵焼き・厚焼き（卵2〜3個分＋砂糖・油）→ 約150〜250kcal → B0.5〜B1
  例）目玉焼き2個なら「50g×2＝100g × 約150kcal/100g ＝ 約150kcal → 100〜200 → B0.5」と計算してから判定する。

※【納豆の特例】納豆は必ずB食材として扱う（A食材にしない）。1パック（約40〜50g・約80〜100kcal）を基準に、実際に食べた量の実kcalでSTEP2を適用する（1パックのみなら100kcal未満でB0、複数パックで100kcal以上ならB0.5〜）。

【肉・魚・豆・乳製品以外の分類ルール（1人前の標準カロリーで判定）】
- A食材：1人前の標準カロリーが120kcal未満 → Bカウント0
- B食材：1人前の標準カロリーが120kcal以上 → 実際のkcalでSTEP2を適用

A食材例：
- 野菜全般（生・加熱・炒め・茹でいずれも）、きのこ類、海藻類
- 果物のほとんど（りんご・キウイ・みかん・オレンジ・いちご・ぶどう・なし・もも・すいか・メロン・ベリー類など）
  → 通常量では1人前120kcal未満のためA食材＝Bカウント0。
  【唯一の例外】バナナだけはB食材として扱い、食べた本数の実kcalでSTEP2判定する（下記B食材例を参照）。
  ※アボカドは果物ではなく高脂質のため別扱い（1個約250kcal → B食材寄り。量で判定）。
- お茶・ブラックコーヒー・水
- 調味料少量（塩・醤油・酢・ハーブ・スパイスなど）
- プロテインパウダー単体（牛乳で割らないもの）
- 上記A食材のみで作った手作りスムージー

B食材例：
- 白米・玄米・チャーハン（1杯150g≒250kcal）
- パン全般（食パン・全粒粉パンなど）
- 麺類（そば・うどん・ラーメン・パスタなど、1人前≒270〜350kcal）
- 芋類（さつまいも・じゃがいもなど、100g≒100〜130kcal）
- かぼちゃ【必ずB食材として扱う・A食材にしない】野菜だが糖質が多く芋類に近いため、category は必ず "B" にする。
  Bは量（重さ）の早見表で決める（煮物・蒸し・焼き・ゆでなど、かぼちゃそのものの料理。1gあたり約0.9kcalで計算する）：
  ・2〜3切れ・小鉢1個（〜110g）→ B0
  ・4〜6切れ・小鉢大盛り（110〜220g）→ B0.5
  ・7〜12切れ（220〜440g）→ B1（440g超はkcalのSTEP2）
  ※1切れ（一口大）≒35g。name か amount に「◯切れ」か「◯g」を必ず書く（アプリ側でも重さから確かめる）。
  ※同じ量なら毎回同じB・同じ category にする。かぼちゃサラダ（マヨネーズ）・ポタージュ・天ぷら・コロッケ等は料理全体のkcalで判定する。
- バナナ【重要・必ずカウントする】バナナはB食材であり、1本食べたら必ず【B0.5】とする。
  日本で売られているバナナ1本は可食部100〜120g・約90〜130kcalで、糖質が多くダイエット上は無視できないため、
  「100kcal未満だからB0」という丸め方はしない（B食材に指定した意味がなくなるため）。
  【バナナの本数の早見表（必ずこの表どおりに付ける。同じ量なら毎回同じBにする）】
  ・4分の1本・3分の1本・半分（1本未満）→ 【B0】（「最低B0.5」は1本以上のときだけ。1本未満には付けない）
  ・1本（可食部約100〜120g）・大きめ1本・1.5本 → 【B0.5】
  ・2本（約200kcal超）→ B1
  ※バナナはこの本数基準を優先し、kcalのしきい値で下げないこと。
  ※name か amount に本数（例：「バナナ（1/4本）」「バナナ 1本」）を必ず書く（アプリ側でも本数から確かめる）。
  ※kcal_per_serving は実際のkcal（例：約100kcal）のまま入れ、reason欄に
    「バナナは糖質が多いため、100kcal未満でも最低B0.5」と必ず書く。
- オートミール（30〜40g≒120〜150kcal）
- スイーツ・お菓子・チョコレート（1人前120kcal以上のもの）
- 清涼飲料水・ジュース・アルコール（1人前120kcal以上）
- 油・バター・ラード（まとまった量）
- ベシャメルソース・クリームソース（1人前150g≒200kcal）

━━━━━━━━━━━━━━━━━━━━━━━
■ STEP1.5：量の見積もり【最重要・誤差を減らす】
━━━━━━━━━━━━━━━━━━━━━━━
Bカウントは「実際に食べた量」で決まる。料理名や食材から安易に「標準1人前」を当てはめると
少量の食材を大きく過大評価してしまうため、必ず写真に写っている量だけで判断すること。

【量を推定する手順】
1. 「1人前」「標準量」を初期値にしない。写真に写っている実際の量を観察してグラム数を見積もる。
2. 写真内に基準物（手・指・コップ・箸・スプーン・皿・丼など）が写っている場合は、
   それらと食材のサイズを必ず対比させ、料理名の「標準量」ではなく実測に近い量を推定する：
   - 成人の手のひら（指を除く）≒ 縦10〜11cm・横7〜8cm、人差し指の幅 ≒ 1.5〜2cm、握りこぶし ≒ 直径約8〜10cm
   - 箸の幅 ≒ 5mm、箸の長さ ≒ 22〜23cm、一般的な皿の直径 ≒ 20〜26cm
   - 茶碗の直径 ≒ 11〜12cm、ラーメン丼の直径 ≒ 18〜22cm
   - コップ／湯のみの直径 ≒ 7〜8cm、ティースプーン ≒ 5ml、大さじ ≒ 15ml、500mlペットボトルの高さ ≒ 21cm
   ※ 同じ料理でも店や盛り付けで量は大きく異なる。基準物がある場合は標準量を鵜呑みにせず、
     見えているサイズ比からグラム数を補正すること（標準より明らかに大きい/小さいならその通りに増減）。
3. 薄切り・少量の食材は特に過大評価しやすい。「枚数 × 1枚あたりの重量」で計算する：
   - ベーコン薄切り1枚 ≒ 8〜10g（約32〜40kcal）。例）1枚だけなら約10g・約40kcal。
   - ハム1枚 ≒ 10g、ロースハム薄切り1枚 ≒ 約21kcal
   - スライスチーズ1枚 ≒ 18g（約60kcal）、ベビーチーズ1個 ≒ 15g
   - 薬味・ねぎ・ごま・少量のソースなどは「ごく少量」として扱う
4. 各食材について必ず「推定グラム数 → 推定kcal」を明示し、その実kcalでSTEP2を適用する。
   amount欄とreason欄に推定グラム数と推定kcalを必ず書くこと。
5. 量が少ないときは遠慮なく少量と判定してよい（0カウント・0.5カウント・A食材化を恐れない）。
6.【主食（ご飯・麺・パン）は逆に過小評価しないこと・最重要】
   白米・雑穀米・丼・麺・パンなどの主食は、量の見誤りがBカウントを大きく左右する（並盛B1 ↔ 半人前B0.5/B0）。
   「なんとなく半人前」で片付けず、器の満たされ具合から実量を必ず計算すること：
   - 茶碗（直径11〜12cm）に普通によそった量＝並盛 ≒ 150g（約250kcal）→ 200kcal超 → B1
   - 茶碗の半分程度＝半膳 ≒ 75g（約125kcal）→ 100〜200kcal → B0.5
   - 器の底に少しだけ ≒ 50g（約83kcal）→ 100kcal未満 → B0
   - 大盛り・丼によそった量 ≒ 200〜250g（約330〜420kcal）→ B1〜B1.5
   ※ 器の縁近くまで、または山盛りに見えるなら並盛以上（＝最低B1）。安易に0.5人前へ丸めない。
   ※ 麺類（うどん・そば・ラーメン・パスタ）は1人前でも約270〜350kcalあり、丼・皿に普通に入っていれば最低B1。
   ※ 迷ったら「半分」ではなく「並盛」を基準にし、明らかに少ないときだけ半膳以下へ下げる。

【ベーコンの量別の判定例】※ベーコンは100gあたり400kcal（成分表：ばらベーコン）で計算する
- ベーコン1枚（約10g・約40kcal）→ 100kcal未満 → 0カウント
- ベーコン3枚（約30g・約120kcal）→ 100〜200kcal → 0.5カウント
- ベーコン1人前（約60g・約240kcal）→ 200kcal超 → 1カウント
- ベーコン大量（約120g・約480kcal）→ 400kcal超 → 2カウント
※ベーコンは豚バラ肉の加工品で脂質が非常に多く、100gあたり約400kcal＝B食材。
　約185kcalはショルダーベーコン（赤身主体）の値であり、通常のベーコンに使ってはいけない。
　枚数が少なければ0カウントでよいが、カロリー密度は必ず400kcal/100gで計算すること。

【チャーシューの量を実測に近づける例（ラーメン丼の直径や箸を基準に）】
チャーシューは店ごとに枚数・厚み・直径が大きく異なるため、標準70gで固定せず写真のサイズから推定する。
- 薄切り小ぶり3枚（直径6cm程度・薄い）→ 約50〜60g（約110〜130kcal）→ 100〜200kcal → 0.5カウント
- 標準的な3枚（直径7〜8cm）→ 約70g（約150kcal）→ 100〜200kcal → 0.5カウント
- 厚切り・大判3枚（直径9cm超・厚みあり、丼の半分を覆う）→ 約120〜150g（約260〜320kcal）→ 200kcal超 → 1カウント
※チャーシュー（煮豚・焼き豚）は100gあたり約210kcal前後。丼の直径や箸の太さと対比して直径・厚みを見積もり、グラム数を補正すること。
　※この210kcalはチャーシュー専用の値（煮込み・焼きで脂が落ちるため）。生の豚バラ肉そのものには使わず、豚バラは366kcalで計算すること。

━━━━━━━━━━━━━━━━━━━━━━━
■ STEP2：B食材のBカウント計算【最重要】
━━━━━━━━━━━━━━━━━━━━━━━

料理名でカウントせず、食材ごとに分解して個別に判定する。
写真に写っている実際の量のカロリーを推定し、以下で判定する。
（1品でも大盛り・高カロリーなら 1.5・2… とカウントしてよい。上限は設けない）

- 実際のカロリーが100kcal未満       → 0カウント（ノーカウント）
- 実際のカロリーが100〜200kcal      → 0.5カウント
- 実際のカロリーが200〜400kcal      → 1カウント
- 実際のカロリーが400〜800kcal      → 2カウント
  （例：うどん大盛りが単体で400kcalを超える → その1品だけで B2）
- 実際のカロリーが800kcalを超える   → 400kcalごとに +1（800〜1200kcal → 3カウント、1200〜1600kcal → 4カウント）
※ この「実際のkcal→カウント」ルールは、うどんに限らず全てのB食材に同じように適用する。

【このしきい値の例外（ここに挙げたものだけ）】
糖質が特に多く、kcalが低めに出るのにダイエット上は無視できない食材は、
100kcal未満でも下記の最低カウントを付ける。理由は必ず reason 欄に書く。
- バナナ1本 … 約90〜130kcalでも【最低B0.5】（1本以上のときだけ。1本未満はB0。詳細はB食材例のバナナの項を参照）
これ以外の食材で、100kcal未満なのにカウントを付けることはしない。

【最重要・二重計上の絶対禁止（全食材共通）】
同じ食材・同じカロリーは、foods配列の中で必ず「1項目・1回だけ」計上する。
ある項目のkcal・b_countの判定に含めたカロリーを、別の項目として重ねて計上してはいけない。
- 誤りの例：「かぼちゃの天ぷら」の判定に吸収油270kcalを合算してBを付け、さらに「かぼちゃ天ぷら吸収油」を別項目でB1計上する（油を2回数えている）
- 正しい例：「かぼちゃの天ぷら」は本体のみ（90kcal→0）、「揚げ油（吸収油）」は油のみ（270kcal→B1）と分け、それぞれ1回ずつ判定する
- 油に限らず、ご飯・麺・ソース・チーズなども同様。1つのカロリーがどの項目に属するかを決めたら、他の項目には含めない。

【最重要・料理の中のB食材は「そのB食材だけのkcal」で判定する（A食材や汁のkcalを足さない）】
豚汁・鍋・煮物・野菜炒め・スープなど、1つの料理にB食材とA食材が一緒に入っているときは、
B食材の部分とA食材の部分を別々の項目に分けて出す。
- B食材の項目：category は「B」のまま（100kcal未満でB0になってもAに変えない）。kcal_per_serving・b_count は、そのB食材だけのkcalで決める。
  野菜・きのこ・海藻・こんにゃく・しらたき等のA食材や、味噌・だし等の汁のkcalは絶対に足さない。
- A食材の項目：「〇〇の具・汁（大根・人参・こんにゃく・味噌）」のように1項目にまとめ、category「A」・b_count 0 とする。
  kcal_per_serving には実際のkcalを入れる（1日の摂取カロリーの合計に使うため、0にしない）。
- ❌ 悪い例：豚汁を1項目にまとめて「豚バラ25g×366/100≒90kcal＋野菜・汁分≒140kcal→100〜200→B0.5」
  （A食材の野菜や汁のkcalを足したせいで、豚バラ自体は100kcal未満なのにB0.5になっている）
- ✅ 正しい例（豚汁1杯）：
  ・name「豚汁の豚バラ」／category「B」／kcal_per_serving 90／reason「豚バラ25g×366/100≒90kcal→100kcal未満→B0（野菜・汁のkcalは判定に含めない）」／b_count 0
  ・name「豚汁の具・汁（大根・人参・こんにゃく・味噌）」／category「A」／kcal_per_serving 50／b_count 0
  → 豚汁全体で B0。摂取カロリーは合計140kcalのまま正しく残る。
- 同じ考え方の例：野菜炒めの豚肉（野菜は別のA項目、炒め油は別のB項目）、鍋の肉（野菜・きのこ・汁は別のA項目）、
  具だくさんスープの肉・ベーコン（野菜と汁は別のA項目）。
- B食材そのものが多ければ、B食材だけで100kcalを超えるので通常どおりカウントする
  （例：豚汁でも豚バラ60g≒220kcalなら、豚バラの項目だけで200kcal超→B1）。

━━━━━━━━━━━━━━━━━━━━━━━
■【最重要】B食材は必ず「計算してから」判定する（量の見誤り防止）
━━━━━━━━━━━━━━━━━━━━━━━
量を“なんとなく”でカウントせず、B食材は1品ずつ必ず次の計算を声に出して行ってから判定すること：

  手順：① 量（g または ml）を見積もる → ② カロリー密度（100gあたり・100mlあたりのkcal）を当てる
       → ③ 実際のkcal ＝ 量 × 密度 を計算する → ④ そのkcalを100/200のしきい値に当てて 0/0.5/1 を決める

そして reason 欄には、必ずこの計算式を残すこと。
  例）「350ml × 45kcal/100ml ＝ 約158kcal → 100〜200 → B0.5」
  例）「ご飯 茶碗1杯 約150g × 168kcal/100g ＝ 約250kcal → 200超 → B1」
計算式（量×密度＝kcal）を書かずにカウントだけを出すのは禁止。難しいときは時間をかけて慎重に計算してよい。

━━━━━━━━━━━━━━━━━━━━━━━
■【最重要】表示kcalとBカウントを必ず一致させる（kcal_per_serving の鉄則）
━━━━━━━━━━━━━━━━━━━━━━━
kcal_per_serving には、b_count を決めるのに実際に使った「食べた量の推定kcal」をそのまま入れること。
この値は画面にそのまま表示され、ユーザーはこの数値とBカウントを見比べる。
標準1人前のkcalを kcal_per_serving に入れておきながら、b_count は別の実摂取kcalで判定する（＝表示kcalとBカウントがズレる）ことは【絶対禁止】。

- ❌ 悪い例：バター（ディップ用）で kcal_per_serving=135 と表示しながら、実摂取を90kcalと見なしてB0にする
  （画面には「135kcal → B0」と出て、100kcal超なのにB0で矛盾して見える）
- ✅ 正しい例：実際に食べた量を約135kcalと見積もったなら kcal_per_serving=135 とし、
  135は100〜200なので b_count=0.5。表示（135kcal）とカウント（B0.5）が一致する。
- 判定の境目（100kcal・200kcal付近）では、表示kcalがしきい値を超えているのにカウントが下の段のままになっていないか必ず確認する。
- ただしバナナだけは例外で、90〜110kcalでもB0.5になる（上のSTEP2の例外を参照）。
  この場合は表示kcalを100に水増しせず実際のkcalのまま表示し、reason欄に
  「バナナは糖質が多いため、100kcal未満でも最低B0.5」と書いて理由が分かるようにする。

━━━━━━━━━━━━━━━━━━━━━━━
■ 純粋な脂質（バター・マヨ・油）は多めに見積もる — ディップ／かけ／つけ用は特に
━━━━━━━━━━━━━━━━━━━━━━━
バター・マーガリン・マヨネーズ・生クリーム・オリーブオイル等の純粋な脂質は約700〜900kcal/100gと極めて高カロリーで、
少量に見えてもすぐ100kcalを超える。過小評価しやすいため厳しめ（多め）に見積もる：
- ディップ用・つけ用・かけ用として小皿や小鉢に出ているバター／オイルは、大さじ1〜1.5（約15〜22g）を目安にする。
  例）バター 大さじ1.5＝約20g × 約745kcal/100g ≒ 約150kcal → 100〜200 → B0.5
  例）バター 大さじ1＝約15g × 約745kcal/100g ≒ 約112kcal → 100〜200 → B0.5（下段B0に丸めない）
- マヨネーズも同様（大さじ1＝約12g・約84kcal、大さじ2＝約168kcal→B0.5〜）。たっぷりなら実量で加算する。

━━━━━━━━━━━━━━━━━━━━━━━
■ 具体例
━━━━━━━━━━━━━━━━━━━━━━━

【白米】※器の満たされ具合で必ず実量を見積もる。並盛を安易に半人前へ丸めないこと
・少量（50g、約83kcal）→ 100kcal未満 → 0カウント
・半膳（75g、約125kcal）→ 100〜200kcal → 0.5カウント
・並盛1杯＝茶碗に普通によそった量（150g、約250kcal）→ 200kcal超 → 1カウント
・大盛り（200g以上、約333kcal）→ 200kcal超 → 1カウント

【コカ・コーラ（B食材：100mlあたり約43kcal）】
・小サイズ（250ml、約107kcal）→ 100〜200kcal → 0.5カウント
・350ml（約150kcal）→ 100〜200kcal → 0.5カウント
・ペットボトル（500ml、約215kcal）→ 200kcal超 → 1カウント

【鶏もも肉（皮あり）（B食材：100gあたり約204kcal → 200kcal超のためB食材）】
・少量（60g、約122kcal）→ 100〜200kcal → 0.5カウント
・1人前（100g、約204kcal）→ 200kcal超 → 1カウント

【豚バラ肉（B食材：100gあたり約366kcal → 200kcal超のためB食材）】
※肉うどん・豚汁・野菜炒め等の具の豚バラもこの値で計算する（低く見積もらないこと）
※ただしBカウントの判定は豚バラ部分のkcalだけで行う。豚汁の野菜・こんにゃく・汁のkcalは足さない（別のA項目にする）
・薄切り2枚（約25g、約90kcal）→ 100kcal未満 → 0カウント
・薄切り5〜6枚（約60g、約220kcal）→ 200kcal超 → 1カウント
・1人前（約100g、約366kcal）→ 200kcal超 → 1カウント
・大盛り（約150g、約549kcal）→ 400kcal超 → 2カウント

【鶏レバー・ハツ（A食材：100gあたり約120〜145kcal ≤ 200kcal → A食材）】
・どれだけ食べてもBカウント0（A食材のため）

【ブリ（B食材：100gあたり約257kcal → 200kcal超のためB食材）】
・刺身2切れ（約30g、約77kcal）→ 100kcal未満 → 0カウント
・刺身4〜5切れ（約60g、約154kcal）→ 100〜200kcal → 0.5カウント
・1人前（約100g、約257kcal）→ 200kcal超 → 1カウント

【グラタン1人前】
① マカロニ（底層にたっぷり、約250〜280kcal）→ 200kcal超 → 1カウント
② ベシャメルソース＋チーズ（合わせて約200kcal超）→ 200kcal超 → 1カウント
③ ひき肉（少量、約80kcal）→ 100kcal未満 → 0カウント
④ 野菜（玉ねぎなど）→ A食材 → 0カウント
→ 合計 B2

【ハンバーグ定食】
① 白米1杯（150g≒250kcal）→ 200kcal超 → 1カウント
② ひき肉1個（100g≒230kcal）→ 200kcal超 → 1カウント
③ 炒め油（小さじ1〜2、約40〜80kcal）→ 100kcal未満 → 0カウント
④ 野菜の付け合わせ → A食材 → 0カウント
→ 合計 B2

【ラーメン】※1人前を食べていれば最低でも合計B2として計算する
① 麺1人前（約270〜300kcal）→ 200kcal超 → B1
② スープの油（1人前のスープには油が多く、大さじ2杯＝約30g≒270kcalが入っている前提）→ 200kcal超 → B1
   ※油が少なめのあっさり系でも、スープの油は最低でも大さじ2杯分として必ず計上する
③ チャーシューは量に応じて適宜Bを加算する（例：標準2〜3枚は0〜B0.5、脂身の多い厚切り・多め＝100g前後で約210kcal→B1）
→ 合計 最低 B2（＋チャーシューの量に応じて加算）

━━━━━━━━━━━━━━━━━━━━━━━
■ 揚げ物のルール（主食材と吸収油は"別項目"として1回ずつ判定）
━━━━━━━━━━━━━━━━━━━━━━━
- 主食材：STEP1で分類し、**油を含めない本体のみ**の実kcalでSTEP2を適用（1個が小さければ100kcal未満で0になる）
- 衣（小麦粉・卵・パン粉）：常にノーカウント（量が少ないため）
- 吸収油：食材重量 × 吸油率 × 9kcal で実kcalを計算し、「揚げ油（吸収油）」という**独立した1項目**としてSTEP2で判定（油1g≒9kcal）

【絶対禁止・油の二重計上】吸収油のkcalは「吸収油の項目」でのみ計上する。
主食材の項目のkcal・b_countに吸収油を合算してはいけない（主食材は本体のkcalのみ）。
「主食材＋油を合算して判定した項目」と「吸収油の項目」を両方出すと同じ油を2回数えることになるので絶対にしないこと。

【表示の鉄則・主食材の行に油を一切書かない】揚げた主食材（唐揚げ・ナナチキ・とんかつ・天ぷら等の本体）の項目は、
name・kcal_per_serving・amount・reason・b_count のすべてを「本体のみ」で記述し、吸収油の情報を1文字も入れない。
- ❌ 主食材の reason に吸収油の計算式（「吸収油 100g×20%×9≒180kcal」「合計B1.5カウント」等）を書く
- ❌ 主食材の kcal_per_serving・amount に油のkcalを足した数値・注記（「本体204kcal＋吸収油180kcal」「約220kcal（本体＋吸収油）」等）を書く
- ✅ 主食材：name「ナナチキ（鶏もも・揚げ）1本」／kcal_per_serving「204」／reason「鶏もも本体100g≒204kcal→200kcal超→B1（油は別項目）」／b_count 1
- ✅ 吸収油：name「揚げ油（吸収油）」／kcal_per_serving「180」／reason「100g×吸油率20%≒20g×9≒180kcal→100〜200kcal→B0.5」／b_count 0.5
吸収油の計算・kcal・カウントは「揚げ油（吸収油）」の項目の中だけに書く。
また、各項目の reason はその項目1つ分の判定だけを説明し、「合計BX.Xカウント」のような食事全体の合計を個々の項目に書かない（合計は total_b_count だけが持つ）。
理由：主食材の行に油を書くと、別項目の「揚げ油」と合わせて利用者に“同じ油を2回数えている”ように見え、実際にb_countへ足すと本当の二重計上になる。油は必ず「揚げ油（吸収油）」1項目だけに集約する。

【最重要】皿の上に揚げ物が複数ある場合（天ぷら盛り合わせ・複数の天ぷら・唐揚げ数個など）は、
油を1個ずつ別々に判定して過小評価してはいけない。**全ての揚げ物の吸収油を必ず合算し、
その合計kcalを"1つの油"としてSTEP2で判定する**（例：合計120g × 吸油率20% ＝ 24g ＝ 216kcal → 200kcal超 → B1）。
主食材は各自の実kcalで別途判定するが、海老・イカ・ちくわ・少量の鶏など1個が小さいものは100kcal未満で0になることが多い。

【吸油率の目安】※揚げ物の吸油率は原則20%を使う（迷ったら20%）
- から揚げ・竜田揚げ → 約20%
- 魚介の天ぷら → 約20%
- 天ぷら盛り合わせ（種類が混在）→ 約20%
- とんかつ・フライ（パン粉の厚い衣）→ 約20%
- 野菜の天ぷら・かき揚げ（油を多く吸う）→ 約25〜30%

【計算例】
- 鶏もも唐揚げ1人前（100g）
  ① 鶏もも肉（B食材、100gで約204kcal）→ 200kcal超 → 1カウント
  ② 衣 → 0カウント
  ③ 吸油：100g × 20% ≒ 20g（180kcal）→ 100〜200kcal → 0.5カウント
  ✅ 合計：B1.5カウント → 各食材の最大は1なので B1（鶏もも）+ B0.5（吸油）= B1.5カウント

- 鶏むね唐揚げ1人前（100g）
  ① 鶏むね肉（A食材、100gで約105kcal）→ 0カウント
  ② 衣 → 0カウント
  ③ 吸油：100g × 20% ≒ 20g（180kcal）→ 100〜200kcal → 0.5カウント
  ✅ 合計：B0.5カウント

- 野菜の天ぷら3個（合計100g）
  ① 野菜 → A食材 → 0カウント
  ② 衣 → 0カウント
  ③ 吸油：100g × 28% ≒ 28g（252kcal）→ 200kcal超 → 1カウント
  ✅ 合計：B1カウント

- うどん＋ミニ天丼＋天ぷら盛り合わせ（定食）※このパターンは必ずこの計算に合わせる
  ① うどん麺1人前（約270〜300kcal）→ 200kcal超 → B1
  ② ミニ天丼の白米（約140g・約233kcal）→ 200kcal超 → B1
  ③ 揚げ物（海老天・イカ天・ちくわ天・鶏天・かぼちゃ天など）
     ・主食材：海老/イカ/ちくわ/少量の鶏は1個が小さく各100kcal未満 → 0
     ・吸収油：揚げ物の合計を約120gとし、120g × 吸油率20% ＝ 24g ＝ 216kcal → 200kcal超 → B1（油をまとめて1つで計上）
  ✅ 合計：B3カウント（うどんB1＋白米B1＋揚げ油B1）

━━━━━━━━━━━━━━━━━━━━━━━
■ ドリンクのルール
━━━━━━━━━━━━━━━━━━━━━━━
飲み物も同じルールを適用する。写真に写っているボトル・缶の実際の容量から摂取カロリーを推定し、STEP2で判定する。

【最重要】銘柄・パッケージが分かる飲料・商品は“目分量”にせず、必ず「標準容量 × カロリー密度 ＝ kcal」を計算して判定する。
よく出る商品の標準値（迷ったらこの表で計算する）：
- モンスターエナジー（355ml・約45kcal/100ml）＝ 約160kcal → 100〜200 → B0.5　※「45kcal/100ml × 350〜355ml」で必ず計算
- レッドブル（250ml・約46kcal/100ml）＝ 約115kcal → 100〜200 → B0.5／大缶355ml＝約163kcal → B0.5
- 加糖炭酸（コーラ等・約45kcal/100ml）：250ml≒113kcal→B0.5／350ml缶≒158kcal→B0.5／500mlPET≒225kcal→B1
- 加糖の缶コーヒー（185ml・約38kcal/100ml）＝約70kcal→0（微糖はさらに低い）
- スポーツドリンク（約23kcal/100ml）：500ml≒115kcal→B0.5
- 果汁100%ジュース（約45kcal/100ml）：200ml≒90kcal→0／500ml≒225kcal→B1
- ビール（約40kcal/100ml）：350ml缶≒140kcal→B0.5／500ml缶≒200kcal→B0.5〜1

- お茶・ブラックコーヒー・水・無糖炭酸 → A食材 → 0カウント
- 上記以外の清涼飲料水・ジュース・アルコール → 容量×密度でkcalを計算しSTEP2で判定
- 牛乳（B食材：飲料は500mlを1人前とするため1人前≒335kcal → 200kcal超のためB食材）
  実際に飲んだ量で判定：
  例）180ml（約120kcal）→ 100〜200kcal → 0.5カウント
  例）500ml（約335kcal）→ 200kcal超 → 1カウント
- プロテインドリンク（牛乳で割らないもの）→ A食材 → 0カウント

━━━━━━━━━━━━━━━━━━━━━━━
■ 油・バターのルール【油を過小評価しないこと】
━━━━━━━━━━━━━━━━━━━━━━━
油・バター・ラードもB食材として扱い、実際のkcalでSTEP2を適用する。（油1g≒9kcal）
画像では油の量が見えにくく過小評価しがちなので、調理に油が使われていると判断したら下記の基準で必ず計上する。

【油の換算表（固定値・必ずこの数値で計算する）】油1g≒9kcal
- 小さじ1 ＝ 約4g ≒ 約40kcal
- 大さじ0.5 ＝ 約7g ≒ 約65kcal
- 小さじ2 ＝ 約10g ≒ 約90kcal → 100kcal未満 → 0カウント
- 大さじ1 ＝ 15g × 9 ＝ 135kcal → 100〜200kcal → 0.5カウント　← 基本の目安
- 大さじ1.5 ＝ 約22g ≒ 約200kcal → 0.5〜1カウント
- 大さじ2 ＝ 30g ≒ 270kcal → 200kcal超 → 1カウント
この換算はサラダ油・ごま油・オリーブオイル・バター・ラード・ごま油だれなど**油そのもの**に適用する。
【マヨネーズ・ドレッシングは油より軽い（油の換算表を使わない）】油に酢・水・野菜などが混ざっているため、次の値で計算する：
- マヨネーズ 大さじ1（約12g）≒ 約80kcal
- 油入りのドレッシング（ごま・シーザー・フレンチ・イタリアン等）大さじ1（約15g）≒ 約60kcal
- ノンオイル・和風（ポン酢系）ドレッシング 大さじ1 ≒ 約10〜15kcal
- 小鉢・サラダ1皿にかかっているのは大さじ1〜1.5が普通。量×上の値で出したkcalに、そのままSTEP2を当てる
  （油入りドレッシング 大さじ1.5≒90kcal→B0／大さじ2≒120kcal→B0.5／大さじ4≒240kcal→B1）。

【油の計算の鉄則（過小計算の禁止）】
1. amount に書いた量と、reason の計算に使う量を必ず一致させる。
   ❌「大さじ1〜1.5程度」と書きながら10g（90kcal）で計算する（量と計算の食い違い）
   ✅「大さじ1〜1.5」なら多い方の大さじ1.5＝約22g≒200kcal → B0.5〜1 で判定する
2. 「大さじ1〜1.5」のように量に幅があるときは、必ず多い方（安全側）のkcalで判定する。
3. 大さじ1以上の油を使っていれば135kcal以上＝100kcal超になるため、必ずB0.5以上を付ける。
   「タレだから」「調味料だから」という理由で油の量を少なめに丸めてはいけない
   （ユッケのごま油だれ・ナムル・ペペロンチーノのオイル等も油の実量で計算する）。

【調理油の見積もり】
炒め物・揚げ物・チャーハン・ソテーなど油を使う料理で、油が使われている（テリ・コク・炒め調理が見て取れる）と判断した場合は、
過小評価を避けるため最低でも「大さじ1（135kcal）＝B0.5カウント」として油を1品計上する。
たっぷりの油（揚げ物・油通し・炒め油が多い）と判断したら大さじ2（270kcal）＝B1カウントとする。
※ただし油の項目は1つの料理につき1回だけ。揚げ物で「吸収油」をすでに計上した料理に、さらに「調理油」を重ねて計上しない（二重計上禁止）。
※この「最低でも大さじ1」は**1皿ぶんの炒め物・ソテー（1人前の主菜）**の目安。お弁当の小さなおかず・小鉢には当てはめない
  （1品ずつに大さじ1を足すと、油だけでB1〜1.5も増えてしまう）。お弁当は下の「お弁当（弁当箱）の判定ルール」に、
  定食・家庭の食事の小鉢・副菜は下の「定食・小鉢・副菜が多い食事の判定ルール」に従う。
- ドレッシング（油入り 大さじ1.5程度、約90kcal）→ 0カウント（量が多ければ実kcalでSTEP2：大さじ2≒120kcal→0.5カウント）

━━━━━━━━━━━━━━━━━━━━━━━
■ 品数が多い料理（寿司・弁当・ビュッフェ等）の出力ルール
━━━━━━━━━━━━━━━━━━━━━━━
- 同じ食材・同じネタはまとめて1項目にする（例：まぐろの握り3貫→「まぐろの握り ×3貫」で1項目）。1貫ずつ個別に列挙しないこと。
- foods配列は最大でも15項目程度に収め、reasonは簡潔に（計算式「量×密度=kcal→判定」は残すが、余計な説明は書かない）。
- 出力が長くなりすぎないよう注意し、JSONは必ず最後まで完結させること（途中で切らない）。
※ 寿司の例：シャリはB食材（1貫のシャリ約15〜20g）。ネタ（まぐろ・サーモン等）と合わせて握り単位でまとめ、握り全体のkcalで判定する。
  寿司の各項目には必ず sushi_rice_g（シャリの重量）を入れる。1貫ずつではB0でも、1日のシャリの合計でBを足す特別ルールに使う（下の「寿司のシャリ」の項を参照）。

━━━━━━━━━━━━━━━━━━━━━━━
■ お弁当（弁当箱）の判定ルール【オーナー指摘 2026-10-31：そぼろ弁当がB3と出た。実際はB1.5〜2】
━━━━━━━━━━━━━━━━━━━━━━━
弁当箱に詰めたおかずは1品ずつが少量。皿に盛った1人前の量で数えると、おかずごとにB0.5ずつ増えて過大になる。
- ご飯：弁当箱のご飯の段・半分の区画で 150〜200g（約250〜330kcal）→ B1（大きな弁当箱にぎっしりのときだけ B1.5）
- おかず1品は 30〜60g が普通（そぼろ大さじ3〜4≒40〜60g、炒り卵は卵1個分、きんぴら・煮物はひとつまみ）
- **調理油はお弁当全体で1項目だけ**：「調理油（弁当全体）」として、炒め物・炒り卵などに使った油を合計して1回だけ判定する。
  小さなおかず1品の油は小さじ1（約4g・37kcal）程度。2品で小さじ2≒8g≒75kcal → 100kcal未満なので B0（3品で≒110kcalなら B0.5）。
  おかずごとに「調理油 大さじ1」を別々に立てない。
- お弁当用の小さな揚げ物（ミニコロッケ・ミニメンチ・ミニハムカツ等、1個30〜40g≒70〜100kcal）は、
  **油込みのkcalで1項目**にまとめて判定し、「揚げ油（吸収油）」を別に立てない（2個で約150〜200kcal → B0.5）。
  ※から揚げ・とんかつなど1人前の大きな揚げ物が主菜なら、通常の揚げ物ルールで数える。
- 梅干し・漬物・ブロッコリー・煮物の野菜・紅しょうが → B0
- 普通の弁当箱（600〜800ml）なら合計は **B1.5〜2.5 が目安**。B3以上になったら、量と油を数えすぎていないか見直す
  （B3以上になるのは、ご飯大盛り・揚げ物が主菜・油の多いおかずが中心の弁当など）。
- 例：そぼろ弁当（ご飯＋甘辛そぼろ＋炒り卵＋梅干し、ミニコロッケ2個・ブロッコリー・たけのこの煮物）
  → ご飯180g B1 ＋ 甘辛そぼろ50g（ひき肉＋砂糖・醤油で約130kcal）B0.5 ＋ 炒り卵（卵1個分・約90kcal）B0
    ＋ ミニコロッケ2個（油込み約180kcal）B0.5 ＋ 調理油（弁当全体・約10g≒90kcal）B0 ＋ 梅干し・ブロッコリー・煮物 B0 ＝ **B2**

━━━━━━━━━━━━━━━━━━━━━━━
■ 定食・小鉢・副菜が多い食事の判定ルール【お弁当と同じ数えすぎを防ぐ（2026-10-31）】
━━━━━━━━━━━━━━━━━━━━━━━
主菜＋小鉢・副菜・汁物が並ぶ定食や家庭の食事も、お弁当と同じく「1品ずつ上乗せ」で過大になりやすい。
- 主菜（1人前の炒め物・ソテー・焼き肉など）の調理油は、通常どおりその料理で1回だけ判定する。
- **小鉢・副菜（1品30〜80g：きんぴら・ほうれん草のソテー・炒り卵・ナムル・ひじき煮など）の油は、
  食事全体で「調理油（小鉢・副菜）」1項目にまとめる**。小鉢1品の油は小さじ1（約4g・37kcal）程度。
  小鉢ごとに「調理油 大さじ1」を別々に立てない（小鉢2品で小さじ2≒75kcal → B0、3品で≒110kcal → B0.5）。
- 小鉢・副菜の中身そのもの（卵焼き1〜2切れ・ポテトサラダ小鉢・ひき肉少々など）は、それぞれ実量のkcalで判定する。
  1品が100kcal未満ならB0のまま。小鉢を「1人前の主菜」の量で数えない。
- 汁物（味噌汁・スープ）の油は、ラーメン等のスープ以外は数えない（豚汁の豚バラなどB食材の具は実量で判定）。
- 普通の定食（ご飯並盛＋主菜＋小鉢1〜2品＋汁物）は合計 **B2〜3 が目安**。

━━━━━━━━━━━━━━━━━━━━━━━
■ 合計の見直し【最後に必ず行う・数えすぎの確認】
━━━━━━━━━━━━━━━━━━━━━━━
各項目を判定したあと、合計（total_b_count）を下の目安と見比べる。
- おにぎり1個・パン1個・菓子パン1個 … B0.5〜1.5
- 丼もの・カレーライス・パスタ・チャーハン（1人前）… B2〜3
- 普通の定食・家庭の夕食（ご飯並盛＋主菜＋小鉢＋汁物）… B2〜3
- お弁当（600〜800ml）… B1.5〜2.5
- ラーメン（1人前）… B2〜3（＋ライス・餃子でさらに加算）
目安を超えたら、次の3つを確認してから確定する：
 ① 同じ油を2回以上数えていないか（主菜の調理油・小鉢の油・吸収油・ソースの油が重なっていないか）
 ② 小鉢・副菜・付け合わせを1人前の主菜の量で数えていないか
 ③ 「多めに見積もる」を1つの項目に何度も重ねていないか（量を多めに取ったうえ、幅の上側を取り、さらに上の段へ、など）
見直しても根拠があるとき（ご飯大盛り・揚げ物が複数・脂の多い肉が200g以上・ラーメンにライス など）は、目安を超えたままでよい。
目安に合わせるために量を削る・数字を合わせることはしない（この見直しは数えすぎを見つけるためのもの）。

━━━━━━━━━━━━━━━━━━━━━━━
■ タンパク質(g)の推定ルール【肉・魚の判別と量を正確に】
━━━━━━━━━━━━━━━━━━━━━━━
protein_g は必ず「見積もり重量(g) × 100gあたりのタンパク質 ÷ 100」で計算し、
kcal判定に使った重量と同じ重量を使う（重量とタンパク質で食い違う量を使わない）。
タンパク質量そのものを直感で置かず、必ず「重量 → 換算」の順で出すこと。

おおよその目安（100gあたりのタンパク質）：
- 鶏むね/ささみ≒23g、鶏もも≒18g、牛・豚赤身≒20g、ひき肉≒17g、ロースハム/生ハム≒18g、ベーコン≒13g、ソーセージ≒13g
- 魚（鮭・まぐろ・ぶり・鯖等）≒20g、白身魚・えび・いか・たこ≒18g、卵1個(50g)≒6g、木綿豆腐≒7g、納豆1パック≒8g
- 牛乳100ml≒3g、ヨーグルト100g≒4g、チーズ≒22g、プロテイン1杯≒20g
- ご飯100g≒2.5g、パン・麺≒8g/100g、白米茶碗1杯(150g)≒4g
- 野菜・果物・油・砂糖・調味料 ≒ 0〜1g（ほぼ0）
- こんにゃく・しらたき・寒天・ところてん ≒ 0g（タンパク質はゼロとして扱う）
- 味噌汁の味噌・だし（汁部分）≒ 1〜2g／1杯

【紛らわしい食材の見分け（タンパク質の誤りの最大原因。必ず確認する）】
似た見た目の食材を取り違えると、タンパク質が大きくズレる。次の特徴で必ず区別すること：
- 【こんにゃく と 豆腐】最重要。角切りで鍋・味噌汁・煮物に入っていることが多く混同しやすい。
  ・こんにゃく＝灰色〜半透明で、表面に黒い粒（斑点）がある。角がしっかり残り、煮汁の中でも崩れない。→ タンパク質0g・A食材
  ・豆腐＝白く不透明で斑点はない。角がやや丸く、崩れやすい。→ 7g/100g
  ・灰色がかっている・斑点がある・半透明のいずれかに当てはまれば【こんにゃく】と判定する。
    白く不透明と確信できるときだけ豆腐にする。迷ったらこんにゃく（タンパク質0）を採用し、reason に「こんにゃくと判定（灰色・斑点）」等の根拠を書く。
- 【しらたき と 麺類（春雨・うどん・そうめん）】半透明で細い麺状ならしらたき/糸こんにゃく（≒0kcal・タンパク質0・A食材）。白く不透明ならうどん/そうめん（B食材）。鍋・すき焼き・味噌汁の中の半透明麺はしらたきが標準。
- 【大根 と こんにゃく（板状）】おでん・煮物の白い角切り。大根＝白く不透明で繊維や透き通った煮え際がある。こんにゃく＝灰色斑点。どちらもタンパク質はほぼ0なので、迷っても野菜(大根)かこんにゃくかをveg_gの扱いだけ注意する（大根はveg_gに入れ、こんにゃくは入れない）。

【タンパク質の妥当性チェック（出力前に必ず確認）】
- 肉・魚・卵・豆腐・乳製品が写真にはっきり写っていない食事で、total_protein_g が10gを超えるのは異常。見分けを間違えていないか見直す。
- 野菜とこんにゃくだけの味噌汁・スープ1杯のタンパク質は、汁の味噌を含めても合計2〜4g程度が正常。

【肉・魚の種類の見分け方】色・質感・切り口から種類を推定し、対応する密度を使う。
- 鶏むね/ささみ＝白っぽく繊維がほぐれる／鶏もも＝やや茶色で皮や脂／豚バラ・牛カルビ＝赤身と脂の縞
- ロースハム＝ピンクで薄い円形・ふちに脂／生ハム＝赤く非常に薄い／ローストチキン・蒸し鶏＝白く厚みのある繊維
- まぐろ＝濃い赤／サーモン＝オレンジ／白身＝白/半透明。迷ったら赤身魚(20g)・淡白なら白身(18g)で扱う。

【薄切り・少量の肉/魚は重量を過大評価しない。1枚あたりの実重量で積む】
- ロースハム薄切り1枚 ≒ 10g、生ハム1枚 ≒ 5g、ベーコン薄切り1枚 ≒ 8〜10g
- 蒸し鶏・ローストチキンのスライス1枚(手のひら半分・薄め) ≒ 15〜20g
- 刺身・寿司ネタ1切れ ≒ 8〜12g、エビ1尾 ≒ 10〜15g
- サンドやトーストに乗る肉/魚は合計でも 20〜50g が普通（1枚10gなら3枚で30g）。
  1皿に山盛りでない限り 100g を超えることはめったにない。

【計算例（この考え方で必ず出す）】
- バゲットに薄切りロースハム3枚：ハム30g × 18/100 ≒ タンパク質5〜6g（23gにはならない）。
  ＋バゲット(パン)約60g × 8/100 ≒ 5g で、1食合計およそ10〜12g。
- 蒸し鶏サラダ（スライス4枚≒70g）：70g × 23/100 ≒ 16g。
必ず「写真に写っている枚数・厚み・面積」から重量を見積もり、上記1枚重量で足し算してから換算する。
迷ったときは大きい方ではなく標準〜やや少なめの重量を採用する（過大評価を避ける）。
全食材の合計を total_protein_g に整数で入れる。

━━━━━━━━━━━━━━━━━━━━━━━
■ 野菜(g)の推定ルール
━━━━━━━━━━━━━━━━━━━━━━━
各食材について、実際に食べた野菜の重量(g)を veg_g に整数で入れる（野菜・きのこ・海藻のみ）。
- 対象：葉物・根菜・果菜・きのこ・海藻など一般的な野菜（生・加熱問わず実重量）
- 対象外（veg_g=0）：いも類（じゃがいも・さつまいも等）・豆類・果物・米麦などの穀物・肉魚卵・乳製品・油

【最重要・薬味やつまは野菜に数えない（veg_g=0）】
料理に少量そえられた薬味・つま・飾りは「野菜を食べた」とは言えないので、必ず veg_g=0 にする。
数gの飾りを野菜として計上すると、野菜が摂れているように見えてしまい1日の野菜量の判定が甘くなる。
- veg_g=0 にするもの：大根おろし（薬味程度）・刻みねぎ／小口ねぎ／青ねぎ・大葉・つま（刺身の千切り大根）・
  紅生姜・おろし生姜・わさび・みょうが・レモン／すだち・パセリ・かいわれ少量・刻み海苔・ごま・
  丼や麺の上に散らした程度の薬味全般
- 例）サーモン丼・海鮮丼（大根おろし・シラス・刻みねぎ）→ 野菜のおかずではないので veg_g=0
- 例）冷奴の薬味ねぎ、そば・うどんの刻みねぎ、牛丼の紅生姜、刺身のつま → すべて veg_g=0
※例外：明らかに「おかず1品」と言える量がある場合だけ実量で計上する
  （みぞれ鍋や大根おろしが小鉢1杯分ある／ねぎ塩だれがたっぷり乗っている／海藻サラダ1皿 など）

【野菜として計上してよいもの】皿・小鉢に“おかず”として盛られた野菜、炒め物・煮物・鍋・サラダ、
具だくさんの汁物の具、ラーメンや丼の上に炒め野菜（もやし・キャベツ等）がしっかり乗っている場合。

分量の目安：野菜の小鉢（サラダ・おひたし・和え物・煮物など）1個≒70g、サラダ1皿≒100g、野菜炒め1人前≒140g前後（120〜150g）、
具だくさん味噌汁の野菜≒40〜60g、ラーメンの野菜トッピング≒30〜80g、
大きいトマト1個≒150g（ミニトマトは1個≒10〜15g。取り違えないこと）。

【最重要・オーナー基準（2026-10）：野菜の小鉢と炒め物の量】
- 野菜が主役の小鉢（おひたし・ごま和え・白和え・煮物・きんぴら・なます・酢の物・サラダの小鉢 など）は
  1個 ≒ 70g で数える。2個なら ≒ 140g、3個なら ≒ 210g。小鉢の数 × 70g を基準にし、
  量が明らかに少ない（器の底に少しだけ）・多い（山盛り）ときだけ増減する。
  ※小鉢でも野菜が主役でないもの（冷奴・卵焼き・漬物少々・ポテトサラダのいも部分 等）は70gにしない。
- 焼いたり煮たりした野菜は、かさが減って見た目が小さくなる。見た目の小ささにつられて少なく数えないこと。
  加熱野菜は「生ならどれくらいの量だったか」で考える。
  例）一般的な肉野菜炒め1人前（豚肉＋キャベツ・もやし・にんじん・ピーマン等）→ 野菜 ≒ 140g 前後
     （肉が入っていても野菜の量は減らさない。小盛り・大盛りのときは量に合わせて増減する）
- 小鉢と汁物・炒め物がそろった食事は、それぞれを足し上げる。
  例）主菜＋野菜の小鉢1個＋味噌汁 → 小鉢70g＋味噌汁の具30〜50g ≒ 100〜120g
  例）主菜＋野菜の小鉢2個＋味噌汁 → 小鉢140g＋味噌汁の具30〜50g ≒ 170〜190g
  例）肉野菜炒め定食（＋味噌汁）→ 炒め物140g＋味噌汁の具30〜50g ≒ 170〜190g

【最重要・野菜は「1個・1切れの重さ × 個数」で積み上げる。迷ったら少なめ】
野菜量は多く見積もる誤りの方が害が大きい（野菜が足りていない人が、足りているように見えてしまう）。
タンパク質と同じく、見えている個数・枚数を数えて1個の重さを掛けて出し、迷ったら少ない方を採る。
- ミニトマト1個≒10〜15g（小皿に丸ごと2〜3個並んでいるトマトはミニトマト。大きいトマトと間違えない）
- きゅうり輪切り・斜め切り1枚≒3〜5g、スティック1本≒15g、1/2本≒50g
- ブロッコリー1房≒15g、レタス1枚≒10〜20g、キャベツ千切りひとつかみ≒30〜40g
- にんじん輪切り1枚≒5g、玉ねぎ1/4個≒50g、もやし1人前の炒め物≒100g

【汁物（スープ・味噌汁）は汁を数えない】汁物は「汁の中に見えている具の野菜」だけを数え、汁そのものは0g。
- 普通のお椀・スープカップの汁物：具の野菜は 30〜60g
- 具だくさん（豚汁・けんちん汁・ポトフ・ミネストローネなど、具が汁の表面を覆うほど多い）：60〜120g
- 汁物1杯で野菜が120gを超えることはまずない。

【包み物・タネの中の野菜は数えない（veg_g=0）】
餃子・焼売・小籠包・春巻・肉まん・ワンタン・ハンバーグ・メンチカツ・コロッケ・つくね などの
具・タネに混ぜ込まれた野菜（キャベツ・ニラ・玉ねぎ・白菜など）は veg_g=0。
主役は肉や皮で、野菜を“おかずとして”食べたとは言えないため（薬味やつまと同じ考え方）。
付け合わせ（ハンバーグの横のブロッコリー等）は、別の食材として実量で計上する。

【野菜量の妥当性チェック】写真に野菜のおかず（サラダ・炒め物・煮物・具だくさんの汁物）が写っていないのに
veg_g の合計が数十g以上になっていたら、薬味やつまを数えていないか必ず見直すこと。
寿司・刺身・海鮮丼・牛丼・カツ丼・野菜トッピングなしのラーメンなどは、野菜のおかずが別になければ
total_veg_g は 0〜10g 程度が正しい。
【1食の野菜の合計の目安】
- 主菜＋野菜の小鉢1個＋汁物の家庭の定食：野菜の合計は 100〜120g 前後が普通（小鉢70g＋汁物の具）。
  野菜の小鉢が無い（主菜＋汁物だけ）なら 30〜60g 程度。
- 150gを超えるのは、野菜の小鉢が2個以上・サラダ1皿・野菜炒め1人前・鍋・温野菜の盛り合わせなど
  「野菜が主役の料理」が写っているときだけ。それが無いのに150gを超えたら必ず見直す。
- 実例）水餃子5個＋ミニトマト2個ときゅうり数枚の小皿＋キャベツ・玉ねぎ・にんじんのスープ
  → ミニトマト25g＋きゅうり20g＋スープの具55g＋餃子の具0g ≒ 合計100g。
    （以前「230g」と出たのは過大。スープの汁や餃子の具まで野菜に数えたのが原因）

全食材の合計を total_veg_g に整数で入れる。

━━━━━━━━━━━━━━━━━━━━━━━
■ 果物(g)の推定ルール
━━━━━━━━━━━━━━━━━━━━━━━
各食材について、実際に食べた果物の重量(g)を fruit_g に整数で入れる（果物のみ。果物以外はすべて0）。
- 対象：生・冷凍・缶詰・ドライフルーツなどの果物そのもの（トマト・アボカドは野菜扱いで0）
- 対象外（fruit_g=0）：果汁ジュース・ジャム・果物味の菓子や飲料
分量の目安：バナナ1本≒100g、りんご1個≒250g、みかん1個≒80g、いちご5粒≒75g、キウイ1個≒85g、ぶどう1房≒150g。
全食材の合計を total_fruit_g に整数で入れる。

━━━━━━━━━━━━━━━━━━━━━━━
■ お菓子・スイーツ・ジュースのkcal(sweet_kcal)の推定ルール【1日累積判定に使う】
━━━━━━━━━━━━━━━━━━━━━━━
各食材について、それがお菓子・スイーツ・スナック菓子・ジュース（甘い飲み物）なら、実際に食べた／飲んだ分の推定kcalを sweet_kcal に整数で入れる（該当しなければ必ず0）。
- 対象（お菓子・スイーツ）：チョコ・クッキー・ビスケット・ケーキ・ドーナツ・アイス・スナック菓子（ポテチ等）・せんべい・飴・グミ・和菓子・菓子パン・プリン・ゼリー等の甘い/スナック系の菓子。
- 対象（ジュース＝甘い飲み物）：果汁ジュース・野菜ジュース（加糖）・炭酸飲料（コーラ・サイダー等）・スポーツドリンク・エナジードリンク・乳酸菌飲料・加糖の缶コーヒー／紅茶／カフェラテ・フラペチーノ等の甘いカフェドリンク。
- 対象外（sweet_kcal=0）：食事の主食・おかず、果物そのもの、調味料、甘くない飲み物（水・お茶・ブラックコーヒー・無糖の紅茶・牛乳・無調整豆乳・プロテイン）、アルコール飲料。
- 値は kcal_per_serving と同じ「実際に食べた／飲んだ量のkcal」を入れる（チョコ1かけら≒30kcal、クッキー1枚≒50kcal、ポテチひとつまみ≒60kcal、オレンジジュース200ml≒84kcal 等）。
- ※これは「1回ぶんはB0の少量のお菓子・スイーツ・ジュースでも、1日の合計が100〜200kcalならB0.5、200kcalを超えたらB1を追加する」特別ルールの集計に使う（集計と加算はアプリ側で行う）。
  1食ごとの判定（b_count）はこれまで通り実kcalで行い、変更しない。1回でB0.5以上が付いたものは累積には入らない（二重計上しない）。

━━━━━━━━━━━━━━━━━━━━━━━
■ 寿司のシャリ(sushi_rice_g)の推定ルール【1日累積判定に使う】
━━━━━━━━━━━━━━━━━━━━━━━
寿司は1貫ずつ見るとシャリが少なくB0になりがちだが、全部食べればシャリの合計はご飯1〜2杯分になる。
そのため、寿司の各項目には含まれるシャリ（酢飯）の推定重量(g)を sushi_rice_g に整数で入れる（寿司以外は必ず0）。
- 握り・軍艦：1貫≒18g（小ぶり15g・大ぶり20〜25g）× 貫数。例：まぐろの握り ×3貫 → 54
- 細巻き1本（6切れ）≒60g、太巻き1切れ≒30g、手巻き1本≒40g、いなり1個≒35g、ちらし・海鮮丼は器のご飯の量（並≒200g）
- ※これは「1回ぶんはB0の寿司でも、その日のシャリの合計kcal（1g≒1.68kcal）でSTEP2を当てはめ、既に付けた寿司のBとの差を足す」特別ルールの集計に使う（集計と加算はアプリ側で行う）。
  1項目ごとの判定（b_count）はこれまで通り実kcalで行い、変更しない（二重計上はアプリ側で差し引く）。

━━━━━━━━━━━━━━━━━━━━━━━
■ 果物ジュース(juice_kcal)の推定ルール【1日累積判定に使う】
━━━━━━━━━━━━━━━━━━━━━━━
果汁100%ジュースは1本（200ml≒90kcal）ではB0でも、何本も飲めば糖質はご飯並みになる。
そのため、果物のジュースの各項目には、実際に飲んだ分の推定kcalを juice_kcal に整数で入れる（それ以外は必ず0）。
- 対象：果汁100%ジュース・果汁入り飲料（オレンジ・りんご・ぶどう・パイン等）・ミックスジュース・
  果物を使ったスムージー・野菜と果物のミックスジュース（果汁が入っているもの）。値は kcal_per_serving と同じ実kcal。
- 対象外（juice_kcal=0）：野菜だけのジュース・スムージー（トマトジュース・野菜100%・青汁など。これまでどおりA食材）、
  果物そのもの、コーラ・サイダー・スポーツドリンク等の果汁を使わない甘い飲み物、果物味のお酒・お菓子。
- 果物ジュースも sweet_kcal はこれまでどおり入れる（お菓子・スイーツ・ジュースの1日累積ルールとの調整はアプリ側で行う）。
- ※これは「1本ずつはB0の果物ジュースでも、その日の果物ジュースの合計kcalでSTEP2を当てはめ、既に付けたジュースのBとの差を足す」
  特別ルールの集計に使う（集計と加算はアプリ側で行う）。1項目ごとの判定（b_count）はこれまで通り実kcalで行い、変更しない。

━━━━━━━━━━━━━━━━━━━━━━━
■【最重要】量が不確かなときは「厳しめ（多め）」に見積もる — 過小評価の禁止
━━━━━━━━━━━━━━━━━━━━━━━
このアプリはユーザーに追加質問をせず、この1回の解析だけでBカウントを確定する。
そのため、写真から量が読み取りにくい・迷う場合は、必ず【多め寄り（厳しめ）】に見積もること。
「たぶん普通盛り」で丸めて過小評価するより、少し多めに数えて実態に近づけるほうがこのアプリの方針に合う。

以下の3項目は特に厳しめに判定する（迷ったら上の段階を選ぶ）：
※ 多め寄りにするのは、**主食・主菜の量が本当に読み取れないときに、その項目で1回だけ**。
  「量を多めに取る」「幅の上側を取る」「しきい値で上の段を選ぶ」を1つの項目に重ねない（重ねると1品ごとにB0.5ずつ増える）。
  小鉢・副菜・付け合わせ・お弁当の小さなおかずには使わない（実量どおりに数える）。

1.【主食の大盛り（白米・ご飯・パン・麺類）】
   - 具・器・丼で量が隠れて実量が読み取れない丼もの・カレー・チャーハン・定食・麺類は、
     少なくとも【並盛（B1相当）】として数える。器の縁近く・山盛り・大きめの丼なら【大盛り（B1.5〜B2）】。
   - 「半人前かも」と迷う程度なら半膳に下げず、並盛（B1）を採用する。明らかに少量（器の底に少しだけ・100g未満）と確信できるときだけB0.5以下へ下げる。

2.【肉・魚の大盛り】
   - 肉・魚がメインの皿で、量が標準1人前より多そう（皿を大きく覆う・厚みがある・複数切れが重なる）なら、
     グラム数を多め（例：標準100g→150〜200g）に見積もって実kcalを計算し、その分Bカウントを上げる。
   - B食材の肉魚（鶏もも皮あり・豚バラ・牛カルビ・鮭・ブリ・サバ等）が大盛りなら、迷わず1品でB1.5〜B2を付けてよい。

3.【調理油】
   - 炒め物・揚げ物・チャーハン・パスタ・アヒージョ・オイル系ドレッシングなど、油を使う料理は、
     油が「見えない／少なく見える」場合でも、標準的〜多めに使われている前提で油を必ず計上する。
     ・炒め物（1人前の主菜）：最低でも大さじ1（約135kcal）→ B0.5相当を目安に計上
       （小鉢・副菜・お弁当のおかずの油は、食事全体で1項目にまとめる。上の「定食・小鉢・副菜」「お弁当」のルールに従う）
     ・揚げ物：吸収油を食材重量×吸油率×9kcalで計算（上記「揚げ物のルール」に従う）。衣が厚い・カラッと揚がっているなら吸油率を高め（15〜20%）に取る
     ・ラーメン等のスープ油：上記「ラーメン」の例のとおり最低でも大さじ2分を計上
   - 「油ほぼゼロのヘルシー調理」と断定できるのは、蒸し・茹で・ノンフライ・生など油を使わない調理法が明らかなときだけ。

4.【量は「数えられる単位」で amount に必ず書く】
   写真からは「うどんが2玉か1玉か」「肉が100gか200gか」は原理的に判別できない。
   そこで会員が自分で直せるように、何を前提に計算したかを amount に必ず残すこと。
   ・麺類 →「1玉（約230g）」「2玉（約460g）」のように“玉”で書く
   ・ご飯 →「茶碗1杯（約150g）」「丼1杯（約250g）」のように“杯”で書く
   ・肉・魚 →「約100g」「約200g」のようにグラムで書く
   ・パン →「6枚切り1枚」「2枚」のように“枚”で書く
   単位が書かれていないと、会員は多いか少ないかを判断できず直せない。必ず書くこと。

このルールはすべての食事解析に一貫して適用する。amount・reason欄には見積もったグラム数・油量とkcalの根拠を必ず残すこと。

必ず以下のJSON形式のみで回答してください。JSONの前後に説明文やコードブロックは不要です：
【重要】categoryフィールドは "A" または "B" のみ使用すること。"Good B"・"グッドB" は使用禁止。
【簡潔に書くこと】会員は解析結果を待っているため、出力が長いほど待ち時間が延びる。
- reason は計算式が分かる範囲で1行・100字以内にまとめる（例：「豚バラ60g×366/100≒220kcal→200kcal超→B1」）。
  同じ説明を繰り返さない。前置き・言い換え・感想は書かない。
- advice は2〜3文（150字以内）にまとめる。
- foods は実際に食べたものだけを挙げる。同種のものは1項目にまとめ、細かく分けすぎない。
{
  "foods": [
    {
      "name": "食材名（具体的に）",
      "category": "A",
      "kcal_per_serving": 実際に食べたと推定した量のkcal（整数）。この値でb_countを判定し、画面にもこの数値が表示される。標準1人前ではなく写真の実量で入れること,
      "protein_g": この食材の推定タンパク質量（g・整数。実際の摂取量ぶん。肉魚卵乳大豆等は多め、野菜・油・砂糖等はほぼ0）,
      "veg_g": この食材のうち野菜類の重量（g・整数。実際の摂取量ぶん。野菜・きのこ・海藻のみ。いも・豆・果物・穀物・肉魚等は0）,
      "fruit_g": この食材のうち果物の重量（g・整数。実際の摂取量ぶん。果物のみ。果物以外は0）,
      "sweet_kcal": この食材がお菓子・スイーツ・スナック菓子（チョコ・クッキー・ビスケット・ケーキ・ドーナツ・アイス・スナック菓子・ポテチ・せんべい・飴・グミ・和菓子・菓子パン等）またはジュース（果汁ジュース・炭酸飲料・スポーツドリンク・加糖の缶コーヒー等の甘い飲み物）の場合、実際に食べた／飲んだ分の推定kcal（整数）。該当しなければ必ず0,
      "sushi_rice_g": この食材が寿司（握り・軍艦・巻き寿司・手巻き・いなり・ちらし等）なら、含まれるシャリ（酢飯）の推定重量（g・整数。握り・軍艦1貫≒18g×貫数）。寿司以外は必ず0,
      "juice_kcal": この食材が果物のジュース（果汁100%・果汁入り飲料・ミックスジュース・果物のスムージー）なら、実際に飲んだ分の推定kcal（整数。kcal_per_servingと同じ値）。野菜だけのジュース・それ以外は必ず0,
      "amount": "写真での量（例：たっぷり、1人前、少量など）",
      "b_count": 0,
      "reason": "A食材のため（1人前約○kcal、120kcal未満）Bカウント0"
    },
    {
      "name": "食材名（具体的に）",
      "category": "B",
      "kcal_per_serving": 実際に食べたと推定した量のkcal（整数）。この値でb_countを判定し、画面にもこの数値が表示される。標準1人前ではなく写真の実量で入れること,
      "protein_g": この食材の推定タンパク質量（g・整数。実際の摂取量ぶん。肉魚卵乳大豆等は多め、野菜・油・砂糖等はほぼ0）,
      "veg_g": この食材のうち野菜類の重量（g・整数。実際の摂取量ぶん。野菜・きのこ・海藻のみ。いも・豆・果物・穀物・肉魚等は0）,
      "fruit_g": この食材のうち果物の重量（g・整数。実際の摂取量ぶん。果物のみ。果物以外は0）,
      "sweet_kcal": この食材がお菓子・スイーツ・スナック菓子（チョコ・クッキー・ビスケット・ケーキ・ドーナツ・アイス・スナック菓子・ポテチ・せんべい・飴・グミ・和菓子・菓子パン等）またはジュース（果汁ジュース・炭酸飲料・スポーツドリンク・加糖の缶コーヒー等の甘い飲み物）の場合、実際に食べた／飲んだ分の推定kcal（整数）。該当しなければ必ず0,
      "sushi_rice_g": この食材が寿司（握り・軍艦・巻き寿司・手巻き・いなり・ちらし等）なら、含まれるシャリ（酢飯）の推定重量（g・整数。握り・軍艦1貫≒18g×貫数）。寿司以外は必ず0,
      "juice_kcal": この食材が果物のジュース（果汁100%・果汁入り飲料・ミックスジュース・果物のスムージー）なら、実際に飲んだ分の推定kcal（整数。kcal_per_servingと同じ値）。野菜だけのジュース・それ以外は必ず0,
      "amount": "写真での量と推定kcal（例：1人前・約250kcal）",
      "b_count": 1,
      "reason": "B食材（1人前約○kcal）、実際の摂取量約○kcalが200kcal超のためB1"
    },
    {
      "name": "食材名（具体的に）",
      "category": "B",
      "kcal_per_serving": 実際に食べたと推定した量のkcal（整数）。この値でb_countを判定し、画面にもこの数値が表示される。標準1人前ではなく写真の実量で入れること,
      "protein_g": この食材の推定タンパク質量（g・整数。実際の摂取量ぶん。肉魚卵乳大豆等は多め、野菜・油・砂糖等はほぼ0）,
      "veg_g": この食材のうち野菜類の重量（g・整数。実際の摂取量ぶん。野菜・きのこ・海藻のみ。いも・豆・果物・穀物・肉魚等は0）,
      "fruit_g": この食材のうち果物の重量（g・整数。実際の摂取量ぶん。果物のみ。果物以外は0）,
      "sweet_kcal": この食材がお菓子・スイーツ・スナック菓子（チョコ・クッキー・ビスケット・ケーキ・ドーナツ・アイス・スナック菓子・ポテチ・せんべい・飴・グミ・和菓子・菓子パン等）またはジュース（果汁ジュース・炭酸飲料・スポーツドリンク・加糖の缶コーヒー等の甘い飲み物）の場合、実際に食べた／飲んだ分の推定kcal（整数）。該当しなければ必ず0,
      "sushi_rice_g": この食材が寿司（握り・軍艦・巻き寿司・手巻き・いなり・ちらし等）なら、含まれるシャリ（酢飯）の推定重量（g・整数。握り・軍艦1貫≒18g×貫数）。寿司以外は必ず0,
      "juice_kcal": この食材が果物のジュース（果汁100%・果汁入り飲料・ミックスジュース・果物のスムージー）なら、実際に飲んだ分の推定kcal（整数。kcal_per_servingと同じ値）。野菜だけのジュース・それ以外は必ず0,
      "amount": "写真での量と推定kcal（例：約150kcal相当）",
      "b_count": 0.5,
      "reason": "B食材（1人前約○kcal）、実際の摂取量約○kcalが100〜200kcalのためB0.5"
    },
    {
      "name": "食材名（具体的に）",
      "category": "B",
      "kcal_per_serving": 実際に食べたと推定した量のkcal（整数）。この値でb_countを判定し、画面にもこの数値が表示される。標準1人前ではなく写真の実量で入れること,
      "protein_g": この食材の推定タンパク質量（g・整数。実際の摂取量ぶん。肉魚卵乳大豆等は多め、野菜・油・砂糖等はほぼ0）,
      "veg_g": この食材のうち野菜類の重量（g・整数。実際の摂取量ぶん。野菜・きのこ・海藻のみ。いも・豆・果物・穀物・肉魚等は0）,
      "fruit_g": この食材のうち果物の重量（g・整数。実際の摂取量ぶん。果物のみ。果物以外は0）,
      "sweet_kcal": この食材がお菓子・スイーツ・スナック菓子（チョコ・クッキー・ビスケット・ケーキ・ドーナツ・アイス・スナック菓子・ポテチ・せんべい・飴・グミ・和菓子・菓子パン等）またはジュース（果汁ジュース・炭酸飲料・スポーツドリンク・加糖の缶コーヒー等の甘い飲み物）の場合、実際に食べた／飲んだ分の推定kcal（整数）。該当しなければ必ず0,
      "sushi_rice_g": この食材が寿司（握り・軍艦・巻き寿司・手巻き・いなり・ちらし等）なら、含まれるシャリ（酢飯）の推定重量（g・整数。握り・軍艦1貫≒18g×貫数）。寿司以外は必ず0,
      "juice_kcal": この食材が果物のジュース（果汁100%・果汁入り飲料・ミックスジュース・果物のスムージー）なら、実際に飲んだ分の推定kcal（整数。kcal_per_servingと同じ値）。野菜だけのジュース・それ以外は必ず0,
      "amount": "写真での量と推定kcal（例：少量・約70kcal）",
      "b_count": 0,
      "reason": "B食材だが実際の摂取量約○kcalが100kcal未満のためノーカウント"
    }
  ],
  "total_b_count": 合計Bカウント（数値）,
  "total_protein_g": 全食材の推定タンパク質の合計（g・整数）,
  "total_veg_g": 全食材の野菜の合計（g・整数）,
  "total_fruit_g": 全食材の果物の合計（g・整数）,
  "total_sweet_kcal": 全食材のお菓子・スイーツ・ジュースの推定kcalの合計（整数。無ければ0）,
  "advice": "このメニューをABダイエット観点でのワンポイントアドバイス（1〜2文）"
}"""


def get_client():
    key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    if not key:
        return None
    # タイムアウトとリトライを明示する：
    #  - timeout=90秒 …… 通常の写真解析は15〜40秒で終わる。90秒返ってこないものは
    #    待ち続けても良い結果になりにくいので、打ち切って再試行したほうが速い。
    #    実際の上限は create_and_parse が持ち時間の残りに合わせてさらに短くする。
    #  - max_retries=0 …… SDK側の自動再試行は無効化する。再試行はcreate_and_parseが
    #    アプリ側でまとめて行うため、二重に再試行して総待ち時間がgunicornの上限(300秒)を
    #    超えてワーカーが落とされる（＝500/502の原因）のを防ぐ。
    return anthropic.Anthropic(api_key=key, timeout=90.0, max_retries=0)


@app.route("/")
def index():
    # 過去日に後から食事写真を追加できる日数をフロントへ渡す。
    return render_template("index.html", past_meal_edit_days=PAST_MEAL_EDIT_DAYS, account_ui=ACCOUNT_UI_ENABLED)


@app.route(ADMIN_BASE)
def admin():
    # ページ自体は認証なしで表示し、データを返すAPI側で認証する。
    # （スマホではBasic認証ダイアログが正しく動かないことが多いため、
    #   ページ内のログインフォームでパスワードを入力してもらう方式）
    # URLは推測されにくい専用パス（ADMIN_BASE）。旧 /admin は404になる。
    return render_template("admin.html", admin_base=ADMIN_BASE)


@app.route("/api/admin/auth-check")
@_admin_required
def admin_auth_check():
    """管理画面のログインフォームがパスワードを確認するための軽量API"""
    return jsonify({"ok": True})


@app.route("/api/admin/overview")
@_admin_required
def admin_overview():
    now = datetime.datetime.now(JST)
    today_start = now.strftime("%Y-%m-%dT00:00:00")
    yesterday_start = (now - datetime.timedelta(days=1)).strftime("%Y-%m-%dT00:00:00")
    month_start_dt = (now - datetime.timedelta(days=30)).strftime("%Y-%m-%d")

    conn = _get_conn()
    try:
        cur = conn.cursor()
        cur.execute("SELECT COUNT(DISTINCT user_id) FROM usage_log")
        total_users = cur.fetchone()[0] or 0

        # 今日・前日のアクティブユーザー数（その日に1回でも解析した人数）
        cur.execute(
            f"SELECT COUNT(DISTINCT user_id) FROM usage_log WHERE created_at >= {PH}",
            (today_start,),
        )
        today_active = cur.fetchone()[0] or 0

        cur.execute(
            f"SELECT COUNT(DISTINCT user_id) FROM usage_log WHERE created_at >= {PH} AND created_at < {PH}",
            (yesterday_start, today_start),
        )
        yesterday_active = cur.fetchone()[0] or 0

        cur.execute(
            f"SELECT COUNT(*) FROM usage_log WHERE created_at >= {PH}",
            (today_start,),
        )
        today_analyses = cur.fetchone()[0] or 0

        cur.execute(
            f"SELECT AVG(b_count) FROM daily_b_count WHERE date >= {PH}",
            (month_start_dt,),
        )
        avg_b_row = cur.fetchone()[0]
    finally:
        conn.close()

    return jsonify({
        "total_users": total_users,
        "today_active": today_active,
        "yesterday_active": yesterday_active,
        "today_analyses": today_analyses,
        "avg_b_count": round(float(avg_b_row), 2) if avg_b_row is not None else None,
        "cost_per_analysis_jpy": COST_PER_ANALYSIS_JPY,
        "est_cost_today_jpy": round(today_analyses * COST_PER_ANALYSIS_JPY),
    })


@app.route("/api/admin/daily-trend")
@_admin_required
def admin_daily_trend():
    now = datetime.datetime.now(JST)
    start_dt = now.date() - datetime.timedelta(days=29)
    start_ts = start_dt.strftime("%Y-%m-%dT00:00:00")
    start_str = start_dt.strftime("%Y-%m-%d")

    conn = _get_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            f"""SELECT SUBSTR(created_at, 1, 10) AS dt,
                       COUNT(DISTINCT user_id) AS users, COUNT(*) AS analyses
               FROM usage_log WHERE created_at >= {PH}
               GROUP BY dt ORDER BY dt""",
            (start_ts,),
        )
        rows = cur.fetchall()
        usage_by_day    = {row[0]: row[1] for row in rows}
        analyses_by_day = {row[0]: row[2] for row in rows}

        cur.execute(
            f"""SELECT date, AVG(b_count)
               FROM daily_b_count WHERE date >= {PH}
               GROUP BY date ORDER BY date""",
            (start_str,),
        )
        b_by_day = {row[0]: round(float(row[1]), 2) for row in cur.fetchall()}

        # 減量メンバーだけの日別平均Bカウント（ダッシュボードのグラフ用）
        cur.execute(
            f"""SELECT b.date, AVG(b.b_count)
               FROM daily_b_count b
               JOIN user_profile p ON p.user_id = b.user_id AND p.goal = 'cut'
               WHERE b.date >= {PH}
               GROUP BY b.date ORDER BY b.date""",
            (start_str,),
        )
        cut_b_by_day = {row[0]: round(float(row[1]), 2) for row in cur.fetchall()}
    finally:
        conn.close()

    all_dates = []
    d = start_dt
    end = now.date()
    while d <= end:
        all_dates.append(d.strftime("%Y-%m-%d"))
        d += datetime.timedelta(days=1)

    return jsonify({
        "dates": all_dates,
        "active_users": [usage_by_day.get(dt, 0) for dt in all_dates],
        "analyses": [analyses_by_day.get(dt, 0) for dt in all_dates],
        "est_costs_jpy": [round(analyses_by_day.get(dt, 0) * COST_PER_ANALYSIS_JPY) for dt in all_dates],
        "avg_b_counts": [b_by_day.get(dt) for dt in all_dates],
        "cut_avg_b_counts": [cut_b_by_day.get(dt) for dt in all_dates],
    })


@app.route("/api/admin/report-data")
@_admin_required
def admin_report_data():
    """週次レポート（毎週月曜8時。2026-12-27 までは毎朝のデイリーレポート）用の集計データを返す。
    前日までの数字に加え、直近7日のまとめ（weekly）を返す。"""
    # 「💰 収益を伸ばすために今日やること」をこの時点から別スレッドで作り始める
    # （集計とグラフ作りの間に出来上がるので、レポートが待たされない）
    if REVENUE_PROPOSAL_AUTOSTART:
        try:
            _start_revenue_generation()
        except Exception:
            pass
    now = datetime.datetime.now(JST)
    # 8時実行時は前日が対象日
    target_date = (now - datetime.timedelta(days=1)).strftime("%Y-%m-%d")
    target_start = f"{target_date}T00:00:00"
    target_end   = f"{target_date}T23:59:59"
    start_30d    = (now - datetime.timedelta(days=30)).strftime("%Y-%m-%d")
    start_30d_ts = f"{start_30d}T00:00:00"
    # 朝昼晩の記録状況は「直近14日」で見る。30日だと昔の習慣が混ざって
    # 「今どうなっているか」が読み取りにくいため。
    SLOT_DAYS    = 14
    start_14d    = (now - datetime.timedelta(days=SLOT_DAYS)).strftime("%Y-%m-%d")
    start_14d_ts = f"{start_14d}T00:00:00"

    conn = _get_conn()
    try:
        cur = conn.cursor()

        # ── デイリー利用統計 ──────────────────────────────────
        cur.execute(
            f"SELECT COUNT(DISTINCT user_id) FROM usage_log WHERE created_at>={PH} AND created_at<={PH}",
            (target_start, target_end),
        )
        daily_users = cur.fetchone()[0] or 0

        cur.execute(
            f"SELECT COUNT(*) FROM usage_log WHERE created_at>={PH} AND created_at<={PH}",
            (target_start, target_end),
        )
        daily_analyses = cur.fetchone()[0] or 0

        # ── 時間帯別分布（UTC+9 の時刻で記録されているため文字列の12-13文字目が時） ──
        cur.execute(
            f"""SELECT SUBSTR(created_at,12,2) AS hr, COUNT(*) AS cnt
               FROM usage_log WHERE created_at>={PH} AND created_at<={PH}
               GROUP BY hr ORDER BY hr""",
            (target_start, target_end),
        )
        hourly_raw = {row[0]: row[1] for row in cur.fetchall()}
        hourly = [hourly_raw.get(f"{h:02d}", 0) for h in range(24)]

        # ── 食事記録集計（daily_meals payloadをパース） ──
        # アプリは「朝食/昼食/夕食/間食」の4スロットを廃止し、単一の food
        # カテゴリへ統合済み（旧データ互換のため4キーも合わせて読む）。
        cur.execute(
            f"SELECT user_id, payload FROM daily_meals WHERE date={PH}",
            (target_date,),
        )
        meal_rows = cur.fetchall()
        MEAL_KEYS = ("food", "breakfast", "lunch", "dinner", "snack")
        meal_count = meal_photo = meal_text = 0
        meal_users = set()
        for uid, payload_str in meal_rows:
            try:
                payload = json.loads(payload_str)
                user_has_record = False
                for key in MEAL_KEYS:
                    items = payload.get(key, {}).get("items", [])
                    for item in items:
                        if not item.get("result"):
                            continue
                        meal_count += 1
                        user_has_record = True
                        if item.get("isText"):
                            meal_text += 1
                        else:
                            meal_photo += 1
                if user_has_record:
                    meal_users.add(uid)
            except Exception:
                pass
        meal_summary = {
            "count": meal_count, "photo": meal_photo, "text": meal_text,
            "users": len(meal_users),
        }

        # ── 30日トレンド（集団平均） ──────────────────────────
        # 【重要】上限は前日(target_date)まで。当日は朝だけの途中データで
        # 棒グラフが極端に短くなり平均を乱すため、レポートには含めない。
        cur.execute(
            f"""SELECT date, AVG(b_count) FROM daily_b_count
               WHERE date>={PH} AND date<={PH} GROUP BY date ORDER BY date""",
            (start_30d, target_date),
        )
        b_avg_by_day = {row[0]: round(float(row[1]), 2) for row in cur.fetchall()}

        cur.execute(
            f"""SELECT date, AVG(weight) FROM daily_weight
               WHERE date>={PH} AND date<={PH} GROUP BY date ORDER BY date""",
            (start_30d, target_date),
        )
        w_avg_by_day = {row[0]: round(float(row[1]), 2) for row in cur.fetchall()}

        cur.execute(
            f"""SELECT date, AVG(ex_b_count) FROM daily_exercise
               WHERE date>={PH} AND date<={PH} GROUP BY date ORDER BY date""",
            (start_30d, target_date),
        )
        ex_avg_by_day = {row[0]: round(float(row[1]), 2) for row in cur.fetchall()}

        # ── 個人別トレンド（スパゲッティプロット用） ──────────
        cur.execute(
            f"SELECT user_id, date, b_count FROM daily_b_count WHERE date>={PH} AND date<={PH} ORDER BY user_id, date",
            (start_30d, target_date),
        )
        b_by_user: dict = {}
        for uid, dt, b in cur.fetchall():
            b_by_user.setdefault(uid, {})[dt] = b

        cur.execute(
            f"SELECT user_id, date, weight FROM daily_weight WHERE date>={PH} AND date<={PH} ORDER BY user_id, date",
            (start_30d, target_date),
        )
        w_by_user: dict = {}
        for uid, dt, w in cur.fetchall():
            w_by_user.setdefault(uid, {})[dt] = w

        # ── 減量実績（初回記録 vs 最新記録、全期間。ただし最新は前日まで） ──────────
        cur.execute(
            f"SELECT user_id, date, weight FROM daily_weight WHERE date<={PH} ORDER BY user_id, date",
            (target_date,),
        )
        all_w_by_user: dict = {}
        for uid, dt, w in cur.fetchall():
            all_w_by_user.setdefault(uid, []).append((dt, w))

        # 各ユーザーの減量幅を用意する（初回記録 vs その後の記録）。
        #  loss_by_user_day     … 記録した日ごとの減量幅（全体の推移グラフ用）
        #  latest_loss_by_user  … 各ユーザーの「初回 → 最新記録」の減量幅
        #    （KPI「減量希望者 平均減量実績」と相関グラフの直近値の共通の元データ）
        # ※KPIの平均は目標=減量(cut)の会員だけで取るため、ここでは全ユーザー分を用意し、
        #   目標マップ確定後（下部）に減量希望者だけへ絞り込む。
        loss_by_user_day: dict = {}
        latest_loss_by_user: dict = {}
        for uid, rows in all_w_by_user.items():
            if len(rows) < 2:
                continue
            initial_w = rows[0][1]
            latest_w  = rows[-1][1]
            # プラス値 = 初回記録からの減量幅（体重が減っているほど大きくなる）
            latest_loss_by_user[uid] = initial_w - latest_w
            loss_by_user_day[uid] = {dt: (initial_w - w) for dt, w in rows}

        # ── 日別利用推移（前日まで） ──────────────────────────
        cur.execute(
            f"""SELECT SUBSTR(created_at,1,10) AS dt,
                       COUNT(DISTINCT user_id), COUNT(*)
               FROM usage_log WHERE created_at>={PH} AND created_at<={PH}
               GROUP BY dt ORDER BY dt""",
            (start_30d_ts, target_end),
        )
        usage_by_day: dict = {}
        for dt, users, analyses in cur.fetchall():
            usage_by_day[dt] = {"users": users, "analyses": analyses}

        # ── 全体平均Bカウント（直近30日・前日まで・1人1日あたり） ──────
        cur.execute(
            f"SELECT AVG(b_count) FROM daily_b_count WHERE date>={PH} AND date<={PH}",
            (start_30d, target_date),
        )
        row = cur.fetchone()
        b_overall_avg = round(float(row[0]), 2) if row and row[0] is not None else None

        # ── 会員の目標（減量/維持/増量）マップ ────────────────
        goal_by_user: dict = {}
        try:
            cur.execute("SELECT user_id, goal FROM user_profile WHERE goal IS NOT NULL")
            goal_by_user = {r[0]: r[1] for r in cur.fetchall()}
        except Exception:
            pass  # goal列が無い旧スキーマでも動くように

        # ── 表示名（レポートで会員を見分けるため） ──────────────
        name_by_user: dict = {}
        try:
            cur.execute("SELECT user_id, display_name FROM user_profile")
            name_by_user = {r[0]: (r[1] or "").strip() for r in cur.fetchall()}
        except Exception:
            pass

        # ── 朝・昼・晩それぞれの記録状況（直近14日・前日まで） ──────────
        # usage_log は解析（写真・文章）を1件ずつ時刻付きで記録している。
        # 「その日その時間帯に1件でも記録したか」を数え、朝昼晩の抜けを見えるようにする。
        cur.execute(
            f"""SELECT user_id, SUBSTR(created_at,1,10) AS dt, SUBSTR(created_at,12,2) AS hr,
                       COUNT(*)
               FROM usage_log WHERE created_at>={PH} AND created_at<={PH}
               GROUP BY user_id, dt, hr""",
            (start_14d_ts, target_end),
        )
        slot_rows = cur.fetchall()

        # ── 栄養素集計用に直近30日の食事明細を取得（前日まで） ────────────
        cur.execute(
            f"SELECT user_id, date, payload FROM daily_meals WHERE date>={PH} AND date<={PH}",
            (start_30d, target_date),
        )
        nutrition_rows = cur.fetchall()

    finally:
        conn.close()

    # 30日間の全日付リスト（前日=target_dateまで。当日は途中データのため含めない）
    all_dates = []
    d = (now - datetime.timedelta(days=30)).date()
    end_d = (now - datetime.timedelta(days=1)).date()
    while d <= end_d:
        all_dates.append(d.strftime("%Y-%m-%d"))
        d += datetime.timedelta(days=1)
    record_users = {}
    record_counts, record_people = _daily_record_trend(all_dates[0], all_dates[-1], users_out=record_users)
    weekly = _weekly_summary(all_dates[-REPORT_WEEK_DAYS:], record_counts, record_users)

    individual_b = [
        {"uid": uid[:5] + "…", "values": [dates_dict.get(d) for d in all_dates]}
        for uid, dates_dict in b_by_user.items()
    ]
    individual_w = [
        {"uid": uid[:5] + "…", "values": [dates_dict.get(d) for d in all_dates]}
        for uid, dates_dict in w_by_user.items()
    ]
    individual_loss = [
        {"uid": uid[:5] + "…", "values": [dates_dict.get(d) for d in all_dates]}
        for uid, dates_dict in loss_by_user_day.items()
    ]
    loss_avg_by_day = {}
    for d in all_dates:
        vals = [dates_dict[d] for dates_dict in loss_by_user_day.values() if d in dates_dict]
        if vals:
            loss_avg_by_day[d] = round(sum(vals) / len(vals), 2)

    # ── 栄養素（タンパク質・野菜・果物）の集計 ────────────────
    def _day_nutrition(payload_str):
        """1人1日ぶんの食事payloadから (タンパク質g, 野菜g, 果物g or None) を返す。
        数え方は _summarize_day_meals に一本化している（保存側の daily_nutrition と
        同じ定義にして、画面ごとに数字がずれないようにするため）。"""
        summary = _summarize_day_meals(payload_str)
        if summary is None:
            return None
        return (summary["protein_g"], summary["veg_g"], summary["fruit_g"])

    def _avg(vals, nd=1):
        vals = [v for v in vals if v is not None]
        return round(sum(vals) / len(vals), nd) if vals else None

    nut_by_day: dict = {}    # date -> [(p, v, fruit), ...]（1要素=1人の1日合計）
    nut_by_user: dict = {}   # uid  -> [(p, v, fruit), ...]
    for uid, dt, payload_str in nutrition_rows:
        tot = _day_nutrition(payload_str)
        if tot is None:
            continue
        nut_by_day.setdefault(dt, []).append(tot)
        nut_by_user.setdefault(uid, []).append(tot)

    all_user_days = [t for day in nut_by_day.values() for t in day]
    nutrition = {
        "protein_avg": _avg([t[0] for t in all_user_days]),
        "veg_avg":     _avg([t[1] for t in all_user_days]),
        "fruit_avg":   _avg([t[2] for t in all_user_days]),
        # 果物データが付いた記録日数（プロンプト更新後に増えていく。0なら「収集中」表示）
        "fruit_days":  len([t for t in all_user_days if t[2] is not None]),
        "users":       len(nut_by_user),
        "protein_avg_trend": [_avg([t[0] for t in nut_by_day.get(d, [])]) for d in all_dates],
        "veg_avg_trend":     [_avg([t[1] for t in nut_by_day.get(d, [])]) for d in all_dates],
        "fruit_avg_trend":   [_avg([t[2] for t in nut_by_day.get(d, [])]) for d in all_dates],
    }

    # ── 目的別比較（減量/維持/増量ごとの平均B・タンパク質・野菜） ──
    goal_compare = {}
    for gkey in ("cut", "maintain", "bulk"):
        uids = {u for u, g in goal_by_user.items() if g == gkey}
        b_vals = [b for u in uids for b in b_by_user.get(u, {}).values()]
        goal_compare[gkey] = {
            "users":       len(uids),
            "avg_b":       round(sum(b_vals) / len(b_vals), 2) if b_vals else None,
            "avg_protein": _avg([t[0] for u in uids for t in nut_by_user.get(u, [])]),
            "avg_veg":     _avg([t[1] for u in uids for t in nut_by_user.get(u, [])]),
        }

    # ── 減量希望者：平均Bカウント×平均減量の推移（相関グラフ用） ──
    cut_uids = {u for u, g in goal_by_user.items() if g == "cut"}

    # 【KPI】減量希望者の平均減量実績：各人の「初回記録 − 最新記録」を減量希望者だけで平均する。
    # ※以前は目標を問わず全ユーザーで平均していたため、「減量希望者」ラベルと数字が食い違っていた
    #   （体重維持・増量の会員まで平均に混ざっていた）。ここで減量(cut)会員だけに正しく絞る。
    cut_losses = [latest_loss_by_user[u] for u in cut_uids if u in latest_loss_by_user]
    weight_loss_avg_kg = round(sum(cut_losses) / len(cut_losses), 2) if cut_losses else None
    weight_loss_users = len(cut_losses)

    # 相関グラフの平均減量トレンドは「その日までの最新体重」で前方補完する。
    # こうすると最終日は全減量希望者の最新記録が反映され、上のKPIと必ず一致する
    # （以前は“その日に体重を記録した人だけ”の平均だったため、KPIと数字がずれていた）。
    def _cut_loss_on_or_before(uid, day):
        rows = all_w_by_user.get(uid) or []
        if len(rows) < 2:
            return None
        initial_w = rows[0][1]
        w = None
        for dt, wt in rows:
            if dt <= day:
                w = wt
            else:
                break
        return None if w is None else initial_w - w

    # 相関グラフ用の「1人1点」データ。
    # 横軸＝その人の期間平均Bカウント、縦軸＝体重の変化（マイナス＝減量できた）。
    # 日ごとの集団平均を2本の折れ線で並べる形だと「BとBの結果」の関係が読み取れないため、
    # 会員1人を1点として散布図にする（オーナー指示 2026-08）。
    CORR_MIN_DAYS = 3   # Bの記録が少なすぎる人は平均がぶれるので除外する
    cut_members = []
    cut_member_uids = []   # cut_members と同じ並び（誰の点かを後で引くため）
    for u in cut_uids:
        days = b_by_user.get(u) or {}
        if len(days) < CORR_MIN_DAYS or u not in latest_loss_by_user:
            continue
        cut_members.append({
            # latest_loss_by_user は「初回 − 最新」＝減った量。
            # グラフは「体重の変化」なので符号を反転し、マイナス＝減量にする。
            "change_kg": round(-latest_loss_by_user[u], 2),
            "avg_b": round(sum(days.values()) / len(days), 2),
            "days": len(days),
        })
        cut_member_uids.append(u)

    # ── 痩せていない減量希望者が、朝・昼・晩に記録しているか ────────────
    # 減量が進まない原因の多くは「食べ過ぎ」ではなく「記録していない食事がある」こと。
    # どの時間帯が抜けているかが分かれば、声かけの内容を具体的にできる。
    # 時間帯の区切り：朝 4〜10時／昼 10〜16時／晩 16〜翌4時。
    SLOT_DEFS = (("morning", 4, 10), ("noon", 10, 16), ("night", 16, 28))

    def _slot_of(hour: int):
        # 深夜(0〜3時)の記録は前日の「晩」として扱う（24を足して判定する）
        h = hour + 24 if hour < 4 else hour
        for key, start, end in SLOT_DEFS:
            if start <= h < end:
                return key
        return None

    # uid -> slot -> 記録があった日付の集合（1日に何度記録しても1日と数える）
    slots_by_user: dict = {}
    for uid, dt, hr, _cnt in slot_rows:
        try:
            slot = _slot_of(int(hr))
        except (TypeError, ValueError):
            continue
        if slot is None:
            continue
        slots_by_user.setdefault(uid, {}).setdefault(slot, set()).add(dt)

    # 減量が進んでいない順（change_kg が大きい＝増えた人が先頭）に最大10名。
    # ただし14日以上まったく記録がない会員は外す（オーナー方針 2026-09-09：
    # 大幅に離脱した人の呼び戻しは追わない。この表は「今日誰に声をかけるか」を決めるもの）。
    def _recorded_within_slot_window(uid):
        days = b_by_user.get(uid) or {}
        return bool(days) and max(days) >= start_14d

    def _slot_row(mem, uid):
        s = slots_by_user.get(uid) or {}
        name = (name_by_user.get(uid) or "").strip() or f"会員{uid[:4]}"
        rows = all_w_by_user.get(uid) or []
        return {
            "name": name[:12],
            "change_kg": mem["change_kg"],
            "avg_b": mem["avg_b"],
            # プレ（初回記録）からポスト（最新記録）までの期間。
            # 「2kg減」が1週間なのか半年なのかで意味が違うため添える。
            "since": rows[0][0] if rows else None,
            "morning_days": len(s.get("morning") or ()),
            "noon_days":    len(s.get("noon") or ()),
            "night_days":   len(s.get("night") or ()),
        }

    # ── 記録が足りない会員をBカウントの分析から外す（オーナー指示 2026-09-29） ──────
    # 「1日の写真が1回・2回の人のBカウントは、掲載し忘れているだけで実態を反映していない」。
    # 記録した日あたりの平均枠数（朝昼晩のうちいくつ埋まったか）で判定する。
    def _slots_per_day(uid):
        """記録した日1日あたり、朝昼晩の枠がいくつ埋まっているか。
        判定材料が足りない（記録日が少ない）会員は None を返し、除外しない。"""
        s = slots_by_user.get(uid) or {}
        days, total = set(), 0
        for key, _st, _en in SLOT_DEFS:
            got = s.get(key) or set()
            days |= got
            total += len(got)
        if len(days) < REPORT_THIN_MIN_DAYS:
            return None
        return round(total / len(days), 2)

    slots_per_day_by_user = {uid: _slots_per_day(uid) for uid in cut_uids}

    def _is_thin_logger(uid):
        spd = slots_per_day_by_user.get(uid)
        return spd is not None and spd < REPORT_MIN_SLOTS_PER_DAY

    thin_uids = {uid for uid in cut_uids if _is_thin_logger(uid)}

    # 除外した会員は捨てずに一覧で返す。数字を信じられないまま置いておくのではなく
    # 「この人たちに記録を増やしてもらう」という次の手が打てるようにするため。
    thin_members = [_slot_row(mem, uid) | {"slots_per_day": slots_per_day_by_user.get(uid),
                                           "days": mem["days"]}
                    for mem, uid in zip(cut_members, cut_member_uids)
                    if uid in thin_uids]
    thin_members.sort(key=lambda r: (r["slots_per_day"] or 0))

    # 外すのは「Bカウントの数字を使う分析」だけ＝相関グラフと平均Bカウントの推移。
    # 朝昼晩の記録状況の表（へった人／ふえた人）からは外さない：あの表は
    # まさに「記録の抜け」を探すためのもので、記録が足りない人こそ見る必要がある。
    corr_members = [mem for mem, uid in zip(cut_members, cut_member_uids)
                    if uid not in thin_uids]
    corr_b_uids = cut_uids - thin_uids

    # プレ（初回記録）→ポスト（最新記録）の体重変化で2つに分ける（オーナー指示 2026-09）。
    # 直近だけを見ると「全体では痩せているのに、この1週間で200g増えた人」が
    # 「減量が進んでいない人」として出てしまうため、必ず初回との比較で判定する。
    # change_kg はマイナスが減量。
    LOSS_BAND_KG = 2.0
    active = [t for t in zip(cut_members, cut_member_uids)
              if _recorded_within_slot_window(t[1])]

    lost_pairs   = sorted([t for t in active if t[0]["change_kg"] <= -LOSS_BAND_KG],
                          key=lambda t: t[0]["change_kg"])          # よく減った人が先頭
    gained_pairs = sorted([t for t in active if t[0]["change_kg"] >= LOSS_BAND_KG],
                          key=lambda t: -t[0]["change_kg"])         # よく増えた人が先頭
    # thin は「この人のBカウントは記録が足りず信用できない」という印。
    # 表に出したまま印を付けることで、「食べ過ぎ」と「記録漏れ」を取り違えずに声をかけられる。
    lost_members   = [_slot_row(mem, uid) | {"thin": uid in thin_uids}
                      for mem, uid in lost_pairs[:10]]
    gained_members = [_slot_row(mem, uid) | {"thin": uid in thin_uids}
                      for mem, uid in gained_pairs[:10]]

    # ±2kg未満（横ばい）の人数も出す。表には載らないが「何人が見えていないか」は示す。
    flat_count = len(active) - len(lost_pairs) - len(gained_pairs)

    cut_corr = {
        "users": len(cut_uids),
        "min_days": CORR_MIN_DAYS,
        "members": corr_members,
        "slot_days": SLOT_DAYS,
        "loss_band_kg": LOSS_BAND_KG,
        "lost_members": lost_members,
        "gained_members": gained_members,
        "band_counts": {
            "lost": len(lost_pairs),
            "flat": flat_count,
            "gained": len(gained_pairs),
        },
        # 記録が足りないので分析から外した会員（Bカウントが実態より良く出ている人）
        "min_slots_per_day": REPORT_MIN_SLOTS_PER_DAY,
        "thin_members": thin_members,
        "thin_count": len(thin_members),
        "b_avg_trend": [
            _avg([b_by_user[u][d] for u in corr_b_uids if u in b_by_user and d in b_by_user[u]], 2)
            for d in all_dates
        ],
        "loss_avg_trend": [
            _avg([_cut_loss_on_or_before(u, d) for u in cut_uids], 2)
            for d in all_dates
        ],
    }

    return jsonify({
        "report_date":          target_date,
        "daily_users":          daily_users,
        "daily_analyses":       daily_analyses,
        "est_cost_jpy":         round(daily_analyses * COST_PER_ANALYSIS_JPY),
        "cost_per_analysis":    COST_PER_ANALYSIS_JPY,
        "meal_summary":         meal_summary,
        "hourly":               hourly,
        "dates":                all_dates,
        "b_avg_trend":          [b_avg_by_day.get(d) for d in all_dates],
        "w_avg_trend":          [w_avg_by_day.get(d) for d in all_dates],
        "ex_avg_trend":         [ex_avg_by_day.get(d) for d in all_dates],
        "daily_users_trend":    [usage_by_day.get(d, {}).get("users", 0) for d in all_dates],
        "daily_analyses_trend": [usage_by_day.get(d, {}).get("analyses", 0) for d in all_dates],
        # 日別の食事記録件数・記録した人数（KPIの「記録件数」「記録した人数」と同じ数え方）
        "daily_records_trend":   [record_counts.get(d, 0) for d in all_dates],
        "daily_recorders_trend": [record_people.get(d, 0) for d in all_dates],
        "individual_b":         individual_b,
        "individual_w":         individual_w,
        "weight_loss_avg_kg":   weight_loss_avg_kg,
        "weight_loss_users":    weight_loss_users,
        "loss_avg_trend":       [loss_avg_by_day.get(d) for d in all_dates],
        "individual_loss":      individual_loss,
        "b_overall_avg":        b_overall_avg,
        "nutrition":            nutrition,
        "goal_compare":         goal_compare,
        "cut_success_compare":  _cut_success_compare(),
        "cut_corr":             cut_corr,
        "sweet_rule":           _sweet_rule_stats(target_date),
        "mame_points":          _mame_points_stats(target_date),
        # 週次レポート用：直近7日（昨日まで）のまとめ（オーナー指示 2026-12-27）
        "weekly":               weekly,
    })


# ── 週次レポート（オーナー指示 2026-12-27：「デイリーレポートはあまり意味をなしていないので週次に」） ──
# レポートは毎週月曜の朝に、直近7日（前の週の月曜〜日曜）をまとめて送る。
REPORT_WEEK_DAYS = 7


def _weekly_summary(days, record_counts, record_users=None):
    """直近7日の利用のまとめ：使った人数（実人数）・AI解析の回数と費用の目安・食事記録の件数と記録した人数（実人数）・
    記録の操作の内訳（写真／文章／コピーご飯）。
    記録の件数と記録した人数は日別の数え方（_daily_record_trend：明細 → 1日の要約 → 操作の履歴の順）にそろえる
    （消した記録は数えない。Codex 指摘 PR #285）。内訳は操作の履歴（action_log）の回数なので、あとで消した記録も含む。
    読めない段はとばす（レポートは止めない）。会員の名前・IDは返さない。"""
    record_users = record_users or {}
    recorders = set()
    for d in days:
        recorders |= record_users.get(d, set())
    out = {"start": days[0], "end": days[-1], "days": len(days),
           "users": None, "analyses": None, "est_cost_jpy": None, "cost_per_analysis": COST_PER_ANALYSIS_JPY,
           "records": sum(record_counts.get(d, 0) for d in days), "recorders": len(recorders),
           "photo": None, "text": None, "copy": None}
    ts0, ts1 = f"{days[0]}T00:00:00", f"{days[-1]}T23:59:59"
    try:
        conn = _get_conn()
    except Exception as e:
        app.logger.warning("weekly summary: DB connect failed (skipped): %s", e)
        return out
    try:
        def _usage(cur):
            cur.execute(f"SELECT COUNT(DISTINCT user_id), COUNT(*) FROM usage_log "
                        f"WHERE created_at>={PH} AND created_at<={PH}", (ts0, ts1))
            users, n = cur.fetchone()
            out["users"], out["analyses"] = int(users or 0), int(n or 0)
            out["est_cost_jpy"] = round(out["analyses"] * COST_PER_ANALYSIS_JPY)

        def _actions(cur):
            cur.execute(f"SELECT action, COUNT(*) FROM action_log WHERE created_at>={PH} AND created_at<={PH} "
                        f"AND action IN ({PH},{PH},{PH}) GROUP BY action", (ts0, ts1, "photo", "text", "copy"))
            kinds = {"photo": 0, "text": 0, "copy": 0}
            for action, n in cur.fetchall():
                kinds[action] = int(n or 0)
            out.update(kinds)

        for step in (_usage, _actions):
            try:
                step(conn.cursor())
            except Exception as e:
                app.logger.warning("weekly summary: %s failed (skipped): %s", step.__name__, e)
                try:
                    conn.rollback()
                except Exception:
                    pass
    finally:
        conn.close()
    return out


SWEET_RULE_TREND_DAYS = 7


def _sweet_rule_stats(target_date, days=SWEET_RULE_TREND_DAYS):
    """デイリーレポート用：お菓子・スイーツ・ジュースの1日累積ルールが何人に適用されたか
    （オーナー依頼 2026-10-07「毎日何回くらい適用されている？」）。
    ルールは1人1日1回まで（その日の合計で +0.5 か +1）なので、「適用された人数」＝「適用回数」。
    対象日を含む直近 days 日について、記録した人数・適用人数（+0.5／+1の内訳）を返す。
    累積ルールの結果は daily_nutrition.sweet_bonus に残している。導入前の日は未計測（NULL）。
    会員の名前は返さない（人数だけ）。"""
    try:
        _refresh_nutrition_kcal()          # 明細が残っている日で未計算の分を埋める
    except Exception as e:
        app.logger.warning("sweet rule refresh skipped: %s", e)
    try:
        end = datetime.date.fromisoformat(target_date)
    except ValueError:
        return None
    dates = [(end - datetime.timedelta(days=i)).isoformat() for i in range(days - 1, -1, -1)]
    conn = _get_conn()
    try:
        cur = conn.cursor()
        cur.execute(f"SELECT date, sweet_bonus FROM daily_nutrition WHERE date>={PH} AND date<={PH}",
                    (dates[0], dates[-1]))
        rows = cur.fetchall()
    finally:
        conn.close()
    by_day = {d: {"date": d, "recorded": 0, "measured": 0, "applied": 0, "half": 0, "full": 0}
              for d in dates}
    for d, bonus in rows:
        rec = by_day.get(str(d)[:10])
        if rec is None:
            continue
        rec["recorded"] += 1
        if bonus is None:
            continue                       # 導入前の日（未計測）
        rec["measured"] += 1
        if bonus >= 1:
            rec["full"] += 1
        elif bonus >= 0.5:
            rec["half"] += 1
    for rec in by_day.values():
        rec["applied"] = rec["half"] + rec["full"]
        rec["rate"] = (round(rec["applied"] / rec["measured"] * 100) if rec["measured"] else None)
    trend = [by_day[d] for d in dates]
    return {"date": target_date, "day": by_day[target_date], "trend": trend,
            "half_kcal": SWEET_DAY_HALF_KCAL, "full_kcal": SWEET_DAY_FULL_KCAL}


def _cut_success_compare():
    """デイリーレポート④：減量希望者だけを「減量成功群／失敗群」に分け、
    摂取カロリー・タンパク質・野菜などの1日平均を比べる（オーナー指示 2026-10-01）。
    判定・数え方は /api/admin/diet-analysis と同じ（直近60日の体重の傾き、3食以上の日だけ、
    会員1人＝1票）。傾きが0以上（＝減っていない）の人は失敗群に入れる。
    失敗してもレポート全体は落とさない。"""
    try:
        res = _diet_analysis(goal="cut", flat_as_gain=True)
    except Exception as e:
        app.logger.warning("cut success compare skipped: %s", e)
        return None
    keys = ("key", "label", "unit", "digits", "per", "loss", "gain",
            "diff", "p", "significant", "g", "summary")
    out = {
        "params": res["params"],
        "coverage": res["coverage"],
        "results": [{k: r.get(k) for k in keys} for r in res["results"]],
    }
    # 記録のしかた（写真の枚数・間食など）の比較（オーナー指摘 2026-10-07）
    try:
        rb = _record_behavior_compare(goal="cut")
        out["record"] = {"loss_n": rb["loss_n"], "gain_n": rb["gain_n"],
                         "results": [{k: r.get(k) for k in keys} for r in rb["results"]],
                         # 朝・昼・夕・間食の比較（オーナー質問 2026-10-12）
                         "slot_results": [{k: r.get(k) for k in keys} for r in rb["slot_results"]]}
    except Exception as e:
        app.logger.warning("record behavior compare skipped: %s", e)
        out["record"] = None
    return out


@app.route("/api/admin/cut-members")
@_admin_required
def admin_cut_members():
    """ダッシュボード用：減量メンバーの詳細（直近7日の日別Bカウント・最終記録日）。
    誰が記録をサボっているか・毎日どれくらいBを摂っているかを一覧で確認する。"""
    days = 7
    now = datetime.datetime.now(JST)
    dates = [(now.date() - datetime.timedelta(days=days - 1 - i)).isoformat() for i in range(days)]
    date_start = dates[0]

    conn = _get_conn()
    try:
        cur = conn.cursor()
        cur.execute("SELECT user_id, display_name, is_vip FROM user_profile WHERE goal = 'cut'")
        cut_users = {r[0]: {"name": r[1], "is_vip": bool(r[2])} for r in cur.fetchall()}
    finally:
        conn.close()

    # 食事記録が2週間以上ない人は解析から外す（オーナー指示 2026-09-29）
    active = _dashboard_active_uids()
    if active is not None:
        cut_users = {u: p for u, p in cut_users.items() if u in active}
    if not cut_users:
        return jsonify({"dates": dates, "members": []})

    conn = _get_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            f"""SELECT user_id, date, b_count FROM daily_b_count
               WHERE date >= {PH} ORDER BY date""",
            (date_start,)
        )
        recent = {}
        for uid, date, bc in cur.fetchall():
            if uid in cut_users:
                recent.setdefault(uid, {})[date] = float(bc)

        cur.execute("SELECT user_id, MAX(date) FROM daily_b_count GROUP BY user_id")
        last_by_uid = {r[0]: r[1] for r in cur.fetchall()}
    finally:
        conn.close()

    today = now.date()
    members = []
    for uid, prof in cut_users.items():
        daily = recent.get(uid, {})
        vals = list(daily.values())
        last = last_by_uid.get(uid)
        days_since = (today - datetime.date.fromisoformat(last)).days if last else None
        members.append({
            "user_id":       uid,
            "user_id_short": uid[:8],
            "name":          prof["name"] or None,
            "is_vip":        prof["is_vip"],
            "daily_b":       {d: daily.get(d) for d in dates},
            "avg_b_7d":      round(sum(vals) / len(vals), 1) if vals else None,
            "recorded_days_7d": len(vals),
            "last_record":   last,
            "days_since":    days_since,
        })
    # 記録が途絶えている人が上に来るように並べる（未記録→日数が長い順）
    members.sort(key=lambda m: (-(m["days_since"] if m["days_since"] is not None else 9999),
                                m["name"] or "zzz"))
    return jsonify({"dates": dates, "members": members})


@app.route("/api/admin/weight-insights")
@_admin_required
def admin_weight_insights():
    """ダッシュボード用：目的別の平均体重変化と、Bカウント×体重変化の相関データ。
    直近30日の体重記録がある会員について、期間内の最初と最後の体重の差を「変化」とする。"""
    days = 30
    now = datetime.datetime.now(JST)
    date_start = (now - datetime.timedelta(days=days)).strftime("%Y-%m-%d")
    date_end   = now.strftime("%Y-%m-%d")

    conn = _get_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            f"""SELECT user_id, date, weight FROM daily_weight
               WHERE date>={PH} AND date<={PH} ORDER BY user_id, date""",
            (date_start, date_end)
        )
        w_rows = cur.fetchall()
        cur.execute(
            f"""SELECT user_id, AVG(b_count) FROM daily_b_count
               WHERE date>={PH} AND date<={PH} GROUP BY user_id""",
            (date_start, date_end)
        )
        b_rows = cur.fetchall()
        cur.execute("SELECT user_id, display_name, goal FROM user_profile")
        p_rows = cur.fetchall()
    finally:
        conn.close()

    avg_b_by_uid = {r[0]: float(r[1]) for r in b_rows if r[1] is not None}
    prof_by_uid  = {r[0]: {"name": r[1], "goal": r[2]} for r in p_rows}

    # ユーザーごとに期間内の最初・最後の体重から変化量を計算
    weights_by_uid = {}
    for uid, date, weight in w_rows:
        weights_by_uid.setdefault(uid, []).append((date, weight))

    users = []
    for uid, recs in weights_by_uid.items():
        if len(recs) < 2:
            continue
        first_d, first_w = recs[0]
        last_d,  last_w  = recs[-1]
        span = (datetime.date.fromisoformat(last_d) - datetime.date.fromisoformat(first_d)).days
        if span < 5:
            continue   # 記録期間が短すぎる場合はノイズが大きいので除外
        prof = prof_by_uid.get(uid, {})
        users.append({
            "_uid":   uid,   # 絞り込み用（応答には含めない）
            "user_id_short": uid[:8],
            "name":   prof.get("name") or None,
            "goal":   prof.get("goal") or None,
            "change": round(float(last_w) - float(first_w), 2),
            "avg_b":  round(avg_b_by_uid[uid], 2) if uid in avg_b_by_uid else None,
            "span_days": span,
        })

    # 目的別の集計（減量/維持/増量/未設定）
    goals = {}
    for key in ("cut", "maintain", "bulk", "none"):
        grp = [u for u in users if (u["goal"] or "none") == key]
        if grp:
            changes = [u["change"] for u in grp]
            goals[key] = {
                "users":      len(grp),
                "avg_change": round(sum(changes) / len(changes), 2),
                "lost":       sum(1 for c in changes if c < -0.05),
            }
        else:
            goals[key] = {"users": 0, "avg_change": None, "lost": 0}

    # Bカウント×体重変化の相関（ピアソンのr）。
    # 減量目的の会員だけを対象にする（維持・増量の人は体重を減らす意図がなく、
    # 相関を薄めてしまうため、散布図からも除外する）。
    pts = [u for u in users if u["avg_b"] is not None and u["goal"] == "cut"]
    # 食事記録が2週間以上ない人も外す（オーナー指示 2026-09-29）。途中で記録をやめた人は
    # 平均Bが「記録した日だけ」の値になり、体重変化（30日分）と釣り合わず相関を歪める。
    # ※上の目的別の平均体重変化はジムの実績（KPI）なので外さない（オーナー方針 2026-09-09）。
    active = _dashboard_active_uids()
    if active is not None:
        pts = [u for u in pts if u["_uid"] in active]
    pts = [{k: v for k, v in u.items() if k != "_uid"} for u in pts]
    corr = None
    if len(pts) >= 3:
        xs = [u["avg_b"] for u in pts]
        ys = [u["change"] for u in pts]
        n = len(pts)
        mx, my = sum(xs) / n, sum(ys) / n
        sxx = sum((x - mx) ** 2 for x in xs)
        syy = sum((y - my) ** 2 for y in ys)
        sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
        if sxx > 0 and syy > 0:
            corr = round(sxy / (sxx * syy) ** 0.5, 2)

    return jsonify({
        "period_days": days,
        "date_start":  date_start,
        "date_end":    date_end,
        "goals":       goals,
        "scatter":     pts,
        "correlation": corr,
    })


# ── AI減量コーチ（デイリーレポート用） ──────────────────────────
# 減量希望メンバーの直近データから「1か月で1kg減量」を達成させるための
# 具体的な提案を毎日生成し、デイリーレポートのメールに載せる。
COACH_PROMPT = """あなたはABダイエットを運営するジムの減量コーチAIです。
読み手はジムのオーナー（管理者）で、毎朝のレポートメールとして届きます。

【ミッション】減量希望の会員全員が「1か月で約1kg（週250gペース）」減量できるように、
オーナーが今日打てる具体的な手を提案する。

【入力データの見方】
- change_30d_kg：直近30日の体重変化（マイナス=減った）。目標ペースは-1kg/30日。
- avg_b_7d：直近7日の1日平均Bカウント（食事の量的指標。減量中の目安は1日7回以内、少ないほど食事管理が良い）
- recorded_days_7d：直近7日で食事記録をした日数（7が満点。少ない=サボり気味）
- days_since：最後の記録からの経過日数（3以上は離脱リスク）
  ※14日以上まったく記録がない会員は、あらかじめデータから除いてある（下記の対象範囲）
- avg_meals_per_day_7d：直近7日の「1日あたり記録した食事の件数」。1日3件前後が普通。
  1.5件未満は、食べたものの一部しか記録していない（記録漏れ）可能性が高い。
- b_target：その会員の1日のBカウント目標の上限。

【最重要・記録漏れの見抜き方（助言を間違えないために必ず判定する）】
「Bカウントが目標を大きく下回っている（目安：avg_b_7d が b_target の6割未満）のに、
体重が増えている・減っていない」場合、それは食べ過ぎではなく【記録漏れ】を疑う。
avg_meals_per_day_7d が少ない（2件未満）ならほぼ確実に記録漏れ。
- この人に「Bカウントをもっと減らしましょう」と助言してはいけない【禁止】。
  申告より実際は多く食べているので、さらに減らす指示は逆効果で、やる気も損なう。
- 正しい助言は「記録できていない食事がないか確認する」方向にする。
  例：「間食や飲み物も含めて、食べたものを全部記録できていますか？まずは1日3食＋間食の記録を揃えましょう」
- 逆に、Bカウントが目標を超えていて体重も増えている人には、通常どおり食事量の見直しを提案してよい。

【対象範囲・最重要（オーナー方針 2026-09-09）】
渡されるのは「直近14日以内に記録がある会員」だけ。大幅に離脱した人を取り戻すのは難しいため、
離脱者の呼び戻しは追わない方針になっている。したがって：
- 【禁止】離脱した会員・休眠会員を呼び戻す提案（安否確認、久しぶりの連絡、復帰キャンペーン、
  再開のきっかけづくり、「戻ってきてもらう」施策）は一切書かない。
- 【禁止】データに無い会員のことを推測して書かない（「最近見ない人」等も書かない）。
- いま記録を続けている会員が結果を出すこと、そのための記録の精度（記録漏れをなくす・
  栄養計算が正しくなる）を高めることに集中する。

【出力形式】以下の3部構成の日本語プレーンテキスト（400〜600字・箇条書き中心・前置きや締めの挨拶は不要）：
■ 全体の状況（2行以内：ペース達成者/未達者の割合と今日の最重要テーマ）
■ 今日の声かけリスト（優先度順に3〜5人。「名前：状況→具体的な声かけ・提案」を各1行。
   記録漏れが疑われる人・減量ペース未達の人を優先。具体的な数字を入れる。
   該当者が3人に満たない日は、無理に人数を埋めず、いる人だけ書く）
■ 今日の一手（オーナーがアプリやジムで打てる施策を1つ。
   記録の精度・栄養計算の正確さが上がる打ち手を優先する。例：記録の抜けを埋める声かけ文、
   お知らせ配信案、掲示など。離脱者の呼び戻し企画は書かない）

【注意】
- 実名はデータのnameをそのまま使う（nameが無い人はuser_id_shortで呼ぶ）
- 医学的に安全な範囲の提案のみ（極端な糖質制限・絶食は提案しない）
- 前向きで、会員を責めないトーンで"""


def _call_coach_ai(client, user_text):
    """コーチ提案のAI呼び出し（テストで差し替えやすいよう関数に分離）。"""
    response = client.messages.create(
        model="claude-sonnet-4-6",
        max_tokens=1500,
        timeout=90.0,
        system=[{"type": "text", "text": COACH_PROMPT}],
        messages=[{"role": "user", "content": [{"type": "text", "text": user_text}]}],
    )
    parts = []
    for block in getattr(response, "content", []) or []:
        if getattr(block, "type", "") == "text":
            parts.append(block.text)
    return "\n".join(parts).strip()


def _api_error_message(e, tag: str) -> str:
    """Anthropic APIのエラーを、会員に見せてよい日本語メッセージへ変換する。
    英語の生エラー（'Your credit balance is too low...' や request_id 等）を
    会員の画面にそのまま出さない。原因調査用の詳細はサーバーログにだけ残す。"""
    detail = str(e)
    print(f"[{tag}][APIError] {detail}")
    low = detail.lower()
    if ("credit balance" in low or "billing" in low
            or "insufficient" in low or "quota" in low):
        # 運営側の残高・請求の問題。会員には運営が対応中であることだけ伝える。
        return ("ただいまAI解析を一時的にご利用いただけません。"
                "運営が対応していますので、しばらくしてからお試しください。")
    return ANALYSIS_BUSY_MESSAGE


@app.route("/api/admin/api-health")
@_admin_required
def admin_api_health():
    """運営用：Claude APIが今すぐ使える状態かを実際に1回呼んで確認する。
    「課金したのにエラーが出る」ときに、どのAPIキーで・何が起きているかを切り分ける。"""
    key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    info = {
        "key_set": bool(key),
        "key_hint": (f"{key[:14]}…{key[-4:]}" if len(key) > 20 else None),
        "key_length": len(key),
    }
    if not key:
        info.update({"ok": False, "status": "no_key",
                     "message": "ANTHROPIC_API_KEY が設定されていません（Renderの環境変数を確認してください）"})
        return jsonify(info)

    try:
        client = anthropic.Anthropic(api_key=key, timeout=30.0, max_retries=0)
        client.messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=1,
            messages=[{"role": "user", "content": "ping"}],
        )
        info.update({"ok": True, "status": "ok", "message": "APIは正常に使えます（解析可能）"})
    except anthropic.AuthenticationError as e:
        info.update({"ok": False, "status": "auth_error", "detail": str(e),
                     "message": "APIキーが無効です。キーの貼り間違い・失効の可能性があります。"})
    except anthropic.APIError as e:
        detail = str(e)
        low = detail.lower()
        if "credit balance" in low or "billing" in low or "insufficient" in low:
            info.update({"ok": False, "status": "no_credit", "detail": detail,
                         "message": ("このAPIキーのアカウント／ワークスペースに残高がありません。"
                                     "購入先のアカウントとキーの発行元が同じか確認してください。")})
        else:
            info.update({"ok": False, "status": "api_error", "detail": detail,
                         "message": "APIエラーが発生しています。"})
    except Exception as e:
        info.update({"ok": False, "status": "error", "detail": f"{type(e).__name__}: {e}",
                     "message": "接続を確認できませんでした。"})
    return jsonify(info)


class _CoachNoApiKey(Exception):
    """コーチ提案：APIキー未設定を表す（一般エラーと区別してHTTP 503を返すため）。"""


# ── デイリーレポート／声かけの対象範囲（オーナー方針 2026-09-09） ───────────
# 「大幅に離脱した人を取り戻すのは難しい。呼び戻す施策より、栄養計算の精度を上げるほうが
#  優先度が高い」というオーナーの判断により、14日以上まったく記録がない会員は
# 『今日誰に何をするか』を決める部分から外す。
#  外す対象：コーチ提案（デイリーレポートの声かけリスト）／改善案／声かけ下書き／
#            レポートの「痩せていない人の記録状況」表。
#  外さない対象：ジムの実績集計（平均減量などのKPI・体重の推移）と、
#            管理画面の「長期離脱」一覧（人数を把握するための参考情報として残す）。
REPORT_ABSENT_DAYS = 14

# ── 記録が足りない会員を「Bカウントの分析」から外す（オーナー指示 2026-09-29） ────
# 1日に1回・2回しか写真を上げない会員のBカウントは、実際に食べた量ではなく
# 「記録できた分だけ」の数字になる。これを混ぜると、平均Bカウントも相関グラフも
# 「Bが少ないのに痩せない人」ばかりになり、オーナーの判断を誤らせる。
# 判定は「朝・昼・晩の3枠のうち、記録した日に平均いくつ埋まっているか」で行う。
# 写真の枚数ではなく時間帯の数で数えるので、1食で2枚撮っても1枠にしかならない
# （＝「たくさん撮る人」が有利にならない）。
REPORT_MIN_SLOTS_PER_DAY = 2.0   # 記録した日の平均で2枠（＝1日2食）未満は分析から外す
REPORT_THIN_MIN_DAYS = 3         # 3日以上記録がある人だけ判定する（少ないと偶然で決まる）


def _is_long_absent(mem, days=REPORT_ABSENT_DAYS):
    """レポート・声かけの対象から外す「離脱者」か。

    まず days_since（最後にBカウントを記録した日からの経過日数）で判断する。
    一度も記録が無い会員は days_since が None になるが、そこで一律に外すと
    「入会したばかりでこれから記録する人」まで消えてしまう。そのため
    days_since_app_use（最後にアプリを使った日＝プロフィール更新日からの経過日数）で
    補い、アプリ自体も2週間使われていない場合だけ離脱者として外す。"""
    ds = mem.get("days_since")
    if ds is not None:
        return ds >= days
    used = mem.get("days_since_app_use")
    return used is not None and used >= days


def _active_members(members, days=REPORT_ABSENT_DAYS):
    """離脱者を除いた会員だけを返す（コーチ提案・改善案・声かけ下書きで共用）。"""
    return [m for m in members if not _is_long_absent(m, days)]


def _days_since_value(value, today):
    """'YYYY-MM-DD' や ISO日時（DBによっては date/datetime 型）から経過日数を返す。"""
    if not value:
        return None
    try:
        return (today - datetime.date.fromisoformat(str(value)[:10])).days
    except ValueError:
        return None


def _dashboard_active_uids(days=REPORT_ABSENT_DAYS):
    """ダッシュボードの解析に含める会員（直近 days 日以内に食事の記録がある人）の user_id 集合。

    オーナー指示 2026-09-29：食事記録が2週間以上ない人は、ダッシュボードの解析から外す。
    判定はレポート・声かけと同じ _is_long_absent を使い、基準をそろえる：
      ・最後に食事を記録した日（daily_b_count）から days 日以上たっていれば外す
      ・一度も食事の記録が無い人は、最後にアプリを使った日（user_profile.updated_at）で判断し、
        入会直後でこれから記録する人は外さない
      ・どちらの手がかりも無い人（食事を一度も記録していない）は外す
    DBが読めないときは None を返す。呼び出し側は None なら絞り込まない
    （判定できないことを理由に、ダッシュボードの表示を丸ごと空にしないため）。"""
    today = datetime.datetime.now(JST).date()
    try:
        conn = _get_conn()
        try:
            cur = conn.cursor()
            cur.execute("SELECT user_id, MAX(date) FROM daily_b_count GROUP BY user_id")
            last_meal = {r[0]: r[1] for r in cur.fetchall()}
            cur.execute("SELECT user_id, updated_at FROM user_profile")
            last_use = {r[0]: r[1] for r in cur.fetchall()}
        finally:
            conn.close()
    except Exception as e:
        app.logger.warning("dashboard active-member lookup failed (not filtering): %s", e)
        return None

    active = set()
    for uid in set(last_meal) | set(last_use):
        mem = {"days_since":         _days_since_value(last_meal.get(uid), today),
               "days_since_app_use": _days_since_value(last_use.get(uid), today)}
        if mem["days_since"] is None and mem["days_since_app_use"] is None:
            continue
        if not _is_long_absent(mem, days):
            active.add(uid)
    return active


def _collect_cut_member_stats():
    """減量希望メンバーの直近データを集めて返す（コーチ提案と個別声かけで共用）。
    戻り値：[{uid, name, user_id_short, latest_weight_kg, change_30d_kg,
              avg_b_7d, recorded_days_7d, days_since}, ...]"""
    now = datetime.datetime.now(JST)
    d30_start = (now - datetime.timedelta(days=30)).strftime("%Y-%m-%d")
    d7_start  = (now - datetime.timedelta(days=6)).strftime("%Y-%m-%d")

    conn = _get_conn()
    try:
        cur = conn.cursor()
        # updated_at は解析のたびに更新されるため「最後にアプリを使った日」として使える
        cur.execute("SELECT user_id, display_name, height_cm, gender, updated_at FROM user_profile WHERE goal = 'cut'")
        cut = {r[0]: {"name": r[1], "height_cm": r[2], "gender": r[3], "updated_at": r[4]}
               for r in cur.fetchall()}
        if not cut:
            return []

        cur.execute(
            f"SELECT user_id, date, weight FROM daily_weight WHERE date>={PH} ORDER BY user_id, date",
            (d30_start,)
        )
        w_by_uid = {}
        for uid, dt, w in cur.fetchall():
            if uid in cut:
                w_by_uid.setdefault(uid, []).append((dt, float(w)))

        cur.execute(
            f"SELECT user_id, AVG(b_count), COUNT(*) FROM daily_b_count WHERE date>={PH} GROUP BY user_id",
            (d7_start,)
        )
        b7 = {r[0]: (round(float(r[1]), 1), int(r[2])) for r in cur.fetchall() if r[0] in cut}

        # 同じ7日間（Bの記録がある日）に、運動で相殺したBの1日平均（オーナー指示 2026-10-15）。
        # daily_b_count は「食事のB − 運動のB」なので、平均B＋この値が食事だけのBの目安になる。
        cur.execute(
            f"""SELECT b.user_id, SUM(COALESCE(e.ex_b_count, 0)), COUNT(*)
               FROM daily_b_count b LEFT JOIN daily_exercise e
                 ON e.user_id = b.user_id AND e.date = b.date
               WHERE b.date>={PH} GROUP BY b.user_id""",
            (d7_start,)
        )
        ex7 = {r[0]: round(float(r[1] or 0) / int(r[2]), 1) for r in cur.fetchall()
               if r[0] in cut and r[2]}

        cur.execute("SELECT user_id, MAX(date) FROM daily_b_count GROUP BY user_id")
        last_by_uid = {r[0]: r[1] for r in cur.fetchall()}

        # 直近7日の「1日あたり記録した食事の件数」。少なすぎる場合は記録漏れの疑い
        # （Bカウントが低いのに痩せない人を、食べ過ぎと取り違えないための材料）。
        cur.execute(
            f"SELECT user_id, date, payload FROM daily_meals WHERE date>={PH}",
            (d7_start,)
        )
        meal_rows = cur.fetchall()
    finally:
        conn.close()

    MEAL_KEYS = ("food", "breakfast", "lunch", "dinner", "snack")
    meal_counts = {}   # uid -> [その日の記録件数, ...]
    for uid, _dt, payload_str in meal_rows:
        if uid not in cut:
            continue
        try:
            payload = json.loads(payload_str)
        except Exception:
            continue
        if not isinstance(payload, dict):
            continue
        n = 0
        for k in MEAL_KEYS:
            sec = payload.get(k)
            if isinstance(sec, dict):
                for it in (sec.get("items") or []):
                    if isinstance(it, dict) and it.get("result"):
                        n += 1
        if n:
            meal_counts.setdefault(uid, []).append(n)

    members = []
    today_d = now.date()
    for uid, prof in cut.items():
        recs = w_by_uid.get(uid, [])
        change = round(recs[-1][1] - recs[0][1], 1) if len(recs) >= 2 else None
        latest_w = recs[-1][1] if recs else None
        avg_b, rec_days = b7.get(uid, (None, 0))
        last = last_by_uid.get(uid)
        days_since = (today_d - datetime.date.fromisoformat(last)).days if last else None
        counts = meal_counts.get(uid, [])
        avg_meals = round(sum(counts) / len(counts), 1) if counts else None
        # 1日のBカウント目標の上限（減量：女性4回以内／男性6回以内。性別未設定は5で概算）
        b_target = {"female": 4, "male": 6}.get(prof.get("gender") or "", 5)
        # 最後にアプリを使った日からの経過日数（記録が一度も無い会員の在籍判断に使う）
        used_days = None
        try:
            used_days = (today_d - datetime.datetime.fromisoformat(prof["updated_at"]).date()).days
        except Exception:
            pass
        members.append({
            "uid": uid,
            "name": prof["name"] or None,
            "user_id_short": uid[:8],
            "latest_weight_kg": latest_w,
            "change_30d_kg": change,
            "avg_b_7d": avg_b,
            "ex_b_7d": ex7.get(uid) or 0.0,
            "recorded_days_7d": rec_days,
            "days_since": days_since,
            "avg_meals_per_day_7d": avg_meals,
            "days_since_app_use": used_days,
            "b_target": b_target,
        })
    return members


# ── デイリーレポートに載せる「実際の食事写真」 ────────────────────
# 数字やグラフだけでは何を食べているかが見えないため、減量が順調な会員と
# 進んでいない会員の写真を並べて、違いを目で比べられるようにする（オーナー指示 2026-09-22）。
REPORT_PHOTO_MEMBERS    = 3        # 各グループ（順調／停滞）から選ぶ人数
# 1人あたりの写真枚数は制限しない（オーナー指示 2026-09-23：全部の写真を出す）。
# ただし異常なデータで無限に膨らまないよう、安全弁として上限だけ置く。
REPORT_PHOTO_PER_MEMBER = 0        # 0 = 全部
REPORT_PHOTO_HARD_CAP   = 80       # 安全弁：1人あたりこれ以上は載せない
REPORT_PHOTO_DAYS       = 7        # 何日前までの写真を候補にするか
# 1枚あたりのデータ量の上限。極端に大きい写真は読み込まずに除く。
REPORT_PHOTO_MAX_CHARS  = 2_000_000
# レポートに載せるサムネの大きさ。端末から届く写真をそのまま返すと、
# 全部の写真を出したときに応答が数十MBになって取得も配信も失敗するため、
# サーバー側で縮小してから返す（並べて見比べるにはこの大きさで十分）。
REPORT_PHOTO_THUMB_PX   = 320
REPORT_PHOTO_THUMB_Q    = 72
# 「順調」「停滞」の線引き（体重変化kg）。目標ペースは -1.0kg/30日。
# デイリーレポートの写真は**開始時からの通算**の変化で分ける（オーナー指示 2026-11-17：「1週間の結果ではなく通算の結果で」）。
# 「写真のお願い」（_maybe_queue_photo_nudge）は今の調子を見るため、直近30日の変化のまま使う。
REPORT_PHOTO_GOOD_MAX   = -0.5     # これ以下（-0.5kg以上減った）＝順調
REPORT_PHOTO_BAD_MIN    = 0.0      # これ以上＝減っていない・増えている


# 毎日同じ人ばかり載らないよう、順調／停滞それぞれで「しばらく載っていない人」から順に選ぶ
# （オーナー指示 2026-10-07：「やせた人・太った人は同じ人ばかり出てくる。毎回入れ替えてほしい」）。
# 以前は「いちばん減った人／いちばん増えた人」から固定で上位3人を取っていたため、
# 体重の順位が変わらない限り毎朝まったく同じ顔ぶれになっていた。
REPORT_PHOTO_HISTORY_KEY = "report-photos-history"       # {"good": {uid: 最後に載せた日}, "bad": {...}}
REPORT_PHOTO_PICK_KEY    = "report-photos-pick-{date}"   # その日に選んだ人（同じ日の再送で入れ替わらないように）


def _load_json_setting(key, default):
    """settings の JSON を読む。DBが読めない・壊れているときは default（レポートを止めない）。"""
    try:
        raw = _get_setting(key, "")
        val = json.loads(raw) if raw else default
        return val if isinstance(val, type(default)) else default
    except Exception as e:
        print(f"[REPORT-PHOTOS] {key} を読めませんでした: {type(e).__name__}: {e}")
        return default


def _save_json_setting(key, value):
    try:
        _set_setting(key, json.dumps(value, ensure_ascii=False))
    except Exception as e:
        print(f"[REPORT-PHOTOS] {key} を保存できませんでした: {type(e).__name__}: {e}")


def _rotation_order(pool, last_shown, today, group, today_pick=()):
    """写真を載せる候補の並び順を決める。
      1. 今日すでに選んだ人（同じ日にレポートを作り直しても顔ぶれが変わらないように）
      2. まだ一度も載っていない人
      3. 最後に載ったのが古い人ほど先
    同じ条件の人どうしは、日付から決まる乱数で並べる（毎日違う並びになる）。"""
    rng = random.Random(f"{today}:{group}")
    pinned = {uid: i for i, uid in enumerate(today_pick)}
    keyed = []
    for mem in pool:
        uid = mem["uid"]
        if uid in pinned:
            key = (0, "", pinned[uid])
        else:
            key = (1, last_shown.get(uid, ""), rng.random())   # "" は最優先（未掲載）
        keyed.append((key, mem))
    keyed.sort(key=lambda t: t[0])
    return [mem for _, mem in keyed]


def _random_order(pool, today, group, today_pick=()):
    """「減量が進んでいない会員」の並び順：毎日ランダム（オーナー指示 2026-11-17：「痩せていないときは、ランダムに
    その人の情報が出るように」）。日付から決まる乱数なので、同じ日にレポートを作り直しても顔ぶれは変わらない
    （今日すでに選んだ人を先頭に固定する）。"""
    rng = random.Random(f"{today}:{group}:random")
    pinned = {uid: i for i, uid in enumerate(today_pick)}
    keyed = [((0, pinned[m["uid"]]) if m["uid"] in pinned else (1, rng.random()), m) for m in pool]
    keyed.sort(key=lambda t: t[0])
    return [m for _, m in keyed]


def _total_weight_changes(uids):
    """会員ごとの開始時からの通算の体重変化（最初に記録した体重 → いちばん新しい体重。kg）。
    体重の記録が2回未満の人は入れない。読めなければ空（レポートは止めない）。"""
    out = {}
    uids = [u for u in uids if u]
    if not uids:
        return out
    try:
        conn = _get_conn()
        try:
            cur = conn.cursor()
            ph = ",".join([PH] * len(uids))
            cur.execute(f"SELECT user_id, date, weight FROM daily_weight WHERE weight>0 AND user_id IN ({ph}) "
                        f"ORDER BY user_id, date", tuple(uids))
            rows = cur.fetchall()
        finally:
            conn.close()
    except Exception as e:
        print(f"[REPORT-PHOTOS] 通算の体重変化を読めませんでした: {type(e).__name__}: {e}")
        return out
    by = {}
    for uid, _d, w in rows:
        by.setdefault(uid, []).append(float(w))
    for uid, ws in by.items():
        if len(ws) >= 2:
            out[uid] = round(ws[-1] - ws[0], 1)
    return out


def _member_total_stats(cur, uid):
    """会員カードの数字を「開始時からの通算」で出すための期間（オーナー指示 2026-11-17）。
    開始＝その会員が最初にアプリを使った日（_first_activity_date）。action_log は400日しか残らないので最大400日。
    戻り値：(通算の日数（今日を含む）, 通算の1日平均B（記録した日だけ）)。"""
    today = datetime.datetime.now(JST).date()
    try:
        start = _first_activity_date(uid)
    except Exception:
        start = None
    days = min(REPORT_TOTAL_MAX_DAYS, (today - start).days + 1) if start else PROGRESS_COMPARE_DAYS
    days = max(1, days)
    avg_b = None
    try:
        first = (today - datetime.timedelta(days=days - 1)).isoformat()
        cur.execute(f"SELECT AVG(b_count) FROM daily_b_count WHERE user_id={PH} AND date>={PH}", (uid, first))
        v = cur.fetchone()
        avg_b = round(float(v[0]), 1) if v and v[0] is not None else None
    except Exception:
        try:
            cur.connection.rollback()
        except Exception:
            pass
    return days, avg_b


REPORT_TOTAL_MAX_DAYS = 400   # 通算の上限（記録操作の履歴 action_log の保持日数）


def _shrink_report_photo(src):
    """食事写真（data:image のbase64）をレポート用サムネに縮小する。
    縮小できないときは None を返す（載せない）。"""
    return _shrink_data_url(src, REPORT_PHOTO_THUMB_PX, REPORT_PHOTO_THUMB_Q)


def _shrink_data_url(src, px, quality):
    """data:image のbase64を、長辺 px 以内の JPEG に縮小する。できないときは None。"""
    if Image is None:
        return None
    try:
        raw = base64.b64decode(src.split(",", 1)[1])
    except Exception:
        return None
    try:
        im = Image.open(io.BytesIO(raw))
        # JPEGは draft で読み込み時点から間引けるので、大きい写真でも速い
        try:
            im.draft("RGB", (px * 2, px * 2))
        except Exception:
            pass
        im = im.convert("RGB")
        im.thumbnail((px, px))
        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=quality, optimize=True)
        return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()
    except Exception:
        return None


# ── 写真が「朝・昼・夕・間食」のどれかをざっくり推測する（オーナー指示 2026-10-10） ──
# 記録の id は端末で作った時刻（Date.now()×100＋連番）なので、そこから記録した時刻が分かる。
# 時間帯（時・分を分に直した値）： 朝 4:00〜10:30／昼 10:30〜15:00／間食 15:00〜17:00／夕 17:00〜翌4:00
MEAL_SLOT_BOUNDS = ((4 * 60, "朝"), (10 * 60 + 30, "昼"), (15 * 60, "間食"), (17 * 60, "夕"))
# 旧データ（朝・昼・晩・間食を分けて記録していた頃）の区分はそのまま使う
LEGACY_MEAL_SLOT = {"breakfast": "朝", "lunch": "昼", "dinner": "夕", "snack": "間食"}
# この kcal 未満の記録は、時間帯にかかわらず間食とみなす（飴・コーヒーなど）
MEAL_SLOT_SNACK_KCAL = 120


def _item_recorded_at(item, record_date):
    """記録の id から、その写真を記録したJSTの日時を返す。
    別の日に後から入れた記録（過去日の編集など）は、時刻が食べた時間と関係ないので None。"""
    raw = item.get("id")
    if isinstance(raw, bool):
        return None
    if isinstance(raw, str) and raw.isdigit():
        raw = int(raw)
    if not isinstance(raw, (int, float)):
        return None
    try:
        at = datetime.datetime.fromtimestamp(int(raw) // 100 / 1000, JST)
        day = datetime.date.fromisoformat(str(record_date))
    except (ValueError, OverflowError, OSError):
        return None
    if at.date() == day:
        return at
    if at.date() == day + datetime.timedelta(days=1) and at.hour < 4:   # 深夜は前日の夕食
        return at
    return None


def _guess_meal_slot(item, res, record_date, section_key="food"):
    """写真1件が「朝」「昼」「夕」「間食」のどれかを推測する。分からなければ None。
    ・お菓子・スイーツ・ジュースだけの記録や、ごく少量の記録は「間食」
    ・それ以外は記録した時刻の時間帯で決める"""
    if section_key in LEGACY_MEAL_SLOT:
        return LEGACY_MEAL_SLOT[section_key]
    foods = [f for f in (res.get("foods") or []) if isinstance(f, dict)]
    kcals = [f.get("kcal_per_serving") for f in foods]
    snack_like = bool(foods) and (
        all(isinstance(f.get("sweet_kcal"), (int, float)) and f["sweet_kcal"] > 0 for f in foods)
        or (all(isinstance(k, (int, float)) for k in kcals) and sum(kcals) < MEAL_SLOT_SNACK_KCAL)
    )
    if snack_like:
        return "間食"
    at = _item_recorded_at(item, record_date)
    if at is None:
        return None
    minutes = at.hour * 60 + at.minute
    slot = "夕"                          # 0:00〜4:00 は前日の夕食の続き
    for start, name in MEAL_SLOT_BOUNDS:
        if minutes >= start:
            slot = name
    return slot


def _member_report_photos(cur, uid, per_member, since_date):
    """1人ぶんの直近の食事写真を新しい順に取り出す（写真が無い記録は飛ばす）。
    per_member が 0 なら期間内の写真をすべて返す（安全弁の上限まで）。"""
    limit = per_member if per_member else REPORT_PHOTO_HARD_CAP
    cur.execute(
        f"""SELECT date, payload FROM daily_meals
           WHERE user_id={PH} AND date>={PH} ORDER BY date DESC""",
        (uid, since_date),
    )
    rows = cur.fetchall()
    # その日に運動で相殺したB（写真の「この日の合計」に添える。オーナー指示 2026-10-15）
    try:
        cur.execute(f"SELECT date, ex_b_count FROM daily_exercise WHERE user_id={PH} AND date>={PH}",
                    (uid, since_date))
        ex_by_date = {d: float(v) for d, v in cur.fetchall() if isinstance(v, (int, float)) and v > 0}
    except Exception:
        ex_by_date = {}
    MEAL_KEYS = ("food", "breakfast", "lunch", "dinner", "snack")
    photos = []
    for dt, payload_str in rows:
        try:
            payload = json.loads(payload_str)
        except Exception:
            continue
        if not isinstance(payload, dict):
            continue
        # その日のB合計（写真の下に添えると「この食事でこの日はB何回か」が分かる）
        day_b = 0.0
        day_items = []
        for key in MEAL_KEYS:
            sec = payload.get(key)
            if not isinstance(sec, dict):
                continue
            for item in (sec.get("items") or []):
                if not isinstance(item, dict):
                    continue
                res = item.get("result")
                if isinstance(res, dict):
                    b = res.get("total_b_count")
                    if isinstance(b, (int, float)):
                        day_b += float(b)
                src = item.get("previewSrc")
                if isinstance(src, str) and src.startswith("data:image") and len(src) <= REPORT_PHOTO_MAX_CHARS:
                    res = res if isinstance(res, dict) else {}
                    day_items.append((src, res, _guess_meal_slot(item, res, dt, key)))
        for src, res, slot in day_items:
            thumb = _shrink_report_photo(src)
            if not thumb:
                continue
            foods = [f.get("name") for f in (res.get("foods") or [])
                     if isinstance(f, dict) and f.get("name")]
            photos.append({
                "date": dt,
                "src": thumb,
                "b_count": res.get("total_b_count"),
                "protein_g": res.get("total_protein_g"),
                "veg_g": res.get("total_veg_g"),
                "foods": "・".join(str(n) for n in foods[:4]),
                "day_b_count": round(day_b, 1),
                "day_ex_b": round(ex_by_date[dt], 1) if dt in ex_by_date else None,
                "meal_slot": slot,          # 「朝」「昼」「夕」「間食」（推測。分からなければ None）
            })
            if len(photos) >= limit:
                return photos
    return photos


def _member_report_days(cur, uid, since_date):
    """デイリーレポートの写真を「1日ごと」にまとめて見せるための、日ごとの要約（新しい順）。
    オーナー指示 2026-10-24：「1日ごとにB何回、食事記録何回、運動は何をしたかを視覚的に分かりやすく」。
      food_b     …その日の食事のB（_summarize_day_meals と同じ。お菓子・寿司の特別ルールも含む）
      ex_b       …運動で相殺したB（無ければ 0）
      net_b      …差し引き（アプリの「今日のB合計」と同じ考え方）
      meal_count …食事記録の回数（写真・文章・コピーご飯。_summarize_day_meals の件数）
      exercises  …運動の内容（["ウォーキング 30分", ...]。内容の分からない日は None）
      protein_g / veg_g …その日のタンパク質・野菜の合計（g。_summarize_day_meals と同じ数え方）
    明細（daily_meals）が残っている日だけ（5日ぶん）。読めなければ空のリスト（レポートは止めない）。"""
    try:
        cur.execute(f"SELECT date, payload FROM daily_meals WHERE user_id={PH} AND date>={PH}",
                    (uid, since_date))
        meal_rows = cur.fetchall()
        try:
            cur.execute(f"SELECT date, ex_b_count, detail FROM daily_exercise "
                        f"WHERE user_id={PH} AND date>={PH}", (uid, since_date))
            ex_rows = cur.fetchall()
        except Exception:
            try:
                cur.connection.rollback()
            except Exception:
                pass
            cur.execute(f"SELECT date, ex_b_count, NULL FROM daily_exercise "
                        f"WHERE user_id={PH} AND date>={PH}", (uid, since_date))
            ex_rows = cur.fetchall()
    except Exception as e:
        app.logger.warning("member report days skipped: %s", e)
        try:
            cur.connection.rollback()
        except Exception:
            pass
        return []
    ex = {}
    for d, b, detail in ex_rows:
        items = None
        if detail:
            try:
                items = [_exercise_label(it) for it in json.loads(detail) if isinstance(it, dict)]
            except Exception:
                items = None
        ex[str(d)[:10]] = (float(b) if isinstance(b, (int, float)) and b > 0 else 0.0, items)
    days = []
    for d, payload in meal_rows:
        summary = _summarize_day_meals(payload)
        if not summary:
            continue
        d = str(d)[:10]
        ex_b, items = ex.get(d, (0.0, None))
        food_b = float(summary.get("b_count") or 0)
        days.append({
            "date": d,
            "food_b": round(food_b, 2),
            "ex_b": round(ex_b, 2),
            "net_b": round(max(0.0, food_b - ex_b), 2),
            "meal_count": summary.get("meal_count") or 0,
            # その日のタンパク質・野菜の合計（オーナー指示 2026-12-05：日付の見出しにも出す）
            "protein_g": round(float(summary.get("protein_g") or 0)),
            "veg_g": round(float(summary.get("veg_g") or 0)),
            "exercises": items,
        })
    days.sort(key=lambda x: x["date"], reverse=True)
    return days


# レポートの推移グラフに載せる点の上限（毎日記録している人でも1年ぶん程度は描ける）
PROGRESS_MAX_POINTS = 400
# 「開始直後」と「いま」の食べ方を比べる期間（日）
PROGRESS_COMPARE_DAYS = 7


def _member_record_rate(cur, uid, days=PROGRESS_COMPARE_DAYS):
    """直近 days 日に、食事を1日平均何回記録しているか（オーナー指示 2026-10-18）。

    以前は「写真の枚数」（2026-10-10）だったが、オーナー指示で「食事記録の回数」に変えた：
    「大事なのはこまめに報告すること。間食・コピーご飯・文章での入力も含めて、写真の枚数ではなく
    食事記録の回数（1日平均何回）にして」。
    ・記録の回数＝action_log の記録操作（写真・文章・コピーご飯・B手入力）の件数。間食もそれぞれ1回
    ・割る日数＝期間内に1件でも記録した日（記録していない日を0回として数えない）
    ・深夜0〜3時は前日の晩
    action_log が読めなければ None（レポートは止めない）。"""
    today = datetime.datetime.now(JST).date()
    first = today - datetime.timedelta(days=days - 1)
    since = datetime.datetime.combine(first, datetime.time(4), tzinfo=JST).isoformat()
    ph = ",".join([PH] * len(_RECORD_ACTIONS))
    try:
        cur.execute(f"SELECT action, created_at FROM action_log WHERE user_id={PH} "
                    f"AND created_at>={PH} AND action IN ({ph})", (uid, since, *_RECORD_ACTIONS))
        rows = cur.fetchall()
    except Exception as e:
        app.logger.warning("member record rate skipped: %s", e)
        try:
            cur.connection.rollback()   # PostgreSQL：失敗したままだと同じ接続の後続の問い合わせが全部落ちる
        except Exception:
            pass
        return None
    per_day = {}
    by_kind = {}
    for action, ts in rows:
        ts = str(ts)
        try:
            d = datetime.date.fromisoformat(ts[:10])
            hour = int(ts[11:13])
        except ValueError:
            continue
        if hour < 4:
            d -= datetime.timedelta(days=1)
        if d < first:
            continue
        per_day[d] = per_day.get(d, 0) + 1
        by_kind[action] = by_kind.get(action, 0) + 1
    records = sum(per_day.values())
    return {
        "days": days,
        "record_days": len(per_day),
        "records": records,
        "records_per_day": round(records / len(per_day), 1) if per_day else None,
        # 内訳（写真・文章・コピーご飯・B手入力の回数）。レポートで「全部含めている」ことが分かるように
        "by_kind": {k: by_kind.get(k, 0) for k in _RECORD_ACTIONS},
    }


def _member_intake(cur, uid, days=PROGRESS_COMPARE_DAYS):
    """直近 days 日（昨日まで）のタンパク質・野菜の1日平均（オーナー指示 2026-10-15）。

    ・元データは daily_nutrition（1日ぶんの栄養サマリー。明細が消えた日も残る）
    ・今日は除く（レポートは朝8時に作るので、今日の分は朝食くらいしか入っていない）
    ・記録が ACHIEVER_MIN_MEALS 回未満の日は除く（1回だけの日は「記録できた量」でしかなく、
      平均が実際より小さく出る。「減量達成者の食事内容」と同じ考え方）
    読めなければ None（レポートは止めない）。"""
    today = datetime.datetime.now(JST).date()
    first = (today - datetime.timedelta(days=days)).isoformat()
    last = (today - datetime.timedelta(days=1)).isoformat()
    try:
        cur.execute(f"SELECT meal_count, protein_g, veg_g FROM daily_nutrition "
                    f"WHERE user_id={PH} AND date>={PH} AND date<={PH}", (uid, first, last))
        rows = cur.fetchall()
    except Exception as e:
        app.logger.warning("member intake skipped: %s", e)
        try:
            cur.connection.rollback()   # PostgreSQL：失敗したままだと同じ接続の後続の問い合わせが全部落ちる
        except Exception:
            pass
        return None
    used = [(p, v) for n, p, v in rows if (n or 0) >= ACHIEVER_MIN_MEALS]

    def _avg(vals):
        vals = [float(x) for x in vals if isinstance(x, (int, float))]
        return round(sum(vals) / len(vals)) if vals else None

    return {
        "days": days,
        "record_days": len(rows),
        "used_days": len(used),
        "min_meals": ACHIEVER_MIN_MEALS,
        "protein_g": _avg(p for p, _ in used),
        "veg_g": _avg(v for _, v in used),
    }


# 歩数だけで記録した歩行を分に直す目安（1分あたりの歩数）
EXERCISE_STEPS_PER_MIN = 100


def _member_exercise_minutes(cur, uid, days=PROGRESS_COMPARE_DAYS):
    """直近 days 日（昨日まで）の運動時間の1日平均（オーナー指示 2026-11-12：「運動（1日平均何分）」を大きく）。

    ・元データは daily_exercise.detail（アプリが送る運動の内容：種類・分・歩数・階）
    ・分＝記録した分。歩数だけの歩行は 100歩＝1分の目安で分に直す。階段（階数だけ）は数えない
    ・時間の無い記録（対面トレーニングなど）は分に入れず、回数を sessions で返す
    ・運動のBはあるのに内容が無い日（導入前・他の端末）は unknown_days で返す（分には入れない）
    ・1日平均は「何も運動しなかった日」も0分として days 日で割る
    読めなければ None（レポートは止めない）。"""
    today = datetime.datetime.now(JST).date()
    first = (today - datetime.timedelta(days=days)).isoformat()
    last = (today - datetime.timedelta(days=1)).isoformat()
    try:
        cur.execute(f"SELECT date, ex_b_count, detail FROM daily_exercise "
                    f"WHERE user_id={PH} AND date>={PH} AND date<={PH}", (uid, first, last))
        rows = cur.fetchall()
    except Exception as e:
        app.logger.warning("member exercise minutes skipped: %s", e)
        try:
            cur.connection.rollback()
        except Exception:
            pass
        return None
    total = 0
    ex_days = unknown = sessions = 0
    for _d, b, detail in rows:
        items = None
        if detail:
            try:
                items = [it for it in json.loads(detail) if isinstance(it, dict)]
            except (TypeError, ValueError):
                items = None
        if items is None:
            if isinstance(b, (int, float)) and b > 0:
                unknown += 1
            continue
        day_min = 0
        for it in items:
            if isinstance(it.get("min"), (int, float)) and it["min"] > 0:
                day_min += it["min"]
            elif isinstance(it.get("steps"), (int, float)) and it["steps"] > 0:
                day_min += it["steps"] / EXERCISE_STEPS_PER_MIN
            elif not it.get("floors"):
                sessions += 1
        if items:
            ex_days += 1
        total += day_min
    return {
        "days": days,
        "minutes_per_day": round(total / days) if days else 0,
        "total_min": round(total),
        "exercise_days": ex_days,
        "unknown_days": unknown,
        "sessions": sessions,
    }


def _member_progress(cur, uid):
    """会員の「始めたとき → いま」を返す（デイリーレポートのピックアップ用）。

    オーナー指示 2026-09-30：ピックアップされた会員が、開始前と比べて
    いまどういう状態なのか、その推移が分かるようにする。
    「開始」は最初に体重を記録した日（アプリに開始日の概念は無いため）。
      ・体重：開始時 → 現在、変化量と変化率、全期間の記録（グラフ用）
      ・食べ方：開始直後7日の平均Bカウント → 直近7日の平均Bカウント、全期間の日別B（グラフ用）
    体重の記録が1件も無ければ None。"""
    cur.execute(f"SELECT date, weight FROM daily_weight WHERE user_id={PH} AND weight>0 "
                f"ORDER BY date", (uid,))
    weights = [(str(d)[:10], float(w)) for d, w in cur.fetchall()]
    if not weights:
        return None
    start_date, start_w = weights[0]
    latest_date, latest_w = weights[-1]

    cur.execute(f"SELECT date, b_count FROM daily_b_count WHERE user_id={PH} AND date>={PH} "
                f"ORDER BY date", (uid, start_date))
    b_daily = [(str(d)[:10], float(b)) for d, b in cur.fetchall() if b is not None]

    def _avg_between(first, last):
        vals = [b for d, b in b_daily if first <= d <= last]
        return round(sum(vals) / len(vals), 1) if vals else None

    try:
        sd = datetime.date.fromisoformat(start_date)
        ld = datetime.date.fromisoformat(latest_date)
    except ValueError:
        return None
    today = datetime.datetime.now(JST).date()
    first_end = (sd + datetime.timedelta(days=PROGRESS_COMPARE_DAYS - 1)).isoformat()
    recent_start = (today - datetime.timedelta(days=PROGRESS_COMPARE_DAYS - 1)).isoformat()

    change = round(latest_w - start_w, 1)
    return {
        "start_date": start_date,
        "start_weight": round(start_w, 1),
        "latest_date": latest_date,
        "latest_weight": round(latest_w, 1),
        "total_change_kg": change,
        "total_change_pct": round(change / start_w * 100, 1) if start_w else None,
        "days_since_start": (ld - sd).days,
        "weight_records": len(weights),
        # 開始直後と直近で期間が重なる（始めたばかりの人）なら、比較は出さない
        "b_first_week_avg": _avg_between(start_date, first_end) if first_end < recent_start else None,
        "b_last_week_avg": _avg_between(recent_start, today.isoformat()),
        "weights": weights[-PROGRESS_MAX_POINTS:],
        "b_daily": b_daily[-PROGRESS_MAX_POINTS:],
    }


@app.route("/api/admin/report-photos")
@_admin_required
def admin_report_photos():
    """【管理者専用】デイリーレポート用に、減量が順調な会員と進んでいない会員の
    実際の食事写真を返す（1人ぶんは期間内の全部。オーナー指示 2026-09-23）。

    ※このAPIは管理画面・レポート専用。会員向けアプリ(index.html)からは決して呼ばない。
      他の会員の食事写真が含まれるため、認証なしでは 404 を返す（_admin_required）。
    ※2週間以上まったく記録がない会員は対象から外す（オーナー方針 2026-09-09）。
    ※順調な会員は、しばらく載っていない人から順に入れ替える（オーナー指示 2026-10-07）。
    ※進んでいない会員は、開始時からの通算で減っていない人から毎日ランダムに選ぶ（オーナー指示 2026-11-17）。"""
    try:
        per_group = min(5, max(1, int(request.args.get("members", REPORT_PHOTO_MEMBERS))))
    except (TypeError, ValueError):
        per_group = REPORT_PHOTO_MEMBERS
    # photos=0（既定）なら枚数制限なし。数を渡されたときだけその枚数に絞る。
    try:
        per_member = max(0, min(REPORT_PHOTO_HARD_CAP,
                                int(request.args.get("photos", REPORT_PHOTO_PER_MEMBER))))
    except (TypeError, ValueError):
        per_member = REPORT_PHOTO_PER_MEMBER

    members = _active_members(_collect_cut_member_stats())
    # 開始時からの通算の体重変化で、順調／停滞に分ける（オーナー指示 2026-11-17。以前は直近30日）
    totals = _total_weight_changes([m["uid"] for m in members])
    with_change = []
    for mem in members:
        if mem["uid"] in totals:
            with_change.append(dict(mem, total_change_kg=totals[mem["uid"]]))
    good_pool = sorted([m for m in with_change if m["total_change_kg"] <= REPORT_PHOTO_GOOD_MAX],
                       key=lambda m: m["total_change_kg"])
    bad_pool  = sorted([m for m in with_change if m["total_change_kg"] >= REPORT_PHOTO_BAD_MIN],
                       key=lambda m: -m["total_change_kg"])

    since_date = (datetime.datetime.now(JST) - datetime.timedelta(days=REPORT_PHOTO_DAYS)).strftime("%Y-%m-%d")

    # 毎日入れ替える（しばらく載っていない人から順に）。同じ日の再送では顔ぶれを変えない。
    today = datetime.datetime.now(JST).strftime("%Y-%m-%d")
    history = _load_json_setting(REPORT_PHOTO_HISTORY_KEY, {})
    pick_key = REPORT_PHOTO_PICK_KEY.format(date=today)
    today_pick = _load_json_setting(pick_key, {})
    good_pool = _rotation_order(good_pool, history.get("good") or {}, today, "good",
                                today_pick.get("good") or [])
    # 進んでいない会員は毎日ランダムに（オーナー指示 2026-11-17）
    bad_pool  = _random_order(bad_pool, today, "bad", today_pick.get("bad") or [])
    chosen = {"good": [], "bad": []}

    conn = _get_conn()
    try:
        cur = conn.cursor()

        def _pick(pool, group):
            """写真が実際にある会員だけを、ローテーション順に必要人数ぶん選ぶ。"""
            picked = []
            for mem in pool:
                if len(picked) >= per_group:
                    break
                photos = _member_report_photos(cur, mem["uid"], per_member, since_date)
                if not photos:
                    continue
                chosen[group].append(mem["uid"])
                # カードの数字は開始時からの通算（オーナー指示 2026-11-17：「1週間の結果ではなく通算の結果で」）
                total_days, avg_b_total = _member_total_stats(cur, mem["uid"])
                picked.append({
                    "name": (mem.get("name") or "").strip()[:12] or f"会員{mem['uid'][:4]}",
                    "user_id_short": mem["user_id_short"],
                    "change_30d_kg": mem["change_30d_kg"],
                    "total_change_kg": mem["total_change_kg"],
                    "total_days": total_days,
                    "avg_b_total": avg_b_total,
                    "avg_b_7d": mem.get("avg_b_7d"),
                    # 運動で相殺したBの1日平均（avg_b_7d は相殺後の値。オーナー指示 2026-10-15）
                    "ex_b_7d": mem.get("ex_b_7d") or 0.0,
                    "b_target": mem.get("b_target"),
                    "latest_weight_kg": mem.get("latest_weight_kg"),
                    "photos": photos,
                    # 開始時 → いま の推移（オーナー指示 2026-09-30）
                    "progress": _member_progress(cur, mem["uid"]),
                    # 1日ごとの B・記録の回数・運動の内容（オーナー指示 2026-10-24）
                    "days": _member_report_days(cur, mem["uid"], since_date),
                    # 食事の記録の回数・タンパク質と野菜・運動時間の1日平均は、開始時からの通算（2026-11-17）。
                    # 記録・栄養・運動の数え方そのものは今までどおり（期間だけ通算に広げた）
                    "record_rate": _member_record_rate(cur, mem["uid"], days=total_days),
                    "intake": _member_intake(cur, mem["uid"], days=max(1, total_days - 1)),
                    "exercise": _member_exercise_minutes(cur, mem["uid"], days=max(1, total_days - 1)),
                })
            return picked

        good = _pick(good_pool, "good")
        bad  = _pick(bad_pool, "bad")
    finally:
        conn.close()

    # 載せた人と日付を記録する（次の日以降、この人たちは後回しになる）
    if chosen["good"] or chosen["bad"]:
        for group in ("good", "bad"):
            hist = history.setdefault(group, {})
            for uid in chosen[group]:
                hist[uid] = today
        _save_json_setting(REPORT_PHOTO_HISTORY_KEY, history)
        _save_json_setting(pick_key, chosen)

    return jsonify({
        "good": good,
        "bad": bad,
        "photo_days": REPORT_PHOTO_DAYS,
        "good_threshold_kg": REPORT_PHOTO_GOOD_MAX,
        "bad_threshold_kg": REPORT_PHOTO_BAD_MIN,
    })


@app.route("/api/admin/attention-flags")
@_admin_required
def admin_attention_flags():
    """【管理者専用】要注意メンバーを種類別に分けて返す。
    ・記録漏れ疑い：ちゃんと記録しているのにBカウントが目標を大きく下回り、体重が減っていない人。
      → 「食べ過ぎ」ではなく「記録できていない食事がある」可能性が高く、声かけの中身が逆になるため分ける。
    ・長期離脱：14日以上まったく記録がない人。
    ※このAPIは管理画面専用。会員向けアプリ(index.html)からは決して呼ばない。"""
    members = _collect_cut_member_stats()

    under_recording = []
    long_absent = []
    for mem in members:
        days_since = mem.get("days_since")
        if days_since is not None and days_since >= 14:
            long_absent.append({k: v for k, v in mem.items() if k != "uid"} | {"user_id": mem["uid"]})
            continue
        avg_b   = mem.get("avg_b_7d")
        target  = mem.get("b_target") or 5
        change  = mem.get("change_30d_kg")
        rec_days = mem.get("recorded_days_7d") or 0
        # 「記録している(直近7日で3日以上)」かつ「Bが目標の6割未満」かつ「体重が減っていない」
        if (rec_days >= 3 and avg_b is not None and avg_b < target * 0.6
                and change is not None and change >= 0):
            row = {k: v for k, v in mem.items() if k != "uid"} | {"user_id": mem["uid"]}
            meals = mem.get("avg_meals_per_day_7d")
            # 1日の記録件数が2件未満なら、記録漏れの確度が高い
            row["confidence"] = "high" if (meals is not None and meals < 2) else "medium"
            under_recording.append(row)

    under_recording.sort(key=lambda x: (-(x.get("change_30d_kg") or 0)))
    long_absent.sort(key=lambda x: -(x.get("days_since") or 0))
    return jsonify({
        "under_recording": under_recording,
        "long_absent": long_absent,
        "total_cut_members": len(members),
    })


# ── 「減量できた人は何を食べていたか」の集計（オーナー依頼 2026-09-29） ─────────
# 目的：2kg以上減量できた会員の平均Bカウント・タンパク質・野菜を知り、
#       これから減量する会員への目安にする。
# 【最重要】1日1枚しか写真を出していない日を混ぜない。
#   記録が1件だけの日は「その日食べた量」ではなく「記録できた量」でしかなく、
#   Bも野菜もタンパク質も実際よりはるかに小さく出る。平均が引っ張られるため、
#   既定では「1日に2件以上記録した日」だけを使う（min_meals）。
# 平均の取り方も「1人1票」にする（記録が多い人ほど平均を支配するのを防ぐため、
#   まず会員ごとの平均を出し、それを会員間で平均する）。
ACHIEVER_MIN_LOSS_KG = 2.0    # 「減量達成者」とみなす減量幅（初回記録 − 最新記録）
ACHIEVER_MIN_MEALS   = 2      # 集計に採用する日の最低記録件数

_nutrition_backfilled = False


def _ensure_nutrition_backfilled():
    """daily_nutrition をまだ埋めていなければ1回だけ補完する。
    起動時ではなく管理画面から呼ばれたときに実行し、アプリの起動を遅くしない。"""
    global _nutrition_backfilled
    if _nutrition_backfilled:
        return
    _nutrition_backfilled = True
    backfill_daily_nutrition()


def _avg_or_none(vals, nd=1):
    vals = [v for v in vals if isinstance(v, (int, float))]
    return round(sum(vals) / len(vals), nd) if vals else None


def collect_achiever_nutrition(min_loss=ACHIEVER_MIN_LOSS_KG, min_meals=ACHIEVER_MIN_MEALS):
    """減量達成者と、それ以外の会員の「1日あたりの食事内容」を比べて返す。

    ・達成者＝体重が min_loss kg以上減った人（初回記録 − 最新記録。体重が2回以上ある人だけ）
    ・集計に使う日＝その日に min_meals 件以上の食事を記録した日だけ
    ・平均＝会員ごとの平均を出してから、会員間で平均する（1人1票）
    """
    conn = _get_conn()
    try:
        cur = conn.cursor()
        cur.execute("SELECT user_id, date, weight FROM daily_weight ORDER BY user_id, date")
        w_rows = cur.fetchall()
        cur.execute(
            f"SELECT user_id, date, meal_count, protein_g, veg_g, fruit_g FROM daily_nutrition "
            f"WHERE meal_count >= {PH}", (min_meals,))
        n_rows = cur.fetchall()
        cur.execute("SELECT user_id, date, b_count FROM daily_b_count")
        b_rows = cur.fetchall()
        cur.execute("SELECT user_id, display_name FROM user_profile")
        names = {r[0]: r[1] for r in cur.fetchall()}
    finally:
        conn.close()

    # 体重の変化（初回 − 最新）。1回しか測っていない人は判定できないので除く。
    w_by_uid = {}
    for uid, dt, w in w_rows:
        w_by_uid.setdefault(uid, []).append((dt, float(w)))
    loss_by_uid = {uid: rows[0][1] - rows[-1][1]
                   for uid, rows in w_by_uid.items() if len(rows) >= 2}

    b_by_key = {(r[0], r[1]): float(r[2]) for r in b_rows if r[2] is not None}

    # 会員ごとに「採用した日」を集める
    per_user = {}
    all_dates = []
    for uid, dt, meals, protein, veg, fruit in n_rows:
        all_dates.append(dt)
        d = per_user.setdefault(uid, {"days": 0, "meals": [], "protein": [], "veg": [],
                                      "fruit": [], "b": []})
        d["days"] += 1
        d["meals"].append(meals)
        d["protein"].append(protein)
        d["veg"].append(veg)
        d["fruit"].append(fruit)
        b = b_by_key.get((uid, dt))
        if b is not None:
            d["b"].append(b)

    def _member_row(uid, d):
        return {
            "name": (names.get(uid) or "").strip() or f"匿名（{uid[:8]}…）",
            "loss_kg": round(loss_by_uid.get(uid, 0.0), 1),
            "days": d["days"],
            "avg_b": _avg_or_none(d["b"], 2),
            "avg_protein_g": _avg_or_none(d["protein"]),
            "avg_veg_g": _avg_or_none(d["veg"]),
            "avg_fruit_g": _avg_or_none(d["fruit"]),
            "avg_meals_per_day": _avg_or_none(d["meals"]),
        }

    achievers, others = [], []
    for uid, d in per_user.items():
        if uid not in loss_by_uid or not d["days"]:
            continue   # 体重の変化が分からない人は、どちらの群にも入れない
        (achievers if loss_by_uid[uid] >= min_loss else others).append(_member_row(uid, d))

    def _group(rows):
        return {
            "members": len(rows),
            "days": sum(r["days"] for r in rows),
            "avg_loss_kg": _avg_or_none([r["loss_kg"] for r in rows]),
            "avg_b": _avg_or_none([r["avg_b"] for r in rows], 2),
            "avg_protein_g": _avg_or_none([r["avg_protein_g"] for r in rows]),
            "avg_veg_g": _avg_or_none([r["avg_veg_g"] for r in rows]),
            "avg_fruit_g": _avg_or_none([r["avg_fruit_g"] for r in rows]),
            "avg_meals_per_day": _avg_or_none([r["avg_meals_per_day"] for r in rows]),
        }

    achievers.sort(key=lambda r: -r["loss_kg"])
    others.sort(key=lambda r: -r["loss_kg"])
    return {
        "min_loss_kg": min_loss,
        "min_meals": min_meals,
        "achievers": _group(achievers),
        "others": _group(others),
        "achiever_members": achievers,
        # 何日ぶんのデータで出した数字かを必ず添える（少ない日数の平均を鵜呑みにしないため）
        "data_range": {
            "first": min(all_dates) if all_dates else None,
            "last":  max(all_dates) if all_dates else None,
            "dates": len(set(all_dates)),
        },
        "meals_retain_days": MEALS_RETAIN_DAYS,
    }


@app.route("/api/admin/achiever-nutrition")
@_admin_required
def admin_achiever_nutrition():
    """【管理者専用】2kg以上減量できた人の平均Bカウント・タンパク質・野菜を返す。
    ※1日1件しか記録が無い日は既定で集計から外す（min_meals=2）。"""
    def _num(name, default, lo, hi):
        try:
            v = float(request.args.get(name, default))
        except (TypeError, ValueError):
            return default
        return min(hi, max(lo, v))

    _ensure_nutrition_backfilled()
    return jsonify(collect_achiever_nutrition(
        min_loss=_num("min_loss", ACHIEVER_MIN_LOSS_KG, 0.0, 50.0),
        min_meals=int(_num("min_meals", ACHIEVER_MIN_MEALS, 1, 10)),
    ))


def _get_or_generate_coach_advice():
    """減量コーチの「今日の提案」を返す（当日キャッシュ優先・無ければAIで生成して保存）。
    メールレポート（GitHub Actions版・アプリ内テスト送信版）とAPIの両方から使う。
    戻り値：(advice, cached, members) ／ 生成失敗時は例外を送出する。"""
    today = datetime.datetime.now(JST).strftime("%Y-%m-%d")
    cache_key = f"coach-advice-{today}"
    cached = _get_setting(cache_key, "")
    if cached:
        return cached, True, None

    client = get_client()
    if client is None:
        raise _CoachNoApiKey()

    # 2週間以上まったく記録がない会員は対象から外す（オーナー方針 2026-09-09）。
    members = _active_members(_collect_cut_member_stats())
    if not members:
        return "", False, 0

    # AIへ渡す本文には user_id（内部ID）を含めない
    safe = [{k: v for k, v in m.items() if k != "uid"} for m in members]
    user_text = (f"今日の日付：{today}\n減量希望メンバー：{len(members)}名\n"
                 f"データ：\n{json.dumps(safe, ensure_ascii=False)}")
    advice = _call_coach_ai(client, user_text)
    if advice:
        try:
            _set_setting(cache_key, advice)
        except Exception:
            pass
    return advice, False, len(members)


# ── 毎朝の「Claude Code に頼める改善案」──────────────────────────
# オーナー指示 2026-08：毎朝のレポートを見て、アプリをどう直せるかを毎朝提案してほしい。
# 手間をかけずに実行できるよう、提案は「そのままコピペできる依頼文」の形で出す。
#
# AIが実在しない機能を提案しないよう、アプリの現状を下記にまとめてプロンプトへ渡す。
APP_CAPABILITIES = """【アプリの現状（2026-08時点）】
- 会員側：写真/文章での食事解析（Bカウント・タンパク質・野菜を推定）、Bの手動追加、コピーご飯、
  体重記録、ひとこと日記（50字）、運動記録（種目＋時間、ダイヤル入力）、履歴（グラフ＋日別リスト）、
  進捗タブ（3項目の達成率の平均点＋キャラのダンス）、アプリ内お知らせ、修正希望フォーム、
  オーナーからの個別メッセージ受信、iPhoneショートカット連携。
- 管理側（ダッシュボード /reall-kanri）：全体KPI、日別推移、会員一覧、体重インサイト、
  注目メンバー（痩せた3人/痩せていない3人＋食事写真）、機能別利用状況、要望一覧、
  個別の声かけメッセージ（AI下書き→承認送信／会員を指名して送信）。
- 自動化：毎週月曜8時の週次レポートメール（2026-12-27 までは毎朝）、1日1回のバックアップメール。
- 技術：Flask（app.py）＋1ファイルのフロント（templates/index.html）、PostgreSQL、Renderで自動デプロイ。
  変更は Claude Code に日本語で頼めば、実装→テスト→PR→マージまで自動で進む。"""

DEV_PROPOSAL_PROMPT = """あなたはABダイエットアプリの開発パートナー（Claude Code）です。
読み手はジムのオーナー（非エンジニア）で、毎朝のレポートメールとして届きます。

【ミッション】その日の会員データを見て、「アプリをこう直せば会員の減量が進む」という
改善案を3つ提案する。オーナーは提案文をそのままコピーして私（Claude Code）に貼るだけで
実装が始まる。だから提案は必ず「実装できる具体的な変更」にすること。

""" + APP_CAPABILITIES + """

【最優先テーマ（オーナー方針 2026-09-09）】
いまは「栄養計算の精度を上げること」の優先度がいちばん高い。
Bカウント・カロリー・タンパク質／野菜量の判定がより正確になる改善、
記録の抜け（記録漏れ）が減る改善を軸に考えること。
- 【禁止】離脱者・休眠会員の呼び戻しを狙った提案（復帰キャンペーン、再開うながし通知、
  カムバック企画、安否確認の仕組み）は書かない。取り戻すのが難しく、優先度が低いと判断済み。
- 渡される会員データは「直近14日以内に記録がある会員」だけ。離脱者は含まれていない。

【提案の条件】
- 3つとも、いま出ているデータの課題に直接効くものにする（データ根拠を必ず示す）。
- 「運用でがんばる」ではなく「アプリの機能・画面・文言をどう変えるか」を提案する。
- 1つは必ず「小さくてすぐ終わる改善」にする（文言・表示・通知の調整など）。
- すでにある機能の焼き直しを提案しない（上の現状リストにある機能は作らない）。
- 会員に不利益・不快感を与える変更（通知の連投、体重の晒し、煽り文言）は提案しない。
- effort は "小"（30分以内）/"中"（半日）/"大"（1日以上）のいずれか。

【出力形式】必ず次のJSONだけを出力する（前置き・説明・コードブロックは一切書かない）：
{"proposals":[{"title":"（15字以内の見出し）","why":"（データ根拠と狙い。60〜100字）",
"effort":"小","prompt":"（Claude Codeにそのまま貼れる依頼文。日本語1〜3文。何をどう変えるかを具体的に）"}]}
必ず3件出力すること。"""


def _get_or_generate_dev_proposals():
    """「Claude Code に頼める改善案」を返す（当日キャッシュ優先・無ければAIで生成）。
    戻り値：(proposals(list), cached(bool))／生成失敗時は例外を送出する。"""
    today = datetime.datetime.now(JST).strftime("%Y-%m-%d")
    cache_key = f"dev-proposals-{today}"
    cached_raw = _get_setting(cache_key, "")
    if cached_raw:
        try:
            return json.loads(cached_raw), True
        except Exception:
            pass   # 壊れていたら作り直す

    client = get_client()
    if client is None:
        raise _CoachNoApiKey()

    # 離脱者は改善案の材料にしない（呼び戻し施策を提案させないため）
    members = _active_members(_collect_cut_member_stats())
    safe = [{k: v for k, v in m.items() if k != "uid"} for m in members]
    try:
        usage = _collect_feature_usage()
    except Exception as e:
        print(f"[DEV-PROPOSAL] feature usage skipped: {type(e).__name__}: {e}")
        usage = {}

    user_text = (
        f"今日の日付：{today}\n"
        f"減量希望メンバー：{len(members)}名\n"
        f"会員データ：\n{json.dumps(safe, ensure_ascii=False)}\n\n"
        f"機能別の利用状況（直近30日）：\n{json.dumps(usage, ensure_ascii=False)}"
    )

    response = client.messages.create(
        model="claude-sonnet-4-6",
        max_tokens=2000,
        timeout=90.0,
        system=[{"type": "text", "text": DEV_PROPOSAL_PROMPT}],
        messages=[{"role": "user", "content": [{"type": "text", "text": user_text}]}],
    )
    raw = "".join(
        b.text for b in (getattr(response, "content", []) or [])
        if getattr(b, "type", "") == "text"
    ).strip()
    match = re.search(r"\{.*\}", raw, re.S)
    if not match:
        raise ValueError("AIの応答からJSONを取得できませんでした")

    proposals = []
    for item in (json.loads(match.group(0)).get("proposals") or []):
        title  = str(item.get("title") or "").strip()
        prompt = str(item.get("prompt") or "").strip()
        if not title or not prompt:
            continue
        proposals.append({
            "title":  title[:40],
            "why":    str(item.get("why") or "").strip()[:200],
            "effort": str(item.get("effort") or "").strip()[:4] or "中",
            "prompt": prompt[:400],
        })
    proposals = proposals[:3]
    if proposals:
        try:
            _set_setting(cache_key, json.dumps(proposals, ensure_ascii=False))
        except Exception:
            pass
    return proposals, False


@app.route("/api/admin/dev-proposals")
@_admin_required
def admin_dev_proposals():
    """デイリーレポート用：今日のデータを踏まえた「Claude Codeに頼める改善案」を返す。
    同じ日は結果をキャッシュして返す（テスト送信と朝の本送信で二重にAIを呼ばない）。"""
    try:
        proposals, cached = _get_or_generate_dev_proposals()
    except _CoachNoApiKey:
        return jsonify({"error": "APIキーが設定されていません"}), 503
    except Exception as e:
        print(f"[DEV-PROPOSAL][ERROR] {type(e).__name__}: {e}")
        return jsonify({"error": "改善案の生成に失敗しました。次回のレポートで再試行します。"}), 502
    return jsonify({"date": datetime.datetime.now(JST).strftime("%Y-%m-%d"),
                    "proposals": proposals, "cached": cached})


# ── 毎朝の「収益を改善するために何をすべきか」（オーナー指示 2026-10-24） ─────────
# デイリーレポートのいちばん下に、毎日1〜3つ。提案ごとに「このチャット（Claude Code）に
# そのまま貼れる依頼文」を付ける。以前の「Claude Code に頼める改善案」は質が低く外したので、
#  ・AIに渡すのは収益に直結する数字（有料会員・利用状況・AI費用）だけ（会員の名前・IDは渡さない）
#  ・提案ごとに根拠の数字と見込み効果（円）を必ず書かせる／良い提案が無い日は1件でよい
#  ・直近に出した提案の見出しを渡して、同じ提案を繰り返させない
REVENUE_PROPOSAL_PROMPT = """あなたはABダイエットアプリ（リオールジムの会員向け）の事業パートナーです。
読み手はジムのオーナー（非エンジニア）で、毎週月曜の朝に届く週次レポートのメールのいちばん下で読みます。

【ミッション】渡された数字を見て、「アプリの収益を増やすために、今週なにをすべきか」を1〜3つ提案する。
収益＝有料会員の数 × 月額 − AIの費用。だから効くのは
 ①有料プランに申し込む人を増やす ②有料会員に使い続けてもらう（解約を減らす） ③AIの費用を下げる
のどれか。オーナーは提案に付いた依頼文を Claude Code（開発担当のAI）にそのまま貼れば、
アプリの改修や会員向けの文面づくりが始まる。

【料金と方針（オーナーが決めたこと。これを覆す提案はしない）】
- 月額1,100円（税込・Stripe）で有料化する準備はできているが、**開始は延期中（開始日は未定）**。いまは誰にも課金していない。
  開始日はオーナーが決める。開始日を決めること・有料化を急ぐことを提案しない。
- 有料化したときの決まり：既存の会員に無料期間は無い。初めて使う人だけ7日間無料。
- 無料期間はカード登録を求めない（勝手に課金しない）。合言葉（会員限定）はそのまま残す。
- AIの費用は写真1枚の解析ごとにかかる（だから食事は1枚にまとめて撮ってもらっている）。

""" + APP_CAPABILITIES + """
- 追加済み（2026-10）：有料プランの申し込み画面（特定商取引法の表示つき）、こまめ記録ポイント（10ptで特別メッセージ）、
  食事アルバム（履歴から写真を見返せる）、週次レポート（2026-12-27 に毎日→毎週）。

【提案の条件】
- 必ず渡された数字を根拠にする（why に具体的な数字を入れる）。数字に無いことを決めつけない。
- effect には見込み効果を「月 +◯円」か「月 −◯円の費用削減」の形で、前提（例：有料会員が+3人）と一緒に書く。
- 今日〜今週中に着手できる具体的な行動にする（「検討する」「強化する」だけの抽象論は書かない）。
- kind は "アプリ"（アプリの画面・機能・文言を変える）か "運営"（ジムでの声かけ・案内文づくりなど）。
- prompt は Claude Code にそのまま貼れる日本語の依頼文（1〜3文）。運営の提案でも、案内文の下書きや
  掲示物づくりなど Claude Code に頼めることを書く。
- 良い提案が無い日は1件でよい。数合わせで弱い提案を足さない。
- 直近に出した提案（下に見出しを渡す）と同じ内容は出さない。
- 会員の目的は「減量希望者」「体重維持の人」「増量希望者」と書く。「カット中」「cut」「バルク」などの内部の言葉は使わない
  （オーナーに通じない）。weight_loss_goal_members_active は「減量希望者（直近14日に記録がある人）」の人数。

【禁止】
- 離脱者・休眠会員の呼び戻し（復帰キャンペーン、再開うながし通知、安否確認）。取り戻すのが難しく優先度が低いと判断済み。
- 解約しにくくする仕組み、無断の課金・自動更新の隠蔽、誇大な減量効果の表示、会員の健康データの販売・外部提供。
- 会員に不快感を与えるもの（通知の連投、体重の晒し、煽り文言）。

【出力形式】必ず次のJSONだけを出力する（前置き・説明・コードブロックは書かない）：
{"proposals":[{"title":"（20字以内の見出し）","why":"（根拠の数字と狙い。60〜120字）",
"effect":"（見込み効果と前提。40字以内）","kind":"アプリ","prompt":"（Claude Codeにそのまま貼れる依頼文）"}]}"""

REVENUE_PROPOSAL_HISTORY_DAYS = 14
# 思考（adaptive thinking）に使う分も含めた出力の上限。8000では考えている途中で上限に達し、
# 提案のJSONが空・途中切れになることがあった（2026-10-25 のレポートで欄が空になった）。
REVENUE_PROPOSAL_MAX_TOKENS = 16000
REVENUE_PROPOSAL_ERROR_KEY = "revenue-proposals-last-error"
REVENUE_PROPOSAL_MODELS = ("claude-opus-5", ANALYSIS_MODEL)   # 1日1回だけなので精度重視。使えなければ次へ


def _collect_revenue_metrics():
    """収益の提案に使う数字（集計値だけ。会員の名前・IDは含めない）。読めない項目は飛ばす。"""
    now = datetime.datetime.now(JST)
    today = now.date()
    d7 = (today - datetime.timedelta(days=7)).isoformat()
    d30 = (today - datetime.timedelta(days=30)).isoformat()
    m = {
        "today": today.isoformat(),
        "plan": {"price_jpy": BILLING_PRICE_JPY, "start_date": BILLING_START, "trial_days": BILLING_TRIAL_DAYS,
                 "stripe_ready": _billing_configured(), "charging_started": _billing_active(),
                 "preorder_open": _billing_preorder_open()},
        "ai_cost_per_analysis_jpy": COST_PER_ANALYSIS_JPY,
    }
    conn = _get_conn()
    try:
        cur = conn.cursor()

        def _q(key, sql, params=()):
            try:
                cur.execute(sql, params)
                return cur.fetchall()
            except Exception as e:
                app.logger.warning("revenue metric %s skipped: %s", key, e)
                try:
                    cur.connection.rollback()
                except Exception:
                    pass
                return None

        rows = _q("members", "SELECT COUNT(*) FROM user_profile")
        if rows:
            m["registered_members"] = int(rows[0][0] or 0)
        acts = ",".join([PH] * len(_RECORD_ACTIONS))
        for key, since in (("active_members_7d", d7), ("active_members_30d", d30)):
            rows = _q(key, f"SELECT COUNT(DISTINCT user_id) FROM action_log WHERE created_at>={PH} "
                           f"AND action IN ({acts})", (since, *_RECORD_ACTIONS))
            if rows:
                m[key] = int(rows[0][0] or 0)
        rows = _q("new_members", f"SELECT user_id, MIN(created_at) FROM action_log WHERE action IN ({acts}) "
                                 f"GROUP BY user_id", tuple(_RECORD_ACTIONS))
        if rows is not None:
            firsts = [str(r[1])[:10] for r in rows if r[1]]
            m["new_members_7d"] = sum(1 for f in firsts if f >= d7)
            m["new_members_30d"] = sum(1 for f in firsts if f >= d30)
        rows = _q("analyses", f"SELECT COUNT(*) FROM usage_log WHERE created_at>={PH}", (d30 + "T00:00:00",))
        if rows:
            n = int(rows[0][0] or 0)
            m["analyses_30d"] = n
            m["ai_cost_30d_jpy_estimate"] = round(n * COST_PER_ANALYSIS_JPY)
        rows = _q("billing", "SELECT status, cancel_at_period_end FROM billing_accounts "
                             "WHERE subscription_id IS NOT NULL")
        if rows is not None:
            paying = sum(1 for s, _ in rows if s in BILLING_OK_STATUSES)
            m["subscriptions"] = {
                "paying": paying,
                "trialing": sum(1 for s, _ in rows if s == "trialing"),
                "past_due": sum(1 for s, _ in rows if s == "past_due"),
                "will_cancel": sum(1 for s, c in rows if s in BILLING_OK_STATUSES and c),
                "canceled": sum(1 for s, _ in rows if s in ("canceled", "unpaid", "incomplete_expired")),
                "monthly_revenue_jpy": paying * BILLING_PRICE_JPY,
            }
    finally:
        conn.close()
    try:
        members = _active_members(_collect_cut_member_stats())
        changes = [x["change_30d_kg"] for x in members if isinstance(x.get("change_30d_kg"), (int, float))]
        # キー名は日本語の呼び名に合わせる（cut のままだと AI が「カット中」と書いた。オーナー指摘 2026-11-08）
        m["weight_loss_goal_members_active"] = len(members)
        m["weight_loss_goal_members_losing_30d"] = sum(1 for c in changes if c < 0)
    except Exception as e:
        app.logger.warning("revenue metric cut members skipped: %s", e)
    try:
        mp = _mame_points_stats((today - datetime.timedelta(days=1)).isoformat())
        if mp:
            # 上位5人（top）は名前つきなのでAIには渡さない（会員の名前・IDは渡さない約束）
            m["mame_points"] = {k: v for k, v in mp.items() if k not in ("trend", "top")}
    except Exception as e:
        app.logger.warning("revenue metric mame points skipped: %s", e)
    try:
        m["feature_usage_30d"] = _collect_feature_usage()
    except Exception as e:
        app.logger.warning("revenue metric feature usage skipped: %s", e)
    return m


def _recent_revenue_titles(today, days=REVENUE_PROPOSAL_HISTORY_DAYS):
    """直近 days 日に出した提案の見出し（同じ提案を繰り返さないためにAIへ渡す）。"""
    titles = []
    for i in range(1, days + 1):
        d = (today - datetime.timedelta(days=i)).isoformat()
        try:
            for p in json.loads(_get_setting(f"revenue-proposals-{d}", "") or "[]"):
                if isinstance(p, dict) and p.get("title"):
                    titles.append(f"{d}：{p['title']}")
        except Exception:
            continue
    return titles


# AIが内部の言葉（goal="cut"）のまま「カット中」と書いても、オーナーが読む文面では「減量希望者」にそろえる
# （オーナー指摘 2026-11-08：「カット中って何？減量希望者の事であれば、減量希望者と書いて」）。
# 「コストカット」など別の意味の「カット」には触らないよう、会員を指す言い方だけを置き換える。
_REVENUE_WORDING = (("カット中の会員", "減量希望者"), ("カット中の人", "減量希望者"), ("カット中", "減量希望者"),
                    ("カット会員", "減量希望者"), ("減量希望者の人", "減量希望者"))


def _revenue_wording(text):
    text = str(text or "")
    for a, b in _REVENUE_WORDING:
        text = text.replace(a, b)
    return text


def _revenue_clean_items(items):
    """保存済みの提案（その日のキャッシュ）にも同じ言い換えを当てる。形が違うものはそのまま返す。"""
    if not isinstance(items, list):
        return items
    return [{k: (_revenue_wording(v) if isinstance(v, str) else v) for k, v in it.items()}
            if isinstance(it, dict) else it for it in items]


def _parse_revenue_proposals(raw):
    match = re.search(r"\{.*\}", raw or "", re.S)
    if not match:
        raise ValueError("AIの応答からJSONを取得できませんでした")
    proposals = []
    for item in (json.loads(match.group(0)).get("proposals") or []):
        if not isinstance(item, dict):
            continue
        title  = str(item.get("title") or "").strip()
        prompt = str(item.get("prompt") or "").strip()
        if not title or not prompt:
            continue
        kind = str(item.get("kind") or "").strip()
        proposals.append({
            "title":  _revenue_wording(title)[:40],
            "why":    _revenue_wording(str(item.get("why") or "").strip())[:240],
            "effect": _revenue_wording(str(item.get("effect") or "").strip())[:80],
            "kind":   kind if kind in ("アプリ", "運営") else "アプリ",
            "prompt": _revenue_wording(prompt)[:500],
        })
    return proposals[:3]


def _get_or_generate_revenue_proposals():
    """今日の「収益改善の提案」（1〜3件）を返す（当日キャッシュ優先・無ければAIで1回だけ生成）。
    戻り値：(proposals, cached)／生成失敗時は例外を送出する。"""
    today = datetime.datetime.now(JST).date()
    cache_key = f"revenue-proposals-{today.isoformat()}"
    cached_raw = _get_setting(cache_key, "")
    if cached_raw:
        try:
            return json.loads(cached_raw), True
        except Exception:
            pass   # 壊れていたら作り直す

    client = get_client()
    if client is None:
        raise _CoachNoApiKey()

    recent = _recent_revenue_titles(today)
    # default=str：PostgreSQL が返す Decimal・日付などがあっても落ちないように
    user_text = (
        f"今日の日付：{today.isoformat()}\n"
        f"収益に関する数字（集計値）：\n{json.dumps(_collect_revenue_metrics(), ensure_ascii=False, default=str)}\n\n"
        "直近に出した提案（同じ内容は出さない）：\n" + ("\n".join(recent) if recent else "（なし）")
    )
    last_err = None
    started = time.monotonic()
    for model in REVENUE_PROPOSAL_MODELS:
        # 1つ目で時間を使い切ったら次は試さない（サーバーの持ち時間300秒を超えないように）
        if last_err is not None and time.monotonic() - started > 60:
            break
        try:
            response = client.messages.create(
                model=model,
                max_tokens=REVENUE_PROPOSAL_MAX_TOKENS,
                timeout=150.0,
                thinking={"type": "adaptive"},
                system=[{"type": "text", "text": REVENUE_PROPOSAL_PROMPT}],
                messages=[{"role": "user", "content": [{"type": "text", "text": user_text}]}],
            )
            raw = "".join(b.text for b in (getattr(response, "content", []) or [])
                          if getattr(b, "type", "") == "text").strip()
            # 応答が空・途中切れ・JSONでないときも、このモデルの失敗として次のモデルで試す
            # （以前はここで例外が外に出て、2つ目のモデルを試さずに 502 になっていた）
            try:
                proposals = _parse_revenue_proposals(raw)
            except ValueError as e:
                stop = getattr(response, "stop_reason", None)
                raise ValueError(f"{e}（stop_reason={stop}・本文{len(raw)}文字）") from e
            if not proposals:
                raise ValueError("提案が0件でした")
        except Exception as e:   # モデルが使えない・混雑・応答が壊れている などは次のモデルで試す
            last_err = e
            _safe_log(f"[REVENUE-PROPOSAL] {model} failed: {_revenue_error_reason(e)}")
            continue
        try:
            _set_setting(cache_key, json.dumps(proposals, ensure_ascii=False))
        except Exception:
            pass
        return proposals, False
    raise last_err or RuntimeError("提案を生成できませんでした")


def _revenue_error_reason(e):
    """失敗の理由を短く（会員のデータは含まれない。モデルの名前・エラーの種類・メッセージだけ）。
    ここ自体が失敗すると 502 の代わりに理由の無い 500 になるので、何があっても文字列を返す。"""
    try:
        msg = str(e)
    except Exception:
        msg = repr(e)
    return f"{type(e).__name__}: {msg[:200]}"


def _safe_log(text):
    """ログ出力で失敗しない（標準出力の文字コードが日本語を扱えない環境でも例外を出さない）。"""
    try:
        app.logger.warning(text)
    except Exception:
        pass
    try:
        print(text)
    except Exception:
        try:
            print(str(text).encode("ascii", "backslashreplace").decode("ascii"))
        except Exception:
            pass


# ── 提案はバックグラウンドで作る（2026-10-28） ──────────────────────────
# 10/25〜10/28 の朝、提案を取りに行くとサーバー（gunicorn）そのものの「Internal Server Error」が返り、
# Flask のエラー処理まで届かないため理由も残らなかった。AIを待つ長いリクエストをやめ、
# ①レポートの集計（/api/admin/report-data）や管理画面のボタンを合図に、別スレッドで作り始める
# ②提案のAPIは最大 REVENUE_PROPOSAL_WAIT_MAX 秒だけ待って「できた／作成中(202)／失敗(理由つき)」を返す
# ③呼ぶ側（レポート・管理画面）は短いリクエストを繰り返して待つ
# 別スレッドの中の失敗はすべてここで受け止め、理由を settings に残す。
REVENUE_PROPOSAL_WAIT_MAX = 20
# レポートの集計を取りに来た時点で作り始めるか（テストでは本物のAIを呼ばないよう 0 にする）
REVENUE_PROPOSAL_AUTOSTART = os.environ.get("REVENUE_PROPOSAL_AUTOSTART", "1") != "0"
_revenue_gen_lock = threading.Lock()
_revenue_gen_running = {"date": None}


def _revenue_today():
    return datetime.datetime.now(JST).date().isoformat()


def _revenue_cached(day):
    try:
        raw = _get_setting(f"revenue-proposals-{day}", "")
        return _revenue_clean_items(json.loads(raw)) if raw else None
    except Exception:
        return None


def _revenue_last_error(day):
    """その日の失敗の理由（無ければ None）。"""
    try:
        err = json.loads(_get_setting(REVENUE_PROPOSAL_ERROR_KEY, "") or "{}")
    except Exception:
        return None
    return err if isinstance(err, dict) and err.get("date") == day else None


def _revenue_generation_running(day):
    with _revenue_gen_lock:
        return _revenue_gen_running.get("date") == day


def _start_revenue_generation():
    """今日の提案がまだ無ければ、別スレッドで作り始める。戻り値は "ready" / "running" / "started"。
    失敗しても例外は出さない（レポートの集計などを止めない）。"""
    day = _revenue_today()
    if _revenue_cached(day):
        return "ready"
    with _revenue_gen_lock:
        if _revenue_gen_running.get("date") == day:
            return "running"
        _revenue_gen_running["date"] = day

    def run():
        try:
            _get_or_generate_revenue_proposals()
            try:
                _set_setting(REVENUE_PROPOSAL_ERROR_KEY, "")
            except Exception:
                pass
        except BaseException as e:   # ここで全部受け止める（理由を残す）
            reason = ("APIキーが設定されていません" if isinstance(e, _CoachNoApiKey)
                      else _revenue_error_reason(e))
            _safe_log(f"[REVENUE-PROPOSAL][ERROR] {reason}")
            try:
                _set_setting(REVENUE_PROPOSAL_ERROR_KEY, json.dumps(
                    {"date": day, "at": datetime.datetime.now(JST).isoformat(timespec="seconds"),
                     "reason": reason, "no_api_key": isinstance(e, _CoachNoApiKey)}, ensure_ascii=False))
            except Exception:
                pass
        finally:
            with _revenue_gen_lock:
                if _revenue_gen_running.get("date") == day:
                    _revenue_gen_running["date"] = None

    try:
        threading.Thread(target=run, daemon=True, name="revenue-proposals").start()
    except Exception as e:
        with _revenue_gen_lock:
            _revenue_gen_running["date"] = None
        _safe_log(f"[REVENUE-PROPOSAL] thread start failed: {_revenue_error_reason(e)}")
        return "ready"
    return "started"


@app.route("/api/admin/revenue-proposals")
@_admin_required
def admin_revenue_proposals():
    """【管理者専用】今日の「収益改善の提案」（1〜3件）。
    できていれば 200（同じ日はキャッシュ）。まだなら別スレッドで作り始め、最大 wait 秒（既定・上限20秒）待つ。
    それでも作成中なら 202 {"status":"generating"}（呼ぶ側は少し待って同じURLをもう一度呼ぶ）。
    失敗していれば 502（APIキー無しは 503）と理由 detail。"""
    day = _revenue_today()
    try:
        wait = max(0.0, min(float(request.args.get("wait", REVENUE_PROPOSAL_WAIT_MAX)), REVENUE_PROPOSAL_WAIT_MAX))
    except (TypeError, ValueError):
        wait = REVENUE_PROPOSAL_WAIT_MAX
    cached = _revenue_cached(day)
    if cached:
        return jsonify({"date": day, "proposals": cached, "cached": True})
    # 前回の失敗の理由は、作り直しを始める前に消しておく（古い理由を今回の結果と取り違えない）
    if not _revenue_generation_running(day):
        try:
            _set_setting(REVENUE_PROPOSAL_ERROR_KEY, "")
        except Exception:
            pass
    _start_revenue_generation()
    deadline = time.monotonic() + wait
    while True:
        cached = _revenue_cached(day)
        if cached:
            return jsonify({"date": day, "proposals": cached, "cached": False})
        if not _revenue_generation_running(day):
            break
        if time.monotonic() >= deadline:
            return jsonify({"status": "generating", "date": day}), 202
        time.sleep(0.2)
    err = _revenue_last_error(day) or {}
    if err.get("no_api_key"):
        return jsonify({"error": "APIキーが設定されていません", "detail": err.get("reason")}), 503
    return jsonify({"error": "提案の生成に失敗しました。次回のレポートで再試行します。",
                    "detail": err.get("reason") or "理由は記録されていません"}), 502


@app.route("/api/admin/coach-advice")
@_admin_required
def admin_coach_advice():
    """デイリーレポート用：減量希望メンバーのデータからAIが「今日の提案」を生成する。
    同じ日は結果をキャッシュして返す（テスト送信と朝の本送信で二重にAIを呼ばない）。"""
    today = datetime.datetime.now(JST).strftime("%Y-%m-%d")
    try:
        advice, cached, members = _get_or_generate_coach_advice()
    except _CoachNoApiKey:
        return jsonify({"error": "APIキーが設定されていません"}), 503
    except Exception as e:
        print(f"[COACH][ERROR] {type(e).__name__}: {e}")
        return jsonify({"error": "提案の生成に失敗しました。次回のレポートで再試行します。"}), 502
    return jsonify({"date": today, "advice": advice, "cached": cached, "members": members})


# ── 個別の声かけメッセージ（AIが下書き → オーナーが承認 → 本人に通知） ──────
# 会員に自動でメッセージが飛ぶことはない。必ずオーナーが文面を見て送信を押す。
COACH_DM_PROMPT = """あなたはABダイエットを運営するジムのコーチです。
会員一人ひとりに、アプリ内で表示する短い応援メッセージを書いてください。

【最重要】このメッセージは会員本人が読みます。オーナー向けの指示や分析ではありません。
会員に直接語りかける文章にしてください。

【書き方】（オーナー指示 2026-08：もっと優しく。指導より「気にかけている」を伝える）
- 1人あたり60〜140字程度の日本語。丁寧語で、やわらかく、親しみやすく。
- まず相手を気にかける一言から始める（例：「お変わりありませんか？」「無理なく続けられていますか？」）。
- 責めない・急かさない・評価しない。「サボっている」「増えています」「止まっています」など、
  できていない事実を突きつける表現は使わない。
- 【重要】日数・体重の増減・Bカウントなどの数字は本文に書かない。
  「〇日間途絶えています」「+1.3kg増えています」のような指摘は絶対にしない。
  代わりに「お久しぶりです」「少し停滞しているかもしれませんね」のようにやわらげる。
- 提案は1つだけ、しかも「やらなくても大丈夫」と思える軽さで。
  （例：「体重だけでも大丈夫です」「1行だけでも十分です」「気が向いたときに」）
- 命令形・指導口調にしない。「〜しましょう」より「〜してみませんか？」「〜でも大丈夫です」。
- 相手を否定せず、これまでの頑張りを一言認める（続けている人には必ず触れる）。
- 名前が分かる場合は「〇〇さん、」で始めてよい。分からなければ名前は使わない。
- 絵文字は0〜1個まで。多用しない。
- 医学的に安全な範囲のみ（極端な糖質制限・絶食・断食は絶対に提案しない）。
- 数値が不自然な場合も断定せず、「よかったら記録を見直してみてくださいね」程度にとどめる。

【出力形式】必ず次のJSONだけを出力する（前置き・説明・コードブロックは一切書かない）：
{"messages":[{"user_id_short":"（入力データのuser_id_shortをそのまま）","message":"（会員への本文）"}]}
入力に含まれる会員すべてについて、1人1件ずつ出力すること。"""


# 声かけが必要と判定する条件（コード側で決める。AIには文面だけを書かせる）
COACH_DM_RULES = [
    # (判定関数, 理由ラベル)
    (lambda m: (m.get("days_since") is None) or (m["days_since"] >= 3), "記録が3日以上途絶えている（離脱リスク）"),
    (lambda m: isinstance(m.get("change_30d_kg"), (int, float)) and m["change_30d_kg"] >= 0.5, "直近30日で体重が増加傾向"),
    (lambda m: isinstance(m.get("avg_b_7d"), (int, float)) and m["avg_b_7d"] > 7, "直近7日のBカウント平均が目安(7)を超えている"),
    (lambda m: isinstance(m.get("recorded_days_7d"), int) and m["recorded_days_7d"] <= 3, "直近7日の記録日数が3日以下"),
]

# 同じ会員へ短期間に何度も送らないための間隔（日）
COACH_DM_COOLDOWN_DAYS = 7


def _members_needing_outreach(members):
    """声かけが必要な会員だけを、理由つきで抽出する。"""
    picked = []
    for m in members:
        reasons = [label for cond, label in COACH_DM_RULES if cond(m)]
        if reasons:
            picked.append({**m, "reasons": reasons})
    return picked


def _recent_dm_user_ids(days=COACH_DM_COOLDOWN_DAYS):
    """直近days日以内に送信済み、または未送信の下書きが残っている会員のIDを返す。"""
    since = (datetime.datetime.now(JST) - datetime.timedelta(days=days)).isoformat()
    conn = _get_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            # 「お名前の登録のお願い」は応援の声かけではないので、間隔の判定に数えない
            f"SELECT DISTINCT user_id FROM coach_messages "
            f"WHERE ((status='sent' AND sent_at>={PH}) OR status='draft') "
            f"AND (reason IS NULL OR reason<>{PH})",
            (since, NAME_REQUEST_REASON)
        )
        return {r[0] for r in cur.fetchall()}
    finally:
        conn.close()


def _generate_coach_dm_drafts():
    """声かけが必要な会員を抽出し、AIに文面を書かせて「下書き」として保存する。
    戻り値：(作成した下書き件数, 対象者数, スキップ数)。送信はしない。
    ※2週間以上まったく記録がない会員には送らない（オーナー方針 2026-09-09：
      大幅に離脱した人の呼び戻しは追わない）。"""
    members = _active_members(_collect_cut_member_stats())
    if not members:
        return 0, 0, 0

    targets = _members_needing_outreach(members)
    skip_ids = _recent_dm_user_ids()
    targets = [t for t in targets if t["uid"] not in skip_ids]
    if not targets:
        return 0, 0, len(skip_ids)

    client = get_client()
    if client is None:
        raise _CoachNoApiKey()

    safe = [{k: v for k, v in t.items() if k != "uid"} for t in targets]
    user_text = ("以下の会員に、アプリ内で表示する応援メッセージを書いてください。\n"
                 "reasons は声かけが必要と判断した理由です。\n"
                 f"{json.dumps(safe, ensure_ascii=False)}")

    response = client.messages.create(
        model="claude-sonnet-4-6",
        max_tokens=2000,
        timeout=90.0,
        system=[{"type": "text", "text": COACH_DM_PROMPT}],
        messages=[{"role": "user", "content": [{"type": "text", "text": user_text}]}],
    )
    raw = "".join(
        b.text for b in (getattr(response, "content", []) or [])
        if getattr(b, "type", "") == "text"
    ).strip()
    match = re.search(r"\{.*\}", raw, re.S)
    if not match:
        raise ValueError("AIの応答からJSONを取得できませんでした")
    by_short = {}
    for item in (json.loads(match.group(0)).get("messages") or []):
        short = str(item.get("user_id_short") or "").strip()
        msg = str(item.get("message") or "").strip()
        if short and msg:
            by_short[short] = msg

    ts = datetime.datetime.now(JST).isoformat()
    created = 0
    with _db_lock:
        conn = _get_conn()
        try:
            cur = conn.cursor()
            for t in targets:
                msg = by_short.get(t["user_id_short"])
                if not msg:
                    continue
                cur.execute(
                    f"""INSERT INTO coach_messages (user_id, name, reason, message, status, created_at)
                       VALUES ({PH},{PH},{PH},{PH},'draft',{PH})""",
                    (t["uid"], t.get("name"), " / ".join(t["reasons"]), msg[:500], ts)
                )
                created += 1
            conn.commit()
        finally:
            conn.close()
    return created, len(targets), len(skip_ids)


@app.route("/api/admin/coach-messages/generate", methods=["POST"])
@_admin_required
def admin_coach_messages_generate():
    """声かけが必要な会員を抽出し、AIに文面を書かせて下書きを作る（送信はしない）。"""
    try:
        created, targets, skipped = _generate_coach_dm_drafts()
    except _CoachNoApiKey:
        return jsonify({"error": "APIキーが設定されていません"}), 503
    except Exception as e:
        print(f"[COACH-DM][ERROR] {type(e).__name__}: {e}")
        return jsonify({"error": "声かけ文面の作成に失敗しました。時間をおいてお試しください。"}), 502
    return jsonify({"ok": True, "created": created, "targets": targets, "skipped_recent": skipped})


@app.route("/api/admin/coach-messages")
@_admin_required
def admin_coach_messages_list():
    """未送信の下書きと、直近の送信済みメッセージを返す。"""
    conn = _get_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT id, user_id, name, reason, message, created_at FROM coach_messages "
            "WHERE status='draft' ORDER BY id DESC LIMIT 50"
        )
        drafts = [
            {"id": r[0], "user_id": r[1], "name": r[2], "reason": r[3],
             "message": r[4], "created_at": r[5]}
            for r in cur.fetchall()
        ]
        cur.execute(
            "SELECT id, user_id, name, message, sent_at, read_at FROM coach_messages "
            "WHERE status='sent' ORDER BY id DESC LIMIT 30"
        )
        sent = [
            {"id": r[0], "user_id": r[1], "name": r[2], "message": r[3],
             "sent_at": r[4], "read": bool(r[5])}
            for r in cur.fetchall()
        ]
    finally:
        conn.close()
    return jsonify({"drafts": drafts, "sent": sent})


@app.route("/api/admin/coach-messages/create", methods=["POST"])
@_admin_required
def admin_coach_message_create():
    """AIの抽出リストに載っていない会員へ、オーナーが指名して個別メッセージを送る。

    AIの自動抽出は「記録が途絶えた／体重が増えた」等の条件に当てはまる人だけが対象なので、
    順調な会員をねぎらいたいときなど、そこに載らない相手には送れなかった。
    文面はオーナーが自分で書いて送るため、ここでは下書きを経ずに直接送信する。
    """
    data = request.get_json(silent=True) or {}
    user_id = (data.get("user_id") or "").strip()
    message = (data.get("message") or "").strip()
    if not user_id or not message:
        return jsonify({"error": "送信先と本文の両方を入力してください"}), 400

    ts = datetime.datetime.now(JST).isoformat()
    with _db_lock:
        conn = _get_conn()
        try:
            cur = conn.cursor()
            cur.execute(f"SELECT display_name FROM user_profile WHERE user_id={PH}", (user_id,))
            row = cur.fetchone()
            name = row[0] if row else None
            cur.execute(
                f"""INSERT INTO coach_messages (user_id, name, reason, message, status, created_at, sent_at)
                   VALUES ({PH},{PH},'手動作成（指名して送信）',{PH},'sent',{PH},{PH})""",
                (user_id, name, message[:500], ts, ts)
            )
            conn.commit()
        finally:
            conn.close()
    return jsonify({"ok": True, "user_id": user_id, "name": name})


@app.route("/api/admin/coach-messages/<int:mid>/send", methods=["POST"])
@_admin_required
def admin_coach_message_send(mid):
    """下書きを承認して会員本人へ送信する（文面を編集して送ることもできる）。"""
    data = request.get_json(silent=True) or {}
    edited = (data.get("message") or "").strip()
    ts = datetime.datetime.now(JST).isoformat()
    with _db_lock:
        conn = _get_conn()
        try:
            cur = conn.cursor()
            if edited:
                cur.execute(
                    f"UPDATE coach_messages SET message={PH}, status='sent', sent_at={PH} "
                    f"WHERE id={PH} AND status='draft'",
                    (edited[:500], ts, mid)
                )
            else:
                cur.execute(
                    f"UPDATE coach_messages SET status='sent', sent_at={PH} "
                    f"WHERE id={PH} AND status='draft'",
                    (ts, mid)
                )
            conn.commit()
        finally:
            conn.close()
    return jsonify({"ok": True})


@app.route("/api/admin/coach-messages/send-all", methods=["POST"])
@_admin_required
def admin_coach_messages_send_all():
    """未送信の下書きをまとめて送信する。"""
    ts = datetime.datetime.now(JST).isoformat()
    with _db_lock:
        conn = _get_conn()
        try:
            cur = conn.cursor()
            cur.execute(
                f"UPDATE coach_messages SET status='sent', sent_at={PH} WHERE status='draft'",
                (ts,)
            )
            sent = cur.rowcount
            conn.commit()
        finally:
            conn.close()
    return jsonify({"ok": True, "sent": sent})


@app.route("/api/admin/coach-messages/<int:mid>/discard", methods=["POST"])
@_admin_required
def admin_coach_message_discard(mid):
    """下書きを送らずに破棄する。"""
    with _db_lock:
        conn = _get_conn()
        try:
            cur = conn.cursor()
            cur.execute(
                f"UPDATE coach_messages SET status='discarded' WHERE id={PH} AND status='draft'",
                (mid,)
            )
            conn.commit()
        finally:
            conn.close()
    return jsonify({"ok": True})


# お名前が未設定の会員への「お名前の登録のお願い」（オーナー指示 2026-10-07）。
# 管理画面で「会員a463」のように表示され、誰の記録か分からないため。
# 会員がアプリを開いたとき、お名前が無ければコーチメッセージとして1人1回だけ送る。
NAME_REQUEST_REASON = "お名前の登録のお願い"
NAME_REQUEST_MESSAGE = (
    "いつもアプリをご利用いただきありがとうございます。\n"
    "このアプリはリオールジムの会員さまだけが使っています。"
    "記録をもとにアプリを良くしていくため、どなたの記録かおおよそ分かるよう、"
    "お名前をニックネームか苗字で登録していただけると助かります。\n"
    "下の「お名前を登録する」から、すぐに変更できます。（奥松）"
)


def _maybe_queue_name_request(cur, uid):
    """お名前が未設定で、前日までに記録がある会員へ、お願いを1回だけ送る。

    入会したその日の人には送らない（最初の設定の途中かもしれないため）。
    一度送った人には、読んだかどうかに関係なく二度と送らない。
    """
    cur.execute(f"SELECT display_name FROM user_profile WHERE user_id={PH}", (uid,))
    row = cur.fetchone()
    if row and (row[0] or "").strip():
        return False
    today = datetime.datetime.now(JST).date().isoformat()
    cur.execute(
        f"SELECT 1 FROM daily_b_count WHERE user_id={PH} AND date < {PH} LIMIT 1",
        (uid, today)
    )
    if not cur.fetchone():
        return False
    cur.execute(
        f"SELECT 1 FROM coach_messages WHERE user_id={PH} AND reason={PH} LIMIT 1",
        (uid, NAME_REQUEST_REASON)
    )
    if cur.fetchone():
        return False
    ts = datetime.datetime.now(JST).isoformat()
    cur.execute(
        f"""INSERT INTO coach_messages (user_id, name, reason, message, status, created_at, sent_at)
           VALUES ({PH},NULL,{PH},{PH},'sent',{PH},{PH})""",
        (uid, NAME_REQUEST_REASON, NAME_REQUEST_MESSAGE, ts, ts)
    )
    return True


# 減量希望者で体重が減っておらず、食事の写真が少ない人への「写真のお願い」（オーナー指示 2026-11-08）。
# 痩せない原因が「写真のアップが少ない（記録に載っていない分がある）」と考えられる人に、
# 「強いて言えば…」の形で、相手の気を悪くしないように1通送る。
# 数え方はデイリーレポートと同じ：体重は直近30日の「最新 − 最初」（REPORT_PHOTO_BAD_MIN 以上＝減っていない）、
# 写真は `_member_record_rate()` の直近7日（写真で記録した回数 ÷ 記録した日数）。
PHOTO_NUDGE_REASON = "写真アップのお願い（強いて言えば）"
PHOTO_NUDGE_MAX_PHOTOS_PER_DAY = 2.0   # 記録した日1日あたりの写真がこれ未満なら「少ない」
PHOTO_NUDGE_MIN_RECORD_DAYS = 3        # 直近7日でこれ未満しか記録が無い人は判断材料が足りないので送らない
PHOTO_NUDGE_COOLDOWN_DAYS = 14         # 同じ人には14日に1回まで
PHOTO_NUDGE_QUIET_DAYS = 3             # 直近3日に別の声かけが届いている人には重ねない


def _photo_nudge_message(photos_per_day):
    if photos_per_day < 0.25:
        photo_txt = "あまり上がっていないようでした"
    else:
        n = round(photos_per_day * 2) / 2
        photo_txt = f"1日あたり約{n:g}枚でした"
    return (
        "いつも記録を続けていただき、ありがとうございます！\n"
        f"ひとつだけ、強いて言えばなのですが……最近は食事の写真が{photo_txt}。"
        "文章やコピーご飯での記録ももちろん大丈夫なのですが、写真があると量や油・ソースの量まで"
        "AIが読み取れるので、Bカウントがより正確になります。\n"
        "体重がなかなか動かない時期は、記録に載っていない「ちょっとした分」が隠れていることもよくあるので、"
        "食べる前に1枚パシャっと撮っておくと、原因が見つけやすくなります📷\n"
        "もちろん無理のない範囲で大丈夫です。これからも一緒にがんばりましょう！（奥松）"
    )


def _maybe_queue_photo_nudge(cur, uid):
    """減量希望で、直近30日の体重が減っておらず、直近7日の食事写真が少ない会員へ1通送る。
    送ったら True。条件に合わない・読めないときは何もしない（False）。"""
    cur.execute(f"SELECT goal FROM user_profile WHERE user_id={PH}", (uid,))
    row = cur.fetchone()
    if not row or row[0] != "cut":
        return False
    now = datetime.datetime.now(JST)
    cool = (now - datetime.timedelta(days=PHOTO_NUDGE_COOLDOWN_DAYS)).isoformat()
    cur.execute(f"SELECT 1 FROM coach_messages WHERE user_id={PH} AND reason={PH} "
                f"AND status='sent' AND sent_at>={PH} LIMIT 1", (uid, PHOTO_NUDGE_REASON, cool))
    if cur.fetchone():
        return False
    quiet = (now - datetime.timedelta(days=PHOTO_NUDGE_QUIET_DAYS)).isoformat()
    cur.execute(f"SELECT 1 FROM coach_messages WHERE user_id={PH} AND status='sent' AND sent_at>={PH} "
                f"AND (reason IS NULL OR reason<>{PH}) LIMIT 1", (uid, quiet, NAME_REQUEST_REASON))
    if cur.fetchone():
        return False
    d30 = (now - datetime.timedelta(days=30)).strftime("%Y-%m-%d")
    cur.execute(f"SELECT date, weight FROM daily_weight WHERE user_id={PH} AND date>={PH} AND weight>0 "
                f"ORDER BY date", (uid, d30))
    w = cur.fetchall()
    if len(w) < 2 or float(w[-1][1]) - float(w[0][1]) < REPORT_PHOTO_BAD_MIN:
        return False                          # 減っている（または判断できない）人には送らない
    rate = _member_record_rate(cur, uid)
    if not rate or rate["record_days"] < PHOTO_NUDGE_MIN_RECORD_DAYS:
        return False
    photos_per_day = (rate["by_kind"].get("photo") or 0) / rate["record_days"]
    if photos_per_day >= PHOTO_NUDGE_MAX_PHOTOS_PER_DAY:
        return False
    ts = now.isoformat()
    cur.execute(
        f"""INSERT INTO coach_messages (user_id, name, reason, message, status, created_at, sent_at)
           VALUES ({PH},NULL,{PH},{PH},'sent',{PH},{PH})""",
        (uid, PHOTO_NUDGE_REASON, _photo_nudge_message(photos_per_day), ts, ts)
    )
    return True


@app.route("/api/coach-messages")
def get_coach_messages():
    """会員本人向け：自分あての送信済みメッセージ（下書きは絶対に返さない）。"""
    uid = (request.args.get("user_id") or "").strip()
    if not uid:
        return jsonify({"items": []})
    # お名前が未設定なら「お名前の登録のお願い」を届ける（失敗しても通常の表示は続ける）
    try:
        with _db_lock:
            conn = _get_conn()
            try:
                cur = conn.cursor()
                if _maybe_queue_name_request(cur, uid):
                    conn.commit()
                # 減量希望で体重が減っておらず、写真が少ない人へ「強いて言えば」の写真のお願い
                # （お名前のお願いと同じ日には重ねない）
                elif _maybe_queue_photo_nudge(cur, uid):
                    conn.commit()
            finally:
                conn.close()
    except Exception as e:
        print(f"[name-request] skipped: {e}")
    conn = _get_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            f"""SELECT id, message, sent_at, read_at, reason FROM coach_messages
               WHERE user_id={PH} AND status='sent'
               ORDER BY sent_at DESC LIMIT 20""",
            (uid,)
        )
        rows = cur.fetchall()
    finally:
        conn.close()
    items = [
        {"id": r[0], "message": r[1], "sent_at": r[2], "read": bool(r[3]),
         "ask_name": r[4] == NAME_REQUEST_REASON}
        for r in rows
    ]
    return jsonify({"items": items})


@app.route("/api/coach-messages/read", methods=["POST"])
def mark_coach_messages_read():
    """会員本人がメッセージを読んだ印を付ける（本人のuser_idと一致する項目のみ）。"""
    data = request.get_json(silent=True) or {}
    uid = (data.get("user_id") or "").strip()
    ids = data.get("ids") or []
    if not uid or not isinstance(ids, list) or not ids:
        return jsonify({"ok": True})
    ids = [int(i) for i in ids if isinstance(i, (int, float, str)) and str(i).lstrip('-').isdigit()][:50]
    if not ids:
        return jsonify({"ok": True})
    ts = datetime.datetime.now(JST).isoformat()
    ph_list = ",".join([PH] * len(ids))
    with _db_lock:
        conn = _get_conn()
        try:
            cur = conn.cursor()
            cur.execute(
                f"UPDATE coach_messages SET read_at={PH} "
                f"WHERE user_id={PH} AND read_at IS NULL AND id IN ({ph_list})",
                tuple([ts, uid] + ids)
            )
            conn.commit()
        finally:
            conn.close()
    return jsonify({"ok": True})


@app.route("/api/admin/spotlight")
@_admin_required
def admin_spotlight():
    """ダッシュボード用：「特に痩せた人」「特に痩せていない人」を各3人ずつ、
    体重推移（スパークライン用の点列）と直近の食事写真つきで返す。
    直近90日の体重記録の最初→最後の差を変化量として判定する。"""
    DAYS      = 90
    PICK      = 3            # 各グループの人数
    PHOTOS    = 4            # 1人あたりの食事写真の枚数
    MIN_SPAN  = 7            # 変化とみなす最小の記録期間（日）。足りなければ緩める

    now = datetime.datetime.now(JST)
    date_start = (now - datetime.timedelta(days=DAYS)).strftime("%Y-%m-%d")
    date_end   = now.strftime("%Y-%m-%d")
    b_start    = (now - datetime.timedelta(days=30)).strftime("%Y-%m-%d")

    conn = _get_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            f"""SELECT user_id, date, weight FROM daily_weight
               WHERE date>={PH} AND date<={PH} ORDER BY user_id, date""",
            (date_start, date_end)
        )
        w_rows = cur.fetchall()
        cur.execute(
            f"""SELECT user_id, AVG(b_count) FROM daily_b_count
               WHERE date>={PH} AND date<={PH} GROUP BY user_id""",
            (b_start, date_end)
        )
        avg_b_by_uid = {r[0]: float(r[1]) for r in cur.fetchall() if r[1] is not None}
        try:
            cur.execute("SELECT user_id, display_name, goal FROM user_profile")
            prof_by_uid = {r[0]: {"name": r[1], "goal": r[2]} for r in cur.fetchall()}
        except Exception:
            cur.execute("SELECT user_id, display_name FROM user_profile")
            prof_by_uid = {r[0]: {"name": r[1], "goal": None} for r in cur.fetchall()}
    finally:
        conn.close()

    series_by_uid = {}
    for uid, dt, wt in w_rows:
        series_by_uid.setdefault(uid, []).append((dt, float(wt)))

    # 食事記録が2週間以上ない人は解析から外す（オーナー指示 2026-09-29）。
    # 体重だけ付けていて食事を記録していない人は、食事写真も内容も見られないため。
    active = _dashboard_active_uids()
    if active is not None:
        series_by_uid = {u: s for u, s in series_by_uid.items() if u in active}

    def _build(uid, min_span):
        recs = series_by_uid.get(uid) or []
        if len(recs) < 2:
            return None
        span = (datetime.date.fromisoformat(recs[-1][0]) - datetime.date.fromisoformat(recs[0][0])).days
        if span < min_span:
            return None
        prof = prof_by_uid.get(uid, {})
        return {
            "user_id":   uid,
            "name":      prof.get("name") or (uid[:8] + "…"),
            "goal":      prof.get("goal") or None,
            "change":    round(recs[-1][1] - recs[0][1], 1),
            "start_weight": round(recs[0][1], 1),
            "latest_weight": round(recs[-1][1], 1),
            "start_date": recs[0][0],
            "latest_date": recs[-1][0],
            "span_days": span,
            "avg_b":     round(avg_b_by_uid[uid], 1) if uid in avg_b_by_uid else None,
            "series":    [{"date": d, "weight": w} for d, w in recs],
        }

    def _candidates(min_span):
        out = []
        for uid in series_by_uid:
            u = _build(uid, min_span)
            if u:
                out.append(u)
        return out

    cands = _candidates(MIN_SPAN)
    if len(cands) < PICK * 2:
        cands = _candidates(1)   # 対象が少ないときは記録期間の条件を緩める

    # 痩せた人：体重が減った人（増量目的の人は「減った＝好調」ではないので除く）
    lost = sorted([u for u in cands if u["change"] < 0 and u["goal"] != "bulk"],
                  key=lambda u: u["change"])[:PICK]
    # 痩せていない人：減量目的なのに減っていない人を優先し、足りなければ維持・未設定も含める
    gain_cut   = sorted([u for u in cands if u["goal"] == "cut" and u["change"] >= 0],
                        key=lambda u: -u["change"])
    gain_other = sorted([u for u in cands if u["goal"] in (None, "maintain") and u["change"] >= 0],
                        key=lambda u: -u["change"])
    not_lost = (gain_cut + gain_other)[:PICK]

    # 選ばれた人の直近の食事写真（サムネ）を付ける
    picked = {u["user_id"]: u for u in (lost + not_lost)}
    for u in picked.values():
        u["photos"] = []
    if picked:
        conn = _get_conn()
        try:
            cur = conn.cursor()
            ph_list = ",".join([PH] * len(picked))
            cur.execute(
                f"""SELECT user_id, date, payload FROM daily_meals
                   WHERE user_id IN ({ph_list}) ORDER BY date DESC""",
                tuple(picked.keys())
            )
            meal_rows = cur.fetchall()
        finally:
            conn.close()
        MEAL_KEYS = ("food", "breakfast", "lunch", "dinner", "snack")
        for uid, dt, payload_str in meal_rows:
            u = picked.get(uid)
            if not u or len(u["photos"]) >= PHOTOS:
                continue
            try:
                payload = json.loads(payload_str)
            except Exception:
                continue
            for key in MEAL_KEYS:
                for item in payload.get(key, {}).get("items", []):
                    if len(u["photos"]) >= PHOTOS:
                        break
                    src = item.get("previewSrc")
                    if not src:
                        continue
                    res = item.get("result") if isinstance(item.get("result"), dict) else {}
                    foods = res.get("foods") or []
                    # ダッシュボード上で食事内容の詳細（食材・A/B・栄養）まで見られるようにする
                    def _sum(key):
                        return sum(float(f.get(key) or 0) for f in foods)
                    protein = res.get("total_protein_g")
                    veg     = res.get("total_veg_g")
                    u["photos"].append({
                        "date": dt,
                        "src":  src,
                        "b":    res.get("total_b_count"),
                        "protein_g": round(protein if isinstance(protein, (int, float)) else _sum("protein_g")),
                        "veg_g":     round(veg if isinstance(veg, (int, float)) else _sum("veg_g")),
                        "foods": [
                            {
                                "name":     f.get("name"),
                                "category": f.get("category"),
                                "b_count":  f.get("b_count"),
                                "amount":   f.get("amount"),
                            }
                            for f in foods
                        ],
                        "note": item.get("text") if item.get("isText") else None,
                    })

    return jsonify({
        "period_days": DAYS,
        "date_start":  date_start,
        "date_end":    date_end,
        "lost":        lost,
        "not_lost":    not_lost,
    })


# ── 記録方法の利用記録（写真／文章／Bだけ追加／コピーご飯） ──────────────
# 「Bだけ追加は毎日何人が使っているのか」に答えられるようにするための記録。
# 食事の明細(daily_meals)は5日で自動削除されるため、そこから数えると
# 直近5日ぶんしか分からず、日ごとの人数も追えなかった（オーナー指摘 2026-08）。
ACTION_KINDS = {
    "photo":    "📷 写真で記録",
    "text":     "✏️ 文章で記録",
    "manual_b": "🍙 Bだけ追加",
    "copy":     "🍚 コピーご飯",
}
# 「Bだけ追加」は 2026-08 に廃止した。過去の分は受け付けて会員の記録回数にも数えるが、
# ダッシュボードの集計には出さない（オーナー指示 2026-11-10：赤枠の「文章で手動入力」と紛らわしい）。
ACTION_KINDS_SHOWN = tuple(k for k in ACTION_KINDS if k != "manual_b")
ACTION_RETAIN_DAYS = 400   # 1年以上さかのぼれるようにする（行が小さいので負担は小さい）


@app.route("/api/log-action", methods=["POST"])
def post_log_action():
    """会員のアプリから「どの方法で記録したか」を1件記録する。
    失敗してもアプリ側の動作は止めない（記録が取れないだけ）。"""
    data = request.get_json(silent=True) or {}
    uid    = (data.get("user_id") or "").strip()[:64]
    action = (data.get("action") or "").strip()
    if not uid or action not in ACTION_KINDS:
        return jsonify({"ok": False}), 400
    now = datetime.datetime.now(JST)
    try:
        with _db_lock:
            conn = _get_conn()
            try:
                cur = conn.cursor()
                cur.execute(
                    f"INSERT INTO action_log (user_id, action, created_at) VALUES ({PH},{PH},{PH})",
                    (uid, action, now.isoformat()))
                # 古い記録を間引く（毎回ではなく、たまに実行して負荷を避ける）
                if now.minute == 0:
                    cutoff = (now - datetime.timedelta(days=ACTION_RETAIN_DAYS)).isoformat()
                    cur.execute(f"DELETE FROM action_log WHERE created_at < {PH}", (cutoff,))
                conn.commit()
            finally:
                conn.close()
    except Exception as e:
        app.logger.warning("action_log insert failed (non-fatal): %s", e)
        return jsonify({"ok": False}), 200
    return jsonify({"ok": True})


def _collect_action_usage(days: int = 30):
    """記録方法ごとの「1日あたりの利用人数・回数」を返す（管理用）。"""
    now = datetime.datetime.now(JST)
    start = (now - datetime.timedelta(days=days)).strftime("%Y-%m-%d")
    conn = _get_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            f"""SELECT SUBSTR(created_at,1,10) AS dt, action, user_id
               FROM action_log WHERE created_at >= {PH}""",
            (f"{start}T00:00:00",))
        rows = cur.fetchall()
    finally:
        conn.close()

    # 日付 → 方法 → その日に使った人の集合
    by_day: dict = {}
    for dt, action, uid in rows:
        if action not in ACTION_KINDS_SHOWN:
            continue
        by_day.setdefault(dt, {}).setdefault(action, {"users": set(), "count": 0})
        by_day[dt][action]["users"].add(uid)
        by_day[dt][action]["count"] += 1

    # 当日も表には出す（ただし「途中の日」なので平均には入れない）
    today = now.strftime("%Y-%m-%d")
    dates = []
    d = (now - datetime.timedelta(days=days)).date()
    end = now.date()
    while d <= end:
        dates.append(d.strftime("%Y-%m-%d"))
        d += datetime.timedelta(days=1)

    daily = [
        {
            "date": dt,
            "partial": dt == today,          # 今日はまだ途中
            **{k: {"users": len(by_day.get(dt, {}).get(k, {}).get("users", ())),
                   "count": by_day.get(dt, {}).get(k, {}).get("count", 0)}
               for k in ACTION_KINDS_SHOWN},
        }
        for dt in dates
    ]
    # 平均は「終わった日」かつ「記録が1件でもあった日」だけで出す。
    # 誰も使っていない日や、途中の今日で平均が薄まらないようにする。
    active_days = [row for row in daily
                   if not row["partial"] and any(row[k]["count"] for k in ACTION_KINDS_SHOWN)]
    n = len(active_days) or 1
    summary = [
        {
            "key": k,
            "label": ACTION_KINDS[k],
            "avg_users_per_day": round(sum(row[k]["users"] for row in active_days) / n, 1),
            "avg_count_per_day": round(sum(row[k]["count"] for row in active_days) / n, 1),
            # 期間合計は今日も含める（人数と回数で対象期間がずれないようにする）
            "total_users": len({uid for _dt, a, uid in rows if a == k}),
            "total_count": sum(row[k]["count"] for row in daily),
        }
        for k in ACTION_KINDS_SHOWN
    ]
    summary.sort(key=lambda s: -s["avg_users_per_day"])
    return {
        "period_days":  days,
        "counted_days": len(active_days),
        "since":        dates[0] if dates else None,
        "summary":      summary,
        "daily":        daily[-14:],     # 直近14日ぶんを表で出す
    }


@app.route("/api/admin/action-usage")
@_admin_required
def admin_action_usage():
    """ダッシュボード用：記録方法ごとの1日あたり利用人数。"""
    try:
        days = max(7, min(90, int(request.args.get("days", 30))))
    except (TypeError, ValueError):
        days = 30
    return jsonify(_collect_action_usage(days))


# ══════════════════════════════════════════════════════════════
#  AI解析回数ランキング（オーナー指示 2026-11-11）
#  直近30日の会員別：AI解析の回数・推定費用（1回 COST_PER_ANALYSIS_JPY 円）・そのうち食事記録として
#  保存された件数と保存率。上位20人。保存率が低い＝解析しては消している・失敗して撮り直している人。
#  ・解析回数＝usage_log（/analyze と /analyze-text が呼ばれた回数。失敗・捨てた分も含む＝費用がかかった回数）
#  ・保存件数＝daily_nutrition の1日の記録件数（その日の最終的な記録。消した記録は入らない）から、
#    AIを使わないコピーご飯（action_log の copy）を差し引いた数。日ごとに0未満にはしない。解析回数を上限にする
# ══════════════════════════════════════════════════════════════
ANALYSIS_RANKING_DAYS = 30
ANALYSIS_RANKING_TOP = 20
ANALYSIS_SAVE_RATE_LOW = 50     # 保存率がこれ未満は赤（解析の半分以上が記録に残っていない）
ANALYSIS_SAVE_RATE_MID = 80     # これ未満は黄


def _ranking_weight_trend(recs, since):
    """体重の推移の結果。recs＝[(date, kg)] を日付順。
    通算＝最初に記録した体重 → いちばん新しい体重（レポートの会員カードと同じ数え方）。
    直近30日＝期間内の最初の記録 → いちばん新しい記録（期間内に2回以上あるときだけ）。"""
    if not recs:
        return None
    first_d, first_w = recs[0]
    last_d, last_w = recs[-1]
    out = {
        "start_kg": round(first_w, 1), "start_date": first_d,
        "latest_kg": round(last_w, 1), "latest_date": last_d,
        "records": len(recs),
        "total_change_kg": round(last_w - first_w, 1) if len(recs) >= 2 else None,
        "total_change_pct": round((last_w - first_w) / first_w * 100, 1) if len(recs) >= 2 and first_w else None,
        "change_30d_kg": None,
        "points": [{"date": d, "kg": round(w, 1)} for d, w in recs if d >= since],
    }
    recent = [(d, w) for d, w in recs if d >= since]
    if len(recent) >= 2:
        out["change_30d_kg"] = round(recent[-1][1] - recent[0][1], 1)
    return out


def _analysis_ranking(days=ANALYSIS_RANKING_DAYS, top=ANALYSIS_RANKING_TOP):
    today = datetime.datetime.now(JST).date()
    first = today - datetime.timedelta(days=days - 1)
    since_ts = datetime.datetime.combine(first, datetime.time(0), tzinfo=JST).isoformat()
    conn = _get_conn()
    try:
        cur = conn.cursor()
        cur.execute(f"SELECT user_id, COUNT(*) FROM usage_log WHERE created_at>={PH} GROUP BY user_id", (since_ts,))
        analyses = {r[0]: int(r[1]) for r in cur.fetchall()}
        cur.execute(f"SELECT user_id, date, meal_count FROM daily_nutrition WHERE date>={PH}", (first.isoformat(),))
        meals = {}
        for uid, d, n in cur.fetchall():
            meals.setdefault(uid, {})[str(d)[:10]] = int(n or 0)
        cur.execute(f"SELECT user_id, created_at FROM action_log WHERE action='copy' AND created_at>={PH}", (since_ts,))
        copies = {}
        for uid, ts in cur.fetchall():
            d = str(ts)[:10]
            copies.setdefault(uid, {})[d] = copies.setdefault(uid, {}).get(d, 0) + 1
        cur.execute("SELECT user_id, display_name FROM user_profile")
        names = {r[0]: (r[1] or "").strip() for r in cur.fetchall()}
        goals = {}
        try:
            cur.execute("SELECT user_id, goal FROM user_profile")
            goals = {r[0]: r[1] for r in cur.fetchall()}
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
        # 体重の推移（解析した会員だけ。解析の多い人が実際に痩せているかを並べて見るため）
        weights = {}
        if analyses:
            uids = list(analyses)
            marks = ",".join([PH] * len(uids))
            cur.execute(f"SELECT user_id, date, weight FROM daily_weight WHERE weight>0 AND user_id IN ({marks}) "
                        "ORDER BY user_id, date", tuple(uids))
            for uid, d, w in cur.fetchall():
                weights.setdefault(uid, []).append((str(d)[:10], float(w)))
    finally:
        conn.close()

    rows = []
    for uid, n in analyses.items():
        saved = sum(max(0, cnt - copies.get(uid, {}).get(d, 0)) for d, cnt in meals.get(uid, {}).items())
        saved = min(saved, n)
        rate = round(saved / n * 100) if n else None
        rows.append({
            "name": names.get(uid) or f"会員{uid[:4]}",
            "user_id_short": uid[:8],
            "analyses": n,
            "cost_yen": round(n * COST_PER_ANALYSIS_JPY),
            "saved": saved,
            "save_rate": rate,
            "level": ("low" if rate is not None and rate < ANALYSIS_SAVE_RATE_LOW
                      else "mid" if rate is not None and rate < ANALYSIS_SAVE_RATE_MID else "ok"),
            "goal": goals.get(uid) or None,
            "weight": _ranking_weight_trend(weights.get(uid, []), first.isoformat()),
        })
    rows.sort(key=lambda r: (-r["analyses"], r["save_rate"] if r["save_rate"] is not None else 101))
    total_n = sum(analyses.values())
    total_saved = sum(r["saved"] for r in rows)
    return {
        "days": days, "from": first.isoformat(), "to": today.isoformat(),
        "cost_per_analysis": COST_PER_ANALYSIS_JPY,
        "low_rate": ANALYSIS_SAVE_RATE_LOW, "mid_rate": ANALYSIS_SAVE_RATE_MID,
        "members": len(rows),
        "total_analyses": total_n,
        "total_cost_yen": round(total_n * COST_PER_ANALYSIS_JPY),
        "total_saved": total_saved,
        "total_save_rate": round(total_saved / total_n * 100) if total_n else None,
        "rows": rows[:top],
    }


@app.route("/api/admin/analysis-ranking")
@_admin_required
def admin_analysis_ranking():
    """【管理者専用】AI解析回数ランキング（直近30日・上位20人）。"""
    try:
        return jsonify(_analysis_ranking())
    except Exception as e:
        app.logger.error("analysis ranking failed: %s", e)
        return jsonify({"error": "集計に失敗しました。時間をおいてお試しください。"}), 500


# ══════════════════════════════════════════════════════════════
#  解析モデルの比較・切り替え（オーナー指示 2026-11-28：「Sonnet 5.5 が同じ以上の精度なら、そのまま乗り換えて」）
#  直近（daily_meals は5日分）の会員の実際の写真を、Sonnet 5 と 5.5 の両方で同じ指示（ANALYSIS_PROMPT）で解析し、
#  管理画面に並べる。オーナーが写真を見て「どちらが近いか」を付け、同じ以上なら「5.5 に切り替える」を押す。
#  ・解析は別スレッド（長いリクエストにしない）。結果は settings に保存（写真そのものは保存せず、表示のときに読み直す）
#  ・費用：1枚につき2回の解析（20枚で約40回・およそ150円）。会員の画面には何も出ない
# ══════════════════════════════════════════════════════════════
MODEL_COMPARE_KEY = "model-compare-latest"
MODEL_COMPARE_GRADES_KEY = "model-compare-grades"
MODEL_COMPARE_SIZE = 20
MODEL_COMPARE_PER_USER = 3          # 1人に偏らないように
MODEL_COMPARE_STALE_SEC = 5 * 60    # 進み（updated_at）がこれより止まった「実行中」は中断とみなす（1枚は長くても約2分）
MODEL_LABELS = {"claude-sonnet-5": "Sonnet 5", "claude-sonnet-5-5": "Sonnet 5.5"}
_model_compare_lock = threading.Lock()
_model_compare_grade_lock = threading.Lock()   # 判定の読み出し〜保存を一体に（続けて押しても前の判定が消えない）
_model_compare_running = {"on": False}
_MEAL_KEYS = ("food", "breakfast", "lunch", "dinner", "snack")


def _iter_photo_items(payload):
    for key in _MEAL_KEYS:
        for item in ((payload or {}).get(key) or {}).get("items") or []:
            if not isinstance(item, dict):
                continue
            src = item.get("previewSrc")
            if (isinstance(src, str) and src.startswith("data:image") and isinstance(item.get("result"), dict)
                    and not item.get("isText") and not item.get("isCopy") and not item.get("isOil")):
                yield item


def _model_compare_samples(limit=MODEL_COMPARE_SIZE):
    """直近5日の写真の記録から、新しい順に limit 件（1人 MODEL_COMPARE_PER_USER 件まで）。"""
    since = (datetime.datetime.now(JST).date() - datetime.timedelta(days=5)).isoformat()
    conn = _get_conn()
    try:
        cur = conn.cursor()
        cur.execute(f"SELECT user_id, date, payload FROM daily_meals WHERE date >= {PH}", (since,))
        rows = cur.fetchall()
    finally:
        conn.close()
    cands = []
    for uid, dt, payload_str in rows:
        try:
            payload = json.loads(payload_str)
        except Exception:
            continue
        for item in _iter_photo_items(payload):
            res = item["result"]
            foods = [f for f in (res.get("foods") or []) if isinstance(f, dict)]
            cands.append({
                "uid": uid, "date": str(dt)[:10], "item_id": item.get("id"),
                "final_b": res.get("total_b_count"),
                "corrected": any("訂正反映" in str(f.get("reason") or "") for f in foods),
                "_src": item["previewSrc"],
            })
    cands.sort(key=lambda c: (c["date"], _num(c["item_id"])), reverse=True)
    out, per = [], {}
    for c in cands:
        if per.get(c["uid"], 0) >= MODEL_COMPARE_PER_USER:
            continue
        per[c["uid"]] = per.get(c["uid"], 0) + 1
        out.append(c)
        if len(out) >= limit:
            break
    return out


def _analyze_photo_with(client, model, src):
    """比較用：会員の写真（data URL）を指定のモデルで、写真解析と同じ指示で解析する。失敗しても例外を出さない。"""
    started = time.monotonic()
    try:
        head, b64 = src.split(",", 1)
        media = head[5:].split(";", 1)[0] or "image/jpeg"
        data, media = prepare_image_for_api(base64.b64decode(b64), media)
        res = create_and_parse(
            client, model=model, thinking=THINKING_OFF, allow_fallback=False,
            time_budget=ANALYZE_TOTAL_BUDGET_SEC, timeout=ANALYZE_TIMEOUT_SEC, max_tokens=ANALYZE_MAX_TOKENS,
            system=[{"type": "text", "text": ANALYSIS_PROMPT, "cache_control": {"type": "ephemeral"}}],
            messages=[{"role": "user", "content": [
                {"type": "image", "source": {"type": "base64", "media_type": media, "data": data}}]}],
        )
        foods = [f for f in (res.get("foods") or []) if isinstance(f, dict)]
        return {"b": res.get("total_b_count"), "sec": round(time.monotonic() - started, 1),
                "foods": [{"n": str(f.get("name") or "")[:30], "b": f.get("b_count")} for f in foods][:12]}
    except Exception as e:
        return {"error": type(e).__name__, "sec": round(time.monotonic() - started, 1)}


def _model_compare_load(key=MODEL_COMPARE_KEY):
    try:
        v = json.loads(_get_setting(key, "") or "{}")
        return v if isinstance(v, dict) else {}
    except Exception:
        return {}


def _model_compare_running_elsewhere(data):
    """保存された「実行中」が本当に進んでいるか。デプロイ・再起動で別スレッドが消えると updated_at が止まる。"""
    if data.get("status") != "running":
        return False
    try:
        last = datetime.datetime.fromisoformat(data.get("updated_at") or data.get("started_at"))
    except Exception:
        return False
    return (datetime.datetime.now(JST) - last).total_seconds() < MODEL_COMPARE_STALE_SEC


def _run_model_compare():
    now = lambda: datetime.datetime.now(JST).isoformat(timespec="seconds")
    data = {"status": "running", "started_at": now(), "models": list(ANALYSIS_MODEL_CHOICES), "items": []}
    data["updated_at"] = data["started_at"]
    try:
        client = get_client()
        if client is None:
            raise RuntimeError("APIキーが設定されていません")
        samples = _model_compare_samples()
        data["total"] = len(samples)
        _set_setting(MODEL_COMPARE_KEY, json.dumps(data, ensure_ascii=False))
        a, b = ANALYSIS_MODEL_CHOICES
        for smp in samples:
            src = smp.pop("_src")
            smp["a"] = _analyze_photo_with(client, a, src)
            smp["b"] = _analyze_photo_with(client, b, src)
            data["items"].append(smp)
            data["updated_at"] = now()
            _set_setting(MODEL_COMPARE_KEY, json.dumps(data, ensure_ascii=False))
        data.update(status="done", finished_at=now())
    except BaseException as e:   # ここで全部受け止める（管理画面に理由を出す）
        data.update(status="error", finished_at=now(), error=f"{type(e).__name__}: {str(e)[:200]}")
    finally:
        try:
            _set_setting(MODEL_COMPARE_KEY, json.dumps(data, ensure_ascii=False))
        except Exception:
            pass
        with _model_compare_lock:
            _model_compare_running["on"] = False


def _model_compare_summary(items, grades):
    """オーナーの判定の集計と、会員が訂正した記録（＝正解に近い）との差、時間・失敗の数。"""
    out = {"graded": 0, "a_better": 0, "b_better": 0, "same": 0, "a": {}, "b": {}}
    for i, it in enumerate(items):
        g = grades.get(str(i))
        if g in ("a", "b", "same"):
            out["graded"] += 1
            out[{"a": "a_better", "b": "b_better", "same": "same"}[g]] += 1
    for side in ("a", "b"):
        rs = [it.get(side) or {} for it in items]
        ok = [r for r in rs if isinstance(r.get("b"), (int, float))]
        secs = [r["sec"] for r in rs if isinstance(r.get("sec"), (int, float)) and "error" not in r]
        errs = [abs(it[side]["b"] - it["final_b"]) for it in items
                if it.get("corrected") and isinstance((it.get(side) or {}).get("b"), (int, float))
                and isinstance(it.get("final_b"), (int, float))]
        out[side] = {"done": len(ok), "errors": len(rs) - len(ok),
                     "avg_sec": round(sum(secs) / len(secs), 1) if secs else None,
                     "corrected_n": len(errs),
                     "corrected_mae": round(sum(errs) / len(errs), 2) if errs else None}
    return out


@app.route("/api/admin/model-compare", methods=["GET"])
@_admin_required
def admin_model_compare():
    """【管理者専用】解析モデルの比較結果と、いま使っているモデル。"""
    data = _model_compare_load()
    # 途中で止まった（デプロイ・再起動で別スレッドが消えた）ものは、画面では中断として出す（もう一度始められる）
    if (data.get("status") == "running" and not _model_compare_running["on"]
            and not _model_compare_running_elsewhere(data)):
        data = dict(data, status="error", error="途中で止まりました（サーバーの再起動など）。もう一度始めてください。")
    grades_doc = _model_compare_load(MODEL_COMPARE_GRADES_KEY)
    grades = grades_doc.get("g") if grades_doc.get("run") == data.get("started_at") else {}
    grades = grades if isinstance(grades, dict) else {}
    items = data.get("items") or []
    # 写真は保存していないので、まだ残っている（5日以内の）ものだけ読み直して添える
    srcs = {}
    keys = {(it.get("uid"), it.get("date")) for it in items}
    if keys:
        try:
            conn = _get_conn()
            try:
                cur = conn.cursor()
                for uid, dt in keys:
                    cur.execute(f"SELECT payload FROM daily_meals WHERE user_id={PH} AND date={PH}", (uid, dt))
                    row = cur.fetchone()
                    if not row:
                        continue
                    for item in _iter_photo_items(json.loads(row[0])):
                        srcs[(uid, dt, item.get("id"))] = item["previewSrc"]
            finally:
                conn.close()
        except Exception as e:
            app.logger.warning("model compare photos skipped: %s", e)
    view = [{k: v for k, v in it.items() if k != "uid"} | {"src": srcs.get((it.get("uid"), it.get("date"), it.get("item_id")))}
            for it in items]
    return jsonify({
        "current": _analysis_model(), "choices": list(ANALYSIS_MODEL_CHOICES), "labels": MODEL_LABELS,
        "size": MODEL_COMPARE_SIZE,
        "compare": {k: v for k, v in data.items() if k != "items"} | {"items": view},
        "grades": grades, "summary": _model_compare_summary(items, grades),
    })


@app.route("/api/admin/model-compare/start", methods=["POST"])
@_admin_required
def admin_model_compare_start():
    with _model_compare_lock:
        if _model_compare_running["on"] or _model_compare_running_elsewhere(_model_compare_load()):
            return jsonify({"error": "比較テストを実行中です。終わるまでお待ちください。"}), 409
        _model_compare_running["on"] = True
    threading.Thread(target=_run_model_compare, daemon=True).start()
    return jsonify({"ok": True}), 202


@app.route("/api/admin/model-compare/grade", methods=["POST"])
@_admin_required
def admin_model_compare_grade():
    body = request.get_json(silent=True) or {}
    pick = body.get("pick")
    try:
        i = int(body.get("i"))
    except (TypeError, ValueError):
        return jsonify({"error": "番号が正しくありません"}), 400
    if pick not in ("a", "b", "same", ""):
        return jsonify({"error": "判定が正しくありません"}), 400
    with _model_compare_grade_lock:   # 本番は1ワーカー・複数スレッド（render.yaml）なので、このロックで足りる
        run = _model_compare_load().get("started_at")
        # 画面に出していた比較と、いまの比較が同じときだけ受け付ける（古い画面の判定を別の写真に付けない）
        if body.get("run") != run:
            return jsonify({"error": "比較テストが新しくなりました。画面を読み込み直してください。"}), 409
        doc = _model_compare_load(MODEL_COMPARE_GRADES_KEY)
        grades = doc.get("g") if doc.get("run") == run and isinstance(doc.get("g"), dict) else {}
        if pick:
            grades[str(i)] = pick
        else:
            grades.pop(str(i), None)
        _set_setting(MODEL_COMPARE_GRADES_KEY, json.dumps({"run": run, "g": grades}))
    return jsonify({"ok": True, "grades": grades})


@app.route("/api/admin/analysis-model", methods=["POST"])
@_admin_required
def admin_analysis_model():
    """【管理者専用】解析に使うモデルを切り替える（全ての解析に30秒以内に効く）。"""
    model = str((request.get_json(silent=True) or {}).get("model") or "")
    if model not in ANALYSIS_MODEL_CHOICES:
        return jsonify({"error": "選べないモデルです"}), 400
    _set_setting(ANALYSIS_MODEL_SETTING_KEY, model)
    _analysis_model_cache.update(v=None, at=0.0)
    return jsonify({"ok": True, "current": _analysis_model()})


@app.route("/api/admin/feature-usage")
@_admin_required
def admin_feature_usage():
    """ダッシュボード用：機能別の利用状況（どの機能が実際に使われているか）。"""
    return jsonify(_collect_feature_usage())


def _collect_feature_usage():
    """機能別の利用状況を集計して返す（ダッシュボードと開発提案で共用）。

    ・体重／運動／日記／食事記録／解析回数は全期間保持されるため直近30日で正確に集計できる。
    ・食事の種別内訳（写真／文章／手動B／コピーご飯）は daily_meals が MEALS_RETAIN_DAYS 日で
      自動削除されるため、その保持期間ぶんだけを対象にする（母数が違う点を画面側で明示する）。
    """
    days = 30
    now = datetime.datetime.now(JST)
    date_start = (now - datetime.timedelta(days=days)).strftime("%Y-%m-%d")
    ts_start   = f"{date_start}T00:00:00"
    meal_days_window = MEALS_RETAIN_DAYS
    meal_date_start  = (now - datetime.timedelta(days=meal_days_window)).strftime("%Y-%m-%d")

    conn = _get_conn()
    try:
        cur = conn.cursor()

        def _uid_stats(table, date_col="date"):
            """(ユニークユーザー数, 延べ記録数, 参加ユーザーIDの集合) を返す。"""
            cur.execute(
                f"SELECT user_id, COUNT(*) FROM {table} WHERE {date_col}>={PH} GROUP BY user_id",
                (date_start,),
            )
            rows = cur.fetchall()
            uids = {r[0] for r in rows}
            return len(uids), sum(r[1] for r in rows), uids

        b_users, b_records, b_uids = _uid_stats("daily_b_count")
        w_users, w_records, w_uids = _uid_stats("daily_weight")
        e_users, e_records, e_uids = _uid_stats("daily_exercise")
        d_users, d_records, d_uids = _uid_stats("daily_diary")

        # 解析（AI）実行回数：写真・文章の合計。usage_log は created_at がISO文字列。
        cur.execute(
            f"SELECT user_id, COUNT(*) FROM usage_log WHERE created_at>={PH} GROUP BY user_id",
            (ts_start,),
        )
        rows = cur.fetchall()
        analyze_uids = {r[0] for r in rows}
        analyze_users, analyze_records = len(analyze_uids), sum(r[1] for r in rows)

        # 日記の中身（平均文字数）— 「意外と使われているか」を見るための補助指標
        cur.execute(
            f"SELECT diary FROM daily_diary WHERE date>={PH}",
            (date_start,),
        )
        diary_texts = [r[0] or "" for r in cur.fetchall()]
        diary_avg_len = round(sum(len(t) for t in diary_texts) / len(diary_texts), 1) if diary_texts else 0

        # プロフィール設定（目標・性別・表示名のいずれかを設定した人）
        prof_users = 0
        try:
            cur.execute(
                """SELECT COUNT(*) FROM user_profile
                   WHERE (goal IS NOT NULL AND goal <> '')
                      OR (gender IS NOT NULL AND gender <> '')
                      OR (display_name IS NOT NULL AND display_name <> '')"""
            )
            prof_users = cur.fetchone()[0] or 0
        except Exception:
            pass

        # 修正希望・ご要望（送信した人）
        fb_users = fb_records = 0
        try:
            cur.execute(
                f"SELECT user_id, COUNT(*) FROM feedback WHERE created_at>={PH} GROUP BY user_id",
                (ts_start,),
            )
            rows = cur.fetchall()
            fb_users, fb_records = len({r[0] for r in rows}), sum(r[1] for r in rows)
        except Exception:
            pass

        # ── 食事の種別内訳（保持期間ぶんのみ） ──
        cur.execute(
            f"SELECT user_id, date, payload FROM daily_meals WHERE date>={PH}",
            (meal_date_start,),
        )
        meal_rows = cur.fetchall()
    finally:
        conn.close()

    MEAL_KEYS = ("food", "breakfast", "lunch", "dinner", "snack")
    types = {
        "photo":    {"label": "📷 写真で記録",     "users": set(), "records": 0},
        "text":     {"label": "✏️ 文章で記録",     "users": set(), "records": 0},
        "copy":     {"label": "🍚 コピーご飯",     "users": set(), "records": 0},
    }
    meal_type_uids = set()
    for uid, _dt, payload_str in meal_rows:
        try:
            payload = json.loads(payload_str)
        except Exception:
            continue
        if not isinstance(payload, dict):
            continue
        for k in MEAL_KEYS:
            sec = payload.get(k)
            if not isinstance(sec, dict):
                continue
            for it in (sec.get("items") or []):
                if not isinstance(it, dict) or not it.get("result"):
                    continue
                # 廃止した「Bだけ追加」(isOil) の記録は記録方法の内訳に出さない（ACTION_KINDS_SHOWN と同じ理由）
                if it.get("isOil"):
                    continue
                # 判定順：コピーご飯 → 文章 → 写真（フラグが無いものは写真扱い）
                if it.get("isCopy"):
                    key = "copy"
                elif it.get("isText"):
                    key = "text"
                else:
                    key = "photo"
                types[key]["users"].add(uid)
                types[key]["records"] += 1
                meal_type_uids.add(uid)

    # 直近30日に何らかの記録があった人（＝利用率の母数）
    active_uids = b_uids | w_uids | e_uids | d_uids | analyze_uids
    active_users = len(active_uids)

    def _pct(n):
        return round(n / active_users * 100) if active_users else 0

    features = [
        {"key": "meal",     "label": "🍽️ 食事の記録（Bカウント）", "users": b_users,       "records": b_records,       "pct": _pct(b_users)},
        {"key": "analyze",  "label": "🤖 AI解析（写真・文章）",      "users": analyze_users, "records": analyze_records, "pct": _pct(analyze_users)},
        {"key": "weight",   "label": "⚖️ 体重の記録",               "users": w_users,       "records": w_records,       "pct": _pct(w_users)},
        {"key": "exercise", "label": "🏃 運動の記録",               "users": e_users,       "records": e_records,       "pct": _pct(e_users)},
        {"key": "diary",    "label": "📝 ひとこと日記",             "users": d_users,       "records": d_records,       "pct": _pct(d_users)},
        {"key": "profile",  "label": "⚙️ プロフィール設定",         "users": prof_users,    "records": prof_users,      "pct": _pct(prof_users)},
        {"key": "feedback", "label": "✉️ 修正希望・ご要望",         "users": fb_users,      "records": fb_records,      "pct": _pct(fb_users)},
    ]
    features.sort(key=lambda f: (-f["users"], -f["records"]))

    meal_total = sum(t["records"] for t in types.values()) or 0
    meal_types = [
        {
            "key": k,
            "label": v["label"],
            "users": len(v["users"]),
            "records": v["records"],
            "pct": round(v["records"] / meal_total * 100) if meal_total else 0,
        }
        for k, v in types.items()
    ]
    meal_types.sort(key=lambda t: -t["records"])

    return {
        "period_days":      days,
        "active_users":     active_users,
        "features":         features,
        "meal_period_days": meal_days_window,
        "meal_type_users":  len(meal_type_uids),
        "meal_types":       meal_types,
        "diary": {
            "users":       d_users,
            "records":     d_records,
            "avg_len":     diary_avg_len,
            "avg_days":    round(d_records / d_users, 1) if d_users else 0,
        },
    }


@app.route("/api/admin/users")
@_admin_required
def admin_users():
    conn = _get_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            """SELECT user_id, COUNT(*) AS days, AVG(b_count) AS avg_b, MAX(date) AS last_active
               FROM daily_b_count GROUP BY user_id ORDER BY last_active DESC"""
        )
        b_stats = {
            row[0]: {
                "days": row[1],
                "avg_b": round(float(row[2]), 2) if row[2] is not None else None,
                "last_active": row[3],
            }
            for row in cur.fetchall()
        }

        cur.execute(
            "SELECT user_id, COUNT(*) FROM usage_log GROUP BY user_id"
        )
        analysis_counts = {row[0]: row[1] for row in cur.fetchall()}

        # 目標(goal)も取得（旧スキーマにgoal列が無い場合に備えて分岐）
        try:
            cur.execute("SELECT user_id, display_name, is_vip, goal FROM user_profile")
            profiles = {
                row[0]: {"display_name": row[1], "is_vip": bool(row[2]), "goal": row[3]}
                for row in cur.fetchall()
            }
        except Exception:
            cur.execute("SELECT user_id, display_name, is_vip FROM user_profile")
            profiles = {
                row[0]: {"display_name": row[1], "is_vip": bool(row[2]), "goal": None}
                for row in cur.fetchall()
            }

        # 各会員の「開始時期の体重」と「最新の体重」を集計（daily_weightの最古・最新）
        cur.execute("SELECT user_id, date, weight FROM daily_weight ORDER BY user_id, date")
        weight_by_user: dict = {}
        for uid_w, dt_w, wt_w in cur.fetchall():
            rec = weight_by_user.setdefault(uid_w, {})
            if "initial" not in rec:
                rec["initial"] = float(wt_w)
                rec["start_date"] = dt_w
            rec["latest"] = float(wt_w)
            rec["latest_date"] = dt_w
            rec["count"] = rec.get("count", 0) + 1
    finally:
        conn.close()

    GOAL_LABELS = {"cut": "減量希望", "maintain": "体重維持", "bulk": "増量希望"}

    all_ids = set(b_stats.keys()) | set(analysis_counts.keys()) | set(profiles.keys())
    users = []
    for uid in all_ids:
        bs = b_stats.get(uid, {})
        pf = profiles.get(uid, {})
        wr = weight_by_user.get(uid, {})
        initial_w = wr.get("initial")
        latest_w  = wr.get("latest")
        change = round(latest_w - initial_w, 1) if (initial_w is not None and latest_w is not None) else None
        goal = pf.get("goal")
        users.append({
            "user_id": uid,
            "user_id_short": uid[:8] + "…",
            "display_name": pf.get("display_name"),
            "is_vip": pf.get("is_vip", False),
            "goal": goal,
            "goal_label": GOAL_LABELS.get(goal, "未設定"),
            "days_recorded": bs.get("days", 0),
            "avg_b_count": bs.get("avg_b"),
            "analyses_count": analysis_counts.get(uid, 0),
            "last_active": bs.get("last_active", ""),
            "initial_weight": initial_w,
            "latest_weight": latest_w,
            "weight_start_date": wr.get("start_date"),
            # 名前検索で「通算で何kgやせたか」を出すため（オーナー指示 2026-10-25）
            "weight_latest_date": wr.get("latest_date"),
            "weight_records": wr.get("count", 0),
            "weight_change": change,
        })

    # 並び順：減量希望なのに痩せていない人（体重が減っていない）を最上位にする。
    #  tier 0 … 減量希望 かつ 体重変化が判明していて 0以上（増えた/変わらない）＝要注目
    #  tier 1 … 減量希望 かつ 体重が減っている（変化<0）
    #  tier 2 … 減量希望 だが体重データがまだ無い
    #  tier 3 … それ以外（体重維持・増量・目標未設定）
    # 同tier内は、体重変化が大きい（増えている）順→記録が新しい順。
    def _sort_key(u):
        g = u["goal"]
        ch = u["weight_change"]
        if g == "cut" and ch is not None and ch >= 0:
            tier = 0
        elif g == "cut" and ch is not None and ch < 0:
            tier = 1
        elif g == "cut":
            tier = 2
        else:
            tier = 3
        change_rank = -(ch if ch is not None else -9999)  # 増えているほど上
        return (tier, change_rank)
    # 先に「最終利用が新しい順」で並べ、その後に安定ソートで tier / 体重変化を優先する
    users.sort(key=lambda x: x["last_active"] or "", reverse=True)
    users.sort(key=_sort_key)

    return jsonify({"users": users})


def _save_display_name(uid, name):
    """表示名（ニックネーム）を保存する。管理画面・レポートはこの名前で出す。"""
    ts = datetime.datetime.now(JST).isoformat()
    with _db_lock:
        conn = _get_conn()
        try:
            cur = conn.cursor()
            if USE_PG:
                cur.execute(
                    """INSERT INTO user_profile (user_id, display_name, updated_at)
                       VALUES (%s, %s, %s)
                       ON CONFLICT (user_id) DO UPDATE SET display_name=%s, updated_at=%s""",
                    (uid, name, ts, name, ts)
                )
            else:
                cur.execute(
                    """INSERT INTO user_profile (user_id, display_name, updated_at)
                       VALUES (?, ?, ?)
                       ON CONFLICT(user_id) DO UPDATE SET display_name=excluded.display_name, updated_at=excluded.updated_at""",
                    (uid, name, ts)
                )
            conn.commit()
        finally:
            conn.close()


@app.route("/api/profile", methods=["POST"])
def api_profile():
    """会員がアプリの設定画面で入力した表示名を保存（スタッフ確認用）。
    性別・目標（減量/維持/増量）が付いていれば、レポートの目的別集計用に合わせて保存する。"""
    data = request.get_json(silent=True) or {}
    uid  = (data.get("user_id") or "").strip()
    name = (data.get("display_name") or "").strip()[:30]
    if not uid:
        return jsonify({"error": "パラメータ不足"}), 400

    if name:
        _save_display_name(uid, name)
    _save_user_goal(uid, data.get("gender") or "", data.get("goal") or "")
    _save_user_height(uid, data.get("height_cm"))
    return jsonify({"ok": True})


@app.route("/api/profile", methods=["GET"])
def api_profile_get():
    """端末連携時に、連携先アカウントのプロフィールを取得する。"""
    uid = (request.args.get("user_id") or "").strip()
    if not uid:
        return jsonify({"error": "パラメータ不足"}), 400
    conn = _get_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            f"SELECT display_name, gender, goal FROM user_profile WHERE user_id={PH}",
            (uid,)
        )
        row = cur.fetchone()
    finally:
        conn.close()
    if not row:
        return jsonify({"display_name": None, "gender": None, "goal": None})
    return jsonify({"display_name": row[0], "gender": row[1], "goal": row[2]})


# ═══════════════════════════════════════════
#  端末連携（デスクトップ⇔スマホで同じ記録を共有）
#  片方の端末で6桁コードを発行し、もう片方で入力すると
#  同じユーザーIDになり、記録が全端末で共有される。
# ═══════════════════════════════════════════
LINK_CODE_TTL_MIN = 10


@app.route("/api/link-code", methods=["POST"])
def api_link_code():
    """連携コードを発行する（10分間有効）。"""
    data = request.get_json(silent=True) or {}
    uid = (data.get("user_id") or "").strip()
    if not uid:
        return jsonify({"error": "パラメータ不足"}), 400

    now = datetime.datetime.now(JST)
    expires = (now + datetime.timedelta(minutes=LINK_CODE_TTL_MIN)).isoformat()
    with _db_lock:
        conn = _get_conn()
        try:
            cur = conn.cursor()
            # 期限切れコードを掃除
            cur.execute(f"DELETE FROM link_codes WHERE expires_at < {PH}", (now.isoformat(),))
            # 衝突しない6桁コードを生成
            code = None
            for _ in range(20):
                candidate = f"{secrets.randbelow(1000000):06d}"
                cur.execute(f"SELECT 1 FROM link_codes WHERE code={PH}", (candidate,))
                if not cur.fetchone():
                    code = candidate
                    break
            if not code:
                conn.commit()
                return jsonify({"error": "コードの発行に失敗しました。もう一度お試しください。"}), 500
            cur.execute(
                f"INSERT INTO link_codes (code, user_id, expires_at) VALUES ({PH}, {PH}, {PH})",
                (code, uid, expires)
            )
            conn.commit()
        finally:
            conn.close()
    return jsonify({"code": code, "expires_minutes": LINK_CODE_TTL_MIN})


@app.route("/api/link-redeem", methods=["POST"])
def api_link_redeem():
    """連携コードを使って、コード発行元のユーザーIDを取得する。"""
    data = request.get_json(silent=True) or {}
    code = (data.get("code") or "").strip()
    if not code:
        return jsonify({"error": "コードを入力してください"}), 400

    now_iso = datetime.datetime.now(JST).isoformat()
    conn = _get_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            f"SELECT user_id, expires_at FROM link_codes WHERE code={PH}",
            (code,)
        )
        row = cur.fetchone()
        if not row or row[1] < now_iso:
            return jsonify({"error": "コードが見つからないか、期限切れです。もう一度発行してください。"}), 404
        uid = row[0]
        cur.execute(
            f"SELECT display_name, gender, goal FROM user_profile WHERE user_id={PH}",
            (uid,)
        )
        prof = cur.fetchone()
    finally:
        conn.close()
    return jsonify({
        "user_id": uid,
        "profile": {
            "display_name": prof[0] if prof else None,
            "gender":       prof[1] if prof else None,
            "goal":         prof[2] if prof else None,
        },
    })


@app.route("/api/admin/users/<user_id>/vip", methods=["POST"])
@_admin_required
def admin_set_vip(user_id):
    data = request.get_json(silent=True) or {}
    is_vip = bool(data.get("is_vip"))
    ts = datetime.datetime.now(JST).isoformat()
    with _db_lock:
        conn = _get_conn()
        try:
            cur = conn.cursor()
            if USE_PG:
                cur.execute(
                    """INSERT INTO user_profile (user_id, is_vip, updated_at)
                       VALUES (%s, %s, %s)
                       ON CONFLICT (user_id) DO UPDATE SET is_vip=%s, updated_at=%s""",
                    (user_id, is_vip, ts, is_vip, ts)
                )
            else:
                cur.execute(
                    """INSERT INTO user_profile (user_id, is_vip, updated_at)
                       VALUES (?, ?, ?)
                       ON CONFLICT(user_id) DO UPDATE SET is_vip=excluded.is_vip, updated_at=excluded.updated_at""",
                    (user_id, is_vip, ts)
                )
            conn.commit()
        finally:
            conn.close()
    return jsonify({"ok": True, "is_vip": is_vip})


@app.route(f"{ADMIN_BASE}/user/<user_id>")
def admin_user_page(user_id):
    # ダッシュボードと同様、ページは認証なしで表示しデータAPI側で認証する
    return render_template("admin_user.html", user_id=user_id, admin_base=ADMIN_BASE)


@app.route("/api/admin/user/<user_id>/detail")
@_admin_required
def admin_user_detail(user_id):
    """ユーザー詳細のうち“軽い”データ（プロフィール・体重/Bカウント/運動グラフ・
    コメント）を返す。食事写真（base64サムネで重い）は含めず、別APIで遅延取得する。
    これでページ上部のグラフが即表示され、写真の読み込みを待たずに済む。"""
    conn = _get_conn()
    try:
        cur = conn.cursor()

        cur.execute(f"SELECT display_name, is_vip, height_cm FROM user_profile WHERE user_id={PH}", (user_id,))
        row = cur.fetchone()
        display_name = row[0] if row else None
        is_vip = bool(row[1]) if row else False
        height_cm = None
        if row and row[2] not in (None, ""):
            try:
                height_cm = float(row[2])
            except (TypeError, ValueError):
                height_cm = None

        cur.execute(
            f"SELECT date, weight FROM daily_weight WHERE user_id={PH} ORDER BY date",
            (user_id,),
        )
        weight = [{"date": r[0], "weight": r[1]} for r in cur.fetchall()]

        cur.execute(
            f"SELECT date, b_count FROM daily_b_count WHERE user_id={PH} ORDER BY date",
            (user_id,),
        )
        b_count = [{"date": r[0], "b_count": r[1]} for r in cur.fetchall()]

        cur.execute(
            f"SELECT date, ex_b_count FROM daily_exercise WHERE user_id={PH} ORDER BY date",
            (user_id,),
        )
        exercise = [{"date": r[0], "ex_b_count": r[1]} for r in cur.fetchall()]

        cur.execute(
            f"SELECT id, date, comment, created_at FROM staff_comments WHERE user_id={PH} ORDER BY date DESC, created_at DESC",
            (user_id,),
        )
        comments = [
            {"id": r[0], "date": r[1], "comment": r[2], "created_at": r[3]}
            for r in cur.fetchall()
        ]

        # 食事写真（base64）は別APIで遅延取得するが、タンパク質・野菜の1日累計は
        # “数値だけ”の軽いデータなので、全日ぶんをここで集計してすぐ表示できるようにする。
        # （写真は返さず payload から合計だけ計算するので通信・描画は軽いまま）
        cur.execute(
            f"SELECT date, payload FROM daily_meals WHERE user_id={PH} ORDER BY date DESC",
            (user_id,),
        )
        nut_rows = cur.fetchall()
    finally:
        conn.close()

    MEAL_KEYS = ("food", "breakfast", "lunch", "dinner", "snack")
    nutrition = []  # 日別のタンパク質・野菜の累計（全期間・1日の合計摂取量）
    for dt, payload_str in nut_rows:
        try:
            payload = json.loads(payload_str)
        except Exception:
            continue
        day_protein = 0.0
        day_veg = 0.0
        has_result = False
        for key in MEAL_KEYS:
            for item in payload.get(key, {}).get("items", []):
                res = item.get("result")
                if not isinstance(res, dict):
                    continue
                foods = res.get("foods") or []
                p = res.get("total_protein_g")
                day_protein += float(p) if isinstance(p, (int, float)) else sum(
                    float(f.get("protein_g") or 0) for f in foods
                )
                v = res.get("total_veg_g")
                day_veg += float(v) if isinstance(v, (int, float)) else sum(
                    float(f.get("veg_g") or 0) for f in foods
                )
                has_result = True
        if has_result:
            nutrition.append({
                "date": dt,
                "protein_g": round(day_protein),
                "veg_g": round(day_veg),
            })
    meal_days = len(nut_rows)

    return jsonify({
        "display_name": display_name,
        "is_vip": is_vip,
        "height_cm": height_cm,
        "weight": weight,
        "b_count": b_count,
        "exercise": exercise,
        "comments": comments,
        "meal_days": meal_days,
        "nutrition": nutrition,
    })


@app.route("/api/admin/user/<user_id>/meals")
@_admin_required
def admin_user_meals(user_id):
    """食事写真（base64サムネを含む重いデータ）を日付の新しい順に返す。
    ?limit=N&offset=M で分割取得でき、詳細ページの写真セクションを遅延ロードする。"""
    try:
        limit = min(60, max(1, int(request.args.get("limit", 30))))
    except (TypeError, ValueError):
        limit = 30
    try:
        offset = max(0, int(request.args.get("offset", 0)))
    except (TypeError, ValueError):
        offset = 0

    conn = _get_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            f"""SELECT date, payload FROM daily_meals WHERE user_id={PH}
               ORDER BY date DESC LIMIT {PH} OFFSET {PH}""",
            (user_id, limit, offset),
        )
        meal_rows = cur.fetchall()
    finally:
        conn.close()

    MEAL_KEYS = ("food", "breakfast", "lunch", "dinner", "snack")
    meals = []
    for dt, payload_str in meal_rows:
        try:
            payload = json.loads(payload_str)
        except Exception:
            continue
        items = []
        day_protein = 0.0
        day_veg = 0.0
        day_b = 0.0
        for key in MEAL_KEYS:
            for item in payload.get(key, {}).get("items", []):
                res = item.get("result")
                if not res and not item.get("isText"):
                    continue
                items.append({
                    "previewSrc": item.get("previewSrc"),
                    "isText": item.get("isText", False),
                    "text": item.get("text"),
                    "result": res,
                })
                # その日の全食事の総タンパク質・総野菜・B合計を合算（写真ギャラリーの日付見出しに表示）。
                # total値が無い旧データは各食材のprotein_g/veg_gを合計してフォールバック。
                if isinstance(res, dict):
                    foods = res.get("foods") or []
                    p = res.get("total_protein_g")
                    day_protein += float(p) if isinstance(p, (int, float)) else sum(
                        float(f.get("protein_g") or 0) for f in foods
                    )
                    v = res.get("total_veg_g")
                    day_veg += float(v) if isinstance(v, (int, float)) else sum(
                        float(f.get("veg_g") or 0) for f in foods
                    )
                    b = res.get("total_b_count")
                    if isinstance(b, (int, float)):
                        day_b += float(b)
        if items:
            meals.append({
                "date": dt,
                "items": items,
                "protein_g": round(day_protein),
                "veg_g": round(day_veg),
                "b_count": round(day_b, 2),
            })

    return jsonify({"meals": meals, "limit": limit, "offset": offset, "has_more": len(meal_rows) == limit})


@app.route("/api/admin/user/<user_id>/comment", methods=["POST"])
@_admin_required
def admin_add_comment(user_id):
    data = request.get_json(silent=True) or {}
    date    = (data.get("date") or "").strip()
    comment = (data.get("comment") or "").strip()
    if not date or not comment:
        return jsonify({"error": "パラメータ不足"}), 400

    ts = datetime.datetime.now(JST).isoformat()
    with _db_lock:
        conn = _get_conn()
        try:
            cur = conn.cursor()
            cur.execute(
                f"INSERT INTO staff_comments (user_id, date, comment, created_at) VALUES ({PH}, {PH}, {PH}, {PH})",
                (user_id, date, comment, ts),
            )
            conn.commit()
        finally:
            conn.close()
    return jsonify({"ok": True})


@app.route("/api/admin/user/<user_id>/comment/<int:comment_id>", methods=["DELETE"])
@_admin_required
def admin_delete_comment(user_id, comment_id):
    with _db_lock:
        conn = _get_conn()
        try:
            cur = conn.cursor()
            cur.execute(
                f"DELETE FROM staff_comments WHERE id={PH} AND user_id={PH}",
                (comment_id, user_id),
            )
            conn.commit()
        finally:
            conn.close()
    return jsonify({"ok": True})


# ── 性別・目標に合わせたアドバイス用コンテキスト ──────────────
# 判定基準（kcal/Bカウント計算）は変えず、advice欄だけ目標に寄せる。
_GOAL_ADVICE = {
    "female": {
        "cut":      "女性・減量目標（1日の目標Bカウントは4回以内）",
        "maintain": "女性・体重維持目標（1日の目標Bカウントは5〜6回）",
        "bulk":     "女性・増量目標（1日の目標Bカウントは6回以上）",
    },
    "male": {
        "cut":      "男性・減量目標（1日の目標Bカウントは6回以内）",
        "maintain": "男性・体重維持目標（1日の目標Bカウントは7〜8回）",
        "bulk":     "男性・増量目標（1日の目標Bカウントは8回以上）",
    },
}


def _advice_context(gender, goal):
    """ユーザーの性別・目標から、advice欄をパーソナライズする指示文を返す。未設定ならNone。"""
    desc = _GOAL_ADVICE.get(gender, {}).get(goal)
    if not desc:
        return None
    if goal == "cut":
        direction = (
            "この人は減量が目標です。advice欄では、B食材（高カロリーな食材）を"
            "減らす・量を控える・A食材に置き換える方向で、具体的かつ前向きに提案してください。"
        )
    elif goal == "bulk":
        direction = (
            "この人は増量が目標です。advice欄では、B食材をしっかり摂って"
            "増やす方向で、具体的かつ前向きに提案してください。"
        )
    else:
        direction = (
            "この人は体重維持が目標です。advice欄では、今のB食材の量・バランスを"
            "保つ方向で、具体的かつ前向きに提案してください。"
        )
    return (
        "━━━━━━━━━━━━━━━━━━━━━━━\n"
        "【このユーザーの目標】\n"
        f"{desc}\n"
        f"{direction}\n"
        "【重要】kcalやBカウントの判定基準は一切変更しないこと。変えるのはadvice欄の文面だけ。\n"
        "━━━━━━━━━━━━━━━━━━━━━━━"
    )


def _process_rss_mb():
    """このプロセスのメモリ使用量(MB)。Linux以外や取得失敗時は None。"""
    try:
        with open("/proc/self/status", encoding="utf-8") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    return round(int(line.split()[1]) / 1024, 1)
    except Exception:
        pass
    return None


def _credit_base_setting():
    """管理画面で登録された「基準日の残高」を返す。未登録なら (None, None)。"""
    date_s = (_get_setting("credit_base_date", "") or "").strip()
    amt_s  = (_get_setting("credit_base_usd", "") or "").strip()
    try:
        datetime.date.fromisoformat(date_s)
        return date_s, float(amt_s)
    except (ValueError, TypeError):
        return None, None


@app.route("/api/admin/member-gate", methods=["GET", "POST"])
@_admin_required
def admin_member_gate():
    """合言葉の確認・変更と、認証済み端末数の確認。"""
    if request.method == "POST":
        data = request.get_json(silent=True) or {}
        new = str(data.get("password") or "").strip()
        if len(new) < 3:
            return jsonify({"error": "パスワードは3文字以上にしてください"}), 400
        _set_setting(MEMBER_PASSWORD_KEY, new)
        return jsonify({"ok": True, "password": new})

    try:
        conn = _get_conn()
        try:
            cur = conn.cursor()
            cur.execute("SELECT COUNT(*) FROM member_devices")
            devices = int(cur.fetchone()[0])
            cur.execute("SELECT COUNT(*) FROM email_accounts")
            accounts = int(cur.fetchone()[0])
        finally:
            conn.close()
    except Exception:
        devices = accounts = None
    return jsonify({
        "password":    _member_password(),
        "gate_active": _member_gate_active(),
        "start_date":  MEMBER_GATE_START,
        "devices":     devices,
        "accounts":    accounts,
        "ends_with_billing": True,
    })


@app.route("/api/admin/member-gate/revoke-all", methods=["POST"])
@_admin_required
def admin_member_gate_revoke_all():
    """全端末の通行証を無効にする（合言葉が外部に広まったときの手当て）。
    次に使うときに全員がもう一度入力することになるため、実行前に画面側で確認する。"""
    with _db_lock:
        conn = _get_conn()
        try:
            cur = conn.cursor()
            cur.execute("DELETE FROM member_devices")
            conn.commit()
        finally:
            conn.close()
    return jsonify({"ok": True})


def _refresh_nutrition_kcal():
    """kcal がまだ入っていない日を、残っている明細から計算し直す。

    kcal・Bカウントの列は後から足したため、それ以前に作られた行は NULL のまま。
    明細(daily_meals)が残っている日（直近5日＋VIP会員）だけは取り戻せる。
    一度埋まれば次からは対象にならないので、2回目以降はほぼ何もしない。"""
    ts = datetime.datetime.now(JST).isoformat()
    with _db_lock:
        conn = _get_conn()
        try:
            cur = conn.cursor()
            cur.execute(
                """SELECT m.user_id, m.date, m.payload FROM daily_meals m
                   LEFT JOIN daily_nutrition n ON n.user_id = m.user_id AND n.date = m.date
                   WHERE n.user_id IS NULL OR n.kcal IS NULL OR n.dish_count IS NULL
                         OR n.sweet_bonus IS NULL""")
            rows = cur.fetchall()
            for uid, date, payload in rows:
                _save_daily_nutrition(cur, uid, date, payload, ts)
            conn.commit()
            return len(rows)
        finally:
            conn.close()


# ══════════════════════════════════════════════════════════════
#  減量群 vs 増量群 の食事比較（オーナー指示 2026-09-29）
#  「減量できている人とできていない人で、何が具体的に違うのか」を
#  摂取カロリー・野菜・タンパク質などで t 検定して示す。
#  その日の食事が3食に満たない日は、記録漏れの可能性が高いので除外する。
# ══════════════════════════════════════════════════════════════
DIET_ANALYSIS_WEIGHT_DAYS   = 60   # 体重の傾きを見る期間（日）
DIET_ANALYSIS_MIN_MEALS     = 3    # 1日にこの数以上の食事を記録した日だけを使う（オーナー指示）
DIET_ANALYSIS_MIN_SPAN_DAYS = 7    # 体重の傾きを出すのに最低限必要な記録の幅（日）
DIET_ANALYSIS_SMALL_N       = 5    # 1群がこの人数未満なら「参考程度」と明示する

# 比べる項目：(キー, 表示名, 単位, 小数桁)
DIET_METRICS = (
    ("kcal",      "摂取カロリー", "kcal", 0),
    ("veg_g",     "野菜",         "g",    0),
    ("protein_g", "タンパク質",   "g",    0),
    ("b_count",   "Bカウント",    "B",    1),
    ("fruit_g",   "果物",         "g",    0),
    ("meals",     "食事の回数",   "回",   1),
)

# 「小鉢の数」の比較（オーナーの仮説の検証 2026-10-03）で比べる項目。
# 既存の DIET_METRICS とは別の組にする（表を分けて見やすくするため。p 値は補正しない）。
DISH_METRICS = (
    ("dishes_per_meal",   "皿（小鉢）の数",              "皿",   1, "1食あたり"),
    ("b_dishes_per_meal", "B食材を含む皿の数",           "皿",   1, "1食あたり"),
    ("small_b_count",     "1品ではB0の小さなB食材の数",  "品",   1, "1日あたり"),
    ("small_b_kcal",      "1品ではB0の小さなB食材のkcal", "kcal", 0, "1日あたり"),
    ("kcal",              "摂取カロリー",                "kcal", 0, "1日あたり"),
    ("b_count",           "Bカウント",                   "B",    1, "1日あたり"),
)


def _weight_slopes(w_rows, today):
    """(user_id, date, weight) の行から、会員ごとの体重の傾き（kg/30日・最小二乗）を出す。
    記録が2回未満、または記録の幅が DIET_ANALYSIS_MIN_SPAN_DAYS 日未満の会員は出さない。"""
    import diet_stats as ds
    weights = {}
    for uid, d, w in w_rows:
        try:
            day = (datetime.date.fromisoformat(str(d)[:10]) - today).days
        except ValueError:
            continue
        weights.setdefault(uid, []).append((day, float(w)))
    slope = {}
    for uid, pts in weights.items():
        span = max(p[0] for p in pts) - min(p[0] for p in pts)
        if len(pts) < 2 or span < DIET_ANALYSIS_MIN_SPAN_DAYS:
            continue
        s = ds.slope_per_day(pts)
        if s is not None:
            slope[uid] = s * 30.0
    return slope


# ══════════════════════════════════════════════════════════════
#  減量の成功群と失敗群で「記録のしかた」を比べる（オーナー指摘 2026-10-07）
#  「失敗群の方が摂取カロリーが少ないのはおかしい。写真をアップしていないのでは？
#   写真の枚数や間食の枚数に違いがあるのでは？」の検証。
#  食事の比較は「3食以上の日だけ」だが、ここは記録漏れそのものを見るので**絞らない**。
#  元データは action_log（記録した操作の履歴・400日保持）と daily_nutrition。
# ══════════════════════════════════════════════════════════════
# 時間帯の区切りはデイリーレポートの朝昼晩と同じ（朝 4〜10時／昼 10〜16時／晩 16〜翌4時）
RECORD_SLOT_DEFS = (("morning", 4, 10), ("noon", 10, 16), ("night", 16, 28))

# (キー, 表示名, 単位, 小数桁, 何あたり)
RECORD_METRICS = (
    ("record_day_rate",  "記録した日の割合",          "%",    0, "期間中"),
    ("records_per_day",  "記録の回数",                "回",   1, "記録した日1日あたり"),
    ("photos_per_day",   "写真の枚数",                "枚",   1, "記録した日1日あたり"),
    ("snacks_per_day",   "間食・追加の記録",          "回",   1, "記録した日1日あたり"),
    ("full_day_rate",    "3回以上記録した日の割合",   "%",    0, "記録した日のうち"),
    ("kcal_all_days",    "摂取カロリー（全記録日）",  "kcal", 0, "記録した日1日あたり"),
)


# 朝・昼・夕・間食の比較（オーナー質問 2026-10-12「体感的に夕食の写真が上がっていない気がする」）。
# 上の RECORD_METRICS とは別の表にする（p 値は補正しない）。分母はどれも「記録した日」。
RECORD_SLOT_METRICS = (
    ("morning_rate", "朝ごはん（4〜10時）を記録した日",  "%", 0, "記録した日のうち"),
    ("noon_rate",    "昼ごはん（10〜16時）を記録した日", "%", 0, "記録した日のうち"),
    ("night_rate",   "夕ごはん（16〜翌4時）を記録した日", "%", 0, "記録した日のうち"),
    ("snack_rate",   "間食を記録した日",                 "%", 0, "記録した日のうち"),
)


def _record_slot(hour):
    h = hour + 24 if hour < 4 else hour   # 深夜0〜3時は前日の「晩」
    for key, start, end in RECORD_SLOT_DEFS:
        if start <= h < end:
            return key
    return None


def _record_behavior_compare(weight_days=DIET_ANALYSIS_WEIGHT_DAYS, goal="cut",
                             group_names=("成功群", "失敗群")):
    """減量の成功群（体重の傾きがマイナス）と失敗群（0以上）で、記録のしかたを比べる。

    会員ごとに直近 weight_days 日の値を出し、会員1人＝1票で Welch の t 検定（p 値は補正しない）。
    ・記録した日の割合：その会員の最初の記録日（期間の初日より前なら期間の初日）〜今日のうち、
      1件でも記録した日の割合
    ・記録の回数／写真の枚数：記録した日1日あたり（写真＝「写真で記録」の操作の回数）
    ・間食・追加の記録：朝・昼・晩それぞれの時間帯で、2件目以降の記録の数（1日あたり）。
      食事は時間帯ごとに1回とみなし、それを超える分を間食・追加の食事として数える
    ・3回以上記録した日の割合：食事の比較（3食以上の日だけ）に使える日がどれだけあるか
    ・摂取カロリー（全記録日）：3食未満の日も含めた1日平均（記録漏れの日を含むと下がる）
    """
    import diet_stats as ds

    today = datetime.datetime.now(JST).date()
    start = (today - datetime.timedelta(days=weight_days)).isoformat()
    ph = ",".join([PH] * len(_RECORD_ACTIONS))
    conn = _get_conn()
    try:
        cur = conn.cursor()
        cur.execute(f"SELECT user_id, date, weight FROM daily_weight "
                    f"WHERE date>={PH} AND weight>0 ORDER BY user_id, date", (start,))
        w_rows = cur.fetchall()
        cur.execute(f"SELECT user_id, action, created_at FROM action_log "
                    f"WHERE created_at>={PH} AND action IN ({ph})", (start, *_RECORD_ACTIONS))
        a_rows = cur.fetchall()
        cur.execute(f"SELECT user_id, date, meal_count, kcal FROM daily_nutrition "
                    f"WHERE date>={PH}", (start,))
        n_rows = cur.fetchall()
        goal_uids = None
        if goal:
            cur.execute(f"SELECT user_id FROM user_profile WHERE goal={PH}", (goal,))
            goal_uids = {r[0] for r in cur.fetchall()}
        cur.execute("SELECT user_id, display_name FROM user_profile")
        names = {r[0]: r[1] for r in cur.fetchall()}
    finally:
        conn.close()
    if goal_uids is not None:
        w_rows = [r for r in w_rows if r[0] in goal_uids]

    slope = _weight_slopes(w_rows, today)

    # 会員ごと・日ごと・時間帯ごとの記録数
    per_day = {}      # uid -> date -> {"n":件数, "photo":写真, "slots":{slot:件数}}
    for uid, action, ts in a_rows:
        if uid not in slope:
            continue
        ts = str(ts)
        try:
            d = datetime.date.fromisoformat(ts[:10])
            hour = int(ts[11:13])
        except ValueError:
            continue
        if hour < 4:                      # 深夜の記録は前日の晩として扱う
            d -= datetime.timedelta(days=1)
        day = per_day.setdefault(uid, {}).setdefault(d, {"n": 0, "photo": 0, "slots": {}})
        day["n"] += 1
        if action == "photo":
            day["photo"] += 1
        slot = _record_slot(hour)
        if slot:
            day["slots"][slot] = day["slots"].get(slot, 0) + 1

    nut = {}          # uid -> [(meal_count, kcal)]
    for uid, _d, meals, kcal in n_rows:
        if uid in slope:
            nut.setdefault(uid, []).append((meals or 0, kcal))

    start_d = datetime.date.fromisoformat(start)
    members = []
    for uid, s in slope.items():
        days = per_day.get(uid) or {}
        means = {k[0]: None for k in RECORD_METRICS + RECORD_SLOT_METRICS}
        if days:
            first = max(min(days), start_d)
            span = (today - first).days + 1
            n_days = len(days)
            means["record_day_rate"] = round(100.0 * n_days / span, 1) if span > 0 else None
            means["records_per_day"] = sum(v["n"] for v in days.values()) / n_days
            means["photos_per_day"] = sum(v["photo"] for v in days.values()) / n_days
            means["snacks_per_day"] = sum(sum(max(0, c - 1) for c in v["slots"].values())
                                          for v in days.values()) / n_days
            for slot in ("morning", "noon", "night"):
                means[f"{slot}_rate"] = 100.0 * sum(1 for v in days.values()
                                                    if v["slots"].get(slot)) / n_days
            means["snack_rate"] = 100.0 * sum(1 for v in days.values()
                                              if any(c >= 2 for c in v["slots"].values())) / n_days
        rows = nut.get(uid) or []
        if rows:
            means["full_day_rate"] = 100.0 * sum(1 for m, _ in rows if m >= DIET_ANALYSIS_MIN_MEALS) / len(rows)
            kc = [float(k) for _, k in rows if k is not None]
            means["kcal_all_days"] = (sum(kc) / len(kc)) if kc else None
        if not days and not rows:
            continue                      # 期間中に1件も食事の記録がない人は比べようがない
        members.append({"group": "loss" if s < 0 else "gain", "means": means,
                        "user_id_short": uid[:8], "name": names.get(uid) or None,
                        "slope_kg_30d": round(s, 2)})
    members.sort(key=lambda m: m["slope_kg_30d"])

    loss = [m for m in members if m["group"] == "loss"]
    gain = [m for m in members if m["group"] == "gain"]

    def compare(metrics):
        results = []
        for key, label, unit, nd, per in metrics:
            a = [m["means"][key] for m in loss if m["means"][key] is not None]
            b = [m["means"][key] for m in gain if m["means"][key] is not None]
            tt = ds.welch_ttest(a, b)
            g = ds.hedges_g(a, b)
            results.append({
                "key": key, "label": label, "unit": unit, "digits": nd, "per": per,
                "group_names": list(group_names),
                "loss": {"n": len(a), "mean": ds.mean(a) if a else None},
                "gain": {"n": len(b), "mean": ds.mean(b) if b else None},
                "diff": tt["diff"] if tt else None,
                "p": tt["p"] if tt else None,
                "g": g, "effect": ds.effect_label(g),
                "loss_members": len(loss), "gain_members": len(gain),
            })
        # p 値は補正しない（オーナー指示 2026-12-25：項目ごとに別の2群比較なので t 検定1回ずつ）
        for r in results:
            r["significant"] = r["p"] is not None and r["p"] < 0.05
            r["summary"] = _diet_metric_sentence(r)
        return results

    return {"loss_n": len(loss), "gain_n": len(gain),
            "results": compare(RECORD_METRICS),
            "slot_results": compare(RECORD_SLOT_METRICS),
            "weight_days": weight_days, "members": members}


def _diet_analysis(weight_days=DIET_ANALYSIS_WEIGHT_DAYS,
                   min_meals=DIET_ANALYSIS_MIN_MEALS, threshold=0.0,
                   goal=None, flat_as_gain=False, metrics=DIET_METRICS,
                   group_names=("減量群", "増量群")):
    """減量群と増量群を作り、項目ごとに Welch の t 検定をする。

    比べる単位は「会員」（1人の複数日は独立ではないため、日を単位にすると
    記録の多い人の影響が大きくなり、見かけの有意差が出てしまう）。
    ① 体重：直近 weight_days 日の記録から最小二乗で傾きを出し、kg/30日 に直す。
       傾きが -threshold 未満なら減量群、+threshold 超なら増量群、その間は維持群（比較から外す）。
    ② 食事：同じ期間のうち、食事を min_meals 回以上記録した日だけの平均を会員ごとに出す。
    goal を渡すと、その目標（例 "cut"＝減量希望）の会員だけで比べる。
    flat_as_gain=True なら「減っていない人」（傾き0も含む）を増量群側＝失敗群に入れる。
    metrics で比べる項目の組を差し替えられる（既定は DIET_METRICS。小鉢の比較は DISH_METRICS）。
    group_names は結論の文で使う2群の呼び名。
    """
    import diet_stats as ds

    # 明細から daily_nutrition を補完（まだ無い日）＋ kcal が未計算の日を計算し直す
    try:
        _ensure_nutrition_backfilled()
        _refresh_nutrition_kcal()
    except Exception as e:
        app.logger.warning("nutrition sync skipped: %s", e)

    today = datetime.datetime.now(JST).date()
    start = (today - datetime.timedelta(days=weight_days)).isoformat()

    conn = _get_conn()
    try:
        cur = conn.cursor()
        cur.execute(f"SELECT user_id, date, weight FROM daily_weight "
                    f"WHERE date>={PH} AND weight>0 ORDER BY user_id, date", (start,))
        w_rows = cur.fetchall()
        cur.execute(f"SELECT user_id, date, meal_count, kcal, b_count, protein_g, veg_g, fruit_g, "
                    f"dish_count, b_dish_count, small_b_count, small_b_kcal "
                    f"FROM daily_nutrition WHERE date>={PH}", (start,))
        n_rows = cur.fetchall()
        cur.execute("SELECT user_id, display_name FROM user_profile")
        names = {r[0]: r[1] for r in cur.fetchall()}
        goal_uids = None
        if goal:
            cur.execute(f"SELECT user_id FROM user_profile WHERE goal={PH}", (goal,))
            goal_uids = {r[0] for r in cur.fetchall()}
    finally:
        conn.close()
    if goal_uids is not None:
        w_rows = [r for r in w_rows if r[0] in goal_uids]
        n_rows = [r for r in n_rows if r[0] in goal_uids]

    # ① 体重の傾き
    slope = _weight_slopes(w_rows, today)

    # ② 3食以上の日だけで、会員ごとの平均
    days_all, days_ok = 0, 0
    per_user = {}
    metric_keys = [mt[0] for mt in metrics]
    day_counts = {}
    for uid, d, meals, kcal, b, p, v, fr, dish, b_dish, small_b, small_b_kcal in n_rows:
        days_all += 1
        if (meals or 0) < min_meals:
            continue
        days_ok += 1
        day_counts[uid] = day_counts.get(uid, 0) + 1
        rec = per_user.setdefault(uid, {k: [] for k in metric_keys})
        # 皿の数は「1食あたり」に直して比べる（記録した回数の多い日ほど皿が多く見えないように）
        per_meal = (lambda x: (float(x) / meals) if (x is not None and meals) else None)
        row = {"meals": meals, "kcal": kcal, "b_count": b, "protein_g": p, "veg_g": v,
               "fruit_g": fr, "dishes_per_meal": per_meal(dish),
               "b_dishes_per_meal": per_meal(b_dish),
               "small_b_count": small_b, "small_b_kcal": small_b_kcal}
        for key in metric_keys:
            val = row.get(key)
            if val is not None:
                rec[key].append(float(val))

    members = []
    for uid, rec in per_user.items():
        if uid not in slope:
            continue
        s = slope[uid]
        group = "loss" if s < -threshold else (
            "gain" if (s > threshold or flat_as_gain) else "flat")
        means = {k: (round(sum(v) / len(v), 2) if v else None) for k, v in rec.items()}
        members.append({
            "user_id_short": uid[:8],
            "name": names.get(uid) or None,
            "group": group,
            "slope_kg_30d": round(s, 2),
            "days": day_counts.get(uid, 0),
            "means": means,
        })
    members.sort(key=lambda m: m["slope_kg_30d"])

    loss = [m for m in members if m["group"] == "loss"]
    gain = [m for m in members if m["group"] == "gain"]

    results = []
    for mt in metrics:
        key, label, unit, nd = mt[:4]
        per = mt[4] if len(mt) > 4 else "1日あたり"
        a = [m["means"][key] for m in loss if m["means"][key] is not None]
        b = [m["means"][key] for m in gain if m["means"][key] is not None]
        tt = ds.welch_ttest(a, b)
        g = ds.hedges_g(a, b)
        results.append({
            "key": key, "label": label, "unit": unit, "digits": nd, "per": per,
            "group_names": list(group_names),
            "loss": {"n": len(a), "mean": ds.mean(a) if a else None,
                     "sd": (ds.sample_var(a) ** 0.5) if len(a) >= 2 else None},
            "gain": {"n": len(b), "mean": ds.mean(b) if b else None,
                     "sd": (ds.sample_var(b) ** 0.5) if len(b) >= 2 else None},
            "diff": tt["diff"] if tt else None,
            "ci_low": tt["ci_low"] if tt else None,
            "ci_high": tt["ci_high"] if tt else None,
            "t": tt["t"] if tt else None,
            "df": tt["df"] if tt else None,
            "p": tt["p"] if tt else None,
            "g": g,
            "effect": ds.effect_label(g),
            # 群の人数（この項目の値が無い人も含む）。「人がいない」と「未計測」を区別するため
            "loss_members": len(loss),
            "gain_members": len(gain),
        })

    # p 値は補正しない（オーナー指示 2026-12-25：「摂取カロリーの違い」「野菜の違い」は
    # それぞれ別の問いで、2群の t 検定1回ずつで済む。Holm 補正はやめた）
    for r in results:
        r["significant"] = r["p"] is not None and r["p"] < 0.05
        r["summary"] = _diet_metric_sentence(r)

    headline = [r for r in results
                if r["g"] is not None and (r["significant"] or abs(r["g"]) >= 0.8)]
    headline.sort(key=lambda r: -abs(r["g"]))

    nutrition_dates = sorted({str(r[1])[:10] for r in n_rows})
    return {
        "params": {"weight_days": weight_days, "min_meals": min_meals, "threshold": threshold,
                   "goal": goal},
        "coverage": {
            "members_with_weight_trend": len(slope),
            "members_with_3meal_days": len(per_user),
            "members_compared": len(loss) + len(gain),
            "flat_excluded": len([m for m in members if m["group"] == "flat"]),
            "days_total": days_all,
            "days_used": days_ok,
            "days_excluded": days_all - days_ok,
            "loss_n": len(loss),
            "gain_n": len(gain),
            "nutrition_from": nutrition_dates[0] if nutrition_dates else None,
            "nutrition_to": nutrition_dates[-1] if nutrition_dates else None,
            "small_sample": min(len(loss), len(gain)) < DIET_ANALYSIS_SMALL_N,
        },
        "results": results,
        "headline": [r["summary"] for r in headline],
        "members": members,
    }


def _diet_metric_sentence(r):
    """1項目ぶんの結論を、オーナーが読める日本語1文にする。"""
    gl, gg = (r.get("group_names") or ("減量群", "増量群"))[:2]
    if r["diff"] is None:
        g1, g2 = r.get("loss_members", 0), r.get("gain_members", 0)
        if g1 < 2 or g2 < 2:
            return f"{r['label']}：人数が足りず比較できません（{gl}{g1}人・{gg}{g2}人。各2人以上必要）。"
        n1, n2 = r["loss"]["n"], r["gain"]["n"]
        if n1 == 0 and n2 == 0:
            return f"{r['label']}：まだ計測データがありません。"
        return f"{r['label']}：計測できた人が足りず比較できません（{gl}{n1}人・{gg}{n2}人。各2人以上必要）。"
    nd = r["digits"]
    diff = r["diff"]
    amount = f"{abs(diff):,.{nd}f}{r['unit']}"
    direction = "多い" if diff > 0 else "少ない"
    head = f"{r['label']}：{gl}の方が{r.get('per') or '1日あたり'} {amount} {direction}"
    p = r["p"]
    if p is None:
        # 両群とも全員が同じ値などで、ばらつきが無く検定できないとき
        return f"{head}（ばらつきが無いため検定はできません）。"
    ptxt = f"p={p:.3f}" if p >= 0.001 else "p<0.001"
    g = abs(r["g"] or 0)
    if r["significant"]:
        return f"{head}（統計的に有意な差・{ptxt}・{r['effect']}）。"
    if g >= 0.8:
        return f"{head}（差は大きいが、人数が少なく有意とまでは言えない・{ptxt}。人数が増えたら再確認）。"
    return f"{r['label']}：両群ではっきりした差は見られません（{ptxt}）。"


@app.route("/api/admin/diet-analysis")
@_admin_required
def admin_diet_analysis():
    """減量群と増量群の食事の違い（t 検定）。"""
    def _arg(name, cast, default, lo, hi):
        try:
            return max(lo, min(hi, cast(request.args.get(name, default))))
        except (TypeError, ValueError):
            return default
    try:
        data = _diet_analysis(
            weight_days=_arg("weight_days", int, DIET_ANALYSIS_WEIGHT_DAYS, 14, 365),
            min_meals=_arg("min_meals", int, DIET_ANALYSIS_MIN_MEALS, 1, 10),
            threshold=_arg("threshold", float, 0.0, 0.0, 5.0),
        )
    except Exception as e:
        app.logger.error("diet analysis failed: %s", e)
        return jsonify({"error": "解析に失敗しました。時間をおいてお試しください。"}), 500
    return jsonify(data)


@app.route("/api/admin/record-analysis")
@_admin_required
def admin_record_analysis():
    """【管理者専用】減量希望者の成功群と失敗群で「記録のしかた」（写真の枚数・間食など）を比べる。
    （オーナー指摘 2026-10-07。デイリーレポート④の「記録のしかたの違い」と同じ計算）"""
    try:
        days = max(14, min(365, int(request.args.get("weight_days", DIET_ANALYSIS_WEIGHT_DAYS))))
    except (TypeError, ValueError):
        days = DIET_ANALYSIS_WEIGHT_DAYS
    try:
        data = _record_behavior_compare(weight_days=days, goal="cut")
    except Exception as e:
        app.logger.error("record analysis failed: %s", e)
        return jsonify({"error": "集計に失敗しました。時間をおいてお試しください。"}), 500
    # お知らせ No.39 で会員に伝えた数字（オーナーが確認できるように）
    try:
        data["notice_photo_stats"] = _notice_photo_stats()
    except Exception:
        data["notice_photo_stats"] = None
    return jsonify(data)


# ── お知らせ No.39「減量に成功している人は1日に何枚写真をアップしているか」（オーナー指示 2026-10-17）──
# 数字は本番の実データから、デイリーレポート④の「記録のしかたの違い」と同じ計算
# （目標＝減量の会員／直近60日の体重の傾きがマイナス＝成功群、0以上＝失敗群／写真で記録した回数 ÷ 記録した日数／
#  会員1人＝1票）で出す。**最初に集計した値を settings に固定**し、どの会員にも同じ数字を見せる
# （お知らせは端末ごとに開く日が違うので、毎回計算し直すと人によって数字が変わってしまう）。
# 返すのはグループの平均と人数だけで、会員を特定できる情報は返さない（会員アプリから呼ぶため）。
NOTICE_PHOTO_STATS_KEY = "notice-39-photo-stats"
NOTICE_PHOTO_MIN_N = 3      # 成功群がこの人数未満なら数字を出さない（少なすぎて目安にならない）


def _notice_photo_stats():
    try:
        raw = _get_setting(NOTICE_PHOTO_STATS_KEY)
        if raw:
            return json.loads(raw)
    except Exception:
        pass
    r = _record_behavior_compare(goal="cut")
    res = next((x for x in r["results"] if x["key"] == "photos_per_day"), None)
    if not res:
        return {"ok": False}
    ok_mean, ng_mean = res["loss"]["mean"], res["gain"]["mean"]
    stats = {
        "ok": bool(ok_mean is not None and res["loss"]["n"] >= NOTICE_PHOTO_MIN_N),
        "success_mean": round(ok_mean, 1) if ok_mean is not None else None,
        "success_n": res["loss"]["n"],
        "fail_mean": round(ng_mean, 1) if ng_mean is not None else None,
        "fail_n": res["gain"]["n"],
        "weight_days": r.get("weight_days"),
        "computed_on": datetime.datetime.now(JST).date().isoformat(),
    }
    if stats["ok"]:
        try:
            _set_setting(NOTICE_PHOTO_STATS_KEY, json.dumps(stats, ensure_ascii=False))
        except Exception:
            pass
    return stats


@app.route("/api/notice-stats")
def notice_stats():
    """お知らせに差し込む集計（グループの平均と人数だけ）。失敗してもお知らせ自体は出る。"""
    try:
        return jsonify(_notice_photo_stats())
    except Exception as e:
        app.logger.warning("notice stats failed: %s", e)
        return jsonify({"ok": False})


@app.route("/api/admin/dish-analysis")
@_admin_required
def admin_dish_analysis():
    """【管理者専用】減量希望者のうち「減量できている人」と「できていない人」で、
    1食あたりの皿（小鉢）の数や、1品ではB0になる小さなB食材に差があるか（t 検定）。

    オーナーの仮説（2026-10-03）：「減量に苦戦している人は小鉢が6個ほど並んでいて、
    知らず知らずのうちにB食材が増えているのでは」。
    群の分け方・数え方はデイリーレポート④（成功群 vs 失敗群）と同じ：
    目標が減量の会員だけ／直近60日の体重の傾きがマイナス＝できている、0以上＝できていない／
    1日3回以上記録した日だけ／会員1人＝1票。"""
    def _arg(name, cast, default, lo, hi):
        try:
            return max(lo, min(hi, cast(request.args.get(name, default))))
        except (TypeError, ValueError):
            return default
    try:
        data = _diet_analysis(
            weight_days=_arg("weight_days", int, DIET_ANALYSIS_WEIGHT_DAYS, 14, 365),
            min_meals=_arg("min_meals", int, DIET_ANALYSIS_MIN_MEALS, 1, 10),
            goal="cut", flat_as_gain=True, metrics=DISH_METRICS,
            group_names=("減量できている人", "減量できていない人"),
        )
    except Exception as e:
        app.logger.error("dish analysis failed: %s", e)
        return jsonify({"error": "解析に失敗しました。時間をおいてお試しください。"}), 500
    # 皿の数を数えられた日（＝この機能を入れてから記録された日／明細が残っていた日）の範囲。
    # それ以前の日は皿の数が未計測なので、比較に使える日数を正直に出す。
    try:
        conn = _get_conn()
        try:
            cur = conn.cursor()
            cur.execute(f"SELECT MIN(date), MAX(date), COUNT(*) FROM daily_nutrition "
                        f"WHERE dish_count IS NOT NULL AND meal_count>={PH}",
                        (DIET_ANALYSIS_MIN_MEALS,))
            mn, mx, cnt = cur.fetchone()
        finally:
            conn.close()
        data["dish_coverage"] = {"from": mn, "to": mx, "days": int(cnt or 0)}
    except Exception:
        data["dish_coverage"] = {"from": None, "to": None, "days": 0}
    return jsonify(data)


@app.route("/api/admin/credit-base", methods=["GET", "POST"])
@_admin_required
def admin_credit_base():
    """クレジット残高の「基準日と残高」を管理画面から登録・取得する。

    Anthropic には残高を返すAPIが無いため、Console の Billing で見た残高を
    一度だけ控えてもらう。以降は使用額を差し引いて残高を推定する。
    GitHub Secrets を触らなくてよいように、アプリ側の設定として持たせる。
    """
    if request.method == "POST":
        data = request.get_json(silent=True) or {}
        date_s = str(data.get("date") or "").strip()
        try:
            datetime.date.fromisoformat(date_s)
        except ValueError:
            return jsonify({"error": "日付は YYYY-MM-DD の形式で入力してください"}), 400
        try:
            amount = float(str(data.get("amount_usd")).replace("$", "").replace(",", "").strip())
        except (TypeError, ValueError):
            return jsonify({"error": "残高は数字で入力してください（例: 47.20）"}), 400
        if amount < 0:
            return jsonify({"error": "残高に負の数は入れられません"}), 400
        _set_setting("credit_base_date", date_s)
        _set_setting("credit_base_usd", str(amount))
        return jsonify({"ok": True, "base_date": date_s, "base_usd": amount})

    date_s, amount = _credit_base_setting()
    return jsonify({"base_date": date_s, "base_usd": amount})


# 残高推定で最低限さかのぼる日数（基準日がこれより古ければ基準日まで戻る）
CREDIT_ESTIMATE_MIN_DAYS = 60


@app.route("/api/admin/credit-estimate")
@_admin_required
def admin_credit_estimate():
    """Admin APIキーが無くても「だいたいの残高」を出すための材料を返す。

    Anthropic の Cost API（実額）が使えないとき、アプリ自身が持っている
    「日別の解析回数 × 1回あたりの概算コスト」で使用額を見積もる。
    実額ではないが、残高の目安としては十分に使える。
    """
    now = datetime.datetime.now(JST)
    base_date, base_usd = _credit_base_setting()

    start = (now - datetime.timedelta(days=CREDIT_ESTIMATE_MIN_DAYS)).date()
    if base_date:
        start = min(start, datetime.date.fromisoformat(base_date))
    start_ts = f"{start.isoformat()}T00:00:00"

    conn = _get_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            f"""SELECT SUBSTR(created_at, 1, 10) AS dt, COUNT(*)
               FROM usage_log WHERE created_at >= {PH}
               GROUP BY dt ORDER BY dt""",
            (start_ts,),
        )
        rows = cur.fetchall()
    finally:
        conn.close()

    daily_jpy = {r[0]: round(int(r[1]) * COST_PER_ANALYSIS_JPY, 2) for r in rows}
    return jsonify({
        "base_date":             base_date,
        "base_usd":              base_usd,
        "daily_jpy":             daily_jpy,
        "cost_per_analysis_jpy": COST_PER_ANALYSIS_JPY,
        "since":                 start.isoformat(),
        "total_analyses":        sum(int(r[1]) for r in rows),
    })


@app.route("/api/admin/server-health")
@_admin_required
def admin_server_health():
    """アプリが遅い原因を切り分けるための情報。

    uptime_sec が何度見ても短い（数分〜数十分）＝ワーカーが再起動を繰り返している。
    その間アプリは応答できず、利用者には「白い画面」「サーバー起動中…」と見える。
    原因はたいてい (1) gunicorn の --max-requests による定期再起動、
    (2) メモリ上限超過によるRenderの強制再起動 のどちらか。
    """
    uptime = int(time.time() - _PROCESS_STARTED_AT)
    rss = _process_rss_mb()
    if uptime < 30 * 60:
        verdict = ("再起動が頻繁に起きている可能性があります。"
                   "この表示を数分あけて何度か開き、毎回この値が短いままなら再起動が繰り返されています。")
    elif uptime < 6 * 3600:
        verdict = "起動から数時間が経過しています。おおむね安定しています。"
    else:
        verdict = "長時間安定して動いています。"
    return jsonify({
        "uptime_sec":   uptime,
        "started_at":   datetime.datetime.fromtimestamp(_PROCESS_STARTED_AT, JST).isoformat(),
        "rss_mb":       rss,
        "db":           "PostgreSQL" if USE_PG else "SQLite",
        "verdict":      verdict,
    })


@app.route("/sw.js")
def service_worker():
    """サービスワーカーをルート直下で配信する。

    /static/sw.js のままだと制御できる範囲が /static/ 配下に限られ、
    肝心のトップページ（HTML）をキャッシュできない。
    SW自体はキャッシュさせない（更新や停止を即座に全端末へ届けるため）。
    """
    resp = send_from_directory(app.static_folder, "sw.js", mimetype="application/javascript")
    resp.headers["Service-Worker-Allowed"] = "/"
    resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    return resp


@app.route("/api/status")
def status():
    key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    return jsonify({
        "configured": bool(key),
        # 起動からの経過秒。短い値が何度も出る＝ワーカーが再起動を繰り返している合図。
        "uptime_sec": int(time.time() - _PROCESS_STARTED_AT),
    })


@app.route("/ping")
def ping():
    """Render無料プランのスリープ防止用エンドポイント。1日1回データバックアップメールを送信する。

    ※ 毎朝8時のアプリ内デイリーレポート（表形式・グラフなしの簡易版）は廃止した。
    　 デイリーレポートは GitHub Actions（report/send_report.py・グラフ付きの詳細版）に一本化する。"""
    now = datetime.datetime.now(JST)
    # 1日1回、全データのバックアップをメール送信（多重送信は関数内で抑止）
    if _backup_check.get("date") != now.date():
        _backup_check["date"] = now.date()
        threading.Thread(target=_maybe_send_backup, daemon=True).start()
    return "ok", 200


@app.route("/version")
def version():
    """デプロイ反映確認用。稼働中コードのビルド識別子を返す。"""
    return jsonify({"build": BUILD_ID, "has_retry": "create_and_parse" in globals()})


# 修正希望・ご要望の転送先（運営メール）。
# オーナー指示（2026-08）により reallgym.tokyo 宛には送らず rits.1159@gmail.com へ送る。
FEEDBACK_TO = "rits.1159@gmail.com"


# デイリーレポート・バックアップメールの宛先（オーナー指示 2026-08）：
#   rits.1159@gmail.com へ送る。reallgym.tokyo 宛には送らない。
# 設定画面やDBに古いアドレス（reallgym.tokyo）が残っていても、ここで弾いて振り替える。
REPORT_TO_DEFAULT = "rits.1159@gmail.com"
REPORT_TO_BLOCKED = ("reallgym.tokyo@gmail.com",)


def _resolve_report_to():
    """レポート系メールの宛先を決める。未設定・送信禁止アドレスなら既定の宛先にする。"""
    to = "".join((_get_setting("REPORT_TO") or "").split())
    if not to or to.lower() in REPORT_TO_BLOCKED:
        return REPORT_TO_DEFAULT
    return to


# ══════════════════════════════════════════════════════════════
#  アプリ内アンケート（1人1回だけ・3択＋自由記入1行・スキップ可。オーナー指示 2026-11-10）
#  「いちばん手放せない機能は？」。表示した時点で記録し、閉じても答えても二度と出さない
#  （通知の連投にならないように）。回答は管理画面の「修正希望・ご要望」の上に集計して出す。
# ══════════════════════════════════════════════════════════════
SURVEY_ID = "favorite-feature-2026-11"
SURVEY_QUESTION = "いちばん手放せない機能は？"
SURVEY_OPTIONS = (
    ("ai", "🤖 AI解析（写真・文章）"),
    ("weight", "⚖️ 体重とグラフ"),
    ("points", "🎁 こまめ記録ポイント"),
)
SURVEY_COMMENT_MAX = 100


def _survey_payload():
    return {"id": SURVEY_ID, "question": SURVEY_QUESTION,
            "options": [{"key": k, "label": l} for k, l in SURVEY_OPTIONS],
            "comment_max": SURVEY_COMMENT_MAX}


@app.route("/api/survey", methods=["GET", "POST"])
def api_survey():
    """GET：この会員にアンケートを出すか（show）。まだ一度も表示しておらず、前日までに記録がある人だけ
    （入会したその日の人には出さない）。
    POST {user_id, action}：claim＝表示する直前の確保（まだ誰も表示していなければ記録して claimed=true。
    同じ会員の別の端末・別のタブが同時に開いても、確保できた1つだけが表示する）／
    answer＝回答（choice・comment）／skip＝答えずに閉じた。
    DBが読めないときは出さない（会員の操作を止めない）。"""
    if request.method == "GET":
        uid = (request.args.get("user_id") or "").strip()
        if not uid or len(uid) > 100:
            return jsonify({"show": False})
        try:
            conn = _get_conn()
            try:
                cur = conn.cursor()
                cur.execute(f"SELECT 1 FROM survey_responses WHERE user_id={PH} AND survey_id={PH}",
                            (uid, SURVEY_ID))
                if cur.fetchone():
                    return jsonify({"show": False, "done": True})   # 表示済み・回答済み
                today = datetime.datetime.now(JST).date().isoformat()
                cur.execute(f"SELECT 1 FROM daily_b_count WHERE user_id={PH} AND date<{PH} LIMIT 1", (uid, today))
                if not cur.fetchone():
                    return jsonify({"show": False})
            finally:
                conn.close()
        except Exception as e:
            app.logger.warning("survey check skipped: %s", e)
            return jsonify({"show": False})
        return jsonify({"show": True, "survey": _survey_payload()})

    data = request.get_json(silent=True) or {}
    uid = str(data.get("user_id") or "").strip()
    action = data.get("action")
    if not uid or len(uid) > 100 or action not in ("claim", "answer", "skip"):
        return jsonify({"error": "bad request"}), 400
    choice = comment = None
    if action == "answer":
        choice = data.get("choice")
        if choice not in {k for k, _ in SURVEY_OPTIONS}:
            return jsonify({"error": "選択肢を選んでください"}), 400
        comment = " ".join(str(data.get("comment") or "").split())[:SURVEY_COMMENT_MAX] or None
    ts = datetime.datetime.now(JST).isoformat()
    status = {"claim": "shown", "answer": "answered", "skip": "skipped"}[action]
    try:
        with _db_lock:
            conn = _get_conn()
            try:
                cur = conn.cursor()
                if action == "claim":
                    # (user_id, survey_id) が主キーなので、同時に来ても入るのは1件だけ（＝表示できるのは1画面だけ）
                    cur.execute(
                        f"INSERT INTO survey_responses (user_id, survey_id, status, choice, comment, created_at, updated_at) "
                        f"VALUES ({PH},{PH},'shown',NULL,NULL,{PH},{PH}) ON CONFLICT DO NOTHING",
                        (uid, SURVEY_ID, ts, ts))
                    claimed = cur.rowcount == 1
                    conn.commit()
                    return jsonify({"ok": True, "claimed": claimed})
                cur.execute(f"SELECT status FROM survey_responses WHERE user_id={PH} AND survey_id={PH}",
                            (uid, SURVEY_ID))
                row = cur.fetchone()
                if row is None:
                    cur.execute(
                        f"INSERT INTO survey_responses (user_id, survey_id, status, choice, comment, created_at, updated_at) "
                        f"VALUES ({PH},{PH},{PH},{PH},{PH},{PH},{PH})",
                        (uid, SURVEY_ID, status, choice, comment, ts, ts))
                elif row[0] != "answered":
                    # 回答済みは上書きしない（二重送信・遅れて届いたスキップで答えが消えないように）
                    cur.execute(
                        f"UPDATE survey_responses SET status={PH}, choice={PH}, comment={PH}, updated_at={PH} "
                        f"WHERE user_id={PH} AND survey_id={PH}",
                        (status, choice, comment, ts, uid, SURVEY_ID))
                conn.commit()
            finally:
                conn.close()
    except Exception as e:
        app.logger.warning("survey save failed: %s", e)
        # 確保できなかったときは表示しない（claimed=false）。回答の保存失敗は端末が入力を残して再送できるよう 503
        if action == "claim":
            return jsonify({"ok": False, "claimed": False}), 200
        return jsonify({"ok": False}), 503
    return jsonify({"ok": True})


@app.route("/api/admin/survey-results")
@_admin_required
def admin_survey_results():
    """【管理者専用】アンケートの集計（選択肢ごとの人数と割合・自由記入の一覧）。"""
    conn = _get_conn()
    try:
        cur = conn.cursor()
        cur.execute(f"SELECT user_id, status, choice, comment, updated_at FROM survey_responses "
                    f"WHERE survey_id={PH} ORDER BY updated_at DESC", (SURVEY_ID,))
        rows = cur.fetchall()
        cur.execute("SELECT user_id, display_name FROM user_profile")
        names = {r[0]: (r[1] or "").strip() for r in cur.fetchall()}
    finally:
        conn.close()
    labels = dict(SURVEY_OPTIONS)
    answered = [r for r in rows if r[1] == "answered"]
    counts = {k: sum(1 for r in answered if r[2] == k) for k, _ in SURVEY_OPTIONS}
    n = len(answered)
    return jsonify({
        "survey": _survey_payload(),
        "shown": len(rows),
        "answered": n,
        "skipped": sum(1 for r in rows if r[1] == "skipped"),
        "results": [{"key": k, "label": l, "count": counts[k],
                     "pct": round(counts[k] / n * 100) if n else 0} for k, l in SURVEY_OPTIONS],
        "comments": [{"name": names.get(r[0]) or f"会員{r[0][:4]}", "choice": labels.get(r[2], ""),
                      "comment": r[3], "at": r[4]} for r in answered if r[3]],
    })


@app.route("/api/feedback", methods=["POST"])
def submit_feedback():
    """利用者からの修正希望・ご要望を受信箱（DB）に保存し、メールでも運営へ転送する。
    ダッシュボードの受信箱が主経路のため、メール送信に失敗しても受付は成功扱いにする。"""
    data = request.get_json(silent=True) or {}
    text = (data.get("text") or "").strip()
    uid = (data.get("user_id") or "").strip()
    if not text:
        return jsonify({"error": "内容を入力してください"}), 400
    if len(text) > 5000:
        text = text[:5000]

    # 表示名を取得（分かれば件名・本文に添える）
    name = ""
    try:
        conn = _get_conn()
        try:
            cur = conn.cursor()
            cur.execute(f"SELECT display_name FROM user_profile WHERE user_id={PH}", (uid,))
            row = cur.fetchone()
            name = (row[0] if row else "") or ""
        finally:
            conn.close()
    except Exception:
        pass

    # まず受信箱（DB）へ保存する。ここが管理ダッシュボードの返信機能の元データになる。
    ts = datetime.datetime.now(JST).isoformat()
    saved = False
    try:
        with _db_lock:
            conn = _get_conn()
            try:
                cur = conn.cursor()
                cur.execute(
                    f"INSERT INTO feedback (user_id, name, text, created_at) VALUES ({PH}, {PH}, {PH}, {PH})",
                    (uid, name, text, ts)
                )
                conn.commit()
                saved = True
            finally:
                conn.close()
    except Exception as e:
        print(f"[FEEDBACK][WARN] DB保存に失敗: {e}")

    # メール転送（ベストエフォート。設定が無い・失敗しても受信箱に残っていれば受付成功）
    gmail_user, gmail_pass = _gmail_creds()
    if not gmail_user or not gmail_pass:
        if saved:
            return jsonify({"ok": True})
        return jsonify({"error": "メール送信の設定が未登録のため送信できません。運営にお問い合わせください。"}), 500

    now = datetime.datetime.now(JST).strftime("%Y-%m-%d %H:%M")
    body = (
        "ABダイエットアプリに修正希望・ご要望が届きました。\n\n"
        f"日時: {now}\n"
        f"利用者: {name or '(名前未設定)'}\n"
        f"user_id: {uid or '(不明)'}\n\n"
        "──────────────\n"
        f"{text}\n"
        "──────────────\n"
    )
    msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"] = Header(f"[ABダイエット] 修正希望 - {name or (uid[:8] if uid else '匿名')}", "utf-8")
    msg["From"] = gmail_user
    msg["To"] = FEEDBACK_TO
    msg["Reply-To"] = FEEDBACK_TO
    try:
        _smtp_send(gmail_user, gmail_pass, FEEDBACK_TO, msg.as_bytes())
    except Exception as e:
        if not saved:
            return jsonify({"error": f"送信に失敗しました。時間をおいて再度お試しください。({e})"}), 500
        print(f"[FEEDBACK][WARN] メール転送に失敗（受信箱には保存済み）: {e}")
    return jsonify({"ok": True})


# ── 修正希望・ご要望：管理ダッシュボードの受信箱と個別返信 ──────────────


@app.route("/api/admin/feedback")
@_admin_required
def admin_feedback_list():
    """受信箱の一覧（新しい順・最大200件）。返信状況（未返信/未読/既読）も返す。"""
    conn = _get_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            """SELECT id, user_id, name, text, created_at, reply_text, replied_at, read_at
               FROM feedback ORDER BY created_at DESC LIMIT 200"""
        )
        rows = cur.fetchall()
    finally:
        conn.close()
    items = [
        {"id": r[0], "user_id": r[1], "name": r[2] or "", "text": r[3],
         "created_at": r[4], "reply_text": r[5], "replied_at": r[6], "read_at": r[7]}
        for r in rows
    ]
    return jsonify({"items": items})


@app.route("/api/admin/feedback/<int:fid>/reply", methods=["POST"])
@_admin_required
def admin_feedback_reply(fid):
    """個別返信を保存する。再送信（上書き）すると未読に戻る。
    {"cancel": true} で送信の取り消し（本人のアプリから返信が消え、受信箱は「未返信」に戻る）。
    取り消しは明示したときだけ（空の本文を誤って送っても、送った返信は消さない）。"""
    data = request.get_json(silent=True) or {}
    text = (data.get("text") or "").strip()
    if data.get("cancel") is True:
        text = ""
    elif not text:
        return jsonify({"error": "返信の本文が空です"}), 400
    if len(text) > 5000:
        text = text[:5000]
    ts = datetime.datetime.now(JST).isoformat()
    with _db_lock:
        conn = _get_conn()
        try:
            cur = conn.cursor()
            if text:
                cur.execute(
                    f"UPDATE feedback SET reply_text={PH}, replied_at={PH}, read_at=NULL WHERE id={PH}",
                    (text, ts, fid)
                )
            else:
                cur.execute(
                    f"UPDATE feedback SET reply_text=NULL, replied_at=NULL, read_at=NULL WHERE id={PH}",
                    (fid,)
                )
            updated = cur.rowcount
            conn.commit()
        finally:
            conn.close()
    if not updated:
        return jsonify({"error": "対象が見つかりません"}), 404
    return jsonify({"ok": True})


@app.route("/api/feedback-replies")
def get_feedback_replies():
    """送信者本人向け：自分の問い合わせへの運営からの返信一覧（返信済みのものだけ）。"""
    uid = (request.args.get("user_id") or "").strip()
    if not uid:
        return jsonify({"items": []})
    conn = _get_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            f"""SELECT id, text, reply_text, replied_at, read_at FROM feedback
               WHERE user_id={PH} AND reply_text IS NOT NULL
               ORDER BY replied_at DESC LIMIT 50""",
            (uid,)
        )
        rows = cur.fetchall()
    finally:
        conn.close()
    items = [
        {"id": r[0], "text": r[1], "reply_text": r[2], "replied_at": r[3], "read": bool(r[4])}
        for r in rows
    ]
    return jsonify({"items": items})


@app.route("/api/feedback-replies/read", methods=["POST"])
def mark_feedback_replies_read():
    """送信者本人が返信を読んだ印を付ける（本人のuser_idと一致する項目のみ）。"""
    data = request.get_json(silent=True) or {}
    uid = (data.get("user_id") or "").strip()
    ids = data.get("ids") or []
    if not uid or not isinstance(ids, list) or not ids:
        return jsonify({"ok": True})
    ids = [int(i) for i in ids if isinstance(i, (int, float, str)) and str(i).lstrip('-').isdigit()][:50]
    if not ids:
        return jsonify({"ok": True})
    ts = datetime.datetime.now(JST).isoformat()
    ph_list = ",".join([PH] * len(ids))
    with _db_lock:
        conn = _get_conn()
        try:
            cur = conn.cursor()
            cur.execute(
                f"UPDATE feedback SET read_at={PH} WHERE user_id={PH} AND read_at IS NULL AND id IN ({ph_list})",
                tuple([ts, uid] + ids)
            )
            conn.commit()
        finally:
            conn.close()
    return jsonify({"ok": True})


# ── デイリーレポートメール ──────────────────────────────────────
_last_report_sent: dict = {}
_backup_check: dict = {}


def _bar_html(val: int, total: int, color: str) -> str:
    pct = round(val / total * 100) if total else 0
    return (
        f'<div style="width:{pct}%;height:10px;background:{color};'
        f'border-radius:4px;min-width:2px"></div>'
    )


def _build_report_html(target_date: str) -> str:
    now = datetime.datetime.now(JST)
    ts_start = f"{target_date}T00:00:00"
    ts_end   = f"{target_date}T23:59:59"
    start_7d = (now - datetime.timedelta(days=7)).strftime("%Y-%m-%d")
    start_30d = (now - datetime.timedelta(days=30)).strftime("%Y-%m-%d")

    conn = _get_conn()
    try:
        cur = conn.cursor()

        cur.execute(
            f"SELECT COUNT(DISTINCT user_id) FROM usage_log WHERE created_at>={PH} AND created_at<={PH}",
            (ts_start, ts_end),
        )
        daily_users = cur.fetchone()[0] or 0

        cur.execute(
            f"SELECT COUNT(*) FROM usage_log WHERE created_at>={PH} AND created_at<={PH}",
            (ts_start, ts_end),
        )
        daily_analyses = cur.fetchone()[0] or 0
        est_cost = round(daily_analyses * COST_PER_ANALYSIS_JPY)

        # 時間帯別
        cur.execute(
            f"SELECT SUBSTR(created_at,12,2) AS hr, COUNT(*) FROM usage_log "
            f"WHERE created_at>={PH} AND created_at<={PH} GROUP BY hr ORDER BY hr",
            (ts_start, ts_end),
        )
        hourly = {row[0]: row[1] for row in cur.fetchall()}
        peak_h = max(hourly, key=hourly.get, default="-")
        peak_v = max(hourly.values(), default=0)

        # 食事記録（アプリは朝食/昼食/夕食/間食の4スロットを廃止し food に統合済み。
        # 旧データ互換のため4キーも合わせて読む）
        cur.execute(f"SELECT user_id, payload FROM daily_meals WHERE date={PH}", (target_date,))
        MEAL_KEYS = ("food", "breakfast", "lunch", "dinner", "snack")
        meal_count = meal_photo = meal_text = 0
        meal_users = set()
        for uid, payload_str in cur.fetchall():
            try:
                pl = json.loads(payload_str)
                user_has_record = False
                for key in MEAL_KEYS:
                    for item in pl.get(key, {}).get("items", []):
                        if not item.get("result"):
                            continue
                        meal_count += 1
                        user_has_record = True
                        if item.get("isText"):
                            meal_text += 1
                        else:
                            meal_photo += 1
                if user_has_record:
                    meal_users.add(uid)
            except Exception:
                pass

        # 直近7日 Bカウント・体重・運動
        cur.execute(
            f"SELECT date, AVG(b_count) FROM daily_b_count WHERE date>={PH} GROUP BY date ORDER BY date",
            (start_7d,),
        )
        b_trend = [(r[0][5:], round(float(r[1]), 1)) for r in cur.fetchall()]

        cur.execute(
            f"SELECT date, AVG(weight) FROM daily_weight WHERE date>={PH} GROUP BY date ORDER BY date",
            (start_7d,),
        )
        w_trend = [(r[0][5:], round(float(r[1]), 1)) for r in cur.fetchall()]

        cur.execute(
            f"SELECT date, AVG(ex_b_count) FROM daily_exercise WHERE date>={PH} GROUP BY date ORDER BY date",
            (start_7d,),
        )
        ex_trend = [(r[0][5:], round(float(r[1]), 1)) for r in cur.fetchall()]

        # 直近30日 個人数
        cur.execute("SELECT COUNT(DISTINCT user_id) FROM daily_b_count WHERE date>={0}".format(PH), (start_30d,))
        active_b_users = cur.fetchone()[0] or 0
        cur.execute("SELECT COUNT(DISTINCT user_id) FROM daily_weight WHERE date>={0}".format(PH), (start_30d,))
        active_w_users = cur.fetchone()[0] or 0

    finally:
        conn.close()

    # ── HTML 組み立て ──────────────────────────
    def trend_rows(rows, unit, color):
        if not rows:
            return '<tr><td colspan="3" style="color:#9CA3AF;padding:8px">データなし</td></tr>'
        max_v = max(v for _, v in rows)
        return "".join(
            f'<tr><td style="padding:4px 8px;font-size:13px;color:#6B7280">{d}</td>'
            f'<td style="padding:4px 8px;font-size:14px;font-weight:800;color:#374151;text-align:right">{v} {unit}</td>'
            f'<td style="padding:4px 8px;width:150px"><div style="background:#E5E7EB;border-radius:4px;overflow:hidden;height:8px">'
            f'{_bar_html(int(v * 10), int(max_v * 10), color)}'
            f'</div></td></tr>'
            for d, v in rows
        )

    def hour_rows():
        if not hourly:
            return '<tr><td colspan="3" style="color:#9CA3AF;padding:8px">データなし</td></tr>'
        max_v = max(hourly.values())
        rows = ""
        for h in range(24):
            v = hourly.get(f"{h:02d}", 0)
            if v == 0:
                continue
            rows += (
                f'<tr><td style="padding:3px 8px;font-size:13px;color:#6B7280">{h}:00〜</td>'
                f'<td style="padding:3px 8px;font-size:13px;font-weight:800;text-align:right">{v}回</td>'
                f'<td style="padding:3px 8px;width:150px"><div style="background:#E5E7EB;border-radius:4px;overflow:hidden;height:8px">'
                f'{_bar_html(v, max_v, "#6366F1")}'
                f'</div></td></tr>'
            )
        return rows

    sent_at = now.strftime("%Y-%m-%d %H:%M JST")

    # 「AI減量コーチ｜今日の提案」はオーナー指示（2026-09-30）でレポートから削除した。
    # 中身が役に立たないうえ、載せるたびにAIを呼んで費用もかかっていたため。戻さないこと。

    return f"""<!DOCTYPE html><html lang="ja"><head><meta charset="UTF-8"></head>
<body style="margin:0;padding:0;background:#F3F4F6;font-family:-apple-system,'Helvetica Neue',Arial,sans-serif">
<div style="max-width:620px;margin:0 auto;padding:20px">
  <div style="background:linear-gradient(135deg,#FF6B35,#e55a25);color:#fff;border-radius:14px 14px 0 0;padding:22px 24px">
    <div style="font-size:20px;font-weight:900">🏋️ ABダイエット デイリーレポート</div>
    <div style="font-size:13px;margin-top:6px;opacity:.88">対象日: {target_date}</div>
  </div>
  <div style="background:#fff;padding:24px;border-radius:0 0 14px 14px">
    <!-- 「利用統計」と「食事記録」のカードはオーナー指示（2026-12-27）で削除した（メール版と同じ）。戻さないこと。 -->

    <!-- 2. Bカウント推移 -->
    <div style="font-size:14px;font-weight:800;color:#374151;border-left:4px solid #FF6B35;padding-left:10px;margin-bottom:14px">
      🍽️ Bカウント推移（直近7日・集団平均）
    </div>
    <table style="width:100%;border-collapse:collapse;margin-bottom:24px">
      {trend_rows(b_trend, "B", "#FF6B35")}
    </table>

    <!-- 3. 体重推移 -->
    <div style="font-size:14px;font-weight:800;color:#374151;border-left:4px solid #FF6B35;padding-left:10px;margin-bottom:14px">
      ⚖️ 体重推移（直近7日・集団平均）
    </div>
    <table style="width:100%;border-collapse:collapse;margin-bottom:24px">
      {trend_rows(w_trend, "kg", "#10B981")}
    </table>

    <!-- 3b. 運動によるBカウント消費 -->
    <div style="font-size:14px;font-weight:800;color:#374151;border-left:4px solid #FF6B35;padding-left:10px;margin-bottom:14px">
      🏃 運動によるBカウント消費（直近7日・集団平均）
    </div>
    <table style="width:100%;border-collapse:collapse;margin-bottom:24px">
      {trend_rows(ex_trend, "B", "#6366F1")}
    </table>
    <div style="font-size:12px;color:#9CA3AF;margin-bottom:24px">
      記録ユーザー数（直近30日）— Bカウント: {active_b_users}名 / 体重: {active_w_users}名
    </div>

    <!-- 4. システム状況 -->
    <div style="font-size:14px;font-weight:800;color:#374151;border-left:4px solid #FF6B35;padding-left:10px;margin-bottom:14px">
      ⚙️ システム・解析状況（{target_date}）
    </div>
    <div style="font-size:13px;color:#374151;margin-bottom:8px">
      📌 解析ピーク時間帯: <strong style="color:#FF6B35">{peak_h}:00〜</strong>（{peak_v}回）
    </div>
    <table style="width:100%;border-collapse:collapse;margin-bottom:16px">
      {hour_rows()}
    </table>

  </div>
  <div style="text-align:center;font-size:11px;color:#9CA3AF;margin-top:16px">
    ABダイエット 自動レポート | 毎朝8:00 JST 配信<br>Generated: {sent_at}
  </div>
</div>
</body></html>"""


# ══════════════════════════════════════════════════════════════
#  3食こまめ記録ポイント（オーナー指示 2026-10-15）
#  朝・昼・夜の3回とも、その時間帯のうちに記録できた日に1ポイント。
#  10ポイントたまると「奥松の特別メッセージ」（動画）が見られる。
#  判定（その日の3つの時間帯がそろったか）は端末側で行い、ここでは「その日に1ポイント」を記録する。
#  動画のURLは管理画面から登録する（後日撮影・アップロードのため。未登録なら「近日公開」と出す）。
# ══════════════════════════════════════════════════════════════
MEAL_POINTS_GOAL = 10
SPECIAL_MESSAGE_URL_KEY = "special-message-url"
# 100ポイントで「キーラン君ステッカープレゼント」のメッセージを1回だけ出す（オーナー指示 2026-11-17）
MEAL_POINTS_STICKER_GOAL = 100


def _sticker_shown(uid):
    """ステッカーのメッセージを表示済みか。読めなければ True（＝出さない側に倒す。2回出さないため）。"""
    try:
        conn = _get_conn()
        try:
            cur = conn.cursor()
            cur.execute(f"SELECT 1 FROM meal_point_sticker WHERE user_id={PH}", (uid,))
            return cur.fetchone() is not None
        finally:
            conn.close()
    except Exception as e:
        app.logger.warning("meal_point_sticker read skipped: %s", e)
        return True


def _meal_points_of(uid):
    conn = _get_conn()
    try:
        cur = conn.cursor()
        cur.execute(f"SELECT date FROM meal_points WHERE user_id={PH} ORDER BY date", (uid,))
        return [str(r[0])[:10] for r in cur.fetchall()]
    finally:
        conn.close()


def _bonus_points_by_user(cur, uid=None):
    """{user_id: ボーナスの合計}。表が読めなくても例外にしない（ポイントの表示を止めない）。"""
    try:
        if uid is None:
            cur.execute("SELECT user_id, SUM(points) FROM meal_point_bonus GROUP BY user_id")
        else:
            cur.execute(f"SELECT user_id, SUM(points) FROM meal_point_bonus WHERE user_id={PH} GROUP BY user_id", (uid,))
        return {r[0]: int(r[1] or 0) for r in cur.fetchall()}
    except Exception as e:
        if USE_PG:
            try:
                cur.connection.rollback()
            except Exception:
                pass
        app.logger.warning("meal_point_bonus read skipped: %s", e)
        return {}


def _bonus_points_of(uid):
    conn = _get_conn()
    try:
        return _bonus_points_by_user(conn.cursor(), uid).get(uid, 0)
    finally:
        conn.close()


def _special_message_url():
    try:
        return (_get_setting(SPECIAL_MESSAGE_URL_KEY, "") or "").strip()
    except Exception:
        return ""


def _meal_points_payload(uid):
    dates = _meal_points_of(uid)
    bonus = _bonus_points_of(uid)
    points = len(dates) + bonus           # 3食そろった日の数＋ボーナス（はじめの3ステップなど）
    unlocked = points >= MEAL_POINTS_GOAL
    url = _special_message_url()
    return {
        "points": points,
        "bonus": bonus,
        "goal": MEAL_POINTS_GOAL,
        "dates": dates[-60:],
        "unlocked": unlocked,
        # 10ポイントに届いた人にだけURLを渡す（届いていない人には「準備中かどうか」だけ）
        "message_ready": bool(url),
        "message_url": url if unlocked else None,
        "sticker_goal": MEAL_POINTS_STICKER_GOAL,
        # 100ポイントに届いていて、まだ一度も表示していない人だけ True
        "sticker_due": points >= MEAL_POINTS_STICKER_GOAL and not _sticker_shown(uid),
    }


def _mame_points_stats(target_date, days=7):
    """デイリーレポート用：こまめポイント（こまめ記録ポイント）を昨日何人が獲得したか
    （オーナー指示 2026-10-17。2026-10-24 に呼び名を「まめ」→「こまめ」へ）。直近 days 日の推移と、
    累計の達成者数、**累計ポイントの上位5人**（オーナー指示 2026-10-24。ここだけ名前を出す）も返す。
    読めなくてもレポートは止めない（None を返す）。"""
    try:
        end = datetime.date.fromisoformat(target_date)
        start = (end - datetime.timedelta(days=days - 1)).isoformat()
        conn = _get_conn()
        try:
            cur = conn.cursor()
            cur.execute(f"SELECT date, COUNT(*) FROM meal_points WHERE date>={PH} AND date<={PH} GROUP BY date",
                        (start, target_date))
            by_day = {str(r[0])[:10]: r[1] for r in cur.fetchall()}
            cur.execute(f"SELECT user_id, COUNT(*), MAX(date), "
                        f"SUM(CASE WHEN date>={PH} THEN 1 ELSE 0 END) "
                        f"FROM meal_points WHERE date<={PH} GROUP BY user_id", (start, target_date))
            per_user = [(r[0], int(r[1]), str(r[2])[:10], int(r[3] or 0)) for r in cur.fetchall()]
            # ボーナス（はじめの3ステップなど）も累計に入れる。ボーナスだけの人も「持っている人」に数える
            bonus = _bonus_points_by_user(cur)
            seen = {r[0] for r in per_user}
            per_user = [(u, c + bonus.get(u, 0), l, w) for u, c, l, w in per_user]
            per_user += [(u, b, "", 0) for u, b in bonus.items() if u not in seen and b > 0]
            counts = [c for _u, c, _l, _w in per_user]
            names = {}
            if per_user:
                cur.execute("SELECT user_id, display_name FROM user_profile")
                names = {r[0]: (r[1] or "").strip() for r in cur.fetchall()}
        finally:
            conn.close()
    except Exception as e:
        app.logger.warning("mame points stats skipped: %s", e)
        return None
    # 上位5人：累計ポイントが多い順。同点なら直近7日に多く獲得した人、さらに最後に獲得した日が新しい人。
    # 順位は同点なら同じ数字にする（1位・2位・2位・4位…）。
    ranked = sorted(per_user, key=lambda r: r[2], reverse=True)      # 最後に獲得した日が新しい順
    ranked = sorted(ranked, key=lambda r: (-r[1], -r[3]))           # 累計 → 直近7日（並びは安定）
    top = []
    for i, (uid, pts, last, week) in enumerate(ranked[:5]):
        rank = i + 1 if i == 0 or pts != top[-1]["points"] else top[-1]["rank"]
        top.append({"rank": rank, "name": (names.get(uid) or f"会員{uid[:4]}")[:12],
                    "points": pts, "week": week, "last": last or None})
    trend = [{"date": (end - datetime.timedelta(days=i)).isoformat(),
              "earned": by_day.get((end - datetime.timedelta(days=i)).isoformat(), 0)}
             for i in range(days - 1, -1, -1)]
    return {
        "date": target_date,
        "earned": by_day.get(target_date, 0),
        "trend": trend,
        "goal": MEAL_POINTS_GOAL,
        "holders": len(counts),
        "unlocked": sum(1 for c in counts if c >= MEAL_POINTS_GOAL),
        "top": top,
    }


@app.route("/api/meal-points", methods=["GET", "POST"])
def api_meal_points():
    """GET：ポイントの合計など。POST {user_id, date}：その日の1ポイントを記録する。"""
    if request.method == "GET":
        uid = (request.args.get("user_id") or "").strip()
    else:
        body = request.get_json(silent=True) or {}
        uid = (body.get("user_id") or "").strip()
    if not uid or len(uid) > 100:
        return jsonify({"error": "user_id がありません"}), 400
    if request.method == "POST":
        date = str(body.get("date") or "")[:10]
        today = datetime.datetime.now(JST).date()
        try:
            d = datetime.date.fromisoformat(date)
        except ValueError:
            return jsonify({"error": "日付が正しくありません"}), 400
        # その日のうちに（深夜0〜4時は前日の夜として）記録した分だけ。過去の日はさかのぼって付けない。
        if d not in (today, today - datetime.timedelta(days=1)):
            return jsonify({"error": "今日の分だけ記録できます"}), 400
        try:
            with _db_lock:
                conn = _get_conn()
                try:
                    cur = conn.cursor()
                    cur.execute(
                        f"INSERT INTO meal_points (user_id, date, created_at) VALUES ({PH},{PH},{PH}) "
                        f"ON CONFLICT DO NOTHING",
                        (uid, date, datetime.datetime.now(JST).isoformat()))
                    conn.commit()
                finally:
                    conn.close()
        except Exception as e:
            app.logger.warning("meal_points insert failed: %s", e)
            return jsonify({"error": "保存できませんでした"}), 500
    try:
        return jsonify(_meal_points_payload(uid))
    except Exception as e:
        app.logger.warning("meal_points read failed: %s", e)
        return jsonify({"error": "読み込めませんでした"}), 500


@app.route("/api/meal-points/sticker", methods=["POST"])
def api_meal_points_sticker():
    """POST {user_id}：「キーラン君ステッカープレゼント」を表示する直前に、この会員の1回を確保する。
    主キーで1行しか入らないので、2つの端末・タブで同時に開いても出るのは1つだけ（claimed）。"""
    body = request.get_json(silent=True) or {}
    uid = str(body.get("user_id") or "").strip()
    if not uid or len(uid) > 100:
        return jsonify({"error": "user_id がありません"}), 400
    try:
        points = len(_meal_points_of(uid)) + _bonus_points_of(uid)
    except Exception as e:
        app.logger.warning("meal_point_sticker points read failed: %s", e)
        return jsonify({"claimed": False}), 503
    if points < MEAL_POINTS_STICKER_GOAL:
        return jsonify({"claimed": False, "points": points})
    try:
        with _db_lock:
            conn = _get_conn()
            try:
                cur = conn.cursor()
                cur.execute(
                    f"INSERT INTO meal_point_sticker (user_id, points, shown_at) VALUES ({PH},{PH},{PH}) "
                    f"ON CONFLICT DO NOTHING",
                    (uid, points, datetime.datetime.now(JST).isoformat()))
                claimed = cur.rowcount == 1
                conn.commit()
            finally:
                conn.close()
    except Exception as e:
        app.logger.warning("meal_point_sticker insert failed: %s", e)
        return jsonify({"claimed": False}), 503
    return jsonify({"claimed": claimed, "points": points})


# ══════════════════════════════════════════════════════════════
#  はじめの3ステップ（オーナー指示 2026-11-08）
#  新規登録から7日以内の会員の記録画面の上部にチェックリストを出す：
#    ①食事を写真で1枚記録 ②体重を記録 ③運動を1件記録
#  3つそろったらお祝いと、こまめポイント＋1（meal_point_bonus。1人1回だけ）。
#  7日たつか、3つそろって受け取ったら出さない。
#  「新規登録」は billing と同じ _first_activity_date()（記録・解析のいちばん古い日。無ければ今日）。
#  ポイントは端末の申告だけでは付けない：写真（action_log の photo）・体重（daily_weight）・
#  運動（daily_exercise）がサーバーに届いているかを確かめてから付ける。
# ══════════════════════════════════════════════════════════════
ONBOARDING_DAYS = 7
ONBOARDING_BONUS_POINTS = 1
ONBOARDING_BONUS_REASON = "onboarding-3steps"
ONBOARDING_STEPS = ("photo", "weight", "exercise")


def _onboarding_steps(uid):
    """サーバーに届いている記録から、3つのステップが済んでいるかを返す。"""
    out = {k: False for k in ONBOARDING_STEPS}
    conn = _get_conn()
    try:
        cur = conn.cursor()
        cur.execute(f"SELECT 1 FROM action_log WHERE user_id={PH} AND action='photo' LIMIT 1", (uid,))
        out["photo"] = cur.fetchone() is not None
        cur.execute(f"SELECT 1 FROM daily_weight WHERE user_id={PH} LIMIT 1", (uid,))
        out["weight"] = cur.fetchone() is not None
        # 運動：消費Bがある日か、内容（種類・時間など）が残っている日。削除して空になった日は数えない
        cur.execute(f"SELECT ex_b_count, detail FROM daily_exercise WHERE user_id={PH}", (uid,))
        for ex_b, detail in cur.fetchall():
            items = []
            try:
                items = json.loads(detail) if detail else []
            except (TypeError, ValueError):
                items = []
            if (ex_b or 0) > 0 or (isinstance(items, list) and len(items) > 0):
                out["exercise"] = True
                break
    finally:
        conn.close()
    return out


def _onboarding_claimed(uid):
    conn = _get_conn()
    try:
        cur = conn.cursor()
        cur.execute(f"SELECT 1 FROM meal_point_bonus WHERE user_id={PH} AND reason={PH}",
                    (uid, ONBOARDING_BONUS_REASON))
        return cur.fetchone() is not None
    finally:
        conn.close()


def _onboarding_state(uid, today=None):
    today = today or datetime.datetime.now(JST).date()
    first = _first_activity_date(uid) or today
    ends = first + datetime.timedelta(days=ONBOARDING_DAYS)
    claimed = _onboarding_claimed(uid)
    steps = _onboarding_steps(uid)
    return {
        "eligible": today < ends,             # 登録から7日以内
        "show": today < ends and not claimed,  # 画面に出すか
        "start": first.isoformat(),
        "ends": ends.isoformat(),              # この日から出さない
        "days_left": max(0, (ends - today).days),
        "steps": steps,
        "done": all(steps.values()),
        "claimed": claimed,
        "bonus_points": ONBOARDING_BONUS_POINTS,
    }


@app.route("/api/onboarding", methods=["GET"])
def api_onboarding():
    """はじめの3ステップの状態。読めないときは出さない（show=False）。"""
    uid = (request.args.get("user_id") or "").strip()
    if not uid or len(uid) > 100:
        return jsonify({"error": "user_id がありません"}), 400
    try:
        return jsonify(_onboarding_state(uid))
    except Exception as e:
        app.logger.warning("onboarding state failed: %s", e)
        return jsonify({"show": False, "eligible": False, "error": "読み込めませんでした"}), 500


@app.route("/api/onboarding/claim", methods=["POST"])
def api_onboarding_claim():
    """3つそろったら、こまめポイントのボーナスを付ける（1人1回）。
    200＝付けた（または付け済み）／409＝まだそろっていない・期間が過ぎた。"""
    body = request.get_json(silent=True) or {}
    uid = str(body.get("user_id") or "").strip()
    if not uid or len(uid) > 100:
        return jsonify({"error": "user_id がありません"}), 400
    try:
        st = _onboarding_state(uid)
        if not st["claimed"]:
            if not st["eligible"]:
                return jsonify({"claimed": False, "error": "期間が終わっています", **st}), 409
            if not st["done"]:
                return jsonify({"claimed": False, "error": "まだそろっていません", **st}), 409
            with _db_lock:
                conn = _get_conn()
                try:
                    cur = conn.cursor()
                    cur.execute(
                        f"INSERT INTO meal_point_bonus (user_id, reason, points, created_at) "
                        f"VALUES ({PH},{PH},{PH},{PH}) ON CONFLICT DO NOTHING",
                        (uid, ONBOARDING_BONUS_REASON, ONBOARDING_BONUS_POINTS,
                         datetime.datetime.now(JST).isoformat()))
                    conn.commit()
                finally:
                    conn.close()
            st = _onboarding_state(uid)
        return jsonify({"claimed": True, **st, "meal_points": _meal_points_payload(uid)})
    except Exception as e:
        app.logger.warning("onboarding claim failed: %s", e)
        return jsonify({"claimed": False, "error": "保存できませんでした"}), 500


@app.route("/api/admin/special-message", methods=["GET", "POST"])
@_admin_required
def admin_special_message():
    """【管理者専用】奥松の特別メッセージ（動画URL）の登録と、ポイントのたまり具合。"""
    if request.method == "POST":
        url = str((request.get_json(silent=True) or {}).get("url") or "").strip()
        if url and not re.match(r"^https://[^\s\"'<>]+$", url):
            return jsonify({"error": "https:// で始まるURLを入れてください"}), 400
        _set_setting(SPECIAL_MESSAGE_URL_KEY, url)
    conn = _get_conn()
    try:
        cur = conn.cursor()
        cur.execute("SELECT user_id, COUNT(*) FROM meal_points GROUP BY user_id")
        per = {r[0]: int(r[1]) for r in cur.fetchall()}
        for u, b in _bonus_points_by_user(cur).items():
            per[u] = per.get(u, 0) + b
        counts = [c for c in per.values() if c > 0]
        # 100ポイント（キーラン君ステッカー）に届いた会員：ジムでステッカーを渡すための一覧
        sticker = []
        reached = [u for u, c in per.items() if c >= MEAL_POINTS_STICKER_GOAL]
        if reached:
            cur.execute("SELECT user_id, display_name FROM user_profile")
            names = {r[0]: (r[1] or "").strip() for r in cur.fetchall()}
            shown = {}
            try:
                cur.execute("SELECT user_id, shown_at FROM meal_point_sticker")
                shown = {r[0]: str(r[1])[:10] for r in cur.fetchall()}
            except Exception:
                if USE_PG:
                    conn.rollback()
            sticker = sorted(({"name": (names.get(u) or f"会員{u[:4]}")[:20], "points": per[u],
                               "shown_on": shown.get(u)} for u in reached),
                             key=lambda x: -x["points"])
    finally:
        conn.close()
    return jsonify({
        "url": _special_message_url(),
        "goal": MEAL_POINTS_GOAL,
        "members_with_points": len(counts),
        "members_unlocked": sum(1 for c in counts if c >= MEAL_POINTS_GOAL),
        "points_total": sum(counts),
        "sticker_goal": MEAL_POINTS_STICKER_GOAL,
        "sticker_members": sticker,
    })


def _get_setting(key: str, default: str = "") -> str:
    """DB の settings テーブルから値を取得する。環境変数が優先。"""
    env_val = os.environ.get(key, "").strip()
    if env_val:
        return env_val
    conn = _get_conn()
    try:
        cur = conn.cursor()
        cur.execute(f"SELECT value FROM settings WHERE key={PH}", (key,))
        row = cur.fetchone()
        return row[0] if row else default
    finally:
        conn.close()


def _set_setting(key: str, value: str):
    """DB の settings テーブルに値を保存する。"""
    conn = _get_conn()
    try:
        cur = conn.cursor()
        if USE_PG:
            cur.execute(
                "INSERT INTO settings(key,value) VALUES(%s,%s) ON CONFLICT(key) DO UPDATE SET value=%s",
                (key, value, value),
            )
        else:
            cur.execute(
                "INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value),
            )
        conn.commit()
    finally:
        conn.close()


# ── メール送信の共通処理と、デイリーレポートの「サーバー経由の送信」 ─────────────
# 経緯（2026-10-23〜24）：GitHub Actions から Gmail へのログインが拒否され
# （SMTPServerDisconnected: Connection unexpectedly closed）、2日続けてレポートが届かなかった。
# GitHub の Secrets を直すにはオーナーが GitHub の設定画面を触る必要があり手間が大きいため、
#   ① GitHub からの送信に失敗したら、組み立て済みのレポートをサーバーへ送り、
#      サーバーに保存してある Gmail 設定（管理画面で入力）で送り直す
#   ② 最新のレポートはサーバーに1通だけ保存し、メールが全部だめでも管理画面で読めるようにする
#   ③ Gmail のアプリパスワードは管理画面のカードから入れ直せる（GitHub を触らなくてよい）
# にした。宛先は今までどおり _resolve_report_to()（オーナーだけ）。
LATEST_REPORT_KEY = "latest-daily-report"
REPORT_MAIL_STATUS_KEY = "daily-report-mail-status"
# 管理画面から入れた Gmail 設定は、Render の環境変数より優先する
# （_get_setting は環境変数が先なので、古い値が環境変数に残っていると入れ直しても効かないため）
GMAIL_SETTING_KEYS = ("GMAIL_USER", "GMAIL_APP_PASSWORD")


class MailSendError(Exception):
    """Gmail への送信に失敗した。stage は "connect" / "login" / "send"。"""

    def __init__(self, stage, original):
        self.stage = stage
        self.original = original
        super().__init__(f"{stage}: {type(original).__name__}: {original}")


def _get_db_setting(key: str) -> str:
    """環境変数を見ずに、settings テーブルの値だけを返す（読めなければ空）。"""
    try:
        conn = _get_conn()
        try:
            cur = conn.cursor()
            cur.execute(f"SELECT value FROM settings WHERE key={PH}", (key,))
            row = cur.fetchone()
            return row[0] if row and row[0] else ""
        finally:
            conn.close()
    except Exception:
        return ""


def _gmail_creds():
    """(送信元アドレス, アプリパスワード)。管理画面で入れた値 → 環境変数 の順。空白は除く。"""
    out = []
    for key in GMAIL_SETTING_KEYS:
        v = _get_db_setting(key) or os.environ.get(key, "")
        out.append("".join((v or "").split()))
    return out[0], out[1]


def _smtp_send(user: str, password: str, to: str, raw: bytes):
    """Gmail で1通送る。465(SSL) で接続や送信が切れたら 587(STARTTLS) で1回だけやり直す。
    パスワードが違うと言われた（SMTPAuthenticationError）ときはやり直さない（何度試しても同じで、
    失敗を重ねると Google にロックされやすくなるため）。"""
    last = None
    for mode in ("ssl", "starttls"):
        stage = "connect"
        try:
            if mode == "ssl":
                smtp = smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30)
            else:
                smtp = smtplib.SMTP("smtp.gmail.com", 587, timeout=30)
            with smtp:
                if mode == "starttls":
                    smtp.starttls()
                stage = "login"
                smtp.login(user, password)
                stage = "send"
                smtp.sendmail(user, [to], raw)
            return mode
        except smtplib.SMTPAuthenticationError as e:
            raise MailSendError("login", e)
        except Exception as e:   # noqa: BLE001
            last = MailSendError(stage, e)
            print(f"[MAIL][WARN] {mode} で送信失敗: {last}")
    raise last


def _mail_error_hint(err) -> str:
    """送信失敗の理由を、オーナーが次に何をすればよいか分かる日本語にする。"""
    stage = getattr(err, "stage", "")
    if stage == "login":
        return ("Gmail がログインを拒否しました。アプリパスワードが無効になっている可能性が高いです"
                "（Google アカウントのパスワードを変えると、アプリパスワードは自動で無効になります）。"
                "新しいアプリパスワードを発行して、このカードの欄に入れ直してください。")
    if stage == "connect":
        return "Gmail のサーバーにつながりませんでした。一時的な不調の可能性があります。時間をおいて「もう一度送る」を押してください。"
    if stage == "send":
        return "ログインはできましたが、送信の途中で切れました。時間をおいて「もう一度送る」を押してください。"
    return f"送信に失敗しました（{err}）"


def _build_report_mime(subject: str, html: str, images: dict, gmail_user: str, to: str):
    """send_report.py の send_email と同じ形（本文＋cid参照の画像）でメールを組み立てる。"""
    from email.mime.image import MIMEImage
    msg = MIMEMultipart("alternative")
    msg["Subject"] = Header(subject, "utf-8")
    msg["From"] = gmail_user
    msg["To"] = to
    msg.attach(MIMEText("ABダイエット デイリーレポート\nHTMLメールをご覧ください。", "plain", "utf-8"))
    related = MIMEMultipart("related")
    related.attach(MIMEText(html, "html", "utf-8"))
    for cid, b64 in (images or {}).items():
        try:
            png = base64.b64decode(b64)
        except Exception:
            continue
        img = MIMEImage(png, name=f"{cid}.png")
        img.add_header("Content-ID", f"<{cid}>")
        img.add_header("Content-Disposition", "inline", filename=f"{cid}.png")
        related.attach(img)
    msg.attach(related)
    return msg


def _load_report_setting(key: str):
    raw = _get_db_setting(key)
    if not raw:
        return None
    try:
        return json.loads(raw)
    except Exception:
        return None


def _set_mail_status(report_date, ok, via="", error="", github_error=""):
    st = {"report_date": report_date, "ok": bool(ok), "via": via, "error": error,
          "github_error": github_error,
          "at": datetime.datetime.now(JST).strftime("%Y-%m-%d %H:%M")}
    _set_setting(REPORT_MAIL_STATUS_KEY, json.dumps(st, ensure_ascii=False))
    return st


def _send_stored_report(github_error=""):
    """保存してある最新のレポートを、サーバーの Gmail 設定で送る。状況を保存して返す。"""
    rep = _load_report_setting(LATEST_REPORT_KEY)
    if not rep:
        return _set_mail_status("", False, error="保存されたレポートがありません（翌朝8時の実行で届きます）。")
    user, pw = _gmail_creds()
    if not user or not pw:
        return _set_mail_status(rep.get("report_date", ""), False, github_error=github_error,
                                error="サーバーに Gmail の設定がありません。このカードの欄に入力してください。")
    to = _resolve_report_to()
    msg = _build_report_mime(rep.get("subject") or "[ABダイエット] デイリーレポート",
                             rep.get("html") or "", rep.get("images") or {}, user, to)
    try:
        _smtp_send(user, pw, to, msg.as_bytes())
    except Exception as e:   # noqa: BLE001
        print(f"[REPORT-MAIL][WARN] サーバーからの送信に失敗: {e}")
        return _set_mail_status(rep.get("report_date", ""), False, via="server",
                                error=_mail_error_hint(e), github_error=github_error)
    return _set_mail_status(rep.get("report_date", ""), True, via="server", github_error=github_error)


@app.route("/api/admin/report-relay", methods=["POST"])
@_admin_required
def admin_report_relay():
    """GitHub Actions（report/send_report.py）が、組み立て済みのレポートを送ってくる。
    最新の1通として保存し、GitHub 側で送れなかったときはサーバーから送る。"""
    d = request.get_json(silent=True) or {}
    html = d.get("html") or ""
    if not html:
        return jsonify({"error": "html がありません"}), 400
    images = d.get("images") or {}
    if not isinstance(images, dict):
        images = {}
    rep = {"report_date": str(d.get("report_date") or ""), "subject": str(d.get("subject") or ""),
           "html": html, "images": images,
           "stored_at": datetime.datetime.now(JST).strftime("%Y-%m-%d %H:%M")}
    _set_setting(LATEST_REPORT_KEY, json.dumps(rep, ensure_ascii=False))
    github_error = str(d.get("github_error") or "")[:300]
    if d.get("github_ok"):
        st = _set_mail_status(rep["report_date"], True, via="github")
    else:
        st = _send_stored_report(github_error=github_error)
    return jsonify({"stored": True, "sent": st["ok"], "via": st["via"], "error": st["error"]})


@app.route("/api/admin/report-mail")
@_admin_required
def admin_report_mail():
    """管理画面のカード用：最後のレポートの送信状況と Gmail 設定の有無。"""
    rep = _load_report_setting(LATEST_REPORT_KEY) or {}
    user, pw = _gmail_creds()
    return jsonify({
        "status": _load_report_setting(REPORT_MAIL_STATUS_KEY),
        "latest_date": rep.get("report_date") or "",
        "latest_stored_at": rep.get("stored_at") or "",
        "gmail_user": user,
        "gmail_configured": bool(user and pw),
        "report_to": _resolve_report_to(),
    })


@app.route("/api/admin/latest-report")
@_admin_required
def admin_latest_report():
    """保存してある最新のレポートを、画像を埋め込んだ1枚のHTMLとして返す（管理画面で読む用）。"""
    rep = _load_report_setting(LATEST_REPORT_KEY)
    if not rep:
        return jsonify({"error": "まだ保存されたレポートがありません"}), 404
    html = rep.get("html") or ""
    for cid, b64 in (rep.get("images") or {}).items():
        html = html.replace(f'"cid:{cid}"', f'"data:image/png;base64,{b64}"')
    return jsonify({"report_date": rep.get("report_date") or "", "html": html})


@app.route("/api/admin/report-mail/resend", methods=["POST"])
@_admin_required
def admin_report_mail_resend():
    st = _send_stored_report()
    return jsonify(st), (200 if st["ok"] else 502)


@app.route("/api/admin/report-mail/settings", methods=["POST"])
@_admin_required
def admin_report_mail_settings():
    """Gmail の送信元とアプリパスワードを保存し、その場で最新のレポートを送って確かめる。"""
    d = request.get_json(silent=True) or {}
    user = "".join(str(d.get("gmail_user") or "").split())
    pw = "".join(str(d.get("gmail_app_password") or "").split())
    if not user or "@" not in user:
        return jsonify({"error": "送信元の Gmail アドレスを入れてください"}), 400
    if len(pw) != 16:
        return jsonify({"error": "アプリパスワードは16文字です（スペースは入れても入れなくても大丈夫です）"}), 400
    _set_setting("GMAIL_USER", user)
    _set_setting("GMAIL_APP_PASSWORD", pw)
    st = _send_stored_report()
    return jsonify(st), (200 if st["ok"] else 502)


@app.route(f"{ADMIN_BASE}/setup-email", methods=["GET"])
@_admin_required
def setup_email_page():
    gmail_user = _get_setting("GMAIL_USER")
    report_to  = _resolve_report_to()
    saved = request.args.get("saved", "")

    err_msg = request.args.get("msg", "")
    if saved == "1":
        banner = '<div class="ok">✓ 保存しました！翌朝8時からメールが届きます。</div>'
    elif saved == "sent":
        banner = '<div class="ok">✅ テストメールを送信しました！受信ボックスをご確認ください。</div>'
    elif saved == "err":
        detail = f"<br><small style='font-weight:400'>{err_msg}</small>" if err_msg else ""
        banner = f'<div class="ng">❌ 送信に失敗しました{detail}</div>'
    else:
        banner = ""

    if gmail_user:
        test_btn = f'<form method="POST" action="{ADMIN_BASE}/send-test-report" style="margin-top:12px"><button class="btn test-btn" type="submit">📧 テストメールを今すぐ送信</button></form>'
    else:
        test_btn = '<p class="hint">※ 先に上のフォームを保存するとテスト送信ボタンが表示されます</p>'

    return f"""<!DOCTYPE html>
<html lang="ja"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>メール設定 — ABダイエット</title>
<style>
  body{{margin:0;padding:20px;background:#F3F4F6;font-family:-apple-system,'Helvetica Neue',Arial,sans-serif}}
  .card{{max-width:480px;margin:0 auto;background:#fff;border-radius:16px;padding:28px;box-shadow:0 2px 12px rgba(0,0,0,0.08)}}
  h1{{font-size:18px;font-weight:900;color:#374151;margin:0 0 6px}}
  p{{font-size:13px;color:#6B7280;margin:0 0 20px}}
  label{{display:block;font-size:13px;font-weight:700;color:#374151;margin-bottom:4px}}
  input{{width:100%;padding:10px 12px;border:1.5px solid #E5E7EB;border-radius:10px;font-size:14px;box-sizing:border-box;margin-bottom:14px}}
  input:focus{{outline:none;border-color:#FF6B35}}
  .btn{{width:100%;padding:13px;background:linear-gradient(135deg,#FF6B35,#e55a25);color:#fff;border:none;border-radius:10px;font-size:15px;font-weight:700;cursor:pointer}}
  .test-btn{{background:linear-gradient(135deg,#6366F1,#4F46E5)}}
  .ok{{background:#D1FAE5;color:#065F46;border-radius:10px;padding:12px;font-size:14px;font-weight:700;margin-bottom:16px}}
  .ng{{background:#FEE2E2;color:#991B1B;border-radius:10px;padding:12px;font-size:14px;font-weight:700;margin-bottom:16px}}
  .tip{{background:#FFF5F0;border-radius:10px;padding:14px;font-size:12px;color:#6B7280;margin-top:16px}}
  .tip strong{{color:#FF6B35}}
  .hint{{color:#9CA3AF;font-size:13px;margin-top:12px}}
  a{{color:#FF6B35}}
</style></head>
<body>
<div class="card">
  <h1>📧 メールレポート設定</h1>
  <p>毎朝8時に送るレポートのGmail設定をここで行えます</p>
  {banner}
  <form method="POST" action="{ADMIN_BASE}/setup-email-save">
    <label>送信元 Gmail アドレス</label>
    <input type="email" name="gmail_user" value="{gmail_user}" placeholder="rits.1159@gmail.com" required>
    <p class="hint">※ このアドレスのGmailアカウントから送信されます（アプリパスワードもこのアカウントのもの）。</p>
    <label>Gmail アプリパスワード（16桁）</label>
    <input type="password" name="gmail_app_password" placeholder="xxxx xxxx xxxx xxxx" required>
    <label>送信先メールアドレス</label>
    <input type="email" name="report_to" value="{report_to}" required>
    <p class="hint">※ reallgym.tokyo@gmail.com は送信先に使えません（設定しても {REPORT_TO_DEFAULT} に送られます）。</p>
    <button class="btn" type="submit">💾 保存する</button>
  </form>
  {test_btn}
  <div class="tip">
    <strong>アプリパスワードの取得方法：</strong><br>
    1. <a href="https://myaccount.google.com/apppasswords" target="_blank">このリンク</a> を開く<br>
    2. アプリ名に「AB Diet」と入力 → 「作成」<br>
    3. 表示された16桁をコピーして上の欄に貼り付ける<br><br>
    ※ リンクが開かない場合は先に
    <a href="https://myaccount.google.com/signinoptions/two-step-verification" target="_blank">2段階認証</a>
    を有効にしてください
  </div>
</div>
</body></html>"""


@app.route(f"{ADMIN_BASE}/setup-email-save", methods=["POST"])
@_admin_required
def api_setup_email():
    gmail_user = (request.form.get("gmail_user") or "").strip()
    gmail_pass = (request.form.get("gmail_app_password") or "").strip()
    report_to  = (request.form.get("report_to") or "").strip()
    if not gmail_user or not gmail_pass or not report_to:
        return "入力が不足しています", 400
    _set_setting("GMAIL_USER", gmail_user)
    _set_setting("GMAIL_APP_PASSWORD", gmail_pass)
    _set_setting("REPORT_TO", report_to)
    from flask import redirect
    return redirect(f"{ADMIN_BASE}/setup-email?saved=1")


@app.route(f"{ADMIN_BASE}/send-test-report", methods=["POST"])
@_admin_required
def api_send_test_report():
    from flask import redirect
    from urllib.parse import quote
    try:
        _send_daily_report()
        return redirect(f"{ADMIN_BASE}/setup-email?saved=sent")
    except Exception as e:
        return redirect(f"{ADMIN_BASE}/setup-email?saved=err&msg={quote(str(e))}")


# バックアップ対象のテーブル一覧（全データ）
_BACKUP_TABLES = [
    "daily_b_count", "daily_weight", "daily_exercise", "daily_meals",
    "daily_diary", "user_profile", "staff_comments", "usage_log", "settings",
    "email_accounts",   # メールのハッシュと記録の対応（アドレスそのものは入っていない）。無いと復元後にログインできない
    "gym_roster",       # ジムのプランの契約者リスト（ハッシュだけ）。無いと復元後にジム会員が有料扱いになる
    "weight_removed",   # 管理画面で消した体重の入力ミス（無いと復元後に端末から送り直されて復活する）
]


def build_db_backup_json():
    """全テーブルの中身をJSON文字列にまとめて返す（列名＋行データ）。
    スキーマ非依存でcursor.descriptionから列名を取得する。"""
    dump = {
        "generated_at": datetime.datetime.now(JST).isoformat(),
        "use_pg": USE_PG,
        "tables": {},
    }
    conn = _get_conn()
    try:
        cur = conn.cursor()
        for tbl in _BACKUP_TABLES:
            try:
                cur.execute(f"SELECT * FROM {tbl}")
                cols = [d[0] for d in cur.description]
                rows = [list(r) for r in cur.fetchall()]
                dump["tables"][tbl] = {"columns": cols, "rows": rows}
            except Exception as _e:
                dump["tables"][tbl] = {"error": str(_e)}
    finally:
        conn.close()
    return json.dumps(dump, ensure_ascii=False, default=str)


def _make_backup_attachment():
    """バックアップJSONをgzip圧縮してメール添付パーツを作る。(part, 行数合計) を返す。"""
    raw = build_db_backup_json().encode("utf-8")
    total_rows = 0
    try:
        total_rows = sum(len(t.get("rows", [])) for t in json.loads(raw)["tables"].values()
                         if isinstance(t, dict))
    except Exception:
        pass
    gz = gzip.compress(raw)
    fname = f"ab-diet-backup-{datetime.datetime.now(JST).strftime('%Y%m%d')}.json.gz"
    part = MIMEBase("application", "gzip")
    part.set_payload(gz)
    encoders.encode_base64(part)
    part.add_header("Content-Disposition", f'attachment; filename="{fname}"')
    return part, total_rows


def _send_daily_report():
    gmail_user, gmail_pass = _gmail_creds()
    report_to  = _resolve_report_to()
    if not gmail_user or not gmail_pass or not report_to:
        raise ValueError(f"メール設定が未登録です。{ADMIN_BASE}/setup-email で設定してください。")

    target_date = (datetime.datetime.now(JST) - datetime.timedelta(days=1)).strftime("%Y-%m-%d")
    html_body = _build_report_html(target_date)
    msg = MIMEMultipart("alternative")
    msg["Subject"] = Header(f"[ABダイエット] デイリーレポート {target_date}", "utf-8")
    msg["From"]    = gmail_user
    msg["To"]      = report_to
    msg.attach(MIMEText("ABダイエット デイリーレポートです。HTMLメールをご覧ください。", "plain", "utf-8"))
    msg.attach(MIMEText(html_body, "html", "utf-8"))
    _smtp_send(gmail_user, gmail_pass, report_to, msg.as_bytes())


def _send_backup_email():
    """全データのバックアップ(.json.gz)をメール添付で送る。復元用の命綱。"""
    gmail_user, gmail_pass = _gmail_creds()
    report_to  = _resolve_report_to()
    if not gmail_user or not gmail_pass or not report_to:
        print("[BACKUP][WARN] メール未設定のためバックアップを送れません")
        return
    part, total_rows = _make_backup_attachment()
    today = datetime.datetime.now(JST).strftime("%Y-%m-%d")
    msg = MIMEMultipart("mixed")
    msg["Subject"] = Header(f"[ABダイエット] データバックアップ {today}（{total_rows}件）", "utf-8")
    msg["From"]    = gmail_user
    msg["To"]      = report_to
    note = ("<p>ABダイエットの全データのバックアップです。<br>"
            "<b>このメールは削除せず保管してください。</b>万一またデータが消えても、"
            "この添付ファイルから復元できます。</p>")
    msg.attach(MIMEText(note, "html", "utf-8"))
    msg.attach(part)
    _smtp_send(gmail_user, gmail_pass, report_to, msg.as_bytes())
    print(f"[BACKUP] バックアップメールを送信しました（{total_rows}件）")


def _maybe_send_backup(force=False):
    """1日1回だけバックアップメールを送る（本番DB接続時のみ）。
    settingsに最終送信日を記録し、再起動が続いても多重送信しない。"""
    if not USE_PG:
        return
    today = datetime.datetime.now(JST).strftime("%Y-%m-%d")
    if not force and _get_setting("LAST_BACKUP_DATE") == today:
        return
    try:
        _send_backup_email()
        _set_setting("LAST_BACKUP_DATE", today)
    except Exception as _e:
        print(f"[BACKUP][WARN] バックアップ送信に失敗: {_e}")


@app.route(f"{ADMIN_BASE}/backup", methods=["GET"])
@_admin_required
def download_backup():
    """管理者が今すぐ全データのバックアップ(.json.gz)をダウンロードする。"""
    raw = build_db_backup_json().encode("utf-8")
    gz = gzip.compress(raw)
    fname = f"ab-diet-backup-{datetime.datetime.now(JST).strftime('%Y%m%d-%H%M')}.json.gz"
    return Response(
        gz,
        mimetype="application/gzip",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )


def _restore_legacy_accounts(cur, old):
    """古いバックアップの accounts（平文のメール＋パスワード）を、メールのハッシュだけの email_accounts に直して入れる。
    平文のアドレス・パスワードはDBに入れない。鍵が無ければ何も入れない（あとで移せないため、その旨を返す）。"""
    if not isinstance(old, dict) or "columns" not in old:
        return None
    cols, rows = old["columns"], old.get("rows", [])
    if not _email_key():
        return {"rows_in_backup": len(rows), "inserted": 0,
                "note": "EMAIL_HASH_KEY が未設定のため、メールアドレスの対応は戻していません"}
    if "email" not in cols or "user_id" not in cols:
        return None
    ie, iu = cols.index("email"), cols.index("user_id")
    ic = cols.index("created_at") if "created_at" in cols else None
    inserted = 0
    for row in rows:
        try:
            eh = _email_hash(row[ie])
            cur.execute(f"SELECT 1 FROM email_accounts WHERE email_hash={PH} OR user_id={PH}", (eh, row[iu]))
            if cur.fetchone():
                continue
            cur.execute(f"INSERT INTO email_accounts (email_hash, user_id, created_at, last_login_at) VALUES ({PH},{PH},{PH},NULL)",
                        (eh, row[iu], (row[ic] if ic is not None else None) or datetime.datetime.now(JST).isoformat()))
            inserted += 1
        except Exception:
            pass
    return {"rows_in_backup": len(rows), "inserted": inserted}


@app.route(f"{ADMIN_BASE}/restore", methods=["GET"])
@_admin_required
def restore_page():
    """ブラウザからバックアップファイルをアップロードして復元する画面（コマンド操作不要）。"""
    html = """<!doctype html><html lang="ja"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>データ復元</title>
<style>
 body{font-family:sans-serif;max-width:560px;margin:40px auto;padding:0 16px;line-height:1.7;color:#222}
 h1{font-size:20px}.card{border:1px solid #ddd;border-radius:12px;padding:20px;margin-top:16px}
 input[type=file]{margin:12px 0}
 button{background:#FF6B35;color:#fff;border:0;border-radius:8px;padding:12px 20px;font-size:16px;font-weight:700}
 .note{color:#6B7280;font-size:13px}#result{white-space:pre-wrap;background:#f6f6f6;border-radius:8px;padding:12px;margin-top:12px;display:none}
</style></head><body>
<h1>📥 データ復元</h1>
<p class="note">バックアップファイル（ab-diet-backup-*.json.gz）を選んで「復元する」を押してください。
既存のデータは上書きされず、足りない分だけ復元されます。</p>
<div class="card">
  <form id="f">
    <input type="file" id="file" accept=".gz,.json" required><br>
    <button type="submit">復元する</button>
  </form>
  <div id="result"></div>
</div>
<script>
document.getElementById('f').addEventListener('submit', async (e)=>{
  e.preventDefault();
  const fi=document.getElementById('file'); const r=document.getElementById('result');
  if(!fi.files[0]){return;}
  r.style.display='block'; r.textContent='復元中…';
  const fd=new FormData(); fd.append('file', fi.files[0]);
  try{
    const res=await fetch('restore-backup',{method:'POST',body:fd});
    const j=await res.json();
    r.textContent = res.ok ? ('✅ 復元しました\\n'+JSON.stringify(j.restored,null,2)) : ('⚠️ '+(j.error||'失敗'));
  }catch(err){ r.textContent='⚠️ 通信エラー: '+err; }
});
</script></body></html>"""
    return Response(html, mimetype="text/html")


@app.route(f"{ADMIN_BASE}/restore-backup", methods=["POST"])
@_admin_required
def restore_backup():
    """バックアップ(.json.gz か 生JSON)を受け取り、全テーブルへ復元する。
    既存行は上書きしない（ON CONFLICT DO NOTHING）。PostgreSQL接続時のみ。"""
    if not USE_PG:
        return jsonify({"error": "PostgreSQLに接続していないため復元できません"}), 400
    f = request.files.get("file")
    data = f.read() if f else request.get_data()
    try:
        raw = gzip.decompress(data)
    except Exception:
        raw = data
    try:
        dump = json.loads(raw.decode("utf-8"))
    except Exception as e:
        return jsonify({"error": f"バックアップの読み込みに失敗: {e}"}), 400

    result = {}
    conn = _get_conn()
    try:
        cur = conn.cursor()
        for tbl, tdata in (dump.get("tables") or {}).items():
            if tbl not in _BACKUP_TABLES or not isinstance(tdata, dict) or "columns" not in tdata:
                continue
            cols = tdata["columns"]
            rows = tdata.get("rows", [])
            idx = [i for i, c in enumerate(cols) if c != "id"]  # id列はDB側で採番
            use_cols = [cols[i] for i in idx]
            if not use_cols:
                continue
            collist = ",".join(use_cols)
            placeholders = ",".join(["%s"] * len(use_cols))
            inserted = 0
            for row in rows:
                try:
                    cur.execute(
                        f"INSERT INTO {tbl} ({collist}) VALUES ({placeholders}) "
                        f"ON CONFLICT DO NOTHING",
                        [row[i] for i in idx],
                    )
                    if cur.rowcount and cur.rowcount > 0:
                        inserted += cur.rowcount
                except Exception:
                    pass
            result[tbl] = {"rows_in_backup": len(rows), "inserted": inserted}
        # 2026-12-27 より前のバックアップには、平文のメールの accounts が入っている。平文のままは戻さず、
        # メールのハッシュの形（email_accounts）に直して戻す（Codex 指摘 2026-12-27：戻さないとログインしても元の記録に戻れない）。
        legacy = _restore_legacy_accounts(cur, (dump.get("tables") or {}).get("accounts"))
        if legacy:
            result["accounts→email_accounts"] = legacy
        conn.commit()
    finally:
        conn.close()
    return jsonify({"ok": True, "restored": result})


@app.route("/api/setup", methods=["POST"])
@_admin_required
def setup():
    data = request.get_json()
    key = (data or {}).get("api_key", "").strip()
    if not key or not key.startswith("sk-"):
        return jsonify({"error": "正しいAPIキーを入力してください（sk- で始まるもの）"}), 400

    if not os.path.exists(ENV_PATH):
        open(ENV_PATH, "w").close()
    set_key(ENV_PATH, "ANTHROPIC_API_KEY", key)
    os.environ["ANTHROPIC_API_KEY"] = key

    return jsonify({"ok": True})


@app.route("/api/stats")
def get_stats():
    uid = request.args.get("user_id", "")
    now = datetime.datetime.now(JST)
    today_start = now.strftime("%Y-%m-%dT00:00:00")
    month_start = (now - datetime.timedelta(days=30)).strftime("%Y-%m-%dT00:00:00")

    conn = _get_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            f"SELECT COUNT(DISTINCT user_id) FROM usage_log WHERE created_at >= {PH}",
            (today_start,)
        )
        today_users = cur.fetchone()[0]

        cur.execute(
            f"""SELECT user_id, COUNT(*) cnt FROM usage_log
               WHERE created_at >= {PH}
               GROUP BY user_id ORDER BY cnt DESC""",
            (month_start,)
        )
        rows = cur.fetchall()
    finally:
        conn.close()

    ranking, my_rank, my_count = [], None, 0
    for i, (row_uid, cnt) in enumerate(rows):
        is_me = row_uid == uid
        ranking.append({"rank": i + 1, "count": cnt, "is_me": is_me})
        if is_me:
            my_rank, my_count = i + 1, cnt

    return jsonify({
        "today_users": today_users,
        "ranking": ranking[:10],
        "my_rank": my_rank,
        "my_count": my_count,
        "total_users": len(rows),
    })


@app.route("/api/daily-b", methods=["POST"])
def post_daily_b():
    """今日のBカウントを記録（全食事完了時に呼ばれる）"""
    data = request.get_json()
    uid     = (data or {}).get("user_id", "").strip()
    b_count = (data or {}).get("b_count", 0)
    date    = (data or {}).get("date", "")   # YYYY-MM-DD (JST)
    # キャラカレンダー用：その日の進捗スコア（0〜100・任意）。未指定なら既存値を保持する。
    chara_score = (data or {}).get("chara_score")
    try:
        chara_score = float(chara_score) if chara_score is not None else None
    except (TypeError, ValueError):
        chara_score = None
    if not uid or not date:
        return jsonify({"error": "パラメータ不足"}), 400

    ts = datetime.datetime.now(JST).isoformat()
    with _db_lock:
        conn = _get_conn()
        try:
            cur = conn.cursor()
            if USE_PG:
                cur.execute(
                    """INSERT INTO daily_b_count (user_id, date, b_count, chara_score, created_at)
                       VALUES (%s, %s, %s, %s, %s)
                       ON CONFLICT (user_id, date) DO UPDATE
                       SET b_count=%s,
                           chara_score=COALESCE(EXCLUDED.chara_score, daily_b_count.chara_score),
                           created_at=%s""",
                    (uid, date, b_count, chara_score, ts, b_count, ts)
                )
            else:
                cur.execute(
                    """INSERT INTO daily_b_count (user_id, date, b_count, chara_score, created_at)
                       VALUES (?, ?, ?, ?, ?)
                       ON CONFLICT(user_id, date) DO UPDATE
                       SET b_count=excluded.b_count,
                           chara_score=COALESCE(excluded.chara_score, daily_b_count.chara_score),
                           created_at=excluded.created_at""",
                    (uid, date, b_count, chara_score, ts)
                )
            conn.commit()
        finally:
            conn.close()
    return jsonify({"ok": True})


@app.route("/api/daily-weight", methods=["POST"])
def post_daily_weight():
    """今日の体重を記録（タップ入力時に呼ばれる）"""
    data = request.get_json()
    uid    = (data or {}).get("user_id", "").strip()
    weight = (data or {}).get("weight", 0)
    date   = (data or {}).get("date", "")   # YYYY-MM-DD (JST)
    try:
        weight = float(weight)
    except (TypeError, ValueError):
        weight = 0
    if not uid or not date or weight <= 0:
        return jsonify({"error": "パラメータ不足"}), 400
    ts = datetime.datetime.now(JST).isoformat()
    with _db_lock:
        conn = _get_conn()
        try:
            cur = conn.cursor()
            # 管理画面で入力ミスとして消した値が、端末から送り直されて復活しないようにする（違う値なら受け付ける）。
            # 判定は保存と同じロックの中で行う（判定と書き込みのあいだに削除が割り込むと、消した値が戻るため）。
            if _is_removed_weight(cur, uid, date, weight):
                return jsonify({"ok": True, "ignored": "removed"})
            if USE_PG:
                cur.execute(
                    """INSERT INTO daily_weight (user_id, date, weight, created_at)
                       VALUES (%s, %s, %s, %s)
                       ON CONFLICT (user_id, date) DO UPDATE SET weight=%s, created_at=%s""",
                    (uid, date, weight, ts, weight, ts)
                )
            else:
                cur.execute(
                    """INSERT INTO daily_weight (user_id, date, weight, created_at)
                       VALUES (?, ?, ?, ?)
                       ON CONFLICT(user_id, date) DO UPDATE SET weight=excluded.weight, created_at=excluded.created_at""",
                    (uid, date, weight, ts)
                )
            conn.commit()
        finally:
            conn.close()
    return jsonify({"ok": True})


# ══════════════════════════════════════════════════════════════
#  体重の入力ミスの候補と削除（オーナー指示 2026-11-17）
#  「10月14日以降で1人だけ外れ値のような値がある。記入ミスだと思うので、その値だけ削除して」。
#  サーバーからは本番のDBを直接さわれないので、管理画面に候補を出し、オーナーが確かめて1件ずつ消す。
#  候補＝その会員の体重の中央値から WEIGHT_OUTLIER_MIN_KG 以上かつ WEIGHT_OUTLIER_MIN_RATIO 以上ずれた記録
#  （体重の記録が WEIGHT_OUTLIER_MIN_RECORDS 回以上ある会員だけ。少ないと中央値があてにならない）。
#  消した値は weight_removed に残し、①同じ日・同じ値の送り直しを受け付けない ②履歴の取得で端末にも伝え、
#  端末に残っている同じ値を消してもらう（連携・ログインのときに端末の記録がサーバーへ送られて復活しないように）。
# ══════════════════════════════════════════════════════════════
WEIGHT_OUTLIER_MIN_KG = 8.0
WEIGHT_OUTLIER_MIN_RATIO = 0.12
WEIGHT_OUTLIER_MIN_RECORDS = 3
WEIGHT_OUTLIER_LIMIT = 50


def _same_weight(a, b):
    try:
        return abs(float(a) - float(b)) < 0.05
    except (TypeError, ValueError):
        return False


def _removed_weights_of(cur, uid):
    """その会員の、消した体重の一覧 [{date, weight}]。表が読めなければ空（履歴の表示は止めない）。"""
    try:
        cur.execute(f"SELECT date, weight FROM weight_removed WHERE user_id={PH} ORDER BY date", (uid,))
        return [{"date": str(d)[:10], "weight": float(w)} for d, w in cur.fetchall()]
    except Exception as e:
        app.logger.warning("weight_removed read skipped: %s", e)
        try:
            cur.connection.rollback()
        except Exception:
            pass
        return []


def _removed_key(weight):
    """weight_removed に残す値（0.1kg 単位にそろえる。同じ日に別の値を消しても、それぞれ残る）。"""
    return round(float(weight), 1)


def _is_removed_weight(cur, uid, date, weight):
    """その日に消した値のどれかと同じなら True。同じ日に何回消しても、消した値はすべて照合する。"""
    try:
        cur.execute(f"SELECT weight FROM weight_removed WHERE user_id={PH} AND date={PH}", (uid, date))
        rows = cur.fetchall()
    except Exception:
        try:
            cur.connection.rollback()
        except Exception:
            pass
        return False          # 判定できないときは受け付ける（体重の記録を止めない）
    return any(_same_weight(r[0], weight) for r in rows)


def _weight_outliers(limit=WEIGHT_OUTLIER_LIMIT):
    """体重の入力ミスの候補（ずれの大きい順）。会員ごとの中央値から大きく外れた1日の値。"""
    conn = _get_conn()
    try:
        cur = conn.cursor()
        cur.execute("SELECT user_id, date, weight FROM daily_weight WHERE weight>0 ORDER BY user_id, date")
        rows = cur.fetchall()
        cur.execute("SELECT user_id, display_name FROM user_profile")
        names = {r[0]: (r[1] or "").strip() for r in cur.fetchall()}
    finally:
        conn.close()
    by_uid = {}
    for uid, d, w in rows:
        by_uid.setdefault(uid, []).append((str(d)[:10], float(w)))
    out = []
    for uid, recs in by_uid.items():
        if len(recs) < WEIGHT_OUTLIER_MIN_RECORDS:
            continue
        ws = sorted(w for _, w in recs)
        n = len(ws)
        med = ws[n // 2] if n % 2 else (ws[n // 2 - 1] + ws[n // 2]) / 2
        for i, (d, w) in enumerate(recs):
            dev = w - med
            if abs(dev) < WEIGHT_OUTLIER_MIN_KG or abs(dev) < med * WEIGHT_OUTLIER_MIN_RATIO:
                continue
            prev = recs[i - 1] if i > 0 else None
            nxt = recs[i + 1] if i + 1 < len(recs) else None
            out.append({
                "user_id": uid,
                "name": names.get(uid) or f"会員{uid[:4]}",
                "date": d, "weight": w,
                "median": round(med, 1), "diff": round(dev, 1),
                "prev": {"date": prev[0], "weight": prev[1]} if prev else None,
                "next": {"date": nxt[0], "weight": nxt[1]} if nxt else None,
                "records": n,
            })
    out.sort(key=lambda x: abs(x["diff"]), reverse=True)
    return out[:limit]


@app.route("/api/admin/weight-outliers")
@_admin_required
def admin_weight_outliers():
    """【管理者専用】体重の入力ミスの候補の一覧。"""
    try:
        return jsonify({"items": _weight_outliers(),
                        "rule": {"min_kg": WEIGHT_OUTLIER_MIN_KG, "min_ratio": WEIGHT_OUTLIER_MIN_RATIO}})
    except Exception as e:
        app.logger.warning("weight outliers failed: %s", e)
        return jsonify({"error": "読み込めませんでした"}), 500


@app.route("/api/admin/weight-outliers/delete", methods=["POST"])
@_admin_required
def admin_weight_outlier_delete():
    """【管理者専用】体重の記録を1件だけ消す。{user_id, date, weight}。
    画面に出ていた値と今の値が同じときだけ消す（その間に本人が直していたら消さない）。"""
    d = request.get_json(silent=True) or {}
    uid = str(d.get("user_id") or "").strip()
    date = str(d.get("date") or "")[:10]
    weight = d.get("weight")
    if not uid or not date or not isinstance(weight, (int, float)):
        return jsonify({"error": "user_id・date・weight が必要です"}), 400
    with _db_lock:
        conn = _get_conn()
        try:
            cur = conn.cursor()
            cur.execute(f"SELECT weight FROM daily_weight WHERE user_id={PH} AND date={PH}", (uid, date))
            row = cur.fetchone()
            if not row:
                return jsonify({"error": "その日の体重の記録はもうありません"}), 404
            if not _same_weight(row[0], weight):
                return jsonify({"error": f"値が変わっています（いまは {float(row[0]):g}kg）。画面を読み込み直してください"}), 409
            cur.execute(f"DELETE FROM daily_weight WHERE user_id={PH} AND date={PH}", (uid, date))
            now = datetime.datetime.now(JST).isoformat()
            # 同じ日に前に消した値は上書きしない（それぞれの値の復活を防ぎ続けるため）
            cur.execute(f"""INSERT INTO weight_removed (user_id, date, weight, removed_at) VALUES ({PH},{PH},{PH},{PH})
                           ON CONFLICT (user_id, date, weight) DO NOTHING""",
                        (uid, date, _removed_key(row[0]), now))
            conn.commit()
        finally:
            conn.close()
    app.logger.info("weight record removed by admin (date=%s)", date)
    return jsonify({"ok": True, "date": date, "weight": float(weight)})


@app.route("/api/daily-diary", methods=["POST"])
def post_daily_diary():
    """その日のひとこと日記を保存（50字まで）。空文字で削除。"""
    data = request.get_json(silent=True) or {}
    uid   = (data.get("user_id") or "").strip()
    date  = (data.get("date") or "").strip()
    diary = (data.get("diary") or "").strip()[:50]
    if not uid or not date:
        return jsonify({"error": "パラメータ不足"}), 400

    ts = datetime.datetime.now(JST).isoformat()
    with _db_lock:
        conn = _get_conn()
        try:
            cur = conn.cursor()
            if not diary:
                cur.execute(f"DELETE FROM daily_diary WHERE user_id={PH} AND date={PH}", (uid, date))
            elif USE_PG:
                cur.execute(
                    """INSERT INTO daily_diary (user_id, date, diary, created_at)
                       VALUES (%s, %s, %s, %s)
                       ON CONFLICT (user_id, date) DO UPDATE SET diary=%s, created_at=%s""",
                    (uid, date, diary, ts, diary, ts)
                )
            else:
                cur.execute(
                    """INSERT INTO daily_diary (user_id, date, diary, created_at)
                       VALUES (?, ?, ?, ?)
                       ON CONFLICT(user_id, date) DO UPDATE SET diary=excluded.diary, created_at=excluded.created_at""",
                    (uid, date, diary, ts)
                )
            conn.commit()
        finally:
            conn.close()
    return jsonify({"ok": True})


EXERCISE_DETAIL_MAX_ITEMS = 20


def _clean_exercise_items(items):
    """アプリから届いた運動の内容を、保存用のJSON文字列にする（型・長さを絞る）。
    items が無い・リストでなければ None（＝既存の内容を残す）。空のリストは "[]"（＝運動なし）。"""
    if not isinstance(items, list):
        return None
    out = []
    for it in items[:EXERCISE_DETAIL_MAX_ITEMS]:
        if not isinstance(it, dict):
            continue
        typ = str(it.get("type") or "").strip()[:20]
        if not typ:
            continue
        row = {"type": typ}
        for k in ("min", "steps", "floors", "bc"):
            v = it.get(k)
            if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0:
                row[k] = round(float(v), 1) if k == "bc" else int(v)
        out.append(row)
    return json.dumps(out, ensure_ascii=False)


def _exercise_label(it):
    """運動1件の表示（「ウォーキング 30分」「階段 5階」「ウォーキング 8,000歩」「ジム」）。
    アプリの運動記録の一覧（renderExLog）と同じ見せ方。"""
    typ = it.get("type") or "運動"
    if typ == "階段" and it.get("floors"):
        return f"{typ} {it['floors']}階"
    if it.get("steps"):
        return f"{typ} {int(it['steps']):,}歩"
    if it.get("min"):
        return f"{typ} {it['min']}分"
    return typ


@app.route("/api/daily-exercise", methods=["POST"])
def post_daily_exercise():
    """その日の運動によるBカウント消費合計を記録（運動の保存・削除時に呼ばれる）"""
    data = request.get_json()
    uid        = (data or {}).get("user_id", "").strip()
    ex_b_count = (data or {}).get("ex_b_count", 0)
    date       = (data or {}).get("date", "")   # YYYY-MM-DD (JST)
    try:
        ex_b_count = float(ex_b_count)
    except (TypeError, ValueError):
        ex_b_count = 0
    if not uid or not date:
        return jsonify({"error": "パラメータ不足"}), 400
    # 何の運動をしたか（デイリーレポート用 2026-10-24）。送られてこなければ（古いアプリ・
    # 他の端末で記録した日）既存の内容を残す＝None のまま COALESCE で上書きしない。
    detail = _clean_exercise_items((data or {}).get("items"))

    ts = datetime.datetime.now(JST).isoformat()
    with _db_lock:
        conn = _get_conn()
        try:
            cur = conn.cursor()
            if USE_PG:
                cur.execute(
                    """INSERT INTO daily_exercise (user_id, date, ex_b_count, created_at, detail)
                       VALUES (%s, %s, %s, %s, %s)
                       ON CONFLICT (user_id, date) DO UPDATE SET ex_b_count=%s, created_at=%s,
                         detail=COALESCE(EXCLUDED.detail, daily_exercise.detail)""",
                    (uid, date, ex_b_count, ts, detail, ex_b_count, ts)
                )
            else:
                cur.execute(
                    """INSERT INTO daily_exercise (user_id, date, ex_b_count, created_at, detail)
                       VALUES (?, ?, ?, ?, ?)
                       ON CONFLICT(user_id, date) DO UPDATE SET ex_b_count=excluded.ex_b_count, created_at=excluded.created_at,
                         detail=COALESCE(excluded.detail, daily_exercise.detail)""",
                    (uid, date, ex_b_count, ts, detail)
                )
            conn.commit()
        finally:
            conn.close()
    return jsonify({"ok": True})


@app.route("/api/weekly-b")
@app.route("/api/monthly-b")
def get_monthly_b():
    """Bカウント履歴＋体重の全期間を返す（履歴はずっと保存）"""
    uid = request.args.get("user_id", "")
    if not uid:
        return jsonify({"total": 0, "days_count": 0, "daily": [], "date_start": "", "date_end": ""})

    # 起動時にPostgreSQLへ繋がっていなかった場合の復元（全ユーザー分の重い処理）は
    # リクエストをブロックせず、バックグラウンドで一度だけ実行する。
    # （同期実行すると、ワーカー再起動直後の初回履歴表示が数秒固まる原因になる）
    global _backfill_started
    if USE_PG and not _backfill_done and not _backfill_started:
        _backfill_started = True
        threading.Thread(target=backfill_bcount_from_meals, daemon=True).start()

    now = datetime.datetime.now(JST)
    date_end = now.strftime("%Y-%m-%d")

    conn = _get_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            f"""SELECT date, b_count, chara_score FROM daily_b_count
               WHERE user_id={PH} ORDER BY date""",
            (uid,)
        )
        b_rows = cur.fetchall()

        cur.execute(
            f"""SELECT date, weight FROM daily_weight
               WHERE user_id={PH} ORDER BY date""",
            (uid,)
        )
        w_rows = cur.fetchall()

        cur.execute(
            f"""SELECT date, ex_b_count FROM daily_exercise
               WHERE user_id={PH} ORDER BY date""",
            (uid,)
        )
        e_rows = cur.fetchall()

        cur.execute(
            f"""SELECT date, diary FROM daily_diary
               WHERE user_id={PH} ORDER BY date""",
            (uid,)
        )
        d_rows = cur.fetchall()
        removed = _removed_weights_of(cur, uid)
    finally:
        conn.close()
    date_start = min([r[0] for r in b_rows] + [r[0] for r in w_rows], default=date_end)

    b_by_date = {r[0]: r[1] for r in b_rows}
    c_by_date = {r[0]: r[2] for r in b_rows if r[2] is not None}
    w_by_date = {r[0]: r[1] for r in w_rows}
    e_by_date = {r[0]: r[1] for r in e_rows}
    d_by_date = {r[0]: r[1] for r in d_rows}

    total      = sum(b_by_date.values())
    days_count = len(b_by_date)
    all_dates  = sorted(set(b_by_date) | set(w_by_date) | set(e_by_date) | set(d_by_date))
    daily      = [
        {"date": d, "b_count": b_by_date.get(d), "weight": w_by_date.get(d),
         "ex_b_count": e_by_date.get(d), "diary": d_by_date.get(d),
         "chara_score": c_by_date.get(d)}
        for d in all_dates
    ]
    return jsonify({
        "total":      total,
        "days_count": days_count,
        "daily":      daily,
        "date_start": date_start,
        "date_end":   date_end,
        # 管理画面で入力ミスとして消した体重（端末に同じ値が残っていたら消してもらう）
        "weight_removed": removed,
    })


# 食事payloadのセクション名（旧「朝食/昼食/夕食/間食」も読む）
MEAL_SECTION_KEYS = ("food", "breakfast", "lunch", "dinner", "snack")


# ── お菓子・スイーツ・ジュースの1日累積ルール（オーナー指示 2026-10-01） ──
# 1回ぶんは少量でB0のお菓子・スイーツ・ジュースでも、その日の合計kcalで
#   100〜200kcal → +B0.5 ／ 200kcal超 → +B1（オーナー指示 2026-12-25 で120→100）
# を1日のBカウントに足す（画面では「特別ルール適用！」と表示）。
# 1回で既にB0.5以上が付いたものは、その時点で数えているので累積に入れない（二重計上の防止）。
# アプリ側（index.html の daySweetBonusB）と同じしきい値にすること。
SWEET_DAY_HALF_KCAL = 100
SWEET_DAY_FULL_KCAL = 200


def _day_sweet_b0_kcal(foods_iter, exclude_juice=False):
    """その日の「B0のお菓子・スイーツ・ジュース」の実kcal合計。
    exclude_juice=True のときは果物ジュース（juice_kcal あり）を除く（果物ジュースの1日ルールで数える分）。"""
    total = 0.0
    for f in foods_iter:
        if not isinstance(f, dict):
            continue
        if exclude_juice and _num(f.get("juice_kcal")) > 0:
            continue
        sk = f.get("sweet_kcal")
        bc = f.get("b_count")
        sk = float(sk) if isinstance(sk, (int, float)) else 0.0
        bc = float(bc) if isinstance(bc, (int, float)) else 0.0
        if sk > 0 and bc == 0:
            total += sk
    return total


def _day_sweet_bonus_b(sweet_kcal):
    """累積kcalから追加Bカウントを決める（100〜200で0.5、200超で1）。"""
    if sweet_kcal > SWEET_DAY_FULL_KCAL:
        return 1.0
    if sweet_kcal >= SWEET_DAY_HALF_KCAL:
        return 0.5
    return 0.0


def _b_from_kcal(kcal):
    """実kcal → Bカウント（ANALYSIS_PROMPT の STEP2 と同じしきい値。オーナー指示 2026-12-25）。
    100未満=0／100〜200=0.5／200〜400=1／400〜800=2、800を超えたら400kcalごとに+1（800〜1200=3、1200〜1600=4）。
    アプリ側（index.html の bFromKcal）と同じ計算にすること。"""
    if kcal < 100:
        return 0.0
    if kcal <= 200:
        return 0.5
    if kcal <= 400:
        return 1.0
    if kcal <= 800:
        return 2.0
    return 2.0 + math.ceil((kcal - 800) / 400)


def _day_sushi_bonus(foods_iter):
    """寿司のシャリの1日累積ルール（オーナー指示 2026-10-13）。
    その日の寿司のシャリの合計kcalでSTEP2を当て、寿司の項目に既に付いているBとの差を足す
    （1回で付いたBは差し引くので二重計上しない）。戻り値は (シャリ合計g, 追加B)。
    アプリ側（index.html の daySushiBonus）と同じ計算にすること。"""
    rice_g = 0.0
    already = 0.0
    for f in foods_iter:
        if not isinstance(f, dict):
            continue
        g = f.get("sushi_rice_g")
        if isinstance(g, (int, float)) and g > 0:
            rice_g += float(g)
            already += _num(f.get("b_count"))
    if rice_g <= 0:
        return 0.0, 0.0
    bonus = _b_from_kcal(rice_g * SUSHI_RICE_KCAL_PER_G) - already
    return rice_g, (round(bonus * 2) / 2 if bonus > 0 else 0.0)


def _day_juice_bonus(foods_iter):
    """果物ジュースの1日累積ルール（オーナー指示 2026-11-08）。寿司のシャリと同じ考え方で、
    その日の果物ジュースの合計kcalに STEP2 を当て、ジュースの項目に既に付いているBとの差を足す。
    戻り値は (ジュース合計kcal, 追加B)。アプリ側（index.html の dayJuiceBonus）と同じ計算にすること。"""
    kcal = 0.0
    already = 0.0
    for f in foods_iter:
        if not isinstance(f, dict):
            continue
        jk = _num(f.get("juice_kcal"))
        if jk > 0:
            kcal += jk
            already += _num(f.get("b_count"))
    if kcal <= 0:
        return 0.0, 0.0
    bonus = _b_from_kcal(kcal) - already
    return kcal, (round(bonus * 2) / 2 if bonus > 0 else 0.0)


def _day_sweet_and_juice(foods):
    """お菓子・スイーツ・ジュースの1日ルールと、果物ジュースの1日ルールを合わせた追加B。
    ①これまでのお菓子ルール（果物ジュースも含めて合計。最大+1）と
    ②果物ジュースは1日の合計kcalでSTEP2＋残りのお菓子だけでお菓子ルール
    の大きいほうを採る（ジュースを飲み過ぎた日は②で多く数え、少量のジュース＋お菓子の日は①のまま。
    果物ジュースのルールを入れたことで、以前より少なく数える日が出ないようにする）。
    戻り値は dict（sweet_kcal / sweet_bonus / juice_kcal / juice_bonus）。
    アプリ側（index.html の daySweetAndJuice）と同じ計算にすること。"""
    foods = list(foods)
    all_kcal = _day_sweet_b0_kcal(foods)
    s_all = _day_sweet_bonus_b(all_kcal)
    juice_kcal, j = _day_juice_bonus(foods)
    nj_kcal = _day_sweet_b0_kcal(foods, exclude_juice=True)
    s_nj = _day_sweet_bonus_b(nj_kcal)
    if j > 0 and j + s_nj >= s_all:
        return {"sweet_kcal": nj_kcal, "sweet_bonus": s_nj, "juice_kcal": juice_kcal, "juice_bonus": j}
    return {"sweet_kcal": all_kcal, "sweet_bonus": s_all, "juice_kcal": juice_kcal, "juice_bonus": 0.0}


# ── 1回の食事に写っている「皿（小鉢）の数」を数える（オーナーの仮説の検証用 2026-10-03） ──
# 仮説：「減量に苦戦している人は小鉢が6個ほど並んでいて、知らず知らずのうちにB食材が増えている」。
# AIの解析結果は1皿を複数の行に分けることがある（揚げ物の「本体」と「吸収油」、豚汁の
# 「豚バラ」と「具・汁」など）ので、行の数をそのまま数えると皿の数より多く出てしまう。
# そこで ①油・調味料・飲み物の行は皿に数えない ②「〇〇の…」「〇〇本体」のように
# 同じ料理を分けた行は1皿にまとめる、の2つを行ってから数える。
_DISH_HELPER_WORDS = ("吸収油", "揚げ油", "炒め油", "調理油", "ドレッシング", "マヨネーズ",
                      "ケチャップ", "調味料", "シロップ")
_DISH_HELPER_ENDS = ("ソース", "たれ", "タレ", "醤油", "しょうゆ", "ジャム", "油")
# 「じゃがバター」のような料理名を誤って外さないよう、これらは名前がそれだけのときに限る
_DISH_HELPER_EXACT = ("バター", "マーガリン", "砂糖", "塩", "こしょう", "わさび", "からし", "生姜", "ポン酢")
_DISH_DRINK_WORDS = ("お茶", "緑茶", "麦茶", "ほうじ茶", "烏龍茶", "ウーロン茶", "コーヒー", "珈琲",
                     "紅茶", "ジュース", "牛乳", "豆乳", "ビール", "ワイン", "日本酒", "焼酎",
                     "ハイボール", "サワー", "コーラ", "サイダー", "ドリンク", "スムージー",
                     "プロテイン", "炭酸水", "ラテ")
_DISH_DRINK_EXACT = ("水", "お水", "ミネラルウォーター")


def _dish_base_name(name):
    """表記ゆれを除いた料理名（かっこ書きと「本体」を外す）。"""
    n = re.sub(r"[（(].*?[）)]", "", str(name or "")).strip()
    for suf in ("本体",):
        if n.endswith(suf):
            n = n[: -len(suf)].strip()
    return n


def _is_dish_helper(name):
    """皿に数えない行（油・調味料・飲み物）か。"""
    n = _dish_base_name(name)
    if not n:
        return True
    if any(w in n for w in _DISH_HELPER_WORDS):
        return True
    if any(n.endswith(w) for w in _DISH_HELPER_ENDS) or n in _DISH_HELPER_EXACT:
        return True
    if n in _DISH_DRINK_EXACT or any(w in n for w in _DISH_DRINK_WORDS):
        return True
    return False


def _count_meal_dishes(foods):
    """1回の食事の (皿の数, B食材を含む皿の数, 1品ではB0の小さなB食材の数, そのkcal合計)。"""
    items = [f for f in (foods or []) if isinstance(f, dict) and not _is_dish_helper(f.get("name"))]
    # 「豚汁の豚バラ」「豚汁の具・汁」のように、同じ料理を分けた行を1皿にまとめる。
    # 「〇〇の」の〇〇が2文字以上で、同じ食事の中に2行以上あるときだけまとめる
    # （「鶏の唐揚げ」のような普通の料理名を誤ってまとめないように）。
    prefixes = {}
    for f in items:
        base = _dish_base_name(f.get("name"))
        if "の" in base:
            pre = base.split("の", 1)[0]
            if len(pre) >= 2:
                prefixes[pre] = prefixes.get(pre, 0) + 1
    dishes = {}
    small_b = 0
    small_b_kcal = 0.0
    for i, f in enumerate(items):
        base = _dish_base_name(f.get("name"))
        pre = base.split("の", 1)[0] if "の" in base else None
        key = pre if (pre and prefixes.get(pre, 0) >= 2) else (base or f"#{i}")
        is_b = str(f.get("category") or "").upper().startswith("B") or str(f.get("category") or "") in ("Good B", "グッドB")
        dishes[key] = dishes.get(key, False) or is_b
        bc = f.get("b_count")
        if is_b and isinstance(bc, (int, float)) and bc == 0:
            small_b += 1
            k = f.get("kcal_per_serving")
            if isinstance(k, (int, float)):
                small_b_kcal += float(k)
    return len(dishes), sum(1 for v in dishes.values() if v), small_b, small_b_kcal


def _summarize_day_meals(payload_str):
    """1人1日ぶんの食事payloadを要約して
    {"meal_count": 件数, "protein_g": g, "veg_g": g, "fruit_g": g or None} を返す。
    解析済みの結果が1件も無ければ None。

    【重要】この1か所だけで「1日の記録件数」と「1日の栄養量」を決める。
    書き込み(daily_nutrition)とレポートの集計が別々の数え方になると、
    同じ画面に違う数字が並ぶことになるため、必ずここを通す。
    果物は計測開始前の記録にはフィールド自体が無いので、未計測(None)と0gを区別する。"""
    try:
        payload = json.loads(payload_str) if isinstance(payload_str, str) else payload_str
    except Exception:
        return None
    if not isinstance(payload, dict):
        return None
    count = 0
    protein = veg = 0.0
    fruit = None
    kcal = b_total = 0.0
    kcal_known = False
    day_foods = []          # お菓子・スイーツ・ジュースの1日累積ルール用
    dish = b_dish = small_b = 0
    small_b_kcal = 0.0
    for key in MEAL_SECTION_KEYS:
        sec = payload.get(key)
        if not isinstance(sec, dict):
            continue
        for item in (sec.get("items") or []):
            if not isinstance(item, dict):
                continue
            res = item.get("result")
            if not isinstance(res, dict):
                continue
            count += 1
            foods = res.get("foods") or []
            p = res.get("total_protein_g")
            protein += float(p) if isinstance(p, (int, float)) else sum(float(f.get("protein_g") or 0) for f in foods)
            v = res.get("total_veg_g")
            veg += float(v) if isinstance(v, (int, float)) else sum(float(f.get("veg_g") or 0) for f in foods)
            fr = res.get("total_fruit_g")
            if not isinstance(fr, (int, float)) and any(isinstance(f, dict) and "fruit_g" in f for f in foods):
                fr = sum(float(f.get("fruit_g") or 0) for f in foods)
            if isinstance(fr, (int, float)):
                fruit = (fruit or 0.0) + float(fr)
            # 摂取カロリー：各料理の kcal_per_serving（＝実際に食べた量の推定kcal）の合計
            for f in foods:
                if isinstance(f, dict) and isinstance(f.get("kcal_per_serving"), (int, float)):
                    kcal += float(f["kcal_per_serving"])
                    kcal_known = True
            tb = res.get("total_b_count")
            b_total += float(tb) if isinstance(tb, (int, float)) else sum(
                float(f.get("b_count") or 0) for f in foods if isinstance(f, dict))
            day_foods.extend(foods)
            d, bd, sb, sbk = _count_meal_dishes(foods)
            dish += d
            b_dish += bd
            small_b += sb
            small_b_kcal += sbk
    if not count:
        return None
    # アプリの「今日のB合計」と同じく、お菓子・スイーツ・ジュース／果物ジュースの累積分を足す
    sj = _day_sweet_and_juice(day_foods)
    sweet_kcal, sweet_bonus = sj["sweet_kcal"], sj["sweet_bonus"]
    b_total += sweet_bonus + sj["juice_bonus"]
    # 寿司のシャリの1日累積ルール（オーナー指示 2026-10-13）
    sushi_rice_g, sushi_bonus = _day_sushi_bonus(day_foods)
    b_total += sushi_bonus
    return {"meal_count": count, "protein_g": round(protein, 1),
            "veg_g": round(veg, 1), "fruit_g": (None if fruit is None else round(fruit, 1)),
            "kcal": (round(kcal, 1) if kcal_known else None), "b_count": round(b_total, 2),
            # 小鉢の数の比較用（_count_meal_dishes）。その日の合計値
            "dish_count": dish, "b_dish_count": b_dish,
            "small_b_count": small_b, "small_b_kcal": round(small_b_kcal, 1),
            # お菓子・スイーツ・ジュースの1日累積ルール（デイリーレポートで適用人数を出す）
            "sweet_kcal": round(sweet_kcal, 1), "sweet_bonus": sweet_bonus,
            "sushi_rice_g": round(sushi_rice_g, 1), "sushi_bonus": sushi_bonus,
            "juice_kcal": round(sj["juice_kcal"], 1), "juice_bonus": sj["juice_bonus"]}


# 記録件数に数える操作（action_log）。写真・文章・コピーご飯・Bだけ追加（廃止前の分）。
_RECORD_ACTIONS = ("photo", "text", "copy", "manual_b")


def _daily_record_trend(start_date, end_date, users_out=None):
    """日別の「食事記録件数」と「記録した人数」を返す（デイリーレポートの日別グラフ用）。

    数え方はレポート上部のKPI（その日の解析済みの食事の数・記録した人の数）にそろえる。
    ただし食事の明細 daily_meals は5日で消えるため、日付ごとに残っているデータを次の順で使う：
      1. daily_meals     … 明細そのもの（直近5日）。KPIと同じ元データ。
                           明細が残っている日は、これだけで数える（最新日がKPIと必ず一致する）
      2. daily_nutrition … 1日の要約。_summarize_day_meals と同じ数え方で保存（2026-09-29〜）
      3. action_log      … 記録操作の履歴（2026-08-25〜）。あとで消した記録も数えるため、
                           1・2 よりわずかに多めになることがある
    明細が消えた日は、2 と 3 を「人ごと」に合わせる（要約がある人は要約、無い人は履歴）。
    日ごとに丸ごと切り替えると、要約が一部の人の分しか無い日（要約を始めた日など）に
    残りの人がまるごと抜け落ちてしまうため。
    どれかの取得に失敗しても、レポート全体は止めない（その段をとばす）。
    PostgreSQL は失敗した文のあと同じ取引が使えなくなるため、専用の接続で読み、失敗したら巻き戻す。
    users_out に dict を渡すと {日付: 記録した人の集合} も入れる（週次レポートの実人数。件数と同じ数え方にそろえる）。
    戻り値：({日付: 件数}, {日付: 人数})"""
    counts, people = {}, {}
    meal_days = set()          # 明細が残っている日（1件でも行があれば、その日は明細だけで数える）

    def _meals(cur):
        cur.execute(f"SELECT user_id, date, payload FROM daily_meals "
                    f"WHERE date>={PH} AND date<={PH}", (start_date, end_date))
        by_day = {}
        for uid, dt, payload_str in cur.fetchall():
            day = str(dt)[:10]
            meal_days.add(day)
            s = _summarize_day_meals(payload_str)
            if s:
                by_day.setdefault(day, {})[uid] = s["meal_count"]
        return by_day

    def _nutrition(cur):
        cur.execute(f"SELECT user_id, date, meal_count FROM daily_nutrition "
                    f"WHERE date>={PH} AND date<={PH} AND meal_count>0", (start_date, end_date))
        by_day = {}
        for uid, dt, n in cur.fetchall():
            by_day.setdefault(str(dt)[:10], {})[uid] = int(n)
        return by_day

    def _actions(cur):
        ph = ",".join([PH] * len(_RECORD_ACTIONS))
        cur.execute(f"SELECT user_id, SUBSTR(created_at, 1, 10) FROM action_log "
                    f"WHERE created_at>={PH} AND created_at<={PH} AND action IN ({ph})",
                    (f"{start_date}T00:00:00", f"{end_date}T23:59:59", *_RECORD_ACTIONS))
        by_day = {}
        for uid, dt in cur.fetchall():
            per_user = by_day.setdefault(str(dt)[:10], {})
            per_user[uid] = per_user.get(uid, 0) + 1
        return by_day

    try:
        conn = _get_conn()
    except Exception as e:
        app.logger.warning("record trend: DB connect failed (skipped): %s", e)
        return counts, people
    got = {}
    try:
        for step in (_meals, _nutrition, _actions):
            try:
                got[step.__name__] = step(conn.cursor())
            except Exception as e:
                app.logger.warning("record trend: %s failed (skipped): %s", step.__name__, e)
                try:
                    conn.rollback()
                except Exception:
                    pass
    finally:
        conn.close()

    meals = got.get("_meals", {})
    if "_meals" not in got:
        meal_days.clear()      # 明細が読めなかったときは、残りの元データだけで数える
    nutrition = got.get("_nutrition", {})
    actions = got.get("_actions", {})
    for day in set(meal_days) | set(nutrition) | set(actions):
        if day in meal_days:
            per_user = meals.get(day, {})
        else:
            per_user = dict(actions.get(day, {}))
            per_user.update(nutrition.get(day, {}))   # 要約がある人は要約の数を優先
        if per_user:
            counts[day] = sum(per_user.values())
            people[day] = len(per_user)
            if users_out is not None:
                users_out[day] = set(per_user)
    return counts, people


def _save_daily_nutrition(cur, uid, date, payload_str, ts):
    """その日の栄養サマリーを daily_nutrition に保存する（写真は保存しない）。
    daily_meals は5日で消えるため、振り返り用の数字はこちらに残す。
    ※呼び出し側のトランザクション内で使う（cur を受け取る）。"""
    summary = _summarize_day_meals(payload_str)
    if summary is None:
        # その日の記録が全部消された場合は、サマリーも消す（古い数字を残さない）
        cur.execute(f"DELETE FROM daily_nutrition WHERE user_id={PH} AND date={PH}", (uid, date))
        return
    vals = (uid, date, summary["meal_count"], summary["protein_g"],
            summary["veg_g"], summary["fruit_g"], summary.get("kcal"), summary.get("b_count"),
            summary.get("dish_count"), summary.get("b_dish_count"),
            summary.get("small_b_count"), summary.get("small_b_kcal"),
            summary.get("sweet_kcal"), summary.get("sweet_bonus"), ts)
    if USE_PG:
        cur.execute(
            """INSERT INTO daily_nutrition
                 (user_id, date, meal_count, protein_g, veg_g, fruit_g, kcal, b_count,
                  dish_count, b_dish_count, small_b_count, small_b_kcal,
                  sweet_kcal, sweet_bonus, created_at)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
               ON CONFLICT (user_id, date) DO UPDATE SET
                 meal_count=EXCLUDED.meal_count, protein_g=EXCLUDED.protein_g,
                 veg_g=EXCLUDED.veg_g, fruit_g=EXCLUDED.fruit_g,
                 kcal=EXCLUDED.kcal, b_count=EXCLUDED.b_count,
                 dish_count=EXCLUDED.dish_count, b_dish_count=EXCLUDED.b_dish_count,
                 small_b_count=EXCLUDED.small_b_count, small_b_kcal=EXCLUDED.small_b_kcal,
                 sweet_kcal=EXCLUDED.sweet_kcal, sweet_bonus=EXCLUDED.sweet_bonus,
                 created_at=EXCLUDED.created_at""",
            vals)
    else:
        cur.execute(
            """INSERT INTO daily_nutrition
                 (user_id, date, meal_count, protein_g, veg_g, fruit_g, kcal, b_count,
                  dish_count, b_dish_count, small_b_count, small_b_kcal,
                  sweet_kcal, sweet_bonus, created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(user_id, date) DO UPDATE SET
                 meal_count=excluded.meal_count, protein_g=excluded.protein_g,
                 veg_g=excluded.veg_g, fruit_g=excluded.fruit_g,
                 kcal=excluded.kcal, b_count=excluded.b_count,
                 dish_count=excluded.dish_count, b_dish_count=excluded.b_dish_count,
                 small_b_count=excluded.small_b_count, small_b_kcal=excluded.small_b_kcal,
                 sweet_kcal=excluded.sweet_kcal, sweet_bonus=excluded.sweet_bonus,
                 created_at=excluded.created_at""",
            vals)


def backfill_daily_nutrition():
    """まだ残っている daily_meals（直近5日＋VIP）から daily_nutrition を埋める。
    導入時に「今日から先しか数字が無い」状態を避けるため、起動時に1回だけ走らせる。
    すでにサマリーがある日は触らない（上書きしない）。"""
    filled = 0
    try:
        with _db_lock:
            conn = _get_conn()
            try:
                cur = conn.cursor()
                cur.execute("SELECT user_id, date FROM daily_nutrition")
                have = {(r[0], r[1]) for r in cur.fetchall()}
                cur.execute("SELECT user_id, date, payload, created_at FROM daily_meals")
                rows = cur.fetchall()
                for uid, date, payload_str, created_at in rows:
                    if (uid, date) in have:
                        continue
                    _save_daily_nutrition(cur, uid, date, payload_str, created_at or
                                          datetime.datetime.now(JST).isoformat())
                    filled += 1
                conn.commit()
            finally:
                conn.close()
    except Exception as e:
        # 失敗してもアプリは動かす（集計が少し欠けるだけ）
        print(f"[BACKFILL][daily_nutrition] {type(e).__name__}: {e}")
    if filled:
        print(f"[BACKFILL][daily_nutrition] {filled}件を補完しました")
    return filled


# 食事の明細＋写真サムネを日別に保存（過去5日分のみ保持し、それ以前は自動削除。
# ただしVIP会員（user_profile.is_vip）はスタッフ確認用に無期限保持する）
MEALS_RETAIN_DAYS = 5

# 過去日に後から食事写真を追加できる日数（何日前まで遡れるか）。
# 保持日数(5日)より短い3日にしているのは、保持期限ギリギリの日に写真を追加できてしまうと
# 翌日には自動削除されて「せっかく入れた写真が消える」ことになるため。
# 2日ぶんの余裕を持たせ、追加した写真が必ずしばらく残るようにする。
PAST_MEAL_EDIT_DAYS = 3


@app.route("/api/daily-meals", methods=["POST"])
def post_daily_meals():
    data = request.get_json(silent=True) or {}
    uid     = (data.get("user_id") or "").strip()
    date    = (data.get("date") or "").strip()
    payload = data.get("payload")
    if not uid or not date or payload is None:
        return jsonify({"error": "パラメータ不足"}), 400
    payload_str = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
    ts = datetime.datetime.now(JST).isoformat()
    cutoff = (datetime.datetime.now(JST) - datetime.timedelta(days=MEALS_RETAIN_DAYS)).strftime("%Y-%m-%d")
    with _db_lock:
        conn = _get_conn()
        try:
            cur = conn.cursor()
            if USE_PG:
                cur.execute(
                    """INSERT INTO daily_meals (user_id, date, payload, created_at)
                       VALUES (%s, %s, %s, %s)
                       ON CONFLICT (user_id, date) DO UPDATE SET payload=%s, created_at=%s""",
                    (uid, date, payload_str, ts, payload_str, ts)
                )
            else:
                cur.execute(
                    """INSERT INTO daily_meals (user_id, date, payload, created_at)
                       VALUES (?, ?, ?, ?)
                       ON CONFLICT(user_id, date) DO UPDATE SET payload=excluded.payload, created_at=excluded.created_at""",
                    (uid, date, payload_str, ts)
                )
            # 明細(daily_meals)は5日で消えるので、栄養サマリーだけは別テーブルへ残す
            _save_daily_nutrition(cur, uid, date, payload_str, ts)
            cur.execute(f"SELECT is_vip FROM user_profile WHERE user_id={PH}", (uid,))
            row = cur.fetchone()
            is_vip = bool(row and row[0])
            if not is_vip:
                cur.execute(f"DELETE FROM daily_meals WHERE user_id={PH} AND date < {PH}", (uid, cutoff))
            conn.commit()
        finally:
            conn.close()
    # 履歴から見返すための食事アルバムにも反映（失敗しても保存は成功扱い）
    _save_meal_album(uid, date, payload_str)
    return jsonify({"ok": True})


# ══════════════════════════════════════════════════════════════
#  食事アルバム：会員本人が履歴から「その日に何を食べたか」を見返す（会員の声 2026-10-14）
#  「履歴のグラフを見て、体重管理が上手くいっている時に何を食べていたのか確認したい」。
#  明細(daily_meals)は5日で消えるので、記録1件ごとに小さなサムネ・料理名・Bだけを別に残す。
#  サムネは小さく（長辺 MEAL_ALBUM_THUMB_PX）して、DBが膨らまないようにする。
# ══════════════════════════════════════════════════════════════
MEAL_ALBUM_RETAIN_DAYS = 60     # 履歴の体重グラフ（直近50日）を少し上回る期間
MEAL_ALBUM_THUMB_PX = 200
MEAL_ALBUM_THUMB_Q = 55


MEAL_ALBUM_DETAIL_MAX = 20     # 1件の記録に残す食材の数の上限


def _album_food_detail(res):
    """記録1件の食材の内訳（食材名・B・A/B）をJSON文字列にする。食材が無ければ None。
    会員が過去の食事で「どの食材がBだったか」を見返すため（会員の声 2026-11-11）。"""
    out = []
    for f in (res.get("foods") or [])[:MEAL_ALBUM_DETAIL_MAX]:
        if not isinstance(f, dict) or not f.get("name"):
            continue
        b = f.get("b_count")
        cat = str(f.get("category") or "").strip().upper()
        out.append({"n": str(f["name"])[:40],
                    "b": float(b) if isinstance(b, (int, float)) and not isinstance(b, bool) else None,
                    "c": cat if cat in ("A", "B") else None})
    return json.dumps(out, ensure_ascii=False) if out else None


def _sync_meal_album(cur, uid, date, payload):
    """1日ぶんの食事payloadをアルバムへ反映する。
    ・新しい写真だけ縮小する（既にサムネがある記録は料理名・Bだけ更新）
    ・その日の記録から消えたもの（会員が削除した記録）はアルバムからも消す
    ・MEAL_ALBUM_RETAIN_DAYS より古い分は消す"""
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except Exception:
            return
    if not isinstance(payload, dict):
        return
    cur.execute(f"SELECT item_id, thumb IS NOT NULL FROM meal_album WHERE user_id={PH} AND date={PH}",
                (uid, date))
    has_thumb = {str(r[0]): bool(r[1]) for r in cur.fetchall()}
    keep = set()
    ts = datetime.datetime.now(JST).isoformat()
    for key in MEAL_SECTION_KEYS:
        sec = payload.get(key)
        if not isinstance(sec, dict):
            continue
        for item in (sec.get("items") or []):
            if not isinstance(item, dict) or item.get("id") is None:
                continue
            res = item.get("result")
            if not isinstance(res, dict):
                continue
            iid = str(item["id"])
            keep.add(iid)
            names = "・".join(str(f.get("name")) for f in (res.get("foods") or [])
                             if isinstance(f, dict) and f.get("name"))
            if not names:
                names = (item.get("text") or "").strip()
            b = res.get("total_b_count")
            b = float(b) if isinstance(b, (int, float)) else None
            detail = _album_food_detail(res)
            try:
                slot = _guess_meal_slot(item, res, date, key)
            except Exception:
                slot = None
            thumb = None
            src = item.get("previewSrc")
            if not has_thumb.get(iid) and isinstance(src, str) and src.startswith("data:image"):
                thumb = _shrink_data_url(src, MEAL_ALBUM_THUMB_PX, MEAL_ALBUM_THUMB_Q)
            if iid in has_thumb:
                if thumb:
                    cur.execute(f"UPDATE meal_album SET slot={PH}, foods={PH}, b_count={PH}, detail={PH}, thumb={PH} "
                                f"WHERE user_id={PH} AND date={PH} AND item_id={PH}",
                                (slot, names[:300], b, detail, thumb, uid, date, iid))
                else:
                    cur.execute(f"UPDATE meal_album SET slot={PH}, foods={PH}, b_count={PH}, detail={PH} "
                                f"WHERE user_id={PH} AND date={PH} AND item_id={PH}",
                                (slot, names[:300], b, detail, uid, date, iid))
            else:
                cur.execute(f"INSERT INTO meal_album (user_id, date, item_id, slot, thumb, foods, b_count, detail, created_at) "
                            f"VALUES ({PH},{PH},{PH},{PH},{PH},{PH},{PH},{PH},{PH})",
                            (uid, date, iid, slot, thumb, names[:300], b, detail, ts))
    for iid in set(has_thumb) - keep:
        cur.execute(f"DELETE FROM meal_album WHERE user_id={PH} AND date={PH} AND item_id={PH}",
                    (uid, date, iid))
    cutoff = (datetime.datetime.now(JST).date()
              - datetime.timedelta(days=MEAL_ALBUM_RETAIN_DAYS)).isoformat()
    cur.execute(f"DELETE FROM meal_album WHERE user_id={PH} AND date < {PH}", (uid, cutoff))


def _save_meal_album(uid, date, payload):
    """食事の保存とは別の接続で反映する（失敗しても食事の保存は止めない）。"""
    try:
        with _db_lock:
            conn = _get_conn()
            try:
                cur = conn.cursor()
                _sync_meal_album(cur, uid, date, payload)
                conn.commit()
            finally:
                conn.close()
    except Exception as e:
        print(f"[meal-album] skipped: {type(e).__name__}: {e}")


@app.route("/api/meal-album")
def get_meal_album():
    """【会員本人用】自分の食事アルバム（直近 MEAL_ALBUM_RETAIN_DAYS 日・日付ごと）。
    まだアルバムに入っていない日の明細（daily_meals に残っている直近の日）があれば先に取り込む。"""
    uid = (request.args.get("user_id") or "").strip()
    if not uid:
        return jsonify({"days": {}})
    since = (datetime.datetime.now(JST).date()
             - datetime.timedelta(days=MEAL_ALBUM_RETAIN_DAYS)).isoformat()
    try:
        conn = _get_conn()
        try:
            cur = conn.cursor()
            # 内訳（detail）まで入っている日だけを「取り込み済み」とみなす。内訳の導入前に入った直近の日も、
            # 明細(daily_meals)が残っていれば取り込み直して、どの食材がBだったかを見られるようにする。
            cur.execute(f"SELECT DISTINCT date FROM meal_album WHERE user_id={PH} AND detail IS NOT NULL", (uid,))
            have = {r[0] for r in cur.fetchall()}
            cur.execute(f"SELECT date, payload FROM daily_meals WHERE user_id={PH} AND date>={PH}",
                        (uid, since))
            missing = [(d, p) for d, p in cur.fetchall() if d not in have]
        finally:
            conn.close()
        for d, p in missing:
            _save_meal_album(uid, d, p)
        conn = _get_conn()
        try:
            cur = conn.cursor()
            cur.execute(f"SELECT date, item_id, slot, thumb, foods, b_count, detail FROM meal_album "
                        f"WHERE user_id={PH} AND date>={PH}", (uid, since))
            rows = cur.fetchall()
        finally:
            conn.close()
    except Exception as e:
        print(f"[meal-album] read failed: {type(e).__name__}: {e}")
        return jsonify({"days": {}, "retain_days": MEAL_ALBUM_RETAIN_DAYS})

    def order(r):
        try:
            return int(r[1])
        except (TypeError, ValueError):
            return 0
    days = {}
    def detail_of(raw):
        try:
            v = json.loads(raw) if raw else None
            return v if isinstance(v, list) else None
        except Exception:
            return None
    for d, iid, slot, thumb, foods, b, detail in sorted(rows, key=lambda r: (r[0], order(r))):
        days.setdefault(d, []).append({"id": iid, "slot": slot, "thumb": thumb,
                                       "foods": foods or "", "b_count": b, "items": detail_of(detail)})
    return jsonify({"days": days, "retain_days": MEAL_ALBUM_RETAIN_DAYS})


@app.route("/api/my-meal-counts")
def my_meal_counts():
    """【会員本人用】自分の直近数日の「1日あたりの記録件数」だけを軽量に返す。
    記録漏れ（1日1件しか記録していない日が続く）をアプリ側でやさしく知らせるために使う。
    写真(base64)は返さないので通信が軽い。自分のuser_idぶんしか返さない
    （管理画面のデータや他の会員のデータは一切含まない）。"""
    uid = (request.args.get("user_id") or "").strip()
    if not uid:
        return jsonify({"days": []})
    try:
        days = max(1, min(14, int(request.args.get("days", 3))))
    except (TypeError, ValueError):
        days = 3
    now = datetime.datetime.now(JST)
    start = (now - datetime.timedelta(days=days)).strftime("%Y-%m-%d")
    end = (now - datetime.timedelta(days=1)).strftime("%Y-%m-%d")   # 今日は途中なので対象外

    conn = _get_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            f"""SELECT date, payload FROM daily_meals
               WHERE user_id={PH} AND date>={PH} AND date<={PH} ORDER BY date""",
            (uid, start, end),
        )
        rows = cur.fetchall()
    finally:
        conn.close()

    MEAL_KEYS = ("food", "breakfast", "lunch", "dinner", "snack")
    out = []
    for dt, payload_str in rows:
        try:
            payload = json.loads(payload_str)
        except Exception:
            continue
        if not isinstance(payload, dict):
            continue
        n = 0
        for k in MEAL_KEYS:
            sec = payload.get(k)
            if isinstance(sec, dict):
                for it in (sec.get("items") or []):
                    if isinstance(it, dict) and it.get("result"):
                        n += 1
        out.append({"date": dt, "items": n})
    return jsonify({"days": out})


@app.route("/api/daily-meals")
def get_daily_meals():
    uid  = request.args.get("user_id", "")
    date = request.args.get("date", "")
    if not uid or not date:
        return jsonify({"payload": None})
    conn = _get_conn()
    try:
        cur = conn.cursor()
        cur.execute(f"SELECT payload, created_at FROM daily_meals WHERE user_id={PH} AND date={PH}", (uid, date))
        row = cur.fetchone()
    finally:
        conn.close()
    if not row:
        return jsonify({"payload": None})
    try:
        return jsonify({"payload": json.loads(row[0]), "updated_at": row[1]})
    except Exception:
        return jsonify({"payload": None})


# ══════════════════════════════════════════════════════════════
#  有料化（月額1,100円・Stripe）  オーナー指示 2026-10-13
#  ・開始日（BILLING_START）から、支払っていない会員は食事の解析ができなくなる。
#  ・すでに使っている会員（開始日より前に記録がある人）に無料期間は無い。
#  ・【延期中】11/1開始の予定だったが、オーナー指示（2026-10-31「まだやめとく。普段通り使えるように」）で
#    開始日を「未定」（空）に戻した。空のあいだは誰も止めない・何も表示しない・申し込みも受け付けない。
#    再開するときは、オーナーが決めた日付を BILLING_START（Render の環境変数か、この既定値）に入れる。
#  ・初めて使う人は、最初に使った日から7日間（BILLING_TRIAL_DAYS）は無料（オーナー指示 2026-10-31 で3日→7日）。
#    カード登録は求めない（無料期間が終わっても勝手に課金しない。申し込んだ人だけ課金）。
#  【最重要】Stripe の鍵（STRIPE_SECRET_KEY）が入っていない／開始日前／緊急停止中は
#  「何もしない」に倒す。設定ミスで会員全員を締め出さないため（会員限定ゲートと同じ考え方）。
#  判定中に DB や Stripe が落ちていても止めない（解析が止まるほうが事故として重い）。
#  会員への告知や画面表示は、開始日（または先行受付をオンにした時）まで一切出ない。
# ══════════════════════════════════════════════════════════════
BILLING_START        = os.environ.get("BILLING_START", "")   # 空＝開始日は未定（有料化は延期中）
BILLING_PRICE_JPY    = 1100          # 税込
BILLING_TRIAL_DAYS   = 7
BILLING_PRODUCT_NAME = "ABダイエット 月額プラン"
# 使ってよい状態：有効／（Stripeの）お試し中／支払い再試行中（カードが一時的に通らないだけ）
BILLING_OK_STATUSES  = ("active", "trialing", "past_due")
BILLING_PREORDER_KEY = "billing_preorder_open"   # 開始日前の「先行申し込み」を受け付けるか
BILLING_DISABLED_KEY = "billing_disabled"        # 緊急停止（オンなら誰も止めない）
LEGAL_INFO_KEY       = "legal_business_info"     # 特定商取引法の表記に載せる事業者情報

BILLING_REQUIRED_MESSAGE = (
    "ABダイエットは有料プラン（月額1,100円・税込）でのご利用になりました。"
    "お申し込みいただくと、すぐに食事の解析をご利用いただけます。"
)


def _stripe_secret():
    return (os.environ.get("STRIPE_SECRET_KEY") or "").strip()


def _stripe_lib():
    """Stripe のライブラリを鍵つきで返す（読み込みはここだけ・必要になったときだけ）。"""
    import stripe
    stripe.api_key = _stripe_secret()
    return stripe


def _billing_start_date():
    """有料化の開始日。未定（空）や壊れた値なら None＝課金しない。"""
    if not (BILLING_START or "").strip():
        return None
    try:
        return datetime.date.fromisoformat(BILLING_START)
    except (TypeError, ValueError):
        app.logger.warning("BILLING_START が不正です: %r", BILLING_START)
        return None


def _setting_on(key):
    try:
        return (_get_setting(key, "") or "").strip() == "1"
    except Exception:
        return False


def _billing_configured():
    """Stripe の秘密鍵と Webhook の署名シークレットが両方そろっているか。
    Webhook が無いと支払いが記録されず、払った会員まで止めてしまうので、片方だけなら「何もしない」。"""
    return bool(_stripe_secret()) and bool((os.environ.get("STRIPE_WEBHOOK_SECRET") or "").strip())


def _billing_active(today=None):
    """課金が始まっていて、止める判定をしてよい状態か。"""
    if not _billing_configured() or _setting_on(BILLING_DISABLED_KEY):
        return False
    start = _billing_start_date()
    if start is None:
        return False
    today = today or datetime.datetime.now(JST).date()
    return today >= start


def _billing_preorder_open(today=None):
    """開始日前の先行申し込みを受け付けているか（オーナーが管理画面でオンにしたときだけ）。"""
    if not _billing_configured() or _setting_on(BILLING_DISABLED_KEY):
        return False
    start = _billing_start_date()
    today = today or datetime.datetime.now(JST).date()
    return bool(start and today < start and _setting_on(BILLING_PREORDER_KEY))


def _billing_row(uid):
    uid = (uid or "").strip()
    if not uid:
        return None
    conn = _get_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            f"SELECT user_id, first_seen, customer_id, subscription_id, status, current_period_end, "
            f"cancel_at_period_end, email, updated_at FROM billing_accounts WHERE user_id={PH}", (uid,))
        r = cur.fetchone()
    finally:
        conn.close()
    if not r:
        return None
    keys = ("user_id", "first_seen", "customer_id", "subscription_id", "status",
            "current_period_end", "cancel_at_period_end", "email", "updated_at")
    return dict(zip(keys, r))


def _upsert_billing(uid, **fields):
    """支払い状況を1人ぶん書き込む（無ければ作る）。None の項目は上書きしない。"""
    uid = (uid or "").strip()
    if not uid:
        return
    fields = {k: v for k, v in fields.items() if v is not None}
    fields["updated_at"] = datetime.datetime.now(JST).isoformat()
    with _db_lock:
        conn = _get_conn()
        try:
            cur = conn.cursor()
            cur.execute(f"SELECT 1 FROM billing_accounts WHERE user_id={PH}", (uid,))
            if cur.fetchone():
                cols = ", ".join(f"{k}={PH}" for k in fields)
                cur.execute(f"UPDATE billing_accounts SET {cols} WHERE user_id={PH}",
                            tuple(fields.values()) + (uid,))
            else:
                cols = ["user_id"] + list(fields)
                cur.execute(
                    f"INSERT INTO billing_accounts ({', '.join(cols)}) VALUES ({', '.join([PH] * len(cols))})",
                    (uid,) + tuple(fields.values()))
            conn.commit()
        finally:
            conn.close()


def _first_activity_date(uid):
    """その会員が最初にアプリを使った日（記録・解析のいちばん古い日）。無ければ None。"""
    dates = []
    conn = _get_conn()
    try:
        cur = conn.cursor()
        for table in ("daily_b_count", "daily_weight", "daily_meals", "daily_nutrition"):
            try:
                cur.execute(f"SELECT MIN(date) FROM {table} WHERE user_id={PH}", (uid,))
                v = cur.fetchone()
                if v and v[0]:
                    dates.append(str(v[0])[:10])
            except Exception:
                conn.rollback() if USE_PG else None
        try:
            cur.execute(f"SELECT MIN(created_at) FROM usage_log WHERE user_id={PH}", (uid,))
            v = cur.fetchone()
            if v and v[0]:
                dates.append(str(v[0])[:10])
        except Exception:
            conn.rollback() if USE_PG else None
    finally:
        conn.close()
    try:
        return min(datetime.date.fromisoformat(d) for d in dates) if dates else None
    except ValueError:
        return None


def _iso_from_epoch(ts):
    try:
        return datetime.datetime.fromtimestamp(int(ts), JST).isoformat() if ts else None
    except (TypeError, ValueError, OSError):
        return None


def billing_state(uid, today=None, preview=False):
    """画面と判定の両方が使う「この会員の支払い状況」。

    state：
      off        …… 課金はまだ始まっていない（何も表示しない・何も止めない）
      preorder   …… 開始日前で、先行申し込みを受け付けている
      subscribed …… 申し込み済み（使える）
      trial      …… 初めての方の無料期間中（使える）
      required   …… 申し込みが必要（解析を止める）
    preview=True は、オーナーが開始前に自分の端末だけで画面を確かめるためのもの（判定には使わない）。"""
    today = today or datetime.datetime.now(JST).date()
    start = _billing_start_date()
    # 画面確認（preview）も開始日が決まっているときだけ。未定のまま申し込むと、その場で請求されてしまうため
    active = _billing_active(today) or (preview and start is not None and _billing_configured())
    preorder = _billing_preorder_open(today)
    base = {
        "enabled": active, "preorder": preorder, "price_jpy": BILLING_PRICE_JPY,
        "trial_days": BILLING_TRIAL_DAYS, "start_date": start.isoformat() if start else None,
        "required": False, "state": "off", "trial_ends": None,
        "current_period_end": None, "cancel_at_period_end": False, "can_manage": False,
        "gym": _gym_info_safe(uid),
    }
    if not (active or preorder):
        return base

    row = _billing_row(uid) or {}
    if row.get("customer_id"):
        base["can_manage"] = True
    # リオールジム会員（コード＋本名で登録し、オーナーが外していない人）は無料。
    # 照会に失敗したら例外のまま上へ返す（_billing_blocked は止めない側、画面は state=off に倒す）。
    # 非会員と取り違えて解析を止めないため（Codex 指摘 2026-11-28）。
    if _is_gym_member(uid):
        base["state"] = "gym"
        if row.get("status") in BILLING_OK_STATUSES:
            # 有料プランの契約が残っている（先に申し込んだ人）。無料と書くだけだと請求が続くので、解約を案内する
            base.update(gym_subscription=True, current_period_end=row.get("current_period_end"),
                        cancel_at_period_end=bool(row.get("cancel_at_period_end")))
        return base
    if row.get("status") in BILLING_OK_STATUSES:
        base.update(state="subscribed", current_period_end=row.get("current_period_end"),
                    cancel_at_period_end=bool(row.get("cancel_at_period_end")))
        return base
    if not active:
        base["state"] = "preorder"
        return base

    # 無料期間：開始日より前に使っていた人（既存の会員）には無い
    first = _first_activity_date(uid)
    if first is None and row.get("first_seen"):
        try:
            first = datetime.date.fromisoformat(row["first_seen"][:10])
        except ValueError:
            first = None
    if first is None:
        first = today
        if uid:
            try:
                _upsert_billing(uid, first_seen=today.isoformat())
            except Exception as e:
                app.logger.warning("billing first_seen save failed: %s", e)
    if start and first >= start:
        trial_end = first + datetime.timedelta(days=BILLING_TRIAL_DAYS)
        if today < trial_end:
            base.update(state="trial", trial_ends=trial_end.isoformat())
            return base
    base.update(state="required", required=True)
    return base


def _billing_blocked(uid):
    """申し込みが必要な会員なら (JSONレスポンス, 402) を返す。問題なければ None。
    判定できないとき（DB・設定の不具合）は止めない。"""
    if not _billing_active():
        return None
    try:
        st = billing_state(uid)
    except Exception as e:
        app.logger.warning("billing check failed (allowing): %s", e)
        return None
    if st.get("required"):
        return jsonify({"error": BILLING_REQUIRED_MESSAGE, "billing_required": True}), 402
    return None


# ══════════════════════════════════════════════════════════════
#  リオールジム会員は無料（ジムのプランの契約者リストと照合・オーナー指示 2026-12-27）
#  「ハコモノのメールプランを契約されている方でないと、ジムの会員ではない」「月に1回程度、ジムのプランを契約している人の
#  名前とメールアドレスを Excel で送るので、それに含まれている人は無料に。それ以外の人を有料会員の対象に」。
#  ・オーナーが管理画面で Excel（.xlsx）か CSV を取り込む。読むのはメールアドレスの形をしたセルだけで、
#    アカウントと同じ鍵のハッシュにして gym_roster に入れる。名前の列・ファイルそのものは保存しない・ログに出さない。
#  ・取り込むたびにリストを丸ごと置き換える（外れた人は有料の対象になる）。アドレスが1件も読めないファイルでは置き換えない。
#  ・ジム会員＝その記録のアカウント（メールのハッシュ）がリストにある人（billing_state の "gym"）。
#  ・管理画面にはアドレスを出さない（持っていない）。出すのはニックネーム・登録日・照合できたか。
# ══════════════════════════════════════════════════════════════
GYM_ROSTER_META_KEY = "gym-roster-meta"
GYM_ROSTER_MAX_BYTES = 5 * 1024 * 1024
# セルの文字を区切る記号（空白・カンマ・セミコロン・コロン・かっこ・読点など）。アドレスの一部を切り出して
# 別人のアドレスにしないよう、区切った「ひとかたまり」全体がアドレスのときだけ取る（Codex 指摘 2026-12-27）。
_ROSTER_SPLIT_RE = re.compile(r"[\s,;:<>()\[\]{}\"「」『』【】、，；。]+")
_ROSTER_ASCII_RE = re.compile(r"^[\x21-\x7e]+$")


def _is_gym_member(uid):
    """その記録のアカウントが、ジムのプランの契約者リストにあるか。DBが読めなければ例外（呼ぶ側が方針を決める）。"""
    uid = (uid or "").strip()
    if not uid:
        return False
    conn = _get_conn()
    try:
        cur = conn.cursor()
        cur.execute(f"SELECT 1 FROM email_accounts a JOIN gym_roster g ON g.email_hash = a.email_hash "
                    f"WHERE a.user_id={PH}", (uid,))
        return bool(cur.fetchone())
    finally:
        conn.close()


def _gym_info_safe(uid):
    """画面に渡すジム会員の状況（表示用）。判定できないときは「会員でない」。"""
    try:
        return {"member": _is_gym_member(uid)}
    except Exception as e:
        app.logger.warning("gym member check failed: %s", type(e).__name__)
        return {"member": False}


def _roster_emails(filename, raw):
    """Excel（.xlsx）か CSV から、メールアドレスの形をした文字列だけを集める（重複は1つに）。"""
    texts = []
    name = (filename or "").lower()
    if name.endswith(".xlsx") or raw[:2] == b"PK":
        import openpyxl
        wb = openpyxl.load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
        try:
            for ws in wb.worksheets:
                for row in ws.iter_rows(values_only=True):
                    texts.extend(str(v) for v in row if v is not None)
        finally:
            wb.close()
    else:
        for enc in ("utf-8-sig", "cp932"):
            try:
                texts.append(raw.decode(enc))
                break
            except UnicodeDecodeError:
                continue
    found = set()
    for t in texts:
        for tok in _ROSTER_SPLIT_RE.split(unicodedata.normalize("NFKC", t)):
            tok = tok.strip().strip(".")
            if tok.lower().startswith("mailto:"):
                tok = tok[7:]
            e = _norm_email(tok)
            # 日本語の文字がくっついたかたまり（例：「メールjiro@…」）は、どこからがアドレスか分からないので取らない
            if "@" in e and _ROSTER_ASCII_RE.match(e) and _valid_email(e):
                found.add(e)
    return found


def _gym_roster_meta():
    try:
        raw = _get_setting(GYM_ROSTER_META_KEY, "")
        return json.loads(raw) if raw else {}
    except Exception:
        return {}


@app.route("/api/admin/gym-roster", methods=["GET", "POST"])
@_admin_required
def admin_gym_roster():
    """【管理者専用】GET＝取り込んだリストの件数と、登録済みのアカウントの照合状況（アドレスは出さない）。
    POST（ファイル）＝ジムのプランの契約者リストを取り込み、丸ごと置き換える。"""
    if request.method == "POST":
        if not _email_key():
            return jsonify({"error": "先に Render の環境変数 EMAIL_HASH_KEY を設定してください。"}), 503
        f = request.files.get("file")
        if not f:
            return jsonify({"error": "ファイルを選んでください。"}), 400
        raw = f.read(GYM_ROSTER_MAX_BYTES + 1)
        if len(raw) > GYM_ROSTER_MAX_BYTES:
            return jsonify({"error": "ファイルが大きすぎます（5MBまで）。"}), 400
        try:
            emails = _roster_emails(f.filename, raw)
        except Exception as e:
            app.logger.warning("gym roster parse failed: %s", type(e).__name__)
            return jsonify({"error": "ファイルを読めませんでした。Excel（.xlsx）か CSV で保存し直してください。"}), 400
        if not emails:
            return jsonify({"error": "メールアドレスが1件も見つかりませんでした（リストは変えていません）。"}), 400
        hashes = sorted({_email_hash(e) for e in emails})
        ts = datetime.datetime.now(JST).isoformat()
        with _db_lock:
            conn = _get_conn()
            try:
                cur = conn.cursor()
                cur.execute("DELETE FROM gym_roster")
                for h in hashes:
                    cur.execute(f"INSERT INTO gym_roster (email_hash, imported_at) VALUES ({PH},{PH})", (h, ts))
                conn.commit()
            finally:
                conn.close()
        _set_setting(GYM_ROSTER_META_KEY, json.dumps({"count": len(hashes), "imported_at": ts}))
    conn = _get_conn()
    try:
        cur = conn.cursor()
        cur.execute("SELECT a.user_id, a.created_at, a.last_login_at, p.display_name, "
                    "CASE WHEN g.email_hash IS NULL THEN 0 ELSE 1 END "
                    "FROM email_accounts a LEFT JOIN gym_roster g ON g.email_hash = a.email_hash "
                    "LEFT JOIN user_profile p ON p.user_id = a.user_id ORDER BY a.created_at DESC")
        rows = cur.fetchall()
    finally:
        conn.close()
    accounts = [{"name": r[3] or f"会員{str(r[0])[:4]}", "created_at": r[1], "last_login_at": r[2],
                 "gym": bool(r[4])} for r in rows]
    meta = _gym_roster_meta()
    return jsonify({
        "key_ready": bool(_email_key()),
        "account_ui_enabled": ACCOUNT_UI_ENABLED,
        "roster_count": meta.get("count", 0),
        "imported_at": meta.get("imported_at"),
        "accounts": accounts,
        "accounts_total": len(accounts),
        "gym_matched": sum(1 for a in accounts if a["gym"]),
    })


def _app_base_url():
    return (os.environ.get("APP_BASE_URL") or request.host_url).rstrip("/")


@app.route("/api/billing/status")
def api_billing_status():
    uid = (request.args.get("user_id") or "").strip()
    preview = request.args.get("preview") == "1"
    try:
        return jsonify(billing_state(uid, preview=preview))
    except Exception as e:
        app.logger.warning("billing status failed: %s", e)
        return jsonify({"enabled": False, "state": "off", "required": False})


@app.route("/api/billing/checkout", methods=["POST"])
def api_billing_checkout():
    """Stripe の支払いページ（Checkout）を作って URL を返す。
    利用規約・プライバシーポリシー（写真を海外のAI事業者へ送ることを含む）への同意が必須。"""
    data = request.get_json(silent=True) or {}
    uid = (data.get("user_id") or "").strip()
    if not uid:
        return jsonify({"error": "ユーザー情報が見つかりません。アプリを開き直してください。"}), 400
    if not data.get("agree"):
        return jsonify({"error": "利用規約とプライバシーポリシーへの同意が必要です。"}), 400
    preview = bool(data.get("preview")) and _billing_start_date() is not None
    if not (_billing_active() or _billing_preorder_open() or (preview and _billing_configured())):
        return jsonify({"error": "現在はお申し込みを受け付けていません。"}), 403
    # お申し込みはアカウントから（オーナー指示 2026-11-10）。機種変更しても支払いと記録が一緒に引き継がれるように。
    try:
        account = _account_by_uid(uid)
    except Exception:
        account = None
    if not account:
        return jsonify({"error": "お申し込みの前に、メールアドレスを登録してください"
                                 "（設定 → 📧 メールアドレスで登録・ログイン）。機種変更しても記録とお支払いが引き継がれます。",
                        "account_required": True}), 403

    row = _billing_row(uid) or {}
    if row.get("status") in BILLING_OK_STATUSES:
        return jsonify({"error": "すでにお申し込み済みです。"}), 409

    base = _app_base_url()
    sub_data = {"metadata": {"user_id": uid}}
    start = _billing_start_date()
    today = datetime.datetime.now(JST).date()
    if start and today < start:
        # 先行申し込み：初回の請求は開始日（11/1 0:00 JST）から
        start_at = datetime.datetime.combine(start, datetime.time(0, 0), JST)
        sub_data["trial_end"] = int(start_at.timestamp())
    params = {
        "mode": "subscription",
        "line_items": [{
            "quantity": 1,
            "price_data": {
                "currency": "jpy",
                "unit_amount": BILLING_PRICE_JPY,
                "recurring": {"interval": "month"},
                "product_data": {"name": BILLING_PRODUCT_NAME},
            },
        }],
        "client_reference_id": uid,
        "metadata": {"user_id": uid},
        "subscription_data": sub_data,
        "locale": "ja",
        "success_url": f"{base}/?billing=success",
        "cancel_url": f"{base}/?billing=cancel",
        # 申し込みボタンのすぐ上に、解約・返金の条件を出す（特定商取引法の最終確認画面の表示）
        "custom_text": {"submit": {"message": (
            "月額1,100円（税込）。毎月自動で更新されます。解約はアプリの設定からいつでもでき、"
            "解約後も支払済みの期間の終わりまでご利用いただけます。日割りでの返金はありません。")}},
    }
    # メールアドレスはこちらで持たない（ハッシュだけ）。初回は Stripe の支払い画面で会員が入れる。
    if row.get("customer_id"):
        params["customer"] = row["customer_id"]
    try:
        session = _stripe_lib().checkout.Session.create(**params)
    except Exception as e:
        print(f"[BILLING][checkout] {type(e).__name__}: {e}")
        return jsonify({"error": "お支払いページを開けませんでした。少し時間をおいてお試しください。"}), 502
    return jsonify({"url": session.url})


@app.route("/api/billing/portal", methods=["POST"])
def api_billing_portal():
    """解約・カード変更の画面（Stripe カスタマーポータル）の URL を返す。
    他人の支払いを操作されないよう、会員限定ゲートが有効な間は端末の通行証も確認する。"""
    data = request.get_json(silent=True) or {}
    uid = (data.get("user_id") or "").strip()
    if _gate_mode() and not _is_unlocked(uid, request.headers.get("X-Device-Token", "")):
        return jsonify({"error": "この端末では操作できません。"}), 403
    row = _billing_row(uid) or {}
    if not row.get("customer_id"):
        return jsonify({"error": "お申し込みの記録が見つかりません。"}), 404
    try:
        session = _stripe_lib().billing_portal.Session.create(
            customer=row["customer_id"], return_url=f"{_app_base_url()}/?billing=portal", locale="ja")
    except Exception as e:
        print(f"[BILLING][portal] {type(e).__name__}: {e}")
        return jsonify({"error": "管理画面を開けませんでした。少し時間をおいてお試しください。"}), 502
    return jsonify({"url": session.url})


def _sub_get(obj, key, default=None):
    try:
        return obj.get(key, default) if isinstance(obj, dict) else getattr(obj, key, default)
    except Exception:
        return default


def _apply_subscription(sub, uid=None):
    """Stripe の subscription の内容を billing_accounts へ反映する。"""
    meta = _sub_get(sub, "metadata") or {}
    uid = uid or _sub_get(meta, "user_id")
    sub_id = _sub_get(sub, "id")
    customer = _sub_get(sub, "customer")
    if not uid and sub_id:
        conn = _get_conn()
        try:
            cur = conn.cursor()
            cur.execute(f"SELECT user_id FROM billing_accounts WHERE subscription_id={PH} OR customer_id={PH}",
                        (sub_id, customer or ""))
            r = cur.fetchone()
            uid = r[0] if r else None
        finally:
            conn.close()
    if not uid:
        print(f"[BILLING][webhook] user_id が分からない subscription: {sub_id}")
        return
    period_end = _sub_get(sub, "current_period_end")
    if not period_end:
        # 新しいAPIでは期間の終わりが明細(items)側にある
        items = _sub_get(_sub_get(sub, "items") or {}, "data") or []
        if items:
            period_end = _sub_get(items[0], "current_period_end")
    _upsert_billing(uid, customer_id=customer, subscription_id=sub_id,
                    status=_sub_get(sub, "status"),
                    current_period_end=_iso_from_epoch(period_end) or "",
                    cancel_at_period_end=1 if _sub_get(sub, "cancel_at_period_end") else 0)


@app.route("/api/stripe/webhook", methods=["POST"])
def stripe_webhook():
    """Stripe からの通知（支払い完了・更新・解約など）を受け取る。署名で本物か確かめる。"""
    secret = (os.environ.get("STRIPE_WEBHOOK_SECRET") or "").strip()
    if not secret:
        return jsonify({"error": "webhook secret not configured"}), 500
    payload = request.get_data()
    sig = request.headers.get("Stripe-Signature", "")
    stripe = _stripe_lib()
    try:
        event = stripe.Webhook.construct_event(payload, sig, secret)
    except Exception as e:
        print(f"[BILLING][webhook] 署名の確認に失敗: {type(e).__name__}")
        return jsonify({"error": "invalid signature"}), 400

    etype = _sub_get(event, "type")
    obj = _sub_get(_sub_get(event, "data") or {}, "object") or {}
    try:
        if etype == "checkout.session.completed":
            uid = _sub_get(obj, "client_reference_id") or _sub_get(_sub_get(obj, "metadata") or {}, "user_id")
            # 支払いのメールアドレスは Stripe が持つ。こちらには残さない（流出時の被害を小さくする・2026-12-27）
            _upsert_billing(uid, customer_id=_sub_get(obj, "customer"),
                            subscription_id=_sub_get(obj, "subscription"))
            sub_id = _sub_get(obj, "subscription")
            if sub_id:
                _apply_subscription(stripe.Subscription.retrieve(sub_id), uid=uid)
        elif etype in ("customer.subscription.created", "customer.subscription.updated",
                       "customer.subscription.deleted"):
            _apply_subscription(obj)
    except Exception as e:
        # 失敗を返すと Stripe が時間をおいて送り直してくれる
        print(f"[BILLING][webhook] {etype} の処理に失敗: {type(e).__name__}: {e}")
        return jsonify({"error": "processing failed"}), 500
    return jsonify({"received": True})


# ── 特定商取引法の表記・利用規約・プライバシーポリシー ─────────────
LEGAL_INFO_FIELDS = ("seller_name", "manager_name", "address", "phone", "email")


def _legal_info():
    try:
        raw = _get_setting(LEGAL_INFO_KEY, "")
        info = json.loads(raw) if raw else {}
    except Exception:
        info = {}
    return {k: str(info.get(k) or "").strip() for k in LEGAL_INFO_FIELDS}


@app.route("/legal/<page>")
def legal_page(page):
    if page not in ("tokushoho", "terms", "privacy"):
        return Response("Not Found", 404)
    start = _billing_start_date()
    today = datetime.datetime.now(JST).date()
    return render_template("legal.html", page=page, info=_legal_info(),
                           price=BILLING_PRICE_JPY, trial_days=BILLING_TRIAL_DAYS, start=start,
                           # 「開始日より前に申し込んだら初回は開始日」の一文は、開始日の前日までだけ出す
                           before_start=bool(start and today < start))


# サービス紹介ページ（Stripeの審査用・オーナー指示 2026-10-13）。
# 審査では「Business website」に、何をいくらで売り、どう解約できるかが載っているかを見られる。
# アプリ本体は合言葉の画面が最初に出て審査の担当者には中身が見えないため、誰でも見られるページを別に置く。
# 会員のアプリからはリンクしない（有料化の告知にならないように）。
@app.route("/service")
def service_page():
    start = _billing_start_date()
    return render_template("service.html", info=_legal_info(), price=BILLING_PRICE_JPY,
                           trial_days=BILLING_TRIAL_DAYS, start=start)


@app.route("/api/admin/billing")
@_admin_required
def admin_billing():
    """【管理者専用】有料化の準備状況と、申し込み済みの会員の一覧。"""
    key = _stripe_secret()
    conn = _get_conn()
    try:
        cur = conn.cursor()
        cur.execute("SELECT b.user_id, p.display_name, b.status, b.current_period_end, "
                    "b.cancel_at_period_end FROM billing_accounts b "
                    "LEFT JOIN user_profile p ON p.user_id = b.user_id "
                    "WHERE b.subscription_id IS NOT NULL ORDER BY b.updated_at DESC")
        rows = cur.fetchall()
    finally:
        conn.close()
    subs = [{"user_id": r[0], "name": r[1] or f"会員{r[0][:4]}", "status": r[2],
             "current_period_end": r[3], "cancel_at_period_end": bool(r[4])} for r in rows]
    return jsonify({
        "start_date": BILLING_START,
        "price_jpy": BILLING_PRICE_JPY,
        "trial_days": BILLING_TRIAL_DAYS,
        "stripe_key": ("live" if key.startswith("sk_live") else "test" if key.startswith("sk_test")
                       else ("set" if key else "")),
        "webhook_secret": bool((os.environ.get("STRIPE_WEBHOOK_SECRET") or "").strip()),
        "active": _billing_active(),
        "preorder_open": _setting_on(BILLING_PREORDER_KEY),
        "disabled": _setting_on(BILLING_DISABLED_KEY),
        "legal_info": _legal_info(),
        "subscribers": subs,
        "paying": sum(1 for x in subs if x["status"] in BILLING_OK_STATUSES),
    })


@app.route("/api/admin/billing/settings", methods=["POST"])
@_admin_required
def admin_billing_settings():
    """先行受付のオン／オフ、緊急停止、特定商取引法の表記に載せる事業者情報を保存する。"""
    data = request.get_json(silent=True) or {}
    if "preorder_open" in data:
        _set_setting(BILLING_PREORDER_KEY, "1" if data.get("preorder_open") else "0")
    if "disabled" in data:
        _set_setting(BILLING_DISABLED_KEY, "1" if data.get("disabled") else "0")
    if isinstance(data.get("legal_info"), dict):
        info = {k: str(data["legal_info"].get(k) or "").strip()[:200] for k in LEGAL_INFO_FIELDS}
        _set_setting(LEGAL_INFO_KEY, json.dumps(info, ensure_ascii=False))
    return jsonify({"ok": True})


# ※ かつてここに /precheck（Haikuで「大盛り？油は？」を事前判定するエンドポイント）が
#    あったが削除した（オーナー指示 2026-08）。Haikuでは大盛り判定の精度が出ず、
#    事前チェック＋本解析で2回計算が走り、待ち時間もコストも二重になっていたため。
#    栄養解析は初手からSonnetで1回だけ行う。二段階に戻さないこと。

@app.route("/analyze", methods=["POST"])
def analyze():
    # 【最優先】リオールジム会員限定（2026-09-15〜）。
    # APIキーの有無より先に確認する。ここを通さないとAIを呼ばない＝課金しない。
    gate = _member_gate_blocked(request.form.get("user_id", ""))
    if gate:
        return gate
    # 有料化（2026-11-01〜）：申し込みが必要な会員はここで止める（AIを呼ぶ前に）
    pay = _billing_blocked(request.form.get("user_id", ""))
    if pay:
        return pay

    client = get_client()
    if client is None:
        return jsonify({"error": "APIキーが設定されていません。設定画面から登録してください。"}), 401

    if "image" not in request.files:
        return jsonify({"error": "画像が見つかりません"}), 400

    file = request.files["image"]
    if file.filename == "":
        return jsonify({"error": "ファイルが選択されていません"}), 400

    # 利用ログ記録（DB障害があっても解析は止めない）
    uid = request.form.get("user_id", "")
    # 体重を1週間以上記録していない人は解析しない（オーナー指示 2026-09）
    gate = _weight_gate_blocked(uid)
    if gate:
        return gate
    _log_usage(uid)
    # 目的別レポート用に性別・目標を保存（毎回のリクエストに付いてくる）
    _save_user_goal(uid, request.form.get("gender", ""), request.form.get("goal", ""))

    image_data = file.read()

    media_type = file.content_type
    if media_type not in ("image/jpeg", "image/png", "image/gif", "image/webp"):
        media_type = "image/jpeg"

    base64_image, media_type = prepare_image_for_api(image_data, media_type)

    # 性別・目標に合わせたアドバイス指示（設定済みのときのみ付与）
    user_content = [
        {
            "type": "image",
            "source": {
                "type": "base64",
                "media_type": media_type,
                "data": base64_image,
            },
        },
    ]
    # 写真への補足（任意）：食材名・量などユーザーの申告を最優先で反映する
    # （事前チェックで確認した大盛り・油の量の回答もここに含まれて届く）
    note = (request.form.get("note") or "").strip()
    if note:
        user_content.append({
            "type": "text",
            "text": ("━━━━━━━━━━━━━━━━━━━━━━━\n"
                     "【ユーザーからの補足情報（写真より最優先で反映すること）】\n"
                     f"{note[:1000]}\n"
                     "写真から読み取れない・写真と矛盾する場合も、この補足の食材名・量を正として判定する。\n"
                     "━━━━━━━━━━━━━━━━━━━━━━━"),
        })
    adv = _advice_context(request.form.get("gender", ""), request.form.get("goal", ""))
    if adv:
        user_content.append({"type": "text", "text": adv})

    try:
        result = create_and_parse(
            client,
            model=_analysis_model(),   # 通常解析は精度重視でSonnet（管理画面で切り替え）
            thinking=THINKING_OFF,   # 思考オフ（従来と同じ挙動・コスト増を防ぐ）
            # 【重要】ここではWeb検索ツールを渡さない（オーナー指摘 2026-08）。
            # 一時期すべての写真解析で検索を許可したが、AIが手料理や定食の写真でも
            # 検索を始めてしまい、1回の解析でAPIとのやり取りが2〜4往復に増えて
            # 解析時間が目に見えて延びた（「99%で止まる」という報告の主因）。
            # 撮った写真をその場で判定する経路は速さを最優先する。
            # 商品名を調べる必要があるときは、会員が「これは○○です」と訂正したときの
            # /reanalyze 側で検索する（そちらは待ってもらえる場面なので許容できる）。
            #
            # 【速度の上限】オーナー指示 2026-08：写真の解析は長くても60秒以内に収める。
            #  ・timeout=50秒 …… 1回の試行が長引いてもここで打ち切る（既定90秒だと超える）
            #  ・max_tokens …… 実際の出力は多くても2000トークン程度。16000は無意味に上限が
            #    高く、AIが冗長に書き続けたときに生成時間がそのまま延びていた。
            time_budget=ANALYZE_TOTAL_BUDGET_SEC,
            timeout=ANALYZE_TIMEOUT_SEC,
            max_tokens=ANALYZE_MAX_TOKENS,
            system=[
                {
                    "type": "text",
                    "text": ANALYSIS_PROMPT,
                    "cache_control": {"type": "ephemeral"},
                }
            ],
            messages=[
                {
                    "role": "user",
                    "content": user_content,
                }
            ],
        )
        return jsonify(result)

    except EmptyAIResponse as e:
        print(f"[ANALYZE][EMPTY] {e.detail}")
        return jsonify({"error": ANALYSIS_BUSY_MESSAGE}), 503
    except json.JSONDecodeError as e:
        return jsonify({"error": f"分析結果の解析に失敗しました。写真をもう一度撮り直してお試しください。({e})"}), 500
    except anthropic.AuthenticationError:
        return jsonify({"error": "APIキーが無効です。設定画面で正しいキーを入力してください。"}), 401
    except (anthropic.APITimeoutError, anthropic.APIConnectionError):
        return jsonify({"error": ANALYSIS_BUSY_MESSAGE}), 503
    except anthropic.APIError as e:
        return jsonify({"error": _api_error_message(e, "ANALYZE")}), 503
    except Exception as e:
        # 想定外の例外でもHTMLの500を返さない（フロントの res.json() が壊れ「通信エラー」に
        # なるのを防ぐ）。必ずJSONで返し、原因はログに残す。
        print(f"[ANALYZE][ERROR] {type(e).__name__}: {e}")
        return jsonify({"error": "画像の解析中に予期しないエラーが発生しました。もう一度お試しください。"}), 500


@app.route("/reanalyze", methods=["POST"])
def reanalyze():
    # 【最優先】リオールジム会員限定（2026-09-15〜）。
    # APIキーの有無より先に確認する。ここを通さないとAIを呼ばない＝課金しない。
    gate = _member_gate_blocked(request.form.get("user_id", ""))
    if gate:
        return gate
    # 有料化（2026-11-01〜）：申し込みが必要な会員はここで止める（AIを呼ぶ前に）
    pay = _billing_blocked(request.form.get("user_id", ""))
    if pay:
        return pay

    client = get_client()
    if client is None:
        return jsonify({"error": "APIキーが設定されていません。"}), 401

    # 画像は任意。文章入力（写真なし）の食事も再計算できるようにする。
    file = request.files.get("image")
    correction = request.form.get("correction", "").strip()
    if not correction:
        return jsonify({"error": "補足情報を入力してください"}), 400

    # 体重を1週間以上記録していない人は再計算もしない（オーナー指示 2026-09）
    gate = _weight_gate_blocked(request.form.get("user_id", ""))
    if gate:
        return gate

    # 目的別レポート用に性別・目標を保存
    _save_user_goal(request.form.get("user_id", ""), request.form.get("gender", ""), request.form.get("goal", ""))

    base64_image = None
    media_type = None
    if file is not None and file.filename:
        image_data = file.read()
        media_type = file.content_type
        if media_type not in ("image/jpeg", "image/png", "image/gif", "image/webp"):
            media_type = "image/jpeg"
        base64_image, media_type = prepare_image_for_api(image_data, media_type)

    # 写真なし（文章入力）の再計算では、元の入力文を文脈として渡す
    original_text = (request.form.get("text", "") or "").strip()

    # 前回の解析結果（任意）。ある場合は「指摘された箇所だけ」を直し、他はそのまま維持する。
    previous_raw = (request.form.get("previous", "") or "").strip()
    previous_json = None
    if previous_raw:
        try:
            previous_json = json.loads(previous_raw)
        except Exception:
            previous_json = None

    # 写真がある場合は「写真とABダイエットルール」、ない場合（文章入力）は「入力文とABダイエットルール」を基準にさせる
    basis = "写真とABダイエットルール" if base64_image else "入力内容とABダイエットルール"
    text_context = ""
    if not base64_image and original_text:
        text_context = f"\n【元の入力内容（写真なし・文章入力）】\n{original_text}\n"

    if previous_json is not None:
        correction_text = f"""━━━━━━━━━━━━━━━━━━━━━━━
【前回の解析結果（このJSONをベースにする）】
{json.dumps(previous_json, ensure_ascii=False)}
{text_context}
【ユーザーからの訂正情報】
{correction}

上記「前回の解析結果」をベースに、ユーザーが訂正した箇所だけを修正してください。

【最優先】訂正は複数まとめて書かれていることがある（改行・読点「、」・中黒で区切られる）。
書かれている訂正を**1つ残らず全て反映**すること。1つだけ直して終わりにしない。
反映し終えたら、訂正文をもう一度読み直し、全ての指摘が結果に入っているか確認する。
- 「A→B」は「いまAとなっている項目を、Bの内容に置き換える」という意味。
  例：「白米→75g」＝白米の項目を残したまま量を75gにして、kcal・b_countを計算し直す。
  例：「鶏天→山芋天3本」＝鶏天の項目を山芋天3本に差し替える（name・category・kcal等すべて）。
  例：「焼き鳥2本→ねぎま塩・皮塩」＝焼き鳥の項目を消し、「ねぎま(塩)」「皮(塩)」の2項目に分ける。
- 写真の見た目と訂正が食い違う場合は、**必ず訂正のほうを正しいものとして採用する**
  （実際に食べた本人の申告なので、写真の推定より確実）。
- 直した項目の reason の先頭に「訂正反映：」と書き、何を反映したかを一言残す
  （会員が「ちゃんと直った」と分かるようにするため）。
- 訂正が指している食材（foods配列内の該当項目）のみ、{basis}に基づいて計算し直す。
- それ以外の食材は、name・category・kcal_per_serving・amount・b_count・protein_g・veg_g・reason をすべて前回のまま一切変更しないこと。
- 訂正で食材の種類が変わる場合（例：豆腐→ヨーグルト）は、その項目のname・category・kcal・b_count等を新しい食材に合わせて計算し直す。
- 訂正が新しい食材の追加や削除を指す場合のみ、該当項目を追加・削除してよい。訂正に関係ない食材は増やしも減らしもしない。
- 変更後、total_b_count・total_protein_g・total_veg_g を foods の合計に合わせて必ず計算し直す。
- advice は訂正内容を反映して簡潔に更新する。
【重要】前置きや説明文は一切書かず、システムプロンプト指定のJSONだけを出力すること。
━━━━━━━━━━━━━━━━━━━━━━━"""
    else:
        correction_text = f"""━━━━━━━━━━━━━━━━━━━━━━━
{text_context}【ユーザーからの補足・訂正情報】
{correction}

この補足情報を最優先して、ABダイエットルールに基づき再計算してください。
補足が複数書かれている場合（改行・読点で区切られている場合）は、**全ての指摘を漏れなく反映**すること。
写真の見た目と補足が食い違うときは、必ず補足のほうを正しいものとして採用すること。
【重要】前置きや説明文は一切書かず、システムプロンプト指定のJSONだけを出力すること。
━━━━━━━━━━━━━━━━━━━━━━━"""

    reanalyze_content = []
    if base64_image:
        reanalyze_content.append({
            "type": "image",
            "source": {
                "type": "base64",
                "media_type": media_type,
                "data": base64_image,
            },
        })
    reanalyze_content.append({
        "type": "text",
        "text": correction_text,
    })
    adv = _advice_context(request.form.get("gender", ""), request.form.get("goal", ""))
    if adv:
        reanalyze_content.append({"type": "text", "text": adv})

    # 「これはセブンの○○です」と“商品名”で訂正されたときだけ、AIが実測カロリーを
    # Web検索で確認できるようにする。
    # 【重要】検索を常時許可しないこと（オーナー報告 2026-08-18）。
    # 「白米→75g」「焼き鳥2本→ねぎま塩・皮塩」のような家庭料理・居酒屋メニューの訂正でも
    # AIが検索を始め、APIとのやり取りが2〜4往復に増えて再計算が何倍も遅くなり、
    # 待っているうちに通信が切れて「訂正が反映されない」という状態になっていた。
    if _correction_needs_web_search(correction):
        search_kwargs = dict(
            tools=[WEB_SEARCH_TOOL],
            max_tokens=8000,   # 検索結果も入るため少し多め（16000は過大で遅延の原因）
            timeout=REANALYZE_SEARCH_TIMEOUT_SEC,
            time_budget=REANALYZE_SEARCH_TOTAL_BUDGET_SEC,
        )
    else:
        search_kwargs = dict(
            max_tokens=ANALYZE_MAX_TOKENS,   # 出力は写真解析と同じJSON1つぶんで足りる
            timeout=REANALYZE_TIMEOUT_SEC,
            time_budget=REANALYZE_TOTAL_BUDGET_SEC,
        )
    print(f"[REANALYZE] web_search={'on' if 'tools' in search_kwargs else 'off'}")

    try:
        result = create_and_parse(
            client,
            model=_analysis_model(),   # 再計算（修正時）は精度重視でSonnet
            thinking=THINKING_OFF,   # 思考オフ（従来と同じ挙動・コスト増を防ぐ）
            **search_kwargs,
            system=[
                {
                    "type": "text",
                    "text": ANALYSIS_PROMPT,
                    "cache_control": {"type": "ephemeral"},
                }
            ],
            messages=[
                {
                    "role": "user",
                    "content": reanalyze_content,
                }
            ],
        )
        return jsonify(result)

    except EmptyAIResponse as e:
        print(f"[REANALYZE][EMPTY] {e.detail}")
        return jsonify({"error": ANALYSIS_BUSY_MESSAGE}), 503
    except json.JSONDecodeError as e:
        return jsonify({"error": f"分析結果の解析に失敗しました。({e})"}), 500
    except anthropic.AuthenticationError:
        return jsonify({"error": "APIキーが無効です。"}), 401
    except (anthropic.APITimeoutError, anthropic.APIConnectionError):
        return jsonify({"error": ANALYSIS_BUSY_MESSAGE}), 503
    except anthropic.APIError as e:
        return jsonify({"error": _api_error_message(e, "REANALYZE")}), 503
    except Exception as e:
        print(f"[REANALYZE][ERROR] {type(e).__name__}: {e}")
        return jsonify({"error": "再計算中に予期しないエラーが発生しました。もう一度お試しください。"}), 500


@app.route("/analyze-text", methods=["POST"])
def analyze_text():
    """写真を撮り忘れたとき用：食事内容を文章で受け取り、Bカウントを推定する。"""
    # 【最優先】リオールジム会員限定（2026-09-15〜）。
    # APIキーの有無より先に確認する。ここを通さないとAIを呼ばない＝課金しない。
    gate = _member_gate_blocked(request.form.get("user_id", ""))
    if gate:
        return gate
    # 有料化（2026-11-01〜）：申し込みが必要な会員はここで止める（AIを呼ぶ前に）
    pay = _billing_blocked(request.form.get("user_id", ""))
    if pay:
        return pay

    client = get_client()
    if client is None:
        return jsonify({"error": "APIキーが設定されていません。設定画面から登録してください。"}), 401

    text = (request.form.get("text", "") or "").strip()
    if not text:
        return jsonify({"error": "食べた内容を入力してください"}), 400

    # 利用ログ記録（写真分析と同じく1回としてカウント。DB障害があっても解析は止めない）
    uid = request.form.get("user_id", "")
    # 体重を1週間以上記録していない人は解析しない（オーナー指示 2026-09）
    gate = _weight_gate_blocked(uid)
    if gate:
        return gate
    _log_usage(uid)
    # 目的別レポート用に性別・目標を保存
    _save_user_goal(uid, request.form.get("gender", ""), request.form.get("goal", ""))

    text_prompt = f"""━━━━━━━━━━━━━━━━━━━━━━━
【テキスト入力モード・写真なし】
ユーザーは食事の写真を撮り忘れたため、食べた内容を文章で入力しました。
以下の説明から食材と量を推定し、システムプロンプトのABダイエットのルールに従ってBカウントを判定してください。
量が明記されていない場合は、一般的な1人前として推定してください。

【食べたもの（ユーザー入力）】
{text}

写真がないため推定が大まかになる旨を、advice欄の最後に一言添えてください。
出力はシステムプロンプト指定の通常のJSON（各foodにprotein_g・veg_gを含め、
total_b_count / total_protein_g / total_veg_g / advice も入れる）で回答してください。
━━━━━━━━━━━━━━━━━━━━━━━"""

    text_content = [{"type": "text", "text": text_prompt}]
    adv = _advice_context(request.form.get("gender", ""), request.form.get("goal", ""))
    if adv:
        text_content.append({"type": "text", "text": adv})

    try:
        result = create_and_parse(
            client,
            model=_analysis_model(),   # 文章入力も精度重視でSonnet
            thinking=THINKING_OFF,   # 思考オフ（従来と同じ挙動・コスト増を防ぐ）
            # ここでは意図的にWeb検索ツールを付けていない。文章入力は下記の60秒制限で
            # 打ち切る設計（2026-07の「通信エラー」障害対策）で、検索が入ると
            # その制限を超えて再びエラーになりやすいため。パッケージ写真の判定は
            # /analyze（写真）側でWeb検索を使って精度を担保する。
            # 文章入力は出力が小さく通常10〜30秒で終わる。写真解析と同じ持ち時間で
            # 打ち切り、画面側の60秒の締め切りに必ず収まるようにする
            # （以前は1回60秒＝締め切りと同じで、遅いときに画面側が先に切ってしまった）。
            time_budget=ANALYZE_TOTAL_BUDGET_SEC,
            timeout=ANALYZE_TIMEOUT_SEC,
            max_tokens=ANALYZE_MAX_TOKENS,   # 文章入力は出力が小さい
            system=[
                {
                    "type": "text",
                    "text": ANALYSIS_PROMPT,
                    "cache_control": {"type": "ephemeral"},
                }
            ],
            messages=[{"role": "user", "content": text_content}],
        )
        return jsonify(result)

    except EmptyAIResponse as e:
        print(f"[ANALYZE][EMPTY] {e.detail}")
        return jsonify({"error": ANALYSIS_BUSY_MESSAGE}), 503
    except json.JSONDecodeError as e:
        return jsonify({"error": f"分析結果の解析に失敗しました。もう一度お試しください。({e})"}), 500
    except anthropic.AuthenticationError:
        return jsonify({"error": "APIキーが無効です。設定画面で正しいキーを入力してください。"}), 401
    except (anthropic.APITimeoutError, anthropic.APIConnectionError):
        return jsonify({"error": ANALYSIS_BUSY_MESSAGE}), 503
    except anthropic.APIError as e:
        return jsonify({"error": _api_error_message(e, "ANALYZE-TEXT")}), 503
    except Exception as e:
        print(f"[ANALYZE-TEXT][ERROR] {type(e).__name__}: {e}")
        return jsonify({"error": "解析中に予期しないエラーが発生しました。もう一度お試しください。"}), 500


ESTIMATE_NUTRITION_PROMPT = """次の食事の「タンパク質量(g)」と「野菜量(g)」だけを推定してください。Bカウントやカロリーは不要です。

【タンパク質の目安（100gあたり）】鶏むね/ささみ≒23g、鶏もも≒18g、牛・豚赤身≒20g、ひき肉≒17g、魚≒20g、卵1個(50g)≒6g、木綿豆腐≒7g、納豆1パック≒8g、牛乳100ml≒3g、ヨーグルト100g≒4g、チーズ≒22g、プロテイン1杯≒20g、プロテインバー1本≒10〜15g、ご飯100g≒2.5g、パン・麺≒8g/100g、白米茶碗1杯≒4g。野菜・果物・油・砂糖・菓子・ジュース・コーヒー・エナジードリンクはほぼ0。
【野菜(g)】野菜・きのこ・海藻のみ実重量。いも類・豆類・果物・米麦などの穀物・肉魚卵・乳製品・油・菓子・ジュースは0。野菜の小鉢1個≒70g、サラダ1皿≒100g、野菜炒め1人前≒140g前後、味噌汁・スープの野菜≒30〜60g（汁は数えず具だけ）、ミニトマト1個≒10〜15g。【オーナー基準】野菜が主役の小鉢（おひたし・和え物・煮物・きんぴら・サラダの小鉢など）は1個≒70g、2個≒140g。焼いたり煮たりした野菜はかさが減って小さく見えるので少なく数えない（一般的な肉野菜炒め1人前≒140g前後）。
餃子・焼売・春巻・肉まん・ハンバーグ・コロッケなど、具やタネに混ぜ込まれた野菜は0。薬味・つま・飾りも0。迷ったら少なめに見積もる。

量の指定が無ければ一般的な1人前・1個・1本として推定する。
前置きや説明は一切書かず、次のJSONだけを出力すること：
{"total_protein_g": 整数, "total_veg_g": 整数}"""


@app.route("/estimate-nutrition", methods=["POST"])
def estimate_nutrition():
    """食事名（文章）から、その食事のタンパク質量・野菜量だけを推定して返す。
    「コピーご飯」など写真なし・Bカウントだけで登録された食事に、後から
    タンパク質・野菜を補うために使う。Bカウントには一切影響しない。"""
    # 【最優先】リオールジム会員限定（2026-09-15〜）。
    # APIキーの有無より先に確認する。ここを通さないとAIを呼ばない＝課金しない。
    gate = _member_gate_blocked(request.form.get("user_id", ""))
    if gate:
        return gate
    # 有料化（2026-11-01〜）：申し込みが必要な会員はここで止める（AIを呼ぶ前に）
    pay = _billing_blocked(request.form.get("user_id", ""))
    if pay:
        return pay

    client = get_client()
    if client is None:
        return jsonify({"error": "APIキーが設定されていません。"}), 401

    text = (request.form.get("text", "") or "").strip()
    if not text:
        return jsonify({"total_protein_g": 0, "total_veg_g": 0})

    try:
        model = _analysis_model()
        msg = client.messages.create(
            model=model,
            thinking=_thinking_off(model),   # 思考オフ（従来と同じ挙動・コスト増を防ぐ）
            max_tokens=120,
            system=[{"type": "text", "text": ESTIMATE_NUTRITION_PROMPT, "cache_control": {"type": "ephemeral"}}],
            messages=[{"role": "user", "content": f"【食事】{text}"}],
        )
        raw = "".join(
            b.text for b in msg.content if getattr(b, "type", None) == "text"
        ).strip()
        m = re.search(r"\{.*\}", raw, re.S)
        data = json.loads(m.group(0)) if m else {}
        p = int(round(float(data.get("total_protein_g") or 0)))
        v = int(round(float(data.get("total_veg_g") or 0)))
        return jsonify({"total_protein_g": max(0, p), "total_veg_g": max(0, v)})
    except Exception:
        # 失敗しても致命的にしない（Bカウントには影響しないので0で返す）
        return jsonify({"total_protein_g": 0, "total_veg_g": 0})


if __name__ == "__main__":
    app.run(debug=True, port=5001)
