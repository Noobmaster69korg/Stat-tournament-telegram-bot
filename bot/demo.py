"""Terminal demo: plays one batting leg, no Telegram needed.  python demo.py"""
from statbot.engine import MatchFormat, Pick, play_leg
from statbot.render import render_leg
from statbot.stats import StatDB

db = StatDB()
leg = MatchFormat.load("formats/ipl_classic.json").legs[0]
res = play_leg(db, leg,
               [Pick("V Kohli", 2016), Pick("Shubman Gill", 2023)],
               [Pick("JC Buttler", 2022), Pick("DA Warner", 2016)])
print(render_leg(res, "RCB", "RR"))
