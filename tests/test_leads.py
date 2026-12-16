"""Daily Faceoff page parsing in leads.py, on a canned page."""
import json

import pytest

import leads


class Resp:
    def __init__(self, text):
        self.text = text

    def raise_for_status(self):
        pass


class FakeSession:
    def __init__(self, pages):
        self.pages = pages

    def get(self, url, timeout=None, **kw):
        for key, props in self.pages.items():
            if key in url:
                body = json.dumps({"props": {"pageProps": props}})
                return Resp(f'<html><script id="__NEXT_DATA__" type="application/json">{body}</script></html>')
        return Resp("<html>nothing here</html>")


@pytest.fixture(autouse=True)
def clear_teams():
    leads.NHL_TEAM.clear()
    yield
    leads.NHL_TEAM.clear()


def test_fetch_starters_maps_teams_and_both_sides():
    s = FakeSession({
        "line-combinations": {"sortedTeams": [{"name": "Toronto Maple Leafs", "shortName": "TOR"},
                                              {"name": "Nashville Predators", "shortName": "NAS"}]},
        "starting-goalies": {"date": "2026-10-09", "data": [{
            "homeTeamName": "Toronto Maple Leafs", "awayTeamName": "Nashville Predators",
            "homeGoalieName": "Anthony Stolarz", "awayGoalieName": "Juuse Saros",
            "homeNewsStrengthName": "Confirmed", "awayNewsStrengthName": "Likely", "dateGmt": "2026-10-09T23:00:00Z"}]},
    })
    from datetime import date
    out = leads.fetch_starters(s, date(2026, 10, 9))
    assert out["date"] == "2026-10-09"
    by_team = {g["team"]: g for g in out["games"]}
    assert by_team["TOR"]["goalie"] == "Anthony Stolarz" and by_team["TOR"]["status"] == "Confirmed" and by_team["TOR"]["home"]
    assert by_team["NSH"]["opp"] == "TOR" and by_team["NSH"]["status"] == "Likely"  # Daily Faceoff's NAS is the NHL's NSH


def test_new_team_list_and_starter_abbreviations():
    """Handoff 983: Daily Faceoff replaced the lineup page's sortedTeams (name, shortName) with nhlTeams (name, slug) on
    Dec 16 2026, leaving NHL_TEAM empty and every lineup and goalie pick unmatched. The name map and the starters page's
    own abbreviations fill in; a team list that maps too few teams, or starters with unknown teams, raise (the update then
    uses the last logged copy) instead of passing silently."""
    from datetime import date
    names = list(dict.fromkeys(leads.NHL_BY_NAME))
    teams = [{"slug": n.lower().replace(" ", "-"), "name": n} for n in names if n not in ("St. Louis Blues", "Utah Hockey Club")]
    assert len(teams) == 32 and len(set(leads.NHL_BY_NAME.values())) == 32
    game = {"homeTeamName": "Nashville Predators", "awayTeamName": "St Louis Blues", "homeGoalieName": "Juuse Saros",
            "awayGoalieName": "Jordan Binnington", "dateGmt": "2026-12-16T01:00:00Z"}
    s = FakeSession({"line-combinations": {"nhlTeams": teams}, "starting-goalies": {"date": "2026-12-16", "data": [game]}})
    by_team = {g["team"]: g for g in leads.fetch_starters(s, date(2026, 12, 16))["games"]}
    assert by_team["NSH"]["opp"] == "STL" and by_team["STL"]["goalie"] == "Jordan Binnington"
    assert len(leads.NHL_TEAM) == 32 and leads.NHL_TEAM["Utah Mammoth"] == "UTA"
    # no team list at all: the starters page's abbreviations still map
    leads.NHL_TEAM.clear()
    odd = dict(game, homeTeamName="Preds", awayTeamName="Blues", homeTeamAbbreviation="NAS", awayTeamAbbreviation="STL")
    s = FakeSession({"line-combinations": {}, "starting-goalies": {"date": "2026-12-16", "data": [odd]}})
    assert {g["team"] for g in leads.fetch_starters(s, date(2026, 12, 16))["games"]} == {"NSH", "STL"}
    # neither: raise, never a pick with team None
    leads.NHL_TEAM.clear()
    s = FakeSession({"line-combinations": {}, "starting-goalies": {"date": "2026-12-16", "data": [dict(game, homeTeamName="Preds")]}})
    with pytest.raises(ValueError):
        leads.fetch_starters(s, date(2026, 12, 16))
    with pytest.raises(ValueError):
        leads.load_teams(FakeSession({"line-combinations": {}}))


def test_page_without_data_raises():
    with pytest.raises(ValueError):
        leads.page_data(FakeSession({}), "https://example.com/x")


# The day-of log (data/log/*.json.gz) is scored against actual points weeks later (findings section 25),
# so its shape has to stay stable even though nothing reads it day to day.
LOG_KEYS = {"run_at", "starters", "errors", "odds", "injuries", "lineups", "players"}
LOG_PLAYER_KEYS = {"id", "nhl_id", "name", "team", "pos", "owner", "injury", "proj_ppg", "games", "games_left",
                   "cr", "cr_fpg", "cr_dress", "cr_games"}


def read_log(path):
    import gzip
    with gzip.open(path, "rt") as f:
        return json.load(f)


