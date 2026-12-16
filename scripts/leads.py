"""Day-of feeds for the rating, and a log of them to test after a few weeks.

- Daily Faceoff starting goalies: confirmed starters feed the goalie rating (research findings section 7).
- Logged only, to be scored later (research web-leads.md leads 1-4, findings section 25): Daily Faceoff
  starters at every label, Daily Faceoff projected lineups, ESPN's injury notes, NHL/DraftKings moneylines,
  and a snapshot of each player's rating and ESPN projection.

Daily Faceoff's robots.txt allows these pages (not its /api/), so we read the pages at low volume.
"""
import gzip
import json
import re
import sys
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path

LOG_DIR = Path(__file__).resolve().parent.parent / "data" / "log"
DF = "https://www.dailyfaceoff.com"
NEXT_DATA = re.compile(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', re.S)
# Daily Faceoff team abbreviations that differ from the NHL's
DF_TO_NHL = {"NAS": "NSH", "VEG": "VGK", "TB": "TBL", "NJ": "NJD", "SJ": "SJS", "LA": "LAK", "UTAH": "UTA", "WAS": "WSH", "MON": "MTL", "CLB": "CBJ"}
NHL_TEAM = {}  # Daily Faceoff team name -> NHL abbrev, filled from the lineup page's team list


def page_data(s, url):
    r = s.get(url, timeout=30)
    r.raise_for_status()
    m = NEXT_DATA.search(r.text)
    if not m:
        raise ValueError(f"no page data in {url}")
    return json.loads(m.group(1))["props"]["pageProps"]


def fetch_starters(s, day):
    """Tonight's goalies from Daily Faceoff for one date: {date, games: [{team, opp, home, goalie, status, ...}]}.

    status is Daily Faceoff's label: Confirmed (a team source or beat writer named him), Likely, Unconfirmed."""
    if not NHL_TEAM:
        try:
            load_teams(s)
        except ValueError:  # the starters page carries its own abbreviations; the check below catches a miss
            pass
    pp = page_data(s, f"{DF}/starting-goalies/{day.isoformat()}")
    out = []
    for g in pp.get("data", []):
        for side, other in (("home", "away"), ("away", "home")):
            out.append({
                "team": NHL_TEAM.get(g.get(f"{side}TeamName")) or nhl_abbrev(g.get(f"{side}TeamName"), g.get(f"{side}TeamAbbreviation")),
                "opp": NHL_TEAM.get(g.get(f"{other}TeamName")) or nhl_abbrev(g.get(f"{other}TeamName"), g.get(f"{other}TeamAbbreviation")),
                "home": side == "home",
                "goalie": g.get(f"{side}GoalieName"), "status": g.get(f"{side}NewsStrengthName"),
                "news_at": g.get(f"{side}NewsCreatedAt"), "news": g.get(f"{side}NewsDetails"),
                "source": g.get(f"{side}NewsSourceName"), "start_utc": g.get("dateGmt"),
            })
    if any(g["team"] is None or g["opp"] is None for g in out):  # unmapped teams match no one (handoff 983)
        raise ValueError(f"Daily Faceoff starters with unknown teams: {sorted({str(g['team']) for g in out})}")
    return {"date": pp.get("date"), "games": out}


# NHL abbrev by Daily Faceoff team name, for a team list without abbreviations: Daily Faceoff replaced the lineup page's
# sortedTeams (name, shortName, slug) with nhlTeams (name, slug) on Dec 16 2026, and the 6:11 AM page ran with no lineups and
# no goalie picks (handoff 983)
NHL_BY_NAME = {
    "Anaheim Ducks": "ANA", "Boston Bruins": "BOS", "Buffalo Sabres": "BUF", "Calgary Flames": "CGY", "Carolina Hurricanes": "CAR",
    "Chicago Blackhawks": "CHI", "Colorado Avalanche": "COL", "Columbus Blue Jackets": "CBJ", "Dallas Stars": "DAL",
    "Detroit Red Wings": "DET", "Edmonton Oilers": "EDM", "Florida Panthers": "FLA", "Los Angeles Kings": "LAK",
    "Minnesota Wild": "MIN", "Montreal Canadiens": "MTL", "Nashville Predators": "NSH", "New Jersey Devils": "NJD",
    "New York Islanders": "NYI", "New York Rangers": "NYR", "Ottawa Senators": "OTT", "Philadelphia Flyers": "PHI",
    "Pittsburgh Penguins": "PIT", "San Jose Sharks": "SJS", "Seattle Kraken": "SEA", "St Louis Blues": "STL",
    "St. Louis Blues": "STL", "Tampa Bay Lightning": "TBL", "Toronto Maple Leafs": "TOR", "Utah Mammoth": "UTA",
    "Utah Hockey Club": "UTA", "Vancouver Canucks": "VAN", "Vegas Golden Knights": "VGK", "Washington Capitals": "WSH",
    "Winnipeg Jets": "WPG"}


def nhl_abbrev(name, short=None):
    """NHL abbrev for a Daily Faceoff team: its own abbreviation if given, else the name map; None if neither."""
    if short:
        return DF_TO_NHL.get(short.upper(), short.upper())
    return NHL_BY_NAME.get(name) or NHL_BY_NAME.get((name or "").replace(".", ""))


def load_teams(s):
    """Daily Faceoff's team list (name, slug); also fills NHL_TEAM. Reads sortedTeams, or nhlTeams once that replaced it."""
    pp = page_data(s, f"{DF}/teams/buffalo-sabres/line-combinations")
    teams = pp.get("sortedTeams") or pp.get("nhlTeams") or []
    for t in teams:
        ab = nhl_abbrev(t.get("name"), t.get("shortName"))
        if ab:
            NHL_TEAM[t["name"]] = ab
    if len(NHL_TEAM) < 30:  # a silent empty list once cost a whole page its lineups and goalie picks (handoff 983)
        raise ValueError(f"Daily Faceoff team list has {len(NHL_TEAM)} NHL teams")
    return teams


def fetch_lineups(s):
    """Every team's projected lineup: {NHL abbrev: {updated, players: [[name, group, injury, game-time decision]]}}."""
    def one(t):
        try:
            c = page_data(s, f"{DF}/teams/{t['slug']}/line-combinations").get("combinations") or {}
        except Exception as e:  # noqa: BLE001 - one team failing shouldn't lose the rest
            return {"error": repr(e)}
        time.sleep(0.5)  # each of the 4 readers pauses between pages, so Daily Faceoff sees a few pages a second at most
        return {"updated": c.get("updatedAt"), "source": c.get("sourceName"),
                "players": [[p.get("name"), p.get("groupIdentifier"), p.get("injuryStatus"), p.get("gameTimeDecision")]
                            for p in c.get("players", [])]}
    teams = load_teams(s)
    # 4 at a time: one by one, the 32 pages and pauses took about 20 s of a 40 s update (speed audit, Oct 12 2026)
    with ThreadPoolExecutor(4) as ex:
        return {NHL_TEAM[t["name"]]: v for t, v in zip(teams, ex.map(one, teams)) if t.get("name") in NHL_TEAM}


DRESSED = {"f1", "f2", "f3", "f4", "d1", "d2", "d3", "d4"}


def plain(name):
    return re.sub(r"[^a-z]", "", unicodedata.normalize("NFKD", name or "").encode("ascii", "ignore").decode().lower())


def item_key(it):
    """A Daily Faceoff news item's player key: his NHL id, or "n:<first last>:<NHL team>" when the item has none (59% of goalie
    injury items do not; the rating matches the name to its rosters, handoff 870). None without a name either."""
    pid = it.get("playerFiveVFiveId")
    if pid:
        return str(int(pid))
    raw = unicodedata.normalize("NFKD", it.get("playerName") or "").encode("ascii", "ignore").decode().lower()
    name = " ".join(w for w in re.sub(r"[^a-z ]", "", raw.replace("-", " ")).split() if len(w) > 1)  # as rating.norm
    team = (it.get("teamAbbreviation") or "").upper()
    return f"n:{name}:{DF_TO_NHL.get(team, team)}" if name else None


def name_words(name):
    """ASCII lowercase words of two or more letters ("Elias N. Pettersson" -> ["elias", "pettersson"])."""
    return [w for w in re.sub(r"[^a-z ]", "", unicodedata.normalize("NFKD", name or "").encode("ascii", "ignore").decode()
                              .lower().replace("-", " ")).split() if len(w) > 1]


def older(updated, start):
    """The lineup's update time is before the game start (both ISO); unknown times are never older."""
    try:
        return bool(updated and start) and datetime.fromisoformat(updated.replace("Z", "+00:00")) < datetime.fromisoformat(start.replace("Z", "+00:00"))
    except ValueError:
        return False


def mark_lineups(players, lineups, to_nhl, last_start=None):
    """p["dfo_out"]: True when Daily Faceoff has his team's lineup and he isn't in a forward or defense line (scratched,
    injured or not listed), False when he is, None when the lineup is missing. Skaters only (findings section 65).
    A name that isn't in the lineup exactly can match one on his team with the same last name and first two letters of
    the first name (Gabe/Gabriel, Elias N./Elias Nils; findings 175), skipping names another skater matches exactly;
    with several, the one whose line fits his position. A lineup posted before his team's last game started
    ({NHL abbrev: UTC ISO} in last_start) was for that game, not the next one, so it counts as missing (findings 182)."""
    groups = {team: [(n, group) for n, group, *_ in t.get("players", []) if group in DRESSED]
              for team, t in (lineups or {}).items() if t.get("players") and not older(t.get("updated"), (last_start or {}).get(team))}
    # every name on the page, any group (scratches, injured): his exact name there means he isn't dressed (handoff 970)
    listed = {team: {plain(n) for n, *_ in t.get("players", [])} for team, t in (lineups or {}).items()}
    exact, mates = {}, {}
    for p in players:
        if p["pos"] != "G":
            exact.setdefault(to_nhl.get(p["team"], p["team"]), set()).add(plain(p["name"]))
            mates.setdefault(to_nhl.get(p["team"], p["team"]), []).append(p)

    def fuzzy(w, n):
        nw = name_words(n)
        return len(w) >= 2 and len(nw) >= 2 and nw[-1] == w[-1] and nw[0][:2] == w[0][:2]
    for p in players:
        team = to_nhl.get(p["team"], p["team"])
        lineup = groups.get(team) if p["pos"] != "G" else None
        if lineup is None:
            p["dfo_out"] = None
            p.pop("dfo_src", None)
            continue
        p["dfo_src"] = (lineups[team].get("source") or "")[:40]  # who posted the lines: a reporter, DFO Projections, Last Game (942)
        if plain(p["name"]) in {plain(n) for n, _ in lineup}:
            p["dfo_out"] = False
            continue
        w = name_words(p["name"])
        cands = [(n, group) for n, group in lineup if plain(n) not in exact.get(team, ()) and fuzzy(w, n)]
        fits = [c for c in cands if (c[1][0] == "d") == (p["pos"] == "D")]
        # a lone candidate at the other position goes to a teammate it fits instead (Elias Nils Pettersson, D, Dec 4: 970)
        taken = len(cands) == 1 and not fits and any(
            q is not p and plain(q["name"]) not in {plain(n) for n, _ in lineup} and fuzzy(name_words(q["name"]), cands[0][0])
            and (cands[0][1][0] == "d") == (q["pos"] == "D") for q in mates.get(team, ()))
        # ... and one listed by his exact name outside the lines (injured, scratched) is out unless a line fits him (970)
        out_named = plain(p["name"]) in listed.get(team, ())
        p["dfo_out"] = not (fits or (len(cands) == 1 and not taken and not out_named))


def fetch_injuries(s):
    r = s.get("https://site.api.espn.com/apis/site/v2/sports/hockey/nhl/injuries", timeout=30)
    r.raise_for_status()
    def athlete_id(i):  # ESPN's athlete id (the fantasy player id) is only in the player card link
        m = re.search(r"/id/(\d+)", " ".join(l.get("href", "") for l in (i.get("athlete") or {}).get("links", [])))
        return int(m.group(1)) if m else None
    return [{"team": t.get("displayName"), "name": (i.get("athlete") or {}).get("displayName"), "espn_id": i.get("id"),
             "athlete_id": athlete_id(i),
             "status": i.get("status"), "date": i.get("date"), "short": i.get("shortComment"), "long": i.get("longComment")}
            for t in r.json().get("injuries", []) for i in t.get("injuries", [])]


# Daily Faceoff player news for the Season rating (findings 360 (1)): each player's latest injury item and latest roster move
# (call-up / send-down), kept in NEWS_FILE so a run only reads the pages posted since the last one
NEWS_FILE = Path(__file__).resolve().parent.parent / "data" / "dfo_news.json"
NEWS_DAYS, NEWS_KEEP_DAYS, NEWS_MAX_PAGES = 60, 365, 60
# season-level wording (findings 360, 371): hunt 11b's flag, or a season phrase tied to an absence (handoff 401, idea 1114,
# hunt13/n_fix.py): "fully healthy for the playoffs" and "ready for the season opener" no longer count
# handoff 838 (findings 4448): "has not played this season" isn't "won't play this season" (\b), "season opener / debut"
# isn't a season, and a sentence naming someone else in the possessive without his last name ("since Igor Shesterkin's
# season-ending injury" in Korpisalo's item) is about that player (NEWS_OTHER)
NEWS_SEASON_907 = re.compile(r"(out for|miss|remainder of|rest of) (the|this|his) (regular )?season(?!\s+(opener|debut))|season[- ]ending|out for the year", re.I)
NEWS_SEASON = re.compile(r"(out|miss|sidelined|shut down|done|sit out)[^.]{0,40}(for (the|this|his) (rest of (the|this|his) |remainder of (the|this|his) )?(\d{4}-\d{2} )?(regular )?(season|campaign)(?!\s+(opener|debut))|for the year|rest of (the|this|his) (\d{4}-\d{2} )?(regular )?(season|campaign)(?!\s+(opener|debut))|remainder of (the|this|his) (\d{4}-\d{2} )?(regular )?(season|campaign)(?!\s+(opener|debut)))"
                         r"|until (at least )?the playoffs|(?<!healthy )(?<!ready )(?<!back )(?<!available )(?<!return )(?<!in time )(?<!time )(before|for) the (start of the )?playoffs\b(?![^.]{0,30}(healthy|ready))|(not|won.t|will not|isn.t expected to) (return|play|be back)\b[^.]{0,30}(this season|this year|regular season|before the playoffs)"
                         r"|season[- ]ending|season is over|end of the (regular )?season", re.I)
NEWS_OTHER = re.compile(r"\b[A-Z][a-z]+(?:[-' ][A-Z][a-z]+)* [A-Z][a-zA-Z'-]+(?:'s|\u2019s)\b")
# a "First Last" name that isn't a team or place, for the Week 'ret' and 'out' words (handoff 840, findings 4455): "Cole Sillinger
# will return to the lineup in his place" in another player's item is about Sillinger
NEWS_PAIR = re.compile(r"\b(?!(?:Maple|Golden|Blue|Red|San|Los|New|St|Tampa|Las|Salt|Hockey|Team|Injured|Long|Head|The|In|He|His|After|With|Game"
                       r"|Saturday|Sunday|Monday|Tuesday|Wednesday|Thursday|Friday)\b)[A-Z][a-z]+ [A-Z][a-z][a-zA-Z'-]+\b(?! (?:Wings|Leafs|Knights"
                       r"|Jackets|Hawks|Devils|Rangers|Islanders|Kings|Sharks|Stars|Lightning|Flyers|Bruins|Sabres|Senators|Canadiens|Panthers"
                       r"|Hurricanes|Capitals|Penguins|Predators|Blues|Wild|Jets|Flames|Oilers|Canucks|Ducks|Avalanche|Coyotes|Kraken|Mammoth|Club))")
NEWS_INDEFINITE = re.compile(r"indefinit|long[- ]term|extended period|foreseeable|significant (amount of )?time|considerable time|several months|multiple months", re.I)
NEWS_LTIR = re.compile(r"long[- ]term injured reserve|LTIR", re.I)
# a negation just before an indefinite phrase ("not expected to be a long-term issue") or a past season around either
# ("missed significant time last season") skips that match
NEWS_NEG = re.compile(r"\bnot\b|n't|\bno longer\b|\bunlikely\b|\bnot expected\b|\bshouldn't\b", re.I)
NEWS_PAST = re.compile(r"last (season|year|campaign)|previous (season|year)|in \d{4}|a year ago", re.I)
# a season phrase just after "healthy", "ready", "back" ... is a return, not an absence (handoff 410)
NEWS_RETURN = re.compile(r"(healthy|ready|back|available|return|in time|cleared|good to go)[^.]{0,25}$", re.I)
NEWS_VERSION = 20  # bumped when the wording rules change: stored items are read again from scratch with the new ones
NEWS_SURGERY = re.compile(r"surgery|surgical|operation", re.I)
NEWS_SURGERY_PAST = re.compile(r"offseason|off-season|this summer|last summer|\d{4}-\d{2} season", re.I)
# "no surgery required", "won't need surgery", "avoided surgery" (handoff 404)
NEWS_SURGERY_NEG = re.compile(r"\b(no|not|without|avoid(ed|s)?)\b|n't", re.I)
NEWS_SURGERY_NOT_NEEDED = re.compile(r"^\W*(is |was |will be )?(not|n't) (required|needed|necessary)", re.I)
NEWS_DOWN = re.compile(r"(assigned|sent|reassigned|loaned|returned) (down )?to (the )?[A-Za-z .]*\(AHL\)|sent down|assigned to (the )?AHL"
                       r"|to the AHL|conditioning loan", re.I)
NEWS_UP = re.compile(r"recalled|called up|call[- ]up|summoned", re.I)


# the Week dress's wording (handoffs 406-408, hunt13/p_stage.py, p_week.py and hunt11b/news.py): each recent item keeps the
# flags it matched, for NEWS_RECENT_DAYS
NEWS_RECENT_DAYS = 45
NEWS_WEEK = {k: re.compile(v, re.I) for k, v in {
    "skate": r"skat(ed|ing|es) on (his|their) own|individual(ly)? skat|skated (before|after|prior)|on[- ]ice workout|back on the ice|returned to the ice",
    "limited": r"no[- ]contact|non[- ]contact|limited (participant|practice|role)|red jersey|yellow jersey|regular jersey",
    "full": r"full participant|practiced (in full|fully)|full[- ]contact|full practice|took part in (a )?(full )?practice|returned to practice|practiced (with|on) (the|his)",
    "gtd": r"game[- ]time decision|probable|could return|may return|might return|possible return|hopeful",  # 875: not questionable
    "ret": r"will (return|play|be in the lineup|suit up|make his return|rejoin|draw back)|is expected to (return|play|rejoin)|activated"
           r"|returns? to (the )?lineup|has been cleared|cleared to (play|return)|back in the lineup"
           r"|full participant|practiced (in full|fully)|full[- ]contact|took part in practice|returned to practice",  # not non-contact (862)
    "dtd": r"day[- ]to[- ]day", "wtw": r"week[- ]to[- ]week", "mtm": r"month[- ]to[- ]month", "ltir": r"\bLTIR\b|long[- ]term injured reserve",
    "out": r"will not|(will|'ll|to|expected to) miss|won.t play|will be out|is out|ruled out|sidelined|remains out|will sit|not expected to play",
}.items()}
# the 16-season Week dress model's inputs (handoff 413): hunt11b/news.py's flags for the latest injury item, as it read
# the archive (plain wording, no negation checks: the model learned from these)
NEWS_MODEL = {k: re.compile(v, re.I) for k, v in {
    "season": r"(out for|miss|remainder of|rest of) the (regular )?season|season[- ]ending|out for the year",
    "surgery": r"surgery|surgical|operation", "ir": r"\bIR\b|injured reserve", "ltir": r"\bLTIR\b|long[- ]term injured reserve",
    "wtw": r"week[- ]to[- ]week", "dtd": r"day[- ]to[- ]day",
    "ret": r"will (return|play|be in the lineup|suit up|make his return|rejoin|draw back)|is expected to (return|play|rejoin)|activated"
           r"|returns? to (the )?lineup|has been cleared|cleared to (play|return)|back in the lineup",
    "out": r"will not|(will|'ll|to|expected to) miss|won.t play|will be out|is out|ruled out|sidelined|remains out|will sit|not expected to play",
    "practice": r"full participant|practiced (in full|fully)|full[- ]contact|took part in practice|returned to practice|no[- ]contact jersey|non-contact",
    "gtd": r"game[- ]time decision", "illness": r"illness|flu\b|sick", "concussion": r"concussion",
}.items()}
NEWS_DETAILS_ONLY = ("skate", "limited", "full", "gtd")
NEWS_NUM = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10, "twelve": 12,
            "a couple": 2, "a few": 3, "several": 4, "a": 1}
