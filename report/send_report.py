#!/usr/bin/env python3
"""
ABダイエット 週次レポート送信スクリプト（2026-12-27 に毎日→毎週月曜の朝へ。オーナー指示）
毎朝 8:00 JST に GitHub Actions から実行される。
"""
import os
import io
import json
from html import escape as html_escape
import time
import base64
import datetime
import smtplib
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.mime.image import MIMEImage
from email.header import Header

import requests
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import matplotlib.patches as mpatches
import numpy as np
try:
    import japanize_matplotlib  # noqa: F401 — 日本語フォント自動設定
except ImportError:
    pass
try:
    from PIL import Image       # 会員の食事写真をメール用に縮小するのに使う
except ImportError:
    Image = None

import sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from anthropic_credit import build_credit_info  # noqa: E402

# ── 設定 ──────────────────────────────────────────────────────
APP_URL        = os.environ.get("APP_URL", "https://ab-diet-counter.onrender.com").rstrip("/")
ADMIN_USER     = os.environ.get("ADMIN_USER", "admin")
ADMIN_PASS     = os.environ.get("ADMIN_PASSWORD", "")

def _clean_secret(value: str) -> str:
    """コピペ時に混入しがちな空白・改行・全角スペース（&nbsp;由来）を除去する。"""
    for ch in (" ", " ", "\t", "\r", "\n"):
        value = value.replace(ch, "")
    return value

GMAIL_USER     = _clean_secret(os.environ.get("GMAIL_USER", ""))
GMAIL_PASS     = _clean_secret(os.environ.get("GMAIL_APP_PASSWORD", ""))

# デイリーレポートの宛先（オーナー指示 2026-08）：
#   rits.1159@gmail.com へ送る。reallgym.tokyo 宛には送らない。
# GitHub Secrets の REPORT_TO に古いアドレス（reallgym.tokyo）が残っていても
# ここで弾いて既定の宛先に振り替える。
REPORT_TO_DEFAULT = "rits.1159@gmail.com"
REPORT_TO_BLOCKED = ("reallgym.tokyo@gmail.com",)


def _resolve_report_to(value: str) -> str:
    to = _clean_secret(value or "")
    if not to or to.lower() in REPORT_TO_BLOCKED:
        return REPORT_TO_DEFAULT
    return to


# ${{ secrets.REPORT_TO }} が未設定でも workflow 側で空文字の環境変数として渡されるため、
# os.environ.get の default 引数だけでは効かない。空文字化・空白混入の両方をここで吸収する。
REPORT_TO      = _resolve_report_to(os.environ.get("REPORT_TO", ""))

JST = datetime.timezone(datetime.timedelta(hours=9))

# この日数以上まったく記録がない会員は、写真のピックアップの対象外（app.py の REPORT_ABSENT_DAYS と同じ値）
REPORT_ABSENT_DAYS = 14

# カラーパレット（アプリのブランドカラーに準拠）
C_PRIMARY  = "#FF6B35"
C_INDIGO   = "#6366F1"
C_GREEN    = "#10B981"
C_AMBER    = "#F59E0B"
C_GRAY     = "#9CA3AF"
C_COST     = "#DC2626"   # API費用（円）の線


# ── データ取得 ─────────────────────────────────────────────────
def wake_up():
    """Render のスリープ対策：最初にピングして起こす。"""
    try:
        requests.get(f"{APP_URL}/ping", timeout=30)
        time.sleep(8)
    except Exception:
        pass


def fetch_data() -> dict:
    wake_up()
    for attempt in range(3):
        try:
            r = requests.get(
                f"{APP_URL}/api/admin/report-data",
                auth=(ADMIN_USER, ADMIN_PASS),
                timeout=30,
            )
            r.raise_for_status()
            return r.json()
        except Exception as e:
            if attempt == 2:
                raise
            print(f"Retry {attempt + 1}: {e}")
            time.sleep(10)


# ── グラフ生成 ─────────────────────────────────────────────────
def fig_to_png(fig) -> bytes:
    """図をPNGバイト列にする。メール本文にはbase64で直接埋め込まず、
    cid参照の添付画像として送る（Gmailの本文102KB自動クリッピング対策）。"""
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=130, bbox_inches="tight",
                facecolor="white", edgecolor="none")
    plt.close(fig)
    return buf.getvalue()


# ※「📈 日別 利用状況とAPI費用（直近30日）」のグラフ（chart_usage）はオーナー指示 2026-10-18 で削除した
#   （「重複しているデータがあるので全部消して」）。利用者数・解析回数・記録件数は上の数字のカード、
#   APIの費用は最上部のコストのカードに出ている。関数ごと消してあるので戻さないこと。


def chart_weight_loss(data: dict) -> str:
    """減量進捗（初回記録比）：スパゲッティ（個人）＋ 集団平均折れ線
    値は「初回体重 − その日の体重」（プラス＝減量、マイナス＝増量）を表す。"""
    dates  = data["dates"]
    avg    = data["loss_avg_trend"]
    indivs = data["individual_loss"]

    fig, ax = plt.subplots(figsize=(10, 4.2))

    cmap = plt.get_cmap("tab20b")
    for i, user in enumerate(indivs):
        vals = user["values"]
        pts  = [(j, v) for j, v in enumerate(vals) if v is not None]
        if len(pts) < 2:
            continue
        xs, ys = zip(*pts)
        ax.plot(xs, ys, color=cmap(i % 20), alpha=0.30, linewidth=1.3,
                marker=".", markersize=4, zorder=2)

    avg_pts = [(j, v) for j, v in enumerate(avg) if v is not None]
    if avg_pts:
        xs, ys = zip(*avg_pts)
        latest = ys[-1]
        latest_lbl = f"{latest:.1f}kg減量" if latest >= 0 else f"{-latest:.1f}kg増加"
        ax.plot(xs, ys, color=C_AMBER, linewidth=2.8, zorder=4,
                label=f"集団平均 (直近: {latest_lbl})")
        ax.fill_between(xs, ys, alpha=0.12, color=C_AMBER, zorder=3)

    ax.axhline(0, color=C_GRAY, linewidth=1, zorder=1)
    tick_idx = [i for i in range(len(dates)) if i % 5 == 0]
    ax.set_xticks(tick_idx)
    ax.set_xticklabels([dates[i][5:] for i in tick_idx], fontsize=13)
    ax.set_ylabel("初回記録からの減量 (kg)", fontsize=13)
    ax.set_title("減量進捗（初回体重比）推移 — 個人 + 集団平均",
                 fontsize=15, fontweight="bold", pad=8)
    ax.legend(fontsize=13)
    ax.spines["top"].set_visible(False)
    ax.spines["right"].set_visible(False)
    ax.grid(axis="y", alpha=0.25, zorder=0)
    fig.tight_layout()
    return fig_to_png(fig)


# ※運動でのBカウント消費を集団平均で見せる棒グラフは、オーナー指示（2026-08）により削除した。
#   会員ごとの推移は管理画面の個人ページで見られるため、レポートには載せない。


def _axes_note(ax, msg: str):
    """データがまだ無いとき、グラフの代わりに案内文を表示する。"""
    ax.text(0.5, 0.5, msg, ha="center", va="center", fontsize=13,
            color=C_GRAY, transform=ax.transAxes, linespacing=1.8)
    ax.set_xticks([])
    ax.set_yticks([])
    for sp in ax.spines.values():
        sp.set_visible(False)


# ※「減量希望者：平均Bカウント × 体重の変化」の散布図（chart_cut_corr）は、
#   オーナー指示 2026-10-17「これはいらないので消して」で削除した。復活させないこと。
#   サーバーの cut_corr（members・b_avg_trend など）は残っているが、メールでは使わない。


# ※「体重が2kg以上ふえた人／へった人の朝昼晩の記録状況」と「記録が足りない会員」の表
#   （chart_gained_slots / chart_lost_slots / chart_thin_slots）は、
#   オーナー指示 2026-10-01「いらない。今後は記載するな」で削除した。復活させないこと。
#   記録が足りない会員を Bカウントの分析（相関・平均B）から外す処理はサーバー側に残っている。


def chart_nutrition(data: dict) -> bytes:
    """栄養素（タンパク質・野菜・果物）の平均摂取量推移（1人1日あたり・g）"""
    nut   = data.get("nutrition") or {}
    dates = data["dates"]
    series = [
        ("タンパク質", nut.get("protein_avg_trend") or [], C_PRIMARY, "o"),
        ("野菜",       nut.get("veg_avg_trend") or [],     C_GREEN,   "s"),
        ("果物",       nut.get("fruit_avg_trend") or [],   C_AMBER,   "^"),
    ]

    fig, ax = plt.subplots(figsize=(10, 4.2))
    plotted = False
    for name, tr, color, marker in series:
        pts = [(i, v) for i, v in enumerate(tr) if v is not None]
        if not pts:
            continue
        plotted = True
        xs, ys = zip(*pts)
        ax.plot(xs, ys, color=color, linewidth=2.2, marker=marker, markersize=4,
                label=f"{name} (直近: {ys[-1]:.0f}g)", zorder=3)

    if not plotted:
        ax.set_title("栄養素の平均摂取量推移（1人1日あたり）", fontsize=15, fontweight="bold", pad=8)
        _axes_note(ax, "栄養素データを収集中です。\n会員の食事解析が貯まると表示されます。")
        fig.tight_layout()
        return fig_to_png(fig)

    # 野菜の目標350gの目安線（上に少し余白を取ってラベルが切れないようにする）
    data_max = max((v for tr in (nut.get("protein_avg_trend") or [], nut.get("veg_avg_trend") or [], nut.get("fruit_avg_trend") or [])
                    for v in tr if v is not None), default=0)
    ax.set_ylim(0, max(350, data_max) * 1.15)
    ax.axhline(350, color=C_GREEN, linewidth=1.2, linestyle="--", alpha=0.6, zorder=1)
    ax.text(len(dates) - 1, 356, "野菜目標 350g", fontsize=11, color=C_GREEN, alpha=0.9, ha="right")

    tick_idx = [i for i in range(len(dates)) if i % 5 == 0]
    ax.set_xticks(tick_idx)
    ax.set_xticklabels([dates[i][5:] for i in tick_idx], fontsize=13)
    ax.set_ylabel("平均摂取量 (g / 人・日)", fontsize=13)
    ax.set_title("栄養素の平均摂取量推移（直近30日・1人1日あたり）",
                 fontsize=15, fontweight="bold", pad=8)
    ax.legend(fontsize=12, loc="upper left")
    ax.spines["top"].set_visible(False)
    ax.spines["right"].set_visible(False)
    ax.grid(axis="y", alpha=0.25, zorder=0)
    fig.tight_layout()
    return fig_to_png(fig)


