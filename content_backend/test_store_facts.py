"""Store facts: Taiwan price, CSRR rating and Steam Deck status for every game."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest

import refresh_media as cli
from radar_backend.domain.steam_store_facts import (advance_access, demo, demo_appid, descriptors, early_access,
                                                    facts_document, needs_publication, price, rating, release,
                                                    steam_deck, store_facts, valid_document, valid_entry)
from radar_backend.publication import catalog
from radar_backend.publication.media_snapshot import freeze
from radar_backend.state.json_documents import load_json, write_json
from test_steam_media import MediaPublicationTests, NOW, item

STORE = {"is_free": False,
         "best_purchase_option": {"final_price_in_cents": "44800", "original_price_in_cents": "56100",
                                  "formatted_final_price": "NT$ 448.00", "discount_pct": 20,
                                  "hide_discount_pct_for_compliance": False,
                                  "active_discounts": [{"discount_end_date": 1796061600}]},
         "game_rating": {"agency": 13, "rating": "C15", "descriptors": ["Violence, Inappropriate", "language"]},
         "platforms": {"steam_deck_compat_category": 3}}


def store_item(appid=123, **changes):
    return {**item(appid), **STORE, **changes}


class StoreFactParsingTests(unittest.TestCase):
    def test_price_rating_and_deck_from_one_store_item(self):
        facts = store_facts(123, store_item())
        self.assertEqual(facts, {
            "price": {"free": False, "final_cents": 44800, "original_cents": 56100, "discount_pct": 20,
                      "discount_ends_at": "2026-11-30T18:00:00Z"},
            "rating": {"code": "C15", "label": "輔15級", "descriptors": ["暴力", "不當言語"]},
            "steam_deck": "verified", "advance_access": None, "early_access": None, "release": None,
            "demo": None, "reviews": None})

    def test_descriptors_normalize_chinese_english_split_and_joined_names(self):
        self.assertEqual(descriptors(["性,", "暴力,", "不當言語"]), ["性", "暴力", "不當言語"])
        self.assertEqual(descriptors(["Tobacco and Alcohol", "Sex, Violence, Fear"]), ["性", "暴力", "恐怖", "菸酒"])
        self.assertEqual(descriptors(["性,暴力,反社會性,戀愛交友", "drugs"]), ["性", "暴力", "毒品", "反社會性", "戀愛交友"])
        self.assertEqual(descriptors(["牌類及益智娛樂"]), ["牌類及益智娛樂"])
        self.assertEqual(descriptors("Violence"), [])

    def test_reviews_keep_the_count_the_share_and_steams_own_grade(self):
        def read(**summary):
            return store_facts(123, store_item(reviews={"summary_filtered": summary}))["reviews"]
        graded = read(review_count=297, percent_positive=75, review_score=6, review_score_label="大多好評")
        self.assertEqual(graded, {"count": 297, "percent": 75, "level": 6, "label": "大多好評"})
        # Under ten reviews Steam gives grade 0, and its label only counts them.
        few = read(review_count=6, percent_positive=100, review_score=0, review_score_label="6 篇使用者評論")
        self.assertEqual(few, {"count": 6, "percent": 100, "level": None, "label": None})
        self.assertIsNone(read(review_count=0, percent_positive=0, review_score=0, review_score_label="無使用者評論"))
        self.assertIsNone(read(review_count="297", percent_positive=75))
        for reviews in (None, [], {}, {"summary_filtered": None}):
            self.assertIsNone(store_facts(123, store_item(reviews=reviews))["reviews"])

    def test_reviews_are_checked_and_a_new_count_alone_waits_for_the_next_publication(self):
        reviews = {"count": 297, "percent": 75, "level": 6, "label": "大多好評"}
        entry = {**store_facts(123, store_item()), "checked_at": "2026-12-29T00:00:00Z"}
        for good in (None, reviews, {**reviews, "level": None, "label": None}):
            self.assertTrue(valid_entry({**entry, "reviews": good}))
        old = {key: value for key, value in entry.items() if key != "reviews"}
        self.assertTrue(valid_entry(old), "a file from before the reviews")
        for bad in ({**reviews, "count": 0}, {**reviews, "percent": 101}, {**reviews, "level": 10},
                    {**reviews, "level": None}, {**reviews, "label": " "}, {"count": 3}, [], True):
            self.assertFalse(valid_entry({**entry, "reviews": bad}))
        now = datetime(2026, 12, 29, 6, tzinfo=timezone.utc)
        before = facts_document({"123": old}, "2026-12-29T00:00:00Z", "Steam")
        after = facts_document({"123": {**entry, "reviews": reviews}}, "2026-12-29T06:00:00Z", "Steam")
        self.assertFalse(needs_publication(before, after, now))
        self.assertTrue(needs_publication(before, after, now + timedelta(hours=14)))

    def test_only_known_csrr_codes_become_ratings(self):
        self.assertEqual(rating({"game_rating": {"agency": 13, "rating": "G", "descriptors": []}})["label"], "普遍級")
        self.assertEqual(rating({"game_rating": {"agency": 13, "rating": "P6"}})["label"], "保護級")
        self.assertIsNone(rating({"game_rating": {"agency": 1, "rating": "M"}}))
        self.assertIsNone(rating({"game_rating": {"agency": 13, "rating": "X"}}))
        self.assertIsNone(rating({"game_rating": {"content_survey_notes": "Mature"}}))

    def test_price_free_none_hidden_discount_and_malformed(self):
        self.assertEqual(price({"is_free": True}), {"free": True})
        self.assertIsNone(price({}))
        self.assertIsNone(price({"best_purchase_option": {"final_price_in_cents": "abc"}}))
        hidden = {"best_purchase_option": {**STORE["best_purchase_option"], "hide_discount_pct_for_compliance": True}}
        self.assertEqual(price(hidden), {"free": False, "final_cents": 44800})
        plain = {"best_purchase_option": {"final_price_in_cents": "199000"}}
        self.assertEqual(price(plain), {"free": False, "final_cents": 199000})

    def test_steam_deck_categories(self):
        self.assertEqual([steam_deck({"platforms": {"steam_deck_compat_category": value}}) for value in (0, 1, 2, 3, None)],
                         [None, "unsupported", "playable", "verified", None])

    def test_wrong_appid_is_rejected(self):
        with self.assertRaises(ValueError):
            store_facts(456, store_item(123))

    def test_unchanged_facts_republish_only_after_twenty_hours(self):
        entry = {**store_facts(123, store_item()), "checked_at": "2026-11-19T02:00:00Z"}
        previous = facts_document({"123": entry}, "2026-11-19T02:00:00Z", "store")
        later = {**entry, "checked_at": "2026-11-19T08:00:00Z"}
        current = facts_document({"123": later}, "2026-11-19T08:00:00Z", "store")
        self.assertFalse(needs_publication(previous, current, NOW + timedelta(hours=6)))
        self.assertTrue(needs_publication(previous, current, NOW + timedelta(hours=20)))
        cheaper = facts_document({"123": {**later, "price": {"free": False, "final_cents": 1}}}, later["checked_at"], "store")
        self.assertTrue(needs_publication(previous, cheaper, NOW + timedelta(hours=6)))
        self.assertTrue(needs_publication(None, current, NOW))

    def test_document_validation(self):
        entry = {**store_facts(123, store_item()), "checked_at": "2026-11-19T02:00:00Z"}
        self.assertTrue(valid_document(facts_document({"123": entry}, "2026-11-19T02:00:00Z", "store")))
        early = {**entry, "advance_access": {"starts_at": "2026-12-01T17:00:00Z", "editions": ["Deluxe"]}}
        self.assertTrue(valid_document(facts_document({"123": early}, "2026-11-19T02:00:00Z", "store")))
        priced = {**entry, "advance_access": {"starts_at": "2026-12-01T17:00:00Z", "editions": ["Deluxe"],
                                              "price": {"free": False, "final_cents": 267000, "preorder": True}}}
        self.assertTrue(valid_document(facts_document({"123": priced}, "2026-11-19T02:00:00Z", "store")))
        for broken in ({**entry, "steam_deck": "great"}, {**entry, "checked_at": "soon"},
                       {**entry, "rating": {"code": "R", "label": "普遍級", "descriptors": []}},
                       {**entry, "price": {"free": False, "final_cents": 10, "original_cents": 5, "discount_pct": 50}},
                       {**entry, "advance_access": {"starts_at": "soon", "editions": []}},
                       {**entry, "advance_access": {"starts_at": "2026-12-01T17:00:00Z", "editions": [""]}},
                       {**entry, "advance_access": {"starts_at": "2026-12-01T17:00:00Z"}},
                       {**entry, "advance_access": {"starts_at": "2026-12-01T17:00:00Z", "editions": [],
                                                    "days": 3}},
                       {**entry, "advance_access": {"starts_at": "2026-12-01T17:00:00Z", "editions": [],
                                                    "price": {"free": True, "preorder": True}}},
                       {**entry, "advance_access": {"starts_at": "2026-12-01T17:00:00Z", "editions": [],
                                                    "price": {"free": False, "final_cents": 267000}}},
                       {**entry, "advance_access": {"starts_at": "2026-12-01T17:00:00Z", "editions": [],
                                                    "price": {"free": False, "final_cents": "267000",
                                                              "preorder": True}}},
                       {**entry, "early_access": {"active": "yes", "started_at": None, "full_release_at": None}},
                       {**entry, "early_access": {"active": True, "started_at": "soon", "full_release_at": None}},
                       {**entry, "early_access": {"active": True, "started_at": None}},
                       {**entry, "early_access": {"active": False, "started_at": "2026-12-01T17:00:00Z",
                                                  "full_release_at": "2026-11-01T17:00:00Z"}}):
            self.assertFalse(valid_document(facts_document({"123": broken}, "2026-11-19T02:00:00Z", "store")))
        older = {key: value for key, value in entry.items() if key not in ("early_access", "demo")}
        self.assertTrue(valid_document(facts_document({"123": older}, "2026-11-19T02:00:00Z", "store")))
        listed = {**entry, "demo": {"appid": 4517540, "released_at": "2026-12-01T01:00:00Z"}}
        self.assertTrue(valid_document(facts_document({"123": listed}, "2026-11-19T02:00:00Z", "store")))
        for broken in ({**entry, "demo": {"appid": "4517540", "released_at": "2026-12-01T01:00:00Z"}},
                       {**entry, "demo": {"appid": 0, "released_at": "2026-12-01T01:00:00Z"}},
                       {**entry, "demo": {"appid": 4517540, "released_at": "soon"}},
                       {**entry, "demo": {"appid": 4517540}},
                       {**entry, "demo": {"appid": 4517540, "released_at": "2026-12-01T01:00:00Z", "free": True}}):
            self.assertFalse(valid_document(facts_document({"123": broken}, "2026-11-19T02:00:00Z", "store")))
        dated = {**entry, "release": {"at": "2026-12-04T17:00:00Z", "coming_soon": None, "display": None}}
        self.assertTrue(valid_document(facts_document({"123": dated}, "2026-11-19T02:00:00Z", "store")))
        for broken in ({**entry, "release": {"at": "soon", "coming_soon": True, "display": "date_full"}},
                       {**entry, "release": {"at": "2026-12-04T17:00:00Z", "coming_soon": 1, "display": None}},
                       {**entry, "release": {"at": "2026-12-04T17:00:00Z", "coming_soon": True, "display": "soon"}},
                       {**entry, "release": {"at": "2026-12-04T17:00:00Z", "coming_soon": True}}):
            self.assertFalse(valid_document(facts_document({"123": broken}, "2026-11-19T02:00:00Z", "store")))


RELEASE = 1796403600  # 2026-12-04T17:00:00Z
EDITIONS = [{"packageid": 11, "purchase_option_name": "Game"},
            {"packageid": 12, "purchase_option_name": "Game Deluxe Edition", "is_edition": True},
            {"bundleid": 13, "purchase_option_name": "Game + Soundtrack"}]


def upcoming(appid=123, **release):
    return store_item(appid, purchase_options=EDITIONS, best_purchase_option=EDITIONS[0],
                      release={"is_coming_soon": True, "steam_release_date": RELEASE, **release})


def package(packageid, advance=None):
    return {"item_type": 1, "id": packageid, "success": 1, "name": f"Package {packageid}",
            "release": {} if advance is None else {"advance_access_date": advance}}


class AdvanceAccessTests(unittest.TestCase):
    def test_edition_packages_give_the_start_and_the_editions(self):
        packages = {"11": package(11), "12": package(12, RELEASE - 3 * 86400)}
        self.assertEqual(advance_access(upcoming(), packages),
                         {"starts_at": "2026-12-01T17:00:00Z", "editions": ["Game Deluxe Edition"]})
        self.assertEqual(store_facts(123, upcoming(), packages)["advance_access"]["starts_at"],
                         "2026-12-01T17:00:00Z")

    def test_the_cheapest_early_editions_own_price_comes_along(self):
        # 進擊的巨人３ (2026-12-06): the game NT$1,990, its 數位豪華版 package NT$2,670.
        item = upcoming()
        item["purchase_options"] = [{**EDITIONS[0], "final_price_in_cents": "199000"},
                                    {**EDITIONS[1], "final_price_in_cents": "267000"}, EDITIONS[2]]
        packages = {"11": package(11), "12": package(12, RELEASE - 3 * 86400)}
        self.assertEqual(advance_access(item, packages)["price"], {"free": False, "final_cents": 267000, "preorder": True})
        # On sale, with a second early edition: the cheaper one, with its cut.
        item["purchase_options"][1].update(original_price_in_cents="267000", final_price_in_cents="213600",
                                           discount_pct=20, active_discounts=[{"discount_end_date": RELEASE}])
        item["purchase_options"].append({"packageid": 14, "purchase_option_name": "Game Ultimate Edition",
                                         "final_price_in_cents": "333800"})
        packages["14"] = package(14, RELEASE - 3 * 86400)
        found = advance_access(item, packages)
        self.assertEqual(found["editions"], ["Game Deluxe Edition", "Game Ultimate Edition"])
        self.assertEqual(found["price"], {"free": False, "final_cents": 213600, "original_cents": 267000,
                                          "discount_pct": 20, "discount_ends_at": "2026-12-04T17:00:00Z",
                                          "preorder": True})
        self.assertTrue(valid_entry({**store_facts(123, item, packages), "checked_at": "2026-12-06T09:00:00Z"}))
        # Only an edition that plays early counts; without its own price there is none.
        packages["12"], packages["14"] = package(12), package(14)
        self.assertIsNone(advance_access(item, packages))
        self.assertNotIn("price", advance_access(upcoming(), {"12": package(12, RELEASE - 86400)}))

    def test_app_release_alone_or_unnamed_package(self):
        self.assertEqual(advance_access(upcoming(advance_access_date=str(RELEASE - 86400)), {}),
                         {"starts_at": "2026-12-03T17:00:00Z", "editions": []})
        item = upcoming()
        item["purchase_options"] = [{"packageid": 12}]
        item["best_purchase_option"] = None
        self.assertEqual(advance_access(item, {"12": package(12, RELEASE - 86400)})["editions"], ["Package 12"])

    def test_no_or_invalid_start_is_none(self):
        self.assertIsNone(advance_access(upcoming(), {"11": package(11), "12": package(12)}))
        self.assertIsNone(advance_access(upcoming(), None))
        for value in (True, "soon", -5, 10 ** 12, RELEASE, RELEASE + 60):
            with self.subTest(value=value):
                self.assertIsNone(advance_access(upcoming(), {"12": package(12, value)}))


EA_START = 1789905600  # 2026-09-20T12:00:00Z
FULL = 1820000000  # 2027-09-03T19:33:20Z


class EarlyAccessTests(unittest.TestCase):
    def test_a_game_in_early_access_and_its_planned_full_release(self):
        self.assertEqual(early_access(store_item(release={"is_early_access": True, "steam_release_date": EA_START})),
                         {"active": True, "started_at": "2026-09-20T12:00:00Z", "full_release_at": None})
        planned = store_item(is_early_access=True, release={"steam_release_date": EA_START,
                                                            "release_from_early_access_date": FULL})
        self.assertEqual(early_access(planned),
                         {"active": True, "started_at": "2026-09-20T12:00:00Z",
                          "full_release_at": "2027-09-03T19:33:20Z"})
        self.assertEqual(store_facts(123, planned)["early_access"]["full_release_at"], "2027-09-03T19:33:20Z")

    def test_a_game_that_left_early_access(self):
        left = store_item(release={"is_early_access": False, "steam_release_date": FULL,
                                   "original_steam_release_date": EA_START,
                                   "release_from_early_access_date": FULL})
        self.assertEqual(early_access(left), {"active": False, "started_at": "2026-09-20T12:00:00Z",
                                              "full_release_at": "2027-09-03T19:33:20Z"})
        # Without the Early Access fields, the last record gives the start and
        # the Steam date is the full release.
        earlier = {"active": True, "started_at": "2026-09-20T12:00:00Z", "full_release_at": None}
        self.assertEqual(early_access(store_item(release={"steam_release_date": FULL}), earlier),
                         {"active": False, "started_at": "2026-09-20T12:00:00Z",
                          "full_release_at": "2027-09-03T19:33:20Z"})

    def test_games_never_in_early_access_and_bad_values(self):
        self.assertIsNone(early_access(store_item()))
        self.assertIsNone(store_facts(123, store_item())["early_access"])
        # An earlier Steam date alone does not make a game Early Access.
        self.assertIsNone(early_access(store_item(release={"steam_release_date": FULL,
                                                           "original_steam_release_date": EA_START})))
        for value in ("soon", -5, 10 ** 12, True, EA_START, EA_START - 60):
            with self.subTest(value=value):
                record = early_access(store_item(release={"is_early_access": True, "steam_release_date": EA_START,
                                                          "release_from_early_access_date": value}))
                self.assertIsNone(record["full_release_at"])
        self.assertEqual(early_access(store_item(release={"is_early_access": True}),
                                      {"active": True, "started_at": None, "full_release_at": None}),
                         {"active": True, "started_at": None, "full_release_at": None})


class ReleaseTests(unittest.TestCase):
    """Steam's current release time, which the Steam backend compares with the catalog."""

    def test_a_coming_soon_full_date_a_vaguer_date_and_a_release(self):
        self.assertEqual(release(upcoming(coming_soon_display="date_full")),
                         {"at": "2026-12-04T17:00:00Z", "coming_soon": True, "display": "date_full"})
        # A game moved to "Q1 2027": Steam keeps a placeholder time at the quarter's end.
        self.assertEqual(release(upcoming(steam_release_date=1806476400, coming_soon_display="date_quarter")),
                         {"at": "2027-03-31T07:00:00Z", "coming_soon": True, "display": "date_quarter"})
        released = store_item(release={"steam_release_date": EA_START, "is_coming_soon": False})
        self.assertEqual(store_facts(123, released)["release"],
                         {"at": "2026-09-20T12:00:00Z", "coming_soon": False, "display": None})

    def test_steam_not_saying_is_kept_as_unknown(self):
        self.assertEqual(release(store_item(release={"steam_release_date": EA_START, "coming_soon_display": "later"})),
                         {"at": "2026-09-20T12:00:00Z", "coming_soon": None, "display": None})
        self.assertEqual(release(store_item(is_coming_soon=True, release={"steam_release_date": str(EA_START)}))["coming_soon"],
                         True)
        for value in (None, "soon", -5, 10 ** 12, True):
            with self.subTest(value=value):
                self.assertIsNone(release(store_item(release={"steam_release_date": value})))
        self.assertIsNone(release(store_item()))


