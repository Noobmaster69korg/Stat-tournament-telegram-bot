import json
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest
from statbot.db import DB
from statbot.service import Service, UserError
from statbot.stats import StatDB

OWNER, HOST, HOST2, U1, U2 = 1, 2, 3, 11, 12


@pytest.fixture()
def svc():
    s = Service(DB(":memory:"), StatDB(), OWNER)
    for uid, un in [(OWNER, "own"), (HOST, "host"), (HOST2, "host2"), (U1, "alice"), (U2, "bob")]:
        s.upsert_user(uid, un, un)
    return s


A_SQUAD = ["V Kohli", "Shubman Gill", "DJ Bravo", "HV Patel"]
B_SQUAD = ["JC Buttler", "DA Warner", "YS Chahal", "JJ Bumrah"]


def new_tournament(s, fmt="ipl_classic.json", **settings):
    tid = s.create_tournament("Test Cup", OWNER, fmt)
    s.add_tournament_host(tid, HOST)
    for k, v in settings.items():
        s.set_setting(tid, k, str(v))
    return tid


def setup_match(s, a_squad, b_squad, fmt="ipl_classic.json", **settings):
    tid = new_tournament(s, fmt, **settings)
    ta, tb = s.add_team(tid, "Alpha", U1), s.add_team(tid, "Beta", U2)
    for team, squad in ((ta, a_squad), (tb, b_squad)):
        for pl in squad:
            s.add_to_squad(team, pl)
        s.submit_squad(team)
    return tid, ta, tb, s.create_match(tid, ta, tb)


def pick_next(s, mid, team):
    need = s.next_need(mid, team)
    e = s.eligible(mid, team)[0]
    year = s.allowed_years(mid, team, need[2].dataset, e["player"])[0]
    s.record_pick(mid, team, e["id"], year)


def pick_all(s, mid, team):
    while s.next_need(mid, team):
        pick_next(s, mid, team)


# ---------------------------------------------------------------- hosts
def test_owner_creates_tournaments_and_hosts_are_per_tournament(svc):
    assert svc.is_owner(OWNER) and not svc.is_host(HOST)
    with pytest.raises(UserError):
        svc.create_tournament("x", HOST, "ipl_classic.json")          # hosts can't create tournaments
    t1 = svc.create_tournament("One", OWNER, "ipl_classic.json")
    t2 = svc.create_tournament("Two", OWNER, "ipl_classic.json")
    svc.add_tournament_host(t1, HOST)
    svc.add_tournament_host(t1, HOST2)                                  # several hosts on one tournament
    svc.add_tournament_host(t2, HOST2)
    assert svc.host_ids(t1) == [HOST, HOST2] and svc.host_ids(t2) == [HOST2]
    assert svc.is_host_of(HOST, t1) and not svc.is_host_of(HOST, t2) and svc.is_host_of(OWNER, t2)
    with pytest.raises(UserError):
        svc.require_host_of(HOST, t2)                                   # host of One can't manage Two
    assert [t["id"] for t in svc.tournaments_for_host(HOST)] == [t1]
    assert [t["id"] for t in svc.tournaments_for_host(HOST2)] == [t1, t2]
    assert svc.is_host(HOST) and not svc.is_host(U1)
    svc.remove_tournament_host(t1, HOST)
    assert svc.host_ids(t1) == [HOST2] and not svc.is_host(HOST)
    with pytest.raises(UserError):
        svc.remove_tournament_host(t1, HOST)
    assert svc.notify_ids(t2) == [HOST2]
    t3 = svc.create_tournament("Three", OWNER, "ipl_classic.json")
    assert svc.notify_ids(t3) == [OWNER]                                # nobody assigned yet -> the owner


def test_old_database_hosts_are_migrated(tmp_path):
    import sqlite3
    path = tmp_path / "old.db"
    con = sqlite3.connect(path)
    con.executescript("""CREATE TABLE tournaments(id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, host_id INTEGER,
        format_file TEXT, max_year_match INTEGER, max_year_tourn INTEGER, squad_size INTEGER,
        win_pts INTEGER DEFAULT 2, tie_pts INTEGER DEFAULT 1);
        INSERT INTO tournaments(name,host_id,format_file,max_year_match,max_year_tourn,squad_size)
        VALUES('Old cup', 7, 'ipl_classic.json', 1, 3, 15);
        CREATE TABLE matches(id INTEGER PRIMARY KEY AUTOINCREMENT, tournament_id INTEGER, team_a INTEGER,
        team_b INTEGER, status TEXT DEFAULT 'scheduled', a_pts INTEGER, b_pts INTEGER, winner_id INTEGER, result TEXT);""")
    con.commit()
    con.close()
    s = Service(DB(path), StatDB(), OWNER)
    assert s.host_ids(1) == [7]                                         # the old single host is kept
    assert s.tournament(1)["name"] == "Old cup"


# ---------------------------------------------------------------- matches
def test_full_match_flow(svc):
    tid, ta, tb, mid = setup_match(svc, A_SQUAD, B_SQUAD)
    with pytest.raises(UserError):                                       # not started yet
        svc.record_pick(mid, ta, 1, 2016)
    svc.start_match(mid)
    pick_all(svc, mid, ta)
    assert not svc.all_picked(mid)
    pick_all(svc, mid, tb)
    out = svc.resolve(mid)
    text = "\n".join(out.messages)
    assert "Players sent by Alpha" in text and "BATTING ROUND" in text
    assert out.finished or out.needs_tiebreak


def test_combined_round_adds_both_comparisons(svc):
    tid, ta, tb, mid = setup_match(svc, A_SQUAD, B_SQUAD, fmt="ipl_combined.json")
    svc.start_match(mid)
    assert len(svc._active_stage_indexes(svc.match(mid))) == 2          # batters + bowlers of the main round
    pick_all(svc, mid, ta)
    pick_all(svc, mid, tb)
    out = svc.resolve(mid)
    text = "\n".join(out.messages)
    assert "MAIN ROUND" in text and "🔹 Batters" in text and "🔹 Bowlers" in text
    m = svc.match(mid)
    # the match score is the combined points of both comparisons (max 2 comps x 2 duels x 3 criteria = 12)
    assert m["a_pts"] + m["b_pts"] <= 12
    if m["a_pts"] != m["b_pts"]:
        assert out.finished and m["winner_id"] == (ta if m["a_pts"] > m["b_pts"] else tb)


def test_tied_round_triggers_next_round_and_picks_again(svc):
    """Identical squads and identical (first-eligible) picks -> every round ties; combined format has 2 tie rounds."""
    tid, ta, tb, mid = setup_match(svc, A_SQUAD, A_SQUAD, fmt="ipl_combined.json")
    svc.start_match(mid)
    pick_all(svc, mid, ta)
    pick_all(svc, mid, tb)
    out = svc.resolve(mid)
    assert out.needs_tiebreak and svc.match(mid)["status"] == "tiebreak_picking" and svc.match(mid)["cur_round"] == 1
    assert "SUPER OVER" in out.messages[-1]
    pick_all(svc, mid, ta)                                              # second round picks (batter + bowler)
    pick_all(svc, mid, tb)
    out2 = svc.resolve(mid)
    assert out2.needs_tiebreak and svc.match(mid)["cur_round"] == 2     # still level -> third round
    assert "Level at 0-0" in out2.messages[-1] or "Level at" in out2.messages[-1]
    pick_all(svc, mid, ta)
    pick_all(svc, mid, tb)
    out3 = svc.resolve(mid)
    assert out3.finished and svc.match(mid)["status"] == "done"
    assert "TIED" in svc.match(mid)["result"]
    row = svc.standings(tid)[0]
    assert row["t"] == 1 and row["pts"] == 1


def test_tie_break_round_decides_the_match(svc):
    spec = _spec(rounds=[{"name": "Round 1", "when": "always", "components": [_comp()]},
                         {"name": "Round 2", "when": "if_tied", "components": [_comp(name="Batters again")]}])
    tid = svc.create_challenge(U1, -100, "G", svc.save_format(U1, spec), invited_id=None)
    mid = svc.accept_challenge(tid, U2)
    a, b = svc.match(mid)["team_a"], svc.match(mid)["team_b"]
    for team in (a, b):
        svc.record_pick_free(mid, team, "V Kohli", 2016)                 # identical -> level after round 1
    out = svc.resolve(mid)
    assert out.needs_tiebreak and not out.finished
    svc.record_pick_free(mid, a, "V Kohli", 2015)                        # 505 runs ...
    svc.record_pick_free(mid, b, "A Chopra", 2008)                       # ... against 42 runs
    out = svc.resolve(mid)
    m = svc.match(mid)
    assert out.finished and m["winner_id"] == a
    assert m["a_pts"] > m["b_pts"] and "win the match" in m["result"]       # the deciding round's points


