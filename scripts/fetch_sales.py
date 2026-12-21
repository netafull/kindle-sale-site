#!/usr/bin/env python3
"""Amazon Creators API からセール中のKindle本を取得して data/sales.json に保存する。

2026年、Amazonは旧PA-API v5 (AWS Signature V4認証) を廃止し、
OAuth2認証のCreators APIに全面移行した。認証情報バージョン3.3
(Far East: JP/IN/AU) 向けのLwA(Login with Amazon)フローを使う。

必要な環境変数:
  CREATORSAPI_CREDENTIAL_ID     : Creators APIの認証情報ID
  CREATORSAPI_CREDENTIAL_SECRET : Creators APIの認証情報シークレット
  CREATORSAPI_PARTNER_TAG       : アソシエイトタグ (例: xxxx-22)
"""

from __future__ import annotations

import datetime
import json
import os
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.request
from pathlib import Path

TOKEN_URL = "https://api.amazon.co.jp/auth/o2/token"
API_URL = "https://creatorsapi.amazon/catalog/v1/searchItems"
NODES_URL = "https://creatorsapi.amazon/catalog/v1/getBrowseNodes"
SCOPE = "creatorsapi::default"
MARKETPLACE = "www.amazon.co.jp"

# 「Kindle Events」ノード。開催中のセール企画が子ノードとしてぶら下がる
EVENTS_NODE_ID = "204336703051"

ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = ROOT / "config.json"
OUTPUT_PATH = ROOT / "data" / "sales.json"
# 企画ごとの初検出日。セール終了日はAPIから取得できない(dealDetailsは
# 企画セールでは常に空)ため、「いつから掲載しているか」を自前で記録する。
# CIがこのファイルをコミットして毎時実行をまたいで永続化する。
# このファイルはCIがコミットする唯一の状態ファイルで、出版社別・型別の
# 個別ページ(generate_site.py)の開催履歴の元データにもなる。そのため
# 検出されなくなった企画も落とさず全件を保持し続ける(下記
# merge_retained_entries を参照)
STATE_PATH = ROOT / "data" / "campaign_state.json"
# 送信予定の通知の置き場。実際の送信はサイトが公開されたあとに
# scripts/notify.py が行う。コミットしない一時ファイル
NOTIFY_PATH = ROOT / "data" / "pending_notification.json"

# 日替わりセールは休みの側の企画ノードが対象1000冊→3〜8冊に激減し、
# 終了後も3冊だけ残る。「3冊以上」だけでは開催中として載り続けるため、
# 過去最大の対象冊数のこの割合を下回ったら終了とみなす
ENDED_TOTAL_RATIO = 0.1
# 同名の企画どうしを「同じセールの器」とみなす初検出日の差(日)。
# これを超えて離れた同名は別の回なので、古い回が新しい回を隠さないよう両方残す
SAME_NAME_MAX_GAP_DAYS = 30

RESOURCES = [
    "itemInfo.title",
    "itemInfo.byLineInfo",
    "itemInfo.classifications",
    "images.primary.medium",
    # savingBasis(定価)とsavings(割引)はpriceリソースに内包されて返る
    "offersV2.listings.price",
    "offersV2.listings.isBuyBoxWinner",
    "offersV2.listings.loyaltyPoints",
]


def series_key(title: str) -> str:
    """同一シリーズの巻違いをまとめるための正規化キーを作る。

    括弧内(巻数・レーベル名)と数字・空白を取り除く。巻違いの表記ゆれ
    (タイトルの繰り返し等)があるため、比較はis_same_seriesの前方一致で行う。
    """
    t = re.sub(r"[（(【\[].*?[）)】\]]", "", title)
    t = re.sub(r"[0-9０-９]+", "", t)
    t = re.sub(r"第.{1,3}巻", "", t)
    return re.sub(r"\s+", "", t) or title


def is_same_series(key: str, seen_keys: set[str]) -> bool:
    """前方一致でシリーズの同一性を判定する。

    「モブサイコ」と「モブサイコモブサイコ」(巻によってタイトル表記が
    繰り返されるゆれ)を同一視するため。誤結合を避けるため、短い方が
    4文字未満の場合は完全一致のみ許す。
    """
    for s in seen_keys:
        short, long_ = (key, s) if len(key) <= len(s) else (s, key)
        if short == long_:
            return True
        if len(short) >= 4 and long_.startswith(short):
            return True
    return False


def pick(d: dict, *keys):
    """複数の想定キー名から最初に見つかった値を返す(レスポンスの大文字小文字ゆれ対策)。"""
    for key in keys:
        if key in d:
            return d[key]
    return None


