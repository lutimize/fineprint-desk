"""Contest notices: loading, clause splitting and the screeners' base checks.

The base checks are deliberately literal, like a person skimming the section a
rule is about. What they miss is what the desk learns: lessons come back from
Meko and are applied to every clause (see desk.Arbiter).
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from datetime import date

DATA = os.path.join(os.path.dirname(__file__), "data")
DATE = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")
MONEY = re.compile(r"(USD|KRW|EUR|\$)\s?([\d,]+)")


@dataclass
class Clause:
    ref: str          # e.g. "C05/Final round/1"
    section: str
    text: str


@dataclass
class Notice:
    id: str
    title: str
    organizer: str
    body: str
    sections: dict[str, str]
    expected: str = ""          # ground truth for evaluation only; agents never read it
    heldout: bool = False
    clauses: list[Clause] = field(default_factory=list)

    @property
    def public_text(self) -> str:
        return f"# {self.title}\nOrganizer: {self.organizer}\n\n{self.body.strip()}\n"


def parse_notice(text: str) -> Notice:
    meta, body = {}, text
    if text.startswith("---"):
        _, head, body = text.split("---", 2)
        for line in head.strip().splitlines():
            k, _, v = line.partition(":")
            meta[k.strip()] = v.strip()
    sections: dict[str, str] = {}
    current = "Overview"
    for line in body.strip().splitlines():
        if line.startswith("## "):
            current = line[3:].strip()
            sections.setdefault(current, "")
        elif line.strip():
            sections[current] = (sections.get(current, "") + " " + line.strip()).strip()
    n = Notice(id=meta["id"], title=meta["title"], organizer=meta.get("organizer", ""), body=body,
               sections=sections, expected=meta.get("expected", ""), heldout=meta.get("heldout") == "true")
    for sec, txt in sections.items():
        for i, s in enumerate(split_sentences(txt), 1):
            n.clauses.append(Clause(f"{n.id}/{sec}/{i}", sec, s))
    return n


def split_sentences(text: str) -> list[str]:
    parts = re.split(r"(?<=[.;])\s+(?=[A-Z])", text.strip())
    return [p.strip() for p in parts if p.strip()]


def load_cases(ids: list[str] | None = None) -> list[Notice]:
    folder = os.path.join(DATA, "cases")
    out = []
    for name in sorted(os.listdir(folder)):
        if name.endswith(".md"):
            with open(os.path.join(folder, name), encoding="utf-8") as f:
                n = parse_notice(f.read())
            if ids is None or n.id in ids:
                out.append(n)
    return out


# --- findings ---------------------------------------------------------------

@dataclass
class Finding:
    agent: str
    rule: str
    verdict: str            # STOP, GO, NOTE
    clause: Clause
    why: str
    evidence: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {"agent": self.agent, "rule": self.rule, "verdict": self.verdict, "why": self.why,
                "clause": {"ref": self.clause.ref, "section": self.clause.section, "text": self.clause.text},
                "evidence": self.evidence}


def age_on(born: str, on: date) -> int:
    b = date.fromisoformat(born)
    return on.year - b.year - ((on.month, on.day) < (b.month, b.day))


def check_eligibility(n: Notice, profile: dict, as_of: date) -> list[Finding]:
    """Reads the Eligibility section only."""
    out: list[Finding] = []
    age = age_on(profile["born"], as_of)
    for c in n.clauses:
        if c.section.lower() != "eligibility":
            continue
        t = c.text.lower()
        lo = hi = None
        if m := re.search(r"(?:aged )?between (\d+) and (\d+)|aged (\d+) to (\d+)", t):
            g = [x for x in m.groups() if x]
            lo, hi = int(g[0]), int(g[1])
        elif m := re.search(r"(\d+) or older", t):
            lo = int(m.group(1))
        elif m := re.search(r"under (\d+)", t):
            hi = int(m.group(1)) - 1
        if lo is not None or hi is not None:
            ok = (lo is None or age >= lo) and (hi is None or age <= hi)
            rng = (f"{lo}-{hi}" if lo is not None and hi is not None else
                   f"{lo} or older" if lo is not None else f"{hi} or younger")
            out.append(Finding("eligibility", "R-AGE", "GO" if ok else "STOP", c,
                               f"applicant is {age}; notice allows {rng}", {"profile_fact": "born"}))
        if m := re.search(r"(?i:residents of|living in|must reside in) ([A-Z][A-Za-z ]+?)(?= aged| only|[.,;]|$)", c.text):
            place = m.group(1).strip()
            ok = place.lower() in (profile["city"].lower(), profile["country"].lower())
            out.append(Finding("eligibility", "R-RESIDENCE", "GO" if ok else "STOP", c,
                               f"notice limits to {place}; applicant lives in {profile['city']}, {profile['country']}",
                               {"profile_fact": "city"}))
        if re.search(r"four-year university|4-year university|graduate students only", t):
            ok = profile["education"] not in ("two-year college",)
            out.append(Finding("eligibility", "R-EDUCATION", "GO" if ok else "STOP", c,
                               f"notice requires a four-year university; applicant is at a {profile['education']}",
                               {"profile_fact": "education"}))
        if re.search(r"pre-founders?|not registered a business|no registered business|unregistered", t):
            ok = not profile["owns_business"]
            out.append(Finding("eligibility", "R-BUSINESS", "GO" if ok else "STOP", c,
                               "notice excludes registered businesses; applicant owns a "
                               f"{profile.get('business_note', 'business')}", {"profile_fact": "owns_business"}))
        if re.search(r"\bteams? only\b|must (?:apply|enter|register) as a team|team of at least", t):
            out.append(Finding("eligibility", "R-TEAM", "STOP", c, "a team is required; applicant works alone",
                               {"profile_fact": "works_alone"}))
        elif re.search(r"individual|solo|anyone|one .* per person", t) and \
                not any(f.rule == "R-TEAM" for f in out):
            out.append(Finding("eligibility", "R-TEAM", "GO", c, "individuals may enter", {"profile_fact": "works_alone"}))
    return out


def check_logistics(n: Notice, profile: dict, as_of: date) -> list[Finding]:
    """Fees and paid tools anywhere; deadline in Submission; mandatory in-person events anywhere."""
    out: list[Finding] = []
    for c in n.clauses:
        t = c.text.lower()
        if re.search(r"\b(entry|registration|participation|submission|handling|festival|application) fee\b", t) \
                and not re.search(r"\bno (\w+ )?fee\b|\bfree\b", t):
            m = MONEY.search(c.text)
            amt = f"{m.group(1)} {m.group(2)}" if m else "amount not stated"
            out.append(Finding("logistics", "R-FEE", "STOP", c, f"fee charged: {amt}", {"amount": amt}))
        elif re.search(r"\bfree\b|\bno (\w+ )?fee\b|free of charge", t) and c.section.lower() in ("eligibility", "fees"):
            out.append(Finding("logistics", "R-FEE", "GO", c, "no fee"))
        if re.search(r"must use .*\b(pro|premium|paid|subscription|licen[cs]e)\b", t) or \
                (re.search(r"\bmust use\b", t) and re.search(r"per month|/month|plan \(", t)):
            m = MONEY.search(c.text)
            amt = f"{m.group(1)} {m.group(2)}" if m else "price not stated"
            out.append(Finding("logistics", "R-TOOL", "STOP", c, f"paid tool required ({amt})", {"amount": amt}))
        if c.section.lower() == "submission" and (m := re.search(r"\bby (\d{4}-\d{2}-\d{2})", c.text)):
            d = date.fromisoformat(m.group(1))
            ok = d >= as_of
            out.append(Finding("logistics", "R-DEADLINE", "GO" if ok else "STOP", c,
                               f"deadline {d.isoformat()} is {'after' if ok else 'before'} screening date {as_of.isoformat()}"))
        if re.search(r"in-person|in person|on-site|offline", t) and re.search(r"mandatory|must attend|required to attend", t) \
                and "optional" not in t:
            dates = DATE.findall(c.text)
            clash = [e for e in profile.get("calendar", []) if e["date"] in dates]
            if clash:
                out.append(Finding("logistics", "R-INPERSON", "STOP", c,
                                   f"mandatory event on {', '.join(dates)} clashes with: {clash[0]['what']}",
                                   {"profile_fact": "calendar", "calendar_entry": clash[0]}))
            else:
                out.append(Finding("logistics", "R-INPERSON", "GO", c,
                                   f"mandatory event on {', '.join(dates) or 'a date not stated'}; no clash, plan travel"))
        if re.search(r"ai[- ]generated .*not (allowed|permitted)|\bno ai\b", t):
            out.append(Finding("logistics", "R-AIPOLICY", "NOTE", c, "AI-generated content banned; constraint for the entry"))
    return out


# --- lessons and facts written into Meko as text with a parseable trailer -----

TRAILER = re.compile(r"\[([a-z_]+=[^\]]*)\]\s*$")


def parse_trailer(text: str) -> dict:
    m = TRAILER.search(text or "")
    if not m:
        return {}
    out = {}
    for part in m.group(1).split(";"):
        k, _, v = part.strip().partition("=")
        if k:
            out[k.strip()] = v.strip()
    return out


def lesson_text(lesson_id: str, summary: str, verdict: str, triggers: list[str], unless: list[str],
                learned_from: str, by: str, epoch: int = 1) -> str:
    return (f"LESSON {lesson_id}: {summary} "
            f"[lesson={lesson_id}; verdict={verdict}; triggers={'|'.join(triggers)}; unless={'|'.join(unless)}; "
            f"learned_from={learned_from}; by={by}; epoch={epoch}]")


def lesson_applies(lesson: dict, clause_text: str) -> str | None:
    """Return the trigger phrase that fires on this clause, or None."""
    t = clause_text.lower()
    unless = [u for u in lesson.get("unless", "").split("|") if u.strip()]
    if any(u.lower() in t for u in unless):
        return None
    for trig in lesson.get("triggers", "").split("|"):
        if trig.strip() and trig.strip().lower() in t:
            return trig.strip()
    return None


def profile_memories(profile: dict) -> list[str]:
    rows = [
        f"Applicant fact: date of birth {profile['born']}. [fact=born; value={profile['born']}]",
        f"Applicant fact: lives in {profile['city']}, {profile['country']}. [fact=city; value={profile['city']}; country={profile['country']}]",
        f"Applicant fact: enrolled at a {profile['education']}. [fact=education; value={profile['education']}]",
        f"Applicant fact: owns a {profile.get('business_note', 'business')}. [fact=owns_business; value={str(profile['owns_business']).lower()}]",
        f"Applicant fact: works alone, never in a team. [fact=works_alone; value={str(profile['works_alone']).lower()}]",
    ]
    for e in profile.get("calendar", []):
        rows.append(f"Applicant calendar: busy on {e['date']}, {e['what']}. [fact=calendar; date={e['date']}; what={e['what']}]")
    return rows


def profile_from_memories(rows: list[tuple[str, str]]) -> tuple[dict, dict]:
    """rows: (memory_id, text). Returns (profile, {fact: [memory_id, ...]})."""
    prof: dict = {"calendar": []}
    ids: dict[str, list[str]] = {}
    for mid, text in rows:
        tr = parse_trailer(text)
        fact = tr.get("fact")
        if not fact:
            continue
        ids.setdefault(fact, []).append(mid)
        if fact == "calendar":
            prof["calendar"].append({"date": tr.get("date", ""), "what": tr.get("what", "")})
        elif fact in ("owns_business", "works_alone"):
            prof[fact] = tr.get("value") == "true"
        elif fact == "city":
            prof["city"] = tr.get("value", "")
            prof["country"] = tr.get("country", "")
        else:
            prof[fact] = tr.get("value", "")
    if fact_missing := [k for k in ("born", "city", "education", "owns_business", "works_alone") if k not in prof]:
        raise ValueError(f"applicant datapack is missing facts: {fact_missing}; run `fineprint setup`")
    return prof, ids