def test_year_limit_is_per_player_season_and_applies_to_every_round(svc):
    tid, ta, tb, mid = setup_match(svc, A_SQUAD, B_SQUAD)              # per-match year limit 1
    svc.start_match(mid)
    kohli = next(s for s in svc.squad_of(ta) if s["player"] == "V Kohli")
    svc.record_pick(mid, ta, kohli["id"], 2016)
    assert 2016 not in svc.allowed_years(mid, ta, "ipl_batters", "V Kohli")
    assert 2015 in svc.allowed_years(mid, ta, "ipl_batters", "V Kohli")
    with pytest.raises(UserError):
        svc.record_pick(mid, ta, kohli["id"], 2016)
    svc.record_pick(mid, ta, kohli["id"], 2015)                         # same player again, other year: fine
    # other players are NOT affected by Kohli 2016 ...
    assert svc.year_allowed(mid, ta, 2016, "ipl_batters", "DJ Bravo") is None
    # ... and later rounds (after a tie) obey the same limit
    svc.db.run("UPDATE matches SET status='tiebreak_picking', cur_round=2 WHERE id=?", mid)
    assert "V Kohli 2016 as a batter" in svc.year_allowed(mid, ta, 2016, "ipl_batters", "V Kohli")


def test_year_limit_per_tournament_counts_across_matches(svc):
    tid, ta, tb, m1 = setup_match(svc, A_SQUAD, B_SQUAD, maxyear_tourn=1)
    svc.start_match(m1)
    k = next(s for s in svc.squad_of(ta) if s["player"] == "V Kohli")
    svc.record_pick(m1, ta, k["id"], 2016)
    m2 = svc.create_match(tid, ta, tb)
    svc.start_match(m2)
    assert 2016 not in svc.allowed_years(m2, ta, "ipl_batters", "V Kohli")
    assert 2015 in svc.allowed_years(m2, ta, "ipl_batters", "V Kohli")


def test_squad_rules(svc):
    tid = new_tournament(svc, squad_size=2)
    t = svc.add_team(tid, "A", U1)
    svc.add_to_squad(t, "V Kohli")
    with pytest.raises(UserError):
        svc.add_to_squad(t, "V Kohli")
    with pytest.raises(UserError):
        svc.add_to_squad(t, "Nobody Real")
    svc.add_to_squad(t, "DA Warner")
    with pytest.raises(UserError):
        svc.add_to_squad(t, "JC Buttler")
    t2 = svc.add_team(tid, "B", U2)
    svc.add_to_squad(t2, "V Kohli")
    with pytest.raises(UserError):
        svc.submit_squad(t2)


def test_bad_settings(svc):
    tid = new_tournament(svc)
    with pytest.raises(UserError):
        svc.set_setting(tid, "nonsense", "1")
    with pytest.raises(UserError):
        svc.set_setting(tid, "squad_size", "abc")


# ---------------------------------------------------------------- formats & single matches
def _comp(**over):
    c = {"name": "Batters", "dataset": "ipl_batters", "picks_per_team": 1,
         "criteria": [{"stat": "Runs", "label": "Runs", "better": "high", "decimals": 0}]}
    c.update(over)
    return c


def _spec(**over):
    spec = {"name": "X", "defaults": {"max_year_match": 1},
            "rounds": [{"name": "R1", "when": "always", "components": [_comp()]}]}
    spec.update(over)
    return spec


def test_format_validation_and_roundtrip(svc):
    ref = svc.save_format(U1, _spec())
    assert ref.startswith("db:") and svc.format_by_ref(ref).rounds[0].components[0].criteria[0].stat == "Runs"
    assert (ref, "X (temporary)") in svc.list_formats(U1) and ref not in [r for r, _ in svc.list_formats(U2)]
    r = lambda **k: {"name": "R", "components": [_comp()], **k}
    bad = [_spec(name=" "), _spec(rounds=[]),
           _spec(rounds=[r(components=[])]),
           _spec(rounds=[r(components=[_comp(criteria=[])])]),
           _spec(rounds=[r(components=[_comp(picks_per_team=9)])]),
           _spec(rounds=[r(components=[_comp(dataset="nope")])]),
           _spec(rounds=[r(components=[_comp(criteria=[{"stat": "NotAColumn", "label": "x", "better": "high"}])])]),
           _spec(rounds=[r(name=" ")]),                                             # every round needs a name
           _spec(rounds=[r(components=[_comp()] * 5)])]
    for b in bad:
        with pytest.raises(UserError):
            svc.save_format(U1, b)


def test_old_custom_format_in_database_still_works(svc):
    import json
    legacy = {"name": "Old", "defaults": {"max_year_match": 1}, "legs": [{
        "name": "Bat", "dataset": "ipl_batters", "picks_per_team": 1,
        "criteria": [{"stat": "Runs", "label": "Runs", "better": "high", "decimals": 0}]}]}
    fid = svc.db.run("INSERT INTO formats(owner_id,name,spec) VALUES(?,?,?)", U1, "Old", json.dumps(legacy))
    fmt = svc.format_by_ref(f"db:{fid}")
    assert fmt.rounds[0].name == "Bat" and fmt.rounds[0].components[0].picks_per_team == 1


def test_single_match_with_combined_round_and_tie_break(svc):
    spec = _spec(rounds=[
        {"name": "Round 1", "when": "always", "components": [
            _comp(picks_per_team=1),
            _comp(name="Bowlers", dataset="ipl_bowlers", picks_per_team=1,
                  criteria=[{"stat": "Wkts", "label": "Wickets", "better": "high", "decimals": 0}])]},
        {"name": "Round 2", "when": "if_tied", "components": [_comp()]}])
    ref = svc.save_format(U1, spec)
    tid = svc.create_challenge(U1, -100, "G", ref, invited_id=None)
    assert svc.is_single(tid) and svc.tournaments_for_host(OWNER) == []
    with pytest.raises(UserError):
        svc.accept_challenge(tid, U1)
    mid = svc.accept_challenge(tid, U2)
    m = svc.match(mid)
    a, b = m["team_a"], m["team_b"]
    svc.record_pick_free(mid, a, "V Kohli", 2016)
    with pytest.raises(UserError):
        svc.record_pick_free(mid, a, "V Kohli", 1999)
    assert svc.next_need(mid, a)[2].dataset == "ipl_bowlers"
    svc.record_pick_free(mid, a, "DJ Bravo", 2013)
    svc.record_pick_free(mid, b, "V Kohli", 2016)                        # identical picks on both sides -> tie
    svc.record_pick_free(mid, b, "DJ Bravo", 2013)
    out = svc.resolve(mid)
    assert out.needs_tiebreak and svc.match(mid)["cur_round"] == 1
    with pytest.raises(UserError):
        svc.record_pick_free(mid, a, "V Kohli", 2016)                    # the year limit also applies to round 2
    svc.record_pick_free(mid, a, "V Kohli", 2015)
    svc.record_pick_free(mid, b, "DA Warner", 2016)
    assert svc.resolve(mid).finished


def test_invited_challenge_only_for_invited(svc):
    ref = svc.save_format(U1, _spec())
    tid = svc.create_challenge(U1, -100, "G", ref, invited_id=U2)
    with pytest.raises(UserError):
        svc.accept_challenge(tid, 99)
    svc.accept_challenge(tid, U2)


# ---------------------------------------------------------------- new in v7
def _bat_comp(picks=1):
    return _comp(picks_per_team=picks)


def _bowl_comp(picks=1):
    return _comp(name="Bowlers", dataset="ipl_bowlers", picks_per_team=picks,
                 criteria=[{"stat": "Wkts", "label": "Wickets", "better": "high", "decimals": 0}])


def test_batting_and_bowling_year_limits_are_separate(svc):
    """Narine 2024 as a batter must never block Narine 2024 as a bowler (nor any 2024 bowler)."""
    spec = _spec(rounds=[{"name": "R1", "when": "always", "components": [_bat_comp(), _bowl_comp()]}])
    tid = svc.create_challenge(U1, -100, "G", svc.save_format(U1, spec), invited_id=None)
    mid = svc.accept_challenge(tid, U2)
    a = svc.match(mid)["team_a"]
    svc.record_pick_free(mid, a, "SP Narine", 2024)                       # as a batter
    assert svc.year_allowed(mid, a, 2024, "ipl_bowlers", "SP Narine") is None   # bowling 2024 is untouched
    assert svc.year_allowed(mid, a, 2024, "ipl_batters", "SP Narine") is not None   # same batter-season again: blocked
    assert svc.year_allowed(mid, a, 2024, "ipl_batters", "V Kohli") is None     # another batter, same year: fine
    assert (2024, None) in svc.free_year_options(mid, a, "SP Narine")
    svc.record_pick_free(mid, a, "SP Narine", 2024)                       # as a bowler: accepted


