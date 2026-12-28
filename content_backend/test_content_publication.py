"""Frozen replay contracts against a database like production's, with no source APIs."""
from __future__ import annotations
import contextlib
import copy
from datetime import datetime, timezone
import hashlib
import io
import itertools
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest.mock import Mock, patch

from radar_core.publication import PublicationError, publish_with_retry, snapshot_revision
from radar_core.storage import data_home, documents, primary, primary_store
from radar_core.storage.sql import SqliteClient, StorageError
from radar_core.storage.workspace import BASELINE, DatabaseWorkspace, hydrate_directory
from radar_backend.jobs import enrich_content, publish_content
from radar_backend.jobs.prepare_state import FRONTEND
from radar_backend.publication import catalog
from radar_backend.publication.content_snapshot import (
    FrozenContentPublication, OWNED_PATHS, changed_paths, freeze_enrichment,
    freeze_reconciliation, strict_catalog, validate_snapshot, ACTIVITY_ORIGINS_PATH,
)
from radar_backend.domain.catalog_projection import RETIRED_FIELDS
from radar_backend.state.json_documents import load_json, write_json
from steam_player_modes import BROWSE_SOURCE
from test_twitch_steam_admission import proof, row as twitch_row

CHECKED = "2020-01-01T00:00:00Z"
SOURCE = FRONTEND + "@main"
# A file another collector owns: content publications must leave it alone.
OTHER_COLLECTOR = "data/another-collector.json"


def record(appid, **changes):
    return {"appid": appid, "name": f"Game {appid}", "followers": 6000,
            "follower_checked_at": CHECKED, "release_start": "2099-01-01",
            "release_precision": "day", "release_display_precision": "date_full",
            "release_date_timezone": "Asia/Taipei", "sexual_content_screened": True,
            "header_image": "verified.jpg", "language_support": {"english": True},
            "tags": [], "genres": [], "tags_fetch_status": "ok", "genres_fetch_status": "ok",
            "tag_labels_language": "zh-TW", "genre_labels_language": "zh-TW",
            "artwork_checked_at": CHECKED, "description_checked_at": CHECKED,
            "short_description_language": "zh-TW", "categories": [],
            "categories_source": BROWSE_SOURCE, "categories_checked_at": CHECKED,
            "content_enriched_at": CHECKED, **changes}


def files_in(root):
    return {path.relative_to(root).as_posix(): path.read_bytes() for path in root.rglob("*")
            if path.is_file() and path.name != BASELINE}


class DatabaseFixture(unittest.TestCase):
    """The frontend source in a database with Git projection off, as in production.

    ``frontend`` is what prepare_state hydrates for collection; ``other`` stands for
    another writer whose changes ``push`` commits; ``publish`` replays a frozen batch
    through a fresh DatabaseWorkspace, as the publish jobs do.
    """

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        seed = self.root / "seed"
        write_json(seed / "data/excluded_appids.json", {"appids": []})
        catalog.upsert_sharded(seed / "data", record(101), "2099-01-01")
        self.seed = {**files_in(seed), OTHER_COLLECTOR: b'{"owner": "another collector"}\n',
                     data_home.FLAG: data_home.document(site="database", git_projection=False)}
        self.database = self.database_with(self.seed)
        patcher = patch.object(primary, "client", return_value=self.database)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.writes = itertools.count(1)
        self.frontend, self.other = self.root / "frontend", self.root / "other"
        self.reset(self.frontend)
        self.reset(self.other)

    def database_with(self, files):
        database = SqliteClient()
        self.addCleanup(database.close)
        documents.initialize(database)
        primary_store.bootstrap_primary(database, SOURCE, files, "a" * 40)
        return database

    def reset(self, directory):
        """A fresh copy of the newest snapshot, as prepare_state hydrates one."""
        shutil.rmtree(directory, ignore_errors=True)
        return hydrate_directory(directory, FRONTEND)

    def revision(self, directory=None):
        """The database revision a folder was hydrated from (RADAR_INPUT_REVISION)."""
        return load_json((directory or self.frontend) / BASELINE)["head"]["revision"]

    def head(self):
        return primary_store.read_files(self.database, SOURCE, [data_home.FLAG])[0]

    def push(self, directory=None):
        """Commit what changed in a hydrated folder on the newest snapshot, as another writer would."""
        directory = directory or self.other
        manifest = load_json(directory / BASELINE)["head"]["manifest"]
        files = files_in(directory)
        changed = {name: raw for name, raw in files.items()
                   if name not in manifest or hashlib.sha256(raw).hexdigest() != manifest[name]["digest"]}
        primary_store.publish_patch(self.database, SOURCE, base_generation=self.head()["generation"],
                                    changed=changed, deleted=sorted(set(manifest) - set(files)),
                                    operation_id=f"other-writer-{next(self.writes)}", projection_required=False)
        self.reset(directory)

    def remote_json(self, path):
        return json.loads(primary_store.read_files(self.database, SOURCE, [path])[1][path])

    def remote_paths(self, prefix):
        return sorted(name for name in self.head()["manifest"] if name.startswith(prefix))

    def last_operation_paths(self):
        row = self.database.execute("SELECT change_manifest_json, deleted_json FROM radar_operations "
                                    "WHERE source_id=? ORDER BY generation DESC LIMIT 1", (SOURCE,))[0]
        return set(json.loads(row["change_manifest_json"])) | set(json.loads(row["deleted_json"]))

    def published(self):
        """A fresh copy of what the database now holds."""
        folder = Path(tempfile.mkdtemp(prefix="published-", dir=self.root))
        hydrate_directory(folder, FRONTEND)
        return folder / "data"

    def workspace(self, kind=DatabaseWorkspace):
        """What the publish jobs use: a fresh folder for the newest snapshot."""
        return kind(tempfile.mkdtemp(prefix="workspace-", dir=self.root), FRONTEND, disposable_workspace=True)

    def freeze(self, appid=123, *, event_action="", source_provenance=None, **changes):
        release = changes.get("release_start", "2099-01-01")
        catalog.upsert_sharded(self.frontend / "data", record(appid, **changes), release, force=True)
        return freeze_enrichment(self.frontend, appid=appid, followers=changes.get("followers", 6000),
                                 event_release_date=release, force=False, input_revision=self.revision(),
                                 event_action=event_action, source_provenance=source_provenance)

    def publish(self, frozen, repository=None, attempts=12):
        replay = FrozenContentPublication(frozen)
        receipt = publish_with_retry(
            repository or self.workspace(), replay,
            paths=OWNED_PATHS, message="Frozen content", input_revision=frozen["input_revision"],
            payload_revision=replay.payload_revision, max_attempts=attempts,
        )
        return receipt, replay