DEMO_UP = 1796086800  # 2026-12-01T01:00:00Z, 09:00 in Taiwan


def with_demo(appid=123, *demos, **changes):
    return store_item(appid, related_items={"demo_appid": list(demos)}, **changes)


def demo_item(appid, at=DEMO_UP, **release):
    return {"appid": appid, "success": 1, "visible": True, "type": 1, "name": "Game Demo",
            "release": {"steam_release_date": at, **release}}


class DemoTests(unittest.TestCase):
    """A free demo Steam lists with the game, and when it went up (the owner, 2026-12-04)."""

    def test_the_listed_demo_and_when_it_went_up(self):
        # Store Browse sometimes lists the same demo twice.
        listed = with_demo(123, 4517540, 4517540)
        self.assertEqual(demo_appid(listed), 4517540)
        self.assertEqual(demo(listed, {"4517540": demo_item(4517540)}),
                         {"appid": 4517540, "released_at": "2026-12-01T01:00:00Z"})
        self.assertEqual(store_facts(123, listed, demos={"4517540": demo_item(4517540)})["demo"],
                         {"appid": 4517540, "released_at": "2026-12-01T01:00:00Z"})

    def test_no_demo_unreadable_or_not_out_is_none(self):
        self.assertIsNone(demo_appid(store_item()))
        for related in ({"demo_appid": []}, {"demo_appid": ["4517540", 0, -1, True]}, {"demo_appid": 4517540}, []):
            with self.subTest(related=related):
                self.assertIsNone(demo_appid(store_item(related_items=related)))
        listed = with_demo(123, 4517540)
        self.assertIsNone(demo(listed, None))
        self.assertIsNone(demo(listed, {}))
        self.assertIsNone(demo(listed, {"4517540": demo_item(4517541)}))
        self.assertIsNone(demo(listed, {"4517540": demo_item(4517540, is_coming_soon=True)}))
        self.assertIsNone(demo(listed, {"4517540": demo_item(4517540, at="soon")}))

    def test_the_same_demo_keeps_its_record_and_a_new_one_is_read(self):
        earlier = {"appid": 4517540, "released_at": "2026-12-01T01:00:00Z"}
        self.assertEqual(demo(with_demo(123, 4517540), None, earlier), earlier)
        self.assertIsNone(demo(with_demo(123, 4517541), None, earlier))
        self.assertEqual(demo(with_demo(123, 4517541), {"4517541": demo_item(4517541, DEMO_UP + 86400)}, earlier),
                         {"appid": 4517541, "released_at": "2026-12-02T01:00:00Z"})
        # Steam no longer lists it: no demo.
        self.assertIsNone(demo(store_item(), None, earlier))