def test_year_options_show_reason_for_blocked_seasons(svc):
    tid = svc.create_challenge(U1, -100, "G", svc.save_format(U1, _spec(rounds=[
        {"name": "R", "when": "always", "components": [_bat_comp(2)]}])), invited_id=None)
    mid = svc.accept_challenge(tid, U2)
    a = svc.match(mid)["team_a"]
    svc.record_pick_free(mid, a, "SP Narine", 2024)
    assert dict(svc.free_year_options(mid, a, "V Kohli"))[2024] is None        # other players' seasons don't block Kohli
    opts = dict(svc.free_year_options(mid, a, "SP Narine"))
    assert 2026 in opts and 2024 in opts                                   # every season is listed ...
    assert opts[2026] is None and "SP Narine 2024 as a batter was already used 1x" in opts[2024]   # ... blocked ones say why


def _play_main(svc, mid, a_pick, b_pick):
    m = svc.match(mid)
    svc.record_pick_free(mid, m["team_a"], *a_pick)
    svc.record_pick_free(mid, m["team_b"], *b_pick)
    return svc.resolve(mid)


def test_any_number_of_rounds_and_a_decided_round_ends_the_match(svc):
    rounds = [{"name": n, "components": [_bat_comp()]} for n in ("One", "Two", "Three", "Four", "Five", "Six")]
    ref = svc.save_format(U1, _spec(rounds=rounds))                          # six rounds are fine
    assert len(svc.format_by_ref(ref).rounds) == 6
    tid = svc.create_challenge(U1, -100, "G", ref, invited_id=None)
    mid = svc.accept_challenge(tid, U2)
    out = _play_main(svc, mid, ("V Kohli", 2016), ("A Chopra", 2008))        # round 1 is not tied -> match over
    m = svc.match(mid)
    assert out.finished and not out.needs_tiebreak and m["status"] == "done" and "win the match" in m["result"]


def test_tied_rounds_keep_going_until_one_is_decided(svc):
    rounds = [{"name": n, "components": [_bat_comp()]} for n in ("One", "Two", "Three")]
    tid = svc.create_challenge(U1, -100, "G", svc.save_format(U1, _spec(rounds=rounds)), invited_id=None)
    mid = svc.accept_challenge(tid, U2)
    out = _play_main(svc, mid, ("V Kohli", 2016), ("V Kohli", 2016))         # identical picks -> round 1 tied
    assert out.needs_tiebreak and svc.match(mid)["cur_round"] == 1 and svc.stage_round_name(mid, 1) == "Two"
    m = svc.match(mid)
    svc.record_pick_free(mid, m["team_a"], "V Kohli", 2015)
    svc.record_pick_free(mid, m["team_b"], "V Kohli", 2015)
    out = svc.resolve(mid)                                                   # round 2 tied as well
    assert out.needs_tiebreak and svc.match(mid)["cur_round"] == 2
    svc.record_pick_free(mid, m["team_a"], "V Kohli", 2014)
    svc.record_pick_free(mid, m["team_b"], "A Chopra", 2008)
    out = svc.resolve(mid)
    m = svc.match(mid)
    assert out.finished and m["winner_id"] == m["team_a"] and "Three" in "\n".join(out.messages).title()


def test_delete_saved_format(svc):
    ref = svc.save_format(U1, _spec())
    with pytest.raises(UserError):
        svc.delete_format(U2, ref)                                           # not yours
    tid = svc.create_tournament("T", OWNER, ref)
    with pytest.raises(UserError):
        svc.delete_format(U1, ref)                                           # a tournament uses it
    ref2 = svc.save_format(U1, _spec(name="Y"))
    assert svc.delete_format(U1, ref2) == "Y"
    assert ref2 not in [r for r, _ in svc.list_formats(U1)]
    # a finished friendly match no longer blocks deletion
    ref3 = svc.save_format(U1, _spec(name="Z"))
    c = svc.create_challenge(U1, -100, "G", ref3, invited_id=None)
    with pytest.raises(UserError):
        svc.delete_format(U1, ref3)                                 # challenge still open
    svc.cancel_challenge(c, U1)
    svc.delete_format(U1, ref3)


def test_owner_can_delete_any_format_including_builtins(svc):
    mine = svc.save_format(U1, _spec(name="Hostmade"))
    assert ("db:" + mine[3:], "Hostmade (by " + svc.user_label(U1) + ") (temporary)") in svc.my_formats(OWNER)
    assert any(ref == "ipl_classic.json" for ref, _ in svc.my_formats(OWNER))
    assert not any(ref.endswith(".json") for ref, _ in svc.my_formats(U1))           # others never see built-ins
    with pytest.raises(UserError):
        svc.delete_format(U1, "ipl_classic.json")                                    # only the owner may
    assert svc.delete_format(OWNER, mine) == "Hostmade"                              # someone else's custom format
    assert svc.delete_format(OWNER, "ipl_classic.json")
    assert "ipl_classic.json" not in [r for r, _ in svc.list_formats(OWNER)]         # hidden everywhere
    assert "ipl_combined.json" in [r for r, _ in svc.list_formats(OWNER)]


def _reveal_match(svc, reveal):
    rounds = [{"name": n, "components": [_bat_comp()]} for n in ("One", "Two")]
    spec = _spec(rounds=rounds, reveal=reveal)
    tid = svc.create_challenge(U1, -100, "G", svc.save_format(U1, spec), invited_id=None)
    mid = svc.accept_challenge(tid, U2)
    return mid, _play_main(svc, mid, ("V Kohli", 2016), ("V Kohli", 2016))      # round 1 is tied


def test_tied_round_is_revealed_right_away_by_default(svc):
    mid, out = _reveal_match(svc, "each_round")
    text = "\n".join(out.messages)
    assert out.needs_tiebreak and "V Kohli 2016" in text and "Players sent by" in text


def test_tied_round_can_stay_hidden_until_the_match_ends(svc):
    mid, out = _reveal_match(svc, "at_end")
    text = "\n".join(out.messages)
    assert out.needs_tiebreak and "V Kohli" not in text and "hidden until the match is over" in text
    assert "ended level at 0-0" in text and "TWO" in text                       # but the tie and the next round are announced
    m = svc.match(mid)
    svc.record_pick_free(mid, m["team_a"], "V Kohli", 2015)
    svc.record_pick_free(mid, m["team_b"], "A Chopra", 2008)
    out = svc.resolve(mid)
    final = "\n".join(out.messages)
    assert out.finished and "reveal the players of the earlier rounds" in final
    assert final.index("V Kohli 2016") < final.index("V Kohli 2015") < final.index("win the match")   # round 1 first, then 2
    assert svc.db.all("SELECT 1 FROM held_messages") == []                       # nothing left over


def test_hidden_rounds_are_revealed_even_if_the_last_round_is_also_tied(svc):
    mid, out = _reveal_match(svc, "at_end")
    m = svc.match(mid)
    svc.record_pick_free(mid, m["team_a"], "V Kohli", 2015)
    svc.record_pick_free(mid, m["team_b"], "V Kohli", 2015)
    out = svc.resolve(mid)
    final = "\n".join(out.messages)
    assert out.finished and "V Kohli 2016" in final and "Match TIED" in final


def test_invalid_reveal_value_is_rejected(svc):
    with pytest.raises(UserError):
        svc.save_format(U1, _spec(reveal="later"))


# ------------------------------------------------------------- the 16 new datasets (v13)
def test_all_datasets_load_and_every_registered_stat_exists(svc):
    import pandas as pd
    stats = svc.stats
    assert len(stats.datasets()) == 18                                    # 2 IPL + 16 international
    for key in stats.datasets():
        cols = set(stats.frames[key].columns)
        reg = stats.registry[key]
        assert {"Player", "Year"} <= cols and reg.get("group") and reg.get("category"), key
        for stat in reg["stats"]:
            assert stat in cols, f"{key}: stat {stat} has no column"
            assert pd.to_numeric(stats.frames[key][stat], errors="coerce").notna().any(), f"{key}: {stat} is empty"
    groups = dict(svc.dataset_groups())
    assert list(groups) == ["IPL", "Test", "ODI", "T20I", "ODI World Cup", "T20 World Cup"]
    assert len(groups["Test"]) == 4 and len(groups["ODI World Cup"]) == 2