def test_write_log_records_feeds_and_survives_failures(monkeypatch, tmp_path):
    from datetime import datetime
    monkeypatch.setattr(leads, "LOG_DIR", tmp_path)
    monkeypatch.setattr(leads, "fetch_lineups", lambda s: {"TOR": {"players": [["Auston Matthews", "f1", None, False]]}})
    def down(s):
        raise ConnectionError("ESPN down")
    monkeypatch.setattr(leads, "fetch_injuries", down)
    players = [{"id": 1, "nhl_id": 8479318, "name": "Auston Matthews", "team": "TOR", "pos": "C", "owner": "other", "owned": 99.9,
                "injury": None, "proj_ppg": 4.1, "games": 4, "games_left": 2, "cr": 7.9, "cr_fpg": 4.0, "cr_dress": 0.98,
                "cr_games": 1.96, "cr_why": {"not": "logged"}}]
    leads.write_log(datetime(2026, 10, 9, 12, 30), players, [{"date": "2026-10-09", "games": []}], {"starters 2026-10-10": "x"},
                    None, odds={"games": []})
    (path,) = tmp_path.glob("*.json.gz")
    assert path.name == "2026-10-09-1230.json.gz"
    rec = read_log(path)
    assert LOG_KEYS - {"injuries"} <= set(rec)
    assert "ESPN down" in rec["errors"]["injuries"] and "starters 2026-10-10" in rec["errors"]
    assert set(rec["players"][0]) >= LOG_PLAYER_KEYS and "cr_why" not in rec["players"][0]
    # the per-game numbers for live grading (handoff 618); a goalie also logs tonight's start chance
    assert {"cr_dress_next", "cr_g_nights", "cr_season", "proj_gp", "sat_last", "today_start"} <= set(rec["players"][0])
    assert "p_today" not in rec["players"][0]


def test_latest_committed_log_has_the_scored_fields():
    from conftest import ROOT
    logs = sorted((ROOT / "data" / "log").glob("*.json.gz"))
    if not logs:
        pytest.skip("no logs yet")
    rec = read_log(logs[-1])
    assert LOG_KEYS <= set(rec), LOG_KEYS - set(rec)
    assert rec["players"] and LOG_PLAYER_KEYS <= set(rec["players"][0])


def test_league_log_keeps_only_league_fields():
    """Transactions and rosters for the manager simulation, without owner or account details."""
    tx = [{"id": "a1", "type": "FREEAGENT", "status": "EXECUTED", "teamId": 3, "scoringPeriodId": 4, "memberId": "{SECRET}",
           "items": [{"type": "ADD", "playerId": 10, "toTeamId": 3, "fromTeamId": 0, "extra": 1}]}]
    teams = [{"id": 3, "owners": ["{SECRET}"], "primaryOwner": "{SECRET}", "transactionCounter": {"matchupAcquisitionTotals": {"1": 2}},
              "roster": {"entries": [{"playerId": 10, "lineupSlotId": 3, "acquisitionType": "ADD", "playerPoolEntry": {"x": 1}}]}}]
    log = leads.league_log(tx, teams, 4)
    assert "SECRET" not in json.dumps(log)
    assert log["transactions"][0]["items"][0] == {"type": "ADD", "playerId": 10, "fromTeamId": 0, "toTeamId": 3,
                                                   "fromLineupSlotId": None, "toLineupSlotId": None, "isKeeper": None}
    assert log["rosters"]["3"][0]["lineupSlotId"] == 3 and log["moves_used"]["3"] == {"1": 2}


def test_mark_lineups_flags_skaters_left_out_of_daily_faceoffs_lines():
    players = [{"name": "Tim Stützle", "team": "OTT", "pos": "C"}, {"name": "Scratch Guy", "team": "OTT", "pos": "D"},
               {"name": "Hurt Guy", "team": "OTT", "pos": "LW"}, {"name": "Other", "team": "SJ", "pos": "C"}]
    lineups = {"OTT": {"players": [["Tim Stutzle", "f1", None, False], ["Hurt Guy", "ir", "ir", False]]}, "SJS": {"error": "x"}}
    leads.mark_lineups(players, lineups, {"SJ": "SJS"})
    assert [p["dfo_out"] for p in players] == [False, True, True, None]


def test_mark_lineups_matches_daily_faceoff_spellings():
    players = [{"name": "Gabe Perreault", "team": "NYR", "pos": "RW"}, {"name": "Elias Pettersson", "team": "VAN", "pos": "C"},
               {"name": "Elias N. Pettersson", "team": "VAN", "pos": "D"}, {"name": "Mason Perreault", "team": "NYR", "pos": "C"},
               {"name": "Jake Middleton", "team": "CGY", "pos": "D"}, {"name": "Jacob Smith", "team": "CGY", "pos": "C"}]
    lineups = {"NYR": {"players": [["Gabriel Perreault", "f1", None, False]]},
               "VAN": {"players": [["Elias Pettersson", "f1", None, False], ["Elias Nils Pettersson", "d3", None, False]]},
               "CGY": {"players": [["Jacob Middleton", "d2", None, False], ["Jake Smith", "f4", None, False],
                                   ["Jacob Smithers", "f2", None, False]]}}
    leads.mark_lineups(players, lineups, {})
    assert [p["dfo_out"] for p in players] == [False, False, False, True, False, False]
    # the defenceman scratched: the forward's exact name never stands in for him
    lineups["VAN"]["players"].pop()
    leads.mark_lineups(players, lineups, {})
    assert players[2]["dfo_out"] is True and players[1]["dfo_out"] is False