class StoreFactRefreshTests(MediaPublicationTests):
    def lookup(self, **items):
        def fetch(appids, data_request=cli.DATA_REQUEST):
            return {str(appid): items.get(str(appid), store_item(appid)) for appid in appids}
        return fetch

    def test_every_run_checks_all_games_and_failures_keep_last_values(self):
        data = self.frontend / "data"
        first = cli.refresh(data, now=NOW, fetch=self.lookup())
        self.assertEqual(first["facts_failed_appids"], [])
        self.assertTrue(first["facts_publish"])
        facts = load_json(data / "store_facts.json")
        self.assertEqual(facts["games"]["101"]["checked_at"], "2026-11-19T02:00:00Z")

        def broken(appids, data_request=cli.DATA_REQUEST):
            raise RuntimeError("Steam is down")
        later = cli.refresh(data, now=NOW + timedelta(hours=6), fetch=broken)
        self.assertEqual(later["facts_failed_appids"], [101])
        self.assertFalse(later["facts_publish"])
        self.assertEqual(load_json(data / "store_facts.json")["games"]["101"]["checked_at"], "2026-11-19T02:00:00Z")

    def test_store_facts_publish_and_drop_a_game_excluded_meanwhile(self):
        frozen = self.prepare()
        self.assertEqual(sorted(frozen["store_facts"]["games"]), ["101"])
        _, replay = self.publish(frozen)
        self.assertEqual(replay.result["store_facts"], "written")
        self.assertIn("101", self.remote_json("data/store_facts.json")["games"])

        # The next run starts from what was published.
        self.reset(self.frontend)
        again = freeze(self.frontend, input_revision=self.revision())
        self.reset(self.other)
        write_json(self.other / "data/excluded_appids.json", {"appids": [101]})
        self.push()
        _, replay = self.publish(again)
        self.assertEqual(self.remote_json("data/store_facts.json")["games"], {})

    def test_newer_store_facts_on_main_win(self):
        frozen = self.prepare()
        newer = {**frozen["store_facts"], "checked_at": "2099-01-01T00:00:00Z"}
        write_json(self.other / "data/store_facts.json", newer)
        self.push()
        _, replay = self.publish(frozen)
        self.assertEqual(replay.result["store_facts"], "superseded")
        self.assertEqual(self.remote_json("data/store_facts.json")["checked_at"], "2099-01-01T00:00:00Z")

    def test_malformed_store_facts_are_rejected(self):
        frozen = self.prepare()
        frozen["store_facts"]["games"]["101"]["steam_deck"] = "great"
        from radar_backend.publication.media_snapshot import FrozenMediaPublication
        with self.assertRaises(RuntimeError):
            FrozenMediaPublication(frozen)


