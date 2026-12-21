"""日替わりセールの休みの側(対象が激減した企画)を終了扱いにする処理のテスト。

実行: python3 -m unittest discover -s tests -v
Amazon APIは呼ばない(search_with_retry などをスタブに差し替える)。
"""

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import fetch_sales  # noqa: E402
import generate_site  # noqa: E402
import merge_state  # noqa: E402

TODAY = "2026-12-21"


def camp(node_id, name, total):
    return {"node_id": str(node_id), "name": name, "total": total, "items": []}


def st(first_seen):
    return {"first_seen": first_seen}


class IsShrunk(unittest.TestCase):
    def test_boundaries(self):
        f = fetch_sales.is_shrunk_campaign
        self.assertTrue(f(3, 1000))
        self.assertTrue(f(99, 1000))
        self.assertFalse(f(100, 1000))
        self.assertFalse(f(5, 5))

    def test_unknown_or_invalid_values_are_not_judged(self):
        f = fetch_sales.is_shrunk_campaign
        self.assertFalse(f(3, None))
        self.assertFalse(f(None, 1000))
        self.assertFalse(f(3, "1000"))
        self.assertFalse(f(3, True))
        self.assertFalse(f(3, 0))
        self.assertFalse(f(3, -5))
        self.assertFalse(f("3", 1000))
        self.assertFalse(f(0, 1000))

    def test_next_peak_total(self):
        f = fetch_sales.next_peak_total
        self.assertEqual(f(1000, 3), 1000)
        self.assertEqual(f(3, 1000), 1000)
        self.assertEqual(f(None, 7), 7)
        self.assertIsNone(f("x", None))
        self.assertIsNone(f(True, None))
        self.assertIsNone(f(None, None))


class SameNameDedupe(unittest.TestCase):
    def run_dedupe(self, campaigns, state):
        return fetch_sales.dedupe_same_name_campaigns(campaigns, state, TODAY)

    def ids(self, campaigns):
        return [c["node_id"] for c in campaigns]

    def test_keeps_larger_total_regardless_of_order(self):
        a = camp(1, "Amazonマンガ年末祭", 1000)
        b = camp(2, "Amazonマンガ 年末祭", 3)
        state = {"1": st("2026-12-14"), "2": st("2026-12-15")}
        for order in ([a, b], [b, a]):
            kept, dropped = self.run_dedupe(order, state)
            self.assertEqual(self.ids(kept), ["1"])
            self.assertEqual(len(dropped), 1)
            self.assertIn("node 2", dropped[0])

    def test_full_width_space_and_case_are_ignored(self):
        a = camp(1, "Sale\u3000ABC", 10)
        b = camp(2, "sale abc", 5)
        kept, _ = self.run_dedupe([a, b], {})
        self.assertEqual(self.ids(kept), ["1"])

    def test_tie_prefers_newer_first_seen(self):
        a = camp(1, "年末祭", 1000)
        b = camp(2, "年末 祭", 1000)
        state = {"1": st("2026-12-14"), "2": st("2026-12-15")}
        kept, _ = self.run_dedupe([a, b], state)
        self.assertEqual(self.ids(kept), ["2"])

    def test_unknown_in_state_counts_as_newest(self):
        a = camp(1, "年末祭", 1000)
        b = camp(2, "年末 祭", 1000)
        kept, _ = self.run_dedupe([a, b], {"2": st("2026-12-15")})
        self.assertEqual(self.ids(kept), ["1"])

    def test_tie_then_larger_node_id(self):
        a = camp(9, "年末祭", 5)
        b = camp(10, "年末 祭", 5)
        kept, _ = self.run_dedupe([a, b], {})
        self.assertEqual(self.ids(kept), ["10"])

    def test_none_total_is_zero(self):
        a = camp(1, "年末祭", None)
        b = camp(2, "年末 祭", 3)
        kept, _ = self.run_dedupe([a, b], {})
        self.assertEqual(self.ids(kept), ["2"])

    def test_far_apart_first_seen_keeps_both(self):
        a = camp(1, "年末祭", 1000)
        b = camp(2, "年末 祭", 3)
        state = {"1": st("2026-10-01"), "2": st("2026-12-15")}
        kept, dropped = self.run_dedupe([a, b], state)
        self.assertEqual(self.ids(kept), ["1", "2"])
        self.assertEqual(dropped, [])

    def test_exactly_30_days_is_same_sale(self):
        a = camp(1, "年末祭", 1000)
        b = camp(2, "年末 祭", 3)
        state = {"1": st("2026-11-15"), "2": st("2026-12-15")}
        kept, _ = self.run_dedupe([a, b], state)
        self.assertEqual(self.ids(kept), ["1"])

    def test_different_names_are_kept_and_order_preserved(self):
        cs = [camp(3, "B", 1), camp(1, "A", 9), camp(2, "C", 5)]
        kept, dropped = self.run_dedupe(cs, {})
        self.assertEqual(self.ids(kept), ["3", "1", "2"])
        self.assertEqual(dropped, [])

    def test_three_with_same_name(self):
        cs = [camp(1, "祭", 3), camp(2, "祭 ", 1000), camp(3, " 祭", 8)]
        kept, dropped = self.run_dedupe(cs, {})
        self.assertEqual(self.ids(kept), ["2"])
        self.assertEqual(len(dropped), 2)