def test_international_names_are_unique_and_match_across_files(svc):
    stats = svc.stats
    # the same player has the same name in batting, bowling, all-rounder and keeper files
    for key in ("test_batting", "test_allrounder", "test_wk", "odi_batting", "t20i_batting"):
        assert "V Kohli" in stats._years[key], key
    ids = {}
    for key, df in stats.frames.items():
        if "PlayerID" not in df.columns:
            continue
        for pid, name in zip(df.PlayerID, df.Player):
            assert ids.setdefault(pid, name) == name                       # one id -> one name, everywhere
    names = {}
    for pid, name in ids.items():
        assert names.setdefault(name, pid) == pid                          # one name -> one id
    assert any(n.startswith("Imran Khan (") for n in names)                # clashing names keep the country
    assert "Imran Khan" not in names


def test_known_values_in_new_data(svc):
    assert svc.stats.get("odiWC_batting", "V Kohli", 2023)["Runs"] == 765
    k = svc.stats.get("test_batting", "V Kohli", 2023)
    assert (k["Runs"], k["Ave"]) == (671, 55.91)
    dh = svc.stats.get("test_wk", "MS Dhoni", 2006)
    assert (dh["Dis"], dh["Ct"], dh["St"], dh["MD_num"]) == (44, 36, 8, 4)
    assert svc.stats.get("test_bowling", "SK Warne", 2005)["Wkts"] == 96


def test_year_stats_text_shows_only_the_rounds_stats(svc):
    comp = {"name": "Test batters", "dataset": "test_batting", "picks_per_team": 1,
            "criteria": [{"stat": "Runs", "label": "Runs", "better": "high", "decimals": 0},
                         {"stat": "Ave", "label": "Average", "better": "high", "decimals": 2}]}
    spec = _spec(rounds=[{"name": "R", "components": [comp]}])
    tid = svc.create_challenge(U1, -100, "G", svc.save_format(U1, spec), invited_id=None)
    mid = svc.accept_challenge(tid, U2)
    a = svc.match(mid)["team_a"]
    opts = svc.free_year_options(mid, a, "V Kohli")
    text = svc.year_stats_text(mid, a, "V Kohli", opts)
    lines = text.splitlines()
    assert lines[0] == "Season: Runs | Average"                            # only this round's categories
    assert "2023: 671 | 55.91" in lines
    assert "Hundreds" not in text and "Strike" not in text
    assert len(lines) == 1 + len(opts)


# ------------------------------------------------------------- v14: permanent vs temporary formats, broadcast targets
def test_only_owner_formats_are_permanent_and_public(svc):
    own = svc.save_format(OWNER, _spec(name="Owner cup"))
    theirs = svc.save_format(U1, _spec(name="Alice private"))
    assert (own, "⭐ Owner cup") in svc.list_formats(U2)                      # everybody sees the owner's formats
    assert theirs not in [r for r, _ in svc.list_formats(U2)]                # ... but not someone else's
    assert (theirs, "Alice private (temporary)") in svc.list_formats(U1)     # the maker still sees their own
    assert any(r == theirs for r, _ in svc.list_formats(OWNER))              # the owner can pick it for a tournament
    names = [n for n, _ in svc.available_formats()]
    assert "Owner cup" in names and "Alice private" not in names             # /available_formats: permanent only
    assert "IPL Classic" in names                                            # built-ins are included
    assert all("Round 1" in d for _, d in svc.available_formats())           # each comes with its description


def test_unused_temporary_formats_are_purged_but_used_ones_and_owner_ones_stay(svc):
    import time
    keep_owner = svc.save_format(OWNER, _spec(name="Owner"))
    unused = svc.save_format(U1, _spec(name="Unused"))
    used = svc.save_format(U1, _spec(name="Used"))
    svc.create_tournament("T", OWNER, used)
    old = int(time.time()) - 8 * 86400
    svc.db.run("UPDATE formats SET created_at=?", old)
    assert svc.purge_temporary_formats() == 1                                 # only 'Unused' goes
    refs = {r for r, _ in svc.list_formats(OWNER)}
    assert keep_owner in refs and used in refs and unused not in refs
    fresh = svc.save_format(U2, _spec(name="Fresh"))
    assert svc.purge_temporary_formats() == 0 and fresh in {r for r, _ in svc.list_formats(U2)}


def test_old_formats_get_permanent_flag_for_owner_on_start(svc):
    svc.db.run("INSERT INTO formats(owner_id,name,spec) VALUES(?,?,?)", OWNER, "Legacy", json.dumps(_spec(name="Legacy")))
    from statbot.service import Service
    Service(svc.db, svc.stats, OWNER)                                        # a restart
    assert svc.db.one("SELECT permanent FROM formats WHERE name='Legacy'")["permanent"] == 1


def test_broadcast_targets(svc):
    for uid in (OWNER, U1, U2):
        svc.upsert_user(uid, f"u{uid}", f"User {uid}")
    svc.note_chat(-1001, "Group A")
    svc.note_chat(-1002, "Group B")
    svc.note_chat(-1002, "Group B", active=False)                            # the bot was removed from B
    tid = svc.create_tournament("T", OWNER, "ipl_classic.json")
    svc.link_group(tid, -1003, "Linked group")                               # known from a tournament link
    svc.mark_dm(U2, False)                                                   # U2 blocked the bot
    groups, users = svc.broadcast_targets()
    assert sorted(groups) == [-1003, -1001]
    assert U1 in users and OWNER not in users and U2 not in users            # owner and blocked users left out


# ---------------------------------------------------------------- v15: removing things, squad details
def test_builtin_format_can_be_hidden_even_if_a_tournament_uses_it_and_restored(svc):
    tid = svc.create_tournament("T", OWNER, "ipl_classic.json")
    assert svc.delete_format(OWNER, "ipl_classic.json")                      # used, but hiding is harmless
    assert "ipl_classic.json" not in [r for r, _ in svc.list_formats(OWNER)]
    assert svc.format_by_ref(svc.tournament(tid)["format_file"]).name        # the tournament still works
    assert svc.restore_builtin_formats(OWNER) == 1
    assert "ipl_classic.json" in [r for r, _ in svc.list_formats(OWNER)]
    with pytest.raises(UserError):
        svc.restore_builtin_formats(U1)


def test_custom_format_in_use_names_the_tournament_and_frees_up_after_deleting_it(svc):
    ref = svc.save_format(OWNER, _spec(name="Mine"))
    tid = svc.create_tournament("T", OWNER, ref)
    with pytest.raises(UserError, match=f"#{tid}"):
        svc.delete_format(OWNER, ref)
    with pytest.raises(UserError):
        svc.delete_tournament(HOST, tid)                                      # owner only
    assert svc.delete_tournament(OWNER, tid) == "T"
    assert svc.delete_format(OWNER, ref) == "Mine"


def test_delete_tournament_removes_everything_that_belongs_to_it(svc):
    tid, ta, tb, mid = setup_match(svc, A_SQUAD, B_SQUAD)
    svc.link_group(tid, -5, "G")
    svc.start_match(mid)
    pick_all(svc, mid, ta)
    other = new_tournament(svc)
    svc.delete_tournament(OWNER, tid)
    for table, col in (("teams", "tournament_id"), ("matches", "tournament_id"), ("groups", "tournament_id"),
                       ("tournament_hosts", "tournament_id")):
        assert svc.db.one(f"SELECT COUNT(*) n FROM {table} WHERE {col}=?", tid)["n"] == 0
    assert svc.db.one("SELECT COUNT(*) n FROM squad")["n"] == 0
    assert svc.db.one("SELECT COUNT(*) n FROM picks")["n"] == 0
    assert svc.tournament(other)                                              # others untouched
    with pytest.raises(UserError):
        svc.tournament(tid)


def test_remove_team_change_owner_and_delete_match_permissions(svc):
    tid, ta, tb, mid = setup_match(svc, A_SQUAD, B_SQUAD)
    with pytest.raises(UserError):
        svc.remove_team(HOST2, ta)                                            # not a host of this tournament
    with pytest.raises(UserError, match="already has matches"):
        svc.remove_team(HOST, ta)                                             # hosts only before matches exist
    assert svc.set_team_owner(HOST, ta, U2) == U1                             # a host may reassign
    with pytest.raises(UserError):
        svc.set_team_owner(HOST, ta, U2)
    with pytest.raises(UserError):
        svc.set_team_owner(HOST2, ta, U1)
    svc.start_match(mid)
    with pytest.raises(UserError):
        svc.delete_match(HOST, mid)                                           # started: owner only
    svc.delete_match(OWNER, mid)
    assert svc.matches_of(tid) == []
    assert svc.remove_team(HOST, ta) == ("Alpha", 0)                          # no matches now: host may remove
    m2 = svc.create_match(tid, tb, svc.add_team(tid, "Gamma", U1))
    assert svc.remove_team(OWNER, tb) == ("Beta", 1)                          # owner removes team and its match
    assert svc.db.one("SELECT 1 FROM matches WHERE id=?", m2) is None
    assert [t["name"] for t in svc.teams_of(tid)] == ["Gamma"]


