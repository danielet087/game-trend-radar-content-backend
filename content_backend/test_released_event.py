"""An ordinary qualification event for a game that is already out (the owner, 2026-12-28)."""
import json
import sys
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from io import StringIO
from unittest.mock import Mock, patch

from enrich_game import build_record
from radar_backend.jobs import enrich_content
from radar_backend.publication.content_snapshot import freeze_enrichment
from test_content_publication import DatabaseFixture

COUNTED_AT = '2026-09-20T03:45:07+08:00'
NOW = datetime(2026, 12, 29, 1, 5, tzinfo=timezone.utc)
# Steam's own answers of 2026-12-28: AppID, name, Browse's release time, the day
# Taiwan's Store page shows, and Taiwan's day of that time.
GLORY = (2239670, 'Glory To The Heroes™', 1791562945, '2026 年 10 月 9 日', '2026-10-10')
FANTASY = (3447280, 'Fantasy World Manager', 1793199636, '2026 年 10 月 28 日', '2026-10-28')
LACEY = (3459340, "Lacey's Flash Games", 1793481905, '2026 年 10 月 31 日', '2026-11-01')


def browse_answer(game, **release):
    appid, name, stamp = game[:3]
    return {'appid': appid, 'success': 1, 'visible': True, 'name': name,
            'release': {'steam_release_date': stamp, **release},
            'categories': {'supported_player_categoryids': [2]},
            'supported_languages': [{'elanguage': 0, 'supported': True}],
            'assets': {'asset_url_format': f'https://shared.akamai.steamstatic.com/store_item_assets/steam/apps/{appid}/${{FILENAME}}',
                       'header': 'header.jpg', 'main_capsule': 'capsule_616x353.jpg'}}


def details_answer(game, **changes):
    return {'steam_appid': game[0], 'type': 'game', 'name': game[1],
            'release_date': {'coming_soon': False, 'date': game[3]}, **changes}


def enrich(game, *, browse=None, details=None, day=None, now=NOW, **options):
    clock = Mock(wraps=datetime)
    clock.now.side_effect = lambda tz=None: now.astimezone(tz)
    with patch('enrich_game.browse_one', return_value=browse or browse_answer(game)), \
            patch('enrich_game.appdetails', return_value=details_answer(game) if details is None else details), \
            patch('enrich_game.fetch_store_taxonomy', return_value={
                'tags': ['Simulation'], 'tag_ids': {'Simulation': 599}, 'tag_labels_zh_tw': {'Simulation': '模擬'},
                'genres': [], 'genre_labels_zh_tw': {}}), \
            patch('enrich_game.time.sleep'), patch('enrich_game.datetime', clock):
        return build_record(object(), appid=game[0], followers=36606, event_release_date=day or game[4],
                            follower_checked_at=COUNTED_AT, **options)


class ReleasedEventTests(unittest.TestCase):
    def test_a_launched_game_gets_its_record_with_the_day_both_sources_confirm(self):
        for game in (GLORY, FANTASY, LACEY):
            with self.subTest(game=game[1]):
                row = enrich(game)
                self.assertEqual({row[key] for key in ('release_raw', 'release_start', 'release_end',
                                                       'release_timestamp_taipei_date')}, {game[4]})
                self.assertEqual(row['release_display_precision'], 'date_full')
                self.assertIs(row['release_date_conflict'], False)
                self.assertEqual(row['release_date_basis'], 'steam_released_taiwan_store_date_verified')
                self.assertEqual((row['followers'], row['follower_checked_at']), (36606, COUNTED_AT))
        # An evening launch in the Americas: the Store page's own day stays beside Taiwan's.
        self.assertEqual(enrich(GLORY)['release_store_date'], '2026-10-09')

    def test_a_game_counted_on_its_launch_day_is_accepted_right_after_the_launch(self):
        launch = datetime.fromtimestamp(FANTASY[2], timezone.utc)
        self.assertEqual(enrich(FANTASY, now=launch.replace(minute=5))['release_start'], '2026-10-28')
        with self.assertRaisesRegex(RuntimeError, 'exact Store date'):
            enrich(FANTASY, now=launch.replace(hour=14))

    def test_one_source_alone_or_another_day_is_still_refused(self):
        refused = {
            'the event names another day': dict(day='2026-10-09'),
            'Browse still says coming soon': dict(browse=browse_answer(GLORY, is_coming_soon=True)),
            'Browse shows a year': dict(browse=browse_answer(GLORY, coming_soon_display='date_year')),
            'Browse gives no time': dict(browse=browse_answer(GLORY, steam_release_date=None)),
            'the Store page is missing': dict(details={}),
            'the Store page is of another game': dict(details=details_answer(GLORY, steam_appid=10)),
            'the Store page is of a DLC': dict(details=details_answer(GLORY, type='dlc')),
            'the Store page says coming soon': dict(details=details_answer(
                GLORY, release_date={'coming_soon': True, 'date': GLORY[3]})),
            'the Store page shows a month': dict(details=details_answer(
                GLORY, release_date={'coming_soon': False, 'date': '2026 年 10 月'})),
            'the two days are further apart than a time zone': dict(details=details_answer(
                GLORY, release_date={'coming_soon': False, 'date': '2026 年 10 月 7 日'})),
        }
        for reason, options in refused.items():
            with self.subTest(reason), self.assertRaisesRegex(RuntimeError, 'exact Store date'):
                enrich(GLORY, **options)


class ReleasedEventPublicationTests(DatabaseFixture):
    def test_the_event_puts_the_game_on_the_calendar_and_not_among_the_recent_ones(self):
        argv = ['enrich_game.py', '--appid', str(GLORY[0]), '--followers', '36606', '--release-date', GLORY[4],
                '--follower-checked-at', COUNTED_AT, '--data-dir', str(self.frontend / 'data'), '--skip-published']
        with patch.object(sys, 'argv', argv), redirect_stdout(StringIO()) as output:
            enrich_content.main(build_record=lambda session, *, appid, followers, event_release_date,
                                follower_checked_at, twitch_admission: enrich(GLORY))
        self.assertIn('"changed": true', output.getvalue())
        self.publish(freeze_enrichment(
            self.frontend, appid=GLORY[0], followers=36606, event_release_date=GLORY[4], force=False,
            input_revision=self.revision(), event_action='steam_game_qualified'))
        row = self.remote_json(f'data/games/{GLORY[0]}.json')
        self.assertEqual((row['release_start'], row['release_store_date']), ('2026-10-10', '2026-10-09'))
        self.assertEqual([game['appid'] for game in self.remote_json('data/calendar/2026-10.json')['games']], [GLORY[0]])
        self.assertIn(GLORY[0], [game['appid'] for game in self.remote_json('data/catalog.json')['games']])
        for name in ('upcoming', 'released'):
            self.assertNotIn(GLORY[0], self.remote_json(f'data/lists/{name}.json')['appids'])


if __name__ == '__main__':
    unittest.main()
