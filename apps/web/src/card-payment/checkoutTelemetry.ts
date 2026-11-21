export type CheckoutFact = "page_shown" | "billing_completed" | "payment_method_completed" | "submit" | "result_shown";

export interface CheckoutObservation {
  name: CheckoutFact | "browser_sample" | "browser_report";
  event_id: string;
  document_id: string;
  attempt_id?: string;
  revision?: number;
  observed_at_ms?: number;
  billing_country?: string;
  sample?: {
    operation: "submit_request" | "status_request";
    duration_ms: number;
    time_origin_ms?: number;
    resource_timing?: Record<string, number>;
  };
  report?: { effectiveDirective: string; documentURL: string; blockedURL: string; disposition: "report" | "enforce" };
}

type Publisher = (events: CheckoutObservation[]) => Promise<boolean>;
let browserDocumentId: string | undefined;
const clients = new Map<string, CheckoutTelemetryClient>();

export function checkoutTelemetryForOrder(orderId: string): CheckoutTelemetryClient {
  let client = clients.get(orderId);
  if (!client) {
    if (clients.size >= 64) clients.delete(clients.keys().next().value!);
    client = new CheckoutTelemetryClient(orderId);
    clients.set(orderId, client);
  }
  return client;
}

function uuid(): string {
  return globalThis.crypto.randomUUID();
}

/** Observes this app only: no card, billing, token or Stripe iframe data enters it. */
export class CheckoutTelemetryClient {
  readonly documentId: string;
  private attemptId = "";
  private queue: CheckoutObservation[] = [];
  private sending = false;
  private seen = new Set<string>();
  private completion = { billing_completed: false, payment_method_completed: false };
  private revisions = { billing_completed: 0, payment_method_completed: 0 };
  private readonly publish: Publisher;

  constructor(private readonly orderId: string, options: {
    publish?: Publisher; documentId?: string; now?: () => number;
  } = {}) {
    this.documentId = options.documentId || (browserDocumentId ||= uuid());
    this.now = options.now || (() => performance.now());
    this.publish = options.publish || (async (events) => {
      const response = await fetch(`/api/orders/${encodeURIComponent(this.orderId)}/checkout-telemetry`, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ events }), keepalive: true,
        signal: AbortSignal.timeout(3000),
      });
      return response.ok;
    });
  }

  private readonly now: () => number;

  private enqueue(observation: Omit<CheckoutObservation, "event_id" | "document_id">): void {
    try {
      const event: CheckoutObservation = { ...observation, event_id: uuid(), document_id: this.documentId, observed_at_ms: Date.now() };
      if (this.attemptId) event.attempt_id = this.attemptId;
      if (this.queue.length >= 64) this.queue.shift();
      this.queue.push(event);
      queueMicrotask(() => { void this.flush(); });
    } catch {
      // Telemetry has no control over submitting or retrying a payment.
    }
  }

  fact(name: CheckoutFact): void {
    const key = `${name}:${name === "submit" || name === "result_shown" ? this.attemptId : this.documentId}`;
    if (this.seen.has(key)) return;
    this.seen.add(key);
    this.enqueue({ name });
  }

  completed(cardValid: boolean, billingValid: boolean, billingCountry?: string): void {
    for (const [name, valid] of [["payment_method_completed", cardValid], ["billing_completed", billingValid]] as const) {
      if (valid && !this.completion[name]) {
        this.revisions[name] += 1;
        this.enqueue({ name, revision: this.revisions[name],
          ...(name === "billing_completed" && /^[A-Z]{2}$/.test(billingCountry || "") ? { billing_country: billingCountry } : {}),
        });
      }
      this.completion[name] = valid;
    }
  }

  continueAttempt(): { attempt_id: string; document_id: string } {
    if (!this.attemptId) this.attemptId = uuid();
    return { attempt_id: this.attemptId, document_id: this.documentId };
  }

  beginAttempt(): { attempt_id: string; document_id: string } {
    this.attemptId = uuid();
    return { attempt_id: this.attemptId, document_id: this.documentId };
  }

  associateAttempt(attemptId?: string): void {
    if (attemptId) this.attemptId = attemptId;
  }

  async measured<T>(operation: "submit_request" | "status_request", action: () => Promise<T>): Promise<T> {
    const start = this.now();
    try {
      return await action();
    } finally {
      const sample: NonNullable<CheckoutObservation["sample"]> = {
        operation, duration_ms: Math.max(0, this.now() - start),
      };
      try {
        if (typeof window !== "undefined") {
          const url = new URL(`/api/orders/${encodeURIComponent(this.orderId)}/bind-and-pay-protocol`, window.location.origin).href;
          const entries = performance.getEntriesByName(url, "resource") as PerformanceResourceTiming[];
          const entry = [...entries].reverse().find((item) => item.startTime >= start);
          if (entry) {
            const keys = ["startTime", "duration", "fetchStart", "domainLookupStart", "domainLookupEnd", "connectStart",
              "secureConnectionStart", "connectEnd", "requestStart", "responseStart", "responseEnd", "redirectStart", "redirectEnd"] as const;
            sample.time_origin_ms = performance.timeOrigin;
            sample.resource_timing = Object.fromEntries(keys.filter((key) => Number.isFinite(entry[key])).map((key) => [key, entry[key]]));
          }
        }
        this.enqueue({ name: "browser_sample", sample });
      } catch {
        // Missing browser performance entries do not become invented samples.
      }
    }
  }

  observeBrowserReports(): () => void {
    if (typeof window === "undefined") return () => {};
    const listener = (event: SecurityPolicyViolationEvent) => {
      this.enqueue({ name: "browser_report", report: {
        effectiveDirective: event.effectiveDirective, documentURL: event.documentURI,
        blockedURL: event.blockedURI, disposition: event.disposition === "enforce" ? "enforce" : "report",
      } });
    };
    window.addEventListener("securitypolicyviolation", listener);
    return () => window.removeEventListener("securitypolicyviolation", listener);
  }

  async flush(): Promise<void> {
    if (this.sending || this.queue.length === 0) return;
    this.sending = true;
    const batch = this.queue.slice(0, 32);
    let accepted = false;
    try {
      accepted = await this.publish(batch);
      if (accepted) {
        const ids = new Set(batch.map((event) => event.event_id));
        this.queue = this.queue.filter((event) => !ids.has(event.event_id));
      }
    } catch {
      // Keep IDs for a later retry; never retry the financial action here.
    } finally {
      this.sending = false;
      if (accepted && this.queue.length) queueMicrotask(() => { void this.flush(); });
    }
  }
}