# 減量希望者の成功群／失敗群で比べる項目：(キー, 表示名, 単位, 小数桁)
CUT_COMPARE_METRICS = (
    ("kcal",      "摂取カロリー", "kcal", 0),
    ("protein_g", "タンパク質",   "g",    0),
    ("veg_g",     "野菜",         "g",    0),
    ("b_count",   "Bカウント",    "回",   1),   # オーナー要望 2026-10-07「Bの平均数も知りたい」
)
C_SUCCESS = C_GREEN   # 減量成功群
C_FAIL    = C_GRAY    # 減量失敗群（減っていない）


def _cut_metric(csc: dict, key: str) -> dict:
    for r in (csc or {}).get("results") or []:
        if r.get("key") == key:
            return r
    return {}


def chart_goal_compare(data: dict) -> bytes:
    """④ 減量希望者：減量成功群 vs 失敗群の摂取カロリー・タンパク質・野菜・Bカウント（1人1日あたり）。
    （オーナー指示 2026-10-01：「減量希望と体重維持」の比較から置き換え）"""
    csc = data.get("cut_success_compare") or {}
    cov = csc.get("coverage") or {}
    n_ok, n_ng = cov.get("loss_n", 0), cov.get("gain_n", 0)

    fig, axes = plt.subplots(1, len(CUT_COMPARE_METRICS), figsize=(3.2 * len(CUT_COMPARE_METRICS), 3.9))
    title = "減量希望者：減量成功群 vs 失敗群（1人1日あたりの平均）"

    if not n_ok and not n_ng:
        fig.suptitle(title, fontsize=15, fontweight="bold")
        notes = ("比較できる会員が\nまだいません。",
                 "体重を2回以上（7日以上の幅で）\n記録した減量希望者が対象です。",
                 "3食以上記録した日だけを\n集計します。")
        for i, ax in enumerate(axes):
            if i < len(notes):
                _axes_note(ax, notes[i])
            else:
                ax.axis("off")
        fig.tight_layout()
        return fig_to_png(fig)

    groups = [("loss", f"成功群\n({n_ok}名)", C_SUCCESS), ("gain", f"失敗群\n({n_ng}名)", C_FAIL)]
    for ax, (key, label, unit, nd) in zip(axes, CUT_COMPARE_METRICS):
        r = _cut_metric(csc, key)
        xs = np.arange(len(groups))
        vals = [((r.get(g) or {}).get("mean")) for g, _, _ in groups]
        ax.bar(xs, [v or 0 for v in vals], width=0.55, color=[c for _, _, c in groups], zorder=2)
        top = max([v for v in vals if v is not None] or [1])
        for x, v in zip(xs, vals):
            txt = f"{v:,.{nd}f}" if v is not None else "—"
            ax.text(x, (v or 0) + top * 0.02, txt, ha="center", va="bottom",
                    fontsize=13, fontweight="bold")
        ax.set_ylim(0, top * 1.22)
        ax.set_xticks(xs)
        ax.set_xticklabels([lbl for _, lbl, _ in groups], fontsize=11)
        sub = label
        if r.get("diff") is not None:
            sign = "+" if r["diff"] > 0 else "−"
            sub += f"\n成功群 {sign}{abs(r['diff']):,.{nd}f}{unit}" + (" ＊" if r.get("significant") else "")
        ax.set_title(sub, fontsize=13, fontweight="bold")
        ax.set_ylabel(f"{unit} / 人・日", fontsize=11)
        ax.spines["top"].set_visible(False)
        ax.spines["right"].set_visible(False)
        ax.grid(axis="y", alpha=0.25, zorder=0)

    fig.suptitle(title, fontsize=15, fontweight="bold")
    fig.tight_layout()
    return fig_to_png(fig)


# ── メール HTML 本文 ────────────────────────────────────────────
# 画像は cid:chart_weight_loss などで参照する
# （send_email() が main() で生成した charts dict のキーと同名の Content-ID を付けて添付する）。
# ※API費用の日別グラフ（chart_credit）と、それを統合した「日別 利用状況とAPI費用」（chart_usage）は
#   どちらもオーナー指示で削除した（2026-09-30／2026-10-18）。


def _credit_section(credit: dict, est_cost_jpy: int) -> str:
    """レポート最上部のAPIコストのカード（この1週間／今月／1日あたり平均）。
    2026-12-27 に週次レポートへ変えたとき「昨日のコスト」を「この1週間のコスト」（直近7日・昨日まで）にした。

    【オーナー指示 2026-10-03】「💳 Claude API クレジット状況」の見出しと、
    「クレジット残高」「残り日数の目安（次の自動チャージ）」の2枚はレポートに載せない
    （基準残高が未登録だと「未設定」「—」が並ぶだけで役に立たなかったため）。
    残すのはコストの数字だけ。黄色の補足メッセージ・※注記も 2026-10-01 に削除済み。戻さないこと。
    """
    rate = credit.get("usd_jpy") or 155.0

    def _yen(usd):
        return f"¥{round(usd * rate):,}" if usd is not None else "—"

    def _usd(usd):
        return f"${usd:,.2f}" if usd is not None else "—"

    status = credit.get("status")
    kind = "推定" if credit.get("estimated") else "実額"

    if status not in ("ok", "estimated"):
        # 実額も推定も出せないときは、解析回数からの概算だけを出す
        cards = f"""
      <div class="kpi-row">
        <div class="kpi">
          <div class="kpi-lbl">この1週間の推定コスト</div>
          <div class="kpi-val" style="font-size:22px">¥{est_cost_jpy:,}</div>
          <div class="kpi-sub">解析回数からの概算</div>
        </div>
      </div>"""
    else:
        # 月間支出上限：これに達すると残高があってもAPIが止まるので、超えそうなら赤で警告
        limit = credit.get("spend_limit_usd")
        month_color = ""
        if limit:
            pct = credit.get("spend_month_pct")
            month_sub = f"{_usd(credit.get('spend_month_usd'))}／上限 {_usd(limit)}（{pct:.0f}%）"
            if credit.get("limit_risk"):
                month_color = ";color:#EF4444"
                month_sub += f"｜月末見込み {_usd(credit.get('projected_month_usd'))}⚠"
        else:
            month_sub = _usd(credit.get("spend_month_usd"))

        week_usd = credit.get("spend_7d_usd")
        if week_usd is None and credit.get("spend_7d_avg_usd") is not None:
            week_usd = credit["spend_7d_avg_usd"] * 7
        cards = f"""
      <div class="kpi-row">
        <div class="kpi">
          <div class="kpi-lbl">この1週間のコスト（{kind}）</div>
          <div class="kpi-val" style="font-size:20px">{_yen(week_usd)}</div>
          <div class="kpi-sub">{_usd(week_usd)}</div>
        </div>
        <div class="kpi">
          <div class="kpi-lbl">今月のコスト（{kind}）</div>
          <div class="kpi-val" style="font-size:20px{month_color}">{_yen(credit.get('spend_month_usd'))}</div>
          <div class="kpi-sub">{month_sub}</div>
        </div>
        <div class="kpi">
          <div class="kpi-lbl">1日あたり平均</div>
          <div class="kpi-val" style="font-size:20px">{_yen(credit.get('spend_7d_avg_usd'))}</div>
          <div class="kpi-sub">直近7日平均</div>
        </div>
      </div>"""

    # 日別の費用グラフは出さない（オーナー指示 2026-10-18 で日別グラフごと削除）
    return f"""
    <div class="section">{cards}
    </div>"""


def fetch_credit_estimate():
    """残高推定の材料（アプリ自身の日別解析回数＋登録済みの基準残高）を取得する。

    Admin APIキーが無くても「だいたいの残高」を出すために使う。
    取れなくてもレポートは送る（実額が取れていればそちらが優先される）。
    """
    try:
        r = requests.get(
            f"{APP_URL}/api/admin/credit-estimate",
            auth=(ADMIN_USER, ADMIN_PASS),
            timeout=30,
        )
        r.raise_for_status()
        return r.json()
    except Exception as e:
        print(f"credit-estimate skipped: {e}")
        return None


def fetch_report_photos():
    """減量が順調な会員／進んでいない会員の、実際の食事写真を取得する。
    失敗してもレポート本体は送る（写真セクションだけ省略）。"""
    for attempt in range(2):
        try:
            r = requests.get(
                f"{APP_URL}/api/admin/report-photos",
                auth=(ADMIN_USER, ADMIN_PASS),
                timeout=240,  # 全員ぶんの写真を縮小して返すため時間がかかる
            )
            r.raise_for_status()
            return r.json()
        except Exception as e:
            print(f"report-photos retry {attempt + 1}: {e}")
            time.sleep(5)
    return None


REVENUE_POLL_TRIES = 12      # 1回の問い合わせは最大20秒待ち。合計でおよそ4分まで待つ


def fetch_revenue_proposals():
    """今日の「収益改善の提案」（1〜3件）を取得する（オーナー指示 2026-10-24）。
    サーバーは別スレッドでAIに作らせる（集計データを取りに行った時点で作り始めている）。
    ここでは短い問い合わせを繰り返し、「できた(200)」になるまで待つ（作成中は 202）。
    失敗してもレポート本体は送る（欄だけ省略）。理由はログに出す（会員のデータは含まない）。"""
    conn_errors = 0
    for attempt in range(REVENUE_POLL_TRIES):
        try:
            r = requests.get(
                f"{APP_URL}/api/admin/revenue-proposals",
                params={"wait": 20},
                auth=(ADMIN_USER, ADMIN_PASS),
                timeout=60,
            )
        except Exception as e:
            conn_errors += 1
            print(f"revenue-proposals: {type(e).__name__}（{conn_errors}回目）")
            if conn_errors >= 3:          # つながらないときは早めにあきらめる（レポート本体を待たせない）
                return None
            time.sleep(5)
            continue
        if r.status_code == 202:
            continue                      # まだ作成中 → もう一度
        if not r.ok:
            # 理由が分かるように、状態コードとサーバーが返した理由（会員のデータは含まない）を出す。
            # 理由が無い応答（想定外のエラー・途中の中継サーバーのエラー画面など）は本文の先頭を出す。
            try:
                detail = (r.json() or {}).get("detail") or ""
            except Exception:
                detail = ""
            if not detail:
                detail = "本文：" + " ".join((r.text or "")[:160].split())
            print(f"revenue-proposals skipped: HTTP {r.status_code} {detail[:200]}")
            return None
        try:
            return r.json()
        except Exception as e:
            print(f"revenue-proposals skipped: {type(e).__name__}")
            return None
    print("revenue-proposals skipped: 時間内にできあがりませんでした（作成中のまま）")
    return None


