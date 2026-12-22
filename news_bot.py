#!/usr/bin/env python3
"""
週刊ニュースまとめ LINE Bot
================================
毎日: Google ニュースの RSS からカテゴリ別に見出しを集めて data/news.json に貯める
毎日: 各ジャンルの注目トピックス3本を選んで LINE に送る
毎週: 1週間分を Gemini で要約し、表紙画像つきの Flex メッセージを LINE に送る

使い方:
  python news_bot.py collect          # 今日のニュースを収集して保存
  python news_bot.py daily            # 今日の注目ニュース（各ジャンル3本）の送信データを作る
  python news_bot.py build [--force]  # 1週間分のまとめ（画像＋送信データ）を作る
  python news_bot.py send             # 作ったデータを LINE に送る
  python news_bot.py delete-richmenu  # このチャネルのリッチメニューをすべて削除

必要な環境変数（コードに直接書かないこと）:
  LINE_CHANNEL_ACCESS_TOKEN  … LINE Messaging API のチャネルアクセストークン（必須: send）
  LINE_USER_ID               … 自分だけに送りたいときの userId（省略時は友だち全員へ broadcast）
  GEMINI_API_KEY             … Google AI Studio の API キー（省略時は AI 要約なしで見出しのみ）
  GEMINI_MODEL               … 使うモデル（既定: gemini-3.5-flash-lite）
  IMAGE_BASE_URL             … 表紙画像を置く公開 URL（GitHub Actions では自動設定）
  NEWS_BOT_DIR               … データの保存先フォルダ（Colab で Google ドライブに置く場合など）
"""
from __future__ import annotations

import argparse
import datetime as dt
import glob
import hashlib
import json
import os
import re
import sys
import time
import urllib.parse
from pathlib import Path

import feedparser
import requests

# ------------------------------------------------------------------
# 設定
# ------------------------------------------------------------------
JST = dt.timezone(dt.timedelta(hours=9))
BASE_DIR = Path(os.environ.get("NEWS_BOT_DIR") or Path(__file__).resolve().parent)
DATA_FILE = BASE_DIR / "data" / "news.json"
IMAGE_DIR = BASE_DIR / "images"
OUT_FILE = BASE_DIR / "out" / "payload.json"
PAGES_DIR = BASE_DIR / "docs"   # GitHub Pages で公開する全件一覧ページ

# ニュースではない銘柄・投信の情報ページなどを除外する
EXCLUDE_SOURCES = {"Yahoo!ファイナンス", "Yahoo!ファイナンス "}
EXCLUDE_TITLE = re.compile(r"株価・株式情報|投資信託情報|基準価格|：株価|株価チャート|銘柄情報")

GEMINI_MODEL = os.environ.get("GEMINI_MODEL") or "gemini-3.5-flash-lite"
UA = "Mozilla/5.0 (compatible; weekly-news-linebot/1.0)"
GN_PARAMS = "hl=ja&gl=JP&ceid=JP:ja"

MAX_PER_CATEGORY_PER_DAY = 25   # 1カテゴリ1日あたりの保存上限
KEEP_DAYS = 21                  # これより古いデータは削除
KEEP_IMAGES_WEEKS = 8           # 表紙画像を残す週数
TOP_N = 3                       # 各カテゴリで紹介する見出し数

# 表示順に並べる。collect では "top"（主要ニュース）を最後に回して、
# 同じ記事が専門カテゴリ側に入るようにしている。
CATEGORIES = [
    {"key": "top",       "name": "主要ニュース", "emoji": "📰", "color": "#E53935"},
    {"key": "stock",     "name": "株式市場",     "emoji": "📈", "color": "#2E7D32",
     "query": "日経平均 OR 株価 OR 株式市場 OR 東証"},
    {"key": "world_econ", "name": "世界経済",    "emoji": "🌍", "color": "#1565C0",
     "query": "世界経済 OR FRB OR 米国経済 OR 中国経済 OR 為替"},
    {"key": "tech",      "name": "ITテック",     "emoji": "💻", "color": "#6A1B9A",
     "topic": "TECHNOLOGY"},
    {"key": "jp_econ",   "name": "日本経済",     "emoji": "🗾", "color": "#EF6C00",
     "query": "日本経済 OR 日銀 OR 景気 OR 物価 OR 賃上げ"},
    {"key": "jp_pol",    "name": "日本政治",     "emoji": "🏛️", "color": "#283593",
     "query": "首相 OR 国会 OR 内閣 OR 与党 OR 野党"},
    {"key": "world_pol", "name": "世界政治",     "emoji": "🌐", "color": "#00796B",
     "query": "首脳会談 OR 外交 OR 国際情勢 OR 大統領"},
    {"key": "crime",     "name": "犯罪・事件",   "emoji": "🚨", "color": "#5D4037",
     "query": "逮捕 OR 容疑者 OR 詐欺 OR 事件"},
]
CAT_BY_KEY = {c["key"]: c for c in CATEGORIES}