def get_access_token(credential_id: str, credential_secret: str) -> str:
    body = json.dumps(
        {
            "grant_type": "client_credentials",
            "client_id": credential_id,
            "client_secret": credential_secret,
            "scope": SCOPE,
        }
    )
    req = urllib.request.Request(
        TOKEN_URL,
        data=body.encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as res:
        payload = json.loads(res.read().decode("utf-8"))
    return payload["access_token"]


# セール本の発見効率を上げるため複数のソート順で検索する。
# Featuredだけだと割引本の遭遇率が低く、安い順はセール本(99円〜)が
# 上位に集まりやすい
SORT_ORDERS = ["Featured", "Price:LowToHigh"]


def search_items(
    access_token: str,
    partner_tag: str,
    *,
    browse_node_id: str | None,
    item_page: int,
    sort_by: str,
) -> dict:
    # 注意: minSavingPercentは絶対に送らないこと。Creators APIのバグで、
    # このパラメータを付けると検索結果が壊れる(件数が激減し、Kindle本
    # 以外の物理商品が混入し、savings情報も返らなくなる)ことを実データで
    # 確認済み。割引の絞り込みはparse_items側のクライアントフィルタで行う
    body = {
        "partnerTag": partner_tag,
        "partnerType": "Associates",
        "marketplace": MARKETPLACE,
        "searchIndex": "KindleStore",
        "itemPage": item_page,
        "itemCount": 10,
        "sortBy": sort_by,
        "resources": RESOURCES,
    }
    if browse_node_id:
        body["browseNodeId"] = browse_node_id

    payload = json.dumps(body)
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
        "x-marketplace": MARKETPLACE,
    }
    req = urllib.request.Request(
        API_URL, data=payload.encode("utf-8"), headers=headers, method="POST"
    )
    with urllib.request.urlopen(req, timeout=30) as res:
        return json.loads(res.read().decode("utf-8"))


