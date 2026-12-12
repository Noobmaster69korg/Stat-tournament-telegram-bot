import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest
from statbot.db import DB
from statbot.service import Service, UserError
from statbot.stats import StatDB

OWNER, HOST, U1, U2 = 1, 2, 11, 12


@pytest.fixture()
def svc():
    s = Service(DB(":memory:"), StatDB(), OWNER)
    for uid, un in [(OWNER, "own"), (HOST, "host"), (U1, "alice"), (U2, "bob")]:
        s.upsert_user(uid, un, un)
    s.add_host(HOST)
    return s


def setup_match(s, a_squad, b_squad, **settings):
    tid = s.create_tournament("Test Cup", HOST, "ipl_classic.json")
    for k, v in settings.items():
        s.set_setting(tid, k, str(v))
    ta, tb = s.add_team(tid, "Alpha", U1), s.add_team(tid, "Beta", U2)
    for team, squad in ((ta, a_squad), (tb, b_squad)):
        for ds, pl, yr in squad:
            s.add_to_squad(team, ds, pl, yr)
        s.submit_squad(team)
    return tid, ta, tb, s.create_match(tid, ta, tb)


BAT, BOWL = "ipl_batters", "ipl_bowlers"
A_SQUAD = [(BAT, "V Kohli", 2016), (BAT, "Shubman Gill", 2023), (BOWL, "DJ Bravo", 2013), (BOWL, "HV Patel", 2021)]
B_SQUAD = [(BAT, "JC Buttler", 2022), (BAT, "DA Warner", 2016), (BOWL, "HV Patel", 2021), (BOWL, "DJ Bravo", 2013)]


def pick_all(s, mid, team):
    while (need := s.next_need(mid, team)):
        s.record_pick(mid, team, s.eligible(mid, team)[0]["id"])


def test_roles(svc):
    assert svc.is_owner(OWNER) and svc.is_host(OWNER) and svc.is_host(HOST) and not svc.is_host(U1)
    with pytest.raises(UserError):
        svc.create_tournament("x", U1, "ipl_classic.json")
    assert svc.find_user("@Alice")["id"] == U1
    with pytest.raises(UserError):
        svc.find_user("@nobody")


def test_full_match_flow(svc):
    tid, ta, tb, mid = setup_match(svc, A_SQUAD, B_SQUAD)
    with pytest.raises(UserError):                       # not started yet
        svc.record_pick(mid, ta, 1)
    svc.start_match(mid)
    pick_all(svc, mid, ta)
    assert not svc.all_picked(mid)                        # B hasn't picked
    pick_all(svc, mid, tb)
    assert svc.all_picked(mid)
    out = svc.resolve(mid)
    text = "\n".join(out.messages)
    assert "Players sent by Alpha" in text and "BATTING LEG" in text and "BOWLING LEG" in text
    assert out.finished or out.needs_tiebreak
    m = svc.match(mid)
    assert m["a_pts"] + m["b_pts"] <= 12
    if out.finished:
        assert "Alpha" in svc.format_table(tid)


def test_year_limit_per_match(svc):
    # 2016 appears twice in A's batters; per-match limit 1 -> only one of them is selectable
    squad = [(BAT, "V Kohli", 2016), (BAT, "DA Warner", 2016), (BOWL, "DJ Bravo", 2013), (BOWL, "HV Patel", 2021)]
    tid, ta, tb, mid = setup_match(svc, squad, B_SQUAD)
    svc.start_match(mid)
    first = svc.eligible(mid, ta)[0]
    svc.record_pick(mid, ta, first["id"])
    assert svc.next_need(mid, ta)[1] == 1
    assert svc.eligible(mid, ta) == []                    # the other 2016 batter is blocked
    with pytest.raises(UserError):
        svc.record_pick(mid, ta, [s for s in svc.squad_of(ta) if s["year"] == 2016 and s["id"] != first["id"]][0]["id"])


def test_year_limit_per_match_raised(svc):
    squad = [(BAT, "V Kohli", 2016), (BAT, "DA Warner", 2016), (BOWL, "DJ Bravo", 2013), (BOWL, "HV Patel", 2021)]
    tid, ta, tb, mid = setup_match(svc, squad, B_SQUAD, maxyear_match=2)
    svc.start_match(mid)
    pick_all(svc, mid, ta)                                # now possible
    assert svc.next_need(mid, ta) is None


def test_year_limit_per_tournament_counts_across_matches(svc):
    tid, ta, tb, m1 = setup_match(svc, A_SQUAD, B_SQUAD, maxyear_tourn=1)
    svc.start_match(m1)
    pick_all(svc, m1, ta)
    m2 = svc.create_match(tid, ta, tb)
    svc.start_match(m2)
    # every year in A's squad was used in match 1 and tournament limit is 1 -> nothing eligible
    assert svc.eligible(m2, ta) == []


def test_squad_rules(svc):
    tid = svc.create_tournament("T", HOST, "ipl_classic.json")
    svc.set_setting(tid, "squad_size", "2")
    t = svc.add_team(tid, "A", U1)
    svc.add_to_squad(t, BAT, "V Kohli", 2016)
    with pytest.raises(UserError):
        svc.add_to_squad(t, BAT, "V Kohli", 2016)         # duplicate
    with pytest.raises(UserError):
        svc.add_to_squad(t, BAT, "V Kohli", 1999)         # no such season
    svc.add_to_squad(t, BAT, "DA Warner", 2016)
    with pytest.raises(UserError):
        svc.add_to_squad(t, BAT, "JC Buttler", 2022)      # full
    with pytest.raises(UserError):
        svc.submit_squad(t)                               # no bowlers


def test_tied_match_goes_to_super_over(svc):
    same = [(BAT, "V Kohli", 2016), (BAT, "Shubman Gill", 2023), (BOWL, "DJ Bravo", 2013), (BOWL, "HV Patel", 2021)]
    tid, ta, tb, mid = setup_match(svc, same, same)       # identical squads, identical picks -> all ties
    svc.start_match(mid)
    pick_all(svc, mid, ta)
    pick_all(svc, mid, tb)
    out = svc.resolve(mid)
    assert out.needs_tiebreak and svc.match(mid)["status"] == "tiebreak_picking"
    pick_all(svc, mid, ta)
    pick_all(svc, mid, tb)
    out2 = svc.resolve(mid)
    assert out2.finished and svc.match(mid)["status"] == "done"
    assert "TIED" in svc.match(mid)["result"]
    row = svc.standings(tid)[0]
    assert row["t"] == 1 and row["pts"] == 1


def test_bad_settings(svc):
    tid = svc.create_tournament("T", HOST, "ipl_classic.json")
    with pytest.raises(UserError):
        svc.set_setting(tid, "nonsense", "1")
    with pytest.raises(UserError):
        svc.set_setting(tid, "squad_size", "abc")