# ------------------------------------------------------------------
# データ保存
# ------------------------------------------------------------------
def now_jst() -> dt.datetime:
    return dt.datetime.now(JST)


def load_data() -> dict:
    if DATA_FILE.exists():
        return json.loads(DATA_FILE.read_text(encoding="utf-8"))
    return {"items": {}, "last_weekly": None}


def save_data(data: dict) -> None:
    DATA_FILE.parent.mkdir(parents=True, exist_ok=True)
    DATA_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")


def prune(data: dict) -> None:
    limit = now_jst() - dt.timedelta(days=KEEP_DAYS)
    data["items"] = {
        k: v for k, v in data["items"].items()
        if dt.datetime.fromisoformat(v["collected_at"]) >= limit
    }


# ------------------------------------------------------------------
# 収集（Google ニュース RSS: 無料・APIキー不要）
# ------------------------------------------------------------------
def feed_url(cat: dict) -> str:
    if "query" in cat:
        q = urllib.parse.quote(f'{cat["query"]} when:1d')
        return f"https://news.google.com/rss/search?q={q}&{GN_PARAMS}"
    if "topic" in cat:
        return f"https://news.google.com/rss/headlines/section/topic/{cat['topic']}?{GN_PARAMS}"
    return f"https://news.google.com/rss?{GN_PARAMS}"


def fetch_feed(url: str):
    r = requests.get(url, headers={"User-Agent": UA}, timeout=20)
    r.raise_for_status()
    return feedparser.parse(r.content)


def normalize(title: str) -> str:
    return re.sub(r"[\s「」『』【】()（）・、。!！?？:：\-—]", "", title).lower()


def clean_title(title: str, source: str) -> str:
    title = (title or "").strip()
    if source and title.endswith(f" - {source}"):
        title = title[: -len(source) - 3]
    return title.strip()


def is_noise(title: str, source: str) -> bool:
    return source.strip() in EXCLUDE_SOURCES or bool(EXCLUDE_TITLE.search(title))


def entries_to_items(entries, cat_key: str, collected_at: str) -> list[dict]:
    items = []
    for e in entries[:MAX_PER_CATEGORY_PER_DAY]:
        src = e.get("source") or {}
        source = src.get("title", "") if hasattr(src, "get") else ""
        title = clean_title(e.get("title", ""), source)
        link = e.get("link", "")
        if not title or not link.startswith("https://") or is_noise(title, source):
            continue
        published = None
        if e.get("published_parsed"):
            published = dt.datetime(*e.published_parsed[:6], tzinfo=dt.timezone.utc).astimezone(JST).isoformat()
        items.append({
            "id": hashlib.sha1(normalize(title).encode()).hexdigest()[:16],
            "title": title, "link": link, "source": source,
            "published": published or collected_at,
            "category": cat_key, "collected_at": collected_at,
        })
    return items


def collect() -> None:
    data = load_data()
    collected_at = now_jst().isoformat(timespec="seconds")
    order = [c for c in CATEGORIES if c["key"] != "top"] + [CAT_BY_KEY["top"]]
    summary = {}
    for cat in order:
        try:
            feed = fetch_feed(feed_url(cat))
        except Exception as ex:  # 1カテゴリ失敗しても他は続ける
            print(f"[警告] {cat['name']} の取得に失敗: {ex}")
            continue
        added = 0
        for it in entries_to_items(feed.entries, cat["key"], collected_at):
            if it["id"] in data["items"]:
                continue
            data["items"][it.pop("id")] = it
            added += 1
        summary[cat["name"]] = added
        time.sleep(1)  # 相手サーバーに負担をかけないよう間隔をあける
    prune(data)
    save_data(data)
    print("収集完了:", ", ".join(f"{k} +{v}" for k, v in summary.items()))
    print(f"保存中の記事数: {len(data['items'])}")


# ------------------------------------------------------------------
# 要約（Gemini API 無料枠。キーが無ければ見出しだけで作る）
# ------------------------------------------------------------------
def fallback_summary(groups: dict) -> dict:
    return {
        "keywords": [],
        "categories": {
            k: {"summary": "", "top": list(range(min(TOP_N, len(v))))}
            for k, v in groups.items()
        },
    }