_N = r"(\d+|one|two|three|four|five|six|seven|eight|nine|ten|twelve|a couple|a few|several|a)"
NEWS_TIMELINE = re.compile(_N + r"(?:\s*(?:-|to|or)\s*" + _N + r")?\s*(?:more\s+|additional\s+)?(day|week|month|game)s?", re.I)


# handoff 428 (idea 1180, hunt13/p_week_tl.py): counts after these words are stat lines, and a game count needs an absence
# word in the 40 characters before it
NEWS_TL_PRE = re.compile(r"\b(in|over|through|across|last|past|first|previous|his|all|of|with)\s+(the\s+|his\s+)?$", re.I)
NEWS_TL_ABSENCE = re.compile(r"miss|\bout\b|sideline|\bsit|absence|suspen|return|week-to-week|expected|shelved|month", re.I)


def news_timeline(text):
    """The longest stated absence in days ("4-6 weeks" = 35, a game = 2.2 days), or None (hunt11b/news.py parse)."""
    num = lambda w: float(w) if w.isdigit() else NEWS_NUM.get(w.lower())
    days = None
    for m in NEWS_TIMELINE.finditer(text):
        a, b = num(m.group(1)), num(m.group(2)) if m.group(2) else None
        if a is None:
            continue
        u, pre = m.group(3).lower(), text[max(0, m.start() - 40):m.start()]
        if NEWS_TL_PRE.search(pre):  # a stat line ("52 points in 58 games", "over his last five games"), handoff 428
            continue
        if u == "game" and (re.search(r"(straight|consecutive|\d+th|missed)", text[max(0, m.start() - 20):m.end() + 15].lower())
                            or not NEWS_TL_ABSENCE.search(pre)):
            continue
        v = (a if b is None else (a + b) / 2) * {"day": 1, "week": 7, "month": 30, "game": 2.2}[u]
        days = v if days is None else max(days, v)
    return days