def _esc(text) -> str:
    return (str(text or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace('"', "&quot;"))


def _revenue_section(rev) -> str:
    """レポートのいちばん下：「💰 収益を伸ばすために今日やること」（1〜3件）。
    提案ごとに、このチャット（Claude Code）にそのまま貼れる依頼文を付ける。
    最後に全部まとめた依頼文も置く（長押し→コピー→貼り付けの1回で済むように）。"""
    if not isinstance(rev, dict):
        return ""
    props = [p for p in (rev.get("proposals") or []) if isinstance(p, dict) and p.get("prompt")][:3]
    if not props:
        return ""
    copy_box = ("font-family:Menlo,Consolas,monospace;font-size:12px;line-height:1.6;color:#111827;"
                "background:#F3F4F6;border:1px dashed #9CA3AF;border-radius:6px;padding:8px 10px;"
                "white-space:pre-wrap;word-break:break-all;-webkit-user-select:all;user-select:all")
    cards = []
    for i, p in enumerate(props, 1):
        kind = p.get("kind") if p.get("kind") in ("アプリ", "運営") else "アプリ"
        kind_color = "#2563EB" if kind == "アプリ" else "#059669"
        effect = (f'<div style="font-size:12px;color:#B45309;font-weight:700;margin-top:4px">'
                  f'💴 見込み：{_esc(p.get("effect"))}</div>') if p.get("effect") else ""
        cards.append(f"""
      <div style="border:1px solid #E5E7EB;border-left:4px solid #F59E0B;border-radius:8px;padding:10px 12px;margin-bottom:10px;background:#fff">
        <div style="font-size:14px;font-weight:800;color:#111827">{i}. {_esc(p.get("title"))}
          <span style="font-size:11px;font-weight:700;color:#fff;background:{kind_color};border-radius:8px;padding:1px 7px;margin-left:6px">{_esc(kind)}</span></div>
        <div style="font-size:12px;color:#374151;line-height:1.7;margin-top:4px">{_esc(p.get("why"))}</div>{effect}
        <div style="font-size:11px;color:#6B7280;margin:8px 0 3px">📋 Claude Code への依頼文（長押しでコピー）</div>
        <div style="{copy_box}">{_esc(p.get("prompt"))}</div>
      </div>""")
    date = rev.get("date", "")
    all_text = f"{date} の週次レポートの「収益を伸ばすために今週やること」から、次を進めてください。\n" + "\n".join(
        f"{i}. {p.get('title')}：{p.get('prompt')}" for i, p in enumerate(props, 1))
    return f"""
    <!-- 💰 収益を伸ばすために今週やること（オーナー指示 2026-10-24。2026-12-27 に週次へ） -->
    <div class="section">
      <h2>💰 収益を伸ばすために今週やること（{len(props)}つ）</h2>
      <div style="font-size:12px;color:#6B7280;margin-bottom:10px">
        有料会員の数・利用状況・AIの費用の数字から、AIが毎週1〜3つ提案します。気になったものの依頼文を
        Claude Code のチャットに貼り付けると、そのまま作業が始まります。
      </div>{''.join(cards)}
      <div style="font-size:11px;color:#6B7280;margin:4px 0 3px">📋 全部まとめて頼むとき（長押しでコピー）</div>
      <div style="{copy_box}">{_esc(all_text)}</div>
    </div>"""


def _decode_photo(data_uri: str, max_side: int = 320):
    """data:image のbase64をJPEGバイト列に戻し、メール用に縮小する。
    サーバー側でサムネ化済みだが、古い形式のデータが混ざっても大きくなりすぎない
    よう、ここでも長辺320pxに収める（並べて見比べるにはこの大きさで十分）。"""
    try:
        b64 = data_uri.split(",", 1)[1]
    except IndexError:
        return None
    try:
        raw = base64.b64decode(b64)
    except Exception:
        return None
    if Image is None:                       # Pillowが無い環境ではそのまま使う
        return raw
    try:
        im = Image.open(io.BytesIO(raw))
        im = im.convert("RGB")
        im.thumbnail((max_side, max_side))
        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=72, optimize=True)
        return buf.getvalue()
    except Exception:
        return raw


# セクション全体で載せる写真の上限。枚数は制限しない方針だが、Gmailは本文が
# 約102KBを超えるとメールを途中で切ってしまう（＝以降が読めなくなる）。
# 1枚あたり約250バイトなので、この枚数なら本文は75KB程度で収まる。
MAX_PHOTOS_TOTAL = 300


def chart_progress(progress: dict, good: bool) -> bytes:
    """会員1人の「始めたとき → いま」の推移グラフ（オーナー指示 2026-09-30）。

    ・体重の折れ線（全期間）。開始時の体重に点線を引き、上下どちらにいるか一目で分かるようにする
    ・その日のBカウントを薄い棒で下に重ねる（体重が動いた時期に何を食べていたかを見るため）
    """
    import matplotlib.dates as mdates

    color = C_GREEN if good else "#EF4444"
    ws = [(datetime.date.fromisoformat(d), w) for d, w in (progress.get("weights") or [])]
    bs = [(datetime.date.fromisoformat(d), b) for d, b in (progress.get("b_daily") or [])]

    fig, ax = plt.subplots(figsize=(7.2, 2.3))
    ax2 = ax.twinx()

    # Bカウント（右軸・薄い棒）。棒は下半分に収め、体重の線と重ならないようにする
    if bs:
        bx, by = zip(*bs)
        ax2.bar(bx, by, width=0.8, color="#CBD5E1", alpha=0.55, zorder=1)
        ax2.set_ylim(0, max(max(by), 1) * 2.4)
        ax2.set_ylabel("B/日", fontsize=10, color="#94A3B8")
        ax2.tick_params(axis="y", colors="#94A3B8", labelsize=9)
    else:
        ax2.set_yticks([])
    ax2.spines["top"].set_visible(False)
    ax2.spines["right"].set_color("#E2E8F0")

    # 体重（左軸・折れ線）
    ax.set_zorder(ax2.get_zorder() + 1)
    ax.patch.set_visible(False)
    wx, wy = zip(*ws)
    ax.plot(wx, wy, color=color, linewidth=2.2, marker="o", markersize=3.5, zorder=3)
    start_w = progress["start_weight"]
    ax.axhline(start_w, color="#94A3B8", linewidth=1, linestyle="--", zorder=2)
    ax.annotate(f"開始 {start_w:.1f}kg", (wx[0], wy[0]), textcoords="offset points",
                xytext=(4, 8), fontsize=9, color="#475569")
    if len(ws) > 1:
        # 線が上から下りてくる（減っている）ときは下側に、上がってくるときは上側に置き、
        # ラベルが線や点に重ならないようにする
        recent = wy[-6:-1] or wy[:1]
        going_down = wy[-1] <= sum(recent) / len(recent)
        ax.annotate(f"現在 {wy[-1]:.1f}kg", (wx[-1], wy[-1]), textcoords="offset points",
                    xytext=(-6, -15 if going_down else 9), fontsize=9, color=color,
                    fontweight="bold", ha="right",
                    bbox=dict(boxstyle="round,pad=0.15", fc="white", ec="none", alpha=0.85))
    pad = max(0.6, (max(wy) - min(wy)) * 0.35)
    ax.set_ylim(min(wy) - pad, max(wy) + pad)
    ax.set_ylabel("体重 kg", fontsize=10)
    ax.tick_params(axis="y", labelsize=9)
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%-m/%-d"))
    ax.xaxis.set_major_locator(mdates.AutoDateLocator(minticks=3, maxticks=7))
    ax.tick_params(axis="x", labelsize=9)
    ax.spines["top"].set_visible(False)
    ax.grid(axis="y", alpha=0.25, zorder=0)
    fig.tight_layout()
    return fig_to_png(fig)


def _progress_block(progress, cid: str, charts: dict, good: bool) -> str:
    """カード内の「開始時 → 現在」の体重のグラフ。体重の記録が無ければ空。
    文章（開始時◯kg → 現在◯kg、食べ方の平均B）はオーナー指示 2026-11-12 で消した
    （「減量の推移はグラフでわかるので文章の記載は消していい」）。通算の変化は名前の横に出ている。"""
    if not progress:
        return ""
    try:
        charts[cid] = chart_progress(progress, good)
    except Exception as e:          # グラフが描けなくてもレポート本体は出す
        print(f"progress chart skipped: {e}")
        return ""
    return (f'\n      <img src="cid:{cid}" alt="推移" '
            f'style="width:100%;max-width:640px;display:block;margin:6px 0 10px;border-radius:6px">')


def _stat_cell(icon_label: str, value_html: str, sub: str) -> str:
    return (f'<td valign="top" style="width:33%;padding:8px 6px;background:#F9FAFB;border:1px solid #E5E7EB;'
            f'border-radius:8px;text-align:center">'
            f'<div style="font-size:13px;font-weight:800;color:#374151;white-space:nowrap">{icon_label}</div>'
            f'<div style="margin-top:2px;color:#111827;line-height:1.25">{value_html}</div>'
            f'<div style="margin-top:3px;font-size:11px;color:#9CA3AF;line-height:1.4">{sub}</div></td>')


def _big(num: str, unit: str = "", color: str = "#111827") -> str:
    return (f'<span style="font-size:26px;font-weight:900;color:{color};font-variant-numeric:tabular-nums">{num}</span>'
            f'<span style="font-size:14px;font-weight:800;color:{color}">{unit}</span>')


def _key_stats(member) -> str:
    """会員カードの「食事の記録・運動・タンパク質と野菜」を大きな文字の3つの枠で出す（オーナー指示 2026-11-12）。
    以前の小さな文字の3行（📝 食事の記録／🏃 運動（相殺したB）／🥗 食べた量）を置き換えた。
      ・食事の記録：直近7日の記録の回数（写真・文章・コピーご飯・B手入力）÷ 記録した日数（2026-10-18 の数え方のまま。写真の枚数ではない）
      ・運動：直近7日（昨日まで）の運動時間の1日平均（分。運動しなかった日も0分として7日で割る）
      ・タンパク質・野菜：直近7日（昨日まで）のうち記録が2回以上の日の1日平均
    データが無い枠は「—」。3つとも無ければ出さない（古いサーバーでも落ちない）。"""
    rate = member.get("record_rate") if isinstance(member.get("record_rate"), dict) else None
    ex = member.get("exercise") if isinstance(member.get("exercise"), dict) else None
    intake = member.get("intake") if isinstance(member.get("intake"), dict) else None
    if not (rate or ex or intake):
        return ""
    # 期間の書き方：通算（オーナー指示 2026-11-17：「1週間の結果ではなく通算の結果で」）。古いサーバーは直近◯日
    total_days = member.get("total_days")

    def period(d):
        return f"通算{total_days}日" if isinstance(total_days, int) else f"直近{d or 7}日"

    # 📝 食事の記録
    rpd = rate.get("records_per_day") if rate else None
    if isinstance(rpd, (int, float)):
        c = "#059669" if rpd >= 3 else ("#B45309" if rpd >= 2 else "#DC2626")
        rec = _big(f"{rpd:.1f}", "回", c)
        rec_sub = f'1日平均・{period(rate.get("days"))}'
    else:
        rec, rec_sub = _big("—"), f'{period(7)}の記録なし'

    # 🏃 運動
    mpd = ex.get("minutes_per_day") if ex else None
    if isinstance(mpd, (int, float)):
        exv = _big(f"{mpd:g}", "分", "#059669" if mpd > 0 else "#6B7280")
        notes = [f'1日平均・{period(ex.get("days"))}']
        if ex.get("sessions"):
            notes.append(f'＋時間なしの運動 {ex["sessions"]}回')
        if ex.get("unknown_days"):
            notes.append(f'内容不明 {ex["unknown_days"]}日')
        ex_sub = "<br>".join(notes)
    else:
        exv, ex_sub = _big("—"), "記録なし"

    # 🥗 タンパク質・野菜
    p = intake.get("protein_g") if intake else None
    v = intake.get("veg_g") if intake else None
    if isinstance(p, (int, float)) or isinstance(v, (int, float)):
        pv = (f'<div style="font-size:12px;font-weight:700;color:#6B7280">タンパク質 '
              f'{_big(f"{p:g}" if isinstance(p, (int, float)) else "—", "g")}</div>'
              f'<div style="font-size:12px;font-weight:700;color:#6B7280">野菜 '
              f'{_big(f"{v:g}" if isinstance(v, (int, float)) else "—", "g")}</div>')
        pv_sub = (f'1日平均・{period(intake.get("days"))}'
                  f'（記録{intake.get("min_meals", 2)}回以上の{intake.get("used_days", 0)}日）')
    else:
        pv, pv_sub = _big("—"), f'記録{(intake or {}).get("min_meals", 2)}回以上の日なし'

    return ('\n      <table cellpadding="0" cellspacing="4" border="0" width="100%" style="margin:2px 0 6px;border-collapse:separate">'
            '<tr>'
            + _stat_cell("📝 食事の記録", rec, rec_sub)
            + _stat_cell("🏃 運動", exv, ex_sub)
            + _stat_cell("🥗 タンパク質・野菜", pv, pv_sub)
            + '</tr></table>')


