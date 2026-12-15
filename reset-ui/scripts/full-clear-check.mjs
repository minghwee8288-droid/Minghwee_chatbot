// Offline check of lib/fullClear.ts against REAL Postgres (PGlite, in-process,
// no network), on a schema whose foreign keys are the ones production has on
// every table the plan touches (mapped read-only from pg_catalog, 2026-12-15;
// all NO ACTION except where marked). Run by scripts/selfcheck_reset_ui.py:
//
//   node reset-ui/scripts/full-clear-check.mjs <compiled fullClear.js> <transcript.json>
//
// Prints one JSON line of results; writes the transcript of the clear for the
// Python twin (scripts/full_clear.py) to replay statement for statement.

import { createRequire } from 'node:module';
import { writeFileSync } from 'node:fs';
import { PGlite } from '@electric-sql/pglite';

const require = createRequire(import.meta.url);
const fc = require(process.argv[2]);
const transcriptPath = process.argv[3];

const DDL = `
create table wp_chat_conversations (id bigint primary key, customer_number text, bot_status text, status text,
  langgraph_thread_id text, intent text, service_type text, assignment_rule text, last_message_body text,
  last_bot_reply_at timestamptz, contact_type text, matched_employer_id uuid, matched_candidate_id uuid,
  matched_supplier_id uuid, matched_case_id uuid, updated_at timestamptz);
create table wp_chat_messages (id bigint primary key, conversation_id bigint not null references wp_chat_conversations(id) on delete cascade,
  reply_to_message_id bigint references wp_chat_messages(id) on delete set null, body text);
create table wp_chat_video_calls (id bigint primary key, conversation_id bigint not null references wp_chat_conversations(id),
  reminder_message_id bigint references wp_chat_messages(id));
create table wp_chat_summaries (conversation_id bigint primary key references wp_chat_conversations(id) on delete cascade, summary_text text);
create table leads (id uuid primary key, tenant_id uuid, phone text);
create table leads_candidate (id uuid primary key, tenant_id uuid, phone text);
create table leads_candidate_phones (id uuid primary key, lead_candidate_id uuid not null references leads_candidate(id));
create table cb_tickets (id uuid primary key, conversation_id bigint not null references wp_chat_conversations(id),
  created_lead_id uuid references leads(id));
create table cb_handovers (id uuid primary key, conversation_id bigint not null references wp_chat_conversations(id),
  ticket_id uuid references cb_tickets(id));
create table cb_checkpoints (thread_id text, checkpoint_id text);
create table cb_checkpoint_blobs (thread_id text, channel text, blob bytea);
create table cb_checkpoint_writes (thread_id text, task_id text);
create table cb_call_context (call_id uuid primary key, conversation_id bigint, match_status text, analysis jsonb,
  speakers jsonb, mentioned_at timestamptz);
create table employer_match_profile (id uuid primary key, case_id uuid, lead_id uuid references leads(id));
create table employer_match_requirements (id uuid primary key, employer_match_profile_id uuid not null references employer_match_profile(id));
create table match_runs (id uuid primary key, case_id uuid, lead_id uuid references leads(id));
create table match_results (id uuid primary key, match_run_id uuid not null references match_runs(id), candidate_id uuid);
create table match_ai_search (id uuid primary key, run_id uuid not null references match_runs(id));
create table match_run_ai_output (id uuid primary key, match_run_id uuid not null references match_runs(id));
create table case_requirements (id uuid primary key, case_id uuid, lead_id uuid references leads(id));
create table case_requirement_links (id uuid primary key, case_requirement_id uuid not null references case_requirements(id),
  case_id uuid, lead_id uuid references leads(id));
create table case_candidate_suggestions (id uuid primary key, case_id uuid, candidate_id uuid, lead_id uuid references leads(id));
create table candidate_profile_links (id uuid primary key, candidate_id uuid, employer_id uuid, lead_id uuid references leads(id));
create table interviews (id uuid primary key, case_id uuid, employer_id uuid, lead_id uuid references leads(id));
create table invoices (id uuid primary key, case_id uuid, lead_id uuid references leads(id));
create table invoice_lines (id uuid primary key, invoice_id uuid not null references invoices(id));
create table payments (id uuid primary key, invoice_id uuid not null references invoices(id), lead_id uuid references leads(id));
create table employer_service_requests (id uuid primary key, converted_lead_id uuid references leads(id));
create table lead_activities (id uuid primary key, lead_id uuid not null references leads(id));
create table lead_notes (id uuid primary key, lead_id uuid references leads(id), lead_candidate_id uuid references leads_candidate(id), lead_partner_id uuid);
create table wp_chat_call_logs (id bigint primary key, conversation_id bigint references wp_chat_conversations(id), lead_id uuid references leads(id));
create table wp_chat_lead_flags (id bigint primary key, lead_id uuid not null references leads(id), conversation_id bigint references wp_chat_conversations(id));
create table wp_chat_lead_parties (lead_id uuid primary key references leads(id),
  requester_conversation_id bigint references wp_chat_conversations(id) on delete set null,
  payer_conversation_id bigint references wp_chat_conversations(id) on delete set null);
`;