def summarize(groups: dict) -> dict:
    key = os.environ.get("GEMINI_API_KEY")
    if not key:
        print("GEMINI_API_KEY が未設定のため、AI要約なしで作成します")
        return fallback_summary(groups)

    lines = []
    for cat in CATEGORIES:
        items = groups.get(cat["key"], [])[:40]
        if not items:
            continue
        lines.append(f"## {cat['key']}（{cat['name']}）")
        lines += [f"{i}: {it['title']}" for i, it in enumerate(items)]

    prompt = (
        "あなたはニュース編集者です。以下は過去1週間に日本のニュースで報じられた見出しの一覧です"
        "（カテゴリ別・番号付き）。\n"
        "各カテゴリについて次を作ってください。\n"
        "- summary: その週の主な動きを、見出しから読み取れる事実だけで80〜110字の日本語にまとめる。"
        "推測・意見・評価は書かない。\n"
        f"- top: 特に重要な見出しの番号を{TOP_N}つ。同じ話題の重複は避ける。\n"
        "週全体を表す短いキーワードを5つ keywords に入れてください。\n"
        '出力はJSONのみ: {"keywords": ["..."], "categories": {"<カテゴリkey>": {"summary": "...", "top": [0, 1, 2]}}}\n\n'
        + "\n".join(lines)
    )
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent"
    body = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"responseMimeType": "application/json", "temperature": 0.3},
    }
    try:
        r = requests.post(url, headers={"x-goog-api-key": key}, json=body, timeout=120)
        r.raise_for_status()
        text = r.json()["candidates"][0]["content"]["parts"][0]["text"]
        result = json.loads(text)
    except Exception as ex:
        print(f"[警告] Gemini 要約に失敗したため見出しのみで作成: {ex}")
        return fallback_summary(groups)

    # 返ってきた内容を検証（番号の範囲外などを除外）
    clean = {"keywords": [str(k)[:12] for k in result.get("keywords", [])][:5], "categories": {}}
    for k, items in groups.items():
        c = (result.get("categories") or {}).get(k) or {}
        top = [i for i in c.get("top", []) if isinstance(i, int) and 0 <= i < len(items)]
        top = list(dict.fromkeys(top))[:TOP_N] or list(range(min(TOP_N, len(items))))
        clean["categories"][k] = {"summary": str(c.get("summary", ""))[:140], "top": top}
    return clean


# ------------------------------------------------------------------
# 表紙画像（matplotlib で描画）
# ------------------------------------------------------------------
def setup_japanese_font() -> None:
    from matplotlib import font_manager, rcParams
    candidates = sorted(glob.glob("/usr/share/fonts/**/NotoSansCJK*-Bold.ttc", recursive=True)) + \
        sorted(glob.glob("/usr/share/fonts/**/NotoSansCJK*-Regular.ttc", recursive=True))
    for path in candidates:
        font_manager.fontManager.addfont(path)
    available = {f.name for f in font_manager.fontManager.ttflist}
    for name in ("Noto Sans CJK JP", "Noto Sans JP", "IPAexGothic", "IPAGothic"):
        if name in available:
            rcParams["font.family"] = name
            return
    print("[警告] 日本語フォントが見つかりません。fonts-noto-cjk を入れてください（文字化けします）")


def make_cover(groups: dict, keywords: list[str], start: dt.date, end: dt.date, path: Path) -> Path:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.patches import Circle, FancyBboxPatch

    setup_japanese_font()
    W, H = 12, 7.8  # 1200x780px（LINE の 20:13 比率）
    fig = plt.figure(figsize=(W, H), dpi=100)
    bg = fig.add_axes([0, 0, 1, 1])
    bg.set_xlim(0, W); bg.set_ylim(0, H); bg.axis("off")
    bg.add_patch(FancyBboxPatch((0, 0), W, H, boxstyle="square", fc="#0F1B2D", ec="none"))
    # 飾りの円（イラスト風の背景）
    for x, y, r, c, a in [(11.2, 7.3, 1.6, "#E53935", .25), (10.2, 6.6, .9, "#FFB300", .30),
                          (.4, .3, 1.3, "#1E88E5", .25), (1.5, .1, .6, "#43A047", .30),
                          (11.6, 1.0, .5, "#8E24AA", .35)]:
        bg.add_patch(Circle((x, y), r, fc=c, alpha=a, ec="none"))

    fig.text(.05, .89, "WEEKLY NEWS DIGEST", color="#FFB300", fontsize=17, weight="bold")
    fig.text(.05, .80, "週刊ニュースまとめ", color="white", fontsize=36, weight="bold")
    total = sum(len(v) for v in groups.values())
    fig.text(.05, .73, f"{start:%Y/%m/%d} 〜 {end:%m/%d}　|　{total}件の記事から",
             color="#B0BEC5", fontsize=14)

    cats = [c for c in CATEGORIES if groups.get(c["key"])]
    ax = fig.add_axes([.20, .17, .70, .51])
    names = [c["name"] for c in cats][::-1]
    counts = [len(groups[c["key"]]) for c in cats][::-1]
    colors = [c["color"] for c in cats][::-1]
    bars = ax.barh(names, counts, color=colors, height=.66)
    for b, n in zip(bars, counts):
        ax.text(b.get_width() + max(counts) * .015, b.get_y() + b.get_height() / 2,
                f"{n}", va="center", color="white", fontsize=12, weight="bold")
    ax.set_facecolor("none")
    for s in ax.spines.values():
        s.set_visible(False)
    ax.tick_params(colors="white", labelsize=13, length=0)
    ax.set_xticks([])
    ax.set_xlim(0, max(counts) * 1.12 if counts else 1)

    if keywords:
        x = .05
        for kw in keywords:
            t = fig.text(x, .065, f" #{kw} ", color="#0F1B2D", fontsize=13, weight="bold",
                         bbox=dict(boxstyle="round,pad=0.35", fc="#FFB300", ec="none"))
            fig.canvas.draw()
            x += t.get_window_extent().width / fig.bbox.width + .015
            if x > .9:
                break

    path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(path, dpi=100)
    plt.close(fig)
    return path