def book(asin):
    # 巻違い・シリーズ重複として潰されないよう、タイトルを全部変える
    n = sum(ord(c) for c in asin)
    title = "".join(chr(0x3042 + (n * (i + 3) + i * 7) % 80) for i in range(6))
    return {
        "asin": asin, "title": title, "author": None, "price": 100,
        "list_price": 200, "percent_off": 50, "points": None,
        "points_percent": 0, "image": None,
        "url": f"https://www.amazon.co.jp/dp/{asin}",
    }


class MainFlow(unittest.TestCase):
    """main() を一時ディレクトリだけに書かせて通す"""

    A = {"id": "221668997051", "name": "Amazonマンガ年末祭"}
    B = {"id": "223953210051", "name": "Amazonマンガ 年末祭"}

    def run_main(self, state, candidates, totals, max_campaigns=6):
        """totals: node_id -> (取得できる冊数, totalResultCount)"""
        tmp = Path(tempfile.mkdtemp())
        state_path = tmp / "state.json"
        state_path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        config_path = tmp / "config.json"
        config_path.write_text(json.dumps({
            "max_campaigns": max_campaigns,
            "campaign_max_pages": 1,
            "pages_per_genre": 1,
            "genres": [{"name": "総合", "browse_node_id": "g1"}],
        }), encoding="utf-8")
        out_path = tmp / "sales.json"
        calls = []

        def fake_search(auth, tag, *, browse_node_id, item_page, sort_by, label):
            calls.append(browse_node_id)
            if browse_node_id in totals:
                n, total = totals[browse_node_id]
                items = [{"asin": f"{browse_node_id}{chr(65 + i)}{i}"} for i in range(n)]
                return {"searchResult": {"items": items, "totalResultCount": total}}
            return {"searchResult": {"items": [{"asin": f"G{sort_by}{item_page}"}]}}

        def fake_parse(res, tag, min_saving):
            items = res.get("searchResult", {}).get("items", [])
            return [book(i["asin"]) for i in items], 0

        env = {
            "CREATORSAPI_CREDENTIAL_ID": "i",
            "CREATORSAPI_CREDENTIAL_SECRET": "s",
            "CREATORSAPI_PARTNER_TAG": "tag-22",
        }
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(fetch_sales, "STATE_PATH", state_path), \
                mock.patch.object(fetch_sales, "OUTPUT_PATH", out_path), \
                mock.patch.object(fetch_sales, "NOTIFY_PATH", tmp / "notify.json"), \
                mock.patch.object(fetch_sales, "CONFIG_PATH", config_path), \
                mock.patch.object(fetch_sales, "get_access_token", return_value="tok"), \
                mock.patch.object(fetch_sales, "get_candidates_with_retry", return_value=candidates), \
                mock.patch.object(fetch_sales, "search_with_retry", fake_search), \
                mock.patch.object(fetch_sales, "parse_items", fake_parse), \
                mock.patch.object(fetch_sales.time, "sleep", lambda s: None), \
                contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            fetch_sales.CONSECUTIVE_429 = 0
            fetch_sales.GIVE_UPS = 0
            code = fetch_sales.main()
        self.assertEqual(code, 0)
        sales = json.loads(out_path.read_text(encoding="utf-8"))
        new_state = json.loads(state_path.read_text(encoding="utf-8"))
        return sales, new_state, calls

    def base_state(self):
        return {
            "221668997051": {
                "first_seen": "2026-12-14", "first_seen_at": "2026-12-14T05:41:10+09:00",
                "last_seen": "2026-12-20", "name": "Amazonマンガ年末祭",
                "notified": True, "peak_total": 1000,
            },
            "223953210051": {
                "first_seen": "2026-12-15", "first_seen_at": "2026-12-15T01:41:09+09:00",
                "last_seen": "2026-12-20", "name": "Amazonマンガ 年末祭",
                "notified": True, "peak_total": 1000,
            },
        }

    def ids(self, sales):
        return [c["node_id"] for c in sales["campaigns"]]

    def test_shrunk_campaign_is_not_published_and_state_is_kept(self):
        sales, new_state, _ = self.run_main(
            self.base_state(), [self.A, self.B],
            {"221668997051": (3, 3), "223953210051": (10, 1000)},
        )
        self.assertEqual(self.ids(sales), ["223953210051"])
        kept = new_state["221668997051"]
        self.assertEqual(kept["first_seen"], "2026-12-14")
        self.assertEqual(kept["peak_total"], 1000)
        self.assertEqual(new_state["223953210051"]["peak_total"], 1000)

    def test_returns_when_contents_come_back(self):
        sales, new_state, _ = self.run_main(
            self.base_state(), [self.A, self.B],
            {"221668997051": (10, 1000), "223953210051": (3, 3)},
        )
        # 今度はBが休み。Aは再掲載され、初検出日は元のまま
        self.assertEqual(self.ids(sales), ["221668997051"])
        self.assertEqual(sales["campaigns"][0]["since"], "2026-12-14")
        self.assertEqual(new_state["221668997051"]["first_seen"], "2026-12-14")
        self.assertEqual(new_state["223953210051"]["first_seen"], "2026-12-15")

    def test_both_full_keeps_only_one_of_same_name(self):
        sales, _, _ = self.run_main(
            self.base_state(), [self.A, self.B],
            {"221668997051": (10, 1000), "223953210051": (10, 1000)},
        )
        # 同数なら初検出日が新しい(12-15)方
        self.assertEqual(self.ids(sales), ["223953210051"])

    def test_new_campaign_records_peak_total(self):
        new = {"id": "230000000001", "name": "新企画"}
        _, new_state, _ = self.run_main({}, [new], {"230000000001": (4, 50)})
        self.assertEqual(new_state["230000000001"]["peak_total"], 50)

    def test_peak_total_grows_but_never_shrinks(self):
        state = self.base_state()
        state["221668997051"]["peak_total"] = 500
        _, new_state, _ = self.run_main(state, [self.A], {"221668997051": (10, 800)})
        self.assertEqual(new_state["221668997051"]["peak_total"], 800)
        _, new_state, _ = self.run_main(state, [self.A], {"221668997051": (10, 400)})
        self.assertEqual(new_state["221668997051"]["peak_total"], 500)

    def test_ended_campaign_still_uses_one_slot(self):
        c = {"id": "230000000003", "name": "C企画"}
        d = {"id": "230000000004", "name": "D企画"}
        totals = {
            "221668997051": (3, 3), "223953210051": (10, 1000),
            "230000000003": (5, 50), "230000000004": (5, 50),
        }
        sales, _, calls = self.run_main(
            self.base_state(), [self.A, self.B, c, d], totals, max_campaigns=2,
        )
        scanned = {n for n in calls if n in totals}
        # 枠2のうち1つを激減企画が使うので、BまででC・Dは走査しない
        self.assertEqual(scanned, {"221668997051", "223953210051"})
        self.assertEqual(self.ids(sales), ["223953210051"])


