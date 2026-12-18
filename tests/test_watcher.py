"""Offline tests for the NBA totals watcher.

The Odds API, BALLDONTLIE, and Telegram are mocked. Nothing here spends a credit
or posts a message.
"""
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from contextlib import redirect_stdout
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import parlays  # noqa: E402
import watcher  # noqa: E402


def _team(full, name=None):
    return {"full_name": full, "name": name or full.split()[-1]}


def _raw(gid, away, home, a, h, period, clock, state, tip, status=None):
    return {
        "id": gid,
        "visitor_team": _team(away),
        "home_team": _team(home),
        "visitor_team_score": a,
        "home_team_score": h,
        "period": period,
        "time": clock,
        "status": status or "",
        "status_state": state,
        "datetime": tip,
    }


KNICKS_TIP = "2026-11-18T00:30:00Z"  # 7:30 PM EST


def _attach_box(game):
    """Box score the possession model needs. Points match the scoreboard."""
    game["box"] = {
        "away": {"fga": 78, "fta": 22, "oreb": 10, "tov": 12, "pts": game["away_score"]},
        "home": {"fga": 76, "fta": 20, "oreb": 9, "tov": 11, "pts": game["home_score"]},
    }
    return game


class WatcherTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="nba-watch-")
        self._env = {}
        for key in ("NBA_STATE_DIR", "NBA_LOG_PATH", "NBA_SLOT", "NBA_BASE",
                    "NBA_MAX_POLLS", "NBA_MAX_RUNTIME_S", "NBA_SKIP_BOX_SCORES", "NBA_SKIP_PARLAYS",
                    "NBA_DISPATCHED", "NBA_PARLAY_FORCE",
                    "BALLDONTLIE_API_KEY", "TELEGRAM_BOT_TOKEN", "ODDS_API_KEY",
                    "TELEGRAM_CHANNEL_ID"):
            self._env[key] = os.environ.get(key)
        os.environ["NBA_STATE_DIR"] = self.tmp
        os.environ["NBA_LOG_PATH"] = os.path.join(self.tmp, "watcher.log")
        os.environ["NBA_SLOT"] = "manual"
        os.environ["NBA_SKIP_BOX_SCORES"] = "1"
        os.environ["NBA_SKIP_PARLAYS"] = "1"
        os.environ.pop("NBA_DISPATCHED", None)
        os.environ.pop("NBA_PARLAY_FORCE", None)
        os.environ.pop("NBA_MAX_POLLS", None)
        os.environ.pop("NBA_MAX_RUNTIME_S", None)
        watcher.DRY_RUN = False
        watcher.ALLOW_FALLBACK_LIVE_PICKS = False
        watcher._LOGGED_ONCE.clear()

    def tearDown(self):
        for key, val in self._env.items():
            if val is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = val
        watcher.DRY_RUN = False
        watcher.ALLOW_FALLBACK_LIVE_PICKS = False
        watcher._LOGGED_ONCE.clear()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _args(self, **kw):
        base = dict(dry_run=False, check=False, simulate=False, slate_preview=False)
        base.update(kw)
        return type("A", (), base)

    def test_redact_strips_odds_key_and_bot_token(self):
        dirty = ("GET https://api.the-odds-api.com/v4/sports/basketball_nba/odds"
                 "?apiKey=SUPERSECRET&regions=us "
                 "https://api.telegram.org/bot123456:ABC-DEF_xyz/sendMessage "
                 "Authorization: Bearer hide-me")
        clean = watcher.redact(dirty)
        self.assertNotIn("SUPERSECRET", clean)
        self.assertNotIn("ABC-DEF", clean)
        self.assertNotIn("hide-me", clean)
        self.assertIn("apiKey=REDACTED", clean)
        self.assertIn("/botREDACTED", clean)

    def test_slot_hour_follows_eastern_time_across_dst(self):
        # 16:05 UTC is noon EDT and 11:05 AM EST. Only the noon hour may run the slate.
        july = datetime(2026, 7, 15, 16, 5, tzinfo=timezone.utc).astimezone(watcher.ET)
        january = datetime(2026, 1, 15, 16, 5, tzinfo=timezone.utc).astimezone(watcher.ET)
        self.assertEqual(july.hour, 12)
        self.assertEqual(july.utcoffset(), timedelta(hours=-4))
        self.assertTrue(watcher.slot_hour_ok("slate", july))
        self.assertEqual(january.hour, 11)
        self.assertEqual(january.utcoffset(), timedelta(hours=-5))
        self.assertFalse(watcher.slot_hour_ok("slate", january))

        jan_noon = datetime(2026, 1, 15, 17, 5, tzinfo=timezone.utc).astimezone(watcher.ET)
        self.assertEqual(jan_noon.hour, 12)
        self.assertTrue(watcher.slot_hour_ok("slate", jan_noon))
        # The other offset during EST is 1:05 PM, which must no-op.
        jan_wrong = datetime(2026, 1, 15, 18, 5, tzinfo=timezone.utc).astimezone(watcher.ET)
        self.assertEqual(jan_wrong.hour, 13)
        self.assertFalse(watcher.slot_hour_ok("slate", jan_wrong))

    def test_evening_and_late_grace_rejects_the_other_offset(self):
        # 5:45 PM is the evening slot. 6:20 PM still counts (backup / late cron).
        # 6:45 PM is where the other DST offset lands, and it must no-op.
        evening = datetime(2026, 11, 18, 17, 45, tzinfo=watcher.ET)
        self.assertTrue(watcher.slot_hour_ok("evening", evening))
        self.assertTrue(watcher.slot_hour_ok("evening", evening.replace(minute=40)))
        self.assertFalse(watcher.slot_hour_ok("evening", evening.replace(minute=20)))
        self.assertTrue(watcher.slot_hour_ok("evening", evening.replace(hour=18, minute=20)))
        self.assertFalse(watcher.slot_hour_ok("evening", evening.replace(hour=18, minute=45)))
        self.assertFalse(watcher.slot_hour_ok("evening", evening.replace(hour=16, minute=45)))

        late = datetime(2026, 11, 18, 23, 20, tzinfo=watcher.ET)
        self.assertTrue(watcher.slot_hour_ok("late", late))
        after_midnight = datetime(2026, 11, 19, 0, 10, tzinfo=watcher.ET)
        self.assertTrue(watcher.slot_hour_ok("late", after_midnight))
        # Other DST offset of the 11:20 PM cron lands at 12:20 AM.
        self.assertFalse(watcher.slot_hour_ok("late", after_midnight.replace(minute=20)))
        self.assertTrue(watcher.slot_hour_ok("manual", evening.replace(hour=3)))
        self.assertFalse(watcher.slot_hour_ok("unknown", evening))
        early = datetime(2026, 7, 15, 11, 8, tzinfo=watcher.ET)
        self.assertTrue(watcher.slot_hour_ok("parlay-early", early))
        self.assertFalse(watcher.slot_hour_ok("parlay-early", early.replace(hour=10, minute=8)))
        self.assertFalse(watcher.slot_hour_ok("parlay-early", early.replace(hour=12, minute=8)))
        final = datetime(2026, 1, 15, 15, 30, tzinfo=watcher.ET)
        self.assertTrue(watcher.slot_hour_ok("parlay-final", final))
        self.assertFalse(watcher.slot_hour_ok("parlay-final", final.replace(hour=16, minute=30)))
        os.environ["NBA_PARLAY_FORCE"] = "1"
        try:
            self.assertTrue(watcher.slot_hour_ok("parlay-final", early))
        finally:
            os.environ.pop("NBA_PARLAY_FORCE", None)
        # A dispatched run may be ~45 minutes late. The cron window stays tighter.
        late_early = datetime(2026, 7, 15, 11, 50, tzinfo=watcher.ET)
        self.assertFalse(watcher.slot_hour_ok("parlay-early", late_early))
        self.assertTrue(watcher.slot_hour_ok("slate", datetime(2026, 7, 15, 12, 55, tzinfo=watcher.ET)))
        os.environ["NBA_DISPATCHED"] = "1"
        try:
            self.assertTrue(watcher.slot_hour_ok("parlay-early", late_early))
            self.assertFalse(watcher.slot_hour_ok("parlay-early", datetime(2026, 7, 15, 12, 8, tzinfo=watcher.ET)))
            self.assertTrue(watcher.slot_hour_ok("slate", datetime(2026, 7, 15, 12, 50, tzinfo=watcher.ET)))
            self.assertFalse(watcher.slot_hour_ok("slate", datetime(2026, 7, 15, 12, 55, tzinfo=watcher.ET)))
            self.assertFalse(watcher.slot_hour_ok("slate", datetime(2026, 7, 15, 13, 0, tzinfo=watcher.ET)))
            self.assertTrue(watcher.slot_hour_ok("parlay-final", datetime(2026, 7, 15, 16, 12, tzinfo=watcher.ET)))
            self.assertFalse(watcher.slot_hour_ok("parlay-final", datetime(2026, 7, 15, 17, 0, tzinfo=watcher.ET)))
            self.assertTrue(watcher.slot_hour_ok("evening", datetime(2026, 7, 15, 17, 30, tzinfo=watcher.ET)))
            self.assertFalse(watcher.slot_hour_ok("evening", datetime(2026, 7, 15, 18, 45, tzinfo=watcher.ET)))
            self.assertTrue(watcher.slot_hour_ok("late", datetime(2026, 7, 16, 0, 5, tzinfo=watcher.ET)))
            self.assertFalse(watcher.slot_hour_ok("late", datetime(2026, 7, 16, 0, 20, tzinfo=watcher.ET)))
            self.assertTrue(watcher.handoff_due("evening", datetime(2026, 7, 15, 23, 30, tzinfo=watcher.ET)))
        finally:
            os.environ.pop("NBA_DISPATCHED", None)

    def test_dispatched_slate_and_final_stop_after_tip(self):
        now = datetime(2026, 11, 20, 12, 40, tzinfo=watcher.ET)
        waiting = {"state": "scheduled", "tip": "2026-11-21T00:00:00Z"}
        started = {"state": "scheduled", "tip": "2026-11-20T17:00:00Z"}
        self.assertFalse(watcher.games_have_tipped([waiting], now))
        self.assertTrue(watcher.games_have_tipped([started], now))
        self.assertTrue(watcher.games_have_tipped([{"state": "in_progress", "tip": "2026-11-21T00:00:00Z"}], now))
        os.environ["NBA_DISPATCHED"] = "1"
        try:
            self.assertTrue(watcher.dispatched_pre_tip_blocked("slate", [started], now))
            self.assertTrue(watcher.dispatched_pre_tip_blocked("parlay-final", [started], now))
            self.assertFalse(watcher.dispatched_pre_tip_blocked("slate", [waiting], now))
            self.assertFalse(watcher.dispatched_pre_tip_blocked("evening", [started], now))
        finally:
            os.environ.pop("NBA_DISPATCHED", None)
        self.assertFalse(watcher.dispatched_pre_tip_blocked("slate", [started], now))

    def test_posted_cards_are_not_posted_again(self):
        os.environ["NBA_SKIP_RECORD_FETCH"] = "1"
        st = {"slate": "2026-11-20", "early_board_posted": True, "final_board_posted": True,
              "slate_posted": True, "pregame": {}, "games": {}}
        buf = io.StringIO()
        with redirect_stdout(buf):
            watcher.post_parlay_board("early", st, date(2026, 11, 20), "", "", "")
            watcher.post_parlay_board("final", st, date(2026, 11, 20), "", "", "")
            watcher.dell_post_slate(st, [{"id": "1", "away": "A", "home": "B"}], date(2026, 11, 20), "", "")
        text = buf.getvalue()
        self.assertIn("early board already posted", text)
        self.assertIn("final board already posted", text)
        self.assertIn("slate already posted", text)
        self.assertNotIn("DRY RUN", text)

    def test_workflow_names_dispatch_slots(self):
        text = (ROOT / ".github" / "workflows" / "nba-totals.yml").read_text()
        for name in ("auto", "early_board", "slate", "final_board", "evening", "late"):
            self.assertIn(f"- {name}", text)
        self.assertIn('slot=parlay-early', text)
        self.assertIn('slot=parlay-final', text)
        self.assertIn("dispatched=1", text)

    def test_wrong_hour_exits_before_any_api_call(self):
        os.environ["NBA_SLOT"] = "slate"
        os.environ.pop("BALLDONTLIE_API_KEY", None)

        def fail_clock():
            return datetime(2026, 1, 15, 11, 5, tzinfo=watcher.ET)

        watcher.now_et = fail_clock
        called = {"n": 0}

        def boom(*_a, **_k):
            called["n"] += 1
            raise AssertionError("network")

        orig = watcher.http_get
        watcher.http_get = boom
        try:
            buf = io.StringIO()
            with redirect_stdout(buf):
                watcher.run(self._args())
        finally:
            watcher.http_get = orig
            watcher.now_et = _real_now
        self.assertEqual(called["n"], 0)
        self.assertIn("no-op", buf.getvalue())
        self.assertNotIn("apiKey", buf.getvalue())

    def test_pregame_reuse_logs_once(self):
        st = {"slate": "2026-11-18", "pregame": {"knicks@raptors": 226.5},
              "pregame_done": True, "slate_posted": True, "odds_calls": 1,
              "credits_remaining": 100, "games": {}}
        buf = io.StringIO()
        with redirect_stdout(buf):
            for _ in range(5):
                watcher.reuben_pregame(st, "SHOULD-NOT-BE-USED", [])
        text = buf.getvalue()
        self.assertEqual(text.count("reusing saved pregame totals"), 1)
        self.assertIn("for 1 games", text)
        self.assertNotIn("SHOULD-NOT-BE-USED", text)
        self.assertEqual(st["odds_calls"], 1)

    def test_quota_guards_do_not_call_odds(self):
        def fail_http(*_a, **_k):
            raise AssertionError("Odds API was called")

        orig = watcher.http_get
        watcher.http_get = fail_http
        try:
            capped = {"odds_calls": watcher.MAX_ODDS_CALLS_PER_NIGHT, "credits_remaining": 500}
            buf = io.StringIO()
            with redirect_stdout(buf):
                self.assertIsNone(watcher.reuben_fetch(capped, "SECRET", "live"))
            self.assertIn("nightly cap", buf.getvalue())
            self.assertNotIn("SECRET", buf.getvalue())
            self.assertEqual(capped["odds_calls"], watcher.MAX_ODDS_CALLS_PER_NIGHT)

            poor = {"odds_calls": 3, "credits_remaining": watcher.MIN_CREDITS - 1}
            buf = io.StringIO()
            with redirect_stdout(buf):
                self.assertIsNone(watcher.reuben_fetch(poor, "SECRET", "live"))
            self.assertEqual(poor["odds_calls"], 3)
            self.assertIn("credits left", buf.getvalue())

            # Exactly 25 credits is still enough to call.
            ok = {"odds_calls": 0, "credits_remaining": watcher.MIN_CREDITS, "slate": "2026-11-18"}
        finally:
            watcher.http_get = orig

        captured = {}

        class Resp:
            headers = {"x-requests-remaining": "25", "x-requests-used": "1"}

            def read(self):
                return b"[]"

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

        def fake_urlopen(req, timeout=20):
            captured["url"] = req.full_url
            return Resp()

        orig_open = watcher.urllib.request.urlopen
        watcher.urllib.request.urlopen = fake_urlopen
        try:
            buf = io.StringIO()
            with redirect_stdout(buf):
                lines = watcher.reuben_fetch(ok, "SUPERSECRET", "pregame snapshot")
        finally:
            watcher.urllib.request.urlopen = orig_open
        self.assertEqual(lines, {})
        self.assertIn("apiKey=SUPERSECRET", captured["url"])
        self.assertIn("markets=totals%2Cspreads", captured["url"])
        self.assertEqual(ok["credits_by_feature"]["pregame"], 2)
        self.assertNotIn("SUPERSECRET", buf.getvalue())
        log_text = Path(os.environ["NBA_LOG_PATH"]).read_text()
        self.assertNotIn("SUPERSECRET", log_text)
        self.assertEqual(ok["odds_calls"], 1)
        self.assertEqual(ok["credits_remaining"], 25)

    def test_nightly_odds_cap_is_24(self):
        self.assertEqual(watcher.MAX_ODDS_CALLS_PER_NIGHT, 24)
        self.assertEqual(watcher.MIN_CREDITS, 25)
        # Props still use this same nightly call counter, with their own floors.
        self.assertEqual(parlays.PLAN_CREDITS, 500)
        self.assertEqual(parlays.PROP_MIN_REMAINING, 60)
        self.assertEqual(parlays.LIVE_RESERVE_PER_NIGHT, 9)
        self.assertEqual(parlays.PROP_PAUSE_THROUGH, date(2026, 12, 31))

    def test_prop_fetch_paused_through_december_spends_nothing(self):
        def boom(*_a, **_k):
            raise AssertionError("Odds API was called for props")

        orig = watcher.http_get
        watcher.http_get = boom
        watcher.DRY_RUN = False
        chosen = [
            {"event_id": "evt-a", "key": "knicks@celtics", "away": "Knicks", "home": "Celtics"},
            {"event_id": "evt-b", "key": "heat@nets", "away": "Heat", "home": "Nets"},
        ]
        try:
            for day in (date(2026, 12, 18), date(2026, 12, 31)):
                watcher._LOGGED_ONCE.clear()
                st = {
                    "slate": day.isoformat(), "odds_calls": 2, "credits_remaining": 194,
                    "credits_used_month": 306, "pregame_done": True, "games": {},
                    "credits_by_feature": {"pregame": 2},
                }
                buf = io.StringIO()
                with redirect_stdout(buf):
                    quotes = watcher.reuben_props(st, "SECRET", chosen, day=day)
                text = buf.getvalue()
                self.assertEqual(quotes, {})
                self.assertEqual(st["odds_calls"], 2)
                self.assertEqual(int((st.get("credits_by_feature") or {}).get("props") or 0), 0)
                self.assertEqual(st.get("credits_remaining"), 194)
                self.assertTrue(st.get("props_done"))
                self.assertIn("prop check paused through 2026-12-31", text)
                self.assertIn("0 Odds API credits", text)
                self.assertNotIn("SECRET", text)
        finally:
            watcher.http_get = orig
            watcher.DRY_RUN = False

    def test_prop_fetch_resumes_on_january_first_under_budget_rules(self):
        calls = []

        def fake_http(url, headers=None, timeout=20):
            calls.append(url)
            return {"bookmakers": [{"key": "fanduel", "markets": []}]}, {
                "x-requests-remaining": "188", "x-requests-used": "312", "x-requests-last": "3",
            }

        orig = watcher.http_get
        watcher.http_get = fake_http
        watcher.DRY_RUN = False
        chosen = [
            {"event_id": "evt-a", "key": "knicks@celtics"},
            {"event_id": "evt-b", "key": "heat@nets"},
        ]
        st = {
            "slate": "2027-01-01", "odds_calls": 1, "credits_remaining": 400,
            "credits_used_month": 10, "pregame_done": True, "games": {},
            "credits_by_feature": {"pregame": 2},
        }
        try:
            buf = io.StringIO()
            with redirect_stdout(buf):
                quotes = watcher.reuben_props(st, "SECRET", chosen, day=date(2027, 1, 1))
            text = buf.getvalue()
        finally:
            watcher.http_get = orig
        self.assertEqual(len(calls), 2)
        self.assertEqual(st["odds_calls"], 3)
        self.assertEqual(st["credits_by_feature"]["props"], 6)
        self.assertTrue(st.get("props_done"))
        self.assertEqual(set(quotes), {"evt-a", "knicks@celtics", "evt-b", "heat@nets"})
        self.assertNotIn("paused", text)
        self.assertNotIn("SECRET", text)
        for url in calls:
            self.assertIn("/events/", url)
            self.assertIn("player_points", url)

        poor = {
            "slate": "2027-01-01", "odds_calls": 1, "credits_remaining": 59,
            "credits_used_month": 441, "pregame_done": True, "games": {},
        }

        def boom(*_a, **_k):
            raise AssertionError("Odds API was called under the prop floor")

        watcher.http_get = boom
        try:
            buf = io.StringIO()
            with redirect_stdout(buf):
                skipped = watcher.reuben_props(poor, "SECRET", chosen, day=date(2027, 1, 1))
        finally:
            watcher.http_get = orig
        self.assertEqual(skipped, {})
        self.assertEqual(poor["odds_calls"], 1)
        self.assertIn("prop check skipped", buf.getvalue())
        self.assertNotIn("SECRET", buf.getvalue())

    def test_slate_date_keeps_the_pause_until_the_january_slate(self):
        late = datetime(2027, 1, 1, 2, 0, tzinfo=watcher.ET)
        self.assertEqual(watcher.slate_date(late), date(2026, 12, 31))
        self.assertTrue(parlays.props_paused(watcher.slate_date(late)))
        resume = datetime(2027, 1, 1, 15, 30, tzinfo=watcher.ET)
        self.assertEqual(watcher.slate_date(resume), date(2027, 1, 1))
        self.assertFalse(parlays.props_paused(watcher.slate_date(resume)))

    def test_december_boards_post_without_prop_quotes_or_back_office_text(self):
        os.environ.pop("NBA_SKIP_PARLAYS", None)
        os.environ["NBA_SKIP_RECORD_FETCH"] = "1"
        posts = []

        def spy(text, _token, _channel):
            posts.append(text)
            return True

        built = [{
            "legs": [{
                "kind": "player", "label": "Jalen Brunson 20+ points",
                "probability": 0.9, "recent": "9/10", "season": "18/20", "price": None,
            }],
            "combined_probability": 0.9, "same_game": False, "combined_price": None,
        }]

        def fake_build(sd, pregame, board="early", prop_quotes=None, fetch=None, skip_keys=None):
            self.assertFalse(prop_quotes)
            return [dict(row, board=board, slate=sd.isoformat()) for row in built]

        def boom(*_a, **_k):
            raise AssertionError("Odds API was called")

        origs = (watcher.dell_post, parlays.build_for_slate, watcher.http_get, watcher.reuben_pregame)
        watcher.dell_post = spy
        parlays.build_for_slate = fake_build
        watcher.http_get = boom
        watcher.reuben_pregame = lambda *_a, **_k: None
        watcher.DRY_RUN = False
        st = {
            "slate": "2026-12-18", "pregame": {"knicks@celtics": 220.5}, "pregame_done": True,
            "pregame_meta": {
                "knicks@celtics": {
                    "key": "knicks@celtics", "spread": 3, "total": 220.5,
                    "event_id": "evt-a", "away": "New York Knicks", "home": "Boston Celtics",
                },
            },
            "odds_calls": 1, "credits_remaining": 194, "credits_used_month": 306, "games": {},
        }
        try:
            buf = io.StringIO()
            with redirect_stdout(buf):
                watcher.post_parlay_board("early", st, date(2026, 12, 18), "token", "@c", "")
                watcher.post_parlay_board("final", st, date(2026, 12, 18), "token", "@c", "SECRET")
            log_text = buf.getvalue()
        finally:
            (watcher.dell_post, parlays.build_for_slate, watcher.http_get,
             watcher.reuben_pregame) = origs
        self.assertEqual(len(posts), 2)
        self.assertIn("EARLY BOARD", posts[0])
        self.assertIn("FINAL BOARD", posts[1])
        self.assertIn("Jalen Brunson 20+ points", posts[0])
        self.assertIn("Jalen Brunson 20+ points", posts[1])
        banned = (
            "paused", "pause", "credit", "odds api", "back-office", "back office",
            "prop check", "0 odds", "uncalibrated",
        )
        for text in posts:
            lowered = text.lower()
            for phrase in banned:
                self.assertNotIn(phrase, lowered, phrase)
        self.assertIn("prop check paused through 2026-12-31", log_text)
        self.assertIn("posted early board", log_text)
        self.assertIn("posted final board", log_text)
        self.assertNotIn("SECRET", log_text)
        self.assertEqual(st["odds_calls"], 1)

    def test_odds_http_error_does_not_log_url(self):
        def fake_urlopen(req, timeout=20):
            raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", None, None)

        st = {"odds_calls": 0, "credits_remaining": 100, "slate": "2026-11-18"}
        orig = watcher.urllib.request.urlopen
        watcher.urllib.request.urlopen = fake_urlopen
        try:
            buf = io.StringIO()
            with redirect_stdout(buf):
                self.assertIsNone(watcher.reuben_fetch(st, "SUPERSECRET", "pregame snapshot"))
        finally:
            watcher.urllib.request.urlopen = orig
        self.assertNotIn("SUPERSECRET", buf.getvalue())
        self.assertNotIn("api.the-odds-api.com", buf.getvalue())
        self.assertIn("HTTP 401", buf.getvalue())
        self.assertEqual(st["odds_calls"], 1)

    def test_trigger_window_and_frank_rules(self):
        # Alert window is Q4 with 8:00 through 5:00 left. Q3 is logged, not alerted.
        q3 = watcher.scout(_raw(
            1, "New York Knicks", "Toronto Raptors", 110, 104, 3, "6:42",
            "in_progress", KNICKS_TIP, "3rd Qtr"))
        self.assertFalse(q3["in_window"])
        inside = watcher.scout(_raw(
            1, "New York Knicks", "Toronto Raptors", 110, 104, 4, "6:30",
            "in_progress", KNICKS_TIP, "4th Qtr"))
        self.assertTrue(inside["in_window"])
        self.assertTrue(watcher.scout(_raw(
            1, "New York Knicks", "Toronto Raptors", 110, 104, 4, "8:00",
            "in_progress", KNICKS_TIP, "4th Qtr"))["in_window"])
        self.assertTrue(watcher.scout(_raw(
            1, "New York Knicks", "Toronto Raptors", 110, 104, 4, "5:00",
            "in_progress", KNICKS_TIP, "4th Qtr"))["in_window"])
        self.assertFalse(watcher.scout(_raw(
            1, "New York Knicks", "Toronto Raptors", 110, 104, 4, "9:30",
            "in_progress", KNICKS_TIP, "4th Qtr"))["in_window"])
        self.assertFalse(watcher.scout(_raw(
            1, "New York Knicks", "Toronto Raptors", 110, 104, 4, "4:00",
            "in_progress", KNICKS_TIP, "4th Qtr"))["in_window"])
        for clock, name in (("8:00", "q4_8:00"), ("6:30", "q4_6:30"), ("5:00", "q4_5:00"), ("2:00", "q4_2:00")):
            sample = watcher.scout(_raw(
                9, "Boston Celtics", "Miami Heat", 100, 98, 4, clock,
                "in_progress", KNICKS_TIP, "4th Qtr"))
            self.assertEqual([n for n, _ in watcher.checkpoint_names(sample, {})], [name])
        self.assertEqual(watcher.checkpoint_names(watcher.scout(_raw(
            9, "Boston Celtics", "Miami Heat", 90, 88, 4, "9:30",
            "in_progress", KNICKS_TIP, "4th Qtr")), {}), [])
        half = watcher.scout(_raw(
            9, "Boston Celtics", "Miami Heat", 55, 52, 2, "Halftime",
            "in_progress", KNICKS_TIP, "Halftime"))
        self.assertEqual([n for n, _ in watcher.checkpoint_names(half, {})], ["halftime"])
        end_q3 = watcher.scout(_raw(
            9, "Boston Celtics", "Miami Heat", 80, 78, 3, "0:00",
            "in_progress", KNICKS_TIP, "End of 3rd"))
        self.assertEqual([n for n, _ in watcher.checkpoint_names(end_q3, {})], ["end_q3"])

        res = watcher.yen_and_frank(inside, {"total": 229.5, "over": -110, "under": -110})
        self.assertGreaterEqual(abs(res["edge"]), watcher.MIN_EDGE)
        self.assertEqual(res["verdict"], "PASS / FALLBACK MODEL")
        self.assertIsNone(res["tier"])
        self.assertEqual(res["model"], "pace_fallback")
        self.assertEqual(res["calibration"], "UNCALIBRATED")
        self.assertEqual(res["settlement"], "full_game_including_ot")
        posted = _attach_box(dict(inside))
        play = watcher.yen_and_frank(posted, {"total": 229.5, "over": -110, "under": -110}, 226.5)
        self.assertEqual(play["model"], "possession_estimate")
        self.assertEqual(play["verdict"], "OVER")
        self.assertEqual(play["tier"], "play")
        card = watcher.dell_format(posted, {"total": 229.5, "over": -110, "under": -110}, play, 226.5)
        self.assertIn("FINAL CALL: <b>OVER 229.5</b>", card)
        self.assertIn("Total <b>229.5</b>", card)
        self.assertIn("Projected Total: <b>", card)
        self.assertIn("New York Knicks @ Toronto Raptors", card)
        self.assertIn("opened 226.5", card)
        self.assertNotIn("UNCALIBRATED", card)
        self.assertNotIn("Frank's Inside Note", card)
        self.assertNotIn("pace fallback", card)
        self.assertNotIn("possession estimate", card)
        self.assertNotIn("FALLBACK MODEL", card)

        close_under = _attach_box(watcher.scout(_raw(
            2, "Detroit Pistons", "San Antonio Spurs", 90, 94, 4, "6:00",
            "in_progress", "2026-11-18T01:00:00Z", "4th Qtr")))
        res = watcher.yen_and_frank(close_under, {"total": 230.5, "over": -112, "under": -108})
        self.assertLess(res["edge"], 0)
        self.assertEqual(res["verdict"], "PASS / NO PLAY")
        self.assertIn("close-game fouling", res["reason"])

        blowout = _attach_box(watcher.scout(_raw(
            3, "Utah Jazz", "LA Clippers", 70, 100, 4, "6:00",
            "in_progress", "2026-11-18T03:30:00Z", "4th Qtr")))
        self.assertGreaterEqual(blowout["margin"], watcher.BLOWOUT_MARGIN)
        res = watcher.yen_and_frank(blowout, {"total": 220.5, "over": -105, "under": -115})
        self.assertEqual(res["verdict"], "UNDER")
        self.assertTrue(res["blowout"])
        # Same spot with a total low enough that the side would be OVER: Frank passes.
        forced = watcher.yen_and_frank(blowout, {"total": 180.5, "over": -105, "under": -115})
        self.assertGreater(forced["edge"], 0)
        self.assertEqual(forced["verdict"], "PASS / NO PLAY")
        self.assertIn("blowout contradicts OVER", forced["reason"])

        def _edge_line(game, edge):
            base = watcher.yen_and_frank(game, {"total": 0, "over": -110, "under": -110})
            return {"total": base["proj"] - edge, "over": -110, "under": -110}

        margin21 = _attach_box(watcher.scout(_raw(
            8, "Boston Celtics", "Miami Heat", 80, 101, 4, "6:30",
            "in_progress", KNICKS_TIP, "4th Qtr")))
        self.assertEqual(margin21["margin"], 21)
        played = watcher.yen_and_frank(margin21, _edge_line(margin21, 4.0))
        self.assertEqual(played["tier"], "play")
        self.assertEqual(played["verdict"], "OVER")
        margin22 = _attach_box(watcher.scout(_raw(
            8, "Boston Celtics", "Miami Heat", 80, 102, 4, "6:30",
            "in_progress", KNICKS_TIP, "4th Qtr")))
        vetoed = watcher.yen_and_frank(margin22, _edge_line(margin22, 4.0))
        self.assertEqual(vetoed["verdict"], "PASS / NO PLAY")
        self.assertIn("blowout contradicts OVER", vetoed["reason"])

        lean = watcher.yen_and_frank(posted, _edge_line(posted, 3.2))
        self.assertEqual(lean["model"], "possession_estimate")
        self.assertEqual(lean["tier"], "lean")
        self.assertIn("⚠️ LEAN: <b>OVER", watcher.dell_format(posted, {"total": lean["proj"] - 3.2, "over": -110, "under": -110}, lean))
        soft = watcher.yen_and_frank(posted, _edge_line(posted, 2.9))
        self.assertIsNone(soft["tier"])
        self.assertEqual(soft["verdict"], "PASS / NO PLAY")

        late_q3 = _attach_box(watcher.scout(_raw(
            8, "Boston Celtics", "Miami Heat", 90, 88, 3, "1:30",
            "in_progress", KNICKS_TIP, "3rd Qtr")))
        self.assertTrue(late_q3["in_q3_late"])
        self.assertFalse(late_q3["in_window"])
        self.assertEqual([n for n, _ in watcher.checkpoint_names(watcher.scout(_raw(
            8, "Boston Celtics", "Miami Heat", 90, 88, 3, "2:00",
            "in_progress", KNICKS_TIP, "3rd Qtr")), {})], ["q3_2:00"])
        q3_lean = watcher.yen_and_frank(late_q3, _edge_line(late_q3, 4.6))
        self.assertEqual(q3_lean["tier"], "lean")
        q3_play = watcher.yen_and_frank(late_q3, _edge_line(late_q3, 5.2))
        self.assertEqual(q3_play["tier"], "play")
        q3_pass = watcher.yen_and_frank(late_q3, _edge_line(late_q3, 4.2))
        self.assertEqual(q3_pass["verdict"], "PASS / NO PLAY")

    def test_dry_run_posts_once_and_mocks_odds(self):
        """End-to-end dry run: scripted scoreboard, mocked Odds API, no Telegram."""
        scheduled = watcher.scout(_raw(
            11, "New York Knicks", "Toronto Raptors", 0, 0, 0, None,
            "scheduled", "2026-11-19T02:00:00Z"))  # still ahead of the frozen 8:00 PM ET clock
        live = watcher.scout(_raw(
            11, "New York Knicks", "Toronto Raptors", 110, 104, 4, "6:30",
            "in_progress", KNICKS_TIP, "4th Qtr",
        ))
        live["box"] = {
            "away": {"fga": 78, "fta": 22, "oreb": 10, "tov": 12, "pts": 110},
            "home": {"fga": 76, "fta": 20, "oreb": 9, "tov": 11, "pts": 104},
        }
        cold = watcher.scout(_raw(
            11, "New York Knicks", "Toronto Raptors", 110, 104, 4, "1:00",
            "in_progress", KNICKS_TIP, "4th Qtr"))
        final = watcher.scout(_raw(
            11, "New York Knicks", "Toronto Raptors", 110, 108, 4, "Final",
            "final", KNICKS_TIP, "Final"))
        # Hot Q4 sample posts the OVER. The cold 1:00 sample is outside the alert
        # window, so it must not spend another Odds API call, and it should buy out.
        polls = iter([[scheduled], [live], [cold], [final]])

        def fake_poll(_key, _sd):
            return next(polls)

        odds_calls = {"n": 0}
        urls = []

        def fake_fetch(st, odds_key, why):
            self.assertNotEqual(odds_key, "")
            odds_calls["n"] += 1
            st["odds_calls"] = st.get("odds_calls", 0) + 1
            st["credits_remaining"] = 400
            watcher.save_state(st)
            if why.startswith("pregame"):
                return {watcher.game_key(scheduled["away"], scheduled["home"]):
                        {"total": 226.5, "over": -110, "under": -110}}
            return {watcher.game_key(live["away"], live["home"]):
                    {"total": 229.5, "over": -110, "under": -110}}

        def forbidden_urlopen(req, timeout=20):
            urls.append(getattr(req, "full_url", str(req)))
            raise AssertionError(f"unexpected network: {getattr(req, 'full_url', req)}")

        fixed = datetime(2026, 11, 18, 20, 0, tzinfo=watcher.ET)
        origs = (watcher.rusty_poll, watcher.reuben_fetch, watcher.urllib.request.urlopen,
                 watcher.now_et, watcher.time.sleep)
        watcher.rusty_poll = fake_poll
        watcher.reuben_fetch = fake_fetch
        watcher.urllib.request.urlopen = forbidden_urlopen
        watcher.now_et = lambda: fixed
        watcher.time.sleep = lambda _s: None
        watcher.DRY_RUN = True
        os.environ["BALLDONTLIE_API_KEY"] = "test-bdl"
        os.environ["ODDS_API_KEY"] = "test-odds"
        os.environ["TELEGRAM_CHANNEL_ID"] = "@test-channel"
        os.environ.pop("TELEGRAM_BOT_TOKEN", None)
        try:
            buf = io.StringIO()
            with redirect_stdout(buf):
                watcher.run(self._args(dry_run=True))
            text = buf.getvalue()
        finally:
            (watcher.rusty_poll, watcher.reuben_fetch, watcher.urllib.request.urlopen,
             watcher.now_et, watcher.time.sleep) = origs

        self.assertEqual(urls, [])
        self.assertEqual(odds_calls["n"], 2)  # one pregame, one live
        self.assertEqual(text.count("reusing saved pregame totals"), 1)
        self.assertEqual(text.count("DRY RUN, would post"), 3)  # slate + one pick + one buyout
        self.assertEqual(text.count("FINAL CALL:"), 1)
        self.assertIn("FINAL CALL: <b>OVER 229.5</b>", text)
        self.assertIn("possession_estimate", text)
        self.assertIn("checkpoint q4_6:30", text)
        self.assertIn("TAKE THE BUYOUT", text)
        self.assertIn("Original call: <b>OVER 229.5</b>", text)
        self.assertIn("Tonight's NBA Slate", text)
        self.assertNotIn("api.telegram.org", text)
        state = json.loads(Path(self.tmp, "state-2026-11-18-dryrun.json").read_text())
        self.assertTrue(state["slate_posted"])
        self.assertTrue(state["pregame_done"])
        self.assertEqual(state["pregame"]["knicks@raptors"], 226.5)
        self.assertEqual(state["odds_calls"], 2)
        self.assertTrue(state["games"]["11"]["posted"])
        self.assertTrue(state["games"]["11"]["buyout_posted"])
        self.assertEqual(state["games"]["11"]["evals"], 1)
        # The pregame credit is recorded on the live file; the posted flags are not.
        live = json.loads(Path(self.tmp, "state-2026-11-18.json").read_text())
        self.assertEqual(live["pregame"]["knicks@raptors"], 226.5)
        self.assertTrue(live["pregame_done"])
        self.assertEqual(live["odds_calls"], 2)
        self.assertFalse(live["slate_posted"])
        self.assertEqual(live["games"], {})
        # The live run later that night reuses the snapshot and does not call Odds.
        watcher.DRY_RUN = False
        watcher._LOGGED_ONCE.clear()
        live_st = watcher.load_state(datetime.fromisoformat("2026-11-18").date())
        self.assertTrue(live_st["pregame_done"])
        again = io.StringIO()
        with redirect_stdout(again):
            watcher.reuben_pregame(live_st, "SUPERSECRET", [])
        self.assertIn("reusing saved pregame totals", again.getvalue())
        self.assertNotIn("SUPERSECRET", again.getvalue())
        self.assertEqual(live_st["odds_calls"], 2)

    def test_second_eval_and_cap(self):
        g = _attach_box(watcher.scout(_raw(
            7, "Boston Celtics", "Miami Heat", 80, 90, 3, "5:00",
            "in_progress", KNICKS_TIP, "3rd Qtr")))
        # Line sits on the projection so the edge is ~0 and Frank passes (no post).
        # A second eval is allowed after the gap, and a third is not.
        proj = watcher.yen_and_frank(g, {"total": 0, "over": -110, "under": -110})["proj"]
        line = {"total": proj, "over": -110, "under": -110}
        st = {"slate": "2026-11-18", "pregame": {}, "pregame_done": True,
              "slate_posted": True, "odds_calls": 1, "credits_remaining": 80, "games": {}}
        watcher.DRY_RUN = True
        buf = io.StringIO()
        with redirect_stdout(buf):
            watcher.evaluate(g, line, st, "", "")
        self.assertEqual(st["games"]["7"]["evals"], 1)
        self.assertNotIn("posted", st["games"]["7"])
        self.assertFalse(watcher.due_for_eval(st["games"]["7"], time_now := __import__("time").time()))
        self.assertTrue(watcher.due_for_eval(st["games"]["7"], time_now + watcher.REEVAL_GAP_S))
        with redirect_stdout(io.StringIO()):
            watcher.evaluate(g, line, st, "", "")
        self.assertEqual(st["games"]["7"]["evals"], 2)
        self.assertFalse(watcher.due_for_eval(st["games"]["7"], __import__("time").time() + 10 * watcher.REEVAL_GAP_S))

    def test_pace_fallback_is_not_posted_and_does_not_spend_an_eval(self):
        """Q4 and late Q3: only possession_estimate may post. Fallback stays due."""
        def edge_line(game, edge):
            base = watcher.yen_and_frank(game, {"total": 0, "over": -110, "under": -110})
            return {"total": base["proj"] - edge, "over": -110, "under": -110}

        q4 = watcher.scout(_raw(
            1, "New York Knicks", "Toronto Raptors", 110, 104, 4, "6:30",
            "in_progress", KNICKS_TIP, "4th Qtr"))
        self.assertTrue(q4["in_window"])
        self.assertIsNone(q4.get("box"))
        natural = {"total": 229.5, "over": -110, "under": -110}
        blocked = watcher.yen_and_frank(q4, natural)
        self.assertEqual(blocked["model"], "pace_fallback")
        self.assertGreaterEqual(abs(blocked["edge"]), watcher.MIN_EDGE)
        self.assertEqual(blocked["verdict"], "PASS / FALLBACK MODEL")
        self.assertIsNone(blocked["tier"])
        self.assertIn("pace_fallback is not posted live", blocked["reason"])
        for edge, label in ((3.6, "full"), (3.2, "lean"), (2.9, "soft")):
            res = watcher.yen_and_frank(q4, edge_line(q4, edge))
            self.assertEqual(res["verdict"], "PASS / FALLBACK MODEL", label)
            self.assertIsNone(res["tier"], label)
            self.assertEqual(res["model"], "pace_fallback", label)

        late = watcher.scout(_raw(
            2, "Boston Celtics", "Miami Heat", 90, 88, 3, "1:30",
            "in_progress", KNICKS_TIP, "3rd Qtr"))
        self.assertTrue(late["in_q3_late"])
        self.assertFalse(late["in_window"])
        opening = watcher.scout(_raw(
            3, "Boston Celtics", "Miami Heat", 100, 96, 4, "11:30",
            "in_progress", KNICKS_TIP, "4th Qtr"))
        self.assertTrue(opening["in_q3_late"])
        self.assertFalse(opening["in_window"])
        for game, edge, label in (
                (late, 5.2, "q3 full"), (late, 4.6, "q3 lean"), (late, 4.2, "q3 soft"),
                (opening, 5.2, "q4 open full"), (opening, 4.6, "q4 open lean")):
            res = watcher.yen_and_frank(game, edge_line(game, edge))
            self.assertEqual(res["model"], "pace_fallback", label)
            self.assertEqual(res["verdict"], "PASS / FALLBACK MODEL", label)
            self.assertIsNone(res["tier"], label)

        posts = []

        def spy(text, _token, _channel):
            posts.append(text)
            return True

        orig_post = watcher.dell_post
        watcher.dell_post = spy
        watcher.DRY_RUN = False
        st = {"slate": "2026-11-18", "pregame": {}, "games": {}}
        try:
            buf = io.StringIO()
            with redirect_stdout(buf):
                watcher.evaluate(q4, natural, st, "token-should-not-send", "@channel")
                watcher.evaluate(q4, {"total": blocked["proj"], "over": -110, "under": -110}, st, "", "")
                watcher.evaluate(late, edge_line(late, 5.2), st, "", "")
            text = buf.getvalue()
        finally:
            watcher.dell_post = orig_post
        self.assertEqual(posts, [])
        self.assertIn("PASS / FALLBACK MODEL", text)
        self.assertNotIn("[Livingston Dell] posted", text)
        self.assertNotIn("would post", text)
        for gid in ("1", "2"):
            gs = st["games"][gid]
            self.assertEqual(gs.get("evals", 0), 0)
            self.assertNotIn("last_eval_ts", gs)
            self.assertNotIn("posted", gs)
            self.assertTrue(watcher.due_for_eval(gs, __import__("time").time()))
            self.assertTrue(all(row["verdict"] == "PASS / FALLBACK MODEL" for row in gs["decisions"]))
            self.assertTrue(all(row["model"] == "pace_fallback" for row in gs["decisions"]))
        saved = json.loads(Path(self.tmp, "state-2026-11-18.json").read_text())
        self.assertEqual(saved["games"]["1"]["decisions"][0]["verdict"], "PASS / FALLBACK MODEL")
        self.assertNotIn("posted", saved["games"]["1"])

        # Next poll, box arrives: the possession model posts and uses the first slot.
        live = _attach_box(watcher.scout(_raw(
            1, "New York Knicks", "Toronto Raptors", 110, 104, 4, "6:30",
            "in_progress", KNICKS_TIP, "4th Qtr")))
        ready = watcher.yen_and_frank(live, natural)
        self.assertEqual(ready["model"], "possession_estimate")
        self.assertEqual(ready["verdict"], "OVER")
        self.assertEqual(ready["tier"], "play")
        watcher.dell_post = spy
        try:
            with redirect_stdout(io.StringIO()):
                watcher.evaluate(live, natural, st, "", "")
        finally:
            watcher.dell_post = orig_post
        self.assertEqual(len(posts), 1)
        self.assertIn("FINAL CALL: <b>OVER 229.5</b>", posts[0])
        self.assertNotIn("FALLBACK", posts[0])
        self.assertNotIn("pace fallback", posts[0].lower())
        self.assertNotIn("possession estimate", posts[0].lower())
        self.assertNotIn("UNCALIBRATED", posts[0])
        self.assertEqual(st["games"]["1"]["evals"], 1)
        self.assertTrue(st["games"]["1"]["posted"])
        self.assertFalse(watcher.due_for_eval(st["games"]["1"], __import__("time").time()))
        # The late-Q3 game still has its slot, because the fallback read did not take it.
        self.assertEqual(st["games"]["2"].get("evals", 0), 0)
        self.assertTrue(watcher.due_for_eval(st["games"]["2"], __import__("time").time()))

        # Flipping the switch posts the fallback and spends an evaluation, as before.
        watcher.ALLOW_FALLBACK_LIVE_PICKS = True
        try:
            again = watcher.scout(_raw(
                99, "Phoenix Suns", "Denver Nuggets", 118, 112, 4, "6:30",
                "in_progress", KNICKS_TIP, "4th Qtr"))
            restored = watcher.yen_and_frank(again, {"total": 225.5, "over": -110, "under": -110})
            self.assertEqual(restored["model"], "pace_fallback")
            self.assertEqual(restored["verdict"], "OVER")
            self.assertEqual(restored["tier"], "play")
            soft = watcher.yen_and_frank(again, edge_line(again, 2.9))
            self.assertEqual(soft["verdict"], "PASS / NO PLAY")
            self.assertIsNone(soft["tier"])
            st_on = {"slate": "2026-11-18", "pregame": {}, "games": {}}
            watcher.dell_post = spy
            posts.clear()
            try:
                with redirect_stdout(io.StringIO()):
                    watcher.evaluate(again, {"total": 225.5, "over": -110, "under": -110}, st_on, "", "")
            finally:
                watcher.dell_post = orig_post
            self.assertEqual(len(posts), 1)
            self.assertIn("FINAL CALL:", posts[0])
            self.assertEqual(st_on["games"]["99"]["evals"], 1)
            self.assertTrue(st_on["games"]["99"]["posted"])
            quiet = watcher.scout(_raw(
                98, "Phoenix Suns", "Denver Nuggets", 118, 112, 4, "6:30",
                "in_progress", KNICKS_TIP, "4th Qtr"))
            quiet_st = {"slate": "2026-11-18", "pregame": {}, "games": {}}
            with redirect_stdout(io.StringIO()):
                watcher.evaluate(quiet, edge_line(quiet, 2.9), quiet_st, "", "")
            self.assertEqual(quiet_st["games"]["98"]["evals"], 1)
            self.assertNotIn("posted", quiet_st["games"]["98"])
            self.assertEqual(quiet_st["games"]["98"]["decisions"][0]["verdict"], "PASS / NO PLAY")
        finally:
            watcher.ALLOW_FALLBACK_LIVE_PICKS = False

    def test_checkpoints_still_record_pace_fallback(self):
        sd = date(2026, 11, 18)
        st = {"slate": sd.isoformat(), "games": {}, "pregame": {}}
        samples = [
            _raw(9, "Boston Celtics", "Miami Heat", 100, 98, 4, "6:30",
                 "in_progress", KNICKS_TIP, "4th Qtr"),
            _raw(10, "Utah Jazz", "LA Clippers", 90, 88, 3, "2:00",
                 "in_progress", KNICKS_TIP, "3rd Qtr"),
        ]
        line = {"total": 221.5, "over": -110, "under": -110, "last_update": "2026-11-18T01:00:00Z"}
        games = []
        for raw in samples:
            g = watcher.scout(raw)
            games.append(g)
            key = watcher.game_key(g["away"], g["home"])
            st["pregame"][key] = 220.5
            with redirect_stdout(io.StringIO()):
                watcher.record_checkpoints(g, st, sd, {key: line})
        doc = watcher.load_checkpoints(sd)
        self.assertEqual({row["checkpoint"] for row in doc["records"]}, {"q4_6:30", "q3_2:00"})
        for g, row in zip(games, doc["records"]):
            pack = watcher.model.project_game(g, 220.5)
            res = watcher.yen_and_frank(g, line, 220.5)
            self.assertEqual(res["verdict"], "PASS / FALLBACK MODEL")
            self.assertEqual(row["model"], "pace_fallback")
            self.assertEqual(row["model"], pack["model"])
            self.assertEqual(row["proj"], round(pack["proj"], 2))
            self.assertEqual(row["proj_regulation"], round(pack["proj_regulation"], 2))
            self.assertEqual(row["expected_ot_points"], round(pack["expected_ot_points"], 2))
            self.assertEqual(row["lo_80"], round(res["lo_80"], 2))
            self.assertEqual(row["hi_80"], round(res["hi_80"], 2))
            self.assertEqual(row["p_over"], round(res["p_over"], 4))
            self.assertEqual(row["p_under"], round(res["p_under"], 4))
            self.assertEqual(row["line_total"], 221.5)
            self.assertEqual(row["missing_inputs"], res["missing_inputs"])
            self.assertNotIn("verdict", row)
            self.assertEqual(st["games"][g["id"]].get("evals", 0), 0)

    def _run_scripted(self, games, now, polls, fetch):
        """One dry-run loop over a scripted scoreboard. Odds and Telegram are mocked."""
        os.environ["NBA_SLOT"] = "manual"
        os.environ["BALLDONTLIE_API_KEY"] = "test-bdl"
        os.environ["ODDS_API_KEY"] = "test-odds"
        os.environ["TELEGRAM_CHANNEL_ID"] = "@c"
        os.environ["NBA_MAX_POLLS"] = str(polls)
        watcher.DRY_RUN = True
        origs = (watcher.rusty_poll, watcher.reuben_fetch, watcher.urllib.request.urlopen,
                 watcher.now_et, watcher.time.sleep)
        def no_network(*_a, **_k):
            raise AssertionError("network was called")

        watcher.rusty_poll = lambda _key, _sd: games
        watcher.reuben_fetch = fetch
        watcher.urllib.request.urlopen = no_network
        watcher.now_et = lambda: now
        watcher.time.sleep = lambda _s: None
        try:
            buf = io.StringIO()
            with redirect_stdout(buf):
                watcher.run(self._args(dry_run=True))
            return buf.getvalue()
        finally:
            (watcher.rusty_poll, watcher.reuben_fetch, watcher.urllib.request.urlopen,
             watcher.now_et, watcher.time.sleep) = origs

    def test_pace_fallback_read_does_not_call_odds(self):
        """A blocked fallback stays due, but the retry must not buy another line."""
        now = datetime(2026, 11, 29, 20, 30, tzinfo=watcher.ET)
        pelicans = watcher.scout(_raw(
            1, "New Orleans Pelicans", "Portland Trail Blazers", 112, 108, 4, "6:30",
            "in_progress", "2026-11-30T01:00:00Z", "4th Qtr"))
        clippers = watcher.scout(_raw(
            2, "LA Clippers", "Golden State Warriors", 100, 97, 4, "6:00",
            "in_progress", "2026-11-30T01:30:00Z", "4th Qtr"))
        self.assertEqual(watcher.projection_model(pelicans), "pace_fallback")
        self.assertFalse(watcher.needs_live_line(pelicans))
        partial = watcher.scout(_raw(
            9, "Boston Celtics", "Miami Heat", 90, 88, 4, "6:30",
            "in_progress", KNICKS_TIP, "4th Qtr"))
        partial["box"] = {"away": {"fga": None, "oreb": 1, "tov": 1, "fta": 1, "pts": 90},
                           "home": {"fga": 10, "oreb": 1, "tov": 1, "fta": 1, "pts": 88}}
        self.assertEqual(watcher.projection_model(partial), "pace_fallback")
        self.assertFalse(watcher.needs_live_line(partial))

        slate = "2026-11-29"
        state = {
            "slate": slate, "pregame": {"pelicans@blazers": 230.5}, "pregame_done": True,
            "slate_posted": True, "odds_calls": 0, "credits_remaining": 400, "games": {},
            "last_lines": {
                "pelicans@blazers": {
                    "total": 228.5, "over": -110, "under": -110,
                    "last_update": "2026-11-30T00:30:00Z",
                },
            },
        }
        Path(self.tmp, f"state-{slate}-dryrun.json").write_text(json.dumps(state))
        fetches = {"n": 0, "why": []}

        def fake_fetch(st, _key, why):
            fetches["n"] += 1
            fetches["why"].append(why)
            st["odds_calls"] = st.get("odds_calls", 0) + 1
            return {
                "pelicans@blazers": {"total": 228.5, "over": -110, "under": -110},
                "clippers@warriors": {"total": 220.5, "over": -110, "under": -110},
            }

        posts = []
        orig_post = watcher.dell_post
        watcher.dell_post = lambda text, _token, _channel: posts.append(text) or True
        try:
            text = self._run_scripted([pelicans, clippers], now, polls=2, fetch=fake_fetch)
        finally:
            watcher.dell_post = orig_post
        self.assertEqual(fetches["n"], 0)
        self.assertEqual(posts, [])
        self.assertEqual(text.count("skipping Odds API"), 2)
        self.assertIn("Pelicans", text)
        self.assertIn("Clippers", text)
        self.assertIn("PASS / FALLBACK MODEL", text)
        self.assertIn("no FanDuel line cached", text)
        self.assertNotIn("would post", text)
        saved = json.loads(Path(self.tmp, f"state-{slate}-dryrun.json").read_text())
        self.assertEqual(saved["odds_calls"], 0)
        self.assertEqual(saved["credits_remaining"], 400)
        for gid in ("1", "2"):
            gs = saved["games"][gid]
            self.assertEqual(gs.get("evals", 0), 0)
            self.assertNotIn("posted", gs)
            self.assertEqual(len(gs["decisions"]), 2)
            self.assertTrue(all(row["verdict"] == "PASS / FALLBACK MODEL" for row in gs["decisions"]))
            self.assertTrue(all(row["model"] == "pace_fallback" for row in gs["decisions"]))
            self.assertTrue(watcher.due_for_eval(gs, __import__("time").time()))
        self.assertEqual(saved["games"]["1"]["decisions"][0]["line"], 228.5)
        self.assertIsNone(saved["games"]["2"]["decisions"][0]["line"])
        doc = json.loads(Path(self.tmp, f"checkpoints-{slate}-dryrun.json").read_text())
        by_game = {row["game_id"]: row for row in doc["records"]}
        self.assertEqual(by_game["1"]["model"], "pace_fallback")
        self.assertEqual(by_game["1"]["line_total"], 228.5)
        self.assertEqual(by_game["1"]["line_status"], "reused")
        self.assertEqual(by_game["2"]["model"], "pace_fallback")
        self.assertIsNone(by_game["2"]["line_total"])
        self.assertEqual(by_game["2"]["line_status"], "unavailable")

        # Posting the fallback again is the switch next to the edge thresholds.
        # Those reads buy a line. One call still covers every due game.
        watcher.ALLOW_FALLBACK_LIVE_PICKS = True
        try:
            self._run_scripted([pelicans, clippers], now, polls=1, fetch=fake_fetch)
        finally:
            watcher.ALLOW_FALLBACK_LIVE_PICKS = False
        self.assertEqual(fetches["n"], 1)
        self.assertTrue(fetches["why"][0].startswith("live:"))
        self.assertIn("Pelicans", fetches["why"][0])
        self.assertIn("Clippers", fetches["why"][0])
        bought = json.loads(Path(self.tmp, f"state-{slate}-dryrun.json").read_text())
        self.assertEqual(bought["odds_calls"], 1)

    def test_possession_read_still_fetches_a_live_line(self):
        now = datetime(2026, 11, 29, 20, 30, tzinfo=watcher.ET)
        wolves = _attach_box(watcher.scout(_raw(
            3, "Minnesota Timberwolves", "Sacramento Kings", 100, 98, 4, "6:30",
            "in_progress", "2026-11-30T03:30:00Z", "4th Qtr")))
        pelicans = watcher.scout(_raw(
            1, "New Orleans Pelicans", "Portland Trail Blazers", 112, 108, 4, "7:00",
            "in_progress", "2026-11-30T03:00:00Z", "4th Qtr"))
        self.assertEqual(watcher.projection_model(wolves), "possession_estimate")
        self.assertTrue(watcher.needs_live_line(wolves))
        self.assertFalse(watcher.needs_live_line(pelicans))
        fetches = {"n": 0, "why": []}

        def fake_fetch(st, _key, why):
            fetches["n"] += 1
            fetches["why"].append(why)
            st["odds_calls"] = st.get("odds_calls", 0) + 1
            st["credits_remaining"] = 380
            key_w = watcher.game_key(wolves["away"], wolves["home"])
            key_p = watcher.game_key(pelicans["away"], pelicans["home"])
            return {
                key_w: {"total": 225.5, "over": -110, "under": -110},
                key_p: {"total": 228.5, "over": -110, "under": -110},
            }

        posts = []
        orig_post = watcher.dell_post
        watcher.dell_post = lambda text, _token, _channel: posts.append(text) or True
        try:
            text = self._run_scripted([wolves, pelicans], now, polls=1, fetch=fake_fetch)
        finally:
            watcher.dell_post = orig_post
        self.assertEqual(fetches["n"], 1)
        self.assertTrue(fetches["why"][0].startswith("live:"))
        self.assertIn("Timberwolves", fetches["why"][0])
        self.assertNotIn("Pelicans", fetches["why"][0])
        self.assertIn("PASS / FALLBACK MODEL", text)
        self.assertNotIn("skipping Odds API", text)
        self.assertTrue(all("Pelicans" not in post for post in posts))
        saved = json.loads(Path(self.tmp, "state-2026-11-29-dryrun.json").read_text())
        self.assertEqual(saved["odds_calls"], 1)
        self.assertEqual(saved["games"]["3"]["evals"], 1)
        self.assertEqual(saved["games"]["1"].get("evals", 0), 0)
        self.assertTrue(all(row["model"] == "pace_fallback" for row in saved["games"]["1"]["decisions"]))
        self.assertEqual(saved["games"]["1"]["decisions"][0]["line"], 228.5)

    def test_slate_job_exits_when_only_evening_games_remain(self):
        evening = watcher.scout(_raw(
            21, "Los Angeles Lakers", "Golden State Warriors", 0, 0, 0, None,
            "scheduled", "2026-11-19T02:00:00Z"))  # 9:00 PM EST
        polls = {"n": 0}

        def fake_poll(_key, _sd):
            polls["n"] += 1
            return [evening]

        fetches = {"n": 0}

        def fake_fetch(st, _key, why):
            fetches["n"] += 1
            st["odds_calls"] += 1
            st["credits_remaining"] = 300
            watcher.save_state(st)
            return {watcher.game_key(evening["away"], evening["home"]):
                    {"total": 224.5, "over": -110, "under": -110}}

        noon = datetime(2026, 11, 18, 12, 10, tzinfo=watcher.ET)
        origs = (watcher.rusty_poll, watcher.reuben_fetch, watcher.now_et, watcher.time.sleep)
        watcher.rusty_poll = fake_poll
        watcher.reuben_fetch = fake_fetch
        watcher.now_et = lambda: noon
        sleeps = {"n": 0}
        watcher.time.sleep = lambda _s: sleeps.__setitem__("n", sleeps["n"] + 1)
        watcher.DRY_RUN = True
        os.environ["NBA_SLOT"] = "slate"
        os.environ["BALLDONTLIE_API_KEY"] = "test-bdl"
        os.environ["ODDS_API_KEY"] = "test-odds"
        os.environ["TELEGRAM_CHANNEL_ID"] = "@c"
        try:
            buf = io.StringIO()
            with redirect_stdout(buf):
                watcher.run(self._args(dry_run=True))
            text = buf.getvalue()
        finally:
            (watcher.rusty_poll, watcher.reuben_fetch, watcher.now_et, watcher.time.sleep) = origs
        self.assertEqual(polls["n"], 1)
        self.assertEqual(fetches["n"], 1)
        self.assertEqual(sleeps["n"], 0)
        self.assertIn("no afternoon games left to follow", text)
        self.assertIn("DRY RUN, would post", text)
        self.assertIn("slate posted", text)

    def test_slate_keeps_polling_a_live_afternoon_game_until_handoff(self):
        live = watcher.scout(_raw(
            31, "New York Knicks", "Toronto Raptors", 40, 38, 2, "6:00",
            "in_progress", "2026-11-18T18:00:00Z", "2nd Qtr"))
        self.assertFalse(live["in_window"])  # Q2 is never a trigger
        # Starts during the noon hour (the gate), then the clock walks through
        # the afternoon while the same process keeps polling.
        clock = {"now": datetime(2026, 11, 18, 12, 10, tzinfo=watcher.ET)}

        def fake_poll(_key, _sd):
            return [live]

        def fake_fetch(st, _key, _why):
            st["odds_calls"] += 1
            st["credits_remaining"] = 200
            return {}

        def advance(_s):
            clock["now"] = clock["now"] + timedelta(minutes=30)

        origs = (watcher.rusty_poll, watcher.reuben_fetch, watcher.now_et, watcher.time.sleep)
        watcher.rusty_poll = fake_poll
        watcher.reuben_fetch = fake_fetch
        watcher.now_et = lambda: clock["now"]
        watcher.time.sleep = advance
        watcher.DRY_RUN = True
        os.environ["NBA_SLOT"] = "slate"
        os.environ["BALLDONTLIE_API_KEY"] = "test-bdl"
        os.environ["ODDS_API_KEY"] = "test-odds"
        os.environ["TELEGRAM_CHANNEL_ID"] = "@c"
        try:
            buf = io.StringIO()
            with redirect_stdout(buf):
                watcher.run(self._args(dry_run=True))
            text = buf.getvalue()
        finally:
            (watcher.rusty_poll, watcher.reuben_fetch, watcher.now_et, watcher.time.sleep) = origs
        self.assertIn("handing off", text)
        self.assertGreaterEqual((clock["now"].hour, clock["now"].minute), watcher.SLATE_HANDOFF)
        self.assertLess((clock["now"].hour, clock["now"].minute), (17, 45))
        # Pregame sees no games still scheduled, so it must not call the Odds API.
        state = json.loads(Path(self.tmp, "state-2026-11-18-dryrun.json").read_text())
        self.assertTrue(state["pregame_done"])
        self.assertEqual(state["odds_calls"], 0)

    def test_slate_watches_a_tipped_matinee_and_skips_the_evening_game(self):
        matinee = _attach_box(watcher.scout(_raw(
            41, "Milwaukee Bucks", "Philadelphia 76ers", 90, 88, 4, "6:30",
            "in_progress", "2026-11-21T18:00:00Z", "4th Qtr")))
        evening = watcher.scout(_raw(
            42, "Los Angeles Lakers", "Golden State Warriors", 10, 12, 4, "6:30",
            "in_progress", "2026-11-22T01:00:00Z", "4th Qtr"))
        self.assertTrue(matinee["in_window"])
        self.assertTrue(evening["in_window"])
        clock = {"now": datetime(2026, 11, 21, 12, 10, tzinfo=watcher.ET)}
        whys = []

        def fake_poll(_key, _sd):
            return [matinee, evening]

        def fake_fetch(st, _key, why):
            whys.append(why)
            st["odds_calls"] = st.get("odds_calls", 0) + 1
            st["credits_remaining"] = 470
            st["credits_by_feature"] = {"live": 1}
            return {
                watcher.game_key(matinee["away"], matinee["home"]):
                    {"total": 210.5, "over": -110, "under": -110},
                watcher.game_key(evening["away"], evening["home"]):
                    {"total": 220.5, "over": -110, "under": -110},
            }

        def advance(_s):
            clock["now"] = clock["now"] + timedelta(minutes=30)

        origs = (watcher.rusty_poll, watcher.reuben_fetch, watcher.now_et, watcher.time.sleep)
        watcher.rusty_poll = fake_poll
        watcher.reuben_fetch = fake_fetch
        watcher.now_et = lambda: clock["now"]
        watcher.time.sleep = advance
        watcher.DRY_RUN = True
        os.environ["NBA_SLOT"] = "slate"
        os.environ["NBA_DISPATCHED"] = "1"
        os.environ["BALLDONTLIE_API_KEY"] = "test-bdl"
        os.environ["ODDS_API_KEY"] = "test-odds"
        os.environ["TELEGRAM_CHANNEL_ID"] = "@c"
        try:
            buf = io.StringIO()
            with redirect_stdout(buf):
                watcher.run(self._args(dry_run=True))
            text = buf.getvalue()
        finally:
            (watcher.rusty_poll, watcher.reuben_fetch, watcher.now_et, watcher.time.sleep) = origs
            os.environ.pop("NBA_DISPATCHED", None)
        self.assertIn("slate not posted -- a game has already tipped", text)
        self.assertNotIn("slate posted", text)
        live = [why for why in whys if why.startswith("afternoon live")]
        self.assertTrue(live)
        self.assertIn("Bucks", live[0])
        self.assertNotIn("Lakers", " ".join(whys))
        self.assertIn("afternoon live credits left 470", text)
        self.assertIn("TRIGGER q4 Milwaukee Bucks", text)
        self.assertNotIn("TRIGGER q4 Los Angeles Lakers", text)
        self.assertLess((clock["now"].hour, clock["now"].minute), (17, 45))

    def test_slate_exits_when_the_matinee_is_final(self):
        done = watcher.scout(_raw(
            51, "Milwaukee Bucks", "Philadelphia 76ers", 110, 108, 4, "0:00",
            "final", "2026-11-21T18:00:00Z", "Final"))
        later = watcher.scout(_raw(
            52, "Los Angeles Lakers", "Golden State Warriors", 0, 0, 0, None,
            "scheduled", "2026-11-22T01:00:00Z"))
        clock = {"now": datetime(2026, 11, 21, 12, 10, tzinfo=watcher.ET)}
        polls = {"n": 0}

        def fake_poll(_key, _sd):
            polls["n"] += 1
            return [done, later]

        def fake_fetch(st, _key, why):
            st["odds_calls"] = st.get("odds_calls", 0) + 1
            st["credits_remaining"] = 480
            return {}

        origs = (watcher.rusty_poll, watcher.reuben_fetch, watcher.now_et, watcher.time.sleep)
        watcher.rusty_poll = fake_poll
        watcher.reuben_fetch = fake_fetch
        watcher.now_et = lambda: clock["now"]
        watcher.time.sleep = lambda _s: clock.__setitem__("now", clock["now"] + timedelta(hours=2))
        watcher.DRY_RUN = True
        os.environ["NBA_SLOT"] = "slate"
        os.environ["BALLDONTLIE_API_KEY"] = "test-bdl"
        os.environ["ODDS_API_KEY"] = "test-odds"
        os.environ["TELEGRAM_CHANNEL_ID"] = "@c"
        try:
            buf = io.StringIO()
            with redirect_stdout(buf):
                watcher.run(self._args(dry_run=True))
            text = buf.getvalue()
        finally:
            (watcher.rusty_poll, watcher.reuben_fetch, watcher.now_et, watcher.time.sleep) = origs
        self.assertEqual(polls["n"], 1)
        self.assertEqual(clock["now"], datetime(2026, 11, 21, 12, 10, tzinfo=watcher.ET))
        self.assertIn("afternoon games done", text)
        self.assertIn("credits left 480", text)

    def test_final_board_skips_tipped_games(self):
        tipped = watcher.scout(_raw(
            61, "Milwaukee Bucks", "Philadelphia 76ers", 40, 38, 2, "8:00",
            "in_progress", "2026-11-21T18:00:00Z", "2nd Qtr"))
        waiting = watcher.scout(_raw(
            62, "Los Angeles Lakers", "Golden State Warriors", 0, 0, 0, None,
            "scheduled", "2026-11-22T01:00:00Z"))
        now = datetime(2026, 11, 21, 15, 30, tzinfo=watcher.ET)
        keys = watcher.tipped_game_keys([tipped, waiting], now)
        self.assertEqual(keys, {watcher.game_key(tipped["away"], tipped["home"])})
        os.environ["NBA_DISPATCHED"] = "1"
        os.environ.pop("NBA_SKIP_PARLAYS", None)
        called = {}

        def fake_post(board, st, sd, tg, ch, key, skip_keys=None):
            called["board"] = board
            called["skip"] = set(skip_keys or [])

        origs = (watcher.post_parlay_board, watcher.now_et)
        watcher.post_parlay_board = fake_post
        watcher.now_et = lambda: now
        try:
            watcher.maybe_final_board_from_slate(
                {"final_board_posted": False}, date(2026, 11, 21), "", "", "", [tipped, waiting])
        finally:
            (watcher.post_parlay_board, watcher.now_et) = origs
            os.environ.pop("NBA_DISPATCHED", None)
        self.assertEqual(called["board"], "final")
        self.assertEqual(called["skip"], keys)

    def test_workflow_crons_hit_one_slot_in_one_season(self):
        """Each UTC cron is a real slot in either EST or EDT, and not both seasons
        except when the off-season instant is still inside that same slot's window."""
        text = (ROOT / ".github" / "workflows" / "nba-totals.yml").read_text()
        crons = re.findall(r"- cron: '([^']+)'", text)
        self.assertGreaterEqual(len(crons), 12)
        mapping = {}
        folded = text.replace("\\\n", "")
        body = folded.split('case "$EVENT_SCHEDULE" in', 1)[1].split("esac", 1)[0]
        for arm in body.split(";;"):
            if "slot=" not in arm:
                continue
            slot = arm.split("slot=", 1)[1].strip().split()[0]
            for cron in re.findall(r'"([^"]+)"', arm):
                mapping[cron] = slot
        for cron in crons:
            self.assertIn(cron, mapping, cron)
            slot = mapping[cron]

            def hits(month, _cron=cron, _slot=slot):
                minute, hour, *_ = _cron.split()
                utc = datetime(2026, month, 15, int(hour), int(minute), tzinfo=timezone.utc)
                return watcher.slot_hour_ok(_slot, utc.astimezone(watcher.ET))

            self.assertNotEqual(hits(1), hits(7), cron)

    def test_posted_game_is_not_evaluated_again(self):
        self.assertFalse(watcher.due_for_eval({"posted": True, "evals": 1}, 10**12))

    def test_simulate_is_offline_and_covers_each_rule(self):
        def boom(*_a, **_k):
            raise AssertionError("simulate tried to use the network")

        orig = watcher.urllib.request.urlopen
        watcher.urllib.request.urlopen = boom
        try:
            buf = io.StringIO()
            with redirect_stdout(buf):
                watcher.simulate()
            text = buf.getvalue()
        finally:
            watcher.urllib.request.urlopen = orig
        self.assertIn("no Odds API / Telegram / BALLDONTLIE", text)
        self.assertIn("FINAL CALL: <b>OVER 229.5</b>", text)
        self.assertIn("FINAL CALL: <b>UNDER 220.5</b>", text)
        self.assertIn("TAKE THE BUYOUT", text)
        self.assertIn("checkpoint: q4_6:30", text)
        self.assertIn("UNCALIBRATED", text)
        self.assertIn("PASS / NO PLAY", text)
        self.assertIn("PASS / FALLBACK MODEL", text)
        self.assertIn("close-game fouling contradicts UNDER", text)
        self.assertIn("not in trigger window", text)
        self.assertEqual(text.count("FINAL CALL:"), 2)
        self.assertIn("Tonight's NBA Slate (Nov 18)", text)
        self.assertIn("8:00 to 5:00 left in the 4th", text)
        self.assertNotIn("Odds credits", text)

    def test_slate_card_names_the_late_third_and_hides_credits(self):
        text = watcher.dell_slate_text([], {}, date(2026, 11, 19))
        self.assertIn(
            "Live Over/Under picks drop here from the last 2:00 of the 3rd quarter "
            "into the start of the 4th, and again from 8:00 to 5:00 left in the 4th",
            text)
        self.assertNotIn("Odds credits", text)
        self.assertNotIn("UNCALIBRATED", text)
        self.assertNotIn("apiKey", text)

    def test_public_posts_omit_diagnostics(self):
        game = _attach_box(watcher.scout(_raw(
            1, "New York Knicks", "Toronto Raptors", 110, 104, 4, "6:30",
            "in_progress", KNICKS_TIP, "4th Qtr")))
        res = watcher.yen_and_frank(game, {"total": 229.5, "over": -110, "under": -110}, 226.5)
        self.assertEqual(res["model"], "possession_estimate")
        self.assertEqual(res["verdict"], "OVER")
        card = watcher.dell_format(game, {"total": 229.5, "over": -110, "under": -110}, res, 226.5)
        buyout = watcher.dell_buyout(
            game, {"posted_tier": "play", "posted_side": "OVER", "posted_line": 229.5}, res["proj"], res["p_over"])
        slate = watcher.dell_slate_text([game], {"knicks@raptors": 226.5}, date(2026, 11, 19))
        for text in (card, buyout, slate):
            lowered = text.lower()
            self.assertNotIn("uncalibrated", lowered)
            self.assertNotIn("frank's inside note", lowered)
            self.assertNotIn("advisory only", lowered)
            self.assertNotIn("cash-out", lowered)
            self.assertNotIn("possession estimate", lowered)
            self.assertNotIn("pace fallback", lowered)
            self.assertNotIn("odds credits", lowered)
        self.assertIn("FINAL CALL", card)
        self.assertIn("TAKE THE BUYOUT", buyout)
        self.assertIn("NBA Slate", slate)

    def test_cli_simulate_subprocess(self):
        proc = subprocess.run(
            [sys.executable, str(ROOT / "watcher.py"), "--simulate"],
            check=True, capture_output=True, text=True, cwd=ROOT,
        )
        self.assertIn("FINAL CALL: <b>OVER 229.5</b>", proc.stdout)
        self.assertIn("FINAL CALL: <b>UNDER 220.5</b>", proc.stdout)
        self.assertIn("PASS / FALLBACK MODEL", proc.stdout)
        self.assertEqual(proc.stdout.count("FINAL CALL:"), 2)
        self.assertIn("TAKE THE BUYOUT", proc.stdout)
        self.assertIn("= 207", proc.stdout)
        self.assertEqual(proc.stderr, "")

    def test_state_branch_roundtrip(self):
        script_persist = ROOT / "scripts" / "persist_state.sh"
        script_restore = ROOT / "scripts" / "restore_state.sh"
        work = Path(self.tmp) / "repo"
        bare = Path(self.tmp) / "bare.git"
        state_a = Path(self.tmp) / "state-a"
        state_b = Path(self.tmp) / "state-b"
        work.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main", str(work)], check=True)
        subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
        env = os.environ.copy()
        env.update({
            "GIT_AUTHOR_NAME": "test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
            "NBA_STATE_LOCK": str(Path(self.tmp) / "lock"),
        })
        subprocess.run(["git", "-C", str(work), "remote", "add", "origin", str(bare)], check=True, env=env)
        (work / "README.md").write_text("code\n")
        subprocess.run(["git", "-C", str(work), "add", "README.md"], check=True, env=env)
        subprocess.run(["git", "-C", str(work), "commit", "-q", "-m", "init"], check=True, env=env)
        subprocess.run(["git", "-C", str(work), "push", "-q", "origin", "main"], check=True, env=env)
        head_before = subprocess.check_output(["git", "-C", str(work), "rev-parse", "HEAD"], text=True).strip()

        state_a.mkdir()
        payload = {
            "slate": "2026-11-18",
            "pregame": {"knicks@raptors": 226.5},
            "pregame_done": True,
            "slate_posted": True,
            "odds_calls": 1,
            "credits_remaining": 99,
            "games": {"11": {"posted": True, "evals": 1}},
        }
        (state_a / "state-2026-11-18.json").write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n")
        # A non-state file in the directory must not be published.
        (state_a / "odds_api_key").write_text("do-not-commit\n")
        env["NBA_STATE_DIR"] = str(state_a)
        subprocess.run(["bash", str(script_persist)], check=True, cwd=work, env=env)
        # Unchanged JSON does not create another commit.
        subprocess.run(["bash", str(script_persist)], check=True, cwd=work, env=env)
        log = subprocess.check_output(
            ["git", "-C", str(work), "log", "--oneline", "origin/state"], text=True).strip().splitlines()
        self.assertEqual(len(log), 1)
        self.assertIn("2026-11-18", log[0])

        listed = subprocess.check_output(
            ["git", "-C", str(work), "ls-tree", "-r", "--name-only", "origin/state"], text=True)
        self.assertEqual(listed.strip(), "state-2026-11-18.json")
        blob = subprocess.check_output(
            ["git", "-C", str(work), "show", "origin/state:state-2026-11-18.json"], text=True)
        self.assertNotIn("do-not-commit", blob)
        self.assertEqual(json.loads(blob)["games"]["11"]["posted"], True)

        # Working branch is untouched.
        head_after = subprocess.check_output(["git", "-C", str(work), "rev-parse", "HEAD"], text=True).strip()
        self.assertEqual(head_before, head_after)
        branch = subprocess.check_output(["git", "-C", str(work), "branch", "--show-current"], text=True).strip()
        self.assertEqual(branch, "main")

        env["NBA_STATE_DIR"] = str(state_b)
        subprocess.run(["bash", str(script_restore)], check=True, cwd=work, env=env)
        restored = json.loads((state_b / "state-2026-11-18.json").read_text())
        self.assertEqual(restored["pregame"]["knicks@raptors"], 226.5)
        self.assertEqual(restored["odds_calls"], 1)

        # A second night's file appends a commit and keeps the previous slate.
        payload["odds_calls"] = 4
        (state_a / "state-2026-11-19.json").write_text("{}\n")
        (state_a / "state-2026-11-18.json").write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n")
        env["NBA_STATE_DIR"] = str(state_a)
        subprocess.run(["bash", str(script_persist)], check=True, cwd=work, env=env)
        names = subprocess.check_output(
            ["git", "-C", str(work), "ls-tree", "-r", "--name-only", "origin/state"], text=True)
        self.assertEqual(sorted(names.split()), ["state-2026-11-18.json", "state-2026-11-19.json"])
        updated = json.loads(subprocess.check_output(
            ["git", "-C", str(work), "show", "origin/state:state-2026-11-18.json"], text=True))
        self.assertEqual(updated["odds_calls"], 4)


# Captured before any test replaces watcher.now_et.
_real_now = watcher.now_et


if __name__ == "__main__":
    unittest.main()