class ContentPublicationTests(DatabaseFixture):
    def test_concurrent_appid_updates_replay_frozen_record_without_http(self):
        frozen = self.freeze()
        outer = self

        class ConcurrentWorkspace(DatabaseWorkspace):
            calls = 0

            def stage_commit(self, paths, message):
                self.calls += 1
                if self.calls == 1:
                    catalog.upsert_sharded(outer.other / "data", record(456), "2099-01-01")
                    outer.push()
                return super().stage_commit(paths, message)

        with patch("requests.Session.get", side_effect=AssertionError("Publication made an HTTP source request")):
            receipt, replay = self.publish(frozen, self.workspace(ConcurrentWorkspace))
        self.assertEqual(receipt.attempts, 2)
        self.assertEqual(receipt.published_revision, self.head()["manifest_digest"])
        self.assertEqual({row["appid"] for row in self.remote_json("data/catalog.json")["games"]}, {101, 123, 456})
        self.assertEqual(self.remote_json("data/calendar/2099-01.json")["count"], 3)
        self.assertEqual(self.remote_json("data/publication/steam_content.json")["payload_revision"], snapshot_revision(frozen))
        self.assertNotEqual(receipt.target_snapshot_revision, replay.result["dataset_revision"])
        self.assertEqual(self.remote_json("data/index.json")["generated_at"], frozen["prepared_at"])
        origins = self.remote_json("data/" + ACTIVITY_ORIGINS_PATH)["events"]
        self.assertEqual([event["appid"] for event in origins], [123])
        self.assertEqual(origins[0]["at"], frozen["prepared_at"])
        self.assertEqual(self.remote_json(OTHER_COLLECTOR), {"owner": "another collector"})
        validate_snapshot(self.published())

    def test_a_repeated_batch_is_one_operation_and_endless_contention_fails(self):
        frozen = self.freeze()
        first, _ = self.publish(frozen)
        again, _ = self.publish(frozen)
        self.assertEqual((first.changed, again.changed), (True, False))
        self.assertEqual(again.published_revision, first.published_revision)
        self.assertEqual(len(self.remote_json("data/" + ACTIVITY_ORIGINS_PATH)["events"]), 1)
        outer = self

        class ContendedWorkspace(DatabaseWorkspace):
            def stage_commit(self, paths, message):
                write_json(outer.other / OTHER_COLLECTOR, {"write": next(outer.writes)})
                outer.push()
                return super().stage_commit(paths, message)

        before = self.head()["generation"]
        with self.assertRaisesRegex(PublicationError, "after 2 attempts"):
            self.publish(self.freeze(appid=456), self.workspace(ContendedWorkspace), attempts=2)
        self.assertNotIn("data/games/456.json", self.remote_paths("data/games/"))
        self.assertEqual(self.head()["generation"], before + 2)  # only the two competing writes

    def test_newer_followers_or_date_cannot_be_claimed_as_old_payload(self):
        for changes in (
            {"followers": 7000, "follower_checked_at": "2021-01-01T00:00:00Z"},
            {"release_start": "2099-02-02", "release_date_verified_at": "2021-01-01T00:00:00Z", "follower_checked_at": "2022-01-01T00:00:00Z"},
        ):
            with self.subTest(changes=changes):
                self.reset(self.frontend)
                self.reset(self.other)
                frozen = self.freeze(follower_checked_at=None)
                catalog.upsert_sharded(self.other / "data", record(123, **changes), "2099-01-01", force=True)
                self.push()
                previous = self.head()["manifest_digest"]
                with self.assertRaisesRegex(RuntimeError, "superseded"):
                    self.publish(frozen)
                self.assertEqual(self.head()["manifest_digest"], previous)
                self.assertEqual(self.remote_json("data/games/123.json")["release_start"], changes.get("release_start", "2099-01-01"))

    def test_unknown_dirty_files_are_rejected_before_freezing(self):
        (self.frontend / "unexpected.txt").write_text("unrelated")
        with self.assertRaisesRegex(RuntimeError, "Unrelated dirty"):
            changed_paths(self.frontend)

    def test_changes_are_measured_against_the_hydrated_database_snapshot(self):
        with patch("subprocess.run", side_effect=AssertionError("no Git")):
            self.assertEqual(changed_paths(self.frontend), [])
            catalog.upsert_sharded(self.frontend / "data", record(456), "2099-01-01")
            (self.frontend / "data/lists/released.json").unlink()
            paths = changed_paths(self.frontend)
        self.assertIn("data/games/456.json", paths)
        self.assertIn("data/lists/released.json", paths)
        self.assertNotIn("data/games/101.json", paths)
        self.assertEqual(paths, sorted(paths))
        for name, change in (("edited", lambda: write_json(self.other / OTHER_COLLECTOR, {"edited": True})),
                             ("removed", lambda: (self.other / OTHER_COLLECTOR).unlink())):
            with self.subTest(name=name):
                self.reset(self.other)
                change()
                with self.assertRaisesRegex(RuntimeError, "Unrelated dirty file .*another-collector"):
                    changed_paths(self.other)
        self.reset(self.other)
        (self.other / "data/games/999.json").symlink_to(self.other / "data/games/101.json")
        with self.assertRaisesRegex(RuntimeError, "symlinks"):
            changed_paths(self.other)
        plain = self.root / "plain"
        write_json(plain / "data/index.json", {})
        with self.assertRaisesRegex(RuntimeError, "not hydrated"):
            changed_paths(plain)

    def test_partial_reconciliation_keeps_frozen_failures_and_does_not_fetch(self):
        self.freeze()
        master = self.root / "master.json"
        write_json(master, {"games": [record(101), record(123), record(456)]})
        status = {"generated_at": CHECKED, "qualified_master": 3, "attempted": 2, "enriched": 1,
                  "repaired_indexes": 0, "complete": False, "pending_count": 1,
                  "pending_enrichment": {"456": ["missing_record"]}, "public_count": 2,
                  "failures": {"456": {"attempted_at": CHECKED, "retry_after": "2020-01-01T06:00:00Z", "reason": "429"}}}
        write_json(self.frontend / "data/content_refresh_status.json", status)
        frozen = freeze_reconciliation(self.frontend, master_path=master,
                                       input_revision=self.revision(), source_revision="a" * 40)
        untouched = copy.deepcopy(frozen)
        with patch("requests.Session.get", side_effect=AssertionError("No source request in replay")):
            receipt, replay = self.publish(frozen)
        result = self.remote_json("data/content_refresh_status.json")
        self.assertFalse(result["complete"])
        self.assertEqual(result["attempted"], 2)
        self.assertEqual(result["failures"], status["failures"])
        self.assertEqual(result["pending_enrichment"], {"456": ["missing_record"]})
        self.assertEqual(replay.result["pending_count"], 1)
        self.assertEqual(frozen, untouched)
        self.assertTrue(receipt.changed)
        self.assertEqual(self.remote_json("data/" + ACTIVITY_ORIGINS_PATH)["events"][0]["update_reason"],
                         "steam_catalog_sync")
        self.publish(frozen)
        self.assertEqual(self.remote_json("data/content_refresh_status.json"), result)

    def test_reconciliation_marks_superseded_records_partial(self):
        self.freeze()
        master = self.root / "master.json"
        write_json(master, {"games": [record(101), record(123)]})
        status = {"complete": True, "failures": {}, "pending_enrichment": {},
                  "generated_at": CHECKED, "attempted": 1, "enriched": 1, "pending_count": 0}
        write_json(self.frontend / "data/content_refresh_status.json", status)
        frozen = freeze_reconciliation(self.frontend, master_path=master,
                                       input_revision=self.revision(), source_revision="a" * 40)
        catalog.upsert_sharded(self.other / "data", record(123, followers=7000,
                               follower_checked_at="2021-01-01T00:00:00Z"), "2099-01-01", force=True)
        self.push()
        _, replay = self.publish(frozen)
        self.assertFalse(replay.result["complete"])
        self.assertEqual(replay.result["superseded_appids"], [123])
        self.assertEqual(self.remote_json("data/games/123.json")["followers"], 7000)

    def test_newer_reconciliation_metadata_and_cooldown_survive_old_frozen_batch(self):
        self.freeze()
        master = self.root / "master.json"
        write_json(master, {"games": [record(101), record(123), record(456)]})
        old = {"complete": False, "failures": {}, "pending_enrichment": {"456": ["missing_record"]},
               "generated_at": CHECKED, "attempted": 1, "enriched": 1}
        write_json(self.frontend / "data/content_refresh_status.json", old)
        frozen = freeze_reconciliation(self.frontend, master_path=master,
                                       input_revision=self.revision(), source_revision="a" * 40)
        latest = {**old, "generated_at": "2021-01-01T00:00:00Z", "attempted": 7, "enriched": 6,
                  "failures": {"456": {"attempted_at": "2021-01-01T00:00:00Z",
                                       "retry_after": "2021-01-01T06:00:00Z", "reason": "newer 429"}}}
        write_json(self.other / "data/content_refresh_status.json", latest)
        self.push()
        self.publish(frozen)
        result = self.remote_json("data/content_refresh_status.json")
        self.assertEqual(result["generated_at"], latest["generated_at"])
        self.assertEqual(result["attempted"], 7)
        self.assertEqual(result["enriched"], 6)
        self.assertEqual(result["failures"], latest["failures"])
        self.assertEqual(result["pending_enrichment"], {"456": ["missing_record"]})

    def test_unchanged_reconciliation_still_moves_the_receipt_time(self):
        self.freeze()
        master = self.root / "master.json"
        write_json(master, {"games": [record(101), record(123)]})
        status = {"complete": True, "failures": {}, "pending_enrichment": {},
                  "generated_at": CHECKED, "attempted": 0, "enriched": 0, "pending_count": 0}
        write_json(self.frontend / "data/content_refresh_status.json", status)
        self.publish(freeze_reconciliation(self.frontend, master_path=master,
                                           input_revision=self.revision(), source_revision="a" * 40))
        first = self.remote_json("data/content_refresh_status.json")
        index = self.remote_json("data/index.json")
        self.reset(self.frontend)
        later = "2021-01-01T00:00:00Z"
        write_json(self.frontend / "data/content_refresh_status.json", {**status, "generated_at": later})
        self.publish(freeze_reconciliation(self.frontend, master_path=master,
                                           input_revision=self.revision(), source_revision="a" * 40))
        self.assertEqual(self.remote_json("data/content_refresh_status.json"), {**first, "generated_at": later})
        # Other unchanged documents still keep their published times.
        self.assertEqual(self.remote_json("data/index.json"), index)

    def test_partial_batch_does_not_become_complete_when_other_publisher_fills_gap(self):
        self.freeze()
        master = self.root / "master.json"
        write_json(master, {"games": [record(101), record(123), record(456)]})
        write_json(self.frontend / "data/content_refresh_status.json",
                   {"complete": False, "failures": {}, "pending_enrichment": {"456": ["missing_record"]},
                    "generated_at": CHECKED, "attempted": 1, "enriched": 1})
        frozen = freeze_reconciliation(self.frontend, master_path=master,
                                       input_revision=self.revision(), source_revision="a" * 40)
        catalog.upsert_sharded(self.other / "data", record(456), "2099-01-01")
        self.push()
        _, replay = self.publish(frozen)
        self.assertTrue(replay.result["actual_catalog_complete"])
        self.assertEqual(replay.result["pending_count"], 0)
        self.assertFalse(replay.result["complete"])

    def test_retries_across_taipei_midnight_keep_frozen_clock_and_release_lists(self):
        before_midnight = datetime(2026, 10, 8, 15, 59, 59, tzinfo=timezone.utc)
        after_midnight = datetime(2026, 10, 8, 16, 0, 1, tzinfo=timezone.utc)
        incoming = record(123, release_start="2026-10-08")
        catalog.upsert_sharded(self.frontend / "data", incoming, incoming["release_start"],
                               force=True, generated_at=before_midnight.isoformat(), now=before_midnight)

        class PrepareClock(datetime):
            @classmethod
            def now(cls, tz=None):
                return before_midnight.astimezone(tz) if tz else before_midnight.replace(tzinfo=None)

        with patch("radar_backend.publication.content_snapshot.datetime", PrepareClock):
            frozen = freeze_enrichment(self.frontend, appid=123, followers=6000,
                                       event_release_date=incoming["release_start"], force=False,
                                       input_revision=self.revision())
        outer = self

        class MidnightClock(datetime):
            @classmethod
            def now(cls, tz=None):
                return after_midnight.astimezone(tz) if tz else after_midnight.replace(tzinfo=None)

        class FirstCommitRacedWorkspace(DatabaseWorkspace):
            snapshots = []
            def stage_commit(self, paths, message):
                self.snapshots.append((self.root / "data/lists/upcoming.json").read_text())
                if len(self.snapshots) == 1:
                    # Another collector commits first, so this attempt meets a newer generation.
                    write_json(outer.other / OTHER_COLLECTOR, {"raced": True})
                    outer.push()
                return super().stage_commit(paths, message)

        repository = self.workspace(FirstCommitRacedWorkspace)
        with patch("radar_backend.publication.content_snapshot.datetime", MidnightClock), patch("radar_backend.publication.catalog.datetime", MidnightClock):
            receipt, _ = self.publish(frozen, repository)
        self.assertEqual(receipt.attempts, 2)
        self.assertEqual(repository.snapshots[0], repository.snapshots[1])
        self.assertIn(123, self.remote_json("data/lists/upcoming.json")["appids"])
        self.assertNotIn(123, self.remote_json("data/lists/released.json")["appids"])

    def run_cli(self, *argv):
        with patch("sys.argv", ["publish_content", *argv]):
            publish_content.main()

    def test_cli_publishes_from_a_temporary_folder_without_git(self):
        path, receipt_path, runner = self.root / "frozen.json", self.root / "receipt.json", self.root / "runner"
        write_json(path, self.freeze())
        runner.mkdir()
        with patch.dict(os.environ, RUNNER_TEMP=str(runner)), \
                patch("subprocess.run", side_effect=AssertionError("no Git")), \
                patch("subprocess.Popen", side_effect=AssertionError("no Git")):
            self.run_cli("publish", "--frozen", str(path), "--receipt", str(receipt_path))
        report = load_json(receipt_path)
        self.assertEqual(report["job_result"]["status"], "complete")
        self.assertTrue(report["job_result"]["published"])
        self.assertEqual(report["publication_receipt"]["published_revision"], self.head()["manifest_digest"])
        self.assertEqual(self.remote_json("data/games/123.json")["appid"], 123)
        self.assertEqual([row["delivery_target"] for row in self.database.execute(
            "SELECT delivery_target FROM radar_operations WHERE source_id=? AND operation_id NOT LIKE 'other-%'",
            (SOURCE,))], ["database_only"])
        self.assertEqual(list(runner.iterdir()), [])

    def test_cli_failed_commit_replaces_stale_success_receipt_with_failed_result(self):
        path, receipt_path = self.root / "frozen.json", self.root / "receipt.json"
        write_json(path, self.freeze())
        write_json(receipt_path, {"publication_receipt": {"published_revision": "fake-old-success"}})
        busy = StorageError("LEASE_BUSY", "The database is busy.")
        with patch.object(DatabaseWorkspace, "stage_commit", side_effect=busy), self.assertRaises(StorageError):
            self.run_cli("publish", "--frozen", str(path), "--receipt", str(receipt_path))
        receipt = load_json(receipt_path)
        self.assertNotIn("publication_receipt", receipt)
        self.assertEqual(receipt["job_result"]["status"], "failed")
        self.assertFalse(receipt["job_result"]["published"])
        self.assertEqual(self.remote_json("data/index.json")["game_count"], 1)

    def test_receipt_path_cannot_overwrite_frozen_input(self):
        path = self.root / "frozen.json"
        write_json(path, self.freeze())
        original = path.read_text()
        with self.assertRaises(SystemExit):
            self.run_cli("publish", "--frozen", str(path), "--receipt", str(path))
        self.assertEqual(path.read_text(), original)

    def test_present_corrupt_catalog_documents_fail_closed(self):
        for name in ("games/101.json", "calendar/2099-01.json", "index.json", "catalog.json", "lists/upcoming.json"):
            with self.subTest(name=name):
                path = self.frontend / "data" / name
                old = path.read_text()
                path.write_text("{broken")
                with self.assertRaises(ValueError):
                    strict_catalog(self.frontend / "data")
                self.assertEqual(path.read_text(), "{broken")
                path.write_text(old)
        path = self.frontend / "data/index.json"
        path.write_text('{"game_count":1,"game_count":2,"months":[]}')
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            strict_catalog(self.frontend / "data")

    def test_corrupt_authoritative_master_does_not_become_complete_empty_batch(self):
        master = self.root / "master.json"
        master.write_text("{broken")
        write_json(self.frontend / "data/content_refresh_status.json",
                   {"complete": False, "failures": {}, "pending_enrichment": {}})
        with self.assertRaises(ValueError):
            freeze_reconciliation(self.frontend, master_path=master,
                                  input_revision="b" * 40, source_revision="a" * 40)

    def test_projection_payload_is_checked_even_when_revision_header_matches(self):
        path = self.frontend / "data/catalog.json"
        value = load_json(path)
        value["games"][0]["name"] = "Corrupt projection retaining revision"
        write_json(path, value)
        with self.assertRaisesRegex(RuntimeError, "projection"):
            validate_snapshot(self.frontend / "data")

    def test_projection_written_before_the_list_fields_were_trimmed_stays_valid(self):
        data = self.frontend / "data"
        path = data / "catalog.json"
        slim = load_json(path)
        shard = load_json(data / "games/101.json")
        wide = {**slim, "games": [{**row, **{key: shard[key] for key in RETIRED_FIELDS if key in shard}}
                                  for row in slim["games"]]}
        self.assertIn("content_enriched_at", wide["games"][0])
        write_json(path, wide)
        validate_snapshot(data)
        # Any other shape is still corrupt: some retired fields only, or a kept one missing.
        partial = copy.deepcopy(wide)
        del partial["games"][0]["content_enriched_at"]
        lacking = copy.deepcopy(slim)
        del lacking["games"][0]["header_image"]
        for value in (partial, lacking):
            write_json(path, value)
            with self.subTest(value=value), self.assertRaisesRegex(RuntimeError, "projection"):
                validate_snapshot(data)

    def test_latest_adult_exclusion_stops_publishing_cached_record(self):
        frozen = self.freeze()
        write_json(self.other / "data/excluded_appids.json", {"appids": [123]})
        self.push()
        with self.assertRaisesRegex(RuntimeError, "adult audit"):
            self.publish(frozen)
        self.assertFalse((self.other / "data/games/123.json").exists())

    def test_origins_follow_frozen_dispatch_action_with_explicit_daily_evidence(self):
        cases = (
            ("steam_game_twitch_discovered", None, "twitch_rankings"),
            ("steam_game_qualified", None, "steam_official_verification"),
            ("steam_game_refresh", None, "steam_metadata_refresh"),
            ("steam_game_qualified", {"discovery_source": "steam_daily_search"}, "steam_official_verification"),
            ("steam_game_qualified", {"discovery_source": "steam_daily_search",
                                      "source_workflow": "steam-two-phase.yml",
                                      "source_repository": "danielet087/game-trend-radar-backend"}, "steam_daily_search"),
        )
        for index, (action, provenance, reason) in enumerate(cases):
            with self.subTest(action=action, provenance=provenance):
                frozen = self.freeze(appid=200 + index, event_action=action, source_provenance=provenance)
                original = copy.deepcopy(frozen)
                with patch.dict(os.environ, EVENT_ACTION="steam_game_refresh", DISCOVERY_SOURCE="steam_daily_search"):
                    receipt, replay = self.publish(frozen)
                event = self.remote_json("data/" + ACTIVITY_ORIGINS_PATH)["events"][-1]
                self.assertEqual(event["appid"], 200 + index)
                self.assertEqual(event["update_reason"], reason)
                self.assertEqual(frozen, original)
                self.assertEqual(replay.frozen["activity_origin"]["event_action"], action)
                self.assertIn("data/" + ACTIVITY_ORIGINS_PATH, OWNED_PATHS)
                committed = self.last_operation_paths()
                self.assertTrue(receipt.changed)
                self.assertIn("data/" + ACTIVITY_ORIGINS_PATH, committed)
                self.assertIn(f"data/games/{200 + index}.json", committed)

    def test_date_refresh_does_not_reuse_persistent_twitch_admission_as_reason(self):
        from test_twitch_steam_admission import proof
        initial = record(101, twitch_admission=proof(101), steam_type="game", release_end="2099-01-01",
                         release_time_utc="2099-01-01T00:00:00Z", release_timestamp_taipei_date="2099-01-01")
        catalog.upsert_sharded(self.frontend / "data", initial, "2099-01-01", force=True)
        self.push(self.frontend)
        frozen = self.freeze(appid=101, event_action="steam_game_refresh", twitch_admission=proof(101),
                             steam_type="game", release_start="2099-02-01", release_end="2099-02-01",
                             release_time_utc="2099-02-01T00:00:00Z", release_timestamp_taipei_date="2099-02-01",
                             release_date_verified_at="2026-10-13T00:00:00Z", content_enriched_at="2026-10-13T00:00:00Z")
        self.publish(frozen)
        event = self.remote_json("data/" + ACTIVITY_ORIGINS_PATH)["events"][0]
        self.assertEqual(event["type"], "release_date")
        self.assertEqual(event["previous_date"], "2099-01-01")
        self.assertEqual(event["date"], "2099-02-01")
        self.assertEqual(event["update_reason"], "steam_metadata_refresh")
        self.assertEqual(self.remote_json("data/games/101.json")["twitch_admission"], proof(101))

    def test_unrelated_metadata_change_and_completed_retry_do_not_create_events(self):
        frozen = self.freeze(appid=101, event_action="steam_game_refresh", name="A changed title")
        self.publish(frozen)
        self.assertNotIn("data/" + ACTIVITY_ORIGINS_PATH, self.remote_paths("data/publication/"))
        receipt, _ = self.publish(frozen)
        self.assertFalse(receipt.changed)
        self.assertNotIn("data/" + ACTIVITY_ORIGINS_PATH, self.remote_paths("data/publication/"))

    def test_corrupt_origin_history_and_relabelled_frozen_trigger_are_rejected(self):
        frozen = self.freeze(event_action="steam_game_qualified")
        frozen["activity_origin"]["update_reason"] = "twitch_rankings"
        with self.assertRaisesRegex(RuntimeError, "trigger evidence"):
            FrozenContentPublication(frozen)
        path = self.frontend / "data" / ACTIVITY_ORIGINS_PATH
        write_json(path, {"schema_version": 1, "events": [{"appid": 123}]})
        with self.assertRaisesRegex(RuntimeError, "origin event"):
            strict_catalog(self.frontend / "data")

    def test_origin_history_preserves_latest_remote_events_with_bounded_retention(self):
        history = [{"id": f"existing-{index}", "appid": 9999, "type": "added", "date": "2099-01-01",
                    "update_reason": "steam_catalog_sync", "at": CHECKED} for index in range(1000)]
        write_json(self.other / "data" / ACTIVITY_ORIGINS_PATH, {"schema_version": 1, "events": history})
        self.push()
        frozen = self.freeze(event_action="steam_game_qualified")
        self.publish(frozen)
        events = self.remote_json("data/" + ACTIVITY_ORIGINS_PATH)["events"]
        self.assertEqual(len(events), 1000)
        self.assertEqual(events[:-1], history[1:])
        self.assertEqual(events[-1]["appid"], 123)
        self.assertEqual(events[-1]["update_reason"], "steam_official_verification")
        self.publish(frozen)
        self.assertEqual(self.remote_json("data/" + ACTIVITY_ORIGINS_PATH)["events"], events)