# 写真に添える時間帯の表示（app.py の _guess_meal_slot が返す値）
MEAL_SLOT_LABELS = ("朝", "昼", "夕", "間食")


WEEKDAYS_JA = "月火水木金土日"


def _esc(v) -> str:
    return str(v).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _chip(text: str, bg: str, fg: str) -> str:
    return (f'<span style="display:inline-block;padding:1px 9px;margin:0 4px 2px 0;border-radius:999px;'
            f'background:{bg};color:{fg};font-weight:800;white-space:nowrap">{text}</span>')


def _day_header(day: dict, target) -> str:
    """1日ぶんの見出し（オーナー指示 2026-10-24：1日ごとにB何回・食事記録何回・運動は何をしたかを
    ひと目で分かるように）。日付の横に 🍽B（運動で相殺したら 食事B − 運動 = 差し引き）・📝記録の回数・
    🏃運動の内容 を色つきの札で並べる。
      B   ：目標以内＝緑／超えた＝赤（目標が分からなければ灰色）
      記録：3回以上＝緑／2回＝黄／1回以下＝赤
      運動：した日＝青（内容が分からない古い記録は「内容未登録」）／しなかった日＝灰色
      🥗  ：その日のタンパク質・野菜の合計（オーナー指示 2026-12-05。色で良し悪しは付けない）"""
    try:
        d = datetime.date.fromisoformat(str(day.get("date"))[:10])
        date_lbl = f"{d.month}/{d.day}（{WEEKDAYS_JA[d.weekday()]}）"
    except ValueError:
        date_lbl = _esc(day.get("date") or "")

    food_b = float(day.get("food_b") or 0)
    ex_b = float(day.get("ex_b") or 0)
    net_b = float(day.get("net_b") if day.get("net_b") is not None else max(0.0, food_b - ex_b))
    b_txt = (f"🍽 B{food_b:g} − 🏃{ex_b:g} = B{net_b:g}" if ex_b > 0 else f"🍽 B{net_b:g}")
    if isinstance(target, (int, float)):
        ok = net_b <= target
        b_chip = _chip(b_txt + f"（目標{target:g}）", "#D1FAE5" if ok else "#FEE2E2", "#047857" if ok else "#B91C1C")
    else:
        b_chip = _chip(b_txt, "#E5E7EB", "#374151")

    n = int(day.get("meal_count") or 0)
    if n >= 3:
        rec_chip = _chip(f"📝 記録 {n}回", "#D1FAE5", "#047857")
    elif n == 2:
        rec_chip = _chip(f"📝 記録 {n}回", "#FEF3C7", "#92400E")
    else:
        rec_chip = _chip(f"📝 記録 {n}回", "#FEE2E2", "#B91C1C")

    # タンパク質・野菜（オーナー指示 2026-12-05：「ここにタンパク質と野菜の摂取量も出して」）。古いサーバーで無ければ出さない
    p, v = day.get("protein_g"), day.get("veg_g")
    pv_chip = ""
    if isinstance(p, (int, float)) or isinstance(v, (int, float)):
        pv = "・".join(x for x in (
            f"タンパク質 {p:g}g" if isinstance(p, (int, float)) else "",
            f"野菜 {v:g}g" if isinstance(v, (int, float)) else "") if x)
        pv_chip = _chip(f"🥗 {pv}", "#FFFFFF", "#374151")

    items = day.get("exercises")
    if ex_b > 0 or items:
        what = "・".join(_esc(x) for x in items) if items else "内容未登録"
        ex_chip = _chip(f"🏃 {what}" + (f"（−{ex_b:g}B）" if ex_b > 0 else ""), "#DBEAFE", "#1D4ED8")
    else:
        ex_chip = _chip("🏃 運動なし", "#FFFFFF", "#9CA3AF")

    return (f'<div style="margin:12px 0 6px;padding:6px 10px;background:#F3F4F6;border-radius:8px;'
            f'font-size:12px;line-height:1.9">'
            f'<b style="font-size:14px;color:#111827;margin-right:8px">{date_lbl}</b>'
            f'{b_chip}{rec_chip}{pv_chip}{ex_chip}</div>')


def _total_change_chip(member: dict) -> str:
    """カード見出しの体重の変化。開始時（最初に体重を記録した日）からの通算で出す
    （オーナー指示 2026-11-08：「減量幅などの体重変化は30日ではなく、初期からの変化を記入して」）。
    色は通算の増減で決める（減った＝緑・増えた＝赤）。体重の記録が1回だけなら「通算 —」。"""
    pr = member.get("progress") or {}
    ch = pr.get("total_change_kg")
    if pr.get("weight_records", 0) < 2 or not isinstance(ch, (int, float)):
        return '<span style="color:#9CA3AF;margin-left:8px">通算 —</span>'
    c = "#059669" if ch < 0 else ("#DC2626" if ch > 0 else "#6B7280")
    s = f"{ch:+.1f} kg" if ch else "±0.0 kg"
    pct = pr.get("total_change_pct")
    pct_s = f"（{pct:+.1f}%）" if isinstance(pct, (int, float)) and ch else ""
    return f'<span style="color:{c};margin-left:8px">通算 {s}{pct_s}</span>'


# 記録の回数も B と同じ重みで評価する（オーナー指示 2026-11-24）。アプリの採点（RECORD_TARGET_PER_DAY）と同じ回数で満点。
RECORD_TARGET_PER_DAY = 4


def _overall_badge(member: dict) -> str:
    """名前の横の小さな評価（◎○△）。通算平均Bと1日の記録回数を同じ重み（半々）で見る。
    B：目標以内＝100・超え＝50（アプリの採点と同じ）／記録：1日 RECORD_TARGET_PER_DAY 回で100。
    平均 90以上＝◎・70以上＝○・それ未満＝△。どちらかの数字が無ければ出さない。"""
    avg_b = member.get("avg_b_total")
    if not isinstance(avg_b, (int, float)):
        avg_b = member.get("avg_b_7d")
    target = member.get("b_target")
    rate = member.get("record_rate") if isinstance(member.get("record_rate"), dict) else {}
    rpd = rate.get("records_per_day")
    if not all(isinstance(x, (int, float)) for x in (avg_b, target, rpd)):
        return ""
    b_pct = 100 if avg_b <= target else 50
    r_pct = min(100.0, max(0.0, rpd) / RECORD_TARGET_PER_DAY * 100)
    total = (b_pct + r_pct) / 2
    mark, color = (("◎", "#059669") if total >= 90 else
                   ("○", "#B45309") if total >= 70 else ("△", "#DC2626"))
    return (f'<span style="font-size:11px;font-weight:800;color:{color};margin-left:8px">'
            f'評価 {mark}（B＋記録）</span>')


