# 📬 週刊ニュースまとめ LINE Bot

8カテゴリのニュースを毎日自動で集め、1週間分を **表紙画像つきのカード形式（Flex メッセージ）** で LINE に届けます。

| カテゴリ | | カテゴリ | |
|---|---|---|---|
| 📰 主要ニュース | 🗾 日本経済 | 📈 株式市場 | 🏛️ 日本政治 |
| 🌍 世界経済 | 🌐 世界政治 | 💻 ITテック | 🚨 犯罪・事件 |

## しくみ（すべて無料）

```
[毎日 7:00]  GitHub Actions → Google ニュース RSS → data/news.json に追記
[日曜 8:30]  1週間分を Gemini で要約 → 表紙画像を作成 → LINE に1通送信
```

| 役割 | 使うもの | 費用・制限 |
|---|---|---|
| ニュース取得 | Google ニュース RSS | 無料・APIキー不要 |
| AI要約 | Gemini API（Google AI Studio） | 無料枠あり。キーなしでも見出しのみで動作 |
| 自動実行 | GitHub Actions | 公開リポジトリは無料 |
| 送信 | LINE Messaging API | 無料プラン月200通（週1回なら月4〜5通） |
| 動作確認 | Google Colab | 無料 |

> **なぜ自動実行は Colab ではなく GitHub Actions？**
> Colab はブラウザを閉じると止まり、決まった時刻に動かす機能がありません。
> そこで「Colab で試す → GitHub Actions で毎日自動実行」の2段構えにしています。コードは同じものです。

## ファイル構成

```
news_bot.py                      本体（収集・要約・画像作成・LINE送信）
colab_test.ipynb                 Colab での動作確認用ノート
requirements.txt                 必要なライブラリ
.github/workflows/weekly_news.yml  自動実行の設定
```

## セットアップ手順

### 1. LINE のチャネルを用意する
1. [LINE Developers](https://developers.line.biz/console/) でプロバイダーを選び、**Messaging API チャネル** を新規作成（既存のボットと分けるのがおすすめ）
2. 「Messaging API設定」タブ → **チャネルアクセストークン（長期）** を発行してコピー
3. 「チャネル基本設定」タブ → 下の方の **あなたのユーザーID**（`U` から始まる文字列）をコピー
4. 同じタブの QR コードからボットを友だち追加

### 2. （任意）Gemini の API キーを取る
[Google AI Studio](https://aistudio.google.com/apikey) で API キーを作成。
※ 無料枠の入力内容は Google のサービス改善に使われる場合があります（送るのは公開ニュースの見出しだけです）。

### 3. Colab で試す
1. `colab_test.ipynb` を Google ドライブにアップロードし、Colab で開く
2. 左の 🔑 に `LINE_CHANNEL_ACCESS_TOKEN` / `LINE_USER_ID` / `GEMINI_API_KEY` を登録
3. 上から順に実行 → LINE にまとめが届けば成功（Colab 版は表紙画像なし）

### 4. GitHub Actions で自動化する
1. GitHub で **公開（Public）リポジトリ** を作成し、このフォルダの中身をすべてアップロード
   （`.github` フォルダも忘れずに。表紙画像を LINE に表示するには公開リポジトリが必要です）
2. リポジトリの **Settings → Secrets and variables → Actions → New repository secret** で登録
   - `LINE_CHANNEL_ACCESS_TOKEN`
   - `LINE_USER_ID`（自分だけに届けたい場合。未登録だと友だち全員に一斉送信）
   - `GEMINI_API_KEY`（任意）
3. **Actions** タブ → `weekly-news-linebot` → **Run workflow** で `collect` を選んで実行 → 緑のチェックになればOK
4. 送信テストは `weekly` を選んで実行（1週間未満でも強制的にまとめて送ります）

あとは放っておけば、毎日収集・毎週日曜の朝にまとめが届きます。

## カスタマイズ

| やりたいこと | 変更する場所 |
|---|---|
| 送信の曜日・時刻 | `weekly_news.yml` の `cron`（UTC 表記。JST−9時間）。2行目を変えたら `Decide mode` の比較文字列も同じ値に |
| カテゴリの追加・検索語の変更 | `news_bot.py` の `CATEGORIES`（`query` に Google ニュースの検索語） |
| 紹介する見出し数 | `TOP_N` |
| AIモデル | Settings → Variables に `GEMINI_MODEL` を登録（既定 `gemini-3.5-flash-lite`） |

## 安全面のポイント
- トークンや API キーはコードに書かず、Colab シークレット / GitHub Secrets に保存
- 公開リポジトリに保存されるのは「ニュースの見出し・リンク・表紙画像」だけ。キー類は公開されません
- 記事本文はコピーせず、見出しと元記事へのリンクのみ扱います（個人の情報収集用途を想定）
- RSS 取得は1日1回・カテゴリごとに1秒間隔をあけて、相手サーバーに負担をかけないようにしています

## うまくいかないとき
- **LINE 送信が 401** → トークンの貼り間違い。発行し直して Secrets を更新
- **LINE 送信が 400** → `LINE_USER_ID` の誤り（チャネルアクセストークンと同じチャネルのIDか確認）
- **表紙画像が表示されない** → リポジトリが非公開になっていないか確認
- **要約が空** → Gemini キー未設定・無料枠超過・モデル名の変更。見出しだけでも届きます
- **60日以上 Actions が止まった** → GitHub は長期間更新のないリポジトリの定期実行を止めます。毎日のデータ保存で通常は防げますが、止まったら Actions タブから再有効化