class RepeatedHandOffTests(DatabaseFixture):
    """The Steam backend sends a game again when it stopped before noting that it had."""

    def reads_steam(self, *options, followers="6000", release="2099-01-01", admission=None):
        """Run the job on the newest catalog; False when it finished without a Steam request."""
        steam = Mock(side_effect=lambda _session, **event: record(
            event["appid"], followers=event["followers"], release_start=event["event_release_date"],
            main_capsule_image=""))
        arguments = ["--appid", "123", "--followers", followers, "--release-date", release,
                     "--follower-checked-at", CHECKED, "--data-dir", str(self.frontend / "data"), *options]
        if admission is not None:
            write_json(self.root / "admission.json", admission)
            arguments += ["--twitch-admission", str(self.root / "admission.json")]
        with patch.object(sys, "argv", ["enrich_game.py", *arguments]), contextlib.redirect_stdout(io.StringIO()):
            enrich_content.main(build_record=steam, publish=Mock(return_value=True))
        return steam.called

    def test_a_hand_off_that_arrives_twice_reads_steam_once(self):
        self.assertTrue(self.reads_steam("--skip-published"))
        self.publish(self.freeze())
        self.reset(self.frontend)
        published = self.remote_json("data/games/123.json")
        self.assertFalse(self.reads_steam("--skip-published"))
        # The steps after it run as ever, and change nothing about the game.
        self.assertEqual(changed_paths(self.frontend), [])
        self.publish(freeze_enrichment(self.frontend, appid=123, followers=6000, event_release_date="2099-01-01",
                                       force=False, input_revision=self.revision()))
        self.assertEqual(self.remote_json("data/games/123.json"), published)
        self.assertEqual(self.remote_json("data/calendar/2099-01.json")["count"], 2)

    def test_a_refresh_and_a_run_by_hand_always_read_steam(self):
        catalog.upsert_sharded(self.frontend / "data", record(123), "2099-01-01")
        self.assertTrue(self.reads_steam())
        self.assertTrue(self.reads_steam("--force"))

    def test_news_in_the_hand_off_or_a_gap_in_the_catalog_reads_steam(self):
        data = self.frontend / "data"
        catalog.upsert_sharded(data, record(123, release_date_verified_at=CHECKED), "2099-01-01")
        self.assertFalse(self.reads_steam("--skip-published"))
        self.assertTrue(self.reads_steam("--skip-published", followers="6001"))
        self.assertTrue(self.reads_steam("--skip-published", release="2099-01-02"))
        (data / "calendar/2099-01.json").unlink()
        self.assertTrue(self.reads_steam("--skip-published"))
        for gap in ({"tags_fetch_status": "retry"}, {"description_checked_at": None}, {"categories_source": None}):
            with self.subTest(gap=gap):
                self.reset(self.frontend)
                catalog.upsert_sharded(data, record(123, **gap), "2099-01-01")
                self.assertTrue(self.reads_steam("--skip-published"))

    def test_a_twitch_hand_off_is_the_same_only_with_the_same_proof(self):
        game = {**twitch_row("2099-01-01", followers=None), "follower_checked_at": None}
        catalog.upsert_sharded(self.frontend / "data", game, "2099-01-01")
        event = {"followers": "", "release": "2099-01-01"}
        self.assertFalse(self.reads_steam("--skip-published", admission=proof(), **event))
        self.assertTrue(self.reads_steam(
            "--skip-published", admission={**proof(), "checked_at": "2026-10-03T08:00:00Z"}, **event))