def get_campaign_candidates(access_token: str, partner_tag: str) -> list[dict]:
    """Kindle Eventsノードの子から、セール企画の候補一覧を新しい順に返す。

    子ノードには内部コード名(MD_ST_KU_..等)やテスト・終了済み企画も
    混ざっているため、日本語名を持つものだけに絞る。実際に開催中か
    どうかは呼び出し側が商品検索で確認する。
    """
    body = {
        "partnerTag": partner_tag,
        "partnerType": "Associates",
        "marketplace": MARKETPLACE,
        "browseNodeIds": [EVENTS_NODE_ID],
        "resources": ["browseNodes.children"],
    }
    req = urllib.request.Request(
        NODES_URL,
        data=json.dumps(body).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json",
            "x-marketplace": MARKETPLACE,
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as res:
        payload = json.loads(res.read().decode("utf-8"))

    candidates = []
    for node in (payload.get("browseNodesResult") or {}).get("browseNodes") or []:
        for child in node.get("children") or []:
            name = (child.get("displayName") or "").strip().strip('"').strip()
            child_id = child.get("id")
            if not child_id or not name:
                continue
            if not re.search(r"[ぁ-んァ-ヶ一-龯]", name):
                continue  # 内部コード名(英数字のみ)を除外
            if re.search(r"test", name, re.IGNORECASE):
                continue
            candidates.append({"id": child_id, "name": name})
    # ノードIDは作成順に増えるようなので、ID降順=新しい企画順とみなす
    candidates.sort(key=lambda c: int(c["id"]), reverse=True)
    return candidates


# リトライを使い切って取得を諦めた回数。企画が0冊になったとき
# 「本当にセール品が無い(開催前・終了済み)」のか「APIが落ちて取れなかった」
# のかを区別するために数える。区別できないと、掲載中の企画を取りこぼしで
# 落としたまま公開してしまうし、不採用ログを見ても原因が分からない
GIVE_UPS = 0

# 429が連続した回数(成功した応答で0に戻る)。共有のAmazon枠(家電ポチ・
# 漫画ポチと共通)が尽きているときに、リトライを重ねて無駄打ちしない
CONSECUTIVE_429 = 0
MAX_CONSECUTIVE_429 = 5
RETRY_AFTER_MAX_SEC = 60


def retry_after_seconds(e: urllib.error.HTTPError, default: float) -> float:
    """429応答のRetry-After(秒)を読む。無い・読めないときはdefault。上限60秒"""
    try:
        raw = e.headers.get("Retry-After") if e.headers else None
        if raw is None:
            return default
        return max(0.0, min(float(raw), RETRY_AFTER_MAX_SEC))
    except (TypeError, ValueError, AttributeError):
        return default


def on_rate_limited(e: urllib.error.HTTPError, attempt: int) -> bool:
    """429を受けたときの共通処理。リトライするならTrue(待機済み)。

    連続回数が上限に達したら、それ以上リクエストせずに終了する
    """
    global CONSECUTIVE_429
    CONSECUTIVE_429 += 1
    if CONSECUTIVE_429 >= MAX_CONSECUTIVE_429:
        print(
            f"[error] 429が連続{CONSECUTIVE_429}回起きました。共有のAmazon枠を"
            "使い切っている可能性が高いため、これ以上リクエストせず中止します",
            file=sys.stderr,
        )
        sys.exit(1)
    if attempt < 2:
        time.sleep(retry_after_seconds(e, 5 * (attempt + 1)))
        return True
    return False


def give_up(label: str, reason: str) -> dict:
    """リトライ上限に達したことを記録する。戻り値は従来どおり空のdict。"""
    global GIVE_UPS
    GIVE_UPS += 1
    print(f"[warn] {label}: {reason}", file=sys.stderr)
    return {}


def search_with_retry(
    auth: dict,
    partner_tag: str,
    *,
    browse_node_id: str | None,
    item_page: int,
    sort_by: str,
    label: str,
) -> dict:
    """search_itemsを429/401/ネットワークエラーに耐性を持たせて呼ぶ。

    authは {"token", "id", "secret"} を持つdict。401時はtokenを再取得して
    差し替える(呼び出し側にも新tokenが見えるようdictで持ち回る)。
    """
    global CONSECUTIVE_429
    for attempt in range(3):
        try:
            res = search_items(
                auth["token"],
                partner_tag,
                browse_node_id=browse_node_id,
                item_page=item_page,
                sort_by=sort_by,
            )
            CONSECUTIVE_429 = 0
            return res
        except urllib.error.HTTPError as e:
            if e.code == 401 and attempt < 2:
                try:
                    auth["token"] = get_access_token(auth["id"], auth["secret"])
                except (urllib.error.URLError, TimeoutError, OSError):
                    pass
                continue
            if e.code == 429 and on_rate_limited(e, attempt):
                continue
            return give_up(
                label,
                f"HTTP {e.code} {e.read().decode('utf-8', 'replace')[:300]}",
            )
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            if attempt < 2:
                time.sleep(5 * (attempt + 1))
                continue
            return give_up(label, str(e))
    return give_up(label, "リトライ上限に達しました")


def get_candidates_with_retry(auth: dict, partner_tag: str) -> list[dict]:
    """get_campaign_candidatesを401/429/ネットワークエラーに耐性を持たせて呼ぶ。

    ここは企画セクション全体の入口で、1回失敗しただけで掲載企画が
    丸ごと0件になる。商品検索と同じだけ粘る必要がある
    """
    global CONSECUTIVE_429
    for attempt in range(3):
        try:
            res = get_campaign_candidates(auth["token"], partner_tag)
            CONSECUTIVE_429 = 0
            return res
        except urllib.error.HTTPError as e:
            if e.code == 401 and attempt < 2:
                try:
                    auth["token"] = get_access_token(auth["id"], auth["secret"])
                except (urllib.error.URLError, TimeoutError, OSError):
                    pass
                continue
            if e.code == 429 and on_rate_limited(e, attempt):
                continue
            give_up(
                "企画一覧の取得",
                f"HTTP {e.code} {e.read().decode('utf-8', 'replace')[:300]}",
            )
            return []
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            if attempt < 2:
                time.sleep(5 * (attempt + 1))
                continue
            give_up("企画一覧の取得", str(e))
            return []
    give_up("企画一覧の取得", "リトライ上限に達しました")
    return []


def dedupe_series(items: list[dict]) -> list[dict]:
    """お得度順に並んだリストから、同一シリーズの巻違いを畳む。"""
    series_seen: set[str] = set()
    deduped = []
    for item in items:
        key = series_key(item["title"])
        if is_same_series(key, series_seen):
            continue
        series_seen.add(key)
        deduped.append(item)
    return deduped


# 漫画ポチ(別サイト)が「セール」のお知らせ行に使うマンガ専用リストの元データ。
# sales.jsonにはジャンル情報が無く、othersは全ジャンル混在の上位24冊しか
# 残らないため、後から「マンガだけ」を取り出せない。そこで取得済みの
# ジャンル別スキャン結果と企画の商品に印を付けて別リストとして残す。
# API呼び出しは一切増やさない(取得済みデータの仕分けだけ)
MANGA_GENRE_NAME = "マンガ"
# 企画名にこれを含む企画の商品はマンガとみなす
MANGA_CAMPAIGN_RE = re.compile(r"マンガ|コミック|漫画|漫祭")
# 「コミック＆ノベルフェア」のように小説が混ざる企画は、漫画でない本を
# 混ぜるより取りこぼす方がよいので対象外にする
NOVEL_CAMPAIGN_RE = re.compile(r"ノベル|小説|文庫")


def is_manga_campaign_name(name: str) -> bool:
    """企画名からマンガ企画か判定する(generate_site.py の sale_campaigns も共有)"""
    name = name or ""
    return bool(MANGA_CAMPAIGN_RE.search(name)) and not NOVEL_CAMPAIGN_RE.search(name)


# sales.jsonに残すマンガ候補の上限。表示側で異常価格を除いて絞るため余裕を持たせる
MANGA_ITEMS_LIMIT = 100


def collect_manga_items(genres: list[dict], campaigns: list[dict]) -> list[dict]:
    """マンガと判定できる商品を、割引率の高い順に返す(判定できないものは含めない)。

    判定の根拠は2つだけ: ①ジャンル「マンガ」のスキャンで取れた商品、
    ②企画名にマンガ/コミック/漫画を含む企画(小説系の語を含む企画は除く)の商品
    """
    pool: dict[str, dict] = {}
    for genre in genres:
        if genre.get("name") != MANGA_GENRE_NAME:
            continue
        for b in genre.get("items") or []:
            pool.setdefault(b["asin"], b)
    for c in campaigns:
        if not is_manga_campaign_name(c.get("name") or ""):
            continue
        for b in c.get("items") or []:
            pool.setdefault(b["asin"], b)
    ranked = sorted(
        pool.values(),
        key=lambda x: (x.get("percent_off") or 0, x.get("points_percent") or 0),
        reverse=True,
    )
    return dedupe_series(ranked)[:MANGA_ITEMS_LIMIT]


def parse_items(
    response: dict, partner_tag: str, min_saving: int
) -> tuple[list[dict], int]:
    """(掲載対象のリスト, 割引不足で除外した件数) を返す。"""
    items = []
    no_discount = 0
    search_result = pick(response, "searchResult", "SearchResult") or {}
    for item in pick(search_result, "items", "Items") or []:
        asin = pick(item, "asin", "ASIN")
        item_info = pick(item, "itemInfo", "ItemInfo") or {}
        title = pick(pick(item_info, "title", "Title") or {}, "displayValue", "DisplayValue")
        offers = pick(item, "offersV2", "OffersV2") or {}
        listings = pick(offers, "listings", "Listings") or []
        if not asin or not title or not listings:
            continue

        # searchIndex=KindleStoreだけでは物理商品が紛れ込むため、
        # productGroupに"Ebook"を含むものだけに絞り込む。
        # bindingは"Kindle版"(雑誌)や"コミック"(コミック)などジャンルにより
        # 表記が割れて信頼できないが、productGroupは実データで
        # "Ebook" / "Digital Ebook Purchase" のように一貫していた
        classifications = pick(item_info, "classifications", "Classifications") or {}
        product_group = pick(classifications, "productGroup", "ProductGroup") or {}
        product_group_value = pick(product_group, "displayValue", "DisplayValue") or ""
        if "ebook" not in product_group_value.lower():
            continue

        # 複数出品がある場合は購入ボックス(実際に買われる出品)を優先する
        listing = next(
            (
                l
                for l in listings
                if pick(l, "isBuyBoxWinner", "IsBuyBoxWinner")
            ),
            listings[0],
        )
        price_block = pick(listing, "price", "Price") or {}
        money = pick(price_block, "money", "Money") or {}
        price = pick(money, "amount", "Amount")
        if price is None:
            continue
        # 金額は浮動小数点数(例: 499.0)で返る。円は整数なので丸める
        price = int(round(price))
        # ¥0の本は除外する。青空文庫系の恒久無料本が「100%OFF」として
        # ランキング上位を占拠してしまい、セール情報としてはノイズになる
        if price == 0:
            no_discount += 1
            continue

        basis_block = pick(price_block, "savingBasis", "SavingBasis") or {}
        basis_money = pick(basis_block, "money", "Money") or {}
        basis = pick(basis_money, "amount", "Amount")
        basis = int(round(basis)) if basis is not None else None

        savings = pick(price_block, "savings", "Savings") or {}
        percent_off = pick(savings, "percentage", "Percentage")
        if percent_off is None and basis and basis > price:
            percent_off = round((basis - price) / basis * 100)

        loyalty = pick(listing, "loyaltyPoints", "LoyaltyPoints") or {}
        points = pick(loyalty, "points", "Points")
        # ポイント数のみが返るため、還元率は価格から自前で算出する
        points_percent = (
            round(points / price * 100) if points and price else None
        )

        # minSavingPercentはAPI側で無視されることが実データで確認された
        # (割引なし商品が多数返ってくる)ため、割引の有無はここで判定する。
        # 割引率とポイント還元率の合算が閾値を下回る本は掲載しない
        if (percent_off or 0) + (points_percent or 0) < min_saving:
            no_discount += 1
            continue

        contributors = pick(
            pick(item_info, "byLineInfo", "ByLineInfo") or {},
            "contributors",
            "Contributors",
        ) or []
        author = ", ".join(
            n for c in contributors if (n := pick(c, "name", "Name"))
        ) or None

        images = pick(item, "images", "Images") or {}
        medium = pick(pick(images, "primary", "Primary") or {}, "medium", "Medium") or {}
        image = pick(medium, "url", "URL")

        url = pick(item, "detailPageURL", "DetailPageURL") or (
            f"https://www.amazon.co.jp/dp/{asin}?tag={partner_tag}"
        )

        items.append(
            {
                "asin": asin,
                "title": title,
                "author": author,
                "price": price,
                "list_price": basis,
                "percent_off": percent_off,
                "points": points,
                "points_percent": points_percent,
                "image": image,
                "url": url,
            }
        )
    return items, no_discount


def load_state() -> dict:
    """企画の初検出日を読む。壊れていたら中止する。

    そのまま先に進むと初検出日が全件今日にリセットされ、サイトは
    「本日から掲載」だらけになり、RSSはguidに開始日を含むため全企画を
    新着として再配信してしまう。CIがその結果をコミットする前に止める
    """
    try:
        raw = STATE_PATH.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}  # 初回実行時は状態ファイルが無くて当然
    # gitのコンフリクトマーカーが混入したまま
    # コミットされた事故が姉妹サイトで実際に起きたため明示的に検出する
    if "<<<<<<<" in raw or ">>>>>>>" in raw:
        print(
            f"[error] {STATE_PATH.name} にコンフリクトマーカーが混入しています。"
            "初検出日が失われるため中止します",
            file=sys.stderr,
        )
        sys.exit(1)
    try:
        return json.loads(raw)
    except json.JSONDecodeError as e:
        print(
            f"[error] {STATE_PATH.name} が壊れています ({e})。"
            "初検出日が失われるため中止します",
            file=sys.stderr,
        )
        sys.exit(1)


