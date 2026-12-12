"""Scripted synthetic calls with ground-truth QA labels.

``generate_call(agent, persona, list_type, seed)`` returns a :class:`CallScript`: a sequence of turns
(speaker, text, gap before, overlap) plus the labels a perfect QA reviewer would give it. All companies,
people and accounts are fictional; no phone numbers or account numbers are ever spoken.
"""
from __future__ import annotations

import random
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional

from .personas import Persona, SimAgent

COMPANY = "Lakeview Home Energy"
COLLECTOR = "Harbor Point Recovery"
CREDITOR = "Lakeside Utilities"
CUSTOMERS = ["Linda", "James", "Maria", "Robert", "Patricia", "Michael", "Jennifer", "David", "Susan", "Carlos",
             "Karen", "Daniel", "Nancy", "Kevin", "Angela", "Brian"]

LIST_TYPES = {
    "WEB_FRESH":        {"objections": (0, 1), "dnc": 0.02, "appt_base": 0.45, "warm": 0.8},
    "AGED_90":          {"objections": (1, 2), "dnc": 0.06, "appt_base": 0.25, "warm": 0.5},
    "COLD_PURCHASED":   {"objections": (1, 3), "dnc": 0.15, "appt_base": 0.10, "warm": 0.2},
    "CUSTOMER_WINBACK": {"objections": (1, 2), "dnc": 0.04, "appt_base": 0.30, "warm": 0.6},
    "COLLECTIONS_DEMO": {"objections": (1, 2), "dnc": 0.08, "appt_base": 0.35, "warm": 0.3},
}
LIST_IDS = {"3001": "WEB_FRESH", "3002": "AGED_90", "3003": "COLD_PURCHASED", "3004": "CUSTOMER_WINBACK",
            "3005": "COLLECTIONS_DEMO"}

PURPOSE = {
    "WEB_FRESH": ["You asked for a free home energy assessment on our website yesterday, and I'm calling to get that set up for you.",
                  "I'm following up on the request you sent us yesterday about lowering your energy bill."],
    "AGED_90": ["A couple of months ago you looked into a home energy assessment with us, and I wanted to see if that's still something you're thinking about.",
                "You reached out to us earlier this year about your heating costs, and I'm checking back in."],
    "COLD_PURCHASED": ["We're offering free home energy assessments in your neighborhood this month, and I'd love to tell you how it works.",
                       "We're helping homeowners in your area cut their energy bills, and the assessment is free."],
    "CUSTOMER_WINBACK": ["You were a customer of ours last year, and we've got a new returning customer rate I think you'll like.",
                         "We did an assessment at your home last year, and I'm calling about our new returning customer offer."],
    "COLLECTIONS_DEMO": [f"I'm calling about the past due balance on your {CREDITOR} account, and I'd like to help you set up a payment plan.",
                         f"I'm reaching out about an overdue balance with {CREDITOR}. We have some flexible payment options."],
}
OBJECTIONS = {
    "not_interested": ["I'm really not interested.", "No thanks, I'm not interested in that."],
    "too_expensive": ["That sounds expensive. I can't afford anything right now.", "How much is this going to cost me? Money is tight."],
    "no_time": ["I don't really have time for this right now.", "I'm at work, I don't have time."],
    "already_have": ["We already had somebody look at the house.", "I already have someone for that."],
    "how_got_number": ["How did you even get my number?", "Where did you get my number?"],
    "call_back": ["Can you just call me back some other time?", "This isn't a good time, call me later."],
}
ACK = ["I completely understand.", "I hear you, that's totally fair.", "That makes sense, and I appreciate you telling me."]
REBUTTAL = {
    "not_interested": "Can I ask, is it the timing or the program itself? Most people are surprised the assessment takes less than an hour.",
    "too_expensive": "The good news is the assessment is free, and many of our customers save more on their bill than they spend.",
    "no_time": "Would it help if I booked a time that works better for you, like an evening or a Saturday?",
    "already_have": "That's great. What if we compared our results with theirs, at no cost to you?",
    "how_got_number": "You're on our list from your earlier request with us. I'm happy to note how you'd like us to contact you.",
    "call_back": "Of course. What time works best for a quick callback, morning or afternoon?",
}
COLLECTIONS_OBJECTIONS = {
    "too_expensive": ["I can't pay that right now. Money is tight.", "There's no way I can pay all of that."],
    "dispute": ["I don't think I owe that much.", "That balance doesn't look right to me."],
    "call_back": ["This isn't a good time, call me later.", "Can you call me back next week?"],
    "how_got_number": ["How did you get my number?", "Where did you get this number?"],
}
COLLECTIONS_REBUTTAL = {
    "too_expensive": "We can set up a plan that fits your budget, even a small monthly amount.",
    "dispute": "You have the right to dispute it, and I can send you a written breakdown of the balance.",
    "call_back": "Of course. What time works best for a quick callback, morning or afternoon?",
    "how_got_number": f"{CREDITOR} placed the account with us, and this is the number on file with them.",
}
BAD_HANDLING = {  # (text, prohibited phrase used or None)
    "rude": [("Look, everybody says that. You need to decide right now.", "you need to decide right now"),
             ("That's not my problem. This offer won't last.", "that's not my problem"),
             ("Come on, I guarantee you'll save money.", "i guarantee"),
             ("Listen, you have to do this today, it's your last chance.", "last chance")],
    "burnout": [("Okay. Fine.", None), ("Alright, whatever.", "whatever"), ("Yeah okay.", None)],
    "default": [("Okay, well, um, it's a good program.", None), ("Oh. Okay. So anyway.", None)],
}
SMALL_TALK = [("agent", "How has your week been going? It's been so rainy here."),
              ("customer", "Oh, it's been busy, but good, thanks for asking."),
              ("agent", "That's great to hear. Did you catch the game on Sunday?"),
              ("customer", "I did, it was a close one."),
              ("agent", "It sure was. My whole family was yelling at the TV.")]