def news_wording(text, pat, neg=True):
    """True if a sentence of text matches pat outside a negation (neg) or a past-season context (hunt13/n_fix.py)."""
    for sent in re.split(r"(?<=[.!?])\s+", text):
        for m in pat.finditer(sent):
            if pat is NEWS_SEASON and NEWS_RETURN.search(sent[max(0, m.start() - 40):m.start()]):
                continue
            if pat is NEWS_INDEFINITE and NEWS_LTIR.search(sent):
                continue
            if neg and NEWS_NEG.search(sent[max(0, m.start() - 30):m.start()]):
                continue
            # season wording: only a past phrase in or just before the match vetoes it ("remainder of this season"
            # after "missed most of last season" still counts, handoff 441)
            near = sent[max(0, m.start() - 20):m.end()] if pat is NEWS_SEASON else sent[max(0, m.start() - 60):m.end() + 40]
            if NEWS_PAST.search(near):
                continue
            return True
    return False


def news_surgery(text):
    """A surgery mention that isn't negated: nothing like "no" / "won't need" / "avoided" in the 25 characters before it,
    and no "not required" / "not needed" after it (handoff 404); and not a past one: no past season or offseason
    around it in its sentence (handoff 440, Barkov's 2025-26 surgery in the background paragraph)."""
    for sent in re.split(r"(?<=[.!?])\s+", text):
        for m in NEWS_SURGERY.finditer(sent):
            if NEWS_SURGERY_NEG.search(sent[max(0, m.start() - 25):m.start()]) or NEWS_SURGERY_NOT_NEEDED.search(sent[m.end():m.end() + 30]):
                continue
            if NEWS_PAST.search(sent[max(0, m.start() - 60):m.end() + 40]) or NEWS_SURGERY_PAST.search(sent):
                continue
            return True
    return False


