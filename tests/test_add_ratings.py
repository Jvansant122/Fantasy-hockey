"""add_ratings end to end on a tiny made-up league, with every NHL and MoneyPuck call faked.

fetch.py swallows rating errors so the site still publishes; this test is what catches a broken rating before merge."""
import json
import math
import re
import copy
from datetime import date, datetime, timedelta, timezone

import pytest
import requests

import rating

TODAY, MONDAY = date(2026, 10, 9), date(2026, 10, 5)
PAST = ["2026-10-01", "2026-10-03", "2026-10-05", "2026-10-07"]
WEEK = ["2026-10-05", "2026-10-07", "2026-10-09", "2026-10-11"]
TEAMS = ["TOR", "BOS"]
SKATERS = [  # id, name, team, pos, games missed (by index into PAST)
    (1, "Auston Matthews", "TOR", "C", set()),
    (2, "Morgan Rielly", "TOR", "D", {1, 2, 3}),
    (3, "David Pastrnak", "BOS", "R", set()),
    (4, "Charlie McAvoy", "BOS", "D", {3}),
    (5, "Elias Pettersson", "TOR", "C", set()),  # two teammates with one name (findings 112)
    (6, "Elias Pettersson", "TOR", "D", set()),
    (7, "Zachary Bolduc", "BOS", "R", set()),  # ESPN calls him Zack
    (8, "Brad Marchand", "BOS", "L", {0, 1, 2, 3}),  # suspended, no games yet (findings 118)
    (9, "Ryan Spooner", "BOS", "C", {0, 1, 2, 3}),  # healthy regular who hasn't played yet
]
GOALIES = [(11, "Joseph Woll", "TOR"), (12, "Anthony Stolarz", "TOR"), (13, "Jeremy Swayman", "BOS")]


class Resp:
    def __init__(self, payload=None, text=None, status=200):
        self.payload, self.text, self.status_code = payload, text, status

    def json(self):
        return self.payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code}")


def game_id(team, i):
    return 2026020000 + i * 10 + TEAMS.index(team)


def skater_row(pid, name, team, pos, i):
    return {"playerId": pid, "gameId": game_id(team, i), "gameDate": PAST[i], "teamAbbrev": team, "skaterFullName": name,
            "positionCode": pos, "timeOnIcePerGame": 1100 + pid * 10, "goals": i % 2, "assists": 1, "ppPoints": 1, "shPoints": 0,
            "shots": 3, "hits": 2, "blockedShots": 1 + (pos == "D"), "totalShotAttempts": 6, "ppTimeOnIce": 150}


def goalie_row(pid, name, team, i):
    started = (team == "BOS") or (pid == 11) == (i % 2 == 0)
    return {"playerId": pid, "gameId": game_id(team, i), "gameDate": PAST[i], "teamAbbrev": team, "goalieFullName": name,
            "gamesStarted": int(started), "wins": int(started), "losses": 0, "otLosses": 0, "goalsAgainst": 2 * started,
            "saves": 28 * started, "shotsAgainst": 30 * started, "shutouts": 0}


class FakeSession:
    def __init__(self, scratched=(4,), rail_ok=True, moved=None, short_last=None, missed=None, short_date=PAST[-1], away_last=(),
                 bye=False, roster_down=(), last_team=None, starts=None, no_team_xg=False, shifts=None, stops=None):
        self.calls = []
        self.stops = stops or {}  # game id: game seconds of its player-injury stoppages (play-by-play, handoff 855)
        self.shifts = shifts or {}  # game id: {player id: his last shift's end in game seconds} (NHL shift chart, handoff 851)
        self.no_team_xg = no_team_xg  # MoneyPuck's team file missing: the picks fall back to goal differential
        self.starts = starts or {}  # game date: its start time (UTC) in the NHL week schedule (findings 241)
        self.bye = bye  # BOS has no game this week (TOR plays MTL instead), like 14 teams the week of Feb 1 (findings 230)
        self.roster_down = set(roster_down)  # teams whose NHL roster can't be read
        self.last_team = last_team or {}  # player id: his team last season, when not his team now
        self.missed = missed or {}  # player id: games he missed, replacing SKATERS' set
        self.short_last = short_last or {}  # player id: his ice time in seconds in the last game (left early)
        self.short_date = short_date
        self.away_last = set(away_last)  # player ids who missed all of last season but played the season before  # ... on this date (his last game when he sat the team's last)
        self.moved = moved or {}  # player id: his first n games this season were for the other team (a trade)
        self.scratched, self.rail_ok = set(scratched), rail_ok  # healthy scratches on each game page (McAvoy sat the last one)

    def get(self, url, params=None, headers=None, timeout=None):
        self.calls.append(url)
        params = params or {}
        if "moneypuck" in url and url.endswith("teams.csv"):
            if self.no_team_xg:
                return Resp(status=404)
            last = "/2025/" in url  # last season: TOR +0.5 xG a game over 82; this season TOR +1 over 4
            rows = [("TOR", 250.0, 209.0, 82) if last else ("TOR", 14.0, 10.0, 4), ("BOS", 200.0, 200.0, 82) if last else ("BOS", 10.0, 10.0, 4)]
            lines = ["team,name,team,position,situation,games_played,xGoalsFor,xGoalsAgainst"]
            lines += [f"{t},{t},{t},Team Level,{s},{g},{f},{a}" for t, f, a, g in rows for s in ("all", "5on5")]
            return Resp(text="\n".join(lines))
        if "moneypuck" in url:
            if "/2025/" in url or "/2024/" in url:
                return Resp(status=404)  # last season's file missing: rating should carry on without it
            lines = ["playerId,situation,games_played,I_F_xGoals,OnIce_F_xGoals"]
            lines += [f"{pid},all,4,1.2,3.0" for pid, *_ in SKATERS] + ["1,5on5,4,0.8,2.0"]
            return Resp(text="\n".join(lines))
        if url.endswith(f"/schedule/{MONDAY.isoformat()}"):
            away = "MTL" if self.bye else "BOS"
            return Resp({"gameWeek": [{"date": d, "games": [{"gameType": 2, "awayTeam": {"abbrev": away}, "homeTeam": {"abbrev": "TOR"},
                                                             **({"startTimeUTC": self.starts[d]} if d in self.starts else {})}]}
                                      for d in WEEK]})
        m = re.search(r"/gamecenter/(\d+)/play-by-play$", url)
        if m:
            return Resp({"plays": [{"typeDescKey": "stoppage", "periodDescriptor": {"number": t // 1200 + 1},
                                    "timeInPeriod": f"{t % 1200 // 60:02d}:{t % 60:02d}", "details": {"reason": "player-injury"}}
                                   for t in self.stops.get(int(m.group(1)), [])]
                         + [{"typeDescKey": "stoppage", "periodDescriptor": {"number": 1}, "timeInPeriod": "05:00",
                             "details": {"reason": "offside"}}]})
        m = re.search(r"/gamecenter/(\d+)/right-rail$", url)
        if m:
            if not self.rail_ok:
                return Resp(status=503)
            team = TEAMS[int(m.group(1)) % 10]
            i = (int(m.group(1)) - 2026020000) // 10
            def side(t):
                return {"scratches": [{"id": pid} for pid, _, tm, _, missed in SKATERS
                                      if tm == t and i in self.missed.get(pid, missed) and pid in self.scratched]}
            return Resp({"gameInfo": {"awayTeam": side("BOS"), "homeTeam": side(team)}})
        if url.endswith("/standings-season"):
            return Resp({"seasons": [{"id": 20252026, "standingsEnd": "2026-04-17"}]})
        if "/standings/" in url:  # last season's final table, then this season's
            gp = 82 if url.endswith("2026-04-17") else 5
            return Resp({"standings": [{"teamAbbrev": {"default": "TOR"}, "goalFor": 3 * gp, "goalAgainst": 2 * gp, "gamesPlayed": gp,
                                        "wins": gp * 6 // 10, "otLosses": gp // 10},
                                       {"teamAbbrev": {"default": "BOS"}, "goalFor": 2 * gp, "goalAgainst": 3 * gp, "gamesPlayed": gp,
                                        "wins": gp * 4 // 10, "otLosses": gp // 10}]})
        m = re.search(r"/roster/(\w+)/current$", url)
        if m:
            team = m.group(1)
            if team in self.roster_down:
                return Resp(status=503)
            def person(pid, name, pos):
                first, last = name.split(" ", 1)
                return {"id": pid, "firstName": {"default": first}, "lastName": {"default": last}, "positionCode": pos}
            return Resp({"forwards": [person(p, n, pos) for p, n, t, pos, _ in SKATERS if t == team and pos != "D"],
                         "defensemen": [person(p, n, pos) for p, n, t, pos, _ in SKATERS if t == team and pos == "D"],
                         "goalies": [person(p, n, "G") for p, n, t in GOALIES if t == team]})
        if url.endswith("/shiftcharts"):
            gid = int(params["cayenneExp"].split("=")[1])
            return Resp({"data": [{"playerId": pid, "typeCode": 517, "duration": "00:40", "period": end // 1200 + 1,
                                   "endTime": f"{end % 1200 // 60:02d}:{end % 60:02d}"} for pid, end in self.shifts.get(gid, {}).items()]})
        m = re.search(r"/stats/rest/en/(\w+/\w+)$", url)
        assert m, f"unexpected URL {url}"
        report, exp = m.group(1), params["cayenneExp"]
        season = int(re.search(r"seasonId=(\d+)", exp).group(1))
        if report == "skater/bios":  # birth dates: Matthews 29 on the run date, Bolduc 20, the D Pettersson 38
            births = {1: "1997-09-17", 7: "2006-01-01", 6: "1988-05-11"}
            return Resp({"data": [{"playerId": pid, "birthDate": births.get(pid)} for pid, *_ in SKATERS]})
        if "gamesStarted=0" in exp:  # last season's relief appearances: Woll won one in relief
            rows = [{"playerId": 11, "gamesStarted": 0, "wins": 1, "losses": 0, "otLosses": 0, "goalsAgainst": 1, "saves": 12,
                     "shotsAgainst": 13, "shutouts": 0}] if season == 20252026 else []
            return Resp({"data": rows})
        dates = re.findall(r'gameDate[<>]="([\d-]+)"', exp)
        if not dates:  # season totals: only last season has any (and the one before, for away_last players)
            if season != 20252026 and not (season == 20242025 and self.away_last):
                return Resp({"data": []})
            if report.startswith("goalie"):
                return Resp({"data": [{"playerId": pid, "gamesStarted": 40, "wins": 22, "losses": 12, "otLosses": 6, "goalsAgainst": 110,
                                  "saves": 1000, "shotsAgainst": 1110, "shutouts": 3, "teamAbbrevs": self.last_team.get(pid, team)} for pid, _, team in GOALIES]})
            return Resp({"data": [{**skater_row(pid, name, team, pos, 0), "teamAbbrevs": self.last_team.get(pid, team), "gamesPlayed": 80, "goals": 20, "assists": 30,
                                   "ppPoints": 15, "shots": 200, "hits": 60, "blockedShots": 50, "ppTimeOnIce": 12000}
                                  for pid, name, team, pos, _ in SKATERS if (pid in self.away_last) == (season == 20242025)]})
        lo, hi = dates
        days = [i for i, d in enumerate(PAST) if lo <= d <= hi] if season == 20262027 else []
        if report.startswith("goalie"):
            return Resp({"data": [goalie_row(pid, name, team, i) for pid, name, team in GOALIES for i in days]})
        other = lambda t: TEAMS[1 - TEAMS.index(t)]
        rows = [skater_row(pid, name, other(team) if i < self.moved.get(pid, 0) else team, pos, i)
                for pid, name, team, pos, missed in SKATERS for i in days if i not in self.missed.get(pid, missed)]
        for r in rows:
            if r["playerId"] in self.short_last and r["gameDate"] == self.short_date:
                r["timeOnIcePerGame"] = self.short_last[r["playerId"]]
        return Resp({"data": rows})


def espn(pid, name, team, pos, injury=None, games_left=3):
    return {"id": pid, "name": name, "team": team, "pos": pos, "injury": injury, "games_left": games_left}


@pytest.fixture
def run(monkeypatch, tmp_path):
    fake = FakeSession()
    monkeypatch.setattr(rating.requests, "Session", lambda: fake)
    monkeypatch.setattr(rating, "INJURY_LOG", tmp_path / "injury_log.jsonl")
    players = [
        espn(101, "Auston Matthews", "TOR", "C"),
        espn(102, "Morgan Rielly", "TOR", "D", injury="DAY_TO_DAY"),
        espn(103, "David Pastrnak", "BOS", "RW", injury="OUT"),
        espn(104, "Charlie McAvoy", "BOS", "D"),
        espn(105, "Not A Real Player", "BOS", "C"),
        espn(106, "Elias Pettersson", "TOR", "C"),
        espn(107, "Elias N. Pettersson", "TOR", "D"),
        espn(108, "Zack Bolduc", "BOS", "LW"),
        espn(109, "Brad Marchand", "BOS", "LW", injury="SUSPENSION"),
        espn(110, "Ryan Spooner", "BOS", "C"),
        espn(111, "Joseph Woll", "TOR", "G"),
        espn(112, "Anthony Stolarz", "TOR", "G"),
        espn(113, "Jeremy Swayman", "BOS", "G"),
    ]
    starters = [{"date": "2026-10-09", "games": [{"team": "TOR", "goalie": "Anthony Stolarz", "status": "Confirmed"},
                                                  {"team": "BOS", "goalie": "Jeremy Swayman", "status": "Likely"}]}]
    # ESPN's injury note: surgery is a long absence, so Pastrnak's week goes to 0 (findings section 58)
    injuries = [{"athlete_id": 103, "short": "Pastrnak (upper body) will undergo surgery Tuesday.", "long": "", "date": "2026-10-08T12:00Z"}]
    unmatched = rating.add_ratings(players, 2027, TODAY, MONDAY, starters, injuries=injuries)
    return {p["name"]: p for p in players}, unmatched, tmp_path / "injury_log.jsonl"


FIELDS = ("cr", "cr_fpg", "cr_games", "cr_dress", "cr_dress_next", "cr_matched", "nhl_id", "cr_why", "cr_pct")


def test_every_player_gets_rating_fields(run):
    players, unmatched, _ = run
    assert unmatched == 1
    for p in players.values():
        for k in FIELDS:
            assert k in p, (p["name"], k)
        assert p["cr"] >= 0 and 0 <= p["cr_pct"] <= 100
        assert isinstance(p["sat_last"], bool)
        assert p["cr_dress_next"] is None or 0 <= p["cr_dress_next"] <= 1
        if p["cr_dress"] is not None and p["games_left"]:
            assert p["cr_games"] == pytest.approx(p["games_left"] * p["cr_dress"], abs=0.02)
        # Proj GP: games so far plus a share of the 84-game season's rest, never more than a full season
        assert isinstance(p["proj_gp"], int) and 0 <= p["proj_gp"] <= rating.SEASON_GAMES, (p["name"], p["proj_gp"])
        json.dumps(p)  # players.json must stay serialisable


def test_matching_and_injuries(run):
    players, _, log = run
    assert players["Auston Matthews"]["nhl_id"] == 1 and players["Auston Matthews"]["cr"] > 0
    assert players["David Pastrnak"]["cr"] == 0 and players["David Pastrnak"]["cr_dress"] == 0
    assert players["David Pastrnak"]["cr_why"]["back"] == {"games": "16"}
    assert players["Morgan Rielly"]["cr_dress"] <= 0.5
    ghost = players["Not A Real Player"]
    # no NHL match, no ESPN games this season or last, no projection: a retired or minor-league name, not rated (handoff 453)
    assert ghost["cr_matched"] is False and ghost["cr"] == ghost["cr_games"] == ghost["cr_dress"] == 0 and ghost["cr_why"]["no_record"]
    logged = [json.loads(line) for line in log.read_text().splitlines()]
    assert {r["status"] for r in logged} == {"OUT", "DAY_TO_DAY", "SUSPENSION"}


@pytest.mark.usefixtures("whole_goalie_nights")
def test_goalie_starts_follow_confirmed_starter(run):
    players, _, _ = run
    woll, stolarz, sway = players["Joseph Woll"], players["Anthony Stolarz"], players["Jeremy Swayman"]
    assert stolarz["cr_why"]["tonight"] == {"starting": True, "status": "Confirmed"}
    assert woll["cr_why"]["tonight"]["starting"] is False
    # two games left (Oct 9 and 11): TOR's two goalies split them, BOS's only goalie gets them all
    assert woll["cr_games"] + stolarz["cr_games"] == pytest.approx(2, abs=0.02)
    assert sway["cr_games"] == pytest.approx(2, abs=0.02)
    assert stolarz["cr_games"] >= 1
    assert woll["cr_dress"] is None


@pytest.mark.usefixtures("whole_goalie_nights")
def test_confirmed_starter_on_waivers_leaves_tonight_to_his_team(monkeypatch, tmp_path):
    """On waivers until tomorrow, a goalie confirmed for tonight doesn't count tonight's start: with it, his team's goalies
    summed above its games and the 8 PM publish check blocked the run (Oct 13, CAR and VAN)."""
    from datetime import datetime, timezone
    monkeypatch.setattr(rating.requests, "Session", lambda: FakeSession())
    monkeypatch.setattr(rating, "INJURY_LOG", tmp_path / "injury_log.jsonl")
    monkeypatch.setattr(rating, "utcnow", lambda: datetime(2026, 10, 9, 16, tzinfo=timezone.utc))
    starters = [{"date": "2026-10-09", "games": [{"team": "TOR", "goalie": "Anthony Stolarz", "status": "Confirmed"}]}]
    woll = dict(espn(111, "Joseph Woll", "TOR", "G", games_left=2), owner="other", today_start="2026-10-09T23:00:00Z")
    stolarz = dict(espn(112, "Anthony Stolarz", "TOR", "G", games_left=1), owner="waivers", today_start=None)
    rating.add_ratings([woll, stolarz], 2027, TODAY, MONDAY, starters)
    # tonight is Stolarz's start but not his to count, and Woll sits it: only Oct 11 is left between them
    assert stolarz["cr_why"]["exp_starts"] + woll["cr_why"]["exp_starts"] == pytest.approx(1, abs=0.02)
    assert stolarz["cr_why"]["p_today"] == 0 and stolarz["cr_why"]["exp_starts"] <= 1
    # his start chances by night are only on nights after he clears, and sum to his expected starts (handoff 492)
    assert set(stolarz["cr_g_nights"]) == {"2026-10-11"}
    assert sum(stolarz["cr_g_nights"].values()) == pytest.approx(stolarz["cr_games"], abs=0.02)


def test_waiver_goalie_starts_come_from_the_nights_after_he_clears(monkeypatch, tmp_path):
    """Clearing waivers with one of his team's two games left, a goalie keeps only that night's start chance, and his
    expected games are that chance, not half his chances over both nights (handoff 492: Askarov 1.02 vs 0.51)."""
    from datetime import datetime, timezone
    monkeypatch.setattr(rating.requests, "Session", lambda: FakeSession())
    monkeypatch.setattr(rating, "INJURY_LOG", tmp_path / "injury_log.jsonl")
    monkeypatch.setattr(rating, "utcnow", lambda: datetime(2026, 10, 9, 16, tzinfo=timezone.utc))
    woll = dict(espn(111, "Joseph Woll", "TOR", "G", games_left=2), owner="other", today_start="2026-10-09T23:00:00Z")
    stolarz = dict(espn(112, "Anthony Stolarz", "TOR", "G", games_left=1), owner="waivers", today_start=None)
    monkeypatch.setattr(rating, "utcnow", lambda: datetime(2026, 10, 8, 16, tzinfo=timezone.utc))
    woll["games_left"], woll["today_start"] = 2, None
    rating.add_ratings([woll, stolarz], 2027, TODAY - timedelta(days=1), MONDAY, [])  # Oct 9 and 11 still ahead
    assert set(stolarz["cr_g_nights"]) == {"2026-10-11"}
    assert sum(stolarz["cr_g_nights"].values()) == pytest.approx(stolarz["cr_games"], abs=0.02)
    assert sum(woll["cr_g_nights"].values()) == pytest.approx(woll["cr_games"], abs=0.02)


def test_win_prob_removes_the_margin():
    assert rating.win_prob(-110, -110) == pytest.approx(0.5)
    fav = rating.win_prob(-200, 170)
    assert 0.62 < fav < 0.67
    assert rating.win_prob(170, -200) == pytest.approx(1 - fav)


def odds_game(home, away, home_ml, away_ml, start="2026-10-09T23:00:00Z"):
    return {"start_utc": start, "home": {"team": home, "MONEY_LINE_2_WAY": home_ml}, "away": {"team": away, "MONEY_LINE_2_WAY": away_ml}}


def test_line_win_probs_skips_started_and_other_days():
    from datetime import datetime, timezone
    odds = {"games": [odds_game("TOR", "BOS", -200, 170),
                      odds_game("MTL", "OTT", -110, -110, start="2026-10-09T15:00:00Z"),  # already started
                      odds_game("NYR", "NJD", -110, -110, start="2026-10-10T23:00:00Z")]}  # tomorrow
    probs = rating.line_win_probs(odds, TODAY, now=datetime(2026, 10, 9, 16, tzinfo=timezone.utc))
    assert set(probs) == {"TOR", "BOS"} and probs["TOR"] > 0.6


def test_tonights_line_prices_the_goalie_start(monkeypatch, tmp_path):
    from datetime import datetime, timezone
    monkeypatch.setattr(rating.requests, "Session", lambda: FakeSession())
    monkeypatch.setattr(rating, "INJURY_LOG", tmp_path / "injury_log.jsonl")
    monkeypatch.setattr(rating, "utcnow", lambda: datetime(2026, 10, 9, 16, tzinfo=timezone.utc))
    monkeypatch.setattr(rating, "team_strength", lambda s, season: {})  # isolate the line from schedule pricing
    starters = [{"date": "2026-10-09", "games": [{"team": "TOR", "goalie": "Anthony Stolarz", "status": "Confirmed"}]}]
    out = {}
    for name, odds in (("none", None), ("fav", {"games": [odds_game("TOR", "BOS", -250, 210)]})):
        players = [espn(112, "Anthony Stolarz", "TOR", "G"), espn(113, "Jeremy Swayman", "BOS", "G")]
        rating.add_ratings(players, 2027, TODAY, MONDAY, starters, odds)
        out[name] = {p["name"]: p for p in players}
    assert "line" not in out["none"]["Anthony Stolarz"]["cr_why"]
    assert out["fav"]["Anthony Stolarz"]["cr_why"]["line"]["win_prob"] > 0.65
    assert out["fav"]["Anthony Stolarz"]["cr"] > out["none"]["Anthony Stolarz"]["cr"]
    assert out["fav"]["Jeremy Swayman"]["cr"] < out["none"]["Jeremy Swayman"]["cr"]
    # games left are unchanged; only points per start moves
    assert out["fav"]["Jeremy Swayman"]["cr_games"] == out["none"]["Jeremy Swayman"]["cr_games"]


def mp(gp, goals, ixg, assists, tm_goals, tm_xg, **kw):
    return {"gp": gp, "goals": goals, "ixg": ixg / gp, "assists": assists, "tm_goals": tm_goals, "tm_xg": tm_xg,
            "shots": 2.5 * gp, "hits": gp, "blocks": 0.5 * gp, **kw}


def test_expected_fp_and_luck_note():
    # scored on chances worth half as many goals: running hot
    hot = rating.expected_fp(mp(20, 12, 6, 10, 20, 20), None, False)
    assert hot["fpg"] > hot["xfpg"] and hot["luck"] == "hot"
    cold = rating.expected_fp(mp(20, 2, 8, 6, 12, 25), None, False)
    assert cold["luck"] == "cold"
    even = rating.expected_fp(mp(20, 6, 6, 10, 20, 20), None, False)
    assert "luck" not in even and abs(even["fpg"] - even["xfpg"]) < LUCK_TOL
    assert "luck" not in rating.expected_fp(mp(8, 12, 3, 10, 20, 20), None, False)  # too few games to say
    assert rating.expected_fp(None, None, False) is None


LUCK_TOL = 0.15


def test_early_season_backup_not_written_off():
    """One opening-night start shouldn't read as a 100/0 split (findings section 41)."""
    model = rating.Model()
    dates = ["2026-10-09", "2026-10-11", "2026-10-13", "2026-10-15"]
    prev = {1: 50, 2: 32}
    early = rating.goalie_starts(model, "TOR", [1, 2], {"TOR": [("2026-10-07", 1)]}, prev, dates, TODAY)
    assert early[2] > 0.8  # the backup still gets about a third of the next 4
    # from the 10th game on, the shrink is gone and recent starts decide
    hist = [(f"2026-09-{d:02d}", 1) for d in range(10, 20)]
    late = rating.goalie_starts(model, "TOR", [1, 2], {"TOR": hist}, prev, dates, TODAY)
    assert late[2] < early[2]


def test_early_season_goalie_rules(monkeypatch):
    """Handoffs 731 and 733: a summer mover who isn't the no. 1 starts the next game less often while the team has played
    16 or fewer; the opening-night starter starts it more often in the team's first 2 games, not on night 2 of a
    back-to-back."""
    model = rating.Model()
    assert rating.OFFSEASON_MOVER_NEXT_LOGIT < 0 and rating.OPENING_STARTER_LOGIT > 0 and rating.SEASON_SHARE_K == 15
    nxt = ["2026-10-14"]
    def next_game(hist, dates=nxt, **kw):
        return rating.goalie_starts(model, "TOR", [1, 2], {"TOR": hist}, {1: 50, 2: 32}, dates, date(2026, 10, 14), **kw)
    three = [("2026-10-08", 1), ("2026-10-10", 1), ("2026-10-12", 2)]
    assert next_game(three, off_movers={2})[2] < next_game(three)[2]
    assert next_game(three, off_movers={1})[1] == next_game(three)[1]  # not the no. 1's
    late = [(f"2026-09-{d:02d}", 1 if d % 3 else 2) for d in range(1, 30, 2)] + three
    assert next_game(late, off_movers={2})[2] == next_game(late)[2]  # past the team's 16th game
    two = [("2026-10-10", 1), ("2026-10-12", 2)]
    on, b2b = next_game(two)[1], next_game([("2026-10-10", 1), ("2026-10-13", 2)])[1]
    monkeypatch.setattr(rating, "OPENING_STARTER_LOGIT", 0.0)
    assert on > next_game(two)[1]
    assert b2b == next_game([("2026-10-10", 1), ("2026-10-13", 2)])[1]  # night 2 of a back-to-back


def test_sat_last_game_drops_dress_chance():
    """A regular who sat the team's last game plays far fewer games next week (correlation research section 6)."""
    model = rating.Model()
    team = list(range(1, 13))
    def chance(played):
        gl = [{"game": g, "team": "TOR", "toi": 16.0, "date": f"2026-10-{g:02d}"} for g in played]
        f = {"dressed3": sum(g in played for g in team[-3:]) / 3, "dressed10": sum(g in played for g in team[-10:]) / 10,
             "std_toi": 16.0, "is_D": 0.0}
        return model.dress_logit(rating.dress_features(gl, "TOR", team, f, date(2026, 10, 13)))
    regular, sat_last = chance(team), chance(team[:-1])
    assert regular > 0.85 and sat_last < regular - 0.25
    assert chance(team[:-4]) < sat_last  # out longer, less likely still


def test_usage_times_efficiency_rewards_more_ice_time():
    mu = rating.Model().sk["ux_means"]
    f = {"std_gp": 10, "prev_gp": 82, "std_toi": 18, "prev_toi": 18, "std_pptoi": 2, "prev_pptoi": 2, "l5_pptoi": 2,
         "std_goals": 0.4, "prev_goals": 0.4, "std_assists": 0.5, "prev_assists": 0.5, "std_points": 0.9, "prev_points": 0.9,
         "std_ppPoints": 0.3, "prev_ppPoints": 0.3, "std_shots": 3, "prev_shots": 3, "std_hits": 1, "prev_hits": 1,
         "std_blockedShots": 0.5, "prev_blockedShots": 0.5, "std_ixg": 0.35, "prev_ixg": 0.35, "std_fp": 2.0, "prev_fp": 2.0}
    more, less = rating.ux_features({**f, "l5_toi": 21}, "F", mu), rating.ux_features({**f, "l5_toi": 15}, "F", mu)
    assert all(more[k] >= less[k] > 0 for k in more) and more["sx_ux"] > less["sx_ux"]
    assert rating.ux_features({"std_gp": 0}, "F", mu)["sx_ux"] is None


def test_week_luck_and_role_inputs():
    f = {"std_gp": 10, "std_goals": 0.2, "std_ixg": 0.4, "prev_goals": 0.5, "prev_ixg": 0.3, "std_shots": 3.0,
         "last_toi": 19.0, "l10_toi": 16.0, "r1_top_line": 1.0, "std_top_line": 0.25, "r1_pp1": 0.0, "std_pp1": 0.9}
    x = rating.week_extras(f)
    assert x["luck_neg"] == pytest.approx(0.1) and x["luck_pos"] == 0  # 0.2 below xG, half weight at 10 games
    assert x["luck_posp"] == pytest.approx(0.2) and x["luck_negp"] == 0
    assert x["luck_sh"] == pytest.approx(0.3)
    assert x["j1_up"] == pytest.approx(3.0) and x["j1_dn"] == 0
    assert x["new_top"] == pytest.approx(0.75) and x["new_pp1"] == 0
    blank = rating.week_extras({"std_gp": 0})
    assert all(blank[k] is None for k in ("luck_neg", "luck_negp", "luck_sh", "j1_up", "new_top"))  # left to the training means
    assert all(blank[k] == 0 for k in ("ag_y", "ag_o", "r_ml", "r_orun", "r_back_fp"))  # unknown age reads 27; no absence
    back = rating.week_extras({"age_m": 21.5, "missed_last": 1.0, "out_run": 14.0, "std_fp": 2.0, "sx_fp": 1.5})
    assert back["ag_y"] == pytest.approx(2.5) and back["ag_o"] == 0 and rating.week_extras({"age_m": 33})["ag_o"] == 4
    assert back["r_orun"] == 10 and back["r_orun_fp"] == 20 and back["r_ml_fp"] == 2 and back["r_ml_sx"] == 1.5


def test_lineup_context_missed_run():
    team = ["g1", "g2", "g3", "g4", "g5"]
    gl = lambda games: [{"game": x, "team": "TOR", "pos": "C", "toi": 15.0, "pptoi": 1.0} for x in games]
    ctx = rating.lineup_context({1: gl(["g1", "g2"]), 2: gl(["g1", "g2", "g3", "g5"]), 3: gl(team)}, {"TOR": team})
    assert (ctx[1]["out_run"], ctx[1]["back_last"], ctx[1]["missed_last"]) == (3, 0, 1)
    assert (ctx[2]["out_run"], ctx[2]["back_last"]) == (0, 1)
    assert (ctx[3]["out_run"], ctx[3]["back_last"]) == (0, 0)


def test_no_game_yet_uses_last_seasons_role():
    """A skater with no game yet this season takes his last-game inputs from last season, not the training means
    (findings 291 (2), regression of findings 213)."""
    prev = {r: 1.0 for r in rating.GAME_RATES} | {"gp": 80, "toi": 22.5, "pptoi": 3.1, "shtoi": 1.4, "pp_rank": 2,
                                                  "toi_rank": 1, "pp1": 1.0, "top_line": 1.0, "pp_share": 0.95}
    f = rating.skater_features([], prev, None, None, ["g1"])
    assert (f["last_toi"], f["toi_l3"], f["pp_l1"], f["pp_l3"]) == (22.5, 22.5, 3.1, 3.1)
    assert (f["r1_pp1"], f["r3_top_line"], f["r1_toi_rank"], f["r1_pp_share"], f["sh_l5"]) == (1.0, 1.0, 1, 0.95, 1.4)
    rates = {1: {"pos": "C", "gp": 80, "toi": 20.0, "pptoi": 4.0}, 2: {"pos": "D", "gp": 82, "toi": 24.0, "pptoi": 2.0}}
    rating.prev_ranks(rates, {1: "TOR", 2: "TOR"})
    assert rates[1]["pp_share"] == 1.0 and rates[2]["pp_share"] == 0.5


@pytest.mark.usefixtures("whole_goalie_nights")
def test_injured_starter_hands_starts_to_backup(monkeypatch):
    """An injured no. 1's games go to his partner (findings section 48)."""
    monkeypatch.setattr(rating, "UNTAGGED_START_CAP", 1.0)  # the untagged-goalie cap (944) has its own test
    monkeypatch.setattr(rating, "UNTAGGED_ONE_DAY_OFF_CAP", 1.0)
    model = rating.Model()
    hist = [(f"2026-10-{d:02d}", 1 if i % 4 else 2) for i, d in enumerate(range(1, 21, 2))]
    dates = ["2026-10-22", "2026-10-24", "2026-10-26", "2026-10-28"]
    healthy = rating.goalie_starts(model, "TOR", [1, 2], {"TOR": hist}, {1: 50, 2: 32}, dates, date(2026, 10, 22))
    hurt = rating.goalie_starts(model, "TOR", [1, 2], {"TOR": hist}, {1: 50, 2: 32}, dates, date(2026, 10, 22), injury={1: 0.0})
    assert healthy[1] > healthy[2]
    assert hurt[1] == 0 and hurt[2] == pytest.approx(4.0)


def test_call_up_with_week_starts_keeps_a_season_share():
    """A healthy call-up with no starts and no prior whom the Week expects to start keeps a Season share above 0 while the
    starter is out (rule G4, Nabokov COL Dec 7)."""
    model = rating.Model()
    hist = [(f"2026-10-{d:02d}", 1 if i % 4 else 2) for i, d in enumerate(range(1, 21, 2))]
    dates = ["2026-10-22", "2026-10-24", "2026-10-26", "2026-10-28"]
    sea = {}
    exp = rating.goalie_starts(model, "TOR", [1, 2, 3], {"TOR": hist}, {1: 50, 2: 32}, dates, date(2026, 10, 22),
                               season_share=sea, injury={1: 0.0})
    assert exp[3] > 0
    assert 0 < sea[3] <= rating.GOALIE_SEASON_FLOOR
    assert sea[2] > sea[3]


def test_no1_rests_on_back_to_backs_still_ahead(monkeypatch):
    """The no. 1 is counted for fewer starts on a back-to-back still ahead, and slightly more on his ordinary nights
    (findings 231, handoffs 133 and 190)."""
    model = rating.Model()
    hist = [(f"2026-10-{d:02d}", 1 if i % 4 else 2) for i, d in enumerate(range(1, 21, 2))]
    pair, spaced = ["2026-10-23", "2026-10-24"], ["2026-10-23", "2026-10-25"]
    def starts(dates, on):
        if not on:
            monkeypatch.setattr(rating, "B2B_AHEAD_NIGHT1", 0.0)
            monkeypatch.setattr(rating, "B2B_AHEAD_NIGHT2_NEXT", 0.0)
            monkeypatch.setattr(rating, "NO1_ORDINARY_LOGIT", 0.0)
        out = rating.goalie_starts(model, "TOR", [1, 2], {"TOR": hist}, {1: 50, 2: 32}, dates, date(2026, 10, 22))
        monkeypatch.undo()
        return out[1]
    assert starts(pair, True) < starts(pair, False)
    assert starts(spaced, True) > starts(spaced, False)


def test_no1_back_in_net_after_resting_night_2(monkeypatch):
    """The no. 1 started night 1 and the backup takes night 2: the game after goes back to the no. 1 (handoff 223)."""
    model = rating.Model()
    hist = [(f"2026-10-{d:02d}", 1 if i % 4 else 2) for i, d in enumerate(range(1, 21, 2))] + [("2026-10-21", 1)]
    dates = ["2026-10-22", "2026-10-24"]  # night 2 tomorrow, then the game after it
    def third(v):
        monkeypatch.setattr(rating, "AFTER_NO1_REST_OTHER_LOGIT", v)
        nights = {}
        rating.goalie_starts(model, "TOR", [1, 2], {"TOR": hist}, {1: 50, 2: 32}, dates, date(2026, 10, 22), by_date=nights)
        return nights
    on, off = third(-1.0), third(0.0)
    assert on[1]["2026-10-24"] > off[1]["2026-10-24"]
    assert on[1]["2026-10-22"] == pytest.approx(off[1]["2026-10-22"])  # night 2 itself is unchanged


def test_rest_of_season_dress_share():
    """Season rating availability: a regular plays most of the rest of the season, a player out 10 games much less,
    but more than zero (findings section 56)."""
    model = rating.Model()
    team = list(range(1, 21))
    def share(played):
        gl = [{"game": g, "team": "TOR", "toi": 17.0, "date": f"2026-11-{g:02d}"} for g in played]
        f = {"dressed3": sum(g in played for g in team[-3:]) / 3, "dressed10": sum(g in played for g in team[-10:]) / 10,
             "std_toi": 17.0, "l5_toi": 17.0, "std_pptoi": 2.0, "is_D": 0.0}
        df = rating.dress_features(gl, "TOR", team, f, date(2026, 11, 21))
        x = rating.season_dress_features(gl, "TOR", team, f, df, {"gp": 80}, 2.0, model.season_lr["markov"])
        return model.season_dress(x)
    regular, hurt = share(team), share(team[:10])
    assert regular > 0.85 and 0.05 < hurt < regular - 0.2


def test_injury_caps_and_notes():
    """OUT and IR skaters keep a small chance to dress unless the note says it's a long absence (findings section 58)."""
    assert rating.SKATER_INJURY_CAP["OUT"] == 0.35 and rating.SKATER_INJURY_CAP["INJURY_RESERVE"] == 0.15
    assert rating.SKATER_INJURY_CAP["DAY_TO_DAY"] == 0.5 and rating.SKATER_INJURY_CAP["SUSPENSION"] == 0
    day = date(2026, 10, 9)
    note = lambda short, long_="": rating.injury_note({"short": short, "long": long_, "date": "2026-10-08T12:00Z"}, day)
    assert not note("Smith (lower body) won't play Thursday.")["long"]
    assert note("Smith (knee) is expected to miss 4-6 weeks.")["long"]
    assert not note("Smith (illness) is expected to miss a few days.")["long"]
    assert note("Smith was placed on long-term injured reserve.")["long"]
    assert note("Smith will miss the remainder of the season.")["season"]
    assert not note("Smith returned to practice.", "He had surgery last summer.")["long"]  # recaps don't count
    assert rating.usually_back("OUT", True, None) == {"games": "2"}  # missed a game already (handoff 671)
    assert rating.usually_back("OUT", False, None) == {"games": "4"}
    assert rating.usually_back("DAY_TO_DAY", False, None) == {"games": "0-1"}
    assert rating.usually_back("OUT", True, note("Smith is expected to miss 4-6 weeks."))["days"] == 34


def test_idle_cap_grades_by_days_since_last_game():
    assert [rating.idle_cap(d) for d in (15, 21, 22, 35, 36, 80)] == [0.5, 0.5, 0.2, 0.2, 0.1, 0.1]


def test_rest_of_week_goalie_starts_priced_by_schedule(run):
    """TOR is stronger and at home in every game, so its starts are worth more than BOS's (findings section 70)."""
    by_name, _, _ = run
    assert by_name["Joseph Woll"]["cr_why"]["sched"] > 0 > by_name["Jeremy Swayman"]["cr_why"]["sched"]


def test_same_name_teammates_and_nicknames_match(run):
    """Vancouver's two Elias Petterssons split by position, and ESPN's "Zack" finds the NHL's "Zachary" (findings 112)."""
    by_name, _, _ = run
    assert by_name["Elias Pettersson"]["nhl_id"] == 5 and by_name["Elias N. Pettersson"]["nhl_id"] == 6
    assert by_name["Zack Bolduc"]["nhl_id"] == 7
    assert not by_name["Not A Real Player"]["cr_matched"]


def test_nickname_needs_same_team_and_last_name():
    index = {"zachary bolduc": {7: ("BOS", "R")}, "zach smith": {8: ("BOS", "C")}}
    assert rating.nickname_cands(index, "Zack Bolduc", "BOS") == {7: ("BOS", "R")}
    assert rating.nickname_cands(index, "Zack Bolduc", "TOR") == {}
    assert rating.nickname_cands(index, "Mike Bolduc", "BOS") == {}


def test_unplayed_regulars_keep_a_season_share(run):
    """A suspended regular takes the short-injury share and a healthy regular who hasn't played his row of the unplayed table, not the idle cap (findings 118, 350 (1))."""
    by_name, _, _ = run
    for name, share in (("Brad Marchand", rating.PRESEASON_INJURED["short"]), ("Ryan Spooner", rating.unplayed_share(80, 4))):
        p = by_name[name]
        assert p["cr_why"]["gp"] == 0
        assert p["cr_season"] == pytest.approx(p["cr_why"]["season_fpg"] * share, abs=0.01)


def test_goalie_new_team_starts_rise():
    """A goalie who started for another team this season and has 1-3 starts for this one gets +1.0 on his start
    logit; with more starts here, or no other team, nothing changes (findings 156)."""
    model = rating.Model()
    hist = [(f"2026-10-{d:02d}", 1 if i % 4 else 2) for i, d in enumerate(range(1, 21, 2))]  # goalie 2: 3 starts

    def p2(movers):
        p = {}
        out = rating.goalie_starts(model, "TOR", [1, 2], {"TOR": hist}, {1: 50, 2: 32}, ["2026-10-22", "2026-10-24"],
                                   date(2026, 10, 22), today_p=p, movers=movers)
        return p[2], out
    base, out0 = p2(set())
    moved, out1 = p2({2})
    assert moved > base + 0.05
    assert out1[1] + out1[2] == pytest.approx(out0[1] + out0[2])  # still one starter per game
    assert p2({1})[0] == pytest.approx(base)  # goalie 1 has 7 starts here: past the first few


def test_goalie_new_team_season_share_counts_from_arrival():
    """A goalie who came from another team has his Season start share counted from his first start here, not over
    the team's whole season; other goalies' shares are unchanged (findings 157)."""
    model = rating.Model()
    hist = [(f"2026-10-{d:02d}", 1 if i < 6 else (2 if i % 2 else 1)) for i, d in enumerate(range(1, 21, 2))]  # 2 arrives at game 7

    def shares(movers):
        sh = {}
        rating.goalie_starts(model, "TOR", [1, 2], {"TOR": hist}, {1: 50, 2: 32}, ["2026-10-22"], date(2026, 10, 22),
                             season_share=sh, movers=movers)
        return sh
    base, moved = shares(set()), shares({2})
    assert sum(base.values()) == pytest.approx(rating.SEASON_SHARE_SCALE, abs=0.05)  # ~6% of starts go to goalies not here yet
    assert moved[2] > base[2] + 0.05
    assert moved[1] == pytest.approx(base[1])


@pytest.mark.usefixtures("whole_goalie_nights")
def test_departed_goalie_takes_no_starts():
    """A goalie in the team's recent starts who is no longer on its roster gets none of its starts; with no roster
    the recent starters stand in (findings 160)."""
    model = rating.Model()
    hist = [(f"2026-10-{d:02d}", 1 if i % 3 else 2) for i, d in enumerate(range(1, 21, 2))]
    dates = ["2026-10-22", "2026-10-24"]
    out = rating.goalie_starts(model, "TOR", [1, 3], {"TOR": hist}, {1: 50, 2: 32, 3: 10}, dates, date(2026, 10, 22))
    assert 2 not in out and sum(out.values()) == pytest.approx(2)
    assert 2 in rating.goalie_starts(model, "TOR", [], {"TOR": hist}, {1: 50, 2: 32}, dates, date(2026, 10, 22))


def test_last_start_result_shifts_the_next_games(monkeypatch):
    """A bad start (5+ against, or pulled after 3+) lowers the starter's chance in the next game and a little in
    the one after; a win raises it and a loss lowers it in the next game only (findings 131-133)."""
    monkeypatch.setattr(rating, "NO1_ORDINARY_LOGIT", 0.0)  # this test is about the last-start shifts alone
    monkeypatch.setattr(rating, "LAST6_OTHER_LOGITS", {})  # the history ends 1 1 1 0 1 (findings 246)
    monkeypatch.setattr(rating, "PLAIN_SECOND_LOGIT", 0.0)  # its game-after-next cut is tested on its own (findings 249)
    monkeypatch.setattr(rating, "RESTED_NO1_LOGIT", 0.0)  # its rested-night lift is tested on its own (handoff 363)
    model = rating.Model()
    hist = [(f"2026-10-{d:02d}", 1 if i % 4 else 2) for i, d in enumerate(range(1, 21, 2))]
    dates = ["2026-10-22", "2026-10-24", "2026-10-26"]

    def run(shift, n):
        p = {}
        out = rating.goalie_starts(model, "TOR", [1, 2], {"TOR": hist}, {1: 50, 2: 32}, dates[:n], date(2026, 10, 22),
                                   today_p=p, last_start=(1, shift) if shift else None)
        return p[1], out

    bad = rating.last_start_shift({"ga": 5, "toi": 3600, "wins": 0, "losses": 1, "otl": 0})
    win = rating.last_start_shift({"ga": 2, "toi": 3600, "wins": 1, "losses": 0, "otl": 0})
    loss = rating.last_start_shift({"ga": 2, "toi": 3600, "wins": 0, "losses": 0, "otl": 1})
    assert bad == (rating.BAD_START_LOGIT, rating.BAD_START_LOGIT_2)
    assert win == (rating.WIN_LOGIT, 0.0) and loss == (rating.LOSS_LOGIT, 0.0)
    # a full-game loss is cut deeper the more he let in, short of a bad start (findings 225)
    graded = [rating.last_start_shift({"ga": ga, "toi": 3600, "wins": 0, "losses": 1, "otl": 0})[0] for ga in (2, 3, 4)]
    assert graded[0] > graded[1] > graded[2] > bad[0]
    # a 3-4 goal loss also lowers his game after next (handoff 625); 2 against doesn't
    assert [rating.last_start_shift({"ga": ga, "toi": 3600, "wins": 0, "losses": 1, "otl": 0})[1] for ga in (2, 3, 4)] \
        == [0.0, rating.LOSS_34_LOGIT_2, rating.LOSS_34_LOGIT_2]
    shutout = rating.last_start_shift({"ga": 0, "toi": 3600, "wins": 1, "losses": 0, "otl": 0})
    hurt = rating.last_start_shift({"ga": 1, "toi": 1500, "wins": 0, "losses": 0, "otl": 0})
    assert shutout[0] > win[0] and hurt[0] < bad[0]
    p_ok, ok = run(None, 1)
    p_bad, b1 = run(bad, 1)
    p_win, _ = run(win, 1)
    p_loss, _ = run(loss, 1)
    assert p_bad < p_loss < p_ok < p_win < run(shutout, 1)[0]
    assert run(hurt, 1)[0] < 0.6 * p_bad  # a starter who left without a decision (hurt) starts next far less often
    assert b1[1] + b1[2] == pytest.approx(ok[1] + ok[2])  # the team still has one starter per game
    # two games: the bad start also costs a little in the second; a win or loss costs nothing there
    _, ok2 = run(None, 2)
    _, bad2 = run(bad, 2)
    _, win2 = run(win, 2)
    _, next_only2 = run((rating.BAD_START_LOGIT, 0.0), 2)
    assert bad2[1] < next_only2[1] - 0.01 and ok2[1] > bad2[1]
    assert win2[1] - ok2[1] == pytest.approx(run(win, 1)[1][1] - ok[1], abs=0.05)
    assert rating.bad_start({"ga": 5, "toi": 3600}) and rating.bad_start({"ga": 3, "toi": 2000})
    assert not rating.bad_start({"ga": 3, "toi": 3600}) and not rating.bad_start({"ga": 2, "toi": 1200})


def test_goalie_who_left_without_a_decision_stays_out_all_week(monkeypatch):
    """The no-decision cut lasts past the next game, and ends once Daily Faceoff confirms him (findings 164)."""
    monkeypatch.setattr(rating, "PLAIN_SECOND_LOGIT", 0.0)  # its game-after-next cut is tested on its own (findings 249)
    monkeypatch.setattr(rating, "LAST6_OTHER_LOGITS", {})  # the history ends 1 1 1 0 1 (findings 246)
    model = rating.Model()
    hist = [(f"2026-10-{d:02d}", 1 if i % 4 else 2) for i, d in enumerate(range(1, 21, 2))]
    dates = ["2026-10-22", "2026-10-24", "2026-10-26", "2026-10-28"]
    hurt = rating.last_start_shift({"ga": 1, "toi": 1500, "wins": 0, "losses": 0, "otl": 0})
    assert len(hurt) >= 7 and all(z < -1 for z in hurt)

    def per_game(shift, confirmed=None):
        out = []
        for n in range(1, len(dates) + 1):
            e = rating.goalie_starts(model, "TOR", [1, 2], {"TOR": hist}, {1: 50, 2: 32}, dates[:n], date(2026, 10, 22),
                                     confirmed=confirmed, last_start=(1, shift) if shift else None)
            out.append(e[1] - sum(out))
        return out

    ok, out, next_only = per_game(None), per_game(hurt), per_game((rating.NO_DECISION_LOGIT, 0.0))
    assert all(o < k - 0.2 for o, k in zip(out, ok))
    assert all(o < n - 0.15 for o, n in zip(out[1:], next_only[1:]))  # not just the next game
    def season(shift, confirmed=None):
        sea = {}
        rating.goalie_starts(model, "TOR", [1, 2], {"TOR": hist}, {1: 50, 2: 32}, dates, date(2026, 10, 22),
                             confirmed=confirmed, season_share=sea, last_start=(1, shift) if shift else None)
        return sea
    assert season(hurt)[1] == pytest.approx(rating.NO_DECISION_SEASON * season(None)[1])  # Season share too (findings 167)
    # the share he loses goes to his partner, so the team's shares still add up (findings 217)
    assert season(hurt)[2] == pytest.approx(season(None)[2] + (1 - rating.NO_DECISION_SEASON) * season(None)[1])
    assert season(hurt, {"2026-10-24": 1})[1] == season(None)[1]
    back = per_game(hurt, confirmed={"2026-10-24": 1})
    assert back[1] == 1.0 and all(b > o + 0.1 for b, o in zip(back[2:], out[2:]))  # confirmed back in net: the cut ends


def test_goalie_who_came_on_in_relief_starts_more(monkeypatch):
    """A goalie who relieved in the team's last game gets +1.2 next game, +0.9 later, +0.5 more with 0-3 of the last 20
    starts (findings 170); a confirmation still overrides; with no roster he is still a candidate."""
    model = rating.Model()
    hist = [(f"2026-10-{d:02d}", 1 if i % 4 else 2) for i, d in enumerate(range(1, 21, 2))]
    dates = ["2026-10-22", "2026-10-24", "2026-10-26"]

    def run(goalies, relief=(), confirmed=None):
        p = {}
        e = rating.goalie_starts(model, "TOR", goalies, {"TOR": hist}, {1: 50, 2: 32, 3: 2}, dates, date(2026, 10, 22),
                                 confirmed=confirmed, today_p=p, relief=relief)
        return p, e
    (p0, e0), (p1, e1) = run([1, 2]), run([1, 2], relief={2})
    assert p1[2] > p0[2] + 0.1 and e1[2] > e0[2] + 0.3 and e1[1] + e1[2] == pytest.approx(e0[1] + e0[2])
    (q0, f0), (q1, f1) = run([1, 2, 3]), run([1, 2, 3], relief={3})  # a third goalie with no starts relieved
    assert q1[3] > 3 * q0[3] and f1[3] > 2.5 * f0[3]
    monkeypatch.setattr(rating, "RELIEF_RARE_LOGIT", 0.0)
    assert run([1, 2, 3], relief={3})[0][3] < q1[3]
    assert run([1, 2, 3], relief={3}, confirmed={"2026-10-22": 1})[0][3] == 0.0
    assert 3 in run([], relief={3})[1]  # no roster: the reliever is still a candidate


@pytest.mark.usefixtures("whole_goalie_nights")
def test_later_games_are_softened(monkeypatch):
    """Start chances two or more games ahead are pulled toward an even split; the next game is not (findings 134)."""
    monkeypatch.setattr(rating, "UNTAGGED_START_CAP", 1.0)  # the untagged-goalie caps (944, 945) have their own test
    monkeypatch.setattr(rating, "UNTAGGED_ONE_DAY_OFF_CAP", 1.0)
    model = rating.Model()
    hist = [(f"2026-10-{d:02d}", 1 if i % 6 else 2) for i, d in enumerate(range(1, 21, 2))]
    dates = ["2026-10-22", "2026-10-24", "2026-10-26", "2026-10-28"]

    def run(n):
        return rating.goalie_starts(model, "TOR", [1, 2], {"TOR": hist}, {1: 60, 2: 22}, dates[:n], date(2026, 10, 22))

    soft1, soft4 = run(1), run(4)
    monkeypatch.setattr(rating, "LATER_GAME_TEMP", 1.0)
    hard1, hard4 = run(1), run(4)
    assert soft1[1] == pytest.approx(hard1[1])  # the next game is unchanged
    assert hard4[1] > 2.5 and soft4[1] < hard4[1]  # a clear no. 1 gets fewer of the later starts
    assert soft4[1] + soft4[2] == pytest.approx(4)  # still one starter per game


def test_healthy_scratch_comes_back_more_often(monkeypatch, tmp_path):
    """A skater on the last game's healthy-scratch list gets +0.5 on his dress logit; one who missed it but isn't on
    the list doesn't; if the list can't be read, missing the game with no ESPN injury counts (findings 153)."""
    monkeypatch.setattr(rating, "INJURY_LOG", tmp_path / "injury_log.jsonl")
    monkeypatch.setattr(rating, "BOOST_WEEK_W", 0.0)  # the shift on its own, without the weekly boosted model over it
    monkeypatch.setattr(rating, "SCRATCH_LAST_RESULT_BY_GAME", {"win": (0.0,), "other": (0.0,)})  # ... and without the last-result lift (handoff 354)
    def mcavoy(injury=None, **kw):
        fake = FakeSession(**kw)
        monkeypatch.setattr(rating.requests, "Session", lambda: fake)
        players = [espn(104, "Charlie McAvoy", "BOS", "D", injury=injury), espn(101, "Auston Matthews", "TOR", "C")]
        rating.add_ratings(players, 2027, TODAY, MONDAY)
        return players[0]
    listed, unlisted, no_list = mcavoy(), mcavoy(scratched=()), mcavoy(rail_ok=False)
    # half the old logit since it moved after the boosted Week model (handoff 516)
    assert listed["sat_last"] and listed["cr_dress_next"] > unlisted["cr_dress_next"] + 0.02
    assert no_list["cr_dress_next"] == listed["cr_dress_next"]
    assert listed["cr_games"] > unlisted["cr_games"]
    base = rating.dress_by_game(0.25, 3, True, 1.0)
    up = rating.dress_by_game(0.25, 3, True, 1.0, rating.SCRATCH_LOGIT["F"])
    assert all(b < u for b, u in zip(base, up)) and max(rating.dress_by_game(0.9, 3, True, 0.3, rating.SCRATCH_LOGIT["F"])) <= 0.3


def test_scratched_defenseman_early_in_the_season_keeps_more_season_share(monkeypatch, tmp_path):
    """Handoff 729: a defenseman on the healthy-scratch list early in the season dresses for more of the rest of it than the
    Season share says: + 0.8 x min(k, 5)/5 on the Season logit, fading to 0 at the team's 20th game. Not when the list
    doesn't have him, and never for forwards."""
    monkeypatch.setattr(rating, "INJURY_LOG", tmp_path / "injury_log.jsonl")
    def mcavoy(injury=None, **kw):
        fake = FakeSession(**kw)
        monkeypatch.setattr(rating.requests, "Session", lambda: fake)
        players = [espn(104, "Charlie McAvoy", "BOS", "D", injury=injury), espn(101, "Auston Matthews", "TOR", "C")]
        rating.add_ratings(players, 2027, TODAY, MONDAY)
        return players[0]
    assert rating.SEASON_SCRATCH_D_LOGIT > 0 and rating.SEASON_SCRATCH_D_GAMES == 20
    on, off = mcavoy()["cr_season"], mcavoy(scratched=())["cr_season"]
    monkeypatch.setattr(rating, "SEASON_SCRATCH_D_LOGIT", 0.0)
    assert on > mcavoy()["cr_season"] + 0.01  # sat game 3 as a scratch: k = 1, 4 team games in
    assert off == mcavoy(scratched=())["cr_season"]
    # the NHL's scratch list names the injured too, and they get the lift as measured (handoff 730)
    flat = mcavoy(injury="DAY_TO_DAY")["cr_season"]
    monkeypatch.setattr(rating, "SEASON_SCRATCH_D_LOGIT", 0.8)
    assert mcavoy(injury="DAY_TO_DAY")["cr_season"] > flat + 0.01
    tg = list(range(10))
    look = lambda x: {7} if x in (6, 8, 9) else set()
    assert rating.scratch_streak(tg, {0, 1, 2, 3, 4}, look, 7) == 3  # out games 5-9, scratched in 6, 8 and 9
    assert rating.scratch_streak(tg, set(range(9)), look, 7) == 1 and rating.scratch_streak(tg, set(tg), look, 7) == 0
    assert rating.scratch_streak(tg, {0}, lambda x: {7}, 7) == 5  # only the absence's last 5 games are read
    assert rating.scratch_streak(tg, {0}, lambda x: None, 7) == 0  # unreadable lists count as not scratched


def test_skater_who_left_last_game_early_rarely_dresses(monkeypatch, tmp_path):
    """Dressed for the last game but played under 40% of his average ice time: big dress cut for the next games, until
    ESPN flags him; 40-55% a small one for two games (findings 165)."""
    monkeypatch.setattr(rating, "DTD_NEXT_FLOOR", 0.0)  # the day-to-day floor (985) is tested on its own
    monkeypatch.setattr(rating, "TAGGED_LATER_LOGIT", 0.0)  # pins the caps under handoff 936's later-game shift
    monkeypatch.setattr(rating, "DTD_QUIET_LOGIT", 0.0)  # handoff 846's no-news shift aside: the caps on their own
    monkeypatch.setattr(rating, "INJURY_LOG", tmp_path / "injury_log.jsonl")
    def matthews(toi=None, injury=None):
        fake = FakeSession(short_last={1: toi} if toi is not None else None)
        monkeypatch.setattr(rating.requests, "Session", lambda: fake)
        players = [espn(101, "Auston Matthews", "TOR", "C", injury=injury), espn(103, "David Pastrnak", "BOS", "RW")]
        rating.add_ratings(players, 2027, TODAY, MONDAY)
        return players[0]
    full, hurt, short = matthews(), matthews(toi=300), matthews(toi=560)  # usual ~18.5 minutes; 5 and 9.3 last game
    assert not hurt["sat_last"] and hurt["cr_dress_next"] < 0.45 * full["cr_dress_next"]
    assert hurt["cr_dress_next"] < short["cr_dress_next"] < full["cr_dress_next"]
    assert hurt["cr_games"] < full["cr_games"] - 0.5
    monkeypatch.setattr(rating, "LEFT_EARLY_SEASON_LOGIT", 0.0)
    assert hurt["cr_season"] < matthews(toi=300)["cr_season"] - 0.02  # Season dress share is trimmed too (findings 166)
    assert full["cr_season"] == matthews()["cr_season"]
    monkeypatch.setattr(rating, "LEFT_EARLY_SEASON_LOGIT", -0.4)
    # ESPN's DAY_TO_DAY flag takes over from the left-early cut, capped by last game's share of his ice time (findings 176)
    assert matthews(toi=300, injury="DAY_TO_DAY")["cr_dress_next"] == pytest.approx(0.15, abs=0.01)
    assert matthews(toi=800, injury="DAY_TO_DAY")["cr_dress_next"] == pytest.approx(0.5, abs=0.01)
    full = rating.DTD_PLAYED_CAPS[-1][1]  # 0.85 since handoff 630
    assert 0.5 < matthews(injury="DAY_TO_DAY")["cr_dress_next"] <= full
    assert matthews(injury="DAY_TO_DAY")["cr_dress"] <= full
    # OUT after leaving early: 0.15, OUT with full minutes keeps 0.35 (handoff 75)
    assert matthews(toi=300, injury="OUT")["cr_dress_next"] == pytest.approx(rating.OUT_LEFT_EARLY_CAP, abs=0.01)
    assert matthews(injury="OUT")["cr_dress_next"] == pytest.approx(rating.SKATER_INJURY_CAP["OUT"], abs=0.01)
    assert rating.left_early_shifts(5, 18) == rating.LEFT_EARLY_LOGITS[0][1] and rating.left_early_shifts(9, 18)[0] < 0
    assert rating.left_early_shifts(15, 18) == () and rating.left_early_shifts(5, None) == ()
    by = rating.dress_by_game(0.9, 5, False, 1.0, 0.0, (-2.5, -1.8, -1.1))
    assert by[0] < by[1] < by[2] and by[3] == pytest.approx(by[2], abs=0.08)


def test_just_back_in_the_lineup(monkeypatch, tmp_path):
    """Back 1-3 games from a short healthy-scratch spell: sits again more (-0.4); back 1-2 games from a 5+ game absence
    that wasn't mostly scratches: plays more (+0.4) (findings 168)."""
    monkeypatch.setattr(rating, "INJURY_LOG", tmp_path / "injury_log.jsonl")
    monkeypatch.setattr(rating, "BOOST_WEEK_W", 0.0)  # the shift on its own, without the weekly boosted model over it
    def matthews(**kw):
        fake = FakeSession(missed={1: {2}}, **kw)
        monkeypatch.setattr(rating.requests, "Session", lambda: fake)
        players = [espn(101, "Auston Matthews", "TOR", "C"), espn(103, "David Pastrnak", "BOS", "RW")]
        rating.add_ratings(players, 2027, TODAY, MONDAY)
        return players[0]
    rotation, hurt = matthews(scratched=(1, 4)), matthews(scratched=(4,))  # sat game 2 as a scratch / not on the list
    assert not rotation["sat_last"] and rotation["cr_dress_next"] < hurt["cr_dress_next"]
    tg = list(range(10))
    lists = {x: set() for x in tg}
    look = lists.get
    assert rating.comeback_logit(tg, {0, 1, 2, 8, 9}, look, 7) == rating.BACK_INJURY_LOGIT  # back 2 after missing 5
    assert rating.comeback_logit(tg, {0, 1, 2, 7, 8, 9}, look, 7) == 0.0  # back 3: no longer
    assert rating.comeback_logit(tg, {0, 9}, lambda x: {7} if x in (3, 4, 5, 6, 7) else set(), 7) == 0.0  # mostly scratched
    assert rating.comeback_logit(tg, {0, 1, 2, 3, 4, 5, 8, 9}, lambda x: {7}, 7) == rating.BACK_SCRATCH_LOGIT
    assert rating.comeback_logit(tg, {0, 1, 2, 3, 4, 5, 8, 9}, look, 7) == 0.0  # short gap not on the list
    assert rating.comeback_logit(tg, {0, 1, 2, 3, 4, 5, 8, 9}, lambda x: None, 7) == 0.0  # lists unreadable
    assert rating.comeback_logit(tg, {0, 1, 2, 8, 9}, lambda x: None, 7) == rating.BACK_INJURY_LOGIT
    assert rating.comeback_logit(tg, {8, 9}, look, 7) == 0.0 and rating.comeback_logit(tg, set(tg), look, 7) == 0.0


def test_just_traded_skater_dresses_more(monkeypatch, tmp_path):
    """A skater who dressed last game in his first 1-3 games for a new team gets +0.45 on his dress logit; from his
    4th game with the team, nothing (findings 155)."""
    monkeypatch.setattr(rating, "INJURY_LOG", tmp_path / "injury_log.jsonl")
    monkeypatch.setattr(rating, "BOOST_WEEK_W", 0.0)  # the shift on its own, without the weekly boosted model over it
    monkeypatch.setattr(rating, "dressed_any_team", lambda gl, tg, team_games, n: 0.5)  # off the 0.99 ceiling (handoff 717)
    def matthews(moved, logit):
        monkeypatch.setattr(rating, "NEW_TEAM_LOGIT", logit)
        fake = FakeSession(moved={1: moved})
        monkeypatch.setattr(rating.requests, "Session", lambda: fake)
        players = [espn(101, "Auston Matthews", "TOR", "C"), espn(103, "David Pastrnak", "BOS", "RW")]
        rating.add_ratings(players, 2027, TODAY, MONDAY)
        return players[0]["cr_dress_next"]
    assert matthews(2, 0.45) > matthews(2, 0.0)  # 2 games with TOR after 2 with BOS
    def season(logit):
        monkeypatch.setattr(rating, "NEW_TEAM_SEASON_LOGIT", logit)
        fake = FakeSession(moved={1: 2})
        monkeypatch.setattr(rating.requests, "Session", lambda: fake)
        players = [espn(101, "Auston Matthews", "TOR", "C"), espn(103, "David Pastrnak", "BOS", "RW")]
        rating.add_ratings(players, 2027, TODAY, MONDAY)
        return players[0]["cr_season"]
    assert season(0.3) > season(0.0)  # Season rating: 2 games for the new team is within the first 10 (findings 158)
    assert matthews(0, 0.45) == matthews(0, 0.0)  # never moved


def test_traded_before_first_game_for_new_team(monkeypatch, tmp_path):
    """ESPN lists him on a new team but he hasn't played for it: his old team's later games aren't misses and the
    new-team shift applies (findings 159)."""
    monkeypatch.setattr(rating, "INJURY_LOG", tmp_path / "injury_log.jsonl")
    def mcavoy(espn_team):
        fake = FakeSession(scratched=())
        monkeypatch.setattr(rating.requests, "Session", lambda: fake)
        players = [espn(104, "Charlie McAvoy", espn_team, "D"), espn(101, "Auston Matthews", "TOR", "C")]
        rating.add_ratings(players, 2027, TODAY, MONDAY)
        return players[0]
    stayed, moved = mcavoy("BOS"), mcavoy("TOR")  # BOS played once after his last game
    assert stayed["sat_last"] and not moved["sat_last"]
    assert moved["cr_dress_next"] > 0.85 > stayed["cr_dress_next"]
    assert moved["cr_dress"] > stayed["cr_dress"]


def test_dress_chance_by_game():
    """A skater who missed his team's last game is less likely to play the next one than later ones; a regular the
    reverse; caps still apply (findings 147)."""
    out = rating.dress_by_game(0.18, 4, True, 1.0)
    reg = rating.dress_by_game(0.91, 4, False, 1.0)
    assert out[0] == pytest.approx(0.12, abs=0.01) and out == sorted(out)
    assert reg[0] == pytest.approx(0.945, abs=0.01) and reg == sorted(reg, reverse=True)
    assert max(rating.dress_by_game(0.9, 3, False, 0.5)) <= 0.5
    assert rating.dress_by_game(0.5, 0, False, 1.0) == []


def test_confirmed_starter_matches_daily_faceoff_spelling(monkeypatch, tmp_path):
    # Daily Faceoff's "Matthew Murray" is the NHL's "Matt Murray": same team, last name, first two letters (findings 175)
    monkeypatch.setattr(rating.requests, "Session", lambda: FakeSession())
    monkeypatch.setattr(rating, "INJURY_LOG", tmp_path / "injury_log.jsonl")
    out = {}
    for spelling in ("Joseph Woll", "Joey Woll", "Jake Woll"):
        players = [espn(111, "Joseph Woll", "TOR", "G"), espn(112, "Anthony Stolarz", "TOR", "G")]
        rating.add_ratings(players, 2027, TODAY, MONDAY, [{"date": "2026-10-09", "games": [
            {"team": "TOR", "goalie": spelling, "status": "Confirmed"}]}])
        out[spelling] = {p["name"]: p for p in players}
    assert out["Joey Woll"]["Joseph Woll"]["cr_why"]["tonight"] == {"starting": True, "status": "Confirmed"}
    assert out["Joey Woll"]["Joseph Woll"]["cr_games"] == out["Joseph Woll"]["Joseph Woll"]["cr_games"]
    # a confirmed name that matches nobody on the team (a new call-up): the team's goalies sit that game (findings 217)
    for who in ("Joseph Woll", "Anthony Stolarz"):
        assert out["Jake Woll"][who]["cr_why"]["tonight"] == {"starting": False, "status": "Confirmed"}
        assert out["Jake Woll"][who]["cr_why"]["p_today"] == 0
    assert out["Jake Woll"]["Joseph Woll"]["cr_games"] < out["Joseph Woll"]["Joseph Woll"]["cr_games"] - 0.5


def test_status_cleared_before_he_is_back(monkeypatch, tmp_path):
    # ESPN dropped a status this week and he hasn't played since: a suspension served or an injury healed (findings 172-173)
    monkeypatch.setattr(rating.requests, "Session", lambda: FakeSession())
    out = {}
    for name, flagged in (("none", ()), ("cleared", (110, 102)), ("old", ())):
        log = tmp_path / f"{name}.jsonl"
        day = (TODAY - timedelta(days=10 if name == "old" else 2)).isoformat()
        log.write_text("".join(json.dumps({"date": day, "espn_id": i, "status": "OUT"}) + "\n" for i in flagged or (110, 102)))
        if name == "none":
            log.write_text("")
        monkeypatch.setattr(rating, "INJURY_LOG", log)
        players = [espn(110, "Ryan Spooner", "BOS", "C"), espn(102, "Morgan Rielly", "TOR", "D")]
        rating.add_ratings(players, 2027, TODAY, MONDAY, [])
        out[name] = {p["name"]: p for p in players}
    spooner, rielly = out["cleared"]["Ryan Spooner"], out["cleared"]["Morgan Rielly"]
    # yet to play: 0.75 next game, 0.8 later ones, Season 0.72 of his points a game
    assert spooner["cr_dress_next"] == rating.CLEARED_NEW_NEXT
    assert spooner["cr_dress"] == pytest.approx((0.75 + 0.8 * 2) / 3, abs=0.01)
    assert spooner["cr_season"] == pytest.approx(spooner["cr_why"]["season_fpg"] * rating.CLEARED_NEW_SEASON, abs=0.01)
    assert out["none"]["Ryan Spooner"]["cr_dress"] < 0.2
    assert out["none"]["Ryan Spooner"]["cr_season"] < spooner["cr_season"]
    # in season and still out: more likely back this week and for the rest of the season
    assert rielly["cr_dress"] > out["none"]["Morgan Rielly"]["cr_dress"]
    assert rielly["cr_season"] > out["none"]["Morgan Rielly"]["cr_season"]
    # a status older than a week changes nothing
    for who in ("Ryan Spooner", "Morgan Rielly"):
        assert out["old"][who]["cr"] == out["none"][who]["cr"] and out["old"][who]["cr_season"] == out["none"][who]["cr_season"]


def test_sat_last_game_but_in_daily_faceoffs_lines(monkeypatch, tmp_path):
    # no ESPN status, sat the last game, Daily Faceoff's lines have him: 14 of 14 dressed next game (findings 174)
    monkeypatch.setattr(rating.requests, "Session", lambda: FakeSession())
    monkeypatch.setattr(rating, "INJURY_LOG", tmp_path / "injury_log.jsonl")
    out = {}
    for dfo in (None, True, False):
        players = [dict(espn(104, "Charlie McAvoy", "BOS", "D"), dfo_out=dfo)]
        rating.add_ratings(players, 2027, TODAY, MONDAY, [])
        out[dfo] = players[0]
    assert out[None]["sat_last"] and out[None]["cr_dress_next"] < rating.DFO_LINEUP_NEXT
    assert out[True]["cr"] < out[None]["cr"] and out[True]["cr_why"]["scratch_absent"]  # left out again (handoff 818)
    monkeypatch.setattr(rating, "SCRATCH_ABSENT_LOGIT", 0.0)
    players = [dict(espn(104, "Charlie McAvoy", "BOS", "D"), dfo_out=True)]
    rating.add_ratings(players, 2027, TODAY, MONDAY, [])
    assert players[0]["cr"] == out[None]["cr"]  # nothing else reads his absence from the lines
    assert out[False]["cr_dress_next"] >= rating.DFO_LINEUP_NEXT and out[False]["cr"] > out[None]["cr"]
    assert out[False]["sat_last"]  # still true; the page's Mid-week swaps card reads dfo_out to leave him out
    # no game left this week: Daily Faceoff's lines don't make one up (findings 182)
    players = [dict(espn(104, "Charlie McAvoy", "BOS", "D"), dfo_out=False, games_left=0)]
    rating.add_ratings(players, 2027, TODAY, MONDAY, [])
    assert players[0]["cr_games"] == 0 and players[0]["cr"] == 0


def test_opening_games_cut_short(monkeypatch, tmp_path):
    # two games this season, the latest a few minutes: points a game averaged with leaving it out (findings 171)
    monkeypatch.setattr(rating, "INJURY_LOG", tmp_path / "injury_log.jsonl")
    out = {}
    for name, games in (("off", 0), ("on", 3)):
        monkeypatch.setattr(rating, "SHORT_OPENING_GAMES", games)
        fake = FakeSession(missed={1: {0, 1}}, short_last={1: 200})
        monkeypatch.setattr(rating.requests, "Session", lambda: fake)
        players = [espn(101, "Auston Matthews", "TOR", "C")]
        rating.add_ratings(players, 2027, TODAY, MONDAY, [])
        out[name] = players[0]
    assert out["on"]["cr_fpg"] > out["off"]["cr_fpg"]
    assert out["on"]["cr_season"] > out["off"]["cr_season"]


def test_short_opening_rule():
    prev = {"toi": 22.0}
    assert rating.short_opening([{"toi": 4.5}], prev) == []
    assert rating.short_opening([{"toi": 21.0}, {"toi": 4.5}], prev) == [{"toi": 21.0}]
    assert rating.short_opening([{"toi": 4.5}, {"toi": 21.0}], prev) is None  # the latest was full length
    assert rating.short_opening([{"toi": 21.0}] * 3 + [{"toi": 4.5}], prev) is None  # 4th game on: no change
    assert rating.short_opening([{"toi": 4.5}], None) is None


def test_last_starter_after_a_long_team_break(monkeypatch):
    """Team's next game 4-6 days after its last: +0.4 for whoever started that last game, 7+ days +1.5, next game only
    (findings 196)."""
    model = rating.Model()
    hist = [(f"2026-10-{d:02d}", 1 if i % 4 else 2) for i, d in enumerate(range(1, 21, 2))]  # goalie 1 started Oct 19

    def p1(day, breaks):
        monkeypatch.setattr(rating, "BREAK_LOGITS", breaks)
        p = {}
        nxt = date.fromisoformat(day)
        out = rating.goalie_starts(model, "TOR", [1, 2], {"TOR": hist}, {1: 50, 2: 32},
                                   [day, (nxt + timedelta(days=2)).isoformat()], nxt, today_p=p)
        return p[1], out
    on = ((7, 1.5), (4, 0.4))
    for day in ("2026-10-22", "2026-10-23", "2026-10-27"):
        (with_, out), (without, base) = p1(day, on), p1(day, ())
        if day == "2026-10-22":  # 3 days: no break
            assert with_ == pytest.approx(without)
        else:
            assert with_ > without + 0.01
            assert out[1] - with_ == pytest.approx(base[1] - without, abs=0.02)  # the game after moves only via the chain
    assert p1("2026-10-27", on)[0] - p1("2026-10-27", ())[0] > p1("2026-10-23", on)[0] - p1("2026-10-23", ())[0]
    # no history at all: nothing to shift, nothing breaks
    assert rating.goalie_starts(model, "TOR", [1, 2], {"TOR": []}, {1: 50, 2: 32}, ["2026-10-27"], date(2026, 10, 27))


def test_second_night_of_a_back_to_back(monkeypatch):
    """Night 2: the no. 1 who played night 1 rests more, a backup who played night 1 goes again more (findings 200)."""
    monkeypatch.setattr(rating, "UNTAGGED_START_CAP", 1.0)  # the untagged-goalie cap (944) has its own test
    monkeypatch.setattr(rating, "UNTAGGED_ONE_DAY_OFF_CAP", 1.0)
    monkeypatch.setattr(rating, "NIGHT2_CAP", 1.0); monkeypatch.setattr(rating, "NIGHT2_CAP_RESTED", 1.0)  # these rules, before handoff 833's cap
    model = rating.Model()

    def p(last_gid, shifts):
        monkeypatch.setattr(rating, "B2B_NIGHT2_NO1", shifts[0])
        monkeypatch.setattr(rating, "B2B_NIGHT2_OTHER", shifts[1])
        hist = [(f"2026-10-{d:02d}", 1 if i % 4 else 2) for i, d in enumerate(range(1, 19, 2))] + [("2026-10-19", last_gid)]
        out = {}
        rating.goalie_starts(model, "TOR", [1, 2], {"TOR": hist}, {1: 50, 2: 32}, ["2026-10-20"], date(2026, 10, 20), today_p=out)
        return out[last_gid]
    on, off = (rating.B2B_NIGHT2_NO1, rating.B2B_NIGHT2_OTHER), (0.0, 0.0)
    assert p(1, on) < p(1, off) - 0.01  # goalie 1 is the no. 1
    assert p(2, on) > p(2, off) + 0.01  # goalie 2 is the backup


def test_backup_on_a_run_goes_again_on_night_2(monkeypatch):
    """Night 2: a backup who started night 1 and the game before (a run of 2+) gets B2B_NIGHT2_OTHER_RUN on top; one start,
    or the no. 1 on a run, nothing more (handoff 830)."""
    model = rating.Model()

    def p(tail, run_logit):
        monkeypatch.setattr(rating, "B2B_NIGHT2_OTHER_RUN", run_logit)
        seq = [1, 1, 1, 2] * 3 + tail  # goalie 1 is the no. 1
        hist = [((date(2026, 10, 1) + timedelta(days=2 * i)).isoformat(), g) for i, g in enumerate(seq[:-1])]
        night1 = date.fromisoformat(hist[-1][0]) + timedelta(days=2)
        hist.append((night1.isoformat(), seq[-1]))
        nxt = night1 + timedelta(days=1)
        out = {}
        rating.goalie_starts(model, "TOR", [1, 2], {"TOR": hist}, {1: 50, 2: 32}, [nxt.isoformat()], nxt, today_p=out)
        return out
    assert rating.B2B_NIGHT2_OTHER_RUN > 0
    on, off = p([1, 2, 2], rating.B2B_NIGHT2_OTHER_RUN), p([1, 2, 2], 0.0)
    assert on[2] > off[2] + 0.02 and on[1] < off[1]  # the partner gives up the same chance
    assert p([1, 1, 2], rating.B2B_NIGHT2_OTHER_RUN)[2] == pytest.approx(p([1, 1, 2], 0.0)[2])  # one start: the old rule only
    assert p([2, 1, 1], rating.B2B_NIGHT2_OTHER_RUN)[1] == pytest.approx(p([2, 1, 1], 0.0)[1])  # the no. 1 on a run: nothing


def test_runs_of_starts_outside_night_2(monkeypatch):
    """A rested next game (not night 2): a backup on a run of 2+ gets RUN_BACKUP_LOGIT, the no. 1 on a run of 3-7 gets
    RUN_NO1_LOGIT; a backup's single start, the no. 1 on 2 or 8+ straight, and night 2 get nothing (handoff 831)."""
    monkeypatch.setattr(rating, "UNTAGGED_START_CAP", 1.0)  # the untagged-goalie caps (944, 945) have their own test
    monkeypatch.setattr(rating, "UNTAGGED_ONE_DAY_OFF_CAP", 1.0)
    model = rating.Model()

    def p(tail, backup, no1, gap=2):
        monkeypatch.setattr(rating, "RUN_BACKUP_LOGIT", backup)
        monkeypatch.setattr(rating, "RUN_NO1_LOGIT", no1)
        seq = [1, 1, 1, 2] * 3 + tail  # goalie 1 is the no. 1
        hist = [((date(2026, 10, 1) + timedelta(days=2 * i)).isoformat(), g) for i, g in enumerate(seq)]
        nxt = date.fromisoformat(hist[-1][0]) + timedelta(days=gap)
        out = {}
        rating.goalie_starts(model, "TOR", [1, 2], {"TOR": hist}, {1: 50, 2: 32}, [nxt.isoformat()], nxt, today_p=out)
        return out
    assert rating.RUN_BACKUP_LOGIT > 0 > rating.RUN_NO1_LOGIT
    b, n = rating.RUN_BACKUP_LOGIT, rating.RUN_NO1_LOGIT
    assert p([1, 2, 2], b, n)[2] > p([1, 2, 2], 0.0, 0.0)[2] + 0.02  # backup on a run of 2
    assert p([1, 1, 2], b, n)[2] == pytest.approx(p([1, 1, 2], 0.0, 0.0)[2])  # one start: nothing
    assert p([1, 2, 2], b, n, gap=1)[2] == pytest.approx(p([1, 2, 2], 0.0, 0.0, gap=1)[2])  # night 2: 830's rule instead
    for k in (3, 4, 7):
        assert p([2] + [1] * k, b, n)[1] < p([2] + [1] * k, 0.0, 0.0)[1] - 0.02  # no. 1 on a run of 3-7
    for k in (2, 8):
        assert p([2] + [1] * k, b, n)[1] == pytest.approx(p([2] + [1] * k, 0.0, 0.0)[1])


def test_any_run_of_two_to_seven_rests_a_little_more(monkeypatch):
    """Handoffs 924, 925: on a rested next game, the last starter on a run of exactly 2 gets RUN_ANY_LOGITS[0] and on 3-7
    gets [1], no. 1 or backup, on top of 831, but only when he is Daily Faceoff's unconfirmed pick 8 h+ before the puck.
    No pick, a pick under 8 h, one start, 8+ straight and night 2 get nothing; the team's night keeps its total."""
    model = rating.Model()

    def p(tail, logits, gap=2, pick=True, early=True):
        monkeypatch.setattr(rating, "RUN_ANY_LOGITS", logits)
        monkeypatch.setattr(rating, "DFO_LEADER_BACK_LOGIT", 0.0)
        seq = [1, 1, 1, 2] * 3 + tail
        hist = [((date(2026, 10, 1) + timedelta(days=2 * i)).isoformat(), g) for i, g in enumerate(seq)]
        nxt = date.fromisoformat(hist[-1][0]) + timedelta(days=gap)
        out = {}
        rating.goalie_starts(model, "TOR", [1, 2], {"TOR": hist}, {1: 50, 2: 32}, [nxt.isoformat()], nxt, today_p=out,
                             dfo_pick=(seq[-1], 1.0, early) if pick else None)
        return out
    on, off = rating.RUN_ANY_LOGITS, (0.0, 0.0)
    assert on[1] <= on[0] < 0
    for tail, g in (([2, 1, 1], 1), ([1, 2, 2], 2), ([2, 1, 1, 1], 1), ([2] + [1] * 7, 1), ([1, 1, 2, 2, 2], 2)):
        assert p(tail, on)[g] < p(tail, off)[g] - 0.01, tail
        assert sum(p(tail, on).values()) == pytest.approx(sum(p(tail, off).values()), abs=0.011)  # rounded
        assert p(tail, on, pick=False)[g] == pytest.approx(p(tail, off, pick=False)[g])  # not DFO's pick
        assert p(tail, on, early=False)[g] == pytest.approx(p(tail, off, early=False)[g])  # under 8 h
    for tail, g in (([1, 1, 2], 2), ([2] + [1] * 8, 1)):
        assert p(tail, on)[g] == pytest.approx(p(tail, off)[g])
    assert p([1, 2, 2], on, gap=1)[2] == pytest.approx(p([1, 2, 2], off, gap=1)[2])  # night 2: 830's rules


def test_dfo_pick_leader_back_after_another_start(monkeypatch):
    """Handoff 925: Daily Faceoff's unconfirmed pick who leads his team's last 10 starts gets DFO_LEADER_BACK_LOGIT on a
    rested game after another goalie started the last one; not when he started it, trails, or on night 2."""
    model = rating.Model()

    def p(tail, pick, lift, gap=2):
        monkeypatch.setattr(rating, "DFO_LEADER_BACK_LOGIT", lift)
        seq = [1, 1, 1, 2] * 3 + tail
        hist = [((date(2026, 10, 1) + timedelta(days=2 * i)).isoformat(), g) for i, g in enumerate(seq)]
        nxt = date.fromisoformat(hist[-1][0]) + timedelta(days=gap)
        out = {}
        rating.goalie_starts(model, "TOR", [1, 2], {"TOR": hist}, {1: 50, 2: 32}, [nxt.isoformat()], nxt, today_p=out,
                             dfo_pick=(pick, 1.0, False))
        return out
    lift = rating.DFO_LEADER_BACK_LOGIT
    assert lift > 0
    assert p([1, 2], 1, lift)[1] > p([1, 2], 1, 0.0)[1] + 0.01  # the leader back after the backup's start
    assert p([1, 2], 1, lift, gap=1)[1] == pytest.approx(p([1, 2], 1, 0.0, gap=1)[1])  # night 2
    assert p([2, 1], 1, lift)[1] == pytest.approx(p([2, 1], 1, 0.0)[1])  # he started the last one
    assert p([1, 2], 2, lift)[2] == pytest.approx(p([1, 2], 2, 0.0)[2])  # the backup picked: 922's rule, not this one

def test_starter_five_to_seven_straight_is_due_a_rest(monkeypatch):
    """The last starter on a 5-7 start run gets -1.0 next game; 4 or 8+ straight, nothing (findings 202)."""
    monkeypatch.setattr(rating, "UNTAGGED_START_CAP", 1.0)  # the untagged-goalie caps (944, 945) have their own test
    monkeypatch.setattr(rating, "UNTAGGED_ONE_DAY_OFF_CAP", 1.0)
    model = rating.Model()

    def p1(run, logit):
        monkeypatch.setattr(rating, "STREAK_LOGIT", logit)
        seq = [2] + [1, 2] * 4 + [1] * run
        hist = [((date(2026, 10, 1) + timedelta(days=2 * i)).isoformat(), g) for i, g in enumerate(seq)]
        nxt = date.fromisoformat(hist[-1][0]) + timedelta(days=2)
        out = {}
        rating.goalie_starts(model, "TOR", [1, 2], {"TOR": hist}, {1: 50, 2: 32}, [nxt.isoformat()], nxt, today_p=out)
        return out[1]
    for run in (5, 6, 7):
        assert p1(run, -1.0) < p1(run, 0.0) - 0.05
    for run in (4, 8):
        assert p1(run, -1.0) == pytest.approx(p1(run, 0.0))


def test_strict_rotation_keeps_going(monkeypatch):
    """The last 6+ starts strictly alternate: the last starter gets -1.2 next game only; 4-5 alternating, nothing (findings 227)."""
    model = rating.Model()
    assert rating.strict_rotation([1, 1, 2, 1, 2, 1, 2], [1, 2]) and not rating.strict_rotation([1, 1, 2, 1, 2, 1], [1, 2])
    assert not rating.strict_rotation([1, 2, 1, 2, 1, 2], [1, 3])  # one of the pair is gone

    def p(alternating, logit):
        monkeypatch.setattr(rating, "ROTATION_LOGIT", logit)
        seq = [1] * 6 + [2, 1] * (alternating // 2)  # ends on goalie 1
        hist = [((date(2026, 10, 1) + timedelta(days=2 * i)).isoformat(), g) for i, g in enumerate(seq)]
        nxt = date.fromisoformat(hist[-1][0]) + timedelta(days=2)
        later = nxt + timedelta(days=2)
        out = {}
        exp = rating.goalie_starts(model, "TOR", [1, 2], {"TOR": hist}, {1: 50, 2: 32}, [nxt.isoformat(), later.isoformat()], nxt, today_p=out)
        return out[1], exp
    for n in (6, 8):
        assert p(n, -1.2)[0] < p(n, 0.0)[0] - 0.1
    assert p(4, -1.2)[0] == pytest.approx(p(4, 0.0)[0])
    # the game after next goes back to the last starter less than the chain alone says (findings 228): with the later cut,
    # goalie 2 (due next) has fewer expected starts over the two games
    monkeypatch.setattr(rating, "ROTATION_LATER_LOGIT", 0.0)
    plain = p(6, -1.2)[1]
    monkeypatch.setattr(rating, "ROTATION_LATER_LOGIT", -0.6)
    assert p(6, -1.2)[1][2] < plain[2] - 0.02


def test_repeating_goalie_pattern(monkeypatch):
    """A A B and A A B B patterns over 2+ cycles shift the last starter's next game (findings 243)."""
    model = rating.Model()
    assert rating.repeating_pattern([1, 1, 2, 1, 1, 2], [1, 2]) == (3, False)
    assert rating.repeating_pattern([1, 2, 1, 1, 2, 1], [1, 2]) == (3, True)
    assert rating.repeating_pattern([1, 1, 2, 2, 1, 1, 2, 2], [1, 2]) == (4, False)
    assert rating.repeating_pattern([2, 1, 1, 2, 2, 1, 1, 2], [1, 2]) == (4, True)
    assert rating.repeating_pattern([1, 1, 2, 1, 1, 2], [1, 3]) is None  # one of the pair is gone
    assert rating.repeating_pattern([1, 1, 2, 1, 2], [1, 2]) is None  # under two cycles

    def today(seq):
        hist = [((date(2026, 10, 1) + timedelta(days=2 * i)).isoformat(), g) for i, g in enumerate(seq)]
        nxt = date.fromisoformat(hist[-1][0]) + timedelta(days=2)
        out = {}
        rating.goalie_starts(model, "TOR", [1, 2], {"TOR": hist}, {1: 50, 2: 32}, [nxt.isoformat()], nxt, today_p=out)
        return out[1]
    for seq, sign in (([1, 2, 1, 1, 2, 1], 1), ([2, 1, 1, 2, 1, 1], -1), ([2, 2, 1, 1, 2, 2, 1, 1], -1)):
        monkeypatch.setattr(rating, "PATTERN_LOGITS", {})
        plain = today(seq)
        monkeypatch.setattr(rating, "PATTERN_LOGITS", {(3, True): 0.8, (3, False): -0.4, (4, False): -0.8})
        assert sign * (today(seq) - plain) > 0.03


def test_last_six_start_strings_cut_the_other_goalie(monkeypatch):
    """Two goalies in the last 10, by the last starter's last 6: ends 1 1 1 0 1 -1.0, ends 0 0 1 1 1 -1.2, exactly
    1 1 0 1 0 1 -0.6 on the other goalie's next game, not on night 2 of a back-to-back (findings 246)."""
    monkeypatch.setattr(rating, "UNTAGGED_START_CAP", 1.0)  # the untagged-goalie caps (944, 945) have their own test
    monkeypatch.setattr(rating, "UNTAGGED_ONE_DAY_OFF_CAP", 1.0)
    model = rating.Model()
    assert rating.last_six_cut([1, 1, 2, 1, 1, 1, 1, 1, 2, 1]) == -1.0
    assert rating.last_six_cut([1, 2, 1, 1, 2, 1, 2, 2, 1, 1, 1]) == -1.2
    assert rating.last_six_cut([2, 2, 2, 2, 1, 1, 2, 1, 2, 1]) == -0.6
    assert rating.last_six_cut([1, 1, 3, 1, 1, 1, 1, 1, 2, 1]) == 0.0  # three goalies in the last 10
    assert rating.last_six_cut([1, 1, 1, 2, 1]) == 0.0  # under 10 games

    def p1(seq, logits, gap=2):
        monkeypatch.setattr(rating, "LAST6_OTHER_LOGITS", logits)
        hist = [((date(2026, 10, 1) + timedelta(days=2 * i)).isoformat(), g) for i, g in enumerate(seq)]
        nxt = date.fromisoformat(hist[-1][0]) + timedelta(days=gap)
        out = {}
        rating.goalie_starts(model, "TOR", [1, 2], {"TOR": hist}, {1: 50, 2: 32}, [nxt.isoformat()], nxt, today_p=out)
        return out[1]
    on = {"110101": -0.6, "11101": -1.0, "00111": -1.2}
    for seq in ([1, 1, 2, 1, 1, 1, 1, 1, 2, 1], [1, 2, 1, 1, 2, 1, 2, 2, 1, 1, 1]):
        assert p1(seq, on) > p1(seq, {}) + 0.05
        assert p1(seq, on, gap=1) == pytest.approx(p1(seq, {}, gap=1))  # night 2 of a back-to-back: the b2b rules decide


def test_three_goalie_teams_cut_the_idle_goalie(monkeypatch):
    """Three goalies in the last 10: each one whose latest start was 3+ team games ago gets -1.0 next game (findings 247)."""
    assert rating.three_goalie_idle([1, 1, 3, 1, 2, 1, 2, 1, 1, 1]) == {2, 3}
    assert rating.three_goalie_idle([1, 1, 3, 1, 1, 1, 1, 2, 3, 1]) == set()  # all three in the last 3
    assert rating.three_goalie_idle([1, 2, 1, 2, 1, 2, 1, 2, 1, 2]) == set()  # two goalies
    model = rating.Model()

    def p(cut):
        monkeypatch.setattr(rating, "THREE_GOALIE_IDLE_LOGIT", cut)
        seq = [1, 1, 3, 1, 2, 1, 2, 1, 1, 1]
        hist = [((date(2026, 10, 1) + timedelta(days=2 * i)).isoformat(), g) for i, g in enumerate(seq)]
        nxt = date.fromisoformat(hist[-1][0]) + timedelta(days=2)
        out = {}
        rating.goalie_starts(model, "TOR", [1, 2, 3], {"TOR": hist}, {1: 50, 2: 20, 3: 12}, [nxt.isoformat()], nxt, today_p=out)
        return out
    on, off = p(-1.0), p(0.0)
    assert on[2] < off[2] and on[3] < off[3] and on[1] > off[1]


def test_three_goalie_teams_lift_the_no1_after_the_next_game(monkeypatch):
    """Handoff 626: three goalies in the last 10 lift the no. 1 in every game after the next, not the next one."""
    model = rating.Model()

    def starts(lift):
        monkeypatch.setattr(rating, "THREE_GOALIE_NO1_LOGIT", lift)
        seq = [1, 1, 3, 1, 2, 1, 2, 1, 1, 1]
        hist = [((date(2026, 10, 1) + timedelta(days=2 * i)).isoformat(), g) for i, g in enumerate(seq)]
        first = date.fromisoformat(hist[-1][0]) + timedelta(days=2)
        days = [(first + timedelta(days=2 * i)).isoformat() for i in range(3)]
        out = {}
        rating.goalie_starts(model, "TOR", [1, 2, 3], {"TOR": hist}, {1: 50, 2: 20, 3: 12}, days, first, by_date=out)
        return [out[1][d] for d in days]
    on, off = starts(0.5), starts(0.0)
    assert on[0] == pytest.approx(off[0]) and on[1] > off[1] and on[2] > off[2]


def test_later_game_shifts_on_the_last_starter(monkeypatch):
    """A strict rotation's third game -0.9, and the game after next -0.45 when no new next-game rule fires, both on the
    last starter; the next game is unchanged (findings 249, handoff 290)."""
    model = rating.Model()

    def by_date(seq, n, rot, plain):
        monkeypatch.setattr(rating, "ROTATION_THIRD_LOGIT", rot)
        monkeypatch.setattr(rating, "PLAIN_SECOND_LOGIT", plain)
        hist = [((date(2026, 10, 1) + timedelta(days=2 * i)).isoformat(), g) for i, g in enumerate(seq)]
        first = date.fromisoformat(hist[-1][0]) + timedelta(days=2)
        days = [(first + timedelta(days=2 * i)).isoformat() for i in range(n)]
        out = {}
        rating.goalie_starts(model, "TOR", [1, 2], {"TOR": hist}, {1: 50, 2: 32}, days, first, by_date=out)
        return [out[seq[-1]][d] for d in days]
    rot = [1, 2, 1, 2, 1, 2, 1]
    on, off = by_date(rot, 3, -0.9, -0.45), by_date(rot, 3, 0.0, -0.45)
    assert on[:2] == pytest.approx(off[:2]) and on[2] < off[2] - 0.03
    plain = [2, 1, 1, 2, 1, 1, 1, 2, 1, 1]
    on, off = by_date(plain, 2, -0.9, -0.45), by_date(plain, 2, -0.9, 0.0)
    assert on[0] == pytest.approx(off[0]) and on[1] < off[1] - 0.01
    assert by_date(rot, 2, -0.9, -0.45) == pytest.approx(by_date(rot, 2, -0.9, 0.0))  # rotating: not the plain shift


def test_goalie_game_that_already_started(monkeypatch, tmp_path):
    # tonight's game started before the run: its start is no longer ahead and the stream card's chance is 0 (findings 178)
    from datetime import datetime, timezone
    monkeypatch.setattr(rating.requests, "Session", lambda: FakeSession())
    monkeypatch.setattr(rating, "INJURY_LOG", tmp_path / "injury_log.jsonl")
    monkeypatch.setattr(rating, "utcnow", lambda: datetime(2026, 10, 9, 23, 30, tzinfo=timezone.utc))
    starters = [{"date": "2026-10-09", "games": [{"team": "TOR", "goalie": "Anthony Stolarz", "status": "Confirmed"}]}]
    out = {}
    for start in (None, "2026-10-10T00:00:00Z", "2026-10-09T23:00:00Z"):
        players = [dict(espn(112, "Anthony Stolarz", "TOR", "G"), today_start=start), dict(espn(111, "Joseph Woll", "TOR", "G"), today_start=start)]
        rating.add_ratings(players, 2027, TODAY, MONDAY, starters)
        out[start] = {p["name"]: p for p in players}
    assert out["2026-10-10T00:00:00Z"]["Anthony Stolarz"]["cr_games"] == out[None]["Anthony Stolarz"]["cr_games"]
    gone = out["2026-10-09T23:00:00Z"]
    assert gone["Anthony Stolarz"]["cr_games"] == pytest.approx(out[None]["Anthony Stolarz"]["cr_games"] - 1, abs=0.01)
    assert gone["Anthony Stolarz"]["cr_why"]["p_today"] == 0
    assert gone["Anthony Stolarz"]["cr_why"]["p_today_pre"] == out[None]["Anthony Stolarz"]["cr_why"]["p_today"] > 0.5
    assert gone["Joseph Woll"]["cr_games"] == pytest.approx(out[None]["Joseph Woll"]["cr_games"], abs=0.01)
    assert rating.game_started({"today_start": "not a date"}) is False and rating.game_started({}) is False


def test_goalie_espn_columns_use_nhl_starts(monkeypatch, tmp_path):
    # ESPN's start count can run a game behind its points (findings 182): This yr/G and Proj/G use NHL starts
    monkeypatch.setattr(rating.requests, "Session", lambda: FakeSession())
    monkeypatch.setattr(rating, "INJURY_LOG", tmp_path / "injury_log.jsonl")
    players = [dict(espn(pid, name, team, "G"), gp=1, cur_ppg=99.0, ppg=50.0, proj_ppg=3.0, last_ppg=2.5) for pid, name, team in
               [(111, "Joseph Woll", "TOR"), (112, "Anthony Stolarz", "TOR"), (113, "Jeremy Swayman", "BOS")]]
    rating.add_ratings(players, 2027, TODAY, MONDAY, [])
    started = [p for p in players if p["cr_why"]["gs"]]
    assert started
    for p in started:
        assert p["gp"] == p["cr_why"]["gs"] and p["cur_ppg"] < 99
        assert min(p["cur_ppg"], 3.0) - 0.01 <= p["ppg"] <= max(p["cur_ppg"], 3.0) + 0.01


def test_cleared_boost_skips_a_player_who_played_since_the_flag(monkeypatch, tmp_path):
    # McAvoy played Oct 5 and sat Oct 7: a flag from Oct 3 was played through, one from Oct 6 is fresh (findings 183)
    monkeypatch.setattr(rating.requests, "Session", lambda: FakeSession())
    out = {}
    for day in (None, "2026-10-03", "2026-10-06"):
        log = tmp_path / f"{day}.jsonl"
        log.write_text(json.dumps({"date": day, "espn_id": 104, "status": "DAY_TO_DAY"}) + "\n" if day else "")
        monkeypatch.setattr(rating, "INJURY_LOG", log)
        players = [espn(104, "Charlie McAvoy", "BOS", "D")]
        rating.add_ratings(players, 2027, TODAY, MONDAY, [])
        out[day] = players[0]
    assert out[None]["sat_last"]
    assert out["2026-10-03"]["cr_dress"] == out[None]["cr_dress"]
    assert out["2026-10-06"]["cr_dress"] > out[None]["cr_dress"]
    # flagged Oct 5, the day he played: played through it, unless he left that game early (findings 213)
    for short, boosted in ((None, False), (200, True)):
        monkeypatch.setattr(rating.requests, "Session", lambda: FakeSession(short_last={4: short} if short else None, short_date="2026-10-05"))
        res = {}
        for day in (None, "2026-10-05"):
            log = tmp_path / f"same{short}{day}.jsonl"
            log.write_text(json.dumps({"date": day, "espn_id": 104, "status": "DAY_TO_DAY"}) + "\n" if day else "")
            monkeypatch.setattr(rating, "INJURY_LOG", log)
            players = [espn(104, "Charlie McAvoy", "BOS", "D")]
            rating.add_ratings(players, 2027, TODAY, MONDAY, [])
            res[day] = players[0]["cr_dress"]
        assert (res["2026-10-05"] > res[None]) is boosted


def test_history_runs_to_last_night_in_an_overnight_run(monkeypatch):
    # 1 AM Sunday: ESPN is still on Saturday, but Saturday night's games are over (findings 183)
    sat = date(2026, 10, 10)
    monkeypatch.setattr(rating, "et_date", lambda: date(2026, 10, 11))
    assert rating.history_end(sat) == sat
    monkeypatch.setattr(rating, "et_date", lambda: sat)
    assert rating.history_end(sat) == date(2026, 10, 9)
    monkeypatch.setattr(rating, "et_date", lambda: date(2027, 1, 1))  # far-off clock: unchanged
    assert rating.history_end(sat) == date(2026, 10, 9)


@pytest.mark.usefixtures("whole_goalie_nights")
def test_back_to_back_no1_early_in_the_season(monkeypatch):
    """Through a team's 10th game the no. 1 on night 2 gets an extra shift after the split; from the 11th, none (findings 213)."""
    monkeypatch.setattr(rating, "UNTAGGED_START_CAP", 1.0)  # the untagged-goalie cap (944) has its own test
    monkeypatch.setattr(rating, "UNTAGGED_ONE_DAY_OFF_CAP", 1.0)
    monkeypatch.setattr(rating, "NIGHT2_CAP", 1.0); monkeypatch.setattr(rating, "NIGHT2_CAP_RESTED", 1.0)  # these rules, before handoff 833's cap
    model = rating.Model()

    def p(n_games, early):
        monkeypatch.setattr(rating, "B2B_NIGHT2_NO1_EARLY", early)
        hist = [((date(2026, 10, 1) + timedelta(days=2 * i)).isoformat(), 2 if i % 4 == 3 else 1) for i in range(n_games - 1)]
        last = date.fromisoformat(hist[-1][0]) + timedelta(days=2)
        hist.append((last.isoformat(), 1))
        nxt = last + timedelta(days=1)
        out = {}
        rating.goalie_starts(model, "TOR", [1, 2], {"TOR": hist}, {1: 50, 2: 32}, [nxt.isoformat()], nxt, today_p=out)
        return out
    shift = rating.B2B_NIGHT2_NO1_EARLY  # read before p() patches it
    early, off = p(6, shift), p(6, 0.0)
    assert early[1] < off[1] - 0.02 and early[1] + early[2] == pytest.approx(1)
    assert p(12, shift)[1] == pytest.approx(p(12, 0.0)[1])  # game 12: past EARLY_GAMES (10), whatever the skater depth rules use


def test_unsigned_player_counts_as_not_playing(monkeypatch, tmp_path):
    # ESPN team "FA" and no NHL games this season: 0.1 to dress, week and Season alike (Kane, Tarasenko; findings 216)
    monkeypatch.setattr(rating.requests, "Session", lambda: FakeSession(missed={1: {0, 1, 2, 3}}))
    monkeypatch.setattr(rating, "INJURY_LOG", tmp_path / "injury_log.jsonl")
    players = [espn(101, "Auston Matthews", "FA", "C")]
    rating.add_ratings(players, 2027, TODAY, MONDAY, [])
    p = players[0]
    assert p["cr_dress"] == pytest.approx(rating.NOT_PLAYING_DRESS) and p["cr_season"] == pytest.approx(p["cr_why"]["season_fpg"] * rating.NOT_PLAYING_DRESS, abs=0.01)


def test_player_who_missed_last_season_uses_the_one_before(monkeypatch, tmp_path):
    # no games last season (Barkov): the season before, not a newcomer's prior (findings 216)
    monkeypatch.setattr(rating, "INJURY_LOG", tmp_path / "injury_log.jsonl")
    out, fakes = {}, {"plain": FakeSession(), "away": FakeSession(away_last={1})}
    for name, fake in fakes.items():
        monkeypatch.setattr(rating.requests, "Session", lambda: fake)
        players = [espn(101, "Auston Matthews", "TOR", "C")]
        rating.add_ratings(players, 2027, TODAY, MONDAY, [])
        out[name] = players[0]
    assert out["away"]["cr_fpg"] == pytest.approx(out["plain"]["cr_fpg"], abs=0.01)
    # the details say which season that line is from (Barkov, findings 234)
    assert out["away"]["cr_why"]["last_season"] == "2024-25" and "last_season" not in out["plain"]["cr_why"]
    # his MoneyPuck inputs come from that same season, so the luck terms don't mix two seasons
    older = lambda f: any("moneypuck" in u and "/2024/" in u for u in f.calls)
    assert older(fakes["away"]) and not older(fakes["plain"])


def test_goalie_out_for_the_season(monkeypatch):
    """A goalie out for the season has no Season share and his partner takes it (Shesterkin and Garand, findings 216)."""
    note = {"name": "Igor Shesterkin", "short": "Shesterkin (lower body) was placed on LTIR.", "date": "2026-10-10",
            "long": "Jonathan Quick will back up Garand. Shesterkin has been ruled out for the season after surgery."}
    assert rating.injury_note(note, date(2026, 10, 11))["season"]
    other = dict(note, name="Jonathan Quick", short="Quick is day-to-day.")
    assert not rating.injury_note(other, date(2026, 10, 11))["season"]  # the season-ending sentence is about a teammate
    model = rating.Model()
    hist = [(f"2026-10-{d:02d}", 1 if i % 4 else 2) for i, d in enumerate(range(1, 15, 2))]
    def sea(out):
        s = {}
        rating.goalie_starts(model, "NYR", [1, 2], {"NYR": hist}, {1: 50, 2: 32}, ["2026-10-22"], date(2026, 10, 22),
                             season_share=s, injury={1: 0.0} if out else None, season_out={1} if out else ())
        return s
    base, gone = sea(False), sea(True)
    assert gone[1] == 0 and gone[2] == pytest.approx(base[1] + base[2])


def test_early_prior_when_last_seasons_partner_left(monkeypatch):
    """The top goalie's share of last season's starts is capped at 0.7 and the excess goes to the others, so a no. 1 whose
    partner left isn't given a prior near 1, and the team's shares still add up (findings 217, 234)."""
    model = rating.Model()
    def share(prev, cap, goalies=(1, 2)):
        monkeypatch.setattr(rating, "PRIOR_TOP_CAP", cap)
        monkeypatch.setattr(rating, "GOALIE_SEASON_FLOOR", 0.0)  # the Week-starts floor (rule G4) has its own test
        s = {}
        rating.goalie_starts(model, "BOS", list(goalies), {"BOS": [("2026-10-08", 1)]}, prev, ["2026-10-10"], date(2026, 10, 10), season_share=s)
        return s
    alone, before = share({1: 60, 2: 0}, 0.7), share({1: 60, 2: 0}, 1.0)
    assert alone[1] < before[1] - 0.05 and alone[2] > before[2] + 0.05
    assert sum(alone.values()) == pytest.approx(sum(before.values()))  # no share lost (the old floor lost up to 0.27)
    assert share({1: 50, 2: 32}, 0.7) == share({1: 50, 2: 32}, 1.0)  # 0.61: no change
    # the excess goes to the others in proportion to their own starts
    three = share({1: 80, 2: 15, 3: 5}, 0.7, (1, 2, 3))
    plain = share({1: 80, 2: 15, 3: 5}, 1.0, (1, 2, 3))
    assert three[2] - plain[2] > 2 * (three[3] - plain[3]) > 0
    assert share({1: 60}, 0.7, (1,)) == share({1: 60}, 1.0, (1,))  # one goalie: nothing to cap


def rate(monkeypatch, tmp_path, players, fake=None, starters=(), injuries=None, **kw):
    """add_ratings on these players with a fresh injury log each time (so one call's statuses don't clear the next's)."""
    monkeypatch.setattr(rating.requests, "Session", lambda: fake or FakeSession())
    log = tmp_path / "injury_log.jsonl"
    log.unlink(missing_ok=True)
    monkeypatch.setattr(rating, "INJURY_LOG", log)
    rating.add_ratings(players, 2027, TODAY, MONDAY, list(starters), injuries=injuries, **kw)
    return {p["name"]: p for p in players}


def test_out_on_game_day_counts_about_zero(monkeypatch, tmp_path):
    """ESPN OUT on the day of his team's game, before it starts: that game counts 0.03; later games keep the OUT cap
    (0 of 20 dressed, findings 235)."""
    monkeypatch.setattr(rating, "DTD_PLAYED_LAST_MIN", 2.0)  # handoff 979 has its own test
    from datetime import datetime, timezone
    monkeypatch.setattr(rating, "utcnow", lambda: datetime(2026, 10, 9, 16, tzinfo=timezone.utc))

    def matthews(start, injury="OUT"):
        return rate(monkeypatch, tmp_path, [dict(espn(101, "Auston Matthews", "TOR", "C", injury=injury), today_start=start)])["Auston Matthews"]
    no_game, tonight, started = matthews(None), matthews("2026-10-09T23:00:00Z"), matthews("2026-10-09T15:00:00Z")
    assert no_game["cr_dress_next"] == pytest.approx(rating.SKATER_INJURY_CAP["OUT"], abs=0.01)
    assert tonight["cr_dress_next"] == rating.OUT_TODAY_CAP
    assert tonight["cr_games"] == pytest.approx(no_game["cr_games"] - rating.SKATER_INJURY_CAP["OUT"] + rating.OUT_TODAY_CAP, abs=0.02)
    assert started["cr_games"] == no_game["cr_games"]  # his game already started: games left start tomorrow
    monkeypatch.setattr(rating, "DTD_MORNING_K", 1.0)  # the morning day-to-day lines lift (940) has its own test
    assert matthews("2026-10-09T23:00:00Z", "DAY_TO_DAY")["cr_games"] == matthews(None, "DAY_TO_DAY")["cr_games"]


def test_bare_status_word_keeps_the_last_real_note(monkeypatch, tmp_path):
    """ESPN replaces the real note with 'IR': the last real one is kept in injury_notes.json and still read, if his status
    is as severe, it wasn't a day-to-day note, and he hasn't played since (findings 236)."""
    notes_file = rating.INJURY_NOTES
    real = {"athlete_id": 103, "name": "David Pastrnak", "short": "Pastrnak (upper body) will undergo surgery Tuesday.", "long": "",
            "date": "2026-10-08T12:00Z"}
    bare = dict(real, short="IR", date="2026-10-09T10:00Z")

    def pasta(note, status="INJURY_RESERVE"):
        return rate(monkeypatch, tmp_path, [espn(103, "David Pastrnak", "BOS", "RW", injury=status)], injuries=[note])["David Pastrnak"]
    assert not notes_file.exists()
    # nothing kept yet: IR's caps by days to each game (handoff 629)
    assert rating.IR_DAY_CAPS[0] < pasta(bare)["cr_dress"] <= rating.IR_DAY_CAPS[2]
    assert pasta(real)["cr"] == 0
    kept = json.loads(notes_file.read_text())
    assert kept["103"]["short"] == real["short"] and kept["103"]["status"] == "INJURY_RESERVE" and kept["103"]["date"] == real["date"]
    assert pasta(bare)["cr"] == 0 and pasta(bare)["cr_why"]["back"] == {"games": "16"}
    assert json.loads(notes_file.read_text())["103"]["short"] == real["short"]  # a bare word never overwrites it
    assert pasta(bare, "DAY_TO_DAY")["cr_dress"] > 0.1  # a lesser status now: today's note
    assert pasta(dict(bare, short="out"), "OUT")["cr_dress"] > 0  # OUT is less severe than the IR it was written under
    # played since the note: it's old news
    notes_file.write_text(json.dumps({"103": {**kept["103"], "date": "2026-10-05T12:00Z"}}))
    assert pasta(bare)["cr_dress"] > 0
    # written under a day-to-day status: not carried
    notes_file.write_text(json.dumps({"103": {**kept["103"], "status": "DAY_TO_DAY"}}))
    assert pasta(bare)["cr_dress"] > 0
    # notes not seen in 60 days are dropped
    notes_file.write_text(json.dumps({"999": {"date": "2026-07-01T12:00Z", "short": "x", "seen": "2026-07-01"},
                                      "998": {"date": "2026-07-01T12:00Z", "short": "y", "seen": "2026-10-01"}}))
    pasta(bare)
    assert set(json.loads(notes_file.read_text())) == {"998"}
    # an unreadable file is treated as empty
    notes_file.write_text("not json")
    assert pasta(bare)["cr_dress"] > 0


def test_bare_status_word_keeps_a_goalie_out_for_the_season(monkeypatch, tmp_path):
    """Shesterkin's 'out for the remainder of the season' became 'ir': he stays out of the Season split (findings 236)."""
    note = {"athlete_id": 111, "name": "Joseph Woll", "short": "Woll will miss the remainder of the season.", "long": "",
            "date": "2026-10-08T12:00Z"}

    def toronto(n):
        return rate(monkeypatch, tmp_path, [espn(111, "Joseph Woll", "TOR", "G", injury="INJURY_RESERVE"),
                                            espn(112, "Anthony Stolarz", "TOR", "G")], injuries=[n])
    first = toronto(note)
    assert first["Joseph Woll"]["cr_season"] == 0
    later = toronto(dict(note, short="IR"))
    assert later["Joseph Woll"]["cr_season"] == 0 and later["Anthony Stolarz"]["cr_season"] == first["Anthony Stolarz"]["cr_season"]
    rating.INJURY_NOTES.unlink()
    assert toronto(dict(note, short="IR"))["Joseph Woll"]["cr_season"] > 0  # nothing kept: today's bare word only


def test_injury_note_wording_for_long_absences():
    """Long-absence phrases and return months the old parser missed, and stat lines it read as return dates (findings 236)."""
    day = date(2026, 10, 9)

    def note(short, long_=""):
        return rating.injury_note({"short": short, "long": long_, "name": "John Smith", "date": "2026-10-08T12:00Z"}, day)
    assert note("Smith (lower body) is out without a timetable.")["long"]
    assert note("Smith (upper body) is not expected back until November.")["days_left"] == 23
    assert note("Smith (upper body) is not expected back until November.")["long"]
    assert note("Smith (knee) is a few weeks away.")["long"]
    assert note("Smith (knee) will be out until at least mid-December.")["long"]
    assert note("Smith (knee) could be back before Christmas.")["long"]
    assert note("Smith (knee) is day-to-day.", "Smith is considered week-to-week by the team.")["long"]
    assert not note("Smith (knee) is day-to-day.", "Jones (knee) is week-to-week.")["long"]  # a teammate's sentence
    assert note("Smith (knee) is day-to-day.", "The team says it is unclear when he will return.")["long"]
    assert not note("Smith (knee) is day-to-day.", "He had surgery last summer.")["long"]  # surgery in the long comment is a recap
    assert not note("Smith (knee) met with hockey operations staff.")["long"]
    assert note("Smith (knee) requires an operation.")["long"]
    assert not note("Smith (illness) won't play Thursday.")["long"]
    # stat lines and old absences aren't return dates
    assert note("Smith (illness) is out; he has four points over five games.")["days_left"] is None
    assert note("Smith (hip) is out after he missed the final 26 games of 2025-26.")["days_left"] is None
    assert note("Smith (hip) will be out for the first three weeks of the season.")["days_left"] == pytest.approx(20)
    assert note("Smith (knee) is expected to miss 4-6 weeks.")["days_left"] == pytest.approx(34)


def test_one_game_out_note_expires_once_that_game_is_played(monkeypatch, tmp_path):
    """OUT for one named game: once his team has played after the note, the day-to-day cap (findings 236)."""
    monkeypatch.setattr(rating, "BEFORE_RETURN_LOGIT", 0.0)  # the caps alone; the stated-return cut is tested on its own

    def pasta(when, short="Pastrnak won't play Tuesday against Toronto."):
        inj = [{"athlete_id": 103, "name": "David Pastrnak", "short": short, "long": "", "date": when}]
        return rate(monkeypatch, tmp_path, [espn(103, "David Pastrnak", "BOS", "RW", injury="OUT")], injuries=inj)["David Pastrnak"]
    assert pasta("2026-10-08T14:00Z")["cr_dress_next"] == pytest.approx(rating.SKATER_INJURY_CAP["OUT"], abs=0.01)  # no game since
    assert pasta("2026-10-06T14:00Z")["cr_dress_next"] == pytest.approx(rating.SKATER_INJURY_CAP["DAY_TO_DAY"], abs=0.01)
    assert pasta("2026-10-06T14:00Z", "Pastrnak will miss two games.")["cr_dress_next"] == pytest.approx(rating.SKATER_INJURY_CAP["OUT"], abs=0.01)
    over = rating.one_game_out_over
    assert over({"short": "Smith won't play Saturday.", "date": "2026-10-07T14:00Z"}, {"2026-10-07"})  # 10 AM ET, game that night
    assert not over({"short": "Smith won't play Saturday.", "date": "2026-10-07T23:30Z"}, {"2026-10-07"})  # posted at 7:30 PM ET
    assert not over({"short": "Smith will miss 2-3 weeks.", "date": "2026-10-01T14:00Z"}, {"2026-10-07"})
    assert not over({"short": "Smith (knee) is out.", "date": "2026-10-01T14:00Z"}, {"2026-10-07"})


def test_season_out_share_also_goes_to_hurt_partners():
    """A goalie out for the season: his Season share goes to every other goalie, an injured one at half weight (findings 234)."""
    model = rating.Model()
    hist = [(f"2026-10-{d:02d}", [1, 1, 2, 1, 3][i % 5]) for i, d in enumerate(range(1, 21, 2))]

    def sea(injury, season_out):
        s = {}
        rating.goalie_starts(model, "NYR", [1, 2, 3], {"NYR": hist}, {1: 50, 2: 28, 3: 4}, ["2026-10-22"], date(2026, 10, 22),
                             season_share=s, injury=injury, season_out=season_out)
        return s
    base, gone = sea({}, ()), sea({1: 0.0, 2: 0.0}, {1})
    w2, w3 = rating.INJURED_TAKER_WEIGHT * base[2], base[3]
    assert gone[1] == 0
    assert gone[2] == pytest.approx(base[2] + base[1] * w2 / (w2 + w3))
    assert gone[3] == pytest.approx(base[3] + base[1] * w3 / (w2 + w3))


def test_back_to_back_no1_counts_only_goalies_still_here(monkeypatch):
    """Night 2: the no. 1 is the most-used of the goalies still on the team, not a departed one (findings 234)."""
    monkeypatch.setattr(rating, "UNTAGGED_START_CAP", 1.0)  # the untagged-goalie cap (944) has its own test
    monkeypatch.setattr(rating, "UNTAGGED_ONE_DAY_OFF_CAP", 1.0)
    monkeypatch.setattr(rating, "NIGHT2_CAP", 1.0); monkeypatch.setattr(rating, "NIGHT2_CAP_RESTED", 1.0)  # these rules, before handoff 833's cap
    model = rating.Model()
    seq = [9] * 12 + [2, 1, 2, 2]  # 9 was traded away; 2 is the no. 1 now and started night 1
    hist = [((date(2026, 10, 1) + timedelta(days=2 * i)).isoformat(), g) for i, g in enumerate(seq)]
    nxt = date.fromisoformat(hist[-1][0]) + timedelta(days=1)

    def p2(no1, other):
        monkeypatch.setattr(rating, "B2B_NIGHT2_NO1", no1)
        monkeypatch.setattr(rating, "B2B_NIGHT2_OTHER", other)
        out = {}
        rating.goalie_starts(model, "TOR", [1, 2], {"TOR": hist}, {1: 30, 2: 30, 9: 50}, [nxt.isoformat()], nxt, today_p=out)
        return out[2]
    assert p2(-0.8, 0.0) < p2(0.0, 0.0) - 0.01
    assert p2(0.0, 0.9) == pytest.approx(p2(0.0, 0.0))


def test_team_with_no_game_this_week_keeps_its_goalies_season(monkeypatch, tmp_path):
    """BOS has no game this week, or the rosters can't be read: its goalies keep their Season rating (findings 230)."""
    def goalies(fake, bos_games=3):
        return rate(monkeypatch, tmp_path, [espn(113, "Jeremy Swayman", "BOS", "G", games_left=bos_games), espn(111, "Joseph Woll", "TOR", "G"),
                                            espn(112, "Anthony Stolarz", "TOR", "G")], fake=fake)
    normal, bye, down = goalies(FakeSession()), goalies(FakeSession(bye=True), 0), goalies(FakeSession(roster_down={"TOR", "BOS"}))
    assert bye["Jeremy Swayman"]["cr_season"] == normal["Jeremy Swayman"]["cr_season"] > 0
    assert bye["Jeremy Swayman"]["cr_games"] == 0 and bye["Jeremy Swayman"]["cr_g_nights"] == {}
    for name in normal:  # rosters unreadable: the goalies who started for each team stand in
        assert down[name]["cr_season"] == normal[name]["cr_season"] > 0
        assert down[name]["cr_games"] == normal[name]["cr_games"]


def test_espn_free_agent_on_an_nhl_roster_gets_his_games(monkeypatch, tmp_path):
    """ESPN lists him as 'FA' but he plays for TOR: fetch.py's reschedule gives him its games (Bunting, findings 230)."""
    calls = []

    def reschedule(p, team):
        calls.append((p["name"], team))
        p.update(team="TOR", games=4, games_left=2, nights=[7, 9, 11, 13])
    p = rate(monkeypatch, tmp_path, [espn(101, "Auston Matthews", "FA", "C", games_left=0)], reschedule=reschedule)["Auston Matthews"]
    assert calls == [("Auston Matthews", "TOR")] and p["cr_games"] > 1.5 and p["cr"] > 0
    calls.clear()  # unsigned and yet to play: stays a free agent with no games (findings 216)
    rate(monkeypatch, tmp_path, [espn(101, "Auston Matthews", "FA", "C", games_left=0)], FakeSession(missed={1: {0, 1, 2, 3}}),
         reschedule=reschedule)
    assert calls == []


def test_espn_free_agent_goalie_on_an_nhl_roster_gets_his_games(monkeypatch, tmp_path):
    """Soderblom (Nov 9): ESPN lists a goalie as 'FA' while an NHL roster has him. He gets that team's games, so his starts
    never outnumber his games (P3, G1, G6 and G2 blocked the 6 AM publish); with nothing to reschedule him, no starts."""
    calls = []

    def reschedule(p, team):
        calls.append((p["name"], team))
        p.update(team="TOR", games=4, games_left=2, nights=[7, 9, 11, 13])
    p = rate(monkeypatch, tmp_path, [espn(999, "Joseph Woll", "FA", "G", games_left=0)], reschedule=reschedule)["Joseph Woll"]
    assert calls == [("Joseph Woll", "TOR")] and p["team"] == "TOR" and 0 < p["cr_games"] <= 2
    alone = rate(monkeypatch, tmp_path, [espn(999, "Joseph Woll", "FA", "G", games_left=0)])["Joseph Woll"]
    assert alone["cr_games"] == 0 and alone["cr_why"]["exp_starts"] == 0 and alone["cr"] == 0


def test_offseason_mover_rated_a_little_lower(monkeypatch, tmp_path):
    """On a new team since last season and with one team this season: Week points a game x 0.98 (handoff 667), Season x 0.965
    (findings 230)."""
    def matthews(mult, **kw):
        monkeypatch.setattr(rating, "OFFSEASON_MOVER_MULT", mult)
        monkeypatch.setattr(rating, "OFFSEASON_MOVER_MULT_WEEK", mult)
        return rate(monkeypatch, tmp_path, [espn(101, "Auston Matthews", "TOR", "C")], FakeSession(**kw))["Auston Matthews"]
    moved, plain = matthews(0.965, last_team={1: "BOS"}), matthews(1.0, last_team={1: "BOS"})
    assert moved["cr_fpg"] == pytest.approx(0.965 * plain["cr_fpg"], abs=0.01)  # both rounded to 2 places
    assert moved["cr_season"] < plain["cr_season"]
    assert matthews(0.965)["cr_fpg"] == matthews(1.0)["cr_fpg"]  # same team as last season
    # traded this season (2 games for BOS, then TOR): the in-season mover rules apply, not this
    assert matthews(0.965, last_team={1: "BOS"}, moved={1: 2})["cr_fpg"] == matthews(1.0, last_team={1: "BOS"}, moved={1: 2})["cr_fpg"]


def test_details_fields(run):
    """The why panel's numbers: a goalie's own points per start and team games counted, the share a player yet to play is
    given (findings 232), and the start chance by night (findings 236)."""
    by_name, _, _ = run
    for name in ("Joseph Woll", "Anthony Stolarz", "Jeremy Swayman"):
        p = by_name[name]
        assert p["cr_why"]["n10"] == 4 and p["cr_why"]["own_pps"] > 0
        assert sum(p["cr_g_nights"].values()) == pytest.approx(p["cr_why"]["exp_starts"], abs=0.02)
        assert all(0 <= q <= 1 for q in p["cr_g_nights"].values())
    sto = by_name["Anthony Stolarz"]
    assert set(sto["cr_g_nights"]) == {"2026-10-09", "2026-10-11"} and sto["cr_g_nights"]["2026-10-09"] == 1.0  # confirmed
    assert by_name["Brad Marchand"]["cr_why"]["season_share"] == rating.PRESEASON_INJURED["short"]
    assert by_name["Ryan Spooner"]["cr_why"]["season_share"] == round(rating.unplayed_share(80, 4), 2)  # BOS has played 4
    assert "season_share" not in by_name["Auston Matthews"]["cr_why"]
    assert all("cr_g_nights" not in p for p in by_name.values() if p["pos"] != "G")


def test_one_game_out_rule_uses_real_start_times(monkeypatch, tmp_path):
    """A pregame note posted after 5 PM ET (Bogosian 5:37 PM): with the game's start time, the game that night is the one
    he missed, so he's back to the day-to-day cap; a note posted after the puck dropped still waits (findings 241 (2))."""
    note = {"athlete_id": 103, "name": "David Pastrnak", "short": "Pastrnak won't play Wednesday.", "long": "",
            "date": "2026-10-07T21:37Z"}  # 5:37 PM ET on Oct 7, BOS's last game

    def pasta(starts=None):
        return rate(monkeypatch, tmp_path, [espn(103, "David Pastrnak", "BOS", "RW", injury="OUT")], FakeSession(starts=starts),
                    injuries=[note])["David Pastrnak"]["cr_dress_next"]
    assert pasta() == pytest.approx(rating.SKATER_INJURY_CAP["OUT"], abs=0.01)  # no start time: the 5 PM rule
    assert pasta({"2026-10-07": "2026-10-07T23:00:00Z"}) == pytest.approx(rating.SKATER_INJURY_CAP["DAY_TO_DAY"], abs=0.01)
    assert pasta({"2026-10-07": "2026-10-07T21:00:00Z"}) == pytest.approx(rating.SKATER_INJURY_CAP["OUT"], abs=0.01)  # in progress
    over = rating.one_game_out_over
    late = {"short": "Smith won't play Saturday.", "date": "2026-10-07T22:53Z"}  # 6:53 PM ET
    assert over(late, {"2026-10-07"}, {"2026-10-07": "2026-10-07T23:00:00Z"})
    assert not over(late, {"2026-10-07"}, {"2026-10-07": "2026-10-07T22:30:00Z"})
    assert over(dict(late, date="2026-10-07T14:00Z"), {"2026-10-07"}, {})  # no start: before 5 PM counts as before
    # ESPN listed him OUT again after that game: a fresh absence, not the one game (handoff 616); a bare 'out' that only
    # lagged (dated before the game) still counts as over
    starts = {"2026-10-07": "2026-10-07T23:00:00Z", "2026-10-09": "2026-10-09T23:00:00Z"}
    note = {"short": "Dahlin won't play Tuesday.", "date": "2026-10-07T15:00Z"}
    assert not over(dict(note, listed="2026-10-08T14:00Z"), {"2026-10-07"}, starts)
    assert over(dict(note, listed="2026-10-07T18:00Z"), {"2026-10-07"}, starts)
    assert not over(dict(note, listed="2026-10-08T14:00Z"), {"2026-10-07"}, {})  # no start: a later day is after
    stored = {"1": {"date": note["date"], "short": note["short"], "long": "", "status": "OUT"}}
    notes = {"1": {"date": "2026-10-08T14:00Z", "short": "out", "status": "OUT"}}
    rating.carry_injury_notes(notes, stored, {"1": "OUT"}, lambda *a: False, date(2026, 10, 8))
    assert notes["1"]["short"] == note["short"] and notes["1"]["listed"] == "2026-10-08T14:00Z"


def test_unsigned_free_agent_with_a_rostered_players_name_isnt_matched(monkeypatch, tmp_path):
    """ESPN's unsigned 'Matt Murray' (FA) shares a name with a rostered NHL goalie: only the rostered one gets his stats
    (findings 241 (4))."""
    players = [espn(111, "Joseph Woll", "TOR", "G"), espn(999, "Joseph Woll", "FA", "G", games_left=0)]
    rate(monkeypatch, tmp_path, players)
    real, ghost = players
    assert real["nhl_id"] == 11 and real["cr_season"] > 0
    assert ghost["nhl_id"] is None and not ghost["cr_matched"] and ghost["cr_season"] == 0
    alone = rate(monkeypatch, tmp_path, [espn(999, "Joseph Woll", "FA", "G", games_left=0)])["Joseph Woll"]
    assert alone["nhl_id"] == 11  # nobody on ESPN's rosters has the name: matched as before


def test_goalie_dropped_after_the_first_puck_counts_only_tonight(monkeypatch, tmp_path):
    """A pending drop keeps only today's game for his fantasy team (findings 241 (3)): at most tonight's start chance, and
    no start chances after today."""
    def sway(games_left, **kw):
        return rate(monkeypatch, tmp_path, [dict(espn(113, "Jeremy Swayman", "BOS", "G", games_left=games_left), **kw)])["Jeremy Swayman"]
    kept, dropped = sway(2), sway(1, pending_drop=True)
    assert kept["cr_games"] > 1.5
    assert dropped["cr_games"] <= 1 and dropped["cr_games"] == pytest.approx(dropped["cr_why"]["p_today"], abs=0.01)
    assert set(dropped["cr_g_nights"]) <= {TODAY.isoformat()}
    gone = sway(0, pending_drop=True)
    assert gone["cr_games"] == 0 and gone["cr"] == 0


def test_kept_note_edge_cases(monkeypatch, tmp_path):
    """Three ways the kept injury note could be lost (findings 241 (5))."""
    notes_file = rating.INJURY_NOTES
    real = {"athlete_id": 103, "name": "David Pastrnak", "short": "Pastrnak (upper body) will undergo surgery Tuesday.", "long": "",
            "date": "2026-10-07T23:30Z"}  # 7:30 PM ET during BOS's Oct 7 game, which he played
    bare = dict(real, short="IR", date="2026-10-09T10:00Z")

    def pasta(note, fake=None):
        return rate(monkeypatch, tmp_path, [espn(103, "David Pastrnak", "BOS", "RW", injury="INJURY_RESERVE")], fake,
                    injuries=[note])["David Pastrnak"]
    # (2) a note posted during a game he played isn't old news
    assert pasta(real)["cr"] == 0
    assert pasta(bare)["cr"] == 0
    assert pasta(bare, FakeSession(starts={"2026-10-07": "2026-10-07T23:00:00Z"}))["cr"] == 0  # started before the note
    assert pasta(bare, FakeSession(starts={"2026-10-07": "2026-10-08T00:00:00Z"}))["cr"] > 0  # he played after it
    # (1) a note in use is seen today, so a season-out note shown as 'ir' for 60+ days isn't pruned
    old = {"date": "2026-08-01T12:00Z", "short": "Marchand will miss the remainder of the season.", "long": "",
           "name": "Brad Marchand", "status": "INJURY_RESERVE", "seen": "2026-08-01"}
    notes_file.write_text(json.dumps({"109": old}))
    m = rate(monkeypatch, tmp_path, [espn(109, "Brad Marchand", "BOS", "LW", injury="INJURY_RESERVE")],
             injuries=[{"athlete_id": 109, "name": "Brad Marchand", "short": "ir", "long": "", "date": "2026-10-09T10:00Z"}])
    assert m["Brad Marchand"]["cr"] == 0
    assert json.loads(notes_file.read_text())["109"]["seen"] == TODAY.isoformat()
    # (3) a note on a player outside the data keeps the feed's own status, so it can be carried later
    notes_file.unlink()
    rate(monkeypatch, tmp_path, [espn(101, "Auston Matthews", "TOR", "C")],
         injuries=[dict(real, athlete_id=555, name="Someone Else", status="Injured Reserve")])
    assert json.loads(notes_file.read_text())["555"]["status"] == "INJURY_RESERVE"


def test_next_up_power_play_defenseman():
    """The top PP D (1+ PP min/G) missed the last game or is OUT: the next healthy D who played it gets the boost (findings 310 (5))."""
    tg = {"TOR": [1, 2, 3, 4, 5, 6]}
    game = lambda pid, name, g, pp, pos="D": {"game": g, "team": "TOR", "pos": pos, "pptoi": pp, "name": name}
    logs = {
        1: [game(1, "Top D", g, 3.0) for g in (1, 2, 3, 4, 5)],  # missed game 6
        2: [game(2, "Second D", g, 1.5) for g in (1, 2, 3, 4, 5, 6)],
        3: [game(3, "Third D", g, 0.5) for g in (1, 2, 3, 4, 5, 6)],
        4: [game(4, "PP forward", g, 4.0, "C") for g in (1, 2, 3, 4, 5, 6)],
    }
    assert rating.next_up_pp_d(logs, tg, set()) == {2: "Top D"}
    logs[1].append(game(1, "Top D", 6, 3.0))
    assert rating.next_up_pp_d(logs, tg, set()) == {}  # he played: nothing
    assert rating.next_up_pp_d(logs, tg, {1}) == {2: "Top D"}  # ESPN has him out
    assert rating.next_up_pp_d(logs, tg, {1, 2}) == {3: "Top D"}  # the second is out too: the third steps up
    for g in logs[1]:
        g["pptoi"] = 0.8
    assert rating.next_up_pp_d(logs, tg, {1}) == {}  # under 1 PP min/G: no PP role to hand on


def test_season_age_adjustment():
    """Season FP/G + 0.01 a year under 24, - 0.009 a year over 29; nothing without a birth date (findings 310 (3))."""
    today = date(2026, 10, 12)
    assert rating.season_age_adj(None, today) == 0.0
    assert rating.season_age_adj(date(2000, 10, 12), today) == pytest.approx(0.0, abs=1e-3)  # 26
    assert rating.season_age_adj(date(2006, 10, 12), today) == pytest.approx(0.04, abs=1e-3)  # 20
    assert rating.season_age_adj(date(1991, 10, 12), today) == pytest.approx(-0.054, abs=1e-3)  # 35


def test_season_rating_carries_age(run):
    by_name, _, _ = run
    old, young = by_name["Elias N. Pettersson"], by_name["Zack Bolduc"]
    for p, sign in ((old, -1), (young, 1)):
        w = p["cr_why"]
        assert w.get("age_adj") is None or w["age_adj"] * sign > 0
    assert young["cr_why"]["age_adj"] == pytest.approx(0.03, abs=0.005)
    assert old["cr_why"]["age_adj"] == pytest.approx(-0.08, abs=0.005)
    assert "age_adj" not in by_name["Auston Matthews"]["cr_why"]  # 29: no adjustment


def test_season_games_left_for_a_traded_player_yet_to_play():
    """His old team's schedule is cut at his last game, but games left counts the team's games so far (review item 2)."""
    model = rating.Model()
    games = [{"game": g, "team": "TOR"} for g in (1, 2, 3)]
    f = {"is_D": False}
    cut = rating.season_dress_features(games, "TOR", [1, 2, 3], f, {}, None, 2.0, model.season_lr["markov"], played=8)
    full = rating.season_dress_features(games, "TOR", [1, 2, 3], f, {}, None, 2.0, model.season_lr["markov"])
    assert cut["games_left"] == rating.SEASON_GAMES - 8 and full["games_left"] == rating.SEASON_GAMES - 3


def test_season_range_brackets_the_season_rating(run):
    """Every matched skater gets an 80% Season range around his Season rating, never below 0 (findings 345)."""
    by_name, _, _ = run
    rated = [p for p in by_name.values() if p["pos"] != "G" and p["cr_matched"]]
    assert rated
    for p in rated:
        lo, hi = p["cr_why"]["season_range"]
        assert 0 <= lo <= p["cr_season"] + 0.01 and hi >= p["cr_season"] - 0.01, (p["name"], lo, hi, p["cr_season"])
        assert p["cr_why"].get("exp") in (None, "rookie", "year 2")


def test_season_range_leans_up_for_rookies():
    """Rookies and second-year forwards finish further above their Season rating than veterans (findings 345)."""
    m = rating.Model()
    vet, exp = m.season_range(1.0, False, 80, 80)
    assert exp == "veteran"
    rookie, exp = m.season_range(1.0, False, 10, 0)
    assert exp == "rookie" and rookie[1] > vet[1]
    assert m.season_range(1.0, False, 70, 10)[1] == "year 2"
    assert m.season_range(0.1, True, 0, 0)[0][0] == 0  # the low end never goes below 0
    assert m.season_range(1.0, False, 20, 0, age=33)[1] == "veteran"  # a veteran back from injury isn't a rookie


def test_season_share_follows_the_save_pct_gap(monkeypatch):
    """The goalie stopping more pucks than his partners gets more of the Season share; nightly starts don't change
    (findings 330 (1), handoff 270)."""
    prev = {1: (50, 0.0, 1500, 1650), 2: (30, 0.0, 800, 900)}
    games = [{"id": 1, "sv": 280, "sa": 300}, {"id": 2, "sv": 250, "sa": 290}]
    sv, lg = rating.shrunk_save_pcts(games, prev)
    assert sv[1] > sv[2] and 0.85 < lg < 0.95
    model = rating.Model()
    hist = [((date(2026, 10, 1) + timedelta(days=2 * i)).isoformat(), 1 if i % 3 else 2) for i in range(9)]
    def run(sp):
        sea, today = {}, {}
        e = rating.goalie_starts(model, "TOR", [1, 2], {"TOR": hist}, {1: 50, 2: 30}, ["2026-10-20"], date(2026, 10, 20),
                                 today_p=today, season_share=sea, save_pcts=sp)
        return sea, e
    k = rating.SAVE_GAP_NEXT
    (on, e_on), (off, e_off) = run((sv, lg)), run(None)
    gap1 = (sv[1] - sv[2]) * 100
    assert on[1] == pytest.approx(off[1] + rating.SAVE_GAP_SEASON[0] + rating.SAVE_GAP_SEASON[1] * gap1)
    assert on[2] == pytest.approx(off[2] + rating.SAVE_GAP_SEASON[0] - rating.SAVE_GAP_SEASON[1] * gap1)
    monkeypatch.setattr(rating, "SAVE_GAP_NEXT", 0.0)
    assert run((sv, lg))[1] == e_off  # the Season term alone leaves nightly starts as they were
    # handoff 835: the nightly term moves the better goalie up on a rested night, not on night 2 of a back-to-back
    assert k > 0 and gap1 > 0
    assert e_on[1] > e_off[1] + 0.02 and e_on[1] + e_on[2] == pytest.approx(e_off[1] + e_off[2])
    def night2(c, sp):
        monkeypatch.setattr(rating, "SAVE_GAP_NEXT", c)
        today = {}
        rating.goalie_starts(model, "TOR", [1, 2], {"TOR": hist}, {1: 50, 2: 30}, ["2026-10-18"], date(2026, 10, 18),
                             today_p=today, save_pcts=sp)
        return today
    assert night2(k, (sv, lg)) == pytest.approx(night2(0.0, (sv, lg)))


def test_goalie_season_is_on_the_skaters_scale(run):
    """A goalie with any share of his team's starts gets intercept + slope x (share x pts/start), so goalie Season values
    sit on the skaters' scale (findings 330 (2), handoff 271)."""
    players, _, _ = run
    a, b = rating.GOALIE_SEASON_SCALE
    for name in ("Joseph Woll", "Anthony Stolarz", "Jeremy Swayman"):
        s = players[name]["cr_season"]
        assert s == 0 or s >= a - 0.01, (name, s)
    assert 0.2 < a < 0.5 and 0.5 < b < 1


def test_finished_weeks_of_nhl_stats_are_cached(monkeypatch, tmp_path):
    """With NHL_CACHE set, a week that ended 3+ days ago is read from disk after the first call; recent weeks and season
    totals always ask the API (speed audit plan 3)."""
    monkeypatch.setattr(rating, "NHL_CACHE", str(tmp_path))
    monkeypatch.setattr(rating, "et_date", lambda: date(2026, 10, 20))
    calls = []

    class S:
        def get(self, url, params=None, headers=None, timeout=None):
            calls.append(params.get("cayenneExp"))
            return Resp({"data": [{"playerId": len(calls)}]})
    first = rating.stats_report(S(), "skater/summary", 20262027, "2026-10-06", "2026-10-12")
    assert rating.stats_report(S(), "skater/summary", 20262027, "2026-10-06", "2026-10-12") == first and len(calls) == 1
    rating.stats_report(S(), "skater/summary", 20262027, "2026-10-13", "2026-10-19")
    rating.stats_report(S(), "skater/summary", 20262027, "2026-10-13", "2026-10-19")  # ended yesterday: not cached
    rating.stats_report(S(), "skater/summary", 20262027)
    rating.stats_report(S(), "skater/summary", 20262027)  # season totals: not cached
    assert len(calls) == 5 and len([f for f in tmp_path.iterdir() if f.is_file()]) == 1


def test_nhl_stats_outage_uses_last_saved_copy(monkeypatch, tmp_path):
    """When the stats API fails (Dec 17 2026: every query answered 400 "Unsupported request", so the 6:11 AM page had no
    Claude Rating), a query reads the newest answer an earlier run saved; with no saved copy it still raises (handoff 984)."""
    monkeypatch.setattr(rating, "NHL_CACHE", str(tmp_path))
    monkeypatch.setattr(rating, "et_date", lambda: date(2026, 12, 17))
    monkeypatch.setattr(rating.time, "sleep", lambda x: None)
    monkeypatch.setattr(rating, "STATS_FALLBACKS", [])
    monkeypatch.setattr(rating, "STATS_SEED", tmp_path / "seed")
    down = []

    class S:
        def get(self, url, params=None, headers=None, timeout=None):
            if down:
                raise requests.HTTPError("400 Client Error: Bad Request")
            return Resp({"data": [{"playerId": 8, "cayenne": params.get("cayenneExp")}]})
    week = rating.stats_report(S(), "skater/summary", 20262027, "2026-12-13", "2026-12-15")
    totals = rating.stats_report(S(), "skater/summary", 20262027)
    teams = rating.stats_report(S(), "skater/summary", 20262027, teams=True)
    down.append(1)
    # next day the current week's span ends a day later: the saved copy (through Dec 15) stands in
    assert rating.stats_report(S(), "skater/summary", 20262027, "2026-12-13", "2026-12-16") == week
    assert rating.stats_report(S(), "skater/summary", 20262027) == totals
    assert rating.stats_report(S(), "skater/summary", 20262027, teams=True) == teams
    assert rating.STATS_FALLBACKS == ["skater/summary"] * 3
    with pytest.raises(requests.RequestException):
        rating.stats_report(S(), "skater/realtime", 20262027)


def test_nhl_stats_outage_falls_back_to_the_committed_seed(monkeypatch, tmp_path):
    """A query with no last saved copy (a season total no run had asked for since the copies began, Dec 17 2026) reads the
    committed seed built from the research cache; so do relief appearances. The run's own last copy wins over the seed."""
    import gzip
    seed = tmp_path / "seed"
    seed.mkdir()
    (seed / "skater-summary_20252026_teams.json.gz").write_bytes(gzip.compress(json.dumps([{"playerId": 5, "src": "seed"}]).encode()))
    (seed / "goalie-summary_20252026_relief.json.gz").write_bytes(gzip.compress(json.dumps(
        [{"playerId": 31, "saves": 10, "goalsAgainst": 1}]).encode()))
    monkeypatch.setattr(rating, "STATS_SEED", seed)
    monkeypatch.setattr(rating, "NHL_CACHE", str(tmp_path / "cache"))
    monkeypatch.setattr(rating.time, "sleep", lambda x: None)
    monkeypatch.setattr(rating, "STATS_FALLBACKS", [])

    class Down:
        def get(self, url, params=None, headers=None, timeout=None):
            raise requests.HTTPError("400 Client Error: Bad Request")
    assert rating.stats_report(Down(), "skater/summary", 20252026, teams=True) == [{"playerId": 5, "src": "seed"}]
    assert rating.relief_points(Down(), 20252026) == {31: pytest.approx(1.0)}
    last = tmp_path / "cache" / "last"
    last.mkdir(parents=True)
    (last / "skater-summary_20252026_teams.json").write_text(json.dumps([{"playerId": 5, "src": "last"}]))
    assert rating.stats_report(Down(), "skater/summary", 20252026, teams=True) == [{"playerId": 5, "src": "last"}]
    assert rating.STATS_FALLBACKS == ["skater/summary", "goalie/summary relief", "skater/summary"]
    assert rating.relief_points(Down(), 20242025) == {}  # no seed for it: empty, as before


def _apiweb_game():
    """One finished game, STL at BOS on Dec 17: a power-play goal by 11 (assist 12), a goal with BOS's goalie pulled, BOS's
    starter beaten (W for STL's 30, who played it all), a missed and a blocked attempt by 11."""
    box = {"gameDate": "2026-12-17", "awayTeam": {"id": 19, "abbrev": "STL"}, "homeTeam": {"id": 6, "abbrev": "BOS"},
           "playerByGameStats": {
               "awayTeam": {"forwards": [{"playerId": 11, "name": {"default": "A. One"}, "position": "C", "goals": 1, "assists": 0,
                                          "points": 1, "sog": 3, "hits": 2, "blockedShots": 1, "pim": 2, "toi": "18:30"},
                                         {"playerId": 12, "name": {"default": "B. Two"}, "position": "L", "goals": 1, "assists": 1,
                                          "points": 2, "sog": 1, "hits": 0, "blockedShots": 0, "pim": 0, "toi": "15:00"}],
                            "defense": [], "goalies": [
                                {"playerId": 30, "starter": True, "decision": "W", "goalsAgainst": 0, "saves": 25,
                                 "shotsAgainst": 25, "toi": "60:00"},
                                {"playerId": 31, "starter": False, "goalsAgainst": 0, "saves": 0, "shotsAgainst": 0, "toi": "00:00"}]},
               "homeTeam": {"forwards": [], "defense": [{"playerId": 21, "name": {"default": "C. Three"}, "position": "D",
                                                         "goals": 0, "assists": 0, "points": 0, "sog": 0, "hits": 4,
                                                         "blockedShots": 3, "pim": 0, "toi": "22:10"}],
                            "goalies": [{"playerId": 40, "starter": True, "decision": "L", "goalsAgainst": 1, "saves": 30,
                                         "shotsAgainst": 31, "toi": "58:00"}]}}}
    per = lambda n: {"number": n, "periodType": "REG"}
    pbp = {"rosterSpots": [{"playerId": 11, "firstName": {"default": "Al"}, "lastName": {"default": "One"}, "positionCode": "C"},
                           {"playerId": 12, "firstName": {"default": "Bo"}, "lastName": {"default": "Two"}, "positionCode": "L"},
                           {"playerId": 21, "firstName": {"default": "Cy"}, "lastName": {"default": "Three"}, "positionCode": "D"},
                           {"playerId": 30, "firstName": {"default": "Gus"}, "lastName": {"default": "Goalie"}, "positionCode": "G"}],
           "plays": [
               {"typeDescKey": "faceoff", "periodDescriptor": per(1), "timeInPeriod": "00:00", "situationCode": "1551"},
               {"typeDescKey": "penalty", "periodDescriptor": per(1), "timeInPeriod": "05:00", "situationCode": "1541"},
               {"typeDescKey": "goal", "periodDescriptor": per(1), "timeInPeriod": "06:00", "situationCode": "1541",
                "details": {"eventOwnerTeamId": 19, "scoringPlayerId": 11, "assist1PlayerId": 12}},
               {"typeDescKey": "missed-shot", "periodDescriptor": per(1), "timeInPeriod": "07:00", "situationCode": "1551",
                "details": {"shootingPlayerId": 11}},
               {"typeDescKey": "blocked-shot", "periodDescriptor": per(2), "timeInPeriod": "01:00", "situationCode": "1551",
                "details": {"shootingPlayerId": 11, "blockingPlayerId": 21}},
               {"typeDescKey": "goal", "periodDescriptor": per(3), "timeInPeriod": "19:00", "situationCode": "1560",
                "details": {"eventOwnerTeamId": 19, "scoringPlayerId": 12}},
               {"typeDescKey": "goal", "periodDescriptor": {"number": 5, "periodType": "SO"}, "timeInPeriod": "00:00",
                "situationCode": "1010", "details": {"eventOwnerTeamId": 19, "scoringPlayerId": 11}}]}
    shifts = [{"typeCode": 517, "playerId": 11, "teamId": 19, "period": 1, "startTime": "04:30", "endTime": "06:00"},
              {"typeCode": 517, "playerId": 21, "teamId": 6, "period": 1, "startTime": "05:30", "endTime": "06:00"}]
    return box, pbp, shifts


def test_stats_outage_fills_missing_nights_from_box_scores(monkeypatch, tmp_path):
    """While the stats API is down, games after the saved copy come from api-web's box score, play-by-play and the shift
    chart in the stats API's row shape: Dec 17 2026's games were missing, so 8 skaters who dressed showed as sitting and 6 who
    sat as playing (handoff 987). A new week with no saved copy still gets its games; with api-web down too it raises."""
    monkeypatch.setattr(rating, "NHL_CACHE", str(tmp_path))
    monkeypatch.setattr(rating, "et_date", lambda: date(2026, 12, 18))
    monkeypatch.setattr(rating.time, "sleep", lambda x: None)
    monkeypatch.setattr(rating, "STATS_FALLBACKS", [])
    monkeypatch.setattr(rating, "STATS_SEED", tmp_path / "seed")
    monkeypatch.setattr(rating, "APIWEB_REPORTS", {})
    box, pbp, shifts = _apiweb_game()
    calls, web_down = [], []
    old = {"playerId": 11, "gameId": 2026020540, "gameDate": "2026-12-15", "skaterFullName": "Al One"}

    class S:
        def get(self, url, params=None, headers=None, timeout=None):
            calls.append(url)
            if "shiftcharts" in url:
                return Resp({"data": shifts})
            if "/stats/rest/" in url:
                raise requests.HTTPError("400 Client Error: Bad Request")
            if web_down:
                raise requests.ConnectionError("down")
            if "/schedule/" in url:
                game = lambda gid, state: {"id": gid, "gameType": 2, "gameState": state, "season": 20262027}
                return Resp({"gameWeek": [{"date": "2026-12-15", "games": [game(2026020540, "OFF")]},
                                          {"date": "2026-12-17", "games": [game(2026020551, "OFF")]},
                                          {"date": "2026-12-18", "games": [game(2026020560, "LIVE")]}]})
            if url.endswith("/boxscore"):
                return Resp(box)
            if url.endswith("/play-by-play"):
                return Resp(pbp)
            raise AssertionError(url)
    last = tmp_path / "last"
    last.mkdir()
    (last / "skater-summary_20262027_2026-12-13.json").write_text(json.dumps([old]))
    rows = rating.stats_report(S(), "skater/summary", 20262027, "2026-12-13", "2026-12-17")
    assert rows[0] == old and [r["playerId"] for r in rows[1:]] == [11, 12, 21]  # the saved game kept, Dec 17 added
    one, two, three = rows[1:]
    assert one["skaterFullName"] == "Al One" and one["teamAbbrev"] == "STL" and one["homeRoad"] == "R"
    assert one["ppPoints"] == 1 and two["ppPoints"] == 1 and two["shPoints"] == 0  # the 5-on-4 goal; the empty-net one is even
    assert one["goals"] == 1 and one["shots"] == 3 and one["timeOnIcePerGame"] == 18 * 60 + 30 and one["gameDate"] == "2026-12-17"
    assert three["positionCode"] == "D" and three["homeRoad"] == "H"
    rt = {r["playerId"]: r for r in rating.stats_report(S(), "skater/realtime", 20262027, "2026-12-13", "2026-12-17")}
    assert rt[11]["totalShotAttempts"] == 5 and rt[21]["hits"] == 4 and rt[21]["blockedShots"] == 3  # 3 on goal, missed, blocked
    toi = {r["playerId"]: r for r in rating.stats_report(S(), "skater/timeonice", 20262027, "2026-12-13", "2026-12-17")}
    assert toi[11]["ppTimeOnIce"] == 60 and toi[11]["shTimeOnIce"] == 0  # on 4:30-6:00, power play from 5:00
    assert toi[21]["shTimeOnIce"] == 30 and toi[12]["ppTimeOnIce"] == 0
    goalies = {r["playerId"]: r for r in rating.stats_report(S(), "goalie/summary", 20262027, "2026-12-13", "2026-12-17")}
    assert set(goalies) == {30, 40}  # the backup who never went in has no row, as in the stats API
    assert goalies[30]["wins"] == 1 and goalies[30]["shutouts"] == 1 and goalies[30]["gamesStarted"] == 1
    assert goalies[40]["losses"] == 1 and goalies[40]["shutouts"] == 0 and goalies[40]["timeOnIce"] == 58 * 60
    assert rating.goalie_fp(goalies[30]) == pytest.approx(2 + 5 + 3)
    # each game read once a run, whatever the report (the Dec 15 one too: no saved copy of the other reports has it)
    assert sum("/boxscore" in u for u in calls) == 2
    # Sunday: a new week no run saved before the outage
    new_week = rating.stats_report(S(), "skater/summary", 20262027, "2026-12-17", "2026-12-17")
    assert [r["playerId"] for r in new_week] == [11, 12, 21]
    web_down.append(1)
    monkeypatch.setattr(rating, "APIWEB_REPORTS", {})
    with pytest.raises(requests.RequestException):
        rating.stats_report(S(), "skater/summary", 20262027, "2026-12-20", "2026-12-20")


def test_committed_stats_seed_files_read():
    """Every committed seed file is a gzipped list of rows with player ids (handoff 984)."""
    import gzip
    for f in rating.STATS_SEED.glob("*.json.gz"):
        rows = json.loads(gzip.decompress(f.read_bytes()))
        assert isinstance(rows, list) and all("playerId" in r for r in rows[:5]), f.name


def test_pulled_goalie_loses_a_little_season_share():
    """A goalie pulled from his latest start loses PULLED_SEASON of his Season share; nightly starts don't change, and a
    goalie the no-decision cut already covers loses nothing more (findings 330 (3), handoff 272)."""
    model = rating.Model()
    hist = [((date(2026, 10, 1) + timedelta(days=2 * i)).isoformat(), 1 if i % 3 else 2) for i in range(9)]
    def run(pulled, last_start=None):
        sea = {}
        e = rating.goalie_starts(model, "TOR", [1, 2], {"TOR": hist}, {1: 50, 2: 30}, ["2026-10-20"], date(2026, 10, 20),
                                 today_p={}, season_share=sea, last_start=last_start, pulled=pulled)
        return sea, e
    (on, e_on), (off, e_off) = run({1}), run(())
    assert on[1] == pytest.approx(off[1] - rating.PULLED_SEASON) and on[2] == pytest.approx(off[2])
    assert e_on == e_off  # Season only
    nd = (1, rating.last_start_shift({"ga": 1, "sv": 20, "sa": 21, "toi": 2300, "wins": 0, "losses": 0, "otl": 0}))
    assert nd[1][0] == rating.NO_DECISION_LOGIT
    assert run({1}, nd)[0] == run((), nd)[0]



def test_pulled_old_backup_keeps_a_season_share():
    """Rule G4: an old backup whose age cut left him at the healthy floor and who was then pulled keeps a share above 0,
    so the Season rating isn't zeroed while the Week still expects him to start (Reimer NYR, Oct 27); an injured one
    (ESPN at 0) still drops to 0."""
    model = rating.Model()
    hist = [((date(2026, 10, 1) + timedelta(days=2 * i)).isoformat(), 1 if i % 3 else 2) for i in range(9)]
    def run(pulled, injury=None):
        sea = {}
        rating.goalie_starts(model, "TOR", [1, 2], {"TOR": hist}, {1: 50, 2: 30}, ["2026-10-20"], date(2026, 10, 20),
                             today_p={}, season_share=sea, pulled=pulled, ages={2: 90}, team_left=82, injury=injury)
        return sea[2]
    assert run(()) == pytest.approx(rating.GOALIE_SEASON_FLOOR)  # the age cut stops at the floor
    assert run({2}) > 0
    assert run({2}, {2: 0.0}) == 0

def test_durable_skater_out_long_comes_back_sooner():
    """Out 6+ team games: last season's dress rate raises the Season dress share, FP/G lowers it a little; players out
    fewer games are unchanged (findings 330 (4), handoff 273)."""
    model = rating.Model()
    team = list(range(1, 21))
    def share(played, gp):
        gl = [{"game": g, "team": "TOR", "toi": 17.0, "date": f"2026-11-{g:02d}"} for g in played]
        f = {"dressed3": sum(g in played for g in team[-3:]) / 3, "dressed10": sum(g in played for g in team[-10:]) / 10,
             "std_toi": 17.0, "l5_toi": 17.0, "std_pptoi": 2.0, "is_D": 0.0}
        df = rating.dress_features(gl, "TOR", team, f, date(2026, 11, 21))
        x = rating.season_dress_features(gl, "TOR", team, f, df, {"gp": gp}, 2.0, model.season_lr["markov"])
        return model.season_dress(x), x
    (on, x), off = share(team[:10], 82), None
    a, b = rating.DURABLE_OUT
    rating.DURABLE_OUT = (0.0, 0.0)
    try:
        off = share(team[:10], 82)[0]
        healthy_off = share(team, 82)[0]
    finally:
        rating.DURABLE_OUT = (a, b)
    z = lambda p: math.log(p / (1 - p))
    assert x["os_long"] == 1.0 and z(on) - z(off) == pytest.approx(a * 1.0 + b * 2.0)
    assert share(team, 82)[0] == pytest.approx(healthy_off)


def test_offseason_goalie_mover_carries_his_old_rate_adjusted_for_the_team_change(monkeypatch, tmp_path):
    """Swayman played last season for TOR (points% 0.65) and now for BOS (0.45): his Season pts/start drops by
    3 x 0.20 x 15 / (his starts + 15); the Week rating is unchanged (findings 330 (5), handoff 274)."""
    def sway(**kw):
        return rate(monkeypatch, tmp_path, [espn(113, "Jeremy Swayman", "BOS", "G")], fake=FakeSession(**kw))["Jeremy Swayman"]
    moved, stay = sway(last_team={13: "TOR"}), sway()
    assert moved["cr"] == stay["cr"] and moved["cr_season"] < stay["cr_season"]
    assert "mover_pps" in moved["cr_why"] and "mover_pps" not in stay["cr_why"]
    assert moved["cr_why"]["mover_pps"] < moved["cr_why"]["own_pps"]


def test_no1_next_game_sunday_after_a_day_off_and_on_the_road(monkeypatch):
    """The no. 1's next-game chance drops on a Sunday or Monday after one day off (findings 254, handoff 291), and
    on the road otherwise (findings 257, handoff 292); later games and home games keep their rules."""
    monkeypatch.setattr(rating, "UNTAGGED_START_CAP", 1.0)  # the untagged-goalie caps (944, 945) have their own test
    monkeypatch.setattr(rating, "UNTAGGED_ONE_DAY_OFF_CAP", 1.0)
    model = rating.Model()
    # Fri Oct 16 2026 is the last game played; goalie 1 started most of the last 20
    hist = [((date(2026, 10, 16) - timedelta(days=2 * (8 - i))).isoformat(), 2 if i % 4 == 0 else 1) for i in range(9)]
    def p1(day, road=()):
        out = {}
        rating.goalie_starts(model, "TOR", [1, 2], {"TOR": hist}, {1: 50, 2: 30}, [day], date(2026, 10, 17), by_date=out, road=road)
        return out[1][day]
    def without(fn):
        old = rating.SUNMON_REST1_NO1_LOGIT, rating.ROAD_NO1_LOGIT
        rating.SUNMON_REST1_NO1_LOGIT = rating.ROAD_NO1_LOGIT = 0.0
        try:
            return fn()
        finally:
            rating.SUNMON_REST1_NO1_LOGIT, rating.ROAD_NO1_LOGIT = old
    sun, tue = "2026-10-18", "2026-10-20"
    assert p1(sun) < without(lambda: p1(sun))  # Sunday after one day off
    assert p1(sun, {sun}) == p1(sun)  # the road cut doesn't stack on it
    assert p1(tue) == without(lambda: p1(tue))  # Tuesday at home: unchanged
    assert p1(tue, {tue}) < p1(tue)  # Tuesday on the road


def test_no1_by_opponent_form_and_rest():
    """Handoff 333 (findings 262-263): the no. 1's logit gets +0.2 per 0.10 of opponent points% above .550, +0.2 - 0.25 per
    straight start without a win (cap 3, half weight 2+ games ahead), and +0.4 after 3+ days without a game."""
    model = rating.Model()
    hist = [((date(2026, 10, 16) - timedelta(days=2 * (8 - i))).isoformat(), 2 if i % 4 == 0 else 1) for i in range(9)]
    tue, wed, sat = "2026-10-20", "2026-10-21", "2026-10-24"
    def p1(days, **kw):
        out = {}
        rating.goalie_starts(model, "TOR", [1, 2], {"TOR": hist}, {1: 50, 2: 30}, days, date(2026, 10, 17), by_date=out, **kw)
        return out[1]
    base = p1([tue, wed, sat])
    hot = p1([tue, wed, sat], opp={}, nonwins={})  # rested 4 days, last start a win: +0.6 on Tuesday
    cold = p1([tue, wed, sat], opp={}, nonwins={1: 5})  # 3 non-wins (capped): -0.55 next game, half later
    strong = p1([tue, wed, sat], opp={tue: 2.0, sat: -1.0}, nonwins={1: 1})
    assert hot[tue] > base[tue] and cold[tue] < base[tue] and strong[tue] > p1([tue, wed, sat], opp={}, nonwins={1: 1})[tue]
    assert cold[sat] > p1([tue, wed, sat], opp={}, nonwins={1: 9})[sat] - 1e-9 and cold[sat] < hot[sat]
    assert p1([tue], opp={tue: 2.0}) == p1([tue])  # without nonwins nothing changes


def test_no1_after_split_back_to_back_and_backup_results(monkeypatch):
    """Handoffs 334-335 (findings 264-267), next game only: +0.8 when the no. 1 started one night of a back-to-back and the
    next game is 2 days after night 2; +0.8 when a backup started and didn't win the last game; -0.6 when the latest backup
    start was a win 2-3 team games ago."""
    monkeypatch.setattr(rating, "UNTAGGED_START_CAP", 1.0)  # the untagged-goalie cap (944) has its own test
    monkeypatch.setattr(rating, "UNTAGGED_ONE_DAY_OFF_CAP", 1.0)
    model = rating.Model()
    def p1(hist, wins, days, **kw):
        out = {}
        rating.goalie_starts(model, "TOR", [1, 2], {"TOR": hist}, {1: 50, 2: 30}, days, date(2026, 10, 20), by_date=out,
                             start_wins=wins, **kw)
        return out[1]
    day = lambda n: (date(2026, 10, 1) + timedelta(days=n)).isoformat()
    base = [(day(2 * i), 1) for i in range(8)]  # goalie 1 the clear no. 1, a game every other day to Oct 15
    # back-to-back Oct 17-18 split 1 then 2 (2 won), next game Oct 20
    split = base + [(day(16), 1), (day(17), 2)]
    on, off = p1(split, [True] * 10, [day(19)]), p1(split, None, [day(19)])
    assert on[day(19)] > off[day(19)]
    # backup lost the last game (Oct 17, two days off): +0.8; backup won it 2 games ago: -0.6
    lost = base + [(day(16), 2)]
    assert p1(lost, [True] * 8 + [False], [day(19)])[day(19)] > p1(lost, None, [day(19)])[day(19)]
    won = base + [(day(15), 2), (day(17), 1)]
    assert p1(won, [True] * 10, [day(19)])[day(19)] < p1(won, None, [day(19)])[day(19)]
    # later games are untouched
    two = p1(won, [True] * 10, [day(19), day(21)])
    assert abs(two[day(21)] - p1(won, None, [day(19), day(21)])[day(21)]) < 0.05


def test_opponent_strength_and_nonwin_streaks():
    g = lambda gid, team, game, day, w=0, otl=0, started=1: {"id": gid, "team": team, "game": game, "date": day, "wins": w, "otl": otl, "started": started}
    games = [g(1, "TOR", 1, "2026-10-08", w=1), g(1, "TOR", 2, "2026-10-10"), g(1, "TOR", 3, "2026-10-12", otl=1),
             g(2, "TOR", 3, "2026-10-12", started=0), g(3, "BOS", 1, "2026-10-08")]
    st = rating.opponent_strength(games, {"TOR": 0.6, "MTL": 0.45})
    assert abs(st["TOR"] - ((3 + 12) / 26 - 0.55) / 0.1) < 1e-9  # 2 W + 1 OTL in 3 games, shrunk 10 games toward .600
    assert abs(st["BOS"] - ((0 + 11) / 22 - 0.55) / 0.1) < 1e-9 and abs(st["MTL"] - (-1.0)) < 1e-9
    assert rating.nonwin_streaks(games) == {1: 2, 3: 1}


def test_unplayed_share_falls_as_his_team_plays_without_him():
    """Yet to play: the share depends on last season's games and his team's games so far (findings 350 (1), handoff 310)."""
    s = rating.unplayed_share
    assert s(0, 0) is None and s(19, 0) == 0.119 and s(5, 40) == 0.043 and s(20, 0) == 0.275 and s(59, 8) == 0.156 and s(82, 0) == 0.717 and s(82, 50) == 0.081
    for gp in (5, 25, 45, 70):
        row = [s(gp, n) for n in (0, 3, 4, 7, 8, 12, 13, 20, 21, 35, 36, 80)]
        assert row == sorted(row, reverse=True)
    assert [rating.UNPLAYED_NOTED_MULT[rating.unplayed_cell(n)] for n in (0, 7, 8, 13, 21, 36)] == [1.0, 1.0, 0.78, 0.56, 0.37, 0.23]


def test_new_and_part_time_skaters_who_stick_keep_their_spot():
    """Season dress logit: no games last season, +0.41 x min(GP, 40)/40 and -0.26 with 5 or fewer games (handoff 311);
    1-40 games last season, +0.38 x min(GP, 40)/40 (handoff 312); regulars unchanged (findings 350 (2)-(3))."""
    model = rating.Model()
    base = {k: 0.0 for k in model.season_lr["coef"]}
    z = lambda p: math.log(p / (1 - p))
    def shift(**x):
        return z(model.season_dress({**base, **x})) - z(model.season_dress(base))
    assert shift(no_prev=1.0, gp_now=3) == pytest.approx(0.41 * 3 / 40 - 0.26 + model.season_lr["coef"]["no_prev"])
    assert shift(no_prev=1.0, gp_now=60) == pytest.approx(0.41 + model.season_lr["coef"]["no_prev"])
    c = model.season_lr["coef"]["prev_dress_rate"]
    assert shift(prev_dress_rate=0.3, gp_now=20) == pytest.approx(0.3 * c + 0.38 * 0.5)
    assert shift(prev_dress_rate=0.9, gp_now=20) == pytest.approx(0.9 * c)


def test_proj_gp_adds_the_season_share_of_games_left(run):
    """Proj GP = NHL games so far + the Season rating's share of his team's games still to play."""
    by_name, _, _ = run
    p = by_name["Ryan Spooner"]
    assert p["cr_why"]["gp"] == 0 and 0 < p["proj_gp"] < rating.SEASON_GAMES
    assert p["proj_gp"] == round(p["cr_why"]["season_share"] * (rating.SEASON_GAMES - 4))


def test_daily_faceoff_news_moves_the_season_dress_logit():
    """Findings 360 (1), handoff 330: sent down while out, called up while in the lineup, season-ending and surgery items
    since his last game; older items and stale copies add nothing."""
    from datetime import datetime, timezone
    now = datetime(2026, 11, 20, 15, tzinfo=timezone.utc)
    news = {"injuries": {"1": {"ts": "2026-11-18T20:00:00", "season": True, "surgery": True},
                         "2": {"ts": "2026-11-10T20:00:00", "season": True, "surgery": False}},
            "roster-moves": {"3": {"ts": "2026-11-19T18:00:00", "down": True, "up": False},
                             "4": {"ts": "2026-11-01T18:00:00", "down": False, "up": True},
                             "5": {"ts": "2026-08-01T18:00:00", "down": False, "up": True}}}
    f = rating.news_season_logit
    assert f(news, 1, "2026-11-18", 1, 20, now) == (pytest.approx(rating.NEWS_SEASON_OUT + rating.NEWS_SURGERY), ["season-ending", "surgery"])
    assert f(news, 2, "2026-11-15", 2, 20, now) == (0.0, [])  # the item came before his last game
    assert f(news, 3, "2026-11-17", 3, 10, now) == (pytest.approx(-0.82 + 0.18 * math.log(4)), ["sent down"])
    assert f(news, 3, "2026-11-19", 0, 10, now) == (0.0, [])  # back in the lineup: no send-down term
    assert f(news, 4, "2026-11-19", 0, 20, now) == (pytest.approx(-0.18 + 0.18 * 0.5), ["called up"])
    assert f(news, 4, "2026-11-12", 2, 20, now) == (0.0, [])  # out now: the call-up term is for players in the lineup
    assert f(news, 5, "2026-11-19", 0, 20, now) == (0.0, [])  # called up more than 60 days ago
    assert f(None, 1, "2026-11-18", 1, 20, now) == (0.0, [])
    # findings 371: an earlier season-level or "indefinitely" item since his last game still counts under a milder latest one
    news["injuries"]["6"] = {"ts": "2026-11-19T20:00:00", "season": False, "surgery": False, "season_ts": "2026-11-16T20:00:00"}
    news["injuries"]["7"] = {"ts": "2026-11-19T20:00:00", "season": False, "surgery": False, "indefinite_ts": "2026-11-16T20:00:00"}
    assert f(news, 6, "2026-11-15", 3, 20, now) == (pytest.approx(rating.NEWS_SEASON_OUT), ["season-ending"])
    assert f(news, 6, "2026-11-17", 1, 20, now) == (0.0, [])  # he played after it
    assert f(news, 7, "2026-11-15", 3, 20, now) == (pytest.approx(-0.3), ["indefinite"])


def test_daily_faceoff_news_reaches_the_season_rating(monkeypatch, tmp_path):
    """A season-ending item after Rielly's last game lowers his Season rating and is named in the details; a stale copy
    of the news (the fetch has failed for days) changes nothing."""
    def ratings(news):
        fake = FakeSession()
        monkeypatch.setattr(rating.requests, "Session", lambda: fake)
        monkeypatch.setattr(rating, "INJURY_LOG", tmp_path / "injury_log.jsonl")
        players = [espn(101, "Auston Matthews", "TOR", "C"), espn(102, "Morgan Rielly", "TOR", "D", injury="OUT")]
        rating.add_ratings(players, 2027, TODAY, MONDAY, [], dfo_news=news)
        return {p["name"]: p for p in players}
    fresh = rating.utcnow().strftime("%Y-%m-%dT%H:%MZ")
    item = {"injuries": {"2": {"ts": "2026-10-08T20:00:00", "season": True, "surgery": False}}, "roster-moves": {}}
    base, hit = ratings(None), ratings({**item, "fetched": fresh})
    assert hit["Morgan Rielly"]["cr_season"] < base["Morgan Rielly"]["cr_season"]
    assert hit["Morgan Rielly"]["cr_why"]["season_news"] == ["season-ending"]
    assert isinstance(hit["Morgan Rielly"]["cr_why"]["season_out_games"], int)  # check_data S4's line (handoff 842)
    assert hit["Auston Matthews"]["cr_season"] == base["Auston Matthews"]["cr_season"]
    stale = ratings({**item, "fetched": "2020-01-01T00:00Z"})
    assert stale["Morgan Rielly"]["cr_season"] == base["Morgan Rielly"]["cr_season"]


def test_espn_preseason_projection_pulls_the_season_fpg(monkeypatch, tmp_path):
    """Findings 360 (2), handoff 331: Season FP/G += (ESPN projected FP/G - FP/G) x (0.29 - 0.57 g + 0.35 g^2), g = min(GP, 40)/40;
    skaters without a projection are unchanged."""
    def ratings(proj):
        fake = FakeSession()
        monkeypatch.setattr(rating.requests, "Session", lambda: fake)
        monkeypatch.setattr(rating, "INJURY_LOG", tmp_path / "injury_log.jsonl")
        players = [espn(101, "Auston Matthews", "TOR", "C"), espn(104, "Charlie McAvoy", "BOS", "D")]
        players[0]["proj_ppg"] = proj
        rating.add_ratings(players, 2027, TODAY, MONDAY, [])
        return {p["name"]: p for p in players}
    base, hi = ratings(None), ratings(9.0)
    m0, m1 = base["Auston Matthews"], hi["Auston Matthews"]
    g = min(m1["cr_why"]["gp"], 40) / 40
    w = 0.29 - 0.57 * g + 0.35 * g * g
    assert m1["cr_why"]["espn_blend"] == round(w, 2) and "espn_blend" not in m0["cr_why"]
    assert m1["cr_season"] > m0["cr_season"]
    assert hi["Charlie McAvoy"]["cr_season"] == base["Charlie McAvoy"]["cr_season"]


def test_boosted_model_walks_its_trees_like_sklearn():
    """season_boost.predict: left when x <= threshold (null = +inf), missing inputs to the node's missing side,
    baseline + leaf values (handoff 332)."""
    import season_boost
    model = {"features": ["a", "b"], "baseline": 1.0,
             "trees": [[[0, -1, 1, -1, -1], [2.0, 0.5, None, -0.25, 0.75], [1, 0, 3, 0, 0], [2, 0, 4, 0, 0], [0, 0, 0, 0, 0]],
                       [[0, -1, -1], [None, 0.0, 0.125], [1, 0, 0], [2, 0, 0], [0, 0, 0]]]}
    assert season_boost.predict(model, {"a": 2.0}) == 1.5  # a <= 2 -> leaf 0.5, then null threshold -> left 0.0
    assert season_boost.predict(model, {"a": 3.0, "b": 1e9}) == 0.75  # null threshold: always left (-0.25)
    assert season_boost.predict(model, {"a": 3.0, "b": None}) == 1.75  # missing b goes right at node 2 (m = 0)
    assert season_boost.predict(model, {}) == 1.875  # a missing: right in both trees (m = 0)
    for name, lo, hi in (("dress", 0.0, 1.2), ("fpg", 0.0, 6.0)):
        m = season_boost.load(name)
        assert m and len(m["trees"]) == 400
        assert lo < season_boost.predict(m, {}) < hi
    week = season_boost.load("week")  # sklearn's early stopping: fewer than 400 trees (handoff 411)
    assert week and 50 <= len(week["trees"]) <= 400 and 0.0 < season_boost.predict(week, {}) < 1.2


def test_weekly_boosted_dress_model_moves_the_week_toward_its_share(monkeypatch, tmp_path):
    """Handoff 411: each remaining game's dress logit moves 0.8 x (logit(b) - logit(his mean)); injury caps still hold."""
    monkeypatch.setattr(rating, "TAGGED_LATER_LOGIT", 0.0)  # pins the caps under handoff 936's later-game shift
    monkeypatch.setattr(rating, "DTD_QUIET_LOGIT", 0.0)  # handoff 846's no-news shift aside: the caps on their own
    import season_boost
    monkeypatch.setattr(rating, "INJURY_LOG", tmp_path / "injury_log.jsonl")
    real = season_boost.load

    def run(b, w=0.8, injury=None):
        monkeypatch.setattr(rating, "BOOST_WEEK_W", w)
        monkeypatch.setattr(rating.season_boost, "load", lambda n: {"features": [], "baseline": b, "trees": []} if n == "week" else real(n))
        monkeypatch.setattr(rating.requests, "Session", lambda: FakeSession())
        players = [espn(101, "Auston Matthews", "TOR", "C", injury=injury), espn(103, "David Pastrnak", "BOS", "RW")]
        rating.add_ratings(players, 2027, TODAY, MONDAY)
        return players[0]
    off, low, high = run(0.5, w=0.0), run(0.05), run(0.99)
    assert low["cr_dress"] < off["cr_dress"] < high["cr_dress"] <= 1.0
    assert low["cr_why"]["boost_week"] < 0 < high["cr_why"]["boost_week"]
    # day-to-day after a full game: capped at 0.75 (DTD_PLAYED_CAPS) however high the boosted share
    assert run(0.99, injury="DAY_TO_DAY")["cr_dress"] == pytest.approx(rating.DTD_PLAYED_CAPS[-1][1])


def test_week_news_lands_on_top_of_the_weekly_boosted_model(monkeypatch, tmp_path):
    """Handoff 434: the boost is measured against his chances before the news, so the news keeps its full logit shift;
    435: week_news records the news's real effect on his chance."""
    import season_boost
    monkeypatch.setattr(rating, "INJURY_LOG", tmp_path / "injury_log.jsonl")
    real = season_boost.load
    monkeypatch.setattr(rating.season_boost, "load", lambda n: {"features": [], "baseline": 0.5, "trees": []} if n == "week" else real(n))
    monkeypatch.setattr(rating, "HEALTHY_REG_LOGIT", 0.0)  # news players don't get it; keep both runs alike (handoff 355)
    monkeypatch.setattr(rating, "DTD_NEXT_LOGIT", 0.0)  # the label below would add handoff 624's next-game cut
    monkeypatch.setattr(rating, "REG_NEXT_LOGIT", 0.0)  # handoff 928 would lift the run without news on top

    def run(z):
        monkeypatch.setattr(rating, "week_news_logit", lambda news, pid, last, sat, st, dates, *a: ([z] * len(dates), 0.0, False, ["day-to-day"] if z else []))
        monkeypatch.setattr(rating.requests, "Session", lambda: FakeSession())
        players = [espn(101, "Auston Matthews", "TOR", "C"), espn(103, "David Pastrnak", "BOS", "RW")]
        rating.add_ratings(players, 2027, TODAY, MONDAY)
        return players[0]
    off, on = run(0.0), run(-1.0)
    assert "week_news" not in off["cr_why"] and off["cr_why"]["boost_week"] == on["cr_why"]["boost_week"]
    assert rating.logit(off["cr_dress"]) - rating.logit(on["cr_dress"]) == pytest.approx(1.0, abs=0.05)
    assert on["cr_why"]["week_news"]["move"] == pytest.approx(on["cr_dress"] - off["cr_dress"], abs=0.002)


def test_boosted_inputs_follow_the_research_panel():
    """compact.py's inputs rebuilt from this season's games: games out, last 3/10, absences, lineup crunch."""
    import season_boost
    tg = {"TOR": ["g1", "g2", "g3", "g4", "g5", "g6"]}
    def game(gid, toi, fp=1.0, pos="C"):
        return {"game": gid, "date": f"2026-10-0{gid[1]}", "team": "TOR", "pos": pos, "toi": toi, "pptoi": 1.0, "fp": fp}
    by = {1: [game(g, 20) for g in ("g1", "g2", "g3", "g4", "g5", "g6")],  # every game
          2: [game(g, 22) for g in ("g1", "g2", "g3")],  # regular, out the last 3
          3: [game(g, 12) for g in ("g1", "g4", "g5", "g6")],  # missed 2 then back
          4: [game("g6", 15, pos="D")]}
    x = season_boost.features(by, tg, {1: {"gp": 80, "fp": 2.0}}, {}, {1: (date(2000, 1, 1), 5, 20172018)}, {}, 20262027,
                              date(2026, 10, 9), 84)
    assert x[1]["out"] == 0 and x[2]["out"] == 3 and x[3]["d3"] == 3 and x[2]["d3"] == 0 and x[2]["d10"] == 0.5
    assert (x[3]["n_abs"], x[3]["n_long"], x[3]["max_abs"]) == (1, 0, 2) and x[3]["dress_rate"] == 4 / 6
    assert x[1]["out_above"] == 1 and x[3]["out_above"] == 1 and x[1]["toi_rank"] == 1 and x[3]["toi_rank"] == 2
    assert x[2]["toi_rank"] is None and x[1]["n_reg"] == 3 and x[4]["isD"] == 1.0 and x[4]["n_reg"] == 0
    assert x[1]["prev_fpg"] == 2.0 and x[1]["nhl_yrs"] == 9 and x[1]["exp"] == 5 and x[1]["draft"] == 5 and x[2]["draft"] == 250


def test_boosted_models_reach_the_season_rating(run):
    """Players with games this season get the boosted dress share and FP/G in their details (handoff 332)."""
    by_name, _, _ = run
    m = by_name["Auston Matthews"]["cr_why"]
    assert 0.01 <= m["boost_dress"] <= 0.99 and m["boost_fpg"] >= 0
    assert "boost_dress" not in by_name["Ryan Spooner"]["cr_why"]  # yet to play: no panel row


def test_open_lineup_spots_lift_depth_players():
    """Findings 370, handoff 350: per team and position group, slack = spots - summed Season shares; logit(p) moves by
    1.34 x max(slack, 0)/3 x (1 - p) + 2.84 x min(slack, 0)/3 x (1 - p); a group with fewer players than spots is left alone."""
    model = rating.Model()
    def entry(pid, team, share, is_d=False):
        return {"p": {"cr_why": {}, "pos": "D" if is_d else "C"}, "pid": pid, "team": team, "isD": is_d, "share": share, "pts": 2.0,
                "gp": 5, "left": 70, "range": (is_d, 80, 80, 27.0)}
    thin = [entry(i, "TOR", 0.6) for i in range(12)]  # 7.2 of 12 forward spots filled: slack 4.8
    full = [entry(100 + i, "BOS", 0.8) for i in range(18)]  # 14.4 of 12: slack -2.4
    few = [entry(200 + i, "MTL", 0.5, True) for i in range(4)]  # 4 D listed: missing logs, unchanged
    rating.lineup_slack(thin + full + few, {}, None, model)
    z = math.log(0.6 / 0.4) + 1.34 * 4.8 / 3 * 0.4
    assert thin[0]["p"]["cr_season"] == round(2.0 / (1 + math.exp(-z)), 2) and thin[0]["p"]["cr_why"]["lineup_slack"] == 4.8
    z = math.log(0.8 / 0.2) + 2.84 * -2.4 / 3 * 0.2
    assert full[0]["p"]["cr_season"] == round(2.0 / (1 + math.exp(-z)), 2) < 1.6
    assert "cr_season" not in few[0]["p"] and thin[0]["p"]["proj_gp"] == round(5 + 1 / (1 + math.exp(-math.log(1.5) - 1.34 * 1.6 * 0.4)) * 70)


def test_team_form_streaks_and_margin():
    """Straight non-wins and wins, latest first, and the last game's margin from both teams' goalie rows (findings 281-283)."""
    row = lambda team, game, date, win, ga: {"team": team, "game": game, "date": date, "wins": win, "ga": ga, "started": 1}
    games = [row("TOR", 1, "2026-10-08", 1, 2), row("BOS", 1, "2026-10-08", 0, 3),
             row("TOR", 2, "2026-10-10", 0, 6), row("BOS", 2, "2026-10-10", 1, 1),
             row("TOR", 3, "2026-10-12", 0, 5), row("TOR", 3, "2026-10-12", 0, 1), row("BOS", 3, "2026-10-12", 1, 1)]
    form = rating.team_form(games)
    assert form["TOR"] == (2, 0, -5)  # two losses since the win; lost the last 1-6 (two TOR goalies)
    assert form["BOS"] == (0, 2, 5)


def test_form_shift_stacks_as_handoff_344_says():
    # slump and blowout don't stack: the larger drop; low minutes add their own; win run only for skaters out 1-4 games
    assert rating.form_shift("F", 9.0, 0, (4, 0, -1)) == (rating.SLUMP_DEPTH["F"], ["slump"])  # 8-10 min: no minutes shift
    assert rating.form_shift("F", 9.0, 0, (5, 0, -4)) == (rating.BLOWOUT_DEPTH, ["blowout"])
    assert rating.form_shift("F", 11.0, 0, None) == (-0.03, ["depth_f"])
    assert rating.form_shift("F", 7.0, 0, None) == (-0.02, ["depth_f"])
    shift, why = rating.form_shift("D", 13.0, 0, (4, 0, -1))
    assert why == ["slump", "depth_d"] and shift == pytest.approx(rating.SLUMP_DEPTH["D"] - 0.055)
    assert rating.form_shift("D", 11.0, 0, None) == (-0.025, ["depth_d"])
    assert rating.form_shift("D", 15.0, 0, None) == (-0.025, ["depth_d"])
    assert rating.form_shift("F", 15.0, 0, (6, 0, -6)) == (0.0, [])  # a regular: no depth shift
    assert rating.form_shift("D", 17.0, 0, (6, 0, -6)) == (0.0, [])
    assert rating.form_shift("F", None, 2, (0, 3, 2)) == (rating.WIN_RUN_OUT, ["win_run"])
    assert rating.form_shift("F", None, 5, (0, 3, 2)) == (0.0, [])  # out 5+: not a lineup choice
    assert rating.form_shift("F", None, 2, (0, 2, 2)) == (0.0, [])
    # the team's first 15 games: depth skaters (under 12 F / 16 D) a further -0.03 (handoff 349)
    shift, why = rating.form_shift("F", 9.0, 0, None, team_played=6)
    assert why == ["early"] and shift == pytest.approx(rating.EARLY_DEPTH)
    assert rating.form_shift("F", 12.5, 0, None, team_played=6) == (0.0, [])
    assert rating.form_shift("D", 15.0, 0, None, team_played=15)[1] == ["depth_d"]


def test_left_early_teammates():
    """Skaters with 5+ games who played the team's last game under 40% of their average minutes (handoff 352)."""
    g = lambda pid, game, toi, pos="D": {"id": pid, "game": game, "team": "TOR", "toi": toi, "pos": pos}
    by_player = {1: [g(1, k, 20.0) for k in range(5)] + [g(1, 5, 5.0)],  # left early in the last game
                 2: [g(2, k, 20.0) for k in range(3)] + [g(2, 5, 5.0)],  # too few games
                 3: [g(3, k, 15.0, "C") for k in range(6)]}  # a normal night, and not the last game
    by_player[4] = [g(4, k, 20.0, "C") for k in range(5)] + [g(4, 5, 9.0, "C")]  # 45% of his minutes: second band (353)
    out = rating.left_early_teammates(by_player, {"TOR": list(range(6))})
    assert out == {("TOR", True): {1: 0}, ("TOR", False): {4: 1}}


def test_week_news_shifts_from_daily_faceoff_items_since_his_last_game():
    """Handoffs 406-408: out-now terms, sent down, and hurt after a game he dressed for with no ESPN status yet."""
    item = lambda ts, cat, *f, tl=None: {"ts": ts, "cat": cat, "f": sorted(f), **({"tl": tl} if tl is not None else {})}
    news = {"recent": {"1": [item("2026-10-08T20:00:00", "inj", "out"),  # before his last game: ignored
                             item("2026-10-11T15:00:00", "inj", "skate"), item("2026-10-12T15:00:00", "inj", "full", "ret")],
                       "2": [item("2026-10-11T15:00:00", "inj", "wtw", tl=21.0)],
                       "3": [item("2026-10-11T15:00:00", "move", "down")],
                       "4": [item("2026-10-11T15:00:00", "inj", "out")]}}
    dates = ["2026-10-13", "2026-10-15", "2026-10-25"]
    w = rating.WEEK_NEWS
    z, _, practising, why = rating.week_news_logit(news, 1, "2026-10-10", True, "OUT", dates)
    assert practising and z == [pytest.approx(w["practice"] + w["ret"])] * 3 and why == ["practising", "set to return"]
    z, _, practising, _ = rating.week_news_logit(news, 2, "2026-10-10", True, "OUT", dates)
    # 21 days from Oct 11: 19 and 17 days left at the first two games (more than 7), 7 at Oct 25 (neither), run out by Nov 5
    assert not practising and z == [pytest.approx(w["wtw"] + w["timeline"])] * 2 + [pytest.approx(w["wtw"])]
    assert rating.week_news_logit(news, 2, "2026-10-10", True, "OUT", dates)[3] == ["week-to-week", "timeline"]  # handoff 425
    z, _, _, why = rating.week_news_logit(news, 2, "2026-10-10", True, "OUT", ["2026-11-05"])  # handoff 428
    assert z == [pytest.approx(w["wtw"] + w["timeline_up"])] and why == ["week-to-week", "timeline up"]
    assert rating.week_news_logit(news, 3, "2026-10-10", True, None, dates)[:2] == ([0.0] * 3, w["down_out"])
    assert rating.week_news_logit(news, 3, "2026-10-10", False, None, dates)[:2] == ([0.0] * 3, w["down_in"])
    assert rating.week_news_logit(news, 4, "2026-10-10", False, None, dates)[0] == [w["hurt_out"]] * 3
    assert rating.week_news_logit(news, 4, "2026-10-10", False, "DAY_TO_DAY", dates)[0] == [0.0] * 3  # ESPN's cap covers it
    assert rating.week_news_logit(news, 4, "2026-10-12", False, None, dates)[0] == [0.0] * 3  # news older than his last game
    assert rating.week_news_logit(None, 4, "2026-10-10", False, None, dates)[0] == [0.0] * 3
    # handoff 438: a game-day item counts only after puck drop (23:00 UTC when the schedule has no start time)
    morning = {"recent": {"5": [item("2026-10-10T17:00:00", "inj", "out")]}}
    assert rating.week_news_logit(morning, 5, "2026-10-10", False, None, dates)[0] == [0.0] * 3
    assert rating.week_news_logit(morning, 5, "2026-10-10", False, None, dates, "2026-10-10T16:00:00Z")[0] == [w["hurt_out"]] * 3


def test_week_model_news_inputs_from_the_latest_injury_item():
    """Handoff 413: flags count only for an item posted after his last game; age in days and the timeline left."""
    import season_boost
    from datetime import datetime, timezone
    now = datetime(2026, 10, 14, 12, tzinfo=timezone.utc)
    item = {"ts": "2026-10-12T12:00:00", "nf": ["out", "wtw"], "tl": 14.0}
    x = season_boost.news_inputs(item, "2026-10-11", now)
    assert x["inj_after"] == 1 and x["inj_out"] == 1 and x["inj_wtw"] == 1 and x["inj_dtd"] == 0
    assert x["inj_age"] == pytest.approx(2.0) and x["inj_rem"] == pytest.approx(12.0)
    old = season_boost.news_inputs(item, "2026-10-13", now)  # he has played since
    assert old["inj_after"] == 0 and old["inj_out"] == 0 and old["inj_age"] is None and old["inj_rem"] is None
    assert season_boost.news_inputs(None, "2026-10-11", now)["inj_after"] == 0
    assert set(season_boost.load("week")["features"]) >= set(x)


def test_season_drift_moves_a_group_whose_scoring_runs_ahead_of_its_season_rating():
    """Handoff 405: forwards outscoring their Season FP/G more than everyone else get half the gap, defensemen the rest."""
    class M:
        def season_range(self, season, *a):
            return [round(season * 0.8, 2), round(season * 1.2, 2)], "veteran"
    p = lambda: {"cr_why": {}}
    rows = [{"p": p(), "D": False, "pts": 2.0, "share": 0.9, "fp": [3.0] * 12, "range": (False, 80, 80, 25), "lineup": None},
            {"p": p(), "D": True, "pts": 1.0, "share": 0.9, "fp": [1.0] * 12, "range": (True, 80, 80, 25), "lineup": {"pts": 1.0}},
            {"p": p(), "D": False, "pts": 1.5, "share": 0.5, "fp": [1.0] * 4, "range": (False, 0, 0, 20), "lineup": None}]  # under 10 GP
    rating.season_drift(rows, M())
    # e_std = e_l10: F +1.0 (12 GP), D 0.0 (12 GP), all +0.5; F drift +0.5, D -0.5; half of each
    assert rows[0]["p"]["cr_why"]["season_pts"] == 2.25 and rows[0]["p"]["cr_season"] == round(0.9 * 2.25, 2)
    assert rows[1]["p"]["cr_why"]["drift"] == -0.25 and rows[1]["lineup"]["pts"] == 0.75
    assert rows[2]["p"]["cr_why"]["season_pts"] == 1.75  # every forward moves, whatever his games
    few = [dict(r, fp=r["fp"][:5], p=p()) for r in rows]
    rating.season_drift(few, M())
    assert all("drift" not in r["p"]["cr_why"] for r in few)  # nobody with 10 games yet


def test_sent_down_skater_with_no_games_left_still_rates(monkeypatch, tmp_path):
    """A send-down with no games left this week moves nothing and must not break the run (handoffs 407, 412)."""
    monkeypatch.setattr(rating, "INJURY_LOG", tmp_path / "injury_log.jsonl")
    monkeypatch.setattr(rating.requests, "Session", lambda: FakeSession())
    news = {"fetched": "2099-01-01T00:00Z", "recent": {str(i): [{"ts": "2099-01-01T00:00:00", "cat": "move", "f": ["down"]}] for i in range(1, 10)}}
    for gl in (0, 3):
        players = [espn(101, "Auston Matthews", "TOR", "C", games_left=gl), espn(103, "David Pastrnak", "BOS", "RW", games_left=gl)]
        rating.add_ratings(players, 2027, TODAY, MONDAY, dfo_news=news)
        assert all(p.get("cr") is not None for p in players)


def test_predicted_winners_cover_the_week(monkeypatch, tmp_path):
    """The Predicted winners tab (findings 450): one row per game this week, home side first, a win chance for each
    game, and the stronger team (TOR outscored BOS last season and this) favoured at home."""
    monkeypatch.setattr(rating.requests, "Session", lambda: FakeSession())
    monkeypatch.setattr(rating, "INJURY_LOG", tmp_path / "injury_log.jsonl")
    players = [espn(101, "Auston Matthews", "TOR", "C"), espn(104, "Charlie McAvoy", "BOS", "D"),
               espn(111, "Joseph Woll", "TOR", "G"), espn(113, "Jeremy Swayman", "BOS", "G")]
    winners = {}
    rating.add_ratings(players, 2027, TODAY, MONDAY, [], winners=winners)
    games = winners["games"]
    assert [g["date"] for g in games] == WEEK
    assert all(g["home"] == "TOR" and g["away"] == "BOS" for g in games)
    assert all(0.5 < g["p_home"] < 0.95 for g in games), [g["p_home"] for g in games]
    assert all(g["inputs"]["pts"][0] > 0 and g["inputs"]["pts"][1] > 0 for g in games)
    # team xG (handoff 449): TOR (14 - 10 + 15 x 0.5 x 0.5) / (4 + 15), BOS even
    assert all(g["inputs"]["xgd"] == [round(7.75 / 19, 2), 0.0] for g in games)


def test_predicted_winners_without_team_xg(monkeypatch, tmp_path):
    """MoneyPuck's team file missing: the picks fall back to the goal-differential coefficients (handoff 449)."""
    monkeypatch.setattr(rating, "INJURY_LOG", tmp_path / "injury_log.jsonl")
    out = {}
    for miss in (False, True):
        monkeypatch.setattr(rating.requests, "Session", lambda: FakeSession(no_team_xg=miss))
        players = [espn(101, "Auston Matthews", "TOR", "C"), espn(104, "Charlie McAvoy", "BOS", "D"),
                   espn(111, "Joseph Woll", "TOR", "G"), espn(113, "Jeremy Swayman", "BOS", "G")]
        winners = {}
        rating.add_ratings(players, 2027, TODAY, MONDAY, [], winners=winners)
        out[miss] = winners["games"]
    assert all("xgd" not in g["inputs"] and 0.5 < g["p_home"] < 0.95 for g in out[True])
    assert [g["p_home"] for g in out[True]] != [g["p_home"] for g in out[False]]


def test_week_inputs_for_a_skater_with_no_game_lean_on_two_seasons():
    """Handoff 429: with no game yet, the Week's windows are the GP-weighted mean of last season and the one before."""
    prev = {r: 1.0 for r in rating.GAME_RATES} | {"gp": 60, "toi": 18.0, "pptoi": 2.0}
    p2 = {r: 2.0 for r in rating.TWO_SEASON_RATES} | {"gp": 20, "toi": 14.0, "pptoi": 1.0}
    one = rating.skater_features([], prev, None, None, ["g1"], p2=p2)
    two = rating.skater_features([], prev, None, None, ["g1"], p2=p2, two_season=True)
    assert one["l5_fp"] == 1.0 and one["last_toi"] == 18.0
    assert two["l5_fp"] == two["std_fp"] == pytest.approx(1.25) and two["last_toi"] == two["toi_l3"] == pytest.approx(17.0)
    assert two["pp_l1"] == pytest.approx(1.75) and two["prev_fp"] == 1.0  # last season's own inputs stay
    assert rating.skater_features([], prev, None, None, ["g1"], p2=None, two_season=True)["l5_fp"] == 1.0
    assert [w for _, w in rating.EARLY_WEEK_ESPN] == [0.25, 0.19]


def test_early_no_start_goalie_cut(monkeypatch):
    """Early season, a roster goalie with no start for the team yet gets a lower start chance (handoff 450)."""
    model = rating.Model()
    dates = ["2026-10-09", "2026-10-11", "2026-10-13", "2026-10-15"]
    hist = {"TOR": [("2026-10-05", 1), ("2026-10-07", 1)]}
    on = rating.goalie_starts(model, "TOR", [1, 2], hist, {1: 50, 2: 32}, dates, TODAY)
    monkeypatch.setattr(rating, "EARLY_NO_START_LOGIT", 0.0)
    off = rating.goalie_starts(model, "TOR", [1, 2], hist, {1: 50, 2: 32}, dates, TODAY)
    assert on[2] < off[2] and on[2] > 0


def test_even_tandem_halves_b2b_shift(monkeypatch):
    """When the last 20 starts are split evenly, the back-to-back shifts are half size (handoff 451)."""
    model = rating.Model()
    pair = ["2026-10-23", "2026-10-24"]
    def gap(hist):
        def one(on):
            monkeypatch.setattr(rating, "B2B_PAIR_CAP", 9.0)  # the shifts alone, without handoff 990's pair cap
            if not on:
                monkeypatch.setattr(rating, "B2B_AHEAD_NIGHT1", 0.0)
                monkeypatch.setattr(rating, "B2B_AHEAD_NIGHT2_NEXT", 0.0)
            out = rating.goalie_starts(model, "TOR", [1, 2], {"TOR": hist}, {1: 50, 2: 32}, pair, date(2026, 10, 22))
            monkeypatch.undo()
            return out[1]
        return abs(one(True) - one(False))
    even = [(f"2026-10-{d:02d}", 1 if i % 2 else 2) for i, d in enumerate(range(1, 21))]
    lopsided = [(f"2026-10-{d:02d}", 1 if i % 4 else 2) for i, d in enumerate(range(1, 21))]
    assert 0 < gap(even) < gap(lopsided)


def test_traded_goalie_keeps_his_confirmed_start(monkeypatch, tmp_path):
    """Handoff 454: a goalie on his new team's roster with no game for it yet still matches its confirmed starter."""
    from datetime import datetime, timezone
    monkeypatch.setattr(rating.requests, "Session", lambda: FakeSession())
    monkeypatch.setattr(rating, "INJURY_LOG", tmp_path / "injury_log.jsonl")
    monkeypatch.setattr(rating, "utcnow", lambda: datetime(2026, 10, 9, 16, tzinfo=timezone.utc))
    real = rating.roster
    def moved(s, team, goalie_games=()):  # Swayman claimed by TOR, all his games so far for BOS
        r = [x for x in real(s, team, goalie_games) if x[0] != 13]
        return r + [(13, "Jeremy Swayman", "G")] if team == "TOR" else r
    monkeypatch.setattr(rating, "roster", moved)
    starters = [{"date": "2026-10-09", "games": [{"team": "TOR", "goalie": "Jeremy Swayman", "status": "Confirmed"}]}]
    players = [espn(111, "Joseph Woll", "TOR", "G"), espn(112, "Anthony Stolarz", "TOR", "G"), espn(113, "Jeremy Swayman", "TOR", "G")]
    rating.add_ratings(players, 2027, TODAY, MONDAY, starters)
    woll, stolarz, sway = players
    assert sway["cr_why"]["tonight"]["starting"] is True and sway["cr_why"]["p_today"] == 1.0
    assert woll["cr_why"]["p_today"] == 0 and stolarz["cr_why"]["p_today"] == 0


def test_prev_goalie_points_leave_out_relief_appearances():
    """Handoff 486: ESPN scores relief appearances 0 here, so last season's points per start count started games only."""
    prev = rating.load_prev_goalie_season(FakeSession(), 20252026)
    woll, stolarz = prev[11], prev[12]
    relief = 2 * 1 - 1 + 0.2 * 12  # the relief win: W 2, GA -1, 12 saves
    assert stolarz[1] - woll[1] == pytest.approx(relief)
    assert woll[0] == stolarz[0] == 40 and woll[2] == stolarz[2]  # starts and save% inputs unchanged


def test_week_slack_fits_each_game_to_the_lineup_spots():
    """Per team game, the Week's per-game chances move toward 12 forwards dressed (handoff 489): an overfull game pulls
    every chance down, a game with room lifts them, a 0 stays 0, caps hold, and the Week rating follows its games."""
    def row(pid, chances, cap=1.0):
        p = {"cr_fpg": 2.0, "cr_why": {}}
        return {"p": p, "pid": pid, "team": "TOR", "isD": False, "dates": ["2026-10-09", "2026-10-11"],
                "per_game": list(chances), "caps": [cap, cap]}
    # 15 forwards: 13.3 chances summed on Oct 9 (1.3 too many), 9.1 on Oct 11 (2.9 open)
    rows = [row(k, (0.95, 0.7)) for k in range(12)] + [row(12, (0.0, 0.7)), row(13, (0.95, 0.0), cap=0.95), row(14, (0.95, 0.0))]
    rating.week_slack(rows, {}, None)
    first = rows[0]["p"]
    assert first["cr_dress_next"] < 0.93 and first["cr_why"]["week_slack"] == -1.3  # overfull: down
    assert rows[0]["per_game"] == [0.95, 0.7]  # the rows keep the chances from before the step
    assert first["cr"] == round(2.0 * first["cr_games"], 2)
    assert rows[12]["p"]["cr_dress_next"] == 0.0 and rows[12]["p"]["cr_games"] > 0.75  # a 0 stays 0; room on Oct 11: up
    assert rows[13]["p"]["cr_dress_next"] <= 0.95  # under his cap
    few = [row(k, (0.5, 0.5)) for k in range(5)]  # fewer listed than spots: left alone
    rating.week_slack(few, {}, None)
    assert "cr_games" not in few[0]["p"]


def test_week_slack_skips_a_row_with_no_chances_for_its_games():
    """Handoff 957 (Kaiser, Fri Nov 27): a suspended free agent after tonight's puck reached the Week step with a game left
    but no chances for it, and dividing by his empty week took the Claude Rating off the page. Such a row stays in the
    sums and keeps its numbers; everyone else is still fitted."""
    def row(pid, chances, dates=("2026-11-27", "2026-11-29")):
        return {"p": {"name": f"p{pid}", "cr_fpg": 2.0, "cr_why": {}}, "pid": pid, "team": "CHI", "isD": True,
                "dates": list(dates), "per_game": list(chances), "caps": [1.0] * len(chances)}
    rows = [row(k, (0.9, 0.9)) for k in range(6)] + [row(6, (), dates=("2026-11-29",))]
    rating.week_slack(rows, {}, None)
    assert "cr_games" not in rows[6]["p"] and rows[0]["p"]["cr_games"] > 0


def test_a_fresh_call_up_with_no_game_yet_plays_one_game_in_four(monkeypatch, tmp_path):
    """Yet to play this season, no ESPN status, and Daily Faceoff's latest move a call-up this week: 0.25 a game, not the
    0.10 for a player who isn't playing (handoff 502). A call-up two weeks old, or with an ESPN status, keeps the old cap."""
    def rate(ts, injury=None):
        fake = FakeSession(missed={1: {0, 1, 2, 3}})
        monkeypatch.setattr(rating.requests, "Session", lambda: fake)
        monkeypatch.setattr(rating, "INJURY_LOG", tmp_path / "injury_log.jsonl")
        p = espn(101, "Auston Matthews", "TOR", "C", games_left=2, injury=injury)
        news = {"injuries": {}, "roster-moves": {"1": {"ts": ts, "up": True}}, "fetched": rating.utcnow().strftime("%Y-%m-%dT%H:%MZ")}
        rating.add_ratings([p], 2027, TODAY, MONDAY, [], dfo_news=news)
        return p
    fresh = (rating.utcnow() - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M")
    up = rate(fresh)
    assert up["cr_dress"] == pytest.approx(rating.RECALL_NEW_DRESS, abs=0.03) and up["cr_why"]["called_up"]
    old = rate((rating.utcnow() - timedelta(days=14)).strftime("%Y-%m-%dT%H:%M"))
    assert old["cr_dress"] <= 0.11 and "called_up" not in old["cr_why"]
    hurt = rate(fresh, injury="OUT")
    assert "called_up" not in hurt["cr_why"] and hurt["cr_dress"] <= 0.11


def test_home_after_a_road_trip_and_long_absences_move_week_chances():
    """The first home game after 2+ road games brings back skaters who missed games and sits regulars a little; a
    skater out 3+ games comes back a bit faster later in the week (handoff 500)."""
    venue = {"2026-10-03": False, "2026-10-05": False, "2026-10-07": True, "2026-10-09": False, "2026-10-11": True}
    assert rating.after_trip(venue, ["2026-10-07", "2026-10-09", "2026-10-11"]) == [True, False, False]
    def row(pid, chances, missed, trip):
        return {"p": {"cr_fpg": 2.0, "cr_why": {}}, "pid": pid, "team": "TOR", "isD": False, "dates": ["2026-10-07", "2026-10-09"],
                "per_game": list(chances), "before": list(chances), "caps": [1.0, 1.0], "missed": missed, "after_trip": trip}
    rows = [row(1, (0.9, 0.9), 0, [True, False]), row(2, (0.3, 0.3), 1, [True, False]), row(3, (0.3, 0.3), 4, [False, False])]
    rating.week_slack(rows, {}, None)  # 3 forwards: too few for the slack, so only these shifts move them
    regular, back, long_out = (r["p"] for r in rows)
    assert regular["cr_dress_next"] < 0.9 and back["cr_dress_next"] > 0.3
    assert long_out["cr_dress_next"] == 0.3 and long_out["cr_games"] > 0.6
    assert regular["cr"] == round(2.0 * regular["cr_games"], 2)



def test_missed_last_game_with_no_status_and_day_to_day_news_cut_the_week():
    """Handoff 623: missed the last game, no scratch listing, status or news: -0.5 every game. Handoff 624: Daily Faceoff
    day-to-day news: a further -0.4 on the next game only."""
    def row(**kw):
        return {"p": {"cr_fpg": 2.0, "cr_why": {}}, "pid": 1, "team": "TOR", "isD": False, "dates": ["2026-10-07", "2026-10-09"],
                "per_game": [0.3, 0.3], "before": [0.3, 0.3], "caps": [1.0, 1.0], "missed": 1, "after_trip": [False, False], **kw}
    base, gone, dtd = row(), row(no_status_out=True), row(dtd_next=True)
    rating.week_slack([base, gone, dtd], {}, None)  # too few for the slack: only these shifts move them
    assert gone["per_game"][0] == pytest.approx(gone["per_game"][1]) and gone["per_game"][0] < base["per_game"][0]
    assert dtd["per_game"][0] < base["per_game"][0] and dtd["per_game"][1] == pytest.approx(base["per_game"][1])


def test_early_opponents_who_leaked_goals_last_season_lift_the_week(monkeypatch, tmp_path):
    """Opponents with last season's goals against above the league lift a skater's Week FP/G by at most OPP_LAST_C x their
    excess, applied once on top of the ESPN early blend (handoff 504); unreadable standings change nothing."""
    def rate(opp):
        fake = FakeSession()
        monkeypatch.setattr(rating.requests, "Session", lambda: fake)
        monkeypatch.setattr(rating, "INJURY_LOG", tmp_path / "injury_log.jsonl")
        monkeypatch.setattr(rating, "opp_last_ga", lambda s, season: opp)
        players = [espn(101, "Auston Matthews", "TOR", "C"), espn(103, "David Pastrnak", "BOS", "RW")]
        rating.add_ratings(players, 2027, TODAY, MONDAY, [])
        return {p["name"]: p["cr_fpg"] for p in players}
    base, leaky = rate({}), rate({"TOR": 0.2, "BOS": 0.2, "MTL": 0.2})
    for name in base:
        assert base[name] < leaky[name] <= round(base[name] * (1 + rating.OPP_LAST_C * 0.2), 2) + 0.01, name
    assert rate({"TOR": 0.0, "BOS": 0.0, "MTL": 0.0}) == base
    fake = FakeSession()
    table = rating.opp_last_ga(fake, 20252026)
    assert table and abs(sum(table.values())) < 0.5  # a fraction above or below the league, around 0


def test_standings_readers_survive_null_fields():
    """A null goalAgainst / gamesPlayed / wins in NHL standings leaves each standings reader empty instead of raising into
    add_ratings, which would publish the site with no ratings (handoff 508)."""
    class Resp:
        def __init__(self, body):
            self.body = body
        def raise_for_status(self):
            pass
        def json(self):
            return self.body

    class NullStandings:
        def get(self, url, **kw):
            if url.endswith("standings-season"):
                return Resp({"seasons": [{"id": 20252026, "standingsEnd": "2026-04-16"}]})
            return Resp({"standings": [{"teamAbbrev": {"default": "TOR"}, "goalAgainst": None, "goalFor": None,
                                        "gamesPlayed": None, "wins": None, "otLosses": None}]})
    for reader in (rating.opp_last_ga, rating.prev_points_pct, rating.team_strength):
        assert reader(NullStandings(), 20252026) == {}, reader.__name__


def test_early_ice_time_change_is_pulled_back(monkeypatch, tmp_path):
    """In a skater's first 10 games, the Season FP/G gives back part of a change in his ice time vs last season (handoff
    507): the details carry the shift, and the Season rating moves the opposite way to the ice-time change."""
    def rate(c):
        monkeypatch.setattr(rating, "SEASON_TOI_CHG_C", c)
        class LessIceLastSeason(FakeSession):  # last season's ice time 3 minutes under this season's
            def get(self, url, params=None, **kw):
                r = super().get(url, params, **kw)
                exp = (params or {}).get("cayenneExp", "")
                if "skater/" in url and "seasonId=20252026" in exp and "gameDate" not in exp:
                    for row in r.payload["data"]:
                        row["timeOnIcePerGame"] -= 180
                return r
        fake = LessIceLastSeason()
        monkeypatch.setattr(rating.requests, "Session", lambda: fake)
        monkeypatch.setattr(rating, "INJURY_LOG", tmp_path / "injury_log.jsonl")
        players = [espn(101, "Auston Matthews", "TOR", "C"), espn(103, "David Pastrnak", "BOS", "RW")]
        rating.add_ratings(players, 2027, TODAY, MONDAY, [])
        return {p["name"]: p for p in players}
    c = rating.SEASON_TOI_CHG_C
    off, on = rate(0.0), rate(c)
    moved = [n for n, p in on.items() if p["cr_why"].get("toi_chg")]
    assert moved
    for n in moved:
        tc = on[n]["cr_why"]["toi_chg"]
        assert -0.5 < tc < 0 and 1 <= on[n]["cr_why"]["gp"] <= rating.SEASON_TOI_CHG_GAMES
        assert (on[n]["cr_season"] - off[n]["cr_season"]) * tc >= 0, n


def test_healthy_regulars_dress_a_little_more(monkeypatch, tmp_path):
    """A skater with no injury listing who dressed his team's last game at regular minutes gets HEALTHY_REG_LOGIT on his
    Week chances after the slack fit; a skater who sat the last game is untouched (handoff 355)."""
    def rate(z):
        monkeypatch.setattr(rating, "HEALTHY_REG_LOGIT", z)
        fake = FakeSession()
        monkeypatch.setattr(rating.requests, "Session", lambda: fake)
        monkeypatch.setattr(rating, "INJURY_LOG", tmp_path / "injury_log.jsonl")
        players = [espn(101, "Auston Matthews", "TOR", "C"), espn(104, "Charlie McAvoy", "BOS", "D")]
        rating.add_ratings(players, 2027, TODAY, MONDAY, [])
        return {p["name"]: p for p in players}
    z = rating.HEALTHY_REG_LOGIT
    off, on = rate(0.0), rate(z)
    assert on["Auston Matthews"]["cr_games"] >= off["Auston Matthews"]["cr_games"]
    assert on["Auston Matthews"]["cr_dress"] > off["Auston Matthews"]["cr_dress"] or off["Auston Matthews"]["cr_dress"] >= 0.99
    assert on["Charlie McAvoy"]["cr_games"] == off["Charlie McAvoy"]["cr_games"]


def test_last_seasons_regulars_yet_to_play_cut_their_teams_season_share(monkeypatch, tmp_path):
    """Last season's 40+ GP regulars on a team's roster with no game yet this season (Spooner, Marchand at BOS) lower his
    teammates' Season share once the team has 3+ games; other teams are untouched (handoff 509)."""
    def rate(c):
        monkeypatch.setattr(rating, "MISSING_REG_C", c)
        fake = FakeSession()
        monkeypatch.setattr(rating.requests, "Session", lambda: fake)
        monkeypatch.setattr(rating, "INJURY_LOG", tmp_path / "injury_log.jsonl")
        players = [espn(101, "Auston Matthews", "TOR", "C"), espn(103, "David Pastrnak", "BOS", "RW")]
        rating.add_ratings(players, 2027, TODAY, MONDAY, [])
        return {p["name"]: p for p in players}
    c = rating.MISSING_REG_C
    off, on = rate(0.0), rate(c)
    assert on["David Pastrnak"]["cr_why"]["missing_regs"] < 0
    assert on["David Pastrnak"]["cr_season"] <= off["David Pastrnak"]["cr_season"]
    assert "missing_regs" not in on["Auston Matthews"]["cr_why"]
    assert on["Auston Matthews"]["cr_season"] == off["Auston Matthews"]["cr_season"]


def test_week_counts_regulars_due_back(monkeypatch, tmp_path):
    """Last season's regulars with no game yet and a recent Daily Faceoff item count in their current team's Week lineup
    sums, fading with team games; without recent news, on no roster, or before the team's 3rd game they don't (handoff 510)."""
    from datetime import datetime, timezone
    now = datetime(2026, 10, 15, 12, tzinfo=timezone.utc)
    prev = {9: {"gp": 80, "toi": 15.0, "pos": "C"}, 4: {"gp": 80, "toi": 20.0, "pos": "D"}, 8: {"gp": 80, "toi": 15.0, "pos": "L"},
            7: {"gp": 5, "toi": 15.0, "pos": "R"}}
    news = {"injuries": {"9": {"ts": "2026-10-10T12:00"}, "4": {"ts": "2026-10-10T12:00"}, "7": {"ts": "2026-10-10T12:00"}},
            "roster-moves": {"8": {"ts": "2026-08-01T12:00"}}}
    tg = {"BOS": list(range(5)), "TOR": [1, 2]}
    out = rating.week_missing_regulars(prev, {4: [{"game": 1}]}, tg, news, now, {9: "BOS", 4: "BOS", 8: "BOS", 7: "BOS"})
    assert out == {("BOS", False): pytest.approx(1.0 * rating.WEEK_MISSING_A * 20 / 25)}  # McAvoy has played, Marchand's news is old
    assert rating.week_missing_regulars(prev, {}, tg, news, now, {9: "TOR"}) == {}  # TOR has 2 games
    assert rating.week_missing_regulars(prev, {}, tg, news, now, {}) == {}  # on no roster


def test_ice_time_change_skips_a_game_he_left_hurt(monkeypatch, tmp_path):
    """A short last game he left early isn't lost ice time: no early ice-time term (handoff 512)."""
    fake = FakeSession(short_last={1: 240})
    monkeypatch.setattr(rating.requests, "Session", lambda: fake)
    monkeypatch.setattr(rating, "INJURY_LOG", tmp_path / "injury_log.jsonl")
    players = [espn(101, "Auston Matthews", "TOR", "C"), espn(103, "David Pastrnak", "BOS", "RW")]
    rating.add_ratings(players, 2027, TODAY, MONDAY, [])
    assert "toi_chg" not in players[0]["cr_why"]


def test_depth_skaters_who_fought_keep_their_spot(monkeypatch, tmp_path):
    """A healthy depth skater with a fighting major (5+ PIM) in his last game gets FIGHT_LOGIT on his Week chances; a
    regular-minutes skater with the same penalty doesn't (handoff 356)."""
    class Fight(FakeSession):  # Bolduc on depth minutes, a fight in the last game; Pastrnak too, on his usual minutes
        def get(self, url, params=None, **kw):
            r = super().get(url, params, **kw)
            exp = (params or {}).get("cayenneExp", "")
            if "skater/summary" in url and "gameDate" in exp:
                for row in r.payload["data"]:
                    if row["playerId"] == 7:
                        row["timeOnIcePerGame"] = 600
                    if row["playerId"] in (3, 7) and row["gameDate"] == PAST[-1]:
                        row["penaltyMinutes"] = 5
            return r

    def rate(z):
        monkeypatch.setattr(rating, "FIGHT_LOGIT", z)
        fake = Fight()
        monkeypatch.setattr(rating.requests, "Session", lambda: fake)
        monkeypatch.setattr(rating, "INJURY_LOG", tmp_path / "injury_log.jsonl")
        players = [espn(107, "Zack Bolduc", "BOS", "RW"), espn(103, "David Pastrnak", "BOS", "RW")]
        rating.add_ratings(players, 2027, TODAY, MONDAY, [])
        return {p["name"]: p for p in players}
    z = rating.FIGHT_LOGIT
    off, on = rate(0.0), rate(z)
    assert on["Zack Bolduc"]["cr_why"].get("fought") and on["Zack Bolduc"]["cr_games"] > off["Zack Bolduc"]["cr_games"]
    assert "fought" not in on["David Pastrnak"]["cr_why"] and on["David Pastrnak"]["cr_games"] == off["David Pastrnak"]["cr_games"]


def test_scratch_lifts_keep_their_size_after_the_weekly_model(monkeypatch, tmp_path):
    """A healthy scratch whose same-position teammate left the last game under 40% of his minutes gets that lift after the
    boosted Week model, so it keeps its size instead of the ~10% left when the boost was measured after it (handoff 515)."""
    def rate(left):
        fake = FakeSession()
        monkeypatch.setattr(rating.requests, "Session", lambda: fake)
        monkeypatch.setattr(rating, "INJURY_LOG", tmp_path / "injury_log.jsonl")
        monkeypatch.setattr(rating, "left_early_teammates", lambda *a: {("BOS", True): {999: 0}} if left else {})
        players = [espn(104, "Charlie McAvoy", "BOS", "D"), espn(103, "David Pastrnak", "BOS", "RW")]
        rating.add_ratings(players, 2027, TODAY, MONDAY, [])
        return players[0]
    off, on = rate(False), rate(True)
    assert on["cr_why"].get("fills_in")
    lift = rating.logit(on["cr_dress_next"]) - rating.logit(off["cr_dress_next"])
    assert lift > 0.5 * rating.TEAMMATE_LEFT_BANDS[0][1]["D"], lift


def test_last_result_scratch_shift_is_by_game(monkeypatch, tmp_path):
    """The healthy scratch's last-result shift is per game from his team's next one (handoff 357): a shift on game 1 only
    moves his next game, not the rest of the week."""
    monkeypatch.setattr(rating, "INJURY_LOG", tmp_path / "injury_log.jsonl")
    monkeypatch.setattr(rating, "BOOST_WEEK_W", 0.0)

    def mcavoy(by_game):
        monkeypatch.setattr(rating, "SCRATCH_LAST_RESULT_BY_GAME", {"win": by_game, "other": by_game})
        fake = FakeSession()
        monkeypatch.setattr(rating.requests, "Session", lambda: fake)
        players = [espn(104, "Charlie McAvoy", "BOS", "D"), espn(101, "Auston Matthews", "TOR", "C")]
        rating.add_ratings(players, 2027, TODAY, MONDAY)
        return players[0]
    flat, first = mcavoy((0.0,)), mcavoy((1.0, 0.0))
    assert flat["sat_last"] and flat["games_left"] >= 2
    assert first["cr_dress_next"] > flat["cr_dress_next"] + 0.05
    assert first["cr_games"] - flat["cr_games"] == pytest.approx(first["cr_dress_next"] - flat["cr_dress_next"], abs=0.02)


def test_depth_forwards_special_teams_role(monkeypatch, tmp_path):
    """A healthy depth forward who killed penalties for 1:00+ in his last game dresses a little more, one with no PP or PK
    time a little less; a regular-minutes forward is untouched (handoff 358)."""
    def rate(sh, pp, on=True):
        class Role(FakeSession):  # Bolduc on depth minutes; his last game's special-teams time
            def get(self, url, params=None, **kw):
                r = super().get(url, params, **kw)
                exp = (params or {}).get("cayenneExp", "")
                if "skater/summary" in url and "gameDate" in exp:
                    for row in r.payload["data"]:
                        if row["playerId"] == 7:
                            row["timeOnIcePerGame"] = 600
                if "skater/timeonice" in url and "gameDate" in exp:
                    for row in r.payload["data"]:
                        if row["playerId"] in (3, 7) and row["gameDate"] == PAST[-1]:
                            row["shTimeOnIce"], row["ppTimeOnIce"] = sh, pp
                return r
        monkeypatch.setattr(rating, "ST_ROLE_LOGIT", {"pk": 0.2, "none": -0.1} if on else {"pk": 0.0, "none": 0.0})
        fake = Role()
        monkeypatch.setattr(rating.requests, "Session", lambda: fake)
        monkeypatch.setattr(rating, "INJURY_LOG", tmp_path / "injury_log.jsonl")
        players = [espn(107, "Zack Bolduc", "BOS", "RW"), espn(103, "David Pastrnak", "BOS", "RW")]
        rating.add_ratings(players, 2027, TODAY, MONDAY, [])
        return {p["name"]: p for p in players}
    pk, pk_off = rate(90, 0), rate(90, 0, on=False)
    none, none_off = rate(0, 0), rate(0, 0, on=False)
    assert pk["Zack Bolduc"]["cr_why"].get("st_role") == "pk" and pk["Zack Bolduc"]["cr_games"] > pk_off["Zack Bolduc"]["cr_games"]
    assert none["Zack Bolduc"]["cr_why"].get("st_role") == "none" and none["Zack Bolduc"]["cr_games"] < none_off["Zack Bolduc"]["cr_games"]
    assert "st_role" not in pk["David Pastrnak"]["cr_why"] and "st_role" not in none["David Pastrnak"]["cr_why"]


def test_scratch_with_a_power_play_role_returns_less(monkeypatch, tmp_path):
    """A healthy scratch whose last game played, within 10 days, had 0:30+ of power-play time dresses a little less; one
    with no power-play time in it is untouched (handoff 359)."""
    def rate(pp, z=-0.1):
        class PP(FakeSession):
            def get(self, url, params=None, **kw):
                r = super().get(url, params, **kw)
                if "skater/timeonice" in url and "gameDate" in (params or {}).get("cayenneExp", ""):
                    for row in r.payload["data"]:
                        if row["playerId"] == 4:
                            row["ppTimeOnIce"] = pp
                return r
        monkeypatch.setattr(rating, "PP_SCRATCH_LOGIT", z)
        fake = PP()
        monkeypatch.setattr(rating.requests, "Session", lambda: fake)
        monkeypatch.setattr(rating, "INJURY_LOG", tmp_path / "injury_log.jsonl")
        players = [espn(104, "Charlie McAvoy", "BOS", "D"), espn(103, "David Pastrnak", "BOS", "RW")]
        rating.add_ratings(players, 2027, TODAY, MONDAY, [])
        return players[0]
    on, off, none = rate(120), rate(120, 0.0), rate(0)
    assert on["sat_last"] and on["cr_why"].get("pp_scratch") and on["cr_games"] < off["cr_games"]
    assert "pp_scratch" not in none["cr_why"]


def test_lowest_minutes_depth_skater_sits_more(monkeypatch, tmp_path):
    """Among healthy depth skaters, the one with the fewest minutes of his team's dressed forwards (or D) last game gets
    DEPTH_RANK_LOGIT['lowest'], the others DEPTH_RANK_LOGIT['other'] (handoff 360)."""
    def rate(pasta_toi, on=True):
        class Rank(FakeSession):  # Bolduc on 10 minutes; Pastrnak on pasta_toi seconds in the last game
            def get(self, url, params=None, **kw):
                r = super().get(url, params, **kw)
                if "skater/summary" in url and "gameDate" in (params or {}).get("cayenneExp", ""):
                    for row in r.payload["data"]:
                        if row["playerId"] == 7:
                            row["timeOnIcePerGame"] = 600
                        if row["playerId"] == 3 and row["gameDate"] == PAST[-1] and pasta_toi:
                            row["timeOnIcePerGame"] = pasta_toi
                return r
        monkeypatch.setattr(rating, "DEPTH_RANK_LOGIT", {"lowest": -0.1, "other": 0.1} if on else {})
        monkeypatch.setattr(rating, "REG_NEXT_LOGIT", 0.0)  # handoff 928's lift on top would blur the small shift
        fake = Rank()
        monkeypatch.setattr(rating.requests, "Session", lambda: fake)
        monkeypatch.setattr(rating, "INJURY_LOG", tmp_path / "injury_log.jsonl")
        players = [espn(107, "Zack Bolduc", "BOS", "RW"), espn(103, "David Pastrnak", "BOS", "RW")]
        rating.add_ratings(players, 2027, TODAY, MONDAY, [])
        return players[0]
    low, low_off = rate(None), rate(None, on=False)
    other, other_off = rate(300), rate(300, on=False)  # Pastrnak played 5 minutes: Bolduc is no longer the lowest
    assert low["cr_why"].get("toi_rank") == "lowest" and low["cr_games"] < low_off["cr_games"]
    assert other["cr_why"].get("toi_rank") == "other" and other["cr_games"] > other_off["cr_games"]


def test_daily_faceoffs_likely_starter_starts_that_game_at_least_90_percent():
    """A goalie Daily Faceoff tags 'Likely' for a game starts it at least LIKELY_START_FLOOR, his partner gets the rest;
    the other games keep the model's split (handoff 617)."""
    model = rating.Model()
    hist = [(f"2026-10-{d:02d}", 1 if i % 6 else 2) for i, d in enumerate(range(1, 21, 2))]
    dates = ["2026-10-22", "2026-10-24"]

    def run(likely=None):
        tod, nights = {}, {}
        rating.goalie_starts(model, "TOR", [1, 2], {"TOR": hist}, {1: 60, 2: 22}, dates, date(2026, 10, 22), today_p=tod,
                             by_date=nights, likely_dfo=likely)
        return tod, nights
    base_tod, base = run()
    tod, nights = run({"2026-10-22": 2})  # the backup is the likely starter tonight
    assert base_tod[2] < rating.LIKELY_START_FLOOR and tod[2] == pytest.approx(rating.LIKELY_START_FLOOR)
    assert tod[1] + tod[2] == pytest.approx(1.0)
    assert nights[1]["2026-10-24"] == pytest.approx(base[1]["2026-10-24"])  # the later game is unchanged
    hi, _ = run({"2026-10-22": 1})  # the no. 1 too, from his model chance
    assert base_tod[1] < hi[1] == pytest.approx(max(base_tod[1], rating.LIKELY_START_FLOOR))


def _goalie_nights(hist, last=None, dates=("2026-10-22", "2026-10-24", "2026-10-26")):
    tod, nights = {}, {}
    rating.goalie_starts(rating.Model(), "TOR", sorted({g for _, g in hist}), {"TOR": hist}, {g: 20 for _, g in hist},
                         list(dates), date(2026, 10, 22), today_p=tod, by_date=nights, last_start=last)
    return nights


def test_a_three_or_four_goal_loss_also_lowers_the_game_after_next(monkeypatch):
    """Handoff 625, pinned on the shipped constant (handoff 638): after a 3-4 goal loss (not a bad start) the goalie's
    start chance in the game after next is lower."""
    hist = [(f"2026-10-{d:02d}", 1 if i % 4 else 2) for i, d in enumerate(range(1, 21, 2))]
    loss = {"losses": 1, "ga": 3, "toi": 60 * 60}
    assert rating.last_start_shift(loss)[1] == rating.LOSS_34_LOGIT_2 < 0
    with_cut = _goalie_nights(hist, (1, rating.last_start_shift(loss)))
    monkeypatch.setattr(rating, "LOSS_34_LOGIT_2", 0.0)
    without = _goalie_nights(hist, (1, rating.last_start_shift(loss)))
    assert with_cut[1]["2026-10-22"] == pytest.approx(without[1]["2026-10-22"])  # next game: the graded loss cut only
    assert with_cut[1]["2026-10-24"] < without[1]["2026-10-24"]


@pytest.mark.usefixtures("whole_goalie_nights")
def test_three_goalie_team_no1_gets_more_of_the_games_after_the_next(monkeypatch):
    """Handoff 626, pinned on the shipped constant (handoff 638): 3+ goalies started the last 10: the no. 1 gets more of
    every game after the next; the next is unchanged, and each night's chances sum to 1."""
    order = [1, 1, 2, 1, 1, 3, 1, 1, 2, 1]
    hist = [(f"2026-10-{2 * i + 1:02d}", g) for i, g in enumerate(order)]
    lifted = _goalie_nights(hist)
    monkeypatch.setattr(rating, "THREE_GOALIE_NO1_LOGIT", 0.0)
    flat = _goalie_nights(hist)
    assert lifted[1]["2026-10-22"] == pytest.approx(flat[1]["2026-10-22"])
    assert lifted[1]["2026-10-24"] > flat[1]["2026-10-24"] and lifted[1]["2026-10-26"] > flat[1]["2026-10-26"]
    for d in ("2026-10-22", "2026-10-24", "2026-10-26"):
        assert sum(n[d] for n in lifted.values()) == pytest.approx(1.0)


def test_injured_reserve_caps_by_days_and_suspensions_by_length():
    """Handoff 629: IR caps 0.05 today, 0.15 tomorrow, 0.25 later. Handoff 631: a stated N-game suspension caps the games
    until N are served at 0 and none after; no stated length, game j since the listing takes the spell table."""
    note = {"date": "2026-10-10T16:00Z", "short": "Smith was suspended two games for an illegal hit.", "long": ""}
    played = ["2026-10-09", "2026-10-11"]  # one game served after the listing
    assert rating.suspension_caps(note, played, 3) == [0.0, 1.0, 1.0]
    assert rating.suspension_caps(dict(note, short="Smith received a three-game suspension."), played, 3) == [0.0, 0.0, 1.0]
    assert rating.suspension_caps(dict(note, short="Smith was suspended by the league."), played, 3) == list(rating.SUSP_UNKNOWN_CAPS[1:4])
    assert rating.suspension_caps(dict(note, date=None), played, 3) is None
    assert rating.IR_DAY_CAPS[0] < rating.IR_DAY_CAPS[1] < rating.IR_DAY_CAPS[2]


def test_older_goalies_lose_season_share_with_games_left():
    """Handoff 640: share - 0.009 x (team games left / 82) x years over 30, not handed to his partner."""
    order = [1, 1, 2, 1, 1, 2, 1, 1, 2, 1]
    hist = [(f"2026-10-{2 * i + 1:02d}", g) for i, g in enumerate(order)]

    def share(ages, left):
        sea = {}
        rating.goalie_starts(rating.Model(), "TOR", [1, 2], {"TOR": hist}, {1: 50, 2: 20}, ["2026-10-22"], date(2026, 10, 22),
                             season_share=sea, ages=ages, team_left=left)
        return sea
    young, old = share({1: 29.0, 2: 25.0}, 72), share({1: 38.0, 2: 25.0}, 72)
    assert old[1] == pytest.approx(max(young[1] - rating.GOALIE_AGE_SEASON * 72 / 82 * 8, 0.0))
    assert old[2] == pytest.approx(young[2])  # not handed to the partner
    assert share({1: 38.0, 2: 25.0}, 0)[1] == pytest.approx(young[1])  # no games left, no cut
    assert [k for _, k in rating.SEASON_PPS_K] == [8, 15, 30]  # handoff 641's shrink tiers


class PostponedSunday(FakeSession):
    """Handoff 660. The NHL week schedule keeps Sunday's BOS-TOR game on its date, marked postponed (gameScheduleState "PPD"), as it
    kept the cancelled NSH-TBL game of Oct 7 2024 ("CNCL", gameState "FUT"); ESPN's schedule no longer has it."""
    def get(self, url, params=None, headers=None, timeout=None):
        r = super().get(url, params, headers, timeout)
        if "/schedule/" in url:
            wk = copy.deepcopy(r.payload)
            for day in wk["gameWeek"]:
                for g in day["games"]:
                    g["gameScheduleState"] = "PPD" if day["date"] == "2026-10-11" else "OK"
            return Resp(wk)
        return r


def test_postponed_game_isnt_counted(monkeypatch, tmp_path):
    monkeypatch.setattr(rating.requests, "Session", lambda: PostponedSunday())
    monkeypatch.setattr(rating, "INJURY_LOG", tmp_path / "injury_log.jsonl")
    monkeypatch.setattr(rating, "utcnow", lambda: datetime(2026, 10, 9, 16, tzinfo=timezone.utc))
    gs = [dict(espn(111, "Joseph Woll", "TOR", "G", games_left=1)), dict(espn(112, "Anthony Stolarz", "TOR", "G", games_left=1)),
          dict(espn(113, "Jeremy Swayman", "BOS", "G", games_left=1))]  # ESPN: only tonight left
    w = {}
    rating.add_ratings(gs, 2027, TODAY, MONDAY, [], winners=w)
    for p in gs:
        assert p["cr_why"]["exp_starts"] <= p["games_left"] + 0.01, (p["name"], p["cr_why"]["exp_starts"])
        assert "2026-10-11" not in p["cr_g_nights"]
    assert sum(p["cr_why"]["exp_starts"] for p in gs if p["team"] == "TOR") <= 1.01
    assert "2026-10-11" not in {g["date"] for g in w["games"]}  # no pick for a game that won't be played that night


def test_line_without_a_start_time_is_skipped():
    """Handoff 661. A betting-line game with no start time is left out, not a crash that takes the whole rating down."""
    odds = {"games": [{"start_utc": None, "home": {"team": "TOR", "MONEY_LINE_2_WAY": -150}, "away": {"team": "BOS", "MONEY_LINE_2_WAY": 130}},
                      {"start_utc": "2026-10-09T23:00:00Z", "home": {"team": "MTL", "MONEY_LINE_2_WAY": -150}, "away": {"team": "OTT", "MONEY_LINE_2_WAY": 130}}]}
    lines = rating.line_win_probs(odds, TODAY, datetime(2026, 10, 9, 16, tzinfo=timezone.utc))
    assert set(lines) == {"MTL", "OTT"}


# handoffs 664-665: tests pinning 629, 631, 632, 362 and long suspension notes (hunt14/audit4)

def _pasta4(monkeypatch, tmp_path, injury, short, when="2026-10-08T12:00Z"):
    note = {"athlete_id": 103, "name": "David Pastrnak", "short": short, "long": "", "date": when}
    return rate(monkeypatch, tmp_path, [espn(103, "David Pastrnak", "BOS", "RW", injury=injury)], injuries=[note])["David Pastrnak"]


def test_injured_reserve_caps_each_game_by_days_to_it(monkeypatch, tmp_path):
    """Handoff 629: IR is capped game by game (0.05 today, 0.15 tomorrow, 0.25 later), not flat at the 2+ day cap."""
    p = _pasta4(monkeypatch, tmp_path, "INJURY_RESERVE", "IR")
    flat = None
    monkeypatch.setattr(rating, "IR_DAY_CAPS", (0.25, 0.25, 0.25))
    monkeypatch.setattr(rating, "IR_TODAY_BY_HOUR", ())  # the run-time table (968) is part of the game-day cap
    flat = _pasta4(monkeypatch, tmp_path, "INJURY_RESERVE", "IR")
    assert p["cr_dress_next"] <= 0.15 + 1e-9 and p["cr_games"] < flat["cr_games"]
    assert p["cr_dress"] <= 0.25 + 1e-9


def test_served_suspension_counts_his_games(monkeypatch, tmp_path):
    """Handoff 631: a two-game suspension listed Oct 8 caps only the games still to serve."""
    p = _pasta4(monkeypatch, tmp_path, "SUSPENSION", "Pastrnak was suspended two games for boarding.")
    assert p["cr_dress_next"] == 0 and p["cr_games"] > 0.5
    unknown = _pasta4(monkeypatch, tmp_path, "SUSPENSION", "Pastrnak was suspended by the league.")
    assert unknown["cr_dress_next"] == 0 and 0 < unknown["cr_games"] < p["cr_games"] + 1


def test_suspension_tag_stale_once_he_dresses_after_the_note(monkeypatch, tmp_path):
    """Handoff 965 (findings 5367): ESPN left Kaiser tagged SUSPENSION after he came back (shown 0 Nov 29-Dec 3). A note
    dated before a game he dressed for means the suspension is over: no cap. A note after his last game, or no note, keeps
    it; a bare 'suspension' note falls back to the last real one kept."""
    short = "Pastrnak was suspended indefinitely by the league."
    stale = _pasta4(monkeypatch, tmp_path, "SUSPENSION", short, when="2026-10-04T12:00Z")  # he dressed Oct 5 and 7
    assert stale["cr_why"].get("susp_stale") and stale["cr_dress_next"] > 0.5 and stale["cr"] > 0
    fresh = _pasta4(monkeypatch, tmp_path, "SUSPENSION", short, when="2026-10-08T12:00Z")
    assert fresh["cr"] == 0 and "susp_stale" not in fresh["cr_why"]
    none = rate(monkeypatch, tmp_path, [espn(103, "David Pastrnak", "BOS", "RW", injury="SUSPENSION")])["David Pastrnak"]
    assert none["cr"] == 0 and "susp_stale" not in none["cr_why"]
    rating.INJURY_NOTES.write_text(json.dumps({"103": {"name": "David Pastrnak", "short": short, "long": "", "status": "SUSPENSION",
                                                      "date": "2026-10-04T12:00Z", "seen": "2026-10-06"}}))
    bare = _pasta4(monkeypatch, tmp_path, "SUSPENSION", "Suspension", when="2026-10-09T10:00Z")
    assert bare["cr_why"].get("susp_stale") and bare["cr"] > 0


@pytest.mark.parametrize("short", ["Pastrnak was suspended indefinitely by the NHL pending a hearing.",
                                   "Pastrnak was suspended for the remainder of the regular season."])
def test_long_suspension_note_stays_at_zero(monkeypatch, tmp_path, short):
    """A suspension note with long-absence words stays at 0 every game, as before PR #199."""
    assert _pasta4(monkeypatch, tmp_path, "SUSPENSION", short)["cr"] == 0


def _bolduc4(monkeypatch, tmp_path, points=0, bios=None):
    class F(FakeSession):  # Bolduc on 10 minutes in every game, points in the last one
        def get(self, url, params=None, **kw):
            r = super().get(url, params, **kw)
            if "skater/summary" in url and "gameDate" in (params or {}).get("cayenneExp", ""):
                for row in r.payload["data"]:
                    if row["playerId"] == 7:
                        row["timeOnIcePerGame"] = 600
                        if row["gameDate"] == PAST[-1] and points:
                            row["points"] = points
                            row["assists"] = points
            if "skater/summary" in url and "gameDate" not in (params or {}).get("cayenneExp", "") and bios:
                for row in r.payload["data"]:
                    if row["playerId"] in bios:
                        row["gamesPlayed"] = 20  # a rookie: 20 NHL games last season
            if "skater/bios" in url and bios:
                for row in r.payload["data"]:
                    row.update(bios.get(row["playerId"], {}))
            return r
    fake = F()
    monkeypatch.setattr(rating.requests, "Session", lambda: fake)
    monkeypatch.setattr(rating, "INJURY_LOG", tmp_path / "injury_log.jsonl")
    players = [espn(107, "Zack Bolduc", "BOS", "RW"), espn(103, "David Pastrnak", "BOS", "RW")]
    rating.add_ratings(players, 2027, TODAY, MONDAY, [])
    return players[0]


def test_lowest_minutes_depth_skater_with_a_point_keeps_more(monkeypatch, tmp_path):
    """Routine row 362: the lowest-minutes depth skater who had a point gets LOW_SCORER_LOGIT back."""
    on = _bolduc4(monkeypatch, tmp_path, points=1)
    monkeypatch.setattr(rating, "LOW_SCORER_LOGIT", 0.0)
    off = _bolduc4(monkeypatch, tmp_path, points=1)
    assert on["cr_why"].get("toi_rank") == "lowest" and on["cr_games"] > off["cr_games"]


def test_first_round_rookie_gets_more_of_the_season(monkeypatch, tmp_path):
    """Handoff 632: a top-24 pick in his first NHL seasons with few games gets ROOKIE_PICK_SEASON_LOGIT on his Season share."""
    bios = {7: {"draftOverall": 10, "firstSeasonForGameType": 20252026}}
    late_bios = {7: {"draftOverall": 40, "firstSeasonForGameType": 20252026}}
    on, late = _bolduc4(monkeypatch, tmp_path, bios=bios), _bolduc4(monkeypatch, tmp_path, bios=late_bios)
    monkeypatch.setattr(rating, "ROOKIE_PICK_SEASON_LOGIT", 0.0)
    off, late_off = _bolduc4(monkeypatch, tmp_path, bios=bios), _bolduc4(monkeypatch, tmp_path, bios=late_bios)
    assert on["cr_season"] > off["cr_season"] and on["proj_gp"] >= off["proj_gp"]
    assert late["cr_season"] == late_off["cr_season"]  # picked 40th: no lift


def test_rested_no1_gets_a_small_lift_but_not_on_night_2(monkeypatch):
    """Handoff 363: the no. 1's reported chance +0.05 logit on nights that aren't night 2 of a back-to-back; the chain is unchanged."""
    order = [1, 1, 2, 1, 1, 2, 1, 1, 2, 1]
    hist = [(f"2026-10-{2 * i + 1:02d}", g) for i, g in enumerate(order)]

    def nights(lift, dates):
        monkeypatch.setattr(rating, "RESTED_NO1_LOGIT", lift)
        out = {}
        rating.goalie_starts(rating.Model(), "TOR", [1, 2], {"TOR": hist}, {1: 50, 2: 20}, dates, date(2026, 10, 22), by_date=out)
        return out
    rest = ["2026-10-22", "2026-10-25"]
    a, b = nights(0.0, rest), nights(0.05, rest)
    for d in rest:
        assert b[1][d] > a[1][d] and b[1][d] + b[2][d] == pytest.approx(a[1][d] + a[2][d])
    b2b = ["2026-10-22", "2026-10-23"]
    assert nights(0.05, b2b)[1]["2026-10-23"] == pytest.approx(nights(0.0, b2b)[1]["2026-10-23"])


def test_games_before_stated_return_count_less(monkeypatch, tmp_path):
    """Handoff 670: an ESPN-listed skater whose note's return is 0-7 days away dresses less in the games before it."""
    def pasta(lift):
        monkeypatch.setattr(rating, "BEFORE_RETURN_LOGIT", lift)
        inj = [{"athlete_id": 103, "name": "David Pastrnak", "short": "Pastrnak is expected to miss 3-5 days.", "long": "",
                "date": "2026-10-08T14:00Z"}]
        return rate(monkeypatch, tmp_path, [espn(103, "David Pastrnak", "BOS", "RW", injury="DAY_TO_DAY")], injuries=inj)["David Pastrnak"]
    assert pasta(-0.6)["cr_games"] < pasta(0.0)["cr_games"]


# handoffs 672-674: tests pinning 657, 658, 659, 667 and the long-note fixes (hunt14/audit5)

def _mcavoy5(monkeypatch, tmp_path, injury, short, long="", when="2026-10-08T12:00Z", **kw):
    """McAvoy sat BOS's last game (Oct 7); BOS plays today (Oct 9) and Sunday (Oct 11)."""
    note = {"athlete_id": 104, "name": "Charlie McAvoy", "short": short, "long": long, "date": when}
    return rate(monkeypatch, tmp_path, [espn(104, "Charlie McAvoy", "BOS", "D", injury=injury, games_left=2)],
                injuries=[note], **kw)["Charlie McAvoy"]


def test_week_to_week_note_caps_each_game(monkeypatch, tmp_path):
    """Handoff 657: a note whose only long word is week-to-week caps today's game at 0.05 and Sunday's at 0.20 (it was 0)."""
    monkeypatch.setattr(rating, "TAGGED_LATER_LOGIT", 0.0)  # pins the caps under handoff 936's later-game shift
    p = _mcavoy5(monkeypatch, tmp_path, "OUT", "McAvoy (upper body) is considered week-to-week.")
    assert p["cr_dress_next"] <= 0.05 + 1e-9 and 0.05 < p["cr_games"] <= 0.25 + 1e-9
    surgery = _mcavoy5(monkeypatch, tmp_path, "OUT", "McAvoy (upper body) will undergo surgery and is week-to-week.")
    assert surgery["cr"] == 0


def test_timeline_only_note_caps_each_game(monkeypatch, tmp_path):
    """Handoff 657: a note that is long only for its stated 4-6 weeks caps at 0.10 today, 0.30 after."""
    monkeypatch.setattr(rating, "TAGGED_LATER_LOGIT", 0.0)  # pins the caps under handoff 936's later-game shift
    p = _mcavoy5(monkeypatch, tmp_path, "INJURY_RESERVE", "McAvoy (knee) is expected to miss four to six weeks.")
    assert p["cr_dress_next"] <= 0.10 + 1e-9 and p["cr_games"] > p["cr_dress_next"]
    assert p["cr_games"] <= 0.40 + 1e-9


def test_espn_timeline_lowers_season_share(monkeypatch, tmp_path):
    """Handoff 658: a skater out now whose ESPN note states a timeline loses Season share in proportion to it."""
    short = "McAvoy (knee) is expected to miss four to six weeks."
    on = _mcavoy5(monkeypatch, tmp_path, "INJURY_RESERVE", short)
    monkeypatch.setattr(rating, "SEASON_TIMELINE_C", 0.0)
    off = _mcavoy5(monkeypatch, tmp_path, "INJURY_RESERVE", short)
    assert on["cr_season"] < off["cr_season"]


def test_espn_season_out_note_lowers_season_share(monkeypatch, tmp_path):
    """Handoff 659: ESPN's out-for-the-season note cuts the Season share when Daily Faceoff hasn't said so."""
    short = "McAvoy (knee) will miss the remainder of the season."
    on = _mcavoy5(monkeypatch, tmp_path, "INJURY_RESERVE", short)
    monkeypatch.setattr(rating, "ESPN_SEASON_OUT", 0.0)
    off = _mcavoy5(monkeypatch, tmp_path, "INJURY_RESERVE", short)
    assert on["cr_season"] < off["cr_season"] and on["cr"] == 0


def test_espn_season_out_note_adds_to_daily_faceoff_season_ending(monkeypatch, tmp_path):
    """Handoff 841: when Daily Faceoff and ESPN both say out for the season, ESPN's cut adds to Daily Faceoff's (15 such
    players 2023-26 dressed 0.001 of the rest)."""
    assert rating.NEWS_SEASON_OUT == -1.8 and rating.NEWS_SURGERY == -0.3
    short = "McAvoy (knee) will miss the remainder of the season."
    news = {"injuries": {"4": {"ts": "2026-10-08T20:00:00", "season": True, "surgery": False}}, "roster-moves": {},
            "fetched": rating.utcnow().strftime("%Y-%m-%dT%H:%MZ")}
    on = _mcavoy5(monkeypatch, tmp_path, "INJURY_RESERVE", short, dfo_news=news)
    assert on["cr_why"]["season_news"] == ["season-ending"]
    monkeypatch.setattr(rating, "ESPN_SEASON_OUT", 0.0)
    off = _mcavoy5(monkeypatch, tmp_path, "INJURY_RESERVE", short, dfo_news=news)
    assert on["cr_season"] < off["cr_season"]


def test_offseason_mover_week_and_season_multipliers_differ(monkeypatch, tmp_path):
    """Handoff 667: the Week cut is OFFSEASON_MOVER_MULT_WEEK (0.98), the Season keeps OFFSEASON_MOVER_MULT (0.965)."""
    def matthews(week, season):
        monkeypatch.setattr(rating, "OFFSEASON_MOVER_MULT", season)
        monkeypatch.setattr(rating, "OFFSEASON_MOVER_MULT_WEEK", week)
        return rate(monkeypatch, tmp_path, [espn(101, "Auston Matthews", "TOR", "C")], FakeSession(last_team={1: "BOS"}))["Auston Matthews"]
    assert rating.OFFSEASON_MOVER_MULT_WEEK == 0.98 and rating.OFFSEASON_MOVER_MULT == 0.965
    plain, shipped = matthews(1.0, 1.0), matthews(0.98, 0.965)
    assert shipped["cr_fpg"] == pytest.approx(0.98 * plain["cr_fpg"], abs=0.01)
    assert matthews(0.98, 1.0)["cr_season"] == plain["cr_season"]  # the Week multiplier leaves the Season alone



def _why5(short, long_=""):
    return rating.injury_note({"short": short, "long": long_, "name": "Joe Test", "date": "2026-10-15"}, date(2026, 10, 15))["long_why"]


def test_unclear_return_alone_isnt_a_long_absence(monkeypatch, tmp_path):
    """'Unclear when he'll return' with no other long word: the status caps, not 0 (dressed 25-30%, audit5 t_site_long3)."""
    assert _why5("Test (lower body) was placed on injured reserve.", "It's unclear when he will be ready to return.") == "unclear"
    assert _why5("Test is week-to-week.", "It's unclear when Test will return.") == "wtw"
    p = _mcavoy5(monkeypatch, tmp_path, "OUT", "McAvoy (lower body) will miss Friday's game.",
                long="It's unclear when he will be ready to return to the lineup.")
    assert p["cr_games"] > 0.1


def test_ltir_with_another_long_word_keeps_the_ltir_cap():
    """LTIR plus week-to-week or a stated timeline: the LTIR 5% cap, as the 657 replay grouped LTIR (audit5 t_ltir_mix)."""
    assert _why5("Test was placed on LTIR and is week-to-week.") == "ltir"
    assert _why5("Test was placed on LTIR after surgery.") == "words"


def test_fresh_illness_note_lifts_the_injury_cap(monkeypatch, tmp_path):
    """Handoff 676: an illness note at most 3 days old caps the chance to play at 0.75, not OUT's 0.35; IR's game today keeps 0.05."""
    plain = _mcavoy5(monkeypatch, tmp_path, "OUT", "McAvoy (upper body) is out.")
    ill = _mcavoy5(monkeypatch, tmp_path, "OUT", "McAvoy (illness) is out.")
    stale = _mcavoy5(monkeypatch, tmp_path, "OUT", "McAvoy (illness) is out.", when="2026-10-02T12:00Z")
    stale_plain = _mcavoy5(monkeypatch, tmp_path, "OUT", "McAvoy (upper body) is out.", when="2026-10-02T12:00Z")
    assert ill["cr_games"] > plain["cr_games"] and ill["cr_games"] <= 2 * 0.75 + 1e-9
    assert stale["cr_games"] == pytest.approx(stale_plain["cr_games"])
    # ESPN swaps the note for a bare "out" (Evangelista, Oct 15): his last real note, still fresh, keeps the lift
    _mcavoy5(monkeypatch, tmp_path, "DAY_TO_DAY", "McAvoy (illness) is a game-time decision.")
    assert _mcavoy5(monkeypatch, tmp_path, "OUT", "out", when="2026-10-09T10:00Z")["cr_games"] == pytest.approx(ill["cr_games"])
    ir = _mcavoy5(monkeypatch, tmp_path, "INJURY_RESERVE", "McAvoy is sick and was placed on injured reserve.")
    assert ir["cr_dress_next"] <= 0.05 + 1e-9 and 0.25 < ir["cr_games"] <= 0.05 + 0.75 + 1e-9
    assert rating.note_words({"name": "Charlie McAvoy", "short": "McAvoy is not sick.", "long": ""}) == (False, False)


def test_return_words_lift_the_cap_and_the_chance(monkeypatch, tmp_path):
    """Handoff 677: ESPN return words about him lift OUT's cap to 0.5 and add RETURN_LOGIT to each game; hedged words don't."""
    monkeypatch.setattr(rating, "TAGGED_LATER_LOGIT", 0.0)  # pins the caps under handoff 936's later-game shift
    plain = _mcavoy5(monkeypatch, tmp_path, "OUT", "McAvoy (upper body) won't play Friday.")
    back = _mcavoy5(monkeypatch, tmp_path, "OUT", "McAvoy (upper body) practiced fully Thursday and will play Sunday.")
    hedged = _mcavoy5(monkeypatch, tmp_path, "OUT", "McAvoy (upper body) hopes he will play Sunday.")
    assert back["cr_games"] > plain["cr_games"] and back["cr_games"] <= 2 * 0.5 + 1e-9
    assert hedged["cr_games"] == pytest.approx(plain["cr_games"])
    monkeypatch.setattr(rating, "RETURN_LOGIT", 0.0)
    assert _mcavoy5(monkeypatch, tmp_path, "OUT", "McAvoy (upper body) practiced fully Thursday and will play Sunday.")["cr_games"] \
        <= back["cr_games"] + 1e-9
    assert rating.note_words({"name": "Charlie McAvoy", "short": "McAvoy (flu) will play Sunday.", "long": ""}) == (True, False)


def test_goalie_dfo_injury_news_caps_his_starts(monkeypatch, tmp_path):
    """Handoff 679: Daily Faceoff injury news since his last appearance, with no return or full-practice words, caps a goalie's
    start chance at 0.2 next game and 0.35 later; his partner takes the rest. Return words, or news before his last game, don't."""
    monkeypatch.setattr(rating.requests, "Session", lambda: FakeSession())
    monkeypatch.setattr(rating, "INJURY_LOG", tmp_path / "injury_log.jsonl")

    def toronto(items, also=None, starters=()):
        news = {"fetched": "2099-01-01T00:00Z", "recent": {"11": items, **(also or {})}}
        players = [espn(111, "Joseph Woll", "TOR", "G"), espn(112, "Anthony Stolarz", "TOR", "G")]
        rating.add_ratings(players, 2027, TODAY, MONDAY, list(starters), dfo_news=news)
        return {p["name"]: p for p in players}
    base = toronto([])
    hurt = toronto([{"ts": f"{TODAY}T01:00:00", "cat": "inj", "f": []}])
    back = toronto([{"ts": f"{TODAY}T01:00:00", "cat": "inj", "f": []}, {"ts": f"{TODAY}T02:00:00", "cat": "inj", "f": ["ret"]}])
    old = toronto([{"ts": "2026-09-01T01:00:00", "cat": "inj", "f": []}])
    assert hurt["Joseph Woll"]["cr_games"] < base["Joseph Woll"]["cr_games"]
    # handoffs 695, 697: the news's ET date (01:00 UTC is the evening before)
    assert hurt["Joseph Woll"]["cr_why"]["dfo_inj"] == str(TODAY - timedelta(days=1)) and "dfo_inj" not in base["Joseph Woll"]["cr_why"]
    both = toronto([{"ts": f"{TODAY}T01:00:00", "cat": "inj", "f": []}], also={"12": [{"ts": f"{TODAY}T01:00:00", "cat": "inj", "f": []}]})
    assert "dfo_inj" not in both["Joseph Woll"]["cr_why"]  # handoff 699: no healthy partner without the news takes his starts
    assert hurt["Anthony Stolarz"]["cr_games"] > base["Anthony Stolarz"]["cr_games"]
    assert back["Joseph Woll"]["cr_games"] == base["Joseph Woll"]["cr_games"]
    assert old["Joseph Woll"]["cr_games"] == base["Joseph Woll"]["cr_games"]
    # handoff 698: Daily Faceoff confirms him for tonight, so his news no longer cuts the games after
    conf = [{"date": str(TODAY), "games": [{"team": "TOR", "goalie": "Joseph Woll", "status": "Confirmed"}]}]
    c_hurt = toronto([{"ts": f"{TODAY}T01:00:00", "cat": "inj", "f": []}], starters=conf)
    assert c_hurt["Joseph Woll"]["cr_games"] == pytest.approx(toronto([], starters=conf)["Joseph Woll"]["cr_games"])


# handoffs 681 and 683: pinned lines from #205-#206 (hunt14/audit6)
def test_season_boost_reads_the_whole_weeks_team_games(monkeypatch, tmp_path):
    """Handoff 668: the boosted ice-time trees read his team's games in the whole Monday-Sunday week (as trained), not the
    games left; the Week ridge never gets the boosted forecasts."""
    seen = []
    ff = rating.forecast_features

    def spy(f, sk, toi_boost=None, season=False):
        seen.append((season, bool(toi_boost), f.get("team_games")))
        return ff(f, sk, toi_boost, season)
    monkeypatch.setattr(rating, "forecast_features", spy)
    # Matthews left his last game early: the kept-games path (short_opening) rates him a second time
    rate(monkeypatch, tmp_path, [espn(101, "Auston Matthews", "TOR", "C"), espn(104, "Charlie McAvoy", "BOS", "D")],
         FakeSession(short_last={1: 200}))
    season_calls = [s for s in seen if s[0]]
    assert season_calls and all(b for _, b, _ in season_calls) and not any(b for s, b, _ in seen if not s)
    assert {tg for *_, tg in season_calls} == {len(WEEK)}  # 4 games Mon-Sun, 2 of them before TODAY


def test_return_logit_lifts_a_game_below_the_cap():
    """Handoff 677: return words add RETURN_LOGIT to each game's chance under its caps (week_slack)."""
    def row(**kw):
        return {"p": {"cr_fpg": 2.0, "cr_why": {}}, "pid": 1, "team": "TOR", "isD": False, "dates": ["2026-10-07", "2026-10-09"],
                "per_game": [0.3, 0.3], "before": [0.3, 0.3], "caps": [0.5, 0.5], "missed": 1, "after_trip": [False, False], **kw}
    base, back = row(), row(return_words=True)
    rating.week_slack([base, back], {}, None)  # too few for the slack: only these shifts move them
    want = 1 / (1 + math.exp(-(math.log(0.3 / 0.7) + rating.RETURN_LOGIT)))
    assert back["per_game"] == pytest.approx([want, want]) and base["per_game"] == pytest.approx([0.3, 0.3])


def test_return_words_need_him_as_the_subject():
    """Handoff 677: 'will play' about someone else (no 'he' or his name just before it) doesn't count."""
    assert rating.note_words({"name": "Charlie McAvoy", "short": "Coach says the team will play Sunday without McAvoy.", "long": ""}) == (False, False)
    assert rating.note_words({"name": "Charlie McAvoy", "short": "McAvoy (upper body) will play Sunday.", "long": ""}) == (False, True)


def test_illness_and_return_constants_as_measured(monkeypatch, tmp_path):
    """Handoffs 676/677 constants as measured; the illness cap reaches a later game."""
    assert rating.ILLNESS_CAP == 0.75 and rating.ILLNESS_DAYS == 3 and rating.RETURN_CAP == 0.5 and rating.RETURN_LOGIT == 0.5
    ill = _mcavoy5(monkeypatch, tmp_path, "OUT", "McAvoy (illness) is out.")
    monkeypatch.setattr(rating, "ILLNESS_CAP", 0.5)
    lower = _mcavoy5(monkeypatch, tmp_path, "OUT", "McAvoy (illness) is out.")
    assert ill["cr_games"] > lower["cr_games"]


def test_ltir_beats_indefinitely():
    """Handoff 673: LTIR wins over 'indefinitely' (a 'words' kind), not only over week-to-week."""
    assert _why5("Test was placed on LTIR and is out indefinitely.") == "ltir"

def test_stored_long_note_behind_bare_out_gets_no_return_lift(monkeypatch, tmp_path):
    """IR note: surgery, expected back in December (long). ESPN then lists him OUT with a bare 'out' (carry_injury_notes
    doesn't swap it: OUT is less severe than IR). The words read the stored surgery note as 'expected to return'."""
    long_ = "McAvoy (knee) underwent surgery and is expected to return in December."
    assert rating.injury_note({"short": long_, "long": "", "name": "Charlie McAvoy", "date": "2026-10-08T12:00Z"},
                              rating.date(2026, 10, 9))["long"]
    _mcavoy5(monkeypatch, tmp_path, "INJURY_RESERVE", long_)
    after = _mcavoy5(monkeypatch, tmp_path, "OUT", "out", when="2026-10-09T10:00Z")
    plain_dir = tmp_path / "plain"; plain_dir.mkdir()
    monkeypatch.setattr(rating, "INJURY_NOTES", plain_dir / "injury_notes.json")
    plain = _mcavoy5(monkeypatch, tmp_path, "OUT", "out", when="2026-10-09T10:00Z")
    print("after stored surgery note", after["cr_games"], after["cr_dress_next"], "| bare out, no stored note", plain["cr_games"])
    assert after["cr_games"] <= plain["cr_games"] + 1e-9


def test_stored_dtd_long_note_behind_bare_out(monkeypatch, tmp_path):
    """Stored DAY_TO_DAY note that reads long ('week-to-week ... expected to return'); now OUT with a bare 'out'."""
    long_ = "McAvoy (upper body) is considered week-to-week and is expected to return later this month."
    _mcavoy5(monkeypatch, tmp_path, "DAY_TO_DAY", long_)
    after = _mcavoy5(monkeypatch, tmp_path, "OUT", "out", when="2026-10-09T10:00Z")
    plain_dir = tmp_path / "plain"; plain_dir.mkdir()
    monkeypatch.setattr(rating, "INJURY_NOTES", plain_dir / "injury_notes.json")
    plain = _mcavoy5(monkeypatch, tmp_path, "OUT", "out", when="2026-10-09T10:00Z")
    direct = _mcavoy5(monkeypatch, tmp_path, "OUT", long_)
    print("stored wtw note behind 'out'", after["cr_games"], "| bare out", plain["cr_games"], "| same note shown directly", direct["cr_games"])
    assert after["cr_games"] <= max(plain["cr_games"], direct["cr_games"]) + 1e-9


def test_free_agents_on_a_later_game_still_fill_tonight(monkeypatch):
    """Handoff 680: after the night's first puck a free agent's game tonight no longer counts for an add, but his team's
    lineup tonight still has him, so his chance counts in tonight's sums and his rostered teammates get no fake open spots."""
    def row(pid, dates, chances, **kw):
        return {"p": {"cr_fpg": 2.0, "cr_why": {}}, "pid": pid, "team": "TOR", "isD": False, "dates": list(dates),
                "per_game": list(chances), "caps": [1.0] * len(chances), **kw}
    both = ["2026-10-09", "2026-10-11"]
    roster = lambda: [row(k, both, (0.85, 0.85)) for k in range(12)]
    fas = lambda: [row(20 + k, both[1:], (0.85,), j0=1, others=[("2026-10-09", 0.85, 1.0, False, 0)]) for k in range(3)]
    without, with_fa = roster(), roster()
    rating.week_slack(without + [{**r, "others": []} for r in fas()], {}, None)
    rating.week_slack(with_fa + fas(), {}, None)
    assert with_fa[0]["p"]["cr_dress_next"] < without[0]["p"]["cr_dress_next"]  # tonight is full again
    assert abs(with_fa[0]["p"]["cr_why"].get("week_slack", 0)) < abs(without[0]["p"]["cr_why"].get("week_slack", 0))


def test_no1_gets_a_small_lift_after_another_goalie_started(monkeypatch):
    """Handoff 364: the backup started the team's last game, so the no. 1's reported chance gets +0.1 logit on every game
    left; the chain is unchanged, and after the no. 1's own start nothing moves."""
    def nights(lift, order):
        monkeypatch.setattr(rating, "NO1_AFTER_OTHER_LOGIT", lift)
        hist = [(f"2026-10-{2 * i + 1:02d}", g) for i, g in enumerate(order)]
        out = {}
        rating.goalie_starts(rating.Model(), "TOR", [1, 2], {"TOR": hist}, {1: 50, 2: 20}, ["2026-10-22", "2026-10-25"],
                             date(2026, 10, 22), by_date=out)
        return out
    backup_last = [1, 1, 2, 1, 1, 2, 1, 1, 1, 2]
    a, b = nights(0.0, backup_last), nights(0.1, backup_last)
    for d in ("2026-10-22", "2026-10-25"):
        assert b[1][d] > a[1][d] and b[1][d] + b[2][d] == pytest.approx(a[1][d] + a[2][d])
    no1_last = backup_last[:-1] + [1]
    assert nights(0.1, no1_last)[1] == pytest.approx(nights(0.0, no1_last)[1])


# handoffs 690-691: the night's first puck (hunt14/puck)
def test_first_puck_keeps_a_free_agents_later_games(monkeypatch, tmp_path):
    starts = {"2026-10-09": "2026-10-09T23:30:00Z"}  # TOR-BOS tonight at 7:30 PM ET; another game started at 7

    def run(clock, fa_left, fa_start):
        monkeypatch.setattr(rating, "utcnow", lambda: clock)
        ps = [dict(espn(104, "Charlie McAvoy", "BOS", "D", games_left=fa_left), owner="freeagent", today_start=fa_start),
              dict(espn(101, "Auston Matthews", "TOR", "C", games_left=2), owner="mine", today_start=starts["2026-10-09"]),
              dict(espn(108, "Zack Bolduc", "BOS", "LW", games_left=2), owner="other", today_start=starts["2026-10-09"])]
        return rate(monkeypatch, tmp_path, ps, fake=FakeSession(starts=starts))
    first = "2026-10-09T23:00:00Z"
    before = run(datetime(2026, 10, 9, 22, 55, tzinfo=timezone.utc), 2, first)
    after = run(datetime(2026, 10, 9, 23, 10, tzinfo=timezone.utc), 1, first)
    mc0, mc1 = before["Charlie McAvoy"], after["Charlie McAvoy"]
    # Sunday's chance is the same game either way: games before the puck less tonight's
    assert mc1["cr_games"] == pytest.approx(mc0["cr_games"] - mc0["cr_dress_next"], abs=0.011)
    for n in ("Auston Matthews", "Zack Bolduc"):  # tonight's game is still ahead for them: nothing moves
        assert (after[n]["cr"], after[n]["cr_games"], after[n]["cr_dress_next"]) == (before[n]["cr"], before[n]["cr_games"], before[n]["cr_dress_next"])


def test_conditioning_loan_counts_less_than_a_send_down():
    """Handoff 688: a Daily Faceoff send-down that says conditioning gets NEWS_CONDITIONING_SEASON back on the Season logit."""
    from datetime import datetime, timezone
    now = datetime(2026, 10, 20, 12, tzinfo=timezone.utc)
    news = lambda cond: {"roster-moves": {"7": {"ts": "2026-10-15T12:00", "down": True, "up": False, "cond": cond}}}
    down, why = rating.news_season_logit(news(False), 7, "2026-10-14", 3, 10, now)
    cond, why2 = rating.news_season_logit(news(True), 7, "2026-10-14", 3, 10, now)
    assert cond == pytest.approx(down + rating.NEWS_CONDITIONING_SEASON) and "conditioning loan" in why2 and "sent down" in why
    import leads
    assert leads.news_flags({"details": "He was assigned to the AHL on a conditioning loan.", "newsCategoryName": "Send Down"})["cond"]


def test_listed_after_playing_lowers_the_season_share(monkeypatch, tmp_path):
    """Handoff 687: ESPN still lists a skater who played his team's last game, from a note around that game: Season share down."""
    def pasta(short, when="2026-10-07T20:00Z", lift=-0.3):
        monkeypatch.setattr(rating, "LISTED_PLAYED_SEASON", lift)
        inj = [{"athlete_id": 103, "name": "David Pastrnak", "short": short, "long": "", "date": when}]
        return rate(monkeypatch, tmp_path, [espn(103, "David Pastrnak", "BOS", "RW", injury="DAY_TO_DAY")], injuries=inj)["David Pastrnak"]
    on, off = pasta("Pastrnak (lower body) is day-to-day."), pasta("Pastrnak (lower body) is day-to-day.", lift=0.0)
    assert on["cr_season"] < off["cr_season"]
    personal = pasta("Pastrnak is away from the team for personal reasons.")
    assert personal["cr_season"] == pasta("Pastrnak is away from the team for personal reasons.", lift=0.0)["cr_season"]
# handoff 678: the forecast ridges' teammate and PP-share inputs (rating.teammate_inputs, model/train.py add_teammates)
TEAMMATE_KEYS = ("sh_hat", "sh_hat_D", "ps_l5", "ps_l10", "ps_std", "ppx_l5", "ppx_l10", "ppx_std")


def test_teammate_inputs_reach_the_forecasts(monkeypatch, tmp_path):
    """Every skater with games gets the eight inputs, finite, in both the Week and the Season forecasts; the model files
    list them among the forecast ridges' inputs."""
    seen = []
    ff = rating.forecast_features

    def spy(f, sk, toi_boost=None, season=False):
        seen.append((season, dict(f)))
        return ff(f, sk, toi_boost, season)
    monkeypatch.setattr(rating, "forecast_features", spy)
    rate(monkeypatch, tmp_path, [espn(101, "Auston Matthews", "TOR", "C"), espn(104, "Charlie McAvoy", "BOS", "D")])
    played = [f for _, f in seen if f.get("std_gp")]
    assert {s for s, f in seen if f.get("std_gp")} == {True, False}
    for f in played:
        for k in TEAMMATE_KEYS:
            assert f.get(k) is not None and math.isfinite(f[k]), k
        assert f["sh_hat_D"] == (f["sh_hat"] if f["is_D"] else 0.0)
    sk = rating.Model().sk
    for fc in (sk["toi_forecast"], sk["season"]["toi_forecast"]):
        assert {"sh_hat", "sh_hat_D"} <= set(fc["y_toi"]["inputs"])
        assert {"ps_l5", "ps_l10", "ps_std", "ppx_l5", "ppx_l10", "ppx_std"} <= set(fc["y_pptoi"]["inputs"])


def tm_games(team, roster, n, pp=None):
    """by_player for one team: roster [(pid, pos, toi)], all dressed in n games; pp: {pid: PP TOI each game}."""
    out = {}
    for pid, pos, toi in roster:
        out[pid] = [{"id": pid, "game": f"{team}{i}", "date": f"2026-10-{i + 1:02d}", "team": team, "pos": pos, "toi": toi,
                     "pptoi": (pp or {}).get(pid, 0.0)} for i in range(n)]
    return out


def test_sh_hat_is_zero_when_expected_teammates_match_his_recent_ones():
    """Every teammate sure to dress next week (chance 1) and dressed in all his games: C_hat = C10, sh_hat = 0."""
    roster = [(1, "C", 18.0), (2, "C", 15.0), (3, "L", 12.0), (4, "D", 22.0), (5, "D", 19.0)]
    bp = tm_games("TOR", roster, 12)
    tg = {"TOR": [f"TOR{i}" for i in range(12)]}
    one = {"features": [], "baseline": 1.0, "trees": []}
    out = rating.teammate_inputs(bp, tg, {pid: {} for pid in bp}, one)
    for pid in bp:
        assert out[pid]["sh_hat"] == pytest.approx(0.0, abs=1e-9)
    # a forward sure to miss next week: the other forwards expect more minutes (sh_hat > 0), the D don't move
    half = rating.teammate_inputs(bp, tg, {pid: {"out": pid == 2} for pid in bp},
                                  {"features": ["out"], "baseline": 1.0, "trees": [[[0, -1, -1], [0.5, 0.0, -1.0], [1, 0, 0], [2, 0, 0], [1, 0, 0]]]})
    assert half[1]["sh_hat"] > 0.1 and half[3]["sh_hat"] > 0.1 and half[4]["sh_hat"] == pytest.approx(0.0, abs=1e-9)
    # without the Week dress model: missing (the ridges' training mean)
    assert rating.teammate_inputs(bp, tg, {}, None)[1]["sh_hat"] is None


def test_pp_share_capped_at_one_and_quiet_games_skipped():
    """His PP share is his PP TOI over the most PP TOI on his team that game, never above 1; a game with 0.25 PP min or less
    is skipped; ppx = share x the team's PP minutes per game (shrunk to the league's)."""
    bp = tm_games("TOR", [(1, "C", 18.0), (2, "C", 15.0)], 6, pp={1: 3.0, 2: 1.5})
    bp[2][-1]["pptoi"] = 3.2  # more than the PP1 forward that game: share 1, and his 3.0 becomes 3 / 3.2
    for p in (1, 2):
        bp[p][0]["pptoi"] = 0.2  # a quiet first game: team PP time 0.2 min, skipped
    tg = {"TOR": [f"TOR{i}" for i in range(6)]}
    out = rating.teammate_inputs(bp, tg)
    assert all(0 <= out[p][f"ps_{w}"] <= 1 for p in (1, 2) for w in ("l5", "l10", "std"))
    assert out[1]["ps_std"] == pytest.approx((4 * 1.0 + 3.0 / 3.2) / 5)
    assert out[2]["ps_l5"] == pytest.approx((4 * 0.5 + 1.0) / 5)
    rate_ = (0.2 + 4 * 3.0 + 3.2 + 5 * (0.2 + 4 * 3.0 + 3.2) / 6) / (6 + 5)
    assert out[1]["ppx_std"] == pytest.approx(out[1]["ps_std"] * rate_)
    assert out[1]["sh_hat"] is None  # no Week dress model given


# handoff 692: pinned lines from #207-#209 (hunt14/audit7)
def test_goalie_dfo_constants_as_measured():
    """Handoff 679: 0.2 next game, 0.35 later, 14 days (hunt14/gnotes 2066; 7 and 28 days and 0.1/0.5 caps were variants)."""
    assert rating.GOALIE_DFO_INJ_CAPS == (0.2, 0.35) and rating.GOALIE_DFO_INJ_DAYS == 14


def _nights(dates, **kw):
    model = rating.Model()
    hist = [(f"2026-10-{d:02d}", 1 if i % 4 else 2) for i, d in enumerate(range(1, 21, 2))]
    nights = {}
    rating.goalie_starts(model, "TOR", [1, 2], {"TOR": hist}, {1: 50, 2: 32}, dates, date(2026, 10, 22), by_date=nights, **kw)
    return nights[1]


def test_goalie_dfo_factor_is_min_with_espn_and_per_game(monkeypatch):
    """Handoff 679: the factor is min(ESPN's, 0.2) on the next game and min(ESPN's, 0.35) later, so an ESPN-OUT goalie stays 0
    and the later games are cut less than the next one."""
    monkeypatch.setattr(rating, "UNTAGGED_START_CAP", 1.0)  # the untagged-goalie cap (944) has its own test
    monkeypatch.setattr(rating, "UNTAGGED_ONE_DAY_OFF_CAP", 1.0)
    one, two = ["2026-10-22"], ["2026-10-22", "2026-10-24"]
    cut = {1: (0.2, 0.35)}
    # next game: the same as an ESPN factor of 0.2; DTD 0.5 -> 0.2; OUT 0 stays 0
    assert _nights(one, dfo_inj=cut)["2026-10-22"] == pytest.approx(_nights(one, injury={1: 0.2})["2026-10-22"])
    assert _nights(one, dfo_inj=cut, injury={1: 0.5})["2026-10-22"] == pytest.approx(_nights(one, injury={1: 0.2})["2026-10-22"])
    assert _nights(two, dfo_inj=cut, injury={1: 0.0}) == {"2026-10-22": 0.0, "2026-10-24": 0.0}
    # later game: cut by 0.35, so higher than with 0.2 on every game
    assert _nights(two, dfo_inj=cut)["2026-10-24"] > _nights(two, injury={1: 0.2})["2026-10-24"] + 0.01


def _woll(monkeypatch, tmp_path, items):
    monkeypatch.setattr(rating.requests, "Session", lambda: FakeSession())
    monkeypatch.setattr(rating, "INJURY_LOG", tmp_path / "injury_log.jsonl")
    players = [espn(111, "Joseph Woll", "TOR", "G"), espn(112, "Anthony Stolarz", "TOR", "G")]
    rating.add_ratings(players, 2027, TODAY, MONDAY, [], dfo_news={"fetched": "2099-01-01T00:00Z", "recent": {"11": items}})
    return players[0]["cr_games"]


def test_goalie_dfo_posting_rule_and_full_practice(monkeypatch, tmp_path):
    """Handoff 679: only news posted after 20:00 UTC on his last appearance's date counts (his last game in the fake league
    is Oct 7), and 'full' practice words exempt him like return words."""
    base = _woll(monkeypatch, tmp_path, [])
    assert _woll(monkeypatch, tmp_path, [{"ts": "2026-10-07T19:00:00", "cat": "inj", "f": []}]) == base
    assert _woll(monkeypatch, tmp_path, [{"ts": "2026-10-07T21:00:00", "cat": "inj", "f": []}]) < base
    assert _woll(monkeypatch, tmp_path, [{"ts": "2026-10-08T21:00:00", "cat": "inj", "f": ["full"]}]) == base
    assert _woll(monkeypatch, tmp_path, [{"ts": "2026-10-08T21:00:00", "cat": "move", "f": ["down"]}]) == base


def test_stored_unclear_note_behind_bare_out_keeps_the_return_lift(monkeypatch, tmp_path):
    """#207 (handoff 681) keeps a stored note whose only long word is 'unclear when' (handoff 675's reset): its return
    words still lift a bare 'out', and the details say why (handoff 685's note_lift)."""
    from test_add_ratings import _mcavoy5
    short = "McAvoy (upper body) will play Saturday."
    long_ = short + " It's unclear when he'll return to full strength."
    wl = rating.injury_note({"short": short, "long": long_, "name": "Charlie McAvoy", "date": "2026-10-08T12:00Z"}, date(2026, 10, 9))
    assert wl["long"] and wl["long_why"] == "unclear"
    _mcavoy5(monkeypatch, tmp_path, "DAY_TO_DAY", short, long_)
    after = _mcavoy5(monkeypatch, tmp_path, "OUT", "out", when="2026-10-09T10:00Z")
    plain_dir = tmp_path / "plain"; plain_dir.mkdir()
    monkeypatch.setattr(rating, "INJURY_NOTES", plain_dir / "injury_notes.json")
    plain = _mcavoy5(monkeypatch, tmp_path, "OUT", "out", when="2026-10-09T10:00Z")
    assert after["cr_games"] > plain["cr_games"] and after["cr_why"].get("note_lift") == "return"
    assert plain["cr_why"].get("note_lift") is None


def test_illness_note_lift_says_illness(monkeypatch, tmp_path):
    from test_add_ratings import _mcavoy5
    sick = _mcavoy5(monkeypatch, tmp_path, "DAY_TO_DAY", "McAvoy is day-to-day with an illness.", when="2026-10-08T12:00Z")
    assert sick["cr_why"].get("note_lift") == "illness"


# PR #208 (handoffs 364, 687, 688): lines no test pins (hunt14/audit7 mutants D1, D3, E1, E3, E5, F1)
def test_208_constants_as_measured():
    assert rating.NO1_AFTER_OTHER_LOGIT == 0.1 and rating.LISTED_PLAYED_SEASON == -0.3 and rating.NEWS_CONDITIONING_SEASON == 0.5


@pytest.mark.usefixtures("whole_goalie_nights")
def test_no1_after_other_lift_is_on_the_reported_chance_only(monkeypatch):
    """Handoff 364 (ledger 2137 'q' mode): +0.1 on each game's reported chance; the chain keeps p, so with two goalies every
    game's log-odds move by exactly 0.1 (a chain version compounds on later games)."""
    import math
    def nights(lift):
        monkeypatch.setattr(rating, "NO1_AFTER_OTHER_LOGIT", lift)
        hist = [(f"2026-10-{2 * i + 1:02d}", g) for i, g in enumerate([1, 1, 2, 1, 1, 2, 1, 1, 1, 2])]
        out = {}
        rating.goalie_starts(rating.Model(), "TOR", [1, 2], {"TOR": hist}, {1: 50, 2: 20},
                             ["2026-10-22", "2026-10-24", "2026-10-26"], date(2026, 10, 22), by_date=out)
        return out[1]
    lo = lambda v: math.log(v / (1 - v))
    a, b = nights(0.0), nights(0.1)
    for d in a:
        assert lo(b[d]) - lo(a[d]) == pytest.approx(0.1, abs=1e-6)


def test_listed_after_playing_needs_a_note_near_his_last_game_and_a_game_played(monkeypatch, tmp_path):
    """Handoff 687: a note from before the day before his last game (Oct 7) doesn't count, nor does a player who sat it."""
    from test_add_ratings import rate
    def season(pid, name, team, pos, short, when, lift):
        monkeypatch.setattr(rating, "LISTED_PLAYED_SEASON", lift)
        inj = [{"athlete_id": pid, "name": name, "short": short, "long": "", "date": when}]
        return rate(monkeypatch, tmp_path, [espn(pid, name, team, pos, injury="DAY_TO_DAY")], injuries=inj)[name]["cr_season"]
    old = "Pastrnak (lower body) is day-to-day."
    assert season(103, "David Pastrnak", "BOS", "RW", old, "2026-10-05T20:00Z", -0.3) == season(103, "David Pastrnak", "BOS", "RW", old, "2026-10-05T20:00Z", 0.0)
    assert season(103, "David Pastrnak", "BOS", "RW", old, "2026-10-06T20:00Z", -0.3) < season(103, "David Pastrnak", "BOS", "RW", old, "2026-10-06T20:00Z", 0.0)
    sat = "McAvoy (upper body) is day-to-day."  # McAvoy sat BOS's last game (Oct 7)
    assert season(104, "Charlie McAvoy", "BOS", "D", sat, "2026-10-07T20:00Z", -0.3) == season(104, "Charlie McAvoy", "BOS", "D", sat, "2026-10-07T20:00Z", 0.0)


# PR #209 (handoff 678): teammate_inputs lines no test pins (hunt14/audit7 mutants G1, G2, G4, G11, G12, G13)
def test_teammate_constants_as_measured():
    assert rating.TEAMMATE_REP == {"F": 12.0, "D": 17.0} and rating.TEAMMATE_K == 2.0
    assert rating.PP_TEAM_MIN == 0.25 and rating.PP_RATE_K == 5.0


def _tm(team, roster, n, first=0):
    return {pid: [{"id": pid, "game": f"{team}{i}", "date": f"2026-10-{i + 1:02d}", "team": team, "pos": pos, "toi": toi,
                   "pptoi": pp} for i in range(first, n)] for pid, pos, toi, pp in roster}


def test_sh_hat_formula_last_ten_games_and_shrink():
    """Handoff 678: m = (TOI + 2 x 12 F) / (GP + 2); C10 over his last 10 games with the team; sh = (C10 - C_hat) m / (C_hat + m).
    Forward 3 dressed only the first 6 of 12 games and is out next week (chance 0)."""
    bp = _tm("TOR", [(1, "C", 18.0, 0.0), (2, "C", 15.0, 0.0)], 12)
    bp.update(_tm("TOR", [(3, "C", 10.0, 0.0)], 6))
    tg = {"TOR": [f"TOR{i}" for i in range(12)]}
    week = {"features": ["out"], "baseline": 1.0, "trees": [[[0, -1, -1], [0.5, 0.0, -1.0], [1, 0, 0], [2, 0, 0], [1, 0, 0]]]}
    out = rating.teammate_inputs(bp, tg, {pid: {"out": pid == 3} for pid in bp}, week)
    m1, u2, u3 = (12 * 18 + 24) / 14, (12 * 15 + 24) / 14, (6 * 10 + 24) / 8
    c10, c_hat = u2 + 0.4 * u3, u2  # his last 10 games are 2-11: forward 3 dressed 4 of them
    assert out[1]["sh_hat"] == pytest.approx((c10 - c_hat) * m1 / (c_hat + m1))


def test_pp_rate_shrinks_to_the_league_and_no_pp_share_reads_zero():
    """ppx = share x (team PP min + 5 x league per game) / (team games + 5); a skater with no counted PP game: ps None, ppx 0."""
    bp = _tm("TOR", [(1, "C", 18.0, 4.0)], 4)
    bp.update(_tm("BOS", [(2, "C", 18.0, 2.0)], 4))
    bp.update(_tm("MTL", [(3, "C", 18.0, 0.0)], 4))
    tg = {t: [f"{t}{i}" for i in range(4)] for t in ("TOR", "BOS", "MTL")}
    out = rating.teammate_inputs(bp, tg)
    league = (16 + 8 + 0) / 12
    assert out[1]["ppx_std"] == pytest.approx(1.0 * (16 + 5 * league) / (4 + 5))
    assert out[3]["ps_std"] is None and out[3]["ppx_std"] == 0.0


def test_teammate_inputs_reach_the_kept_games_forecast(monkeypatch, tmp_path):
    """The kept-games path (he left his last game early) rates him a second time: those forecasts read the inputs too."""
    from test_add_ratings import rate
    seen = []
    ff = rating.forecast_features
    monkeypatch.setattr(rating, "forecast_features", lambda f, sk, toi_boost=None, season=False: (seen.append(dict(f)), ff(f, sk, toi_boost, season))[1])
    rate(monkeypatch, tmp_path, [espn(101, "Auston Matthews", "TOR", "C")], FakeSession(short_last={1: 200}, missed={1: {0}}))  # 3 games, the last cut short
    played = [f for f in seen if f.get("std_gp")]
    assert len(played) > 2 and all(f.get("ps_std") is not None for f in played)


def test_regular_left_out_of_tonights_dfo_lines_is_capped_tonight(monkeypatch, tmp_path):
    """Handoffs 696, 974: a regular with no ESPN status who dressed his team's last game, whom Daily Faceoff's fresh lines
    leave out: tonight's game at most DFO_ABSENT_PLAYED_CAP, later games unchanged; nothing once his game has started or
    when the lines have him."""
    from datetime import datetime, timezone
    monkeypatch.setattr(rating, "utcnow", lambda: datetime(2026, 10, 9, 17, tzinfo=timezone.utc))

    def matthews(start, dfo_out):
        p = dict(espn(101, "Auston Matthews", "TOR", "C"), today_start=start, dfo_out=dfo_out)
        return rate(monkeypatch, tmp_path, [p])["Auston Matthews"]
    out, inl = matthews("2026-10-09T23:00:00Z", True), matthews("2026-10-09T23:00:00Z", None)
    assert out["cr_dress_next"] <= rating.DFO_ABSENT_PLAYED_CAP + 1e-9 < inl["cr_dress_next"]
    assert out["cr_games"] == pytest.approx(inl["cr_games"] - inl["cr_dress_next"] + out["cr_dress_next"], abs=0.02)
    assert matthews("2026-10-09T15:00:00Z", True)["cr_games"] == matthews("2026-10-09T15:00:00Z", None)["cr_games"]


def test_regular_out_of_lines_who_played_last_game_keeps_a_higher_cap(monkeypatch, tmp_path):
    """Handoffs 964, 974 (findings 5484): lines with no named source leaving out a skater with no ESPN status who dressed
    his team's last game: tonight at most DFO_ABSENT_PLAYED_CAP (.35) at every run, morning or midday, whatever the model
    had him at; one who sat the last game keeps DFO_ABSENT_TODAY_CAP (.15)."""
    from datetime import datetime, timezone
    assert (rating.DFO_ABSENT_TODAY_CAP, rating.DFO_ABSENT_PLAYED_CAP) == (0.15, 0.35)

    def matthews(hour, dfo_out=True, fake=None, **kw):
        monkeypatch.setattr(rating, "utcnow", lambda: datetime(2026, 10, 9, hour, tzinfo=timezone.utc))
        p = dict(espn(101, "Auston Matthews", "TOR", "C"), today_start="2026-10-09T23:30:00Z", dfo_out=dfo_out, **kw)
        return rate(monkeypatch, tmp_path, [p], fake=fake)["Auston Matthews"]["cr_dress_next"]
    assert matthews(11, None) > 0.85 and matthews(17, None) > 0.85  # the model's own chance
    for hour in (11, 17):
        assert rating.DFO_ABSENT_TODAY_CAP + 0.05 < matthews(hour) <= rating.DFO_ABSENT_PLAYED_CAP + 1e-9
    monkeypatch.setattr(rating, "SCRATCH_ABSENT_LOGIT", 0.0)  # a scratch left out again has his own shift (818)
    sat = FakeSession(missed={1: {len(PAST) - 1}})
    # sat the last game, left out of a reporter's lines once the day's lines are in (942): the .15 cap
    assert matthews(17, None, sat, dfo_src="Jane Reporter") > rating.DFO_ABSENT_TODAY_CAP + 0.05
    assert matthews(17, fake=sat, dfo_src="Jane Reporter") <= rating.DFO_ABSENT_TODAY_CAP + 1e-9


def test_daily_faceoff_line_change_sets_tonight_and_the_next_games(monkeypatch, tmp_path):
    """Handoffs 850, 854: a Line Change item within 16 hours of tonight's puck. OUT caps tonight at 0.03 (0.05 when
    expected) and his later games at the archive's after-scratch rates; IN lifts tonight to 0.97 and later games to the
    after-draw-in rates. Nothing for an item older than 16 hours before the puck, or once his game has started."""
    from datetime import datetime, timezone
    monkeypatch.setattr(rating, "utcnow", lambda: datetime(2026, 10, 9, 16, tzinfo=timezone.utc))

    def matthews(lc, ts="2026-10-09T15:00:00", start="2026-10-09T23:00:00Z", injury=None):
        news = {"fetched": "2026-10-09T15:30Z", "injuries": {}, "roster-moves": {},
                "line-matches": {"1": {"ts": ts, "lc": lc}} if lc else {}}
        p = dict(espn(101, "Auston Matthews", "TOR", "C"), today_start=start, injury=injury)
        return rate(monkeypatch, tmp_path, [p], dfo_news=news)["Auston Matthews"]
    base, out, exp, inn = matthews(None), matthews("out"), matthews("out_exp"), matthews("in", injury="DAY_TO_DAY")
    assert base["games_left"] >= 2 and base["cr_dress_next"] > 0.5
    assert out["cr_dress_next"] == 0.03 and exp["cr_dress_next"] == 0.05 and out["cr_why"]["line_change"] == "out"
    later = base["cr_games"] - base["cr_dress_next"]
    assert out["cr_games"] - out["cr_dress_next"] < later  # his next games drop to the after-scratch rates
    assert out["cr_games"] - out["cr_dress_next"] <= sum(rating.lc_after("out", 1.0)[:base["games_left"] - 1]) + 0.02  # a regular (890)
    assert inn["cr_dress_next"] == 0.97 and inn["cr_why"]["line_change"] == "in"
    # an item from before the 16 hours, or a game already under way: nothing changes
    assert matthews("out", ts="2026-10-08T23:00:00")["cr_games"] == base["cr_games"]
    started = matthews(None, start="2026-10-09T15:30:00Z")
    assert matthews("out", start="2026-10-09T15:30:00Z")["cr_games"] == started["cr_games"]


def test_next_game_call_rules():
    """Handoffs 850, 854, 856, 858, 859: which Daily Faceoff item calls his next game, and what it does to his games."""
    from datetime import datetime, timezone
    out = {"k": "out", "cap": True, "q": 0.03, "after": rating.LC_AFTER["out"], "ahead": False}
    assert rating.call_games([0.9, 0.9, 0.9, 0.9, 0.9], out) == [0.03, 0.44, 0.52, 0.55, 0.55]
    inn = {"k": "in", "cap": False, "q": 0.97, "after": rating.LC_AFTER["in"], "ahead": False}
    assert rating.call_games([0.2, 0.3, 0.9], inn) == [0.97, 0.71, 0.9]
    assert rating.call_games([0.2, 0.3, 0.3], inn, [1.0, 0.25, 1.0]) == [0.97, 0.71, 0.61]  # past an IR-style game cap
    left = {"k": "left", "cap": True, "q": 0.30, "after": (0.35, None), "ahead": False}
    assert rating.call_games([0.9, 0.9, 0.9, 0.2], left) == [0.3, 0.35, 0.9, 0.2]
    now = datetime(2026, 10, 9, 16, tzinfo=timezone.utc)  # Friday Oct 9, noon ET; the game at 7 PM ET
    call = lambda news, start="2026-10-09T23:00:00Z", day="2026-10-09", last=None: rating.next_game_call(news, 7, start, day, now, last)
    line = lambda ts, lc, d=None: {"line-matches": {"7": {"ts": ts, "lc": lc, **({"day": d} if d else {})}}}
    inj = lambda ts, **f: {"injuries": {"7": {"ts": ts, **f}}}
    assert call(line("2026-10-09T08:00:00", "out"))["q"] == 0.03 and call(line("2026-10-09T08:00:00", "out_exp"))["q"] == 0.05
    assert call(line("2026-10-09T08:00:00", "out"), start="2026-10-10T01:00:00Z") is None  # 17 hours: a day-ahead item names no day
    assert call(line("2026-10-09T08:00:00", "out", "saturday")) is None  # within 16 hours but about another day (858)
    assert call(line("2026-10-08T08:00:00", "in", "friday")) == {**inn, "q": 0.93, "ahead": True}  # a day ahead, day named
    assert call(line("2026-10-08T08:00:00", "out", "friday"))["q"] == 0.10
    assert call(line("2026-10-09T08:00:00", "out"), start="2026-10-09T15:00:00Z") is None  # started
    assert call(line("2026-10-09T08:00:00", "out"), last="2026-10-09T09:00:00Z") is None  # older than his last game
    assert call(line("2026-10-09T08:00:00", None)) is None and call(None) is None
    assert call(inj("2026-10-09T08:00:00", firm=True))["q"] == 0.97
    assert call(inj("2026-10-09T08:00:00", exp_ret=True, day="friday"))["q"] == 0.95
    assert call(inj("2026-10-09T08:00:00", exp_ret=True)) is None  # "expected" needs the day
    assert call(inj("2026-10-08T08:00:00", firm=True, day="friday"))["q"] == 0.93
    assert call(inj("2026-10-08T08:00:00", firm=True, day="thursday")) is None
    assert call(inj("2026-10-08T08:00:00", out_w=True))["q"] == 0.03 and call(inj("2026-10-09T08:00:00", out_w=True))["q"] == 0.05  # within 16 hours: 864
    assert call(inj("2026-10-05T03:00:00", left=True, day="sunday")) == left | {"after": (0.35, None), "ahead": True}
    # hunt 15 round 2 (handoffs 860, 862-864)
    assert call(inj("2026-10-08T08:00:00", soft=True, day="friday"))["q"] == 0.65
    assert call(inj("2026-10-08T08:00:00", soft=True, prac=True, days=["wednesday", "friday"], day="wednesday"))["q"] == 0.80
    assert call(inj("2026-10-08T08:00:00", soft=True)) is None and call(inj("2026-10-09T08:00:00", soft=True, day="friday")) is None
    assert call(inj("2026-10-08T08:00:00", nc=True)) == {"k": "out", "cap": True, "q": 0.05, "after": (0.25, None), "ahead": True}
    assert call(inj("2026-10-08T08:00:00", mp=True))["q"] == 0.35 and call(inj("2026-10-09T08:00:00", mp=True))["q"] == 0.12
    assert call(inj("2026-10-09T08:00:00", eval=True))["q"] == 0.05 and call(inj("2026-10-08T08:00:00", eval=True))["q"] == 0.2
    assert call(inj("2026-10-07T08:00:00", nc=True)) is None  # over 48 hours
    # both: the newer item calls it
    both = {**line("2026-10-09T10:00:00", "in"), **inj("2026-10-09T08:00:00", left=True)}
    assert call(both)["k"] == "in"


def test_day_ahead_and_left_game_news_reach_the_rating(monkeypatch, tmp_path):
    """Handoffs 858-859 end to end: a day-ahead return naming the game's day lifts his next game to 0.93 (or none when it
    names another day); "left the game and did not return" caps it at 0.30 and the one after at 0.35."""
    monkeypatch.setattr(rating, "DTD_NEXT_FLOOR", 0.0)  # the day-to-day floor (985) is tested on its own
    from datetime import datetime, timezone
    monkeypatch.setattr(rating, "utcnow", lambda: datetime(2026, 10, 9, 16, tzinfo=timezone.utc))
    starts = {"2026-10-09": "2026-10-09T23:00:00Z", "2026-10-11": "2026-10-11T23:00:00Z"}  # Friday and Sunday, 7 PM ET

    def matthews(injury="DAY_TO_DAY", **item):
        news = {"fetched": "2026-10-09T15:30Z", "roster-moves": {}, "injuries": {"1": item} if item else {}}
        p = dict(espn(101, "Auston Matthews", "TOR", "C"), injury=injury)
        return rate(monkeypatch, tmp_path, [p], fake=FakeSession(starts=starts), dfo_news=news)["Auston Matthews"]
    base, back = matthews(), matthews(ts="2026-10-08T08:00:00", firm=True, day="friday")
    assert base["cr_dress_next"] < 0.9 and back["cr_dress_next"] == 0.93 and back["cr_why"]["call_ahead"]
    # about Sunday's game, his second: Friday's is capped (handoff 861)
    other = matthews(ts="2026-10-08T08:00:00", firm=True, day="sunday")
    assert other["cr_dress_next"] == 0.05 and other["cr_why"]["line_change"] == "later"
    assert other["cr_games"] >= 0.05 + 0.6 - 1e-9
    healthy = matthews(injury=None)
    left = matthews(injury=None, ts="2026-10-08T03:00:00", left=True)
    assert healthy["cr_dress_next"] > 0.35 and left["cr_dress_next"] == 0.3 and left["cr_why"]["line_change"] == "left"
    assert left["cr_games"] <= healthy["cr_games"] - (healthy["cr_dress_next"] - 0.3) - 0.3  # the game after capped too


def test_left_last_game_at_an_injury_stoppage_is_capped(monkeypatch, tmp_path):
    """Handoff 855: no status, regular minutes, last shift ended at a player-injury stoppage 10+ game minutes before the
    end: 0.45 a game. Not at a stoppage, a stoppage 2 minutes after his shift, or a gap under 10: unchanged; day-to-day
    with 851's 0.30 keeps the lower cap."""
    monkeypatch.setattr(rating, "DTD_QUIET_LOGIT", 0.0)  # handoff 846's no-news shift aside: the caps on their own
    last = game_id("TOR", len(PAST) - 1)

    def matthews(gap=None, stop=None, injury=None):
        shifts = {last: {1: 3600 - int(gap * 60), 2: 3600}} if gap is not None else {}
        fake = FakeSession(shifts=shifts, stops={last: [stop]} if stop is not None else {})
        return rate(monkeypatch, tmp_path, [espn(101, "Auston Matthews", "TOR", "C", injury=injury)], fake=fake)["Auston Matthews"], fake
    (base, _), (hurt, fake) = matthews(), matthews(gap=14, stop=3600 - 14 * 60 + 20)
    assert base["cr_dress_next"] > 0.6
    assert hurt["cr_dress_next"] == pytest.approx(0.45, abs=0.01) and hurt["cr_why"]["hurt_exit"] == 14.0
    assert any(u.endswith("/play-by-play") for u in fake.calls)
    for kw in ({"gap": 14}, {"gap": 14, "stop": 3600 - 12 * 60}, {"gap": 8, "stop": 3600 - 8 * 60}):
        assert matthews(**kw)[0]["cr_dress_next"] == base["cr_dress_next"], kw
    dtd = matthews(gap=14, stop=3600 - 14 * 60, injury="DAY_TO_DAY")[0]
    assert dtd["cr_dress_next"] == pytest.approx(rating.SHIFT_EARLY_CAP, abs=0.01) and "hurt_exit" not in dtd["cr_why"]


def test_day_to_day_next_game_follows_daily_faceoff_news(monkeypatch, tmp_path):
    """Handoff 846: a day-to-day skater with no Daily Faceoff news after dressing his last game: -0.4 on the next game's
    logit; with bare day-to-day news after a missed game: +0.85, past the day-to-day cap; practising news, already
    calibrated, gets no lift (findings 4486)."""
    import math
    from datetime import datetime, timezone
    monkeypatch.setattr(rating, "utcnow", lambda: datetime(2026, 10, 9, 16, tzinfo=timezone.utc))
    monkeypatch.setattr(rating, "DTD_QUIET_LOGIT", 0.0)
    off = rate(monkeypatch, tmp_path, [espn(101, "Auston Matthews", "TOR", "C", injury="DAY_TO_DAY")])["Auston Matthews"]
    monkeypatch.setattr(rating, "DTD_QUIET_LOGIT", -0.4)
    quiet = rate(monkeypatch, tmp_path, [espn(101, "Auston Matthews", "TOR", "C", injury="DAY_TO_DAY")])["Auston Matthews"]
    lo = lambda q: math.log(q / (1 - q))
    assert quiet["cr_why"]["dtd_news_z"] == -0.4 and lo(quiet["cr_dress_next"]) < lo(off["cr_dress_next"]) - 0.3
    news = {"fetched": "2026-10-09T15:30Z", "roster-moves": {},
            "recent": {"1": [{"ts": "2026-10-09T15:00:00", "cat": "inj", "f": ["dtd"]}]},
            "injuries": {"1": {"ts": "2026-10-09T15:00:00", "season": False, "surgery": False, "nf": []}}}
    fake = lambda: FakeSession(missed={1: {len(PAST) - 1}})
    p = lambda: [espn(101, "Auston Matthews", "TOR", "C", injury="DAY_TO_DAY")]
    monkeypatch.setattr(rating, "DTD_NEWS_UP_LOGIT", 0.0)
    flat = rate(monkeypatch, tmp_path, p(), fake=fake(), dfo_news=news)["Auston Matthews"]
    monkeypatch.setattr(rating, "DTD_NEWS_UP_LOGIT", 0.85)
    up = rate(monkeypatch, tmp_path, p(), fake=fake(), dfo_news=news)["Auston Matthews"]
    assert flat["sat_last"] and flat["cr_why"]["week_news"]["shift"] > 0, flat["cr_why"]
    assert up["cr_why"]["dtd_news_z"] == 0.85 and up["cr_dress_next"] > flat["cr_dress_next"]
    prac = {**news, "recent": {"1": [{"ts": "2026-10-09T15:00:00", "cat": "inj", "f": ["full", "dtd"]}]}}
    assert "dtd_news_z" not in rate(monkeypatch, tmp_path, p(), fake=fake(), dfo_news=prac)["Auston Matthews"]["cr_why"]
    assert rating.DTD_NEWS_UP_LOGIT == 0.85 and rating.DTD_QUIET_LOGIT == -0.4
    d = rate(monkeypatch, tmp_path, [espn(101, "Auston Matthews", "TOR", "D", injury="DAY_TO_DAY")])["Auston Matthews"]
    assert "dtd_news_z" not in d["cr_why"]  # defensemen: the quiet cut is for forwards only (handoff 847)


class Opener(FakeSession):  # no game played yet this season: every team's first game is still to come
    def get(self, url, params=None, headers=None, timeout=None):
        exp = (params or {}).get("cayenneExp", "")
        if "seasonId=20262027" in exp and "gameDate" in exp:
            self.calls.append(url)
            return Resp({"data": []})
        return super().get(url, params, headers, timeout)


def test_dfo_absent_cap_needs_a_last_game(monkeypatch, tmp_path):
    """Handoff 710: before his team's first game, a camp lineup without him isn't the row-696 signal (measured on regulars
    who dressed their team's last game), so opening night keeps his chance to play."""
    from datetime import datetime, timezone
    monkeypatch.setattr(rating, "utcnow", lambda: datetime(2026, 10, 9, 16, tzinfo=timezone.utc))

    def matthews(dfo_out):
        p = dict(espn(101, "Auston Matthews", "TOR", "C"), today_start="2026-10-09T23:00:00Z", dfo_out=dfo_out)
        return rate(monkeypatch, tmp_path, [p], fake=Opener())["Auston Matthews"]
    out, inl = matthews(True), matthews(None)
    assert inl["cr_dress_next"] > rating.DFO_ABSENT_TODAY_CAP
    assert out["cr_dress_next"] == inl["cr_dress_next"] and out["cr_games"] == inl["cr_games"]


def test_back_gap_and_fillins_back():
    """Handoffs 712-714: the back/gap walk, and the fill-ins whose same-position regular is 1-3 games back from 5+ missed."""
    tg = list(range(20))
    assert rating.back_gap(tg, set(range(12)) | {18, 19}) == (2, 6, 12)
    assert rating.back_gap(tg, set(range(19))) == (0, 1, 19)
    g = lambda pid, pos, games: [{"id": pid, "team": "TOR", "pos": pos, "game": x} for x in games]
    by_player = {1: g(1, "C", list(range(12)) + [18, 19]),  # the regular: 12 straight, 6 missed, 2 back
                 2: g(2, "L", [0, 5] + list(range(12, 20))),  # filled in: all 6 of the run, 1 of the 10 before
                 3: g(3, "D", [0, 5] + list(range(12, 20))),  # same games, but a defenseman
                 4: g(4, "R", list(range(20))),  # an everyday forward
                 5: g(5, "C", [2, 4, 6, 8, 10, 13, 15, 17, 19])}  # half the run: not 60%
    assert rating.fillins_back(by_player, {"TOR": tg}) == {2}
    by_player[1] = g(1, "C", list(range(12)) + [16, 17, 18, 19])  # four games back: no longer
    assert rating.fillins_back(by_player, {"TOR": tg}) == set()


def test_return_from_absence_rules(monkeypatch, tmp_path):
    """Handoff 712: a forward 1-3 games back from 5+ missed has the Week's pts/game x RETURN_F_FPG_MULT, Season unchanged.
    714: IR-listed but back on full minutes takes IR_RETURN_CAP, not the IR caps. 713: a fill-in gets FILLIN_BACK_LOGIT."""
    from datetime import datetime, timezone
    monkeypatch.setattr(rating, "utcnow", lambda: datetime(2026, 10, 9, 16, tzinfo=timezone.utc))
    run = lambda injury=None: rate(monkeypatch, tmp_path, [espn(101, "Auston Matthews", "TOR", "C", injury=injury)])["Auston Matthews"]
    plain, plain_ir = run(), run("INJURY_RESERVE")
    monkeypatch.setattr(rating, "back_gap", lambda tg, played: (2, 6, 1))
    back, back_ir = run(), run("INJURY_RESERVE")
    assert 0.9 < rating.RETURN_F_FPG_MULT < 1 and back["cr_fpg"] < plain["cr_fpg"]
    assert back["cr_fpg"] == pytest.approx(plain["cr_fpg"] * rating.RETURN_F_FPG_MULT, abs=0.011)
    assert back["cr_season"] == pytest.approx(plain["cr_season"], abs=0.01) or back["cr_season"] == plain["cr_season"]
    assert plain_ir["cr_dress_next"] < rating.IR_RETURN_CAP - 0.2 and back_ir["cr_dress_next"] == pytest.approx(rating.IR_RETURN_CAP, abs=0.01)
    monkeypatch.setattr(rating, "back_gap", lambda tg, played: (0, 0, len(tg)))
    monkeypatch.setattr(rating, "fillins_back", lambda by_player, team_games: {1})
    assert -1 < rating.FILLIN_BACK_LOGIT < 0
    monkeypatch.setattr(rating, "FILLIN_BACK_LOGIT", -3.0)  # an everyday regular at 0.99: a large logit to see the wiring
    monkeypatch.setattr(rating, "REG_NEXT_LOGIT", 0.0)  # handoff 928 lifts a regular shown under 0.9 back up
    assert run()["cr_dress_next"] < plain["cr_dress_next"] - 0.1
    monkeypatch.setattr(rating, "FILLIN_BACK_LOGIT", 0.0)
    assert run()["cr_dress_next"] == pytest.approx(plain["cr_dress_next"])


def test_back_gap_sees_only_games_for_the_team_it_walks(monkeypatch, tmp_path):
    """Handoff 715: a traded player's games for his old team (one may share an id with the new team's schedule, head to
    head) are no games for the new team, so he doesn't read as back from an absence."""
    seen, real, cb_seen, cb_real = [], rating.back_gap, [], rating.comeback_logit
    monkeypatch.setattr(rating, "back_gap", lambda tg, played: seen.append((list(tg), set(played))) or real(tg, played))
    monkeypatch.setattr(rating, "comeback_logit",  # the comeback lift's walk too (handoff 716)
                        lambda tg, played, sl, pid: cb_seen.append((list(tg), set(played))) or cb_real(tg, played, sl, pid))
    rate(monkeypatch, tmp_path, [espn(101, "Auston Matthews", "TOR", "C"), espn(103, "David Pastrnak", "BOS", "RW")],
         fake=FakeSession(moved={1: 2}))
    assert seen and all(played <= set(tg) for tg, played in seen)
    assert cb_seen and all(played <= set(tg) for tg, played in cb_seen)
    # head to head: his old team's game against the new one is on the new team's schedule
    gl = [{"id": 1, "team": "OTT", "pos": "C", "game": x} for x in range(10)] + [{"id": 1, "team": "PIT", "pos": "C", "game": 25}]
    tg = list(range(10)) + list(range(11, 26))  # PIT's games, the first 10 against OTT while he was there
    by_player = {1: gl, 2: [{"id": 2, "team": "PIT", "pos": "L", "game": x} for x in range(11, 26)]}
    assert rating.fillins_back(by_player, {"PIT": tg}) == set()


def test_dressed_any_team_keeps_old_team_games():
    """Handoff 717: games he played for any team inside that team's own last n count toward his current team's last n."""
    g = lambda team, x: {"team": team, "game": x}
    gl = [g("BOS", 200), g("BOS", 201), g("TOR", 102), g("TOR", 103)]
    tgs = {"BOS": [200, 201, 202, 203], "TOR": [100, 101, 102, 103]}
    assert rating.dressed_any_team(gl, tgs["TOR"], tgs, 3) == 1.0 and rating.dressed_any_team(gl, tgs["TOR"], tgs, 10) == 1.0
    assert rating.dressed_any_team(gl[2:], tgs["TOR"], tgs, 3) == pytest.approx(2 / 3)
    assert rating.dressed_any_team(gl, [], tgs, 3) is None


def test_week_dress_logistic_reads_the_fit_convention(monkeypatch, tmp_path):
    """Handoff 717: a skater with games for two teams has his old team's games counted in the Week logistic's dressed3/10."""
    seen, real = [], rating.Model.dress_logit
    monkeypatch.setattr(rating.Model, "dress_logit", lambda self, f: seen.append(dict(f)) or real(self, f))
    rate(monkeypatch, tmp_path, [espn(101, "Auston Matthews", "TOR", "C")], fake=FakeSession(moved={1: 2}))
    assert seen and all(f["dressed3"] == 1.0 and f["dressed10"] == 1.0 for f in seen)


def test_season_dress_logistic_reads_the_fit_convention(monkeypatch, tmp_path):
    """Handoff 718: the Season dress logistic gets the same fit-convention dressed3/10 as the Week's (717)."""
    seen, real = [], rating.season_dress_features
    monkeypatch.setattr(rating, "season_dress_features", lambda *a, **kw: seen.append(dict(a[4])) or real(*a, **kw))
    rate(monkeypatch, tmp_path, [espn(101, "Auston Matthews", "TOR", "C"), espn(103, "David Pastrnak", "BOS", "RW")],
         fake=FakeSession(moved={1: 2}))
    assert seen and all(f["dressed3"] == 1.0 and f["dressed10"] == 1.0 for f in seen)


def test_lines_count_against_the_last_game_in_the_loaded_history(monkeypatch, tmp_path):
    """Handoff 752: overnight the NHL posts last night's stats late, so lines posted after the last game in the history
    the rating loaded are for his next game, though fetch's clock (a game started 4+ hours ago) would drop them. The
    rating re-marks the lines against its own history, and reports finished games of last night not in it (753)."""
    import leads
    monkeypatch.setattr(rating.requests, "Session", lambda: FakeSession())
    monkeypatch.setattr(rating, "INJURY_LOG", tmp_path / "injury_log.jsonl")
    lineups = {"BOS": {"updated": "2026-10-08T15:00:00Z", "players": [["Charlie McAvoy", "d1"]]}}
    def run(relineup):
        players = [espn(104, "Charlie McAvoy", "BOS", "D")]
        leads.mark_lineups(players, lineups, rating.ESPN_TO_NHL, {"BOS": "2026-10-08T23:00:00Z"})  # fetch's clock
        assert players[0]["dfo_out"] is None
        seen, info = [], {}
        hook = (lambda last: (seen.append(last), leads.mark_lineups(players, lineups, rating.ESPN_TO_NHL, last))) if relineup else None
        rating.add_ratings(players, 2027, TODAY, MONDAY, [], relineup=hook, info=info)
        return players[0], seen, info
    kept, seen, info = run(True)
    assert seen and seen[0]["BOS"].startswith(PAST[-1])  # the last game the history holds
    assert kept["sat_last"] and kept["dfo_out"] is False and kept["cr_dress_next"] >= rating.DFO_LINEUP_NEXT
    assert info["stats_missing"] == 0
    dropped, _, _ = run(False)
    assert dropped["cr_dress_next"] < rating.DFO_LINEUP_NEXT


def test_lines_are_judged_by_the_last_games_real_start(monkeypatch, tmp_path):
    """Handoff 755: on a Monday the last loaded game is from last week, outside week_starts, so its real start comes from
    fetch's schedule (starts=); 23:00 UTC is only the fallback, which would take a late game's pregame lines as next-game."""
    monkeypatch.setattr(rating.requests, "Session", lambda: FakeSession())
    monkeypatch.setattr(rating, "INJURY_LOG", tmp_path / "injury_log.jsonl")
    def last(starts):
        seen = []
        rating.add_ratings([espn(104, "Charlie McAvoy", "BOS", "D")], 2027, TODAY, MONDAY, [], relineup=seen.append,
                           starts=starts)
        return seen[0]["BOS"]
    d = last(None)[:10]
    assert last(None) == f"{d}T23:00:00Z"
    assert last({("BOS", d): f"{d}T23:59:00Z"}) == f"{d}T23:59:00Z"


@pytest.mark.usefixtures("whole_goalie_nights")
def test_rested_no1_lift_on_night_two_after_a_backup_start(monkeypatch):
    """Handoff 756: the backup started night 1 of a back-to-back, so the rested no. 1's chance for night 2 gets +0.6 logit
    (team sum kept; re-sized to -0.1 by handoff 832); the later game, a no. 1 start yesterday, a day off between, and a Confirmed backup don't move."""
    monkeypatch.setattr(rating, "UNTAGGED_START_CAP", 1.0)  # the untagged-goalie cap (944) has its own test
    monkeypatch.setattr(rating, "UNTAGGED_ONE_DAY_OFF_CAP", 1.0)
    monkeypatch.setattr(rating, "NIGHT2_CAP", 1.0); monkeypatch.setattr(rating, "NIGHT2_CAP_RESTED", 1.0)  # these rules, before handoff 833's cap
    import math
    lo = lambda v: math.log(v / (1 - v))
    def nights(lift, last, last_day="2026-10-21", **kw):
        monkeypatch.setattr(rating, "B2B_NIGHT2_RESTED_NO1_LOGIT", lift)
        hist = [(f"2026-10-{2 * i + 1:02d}", g) for i, g in enumerate([1, 1, 2, 1, 1, 2, 1, 1, 1])] + [(last_day, last)]
        out = {}
        rating.goalie_starts(rating.Model(), "TOR", [1, 2], {"TOR": hist}, {1: 50, 2: 20}, ["2026-10-22", "2026-10-25"],
                             date(2026, 10, 22), by_date=out, **kw)
        return out
    a, b = nights(0.0, 2), nights(0.6, 2)
    assert lo(b[1]["2026-10-22"]) - lo(a[1]["2026-10-22"]) == pytest.approx(0.6, abs=1e-6)
    assert b[1]["2026-10-22"] + b[2]["2026-10-22"] == pytest.approx(a[1]["2026-10-22"] + a[2]["2026-10-22"])
    assert b[1]["2026-10-25"] == pytest.approx(a[1]["2026-10-25"])
    assert nights(0.6, 1)[1] == pytest.approx(nights(0.0, 1)[1])  # the no. 1 started night 1
    assert nights(0.6, 2, "2026-10-20")[1] == pytest.approx(nights(0.0, 2, "2026-10-20")[1])  # a day off between
    assert nights(0.6, 2, confirmed={"2026-10-22": 2})[2]["2026-10-22"] == 1.0


@pytest.mark.usefixtures("whole_goalie_nights")
def test_no1_cut_after_his_backup_starts_two_straight(monkeypatch):
    """Handoff 832: a rested next game after another goalie started the team's last 2+ games: the no. 1's chance gets
    NO1_AFTER_OTHER_RUN_LOGIT (team sum kept); one backup start, night 2 and the later game don't move."""
    import math
    lo = lambda v: math.log(v / (1 - v))
    k = rating.NO1_AFTER_OTHER_RUN_LOGIT
    assert k < 0
    def nights(cut, tail, last_day="2026-10-21"):
        monkeypatch.setattr(rating, "NO1_AFTER_OTHER_RUN_LOGIT", cut)
        seq = [1, 1, 2, 1, 1, 2, 1, 1, 1] + tail
        hist = [(f"2026-10-{i + 1:02d}", g) for i, g in enumerate(seq[:-1])] + [(last_day, seq[-1])]
        out = {}
        rating.goalie_starts(rating.Model(), "TOR", [1, 2], {"TOR": hist}, {1: 50, 2: 20}, ["2026-10-23", "2026-10-26"],
                             date(2026, 10, 23), by_date=out)
        return out
    a, b = nights(0.0, [2, 2]), nights(k, [2, 2])
    assert lo(b[1]["2026-10-23"]) - lo(a[1]["2026-10-23"]) == pytest.approx(k, abs=1e-6)
    assert b[1]["2026-10-23"] + b[2]["2026-10-23"] == pytest.approx(a[1]["2026-10-23"] + a[2]["2026-10-23"])
    assert b[1]["2026-10-26"] == pytest.approx(a[1]["2026-10-26"])
    assert nights(k, [1, 2])[1] == pytest.approx(nights(0.0, [1, 2])[1])  # one backup start
    assert nights(k, [2, 2], "2026-10-22")[1] == pytest.approx(nights(0.0, [2, 2], "2026-10-22")[1])  # night 2


@pytest.mark.usefixtures("whole_goalie_nights")
def test_night_2_favourite_capped_until_daily_faceoff_says(monkeypatch):
    """Handoff 833: night 2 of a back-to-back, no goalie's reported chance above NIGHT2_CAP (the rest shared by the others'
    odds); a rested game, and a Likely or Confirmed starter, aren't capped."""
    monkeypatch.setattr(rating, "UNTAGGED_START_CAP", 1.0)  # the untagged-goalie cap (944) has its own test
    monkeypatch.setattr(rating, "UNTAGGED_ONE_DAY_OFF_CAP", 1.0)
    cap = rating.NIGHT2_CAP
    assert 0.5 < cap < 1
    def night(c, last_day="2026-10-21", **kw):
        monkeypatch.setattr(rating, "NIGHT2_CAP", c)
        monkeypatch.setattr(rating, "NIGHT2_CAP_RESTED", c)  # the rested no. 1 here; 958's own cap has its own test
        hist = [(f"2026-10-{i + 1:02d}", g) for i, g in enumerate([1] * 18)] + [(last_day, 2)]
        out = {}
        rating.goalie_starts(rating.Model(), "TOR", [1, 2, 3], {"TOR": hist}, {1: 60, 2: 20, 3: 2}, ["2026-10-22"],
                             date(2026, 10, 22), today_p=out, **kw)
        return out
    free = night(1.0)
    assert free[1] > cap  # the no. 1 back after his backup's night 1
    capped = night(cap)
    assert capped[1] == pytest.approx(cap) and sum(capped.values()) == pytest.approx(1.0)
    assert capped[2] / capped[3] == pytest.approx(free[2] / free[3])
    assert night(cap, likely_dfo={"2026-10-22": 1})[1] > cap
    # Daily Faceoff's unconfirmed pick isn't capped either (handoff 910): he keeps 849's lift; the other goalie still is
    assert night(cap, dfo_pick=(1, 1.65))[1] > free[1]
    assert night(cap, dfo_pick=(2, 1.65))[1] == pytest.approx(cap)
    assert night(cap, confirmed={"2026-10-22": 1})[1] == 1.0
    assert night(cap, "2026-10-20")[1] == pytest.approx(night(1.0, "2026-10-20")[1])  # a day off: not night 2


@pytest.mark.usefixtures("whole_goalie_nights")
def test_night_1_starter_rarely_shown_going_again_before_daily_faceoff(monkeypatch):
    """Handoff 958: night 2 of a back-to-back, no Daily Faceoff news: the night-1 starter's logit moves by B2B_NIGHT2_MONTH
    (more in Oct-Nov than later) and his rested partner is capped at NIGHT2_CAP_RESTED, not NIGHT2_CAP; not after a pull,
    and not once Daily Faceoff names a Likely goalie or another pick."""
    monkeypatch.setattr(rating, "UNTAGGED_START_CAP", 1.0)  # 944's cap has its own test
    monkeypatch.setattr(rating, "UNTAGGED_ONE_DAY_OFF_CAP", 1.0)
    month = rating.B2B_NIGHT2_MONTH
    cap_r = rating.NIGHT2_CAP_RESTED
    assert month[11] < month[1] < 0 and rating.NIGHT2_CAP < cap_r < 1
    model = rating.Model()

    def night(day, shift=True, last=None, **kw):
        if not shift:
            monkeypatch.setattr(rating, "B2B_NIGHT2_MONTH", {})
            monkeypatch.setattr(rating, "NIGHT2_CAP_RESTED", rating.NIGHT2_CAP)
        d0 = date.fromisoformat(day)
        hist = [((d0 - timedelta(days=2 * (30 - i))).isoformat(), g) for i, g in enumerate([1, 1, 2] * 10)]
        hist.append(((d0 - timedelta(days=1)).isoformat(), 1))
        out = {}
        rating.goalie_starts(model, "TOR", [1, 2], {"TOR": hist}, {1: 55, 2: 25}, [day], d0, today_p=out,
                             last_start=(1, last) if last else None, **kw)
        monkeypatch.setattr(rating, "B2B_NIGHT2_MONTH", month)
        monkeypatch.setattr(rating, "NIGHT2_CAP_RESTED", cap_r)
        return out
    for day in ("2026-11-20", "2027-01-20"):
        before, after = night(day, shift=False), night(day)
        assert before[1] >= 1 - rating.NIGHT2_CAP - 1e-9  # the old floor: the 0.90 cap on his partner
        assert after[1] < before[1] - 0.03 and after[2] <= cap_r + 1e-9
        assert sum(after.values()) == pytest.approx(sum(before.values()))
    assert night("2026-11-20")[1] < night("2027-01-20")[1]  # Oct-Nov repeats rarer
    pulled = rating.last_start_shift({"ga": 4, "toi": 1800, "wins": 0, "losses": 1, "otl": 0})
    assert night("2026-11-20", last=pulled)[1] > night("2026-11-20")[1]  # a pull leaves the month shift off
    assert night("2026-11-20", likely_dfo={"2026-11-20": 2})[2] > cap_r  # DFO's Likely: neither rule
    assert night("2026-11-20", dfo_pick=(1, 1.65))[1] > night("2026-11-20")[1]  # DFO picks him: no month shift


def test_pulled_starter_cut_less_than_a_full_bad_game(monkeypatch):
    """Handoff 834: a pull (under 45 minutes, 3+ against) gets PULLED_NEXT_LOGIT next game when rested and PULLED_NIGHT2_LOGIT
    on night 2, not BAD_START_LOGIT; a full game with 5+ against keeps BAD_START_LOGIT."""
    rested, n2 = rating.PULLED_NEXT_LOGIT, rating.PULLED_NIGHT2_LOGIT
    assert rating.BAD_START_LOGIT < rested < n2
    pulled = rating.last_start_shift({"ga": 4, "toi": 1800, "wins": 0, "losses": 1, "otl": 0})
    full = rating.last_start_shift({"ga": 5, "toi": 3600, "wins": 0, "losses": 1, "otl": 0})
    assert isinstance(pulled, rating.PulledShift) and not isinstance(full, rating.PulledShift) and tuple(pulled) == tuple(full)
    model = rating.Model()

    def run(shift, last_day, r=rested, n=n2):
        monkeypatch.setattr(rating, "PULLED_NEXT_LOGIT", r)
        monkeypatch.setattr(rating, "PULLED_NIGHT2_LOGIT", n)
        monkeypatch.setattr(rating, "B2B_NIGHT2_MONTH", {})  # 958 skips pulled starters on purpose; it has its own test
        monkeypatch.setattr(rating, "NIGHT2_CAP", 1.0); monkeypatch.setattr(rating, "NIGHT2_CAP_RESTED", 1.0)
        hist = [(f"2026-10-{i + 1:02d}", g) for i, g in enumerate([1, 1, 2, 1, 1, 2, 1, 1, 2, 1, 1])] + [(last_day, 1)]
        out = {}
        rating.goalie_starts(model, "TOR", [1, 2], {"TOR": hist}, {1: 50, 2: 32}, ["2026-10-22", "2026-10-24"],
                             date(2026, 10, 22), by_date=out, last_start=(1, shift))
        return out[1]
    for day in ("2026-10-20", "2026-10-21"):  # rested, then night 2
        assert run(pulled, day)["2026-10-22"] > run(full, day)["2026-10-22"] + 0.02
        assert run(full, day) == pytest.approx(run(full, day, -3.0, -3.0))  # a full game doesn't read the pull constants
    assert run(pulled, "2026-10-20", r=rating.BAD_START_LOGIT)["2026-10-22"] == pytest.approx(run(full, "2026-10-20")["2026-10-22"])
    assert run(pulled, "2026-10-21", n=rating.BAD_START_LOGIT)["2026-10-22"] == pytest.approx(run(full, "2026-10-21")["2026-10-22"])


def _adp_pool(n=24, games=0):
    """n skaters on TOR, ADP 10, 20, ... and Season the reverse of the market, plus a goalie and a hurt 0."""
    ps = [{"id": i, "pos": "C", "team": "TOR", "adp": 10.0 * (i + 1), "cr_season": 10.0 + i, "cr_why": {"season_pts": 20.0 + i}}
          for i in range(n)]
    ps.append({"id": 900, "pos": "G", "team": "TOR", "adp": 5.0, "cr_season": 30.0, "cr_why": {}})
    ps.append({"id": 901, "pos": "D", "team": "TOR", "adp": 15.0, "cr_season": 0.0, "injury": "OUT", "cr_why": {"season_pts": 0.0}})
    return ps, {"TOR": [None] * games}


def test_adp_pull_moves_the_season_toward_the_draft_market():
    """Handoff 757: early on, a skater drafted high with a low Season moves up and a late pick with a high Season moves
    down; Season and season_pts move together; goalies and a hurt 0 stay put."""
    ps, tg = _adp_pool()
    before = {p["id"]: (p["cr_season"], p["cr_why"].get("season_pts")) for p in ps}
    rating.adp_pull(ps, tg)
    top, last = ps[0], ps[23]
    assert top["cr_season"] > before[0][0] and top["cr_why"]["adp_pull"] > 1
    assert last["cr_season"] < before[23][0] and last["cr_why"]["adp_pull"] < 1
    assert top["cr_season"] / top["cr_why"]["season_pts"] == pytest.approx(before[0][0] / before[0][1], abs=0.01)
    assert ps[24]["cr_season"] == 30.0 and "adp_pull" not in ps[24]["cr_why"]
    assert ps[25]["cr_season"] == 0.0


def test_adp_pull_is_off_when_ranks_agree_late_or_adp_is_flat():
    import math
    ps, tg = _adp_pool(games=20)  # team games at ADP_PULL_K: faded out
    rating.adp_pull(ps, tg)
    assert all("adp_pull" not in p["cr_why"] for p in ps)
    ps, tg = _adp_pool()
    ps = ps[:25]  # without the hurt 0, whose Season can't follow his ADP
    for p in ps[:24]:
        p["cr_season"] = 300.0 - p["adp"]  # Season ranks the same as the market
    rating.adp_pull(ps, tg)
    assert all(p["cr_why"].get("adp_pull", 1) == 1 for p in ps[:24])
    ps, tg = _adp_pool()
    for p in ps:
        p["adp"] = 230.0 if p["id"] > 5 else p["adp"]  # ESPN's stored 2025-26 ADP: too few distinct values
    rating.adp_pull(ps, tg)
    assert all("adp_pull" not in p["cr_why"] for p in ps)
    ps, tg = _adp_pool(games=10)  # half faded: the exponent is half the day-one one
    rating.adp_pull(ps, tg)
    q = rating._avg_rank([-p["adp"] for p in ps[:24] + ps[25:]])[0] - rating._avg_rank([p["cr_season"] for p in ps[:24] + ps[25:]])[0]
    assert ps[0]["cr_why"]["adp_pull"] == pytest.approx(math.exp(rating.ADP_PULL_C * 0.5 * q), abs=1e-3)


def test_confirmed_starter_espn_lists_as_free_agent_takes_the_night(monkeypatch, tmp_path):
    """Daily Faceoff confirms a goalie on no NHL roster yet whom ESPN lists as a free agent (Brossoit for ANA, Nov 1): his
    ESPN row plays the team's games and takes the start, the team's goalies sit, and the night still sums to 1 (handoff 819).
    With no way to move his row, the start goes to g_unlisted instead, so G5 can still sum the night."""
    starters = [{"date": "2026-10-09", "games": [{"team": "TOR", "goalie": "Laurent Brossoit", "status": "Confirmed"}]}]

    def goalies():
        return [espn(111, "Joseph Woll", "TOR", "G"), espn(112, "Anthony Stolarz", "TOR", "G"),
                espn(120, "Laurent Brossoit", "FA", "G", games_left=0)]

    def reschedule(p, team):
        p.update(team="TOR", games_left=3)
    info = {}
    ps = rate(monkeypatch, tmp_path, goalies(), starters=starters, reschedule=reschedule, info=info)
    night = lambda p: (p.get("cr_g_nights") or {}).get("2026-10-09", 0.0)
    b = ps["Laurent Brossoit"]
    assert b["team"] == "TOR" and night(b) > 0.95 and b["cr_why"]["tonight"]["starting"], b
    assert night(ps["Joseph Woll"]) < 0.05 and night(ps["Anthony Stolarz"]) < 0.05
    assert not info["g_unlisted"].get("TOR") and b["nhl_id"] is None and not b["cr_matched"] and b["cr"] > 0
    assert b["cr_why"]["dfo_unlisted"] and not ps["Joseph Woll"]["cr_why"].get("dfo_unlisted")
    ps = rate(monkeypatch, tmp_path, goalies()[:2] + [espn(120, "Laurent Brossoit", "TOR", "G")], starters=starters)
    assert night(ps["Laurent Brossoit"]) > 0.95 and night(ps["Joseph Woll"]) < 0.05  # ESPN already lists him on the team
    info = {}
    ps = rate(monkeypatch, tmp_path, goalies(), starters=starters, info=info)
    assert ps["Laurent Brossoit"]["team"] == "FA" and night(ps["Joseph Woll"]) + night(ps["Anthony Stolarz"]) < 0.05
    assert info["g_unlisted"]["TOR"].get("2026-10-09", 0) > 0.95, info


def test_skip_one_and_trip_caps():
    """Handoffs 861 and 865: return news naming the game after next caps the one between and floors the named one; a
    did-not-travel item caps the trip's road games until the first home game."""
    from datetime import datetime, timezone
    now = datetime(2026, 11, 10, 15, tzinfo=timezone.utc)  # Tuesday
    news = {"injuries": {"7": {"ts": "2026-11-10T14:00:00Z", "exp_ret": True, "days": ["thursday"]}}}
    c = rating.next_game_call(news, 7, "2026-11-11T00:00:00Z", "2026-11-10", now, None, "2026-11-12")
    assert c["k"] == "later" and c["cap"] and c["q"] == rating.SKIP_ONE_CAP
    assert rating.call_games([0.4, 0.3, 0.9], c) == [0.05, 0.6, 0.9]
    # the named day is not his second game: nothing
    assert rating.next_game_call(news, 7, "2026-11-11T00:00:00Z", "2026-11-10", now, None, "2026-11-13") is None
    # dressed since the item: nothing
    assert rating.next_game_call(news, 7, "2026-11-11T00:00:00Z", "2026-11-10", now, "2026-11-10T14:30:00Z",
                                 "2026-11-12") is None
    nt = {"injuries": {"7": {"ts": "2026-11-10T14:00:00Z", "nt": True}}}
    dates = ["2026-11-10", "2026-11-12", "2026-11-13", "2026-11-14", "2026-11-15"]
    venue = {"2026-11-10": False, "2026-11-12": False, "2026-11-13": True, "2026-11-14": False}
    assert rating.trip_caps(nt, 7, dates, venue, {"2026-11-10": "2026-11-11T00:00:00Z"}, now) == [0.05, 0.05, None, None, None]
    road = dict.fromkeys(dates, False)
    assert rating.trip_caps(nt, 7, dates, road, {"2026-11-10": "2026-11-11T00:00:00Z"}, now) == [0.05, 0.05, 0.2, None, None]
    # next game at home, an old item, or dressed since: nothing
    assert rating.trip_caps(nt, 7, dates, {**venue, "2026-11-10": True}, {"2026-11-10": "2026-11-11T00:00:00Z"}, now) is None
    assert rating.trip_caps(nt, 7, dates, venue, {"2026-11-10": "2026-11-14T00:00:00Z"}, now) is None
    assert rating.trip_caps(nt, 7, dates, venue, {"2026-11-10": "2026-11-11T00:00:00Z"}, now, "2026-11-10T14:30:00Z") is None


def test_rust_and_general_news():
    """Handoffs 866 and 868: fresh injury news with no firm return takes 10% (20% with illness) off his next game's points;
    a General or Suspension item calls his next game like an injury item."""
    from datetime import datetime, timezone
    now = datetime(2026, 11, 10, 15, tzinfo=timezone.utc)
    start = "2026-11-11T00:00:00Z"
    news = lambda **it: {"injuries": {"7": {"ts": "2026-11-10T12:00:00Z", **it}}}
    assert rating.rust_factor(news(), 7, start, now) == rating.RUST_FPG
    assert rating.rust_factor(news(ill=True), 7, start, now) == rating.RUST_ILL_FPG
    assert rating.rust_factor(news(firm=True), 7, start, now) is None
    assert rating.rust_factor(news(), 7, "2026-11-12T00:00:00Z", now) is None  # 36 hours before the puck
    assert rating.rust_factor(news(), 7, start, now, "2026-11-10T13:00:00Z") is None  # played since
    gen = {"general": {"7": {"ts": "2026-11-10T14:00:00Z", "cat": "Suspension", "out_w": True}}}
    c = rating.next_game_call(gen, 7, start, "2026-11-10", now)
    assert c["k"] == "out" and c["q"] == rating.NEAR_OUT
    # the newer of the injury and General items decides
    both = {**gen, "injuries": {"7": {"ts": "2026-11-10T14:30:00Z", "firm": True}}}
    assert rating.next_game_call(both, 7, start, "2026-11-10", now)["k"] == "return"


def test_rust_reaches_the_rating(monkeypatch, tmp_path):
    """Handoff 866 end to end: the next game's points at 0.9, folded into the Week's points a game (P4 holds)."""
    from datetime import datetime, timezone
    monkeypatch.setattr(rating, "utcnow", lambda: datetime(2026, 10, 9, 16, tzinfo=timezone.utc))
    starts = {"2026-10-09": "2026-10-09T23:00:00Z", "2026-10-11": "2026-10-11T23:00:00Z"}

    monkeypatch.setattr(rating, "SKATER_SCHED_B", 0.0)  # rust alone (917's schedule factor would add to it)
    def matthews(**item):
        news = {"fetched": "2026-10-09T15:30Z", "roster-moves": {}, "injuries": {"1": item} if item else {}}
        p = dict(espn(101, "Auston Matthews", "TOR", "C"), injury="DAY_TO_DAY")
        return rate(monkeypatch, tmp_path, [p], fake=FakeSession(starts=starts), dfo_news=news)["Auston Matthews"]
    base, hurt = matthews(ts="2026-10-07T08:00:00"), matthews(ts="2026-10-09T08:00:00")
    assert "rust" not in base["cr_why"] and hurt["cr_why"]["rust"]["m"] == rating.RUST_FPG
    assert hurt["cr_fpg"] < hurt["cr_why"]["rust"]["fpg"]
    assert hurt["cr"] == pytest.approx(hurt["cr_fpg"] * hurt["cr_games"], abs=0.02)
    want = hurt["cr_why"]["rust"]["fpg"] * (hurt["cr_games"] - 0.1 * hurt["cr_dress_next"])
    assert hurt["cr"] == pytest.approx(want, abs=0.03)


@pytest.mark.usefixtures("whole_goalie_nights")
def test_injured_goalie_with_positive_news_gets_starts(monkeypatch, tmp_path):
    """Handoff 869: an ESPN IR / OUT goalie whose latest Daily Faceoff item (at most 4 days old) is positive gets 0.4 of his
    chance next game and 0.65 later, in place of 0; without such news, or with older news, he stays at 0."""
    monkeypatch.setattr(rating, "UNTAGGED_START_CAP", 1.0)  # the untagged-goalie cap (944) has its own test
    monkeypatch.setattr(rating, "UNTAGGED_ONE_DAY_OFF_CAP", 1.0)
    from datetime import datetime, timezone
    monkeypatch.setattr(rating.requests, "Session", lambda: FakeSession())
    monkeypatch.setattr(rating, "INJURY_LOG", tmp_path / "injury_log.jsonl")
    monkeypatch.setattr(rating, "utcnow", lambda: datetime(TODAY.year, TODAY.month, TODAY.day, 15, tzinfo=timezone.utc))

    def toronto(item=None, injury="INJURY_RESERVE"):
        news = {"fetched": "2099-01-01T00:00Z", "injuries": {"11": item} if item else {}}
        players = [dict(espn(111, "Joseph Woll", "TOR", "G"), injury=injury), espn(112, "Anthony Stolarz", "TOR", "G")]
        rating.add_ratings(players, 2027, TODAY, MONDAY, [], dfo_news=news)
        return {p["name"]: p for p in players}
    base, up = toronto(), toronto({"ts": f"{TODAY}T01:00:00", "gp": True})
    old = toronto({"ts": str(TODAY - timedelta(days=6)) + "T01:00:00", "gp": True})
    plain = toronto({"ts": f"{TODAY}T01:00:00"})
    assert base["Joseph Woll"]["cr_games"] == 0 and old["Joseph Woll"]["cr_games"] == 0 and plain["Joseph Woll"]["cr_games"] == 0
    assert up["Joseph Woll"]["cr_games"] > 0.2 and up["Joseph Woll"]["cr_why"]["g_news_lift"]
    assert up["Anthony Stolarz"]["cr_games"] < base["Anthony Stolarz"]["cr_games"]
    assert toronto({"ts": f"{TODAY}T01:00:00", "gp": True}, injury="SUSPENSION")["Joseph Woll"]["cr_games"] == 0


def test_news_with_no_id_moves_to_the_named_player():
    """Handoff 870: "n:<name>:<team>" items go to the roster player with that name on that team, else the only one so
    named; the newer item wins, recent lists merge, unmatched keys stay."""
    rosters = {"WSH": [(8476999, "Logan Thompson", "G")], "TOR": [(8479361, "Joseph Woll", "G")]}
    index = {"logan thompson": {8476999: ("WSH", "G")}, "joseph woll": {8479361: ("TOR", "G")}}
    news = {"injuries": {"n:logan thompson:WSH": {"ts": "2026-11-20T10:00:00", "out_w": True},
                         "n:joseph woll:BOS": {"ts": "2026-11-20T09:00:00"}, "n:nobody here:BOS": {"ts": "2026-11-20T09:00:00"},
                         "8476999": {"ts": "2026-11-19T10:00:00"}},
            "recent": {"n:logan thompson:WSH": [{"ts": "2026-11-20T10:00:00", "cat": "inj", "f": []}],
                       "8476999": [{"ts": "2026-11-19T10:00:00", "cat": "inj", "f": []}]}, "fetched": "x"}
    out = rating.key_news_by_name(news, index, rosters)
    assert out["injuries"]["8476999"]["out_w"] and "8479361" in out["injuries"] and "n:nobody here:BOS" in out["injuries"]
    assert [r["ts"][:10] for r in out["recent"]["8476999"]] == ["2026-11-19", "2026-11-20"]
    assert "n:logan thompson:WSH" in news["injuries"]  # the input is left as it was


def test_round3_wording_reaches_the_next_game_call():
    """Handoffs 871 and 873 through next_game_call: a negated return caps, looser return wording floors at 0.8."""
    from datetime import datetime, timezone
    import leads
    now, start = datetime(2026, 11, 10, 15, tzinfo=timezone.utc), "2026-11-11T00:00:00Z"
    item = lambda t: {"injuries": {"7": {"ts": "2026-11-10T14:00:00Z", **leads.injury_calls(t)}}}
    neg = rating.next_game_call(item("Smith is not expected to return Tuesday."), 7, start, "2026-11-10", now)
    assert neg["cap"] and neg["q"] <= 0.05
    loose = rating.next_game_call(item("Smith has been cleared to play."), 7, start, "2026-11-10", now)
    assert not loose["cap"] and loose["q"] == rating.RET_LOOSE_FLOOR
    assert rating.call_games([0.4, 0.4, 0.4], loose) == [0.8, 0.8, 0.4]


def test_round3_news_rules():
    """Handoffs 875, 879, 880, 885, 886, 891 through next_game_call."""
    from datetime import datetime, timezone
    import leads
    now, start = datetime(2026, 11, 10, 15, tzinfo=timezone.utc), "2026-11-11T00:00:00Z"  # Tuesday 7 PM ET
    call = lambda t, ts="2026-11-10T14:00:00Z", **kw: rating.next_game_call(
        {"injuries": {"7": {"ts": ts, **leads.injury_calls(t)}}}, 7, start, "2026-11-10", now, None, None, **kw)
    q = call("Smith is questionable for Tuesday.")
    assert q["cap"] and q["q"] == rating.QUESTIONABLE_CAP and q["k"] == "questionable"
    assert call("Smith (illness) missed the morning skate.")["q"] == rating.ILL_SKATE_CAP
    assert call("Smith is a game-time decision.", missed=7)["q"] == 0.8 and not call("Smith is a game-time decision.", missed=7)["cap"]
    assert call("Smith is a game-time decision.", missed=4)["q"] == 0.7 and call("Smith is a game-time decision.") is None
    trav = call("Smith (lower body) is travelling with the team.", missed=2)
    assert trav["k"] == "travel" and rating.call_games([0.1] * 5, trav) == [0.35, 0.45, 0.6, 0.1, 0.1]
    assert call("Smith (lower body) is travelling with the team.") is None  # has not missed a game
    far = call("Smith will return Tuesday.", ts="2026-11-07T23:00:00Z")  # 72 h ahead, names the day
    assert far and far["q"] == rating.FAR_RETURN and not far["cap"]
    assert call("Smith will miss Tuesday's game.", ts="2026-11-07T23:00:00Z")["q"] == rating.FAR_OUT
    mp = "Smith missed practice."
    early = "2026-11-09T20:00:00Z"  # 28 h ahead
    assert [call(mp, ts=early, fpg=f)["q"] for f in (0.9, 1.3, 2.0)] == [0.15, 0.30, 0.45]


def test_round3_absence_rules():
    """Handoffs 876, 882, 887, 888, 890: fresh IR caps, one-game absences with no news since, and the games after a Line
    Change item by how regular he was."""
    from datetime import datetime, timezone
    now = datetime(2026, 11, 12, 15, tzinfo=timezone.utc)
    ir = {"injuries": {"7": {"ts": "2026-11-10T14:00:00", "ir_new": True}}}
    assert rating.ir_new_caps(ir, 7, ["2026-11-12", "2026-11-14", "2026-11-16"], now) == [0.05, 0.05, None]
    assert rating.ir_new_caps(ir, 7, ["2026-11-16"], now) is None
    assert rating.ir_new_caps(ir, 7, ["2026-11-12"], datetime(2026, 11, 15, 15, tzinfo=timezone.utc)) is None
    item = lambda **k: {"injuries": {"7": {"ts": "2026-11-10T15:00:00", **k}}}  # Tuesday 10 AM ET
    played, starts = ["2026-11-08", "2026-11-10"], {"2026-11-10": "2026-11-11T00:00:00Z"}
    assert rating.one_out_kind(item(out_w=True), 7, played, starts) == "hurt"
    assert rating.one_out_kind(item(out_w=True, ill=True), 7, played, starts) == "ill"
    assert rating.one_out_kind(item(pr=True), 7, played, starts) == "personal"
    assert rating.one_out_kind(item(out_w=True), 7, ["2026-11-08"], starts) is None  # no game since the item
    assert rating.one_out_kind(item(firm=True), 7, played, starts) is None
    assert rating.lc_after("out", 0.9)[0] == 0.585 and rating.lc_after("out", 0.1)[0] == 0.36
    assert rating.lc_after("in", 0.1) == (0.646, 0.578, 0.51) and rating.lc_after("in", None) == rating.LC_AFTER["in"]


def test_news_floor_keeps_the_lines_floor(monkeypatch, tmp_path):
    """Nov 9 regression (P9 blocked the 5 PM run): a day-ahead return floor of 0.85 for a player in Daily Faceoff's lines
    who played his last game must not replace the lines' own higher floor."""
    from datetime import datetime, timezone
    import leads
    monkeypatch.setattr(rating, "utcnow", lambda: datetime(2026, 10, 9, 16, tzinfo=timezone.utc))
    def matthews(news_item):
        news = {"fetched": "2026-10-09T15:30Z", "roster-moves": {}, "injuries": {"1": news_item} if news_item else {}}
        p = dict(espn(101, "Auston Matthews", "TOR", "C"), dfo_out=False, today_start="2026-10-09T23:00:00Z")
        return rate(monkeypatch, tmp_path, [p], dfo_news=news)["Auston Matthews"]
    base = matthews(None)
    loose = matthews({"ts": "2026-10-09T15:00:00", **leads.injury_calls("Matthews has been cleared to play.")})
    assert loose["cr_why"]["line_change"] == "likely" and loose["cr_dress_next"] >= rating.DFO_IN_LINES_NEXT - 0.001


def test_new_why_keys_reach_the_page(monkeypatch, tmp_path):
    """Nov 9 regression: why keys set before the details dict was built (no_travel, ir_new, one_out) were lost, so the page
    and check_data's P9 / X4 exemptions never saw them."""
    from datetime import datetime, timezone
    monkeypatch.setattr(rating, "utcnow", lambda: datetime(2026, 10, 9, 16, tzinfo=timezone.utc))

    def matthews(item):
        news = {"fetched": "2026-10-09T15:30Z", "roster-moves": {}, "injuries": {"1": item}}
        p = dict(espn(101, "Auston Matthews", "TOR", "C"), injury="INJURY_RESERVE", today_start="2026-10-09T23:00:00Z")
        return rate(monkeypatch, tmp_path, [p], dfo_news=news)["Auston Matthews"]
    ir = matthews({"ts": "2026-10-09T12:00:00", "ir_new": True})
    assert ir["cr_why"].get("ir_new") and ir["cr_dress_next"] <= rating.IR_NEW_CAP


def test_round3_goalie_news(monkeypatch, tmp_path):
    """Handoffs 874, 878, 883, 884, 894 on a two-goalie team."""
    monkeypatch.setattr(rating, "UNTAGGED_START_CAP", 1.0)  # the untagged-goalie cap (944) has its own test
    monkeypatch.setattr(rating, "UNTAGGED_ONE_DAY_OFF_CAP", 1.0)
    from datetime import datetime, timezone
    monkeypatch.setattr(rating.requests, "Session", lambda: FakeSession())
    monkeypatch.setattr(rating, "INJURY_LOG", tmp_path / "injury_log.jsonl")
    monkeypatch.setattr(rating, "utcnow", lambda: datetime(TODAY.year, TODAY.month, TODAY.day, 15, tzinfo=timezone.utc))
    ts = f"{TODAY}T12:00:00"

    def toronto(news=None, woll=None, flagged=None):
        if flagged is not None:
            monkeypatch.setattr(rating, "recently_flagged", lambda today: flagged)
        players = [dict(espn(111, "Joseph Woll", "TOR", "G"), injury=woll), espn(112, "Anthony Stolarz", "TOR", "G")]
        rating.add_ratings(players, 2027, TODAY, MONDAY, [], dfo_news={"fetched": "2099-01-01T00:00Z", **(news or {})})
        return {p["name"]: p for p in players}
    base = toronto()
    nights = sorted(base["Joseph Woll"]["cr_g_nights"])
    assert len(nights) >= 2
    # 883: day-to-day starts fewer than the flat 0.5 factor gave
    dtd = toronto(woll="DAY_TO_DAY")
    monkeypatch.setattr(rating, "GOALIE_DTD_FACTORS", (0.5,))
    flat = toronto(woll="DAY_TO_DAY")
    monkeypatch.undo()
    monkeypatch.setattr(rating.requests, "Session", lambda: FakeSession())
    monkeypatch.setattr(rating, "INJURY_LOG", tmp_path / "injury_log.jsonl")
    monkeypatch.setattr(rating, "utcnow", lambda: datetime(TODAY.year, TODAY.month, TODAY.day, 15, tzinfo=timezone.utc))
    monkeypatch.setattr(rating, "UNTAGGED_START_CAP", 1.0)
    monkeypatch.setattr(rating, "UNTAGGED_ONE_DAY_OFF_CAP", 1.0)
    monkeypatch.setattr(rating, "INJURY_NOTES", tmp_path / "injury_notes.json")
    assert dtd["Joseph Woll"]["cr_games"] < flat["Joseph Woll"]["cr_games"]
    # 874: Goalie Start news naming the second game's day makes him that game's likely starter
    later = date.fromisoformat(nights[1])
    named = toronto({"goalie-start": {"12": {"ts": ts, "day": rating.WEEKDAYS[later.weekday()]}}})
    assert named["Anthony Stolarz"]["cr_g_nights"][nights[1]] >= 0.97 > base["Anthony Stolarz"]["cr_g_nights"][nights[1]]
    # 878: Stolarz recalled: capped at 0.09 next game, the no. 1 (Woll in the fake) takes most of the rest
    up = toronto({"roster-moves": {"12": {"ts": ts, "up": True, "g": True, "team": "TOR"}}})
    assert up["Anthony Stolarz"]["cr_g_nights"][nights[0]] <= rating.CALLUP_CAPS[0] + 0.001
    # 884: Stolarz cleared by ESPN in the last 7 days, no start since: at least 0.35 next game
    cleared = toronto(flagged={112: str(TODAY - timedelta(days=1))})
    assert cleared["Anthony Stolarz"]["cr_g_nights"][nights[0]] >= rating.CLEARED_G_FLOORS[0] - 0.001


def test_goalie_news_moves():
    """Handoffs 878, 894: which goalie moves count."""
    from datetime import datetime, timezone
    now = datetime(2026, 11, 10, 15, tzinfo=timezone.utc)
    sched, starts = {"TOR": ["2026-11-11", "2026-11-13"]}, {"TOR": [("2026-11-08", 11)]}
    rosters = {"TOR": [(11, "Joseph Woll", "G"), (12, "Anthony Stolarz", "G")]}
    news = lambda **mv: {"roster-moves": {"12": {"ts": "2026-11-10T12:00:00", "g": True, "team": "TOR", **mv}}}
    go = lambda n: rating.goalie_news_moves(n, rosters, sched, starts, date(2026, 11, 10), now, {})
    assert go(news(up=True)) == {"TOR": {"callup": 12}}
    assert go(news(down=True)) == {"TOR": {"down": True}}
    assert go(news(down=True, cond=True)) == {}
    assert go({"roster-moves": {"12": {"ts": "2026-11-05T12:00:00", "g": True, "team": "TOR", "up": True}}}) == {}  # a game since
    assert go({"roster-moves": {"12": {"ts": "2026-11-10T12:00:00", "team": "TOR", "up": True}}}) == {}  # a skater


def test_team_moves_after_injury_news():
    """Handoffs 892, 893: a skater call-up / send-down by his team after his latest injury item and before the puck."""
    from datetime import datetime, timezone
    now, start = datetime(2026, 11, 10, 15, tzinfo=timezone.utc), "2026-11-11T00:00:00Z"
    news = lambda mv, **it: {"injuries": {"7": {"ts": "2026-11-09T15:00:00", **it}}, "roster-moves": mv}
    up = {"9": {"ts": "2026-11-10T12:00:00", "team": "TOR", "up": True}}
    down = {"9": {"ts": "2026-11-09T20:00:00", "team": "TOR", "down": True}}
    assert rating.team_move_after(news(up), 7, "TOR", start, now) == ("up", False, True)
    assert rating.team_move_after(news(down, gtd=True), 7, "TOR", start, now) == ("down", True, False)
    assert rating.team_move_after(news(up), 7, "BOS", start, now) is None  # another team
    assert rating.team_move_after(news({"9": {**up["9"], "g": True}}), 7, "TOR", start, now) is None  # a goalie
    assert rating.team_move_after(news(up, season=True), 7, "TOR", start, now) is None  # long-term news
    assert rating.team_move_after(news({"9": {**down["9"], "ts": "2026-11-09T10:00:00"}}), 7, "TOR", start, now) is None  # before the item
    assert rating.team_move_after(news(down, surgery=True), 7, "TOR", start, now) is None  # surgery
    assert rating.team_move_after(news(down, tl=90.0), 7, "TOR", start, now) is None  # a timeline
    old = {"injuries": {"7": {"ts": "2026-11-03T15:00:00"}}, "roster-moves": down}
    assert rating.team_move_after(old, 7, "TOR", start, now) is None  # item over 7 days before the puck (Duchene, Nov 9)


def test_send_down_needs_him_not_left_out_of_fresh_lines():
    """Findings 568: a send-down floor (893) never lifts a skater Daily Faceoff's fresh lines leave out (Faber Nov 10, van
    Riemsdyk Nov 14: IR, out of the lines, 0.9 shown, sat); a call-up still reads, and unknown lines change nothing."""
    from datetime import datetime, timezone
    now, start = datetime(2026, 11, 10, 15, tzinfo=timezone.utc), "2026-11-11T00:00:00Z"
    news = lambda mv, **it: {"injuries": {"7": {"ts": "2026-11-09T15:00:00", **it}}, "roster-moves": mv}
    up = {"9": {"ts": "2026-11-10T12:00:00", "team": "TOR", "up": True}}
    down = {"9": {"ts": "2026-11-09T20:00:00", "team": "TOR", "down": True}}
    assert rating.team_move_after(news(down, gtd=True), 7, "TOR", start, now, True) is None
    assert rating.team_move_after(news(down, gtd=True), 7, "TOR", start, now, False) == ("down", True, False)
    assert rating.team_move_after(news(down, gtd=True), 7, "TOR", start, now, None) == ("down", True, False)
    assert rating.team_move_after(news(up), 7, "TOR", start, now, True) == ("up", False, True)


def test_first_game_back_scores_less(monkeypatch, tmp_path):
    """Handoff 889: back from a missed game, his next game at 0.93 of his points (0.87 after illness), folded into the
    Week's points a game; P4 holds."""
    from datetime import datetime, timezone
    monkeypatch.setattr(rating, "utcnow", lambda: datetime(2026, 10, 9, 16, tzinfo=timezone.utc))
    fake = lambda: FakeSession(missed={1: {len(PAST) - 1}})
    sat = rate(monkeypatch, tmp_path, [espn(101, "Auston Matthews", "TOR", "C")], fake=fake())["Auston Matthews"]
    assert sat["sat_last"] and sat["cr_why"]["rust"] == {"m": rating.BACK_FPG, "fpg": sat["cr_why"]["rust"]["fpg"], "back": True}
    assert sat["cr"] == pytest.approx(sat["cr_fpg"] * sat["cr_games"], abs=0.02)
    played = rate(monkeypatch, tmp_path, [espn(101, "Auston Matthews", "TOR", "C")])["Auston Matthews"]
    assert "rust" not in played["cr_why"]


def test_day_to_day_by_news_age_and_flag_age(monkeypatch, tmp_path):
    """Handoff 881 (joint with 846, findings 4488): bare day-to-day news under 16 / 48 / 72 h before his next puck caps that
    game at 0.05 / 0.15 / 0.3 and skips the 846 lift; ESPN's day-to-day flag 2+ days old after a missed game floors it 0.65."""
    monkeypatch.setattr(rating, "DTD_NEXT_FLOOR", 0.0)  # the day-to-day floor (985) is tested on its own
    import json
    from datetime import date, datetime, timezone
    assert rating.DTD_AGE_CAPS == ((16, 0.05), (48, 0.15), (72, 0.3)) and rating.DTD_OLD_FLAG_FLOOR == 0.65
    news = {"injuries": {"7": {"ts": "2026-11-09T20:00:00"}}}
    assert rating.dtd_item_hours(news, 7, "2026-11-10T00:00:00Z", "2026-11-08T00:00:00Z") == 4
    assert rating.dtd_item_hours(news, 7, "2026-11-10T00:00:00Z", "2026-11-09T23:00:00Z") is None  # older than his last game
    assert rating.dtd_item_hours(news, 7, "2026-11-09T19:00:00Z", None) is None  # after the puck
    log = tmp_path / "injury_log.jsonl"
    rows = [(d, s) for d, s in (("2026-11-06", "OUT"), ("2026-11-07", "DAY_TO_DAY"), ("2026-11-08", "DAY_TO_DAY"),
                                ("2026-11-09", "DAY_TO_DAY"))]
    log.write_text("".join(json.dumps({"date": d, "espn_id": 5, "status": "OUT", "first": s}) + "\n" for d, s in rows)
                   + json.dumps({"date": "2026-11-08", "espn_id": 6, "status": "DAY_TO_DAY", "first": "DAY_TO_DAY"}) + "\n"
                   + json.dumps({"date": "2026-11-09", "espn_id": 8, "status": "DAY_TO_DAY"}) + "\n")  # before "first"
    monkeypatch.setattr(rating, "INJURY_LOG", log)
    assert rating.dtd_flag_days(date(2026, 11, 10)) == {5: 3, 6: 0}  # the day's first run counts, not its last (848)
    # a later run the same day keeps the first run's status
    rating.write_injury_log([{"date": "2026-11-09", "espn_id": 5, "status": "SUSPENSION"}, {"date": "2026-11-09", "espn_id": 9,
                             "status": "OUT"}], date(2026, 11, 9))
    rows9 = [json.loads(x) for x in log.read_text().splitlines() if '"2026-11-09"' in x]
    assert {(r["espn_id"], r["status"], r["first"]) for r in rows9} == {(5, "SUSPENSION", "DAY_TO_DAY"), (9, "OUT", "OUT")}
    monkeypatch.setattr(rating, "utcnow", lambda: datetime(2026, 10, 9, 16, tzinfo=timezone.utc))
    news = {"fetched": "2026-10-09T15:30Z", "roster-moves": {},
            "recent": {"1": [{"ts": "2026-10-09T15:00:00", "cat": "inj", "f": ["dtd"]}]},
            "injuries": {"1": {"ts": "2026-10-09T15:00:00", "season": False, "surgery": False, "nf": []}}}
    fake = lambda: FakeSession(missed={1: {len(PAST) - 1}})
    p = lambda: [espn(101, "Auston Matthews", "TOR", "C", injury="DAY_TO_DAY")]
    for h, cap in ((10, 0.05), (30, 0.15), (60, 0.3)):
        monkeypatch.setattr(rating, "dtd_item_hours", lambda *a, h=h: h)
        r = rate(monkeypatch, tmp_path, p(), fake=fake(), dfo_news=news)["Auston Matthews"]
        assert r["cr_dress_next"] <= cap and r["cr_why"]["dtd_age"] == {"h": h, "cap": cap} and "dtd_news_z" not in r["cr_why"]
    monkeypatch.setattr(rating, "dtd_item_hours", lambda *a: 80)
    old = rate(monkeypatch, tmp_path, p(), fake=fake(), dfo_news=news)["Auston Matthews"]
    assert old["cr_why"]["dtd_news_z"] == 0.85 and "dtd_age" not in old["cr_why"]
    monkeypatch.setattr(rating, "dtd_item_hours", lambda *a: None)
    monkeypatch.setattr(rating, "dtd_flag_days", lambda today: {101: 2})
    sat = rate(monkeypatch, tmp_path, p(), fake=fake())["Auston Matthews"]
    assert sat["sat_last"] and sat["cr_dress_next"] >= 0.65 and sat["cr_why"]["dtd_age"] == {"days": 2, "floor": 0.65}
    monkeypatch.setattr(rating, "DTD_NEXT_LOGIT", -3.0)  # the lineup step's pull keeps the floor (McCarron 0.5, Nov 9)
    assert rate(monkeypatch, tmp_path, p(), fake=fake())["Auston Matthews"]["cr_dress_next"] >= 0.65
    monkeypatch.setattr(rating, "dtd_flag_days", lambda today: {101: 1})
    assert "dtd_age" not in rate(monkeypatch, tmp_path, p(), fake=fake())["Auston Matthews"]["cr_why"]
    # a flag that aged only over days his team didn't play (a long break) gets no floor (handoff 992)
    assert rating.dtd_team_played({"2026-12-22", "2026-12-20"}, date(2026, 12, 26), 2) is False
    assert rating.dtd_team_played({"2026-12-22"}, date(2026, 12, 26), 4) is True  # tagged by the 22nd: sat that game
    assert rating.dtd_team_played(None, date(2026, 12, 26), 2) is False
    monkeypatch.setattr(rating, "dtd_flag_days", lambda today: {101: 2})
    monkeypatch.setattr(rating, "DTD_NEXT_LOGIT", 0.0)
    monkeypatch.setattr(rating, "dtd_team_played", lambda *a: False)
    idle = rate(monkeypatch, tmp_path, p(), fake=fake())["Auston Matthews"]
    assert "dtd_age" not in idle["cr_why"] and idle["cr_dress_next"] < 0.65


def test_goalie_week_fixes(monkeypatch, tmp_path):
    """Handoffs 895-897 (findings 4750): goalie Week points a start x 0.8 beside skaters (Week = pts/start x starts still);
    an ESPN OUT / IR goalie with no news keeps a small start chance (OUT 0.08 / 0.12, IR 0.01 / 0.04); listed goalies'
    unconfirmed nights leave 2-4% for a goalie not on the list, confirmed nights stay whole."""
    monkeypatch.setattr(rating, "UNTAGGED_START_CAP", 1.0)  # the untagged-goalie cap (944) has its own test
    monkeypatch.setattr(rating, "UNTAGGED_ONE_DAY_OFF_CAP", 1.0)
    assert rating.GOALIE_WEEK_SCALE == 0.8 and rating.UNLISTED_RESERVE == (0.98, 0.98, 0.97, 0.96)
    assert rating.GOALIE_NO_NEWS_FACTORS == {"OUT": (0.08, 0.12), "INJURY_RESERVE": (0.01, 0.04)}
    g = lambda **kw: [espn(111, "Joseph Woll", "TOR", "G", **kw), espn(112, "Anthony Stolarz", "TOR", "G")]
    full = rate(monkeypatch, tmp_path, g())
    w = full["Joseph Woll"]
    assert w["cr_why"]["week_scale"] == 0.8 and w["cr"] == pytest.approx(w["cr_fpg"] * w["cr_games"], abs=0.02)
    monkeypatch.setattr(rating, "GOALIE_WEEK_SCALE", 1.0)
    w1 = rate(monkeypatch, tmp_path, g())["Joseph Woll"]
    assert w["cr_fpg"] == pytest.approx(0.8 * w1["cr_fpg"], abs=0.02) and w["cr_games"] == w1["cr_games"]
    for status, (nxt, later) in rating.GOALIE_NO_NEWS_FACTORS.items():
        hurt = rate(monkeypatch, tmp_path, g(injury=status))
        assert 0 < hurt["Joseph Woll"]["cr_games"] < 3 * later + 0.02, status
    # the reserve: four unconfirmed nights sum to 0.98 + 0.98 + 0.97 + 0.96, a confirmed one to 1
    model = rating.Model()
    hist = [(f"2026-10-{d:02d}", 1 if i % 4 else 2) for i, d in enumerate(range(1, 21, 2))]
    dates = ["2026-10-22", "2026-10-23", "2026-10-24", "2026-10-26"]
    out = rating.goalie_starts(model, "TOR", [1, 2], {"TOR": hist}, {1: 50, 2: 32}, dates, date(2026, 10, 22))
    assert sum(out.values()) == pytest.approx(0.98 + 0.98 + 0.97 + 0.96, abs=1e-6)
    conf = rating.goalie_starts(model, "TOR", [1, 2], {"TOR": hist}, {1: 50, 2: 32}, dates, date(2026, 10, 22), {"2026-10-22": 1})
    assert sum(conf.values()) == pytest.approx(1 + 0.98 + 0.97 + 0.96, abs=1e-6)


@pytest.mark.usefixtures("whole_goalie_nights")
def test_unconfirmed_projected_starter_gets_better_odds_tonight(monkeypatch, tmp_path):
    """Handoff 849: Daily Faceoff's plain projected starter (not Confirmed or Likely) multiplies his start odds tonight by
    1.65 at 8 h or more before the puck and 3.32 under 8 h; later games and the team's total stay put."""
    monkeypatch.setattr(rating, "UNTAGGED_START_CAP", 1.0)  # the untagged-goalie caps (944, 945) have their own test
    monkeypatch.setattr(rating, "UNTAGGED_ONE_DAY_OFF_CAP", 1.0)
    from datetime import datetime, timezone
    starts = {"2026-10-09": "2026-10-09T23:00:00Z", "2026-10-11": "2026-10-11T23:00:00Z"}

    monkeypatch.setattr(rating, "DFO_LEADER_BACK_LOGIT", 0.0)  # Woll ties for the lead after Stolarz's start (handoff 925)
    monkeypatch.setattr(rating, "DFO_CHANGE_PICK_UNTIL", 0)  # 8 AM-noon change picks (handoff 977) have their own test

    def go(status, hour):
        monkeypatch.setattr(rating.requests, "Session", lambda: FakeSession(starts=starts))
        monkeypatch.setattr(rating, "INJURY_LOG", tmp_path / f"log_{status}_{hour}.jsonl")
        monkeypatch.setattr(rating, "utcnow", lambda: datetime(2026, 10, 9, hour, tzinfo=timezone.utc))
        players = [espn(111, "Joseph Woll", "TOR", "G"), espn(112, "Anthony Stolarz", "TOR", "G")]
        games = [{"team": "TOR", "goalie": "Joseph Woll", "status": status}] if status else []
        rating.add_ratings(players, 2027, TODAY, MONDAY, [{"date": "2026-10-09", "games": games}])
        return {p["name"]: p["cr_why"] for p in players}

    base, early, late = go(None, 12), go("Unconfirmed", 12), go("Unconfirmed", 18)
    odds = lambda q: q / (1 - q)
    w0, w1, w2 = (r["Joseph Woll"]["p_today"] for r in (base, early, late))
    assert 0 < w0 < 1
    assert odds(w1) / odds(w0) == pytest.approx(1.65, rel=0.03)  # 11 h before the 7 PM ET puck
    assert odds(w2) / odds(w0) == pytest.approx(3.32, rel=0.03)  # 5 h before
    assert early["Joseph Woll"]["tonight"] == {"starting": True, "status": "Unconfirmed", "odds": 1.65}
    assert early["Anthony Stolarz"]["tonight"]["odds"] == 1.65 and not early["Anthony Stolarz"]["tonight"]["starting"]
    for r in (early, late):  # the team's night still sums to one start; Sunday's game is left alone
        assert r["Joseph Woll"]["p_today"] + r["Anthony Stolarz"]["p_today"] == pytest.approx(1, abs=0.01)
        assert r["Joseph Woll"]["exp_starts"] - r["Joseph Woll"]["p_today"] == \
            pytest.approx(base["Joseph Woll"]["exp_starts"] - w0, abs=0.02)  # both rounded
    after = go("Unconfirmed", 23)  # the puck has dropped: nothing changes
    assert "odds" not in after["Joseph Woll"]["tonight"]


@pytest.mark.parametrize("status", ["OUT", "INJURY_RESERVE"])
def test_out_or_ir_in_daily_faceoff_lines_floors_next_game(monkeypatch, tmp_path, status):
    """Handoffs 816, 911: an ESPN OUT / IR skater who sat his last game but is in Daily Faceoff's fresh lines gets at least
    0.8 next game with practising / return news this week, else 0.4; not when ESPN's note has long wording; later games kept."""
    from datetime import datetime, timezone
    monkeypatch.setattr(rating, "utcnow", lambda: datetime(2026, 10, 9, 16, tzinfo=timezone.utc))
    fake = lambda: FakeSession(missed={1: {len(PAST) - 1}})
    base_news = {"fetched": "2026-10-09T15:30Z", "roster-moves": {}, "injuries": {}}
    prac = {**base_news, "recent": {"1": [{"ts": "2026-10-09T15:00:00", "cat": "inj", "f": ["full"]}]}}

    def matthews(dfo_out=False, news=base_news, injuries=None, src="Last Game (Oct 8)", start="2026-10-09T23:00:00Z"):
        p = dict(espn(101, "Auston Matthews", "TOR", "C", injury=status), dfo_out=dfo_out, dfo_src=src,
                 **({"today_start": start} if start else {}))
        return rate(monkeypatch, tmp_path, [p], fake=fake(), dfo_news=news, injuries=injuries)["Auston Matthews"]
    off = matthews(dfo_out=None)
    assert off["sat_last"] and off["cr_dress_next"] < 0.4 and "ir_lines" not in off["cr_why"]
    lines = matthews()
    assert lines["cr_dress_next"] == pytest.approx(rating.OUT_IR_IN_LINES_NEXT[1], abs=0.005)
    assert lines["cr_why"]["ir_lines"] == {"floor": 0.4, "news": False}
    practising = matthews(news=prac)
    assert practising["cr_dress_next"] >= rating.OUT_IR_IN_LINES_NEXT[0] - 0.005 and practising["cr_why"]["ir_lines"]["news"]
    assert lines["cr_games"] - lines["cr_dress_next"] == pytest.approx(off["cr_games"] - off["cr_dress_next"], abs=0.03)
    timeline = {**base_news, "recent": {"1": [{"ts": "2026-10-09T15:00:00", "cat": "inj", "f": ["limited"], "tl": 21.0}]}}
    tl = matthews(news=timeline)  # practising, but out 3 weeks: the lower floor, not 0.8
    assert tl["cr_dress_next"] >= 0.4 - 0.005 and tl["cr_why"].get("ir_lines", {}).get("floor") != 0.8
    assert tl["cr_dress_next"] < rating.OUT_IR_IN_LINES_NEXT[0] - 0.05
    surgery = [{"athlete_id": 101, "short": "Matthews will undergo surgery.", "long": "", "date": "2026-10-08T12:00Z"}]
    assert "ir_lines" not in matthews(injuries=surgery)["cr_why"]
    rating.INJURY_NOTES.unlink(missing_ok=True)  # the surgery note was stored and would fill in for a feed with none
    # handoff 946: a reporter's lines for a game today raise the no-news floor to 0.7; not for a later game
    rep = matthews(src="Jane Reporter")
    assert rep["cr_dress_next"] == pytest.approx(rating.OUT_IR_IN_REPORTER_LINES_TODAY, abs=0.005)
    assert rep["cr_why"]["ir_lines"] == {"floor": 0.7, "news": False}
    assert rep["cr"] == pytest.approx(rep["cr_fpg"] * rep["cr_games"], abs=0.02)
    assert matthews(src="DFO Projections")["cr_dress_next"] == pytest.approx(0.7, abs=0.005)
    assert matthews(src="Jane Reporter", news=prac)["cr_dress_next"] >= rating.OUT_IR_IN_LINES_NEXT[0] - 0.005  # news tier kept
    assert matthews(src="Jane Reporter", start=None)["cr_dress_next"] < 0.7 - 0.05  # no game today
    called = matthews(src="Jane Reporter", news={**base_news, "line-matches": {"1": {"ts": "2026-10-09T15:00:00", "lc": "out"}}})
    assert called["cr_why"].get("line_change") == "out" and called["cr_dress_next"] < 0.2
    assert "ir_lines" not in called["cr_why"]  # Daily Faceoff's out call wins, and the details don't claim the floor
    # handoff 947: practice lines the day before his next game, his team idle today, get the same floor
    monkeypatch.setattr(rating, "utcnow", lambda: datetime(2026, 10, 10, 21, tzinfo=timezone.utc))

    def day_before(src):
        p = dict(espn(101, "Auston Matthews", "TOR", "C", injury=status, games_left=1), dfo_out=False, dfo_src=src)
        monkeypatch.setattr(rating.requests, "Session", lambda: fake())
        rating.add_ratings([p], 2027, date(2026, 10, 10), MONDAY, [], dfo_news={**base_news, "fetched": "2026-10-10T20:30Z"})
        return p
    rep = day_before("Jane Reporter")
    assert rep["cr_dress_next"] == pytest.approx(rating.OUT_IR_IN_REPORTER_LINES_TODAY, abs=0.005)
    assert rep["cr_why"]["ir_lines"] == {"floor": 0.7, "news": False}
    copy = rating.OUT_TOMORROW_CAP if status == "OUT" else rating.OUT_IR_IN_LINES_NEXT[1]  # a copy keeps 933 / 816
    assert day_before("Last Game (Oct 9)")["cr_dress_next"] == pytest.approx(copy, abs=0.005)


def test_day_to_day_in_lines_floor_and_scratch_left_out(monkeypatch, tmp_path):
    """Handoffs 815, 818 (912): a day-to-day skater who sat his last game but is in Daily Faceoff's fresh lines gets at least
    DTD_IN_LINES_NEXT next game, even over fresh day-to-day news; an untagged scratch left out of the fresh lines again gets
    SCRATCH_ABSENT_LOGIT on his next game only."""
    from datetime import datetime, timezone
    monkeypatch.setattr(rating, "utcnow", lambda: datetime(2026, 10, 9, 16, tzinfo=timezone.utc))
    fake = lambda: FakeSession(missed={1: {len(PAST) - 1}})
    fresh = {"fetched": "2026-10-09T15:30Z", "roster-moves": {},
             "recent": {"1": [{"ts": "2026-10-09T12:00:00", "cat": "inj", "f": ["dtd"]}]}}

    def matthews(injury=None, dfo_out=None, news=None):
        p = dict(espn(101, "Auston Matthews", "TOR", "C", injury=injury), dfo_out=dfo_out, today_start="2026-10-09T23:00:00Z")
        return rate(monkeypatch, tmp_path, [p], fake=fake(), dfo_news=news)["Auston Matthews"]
    off = matthews("DAY_TO_DAY")
    assert off["sat_last"] and off["cr_dress_next"] < rating.DTD_IN_LINES_NEXT and "dtd_lines" not in off["cr_why"]
    on = matthews("DAY_TO_DAY", dfo_out=False, news=fresh)
    assert on["cr_dress_next"] >= rating.DTD_IN_LINES_NEXT - 0.005 and on["cr_why"]["dtd_lines"] == rating.DTD_IN_LINES_NEXT
    assert "cap" not in (on["cr_why"].get("dtd_age") or {})
    lo = lambda q: math.log(q / (1 - q))
    plain, absent = matthews(), matthews(dfo_out=True)
    assert absent["cr_why"].get("scratch_absent") and "scratch_absent" not in plain["cr_why"]
    assert lo(absent["cr_dress_next"]) == pytest.approx(lo(plain["cr_dress_next"]) + rating.SCRATCH_ABSENT_LOGIT, abs=0.15)
    later = lambda r: r["cr_games"] - r["cr_dress_next"]
    assert later(absent) == pytest.approx(later(plain), abs=0.03)


def test_idle_cap_keeps_the_lines_floor(monkeypatch, tmp_path):
    """Handoffs 817, 913: a skater idle long enough for the idle cap (0.5), who sat his last game but is in Daily Faceoff's
    fresh lines, still gets DFO_LINEUP_NEXT next game (Korchinski 0.20, Clifton 0.50 published; both played)."""
    monkeypatch.setattr(rating, "IDLE_DAYS", 0)  # McAvoy's last game (Oct 5) counts as idle: cap 0.5
    monkeypatch.setattr(rating, "RETURN_NEXT_MIN", 1.01)  # no later-games floor (857), which would lift the caps itself
    def mcavoy(dfo):
        return rate(monkeypatch, tmp_path, [dict(espn(104, "Charlie McAvoy", "BOS", "D"), dfo_out=dfo)])["Charlie McAvoy"]
    idle = mcavoy(None)
    assert idle["sat_last"] and idle["cr_dress_next"] <= rating.IDLE_DRESS[0][1] + 0.001
    assert mcavoy(False)["cr_dress_next"] >= rating.DFO_LINEUP_NEXT - 0.001


def test_tonights_line_scales_skater_points(monkeypatch, tmp_path):
    """Handoff 914: a skater's game tonight counts 1 + B x (win chance - 0.5) of his points a game, folded into
    the week's points a game (P4 keeps); later games, games left and the Season's own rate unchanged."""
    from datetime import datetime, timezone
    monkeypatch.setattr(rating, "utcnow", lambda: datetime(2026, 10, 9, 16, tzinfo=timezone.utc))
    monkeypatch.setattr(rating, "team_strength", lambda s, season: {})
    def run(odds):
        players = [dict(espn(101, "Auston Matthews", "TOR", "C"), today_start="2026-10-09T23:00:00Z"),
                   dict(espn(104, "Charlie McAvoy", "BOS", "D"), today_start="2026-10-09T23:00:00Z")]
        return rate(monkeypatch, tmp_path, players, odds=odds)
    none, fav = run(None), run({"games": [odds_game("TOR", "BOS", -250, 210)]})
    tor, bos = fav["Auston Matthews"], fav["Charlie McAvoy"]
    assert "line" not in none["Auston Matthews"]["cr_why"]
    w = tor["cr_why"]["line"]
    assert w["win_prob"] > 0.65 and w["m"] == pytest.approx(1 + rating.skater_line_b("C", none["Auston Matthews"]["cr_fpg"]) * (w["win_prob"] - 0.5), abs=0.003)
    wd = bos["cr_why"]["line"]  # a defenseman barely follows the line (handoff 916)
    assert wd["m"] == pytest.approx(1 + rating.SKATER_LINE_B_REST * (wd["win_prob"] - 0.5), abs=0.003)
    assert tor["cr"] > none["Auston Matthews"]["cr"] and bos["cr"] < none["Charlie McAvoy"]["cr"]
    assert tor["cr_games"] == none["Auston Matthews"]["cr_games"]
    base = none["Auston Matthews"]
    want = base["cr_fpg"] * (base["cr_games"] + (w["m"] - 1) * base["cr_dress_next"])
    assert tor["cr"] == pytest.approx(want, abs=0.03)
    assert tor["cr"] == pytest.approx(tor["cr_fpg"] * tor["cr_games"], abs=0.02)  # P4
    assert tor["cr_season"] == base["cr_season"]


def test_line_weight_by_role():
    """Handoff 916: scoring forwards follow tonight's betting line; other forwards and defensemen barely."""
    top = rating.SKATER_LINE_TOP_FPG
    assert rating.skater_line_b("C", top) == rating.SKATER_LINE_B_TOP > 0.3
    assert rating.skater_line_b("LW", top - 0.01) == rating.skater_line_b("D", top + 1) == rating.SKATER_LINE_B_REST < 0.1
    assert rating.skater_line_b("D", top - 0.01) == 0  # depth defensemen don't follow it (handoff 921)


def test_scoring_forward_later_games_follow_team_strength(monkeypatch, tmp_path):
    """Handoff 917: a scoring forward's games with no line yet follow team strength and home ice (x 1 + 0.3 x (win chance
    - 0.5)); a defenseman's don't. P4 keeps, and the Season's own rate is unchanged."""
    from datetime import datetime, timezone
    monkeypatch.setattr(rating, "utcnow", lambda: datetime(2026, 10, 9, 16, tzinfo=timezone.utc))
    monkeypatch.setattr(rating, "SKATER_LINE_TOP_FPG", 0.0)  # every forward counts as a scoring forward here

    def run(strength):
        monkeypatch.setattr(rating, "team_strength", lambda s, season: strength)
        players = [espn(101, "Auston Matthews", "TOR", "C"), espn(104, "Charlie McAvoy", "BOS", "D")]
        return rate(monkeypatch, tmp_path, players)
    flat, strong = run({}), run({"TOR": 1.5, "BOS": 0.0})
    sk, base = strong["Auston Matthews"], flat["Auston Matthews"]
    assert "sched_sk" not in base["cr_why"] and sk["cr_why"]["sched_sk"] > 0
    assert sk["cr"] > base["cr"] and sk["cr_games"] == base["cr_games"] and sk["cr_season"] == base["cr_season"]
    assert sk["cr"] == pytest.approx(sk["cr_fpg"] * sk["cr_games"], abs=0.02)  # P4
    assert sk["cr_why"]["sched_sk"] <= rating.SKATER_SCHED_B * 0.5
    # every defenseman counts as a top one here too (threshold 0): his games lean the smaller 0.1 (handoff 920)
    bos = strong["Charlie McAvoy"]["cr_why"]["sched_sk"]
    assert bos < 0 and abs(bos) <= rating.SKATER_SCHED_B_OTHER * 0.5


def test_schedule_weight_by_role():
    """Handoff 920: top forwards 0.3, top defensemen and depth forwards 0.1, depth defensemen nothing."""
    top = rating.SKATER_LINE_TOP_FPG
    assert rating.skater_sched_b("C", top) == rating.SKATER_SCHED_B == 0.3
    assert rating.skater_sched_b("D", top) == rating.skater_sched_b("LW", top - 0.01) == rating.SKATER_SCHED_B_OTHER == 0.1
    assert rating.skater_sched_b("D", top - 0.01) == 0


def test_scoring_forward_later_games_use_predicted_winners(monkeypatch, tmp_path):
    """Handoff 918: a scoring forward's later games take the last Predicted winners run's win chance where it has one
    (an away game at 1 - p_home), team strength only for games it doesn't price."""
    from datetime import datetime, timezone
    monkeypatch.setattr(rating, "utcnow", lambda: datetime(2026, 10, 9, 16, tzinfo=timezone.utc))
    monkeypatch.setattr(rating, "SKATER_LINE_TOP_FPG", 0.0)
    monkeypatch.setattr(rating, "team_strength", lambda s, season: {})  # no fallback: only the winners rows count

    def run(prev):
        return rate(monkeypatch, tmp_path, [espn(101, "Auston Matthews", "TOR", "C")], prev_games=prev)["Auston Matthews"]
    assert "sched_sk" not in run(None)["cr_why"]
    rows = []
    for d in ("2026-10-10", "2026-10-11", "2026-10-12", "2026-10-13", "2026-10-14", "2026-10-15", "2026-10-16", "2026-10-17", "2026-10-18"):
        for opp in "ANA BOS BUF CAR CBJ CGY CHI COL DAL DET EDM FLA LAK MIN MTL NJD NSH NYI NYR OTT PHI PIT SEA SJS STL TBL UTA VAN VGK WPG WSH".split():
                rows += [{"date": d, "home": "TOR", "away": opp, "p_home": 0.8}, {"date": d, "home": opp, "away": "TOR", "p_home": 0.2}]
    got = run(rows)["cr_why"]["sched_sk"]
    assert got == pytest.approx(rating.SKATER_SCHED_B * 0.3, abs=0.001)
    started = [dict(r, started=True) for r in rows]  # a game already under way is never priced from an old pick
    assert "sched_sk" not in run(started)["cr_why"]


def test_goalie_later_starts_use_predicted_winners(monkeypatch, tmp_path):
    """Handoff 919: the goalie schedule bonus takes the last Predicted winners run's win chance for each later start
    (an away game at 1 - p_home), team strength only where it has none."""
    from datetime import datetime, timezone
    monkeypatch.setattr(rating, "utcnow", lambda: datetime(2026, 10, 9, 16, tzinfo=timezone.utc))
    monkeypatch.setattr(rating, "team_strength", lambda s, season: {})  # no fallback: only the winners rows count

    def run(prev):
        return rate(monkeypatch, tmp_path, [espn(111, "Joseph Woll", "TOR", "G")], prev_games=prev)["Joseph Woll"]
    assert "sched" not in run(None)["cr_why"]
    teams = "ANA BOS BUF CAR CBJ CGY CHI COL DAL DET EDM FLA LAK MIN MTL NJD NSH NYI NYR OTT PHI PIT SEA SJS STL TBL UTA VAN VGK WPG WSH"
    rows = [r for d in ("2026-10-%02d" % k for k in range(9, 19)) for opp in teams.split()
            for r in ({"date": d, "home": "TOR", "away": opp, "p_home": 0.7}, {"date": d, "home": opp, "away": "TOR", "p_home": 0.3})]
    assert run(rows)["cr_why"]["sched"] == pytest.approx(rating.WEEK_SCHED_SLOPE * 0.2, abs=0.01)


def test_dfo_pick_backup_helper():
    """Handoff 922: a pick with fewer of the last 10 starts than another roster goalie is a backup pick; ties and no history aren't."""
    roster = [(1, "A", "G"), (2, "B", "G"), (3, "C", "C")]
    hist = [("d", 1)] * 6 + [("d", 2)] * 4
    assert rating.dfo_pick_is_backup(2, roster, hist)
    assert not rating.dfo_pick_is_backup(1, roster, hist)
    assert not rating.dfo_pick_is_backup(2, roster, [("d", 1)] * 5 + [("d", 2)] * 5)
    assert not rating.dfo_pick_is_backup(2, roster, [])
    assert not rating.dfo_pick_is_backup(2, roster, [("d", 1)] * 20 + [("d", 2)] * 10)  # only the last 10 count: 0 vs 10
    assert rating.dfo_pick_is_backup(1, roster, [("d", 1)] * 20 + [("d", 2)] * 10)


@pytest.mark.usefixtures("whole_goalie_nights")
def test_unconfirmed_backup_pick_gets_bigger_push_early(monkeypatch, tmp_path):
    """Handoff 922: 8 h+ before the puck, Daily Faceoff's plain pick who trails a teammate in the last 10 starts gets x4.8;
    the leader keeps x1.65; under 8 h the backup pick gets x6 (handoff 923) and the leader x3.32."""
    monkeypatch.setattr(rating, "UNTAGGED_START_CAP", 1.0)  # the untagged-goalie caps (944, 945) have their own test
    monkeypatch.setattr(rating, "UNTAGGED_ONE_DAY_OFF_CAP", 1.0)
    monkeypatch.setattr(rating, "DFO_CHANGE_PICK_UNTIL", 0)  # 8 AM-noon change picks (977) have their own test
    from datetime import datetime, timezone
    starts = {"2026-10-09": "2026-10-09T23:00:00Z", "2026-10-11": "2026-10-11T23:00:00Z"}

    def go(goalie, status, hour):
        monkeypatch.setattr(rating.requests, "Session", lambda: FakeSession(starts=starts))
        monkeypatch.setattr(rating, "INJURY_LOG", tmp_path / f"log_{goalie}_{status}_{hour}.jsonl")
        monkeypatch.setattr(rating, "utcnow", lambda: datetime(2026, 10, 9, hour, tzinfo=timezone.utc))
        players = [espn(111, "Joseph Woll", "TOR", "G"), espn(112, "Anthony Stolarz", "TOR", "G")]
        games = [{"team": "TOR", "goalie": goalie, "status": status}] if status else []
        rating.add_ratings(players, 2027, TODAY, MONDAY, [{"date": "2026-10-09", "games": games}])
        return {p["name"]: p["cr_why"] for p in players}

    # the fake league's two goalies split the last 10 evenly (a tie keeps x1.65), so Woll is made the leader here
    real = rating.dfo_pick_is_backup
    assert not real(1, [(1, "", "G"), (2, "", "G")], [("d", 1), ("d", 2)])
    monkeypatch.setattr(rating, "dfo_pick_is_backup", lambda who, roster, seq: who == 12)
    lead, back = "Joseph Woll", "Anthony Stolarz"
    base = go(lead, None, 12)
    odds = lambda q: q / (1 - q)
    early_b, late_b, early_l = go(back, "Unconfirmed", 12), go(back, "Unconfirmed", 18), go(lead, "Unconfirmed", 12)
    assert early_b[back]["tonight"]["odds"] == rating.DFO_PICK_BACKUP_ODDS[0][1] == 4.8
    assert odds(early_b[back]["p_today"]) / odds(base[back]["p_today"]) == pytest.approx(4.8, rel=0.03)
    assert late_b[back]["tonight"]["odds"] == 6.0
    assert odds(late_b[back]["p_today"]) / odds(base[back]["p_today"]) == pytest.approx(6.0, rel=0.03)
    assert early_l[lead]["tonight"]["odds"] == 1.65
    assert go(lead, "Unconfirmed", 18)[lead]["tonight"]["odds"] == 3.32
    assert early_b[back]["p_today"] + early_b[lead]["p_today"] == pytest.approx(1, abs=0.01)


@pytest.mark.usefixtures("whole_goalie_nights")
def test_morning_night2_repeat_pick_capped(monkeypatch, tmp_path):
    """Handoff 995: before 8 AM ET on night 2 of a back-to-back, Daily Faceoff's unconfirmed pick who also started the
    team's game the day before is at most B2B_REPEAT_PICK_CAP tonight, the cut to his partner; a change pick, a later run
    and a Confirmed pick keep their numbers."""
    from datetime import datetime, timezone
    assert rating.B2B_REPEAT_PICK_CAP == 0.30
    for k in ("UNTAGGED_START_CAP", "UNTAGGED_ONE_DAY_OFF_CAP", "NIGHT2_CAP", "NIGHT2_CAP_RESTED", "B2B_PAIR_CAP"):
        monkeypatch.setattr(rating, k, 9.0)
    monkeypatch.setattr(rating, "dfo_pick_is_backup", lambda who, roster, seq: False)
    monkeypatch.setattr(rating, "DFO_PICK_ODDS", ((8, 2000.0), (0, 2000.0)))  # past the fake's own night-2 rest, so the cap bites
    day = date(2026, 10, 8)  # the fake league's last game is Oct 7: a game Oct 8 makes tonight night 2
    monkeypatch.setitem(globals(), "WEEK", ["2026-10-05", "2026-10-07", "2026-10-08", "2026-10-09", "2026-10-11"])
    starts = {"2026-10-08": "2026-10-08T23:00:00Z", "2026-10-09": "2026-10-09T23:00:00Z"}

    def go(goalie, hour, cap, status="Unconfirmed"):
        monkeypatch.setattr(rating, "B2B_REPEAT_PICK_CAP", cap)
        monkeypatch.setattr(rating.requests, "Session", lambda: FakeSession(starts=starts))
        monkeypatch.setattr(rating, "INJURY_LOG", tmp_path / f"log_{goalie}_{hour}_{cap}_{status}.jsonl")
        monkeypatch.setattr(rating, "utcnow", lambda: datetime(2026, 10, 8, hour, tzinfo=timezone.utc))
        players = [espn(111, "Joseph Woll", "TOR", "G"), espn(112, "Anthony Stolarz", "TOR", "G")]
        games = [{"team": "TOR", "goalie": goalie, "status": status}]
        rating.add_ratings(players, 2027, day, MONDAY, [{"date": "2026-10-08", "games": games}])
        return {p["name"]: p["cr_why"] for p in players}
    last = "Joseph Woll" if (len(PAST) - 1) % 2 == 0 else "Anthony Stolarz"  # goalie_row: Woll starts the even games
    other = ({"Joseph Woll", "Anthony Stolarz"} - {last}).pop()
    off, on = go(last, 10, 1.0), go(last, 10, 0.30)  # 6 AM EDT
    assert off[last]["p_today"] > 0.30, "the fake repeat pick should sit above the cap before it"
    assert on[last]["p_today"] == pytest.approx(0.30, abs=0.011)
    assert on[other]["p_today"] == pytest.approx(off[other]["p_today"] + off[last]["p_today"] - 0.30, abs=0.02)
    for args in ((other, 10), (last, 14), (last, 10, "Confirmed")):  # change pick, 10 AM EDT, Confirmed
        a, b = go(*args[:2], 1.0, *args[2:]), go(*args[:2], 0.30, *args[2:])
        assert a[args[0]]["p_today"] == pytest.approx(b[args[0]]["p_today"], abs=1e-9), args


@pytest.mark.usefixtures("whole_goalie_nights")
def test_morning_unconfirmed_pick_repeat_weaker_change_stronger(monkeypatch, tmp_path):
    """Handoff 976: before 8 AM ET, Daily Faceoff's plain pick who started his team's last game gets his odds x e^-0.35,
    a pick of the other goalie x e^+0.35, the team's total kept. Handoffs 977/978/981: from 8 AM on only the change pick
    keeps its x e^+0.35, the repeat pick 922's odds alone."""
    monkeypatch.setattr(rating, "UNTAGGED_START_CAP", 1.0)
    monkeypatch.setattr(rating, "UNTAGGED_ONE_DAY_OFF_CAP", 1.0)
    monkeypatch.setattr(rating, "dfo_pick_is_backup", lambda who, roster, seq: False)
    monkeypatch.setattr(rating, "DFO_PICK_ODDS", ((8, 1.65), (0, 1.65)))  # one odds at any hour, so only 976/977 differ
    from datetime import datetime, timezone
    starts = {"2026-10-09": "2026-10-09T23:00:00Z", "2026-10-11": "2026-10-11T23:00:00Z"}

    def go(goalie, hour, k=None):
        monkeypatch.setattr(rating, "DFO_MORNING_PICK_LOGIT", 0.35 if k is None else k)
        monkeypatch.setattr(rating.requests, "Session", lambda: FakeSession(starts=starts))
        monkeypatch.setattr(rating, "INJURY_LOG", tmp_path / f"log_{goalie}_{hour}_{k}.jsonl")
        monkeypatch.setattr(rating, "utcnow", lambda: datetime(2026, 10, 9, hour, tzinfo=timezone.utc))
        players = [espn(111, "Joseph Woll", "TOR", "G"), espn(112, "Anthony Stolarz", "TOR", "G")]
        games = [{"team": "TOR", "goalie": goalie, "status": "Unconfirmed"}] if goalie else []
        rating.add_ratings(players, 2027, TODAY, MONDAY, [{"date": "2026-10-09", "games": games}])
        return {p["name"]: p["cr_why"] for p in players}

    odds = lambda q: q / (1 - q)
    k = rating.DFO_MORNING_PICK_LOGIT
    assert k == 0.35
    shown, mids, eves = {}, {}, {}
    for g in ("Joseph Woll", "Anthony Stolarz"):
        late, early, mid, eve = go(g, 20, k=0.0), go(g, 10), go(g, 16), go(g, 22)  # no shift; 6 AM, noon, 6 PM EDT
        assert late[g]["tonight"]["odds"] == rating.DFO_PICK_ODDS[0][1]
        mids[g] = mid[g]["tonight"]["odds"] / late[g]["tonight"]["odds"]
        eves[g] = eve[g]["tonight"]["odds"] / late[g]["tonight"]["odds"]
        shown[g] = early[g]["tonight"]["odds"] / late[g]["tonight"]["odds"]
        assert odds(early[g]["p_today"]) / odds(late[g]["p_today"]) == pytest.approx(shown[g], rel=0.05)
        assert sum(w["p_today"] for w in early.values()) == pytest.approx(sum(w["p_today"] for w in late.values()), abs=0.01)
    last = "Joseph Woll" if (len(PAST) - 1) % 2 == 0 else "Anthony Stolarz"  # goalie_row: Woll starts the even games
    other = ({"Joseph Woll", "Anthony Stolarz"} - {last}).pop()
    assert shown[last] == pytest.approx(math.exp(-k), rel=0.02)  # DFO carrying last game's starter over
    assert shown[other] == pytest.approx(math.exp(k), rel=0.02)  # DFO naming a change
    assert mids[last] == 1 and mids[other] == pytest.approx(math.exp(k), rel=0.02)  # from 8 AM: the change pick only
    assert eves[last] == 1 and eves[other] == pytest.approx(math.exp(k), rel=0.02)  # ... evenings too (981)


def test_regular_who_dressed_last_game_lifted_next(monkeypatch, tmp_path):
    """Handoff 928 (findings 4648): a regular (boost_dress 0.7+) who dressed his team's last game, with no status or week
    news, shown 0.3-0.9 for his next game gets +0.8 on its logit, capped at 0.97; P4 holds; one who sat the last game,
    an injured one and one left out of Daily Faceoff's lines don't."""
    from datetime import datetime, timezone
    assert (rating.REG_NEXT_LOGIT, rating.REG_NEXT_CAP, rating.REG_NEXT_MIN_BOOST) == (0.8, 0.97, 0.7)
    monkeypatch.setattr(rating, "utcnow", lambda: datetime(2026, 10, 9, 16, tzinfo=timezone.utc))
    monkeypatch.setattr(rating, "REG_NEXT_RANGE", (0.0, 1.0))  # the fake league's regulars are shown 0.9+
    gaps = lambda: FakeSession(missed={1: set(range(len(PAST) - 6, len(PAST) - 1))})  # sat 5 of 6 before the last
    monkeypatch.setattr(rating, "HEALTHY_REG_LOGIT", -3.0)  # the fake league's regulars are shown 0.9+: bring one under
    monkeypatch.setattr(rating, "REG_NEXT_LOGIT", 0.0)
    off = rate(monkeypatch, tmp_path, [espn(101, "Auston Matthews", "TOR", "C")], fake=gaps())["Auston Matthews"]
    monkeypatch.setattr(rating, "REG_NEXT_LOGIT", 0.8)
    on = rate(monkeypatch, tmp_path, [espn(101, "Auston Matthews", "TOR", "C")], fake=gaps())["Auston Matthews"]
    if (off["cr_why"].get("boost_dress") or 0) < 0.7:
        pytest.skip("no boosted dress share in the fake league")
    q = off["cr_dress_next"]
    assert q < 0.9, q
    want = min(0.97, 1 / (1 + math.exp(-(rating.logit(q) + 0.8))))
    assert on["cr_dress_next"] == pytest.approx(want, abs=0.011) and on["cr_why"]["reg_next"] > 0
    assert on["cr_games"] == pytest.approx(off["cr_games"] + on["cr_dress_next"] - q, abs=0.02)
    assert on["cr"] == pytest.approx(on["cr_fpg"] * on["cr_games"], abs=0.02)
    sat = rate(monkeypatch, tmp_path, [espn(101, "Auston Matthews", "TOR", "C")],
               fake=FakeSession(missed={1: {len(PAST) - 1}}))["Auston Matthews"]
    assert "reg_next" not in sat["cr_why"]
    hurt = rate(monkeypatch, tmp_path, [espn(101, "Auston Matthews", "TOR", "C", injury="DAY_TO_DAY")])["Auston Matthews"]
    assert "reg_next" not in hurt["cr_why"]
    out = rate(monkeypatch, tmp_path, [{**espn(101, "Auston Matthews", "TOR", "C"), "dfo_out": True}])["Auston Matthews"]
    assert "reg_next" not in out["cr_why"]


def test_injured_goalie_named_tonights_starter_starts_most_nights(monkeypatch):
    """Handoff 929 (findings 4649): an ESPN-tagged goalie Daily Faceoff names as tonight's unconfirmed starter takes no
    ESPN factor tonight and at least TAGGED_PICK_FLOOR; his later games keep the tag; out for the season keeps 0."""
    monkeypatch.setattr(rating, "UNTAGGED_START_CAP", 1.0)  # the untagged-goalie cap (944) has its own test
    monkeypatch.setattr(rating, "UNTAGGED_ONE_DAY_OFF_CAP", 1.0)
    assert rating.TAGGED_PICK_FLOOR == 0.65
    model = rating.Model()
    hist = [(f"2026-10-{d:02d}", 1 if i % 6 else 2) for i, d in enumerate(range(1, 21, 2))]
    dates = ["2026-10-22", "2026-10-24"]

    def run(injury=None, pick=None, gone=(), lift=None):
        tod, nights = {}, {}
        rating.goalie_starts(model, "TOR", [1, 2], {"TOR": hist}, {1: 60, 2: 22}, dates, date(2026, 10, 22), today_p=tod,
                             by_date=nights, injury=injury, season_out=gone, dfo_pick=pick, inj_lift=lift)
        return tod, nights
    for inj, lift in (({1: 0.0}, None), ({1: 0.5}, {1: rating.GOALIE_DTD_FACTORS})):
        hurt_tod, hurt = run(inj, lift=lift)
        tod, nights = run(inj, (1, 1.65, True), lift=lift)
        assert hurt_tod.get(1, 0) < 0.5 and tod[1] >= rating.TAGGED_PICK_FLOOR - 1e-9
        assert tod[1] + tod.get(2, 0) == pytest.approx(hurt_tod.get(1, 0) + hurt_tod.get(2, 0), abs=1e-6)
        assert nights[1]["2026-10-24"] == pytest.approx(hurt[1]["2026-10-24"], abs=0.05)  # later games keep the tag
    gone_tod, _ = run({1: 0.0}, (1, 1.65, True), gone={1})
    assert gone_tod.get(1, 0) < 0.05
    healthy_tod, _ = run(None, (2, 1.65, True))  # an untagged pick is unchanged by the floor
    base_tod, _ = run(None)
    assert healthy_tod[2] < rating.TAGGED_PICK_FLOOR and healthy_tod[2] > base_tod[2]


def test_regular_lift_goes_to_cap_once_the_days_lines_are_in(monkeypatch, tmp_path):
    """Handoff 930 (findings 4651): the 928 group at or after 16:30 UTC with his next game today goes to 0.97 (under his
    caps); a morning run or a game on a later day keeps +0.8."""
    from datetime import datetime, timezone
    assert rating.REG_NEXT_SAME_DAY_UTC == (16, 30)
    monkeypatch.setattr(rating, "GAMEDAY_REG_RANGE", (1.0, 1.0))  # the game-day lift (973) has its own test
    monkeypatch.setattr(rating, "REG_NEXT_RANGE", (0.0, 1.0))
    monkeypatch.setattr(rating, "HEALTHY_REG_LOGIT", -3.0)  # bring the fake league's regular under 0.9
    gaps = lambda: FakeSession(missed={1: set(range(len(PAST) - 6, len(PAST) - 1))})
    me = lambda start: [{**espn(101, "Auston Matthews", "TOR", "C"), **({"today_start": start} if start else {})}]

    def run(hour, start):
        monkeypatch.setattr(rating, "utcnow", lambda: datetime(2026, 10, 9, hour, tzinfo=timezone.utc))
        return rate(monkeypatch, tmp_path, me(start), fake=gaps())["Auston Matthews"]
    noon = run(17, "2026-10-09T23:00:00Z")
    morning = run(11, "2026-10-09T23:00:00Z")
    later = run(17, None)
    if not noon["cr_why"].get("reg_next"):
        pytest.skip("no boosted dress share in the fake league")
    assert noon["cr_dress_next"] == pytest.approx(0.97, abs=0.005)
    assert morning["cr_dress_next"] < 0.965 and later["cr_dress_next"] < 0.965
    # handoff 931: any skater in Daily Faceoff's lines for a game today, on those runs, at least 0.95 (the regulars' 0.97 kept)
    assert rating.IN_LINES_SAME_DAY_FLOOR == 0.98
    monkeypatch.setattr(rating, "REG_NEXT_MIN_BOOST", 1.1)  # out of the 928 group
    monkeypatch.setattr(rating, "dfo_in_lines_floor", lambda b: 0.5)  # a depth player's lower in-lines floor (844)
    monkeypatch.setattr(rating, "utcnow", lambda: datetime(2026, 10, 9, 17, tzinfo=timezone.utc))
    lined = lambda dfo, start="2026-10-09T23:00:00Z": rate(monkeypatch, tmp_path, [{**me(start)[0], "dfo_out": dfo}],
                                                           fake=gaps())["Auston Matthews"]
    assert lined(False)["cr_dress_next"] == pytest.approx(0.98, abs=0.005)
    assert lined(None)["cr_dress_next"] < 0.94 and lined(False, None)["cr_dress_next"] < 0.94


def test_healthy_skater_who_dressed_last_game_at_the_cap_on_game_day(monkeypatch, tmp_path):
    """Handoff 973 (findings 5480): a skater with no ESPN tag who dressed his team's last game, shown 0.70-0.97 for a game
    today, goes to 0.97 at any run, whatever his boost_dress; a game on a later day, one who sat the last game, an injured
    one and one left out of Daily Faceoff's lines don't."""
    from datetime import datetime, timezone
    assert rating.GAMEDAY_REG_RANGE == (0.7, 0.97) and rating.GAMEDAY_LOWBOOST_MIN == 0.9
    monkeypatch.setattr(rating, "REG_NEXT_MIN_BOOST", 1.1)  # out of the 928 group: the lift doesn't need boost_dress
    # ... from .70 here (GAMEDAY_LOWBOOST_MIN set below); 975's higher bar is checked at the end
    monkeypatch.setattr(rating, "utcnow", lambda: datetime(2026, 10, 9, 11, tzinfo=timezone.utc))  # a morning run
    monkeypatch.setattr(rating, "HEALTHY_REG_LOGIT", -1.5)  # bring the fake league's regular under 0.97
    gaps = lambda: FakeSession(missed={1: set(range(len(PAST) - 6, len(PAST) - 1))})
    me = lambda start="2026-10-09T23:00:00Z", **kw: [{**espn(101, "Auston Matthews", "TOR", "C", **kw),
                                                      **({"today_start": start} if start else {})}]
    run = lambda players, fake=None: rate(monkeypatch, tmp_path, players, fake=fake or gaps())["Auston Matthews"]
    monkeypatch.setattr(rating, "GAMEDAY_REG_RANGE", (1.0, 1.0))
    off = run(me())
    monkeypatch.setattr(rating, "GAMEDAY_REG_RANGE", (0.7, 0.97))
    monkeypatch.setattr(rating, "GAMEDAY_LOWBOOST_MIN", 0.7)
    q = off["cr_dress_next"]
    if not 0.7 <= q < 0.97:
        pytest.skip(f"fake league's regular shown {q}")
    on = run(me())
    assert on["cr_dress_next"] == pytest.approx(0.97, abs=0.005) and on["cr_why"]["reg_next"] > 0
    assert on["cr_games"] == pytest.approx(off["cr_games"] + on["cr_dress_next"] - q, abs=0.02)
    assert run(me(None))["cr_dress_next"] < 0.965
    assert "reg_next" not in run(me(), FakeSession(missed={1: {len(PAST) - 1}}))["cr_why"]
    assert "reg_next" not in run(me(injury="DAY_TO_DAY"))["cr_why"]
    assert "reg_next" not in run([{**me()[0], "dfo_out": True}])["cr_why"]
    # handoff 975 (findings 5488): under REG_NEXT_MIN_BOOST the lift starts at GAMEDAY_LOWBOOST_MIN (.90), not .70
    monkeypatch.setattr(rating, "GAMEDAY_LOWBOOST_MIN", q + 0.01)
    assert run(me())["cr_dress_next"] == pytest.approx(q, abs=0.005)  # low boost, shown under the bar: kept
    monkeypatch.setattr(rating, "REG_NEXT_MIN_BOOST", 0.0)  # the same skater in the high-boost group: lifted from .70
    monkeypatch.setattr(rating, "REG_NEXT_LOGIT", 0.0)
    assert run(me())["cr_dress_next"] == pytest.approx(0.97, abs=0.005)


@pytest.mark.parametrize("sat", [True, False])
def test_ir_skater_left_out_of_todays_lines_capped_once_lines_are_in(monkeypatch, tmp_path, sat):
    """Handoff 932 (findings 4664): an IR skater Daily Faceoff leaves out of its lines for a game today is at most 0.05
    tonight from 16:30 UTC, past practising news; a morning run, a later game and a day-to-day player keep theirs."""
    from datetime import datetime, timezone
    assert rating.IR_ABSENT_TODAY_CAP == 0.05
    fake = lambda: FakeSession(missed={1: {len(PAST) - 1}} if sat else {})
    news = {"fetched": "2026-10-09T15:30Z", "roster-moves": {}, "injuries": {},
            "recent": {"1": [{"ts": "2026-10-09T15:00:00", "cat": "inj", "f": ["full"]}]}}

    def run(hour, injury="INJURY_RESERVE", start="2026-10-09T23:00:00Z", src=None):
        monkeypatch.setattr(rating, "utcnow", lambda: datetime(2026, 10, 9, hour, tzinfo=timezone.utc))
        p = dict(espn(101, "Auston Matthews", "TOR", "C", injury=injury), dfo_out=True,
                 **({"today_start": start} if start else {}), **({"dfo_src": src} if src else {}))
        return rate(monkeypatch, tmp_path, [p], fake=fake(), dfo_news=news)["Auston Matthews"]
    noon = run(17)
    assert noon["cr_dress_next"] <= rating.IR_ABSENT_TODAY_CAP + 1e-9
    assert noon["cr"] == pytest.approx(noon["cr_fpg"] * noon["cr_games"], abs=0.02)
    monkeypatch.setattr(rating, "IR_ABSENT_TODAY_CAP", 1.0)
    uncapped = run(17)
    monkeypatch.setattr(rating, "IR_ABSENT_TODAY_CAP", 0.05)
    assert uncapped["cr_dress_next"] > 0.3 or not sat  # practising news lifts one who sat (Durzi .50, Nov 16)
    if uncapped["cr_dress_next"] > 0.05:  # the cap is what holds him down
        assert noon["cr_games"] < uncapped["cr_games"]
        assert run(11)["cr_dress_next"] == pytest.approx(uncapped["cr_dress_next"], abs=0.01)
        # handoff 950: on a morning run a reporter's lines (not a "Last Game" copy) cap him at IR_RESTED_TODAY_CAP
        assert run(11, src="Last Game (Oct 8)")["cr_dress_next"] == pytest.approx(uncapped["cr_dress_next"], abs=0.01)
        morning = run(11, src="Jane Reporter")
        assert morning["cr_dress_next"] == pytest.approx(min(rating.IR_RESTED_TODAY_CAP, run(11)["cr_dress_next"]), abs=0.005)
        assert morning["cr"] == pytest.approx(morning["cr_fpg"] * morning["cr_games"], abs=0.02)
    dtd = run(17, injury="DAY_TO_DAY")
    monkeypatch.setattr(rating, "IR_ABSENT_TODAY_CAP", 1.0)
    assert dtd["cr_dress_next"] == pytest.approx(run(17, injury="DAY_TO_DAY")["cr_dress_next"], abs=1e-9)


def test_out_the_day_before_his_next_game_capped_unless_return_news(monkeypatch, tmp_path):
    """Handoff 933 (findings 4668): ESPN OUT, his team idle today and playing tomorrow, no practising / could return / set
    to return news: that game at most OUT_TOMORROW_CAP; later games keep the OUT cap; with practising news, or a game
    today, unchanged."""
    import sys
    from datetime import datetime, timezone
    assert rating.OUT_TOMORROW_CAP == 0.05
    monkeypatch.setattr(rating, "utcnow", lambda: datetime(2026, 10, 9, 16, tzinfo=timezone.utc))
    here = sys.modules[__name__]
    prac = {"fetched": "2026-10-09T15:30Z", "roster-moves": {}, "injuries": {},
            "recent": {"1": [{"ts": "2026-10-09T15:00:00", "cat": "inj", "f": ["full"]}]}}

    def matthews(week, news=None, cap=0.05):
        monkeypatch.setattr(here, "WEEK", week)
        monkeypatch.setattr(rating, "OUT_TOMORROW_CAP", cap)
        kw = {"dfo_news": news} if news else {}
        return rate(monkeypatch, tmp_path, [espn(101, "Auston Matthews", "TOR", "C", injury="OUT")],
                    fake=FakeSession(missed={1: {len(PAST) - 1}}), **kw)["Auston Matthews"]  # sat his last game, as OUT
    idle = ["2026-10-05", "2026-10-07", "2026-10-10", "2026-10-12"]
    capped, plain = matthews(idle), matthews(idle, cap=1.0)
    assert capped["cr_dress_next"] <= 0.05 + 1e-9 and plain["cr_dress_next"] > 0.2
    assert capped["cr_games"] == pytest.approx(plain["cr_games"] - plain["cr_dress_next"] + capped["cr_dress_next"], abs=0.02)
    assert capped["cr"] == pytest.approx(capped["cr_fpg"] * capped["cr_games"], abs=0.02)
    assert matthews(idle, prac)["cr_dress_next"] == pytest.approx(matthews(idle, prac, cap=1.0)["cr_dress_next"], abs=1e-9)
    two_days = ["2026-10-05", "2026-10-07", "2026-10-11", "2026-10-12"]
    assert matthews(two_days)["cr_dress_next"] == pytest.approx(matthews(two_days, cap=1.0)["cr_dress_next"], abs=1e-9)


def test_ir_skater_with_no_game_this_season_left_out_of_todays_lines_capped(monkeypatch, tmp_path):
    """Handoff 934 (findings 4674): 932's cap also holds an IR skater with no NHL game this season (Huberdeau, Nov 17:
    .10 with practising news)."""
    from datetime import datetime, timezone
    news = {"fetched": "2026-10-09T15:30Z", "roster-moves": {}, "injuries": {},
            "recent": {"9": [{"ts": "2026-10-09T15:00:00", "cat": "inj", "f": ["full"]}]}}

    def spooner(cap):
        monkeypatch.setattr(rating, "utcnow", lambda: datetime(2026, 10, 9, 17, tzinfo=timezone.utc))
        monkeypatch.setattr(rating, "IR_ABSENT_TODAY_CAP", cap)
        p = dict(espn(110, "Ryan Spooner", "BOS", "C", injury="INJURY_RESERVE"), dfo_out=True, today_start="2026-10-09T23:00:00Z")
        return rate(monkeypatch, tmp_path, [p], dfo_news=news)["Ryan Spooner"]
    capped, free = spooner(0.05), spooner(1.0)
    assert capped["cr_why"]["gp"] == 0 and capped["cr_dress_next"] <= 0.05 + 1e-9
    assert free["cr_dress_next"] > 0.05 and capped["cr_games"] < free["cr_games"]


@pytest.mark.parametrize("tagged_on", ["2026-10-09", "2026-10-08"])
def test_just_activated_skater_in_todays_lines_floored(monkeypatch, tmp_path, tagged_on):
    """Handoff 935 (findings 4676): ESPN tagged him (day-to-day, out, IR) today or yesterday and has no tag now; in Daily
    Faceoff's lines for a game today, from 16:30 UTC his next game is at least 0.95, even after he sat the last game; tagged
    three days ago, out of the lines, a morning run or no game today keeps his number."""
    import json
    from datetime import datetime, timezone
    assert rating.BACK_IN_LINES_DAYS == 1
    monkeypatch.setattr(rating, "dfo_in_lines_floor", lambda b: 0.5)  # under the 844 floor, so 935 is what lifts him
    monkeypatch.setattr(rating.requests, "Session", lambda: FakeSession(missed={1: {len(PAST) - 1}}))
    log = tmp_path / "injury_log.jsonl"
    monkeypatch.setattr(rating, "INJURY_LOG", log)

    def run(hour=17, day=tagged_on, dfo=False, start="2026-10-09T23:00:00Z", status="OUT"):
        monkeypatch.setattr(rating, "utcnow", lambda: datetime(2026, 10, 9, hour, tzinfo=timezone.utc))
        log.write_text(json.dumps({"date": day, "espn_id": 101, "nhl_id": 1, "name": "Auston Matthews",
                                   "status": status}) + "\n")
        p = dict(espn(101, "Auston Matthews", "TOR", "C"), dfo_out=dfo, **({"today_start": start} if start else {}))
        rating.add_ratings([p], 2027, TODAY, MONDAY, [])
        return p
    back = run()
    old = run(day="2026-10-06")
    assert old["cr_dress_next"] < 0.94, "the fake league's skater who sat should start under the floor"
    assert back["cr_dress_next"] == pytest.approx(rating.IN_LINES_SAME_DAY_FLOOR, abs=0.005) and back["cr_why"]["back_in_lines"] > 0
    assert back["cr"] == pytest.approx(back["cr_fpg"] * back["cr_games"], abs=0.02)
    assert run(status="SUSPENSION")["cr_dress_next"] < 0.94
    for kw in ({"dfo": None}, {"dfo": True}, {"hour": 11}, {"start": None}):
        assert run(**kw)["cr_dress_next"] < 0.94, kw


@pytest.mark.parametrize("injury", ["DAY_TO_DAY", "OUT", "INJURY_RESERVE"])
def test_tagged_skater_later_games_raised_next_game_kept(monkeypatch, tmp_path, injury):
    """Handoff 936 (findings 4914): an ESPN-tagged skater's games after the next one are 0.5 higher on the logit, past
    the status caps; his next game, a healthy skater and a goalie are unchanged."""
    assert rating.TAGGED_LATER_LOGIT == 0.5
    def run(shift, inj=injury):
        monkeypatch.setattr(rating, "TAGGED_LATER_LOGIT", shift)
        return rate(monkeypatch, tmp_path, [espn(101, "Auston Matthews", "TOR", "C", injury=inj)])["Auston Matthews"]
    on, off = run(0.5), run(0.0)
    assert on["games_left"] >= 2, "the fake week should leave him a game after the next"
    assert on["cr_dress_next"] == pytest.approx(off["cr_dress_next"], abs=1e-9)
    assert on["cr_games"] > off["cr_games"] + 0.01
    assert on["cr"] == pytest.approx(on["cr_fpg"] * on["cr_games"], abs=0.02)
    assert run(0.5, None)["cr_games"] == pytest.approx(run(0.0, None)["cr_games"], abs=1e-9)
    monkeypatch.setattr(rating, "TAGGED_LATER_LOGIT", 0.5)
    q = 0.2
    assert rating.tagged_later({"injury": injury, "pos": "C"}, [q, q, 0.0])[1:] == \
        [pytest.approx(1 / (1 + math.exp(-(math.log(q / (1 - q)) + 0.5)))), 0.0]
    assert rating.tagged_later({"injury": injury, "pos": "G"}, [q, q]) == [q, q]


def test_ir_cap_raised_after_team_days_off_on_morning_runs(monkeypatch, tmp_path):
    """Handoffs 939, 941 (findings 4943-4945, 4947): an IR skater whose team had 2+ days off before today's game is capped at
    0.07 tonight, not 0.05, on a run before 16:30 UTC, with no fresh lines or left out of them; in the lines, fewer days off
    or a midday run keep 0.05 (or the in-lines rules)."""
    from datetime import datetime, timezone
    assert rating.IR_RESTED_TODAY_CAP == 0.07 and rating.IR_RESTED_DAYS_OFF == 2

    def run(days_off, hour=11, **kw):
        monkeypatch.setattr(rating, "IR_RESTED_DAYS_OFF", days_off)
        monkeypatch.setattr(rating, "utcnow", lambda: datetime(2026, 10, 9, hour, tzinfo=timezone.utc))
        p = dict(espn(101, "Auston Matthews", "TOR", "C", injury="INJURY_RESERVE"), today_start="2026-10-09T23:00:00Z", **kw)
        return rate(monkeypatch, tmp_path, [p])["Auston Matthews"]
    for kw in ({}, {"dfo_out": True}):
        rested = run(0, **kw)
        assert rested["cr_dress_next"] == pytest.approx(0.07, abs=0.005), kw
        assert rested["cr"] == pytest.approx(rested["cr_fpg"] * rested["cr_games"], abs=0.02)
        assert run(99, **kw)["cr_dress_next"] <= 0.05 + 1e-9, kw  # not enough days off
        assert run(0, hour=17, **kw)["cr_dress_next"] <= 0.05 + 1e-9, kw  # the day's lines decide from midday
    assert run(0, dfo_out=False)["cr_dress_next"] != pytest.approx(0.07, abs=0.005)  # in the lines: their own rules


def test_day_to_day_in_reporter_lines_raised(monkeypatch, tmp_path):
    """Handoffs 940, 943 (findings 4946, 4956): an ESPN day-to-day skater in Daily Faceoff's lines for a game today, posted
    by a reporter or DFO Projections, has tonight's chance raised to 0.75 + 0.4 x (chance - 0.75) when higher, morning or
    midday; a 'Last Game' copy, out of the lines, no lines read, no game today, another status or Daily Faceoff's own call
    keep the number."""
    monkeypatch.setattr(rating, "DTD_NEXT_FLOOR", 0.0)  # the day-to-day floor (985) is tested on its own
    monkeypatch.setattr(rating, "DTD_PLAYED_LAST_MIN", 2.0)  # handoff 979 has its own test
    from datetime import datetime, timezone
    assert (rating.DTD_MORNING_MID, rating.DTD_MORNING_K) == (0.75, 0.4)
    monkeypatch.setattr(rating, "dfo_in_lines_floor", lambda b: 0.0)
    monkeypatch.setattr(rating, "DTD_IN_REPORTER_LINES_FLOOR", 0.0)  # 954's floor has its own test
    monkeypatch.setattr(rating.Model, "dress_logit", lambda self, f: 0.5)  # a chance well under 0.75
    monkeypatch.setattr(rating, "BOOST_WEEK_W", 0.0)

    def run(k, hour=11, injury="DAY_TO_DAY", start="2026-10-09T23:00:00Z", dfo=False, news=None, src="Jane Reporter"):
        monkeypatch.setattr(rating, "DTD_MORNING_K", k)
        monkeypatch.setattr(rating, "utcnow", lambda: datetime(2026, 10, 9, hour, tzinfo=timezone.utc))
        p = dict(espn(101, "Auston Matthews", "TOR", "C", injury=injury), dfo_out=dfo, dfo_src=src,
                 **({"today_start": start} if start else {}))
        return rate(monkeypatch, tmp_path, [p], **({"dfo_news": news} if news else {}))["Auston Matthews"]
    on, off = run(0.4), run(1.0)
    midday, midday_off = run(0.4, hour=17), run(1.0, hour=17)
    assert midday["cr_dress_next"] > midday_off["cr_dress_next"] + 0.01  # every run before the game (943)
    q = off["cr_dress_next"]
    assert 0.001 < q < 0.6, "the fake day-to-day skater should start well under 0.75"
    assert on["cr_dress_next"] == pytest.approx(0.75 + 0.4 * (q - 0.75), abs=0.006)
    assert on["cr_why"]["dtd_morning"] == pytest.approx(on["cr_dress_next"] - q, abs=0.006)
    assert on["cr_games"] == pytest.approx(off["cr_games"] + on["cr_dress_next"] - q, abs=0.02)
    assert on["cr"] == pytest.approx(on["cr_fpg"] * on["cr_games"], abs=0.02)
    for kw in ({"src": "Last Game (Oct 8)"}, {"src": "Last Game (Oct 8)", "hour": 17}, {"dfo": None}, {"dfo": True}, {"start": None}, {"injury": "OUT"}, {"injury": None}):
        assert run(0.4, **kw)["cr_dress_next"] == pytest.approx(run(1.0, **kw)["cr_dress_next"], abs=1e-9), kw
    news = {"fetched": "2026-10-09T10:30Z", "injuries": {}, "roster-moves": {},
            "line-matches": {"1": {"ts": "2026-10-09T10:00:00", "lc": "out"}}}
    called = run(0.4, news=news)
    assert called["cr_dress_next"] <= 0.05 and "dtd_morning" not in called["cr_why"]  # Daily Faceoff's call keeps its number
    monkeypatch.setattr(rating, "DTD_MORNING_K", 0.4)
    assert rating.DTD_MORNING_MID + 0.4 * (0.9 - rating.DTD_MORNING_MID) < 0.9  # a lift only: 0.9 would stay 0.9


def test_day_to_day_who_played_last_game_shaded_tonight(monkeypatch, tmp_path):
    """Handoff 979 (findings 5543): an ESPN day-to-day skater who dressed his team's last game, shown .5+ for a game today,
    has that game's odds x e^-0.75 after every floor; Daily Faceoff's firm return / in call, no game today, under .5,
    one who sat the last game and another status keep the number."""
    from datetime import datetime, timezone
    assert rating.DTD_PLAYED_LAST_LOGIT == -0.75 and rating.DTD_PLAYED_LAST_MIN == 0.5
    monkeypatch.setattr(rating, "utcnow", lambda: datetime(2026, 10, 9, 17, tzinfo=timezone.utc))

    def run(shift, injury="DAY_TO_DAY", start="2026-10-09T23:00:00Z", news=None, lo=0.5, **kw):
        monkeypatch.setattr(rating, "DTD_PLAYED_LAST_LOGIT", shift)
        monkeypatch.setattr(rating, "DTD_PLAYED_LAST_MIN", lo)
        p = dict(espn(101, "Auston Matthews", "TOR", "C", injury=injury), **({"today_start": start} if start else {}), **kw)
        return rate(monkeypatch, tmp_path, [p], **({"dfo_news": news} if news else {}))["Auston Matthews"]
    on, off = run(-0.75), run(0.0)
    q = off["cr_dress_next"]
    assert off["sat_last"] is False and q >= 0.5, "the fake day-to-day skater played the last game and shows .5+"
    want = q * math.exp(-0.75) / (1 - q + q * math.exp(-0.75))
    assert on["cr_dress_next"] == pytest.approx(want, abs=0.006)
    assert on["cr_why"]["dtd_played_last"] == pytest.approx(q - on["cr_dress_next"], abs=0.011)
    assert on["cr_games"] == pytest.approx(off["cr_games"] - (q - on["cr_dress_next"]), abs=0.02)
    assert on["cr"] == pytest.approx(on["cr_fpg"] * on["cr_games"], abs=0.02)
    for kw in ({"start": None}, {"injury": "OUT"}, {"injury": None}, {"lo": 0.999}):
        a, b = run(-0.75, **kw), run(0.0, **kw)
        assert a["cr_dress_next"] == pytest.approx(b["cr_dress_next"], abs=1e-9) and "dtd_played_last" not in a["cr_why"], kw
    news = {"fetched": "2026-10-09T10:30Z", "injuries": {}, "roster-moves": {},
            "line-matches": {"1": {"ts": "2026-10-09T10:00:00", "lc": "in"}}}
    called = run(-0.75, news=news)
    assert called["cr_why"].get("line_change") == "in" and "dtd_played_last" not in called["cr_why"]  # DFO's firm call keeps its number


def test_day_to_day_who_played_last_game_shaded_the_day_before(monkeypatch, tmp_path):
    """Handoff 980 (findings 5547): the same shade the day before, his team idle today and playing tomorrow, on runs from
    noon ET; a morning run, a team with no game tomorrow and one who sat the last game keep the number."""
    from datetime import datetime, timezone
    assert rating.DTD_DAY_BEFORE_HOUR == 12
    monkeypatch.setattr(rating, "DTD_PLAYED_LAST_MIN", 0.01)  # the fake skater's chance tomorrow is under .5
    news = {"fetched": "2026-10-10T10:30Z", "roster-moves": {}, "injuries": {}}

    def run(shift, day=10, hour=21, injury="DAY_TO_DAY"):
        monkeypatch.setattr(rating, "DTD_PLAYED_LAST_LOGIT", shift)
        monkeypatch.setattr(rating, "utcnow", lambda: datetime(2026, 10, day, hour, tzinfo=timezone.utc))
        p = espn(101, "Auston Matthews", "TOR", "C", injury=injury, games_left=1)
        fake = FakeSession()
        monkeypatch.setattr(rating.requests, "Session", lambda: fake)
        (tmp_path / "injury_log.jsonl").unlink(missing_ok=True)
        monkeypatch.setattr(rating, "INJURY_LOG", tmp_path / "injury_log.jsonl")
        rating.add_ratings([p], 2027, date(2026, 10, day), MONDAY, [], dfo_news=news)
        return p
    on, off = run(-0.75), run(0.0)  # 5 PM ET Oct 10: TOR idle, plays Oct 11
    q = off["cr_dress_next"]
    assert off["sat_last"] is False and 0.01 < q < 1
    assert on["cr_dress_next"] == pytest.approx(q * math.exp(-0.75) / (1 - q + q * math.exp(-0.75)), abs=0.006)
    assert on["cr_why"]["dtd_played_last"] == pytest.approx(q - on["cr_dress_next"], abs=0.011)
    assert on["cr"] == pytest.approx(on["cr_fpg"] * on["cr_games"], abs=0.02)
    for kw in ({"hour": 15}, {"injury": None}):  # 11 AM ET: the morning's number was right (980)
        a, b = run(-0.75, **kw), run(0.0, **kw)
        assert a["cr_dress_next"] == pytest.approx(b["cr_dress_next"], abs=1e-9) and "dtd_played_last" not in a["cr_why"], kw


def test_day_to_day_in_reporter_lines_floored(monkeypatch, tmp_path):
    """Handoff 954 (findings 4974): an ESPN day-to-day skater in a reporter's or DFO Projections' fresh lines shows at least
    0.75 for that game, on game day and the day before when his team is idle today; a 'Last Game' copy, no source, out of
    the lines, a team that plays today with no game in sight, or another status keep the number."""
    monkeypatch.setattr(rating, "DTD_NEXT_FLOOR", 0.0)  # the day-to-day floor (985) is tested on its own
    monkeypatch.setattr(rating, "DTD_PLAYED_LAST_MIN", 2.0)  # handoff 979 has its own test
    from datetime import datetime, timezone
    assert rating.DTD_IN_REPORTER_LINES_FLOOR == 0.75
    monkeypatch.setattr(rating, "dfo_in_lines_floor", lambda b: 0.0)
    monkeypatch.setattr(rating.Model, "dress_logit", lambda self, f: 0.2)  # a chance well under 0.75
    monkeypatch.setattr(rating, "BOOST_WEEK_W", 0.0)
    news = {"fetched": "2026-10-10T20:30Z", "roster-moves": {}, "injuries": {}}

    def run(floor, injury="DAY_TO_DAY", dfo=False, src="Jane Reporter", day=10, today_start=None):
        monkeypatch.setattr(rating, "DTD_IN_REPORTER_LINES_FLOOR", floor)
        monkeypatch.setattr(rating, "utcnow", lambda: datetime(2026, 10, day, 21 if not today_start else 11, tzinfo=timezone.utc))
        p = dict(espn(101, "Auston Matthews", "TOR", "C", injury=injury, games_left=1), dfo_out=dfo, dfo_src=src,
                 **({"today_start": today_start} if today_start else {}))
        fake = FakeSession()
        monkeypatch.setattr(rating.requests, "Session", lambda: fake)
        (tmp_path / "injury_log.jsonl").unlink(missing_ok=True)
        monkeypatch.setattr(rating, "INJURY_LOG", tmp_path / "injury_log.jsonl")
        rating.add_ratings([p], 2027, date(2026, 10, day), MONDAY, [], dfo_news=news)
        return p
    on, off = run(0.75), run(0.0)  # the day before (Oct 10, team idle, plays Oct 11)
    q = off["cr_dress_next"]
    assert 0.001 < q < 0.6, "the fake day-to-day skater should start well under the floor"
    assert on["cr_dress_next"] == pytest.approx(0.75, abs=0.006)
    assert on["cr_why"]["dtd_in_lines_tomorrow"] == pytest.approx(0.75 - q, abs=0.011)
    assert "dtd_in_lines_tomorrow" not in off["cr_why"] and "dtd_morning" not in on["cr_why"]
    assert on["cr_games"] == pytest.approx(off["cr_games"] + 0.75 - q, abs=0.02)
    assert on["cr"] == pytest.approx(on["cr_fpg"] * on["cr_games"], abs=0.02)
    gd_on, gd_off = run(0.75, day=9, today_start="2026-10-09T23:00:00Z"), run(0.0, day=9, today_start="2026-10-09T23:00:00Z")
    assert gd_off["cr_dress_next"] < 0.75 - 0.01 and gd_on["cr_dress_next"] == pytest.approx(0.75, abs=0.006)  # game day
    assert gd_on["cr_why"]["dtd_morning"] == pytest.approx(0.75 - gd_off["cr_dress_next"] + gd_off["cr_why"].get("dtd_morning", 0), abs=0.011)
    for kw in ({"src": "Last Game (Oct 9)"}, {"src": ""}, {"dfo": True}, {"dfo": None}, {"injury": "OUT"}, {"injury": None}, {"day": 9}):
        assert run(0.75, **kw)["cr_dress_next"] == pytest.approx(run(0.0, **kw)["cr_dress_next"], abs=1e-9), kw


def test_daily_faceoff_item_older_than_last_weeks_game_ignored(monkeypatch, tmp_path):
    """Handoff 955 (findings 5119): "newer than his last game" needs his last game's start even when that game is outside
    this week's schedule (Mondays): a "left" item posted before a game he then played no longer caps his next game, with
    the start from fetch's every-game starts or, failing that, 23:00 UTC on its date; one posted after it still does."""
    from datetime import datetime, timezone
    monkeypatch.setattr(rating, "utcnow", lambda: datetime(2026, 10, 9, 11, tzinfo=timezone.utc))
    monkeypatch.setattr(rating, "BOOST_WEEK_W", 0.0)  # the boosted Week model reads injury items its own way (413)

    def run(ts=None, starts=None):
        news = {"fetched": "2026-10-09T10:30Z", "roster-moves": {}, "general": {},
                "injuries": {"1": {"ts": ts, "left": True}} if ts else {}}
        p = espn(101, "Auston Matthews", "TOR", "C")
        # he played every past game, the last on Oct 7; this week's schedule gives only the coming games' starts
        fake = FakeSession(starts={"2026-10-09": "2026-10-09T23:00:00Z", "2026-10-11": "2026-10-11T23:00:00Z"})
        monkeypatch.setattr(rating.requests, "Session", lambda: fake)
        (tmp_path / "injury_log.jsonl").unlink(missing_ok=True)
        monkeypatch.setattr(rating, "INJURY_LOG", tmp_path / "injury_log.jsonl")
        # a goalie first: the goalie loop reuses the name `starts` for a float (the first try crashed the rating)
        rating.add_ratings([espn(111, "Joseph Woll", "TOR", "G"), p], 2027, date(2026, 10, 9), MONDAY, [], dfo_news=news,
                           starts=starts)
        assert "cr" in p, "the rating ran"
        return p
    base = run()["cr_dress_next"]
    assert base > 0.5
    stale = run("2026-10-07T20:00:00")  # before his Oct 7 game (23:00 UTC when no start is known)
    assert stale["cr_dress_next"] == pytest.approx(base, abs=1e-9) and not stale["cr_why"].get("lc")
    early = run("2026-10-07T20:00:00", starts={("TOR", "2026-10-07"): "2026-10-07T19:00:00Z"})  # a matinee: posted in it
    assert early["cr_dress_next"] <= rating.LEFT_GAME_CAPS[0] + 1e-9
    assert run("2026-10-08T03:00:00")["cr_dress_next"] <= rating.LEFT_GAME_CAPS[0] + 1e-9  # after that game: still a cap


def test_healthy_scratch_left_out_of_midday_lines_capped(monkeypatch, tmp_path):
    """Handoff 942 (findings 4954): a healthy skater who sat his team's last game and is left out of the day's fresh lines
    for a game today is capped at DFO_ABSENT_TODAY_CAP from 16:30 UTC when a reporter or DFO Projections posted the lines;
    a 'Last Game' copy, a morning run or being in the lines keeps his number."""
    from datetime import datetime, timezone
    monkeypatch.setattr(rating, "SCRATCH_ABSENT_LOGIT", 0.0)  # 818's own shift aside, so the chance starts over the cap
    monkeypatch.setattr(rating, "dfo_in_lines_floor", lambda b: 0.0)

    def run(hour=17, dfo=True, src="Jane Reporter"):
        monkeypatch.setattr(rating, "utcnow", lambda: datetime(2026, 10, 9, hour, tzinfo=timezone.utc))
        monkeypatch.setattr(rating.requests, "Session", lambda: FakeSession(missed={1: {len(PAST) - 1}}))
        p = dict(espn(101, "Auston Matthews", "TOR", "C"), today_start="2026-10-09T23:00:00Z", dfo_out=dfo, dfo_src=src)
        rating.add_ratings([p], 2027, TODAY, MONDAY, [])
        return p
    copy = run(src="Last Game (Oct 8)")
    assert copy["cr_dress_next"] > rating.DFO_ABSENT_TODAY_CAP + 0.05, "the fake scratch should start over the cap"
    capped = run()
    assert capped["cr_dress_next"] <= rating.DFO_ABSENT_TODAY_CAP + 1e-9
    assert capped["cr"] == pytest.approx(capped["cr_fpg"] * capped["cr_games"], abs=0.02)
    assert run(src="DFO Projections")["cr_dress_next"] <= rating.DFO_ABSENT_TODAY_CAP + 1e-9
    assert run(hour=11)["cr_dress_next"] > rating.DFO_ABSENT_TODAY_CAP + 0.05  # morning lines: left alone
    assert run(dfo=False)["cr_dress_next"] > rating.DFO_ABSENT_TODAY_CAP + 0.05


def test_untagged_goalie_start_capped(monkeypatch):
    """Handoffs 944, 945 (findings 4960, 4962): a game Daily Faceoff hasn't tagged him Confirmed or Likely for shows at most
    UNTAGGED_START_CAP (UNTAGGED_ONE_DAY_OFF_CAP after the team's one day off, no cap on night 2 of a back-to-back), the cut
    going to his partner and the team-night total kept; Confirmed and Likely tags keep theirs."""
    assert (rating.UNTAGGED_START_CAP, rating.UNTAGGED_ONE_DAY_OFF_CAP) == (0.85, 0.75)
    hist = [(f"2026-10-{d:02d}", 1 if i % 10 else 2) for i, d in enumerate(range(1, 21))]  # no. 1 started 18 of 20

    def run(caps, dates, **kw):
        monkeypatch.setattr(rating, "UNTAGGED_START_CAP", caps[0])
        monkeypatch.setattr(rating, "UNTAGGED_ONE_DAY_OFF_CAP", caps[1])
        nights = {}
        rating.goalie_starts(rating.Model(), "TOR", [1, 2], {"TOR": hist}, {1: 60, 2: 10}, dates, date.fromisoformat(dates[0]),
                             by_date=nights, **kw)
        return nights
    for d, c in (("2026-10-22", 0.75), ("2026-10-23", 0.85)):  # the team's 1 day off, then 2
        off, on = run((1.0, 1.0), [d]), run((0.85, 0.75), [d])
        assert off[1][d] > 0.87, "the fake no. 1 should start over the caps"
        assert on[1][d] == pytest.approx(c)
        assert on[1][d] + on[2][d] == pytest.approx(off[1][d] + off[2][d])
        assert run((0.85, 0.75), [d], confirmed={d: 1})[1][d] == 1.0
        assert run((0.85, 0.75), [d], likely_dfo={d: 1})[1][d] > 0.87
    b2b = ["2026-10-21"]  # night 2 after the Oct 20 game: no cap
    assert run((0.85, 0.75), b2b)[1][b2b[0]] == pytest.approx(run((1.0, 1.0), b2b)[1][b2b[0]])


def test_untagged_change_goalie_one_day_off_gets_wider_cap(monkeypatch):
    """Handoff 982 (findings 5631): after the team's one day off, an untagged goalie who did NOT start the team's last game
    is capped at UNTAGGED_CHANGE_ONE_DAY_CAP (.85), not UNTAGGED_ONE_DAY_OFF_CAP (.75); one who started it keeps .75; the
    team-night total is kept."""
    assert rating.UNTAGGED_CHANGE_ONE_DAY_CAP == 0.85
    base = [(f"2026-10-{d:02d}", 1 if i % 10 else 2) for i, d in enumerate(range(1, 20))]  # no. 1 started most

    def run(last, change_cap, caps=(0.85, 0.75)):
        monkeypatch.setattr(rating, "UNTAGGED_START_CAP", caps[0])
        monkeypatch.setattr(rating, "UNTAGGED_ONE_DAY_OFF_CAP", caps[1])
        monkeypatch.setattr(rating, "UNTAGGED_CHANGE_ONE_DAY_CAP", change_cap)
        nights, d = {}, "2026-10-22"  # one day off after the Oct 20 game
        rating.goalie_starts(rating.Model(), "TOR", [1, 2], {"TOR": base + [("2026-10-20", last)]}, {1: 60, 2: 10}, [d],
                             date.fromisoformat(d), by_date=nights)
        return nights[1][d], nights[1][d] + nights[2][d]
    free, tot = run(2, 1.0, caps=(1.0, 1.0))
    assert free > 0.86, "the fake no. 1 should start over .85 after his partner's start"
    chg, chg_tot = run(2, 0.85)
    assert chg == pytest.approx(0.85) and chg_tot == pytest.approx(tot)
    assert run(2, 0.75)[0] == pytest.approx(0.75)  # the old rule
    assert run(1, 0.85)[0] == pytest.approx(0.75)  # a repeat keeps .75


def test_day_to_day_left_out_of_reporter_lines_scaled(monkeypatch, tmp_path):
    """Handoff 948 (findings 4966): an ESPN day-to-day skater left out of a reporter's or DFO Projections' fresh lines has
    his next game x 0.75 on every run; a 'Last Game' copy, in the lines, no lines, another status or Daily Faceoff's own
    call keep the number."""
    monkeypatch.setattr(rating, "DTD_PLAYED_LAST_MIN", 2.0)  # handoff 979 has its own test
    from datetime import datetime, timezone
    assert rating.DTD_OUT_OF_REPORTER_LINES == 0.75
    monkeypatch.setattr(rating.Model, "dress_logit", lambda self, f: 0.5)
    monkeypatch.setattr(rating, "BOOST_WEEK_W", 0.0)
    monkeypatch.setattr(rating, "DTD_MORNING_K", 1.0)  # the in-lines lift (940) has its own test

    def run(scale, hour=11, injury="DAY_TO_DAY", dfo=True, src="Jane Reporter", news=None, start="2026-10-09T23:00:00Z"):
        monkeypatch.setattr(rating, "DTD_OUT_OF_REPORTER_LINES", scale)
        monkeypatch.setattr(rating, "utcnow", lambda: datetime(2026, 10, 9, hour, tzinfo=timezone.utc))
        p = dict(espn(101, "Auston Matthews", "TOR", "C", injury=injury), dfo_out=dfo, dfo_src=src,
                 **({"today_start": start} if start else {}))
        return rate(monkeypatch, tmp_path, [p], **({"dfo_news": news} if news else {}))["Auston Matthews"]
    for hour in (11, 17, 22):
        on, off = run(0.75, hour=hour), run(1.0, hour=hour)
        q = off["cr_dress_next"]
        assert q > 0.05
        assert on["cr_dress_next"] == pytest.approx(0.75 * q, abs=0.006), hour
        assert on["cr_why"]["dtd_absent"] == pytest.approx(q - on["cr_dress_next"], abs=0.006)
        assert on["cr_games"] == pytest.approx(off["cr_games"] - (q - on["cr_dress_next"]), abs=0.02)
        assert on["cr"] == pytest.approx(on["cr_fpg"] * on["cr_games"], abs=0.02)
    assert run(0.75, src="DFO Projections")["cr_dress_next"] < run(1.0, src="DFO Projections")["cr_dress_next"] - 0.01
    for kw in ({"src": "Last Game (Oct 8)"}, {"src": ""}, {"dfo": False}, {"dfo": None}, {"injury": "OUT"}, {"injury": None}):
        assert run(0.75, **kw)["cr_dress_next"] == pytest.approx(run(1.0, **kw)["cr_dress_next"], abs=1e-9), kw
    news = {"fetched": "2026-10-09T10:30Z", "injuries": {}, "roster-moves": {},
            "line-matches": {"1": {"ts": "2026-10-09T10:00:00", "lc": "in"}}}
    assert run(0.75, news=news)["cr_dress_next"] == pytest.approx(run(1.0, news=news)["cr_dress_next"], abs=1e-9)


def test_ir_left_out_of_reporter_lines_day_before_scaled(monkeypatch, tmp_path):
    """Handoff 949 (findings 4967): an ESPN IR skater whose team is idle today and plays tomorrow, left out of a reporter's
    or DFO Projections' fresh lines, has tomorrow's game x 0.6; a 'Last Game' copy, in the lines, another status, or a
    team that plays today keep the number."""
    from datetime import datetime, timezone
    assert rating.IR_OUT_OF_REPORTER_LINES_TOMORROW == 0.6
    fake = lambda: FakeSession(missed={1: {len(PAST) - 1}})
    base_news = {"fetched": "2026-10-10T20:30Z", "roster-moves": {}, "injuries": {}}

    def run(scale, injury="INJURY_RESERVE", dfo=True, src="Jane Reporter", day=10):
        monkeypatch.setattr(rating, "IR_OUT_OF_REPORTER_LINES_TOMORROW", scale)
        monkeypatch.setattr(rating, "utcnow", lambda: datetime(2026, 10, day, 21, tzinfo=timezone.utc))
        p = dict(espn(101, "Auston Matthews", "TOR", "C", injury=injury, games_left=1), dfo_out=dfo, dfo_src=src)
        monkeypatch.setattr(rating.requests, "Session", lambda: fake())
        monkeypatch.setattr(rating, "INJURY_LOG", tmp_path / "injury_log.jsonl")
        rating.add_ratings([p], 2027, date(2026, 10, day), MONDAY, [], dfo_news=base_news)
        return p
    on, off = run(0.6), run(1.0)
    q = off["cr_dress_next"]
    assert q > 0.05
    assert on["cr_dress_next"] == pytest.approx(0.6 * q, abs=0.006)
    assert on["cr_why"]["ir_absent_tomorrow"] == pytest.approx(q - on["cr_dress_next"], abs=0.006)
    assert on["cr_games"] == pytest.approx(off["cr_games"] - (q - on["cr_dress_next"]), abs=0.02)
    assert on["cr"] == pytest.approx(on["cr_fpg"] * on["cr_games"], abs=0.02)
    for kw in ({"src": "Last Game (Oct 9)"}, {"src": ""}, {"dfo": False}, {"dfo": None}, {"injury": "DAY_TO_DAY"},
               {"day": 9}):  # Oct 9 is a TOR game day
        assert run(0.6, **kw)["cr_dress_next"] == pytest.approx(run(1.0, **kw)["cr_dress_next"], abs=1e-9), kw


def test_regular_left_out_of_reporter_lines_day_before_scaled(monkeypatch, tmp_path):
    """Handoff 951 (findings 4969): a healthy skater who played his team's last game, his team idle today and playing
    tomorrow, left out of a reporter's or DFO Projections' fresh lines, has tomorrow's game x 0.5; a 'Last Game' copy, in
    the lines, an injury listing, sitting the last game or a team that plays today keep the number."""
    from datetime import datetime, timezone
    assert rating.REG_OUT_OF_REPORTER_LINES_TOMORROW == 0.5
    base_news = {"fetched": "2026-10-10T20:30Z", "roster-moves": {}, "injuries": {}}

    def run(scale, injury=None, dfo=True, src="Jane Reporter", day=10, sat=False):
        monkeypatch.setattr(rating, "REG_OUT_OF_REPORTER_LINES_TOMORROW", scale)
        monkeypatch.setattr(rating, "utcnow", lambda: datetime(2026, 10, day, 21, tzinfo=timezone.utc))
        p = dict(espn(101, "Auston Matthews", "TOR", "C", injury=injury, games_left=1), dfo_out=dfo, dfo_src=src)
        fake = FakeSession(missed={1: {len(PAST) - 1}} if sat else {})
        monkeypatch.setattr(rating.requests, "Session", lambda: fake)
        (tmp_path / "injury_log.jsonl").unlink(missing_ok=True)
        monkeypatch.setattr(rating, "INJURY_LOG", tmp_path / "injury_log.jsonl")
        rating.add_ratings([p], 2027, date(2026, 10, day), MONDAY, [], dfo_news=base_news)
        return p
    on, off = run(0.5), run(1.0)
    q = off["cr_dress_next"]
    assert off["sat_last"] is False and q > 0.2
    assert on["cr_dress_next"] == pytest.approx(0.5 * q, abs=0.006)
    assert on["cr_why"]["reg_absent_tomorrow"] == pytest.approx(q - on["cr_dress_next"], abs=0.011)
    assert on["cr_games"] == pytest.approx(off["cr_games"] - (q - on["cr_dress_next"]), abs=0.02)
    assert on["cr"] == pytest.approx(on["cr_fpg"] * on["cr_games"], abs=0.02)
    for kw in ({"src": "Last Game (Oct 9)"}, {"src": ""}, {"dfo": False}, {"dfo": None}, {"injury": "DAY_TO_DAY"},
               {"sat": True}, {"day": 9}):
        assert run(0.5, **kw)["cr_dress_next"] == pytest.approx(run(1.0, **kw)["cr_dress_next"], abs=1e-9), kw


def test_regular_left_out_of_reporter_lines_on_a_morning_run_halved(monkeypatch, tmp_path):
    """Handoff 952 (findings 4972): before 16:30 UTC a regular (no ESPN status, played the last game) whom a reporter's or
    DFO Projections' lines leave out of tonight's game gets his chance x 0.5 instead of the 0.15 cap; a 'Last Game' copy,
    or no source, keeps the cap; from 16:30 UTC the cap applies whatever the source."""
    from datetime import datetime, timezone

    def run(src="Jane Reporter", hour=11, dfo=True):
        monkeypatch.setattr(rating, "utcnow", lambda: datetime(2026, 10, 9, hour, tzinfo=timezone.utc))
        p = dict(espn(101, "Auston Matthews", "TOR", "C"), today_start="2026-10-09T23:00:00Z", dfo_out=dfo, dfo_src=src)
        return rate(monkeypatch, tmp_path, [p])["Auston Matthews"]
    q = run(dfo=None)["cr_dress_next"]
    assert q > 0.5
    rep = run()
    assert rep["sat_last"] is False
    assert rep["cr_dress_next"] == pytest.approx(rating.REG_OUT_OF_REPORTER_LINES_TOMORROW * q, abs=0.006)
    assert rep["cr_why"]["reg_absent_morning"] == pytest.approx(q - rep["cr_dress_next"], abs=0.011)
    assert rep["cr"] == pytest.approx(rep["cr_fpg"] * rep["cr_games"], abs=0.02)
    assert run(src="DFO Projections")["cr_dress_next"] == pytest.approx(rep["cr_dress_next"], abs=1e-9)
    for kw in ({"src": "Last Game (Oct 8)"}, {"src": ""}, {"hour": 17}, {"src": "Last Game (Oct 8)", "hour": 17}):
        r = run(**kw)
        cap = rating.DFO_ABSENT_PLAYED_CAP  # played his team's last game (handoffs 964, 974)
        assert r["cr_dress_next"] <= cap + 1e-9 and "reg_absent_morning" not in r["cr_why"], kw


def test_in_reporter_lines_day_before_floored(monkeypatch, tmp_path):
    """Handoff 953 (findings 4973): a healthy skater in a reporter's or DFO Projections' fresh lines, his team idle today
    and playing tomorrow, gets at least 0.9 for tomorrow's game; a 'Last Game' copy, out of the lines, an injury listing
    or a team that plays today keep the number."""
    from datetime import datetime, timezone
    assert rating.IN_REPORTER_LINES_TOMORROW_FLOOR == 0.9
    base_news = {"fetched": "2026-10-10T20:30Z", "roster-moves": {}, "injuries": {}}
    monkeypatch.setattr(rating.Model, "dress_logit", lambda self, f: 0.2)  # a depth player, well under 0.9
    monkeypatch.setattr(rating, "dfo_in_lines_floor", lambda b: 0.0)
    monkeypatch.setattr(rating, "BOOST_WEEK_W", 0.0)

    def run(floor, injury=None, dfo=False, src="Jane Reporter", day=10):
        monkeypatch.setattr(rating, "IN_REPORTER_LINES_TOMORROW_FLOOR", floor)
        monkeypatch.setattr(rating, "utcnow", lambda: datetime(2026, 10, day, 21, tzinfo=timezone.utc))
        p = dict(espn(101, "Auston Matthews", "TOR", "C", injury=injury, games_left=1), dfo_out=dfo, dfo_src=src)
        fake = FakeSession()
        monkeypatch.setattr(rating.requests, "Session", lambda: fake)
        (tmp_path / "injury_log.jsonl").unlink(missing_ok=True)
        monkeypatch.setattr(rating, "INJURY_LOG", tmp_path / "injury_log.jsonl")
        rating.add_ratings([p], 2027, date(2026, 10, day), MONDAY, [], dfo_news=base_news)
        return p
    on, off = run(0.9), run(0.0)
    q = off["cr_dress_next"]
    assert 0.001 < q < 0.85, "the fake skater should start well under the floor"
    assert on["cr_dress_next"] == pytest.approx(0.9, abs=0.006)
    assert on["cr_why"]["in_lines_tomorrow"] == pytest.approx(0.9 - q, abs=0.011)
    assert on["cr_games"] == pytest.approx(off["cr_games"] + 0.9 - q, abs=0.02)
    assert on["cr"] == pytest.approx(on["cr_fpg"] * on["cr_games"], abs=0.02)
    for kw in ({"src": "Last Game (Oct 9)"}, {"src": ""}, {"dfo": True}, {"dfo": None}, {"injury": "DAY_TO_DAY"}, {"day": 9}):
        assert run(0.9, **kw)["cr_dress_next"] == pytest.approx(run(0.0, **kw)["cr_dress_next"], abs=1e-9), kw


@pytest.mark.parametrize("status", ["OUT", "INJURY_RESERVE"])
def test_out_or_ir_capped_tonight_on_an_afternoon_run(monkeypatch, tmp_path, status):
    """Handoff 967 (findings 5370): ESPN OUT or IR on a run at 2 PM ET or later, his game tonight still ahead: tonight at
    most LATE_OUT_IR_CAP, past every news floor; in Daily Faceoff's lines at most OUT_IR_IN_LINES_NEXT[1]; a firm return
    call, a morning run and a later game keep theirs."""
    from datetime import datetime, timezone
    assert rating.LATE_OUT_IR_CAP == 0.02 and rating.LATE_HOUR_ET == 14
    fake = lambda: FakeSession(missed={1: {len(PAST) - 1}})
    base_news = {"fetched": "2026-10-09T15:30Z", "roster-moves": {}, "injuries": {}}
    prac = {**base_news, "recent": {"1": [{"ts": "2026-10-09T15:00:00", "cat": "inj", "f": ["full"]}]}}

    def run(hour, dfo_out=None, news=base_news, start="2026-10-09T23:00:00Z", src="Jane Reporter"):
        monkeypatch.setattr(rating, "utcnow", lambda: datetime(2026, 10, 9, hour, tzinfo=timezone.utc))  # EDT: UTC-4
        p = dict(espn(101, "Auston Matthews", "TOR", "C", injury=status), dfo_out=dfo_out, dfo_src=src,
                 **({"today_start": start} if start else {}))
        return rate(monkeypatch, tmp_path, [p], fake=fake(), dfo_news={**news, "fetched": f"2026-10-09T{hour - 1}:30Z"})["Auston Matthews"]
    noon, late = run(17, dfo_out=False, news=prac), run(19, dfo_out=False, news=prac)
    assert noon["cr_dress_next"] >= rating.OUT_IR_IN_LINES_NEXT[0] - 0.005  # 12-1 PM ET: the practising floor holds
    assert late["cr_dress_next"] == pytest.approx(rating.OUT_IR_IN_LINES_NEXT[1], abs=0.005)
    assert late["cr_why"]["late_cap"] == {"cap": rating.OUT_IR_IN_LINES_NEXT[1]}
    assert late["cr"] == pytest.approx(late["cr_fpg"] * late["cr_games"], abs=0.02)
    assert late["cr_games"] - late["cr_dress_next"] == pytest.approx(noon["cr_games"] - noon["cr_dress_next"], abs=0.03)
    copy = run(19, dfo_out=False, news=prac, src="Last Game (Oct 8)")  # handoff 969: a copy of the last lines isn't news
    assert copy["cr_dress_next"] <= rating.LATE_OUT_IR_CAP + 1e-9 and copy["cr_why"]["late_cap"] == {"cap": 0.02}
    off = run(19)
    assert off["cr_dress_next"] <= rating.LATE_OUT_IR_CAP + 1e-9 and off["cr_why"]["late_cap"] == {"cap": 0.02}
    assert "late_cap" not in run(17)["cr_why"] and "late_cap" not in run(19, start=None)["cr_why"]
    firm = {**base_news, "injuries": {"1": {"ts": "2026-10-09T18:00:00", "firm": True}}}
    back = run(19, dfo_out=False, news=firm)
    assert back["cr_why"].get("line_change") == "return" and "late_cap" not in back["cr_why"]
    assert back["cr_dress_next"] > 0.5


def test_ir_game_day_cap_follows_the_run_time(monkeypatch, tmp_path):
    """Handoff 968 (findings 5374): an IR skater's game-day cap is .05 before 11 AM ET, .03 until 2 PM ET and
    IR_DAY_CAPS[0] after; a later game keeps the 1+ day caps."""
    from datetime import datetime, timezone
    assert rating.IR_TODAY_BY_HOUR == ((11, 0.05), (14, 0.03)) and rating.IR_DAY_CAPS[0] == 0.02
    monkeypatch.setattr(rating, "IR_RESTED_TODAY_CAP", 0.0)  # the rested-team lift (939) is its own rule

    def run(hour):  # Oct 9 is EDT: UTC-4
        monkeypatch.setattr(rating, "utcnow", lambda: datetime(2026, 10, 9, hour, tzinfo=timezone.utc))
        p = dict(espn(101, "Auston Matthews", "TOR", "C", injury="INJURY_RESERVE"), today_start="2026-10-09T23:00:00Z")
        return rate(monkeypatch, tmp_path, [p])["Auston Matthews"]
    got = [run(h)["cr_dress_next"] for h in (12, 14, 15, 17, 18, 21)]
    assert got == pytest.approx([0.05, 0.05, 0.03, 0.03, 0.02, 0.02], abs=0.001)


def test_day_to_day_next_game_floor(monkeypatch, tmp_path):
    """Handoffs 985/986 (findings 5715-5717): an ESPN day-to-day skater shown under .25 for his next game counts at least
    .25 there, last of all; left out of a named source's fresh Daily Faceoff lines, another status or no game keep the number."""
    from datetime import datetime, timezone
    assert rating.DTD_NEXT_FLOOR == 0.25
    monkeypatch.setattr(rating, "utcnow", lambda: datetime(2026, 10, 9, 17, tzinfo=timezone.utc))

    def run(floor, injury="DAY_TO_DAY", news=None, **kw):
        monkeypatch.setattr(rating, "DTD_NEXT_FLOOR", floor)
        p = dict(espn(101, "Auston Matthews", "TOR", "C", injury=injury), today_start="2026-10-09T23:00:00Z", **kw)
        return rate(monkeypatch, tmp_path, [p], **({"dfo_news": news} if news else {}))["Auston Matthews"]
    out = {"fetched": "2026-10-09T10:30Z", "injuries": {}, "roster-moves": {},
           "line-matches": {"1": {"ts": "2026-10-09T10:00:00", "lc": "out"}}}
    off = run(0.0, news=out)
    q = off["cr_dress_next"]
    assert 0.001 < q < 0.25, "Daily Faceoff's out call should put the fake day-to-day skater under .25"
    on = run(0.25, news=out)
    assert on["cr_dress_next"] == pytest.approx(0.25) and on["cr_why"]["dtd_floor"] == pytest.approx(0.25 - q, abs=0.011)
    assert on["cr_games"] == pytest.approx(off["cr_games"] + 0.25 - q, abs=0.02)
    assert on["cr"] == pytest.approx(on["cr_fpg"] * on["cr_games"], abs=0.02)
    for kw in ({"dfo_out": True, "dfo_src": "Jane Reporter"}, {"injury": "OUT"}):
        a, b = run(0.25, news=out, **kw), run(0.0, news=out, **kw)
        assert a["cr_dress_next"] == pytest.approx(b["cr_dress_next"], abs=1e-9) and "dtd_floor" not in a["cr_why"], kw
    a = run(0.25, news=out, dfo_out=True, dfo_src="Last Game (Oct 8)")  # a Last Game copy is not a fresh named source
    assert a["cr_dress_next"] >= 0.25


def test_back_to_back_pair_cap_keeps_the_night1_favourite_off_most_of_night2(monkeypatch):
    """Handoff 990: with both nights of a back-to-back ahead, the first night's favourite gets at most B2B_PAIR_CAP minus
    his first-night chance on night 2; his partners take the cut, the team total stays; a Likely or Confirmed night 2,
    or nights that aren't back to back, are left alone."""
    model = rating.Model()
    hist = [(f"2026-10-{d:02d}", 1 if i % 4 else 2) for i, d in enumerate(range(1, 21))]  # no. 1 starts 3 of 4

    def run(dates, cap=None, **kw):
        if cap is not None:
            monkeypatch.setattr(rating, "B2B_PAIR_CAP", cap)
        by = {}
        rating.goalie_starts(model, "TOR", [1, 2], {"TOR": hist}, {1: 50, 2: 32}, dates, date(2026, 10, 22), by_date=by, **kw)
        monkeypatch.undo()
        return by
    pair = ["2026-10-23", "2026-10-24"]
    off, on = run(pair, cap=9.0), run(pair)
    n1 = max(on, key=lambda g: on[g]["2026-10-23"])
    lim = max(0.0, rating.B2B_PAIR_CAP - on[n1]["2026-10-23"])
    assert on[n1]["2026-10-23"] == off[n1]["2026-10-23"]  # night 1 itself unchanged
    assert off[n1]["2026-10-24"] > lim and abs(on[n1]["2026-10-24"] - lim) < 1e-9
    other = 2 if n1 == 1 else 1
    assert on[other]["2026-10-24"] > off[other]["2026-10-24"]
    assert abs(sum(on[g]["2026-10-24"] for g in on) - sum(off[g]["2026-10-24"] for g in off)) < 1e-9
    # Daily Faceoff's Likely (or Confirmed) pick for night 2 keeps the model's numbers
    assert run(pair, likely_dfo={"2026-10-24": n1}) == run(pair, cap=9.0, likely_dfo={"2026-10-24": n1})
    assert run(pair, confirmed={"2026-10-24": n1}) == run(pair, cap=9.0, confirmed={"2026-10-24": n1})
    # a day off between the games: no pair
    apart = ["2026-10-23", "2026-10-25"]
    assert run(apart) == run(apart, cap=9.0)