def test_mark_lineups_an_injured_centre_never_takes_the_defencemans_line():
    """Handoff 970 (findings 5385): DFO lists the centre Elias Pettersson in its injured group and the defenceman as
    "Elias Nils Pettersson" on d3. The lone fuzzy candidate is the wrong position, so the centre is out: by his exact name
    in the injured group, and because a teammate at that position matches the candidate too."""
    van = {"VAN": {"players": [["Elias Nils Pettersson", "d3", None, False], ["Elias Pettersson", "ir", "ir", False]]}}
    c = {"name": "Elias Pettersson", "team": "VAN", "pos": "C"}
    leads.mark_lineups([c], van, {})  # the defenceman not on the page: the exact injured listing decides
    assert c["dfo_out"] is True
    both = [dict(c), {"name": "Elias Pettersson", "team": "VAN", "pos": "D"}]  # same plain name at ESPN
    leads.mark_lineups(both, van, {})
    assert [p["dfo_out"] for p in both] == [True, False]
    van["VAN"]["players"].pop()  # no injured listing: the teammate who fits takes the candidate
    leads.mark_lineups(both, van, {})
    assert [p["dfo_out"] for p in both] == [True, False]
    alone = [dict(c)]  # nobody else fits it: the lone candidate still counts (findings 175)
    leads.mark_lineups(alone, van, {})
    assert alone[0]["dfo_out"] is False


def test_mark_lineups_ignores_a_lineup_from_before_the_last_game():
    # posted for the game he then sat: it says nothing about the next one (findings 182)
    players = [{"name": "Emil Andrae", "team": "CBJ", "pos": "D"}, {"name": "Tim Stützle", "team": "OTT", "pos": "C"}]
    lineups = {"CBJ": {"updated": "2026-10-10T22:43:00.000Z", "players": [["Emil Andrae", "d3", None, False]]},
               "OTT": {"updated": "2026-10-11T15:00:00.000Z", "players": [["Tim Stutzle", "f1", None, False]]}}
    last = {"CBJ": "2026-10-10T23:00:00Z", "OTT": "2026-10-10T23:00:00Z"}
    leads.mark_lineups(players, lineups, {}, last)
    assert [p["dfo_out"] for p in players] == [None, False]
    leads.mark_lineups(players, lineups, {})  # no game times: every lineup counts
    assert [p["dfo_out"] for p in players] == [False, False]
    assert leads.older("2026-10-10T22:43:00.000Z", "2026-10-10T23:00:00Z") and not leads.older(None, "2026-10-10T23:00:00Z")


def test_last_logged_reuses_a_recent_good_copy(tmp_path, monkeypatch):
    """An injury or lineup feed outage reuses the newest logged copy under a day old (findings 230)."""
    import gzip
    from datetime import datetime
    monkeypatch.setattr(leads, "LOG_DIR", tmp_path)
    def log(name, rec):
        with gzip.open(tmp_path / f"{name}.json.gz", "wt") as f:
            json.dump(rec, f)
    log("2026-10-10-0610", {"injuries": {"old": 1}, "errors": {}})
    log("2026-10-11-0910", {"injuries": {"new": 1}, "errors": {}})
    log("2026-10-11-1240", {"errors": {"injuries": "boom"}})
    now = datetime(2026, 10, 11, 17, 10)
    assert leads.last_logged("injuries", now) == {"new": 1}
    assert leads.last_logged("injuries", datetime(2026, 10, 12, 12, 0)) is None  # older than a day
    assert leads.last_logged("lineups", now) is None


class JsonSession:
    def __init__(self, by_url):
        self.by_url, self.urls = by_url, []

    def get(self, url, timeout=None, params=None, **kw):
        self.urls.append(url)
        body = next(v for k, v in self.by_url.items() if k in url)
        r = Resp(json.dumps(body))
        r.json = lambda: body
        return r


NHL_YESTERDAY = {"currentOddsDate": "2026-10-11", "lastUpdatedUTC": "2026-10-11T16:00:00Z", "games": [
    {"gameId": 1, "startTimeUTC": "2026-10-11T23:00:00Z",
     "homeTeam": {"abbrev": "TOR", "odds": [{"description": "MONEY_LINE_2_WAY", "value": -150.0}]},
     "awayTeam": {"abbrev": "BOS", "odds": [{"description": "MONEY_LINE_2_WAY", "value": 130.0}]}}]}
ESPN_TODAY = {"events": [
    {"id": "9", "date": "2026-10-12T23:00Z", "competitions": [{
        "competitors": [{"homeAway": "home", "team": {"abbreviation": "NJ"}}, {"homeAway": "away", "team": {"abbreviation": "OTT"}}],
        "odds": [{"moneyline": {"home": {"close": {"odds": "-130"}}, "away": {"close": {"odds": "EVEN"}}}}]}]},
    {"id": "10", "date": "2026-10-13T00:00Z", "competitions": [{  # no line posted yet: left out
        "competitors": [{"homeAway": "home", "team": {"abbreviation": "MIN"}}, {"homeAway": "away", "team": {"abbreviation": "VGK"}}]}]}]}