def news_return(text):
    """The Week "set to return" wording, except "will return to the sidelines / injured reserve / IR" and "eligible to be
    activated" (handoff 426; "activated off IR" still counts)."""
    for m in NEWS_WEEK["ret"].finditer(text):
        if re.match(r".{0,20}?\bto (the )?(sideline|injured reserve|IR\b)", text[m.end():m.end() + 40], re.I | re.S):
            continue
        if m.group(0).lower() == "activated" and re.search(r"eligible to be\s*$", text[max(0, m.start() - 20):m.start()], re.I):
            continue
        return True
    return False


def news_flags(item):
    """One news item as the research parsed it (hunt11b/news.py): season-ending / surgery for injuries, down / up for moves."""
    text = re.sub(r"\s+", " ", f'{item.get("details") or ""} {item.get("fantasyDetails") or ""}')
    details = re.sub(r"\s+", " ", item.get("details") or "")
    cat = item.get("newsCategoryName")
    me = (item.get("playerName") or "").split()[-1:]
    split = re.split(r"(?<=[.!?])\s+", text)
    sents = [x for x in split if not (me and me[0] not in x and NEWS_OTHER.search(x))]
    mine = " ".join(x for x in split if not (me and me[0] not in x and NEWS_PAIR.search(x)))  # handoff 840
    return {"season": any(NEWS_SEASON_907.search(x) or news_wording(x, NEWS_SEASON, neg=False) for x in sents),
            "surgery": news_surgery(text), "indefinite": news_wording(text, NEWS_INDEFINITE),
            "down": cat == "Send Down" or bool(NEWS_DOWN.search(text)), "up": cat == "Call Up" or bool(NEWS_UP.search(text)),
            "cond": bool(re.search(r"conditioning", text, re.I)),  # a conditioning loan isn't a real send-down (handoff 688)
            # the return-ladder flags were fit on the news line only, not the background paragraph (handoff 424)
            **{k: bool(r.search(details if k in NEWS_DETAILS_ONLY else mine if k == "out" else text)) for k, r in NEWS_WEEK.items()},
            "ret": news_return(mine), "tl": news_timeline(text),
            "nf": sorted(k for k, r in NEWS_MODEL.items() if r.search(text))}


def recent_item(slug, ts, f):
    """A stored recent item: its time, category and the flags it matched (the Week dress, handoffs 406-408)."""
    keys = ("season", "indefinite", *NEWS_WEEK) if slug == "injuries" else ("down", "up")
    item = {"ts": ts, "cat": "inj" if slug == "injuries" else "move", "f": sorted(k for k in keys if f[k])}
    if slug == "injuries" and f["tl"] is not None:
        item["tl"] = round(f["tl"], 1)
    return item


# Daily Faceoff's "Line Change" items (hockey-player-news/line-matches): who is scratched and who draws in tonight. Wording
# as measured on 2021-26 items: IN 4,929 dressed 99.2%, OUT 3,977 dressed 1.4% (findings 4700, handoff 850). An item
# matching both, or any hedge, says nothing
LC_SKIP = re.compile(r"game-time decision|questionable|could (play|return|draw|make)|may (play|return|draw)|might|uncertain|doubtful")
LC_OUT = re.compile(r"scratch|scatch|not expected to play|won't play|will not play|will sit|sit out|out of the lineup|odd man out"
                    r"|will not dress|won't dress|not dress|will be out|is out (for|on|vs|in)|remain out|will not travel"
                    r"|won't travel|not in the lineup|exit the lineup|come out of the lineup")
LC_IN = re.compile(r"draws? (back )?in|enter the lineup|re-enter|back in the|return to the lineup|returns to the lineup|debut"
                   r"|will play|expected to play|in the lineup|will dress|will return|expected to return|slot in|rejoin"
                   r"|will replace|make his return|is on the ice for warmups")
LC_HEDGE = re.compile(r"expected|likely|slated|set to")
# firm return wording in an injury item's details, no hedge and no out wording: 2,045 items 2021-26 dressed 98.9%
# (findings 4707, handoff 856)
FIRM_IN = re.compile(r"draws? (back )?in|enter the lineup|re-enter|back in the|return to the lineup|returns to the lineup|debut"
                     r"|will play|in the lineup|will dress|will return|slot in|rejoin|make his return")
FIRM_HEDGE = re.compile(r"expected|likely|probabl|appears|slated|projected|set to|hopeful|during|trip|chance|could|if |eyeing"
                        r"|target|aim|plans|hopes|option|possib|game-time decision|questionable|may |might|uncertain|doubtful")


def firm_return(details):
    """Firm return wording ("will return", "will play", "will make his debut") with no hedge or out wording (handoff 856)."""
    t = re.sub(r"\s+", " ", (details or "").lower())
    return bool(FIRM_IN.search(t)) and not FIRM_HEDGE.search(t) and not LC_OUT.search(t)


# "expected to return / play" with no other hedge (handoff 858), "left the game and did not return" (859-a, unless he came
# back in the same game, 859-b), and the weekday an item names (858); wording lists in research hunt15/RESULTS.md
EXP_RETURN = re.compile(r"expected to (return|play)")
EXP_HEDGE = re.compile(FIRM_HEDGE.pattern.replace("expected|", ""))
LEFT_GAME = re.compile(r"(left|exited|leaves|departed|was forced from|was helped off).{0,60}(game|contest|win|loss|vs\.|against)"
                       r"|did not return|will not return|won't return|did not come out|not return for the")
