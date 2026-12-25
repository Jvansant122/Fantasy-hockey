"""Predicted winners tab: each NHL game's win chance rolled up from the player projections (findings 450), and each
fantasy matchup's win chance from the Week ratings (findings 451). Standard library only."""
import math
from datetime import date, datetime, timedelta, timezone

# Logistic on home minus away, fit on 6,560 games 2021-26 (findings 450, winners/backtest.py): sum of the expected lineup's
# points per game, goal differential per game (team_strength), the starter's save% x 30 shots, back-to-backs, home ice.
# Out of sample 60.0% right, log loss 0.662 (home team always 53.7%, 0.691; goal differential alone 59.0%, 0.667; closing
# moneylines on 1,651 games 63.1%, 0.648 vs this model's 63.2%, 0.649).
WIN_COEF = {"home": 0.1184, "pts": 0.1781, "gd": 0.3508, "sv": 0.0273, "b2b_home": -0.2955, "b2b_away": 0.3489}
# With MoneyPuck's team expected-goal differential per game (handoff 449, findings 402): forward fit 2011-26, log loss -0.0026
# in 2021-26 (better all 5 seasons, 11 of 12 since 2014-15), 60.1% -> 60.5% right; 0.6452 on the 1,651 lined games vs the
# market's 0.6480. xG takes over most of goal differential's weight and the starter's save% carries the goaltending.
# WIN_COEF stays the fallback when MoneyPuck can't be read.
WIN_COEF_XG = {"home": 0.1475, "pts": 0.1567, "gd": 0.0548, "sv": 0.2150, "xgd": 0.4913, "b2b_home": -0.2668, "b2b_away": 0.2608}
PTS_SHRINK = 40  # games of last season's points per game in each skater's rate (K 10 / 20 / 40: 0.6632 / 0.6623 / 0.6616)
PREV_MIN_GP = 10
LINEUP = {"F": 12, "D": 6}
SHOTS = 30
# chance to dress for a rostered skater the site doesn't rate (depth players ESPN doesn't list): by his latest game
DEPTH_DRESS = (0.85, 0.4, 0.1)  # played the team's last game / one of its last 5 / neither
# Fantasy matchups: game-to-game spread of fantasy points (2021-26 player-games around each player's own mean, findings 451)
SKATER_SD = (0.4, 0.5)  # sd = 0.4 + 0.5 x his FP per dressed game
GOALIE_SD = 3.33  # per start
GAME_MINUTES = 150  # puck drop to final, for the rest of a game in progress (handoff 750)
MATCHUP_SD_SCALE = 1.04  # league matchup margins run ~8% wider than the summed player spreads (handoff 505)
FANTASY_SLOTS = {"F": 9, "D": 5, "UTL": 1, "G": 2}
FINAL_STATES = ("OFF", "FINAL")
# Lineup loss (handoff 988, findings 5819-5822): points a fantasy team's managers left on the bench while an active slot at
# the player's position held someone who didn't play (or sat empty). Teams that do it do it week after week, so each
# side's rest of the matchup gives up LINEUP_LOSS_K x its loss over the previous LINEUP_LOSS_NIGHTS nights, per night
# still to come. Monday 6 AM odds Nov 16-Dec 14 (30 matchups): Brier .2096 -> .1922, better in 4 of 5 weeks (the full
# term .1806 but worse in 2 of 5). The spread (sd) is unchanged.
LINEUP_LOSS_K = 0.5
LINEUP_LOSS_NIGHTS = 7
LOSS_SLOTS = {3: 9, 4: 5, 5: 2, 6: 1}  # ESPN lineup slot ids: F, D, G, UTIL (bench 7, IR 8)
LOSS_FITS = {"F": (3, 6), "D": (4, 6), "G": (5,)}
SCORE = {"goals": 2, "assists": 1, "sog": 0.1, "hits": 0.1, "blockedShots": 0.5}


def _group(pos):
    return "D" if pos == "D" else "G" if pos == "G" else "F"