def test_morning_odds_come_from_espn_until_the_nhl_feed_rolls_over():
    """The NHL partner feed shows yesterday's lines until about noon ET; morning runs take today's from ESPN (findings 232)."""
    from datetime import date
    s = JsonSession({"partner-game": NHL_YESTERDAY, "site.api.espn.com": ESPN_TODAY})
    odds = leads.fetch_odds(s, date(2026, 10, 12), {"NJ": "NJD"})
    assert odds["odds_date"] == "2026-10-12" and odds["source"] == "espn"
    assert odds["games"] == [{"game_id": "9", "start_utc": "2026-10-12T23:00:00Z",
                              "home": {"team": "NJD", "MONEY_LINE_2_WAY": -130.0}, "away": {"team": "OTT", "MONEY_LINE_2_WAY": 100.0}}]
    # once the NHL feed is on today, it is used as before, and ESPN isn't asked
    s = JsonSession({"partner-game": NHL_YESTERDAY, "site.api.espn.com": ESPN_TODAY})
    odds = leads.fetch_odds(s, date(2026, 10, 11), {"NJ": "NJD"})
    assert odds["odds_date"] == "2026-10-11" and odds["games"][0]["home"]["team"] == "TOR"
    assert not any("espn" in u for u in s.urls)
    # ESPN down: the NHL feed's games are kept
    s = JsonSession({"partner-game": NHL_YESTERDAY})
    assert leads.fetch_odds(s, date(2026, 10, 12))["odds_date"] == "2026-10-11"



def test_odds_fall_back_to_espn_when_the_nhl_feed_fails():
    """Handoff 452: an NHL odds timeout (run 2026-10-12-0835) no longer leaves tonight's goalies without lines."""
    from datetime import date
    s = JsonSession({"site.api.espn.com": ESPN_TODAY})  # no partner-game entry: the NHL request raises
    odds = leads.fetch_odds(s, date(2026, 10, 12), {"NJ": "NJD"})
    assert odds["source"] == "espn" and odds["games"][0]["home"]["team"] == "NJD"
    with pytest.raises(Exception):
        leads.fetch_odds(JsonSession({}), date(2026, 10, 12))  # both down: the error reaches fetch.py


def test_write_log_does_not_refetch_a_failed_feed(monkeypatch, tmp_path):
    """Handoff 452: the log keeps the run's own failure instead of odds fetched later that the rating never used."""
    from datetime import datetime
    monkeypatch.setattr(leads, "LOG_DIR", tmp_path)
    called = []
    monkeypatch.setattr(leads, "fetch_odds", lambda s: called.append(1) or {"games": []})
    leads.write_log(datetime(2026, 10, 12, 8, 35), [], [], {"odds": "ReadTimeout"}, None, injuries=[], lineups={})
    rec = read_log(next(tmp_path.glob("*.json.gz")))
    assert not called and "odds" not in rec and rec["errors"]["odds"] == "ReadTimeout"


def test_fetch_news_keeps_each_players_latest_item(monkeypatch, tmp_path):
    """Daily Faceoff injury and roster-move news (findings 360 (1)): pages read until the stored items, flags parsed
    as the research did, older items pruned."""
    from datetime import datetime, timezone
    def item(pid, ts, details, cat="Injury"):
        return {"playerFiveVFiveId": pid, "createdAt": ts, "details": details, "fantasyDetails": "", "newsCategoryName": cat}
    s = FakeSession({
        "news/injuries/1": {"data": {"lastPage": 5, "data": [item(1, "2026-11-19T10:00:00.000Z", "Smith will miss the rest of the season after surgery."),
                                                              item(2, "2026-11-18T10:00:00.000Z", "Jones is day-to-day.")]}},
        "news/injuries/2": {"data": {"lastPage": 5, "data": [item(2, "2026-11-12T10:00:00.000Z", "Jones is out indefinitely."),
                                                              item(1, "2026-11-10T10:00:00.000Z", "Smith is day-to-day.")]}},
        "news/injuries/3": {"data": {"lastPage": 5, "data": []}},
        "news/roster-moves/1": {"data": {"lastPage": 1, "data": [item(3, "2026-11-19T09:00:00.000Z", "Doe has been assigned to Syracuse (AHL).", "Send Down"),
                                                                   item(4, "2026-11-17T09:00:00.000Z", "Roe was recalled from Laval.", "Call Up")]}},
    })
    monkeypatch.setattr(leads.time, "sleep", lambda x: None)
    stored = {"version": leads.NEWS_VERSION, "injuries": {"9": {"ts": "2026-11-10T11:00:00", "season": False, "surgery": False},
                           "8": {"ts": "2025-01-01T09:00:00", "season": True, "surgery": False}}}
    out = leads.fetch_news(s, datetime(2026, 11, 20, 12, tzinfo=timezone.utc), stored)
    assert out["injuries"]["1"] == {"ts": "2026-11-19T10:00:00", "season": True, "surgery": True, "indefinite": False,
                                    "season_ts": "2026-11-19T10:00:00", "nf": ["out", "season", "surgery"]}  # newest item wins
    # a later, milder item keeps the date of his latest "indefinitely" item
    assert out["injuries"]["2"]["indefinite"] is False and out["injuries"]["2"]["indefinite_ts"] == "2026-11-12T10:00:00"
    assert out["injuries"]["2"]["season"] is False and "9" in out["injuries"] and "8" not in out["injuries"]  # a year old: pruned
    assert out["roster-moves"]["3"]["down"] and not out["roster-moves"]["3"]["up"]
    assert out["roster-moves"]["4"]["up"] and not out["roster-moves"]["4"]["down"]
    assert out["fetched"] == "2026-11-20T12:00Z"
    # every recent item with the Week dress's flags (handoffs 406-408)
    assert [(r["ts"], r["f"]) for r in out["recent"]["2"]] == [("2026-11-12T10:00:00", ["indefinite", "out"]), ("2026-11-18T10:00:00", ["dtd"])]
    assert out["recent"]["3"] == [{"ts": "2026-11-19T09:00:00", "cat": "move", "f": ["down"]}]
    # items stored under older wording rules are read again: the stored player 9 is gone, the pages refill the rest
    again = leads.fetch_news(s, datetime(2026, 11, 20, 12, tzinfo=timezone.utc), {**stored, "version": 1})
    assert "9" not in again["injuries"] and again["injuries"]["1"] == out["injuries"]["1"]
    monkeypatch.setattr(leads, "NEWS_FILE", tmp_path / "dfo_news.json")
    leads.save_news(out)
    assert leads.load_news() == out