// u(n): a readable uuid. Number A = conversation 1, lead A1 (u(1)), blocked lead
// A2 (u(2)), candidate lead u(3). Number B = conversation 2, lead u(20).
const u = (n) => `00000000-0000-0000-0000-${String(n).padStart(12, '0')}`;
const T = u(999); // tenant
const A = '+6580000001'; // fictitious test numbers, not real ones
const B = '+6580000002';

const SEED = `
insert into wp_chat_conversations (id, customer_number, bot_status, langgraph_thread_id, contact_type) values
  (1, '6580000001', 'human_active', 'thread-a', 'employer'), (2, '6580000002', 'bot_active', 'thread-b', 'employer');
insert into wp_chat_messages values (11, 1, null, 'a1'), (12, 1, 11, 'a2'), (21, 2, null, 'b1'), (22, 2, 11, 'b replies to a');
insert into wp_chat_video_calls values (1, 2, 12), (2, 1, null);
insert into wp_chat_summaries values (1, 'summary of a'), (2, 'summary of b');
insert into leads values ('${u(1)}', '${T}', '+65 8000 0001'), ('${u(2)}', '${T}', '80000001'), ('${u(20)}', '${T}', '+6580000002'),
  ('${u(30)}', '${u(888)}', '+6580000001');
insert into leads_candidate values ('${u(3)}', '${T}', '6580000001'), ('${u(21)}', '${T}', '6580000002');
insert into leads_candidate_phones values ('${u(301)}', '${u(3)}'), ('${u(302)}', '${u(21)}');
insert into cb_tickets values ('${u(101)}', 1, '${u(1)}'), ('${u(102)}', 2, '${u(1)}'), ('${u(103)}', 2, '${u(20)}');
insert into cb_handovers values ('${u(111)}', 1, '${u(101)}'), ('${u(112)}', 2, '${u(101)}'), ('${u(113)}', 2, '${u(103)}');
insert into cb_checkpoints values ('thread-a', 'c1'), ('thread-b', 'c1');
insert into cb_checkpoint_blobs values ('thread-a', 'x', '\\x01'), ('thread-b', 'x', '\\x02');
insert into cb_checkpoint_writes values ('thread-a', 't'), ('thread-b', 't');
insert into cb_call_context values ('${u(121)}', 1, 'matched', '{"a":1}', '{}', now()), ('${u(122)}', 2, 'matched', '{"b":1}', '{}', now());
-- matching engine: A1 owns one profile + run; a second profile/run is shared with a case
insert into employer_match_profile values ('${u(201)}', null, '${u(1)}'), ('${u(202)}', '${u(700)}', '${u(1)}'),
  ('${u(203)}', null, '${u(2)}'), ('${u(204)}', null, '${u(20)}');
insert into employer_match_requirements values ('${u(211)}', '${u(201)}'), ('${u(212)}', '${u(202)}'), ('${u(213)}', '${u(203)}'), ('${u(214)}', '${u(204)}');
insert into match_runs values ('${u(221)}', null, '${u(1)}'), ('${u(222)}', '${u(700)}', '${u(1)}'), ('${u(224)}', null, '${u(20)}');
insert into match_results values ('${u(231)}', '${u(221)}', '${u(800)}'), ('${u(232)}', '${u(222)}', '${u(800)}'), ('${u(234)}', '${u(224)}', '${u(800)}');
insert into match_ai_search values ('${u(241)}', '${u(221)}'), ('${u(244)}', '${u(224)}');
insert into match_run_ai_output values ('${u(251)}', '${u(221)}'), ('${u(254)}', '${u(224)}');
insert into case_requirements values ('${u(261)}', null, '${u(1)}'), ('${u(262)}', '${u(700)}', '${u(1)}'), ('${u(264)}', null, '${u(20)}');
insert into case_requirement_links values ('${u(271)}', '${u(261)}', null, '${u(1)}'), ('${u(272)}', '${u(262)}', '${u(700)}', '${u(1)}'),
  ('${u(274)}', '${u(264)}', null, '${u(20)}');
insert into case_candidate_suggestions values ('${u(281)}', null, '${u(800)}', '${u(1)}'), ('${u(282)}', '${u(700)}', '${u(800)}', '${u(1)}');
insert into candidate_profile_links values ('${u(291)}', '${u(800)}', null, '${u(1)}'), ('${u(292)}', '${u(800)}', '${u(900)}', '${u(1)}');
insert into interviews values ('${u(311)}', null, null, '${u(1)}'), ('${u(312)}', null, '${u(900)}', '${u(1)}');
insert into invoices values ('${u(321)}', null, '${u(1)}'), ('${u(324)}', null, '${u(20)}');
insert into invoice_lines values ('${u(331)}', '${u(321)}');
insert into payments values ('${u(341)}', '${u(321)}', '${u(1)}');
insert into employer_service_requests values ('${u(351)}', '${u(1)}');
insert into lead_activities values ('${u(361)}', '${u(1)}'), ('${u(362)}', '${u(2)}'), ('${u(364)}', '${u(20)}');
insert into lead_notes values ('${u(371)}', '${u(1)}', null, null), ('${u(372)}', null, '${u(3)}', null),
  ('${u(373)}', '${u(1)}', '${u(21)}', null), ('${u(374)}', '${u(20)}', null, null);
insert into wp_chat_call_logs values (1, 1, '${u(1)}'), (2, 2, '${u(1)}'), (3, 2, '${u(20)}');
-- A2 is held by a lead flag on conversation 2 (NOT NULL lead_id): left in place
insert into wp_chat_lead_flags values (1, '${u(1)}', 1), (2, '${u(2)}', 2), (3, '${u(20)}', 2);
insert into wp_chat_lead_parties values ('${u(1)}', 1, null), ('${u(20)}', 2, 2);
`;