def image_url_for(filename: str) -> str | None:
    base = os.environ.get("IMAGE_BASE_URL")
    repo = os.environ.get("GITHUB_REPOSITORY")
    if not base and repo:
        branch = os.environ.get("GITHUB_REF_NAME", "main")
        base = f"https://raw.githubusercontent.com/{repo}/{branch}/images"
    return f"{base.rstrip('/')}/{filename}" if base else None


def prune_images() -> None:
    limit = now_jst().date() - dt.timedelta(weeks=KEEP_IMAGES_WEEKS)
    for p in IMAGE_DIR.glob("weekly_*.png"):
        try:
            if dt.datetime.strptime(p.stem[7:], "%Y%m%d").date() < limit:
                p.unlink()
        except ValueError:
            pass


# ------------------------------------------------------------------
# LINE Flex メッセージ
# ------------------------------------------------------------------
def cut(text: str, n: int) -> str:
    return text if len(text) <= n else text[: n - 1] + "…"


def cover_bubble(total: int, ncat: int, keywords: list[str], start, end, image_url) -> dict:
    body = [
        {"type": "text", "text": "📬 週刊ニュースまとめ", "weight": "bold", "size": "xl", "wrap": True},
        {"type": "text", "text": f"{start:%m/%d}〜{end:%m/%d}　{total}件・{ncat}カテゴリ",
         "size": "sm", "color": "#888888", "margin": "sm"},
    ]
    if keywords:
        body.append({"type": "text", "text": "  ".join(f"#{k}" for k in keywords),
                     "size": "sm", "color": "#EF6C00", "wrap": True, "margin": "md"})
    body.append({"type": "text", "text": "横にスワイプしてカテゴリ別に読む →",
                 "size": "xs", "color": "#AAAAAA", "margin": "lg"})
    bubble = {"type": "bubble", "size": "mega",
              "body": {"type": "box", "layout": "vertical", "contents": body}}
    if image_url:
        bubble["hero"] = {"type": "image", "url": image_url, "size": "full",
                          "aspectRatio": "20:13", "aspectMode": "cover"}
    return bubble


def link_footer(label: str, uri: str | None, color: str = "#1565C0") -> dict | None:
    if not uri:
        return None
    return {"type": "box", "layout": "vertical", "paddingAll": "8px", "contents": [
        {"type": "button", "style": "link", "height": "sm", "color": color,
         "action": {"type": "uri", "label": label, "uri": uri}}]}


def category_bubble(cat: dict, items: list[dict], info: dict, page_url: str | None = None) -> dict:
    contents = []
    if info.get("summary"):
        contents += [
            {"type": "text", "text": info["summary"], "size": "sm", "wrap": True, "color": "#333333"},
            {"type": "separator", "margin": "lg"},
        ]
    contents.append({"type": "text", "text": "注目の見出し", "size": "xs", "color": "#999999",
                     "margin": "lg" if info.get("summary") else "none"})
    for i in info["top"]:
        it = items[i]
        contents.append({
            "type": "box", "layout": "vertical", "margin": "md", "spacing": "xs",
            "action": {"type": "uri", "label": "記事を開く", "uri": it["link"][:1000]},
            "contents": [
                {"type": "text", "text": f"▶ {cut(it['title'], 70)}", "size": "sm",
                 "color": "#1565C0", "wrap": True, "maxLines": 3},
                {"type": "text", "text": it.get("source") or " ", "size": "xxs", "color": "#999999"},
            ],
        })
    bubble = {
        "type": "bubble", "size": "mega",
        "header": {"type": "box", "layout": "vertical", "backgroundColor": cat["color"],
                   "paddingAll": "16px", "contents": [
                       {"type": "text", "text": f"{cat['emoji']} {cat['name']}", "color": "#FFFFFF",
                        "weight": "bold", "size": "lg"},
                       {"type": "text", "text": f"今週 {len(items)}件", "color": "#FFFFFFCC", "size": "xs"},
                   ]},
        "body": {"type": "box", "layout": "vertical", "contents": contents},
    }
    footer = link_footer(f"全{len(items)}件を見る ›", f"{page_url}#{cat['key']}" if page_url else None, cat["color"])
    if footer:
        bubble["footer"] = footer
    return bubble


