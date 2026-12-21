/** The monitoring API's shapes (docs/MONITOR_API.md in the chatbot repository). */

export type Status = {
  now: string;
  version: string;
  environment: string;
  model: string;
  model_pinned: boolean;
  checks: { database: boolean; whapi_channel: boolean; checkpointer_durable: boolean };
  gate_enabled: boolean;
  events_enabled: boolean;
  last_inbound_at: string | null;
  last_bot_reply_at: string | null;
  last_startup_at: string | null;
  last_startup: { version?: string; model?: string; environment?: string };
  open_complaints: Record<'P1' | 'P2' | 'P3' | 'P4', number>;
  error?: string;
};

export type Summary = {
  day?: string;
  start: string;
  end: string;
  conversations: number;
  bot_replies: number;
  intakes_started: Record<string, number>;
  intakes_completed: Record<string, number>;
  tickets_by_service: Record<string, number>;
  complaints: Record<'P1' | 'P2' | 'P3' | 'P4', number>;
  confirm_lists: number;
  confirm_dropoffs: number;
  handovers: Record<string, number>;
  bot_errors: number;
  failed_sends: number;
  events: Record<string, number>;
  reply_seconds_avg: number | null;
  reply_seconds_median: number | null;
  replies_measured: number;
};

export type BotEvent = {
  id: string;
  at: string;
  type: string;
  conversation_id: number | null;
  ticket_ref: string | null;
  level: string | null;
  reason: string | null;
  details: Record<string, unknown>;
};

export type EventsResponse = { hours: number; type: string | null; count: number; events: BotEvent[] };

export type TrendPoint = {
  day: string;
  conversations: number;
  bot_replies: number;
  tickets: number;
  complaints: number;
  bot_errors: number;
  handovers: number;
};

export type Trends = { days: number; start: string; end: string; series: TrendPoint[]; events: Record<string, number> };

export type Complaint = {
  ticket_ref: string;
  level: string;
  priority: string;
  status: string;
  workflow_status: string | null;
  created_at: string;
  complaint_type: string | null;
  safe_status: string | null;
  conversation_id: number;
};

export type ComplaintsResponse = { days: number; count: number; complaints: Complaint[] };

export type ReviewChat = {
  conversation_id: number;
  kind: string;
  service_type: string | null;
  tickets: { ticket_ref: string; service_type: string[]; complaint_level: string | null; status: string }[];
  handovers: string[];
  messages: { who: string; at: string | null; text: string }[];
};

export type ReviewSample = {
  start: string;
  end: string;
  total_chats: number;
  buckets: Record<string, number>;
  checklist: string[];
  chats: ReviewChat[];
};

export type ApprovalEntry = {
  line: number;
  section: string;
  status: 'pending' | 'approved';
  switches: string[];
  wording: string[];
  excerpt: string;
};

export type Approvals = { pending: number; approved: number; entries: ApprovalEntry[] };

export const FAILURE_TYPES = new Set(['send_failed', 'bot_error', 'complaint_p1', 'health_fail']);