def test_line_change_wording():
    """Handoff 850: Daily Faceoff's Line Change items, with the wording the research measured."""
    lc = leads.line_change
    assert lc("Rempe is expected to be a healthy scratch in Edmonton on Monday.") == "out_exp"
    assert lc("Colangelo will be a healthy scratch on Sunday.") == "out"
    assert lc("Lomberg will draw back into the lineup vs. Florida.") == "in"
    assert lc("Kuzmenko will enter the lineup on Sunday.") == "in"
    assert lc("Smith is a game-time decision and could draw in.") is None  # a hedge
    assert lc("Jones will draw in for Smith, who will be scratched.") is None  # both
    assert lc("Brown skated on the fourth line at practice.") is None and lc(None) is None


def test_firm_return_wording():
    """Handoff 856: firm return wording, no hedge, no out wording."""
    f = leads.firm_return
    assert f("Suzuki will return to the lineup Tuesday.") and f("Perry will play Monday.") and f("Doe will make his NHL debut.")
    assert not f("Suzuki is expected to return Tuesday.") and not f("Smith could return Thursday.")
    assert not f("Jones will not play and will sit out.") and not f("Roe will return during the road trip.") and not f(None)


def test_injury_calls_wording():
    """Handoffs 858-859: expected-return, out and left-the-game wording, and the day an item names."""
    c = leads.injury_calls
    assert c("Tavares left Saturday's game against Boston and did not return.") == {"left": True, "day": "saturday"}
    assert c("Tavares left the game but returned in the third.") == {}
    assert c("Hyman is expected to return Tuesday.") == {"exp_ret": True, "day": "tuesday"}
    assert c("Smith will not play Wednesday.") == {"out_w": True, "day": "wednesday"}
    assert c("Suzuki will return to the lineup Tuesday.") == {"firm": True, "day": "tuesday"}
    # hunt 15 round 2 (handoffs 860, 862-865)
    assert c("Smith practiced in a non-contact jersey Tuesday.") == {"nc": True, "day": "tuesday"}
    assert c("Smith missed practice Tuesday.") == {"mp": True, "day": "tuesday"} and "mp" not in c("Smith missed practice with an illness.")
    assert c("Smith is doubtful for Saturday.") == {"out_w": True, "day": "saturday"}
    assert c("Smith is being evaluated after the game.") == {"eval": True}
    assert c("Smith returned to practice Tuesday and has a chance to play Wednesday.") == \
        {"soft": True, "prac": True, "day": "tuesday", "days": ["tuesday", "wednesday"]}
    assert c("Smith has a chance to play Saturday, but is week-to-week.") == {"day": "saturday"}
    assert c("Smith did not travel with the team for the road trip.") == {"out_w": True, "nt": True}
    assert not leads.NEWS_WEEK["ret"].search("practiced in a non-contact jersey")  # 862


def test_fetch_news_keeps_each_skaters_latest_line_change(monkeypatch):
    """Handoff 850: the line-matches pages keep each skater's latest item for LC_DAYS; a failed page keeps the stored
    items and the rest of the news."""
    from datetime import datetime, timezone
    item = lambda pid, ts, d: {"playerFiveVFiveId": pid, "createdAt": ts, "details": d, "newsCategoryName": "Line Change"}
    pages = {"news/injuries/1": {"data": {"lastPage": 1, "data": []}}, "news/roster-moves/1": {"data": {"lastPage": 1, "data": []}},
             "news/line-matches/1": {"data": {"lastPage": 1, "data": [
                 item(5, "2026-11-20T10:00:00.000Z", "Doe will draw back into the lineup."),
                 item(5, "2026-11-19T22:00:00.000Z", "Doe will be a healthy scratch."),
                 item(6, "2026-11-19T21:00:00.000Z", "Roe is expected to be a healthy scratch.")]}}}
    monkeypatch.setattr(leads.time, "sleep", lambda x: None)
    now = datetime(2026, 11, 20, 12, tzinfo=timezone.utc)
    stored = {"version": leads.NEWS_VERSION, "line-matches": {"9": {"ts": "2026-11-01T10:00:00", "lc": "in"}}}
    out = leads.fetch_news(FakeSession(pages), now, stored)
    assert out["line-matches"] == {"5": {"ts": "2026-11-20T10:00:00", "lc": "in"}, "6": {"ts": "2026-11-19T21:00:00", "lc": "out_exp"}}
    pages["news/line-matches/1"]["data"]["data"].insert(0, item(7, "2026-11-20T11:00:00.000Z", "Poe will draw in on Friday."))
    assert leads.fetch_news(FakeSession(pages), now, stored)["line-matches"]["7"] == {"ts": "2026-11-20T11:00:00", "lc": "in", "day": "friday"}
    del pages["news/line-matches/1"]
    kept = leads.fetch_news(FakeSession(pages), now, {**stored, "line-matches": out["line-matches"]})
    assert kept["line-matches"] == out["line-matches"] and "line_error" in kept and "injuries" in kept