def build_message(groups, summary, start, end, image_url, page_url=None) -> dict:
    total = sum(len(v) for v in groups.values())
    cover = cover_bubble(total, len(groups), summary["keywords"], start, end, image_url)
    footer = link_footer(f"全{total}件の一覧ページを開く ›", page_url)
    if footer:
        cover["footer"] = footer
    bubbles = [cover]
    for cat in CATEGORIES:
        if groups.get(cat["key"]):
            bubbles.append(category_bubble(cat, groups[cat["key"]],
                                           summary["categories"][cat["key"]], page_url))
    return {
        "type": "flex",
        "altText": f"📬 週刊ニュースまとめ {start:%m/%d}〜{end:%m/%d}（{total}件）",
        "contents": {"type": "carousel", "contents": bubbles[:12]},
    }


# ------------------------------------------------------------------
# 全件一覧ページ（GitHub Pages で公開）
# ------------------------------------------------------------------
PAGE_CSS = """
*{box-sizing:border-box}body{margin:0;font-family:-apple-system,"Hiragino Sans","Noto Sans JP",sans-serif;
background:#F4F5F7;color:#222;line-height:1.6}
header{background:#0F1B2D;color:#fff;padding:20px 16px 14px}
header small{color:#FFB300;font-weight:700;letter-spacing:.08em}header h1{margin:2px 0 4px;font-size:22px}
header p{margin:0;color:#B0BEC5;font-size:13px}
.kw{margin-top:8px}.kw span{display:inline-block;background:#FFB300;color:#0F1B2D;font-weight:700;
font-size:12px;border-radius:12px;padding:1px 9px;margin:2px 4px 2px 0}
nav{position:sticky;top:0;z-index:2;background:#fff;border-bottom:1px solid #ddd;padding:8px;
display:flex;gap:6px;overflow-x:auto;white-space:nowrap}
nav a{flex:none;text-decoration:none;color:#fff;font-size:13px;font-weight:700;border-radius:14px;padding:4px 10px}
.search{padding:10px 12px 0}.search input{width:100%;font-size:16px;padding:9px 12px;border:1px solid #ccc;border-radius:8px}
main{max-width:760px;margin:0 auto;padding:4px 12px 40px}
section{background:#fff;border-radius:14px;margin:14px 0;overflow:hidden;scroll-margin-top:56px;
box-shadow:0 1px 3px rgba(0,0,0,.06)}
section h2{margin:0;color:#fff;font-size:18px;padding:12px 16px}section h2 span{font-size:12px;opacity:.85;margin-left:6px}
.sum{margin:0;padding:12px 16px;font-size:14px;color:#444;background:#FAFAFA;border-bottom:1px solid #eee}
ol{margin:0;padding:0;list-style:none}li{border-bottom:1px solid #f0f0f0}li:last-child{border:0}
li a{display:block;padding:10px 16px;text-decoration:none;color:#1565C0;font-size:15px}
li a:active{background:#EEF4FF}li .m{display:block;color:#999;font-size:11px;margin-top:2px}
.weeks a{display:block;background:#fff;border-radius:10px;padding:14px 16px;margin:10px 0;color:#1565C0;text-decoration:none}
footer{text-align:center;color:#999;font-size:12px;padding:16px}
"""

PAGE_JS = """
const q=document.getElementById('q');q&&q.addEventListener('input',()=>{const v=q.value.trim().toLowerCase();
document.querySelectorAll('li').forEach(li=>{li.style.display=!v||li.textContent.toLowerCase().includes(v)?'':'none'});});
"""


def esc(s: str) -> str:
    import html
    return html.escape(s or "", quote=True)


def page_base_url() -> str | None:
    base = os.environ.get("PAGES_BASE_URL")
    repo = os.environ.get("GITHUB_REPOSITORY")
    if not base and repo:
        owner, name = repo.split("/", 1)
        base = f"https://{owner.lower()}.github.io/{name}"
    return base.rstrip("/") if base else None