LEFT_BACK = re.compile(r"returned to (the )?(game|bench|ice)|but returned|and returned|was able to return|later returned|has returned")
# hunt 15 round 2 wording (research hunt15/RESULTS.md): soft return and practice news (860-a/b, cancelled by 860-c),
# non-contact jersey (862-a), missed practice (863-a; illness and maintenance kept apart), more out wording (864-a; being
# evaluated kept apart) and not travelling (865-a)
SOFT_RET = re.compile(r"nearing|close to|could return|possib|hopeful|eyeing|target|chance|option|may return|might|probable"
                      r"|likely to (play|return)|on track|trending")
PRAC = re.compile(r"returned to (\w+'?s? )?practice|back at practice|practic(ed|ing|es)|took part in|participat|full participant"
                  r"|full practice|practic\w+ in full|full-contact|full contact|regular jersey|shed the non-contact")
SOFT_NEG = re.compile(r"week-to-week|weeks|month|indefinite|long-term|ltir|surgery|season|placed on|moved to (ir|ltir|injured)"
                      r"|doubtful|unlikely|not expected|won't|will not|is out|remain out|ruled out|not travel|did not travel"
                      r"|remain(ed)? (home|behind)|not on the trip|not make the trip|stay(ed)? (home|behind)"
                      r"|missed (\w+'?s? )?(practice|morning skate)|absent from|did not (practice|skate)|didn't (practice|skate)"
                      r"|not (at|on the ice|practicing)|will miss (\w+'?s? )?practice|non-contact|no-contact|red jersey|yellow jersey")
NON_CONTACT = re.compile(r"non-contact|no-contact|red jersey|yellow jersey")
MISSED_PRAC = re.compile(r"missed (\w+'?s? )?(practice|morning skate)|absent from (\w+'?s? )?(practice|morning skate)"
                         r"|did not (practice|skate|participate)|didn't (practice|skate)|will miss (\w+'?s? )?practice|was not at"
                         r"|held out of (\w+'?s? )?(practice|morning skate)|sat out (\w+'?s? )?(practice|morning skate)"
                         r"|left (\w+'?s? )?practice")
ILL = re.compile(r"\b(ill|illness|sick|flu|virus|under the weather)\b")
MAINT = re.compile(r"maintenance|rest day|day off")
MORE_OUT = re.compile(r"doubtful|unlikely|not likely|not expected to (?:play|return|dress|be)"
                      r"|(?:did not|didn't|not|won't|isn't|is not) (?:travel|make the trip)|remain(?:ed|s)? (?:home|behind)"
                      r"|stay(?:ed|s)? (?:home|behind)")
EVAL = re.compile(r"being (?:re-?)?evaluated|will be (?:re-?)?evaluated|further evaluat|imaging|\bmri\b")
NOT_TRAVEL = re.compile(r"(did not|didn't|will not|won't|is not|isn't|not) (travel|make the trip|accompany|be (on|making) the trip"
                        r"|join the team on)|not on (the|their|its) (road )?trip|remain(ed|s)? (home|behind|in \w+)"
                        r"|stay(ed|s|ing)? (home|behind)|not expected to travel|not travell?ing")
WEEKDAY = re.compile(r"\b(monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b")


# General and Suspension items (handoff 868, list 868-a): out and return wording of their own
GS_OUT = re.compile(r"\bsuspended\b|away from the team|leave of absence")
GS_RETURN = re.compile(r"served (his|the|a|an) ([\w-]+ )?(game )?suspension")


# hunt 15 round 3 (research hunt15/RESULTS.md): negated return wording is out wording (871-a: 16 items read as a return,
# 0 dressed), more out wording within 16 h (872-a: 648 items, 2.3% dressed) and more return wording (873-a: strong 97-100%,
# looser about 80%); none with long-term, game-time or questionable words
NEG_RETURN = re.compile(r"(\bnot|n't|no longer|never)\b[^.]{0,40}(expected to (return|play)|make his (\w+'? )?(return|debut)"
                        r"|return to the lineup|in the lineup|draw (back )?in|will (play|return|dress))"
                        r"|will (still )?not (play|return|dress|make|be in|draw)|won't (play|return|dress|make|be in)|not ready"
                        r"|setback|was expected to")
OUT_MORE = re.compile(r"will miss|to miss|miss (his|at least|the next|a |tonight|today|\w+day)"
                      r"|\bis out (\w+day|tonight|today|against|at |with|due|after|again)|\bout (\w+day|tonight|today)\b"
                      r"|will be out|be out for|not on the ice for warm|not (taking|in) warm|absent from warm"
                      r"|expected to be out|sidelined|unavailable|not available|will be held out|held out of (the )?(game|lineup)"
                      r"|won't be available|not be available|away from the team|leave of absence|personal leave|family matter"
                      r"|birth of|personal reasons|(returning|returned|flew|flying|sent|heading|headed) (back )?(home|to \w+( \w+)?)"
                      r" (to be|for)")
OUT_MORE_SKIP = re.compile(r"week[- ]to[- ]week|weeks|month|indefinit|surgery|season|ltir|long-term|game-time|questionable")
RET_STRONG = re.compile(r"expected to be (back )?in|expected to draw|(is|was) on the ice for warmups|taking warmups|is warming up")
RET_LOOSE = re.compile(r"expected to make his|cleared to play|will be available|good to go|is available|been cleared"
                       r"|listed as active")
RET_SKIP = re.compile(r"\bnot\b|n't|game-time|questionable|doubtful")
# 875 "questionable" with no game-time-decision wording (19% dressed within 16 h), 879 game-time decision, 880 illness and a
# missed skate or practice, 885 an injured skater travelling with the team (findings 4728, 4732, 4733, 4738)
GTD = re.compile(r"game[- ]time decision")
# 876 a fresh injured-reserve placement (not retroactive, LTIR or long-term); 882 a personal or rest absence
IR_NEW = re.compile(r"placed (\w+ )?on (the )?(injured reserve|ir)\b")
IR_NEW_SKIP = re.compile(r"retroactive|ltir|long-term|season|surgery|weeks|month")
PERSONAL = re.compile(r"personal|family|birth of|\b(rested|resting)\b|\bwill rest\b|rest day|maintenance|load management"
                      r"|day off")
QUESTIONABLE = re.compile(r"\bquestionable\b")
TRAVEL = re.compile(r"(is|are|will be|was) travel(l)?ing with|will travel with|travel(l)?ed with|will (join|accompany) the team"
                    r"|(join|accompan)\w* the team on|on the (road )?trip|making the trip|will make the trip|is with the team")


# an injured goalie's positive news (handoff 869, list 869-a), unless it has out or long wording
G_POS = re.compile(r"will (dress|serve|be the backup|back ?up)|as the backup|backing up|will be available|is available|in uniform"
                   r"|will start|gets the start|will be in (net|goal)|will return|will play|expected to (start|return|play)"
                   r"|returns? to the (lineup|crease|net)|activated|off (of )?(ir|injured reserve|ltir)")
G_PRAC, G_PRAC_NEG = re.compile(r"full participant|practic|skat|on the ice|took part"), re.compile(r"\bnot\b|n't|missed|absent")
G_LONG = re.compile(r"week[- ]to[- ]week|weeks|month|indefinit|surgery|season|placed on|ltir|long-term")
G_OUT = re.compile(r"will not|won't|is out|will be out|remain|unavailable|not (dress|play|start)|ruled out|miss")