def test_news_flags_for_the_week_dress():
    """Handoffs 406-408: practice, skating, could-return, return and out wording, and the stated timeline in days."""
    f = lambda t: leads.news_flags({"details": t})
    assert f("Hughes was a full participant in practice Tuesday.")["full"] and f("He wore a no-contact jersey.")["limited"]
    assert f("He skated on his own Monday.")["skate"] and f("He is a game-time decision.")["gtd"]
    assert f("He will return to the lineup Thursday.")["ret"] and f("He has been ruled out Saturday.")["out"]
    assert f("He is expected to miss 4-6 weeks.")["tl"] == 35 and f("He'll miss his 10th straight game.")["tl"] is None
    assert f("Out a couple weeks.")["tl"] == 14 and f("He is day-to-day.")["tl"] is None


def test_news_timeline_skips_stat_lines():
    """Handoff 428: "52 points in 58 games" and "played 11 games" are stat lines, not absences."""
    tl = leads.news_timeline
    assert tl("Hyman has 52 points (31G / 21A) in 58 games.") is None and tl("Tanev only played 11 games last season.") is None
    assert tl("He has two goals over his last five games.") is None and tl("He will miss the next two games.") == 4.4
    assert tl("Expected to be sidelined 6-8 months.") == 210 and tl("Smith is expected to miss 4-6 weeks.") == 35


def test_week_flags_read_the_news_line_and_skip_false_returns():
    """Handoffs 424 and 426: practice, skating and game-time flags from the details line only; "will return to the
    sidelines" and "eligible to be activated" are not returns."""
    f = lambda d, fd="": leads.news_flags({"details": d, "fantasyDetails": fd})
    assert not f("Sanderson is day-to-day.", "He skated on his own Monday and is a game-time decision.")["skate"]
    assert not f("Out.", "He was a full participant.")["full"] and not f("Out.", "Questionable.")["gtd"]
    assert f("He skated on his own Monday.")["skate"]
    assert not f("Demidov will return to the sidelines for 2-4 weeks.")["ret"]
    assert not f("Van Riemsdyk is eligible to be activated Friday.")["ret"]
    assert f("He will return Thursday.")["ret"] and f("He was activated off IR.")["ret"]


def test_news_flags_season_level_and_indefinite_wording():
    """Findings 371: "until the playoffs", "end of the regular season", "won't return this season" are season-level;
    "out indefinitely" and "long-term" are their own flag, but long-term injured reserve is not."""
    f = lambda t: leads.news_flags({"details": t})
    for t in ("Hamilton is out until at least the playoffs.", "He will not return before the end of the regular season.",
              "Barzal won't play again this season.", "Out for the season with a torn ACL."):
        assert f(t)["season"], t
    assert f("McAvoy is out indefinitely.")["indefinite"] and not f("McAvoy is out indefinitely.")["season"]
    assert not f("He was placed on long-term injured reserve.")["indefinite"] and not f("Day-to-day with a bruise.")["indefinite"]
    # handoff 401: negations and past seasons are not flags, and season phrases need an absence
    for t in ("Morrissey's injury is not expected to be a long-term issue.", "He missed significant time last season.",
              "Sanderson won't be out long-term."):
        assert not f(t)["indefinite"], t
    for t in ("He was healthy again in the playoffs.", "Paul will be ready for the season opener.",
              "Tkachuk is expected to play for the season opener."):
        assert not f(t)["season"], t
    assert f("He will miss the remainder of the 2024-25 season.")["season"]
    assert f("He is sidelined for the rest of the regular season.")["season"]
    # handoff 410: returns in time for the playoffs are not season-level; absences until then still are
    for t in ("He is fully healthy for the playoffs.", "He should be ready for the playoffs.", "He's back in time for the playoffs."):
        assert not f(t)["season"], t
    assert f("He is out until the playoffs.")["season"] and f("He will miss the remainder of the 2024-25 regular season.")["season"]
    # handoff 404: negated surgery
    for t in ("Out 3-4 weeks, no surgery required.", "He will not need surgery.", "He won't need surgery.",
              "He avoided surgery.", "Surgery is not required."):
        assert not f(t)["surgery"], t
    assert f("He underwent surgery on Tuesday.")["surgery"] and f("He needs surgery and is out.")["surgery"]


def test_past_surgery_and_this_season_wording():
    """Handoffs 440-441: a surgery in a past season isn't this injury's; "the remainder of this season" is season-ending
    even after a "last season" earlier in the sentence."""
    f = lambda d, fd="": leads.news_flags({"details": d, "fantasyDetails": fd})
    assert not f("Barkov is expected to miss six to eight weeks.",
                 "He missed the entire 2025-26 season after undergoing surgery to repair his ACL.")["surgery"]
    assert f("He underwent surgery Tuesday and will miss 4-6 weeks.")["surgery"]
    assert f("He is likely to miss the remainder of this season.")["season"]
    assert f("After missing most of last season, he will miss 6-8 months and likely the remainder of this season.")["season"]
    assert not f("He missed time last season, but is healthy for the season.")["season"]