def build_page(groups, summary, start, end, filename) -> Path:
    cats = [c for c in CATEGORIES if groups.get(c["key"])]
    total = sum(len(v) for v in groups.values())
    nav = "".join(f'<a href="#{c["key"]}" style="background:{c["color"]}">{c["emoji"]} {esc(c["name"])}</a>'
                  for c in cats)
    kw = "".join(f"<span>#{esc(k)}</span>" for k in summary["keywords"])
    sections = []
    for c in cats:
        items = groups[c["key"]]
        info = summary["categories"].get(c["key"], {})
        rows = []
        for it in items:
            try:
                d = dt.datetime.fromisoformat(it["published"]).strftime("%m/%d %H:%M")
            except ValueError:
                d = ""
            rows.append(f'<li><a href="{esc(it["link"])}" target="_blank" rel="noopener">{esc(it["title"])}'
                        f'<span class="m">{esc(it.get("source", ""))}　{d}</span></a></li>')
        summary_html = f'<p class="sum">{esc(info.get("summary", ""))}</p>' if info.get("summary") else ""
        sections.append(
            f'<section id="{c["key"]}"><h2 style="background:{c["color"]}">{c["emoji"]} {esc(c["name"])}'
            f'<span>{len(items)}件</span></h2>{summary_html}<ol>{"".join(rows)}</ol></section>')
    html_doc = f"""<!DOCTYPE html><html lang="ja"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><meta name="robots" content="noindex">
<title>週刊ニュースまとめ {start:%m/%d}〜{end:%m/%d}</title><style>{PAGE_CSS}</style></head><body>
<header><small>WEEKLY NEWS DIGEST</small><h1>📬 週刊ニュースまとめ</h1>
<p>{start:%Y/%m/%d} 〜 {end:%m/%d}　|　{total}件</p><div class="kw">{kw}</div></header>
<nav>{nav}</nav><div class="search"><input id="q" type="search" placeholder="🔍 見出しを絞り込む"></div>
<main>{"".join(sections)}</main>
<footer><a href="index.html">過去のまとめ一覧</a><br>見出しは Google ニュースより。記事の内容は各配信元でご確認ください。</footer>
<script>{PAGE_JS}</script></body></html>"""
    PAGES_DIR.mkdir(parents=True, exist_ok=True)
    path = PAGES_DIR / filename
    path.write_text(html_doc, encoding="utf-8")
    write_page_index()
    return path


def write_page_index() -> None:
    pages = sorted(PAGES_DIR.glob("weekly_*.html"), reverse=True)
    links = "".join(f'<a href="{p.name}">📬 {p.stem[7:11]}/{p.stem[11:13]}/{p.stem[13:15]} 配信分</a>'
                    for p in pages)
    (PAGES_DIR / "index.html").write_text(
        f"""<!DOCTYPE html><html lang="ja"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><meta name="robots" content="noindex">
<title>週刊ニュースまとめ 一覧</title><style>{PAGE_CSS}</style></head><body>
<header><small>WEEKLY NEWS DIGEST</small><h1>📚 過去のまとめ</h1><p>新しい順</p></header>
<main class="weeks">{links or "<p>まだありません</p>"}</main></body></html>""", encoding="utf-8")
    (PAGES_DIR / ".nojekyll").write_text("", encoding="utf-8")


def prune_pages() -> None:
    limit = now_jst().date() - dt.timedelta(weeks=KEEP_IMAGES_WEEKS * 3)
    for p in PAGES_DIR.glob("weekly_*.html"):
        try:
            if dt.datetime.strptime(p.stem[7:], "%Y%m%d").date() < limit:
                p.unlink()
        except ValueError:
            pass


# ------------------------------------------------------------------
# 週次まとめ・送信
# ------------------------------------------------------------------
def group_week(data: dict, end: dt.datetime) -> dict:
    start = end - dt.timedelta(days=7)
    groups: dict[str, list] = {}
    for it in data["items"].values():
        if is_noise(it["title"], it.get("source", "")):
            continue
        if start <= dt.datetime.fromisoformat(it["collected_at"]) <= end:
            groups.setdefault(it["category"], []).append(it)
    for v in groups.values():
        v.sort(key=lambda x: x["published"], reverse=True)
    return groups


def build(force: bool = False) -> bool:
    data = load_data()
    end = now_jst()
    groups = group_week(data, end)
    if not groups:
        print("この1週間のデータがありません。先に collect を実行してください")
        return False
    oldest = min(dt.datetime.fromisoformat(it["collected_at"]) for v in groups.values() for it in v)
    if not force and end - oldest < dt.timedelta(days=6):
        print(f"まだ1週間分たまっていません（{oldest:%m/%d} から収集中）。--force で強制作成できます")
        return False

    start_d, end_d = (end - dt.timedelta(days=7)).date(), end.date()
    summary = summarize(groups)
    filename = f"weekly_{end_d:%Y%m%d}.png"
    make_cover(groups, summary["keywords"], start_d, end_d, IMAGE_DIR / filename)
    prune_images()
    page_name = f"weekly_{end_d:%Y%m%d}.html"
    build_page(groups, summary, start_d, end_d, page_name)
    prune_pages()
    write_page_index()
    base = page_base_url()
    page_url = f"{base}/{page_name}" if base else None
    message = build_message(groups, summary, start_d, end_d, image_url_for(filename), page_url)

    OUT_FILE.parent.mkdir(parents=True, exist_ok=True)
    OUT_FILE.write_text(json.dumps({"messages": [message]}, ensure_ascii=False, indent=1), encoding="utf-8")
    data["last_weekly"] = end.isoformat(timespec="seconds")
    save_data(data)
    size_kb = len(json.dumps(message, ensure_ascii=False).encode()) / 1024
    print(f"まとめ作成完了: {IMAGE_DIR / filename} / メッセージ {size_kb:.1f}KB")
    return True


