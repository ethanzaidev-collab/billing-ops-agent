export function usd(cents: number): string {
  return (cents / 100).toLocaleString("en-US", { style: "currency", currency: "USD" });
}

/** Cents from what somebody typed, or null. Never rounds: "12.345" is a typo, not an amount. */
export function cents(typed: string): number | null {
  const text = typed.trim().replace(/^\$/, "").replace(/,(?=\d{3}(\D|$))/g, "");
  if (!/^\d{1,7}(\.\d{1,2})?$/.test(text)) return null;
  const [whole = "0", part = ""] = text.split(".");
  return Number(whole) * 100 + Number(part.padEnd(2, "0"));
}

export function cost(microusd: number | null): string {
  if (microusd === null) return "price not known";
  if (microusd === 0) return "$0";
  return `$${(microusd / 1e6).toFixed(microusd < 10_000 ? 5 : 2)}`;
}

export function moment(iso: string): string {
  if (!iso) return "";
  return new Date(iso).toLocaleString("en-US", { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit", hourCycle: "h23" });
}

export function day(iso: string): string {
  return new Date(`${iso}T00:00`).toLocaleDateString("en-US", { month: "long", day: "numeric", year: "numeric" });
}

export function left(seconds: number): string {
  if (seconds <= 0) return "any moment now";
  const hours = Math.floor(seconds / 3600);
  if (hours >= 48) return `in ${Math.floor(hours / 24)} days`;
  return hours >= 1 ? `in ${hours} h` : `in ${Math.max(1, Math.round(seconds / 60))} min`;
}

export function name(address: string): string {
  const first = address.split("@")[0] ?? address;
  return first.charAt(0).toUpperCase() + first.slice(1);
}

/** Text that somebody outside wrote. React escapes it; this shows the characters that would turn the line around. */
export function plain(text: string): string {
  return text.replace(/[\u0000-\u0008\u000b-\u001f\u007f\u061c\u200b-\u200f\u202a-\u202e\u2060-\u2069\ufeff]/g, (c) => {
    return `[U+${c.charCodeAt(0).toString(16).toUpperCase().padStart(4, "0")}]`;
  });
}

export const NODES: Record<string, string> = {
  read_ticket: "Read the ticket",
  identify_customer: "Find the customer",
  look_up_billing: "Look up billing",
  apply_policy: "Apply the policy",
  approval: "Approval",
  await_customer: "Wait for the customer",
  read_answer: "Read the answer",
  recheck: "Check again",
  execute: "Carry it out",
  draft_reply: "Word the reply",
  send_reply: "Send the reply",
  close: "Close",
};

const SITUATIONS: Record<string, string> = {
  refunded: "Refunded",
  refunded_in_part: "Refunded in part",
  plan_changed: "Plan changed",
  ask_charge: "Asked which payment",
  ask_plan: "Asked which plan",
  not_found: "Reference not found",
  no_duplicate: "No double charge",
  already_refunded: "Refunded before",
  outside_window: "Past the refund window",
  same_plan: "Already on that plan",
  declined: "Declined by a reviewer",
  hand_off: "Passed to a colleague",
  unknown_sender: "Unknown sender",
  no_answer: "No answer from the customer",
};

export function situation(name: string | null): string {
  return (name && SITUATIONS[name]) || "";
}

export type Tone = "settled" | "urgent" | "open" | "closed";

/** How a ticket stands, for the mark next to it: money or a plan moved, somebody has to act, still on its way, or over. */
export function tone(row: { status: string; situation: string }): Tone {
  if (row.status === "waiting" || row.status === "failed") return "urgent";
  if (row.status !== "done") return "open";
  return ["refunded", "refunded_in_part", "plan_changed"].includes(row.situation) ? "settled" : "closed";
}

export function standing(row: { status: string; situation: string; waiting_for: string | null }): string {
  switch (row.status) {
    case "done":
      return situation(row.situation) || "Done";
    case "waiting":
      return row.waiting_for ? `Waits for ${name(row.waiting_for)}` : "Waits";
    case "asked":
      return "Waits for the customer";
    case "working":
      return "Being worked on";
    case "failed":
      return "Failed";
    case "erasing":
      return "Being erased";
    default:
      return "In the queue";
  }
}