// Rows that link the two numbers to each other: changed (unlinked, or deleted
// as the OTHER number's row) by design, and asserted one by one in sharedKept.
const EXPECTED_ACROSS = {
  wp_chat_messages: [/"id":22[,}]/],
  wp_chat_video_calls: [/"id":1[,}]/],
  cb_tickets: [new RegExp(u(102))],
  cb_handovers: [new RegExp(u(112))],
  wp_chat_call_logs: [/"id":2[,}]/],
  lead_notes: [new RegExp(u(373))],
};

const TABLES = [...DDL.matchAll(/create table (\w+)/g)].map((m) => m[1]);

async function snapshot(db) {
  const out = {};
  for (const t of TABLES) {
    const { rows } = await db.query(`select to_jsonb(x) j from ${t} x`);
    out[t] = rows.map((r) => JSON.stringify(r.j)).sort();
  }
  return out;
}

async function fresh() {
  const db = new PGlite();
  await db.exec(DDL);
  await db.exec(SEED);
  return db;
}

const ctxFor = (conv, thread, phone) => ({
  conv, thread, tenant: T, tail8: phone.replace(/\D/g, '').slice(-8), newThread: 'thread-new',
});

const results = {};
const rec = [];
const q = (tx, log) => async (text, params) => {
  const { rows } = await tx.query(text, params);
  if (log) log.push({ text, params, rows: rows.map((r) => Object.values(r)) });
  return rows;
};