def skater_rates(by_player, prev):
    """{nhl id: points per game}, this season shrunk PTS_SHRINK games toward last season's (a depth skater's rate, the
    25th percentile by position, without 10 games last season). Also returns the depth rate by position group."""
    pool = {"F": [], "D": []}
    for t in prev.values():
        if t.get("gp", 0) >= PREV_MIN_GP and _group(t.get("pos")) in pool:
            pool[_group(t["pos"])].append(t.get("points", 0.0))
    depth = {g: (sorted(v)[len(v) // 4] if v else 0.2) for g, v in pool.items()}
    out = {}
    for pid in set(by_player) | set(prev):
        gl = by_player.get(pid) or []
        t = prev.get(pid) or {}
        pos = (gl[-1]["pos"] if gl else t.get("pos"))
        if _group(pos) == "G":
            continue
        prior = t["points"] if t.get("gp", 0) >= PREV_MIN_GP else depth[_group(pos)]
        pts = sum(g.get("points", g.get("goals", 0) + g.get("assists", 0)) for g in gl)
        out[pid] = (pts + PTS_SHRINK * prior) / (len(gl) + PTS_SHRINK)
    return out, depth


def lineup_points(skaters, rate, dress, depth):
    """Expected points per game of a team's dressed skaters: [(nhl id, group)] on its roster, each weighted by his chance to
    dress, scaled to 12 F and 6 D (a short lineup is filled with depth skaters)."""
    total = 0.0
    for grp, n in LINEUP.items():
        rows = [(dress.get(pid, 0.0), rate.get(pid, depth[grp])) for pid, g in skaters if g == grp]
        w = sum(d for d, _ in rows)
        scale = n / w if w > n else 1.0
        total += sum(d * r for d, r in rows) * scale + max(0.0, n - w) * depth[grp]
    return total


def win_prob(home, away):
    """Home team's win chance from each side's {pts, gd, sv, b2b} and, when both have it, xgd (expected-goal differential)."""
    xg = home.get("xgd") is not None and away.get("xgd") is not None
    c = WIN_COEF_XG if xg else WIN_COEF
    z = (c["home"] + c["pts"] * (home["pts"] - away["pts"]) + c["gd"] * (home["gd"] - away["gd"])
         + c["sv"] * SHOTS * (home["sv"] - away["sv"]) + c["b2b_home"] * home["b2b"] + c["b2b_away"] * away["b2b"]
         + (c["xgd"] * (home["xgd"] - away["xgd"]) if xg else 0.0))
    return 1 / (1 + math.exp(-z))


def blend_line(p_model, p_line):
    """The model's and the de-vigged betting line's home win chance averaged in log-odds: 3,859 lined games 2022-26,
    log loss -26e-4 and right 58.9% -> 59.5% against the model alone (findings 4703, handoff 853)."""
    lo = lambda q: math.log(min(max(q, 1e-6), 1 - 1e-6) / (1 - min(max(q, 1e-6), 1 - 1e-6)))
    return 1 / (1 + math.exp(-(lo(p_model) + lo(p_line)) / 2))


def depth_dress(gl, team_games):
    """DEPTH_DRESS for a skater the site doesn't rate, from whether he played his team's latest games."""
    if not gl or not team_games:
        return DEPTH_DRESS[2]
    mine = {g["game"] for g in gl}
    if team_games[-1] in mine:
        return DEPTH_DRESS[0]
    return DEPTH_DRESS[1] if mine & set(team_games[-5:]) else DEPTH_DRESS[2]


def nhl_games(week_games, starts, results, names, strength, play_dates, lineups, goalie_sv, lines, now=None, xgd=None,
              line_date=None):
    """The week's NHL games, one per game, home side first, with the model's home win chance.

    week_games: {team: [(date, opp, home)]}; starts: {(team, date): UTC ISO}; results: {(home, date): {...}} from
    rating.week_schedule; lineups: {team: expected lineup points}; goalie_sv: {team: {date: expected starter save%}};
    play_dates: {team: set of ISO dates it plays}; lines: tonight's de-vigged moneyline {team: p}, shown for reference on line_date's games only;
    xgd: {team: expected-goal differential per game} (rating.team_xgd), empty to price on goal differential alone."""
    xgd = xgd or {}
    now = now or datetime.now(timezone.utc)
    out = []
    for home, gl in sorted(week_games.items()):
        for day, away, is_home in gl:
            if not is_home:
                continue
            res = results.get((home, day)) or {}
            start = starts.get((home, day))
            prev_day = (date.fromisoformat(day) - timedelta(days=1)).isoformat()
            side = lambda t: {"pts": lineups.get(t, 0.0), "gd": strength.get(t, 0.0),
                              "sv": (goalie_sv.get(t) or {}).get(day) or goalie_sv.get("_league", 0.9),
                              "b2b": 1.0 if prev_day in play_dates.get(t, ()) else 0.0, "xgd": xgd.get(t)}
            h, a = side(home), side(away)
            p = win_prob(h, a) if home in lineups and away in lineups else None
            started = bool(start) and datetime.fromisoformat(start.replace("Z", "+00:00")) <= now
            g = {"date": day, "start": start, "home": home, "away": away,
                 "home_name": names.get(home), "away_name": names.get(away),
                 "p_home": None if p is None else round(p, 3),
                 "inputs": {"pts": [round(h["pts"], 2), round(a["pts"], 2)], "gd": [round(h["gd"], 2), round(a["gd"], 2)],
                            "sv": [round(h["sv"], 3), round(a["sv"], 3)], "b2b": [int(h["b2b"]), int(a["b2b"])],
                            **({"xgd": [round(h["xgd"], 2), round(a["xgd"], 2)]} if h["xgd"] is not None and a["xgd"] is not None else {})},
                 "state": res.get("state") or ("LIVE" if started else "FUT"), "started": started or res.get("state") in FINAL_STATES}
            # tonight's line belongs to tonight's game only, not the team's later games (handoff 614)
            if home in lines and not g["started"] and (line_date is None or day == line_date):
                g["p_line"] = round(lines[home], 3)
                if p is not None:  # the pick averages the model and the line in log-odds (findings 4703, handoff 853)
                    g["p_model"], g["p_home"] = g["p_home"], round(blend_line(p, lines[home]), 3)
            if res.get("state") in FINAL_STATES and res.get("home_score") is not None:
                g.update(home_score=res["home_score"], away_score=res["away_score"], last=res.get("last"),
                         home_won=res["home_score"] > res["away_score"])
            out.append(g)
    return sorted(out, key=lambda g: (g["date"], g["start"] or "", g["home"]))


def freeze(games, previous, week_start=None):
    """Once a game starts, keep the last win chance published before puck drop (a game that started before this tab
    existed has none, and is shown without a pick). A started game this week that the new list lacks (a run whose NHL
    games failed) is carried over as last published (handoff 436)."""
    old = {(g.get("home"), g.get("date")): g for g in previous or [] if isinstance(g, dict)}
    have = {(g["home"], g["date"]) for g in games}
    keep = [o for k, o in old.items() if k not in have and o.get("started") and o.get("date")
            and (week_start is None or o["date"] >= week_start)]
    for g in games:
        if not g["started"]:
            continue
        o = old.get((g["home"], g["date"]))
        if o and o.get("p_home") is not None and (not o.get("started") or o.get("frozen")):
            g["p_home"], g["inputs"] = o["p_home"], o.get("inputs", g["inputs"])
            g.pop("p_model", None)
            for k in ("p_line", "p_model"):
                if o.get(k) is not None:
                    g[k] = o[k]
        else:
            g["p_home"] = None
        g["frozen"] = g["p_home"] is not None
    return sorted(games + keep, key=lambda g: (g["date"], g.get("start") or "", g["home"])) if keep else games


def finish_last_week(previous, week_start, results):
    """Last week's games from the previous run, with any final scores it lacked filled in from results (the NHL's
    schedule for that week): the first run of a new week drops them, so Sunday's games were never graded (handoff 808)."""
    out = []
    for o in previous or []:
        if not isinstance(o, dict) or not o.get("date") or o["date"] >= week_start:
            continue
        g, res = dict(o), (results or {}).get((o.get("home"), o["date"])) or {}
        if g.get("home_won") is None and res.get("state") in FINAL_STATES and res.get("home_score") is not None:
            g.update(home_score=res["home_score"], away_score=res["away_score"], last=res.get("last"),
                     home_won=res["home_score"] > res["away_score"])
        out.append(g)
    return out


def record(games):
    """Right / wrong / home-team-right over this week's finished games with a pre-game pick."""
    done = [g for g in games if g.get("home_won") is not None and g.get("p_home") is not None]
    right = sum((g["p_home"] >= 0.5) == g["home_won"] for g in done)
    return {"games": len(done), "right": right, "home_right": sum(g["home_won"] for g in done)}


# ---- fantasy matchups ----

def _skater_sd(m):
    return SKATER_SD[0] + SKATER_SD[1] * m


def night_values(p, today_sp, started_today):
    """{scoring period: (expected FP, variance)} for each night still to come for a rated player."""
    nights = [sp for sp in p.get("nights") or [] if sp > today_sp or (sp == today_sp and not started_today)]
    if not nights or not p.get("cr"):
        return {}
    if p["pos"] == "G":
        starts = {int(k): v for k, v in (p.get("cr_g_nights") or {}).items()}
        per = p["cr"] / p["cr_games"] if p.get("cr_games") else 0.0
        return {sp: (starts.get(sp, 0.0) * per, starts.get(sp, 0.0) * GOALIE_SD ** 2 + starts.get(sp, 0.0) * (1 - starts.get(sp, 0.0)) * per ** 2)
                for sp in nights if starts.get(sp)}
    d = p.get("cr_dress") or 0.0
    m = p.get("cr_fpg") or 0.0
    e = p["cr"] / len(nights)
    return {sp: (e, d * _skater_sd(m) ** 2 + d * (1 - d) * m ** 2) for sp in nights}


def _in_progress(p, today_sp, now_iso):
    """(expected FP, variance) still to come in his game tonight once it has started: ESPN's points so far hold only what
    it has produced yet, so the rest counts by the share of a GAME_MINUTES game left (findings 542, handoff 750)."""
    try:
        gone = (datetime.fromisoformat(now_iso.replace("Z", "+00:00"))
                - datetime.fromisoformat(p["today_start"].replace("Z", "+00:00"))).total_seconds() / 60
    except (TypeError, ValueError):
        return 0.0, 0.0
    frac = max(0.0, 1 - gone / GAME_MINUTES)
    if not frac or p.get("cr") is None:  # cr 0 after puck drop: tonight is his last game of the matchup (handoff 754)
        return 0.0, 0.0
    m = p.get("cr_fpg") or 0.0
    if p["pos"] == "G":
        s = {int(k): v for k, v in (p.get("cr_g_nights") or {}).items()}.get(today_sp, 0.0)
        return frac * s * m, frac * (s * GOALIE_SD ** 2 + s * (1 - s) * m ** 2)
    d = p.get("cr_dress") or 0.0
    return frac * d * m, frac * (d * _skater_sd(m) ** 2 + d * (1 - d) * m ** 2)


def _take(left, grp):
    """Take one lineup slot of his group (a skater past his group's slots takes UTL); False when none is left."""
    if left.get(grp, 0) > 0:
        left[grp] -= 1
    elif grp != "G" and left["UTL"] > 0:
        left["UTL"] -= 1
    else:
        return False
    return True


def team_projection(roster, today_sp, sps, now_iso):
    """Expected fantasy points (and variance) still to come for one fantasy team: each night the best expected lineup,
    9 F, 5 D, 1 UTL (any skater) and 2 G, from players not on IR. Players in a lineup slot whose game tonight has
    started add the rest of that game (handoff 750) and keep their slot tonight (handoff 751)."""
    vals = []
    mean = var = 0.0
    left_today = dict(FANTASY_SLOTS)
    for p in roster:
        if p.get("ir"):
            continue
        started = bool(p.get("today_start")) and p["today_start"] <= now_iso
        vals.append((p, night_values(p, today_sp, started)))
        if started and not p.get("bench") and today_sp in (p.get("nights") or []):
            _take(left_today, _group(p["pos"]))
            e, vr = _in_progress(p, today_sp, now_iso)
            mean += e
            var += vr
    for sp in sps:
        cands = [(v[sp], _group(p["pos"]), p) for p, v in vals if sp in v]
        cands.sort(key=lambda x: -x[0][0])
        left = left_today if sp == today_sp else dict(FANTASY_SLOTS)
        for (e, vr), grp, p in cands:
            if not _take(left, grp):
                continue
            mean += e
            var += vr
    return mean, var


def game_points(box, pbp):
    """{NHL player id: league fantasy points} for everyone who played one finished game, from api-web's box score and
    play-by-play (PPP / SHP from each goal's situationCode, a pulled goalie's extra skater taken off). Goalies count only
    when they played; a relief appearance scores 0 in this league (handoff 486)."""
    home = box["homeTeam"]["id"]
    special = {}
    for e in pbp.get("plays") or []:
        code = str(e.get("situationCode") or "")
        if e.get("typeDescKey") != "goal" or not code.isdigit() or len(code) != 4:
            continue
        if (e.get("periodDescriptor") or {}).get("periodType") == "SO":
            continue
        d = e.get("details") or {}
        ag, ask, hsk, hg = (int(c) for c in code)
        h, a = hsk - (hg == 0), ask - (ag == 0)
        own, opp = (h, a) if d.get("eventOwnerTeamId") == home else (a, h)
        if own != opp:
            for k in ("scoringPlayerId", "assist1PlayerId", "assist2PlayerId"):
                if d.get(k):
                    special[d[k]] = special.get(d[k], 0) + 0.5
    fp = {}
    stats = box.get("playerByGameStats") or {}
    for side in ("homeTeam", "awayTeam"):
        t = stats.get(side) or {}
        for q in (t.get("forwards") or []) + (t.get("defense") or []):
            fp[q["playerId"]] = sum(w * (q.get(k) or 0) for k, w in SCORE.items()) + special.get(q["playerId"], 0)
        played = [q for q in t.get("goalies") or [] if (q.get("toi") or "00:00") != "00:00"]
        for q in played:
            if not q.get("starter"):
                fp[q["playerId"]] = 0.0
                continue
            dec, ga = q.get("decision"), q.get("goalsAgainst") or 0
            so = 3 if dec == "W" and ga == 0 and len(played) == 1 else 0
            fp[q["playerId"]] = {"W": 2, "L": -1, "O": 1}.get(dec, 0) - ga + 0.2 * (q.get("saves") or 0) + so
    return fp


def night_lineup_loss(rosters, players, fp):
    """{fantasy team id: points lost one night}: benched players who played, highest first, each into an active slot at
    his position (F, D, or UTIL for a skater; G) whose player didn't play or that sat empty. rosters is ESPN's
    {team id: [{playerId, lineupSlotId}]} from the night's last run before first puck; players are that run's rows (id,
    nhl_id, pos); fp from game_points. An active player the run couldn't match to the NHL holds his slot."""
    nhl = {p.get("id"): p.get("nhl_id") for p in players if isinstance(p, dict)}
    pos = {p.get("id"): p.get("pos") for p in players if isinstance(p, dict)}
    out = {}
    for tid, roster in (rosters or {}).items():
        idle = dict(LOSS_SLOTS)
        bench = []
        for r in roster:
            slot, n = r.get("lineupSlotId"), nhl.get(r.get("playerId"))
            grp = pos.get(r.get("playerId"))
            grp = grp if grp in ("D", "G") else "F"
            if slot in idle:
                if n is None or n in fp:
                    idle[slot] -= 1
            elif slot == 7 and n is not None and fp.get(n, 0) > 0:
                bench.append((fp[n], grp))
        lost = 0.0
        for v, grp in sorted(bench, key=lambda x: -x[0]):
            for slot in LOSS_FITS[grp]:
                if idle[slot] > 0:
                    idle[slot] -= 1
                    lost += v
                    break
        out[str(tid)] = round(lost, 1)
    return out


def trailing_loss(days, today, nights=LINEUP_LOSS_NIGHTS):
    """({fantasy team id (str): points lost per night}, nights counted) over the `nights` dates before `today` (ISO) from
    {date: {team: pts}}. A date stored with no teams had no NHL games (the Christmas break) and doesn't count as a night."""
    first = (date.fromisoformat(today) - timedelta(days=nights)).isoformat()
    tot, n = {}, 0
    for d, loss in (days or {}).items():
        if first <= d < today and loss:
            n += 1
            for tid, v in loss.items():
                tot[str(tid)] = tot.get(str(tid), 0.0) + v
    return {k: v / n for k, v in tot.items()}, n


def _phi(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def fantasy_matchups(schedule, period, players, team_names, today_sp, sps, now_iso, lineup_loss=None):
    """This matchup's games in the league: points so far from ESPN, the rest projected from the Week ratings, and each
    side's win chance assuming the night-to-night spreads above are independent (findings 451). lineup_loss is each team's
    points left on the bench per night over the previous week ({team id: pts}, trailing_loss, handoff 988): the rest gives
    up LINEUP_LOSS_K of it for each night with NHL games still open (tonight only before the first puck)."""
    by_team = {}
    for p in players:
        if p.get("team_id") is not None:
            by_team.setdefault(p["team_id"], []).append(p)
    rest = [sp for sp in sps if sp >= today_sp]
    first_puck = any(p.get("today_start") and p["today_start"] <= now_iso for p in players)
    game_nights = {sp for p in players for sp in p.get("nights") or []}
    open_nights = sum(1 for sp in rest if sp in game_nights and (sp > today_sp or not first_puck))
    out = []
    for m in schedule or []:
        if m.get("matchupPeriodId") != period or not m.get("home") or not m.get("away"):
            continue
        sides = []
        for key in ("home", "away"):
            s = m[key]
            tid = s.get("teamId")
            now = s.get("totalPointsLive")
            if now is None:
                by_sp = s.get("pointsByScoringPeriod") or {}
                now = sum(by_sp.values()) if by_sp else s.get("totalPoints") or 0.0
            mean, var = team_projection(by_team.get(tid, []), today_sp, rest, now_iso)
            adj = LINEUP_LOSS_K * (lineup_loss or {}).get(str(tid), 0.0) * open_nights
            mean = max(0.0, mean - adj)
            sides.append({"id": tid, "name": team_names.get(tid), "now": round(now, 1), "rest": round(mean, 1),
                          "total": round(now + mean, 1), "var": var, "bench_loss": round(adj, 1)})
        h, a = sides
        sd = MATCHUP_SD_SCALE * math.sqrt(h["var"] + a["var"])
        diff = h["total"] - a["total"]
        if sd > 0:
            p = _phi(diff / sd)
        elif open_nights:
            # nights still to play but no spread: the run has no Week ratings (an outage), so points so far alone would
            # show a sure 100% / 0% (two of four such calls lost on Dec 17, findings 5895); no chance instead (handoff 991)
            p = None
        else:
            p = 1.0 if diff > 0 else 0.0 if diff < 0 else 0.5
        for s in sides:
            s.pop("var")
        out.append({"home": h, "away": a, "p_home": None if p is None else round(p, 3), "sd": round(sd, 1)})
    return out
