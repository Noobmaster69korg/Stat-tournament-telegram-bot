import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest
from statbot.engine import Criterion, Leg, MatchFormat, Pick, compare_values, play_leg
from statbot.stats import StatDB


@pytest.fixture(scope="module")
def db():
    return StatDB()


def test_compare_high_low_tie_missing():
    hi, lo = Criterion("x", "x", "high"), Criterion("x", "x", "low", 2)
    assert compare_values(hi, 5, 3) == "A"
    assert compare_values(lo, 5, 3) == "B"
    assert compare_values(hi, 3, 3) is None
    assert compare_values(lo, 4.001, 4.004) is None      # equal after rounding to 2 dp
    assert compare_values(hi, None, 3) == "B"
    assert compare_values(hi, None, None) is None


def test_lookup_and_fuzzy(db):
    assert "V Kohli" in db.search_players("ipl_batters", "virat kohli")
    assert 2016 in db.years_for("ipl_batters", "V Kohli")
    assert db.get("ipl_batters", "V Kohli", 2016)["Runs"] == 973


def test_batting_leg(db):
    fmt = MatchFormat.load("formats/ipl_classic.json")
    leg = fmt.legs[0]
    res = play_leg(db, leg, [Pick("V Kohli", 2016), Pick("Shubman Gill", 2023)],
                   [Pick("JC Buttler", 2022), Pick("DA Warner", 2016)])
    # Kohli 973/81.08/152.03 vs Buttler 863/57.53/149.05 -> Kohli sweeps 3-0
    assert res.rounds[0].a_pts == 3
    assert res.a_pts + res.b_pts <= 6


def test_wrong_pick_count(db):
    leg = MatchFormat.load("formats/ipl_classic.json").legs[0]
    with pytest.raises(ValueError):
        play_leg(db, leg, [Pick("V Kohli", 2016)], [Pick("JC Buttler", 2022)])


def test_bowling_leg_lower_is_better(db):
    leg = MatchFormat.load("formats/ipl_classic.json").legs[1]
    res = play_leg(db, leg, [Pick("DJ Bravo", 2013), Pick("HV Patel", 2021)],
                   [Pick("HV Patel", 2021), Pick("DJ Bravo", 2013)])
    r = res.rounds[0]                                # Bravo 32 wkts/15.53 vs Patel 32 wkts/14.34
    assert [c.winner for c in r.results] == [None, "B", "A"]   # wickets tied, Patel better avg, Bravo better econ