def goalie_positive(t):
    """List 869-a on lower-cased details: positive goalie news with no out or long wording."""
    pos = bool(G_POS.search(t)) or (bool(G_PRAC.search(t)) and not G_PRAC_NEG.search(t))
    return pos and not G_LONG.search(t) and not G_OUT.search(t)


def injury_calls(details):
    """The next-game wording of an injury item (handoffs 856, 858, 859): {firm, exp_ret, out_w, left, day} keys that hold."""
    t = re.sub(r"\s+", " ", (details or "").lower())
    out_w = bool(LC_OUT.search(t)) and not LC_SKIP.search(t)
    left = bool(LEFT_GAME.search(t)) and not LEFT_BACK.search(t)
    exp_ret = bool(EXP_RETURN.search(t)) and not EXP_HEDGE.search(t) and not LC_OUT.search(t)
    days = list(dict.fromkeys(WEEKDAY.findall(t)))
    served = bool(GS_RETURN.search(t)) and not FIRM_HEDGE.search(t) and not LC_OUT.search(t)  # 868
    neg = bool(NEG_RETURN.search(t)) and not left  # 871: a negated return is out wording
    ret_ok = not RET_SKIP.search(t) and not neg
    strong = ret_ok and bool(RET_STRONG.search(t))  # 873: read as firm
    firm = (firm_return(details) or served or strong) and not neg
    exp_ret = exp_ret and not neg
    more = bool(OUT_MORE.search(t)) and not OUT_MORE_SKIP.search(t) and not firm and not exp_ret  # 872
    out_w = (out_w or bool(MORE_OUT.search(t)) or (bool(GS_OUT.search(t)) and not served) or neg or more) and not left  # 864, 868
    ev = bool(EVAL.search(t)) and not out_w and not left and not firm  # 864: being evaluated
    nc = bool(NON_CONTACT.search(t)) and not firm  # 862
    mp = bool(MISSED_PRAC.search(t)) and not ILL.search(t) and not MAINT.search(t) and not firm and not out_w  # 863
    soft_ok = not firm and not exp_ret and not out_w and not LC_OUT.search(t) and not SOFT_NEG.search(t)
    soft, prac = soft_ok and bool(SOFT_RET.search(t)), soft_ok and bool(PRAC.search(t))  # 860
    res = {"firm": firm, "exp_ret": exp_ret, "out_w": out_w, "left": left, "eval": ev, "nc": nc, "mp": mp,
           "soft": soft or prac, "prac": prac, "nt": bool(NOT_TRAVEL.search(t)) and not firm,
           "ill": bool(ILL.search(t)),  # 866: illness wording
           "ret_m": ret_ok and not firm and not out_w and (bool(RET_LOOSE.search(t)) or (exp_ret and not days)),  # 873 looser
           "q_only": bool(QUESTIONABLE.search(t)) and not GTD.search(t) and not ILL.search(t) and not firm,  # 875
           "gtd": bool(GTD.search(t)) and not out_w and not firm,  # 879
           "ill_mp": bool(ILL.search(t)) and bool(MISSED_PRAC.search(t)) and not firm,  # 880
           "trav": bool(TRAVEL.search(t)) and not NOT_TRAVEL.search(t) and not firm and not out_w,  # 885
           "ir_new": bool(IR_NEW.search(t)) and not IR_NEW_SKIP.search(t),  # 876
           "pr": bool(PERSONAL.search(t)) and not ILL.search(t)}  # 882
    return {**{k: True for k, v in res.items() if v}, **({"day": days[0]} if days else {}), **({"days": days} if len(days) > 1 else {})}


LC_DAYS = 3  # only the latest item matters, and only within 16 hours of his team's next game


def line_change(details):
    """A Line Change item's call on the lower-cased details: "in", "out", "out_exp" (out, with expected / likely / slated /
    set to) or None (a hedge, both, or neither)."""
    t = re.sub(r"\s+", " ", (details or "").lower())
    if LC_SKIP.search(t):
        return None
    out, came = bool(LC_OUT.search(t)), bool(LC_IN.search(t))
    if out == came:
        return None
    return "in" if came else "out_exp" if LC_HEDGE.search(t) else "out"


def fetch_line_changes(s, now_utc, have):
    """Each skater's latest Line Change item {nhl id: {ts, lc}} from the newest page back to the stored ones, kept LC_DAYS."""
    have = dict(have or {})
    floor = (now_utc - timedelta(days=LC_DAYS)).strftime("%Y-%m-%dT%H:%M")
    stop = max(floor, max((v["ts"] for v in have.values()), default="")[:16])
    for page in range(1, NEWS_MAX_PAGES + 1):
        data = page_data(s, f"{DF}/hockey-player-news/line-matches/{page}")["data"]
        items = data.get("data") or []
        for it in items:
            pid, ts = item_key(it), (it.get("createdAt") or "")[:19]
            if pid and ts and ts > (have.get(pid) or {}).get("ts", ""):
                day = WEEKDAY.search((it.get("details") or "").lower())  # the day it names (handoff 858)
                have[pid] = {"ts": ts, "lc": line_change(it.get("details")), **({"day": day.group(1)} if day else {})}
        if not items or page >= (data.get("lastPage") or page) or (items[-1].get("createdAt") or "") < stop:
            break
        time.sleep(0.2)
    return {k: v for k, v in sorted(have.items()) if v["ts"] >= floor}


GS_DAYS, GS_CATS = 3, ("General", "Suspension")
TRADE = re.compile(r"(?:the )?([a-z][a-z .'-]*?) (?:have|has) acquired")


def trade_team(details):
    """The NHL team that acquired the player in a Daily Faceoff Trade item ("Nashville has acquired ..."), matched to a
    team name, city or nickname in NHL_TEAM; None if unclear (handoff 877)."""
    m = TRADE.search(re.sub(r"\s+", " ", (details or "").lower()))
    if not m or not NHL_TEAM:
        return None
    who = m.group(1).strip()
    hits = {ab for name, ab in NHL_TEAM.items() for n in [name.lower()]
            if who == n or who == n.rsplit(" ", 1)[-1] or who == n.rsplit(" ", 1)[0]}
    return hits.pop() if len(hits) == 1 else None


def fetch_general(s, now_utc, have, starts=None, trades=None):
    """Each skater's latest General or Suspension item {nhl id: {ts, cat, injury_calls keys}} from Daily Faceoff's all-news
    feed, newest page back to the stored ones, kept GS_DAYS (handoff 868). `starts`, when given, is filled in place with
    each goalie's latest Goalie Start item that names a weekday {key: {ts, day}} (handoff 874); `trades` with each player's
    latest Trade item and the team that acquired him {key: {ts, team}} (handoff 877)."""
    have = dict(have or {})
    floor = (now_utc - timedelta(days=GS_DAYS)).strftime("%Y-%m-%dT%H:%M")
    newest = max([v["ts"] for d in (have, starts or {}, trades or {}) for v in d.values()], default="")
    stop = max(floor, newest[:16])
    for page in range(1, NEWS_MAX_PAGES + 1):
        data = page_data(s, f"{DF}/hockey-player-news/{page}")["data"]
        items = data.get("data") or []
        for it in items:
            pid, ts = item_key(it), (it.get("createdAt") or "")[:19]
            if not pid or not ts:
                continue
            if it.get("newsCategoryName") in GS_CATS and ts > (have.get(pid) or {}).get("ts", ""):
                have[pid] = {"ts": ts, "cat": it["newsCategoryName"], **injury_calls(it.get("details"))}
            elif it.get("newsCategoryName") == "Trade" and trades is not None and ts > (trades.get(pid) or {}).get("ts", ""):
                team = trade_team(it.get("details"))
                if team:
                    trades[pid] = {"ts": ts, "team": team}
            elif it.get("newsCategoryName") == "Goalie Start" and starts is not None and ts > (starts.get(pid) or {}).get("ts", ""):
                day = WEEKDAY.search((it.get("details") or "").lower())
                if day and not re.search(r"\b(not|won't|will not)\b", (it.get("details") or "").lower()):
                    starts[pid] = {"ts": ts, "day": day.group(1)}
        if not items or page >= (data.get("lastPage") or page) or (items[-1].get("createdAt") or "") < stop:
            break
        time.sleep(0.2)
    for kept in (starts, trades):
        for k in [k for k, v in (kept or {}).items() if v["ts"] < floor]:
            del kept[k]
    return {k: v for k, v in sorted(have.items()) if v["ts"] >= floor}