def _photo_card(member: dict, cid_prefix: str, charts: dict, good: bool, budget: int = MAX_PHOTOS_TOTAL) -> str:
    """会員1人ぶんの写真カード（名前・体重変化・その人の写真すべて）を組み立てる。
    budget は「セクション全体であと何枚載せられるか」。"""
    color = "#10B981" if good else "#EF4444"
    change_html = _total_change_chip(member)
    # 平均Bは開始時からの通算（オーナー指示 2026-11-17）。古いサーバー（avg_b_total が無い）なら直近7日
    avg_b = member.get("avg_b_total")
    prefix = "通算平均"
    if not isinstance(avg_b, (int, float)):
        avg_b, prefix = member.get("avg_b_7d"), "平均"
    target = member.get("b_target")
    b_str = f"{prefix} {avg_b:.1f} B/日" if isinstance(avg_b, (int, float)) else "Bカウント —"
    if isinstance(target, (int, float)):
        b_str += f"（目標 {target:.0f} 以内）"

    # 写真は1行3枚で折り返す（枚数に制限を設けず全部載せる／オーナー指示 2026-09-23）
    PER_ROW = 3
    # 1日ごとの要約があれば、写真を日ごとにまとめて見出しに B・記録の回数・運動を出す（2026-10-24）。
    # 古いサーバー（days が無い）のときは、これまでどおり写真ごとに「この日の合計」を添える。
    days = [d for d in (member.get("days") or []) if isinstance(d, dict) and d.get("date")]
    cells = []
    cell_dates = []
    for i, ph in enumerate(member.get("photos") or []):
        if len(cells) >= budget:
            break
        png = _decode_photo(ph.get("src") or "")
        if not png:
            continue
        cid = f"{cid_prefix}_{i}"
        charts[cid] = png
        b = ph.get("b_count")
        b_lbl = f"B {b:g}" if isinstance(b, (int, float)) else "B —"
        p = ph.get("protein_g")
        v = ph.get("veg_g")
        sub = " / ".join(x for x in [
            b_lbl,
            f"P {p:g}g" if isinstance(p, (int, float)) else "",
            f"野菜 {v:g}g" if isinstance(v, (int, float)) else "",
        ] if x)
        foods = (ph.get("foods") or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        day_b = ph.get("day_b_count")
        # 写真の幅が狭いので「この日の合計」は日付の次の行に置く（途中で折り返さないように）
        day_lbl = f"<br>この日の合計 B{day_b:g}" if isinstance(day_b, (int, float)) else ""
        # 運動でBを相殺した日は、その分と差し引き後のBも添える（オーナー指示 2026-10-15）
        day_ex = ph.get("day_ex_b")
        if day_lbl and isinstance(day_ex, (int, float)) and day_ex > 0:
            day_lbl += (f'<br><span style="color:#059669">🏃運動 −{day_ex:g} → '
                        f'B{max(0.0, day_b - day_ex):g}</span>')
        # 朝・昼・夕・間食（記録した時刻と中身からの推測。分からない写真には付けない）
        slot = ph.get("meal_slot")
        slot_lbl = f'<b class="ps">{slot}</b> ' if slot in MEAL_SLOT_LABELS else ""
        if days:
            # 日付・この日の合計・運動は見出しに出すので、写真の下は「その食事」のことだけ
            head = f"{slot_lbl}<br>" if slot_lbl else ""
        else:
            head = f'{slot_lbl}{ph.get("date", "")}{day_lbl}<br>'
        cells.append(
            f'<td class="pc"><img src="cid:{cid}" alt="meal" class="pi">'
            f'<div class="pt">{head}'
            f'<b class="{"pg" if good else "pb"}">{sub}</b><br>'
            f'<span class="pf">{foods}</span></div></td>'
        )
        cell_dates.append(str(ph.get("date") or "")[:10])
    if not cells:
        return ""

    # 開始時 → 現在 の推移（写真のあるカードにだけ付ける＝使わない画像を添付しない）
    progress_html = _progress_block(member.get("progress"), f"{cid_prefix}_progress", charts, good)

    def _rows(cells):
        """1行3枚で折り返す（横にはみ出さないように）。"""
        return "".join(f"<tr>{''.join(cells[i:i + PER_ROW])}</tr>" for i in range(0, len(cells), PER_ROW))

    if days:
        by_date = {}
        for dt, c in zip(cell_dates, cells):
            by_date.setdefault(dt, []).append(c)
        target = member.get("b_target")
        blocks = []
        shown = set()
        for day in days:
            dt = str(day["date"])[:10]
            shown.add(dt)
            cs = by_date.get(dt) or []
            body = (f'<table cellpadding="0" cellspacing="0" border="0">{_rows(cs)}</table>' if cs else
                    '<div style="font-size:11px;color:#9CA3AF;margin:0 0 6px 4px">'
                    '写真なし（文章・コピーご飯などで記録）</div>')
            blocks.append(_day_header(day, target) + body)
        # 要約の無い日の写真（ふつうは無い）も落とさずに載せる
        for dt in sorted({d for d in cell_dates if d not in shown}, reverse=True):
            blocks.append(f'<div style="margin:12px 0 6px;font-size:13px;font-weight:800;color:#111827">{_esc(dt)}</div>'
                          f'<table cellpadding="0" cellspacing="0" border="0">{_rows(by_date[dt])}</table>')
        photos_html = "".join(blocks)
    else:
        photos_html = f'<table cellpadding="0" cellspacing="0" border="0">{_rows(cells)}</table>'
    name = str(member.get("name") or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return f"""
    <div style="margin-bottom:14px;padding:10px 12px;background:#fff;border:1px solid #E5E7EB;border-left:4px solid {color};border-radius:8px">
      <div style="font-size:13px;font-weight:800;color:#374151;margin-bottom:8px">
        {name}
        {change_html}
        <span style="font-size:11px;color:#9CA3AF;font-weight:600;margin-left:8px">{b_str}</span>{_overall_badge(member)}
        <span style="font-size:11px;color:#9CA3AF;font-weight:600;margin-left:8px">掲載 {len(cells)}枚</span>
      </div>{_key_stats(member)}{progress_html}
      {photos_html}
    </div>"""


def _photo_section(photos: dict, charts: dict) -> str:
    """「実際の食事写真」セクション。数字よりも先に、目で見て違いが分かるように最上部へ置く。
    写真が1枚も取れなかった日は、セクションごと省略する。"""
    if not photos:
        return ""
    good = photos.get("good") or []
    bad  = photos.get("bad") or []
    days = photos.get("photo_days", 7)

    # 枚数は制限しないが、セクション全体の上限だけは守る（Gmailの本文切れ防止）
    def _cards(members, prefix, is_good):
        out = ""
        for i, mem in enumerate(members):
            left = MAX_PHOTOS_TOTAL - len(charts)
            if left <= 0:
                break
            out += _photo_card(mem, f"{prefix}{i}", charts, is_good, left)
        return out

    good_html = _cards(good, "ph_good", True)
    bad_html  = _cards(bad, "ph_bad", False)
    if not good_html and not bad_html:
        return ""

    blocks = ""
    if good_html:
        blocks += f"""
      <div style="margin-bottom:6px">
        <div style="font-size:13px;font-weight:800;color:#059669;margin-bottom:8px">
          ✅ 減量が順調な会員の食事（写真は直近{days}日）
        </div>
        {good_html}
      </div>"""
    else:
        blocks += """
      <div style="font-size:12px;color:#9CA3AF;margin-bottom:10px">
        減量が順調な会員の写真は、今回は見つかりませんでした。
      </div>"""
    if bad_html:
        blocks += f"""
      <div>
        <div style="font-size:13px;font-weight:800;color:#DC2626;margin:14px 0 8px">
          ⚠️ 減量が進んでいない会員の食事（写真は直近{days}日）
        </div>
        {bad_html}
      </div>"""
    else:
        blocks += """
      <div style="font-size:12px;color:#9CA3AF;margin-top:10px">
        減量が進んでいない会員の写真は、今回は見つかりませんでした。
      </div>"""

    return f"""
    <div class="section" style="background:#F9FAFB;border:1px solid #E5E7EB;border-radius:12px;padding:16px 18px">
      <h2>🍽️ 実際の食事写真｜順調な人 vs 進んでいない人</h2>
      <div style="font-size:11px;color:#9CA3AF;line-height:1.6;margin-bottom:12px">
        開始時からの通算の体重変化で「順調／進んでいない」に分けた、減量希望の会員の実際の記録です（数字はすべて開始時からの通算。写真は直近の分）。
        <b>この内容は会員の食事写真を含むため、オーナー限定</b>（このメールの宛先のみ）です。
        ※{REPORT_ABSENT_DAYS}日以上まったく記録がない会員は対象外です。
        ※順調な人はしばらく載っていない人から順に、進んでいない人は毎日ランダムに選んでいます。
        ※「評価 ◎○△」は通算平均Bと1日の記録回数を同じ重みで見たもの（Bは目標以内、記録は1日{RECORD_TARGET_PER_DAY}回で満点）。
      </div>
      {blocks}
    </div>
    """


# 「AI減量コーチ｜今日の提案」はオーナー指示（2026-09-30）でレポートから削除した。
# 中身が役に立たないうえ、載せるたびにAIを呼んで費用もかかっていたため。戻さないこと。
def _sweet_rule_section(sr, weekly=False) -> str:
    """🍬 お菓子・スイーツ・ジュースの特別ルールが、昨日何人に適用されたか（オーナー依頼 2026-10-07）。
    ルールは1人1日1回まで（その日の合計が100〜200kcalで+0.5、200kcal超で+1）なので、
    適用人数＝適用回数。直近7日の推移も小さな表で並べる。人数だけで名前は出さない。"""
    if not sr or not sr.get("day"):
        return ""
    day = sr["day"]
    half_k, full_k = sr.get("half_kcal", 120), sr.get("full_kcal", 200)
    if weekly:
        # 週次レポート（2026-12-27〜）：7日間ののべ人数（1人1日1回まで＝のべ人数＝適用回数）
        trend = [t for t in (sr.get("trend") or []) if t.get("measured")]
        day = {"measured": sum(t["measured"] for t in trend), "applied": sum(t["applied"] for t in trend),
               "half": sum(t["half"] for t in trend), "full": sum(t["full"] for t in trend)}
        day["rate"] = round(day["applied"] / day["measured"] * 100) if day["measured"] else None
    unit = "人日" if weekly else "人"
    who = "この1週間に適用された（のべ）" if weekly else "特別ルールが適用された人"
    if not day.get("measured"):
        body = """<div style="font-size:13px;color:#6B7280;line-height:1.7">
          まだ集計できるデータがありません（この集計は導入日以降の記録から数えます）。</div>"""
    else:
        rate = day.get("rate")
        rate_str = f"{rate}%" if rate is not None else "—"
        body = f"""
      <div class="kpi-row">
        <div class="kpi">
          <div class="kpi-lbl">{who}</div>
          <div class="kpi-val" style="font-size:24px">{day['applied']}{unit}</div>
          <div class="kpi-sub">記録した{day['measured']}{unit}中・{rate_str}</div>
        </div>
        <div class="kpi">
          <div class="kpi-lbl">＋0.5（合計{half_k}〜{full_k}kcal）</div>
          <div class="kpi-val" style="font-size:22px;color:#F59E0B">{day['half']}{unit}</div>
          <div class="kpi-sub">&nbsp;</div>
        </div>
        <div class="kpi">
          <div class="kpi-lbl">＋1（合計{full_k}kcal超）</div>
          <div class="kpi-val" style="font-size:22px;color:#EF4444">{day['full']}{unit}</div>
          <div class="kpi-sub">&nbsp;</div>
        </div>
      </div>"""
    rows = ""
    for t in sr.get("trend") or []:
        md = t["date"][5:].replace("-", "/")
        if t.get("measured"):
            cells = (f"<td style='padding:5px 6px;text-align:center;font-weight:800'>{t['applied']}人</td>"
                     f"<td style='padding:5px 6px;text-align:center;color:#F59E0B'>{t['half']}</td>"
                     f"<td style='padding:5px 6px;text-align:center;color:#EF4444'>{t['full']}</td>"
                     f"<td style='padding:5px 6px;text-align:center;color:#6B7280'>{t['measured']}人</td>")
        else:
            # 記録はあるが導入前の日＝未計測／そもそも記録が無い日＝記録なし
            lbl = "未計測" if t.get("recorded") else "記録なし"
            cells = f"<td colspan='4' style='padding:5px 6px;text-align:center;color:#9CA3AF'>{lbl}</td>"
        rows += f"<tr style='border-bottom:1px solid #F3F4F6'><td style='padding:5px 6px'>{md}</td>{cells}</tr>"
    table = f"""
      <table style="width:100%;border-collapse:collapse;font-size:12px;margin-top:10px">
        <tr style="border-bottom:2px solid #E5E7EB;color:#6B7280">
          <th style="padding:5px 6px;text-align:left">日付</th><th style="padding:5px 6px">適用</th>
          <th style="padding:5px 6px">＋0.5</th><th style="padding:5px 6px">＋1</th>
          <th style="padding:5px 6px">記録した人</th>
        </tr>{rows}
      </table>""" if rows else ""
    trend_all = sr.get("trend") or []
    period = (f"{_md(trend_all[0]['date'])}〜{_md(trend_all[-1]['date'])}" if weekly and trend_all else sr["date"])
    return f"""
    <div class="section">
      <h2>🍬 お菓子・スイーツ・ジュースの特別ルール（{period}）</h2>
      {body}{table}
      <div style="font-size:11px;color:#9CA3AF;margin-top:6px;line-height:1.6">
        ※ 1回ではB0だったお菓子・スイーツ・ジュースの1日の合計で判定。<b>1人1日1回まで</b>なので、適用人数＝適用回数です。{"「人日」は7日間ののべ人数です。" if weekly else ""}
      </div>
    </div>"""


def _mame_points_section(mp, recorders=None, weekly=False) -> str:
    """🎁 こまめポイント（こまめ記録ポイント）を昨日何人が獲得したか（オーナー指示 2026-10-17）。
    朝・昼・夜の3回とも、その時間帯のうちに記録できた人が1日1ポイント。
    2026-10-24：呼び名を「まめポイント」→「こまめポイント」に。累計ポイントの上位5人（名前つき）を追加。"""
    if not mp:
        return ""
    earned = mp.get("earned", 0)
    rate = f"記録した{recorders}人中・{round(earned / recorders * 100)}%" if recorders else "&nbsp;"
    earned_lbl, earned_unit = "昨日こまめポイントを獲得した人", "人"
    trend_all = mp.get("trend") or []
    head_date = mp.get("date", "")
    if weekly:
        # 週次レポート（2026-12-27〜）：7日間に獲得されたポイントの合計（1人1日1ポイント＝のべ人数）
        earned = sum(t.get("earned", 0) for t in trend_all)
        rate = "1人1日1ポイントまで"
        earned_lbl, earned_unit = "この1週間に獲得されたポイント", "pt"
        if trend_all:
            head_date = f"{_md(trend_all[0]['date'])}〜{_md(trend_all[-1]['date'])}"
    rows = "".join(
        f"<tr style='border-bottom:1px solid #F3F4F6'><td style='padding:5px 6px'>{t['date'][5:].replace('-', '/')}</td>"
        f"<td style='padding:5px 6px;text-align:center;font-weight:800;color:#7C5CE0'>{t['earned']}人</td></tr>"
        for t in mp.get("trend") or [])
    table = f"""
      <table style="width:100%;border-collapse:collapse;font-size:12px;margin-top:10px">
        <tr style="border-bottom:2px solid #E5E7EB;color:#6B7280">
          <th style="padding:5px 6px;text-align:left">日付</th><th style="padding:5px 6px">獲得した人</th>
        </tr>{rows}
      </table>""" if rows else ""
    medal = {1: "🥇", 2: "🥈", 3: "🥉"}
    top_rows = "".join(
        f"<tr style='border-bottom:1px solid #F3F4F6'>"
        f"<td style='padding:6px;font-weight:800;white-space:nowrap'>{medal.get(t['rank'], '')}{t['rank']}位</td>"
        f"<td style='padding:6px;font-weight:700'>{html_escape(str(t.get('name', '')))}</td>"
        f"<td style='padding:6px;text-align:center;font-weight:900;color:#7C5CE0'>{t['points']}pt</td>"
        f"<td style='padding:6px;text-align:center;color:#6B7280'>+{t.get('week', 0)}</td></tr>"
        for t in mp.get("top") or [])
    top_table = f"""
      <h3 style="font-size:14px;margin:16px 0 6px;color:#374151">🏆 こまめポイント 上位5人（累計）</h3>
      <table style="width:100%;border-collapse:collapse;font-size:13px">
        <tr style="border-bottom:2px solid #E5E7EB;color:#6B7280;font-size:12px">
          <th style="padding:6px;text-align:left">順位</th><th style="padding:6px;text-align:left">名前</th>
          <th style="padding:6px">累計</th><th style="padding:6px">直近7日</th>
        </tr>{top_rows}
      </table>""" if top_rows else ""
    return f"""
    <div class="section">
      <h2>🎁 こまめポイント（{head_date}）</h2>
      <div class="kpi-row">
        <div class="kpi">
          <div class="kpi-lbl">{earned_lbl}</div>
          <div class="kpi-val" style="font-size:24px;color:#7C5CE0">{earned}{earned_unit}</div>
          <div class="kpi-sub">{rate}</div>
        </div>
        <div class="kpi">
          <div class="kpi-lbl">{mp.get('goal', 10)}ポイント達成（累計）</div>
          <div class="kpi-val" style="font-size:22px">{mp.get('unlocked', 0)}人</div>
          <div class="kpi-sub">特別メッセージが見られる人</div>
        </div>
        <div class="kpi">
          <div class="kpi-lbl">1ポイント以上持っている人</div>
          <div class="kpi-val" style="font-size:22px">{mp.get('holders', 0)}人</div>
          <div class="kpi-sub">累計</div>
        </div>
      </div>{top_table}{table}
      <div style="font-size:11px;color:#9CA3AF;margin-top:6px;line-height:1.6">
        ※ 朝（4時〜10時半）・昼（10時半〜16時）・夜（16時〜24時）の3回とも、その時間帯のうちに記録できた人が1日1ポイント。
        上位5人は累計ポイントの多い順（同点は直近7日に多く獲得した人を上に）。
      </div>
    </div>"""


def _md(date_str) -> str:
    """2026-12-21 → 12/21"""
    s = str(date_str or "")
    return s[5:].replace("-", "/") if len(s) >= 10 else s


def report_period(data: dict) -> str:
    """週次レポートの対象期間（例：12/21〜12/27）。週のまとめを返さない古いサーバーでは対象日だけ。"""
    wk = data.get("weekly") or {}
    if wk.get("start") and wk.get("end"):
        return f"{_md(wk['start'])}〜{_md(wk['end'])}"
    return str(data.get("report_date") or "")


def _num(v) -> str:
    return "—" if v is None else f"{v:,}"


def _usage_section(data: dict) -> str:
    """📊 1. 利用統計 & 食事記録（この1週間）。週次レポート（2026-12-27〜）は直近7日の合計・実人数。
    週のまとめ（weekly）が無い古いサーバーでは、従来の前日の数字を出す。"""
    wk = data.get("weekly")
    meal = data.get("meal_summary") or {}
    if wk:
        title = f"この1週間（{report_period(data)}）"
        users, users_lbl = wk.get("users"), "使った人（実人数）"
        analyses, cost = wk.get("analyses"), wk.get("est_cost_jpy")
        records, recorders = wk.get("records"), wk.get("recorders")
        breakdown = f"操作：📸{_num(wk.get('photo'))} / 📝{_num(wk.get('text'))} / 🍚コピー{_num(wk.get('copy'))}"
        per_day = (f"記録は1日平均 {wk['records'] / wk['days']:.0f}件" if wk.get("days") and records is not None else "&nbsp;")
    else:
        title = str(data.get("report_date") or "")
        users, users_lbl = data.get("daily_users"), "デイリー利用者数"
        analyses, cost = data.get("daily_analyses"), data.get("est_cost_jpy")
        records, recorders = meal.get("count"), meal.get("users")
        breakdown = f"📸{meal.get('photo', 0)} / 📝{meal.get('text', 0)}"
        per_day = "&nbsp;"
    cost_str = "—" if cost is None else f"¥{cost:,}"
    return f"""
    <!-- ① 利用統計 -->
    <div class="section">
      <h2>📊 1. 利用統計 &amp; 食事記録（{title}）</h2>
      <div class="kpi-row">
        <div class="kpi">
          <div class="kpi-lbl">{users_lbl}</div>
          <div class="kpi-val">{_num(users)}</div>
          <div class="kpi-sub">ユーザー</div>
        </div>
        <div class="kpi">
          <div class="kpi-lbl">食事分析回数</div>
          <div class="kpi-val">{_num(analyses)}</div>
          <div class="kpi-sub">（写真＋テキスト合計）</div>
        </div>
        <div class="kpi">
          <div class="kpi-lbl">推定API費用</div>
          <div class="kpi-val">{cost_str}</div>
          <div class="kpi-sub">¥{data.get('cost_per_analysis', 0)}/回</div>
        </div>
      </div>
      <div style="margin-top:16px">
        <div style="font-size:12px;font-weight:700;color:#6B7280;margin-bottom:6px">
          食事記録（📸=写真 / 📝=テキスト / 🍚=コピーご飯）
        </div>
        <div class="kpi-row">
          <div class="kpi">
            <div class="kpi-lbl">記録件数</div>
            <div class="kpi-val" style="font-size:22px">{_num(records)}</div>
            <div class="kpi-sub">{breakdown}</div>
          </div>
          <div class="kpi">
            <div class="kpi-lbl">記録した人数</div>
            <div class="kpi-val" style="font-size:22px">{_num(recorders)}</div>
            <div class="kpi-sub">{per_day}</div>
          </div>
        </div>
      </div>
    </div>"""


def build_html(data: dict, credit=None, photo_section="", revenue=None) -> str:
    rdate = data["report_date"]
    meal  = data["meal_summary"]
    wk = data.get("weekly") or {}
    period = report_period(data)
    now_str = datetime.datetime.now(JST).strftime("%Y-%m-%d %H:%M JST")

    # 体重・Bカウント直近値
    b_avg_latest = next((v for v in reversed(data["b_avg_trend"]) if v is not None), None)
    w_avg_latest = next((v for v in reversed(data["w_avg_trend"]) if v is not None), None)
    b_latest_str = f"{b_avg_latest:.1f} B" if b_avg_latest is not None else "—"
    w_latest_str = f"{w_avg_latest:.1f} kg" if w_avg_latest is not None else "—"

    # 減量希望者の平均減量実績（初回記録 vs 最新記録、全期間）
    loss_avg = data.get("weight_loss_avg_kg")
    loss_users = data.get("weight_loss_users", 0)
    if loss_avg is None:
        loss_avg_str = "—"
    elif loss_avg >= 0:
        loss_avg_str = f"{loss_avg:.1f} kg 減"
    else:
        loss_avg_str = f"{abs(loss_avg):.1f} kg 増"

    # 全体平均Bカウント（直近30日・1人1日あたり）
    b_overall = data.get("b_overall_avg")
    b_overall_str = f"{b_overall:.1f}" if b_overall is not None else "—"

    # 栄養素の平均（直近30日・1人1日あたり）
    nut = data.get("nutrition") or {}
    def _g(v):
        return f"{v:.0f}g" if v is not None else "—"
    protein_avg_str = _g(nut.get("protein_avg"))
    veg_avg_str     = _g(nut.get("veg_avg"))
    if nut.get("fruit_avg") is not None:
        fruit_avg_str, fruit_sub = _g(nut.get("fruit_avg")), f"計測{nut.get('fruit_days', 0)}人日"
    else:
        fruit_avg_str, fruit_sub = "収集中", "解析データに果物計測を追加済み"

    # ④ 減量希望者：成功群 vs 失敗群のテーブル
    csc = data.get("cut_success_compare") or {}
    cov = csc.get("coverage") or {}
    def _fmt(v, unit="", nd=1):
        return f"{v:,.{nd}f}{unit}" if v is not None else "—"
    cut_rows = ""
    for key, label, unit, nd in CUT_COMPARE_METRICS:
        r = _cut_metric(csc, key)
        ok = (r.get("loss") or {}).get("mean")
        ng = (r.get("gain") or {}).get("mean")
        diff = r.get("diff")
        if diff is None:
            diff_str = "—"
        else:
            diff_str = ("+" if diff > 0 else "−") + _fmt(abs(diff), unit, nd)
            if r.get("significant"):
                diff_str += " ＊"
        cut_rows += f"""
        <tr style="border-bottom:1px solid #F3F4F6">
          <td style="padding:8px;font-weight:700;color:#374151">{label}</td>
          <td style="padding:8px;text-align:center;font-weight:800;color:#10B981">{_fmt(ok, unit, nd)}</td>
          <td style="padding:8px;text-align:center;font-weight:800;color:#6B7280">{_fmt(ng, unit, nd)}</td>
          <td style="padding:8px;text-align:center;font-weight:800;color:#374151">{diff_str}</td>
        </tr>"""
    # 記録のしかた（写真の枚数・間食など）の比較（オーナー指摘 2026-10-07：
    # 「失敗群の方がカロリーが少ないのはおかしい。写真をアップしていないのでは？」の検証）
    rec = csc.get("record") or {}

    def _rec_rows(results):
        rows = ""
        for r in results or []:
            nd, unit = r.get("digits", 1), r.get("unit", "")
            ok = (r.get("loss") or {}).get("mean")
            ng = (r.get("gain") or {}).get("mean")
            diff = r.get("diff")
            if diff is None:
                diff_str = "—"
            elif round(abs(diff), nd) == 0:
                diff_str = "±0"
            else:
                diff_str = ("+" if diff > 0 else "−") + _fmt(abs(diff), unit, nd)
                if r.get("significant"):
                    diff_str += " ＊"
            rows += f"""
        <tr style="border-bottom:1px solid #F3F4F6">
          <td style="padding:8px;font-weight:700;color:#374151">{r.get('label', '')}
            <div style="font-size:11px;font-weight:400;color:#9CA3AF">{r.get('per') or ''}</div></td>
          <td style="padding:8px;text-align:center;font-weight:800;color:#10B981">{_fmt(ok, unit, nd)}</td>
          <td style="padding:8px;text-align:center;font-weight:800;color:#6B7280">{_fmt(ng, unit, nd)}</td>
          <td style="padding:8px;text-align:center;font-weight:800;color:#374151">{diff_str}</td>
        </tr>"""
        return rows

    rec_rows = _rec_rows(rec.get("results"))
    # 朝・昼・夕・間食の比較（オーナー質問 2026-10-12「体感的に夕食の写真が上がっていない気がする」）
    slot_rows = _rec_rows(rec.get("slot_results"))
    if rec_rows:
        rec_html = f"""
      <h3 style="font-size:14px;margin:18px 0 6px;color:#374151">📷 記録のしかたの違い
        <span style="font-weight:400;color:#6B7280">（成功群 {rec.get('loss_n', 0)}名／失敗群 {rec.get('gain_n', 0)}名）</span></h3>
      <table style="width:100%;border-collapse:collapse;font-size:13px;margin-bottom:6px">
        <tr style="border-bottom:2px solid #E5E7EB;color:#6B7280">
          <th style="padding:8px;text-align:left">項目</th>
          <th style="padding:8px">成功群</th>
          <th style="padding:8px">失敗群</th>
          <th style="padding:8px">差（成功−失敗）</th>
        </tr>{rec_rows}
      </table>
      <div style="font-size:11px;color:#9CA3AF">
        ※ 記録漏れそのものを見るため、こちらは3食未満の日も含めて数えています（直近60日）。
        「間食・追加の記録」は朝（4〜10時）・昼（10〜16時）・晩（16〜翌4時）の各時間帯で2件目以降の記録の数。
        写真の枚数は「写真で記録」した回数です。
      </div>"""
        if slot_rows:
            rec_html += f"""
      <h3 style="font-size:14px;margin:18px 0 6px;color:#374151">🍽 朝・昼・夕・間食の記録のしかた</h3>
      <table style="width:100%;border-collapse:collapse;font-size:13px;margin-bottom:6px">
        <tr style="border-bottom:2px solid #E5E7EB;color:#6B7280">
          <th style="padding:8px;text-align:left">項目</th>
          <th style="padding:8px">成功群</th>
          <th style="padding:8px">失敗群</th>
          <th style="padding:8px">差（成功−失敗）</th>
        </tr>{slot_rows}
      </table>
      <div style="font-size:11px;color:#9CA3AF">
        ※ 1件でも記録した日のうち、その時間帯に記録があった日の割合（直近60日・会員ごとに出して平均）。記録は写真・文章・コピーご飯のどれでも数えます。
        「間食」は同じ時間帯に2件目以降の記録があった日。差は％の差（ポイント）です。
      </div>"""
    else:
        rec_html = ""
    cut_n_ok, cut_n_ng = cov.get("loss_n", 0), cov.get("gain_n", 0)
    cut_note = ("※ 人数が少ないため参考値です。" if cov.get("small_sample") else "")

    # Claude API クレジット状況（取得できなくてもレポートは出す）
    credit_section = _credit_section(credit or {"status": "error", "message":
                                                "クレジット情報を取得できませんでした。"},
                                     wk.get("est_cost_jpy") if wk.get("est_cost_jpy") is not None
                                     else (data.get("est_cost_jpy") or 0))

    return f"""<!DOCTYPE html>
<html lang="ja">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
  body{{margin:0;padding:0;background:#F3F4F6;font-family:-apple-system,'Helvetica Neue',Arial,sans-serif}}
  .wrap{{max-width:680px;margin:0 auto;padding:20px}}
  .header{{background:linear-gradient(135deg,#FF6B35,#e55a25);color:#fff;border-radius:14px 14px 0 0;padding:24px 28px}}
  .header h1{{margin:0;font-size:20px;font-weight:900}}
  .header p{{margin:6px 0 0;font-size:13px;opacity:.88}}
  .body{{background:#fff;padding:24px 28px;border-radius:0 0 14px 14px}}
  .section{{margin-bottom:28px}}
  h2{{font-size:14px;font-weight:800;color:#374151;border-left:4px solid #FF6B35;padding-left:10px;margin:0 0 14px}}
  .kpi-row{{display:flex;gap:12px;flex-wrap:wrap;margin-bottom:4px}}
  .kpi{{flex:1;min-width:130px;background:#F9FAFB;border-radius:10px;padding:14px;text-align:center}}
  .kpi-lbl{{font-size:11px;color:#6B7280;font-weight:700;margin-bottom:4px}}
  .kpi-val{{font-size:26px;font-weight:900;color:#FF6B35;line-height:1}}
  .kpi-sub{{font-size:11px;color:#9CA3AF;margin-top:3px}}
  img.chart{{width:100%;max-width:640px;border-radius:10px;margin:6px 0;display:block}}
  /* 食事写真ギャラリー：枚数を制限せず全部載せるため、1枚あたりのHTMLを短くして
     Gmailの本文サイズ制限（約102KB・超えると途中で切られる）に余裕を持たせる */
  td.pc{{padding:0 6px 12px 0;vertical-align:top;width:150px}}
  img.pi{{width:150px;height:150px;object-fit:cover;border-radius:8px;display:block;border:1px solid #E5E7EB}}
  .pt{{font-size:10px;color:#6B7280;margin-top:4px;line-height:1.5}}
  .pg{{color:#10B981}}
  .pb{{color:#EF4444}}
  .pf{{color:#9CA3AF}}
  .ps{{display:inline-block;padding:0 6px;border-radius:8px;background:#374151;color:#fff;font-weight:700}}
  .footer{{margin-top:20px;font-size:11px;color:#9CA3AF;text-align:center}}
  a{{color:#FF6B35}}
</style>
</head>
<body>
<div class="wrap">
  <div class="header">
    <h1>🏋️ ABダイエット 週次レポート</h1>
    <p>対象期間: {period} &nbsp;|&nbsp; 配信: {now_str}</p>
  </div>
  <div class="body">

    <!-- 最上部：APIコストのカード（この1週間／今月／1日あたり）。残高・残り日数はオーナー指示 2026-10-03 で外した -->
    {credit_section}

    <!-- 実際の食事写真（オーナー指示 2026-09-22：文章より先に、目で見て分かるように） -->
    {photo_section}

    <!-- 「Claude Code に頼める改善案」はオーナー指示（2026-10-01）でレポートから外した。
         毎回の提案の質が低く、読む時間の無駄になっていたため。戻さないこと。 -->

    {_usage_section(data)}

    <!-- 🍬 お菓子・スイーツ・ジュースの特別ルールの適用人数（オーナー依頼 2026-10-07） -->
    {_sweet_rule_section(data.get("sweet_rule"), weekly=bool(wk))}

    <!-- 🎁 こまめポイントを昨日何人が獲得したか・上位5人（オーナー指示 2026-10-17／10-24） -->
    {_mame_points_section(data.get("mame_points"), meal.get("users"), weekly=bool(wk))}

    <!-- ② 体重・Bカウント・運動 推移 -->
    <div class="section">
      <h2>⚖️ 2. 体重 &amp; Bカウント &amp; 運動 推移</h2>
      <div class="kpi-row">
        <div class="kpi">
          <div class="kpi-lbl">全体平均Bカウント</div>
          <div class="kpi-val" style="font-size:22px">{b_overall_str}</div>
          <div class="kpi-sub">回/日（直近30日・1人あたり）</div>
        </div>
        <div class="kpi">
          <div class="kpi-lbl">Bカウント集団平均（直近）</div>
          <div class="kpi-val" style="font-size:22px">{b_latest_str}</div>
        </div>
        <div class="kpi">
          <div class="kpi-lbl">体重集団平均（直近）</div>
          <div class="kpi-val" style="font-size:22px;color:#10B981">{w_latest_str}</div>
        </div>
        <div class="kpi">
          <div class="kpi-lbl">記録ユーザー数（B）</div>
          <div class="kpi-val" style="font-size:22px">{len(data['individual_b'])}</div>
          <div class="kpi-sub">（体重: {len(data['individual_w'])}名）</div>
        </div>
        <div class="kpi">
          <div class="kpi-lbl">減量希望者 平均減量実績</div>
          <div class="kpi-val" style="font-size:22px;color:#F59E0B">{loss_avg_str}</div>
          <div class="kpi-sub">初回記録比・{loss_users}名平均</div>
        </div>
      </div>
      <img class="chart" src="cid:chart_weight_loss" alt="Weight Loss Progress" style="margin-top:12px">
    </div>

    <!-- ③ 栄養素の平均摂取量 -->
    <div class="section">
      <h2>🥗 3. 栄養素の平均摂取量（直近30日・1人1日あたり）</h2>
      <div class="kpi-row">
        <div class="kpi">
          <div class="kpi-lbl">🥩 タンパク質</div>
          <div class="kpi-val" style="font-size:22px">{protein_avg_str}</div>
          <div class="kpi-sub">記録{nut.get('users', 0)}名平均</div>
        </div>
        <div class="kpi">
          <div class="kpi-lbl">🥗 野菜</div>
          <div class="kpi-val" style="font-size:22px;color:#10B981">{veg_avg_str}</div>
          <div class="kpi-sub">目標 350g/日</div>
        </div>
        <div class="kpi">
          <div class="kpi-lbl">🍎 果物</div>
          <div class="kpi-val" style="font-size:22px;color:#F59E0B">{fruit_avg_str}</div>
          <div class="kpi-sub">{fruit_sub}</div>
        </div>
      </div>
      <img class="chart" src="cid:chart_nutrition" alt="Nutrition Trend" style="margin-top:12px">
    </div>

    <!-- ④ 減量希望者：成功群 vs 失敗群 -->
    <div class="section">
      <h2>🎯 4. 減量希望者：減量成功群 vs 失敗群</h2>
      <div style="font-size:13px;color:#374151;margin-bottom:8px">
        成功群 <b style="color:#10B981">{cut_n_ok}名</b>（体重が減っている）／
        失敗群 <b style="color:#6B7280">{cut_n_ng}名</b>（減っていない）
      </div>
      <table style="width:100%;border-collapse:collapse;font-size:13px;margin-bottom:10px">
        <tr style="border-bottom:2px solid #E5E7EB;color:#6B7280">
          <th style="padding:8px;text-align:left">1日あたり</th>
          <th style="padding:8px">成功群</th>
          <th style="padding:8px">失敗群</th>
          <th style="padding:8px">差（成功−失敗）</th>
        </tr>{cut_rows}
      </table>
      <img class="chart" src="cid:chart_goal_compare" alt="Cut members: success vs failure">
      <div style="font-size:11px;color:#9CA3AF;margin-top:4px">
        ※ 対象は目標が「減量」の会員。直近60日の体重の傾きがマイナスなら成功群、0以上なら失敗群。
        食事は3食以上記録した日だけを、会員ごとに平均してから比べています（＊＝統計的に有意な差）。{cut_note}
      </div>{rec_html}
    </div>

    <!-- 「5. システム・運用状況」（時間帯別の解析分布・推定コスト）はオーナー指示
         （2026-10-01）でレポートから外した。昨日の推定コストは最上部のクレジット状況に出ている。 -->
{_revenue_section(revenue)}

  </div>
  <div class="footer">
    <p>ABダイエット 自動レポート | 毎朝 8:00 JST 配信</p>
    <p>Generated: {now_str}</p>
  </div>
</div>
</body>
</html>"""


# ── メール送信 ──────────────────────────────────────────────────
def send_email(subject: str, html_body: str, charts: dict):
    """グラフ画像はbase64埋め込みではなく cid 参照の inline 添付にする。
    base64直埋めだとHTML本文が数百KBに膨れ、Gmailの本文102KB自動クリッピングで
    画像が壊れ、切り詰められたbase64が文字化けのように本文へ露出してしまうため。"""
    msg = MIMEMultipart("alternative")
    msg["Subject"] = Header(subject, "utf-8")
    msg["From"]    = GMAIL_USER
    msg["To"]      = REPORT_TO

    plain = f"ABダイエット 週次レポート\nHTMLメールをご覧ください。\n生成時刻: {datetime.datetime.now(JST)}"
    msg.attach(MIMEText(plain, "plain", "utf-8"))

    related = MIMEMultipart("related")
    related.attach(MIMEText(html_body, "html", "utf-8"))
    for cid, png_bytes in charts.items():
        img = MIMEImage(png_bytes, name=f"{cid}.png")
        img.add_header("Content-ID", f"<{cid}>")
        img.add_header("Content-Disposition", "inline", filename=f"{cid}.png")
        related.attach(img)
    msg.attach(related)

    # 465(SSL) で切れたら 587(STARTTLS) で1回だけやり直す。パスワードが違うと言われたらやり直さない
    # （何度試しても同じで、失敗を重ねると Google にロックされやすくなるため）。
    last = None
    for port in (465, 587):
        try:
            if port == 465:
                smtp = smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30)
            else:
                smtp = smtplib.SMTP("smtp.gmail.com", 587, timeout=30)
            with smtp:
                if port == 587:
                    smtp.starttls()
                smtp.login(GMAIL_USER, GMAIL_PASS)
                smtp.sendmail(GMAIL_USER, [REPORT_TO], msg.as_bytes())
            print(f"Email sent → {REPORT_TO} (port {port})")
            return
        except smtplib.SMTPAuthenticationError:
            raise
        except Exception as e:   # noqa: BLE001
            last = e
            print(f"  port {port} failed: {type(e).__name__}: {e}")
    raise last


# サーバーの受け付けは16MBまで（app.py の MAX_CONTENT_LENGTH）。超えそうなら写真を外して送る。
RELAY_MAX_BYTES = 14 * 1024 * 1024


def relay_to_server(subject: str, html: str, charts: dict, report_date: str,
                    github_ok: bool, github_error: str = "") -> dict:
    """組み立て済みのレポートをサーバーへ送る（2026-10-24〜）。
    サーバーは最新の1通として保存し（管理画面で読める）、github_ok が False なら
    サーバーに保存してある Gmail 設定で送り直す。会員のデータはログに出さない。"""
    images = {cid: base64.b64encode(png).decode("ascii") for cid, png in charts.items()}
    payload = {"report_date": report_date, "subject": subject, "html": html, "images": images,
               "github_ok": github_ok, "github_error": github_error}
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    if len(body) > RELAY_MAX_BYTES:
        payload["images"] = {k: v for k, v in images.items() if not k.startswith("ph_")}
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        print("  relay: too large — photos omitted")
    r = requests.post(f"{APP_URL}/api/admin/report-relay", data=body,
                      headers={"Content-Type": "application/json"},
                      auth=(ADMIN_USER, ADMIN_PASS), timeout=120)
    r.raise_for_status()
    return r.json()


# ── エントリーポイント ──────────────────────────────────────────
def main():
    print(f"[{datetime.datetime.now(JST).strftime('%H:%M:%S')}] Fetching data from {APP_URL}...")
    data = fetch_data()
    print(f"  report_date={data['report_date']}, daily_users={data['daily_users']}, "
          f"daily_analyses={data['daily_analyses']}")

    # API費用（最上部のコストのカード）
    print("Fetching Claude API credit / cost...")
    try:
        # 日付は日本時間で決める：月曜8時（JST）はUTCではまだ日曜なので、UTCのままだと「この1週間のコスト」が
        # 日曜〜土曜になり、本文の対象期間（月曜〜日曜）と1日ずれる（Codex 指摘 PR #285）
        credit = build_credit_info(today=datetime.datetime.now(JST).date(), estimate=fetch_credit_estimate())
    except Exception as e:   # noqa: BLE001 — クレジット取得の失敗でレポートを落とさない
        print(f"  credit info failed: {e}")
        credit = {"status": "error", "message": f"クレジット情報の取得に失敗しました（{e}）。"}
    print(f"  credit status={credit.get('status')} remaining={credit.get('remaining_usd')} "
          f"month={credit.get('spend_month_usd')}")

    print("Generating charts...")
    charts = {
        "chart_weight_loss": chart_weight_loss(data),
        "chart_nutrition": chart_nutrition(data),
        "chart_goal_compare": chart_goal_compare(data),
    }

    print("Fetching member meal photos...")
    photos = fetch_report_photos()
    photo_html = ""
    if photos:
        print(f"  photos: 順調 {len(photos.get('good') or [])}名 / 停滞 {len(photos.get('bad') or [])}名")
        try:
            photo_html = _photo_section(photos, charts)
        except Exception as e:   # noqa: BLE001 — 写真の組み立て失敗でレポートを落とさない
            print(f"  photo section failed: {e}")
            photo_html = ""
    else:
        print("  photos: skipped")

    print("Fetching revenue proposals...")
    revenue = fetch_revenue_proposals()
    print(f"  revenue proposals: {len((revenue or {}).get('proposals') or [])}件")

    print("Building HTML email...")
    rdate   = data["report_date"]
    subject = f"[ABダイエット] 週次レポート {report_period(data)}"
    html    = build_html(data, credit, photo_html, revenue)

    # ① GitHub の Secrets の Gmail で送る → ② だめならサーバー経由で送る（2026-10-24〜）。
    #    どちらの場合も最新のレポートはサーバーに保存され、管理画面で読める。
    github_ok, github_error = False, ""
    if GMAIL_USER and GMAIL_PASS:
        print("Sending email...")
        try:
            send_email(subject, html, charts)
            github_ok = True
        except Exception as e:   # noqa: BLE001
            github_error = f"{type(e).__name__}: {e}"
            print(f"  GitHub からの送信に失敗: {github_error}")
    else:
        github_error = "GitHub Secrets に GMAIL_USER / GMAIL_APP_PASSWORD がありません"
        print(f"  {github_error}")

    print("Saving report to the server" + ("" if github_ok else " and sending from the server") + "...")
    try:
        res = relay_to_server(subject, html, charts, rdate, github_ok, github_error)
    except Exception as e:   # noqa: BLE001
        res = {"sent": False, "error": f"サーバーへ送れませんでした（{type(e).__name__}: {e}）"}
    if github_ok:
        if not res.get("stored"):
            print(f"  （メールは送信済み。サーバーへの保存だけ失敗: {res.get('error')}）")
        return
    if res.get("sent"):
        print(f"Email sent from the server → {REPORT_TO}")
        return
    out_path = f"report_{rdate}.html"
    with open(out_path, "w", encoding="utf-8") as f:
        f.write(html)
    print("")
    print("❌ レポートのメールを送れませんでした。")
    print(f"   GitHub から: {github_error}")
    print(f"   サーバーから: {res.get('error')}")
    print("   → 管理画面の「📧 週次レポートのメール」で Gmail のアプリパスワードを入れ直してください。")
    print("     （レポート自体はサーバーに保存されていれば、同じカードの「最新のレポートを開く」で読めます）")
    # GitHub の実行画面のいちばん上に赤い注記として出す（失敗通知メールから開いたときに、やることがすぐ分かるように）
    print("::error title=レポートのメールを送れませんでした（Gmail のアプリパスワードの入れ直しが必要）::"
          "Gmail がログインを拒否しています。Google で新しいアプリパスワードを発行し、"
          "管理画面の「📧 週次レポートのメール」→「Gmail のアプリパスワードを入れ直す」に貼って「保存して送る」を押してください。"
          "保存した時点で最新のレポートが届けば直っています。")
    sys.exit(1)


if __name__ == "__main__":
    main()
