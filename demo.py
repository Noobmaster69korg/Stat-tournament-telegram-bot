"""Terminal demo: plays one combined round (batters + bowlers), no Telegram needed.  python demo.py"""
from statbot.engine import MatchFormat, Pick, RoundResult, play_component
from statbot.render import round_messages
from statbot.stats import StatDB

db = StatDB()
rnd = MatchFormat.load("formats/ipl_combined.json").rounds[0]
bat, bowl = rnd.components
rr = RoundResult(rnd, [
    play_component(db, bat, [Pick("V Kohli", 2016), Pick("Shubman Gill", 2023)],
                   [Pick("JC Buttler", 2022), Pick("DA Warner", 2016)]),
    play_component(db, bowl, [Pick("DJ Bravo", 2013), Pick("HV Patel", 2021)],
                   [Pick("HV Patel", 2021), Pick("DJ Bravo", 2013)])])
print("\n\n".join(round_messages(rr, "RCB", "RR", (0, 0))))