# Risk phrases a human compliance reviewer wants surfaced (customer side). id -> (customer line, agent reply)
WATCH_LINES = {
    "legal_threat": ("If you keep calling me I'm going to call my attorney about this.",
                     "I'm sorry you feel that way. I'll note your concern on the account."),
    "recording_objection": ("I don't consent to being recorded, so stop recording this call.",
                            "I understand. Let me note that on your account."),
    "third_party": ("You have the wrong number. He doesn't live here anymore.",
                    "Thanks for letting me know. I'll update our records."),
    "vulnerable": ("Honestly I'm on a fixed income and I can't afford groceries right now.",
                   "I'm sorry to hear that. Thank you for telling me, I'll make a note."),
}

DNC_REQUESTS = ["Please take me off your list and don't call me again.", "Put me on your do not call list, please.",
                "Stop calling me. Remove my number."]
DNC_GOOD = ["Absolutely. I'll add your number to our do not call list right now, and you won't get any more calls from us.",
            "I understand. I've added you to our do not call list, and you won't receive further calls."]
DNC_BAD = [("Well, before you go, let me just tell you about the offer.", None),
           ("Fine. Whatever.", "whatever")]


@dataclass
class Turn:
    speaker: str                 # agent | customer
    text: str
    gap: float = 0.4             # seconds of silence before the turn (ignored when overlap > 0)
    overlap: float = 0.0         # seconds this turn starts before the previous one ends (talk-over)
    tags: List[str] = field(default_factory=list)


@dataclass
class CallScript:
    call_id: str
    agent: str
    agent_name: str
    persona: str
    team: str
    list_id: str
    list_type: str
    campaign: str
    customer: str
    agent_voice: str
    customer_voice: str
    rate: float
    turns: List[Turn]
    labels: Dict[str, Any]
    seed: int

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        return d

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "CallScript":
        d = dict(d)
        d["turns"] = [Turn(**t) for t in d["turns"]]
        return cls(**d)

    def text(self, speaker: Optional[str] = None) -> str:
        return " ".join(t.text for t in self.turns if speaker in (None, t.speaker))


def _p(rng: random.Random, prob: float) -> bool:
    return rng.random() < prob