// 1. Preview, then the clear, for number A.
{
  const db = await fresh();
  const before = await snapshot(db);
  const preview = await fc.preparePlan(q(db), ctxFor(1, 'thread-a', A));
  const run = await db.transaction((tx) => fc.runPlan(q(tx, rec), ctxFor(1, 'thread-a', A)));
  const after = await snapshot(db);
  const counts = (s) => Object.fromEntries(s.items.map((i) => [`${i.table}:${i.action}:${i.column ?? ''}`, i.count]));
  results.previewEqualsRun = JSON.stringify(counts(preview)) === JSON.stringify(counts(run));
  results.blocked = run.blocked.map((b) => [b.id, b.table]);
  results.items = counts(run);
  results.backupTables = run.backup.length;

  const one = async (sql) => Number((await db.query(sql)).rows[0].n);
  // Nothing of A's remains (except shared rows, now unlinked, and the blocked lead A2).
  results.remainingA = {
    messages: await one(`select count(*)::int n from wp_chat_messages where conversation_id = 1`),
    tickets: await one(`select count(*)::int n from cb_tickets where conversation_id = 1`),
    handovers: await one(`select count(*)::int n from cb_handovers where conversation_id = 1`),
    summary: await one(`select count(*)::int n from wp_chat_summaries where conversation_id = 1`),
    checkpoints: await one(`select (select count(*) from cb_checkpoints where thread_id='thread-a') + (select count(*) from cb_checkpoint_blobs where thread_id='thread-a') + (select count(*) from cb_checkpoint_writes where thread_id='thread-a') n`),
    leadA1: await one(`select count(*)::int n from leads where id = '${u(1)}'`),
    candidateLead: await one(`select count(*)::int n from leads_candidate where id = '${u(3)}'`),
    matchProfileOwned: await one(`select count(*)::int n from employer_match_profile where id = '${u(201)}'`),
    matchRunOwned: await one(`select count(*)::int n from match_runs where id = '${u(221)}'`),
    anyRefToA1: await one(`select (select count(*) from cb_tickets where created_lead_id='${u(1)}') + (select count(*) from employer_match_profile where lead_id='${u(1)}') + (select count(*) from match_runs where lead_id='${u(1)}') + (select count(*) from case_requirements where lead_id='${u(1)}') + (select count(*) from case_requirement_links where lead_id='${u(1)}') + (select count(*) from interviews where lead_id='${u(1)}') + (select count(*) from invoices where lead_id='${u(1)}') + (select count(*) from payments where lead_id='${u(1)}') + (select count(*) from lead_notes where lead_id='${u(1)}') + (select count(*) from wp_chat_call_logs where lead_id='${u(1)}') + (select count(*) from employer_service_requests where converted_lead_id='${u(1)}') n`),
    callContextCleared: await one(`select count(*)::int n from cb_call_context where conversation_id = 1 and match_status = 'cleared' and analysis is null`),
    convHandedBack: await one(`select count(*)::int n from wp_chat_conversations where id = 1 and bot_status = 'bot_active' and langgraph_thread_id = 'thread-new' and contact_type is null`),
  };
  // Shared rows survive, unlinked.
  results.sharedKept = {
    profileOnCase: await one(`select count(*)::int n from employer_match_profile where id = '${u(202)}' and lead_id is null`),
    runOnCase: await one(`select count(*)::int n from match_runs where id = '${u(222)}' and lead_id is null`),
    resultOfSharedRun: await one(`select count(*)::int n from match_results where id = '${u(232)}'`),
    invoice: await one(`select count(*)::int n from invoices where id = '${u(321)}' and lead_id is null`),
    payment: await one(`select count(*)::int n from payments where id = '${u(341)}' and lead_id is null`),
    interviewWithEmployer: await one(`select count(*)::int n from interviews where id = '${u(312)}' and lead_id is null`),
    otherConvTicket: await one(`select count(*)::int n from cb_tickets where id = '${u(102)}' and created_lead_id is null`),
    otherConvHandover: await one(`select count(*)::int n from cb_handovers where id = '${u(112)}' and ticket_id is null`),
    videoCallOnB: await one(`select count(*)::int n from wp_chat_video_calls where id = 1 and reminder_message_id is null`),
    noteSharedWithB: await one(`select count(*)::int n from lead_notes where id = '${u(373)}' and lead_id is null`),
    otherTenantLead: await one(`select count(*)::int n from leads where id = '${u(30)}'`),
  };
  results.blockedLeadKept = {
    lead: await one(`select count(*)::int n from leads where id = '${u(2)}'`),
    profile: await one(`select count(*)::int n from employer_match_profile where id = '${u(203)}'`),
    activity: await one(`select count(*)::int n from lead_activities where id = '${u(362)}'`),
  };
  // Number B: every one of its rows untouched, apart from the links into A,
  // which are checked one by one above.
  const bOnly = (snap) => JSON.stringify(Object.fromEntries(Object.entries(snap).map(([t, rows]) =>
    [t, rows.filter((r) => (r.includes('"conversation_id":2') || r.includes(u(20)) || r.includes(u(21)) || r.includes('thread-b'))
      && !(EXPECTED_ACROSS[t] ?? []).some((re) => re.test(r)))])));
  results.numberBUntouched = bOnly(before) === bOnly(after);
  writeFileSync(transcriptPath, JSON.stringify({ ctx: ctxFor(1, 'thread-a', A), rec, items: run.items }));
}

// 2. A failure half way through rolls back everything.
{
  const db = await fresh();
  const before = await snapshot(db);
  let threw = false;
  try {
    await db.transaction((tx) =>
      fc.runPlan(async (text, params) => {
        if (/^DELETE FROM leads WHERE/.test(text)) throw new Error('injected failure');
        return (await tx.query(text, params)).rows;
      }, ctxFor(1, 'thread-a', A)),
    );
  } catch {
    threw = true;
  }
  results.rollback = threw && JSON.stringify(before) === JSON.stringify(await snapshot(db));
}

// 3. Clearing B leaves A alone (the reverse direction).
{
  const db = await fresh();
  const before = await snapshot(db);
  await db.transaction((tx) => fc.runPlan(q(tx), ctxFor(2, 'thread-b', B)));
  const after = await snapshot(db);
  const aRows = (snap) => JSON.stringify(Object.fromEntries(Object.entries(snap).map(([t, rows]) =>
    [t, rows.filter((r) => (r.includes('"conversation_id":1') || r.includes(u(1)) || r.includes('thread-a'))
      && !(EXPECTED_ACROSS[t] ?? []).some((re) => re.test(r)))])));
  results.numberAUntouched = aRows(before) === aRows(after);
}

console.log(JSON.stringify(results));
