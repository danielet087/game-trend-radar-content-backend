"""Languages and tags of catalog games follow Steam with the price check."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import refresh_media as cli
from radar_backend.adapters.content_helpers import SteamRateLimit
from radar_backend.domain.store_labels import changed_languages, tags_changed
from radar_backend.publication import catalog
from radar_backend.publication.content_snapshot import validate_snapshot
from radar_backend.publication.media_snapshot import FrozenMediaPublication, OWNED_PATHS, freeze
from radar_backend.state.json_documents import load_json, write_json
from radar_core.publication import publish_with_retry
from test_content_publication import DatabaseFixture, record
from test_steam_media import item

NOW = datetime(2026, 12, 23, 6, 0, tzinfo=timezone.utc)
ENGLISH = {492: "Indie", 122: "RPG", 1695: "Open World", 9551: "Life Sim"}
CHINESE = {492: "獨立製作", 122: "角色扮演", 1695: "開放世界", 9551: "人生模擬"}
BEFORE = {"language_support": {"tchinese": False, "schinese": True, "english": True},
          "tags": ["Indie", "RPG"], "tag_ids": {"Indie": 492, "RPG": 122},
          "tag_labels_zh_tw": {"Indie": "獨立製作", "RPG": "角色扮演"}}


def listed(appid, languages=(0, 6), tags=(492, 122)):
    """A Store Browse item with its languages and tags (0 English, 6 Simplified, 7 Traditional Chinese)."""
    return {**item(appid), "supported_languages": [{"elanguage": value, "supported": True} for value in languages],
            "tagids": list(tags)}


class TagNames:
    def __init__(self, english=ENGLISH, chinese=CHINESE, error=None):
        self.names, self.error, self.asked = {"english": english, "tchinese": chinese}, error, []

    def tag_names(self, language):
        self.asked.append(language)
        if self.error:
            raise self.error
        return self.names[language]


class StoreLabelTests(unittest.TestCase):
    def test_only_a_listed_difference_counts(self):
        self.assertEqual(changed_languages(BEFORE, listed(1)), {})
        self.assertEqual(changed_languages(BEFORE, listed(1, languages=(0, 6, 7))),
                         {"language_support": {"tchinese": True, "schinese": True, "english": True}})
        self.assertFalse(tags_changed(BEFORE, listed(1)))
        self.assertTrue(tags_changed(BEFORE, listed(1, tags=(122, 492))))
        self.assertTrue(tags_changed(BEFORE, listed(1, tags=(492, 122, 1695))))
        self.assertFalse(tags_changed(BEFORE, listed(1, tags=(492, 122, 492, 0, "9"))))
        # An item without the lists says nothing about them.
        for silent in ({}, {"supported_languages": [], "tagids": []}, {"supported_languages": None, "tagids": None}):
            self.assertEqual((changed_languages(BEFORE, silent), tags_changed(BEFORE, silent)), ({}, False))

    def test_the_price_request_asks_for_both(self):
        self.assertIs(cli.FACTS_REQUEST["include_supported_languages"], True)
        self.assertEqual(cli.FACTS_REQUEST["include_tag_count"], 20)


class StoreLabelRefreshTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.data = Path(self.temp.name)
        write_json(self.data / "excluded_appids.json", {"appids": []})

    def add(self, *appids):
        for appid in appids:
            row = record(appid, release_start="2026-10-01", **BEFORE)
            catalog.upsert_sharded(self.data, row, row["release_start"], force=True, now=NOW)

    def refresh(self, items, names=None, now=NOW):
        self.names, self.requests = names or TagNames(), []

        def fetch(appids, data_request=cli.DATA_REQUEST):
            self.requests.append(data_request)
            return {str(appid): items[appid] for appid in appids if appid in items}
        return cli.refresh(self.data, now=now, fetch=fetch, tags=self.names)

    def game(self, appid):
        return load_json(self.data / f"games/{appid}.json")

    def test_a_released_game_gets_steams_current_languages_and_tags(self):
        self.add(123, 456)
        same = (self.data / "games/456.json").read_bytes()
        result = self.refresh({123: listed(123, languages=(0, 6, 7), tags=(9551, 492)), 456: listed(456)})
        self.assertEqual((result["labels_updated_appids"], result["labels_pending_count"],
                          result["labels_unread_appids"]), ([123], 0, []))
        game = self.game(123)
        self.assertEqual(game["language_support"], {"tchinese": True, "schinese": True, "english": True})
        self.assertEqual(game["tags"], ["Life Sim", "Indie"])
        self.assertEqual(game["tag_ids"], {"Life Sim": 9551, "Indie": 492})
        self.assertEqual(game["tag_labels_zh_tw"], {"Life Sim": "人生模擬", "Indie": "獨立製作"})
        self.assertEqual((game["tags_fetch_status"], game["tag_labels_language"], game["tags_checked_at"]),
                         ("ok", "zh-TW", "2026-12-23T06:00:00Z"))
        # The rest of the record, genres included, and the unchanged game stay as they were.
        self.assertEqual((game["genres"], game["genres_fetch_status"], game["content_enriched_at"]),
                         ([], "ok", "2020-01-01T00:00:00Z"))
        self.assertEqual((self.data / "games/456.json").read_bytes(), same)
        # The next run finds nothing to change, with the one request it always made.
        again = self.refresh({123: listed(123, languages=(0, 6, 7), tags=(9551, 492)), 456: listed(456)},
                             now=NOW + timedelta(hours=6))
        self.assertEqual(again["labels_updated_appids"], [])
        self.assertEqual((self.requests, self.names.asked), ([cli.FACTS_REQUEST], []))

    def test_languages_do_not_wait_for_unreadable_tag_names(self):
        self.add(123, 456)
        items = {appid: listed(appid, languages=(0, 6, 7), tags=(122, 492)) for appid in (123, 456)}
        result = self.refresh(items, TagNames(error=SteamRateLimit("429")))
        self.assertEqual((result["labels_updated_appids"], result["labels_unread_appids"]), ([123, 456], [123, 456]))
        self.assertTrue(self.game(123)["language_support"]["tchinese"])
        self.assertEqual(self.game(123)["tags"], ["Indie", "RPG"])
        self.assertEqual(self.names.asked, ["english"])  # Asked once, not once per game.
        result = self.refresh(items, now=NOW + timedelta(hours=6))
        self.assertEqual((self.game(123)["tags"], result["labels_unread_appids"]), (["RPG", "Indie"], []))

    def test_a_tag_without_a_chinese_name_leaves_the_games_tags(self):
        self.add(123)
        result = self.refresh({123: listed(123, tags=(492, 777))})
        self.assertEqual((result["labels_updated_appids"], result["labels_unread_appids"]), ([], [123]))
        self.assertEqual(self.game(123)["tags"], ["Indie", "RPG"])

    def test_one_run_changes_a_bounded_number_of_games(self):
        self.add(1, 2, 3)
        items = {appid: listed(appid, languages=(0, 6, 7)) for appid in (1, 2, 3)}
        with patch.object(cli, "MAX_LABEL_UPDATES", 2):
            first = self.refresh(items)
            second = self.refresh(items, now=NOW + timedelta(hours=6))
        self.assertEqual((first["labels_updated_appids"], first["labels_pending_count"]), ([1, 2], 1))
        self.assertEqual((second["labels_updated_appids"], second["labels_pending_count"]), ([3], 0))

    def test_a_game_steam_did_not_return_keeps_its_values(self):
        self.add(123)
        before = self.game(123)
        self.assertEqual(self.refresh({})["labels_updated_appids"], [])
        self.assertEqual(self.game(123), before)


class StoreLabelPublicationTests(DatabaseFixture):
    def prepare(self, **changes):
        """A batch in which game 101 now has Traditional Chinese and another tag."""
        found = listed(101, languages=(0, 6, 7), tags=(9551,))
        cli.refresh(self.frontend / "data", fetch=lambda appids, *_: {"101": found}, tags=TagNames())
        frozen = freeze(self.frontend, input_revision=self.revision())
        return {**frozen, **changes}

    def publish(self, frozen):
        replay = FrozenMediaPublication(frozen)
        publish_with_retry(self.workspace(), replay, paths=OWNED_PATHS, message="Media",
                           input_revision=frozen["input_revision"], payload_revision=replay.payload_revision,
                           max_attempts=3)
        return replay.result

    def test_labels_join_newer_followers_and_every_projection_agrees(self):
        frozen = self.prepare()
        newer = record(101, followers=9000, follower_checked_at="2026-10-15T01:00:00Z")
        catalog.upsert_sharded(self.other / "data", newer, newer["release_start"], force=True)
        self.push()
        result = self.publish(frozen)
        self.assertEqual((result["labels_updated_appids"], result["labels_superseded_appids"]), ([101], []))
        game = self.remote_json("data/games/101.json")
        self.assertEqual((game["followers"], game["tags"], game["language_support"]["tchinese"]),
                         (9000, ["Life Sim"], True))
        self.assertEqual(self.remote_json("data/catalog.json")["games"][0]["tag_labels_zh_tw"], {"Life Sim": "人生模擬"})
        self.reset(self.other)
        validate_snapshot(self.other / "data")

    def test_a_record_read_in_full_meanwhile_wins(self):
        frozen = self.prepare()
        newer = record(101, tags=["RPG"], content_enriched_at="2099-01-01T00:00:00Z")
        catalog.upsert_sharded(self.other / "data", newer, newer["release_start"], force=True)
        self.push()
        result = self.publish(frozen)
        self.assertEqual((result["labels_updated_appids"], result["labels_superseded_appids"]), ([], [101]))
        self.assertEqual(self.remote_json("data/games/101.json")["tags"], ["RPG"])

    def test_a_game_that_left_is_not_brought_back(self):
        frozen = self.prepare()
        other = record(202)
        catalog.upsert_sharded(self.other / "data", other, other["release_start"], force=True)
        (self.other / "data/games/101.json").unlink()
        catalog._update_month_file(self.other / "data", "2099-01", 101, None)
        catalog._rebuild_small_indexes(self.other / "data")
        self.push()
        self.assertEqual(self.publish(frozen)["labels_superseded_appids"], [101])
        self.assertEqual(self.remote_paths("data/games/"), ["data/games/202.json"])

    def test_a_game_excluded_meanwhile_is_left_alone(self):
        frozen = self.prepare()
        write_json(self.other / "data/excluded_appids.json", {"appids": [101]})
        self.push()
        self.assertEqual(self.publish(frozen)["labels_superseded_appids"], [101])
        self.assertEqual(self.remote_json("data/games/101.json")["tags"], [])

    def test_changed_labels_alone_are_published(self):
        from radar_backend.jobs import publish_media
        frozen = self.prepare(documents=[], store_facts=None)
        frozen["status"].update(due_count=0, removed_appids=[], updated_appids=[])
        batch, receipt = self.root / "batch.json", self.root / "receipt.json"
        write_json(batch, frozen)
        with patch("sys.argv", ["publish_media", "publish", "--frozen", str(batch), "--receipt", str(receipt)]):
            publish_media.main()
        self.assertEqual(load_json(receipt)["media_result"]["labels_updated_appids"], [101])
        self.assertEqual(self.remote_json("data/games/101.json")["tags"], ["Life Sim"])

    def test_malformed_labels_are_rejected(self):
        frozen = self.prepare()
        good = frozen["labels"][0]
        for broken in ({"name": "Other"}, {"language_support": None}, {"tags": "RPG"}):
            frozen["labels"] = [{**good, "fields": {**good["fields"], **broken}}]
            with self.subTest(broken=broken), self.assertRaises(RuntimeError):
                FrozenMediaPublication(frozen)


if __name__ == "__main__":
    unittest.main()
