import gzip
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
RATED_FIXTURE = ROOT / "tests" / "fixtures" / "rated_players.json.gz"  # main's last rated players.json (Dec 16 2026, 5:11 PM ET)


def site_data_text(live=None):
    """The players.json the page and data-contract tests run on: main's real data when it carries the Claude Rating,
    else the last rated copy in tests/fixtures. A run during an outage upstream of the rating (the NHL stats API
    answered 400 from Dec 17 2026) publishes data with rated False; check_data fails that run so Jack hears of it,
    and test_page.test_todays_data_loads_even_unrated still loads that real file. Without this, every PR's Tests
    check went red on data no PR may change (handoff 265), including the PR that restores the ratings."""
    live = (ROOT / "data" / "players.json").read_text() if live is None else live
    if json.loads(live).get("rated"):
        return live
    return gzip.decompress(RATED_FIXTURE.read_bytes()).decode()


@pytest.fixture(autouse=True)
def no_retry_waits(monkeypatch):
    """rating.nhl_get backs off between retries; the fakes fail on purpose, so don't wait for real."""
    import rating
    monkeypatch.setattr(rating.time, "sleep", lambda s: None)


@pytest.fixture(autouse=True)
def _rating_files_in_tmp(monkeypatch, tmp_path):
    """add_ratings writes data/injury_notes.json and data/injury_log.jsonl: tests write a temporary copy instead; never wait between roster retries."""
    import rating
    monkeypatch.setattr(rating, "INJURY_NOTES", tmp_path / "injury_notes.json")
    monkeypatch.setattr(rating, "INJURY_LOG", tmp_path / "injury_log.jsonl")  # a test calling add_ratings directly (942)
    monkeypatch.setattr(rating, "ROSTER_WAITS", (0, 0, 0))


def reopen_tonight(d):
    """Sunday-evening data has every game of the week started, so nothing is left to rate. Tests that need games left
    put tonight's games back to before puck drop (skaters at their dress chance); other data comes back unchanged."""
    if any(p["games_left"] > 0 for p in d["players"]):
        return d
    tonight = next((n["sp"] for n in d["nights"] if not n["past"]), None)
    for p in d["players"]:
        if p["pos"] != "G" and tonight in p.get("nights", []) and p.get("today_start"):
            dress = p.get("cr_dress_next") or 0
            p.update(today_start=None, games_left=1, cr_games=dress, cr=round((p.get("cr_fpg") or 0) * dress, 2))
    return d


@pytest.fixture
def whole_goalie_nights(monkeypatch):
    """Tests of one goalie-start rule that check exact sums or logit steps: no reserve for unlisted goalies (handoff 897)
    and ESPN OUT / IR goalies with no news at 0 (896), so one starter fills each game."""
    import rating
    monkeypatch.setattr(rating, "UNLISTED_RESERVE", (1.0,) * len(rating.UNLISTED_RESERVE))
    monkeypatch.setattr(rating, "GOALIE_NO_NEWS_FACTORS", {k: (0.0, 0.0) for k in rating.GOALIE_NO_NEWS_FACTORS})