del MediaPublicationTests

if __name__ == "__main__":
    unittest.main()


class AdvanceAccessRefreshTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.data = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def access(self):
        return load_json(self.data / "store_facts.json")["games"]["123"]["advance_access"]

    def test_coming_soon_games_read_their_edition_packages(self):
        requested = []

        def fetch(appids, data_request):
            self.assertTrue(data_request["include_release"] and data_request["include_all_purchase_options"])
            return {"123": upcoming(123), "124": store_item(124, purchase_options=EDITIONS)}

        def packages(ids):
            requested.append(ids)
            return {"11": package(11), "12": package(12, RELEASE - 3 * 86400)}
        result = cli.refresh_store_facts(self.data, [123, 124], NOW, fetch, packages)
        self.assertEqual(requested, [[11, 12]])  # The released game needs none.
        self.assertEqual(self.access(), {"starts_at": "2026-12-01T17:00:00Z", "editions": ["Game Deluxe Edition"]})
        self.assertIsNone(load_json(self.data / "store_facts.json")["games"]["124"]["advance_access"])
        self.assertEqual(result["facts_advance_access_appids"], [123])
        self.assertEqual(result["facts_package_count"], 2)
        self.assertEqual(result["facts_changed_appids"], [123, 124])

    def test_unread_packages_keep_the_last_start_and_a_begun_one_stays(self):
        def fetch(appids, data_request):
            return {"123": upcoming(123)}

        def early(ids):
            return {"12": package(12, RELEASE - 3 * 86400)}

        def down(ids):
            raise RuntimeError("Steam is down")
        cli.refresh_store_facts(self.data, [123], NOW, fetch, early)
        result = cli.refresh_store_facts(self.data, [123], NOW + timedelta(hours=6), fetch, down)
        self.assertEqual(result["facts_package_failed_appids"], [123])
        self.assertEqual(self.access()["starts_at"], "2026-12-01T17:00:00Z")
        # Steam no longer lists a start still to come: it is dropped.
        cli.refresh_store_facts(self.data, [123], NOW + timedelta(hours=12), fetch, lambda ids: {})
        self.assertIsNone(self.access())
        # One that has begun stays after the full release, when Steam may drop it.
        cli.refresh_store_facts(self.data, [123], NOW + timedelta(hours=18), fetch, early)

        def released(appids, data_request):
            return {"123": store_item(123, purchase_options=EDITIONS,
                                      release={"is_coming_soon": False, "steam_release_date": RELEASE})}
        after = datetime(2026, 12, 5, tzinfo=timezone.utc)
        result = cli.refresh_store_facts(self.data, [123], after, released,
                                         lambda ids: self.fail("released games need no packages"))
        self.assertEqual(self.access()["starts_at"], "2026-12-01T17:00:00Z")
        self.assertEqual(result["facts_package_count"], 0)

    def test_early_access_start_is_kept_after_the_full_release(self):
        def in_early_access(appids, data_request):
            return {"123": store_item(123, release={"is_early_access": True, "steam_release_date": EA_START}),
                    "124": store_item(124)}

        def released(appids, data_request):
            return {"123": store_item(123, release={"steam_release_date": FULL}), "124": store_item(124)}
        first = cli.refresh_store_facts(self.data, [123, 124], NOW, in_early_access, lambda ids: {})
        self.assertEqual(first["facts_early_access_appids"], [123])
        self.assertEqual(first["facts_full_release_appids"], [])
        later = datetime(2027, 9, 4, tzinfo=timezone.utc)
        result = cli.refresh_store_facts(self.data, [123, 124], later, released, lambda ids: {})
        games = load_json(self.data / "store_facts.json")["games"]
        self.assertEqual(games["123"]["early_access"], {"active": False, "started_at": "2026-09-20T12:00:00Z",
                                                        "full_release_at": "2027-09-03T19:33:20Z"})
        self.assertIsNone(games["124"]["early_access"])
        self.assertEqual((result["facts_early_access_appids"], result["facts_full_release_appids"]), ([], [123]))
        self.assertEqual(result["facts_changed_appids"], [123])


class DemoRefreshTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.data = Path(self.temp.name)
        self.requests = []

    def tearDown(self):
        self.temp.cleanup()

    def demos(self):
        return {key: entry["demo"] for key, entry in load_json(self.data / "store_facts.json")["games"].items()}

    def steam(self, games, demos=None, down=False):
        def fetch(appids, data_request):
            self.requests.append((sorted(appids), data_request))
            if data_request is cli.DEMO_REQUEST:
                if down:
                    raise RuntimeError("Steam is down")
                return {key: value for key, value in (demos or {}).items() if int(key) in appids}
            return {key: value for key, value in games.items() if int(key) in appids}
        return fetch

    def test_a_new_demo_is_read_once_and_kept_while_steam_lists_it(self):
        games = {"123": with_demo(123, 4517540, 4517540), "124": store_item(124)}
        first = cli.refresh_store_facts(self.data, [123, 124], NOW, self.steam(games, {"4517540": demo_item(4517540)}),
                                        lambda ids: {})
        self.assertEqual(self.demos(), {"123": {"appid": 4517540, "released_at": "2026-12-01T01:00:00Z"}, "124": None})
        self.assertEqual(self.requests[-1], ([4517540], cli.DEMO_REQUEST))
        self.assertEqual((first["facts_demo_appids"], first["facts_demo_count"], first["facts_demo_failed_appids"]),
                         ([123], 1, []))
        self.assertEqual(first["facts_changed_appids"], [123, 124])
        self.requests.clear()
        later = cli.refresh_store_facts(self.data, [123, 124], NOW + timedelta(hours=6), self.steam(games),
                                        lambda ids: {})
        self.assertEqual(self.requests, [([123, 124], cli.FACTS_REQUEST)])
        self.assertEqual(self.demos()["123"]["released_at"], "2026-12-01T01:00:00Z")
        self.assertEqual((later["facts_demo_count"], later["facts_changed_appids"]), (0, []))
        # Steam stops listing it: the game has no demo.
        cli.refresh_store_facts(self.data, [123, 124], NOW + timedelta(hours=12),
                                self.steam({"123": store_item(123), "124": store_item(124)}), lambda ids: {})
        self.assertEqual(self.demos(), {"123": None, "124": None})

    def test_an_unreadable_demo_is_tried_again(self):
        games = {"123": with_demo(123, 4517540)}
        failed = cli.refresh_store_facts(self.data, [123], NOW, self.steam(games, down=True), lambda ids: {})
        self.assertEqual((failed["facts_demo_failed_appids"], failed["facts_failed_appids"]), ([123], []))
        self.assertIsNone(self.demos()["123"])
        again = cli.refresh_store_facts(self.data, [123], NOW + timedelta(hours=6),
                                        self.steam(games, {"4517540": demo_item(4517540)}), lambda ids: {})
        self.assertEqual(again["facts_demo_failed_appids"], [])
        self.assertEqual(self.demos()["123"], {"appid": 4517540, "released_at": "2026-12-01T01:00:00Z"})