def load_news():
    try:
        data = json.loads(NEWS_FILE.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def fetch_news(s, now_utc, stored=None):
    """Daily Faceoff's injury and roster-move news, newest page back to the newest item already stored (NEWS_DAYS on a
    first run). Returns {"injuries": {nhl id: {ts, season, surgery, indefinite, season_ts, indefinite_ts, nf, tl}}, "roster-moves":
    {nhl id: {ts, down, up}}, "recent": {nhl id: [{ts, cat, f, tl}]}, "fetched"} with each player's latest item, pruned to NEWS_KEEP_DAYS. season_ts / indefinite_ts:
    his latest item with that wording, so a later, milder item ("placed on LTIR") doesn't hide it (findings 371). recent:
    every item of the last NEWS_RECENT_DAYS with the Week dress's flags (recent_item; handoffs 406-408).
    Raises if a page can't be read."""
    stored = stored if stored is not None else load_news()
    if stored.get("version") != NEWS_VERSION:
        stored = {}
    out = {"fetched": now_utc.strftime("%Y-%m-%dT%H:%MZ"), "version": NEWS_VERSION}
    recent = {pid: list(v) for pid, v in (stored.get("recent") or {}).items()}
    for slug, keys in (("injuries", ("season", "surgery", "indefinite")), ("roster-moves", ("down", "up", "cond"))):
        have = dict(stored.get(slug) or {})
        floor = (now_utc - timedelta(days=NEWS_DAYS)).strftime("%Y-%m-%dT%H:%M")
        newest = max((v["ts"] for v in have.values()), default="")
        stop = max(floor, newest[:16])  # an hour of overlap is enough: items are keyed by player and time
        for page in range(1, NEWS_MAX_PAGES + 1):
            data = page_data(s, f"{DF}/hockey-player-news/{slug}/{page}")["data"]
            items = data.get("data") or []
            for it in items:
                pid, ts = item_key(it), (it.get("createdAt") or "")[:19]
                if not pid or not ts:
                    continue
                f, old = news_flags(it), have.get(pid) or {}
                mine = recent.setdefault(pid, [])
                if not any(r["ts"] == ts and r["cat"] == ("inj" if slug == "injuries" else "move") for r in mine):
                    mine.append(recent_item(slug, ts, f))
                new = {"ts": ts, **{k: f[k] for k in keys}} if ts > old.get("ts", "") else dict(old)
                if slug == "roster-moves" and ts > old.get("ts", ""):  # a goalie's move and its team (handoffs 878, 894)
                    team = (it.get("teamAbbreviation") or "").upper()
                    new.update({"team": DF_TO_NHL.get(team, team)} if team else {})
                    new.update({"g": True} if it.get("playerPosition") == "G" else {})
                if slug == "injuries" and ts > old.get("ts", ""):  # the Week dress model's inputs (handoff 413)
                    new["nf"] = f["nf"]
                    new.update(injury_calls(it.get("details")))  # next-game wording (handoffs 856, 858, 859)
                    if it.get("playerPosition") == "G" and goalie_positive(re.sub(r"\s+", " ", (it.get("details") or "").lower())):
                        new["gp"] = True  # an injured goalie's positive news (handoff 869)
                    if f["tl"] is not None:
                        new["tl"] = round(f["tl"], 1)
                if slug == "injuries":
                    for k in ("season", "indefinite"):
                        t = max(old.get(f"{k}_ts", ""), ts if f[k] else "")
                        if t:
                            new[f"{k}_ts"] = t
                have[pid] = new
            if not items or page >= (data.get("lastPage") or page) or (items[-1].get("createdAt") or "") < stop:
                break
            time.sleep(0.2)
        keep = (now_utc - timedelta(days=NEWS_KEEP_DAYS)).strftime("%Y-%m-%dT%H:%M")
        out[slug] = {k: v for k, v in sorted(have.items()) if v["ts"] >= keep}
    try:  # Line Change items (handoff 850); a failed page keeps the stored ones and the rest of the news
        out["line-matches"] = fetch_line_changes(s, now_utc, stored.get("line-matches"))
    except Exception as e:  # noqa: BLE001
        out["line-matches"] = dict(stored.get("line-matches") or {})
        out["line_error"] = repr(e)
    try:  # General and Suspension items (handoff 868), the same way
        gs, tr = dict(stored.get("goalie-start") or {}), dict(stored.get("trades") or {})
        out["general"] = fetch_general(s, now_utc, stored.get("general"), gs, tr)
        out["goalie-start"], out["trades"] = dict(sorted(gs.items())), dict(sorted(tr.items()))
    except Exception as e:  # noqa: BLE001
        out["general"] = dict(stored.get("general") or {})
        out["goalie-start"] = dict(stored.get("goalie-start") or {})
        out["trades"] = dict(stored.get("trades") or {})
        out["general_error"] = repr(e)
    keep = (now_utc - timedelta(days=NEWS_RECENT_DAYS)).strftime("%Y-%m-%dT%H:%M")
    out["recent"] = {pid: sorted((r for r in v if r["ts"] >= keep), key=lambda r: (r["ts"], r["cat"]))
                     for pid, v in sorted(recent.items()) if any(r["ts"] >= keep for r in v)}
    return out


def save_news(news):
    try:
        NEWS_FILE.write_text(json.dumps(news, indent=0, sort_keys=True) + "\n")
    except OSError as e:
        print(f"Daily Faceoff news not saved: {e!r}", file=sys.stderr)


def fetch_odds(s, today=None, team_map=None):
    """Today's betting lines. The NHL partner feed only rolls to the new day around noon ET, so morning runs fall back to
    ESPN's scoreboard, which posts lines a day ahead (findings 232). If the NHL feed fails, ESPN's lines stand in (handoff 452)."""
    try:
        r = s.get("https://api-web.nhle.com/v1/partner-game/US/now", timeout=30)
        r.raise_for_status()
        d = r.json()
    except Exception as e:  # noqa: BLE001 - a timeout must not leave tonight's goalies without lines
        if today is None:
            raise
        print(f"NHL odds failed, trying ESPN: {e!r}", file=sys.stderr)
        espn = espn_odds(s, today, team_map or {})  # raises if ESPN fails too
        if not espn["games"]:
            raise
        return espn
    if today is not None and (d.get("currentOddsDate") or "") < today.isoformat():
        try:
            espn = espn_odds(s, today, team_map or {})
            if espn["games"]:
                return espn
        except Exception as e:  # noqa: BLE001 - keep the NHL feed's games when ESPN fails
            print(f"ESPN odds fallback failed: {e!r}", file=sys.stderr)
    return {"odds_date": d.get("currentOddsDate"), "updated": d.get("lastUpdatedUTC"), "games": [
        {"game_id": g.get("gameId"), "start_utc": g.get("startTimeUTC"),
         **{side: {"team": g[f"{side}Team"]["abbrev"], **{o["description"] + (f' {o["qualifier"]}' if o.get("qualifier") and "LINE" not in o["description"] else ""): o["value"]
                                                       for o in g[f"{side}Team"].get("odds", [])},
                   "puck_line": next((o["qualifier"] for o in g[f"{side}Team"].get("odds", []) if o["description"] == "PUCK_LINE"), None)}
            for side in ("home", "away")}}
        for g in d.get("games", [])]}



def espn_odds(s, today, team_map):
    """Today's games and DraftKings moneylines from ESPN's NHL scoreboard, shaped like fetch_odds' games."""
    r = s.get("https://site.api.espn.com/apis/site/v2/sports/hockey/nhl/scoreboard",
              params={"dates": today.strftime("%Y%m%d")}, timeout=30)
    r.raise_for_status()
    games = []
    for e in r.json().get("events", []):
        try:
            c = e["competitions"][0]
            ml = (c.get("odds") or [{}])[0].get("moneyline") or {}
            sides = {t["homeAway"]: t["team"]["abbreviation"].upper() for t in c["competitors"]}
            price = {side: float(str(ml[side]["close"]["odds"]).upper().replace("EVEN", "100")) for side in ("home", "away")}
        except (KeyError, IndexError, TypeError, ValueError):
            continue  # no line posted for this game yet
        start = e.get("date", "")
        if len(start) == 17:  # ESPN omits the seconds: 2026-10-12T23:00Z
            start = start[:-1] + ":00Z"
        games.append({"game_id": e.get("id"), "start_utc": start,
                      **{side: {"team": team_map.get(sides[side], sides[side]), "MONEY_LINE_2_WAY": price[side]}
                         for side in ("home", "away")}})
    return {"odds_date": today.isoformat(), "updated": None, "source": "espn", "games": games}

# League moves for the manager simulation (research ideas-batch3 item 71): league data only, never owner or account fields
TX_KEYS = ("id", "type", "status", "teamId", "scoringPeriodId", "proposedDate", "processDate", "bidAmount", "executionType",
           "isPending", "relatedTransactionId", "tradeId")
TX_ITEM_KEYS = ("type", "playerId", "fromTeamId", "toTeamId", "fromLineupSlotId", "toLineupSlotId", "isKeeper")
ROSTER_KEYS = ("playerId", "lineupSlotId", "acquisitionType", "acquisitionDate", "injuryStatus")


def league_log(transactions, teams, scoring_period):
    """Adds, drops, waiver claims, trades and lineup moves, plus every team's roster and slot right now, so each
    manager's roster can be rebuilt over time. Transactions overlap between runs; dedupe by id."""
    return {
        "scoring_period": scoring_period,
        "transactions": [{**{k: t.get(k) for k in TX_KEYS},
                          "items": [{k: i.get(k) for k in TX_ITEM_KEYS} for i in t.get("items") or []]}
                         for t in transactions],
        "rosters": {str(t["id"]): [{k: e.get(k) for k in ROSTER_KEYS} for e in (t.get("roster") or {}).get("entries", [])]
                    for t in teams},
        "moves_used": {str(t["id"]): (t.get("transactionCounter") or {}).get("matchupAcquisitionTotals") for t in teams},
    }


def last_logged(key, now, hours=24):
    """The newest logged copy of `key` ("injuries", "lineups") from a run within `hours` of `now` (naive ET), else None.
    A feed outage then reuses the last good copy instead of rating without it (findings 230)."""
    for path in sorted(LOG_DIR.glob("*.json.gz"), reverse=True):
        try:
            at = datetime.strptime(path.name[:15], "%Y-%m-%d-%H%M")
        except ValueError:
            continue
        if (now - at).total_seconds() > hours * 3600 or at > now:
            continue
        try:
            with gzip.open(path, "rt") as f:
                rec = json.load(f)
        except (OSError, ValueError):
            continue
        if rec.get(key) and key not in (rec.get("errors") or {}):
            return rec[key]
    return None



LOGGED_PICK_HOURS = 6  # a logged plain (unconfirmed) Daily Faceoff pick is reused only this fresh (handoff 927)


def last_logged_starters(day, now, hours=12):
    """Daily Faceoff's starters for `day` (a date) from the newest logged run within `hours` of `now` (naive ET) that read
    them, else None. A Daily Faceoff outage then keeps the night's goalies (handoff 926: a 403 at the 5:11 PM run on Nov 15
    dropped all 27 and flipped Anaheim's pick)."""
    for path in sorted(LOG_DIR.glob("*.json.gz"), reverse=True):
        try:
            at = datetime.strptime(path.name[:15], "%Y-%m-%d-%H%M")
        except ValueError:
            continue
        if (now - at).total_seconds() > hours * 3600 or at > now:
            continue
        try:
            with gzip.open(path, "rt") as f:
                rec = json.load(f)
        except (OSError, ValueError):
            continue
        if f"starters {day}" in (rec.get("errors") or {}):
            continue
        got = next((s for s in rec.get("starters") or [] if s.get("date") == day.isoformat() and s.get("games")), None)
        # Confirmed and Likely picks at any age in the window; plain picks only under 6 h old (handoff 927: earlier
        # Confirmed/Likely right 100% of 1,198; plain picks 6-9 h old right 76%, 9-13 h 70%, vs 96-98% for the last one)
        fresh = (now - at).total_seconds() < LOGGED_PICK_HOURS * 3600
        games = [g for g in (got or {}).get("games", []) if fresh or g.get("status") in ("Confirmed", "Likely")]
        if games:
            return {**got, "games": games}
    return None

def write_log(now, players, starters, errors, s, odds=None, injuries=None, league=None, lineups=None):
    """One gzipped JSON per run in data/log, named by ET date and time."""
    rec = {"run_at": now.isoformat(timespec="minutes"), "starters": starters, "errors": dict(errors)}
    if odds is not None:
        rec["odds"] = odds
    if injuries is not None:
        rec["injuries"] = injuries
    if league is not None:
        rec["league"] = league
    if lineups is not None:
        rec["lineups"] = lineups
    for key, fn in (("lineups", fetch_lineups), ("injuries", fetch_injuries), ("odds", fetch_odds)):
        if key in rec or key in rec["errors"]:  # a feed that failed for the rating stays missing: log what it used (handoff 452)
            continue
        try:
            rec[key] = fn(s)
        except Exception as e:  # noqa: BLE001 - the log is best-effort
            rec["errors"][key] = repr(e)
    # findings section 25: the rating vs. ESPN's projection, scored against actual points later
    # and the per-game numbers, so live grading can score each later game, goalie start and the Season rating (handoff 618)
    rec["players"] = [{**{k: p.get(k) for k in ("id", "nhl_id", "name", "team", "pos", "owner", "owned", "injury", "proj_ppg",
                                                "games", "games_left", "cr", "cr_fpg", "cr_dress", "cr_games", "cr_dress_next",
                                                "cr_g_nights", "cr_season", "proj_gp", "sat_last", "today_start")},
                       **({"p_today": (p.get("cr_why") or {}).get("p_today")} if p.get("pos") == "G" else {})}
                      for p in players]
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    path = LOG_DIR / f"{now.strftime('%Y-%m-%d-%H%M')}.json.gz"
    with gzip.open(path, "wt") as f:
        json.dump(rec, f, separators=(",", ":"))
    print(f"Logged {path.name} ({path.stat().st_size // 1024} KB), errors: {list(rec['errors']) or 'none'}")