def test_squad_usage_counts_only_finished_matches_and_squad_access(svc):
    tid, ta, tb, mid = setup_match(svc, A_SQUAD, B_SQUAD, maxyear_tourn=1, maxyear_match=1)
    svc.start_match(mid)
    pick_all(svc, mid, ta)
    assert svc.squad_usage(tid, ta) == []                                     # nothing leaks while the match runs
    pick_all(svc, mid, tb)
    out = svc.resolve(mid)
    while not out.finished:
        for team in (ta, tb):
            pick_all(svc, mid, team)
        out = svc.resolve(mid)
    use = svc.squad_usage(tid, ta)
    assert use and all(u["n"] == 1 for u in use)
    assert svc.find_team_by_name(tid, "  alpha ")["id"] == ta
    with pytest.raises(UserError, match="Teams: Alpha, Beta"):
        svc.find_team_by_name(tid, "Nope")
    svc.link_group(tid, -77, "G")
    assert svc.can_see_squad(U2, -77, True, tid) and not svc.can_see_squad(U2, -78, True, tid)
    assert svc.can_see_squad(U1, U1, False, tid) and svc.can_see_squad(HOST, HOST, False, tid)
    assert not svc.can_see_squad(99, 99, False, tid)


# ---------------------------------------------------------------- v16: co-owners, make permanent
def test_team_can_have_several_owners(svc):
    tid = new_tournament(svc)
    team = svc.add_team(tid, "Alpha", U1)
    svc.add_team_owner(HOST, team, U2)
    assert svc.owners_of(team) == [U1, U2] and svc.is_team_owner(team, U2)
    assert [t["id"] for t in svc.teams_owned_by(U2)] == [team]
    with pytest.raises(UserError):
        svc.add_team_owner(HOST, team, U2)                                  # already an owner
    with pytest.raises(UserError):
        svc.add_team_owner(HOST2, team, HOST2)                              # not a host of this tournament
    svc.remove_team_owner(OWNER, team, U1)                                  # main owner leaves: U2 takes over
    assert svc.owners_of(team) == [U2] and svc.team(team)["owner_id"] == U2
    with pytest.raises(UserError, match="at least one owner"):
        svc.remove_team_owner(OWNER, team, U2)
    svc.add_team_owner(OWNER, team, U1)
    svc.set_team_owner(OWNER, team, HOST)                                   # transfer: only one owner afterwards
    assert svc.owners_of(team) == [HOST] and svc.teams_owned_by(U1) == []


def test_old_database_teams_get_their_owner_in_team_owners(svc):
    tid = new_tournament(svc)
    team = svc.add_team(tid, "Alpha", U1)
    svc.db.run("DELETE FROM team_owners")                                   # like a database from before v16
    Service(svc.db, svc.stats, OWNER)
    assert svc.owners_of(team) == [U1] and svc.is_team_owner(team, U1)


def test_both_owners_can_pick_and_either_one_fills_the_slot(svc):
    tid, ta, tb, mid = setup_match(svc, A_SQUAD, B_SQUAD)
    svc.add_team_owner(OWNER, ta, U2)
    svc.start_match(mid)
    pick_all(svc, mid, ta)
    assert svc.next_need(mid, ta) is None


def test_owner_makes_a_temporary_format_permanent(svc):
    ref = svc.save_format(U1, _spec(name="Alice Cup"))
    assert "Alice Cup" not in [n for n, _ in svc.available_formats()]
    with pytest.raises(UserError):
        svc.make_format_permanent(U1, ref)                                  # only the owner may
    with pytest.raises(UserError):
        svc.make_format_permanent(OWNER, "ipl_classic.json")
    assert svc.make_format_permanent(OWNER, ref) == "Alice Cup"
    assert "Alice Cup" in [n for n, _ in svc.available_formats()]
    svc.db.run("UPDATE formats SET created_at=1 WHERE id=?", int(ref[3:]))
    assert svc.purge_temporary_formats() == 0                               # never purged now


# ---------------------------------------------------------------- v17: tournament structure
def _tour(svc, ref, n, **settings):
    svc.rng.seed(7)
    tid = svc.create_tournament("Cup", OWNER, "ipl_classic.json")
    svc.add_tournament_host(tid, HOST)
    for k, v in settings.items():
        svc.set_setting(tid, k, str(v))
    svc.set_tformat(HOST, tid, ref)
    teams = [svc.add_team(tid, f"T{i}", U1) for i in range(1, n + 1)]
    return tid, teams


def _finish(svc, mid, winner="a", n_rounds=1, dec=1, a=1, b=0):
    m = svc.match(mid)
    w = {"a": m["team_a"], "b": m["team_b"], None: None}[winner]
    svc.db.run("UPDATE matches SET status='done', winner_id=?, a_pts=?, b_pts=?, n_rounds=?, dec_round=?, result='x' "
               "WHERE id=?", w, a, b, n_rounds, dec, mid)


def _play_out(svc, tid, winner=lambda m: "a", limit=500):
    """Finish every scheduled match (as the callback says) until the tournament has nothing left to play."""
    for _ in range(limit):
        ms = svc.db.all("SELECT * FROM matches WHERE tournament_id=? AND status='scheduled' ORDER BY id", tid)
        if not ms:
            return
        _finish(svc, ms[0]["id"], winner(ms[0]))
        svc.progress_tournament(tid)
    raise AssertionError("tournament never ended")


def test_builtin_tournament_formats_are_valid_and_described(svc):
    refs = svc.public_tformats()
    assert len(refs) == 9
    for ref, spec in refs:
        svc.validate_tformat(spec)
        assert svc.describe_tformat(spec)
    names = [s["name"] for _, s in refs]
    assert "Single Round Robin + IPL Playoffs" in names and "QKT format (Super 3 KO)" in names


def test_tournament_format_validation(svc):
    bad = [
        {"name": "x", "stages": []},
        {"name": "", "stages": [{"type": "rr1", "qualify": 4}, {"type": "ipl"}]},
        {"name": "x", "stages": [{"type": "rr1", "qualify": 3}, {"type": "ipl"}]},            # IPL needs 4
        {"name": "x", "stages": [{"type": "rr1", "qualify": 4}, {"type": "super3"}]},         # Super 3 needs 3
        {"name": "x", "stages": [{"type": "ipl"}, {"type": "rr1"}]},                          # playoffs only last
        {"name": "x", "stages": [{"type": "rr1"}, {"type": "rr1"}]},                          # nobody qualifies
        {"name": "x", "stages": [{"type": "groups", "groups": 2, "inner": "rr1", "qualify": 2}]},
    ]
    for spec in bad:
        with pytest.raises(UserError):
            svc.validate_tformat(spec)
    svc.validate_tformat({"name": "ok", "stages": [{"type": "groups", "groups": 2, "inner": "rr2", "qualify": 2},
                                                   {"type": "classic"}]})


def test_single_round_robin_then_ipl_playoffs(svc):
    tid, teams = _tour(svc, "single_ipl.json", 5)
    msgs = svc.start_tournament(HOST, tid)
    assert "Stage 1" in msgs[0]
    ms = svc.matches_of(tid)
    assert len(ms) == 10 and all(m["stage"] == 0 for m in ms)
    pairs = {frozenset((m["team_a"], m["team_b"])) for m in ms}
    assert len(pairs) == 10                                                 # every pair exactly once
    with pytest.raises(UserError):
        svc.start_tournament(HOST, tid)                                      # only once
    _play_out(svc, tid, winner=lambda m: "a")
    t = svc.tournament(tid)
    assert t["champion"] and t["tstage"] == 2                                # finished
    labels = [m["label"] for m in svc.matches_of(tid) if m["stage"] == 1]
    assert labels == ["Qualifier 1", "Eliminator", "Qualifier 2", "Final"]
    final = [m for m in svc.matches_of(tid) if m["label"] == "Final"][0]
    assert t["champion"] == final["winner_id"]
    assert "Champion" in svc.format_table(tid, 1)


def test_playoff_shapes_for_classic_and_super3(svc):
    for ref, n, labels in (("double_classic.json", 5, ["Semi-final 1", "Semi-final 2", "Final"]),
                           ("single_super3.json", 4, ["Semi-final", "Final"])):
        tid, teams = _tour(svc, ref, n)
        svc.start_tournament(HOST, tid)
        _play_out(svc, tid, winner=lambda m: "b")
        assert [m["label"] for m in svc.matches_of(tid) if m["stage"] == 1] == labels
        assert svc.tournament(tid)["champion"]
    svc.db.run("DELETE FROM matches")


