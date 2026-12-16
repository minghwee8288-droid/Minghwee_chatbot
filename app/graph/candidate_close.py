"""A job seeker's registration closes on two fixed messages (16 Dec 2026,
CANDIDATE_CLOSE_V2_ENABLED). Wording APPROVED (to be shown to Thomas).

Live, CB-2026-0334: "Before I tell you what happens next, it would help a lot
if you could send us..." and then a separate model-written "Thanks, Tulip -
your registration is complete... Here is what happens next: 1-6". Now, on the
turn she confirms her details: MESSAGE_1 (what to send us) then message_2()
(what happens next, with her reference), English only, sent as two WhatsApp
messages. Fixed text: no reply guard rewrites it (reply_is_fixed), so the
numbering survives (items 3-5 after the "A few tips" line stay 3, 4, 5) and the
"•" tips are not read as WhatsApp bold. A candidate mainly not writing English
keeps the earlier behaviour (the translated documents request and the
model-written closing).
"""
from __future__ import annotations

import re

from app.config import settings

CANDIDATE_CLOSE_V2_ENABLED = settings.candidate_close_v2_enabled

MESSAGE_1 = (
    "Thanks, your registration is complete. It would be really helpful if you could send us "
    "the following things here on WhatsApp, either now or whenever you are ready:\n"
    "\n"
    "1. Your biodata (your full profile, with a photo if you have one).\n"
    "2. A 1–2 minute video in English introducing yourself. Please include your name, age, "
    "nationality, family background, work experience, and why you want to work in Singapore.\n"
    "\n"
    "A few tips for your video:\n"
    "   • Wear a neat, plain top with sleeves in a soft colour (no bright patterns or shiny "
    "jewellery).\n"
    "   • Tie your hair back.\n"
    "   • Record in a bright, quiet place facing the light, with your phone at eye level.\n"
    "3. 3–5 photos of dishes you have cooked, with the name of each dish, if you have any.\n"
    "4. Your passport photo page.\n"
    "5. Your highest education certificate (we need at least 8 years of formal education).\n"
    "\n"
    "Helper roles are live-in only, and cleaner roles are open only to certain nationalities "
    "under MOM rules. Our team will confirm which roles are available to you.\n"
    "\n"
    "Please feel free to send these details whenever you are ready. If you have any questions, "
    "we will be happy to help."
)

_MESSAGE_2_HEAD = (
    "Here is what happens next:\n"
    "\n"
    "1. We look for employers whose household matches your experience and the work you can do.\n"
    "2. If an employer is interested, we arrange an interview, usually by WhatsApp video call if "
    "you are overseas.\n"
    "3. If you and the employer agree, you sign the job offer and employment contract.\n"
    "4. We apply to MOM for your Work Permit.\n"
    "5. Once the In-Principle Approval is ready, you sign it and complete the required embassy "
    "paperwork.\n"
    "6. We arrange your travel, meet you when you arrive in Singapore, and take you through your "
    "arrival formalities.\n"
    "\n"
    "Our agent will take it from here and keep you updated throughout the process.\n"
    "I've passed everything to our team, and a live agent will connect with you shortly."
)
_REFERENCE = " Your reference number is {ref}. Please quote it whenever you ask about your request."
_MESSAGE_2_TAIL = "\nIn the meantime, is there anything else I can help you with?"


def message_2(reference: str | None) -> str:
    """'Here is what happens next', with the reference sentence when a ticket
    number exists and without it when the ticket could not be created."""
    ref = _REFERENCE.format(ref=reference) if reference else ""
    return _MESSAGE_2_HEAD + ref + _MESSAGE_2_TAIL


# Sent verbatim, so vetted here: no fee or figure the guards would read, no
# asterisk (WhatsApp bold), the numbering exactly 1-5 and 1-6.
for _text in (MESSAGE_1, message_2(None)):
    assert "*" not in _text and "$" not in _text and not re.search(r"\bfee\b|\d{3,}", _text)
assert re.findall(r"(?m)^(\d+)\. ", MESSAGE_1) == ["1", "2", "3", "4", "5"]
assert re.findall(r"(?m)^(\d+)\. ", message_2(None)) == ["1", "2", "3", "4", "5", "6"]
assert message_2("CB-2026-0001").count("CB-2026-0001") == 1
