/**
 * RESET_FULL_CLEAR_ENABLED: clear EVERY row linked to one number, in one
 * transaction.
 *
 * Why: Clear chat failed on a number whose lead had a matching-engine profile
 * (employer_match_profile_lead_id_fkey). The chat was cleared, the lead and its
 * matching data stayed, and the next test started with the old context. `leads`
 * has sixteen inbound foreign keys on production, all ON DELETE NO ACTION
 * (mapped read-only from pg_catalog on 2026-12-15), and the old per-table
 * blocker list knew three of them.
 *
 * The plan is data, not code: `full-clear-plan.json`, an identical copy of
 * `scripts/full_clear_plan.json`, which `scripts/reset_conversation.py` runs.
 * `scripts/selfcheck_reset_ui.py` fails if the two copies differ.
 *
 * Rules the plan follows (see its `_about`):
 *   - children first, everything in ONE transaction: all of it or none of it;
 *   - scoped to this number's conversation, its leads (matched on the last 8
 *     digits, as app/services/lead.py matches them) and its old thread;
 *   - a row that also belongs to something else (a case, an employer record, an
 *     invoice trail, another conversation) is never deleted: its link to this
 *     number is set to NULL, which only ever happens on a nullable column;
 *   - a lead held by a NOT NULL link to another conversation is left, with its
 *     whole subtree, and listed with the reason;
 *   - no table, constraint, cascade rule, role or grant is changed.
 */

import plan from './full-clear-plan.json';

export type Token = 'conv' | 'leads' | 'cleads' | 'thread' | 'tenant' | 'tail8' | 'new_thread';

export type ClearContext = {
  conv: number | null;
  thread: string | null;
  tenant: string;
  tail8: string;
  newThread: string | null;
};

type Step = {
  table: string;
  action: 'delete' | 'unlink' | 'update';
  where: string;
  column?: string;
  set?: string;
  shared?: boolean;
};

export type PlanItem = {
  table: string;
  action: Step['action'];
  column?: string;
  shared: boolean;
  count: number;
};

export type BlockedLead = { id: string; table: string; reason: string };

export type PlanSummary = {
  leadIds: string[];
  candidateLeadIds: string[];
  blocked: BlockedLead[];
  /** Only the steps that touch at least one row. */
  items: PlanItem[];
  /** Tables the plan names that this database does not have. */
  missingTables: string[];
};

export type ClearResult = PlanSummary & {
  /** table -> the rows as they were just before the step, for the JSON backup. */
  backup: { table: string; action: Step['action']; column?: string; rows: unknown[] }[];
};

/** The one thing both drivers (postgres.js, PGlite) have to provide. */
export type Query = (text: string, params: unknown[]) => Promise<Record<string, any>[]>;

const TOKEN = /(?<!:):(conv|leads|cleads|thread|tenant|tail8|new_thread)\b/g;

/** `:name` tokens to `$1..$n`, numbered in order of first use. */
export function compile(sql: string): { text: string; names: Token[] } {
  const names: Token[] = [];
  const text = sql.replace(TOKEN, (_m, name: Token) => {
    let index = names.indexOf(name);
    if (index === -1) {
      names.push(name);
      index = names.length - 1;
    }
    return `$${index + 1}`;
  });
  return { text, names };
}

/** A Postgres array literal: '{a,b}'. Ids are uuids read back from the database. */
function arrayLiteral(ids: string[]): string {
  for (const id of ids) {
    if (!/^[0-9a-f-]{36}$/i.test(id)) throw new Error(`not a uuid: ${id}`);
  }
  return `{${ids.join(',')}}`;
}

function bind(
  sql: string,
  ctx: ClearContext,
  leads: string[],
  cleads: string[],
): [string, unknown[]] {
  const { text, names } = compile(sql);
  const values: Record<Token, unknown> = {
    conv: ctx.conv,
    leads: arrayLiteral(leads),
    cleads: arrayLiteral(cleads),
    thread: ctx.thread,
    tenant: ctx.tenant,
    tail8: ctx.tail8,
    new_thread: ctx.newThread,
  };
  return [text, names.map((n) => values[n])];
}

function steps(): Step[] {
  return plan.steps as Step[];
}