class MergeStatePeak(unittest.TestCase):
    def merge(self, cur, other):
        tmp = Path(tempfile.mkdtemp())
        paths = []
        for name, data in (("cur", cur), ("anc", {}), ("oth", other)):
            p = tmp / name
            p.write_text(json.dumps(data), encoding="utf-8")
            paths.append(str(p))
        with mock.patch.object(sys, "argv", ["merge_state.py", *paths]), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(merge_state.main(), 0)
        return json.loads(Path(paths[0]).read_text(encoding="utf-8"))

    def entry(self, **kw):
        return {"first_seen": "2026-12-14", "last_seen": "2026-12-20", **kw}

    def test_takes_larger_peak(self):
        r = self.merge({"1": self.entry(peak_total=3)}, {"1": self.entry(peak_total=1000)})
        self.assertEqual(r["1"]["peak_total"], 1000)
        r = self.merge({"1": self.entry(peak_total=1000)}, {"1": self.entry(peak_total=3)})
        self.assertEqual(r["1"]["peak_total"], 1000)

    def test_peak_on_one_side_only(self):
        r = self.merge({"1": self.entry()}, {"1": self.entry(peak_total=1000)})
        self.assertEqual(r["1"]["peak_total"], 1000)
        r = self.merge({"1": self.entry(peak_total=1000)}, {"1": self.entry()})
        self.assertEqual(r["1"]["peak_total"], 1000)

    def test_peak_on_entry_only_in_other_is_kept(self):
        r = self.merge({}, {"1": self.entry(peak_total=1000)})
        self.assertEqual(r["1"]["peak_total"], 1000)

    def test_no_peak_on_either_side_adds_no_key(self):
        r = self.merge({"1": self.entry()}, {"1": self.entry()})
        self.assertNotIn("peak_total", r["1"])


class GenerateSiteReadsPeak(unittest.TestCase):
    def test_archive_rows_ignore_peak_total(self):
        state = {
            "1": {"name": "年末祭", "first_seen": "2026-12-14",
                  "last_seen": "2026-12-20", "peak_total": 1000},
        }
        rows = generate_site.merge_archive_rows([], state)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["name"], "年末祭")
        self.assertNotIn("peak_total", rows[0])


if __name__ == "__main__":
    unittest.main()
