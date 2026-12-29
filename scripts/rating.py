"""Claude Rating: projected fantasy points for the rest of this matchup.

Skaters: projected FP/G (per-stat ridge on recent ice time, power-play time, season and last-season output, xG)
  x games left x P(dresses), with ESPN injury status on top.
Goalies: expected starts (logistic start model on recent start share and back-to-backs) x points per start.

Model weights live in model/rating_model.json (fit by model/train.py on 2021-26 data). Inputs come from the
NHL stats API and MoneyPuck. Research and validation: the project's research/claude-rating folder.
"""
import gzip
import json
import math
import os
import re
import sys
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

import season_boost
import winners as winners_model

ROOT = Path(__file__).resolve().parent.parent
NHL_STATS = "https://api.nhle.com/stats/rest/en"
NHL_WEB = "https://api-web.nhle.com/v1"
MONEYPUCK = "https://moneypuck.com/moneypuck/playerData/seasonSummary/{year}/regular/skaters.csv"
MONEYPUCK_TEAMS = "https://moneypuck.com/moneypuck/playerData/seasonSummary/{year}/regular/teams.csv"
UA = {"User-Agent": "Mozilla/5.0 (fantasy-hockey-lookup)"}
WEIGHTS = {"goals": 2, "assists": 1, "ppPoints": 0.5, "shPoints": 0.5, "shots": 0.1, "hits": 0.1, "blockedShots": 0.5}
GAME_RATES = ["fp", "toi", "pptoi", "shots", "iCF", "hits", "blockedShots", "goals", "assists", "ppPoints", "points"]
# where he ranks in his team-game's PP time and ice time, this season's windows only (findings section 201)
RANK_RATES = ["pp_rank", "toi_rank", "pp1", "top_line"]
P2_RATES = ["fp", "toi", "pptoi", "shots", "hits", "blockedShots", "points"]  # two seasons ago (model/train.py P2_RATES)
# a skater with no game yet: the Week's this-season windows from both seasons (handoff 429, idea 1187), and FP/G moves
# EARLY_WEEK_ESPN of the way to ESPN's preseason projection at 0 GP / 1-3 GP (early-Monday Spearman +0.003 / +0.019 / +0.005
# in 2023-26, free agents +0.001 / +0.012 / +0.008, MSE lower every season; hunt13/early_wk)
TWO_SEASON_RATES = P2_RATES + ["goals", "assists"]
EARLY_WEEK_ESPN = ((0, 0.25), (3, 0.19))
# opponents' last-season goals against per game (shrunk OPP_LAST_SHRINK games to the league, as a fraction above it), faded
# by OPP_LAST_K / (OPP_LAST_K + the opponent's games this season), x his Week FP/G (handoff 504, findings 402: Week Spearman
# +0.0007 weeks 2-8 in every test season)
OPP_LAST_C, OPP_LAST_K, OPP_LAST_SHRINK = 0.45, 5, 10
# position x usage and squared ice time inputs (findings section 201); same as model/train.py
D_X = ["std_toi", "std_pptoi", "l5_toi", "l5_pptoi", "std_blockedShots", "std_hits"]
SQUARED = ["std_toi", "l5_toi", "std_pptoi"]
# ESPN status caps the chance to dress (research findings section 15); recheck day-to-day after ~3 weeks of logs
INJURY_DRESS = {"OUT": 0.0, "INJURY_RESERVE": 0.0, "SUSPENSION": 0.0, "DAY_TO_DAY": 0.5}  # goalies (inside goalie_starts)
# an ESPN OUT / IR goalie whose latest Daily Faceoff item, at most 4 days old, has list 869-a positive wording started the
# next game 25%, the second 43% (163 items, 2021-26): his factor next game / later in place of 0.0 (findings 4721, handoff 869)
GOALIE_NEWS_LIFT, GOALIE_NEWS_DAYS = (0.4, 0.65), 4
# ESPN OUT / IR goalie with no such news and no season-ending note: 2021-26 base start rates, next game / later games, in
# place of 0 (live Oct 12-Nov 9: 28 team-nights started by an OUT / IR goalie shown 0; ledger 2060, findings 4750, 896)
GOALIE_NO_NEWS_FACTORS = {"OUT": (0.08, 0.12), "INJURY_RESERVE": (0.01, 0.04)}
# listed goalies' unconfirmed nightly start chances x these at 0 / 1 / 2 / 3+ days ahead: a goalie not on the list (a
# call-up, a claim) started 2.1 / 1.7 / 2.9 / 4.2% of team-nights live (findings 4750, handoff 897); confirmed stay 1 / 0
UNLISTED_RESERVE = (0.98, 0.98, 0.97, 0.96)
# goalie Week value beside skaters' (the Week's analogue of 271's Season scale): live slope of week points on it 0.77
# [0.56, 0.97]; x 0.8 the held-out pick on the 2023-26 pooled board every season, live weekly Spearman 0.652 -> 0.661, 4 of
# 4 weeks (findings 4750, handoff 895). On his points a start, so Week = pts/start x starts still holds (P4)
GOALIE_WEEK_SCALE = 0.8
# hunt 15 round 3 goalie news (findings 4727, 4731, 4736, 4737, 4747): a day-to-day goalie started the next game 4%, then
# 14%, 25% (883: his factor 0.1 / 0.25 / 0.45, then day-to-day's 0.5); a goalie call-up within 72 h of the next game: the
# no. 1 started 47% vs 59% (878: x0.8 for 3 games) and the recalled goalie 9 / 13 / 10% (his cap); after a goalie
# send-down a rostered goalie with no start in 10+ days started 27 / 21 / 18% (894: floor 0.27 / 0.2 / 0.2); a goalie
# ESPN cleared in the last 7 days with no start since started 41 / 51 / 37% (884: floor 0.35 / 0.45); Goalie Start news
# naming a later game: started it 199 of 200 (874: that game reads as Daily Faceoff's Likely tag)
GOALIE_DTD_FACTORS = (0.1, 0.25, 0.45, 0.5)
# an ESPN-tagged goalie (day-to-day, out, IR; not out for the season) whom Daily Faceoff names as tonight's unconfirmed
# starter: no ESPN factor on tonight's game (later games keep theirs), the 849 lift applies, and tonight at least this
# (handoff 929, findings 4649: 8 such games Oct 24-Nov 12 shown 1.45 in all, 6 started; the untagged pick's hit rate
# 252/385; Brier .714 -> .235)
TAGGED_PICK_FLOOR = 0.65
CALLUP_HOURS, CALLUP_NO1_MULT, CALLUP_CAPS = 72, 0.8, (0.09, 0.13, 0.10)
SENDDOWN_DAYS, SENDDOWN_IDLE_DAYS, SENDDOWN_FLOORS = 4, 10, (0.27, 0.2, 0.2)
CLEARED_G_DAYS, CLEARED_G_FLOORS = 7, (0.35, 0.45)
NAMED_START_DAYS = 7
# skaters (findings section 58): injured players still dress for some of the week, unless the note says it's a long absence
SKATER_INJURY_CAP = {"OUT": 0.35, "INJURY_RESERVE": 0.15, "SUSPENSION": 0.0, "DAY_TO_DAY": 0.5}
# IR, game today / tomorrow / 2+ days after the run: dressed 0.05 / 0.07 / 0.19, players come off IR during the week
# (hunt14/dress2, findings 476, handoff 629); the week-level cap is the 2+ day one. Game today 0.05 -> 0.02 (handoff 966,
# findings 5369): skaters shown 0.05 at the last run before 5 PM ET dressed 9 of 373 on main's data Oct 10-Dec 3 (2.4%)
IR_DAY_CAPS = (0.02, 0.15, 0.25)
# ... the game-day cap by run time (handoff 968, findings 5374): Oct 9-Dec 2, IR skaters at the game-day cap dressed 27 of
# 550 at 6 AM, 24 of 506 at 9 AM, 14 of 537 at midday and 5 of 759 from 2-5 PM ET; Brier best at .05 / .05 / .03 / .02.
# (ET hour before which, cap); IR_DAY_CAPS[0] from LATE_HOUR_ET on
IR_TODAY_BY_HOUR = ((11, 0.05), (14, 0.03))
# ... the game-day cap after his team's 2+ days off, on a run before REG_NEXT_SAME_DAY_UTC unless he is in Daily Faceoff's
# lines (those have 816/911): 6 AM, Oct 12-Nov 19, fresh lines without him dressed 11 of 155 (7.1%; Oct 6.1%, Nov 7.9%)
# vs 3.2% shown, no fresh lines 0 of 4; 0-1 days off 2.8% vs 3.4% (findings 4943-4945, 4947, handoffs 939, 941)
IR_RESTED_TODAY_CAP, IR_RESTED_DAYS_OFF = 0.07, 2
# ESPN day-to-day skater in Daily Faceoff's lines for a game today, any run before it, when a reporter or DFO Projections posted
# them (not a "Last Game" copy): tonight's chance raised to c + k x (chance - c) when that is higher (handoffs 940, 943,
# findings 4946, 4956: Oct 12-Nov 19, 6 AM reporter lines 23 of 29 dressed, Brier sum 8.01 -> 5.37; 12:40 7.41 -> 5.16; under
# Last Game copies the lift hurt, 6.67 -> 8.04 and 2.40 -> 4.49; each the same way in both halves, split at Nov 4)
DTD_MORNING_MID, DTD_MORNING_K = 0.75, 0.4
# ... and when a reporter or DFO Projections named the lines, at least this for that game, also the day before a game when his
# team is idle today (954, findings 4974: Oct 12-Nov 19, 83 rows shown 47.07, dressed 68; Brier Oct 4.95 -> 2.95, Nov 10.16 -> 9.56)
DTD_IN_REPORTER_LINES_FLOOR = 0.75
DTD_OUT_OF_REPORTER_LINES = 0.75  # 948: day-to-day, left out of a reporter's fresh lines (findings 4966: 22.3 shown, 13 dressed)
# day-to-day, dressed his team's last game (the tag came after he played), shown .5+ for a game today: that game's odds x
# e^DTD_PLAYED_LAST_LOGIT, after every floor, unless Daily Faceoff has a firm return / in / likely call (handoff 979, findings
# 5543: main's last pre-puck runs Oct 13-Dec 10, 62 rows shown 45.8, 30 dressed; Brier .3155 -> .2626, before Nov 21
# .2822 -> .2434, after .3909 -> .3062, better at the 6 AM, 9 AM, midday and 5 PM runs; DTD who sat last game 40 vs 41.0, left)
DTD_PLAYED_LAST_LOGIT, DTD_PLAYED_LAST_MIN = -0.75, 0.5
# ... and the day before: his team idle today, playing tomorrow, on runs from DTD_DAY_BEFORE_HOUR ET (handoff 980, findings
# 5547; build re-measure on main's logs Oct 13-Dec 9, last run from noon of each idle day: 37 rows shown 26.4, 20 dressed,
# Brier .2741 -> .2479, both halves better; the last run before noon was right already (15 of 15.5) and got worse
# with the shade, .2360 -> .2619, so mornings are left alone)
DTD_DAY_BEFORE_HOUR = 12
# day-to-day skater shown under this for his next game: at least this, after every other rule, unless a named source's fresh
# Daily Faceoff lines leave him out (handoffs 985/986, findings 5715-5717; build re-measure on main's published pages Oct 10-
# Dec 16 with cr_why joined, last page per slot: 359 rows shown 42.2, 87 dressed, Brier 72.9 -> 65.9, better at every slot
# and in both halves; left out of fresh named lines 37 rows shown 3.3, 3 dressed, worse floored, so exempt; DFO "out" news
# 19 rows shown .6, 8 dressed, kept in; .2 66.6, .3 67.1)
DTD_NEXT_FLOOR = 0.25
# from LATE_LINES_HOUR_ET on, an untagged skater whose game today is still to start, in a named source's fresh Daily Faceoff
# lines (not a "Last Game" copy): next game at least LATE_LINES_FLOOR, whatever sat_last or the 844 depth bands say; left out
# of them: at most LATE_LINES_CAP, in place of 974's .35 and 942's .15 (handoff 993, findings 5987; build re-measure on every
# main run Dec 1-28 with a team game still ahead, outcome rosterSpots: runs from 1 PM ET 7,795 rows, Brier 103.8 -> 82.8,
# better every hour and both halves of the month; the 12:40 PM runs got worse, 36.0 -> 41.6, so they are left alone)
LATE_LINES_HOUR_ET, LATE_LINES_FLOOR, LATE_LINES_CAP = 13, 0.95, 0.10
IR_OUT_OF_REPORTER_LINES_TOMORROW = 0.6  # 949: IR, team idle today, out of a reporter's lines for tomorrow (findings 4967: 13.69 shown, 5 dressed)
REG_OUT_OF_REPORTER_LINES_TOMORROW = 0.5  # 951: healthy, played last game, team idle today, out of a reporter's lines for tomorrow (findings 4969)
IN_REPORTER_LINES_TOMORROW_FLOOR = 0.9  # 953: healthy, team idle today, in a reporter's lines for tomorrow (findings 4973: 35 rows under .9, 28.15 shown, 33 dressed)
# an ESPN OUT or IR skater who sat his last game but is in Daily Faceoff's fresh lines: at least 0.8 next game with this
# week's news saying practising, set to return or could return, else 0.4 (handoffs 816, 911; findings 4543: 15 of 16 and
# 3 of 8 dressed, Brier .505 -> .128). Not with ESPN long wording (surgery, season)
OUT_IR_IN_LINES_NEXT = (0.8, 0.4)
# ... the no-news tier for a game today when a reporter or DFO Projections posted the lines (not a "Last Game" copy): IR in
# reporter lines dressed 26 of 32 rows (20 of 23 player-games) vs 9.66 shown, Oct 12-Nov 19 at 6 AM and 12:40; Brier sums
# Oct 6.85 -> 3.66, Nov 7.19 -> 1.35 (handoff 946, findings 4964)
OUT_IR_IN_REPORTER_LINES_TODAY = 0.7
# a day-to-day skater who sat his last game but is in Daily Faceoff's fresh lines: at least 0.85 next game, over fresh
# day-to-day news (handoffs 815, 912: 9 of 9 dressed at 0.41 shown Oct 20-Nov 11; Brier .366 -> .023)
DTD_IN_LINES_NEXT = 0.85
# a skater with no ESPN status who sat his last game and is left out of Daily Faceoff's fresh lines again: next game's logit
# (handoffs 818, 912: since Oct 30, 123 player-games .207 shown vs .106 dressed; Brier .0773 -> .0666)
SCRATCH_ABSENT_LOGIT = -0.75
OUT_IR_RETURN_WHY = ("practising", "set to return", "could return")
# a goalie with Daily Faceoff injury news since his last appearance (at most 14 days old, no return or full-practice
# words): his start odds are multiplied by 0.2 for the team's next game and 0.35 later, min with ESPN's factor (handoff 679, findings 503)
GOALIE_DFO_INJ_CAPS, GOALIE_DFO_INJ_DAYS = (0.2, 0.35), 14
# ESPN-listed with an illness note at most 3 days old: OUT dressed 0.77 / 0.74 vs the 0.35 cap (hunt14/phrases, findings 502)
ILLNESS_WORDS = re.compile(r"illness|\bill\b|\bsick|\bflu\b|virus", re.I)
ILLNESS_CAP, ILLNESS_DAYS = 0.75, 3
# ESPN return words about him ("will play", "expected to return", "was activated", "practiced"), no illness word: the cap
# lifts to 0.5 and each game gains 0.5 logit (handoff 677, findings 502 (3))
RETURN_WORDS = re.compile(
    r"expected to (?:return|play|suit up|dress|be (?:in the lineup|available|good to go|ready to go))"
    r"|will (?:play|suit up|dress|draw (?:back )?into|be in the lineup|be available|return to (?:the lineup|action|game action|play))"
    r"|(?:set|slated|poised|on track|cleared|in line) to (?:return|play|suit up|dress|make his return)|back in the lineup|good to go"
    r"|(?:participated|took part) in [\w' -]{0,25}(?:practice|skate|session)|\bpracticed\b|full[- ]contact|full practice|returned to practice"
    r"|(?:was|been|has been|got) (?:activated|reinstated|removed from injured reserve)", re.I)
RETURN_NEG = re.compile(r"(?:\bnot|n't|unclear|uncertain|whether|\bif|before|until|once|unless|when|whenever|need to|can be|eligible to"
                        r"|no longer|hop(?:e|es|ing)|think|doubt)\W+(?:\w+\W+){0,4}$", re.I)
RETURN_CAP, RETURN_LOGIT = 0.5, 0.5
# a suspension counts only for its length (handoff 631, findings 476 (3)): N from ESPN's note, the team's games since the
# listing served; no stated length: game j since the listing capped at 0.85 x the share of 25 spells (2021-26) shorter than j
SUSP_LEN = re.compile(r"\b(\d+|one|two|three|four|five|six|seven|eight|nine|ten)[- ]game suspension|suspended (?:for )?"
                      r"(\d+|one|two|three|four|five|six|seven|eight|nine|ten) (?:regular[- ]season |more )?games?", re.I)
SUSP_UNKNOWN_CAPS = (0.0, 0.17, 0.44, 0.61, 0.68, 0.82)
NUM_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10}
LONG_ABSENCE = re.compile(r"remainder of the (?:\d{4}-\d{2} )?(?:regular )?(?:season|campaign)|rest of the (?:regular )?(?:season|campaign)"
                          r"|season-ending|out for the (?:season|year)|long[- ]term injured reserve|\bltir\b|surgery|surgical|\boperation\b"
                          r"|month-to-month|week-to-week|indefinitely|no timetable|no timeline|extended period|long-term"
                          r"|without a (?:clear )?(?:timetable|timeline)|(?:a few|several) (?:more )?weeks", re.I)
# long-absence words read from the long comment's sentences that name him or no other injured player; not 'surgery',
# which the long comment often recaps from an old injury (findings 236)
LONG_OWN = re.compile(r"week-to-week|month-to-month|indefinitely|(?:no|without a|without any) (?:clear )?(?:timetable|timeline)"
                      r"|(?:a few|several|a couple of) (?:more )?weeks|unclear when he(?:'ll| will) (?:be (?:available|ready) to )?return", re.I)
MONTHS = {m: i for i, m in enumerate("january february march april may june july august september october november december".split(), 1)}
# 'not expected back until November', 'until at least mid-December', 'before Christmas' (findings 236)
UNTIL = re.compile(r"(?:until|before|back in|return in|until at least|not before)\s+(?:at least\s+|around\s+|roughly\s+|sometime in\s+|\"?maybe\"?\s+)*"
                   r"(early|mid|late|the middle of|the end of)?[- ]?(" + "|".join(MONTHS) + r")\b|before christmas", re.I)
# a number after these words is a stat line or an old absence, not a return date ('four points over five games',
# 'missed the final 26 games'), except 'out/miss for the first ...' (findings 236)
TL_SKIP_PRE = re.compile(r"\b(?:ago|last|previous|past|first|final|after|since|over|across|through)\s*$")
# ESPN often replaces the real note with a bare status word; the last real one is kept in INJURY_NOTES (findings 236)
PLACEHOLDER_NOTE = re.compile(r"^\s*(ir|ir-nr|out|day-to-day|suspension)\s*$", re.I)
STATUS_SEVERITY = {"DAY_TO_DAY": 0, "OUT": 1, "SUSPENSION": 1, "INJURY_RESERVE": 2}
# ESPN injury feed's status words -> fantasy statuses, for notes on players outside the data (findings 241 (5))
FEED_STATUS = {"Day-To-Day": "DAY_TO_DAY", "Out": "OUT", "Suspension": "SUSPENSION", "Injured Reserve": "INJURY_RESERVE"}
INJURY_NOTES_DAYS = 60
NOTE_MISSING_DAYS = 3  # a note missing from the short version of ESPN's feed: the stored one, seen within 3 days
# a one-game OUT note ('won't play Thursday') is stale once his team has played after it: ESPN moves him to day-to-day
# the next morning (findings 236)
ONE_GAME_OUT = re.compile(r"(?:won't|will not|not) (?:play|suit up|dress)|will miss|ruled out (?:for|of)", re.I)
ONE_GAME_NOT = re.compile(r"week|month|indefin|games", re.I)
ONE_GAME_SAME_DAY_HOUR = 17  # game dates have no start time: a note posted before 5 PM ET came before that night's game
# ESPN OUT on the day of his team's game: 0 of 20 dressed (findings 235); later games keep the OUT cap
OUT_TODAY_CAP = 0.03
# a regular (dressed his team's last game, no ESPN status) whom Daily Faceoff's fresh lines leave out of tonight's game: dressed
# 4 of 45 live, Oct 8-15 (findings 509 (5), handoff 696); tonight's game only
DFO_ABSENT_TODAY_CAP = 0.15
# ... except one who dressed his team's last game (no ESPN status), at every run: at most DFO_ABSENT_PLAYED_CAP; one who sat
# it keeps DFO_ABSENT_TODAY_CAP (handoff 974, findings 5484: last pre-puck runs Nov 17-Dec 7, played last game 9 of 23
# dressed, Brier .256 -> .223 and .322 -> .251 held out by halves; sat it 4 of 26). Extends handoff 964's morning .35
# (findings 5323-5324: 6 AM runs Oct 19-Nov 19, regulars at .85+ capped at .15 dressed 7 of 19)
DFO_ABSENT_PLAYED_CAP = 0.35
# ... also for a healthy scratch (sat his team's last game, no ESPN status) left out of the day's lines (a run at or after
# REG_NEXT_SAME_DAY_UTC) when a reporter or DFO Projections posted them, not a "Last Game" copy: 12:40 runs Nov 1-19, 35 shown
# over the cap, 12.9 shown vs 2 dressed, Brier sum 5.255 -> 2.188, both halves; the same group under Last Game copies was
# calibrated (13.0 vs 14), and 6 AM lines are left alone (handoff 942, findings 4954)
# an IR skater Daily Faceoff leaves out of its lines for a game today, once the day's lines are in (a run at or after
# REG_NEXT_SAME_DAY_UTC): tonight at most this, past the practising and return news (handoff 932, findings 4664: Nov 1-16
# last pre-puck runs 207 rows shown 12.75 in all, 3 dressed; the 25 shown above .05 all sat; Brier .0295 -> .0148), and
# one with no game this season (934: Oct 20-Nov 16, 111 rows shown 6.43, 1 dressed; Brier .0221 -> .0099)
IR_ABSENT_TODAY_CAP = 0.05
# ESPN OUT the day before his team's next game (the team idle today), no practising / could return / set to return news
# and no recent illness note: that game at most this (handoff 933, findings 4668: Oct 20-Nov 16 last run the day before,
# 88 rows shown 12.25 in all, 2 dressed; the 16 shown .3+ all sat; Brier .0517 -> .0223)
OUT_TOMORROW_CAP = 0.05
# ESPN OUT or IR on a run at or after LATE_HOUR_ET with his game tonight still to start: tonight at most this, past every
# news floor, unless Daily Faceoff has a firm return / in-the-lines call; in Daily Faceoff's lines without one, at most
# OUT_IR_IN_LINES_NEXT[1] (handoff 967, findings 5370: Oct 11-Dec 3 runs 2 PM ET or later, IR 1,629 rows shown 85.2,
# 11 dressed, Brier 20.62 -> 8.98; OUT 706 rows shown 20.7, 1 dressed, Brier 2.31 -> 1.56; Fiala 0.65 and Faber 0.90
# on Nov 10 both sat)
LATE_HOUR_ET = 14
LATE_OUT_IR_CAP = 0.02
# a long ESPN note that is only week-to-week, only a timeline, or only LTIR: per-game caps (game today or tomorrow, game 2+
# days after the run) instead of 0. Week-to-week / timeline-only long notes dressed 0.04-0.21, LTIR 0.01-0.13
# (hunt14/returns, findings 489; handoff 657)
LONG_NOTE_CAPS = {"wtw": (0.05, 0.20), "timeline": (0.10, 0.30), "ltir": (0.05, 0.05)}
SEASON_OUT = re.compile(r"remainder of the (?:\d{4}-\d{2} )?(?:regular )?(?:season|campaign)|rest of the (?:regular )?(?:season|campaign)"
                        r"|season-ending|out for the (?:season|year)", re.I)
WORDNUM = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "ten": 10, "twelve": 12,
           "a couple of": 2, "a few": 3, "several": 4}
_NUM = r"(\d+|one|two|three|four|five|six|seven|eight|ten|twelve|a couple of|a few|several)"
TIMELINE = re.compile(_NUM + r"(?:\s*(?:-|to)\s*" + _NUM + r")?\s*(?:more\s+|additional\s+|to\s+\w+\s+)?(day|week|month|game)s?", re.I)
INJURY_LOG = ROOT / "data" / "injury_log.jsonl"
INJURY_NOTES = ROOT / "data" / "injury_notes.json"
INJURY_LOG_DAYS = 28
NOT_PLAYING_DRESS = 0.1  # not matched to NHL data at all
# no NHL game yet this season, no ESPN status, and Daily Faceoff's latest roster move for him a call-up in the last week:
# 657 such call-ups 2021-26 played 0.31 of their team's games the next week (0.18-0.47 by season; handoff 502)
RECALL_NEW_DRESS, RECALL_NEW_DAYS = 0.25, 7
PREV_MIN_GP = 10  # under this many games last season, use the season before (findings 216)
# no NHL game in 14+ days while the team kept playing: cap by days since his last game (handoff 19-20 audit, re-test 3)
IDLE_DRESS = ((21, 0.5), (35, 0.2))  # 15-21 days 0.5, 22-35 days 0.2, longer 0.1
IDLE_DAYS = 14  # idle longer than this: the idle cap applies


def idle_cap(days):
    return next((cap for top, cap in IDLE_DRESS if days <= top), NOT_PLAYING_DRESS)
ET = ZoneInfo("America/New_York")
LINE_PPS_SLOPE = 3.0  # points per start per unit of win probability implied by the moneyline (findings section 30; 4.1 -> 3.0 on 7,650 lined starts 2022-26, findings 4702, handoff 852)
# a skater's game with a pre-game moneyline (tonight's): points x (1 + B x (team win chance - 0.5)), B from skater_line_b (handoff
# 914, findings 4559: live Oct 16-Nov 11, 5,368 player-games, actual/site 0.988 under .40 to 1.134 at .60+; b 0.52, 95%
# 0.22-0.86; held-out MSE 1.6688 -> 1.6624, per-night rank .2946 -> .3023)
# halved to 0.25 (handoff 915, findings 4560: 2022-26 MoneyPuck pre-game odds, 144,867 skater-games, leave-one-season-out
# with an opponent control: held-out MSE B 0 1.54042, 0.25 1.53893, 0.5 1.54155; 0.25 beats 0 in 4 of 4 seasons)
# one B 0.25 (915) is now split by role (handoff 916, findings 4561): a forward at SKATER_LINE_TOP_FPG+ points a game before the line takes 0.43,
# other forwards and all defensemen 0.06 (leave-one-season-out MSE 1.53775 vs 1.53893 for one 0.25, 4 of 4 seasons)
SKATER_LINE_TOP_FPG, SKATER_LINE_B_TOP, SKATER_LINE_B_REST = 1.54, 0.43, 0.06
# a scoring forward's later games with no line yet: x (1 + SKATER_SCHED_B x (model win chance - 0.5)) from team strength and
# home ice, as the goalie schedule bonus (handoff 917, findings 4562: MSE 1.54042 -> 1.53947, 3 of 4 seasons)
SKATER_SCHED_B = 0.3
# 0.1 for a defenseman at SKATER_LINE_TOP_FPG+ and a forward under it, 0 for other defensemen (handoff 920, findings 4581:
# leave-one-season-out MSE gain positive in all four 2022-26 seasons for both groups at 0.1, not at 0.2+)
SKATER_SCHED_B_OTHER = 0.1


def skater_sched_b(pos, fpg):
    """The schedule's weight on a skater's later games with no line yet (handoffs 917, 920)."""
    top = fpg >= SKATER_LINE_TOP_FPG
    if pos == "D":
        return SKATER_SCHED_B_OTHER if top else 0.0
    return SKATER_SCHED_B if top else SKATER_SCHED_B_OTHER


def skater_line_b(pos, fpg):
    """The betting line's weight on a skater's game tonight: scoring forwards follow it, top defensemen and other forwards
    barely (916), other defensemen not at all (handoff 921, findings 4583: 4 of 4 seasons, as 920's later nights)."""
    top = fpg >= SKATER_LINE_TOP_FPG
    if pos == "D":
        return SKATER_LINE_B_REST if top else 0.0
    return SKATER_LINE_B_TOP if top else SKATER_LINE_B_REST
# this week's starts (not Season): his own points per start already carry his team's strength, so with the line or the
# schedule on top strong teams' starters read ~0.5 high. Week pricing keeps 0.4 of his gap to the league's rate this season
# (shrunk over 300 starts to 2.89), and the schedule slope drops to 3.0. 13,120 starts 2021-26: per-start error -1.5% and
# weekly goalie error -0.3%, rank flat (findings 231 (8), handoff 134)
WEEK_PPS_KEEP, WEEK_SCHED_SLOPE, LEAGUE_PPS_PRIOR = 0.4, 3.0, 300
# expected fantasy points (xG research, sections 3-5): assist-share priors (all situations, power play) and the hot/cold note
XFP_SHARE_F, XFP_SHARE_D, XFP_PRIOR_GOALS = (0.51, 0.46), (0.32, 0.57), 15
LUCK_MIN_GP, LUCK_GAP = 15, 0.15
EARLY_SHARE_K, EARLY_SHARE_GAMES = 6, 10  # goalie start shares shrink toward last season's split (findings section 41)
SEASON_SHARE_K = 15  # Season rating: games of last season's goalie split blended into this season's
# usage x efficiency skater inputs (correlation research section 4): shrinkage minutes and last season's weight
UX_PRIOR_MIN, UX_PRIOR_PP_MIN, UX_PREV_W = 300.0, 60.0, 0.5
UX_STATS = {"goals": 2, "assists": 1, "shots": 0.1, "hits": 0.1, "blockedShots": 0.5}
DISPLACED_CUT = {"F": 0.08, "D": 0.12}  # least-used healthy skater sits more when a regular returns (findings section 63)
# fill-ins in the regular's first 1-3 games back dressed 0.66 vs 0.69 predicted; low in 15/15 seasons (hunt14/sback,
# findings 515; handoff 713: post-model, every game of the week)
FILLIN_BACK_LOGIT = -0.2
# trades and claims (findings 269-272): a newcomer at his position cuts the least-used skater like a returning regular until
# the newcomer has played ARRIVAL_GAMES for the team; a departed D lifts the team's healthy D out 1-4 games by DEPARTED_D_LIFT
ARRIVAL_GAMES, DEPARTED_D_LIFT, DEPARTED_D_GAMES, DEPARTED_D_OUT = 3, 0.10, 3, (1, 4)
AGE_YOUNG, AGE_OLD = (24, 0.01), (29, 0.009)  # Season FP/G + 0.01 a year under 24, - 0.009 a year over 29 (findings 310 (3))
NEXT_UP_PP_D_FPG, NEXT_UP_PP_D_MIN = 0.15, 1.0  # Week FP/G for the D next in line when the top PP D (1+ PP min/G) is out (findings 310 (5))
SCHED_SHRINK, SCHED_WIN = 15, (-0.175, 0.594, 0.349)  # starts without a line priced by team strength (findings 70; slope WEEK_SCHED_SLOPE)
SEASON_GAMES = 84  # 2026-27 regular season per team (findings section 75); last season's inputs stay over 82
PRESEASON_INJURED = {"short": 0.45, "long": 0.3, "season": 0.0}  # rest-of-season dress share, hurt before playing (findings 74)
BAD_START_LOGIT = -1.0  # next-game start logit for a starter who gave up 5+, or was pulled after 3+ (findings 131, 163)
BAD_START_LOGIT_2 = -0.3  # ... and in the team's game after next (findings 132)
# a pull (under 45 minutes with 3+ against) rather than a full game with 5+ against: his next-game logit, rested and on night
# 2 of a back-to-back, in place of BAD_START_LOGIT (pulled, rested 0.296 shown vs 0.390 started, night 2 0.060 vs 0.253, 5 of 5
# seasons; findings 4378, handoff 834). Sized on every goalie of those 2021-26 team-games, opponents passed: rested -0.3 (Brier
# -4.2%, leave-one-season-out -3.9%), night 2 +1.4 (79 cases: Brier -13%, 5 of 5 seasons; larger fit 2021-24 better but
# not 2024-26)
PULLED_NEXT_LOGIT, PULLED_NIGHT2_LOGIT = -0.3, 1.4
BREAK_LOGITS = ((7, 1.5), (4, 0.4))  # team's next game 4-6 / 7+ days after its last: last starter's next-game logit (findings 196)
# second night of a back-to-back, night-1 starter's logit: the team's no. 1 rests more, a backup who played goes again (findings 200)
B2B_NIGHT2_NO1, B2B_NIGHT2_OTHER = -0.8, 0.9
# ... and a further push for that backup when he also started the game before night 1, a run of 2+ (handoff 830: 2021-26
# night-2 replay, 169 cases shown 0.05-0.09 vs 0.14-0.28 started, under-called in 5 of 5 seasons; held-out Brier -1.6%)
B2B_NIGHT2_OTHER_RUN = 0.8
# back-to-backs still ahead in the week, the no. 1's start logit (most starts in the team's last 20, ties to the last starter):
# night 1 (every one still ahead this week, findings 277), night 2 of that pair, night 2 of a pair further ahead, and every other game except the
# shipped night-2 case above. 2021-26 replay of 12,960 team-game mornings: Brier -0.6%, no. 1 week-sum error -0.7%, better
# in 5 of 5 seasons (findings 231, handoffs 133 and 190)
B2B_AHEAD_NIGHT1, B2B_AHEAD_NIGHT2_NEXT, B2B_AHEAD_NIGHT2_LATER, NO1_ORDINARY_LOGIT = -0.4, -1.2, -0.6, 0.15
# ... at half size in an even tandem (top two goalies within one start of the team's last 20; findings 402, handoff 451)
EVEN_TANDEM_B2B_SCALE = 0.5
# early season (team under EARLY_SHARE_GAMES games): a roster goalie with no start for the team yet, every game this week
# (third goalies read 0.21 against 0.07 actual, night 2 0.33 against 0.15; 15 seasons, findings 402, handoff 450)
EARLY_NO_START_LOGIT = -0.75
# the no. 1 started night 1 and rests night 2: the chain logs his backup as night 2's starter, which carries him into the
# game after it (no. 1 0.687 there vs 0.804 actual). Every other goalie's logit for that game; held-out Brier -4.4%,
# 5 of 5 seasons, calibrated after (findings 222, handoff 223)
AFTER_NO1_REST_OTHER_LOGIT = -1.0
# the last starter 5-7 straight team games in: rested next game more than the model sees; 8+ are workhorses (findings 202)
STREAK_LOGIT, STREAK_RANGE = -1.0, (5, 7)
# ... and outside night 2 of a back-to-back, next game: a last starter who isn't the no. 1 on a run of 2+ goes again more
# (shown 0.33 vs 0.46 started, under in 5 of 5 seasons), a no. 1 on a run of 3-7 less (0.74 vs 0.65, over in 5 of 5);
# 2021-26 replay of 9,539 rested games, findings 4371, handoff 831. Sized on every goalie of the team-game after the
# chance is shared out (leave-one-season-out picks 0.9-1.1 and -0.6 to -0.8): Brier -4.7% and -1.7% on those team-games
RUN_BACKUP_LOGIT, RUN_BACKUP_MIN = 0.9, 2
RUN_NO1_LOGIT, RUN_NO1_RANGE = -0.6, (3, 7)
# ... and on top of those, any last starter on a run of exactly 2 or of 3-7 (no. 1 or not): live Oct 17-Nov 14, the morning
# run's unconfirmed calls showed run 3-7 at 0.759 and 2 at 0.604 but 0.481 and 0.536 started (handoff 924, findings 4617).
# Sized by the build thread: with 922/923 applied first, every run window Oct 17-Nov 14 (741 goalie-rows, rested, not
# Confirmed/Likely) Brier -0.0038 at this size, -0.0071 at -0.5/-1.0; but the 2021-26 replay (no Daily Faceoff, 9,417 rows)
# got worse at full size in 5 of 5 seasons (+0.0051). Nearly all those morning cases were Daily Faceoff's unconfirmed pick
# (50 of 52, shown 0.775, started 0.500), which the replay never sees: so only the run goalie who is that pick, 8 h+ before
# the puck (under 8 h, after 923's odds, he is about right: 0.71 vs 0.69), at full size (handoff 925, findings 4620)
RUN_ANY_LOGITS = (-0.5, -1.0)
# Daily Faceoff's unconfirmed pick is his team's share-of-last-10 leader (not 922's backup) on a rested game after another
# goalie started the last one: shown 0.73-0.78 but started 0.89-0.91 in every run window (238 cases Oct 17-Nov 14). With
# 922/923 applied, all windows' goalie-rows Brier -0.0037 for this and the pick-only run rule vs -0.0014 for 924 as first
# shipped, better in every window and both halves (handoff 925, findings 4620)
DFO_LEADER_BACK_LOGIT = 0.8
ROTATION_LOGIT, ROTATION_STARTS = -1.2, 6  # last starter's next game when the last 6+ starts strictly alternate (findings 227)
PATTERN_LOGITS = {(3, True): 0.8, (3, False): -0.4, (4, False): -0.8}  # last starter's next game in a repeating A A B or
# A A B B pattern: (period, the pattern keeps him in) -> shift; a period-4 stay gets nothing (findings 243)
ROTATION_LATER_LOGIT = -0.6
# two goalies started the last 10: by the last starter's last-6 start string (oldest first, 1 = he started), a cut to
# the other goalie's next game (findings 246): the no. 1 back after a single spot start (ends 1 1 1 0 1), a goalie
# answering the other's two starts with three straight (ends 0 0 1 1 1), a rotation after a double (1 1 0 1 0 1)
LAST6_OTHER_LOGITS = {"110101": -0.6, "11101": -1.0, "00111": -1.2}
# three goalies started the last 10: the next start goes to the recent ones more than the model sees; a cut to each of
# the three whose latest start was 3+ team games ago (findings 247: 0.20 against 0.12 actual, Brier -1.8%, every season)
THREE_GOALIE_IDLE_LOGIT = -1.0
# a goalie who changed teams over the summer and isn't the no. 1 starts the team's next game less often while the team has
# played 16 or fewer (0.275 predicted vs 0.224 actual, 14 of 15 seasons; findings 528 (3), handoff 731)
OFFSEASON_MOVER_NEXT_LOGIT, OFFSEASON_MOVER_GAMES = -0.35, 16
# the team's opening-night starter starts its next game more often in its first 2 games, not night 2 of a back-to-back
# (findings 528 (4), handoff 733)
OPENING_STARTER_LOGIT, OPENING_STARTER_GAMES = 0.3, 2
# the no. 1 on a team where 3+ goalies started the last 10, every game after the next (handoff 626): his week starts were
# 1.315 against 1.454 actual on such teams, 2021-26
THREE_GOALIE_NO1_LOGIT = 0.5
# the no. 1 on any night that isn't night 2 of a back-to-back: rested no. 1s started 0.615 of next games vs 0.586 given; on the
# reported chance, not the chain (handoff 363, ledger 1455: 15 of 15 seasons better at +0.05, worse in 2023-24 in the chain)
RESTED_NO1_LOGIT = 0.05
# another goalie started the team's last game, win or lose: the no. 1 started 0.571 of the games after vs 0.528 given; on
# the reported chance, every game left (handoff 364, ledger 2137: 15 of 15 seasons better at +0.1, the chain version weaker)
NO1_AFTER_OTHER_LOGIT = 0.1
# night 2 of a back-to-back after another goalie started night 1: the rested no. 1 started 0.865 of those games vs
# 0.809 given, 2021-26 (findings 551, ledger 2706, handoff 756); the next game only. Handoff 832 re-sized it from +0.6 on
# the fuller replay (week window, form, opponents passed as live): the no. 1 was shown 0.860 vs 0.741 started; every goalie
# of those team-nights Brier -4.8%, leave-one-season-out picks 0.0/-0.1, 4 of 5 seasons better (findings 4374)
B2B_NIGHT2_RESTED_NO1_LOGIT = -0.1
# a rested next game (not night 2) after another goalie started the team's last 2+ games: the no. 1 started 0.385 vs 0.443
# shown (findings 4374, handoff 832); on the reported chance, the next game only. Sized on every goalie of those team-games:
# Brier -0.9%, leave-one-season-out picks -0.2/-0.3, 4 of 5 seasons better
NO1_AFTER_OTHER_RUN_LOGIT = -0.2
# night 2 of a back-to-back, before Daily Faceoff confirms: no goalie's reported chance above NIGHT2_CAP, the rest shared
# by the others' odds (favourites shown 0.91-0.92 vs 0.78-0.88 started, 5 of 5 seasons; findings 4377, handoff 833). Sized on
# every goalie of 2021-26 night-2 team-nights, opponents passed: Brier -1.09%, leave-one-season-out -0.95%, 4 of 5 seasons
# better and 2024-25 flat (0.88 was worse in 2023-25)
NIGHT2_CAP = 0.90
# the next game is night 2 and the favourite is the goalie who rested on night 1: cap NIGHT2_CAP_RESTED instead (handoff 958).
# At 0.90 the night-1 starter never showed under 0.10 (live 6 AM: 2.36 starts for Friday's 24, 1 went again). 2023-26 replay
# with B2B_NIGHT2_MONTH, non-pulled: Brier Oct-Nov -3.3%, Dec-Apr -0.8%, 5 of 6 season-bands better (0.97 close, 0.99 worse)
NIGHT2_CAP_RESTED = 0.95
# both nights of a back-to-back still ahead, before Daily Faceoff tags night 2 (Confirmed or Likely): the first night's
# favourite's second-night chance at most B2B_PAIR_CAP minus his first-night chance, the cut shared by his partners by their
# chances (handoff 990, findings 5858). Replay on main's 12:41 PM pages Oct 14-Dec 14: the favourite's night 2 was shown
# 27.5 vs 16 started the same day, 34.3 vs 28 the day before, 37.5 vs 23 two days before; night-2 Brier sums -7.6%, -1.2%,
# -4.5%, 5 of 6 halves better (1.0, 1.05 and 1.2 each worse at one lead). One goalie starts both nights 8.5-10.8% of the time.
B2B_PAIR_CAP = 1.1
# any game Daily Faceoff hasn't tagged him Confirmed or Likely for (no pick, a plain pick of him, a pick of his partner): his
# start chance at most this, the cut to the team's other goalies in proportion (handoff 944, findings 4960: Nov 1-19 live
# untagged .75+ calls 383.2 shown vs 354 started, tagged 168.6 vs 170; Brier sums improve at the day-ahead, 6 AM, 9 AM and
# 12:40 runs in both halves, more than at .90)
UNTAGGED_START_CAP = 0.85
# ... sized by the team's days off before the game (handoff 945, findings 4962, re-measured with the partner's share: Nov 1-20
# Brier sums, 1 day off none 226.16, .85 221.01, .75 216.44, better in both halves; night 2 of a back-to-back 23.32 with no
# cap vs 24.89 at .85; 2+ days off even, so .85 stays)
UNTAGGED_ONE_DAY_OFF_CAP = 0.75
# ... except a goalie who didn't start the team's last game (a change): .85 for the next game (handoff 982, findings 5631:
# pinned at .75 such goalies started 139 of 155 at the last run of each slot Oct 13-Dec 13; Brier sums with the partner's share
# .75 101.99, .85 97.01, better in both halves since Nov 21 and at every run slot; repeats right, 105 of 152)
UNTAGGED_CHANGE_ONE_DAY_CAP = 0.85
# early season, each skater's Season moves toward ESPN's draft market: x exp(C x E x (ADP pct - Season pct)), E fading to 0
# at K team games; off when ESPN's ADP has under MIN distinct values (its stored 2025-26 ADP is all 230). Held out
# Spearman +0.014 / +0.010 (2023-24 / 2024-25) at the Oct 20 Monday, 0.6 in both folds (findings 556, handoff 757)
ADP_PULL_C, ADP_PULL_K, ADP_MIN_DISTINCT = 0.6, 20, 20
# the same pull within goalies, on the Season: goalie board +0.025 / +0.021 held out (findings 557, handoff 758)
ADP_PULL_C_G, ADP_MIN_DISTINCT_G = 1.0, 10
# the Week's pts/game toward the draft market in the first weeks, its own factor (757's on the Week loses in 2024-25):
# next-week FP/G Spearman +0.0064 / +0.0049 held out, both folds c 0.4 (findings 557, handoff 759)
ADP_WEEK_C, ADP_WEEK_K = 0.4, 12
# no. 1 back from 5+ team games without a start, his first start back in the team's last 2 games: next game 0.363 vs 0.247,
# later 0.433 vs 0.357 (hunt14 gback, findings 514; handoff 711: 15 of 15 seasons better at +0.5, +0.7 and up worse in 2023-24)
BACK_SPELL_GAMES, BACK_SPELL_SHARE, BACK_NO1_LOGIT = 5, 0.5, 0.5
# the rest of the week after those next-game rules: the last starter read high in two later games (findings 249, every
# season): a strict rotation's third game (0.48 against 0.37 actual) and, when no rotation, pattern, last-6 or
# three-goalie rule fires, the game after next (0.56 against 0.51)
ROTATION_THIRD_LOGIT, PLAIN_SECOND_LOGIT = -0.9, -0.45
# the no. 1 in the next game: a Sunday or Monday game after one day off (findings 254-255, handoff 291), else a road game
# that isn't night 2 of a back-to-back (findings 257, handoff 292); both picked in every fold, 2021-26
SUNMON_REST1_NO1_LOGIT, ROAD_NO1_LOGIT = -0.6, -0.3
# the no. 1's start logit by opponent, form and rest (findings 262-263, handoff 333): + NO1_OPP_LOGIT x the opponent's
# points% to date (shrunk OPP_SHRINK_GAMES toward last season) minus OPP_CENTER, per OPP_SCALE, clipped at +-OPP_CLIP;
# + NO1_NONWIN[0] + NO1_NONWIN[1] x his straight starts without a win (cap NO1_NONWIN_CAP), at NO1_NONWIN_LATER weight
# for games 2+ ahead; + NO1_REST[1] when the game is NO1_REST[0]+ days after the team's previous one
NO1_OPP_LOGIT, OPP_CENTER, OPP_SCALE, OPP_CLIP, OPP_SHRINK_GAMES = 0.2, 0.55, 0.10, 2.0, 10
NO1_NONWIN, NO1_NONWIN_CAP, NO1_NONWIN_LATER, NO1_REST = (0.2, -0.25), 3, 0.5, (3, 0.4)
# the no. 1's next game only: after he started one night of a back-to-back and the next game is 2 days after night 2
# (findings 264-265, handoff 334); after a backup started and didn't win the last game; after the latest backup start was a
# win 2-3 team games ago (findings 266-267, handoff 335)
NO1_SPLIT_B2B, NO1_AFTER_BACKUP_LOSS, NO1_AFTER_BACKUP_WIN = 0.8, 0.8, -0.6


def three_goalie_idle(seq):
    """The goalies to cut next game when exactly three started the team's last 10: those not among the last 3 starters."""
    if len(set(seq[-10:])) != 3:
        return set()
    return set(seq[-10:]) - set(seq[-3:])


def last_six_cut(seq):
    """The other goalie's next-game cut for the last starter's last-6 string, 0 when no string fires or more than two
    goalies started the last 10 (findings 246)."""
    if len(seq) < 10 or len(set(seq[-10:])) != 2:
        return 0.0
    s6 = "".join("1" if x == seq[-1] else "0" for x in seq[-6:])
    key = s6 if s6 == "110101" else s6[-5:] if s6[-5:] in ("11101", "00111") else None
    return LAST6_OTHER_LOGITS.get(key, 0.0)  # ... and the goalie due next, in the game after next unless it's night 2 of a back-to-back (findings 228)
# both were fit from a team's 11th game. Through its 10th a no. 1 on night 2 still shows about 7% against 3% real (2021-26 replay
# with every rostered goalie, n=125, better in 5 of 5 seasons): an extra shift on his share after the split. The streak shift
# already fits there (68% against 63%, and a larger one scores worse) (findings 213, handoff 105)
EARLY_GAMES, B2B_NIGHT2_NO1_EARLY = 10, -1.0
# night 2 of a back-to-back before Daily Faceoff news: the night-1 starter's logit by month (handoff 958, findings 5233-5247).
# Teams have nearly stopped going back to him (2023-26: 3.6% Oct-Nov, 7.7% Dec-Apr; this season 1 of 113); not after a pull,
# and not once Daily Faceoff names a Likely goalie or a pick other than him (its 6 AM carry-over of last night's starter is no news)
B2B_NIGHT2_MONTH = {10: -1.0, 11: -1.0, 12: -0.3, 1: -0.3, 2: -0.3, 3: -0.3, 4: -0.3}
WIN_LOGIT, LOSS_LOGIT = 0.25, -0.2  # next-game start logit after any other win, or loss in regulation or OT (findings 133)
LOSS_34_LOGIT_2 = -0.2  # ... and a 3-4 goal loss also lowers his game after next (handoff 625; bad starts keep theirs)
LOSS_LOGITS = {3: -0.35, 4: -0.65}  # ... graded by goals against when the loss wasn't a bad start: 3 or 4 against cut deeper (findings 225)
LOW_GA_WIN_LOGIT = 0.3  # ... plus this after a win allowing 0-1 goals (findings 163)
# a starter who got no decision left early, nearly always hurt: next-game start 0.45 against 0.12 actual (findings 163),
# and he stays out a median of 6 team games, so the cut lasts: games 2-4 read 0.51-0.59 against 0.19-0.22 actual
# (findings 164). Games 2+ are fit after the later-game softening, so they are divided by LATER_GAME_TEMP here.
NO_DECISION_LOGIT = -2.3
NO_DECISION_LATER = (-2.0 / 0.8, -1.4 / 0.8)  # game after next, then every game after that
NO_DECISION_GAMES = 16  # covers a two-week playoff round
# ... and his Season start share runs high until he starts again: 0.48 against 0.33 of the next 20 starts (findings 167)
NO_DECISION_SEASON = 0.68
PRIOR_TOP_CAP = 0.7  # the early-season prior's top share of last season's starts, at most (findings 234; replaced a 70-start floor)
INJURED_TAKER_WEIGHT = 0.5  # an injured partner's weight when a goalie's lost Season share is handed out (findings 234)
# a goalie who came on in relief in the team's last game looks like an idle backup, since only starts are counted, but
# he starts next more often (0.47 against 0.58 after a pulled starter; third goalies and call-ups 0.23 against 0.47):
# start-logit shifts for the next game and later games, plus more for one with 0-3 of the last 20 starts (findings 170)
RELIEF_LOGITS, RELIEF_RARE_LOGIT, RELIEF_RARE_STARTS = (1.2, 0.9), 0.5, 3
# Daily Faceoff's "Likely" starter starts that game at least this often: the earliest Likely tag per team-game was right
# 61 of 61 live, Oct 8-24 (findings 463 (6), 4083; handoffs 617, 807). Daily Faceoff's all-news feed keeps the tags back to
# 2021: earliest Likely tag per team-game started 2,954 of 2,989 = 98.8%, 97.6-99.7% every season; Brier 0.01304 at 0.95,
# 0.01158 at 0.985 (findings 4719, handoff 867)
LIKELY_START_FLOOR = 0.985
# Daily Faceoff's plain projected starter for tonight (status not Confirmed or Likely): his start odds x1.65 when the run
# is 8 h or more before the puck, x3.32 under 8 h; the team's other goalies share the rest. Today's game only, before the
# night-2 cap and the Likely floor (handoff 849, findings 4535: day-split hold-out Brier .1544 -> .1496 and .1720 -> .1433)
DFO_PICK_ODDS = ((8, 1.65), (0, 3.32))
# ...but 8 h+ out, a pick who is not his team's share-of-last-10-starts leader (another goalie on the roster has more of the
# last 10) is the news itself: backup picks started 75% of 108 Oct 16-Nov 11 but showed 54%; x4.8 held-out Brier .2010 ->
# .1685 (halves 4.9 / 4.75). The no. 1 and tied picks keep x1.65 (handoff 922, findings 4604). Under 8 h a backup pick gets
# x6 for x3.32: last pre-puck runs, backup picks started 88% of 49 but showed 61%; Brier .1198 -> .1052 (handoff 923, findings 4605)
DFO_PICK_BACKUP_ODDS = ((8, 4.8), (0, 6.0))
# ...and on runs before 8 AM ET, a pick who started his team's last game is often DFO carrying him over (54% started, shown
# .58), while a pick of anyone else is news (86% started, shown .76): his start logit -/+ this, the team's total kept
# (handoff 976, findings 5529; build re-measure with partners renormalised, main's 5-8 AM runs Oct 13-Dec 9, 669 team-games:
# all goalies' Brier .1701 -> .1678, before Nov 21 .1722 -> .1713, after .1666 -> .1619, night 2 .0847 -> .0790)
DFO_MORNING_PICK_LOGIT, DFO_MORNING_HOUR = 0.35, 8
# ...and from 8 AM ET on a change pick still gets +DFO_MORNING_PICK_LOGIT (started 111 of 127 shown 102.0 since Nov 21),
# a repeat pick nothing (81.4 shown vs 82). Handoff 977, findings 5530; build re-measure with partners renormalised, main's
# 8-12 AM runs Oct 13-Dec 9: all goalies' Brier .1619 -> .1559, before Nov 21 .1701 -> .1625, after .1468 -> .1440.
# Widened to 4 PM ET (handoff 978, findings 5531): main's noon-4 PM runs, change picks shown 140.8 vs 163 started; all
# goalies' Brier .1590 -> .1529, before Nov 21 .1684 -> .1603, after .1427 -> .1401. And on to midnight (handoff 981, findings
# 5555): main's first 4 PM+ run each day Oct 13-Dec 10, change picks shown 55.5 vs 63 started; all goalies' Brier .1293 ->
# .1229, before Nov 21 .1355 -> .1290, after .1195 -> .1133, night 2 .0913 -> .0838
DFO_CHANGE_PICK_UNTIL = 24
LATER_GAME_TEMP = 0.8  # start logits for games 2+ ahead are scaled by this: the chained week runs overconfident (findings 134)
# a goalie in his first 1-3 starts for a new team after a trade or claim: the team got him to play him, but his old-team
# starts don't count, so he reads as a backup (next-game start 0.20 against 0.32 actual, findings 156)
NEW_TEAM_START_LOGIT, NEW_TEAM_STARTS = 1.0, 3
# goalies on today's roster take ~94% of a team's next 20 starts; call-ups, claims and injury fill-ins take the rest,
# so the Season start share is scaled down (a no. 1 read 0.71 against 0.65 actual, findings 161)
SEASON_SHARE_SCALE = 0.88
# ... and it leans toward the goalie stopping more pucks than his partners: + intercept + slope x (his save% minus the
# start-weighted save% of the team's other starters this season, x 100), both shrunk as in shrunk_save_pcts; refit on
# this function's own shares, 2023-26 goalie-Mondays (findings 330 (1), handoff 270)
SAVE_GAP_SEASON = (0.008, 0.0485)
# ... and each game's start logit (not night 2 of a back-to-back): + SAVE_GAP_NEXT x the same gap clipped at +-SAVE_GAP_CLIP
# (no. 1 out-saving his partner by 1+ shown 0.615 vs 0.662 started, 1+ worse 0.458 vs 0.395, 5 of 5 seasons; findings 4393,
# handoff 835). Handoff 836 re-sized it from 0.3 on every goalie of 2021-26 rested team-games after the team's chances are
# shared out: all teams Brier -1.00% (0.3: -1.05%), two-goalie teams -0.93% (0.3: -0.84%, every held-out season picks 0.2),
# a no. 1 out-saving his partner by 1+ shown 0.729 vs 0.722 started (0.3: 0.753); 5 of 5 seasons better
SAVE_GAP_NEXT, SAVE_GAP_CLIP = 0.2, 3.0
# a healthy goalie's Season share after the save% gap stays at least min(his share, 0.03), and a healthy goalie taking over
# an out-for-season one's share weighs at least 0.1 (handoff 446)
GOALIE_SEASON_FLOOR, GOALIE_TAKER_MIN = 0.03, 0.1
SAVE_SHRINK, LEAGUE_SAVE_PCT = (600, 1000), 0.902
# goalie Season values ran wider than what goalies went on to score (top eighth 2.55 against 2.14, bottom 0.21 against 0.33),
# while skaters' are calibrated: intercept + slope x (Season share x pts/start) for a goalie with any share puts them on the
# skaters' scale for the pooled board, keep values and trades; refit on this site's Season values, 2023-26 Mondays
# (findings 330 (2), handoff 271)
GOALIE_SEASON_SCALE = (0.32, 0.72)
# pulled (under 40:00 of ice time) in his last start, without the no-decision cut: his rest-of-season share came in
# 0.03 below (0.361 against 0.331); refit on this site's shares, 2023-26 Mondays (findings 330 (3), handoff 272)
PULLED_SEASON, PULLED_TOI = 0.03, 2400
# out 6+ team games: a skater who dressed for most of last season comes back sooner than the lineup chain expects,
# a high scorer slightly later than his rate suggests; logit += a x last season's dress rate + b x Season FP/G, fitted with
# model/season_dress.json's logit as offset, 2023-26 (findings 330 (4), handoff 273)
DURABLE_OUT = (0.31, -0.10)
# games this season (capped at 40, over 40) in the same logit: a skater new to the NHL (no games last season) who has stuck
# keeps his spot and one with 5 or fewer goes back down (findings 350 (2), handoff 311); one who played 1-40 games last
# season and has stuck this season keeps his too (findings 350 (3), handoff 312). Fitted with the live logit as offset
NEW_PLAYER_SEASON, FEW_GAMES_SEASON, PART_TIMER_SEASON = 0.41, -0.26, 0.38
# Daily Faceoff news in the same logit (findings 360 (1), handoff 330), fitted with the live chain as offset 2021-26:
# out now and sent down since his last game: a + b x ln(1 + team games out); in the lineup and called up in the last
# NEWS_RECALL_DAYS: a + b x min(GP, 40)/40; latest injury item since his last game says season-ending / surgery
NEWS_SENT_DOWN, NEWS_CALLED_UP, NEWS_RECALL_DAYS = (-0.82, 0.18), (-0.18, 0.18), 60
# ... re-fit on the cleaned flag (NEWS_VERSION 12, handoff 841): LOSO -1.77 / -0.29 (held out -1.76 to -1.79); flagged rows
# 2023-26 dressed 0.111 of the rest, shown 0.116 (was 0.142 at -1.5)
NEWS_SEASON_OUT, NEWS_SURGERY = -1.8, -0.3
# a conditioning loan: dressed 0.20-0.44 of the rest vs 0.11-0.18 predicted (hunt14/snotes, findings 505 (5), handoff 688)
NEWS_CONDITIONING_SEASON = 0.5
# Season dress logit for a skater out now from ESPN's own note: its stated timeline as a share of his team's games left
# (findings 488, handoff 658), and out for the season (handoff 659; also when Daily Faceoff says so, handoff 841)
SEASON_TIMELINE_C, ESPN_SEASON_OUT = -0.6, -3.0
# ESPN-listed after playing his team's last game: dressed 0.61-0.70 of the rest vs 0.66-0.78 predicted (hunt14/snotes,
# findings 505 (4), handoff 687); a note posted from the day before that game, not a personal, scratch or demotion note
LISTED_PLAYED_SEASON = -0.3
NOT_INJURY_NOTE = re.compile(r"personal|healthy scratch|scratched|assigned|sent down|reassigned|demot|loan", re.I)
NEWS_INDEFINITE = -0.3  # "out indefinitely", "long-term", "several months" without season-level wording (findings 371, idea 963)
NEWS_STALE_DAYS = 2
# lineup spots per team (12 F, 6 D) and the slack weights on the Season dress logit (findings 370, handoff 350)
LINEUP_SPOTS = {False: 12, True: 6}
LINEUP_SLACK = (1.34, 2.84)
# last season's regulars (MISSING_REG_GP+ games) with no NHL game yet this season: they come back and take games from the
# skaters filling in, which the slack (skaters with games this season) can't see. Season dress logit += c x W x K/(K + team
# games), W = their last-season TOI/G / 15 min (F) or 20 min (D), summed per last season's team; team MISSING_REG_MIN_TG+
# games (handoffs 509, 513, findings 402: Season Spearman +0.0003 all / +0.0007 free agents, every test season)
MISSING_REG_C, MISSING_REG_K, MISSING_REG_GP, MISSING_REG_MIN_TG = -0.08, 20, 40, 3
# rookies picked in the top 24 dress for more of the rest of the season than the Season share says (hunt14/rookies,
# findings 477, handoff 632): first NHL season within the last two, at most 60 NHL games over the last two seasons
ROOKIE_PICK_SEASON_LOGIT, ROOKIE_PICK_MAX, ROOKIE_PICK_GP = 0.3, 24, 60
# Week: those regulars with a Daily Faceoff injury or roster-move item in the last WEEK_MISSING_NEWS_DAYS count in the Week
# slack sums as WEEK_MISSING_A x K/(K + team games) x last-season TOI/G / (15 F, 20 D) players on every date, from the team's
# 3rd game (handoff 510, findings 402: Brier -0.023/-0.036 points, both held-out seasons)
WEEK_MISSING_A, WEEK_MISSING_K, WEEK_MISSING_GP, WEEK_MISSING_NEWS_DAYS, WEEK_MISSING_MIN_TG = 0.5, 20, 40, 30, 3
# Week: per team game, the same open spots from the per-game Week chances themselves; logit += over x min(s, 0) + room x
# max(s, 0), s = open spots / 3 (handoff 489, findings 402: Brier -0.50 / -0.57 points, fits 2.23/1.14 and 1.98/0.96)
# handoff 517: over-full side 2.0 -> 2.8 in a joint refit after 515-516 moved the scratch lifts (findings 402)
WEEK_SLACK = (2.8, 1.0)
# healthy regulars (dressed his team's last game at DEPTH_TOI+ minutes, no injury listing) dress more than the Week model
# gives them: + this on the logit after the slack fit, outside its sums (handoff 355, findings 317: site 0.951 vs actual 0.981
# live Oct 9-13; still ~0.96 after the boosted Week model and the slack fit)
HEALTHY_REG_LOGIT = 0.5
# a regular (Season stay-in-lineup chance boost_dress REG_NEXT_MIN_BOOST+) who dressed his team's last game, has no ESPN
# status, no week news and isn't left out of Daily Faceoff's lines, still shown REG_NEXT_RANGE for his next game after every
# other step: + this on that game's logit, capped at REG_NEXT_CAP (handoff 928, findings 4648: Oct 9-Nov 8 shown .842 dressed
# .931, fit +0.8; held out Nov 9-15 shown .833 dressed .947, Brier .0665 -> .0520)
REG_NEXT_LOGIT, REG_NEXT_CAP, REG_NEXT_MIN_BOOST, REG_NEXT_RANGE = 0.8, 0.97, 0.7, (0.3, 0.9)
# ... and any skater shown GAMEDAY_REG_RANGE for a game today, whatever his boost_dress, straight to the cap at any run
# (handoff 973, findings 5480: last pre-puck runs Nov 17-Dec 7, 866 rows shown 799.0 dressed 853; held out by halves
# squared error 12.30 -> 9.92 and 5.26 -> 3.08)
GAMEDAY_REG_RANGE = (0.7, 0.97)
# ... from GAMEDAY_LOWBOOST_MIN when his boost_dress is under REG_NEXT_MIN_BOOST (handoff 975, findings 5488: 6 AM-noon runs
# Nov 17-Dec 7, low-boost skaters who dressed the last game shown .70-.90: 130 rows, 111.7 shown vs 110 dressed, the floor
# raised squared error 16.17 -> 18.92, worse in both halves; .90-.97 still gains)
GAMEDAY_LOWBOOST_MIN = 0.9
# ... and once the day's lines are in (a run at or after REG_NEXT_SAME_DAY_UTC, his next game today) straight to the cap
# (handoff 930, findings 4651: Oct 20-Nov 15 noon and evening same-day rows 111, shown .84, all 111 dressed)
REG_NEXT_SAME_DAY_UTC = (16, 30)
# ... and any skater with no ESPN status or week news who dressed his team's last game and is in Daily Faceoff's lines for
# a game today, on those runs: at least this (handoff 931, findings 4652: Oct 20-Nov 15, 670 rows shown under .945, shown
# .879, dressed .984; depth players 256 rows shown .837, dressed .965); 0.98 since handoff 956 (findings 5130: Nov 10-23,
# last run before each puck, skaters shown exactly .95 dressed 463 of 470, Brier .0159 -> .0147, both halves)
IN_LINES_SAME_DAY_FLOOR = 0.98
# ... and for a skater ESPN tagged day-to-day, out or IR today or yesterday who has no tag now, whether or not he dressed
# last game or has news: 89 rows Oct 20-Nov 16 shown 82.99, 88 dressed; the 46 under .95 dressed .978 (findings 4676,
# handoff 935)
BACK_IN_LINES_DAYS = 1
# a healthy depth skater (under DEPTH_TOI, not left early) with FIGHT_PIM+ penalty minutes in his last game keeps his spot:
# + this on the same step (handoff 356, findings 323: +0.065/+0.092 dressed over the site's chance, offset +0.75/+0.57)
FIGHT_LOGIT, FIGHT_PIM = 0.5, 5
# before that: the first home game after WEEK_TRIP_MIN+ straight road games brings skaters who missed games back (+0.1) and
# sits regulars a little (-0.6 x (1 - p)); out WEEK_OUT_LONG_GAMES+ straight games, +0.05 a game further into the week
# (handoff 500, findings 402: Brier -0.085 / -0.111 points on top of the slack)
WEEK_HOME_AFTER_TRIP, WEEK_TRIP_MIN = (0.1, -0.6), 2
WEEK_OUT_LONG, WEEK_OUT_LONG_GAMES = 0.05, 3
# ESPN's preseason projected FP/G blended into the Season FP/G (after the age term) with weight a + b g + c g^2,
# g = min(GP, 40)/40: 0.29 at 0 games, about 0.07-0.08 from 30 games on (findings 360 (2), handoffs 331-332)
ESPN_PROJ_BLEND = (0.29, -0.57, 0.35)
# Season FP/G over-reacts to a change in ice time vs last season seen in a few games: pull it back, gone after 10 games
# (handoff 507, findings 402: Season Spearman +0.0002 all / +0.0004 free agents, every test season)
SEASON_TOI_CHG_C, SEASON_TOI_CHG_K, SEASON_TOI_CHG_GAMES = -0.28, 3, 10
SEASON_TOI_CHG_CAP = 5.0  # minutes (handoff 512)
# boosted models trained on 16 seasons (model/train_boost.py, scripts/season_boost.py; findings 360 (3)-(4), handoff 332):
# the Season dress logit moves BOOST_DRESS_W of the way to the boosted one, and the Season FP/G gains
# (boosted - FP/G) x (a + b g). The ESPN weights above were refitted jointly with these, leaving one season out over 2021-26
BOOST_DRESS_W = 0.56
# Week dress logit shifts from Daily Faceoff news since his last game (handoffs 406-408, ideas 1137-1139, findings 400;
# hunt13/p_week*.py: Brier on out-now player-games -5.2% / -5.8% in 2024-25 / 2025-26, all rows -2.1% / -2.6% with 407-408).
# Handoff 428 (idea 1180, hunt13/p_stack_fast.py): practice, skate, gtd, dtd, wtw and the timeline refit on top of the boosted
# model once stat lines stopped reading as timelines; a timeline 7+ days past the game, or one already run out (timeline_up)
WEEK_NEWS = {"practice": 1.55, "skate": 1.19, "gtd": 0.37, "ret": 0.5, "dtd": 0.16, "wtw": -0.21, "long": -0.7, "timeline": -1.25,
             "timeline_up": 0.17, "down_out": -1.1, "down_in": -1.4, "hurt_out": -2.1, "hurt_dtd": -1.9}
WEEK_NEWS_TIMELINE_DAYS = 7
# league-wide F/D scoring drift into the Season FP/G (handoff 405, idea 1118: +0.0002 full board, +0.0005 free agents)
DRIFT_W, DRIFT_MIN_GP = 0.5, 10
# the Week's per-game dress logits move BOOST_WEEK_W x (logit(b) - logit(mean of his per-game chances)), b = a 16-season
# boosted next-week dress share (model/season_boost_week.json) clipped to BOOST_WEEK_CLIP, after the other per-game shifts
# and the news terms (handoffs 411-414, ideas 1142, 1161-1168: with its injury-news inputs and 406-408, Brier -5.1% / -9.6%
# in 2024-25 / 2025-26, Week Spearman +0.008)
BOOST_WEEK_W, BOOST_WEEK_CLIP = 0.9, (0.005, 0.995)
BOOST_FPG_BLEND = (0.60, -0.37)  # an older stored copy (the fetch has failed since) adds nothing
# a goalie whose last game last season was for another team: his last-season pts/start, for the Season rating only, moves
# by this x (his team's points% last season - his old team's); 3 is the scoring math, a win is worth 3 more than a loss
# (findings 330 (5), handoff 274)
MOVER_PPS_BETA = 3.0


def bad_start(g):
    """5+ goals against, or under 45 minutes on ice with 3+ against."""
    return g["ga"] >= 5 or (g["toi"] < 45 * 60 and g["ga"] >= 3)


class PulledShift(tuple):
    """last_start_shift for a pulled starter: goalie_starts swaps the next game's shift for PULLED_NEXT_LOGIT or, on night 2
    of a back-to-back, PULLED_NIGHT2_LOGIT (handoff 834)."""


def last_start_shift(g):
    """Start-logit shifts for the goalie who started the team's last game: (next game, game after next)."""
    if g["toi"] < 45 * 60 and g["ga"] >= 3:
        return PulledShift((BAD_START_LOGIT, BAD_START_LOGIT_2))
    if bad_start(g):
        return (BAD_START_LOGIT, BAD_START_LOGIT_2)
    if g.get("wins"):
        return (WIN_LOGIT + (LOW_GA_WIN_LOGIT if g["ga"] <= 1 else 0.0), 0.0)
    if g.get("losses") or g.get("otl"):
        return (LOSS_LOGITS.get(g["ga"], LOSS_LOGIT), LOSS_34_LOGIT_2 if g["ga"] in (3, 4) else 0.0)
    # started, but another goalie got the decision
    return (NO_DECISION_LOGIT, NO_DECISION_LATER[0]) + (NO_DECISION_LATER[1],) * (NO_DECISION_GAMES - 2)


# P(dresses) logit shift by game number from today (1, 2, 3, 4+), for a skater who dressed for his team's last game
# and for one who missed it: the weekly P is right on average but a player who is out is less likely to play the next
# game than the last one, and a regular the reverse (findings 147)
DRESS_SHIFT_IN, DRESS_SHIFT_OUT = (0.6, 0.2, -0.1, -0.3), (-0.55, -0.15, 0.1, 0.2)
# a healthy scratch in his team's last game comes back far more often than an injured player: +0.5 on top of the
# missed-game shift, every game (0.25 to 0.34 per game against 0.345 actual, findings 153); split by position, since
# scratched defensemen come back more often than forwards (findings 291, handoff 345)
# Since handoff 516 it is applied after the boosted Week model at half the old size (F 0.3, D 0.65, long 0.75 before it;
# after it at full size the fit was worse; LOSO scale 0.5 / 0.375, hunt13/lift_order)
SCRATCH_LOGIT = {"F": 0.15, "D": 0.325}
# ... and a healthy scratch who has missed 5+ straight games gets a turn, F and D alike (findings 293, handoff 347)
SCRATCH_LONG_LOGIT, SCRATCH_LONG_GAMES = 0.375, 5
# ... and a teammate at his position (5+ games) left the team's last game early, under 40% of his average minutes: the
# scratch fills in, D most (0.6 dressed against the site's 0.3, findings 307, handoff 352)
# Handoff 353 (findings 308): a second band, 40-55% of his minutes, and D +1.8 under 40%: (share below, {F, D} logit)
TEAMMATE_LEFT_BANDS, TEAMMATE_LEFT_GP = ((0.40, {"F": 0.5, "D": 1.8}), (0.55, {"F": 0.25, "D": 1.2})), 5
# a healthy scratch after his team's last game, on top of the win-run shift (findings 312, handoff 354): by game from his
# team's next one (game 1, game 2, later games), strongest next game and gone by the third after a non-win (findings
# 326-327, handoff 357; replaces 354's flat 0.15, 0.225 after handoff 517)
SCRATCH_LAST_RESULT_BY_GAME = {"win": (-0.35, -0.15, -0.10), "other": (0.20, 0.15, 0.0)}
# a healthy depth forward's special-teams role in his last game: 1:00+ shorthanded, or no power-play and no shorthanded time
# (findings 328-329, handoff 358). Added with the healthy-regular and fight lifts, after the lineup fit: measured there on
# the current stack, -0.2 for no special teams was too much and inside the fit it hurt out-now players
# (hunt13/st_role_post). Defencemen unchanged
ST_ROLE_LOGIT, ST_PK_MIN = {"pk": 0.2, "none": -0.1}, 1.0
# a healthy scratch whose last game played, within 10 days, had 0:30+ of power-play time comes back less (findings 332-333,
# handoff 359); measured on the current stack at -0.1 with the lifts above, not the row's -0.25 (hunt13/pp_scratch_post)
PP_SCRATCH_LOGIT, PP_SCRATCH_MIN, PP_SCRATCH_DAYS = -0.1, 0.5, 10
# a healthy depth skater who played the fewest minutes of his team's dressed forwards (or D) in its last game sits more,
# other depth skaters less (findings 335-336, handoff 360); measured on the current stack at -0.1 / +0.1 with the lifts
# above, not the row's -0.15 / +0.15 (hunt13/toi_rank_post)
DEPTH_RANK_LOGIT = {"lowest": -0.1, "other": 0.1}
# ... but the lowest-minutes one who had a point in that game keeps his spot more: +0.2 back (findings 343, handoff 362;
# measured on the current stack, every season, half and position)
LOW_SCORER_LOGIT = 0.2
# missed his team's last game, not on its healthy-scratch list, no ESPN injury status, no Daily Faceoff injury or
# roster-move item since that game (hunt14/week, findings 475, handoff 623): 0.10 predicted vs 0.06 dressed
NO_STATUS_OUT_LOGIT = -0.5
# a Daily Faceoff day-to-day item counts more against his team's next game: the news terms are flat over the week and
# over-call game 1, 0.24 predicted vs 0.18 dressed (handoff 624)
DTD_NEXT_LOGIT = -0.4
# ESPN-listed, note's stated return 0-7 days away: games before it dressed 0.18 / 0.19 vs 0.28 / 0.24 predicted
# (hunt14/returns2, findings 496, handoff 670)
BEFORE_RETURN_LOGIT = -0.6
# an ESPN-tagged skater (day-to-day, out, IR): each of his games after the next one +0.5 on the logit, past the status caps;
# morning runs Oct 26-Nov 14 (136 players, 1,110 rows): later games played 331 vs 229.6 shown, under all 3 weeks and every
# tag; fitted Oct 26-Nov 8, held out Nov 9-14 expected 80.8 -> 109.6 vs 126 played (findings 4914, handoff 936)
TAGGED_LATER_LOGIT = 0.5
# the scratch lifts above (teammate left early, last result, the scratch logit itself) are applied after the boosted Week
# model, with the news: before it, the boost took back ~90% of them (handoffs 515-516, hunt13/lift_order)
# a depth skater (under DEPTH_TOI minutes) with a point in his last game keeps his spot more (findings 304, handoff 351)
DEPTH_POINT_LOGIT = 0.3
# team form (findings 281-283, 289, 292, handoffs 340-342, 344): additive on each game's dress chance this week.
# Depth = healthy, dressed his team's last game, under DEPTH_TOI minutes in it. After 4+ straight games without a win depth
# skaters sit more (340); after a loss by 4+ goals more still (341, the larger of the two, not both); a team on 3+ straight
# wins keeps skaters out 1-4 games out (342, -0.07 per game, findings 296)
DEPTH_TOI = {"F": 13.0, "D": 16.0}
SLUMP_GAMES, SLUMP_DEPTH = 4, {"F": -0.03, "D": -0.065}
BLOWOUT_GOALS, BLOWOUT_DEPTH = 4, -0.07
WIN_RUN_GAMES, WIN_RUN_OUT, WIN_RUN_OUT_GAMES = 3, -0.07, (1, 4)
# low minutes in his last game (not left early): defensemen under 12 / 12-14 / 14-16 min (findings 292, 294, handoff 346) and
# forwards under 8 / 10-12 min (findings 294, handoff 348) dress less than the lineup model says; stacks with the team form
DEPTH_D_SHIFT = ((12.0, -0.025), (14.0, -0.055), (16.0, -0.025))
DEPTH_F_SHIFT = ((8.0, -0.02), (10.0, 0.0), (12.0, -0.03))
# a team's first EARLY_DEPTH_GAMES games: depth skaters (under 12 F / 16 D minutes) sit a further 3 points (findings 295, handoff 349)
EARLY_DEPTH_GAMES, EARLY_DEPTH_TOI, EARLY_DEPTH = 15, {"F": 12.0, "D": 16.0}, -0.03
# a skater who dressed for his team's last game in his first 1-3 games after a trade or waiver claim: the new team plays
# him more than his old-team dressed share says (0.78 to 0.85 per game against 0.86 actual, findings 155)
NEW_TEAM_LOGIT, NEW_TEAM_GAMES = 0.45, 3
# dressed for his team's last game but played a fraction of his season-average ice time: he left early, usually hurt,
# before ESPN flags him (0.70 next game against 0.18 actual under 40%, findings 165). Extra logit shifts for the next
# game, the one after and later games, by last-game TOI share; ESPN's injury cap takes over once he is flagged.
LEFT_EARLY_LOGITS = ((0.40, (-2.5, -1.8, -1.1)), (0.55, (-0.8, -0.5, 0.0)))
# ... and his Season rating's rest-of-season dress share runs high too (0.69/0.63 against 0.60/0.56, findings 166)
LEFT_EARLY_SEASON_LOGIT = -0.4


def left_early_shifts(last_toi, avg_toi):
    """Extra per-game dress logits (next game, the one after, later) for a skater whose last game was short."""
    if not avg_toi or last_toi is None:
        return ()
    for cut, shifts in LEFT_EARLY_LOGITS:
        if last_toi < cut * avg_toi:
            return shifts
    return ()


# just back in the lineup (dressed for the last game): back 1-2 games from a 5+ game absence that was mostly not healthy
# scratches (an injury) he plays more than the site said (0.73 against 0.81); back 1-3 games from a 1-4 game
# healthy-scratch spell he sits again more (0.83 against 0.77): rotation players (findings 168)
BACK_INJURY_LOGIT, BACK_SCRATCH_LOGIT = 0.4, -0.4


def back_gap(tg, played):
    """(games he has played in a row at the end of tg, team games he missed just before those, index where that run
    starts): the walk comeback_logit uses (handoffs 712-714)."""
    back = 0
    for x in reversed(tg):
        if x not in played:
            break
        back += 1
    k, gap = len(tg) - back, 0
    while k > 0 and tg[k - 1] not in played:
        gap, k = gap + 1, k - 1
    return back, gap, k


def fillins_back(by_player, team_games):
    """NHL ids of skaters who filled in for a same-position regular now 1-3 games back from 5+ straight missed team games:
    the regular dressed 8+ of the 10 team games before the run; the fill-in dressed 60%+ of the run and 5 or fewer of
    those 10 (handoff 713)."""
    out = set()
    for gl in by_player.values():
        tg = team_games.get(gl[-1]["team"])
        if not tg:
            continue
        played = {g["game"] for g in gl if g["team"] == gl[-1]["team"]}  # a game against his new team isn't one for it (715)
        back, gap, k = back_gap(tg, played)
        if not (1 <= back <= 3 and gap >= 5 and k > 0):
            continue
        before, run = tg[max(0, k - 10):k], tg[k:k + gap]
        if sum(x in played for x in before) < 8:
            continue
        grp = pos_group(gl[-1]["pos"])
        for fid, fl in by_player.items():
            if fl is gl or fl[-1]["team"] != gl[-1]["team"] or pos_group(fl[-1]["pos"]) != grp:
                continue
            fp = {g["game"] for g in fl if g["team"] == gl[-1]["team"]}
            if sum(x in fp for x in run) >= 0.6 * len(run) and sum(x in fp for x in before) <= 5:
                out.add(fid)
    return out


def comeback_logit(tg, played, scratch_list, pid):
    """Dress-logit shift for a skater just back in the lineup. tg: his team's game ids, oldest first; played: the ids he
    dressed for; scratch_list(game id): that game's healthy-scratch ids, or None if it can't be read."""
    back = 0
    for x in reversed(tg):
        if x not in played:
            break
        back += 1
    k, gap = len(tg) - back, 0
    while k > 0 and tg[k - 1] not in played:
        gap, k = gap + 1, k - 1
    if not gap or not k or not 1 <= back <= 3:  # no absence, or no games for the team before it
        return 0.0
    long_gap = gap >= 5 and back <= 2
    if not long_gap and gap > 4:
        return 0.0
    lists = [scratch_list(x) for x in tg[k:k + gap][-10:]]
    known = [pid in l for l in lists if l is not None]
    scratched = bool(known) and sum(known) >= 0.5 * len(known)  # unreadable lists count as not scratched
    if long_gap:
        return 0.0 if scratched else BACK_INJURY_LOGIT
    return BACK_SCRATCH_LOGIT if scratched else 0.0


def scratch_streak(tg, played, scratch_list, pid, n=5):
    """Games of his current absence (his team's games since the last one he played for it, oldest first in tg) on whose
    NHL scratch list he is, reading only the absence's last n games; an unreadable list counts as not scratched."""
    gap = next((k for k, x in enumerate(reversed(tg)) if x in played), len(tg))
    lists = [scratch_list(x) for x in tg[len(tg) - gap:][-n:]] if gap else []
    return sum(l is not None and pid in l for l in lists)


# a defenseman in a 3+ game healthy-scratch streak early in the season dresses for more of the rest than the Season share
# says (0.53-0.60 vs 0.42-0.46; forwards calibrated): + 0.8 x min(k, 5)/5 on the logit, fading to 0 at the team's 20th
# game (findings 527, handoff 729)
SEASON_SCRATCH_D_LOGIT, SEASON_SCRATCH_D_GAMES = 0.8, 20


# the Season rating's rest-of-season dress share for a skater in his first 1-10 games for a new team (0.62-0.67 against
# 0.71-0.72 actual, findings 158)
NEW_TEAM_SEASON_LOGIT, NEW_TEAM_SEASON_GAMES = 0.3, 10


def logit(q):
    q = min(max(q, 1e-4), 1 - 1e-4)
    return math.log(q / (1 - q))


def dress_by_game(base, n, sat_last, cap, shift=0.0, by_game=()):
    """Chance he dresses for each of his team's next n games: the weekly P shifted by game number (plus any extra
    logit shift, and by_game's per-game shifts with its last entry covering later games), capped."""
    shifts = DRESS_SHIFT_OUT if sat_last else DRESS_SHIFT_IN
    z = math.log(min(max(base, 1e-4), 1 - 1e-4) / (1 - min(max(base, 1e-4), 1 - 1e-4))) + shift
    extra = [by_game[min(k, len(by_game) - 1)] if by_game else 0.0 for k in range(n)]
    return [min(1 / (1 + math.exp(-(z + shifts[min(k, 3)] + extra[k]))), cap) for k in range(n)]


def load_scratches(s, game_ids):
    """{game id: NHL ids on its scratch list} from the game page's right rail, which lists healthy scratches and also
    injured players not on IR (day-to-day ones included). A game whose list can't be read or isn't posted is left out."""
    def rail(gid):
        try:
            return nhl_get(s, f"{NHL_WEB}/gamecenter/{gid}/right-rail").json().get("gameInfo") or {}
        except (requests.RequestException, ValueError) as e:
            print(f"No scratch list for game {gid}: {e}", file=sys.stderr)
            return None
    out = {}
    gids = sorted(game_ids)
    for gid, info in zip(gids, pmap(rail, gids)):
        if info is None:
            continue
        sides = [info.get(k) or {} for k in ("awayTeam", "homeTeam")]
        if all(isinstance(t.get("scratches"), list) for t in sides):
            out[gid] = {x["id"] for t in sides for x in t["scratches"] if x.get("id")}
    return out


# rest-of-season dress share for a healthy skater on an NHL roster yet to play this season, by his games last season (20-39,
# 40-59, 60+) and his team's games so far (0-3, 4-7, 8-12, 13-20, 21-35, 36+): the longer his team plays without him, the
# less of the rest he plays. 2022-26 Mondays; it replaced a flat 0.38 for 60+ GP and the 0.1 idle cap (findings 350 (1),
# handoff 310)
# 1-19 GP last season: findings 350 (4), handoff 313
UNPLAYED_GP = (1, 20, 40, 60)
UNPLAYED_TEAM_GAMES = (3, 7, 12, 20, 35)
UNPLAYED_SHARE = ((0.119, 0.097, 0.087, 0.074, 0.065, 0.043),
                  (0.275, 0.145, 0.118, 0.095, 0.064, 0.030),
                  (0.434, 0.196, 0.156, 0.110, 0.081, 0.046),
                  (0.717, 0.349, 0.272, 0.195, 0.130, 0.081))
# hurt before playing (PRESEASON_INJURED) or just cleared (CLEARED_NEW_SEASON): their share holds through 7 team games,
# then falls as the 60+ row does (its value over the 4-7 cell's 0.349)
UNPLAYED_NOTED_MULT = (1.0, 1.0, 0.78, 0.56, 0.37, 0.23)


def unplayed_cell(team_played):
    """Column of UNPLAYED_SHARE for a team that has played this many games."""
    return next((i for i, top in enumerate(UNPLAYED_TEAM_GAMES) if team_played <= top), len(UNPLAYED_TEAM_GAMES))


def unplayed_share(prev_gp, team_played):
    """Rest-of-season dress share of a healthy skater yet to play, or None with no games last season (findings 350 (1), (4))."""
    band = sum(prev_gp >= g for g in UNPLAYED_GP) - 1
    return UNPLAYED_SHARE[band][unplayed_cell(team_played)] if band >= 0 else None
# an ESPN status (injury, suspension) in the injury log within CLEARED_DAYS that ESPN has now dropped, and he hasn't played since
CLEARED_DAYS = 7
CLEARED_NEW_DRESS, CLEARED_NEW_NEXT, CLEARED_NEW_SEASON = 0.8, 0.75, 0.72  # no games yet this season (findings 172)
CLEARED_LOGIT, CLEARED_SEASON_LOGIT = 0.9, 0.4  # games this season, missed the last one (findings 173)
# DAY_TO_DAY and dressed for the team's last game: cap by that game's TOI over his season average (findings 176)
DTD_PLAYED_CAPS = ((0.55, 0.15), (0.8, 0.5), (float("inf"), 0.85))  # full minutes 0.85, not 0.75 (handoff 630)
# ... and when his minutes were regular but his last shift ended 10+ game minutes before the game's last one (NHL shift
# chart), under 10 PIM: 0.30. Dress replay 2024-26: 83 player-games, site 0.49 / 0.65, dressed 0.28 / 0.25 (findings 4701,
# handoff 851)
SHIFT_EARLY_GAP, SHIFT_EARLY_CAP, SHIFT_EARLY_PIM = 10.0, 0.30, 10
# ESPN DAY_TO_DAY, next game: Daily Faceoff news with a positive shift after 1-4 missed games +0.85 on the logit (shown 0.36,
# dressed 0.57, 72 rows); no news after 0-1 missed -0.4 (0.44 vs 0.34, 126 rows). 28 morning runs Oct 9-Nov 8, both halves;
# full size beat half on the replay, by rows and by player (findings 4485, handoff 846). Per player-game the lift fits only
# news whose sole why word is day-to-day (16: 0.28 vs 0.56); return / practising items were calibrated (31: 0.44 vs 0.45,
# findings 4486)
# the quiet -0.4 fits forwards only: 70 rows shown 0.54 dressed 0.39; defensemen were calibrated, 34 rows 0.38 vs 0.35
# (findings 4496, handoff 847)
DTD_NEWS_UP_LOGIT, DTD_QUIET_LOGIT = 0.85, -0.4
# the same day-to-day-only news by hours from the item to his next puck (handoff 881, joint with 846 in findings 4488):
# archive dressed 2.5% under 16 h, 15-17% at 16-48 h, 32% at 48-72 h, 51% at 72 h+; live the lift fits only items 48 h+ old
# (17 rows, shown 0.28, dressed 0.53). So the fresh items cap the next game and the 846 lift needs 72 h
DTD_AGE_CAPS = ((16, 0.05), (48, 0.15), (72, 0.3))
# ESPN's day-to-day flag on 2+ days in a row before today and he sat the last game: dressed 73.7% (19) / 0.69 (16 live
# rows) vs shown 0.37; flag 0-1 day old 0.35 vs 0.39 (handoff 881, findings 4734, 4488)
DTD_OLD_FLAG_DAYS, DTD_OLD_FLAG_FLOOR = 2, 0.65
# no ESPN status or day-to-day, dressed the team's last game and left it at an injury stoppage (his last shift ended 75 s
# before to 10 s after a player-injury stoppage in the play-by-play), under 10 PIM: regular minutes and 10+ game minutes
# before the end -> 0.45, minutes under 0.55 of his average and 6+ minutes before the end -> 0.20. 2023-26: next game
# dressed 0.49 (100) and 0.15 (102) against 0.78 / 0.42 without a stoppage (findings 4706, handoff 855)
STOP_EXIT_CAPS = ((0.55, 6.0, 0.20), (float("inf"), 10.0, 0.45))  # (minutes share under, gap at least, cap)
STOP_WINDOW = (75, 10)  # seconds before / after the stoppage
OUT_LEFT_EARLY_CAP = 0.15  # OUT and dressed for the last game but under 0.55 of his TOI: 0.17-0.21 actual (findings 176)
DFO_LINEUP_NEXT = 0.9  # sat the last game, no ESPN status, in Daily Faceoff's lines: next-game floor (findings 174)
# dressed the last game, no ESPN status, in his team's fresh Daily Faceoff lines: next-game floor. Live Oct 9-18, 1,172 of
# 1,185 dressed (site 0.96); held out Oct 16-18 Brier 0.0154 -> 0.0133 on those rows (findings 521, handoff 721); 0.98
# since handoff 956 (findings 5130: Nov 10-23 rows shown exactly .95 dressed 98.5%, 155/157 and 308/313 by half)
DFO_IN_LINES_NEXT = 0.98
# ... lower for a player the Season model doubts: boosted dress share (cr_why.boost_dress, rounded) under 0.5 -> 0.65, under
# 0.7 -> 0.89. Live 6 AM runs Oct 9-Nov 8 at the 0.95 floor dressed 0.652 (46 rows) and 0.888 (267); held out Oct 24-Nov 8
# 0.67 / 0.91, Brier 0.0684 -> 0.0658 (findings 4477, handoff 844). check_data P9 keeps the same bands
DFO_IN_LINES_BANDS = ((0.5, 0.65), (0.7, 0.89))

# Daily Faceoff's Line Change item for tonight's game, posted within 16 hours of the puck (leads.line_change): OUT caps
# tonight at 0.03 (0.05 when expected / likely), IN floors it at 0.97. 2021-26: OUT 3,977 dressed 1.4%, IN 4,929 dressed
# 99.2%; live the site showed 0.23 / 0.75 for them (findings 4700, handoff 850)
LC_HOURS = 16
# firm return wording in his latest Daily Faceoff injury item (leads.firm_return) within 16 hours of tonight's game: 0.97
# tonight (2,045 items dressed 98.9%, findings 4707, handoff 856)
LC_TONIGHT = {"out": 0.03, "out_exp": 0.05, "in": 0.97, "firm": 0.97}
# ... and his next three games after tonight, as the archive dressed after such an item (later games keep the third):
# after a scratch 0.44 / 0.52 / 0.55 (the site had 0.75), after a draw-in 0.71 / 0.61 / 0.59 (0.40) (findings 4705, handoff 854)
# after firm return news 0.93 / 0.91 / 0.88 (2,041 items 2021-26, findings 4709, handoff 857)
LC_AFTER = {"out": (0.44, 0.52, 0.55), "in": (0.71, 0.61, 0.59), "firm": (0.93, 0.91, 0.88)}
# sat his team's last game, no ESPN status, 0.85+ for his next game: the later games this week follow it, at least 0.85.
# Live Oct 8-Nov 9, 67 such player-games showed 0.565 for the later games and dressed 0.792; Brier 0.153 -> 0.123
# (findings 4709, handoff 857)
RETURN_NEXT_MIN, RETURN_LATER_FLOOR = 0.85, 0.85


# Day-ahead news (16-48 hours before the game) that names the game's weekday, and "expected to return" with the day
# within 16 hours: return wording 0.93 (249 items dressed 96.0%) / 0.95 (1,053, 98.1%), injury out wording 0.03 (343,
# 0.9%), line items 0.93 in (96.4%) / 0.10 out (8.3%); within 16 hours an item naming another day says nothing (findings
# 4710, handoff 858). "Left the game and did not return" while it is his latest item: 0.30 next game, 0.35 the one after
# (739 items 2022-26 dressed 19.5%, findings 4711, handoff 859)
AHEAD_HOURS = 48
AHEAD_RETURN, EXP_RETURN_TONIGHT, AHEAD_OUT, AHEAD_LINE = 0.93, 0.95, 0.03, {"in": 0.93, "out": 0.10}
LEFT_GAME_CAPS = (0.30, 0.35)
# hunt 15 round 2 (findings 4712-4716): soft return or practice news 16-48 h ahead naming the game's day 0.65 / 0.80 with
# practice wording (197 items dressed 72.6%, 83.5% with practice), the game after 0.8 (860); non-contact jersey within 48 h
# 0.05, the game after 0.25 (2 of 47, 862); missed practice 16-48 h ahead 0.35, the morning skate within 16 h 0.12 (30.2%
# of 159, 10.6% of 104; illness and maintenance excluded, 863); more out wording within 48 h 0.05, "being evaluated" 0.05
# on game day and 0.2 a day ahead (864)
SOFT_RETURN, SOFT_PRAC_RETURN, SOFT_AFTER = 0.65, 0.80, (0.8, None)
NON_CONTACT_CAPS = (0.05, 0.25)
MISSED_PRAC_CAP, MISSED_SKATE_CAP = 0.35, 0.12
NEAR_OUT, EVAL_CAPS = 0.05, (0.05, 0.2)
# looser return wording within 16 h ("expected to make his return", "cleared to play", "expected to play" with no day):
# 77-86% dressed (findings 4726, handoff 873)
RET_LOOSE_FLOOR = 0.8
# hunt 15 round 3, within 16 h unless said: questionable with no game-time decision, not illness: cap 0.2 (19.2% of 151,
# 875); illness with a missed skate or practice: cap 0.25 (21.9%, 880); game-time decision after 3-5 / 6+ missed games:
# floor 0.7 / 0.8 (75% / 84-94%, 879); an injured skater travelling with the team after missing games: floors 0.35 / 0.45
# / 0.6 for his next three games (885); return or out news naming the next game's day 48-120 h ahead: floor 0.85, cap 0.03
# (87% / 0 of 11, 886); missed practice 16-48 h ahead by FP/G under 1.1 / 1.1-1.6 / over: 0.15 / 0.30 / 0.45 (891)
QUESTIONABLE_CAP, ILL_SKATE_CAP = 0.2, 0.25
GTD_BACK_FLOORS = ((6, 0.8), (3, 0.7))
TRAVEL_FLOORS = (0.35, 0.45, 0.6)
FAR_HOURS, FAR_RETURN, FAR_OUT = 120, 0.85, 0.03
MISSED_PRAC_BANDS = ((1.1, 0.15), (1.6, 0.30), (float("inf"), 0.45))
# out for one game (he played the one before) and his latest Daily Faceoff item is still that out item, next game:
# personal or rest floor 0.65 (70% / 63%, 882); illness cap 0.5, 0.3 on the next night (47% / 29%, 887); hurt cap 0.2
# (18.6% of 861, 888). A fresh IR placement (not retroactive) caps his games in the next 4 days at 0.05 (0.5-3.3%, 876)
ONE_OUT_PERSONAL, ONE_OUT_ILL, ONE_OUT_HURT = 0.65, (0.5, 0.3), 0.2
IR_NEW_DAYS, IR_NEW_CAP = 4, 0.05
# a traded skater, his first game for the new team by hours from the Trade item to its puck: under 16 h 14.7%, 16-36 h
# 66.2% (regulars; findings 4730, handoff 877). The first game back after missing 1-6 team games scores 0.926 of his rate,
# 0.866 after illness (findings 4742, handoff 889). A skater call-up by his team after a hurt skater's latest item: his
# chance x0.65 (x0.6 within 16 h); a send-down after it: floor 0.6, 0.9 when the item is a maybe (findings 4745-4746,
# handoffs 892-893)
TRADE_DAYS, TRADE_CAPS = 4, ((16, 0.15), (36, 0.65))
BACK_FPG, BACK_ILL_FPG, BACK_MAX_MISSED = 0.93, 0.87, 6
TEAM_MOVE_ITEM_DAYS = 7  # a call-up / send-down reads only into injury items this fresh (892, 893)
CALLUP_MULT, CALLUP_NEAR_MULT, SENDDOWN_FLOOR, SENDDOWN_MAYBE_FLOOR = 0.65, 0.6, 0.6, 0.9
# after a Line Change scratch / draw-in, his next games by the share of the team's last 20 games he dressed (under 0.3,
# 0.3-0.6, 0.6-0.85, 0.85+): (next game, the third game) dressed (findings 4743, handoff 890)
LC_AFTER_BANDS = ((0.3, {"out": (0.36, 0.35), "in": (0.646, 0.51)}), (0.6, {"out": (0.345, 0.41), "in": (0.666, 0.57)}),
                  (0.85, {"out": (0.425, 0.54), "in": (0.746, 0.67)}), (float("inf"), {"out": (0.585, 0.72), "in": (0.794, 0.76)}))
# playing through it: a skater who dresses within 30 h of an injury item with no firm return wording scores 0.888 of his
# rate that night (606 games), 0.80 with illness wording (123); his next games 1.00 (findings 4718, handoff 866)
RUST_HOURS, RUST_FPG, RUST_ILL_FPG = 30, 0.90, 0.80
# return news naming the day of the game after next (within 6 days): 0 of 23 dressed in the game between, 15 of 23 in
# the named game (findings 4713, handoff 861)
SKIP_ONE_CAP, SKIP_ONE_FLOOR = 0.05, 0.6
# "did not travel" with the team, within 72 h of a road game: the trip's road games 1 / 2 / 3 dressed 1 of 130, 3 of 93,
# 17% of 58; caps 0.05 / 0.05 / 0.2 until the first home game (findings 4717, handoff 865)
TRIP_CAPS, TRIP_HOURS = (0.05, 0.05, 0.2), 72
WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")


def lc_after(kind, reg_share):
    """The games after a Line Change item: LC_AFTER, or by how regular he was when the share is known (handoff 890)."""
    if reg_share is None:
        return LC_AFTER[kind]
    a, b = next(v for lim, v in LC_AFTER_BANDS if reg_share < lim)[kind]
    return a, round((a + b) / 2, 3), b


def one_out_kind(dfo_news, pid, played_dates, starts):
    """"personal" / "ill" / "hurt" when his latest Daily Faceoff injury item is out wording (or a personal / rest absence)
    and his team has played a game since it (handoffs 882, 887, 888); else None."""
    item = ((dfo_news or {}).get("injuries") or {}).get(str(pid)) if pid else None
    ts = parse_utc(item.get("ts")) if item else None
    if ts is None or not (item.get("out_w") or item.get("pr")) or item.get("firm") or item.get("left"):
        return None
    day = ts.astimezone(ET).date().isoformat()
    if not any(game_after(ts, day, d[:10], (starts or {}).get(d[:10])) for d in played_dates):
        return None
    return "personal" if item.get("pr") else "ill" if item.get("ill") else "hurt"


def team_move_after(dfo_news, pid, team, start, now_utc, dfo_out=None):
    """("up" / "down", the item is a maybe, within 16 h) when his team called up or sent down a skater (not a conditioning
    loan) after his latest Daily Faceoff injury item (no long-term words) and before his next game (handoffs 892, 893).
    A send-down says nothing when Daily Faceoff's fresh lines leave him out (dfo_out True): the archive behind 893 had no
    lines, and live ESPN out / IR skaters who sat and were left out of fresh lines dressed 7 of 657 (Oct 15-Nov 15), while
    the 0.9 send-down floor fired on Faber (Nov 10) and van Riemsdyk (Nov 14), both left out, neither dressed (findings 568)."""
    news = dfo_news or {}
    item = (news.get("injuries") or {}).get(str(pid)) if pid else None
    ts, t0 = (parse_utc(item.get("ts")) if item else None), parse_utc(start)
    if ts is None or t0 is None or t0 <= now_utc or item.get("season") or item.get("indefinite") or item.get("firm") \
            or item.get("surgery") or item.get("tl") or t0 - ts > timedelta(days=TEAM_MOVE_ITEM_DAYS):
        return None  # the research's items were at most 7 days old with no long-term words (surgery, a timeline)
    moves = sorted((parse_utc(m.get("ts")), "down" if m.get("down") else "up") for k, m in (news.get("roster-moves") or {}).items()
                   if k != str(pid) and m.get("team") == team and not m.get("g") and not m.get("cond") and (m.get("down") or m.get("up"))
                   and parse_utc(m.get("ts")) and ts < parse_utc(m.get("ts")) < t0)
    if not moves:
        return None
    kind = moves[-1][1]
    if kind == "down" and dfo_out is True:
        return None
    return kind, bool(item.get("soft") or item.get("gtd") or item.get("exp_ret")), (t0 - moves[-1][0]) <= timedelta(hours=16)


def ir_new_caps(dfo_news, pid, dates, now_utc):
    """Caps for his games on `dates` within IR_NEW_DAYS of a fresh injured-reserve item (handoff 876), or None."""
    item = ((dfo_news or {}).get("injuries") or {}).get(str(pid)) if pid else None
    ts = parse_utc(item.get("ts")) if item and item.get("ir_new") else None
    if ts is None or now_utc - ts > timedelta(days=IR_NEW_DAYS):
        return None
    end = (ts.astimezone(ET).date() + timedelta(days=IR_NEW_DAYS)).isoformat()
    caps = [IR_NEW_CAP if d <= end else None for d in dates]
    return caps if any(c is not None for c in caps) else None


def next_game_call(dfo_news, pid, start, game_day, now_utc, last_start=None, second_day=None, missed=0, fpg=None, reg_share=None):
    """Daily Faceoff's call on his next game (starting at `start`, UTC ISO, on ET date `game_day`) from his latest Line
    Change item (handoffs 850, 854, 858) and his latest injury item (856-859), whichever is newer when both call it:
    {k: in / out / return / left, cap: True for a cap, q: that game's value, after: the next games' values (None: keep),
    ahead: posted 16-48 hours before}. Only items newer than his last game, the puck still ahead; else None."""
    t0, lt = parse_utc(start), parse_utc(last_start) if last_start else None
    if not pid or t0 is None or t0 <= now_utc:
        return None
    wd = WEEKDAYS[date.fromisoformat(game_day).weekday()] if game_day else None
    news, calls = dfo_news or {}, []

    def lead(item):
        ts = parse_utc(item.get("ts"))
        return None if ts is None or ts > t0 or (lt is not None and ts <= lt) else ((t0 - ts).total_seconds() / 3600, ts)
    li = (news.get("line-matches") or {}).get(str(pid))
    if li and li.get("lc") and lead(li):
        h, ts = lead(li)
        day, inn = li.get("day"), li["lc"] == "in"
        if h <= LC_HOURS and day in (None, wd):
            calls.append((ts, {"k": "in" if inn else "out", "cap": not inn, "q": LC_TONIGHT[li["lc"]],
                               "after": lc_after("in" if inn else "out", reg_share), "ahead": False}))
        elif h <= AHEAD_HOURS and day == wd:
            calls.append((ts, {"k": "in" if inn else "out", "cap": not inn, "q": AHEAD_LINE["in" if inn else "out"],
                               "after": lc_after("in" if inn else "out", reg_share), "ahead": True}))
    for ii in ((news.get("injuries") or {}).get(str(pid)), (news.get("general") or {}).get(str(pid))):  # 868: General too
        c = _injury_call(ii, lead, wd, second_day, missed, fpg)
        if c:
            calls.append(c)
    return max(calls, key=lambda x: x[0])[1] if calls else None


def _injury_call(ii, lead, wd, second_day, missed=0, fpg=None):
    """(ts, call) from one Daily Faceoff injury, General or Suspension item, or None (next_game_call)."""
    if ii and lead(ii):
        h, ts = lead(ii)
        named = ii.get("days") or ([ii["day"]] if ii.get("day") else [])
        near, ahead, here = h <= LC_HOURS, LC_HOURS < h <= AHEAD_HOURS, wd in named
        far = AHEAD_HOURS < h <= FAR_HOURS and here  # names the next game's day 2-5 days ahead (886)
        back = next((f for k, f in GTD_BACK_FLOORS if missed >= k), None)
        ok_day = here or not named  # an item about another day says nothing for this game (858)
        cap = lambda q, after=None, k="out": {"k": k, "cap": True, "q": q, "after": after, "ahead": not near}
        floor = lambda q, after, k="return": {"k": k, "cap": False, "q": q, "after": after, "ahead": not near}
        c = None
        if ii.get("left"):
            c = cap(LEFT_GAME_CAPS[0], LEFT_GAME_CAPS[1:] + (None,), "left")
        elif ii.get("ill_mp") and near and ok_day:  # 880
            c = cap(ILL_SKATE_CAP, None, "practice")
        elif ii.get("q_only") and near and ok_day:  # 875
            c = cap(QUESTIONABLE_CAP, None, "questionable")
        elif ii.get("gtd") and near and ok_day and back:  # 879
            c = floor(back, None)
        elif (ii.get("firm") or ii.get("exp_ret")) and far:  # 886
            c = floor(FAR_RETURN, LC_AFTER["firm"])
        elif ii.get("out_w") and far:  # 886
            c = cap(FAR_OUT)
        elif ii.get("trav") and missed >= 1 and h <= FAR_HOURS:  # 885
            c = floor(TRAVEL_FLOORS[0], TRAVEL_FLOORS[1:] + (None,), "travel")
        elif ii.get("firm") and near and ok_day:
            c = floor(LC_TONIGHT["firm"], LC_AFTER["firm"])
        elif ii.get("exp_ret") and near and here:
            c = floor(EXP_RETURN_TONIGHT, LC_AFTER["firm"])
        elif (ii.get("firm") or ii.get("exp_ret")) and ahead and here:
            c = floor(AHEAD_RETURN, LC_AFTER["firm"])
        elif ii.get("ret_m") and near and ok_day:  # looser return wording within 16 h: about 80% (873)
            c = floor(RET_LOOSE_FLOOR, SOFT_AFTER, "likely")
        elif ii.get("out_w") and ok_day and (ahead or near):  # 858 (b) a day ahead, 864 within 48 hours
            c = cap(AHEAD_OUT if ahead else NEAR_OUT)
        elif ii.get("eval") and ok_day and (ahead or near):
            c = cap(EVAL_CAPS[0] if near else EVAL_CAPS[1])
        elif ii.get("nc") and ok_day and (ahead or near):
            c = cap(NON_CONTACT_CAPS[0], NON_CONTACT_CAPS[1:] + (None,))
        elif ii.get("mp") and ok_day and (ahead or near):
            q = next(v for lim, v in MISSED_PRAC_BANDS if fpg < lim) if ahead and fpg is not None else MISSED_PRAC_CAP  # 891
            c = cap(q if ahead else MISSED_SKATE_CAP, None, "practice")
        elif ii.get("soft") and ahead and here:
            c = floor(SOFT_PRAC_RETURN if ii.get("prac") else SOFT_RETURN, SOFT_AFTER, "soft")
        elif (ii.get("firm") or ii.get("exp_ret") or ii.get("soft")) and second_day and not here \
                and WEEKDAYS[date.fromisoformat(second_day).weekday()] in named \
                and (date.fromisoformat(second_day) - ts.date()).days <= 6:  # names the game after next (861)
            c = {"k": "later", "cap": True, "q": SKIP_ONE_CAP, "after": None, "lift": (SKIP_ONE_FLOOR,), "ahead": not near}
        if c:
            return ts, c
    return None


def rust_factor(dfo_news, pid, start, now_utc, last_start=None):
    """His points-a-game factor for his next game (starting at `start`) when his latest Daily Faceoff injury item, newer
    than his last game, is at most RUST_HOURS older than the puck and has no firm return wording (handoff 866); else None."""
    item = ((dfo_news or {}).get("injuries") or {}).get(str(pid)) if pid else None
    t0, ts = parse_utc(start), parse_utc(item.get("ts")) if item else None
    lt = parse_utc(last_start) if last_start else None
    if ts is None or t0 is None or t0 <= now_utc or ts > t0 or t0 - ts > timedelta(hours=RUST_HOURS) \
            or (lt and ts <= lt) or item.get("firm"):
        return None
    return RUST_ILL_FPG if item.get("ill") else RUST_FPG


def call_games(per_game, call, game_caps=None):
    """His next game and the ones after it under a next_game_call: a cap lowers them to its values, a floor lifts them
    past ESPN's per-game caps too (returning players were held at IR's 15-25% and dressed 98%, findings 4709); an `after`
    of None keeps that game. game_caps is unused, kept for the call sites."""
    cap, after, lift = call["cap"], call.get("after"), call.get("lift") or ()
    res = [min(per_game[0], call["q"]) if cap else max(per_game[0], call["q"])]
    for i, q in enumerate(per_game[1:], 1):
        r = after[min(i, len(after)) - 1] if after else None
        v = q if r is None else min(q, r) if cap else max(q, r)
        res.append(max(v, lift[i - 1]) if i <= len(lift) else v)  # the named later game's floor (861)
    return res


def trip_caps(dfo_news, pid, dates, venue, starts, now_utc, last_start=None):
    """Per-game caps (None: none) for his games on `dates` when his latest Daily Faceoff injury item says he did not
    travel, posted within TRIP_HOURS of his next game, a road game: the trip's road games until the first home game
    (handoff 865)."""
    item = ((dfo_news or {}).get("injuries") or {}).get(str(pid)) if pid else None
    if not item or not item.get("nt") or not dates or venue.get(dates[0]) is not False:
        return None
    ts, t0, lt = parse_utc(item.get("ts")), parse_utc(starts.get(dates[0])), parse_utc(last_start) if last_start else None
    if ts is None or t0 is None or t0 <= now_utc or ts > t0 or t0 - ts > timedelta(hours=TRIP_HOURS) or (lt and ts <= lt):
        return None
    out, k = [], 0
    for d in dates:
        if venue.get(d) is not False or k >= len(TRIP_CAPS):
            break
        out.append(TRIP_CAPS[k])
        k += 1
    return out + [None] * (len(dates) - len(out))


def dfo_in_lines_floor(boost):
    """The in-lines next-game floor for a boosted dress share (None: no boost, the full floor)."""
    b = None if boost is None else round(boost, 2)
    return next((f for lim, f in DFO_IN_LINES_BANDS if b is not None and b < lim), DFO_IN_LINES_NEXT)
PPS_PRIOR = 15  # starts of league-average points blended into each goalie's own points per start
# the Season rating's pts/start only: the shrink K by NHL starts over the last three seasons, under 50 / 50-100 / over 100
# (hunt14/gseason, findings 485, handoff 641); the Week keeps PPS_PRIOR
SEASON_PPS_K = ((50, 8), (100, 15), (float("inf"), 30))
# older goalies lose Season start share with games left: share - 0.009 x (team games left / 82) x years over 30
# (findings 484, handoff 640); not handed to partners
GOALIE_AGE_SEASON = 0.009
OFFSEASON_MOVER_MULT = 0.965  # skater on a new team since last season: leave-one-season-out 0.963-0.970 (findings 230)
OFFSEASON_MOVER_MULT_WEEK = 0.98  # the Week's: movers score 0.973-0.990 of the current Week ridge (findings 464, handoff 667)
# forwards back 1-3 games from 5+ missed team games: next week 0.92-0.97 of the Week ridge (hunt14/sback, findings 515;
# handoff 712: Week pts/game only, D worse with the same cut)
RETURN_F_FPG_MULT, RETURN_GAP_GAMES, RETURN_FPG_GAMES = 0.96, 5, 3
# IR-listed returners who played full minutes dressed 0.80 vs 0.19 (hunt14/sback, findings 515; handoff 714)
IR_RETURN_CAP, IR_RETURN_SHARE = 0.85, 0.8
# ESPN team abbreviations that differ from the NHL's
ESPN_TO_NHL = {"TB": "TBL", "NJ": "NJD", "SJ": "SJS", "LA": "LAK", "UTAH": "UTA", "WAS": "WSH", "MON": "MTL", "CLB": "CBJ"}


def pmap(f, items, workers=6):
    """[f(x) for x in items], run a few at a time: a run is mostly waiting on ~100-200 small NHL calls, which one after
    another took about 15 s and grow by four calls a week (speed audit, Oct 12 2026). Order and errors as the plain loop."""
    items = list(items)
    if len(items) < 2:
        return [f(x) for x in items]
    with ThreadPoolExecutor(min(workers, len(items))) as ex:
        return list(ex.map(f, items))


def nhl_get(s, url, **params):
    for attempt in range(3):
        try:
            r = s.get(url, params=params, headers=UA, timeout=60)
            r.raise_for_status()
            return r
        except requests.RequestException as e:
            if attempt == 2:
                raise
            print(f"Retrying {url}: {e}", file=sys.stderr)
            time.sleep(2 ** attempt)  # back off: ~100 calls a run, and an immediate retry hits the same blip (findings 230)



def _mmss(t):
    try:
        m, sec = str(t).split(":")
        return int(m) * 60 + int(sec)
    except (TypeError, ValueError):
        return None


def last_shift_gap(s, game_id, pid, cache):
    """Game minutes between the end of his last shift and the game's last shift end, from the NHL shift chart (rows with
    typeCode 517), or None when the chart is empty, unreadable or lacks him (handoff 851). cache: game id -> {pid: end}."""
    if game_id not in cache:
        last = {}
        try:
            rows = nhl_get(s, f"{NHL_STATS}/shiftcharts", cayenneExp=f"gameId={game_id}").json().get("data") or []
        except Exception as e:  # noqa: BLE001 - no chart: nothing changes
            print(f"Shift chart {game_id} failed: {e!r}", file=sys.stderr)
            rows = []
        for x in rows:
            end, per = _mmss(x.get("endTime")), x.get("period")
            if x.get("typeCode") != 517 or not x.get("duration") or end is None or not per or x.get("playerId") is None:
                continue
            t = (int(per) - 1) * 1200 + end
            last[x["playerId"]] = max(last.get(x["playerId"], 0), t)
        cache[game_id] = last
    last = cache[game_id]
    return (max(last.values()) - last[pid]) / 60 if last and pid in last else None


def injury_stoppages(s, game_id, cache):
    """Game seconds of the player-injury stoppages in a game's play-by-play, [] when it can't be read (handoff 855)."""
    if game_id not in cache:
        try:
            plays = nhl_get(s, f"https://api-web.nhle.com/v1/gamecenter/{game_id}/play-by-play").json().get("plays") or []
        except Exception as e:  # noqa: BLE001 - no play-by-play: nothing changes
            print(f"Play-by-play {game_id} failed: {e!r}", file=sys.stderr)
            plays = []
        cache[game_id] = [((x.get("periodDescriptor") or {}).get("number", 1) - 1) * 1200 + _mmss(x.get("timeInPeriod"))
                          for x in plays if x.get("typeDescKey") == "stoppage" and _mmss(x.get("timeInPeriod")) is not None
                          and "player-injury" in ((x.get("details") or {}).get("reason"), (x.get("details") or {}).get("secondaryReason"))]
    return cache[game_id]


def stoppage_exit_cap(s, game_id, pid, share, shift_cache, pbp_cache):
    """The cap for a skater who left his last game at an injury stoppage (STOP_EXIT_CAPS), with the gap in game minutes,
    or (None, None) (handoff 855)."""
    rule = next(r for r in STOP_EXIT_CAPS if share < r[0])
    gap = last_shift_gap(s, game_id, pid, shift_cache)
    if gap is None or gap < rule[1]:
        return None, None
    end = shift_cache[game_id][pid]
    if any(stop - STOP_WINDOW[0] <= end <= stop + STOP_WINDOW[1] for stop in injury_stoppages(s, game_id, pbp_cache)):
        return rule[2], gap
    return None, None


# finished weeks of per-game reports never change once the NHL's stat corrections are in, so the update workflow keeps them
# between runs (speed audit plan 3: 4 reports a week, ~110 calls by March). Off unless NHL_CACHE names a folder.
NHL_CACHE = os.environ.get("NHL_CACHE")
CACHE_SETTLED_DAYS = 3  # a week whose last day is at least this many days before today is cached


STATS_FALLBACKS = []  # stats reports this run read from the last saved copy because the API failed (handoff 984)
# answers built from the research cache during the Dec 17 2026 outage, for queries with no last saved copy yet (handoff 984)
STATS_SEED = ROOT / "model" / "stats_seed"


def stats_saved(name, last=None):
    """A saved answer to one stats query (a list of rows): the run's last saved copy, else the committed seed; None if neither."""
    for read in ((lambda: last.read_text()) if last is not None else None,
                 lambda: gzip.decompress((STATS_SEED / f"{name}.json.gz").read_bytes()).decode()):
        try:
            data = json.loads(read()) if read else None
        except (OSError, ValueError, EOFError):
            data = None
        if isinstance(data, list):
            return data
    return None
# Nights the saved copy misses (a game played after the outage began), rebuilt from api-web's box score, play-by-play and
# the shift chart (handoff 987; findings 5696: league points match the stats feed on 1,866 of 1,872 skater-games, 5697:
# TOI within 2 s, PP TOI within 8 s on average). {(season, start, end): {report: rows}}, once per run.
APIWEB_REPORTS = {}
APIWEB_LOCK = threading.Lock()
APIWEB_DONE = ("OFF", "FINAL")


def _secs(t):
    m = _mmss(t)
    return int(m) if m is not None else 0


def apiweb_game_rows(s, gid):
    """{report: rows} for one finished game in the NHL stats API's per-game row shape (the fields the rating reads)."""
    box = nhl_get(s, f"{NHL_WEB}/gamecenter/{gid}/boxscore").json()
    pbp = nhl_get(s, f"{NHL_WEB}/gamecenter/{gid}/play-by-play").json()
    home_id = box["homeTeam"]["id"]
    names = {r["playerId"]: " ".join(filter(None, ((r.get("firstName") or {}).get("default"), (r.get("lastName") or {}).get("default"))))
             for r in pbp.get("rosterSpots") or []}
    pos = {r["playerId"]: r.get("positionCode") for r in pbp.get("rosterSpots") or []}

    def sides(code, home):  # (own skaters, opponent skaters) for one team, a pulled goalie's extra skater taken off
        ag, ask, hsk, hg = (int(c) for c in code)
        h, a = hsk - (hg == 0), ask - (ag == 0)
        return (h, a) if home else (a, h)
    ppp, shp, attempts = {}, {}, {}
    plays = [e for e in pbp.get("plays") or [] if ((e.get("periodDescriptor") or {}).get("periodType") != "SO")]
    for e in plays:
        d, kind = e.get("details") or {}, e.get("typeDescKey")
        if kind in ("missed-shot", "blocked-shot") and d.get("shootingPlayerId"):
            attempts[d["shootingPlayerId"]] = attempts.get(d["shootingPlayerId"], 0) + 1
        if kind != "goal" or not str(e.get("situationCode") or "").isdigit() or len(e["situationCode"]) != 4:
            continue
        own, opp = sides(e["situationCode"], d.get("eventOwnerTeamId") == home_id)
        for k in ("scoringPlayerId", "assist1PlayerId", "assist2PlayerId"):
            if d.get(k) and own != opp:
                tally = ppp if own > opp else shp
                tally[d[k]] = tally.get(d[k], 0) + 1
    # power-play and short-handed seconds: each shift's overlap with the stretches between events where his team had
    # more (fewer) skaters; no chart, no PP TOI rows (the rating reads them as 0)
    segs = {}
    timed = [e for e in plays if str(e.get("situationCode") or "").isdigit() and len(e["situationCode"]) == 4
             and _mmss(e.get("timeInPeriod")) is not None]
    for i, e in enumerate(timed):
        per = (e.get("periodDescriptor") or {}).get("number", 1)
        nxt = timed[i + 1] if i + 1 < len(timed) and (timed[i + 1].get("periodDescriptor") or {}).get("number", 1) == per else None
        t0 = _secs(e["timeInPeriod"])
        t1 = _secs(nxt["timeInPeriod"]) if nxt else t0
        h, a = sides(e["situationCode"], True)
        if t1 > t0 and h != a:
            segs.setdefault(per, []).append((t0, t1, 1 if h > a else -1))
    try:
        chart = nhl_get(s, f"{NHL_STATS}/shiftcharts", cayenneExp=f"gameId={gid}").json().get("data") or []
    except (requests.RequestException, ValueError) as e:
        print(f"Shift chart {gid} failed: {e!r}", file=sys.stderr)
        chart = []
    pp, sh = {}, {}
    for x in chart:
        if x.get("typeCode") != 517 or _mmss(x.get("startTime")) is None or _mmss(x.get("endTime")) is None:
            continue
        a0, a1, sign = _secs(x["startTime"]), _secs(x["endTime"]), 1 if x.get("teamId") == home_id else -1
        for t0, t1, adv in segs.get(x.get("period"), ()):
            over = max(0, min(a1, t1) - max(a0, t0))
            if over:
                tally = pp if adv * sign > 0 else sh
                tally[x["playerId"]] = tally.get(x["playerId"], 0) + over
    out = {"skater/summary": [], "skater/realtime": [], "skater/timeonice": [], "goalie/summary": []}
    stats = box.get("playerByGameStats") or {}
    for side in ("awayTeam", "homeTeam"):
        team, t = box[side]["abbrev"], stats.get(side) or {}
        base = lambda q: {"playerId": q["playerId"], "gameId": gid, "gameDate": box["gameDate"], "teamAbbrev": team,
                          "homeRoad": "H" if side == "homeTeam" else "R"}
        for q in (t.get("forwards") or []) + (t.get("defense") or []):
            i, toi = q["playerId"], _secs(q.get("toi"))
            name = names.get(i) or (q.get("name") or {}).get("default")
            out["skater/summary"].append({**base(q), "skaterFullName": name, "positionCode": pos.get(i) or q.get("position"),
                                          "timeOnIcePerGame": float(toi), "goals": q.get("goals") or 0,
                                          "assists": q.get("assists") or 0, "points": q.get("points") or 0,
                                          "ppPoints": ppp.get(i, 0), "shPoints": shp.get(i, 0), "shots": q.get("sog") or 0,
                                          "penaltyMinutes": q.get("pim") or 0, "gamesPlayed": 1})
            out["skater/realtime"].append({**base(q), "hits": q.get("hits") or 0, "blockedShots": q.get("blockedShots") or 0,
                                           "totalShotAttempts": (q.get("sog") or 0) + attempts.get(i, 0)})
            if chart:
                out["skater/timeonice"].append({**base(q), "timeOnIce": toi, "ppTimeOnIce": pp.get(i, 0),
                                                "shTimeOnIce": sh.get(i, 0)})
        played = [q for q in t.get("goalies") or [] if _secs(q.get("toi"))]
        for q in played:
            dec, ga = q.get("decision"), q.get("goalsAgainst") or 0
            out["goalie/summary"].append({
                **base(q), "goalieFullName": names.get(q["playerId"]) or (q.get("name") or {}).get("default"),
                "gamesPlayed": 1, "gamesStarted": 1 if q.get("starter") else 0, "goalsAgainst": ga,
                "timeOnIce": _secs(q.get("toi")), "saves": q.get("saves") or 0, "shotsAgainst": q.get("shotsAgainst") or 0,
                "wins": int(dec == "W"), "losses": int(dec == "L"), "otLosses": int(dec == "O"),
                "shutouts": int(dec == "W" and ga == 0 and len(played) == 1)})
    return out


def apiweb_reports(s, season, start, end):
    """Every finished regular-season game from start to end (dates, ET) as stats-API rows, {report: rows} (handoff 987).
    A game api-web can't read is left out; no schedule, nothing."""
    key = (season, start, end)
    with APIWEB_LOCK:
        if key in APIWEB_REPORTS:
            return APIWEB_REPORTS[key]
        try:
            days = nhl_get(s, f"{NHL_WEB}/schedule/{start}").json().get("gameWeek") or []
        except (requests.RequestException, ValueError) as e:
            print(f"No api-web schedule for {start}: {e!r}", file=sys.stderr)
            days = []
        gids = sorted(g["id"] for d in days if start <= d.get("date", "") <= end for g in d.get("games") or []
                      if g.get("gameType") == 2 and g.get("gameState") in APIWEB_DONE and str(g.get("season")) in (str(season), "None"))

        def one(gid):
            try:
                return apiweb_game_rows(s, gid)
            except (requests.RequestException, ValueError, KeyError, TypeError) as e:
                print(f"api-web game {gid} unreadable: {e!r}", file=sys.stderr)
                return {}
        out = {}
        for rows in pmap(one, gids):
            for rep, rs in rows.items():
                out.setdefault(rep, []).extend(rs)
        APIWEB_REPORTS[key] = out
        return out


def fill_missing_games(s, report, season, start, end, data):
    """The saved copy plus the games in its span it doesn't have, from api-web (handoff 987); None if neither has rows."""
    if not start or report not in ("skater/summary", "skater/realtime", "skater/timeonice", "goalie/summary"):
        return data
    have = {r.get("gameId") for r in data or ()}
    extra = [r for r in apiweb_reports(s, season, start, end).get(report, []) if r["gameId"] not in have]
    if extra:
        print(f"NHL stats {report} {start}: {len({r['gameId'] for r in extra})} games added from api-web box scores", file=sys.stderr)
    return (data or []) + extra if data is not None or extra else None


STATS_PAGE = 100  # the stats API returns at most 100 rows a call since Nov 19 2026, whatever the limit asked


def stats_rows(s, report, **params):
    """Every row of one NHL stats API query, a page at a time (limit=-1 stopped returning them all on Nov 19 2026, so the
    5 PM run lost every game after the first 100 rows of each uncached week). Pages until "total" rows or a short page."""
    # a fixed order, so pages don't overlap or skip rows (the default order isn't stable: 756 rows held 754 player-games)
    keys = (["gameId"] if params.get("isGame") == "true" else []) + ["playerId"] \
        + (["teamAbbrevs"] if params.get("isGame") != "true" and params.get("isAggregate") == "false" else [])
    order = json.dumps([{"property": k, "direction": "ASC"} for k in keys])
    rows = []
    for _ in range(1000):  # a feed that ignores start can't loop forever
        j = nhl_get(s, f"{NHL_STATS}/{report}", start=len(rows), limit=STATS_PAGE, sort=order, **params).json()
        page = j["data"]
        rows += page
        total = j.get("total")
        if not page or len(page) < STATS_PAGE or (isinstance(total, int) and len(rows) >= total):
            break
    return rows


def stats_report(s, report, season, start=None, end=None, teams=False):
    """One NHL stats API report. With dates: one row per player-game; without: season totals per player
    (teams=True keeps the teamAbbrevs column, which the aggregate view leaves empty)."""
    exp = f"seasonId={season} and gameTypeId=2"
    if start:
        exp += f' and gameDate>="{start}" and gameDate<="{end}"'
    path = None
    if NHL_CACHE and start and date.fromisoformat(end) <= et_date() - timedelta(days=CACHE_SETTLED_DAYS):
        path = Path(NHL_CACHE) / f"{report.replace('/', '-')}_{season}_{start}_{end}.json"
        try:
            return json.loads(path.read_text())
        except (OSError, ValueError):
            pass
    name = f"{report.replace('/', '-')}_{season}_{start or ('teams' if teams else 'season')}"
    last = Path(NHL_CACHE) / "last" / f"{name}.json" if NHL_CACHE else None  # the newest answer, for when the API is down (handoff 984)
    try:
        data = stats_rows(s, report, isAggregate="false" if start or teams else "true", isGame="true" if start else "false",
                          cayenneExp=exp)
    except (requests.RequestException, KeyError, ValueError) as e:
        data = fill_missing_games(s, report, season, start, end, stats_saved(name, last))
        if data is None:
            raise
        STATS_FALLBACKS.append(report)
        print(f"NHL stats {report} {season} {start or ''} unavailable ({e!r}); using the last saved copy", file=sys.stderr)
        return data
    if last is not None:
        try:
            last.parent.mkdir(parents=True, exist_ok=True)
            last.write_text(json.dumps(data))
        except OSError as e:
            print(f"NHL cache write failed: {e}", file=sys.stderr)
    if path is not None:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(data))
        except OSError as e:
            print(f"NHL cache write failed: {e}", file=sys.stderr)
    return data


def weekly(first, last):
    d = first
    while d <= last:
        yield d.isoformat(), min(d + timedelta(days=6), last).isoformat()
        d += timedelta(days=7)


def key_news_by_name(dfo_news, index, rosters):
    """Daily Faceoff items keyed "n:<first last>:<team>" (no player id on the item, handoff 870) moved to the NHL id their
    name matches: on that team's roster, else the only player with that name. A copy; items that match no one are left."""
    if not dfo_news:
        return dfo_news
    by_team = {(norm(name), team): pid for team, r in rosters.items() for pid, name, _ in r}
    out = dict(dfo_news)
    for part in ("injuries", "roster-moves", "line-matches", "general", "goalie-start", "trades", "recent"):
        items = dfo_news.get(part)
        if not isinstance(items, dict) or not any(k.startswith("n:") for k in items):
            continue
        moved = {k: v for k, v in items.items() if not k.startswith("n:")}
        for k, v in items.items():
            if not k.startswith("n:"):
                continue
            _, name, team = (k.split(":", 2) + ["", ""])[:3]
            pid = by_team.get((name, team))
            if pid is None and len(index.get(name) or {}) == 1:
                pid = next(iter(index[name]))
            if pid is None:
                moved[k] = v
                continue
            have = moved.get(str(pid))
            if part == "recent":
                moved[str(pid)] = sorted((have or []) + [r for r in v if r not in (have or [])], key=lambda r: (r["ts"], r["cat"]))
            elif not have or v.get("ts", "") > have.get("ts", ""):
                moved[str(pid)] = v
        out[part] = moved
    return out


def norm(name):
    """Lowercase ASCII first and last name, without punctuation or middle initials."""
    name = unicodedata.normalize("NFKD", name or "").encode("ascii", "ignore").decode().lower()
    words = [w for w in re.sub(r"[^a-z ]", "", name.replace("-", " ")).split() if len(w) > 1]
    return " ".join(words)


def pos_group(pos):
    """G, D or F from an ESPN or NHL position code."""
    return "G" if pos == "G" else "D" if pos == "D" else "F"


def nickname_cands(index, name, team):
    """Players on the same NHL team with the same last name whose first names share their first two letters
    (ESPN "Zack", "Sam", "Joe" for the NHL's "Zachary", "Samuel", "Joseph"; findings 112)."""
    words = norm(name).split()
    if len(words) < 2 or not team:
        return {}
    first, last = words[0], " ".join(words[1:])
    out = {}
    for key, cands in index.items():
        kw = key.split()
        if len(kw) >= 2 and " ".join(kw[1:]) == last and kw[0][:2] == first[:2] and kw[0] != first:
            out.update({pid: v for pid, v in cands.items() if v[0] == team})
    return out


def mean(xs):
    xs = [x for x in xs if x is not None]
    return sum(xs) / len(xs) if xs else None


def season_ids(espn_season):
    """ESPN's 2027 season is the NHL's 20262027."""
    y = espn_season - 1
    return y * 10000 + y + 1, (y - 1) * 10000 + y


def et_date():
    return datetime.now(ZoneInfo("America/New_York")).date()


def history_end(today):
    """Last day of game history to load: yesterday, or last night when a 12-3 AM run still has ESPN on the day before
    (findings 183). A clock far from today (tests, backfills) leaves it at today - 1."""
    et = et_date()
    return (et if 0 < (et - today).days <= 1 else today) - timedelta(days=1)


def load_skater_games(s, season, today):
    """This season's skater games with league fantasy points, keyed by (playerId, gameId)."""
    first = date(season // 10000, 9, 20)
    rows = {}
    spans = list(weekly(first, history_end(today)))
    reports = dict(zip([(a, rep) for a, _ in spans for rep in ("summary", "realtime", "timeonice")],
                       pmap(lambda x: stats_report(s, f"skater/{x[2]}", season, x[0], x[1]),
                            [(a, b, rep) for a, b in spans for rep in ("summary", "realtime", "timeonice")])))
    for a, b in spans:
        for r in reports[(a, "summary")]:
            rows[(r["playerId"], r["gameId"])] = {
                "id": r["playerId"], "game": r["gameId"], "date": r["gameDate"], "team": r["teamAbbrev"],
                "name": r["skaterFullName"], "pos": r["positionCode"], "toi": (r.get("timeOnIcePerGame") or 0) / 60,
                **{k: r.get(k) or 0 for k in ("goals", "assists", "ppPoints", "shPoints", "shots")},
                "pim": r.get("penaltyMinutes") or 0}
        for r in reports[(a, "realtime")]:
            row = rows.get((r["playerId"], r["gameId"]))
            if row:
                row.update(hits=r.get("hits") or 0, blockedShots=r.get("blockedShots") or 0, iCF=r.get("totalShotAttempts") or 0)
        for r in reports[(a, "timeonice")]:
            row = rows.get((r["playerId"], r["gameId"]))
            if row:
                row["pptoi"] = (r.get("ppTimeOnIce") or 0) / 60
                row["shtoi"] = (r.get("shTimeOnIce") or 0) / 60
    for row in rows.values():
        for k in ("hits", "blockedShots", "iCF", "pptoi", "shtoi"):
            row.setdefault(k, 0)
        row["points"] = row["goals"] + row["assists"]
        row["fp"] = sum(row[k] * w for k, w in WEIGHTS.items())
    add_ranks(rows.values())
    return list(rows.values())


def _rank_min(vals):
    """Rank of each value, 1 = largest, ties share the smaller rank."""
    return [1 + sum(w > v for w in vals) for v in vals]


def add_ranks(rows):
    """Per (game, team): rank of his PP TOI among the team's skaters, of his TOI among its forwards or defensemen,
    PP1 (top 5 in PP TOI with over half a minute) and top line (top 3 F or top 2 D in TOI). Same as model/train.py."""
    teams, groups = {}, {}
    for r in rows:
        teams.setdefault((r["game"], r["team"]), []).append(r)
        groups.setdefault((r["game"], r["team"], pos_group(r["pos"])), []).append(r)
    for rs in teams.values():
        top = max(r["pptoi"] for r in rs)
        for r, k in zip(rs, _rank_min([r["pptoi"] for r in rs])):
            r["pp_share"] = r["pptoi"] / top if top > 0 else 0.0  # his PP time over the team's most that game
            r["pp_rank"] = k
            r["pp1"] = 1.0 if k <= 5 and r["pptoi"] > 0.5 else 0.0
    for (_, _, grp), rs in groups.items():
        for r, k in zip(rs, _rank_min([r["toi"] for r in rs])):
            r["toi_rank"] = k
            r["top_line"] = 1.0 if k <= (2 if grp == "D" else 3) else 0.0


def load_goalie_games(s, season, today):
    first = date(season // 10000, 9, 20)
    out = []
    for week in pmap(lambda ab: stats_report(s, "goalie/summary", season, *ab), weekly(first, history_end(today))):
        out += [{"id": r["playerId"], "game": r["gameId"], "date": r["gameDate"], "team": r["teamAbbrev"],
                 "name": r["goalieFullName"], "started": r.get("gamesStarted") or 0,
                 "ga": r.get("goalsAgainst") or 0, "toi": r.get("timeOnIce") or 0,
                 "sv": r.get("saves") or 0, "sa": r.get("shotsAgainst") or 0,
                 "wins": r.get("wins") or 0, "losses": r.get("losses") or 0, "otl": r.get("otLosses") or 0,
                 "fp": goalie_fp(r), "home": r["homeRoad"] == "H" if r.get("homeRoad") in ("H", "R") else None}
                for r in week]
    return out


def load_prev_season(s, season):
    """Last season's per-game rates per skater, from season totals."""
    out = {}
    for r in stats_report(s, "skater/summary", season, teams=True):
        gp = r.get("gamesPlayed") or 0
        if gp:
            out[r["playerId"]] = {"gp": gp, "name": r["skaterFullName"], "pos": r["positionCode"],
                                  "team": (r.get("teamAbbrevs") or "").split(",")[-1].strip() or None,
                                  "toi": (r.get("timeOnIcePerGame") or 0) / 60,
                                  **{k: (r.get(k) or 0) for k in ("goals", "assists", "ppPoints", "shPoints", "shots")}}
    for r in stats_report(s, "skater/realtime", season):
        if r["playerId"] in out:
            out[r["playerId"]].update(hits=r.get("hits") or 0, blockedShots=r.get("blockedShots") or 0, iCF=r.get("totalShotAttempts") or 0)
    for r in stats_report(s, "skater/timeonice", season):
        if r["playerId"] in out:
            out[r["playerId"]]["pptoi_tot"] = (r.get("ppTimeOnIce") or 0) / 60
            out[r["playerId"]]["shtoi_tot"] = (r.get("shTimeOnIce") or 0) / 60
    rates = {}
    for pid, t in out.items():
        gp = t["gp"]
        fp = sum((t.get(k) or 0) * w for k, w in WEIGHTS.items())
        rates[pid] = {"gp": gp, "name": t["name"], "pos": t["pos"], "fp": fp / gp, "toi": t["toi"], "team": t.get("team"),
                      "pptoi": t.get("pptoi_tot", 0) / gp, "shtoi": t.get("shtoi_tot", 0) / gp, "points": (t["goals"] + t["assists"]) / gp,
                      **{k: (t.get(k) or 0) / gp for k in ("shots", "iCF", "hits", "blockedShots", "goals", "assists", "ppPoints")}}
    prev_ranks(rates, {pid: t.get("team") for pid, t in out.items()})
    return rates


def prev_ranks(rates, team_of):
    """Last season's usage ranks, for skaters with no game yet this season (findings 213): his PP TOI/G rank among his last
    team's regulars (12 F and 6 D with the most games) and his TOI/G rank among its forwards or defensemen, with pp1 and
    top_line from them as in add_ranks, and his PP TOI/G over the team's highest (pp_share). Without a last team they stay unset and the model fills the training mean."""
    by_team = {}
    for pid, r in rates.items():
        if team_of.get(pid):
            by_team.setdefault(team_of[pid], []).append(pid)
    for pids in by_team.values():
        regs = {g: sorted((p for p in pids if pos_group(rates[p]["pos"]) == g), key=lambda p: -rates[p]["gp"])[:n]
                for g, n in (("F", 12), ("D", 6))}
        pool = regs["F"] + regs["D"]
        for pid in pids:
            r, grp = rates[pid], pos_group(rates[pid]["pos"])
            r["pp_rank"] = 1 + sum(rates[q]["pptoi"] > r["pptoi"] for q in pool if q != pid)
            r["toi_rank"] = 1 + sum(rates[q]["toi"] > r["toi"] for q in regs[grp] if q != pid)
            r["pp1"] = 1.0 if r["pp_rank"] <= 5 and r["pptoi"] > 0.5 else 0.0
            r["top_line"] = 1.0 if r["toi_rank"] <= (2 if grp == "D" else 3) else 0.0
        top = max(rates[p]["pptoi"] for p in pids)  # his PP TOI over his team's top one, the last-game PP share's stand-in
        for pid in pids:
            rates[pid]["pp_share"] = rates[pid]["pptoi"] / top if top > 0 else 0.0


def goalie_fp(r):
    """League fantasy points of an NHL goalie/summary row: W 2, L -1, OTL +1, GA -1, SV 0.2, SO 3."""
    return (2 * (r.get("wins") or 0) - (r.get("losses") or 0) + (r.get("otLosses") or 0) - (r.get("goalsAgainst") or 0)
            + 0.2 * (r.get("saves") or 0) + 3 * (r.get("shutouts") or 0))


def relief_points(s, season):
    """{goalie id: fantasy points in his relief appearances}. ESPN scores relief appearances 0 in this league (since Oct 11
    2026, retroactively), so a per-start rate counts started games only (handoff 486). Empty if the report can't be read."""
    try:
        rows = stats_rows(s, "goalie/summary", isAggregate="false", isGame="true",
                          cayenneExp=f"seasonId={season} and gameTypeId=2 and gamesStarted=0")
    except (requests.RequestException, KeyError, ValueError) as e:
        rows = stats_saved(f"goalie-summary_{season}_relief")
        if rows is None:
            print(f"Relief appearances {season} unavailable: {e!r}", file=sys.stderr)
            return {}
        STATS_FALLBACKS.append("goalie/summary relief")
    out = {}
    for r in rows:
        out[r["playerId"]] = out.get(r["playerId"], 0.0) + goalie_fp(r)
    return out


def load_prev_goalie_season(s, season):
    """Last season per goalie: (games started, fantasy points in started games, saves, shots against, last team). The
    teams are listed in the order he played for them; saves and shots include relief appearances."""
    relief = relief_points(s, season)
    return {r["playerId"]: (r.get("gamesStarted") or 0, goalie_fp(r) - relief.get(r["playerId"], 0.0), r.get("saves") or 0,
                            r.get("shotsAgainst") or 0, (r.get("teamAbbrevs") or "").split(",")[-1].strip() or None)
            for r in stats_report(s, "goalie/summary", season, teams=True)}


def prev_points_pct(s, prev_season):
    """Each team's points% at the end of last season, (2W + OTL) / (2 x games). Empty if the standings can't be read."""
    try:
        end = next(x["standingsEnd"] for x in nhl_get(s, f"{NHL_WEB}/standings-season").json()["seasons"] if x["id"] == prev_season)
        return {r["teamAbbrev"]["default"]: (2 * r["wins"] + r["otLosses"]) / (2 * max(r["gamesPlayed"], 1))
                for r in nhl_get(s, f"{NHL_WEB}/standings/{end}").json().get("standings", [])}
    except (requests.RequestException, KeyError, StopIteration, ValueError, TypeError) as e:  # a null field: handoff 508
        print(f"Last season's standings unavailable, goalie team changes not priced: {e!r}", file=sys.stderr)
        return {}


def opp_last_ga(s, prev_season):
    """{team: last season's goals against per game, shrunk OPP_LAST_SHRINK games toward the league's, / league - 1}. Empty if
    the standings can't be read (handoff 504)."""
    try:
        end = next(x["standingsEnd"] for x in nhl_get(s, f"{NHL_WEB}/standings-season").json()["seasons"] if x["id"] == prev_season)
        rows = nhl_get(s, f"{NHL_WEB}/standings/{end}").json().get("standings", [])
        lg = sum(r["goalAgainst"] for r in rows) / max(sum(r["gamesPlayed"] for r in rows), 1)
        return {r["teamAbbrev"]["default"]: (r["goalAgainst"] + OPP_LAST_SHRINK * lg) / (r["gamesPlayed"] + OPP_LAST_SHRINK) / lg - 1
                for r in rows} if lg else {}
    except (requests.RequestException, KeyError, StopIteration, ValueError, TypeError) as e:  # a null field: handoff 508
        print(f"Last season's goals against unavailable, no opponent term: {e!r}", file=sys.stderr)
        return {}


def opponent_strength(goalie_games, prev_pct):
    """{team: (its points% to date shrunk OPP_SHRINK_GAMES games toward last season's, OPP_CENTER without one) - OPP_CENTER,
    per OPP_SCALE, clipped at +-OPP_CLIP}, from the decisions in this season's goalie rows (findings 262)."""
    pts, games = {}, {}
    for g in goalie_games:
        games.setdefault(g["team"], set()).add(g["game"])
        pts[g["team"]] = pts.get(g["team"], 0) + 2 * g["wins"] + g["otl"]
    out = {}
    for team in set(games) | set(prev_pct):
        n, last = len(games.get(team, ())), prev_pct.get(team, OPP_CENTER)
        pct = (pts.get(team, 0) + 2 * OPP_SHRINK_GAMES * last) / (2 * (n + OPP_SHRINK_GAMES))
        out[team] = min(max((pct - OPP_CENTER) / OPP_SCALE, -OPP_CLIP), OPP_CLIP)
    return out


def nonwin_streaks(goalie_games):
    """{goalie id: his straight starts without a win, latest first} (findings 262)."""
    out = {}
    for g in sorted((g for g in goalie_games if g["started"]), key=lambda g: (g["date"], g["game"]), reverse=True):
        if g["id"] not in out:
            out[g["id"]] = [0, True]
        run = out[g["id"]]
        if run[1]:
            if g["wins"]:
                run[1] = False
            else:
                run[0] += 1
    return {gid: n for gid, (n, _) in out.items()}


def team_form(goalie_games):
    """{team: (straight games without a win, straight wins, last game's goal margin or None)}, latest game first, from
    this season's goalie rows (findings 281-283). A game is won when one of the team's goalies has the win; goals for are
    the other team's goals against in the same game."""
    games = {}
    for g in goalie_games:
        t = games.setdefault((g["team"], g["game"]), {"date": g["date"], "win": False, "ga": 0})
        t["win"] = t["win"] or bool(g["wins"])
        t["ga"] += g.get("ga", 0)
    teams_in = {}
    for team, gid in games:
        teams_in.setdefault(gid, []).append(team)
    out = {}
    for team in {t for t, _ in games}:
        seq = sorted(((t["date"], gid, t) for (tm, gid), t in games.items() if tm == team), key=lambda x: (x[0], x[1]), reverse=True)
        nonwins = next((k for k, (_, _, t) in enumerate(seq) if t["win"]), len(seq))
        wins = next((k for k, (_, _, t) in enumerate(seq) if not t["win"]), len(seq))
        _, gid, last = seq[0]
        opp = [tm for tm in teams_in[gid] if tm != team]
        margin = games[(opp[0], gid)]["ga"] - last["ga"] if opp else None
        out[team] = (nonwins, wins, margin)
    return out


def left_early_teammates(by_player, team_games):
    """{(team, is D): {NHL id: band}} for skaters with TEAMMATE_LEFT_GP+ games who played the team's last game on under
    a TEAMMATE_LEFT_BANDS share of their average minutes; band 0 = under 40%, 1 = 40-55% (findings 307-308)."""
    out = {}
    for pid, gl in by_player.items():
        tg = team_games.get(gl[-1]["team"]) if gl else None
        if not tg or len(gl) < TEAMMATE_LEFT_GP or gl[-1]["game"] != tg[-1]:
            continue
        avg = sum(g["toi"] for g in gl) / len(gl)
        band = next((k for k, (cut, _) in enumerate(TEAMMATE_LEFT_BANDS) if gl[-1]["toi"] < cut * avg), None) if avg else None
        if band is not None:
            out.setdefault((gl[-1]["team"], gl[-1].get("pos") == "D"), {})[pid] = band
    return out


def lowest_toi(by_player, team_games):
    """{(team, is D): fewest minutes among the team's dressed forwards (or D) in its last game} (handoff 360)."""
    out = {}
    for gl in by_player.values():
        tg = team_games.get(gl[-1]["team"]) if gl else None
        if tg and gl[-1]["game"] == tg[-1]:
            key = (gl[-1]["team"], gl[-1].get("pos") == "D")
            out[key] = min(out.get(key, gl[-1]["toi"]), gl[-1]["toi"])
    return out


def form_shift(pos, depth_toi, out_games, form, team_played=99):
    """Shift on each game's dress chance this week (handoffs 340-342, 346, 348 and 349, stacked per 344), and the reasons.
    pos 'F' or 'D'; depth_toi: last-game minutes for a healthy skater who dressed his team's last game, else None;
    out_games: his team's straight games he has missed (not long-term injured), else 0; form: team_form's tuple or None;
    team_played: his team's games so far this season."""
    shift, why = 0.0, []
    nonwins, wins, margin = form or (0, 0, None)
    if depth_toi is not None and depth_toi < DEPTH_TOI[pos]:
        drop = min(SLUMP_DEPTH[pos] if nonwins >= SLUMP_GAMES else 0.0,
                   BLOWOUT_DEPTH if margin is not None and margin <= -BLOWOUT_GOALS else 0.0)
        if drop:
            shift += drop
            why.append("blowout" if drop == BLOWOUT_DEPTH and margin is not None and margin <= -BLOWOUT_GOALS else "slump")
    if depth_toi is not None:
        d = next((x for top, x in (DEPTH_D_SHIFT if pos == "D" else DEPTH_F_SHIFT) if depth_toi < top), 0.0)
        if d:
            shift += d
            why.append("depth_d" if pos == "D" else "depth_f")
        if team_played < EARLY_DEPTH_GAMES and depth_toi < EARLY_DEPTH_TOI[pos]:
            shift += EARLY_DEPTH
            why.append("early")
    if WIN_RUN_OUT_GAMES[0] <= out_games <= WIN_RUN_OUT_GAMES[1] and wins >= WIN_RUN_GAMES:
        shift += WIN_RUN_OUT
        why.append("win_run")
    return shift, why


def shrunk_save_pcts(goalie_games, prev_goalies):
    """Each goalie's save% this season shrunk SAVE_SHRINK[0] shots toward last season's, itself shrunk SAVE_SHRINK[1] shots
    toward last season's league save% (findings 330 (1)). Returns ({goalie id: save%}, league save%)."""
    sv_all = sum(t[2] for t in prev_goalies.values())
    sa_all = sum(t[3] for t in prev_goalies.values())
    lg = sv_all / sa_all if sa_all else LEAGUE_SAVE_PCT
    prior = {gid: (t[2] + lg * SAVE_SHRINK[1]) / (t[3] + SAVE_SHRINK[1]) for gid, t in prev_goalies.items()}
    now = {}
    for g in goalie_games:
        t = now.setdefault(g["id"], [0, 0])
        t[0] += g.get("sv", 0); t[1] += g.get("sa", 0)
    out = {gid: (sv + prior.get(gid, lg) * SAVE_SHRINK[0]) / (sa + SAVE_SHRINK[0]) for gid, (sv, sa) in now.items()}
    return {**{gid: v for gid, v in prior.items() if gid not in out}, **out}, lg


def displaced_skaters(by_player, team_games, healthy, pickable=None):
    """When a regular (dressed 80%+ of his team's 5-20 games before the gap) has missed 3+ straight team games and
    ESPN now lists him healthy or day-to-day, the team's skater at his position (F or D) with the least ice time in
    the last game is the one who sits, among those ESPN lists healthy too (handoff 403). healthy: NHL ids ESPN lists
    without a longer injury. pickable: NHL ids the cut may land on (handoff 620: healthy plus skaters ESPN's pool here
    doesn't carry, who have no status), healthy when None.
    Returns {nhl id of the displaced player: (cut to P(dresses), regular's name)}."""
    last = {}
    for pid, gl in by_player.items():
        tg = team_games.get(gl[-1]["team"], [])
        if tg:
            played = {g["game"] for g in gl}
            streak = next((i for i, g in enumerate(reversed(tg)) if g in played), len(tg))
            last[pid] = (gl[-1], tg, played, streak)
    out = {}
    for pid, (g, tg, played, streak) in last.items():
        before = tg[:len(tg) - streak][-20:]
        if streak < 3 or pid not in healthy or len(before) < 5 or sum(x in played for x in before) < 0.8 * len(before):
            continue
        grp = "D" if g["pos"] == "D" else "F"
        depth = [(h["toi"], hid) for hid, (h, htg, _, hs) in last.items() if hs == 0 and h["team"] == g["team"]
                 and h["game"] == tg[-1] and ("D" if h["pos"] == "D" else "F") == grp and hid in (healthy if pickable is None else pickable)]
        if depth:
            out[min(depth)[1]] = (DISPLACED_CUT[grp], g["name"])
    return out


def roster_moves(by_player, team_games, listed, healthy, available=None):
    """Trades and waiver claims, from ESPN's NHL team for each skater (listed: {nhl id: NHL team}) against his game log.
    Arrival (findings 269, 272, handoff 337): listed on a team he has played under ARRIVAL_GAMES games for, after games for
    another NHL team this season; the team's skater at his position (F or D) with the least ice time in its last game, not
    the newcomer, sits more by DISPLACED_CUT. Departure (findings 270-272, handoff 338): a defenseman who dressed in one of
    the team's last DEPARTED_D_GAMES games and is now listed on another team lifts the team's D listed with it and healthy
    (healthy: no ESPN status at all) who missed the last 1-4 team games. The cut only lands on a skater in available (no
    ESPN status or day-to-day; handoff 403), all of them when None.
    Returns ({nhl id: (cut, newcomer's name)}, {nhl id: departed D's name})."""
    last, streaks = {}, {}
    for pid, gl in by_player.items():
        tg = team_games.get(gl[-1]["team"], [])
        if tg:
            played = {g["game"] for g in gl}
            last[pid] = gl[-1]
            streaks[pid] = next((i for i, g in enumerate(reversed(tg)) if g in played), len(tg))
    grp = lambda g: "D" if g["pos"] == "D" else "F"
    available = set(last) if available is None else available
    cuts, lifts = {}, {}
    for pid, team in listed.items():
        gl = by_player.get(pid)
        if not gl or not team_games.get(team):
            continue
        here = sum(g["team"] == team for g in gl)
        if here < ARRIVAL_GAMES and any(g["team"] != team for g in gl):
            tg = team_games[team]
            depth = [(h["toi"], hid) for hid, h in last.items() if hid != pid and streaks[hid] == 0 and h["team"] == team
                     and h["game"] == tg[-1] and grp(h) == grp(gl[-1]) and listed.get(hid, team) == team and hid in available]
            if depth:
                cuts.setdefault(min(depth)[1], (DISPLACED_CUT[grp(gl[-1])], gl[-1]["name"]))
        # his last game for a team other than the one he is listed on now, so the lift outlasts his first game for the new
        # team (handoff 402)
        prev = next((g for g in reversed(gl) if g["team"] != team), None)
        old = prev["team"] if prev else None
        if old and team in team_games and grp(prev) == "D" and prev["game"] in team_games.get(old, [])[-DEPARTED_D_GAMES:]:
            for hid, h in last.items():
                if h["team"] == old and grp(h) == "D" and listed.get(hid) == old and hid in healthy \
                        and DEPARTED_D_OUT[0] <= streaks[hid] <= DEPARTED_D_OUT[1]:
                    lifts.setdefault(hid, prev["name"])
    return cuts, lifts


def lineup_context(by_player, team_games):
    """Per skater (findings 320 (1)): he missed his team's last game; how many same-position (F or D) teammates with 5+
    games and more TOI/G missed it; how many teammates with 5+ games and more PP TOI/G (over half a minute) missed it.
    The count is 0 for a skater with under 5 games. Same as model/train.py add_context."""
    info, runs = {}, {}
    for pid, gl in by_player.items():
        tg = team_games.get(gl[-1]["team"], [])
        info[pid] = (gl[-1]["team"], pos_group(gl[-1]["pos"]), len(gl), mean([g["toi"] for g in gl]),
                     mean([g["pptoi"] for g in gl]), float(bool(tg) and gl[-1]["game"] != tg[-1]))
        # his run of missed team games back from the last one (to 10), and back after missing the one before (findings 320 (5))
        mine, last10 = {g["game"] for g in gl if g["team"] == gl[-1]["team"]}, tg[-10:][::-1]
        runs[pid] = (float(next((j for j, x in enumerate(last10) if x in mine), len(last10))),
                     float(len(last10) >= 2 and last10[0] in mine and last10[1] not in mine))
    out_regs = {}
    for v in info.values():
        if v[2] >= 5 and v[5]:
            out_regs.setdefault(v[0], []).append(v)
    out = {}
    for pid, (team, grp, gp, toi, pp, missed) in info.items():
        mates = out_regs.get(team, []) if gp >= 5 else []
        out[pid] = {"missed_last": missed, "out_run": runs[pid][0], "back_last": runs[pid][1],
                    "out_above_toi": float(sum(v[1] == grp and v[3] > toi for v in mates)),
                    "out_above_pp": float(sum(v[4] > 0.5 and v[4] > pp for v in mates))}
    return out


TEAMMATE_REP, TEAMMATE_K = {"F": 12.0, "D": 17.0}, 2.0  # usual minutes shrunk 2 games to these (handoff 678)
PP_TEAM_MIN, PP_RATE_K = 0.25, 5.0  # a game counts for his PP share when the team had over 0.25 PP min; rate shrunk 5 games


def teammate_inputs(by_player, team_games, boost_x=None, boost_week=None):
    """The forecast ridges' teammate and PP-share inputs per skater (handoff 678, findings 498; model/train.py add_teammates).
    Usual minutes m = (TOI with that team this season + 2 x 12 min F / 17 D) / (games with it + 2). His team = his last
    game's. C10 = mean over his last 10 games with the team of the summed m of same-position (F or D) teammates who dressed;
    C_hat = sum over same-position teammates whose latest game was for the team of m x their next-week dress share (the
    boosted Week dress model's raw output, model/season_boost_week.json, before the per-game lifts; a teammate it doesn't
    cover: his share of the team's last 10 games); sh_hat = (C10 - C_hat) x m / (C_hat + m), None without the Week model.
    ps_l5 / l10 / std: his PP TOI / the team's PP time (the most PP TOI of any of its skaters that game, games over 0.25
    min, capped at 1) over his last 5 / 10 / season games; ppx_w = ps_w (missing 0) x the team's PP minutes per game
    shrunk 5 games to the league's."""
    present, team_pp, tot, is_d = {}, {}, {}, {}
    for pid, gl in by_player.items():
        if not gl:
            continue
        is_d[pid] = gl[-1].get("pos") == "D"
        for g in gl:
            k = (g["team"], g["game"])
            present.setdefault(k, []).append(pid)
            team_pp[k] = max(team_pp.get(k, 0.0), g.get("pptoi") or 0.0)
            t = tot.setdefault((pid, g["team"]), [0.0, 0])
            t[0] += g["toi"]
            t[1] += 1

    def usual(pid, team):
        s, n = tot.get((pid, team), (0.0, 0))
        return (s + TEAMMATE_K * TEAMMATE_REP["D" if is_d[pid] else "F"]) / (n + TEAMMATE_K)
    pp_sum, pp_n = {}, {}
    for team, tg in team_games.items():
        pp_sum[team], pp_n[team] = sum(team_pp.get((team, g), 0.0) for g in tg), len(tg)
    league = sum(pp_sum.values()) / sum(pp_n.values()) if sum(pp_n.values()) else 0.0
    rate = {t: (pp_sum[t] + PP_RATE_K * league) / (pp_n[t] + PP_RATE_K) for t in pp_sum}
    roster, q = {}, {}
    for pid, gl in by_player.items():
        if not gl:
            continue
        team = gl[-1]["team"]
        roster.setdefault((team, is_d[pid]), []).append(pid)
        if boost_week:
            if pid in (boost_x or {}):
                q[pid] = min(max(season_boost.predict(boost_week, boost_x[pid]), 0.0), 1.0)
            else:
                last10, mine = team_games.get(team, [])[-10:], {g["game"] for g in gl}
                q[pid] = sum(g in mine for g in last10) / len(last10) if last10 else 0.0
    out = {}
    for pid, gl in by_player.items():
        if not gl:
            continue
        team, d = gl[-1]["team"], is_d[pid]
        m = usual(pid, team)
        f = {"sh_hat": None}
        mine = [g["game"] for g in gl if g["team"] == team][-10:]
        if boost_week and mine:
            c10 = mean([sum(usual(i, team) for i in present.get((team, g), ()) if i != pid and is_d[i] == d) for g in mine])
            c_hat = sum(q[i] * usual(i, team) for i in roster.get((team, d), ()) if i != pid)
            f["sh_hat"] = (c10 - c_hat) * m / (c_hat + m)
        f["sh_hat_D"] = None if f["sh_hat"] is None else f["sh_hat"] * d
        tpp = [team_pp.get((g["team"], g["game"]), 0.0) for g in gl]
        shares = [min((g.get("pptoi") or 0.0) / t, 1.0) if t > PP_TEAM_MIN else None for g, t in zip(gl, tpp)]
        for w, n in (("l5", 5), ("l10", 10), ("std", None)):
            tail = [v for v in (shares[-n:] if n else shares) if v is not None]
            f[f"ps_{w}"] = mean(tail) if tail else None
            f[f"ppx_{w}"] = (f[f"ps_{w}"] or 0.0) * rate[team] if team in rate else None
        out[pid] = f
    return out


def next_up_pp_d(by_player, team_games, out):
    """Per team, defensemen with 5+ games this season ranked by PP TOI/G: when the top one (1+ PP min/G) missed the team's
    last game or ESPN has him OUT, IR or suspended (out: NHL ids), the next healthy one who played that game gets more
    power-play time (findings 310 (5)). Returns {nhl id of the next-up D: top D's name}."""
    teams = {}
    for pid, gl in by_player.items():
        if len(gl) >= 5 and gl[-1]["pos"] == "D":
            teams.setdefault(gl[-1]["team"], []).append((sum(g["pptoi"] for g in gl) / len(gl), pid, gl))
    boost = {}
    for team, ds in teams.items():
        tg = team_games.get(team, [])
        if not tg:
            continue
        ds.sort(key=lambda d: -d[0])
        top_pp, top, top_gl = ds[0]
        if top_pp < NEXT_UP_PP_D_MIN or not (top in out or top_gl[-1]["game"] != tg[-1]):
            continue
        nxt = next((pid for _, pid, gl in ds[1:] if pid not in out and gl[-1]["game"] == tg[-1]), None)
        if nxt is not None:
            boost[nxt] = top_gl[-1]["name"]
    return boost


def load_goalie_starts(s, seasons):
    """{NHL id: NHL games started over these seasons}, from the goalie summary report; a season it can't read counts 0."""
    out = {}
    for season in seasons:
        try:
            rows = stats_report(s, "goalie/summary", season)
        except (requests.RequestException, ValueError, KeyError) as e:
            print(f"NHL goalie summary {season} unavailable: {e}", file=sys.stderr)
            continue
        for r in rows:
            if r.get("playerId"):
                out[r["playerId"]] = out.get(r["playerId"], 0) + (r.get("gamesStarted") or 0)
    return out


def load_birthdates(s, seasons, bios=None):
    """NHL id: birth date, from the stats API's skater bios report for these seasons. Empty if it can't be read: the
    Season rating then goes without its age adjustment. bios, if given, is filled with {id: (birth date, draft overall,
    first NHL season)} for the boosted Season models (findings 360 (3))."""
    out = {}
    for season in seasons:
        try:
            rows = stats_report(s, "skater/bios", season)
        except (requests.RequestException, ValueError, KeyError) as e:
            print(f"NHL skater bios {season} unavailable: {e}", file=sys.stderr)
            continue
        for r in rows:
            try:
                out.setdefault(r["playerId"], date.fromisoformat(r["birthDate"]))
            except (KeyError, TypeError, ValueError):
                pass
            if bios is not None and r.get("playerId") and r["playerId"] not in bios:
                bios[r["playerId"]] = (out.get(r["playerId"]), r.get("draftOverall"), r.get("firstSeasonForGameType"))
    for season in seasons:  # goalies too, for the Season start share's age cut (handoff 640)
        try:
            rows = stats_report(s, "goalie/bios", season)
        except (requests.RequestException, ValueError, KeyError) as e:
            print(f"NHL goalie bios {season} unavailable: {e}", file=sys.stderr)
            continue
        for r in rows:
            try:
                out.setdefault(r["playerId"], date.fromisoformat(r["birthDate"]))
            except (KeyError, TypeError, ValueError):
                pass
    return out


def season_age_adj(birth, today):
    """Season FP/G adjustment for age: young skaters improve through the season, 30+ fade (findings 310 (3))."""
    if birth is None:
        return 0.0
    age = (today - birth).days / 365.25
    return AGE_YOUNG[1] * max(0.0, AGE_YOUNG[0] - age) - AGE_OLD[1] * max(0.0, age - AGE_OLD[0])


def load_xg(s, year):
    """MoneyPuck season file: xG per game (all situations) for the model, plus the season counts behind
    expected fantasy points (all situations, power play and short-handed). Empty if the file isn't there yet."""
    try:
        text = nhl_get(s, MONEYPUCK.format(year=year)).text
    except requests.RequestException as e:
        print(f"MoneyPuck {year} unavailable: {e}", file=sys.stderr)
        return {}
    lines = text.splitlines()
    if not lines or "situation" not in lines[0]:  # a 200 with an empty or odd body: rate without xG, not without ratings
        print(f"MoneyPuck {year} returned no table", file=sys.stderr)
        return {}
    head = lines[0].split(",")
    ix = {c: head.index(c) for c in head}
    num = lambda f, c: float(f[ix[c]] or 0) if c in ix else 0.0
    sits = {"all": "", "5on4": "pp_", "4on5": "sh_"}
    raw = {}
    for line in lines[1:]:
        f = line.split(",")
        if len(f) < len(head) or f[ix["situation"]] not in sits:
            continue
        pre, row = sits[f[ix["situation"]]], raw.setdefault(int(f[ix["playerId"]]), {})
        row.update({pre + "ixg": num(f, "I_F_xGoals"), pre + "goals": num(f, "I_F_goals"),
                    pre + "assists": num(f, "I_F_primaryAssists") + num(f, "I_F_secondaryAssists"),
                    pre + "tm_xg": num(f, "OnIce_F_xGoals") - num(f, "I_F_xGoals"),
                    pre + "tm_goals": num(f, "OnIce_F_goals") - num(f, "I_F_goals"),
                    pre + "ogf": num(f, "OnIce_F_goals"), pre + "oxgf": num(f, "OnIce_F_xGoals")})
        if not pre:
            row.update(gp=num(f, "games_played"), onice_xgf=num(f, "OnIce_F_xGoals"), shots=num(f, "I_F_shotsOnGoal"),
                       hits=num(f, "I_F_hits"), blocks=num(f, "shotsBlockedByPlayer"), pos=f[ix["position"]] if "position" in ix else "")
            # the boosted Season FP/G's MoneyPuck rates (season_boost.mp_rates, findings 360 (4))
            row.update(icetime=num(f, "icetime"), hdxg=num(f, "I_F_highDangerxGoals"), gamescore=num(f, "gameScore"),
                       a1=num(f, "I_F_primaryAssists"), takeaways=num(f, "I_F_takeaways"), oz=num(f, "I_F_oZoneShiftStarts"),
                       dz=num(f, "I_F_dZoneShiftStarts"), oxg_pct=num(f, "onIce_xGoalsPercentage") if "onIce_xGoalsPercentage" in ix else None)
        elif pre == "pp_":
            row["pp_icetime"] = num(f, "icetime")
    out = {}
    for pid, r in raw.items():
        if r.get("gp"):
            out[pid] = {**r, "ixg": r["ixg"] / r["gp"], "onice_xgf": r["onice_xgf"] / r["gp"]}
    return out


def expected_fp(now, prev, is_d):
    """Season fantasy points per game, actual and expected from chances (xG research, sections 3-5).

    Goals become 2 x his xG; assists become teammates' on-ice xG x his share of the teammate goals he assists on
    (this season + last, shrunk to the position average over 15 goals); PP and SH points the same way.
    Shots, hits and blocks count as they are."""
    if not now or not now.get("gp"):
        return None
    prev = prev or {}
    p_all, p_pp = (XFP_SHARE_D if is_d else XFP_SHARE_F)
    share = lambda a, g, p: (now.get(a, 0) + prev.get(a, 0) + XFP_PRIOR_GOALS * p) / (now.get(g, 0) + prev.get(g, 0) + XFP_PRIOR_GOALS)
    s_all, s_pp = share("assists", "tm_goals", p_all), share("pp_assists", "pp_tm_goals", p_pp)
    stable = 0.1 * now["shots"] + 0.1 * now["hits"] + 0.5 * now["blocks"]
    x = (2 * now["ixg"] * now["gp"] + s_all * now["tm_xg"] + 0.5 * (now.get("pp_ixg", 0) + s_pp * now.get("pp_tm_xg", 0))
         + 0.5 * (now.get("sh_ixg", 0) + s_all * now.get("sh_tm_xg", 0)) + stable)
    actual = (2 * now["goals"] + now["assists"] + 0.5 * (now.get("pp_goals", 0) + now.get("pp_assists", 0))
              + 0.5 * (now.get("sh_goals", 0) + now.get("sh_assists", 0)) + stable)
    gp = now["gp"]
    out = {"gp": int(gp), "fpg": round(actual / gp, 2), "xfpg": round(x / gp, 2)}
    gap = out["fpg"] - out["xfpg"]
    if gp >= LUCK_MIN_GP and abs(gap) >= LUCK_GAP:
        out["luck"] = "hot" if gap > 0 else "cold"
    return out


def nhl_xfp(x, games):
    """expected_fp's note on the NHL's own points per game: MoneyPuck's 5-on-4 / 4-on-5 split misses PP and SH points
    scored in other strengths (PPP -9%, SHP -14%), so the shown pts/game uses his NHL games, and the expected number moves
    by the same amount, keeping the gap that decides hot or cold (handoff 487)."""
    if not x or not games:
        return x
    nhl = sum(g.get("fp") or 0 for g in games) / len(games)
    return {**x, "fpg": round(nhl, 2), "xfpg": round(x["xfpg"] + nhl - x["fpg"], 2)}


def week_schedule(s, monday, games=None, weeks=1, starts=None, results=None, names=None):
    """NHL abbrev -> sorted list of game dates (ISO) in the Monday-Sunday week(s) from monday (2 in a playoff round).
    games, if given, is filled with NHL abbrev -> [(date, opponent, home)]; starts with (NHL abbrev, date) -> the game's
    start time (UTC ISO), when the schedule gives one (findings 241); results with (home abbrev, date) -> its state and
    score, and names with abbrev -> team name, for the Predicted winners tab (findings 450)."""
    out = {}
    days = [d for k in range(weeks) for d in nhl_get(s, f"{NHL_WEB}/schedule/{(monday + timedelta(days=7 * k)).isoformat()}").json().get("gameWeek", [])]
    for day in days:
        for g in day.get("games", []):
            if g.get("gameType") == 2 and g.get("gameScheduleState", "OK") not in ("PPD", "CNCL"):  # postponed or cancelled: not played on this date (handoff 660)
                for side, other in (("awayTeam", "homeTeam"), ("homeTeam", "awayTeam")):
                    out.setdefault(g[side]["abbrev"], []).append(day["date"])
                    if games is not None:
                        games.setdefault(g[side]["abbrev"], []).append((day["date"], g[other]["abbrev"], side == "homeTeam"))
                    if starts is not None and g.get("startTimeUTC"):
                        starts[(g[side]["abbrev"], day["date"])] = g["startTimeUTC"]
                    if names is not None and (g[side].get("commonName") or {}).get("default"):
                        names[g[side]["abbrev"]] = g[side]["commonName"]["default"]
                if results is not None:
                    results[(g["homeTeam"]["abbrev"], day["date"])] = {
                        "state": g.get("gameState"), "home_score": g["homeTeam"].get("score"), "away_score": g["awayTeam"].get("score"),
                        "last": (g.get("gameOutcome") or {}).get("lastPeriodType")}
    return out


def team_strength(s, prev_season):
    """Goal differential per game this season, shrunk over 15 games toward half of last season's (findings section 70).
    Empty if the standings can't be read, and then no start is priced by schedule."""
    try:
        end = next(x["standingsEnd"] for x in nhl_get(s, f"{NHL_WEB}/standings-season").json()["seasons"] if x["id"] == prev_season)
        rows = lambda when: {r["teamAbbrev"]["default"]: r for r in nhl_get(s, f"{NHL_WEB}/standings/{when}").json().get("standings", [])}
        last = {t: (r["goalFor"] - r["goalAgainst"]) / max(r["gamesPlayed"], 1) for t, r in rows(end).items()}
        return {t: (r["goalFor"] - r["goalAgainst"] + SCHED_SHRINK * 0.5 * last.get(t, 0.0)) / (r["gamesPlayed"] + SCHED_SHRINK)
                for t, r in rows("now").items()}
    except (requests.RequestException, KeyError, StopIteration, ValueError, TypeError) as e:  # a null field: handoff 508
        print(f"Standings unavailable, goalie starts not priced by schedule: {e!r}", file=sys.stderr)
        return {}


def team_xgd_rows(s, year):
    """{team: (xGF, xGA, games)} from MoneyPuck's team file, all situations; None if it can't be read."""
    try:
        lines = nhl_get(s, MONEYPUCK_TEAMS.format(year=year)).text.splitlines()
    except requests.RequestException as e:
        print(f"MoneyPuck teams {year} unavailable: {e}", file=sys.stderr)
        return None
    head = lines[0].split(",") if lines else []
    need = ("team", "situation", "games_played", "xGoalsFor", "xGoalsAgainst")
    if any(c not in head for c in need):
        print(f"MoneyPuck teams {year} returned no table", file=sys.stderr)
        return None
    ix = {c: head.index(c) for c in need}  # the file names "team" twice; the first is the abbreviation
    out = {}
    try:
        for line in lines[1:]:
            f = line.split(",")
            if len(f) >= len(head) and f[ix["situation"]] == "all":
                out[f[ix["team"]]] = tuple(float(f[ix[c]] or 0) for c in ("xGoalsFor", "xGoalsAgainst", "games_played"))
    except ValueError as e:
        print(f"MoneyPuck teams {year} unreadable: {e}", file=sys.stderr)
        return None
    return out


def team_xgd(s, year):
    """Expected-goal differential per game, shrunk over 15 games toward half of last season's, for the Predicted winners
    picks (handoff 449, findings 402). Empty when either season's file can't be read: the picks then use goal differential."""
    now, last = team_xgd_rows(s, year), team_xgd_rows(s, year - 1)
    if now is None or not last:
        return {}
    prior = {t: (f - a) / g for t, (f, a, g) in last.items() if g}
    return {t: (f - a + SCHED_SHRINK * 0.5 * prior.get(t, 0.0)) / (g + SCHED_SHRINK)
            for t, (f, a, g) in {**{t: (0.0, 0.0, 0.0) for t in prior}, **now}.items()}


def model_win_prob(gd_team, gd_opp, home):
    return 1 / (1 + math.exp(-(SCHED_WIN[0] + SCHED_WIN[1] * (gd_team - gd_opp) + SCHED_WIN[2] * home)))


ROSTER_WAITS = (0, 3, 10)  # seconds before each roster try: a timeout must not take a team's goalies to 0 (findings 230)


def roster(s, team, goalie_games=()):
    """Current NHL roster: [(id, full name, position code)]. Tried with backoff; if it still can't be read, the goalies
    who started for the team this season stand in (from goalie_games), so its goalies keep their Season rating."""
    for wait in ROSTER_WAITS:
        time.sleep(wait)
        try:
            r = s.get(f"{NHL_WEB}/roster/{team}/current", headers=UA, timeout=30)
            r.raise_for_status()
            data = r.json()
            return [(p["id"], f'{p["firstName"]["default"]} {p["lastName"]["default"]}', p.get("positionCode", "G" if grp == "goalies" else ""))
                    for grp in ("forwards", "defensemen", "goalies") for p in data.get(grp, [])]
        except (requests.RequestException, ValueError, KeyError, TypeError, AttributeError) as e:
            print(f"Roster {team} unavailable: {e!r}", file=sys.stderr)
    names = {}
    for g in goalie_games:
        if g["team"] == team and g["started"]:
            names[g["id"]] = g["name"]
    return [(gid, name, "G") for gid, name in names.items()]


class Model:
    def __init__(self):
        m = json.loads((ROOT / "model" / "rating_model.json").read_text())
        self.sk, self.dress_table, self.g = m["skater"], m["dress"], m["goalie"]
        self.dress_lr = m.get("dress_logit")
        sd = ROOT / "model" / "season_dress.json"
        self.season_lr = json.loads(sd.read_text()) if sd.exists() else None
        sr = ROOT / "model" / "season_range.json"
        self.season_range_table = json.loads(sr.read_text()) if sr.exists() else None
        # the Season FP/G's boosted next-week TOI/G and PP TOI/G forecasts (handoff 668); None without both files
        tb = {k: season_boost.load(k) for k in ("toi", "pptoi")}
        self.toi_boost = tb if all(tb.values()) else None

    def season_range(self, season, is_d, gp_last, gp_before, age=None, gp_now=0):
        """80% range of the Season rating and his experience group (findings 345): rookies and second-year players finish
        further above their Season rating than veterans do. gp_last / gp_before: NHL games last season / two seasons ago; age in
        years (28+ is a veteran whatever his recent games: back from the AHL, Europe or injury). gp_now: his NHL games this
        season; late in the season both ends widen, and early on a low-tier player's low end comes in (handoff 619)."""
        t = self.season_range_table
        if not t:
            return None, None
        exp = "rookie" if gp_last + gp_before < t["rookie_gp"] else "year 2" if gp_before < t["rookie_gp"] else "veteran"
        if age is not None and age >= t.get("veteran_age", 99):
            exp = "veteran"
        pos = "D" if is_d else "F"
        lo_cut, hi_cut = t["cuts"][pos]
        tier = "low" if season < lo_cut else "mid" if season < hi_cut else "top"
        lo, hi = t["cells"][f"{pos}|{tier}|{exp}"]
        ph = t.get("phase") or {}
        if ph and gp_now >= ph["late_gp"]:
            lo, hi = lo * ph["late_scale"], hi * ph["late_scale"]
        elif ph and 1 <= gp_now <= ph["early_gp"] and tier == "low":
            lo *= ph["early_low_tier_lo_scale"]
        elif ph and exp == "rookie" and ph.get("rookie_mid_gp", [0, -1])[0] <= gp_now <= ph.get("rookie_mid_gp", [0, -1])[1]:
            lo, hi = lo * ph["rookie_mid_scale"], hi * ph["rookie_mid_scale"]  # handoff 663
        return [round(max(season + lo, 0.0), 2), round(season + hi, 2)], exp

    def season_dress(self, x, shift=0.0):
        """Share of the team's remaining games he dresses (rest-of-season logistic, findings section 56)."""
        return 1 / (1 + math.exp(-self.season_dress_logit(x, shift)))

    def season_dress_logit(self, x, shift=0.0):
        m = self.season_lr
        z = m["intercept"] + sum(c * x[k] for k, c in m["coef"].items()) + shift
        if x.get("os_long"):
            z += DURABLE_OUT[0] * x["prev_dress_rate"] + DURABLE_OUT[1] * x["fpg"]
        stuck = min(x.get("gp_now", 0), 40) / 40
        if x.get("no_prev"):
            z += NEW_PLAYER_SEASON * stuck + FEW_GAMES_SEASON * (x.get("gp_now", 0) <= 5)
        elif x.get("prev_dress_rate", 1.0) < 0.5:
            z += PART_TIMER_SEASON * stuck
        return z

    def fpg(self, feats, season=False):
        """Points a game: the Week rating's ridge, or with season=True the Season rating's (no hinge curves, findings 320 (2);
        decomposed scoring forecasts, findings 320 (3); boosted ice-time forecasts, handoff 668)."""
        feats = {**feats, **forecast_features(feats, self.sk, self.toi_boost if season else None, season)}
        m = self.sk.get("season", self.sk) if season else self.sk
        if season and m.get("rates"):
            feats |= season_features(feats, m)
        total = m["intercept"]
        for name, c in zip(m["features"], m["coef"]):
            v = feats.get(name)
            total += c * (m["fill"][name] if v is None else v)
        return max(total, 0.0)

    def dress(self, d3, d10):
        b10 = 0 if d10 <= 0.5 else 1 if d10 <= 0.8 else 2
        key = f"{round(d3 * 3)}_{b10}"
        if key in self.dress_table:
            return self.dress_table[key]
        same = [v for k, v in self.dress_table.items() if k.startswith(f"{round(d3 * 3)}_")]
        return sum(same) / len(same) if same else 0.5

    def dress_logit(self, f):
        """P(dresses) per team game from lineup history (correlation research section 6, handoff row 11)."""
        m = self.dress_lr
        z = m["intercept"] + sum(c * f[k] for k, c in m["coef"].items())
        return 1 / (1 + math.exp(-z))

    def p_start(self, feats):
        z = self.g["intercept"] + sum(c * feats[n] for n, c in zip(self.g["features"], self.g["coef"]))
        return 1 / (1 + math.exp(-z))


def dressed_any_team(gl, tg, team_games, n):
    """His share of his current team's last n games as the Week dress logistic was fit: games he played for any team that
    fall inside that team's own last n, over n (a skater traded within them keeps his old team's games; handoff 717)."""
    last = tg[-n:]
    if not last:
        return None
    team, windows = gl[-1]["team"] if gl else None, {}
    for g in gl:
        if g["team"] not in windows:
            windows[g["team"]] = set(last if g["team"] == team else team_games.get(g["team"], [])[-n:])
    return sum(g["game"] in windows[g["team"]] for g in gl) / len(last)


def skater_features(games, prev, xg_now, xg_prev, team_games, is_d=False, p2=None, context=None, age=None, two_season=False):
    """Inputs for one skater. games: his games this season, oldest first. team_games: his team's game ids, oldest first.
    p2: his per-game rates two seasons ago (findings 310 (4)), None if he didn't play then. context: his lineup_context
    entry (None before his first game). age: his age in years on the matchup Monday, None if unknown. two_season: with no
    game yet, the this-season windows fall back to last season and two seasons ago, each game counting equally (the
    Week's FP/G, handoff 429), instead of last season alone."""
    f = {"is_D": 1.0 if is_d else 0.0, "age_m": age}
    for k in ("missed_last", "out_above_toi", "out_above_pp", "out_run", "back_last"):
        f[k] = (context or {}).get(k) if games else None
    # last game's and last 3 games' role (findings 320 (1))
    for c in ("pp_share", "pp_rank", "toi_rank", "pp1", "top_line"):
        f[f"r1_{c}"] = games[-1].get(c) if games else None
        f[f"r3_{c}"] = mean([g.get(c) for g in games[-3:]]) if games else None
    w2 = min(p2["gp"] / 82, 1) if p2 else 0.0
    for r in P2_RATES + ["goals", "assists"]:
        f[f"p2_{r}"] = p2.get(r) if p2 else None
    f["p2_gp"], f["no_p2"] = (p2["gp"], 0.0) if p2 else (0, 1.0)
    for r in ("fp", "toi", "pptoi"):
        f[f"p2_{r}_w"] = (p2.get(r) or 0) * w2 if p2 else 0.0
    if prev:
        for r in GAME_RATES:
            f[f"prev_{r}"] = prev.get(r)
        f["prev_gp"] = prev["gp"]
    f["no_prev"] = 0.0 if prev else 1.0
    f["prev_gp"] = f.get("prev_gp", 0)
    for k in ("ixg", "onice_xgf"):
        f[f"prev_{k}"] = (xg_prev or {}).get(k)
        f[f"std_{k}"] = (xg_now or {}).get(k)
    gp = len(games)
    f["std_gp"] = gp
    for r in GAME_RATES:
        for n, w in ((5, "l5"), (10, "l10"), (20, "l20"), (None, "std")):
            tail = games[-n:] if n else games
            # no games yet this season: lean on last season
            f[f"{w}_{r}"] = mean([g[r] for g in tail]) if tail else f.get(f"prev_{r}")
    for r in RANK_RATES:  # before his first game: last season's ranks (findings 213), else None and the training mean
        for n, w in ((5, "l5"), (10, "l10"), (20, "l20"), (None, "std")):
            tail = games[-n:] if n else games
            f[f"{w}_{r}"] = mean([g.get(r) for g in tail]) if tail else (prev or {}).get(r)
    if f.get("std_ixg") is None and not gp:
        f["std_ixg"], f["std_onice_xgf"] = f["prev_ixg"], f["prev_onice_xgf"]
    # the ice-time forecast's inputs (findings 310 (1)): last game and last 3 games this season
    f["last_toi"], f["pp_l1"] = (games[-1]["toi"], games[-1]["pptoi"]) if games else (None, None)
    f["toi_l3"] = mean([g["toi"] for g in games[-3:]]) if games else None
    f["pp_l3"] = mean([g["pptoi"] for g in games[-3:]]) if games else None
    # the Season rating's decomposed inputs (findings 320 (3)): this season's and last season's totals with MoneyPuck's
    # on-ice goals and xG for (all situations, 5 on 4), and short-handed ice time
    for k, c in (("points", "points"), ("ppPoints", "ppPoints"), ("toi", "toi"), ("pptoi", "pptoi")):
        f[f"c_{k}"] = sum(g[c] for g in games)
        f[f"pv_{k}"] = prev[c] * prev["gp"] if prev and prev.get(c) is not None else None
    for k, c in (("a_ogf", "ogf"), ("a_oxgf", "oxgf"), ("pp_ogf", "pp_ogf"), ("pp_oxgf", "pp_oxgf")):
        f[f"c_{k}"] = (xg_now or {}).get(c)
        f[f"pv_{k}"] = (xg_prev or {}).get(c)
    if f["pv_a_oxgf"] is None or (f["pv_a_oxgf"] == 0 and (f["pv_toi"] or 0) > 100):  # no MoneyPuck season for him
        for k in ("a_ogf", "a_oxgf", "pp_ogf", "pp_oxgf"):
            f[f"pv_{k}"] = None
    sh = [g.get("shtoi", 0) for g in games]
    f["sh_l1"], f["sh_l5"], f["sh_l10"], f["sh_std"] = (sh[-1], mean(sh[-5:]), mean(sh[-10:]), mean(sh)) if sh else (None,) * 4
    f["sh_prev"] = prev.get("shtoi") if prev else None
    if not games and prev:  # no game yet this season: last season stands in for the last-game inputs too (findings 213, 291 (2))
        f["last_toi"] = f["toi_l3"] = prev.get("toi")
        f["pp_l1"] = f["pp_l3"] = prev.get("pptoi")
        if two_season and p2 and p2.get("gp") and prev.get("gp"):  # handoff 429: both seasons, GP-weighted
            both = lambda r: (prev[r] * prev["gp"] + p2[r] * p2["gp"]) / (prev["gp"] + p2["gp"]) \
                if prev.get(r) is not None and p2.get(r) is not None else prev.get(r)
            for r in TWO_SEASON_RATES:
                for w in ("l5", "l10", "l20", "std"):
                    f[f"{w}_{r}"] = both(r)
            f["last_toi"] = f["toi_l3"] = both("toi")
            f["pp_l1"] = f["pp_l3"] = both("pptoi")
        for c in ("pp_rank", "toi_rank", "pp1", "top_line", "pp_share"):
            if prev.get(c) is not None:
                f[f"r1_{c}"] = f[f"r3_{c}"] = prev[c]
        if prev.get("shtoi") is not None:
            f["sh_l1"] = f["sh_l5"] = f["sh_l10"] = f["sh_std"] = prev["shtoi"]
    w = min(gp / 20, 1)
    for r in ("fp", "toi", "pptoi", "shots", "blockedShots", "hits"):
        v = f.get(f"std_{r}")
        f[f"std_{r}_w"] = None if v is None else v * w
    for n in D_X:
        f[f"D_x_{n}"] = f["is_D"] * (f.get(n) or 0)
    for n in SQUARED:
        f[f"{n}2"] = None if f.get(n) is None else f[n] ** 2
    played = {g["game"] for g in games}
    for n in (3, 10):
        last = team_games[-n:]
        f[f"dressed{n}"] = sum(g in played for g in last) / len(last) if last else None
    return f


SHORT_OPENING_GAMES, SHORT_OPENING_TOI = 3, 0.5  # 1-3 games, the latest under half of last season's TOI (findings 171)


def short_opening(games, prev):
    """His games this season without the ones cut short, when he has 1-3 games and the latest was under half of last
    season's average TOI (left hurt in the opening week); None otherwise."""
    if not games or len(games) > SHORT_OPENING_GAMES or not prev or not prev.get("toi"):
        return None
    lo = SHORT_OPENING_TOI * prev["toi"]
    return [g for g in games if g["toi"] >= lo] if games[-1]["toi"] < lo else None


def dress_features(games, team, team_games, f, today):
    """Lineup-history inputs for the P(dresses) logistic, from this season's games on his current team since he joined.
    None when he hasn't played for the team yet (the old table and fallbacks apply)."""
    mine = [g for g in games if g["team"] == team]
    if not mine or mine[0]["game"] not in team_games:
        return None
    since = team_games[team_games.index(mine[0]["game"]):]
    played = {g["game"] for g in mine}
    spells, cur = [], 0
    for gid in since:
        if gid in played:
            if cur:
                spells.append(cur)
            cur = 0
        else:
            cur += 1
    os_ = min(cur, 5)
    last_toi = min(max(mine[-1]["toi"], 0), 30)
    out = {f"os{k}": float(os_ == k) for k in range(1, 6)}
    out.update(dressed3=f["dressed3"] or 0, dressed10=f["dressed10"] or 0, miss_rate=1 - len(played) / len(since),
               last_toi=last_toi, toi_drop=min(max(last_toi - (f.get("std_toi") or last_toi), -15), 10), low_toi=float(last_toi < 10),
               os0_x_d10=float(os_ == 0) * (f["dressed10"] or 0), os_pos_x_lasttoi=float(os_ > 0) * last_toi,
               days_since=min((today - date.fromisoformat(mine[-1]["date"])).days, 14), is_D=f["is_D"],
               long_spells=min(sum(x >= 3 for x in spells), 4), short_spells=min(sum(x <= 2 for x in spells), 6),
               new_team=float(len(since) < 5))
    return out


def _num(x):
    return float(WORDNUM.get(x.lower(), 0) or x)


def timeline_days(text):
    """Stated time out in days ('out 4-6 weeks', 'miss at least two weeks'), as research/injury/notes.py reads it."""
    best = None
    for m in TIMELINE.finditer(text):
        pre = text[max(0, m.start() - 60):m.start()].lower()
        if not re.search(r"miss|out|sidelined|recover|timeline|week-to-week|shelved|absen|keep him|expected|estimated|least|another|surgery"
                         r"|away|require", pre):
            continue
        if TL_SKIP_PRE.search(pre) and not re.search(r"(?:out|miss) for the first\s*$", pre):
            continue
        lo = _num(m.group(1))
        hi = _num(m.group(2)) if m.group(2) else lo
        unit = m.group(3).lower()
        if unit == "day" and hi > 60 or unit == "game" and hi > 40 or unit == "week" and hi > 30:
            continue
        v = (lo + hi) / 2 * {"day": 1, "week": 7, "month": 30, "game": 2.2}[unit]
        best = v if best is None else max(best, v)
    return best


def injury_note(note, today):
    """What ESPN's latest injury note says (findings section 58): {long, season, days_left}. Status words come from the
    headline (the longer comment often recaps old injuries); the stated timeline from both. Out for the season also from a
    sentence of the longer comment that names him, since the headline may say only "LTIR" (Shesterkin, findings 216).
    Long-absence words also from long-comment sentences that name him or no other injured player, and a stated return
    month ('until November') counts as a return date (findings 236)."""
    short, long_ = note.get("short") or "", note.get("long") or ""
    last = (note.get("name") or "").split()[-1:]
    sentences = re.split(r"(?<=[.!?])\s+", long_)
    own = " ".join(x for x in sentences if last and last[0].lower() in x.lower())
    mine = " ".join(x for x in sentences if last and (last[0].lower() in x.lower() or not re.search(r"[A-Z][\w'.-]+ \([a-z -]+\)", x)))
    days = timeline_days(short + " " + long_)
    nd = note_date(note.get("date"))
    gone = (today - nd).days if nd else 0
    left = None if days is None else days - gone
    u = until_days(short + " " + own, nd or today)
    if u is not None:
        left = u - gone if left is None else max(left, u - gone)
    season = bool(SEASON_OUT.search(short) or SEASON_OUT.search(own))
    long_abs = season or bool(LONG_ABSENCE.search(short)) or bool(LONG_OWN.search(mine)) or (left is not None and left >= 14)
    # why the note is long (handoff 657): "words" (season-level, surgery, indefinitely, ...), "ltir" when LTIR is the only
    # such word, "wtw" when week-to-week is the only one, "timeline" when only a stated 14+ days or "a few weeks"
    kinds = set()
    for m in [*LONG_ABSENCE.finditer(short), *LONG_OWN.finditer(mine)]:
        w = m.group(0).lower()
        kinds.add("wtw" if w == "week-to-week" else "ltir" if "injured reserve" in w or w == "ltir"
                  else "timeline" if w.endswith("weeks") else "unclear" if w.startswith("unclear") else "words")
    if left is not None and left >= 14:
        kinds.add("timeline")
    # "unclear when he'll return" is the only long reason: the Week reads the note as not long (hunt14/audit5, t_site_long3.py)
    k2 = kinds - {"unclear"}
    # LTIR wins over the other long words but surgery and the season, as the replay grouped it (hunt14/audit5, t_ltir_mix.py)
    surgery = bool(re.search(r"surgery|surgical|\boperation\b", short, re.I))
    why = None if not long_abs else "unclear" if not k2 and not season \
        else "words" if season or surgery else "ltir" if "ltir" in k2 \
        else "words" if "words" in k2 else "wtw" if "wtw" in k2 else "timeline"
    return {"long": long_abs, "season": season, "days_left": left, "long_why": why}


def note_words(note):
    """Illness and return words in ESPN's note (handoffs 676-677, hunt14/phrases/p10b_subject.py): (illness, return), each
    from the headline or his own sentences of the longer comment (naming him, no other "Name (injury)"). A match preceded by
    a negation or hedge ("not", "unclear", "hopes", "before", ...) doesn't count; a return match also needs his last name or
    "he" in the 70 characters before it, with no clause break."""
    short, long_ = note.get("short") or "", note.get("long") or ""
    last = (note.get("name") or "").split()[-1:]
    ln = last[0] if last else None
    long_ = long_.replace(short, "", 1).strip() if short else long_
    own = " ".join(x for x in re.split(r"(?<=[.!?])\s+", long_)
                   if ln and re.search(r"\b" + re.escape(ln) + r"\b", x) and not re.search(r"[A-Z][\w'.-]+ \([a-z -]+\)", x.replace(ln, "")))

    def hit(text, words, name=None):
        for m in words.finditer(text):
            pre = text[max(0, m.start() - 70):m.start()]
            if RETURN_NEG.search(pre[-50:]):
                continue
            if name and not re.search(r"(?:\b" + re.escape(name) + r"\b|\b[Hh]e\b)(?:'s)?(?: \([^)]*\))?[^.;,]{0,55}$", pre):
                continue
            return True
        return False
    ill = hit(short, ILLNESS_WORDS) or hit(own, ILLNESS_WORDS)
    ret = bool(ln) and not ill and (hit(short, RETURN_WORDS, ln) or hit(own, RETURN_WORDS, ln))
    return ill, ret


def note_date(text):
    """The ET calendar date of an ESPN note's timestamp (a note posted after 8 PM ET carries the next UTC date), a plain
    date as written, or None."""
    text = str(text or "")
    if len(text) <= 10:
        try:
            return date.fromisoformat(text)
        except ValueError:
            return None
    t = parse_utc(text)
    return t.astimezone(ET).date() if t else None


def until_days(text, day):
    """Days from day to the latest stated return month ('not expected back until November', 'until at least
    mid-December', 'before Christmas'), or None."""
    best = None
    for m in UNTIL.finditer(text):
        if m.group(0).lower() == "before christmas":
            d = date(day.year, 12, 25)
        else:
            mo = MONTHS[m.group(2).lower()]
            dom = {"early": 5, "mid": 15, "the middle of": 15, "late": 25, "the end of": 28}.get((m.group(1) or "").lower(), 1)
            d = date(day.year + (mo < day.month - 1), mo, dom)
            if (d - day).days > 200:  # 'until December' read in January is last December's stale note, not next year's
                d = d.replace(year=d.year - 1)
        v = (d - day).days
        best = v if best is None else max(best, v)
    return best


def parse_utc(text):
    """An ISO time ('2026-10-11T21:37Z', '...+00:00', or naive meaning UTC) as an aware datetime, or None."""
    try:
        t = datetime.fromisoformat(str(text or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def game_after(when, day, game_day, start):
    """A game on game_day (ET, ISO) came after a note at when (aware) whose ET date is day: a later date, or the same date
    with a start after the note (findings 241); with no start time known, the note came before ONE_GAME_SAME_DAY_HOUR ET."""
    if game_day > day:
        return True
    if game_day < day:
        return False
    st = parse_utc(start)
    return st > when if st else when.astimezone(ET).hour < ONE_GAME_SAME_DAY_HOUR


def suspension_caps(note, team_game_dates, n, starts=None):
    """Per-game dress caps for a suspended skater's next n team games (handoff 631), or None without a dated note. The
    team's played games after the listing count as served; a stated length N caps the games until N are served at 0 and
    the rest not at all, else game j since the listing takes SUSP_UNKNOWN_CAPS."""
    when = parse_utc((note or {}).get("date"))
    if when is None:
        return None
    m = SUSP_LEN.search(f"{note.get('short') or ''} {note.get('long') or ''}")
    k = (m.group(1) or m.group(2)).lower() if m else None
    length = (int(k) if k.isdigit() else NUM_WORDS[k]) if k else None
    day = when.astimezone(ET).date().isoformat()
    served = sum(game_after(when, day, d[:10], (starts or {}).get(d[:10])) for d in team_game_dates)
    return [(0.0 if served + i < length else 1.0) if length else SUSP_UNKNOWN_CAPS[min(served + i, len(SUSP_UNKNOWN_CAPS) - 1)]
            for i in range(n)]


def one_game_out_over(note, team_game_dates, starts=None):
    """A one-game OUT note ('won't play Thursday') once his team has played a game after the note's time (findings 236).
    team_game_dates: his team's played game dates (ET, ISO). starts: {date: that game's start, UTC ISO} where known
    (findings 241): a game on the note's own day counts when it started after the note; with no start time, when the note
    came before ONE_GAME_SAME_DAY_HOUR ET."""
    short = (note or {}).get("short") or ""
    if not ONE_GAME_OUT.search(short) or ONE_GAME_NOT.search(short):
        return False
    when = parse_utc(note.get("date"))
    if when is None:
        return False
    day = when.astimezone(ET).date().isoformat()
    after = sorted(d[:10] for d in team_game_dates if game_after(when, day, d[:10], (starts or {}).get(d[:10])))
    if not after:
        return False
    # ESPN listed him OUT again after that game (the bare 'out' that carried this note is dated later): a new absence,
    # not the one game (handoff 616)
    listed = parse_utc(note.get("listed"))
    if listed is not None:
        start = parse_utc((starts or {}).get(after[0]))
        if (listed > start) if start is not None else listed.astimezone(ET).date().isoformat() > after[0]:
            return False
    return True


def load_injury_notes():
    """{ESPN id (str): {date, short, long, name, status, seen}}: each player's last real ESPN note (findings 236)."""
    try:
        data = json.loads(INJURY_NOTES.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def write_injury_notes(stored, today):
    """Save the notes seen in the last INJURY_NOTES_DAYS days."""
    cutoff = (today - timedelta(days=INJURY_NOTES_DAYS)).isoformat()
    kept = {k: v for k, v in sorted(stored.items()) if isinstance(v, dict) and str(v.get("seen") or v.get("date") or "")[:10] >= cutoff}
    try:
        INJURY_NOTES.write_text(json.dumps(kept, indent=1, sort_keys=True) + "\n")
    except OSError as e:
        print(f"Injury notes not saved: {e!r}", file=sys.stderr)


def carry_injury_notes(notes, stored, status, played_since, today):
    """Swap a bare status word ('ir', 'out') for the player's last real note, and remember each real note (findings 236).

    notes: {ESPN id: today's feed note}, changed in place. stored: load_injury_notes(), changed in place.
    status: {ESPN id: his ESPN fantasy status now}. played_since(ESPN id, note time): he dressed for an NHL game after the
    note was posted. The stored note is used when it wasn't written under a day-to-day status, his status now is at least
    as severe (day-to-day < out, suspension < IR), and he hasn't played since. Returns the ESPN ids whose note was swapped.
    A note is stored with his fantasy status, or the feed's own when he isn't in the data (findings 241 (5)), and a note
    still in use is marked seen today, so a season-out note shown as a bare 'ir' isn't pruned after 60 days."""
    swapped = set()
    for aid, note in list(notes.items()):
        if not PLACEHOLDER_NOTE.match(note.get("short") or ""):
            stored[str(aid)] = {"date": note.get("date"), "short": note.get("short"), "long": note.get("long"),
                                "name": note.get("name"), "status": status.get(aid) or FEED_STATUS.get(note.get("status")),
                                "seen": today.isoformat()}
            continue
        old = stored.get(str(aid))
        if not old or old.get("status") == "DAY_TO_DAY":
            continue
        if STATUS_SEVERITY.get(status.get(aid), -1) < STATUS_SEVERITY.get(old.get("status"), 9):
            continue
        if played_since(aid, str(old.get("date") or "")):
            continue
        notes[aid] = {**note, **{k: old.get(k) for k in ("date", "short", "long")}, "name": note.get("name") or old.get("name"),
                      "listed": note.get("date")}  # the bare word's own time (handoff 616)
        old["seen"] = today.isoformat()
        swapped.add(aid)
    # ESPN's injury feed comes in two versions, one ~20 players short (Duchene, Mantha, Domi missing on every other run
    # Dec 1-4: 0.1-0.2 shown, then 0): a player ESPN still lists, his note in the feed within NOTE_MISSING_DAYS and not
    # played since, keeps that note (a day-to-day note goes stale too fast to carry, as above)
    for aid, st in status.items():
        old = stored.get(str(aid))
        if not st or aid in notes or not old or old.get("status") == "DAY_TO_DAY" \
                or str(old.get("seen") or "")[:10] < (today - timedelta(days=NOTE_MISSING_DAYS)).isoformat() \
                or played_since(aid, str(old.get("date") or "")):
            continue
        notes[aid] = {"athlete_id": aid, "name": old.get("name"), **{k: old.get(k) for k in ("date", "short", "long")}}
        swapped.add(aid)
    return swapped


def usually_back(status, missed, note):
    """Display line for the why panel: typical games still to miss (medians in findings section 58)."""
    if note and note["season"]:
        return {"season": True}
    if note and note["days_left"] is not None and note["days_left"] > 0:
        return {"days": round(note["days_left"])}
    if note and note["long"]:
        return {"games": "16"}
    return {"INJURY_RESERVE": {"games": "10"}, "OUT": {"games": "2" if missed else "4"},  # OUT and missed: median 2 left (671)
            "DAY_TO_DAY": {"games": "3" if missed else "0-1"}}.get(status)


def lineup_chain_share(k, p_out, h, n):
    """Expected share of the next n team games in the lineup, from out-streak k (0 = played the last one): from in,
    drops out with p_out; out k games, returns with the league curve h[k-1] (k capped at len(h))."""
    kmax = len(h)
    dist = [0.0] * (kmax + 1)
    dist[min(k, kmax)] = 1.0
    tot = 0.0
    for _ in range(n):
        new = [0.0] * (kmax + 1)
        new[0] = dist[0] * (1 - p_out) + sum(dist[j] * h[j - 1] for j in range(1, kmax + 1))
        new[1] = dist[0] * p_out
        for j in range(1, kmax):
            new[j + 1] += dist[j] * (1 - h[j - 1])
        new[kmax] += dist[kmax] * (1 - h[kmax - 1])
        dist = new
        tot += dist[0]
    return tot / max(n, 1)


def after_trip(venue, dates):
    """For each date: his team's first home game after WEEK_TRIP_MIN+ straight road games. venue: {date: home?} of the
    team's games played and scheduled (handoff 500)."""
    seq = sorted(venue.items())
    out = []
    for d in dates:
        road = 0
        for prev, home in reversed([x for x in seq if x[0] < d]):
            if home is not False:
                break
            road += 1
        out.append(venue.get(d) is True and road >= WEEK_TRIP_MIN)
    return out


def week_missing_regulars(prev, by_player, team_games, dfo_news, now_utc, now_team):
    """{(team, isD): expected players} for week_slack: last season's regulars with no game yet this season, on his current
    team (now_team), who are in recent Daily Faceoff news (handoff 510)."""
    floor = (now_utc - timedelta(days=WEEK_MISSING_NEWS_DAYS)).strftime("%Y-%m-%dT%H:%M")
    inj, mv = (dfo_news or {}).get("injuries") or {}, (dfo_news or {}).get("roster-moves") or {}
    out = {}
    for pid, pv in prev.items():
        team = now_team.get(pid)
        if not team or pv.get("season_label") or (pv.get("gp") or 0) < WEEK_MISSING_GP or by_player.get(pid) or pv.get("pos") == "G":
            continue
        ts = max((inj.get(str(pid)) or {}).get("ts", ""), (mv.get(str(pid)) or {}).get("ts", ""))
        tg = len(team_games.get(team, []))
        if ts < floor or tg < WEEK_MISSING_MIN_TG:
            continue
        isD = pv.get("pos") == "D"
        w = (pv.get("toi") or 0) / (20 if isD else 15) * WEEK_MISSING_A * WEEK_MISSING_K / (WEEK_MISSING_K + tg)
        out[(team, isD)] = out.get((team, isD), 0.0) + w
    return out


def lineup_floor(r, per_game):
    """Daily Faceoff's next-game floor (r["floor0"]) on the team's next game, after the lineup step moved it (handoff 720).
    Only when his first counted game is the team's next game, under that game's cap; the lineup sums are unchanged."""
    f, later = r.get("floor0"), r.get("later")
    if r.get("j0", 0) or not per_game:
        return per_game
    out = list(per_game)
    if f is not None and out[0] > 0.001:
        out[0] = min(max(out[0], f), r["caps"][0])
    if later:  # the later games' floors after tonight's news or a likely return (handoffs 854, 856, 857), under their caps
        out = out[:1] + [min(max(q, fl), c) if fl is not None and q > 0.001 else q for q, fl, c in zip(out[1:], later[1:], r["caps"][1:])]
    return out


def cut_next(p, cut, floor=None):
    """A lineup cut after week_slack (returning regular, newcomer): every game loses `cut`, but the team's next game keeps
    Daily Faceoff's floor when he has one, under his own chance before the cut (handoff 722)."""
    old = p["cr_dress_next"]
    nxt = max(0.0, old - cut)
    if floor is not None:
        nxt = max(nxt, min(old, floor))
    dress = max(0.0, p["cr_dress"] - cut)
    games = p["games_left"] * dress + (nxt - max(0.0, old - cut))
    p["cr_games"] = round(games, 2)
    p["cr"] = round(p["cr_fpg"] * p["cr_games"], 2)
    p["cr_dress"] = round(games / p["games_left"], 2) if p["games_left"] else round(dress, 2)
    p["cr_dress_next"] = round(nxt, 2)


def _avg_rank(vals):
    """Average-tie rank (1..n) of each value, divided by n."""
    order = sorted(range(len(vals)), key=lambda i: vals[i])
    out, i = [0.0] * len(vals), 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and vals[order[j + 1]] == vals[order[i]]:
            j += 1
        for k in range(i, j + 1):
            out[order[k]] = ((i + j) / 2 + 1) / len(vals)
        i = j + 1
    return out


def team_games_of(p, team_games):
    """His ESPN team's NHL games so far, or the league median when his team has none listed (a free agent)."""
    t = ESPN_TO_NHL.get(p["team"], p["team"])
    if t in team_games:
        return len(team_games[t])
    counts = sorted(len(v) for v in team_games.values())
    return counts[len(counts) // 2] if counts else 0


def adp_pull(players, team_games):
    """Early season: move each skater's Season toward ESPN's draft market (handoff 757). The factor multiplies cr_season
    and season_pts alike, so the share and its checks hold and a 0 stays 0."""
    pool = [p for p in players if p["pos"] != "G" and p.get("adp") is not None and p.get("cr_season") is not None]
    if len({p["adp"] for p in pool}) < ADP_MIN_DISTINCT:
        return
    q_adp, q_v = _avg_rank([-p["adp"] for p in pool]), _avg_rank([p["cr_season"] for p in pool])
    for p, qa, qv in zip(pool, q_adp, q_v):
        e = max(1 - team_games_of(p, team_games) / ADP_PULL_K, 0)
        f = math.exp(ADP_PULL_C * e * (qa - qv))
        if f == 1:
            continue
        why = p.setdefault("cr_why", {})
        p["cr_season"] = round(p["cr_season"] * f, 2)
        if why.get("season_pts") is not None:
            why["season_pts"] = round(why["season_pts"] * f, 2)
        why["adp_pull"], why["adp"] = round(f, 3), p["adp"]


def adp_pull_goalies(players, team_games):
    """Handoff 758: the same early-season pull within goalies, on the Season only. A Season of 0 stays 0 and out of the pool."""
    pool = [p for p in players if p["pos"] == "G" and p.get("cr_matched") and p.get("adp") is not None
            and (p.get("cr_season") or 0) > 0]
    if len({p["adp"] for p in pool}) < ADP_MIN_DISTINCT_G:
        return
    q_adp, q_v = _avg_rank([-p["adp"] for p in pool]), _avg_rank([p["cr_season"] for p in pool])
    for p, qa, qv in zip(pool, q_adp, q_v):
        f = math.exp(ADP_PULL_C_G * max(1 - team_games_of(p, team_games) / ADP_PULL_K, 0) * (qa - qv))
        if f != 1:
            p["cr_season"] = round(p["cr_season"] * f, 2)
            p.setdefault("cr_why", {}).update(adp_pull=round(f, 3), adp=p["adp"])


def adp_week_pull(players, team_games):
    """Handoff 759: in the first weeks each skater's Week pts/game moves toward the draft market, by its own factor."""
    pool = [p for p in players if p["pos"] != "G" and p.get("cr_matched") and p.get("adp") is not None
            and p.get("cr_fpg") is not None and (p.get("cr_why") or {}).get("season_pts") is not None]
    if len({p["adp"] for p in pool}) < ADP_MIN_DISTINCT:
        return
    q_adp, q = _avg_rank([-p["adp"] for p in pool]), _avg_rank([p["cr_fpg"] for p in pool])
    for p, qa, qf in zip(pool, q_adp, q):
        f = math.exp(ADP_WEEK_C * max(1 - team_games_of(p, team_games) / ADP_WEEK_K, 0) * (qa - qf))
        if f != 1:
            p["cr_fpg"] = round(p["cr_fpg"] * f, 2)
            p["cr"] = round(p["cr_fpg"] * (p.get("cr_games") or 0), 2)
            p["cr_why"]["adp_week"] = round(f, 3)


def tagged_later(p, per_game):
    """Handoff 936: an ESPN-tagged skater's games after his next one, TAGGED_LATER_LOGIT higher; 0 stays 0."""
    if p.get("pos") == "G" or p.get("injury") not in ("DAY_TO_DAY", "OUT", "INJURY_RESERVE") or len(per_game) < 2:
        return per_game
    return per_game[:1] + [q if q <= 0.001 else 1 / (1 + math.exp(-(logit(min(q, 0.999)) + TAGGED_LATER_LOGIT)))
                           for q in per_game[1:]]


def week_slack(rows, boost_x, boost_week, missing=None):
    """Open lineup spots per team game in the Week (handoff 489, findings 402): per NHL team, position group and remaining
    game date, LINEUP_SPOTS minus the summed per-game Week chances of its skaters with games this season (team = his
    latest). Skaters not on the site count with the boosted next-week share on each of those dates. Each listed skater's
    chance for that game moves by WEEK_SLACK[0] x min(s, 0) + WEEK_SLACK[1] x max(s, 0) on the logit, s = open spots / 3,
    under his caps; chances at or under 0.001 stay. One pass, from the chances before this step; then games, the week's
    average, the next game and the Week rating follow."""
    sums, counts, seen = {}, {}, set()
    for r in rows:
        if r["pid"] in seen:
            continue
        seen.add(r["pid"])
        counts[(r["team"], r["isD"])] = counts.get((r["team"], r["isD"]), 0) + 1
        # home after a road trip, and a long absence, first (handoff 500): the sums below use these chances
        for j, q in enumerate(r["per_game"]):
            if q <= 0.001:
                continue
            dz = 0.0
            if r.get("after_trip", ())[j:j + 1] == [True]:
                dz += WEEK_HOME_AFTER_TRIP[0] if r.get("missed", 0) >= 1 else WEEK_HOME_AFTER_TRIP[1] * (1 - q)
            if r.get("missed", 0) >= WEEK_OUT_LONG_GAMES:
                dz += WEEK_OUT_LONG * (j + r.get("j0", 0))
            if dz:
                r["per_game"][j] = min(1 / (1 + math.exp(-(logit(q) + dz))), r["caps"][j])
        for d, q in zip(r["dates"], r["per_game"]):
            sums[(r["team"], r["isD"], d)] = sums.get((r["team"], r["isD"], d), 0.0) + q
        # his team's games still ahead that don't count for him (a free agent's game tonight after the first puck, a
        # waiver player's before he clears, a dropped player's after today) still take a lineup spot (hunt14/puck)
        for d, q, c, trip, j in r.get("others", ()):
            dz = 0.0
            if q > 0.001 and trip:
                dz += WEEK_HOME_AFTER_TRIP[0] if r.get("missed", 0) >= 1 else WEEK_HOME_AFTER_TRIP[1] * (1 - q)
            if q > 0.001 and r.get("missed", 0) >= WEEK_OUT_LONG_GAMES:
                dz += WEEK_OUT_LONG * j
            q = min(1 / (1 + math.exp(-(logit(q) + dz))), c) if dz else q
            sums[(r["team"], r["isD"], d)] = sums.get((r["team"], r["isD"], d), 0.0) + q
    if boost_week:
        dates = {}
        for team, isD, d in sums:
            dates.setdefault((team, isD), set()).add(d)
        for pid, x in boost_x.items():
            key = (x["team"], x["isD"] == 1.0)
            if pid in seen or key not in dates:
                continue
            b = min(max(season_boost.predict(boost_week, x), BOOST_WEEK_CLIP[0]), BOOST_WEEK_CLIP[1])
            counts[key] = counts.get(key, 0) + 1
            for d in dates[key]:
                sums[key + (d,)] += b
    for key in list(sums):  # regulars due back soon (handoff 510): in the sums, not the counts
        sums[key] += (missing or {}).get(key[:2], 0.0)
    for r in rows:
        p = r["p"]
        if not r["dates"]:  # no game of his own left (a free agent after the first puck): in the sums only
            continue
        if not (len(r["per_game"]) == len(r["dates"]) == len(r["caps"])):  # handoff 957: never divide by an empty week
            print(f"week_slack: {p.get('name')} dates {r['dates']} per_game {r['per_game']} caps {r['caps']} j0 {r.get('j0')}",
                  file=sys.stderr)
            if not r["per_game"] or not r["caps"]:
                continue
        # handoffs 355 and 356, not in the sums above
        reg = (HEALTHY_REG_LOGIT if r.get("regular") else FIGHT_LOGIT if r.get("fought") else 0.0) \
            + ST_ROLE_LOGIT.get(r.get("st_role"), 0.0) + PP_SCRATCH_LOGIT * bool(r.get("pp_scratch")) \
            + DEPTH_RANK_LOGIT.get(r.get("toi_rank"), 0.0) \
            + NO_STATUS_OUT_LOGIT * bool(r.get("no_status_out")) + LOW_SCORER_LOGIT * bool(r.get("low_scorer"))  # 358-360, 623, 362
        # handoff 624: his team's next game only
        regs = [reg + (DTD_NEXT_LOGIT if j + r.get("j0", 0) == 0 and r.get("dtd_next") else 0.0)
                + (BEFORE_RETURN_LOGIT if j < len(r.get("before_return") or ()) and r["before_return"][j] else 0.0)  # handoff 670
                + RETURN_LOGIT * bool(r.get("return_words"))  # handoff 677
                for j in range(len(r["per_game"]))]
        # fewer players than spots means missing game logs, not open spots: leave that group's slack alone
        if counts[(r["team"], r["isD"])] < LINEUP_SPOTS[r["isD"]]:
            if any(regs):
                r["per_game"] = [q if q <= 0.001 else min(1 / (1 + math.exp(-(logit(q) + z))), c) for q, z, c in zip(r["per_game"], regs, r["caps"])]
            r["per_game"] = tagged_later(p, lineup_floor(r, r["per_game"]))
            if r["per_game"] != r.get("before", r["per_game"]):  # ... but keep the trip and absence shifts
                p["cr_games"] = round(sum(r["per_game"]), 2)
                p["cr"] = round(p["cr_fpg"] * p["cr_games"], 2)
                p["cr_dress"] = round(sum(r["per_game"]) / len(r["per_game"]), 2)
                p["cr_dress_next"] = round(r["per_game"][0], 2)
            continue
        slack = [(LINEUP_SPOTS[r["isD"]] - sums[(r["team"], r["isD"], d)]) / 3 for d in r["dates"]]
        per_game = [q if q <= 0.001 else min(1 / (1 + math.exp(-(logit(q) + WEEK_SLACK[0] * min(s, 0) + WEEK_SLACK[1] * max(s, 0) + z))), c)
                    for q, s, z, c in zip(r["per_game"], slack, regs, r["caps"])]
        per_game = tagged_later(p, lineup_floor(r, per_game))
        games = sum(per_game)
        p["cr_why"]["week_slack"] = round(3 * slack[0], 1)
        p["cr_games"] = round(games, 2)
        p["cr"] = round(p["cr_fpg"] * p["cr_games"], 2)
        p["cr_dress"] = round(games / len(per_game), 2)
        p["cr_dress_next"] = round(per_game[0], 2)


def lineup_slack(lineup, boost_x, boost_dress, model, missing=None):
    """Open lineup spots (findings 370, handoff 350): per NHL team and position group, LINEUP_SPOTS minus the summed Season
    dress shares of its skaters with games this season (team = his latest). Skaters not on the site count with the boosted
    model's share (within 0.015 of the final one on average). Each listed skater's logit then moves by
    a x max(slack, 0)/3 x (1 - p) + b x min(slack, 0)/3 x (1 - p): depth players gain when regulars are out, lose when the
    lineup is full. One pass, from the shares before this step; Season, Proj GP and the Season range follow."""
    sums, counts, seen = {}, {}, set()
    def add(key, share):
        sums[key] = sums.get(key, 0.0) + share
        counts[key] = counts.get(key, 0) + 1
    for e in lineup:
        if e["pid"] in seen:
            continue
        seen.add(e["pid"])
        add((e["team"], e["isD"]), e["share"])
    if boost_dress:
        for pid, x in boost_x.items():
            if pid not in seen:
                add((x["team"], x["isD"] == 1.0), min(max(season_boost.predict(boost_dress, x), 0.0), 1.0))
    for e in lineup:
        if not e["pts"]:
            continue
        back = (missing or {}).get(e["team"], 0.0)  # regulars yet to play this season (handoff 509)
        # fewer players than spots means missing game logs, not open spots: leave that group's slack alone
        slack = None if counts[(e["team"], e["isD"])] < LINEUP_SPOTS[e["isD"]] else LINEUP_SPOTS[e["isD"]] - sums[(e["team"], e["isD"])]
        # a skater Daily Faceoff reports sent down since his last game doesn't fill his team's open spots (handoff 420)
        if slack is not None and slack > 0 and "sent down" in (e["p"]["cr_why"].get("season_news") or ()):
            slack = None
        if slack is None and not back and not e.get("rookie_pick"):
            continue
        q = min(max(e["share"], 0.001), 0.999)
        z = math.log(q / (1 - q)) + back + ROOKIE_PICK_SEASON_LOGIT * bool(e.get("rookie_pick"))  # handoff 632
        if slack is not None:
            z += (LINEUP_SLACK[0] * max(slack, 0) + LINEUP_SLACK[1] * min(slack, 0)) / 3 * (1 - q)
        share = 1 / (1 + math.exp(-z))
        p, why = e["p"], e["p"]["cr_why"]
        if back:  # what the regulars yet to play cost his share, for the page (handoff 604)
            why["missing_regs_pp"] = round(share - 1 / (1 + math.exp(-(z - back))), 3)
        season = share * e["pts"]
        p["cr_season"] = round(season, 2)
        p["proj_gp"] = round(e["gp"] + share * e["left"])
        if slack is not None:
            why["lineup_slack"] = round(slack, 1)
        if back:
            why["missing_regs"] = round(back, 2)
        rng, _ = model.season_range(season, *e["range"])
        if rng:
            why["season_range"] = rng


def news_season_logit(news, nhl_id, last_game, out_games, gp_now, now_utc):
    """Season dress logit shift from Daily Faceoff news (findings 360 (1)) and its labels for the why panel. An item counts
    as since his last game when posted after 03:00 UTC on that game's date, as in the research's fit."""
    if not news or not nhl_id:
        return 0.0, []
    since = f"{last_game[:10]}T03:00" if last_game else ""
    inj, mv = (news.get("injuries") or {}).get(str(nhl_id)), (news.get("roster-moves") or {}).get(str(nhl_id))
    z, why = 0.0, []
    down = bool(mv and mv.get("down") and mv["ts"] > since and out_games >= 1)
    if down:
        z += NEWS_SENT_DOWN[0] + NEWS_SENT_DOWN[1] * math.log1p(out_games)
        why.append("sent down")
        if mv.get("cond"):
            z += NEWS_CONDITIONING_SEASON
            why.append("conditioning loan")
    elif mv and mv.get("up") and out_games == 0 \
            and mv["ts"] >= (now_utc - timedelta(days=NEWS_RECALL_DAYS)).strftime("%Y-%m-%dT%H:%M"):
        z += NEWS_CALLED_UP[0] + NEWS_CALLED_UP[1] * min(gp_now, 40) / 40
        why.append("called up")
    if inj and inj["ts"] > since:
        # the latest item since his last game, or any item since then with that wording (findings 371)
        flag = lambda k: inj.get(k) or inj.get(f"{k}_ts", "") > since
        if flag("season"):
            z += NEWS_SEASON_OUT
            why.append("season-ending")
        elif flag("indefinite"):
            z += NEWS_INDEFINITE
            why.append("indefinite")
        if inj.get("surgery"):
            z += NEWS_SURGERY
            why.append("surgery")
    return z, why


def season_drift(rows, model):
    """Handoff 405 (idea 1118, findings 400; hunt13/season/s26.py, drift.py): a league-wide shift in forward or defenseman
    scoring this season. Over skaters with DRIFT_MIN_GP+ games: e_std = season-to-date FP/G - Season FP/G (weight GP) and
    e_l10 = last-10 FP/G - Season FP/G (weight min(GP, 10)); for F and D, gap = the group's weighted mean minus everyone's,
    drift = (gap_std + gap_l10) / 2. Every skater in the group gets Season FP/G max(fp + DRIFT_W x drift, 0.05) before his
    share; Week untouched. rows: [{p, D, pts, share, fp, range, lineup}]."""
    sums = {}
    for r in rows:
        n = len(r["fp"])
        if n < DRIFT_MIN_GP:
            continue
        e_std, e_l10 = sum(r["fp"]) / n - r["pts"], sum(r["fp"][-10:]) / 10 - r["pts"]
        for key in (r["D"], "all"):
            t = sums.setdefault(key, [0.0, 0.0, 0.0, 0.0])
            t[0] += e_std * n; t[1] += n; t[2] += e_l10 * 10; t[3] += 10
    if "all" not in sums:
        return
    mean = lambda t, i: t[i] / t[i + 1] if t[i + 1] else 0.0
    drift = {g: (mean(sums[g], 0) - mean(sums["all"], 0) + mean(sums[g], 2) - mean(sums["all"], 2)) / 2 if g in sums else 0.0
             for g in (False, True)}
    for r in rows:
        if not drift[r["D"]]:
            continue
        p, why = r["p"], r["p"]["cr_why"]
        pts = max(r["pts"] + DRIFT_W * drift[r["D"]], 0.05)
        season = r["share"] * pts
        p["cr_season"] = round(season, 2)
        why["season_pts"] = round(pts, 2)
        why["drift"] = round(DRIFT_W * drift[r["D"]], 3)
        if r["lineup"]:
            r["lineup"]["pts"] = pts
        rng, _ = model.season_range(season, *r["range"])
        if rng:
            why["season_range"] = rng


def week_news_logit(news, nhl_id, last_game, sat_last, espn_status, game_dates, last_start=None):
    """Per-game Week dress logit shifts from Daily Faceoff items since his last game (posted after 03:00 UTC on its date, as
    in the research), whether he is practising (his OUT / IR cap becomes day-to-day's), and labels for the why panel.
    Out now (handoff 406): practising, skating, could-return, return / day-to-day / week-to-week, long wording and a stated
    timeline running 7+ days past the game, or already run out (428). Sent down by his latest roster move (407). Dressed last game, no ESPN status,
    and news since says he is out or day-to-day (408). "Since" = after that game's puck drop (last_start, UTC ISO), or 23:00
    UTC on its date when the schedule doesn't give it (handoff 438: a morning game-time decision before a game he played
    no longer counts)."""
    items = ((news or {}).get("recent") or {}).get(str(nhl_id)) if nhl_id and last_game else None
    since = (last_start or "").rstrip("Z")[:19] or (f"{last_game[:10]}T23:00" if last_game else "")
    items = [r for r in items or () if r["ts"] > since]
    inj = [r for r in items if r["cat"] == "inj"]
    moves = [r for r in items if r["cat"] == "move"]
    shifts, why, practising = [0.0] * len(game_dates), [], False
    any_f = lambda k: any(k in r["f"] for r in inj)
    z = 0.0
    if sat_last and inj:
        practising = any_f("full") or any_f("limited")
        if practising:
            z += WEEK_NEWS["practice"]; why.append("practising")
        elif any_f("skate"):
            z += WEEK_NEWS["skate"]; why.append("skating")
        if any_f("gtd"):
            z += WEEK_NEWS["gtd"]; why.append("could return")
        if "ret" in inj[-1]["f"]:
            z += WEEK_NEWS["ret"]; why.append("set to return")
        if any_f("dtd"):
            z += WEEK_NEWS["dtd"]; why.append("day-to-day")
        if any_f("wtw"):
            z += WEEK_NEWS["wtw"]; why.append("week-to-week")
        if any_f("season") or any_f("indefinite") or any_f("ltir") or any_f("mtm"):
            z += WEEK_NEWS["long"]; why.append("long absence")
        tl = [r["tl"] for r in inj if r.get("tl") is not None]
        if tl:
            first = date.fromisoformat(inj[0]["ts"][:10])
            for k, d in enumerate(game_dates):  # timeline left at the game: 7+ days, or run out (handoff 428)
                rem = max(tl) - (date.fromisoformat(d) - first).days
                shifts[k] += WEEK_NEWS["timeline"] if rem > WEEK_NEWS_TIMELINE_DAYS else WEEK_NEWS["timeline_up"] if rem <= 0 else 0.0
            if any(x < 0 for x in shifts):
                why.append("timeline")
            if any(x > 0 for x in shifts):
                why.append("timeline up")
    down = 0.0
    if moves and "down" in moves[-1]["f"] and "up" not in moves[-1]["f"]:
        down = WEEK_NEWS["down_out" if sat_last else "down_in"]; why.append("sent down")
    elif not sat_last and not espn_status and inj:
        if any_f("out"):
            z += WEEK_NEWS["hurt_out"]; why.append("hurt since")
        elif any_f("dtd"):
            z += WEEK_NEWS["hurt_dtd"]; why.append("day-to-day since")
    return [x + z for x in shifts], down, practising, why


def season_dress_features(games, team, team_games, f, dress_f, prev, fpg, markov, played=None):
    """Inputs for the rest-of-season P(dresses) logistic: next week's lineup features plus last season's games, ice time,
    games left, and a lineup chain (drop-out rate since joining the team, league return curve by games missed).
    played: the team's games so far when team_games is cut short (a traded player yet to play for his new team)."""
    mine = {g["game"] for g in games if g["team"] == team}
    since = team_games[team_games.index(next(g["game"] for g in games if g["team"] == team)):]
    seq = [gid in mine for gid in since]
    n_in = sum(1 for a in seq[:-1] if a)
    n_drop = sum(1 for a, b in zip(seq, seq[1:]) if a and not b)
    k = 0
    for x in reversed(seq):
        if x:
            break
        k += 1
    pos = "D" if f["is_D"] else "F"
    prior = markov["prior_games"]
    p_out = (n_drop + prior * markov["p_out_mean"][pos]) / (n_in + prior)
    left = max(SEASON_GAMES - (len(team_games) if played is None else played), 0)
    share = lineup_chain_share(k, p_out, markov["return_curve"][pos], max(left, 1))
    share = min(max(share, 0.01), 0.99)
    x = dict(dress_f)
    x.update(prev_dress_rate=min((prev or {}).get("gp", 0) / 82, 1.0), no_prev=0.0 if prev else 1.0,
             std_toi=f.get("std_toi") or 0, l5_toi=f.get("l5_toi") or 0, std_pptoi=f.get("std_pptoi") or 0, fpg=fpg,
             gp_now=len(games), games_left=left, os_long=float(k >= 6), os_raw=min(k, 40), os_k=k, mk_logit=math.log(share / (1 - share)), mk_p_out=p_out)
    return x


def ux_features(f, pos, mu):
    """Usage x efficiency inputs (research/correlation/findings.md section 4): per-minute scoring rates from this season
    plus half of last season, shrunk to the position mean over 300 minutes (60 PP minutes), times last-5 ice time.
    Same arithmetic as model/train.py ux_features."""
    names = ["sx_ux", "sx_ev", "sx_pp", "sx_fp", "sx_shots", "sx_hits", "sx_blockedShots", "sx_ixg"]
    if mu is None or f.get("std_toi") is None or f.get("l5_toi") is None:
        return dict.fromkeys(names)
    m = mu[pos]
    gp_s, gp_p = f["std_gp"], (f.get("prev_gp") or 0) * UX_PREV_W
    def tot(c):
        return (f.get(f"std_{c}") or 0) * gp_s + (f.get(f"prev_{c}") or 0) * gp_p
    toi, pp = tot("toi"), tot("pptoi")
    r = {c: (tot(c) + UX_PRIOR_MIN * m[c]) / (toi + UX_PRIOR_MIN) for c in list(UX_STATS) + ["ixg", "fp"]}
    r_ev = (tot("points") - tot("ppPoints") + UX_PRIOR_MIN * m["evpts"]) / (toi - pp + UX_PRIOR_MIN)
    r_pp = (tot("ppPoints") + UX_PRIOR_PP_MIN * m["pp"]) / (pp + UX_PRIOR_PP_MIN)
    t5, p5 = f["l5_toi"], f.get("l5_pptoi") or 0
    out = {"sx_ux": sum(w * r[c] for c, w in UX_STATS.items()) * t5 + 0.5 * r_pp * p5,
           "sx_ev": r_ev * max(t5 - p5, 0), "sx_pp": r_pp * p5, "sx_fp": r["fp"] * t5}
    for c in ("shots", "hits", "blockedShots", "ixg"):
        out[f"sx_{c}"] = r[c] * t5
    return out


def context_gaps(f):
    """The last-game vs last-10 gaps the lineup context scales (findings 320 (1)); None when a factor is missing."""
    def prod(a, b, c):
        v = [f.get(a), f.get(b), f.get(c)]
        return None if None in v else (v[0] if a == "missed_last" else min(v[0], 3)) * (v[1] - v[2])
    return {"ml_gap": prod("missed_last", "l10_toi", "last_toi"), "ml_ppgap": prod("missed_last", "l10_pptoi", "pp_l1"),
            "oa_gap": prod("out_above_toi", "last_toi", "l10_toi"), "oap_gap": prod("out_above_pp", "pp_l1", "l10_pptoi")}


def week_extras(f):
    """The Week rating's finishing-luck, last-game role, age and return-from-absence inputs (findings 320 (4), (5); same as
    model/train.py week_extras): goals below / above individual xG per game (this season x min(GP/20, 1), and last
    season), the shortfall x shots, the last-game ice-time jump either way, a top-line / PP1 spot in the last game he
    rarely had before (None when a factor is missing: the ridge fills it with its training mean); max(0, 24 - age),
    max(0, age - 29); and missed the team's last game, his missed run, back after a miss, each also x FP/G (0 if missing)."""
    g = lambda k: f.get(k)
    sub = lambda a, b: None if g(a) is None or g(b) is None else g(a) - g(b)
    pos = lambda v: None if v is None else max(v, 0.0)
    neg = lambda v: None if v is None else max(-v, 0.0)
    gw = min((g("std_gp") or 0) / 20, 1)
    lk, lkp = sub("std_goals", "std_ixg"), sub("prev_goals", "prev_ixg")
    out = {"luck_neg": None if lk is None else neg(lk) * gw, "luck_pos": None if lk is None else pos(lk) * gw,
           "luck_negp": neg(lkp), "luck_posp": pos(lkp)}
    out["luck_sh"] = None if out["luck_neg"] is None or g("std_shots") is None else out["luck_neg"] * g("std_shots")
    out["j1_up"], out["j1_dn"] = pos(sub("last_toi", "l10_toi")), neg(sub("last_toi", "l10_toi"))
    new = lambda a, b: None if g(a) is None or g(b) is None else g(a) * (1 - g(b))
    out["new_top"], out["new_pp1"] = new("r1_top_line", "std_top_line"), new("r1_pp1", "std_pp1")
    age = 27.0 if g("age_m") is None else g("age_m")  # age bends (findings 320 (5)): unknown reads 27, no bend
    out["ag_y"], out["ag_o"] = max(0.0, 24 - age), max(0.0, age - 29)
    ml, orun, bk = g("missed_last") or 0.0, min(g("out_run") or 0.0, 10), g("back_last") or 0.0
    fp, sx = g("std_fp") or 0.0, g("sx_fp") or 0.0
    out |= {"r_ml": ml, "r_orun": orun, "r_ml_fp": ml * fp, "r_ml_sx": ml * sx, "r_orun_fp": orun * fp, "r_back": bk,
            "r_back_fp": bk * fp}
    return out


def forecast_features(f, sk, toi_boost=None, season=False):
    """Ridge inputs built on the others (same arithmetic as model/train.py): next week's TOI and PP TOI forecast, the
    usage x efficiency inputs with the forecasts in place of last-5 ice time (findings 310 (1)), and the products of the
    12 strongest inputs, each missing factor filled with its training mean (findings 310 (2)). The Week's forecast ridges
    have wider inputs (handoff 669); season=True uses the Season ridge's narrower ones. toi_boost (the Season rating only,
    handoff 668): {"toi": model, "pptoi": model}, boosted trees (model/train_toi_boost.py) that read f plus the inputs
    above built on the narrower linear forecasts (no hinges or products) and his team's games this week
    (f["team_games"]); their forecasts then replace the linear ones in the fc_ inputs."""
    out = week_extras(f)
    fc = ((sk.get("season") or {}).get("toi_forecast") if season else None) or sk.get("toi_forecast")
    if fc:
        x = dict(f, gpw=min((f.get("std_gp") or 0) / 20, 1)) | context_gaps(f)
        if any(k.endswith("_sq") for m in fc.values() for k in m["inputs"]):  # the wider ridges (handoff 669)
            x |= {f"{c}_sq": None if f.get(c) is None else f[c] ** 2 for c in FC_WIDE_SQ}
            x |= {f"D_{c}": (f.get("is_D") or 0.0) * (f.get(c) or 0.0) for c in FC_WIDE_D}
            x["age_m"] = 27.0 if f.get("age_m") is None else f["age_m"]
            x["prev_gp"] = None if f.get("no_prev") else f.get("prev_gp")  # no last season: the training mean, as trained
        val = {tgt: m["intercept"] + sum(c * (m["fill"][k] if x.get(k) is None else x[k]) for k, c in zip(m["inputs"], m["coef"]))
               for tgt, m in fc.items()}
        out |= fc_inputs(f, val, sk)
        if toi_boost:
            xb = {**f, **out}
            out |= fc_inputs(f, {"y_toi": season_boost.predict(toi_boost["toi"], xb),
                                 "y_pptoi": season_boost.predict(toi_boost["pptoi"], xb)}, sk)
    for c, knots in (sk.get("hinges") or {}).items():  # Week rating's bend points (findings 320 (2)); missing x: filled
        v = out.get(c, f.get(c))
        for i, q in enumerate(knots):
            out[f"h_{c}_{i}"] = None if v is None else max(v - q, 0.0)
    pairs = sk.get("pairs")
    if pairs:
        fill = pairs["fill"]
        v = {k: fill[k] if f.get(k) is None else f[k] for k in pairs["inputs"]}
        for i, a in enumerate(pairs["inputs"]):
            for b in pairs["inputs"][i + 1:]:
                out[f"{a}*{b}"] = v[a] * v[b]
    return out


FC_WIDE_SQ = ["std_toi", "l5_toi", "l10_toi", "last_toi", "std_pptoi", "l5_pptoi", "pp_l1"]  # model/train.py (handoff 669)
FC_WIDE_D = ["std_toi", "l5_toi", "l10_toi", "last_toi"]


def fc_inputs(f, val, sk):
    """The ice-time forecasts val and the usage x efficiency inputs with them in place of last-5 ice time and PP time."""
    u = ux_features(dict(f, l5_toi=val["y_toi"], l5_pptoi=max(val["y_pptoi"], 0.0)), "D" if f.get("is_D") else "F", sk.get("ux_means"))
    return {f"fc_{k}": v for k, v in u.items()} | {"fc_toi": val["y_toi"], "fc_pptoi": val["y_pptoi"]}


IPP_K, IPP_EV_MIN, IPP_PP_MIN = 20.0, 300.0, 60.0  # shrinkage of IPP and on-ice xGF per minute (findings 320 (3))
RATE_WIN = ["l5", "l10", "l20", "std", "prev", "p2"]


def season_features(f, m):
    """The Season rating's decomposed inputs (same arithmetic as model/train.py decomposed): per-minute rate forecasts
    alone and x the TOI forecast; IPP x on-ice xGF per minute x forecast EV and PP minutes; a short-handed TOI forecast
    and blocks / hits x forecast PK and EV minutes. f carries the forecasts (fc_toi, fc_pptoi)."""
    num = lambda k: f.get(k) or 0.0
    lin = lambda mm, x: mm["intercept"] + sum(c * (mm["fill"][k] if x.get(k) is None else x[k]) for k, c in zip(mm["inputs"], mm["coef"]))
    flags = {"no_prev": f.get("no_prev"), "is_D": f.get("is_D"), "gpw": min(num("std_gp") / 20, 1), "no_p2": f.get("no_p2")}
    out = {}
    for c, mm in m["rates"].items():
        x = dict(flags)
        for w in RATE_WIN:
            v, t = f.get(f"{w}_{c}"), f.get(f"{w}_toi")
            k = f"{w}_{c}_pm"
            x[k] = None if v is None or t is None or t <= 3 else min(max(v / t, mm["lo"][k]), mm["hi"][k])
        r = lin(mm, x)
        out[f"rf_{c}"], out[f"rr_{c}"] = r * f["fc_toi"], r
    has_c, has_p = f.get("c_a_ogf") is not None, f.get("pv_a_ogf") is not None
    t = lambda c: (num(f"c_{c}") if has_c else 0.0) + 0.5 * (num(f"pv_{c}") if has_p else 0.0)
    mu = m["ipp_mu"]["D" if f.get("is_D") else "F"]
    ipp_ev = (t("points") - t("ppPoints") + IPP_K * mu["ipp_ev"]) / (t("a_ogf") - t("pp_ogf") + IPP_K)
    ipp_pp = (t("ppPoints") + IPP_K * mu["ipp_pp"]) / (t("pp_ogf") + IPP_K)
    xev = (t("a_oxgf") - t("pp_oxgf") + IPP_EV_MIN * mu["xev"]) / (t("toi") - t("pptoi") + IPP_EV_MIN)
    xpp = (t("pp_oxgf") + IPP_PP_MIN * mu["xpp"]) / (t("pptoi") + IPP_PP_MIN)
    pp = max(f["fc_pptoi"], 0.0)
    out |= {"ipp_ev": ipp_ev, "ipp_pp": ipp_pp, "xev": xev, "xpp": xpp,
            "xpts_ev": ipp_ev * xev * max(f["fc_toi"] - pp, 0.0), "xpts_pp": ipp_pp * xpp * pp}
    out["xpts"] = out["xpts_ev"] + out["xpts_pp"]
    sh = max(lin(m["sh_forecast"], dict(f, gpw=flags["gpw"])), 0.0)
    ev = max(f["fc_toi"] - pp - sh, 0.0)
    tot = num("std_toi") * num("std_gp") + num("prev_toi") * num("prev_gp") * 0.5
    rate = lambda c, prior: (num(f"std_{c}") * num("std_gp") + num(f"prev_{c}") * num("prev_gp") * 0.5 + 300 * prior) / (tot + 300)
    blk, hit = rate("blockedShots", 0.06), rate("hits", 0.08)
    out |= {"fc_sh": sh, "fc_ev": ev, "blk_x_sh": blk * sh, "blk_x_ev": blk * ev, "hit_x_ev": hit * ev}
    return out


def strict_rotation(seq, cands, n=ROTATION_STARTS):
    """The team's last n+ starts strictly alternate between two goalies who are both still here (A, B, A, B, ...):
    coaches running such a rotation keep it going (findings 227)."""
    last = seq[-n:]
    return len(last) == n and len(set(last)) == 2 and set(last) <= set(cands) and all(a != b for a, b in zip(last, last[1:]))


def repeating_pattern(seq, cands):
    """(period, the pattern keeps the last starter in) when the last starts repeat a period-3 or period-4 pattern
    between two goalies who are both still here over 2+ full cycles (A A B A A B, A A B B A A B B), not a strict A/B
    rotation; the longest repeat wins. None otherwise (findings 243)."""
    best = None
    for per in (3, 4):
        n = 0
        while n < len(seq) - per and seq[-1 - n] == seq[-1 - n - per]:
            n += 1
        tail = seq[-(n + per):]
        if n + per >= 2 * per and len(set(tail)) == 2 and set(tail) <= set(cands) \
                and not all(a != b for a, b in zip(tail, tail[1:])) and (best is None or n + per > best[2]):
            best = (per, seq[-per] == seq[-1], n + per)
    return best[:2] if best else None


def back_from_spell(seq, gid):
    """His latest gap of BACK_SPELL_GAMES+ team games without a start: (team games since his first start back, his share
    of the 20 starts before the gap), or None (handoff 711)."""
    idx = [i for i, x in enumerate(seq) if x == gid]
    for i in range(len(idx) - 1, 0, -1):
        if idx[i] - idx[i - 1] - 1 >= BACK_SPELL_GAMES:
            win = seq[max(0, idx[i - 1] - 19):idx[i - 1] + 1]
            return len(seq) - 1 - idx[i], win.count(gid) / len(win)
    return None


def goalie_starts(model, team, goalies, starts_by_team, prev_starts, game_dates, today, confirmed=None, today_p=None, season_share=None,
                  injury=None, last_start=None, movers=(), relief=(), season_out=(), by_date=None, save_pcts=None, pulled=(), road=(),
                  opp=None, nonwins=None, start_wins=None, likely_dfo=None, ages=None, team_left=0, dfo_inj=None, off_movers=(), inj_lift=None, g_news=None,
                  dfo_pick=None):
    """Expected starts in the rest of this week for each goalie on the team.

    starts_by_team: this season's starter per team game, oldest first, as (date, goalie id).
    confirmed: {date: goalie id} of Daily Faceoff confirmed starters; those games count as 1 for him, 0 for the others.
    today_p: if given, filled with each goalie's chance of starting today's game.
    season_share: if given, filled with each goalie's long-run share of team starts (this season's starts
    blended with last season's split over SEASON_SHARE_K games), for the Season rating.
    injury: {goalie id: ESPN injury factor}; scales his chance before each game is split among the team's goalies,
    so an injured starter's games go to his partner (findings section 48).
    dfo_inj: {goalie id: (next game, later games)} caps on that factor from Daily Faceoff injury news (handoff 679).
    inj_lift: {goalie id: (next game, second, ...)} factors in place of ESPN's, the last one repeating (handoffs 869, 883).
    g_news: {"callup": recalled goalie id, "down": a goalie sent down, "floors": {goalie id: floors}} (handoffs 878, 884, 894).
    last_start: (goalie id, (shift next game, shift game after next, ...)) for whoever started the team's last game:
    his start logit drops after a bad start or a loss and rises after a win (findings 131-133); after he left without
    a decision it stays down for every game in the window, until a Daily Faceoff confirmation names him (findings 164).
    movers: goalies who started for another NHL team this season; with 1-3 starts for this team their logit rises,
    and their season_share counts only this team's games since their first start for it.
    relief: goalies who came on in relief in the team's last game; their start logit rises (findings 170).
    season_out: goalies ESPN says are out for the season: no season_share, and theirs goes to the others (findings 216, 234).
    by_date: if given, filled with {goalie id: {date: chance he starts}} for each game from today on (findings 236).
    pulled: goalies pulled from their latest start; their season_share drops PULLED_SEASON unless the no-decision cut
    already applies (findings 330 (3)).
    road: dates of the team's road games this week (findings 257).
    opp: {date: opponent strength} (opponent_strength); nonwins: {goalie id: straight starts without a win}. With nonwins
    given, the no. 1's logit moves by opponent, form and days of rest (findings 262-263).
    start_wins: whether each start in starts_by_team[team] was a win; with it the no. 1's next game moves after a split
    back-to-back and after a backup's last result (findings 264-267).
    off_movers: goalies with starts last season whose last team then wasn't this one (handoff 731).
    dfo_pick: (goalie id, odds multiplier[, 8 h+ before the puck]) for Daily Faceoff's unconfirmed projected starter in
    today's game (handoffs 849, 925)."""
    confirmed, injury = confirmed or {}, injury or {}
    hist = starts_by_team.get(team, [])
    seq = [gid for _, gid in hist]
    last_date = hist[-1][0] if hist else None
    # the roster, not the recent starters: a goalie traded or waived away kept ~40% of his old team's next start
    # (findings 160); recent starters only stand in when the roster is missing
    cands = (set(goalies) if goalies else set(seq[-20:]) | set(relief)) | set(confirmed.values())
    if not cands:
        return {}
    # early season: pull each share toward his share of the team's starts last season, fading out by the team's
    # 10th game, so one opening-night start doesn't read as a 100/0 split (findings section 41)
    k = EARLY_SHARE_K * max(0.0, 1 - len(seq) / EARLY_SHARE_GAMES)
    last_total = sum(prev_starts.get(gid, 0) for gid in cands)
    prior = {gid: prev_starts.get(gid, 0) / last_total if last_total else 1 / len(cands) for gid in cands}
    # a no. 1 whose old partner left isn't given a prior near 1: the top prior is capped and the excess goes to the
    # others in proportion to theirs, evenly if they had none (findings 217, 234)
    top_gid = max(sorted(cands, key=str), key=prior.get)
    if len(cands) >= 2 and prior[top_gid] > PRIOR_TOP_CAP:
        extra, others = prior[top_gid] - PRIOR_TOP_CAP, [g for g in cands if g != top_gid]
        rest = sum(prior[g] for g in others)
        prior[top_gid] = PRIOR_TOP_CAP
        for g in others:
            prior[g] += extra * (prior[g] / rest if rest else 1 / len(others))
    if season_share is not None:
        for gid in cands:
            # a goalie who came from another team counts only the games since his first start here (findings 157)
            sq = seq[seq.index(gid):] if gid in movers and gid in seq else seq
            # a quarter recent form (half-life 5 team games) so a new no. 1 shows sooner (findings section 76)
            w = [0.5 ** ((len(sq) - 1 - i) / 5) for i in range(len(sq))]
            k0 = 10 * 0.5 ** (len(sq) / 5)
            ewm = (sum(wi for wi, x in zip(w, sq) if x == gid) + k0 * prior[gid]) / (sum(w) + k0)
            season_share[gid] = SEASON_SHARE_SCALE * (0.75 * (sum(x == gid for x in sq) + SEASON_SHARE_K * prior[gid]) / (len(sq) + SEASON_SHARE_K)
                                                      + 0.25 * ewm)
        if save_pcts:
            sv, lg = save_pcts
            for gid in cands:
                others = {x: seq.count(x) for x in set(seq) if x != gid}  # no other starter yet: no gap
                gap = (sv.get(gid, lg) - sum(sv.get(x, lg) * n for x, n in others.items()) / sum(others.values())) * 100 if others else 0.0
                # a healthy goalie keeps at least min(his share, GOALIE_SEASON_FLOOR): a weak save% can't zero a working
                # backup (handoff 446, Spencer Martin NYR)
                floor = min(season_share[gid], GOALIE_SEASON_FLOOR) if injury.get(gid, 1.0) > 0 else 0.0
                season_share[gid] = min(max(season_share[gid] + SAVE_GAP_SEASON[0] + SAVE_GAP_SEASON[1] * gap, floor), 1.0)
        # older goalies lose share with games left, not handed to partners (handoff 640); ages: {id: years}. A healthy
        # one keeps the same floor as the save% term, so a working backup the Week expects to start isn't zeroed (rule G4)
        for gid in cands:
            if (ages or {}).get(gid) is not None:
                floor = min(season_share[gid], GOALIE_SEASON_FLOOR) if injury.get(gid, 1.0) > 0 else 0.0
                season_share[gid] = max(season_share[gid] - GOALIE_AGE_SEASON * (team_left / 82) * max(ages[gid] - 30, 0), floor)
        # out for the season, or left his last start without a decision and not yet confirmed back in net (findings 167),
        # unless ESPN already has him out: the share he loses goes to the team's other goalies, a short-term injured one
        # (out, IR) at half weight, since he is back for most of the rest (findings 216-217, 234)
        moved, takers = 0.0, [gid for gid in cands if gid not in season_out]
        for gid in cands:
            cut = 1.0 if gid in season_out else (1 - NO_DECISION_SEASON) if (
                last_start and last_start[0] == gid and last_start[1][:1] == (NO_DECISION_LOGIT,) and gid not in confirmed.values()
                and injury.get(gid, 1.0) > 0) else 0.0
            if not cut and gid in pulled:  # a healthy one keeps the same floor, or an age-floored backup hit 0 (rule G4, Reimer Oct 27)
                floor = min(season_share[gid], GOALIE_SEASON_FLOOR) if injury.get(gid, 1.0) > 0 else 0.0
                season_share[gid] = max(season_share[gid] - PULLED_SEASON, floor)
            if cut:
                moved += season_share[gid] * cut
                season_share[gid] *= 1 - cut
                takers = [g for g in takers if g != gid]
        # a healthy taker with any share weighs at least GOALIE_TAKER_MIN (handoff 446)
        wt = {g: season_share[g] * INJURED_TAKER_WEIGHT if injury.get(g, 1.0) <= 0
              else max(season_share[g], GOALIE_TAKER_MIN) if season_share[g] > 0 else 0.0 for g in takers}
        tot = sum(wt.values())
        for g in takers:
            season_share[g] += moved * wt[g] / tot if tot else 0.0
    shares = {}
    for gid in cands:
        def sh(n, gid=gid):
            window = seq[-n:]
            return (sum(x == gid for x in window) + k * prior[gid]) / (len(window) + k) if window or k else 0.0
        shares[gid] = dict(share5=sh(5), share10=sh(10), share20=sh(20), starts_std_share=sh(len(seq) or 1),
                           prev_season_share=min(prev_starts.get(gid, 0) / 82, 1.0))
    prev_p = {gid: float(bool(seq) and seq[-1] == gid) for gid in cands}
    # rest and workload (findings section 11); games still to come add their likeliest starter as we go
    log = [(date.fromisoformat(d), gid) for d, gid in hist]
    exp = {gid: 0.0 for gid in cands}
    ahead = 0  # unplayed team games so far: 0 is the next one
    shift_gid, shifts = last_start or (None, ())
    new_team = {gid for gid in cands if gid in movers and 1 <= seq.count(gid) <= NEW_TEAM_STARTS}
    run = next((i for i, x in enumerate(reversed(seq)) if x != seq[-1]), len(seq)) if seq else 0
    on_streak = STREAK_RANGE[0] <= run <= STREAK_RANGE[1]
    rotating = strict_rotation(seq, cands)
    pattern = PATTERN_LOGITS.get(repeating_pattern(seq, cands), 0.0) if seq and not rotating else 0.0
    other_cut = last_six_cut(seq)
    idle3 = three_goalie_idle(seq)
    plain = bool(seq) and not rotating and not pattern and not other_cut and not idle3
    prev_d = None
    night1 = None  # (date, final chances) of the previous game still to play, for the back-to-back pair cap (handoff 990)
    sv_gap = {}
    if save_pcts:  # handoff 835: the season save% gap to the team's other starters, as SAVE_GAP_SEASON's
        sv, lg = save_pcts
        for gid in cands:
            others = {x: seq.count(x) for x in set(seq) if x != gid}
            gap_sv = (sv.get(gid, lg) - sum(sv.get(x, lg) * n for x, n in others.items()) / sum(others.values())) * 100 if others else 0.0
            sv_gap[gid] = SAVE_GAP_NEXT * min(max(gap_sv, -SAVE_GAP_CLIP), SAVE_GAP_CLIP)
    recent20 = [g for g in seq[-20:] if g in cands]
    no1 = max(set(recent20), key=lambda g: (recent20.count(g), g == seq[-1])) if recent20 else None
    # an even tandem (top two within one start of the last 20): the no. 1's back-to-back shifts at half size (handoff 451)
    top2 = sorted((recent20.count(g) for g in set(recent20)), reverse=True) + [0, 0]
    b2b_scale = EVEN_TANDEM_B2B_SCALE if recent20 and top2[0] - top2[1] <= 1 else 1.0
    dates_sorted = sorted(game_dates)
    after_rest = False
    relieved = {gid: RELIEF_RARE_LOGIT if seq[-20:].count(gid) <= RELIEF_RARE_STARTS else 0.0 for gid in relief if gid in cands}
    g_news = g_news or {}
    callup = g_news.get("callup") if g_news.get("callup") in cands else None
    g_floors = dict(g_news.get("floors") or {})
    if g_news.get("down"):  # a goalie sent down: the one back from a long gap (handoff 894)
        first = next((date.fromisoformat(d) for d in sorted(game_dates) if not last_date or d > last_date), None)
        for gid in cands:
            seen = max((date.fromisoformat(gd) for gd, x in hist if x == gid), default=None)
            if first and injury.get(gid, 1.0) > 0 and gid != callup and (seen is None or (first - seen).days >= SENDDOWN_IDLE_DAYS) \
                    and gid in seq:
                g_floors.setdefault(gid, SENDDOWN_FLOORS)

    def pin(q, gid, v):
        """q with gid at v and the others scaled to fill the rest."""
        rest = sum(x for g, x in q.items() if g != gid)
        return {g: v if g == gid else (x / rest * (1 - v) if rest else (1 - v) / max(len(q) - 1, 1)) for g, x in q.items()}
    for d in sorted(game_dates):
        if last_date is not None and d <= last_date:  # already played: its real starter is in the history
            continue
        day = date.fromisoformat(d)
        # a team-wide break rests everyone: the last starter isn't benched just because days passed (findings 196)
        gap = (day - date.fromisoformat(last_date)).days if ahead == 0 and last_date else 0
        rested = next((v for days, v in BREAK_LOGITS if gap >= days), 0.0)
        # Daily Faceoff's unconfirmed pick for today's game, and whether it came 8 h+ before the puck (handoff 925)
        pick_today = dfo_pick[0] if dfo_pick and d == today.isoformat() else None
        pick_early = pick_today if pick_today is not None and len(dfo_pick) > 2 and dfo_pick[2] else None
        night2_no1 = False
        night_after = prev_d is not None and (day - prev_d).days == 1  # the night after the previous game still to play
        if gap == 1 and seq:  # night 2 of a back-to-back: shift whoever started night 1, by role
            # the no. 1 among the goalies still here: a departed no. 1's starts don't count (findings 234)
            recent = [g for g in seq[-20:] if g in cands]
            top = max((recent.count(g) for g in set(recent)), default=0)
            night2_no1 = bool(recent) and recent.count(seq[-1]) == top
            rested = B2B_NIGHT2_NO1 if night2_no1 else \
                B2B_NIGHT2_OTHER + (B2B_NIGHT2_OTHER_RUN if len(seq) >= 2 and seq[-2] == seq[-1] else 0.0)
            after_rest = seq[-1] == no1  # the game after night 2 goes back to him (handoff 223)
        b2b = float(bool(log) and (day - log[-1][0]).days == 1)
        week = [gid for gd, gid in log if (day - gd).days <= 7]
        raw = {}
        for gid in cands:
            streak = 0
            for _, x in reversed(log):
                if x != gid:
                    break
                streak += 1
            streak = min(streak, 10)
            # no start yet in a team's first 10 games is a small sample, not a benching: count from opening night
            last = max((gd for gd, x in log if x == gid), default=log[0][0] if log and len(seq) < EARLY_SHARE_GAMES else None)
            raw[gid] = model.p_start({**shares[gid], "started_prev": prev_p[gid], "b2b": b2b, "started_prev_and_b2b": prev_p[gid] * b2b,
                                      "streak": streak, "days_since_start": min((day - last).days, 30) if last else 30,
                                      "team_games_7d": len(week), "starts_7d": week.count(gid), "streak_x_b2b": streak * b2b})
            shift = shifts[ahead] if gid == shift_gid and ahead < len(shifts) else 0.0
            if gid == shift_gid and ahead == 0 and isinstance(shifts, PulledShift):  # handoff 834
                shift = PULLED_NIGHT2_LOGIT if gap == 1 else PULLED_NEXT_LOGIT
            z = shift + (NEW_TEAM_START_LOGIT if gid in new_team else 0.0) \
                + (rested if rested and gid == seq[-1] else 0.0) \
                + (STREAK_LOGIT if on_streak and ahead == 0 and gid == seq[-1] else 0.0) \
                + (ROTATION_LOGIT if rotating and ahead == 0 and gid == seq[-1] else 0.0) \
                + (pattern if pattern and ahead == 0 and gid == seq[-1] else 0.0) \
                + (other_cut if other_cut and ahead == 0 and gid != seq[-1] and gap != 1 else 0.0) \
                + (ROTATION_LATER_LOGIT if rotating and ahead == 1 and gid == seq[-2] and not night_after else 0.0)
            if sv_gap and not (gap == 1 if ahead == 0 else night_after):  # handoff 835: not night 2 of a back-to-back
                z += sv_gap.get(gid, 0.0)
            if after_rest and ahead == 1 and gid != no1:
                z += AFTER_NO1_REST_OTHER_LOGIT
            if gid == no1:  # back-to-backs still ahead, and his ordinary nights (findings 231)
                nxt = next((x for x in dates_sorted if x > d), None)
                prv = [x for x in dates_sorted if x < d and (last_date is None or x > last_date)]
                n1 = nxt is not None and (date.fromisoformat(nxt) - day).days == 1
                n2 = bool(prv) and (day - date.fromisoformat(prv[-1])).days == 1
                # the pair's other night already confirmed by Daily Faceoff: the rule's guess about it is settled (handoff 447)
                if n1 and nxt not in confirmed:  # every night 1 still ahead this week, not only the next game (findings 277, handoff 339)
                    z += B2B_AHEAD_NIGHT1 * b2b_scale
                if n2 and prv[-1] not in confirmed:
                    z += (B2B_AHEAD_NIGHT2_NEXT if ahead == 1 else B2B_AHEAD_NIGHT2_LATER) * b2b_scale
                if not n1 and not n2 and not (ahead == 0 and gap == 1):
                    z += NO1_ORDINARY_LOGIT
                if ahead == 0 and gap == 2 and day.weekday() in (6, 0):
                    z += SUNMON_REST1_NO1_LOGIT
                elif ahead == 0 and d in road and gap != 1:
                    z += ROAD_NO1_LOGIT
            if gid == no1 and nonwins is not None:
                rest = gap if ahead == 0 else (day - prev_d).days if prev_d else 0
                form = NO1_NONWIN[0] + NO1_NONWIN[1] * min(nonwins.get(gid, 0), NO1_NONWIN_CAP)
                z += NO1_OPP_LOGIT * (opp or {}).get(d, 0.0) + form * (1.0 if ahead == 0 else NO1_NONWIN_LATER) \
                    + (NO1_REST[1] if rest >= NO1_REST[0] else 0.0)
            if gid == no1 and ahead == 0 and start_wins is not None and len(start_wins) == len(seq) >= 2:
                backup = [i for i, x in enumerate(seq) if x != no1 and x in cands]
                split = (log[-1][0] - log[-2][0]).days == 1 and gap == 2 and (seq[-1] == no1) != (seq[-2] == no1)
                z += NO1_SPLIT_B2B * split \
                    + NO1_AFTER_BACKUP_LOSS * bool(backup and backup[-1] == len(seq) - 1 and not start_wins[-1]) \
                    + NO1_AFTER_BACKUP_WIN * bool(backup and 2 <= len(seq) - backup[-1] <= 3 and start_wins[backup[-1]])
            if ahead == 0 and gap != 1 and seq and gid == seq[-1]:  # handoff 831
                if gid != no1 and run >= RUN_BACKUP_MIN:
                    z += RUN_BACKUP_LOGIT
                elif gid == no1 and RUN_NO1_RANGE[0] <= run <= RUN_NO1_RANGE[1]:
                    z += RUN_NO1_LOGIT
                if pick_early == gid:  # 924, 925
                    z += RUN_ANY_LOGITS[0] if run == 2 else RUN_ANY_LOGITS[1] if RUN_NO1_RANGE[0] <= run <= RUN_NO1_RANGE[1] else 0.0
            if ahead == 0 and gap != 1 and seq and gid != seq[-1] and pick_today == gid \
                    and not any(seq[-10:].count(x) > seq[-10:].count(gid) for x in set(seq[-10:]) if x != gid):  # 925
                z += DFO_LEADER_BACK_LOGIT
            if ahead == 0 and gid in off_movers and gid != no1 and len(seq) <= OFFSEASON_MOVER_GAMES:  # handoff 731
                z += OFFSEASON_MOVER_NEXT_LOGIT
            if seq and gid == seq[0] and ahead == 0 and len(seq) <= OPENING_STARTER_GAMES and gap != 1:  # handoff 733
                z += OPENING_STARTER_LOGIT
            if ahead == 0 and gid in idle3:
                z += THREE_GOALIE_IDLE_LOGIT
            # three or more goalies started the last 10: the no. 1 gets more of the games after the next (handoff 626; the
            # next game is the idle cut's)
            if ahead >= 1 and gid == no1 and len(set(seq[-10:])) >= 3:
                z += THREE_GOALIE_NO1_LOGIT
            if seq and gid == seq[-1] and (rotating and ahead == 2 or plain and ahead == 1):
                z += ROTATION_THIRD_LOGIT if rotating else PLAIN_SECOND_LOGIT
            if gid in relieved:
                z += RELIEF_LOGITS[min(ahead, 1)] + relieved[gid]
            if len(seq) < EARLY_SHARE_GAMES and gid not in seq:  # no start for this team yet, early season (handoff 450)
                z += EARLY_NO_START_LOGIT
            b = back_from_spell(seq, gid)  # a no. 1 back from a spell, first 2 team games after his first start back (711)
            if b and b[0] <= 1 and b[1] >= BACK_SPELL_SHARE:
                z += BACK_NO1_LOGIT
            if z and 0 < raw[gid] < 1:
                raw[gid] = 1 / (1 + math.exp(-(math.log(raw[gid] / (1 - raw[gid])) + z)))
            # Daily Faceoff injury news: the factor is min(ESPN's, 0.2 next game, 0.35 later) (handoff 679)
            cut = (dfo_inj or {}).get(gid)
            f = injury.get(gid, 1.0)
            if gid in (inj_lift or {}):  # injured with positive news (869), day-to-day by game (883)
                f = inj_lift[gid][min(ahead, len(inj_lift[gid]) - 1)]
            if gid == pick_today and gid not in season_out:  # Daily Faceoff's pick tonight overrules ESPN's tag (929)
                f = 1.0
            raw[gid] *= min(f, cut[min(ahead, 1)]) if cut else f
            if callup is not None and gid == no1 and gid != callup and ahead < len(CALLUP_CAPS):  # handoff 878
                raw[gid] *= CALLUP_NO1_MULT
        tot = sum(raw.values()) or 1
        p = {gid: v / tot for gid, v in raw.items()}
        early = B2B_NIGHT2_NO1_EARLY if night2_no1 and len(seq) <= EARLY_GAMES else 0.0
        if early and 0 < p.get(seq[-1], 0) < 1:
            was = p[seq[-1]]
            now = 1 / (1 + math.exp(-(math.log(was / (1 - was)) + early)))
            p = {gid: now if gid == seq[-1] else v * (1 - now) / (1 - was) for gid, v in p.items()}
        month = B2B_NIGHT2_MONTH.get(day.month, 0.0) if ahead == 0 and gap == 1 and seq else 0.0
        if month and (shift_gid == seq[-1] and isinstance(shifts, PulledShift) or (likely_dfo or {}).get(d) is not None
                      or pick_today not in (None, seq[-1])):
            month = 0.0
        if month and 0 < p.get(seq[-1], 0) < 1:
            was = p[seq[-1]]
            now = 1 / (1 + math.exp(-(math.log(was / (1 - was)) + month)))
            p = {gid: now if gid == seq[-1] else v * (1 - now) / (1 - was) for gid, v in p.items()}
        ahead += 1
        prev_day, prev_d = prev_d, day
        q = p
        if ahead > 1:  # games after the next one are softened and split across the team's goalies again; the chain keeps p
            q = {gid: v if v <= 0 or v >= 1 else 1 / (1 + math.exp(-LATER_GAME_TEMP * math.log(v / (1 - v)))) for gid, v in p.items()}
            tot = sum(q.values()) or 1
            q = {gid: v / tot for gid, v in q.items()}
        night2 = (ahead == 1 and gap == 1) or (ahead >= 2 and prev_day is not None and (day - prev_day).days == 1)
        if no1 in q and 0 < q[no1] < 1 and not night2:  # handoff 363
            was = q[no1]
            now = 1 / (1 + math.exp(-(math.log(was / (1 - was)) + RESTED_NO1_LOGIT)))
            q = {gid: now if gid == no1 else v * (1 - now) / (1 - was) for gid, v in q.items()}
        if seq and seq[-1] != no1 and no1 in q and 0 < q[no1] < 1:  # handoff 364
            was = q[no1]
            now = 1 / (1 + math.exp(-(math.log(was / (1 - was)) + NO1_AFTER_OTHER_LOGIT)))
            q = {gid: now if gid == no1 else v * (1 - now) / (1 - was) for gid, v in q.items()}
        if ahead == 1 and gap == 1 and seq and seq[-1] != no1 and no1 in q and 0 < q[no1] < 1:  # handoff 756
            was = q[no1]
            now = 1 / (1 + math.exp(-(math.log(was / (1 - was)) + B2B_NIGHT2_RESTED_NO1_LOGIT)))
            q = {gid: now if gid == no1 else v * (1 - now) / (1 - was) for gid, v in q.items()}
        if ahead == 1 and gap != 1 and len(seq) >= 2 and seq[-1] != no1 and seq[-2] == seq[-1] and no1 in q \
                and 0 < q[no1] < 1:  # handoff 832
            was = q[no1]
            now = 1 / (1 + math.exp(-(math.log(was / (1 - was)) + NO1_AFTER_OTHER_RUN_LOGIT)))
            q = {gid: now if gid == no1 else v * (1 - now) / (1 - was) for gid, v in q.items()}
        if dfo_pick and d == today.isoformat() and dfo_pick[0] in q and 0 < q[dfo_pick[0]] < 1 and len(q) > 1:  # handoff 849
            gid, m = dfo_pick[:2]
            was = q[gid]
            now = m * was / (1 - was + m * was)
            q = {g: now if g == gid else v * (1 - now) / (1 - was) for g, v in q.items()}
        if pick_today in q and (injury or {}).get(pick_today, 1.0) < 1 and pick_today not in season_out and len(q) > 1 \
                and q[pick_today] < TAGGED_PICK_FLOOR:  # an injured pick still starts most nights (929)
            q = pin(q, pick_today, TAGGED_PICK_FLOOR)
        fav = max(q, key=q.get) if q else None
        picked = dfo_pick[0] if dfo_pick and d == today.isoformat() else None  # DFO's unconfirmed pick isn't capped (910)
        cap = NIGHT2_CAP_RESTED if ahead == 1 and gap == 1 and seq and fav != seq[-1] else NIGHT2_CAP
        if night2 and fav is not None and q[fav] > cap and fav not in ((likely_dfo or {}).get(d), picked) \
                and len(q) > 1:  # handoff 833
            rest = sum(v for gid, v in q.items() if gid != fav)
            q = {gid: cap if gid == fav else (v / rest * (1 - cap) if rest else (1 - cap) / (len(q) - 1))
                 for gid, v in q.items()}
        lk = (likely_dfo or {}).get(d)
        k = ahead - 1  # this game's index among the team's games still to play
        if callup in q and k < len(CALLUP_CAPS) and q[callup] > CALLUP_CAPS[k] and lk != callup and len(q) > 1:
            q = pin(q, callup, CALLUP_CAPS[k])  # the recalled goalie (handoff 878)
        for gid, fl in sorted(g_floors.items()):  # 884, 894: unless Daily Faceoff tags someone
            if gid in q and k < len(fl) and q[gid] < fl[k] and lk is None and len(q) > 1:
                q = pin(q, gid, fl[k])
        if lk in q and q[lk] < LIKELY_START_FLOOR:
            # Daily Faceoff's "Likely" starter: at least LIKELY_START_FLOOR for that game, the rest split by the model's
            # odds; later games and the chain unchanged (handoff 617)
            rest = sum(v for gid, v in q.items() if gid != lk)
            q = {gid: LIKELY_START_FLOOR if gid == lk else (v / rest * (1 - LIKELY_START_FLOOR) if rest else 0.0)
                 for gid, v in q.items()}
        if d not in confirmed and lk not in q:  # room for a goalie not on the list (897); a Likely tag is its own calibration (617)
            r = UNLISTED_RESERVE[min(max((day - today).days, 0), len(UNLISTED_RESERVE) - 1)]  # by days ahead
            q = {gid: v * r for gid, v in q.items()}
        days_since = gap if ahead == 1 else (day - prev_day).days if prev_day is not None else None
        ucap = None if night2 else UNTAGGED_ONE_DAY_OFF_CAP if days_since == 2 else UNTAGGED_START_CAP  # by rest (945)
        if d not in confirmed and len(q) > 1 and ucap is not None:  # no Confirmed or Likely tag for him (handoff 944)
            top = max(q, key=q.get)
            if ucap == UNTAGGED_ONE_DAY_OFF_CAP and ahead == 1 and seq and top != seq[-1]:
                ucap = max(ucap, UNTAGGED_CHANGE_ONE_DAY_CAP)  # he didn't start the team's last game (handoff 982)
            if top != lk and q[top] > ucap:  # the cut to the others by their chances; the team's total kept
                cut, rest = q[top] - ucap, sum(v for g, v in q.items() if g != top)
                q = {g: ucap if g == top else v + cut * (v / rest if rest else 1 / (len(q) - 1)) for g, v in q.items()}
        # both nights of a back-to-back still to play: the first night's favourite gets at most B2B_PAIR_CAP minus his
        # first-night chance on the second night, the cut to his partners by their chances (handoff 990)
        if night1 and (day - date.fromisoformat(night1[0])).days == 1 and night1[0] >= today.isoformat() \
                and d not in confirmed and lk is None and len(q) > 1:
            f1 = max(night1[1], key=night1[1].get)
            lim = max(0.0, B2B_PAIR_CAP - night1[1][f1])
            if f1 in q and q[f1] > lim:
                cut, rest = q[f1] - lim, sum(v for g, v in q.items() if g != f1)
                q = {g: lim if g == f1 else v + cut * (v / rest if rest else 1 / (len(q) - 1)) for g, v in q.items()}
        if d in confirmed:
            p = q = {gid: float(gid == confirmed[d]) for gid in cands}
            if confirmed[d] == shift_gid:  # confirmed back in net: his last result no longer says anything
                shifts = ()
        if d >= today.isoformat():
            for gid in cands:
                exp[gid] += q[gid]
                if d == today.isoformat() and today_p is not None:
                    today_p[gid] = q[gid]
                if by_date is not None:
                    by_date.setdefault(gid, {})[d] = q[gid]
        likely = max(p, key=p.get)
        log.append((day, likely if p[likely] > 0.5 else None))
        prev_p = p
        night1 = (d, dict(q))
    # a healthy goalie the Week expects to start keeps at least min(his share of this week's games, GOALIE_SEASON_FLOOR)
    # of the rest of the season, like the save% and age floors: a call-up with no starts and no prior (Nabokov COL, Dec 7,
    # starter out) got Week starts but a Season of 0 (rule G4)
    ahead = sum(d >= today.isoformat() for d in game_dates)
    if season_share is not None and ahead:
        for gid in cands:
            if injury.get(gid, 1.0) > 0 and exp[gid] > 0:
                season_share[gid] = max(season_share.get(gid, 0.0), min(exp[gid] / ahead, GOALIE_SEASON_FLOOR))
    return exp


def write_injury_log(entries, today):
    """Keep the last INJURY_LOG_DAYS days of ESPN injury overrides, one line per player per day, to check them later.
    Each row carries "first": his status on the day's first run that logged him, since a later run replaces the row and
    ESPN often moves a day-to-day player to OUT on game day (handoff 848)."""
    cutoff = (today - timedelta(days=INJURY_LOG_DAYS)).isoformat()
    kept, first = [], {}
    if INJURY_LOG.exists():
        for line in INJURY_LOG.read_text().splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if cutoff <= row.get("date", "") < today.isoformat():
                kept.append(row)
            elif row.get("date", "")[:10] == today.isoformat() and row.get("espn_id") is not None:
                first.setdefault(row["espn_id"], row.get("first") or row.get("status"))
    entries = [{**e, "first": first.get(e.get("espn_id")) or e.get("status")} for e in entries]
    INJURY_LOG.write_text("".join(json.dumps(r) + "\n" for r in kept + entries))


def recently_flagged(today):
    """{ESPN id: latest date flagged} for any ESPN status in the injury log within the last CLEARED_DAYS days."""
    cutoff = (today - timedelta(days=CLEARED_DAYS)).isoformat()
    out = {}
    if INJURY_LOG.exists():
        for line in INJURY_LOG.read_text().splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if row.get("date", "") >= cutoff and row.get("espn_id") is not None:
                out[row["espn_id"]] = max(out.get(row["espn_id"], ""), row["date"][:10])
    return out


def recently_tagged(today, days=BACK_IN_LINES_DAYS):
    """ESPN ids the injury log has day-to-day, out or on IR on any run today or in the `days` days before (handoff 935)."""
    cutoff = (today - timedelta(days=days)).isoformat()
    out = set()
    if INJURY_LOG.exists():
        for line in INJURY_LOG.read_text().splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if row.get("date", "")[:10] >= cutoff and row.get("espn_id") is not None \
                    and (row.get("status") in ("DAY_TO_DAY", "OUT", "INJURY_RESERVE")
                         or row.get("first") in ("DAY_TO_DAY", "OUT", "INJURY_RESERVE")):
                out.add(row["espn_id"])
    return out


def dtd_flag_days(today):
    """{ESPN id: days in a row before today the injury log has him DAY_TO_DAY on the day's first run} (handoffs 881, 848).
    Rows from before "first" was logged don't count, so the floor waits for that history."""
    days = {}
    if INJURY_LOG.exists():
        for line in INJURY_LOG.read_text().splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if row.get("first") == "DAY_TO_DAY" and row.get("espn_id") is not None and row.get("date", "")[:10] < today.isoformat():
                days.setdefault(row["espn_id"], set()).add(row["date"][:10])
    out = {}
    for aid, ds in days.items():
        n, d = 0, today - timedelta(days=1)
        while d.isoformat() in ds:
            n, d = n + 1, d - timedelta(days=1)
        out[aid] = n
    return out


def dtd_team_played(team_days, today, flag_days):
    """His team played on or after the day the day-to-day flag was first on the day's first run (today - flag_days): only a
    flag that sat through a team game is "likely back". Flags aged over idle days alone (the Christmas break) dressed 6 of
    25 against 43 of 99 (handoff 992, findings 5911, 5919, 5926)."""
    first = (today - timedelta(days=flag_days)).isoformat()
    return any(d[:10] >= first for d in team_days or ())


def dtd_item_hours(dfo_news, pid, start, last_start):
    """Hours from his latest Daily Faceoff injury item to his next puck (`start`), when the item is newer than his last
    game (`last_start`), else None (handoff 881)."""
    item = ((dfo_news or {}).get("injuries") or {}).get(str(pid)) if pid else None
    ts, t0, lt = parse_utc(item.get("ts")) if item else None, parse_utc(start), parse_utc(last_start) if last_start else None
    if ts is None or t0 is None or ts > t0 or (lt is not None and ts <= lt):
        return None
    return (t0 - ts).total_seconds() / 3600


RUN_CLOCK = None  # fetch.py pins its run's time here, so a game starting mid-run counts the same everywhere (G6, Nov 12)


def utcnow():
    return RUN_CLOCK or datetime.now(timezone.utc)


def game_started(p):
    """His team's game today has already started (fetch.py's today_start, UTC): it isn't left to play (findings 178)."""
    try:
        return bool(p.get("today_start")) and datetime.fromisoformat(p["today_start"].replace("Z", "+00:00")) <= utcnow()
    except ValueError:
        return False


def win_prob(home_ml, away_ml):
    """Home team's win probability from American moneylines, with the bookmaker's margin removed."""
    imp = lambda ml: -ml / (-ml + 100) if ml < 0 else 100 / (ml + 100)
    h, a = imp(home_ml), imp(away_ml)
    return h / (h + a)


def line_win_probs(odds, today, now=None):
    """{NHL abbrev: win probability} for today's games that haven't started, from leads.fetch_odds."""
    now = now or utcnow()
    out = {}
    for g in (odds or {}).get("games", []):
        try:
            start = datetime.fromisoformat(g["start_utc"].replace("Z", "+00:00"))
            if start <= now or start.astimezone(ET).date() != today:
                continue
            ph = win_prob(g["home"]["MONEY_LINE_2_WAY"], g["away"]["MONEY_LINE_2_WAY"])
        except (AttributeError, KeyError, TypeError, ValueError, ZeroDivisionError):  # a line with no start time (handoff 661)
            continue
        out[g["home"]["team"]], out[g["away"]["team"]] = ph, 1 - ph
    return out


def predicted_games(players, by_player, prev, rosters, team_games, team_dates, sched, goalie_nights, save_pcts, strength,
                    week_games, week_starts, week_results, team_names, lines, now_utc, xgd=None, line_date=None):
    """The week's NHL games with the home side's win chance, rolled up from the player projections (findings 450):
    each skater's points per game x his chance to dress (the site's own, or DEPTH_DRESS for depth players it doesn't rate),
    the starter's save% weighted by each goalie's chance to start, goal and expected-goal differential and back-to-backs."""
    rate, depth = winners_model.skater_rates(by_player, prev)
    dress = {}
    for p in players:
        if p.get("nhl_id") and p["pos"] != "G":
            d = p.get("cr_dress") if p.get("cr_dress") is not None else p.get("cr_dress_next")
            if d is not None:
                dress[p["nhl_id"]] = d
    sv, lg = save_pcts
    lineups, goalie_sv = {}, {"_league": lg}
    for team, r in rosters.items():
        skaters = [(pid, "D" if pos == "D" else "F") for pid, _, pos in r if pos != "G"]
        for pid, _ in skaters:
            if pid not in dress:
                dress[pid] = winners_model.depth_dress(by_player.get(pid), team_games.get(team))
        lineups[team] = winners_model.lineup_points(skaters, rate, dress, depth)
        by_day = {}
        for pid, _, pos in r:
            for d, q in (goalie_nights.get(pid) or {}).items():
                t = by_day.setdefault(d, [0.0, 0.0])
                t[0] += q * sv.get(pid, lg); t[1] += q
        goalie_sv[team] = {d: a / b for d, (a, b) in by_day.items() if b > 0}
    play_dates = {t: set(team_dates.get(t, ())) | set(sched.get(t, ())) for t in set(team_dates) | set(sched)}
    return winners_model.nhl_games(week_games, week_starts, week_results, team_names, strength, play_dates, lineups,
                                   goalie_sv, lines, now_utc, xgd, line_date)


def team_history(goalie_games):
    """Each team's game order this season (every game has goalie rows), its starters (date, id), whether each start won,
    its latest starter (id, last_start_shift) and its played game dates (ET)."""
    team_games, starts_by_team, last_start, start_wins = {}, {}, {}, {}
    for g in sorted(goalie_games, key=lambda g: g["date"]):
        if g["game"] not in team_games.setdefault(g["team"], []):
            team_games[g["team"]].append(g["game"])
        if g["started"]:
            starts_by_team.setdefault(g["team"], []).append((g["date"], g["id"]))
            start_wins.setdefault(g["team"], []).append(bool(g["wins"]))
            last_start[g["team"]] = (g["id"], last_start_shift(g))  # the latest start wins
    team_dates = {}
    for g in goalie_games:
        team_dates.setdefault(g["team"], set()).add(g["date"][:10])
    return team_games, starts_by_team, last_start, start_wins, team_dates


def goalie_flags(goalie_games, team_games):
    """relief: {team: goalies who came on in relief in its latest game} (findings 170); movers: goalies who started for two
    NHL teams this season; pulled: goalies whose own latest start was under PULLED_TOI (findings 330 (3))."""
    relief = {}
    for g in goalie_games:
        if not g["started"] and g["toi"] > 0 and team_games.get(g["team"]) and g["game"] == team_games[g["team"]][-1]:
            relief.setdefault(g["team"], set()).add(g["id"])
    start_teams = {}
    for g in goalie_games:
        if g["started"]:
            start_teams.setdefault(g["id"], set()).add(g["team"])
    movers = {gid for gid, teams in start_teams.items() if len(teams) > 1}
    latest = {}
    for g in sorted(goalie_games, key=lambda g: g["date"]):
        if g["started"]:
            latest[g["id"]] = g
    pulled = {gid for gid, g in latest.items() if g["toi"] < PULLED_TOI}
    return relief, movers, pulled


def goalie_points_per_start(goalie_games, prev_goalies, base, g_starts3):
    """Each goalie's points per start this season, shrunk over 15 starts (findings sections 27 and 60). Returns own
    {id: [fp, starts]}, prior (his last-season pts/start, itself shrunk to the league mean `base` over 15 starts, findings
    section 60), the Week's pps, the Season's pps_season (shrunk by his last three seasons' starts, handoff 641) and the
    league's pts/start this season for this week's pricing (findings 231 (8))."""
    own = {}
    for g in goalie_games:
        if g["started"]:
            t = own.setdefault(g["id"], [0.0, 0])
            t[0] += g["fp"]; t[1] += 1
    prior = {gid: (fp + base * PPS_PRIOR) / (n + PPS_PRIOR) for gid, (n, fp, *_) in prev_goalies.items() if n}
    pps = {gid: (fp + prior.get(gid, base) * PPS_PRIOR) / (n + PPS_PRIOR) for gid, (fp, n) in own.items()}
    season_k = lambda gid: next(k for top, k in SEASON_PPS_K if g_starts3.get(gid, 0) < top)
    pps_season = {gid: (fp + prior.get(gid, base) * season_k(gid)) / (n + season_k(gid)) for gid, (fp, n) in own.items()}
    league_pps = (sum(fp for fp, _ in own.values()) + base * LEAGUE_PPS_PRIOR) / (sum(n for _, n in own.values()) + LEAGUE_PPS_PRIOR)
    return own, prior, pps, pps_season, league_pps


def scratch_lists_wanted(by_player, team_games):
    """Game ids whose scratch lists the comeback and early-season D scratch rules will ask for: each skater's window on his
    latest team, a superset (handoff 729 for the D)."""
    want = set()
    for gl in by_player.values():
        if team_games.get(gl[-1]["team"]):
            comeback_logit(team_games[gl[-1]["team"]], {g["game"] for g in gl if g["team"] == gl[-1]["team"]}, want.add, gl[-1]["id"])
            if gl[-1].get("pos") == "D" and len(team_games[gl[-1]["team"]]) < SEASON_SCRATCH_D_GAMES:
                scratch_streak(team_games[gl[-1]["team"]], {g["game"] for g in gl if g["team"] == gl[-1]["team"]},
                               lambda x: want.add(x), gl[-1]["id"])
    return want


def name_index(by_player, prev, goalie_games):
    """NHL name index for matching ESPN players: {normalized name: {NHL id: (team, pos)}}."""
    index = {}

    def add(pid, name, team, pos):
        index.setdefault(norm(name), {})[pid] = (team, pos)
    for pid, gl in by_player.items():
        add(pid, gl[-1]["name"], gl[-1]["team"], gl[-1]["pos"])
    for pid, t in prev.items():
        if pid not in by_player:
            add(pid, t["name"], None, t["pos"])
    for g in goalie_games:
        add(g["id"], g["name"], g["team"], "G")
    return index


def goalie_news_moves(dfo_news, rosters, sched, starts_by_team, today, now_utc, week_starts):
    """{team: {"callup": goalie id, "down": True}} from Daily Faceoff roster moves of goalies: a call-up within CALLUP_HOURS
    before the team's next game (handoff 878), a send-down (not conditioning) within SENDDOWN_DAYS of it (894)."""
    out = {}
    for key, mv in ((dfo_news or {}).get("roster-moves") or {}).items():
        team, ts = mv.get("team"), parse_utc(mv.get("ts"))
        if not mv.get("g") or not team or ts is None:
            continue
        nxt = next((d for d in sched.get(team, []) if d >= today.isoformat()), None)
        if not nxt:
            continue
        t0 = parse_utc(week_starts.get((team, nxt))) or datetime.fromisoformat(f"{nxt}T23:00:00+00:00")
        last = (starts_by_team.get(team) or [(None, None)])[-1][0]
        if last and ts.astimezone(ET).date().isoformat() < last:  # a game has been played since the move
            continue
        if mv.get("up") and timedelta(0) <= t0 - ts <= timedelta(hours=CALLUP_HOURS) and key.isdigit() \
                and any(q == int(key) for q, _, _ in rosters.get(team, ())):
            out.setdefault(team, {})["callup"] = int(key)
        elif mv.get("down") and not mv.get("cond") and timedelta(0) <= t0 - ts <= timedelta(days=SENDDOWN_DAYS):
            out.setdefault(team, {})["down"] = True
    return out


def dfo_starters(starters, index, rosters, today):
    """Daily Faceoff's starting goalies from today on, matched to NHL ids: confirmed {team: {date: id}}, tonight
    {team: (id, status)} and likely {team: {date: id}} (handoff 617). A confirmed starter not in the NHL data yet (a new
    call-up) is 'unmatched:<name>', so the team's other goalies sit (findings 217)."""
    confirmed, tonight, likely = {}, {}, {}
    for page in starters:
        for g in page.get("games", []):
            cands = [pid for pid, (t, pos) in index.get(norm(g.get("goalie") or ""), {}).items() if pos == "G" and t == g.get("team")] \
                or [pid for pid, (t, pos) in nickname_cands(index, g.get("goalie"), g.get("team")).items() if pos == "G"] \
                or [pid for pid in index.get(norm(g.get("goalie") or ""), {})
                    if pid in {q for q, _, qpos in rosters.get(g.get("team"), ()) if qpos == "G"}]
            # ... "Matthew" Murray (findings 175); the last: traded or claimed, no game for his new team yet (handoff 454)
            if not page.get("date") or page["date"] < today.isoformat():
                continue
            if not cands and g.get("status") == "Confirmed" and g.get("goalie"):
                confirmed.setdefault(g["team"], {})[page["date"]] = f"unmatched:{g['goalie']}"
                if page["date"] == today.isoformat():
                    tonight[g["team"]] = (f"unmatched:{g['goalie']}", "Confirmed")
            if len(cands) != 1:
                continue
            if page["date"] == today.isoformat():
                tonight[g["team"]] = (cands[0], g.get("status"))
            if g.get("status") == "Confirmed":
                confirmed.setdefault(g["team"], {})[page["date"]] = cands[0]
            elif g.get("status") == "Likely":
                likely.setdefault(g["team"], {})[page["date"]] = cands[0]
    return confirmed, tonight, likely


def goalie_dfo_cuts(dfo_news, rosters, goalie_dates, confirmed, today):
    """Rostered goalies with Daily Faceoff injury news since their last appearance (handoff 679): posted after 20:00 UTC on
    that date, at most GOALIE_DFO_INJ_DAYS old; a confirmed start today or later ends the cut, as his appearance will
    (handoff 698). Returns ({id: GOALIE_DFO_INJ_CAPS}, {id: the news' ET date}) (handoffs 695, 697)."""
    goalie_dfo, goalie_dfo_day = {}, {}
    last_app = {gid: max(d for d, _ in v) for gid, v in goalie_dates.items()}
    oldest = f"{today - timedelta(days=GOALIE_DFO_INJ_DAYS)}T13:00:00"
    conf_day = {}
    for by_d in confirmed.values():
        for d, g in by_d.items():
            if d >= today.isoformat() and d > conf_day.get(g, ""):
                conf_day[g] = d
    for team_r in rosters.values():
        for gid, _, pos in team_r:
            items = ((dfo_news or {}).get("recent") or {}).get(str(gid)) or ()
            seen = max(last_app.get(gid, ""), conf_day.get(gid, ""))
            since = max(f"{seen}T20:00:00" if seen else "", oldest)
            inj = [r for r in items if r.get("cat") == "inj" and r["ts"] > since]
            if pos == "G" and inj and not {"ret", "full"} & set(inj[-1].get("f") or ()):
                goalie_dfo[gid] = GOALIE_DFO_INJ_CAPS
                goalie_dfo_day[gid] = str(note_date(inj[-1]["ts"]))
    return goalie_dfo, goalie_dfo_day


def team_venues(goalie_games, week_games):
    """NHL team: {date: home?} for its games played (goalie logs) and this week's schedule (handoff 500)."""
    venue = {}
    for g in goalie_games:
        if g.get("home") is not None:
            venue.setdefault(g["team"], {})[g["date"][:10]] = g["home"]
    for team, gs in week_games.items():
        for d, _, home in gs:
            venue.setdefault(team, {})[d] = home
    return venue



def dfo_pick_is_backup(who, roster, starts):
    """Daily Faceoff's pick is not his team's leader in the last 10 starts: another goalie on the roster has more of them
    (handoff 922). Tied or no starts yet: not a backup."""
    seq = [gid for _, gid in starts][-10:]
    if not seq:
        return False
    mine = sum(x == who for x in seq)
    return any(sum(x == pid for x in seq) > mine for pid, _, pos in roster if pos == "G" and pid != who)

def add_ratings(players, espn_season, today, monday, starters=(), odds=None, injuries=None, weeks=1, reschedule=None,
                dfo_news=None, winners=None, relineup=None, info=None, starts=None, prev_games=None):
    """Add Claude Rating fields to each player dict from fetch.py (in place).

    prev_games: the last published Predicted winners games (fetch.previous_winners); their home win chance prices a
    scoring forward's later games (handoff 918), with team strength as the fallback.

    starters: Daily Faceoff starting-goalie pages (leads.fetch_starters) for today and later this week.
    odds: today's betting lines (leads.fetch_odds); they price tonight's goalie starts (research section 30).
    injuries: ESPN's injury notes (leads.fetch_injuries); a long absence takes a skater's week to 0 (findings section 58).
    reschedule(p, nhl team): fetch.py's, gives a player his NHL team's games: one ESPN lists as 'FA' (findings 230), or one
    the NHL moved before ESPN did (handoff 501).
    dfo_news: Daily Faceoff injury and roster-move news (leads.fetch_news), for the Season rating (findings 360 (1)).
    winners: if given, filled with {"games": [...]}: the week's NHL games with each one's win chance (findings 450)."""
    notes = {i["athlete_id"]: i for i in injuries or [] if i.get("athlete_id")}
    now_utc = utcnow()
    if dfo_news and (dfo_news.get("fetched") or "") < (now_utc - timedelta(days=NEWS_STALE_DAYS)).strftime("%Y-%m-%dT%H:%MZ"):
        dfo_news = None
    flagged = recently_flagged(today)  # read before this run rewrites the log
    tagged_lately = recently_tagged(today)
    game_win = {}  # (date, team, opponent, home) -> the last Predicted winners run's win chance for a game not yet started
    for g in prev_games or []:
        if g.get("p_home") is not None and not g.get("started") and g.get("date") and g.get("home") and g.get("away"):
            game_win[(g["date"], g["home"], g["away"], True)] = g["p_home"]
            game_win[(g["date"], g["away"], g["home"], False)] = 1 - g["p_home"]
    dtd_days = dtd_flag_days(today)
    stored_notes = load_injury_notes()
    s = requests.Session()
    if hasattr(s, "mount"):  # enough pooled connections for the loads below running side by side
        s.mount("https://", requests.adapters.HTTPAdapter(pool_maxsize=32))
    season, prev_season = season_ids(espn_season)
    model = Model()
    week_end = (monday + timedelta(days=7)).isoformat()  # sched covers 2 weeks in a playoff round
    week_games, week_starts, week_results, team_names = {}, {}, {}, {}
    bios = {}  # {id: (birth, draft, first season)}, filled by load_birthdates for the boosted models
    # the feeds don't depend on each other: load them side by side (each still loads as it did one by one)
    games, goalie_games, prev, prev2, prev_goalies, xg_now, xg_prev, births, sched, strength, prev_pct, xgd, opp_ga, g_starts3 = pmap(lambda f: f(), [
        lambda: load_skater_games(s, season, today),
        lambda: load_goalie_games(s, season, today),
        lambda: load_prev_season(s, prev_season),
        lambda: load_prev_season(s, prev_season - 10001),  # two seasons ago, a ridge input (findings 310 (4))
        lambda: load_prev_goalie_season(s, prev_season),
        lambda: load_xg(s, season // 10000),
        lambda: load_xg(s, prev_season // 10000),
        lambda: load_birthdates(s, (season, prev_season), bios),
        lambda: week_schedule(s, monday, week_games, weeks, week_starts, week_results, team_names),
        lambda: team_strength(s, prev_season),
        lambda: prev_points_pct(s, prev_season),
        lambda: team_xgd(s, season // 10000) if winners is not None else {},
        lambda: opp_last_ga(s, prev_season),
        lambda: load_goalie_starts(s, (prev_season, prev_season - 10001, prev_season - 20002)),  # handoff 641
    ], workers=4)
    prev_gs = {gid: t[0] for gid, t in prev_goalies.items()}
    save_pcts = shrunk_save_pcts(goalie_games, prev_goalies)
    opp_str, nonwins = opponent_strength(goalie_games, prev_pct), nonwin_streaks(goalie_games)
    forms = team_form(goalie_games)  # streaks and last margin, for the lineup shifts (handoffs 340-342)

    team_games, starts_by_team, last_start, start_wins, team_dates = team_history(goalie_games)

    all_starts = starts or {}  # its own name: the goalie loop below reuses `starts` for a float

    def last_game_start(gl):
        """His last game's start (UTC ISO), for "news newer than his last game": this week's schedule, else fetch's every-game
        starts, else 23:00 UTC on its date. This week's schedule alone missed a game last week, so on Mondays stale Daily
        Faceoff items still capped healthy regulars who had played since (handoff 955, findings 5119: Sergachev, Horvat)."""
        if not gl:
            return None
        k = (gl[-1]["team"], gl[-1]["date"][:10])
        return week_starts.get(k) or all_starts.get(k) or f"{k[1]}T23:00:00Z"
    # Daily Faceoff lines count for the next game unless posted before the last game in the history loaded here, not the
    # last game that started 4+ hours ago: overnight the NHL posts last night's stats late (findings 543, handoff 752)
    if relineup is not None:
        relineup({t: week_starts.get((t, d)) or (starts or {}).get((t, d)) or f"{d}T23:00:00Z" for t, d in ((t, max(ds)) for t, ds in team_dates.items())})
    if info is not None:  # last night's finished games not yet in the history, for the overnight banner (handoff 753)
        last = history_end(today).isoformat()
        info["stats_missing"] = sum(1 for (home, d), r in week_results.items() if d == last
                                    and r.get("state") in winners_model.FINAL_STATES and d not in team_dates.get(home, ()))
    relief, movers, pulled = goalie_flags(goalie_games, team_games)
    scratches = load_scratches(s, {tg[-1] for tg in team_games.values() if tg})
    tried = {tg[-1] for tg in team_games.values() if tg}

    def scratch_list(gid):  # older games' lists, read only when a player just back needs them (findings 168)
        if gid not in tried:
            tried.add(gid)
            scratches.update(load_scratches(s, {gid}))
        return scratches.get(gid)
    base = model.g["points_per_start"]
    own, prior, pps, pps_season, league_pps = goalie_points_per_start(goalie_games, prev_goalies, base, g_starts3)
    by_player = {}
    for g in sorted(games, key=lambda g: g["date"]):
        by_player.setdefault(g["id"], []).append(g)
    context = lineup_context(by_player, team_games)  # who missed each team's last game (findings 320 (1))
    left_teammates = left_early_teammates(by_player, team_games)  # for the scratches who fill in (handoff 352)
    fewest = lowest_toi(by_player, team_games)  # for the depth skaters' minutes rank (handoff 360)
    fill_back = fillins_back(by_player, team_games)  # fill-ins whose regular is just back (handoff 713)
    # the older scratch lists that players just back ask scratch_list for, read side by side now rather than one by one in
    # the loop below (about 30 calls, 8 s; speed audit, Oct 12 2026)
    want = scratch_lists_wanted(by_player, team_games) - tried
    tried |= want
    scratches.update(load_scratches(s, want))

    index = name_index(by_player, prev, goalie_games)
    rosters = {}
    # every team with a game this week or this season: one with no game this week keeps its goalies' Season (findings 230)
    teams = sorted(set(sched) | set(team_games))
    for team, r in zip(teams, pmap(lambda t: roster(s, t, goalie_games), teams)):
        rosters[team] = r
        for pid, name, pos in rosters[team]:
            known = index.get(norm(name), {})
            if pid not in known or known[pid][0] is None:
                index.setdefault(norm(name), {})[pid] = (team, pos)
    dfo_news = key_news_by_name(dfo_news, index, rosters)  # items with no player id (handoff 870)
    on_roster = {pid for r in rosters.values() for pid, _, _ in r}
    # missed all or most of last season (Barkov): the season before instead of a newcomer's prior, for players on a current
    # NHL roster or with games this season, so retired players don't come back (findings 216)
    # the boosted Season models (findings 360 (3)-(4)) read last season as it was, before the stand-in below
    boost_dress, boost_fpg, boost_week = season_boost.load("dress"), season_boost.load("fpg"), season_boost.load("week")
    boost_x = season_boost.features(by_player, team_games, prev, prev2, bios, xg_prev, season, today, SEASON_GAMES) \
        if boost_dress or boost_fpg or boost_week else {}
    if boost_week:  # the Week model also reads his latest Daily Faceoff injury item (handoff 413)
        for pid, x in boost_x.items():
            gl_ = by_player.get(pid) or []
            x.update(season_boost.news_inputs(((dfo_news or {}).get("injuries") or {}).get(str(pid)),
                                              max(g["date"] for g in gl_) if gl_ else None, now_utc))
    teammates = teammate_inputs(by_player, team_games, boost_x, boost_week)  # the forecast ridges' (handoff 678)
    missed = {pid for pid in on_roster | set(by_player) if (prev.get(pid) or {}).get("gp", 0) < PREV_MIN_GP}
    prev3 = {}
    if missed:
        older = prev2
        label = f"{(prev_season - 10001) // 10000}-{str((prev_season - 10001) % 100).zfill(2)}"  # 20242025 -> 2024-25 (findings 234)
        prev.update({pid: dict(older[pid], season_label=label) for pid in missed if (older.get(pid) or {}).get("gp", 0) >= PREV_MIN_GP})
        # a player whose "last season" is the one before (missed last season): his two-seasons-ago input is three seasons back,
        # as in training (findings 291 (4))
        prev3 = load_prev_season(s, prev_season - 20002) if any(v.get("season_label") for v in prev.values()) else {}
        # ... and his MoneyPuck inputs come from that same season, so goals and xG describe one season as in training
        swapped = [pid for pid in missed if (prev.get(pid) or {}).get("season_label")]
        if swapped:
            xg_older = load_xg(s, prev_season // 10000 - 1)
            for pid in swapped:
                xg_prev[pid] = xg_older.get(pid)

    def name_match(p):
        team = ESPN_TO_NHL.get(p["team"], p["team"])
        cands = index.get(norm(p["name"]), {}) or nickname_cands(index, p["name"], team)
        if not cands:
            return None
        grp = pos_group(p["pos"])
        same = [pid for pid, (t, _) in cands.items() if t == team]
        if len(same) > 1:  # teammates with one name (Vancouver's two Elias Petterssons): the position decides (findings 112)
            same = [pid for pid in same if pos_group(cands[pid][1]) == grp]
        if len(same) == 1:
            return same[0]
        pos_ok = [pid for pid, (_, pos) in cands.items() if pos_group(pos) == grp] \
            or [pid for pid, (_, pos) in cands.items() if (pos == "G") == (grp == "G")]  # a forward ESPN lists at D, or the reverse
        return pos_ok[0] if len(pos_ok) == 1 else None

    # an unsigned ESPN free agent with a rostered player's name (the other Matt Murray) isn't that player (findings 241 (4))
    claimed = {name_match(q) for q in players if q.get("team") != "FA"} - {None}

    fa_starter = {}  # ESPN id -> 'unmatched:<name>' key of a confirmed starter the NHL data doesn't have yet (handoff 819)

    def match(p):
        if p["id"] in fa_starter:
            return fa_starter[p["id"]]
        pid = name_match(p)
        return None if p.get("team") == "FA" and pid in claimed else pid

    # Daily Faceoff confirmed starters (research section 7: worth about a third of a streamed goalie's points)
    confirmed, tonight, likely = dfo_starters(starters, index, rosters, today)
    # a confirmed starter on no NHL roster yet (Brossoit for ANA, Nov 1): his ESPN row takes the confirmed start (a free
    # agent's row plays that team's games), so the team's night still sums to 1 (handoff 819). He stays unmatched (no NHL id)
    for team, by_d in sorted(confirmed.items()):
        for key in sorted({k for k in by_d.values() if isinstance(k, str) and k.startswith("unmatched:")}):
            # his ESPN row: on that team already (ESPN caught up first, Brossoit by 10 AM), or a free agent we can move
            rows = [q for q in players if q["pos"] == "G" and norm(q["name"]) == norm(key[len("unmatched:"):])
                    and q["id"] not in fa_starter and name_match(q) is None
                    and (ESPN_TO_NHL.get(q["team"], q["team"]) == team or (q.get("team") == "FA" and reschedule))]
            if len(rows) == 1:
                fa_starter[rows[0]["id"]] = key
                if rows[0].get("team") == "FA":
                    reschedule(rows[0], team)
    # ESPN lists him as a free agent ('FA') but he has played this season and an NHL roster has him: his team's games
    # (Bunting, findings 230)
    roster_team = {pid: team for team, r in rosters.items() for pid, _, _ in r}
    played_for = {}  # (date, team) of every NHL game this season, skaters' and goalies'
    for pid, gl in by_player.items():
        played_for.setdefault(pid, []).extend((g["date"][:10], g["team"]) for g in gl)
    for g in goalie_games:
        played_for.setdefault(g["id"], []).append((g["date"][:10], g["team"]))
    for p in players:
        if not reschedule:
            break
        pid = match(p)
        if p.get("team") == "FA":
            # a goalie needs no game yet: an NHL roster's goalies share its starts (Soderblom, Nov 9: 0.77 starts, 0 games)
            if roster_team.get(pid) and (pid in by_player or p["pos"] == "G"):
                reschedule(p, roster_team[pid])
        elif pid in played_for and p.get("team") != "FA" and p.get("owner") != "waivers":
            # the NHL moved him before ESPN did: his latest game is for a new team, after games for the one ESPN lists.
            # He plays the new team's games from now on (handoff 501)
            espn = ESPN_TO_NHL.get(p["team"], p["team"])
            last = max(played_for[pid])[1]
            if last != espn and any(t == espn for _, t in played_for[pid]) and roster_team.get(pid, last) == last:
                reschedule(p, last)
    # Daily Faceoff Trade news before ESPN or the NHL roster move him: the new team's games at once, his first one capped
    # by the hours from the news to its puck (handoff 877)
    trade_cap = {}
    for p in players:
        pid = match(p) if p["pos"] != "G" and p.get("owner") != "waivers" else None
        tr = ((dfo_news or {}).get("trades") or {}).get(str(pid)) if pid else None
        ts = parse_utc(tr.get("ts")) if tr else None
        if not tr or ts is None or now_utc - ts > timedelta(days=TRADE_DAYS) or tr["team"] not in sched:
            continue
        if not any(t == tr["team"] for d, t in played_for.get(pid, []) if d >= ts.astimezone(ET).date().isoformat()):
            if ESPN_TO_NHL.get(p["team"], p["team"]) != tr["team"] and reschedule:
                reschedule(p, tr["team"])
            nxt = next((d for d in sched.get(tr["team"], []) if (parse_utc(week_starts.get((tr["team"], d))) or now_utc) > now_utc), None)
            t0 = parse_utc(week_starts.get((tr["team"], nxt))) if nxt else None
            if t0 is not None:
                cap = next((c for h, c in TRADE_CAPS if (t0 - ts).total_seconds() / 3600 < h), None)
                if cap is not None:
                    trade_cap[p["id"]] = cap
    # a goalie ESPN lists on another team than the NHL roster's (no game for the new one yet): his starts come from the
    # team whose games he is given, so his starts never outnumber his games (handoff 501: P3, G1 and G6 blocked publishing)
    for p in players:
        pid = match(p) if p["pos"] == "G" and p.get("team") != "FA" else None
        espn = ESPN_TO_NHL.get(p["team"], p["team"]) if pid else None
        if pid and roster_team.get(pid) and roster_team[pid] != espn and espn in (set(sched) | set(team_games)):
            entry = next(e for e in rosters[roster_team[pid]] if e[0] == pid)
            rosters[roster_team[pid]] = [e for e in rosters[roster_team[pid]] if e[0] != pid]
            rosters.setdefault(espn, []).append(entry)
            roster_team[pid] = espn
    # a bare status word ('ir') in place of ESPN's real note: the last real note, if it still applies (findings 236)
    pid_of = {p["id"]: match(p) for p in players}
    goalie_dates = {}
    for g in goalie_games:
        goalie_dates.setdefault(g["id"], []).append((g["date"][:10], g["team"]))

    def played_since(aid, when):
        """He dressed for a game after the note at when: a later ET date, or that date with a start after the note
        (findings 241 (5): a note posted during a game he played isn't thrown away)."""
        pid, t = pid_of.get(aid), parse_utc(when)
        if not (pid and t):
            return False
        day = t.astimezone(ET).date().isoformat()
        return any(game_after(t, day, g["date"][:10], week_starts.get((g["team"], g["date"][:10])) or all_starts.get((g["team"], g["date"][:10])))
                   for g in by_player.get(pid, [])) \
            or any(game_after(t, day, d, week_starts.get((tm, d)) or all_starts.get((tm, d))) for d, tm in goalie_dates.get(pid, []))
    stale_susp = set()  # ESPN ids whose suspension tag is stale (handoff 965)
    late_caps = {}  # ESPN id -> tonight's cap on an afternoon run, ESPN OUT or IR (handoff 967)
    carried = carry_injury_notes(notes, stored_notes, {p["id"]: p.get("injury") for p in players}, played_since, today)
    if carried:
        print(f"Kept the last real injury note for {len(carried)} players whose note is a bare status word or missing from the feed")
    goalie_inj, goalie_gone, goalie_lift = {}, set(), {}
    for p in players:
        if p["pos"] == "G" and p.get("injury") in INJURY_DRESS:
            pid = match(p)
            if pid:
                goalie_inj[pid] = INJURY_DRESS[p["injury"]]
                if p["id"] in notes and injury_note(notes[p["id"]], today)["season"]:
                    goalie_gone.add(pid)
                item = ((dfo_news or {}).get("injuries") or {}).get(str(pid)) or {}
                ts = parse_utc(item.get("ts"))
                if goalie_inj[pid] == 0 and p["injury"] in ("OUT", "INJURY_RESERVE") and pid not in goalie_gone \
                        and item.get("gp") and ts and timedelta(0) <= now_utc - ts <= timedelta(days=GOALIE_NEWS_DAYS):
                    goalie_lift[pid] = GOALIE_NEWS_LIFT
                elif p["injury"] == "DAY_TO_DAY":
                    goalie_lift[pid] = GOALIE_DTD_FACTORS  # handoff 883
                elif p["injury"] in GOALIE_NO_NEWS_FACTORS and pid not in goalie_gone:
                    goalie_lift[pid] = GOALIE_NO_NEWS_FACTORS[p["injury"]]  # handoff 896
    g_news = goalie_news_moves(dfo_news, rosters, sched, starts_by_team, today, now_utc, week_starts)
    for p in players:  # ESPN cleared him in the last 7 days and he has not started since (handoff 884)
        pid = match(p) if p["pos"] == "G" and not p.get("injury") and p["id"] in flagged else None
        if pid and (today - date.fromisoformat(flagged[p["id"]])).days <= CLEARED_G_DAYS \
                and max((d for d, _ in goalie_dates.get(pid, [])), default="") < flagged[p["id"]]:
            team = next((t for t, r in rosters.items() if any(q == pid for q, _, _ in r)), None)
            if team:
                g_news.setdefault(team, {}).setdefault("floors", {})[pid] = CLEARED_G_FLOORS
    for gid, item in sorted(((dfo_news or {}).get("goalie-start") or {}).items()):  # a later game named (handoff 874)
        team = next((t for t, r in rosters.items() if any(str(q) == gid for q, _, _ in r)), None)
        ts = parse_utc(item.get("ts"))
        if not team or ts is None or now_utc - ts > timedelta(days=NAMED_START_DAYS):
            continue
        day0 = ts.astimezone(ET).date()
        d = next((d for d in sched.get(team, []) if d >= today.isoformat() and date.fromisoformat(d) >= day0
                  and (date.fromisoformat(d) - day0).days <= 6
                  and WEEKDAYS[date.fromisoformat(d).weekday()] == item.get("day")), None)
        if d and d not in (confirmed.get(team) or {}) and d not in (likely.get(team) or {}):
            likely.setdefault(team, {})[d] = int(gid)
    dfo_pick = {}  # Daily Faceoff's unconfirmed projected starter tonight, by hours to the puck (handoff 849)
    for team, (who, status) in tonight.items():
        puck = parse_utc(week_starts.get((team, today.isoformat())))
        if isinstance(who, int) and status not in ("Confirmed", "Likely") and puck is not None and puck > now_utc:
            hours = (puck - now_utc).total_seconds() / 3600
            backup = dfo_pick_is_backup(who, rosters.get(team, []), starts_by_team.get(team, []))  # handoffs 922, 923
            m = next(m for h, m in (DFO_PICK_BACKUP_ODDS if backup else DFO_PICK_ODDS) if hours >= h)
            prev_start = (starts_by_team.get(team) or [(None, None)])[-1][1]
            et_hour = now_utc.astimezone(ET).hour
            if et_hour < DFO_MORNING_HOUR and prev_start is not None:  # handoff 976
                m = round(m * math.exp(-DFO_MORNING_PICK_LOGIT if prev_start == who else DFO_MORNING_PICK_LOGIT), 2)
            elif et_hour < DFO_CHANGE_PICK_UNTIL and prev_start is not None and prev_start != who:  # handoffs 977, 978
                m = round(m * math.exp(DFO_MORNING_PICK_LOGIT), 2)
            dfo_pick[team] = (who, m, hours >= DFO_PICK_ODDS[0][0])  # 8 h+ out (handoff 925)
    goalie_dfo, goalie_dfo_day = goalie_dfo_cuts(dfo_news, rosters, goalie_dates, confirmed, today)
    goalie_exp, goalie_today, goalie_season, goalie_nights = {}, {}, {}, {}
    lines = line_win_probs(odds, today)
    g_ages = {gid: (today - b).days / 365.25 for gid, b in births.items() if b}  # the goalies' age cut (handoff 640)
    # every team, not just those with a game this week: no game this week keeps the Season rating (findings 230)
    for team in sorted(set(sched) | set(team_games)):
        dates = sched.get(team, [])
        roster_g = [pid for pid, _, pos in rosters.get(team, []) if pos == "G"]
        tod, sea, nights = {}, {}, {}
        exp = goalie_starts(model, team, roster_g, starts_by_team, prev_gs, dates, today, confirmed.get(team), tod, sea, goalie_inj,
                            last_start.get(team), movers, relief.get(team, ()), goalie_gone, nights, save_pcts, pulled,
                            {d for d, _, home in week_games.get(team, []) if not home},
                            {d: opp_str.get(o, 0.0) for d, o, _ in week_games.get(team, [])}, nonwins, start_wins.get(team, []),
                            likely.get(team), g_ages, max(SEASON_GAMES - len(team_games.get(team, [])), 0), goalie_dfo,
                            {gid for gid, t in prev_goalies.items() if t[0] and t[4] and t[4] != team}, inj_lift=goalie_lift,
                            g_news=g_news.get(team), dfo_pick=dfo_pick.get(team))  # handoffs 731, 869, 878, 883, 884, 894, 849
        # a goalie gets his numbers from the team whose roster lists him, not whichever team ran last (findings 160)
        mine = set(roster_g) | set((confirmed.get(team) or {}).values())
        # (decided once: deciding per output let the first one claim the goalie and dropped his Season, findings 230)
        kept = {gid for gid in set(exp) | set(sea) if (gid in mine if roster_g else gid not in goalie_exp)}
        for src, dst in ((nights, goalie_nights), (exp, goalie_exp), (tod, goalie_today), (sea, goalie_season)):
            dst.update({gid: v for gid, v in src.items() if gid in kept})
    if info is not None:  # starts held by NHL-roster goalies ESPN doesn't list (a call-up), so G5 can sum each team-night
        # (a row ESPN lists as a free agent isn't on a team's nights either; handoff 819)
        listed = {pid for p in players if p["pos"] == "G" and p.get("team") != "FA" for pid in (pid_of.get(p["id"]),) if pid}
        unmatched_team = {k: t for t, by_d in confirmed.items() for k in by_d.values() if str(k).startswith("unmatched:")}
        unlisted = {}
        for gid, by_d in goalie_nights.items():
            home = roster_team.get(gid) or unmatched_team.get(gid)
            if gid not in listed and home:
                for d, q in by_d.items():
                    t = unlisted.setdefault(home, {})
                    t[d] = round(t.get(d, 0.0) + q, 2)
        info["g_unlisted"] = unlisted

    unmatched = 0
    lineup = []  # skaters with games this season, for the lineup-slot step (findings 370)
    week_rows = []  # skaters' per-game Week chances by date, for the per-game lineup step (handoff 489)
    venue = team_venues(goalie_games, week_games)
    drift_rows = []  # every skater's Season FP/G, for the league-wide scoring drift (handoff 405)
    season_open = min((g["date"] for g in games), default=None)
    injury_log = []
    shift_cache, pbp_cache = {}, {}  # NHL shift charts and injury stoppages read this run, by game (handoffs 851, 855)
    dressed_last = set()  # ESPN ids of skaters who dressed their team's last game (handoff 928)
    for p in players:
        pid = match(p)
        if pid is None:
            unmatched += 1
        inj = INJURY_DRESS.get(p.get("injury") or "", 1.0)
        why = {}
        sat_last, rust = False, None
        if p["pos"] == "G":
            team = ESPN_TO_NHL.get(p["team"], p["team"])
            starts = goalie_exp.get(pid, 0.0) if pid else 0.0
            seq = [gid for _, gid in starts_by_team.get(team, [])][-10:]
            why = {"exp_starts": round(starts, 2), "team_games": p["games_left"],
                   "share10": round(sum(x == pid for x in seq) / len(seq), 2) if seq and pid else None,
                   "n10": len(seq)}  # the team may have played fewer than 10 (findings 232)
            if team in tonight and pid:
                who, status = tonight[team]
                why["tonight"] = {"starting": who == pid, "status": status or "Unconfirmed"}
                if team in dfo_pick:
                    why["tonight"]["odds"] = dfo_pick[team][1]
            # tonight's game already started: its start is no longer ahead (findings 178)
            started = game_started(p)
            # or he's on waivers until a later day, so today's game isn't his: its start comes off before the waiver
            # scaling below (a confirmed starter on waivers put his team's goalies above its games)
            started = started or (p.get("owner") == "waivers" and not p.get("today_start") and today.isoformat() in sched.get(team, []))
            if started:
                starts = max(0.0, starts - goalie_today.get(pid, 0.0)) if pid else 0.0
            # on waivers he misses his team's games before he clears (findings 122): keep that share of the starts
            left_dates = [d for d in sched.get(team, []) if d > today.isoformat() or (d == today.isoformat() and not started)]
            team_left = len(left_dates)
            if not left_dates:  # no team games ahead (a free-agent row nothing could reschedule): no starts ahead
                starts = 0.0
                why["exp_starts"] = 0.0
            # on waivers, only the nights after he clears are his (handoff 492)
            playable = (set(left_dates[max(team_left - p["games_left"], 0):]) if p["games_left"] else set()) \
                if p.get("owner") == "waivers" else None
            if playable is not None and team_left > p["games_left"]:
                # his share of the starts on those nights, by each night's start chance
                by_night = goalie_nights.get(pid, {}) if pid else {}
                total = sum(by_night.get(d, 0.0) for d in left_dates)
                starts *= (sum(by_night.get(d, 0.0) for d in playable) / total) if total > 0 else p["games_left"] / team_left
            # dropped after today's first puck: his team keeps him only until ESPN's overnight rollover (findings 241 (3))
            if p.get("pending_drop"):
                starts = min(starts, goalie_today.get(pid, 0.0) if pid and p["games_left"] else 0.0)
            fpg = pps.get(pid, prior.get(pid, base)) if pid else base
            why["own_pps"] = round(fpg, 2)  # his own, before tonight's line and the schedule (findings 232)
            # changed teams since last season: the last-season part of his Season pts/start moves by the teams' points% gap
            # (findings 330 (5))
            old_team = prev_goalies[pid][4] if pid in prior else None
            fpg_own_s = pps_season.get(pid, prior.get(pid, base)) if pid else base  # handoff 641
            if old_team and old_team != team and old_team in prev_pct and team in prev_pct:
                fpg_s = fpg_own_s + MOVER_PPS_BETA * (prev_pct[team] - prev_pct[old_team]) * PPS_PRIOR / (own.get(pid, (0.0, 0))[1] + PPS_PRIOR)
                why["mover_pps"] = round(fpg_s, 2)
            else:
                fpg_s = fpg_own_s
            raw_season = goalie_season.get(pid, 0.0) * fpg_s if pid else 0.0
            if pid:
                why["g_season_share"] = round(goalie_season.get(pid, 0.0), 2)  # for the page's Season line (handoff 605)
                # the news cut his starts: not when ESPN has him at 0 (695), nor when no healthy partner without the news takes them (699)
                if pid in goalie_dfo_day and goalie_inj.get(pid, 1.0) > 0 and any(
                        g != pid and g not in goalie_dfo and goalie_inj.get(g, 1.0) > 0
                        for g, _, pos in rosters.get(roster_team.get(pid, team), []) if pos == "G"):
                    why["dfo_inj"] = goalie_dfo_day[pid]
                if pid in goalie_lift:
                    why["g_news_lift"] = True  # injured, with positive Daily Faceoff news: some starts back (handoff 869)
                why["season_pps"] = round(fpg_s, 2)  # the Season's pts/start (handoff 641)
            season = GOALIE_SEASON_SCALE[0] + GOALIE_SEASON_SCALE[1] * raw_season if raw_season > 0 else 0.0
            # Proj GP: NHL starts so far + his share of his team's starts still to play (the Season rating's share)
            proj_gp = (own.get(pid, [0, 0])[1] if pid else 0) \
                + (goalie_season.get(pid, 0.0) if pid else 0.0) * max(SEASON_GAMES - len(team_games.get(team, [])), 0)
            # start chance per game from today, for the page's open-slot count (findings 236)
            p["cr_g_nights"] = {d: round(q, 2) for d, q in sorted(goalie_nights.get(pid, {}).items())
                                if (not p.get("pending_drop") or d <= today.isoformat()) and (playable is None or d in playable)} if pid else {}
            # this week's starts: 0.4 of his gap to the league rate, then the line or the schedule (findings 231 (8))
            fpg = league_pps + WEEK_PPS_KEEP * (fpg - league_pps)
            # tonight's game priced by the betting line: that + 3.0 x (win probability - 0.5) per start
            p_today = min(goalie_today.get(pid, 0.0), starts) if pid and not started else 0.0
            if team in lines and p_today > 0 and starts > 0:
                line_pps = fpg + LINE_PPS_SLOPE * (lines[team] - 0.5)
                why["line"] = {"win_prob": round(lines[team], 2), "pps": round(line_pps, 2)}
                fpg = ((starts - p_today) * fpg + p_today * line_pps) / starts
            # the rest of the week's starts, with no line yet, priced by team strength and home ice (findings section 70)
            lined = team in lines and p_today > 0
            rest = [(d, opp, home) for d, opp, home in week_games.get(team, [])
                    if d > today.isoformat() or (d == today.isoformat() and not lined and not started)]
            # each start's win chance from the last Predicted winners run (handoff 919), else team strength and home ice
            chances = [game_win[(d, team, opp, bool(home))] if (d, team, opp, bool(home)) in game_win
                       else model_win_prob(strength[team], strength.get(opp, 0.0), home) if strength and team in strength else None
                       for d, opp, home in rest]
            chances = [c for c in chances if c is not None]
            if chances and starts > 0:
                bonus = sum(WEEK_SCHED_SLOPE * (c - 0.5) for c in chances) / len(chances)
                fpg += (starts - (p_today if lined else 0.0)) * bonus / starts
                why["sched"] = round(bonus, 2)
            why["gs"] = own.get(pid, [0, 0])[1] if pid else None
            # ESPN's games-started count can lag a start its points already include (findings 182): the ESPN columns
            # (This yr/G, Proj/G, ESPN week) use NHL starts, with fetch.py's blend toward ESPN's projection
            if pid in own and own[pid][1]:
                gfp, gs = own[pid]
                p["gp"], p["cur_ppg"] = gs, round(gfp / gs, 2)
                prior_ppg = p.get("proj_ppg") if p.get("proj_ppg") is not None else p.get("last_ppg")
                w = min(gs, 20) / 20 * 0.6
                p["ppg"] = round(p["cur_ppg"] * w + prior_ppg * (1 - w), 2) if prior_ppg is not None else p["cur_ppg"]
            why["p_today"] = round(goalie_today.get(pid, 0.0), 2) if pid and not started else 0.0  # chance he starts tonight (stream card)
            # ... and before his game started: the page's open-G count keeps using it once he's in net (findings 213)
            why["p_today_pre"] = round(goalie_today.get(pid, 0.0), 2) if pid else 0.0
            why["exp_starts"] = round(starts, 2)  # after tonight's start, waivers and news (findings 182)
            exp_games = starts  # ESPN injury already applied in goalie_starts, where his starts go to his partner
            fpg *= GOALIE_WEEK_SCALE  # beside skaters' Week values (handoff 895)
            why["week_scale"] = GOALIE_WEEK_SCALE
            if "line" in why:
                why["line"]["pps"] = round(why["line"]["pps"] * GOALIE_WEEK_SCALE, 2)
            p_dress = None
        else:
            skip = 0  # his team's games ahead that aren't his (set below when his games are read)
            gl = by_player.get(pid, []) if pid else []
            espn_team = ESPN_TO_NHL.get(p["team"], p["team"])
            team = gl[-1]["team"] if gl else espn_team
            tg = team_games.get(team, [])
            # traded or claimed but yet to play for the new team (ESPN already lists it): his old team's games after his
            # last one aren't misses, so stop its schedule there; the new-team shift applies from game 0 (findings 159)
            traded = bool(gl) and espn_team != team and espn_team in team_games and gl[-1]["game"] in tg
            if traded:
                tg = tg[:tg.index(gl[-1]["game"]) + 1]
            # his "last season" is already the one before (missed last season): the season before that stands in (findings 291 (4))
            p2 = prev3.get(pid) if (prev.get(pid) or {}).get("season_label") else prev2.get(pid)
            age = (monday - births[pid]).days / 365.25 if pid in births else None
            f = skater_features(gl, prev.get(pid), xg_now.get(pid), xg_prev.get(pid), tg, is_d=p["pos"] == "D", p2=p2,
                                  context=context.get(pid), age=age)
            f.update(ux_features(f, "D" if p["pos"] == "D" else "F", model.sk.get("ux_means")), **teammates.get(pid, {}))
            # his team's games this Monday-Sunday week, an input of the Season's boosted ice-time forecasts (handoff 668)
            f["team_games"] = sum(d < week_end for d in sched.get(team, []))
            fpg = model.fpg(f) if pid else model.sk["replacement_fpg"]["D" if p["pos"] == "D" else "F"]
            fpg_s = model.fpg(f, season=True) if pid else fpg  # the Season rating's ridge (findings 320 (2))
            if pid and not gl and p2 and prev.get(pid):  # no game yet: the Week leans on both past seasons (handoff 429)
                fw = skater_features(gl, prev.get(pid), xg_now.get(pid), xg_prev.get(pid), tg, is_d=p["pos"] == "D", p2=p2,
                                     context=context.get(pid), age=age, two_season=True)
                fw.update(ux_features(fw, "D" if p["pos"] == "D" else "F", model.sk.get("ux_means")))
                fpg = model.fpg(fw)
            # opening games cut short: average with his points a game leaving those games out (findings 171)
            kept = short_opening(gl, prev.get(pid)) if pid else None
            if kept is not None:
                f2 = skater_features(kept, prev.get(pid), xg_now.get(pid) if kept else None, xg_prev.get(pid), tg,
                                     is_d=p["pos"] == "D", p2=p2, context=context.get(pid), age=age)
                f2.update(ux_features(f2, "D" if p["pos"] == "D" else "F", model.sk.get("ux_means")), team_games=f["team_games"],
                          **teammates.get(pid, {}))
                fpg = (fpg + model.fpg(f2)) / 2
                fpg_s = (fpg_s + model.fpg(f2, season=True)) / 2
            # with a new team since last season, and with one team this season: rated ~3.5% high (findings 230)
            last_team = (prev.get(pid) or {}).get("team") if pid else None
            if last_team and team in rosters and last_team != team and not traded and len({g["team"] for g in gl}) <= 1:
                fpg *= OFFSEASON_MOVER_MULT_WEEK
                fpg_s *= OFFSEASON_MOVER_MULT
            # a forward in his first 1-3 games back from 5+ missed team games: the Week's pts/game 4% lower (handoff 712)
            if pid and gl and p["pos"] != "D" and not traded:
                r_back, r_gap, r_k = back_gap(tg, {g["game"] for g in gl if g["team"] == team})
                if 1 <= r_back <= RETURN_FPG_GAMES and r_gap >= RETURN_GAP_GAMES and r_k > 0:
                    fpg *= RETURN_F_FPG_MULT
            # 0-3 games: part of the way to ESPN's preseason projection (handoff 429)
            early_w = next((w for top, w in EARLY_WEEK_ESPN if len(gl) <= top), 0.0) if pid else 0.0
            proj_pre = p.get("proj_ppg_pre", p.get("proj_ppg"))
            if early_w and proj_pre is not None:
                fpg += early_w * (proj_pre - fpg)
            # early season: opponents who leaked goals last season, faded as they play this season (handoff 504); off until
            # his team has played a game (handoff 506: the opening week was worse with it in all 6 seasons)
            opp_left = [o for d, o, _ in week_games.get(espn_team) or week_games.get(team, [])
                        if d > today.isoformat() or (d == today.isoformat() and not game_started(p))]
            opp_last, toi_chg = None, None
            if pid and tg and opp_ga and opp_left:
                opp_move = OPP_LAST_C * sum(OPP_LAST_K / (OPP_LAST_K + len(team_games.get(o, []))) * opp_ga.get(o, 0.0)
                                            for o in opp_left) / len(opp_left)
                fpg *= 1 + opp_move
                # for the details: how many more (fewer) goals a game this week's opponents allowed last season (handoff 508)
                opp_last = {"ga": round(sum(opp_ga.get(o, 0.0) for o in opp_left) / len(opp_left), 3), "move": round(opp_move, 3)}
            df_, base_dress, cap = None, None, 1.0
            if pid is None or (not gl and p["team"] == "FA"):  # not in NHL stats, or unsigned and yet to play (findings 216)
                p_dress = NOT_PLAYING_DRESS
            elif f["dressed3"] is None:  # team hasn't played yet
                p_dress = 0.9 if prev.get(pid) else 0.5
            else:
                df_ = dress_features(gl, team, tg, f, today) if model.dress_lr else None
                # the Week logistic reads dressed3/10 on its fit convention, old-team games kept (handoff 717); the
                # Season logistic reads df_w too (handoff 718)
                df_w = dress_features(gl, team, tg, {**f, **{f"dressed{n}": dressed_any_team(gl, tg, team_games, n) for n in (3, 10)}},
                                      today) if df_ and not traded else df_
                p_dress = base_dress = model.dress_logit(df_w) if df_ else model.dress(f["dressed3"], f["dressed10"])
                last = gl[-1]["date"] if gl else None
                idle = None if last is None else (today - date.fromisoformat(last)).days
                if len(tg) >= 3 and (idle is None or idle > IDLE_DAYS):
                    cap = NOT_PLAYING_DRESS if idle is None else idle_cap(idle)
                    p_dress = min(p_dress, cap)
            # missed his team's most recent game: the mid-week swap card's trigger (findings section 51)
            sat_last = bool(pid and tg and tg[-1] not in {g["game"] for g in gl})
            if gl and tg and not sat_last:
                dressed_last.add(p["id"])  # dressed his team's last game (handoff 928)
            # ESPN dropped his status within the week and he hasn't played since: a suspension served, an injury healed
            # flagged, and no game since: one who played through the flag and then sat isn't coming back (findings 183)
            # flagged the day of his last game counts only if he left that game early, hurt in it (findings 213)
            cleared = bool(pid) and not p.get("injury") and p["id"] in flagged and (not gl or sat_last) \
                and (not gl or gl[-1]["date"][:10] < flagged[p["id"]]
                     or (gl[-1]["date"][:10] == flagged[p["id"]] and bool(left_early_shifts(gl[-1]["toi"], f.get("std_toi")))))
            cleared_new = cleared and not gl and bool(tg)  # yet to play this season (findings 172)
            cleared_out = cleared and bool(gl)  # in season, still out (findings 173)
            mv = ((dfo_news or {}).get("roster-moves") or {}).get(str(pid)) if pid and not gl else None
            called_up = bool(mv and mv.get("up") and not mv.get("down") and not p.get("injury") and p["team"] != "FA"
                             and mv.get("ts", "") >= (now_utc - timedelta(days=RECALL_NEW_DAYS)).strftime("%Y-%m-%dT%H:%M"))
            if called_up:  # just called up, yet to play: about 1 game in 4, not the 0.10 for a player who isn't playing
                base_dress, cap, p_dress = None, 1.0, RECALL_NEW_DRESS
            elif cleared_new:
                base_dress, cap, p_dress = None, 1.0, CLEARED_NEW_DRESS
            elif cleared_out and base_dress is not None:
                cap = 1.0
                p_dress = dress_by_game(base_dress, 1, False, 1.0, CLEARED_LOGIT)[0]
            # sat it as a healthy scratch: on that game's scratch list; if the list can't be read, no ESPN injury status
            scratch = sat_last and not p.get("injury") and (pid in scratches[tg[-1]] if tg[-1] in scratches else True)
            comeback = 0.0 if sat_last or traded or not gl else comeback_logit(tg, {g["game"] for g in gl if g["team"] == team}, scratch_list, pid)  # his games for this team (716)
            # just traded or claimed: 1-3 games for his current team after games for another team this season
            run = next((k for k, g in enumerate(reversed(gl)) if g["team"] != gl[-1]["team"]), None) if gl else None
            new_team = traded or (not sat_last and run is not None and 1 <= run <= NEW_TEAM_GAMES)
            # dressed for the last game but barely played it, and ESPN hasn't flagged him yet (findings 165)
            early = () if sat_last or traded or not gl or p.get("injury") else left_early_shifts(gl[-1]["toi"], f.get("std_toi"))
            here = sum(g["team"] == gl[-1]["team"] for g in gl) if gl else 0
            new_team_season = 0 < here < len(gl) and here <= NEW_TEAM_SEASON_GAMES
            # Season rating: rest-of-season share of games he dresses (findings section 56), before ESPN's injury cap and news
            # season_share: a fixed share for a player yet to play, which the details name (findings 232)
            season_share, news_why, boost_q, news_out = None, [], None, None
            if df_ and model.season_lr:
                sx = season_dress_features(gl, team, tg, f, df_w, prev.get(pid), fpg_s, model.season_lr["markov"],
                                           played=len(team_games.get(team, [])))
                news_z, news_why = news_season_logit(dfo_news, pid, gl[-1]["date"] if gl else None, sx["os_k"], sx["gp_now"], now_utc)
                news_out = sx["os_k"]  # his team's games since his last one (check_data S4, handoff 842)
                # missed his team's last game with an ESPN status: ESPN's stated timeline or out-for-the-season note (658-659)
                tl = injury_note(notes[p["id"]], today) if sat_last and p.get("injury") and p["id"] in notes else None
                if tl and tl["season"]:
                    # on top of Daily Faceoff's season-ending term (handoff 841): 15 players flagged by both dressed 0.001 of the
                    # rest; fitted on top -2.96 (held out -2.39 to -2.97)
                    news_z += ESPN_SEASON_OUT
                elif tl and tl["days_left"] is not None:
                    news_z += SEASON_TIMELINE_C * min(max(tl["days_left"], 0) / 2.2 / max(SEASON_GAMES - len(team_games.get(team, [])), 1), 1)
                # still listed after playing his team's last game, from a note around that game (handoff 687)
                if gl and not sat_last and p.get("injury") in ("DAY_TO_DAY", "OUT", "INJURY_RESERVE") and p["id"] in notes:
                    n_ = notes[p["id"]]
                    nd_ = note_date(n_.get("date"))
                    if nd_ and nd_ >= date.fromisoformat(gl[-1]["date"][:10]) - timedelta(days=1) \
                            and not NOT_INJURY_NOTE.search(f"{n_.get('short') or ''} {n_.get('long') or ''}"):
                        news_z += LISTED_PLAYED_SEASON
                z = model.season_dress_logit(sx, NEW_TEAM_SEASON_LOGIT * new_team_season + LEFT_EARLY_SEASON_LOGIT * bool(early)
                                             + CLEARED_SEASON_LOGIT * cleared_out)
                # part of the way to the 16-season boosted share (findings 360 (3)); not for a skater ESPN lists on a team he
                # hasn't played for yet, whose inputs count his old team's games since the trade as absences (handoff 442)
                if boost_dress and pid in boost_x and not traded:
                    q = min(max(season_boost.predict(boost_dress, boost_x[pid]), 0.01), 0.99)
                    z += BOOST_DRESS_W * (math.log(q / (1 - q)) - z)
                    boost_q = q
                # a defenseman on the NHL scratch list for a streak early in the season comes back more (handoff 729); the
                # list also names injured players not on IR, and the lift was measured on them too (handoff 730)
                tgn = len(team_games.get(team, []))
                if p["pos"] == "D" and sat_last and not traded and tgn < SEASON_SCRATCH_D_GAMES:
                    k = scratch_streak(tg, {g["game"] for g in gl if g["team"] == team}, scratch_list, pid)
                    news_z += SEASON_SCRATCH_D_LOGIT * min(k, 5) / 5 * max(1 - tgn / SEASON_SCRATCH_D_GAMES, 0)
                season = rest_share = 1 / (1 + math.exp(-(z + news_z)))
                season *= fpg_s
            elif cleared_new:
                season_share = CLEARED_NEW_SEASON * UNPLAYED_NOTED_MULT[unplayed_cell(len(team_games.get(team, [])))]
            elif not gl and pid and p.get("injury") in ("DAY_TO_DAY", "OUT", "INJURY_RESERVE", "SUSPENSION"):
                # hurt or suspended before playing this season: such regulars dress for ~41% of the rest, not the idle cap's
                # 10% (findings 74; suspensions take the short-injury share, findings 118)
                pre = injury_note(notes[p["id"]], today) if p["id"] in notes else None
                season_share = PRESEASON_INJURED["season" if pre and pre["season"] else "long" if pre and pre["long"] else "short"] \
                    * UNPLAYED_NOTED_MULT[unplayed_cell(len(team_games.get(team, [])))]
            elif not gl and pid in on_roster and tg and not p.get("injury") \
                    and unplayed_share((prev.get(pid) or {}).get("gp", 0), len(tg)) is not None:
                # games last season, on a current NHL roster (so not retired or overseas), yet to play while his team has:
                # his share falls the longer that lasts (findings 118, 350 (1), (4))
                season_share = unplayed_share(prev[pid]["gp"], len(tg))
            else:
                season, rest_share = fpg_s * p_dress, p_dress
            if season_share is not None:
                season, rest_share = fpg_s * season_share, season_share
            # Proj GP: NHL games so far + the Season share of his ESPN team's games still to play (his NHL team's for an ESPN
            # free agent with games, handoff 443)
            games_left_season = max(SEASON_GAMES - len(team_games.get(espn_team) or team_games.get(team, [])), 0)
            proj_gp = len(gl) + rest_share * games_left_season
            age_adj = season_age_adj(births.get(pid), today) if pid else 0.0
            if fpg_s > 0:
                season *= max(fpg_s + age_adj, 0.0) / fpg_s
            # ESPN's preseason projection pulls the Season FP/G, most at 0 games and fading by 40 (findings 360 (2))
            # ... and the 16-season boosted FP/G, most at 0 games and fading with GP (findings 360 (4)): both measured from
            # the same Season FP/G
            espn_w, boost_f = None, None
            if rest_share > 0:
                g = min(len(gl), 40) / 40
                fpg_t = season / rest_share
                shift = 0.0
                proj = p.get("proj_ppg_pre", p.get("proj_ppg"))  # his first-seen projection this season (handoff 445)
                if proj is not None:
                    espn_w = ESPN_PROJ_BLEND[0] + ESPN_PROJ_BLEND[1] * g + ESPN_PROJ_BLEND[2] * g * g
                    shift += (proj - fpg_t) * espn_w
                if boost_fpg and pid in boost_x:
                    boost_f = season_boost.predict(boost_fpg, boost_x[pid])
                    shift += (boost_f - fpg_t) * (BOOST_FPG_BLEND[0] + BOOST_FPG_BLEND[1] * g)
                # early season: ice time changed vs last season, shrunk while it rests on few games (handoff 507)
                pv = (prev.get(pid) or {}) if pid else {}
                # not after a game he left hurt, which isn't lost ice time (handoff 512); the change capped at 5 minutes
                if (1 <= len(gl) <= SEASON_TOI_CHG_GAMES and pv.get("toi") and (pv.get("gp") or 0) >= 10 and kept is None
                        and not early and not pv.get("season_label") and f.get("std_toi") is not None):
                    d_toi = min(max(f["std_toi"] - pv["toi"], -SEASON_TOI_CHG_CAP), SEASON_TOI_CHG_CAP)
                    toi_chg = SEASON_TOI_CHG_C * d_toi * len(gl) / (len(gl) + 3) \
                        * (SEASON_TOI_CHG_K / (SEASON_TOI_CHG_K + len(gl))) ** 3
                    shift += toi_chg
                season = rest_share * max(fpg_t + shift, 0.0)
            season_pts = season / rest_share if rest_share > 0 else None
            note = injury_note(notes[p["id"]], today) if p.get("injury") and p["id"] in notes else None
            if note and note["long_why"] == "unclear":  # only "unclear when he'll return": dressed 25-30% of games (audit5)
                note = {**note, "long": False, "long_why": None}
            long_caps = LONG_NOTE_CAPS.get(note.get("long_why")) if note and note["long"] else None
            inj = (max(long_caps) if long_caps else 0.0) if note and note["long"] else SKATER_INJURY_CAP.get(p.get("injury") or "", 1.0)
            # OUT for one named game that his team has since played: day-to-day, as ESPN has him by the next morning (findings 236)
            one_game_over = p.get("injury") == "OUT" and p["id"] in notes and not (note and note["long"]) \
                and one_game_out_over(notes[p["id"]], team_dates.get(team, ()),
                                      {d: st for (tm, d), st in week_starts.items() if tm == team})
            if one_game_over:
                inj = SKATER_INJURY_CAP["DAY_TO_DAY"]
            # ESPN's suspension tag left on after he has dressed since the note (live, else the last real one stored): the
            # suspension is over, no cap (handoff 965, findings 5367: Kaiser, tagged from Nov 22, dressed Nov 29-Dec 3 at 0;
            # Oct 9-Dec 3 played-since-tag 2 of 2 dressed, not 1 of 11)
            susp_stale = False
            if p.get("injury") == "SUSPENSION" and gl:
                sn = notes.get(p["id"])
                if not sn or PLACEHOLDER_NOTE.match(sn.get("short") or ""):
                    sn = stored_notes.get(str(p["id"])) or sn
                susp_stale = bool(sn and sn.get("date") and played_since(p["id"], str(sn["date"])))
                if susp_stale:
                    inj, long_caps = 1.0, None
                    stale_susp.add(p["id"])
            # per-game caps by days to the game (IR, handoff 629) or by games left to serve (suspension, handoff 631)
            game_caps = None
            if p.get("injury") == "INJURY_RESERVE" and not (note and note["long"]):
                inj = IR_DAY_CAPS[2]
                game_caps = "ir"
                # already back 1-3 games from 5+ missed, on full minutes: ESPN hasn't caught up (handoff 714)
                if gl and not sat_last and f.get("std_toi") and gl[-1]["toi"] / f["std_toi"] >= IR_RETURN_SHARE:
                    r_back, r_gap, r_k = back_gap(tg, {g["game"] for g in gl if g["team"] == team})
                    if 1 <= r_back <= RETURN_FPG_GAMES and r_gap >= RETURN_GAP_GAMES and r_k > 0:
                        inj, game_caps = IR_RETURN_CAP, None
            elif long_caps:
                game_caps = "long"
            elif p.get("injury") == "SUSPENSION" and not susp_stale and p["id"] in notes and p["games_left"]:
                game_caps = suspension_caps(notes[p["id"]], team_dates.get(team, ()), p["games_left"],
                                            {d: st for (tm, d), st in week_starts.items() if tm == team})
                # a long note with no stated length ("suspended indefinitely") keeps 0 (handoff 664)
                if game_caps is not None and note and note["long"] \
                        and not SUSP_LEN.search(f"{notes[p['id']].get('short') or ''} {notes[p['id']].get('long') or ''}"):
                    game_caps = None
                if game_caps is not None:
                    inj = 1.0
            short_shift = hurt_exit = None  # minutes his last shift ended before the game's last one, when it capped him (851, 855)
            if p.get("injury") in ("DAY_TO_DAY", "OUT") and gl and not sat_last and not (note and note["long"]) and f.get("std_toi"):
                share = gl[-1]["toi"] / f["std_toi"]
                if p["injury"] == "DAY_TO_DAY":
                    inj = next(c for top, c in DTD_PLAYED_CAPS if share < top)
                    # regular minutes, but his last shift ended early (handoff 851)
                    if share >= DTD_PLAYED_CAPS[0][0] and gl[-1].get("pim", 0) < SHIFT_EARLY_PIM and gl[-1].get("game"):
                        shift_gap = last_shift_gap(s, gl[-1]["game"], pid, shift_cache)
                        if shift_gap is not None and shift_gap >= SHIFT_EARLY_GAP:
                            inj, short_shift = min(inj, SHIFT_EARLY_CAP), round(shift_gap, 1)
                elif share < DTD_PLAYED_CAPS[0][0]:
                    inj = min(inj, OUT_LEFT_EARLY_CAP)
            # left his last game at an injury stoppage, no status or day-to-day (handoff 855); the lower of it and 851's cap wins
            if p.get("injury") in (None, "", "DAY_TO_DAY") and gl and not sat_last and f.get("std_toi") \
                    and gl[-1].get("pim", 0) < SHIFT_EARLY_PIM and gl[-1].get("game"):
                stop_cap, stop_gap = stoppage_exit_cap(s, gl[-1]["game"], pid, gl[-1]["toi"] / f["std_toi"], shift_cache, pbp_cache)
                if stop_cap is not None and stop_cap < inj:
                    inj, hurt_exit = stop_cap, round(stop_gap, 1)
            # a fresh illness note (handoff 676) or return words (677) lift the cap; IR's game today keeps its cap
            word_floor, return_words = None, False
            # behind a bare status word ('out'), his last real note while he hasn't played since, as the research read it
            wn = notes.get(p["id"])
            if wn and PLACEHOLDER_NOTE.match(wn.get("short") or ""):
                wn = stored_notes.get(str(p["id"]))
                wn = wn if wn and not played_since(p["id"], str(wn.get("date") or "")) else None
                # ... unless that note itself reads long ("unclear when" alone isn't long): as the research's not-long rows (audit6)
                wl = injury_note(wn, today) if wn else None
                wn = wn if wl and not (wl["long"] and wl["long_why"] != "unclear") else None
            if p.get("injury") in ("DAY_TO_DAY", "OUT", "INJURY_RESERVE") and wn and not (note and note["long"]):
                ill, return_words = note_words(wn)
                nd = note_date(wn.get("date"))
                word_floor = ILLNESS_CAP if ill and nd and (today - nd).days <= ILLNESS_DAYS else RETURN_CAP if return_words else None
                if word_floor is not None:
                    inj = max(inj, word_floor)
            if p.get("injury") in SKATER_INJURY_CAP:
                injury_log.append({"date": today.isoformat(), "espn_id": p["id"], "nhl_id": pid, "name": p["name"],
                                   "status": p["injury"], "long_note": bool(note and note["long"]),
                                   "p_dress_table": round(p_dress, 3), "p_dress": round(min(p_dress, inj), 3)})
            # Daily Faceoff news since his last game, per remaining game (handoffs 406-408)
            gn = p["games_left"]
            wk_dates = [d for d in sched.get(espn_team, []) if d >= today.isoformat()][-gn:] if gn else []
            wk_dates = (wk_dates + wk_dates[-1:] * gn)[:gn] if wk_dates else [today.isoformat()] * gn
            # his team's games still to start that don't count for him (a free agent's game tonight after the first puck, a
            # waiver player's games before he clears) keep their place in his per-game list, so his own games keep their
            # game numbers (hunt14/puck); they are cut out again below
            tonight_ahead = today.isoformat() in sched.get(espn_team, []) and \
                (parse_utc(week_starts.get((espn_team, today.isoformat()))) or now_utc) > now_utc
            lead = [d for d in sched.get(espn_team, []) if (d > today.isoformat() or d == today.isoformat() and tonight_ahead)
                    and (not wk_dates or d < wk_dates[0])]
            skip, tail = len(lead), []
            # dropped after the first puck: his own games are his team's next ones, not the week's last (hunt14/puck)
            if p.get("pending_drop") and gn:
                ahead = [d for d in sched.get(espn_team, []) if d > today.isoformat() or d == today.isoformat() and tonight_ahead]
                if len(ahead) >= gn:
                    wk_dates, tail, lead, skip = ahead[:gn], ahead[gn:], [], 0
            own_n = gn
            wk_dates = lead + wk_dates + tail
            gn = gn + skip + len(tail)
            # no game yet this season: news since the season's first game counts (handoff 427)
            wk_news, wk_down, practising, wk_why = week_news_logit(dfo_news, pid, gl[-1]["date"] if gl else season_open, sat_last,
                                                          p.get("injury"), wk_dates,
                                                          last_game_start(gl))
            if practising and p.get("injury") in ("OUT", "INJURY_RESERVE") and not (note and note["long"]):
                inj = max(inj, SKATER_INJURY_CAP["DAY_TO_DAY"])  # practising: day-to-day's cap (handoff 406)
            p_dress = min(p_dress, inj)
            # sat the last game, but Daily Faceoff's projected lines have him: 14 of 14 dressed next time (findings 174)
            in_lines = sat_last and not p.get("injury") and p.get("dfo_out") is False
            # straight team games he has missed (any reason), for the long-scratch turn and the win-run shift
            missed = next((k for k, g in enumerate(reversed(tg)) if g in {x["game"] for x in gl}), len(tg)) if gl and sat_last else 0
            # healthy-scratch lifts, added after the boosted Week model (handoffs 515-516)
            scratch_z = 0.0
            post_z = (SCRATCH_LONG_LOGIT if missed >= SCRATCH_LONG_GAMES else SCRATCH_LOGIT["D" if p["pos"] == "D" else "F"]) * scratch
            # a scratch whose same-position teammate left the last game early fills in (handoff 352)
            bands = [b for q, b in (left_teammates.get((team, p["pos"] == "D")) or {}).items() if q != pid]
            filled = scratch and bool(bands)
            if filled:  # the teammate who played least of his minutes sets the lift (handoff 353)
                post_z += TEAMMATE_LEFT_BANDS[min(bands)][1]["D" if p["pos"] == "D" else "F"]
            if pid in fill_back:  # his regular is back: he sits a bit more (handoff 713)
                post_z += FILLIN_BACK_LOGIT
            # a depth forward's special-teams role in his last game (handoff 358)
            st_role = None
            if gl and pid and p["pos"] != "D" and not sat_last and not traded and not early and not p.get("injury") \
                    and base_dress is not None and gl[-1]["toi"] < DEPTH_TOI["F"]:
                st_role = "pk" if gl[-1].get("shtoi", 0) >= ST_PK_MIN else "none" if not gl[-1].get("shtoi") and not gl[-1].get("pptoi") else None
            # a depth skater's minutes rank among his team's dressed forwards (or D) in its last game (handoff 360)
            toi_rank = None
            if gl and pid and not sat_last and not traded and not early and not p.get("injury") and base_dress is not None \
                    and gl[-1]["toi"] < DEPTH_TOI["D" if p["pos"] == "D" else "F"] and tg and gl[-1]["game"] == tg[-1]:
                low = fewest.get((gl[-1]["team"], gl[-1].get("pos") == "D"))
                toi_rank = "lowest" if low is not None and gl[-1]["toi"] <= low else "other"
            # a scratch who had power-play time in his last game, within 10 days (handoff 359); not one Daily Faceoff's
            # lines have back, whose next game is floored at DFO_LINEUP_NEXT
            pp_scratch = bool(scratch and not in_lines and gl and base_dress is not None and gl[-1].get("pptoi", 0) >= PP_SCRATCH_MIN
                              and (today - date.fromisoformat(gl[-1]["date"][:10])).days <= PP_SCRATCH_DAYS)
            # his team's last result, by game (handoffs 354, 357)
            by_res = SCRATCH_LAST_RESULT_BY_GAME["win" if forms[team][1] > 0 else "other"] if scratch and forms.get(team) else None
            # a depth skater who scored in the last game keeps his spot more (handoff 351)
            scored = bool(gl) and not sat_last and not traded and not early and not p.get("injury") \
                and gl[-1]["toi"] < DEPTH_TOI["D" if p["pos"] == "D" else "F"] and gl[-1].get("points", 0) > 0
            if scored:
                scratch_z += DEPTH_POINT_LOGIT
            per_game = dress_by_game(base_dress, gn, sat_last and not in_lines, min(cap, inj),
                                     scratch_z + NEW_TEAM_LOGIT * new_team + comeback + CLEARED_LOGIT * cleared_out, early) \
                if base_dress is not None else [CLEARED_NEW_NEXT] + [p_dress] * (gn - 1) if cleared_new and gn else [p_dress] * gn
            # team form and depth D (handoffs 340-342, 346): healthy depth skaters after a slump or a blowout, D on low
            # minutes, and skaters out 1-4 games while their team keeps winning
            pos2 = "D" if p["pos"] == "D" else "F"
            depth_toi = gl[-1]["toi"] if gl and not sat_last and not traded and not early and not p.get("injury") else None
            out_games = missed if not traded and not (note and note["long"]) and p.get("injury") != "INJURY_RESERVE" else 0
            fshift, fwhy = form_shift(pos2, depth_toi, out_games, forms.get(team), len(tg)) if pid else (0.0, [])
            if fshift and per_game:  # clipped to [0.001, 0.999]; a player already at 0 stays there (findings 296)
                per_game = [q if q <= 0.001 else min(max(q + fshift, 0.001), 0.999) for q in per_game]
                why_form = {"shift": round(fshift, 3), "why": fwhy}
            else:
                why_form = None
            # the 16-season boosted next-week dress share (handoff 411), measured against his chances before the news, then
            # Daily Faceoff injury news since his last game (406, 408) and a send-down (407) on top, then the caps (handoff
            # 434: measured after the news, the boost took back ~90% of it). Not for a skater ESPN lists on a team he hasn't
            # played for yet, whose inputs describe his old team
            boost_wk = boost_move = news_move = None
            if boost_week and base_dress is not None and pid in boost_x and per_game and not traded:
                live = [q for q in per_game if q > 0.001]
                if live:
                    b = min(max(season_boost.predict(boost_week, boost_x[pid]), BOOST_WEEK_CLIP[0]), BOOST_WEEK_CLIP[1])
                    boost_wk = BOOST_WEEK_W * (logit(b) - logit(sum(live) / len(live)))
            has_news = bool(wk_news) and (any(wk_news) or bool(wk_down))
            post_g = [post_z + (by_res[min(k, len(by_res) - 1)] if by_res else 0.0) for k in range(len(per_game))]
            scratch_absent = sat_last and not p.get("injury") and p.get("dfo_out") is True and bool(per_game) \
                and base_dress is not None  # handoff 818, where the shift below runs
            if scratch_absent:
                post_g[0] += SCRATCH_ABSENT_LOGIT
            if per_game and base_dress is not None and (boost_wk is not None or has_news or any(post_g)):
                shift = lambda news, down, extra=post_g: [
                    q if q <= 0.001 else min(1 / (1 + math.exp(-(logit(q) + (boost_wk or 0.0) + e + z + down))), cap, inj)
                    for q, z, e in zip(per_game, news, extra)]
                mean = lambda xs: sum(xs) / len(xs)
                boosted = shift([0.0] * len(per_game), 0.0)  # the boost and the scratch lifts (handoffs 515-516)
                final = shift(wk_news, wk_down) if has_news else boosted
                if boost_wk is not None:
                    boost_move = mean(shift([0.0] * len(per_game), 0.0, [0.0] * len(per_game))) - mean(per_game)  # the boost alone (425)
                if has_news:
                    news_move = mean(final) - mean(boosted)  # the news's real effect after the caps (handoff 435)
                per_game = final
            dress_next = per_game[0] if per_game else CLEARED_NEW_NEXT if cleared_new else p_dress
            if in_lines and per_game:  # no game left: nothing to lift (findings 182)
                dress_next = max(dress_next, DFO_LINEUP_NEXT)
                per_game = [dress_next] + per_game[1:]
            # ESPN has him OUT on the day of his team's game, still to start: that game counts ~0 (findings 235)
            if p.get("injury") == "OUT" and not one_game_over and per_game and \
                    ((p.get("today_start") and not game_started(p)) if not skip else (wk_dates[0] == today.isoformat() and tonight_ahead)):
                per_game[0] = min(per_game[0], OUT_TODAY_CAP)
                dress_next = per_game[0]
            # ESPN OUT, his team idle today and playing tomorrow, no return news (handoff 933)
            out_tomorrow = p.get("injury") == "OUT" and bool(per_game) and not skip and bool(wk_dates) \
                and today.isoformat() not in sched.get(espn_team, []) \
                and wk_dates[0] == (today + timedelta(days=1)).isoformat() \
                and not set(OUT_IR_RETURN_WHY) & set(wk_why) and word_floor != ILLNESS_CAP \
                and not (p.get("dfo_out") is False and sat_last and not (p.get("dfo_src") or "").startswith("Last Game"))  # 947
            if out_tomorrow:
                per_game[0] = min(per_game[0], OUT_TOMORROW_CAP)
                dress_next = per_game[0]
            named_src = bool(p.get("dfo_src")) and not p["dfo_src"].startswith("Last Game")
            same_day = (now_utc.hour, now_utc.minute) >= REG_NEXT_SAME_DAY_UTC
            dfo_absent = p.get("dfo_out") is True and bool(gl) and bool(tg) and not p.get("injury") and (
                (not sat_last and (same_day or not named_src))  # handoff 696; a team yet to play has no last game (710)
                # ... a regular left out of a reporter's lines on a morning run is halved below instead (952)
                or (same_day and named_src))  # 942
            dfo_in = p.get("dfo_out") is False and bool(gl) and bool(tg) and not sat_last and not p.get("injury")  # handoff 721
            # dressed his team's last game: DFO_ABSENT_PLAYED_CAP at every run (handoffs 964, 974); sat it: the 0.15 cap (942)
            absent_cap = DFO_ABSENT_TODAY_CAP if sat_last else DFO_ABSENT_PLAYED_CAP
            if dfo_absent and per_game and \
                    ((p.get("today_start") and not game_started(p)) if not skip else (wk_dates[0] == today.isoformat() and tonight_ahead)):
                per_game[0] = min(per_game[0], absent_cap)
                dress_next = per_game[0]
            # handoff 932: IR, out of Daily Faceoff's lines for a game today, the day's lines in
            # ... no game of his own this season counts too (handoff 934, findings 4674: 111 rows shown 6.43, 1 dressed)
            # ... and before then (the morning runs) when a reporter or DFO Projections posted the lines, at most 0.07
            # (handoff 950, findings 4968: 6 AM, 21 rows shown above .05, 4.02 in all, 1 dressed)
            ir_absent = None
            if p.get("injury") == "INJURY_RESERVE" and p.get("dfo_out") is True and bool(tg) \
                    and not skip and bool(p.get("today_start")) and not game_started(p):
                if (now_utc.hour, now_utc.minute) >= REG_NEXT_SAME_DAY_UTC:
                    ir_absent = IR_ABSENT_TODAY_CAP
                elif p.get("dfo_src") and not p["dfo_src"].startswith("Last Game"):
                    ir_absent = IR_RESTED_TODAY_CAP
            if ir_absent and per_game:
                per_game[0] = min(per_game[0], ir_absent)
                dress_next = per_game[0]
            if game_caps == "ir":
                et_h = now_utc.astimezone(ET).hour
                ir_caps = (next((c for h, c in IR_TODAY_BY_HOUR if et_h < h), IR_DAY_CAPS[0]),) + IR_DAY_CAPS[1:]  # 968
                game_caps = None if practising else [
                    (lambda k: max(ir_caps[k], word_floor) if k and word_floor is not None else ir_caps[k])(
                        min((date.fromisoformat(d) - today).days, 2)) for d in wk_dates]
                last_tg = max(team_dates.get(team) or [""])[:10]
                if game_caps and wk_dates[0] == today.isoformat() and p.get("dfo_out") is not False and last_tg \
                        and (now_utc.hour, now_utc.minute) < REG_NEXT_SAME_DAY_UTC \
                        and (today - date.fromisoformat(last_tg)).days - 1 >= IR_RESTED_DAYS_OFF:
                    game_caps[0] = max(game_caps[0], IR_RESTED_TODAY_CAP)  # rested team, a morning run (939, 941)
            elif game_caps == "long":
                game_caps = [long_caps[0] if (date.fromisoformat(d) - today).days <= 1 else long_caps[1] for d in wk_dates]
            elif game_caps and p.get("injury") == "SUSPENSION" and len(game_caps) != len(wk_dates):
                # one cap per team game ahead, as per_game has: a free agent's games_left leaves out tonight's started
                # game, and the short list cut his own games off (Kaiser, Nov 27: no rating on the page, handoff 957)
                game_caps = suspension_caps(notes[p["id"]], team_dates.get(team, ()), len(wk_dates),
                                            {d: st for (tm, d), st in week_starts.items() if tm == team})
            if game_caps and per_game:
                per_game = [min(q, c) for q, c in zip(per_game, game_caps)]
                dress_next = per_game[0]
            # day-to-day: Daily Faceoff's positive news after 1-4 missed games lifts the next game, no news after 0-1 lowers it
            # (handoff 846); past the day-to-day cap for the lift, which is what was measured
            dtd_z, dtd_age = 0.0, None
            news_floor = None  # a news floor on his next game that holds through the lineup step (handoffs 881, 893)
            ir_lines, dtd_lines = None, False
            if p.get("injury") in ("OUT", "INJURY_RESERVE") and p.get("dfo_out") is False and sat_last and per_game and not skip \
                    and not (note and note["long"]):  # in Daily Faceoff's lines despite ESPN's tag (handoffs 816, 911)
                # a stated timeline or long-absence wording in the same news keeps him at the lower floor (Pulock, Nov 12:
                # practising, but out three weeks from Nov 4)
                fl = OUT_IR_IN_LINES_NEXT[0] if set(OUT_IR_RETURN_WHY) & set(wk_why) \
                    and not {"timeline", "long absence"} & set(wk_why) else OUT_IR_IN_LINES_NEXT[1]
                today_game = wk_dates and wk_dates[0] == today.isoformat() and p.get("today_start") and not game_started(p)
                # ... or for tomorrow's game, his team idle today (947): practice lines
                tomorrow_game = wk_dates and wk_dates[0] == (today + timedelta(days=1)).isoformat() \
                    and today.isoformat() not in sched.get(espn_team, [])
                if fl == OUT_IR_IN_LINES_NEXT[1] and (today_game or tomorrow_game) \
                        and not (p.get("dfo_src") or "").startswith("Last Game"):
                    fl = OUT_IR_IN_REPORTER_LINES_TODAY  # a reporter's lines for a game today (946) or tomorrow (947)
                if per_game[0] < fl:
                    per_game = [fl] + per_game[1:]
                    dress_next = news_floor = fl
                    ir_lines = {"floor": fl, "news": fl == OUT_IR_IN_LINES_NEXT[0]}
            if p.get("injury") == "DAY_TO_DAY" and per_game and not skip and per_game[0] > 0.001:
                shift = (sum(wk_news) / len(wk_news) if wk_news else 0.0) + wk_down
                bare = set(wk_why) == {"day-to-day"}
                age_h = dtd_item_hours(dfo_news, pid, week_starts.get((espn_team, wk_dates[0])) if wk_dates else None,
                                       last_game_start(gl)) if bare else None
                age_cap = next((c for h, c in DTD_AGE_CAPS if age_h is not None and age_h < h), None)
                dtd_z = DTD_NEWS_UP_LOGIT if bare and age_cap is None and shift > 0 and 1 <= missed <= 4 \
                    else DTD_QUIET_LOGIT if not wk_why and missed <= 1 and p["pos"] != "D" else 0.0  # forwards only (847)
                if age_cap is not None:  # fresh day-to-day-only news: not yet (handoff 881)
                    per_game = [round(min(per_game[0], age_cap), 4)] + per_game[1:]
                    dress_next = per_game[0]
                    dtd_age = {"h": round(age_h), "cap": age_cap}
                elif sat_last and dtd_days.get(p["id"], 0) >= DTD_OLD_FLAG_DAYS and wk_why in ([], ["day-to-day"]) \
                        and per_game[0] < DTD_OLD_FLAG_FLOOR \
                        and dtd_team_played(team_dates.get(team), today, dtd_days[p["id"]]):  # day-to-day for days, sat the last game: likely back (881)
                    per_game = [DTD_OLD_FLAG_FLOOR] + per_game[1:]
                    dress_next, dtd_z = per_game[0], 0.0
                    news_floor = DTD_OLD_FLAG_FLOOR
                    dtd_age = {"days": dtd_days[p["id"]], "floor": DTD_OLD_FLAG_FLOOR}
                if dtd_z:
                    q0 = min(max(per_game[0], 1e-3), 1 - 1e-3)
                    per_game = [round(1 / (1 + math.exp(-(math.log(q0 / (1 - q0)) + dtd_z))), 4)] + per_game[1:]
                    dress_next = per_game[0]
            if p.get("injury") == "DAY_TO_DAY" and sat_last and p.get("dfo_out") is False and per_game and not skip:
                # day-to-day but back in Daily Faceoff's fresh lines: the lines win over fresh day-to-day news (815, 912)
                if per_game[0] < DTD_IN_LINES_NEXT:
                    per_game = [DTD_IN_LINES_NEXT] + per_game[1:]
                    dress_next = per_game[0]
                news_floor = max(news_floor or 0.0, DTD_IN_LINES_NEXT)
                dtd_age = None if dtd_age and dtd_age.get("cap") is not None else dtd_age
                dtd_lines = True
            # Daily Faceoff's call on his next game: Line Change and injury news (handoffs 850, 854, 856, 858, 859); his own
            # first game must be the team's next
            lc = None
            if per_game and not skip and p.get("pos") != "G" and wk_dates:
                lc = next_game_call(dfo_news, pid, week_starts.get((espn_team, wk_dates[0]))
                                    or (p.get("today_start") if wk_dates[0] == today.isoformat() else None), wk_dates[0], now_utc,
                                    last_game_start(gl),
                                    wk_dates[1] if len(wk_dates) > 1 else None, missed, fpg,
                                    sum(g in {x["game"] for x in gl} for g in tg[-20:]) / len(tg[-20:]) if tg and gl else None)
            if lc:
                per_game = call_games(per_game, lc, game_caps)
                dress_next = per_game[0]
            # did not travel: the trip's road games until the first home game (handoff 865)
            trip = None
            if per_game and not skip and p.get("pos") != "G" and wk_dates:
                trip = trip_caps(dfo_news, pid, wk_dates, venue.get(espn_team, {}),
                                 {d: week_starts.get((espn_team, d)) or (p.get("today_start") if d == today.isoformat() else None)
                                  for d in wk_dates[:1]}, now_utc,
                                 last_game_start(gl))
            if trip:
                per_game = [q if c is None else min(q, c) for q, c in zip(per_game, trip)]
                dress_next = per_game[0]
            if per_game and not skip and p.get("pos") != "G" and wk_dates:  # playing through it (handoff 866)
                rust = rust_factor(dfo_news, pid, week_starts.get((espn_team, wk_dates[0]))
                                   or (p.get("today_start") if wk_dates[0] == today.isoformat() else None), now_utc,
                                   last_game_start(gl))
            # a fresh injured-reserve placement: his games in the next 4 days (handoff 876)
            ir_new = ir_new_caps(dfo_news, pid, wk_dates, now_utc) if per_game and p.get("pos") != "G" else None
            if ir_new:
                per_game = [q if c is None else min(q, c) for q, c in zip(per_game, ir_new)]
                dress_next = per_game[0]
            # out one game, his latest item still that out item: personal / rest back, ill a coin flip, hurt still out
            # (handoffs 882, 887, 888)
            one_out = one_out_kind(dfo_news, pid, team_dates.get(team, ()), {d: st for (tm, d), st in week_starts.items()
                                                                             if tm == team}) \
                if per_game and not lc and not trip and not skip and sat_last and missed == 1 and p.get("pos") != "G" else None
            if one_out:
                q0 = per_game[0]
                if one_out == "personal":
                    q0 = max(q0, ONE_OUT_PERSONAL)
                elif one_out == "ill":
                    b2b = team_dates.get(team) and wk_dates and \
                        (date.fromisoformat(wk_dates[0]) - date.fromisoformat(max(team_dates[team])[:10])).days == 1
                    q0 = min(q0, ONE_OUT_ILL[1] if b2b else ONE_OUT_ILL[0])
                else:
                    q0 = min(q0, ONE_OUT_HURT)
                per_game = [round(q0, 4)] + per_game[1:]
                dress_next = per_game[0]
            if per_game and p["id"] in trade_cap and not skip:  # traded, first game for the new team (handoff 877)
                per_game = [min(per_game[0], trade_cap[p["id"]])] + per_game[1:]
                dress_next = per_game[0]
            # a skater call-up or send-down by his team after his latest injury item (handoffs 892, 893)
            team_move = team_move_after(dfo_news, pid, team, week_starts.get((espn_team, wk_dates[0])) if wk_dates else None,
                                        now_utc, p.get("dfo_out")) if per_game and not skip and p.get("pos") != "G" and (missed >= 1 or p.get("injury")) else None
            if team_move:
                kind, maybe, near_m = team_move
                q0 = per_game[0]
                q0 = q0 * (CALLUP_NEAR_MULT if near_m else CALLUP_MULT) if kind == "up" else max(q0, SENDDOWN_MAYBE_FLOOR if maybe else SENDDOWN_FLOOR)
                if kind == "down":
                    news_floor = max(news_floor or 0.0, SENDDOWN_MAYBE_FLOOR if maybe else SENDDOWN_FLOOR)
                per_game = [round(q0, 4)] + per_game[1:]
                dress_next = per_game[0]
            # sat the last game, no status, likely back next game: the later games follow (handoff 857)
            later_floor = not lc and not trip and not one_out and not skip and sat_last and not p.get("injury") and len(per_game) > 1 \
                and per_game[0] >= RETURN_NEXT_MIN
            if later_floor:
                per_game = [per_game[0]] + [max(q, min(RETURN_LATER_FLOOR, game_caps[i] if game_caps else 1.0))
                                            for i, q in enumerate(per_game[1:], 1)]
            # ESPN OUT or IR, an afternoon run, his game tonight still ahead (handoff 967): past the floors above
            late_cap = None
            # (a free agent's game tonight after the first puck too, for the lineup sums)
            if p.get("injury") in ("OUT", "INJURY_RESERVE") and per_game and wk_dates and wk_dates[0] == today.isoformat() \
                    and ((p.get("today_start") and not game_started(p)) if not skip else tonight_ahead) \
                    and now_utc.astimezone(ET).hour >= LATE_HOUR_ET \
                    and not (lc and not lc["cap"] and lc["k"] in ("return", "in", "likely")):
                # ... the in-lines tier only for a reporter's or DFO Projections' lines, not a "Last Game" copy (969,
                # findings 5384: 2-5 PM, copies or day-old lines without return news 0 of 7 dressed, same-day lines 4 of 4)
                late_cap = OUT_IR_IN_LINES_NEXT[1] if (p.get("dfo_out") is False or ir_lines) and named_src else LATE_OUT_IR_CAP
                per_game = [min(per_game[0], late_cap)] + per_game[1:]
                dress_next = per_game[0]
                if not skip:
                    late_caps[p["id"]] = late_cap
            out_idx = list(range(skip)) + list(range(skip + own_n, gn))  # his team's games that aren't his
            all_dates = wk_dates
            lead_q = [per_game[i] for i in out_idx] if per_game else []
            lead_game_caps = [game_caps[i] for i in out_idx] if game_caps else None
            if out_idx:
                per_game, wk_dates, gn = per_game[skip:skip + own_n], wk_dates[skip:skip + own_n], own_n
                game_caps = game_caps[skip:skip + own_n] if game_caps else game_caps
                dress_next = per_game[0] if per_game else dress_next
            exp_games = sum(per_game)
            if gn:
                p_dress = exp_games / gn  # the week's average, shown as "to dress"
            # a depth skater who fought in his last game (handoff 356)
            fought = bool(gl) and not sat_last and not traded and not early and not p.get("injury") and base_dress is not None \
                and gl[-1]["toi"] < DEPTH_TOI["D" if p["pos"] == "D" else "F"] and gl[-1].get("pim", 0) >= FIGHT_PIM
            # a free agent whose only game left is tonight's, after the first puck, keeps a row for the lineup sums (his game
            # in "others"): without it he fell back to the boosted share and moved his teammates (findings 565)
            if gl and pid and (per_game or out_idx):
                caps = [min(cap, inj)] * len(per_game)
                if p.get("injury") == "OUT" and not one_game_over and p.get("today_start") and not game_started(p) \
                and not skip and p.get("owner") != "waivers":
                    caps[0] = min(caps[0], OUT_TODAY_CAP)
                if dfo_absent and p.get("today_start") and not game_started(p) and not skip:
                    caps[0] = min(caps[0], absent_cap)
                if game_caps:
                    caps = [min(a, c) for a, c in zip(caps, game_caps)]
                if dtd_z > 0:  # handoff 846's lift is measured past the day-to-day cap
                    caps[0] = max(caps[0], per_game[0])
                if news_floor is not None:  # an old day-to-day flag or a send-down: past the status cap (881, 893)
                    caps[0] = max(caps[0], news_floor)
                if dtd_age and dtd_age.get("cap") is not None:  # fresh day-to-day news holds through the lineup step (881)
                    caps[0] = min(caps[0], dtd_age["cap"])
                if lc:  # Daily Faceoff's call holds through the lineup step: a cap under its values, a floor up to them
                    caps = [min(c, q) for c, q in zip(caps, per_game)] if lc["cap"] else [max(c, q) for c, q in zip(caps, per_game)]
                elif later_floor:
                    caps = [max(c, q) for c, q in zip(caps, per_game)]
                if ir_absent and caps:  # past every news floor above (932, 950)
                    caps[0] = min(caps[0], ir_absent)
                if out_tomorrow and caps:  # ... and the day before (933)
                    caps[0] = min(caps[0], OUT_TOMORROW_CAP)
                lead_caps = [min(cap, inj, c) for c in (lead_game_caps or [1.0] * len(out_idx))]
                if out_idx and p.get("injury") == "OUT" and not one_game_over and all_dates[out_idx[0]] == today.isoformat() and tonight_ahead:
                    lead_caps[0] = min(lead_caps[0], OUT_TODAY_CAP)
                if out_idx and dfo_absent and all_dates[out_idx[0]] == today.isoformat() and tonight_ahead:
                    lead_caps[0] = min(lead_caps[0], absent_cap)
                trips = after_trip(venue.get(espn_team, {}), all_dates)
                line_floor = DFO_LINEUP_NEXT if in_lines else dfo_in_lines_floor(boost_q) if dfo_in else None  # 844, 850
                if caps and line_floor is not None and not (lc and lc["cap"]):  # the idle cap mustn't clip the lines' floor (817, 913)
                    caps[0] = max(caps[0], line_floor)
                if late_cap is not None and caps and not skip:  # past every floor above (967)
                    caps[0] = min(caps[0], late_cap)
                if late_cap is not None and skip and lead_caps:
                    lead_caps[0] = min(lead_caps[0], late_cap)
                week_rows.append({"p": p, "pid": pid, "team": espn_team if traded else gl[-1]["team"], "isD": gl[-1].get("pos") == "D",
                                  "dates": wk_dates, "per_game": list(per_game), "before": list(per_game), "caps": caps,
                                  "missed": missed, "after_trip": trips[skip:skip + own_n], "j0": skip,
                                  # his team's games still ahead that aren't his: (date, chance, cap, home after a trip,
                                  # game number) for the lineup sums only (hunt14/puck)
                                  "others": [(all_dates[i], q, c, trips[i], i) for i, q, c in zip(out_idx, lead_q, lead_caps)
                                             ],
                                  # a healthy regular: dressed his team's last game at regular minutes, no injury listing or
                                  # Daily Faceoff news since (handoff 355)
                                  "regular": not sat_last and not traded and not early and not p.get("injury") and not wk_why
                                  and base_dress is not None
                                  and gl[-1]["toi"] >= DEPTH_TOI["D" if p["pos"] == "D" else "F"],
                                  "fought": fought, "st_role": st_role, "pp_scratch": pp_scratch,
                                  "toi_rank": toi_rank,
                                  # missed the last game with no listing, status or news (623); DFO day-to-day news (624)
                                  "no_status_out": sat_last and not p.get("injury") and not scratch and not (any(wk_news) or wk_down),
                                  "dtd_next": "day-to-day" in wk_why,
                                  # games before ESPN's stated return date, when it is 0-7 days away (handoff 670)
                                  "before_return": [(date.fromisoformat(d) - today).days < note["days_left"] for d in wk_dates]
                                  if p.get("injury") in ("DAY_TO_DAY", "OUT", "INJURY_RESERVE") and note and not note["long"]
                                  and note["days_left"] is not None and 0 <= note["days_left"] <= 7 else None,
                                  "return_words": return_words,  # ESPN return words, no illness word (handoff 677)
                                  "low_scorer": toi_rank == "lowest" and scored,  # handoff 362
                                  # Daily Faceoff's next-game floors, kept through the lineup step (handoffs 720-721)
                                  # the later games' floors that hold through the lineup step (handoffs 854, 856, 857)
                                  "later": [None] + [lc["after"][min(i, len(lc["after"])) - 1] for i in range(1, len(per_game))]
                                  if lc and not lc["cap"] and lc.get("after") else [None] + [RETURN_LATER_FLOOR] * (len(per_game) - 1)
                                  if later_floor else None,
                                  # a news floor never takes the lines' own floor away (a 0.85 day-ahead return under the 0.95
                                  # in-lines floor tripped P9, Nov 9)
                                  # ... nor the IR in-lines floor (Carlsson, Dec 3: soft return 0.65 under ir_lines 0.8)
                                  "floor0": max(lc["q"], line_floor or 0.0, news_floor or 0.0) if lc and not lc["cap"] else None if lc else
                                  max([f for f in (line_floor, news_floor) if f is not None], default=None),
                                  })
            why = {"toi5": f.get("l5_toi"), "toi": f.get("std_toi") if gl else None, "pp5": f.get("l5_pptoi"),
                   "sog": f.get("std_shots"), "blk": f.get("std_blockedShots"), "gp": len(gl),
                   "last_fpg": prev[pid]["fp"] if pid in prev else None, "xfp": nhl_xfp(expected_fp(xg_now.get(pid), xg_prev.get(pid), p["pos"] == "D"), gl) if pid else None}
            why = {k: (round(v, 2) if isinstance(v, float) else v) for k, v in why.items()}
            if p["id"] in stale_susp:
                why["susp_stale"] = True  # dressed since ESPN's suspension note: no cap (handoff 965)
            if p["id"] in late_caps:
                why["late_cap"] = {"cap": late_caps[p["id"]]}  # ESPN OUT or IR on an afternoon run (handoff 967)
            if (prev.get(pid) or {}).get("season_label"):  # last season's line is from the season before (findings 234)
                why["last_season"] = prev[pid]["season_label"]
            why["season_fpg"] = round(fpg_s, 2)  # the Season rating's points a game, its own ridge (findings 320 (2))
            if opp_last:
                why["opp_last"] = opp_last  # this week's opponents' goals against last season (handoffs 504, 508)
            if toi_chg is not None:
                why["toi_chg"] = round(toi_chg, 3)  # the Season pull-back on an early ice-time change (handoff 507)
            if called_up:
                why["called_up"] = True  # just called up, no NHL game yet: 0.25 a game (handoff 502)
            if filled and base_dress is not None:
                why["fills_in"] = True  # a same-position teammate left the last game early (handoff 352)
            if scored and base_dress is not None:
                why["depth_point"] = True  # a depth player who scored last game (handoff 351)
            if toi_rank:
                why["toi_rank"] = toi_rank  # fewest minutes of his team's F (or D) last game, or another depth skater (360)
            if pp_scratch:
                why["pp_scratch"] = True  # a scratch who had power-play time in his last game (handoff 359)
            if st_role:
                why["st_role"] = st_role  # a depth forward who killed penalties, or had no special teams, last game (handoff 358)
            if fought:
                why["fought"] = True  # a depth player who fought last game (handoff 356)
            if dtd_z:
                why["dtd_news_z"] = dtd_z  # day-to-day next-game shift from Daily Faceoff news or its absence (handoff 846)
            if dtd_age:
                why["dtd_age"] = dtd_age  # day-to-day by the news's age or the flag's (handoff 881)
            if ir_lines and not (lc and lc["cap"]):  # Daily Faceoff's out call wins over the floor (Barkov, Nov 21)
                why["ir_lines"] = ir_lines  # ESPN out or IR, but in Daily Faceoff's lines (handoffs 816, 911)
            if dtd_lines:
                why["dtd_lines"] = DTD_IN_LINES_NEXT  # day-to-day, but back in Daily Faceoff's lines (815, 912)
            if scratch_absent and gl and pid:
                why["scratch_absent"] = True  # sat, and left out of Daily Faceoff's lines again (818, 912)
            if hurt_exit is not None and short_shift is None:
                why["hurt_exit"] = hurt_exit  # left his last game at an injury stoppage (handoff 855)
            if short_shift is not None:
                why["short_shift"] = short_shift  # day-to-day, his last shift ended early: 0.30 a game (handoff 851)
            if lc:
                # Daily Faceoff's Line Change item for tonight (handoff 850), or firm return news (856)
                why["line_change"] = lc["k"]  # in / out / return / left (handoffs 850, 856, 858, 859)
                if lc["ahead"]:
                    why["call_ahead"] = True  # posted a day or more before the game (handoff 858)
            elif later_floor:
                why["later_floor"] = True
            if trip:
                why["no_travel"] = sum(c is not None for c in trip)  # did not travel: the trip's road games (handoff 865)
            if ir_new:
                why["ir_new"] = True  # a fresh injured-reserve placement (handoff 876)
            if one_out:
                why["one_out"] = one_out  # out one game, no news since (handoffs 882, 887, 888)
            if p["id"] in trade_cap:
                why["trade"] = trade_cap[p["id"]]  # traded: his first game for the new team (handoff 877)
            if team_move:
                why["team_move"] = team_move[0]  # his team called up / sent down a skater since his injury news (892, 893)  # likely back next game: the later games follow (handoff 857)
            if wk_why and news_move is not None:  # handoffs 406-408; its effect on his chance, shown from 2 points (435)
                why["week_news"] = {"shift": round(sum(wk_news) / len(wk_news) + wk_down, 2), "move": round(news_move, 3), "why": wk_why}
            if boost_wk is not None:
                why["boost_week"] = round(boost_wk, 2)  # the 16-season boosted next-week dress shift (handoff 411)
            if boost_move is not None and abs(boost_move) >= 0.05:
                why["boost_week_move"] = round(boost_move, 2)  # its effect on his chance to play, for the details (handoff 425)
            if why_form:
                why["form"] = why_form  # team form / depth D lineup shift on this week's games (handoffs 340-342, 346)
            if season_pts is not None:  # after age, ESPN and the boosted model: Season = this x his share (check_data P5)
                why["season_pts"] = round(season_pts, 2)
            if boost_q is not None:
                why["boost_dress"] = round(boost_q, 2)  # the 16-season boosted dress share (findings 360 (3))
            if boost_f is not None:
                why["boost_fpg"] = round(boost_f, 2)  # the 16-season boosted FP/G (findings 360 (4))
            if espn_w:
                why["espn_blend"] = round(espn_w, 2)  # share of the gap to ESPN's preseason projection (findings 360 (2))
                if p.get("proj_ppg_pre") is not None:
                    why["espn_proj"] = p["proj_ppg_pre"]  # the first-seen projection the blend used (handoff 445)
            if news_why:
                why["season_news"] = news_why  # Daily Faceoff news in the Season share (findings 360 (1))
                if news_out is not None:
                    why["season_out_games"] = news_out
            if season_share is not None:
                why["season_share"] = round(season_share, 2)
            if abs(age_adj) >= 0.03:
                why["age_adj"] = round(age_adj, 2)
            gp_last = 0 if (prev.get(pid) or {}).get("season_label") else (prev.get(pid) or {}).get("gp", 0)
            rng, exp = model.season_range(season, p["pos"] == "D", gp_last, (prev2.get(pid) or {}).get("gp", 0),
                                          (today - births[pid]).days / 365.25 if pid in births else None, len(gl or ())) if pid else (None, None)
            if gl and pid:  # his team's open lineup spots, once every share is known (findings 370, below)
                # a traded skater yet to play for his new team counts in the new team's lineup (handoff 442)
                lineup.append({"p": p, "pid": pid, "team": espn_team if traded else gl[-1]["team"], "isD": gl[-1].get("pos") == "D",
                               "share": rest_share, "pts": season_pts, "gp": len(gl), "left": games_left_season,
                               "range": (p["pos"] == "D", gp_last, (prev2.get(pid) or {}).get("gp", 0),
                                         (today - births[pid]).days / 365.25 if pid in births else None, len(gl)),
                               # a first-round rookie (handoff 632)
                               "rookie_pick": pid in bios and (bios[pid][1] or 999) <= ROOKIE_PICK_MAX and bool(bios[pid][2])
                               and bios[pid][2] // 10000 >= espn_season - 3
                               and gp_last + (prev2.get(pid) or {}).get("gp", 0) <= ROOKIE_PICK_GP})
            if pid and season_pts is not None:  # the league-wide F/D scoring drift, once every Season FP/G is known (handoff 405)
                drift_rows.append({"p": p, "D": p["pos"] == "D", "pts": season_pts, "share": rest_share, "fp": [g["fp"] for g in gl],
                                   "range": (p["pos"] == "D", gp_last, (prev2.get(pid) or {}).get("gp", 0),
                                             (today - births[pid]).days / 365.25 if pid in births else None, len(gl or ())),
                                   "lineup": lineup[-1] if gl else None})
            if rng:
                why["season_range"] = rng
                if exp != "veteran":
                    why["exp"] = exp
            if p.get("injury") in SKATER_INJURY_CAP and p["injury"] != "SUSPENSION":
                why["back"] = usually_back(p["injury"], sat_last, note)
            if word_floor is not None:  # the illness or return-word cap that lifted his (handoffs 676-677, 685)
                why["note_lift"] = "illness" if word_floor == ILLNESS_CAP and not return_words else "return"
        if pid and p["pos"] != "G" and sat_last and 1 <= missed <= BACK_MAX_MISSED and not skip:  # first game back (889)
            back_m = BACK_ILL_FPG if (((dfo_news or {}).get("injuries") or {}).get(str(pid)) or {}).get("ill") else BACK_FPG
            first_back = not rust or back_m < rust
            rust = min(rust, back_m) if rust else back_m
        else:
            first_back = False
        if rust and exp_games > 0 and dress_next:  # his next game at the factor, folded into the week's points a game (866)
            why["rust"] = {"m": rust, "fpg": round(fpg, 2), **({"back": True} if first_back else {})}
            why.setdefault("season_pts", round(fpg, 2))  # the Season's own points a game stays his full rate (P5)
            fpg *= 1 - (1 - rust) * min(dress_next, exp_games) / exp_games
        team_n = ESPN_TO_NHL.get(p["team"], p["team"])
        base_fpg = fpg  # before the line and the schedule
        sched_b = skater_sched_b(p["pos"], fpg) if p["pos"] != "G" else 0.0
        line_t = lines.get(team_n) if p["pos"] != "G" else None
        lined = False
        if line_t is not None and exp_games > 0 and dress_next and p.get("today_start") and not game_started(p) and not skip \
                and skater_line_b(p["pos"], fpg) > 0:
            m = 1 + skater_line_b(p["pos"], fpg) * (line_t - 0.5)  # tonight's game by the betting line (914, 916)
            why["line"] = {"win_prob": round(line_t, 2), "m": round(m, 3), "pps": round(fpg * m, 2)}
            why.setdefault("season_pts", round(fpg, 2))  # the Season's own points a game stays his full rate (P5)
            fpg *= 1 + (m - 1) * min(dress_next, exp_games) / exp_games
            lined = True
        # a skater's games with no line yet follow the win chance, by role (handoffs 917, 920)
        rest = [(d, opp, home) for d, opp, home in week_games.get(team_n, [])
                if d > today.isoformat() or (d == today.isoformat() and not lined and not game_started(p))] if sched_b else []
        # each game's win chance from the last Predicted winners run (handoff 918), else team strength and home ice (917)
        chances = [game_win.get((d, team_n, opp, bool(home)))
                   if (d, team_n, opp, bool(home)) in game_win
                   else model_win_prob(strength[team_n], strength.get(opp, 0.0), home) if strength and team_n in strength else None
                   for d, opp, home in rest]
        chances = [c for c in chances if c is not None]
        if chances and exp_games > 0 and not skip:
            ms = sum(sched_b * (c - 0.5) for c in chances) / len(chances)
            cover = max(0.0, exp_games - (min(dress_next, exp_games) if lined else 0.0))
            why["sched_sk"] = round(ms, 3)
            why.setdefault("season_pts", round(base_fpg, 2))  # the Season's own points a game stays his full rate (P5)
            fpg += base_fpg * ms * cover / exp_games
        p["cr"] = round(fpg * exp_games, 2)
        p["cr_fpg"] = round(fpg, 2)
        p["cr_season"] = round(season, 2)
        p["proj_gp"] = round(proj_gp)
        p["cr_games"] = round(exp_games, 2)
        p["cr_dress"] = None if p_dress is None else round(p_dress, 2)
        p["cr_dress_next"] = None if p_dress is None else round(dress_next, 2)  # his team's next game: tonight cards
        p["sat_last"] = sat_last
        p["cr_matched"] = pid is not None and p["id"] not in fa_starter
        if p["id"] in fa_starter:
            why["dfo_unlisted"] = True  # the page says why an unmatched goalie has a start (handoff 819)
        p["nhl_id"] = None if p["id"] in fa_starter else pid
        p["cr_why"] = why

    season_drift(drift_rows, model)
    # each team's last-season regulars with no NHL game yet this season, on his LAST-SEASON team, whatever his status now
    # (handoff 509 as researched; 513: current-team attribution and a roster filter tested worse)
    missing_w = {}
    for mid, pv in prev.items():
        tm = pv.get("team")
        if tm and (pv.get("gp") or 0) >= MISSING_REG_GP and mid not in by_player and not pv.get("season_label") \
                and pv.get("pos") != "G":
            missing_w[tm] = missing_w.get(tm, 0.0) + (pv.get("toi") or 0) / (20 if pv.get("pos") == "D" else 15)
    # the Week's regulars due back (handoff 510): his current team (NHL roster, else ESPN's), as tested
    now_team = {p["nhl_id"]: ESPN_TO_NHL.get(p["team"], p["team"]) for p in players
                if p.get("nhl_id") and p.get("team") and p["team"] != "FA"}
    now_team.update({pid: team for team, r in rosters.items() for pid, _, _ in r})
    missing = {tm: MISSING_REG_C * w * MISSING_REG_K / (MISSING_REG_K + len(team_games.get(tm, [])))
               for tm, w in missing_w.items() if len(team_games.get(tm, [])) >= MISSING_REG_MIN_TG}
    lineup_slack(lineup, boost_x, boost_dress, model, missing)
    week_slack(week_rows, boost_x, boost_week, week_missing_regulars(prev, by_player, team_games, dfo_news, now_utc, now_team))
    # Daily Faceoff's next-game floors, kept through the cuts below (handoff 722)
    floors = {r["pid"]: r["floor0"] for r in week_rows if r.get("floor0") is not None and not r.get("j0")}

    # a regular is back: the least-used skater at his position sits more than the dress model sees (findings section 63)
    by_nhl = {p["nhl_id"]: p for p in players if p.get("nhl_id") and p["pos"] != "G"}
    healthy = {pid for pid, p in by_nhl.items() if p.get("injury") in (None, "", "DAY_TO_DAY")}
    # the cut can land on a skater ESPN's pool here doesn't carry: he has no status (handoff 620)
    pickable = healthy | (set(by_player) - set(by_nhl))
    for pid, (cut, regular) in displaced_skaters(by_player, team_games, healthy, pickable).items():
        p = by_nhl.get(pid)
        if p and p["cr_dress"]:
            cut_next(p, cut, floors.get(pid))
            p["cr_why"]["displaced"] = regular
    # trades and claims: a newcomer at his position sits the least-used skater; a departed D brings a sitting D in
    listed = {pid: ESPN_TO_NHL.get(p["team"], p["team"]) for pid, p in by_nhl.items() if p.get("team")}
    cuts, lifts = roster_moves(by_player, team_games, listed, {pid for pid, p in by_nhl.items() if not p.get("injury")}, pickable)
    for pid, (cut, newcomer) in cuts.items():
        p = by_nhl.get(pid)
        if p and p["cr_dress"] and "displaced" not in p["cr_why"]:  # the same cut as a returning regular, not stacked
            cut_next(p, cut, floors.get(pid))
            p["cr_why"]["newcomer"] = newcomer
    for pid, gone in lifts.items():
        p = by_nhl.get(pid)
        if p and p["cr_dress"] is not None:
            dress = min(1.0, p["cr_dress"] + DEPARTED_D_LIFT)
            p["cr_games"] = round(p["games_left"] * dress, 2)
            p["cr"] = round(p["cr_fpg"] * p["cr_games"], 2)
            p["cr_dress"] = round(dress, 2)
            p["cr_dress_next"] = round(min(1.0, p["cr_dress_next"] + DEPARTED_D_LIFT), 2)
            p["cr_why"]["d_departed"] = gone

    # the top power-play D is out: the next one up gets his PP time this week, not in the Season number (findings 310 (5))
    out = {p["nhl_id"] for p in players if p.get("nhl_id") and p.get("injury") in ("OUT", "INJURY_RESERVE", "SUSPENSION")
           and not (p.get("cr_why") or {}).get("susp_stale")}
    for pid, top in next_up_pp_d(by_player, team_games, out).items():
        p = by_nhl.get(pid)
        if p and p["cr_matched"]:
            p["cr_fpg"] = round(p["cr_fpg"] + NEXT_UP_PP_D_FPG, 2)
            p["cr"] = round(p["cr_fpg"] * p["cr_games"], 2)
            p["cr_why"]["pp_d_out"] = top

    def lift_next(p, q, nxt):
        """Move his next game's chance to play from q to nxt, and the Week with it when that game is in this matchup."""
        if p.get("games_left") and p.get("cr_games"):
            games = p["cr_games"] + nxt - q
            p["cr_games"] = round(games, 2)
            p["cr"] = round(p["cr_fpg"] * p["cr_games"], 2)
            p["cr_dress"] = round(games / p["games_left"], 2)
        p["cr_dress_next"] = round(nxt, 2)

    # regulars who dressed the last game but are still shown under the floors for the next: lift that game (handoff 928)
    # ... under the caps his next game already has (an injury stoppage, a left-early or day-to-day news cap)
    next_caps = {r["pid"]: r["caps"][0] for r in week_rows if r.get("caps") and not r.get("j0")}
    same_day_lines = (now_utc.hour, now_utc.minute) >= REG_NEXT_SAME_DAY_UTC
    for p in players:
        w, q = p.get("cr_why"), p.get("cr_dress_next")
        if p["pos"] == "G" or p["id"] not in dressed_last or q is None or q <= 0.001 or w is None or p.get("injury") \
                or w.get("week_news") or p.get("dfo_out") is True or game_started(p):
            continue
        lifted, top = 0.0, REG_NEXT_CAP
        if (w.get("boost_dress") or 0.0) >= REG_NEXT_MIN_BOOST and REG_NEXT_RANGE[0] <= q < REG_NEXT_RANGE[1]:
            lifted = REG_NEXT_CAP if same_day_lines and p.get("today_start") \
                else 1 / (1 + math.exp(-(logit(q) + REG_NEXT_LOGIT)))  # his next game today, the day's lines in (930)
        lo = GAMEDAY_REG_RANGE[0] if (w.get("boost_dress") or 0.0) >= REG_NEXT_MIN_BOOST \
            else max(GAMEDAY_REG_RANGE[0], GAMEDAY_LOWBOOST_MIN)  # handoff 975
        if p.get("today_start") and lo <= q < GAMEDAY_REG_RANGE[1]:  # game day (973)
            lifted = max(lifted, REG_NEXT_CAP)
        if same_day_lines and p.get("today_start") and p.get("dfo_out") is False:  # in tonight's lines, any skater (931)
            lifted, top = max(lifted, IN_LINES_SAME_DAY_FLOOR), max(top, IN_LINES_SAME_DAY_FLOOR)  # 0.98 over the 0.97 (956)
        nxt = max(q, min(top, next_caps.get(p.get("nhl_id"), 1.0), lifted))
        if nxt > q:
            lift_next(p, q, nxt)
            w["reg_next"] = round(nxt - q, 2)
    # just activated: tagged today or yesterday, no tag now, in today's lines once they're in (handoff 935)
    for p in players:
        w, q = p.get("cr_why"), p.get("cr_dress_next")
        if p["pos"] == "G" or p["id"] not in tagged_lately or q is None or q <= 0.001 or w is None or p.get("injury") \
                or not same_day_lines or not p.get("today_start") or p.get("dfo_out") is not False or game_started(p):
            continue
        nxt = max(q, min(next_caps.get(p.get("nhl_id"), 1.0), IN_LINES_SAME_DAY_FLOOR))
        if nxt > q:
            lift_next(p, q, nxt)
            w["back_in_lines"] = round(nxt - q, 2)
    tomorrow = (today + timedelta(days=1)).isoformat()
    # day-to-day, in a reporter's or DFO's lines (not a "Last Game" copy) for a game today: raised toward 0.75 (940, 943), and
    # with a named source at least 0.75, also for tomorrow's game when his team is idle today (954)
    for p in players:
        w, q = p.get("cr_why"), p.get("cr_dress_next")
        if p["pos"] == "G" or p.get("injury") != "DAY_TO_DAY" or q is None or q <= 0.001 or w is None \
                or p.get("dfo_out") is not False or game_started(p) or w.get("line_change") \
                or (p.get("dfo_src") or "").startswith("Last Game"):
            continue  # Daily Faceoff's own call on tonight's game (850-859) keeps its number
        named = bool(p.get("dfo_src"))
        if not p.get("today_start"):
            dates = sched.get(ESPN_TO_NHL.get(p["team"], p["team"]), [])
            if not named or today.isoformat() in dates \
                    or min((d for d in dates if d > today.isoformat()), default=None) != tomorrow:
                continue
            nxt = q
        else:
            nxt = max(q, round(DTD_MORNING_MID + DTD_MORNING_K * (q - DTD_MORNING_MID), 2))
        if named:
            nxt = max(nxt, DTD_IN_REPORTER_LINES_FLOOR)
        if nxt > q:
            lift_next(p, q, nxt)
            w["dtd_morning" if p.get("today_start") else "dtd_in_lines_tomorrow"] = round(nxt - q, 2)
    # day-to-day and left out of a reporter's or DFO's fresh lines (not a "Last Game" copy): his next game x 0.75 (948)
    for p in players:
        w, q = p.get("cr_why"), p.get("cr_dress_next")
        if p["pos"] == "G" or p.get("injury") != "DAY_TO_DAY" or q is None or q <= 0.001 or w is None \
                or p.get("dfo_out") is not True or game_started(p) or w.get("line_change") \
                or not p.get("dfo_src") or p["dfo_src"].startswith("Last Game"):
            continue  # Daily Faceoff's own call on his next game (850-859) keeps its number
        nxt = round(q * DTD_OUT_OF_REPORTER_LINES, 3)
        if nxt < q:
            lift_next(p, q, nxt)
            w["dtd_absent"] = round(q - nxt, 2)
    # IR, his team idle today and playing tomorrow, left out of a reporter's or DFO's fresh lines (not a "Last Game" copy):
    # tomorrow's game x 0.6 (949)
    for p in players:
        w, q = p.get("cr_why"), p.get("cr_dress_next")
        if p["pos"] == "G" or p.get("injury") != "INJURY_RESERVE" or q is None or q <= 0.001 or w is None \
                or p.get("dfo_out") is not True or w.get("line_change") \
                or not p.get("dfo_src") or p["dfo_src"].startswith("Last Game"):
            continue
        dates = sched.get(ESPN_TO_NHL.get(p["team"], p["team"]), [])
        if today.isoformat() in dates or min((d for d in dates if d > today.isoformat()), default=None) != tomorrow:
            continue
        nxt = round(q * IR_OUT_OF_REPORTER_LINES_TOMORROW, 3)
        if nxt < q:
            lift_next(p, q, nxt)
            w["ir_absent_tomorrow"] = round(q - nxt, 2)
    # ... and a healthy skater who played his team's last game but is left out of those lines: tomorrow's game x 0.5 (951)
    for p in players:
        w, q = p.get("cr_why"), p.get("cr_dress_next")
        if p["pos"] == "G" or p.get("injury") or p.get("sat_last") is not False or q is None or q <= 0.001 or w is None \
                or p.get("dfo_out") is not True or w.get("line_change") \
                or not p.get("dfo_src") or p["dfo_src"].startswith("Last Game"):
            continue
        dates = sched.get(ESPN_TO_NHL.get(p["team"], p["team"]), [])
        if today.isoformat() in dates or min((d for d in dates if d > today.isoformat()), default=None) != tomorrow:
            continue
        nxt = round(q * REG_OUT_OF_REPORTER_LINES_TOMORROW, 3)
        if nxt < q:
            lift_next(p, q, nxt)
            w["reg_absent_tomorrow"] = round(q - nxt, 2)
    # ... and one in those lines: at least 0.9 for tomorrow's game, under any cap his next game already has (953)
    for p in players:
        w, q = p.get("cr_why"), p.get("cr_dress_next")
        if p["pos"] == "G" or p.get("injury") or q is None or q <= 0.001 or w is None \
                or p.get("dfo_out") is not False or w.get("line_change") \
                or not p.get("dfo_src") or p["dfo_src"].startswith("Last Game"):
            continue
        dates = sched.get(ESPN_TO_NHL.get(p["team"], p["team"]), [])
        if today.isoformat() in dates or min((d for d in dates if d > today.isoformat()), default=None) != tomorrow:
            continue
        nxt = max(q, min(next_caps.get(p.get("nhl_id"), 1.0), IN_REPORTER_LINES_TOMORROW_FLOOR))
        if nxt > q:
            lift_next(p, q, nxt)
            w["in_lines_tomorrow"] = round(nxt - q, 2)
    # ... and on a morning run (before 16:30 UTC) for a game today: the reporter's lines are usually the last practice's,
    # so x 0.5 rather than the 0.15 cap (952)
    for p in players:
        w, q = p.get("cr_why"), p.get("cr_dress_next")
        if p["pos"] == "G" or p.get("injury") or p.get("sat_last") is not False or q is None or q <= 0.001 or w is None \
                or p.get("dfo_out") is not True or w.get("line_change") or same_day_lines \
                or not p.get("dfo_src") or p["dfo_src"].startswith("Last Game") \
                or not p.get("today_start") or game_started(p):
            continue
        nxt = round(q * REG_OUT_OF_REPORTER_LINES_TOMORROW, 3)
        if nxt < q:
            lift_next(p, q, nxt)
            w["reg_absent_morning"] = round(q - nxt, 2)
    day_before = now_utc.astimezone(ET).hour >= DTD_DAY_BEFORE_HOUR
    for p in players:  # handoff 979: last, past every floor above
        w, q = p.get("cr_why"), p.get("cr_dress_next")
        if p["pos"] == "G" or p.get("injury") != "DAY_TO_DAY" or p.get("sat_last") is not False or q is None \
                or q < DTD_PLAYED_LAST_MIN or q >= 1 or w is None or game_started(p) \
                or w.get("line_change") in ("return", "in", "likely"):
            continue
        if not p.get("today_start"):  # the day before (980): his team idle today, playing tomorrow, from noon
            dates = sched.get(ESPN_TO_NHL.get(p["team"], p["team"]), [])
            if not day_before or today.isoformat() in dates \
                    or min((d for d in dates if d > today.isoformat()), default=None) != tomorrow:
                continue
        nxt = round(1 / (1 + math.exp(-(logit(q) + DTD_PLAYED_LAST_LOGIT))), 3)
        lift_next(p, q, nxt)
        w["dtd_played_last"] = round(q - nxt, 2)
    for p in players:  # handoffs 985/986: day-to-day floor for his next game, last of all
        w, q = p.get("cr_why"), p.get("cr_dress_next")
        if p["pos"] == "G" or p.get("injury") != "DAY_TO_DAY" or q is None or q <= 0.001 or q >= DTD_NEXT_FLOOR \
                or w is None or game_started(p) \
                or (p.get("dfo_out") is True and p.get("dfo_src") and not p["dfo_src"].startswith("Last Game")):
            continue
        lift_next(p, q, DTD_NEXT_FLOOR)
        w["dtd_floor"] = round(DTD_NEXT_FLOOR - q, 2)
    late_lines = now_utc.astimezone(ET).hour >= LATE_LINES_HOUR_ET
    for p in players:  # handoff 993: the day's named lines decide tonight for untagged skaters, last of all
        w, q = p.get("cr_why"), p.get("cr_dress_next")
        if not late_lines or p["pos"] == "G" or p.get("injury") or q is None or q <= 0.001 or w is None \
                or p.get("dfo_out") not in (True, False) or not p.get("dfo_src") or p["dfo_src"].startswith("Last Game") \
                or not p.get("today_start") or game_started(p) or w.get("line_change") \
                or today.isoformat() not in sched.get(ESPN_TO_NHL.get(p["team"], p["team"]), []):
            continue
        if p["dfo_out"]:
            nxt = min(q, LATE_LINES_CAP)
        else:
            nxt = max(q, min(next_caps.get(p.get("nhl_id"), 1.0), LATE_LINES_FLOOR))
        if abs(nxt - q) > 0.001:
            lift_next(p, q, nxt)
            w["late_lines"] = round(nxt - q, 2)

    # no NHL match (on no current NHL roster, no NHL game this season), no ESPN games this season or last and no projection:
    # retired and minor-league names ESPN still lists with a team (Gorges, Suter, Fleury) aren't rated on its games (handoff 453)
    for p in players:
        if not p["cr_matched"] and not p.get("gp") and not p.get("last_gp") and not p.get("proj_ppg") and p["id"] not in fa_starter:
            p["cr"], p["cr_season"], p["cr_games"], p["cr_dress"], p["cr_dress_next"] = 0.0, 0.0, 0.0, 0.0, 0.0
            p["cr_why"]["no_record"] = True

    adp_pull(players, team_games)
    for r in drift_rows:  # the Season's 80% range follows the pulled Season, as after the drift (handoff 761)
        why = r["p"]["cr_why"]
        if why.get("adp_pull") is not None and why.get("season_range") is not None:
            rng, _ = model.season_range(r["p"]["cr_season"], *r["range"])
            if rng:
                why["season_range"] = rng
    adp_pull_goalies(players, team_games)
    adp_week_pull(players, team_games)

    # percentile within F / D / G among the players on the site
    groups = {}
    for p in players:
        groups.setdefault("G" if p["pos"] == "G" else "D" if p["pos"] == "D" else "F", []).append(p)
    for grp in groups.values():
        for key in ("cr", "cr_season"):
            vals = sorted(p[key] for p in grp)
            for p in grp:
                below = sum(v < p[key] for v in vals)
                p[key + "_pct" if key != "cr" else "cr_pct"] = round(100 * below / max(len(vals) - 1, 1))
    write_injury_log(injury_log, today)
    write_injury_notes(stored_notes, today)
    if winners is not None:
        try:  # the Predicted winners tab never blocks the ratings
            winners["games"] = predicted_games(players, by_player, prev, rosters, team_games, team_dates, sched, goalie_nights,
                                               save_pcts, strength, week_games, week_starts, week_results, team_names, lines, now_utc, xgd,
                                               today.isoformat())
        except Exception as e:  # noqa: BLE001
            print(f"Predicted winners failed: {e!r}", file=sys.stderr)
    print(f"Claude Rating: {len(players)} players, {unmatched} not matched to NHL data")
    return unmatched