def is_positive_int(v) -> bool:
    """正の整数か。boolはintの子クラスなので除く(stateの手編集・破損対策)。"""
    return isinstance(v, int) and not isinstance(v, bool) and v > 0


def next_peak_total(prev, total):
    """企画の過去最大の対象冊数を更新する。不正値は無視し、どちらも無ければNone。"""
    vals = [v for v in (prev, total) if is_positive_int(v)]
    return max(vals) if vals else None


def is_shrunk_campaign(total, peak_total) -> bool:
    """対象冊数が過去最大から激減していれば終了とみなす。

    totalが取れていない(None)ときは判定しない。API不調で終了扱いにして
    掲載中の企画を落とさないため。
    """
    if not is_positive_int(total) or not is_positive_int(peak_total):
        return False
    return total < peak_total * ENDED_TOTAL_RATIO


def normalize_campaign_name(name: str) -> str:
    """同名判定用。「年末祭」と「 年末祭」のような空白・全半角・大小の違いを無視する。"""
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", name or "")).lower()


def dedupe_same_name_campaigns(
    campaigns: list[dict], state: dict, today: str
) -> tuple[list[dict], list[str]]:
    """同名企画(セールの器が2つ)のうち、対象冊数の多い方だけ残す。

    返り値は(残す企画, 落とした理由の一覧)。並び順は変えない。同数なら
    初検出日が新しい方、それも同じならnode_idが大きい方。stateに無い企画は
    今日=最新とみなす。初検出日の差がSAME_NAME_MAX_GAP_DAYSを超える組は
    別の回なので落とさない。
    """

    def first_seen_of(c: dict) -> datetime.date:
        entry = state.get(c["node_id"])
        raw = entry.get("first_seen") if isinstance(entry, dict) else None
        try:
            return datetime.date.fromisoformat(raw or today)
        except (TypeError, ValueError):
            return datetime.date.fromisoformat(today)

    def rank(c: dict):
        total = c.get("total")
        return (
            total if is_positive_int(total) else 0,
            first_seen_of(c),
            int(c["node_id"]),
        )

    kept = []
    dropped = []
    for c in campaigns:
        key = normalize_campaign_name(c["name"])
        beaten_by = next(
            (
                d
                for d in campaigns
                if d is not c
                and normalize_campaign_name(d["name"]) == key
                and abs((first_seen_of(d) - first_seen_of(c)).days)
                <= SAME_NAME_MAX_GAP_DAYS
                and rank(d) > rank(c)
            ),
            None,
        )
        if beaten_by is None:
            kept.append(c)
        else:
            dropped.append(
                f"{c['name']}(node {c['node_id']}・対象{c.get('total')}冊・"
                f"同名で対象が多い node {beaten_by['node_id']} を優先)"
            )
    return kept, dropped