/** Every table the plan names, for the table map and the self-check. */
export function planTables(): string[] {
  return [...new Set(steps().map((s) => s.table))];
}

async function exists(q: Query, table: string): Promise<boolean> {
  const rows = await q("SELECT to_regclass('public.' || $1) IS NOT NULL AS ok", [table]);
  return Boolean(rows[0]?.ok);
}

/**
 * Resolve the leads, drop the blocked ones, and count what each step touches.
 * Read-only: safe inside BEGIN READ ONLY.
 */
async function resolve(q: Query, ctx: ClearContext) {
  const present = new Map<string, boolean>();
  const has = async (t: string) => {
    if (!present.has(t)) present.set(t, await exists(q, t));
    return present.get(t)!;
  };

  const ids = async (sql: string, table: string): Promise<string[]> => {
    if (!(await has(table))) return [];
    const [text, params] = bind(sql, ctx, [], []);
    return (await q(text, params)).map((r) => String(Object.values(r)[0]));
  };
  let leads = ctx.tail8.length === 8 ? await ids(plan.resolve.leads, 'leads') : [];
  const cleads = ctx.tail8.length === 8 ? await ids(plan.resolve.cleads, 'leads_candidate') : [];

  const blocked: BlockedLead[] = [];
  for (const b of plan.blockers) {
    if (!leads.length || !(await has(b.table))) continue;
    const [text, params] = bind(b.sql, ctx, leads, cleads);
    for (const row of await q(text, params)) {
      const id = String(Object.values(row)[0]);
      if (!blocked.some((x) => x.id === id)) blocked.push({ id, table: b.table, reason: b.reason });
    }
  }
  leads = leads.filter((id) => !blocked.some((b) => b.id === id));

  const missingTables: string[] = [];
  for (const t of planTables()) if (!(await has(t))) missingTables.push(t);

  return { leads, cleads, blocked, missingTables, has };
}

export async function preparePlan(q: Query, ctx: ClearContext): Promise<PlanSummary> {
  const { leads, cleads, blocked, missingTables, has } = await resolve(q, ctx);
  const items: PlanItem[] = [];
  for (const step of steps()) {
    if (!(await has(step.table))) continue;
    const [text, params] = bind(
      `SELECT count(*)::int AS n FROM ${step.table} WHERE ${step.where}`,
      ctx,
      leads,
      cleads,
    );
    const n = Number((await q(text, params))[0]?.n ?? 0);
    if (n > 0) {
      items.push({ table: step.table, action: step.action, column: step.column, shared: Boolean(step.shared), count: n });
    }
  }
  return { leadIds: leads, candidateLeadIds: cleads, blocked, items, missingTables };
}

/**
 * Run the clear. MUST be called inside a transaction: any error propagates and
 * the caller's transaction rolls everything back.
 */
export async function runPlan(q: Query, ctx: ClearContext): Promise<ClearResult> {
  const { leads, cleads, blocked, missingTables, has } = await resolve(q, ctx);
  const items: PlanItem[] = [];
  const backup: ClearResult['backup'] = [];

  for (const step of steps()) {
    if (!(await has(step.table))) continue;
    const [selText, selParams] = bind(
      `SELECT to_jsonb(t) AS row FROM ${step.table} t WHERE ${step.where}`,
      ctx,
      leads,
      cleads,
    );
    const rows = (await q(selText, selParams)).map((r) => r.row);
    if (!rows.length) continue;

    let sql: string;
    if (step.action === 'delete') sql = `DELETE FROM ${step.table} WHERE ${step.where}`;
    else if (step.action === 'unlink') sql = `UPDATE ${step.table} SET ${step.column} = NULL WHERE ${step.where}`;
    else sql = `UPDATE ${step.table} SET ${step.set} WHERE ${step.where}`;
    const [text, params] = bind(sql, ctx, leads, cleads);
    await q(text, params);

    items.push({ table: step.table, action: step.action, column: step.column, shared: Boolean(step.shared), count: rows.length });
    backup.push({ table: step.table, action: step.action, column: step.column, rows });
  }
  return { leadIds: leads, candidateLeadIds: cleads, blocked, items, missingTables, backup };
}
