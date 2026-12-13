import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest
from statbot.engine import Criterion, MatchFormat, Pick, RoundResult, compare_values, play_component
from statbot.render import round_messages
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
    assert db.search_players("ipl_bowlers", "harshal patel")[0] == "HV Patel"


def test_formats_load_and_roundtrip():
    classic = MatchFormat.load("formats/ipl_classic.json")
    assert [r.name for r in classic.rounds] == ["Batting round", "Bowling round (if batting is tied)", "SUPER OVER"]
    combo = MatchFormat.load("formats/ipl_combined.json")
    assert len(combo.rounds[0].components) == 2 and combo.main_rounds == [0] and combo.extra_rounds == [1, 2]
    assert len(combo.stages()) == 6
    again = MatchFormat.from_dict(combo.to_dict())
    assert again.to_dict() == combo.to_dict()


def test_legacy_legs_format_still_loads():
    legacy = {"name": "old", "legs": [{"name": "Bat", "dataset": "ipl_batters", "picks_per_team": 1,
                                       "criteria": [{"stat": "Runs", "label": "Runs"}]}],
              "tiebreak": {"name": "SO", "dataset": "ipl_batters", "picks_per_team": 1,
                           "criteria": [{"stat": "Runs", "label": "Runs"}]}}
    m = MatchFormat.from_dict(legacy)
    assert [r.name for r in m.rounds] == ["Bat", "SO"]


def test_round_with_two_comparisons_combines_points(db):
    rnd = MatchFormat.load("formats/ipl_combined.json").rounds[0]
    bat, bowl = rnd.components
    cr = [play_component(db, bat, [Pick("V Kohli", 2016), Pick("Shubman Gill", 2023)],
                         [Pick("JC Buttler", 2022), Pick("DA Warner", 2016)]),
          play_component(db, bowl, [Pick("DJ Bravo", 2013), Pick("HV Patel", 2021)],
                         [Pick("HV Patel", 2021), Pick("DJ Bravo", 2013)])]
    rr = RoundResult(rnd, cr)
    assert rr.a_pts == cr[0].a_pts + cr[1].a_pts and rr.b_pts == cr[0].b_pts + cr[1].b_pts
    msgs = round_messages(rr, "A", "B", (0, 0))
    assert len(msgs) == 4 and "🔥 MAIN ROUND" in msgs[0] and "🔹 Batters" in msgs[0]
    assert "🔹 Bowlers" in "\n".join(msgs)
    assert "Score: A" in msgs[-1]
    # bowling: wickets tied, Patel's better average (low is better) and Bravo's better economy
    duel = cr[1].duels[0]
    assert [c.winner for c in duel.results] == [None, "B", "A"]


def test_wrong_pick_count(db):
    comp = MatchFormat.load("formats/ipl_classic.json").rounds[0].components[0]
    with pytest.raises(ValueError):
        play_component(db, comp, [Pick("V Kohli", 2016)], [Pick("JC Buttler", 2022)])
