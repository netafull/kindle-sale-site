"""fetch_sales.py の取得ガード(ジャンル走査の失敗・429・壊れた状態)のテスト。

実行: python3 -m unittest discover -s tests -v
Amazon APIは呼ばない(search_itemsなどをスタブに差し替える)。
"""

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import fetch_sales  # noqa: E402


def http_error(code, retry_after=None):
    headers = {"Retry-After": retry_after} if retry_after is not None else {}
    return urllib.error.HTTPError("https://example.invalid", code, "x", headers, io.BytesIO(b""))


def parsed_book(asin):
    return {
        "asin": asin,
        "title": "".join(chr(0x3042 + ord(c) % 40 + i) for i, c in enumerate(asin)) + "の物語",
        "author": None,
        "price": 100,
        "list_price": 200,
        "percent_off": 50,
        "points": None,
        "points_percent": 0,
        "image": None,
        "url": f"https://www.amazon.co.jp/dp/{asin}",
    }


class RateLimit(unittest.TestCase):
    def setUp(self):
        fetch_sales.CONSECUTIVE_429 = 0
        fetch_sales.GIVE_UPS = 0

    def call(self, side_effect):
        sleeps = []
        with mock.patch.object(fetch_sales, "search_items", side_effect=side_effect), \
                mock.patch.object(fetch_sales.time, "sleep", sleeps.append), \
                contextlib.redirect_stderr(io.StringIO()):
            res = fetch_sales.search_with_retry(
                {"token": "t", "id": "i", "secret": "s"}, "tag",
                browse_node_id="1", item_page=1, sort_by="Featured", label="x",
            )
        return res, sleeps

    def test_retry_after_is_followed(self):
        res, sleeps = self.call([http_error(429, "7"), {"ok": 1}])
        self.assertEqual(res, {"ok": 1})
        self.assertEqual(sleeps, [7])

    def test_retry_after_is_capped_at_60(self):
        _, sleeps = self.call([http_error(429, "600"), {"ok": 1}])
        self.assertEqual(sleeps, [60])

    def test_default_wait_without_header(self):
        _, sleeps = self.call([http_error(429), http_error(429), {"ok": 1}])
        self.assertEqual(sleeps, [5, 10])

    def test_attempts_stay_at_three(self):
        calls = []

        def boom(*a, **k):
            calls.append(1)
            raise http_error(429)

        res, _ = self.call(boom)
        self.assertEqual(res, {})
        self.assertEqual(len(calls), 3)

    def test_five_consecutive_429_exits_without_more_requests(self):
        calls = []

        def boom(*a, **k):
            calls.append(1)
            raise http_error(429)

        # 1回目の呼び出しで3回、2回目の呼び出しの2回目で5回目の429に達する
        self.call(boom)
        with self.assertRaises(SystemExit) as cm:
            self.call(boom)
        self.assertEqual(cm.exception.code, 1)
        self.assertEqual(len(calls), 5)

    def test_success_resets_the_counter(self):
        self.call([http_error(429), http_error(429), {"ok": 1}])
        self.assertEqual(fetch_sales.CONSECUTIVE_429, 0)


class MergeRetained(unittest.TestCase):
    def test_broken_dates_are_counted_in_warning(self):
        state = {
            "1": {"last_seen": "2026-01-01"},
            "2": {"last_seen": "壊れている"},
            "3": {},
        }
        new_state = {}
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            kept = fetch_sales.merge_retained_entries(state, new_state)
        self.assertEqual(kept, 1)
        self.assertEqual(list(new_state), ["1"])
        self.assertIn("2件", err.getvalue())

    def test_no_warning_when_nothing_dropped(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            fetch_sales.merge_retained_entries({"1": {"last_seen": "2026-01-01"}}, {})
        self.assertEqual(err.getvalue(), "")


class GenreScanGuard(unittest.TestCase):
    """ジャンル走査で1ページ目が取れなかった回は中止し、状態も進めない"""

    def run_main(self, fail_page):
        """fail_page: 失敗させるページ番号(ジャンル走査の最初のノードだけ)"""
        tmp = Path(tempfile.mkdtemp())
        state_path = tmp / "state.json"
        out_path = tmp / "sales.json"
        notify_path = tmp / "notify.json"
        genre_fail = {"done": False}
        counter = {"n": 0}

        def fake_search(token, tag, *, browse_node_id, item_page, sort_by):
            counter["n"] += 1
            if browse_node_id == "999":
                items = [{"asin": f"C{item_page}{i}"} for i in range(3)]
                return {"searchResult": {"items": items, "totalResultCount": 9}}
            if item_page == fail_page and not genre_fail["done"]:
                genre_fail["done"] = True
                raise http_error(500)
            asin = f"G{browse_node_id}{sort_by[:2]}{item_page}"
            return {"searchResult": {"items": [{"asin": asin}]}}

        def fake_parse(response, tag, min_saving):
            items = response.get("searchResult", {}).get("items", [])
            return [parsed_book(i["asin"]) for i in items], 0

        env = {
            "CREATORSAPI_CREDENTIAL_ID": "i",
            "CREATORSAPI_CREDENTIAL_SECRET": "s",
            "CREATORSAPI_PARTNER_TAG": "tag-22",
        }
        err = io.StringIO()
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(fetch_sales, "STATE_PATH", state_path), \
                mock.patch.object(fetch_sales, "OUTPUT_PATH", out_path), \
                mock.patch.object(fetch_sales, "NOTIFY_PATH", notify_path), \
                mock.patch.object(fetch_sales, "get_access_token", return_value="tok"), \
                mock.patch.object(
                    fetch_sales, "get_campaign_candidates",
                    return_value=[{"id": "999", "name": "テスト企画"}],
                ), \
                mock.patch.object(fetch_sales, "search_items", fake_search), \
                mock.patch.object(fetch_sales, "parse_items", fake_parse), \
                mock.patch.object(fetch_sales.time, "sleep", lambda s: None), \
                contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(err):
            fetch_sales.CONSECUTIVE_429 = 0
            fetch_sales.GIVE_UPS = 0
            code = fetch_sales.main()
        return code, state_path, out_path, err.getvalue(), counter["n"]

    def test_first_page_failure_aborts_and_keeps_state_untouched(self):
        code, state_path, out_path, err, _ = self.run_main(fail_page=1)
        self.assertEqual(code, 1)
        self.assertFalse(state_path.exists())
        self.assertFalse(out_path.exists())
        self.assertIn("1ページ目が取得できませんでした", err)

    def test_later_page_failure_warns_but_continues(self):
        code, state_path, out_path, err, _ = self.run_main(fail_page=2)
        self.assertEqual(code, 0)
        self.assertTrue(state_path.exists())
        self.assertTrue(out_path.exists())
        self.assertIn("2ページ目以降の取得失敗が1件", err)
        data = json.loads(out_path.read_text(encoding="utf-8"))
        self.assertEqual(len(data["campaigns"]), 1)

    def test_no_failure_succeeds(self):
        code, state_path, _, err, _ = self.run_main(fail_page=None)
        self.assertEqual(code, 0)
        self.assertTrue(state_path.exists())
        self.assertNotIn("[warn]", err)


if __name__ == "__main__":
    unittest.main()
