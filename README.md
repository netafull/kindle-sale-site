# 電書ポチ (Kindle本セール情報サイト)

サイト名にAmazon商標(Kindle等)を使うことはアソシエイト規約で禁止されているため、サイト名は「電書ポチ」。説明文中でKindleに言及するのは問題ない。

セール中のKindle本をAmazon Creators API から取得し、静的サイトとして自動公開するツールです。Cloud Schedulerから4時間ごとに起動され、GitHub Actionsで自動更新されます。

2026年にAmazonが旧PA-API v5(AWS Signature V4認証)を廃止し、OAuth2認証のCreators APIに全面移行したため、本ツールもCreators API前提で実装しています。

## 仕組み

```
GitHub Actions (Cloud Schedulerから4時間ごとに起動)
  → scripts/fetch_sales.py   Creators APIから割引中のKindle本を取得 → data/sales.json
  → scripts/generate_site.py HTML + RSS を生成 → docs/
  → GitHub Pages にデプロイ
```

外部ライブラリ不要(Python標準ライブラリのみ)。サーバー・維持費も不要です。

## セットアップ

### 1. Creators APIの認証情報を用意する

[Amazonアソシエイト・セントラル](https://affiliate.amazon.co.jp/) → ツール → Creators API → アプリケーションを作成 → 認証情報を作成、で**認証情報ID(Credential ID)**と**シークレット(Credential Secret)**を取得します(アソシエイト登録済みで販売実績があることが条件)。

- シークレットは作成直後の一度しか表示されないので、その場で必ずコピーして控えてください。紛失した場合は既存の認証情報を無効化し、新規作成するしかありません
- 認証情報の「バージョン」が `3.3`(Far East: JP/IN/AU向け)であることを前提に実装しています。別バージョンの場合はトークン取得方法が変わるため、その旨を伝えてください
- **アソシエイトタグ**(例: `xxxx-22`)も控えておきます

### 2. GitHubリポジトリを作成してpush

```sh
cd kindle-sale-site
git init && git add -A && git commit -m "initial commit"
gh repo create kindle-sale-site --public --source=. --push
```

### 3. Secretsを設定

リポジトリの Settings → Secrets and variables → Actions で以下を登録:

| Name | 値 |
|---|---|
| `CREATORSAPI_CREDENTIAL_ID` | Creators APIの認証情報ID |
| `CREATORSAPI_CREDENTIAL_SECRET` | Creators APIのシークレット |
| `CREATORSAPI_PARTNER_TAG` | `natafull-22` |

```sh
gh secret set CREATORSAPI_PARTNER_TAG --body "natafull-22"
gh secret set CREATORSAPI_CREDENTIAL_ID --body "<認証情報ID>"
gh secret set CREATORSAPI_CREDENTIAL_SECRET --body "<シークレット>"
```

### 4. GitHub Pagesを有効化

Settings → Pages → Source を **GitHub Actions** に設定。

### 5. 動作確認

Actions タブ →「Update Kindle sale site」→ Run workflow で手動実行。成功すると `https://<ユーザー名>.github.io/kindle-sale-site/` で公開されます。以降は Cloud Scheduler の設定(現在は4時間ごと)に従って自動更新されます。

## カスタマイズ (config.json)

- `site_title` / `site_description` / `site_url` — サイト情報。`site_url` はRSSに使うので公開URLに書き換えてください
- `min_saving_percent` — 掲載する最低割引率(デフォルト30%)
- `pages_per_genre` — ジャンルごとの取得ページ数(1ページ=10冊)。増やすとAPIリクエスト数も増えるので注意
- `genres` — ジャンルと Browse Node ID。Amazonのカテゴリページ URL の `node=` パラメータから取得できます。`総合`(`2275256051`)と`コミック`(`2293143051`)は実データで動作確認済み。`ビジネス・経済`(`5347106051`)と`文学・評論`(`2275257051`)は未検証なので、実際の掲載内容が想定と違う場合はNode IDを見直してください
- **`minSavingPercent`パラメータは使用禁止**: Creators APIのバグで、これを送ると検索結果が壊れます(件数激減・物理商品混入・savings情報消失を実データで確認済み)。そのため割引率での絞り込みはAPIに頼らず、`scripts/fetch_sales.py`が取得後にクライアント側で行っています(`min_saving_percent`はこのクライアントフィルタの閾値)。保険として`productGroup`に`"Ebook"`を含む商品だけに絞るフィルタも入れています

## 状態ファイルのマージ設定(クローン後に1回)

`data/campaign_state.json`(企画の初検出日)はCIと手元の実行の両方が書き換えるため、
`git pull --rebase`のたびにコンフリクトします。放置するとコンフリクトマーカーが
混入したままコミットされる事故につながるため、専用のマージドライバを用意しています。

```sh
sh scripts/setup_merge_driver.sh
```

一度実行すれば、以降のコンフリクトは「first_seenは古い方、last_seenは新しい方」を
採る規則で自動解決されます(`scripts/merge_state.py`)。

## ローカルでのテスト

キーをコマンドに直接打つとシェル履歴に残るため、`.env` ファイル(gitignore済み)を使います。

```sh
cp .env.example .env   # .env を開いて実際のキーを記入する
set -a; source .env; set +a
python3 scripts/fetch_sales.py
python3 scripts/generate_site.py
open docs/index.html
```

## ブログ埋め込みウィジェット

外部ブログの記事末尾などに、以下のスニペットを貼り付けると、開催中のセール本トップ数冊が自動更新で表示されます(`docs/widget.json` を定期的にfetchするだけなので、記事側の再編集は不要です)。

```html
<div id="densho-widget"><a href="https://book.netaful.jp/">Kindle本セール情報「電書ポチ」</a></div>
<script src="https://book.netaful.jp/widget.js" async></script>
```

- `id="densho-widget"` の要素がJSの描画先です。JS読み込み前・失敗時は中のリンクがそのまま表示されるフォールバックになります
- 表示冊数は `data-count` 属性(1〜5、省略時3)で変更できます

```html
<div id="densho-widget" data-count="5">
  <a href="https://book.netaful.jp/">Kindle本セール情報「電書ポチ」</a>
</div>
<script src="https://book.netaful.jp/widget.js" async></script>
```

`docs/widget.json` の `manga_books` は、マンガだけのセール本リスト(`books` と同じ項目、割引率の高い順、最大 `widget_manga_pool_size` 件・既定10)です。漫画ポチが「セール」のお知らせ行に使います。マンガ判定はジャンル「マンガ」のスキャン結果と、企画名にマンガ/コミック/漫画を含む企画(小説系を含む企画を除く)の商品のみで、`data/sales.json` の `manga_items` に保存されます。判定できない本は含めず、Amazon APIの呼び出しは増えません。

`docs/widget.json` の `sale_campaigns` は、開催中のセール企画の一覧です(`name` 表示用企画名・`url` Amazon企画ページ・`total` 冊数・`since` 初検出日時・`is_manga` マンガ企画か・`max_percent_off` 企画内の最大割引率(整数。保存済みの上位N件の実測で、価格30円未満・定価なしは除外、該当なしはnull)・`sample_titles` 企画内の代表作品名(0〜2件の文字列配列。割引率の高い順に、レーベル名の括弧書き・【合本版】などの【…】・巻数を落として作品名に整え、同じ作品の別巻は1つにまとめ、18文字を超えたら「…」で切る。除外条件は `max_percent_off` と同じ。漫画ポチが企画名の下に小さく添える))。漫画ポチがお知らせ欄に「企画名＋企画ページへのリンク」を出すために使います。企画名先頭の【対象作品◯点以上】は削り、同名の企画は新しい方だけ残します。並びはマンガ企画が先で、その中は新しい順、続けてマンガ以外の企画で、最大 `widget_campaign_pool_size` 件・既定6です。企画の開催中はAPIから判定できないため、初検出(`since`)が `widget_campaign_max_age_days` 日(既定30)より古い企画と、`since` が無い/解釈できない企画は出しません。`is_manga` の判定は `manga_books` と同じ(企画名にマンガ/コミック/漫画/漫祭を含み、小説系を含まない)。URLがAmazon以外・冊数0・商品なしの企画は除きます。`data/sales.json` の既存の `campaigns` から作るので、Amazon APIの呼び出しは増えません。

動作確認用のテストページは `docs/widget-test.html`。公開物には含めない(workflow で公開前に削除し、ページ自体も noindex) (`python3 scripts/generate_site.py` 実行後に `open docs/widget-test.html` で確認可能)。

## 出版社別・型別の個別ページ

トップページだけでは検索のロングテールを拾えないため、繰り返し開催される単位ごとに固定URLのページを生成しています(`docs/publishers/<slug>/` と `docs/formats/<slug>/`)。

- **出版社ページ**: 企画名から出版社を判定します。対応表は `scripts/generate_site.py` の `PUBLISHERS`(キュレーション済み。企画名に含まれる語で照合し、最初に当たった出版社を採用)。開催実績のある出版社だけページができます
- **型ページ**: 「週末セール」「均一セール」「ポイント還元フェア」「季節ビッグセール」の4型(`FORMATS`)。型は重なってよいので、1つの企画が複数の型に属せます
- 各ページには開催中の企画(代表商品つき)と開催履歴(企画名・期間・対象冊数)を載せ、トップページにはナビゲーションのチップを追加しています。sitemap.xml にも含めます

開催履歴の元データは2つです。

- `data/campaign_state.json`: CIがコミットする唯一の状態ファイル。**終了した企画も落とさず全件を保持します**(以前は14日の猶予期間を過ぎると剪定していました)。ここから落とすと履歴が永久に失われるためで、初検出日を守るという猶予期間の目的も保持で自動的に満たされます。エントリの形式とマージドライバ(`scripts/merge_state.py`)は従来どおりです。各エントリの `peak_total` は企画の過去最大の対象冊数で、今回の対象がその10%未満に激減した企画(日替わりセールの休みの側)を終了とみなして掲載しない判定に使います
- `data/campaign_history.json`: 剪定していた時代の開催分(2026-07-22〜11-13)を、状態ファイルのgit履歴から復元した種データ。静的な補完分で、以後は更新しません

履歴の期間はAmazon公式の開催期間ではなく、当サイトで掲載を確認した期間(初検出日〜最終検出日)で、ページ上にもその旨を明記しています。

## テスト

```sh
python3 -m unittest discover -s tests -v
```

APIは呼ばず、ダミーデータだけで `manga_books` と `sale_campaigns` の判定・並び順・除外・`books` が変わらないことを確認します。

## 注意事項

- Creators APIには「30日間APIから売上が発生しないとアクセス停止」等、旧PA-API同様の利用条件が引き継がれています
- 生成ページには景表法・アソシエイト規約対応の注意書き(価格は取得時点のもの/アソシエイト開示)を含めています
- セール「企画」単位(「○○フェア」など)の一覧はAPIでは取得できません。必要であれば特集ページの取得処理を追加する拡張が可能です
