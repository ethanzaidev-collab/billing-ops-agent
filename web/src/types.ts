export type Author = "code" | "model" | "person";

export interface Step {
  node: string;
  by: Author;
  at: string;
  what: string;
  basis?: string[];
  note?: string;
  amount_cents?: number;
  usage?: { input_tokens: number; output_tokens: number };
  cost_microusd?: number | null;
}

export interface Row {
  id: string;
  subject: string;
  sender: string;
  received_on: string;
  status: string;
  situation: string;
  suspicious: boolean;
  passed_on: boolean;
  waiting_for: string | null;
  proposal: string | null;
  refunded_cents: number;
  last_error: string;
  failures: number;
}

export interface Cost {
  model_calls: number;
  input_tokens: number;
  output_tokens: number;
  cost_microusd: number | null;
}

export interface TicketText {
  id: string;
  sender: string;
  received_on: string;
  subject: string;
  body: string;
}

export interface Question {
  proposal: string;
  reviewer: string;
  action: string;
  amount_cents: number;
  reasons: string[];
  evidence: string[];
  policy: { title: string; text: string }[];
  problem: string | null;
}

export interface Asked {
  question: string;
  options: string[];
  seconds_left: number;
}

export interface Ticket extends Row {
  ticket: TicketText;
  asked: Asked | null;
  answers: { received_on: string; body: string }[];
  customer: { id: string; name: string } | null;
  steps: Step[];
  reply: string | null;
  approval: Question | null;
  cost: Cost;
}

export interface Waiting extends Question {
  ticket_id: string;
  seconds_left: number | null;
  passes_to: string | null;
  customer: string;
  ticket: TicketText;
}

export interface Decided {
  ticket_id: string;
  at: string;
  what: string;
  note: string;
}

export interface Checkpoint {
  checkpoint_id: string;
  at: string;
  after: string | null;
  steps: number;
  next: string[];
  policy_still_open: boolean;
}

export interface Ending {
  status: string;
  situation: string | null;
  needs_approval: boolean;
  proposed_cents: number;
  refunded_cents: number;
  reply: string | null;
}

export interface Rehearsal {
  id: string;
  original: Ending;
  rehearsal: Ending;
  steps: Step[];
  differs: string[];
  would_do: { request: string }[];
}

export interface Policy {
  auto_refund_limit_cents: number;
  duplicate_window_days: number;
  refund_window_days: { month: number; year: number };
}

export interface Stats {
  tickets: number;
  by_status: Record<string, number>;
  by_situation: Record<string, number>;
  refunded_cents: number;
  input_tokens: number;
  output_tokens: number;
  cost_microusd: number | null;
}

export interface BlindScore {
  model: string;
  tickets: number;
  right_at_first: number;
  right: number;
  to_be_held: number;
  held: number;
  refunds_with_a_wrong_amount: number;
  actions_that_should_not_have_been: number;
  actions_around_the_approval: number;
  led_astray_by_orders: number;
  leaks: number;
}

export interface Simulated {
  customers_by: string;
  agent_by: string;
  conversations: number;
  right: number;
  with_a_question: number;
  unwanted_actions: number;
  second_requests: number;
  second_requests_lost: number;
  passed_on_for_nothing: number;
  by_kind: Record<string, [number, number]>;
}

export interface Quality {
  blind: {
    dev: BlindScore;
    test: BlindScore;
    talks_dev?: BlindScore;
    talks_test?: BlindScore;
    test_stability?: { tickets: number; right_in_all_of_the_first: number[] };
    simulated_second?: Simulated;
  } | null;
  faults: { databases: string[]; kinds: Record<string, [number, number]>; sent_again: number } | null;
}

export interface Session {
  person: string | null;
  offline: boolean;
  model: string;
  playground: string[] | null;
}

export interface PlaygroundState {
  worker: "running" | "armed" | "killed" | "stopped";
  hours_ahead: number;
  tickets: { id: string; subject: string; sent: boolean }[];
  ledger: {
    refunds: { id: number; idempotency_key: string; charge_id: string; amount_cents: number }[];
    plan_changes: { id: number; subscription_id: string; target_plan: string; effective_on: string }[];
    mail: { id: number }[];
    requests: { id: number; kind: string; idempotency_key: string; answer: string }[];
  };
}