def test_ipl_pairings_follow_the_table(svc):
    tid, teams = _tour(svc, "single_ipl.json", 5)
    svc.start_tournament(HOST, tid)
    for i, m in enumerate(svc.matches_of(tid)):                              # T1 always wins, T5 always loses
        order = {t: k for k, t in enumerate(teams)}
        w = "a" if order[m["team_a"]] < order[m["team_b"]] else "b"
        _finish(svc, m["id"], w)
    svc.progress_tournament(tid)
    po = {m["label"]: m for m in svc.matches_of(tid) if m["stage"] == 1}
    assert {po["Qualifier 1"]["team_a"], po["Qualifier 1"]["team_b"]} == {teams[0], teams[1]}
    assert {po["Eliminator"]["team_a"], po["Eliminator"]["team_b"]} == {teams[2], teams[3]}   # 5th is out
    _finish(svc, po["Qualifier 1"]["id"], "a")                               # T1 to the final, T2 to Qualifier 2
    _finish(svc, po["Eliminator"]["id"], "a")                                # T3 survives
    svc.progress_tournament(tid)
    q2 = [m for m in svc.matches_of(tid) if m["label"] == "Qualifier 2"][0]
    assert {q2["team_a"], q2["team_b"]} == {teams[1], teams[2]}


def test_tied_playoff_match_is_replayed(svc):
    tid, teams = _tour(svc, "single_super3.json", 4)
    svc.start_tournament(HOST, tid)
    _play_out_stage = lambda: [(_finish(svc, m["id"], "a"), svc.progress_tournament(tid)) for m in
                               svc.db.all("SELECT * FROM matches WHERE tournament_id=? AND status='scheduled'", tid)]
    _play_out_stage()
    semi = [m for m in svc.matches_of(tid) if m["label"] == "Semi-final"][0]
    _finish(svc, semi["id"], None, a=2, b=2)
    out = svc.progress_tournament(tid)
    assert "replayed" in "\n".join(out)
    replay = [m for m in svc.matches_of(tid) if m["label"].endswith("(replay)")][0]
    assert (replay["team_a"], replay["team_b"]) == (semi["team_a"], semi["team_b"])
    _finish(svc, replay["id"], "b")
    svc.progress_tournament(tid)
    final = [m for m in svc.matches_of(tid) if m["label"] == "Final"][0]
    assert semi["team_b"] in (final["team_a"], final["team_b"])


def test_points_table_deficit_nrr_and_priority(svc):
    tid = svc.create_tournament("Free", OWNER, "ipl_classic.json")            # free mode: matches made by hand
    svc.add_tournament_host(tid, HOST)
    a, b, c = (svc.add_team(tid, f"T{i}", U1) for i in (1, 2, 3))
    m1 = svc.create_match(tid, a, b)                                         # A beats B in round 1 of 3, 5-1
    _finish(svc, m1, "a", n_rounds=3, dec=1, a=5, b=1)
    m2 = svc.create_match(tid, b, c)                                         # B beats C in the last round, 3-2
    _finish(svc, m2, "a", n_rounds=3, dec=3, a=3, b=2)
    m3 = svc.create_match(tid, c, a)                                         # tie
    _finish(svc, m3, None, n_rounds=3, dec=3, a=1, b=1)
    rows = {r["team"]: r for r in svc.stage_table(tid, 0)}
    assert rows["T1"]["deficit"] == 3 and rows["T1"]["nrr"] == 4             # R - r + 1 = 3 - 1 + 1
    assert rows["T2"]["deficit"] == -3 + 1 and rows["T2"]["nrr"] == -4 + 1   # lost 3, won +1 (last round)
    assert rows["T3"]["deficit"] == -1 and rows["T3"]["nrr"] == -1
    assert (rows["T1"]["pts"], rows["T1"]["w"], rows["T1"]["t"]) == (3, 1, 1)
    assert [r["team"] for r in svc.stage_table(tid, 0)] == ["T1", "T2", "T3"]      # pts 3, 2, 1
    svc.set_setting(tid, "win_pts", "3")
    assert rows["T1"]["pts"] == 3 and svc.stage_table(tid, 0)[0]["pts"] == 4
    svc.set_setting(tid, "priority", "nrr, deficit, pts")
    assert svc.tournament(tid)["priority"] == "nrr,deficit,pts"
    with pytest.raises(UserError):
        svc.set_setting(tid, "priority", "pts,pts,nrr")


def test_groups_super_stage_and_playoffs(svc):
    tid, teams = _tour(svc, "qkt_ipl.json", 12)
    msgs = "\n".join(svc.start_tournament(HOST, tid))
    assert "Group A" in msgs and "Group D" in msgs
    ms = svc.matches_of(tid)
    assert len(ms) == 12 and {m["grp"] for m in ms} == {1, 2, 3, 4}          # 4 groups of 3, single round robin
    groups = {}
    for r in svc.db.all("SELECT * FROM stage_teams WHERE tournament_id=? AND stage=0", tid):
        groups.setdefault(r["grp"], []).append(r["team_id"])
    assert sorted(len(v) for v in groups.values()) == [3, 3, 3, 3]
    order = {t: k for k, t in enumerate(teams)}
    for m in ms:
        _finish(svc, m["id"], "a" if order[m["team_a"]] < order[m["team_b"]] else "b")
    out = svc.progress_tournament(tid)
    assert any("Qualified" in o for o in out)
    t = svc.tournament(tid)
    assert t["tstage"] == 1 and svc.stage_title(t, 1) == "Super 8"
    assert len(svc.matches_of(tid)) == 12 + 28                               # 8 teams, single round robin
    _play_out(svc, tid)
    assert svc.tournament(tid)["champion"]
    assert len([m for m in svc.matches_of(tid) if m["stage"] == 2]) == 4


def test_bad_team_counts_are_reported(svc):
    tid, _ = _tour(svc, "qkt_ipl.json", 10)
    with pytest.raises(UserError, match="multiple of 4"):
        svc.start_tournament(HOST, tid)
    tid2, _ = _tour(svc, "single_ipl.json", 4)
    with pytest.raises(UserError, match="can't|Lower"):
        svc.start_tournament(HOST, tid2)                                      # 4 teams can't send 4 on


def test_disqualify_promote_advance_and_free_mode(svc):
    tid, teams = _tour(svc, "single_ipl.json", 6)
    svc.start_tournament(HOST, tid)
    svc.disqualify_team(HOST, tid, teams[0])                                  # their fixtures disappear
    assert all(teams[0] not in (m["team_a"], m["team_b"]) for m in svc.matches_of(tid))
    assert len(svc.matches_of(tid)) == 10                                     # 5 teams left, 10 pairs
    with pytest.raises(UserError):
        svc.disqualify_team(HOST, tid, teams[0])
    assert svc.stage_table(tid, 0)[-1]["dq"] == 1                             # shown last
    svc.promote_team(HOST, tid, teams[5])
    ms = svc.matches_of(tid)
    for m in ms[:3]:
        _finish(svc, m["id"], "a")
    out = svc.advance_stage(HOST, tid)                                        # ends the stage early
    assert any("Qualified" in o for o in out)
    seeds = [r["team_id"] for r in svc._stage_team_rows(tid, 1)]
    assert len(seeds) == 4 and teams[5] in seeds and teams[0] not in seeds    # promoted team is in, DQ'd team is out
    with pytest.raises(UserError):
        svc.promote_team(HOST, tid, teams[1])                                 # playoffs are the last stage
    # free mode stays as before
    free = svc.create_tournament("Free", OWNER, "ipl_classic.json")
    svc.add_tournament_host(free, HOST)
    with pytest.raises(UserError, match="free fixtures"):
        svc.start_tournament(HOST, free)
    assert svc.format_table(free).startswith("📊 Free - standings")


def _pick_row(svc, mid, team, stage, slot, dataset, player, year):
    svc.db.run("INSERT INTO picks(match_id,team_id,stage,slot,dataset,player,year) VALUES(?,?,?,?,?,?,?)",
               mid, team, stage, slot, dataset, player, year)