def test_season_flag_skips_not_played_season_opener_and_other_players():
    """Handoff 838 (findings 4448): Lyon's "has not played this season" and Korpisalo's "since Igor Shesterkin's
    season-ending injury" are not season-ending news for them; real season-enders still are."""
    f = lambda name, d, fd="": leads.news_flags({"playerName": name, "details": d, "fantasyDetails": fd})["season"]
    assert not f("Alex Lyon", "Lyon (upper-body) returned to practice on Monday.",
                 "Lyon suffered an upper-body injury in training camp and has not played this season, but returned to practice on Monday.")
    assert not f("Joonas Korpisalo", "Korpisalo (lower-body) is expected to join the Rangers on their upcoming road trip.",
                 "Rookie Dylan Garand has led the way between the pipes for the Rangers since Igor Shesterkin's season-ending injury. "
                 "That said, Korpisalo should see a decent workload when he returns to action.")
    assert not f("Nico Hischier", "Hischier (upper-body) will miss the season opener.")
    assert f("Igor Shesterkin", "Shesterkin (knee) will be out for the rest of the season.")
    assert f("Igor Shesterkin", "Igor Shesterkin's season-ending surgery went well, the Rangers said.")
    assert f("Alex Lyon", "Lyon won't play this season after surgery.")
    assert f("", "Rookie Dylan Garand starts since Igor Shesterkin's season-ending injury.")  # no name: no skip


def test_week_return_and_out_words_skip_other_players_sentences():
    """Handoff 840 (findings 4455): "Cole Sillinger will return to the lineup in his place" in another player's item isn't
    his return, and "Brandon Tanev will sit in his place" isn't his absence; his own sentences still count."""
    f = lambda name, d, fd="": leads.news_flags({"playerName": name, "details": d, "fantasyDetails": fd})
    hurt = f("Kent Johnson", "Johnson (upper-body) won't play Saturday against Boston.", "Cole Sillinger will return to the lineup in his place.")
    assert not hurt["ret"] and hurt["out"]
    healthy = f("Jordan Eberle", "Eberle is expected to be back in the lineup Tuesday.", "Brandon Tanev will sit in his place.")
    assert not healthy["out"]
    assert f("Kent Johnson", "Johnson will return to the lineup Saturday against the Maple Leafs.")["ret"]
    assert f("Kent Johnson", "Johnson will sit Saturday against Boston.")["out"]
    assert f("", "Cole Sillinger will return to the lineup in his place.")["ret"]  # no name: no skip


def test_general_and_suspension_news(monkeypatch):
    """Handoff 868: General and Suspension items from the all-news feed, each skater's latest, with list 868-a wording;
    other categories are skipped and a failed page keeps the stored items."""
    from datetime import datetime, timezone
    c = leads.injury_calls
    assert c("Nazar has served his suspension and will return to the lineup Tuesday.").get("firm")
    assert c("Nazar has served his two-game suspension.") == {"firm": True}
    assert c("Wilson has been suspended two games.") == {"out_w": True}
    assert c("Anderson is away from the team for personal reasons.") == {"out_w": True, "pr": True}
    assert c("Smith will take a leave of absence.") == {"out_w": True}
    assert c("Jones is sick and will be a game-time decision.").get("ill")
    item = lambda pid, ts, cat, d: {"playerFiveVFiveId": pid, "createdAt": ts, "details": d, "newsCategoryName": cat}
    pages = {"news/injuries/1": {"data": {"lastPage": 1, "data": []}}, "news/roster-moves/1": {"data": {"lastPage": 1, "data": []}},
             "news/line-matches/1": {"data": {"lastPage": 1, "data": []}},
             "hockey-player-news/1": {"data": {"lastPage": 1, "data": [
                 item(5, "2026-11-20T10:00:00.000Z", "General", "Doe is away from the team."),
                 item(6, "2026-11-20T09:00:00.000Z", "Goalie Start", "Roe will start."),
                 item(7, "2026-11-19T21:00:00.000Z", "Suspension", "Poe has served his suspension."),
                 item(5, "2026-11-19T20:00:00.000Z", "Suspension", "Doe has served his suspension.")]}}}
    monkeypatch.setattr(leads.time, "sleep", lambda x: None)
    now = datetime(2026, 11, 20, 12, tzinfo=timezone.utc)
    stored = {"version": leads.NEWS_VERSION, "general": {"9": {"ts": "2026-11-01T10:00:00", "cat": "General"}}}
    out = leads.fetch_news(FakeSession(pages), now, stored)
    assert out["general"] == {"5": {"ts": "2026-11-20T10:00:00", "cat": "General", "out_w": True},
                              "7": {"ts": "2026-11-19T21:00:00", "cat": "Suspension", "firm": True}}
    del pages["hockey-player-news/1"]
    kept = leads.fetch_news(FakeSession(pages), now, {**stored, "general": out["general"]})
    assert kept["general"] == out["general"] and "general_error" in kept and "line-matches" in kept


def test_round3_wording():
    """Handoffs 871-873: negated return wording is out wording; more out and return wording; long-term items skipped."""
    c = leads.injury_calls
    for t in ("Sergachev is not expected to return Tuesday.", "Theodore will not make his return Saturday.",
              "Forbort is not ready to return to the lineup.", "McTavish will not be in the lineup.",
              "Joseph was expected to return Saturday but had a setback."):
        got = c(t)
        assert got.get("out_w") and not got.get("firm") and not got.get("exp_ret"), t
    for t in ("Smith will miss Tuesday's game.", "Smith is out tonight against Boston.", "Smith was not on the ice for warmups.",
              "Smith is expected to be out.", "Smith is away from the team for a family matter."):
        assert c(t).get("out_w"), t
    assert not c("Smith will miss 4-6 weeks.").get("out_w")
    for t in ("Smith is expected to be back in the lineup.", "Smith is expected to draw in.", "Smith is on the ice for warmups."):
        assert c(t).get("firm"), t
    assert c("Smith has been cleared to play.") == {"ret_m": True}
    assert c("Smith is expected to play.").get("ret_m") and not c("Smith is expected to play Tuesday.").get("ret_m")
    assert not c("Smith is a game-time decision but has been cleared to play.").get("ret_m")