def merge_retained_entries(state: dict, new_state: dict) -> int:
    """今回検出されなかった企画の記録を new_state に引き継ぎ、件数を返す。

    以前は猶予期間(14日)を過ぎた企画を状態から落としていたが、状態ファイル
    はCIがコミットする唯一のファイルで、ここから落とすと開催履歴が永久に
    失われる。出版社別・型別の個別ページが開催履歴の元データとして使う
    ため、検出されなくなった企画も含めて全件を保持する。検出条件を一時的に
    満たさなくなっただけで初検出日がリセットされるのを防ぐ、という猶予期間
    の本来の目的も、保持し続ければ自動的に満たされる。
    日付が壊れているエントリだけは履歴として使えないため引き継がない
    """
    kept = 0
    dropped = 0
    for node_id, entry in state.items():
        if node_id in new_state:
            continue
        last_seen = entry.get("last_seen") or entry.get("first_seen")
        try:
            datetime.date.fromisoformat(last_seen)
        except (TypeError, ValueError):
            dropped += 1  # 日付が壊れているエントリは破棄する
            continue
        new_state[node_id] = entry
        kept += 1
    if dropped:
        print(
            f"[warn] 日付が壊れているため{dropped}件の企画記録を引き継ぎませんでした",
            file=sys.stderr,
        )
    return kept