# ------------------------------------------------------------------
# 毎日の注目トピックス（各ジャンル3本）
# ------------------------------------------------------------------
WEEKDAYS = "月火水木金土日"


def group_recent(data: dict, end: dt.datetime, hours: int = 26) -> dict:
    """直近 hours 時間に集めた記事をカテゴリ別にまとめる（毎日1回の収集分）"""
    start = end - dt.timedelta(hours=hours)
    groups: dict[str, list] = {}
    for it in data["items"].values():
        if is_noise(it["title"], it.get("source", "")):
            continue
        if dt.datetime.fromisoformat(it["collected_at"]) >= start:
            groups.setdefault(it["category"], []).append(it)
    for v in groups.values():
        v.sort(key=lambda x: x["published"], reverse=True)
    return groups


def pick_daily(groups: dict) -> dict:
    """各カテゴリから注目の3本と、ひとことポイントを選ぶ"""
    fallback = {k: {"top": list(range(min(TOP_N, len(v)))), "points": []} for k, v in groups.items()}
    key = os.environ.get("GEMINI_API_KEY")
    if not key:
        return fallback
    lines = []
    for cat in CATEGORIES:
        items = groups.get(cat["key"], [])[:30]
        if items:
            lines.append(f"## {cat['key']}（{cat['name']}）")
            lines += [f"{i}: {it['title']}" for i, it in enumerate(items)]
    prompt = (
        "あなたはニュース編集者です。以下は今日の日本のニュース見出しです（カテゴリ別・番号付き）。\n"
        f"各カテゴリで、読者が特に押さえておくべき見出しを{TOP_N}つ選んでください。"
        "同じ話題の重複は避け、影響が大きいものを優先します。\n"
        "選んだ見出しそれぞれに、なぜ注目かを見出しから読み取れる事実だけで30字以内の日本語で添えてください"
        "（推測・意見は書かない）。\n"
        '出力はJSONのみ: {"<カテゴリkey>": {"top": [番号, 番号, 番号], "points": ["...", "...", "..."]}}\n\n'
        + "\n".join(lines)
    )
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent"
    body = {"contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"responseMimeType": "application/json", "temperature": 0.3}}
    try:
        r = requests.post(url, headers={"x-goog-api-key": key}, json=body, timeout=120)
        r.raise_for_status()
        result = json.loads(r.json()["candidates"][0]["content"]["parts"][0]["text"])
    except Exception as ex:
        print(f"[警告] Gemini の選定に失敗したため新しい順で作成: {ex}")
        return fallback
    clean = {}
    for k, items in groups.items():
        c = result.get(k) or {}
        top, points = [], []
        for idx, i in enumerate(c.get("top", [])):
            if isinstance(i, int) and 0 <= i < len(items) and i not in top:
                top.append(i)
                pts = c.get("points") or []
                points.append(str(pts[idx])[:40] if idx < len(pts) else "")
        if not top:
            top, points = fallback[k]["top"], []
        clean[k] = {"top": top[:TOP_N], "points": points[:TOP_N]}
    return clean


def daily_bubble(cat: dict, items: list[dict], pick: dict) -> dict:
    contents = []
    for n, i in enumerate(pick["top"]):
        it = items[i]
        point = pick["points"][n] if n < len(pick["points"]) else ""
        block = [{"type": "text", "text": f"{n + 1}. {cut(it['title'], 70)}", "size": "sm",
                  "color": "#1565C0", "wrap": True, "maxLines": 3, "weight": "bold"}]
        if point:
            block.append({"type": "text", "text": f"💡 {point}", "size": "xs", "color": "#555555", "wrap": True})
        block.append({"type": "text", "text": it.get("source") or " ", "size": "xxs", "color": "#999999"})
        if n:
            contents.append({"type": "separator", "margin": "md"})
        contents.append({"type": "box", "layout": "vertical", "spacing": "xs", "margin": "md" if n else "none",
                         "action": {"type": "uri", "label": "記事を開く", "uri": it["link"][:1000]},
                         "contents": block})
    return {
        "type": "bubble", "size": "mega",
        "header": {"type": "box", "layout": "vertical", "backgroundColor": cat["color"], "paddingAll": "14px",
                   "contents": [{"type": "text", "text": f"{cat['emoji']} {cat['name']}", "color": "#FFFFFF",
                                 "weight": "bold", "size": "lg"},
                                {"type": "text", "text": f"今日の注目 {len(pick['top'])}本（{len(items)}件中）",
                                 "color": "#FFFFFFCC", "size": "xs"}]},
        "body": {"type": "box", "layout": "vertical", "contents": contents},
    }


def build_daily() -> bool:
    data = load_data()
    now = now_jst()
    groups = group_recent(data, now)
    if not groups:
        print("今日の記事がありません（収集に失敗した可能性があります）")
        return False
    picks = pick_daily(groups)
    day = f"{now:%m/%d}（{WEEKDAYS[now.weekday()]}）"
    cover = {"type": "bubble", "size": "mega", "body": {"type": "box", "layout": "vertical", "contents": [
        {"type": "text", "text": "☀️ 今日の注目ニュース", "weight": "bold", "size": "lg", "wrap": True},
        {"type": "text", "text": day, "size": "sm", "color": "#888888", "margin": "sm"},
        {"type": "text", "text": "ジャンルごとに特に押さえたい3本を選びました。", "size": "sm",
         "color": "#444444", "wrap": True, "margin": "lg"},
        {"type": "text", "text": "横にスワイプ →", "size": "xs", "color": "#AAAAAA", "margin": "lg"}]}}
    bubbles = [cover] + [daily_bubble(c, groups[c["key"]], picks[c["key"]])
                         for c in CATEGORIES if groups.get(c["key"])]
    message = {"type": "flex", "altText": f"☀️ 今日の注目ニュース {day}",
               "contents": {"type": "carousel", "contents": bubbles[:12]}}
    OUT_FILE.parent.mkdir(parents=True, exist_ok=True)
    OUT_FILE.write_text(json.dumps({"messages": [message]}, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"今日の注目ニュース作成完了（{len(bubbles) - 1}ジャンル）")
    return True


# ------------------------------------------------------------------
# リッチメニューの削除（このチャネルに API で作られたものをすべて消す）
# ------------------------------------------------------------------
def delete_richmenus() -> None:
    token = os.environ.get("LINE_CHANNEL_ACCESS_TOKEN")
    if not token:
        sys.exit("LINE_CHANNEL_ACCESS_TOKEN が未設定です")
    h = {"Authorization": f"Bearer {token}"}
    r = requests.delete("https://api.line.me/v2/bot/user/all/richmenu", headers=h, timeout=30)
    print("デフォルト設定の解除:", r.status_code)
    r = requests.get("https://api.line.me/v2/bot/richmenu/list", headers=h, timeout=30)
    r.raise_for_status()
    menus = r.json().get("richmenus", [])
    for m in menus:
        d = requests.delete(f"https://api.line.me/v2/bot/richmenu/{m['richMenuId']}", headers=h, timeout=30)
        print(f"削除: {m.get('name', '')} → {d.status_code}")
    print(f"リッチメニュー削除完了（{len(menus)}件）")


def send() -> None:
    if not OUT_FILE.exists():
        print("送信するまとめがありません（build がスキップされた可能性があります）")
        return
    token = os.environ.get("LINE_CHANNEL_ACCESS_TOKEN")
    if not token:
        sys.exit("LINE_CHANNEL_ACCESS_TOKEN が未設定です")
    payload = json.loads(OUT_FILE.read_text(encoding="utf-8"))
    user_id = os.environ.get("LINE_USER_ID")
    if user_id:
        url, body = "https://api.line.me/v2/bot/message/push", {"to": user_id, **payload}
    else:
        url, body = "https://api.line.me/v2/bot/message/broadcast", payload
    r = requests.post(url, headers={"Authorization": f"Bearer {token}",
                                    "Content-Type": "application/json"},
                      data=json.dumps(body, ensure_ascii=False).encode("utf-8"), timeout=30)
    if r.status_code != 200:
        sys.exit(f"LINE 送信に失敗しました（{r.status_code}）: {r.text}")
    OUT_FILE.unlink()
    print("LINE に送信しました ✅", "(push)" if user_id else "(broadcast)")


def main() -> None:
    p = argparse.ArgumentParser(description="週刊ニュースまとめ LINE Bot")
    p.add_argument("mode", choices=["collect", "build", "daily", "send", "delete-richmenu"])
    p.add_argument("--force", action="store_true", help="1週間たまっていなくても作成する")
    a = p.parse_args()
    if a.mode == "collect":
        collect()
    elif a.mode == "build":
        build(force=a.force or os.environ.get("FORCE") == "1")
    elif a.mode == "daily":
        build_daily()
    elif a.mode == "delete-richmenu":
        delete_richmenus()
    else:
        send()


if __name__ == "__main__":
    main()