class WorkflowPublicationTests(unittest.TestCase):
    def test_only_an_automatic_hand_off_may_skip_steam(self):
        root = Path(__file__).resolve().parents[1]
        workflow = (root / ".github/workflows/steam-content-enrichment-dispatch.yml").read_text()
        step = workflow.split("      - name: Enrich one qualified game", 1)[1].split("      - name:", 1)[0]
        command = textwrap.dedent(step.split("        run: |\n", 1)[1])
        for action, option in (("steam_game_qualified", "--skip-published"), ("", None),
                               ("steam_game_twitch_discovered", "--skip-published"), ("steam_game_refresh", "--force")):
            with self.subTest(action=action):
                result = subprocess.run(["bash", "-e", "-c", 'python() { printf "%s\\n" "$@"; }\n' + command],
                                        env={**os.environ, "EVENT_ACTION": action, "TWITCH_ADMISSION_PATH": "none",
                                             "APPID": "123", "OFFICIAL_FOLLOWERS": "", "RELEASE_DATE": "2099-01-01",
                                             "OFFICIAL_CHECKED_AT_TAIPEI": ""},
                                        text=True, capture_output=True, check=True)
                given = result.stdout.splitlines()
                self.assertEqual(given[:5], ["content_backend/enrich_game.py", "--appid", "123", "--followers", ""])
                self.assertEqual([word for word in given if word in {"--skip-published", "--force"}],
                                 [option] if option else [])

    def test_publication_commands_need_only_the_database_and_fixed_attempts_in_job(self):
        root = Path(__file__).resolve().parents[1]
        for workflow in ("steam-content-enrichment-dispatch.yml", "steam-catalog-reconcile.yml"):
            text = (root / ".github/workflows" / workflow).read_text()
            publish = text.split("      - name: Publish frozen", 1)[1].split("      - name:", 1)[0]
            self.assertNotIn("GH_TOKEN", publish)
            self.assertNotIn("--frontend", publish)
            self.assertIn("-m radar_backend.jobs.publish_content publish", publish)
            self.assertNotIn("for attempt", text)
        reconcile = (root / ".github/workflows/steam-catalog-reconcile.yml").read_text()
        self.assertEqual(reconcile.count("python -u content_backend/reconcile_catalog.py"), 1)
        summary = reconcile.split("      - name: Report acknowledged publication", 1)[1]
        self.assertIn('JobResult.from_dict(report["job_result"])', summary)
        self.assertIn('PublicationReceipt.from_dict(report["publication_receipt"])', summary)
        self.assertIn("job.successful", summary)
        self.assertIn("尚未收到本輪發布確認", summary)
        self.assertNotIn('Path("frontend/data/content_refresh_status.json")', summary)
        source = (root / "content_backend/radar_backend/jobs/publish_content.py").read_text()
        self.assertIn('max_attempts=12 if kind == "enrichment" else 8', source)

    def test_dispatch_action_and_upstream_evidence_are_passed_to_freeze_only(self):
        root = Path(__file__).resolve().parents[1]
        workflow = (root / ".github/workflows/steam-content-enrichment-dispatch.yml").read_text()
        freeze = workflow.split("      - name: Freeze validated game", 1)[1].split("      - name:", 1)[0]
        publish = workflow.split("      - name: Publish frozen content", 1)[1].split("      - name:", 1)[0]
        self.assertIn('--event-action "$EVENT_ACTION"', freeze)
        self.assertIn('--discovery-source "$DISCOVERY_SOURCE"', freeze)
        self.assertIn('--source-workflow "$SOURCE_WORKFLOW"', freeze)
        self.assertNotIn("--event-action", publish)

    def test_every_failure_notice_names_a_step_that_exists(self):
        # Without completion-step the notice records nothing (media, 11-19 to 12-02).
        root = Path(__file__).resolve().parents[1]
        for path in sorted((root / ".github/workflows").glob("*.yml")):
            text = path.read_text()
            for notice in text.split("scheduled-failure-notice@")[1:]:
                with self.subTest(workflow=path.name):
                    settings = notice.split("\n\n", 1)[0]
                    step = re.search(r"completion-step: \"?([^\"\n]+)\"?", settings)
                    self.assertIsNotNone(step)
                    self.assertIn(f"- name: {step.group(1)}\n", text)

    def test_no_workflow_clones_pushes_or_reads_the_retired_switches(self):
        root = Path(__file__).resolve().parents[1]
        for path in sorted((root / ".github/workflows").glob("*.yml")):
            text = path.read_text()
            with self.subTest(workflow=path.name):
                for retired in ("FRONTEND_REPO_TOKEN", "RADAR_DATABASE_PRIMARY", "RADAR_DATABASE_MIGRATION_PAUSE",
                                "repo clone", "git clone", "git -C", "gh auth setup-git"):
                    self.assertNotIn(retired, text)
                # Offline tests run beside the job's database credentials but never use them.
                for step in text.split("      - name: ")[1:]:
                    if "unittest discover" in step and "TURSO_DATABASE_URL" in text:
                        self.assertIn("TURSO_DATABASE_URL: ''", step)
                        self.assertIn("TURSO_AUTH_TOKEN: ''", step)

    def test_a_merge_starts_only_the_tests(self):
        root = Path(__file__).resolve().parents[1]
        started = {path.name for path in (root / ".github/workflows").glob("*.yml")
                   if re.search(r"(?m)^  push:", path.read_text())}
        self.assertEqual(started, {"test-steam-content-publication.yml"})

    def test_a_partial_checkout_that_runs_the_tests_has_every_workflow(self):
        # The tests above read the whole folder; without it they fail inside the scheduled jobs only.
        root = Path(__file__).resolve().parents[1]
        for path in sorted((root / ".github/workflows").glob("*.yml")):
            text = path.read_text()
            if "sparse-checkout: |" in text and "unittest discover" in text:
                with self.subTest(workflow=path.name):
                    self.assertIn("            .github/workflows/\n", text)


if __name__ == "__main__":
    unittest.main()