def test_items_with_no_player_id_are_kept_by_name(monkeypatch):
    """Handoff 870: an item with no player id is keyed by name and NHL team rather than dropped."""
    from datetime import datetime, timezone
    assert leads.item_key({"playerFiveVFiveId": 8478048}) == "8478048"
    assert leads.item_key({"playerName": "Logan Thompson", "teamAbbreviation": "WAS"}) == "n:logan thompson:WSH"
    assert leads.item_key({"playerName": "Jean-Gabriel Pageau", "teamAbbreviation": "NYI"}) == "n:jean gabriel pageau:NYI"
    assert leads.item_key({}) is None
    item = {"createdAt": "2026-11-20T10:00:00.000Z", "details": "Thompson (upper body) will miss Tuesday's game.",
            "playerName": "Logan Thompson", "teamAbbreviation": "WAS", "playerPosition": "G", "newsCategoryName": "Injury"}
    pages = {"news/injuries/1": {"data": {"lastPage": 1, "data": [item]}}, "news/roster-moves/1": {"data": {"lastPage": 1, "data": []}},
             "news/line-matches/1": {"data": {"lastPage": 1, "data": []}}}
    monkeypatch.setattr(leads.time, "sleep", lambda x: None)
    out = leads.fetch_news(FakeSession(pages), datetime(2026, 11, 20, 12, tzinfo=timezone.utc), {"version": leads.NEWS_VERSION})
    assert out["injuries"]["n:logan thompson:WSH"]["out_w"] and out["recent"]["n:logan thompson:WSH"]


def test_trade_team(monkeypatch):
    """Handoff 877: the acquiring team from a Trade item's wording, by full name, city or nickname."""
    monkeypatch.setattr(leads, "NHL_TEAM", {"Nashville Predators": "NSH", "Washington Capitals": "WSH", "Seattle Kraken": "SEA"})
    assert leads.trade_team("Nashville has acquired Matthew Wood from Seattle for Shane Wright") == "NSH"
    assert leads.trade_team("The Capitals have acquired Rémi Poirier from the Devils for a 2027 7th-round pick.") == "WSH"
    assert leads.trade_team("Wood was placed on waivers.") is None


def test_last_logged_starters_keeps_tonights_goalies(tmp_path, monkeypatch):
    """Handoff 926: a Daily Faceoff outage reuses the newest logged starters for that date from a run that read them
    (not one that itself failed or reused a copy), within 12 hours; another date's or an empty list doesn't count."""
    import gzip
    from datetime import date, datetime
    monkeypatch.setattr(leads, "LOG_DIR", tmp_path)
    def log(name, rec):
        with gzip.open(tmp_path / f"{name}.json.gz", "wt") as f:
            json.dump(rec, f)
    night = {"date": "2026-11-15", "games": [{"team": "ANA", "goalie": "Ville Husso", "status": "Unconfirmed"}]}
    log("2026-11-15-1240", {"starters": [{"date": "2026-11-15", "games": [{"team": "ANA", "goalie": "Old"}]}], "errors": {}})
    log("2026-11-15-1702", {"starters": [night, {"date": "2026-11-16", "games": []}], "errors": {}})
    log("2026-11-15-1711", {"starters": [night], "errors": {"starters 2026-11-15": "403 (used the last logged copy)"}})
    now = datetime(2026, 11, 15, 17, 45)
    assert leads.last_logged_starters(date(2026, 11, 15), now) == night
    assert leads.last_logged_starters(date(2026, 11, 16), now) is None  # empty that night
    assert leads.last_logged_starters(date(2026, 11, 15), datetime(2026, 11, 16, 6, 0)) is None  # over 12 h old
    # handoff 927: past 6 h only Confirmed and Likely games are kept
    log("2026-11-16-0610", {"starters": [{"date": "2026-11-16", "games": [
        {"team": "ANA", "goalie": "A", "status": "Unconfirmed"}, {"team": "TOR", "goalie": "B", "status": "Confirmed"},
        {"team": "BOS", "goalie": "C", "status": "Likely"}]}], "errors": {}})
    got = leads.last_logged_starters(date(2026, 11, 16), datetime(2026, 11, 16, 11, 0))
    assert [g["goalie"] for g in got["games"]] == ["A", "B", "C"]  # 5 h old: all
    got = leads.last_logged_starters(date(2026, 11, 16), datetime(2026, 11, 16, 13, 0))
    assert [g["goalie"] for g in got["games"]] == ["B", "C"] and got["date"] == "2026-11-16"  # 7 h old: no plain pick


def test_mark_lineups_keeps_the_lineup_source():
    """Handoff 942: the lineup's source (a reporter, DFO Projections or a 'Last Game' copy) rides along with dfo_out."""
    ps = [{"name": "Auston Matthews", "pos": "C", "team": "TOR"}, {"name": "Brad Marchand", "pos": "LW", "team": "BOS"}]
    leads.mark_lineups(ps, {"TOR": {"updated": "2026-10-09T15:00:00Z", "source": "Last Game (Oct 8)",
                                    "players": [["Auston Matthews", "f1", None, None]]}}, {})
    assert ps[0]["dfo_out"] is False and ps[0]["dfo_src"] == "Last Game (Oct 8)"
    assert ps[1]["dfo_out"] is None and "dfo_src" not in ps[1]
