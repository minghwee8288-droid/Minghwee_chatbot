"""The client correcting us (CORRECTION_GUARD_ENABLED).

Thomas, 29 Nov 2026: "repeated that do not need new helper but bot is glitching
and keep repeating on replacing helper". Nothing read "I don't need X" as being
about the service we were collecting, so the collector carried on asking X's
questions (reproduced offline: "I don't need a new helper, nothing to do with
hiring" was answered with the household question).

Now a correction - "I don't need X", "nothing to do with X", "not X", or the
same request said again - drops X for the rest of the conversation. We
apologise once, then follow what they asked for, or ask "What can I help you
with?". X comes back only if they ask for it by name. False = the earlier
behaviour exactly.
"""

from __future__ import annotations

import re

from app.config import settings

CORRECTION_GUARD_ENABLED = settings.correction_guard_enabled

# What X can be, and the services it rules out.
_SERVICE_WORDS: tuple[tuple[re.Pattern[str], frozenset[str]], ...] = (
    (re.compile(r"\bdirect\s+hir", re.I), frozenset({"direct_hiring"})),
    (re.compile(r"\bnew\s+(?:helper|maid)|\bhir(?:e|ing)\b|\banother\s+(?:helper|maid)|\breplac", re.I),
     frozenset({"new_hiring", "replacement"})),
    (re.compile(r"\btransfer", re.I), frozenset({"transfer", "transfer_employer"})),
    (re.compile(r"\bhome\s+leave\b", re.I), frozenset({"home_leave"})),
    (re.compile(r"\bpassport", re.I), frozenset({"passport_renewal"})),
    (re.compile(r"\bwork\s+permit|\brenew", re.I), frozenset({"renewal"})),
    (re.compile(r"\binsurance\b", re.I), frozenset({"insurance"})),
)
_CORRECTION = re.compile(
    r"\b(?:i\s+)?(?:do\s*n[o']?t|don'?t|dont|do\s+not|no)\s+(?:need|want|require)\s+(?P<a>[^.,!?\n]{1,40})"
    r"|\bnothing\s+to\s+do\s+with\s+(?P<b>[^.,!?\n]{1,40})"
    r"|\b(?:it'?s|its|this\s+is|i'?m|i\s+am)\s+not\s+(?:about\s+|for\s+|looking\s+for\s+|asking\s+(?:about|for)\s+)?"
    r"(?P<c>[^.,!?\n]{1,40})"
    r"|\bnot\s+(?P<d>(?:a\s+)?(?:new\s+helper|hiring|direct\s+hire|transfer|replacement|home\s+leave|"
    r"passport|renewal|insurance))\b",
    re.IGNORECASE,
)


def dropped_by(message: str) -> frozenset[str]:
    """The services this message says the client does not want."""
    if not CORRECTION_GUARD_ENABLED:
        return frozenset()
    out: set[str] = set()
    for match in _CORRECTION.finditer(message or ""):
        said = next(g for g in match.groups() if g)
        for pattern, services in _SERVICE_WORDS:
            if pattern.search(said):
                out |= services
                # "direct hire" is not also a new hire.
                said = pattern.sub(" ", said) if "direct_hiring" in services else said
    return frozenset(out)


# PENDING THOMAS APPROVAL.
APOLOGY = "Sorry about that."
ASK_WHAT = "What can I help you with?"
# The third ask of one question: offered to the team instead, and the
# collection moves on. PENDING THOMAS APPROVAL.
PASS_TO_TEAM = "No problem, I'll pass that one to our team so they can help with it."
REPHRASE_NOTE = (
    "\n\nYou have asked this once already and the answer did not fit. Ask it ONE more "
    "time in simpler, different words - not the same sentence again."
)