def write_pending_notifications(notifications: list[dict]) -> None:
    """送信予定の通知を書き出す。送信するのはデプロイ後のscripts/notify.py。

    以前はここで直接ntfyへ送っていたが、この後に控えるサイト生成・状態の
    コミット・Pagesデプロイのどれかが失敗すると「通知は届いたのにサイトは
    前回のまま」になっていた。送るものが無いときは前回の残骸を送って
    しまわないようファイルごと消す
    """
    if not notifications:
        NOTIFY_PATH.unlink(missing_ok=True)
        return
    NOTIFY_PATH.parent.mkdir(parents=True, exist_ok=True)
    NOTIFY_PATH.write_text(
        json.dumps(notifications, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def main() -> int:
    credential_id = os.environ.get("CREATORSAPI_CREDENTIAL_ID")
    credential_secret = os.environ.get("CREATORSAPI_CREDENTIAL_SECRET")
    partner_tag = os.environ.get("CREATORSAPI_PARTNER_TAG")
    if not all([credential_id, credential_secret, partner_tag]):
        print(
            "環境変数 CREATORSAPI_CREDENTIAL_ID / CREATORSAPI_CREDENTIAL_SECRET / "
            "CREATORSAPI_PARTNER_TAG を設定してください",
            file=sys.stderr,
        )
        return 1

    # 状態ファイルの検証はAPIを叩く前に済ませる。壊れているまま取得を
    # 走らせても最後に中止するだけで、API消費が丸ごと無駄になる
    state = load_state()

    try:
        access_token = get_access_token(credential_id, credential_secret)
    except urllib.error.HTTPError as e:
        print(
            f"[error] トークン取得に失敗: HTTP {e.code} "
            f"{e.read().decode('utf-8', 'replace')[:300]}",
            file=sys.stderr,
        )
        return 1

    config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    min_saving = config.get("min_saving_percent", 20)
    pages = config.get("pages_per_genre", 3)
    max_campaigns = config.get("max_campaigns", 6)
    campaign_max_pages = config.get("campaign_max_pages", 5)
    campaign_scan_limit = config.get("campaign_scan_limit", 15)
    items_per_campaign = config.get("items_per_campaign", 12)

    auth = {
        "token": access_token,
        "id": credential_id,
        "secret": credential_secret,
    }
    sort_key = lambda x: (x["percent_off"] or 0) + (x["points_percent"] or 0)  # noqa: E731

    # --- セール企画 (Kindle Eventsの子ノードから自動発見) ---
    campaigns = []
    candidates = get_candidates_with_retry(auth, partner_tag)
    # 候補に挙がったのに採用しなかった企画を残す。新しい企画が載らないとき、
    # そもそも候補に出ていないのか、セール品が足りず落ちたのかを切り分ける
    skipped = []
    # 開催前の企画ノードは商品がまだ割り当てられておらず、Amazon側が
    # 別ノードと同じ内容を返すことがある(実例: 8月2〜4週のマンガ週末
    # セールが3つとも同一の23冊)。既に採用した企画とほぼ同じ顔ぶれなら
    # 中身のない箱とみなして掲載しない
    accepted_asin_sets: list[tuple[str, set]] = []
    # 激減で終了とみなして落とした企画の数。落としても検索リクエストは
    # 使い済みなので、掲載枠を1つ使ったものとして数える。数えないと、
    # 落とすたびに次の候補を余分に走査してAmazonへのリクエストが増える
    ended_count = 0
    # 取得に失敗したせいで、前から追っていた企画を落とそうとしている場合を
    # 控える。「企画が全部消えたら中止」だけでは、30件中25件が取りこぼしで
    # 消えても5件残っていれば公開されてしまう(家電ポチと同じ穴)
    lost: list[str] = []
    if candidates:
        print(
            f"企画候補: {len(candidates)}件 "
            f"(うち上位{min(campaign_scan_limit, len(candidates))}件をスキャン)"
        )
    for cand in candidates[:campaign_scan_limit]:
        if len(campaigns) + ended_count >= max_campaigns:
            break
        items: list[dict] = []
        seen: set[str] = set()
        total = None
        # 不採用のとき、検索が商品を返していないのか、返ってきたが
        # 割引が足りないのかを区別できるようにする
        fetched = 0
        give_ups_before = GIVE_UPS
        failed_pages: list[int] = []
        for page in range(1, campaign_max_pages + 1):
            before_page = GIVE_UPS
            res = search_with_retry(
                auth,
                partner_tag,
                browse_node_id=cand["id"],
                item_page=page,
                sort_by="Featured",
                label=f"企画 {cand['name']} page {page}",
            )
            if GIVE_UPS > before_page and page > 1:
                failed_pages.append(page)
            if total is None:
                total = (res.get("searchResult") or {}).get("totalResultCount")
            fetched += len(
                pick(res.get("searchResult") or {}, "items", "Items") or []
            )
            # 企画ノードに入っている時点でAmazonがセール対象として括った本
            # なので、全Kindle本を対象にするジャンル別スキャンのような
            # 割引率のしきい値はかけない。実データでも、しきい値で落ちていた
            # 本の99%は「値引きはされているが20%に届かない」本だった
            parsed_items, _ = parse_items(res, partner_tag, 0)
            for parsed in parsed_items:
                if parsed["asin"] not in seen:
                    seen.add(parsed["asin"])
                    items.append(parsed)
            time.sleep(1.2)
            # 商品が1件も返らない企画は開催前か終了済みとみなし深追いしない。
            # 以前は「1ページ目でセール品3冊未満」で打ち切っていたが、
            # 検索順は割引率と無関係なため、対象1000冊の企画でも先頭10件が
            # たまたま値引きの小さい本だと丸ごと捨てられていた
            if page == 1 and not fetched:
                break
            # しきい値を外したことで序盤のページだけで掲載枠が埋まるように
            # なったため、冊数では打ち切らない。全ページを見たうえで
            # 割引率順に並べ、上位を掲載する
        items.sort(key=sort_key, reverse=True)
        deduped = dedupe_series(items)
        cand_asins = {i["asin"] for i in deduped}
        prev_entry = state.get(cand["id"])
        prev_peak = prev_entry.get("peak_total") if isinstance(prev_entry, dict) else None
        dup_of = next(
            (
                name
                for name, asins in accepted_asin_sets
                if cand_asins
                and len(cand_asins & asins) / len(cand_asins | asins) >= 0.9
            ),
            None,
        )
        if len(deduped) >= 3 and dup_of:
            skipped.append(f"{cand['name']}(「{dup_of}」と同一内容のため不採用)")
        elif len(deduped) >= 3 and is_shrunk_campaign(total, prev_peak):
            ended_count += 1
            skipped.append(
                f"{cand['name']}(対象{total}冊・過去最大"
                f"{prev_peak}冊のため終了とみなす)"
            )
        elif len(deduped) >= 3:
            campaigns.append(
                {
                    "node_id": cand["id"],
                    "name": cand["name"],
                    "url": (
                        f"https://www.amazon.co.jp/b?node={cand['id']}"
                        f"&tag={partner_tag}"
                    ),
                    "total": total,
                    "items": deduped[:items_per_campaign],
                }
            )
            accepted_asin_sets.append((cand["name"], cand_asins))
            if failed_pages:
                # 1ページ目で採用された企画の途中ページが取れていない。
                # 冊数が欠けた状態で載るので、中止まではしないが記録する
                print(
                    f"[warn] 企画「{cand['name']}」は{'・'.join(map(str, failed_pages))}"
                    "ページ目の取得に失敗したまま掲載します",
                    file=sys.stderr,
                )
            print(
                f"企画「{cand['name']}」: "
                f"{len(deduped[:items_per_campaign])}冊 (対象約{total}冊)"
            )
        else:
            give_ups_here = GIVE_UPS - give_ups_before
            reason = f"採用{len(deduped)}/取得{fetched}・対象{total}"
            if give_ups_here:
                # 「取得0」の理由がAPI障害だったことをログに残す。これが無いと
                # 開催前・終了済みの企画と見分けがつかない
                reason += f"・API失敗{give_ups_here}回"
                # 前から追っていた企画が取りこぼしで落ちるのは実害がある
                # (サイトから消え、RSSからも消える)。新顔なら次回拾えばよい
                if cand["id"] in state:
                    lost.append(f"{cand['name']}({give_ups_here}回失敗)")
            skipped.append(f"{cand['name']}({reason})")

    # 同じセールの器が2つ並ぶ日替わり企画は、中身のある方だけ載せる。
    # stateを使うfirst_seen付与より前に行い、落とした側はstateに入れない
    # (merge_retained_entriesが既存の記録を保持する)
    today_str = datetime.datetime.now(
        datetime.timezone(datetime.timedelta(hours=9))
    ).date().isoformat()
    campaigns, same_name_dropped = dedupe_same_name_campaigns(
        campaigns, state, today_str
    )
    skipped.extend(same_name_dropped)

    if skipped:
        print(f"セール品が足りず不採用: {' / '.join(skipped)}")

    if lost:
        # 掲載中の企画を取得失敗で落とすくらいなら、前回の公開内容を残す。
        # 「最終更新」の時刻が古いままになるので、読者からも古さは分かる
        print(
            "[error] 取得に失敗して掲載中の企画が落ちようとしています: "
            + " / ".join(lost)
            + "。前回の公開内容を上書きしないよう中止します",
            file=sys.stderr,
        )
        return 1

    # 企画が丸ごと0件になるのは、企画一覧の取得か商品検索がまとめて失敗した
    # ときに起きる。この後の「全企画・その他とも0冊」ガードは、ジャンル別の
    # その他のセール本が残っていると素通りしてしまうため、企画セクションと
    # RSSが空のサイトがそのまま公開されてしまう。前回までの記録があるなら、
    # 公開せずに前回のデプロイを残す方が安全
    if state and not campaigns:
        print(
            f"[error] 前回まで{len(state)}件の記録があった企画が0件になりました。"
            "API障害の可能性が高いため中止します",
            file=sys.stderr,
        )
        return 1

    # 企画の初検出日(stateはAPIを叩く前にload_state()で読んである)を
    # 掲載開始日として表示する
    now = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=9)))
    today_dt = now.date()
    today = today_dt.isoformat()
    now_iso = now.isoformat(timespec="seconds")
    new_state = {}
    new_campaigns: list[str] = []
    for c in campaigns:
        entry = state.get(c["node_id"])
        if entry is None:
            # 初めて採用された企画。ここではまだ通知しない。
            # 開催前の企画ノードは商品がまだ割り当てられておらず、1回だけ
            # 採用されて次の実行では0冊に戻ることがある(2026-09-02の
            # 「Kindle本 199円セール」が実例。通知直後にサイトから消えた)。
            # 2回目に採用されたときに送れば、この空振りを拾わずに済む
            notified = False
        else:
            # notifiedキーが無いのはこの仕組みを入れる前からある企画。
            # 導入直後に既存の全企画へ一斉に通知が飛ぶのを避けるため、
            # 通知済みとみなす
            notified = entry.get("notified", True)
            if not notified:
                new_campaigns.append(c["name"])
                notified = True
        entry = entry or {}
        first_seen = entry.get("first_seen") or today
        # 日付だけではRSSのpubDateに使えないため実時刻も残す。
        # 時刻を持たない既存エントリは、前日夜と紛れないよう正午とみなす
        first_seen_at = entry.get("first_seen_at") or (
            now_iso if not entry.get("first_seen") else f"{first_seen}T12:00:00+09:00"
        )
        c["since"] = first_seen
        c["since_at"] = first_seen_at
        new_state[c["node_id"]] = {
            "first_seen": first_seen,
            "first_seen_at": first_seen_at,
            "last_seen": today,
            "name": c["name"],
            "notified": notified,
        }
        peak = next_peak_total(entry.get("peak_total"), c.get("total"))
        if peak is not None:
            new_state[c["node_id"]]["peak_total"] = peak

    # 今回検出されなかった企画の記録も保持する。開催中でも掲載条件
    # (1ページ目にセール品3冊以上)を一時的に満たさず検出から外れることが
    # あり、削除すると復活時に掲載開始日が今日にリセットされてしまう。
    # 終了した企画の記録は出版社別・型別ページの開催履歴になる
    kept = merge_retained_entries(state, new_state)
    if kept:
        print(f"(検出されなかった{kept}企画の記録を保持)")

    # 新しく始まった企画が上に来るよう、掲載開始日の降順で並べる
    campaigns.sort(
        key=lambda c: (c["since"], int(c["node_id"])), reverse=True
    )

    # --- ジャンル別 ---
    genres = []
    for genre in config["genres"]:
        seen = set()
        items = []
        dropped = 0
        later_page_failures = 0
        # 旧形式(browse_node_id: 単一)と新形式(browse_node_ids: 配列)の両対応
        node_ids = genre.get("browse_node_ids") or [genre.get("browse_node_id")]
        for node_id, sort_by, page in (
            (n, s, p)
            for n in node_ids
            for s in SORT_ORDERS
            for p in range(1, pages + 1)
        ):
            before_page = GIVE_UPS
            res = search_with_retry(
                auth,
                partner_tag,
                browse_node_id=node_id,
                item_page=page,
                sort_by=sort_by,
                label=f"{genre['name']} page {page}",
            )
            if GIVE_UPS > before_page:
                if page == 1:
                    # 1ページ目が取れないノードがあると、「その他のセール本」・
                    # ウィジェット・漫画の元データが黙って縮んだまま公開される。
                    # 前回の公開を残すため、残りを叩かずに中止する
                    print(
                        f"[error] ジャンル「{genre['name']}」(node {node_id}・{sort_by})の"
                        "1ページ目が取得できませんでした。前回の公開内容を上書きしないよう"
                        "中止します",
                        file=sys.stderr,
                    )
                    return 1
                later_page_failures += 1
            parsed_items, no_discount = parse_items(res, partner_tag, min_saving)
            dropped += no_discount
            for parsed in parsed_items:
                if parsed["asin"] not in seen:
                    seen.add(parsed["asin"])
                    items.append(parsed)
            time.sleep(1.2)

        if later_page_failures:
            print(
                f"[warn] ジャンル「{genre['name']}」で2ページ目以降の取得失敗が"
                f"{later_page_failures}件ありました(冊数が減っている可能性)",
                file=sys.stderr,
            )
        genres.append({"name": genre["name"], "items": items})
        print(f"{genre['name']}スキャン: セール品{len(items)}冊 (割引不足で{dropped}冊除外)")

    # ジャンル横断スキャンの結果は「その他のセール本」に統合する。
    # 企画セクションに既に載っている本は除き、掘り出し物だけを見せる
    campaign_asins = {b["asin"] for c in campaigns for b in c["items"]}
    pool: dict[str, dict] = {}
    for genre in genres:
        for b in genre["items"]:
            if b["asin"] not in campaign_asins:
                pool.setdefault(b["asin"], b)
    others = sorted(pool.values(), key=sort_key, reverse=True)
    others = dedupe_series(others)[:24]
    print(f"その他のセール本: {len(others)}冊")
    manga_items = collect_manga_items(genres, campaigns)
    print(f"マンガ判定できた本: {len(manga_items)}冊")

    if len(others) + sum(len(c["items"]) for c in campaigns) == 0:
        # 全企画・その他とも0冊はAPI障害・キー失効の可能性が高い。
        # 空サイトで前回のデプロイを上書きしないよう失敗させる
        print("[error] 全企画・その他とも0冊のため中止します", file=sys.stderr)
        return 1

    # 状態の保存はジャンル走査のガードを通過した後に行う。取得に失敗した回に
    # 掲載開始日だけ進めない
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    STATE_PATH.write_text(
        json.dumps(new_state, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT_PATH.write_text(
        json.dumps(
            {
                "fetched_at": datetime.datetime.now(
                    datetime.timezone.utc
                ).isoformat(),
                "min_saving_percent": min_saving,
                "campaigns": campaigns,
                "others": others,
                "manga_items": manga_items,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    print(f"saved: {OUTPUT_PATH}")

    notifications = []
    if new_campaigns:
        # 件数に上限を設けないと、状態ファイルが空/破損から復旧した直後などに
        # 候補全件(最大40件)が「新着」扱いになり、ntfyのメッセージサイズ上限に
        # 引っかかって通知自体が失敗しうる(家電ポチと同じ上限の掛け方)
        shown = new_campaigns[:5]
        rest = len(new_campaigns) - len(shown)
        names = "、".join(shown) + (f"(ほか{rest}件)" if rest > 0 else "")
        notifications.append(
            {
                "title": f"電書ポチ: 新しいセール企画{len(new_campaigns)}件",
                "message": names,
                "click": config.get("site_url", ""),
            }
        )
    write_pending_notifications(notifications)

    return 0


if __name__ == "__main__":
    sys.exit(main())