def test_limits_per_stage_and_category(svc):
    tid, teams = _tour(svc, "single_ipl.json", 5, maxyear_match=0)
    svc.start_tournament(HOST, tid)
    a = teams[0]
    m0 = svc.matches_of(tid)[0]["id"]
    m1 = svc.create_match(tid, teams[0], teams[1])
    svc.db.run("UPDATE matches SET stage=1 WHERE id=?", m1)
    _pick_row(svc, m0, a, 0, 0, "ipl_batters", "V Kohli", 2016)
    assert svc.year_allowed(m1, a, 2016, "ipl_batters", "V Kohli") is None              # no extra rule yet
    svc.add_limit(HOST, tid, [0, 1], "", 1)                                              # stages 1 and 2 share one use
    assert "already used 1x" in svc.year_allowed(m1, a, 2016, "ipl_batters", "V Kohli")
    assert svc.year_allowed(m1, a, 2015, "ipl_batters", "V Kohli") is None               # other years are fine
    assert svc.year_allowed(m1, teams[1], 2016, "ipl_batters", "V Kohli") is None        # limits are per team
    for r in svc.limits_of(tid):
        svc.remove_limit(HOST, tid, r["id"])
    svc.add_limit(HOST, tid, [1], "", 1)                                                 # stage 2 alone: stage 1 use doesn't count
    assert svc.year_allowed(m1, a, 2016, "ipl_batters", "V Kohli") is None
    svc.add_limit(HOST, tid, [0], "ipl_bowlers", 1)                                      # a category rule skips other categories
    _pick_row(svc, m0, a, 1, 0, "ipl_bowlers", "V Kohli", 2016)
    assert svc.year_allowed(m0, a, 2016, "ipl_batters", "V Kohli") is None
    assert svc.year_allowed(m0, a, 2016, "ipl_bowlers", "V Kohli") is not None
    with pytest.raises(UserError):
        svc.add_limit(HOST, tid, [9], "", 1)
    with pytest.raises(UserError):
        svc.add_limit(HOST2, tid, [0], "", 1)                                            # hosts of this tournament only
    assert "stage 1" in svc.describe_limit(svc.tournament(tid), svc.limits_of(tid)[-1])


def test_single_category_rule_and_shapeshift(svc):
    tid, teams = _tour(svc, "single_ipl.json", 5, maxyear_match=0)
    svc.start_tournament(HOST, tid)
    a = teams[0]
    svc.add_to_squad(a, "V Kohli")
    m0 = svc.matches_of(tid)[0]["id"]
    _pick_row(svc, m0, a, 0, 0, "ipl_batters", "V Kohli", 2016)
    assert svc.year_allowed(m0, a, 2016, "ipl_bowlers", "V Kohli") is None               # free by default
    svc.set_setting(tid, "categories", "single")
    why = svc.year_allowed(m0, a, 2016, "ipl_bowlers", "V Kohli")
    assert why and "one category" in why
    assert svc.year_allowed(m0, a, 2015, "ipl_bowlers", "V Kohli") is None               # only that player-year
    assert svc.year_allowed(m0, a, 2016, "ipl_batters", "V Kohli") is None               # same category is fine
    with pytest.raises(UserError):
        svc.set_setting(tid, "categories", "weird")
    rid, team_name, what = svc.request_shapeshift(U1, tid, ["T1", "kohli", "2016"])
    assert (team_name, what) == ("T1", "V Kohli 2016")
    with pytest.raises(UserError, match="already"):
        svc.request_shapeshift(U1, tid, ["T1", "kohli", "2016"])
    with pytest.raises(UserError):
        svc.resolve_shapeshift(HOST2, rid, True)                                          # not a host here
    svc.resolve_shapeshift(HOST, rid, True)
    assert svc.year_allowed(m0, a, 2016, "ipl_bowlers", "V Kohli") is None
    with pytest.raises(UserError):
        svc.resolve_shapeshift(HOST, rid, False)                                          # already decided
    with pytest.raises(UserError, match="Usage|find that team|squad players"):
        svc.request_shapeshift(U1, tid, ["Nope", "kohli", "2016"])


def test_squad_usage_shows_stage_limits_and_stats(svc):
    tid, teams = _tour(svc, "single_ipl.json", 5, maxyear_tourn=3)
    svc.start_tournament(HOST, tid)
    a = teams[0]
    svc.add_limit(HOST, tid, [0], "", 1)
    m = svc.matches_of(tid)[0]
    _finish(svc, m["id"], "a")
    pa = m["team_a"]
    _pick_row(svc, m["id"], pa, 0, 0, "ipl_batters", "V Kohli", 2016)
    _pick_row(svc, m["id"], pa, 1, 0, "ipl_bowlers", "R Ashwin", 2016)
    use = {u["player"]: u for u in svc.squad_usage(tid, pa)}
    assert use["V Kohli"]["left"] == 0 and use["R Ashwin"]["left"] == 0                  # stage 1 rule: 1 use
    svc.db.run("DELETE FROM limits")
    assert {u["left"] for u in svc.squad_usage(tid, pa)} == {2}                          # only maxyear_tourn=3 left
    svc.db.run("UPDATE tournaments SET max_year_tourn=0 WHERE id=?", tid)
    assert {u["left"] for u in svc.squad_usage(tid, pa)} == {None}
    # stats: round 0 won 3-1 by team a
    svc.db.run("INSERT INTO round_results(match_id,round_idx,a_pts,b_pts) VALUES(?,?,?,?)", m["id"], 0, 3, 1)
    svc.db.run("INSERT INTO round_results(match_id,round_idx,a_pts,b_pts) VALUES(?,?,?,?)", m["id"], 1, 0, 2)
    _pick_row(svc, m["id"], m["team_b"], 0, 0, "ipl_batters", "RG Sharma", 2016)
    rows = {(r["player"], r["year"]): r for r in svc.tournament_stats(tid)}
    assert (rows[("V Kohli", 2016)]["w"], rows[("V Kohli", 2016)]["l"]) == (1, 0)
    assert (rows[("R Ashwin", 2016)]["w"], rows[("R Ashwin", 2016)]["l"]) == (0, 1)
    assert rows[("RG Sharma", 2016)]["l"] == 1
    assert [r["player"] for r in svc.tournament_stats(tid, "kohli")] == ["V Kohli"]


def test_custom_tournament_format_permanence_and_deletion(svc):
    spec = {"name": "My Cup", "stages": [{"type": "rr1", "qualify": 3}, {"type": "super3"}]}
    ref = svc.save_tformat(HOST, spec)
    assert ref not in [r for r, _ in svc.public_tformats()] and ref in [r for r, _ in svc.available_tformats(HOST)]
    assert ref not in [r for r, _ in svc.available_tformats(U2)]
    with pytest.raises(UserError):
        svc.make_tformat_permanent(HOST, ref)
    svc.make_tformat_permanent(OWNER, ref)
    assert ref in [r for r, _ in svc.public_tformats()]
    tid = svc.create_tournament("T", OWNER, "ipl_classic.json")
    svc.add_tournament_host(tid, HOST)
    svc.set_tformat(HOST, tid, ref)
    with pytest.raises(UserError, match="used by"):
        svc.delete_tformat(OWNER, ref)
    svc.set_tformat(HOST, tid, "")
    assert svc.delete_tformat(OWNER, ref) == "My Cup"
    with pytest.raises(UserError):
        svc.delete_tformat(OWNER, "single_ipl.json")
    t2 = svc.save_tformat(U1, spec)
    svc.db.run("UPDATE tformats SET created_at=1 WHERE id=?", int(t2[3:]))
    svc.purge_temporary_tformats()
    assert not svc.db.one("SELECT 1 FROM tformats WHERE id=?", int(t2[3:]))


def test_real_match_in_a_structured_tournament_records_rounds_for_the_table(svc):
    ref = svc.save_tformat(OWNER, {"name": "Just a league", "stages": [{"type": "rr1"}]})
    tid = svc.create_tournament("League", OWNER, "ipl_classic.json")
    svc.add_tournament_host(tid, HOST)
    svc.set_tformat(HOST, tid, ref)
    ta, tb, tc = svc.add_team(tid, "Alpha", U1), svc.add_team(tid, "Beta", U2), svc.add_team(tid, "Gamma", U2)
    for team, squad in ((ta, A_SQUAD), (tb, B_SQUAD), (tc, B_SQUAD)):
        for pl in squad:
            svc.add_to_squad(team, pl)
        svc.submit_squad(team)
    svc.start_tournament(HOST, tid)
    m = svc.matches_of(tid)[0]
    svc.start_match(m["id"])
    for team in (m["team_a"], m["team_b"]):
        pick_all(svc, m["id"], team)
    out = svc.resolve(m["id"])
    while not out.finished:                                                   # keep playing tied rounds
        for team in (m["team_a"], m["team_b"]):
            pick_all(svc, m["id"], team)
        out = svc.resolve(m["id"])
    done = svc.match(m["id"])
    assert done["n_rounds"] == 3 and 1 <= done["dec_round"] <= 3 and done["stage"] == 0
    assert svc.db.one("SELECT COUNT(*) n FROM round_results WHERE match_id=?", m["id"])["n"] == done["dec_round"]
    rows = {r["id"]: r for r in svc.stage_table(tid, 0)}
    if done["winner_id"]:
        assert rows[done["winner_id"]]["deficit"] == 3 - done["dec_round"] + 1
    assert svc.progress_tournament(tid) == []                                 # the other matches are still to play
    _play_out(svc, tid)
    assert svc.tournament(tid)["champion"] and svc.tournament(tid)["tstage"] == 1