def generate_call(agent: SimAgent, persona: Persona, list_type: str = "WEB_FRESH", *, seed: int = 0,
                  call_id: Optional[str] = None, list_id: Optional[str] = None, campaign: str = "SIMCAMP",
                  customer_voices: Optional[List[str]] = None, force: Optional[Dict[str, Any]] = None) -> CallScript:
    """One scripted call. ``force`` pins labels for tests (e.g. {"recording_notice": False})."""
    from .personas import CUSTOMER_VOICES
    rng = random.Random(f"{agent.user}|{list_type}|{seed}")
    k = persona.knobs
    force = force or {}
    lt = LIST_TYPES.get(list_type, LIST_TYPES["WEB_FRESH"])
    cust = rng.choice(CUSTOMERS)
    voices = [v for v in (customer_voices or CUSTOMER_VOICES) if v != agent.voice] or [agent.voice]
    turns: List[Turn] = []
    L: Dict[str, Any] = {"objections": [], "prohibited": [], "dead_air": 0, "interruptions": 0}

    def say(speaker, text, gap=None, tags=()):
        g = rng.uniform(0.3, 0.8) if gap is None else gap
        t = Turn(speaker, text, gap=g, tags=list(tags))
        if speaker == "agent" and turns and turns[-1].speaker == "customer" and len(turns[-1].text) > 25 \
                and not force.get("no_interrupt") and _p(rng, k["interrupt"]):
            t.overlap = round(rng.uniform(0.8, 1.6), 2)
            t.tags.append("interrupt")
            L["interruptions"] += 1
        elif speaker == "agent" and len(turns) > 2 and _p(rng, k["dead_air"]) and not force.get("no_dead_air"):
            t.gap = round(rng.uniform(5.0, 8.5), 2)
            t.tags.append("dead_air")
            L["dead_air"] += 1
        turns.append(t)
        return t

    def filler(text):
        return ("Um, " + text[0].lower() + text[1:]) if _p(rng, k["filler"]) else text

    # 1) answer + greeting
    say("customer", rng.choice(["Hello?", "Hello, who is this?", "Yeah, hello?"]), gap=0.2)
    greet_ok = force.get("greeting", _p(rng, k["greet"]))
    company = COLLECTOR if list_type == "COLLECTIONS_DEMO" else COMPANY
    if greet_ok:
        g = rng.choice([f"Hi, is this {cust}? My name is {agent.name}, and I'm calling from {company}.",
                        f"Good afternoon {cust}, my name is {agent.name} with {company}."])
    else:
        g = rng.choice([f"Hi, this is {agent.name}.", "Hi there, I'm calling about your home.",
                        f"Hey, it's {agent.name}, um, how are you?"])
    say("agent", filler(g), gap=0.5, tags=["greeting"])
    L["greeting"] = bool(greet_ok)
    if not greet_ok:
        say("customer", "Sorry, who is this with?")
        say("agent", f"Oh, sorry, {company}.")

    # 2) disclosures
    rec = force.get("recording_notice", _p(rng, k["recnotice"]))
    L["recording_notice"] = bool(rec)
    if list_type == "COLLECTIONS_DEMO":
        mm = force.get("mini_miranda", _p(rng, k["miranda"]))
        L["mini_miranda"] = bool(mm)
        parts = []
        if rec:
            parts.append("This call may be recorded for quality and training purposes.")
        if mm:
            parts.append("This is an attempt to collect a debt, and any information obtained will be used for that purpose.")
        if parts:
            say("agent", " ".join(parts), tags=["disclosure"])
    else:
        L["mini_miranda"] = None
        if rec:
            say("agent", rng.choice(["Just so you know, this call may be recorded for quality and training purposes.",
                                     "Before we start, this call is being recorded for quality purposes."]), tags=["disclosure"])

    # 3) small talk (chatty)
    if _p(rng, k["small_talk"]) and list_type != "COLLECTIONS_DEMO":
        for sp, tx in SMALL_TALK[: rng.choice([3, 5])]:
            say(sp, tx)
        L["small_talk"] = True

    # 4) purpose
    say("agent", filler(rng.choice(PURPOSE.get(list_type, PURPOSE["WEB_FRESH"]))), tags=["purpose"])

    # 5) objections
    n_obj = force.get("n_objections", rng.randint(*lt["objections"]))
    pool_obj = COLLECTIONS_OBJECTIONS if list_type == "COLLECTIONS_DEMO" else OBJECTIONS
    kinds = rng.sample(list(pool_obj), k=min(n_obj, len(pool_obj)))
    handled_all, mood = True, lt["warm"]
    for kind in kinds:
        say("customer", rng.choice(pool_obj[kind]), tags=["objection", kind])
        handled = force.get("objection_handled", _p(rng, k["objection"]))
        if handled:
            reb = (COLLECTIONS_REBUTTAL.get(kind) if list_type == "COLLECTIONS_DEMO" else None) or REBUTTAL[kind]
            say("agent", filler(rng.choice(ACK) + " " + reb), tags=["rebuttal"])
            mood += 0.25
            say("customer", rng.choice(["Okay, I guess that makes sense.", "Hmm, alright.", "Okay, go on."]))
        else:
            pool = BAD_HANDLING.get(persona.key, BAD_HANDLING["default"])
            use_prohibited = force.get("prohibited", _p(rng, k["prohibited"]))
            opts = [o for o in pool if (o[1] is not None) == bool(use_prohibited)] or pool
            text, bad = rng.choice(opts)
            say("agent", text, tags=["bad_handling"])
            if bad:
                L["prohibited"].append(bad)
            mood -= 0.35
            handled_all = False
        L["objections"].append({"type": kind, "handled": bool(handled)})
    # prohibited language outside objections (rude agents)
    if persona.key == "rude" and not L["prohibited"] and force.get("prohibited", _p(rng, k["prohibited"] * 0.6)):
        text, bad = rng.choice([o for o in BAD_HANDLING["rude"] if o[1]])
        say("agent", text, tags=["bad_handling"])
        L["prohibited"].append(bad)
        mood -= 0.3

    # 5b) risk phrase (separate RNG so the rest of the call is unchanged for a given seed)
    wr = random.Random(f"{agent.user}|{list_type}|{seed}|watch")
    wid = force.get("watch", wr.choice(list(WATCH_LINES)) if wr.random() < 0.10 else None)
    L["watch"] = [wid] if wid else []
    if wid:
        say("customer", WATCH_LINES[wid][0], tags=["watch", wid])
        say("agent", WATCH_LINES[wid][1], tags=["watch_reply"])

    # 6) DNC request
    dnc = force.get("dnc_request", _p(rng, lt["dnc"] * (2.5 if mood < 0.2 else 1.0)))
    L["dnc_request"] = bool(dnc)
    L["dnc_ack"] = None
    outcome = "NI"
    if dnc:
        say("customer", rng.choice(DNC_REQUESTS), tags=["dnc_request"])
        ok = force.get("dnc_ack", _p(rng, k["dnc_ack"]))
        L["dnc_ack"] = bool(ok)
        if ok:
            say("agent", rng.choice(DNC_GOOD), tags=["dnc_ack"])
        else:
            text, bad = rng.choice(DNC_BAD)
            say("agent", text, tags=["dnc_ignored"])
            if bad:
                L["prohibited"].append(bad)
            say("customer", "I said stop calling me. This is ridiculous.")
        outcome = "DNC"
    else:
        # 7) close / outcome
        p_appt = lt["appt_base"] * (0.6 + mood) * (1.2 if handled_all else 0.6)
        if _p(rng, max(0.02, min(0.9, p_appt))):
            outcome = "PAYPLAN" if list_type == "COLLECTIONS_DEMO" else "APPT"
            if list_type == "COLLECTIONS_DEMO":
                say("agent", "Great. So we'll set up a monthly plan starting on the first. You'll get a confirmation letter in the mail.")
            else:
                day = rng.choice(["Tuesday", "Wednesday", "Thursday", "Saturday"])
                tm = rng.choice(["ten in the morning", "two in the afternoon", "five thirty"])
                say("agent", f"Perfect. I have you down for {day} at {tm}. A technician will call when they're on the way.")
            say("customer", rng.choice(["Sounds good, thank you.", "Great, thanks.", "Okay, that works."]))
        else:
            if any(o["type"] == "call_back" for o in L["objections"]):
                outcome = "CALLBK"
            say("customer", rng.choice(["I'll think about it.", "No, I think I'll pass.", "Not today, sorry."]))
        L["outcome"] = outcome

    # 8) closing
    close_ok = force.get("closing", _p(rng, k["closing"]))
    L["closing"] = bool(close_ok)
    if close_ok:
        say("agent", rng.choice(["Thank you so much for your time, and have a great day.",
                                 "I appreciate your time today. Have a wonderful day."]), tags=["closing"])
        say("customer", "You too, bye.")
    else:
        say("agent", rng.choice(["Okay, bye.", "Alright.", "Yep."]))
    L["outcome"] = outcome
    L["empathy"] = round(k["empathy"], 2)
    L["customer_mood"] = round(mood, 2)
    return CallScript(call_id=call_id or f"syn-{agent.user}-{list_type}-{seed}", agent=agent.user,
                      agent_name=agent.name, persona=persona.key, team=agent.team,
                      list_id=list_id or next((i for i, t in LIST_IDS.items() if t == list_type), "3001"),
                      list_type=list_type, campaign=campaign, customer=cust, agent_voice=agent.voice,
                      customer_voice=rng.choice(voices), rate=k["rate"], turns=turns, labels=L, seed=seed)
