"""Load the agency's transfer + passport-renewal service notes into the KB.

Ming Hwee sent these timings on 2026-09-03, and the service process +
timeline table (transfer, passport renewal, new hiring, direct hiring) and the
FDW passport renewal process flow (documents, embassy contract route, runner) on
2026-09-07. Until they are IN the knowledge
base the bot cannot say them: every figure is checked against the retrieved
records by guards.ungrounded_figures, so an unretrieved "6 to 8 weeks" is
binned and the client gets "I'll check with the team" instead — which is
exactly what was happening on passport and transfer questions.

Rewritten as client-facing Q&A. The source text was staff-facing ("you may
advise employers as follows"); that phrasing must not reach the KB, because
whatever is in the records is what the model quotes.

Idempotent: a row with the same question + service_type is skipped, so this can
be re-run safely. Read-then-write — it reads a live row first to confirm the
column set rather than trusting this file's idea of the schema (CLAUDE.md §0.5).

    python scripts/load_service_notes.py --dry-run    # show what would be written
    python scripts/load_service_notes.py
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.db.supabase import db  # noqa: E402
from app.services.rag import KB_TABLE, embed_query  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(levelname)-8s %(message)s")
logger = logging.getLogger("load_service_notes")

# --- Ownership (2026-09-24, KB Admin UI preparation) -------------------------
# Every row carries metadata.managed_by: 'loader' for rows this script (or the
# original bulk import) owns, 'ui' for rows the KB Admin UI created or took
# over. This script NEVER touches a 'ui' row - not to insert over it, correct
# it, text-replace it or retire it. It reports each one and moves on.
#
# Without this, the first run after the UI goes live would silently undo the
# client's own edits: UPDATES, TEXT_REPLACEMENTS and RETIRED all find their
# targets by searching, and a search does not know who wrote the row.
#
# Every write path below goes through _ui_owned(); selfcheck_kb_prep.py
# asserts that, and runs the skip against a real 'ui' row.
OWNER_KEY = "managed_by"
LOADER_OWNER = "loader"
UI_OWNER = "ui"
_ui_skipped: list[str] = []


def _ui_owned(row: dict[str, Any] | None) -> bool:
    """Whether the KB Admin UI owns this row - in which case hands off."""
    metadata = (row or {}).get("metadata")
    return isinstance(metadata, dict) and metadata.get(OWNER_KEY) == UI_OWNER


def _skip_ui(row: dict[str, Any], what: str) -> None:
    label = " ".join((row.get("question") or row.get("content") or "")[:70].split())
    logger.warning("SKIP  (owned by the KB Admin UI) %s row %s: %s",
                   what, str(row.get("id"))[:8], label)
    _ui_skipped.append(str(row.get("id")))

# Must not match rag._INTERNAL_SOURCES (MHOS / for Vendor / Blueprint /
# Hiring Pipelines Brief / version control) or every row is dropped from
# retrieval without an error.
SOURCE_DOCUMENT = "Ming Hwee Service Notes"

# nationality is varchar(5) and the CHECK constraint
# cb_knowledge_base_updated_nationality_check requires UPPERCASE codes —
# 'PH'/'ID'/'MM' — alongside lowercase 'all'. Confirmed against the live table
# (all 253, PH 12, ID 4, MM 3) after a lowercase 'ph' was rejected with 23514.
# nationality_code() emits the same uppercase codes and the match function
# compares them exactly, so these rows are reachable by a nationality-filtered
# search. Do not "normalise" these to lowercase: the constraint will reject it.
# contact_type vocabulary is all/candidate/employer. Both filters are inclusive
# of their catch-all bucket, so 'all' is reachable from every query.
ROWS: list[dict[str, Any]] = [
    {
        "service_type": "transfer",
        "nationality": "all",
        "section_heading": "Transfer — process and timing",
        "question": "How long does a transfer take and what is the process?",
        "answer": (
            "A transfer is subject to MOM approval, which usually takes 1 to 3 working "
            "days unless MOM asks for additional documents to be uploaded. Once MOM "
            "approves the transfer we purchase the required insurance, and after the "
            "insurance is transmitted the helper can start work with the new employer "
            "the following day."
        ),
    },
    {
        "service_type": "passport_renewal",
        "nationality": "all",
        "section_heading": "Passport renewal — timing by nationality",
        "question": "How long does a passport renewal take for a helper?",
        "answer": (
            "It depends on the helper's nationality and her embassy. For a Filipino "
            "helper it takes roughly 6 to 8 weeks from the embassy appointment; for an "
            "Indonesian helper roughly 3 working days; for a Myanmar helper the "
            "appointment itself is usually done within a day, though getting an "
            "appointment can take weeks or months. These are estimates and vary with "
            "appointment availability, document verification and the embassy's own "
            "requirements."
        ),
    },
    {
        "service_type": "passport_renewal",
        "nationality": "PH",
        "section_heading": "Passport renewal — Filipino helper",
        "question": "How long does passport renewal take for a Filipino helper?",
        "answer": (
            "Roughly 6 to 8 weeks from the date of the appointment at the Embassy of "
            "the Republic of the Philippines in Singapore. The passport is processed "
            "and printed in the Philippines, shipped back, and then made ready for "
            "collection in Singapore. This is an estimate and can vary with appointment "
            "availability and document verification."
        ),
    },
    {
        "service_type": "passport_renewal",
        "nationality": "ID",
        "section_heading": "Passport renewal — Indonesian helper",
        "question": "How long does passport renewal take for an Indonesian helper?",
        "answer": (
            "Roughly 3 working days. The Indonesian Embassy in Singapore requires an "
            "online appointment, and passport services are handled during weekday "
            "operating hours. This is an estimate and can vary with appointment "
            "availability and document verification."
        ),
    },
    {
        "service_type": "passport_renewal",
        "nationality": "MM",
        "section_heading": "Passport renewal — Myanmar helper",
        "question": "How long does passport renewal take for a Myanmar helper?",
        "answer": (
            "The in-person appointment is generally completed within a day once it is "
            "scheduled, but securing an appointment can take weeks or months depending "
            "on availability. This is an estimate and can vary with document "
            "verification."
        ),
    },
    # --- 2026-09-07: the agency's service process + timeline table ---------
    #
    # Additive only. The five rows above are untouched - the script skips on
    # question + service_type, so re-running it will not rewrite them.
    #
    # What this adds is the PROCESS half. Until now the KB held passport
    # timings with no steps, and nothing at all for new hiring or direct
    # hiring, so "what is the process?" fell under the soft floor and the
    # client got the holding line. It has bitten in testing three times.
    #
    # Written from the client's side of the desk, not ours. The failure this
    # avoids is on record: a "what's the process" question once retrieved the
    # internal pipeline brief and the bot replied "The process involves three
    # main stages: first, we capture your requirements and match you with
    # suitable candidates" - our own workflow, described to the person it is
    # being run on. So these say what HAPPENS and what the client will be asked
    # to do, never what our internal stages are called.
    {
        "service_type": "transfer",
        "nationality": "all",
        "section_heading": "Transfer - the steps",
        "question": "What are the steps to transfer a helper to a new employer?",
        "answer": (
            "First the transfer application is submitted to MOM and we wait for their "
            "approval, which usually takes 1 to 3 working days. MOM sometimes asks for "
            "extra documents to be uploaded, and that adds to the wait. Once MOM "
            "approves it the required insurance is purchased, and once the insurance "
            "is transmitted the helper can start work with her new employer the "
            "following day."
        ),
    },
    {
        "service_type": "passport_renewal",
        "nationality": "all",
        "section_heading": "Passport renewal - the steps",
        "question": "What is the process for renewing my helper's passport?",
        "answer": (
            "It runs through her own country's embassy in Singapore, so the steps "
            "depend on her nationality. In every case an appointment at the embassy "
            "has to be secured first, the helper attends it in person, the passport is "
            "then processed, and it is made ready for collection in Singapore. What "
            "differs is how long each part takes and where the passport is actually "
            "printed. Tell us her nationality and we can be specific."
        ),
    },
    {
        "service_type": "passport_renewal",
        "nationality": "PH",
        "section_heading": "Passport renewal - Filipino helper, the steps",
        "question": "What is the process for renewing a Filipino helper's passport?",
        "answer": (
            "An appointment is made at the Embassy of the Republic of the Philippines "
            "in Singapore and the helper attends it in person. The passport is then "
            "processed and printed in the Philippines, shipped back to Singapore, and "
            "made ready for collection here. From the date of the embassy appointment "
            "it usually takes about 6 to 8 weeks, though that can vary with "
            "appointment availability and document verification."
        ),
    },
    {
        "service_type": "passport_renewal",
        "nationality": "ID",
        "section_heading": "Passport renewal - Indonesian helper, the steps",
        "question": "What is the process for renewing an Indonesian helper's passport?",
        "answer": (
            "It is processed through the Indonesian embassy in Singapore. An online "
            "appointment is booked, the helper attends in person during weekday "
            "operating hours, and the renewal is processed from there - usually about "
            "3 working days. That can vary with appointment availability and document "
            "verification."
        ),
    },
    {
        "service_type": "passport_renewal",
        "nationality": "MM",
        "section_heading": "Passport renewal - Myanmar helper, the steps",
        "question": "What is the process for renewing a Myanmar helper's passport?",
        "answer": (
            "There are three parts: securing an appointment, attending it in person, "
            "and the renewal being processed. Once the appointment is secured the "
            "in-person part is generally completed within a day. The waiting time for "
            "the appointment itself is the long part - it can run to weeks or months "
            "depending on availability, so it is worth starting early."
        ),
    },
    {
        "service_type": "new_hiring",
        "nationality": "all",
        "section_heading": "New hiring - what to expect",
        "question": "What is the process for hiring a new helper?",
        "answer": (
            "We start by going through what you need. That covers who is at home and "
            "the ages of any children or elderly family members, the type of home and "
            "how many bedrooms and bathrooms there are, whether you have pets or any "
            "dietary restrictions, and what her main and secondary duties would be. "
            "Then we take your preferences - which nationality you would like, and "
            "whether you are open to a first-timer or would rather someone who has "
            "worked in Singapore before, worked abroad, or is a transfer helper "
            "already here. We also ask when you need her to start. With all of that we "
            "recommend the helpers who genuinely suit your household, rather than "
            "sending you a stack of profiles to sift through."
        ),
    },
    {
        "service_type": "new_hiring",
        "nationality": "all",
        "section_heading": "New hiring - start date",
        "question": "How long does it take to hire a new helper?",
        "answer": (
            "There is no single answer, because it turns on your requirements and on "
            "which helper you choose. What we work to is your own date - so the "
            "question we ask is when you need her to start, and we plan back from "
            "that. Our agent will confirm the timeline once your requirements are "
            "in and we know which helper you are going for."
        ),
    },
    {
        "service_type": "direct_hiring",
        "nationality": "all",
        "section_heading": "Direct hire - what to expect",
        "question": "What is the process for a direct hire?",
        "answer": (
            "A direct hire is one where you have already found the helper yourself and "
            "want us to process her. We take her full name and contact number, confirm "
            "where she is at the moment - here in Singapore, back in her home country, "
            "or working in another country - along with her nationality, whether she "
            "is currently employed, and when she would be free to start. If she is "
            "employed overseas we also check whether she has a notice period to serve "
            "or any clearance to obtain from her current employer before she can "
            "leave. Once we have that we can set out the procedure, the documents "
            "required, the likely timeframe and the costs."
        ),
    },
    {
        "service_type": "direct_hiring",
        "nationality": "all",
        "section_heading": "Direct hire - timing",
        "question": "How long does a direct hire take?",
        "answer": (
            "There is no fixed timeline for a direct hire. It depends on where the "
            "helper is, her nationality, whether she is currently employed, when she "
            "is available, and whether she has a notice period or clearance to "
            "complete before she can leave her current job. Once we have those details "
            "we can give you a proper estimate rather than a guess."
        ),
    },
    # --- 2026-09-07: the FDW passport renewal process flow -----------------
    #
    # The document list. This is the gap that had been open since 2026-09-04
    # and was measured at **0.000** the same day the process rows went in:
    # "what documents are needed", asked under service=passport_renewal with
    # nationality=PH, matched NOTHING in the whole knowledge base, so a client
    # asking the single most practical question about a renewal got the holding
    # line.
    #
    # The branch that matters is the embassy contract, and it is decided by
    # nationality, not by asking:
    #
    #     Philippines  -> holds an embassy contract
    #     Indonesia    -> holds an embassy contract
    #     Myanmar      -> does NOT, so three more forms are signed first
    #
    # `passport_renewal` already collects `nationality`, so the route is
    # derivable and no new question is added for it. Asking an employer whether
    # their helper holds an embassy contract would be exactly the interrogation
    # the agency objected to on 2026-09-04.
    #
    # NO DURATIONS IN ANY ROW BELOW. The source flow is explicit that it
    # provides the process and NOT a processing time, and warns against
    # inventing one from it. The timings the bot may quote are the separate
    # 2026-09-03 rows above, which came from the agency's own timing table.
    # If a figure appears here that is not in those rows, guards.ungrounded_
    # figures will bin the whole reply and the client gets a holding line -
    # so adding a plausible-sounding number here makes the bot WORSE, not
    # more helpful.
    {
        "service_type": "passport_renewal",
        "nationality": "all",
        "section_heading": "Passport renewal - documents required",
        "question": "What documents are needed to renew my helper's passport?",
        "answer": (
            "It depends on whether she holds a valid embassy contract - a Filipino or "
            "Indonesian helper normally does, a Myanmar helper does not. If she holds "
            "one, what goes to the embassy is the Application for Passport Renewal "
            "Form she completes, her embassy contract, a copy of your IC, a copy of "
            "her passport, her Singapore work pass and her work permit. If she does "
            "not hold one, three further forms have to be signed first - the "
            "Undertaking of Employer Form, the Standard Employment Contract and the "
            "Information Sheet of Employer - and those go in alongside the same "
            "application form and copies."
        ),
    },
    {
        "service_type": "passport_renewal",
        "nationality": "all",
        "section_heading": "Passport renewal - no embassy contract",
        "question": "What extra forms are needed if my helper has no embassy contract?",
        "answer": (
            "Three, and they are signed before anything goes to the embassy. The "
            "Undertaking of Employer Form is signed by you. The Standard Employment "
            "Contract and the Information Sheet of Employer are each signed by both "
            "you and your helper. Those three then go to the embassy together with "
            "the Application for Passport Renewal Form, a copy of your IC, a copy of "
            "her passport, her Singapore work pass and her work permit. This is the "
            "route a Myanmar helper takes, since Myanmar helpers do not hold an "
            "embassy contract."
        ),
    },
    {
        "service_type": "passport_renewal",
        "nationality": "all",
        "section_heading": "Passport renewal - embassy contract by nationality",
        "question": "Does my helper have an embassy contract?",
        "answer": (
            "Filipino and Indonesian helpers hold an embassy contract. Myanmar "
            "helpers do not. It matters because it decides the paperwork: with a "
            "contract the renewal application goes in with the contract itself and "
            "the usual copies, and without one the Undertaking of Employer Form, the "
            "Standard Employment Contract and the Information Sheet of Employer have "
            "to be signed first."
        ),
    },
    {
        "service_type": "passport_renewal",
        "nationality": "all",
        "section_heading": "Passport renewal - what the employer does",
        "question": "What do I need to do as the employer for my helper's passport renewal?",
        "answer": (
            "Mostly signing and providing copies. We need a copy of your IC. If your "
            "helper does not hold an embassy contract, which is the case for a "
            "Myanmar helper, you also sign the Undertaking of Employer Form, and you "
            "and she both sign the Standard Employment Contract and the Information "
            "Sheet of Employer. The embassy trip itself is handled by a runner: for "
            "an Indonesian or Myanmar helper he collects her from your home and "
            "brings her back, and a Filipino helper reports to the embassy herself "
            "and meets him there. We let you know once the renewal is done."
        ),
    },
    {
        "service_type": "passport_renewal",
        "nationality": "all",
        "section_heading": "Passport renewal - going to the embassy",
        "question": "Does someone go with my helper to the embassy?",
        "answer": (
            "Yes, a runner assists her. For an Indonesian or a Myanmar helper the "
            "runner collects her from your home, takes her to the embassy and brings "
            "her back afterwards. A Filipino helper has to report to the embassy in "
            "person herself, and meets the runner there. Either way the runner tells "
            "us as soon as it is done and we update you on the status."
        ),
    },
    {
        "service_type": "passport_renewal",
        "nationality": "PH",
        "section_heading": "Passport renewal - Filipino helper, documents and visit",
        "question": "What documents does a Filipino helper need for passport renewal, and how does the embassy visit work?",
        "answer": (
            "She holds an embassy contract, so the paperwork is the Application for "
            "Passport Renewal Form she completes, her embassy contract, a copy of "
            "your IC, a copy of her passport, her Singapore work pass and her work "
            "permit, all submitted to the Philippine embassy. She is required to "
            "report to the embassy in person - she makes her own way there and meets "
            "our runner at the embassy, who assists her through it. Afterwards the "
            "runner sees her back to your home where that applies, tells us it is "
            "complete, and we update you."
        ),
    },
    {
        "service_type": "passport_renewal",
        "nationality": "ID",
        "section_heading": "Passport renewal - Indonesian helper, documents and visit",
        "question": "What documents does an Indonesian helper need for passport renewal, and how does the embassy visit work?",
        "answer": (
            "She holds an embassy contract, so the paperwork is the Application for "
            "Passport Renewal Form she completes, her embassy contract, a copy of "
            "your IC, a copy of her passport, her Singapore work pass and her work "
            "permit, all submitted to the Indonesian embassy. Our runner collects her "
            "from your home, takes her to the embassy for the renewal and brings her "
            "back afterwards, so she is accompanied both ways. The runner then tells "
            "us it is complete and we update you."
        ),
    },
    {
        "service_type": "passport_renewal",
        "nationality": "MM",
        "section_heading": "Passport renewal - Myanmar helper, documents and visit",
        "question": "What documents does a Myanmar helper need for passport renewal, and how does the embassy visit work?",
        "answer": (
            "Myanmar helpers do not hold an embassy contract, so three forms are "
            "signed first: the Undertaking of Employer Form, which you sign, and the "
            "Standard Employment Contract and Information Sheet of Employer, which "
            "you and she both sign. Those go to the embassy along with the "
            "Application for Passport Renewal Form, a copy of your IC, a copy of her "
            "passport, her Singapore work pass and her work permit. Our runner "
            "collects her from your home, takes her to the embassy and brings her "
            "back afterwards. The runner then tells us it is complete and we update "
            "you."
        ),
    },
    # --- 2026-09-08: the new-hiring document checklist and the full process --
    #
    # The agency sent both on 2026-09-08. Two separate gaps:
    #
    #   1. DOCUMENTS. Nothing in the KB told an employer what they personally
    #      have to produce to hire a helper, so "what documents do I need"
    #      under service=new_hiring had nothing to retrieve. It is the second
    #      most practical question a first-time employer asks, after the cost.
    #
    #   2. THE PROCESS END TO END. The 2026-09-07 rows describe how we take
    #      requirements and match helpers - stage one of five. Everything after
    #      the client picks somebody (MOM, the IPA, the embassy, insurance and
    #      the bond, travel, arrival) was absent, so "what happens next" after
    #      a confirmed choice retrieved the requirements answer again.
    #
    # REWRITTEN FROM THE SOURCE, NOT COPIED. The agency's flow is written for
    # staff: it names an internal owner for every phase, the internal system,
    # the page count of the MOM form and a retention target. None of that may
    # reach the KB, because whatever is in the records is what the model quotes
    # back - the recorded failure is a "what's the process" question retrieving
    # the internal pipeline brief and the bot reciting our own workflow to the
    # person it is being run on. Every row below says what HAPPENS and what the
    # CLIENT does, and names no internal team or stage.
    #
    # FIGURES: the only one carried over is the $5,000 security bond, which
    # CLAUDE.md records as deliberately quotable. The MOM application fee is
    # described WITHOUT its amount on purpose - a new hire's costs do not reach
    # a client before a salesperson has spoken to them (client instruction,
    # 2026-09-04), and guards.quotes_hiring_package_cost would swap the reply
    # for the deferral line anyway. No duration appears anywhere below: the
    # source gives none for new hiring, and inventing one gets the whole reply
    # binned by ungrounded_figures.
    {
        "service_type": "new_hiring",
        "nationality": "all",
        "section_heading": "New hiring - documents from the employer",
        "question": "What documents do I need to provide to hire a helper?",
        "answer": (
            "From you we need a copy of your NRIC or identity document, and proof of "
            "your income - either your Income Tax Assessment or a declaration of your "
            "monthly income. If you are a foreigner working here, we need your "
            "Employment Pass or S Pass and a copy of your passport, and if you started "
            "that job recently, a letter from your company confirming your position, "
            "salary and appointment date, together with your tenancy agreement. If this "
            "would be an additional helper rather than your first, we also need identity "
            "documents for the children or elderly family members she would be caring "
            "for, as proof of the care need. Everything else is paperwork we prepare for "
            "you to sign."
        ),
    },
    {
        "service_type": "new_hiring",
        "nationality": "all",
        "section_heading": "New hiring - documents we prepare",
        "question": "What documents does Ming Hwee prepare for me to sign?",
        "answer": (
            "Most of the paperwork is ours to prepare and yours only to sign: the "
            "Service Agreement, the Service and Fee Schedule, the agency fee package "
            "form, an Authorisation Form that lets us handle your work pass "
            "transactions with MOM, an Employer Particulars form, the last page of the "
            "helper's biodata, and the Job Offer Form, which you and the helper both "
            "sign. If you are employing a helper for the first time there is a levy "
            "GIRO form as well. If she has worked in Singapore before, we prepare her "
            "employment history form too. We tell you what to sign and when, so nothing "
            "is left for you to work out."
        ),
    },
    {
        "service_type": "new_hiring",
        "nationality": "all",
        "section_heading": "New hiring - documents from the helper",
        "question": "What documents are needed from the helper herself?",
        "answer": (
            "A copy of her passport, her medical report and her school certificate. We "
            "collect those through our overseas partner rather than asking you to chase "
            "them. If she has worked in Singapore before, her employment history is "
            "needed as well. Her medical fitness has to be confirmed before the "
            "application goes to MOM."
        ),
    },
    {
        "service_type": "new_hiring",
        "nationality": "all",
        "section_heading": "New hiring - foreign employer",
        "question": "I am a foreigner working in Singapore, what do I need to hire a helper?",
        "answer": (
            "We need your Employment Pass or S Pass together with a copy of your "
            "passport. If you have only recently started that job we also need a letter "
            "from your company stating your position, your salary and your date of "
            "appointment, and a copy of your tenancy agreement. The usual employer "
            "documents apply alongside those - proof of your monthly income, and your "
            "identity document."
        ),
    },
    {
        "service_type": "new_hiring",
        "nationality": "all",
        "section_heading": "New hiring - additional helper",
        "question": "I already employ a helper and want a second one, what extra documents are needed?",
        "answer": (
            "For an additional helper we need evidence that the care need is real, which "
            "means identity documents for the children or elderly family members she "
            "would be looking after. Everything else is the same as a first hire - your "
            "identity document, proof of your monthly income, and the forms we prepare "
            "for you to sign. Our agent will confirm whether your household qualifies "
            "for a second helper before anything is submitted."
        ),
    },
    {
        "service_type": "new_hiring",
        "nationality": "all",
        "section_heading": "New hiring - the five stages",
        "question": "What are the stages of hiring a helper from start to finish?",
        "answer": (
            "There are five. First we go through your household and what you need, and "
            "shortlist helpers who genuinely suit it. Second, once you have chosen one "
            "and confirmed her, we apply to MOM for her work pass and wait for the "
            "In-Principle Approval. Third, her papers go through her own country's "
            "embassy and she completes her medical. Fourth, we arrange her insurance and "
            "her security bond, then book her flight once you and she have both "
            "confirmed. Fifth, she arrives, we take her through her settling-in "
            "formalities and hand her over to you, and we check in with you both "
            "afterwards. Tell us which stage you would like more detail on."
        ),
    },
    {
        "service_type": "new_hiring",
        "nationality": "all",
        "section_heading": "New hiring - how matching works",
        "question": "How do you match me with a helper?",
        "answer": (
            "We start with your household - who lives there, the ages of any children or "
            "elderly family members, your home and how it is laid out, your budget, and "
            "any language or cultural preferences. From that we shortlist a handful of "
            "helpers who fit, usually three to five, and send you their profiles with "
            "their experience, their skills, a video introduction and references. You "
            "can interview the ones you like by video or phone, and we arrange "
            "translation where it is needed. When you settle on one, confirming her is "
            "what starts the application."
        ),
    },
    {
        "service_type": "new_hiring",
        "nationality": "all",
        "section_heading": "New hiring - interviewing candidates",
        "question": "Can I interview the helper before I decide?",
        "answer": (
            "Yes. We arrange a video or phone interview with any helper on your "
            "shortlist and provide translation if you need it. You are under no "
            "obligation to take anyone you interview - if none of them feel right we go "
            "back and shortlist again. Once you do choose, confirming her is what starts "
            "the work pass application."
        ),
    },
    {
        "service_type": "new_hiring",
        "nationality": "all",
        "section_heading": "New hiring - after you confirm a helper",
        "question": "What happens after I confirm the helper I want?",
        "answer": (
            "This part runs strictly in order and each step waits for the one before it. "
            "You set up your Singpass and your MOM employer account, then authorise us "
            "through Singpass to apply for her on your behalf. If this is your first "
            "helper, you complete the Employers' Orientation Programme. We prepare your "
            "document set for signing and collect her passport copy, medical report and "
            "school certificate. Her medical fitness is confirmed, and we submit the "
            "application to MOM and pay the application fee. When MOM issues the "
            "In-Principle Approval we send it on, and that is what lets her embassy "
            "paperwork begin."
        ),
    },
    {
        "service_type": "new_hiring",
        "nationality": "all",
        "section_heading": "New hiring - what the employer does",
        "question": "What do I need to do myself when hiring a helper?",
        "answer": (
            "Less than most people expect. You tell us what your household needs and "
            "choose from the helpers we shortlist. You set up your Singpass and MOM "
            "employer account and authorise us to act for you, and if this is your first "
            "helper you complete the Employers' Orientation Programme online. You sign "
            "the document set we prepare, and give us your identity document and proof "
            "of your income. You confirm when you are available to receive her so her "
            "flight can be booked, and on handover day you sign the orientation "
            "checklist. We handle the submissions, the embassy paperwork, the insurance "
            "and the bond."
        ),
    },
    {
        "service_type": "new_hiring",
        "nationality": "all",
        "section_heading": "New hiring - the IPA",
        "question": "What is an IPA?",
        "answer": (
            "The In-Principle Approval is MOM's approval in principle of your helper's "
            "work permit application. It is issued after we submit the application. It "
            "has to be signed by both you and your helper and uploaded back to MOM "
            "before the Work Permit itself can be issued, and it is also what allows her "
            "embassy paperwork and her travel to be arranged - so it is the point the "
            "rest of the process waits on."
        ),
    },
    {
        "service_type": "new_hiring",
        "nationality": "all",
        "section_heading": "New hiring - the orientation programme",
        "question": "Do I need to attend a course before hiring a helper?",
        "answer": (
            "Only if this is your first time employing a helper. In that case you "
            "complete the Employers' Orientation Programme, which is done online at "
            "eop.com.sg, and it has to be finished before your application can go to "
            "MOM. If you have employed a helper before, you skip it. We will tell you "
            "which applies to you and remind you when it is your turn in the sequence."
        ),
    },
    {
        "service_type": "new_hiring",
        "nationality": "all",
        "section_heading": "New hiring - the embassy stage",
        "question": "What happens at the embassy stage after the IPA is issued?",
        "answer": (
            "It depends on her nationality, because each embassy runs it differently. A "
            "Filipino helper signs her contract, it is submitted to her embassy online, "
            "and she attends an accredited clinic for a fit-to-fly medical. An "
            "Indonesian helper's job order goes through her embassy's portal, and once "
            "it is approved you sign the employment contract copies that go in with it. "
            "For a Myanmar helper the approval papers are signed by you and sent to our "
            "partner there for her signature and her earliest departure date, along with "
            "the security bond form her immigration clearance needs. Tell us her "
            "nationality and we can be specific."
        ),
    },
    {
        "service_type": "new_hiring",
        "nationality": "PH",
        "section_heading": "New hiring - Filipino helper after the IPA",
        "question": "What happens after the IPA for a Filipino helper?",
        "answer": (
            "Her employment contract is printed, she signs it, and it is submitted to "
            "her embassy through the Philippine online service. Once it comes back "
            "stamped we hold it on file. She also attends a clinic accredited by the "
            "Philippine Department of Health for her fit-to-fly medical, and that "
            "certificate goes in with her papers. When both are done her travel can be "
            "arranged."
        ),
    },
    {
        "service_type": "new_hiring",
        "nationality": "ID",
        "section_heading": "New hiring - Indonesian helper after the IPA",
        "question": "What happens after the IPA for an Indonesian helper?",
        "answer": (
            "A job order is submitted through the Indonesian embassy's portal. When it "
            "is approved an employment contract is generated, and you sign three "
            "original copies of it along with the IPA form. Those go to the embassy "
            "together with a copy of your identity document and a copy of her passport, "
            "taken over by our runner, and the approved contract comes back to us. Her "
            "travel can be arranged once that is done."
        ),
    },
    {
        "service_type": "new_hiring",
        "nationality": "MM",
        "section_heading": "New hiring - Myanmar helper after the IPA",
        "question": "What happens after the IPA for a Myanmar helper?",
        "answer": (
            "We send you the IPA form to sign, then pass it to our partner in Myanmar "
            "for your helper to sign and to confirm the earliest date she can travel. We "
            "also obtain the security bond transmission form from MOM and send it "
            "across, because her immigration clearance cannot be completed without it. "
            "Once both are back her travel can be arranged."
        ),
    },
    {
        "service_type": "new_hiring",
        "nationality": "all",
        "section_heading": "New hiring - before she flies",
        "question": "What happens before my helper flies to Singapore?",
        "answer": (
            "Four things. The IPA has to be signed by both you and her and uploaded to "
            "MOM, which is what allows the Work Permit to be issued. We arrange her "
            "insurance and the security bond of $5,000 that MOM requires, and confirm "
            "the bond has been transmitted. We check when you are available to receive "
            "her before any ticket is issued, and book the flight only once you and she "
            "have both confirmed in writing. Then we arrange her airport pick-up and "
            "prepare your handover set - the employment contract, the salary schedule, "
            "the rest day form, the safety agreement, and her do's and don'ts."
        ),
    },
    {
        "service_type": "new_hiring",
        "nationality": "all",
        "section_heading": "New hiring - arrival and settling in",
        "question": "What happens when my helper arrives in Singapore?",
        "answer": (
            "She is met at the airport and taken through her arrival formalities - her "
            "Settling-In Programme, her medical examination and her fingerprinting - and "
            "we register her for the programme within the window MOM allows. On handover "
            "day you complete an orientation checklist together with her and with us, "
            "and all three sign it. The placement fee is settled that day, by PayNow, "
            "cash or cheque, and our agent will have taken you through the figures "
            "well before then. Her Work Permit card comes through afterwards and we pass "
            "it to you. We call you and her within a week of her arrival to check how "
            "she is settling in."
        ),
    },
    # --- 2026-09-08: direct hire, documents and the full process ------------
    #
    # Same treatment as the new-hiring rows above and the same two gaps: no
    # document checklist at all, and a process that stopped at "we take her
    # details". Rewritten from the client's side - the source routes a ticket
    # to sales/admin, warns staff that a filing error costs two weeks, and
    # names the internal owner of each step. None of that is the client's
    # business and none of it may enter the KB.
    #
    # THE BRANCH IS WHERE SHE IS, and unlike new hiring it changes the
    # TIMELINE, not just the paperwork: a helper already in Singapore on a
    # valid permit skips the embassy and the flight entirely (2 to 3 weeks)
    # while one overseas goes through both (4 to 6 weeks). `direct_hiring`
    # already collects `helper_location`, so the route is derivable and no new
    # question was added - and info_collector._LOCATION_DEPENDENT stops the
    # model committing to one route before it has been told which applies.
    # Answering the wrong one is a delivery date the client will plan around.
    #
    # NO INSURANCE MINIMUMS IN ANY ROW BELOW, deliberately. The source states
    # medical insurance at a minimum of $15,000/yr, and that is the figure MOM
    # used BEFORE October 2023; the current minimum is $60,000/yr, with
    # $15,000 surviving as the co-payment threshold. Ming Hwee's own Client
    # Service Agreement says $60,000 and one FAQ row still says $15,000, so
    # the KB already disagrees with itself three ways. Writing either number
    # here would pick a side in a legal minimum on the agency's behalf. The
    # rows say "MOM's minimum coverage" and defer the figure to a consultant
    # until Ming Hwee confirms it. See CLAUDE.md section 9.
    {
        "service_type": "direct_hiring",
        "nationality": "all",
        "section_heading": "Direct hire - documents from the employer",
        "question": "What documents do I need to provide for a direct hire?",
        "answer": (
            "From you we need a copy of your NRIC or identity document and proof of your "
            "income - either your Income Tax Assessment or a declaration of your monthly "
            "income. If you are a foreigner working here, that becomes your Employment "
            "Pass or S Pass with a copy of your passport, or a letter from your company "
            "together with your tenancy agreement. From the helper we need a copy of her "
            "passport, her medical report and her school certificate. If she is already "
            "in Singapore on a work permit we also need her current permit details. "
            "Everything else is prepared by us for you to sign."
        ),
    },
    {
        "service_type": "direct_hiring",
        "nationality": "all",
        "section_heading": "Direct hire - documents we prepare",
        "question": "What documents does Ming Hwee prepare for a direct hire?",
        "answer": (
            "The Service Agreement and the Service and Fee Schedule at the direct-hire "
            "rate, the agency fee package form, an Authorisation Form so we can transact "
            "with MOM on your behalf, an Employer Particulars form, the last page of the "
            "helper's biodata, and the Job Offer Form. If you are employing a helper for "
            "the first time there is a levy GIRO form as well, and if she has worked in "
            "Singapore before we prepare her employment history form. We tell you what "
            "to sign and when."
        ),
    },
    {
        "service_type": "direct_hiring",
        "nationality": "all",
        "section_heading": "Direct hire - documents from the helper",
        "question": "What documents are needed from the helper for a direct hire?",
        "answer": (
            "A copy of her passport, her medical report and her school certificate. If "
            "she is already in Singapore on a valid work permit we also need her "
            "existing permit details, because her application then follows a different "
            "route from a helper coming in from overseas. Her medical fitness has to be "
            "confirmed before the work permit application is filed."
        ),
    },
    {
        "service_type": "direct_hiring",
        "nationality": "all",
        "section_heading": "Direct hire - helper already in Singapore",
        "question": "The helper I want is already in Singapore, what do you need from her?",
        "answer": (
            "Her current work permit details, on top of the usual copy of her passport, "
            "her medical report and her school certificate. It matters because a helper "
            "already here on a valid permit does not go through her embassy and does not "
            "need to travel, so her application runs the shorter of the two routes."
        ),
    },
    {
        "service_type": "direct_hiring",
        "nationality": "all",
        "section_heading": "Direct hire - the steps",
        "question": "What is the direct hire process step by step?",
        "answer": (
            "There are six steps. First we confirm which helper you have in mind and "
            "where she is, since a helper already in Singapore on a valid permit follows "
            "a shorter route than one coming from overseas. Second, you authorise us "
            "through Singpass to deal with MOM on your behalf. Third, we collect your "
            "documents, prepare the set for you to sign, and confirm she is medically "
            "fit. Fourth, we file the work permit application with MOM. Fifth, we "
            "arrange the security bond and the insurance MOM requires, and coordinate "
            "her medical examination. Sixth, once approval is issued she either goes "
            "through her embassy and travels in, or if she is already here we go "
            "straight to her work permit. Tell us which step you would like more detail "
            "on."
        ),
    },
    {
        "service_type": "direct_hiring",
        "nationality": "all",
        "section_heading": "Direct hire - after you confirm the helper",
        "question": "What happens after I tell you which helper I want to direct hire?",
        "answer": (
            "You authorise us through Singpass to transact with MOM on your behalf. We "
            "collect your documents, prepare the set for you to sign, and confirm your "
            "helper is medically fit. Then we file the work permit application with MOM "
            "and arrange the security bond and the insurance MOM requires. We keep you "
            "posted at each point rather than leaving you to chase it."
        ),
    },
    {
        "service_type": "direct_hiring",
        "nationality": "all",
        "section_heading": "Direct hire - timing, helper already here",
        "question": "How long does a direct hire take if the helper is already in Singapore?",
        "answer": (
            "Usually about 1 to 2 weeks. A helper already here on a valid work permit "
            "transfers across without going through her embassy and without travelling, "
            "which is what makes it the shorter of the two routes. It is an estimate - "
            "it moves with how quickly the documents come back and with MOM's own "
            "processing."
        ),
    },
    {
        "service_type": "direct_hiring",
        "nationality": "all",
        "section_heading": "Direct hire - timing, helper overseas",
        "question": "How long does a direct hire take if the helper is overseas?",
        "answer": (
            "It depends on her nationality, and it is counted after MOM approval: "
            "approximately 5 to 6 weeks for a Filipino helper, approximately 4 weeks "
            "for an Indonesian helper, and approximately 2 to 4 weeks for a Myanmar "
            "helper, after MOM approval. In that time her papers go through her own "
            "country's embassy and she travels in. It is an estimate - it moves with "
            "embassy appointment availability, with how quickly documents come back, "
            "and with MOM's own processing."
        ),
    },
    {
        "service_type": "direct_hiring",
        "nationality": "all",
        "section_heading": "Direct hire - after approval, helper overseas",
        "question": "What happens after approval if the helper is overseas?",
        "answer": (
            "Her papers go through her own country's embassy, and what that involves "
            "depends on her nationality - the Philippines, Indonesia and Myanmar each "
            "run it differently. Once that is done we coordinate her travel and her "
            "arrival and her work permit is issued. We then register her for the "
            "Settling-In Programme within the window MOM allows and arrange her "
            "transport to the training centre, so it is not something you have to "
            "organise."
        ),
    },
    {
        "service_type": "direct_hiring",
        "nationality": "all",
        "section_heading": "Direct hire - after approval, helper already here",
        "question": "What happens after approval if the helper is already in Singapore?",
        "answer": (
            "There is no embassy step and no travel to arrange. Her work permit is "
            "issued directly, and we register her for the Settling-In Programme "
            "within the window MOM allows if she has not already completed it. We "
            "then go through the handover with you, which is why this route is "
            "noticeably shorter than bringing someone in from overseas."
        ),
    },
    {
        "service_type": "direct_hiring",
        "nationality": "all",
        "section_heading": "Direct hire - bond and insurance",
        "question": "What insurance and security bond are needed for a direct hire?",
        "answer": (
            "MOM requires a security bond of $5,000 for a helper who is not Malaysian, "
            "and we arrange it as an insured bond so you are not putting the money up "
            "yourself. She also needs medical insurance and personal accident insurance "
            "meeting MOM's minimum coverage, which we arrange to MOM's specifications "
            "alongside her medical examination. Our agent will confirm the current "
            "minimums and what the cover costs."
        ),
    },
    {
        "service_type": "direct_hiring",
        "nationality": "all",
        "section_heading": "Direct hire - handover and close",
        "question": "What happens at the end of a direct hire?",
        "answer": (
            "We go through the employment contract to make sure it covers everything MOM "
            "requires - salary, rest days, duties and termination terms - so nothing is "
            "left vague. Then we complete the handover pack and the orientation "
            "checklist with you and your helper, collect her work permit card and pass "
            "it to you, and close the case."
        ),
    },
    # --- 2026-09-08: work permit renewal, documents and the full process ----
    #
    # Filed under `renewal`, which is the work-permit-renewal service key.
    #
    # The KB already held general FAQ material on renewals - validity, what
    # happens if it lapses, the 6-monthly medical - but not the agency's own
    # checklist, and in particular not the MOM RENEWAL NOTIFICATION, which the
    # source calls essential to apply at all. An employer who does not know to
    # look for it cannot start.
    #
    # Rewritten from the client's side as before. Dropped as internal: creating
    # and attaching the user account, and the instruction to buy insurance
    # before 5pm so it clears overnight. The overnight wait itself is kept,
    # because it is why the submission happens the following day and that is
    # the client's business; the 5pm cutoff is ours.
    #
    # Every figure here is small (8 weeks, 1 week, 2 weeks, 6-monthly), so none
    # trips ungrounded_figures, and all of them come from the agency's own
    # flow. `renewal` is a small-ticket service and is NOT in
    # COST_WITHHELD_SERVICES, so it may quote costs freely - but there is still
    # no agency fee for work permit renewal anywhere in the KB, so none of
    # these rows names one. Load the fee and it will quote it with no code
    # change.
    {
        "service_type": "renewal",
        "nationality": "all",
        "section_heading": "Work permit renewal - documents from the employer",
        "question": "What documents do I need to renew my helper's work permit?",
        "answer": (
            "Five things from you: a copy of your NRIC, the Renewal Notification MOM "
            "sends you before the permit expires, your helper's passport, her new "
            "salary, and the number of rest days she will have. You also authorise us "
            "through the MOM website so we can submit on your behalf. The Renewal "
            "Declaration form is ours to prepare - you only sign it."
        ),
    },
    {
        "service_type": "renewal",
        "nationality": "all",
        "section_heading": "Work permit renewal - the Renewal Notification",
        "question": "What is the Renewal Notification for a work permit?",
        "answer": (
            "It is the notice MOM sends you roughly 8 weeks before your helper's work "
            "permit expires, and the renewal cannot be applied for without it. When it "
            "arrives, send us a copy and we can start. If you think it is due and you "
            "have not seen it, tell us and we will look into it rather than leaving it "
            "to the last minute."
        ),
    },
    {
        "service_type": "renewal",
        "nationality": "all",
        "section_heading": "Work permit renewal - documents we prepare",
        "question": "What documents does Ming Hwee prepare for a work permit renewal?",
        "answer": (
            "The Renewal Declaration form, which you sign electronically. We complete "
            "it, add the new insurance policy number and its expiry date once the "
            "insurance is in place, and upload it to MOM with the submission. "
            "Everything else on the renewal is paperwork you already hold rather than "
            "anything you have to draw up."
        ),
    },
    {
        "service_type": "renewal",
        "nationality": "all",
        "section_heading": "Work permit renewal - the steps",
        "question": "What are the steps to renew my helper's work permit?",
        "answer": (
            "There are six. First, MOM sends you the Renewal Notification before the "
            "permit expires and you pass us a copy. Second, we collect what we need "
            "from you - your NRIC copy, her passport, her new salary and her number of "
            "rest days. Third, we send you an authorisation request to approve on the "
            "MOM site so we can act for you. Fourth, you sign the Renewal Declaration. "
            "Fifth, we arrange her insurance, add the new policy details to the "
            "declaration and submit the renewal to MOM. Sixth, the renewal "
            "confirmation and a temporary work permit come through and we send them "
            "to you. Tell us which step you would like more detail on."
        ),
    },
    {
        "service_type": "renewal",
        "nationality": "all",
        "section_heading": "Work permit renewal - when to start",
        "question": "When should I start renewing my helper's work permit?",
        "answer": (
            "As soon as the Renewal Notification arrives, which MOM sends roughly 8 "
            "weeks before the permit expires. Starting then leaves room for the "
            "authorisation, the insurance and the submission without anything being "
            "rushed. Letting a permit lapse is not a small thing - it leaves your "
            "helper working illegally - so it is worth acting on the notice rather "
            "than filing it."
        ),
    },
    {
        "service_type": "renewal",
        "nationality": "all",
        "section_heading": "Work permit renewal - the authorisation",
        "question": "What is the e-authorisation for a work permit renewal?",
        "answer": (
            "It is how you give us permission to submit the renewal to MOM on your "
            "behalf. We send you a request, and you approve it on the MOM website. The "
            "link stays valid for 1 week, so it is worth doing when it arrives - if it "
            "lapses we simply send a new one. Once you have authorised it, there is a "
            "2-week window to get the renewal completed, which is comfortably enough "
            "for the rest of it."
        ),
    },
    {
        "service_type": "renewal",
        "nationality": "all",
        "section_heading": "Work permit renewal - after you authorise",
        "question": "What happens after I authorise the work permit renewal?",
        "answer": (
            "You sign the Renewal Declaration, and we arrange your helper's insurance. "
            "That processes overnight, so the renewal transaction goes through the "
            "following day. We add the new policy number and expiry date to the signed "
            "declaration, upload it to the MOM website and submit. The temporary work "
            "permit and the renewal confirmation are generated on submission, and we "
            "send the confirmation on to you."
        ),
    },
    {
        "service_type": "renewal",
        "nationality": "all",
        "section_heading": "Work permit renewal - confirmation",
        "question": "How do I know my helper's work permit renewal has gone through?",
        "answer": (
            "A renewal confirmation and a temporary work permit are generated the "
            "moment the submission goes in, and we forward the confirmation to you so "
            "you have it in writing. The temporary permit covers her while the new card "
            "is produced. You do not need to chase us for it."
        ),
    },
    {
        "service_type": "renewal",
        "nationality": "all",
        "section_heading": "Work permit renewal - what the employer does",
        "question": "What do I need to do myself for my helper's work permit renewal?",
        "answer": (
            "Four things, and none of them takes long. Send us the Renewal "
            "Notification when MOM sends it to you, along with a copy of your NRIC and "
            "your helper's passport. Tell us her new salary and how many rest days she "
            "will have. Approve the authorisation request on the MOM site within the "
            "week it stays valid. Then sign the Renewal Declaration we prepare. We "
            "handle the insurance, the submission and the confirmation."
        ),
    },
    {
        "service_type": "renewal",
        "nationality": "all",
        "section_heading": "Work permit renewal - the medical examination",
        "question": "Does my helper need a medical examination for the work permit renewal?",
        "answer": (
            "Your helper has a medical examination every 6 months throughout her "
            "employment, and we coordinate it for you as it falls due rather than "
            "leaving you to track the dates. It runs alongside the renewal rather than "
            "being part of the submission itself."
        ),
    },
    # --- 2026-09-08: passport renewal, the per-nationality checklist --------
    #
    # The agency's own quick-reference and document checklist. Additions only
    # here; the rows it CONTRADICTS are corrected in UPDATES below.
    #
    # The fee finally exists. "No agency fee for passport renewal anywhere in
    # the KB" has been the standing gap since 2026-09-04, and it is why a cost
    # question on this service could only ever be deferred. $450 for a Filipino
    # and for an Indonesian helper. NO Myanmar fee was given, so none is
    # stated - passport_renewal is a small-ticket service and is not in
    # COST_WITHHELD_SERVICES, so what is here goes out, and inventing the
    # missing third would go out too.
    #
    # Kept OUT as internal: "always confirm the appointment date with the
    # runner first" and "check available appointment dates with the runner
    # before advising the client". Those instruct our staff. The client-facing
    # fact underneath - that we confirm the appointment before committing to a
    # date - is in the row below, which is the part that affects them.
    {
        "service_type": "passport_renewal",
        "nationality": "all",
        "section_heading": "Passport renewal - cost",
        "question": "How much does it cost to renew my helper's passport?",
        "answer": (
            "It is $450 for a Filipino helper and $450 for an Indonesian helper. That "
            "covers us handling the embassy paperwork, the forms and the runner who "
            "takes her through the appointment. If your helper is of another "
            "nationality, tell us and our agent will confirm the cost for her "
            "embassy."
        ),
    },
    {
        "service_type": "passport_renewal",
        "nationality": "all",
        "section_heading": "Passport renewal - original passport or a copy",
        "question": "Do you need my helper's original passport?",
        "answer": (
            "It depends on her nationality. For a Filipino helper, yes - the embassy "
            "requires her ORIGINAL passport, not a copy, so we will need to hold it "
            "for the renewal. For an Indonesian helper a copy of the passport is "
            "enough. Either way we also need a copy of your NRIC and a copy of her "
            "work permit."
        ),
    },
    {
        "service_type": "passport_renewal",
        "nationality": "all",
        "section_heading": "Passport renewal - when to start",
        "question": "When should I start my helper's passport renewal?",
        "answer": (
            "For a Filipino helper, start about 2 months before you need the new "
            "passport - the embassy appointment and the processing together take that "
            "sort of time. For an Indonesian helper it is quicker, but the appointment "
            "still has to be available. We check the appointment dates before giving "
            "you a date to work to, rather than promising one and moving it."
        ),
    },
    {
        "service_type": "passport_renewal",
        "nationality": "all",
        "section_heading": "Passport renewal - forms we prepare",
        "question": "What forms does Ming Hwee prepare for my helper's passport renewal?",
        "answer": (
            "For a Filipino helper we prepare the embassy set - the contract, the "
            "Undertaking Form, Annex A, the passport renewal form and the OFW "
            "Information Sheet - and return them to the embassy with original "
            "signatures on them, so those cannot be signed electronically or "
            "photocopied. For an Indonesian helper we provide the passport form for "
            "completing and signing. You do not have to source any of these yourself."
        ),
    },

    # --- 2026-09-08: home leave -----------------------------------------------
    #
    # The KB held three home-leave rows and none of them was operational: is it
    # compulsory, who pays for the flights, and one untitled chunk. No document
    # list, no process, no fee, no lead time - so every practical question about
    # a home leave got the holding line, exactly as passport renewal did before
    # 2026-09-07.
    #
    # The route is decided by nationality and it changes MORE here than it does
    # for a passport renewal: the Philippines needs the ORIGINAL passport, a
    # ticket itinerary and six embassy forms returned with original signatures,
    # takes about 4 weeks and costs $420 (was $400 until 2026-12-29); Indonesia needs copies and one form we
    # provide, takes about 2 weeks and costs $250. Quote the wrong one and the
    # client has the wrong price, the wrong deadline and the wrong paperwork.
    # info_collector._ROUTE_BY_NATIONALITY covers the turns where we do not yet
    # know which of the two applies.
    #
    # Kept OUT as internal: "confirm embassy appointment availability with the
    # runner" instructs our staff. The client-facing fact underneath - that we
    # check what is available before giving them a date - is in the rows below.
    #
    # No Myanmar fee, timeline or document list was given, so none is stated.
    {
        "service_type": "home_leave",
        "nationality": "all",
        "section_heading": "Home leave - what it involves",
        "question": "What is home leave and what does Ming Hwee handle?",
        "answer": (
            "Home leave is your helper going back to her home country between "
            "contracts and then returning to work for you. We handle the embassy "
            "endorsement, the levy waiver for the period she is away, deferring her "
            "six-monthly medical if one falls due while she is out, and coordinating "
            "her flights and her return. The embassy endorsement itself is usually "
            "approved within about 10 working days, but the overall lead time is "
            "longer and depends on her nationality."
        ),
    },
    {
        "service_type": "home_leave",
        "nationality": "all",
        "section_heading": "Home leave - documents",
        "question": "What documents are needed for my helper's home leave?",
        "answer": (
            "It depends on her nationality. For a Filipino helper we need a copy of "
            "your NRIC, a copy of her work permit, her ORIGINAL passport and her "
            "ticket itinerary, plus the embassy set we prepare - the contract, the "
            "Undertaking Form, Annex A, the Balik-Manggagawa Information Sheet, the "
            "OFW Information Sheet and the Home Leave OEC form - all returned with "
            "original signatures. For an Indonesian helper we need a copy of your "
            "NRIC, a copy of her work permit and a copy of her passport, plus the "
            "Home Leave form we provide for her to complete and sign. Tell us her "
            "nationality and we can be exact."
        ),
    },
    {
        "service_type": "home_leave",
        "nationality": "PH",
        "section_heading": "Home leave - Philippines documents",
        "question": "What documents does a Filipino helper need for home leave?",
        "answer": (
            "From you we need a copy of your NRIC, a copy of her work permit, her "
            "ORIGINAL passport rather than a copy, and her ticket itinerary. We "
            "prepare the embassy set - the contract, the Undertaking Form, Annex A, "
            "the Balik-Manggagawa Information Sheet, the OFW Information Sheet and "
            "the Home Leave OEC form - and each of those has to come back to us with "
            "an original signature on it, not a scan or a photocopy. Allow about 4 "
            "weeks, because an embassy appointment is required."
        ),
    },
    {
        "service_type": "home_leave",
        "nationality": "ID",
        "section_heading": "Home leave - Indonesia documents",
        "question": "What documents does an Indonesian helper need for home leave?",
        "answer": (
            "From you we need a copy of your NRIC, a copy of her work permit and a "
            "copy of her passport - the original is not required. We provide the Home "
            "Leave form for her to complete and sign, and we deal with the embassy "
            "ourselves. Allow about 2 weeks."
        ),
    },
    {
        "service_type": "home_leave",
        "nationality": "all",
        "section_heading": "Home leave - process",
        "question": "What is the process for arranging my helper's home leave?",
        "answer": (
            "Six steps. First we take her passport and contract details and confirm "
            "her nationality and the dates she wants to travel. Second we check what "
            "embassy appointments are actually available and tell you the lead time - "
            "about 4 weeks for a Filipino helper, about 2 weeks for an Indonesian "
            "one. Third we ask you for the documents her embassy needs, which differ "
            "by nationality. Fourth we prepare the endorsement forms, get the "
            "signatures required and submit them. Fifth we process the levy waiver "
            "for the period she is away and defer her six-monthly medical if one "
            "falls due. Sixth we coordinate her flights and her return, and keep you "
            "updated from submission through to the day she is back."
        ),
    },
    {
        "service_type": "home_leave",
        "nationality": "all",
        "section_heading": "Home leave - timing",
        "question": "How long does it take to arrange home leave?",
        "answer": (
            "It depends on her nationality. For a Filipino helper allow about 4 "
            "weeks, because an embassy appointment has to be booked. For an "
            "Indonesian helper allow about 2 weeks. The endorsement itself is usually "
            "approved within about 10 working days once it is in. We check what "
            "appointments are available before giving you a date to work to, so the "
            "earlier we have the documents the more choice there is."
        ),
    },
    {
        "service_type": "home_leave",
        "nationality": "all",
        "section_heading": "Home leave - cost",
        "question": "How much does home leave cost?",
        "answer": (
            "It is $420 for a Filipino helper and $250 for an Indonesian helper. That "
            "covers the embassy endorsement and the paperwork we handle for you. "
            "Flights are separate, and who pays for them follows what your employment "
            "contract says. If a Filipino helper's application has to be rushed there "
            "is an additional $40, and the embassy will want proof of the urgency or "
            "a letter explaining it. If your helper is of another nationality, tell "
            "us and our agent will confirm the cost for her embassy."
        ),
    },
    {
        "service_type": "home_leave",
        "nationality": "PH",
        "section_heading": "Home leave - urgent requests",
        "question": "Can my helper's home leave be arranged urgently?",
        "answer": (
            "For a Filipino helper, yes - there is an additional $40 on top of the "
            "$420 for an urgent request, and the embassy will want proof of the "
            "urgency or a letter of explanation setting out why it cannot wait, so "
            "have that ready. Without an urgent request, allow the usual 4 weeks "
            "because the appointment still has to be booked."
        ),
    },
    {
        "service_type": "home_leave",
        "nationality": "all",
        "section_heading": "Home leave - levy",
        "question": "Do I still pay the levy while my helper is on home leave?",
        "answer": (
            "The levy is waived for the period she is away on home leave. That waiver "
            "is automatic and we process it as part of the arrangement, so there is "
            "nothing separate for you to file."
        ),
    },
    {
        "service_type": "home_leave",
        "nationality": "all",
        "section_heading": "Home leave - six-monthly medical",
        "question": "What happens to the six-monthly medical while my helper is on home leave?",
        "answer": (
            "If one falls due while she is away it is deferred, and we arrange that as "
            "part of the same request rather than leaving you to sort it out. She "
            "takes it after she is back."
        ),
    },
    {
        "service_type": "home_leave",
        "nationality": "all",
        "section_heading": "Home leave - what the employer does",
        "question": "What do I need to do as the employer for my helper's home leave?",
        "answer": (
            "Tell us her nationality and the dates she wants to travel, then give us "
            "the documents her embassy needs. A copy of your NRIC and a copy of her "
            "work permit either way; a Filipino helper also needs her original "
            "passport and her ticket itinerary, an Indonesian helper needs a copy of "
            "her passport. After that you sign the forms we prepare and return them "
            "to us, and for a Filipino helper those need original signatures. We take "
            "care of the embassy, the levy waiver, the medical deferral and the "
            "flight coordination."
        ),
    },
    {
        "service_type": "home_leave",
        "nationality": "all",
        "section_heading": "Home leave - flights",
        "question": "Does Ming Hwee arrange the flights for home leave?",
        "answer": (
            "We coordinate the flight booking and her return travel, and we keep you "
            "updated from the day the application goes in through to the day she is "
            "back. Who pays for the ticket is a separate matter and follows what your "
            "employment contract says."
        ),
    },

    # --- 2026-09-08: replacement ----------------------------------------------
    #
    # Fourteen rows already carried service_type='replacement' and not one of
    # them described how a replacement is actually done. Two are FAQ answers
    # (the guarantee, and what to do about performance) and TWELVE are raw
    # clauses lifted from the Client Service Agreement - refund percentages,
    # entitlement tables, "subject to the conditions in Clause 4".
    #
    # So clause 3.1 - "the Employer is entitled to two (2) replacement(s) of MDW
    # within a period of six (6) months" - was the TOP match for seven different
    # questions, measured 2026-09-08 under service=replacement: "what is the
    # process" 0.417, "what documents are needed" 0.443, "what forms do i have
    # to sign" 0.438, "how does a replacement work" 0.483, "what happens when
    # she arrives" 0.489, "how long does a replacement take" 0.484. Five of
    # those clear the 0.40 floor, so _answerable() read True and the widening
    # retry never fired: a client asking what paperwork to gather would have
    # been read a refund-entitlement clause, confidently.
    #
    # The incoming candidate's half MIRRORS NEW HIRING, in the agency's own
    # words, and the shared MOM steps were moved to 'general' on 2026-09-08 for
    # direct hire - so they are already reachable from here (measured: "what is
    # an IPA" 0.530, "what is the Settling-In Programme" 0.554). Nothing is
    # duplicated for that reason. Only what is genuinely replacement-specific
    # is below: the two forms that replace the new-hire fee schedule, the
    # document checklist, and the nine steps.
    #
    # Kept OUT as internal: creating and attaching the employer account, the
    # dashboard that shows the matched profiles, the partnering agent by that
    # name, notifying the transport company, and case closure. Those describe
    # our own workflow to the person it is being run on.
    #
    # NO replacement fee is stated. The source names a "Replacement Services &
    # Fees form" but gives no amount, and the existing FAQ row already says a
    # replacement inside the guarantee period carries no additional agency
    # service fee. Inventing a figure to sit beside that is how the KB ends up
    # contradicting itself.
    {
        "service_type": "replacement",
        "nationality": "all",
        "section_heading": "Replacement - what it is",
        "question": "What is a replacement and how does it work?",
        "answer": (
            "A replacement is swapping the helper you have now for a different one, "
            "usually because she is not the right fit for your household. For the "
            "incoming helper it runs like a new hire - we shortlist candidates against "
            "your revised requirements, you interview and confirm one, and we handle "
            "the Work Permit application, the insurance and security bond, her medical "
            "and her arrival. What differs is the paperwork at your end: you sign a "
            "Replacement form and a Replacement Services and Fees form rather than the "
            "full new-hire fee schedule."
        ),
    },
    {
        "service_type": "replacement",
        "nationality": "all",
        "section_heading": "Replacement - documents from the employer",
        "question": "What documents are needed for a replacement?",
        "answer": (
            "From you we need a copy of your NRIC and proof of income - either your "
            "Income Tax Assessment or a Declaration of Monthly Income. If you are a "
            "foreign employer that is your Employment Pass or S Pass together with "
            "your passport, or a company letter together with your tenancy agreement. "
            "If this would be an additional helper we also need identification copies "
            "for the children or elderly in your care. For the incoming helper we need "
            "her passport copy, her medical report and her school certificate, and "
            "those come to us through her agency rather than from you."
        ),
    },
    {
        "service_type": "replacement",
        "nationality": "all",
        "section_heading": "Replacement - forms we prepare",
        "question": "What forms does Ming Hwee prepare for a replacement?",
        "answer": (
            "Seven, and we prepare all of them for you to sign electronically: the "
            "Replacement form, the Replacement Services and Fees form, the "
            "Authorisation Form, the Employer Particulars form, the last page of the "
            "helper's biodata, the Job Offer Form, and her Employment History if she "
            "has worked in Singapore before. You do not have to source any of these "
            "yourself."
        ),
    },
    {
        "service_type": "replacement",
        "nationality": "all",
        "section_heading": "Replacement - process",
        "question": "What is the process for replacing my helper?",
        "answer": (
            "There are nine steps. First we go through your household again and your "
            "revised requirements, since whatever is not working usually changes them. "
            "Second we shortlist the closest matching candidates and arrange a video "
            "interview so you can meet them. Third, once you confirm the one you want, "
            "you sign the Replacement form. Fourth you authorise us through Singpass "
            "to deal with MOM on your behalf and give us your personal details. Fifth "
            "we prepare the rest of the set for you to sign electronically. Sixth we "
            "send the Job Offer Form to her agency for her to sign, collect her "
            "passport copy, medical report and school certificate, and confirm she is "
            "medically fit. Seventh we submit the application to MOM, and once the IPA "
            "is issued both you and she sign it and we upload it, which is what allows "
            "the Work Permit to be issued. Eighth we arrange her insurance and the "
            "security bond and check when you are free to collect her. Ninth she "
            "arrives, has her medical and her Settling-In Programme, and we hand over "
            "to you."
        ),
    },
    {
        "service_type": "replacement",
        "nationality": "all",
        "section_heading": "Replacement - what the employer does",
        "question": "What do I need to do myself for a replacement?",
        "answer": (
            "Five things. Tell us what needs to change about the requirements, so we "
            "are not matching you against the same brief. Sit in on the video "
            "interviews and confirm the helper you want. Authorise us through Singpass "
            "so we can transact with MOM for you. Sign the set we prepare, including "
            "the Replacement form and the IPA when it is issued. And be available to "
            "collect her when she arrives. We do the rest."
        ),
    },
    {
        "service_type": "replacement",
        "nationality": "all",
        "section_heading": "Replacement - after you confirm the candidate",
        "question": "What happens after I choose the replacement helper?",
        "answer": (
            "You sign the Replacement form, then authorise us through Singpass to "
            "transact with MOM on your behalf and give us your personal details. We "
            "prepare the rest of the documents for you to sign electronically, send "
            "the Job Offer Form to her agency for her to sign, and collect her "
            "passport copy, medical report and school certificate to confirm she is "
            "medically fit. Then the application goes to MOM."
        ),
    },
    {
        "service_type": "replacement",
        "nationality": "all",
        "section_heading": "Replacement - how it differs from a new hire",
        "question": "How is a replacement different from hiring a new helper?",
        "answer": (
            "For the incoming helper it is the same job - matching, the interview, the "
            "MOM application, the insurance and security bond, the medical, the "
            "Settling-In Programme and the handover all run exactly as they do for a "
            "new hire. The difference is what you sign: a Replacement form and a "
            "Replacement Services and Fees form instead of the full new-hire fee "
            "schedule. We also start from your revised requirements rather than a "
            "blank brief, since we already know your household."
        ),
    },
    {
        "service_type": "replacement",
        "nationality": "all",
        "section_heading": "Replacement - interviewing",
        "question": "Do I get to interview the replacement helper?",
        "answer": (
            "Yes. We shortlist the candidates who most closely match your revised "
            "requirements and arrange a video interview so you can meet them before "
            "deciding. If none of them is right we go back to the requirements and "
            "look again rather than pressing you to take one."
        ),
    },
    {
        "service_type": "replacement",
        "nationality": "all",
        "section_heading": "Replacement - the incoming helper's documents",
        "question": "What do you need from the incoming replacement helper?",
        "answer": (
            "Her passport copy, her medical report and her school certificate, and a "
            "signed Job Offer Form. Those come to us through her agency, so there is "
            "nothing for you to chase. We confirm she is medically fit before the "
            "application goes to MOM."
        ),
    },
    # Shared with every service that brings a helper in on a new Work Permit,
    # so filed as 'general' rather than copied - the same decision as the eight
    # rows moved there on 2026-09-08, and for the same reason (§9.8: duplicated
    # constants diverge). Measured before this row existed: "do i need to buy
    # insurance" scored 0.000 under service=replacement - nothing in the whole
    # knowledge base matched it, because the only row that answers it is
    # phrased "for a direct hire" and the filter excluded it.
    #
    # No insurance MINIMUM is stated - see CLAUDE.md §9.13, the KB disagrees
    # with itself three ways and it is Ming Hwee's call, not this script's. The
    # $5,000 bond is documented as quotable and is phrased the way the existing
    # direct-hire row phrases it, deliberately clear of the words
    # quotes_hiring_package_cost fires on.
    {
        "service_type": "general",
        "nationality": "all",
        "section_heading": "Insurance and security bond",
        "question": "Do I need to buy insurance and a security bond for my helper?",
        "answer": (
            "Both are required and we arrange both for you. MOM requires a security "
            "bond of $5,000 for a helper who is not Malaysian, and we put it in place "
            "as an insured bond so you are not laying the money out yourself. She also "
            "needs medical insurance and personal accident insurance at the coverage "
            "MOM sets, and we buy those before the Work Permit is issued. Our agent "
            "will confirm the coverage figures for you."
        ),
    },

    # --- 2026-09-08: the consolidated cost + timeline table -------------------
    #
    # The agency's summary of what every service costs and how long it takes.
    # Two kinds of entry, and they are handled differently.
    #
    # WHERE A FEE IS STATED it goes in: work permit renewal $695, and this
    # closes the last standing content gap - "no agency fee for work permit
    # renewal anywhere in the KB" has been open since 2026-09-04. Passport
    # renewal ($450) and home leave ($400 / $250; $420 since 2026-12-29) were already loaded and match.
    #
    # WHERE A FEE IS NOT STATED nothing is invented. Their instruction: "the
    # service which do not have the timeline and cost that means we dont have to
    # open that live agent will handle that". New hiring, direct hiring,
    # replacement and transfer therefore defer to a consultant, and the three
    # that were not already withheld mechanically joined COST_WITHHELD_SERVICES
    # in the same change.
    #
    # Three EXISTING rows contradicted the table and were corrected rather than
    # stacked - see UPDATES at the foot of this file.
    {
        "service_type": "renewal",
        "nationality": "all",
        "section_heading": "Work permit renewal - cost",
        "question": "How much does it cost to renew my helper's work permit?",
        "answer": (
            "Work permit renewal is $695. That covers us handling the whole thing for "
            "you - the authorisation, the declaration, the insurance arrangement and "
            "the submission to MOM. Your helper's insurance premium and her medical "
            "examination are separate, since those are paid to the insurer and the "
            "clinic rather than to us."
        ),
    },
    {
        "service_type": "renewal",
        "nationality": "all",
        "section_heading": "Work permit renewal - how long it takes",
        "question": "How long does a work permit renewal take?",
        "answer": (
            "About a week from the point we have what we need from you, and often "
            "faster - the processing itself usually runs around 3 days. The part "
            "worth planning around is not the processing but the start: MOM sends you "
            "the Renewal Notification roughly 8 weeks before the permit expires, and "
            "the sooner we have that and your authorisation, the more room there is."
        ),
    },
    {
        "service_type": "replacement",
        "nationality": "all",
        "section_heading": "Replacement - how long it takes",
        "question": "How long does a replacement take?",
        "answer": (
            "Around 4 to 6 weeks if the replacement helper is coming from overseas, "
            "which covers the matching and interviews, the MOM application, her "
            "insurance and bond, and her travel and arrival. A helper already in "
            "Singapore is quicker, because there is no embassy stage and no flight. "
            "The biggest variable at the front is how quickly you settle on a "
            "candidate."
        ),
    },
    {
        "service_type": "replacement",
        "nationality": "all",
        "section_heading": "Replacement - cost",
        "question": "How much does a replacement cost?",
        "answer": (
            "If the helper being replaced was placed by Ming Hwee less than 6 months "
            "ago, the replacement falls under her package (2 replacements within 6 "
            "months), for the replacement and documentation fee that package sets. "
            "The insurance and the third-party processing fees are charged again on "
            "the replacement. If she was placed with us 6 months ago or more, was not "
            "placed by us, or we cannot tell, our agent will confirm the cost. Either "
            "way you sign a Replacement Services and Fees form rather than the full "
            "new-hire schedule."
        ),
    },
    {
        "service_type": "transfer",
        "nationality": "all",
        "section_heading": "Transfer - how long it takes",
        "question": "How long does it take from interview to my helper starting?",
        "answer": (
            "Around 1 to 2 weeks from the interview to her starting work. Inside that, "
            "the MOM approval itself usually takes 1 to 3 working days, and once it is "
            "approved we purchase the required insurance and she can start the "
            "following day. It stretches if MOM asks for additional documents."
        ),
    },
    {
        "service_type": "transfer",
        "nationality": "all",
        "section_heading": "Transfer - cost",
        "question": "How much does a transfer cost?",
        "answer": (
            "There is a transfer fee, and our agent will confirm the amount for "
            "your situation rather than have me quote you something that turns out not "
            "to apply. It is a good deal less involved than a full overseas "
            "recruitment, since there is no embassy stage and no flight. Government "
            "and third-party costs such as the insurance are separate."
        ),
    },
    {
        "service_type": "direct_hiring",
        "nationality": "all",
        "section_heading": "Direct hire - cost",
        "question": "How much does a direct hire cost compared to hiring through the agency?",
        "answer": (
            "A direct hire costs less than a full recruitment, because you have "
            "already found the helper yourself and there is no sourcing, matching or "
            "interviewing for us to do. What you are paying for is the processing - "
            "the MOM application, the documents, the insurance and bond, and getting "
            "her here and settled. Our agent will confirm the exact figure for your "
            "case."
        ),
    },

    # --- 2026-09-09: the client's OWN next steps ----------------------------
    #
    # The briefing that went out on 2026-09-09 gave the timing, the cost and a
    # numbered document list and then stopped, and the agency asked for the
    # process back: "after the document, tell the user, this is the further
    # process you have to follow for the passport renewal."
    #
    # That is NOT the process taken out at the 2026-09-09 meeting. The rows
    # that answer "what is the process for renewing a passport" describe the
    # embassy appointment and the runner - our processing, and the meeting was
    # explicit that it comes out of what we volunteer. What the client is
    # asking for here is the half from THEIR side: confirm, pay, send the
    # documents, sign the forms, hear back. Nothing in the KB said that, so the
    # briefing had nothing to build a next-steps list out of and adding it to
    # the instruction alone would have been an invitation to improvise one.
    #
    # The payment step is the agency's own, from the 2026-09-09 meeting: the
    # order they described is client confirms -> payment -> forms -> internal
    # processing. Nothing in the bot takes money; this only tells the client
    # who will raise it and when.
    #
    # Deliberately no appointment, no runner, no embassy, and no figures.
    {
        "service_type": "passport_renewal",
        "nationality": "all",
        "section_heading": "Passport renewal - what happens from here",
        "question": "What happens next once I confirm my helper's passport renewal?",
        "answer": (
            "Once you confirm you want to go ahead, our team gets in touch to run "
            "through the details and the payment with you. You send us a copy of your "
            "NRIC and a copy of her work permit, together with her passport - the "
            "original for a Filipino helper, a copy for an Indonesian helper. We "
            "prepare the forms and send them over, and you and your helper sign them "
            "and return the signed set to us. From there we take care of the rest and "
            "keep you updated, and we let you know as soon as her new passport is "
            "ready."
        ),
    },
]


# What the employer provides for a transfer. One string, read by the ROWS entry
# below and by the UPDATES entry that corrected the live row, so a fresh load
# and a corrected one cannot disagree.
# The helper's ten rights, from Module 27 (Helper Rights). One line each, in
# the module's order; every fact is in that module's own rows. Shared by the
# row and its UPDATES entry, so a fresh load and a corrected one agree.
_HELPER_RIGHTS_ANSWER = (
    "1. Salary: your full salary every month, by the date in your contract, "
    "with nothing taken that is not in the contract.\n"
    "2. Rest day: one day off every week, and at least one real day off every "
    "month that cannot be swapped for money.\n"
    "3. Passport: it belongs to you, and you keep it.\n"
    "4. Food: three meals a day, enough to eat, and food you can eat.\n"
    "5. Room and sleep: a mattress, privacy, and at least 7 hours of sleep at "
    "night.\n"
    "6. Phone: your own phone, and you can talk to your family.\n"
    "7. Placement loan: a copy of what you signed, your balance whenever you "
    "ask, no more taken than you agreed, and your full salary once it is paid "
    "off. Owing money never takes away your rights.\n"
    "8. Safety: no one may hit, hurt or threaten you. In an emergency call the "
    "police on 999.\n"
    "9. Protection: no one may touch you, ask you for sex or pressure you. That "
    "is a crime, never your fault, and you will not lose your job for telling us.\n"
    "10. Transfer: you can ask to move to a new employer. You are paid until "
    "your last working day, and salary already owed is still paid.\n"
    "If something is wrong, talk to your employer, then WhatsApp Ming Hwee at "
    "+65 6534 2277. MOM can help on 1800-339-5505."
)

_TRANSFER_DOCS_FROM_EMPLOYER = (
    "It depends which side of the transfer you are on. If you are taking the "
    "helper on, we need a copy of your NRIC or IC and proof of income - either "
    "your Income Tax Assessment or a Declaration of Monthly Income. If you are "
    "a foreign employer that is your Employment Pass or S Pass together with "
    "your passport, or a company letter together with your tenancy agreement. "
    "We also need her current Work Permit number and its expiry date. If you "
    "are the one releasing her, your written release or consent to the "
    "transfer and her Work Permit details are what we need from you."
)


# --- 2026-09-10: the transfer document checklist ---------------------------
#
# Transfer was the ONLY service with no document rows at all. Every other one
# carries the same pair - "what I provide" and "what Ming Hwee prepares" - and
# a transfer carried neither, so "what documents do I need" inside a transfer
# had nothing to retrieve and could only ever be handed to a human.
#
# Filed as 'general' and NOT as 'transfer', deliberately, and this is the whole
# reason the rows are worth reading before they are moved:
#
#   An EMPLOYER asking about a transfer runs under `transfer_employer` (see
#   CLAUDE.md section 8), and `transfer_employer` is not a service_type any KB
#   row uses - so `_labelled_filter` narrows the search to 'general' and every
#   row filed under `transfer` is invisible to them (section 9.15, measured
#   2026-09-10). This checklist is written FROM the employer's side of the
#   desk - their NRIC, their income proof, the forms the new employer signs -
#   so filing it under `transfer` would put it in the one bucket the person it
#   is for cannot see, and the change would look done and do nothing.
#
#   'general' is the established catch-all: the match function passes
#   `service_type in (filter, 'general')`, so these are reachable from
#   `transfer`, from `transfer_employer`, and from every other service. It is
#   what 2026-09-08 did for the steps direct hire shares with new hiring, and
#   it is one of the two fixes section 9.15 names. It is also forward-
#   compatible with the other one: if `transfer_employer` is later aliased to
#   search under `transfer`, a 'general' row is still reachable, so nothing
#   here has to move again.
#
# The cost of 'general' is that these rows compete inside every OTHER service
# too, so the questions are worded so the word "transfer" carries them - and
# the controls were measured rather than assumed (see the note at the end of
# this block).
ROWS += [
    {
        "service_type": "general",
        # Employer-facing, and that is enforced rather than implied. Every item
        # on this checklist is an EMPLOYER's document - their NRIC, their income
        # proof, the forms the new employer signs. `service_type = 'transfer'`
        # survives resolve_service only for a CANDIDATE (an employer always
        # becomes `transfer_employer`), so with contact_type 'all' these rows
        # were retrieved for a HELPER asking what she needs - and live, on
        # 2026-09-10, that produced "Your NRIC or IC and proof of income"
        # addressed to the helper, mixed with "the new employer provides their
        # own identification" in the same reply. Narrowing to 'employer' is what
        # the column is for: a candidate's search returns candidate + 'all' rows
        # and never sees these, while an employer's returns employer + 'all'.
        "contact_type": "employer",
        "nationality": "all",
        "section_heading": "Transfer - documents from the employer",
        "question": "What documents do I need to provide for a transfer?",
        # The current employer's release is no longer on the TAKING-ON list -
        # see the UPDATES entry for this row (2026-09-29).
        "answer": _TRANSFER_DOCS_FROM_EMPLOYER,
    },
    {
        "service_type": "general",
        # Employer-facing, and that is enforced rather than implied. Every item
        # on this checklist is an EMPLOYER's document - their NRIC, their income
        # proof, the forms the new employer signs. `service_type = 'transfer'`
        # survives resolve_service only for a CANDIDATE (an employer always
        # becomes `transfer_employer`), so with contact_type 'all' these rows
        # were retrieved for a HELPER asking what she needs - and live, on
        # 2026-09-10, that produced "Your NRIC or IC and proof of income"
        # addressed to the helper, mixed with "the new employer provides their
        # own identification" in the same reply. Narrowing to 'employer' is what
        # the column is for: a candidate's search returns candidate + 'all' rows
        # and never sees these, while an employer's returns employer + 'all'.
        "contact_type": "employer",
        "nationality": "all",
        "section_heading": "Transfer - forms we prepare",
        # "documents" is the word that collides. Measured 2026-09-10: worded
        # "What documents does Ming Hwee prepare for a transfer?" this row was
        # top for new_hiring's OWN question "what documents does ming hwee
        # prepare (new hiring)" at 0.754 against 0.726 - a 'general' row
        # displacing the service-specific row it sits beside, which is the
        # standing cost of the general bucket and the reason the controls are
        # measured rather than assumed. "forms" separates them (0.708 vs 0.717,
        # and 0.535 vs 0.551 on the other phrasing) while losing nothing on the
        # transfer side, and it is the wording `replacement` and
        # `passport_renewal` already use for their own version of this row.
        "question": "What forms does Ming Hwee prepare for a transfer?",
        "answer": (
            "Seven, and we prepare all of them for you. The transfer agreement between "
            "the current and the new employer, which sets out how the costs are shared "
            "and is kept on file for a year in case MOM asks to see it. The "
            "Authorisation Form, which the new employer signs through Singpass so we "
            "can transact with MOM on their behalf. The Employer Particulars form for "
            "the new employer. The Job Offer Form. And a fresh Employment Contract, "
            "Safety Agreement and Rest-Day form for the new employer. You do not have "
            "to source any of these yourself."
        ),
    },
    {
        "service_type": "general",
        # Employer-facing, and that is enforced rather than implied. Every item
        # on this checklist is an EMPLOYER's document - their NRIC, their income
        # proof, the forms the new employer signs. `service_type = 'transfer'`
        # survives resolve_service only for a CANDIDATE (an employer always
        # becomes `transfer_employer`), so with contact_type 'all' these rows
        # were retrieved for a HELPER asking what she needs - and live, on
        # 2026-09-10, that produced "Your NRIC or IC and proof of income"
        # addressed to the helper, mixed with "the new employer provides their
        # own identification" in the same reply. Narrowing to 'employer' is what
        # the column is for: a candidate's search returns candidate + 'all' rows
        # and never sees these, while an employer's returns employer + 'all'.
        "contact_type": "employer",
        "nationality": "all",
        "section_heading": "Transfer - releasing your helper",
        "question": "What do I need to provide if I am releasing my helper to a new employer?",
        "answer": (
            "Two things from you: your written release or consent to the transfer, and "
            "her current Work Permit number and expiry date. You will also be asked to "
            "sign the transfer agreement between yourself and the new employer, which "
            "sets out how the costs are shared - we prepare that for you. Her new "
            "employer provides their own identification and proof of income, not you."
        ),
    },
]


# Rows that already exist and need CHANGING rather than adding. ROWS above is
# purely additive and skips on question + service_type, which is right for new
# material and wrong for a row that has become untrue, or that is filed where
# only one of the two services that need it can see it.
#
# `where` locates the row; `set` is what changes. Every entry states why.
# Nothing goes here to reword a row.
#
# Idempotent in both directions: if `set` moves the row's service_type, a
# re-run looks for it under the NEW value too and skips when it is already
# there, so this can be run as often as ROWS can.
# ---------------------------------------------------------------------------
# The helper's own journey, written for HER.
#
# Agency, 2026-09-10, after testing the flow as a job seeker: "the bot did not
# explain the next steps/process to the candidate."
#
# It could not. Counted the same day: 27 rows carry contact_type='candidate'
# and every one of them is rights, behaviour or settling-in advice - what she
# is owed on food, rest days, her passport and her phone, who to call in an
# emergency. There was nothing at all about the journey she is actually on:
# register, be matched, be interviewed, be confirmed, get a permit, fly, land.
#
# And nothing is what she got. Measured through the real retriever, as a
# candidate: `candidate_new_hiring` is not a service_type any row uses, so
# _labelled_filter narrows her to `general` (the section 9.15 shape, one
# service along) and the top match for "what is the process" was the
# CANDIDATE APPLICATION CHECKLIST clause at 0.440; "what happens next"
# returned "I am applying of my own free will, without being forced" at 0.426;
# "what is the further process I have to follow" returned "Do I need to attend
# a course before hiring a helper?" - an EMPLOYER's question answered to a
# helper. Every one of those is ABOVE the 0.40 floor, so _answerable() read
# True and the widening retry never fired. That is the same silent-success
# signature as section 9.15: a wrong answer that scores well is
# indistinguishable from a working one.
#
# Filed `general` + `candidate`, which is the whole decision and is what makes
# a routing change unnecessary:
#   * `general` is in scope for EVERY service, so these are reachable without
#     aliasing candidate_new_hiring onto new_hiring.
#   * an alias was measured and rejected. Pointed at `new_hiring`, "what is the
#     process" returns "What is the process for HIRING a new helper" (0.455)
#     and the documents question returns "What documents do I need to provide
#     to HIRE a helper?" (0.584) - both contact_type='all', both written to the
#     employer, and both would have told a job seeker to produce her NRIC and
#     her income tax assessment. Confidently addressed to the wrong person is
#     worse than a holding line, and it is the defect the transfer checklist
#     produced on 2026-09-10 before contact_type was used properly.
#   * `candidate` means an employer never sees them, so none of this can
#     displace an employer's own row - the collision that had to be measured
#     and reworded when the transfer checklist went into `general`.
#
# REWRITTEN, NOT COPIED. Every fact here is already in the knowledge base on
# the employer's side - the IPA, the fit-to-fly medical, the Settling-In
# Programme, the documents collected through the overseas partner - and is
# re-expressed from hers. Nothing new is asserted. What is deliberately NOT
# here: what she pays. There is no helper-side fee policy anywhere in the
# knowledge base, and a placement fee is the single figure a job seeker is most
# likely to act on, so it is left for Ming Hwee (see CLAUDE.md section 9)
# rather than reasoned out of the employer's price list.
ROWS += [
    {
        "service_type": "general",
        "contact_type": "candidate",
        "nationality": "all",
        "section_heading": "Helper - what happens after she registers",
        "question": "What happens after I register with Ming Hwee for a job?",
        "answer": (
            "There are six steps. First we take your details - your experience, the "
            "work you can take on, the languages you speak, when you are free to "
            "start and what you are looking for. Second we look for employers whose "
            "household matches what you can do, and send them your profile. Third, if "
            "an employer is interested, we arrange an interview - usually a video "
            "call on WhatsApp if you are still in your home country. Fourth, if you "
            "and the employer agree, you sign the job offer and your employment "
            "contract, and we collect your documents through our partner in your "
            "country. Fifth we apply to MOM for your Work Permit, and once the "
            "In-Principle Approval comes back you sign it and your embassy paperwork "
            "is done. Sixth we arrange your travel, and when you land we meet you and "
            "take you through your arrival formalities. We will tell you where you "
            "are at each step - you do not have to chase us."
        ),
    },
    {
        "service_type": "general",
        "contact_type": "candidate",
        "nationality": "all",
        "section_heading": "Helper - documents she provides",
        "question": "What documents do I need to give Ming Hwee to apply for a job?",
        "answer": (
            "A copy of your passport, your medical report and your school "
            "certificate. If you have worked in Singapore before, we also need your "
            "employment history. We collect these through our partner in your "
            "country, so you hand them over there rather than sending them yourself. "
            "Your medical fitness has to be confirmed before your Work Permit "
            "application can go to MOM, so the medical is the one that decides when "
            "everything else can start. Keep your own copies of everything you sign."
        ),
    },
    {
        "service_type": "general",
        "contact_type": "candidate",
        "nationality": "all",
        "section_heading": "Helper - the interview",
        "question": "What happens at the interview with the employer?",
        "answer": (
            "It is usually a video call on WhatsApp, and we arrange it and sit with "
            "it. The employer will ask about the work you have actually done - "
            "children, elderly care, cooking - the languages you are comfortable in, "
            "why you left your last job, and what you are hoping for. Answer "
            "honestly, including about anything you would rather not do. Saying so "
            "now is far better than arriving in a home that does not suit you. You "
            "are not obliged to accept a job you are interviewed for."
        ),
    },
    {
        "service_type": "general",
        "contact_type": "candidate",
        "nationality": "all",
        "section_heading": "Helper - after an employer confirms her",
        "question": "What happens after an employer chooses me?",
        "answer": (
            "You sign the job offer and your employment contract, and we apply to "
            "MOM for your Work Permit. MOM issues an In-Principle Approval, which "
            "you and the employer both sign - that is also what lets your embassy "
            "paperwork go ahead. What happens at the embassy depends on your "
            "country: if you are Filipino your contract is submitted to your embassy "
            "and you attend an accredited clinic for a fit-to-fly medical; if you "
            "are Indonesian a job order goes through your embassy's portal and the "
            "contract is signed once it is approved; if you are from Myanmar our "
            "partner there handles it with you. After that your travel is booked."
        ),
    },
    {
        "service_type": "general",
        "contact_type": "candidate",
        "nationality": "all",
        "section_heading": "Helper - arrival in Singapore",
        "question": "What happens when I arrive in Singapore?",
        "answer": (
            "Someone meets you at the airport - you are not left to find your own "
            "way. We take you through your arrival formalities: your medical "
            "examination, your fingerprinting for your Work Permit, and the "
            "Settling-In Programme, which is a one-day course every helper new to "
            "Singapore attends. It covers life here, your rights and "
            "responsibilities, safety and how to look after yourself while you are "
            "away from home. Your employer pays for it. Then we bring you to your "
            "employer's home and go through a handover with you both together, so "
            "everyone starts with the same understanding of the job."
        ),
    },
    {
        "service_type": "general",
        "contact_type": "candidate",
        "nationality": "all",
        "section_heading": "Helper - how long it takes",
        "question": "How long will it take before I can start work in Singapore?",
        "answer": (
            "Two parts, and only one of them has a timeline. How long it takes to be "
            "matched depends on which employers are looking when you register and "
            "what they need, so nobody can promise you a date for that. Once an "
            "employer has confirmed you, the paperwork usually takes about 4 to 6 "
            "weeks - the Work Permit application, the In-Principle Approval, your "
            "embassy stage and your travel. If you are already in Singapore on a "
            "valid Work Permit it is shorter, because there is no embassy stage and "
            "no flight. We will tell you where your application is rather than "
            "leaving you waiting."
        ),
    },
]


# ---------------------------------------------------------------------------
# What a helper pays US: nothing.
#
# This was an open item in CLAUDE.md section 9 ("What a HELPER pays us, if
# anything") and the agency closed it on 2026-09-10, in these words: "if the
# candidate is asking, 'Are there any fees?' so bot have to tell them that
# there is no fees, the candidate does not have to pay any fees for this."
#
# It is the single figure a job seeker will act on, and until now there was
# nothing: measured 2026-09-10, "do i have to pay any fee" as a candidate
# retrieved the EMPLOYER's direct-hire cost comparison at 0.488, and after
# _retrieval_audience shut the employer shelf she got a handover instead.
#
# WORDED AROUND THE ROW THAT ALREADY EXISTS, which is the whole care needed
# here. "27.1a Your Placement Loan (Very Important - Read This)" is
# contact_type='candidate' and tells her: "Many helpers pay an agency in their
# home country to get the job. Often you do not pay cash - instead, money is
# taken from your salary for the first months", and it lists "Ming Hwee?"
# among the possible creditors. A flat "you pay nothing, there are no fees at
# all" would flatly contradict a row she can also retrieve, and the knowledge
# base contradicting itself in front of the same person is section 9.14 all
# over again. So this row says exactly what the agency said and no more - she
# pays MING HWEE nothing to register and nothing to be placed - and sends any
# question about a loan or a deduction to a consultant rather than answering
# it. That is also what the loan row itself instructs ("the bot answers loan
# questions by routing to a human"), so the two agree.
#
# No figure appears here, deliberately: there is none to state, and a number
# reached for in a reply about a helper's money belongs to the employer's price
# list. CANDIDATE_BRIEFING_NOTE forbids quoting her one at all.
ROWS += [
    {
        "service_type": "general",
        "contact_type": "candidate",
        "nationality": "all",
        "section_heading": "Helper - what she pays Ming Hwee",
        "question": "Do I have to pay any fee to Ming Hwee to get a job?",
        "answer": (
            "No. Ming Hwee does not charge you a fee to register with us, to be "
            "put forward to employers, to be interviewed, or to be placed. You "
            "do not pay us anything to apply for a job through us, and you "
            "should never be asked to. Our fees are paid by the employer, not "
            "by you. If anyone asks you for money on our behalf, tell us. "
            "Anything you may have arranged separately with an agency in your "
            "own country is a different matter and not something we can answer "
            "for - if you have a question about a loan or about money being "
            "taken from your salary, tell us and our agent will go through "
            "it with you properly."
        ),
    },
    # Live 2026-10-12, conversation 4443: "i am helper i want to know my
    # rights" was handed to a live agent. The rights are all in the knowledge
    # base, one per row (27.1 salary, 27.2 rest day, 27.3 passport, 27.4 food,
    # 27.5 room, 27.6 phone, 27.9 transfer, 27.10, Section E), and NO row
    # answers the question as a whole: "what are my rights" scored 0.396 on
    # its best row, under the floor. This row restates their facts and adds
    # none - each line below is in one of those rows. All TEN rights of
    # Module 27 (agency, 2026-10-12: "cover all 10 rights"); the first version
    # had seven and left out the loan, harassment and safety. Kept under
    # rag_max_chunk_chars (1200), or format_context cuts the last ones off.
    {
        "service_type": "general",
        "contact_type": "candidate",
        "nationality": "all",
        "section_heading": "Helper - your rights in Singapore",
        "question": "What are my rights as a domestic helper in Singapore?",
        "answer": _HELPER_RIGHTS_ANSWER,
    },
]


# ---------------------------------------------------------------------------
# Where the office is, when it is open, and how to get there.
#
# The agency asked for this on 2026-09-16 after a client asked three times and
# was handed to a live agent each time. The transcript is worth keeping, because
# only one of the three failures was a missing row:
#
#   "can i have the office location ? for tampines"
#     -> "Our Tampines branch is at [address not available in my records]."
#   "Can you please provide the address of the Tampines branch?"
#   "i would like to visit the outlets"
#     -> "Our branches are in Jurong (HQ), Tampines and Woodlands, but I'll
#         confirm the exact outlet addresses with the team."
#
# THE CLIENT WAS ASKING ABOUT A BRANCH THAT DOES NOT EXIST, and the bot put it
# there. "Ming Hwee operates three branches - Jurong (HQ), Tampines, and
# Woodlands" was hardcoded in the IDENTITY block of the system prompt, and
# AGENCY_INFO_INSTRUCTION tells the model that is "our own information and you
# may state it plainly". So it did, unprompted, in the message before the one
# quoted above - and then could not produce an address for a place we do not
# have, which is what the placeholder is. Checked against three independent
# sources rather than reasoned about: the platform's own `branches` table holds
# ONE row, "CHINA TOWN" (code CT); the Client Service Agreement names one
# Registered Business Address; and the agency's own brief names one outlet.
# Jurong, Tampines and Woodlands appear in no table and no knowledge-base row -
# only in that prompt line, which is corrected in the same commit.
#
# The address itself was ALREADY retrievable and that is the part a content-only
# fix would have missed. Measured through the real path before this load, as
# agency_info: "what is your office address" 0.466, "where is your office"
# 0.450, "can i have the office location" 0.523 - all ABOVE the floor, all
# returning the Client Service Agreement's "EMPLOYMENT AGENCY'S DETAILS" chunk,
# which contains the address in full. The bot had it and did not use it, because
# it had been asked for TAMPINES and correctly would not answer a question about
# one office with the address of another.
#
# What was genuinely missing is the hours, the MRT and the directions - and they
# failed the dangerous way rather than the honest one. "is it near an mrt
# station" scored 0.503 and "what are your opening hours" 0.423, both above the
# floor, both topped by "6. Special Provisions" of the service agreement: a
# legal clause, confidently retrieved, answering neither question. That is the
# 2026-09-08 replacement defect exactly (clause 3.1 was top for seven questions,
# five of them above the floor, so the widening retry never fired).
#
# Filed as `general` so every service can reach them: the match function passes
# service_type in (filter, 'general'), and the client who asks where to come is
# usually mid-enquiry about something else - in the transcript above, a hiring
# topic was already parked with an agent.
ROWS += [
    {
        "service_type": "general",
        "contact_type": "all",
        "nationality": "all",
        "section_heading": "Office - address",
        "question": (
            "Where are you located? Where are you? Where is your office, "
            "what is your address, and where is your outlet?"
        ),
        "answer": (
            "Our office is at 101 Upper Cross Street, #03-54, People's Park "
            "Centre, Singapore 058357 - our Chinatown outlet, on the third "
            "floor."
        ),
    },
    {
        "service_type": "general",
        "contact_type": "all",
        "nationality": "all",
        "section_heading": "Office - opening hours",
        "question": "What are your opening hours and what time do you open and close?",
        "answer": (
            "We are open Monday to Friday from 9:30am to 6:30pm, and on "
            "Saturday from 10:30am to 5:00pm. We are closed on Sundays and on "
            "public holidays. You are welcome to come during those hours."
        ),
    },
    # Asked separately because it is asked separately, and because a weekend
    # question is the one a client acts on by turning up to a locked door.
    {
        "service_type": "general",
        "contact_type": "all",
        "nationality": "all",
        "section_heading": "Office - weekends and public holidays",
        "question": "Are you open on Sunday, at the weekend, or on a public holiday?",
        "answer": (
            "We are closed on Sundays and on public holidays. We are open on "
            "Saturday from 10:30am to 5:00pm, and Monday to Friday from 9:30am "
            "to 6:30pm."
        ),
    },
    # The MRT and the directions are two rows rather than one because they were
    # measured as two. With a single combined row, "how can i get there" scored
    # 0.425 and "can you give me directions" 0.353 - the first on a legal clause
    # of the service agreement, the second under the floor - while "which mrt
    # station is nearby" was answered correctly at 0.522. The question text is
    # the anchor, and neither phrasing has a word in common with "Which MRT
    # station is nearest".
    {
        "service_type": "general",
        "contact_type": "all",
        "nationality": "all",
        "section_heading": "Office - nearest MRT",
        "question": "Which MRT station is nearest, and is your office near an MRT station?",
        "answer": (
            "Yes, we are right by Chinatown MRT station. Come out at Exit D and "
            "you will find us in People's Park Centre, 101 Upper Cross Street, "
            "#03-54, Singapore 058357."
        ),
    },
    {
        "service_type": "general",
        "contact_type": "all",
        "nationality": "all",
        "section_heading": "Office - how to get here",
        "question": (
            "How can I get there? How do I reach your office, and can you "
            "give me directions?"
        ),
        "answer": (
            "Take the MRT to Chinatown station and come out at Exit D. We are "
            "in People's Park Centre, right there - 101 Upper Cross Street, "
            "#03-54, Singapore 058357, on the third floor."
        ),
    },
    {
        "service_type": "general",
        "contact_type": "all",
        "nationality": "all",
        "section_heading": "Office - visiting us",
        "question": (
            "I would like to visit the outlet. Can I come to your office in "
            "person, and when can I visit?"
        ),
        "answer": (
            "Yes, you are welcome to come and see us at 101 Upper Cross Street, "
            "#03-54, People's Park Centre, Singapore 058357, by Chinatown MRT "
            "Exit D. We are open Monday to Friday from 9:30am to 6:30pm and "
            "Saturday from 10:30am to 5:00pm, and closed on Sundays and public "
            "holidays."
        ),
    },
]


# The agency's Filipino salary figures, 2026-09-17: "Fresh Filipino helper:
# minimum basic salary of SGD 650/month. Filipino helper with prior experience:
# basic salary starts from SGD 670/month, with the final salary depending on
# the helper's years of experience and profile."
#
# Filed `general` so it is reachable from inside new_hiring and direct_hiring
# as well as from a bare salary question - a client asking what to budget is
# usually mid-enquiry, not asking an abstract question. `employer`, because
# this is what an employer PAYS; what a helper can expect to EARN is still the
# open item in section 9 and this row is not an answer to it.
#
# The experienced figure is deliberately written as a floor that moves and not
# as a price. The agency was explicit that it "varies based on experience", and
# a bot that answers "S$670" to "what will an experienced Filipino helper cost"
# has quoted a fixed number for something the consultant negotiates.
ROWS += [
    {
        "service_type": "general",
        "contact_type": "employer",
        "nationality": "PH",
        "section_heading": "Employer - Filipino helper salary",
        "question": (
            "What is the minimum salary for a Filipino helper, and how much "
            "should I budget to pay a helper from the Philippines?"
        ),
        "answer": (
            "A fresh Filipino helper - one being placed for the first time - "
            "has a minimum basic salary of S$650 a month. A Filipino helper "
            "who already has experience starts from S$670 a month, and where "
            "she sits above that depends on her years of experience and her "
            "profile, so it is agreed against the individual helper rather "
            "than fixed in advance. For a Filipino helper, budget from S$650 "
            "upwards rather than below it."
        ),
    },
]

# --- The agency's consolidated fee schedule, 2026-09-22 ---------------------
#
# Their instruction: "the chatbot can accurately answer questions about agency/
# package fees, replacement terms, documentation fees, third-party/processing
# fees, optional/conditional fees, timelines" - per SERVICE and per
# NATIONALITY, and "never answer a user's fee question using information from
# another service simply because the nationality or fee category is similar."
#
# THREE rows per service+nationality rather than one, and that is the shape
# their own rule 9 asks for: "if the user asks only for the agency/package fee,
# answer only that fee first - do not unnecessarily provide the entire fee
# breakdown unless relevant." One row carrying all six categories cannot be
# retrieved by a third of it, and clamp_reply gives a fee answer two sentences,
# so a six-category row arrives as whichever two the model picks.
#
# The NATIONALITY is in the question AND in the first clause of every answer.
# _nationality() filters retrieval only on a nationality already COLLECTED, and
# a fee question is usually the first message of the conversation - so on the
# turn that matters most all three nationalities are in the retrieved set and
# the only thing that separates them is how each row reads. That is the same
# thing that separates PH from ID on home leave today.
#
# contact_type='employer' on all of them. These are the employer's fees; a
# helper pays Ming Hwee nothing (2026-09-10), and `transfer` is the CANDIDATE's
# own service key - so an employer-labelled row under it is reachable by an
# employer (whose service_type is transfer_employer, aliased onto `transfer`
# for the filter) and invisible to her, which is exactly right.
_FEE_ROWS: list[dict[str, Any]] = []

# (service_type, nationality, label, agency fee, replacement fee, extra note)
_PACKAGES = [
    ("transfer", "PH", "transfer helper from the Philippines", "$1,688", "$288", ""),
    ("transfer", "ID", "transfer helper from Indonesia", "$1,588", "$288", ""),
    ("transfer", "MM", "transfer helper from Myanmar", "$1,288", "$288", ""),
    ("new_hiring", "PH", "new hire from the Philippines", "$1,428", "$288", ""),
    ("new_hiring", "ID", "new hire from Indonesia", "$1,188", "$288",
     " This documentation fee is subject to change."),
    ("new_hiring", "MM", "new hire from Myanmar", "$1,168", "$288",
     " This documentation fee is subject to change."),
]

_SERVICE_WORD = {"transfer": "transfer helper", "new_hiring": "new hire"}

# The recruitment-fee terms the agency states for the Philippines (both
# services) and nothing else. Written where they gave them and not generalised:
# inferring another nationality's payment terms from these is the mistake
# section 9 records for Myanmar twice.
_PH_RECRUITMENT_NOTE = (
    " The recruitment fee is borne by the employer, is not deductible from the "
    "helper's salary, and is not refundable."
)

for _svc, _nat, _label, _fee, _repl, _repl_note in _PACKAGES:
    _notes = _PH_RECRUITMENT_NOTE if _nat == "PH" else ""
    _FEE_ROWS.append({
        "service_type": _svc,
        "nationality": _nat,
        "contact_type": "employer",
        "section_heading": f"Employer - fees for a {_label}",
        "question": f"How much does a {_label} cost?",
        "answer": (
            f"The agency fee for a {_label} is {_fee}. That is the agency fee "
            f"on its own - insurance and the third-party processing fees are "
            f"charged separately and are not included in it." + _notes
        ),
    })
    _FEE_ROWS.append({
        "service_type": _svc,
        "nationality": _nat,
        "contact_type": "employer",
        "section_heading": f"Employer - replacement for a {_label}",
        "question": f"What is the replacement fee for a {_label}?",
        "answer": (
            f"For a {_label}, the package includes 2 replacements within 6 "
            f"months, and the replacement and documentation fee is {_repl}."
            + _repl_note +
            " The replacement does not include the insurance or the "
            "third-party processing fees, which are charged again on the "
            "replacement helper."
        ),
    })

ROWS += _FEE_ROWS

# The third-party and optional fees, written out per service+nationality
# because they genuinely differ - an Indonesian new hire pays $120 for embassy
# contract processing where a Filipino one pays $200 for embassy documentation
# and another $480 to the Philippine side, and a transfer pays neither.
ROWS += [
    {
        "service_type": "transfer",
        "nationality": "PH",
        "contact_type": "employer",
        "section_heading": "Employer - third-party fees for a Filipino transfer helper",
        "question": (
            "What third-party and processing fees apply to a transfer helper "
            "from the Philippines?"
        ),
        "answer": (
            "On top of the agency fee for a Filipino transfer helper there is "
            "insurance at $590, MOM processing at $70 and lodging at $120. "
            "Two further charges apply only in particular cases: a bond waiver "
            "of indemnity is $55 if you want it, and there is an additional "
            "$60 for an ex-boarded helper."
        ),
    },
    {
        "service_type": "transfer",
        "nationality": "ID",
        "contact_type": "employer",
        "section_heading": "Employer - third-party fees for a Indonesian transfer helper",
        "question": (
            "What third-party and processing fees apply to a transfer helper "
            "from Indonesia?"
        ),
        "answer": (
            "On top of the agency fee for an Indonesian transfer helper there "
            "is insurance at $590, which includes the waiver of co-payment on "
            "hospital expenses, MOM processing at $70 and lodging at $120. Two "
            "further charges apply only in particular cases: a bond waiver of "
            "indemnity is $55 if you want it, and there is an additional $60 "
            "for an ex-abroad or Christian helper."
        ),
    },
    {
        "service_type": "transfer",
        "nationality": "MM",
        "contact_type": "employer",
        "section_heading": "Employer - third-party fees for a Myanmar transfer helper",
        "question": (
            "What third-party and processing fees apply to a transfer helper "
            "from Myanmar?"
        ),
        "answer": (
            "On top of the agency fee for a Myanmar transfer helper there is "
            "insurance at $590, MOM processing at $70 and lodging at $120. Two "
            "further charges apply only in particular cases: a bond waiver of "
            "indemnity is $55 if you want it, and there is an additional $60 "
            "for an ex-abroad or Christian helper."
        ),
    },
    {
        "service_type": "new_hiring",
        "nationality": "PH",
        "contact_type": "employer",
        "section_heading": "Employer - third-party fees for a Filipino new hire",
        "question": (
            "What third-party and processing fees apply to a new hire from "
            "the Philippines?"
        ),
        "answer": (
            "On top of the agency fee for a Filipino new hire there is "
            "insurance at $590, MOM processing at $70, the medical, MOM "
            "thumbprint, transport and lodging at $350, the Settling-In "
            "Programme course at $77, embassy documentation processing at "
            "$200, the Philippine insurance, POEA and processing fees at $480, "
            "and the air ticket at $250. The Philippine recruitment fee is one "
            "month of the helper's salary, so it follows whatever salary you "
            "agree with her. A bond waiver of indemnity is $55 if you want it, "
            "and there is an additional $60 for an ex-boarded helper."
        ),
    },
    {
        "service_type": "new_hiring",
        "nationality": "ID",
        "contact_type": "employer",
        "section_heading": "Employer - third-party fees for a Indonesian new hire",
        "question": (
            "What third-party and processing fees apply to a new hire from "
            "Indonesia?"
        ),
        "answer": (
            "On top of the agency fee for an Indonesian new hire there is "
            "insurance at $590, MOM processing at $70, the medical, MOM "
            "thumbprint, transport and lodging at $350, the Settling-In "
            "Programme course at $77, embassy contract processing at $120, and "
            "the Indonesia agency processing and air ticket at $440. These "
            "third-party processing fees are payable upfront. A bond waiver of "
            "indemnity is $55 if you want it, and there is an additional $60 "
            "for an ex-abroad or Christian helper."
        ),
    },
    {
        "service_type": "new_hiring",
        "nationality": "MM",
        "contact_type": "employer",
        "section_heading": "Employer - third-party fees for a Myanmar new hire",
        "question": (
            "What third-party and processing fees apply to a new hire from "
            "Myanmar?"
        ),
        "answer": (
            "On top of the agency fee for a Myanmar new hire there is "
            "insurance at $590, MOM processing at $70, the medical, MOM "
            "thumbprint, transport and lodging at $350, and the Myanmar agency "
            "processing and air ticket at $440. The Settling-In Programme "
            "training is $77 where it applies. A bond waiver of indemnity is "
            "$55 if you want it, and there is an additional $60 for an "
            "ex-abroad or Christian helper for all Nursing Aid certificate. "
            "The placement fee is payable upfront by the employer."
        ),
    },
]

# --- 2026-09-29: three answers the agency gave while testing ----------------
#
# Each of these was a question the bot either answered wrongly or handed to a
# person, and each is a figure or a step only the agency can give.
ROWS += [
    {
        # "Bots error min income is $2500 per month" - the agency, 2026-09-28,
        # on "The income benchmark is approximately S$2,000 per month". MOM does
        # not publish a fixed figure, which is why the imported guides carried
        # the commonly quoted S$2,000; the agency works to S$2,500, and theirs is
        # the figure a client is told. The imported rows are corrected to it in
        # TEXT_REPLACEMENTS below, so the two cannot be quoted side by side.
        "service_type": "general",
        "contact_type": "employer",
        "nationality": "all",
        "section_heading": "Employer - minimum income to hire a helper",
        "question": "What is the minimum income needed to hire a helper?",
        "answer": (
            "The minimum income we work to is S$2,500 a month for a Singapore "
            "Citizen or PR employer. MOM does not publish a fixed figure and looks "
            "at whether you can meet her salary, the levy, insurance and her living "
            "costs. If your own income is below that, a family member living with "
            "you may be able to combine their income with yours, and our agent can "
            "go through that with you."
        ),
    },
    {
        # "Bots error, PR levy $300. No $60 levy for concession." - the agency,
        # 2026-09-28, on "The normal levy is $300 per month for the first
        # helper, or $60 per month if your household qualifies for the
        # concessionary rate", said to a PR. Every levy row states the two
        # rates side by side and none says who the concession is NOT for, so
        # the model offered it to a PR. This row says so, in the agency's terms.
        "service_type": "fee_enquiry",
        "contact_type": "employer",
        "nationality": "all",
        "section_heading": "Employer - the levy for a PR employer",
        "question": (
            "How much is the levy for a PR employer, and does the $60 "
            "concessionary rate apply?"
        ),
        "answer": (
            "A Singapore Permanent Resident can hire a helper. The levy for a PR "
            "employer is $300 a month, and the $60 concessionary rate does not "
            "apply to a PR employer."
        ),
    },
    {
        # Live 2026-09-29: "my helper has just told me that she is pregnant" was
        # answered correctly from "What if my helper becomes pregnant?" - and the
        # very next message, "how do i inform MOM", got "I'll check with the team
        # and come back to you shortly". That row says Ming Hwee guides the
        # employer through the MOM reporting; nothing said so in answer to HOW,
        # so the model found no answer and gave up. The agency: "bot easily gives
        # up ... needs to be educated and has knowledge for situations like
        # these on the steps to proceed". Nothing here goes beyond that row.
        "service_type": "general",
        "contact_type": "employer",
        "nationality": "all",
        "section_heading": "Employer - informing MOM that the helper is pregnant",
        "question": "How do I inform MOM that my helper is pregnant?",
        "answer": (
            "You do not have to work out the MOM report on your own - Ming Hwee "
            "guides you through it, together with ending her employment, her "
            "repatriation and a replacement helper if you want one. Let us have her "
            "name and our agent will take you through each step."
        ),
    },
]


# Direct hire, 2026-10-07. Conversation 26 asked "I will like to find out more
# about direct hire process and costs", and the agency listed what the answer
# lacked: "Typical timeline. Eligibility and employer requirements. Government
# and third-party costs (levy, bond, insurance, medical), kept separate from the
# agency fee. Contract terms, replacement or refund policy, and what happens if
# the helper doesn't pass the medical." The timelines were already here; the
# other four were not, under direct_hiring. Every fact below is already in the
# knowledge base somewhere - the levy and PR rule (2026-09-28), the bond and
# insurance row above, the income and eligibility rows, the 6ME row, and the
# direct-hire Service Agreement named in the documents row - and is filed here so
# a direct-hire search reaches it. NO new policy is stated: the replacement and
# refund terms for a direct hire are not in our records, so that row says where
# they are written and who goes through them, and nothing about what they are.
ROWS += [
    {
        "service_type": "direct_hiring",
        "contact_type": "employer",
        "nationality": "all",
        "section_heading": "Employer - direct hire government and third-party costs",
        "question": "What government and third-party costs apply to a direct hire?",
        "answer": (
            "These are paid to the government or to third parties, separately "
            "from our own fee for processing the direct hire. The monthly levy "
            "to MOM is $300, or $60 if your household qualifies for the "
            "concessionary rate - the concession does not apply to a PR "
            "employer. MOM requires a $5,000 security bond for a helper who is "
            "not Malaysian, which we arrange as an insured bond so you are not "
            "putting the money up yourself. She also needs medical insurance and "
            "personal accident insurance at MOM's minimum coverage, and a "
            "medical examination - before her work permit application is filed "
            "and every six months after that, usually about S$50 to S$80 each "
            "time at a GP clinic. Our agent will confirm the insurance cover and "
            "our fee for your case."
        ),
    },
    {
        "service_type": "direct_hiring",
        "contact_type": "employer",
        "nationality": "all",
        "section_heading": "Employer - who can hire a helper by direct hire",
        "question": "Who is eligible to hire a helper through a direct hire?",
        "answer": (
            "The same MOM employer requirements apply as for any hire. You must "
            "be 21 or above, a Singapore Citizen, a PR or the holder of a valid "
            "work pass, and not an undischarged bankrupt, and you must be able to "
            "support her - the minimum income we work to is S$2,500 a month for a "
            "Citizen or PR employer. If you are employing a helper for the first "
            "time you also complete MOM's Employers' Orientation Programme before "
            "the application is filed. Our agent checks your eligibility with you "
            "before anything is submitted."
        ),
    },
    {
        "service_type": "direct_hiring",
        "contact_type": "employer",
        "nationality": "all",
        "section_heading": "Employer - direct hire if she does not pass the medical",
        "question": "What happens if the helper does not pass her medical for a direct hire?",
        "answer": (
            "Her medical fitness is confirmed before we file her work permit "
            "application, so if she is found unfit at that check the application "
            "does not go ahead for her. Once she is working for you, she has a "
            "medical examination every six months, and if she fails it MOM "
            "revokes her work permit. Our agent will go through what happens next "
            "with you, including any fees, under your Service Agreement."
        ),
    },
    {
        "service_type": "direct_hiring",
        "contact_type": "employer",
        "nationality": "all",
        "section_heading": "Employer - direct hire contract, replacement and refund terms",
        "question": "What are the contract terms, and is there a replacement or refund for a direct hire?",
        "answer": (
            "The contract terms, and the replacement and refund terms that apply "
            "to a direct hire, are set out in the Service Agreement and the "
            "Service and Fee Schedule at the direct-hire rate. Our agent will take "
            "you through them before you sign anything, so you know exactly where "
            "you stand. We also go through her employment contract with you to "
            "make sure it covers everything MOM requires - salary, rest days, "
            "duties and termination terms."
        ),
    },
]

UPDATES: list[dict[str, Any]] = [
    {
        # Loaded 2026-10-12 with seven rights; the agency asked for all ten.
        "where": {"question": "What are my rights as a domestic helper in Singapore?",
                  "service_type": "general"},
        "reason": "the agency asked for all ten rights of Module 27, not seven",
        "set": {"answer": _HELPER_RIGHTS_ANSWER},
    },
    {
        # "Last part info bots can void this info, as Er looking for Transfer
        # helper" / "okay, can exclude the 4th point" - the agency, 2026-09-28,
        # on the closing briefing of a take-on transfer, which listed "Her
        # current employer's written release or agreement to the transfer" as
        # something the NEW employer must provide. That release passes between
        # the current employer and us; the releasing half of this row still
        # asks for it from the person who gives it.
        "where": {"question": "What documents do I need to provide for a transfer?",
                  "service_type": "general"},
        "reason": "the agency asked for the current employer's release to be "
                  "left off the taking-on employer's document list",
        "set": {"answer": _TRANSFER_DOCS_FROM_EMPLOYER},
    },
    {
        "where": {"question": "How long does a direct hire take?",
                  "service_type": "direct_hiring"},
        # Written on 2026-09-07, when the agency had given no direct-hire
        # timeline and inventing one would have been binned by
        # ungrounded_figures. It said outright "there is no fixed timeline".
        # The agency supplied it on 2026-09-08 - 2 to 3 weeks for a helper
        # already here, 4 to 6 for one overseas - so the old row contradicted
        # the two new ones and denied an answer we hold.
        "reason": "the agency supplied the direct-hire timeline on 2026-09-08",
        "set": {
            "answer": (
                "It depends on where she is. If she is already in Singapore on a valid "
                "work permit, usually about 1 to 2 weeks - she transfers across without "
                "an embassy step and without travelling. If she is coming from "
                "overseas it is counted after MOM approval: approximately 5 to 6 weeks "
                "for a Filipino helper, approximately 4 weeks for an Indonesian helper "
                "and approximately 2 to 4 weeks for a Myanmar helper, because her papers "
                "go through her own country's embassy and she then has to travel. Both "
                "are estimates, and they move with document turnaround, embassy "
                "appointments and MOM's own processing."
            ),
        },
    },
]

# The agency's own statement of the difference, 2026-09-08: "No candidate
# sourcing, matching or interviews. Everything else - MOM submission, bond,
# insurance, medical, embassy (overseas only), SIP, handover - mirrors New
# Hiring."
#
# Those shared steps were all filed under `new_hiring`, and the match function
# filters `service_type in (filter, 'general')` - so from inside a direct-hire
# conversation they were INVISIBLE. Measured before this change, with the
# filter set to direct_hiring: "what is an IPA" 0.474, "do I need to attend a
# course" 0.499, "what happens at the embassy after the IPA" 0.551, "what
# happens when she arrives" 0.702. Every one of them clears the 0.40 floor, so
# `_answerable()` read True and the widening retry in rag_retriever - which
# only fires BELOW the floor - never ran. The bot would have answered
# confidently from whichever direct_hiring row happened to score best: the top
# match for "what happens when she arrives" was "How long does a direct hire
# take?".
#
# Filed as 'general' rather than duplicated under direct_hiring. Duplication is
# how two copies drift apart (see CLAUDE.md section 9.8), and these are MOM
# steps that will change for both services at once when they change at all.
# 'general' is an established bucket, 95 rows before this.
#
# Deliberately NOT moved, because they are exactly what direct hire does not
# have: "How do you match me with a helper?", "Can I interview the helper
# before I decide?", "What are the stages of hiring a helper from start to
# finish?", "What is the process for hiring a new helper?", and "What do I need
# to do myself when hiring a helper?" - the last because its wording turns on
# choosing from a shortlist we sent.
_SHARED_WITH_DIRECT_HIRE = [
    "What is an IPA?",
    "Do I need to attend a course before hiring a helper?",
    "What happens at the embassy stage after the IPA is issued?",
    "What happens after the IPA for a Filipino helper?",
    "What happens after the IPA for an Indonesian helper?",
    "What happens after the IPA for a Myanmar helper?",
    "What happens before my helper flies to Singapore?",
    "What happens when my helper arrives in Singapore?",
]

UPDATES += [
    {
        "where": {"question": q, "service_type": "new_hiring"},
        "reason": "direct hire mirrors new hiring after sourcing (agency, 2026-09-08)",
        "set": {"service_type": "general"},
    }
    for q in _SHARED_WITH_DIRECT_HIRE
]



# The Settling-In Programme row already existed under new_hiring, better
# written than the one added here on 2026-09-08 and without a deadline we
# cannot verify. The duplicate was deleted; this shares the survivor.
UPDATES.append(
    {
        "where": {"question": "What is the Settling-In Programme?",
                  "service_type": "new_hiring"},
        "reason": "SIP is one of the steps direct hire shares with new hiring",
        "set": {"service_type": "general"},
    }
)

# The agency's flow states a SEVEN-DAY Settling-In Programme window. MOM's own
# requirement for a first-time helper is tighter, and a missed SIP registration
# is a penalty on the employer - so this is a regulatory deadline stated as
# fact to the person who would be penalised, on a figure nobody here has
# confirmed. Removed rather than corrected: we register her either way, so
# "within the window MOM allows" is true whatever the number turns out to be
# and costs the client nothing. Put the figure back once Ming Hwee confirms it.
UPDATES += [
    {
        "where": {"question": "What happens after approval if the helper is overseas?",
                  "service_type": "direct_hiring"},
        "reason": "the seven-day SIP window is unconfirmed and the penalty falls on the employer",
        "set": {"answer": (
            "Her papers go through her own country's embassy, and what that involves "
            "depends on her nationality - the Philippines, Indonesia and Myanmar each "
            "run it differently. Once that is done we coordinate her travel and her "
            "arrival and her work permit is issued. We then register her for the "
            "Settling-In Programme within the window MOM allows and arrange her "
            "transport to the training centre, so it is not something you have to "
            "organise."
        )},
    },
    {
        "where": {"question": "What happens after approval if the helper is already in Singapore?",
                  "service_type": "direct_hiring"},
        "reason": "the seven-day SIP window is unconfirmed and the penalty falls on the employer",
        "set": {"answer": (
            "There is no embassy step and no travel to arrange. Her work permit is "
            "issued directly, and we register her for the Settling-In Programme "
            "within the window MOM allows if she has not already completed it. We "
            "then go through the handover with you, which is why this route is "
            "noticeably shorter than bringing someone in from overseas."
        )},
    },
]


# --- 2026-09-08: the passport-renewal checklist supersedes the 2026-09-07 rows
#
# The agency sent a per-nationality document checklist that CONTRADICTS what
# was loaded on 2026-09-07 from their process-flow document. Two real
# differences, both with consequences at an embassy counter:
#
#   * The Philippines needs the helper's ORIGINAL passport. The old rows said
#     "a copy of her passport" for every nationality. Turning up with a copy
#     when the original is required wastes the appointment, and a Filipino
#     appointment is roughly 2 months out.
#
#   * The old rows made the Undertaking of Employer Form exclusive to helpers
#     WITHOUT an embassy contract - i.e. Myanmar. The new checklist lists an
#     Undertaking Form among the PHILIPPINES embassy documents, alongside
#     Annex A and the OFW Information Sheet, which the old rows never mentioned
#     at all.
#
# The newer document is the explicit per-nationality checklist, so it is taken
# as authoritative for PH and ID. Myanmar is NOT covered by it, so the Myanmar
# rows are left exactly as they were - but the rows that claimed those forms
# belong ONLY to the no-contract route are corrected, because that claim is now
# contradicted for the Philippines.
#
# Flagged for Ming Hwee rather than resolved here: whether the Myanmar
# three-form route still stands as the 2026-09-07 document described it.
UPDATES += [
    {
        "where": {"question": "What documents are needed to renew my helper's passport?",
                  "service_type": "passport_renewal"},
        "reason": "the per-nationality checklist supersedes the embassy-contract framing",
        "set": {"answer": (
            "It depends on her nationality. For a Filipino helper we need a copy of "
            "your NRIC, a copy of her work permit and her ORIGINAL passport, plus the "
            "embassy set we prepare - the contract, the Undertaking Form, Annex A, the "
            "passport renewal form and the OFW Information Sheet, all returned with "
            "original signatures. For an Indonesian helper we need a copy of your "
            "NRIC, a copy of her work permit and a copy of her passport, plus the "
            "passport form we provide for her to complete and sign. Tell us her "
            "nationality and we can be exact."
        )},
    },
    {
        "where": {"question": "What documents does a Filipino helper need for passport "
                              "renewal, and how does the embassy visit work?",
                  "service_type": "passport_renewal"},
        "reason": "PH needs the ORIGINAL passport and a wider embassy set than was loaded",
        "set": {"answer": (
            "From you we need a copy of your NRIC and a copy of her work permit, and "
            "we need her ORIGINAL passport rather than a copy. We prepare the embassy "
            "set - the contract, the Undertaking Form, Annex A, the passport renewal "
            "form and the OFW Information Sheet - and these must go back with original "
            "signatures on them. She is required to report to the Philippine embassy "
            "in person, so she makes her own way there and meets our runner at the "
            "embassy, who takes her through it. Afterwards the runner tells us it is "
            "done and we update you."
        )},
    },
    {
        "where": {"question": "What documents does an Indonesian helper need for passport "
                              "renewal, and how does the embassy visit work?",
                  "service_type": "passport_renewal"},
        "reason": "ID needs a passport copy and our own passport form, not the old generic set",
        "set": {"answer": (
            "From you we need a copy of your NRIC, a copy of her work permit and a "
            "copy of her passport - the original is not required. We provide the "
            "passport form for her to complete and sign. Our runner collects her from "
            "your home, takes her to the Indonesian embassy for the renewal and brings "
            "her back afterwards, so she is accompanied both ways. The runner then "
            "tells us it is complete and we update you."
        )},
    },
    {
        "where": {"question": "Does my helper have an embassy contract?",
                  "service_type": "passport_renewal"},
        "reason": "the Undertaking Form is not exclusive to the no-contract route",
        "set": {"answer": (
            "Filipino and Indonesian helpers hold an embassy contract; Myanmar helpers "
            "do not. It matters because the paperwork differs by nationality rather "
            "than being one list for everybody - a Filipino renewal goes in with the "
            "contract, the Undertaking Form, Annex A, the passport renewal form and "
            "the OFW Information Sheet, an Indonesian one with the passport form we "
            "provide, and a helper with no embassy contract needs the Undertaking of "
            "Employer Form, the Standard Employment Contract and the Information Sheet "
            "of Employer signed first. Tell us her nationality and we can be exact."
        )},
    },
    {
        "where": {"question": "What do I need to do as the employer for my helper's "
                              "passport renewal?",
                  "service_type": "passport_renewal"},
        "reason": "the employer's part is now nationality-specific, and PH hands over the original passport",
        "set": {"answer": (
            "Not much, and most of it is providing copies. We need a copy of your NRIC "
            "and a copy of her work permit. If she is Filipino we also need her "
            "ORIGINAL passport, and the embassy forms we prepare have to come back "
            "with original signatures; if she is Indonesian a copy of her passport is "
            "enough. The embassy trip itself is handled by a runner - he collects an "
            "Indonesian or Myanmar helper from your home and brings her back, and a "
            "Filipino helper reports to the embassy herself and meets him there. We "
            "let you know once the renewal is done."
        )},
    },
    {
        "where": {"question": "What is the process for renewing my helper's passport?",
                  "service_type": "passport_renewal"},
        "reason": "the agency supplied the full six-step process on 2026-09-08",
        "set": {"answer": (
            "Six steps. First we confirm her nationality and when her current passport "
            "expires, since the paperwork and the timing both follow from that. Second "
            "we check what embassy appointments are actually available before giving "
            "you a date. Third we ask you for the documents her embassy needs. Fourth "
            "we prepare the embassy forms and get the signatures they require. Fifth "
            "our runner submits everything to the embassy and we track the appointment "
            "and the processing. Sixth the renewed passport comes back and we return "
            "it to you. Tell us her nationality and we can be specific about the "
            "documents and the timing."
        )},
    },
]


# --- 2026-09-08: the consolidated cost + timeline table corrects three rows ---
#
# All three ANSWER the question the table answers, and all three answer it with
# a different number. Leaving them alongside puts a flat contradiction in front
# of a model that quotes either, which is the reason UPDATES exists.
UPDATES += [
    {
        "where": {"question": "How long does it take to hire a domestic helper in "
                              "Singapore?",
                  "service_type": "new_hiring"},
        "reason": "the agency's table gives 4-6 weeks; this row said 6-8 for an "
                  "overseas hire and 3-4 for a transfer already here, and the "
                  "transfer figure now disagrees with the transfer rows too (1-2 wks)",
        "set": {"answer": (
            "About 4 to 6 weeks from signing with us to your helper's first day, "
            "including the overseas processing. That covers shortlisting and "
            "interviews, the Work Permit application, her travel, and the medical and "
            "Settling-In Programme after she arrives. A helper already in Singapore is "
            "faster, because there is no embassy stage and no flight - tell us which "
            "you are considering and we can be more precise."
        )},
    },
    {
        "where": {"question": "How do I renew my helper's work permit?",
                  "service_type": "renewal"},
        "reason": "the agency's table gives about a week, ~3 days processing; this "
                  "row said 4 weeks, and it is the top answer to the renewal question",
        "set": {"answer": (
            "You need an updated employment contract, current insurance coverage, a "
            "recent medical examination, and the renewal submitted to MOM - and Ming "
            "Hwee handles all of it. What we need from you is the Renewal Notification "
            "MOM sends you, your authorisation through Singpass and a signature, which "
            "is well under an hour of your time. Once we have those it usually takes "
            "about a week, and the processing itself runs around 3 days."
        )},
    },
    {
        "where": {"question": "How long does a transfer take and what is the process?",
                  "service_type": "transfer"},
        "reason": "it gave only the MOM approval window (1-3 working days) as the "
                  "answer to how long a transfer takes; the agency's table gives 1-2 "
                  "weeks from interview to deployment, which is what a client is asking",
        "set": {"answer": (
            "Around 1 to 2 weeks from the interview to her starting work with the new "
            "employer. The MOM approval inside that usually takes 1 to 3 working days, "
            "unless MOM asks for additional documents to be uploaded, which adds to "
            "the wait. Once MOM approves it we purchase the required insurance, and "
            "after the insurance is transmitted she can start the following day."
        )},
    },
]


# --- 2026-09-09: the client meeting reworded the passport timings and fee ----
#
# Two things they asked for, both about what reaches the client rather than
# what is true:
#
#   * "approximately", not "roughly". Asked for by name.
#   * No embassy/appointment mechanics and no runner. Their exclusion list is
#     explicit - the bot must not explain that an appointment is booked, how it
#     is handled, or that we accompany her. It is internal processing, and it
#     was arriving before the client had even agreed to proceed.
#
# The timing rows are edited rather than the briefing alone, because the
# briefing quotes THESE, and an instruction not to mention a runner sitting
# beside a record that describes one is a fight the record usually wins.
#
# The nationality-specific PROCESS and embassy rows are deliberately LEFT: a
# client who asks outright "does someone go with her" still gets a straight
# answer. The exclusion is about what we volunteer, not about refusing to
# answer. Flagged for the agency in case they want those gone too.
UPDATES += [
    {
        "where": {"question": "How long does a passport renewal take for a helper?",
                  "service_type": "passport_renewal"},
        # Reworded again 2026-09-09, same day: "approximately a day in person,
        # though the wait for a slot can run to weeks or months" was reordered
        # by the model into "It can take approximately weeks or months for an
        # appointment slot to become available" — live, in the agency's own
        # screenshot, and reproduced twice afterwards. "Approximately weeks"
        # says nothing, and it was the first line of the briefing.
        #
        # "Approximately" is now bound only to the part we can be approximate
        # about. The unpredictable half is stated as unpredictable, which is
        # both honest and a sentence the model can reuse whole.
        "reason": "2026-09-09 meeting: 'approximately' not 'roughly', no embassy "
                  "mechanics; and 'approximately weeks or months' reached a client",
        "set": {"answer": (
            "It depends on her nationality. For a Filipino helper it is "
            "approximately 6 to 8 weeks. For an Indonesian helper it takes "
            "approximately 2 weeks, and that moves with when her "
            "embassy can see her. For a Myanmar helper the in-person "
            "part is generally completed within a day, but the wait for an "
            "appointment slot can run to several weeks, and sometimes months. "
            "These are estimates and can vary."
        )},
    },
    {
        "where": {"question": "How long does passport renewal take for a Filipino helper?",
                  "service_type": "passport_renewal"},
        "reason": "same - and the printing/shipping detail is our processing, not theirs",
        "set": {"answer": (
            "Approximately 6 to 8 weeks. This is an estimate and can vary with "
            "appointment availability and document verification."
        )},
    },
    {
        "where": {"question": "How long does passport renewal take for an Indonesian helper?",
                  "service_type": "passport_renewal"},
        # Corrected 2026-09-19. The agency tested an Indonesian renewal and
        # sent back one sentence: "Renewal of Indo passport may take more
        # than 3 working days." Stated flat, the figure read as the whole
        # answer - which is what the client budgets against, and it is the
        # only nationality of the three whose row claimed a hard number
        # with nothing about the wait in front of it. PH says 6 to 8 weeks
        # and MM says outright that the appointment slot is the
        # unpredictable part.
        #
        # They gave no replacement figure THEN, so none was invented: the
        # floor was stated as the floor and the rest deferred to a person.
        #
        # 2026-09-22: they gave the span - 2 weeks - in the consolidated fee
        # and timeline schedule. Edited HERE rather than corrected by a
        # TEXT_REPLACEMENT beside it, which is the 2026-09-09 rule: two
        # corrections owning one row means the later one wins on every run and
        # the loader stops being idempotent. Measured, not reasoned about - the
        # first attempt at this used a replacement and the second run of the
        # script flip-flopped the text between the two wordings.
        "reason": "2026-09-22: the agency gave the Indonesian passport renewal "
                  "span as 2 weeks. Until then they had given only a floor "
                  "('may take more than 3 working days') and no span, so the "
                  "row correctly stated a floor and deferred the rest.",
        "set": {"answer": (
            "Approximately 2 weeks. How much that moves depends on when the "
            "Indonesian embassy can see her and on document verification, "
            "so our agent will confirm the timing for her case."
        )},
    },
    {
        "where": {"question": "How long does passport renewal take for a Myanmar helper?",
                  "service_type": "passport_renewal"},
        # The word "appointment" STAYS, unlike in the process rows this same
        # meeting stripped: here the wait for a slot IS the timeline, and
        # removing it leaves a sentence that cannot explain itself.
        "reason": "the wait for a slot is kept because it IS the timeline; reworded "
                  "so 'approximately' cannot attach to a range with no number in it",
        "set": {"answer": (
            "The in-person part is generally completed within a day, once an "
            "appointment slot is available. The wait for that slot is the "
            "unpredictable part - it can run to several weeks, and sometimes "
            "months, depending on what the embassy has available, so it is "
            "worth starting early. Document verification can add to it."
        )},
    },
    {
        # "That covers us handling the embassy paperwork, the forms and the
        # runner who takes her through the appointment" - the runner is exactly
        # what the meeting asked to stop mentioning.
        "where": {"question": "How much does it cost to renew my helper's passport?",
                  "service_type": "passport_renewal"},
        "reason": "2026-09-09 meeting: the runner is an internal step and must not be quoted",
        "set": {"answer": (
            "It is approximately $450 for a Filipino helper and approximately "
            "$450 for an Indonesian helper. That covers us handling the "
            "paperwork and the forms from end to end. If your helper is of "
            "another nationality, tell us and our agent will confirm the "
            "cost for her embassy."
        )},
    },
]

# --- 2026-09-10: one transfer timeline, not four -----------------------------
#
# The agency corrected "How long does a transfer take and what is the process?"
# on 2026-09-08 to "around 1 to 2 weeks from the interview to her starting
# work", from their own service table. That correction went through UPDATES,
# which keys on question + service_type - so it corrected exactly the row it
# named and left every other row carrying a transfer duration untouched.
#
# Counted 2026-09-10, the knowledge base stated FOUR different transfer
# timelines across eleven rows: 2-3 weeks in six, 2-4 weeks in three, 3-4 weeks
# in one, against the agency's 1-2 weeks in one. All but one trace to a single
# bulk import, minghwee FAQs and Overview.md. Until 2026-09-10 an employer
# could not reach any of them (the service filter narrowed to 'general'); now
# that `transfer_employer` is aliased onto `transfer` for retrieval, the
# corrected row and a 2-4 weeks row arrive in the SAME set - 0.587 and 0.558 -
# and the model may quote either. Widening will keep reaching the wrong one
# until they agree.
#
# This is the 2026-09-08 rule applied to the rows that correction missed: three
# rows ANSWER the question the agency's table answers and answer it with a
# different number, and leaving them alongside puts a flat contradiction in
# front of a model that quotes either.
#
# The comparison rows name BOTH spans rather than one number each, because
# "1 to 2 weeks" is measured from the interview and "4 to 6 weeks" from
# signing - the two are not the same clock, and a bare pair of numbers invites
# exactly the reordering that produced "approximately weeks or months" on
# 2026-09-09. The overseas figure is the agency's own corrected new_hiring one
# (4 to 6 weeks, 2026-09-08); these rows still said 6-8, which contradicted it.
UPDATES += [
    {
        "where": {"question": "How do I release my helper to transfer to a new employer?",
                  "service_type": "transfer"},
        "reason": "it said the transfer process typically takes 2-4 weeks; the agency's "
                  "table gives 1-2 weeks from interview to starting work, and after the "
                  "2026-09-10 retrieval alias both rows reach an employer at once",
        "set": {"answer": (
            "Contact Ming Hwee to initiate the transfer process. We handle employer "
            "matching from our pre-screened family network, MOM documentation, and "
            "coordinated interviews. Until a new work permit is issued to another "
            "employer, you remain legally responsible for your helper - levies, "
            "insurance and accommodation costs continue. From the interview to her "
            "starting work with the new employer it usually takes around 1 to 2 weeks."
        )},
    },
    {
        "where": {"question": "What is the difference between a transfer maid and a new "
                              "hire from overseas?",
                  "service_type": "general"},
        "reason": "'2-3 weeks vs 6-8 weeks' contradicts BOTH the agency's transfer "
                  "figure (1-2 weeks) and their corrected new-hiring one (4-6 weeks); "
                  "each span is now named so the two clocks cannot be read as one",
        "set": {"answer": (
            "A transfer maid is already in Singapore working for another employer and "
            "is being released to a new employer. A new hire comes directly from her "
            "home country. Transfer maids are faster to place - around 1 to 2 weeks "
            "from the interview to her first day, against about 4 to 6 weeks from "
            "signing for a helper coming from overseas - and they can be interviewed "
            "in person and are already familiar with Singapore. However, you should "
            "ask why she is transferring. New hires from overseas are freshly trained "
            "and have no previous employer baggage, but require a longer settling-in "
            "period."
        )},
    },
    {
        "where": {"question": "Should I hire a transfer maid or a new maid from overseas?",
                  "service_type": "general"},
        "reason": "same pair of figures as the row above, in the row a client asking "
                  "which to choose is most likely to retrieve",
        "set": {"answer": (
            "Hire a transfer maid if you need someone quickly - around 1 to 2 weeks "
            "from the interview to her first day - want to interview in person, and "
            "value Singapore experience. Hire from overseas if you prefer a freshly "
            "trained helper, want more candidates to choose from, and can wait about "
            "4 to 6 weeks from signing. Transfer maids cost less in agency fees but "
            "may command higher salaries due to local experience."
        )},
    },
]


# Where each relocated row now lives, derived from UPDATES so the two can
# never disagree. Keyed by question, which is what the ROWS skip check has.
# ---------------------------------------------------------------------------
# Corrections to the RAW IMPORTED CHUNKS, keyed on their text.
#
# UPDATES above keys on `question`, and the big `document_chunk` rows from the
# bulk import have none - CLAUDE.md section 9.15 recorded that as a gap and said
# outright: "If one ever does surface, it needs a chunk-level correction path,
# not another UPDATES entry." This is that path, and the thing that forced it is
# not a stale timeline but a phone number.
#
# 2026-09-11: Ming Hwee's WhatsApp number moved from +65 8011 9456 to
# +65 6534 2277 (the same Whapi channel, SPRWMN-VC9N4, re-paired to a new
# handset). Fourteen live rows named the old number and THIRTEEN of them are
# contact_type='candidate' - they are the helper-rights material, and they
# include "NOT EMERGENCY - Call Ming Hwee" and "27.8a If Someone in the House
# Touches You or Pressures You". A helper reporting abuse was being told to call
# a line the agency no longer answers. That is the worst possible row to leave
# stale, and no amount of code could have caught it: the number is content.
#
# Applied to `question`, `answer` and `content`, and the row is RE-EMBEDDED,
# for the reason UPDATES re-embeds - a row edited without it is still retrieved
# on its old wording.
#
# ORDER MATTERS. The entries are applied in sequence, so the specific rewrite
# has to come before the general number swap that would otherwise consume it:
# "Section E - My Rights & Where to Get Help" read "(WhatsApp: 80119456 / Tel:
# 6534 2277)", which tells you that 6534 2277 was ALREADY the office telephone
# line and WhatsApp has now moved onto it. Swapping the digits blindly there
# produces "(WhatsApp: 65342277 / Tel: 6534 2277)" - true, and daft.
UPDATES.append(
    {
        # "For Direct Hire, the bot should avoid using the word paperwork"
        # - the agency, 2026-09-17. One direct-hire row used it, in its closing
        # sentence. The other services keep the word: the instruction was
        # scoped to direct hire, and rewriting rows nobody objected to is how a
        # correction turns into a rewrite.
        "where": {"question": "What documents do I need to provide for a direct hire?",
                  "service_type": "direct_hiring"},
        "reason": "the agency asked for the word 'paperwork' to be dropped from direct hire",
        "set": {"answer": (
            "From you we need a copy of your NRIC or identity document and proof of your "
            "income - either your Income Tax Assessment or a declaration of your monthly "
            "income. If you are a foreigner working here, that becomes your Employment "
            "Pass or S Pass with a copy of your passport, or a letter from your company "
            "together with your tenancy agreement. From the helper we need a copy of her "
            "passport, her medical report and her school certificate. If she is already "
            "in Singapore on a work permit we also need her current permit details. "
            "Everything else is prepared by us for you to sign."
        )},
    }
)


# The Indonesian process row carries the same 3-working-days figure as the
# timing rows corrected above, in its last clause. Correcting one and leaving
# the other is how the knowledge base ends up stating two timelines for one
# service - the 2026-09-10 transfer sweep, one nationality along.
UPDATES.append(
    {
        "where": {"question": "What is the process for renewing an Indonesian "
                              "helper's passport?",
                  "service_type": "passport_renewal"},
        "reason": "2026-09-22: the same correction as the ID timing row, which "
                  "now carries the agency's own span of 2 weeks. It said "
                  "'usually about 3 working days', then the 2026-09-19 floor.",
        "set": {"answer": (
            "It is processed through the Indonesian embassy in Singapore. An "
            "appointment is booked, she attends in person, and the renewal is "
            "processed from there. It takes approximately 2 weeks in total, "
            "and that moves with when the embassy can see her and with "
            "document verification."
        )},
    }
)


# The transfer deferral row, written on 2026-09-08 when the agency's cost
# table left transfer blank and the honest answer was "our agent will confirm".
# They have now given it - $1,688 / $1,588 / $1,288 - so the row says we cannot
# quote a price we hold, and it was TOP for "what is the all in cost of a
# transfer?" at 0.644, ahead of every row that carries the figure.
#
# It also narrows to the employer. It was contact_type 'all', which put an
# EMPLOYER's price list in front of a helper - and a helper pays Ming Hwee
# nothing (2026-09-10, their own answer, and its own row). The same reasoning
# that made the transfer document checklist employer-only on 2026-09-10.
UPDATES.append(
    {
        "where": {"question": "How much does a transfer cost?",
                  "service_type": "transfer"},
        "reason": "2026-09-22: the agency gave the transfer fee per "
                  "nationality, so deferring it states the opposite of what "
                  "we hold; and the fee is the employer's, not the helper's.",
        "set": {
            "contact_type": "employer",
            "section_heading": "Employer - transfer cost by nationality",
            "answer": (
                "It depends on which country she is from. The agency fee is "
                "$1,688 for a Filipino transfer helper, $1,588 for an "
                "Indonesian one and $1,288 for a Myanmar one. That is "
                "the agency fee on its own - the insurance, the MOM processing "
                "fee and the lodging are charged separately, and a transfer is "
                "a good deal less involved than a full overseas recruitment "
                "because there is no embassy stage and no flight."
            ),
        },
    }
)


UPDATES += [
    {
        # Conversation 26, 2026-10-07: "find out more about direct hire process
        # and costs" was answered with step 6 "You will handle or arrange the
        # Work Permit application, insurance, security bond, medical checks and
        # repatriation logistics" - taken from this row, which describes hiring
        # with NO agency at all and reads, beside our own direct-hire rows, as
        # though that is what our direct-hire service leaves to the client. It
        # is the opposite: those are exactly the things we do.
        "where": {"question": "What is the difference between hiring through an agency and direct hire?",
                  "service_type": "general"},
        "reason": "2026-10-07: read as our direct-hire service leaving the "
                  "permit, bond and insurance to the client - which is what "
                  "the service exists to do for them.",
        "set": {
            "answer": (
                "If you hire a helper entirely on your own, with no agency, you "
                "handle the Work Permit application, insurance, security bond, "
                "medical checks and repatriation logistics yourself. With an "
                "agency, a MOM-licensed employment agency handles the paperwork "
                "and the sourcing for you. Ming Hwee's direct hire service sits "
                "in between: you have already found the helper, there is no "
                "sourcing or matching to do, and we handle the MOM application, "
                "the documents, the insurance and bond, and getting her here and "
                "settled."
            ),
        },
    },
    {
        # The same conversation: this row described the questions we ASK at
        # the start of a direct hire, under the question "What is the process",
        # and it was the top match - so the reply listed "Share the helper's
        # full name, contact number..." as steps 1 to 3 of the process. The
        # real process and the timelines are in the rows below it; this one now
        # says them, from those rows and nothing else.
        "where": {"question": "What is the process for a direct hire?",
                  "service_type": "direct_hiring"},
        "reason": "2026-10-07: described our intake questions as the process, "
                  "and the reply listed them as the client's steps.",
        "set": {
            "answer": (
                "A direct hire is one where you have already found the helper "
                "yourself and want us to process her. We first confirm who she is "
                "and where she is now, because a helper already in Singapore on a "
                "valid work permit follows a shorter route than one coming from "
                "overseas. You then authorise us through Singpass, we collect your "
                "documents and hers and confirm she is medically fit, file the work "
                "permit application with MOM and arrange the security bond and "
                "insurance, and finally either transfer her across here or bring "
                "her in from overseas, and go through the handover with you. It "
                "usually takes about 1 to 2 weeks if she is already in Singapore "
                "on a valid work permit. From overseas it is counted after MOM "
                "approval: approximately 5 to 6 weeks for a Filipino helper, "
                "approximately 4 weeks for an Indonesian helper and approximately "
                "2 to 4 weeks for a Myanmar helper."
            ),
        },
    },
]

# --- 2026-10-15: the agency's approved fees and process document ----------
#
# "Minghwee bot fees and process final structure.docx" (kept out of git) is
# the source of truth for fees, timelines, documents and wording, with the
# client's decisions A-G on its own conflicts. ROWS above now say what it says;
# a row already on the table is corrected by the generated UPDATES below,
# from the SAME text, so the two cannot drift (and no question here has a
# second UPDATES entry - asserted when the module loads).
ROWS += [
    {
        "service_type": "general",
        "nationality": "ID",
        "contact_type": "employer",
        "section_heading": "Employer - Indonesian helper salary",
        "question": (
            "What is the minimum salary for an Indonesian helper, and how much "
            "should I budget to pay a helper from Indonesia?"
        ),
        "answer": (
            "An Indonesian helper's basic salary is S$550 a month, and an "
            "experienced one starts from S$600 a month onwards; where she sits "
            "above that depends on her years of experience and her profile. For "
            "an Indonesian helper, budget from S$550 upwards rather than below it."
        ),
    },
    {
        "service_type": "general",
        "nationality": "MM",
        "contact_type": "employer",
        "section_heading": "Employer - Myanmar helper salary",
        "question": (
            "What is the minimum salary for a Myanmar helper, and how much should "
            "I budget to pay a helper from Myanmar?"
        ),
        "answer": (
            "A Myanmar helper's basic salary is S$500 a month, and an experienced "
            "one starts from S$550 a month onwards; where she sits above that "
            "depends on her years of experience and her profile. For a Myanmar "
            "helper, budget from S$500 upwards rather than below it."
        ),
    },
]

_FEES_DOC_QUESTIONS = {
    "What is the replacement fee for a new hire from the Philippines?",
    "What is the replacement fee for a new hire from Myanmar?",
    "What third-party and processing fees apply to a transfer helper from the Philippines?",
    "What third-party and processing fees apply to a transfer helper from Indonesia?",
    "What third-party and processing fees apply to a transfer helper from Myanmar?",
    "What third-party and processing fees apply to a new hire from the Philippines?",
    "What third-party and processing fees apply to a new hire from Indonesia?",
    "What third-party and processing fees apply to a new hire from Myanmar?",
    "How long does a direct hire take if the helper is already in Singapore?",
    "How long does a direct hire take if the helper is overseas?",
    "How much does a replacement cost?",
}
_already_updated = {u["where"].get("question") for u in UPDATES}
assert not (_FEES_DOC_QUESTIONS & _already_updated), _FEES_DOC_QUESTIONS & _already_updated
_fees_doc_rows = [r for r in ROWS if r["question"] in _FEES_DOC_QUESTIONS]
assert len(_fees_doc_rows) == len(_FEES_DOC_QUESTIONS), len(_fees_doc_rows)
UPDATES += [
    {
        "where": {"question": r["question"], "service_type": r["service_type"]},
        "reason": "fees document 2026-10-15 (decisions A, B, D, E, G)",
        "set": {"answer": r["answer"]},
    }
    for r in _fees_doc_rows
]

TEXT_REPLACEMENTS: list[dict[str, str]] = [
    # The agency gave the Filipino salary figures on 2026-09-17 and they
    # CONTRADICT what was already loaded, in both directions: three live rows
    # say a Filipino helper "starts at S$570-650" - below the S$650 minimum a
    # placement cannot go under - and that an experienced one is "S$700-850+",
    # above the S$670 the agency says she starts from. A client told S$570 has
    # been quoted a salary no Filipino placement can be made at.
    #
    # Corrected rather than stacked, which is the rule this file has followed
    # since the passport document conflict on 2026-09-08: leaving both puts a
    # flat contradiction in front of a model that quotes either.
    #
    # TWO needles for ONE fact, because the same sentence is written two
    # different ways - "S$570-650" in a general chunk and one salary_enquiry
    # row, "S$570 to S$650" in a second, near-duplicate salary_enquiry row.
    # Measured before writing them: a single needle would have corrected two
    # rows of three and left the third contradicting the pair.
    #
    # Indonesia and Myanmar are deliberately UNTOUCHED in the same sentence.
    # The agency gave figures for the Philippines and for nothing else, and
    # inferring the other two from it is the mistake section 9 records for
    # Myanmar twice already.
    {
        "old": "Filipino helpers start at S$570-650/month (experienced: S$700-850+)",
        "new": "Filipino helpers have a minimum basic salary of S$650/month for a "
               "fresh helper and start from S$670/month with previous "
               "experience, the exact figure depending on her years of "
               "experience and profile",
        "reason": "the agency gave the Filipino minimum as S$650 fresh / from "
                  "S$670 experienced on 2026-09-17; the loaded rows said "
                  "S$570-650 and S$700-850+, which is below the floor and "
                  "above the starting point respectively.",
    },
    {
        "old": "Filipino helpers start at S$570 to S$650/month (experienced: S$700 to S$850+)",
        "new": "Filipino helpers have a minimum basic salary of S$650/month for a "
               "fresh helper and start from S$670/month with previous "
               "experience, the exact figure depending on her years of "
               "experience and profile",
        "reason": "the same correction against the second, differently worded "
                  "copy of the sentence. Found by measuring rather than by "
                  "assuming one wording.",
    },
    # The same correction in a third place, and the one that would have hurt
    # most. These two rows are filed `new_hiring` - where a client comparing
    # the three nationalities actually reads them - and give the Filipino
    # salary as "S$570-850". Found by SWEEPING the database for the old figure
    # after the first three rows were corrected, not by the targeted search
    # that found those three: that search keyed on the words "salary" and
    # "minimum" and these rows say neither.
    #
    # Only the floor is corrected. S$850 is not contradicted by anything the
    # agency said - they gave a starting point for an experienced helper and
    # no ceiling - and rewriting a figure nobody has questioned is how a
    # correction turns into a rewrite (2026-09-08).
    {
        "old": "(salary: S$570-850/month, timeline: 4-8 weeks)",
        "new": "(salary: S$650-850/month)",
        "reason": "the Filipino minimum is S$650, not S$570 (agency, "
                  "2026-09-17). These two rows state it inside a "
                  "nationality comparison filed under new_hiring.",
    },
    # 2026-09-19, the agency, on the closing briefing of a passport renewal:
    # "it should not be (Consultant) it should be (Our agent)". Applied to
    # every service rather than to the one they tested, because the word is
    # not a fact about passport renewal - it is what the agency calls its own
    # staff, and the SAME message was already closing with "a live agent will
    # connect with you shortly". Two names for one person, four lines apart.
    #
    # Two needles for one word, because nine rows open the sentence and three
    # carry it mid-sentence, and the replacement is case-sensitive.
    {
        "old": "A consultant will",
        "new": "Our agent will",
        "reason": "the agency calls the person who picks the case up an agent, "
                  "not a consultant (2026-09-19). Sentence-initial form.",
    },
    {
        "old": "a consultant will",
        "new": "our agent will",
        "reason": "the same word mid-sentence - 'tell us and a consultant will "
                  "confirm the cost for her embassy' is the line they quoted.",
    },
    # Two more phrasings, found by reading the live rows back after the first
    # pass rather than by assuming two needles covered it - the same way the
    # S$570 salary figure turned up in two more rows on 2026-09-17. One is the
    # marketing page ("fully managed by our consultants"), one the website form
    # confirmation ("A Ming Hwee consultant will reach out within 24 hours").
    #
    # The five internal PIPELINE chunks that also carry the word are left
    # alone: they say "Owner: Sales -> Admin" and "case hands to Admin for
    # deployment logistics", so the word is the least of what is wrong with
    # them being retrievable at all. Recorded rather than patched.
    {
        "old": "our consultants",
        "new": "our agents",
        "reason": "the same rename, in the imported marketing copy (2026-09-19).",
    },
    {
        "old": "A Ming Hwee consultant will",
        "new": "A Ming Hwee agent will",
        "reason": "the same rename in the website form confirmation. Deliberately "
                  "longer than 'Ming Hwee consultant', which would also rewrite a "
                  "line of scripts/TEST_SCRIPT.md that is not client-facing.",
    },
    # --- one hiring timeline, not six (2026-09-19) -----------------------
    # These all survive in raw bulk-import chunks and the two Q&A rows built
    # from them, which is the residue section 9.15 predicted: the 2026-09-08
    # and 2026-09-10 corrections went through UPDATES, which keys on
    # `question`, and reached the rows that have one.
    #
    # The per-nationality timelines are REMOVED rather than replaced. The
    # agency has given one lead time for a hire and none per nationality, and
    # inventing three is the mistake section 9 records for Myanmar twice - the
    # same call the 2026-09-17 salary sweep made when it corrected the Filipino
    # figures and left Indonesia and Myanmar alone in the same sentence.
    {
        "old": "The entire process from first consultation to your helper's "
               "first day takes 3-8 weeks depending on whether you hire a "
               "transfer helper or from overseas.",
        "new": "The entire process takes around 1 to 2 weeks from the "
               "interview if you take on a transfer helper already in "
               "Singapore, and about 4 to 6 weeks from signing if you hire "
               "from overseas.",
        "reason": "the agency gives ONE new-hire lead time (about 4 to 6 weeks from signing) and 1 to 2 weeks from the interview for a transfer. The knowledge base stated six different spans - see the comment above.",
    },
    {
        "old": "From signing with Ming Hwee to your helper's first day: 3-4 "
               "weeks for a transfer helper already in Singapore, and 6-8 "
               "weeks for an overseas hire.",
        "new": "From signing with Ming Hwee to your helper's first day: around "
               "1 to 2 weeks from the interview for a transfer helper already "
               "in Singapore, and about 4 to 6 weeks for an overseas hire.",
        "reason": "the agency gives ONE new-hire lead time (about 4 to 6 weeks from signing) and 1 to 2 weeks from the interview for a transfer. The knowledge base stated six different spans - see the comment above.",
    },
    {
        "old": "Transfer maids are faster to place (2-3 weeks vs. 6-8 weeks)",
        "new": "Transfer maids are faster to place (around 1 to 2 weeks from "
               "the interview against about 4 to 6 weeks from signing)",
        "reason": "the agency gives ONE new-hire lead time (about 4 to 6 weeks from signing) and 1 to 2 weeks from the interview for a transfer. The knowledge base stated six different spans - see the comment above.",
    },
    {
        "old": "(salary: S$650-850/month, timeline: 4-8 weeks)",
        "new": "(salary: S$650-850/month)",
        "reason": "the same sweep. The per-nationality spans are dropped rather than rewritten: we hold no lead time per nationality.",
    },
    {
        "old": "(salary: S$550-750/month, timeline: 3-6 weeks)",
        "new": "(salary: S$550-750/month)",
        "reason": "the same sweep. The per-nationality spans are dropped rather than rewritten: we hold no lead time per nationality.",
    },
    {
        "old": "Myanmar helpers offer the fastest placement (2-3 weeks), some "
               "have basic Mandarin",
        "new": "Myanmar helpers are usually the fastest to place, some have "
               "basic Mandarin",
        "reason": "the same sweep. The per-nationality spans are dropped rather than rewritten: we hold no lead time per nationality.",
    },
    {
        "old": "Hire a transfer maid if you need someone quickly (2-3 weeks), "
               "want to interview in person",
        "new": "Hire a transfer maid if you need someone quickly - around 1 to "
               "2 weeks from the interview - want to interview in person",
        "reason": "the agency gives ONE new-hire lead time (about 4 to 6 weeks from signing) and 1 to 2 weeks from the interview for a transfer. The knowledge base stated six different spans - see the comment above.",
    },
    {
        "old": "want more candidates to choose from, and can wait 6-8 weeks.",
        "new": "want more candidates to choose from, and can wait about 4 to 6 "
               "weeks from signing.",
        "reason": "the agency gives ONE new-hire lead time (about 4 to 6 weeks from signing) and 1 to 2 weeks from the interview for a transfer. The knowledge base stated six different spans - see the comment above.",
    },
    # The "How soon can she start?" row, which is IN the closing briefing's
    # retrieved set - rank 6 of 10, measured - so this pair is the one a client
    # is most likely to be read.
    {
        "old": "4\u20138 wks Overseas hire",
        "new": "4 to 6 wks Overseas hire",
        "reason": "the agency gives ONE new-hire lead time (about 4 to 6 weeks from signing) and 1 to 2 weeks from the interview for a transfer. The knowledge base stated six different spans - see the comment above.",
    },
    {
        "old": "2\u20133 wks Transfer hire",
        "new": "1 to 2 wks Transfer hire",
        "reason": "the agency gives ONE new-hire lead time (about 4 to 6 weeks from signing) and 1 to 2 weeks from the interview for a transfer. The knowledge base stated six different spans - see the comment above.",
    },
    {
        "old": "Already in Singapore and ready now \u2014 interview in person "
               "and start in 2\u20133 weeks.",
        "new": "Already in Singapore and ready now \u2014 interview in person "
               "and start in around 1 to 2 weeks.",
        "reason": "the agency gives ONE new-hire lead time (about 4 to 6 weeks from signing) and 1 to 2 weeks from the interview for a transfer. The knowledge base stated six different spans - see the comment above.",
    },
    {
        "old": "(WhatsApp: 80119456 / Tel: 6534 2277)",
        "new": "(WhatsApp / Tel: 6534 2277)",
        "reason": "WhatsApp moved onto the number that was already the phone "
                  "line, so naming it twice reads as two different contacts.",
    },
    {
        "old": "8011 9456",
        "new": "6534 2277",
        "reason": "Ming Hwee's WhatsApp number changed, 2026-09-11. The old "
                  "line is in 13 helper-facing rows including the emergency "
                  "and abuse-reporting ones.",
    },
    {
        "old": "80119456",
        "new": "65342277",
        "reason": "The same number written without a space.",
    },
    # --- The 2026-09-22 fee schedule, where it supersedes what is loaded ---
    #
    # The INDONESIAN passport renewal span (2 weeks) is NOT corrected here.
    # Those three rows all carry a `question`, so UPDATES already owns them and
    # they are edited there. A replacement pointed at a row UPDATES also sets
    # is not a correction - it is a fight, and the loader runs both on every
    # run, so the text flip-flops and "idempotent" stops being true. Found by
    # running the script twice, which section 10 requires for exactly this.
    # (2) "When should I start" said 2 months before you NEED the passport.
    # The agency's own wording is 2 months before it EXPIRES, which is the
    # date the client can actually look up, and the Indonesian half of that
    # sentence said only "it is quicker" - now a span.
    {
        "old": "For a Filipino helper, start about 2 months before you need "
               "the new passport - the embassy appointment and the processing "
               "together take that sort of time. For an Indonesian helper it "
               "is quicker, but the appointment still has to be available.",
        "new": "For a Filipino helper, start about 2 months before the current "
               "passport expires - the embassy appointment and the processing "
               "together take that sort of time. For an Indonesian helper "
               "allow approximately 2 weeks, and the appointment still has to "
               "be available.",
        "reason": "the agency's advice is 2 months before EXPIRY, which is a "
                  "date the client holds, and they gave the Indonesian span.",
    },
    # (3) The one live row that states a competing AGENCY fee for a hire.
    # "the agency placement package (S$2,800-3,800 depending on nationality)"
    # sat inside a first-year total, in the two copies of the cost FAQ - and
    # the agency fee for a new hire is $1,428 / $1,188 / $1,168 by nationality.
    # A client asking what the agency charges could be read either figure.
    #
    # The figure is REMOVED rather than replaced, which is the call made for
    # the per-nationality lead times on 2026-09-19: we do not know what that
    # range was measuring - agency fee alone, or agency plus third-party - and
    # a plausible-sounding replacement reaches a client as though the agency
    # had given it. The first-year total is left alone: it is labelled as a
    # total including salary and levy, it is their own published FAQ, and they
    # have not replaced it.
    {
        "old": "the agency placement package (S$2,800-3,800 depending on "
               "nationality)",
        "new": "the agency and processing fees, which depend on her "
               "nationality and on whether she is a new hire or a transfer",
        "reason": "it competes with the agency fee the 2026-09-22 schedule "
                  "states per nationality ($1,428 / $1,188 / $1,168).",
    },
    # --- 2026-09-29: the employer's minimum income is S$2,500 ---------------
    #
    # "Bots error min income is $2500 per month" - the agency, on a reply that
    # quoted the imported guides' S$2,000. Five imported rows carried that
    # figure, in five different phrasings, and one of them in its HEADING -
    # which is why replacements now reach section_heading too. The two FAQ
    # copies that said "there is no published minimum income" are brought into
    # line as well: true of MOM, and read beside S$2,500 it sounds like a
    # contradiction.
    {
        "old": "~S$2,000/month income benchmark (for SC/PR)",
        "new": "S$2,500/month income benchmark (for SC/PR)",
        "reason": "the agency's minimum income is S$2,500 a month.",
    },
    {
        "old": "a sustainable household income of approximately S$2,000 per month",
        "new": "a sustainable household income of approximately S$2,500 per month",
        "reason": "the agency's minimum income is S$2,500 a month.",
    },
    {
        "old": "Requirement: ~S$2,000/month (SC/PR)",
        "new": "Requirement: S$2,500/month (SC/PR)",
        "reason": "the agency's minimum income is S$2,500 a month.",
    },
    {
        "old": "Situation: Income below S$2,000",
        "new": "Situation: Income below S$2,500",
        "reason": "the agency's minimum income is S$2,500 a month.",
    },
    {
        "old": "whose individual income is below the S$2,000 benchmark",
        "new": "whose individual income is below the S$2,500 benchmark",
        "reason": "the agency's minimum income is S$2,500 a month (a heading).",
    },
    {
        "old": "There is no published minimum income, but MOM assesses",
        "new": "MOM publishes no fixed minimum income - the figure we work to is "
               "S$2,500 a month - and MOM assesses",
        "reason": "the agency's minimum income is S$2,500 a month.",
    },
]

# A replacement is a blunt instrument pointed at live client-facing text, so the
# list is vetted at import rather than trusted: too short a needle ("9456")
# would match a postcode, a licence number or a price, and there would be no
# sign of it afterwards.
for _r in TEXT_REPLACEMENTS:
    assert len(_r["old"]) >= 8, f"replacement needle too short to be safe: {_r['old']!r}"
    assert _r["old"] != _r["new"], f"replacement is a no-op: {_r['old']!r}"
    assert _r["reason"].strip(), f"replacement without a stated reason: {_r['old']!r}"


# Rows that state a fee the agency has since replaced, and that no edit can
# honestly fix - they are the fee tables of a BLANK Form A in the Client
# Service Agreement, with "(Variable)" markers and "$________" blanks beside
# the amounts. They were illustrative when the contract was drafted; measured
# on 2026-09-22 they are also what retrieval hands back when a client uses the
# form's own words, and they now disagree with the agency's schedule:
#
#   "what is the total service fee?"  -> Form A $1,568 at 0.648, ahead of the
#                                        correct Filipino row at 0.536
#   "what is the placement fee?"      -> Form A at 0.687, correct row at 0.530
#
# And PART C's Filipino third-party table is a superseded copy of the one the
# agency has just sent: it says $340 where they now say $350, $200 where they
# say $250, and $50 where they say $60.
#
# RETIRED, not deleted and not rewritten. `is_active` is the mechanism
# kb_hygiene.sql already documents for this ("Retire them - reversible, set
# is_active back to TRUE to restore"), and the match function filters on it.
# That matters here more than usual: this is the agency's own signed
# agreement, and rewriting a clause of it on our own initiative is not this
# repo's call (section 9.25). Taking a superseded fee table out of RETRIEVAL
# leaves their document intact and stops the bot quoting a price the agency
# has replaced.
#
# The salary line of Form A is deliberately NOT retired: "Basic Salary $650"
# is an example of a salary rather than a fee, and $650 is the Filipino floor.
# 2026-10-15, the fees document. Salary: decision C (PH S$650 / S$670 on,
# ID S$550 / S$600 on, MM S$500 / S$550 on; nothing below a basic). The
# replacement: decision G ("falls under her package", never "guarantee
# period", and never free - phone test 3 got "no additional agency service
# fee" from these two rows).
TEXT_REPLACEMENTS += [
    {"reason": "fees document 2026-10-15 (decisions C and G)",
     "old": "(salary: S$650-850/month)",
     "new": "(salary: from S$650/month for a fresh helper, S$670 onwards with experience)"},
    {"reason": "fees document 2026-10-15 (decisions C and G)",
     "old": "(salary: S$550-750/month)",
     "new": "(salary: from S$550/month basic, S$600 onwards with experience)"},
    {"reason": "fees document 2026-10-15 (decisions C and G)",
     "old": "(salary: S$450-700/month)",
     "new": "(salary: from S$500/month basic, S$550 onwards with experience)"},
    {"reason": "fees document 2026-10-15 (decisions C and G)",
     "old": "Indonesian helpers start at S$550-600/month (experienced: S$650-750+); "
            "Myanmar helpers start at S$450-550/month (experienced: S$580-700+)",
     "new": "Indonesian helpers have a basic salary of S$550/month and start from "
            "S$600/month with experience; Myanmar helpers have a basic salary of "
            "S$500/month and start from S$550/month with experience"},
    {"reason": "fees document 2026-10-15 (decisions C and G)",
     "old": "Indonesian helpers start at S$550 to S$600/month (experienced: S$650 to "
            "S$750+); Myanmar helpers start at S$450 to S$550/month (experienced: "
            "S$580 to S$700+)",
     "new": "Indonesian helpers have a basic salary of S$550/month and start from "
            "S$600/month with experience; Myanmar helpers have a basic salary of "
            "S$500/month and start from S$550/month with experience"},
    {"reason": "fees document 2026-10-15 (decisions C and G)",
     "old": "helper salary (S$450-850 depending on nationality and experience)",
     "new": "helper salary (from S$500 depending on nationality and experience)"},
    {"reason": "fees document 2026-10-15 (decisions C and G)",
     "old": "If your helper is not the right fit or leaves employment within the "
            "guarantee period, Ming Hwee provides a replacement at no additional "
            "agency service fee. Government and third-party costs (insurance, work "
            "permit, SIP for the new helper) may still apply as these are "
            "non-refundable external charges.",
     "new": "If the helper we placed is not the right fit or leaves within 6 months, "
            "the replacement falls under her package (2 replacements within 6 "
            "months), for the replacement and documentation fee that package sets. "
            "The insurance and the third-party processing fees are charged again on "
            "the replacement."},
    {"reason": "fees document 2026-10-15 (decisions C and G)",
     "old": "Contact us for the specific terms and guarantee period applicable to "
            "your placement type.",
     "new": "Outside 6 months, or for a helper we did not place, our agent will "
            "confirm the cost."},
]

RETIRED: list[dict[str, str]] = [
    {
        "needle": "PART B: Service Fee: Total Service Fee | S$ Amount: $1,568",
        "reason": "superseded by the 2026-09-22 agency fee per nationality "
                  "($1,428 PH / $1,188 ID / $1,168 MM).",
    },
    {
        "needle": "PART D: Placement Fees: Total Service Fee + 3rd Party Costs "
                  "(Variable) | S$ Amount: $4,225",
        "reason": "the $4,225/$4,285 pair that reached a client on 2026-09-10; "
                  "superseded, and a total the agency does not state.",
    },
    {
        "needle": "PART C: 3rd Party Costs: Total 3rd Party Costs (Variable) | "
                  "S$ Amount: $2,657",
        "reason": "a superseded copy of the Filipino third-party table - $340 "
                  "against their $350, $200 against $250, $50 against $60.",
    },
]


async def _retire_superseded(dry_run: bool) -> int:
    """Take a superseded row out of retrieval without deleting it.

    Idempotent: it only looks at rows that are still active, so a second run
    finds nothing. Reversible by hand - set is_active back to TRUE.
    """
    retired = 0
    for rule in RETIRED:
        rows = await db.select_many(
            KB_TABLE, "id,content,is_active,metadata", limit=2000, is_active=True
        )
        for row in rows:
            if rule["needle"] not in (row.get("content") or ""):
                continue
            if _ui_owned(row):
                _skip_ui(row, "RETIRE")
                continue
            if dry_run:
                logger.info("WOULD RETIRE row %s (%s)", row["id"][:8], rule["reason"])
            else:
                await db.update(KB_TABLE, {"is_active": False}, id=row["id"])
                logger.info("RETIRED row %s (%s)", row["id"][:8], rule["reason"])
            retired += 1
    return retired


async def _apply_text_replacements(dry_run: bool) -> int:
    """Rewrite a literal string wherever it appears, and re-embed the row.

    Idempotent by construction: it finds rows by SEARCHING for the old text, so
    a second run finds nothing. That is the property section 10 requires of this
    script and the one the 2026-09-08 relocation bug broke - run it twice.
    """
    changed = 0
    for rule in TEXT_REPLACEMENTS:
        old, new = rule["old"], rule["new"]
        # Fetched fresh per rule, so an earlier rule's edit is visible to a
        # later one rather than being clobbered by a stale copy.
        rows = await db.select_many(
            KB_TABLE, "id,question,answer,content,section_heading,metadata", limit=2000
        )
        for row in rows:
            # section_heading since 2026-09-29: a heading is read by the model
            # as part of the record (rag._format_match cites it), and one
            # imported heading carried the S$2,000 income figure.
            payload = {
                col: row[col].replace(old, new)
                for col in ("question", "answer", "content", "section_heading")
                if row.get(col) and old in row[col]
            }
            if not payload:
                continue
            if _ui_owned(row):
                _skip_ui(row, "REPLACE")
                continue
            if dry_run:
                logger.info("WOULD REPLACE %r -> %r in row %s", old, new, row["id"][:8])
                changed += 1
                continue
            text = payload.get("content") or row.get("content")
            if not text:
                question = payload.get("question") or row.get("question") or ""
                answer = payload.get("answer") or row.get("answer") or ""
                text = f"{question}\n{answer}".strip()
            if text:
                payload["embedding"] = await embed_query(text)
            await db.update(KB_TABLE, payload, id=row["id"])
            logger.info(
                "REPLACED %r -> %r in row %s (%s)",
                old, new, row["id"][:8], sorted(k for k in payload if k != "embedding"),
            )
            changed += 1
    return changed


_RELOCATED: dict[str, str] = {
    u["where"]["question"]: u["set"]["service_type"]
    for u in UPDATES
    if "service_type" in u["set"]
}


async def _existing_shape() -> tuple[set[str], str | None]:
    """Confirm the live column set and namespace instead of assuming them."""
    sample = await db.select_one(KB_TABLE, "*", is_active=True)
    if not sample:
        raise SystemExit(
            f"{KB_TABLE} returned no active row — refusing to write into a table "
            "whose shape I cannot confirm."
        )
    return set(sample.keys()), sample.get("namespace")


async def main(dry_run: bool) -> None:
    columns, namespace = await _existing_shape()
    logger.info("%s has %d columns; namespace=%r", KB_TABLE, len(columns), namespace)

    required = {"question", "answer", "service_type", "nationality", "embedding"}
    missing = required - columns
    if missing:
        raise SystemExit(f"{KB_TABLE} is missing expected column(s): {sorted(missing)}")

    written = skipped = 0
    for row in ROWS:
        already = await db.select_one(
            KB_TABLE, "id,question,metadata",
            question=row["question"], service_type=row["service_type"],
        )
        # A row this script later RELOCATES is no longer where ROWS says it is,
        # and the skip check keys on question + service_type. Live, 2026-09-08:
        # the second run of this script re-inserted all eight relocated rows as
        # duplicates, because they had moved to 'general' and so did not match
        # the 'new_hiring' the ROWS entry still declares. Look where the row
        # was MOVED to as well, or "idempotent" holds for exactly one run.
        if not already and row["question"] in _RELOCATED:
            already = await db.select_one(
                KB_TABLE, "id,question,metadata",
                question=row["question"],
                service_type=_RELOCATED[row["question"]],
            )
        if already and _ui_owned(already):
            _skip_ui(already, "INSERT")
            skipped += 1
            continue
        if already:
            logger.info("SKIP  (already present) %s", row["question"])
            skipped += 1
            continue

        payload: dict[str, Any] = {
            "namespace": namespace,
            "service_type": row["service_type"],
            # Almost every row is written for anyone. A row addressed to ONE
            # side of the desk says so: contact_type narrows the search to
            # rows for this audience plus the 'all' bucket, so an 'employer'
            # row is invisible to a candidate. See the transfer checklist.
            "contact_type": row.get("contact_type", "all"),
            "nationality": row["nationality"],
            "chunk_type": "qa_pair",
            "question": row["question"],
            "answer": row["answer"],
            "content": f"{row['question']}\n{row['answer']}",
            "source_document": SOURCE_DOCUMENT,
            "section_heading": row["section_heading"],
            "is_active": True,
            "metadata": {OWNER_KEY: LOADER_OWNER},
        }
        # Only send columns the table actually has.
        payload = {k: v for k, v in payload.items() if k in columns}

        if dry_run:
            logger.info(
                "WOULD WRITE  service=%s nat=%s  %s",
                row["service_type"],
                row["nationality"],
                row["question"],
            )
            written += 1
            continue

        # Embedded on the question+answer together: clients ask the question,
        # but the figures that make the row worth retrieving are in the answer.
        payload["embedding"] = await embed_query(payload["content"])
        await db.insert(KB_TABLE, payload)
        logger.info("WROTE  service=%s nat=%s", row["service_type"], row["nationality"])
        written += 1

    # Corrections come after the inserts, so a row added this run can also be
    # corrected this run if it ever needs to be.
    updated = 0
    for row in UPDATES:
        where, changes = row["where"], row["set"]
        # Fetch every column the entry sets, or the "already correct" test
        # below compares against a column that was never read. Found
        # 2026-09-24: the 2026-09-22 transfer-cost entry sets contact_type and
        # section_heading, neither was selected, both read as blank, and so a
        # row that was already correct was rewritten and re-embedded on every
        # run - the script stopped being idempotent without anyone seeing it.
        columns = {"id", "question", "answer", "service_type", "metadata", *changes}
        existing = await db.select_one(KB_TABLE, ",".join(sorted(columns)), **where)

        if not existing and "service_type" in changes:
            # Already moved on an earlier run. Look for it where it now lives
            # rather than reporting a missing target every time.
            moved = {**where, "service_type": changes["service_type"]}
            if await db.select_one(KB_TABLE, "id", **moved):
                logger.info("SKIP  (already applied) %s", where["question"])
                continue
        if not existing:
            logger.warning("UPDATE target missing: %s", where["question"])
            continue
        if _ui_owned(existing):
            _skip_ui(existing, "UPDATE")
            continue
        if all((existing.get(k) or "") == v for k, v in changes.items()):
            logger.info("SKIP  (already correct) %s", where["question"])
            continue
        if dry_run:
            logger.info(
                "WOULD UPDATE  %s -> %s  (%s)",
                where["question"], sorted(changes), row["reason"],
            )
            updated += 1
            continue

        payload = dict(changes)
        if "answer" in changes:
            # Re-embedded on the new text, or the row is still retrieved on its
            # old wording and then answers with the new - or is not retrieved
            # at all for the question it now answers.
            content = f"{existing['question']}\n{changes['answer']}"
            payload["content"] = content
            payload["embedding"] = await embed_query(content)
        await db.update(KB_TABLE, payload, id=existing["id"])
        logger.info("UPDATED  %s -> %s  (%s)", where["question"], sorted(changes), row["reason"])
        updated += 1

    replaced = await _apply_text_replacements(dry_run)
    retired = await _retire_superseded(dry_run)

    verb = "would write" if dry_run else "wrote"
    logger.info(
        "Text replacements: %d row edit(s); %d row(s) retired.", replaced, retired,
    )
    logger.info("UI-owned rows skipped: %d", len(_ui_skipped))
    logger.info(
        "Done — %s %d row(s), skipped %d already present, %s %d row(s).",
        verb, written, skipped,
        "would correct" if dry_run else "corrected", updated,
    )
    if not dry_run and written:
        logger.info(
            "Now run:  python scripts/check_retrieval.py   "
            "and confirm a passport/transfer question retrieves these."
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="show what would be written without touching the database",
    )
    parser.add_argument(
        "--expect-ref",
        help="the Supabase project ref this run is allowed to write to "
             "(required unless --dry-run); the run stops if it is connected "
             "to any other project",
    )
    args = parser.parse_args()
    from scripts.target_guard import require_ref, rest_ref

    if args.dry_run:
        print(f"[target] dry run against SUPABASE_URL ref = {rest_ref()}", flush=True)
    else:
        if not args.expect_ref:
            parser.error("--expect-ref <project ref> is required unless --dry-run")
        require_ref(args.expect_ref)
    asyncio.run(main(args.dry_run))