def test_each_category_can_have_its_own_limit_in_a_four_category_tournament(svc):
    cats = ("test_batting", "test_bowling", "test_allrounder", "test_wk")
    comps = [_comp(name=c, dataset=c, criteria=[{"stat": svc.stats.registry[c]["stats"][0]["stat"]
                                                 if isinstance(svc.stats.registry[c]["stats"], list)
                                                 else list(svc.stats.registry[c]["stats"])[0],
                                                 "label": "x", "better": "high", "decimals": 0}]) for c in cats]
    ref = svc.save_format(OWNER, _spec(name="Test BBAW", rounds=[{"name": "R1", "components": comps}]))
    tid = svc.create_tournament("BBAW", OWNER, ref)
    svc.add_tournament_host(tid, HOST)
    svc.set_setting(tid, "maxyear_match", "0")
    ta, tb = svc.add_team(tid, "Alpha", U1), svc.add_team(tid, "Beta", U2)
    mid = svc.create_match(tid, ta, tb)
    assert svc.format_datasets(tid) == sorted(cats)                         # the wizard lists all four
    for cat, n in zip(cats, (1, 1, 2, 2)):                                  # batters/bowlers 1, all-rounders/keepers 2
        svc.add_limit(HOST, tid, [], cat, n)
    for i, cat in enumerate(cats):
        _pick_row(svc, mid, ta, i, 0, cat, "V Kohli", 2016)
    blocked = {c: svc.year_allowed(mid, ta, 2016, c, "V Kohli") is not None for c in cats}
    assert blocked == {"test_batting": True, "test_bowling": True, "test_allrounder": False, "test_wk": False}
    _pick_row(svc, mid, ta, 2, 1, "test_allrounder", "V Kohli", 2016)
    _pick_row(svc, mid, ta, 3, 1, "test_wk", "V Kohli", 2016)
    assert svc.year_allowed(mid, ta, 2016, "test_allrounder", "V Kohli") is not None   # now at 2
    assert svc.year_allowed(mid, ta, 2016, "test_wk", "V Kohli") is not None


def test_host_can_stop_a_match_in_progress_and_restart_it(svc):
    tid, ta, tb, mid = setup_match(svc, A_SQUAD, B_SQUAD)
    with pytest.raises(UserError, match="in progress"):
        svc.stop_match(HOST, mid)                                             # still scheduled
    svc.start_match(mid)
    pick_all(svc, mid, ta)
    assert svc.db.one("SELECT COUNT(*) n FROM picks WHERE match_id=?", mid)["n"] > 0
    with pytest.raises(UserError):
        svc.stop_match(HOST2, mid)                                            # not a host of this tournament
    svc.stop_match(HOST, mid)
    m = svc.match(mid)
    assert m["status"] == "scheduled" and m["cur_round"] == 0
    assert svc.db.one("SELECT COUNT(*) n FROM picks WHERE match_id=?", mid)["n"] == 0
    svc.start_match(mid)                                                      # and it can be played again, fully
    out = None
    while not out or not out.finished:
        for team in (ta, tb):
            pick_all(svc, mid, team)
        out = svc.resolve(mid)
    assert svc.match(mid)["status"] == "done"
    with pytest.raises(UserError, match="in progress"):
        svc.stop_match(HOST, mid)                                             # finished matches use /set_result


def test_host_can_correct_a_result_and_the_table_follows(svc):
    tid = svc.create_tournament("Free", OWNER, "ipl_classic.json")
    svc.add_tournament_host(tid, HOST)
    a, b = svc.add_team(tid, "T1", U1), svc.add_team(tid, "T2", U2)
    m = svc.create_match(tid, a, b)
    with pytest.raises(UserError, match="isn't finished"):
        svc.set_result(HOST, m, a)
    _finish(svc, m, "a", n_rounds=3, dec=1, a=5, b=1)
    rows = {r["team"]: r for r in svc.stage_table(tid, 0)}
    assert rows["T1"]["w"] == 1 and rows["T1"]["deficit"] == 3
    msgs = svc.set_result(HOST, m, b)                                         # the host says T2 actually won
    assert "corrected" in msgs[0] and "T2 win" in svc.match(m)["result"]
    rows = {r["team"]: r for r in svc.stage_table(tid, 0)}
    assert rows["T2"]["w"] == 1 and rows["T2"]["pts"] == 2 and rows["T1"]["l"] == 1 and rows["T2"]["deficit"] == 3
    svc.set_result(OWNER, m, None)                                            # then it was a tie after all
    rows = {r["team"]: r for r in svc.stage_table(tid, 0)}
    assert rows["T1"]["t"] == rows["T2"]["t"] == 1 and rows["T1"]["pts"] == 1 and rows["T1"]["deficit"] == 0
    with pytest.raises(UserError, match="one of the two"):
        svc.set_result(HOST, m, 9999)
    with pytest.raises(UserError):
        svc.set_result(HOST2, m, a)


def test_result_corrections_are_locked_once_later_stages_depend_on_them(svc):
    tid, teams = _tour(svc, "single_ipl.json", 5)
    svc.start_tournament(HOST, tid)
    first = svc.matches_of(tid)[0]["id"]
    for m in svc.matches_of(tid):
        _finish(svc, m["id"], "a")
    svc.progress_tournament(tid)                                              # playoffs begin, stage 1 is over
    with pytest.raises(UserError, match="already over"):
        svc.set_result(HOST, first, None)
    po = {m["label"]: m for m in svc.matches_of(tid) if m["stage"] == 1}
    _finish(svc, po["Qualifier 1"]["id"], "a")
    _finish(svc, po["Eliminator"]["id"], "a")
    svc.progress_tournament(tid)                                              # Qualifier 2 now exists
    with pytest.raises(UserError, match="Later playoff matches"):
        svc.set_result(HOST, po["Qualifier 1"]["id"], po["Qualifier 1"]["team_b"])
    q2 = [m for m in svc.matches_of(tid) if m["label"] == "Qualifier 2"][0]
    _play_out(svc, tid)
    with pytest.raises(UserError, match="over"):
        svc.set_result(HOST, q2["id"], q2["team_b"])


def test_stat_directions_are_right_in_every_dataset(svc):
    """Runs-type stats: higher is better. Bowling average, economy, bowling strike rate and ducks: lower is better."""
    for key, ds in svc.stats.registry.items():
        for col, st in ds["stats"].items():
            label = st["label"].lower()
            if col in ("Bowl_Ave", "Bowl_SR", "Econ", "0") or ("bowling" in label and ("average" in label or "strike" in label)):
                assert st["better"] == "low", (key, col)
            if col in ("Runs", "Wkts", "100", "50", "4s", "6s", "Dis", "Ct", "St"):
                assert st["better"] == "high", (key, col)
    # in Test all-rounders the column called SR is the BOWLING strike rate (balls per wicket)
    sr = svc.stats.registry["test_allrounder"]["stats"]["SR"]
    assert sr["better"] == "low" and "owling" in sr["label"]
    # in ODI / T20I all-rounders there are two: batting (higher) and bowling (lower)
    for k in ("odi_allrounder", "t20i_allrounder"):
        st = svc.stats.registry[k]["stats"]
        assert st["SR"]["better"] == "high" and "atting" in st["SR"]["label"]
        assert st["Bowl_SR"]["better"] == "low"


def test_formats_saved_with_the_wrong_test_allrounder_sr_direction_are_fixed_on_start(svc):
    comp = _comp(name="AR", dataset="test_allrounder",
                 criteria=[{"stat": "SR", "label": "Strike rate", "better": "high", "decimals": 2}])
    ref = svc.save_format(OWNER, _spec(name="Old AR", rounds=[{"name": "R1", "components": [comp]}]))
    Service(svc.db, svc.stats, OWNER)                                          # like a restart
    fixed = json.loads(svc.db.one("SELECT spec FROM formats WHERE id=?", int(ref[3:]))["spec"])
    crit = fixed["rounds"][0]["components"][0]["criteria"][0]
    assert crit["better"] == "low" and crit["label"] == "Bowling strike rate"
