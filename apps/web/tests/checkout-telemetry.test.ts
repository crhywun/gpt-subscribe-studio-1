import assert from "node:assert/strict";
import test from "node:test";
import { CheckoutTelemetryClient, type CheckoutObservation } from "../src/card-payment/checkoutTelemetry";

const documentId = "12345678-1234-4234-8234-123456789abc";

test("telemetry deduplicates page actions and observes completion transitions without field contents", async () => {
  const sent: CheckoutObservation[] = [];
  const client = new CheckoutTelemetryClient("order", { documentId, publish: async (events) => { sent.push(...events); return true; } });
  client.fact("page_shown"); client.fact("page_shown");
  client.completed(true, true); client.completed(true, true);
  await client.flush();
  assert.deepEqual(sent.map((event) => event.name), ["page_shown", "payment_method_completed", "billing_completed"]);
  assert.equal(new Set(sent.map((event) => event.event_id)).size, sent.length);
  assert.ok(sent.every((event) => event.document_id === documentId));
  assert.ok(!JSON.stringify(sent).includes('"card"'));
  client.completed(false, true); client.completed(true, true);
  await client.flush();
  assert.equal(sent.at(-1)?.revision, 2);
});

test("query timing does not create a new submission or change the original attempt", async () => {
  const sent: CheckoutObservation[] = [];
  const times = [10, 22.5];
  const client = new CheckoutTelemetryClient("order", { documentId, now: () => times.shift()!,
    publish: async (events) => { sent.push(...events); return true; } });
  const ids = client.beginAttempt();
  client.fact("submit");
  assert.equal(await client.measured("status_request", async () => "pending"), "pending");
  await client.flush();
  assert.equal(sent.filter((event) => event.name === "submit").length, 1);
  const sample = sent.find((event) => event.name === "browser_sample")!;
  assert.equal(sample.sample?.duration_ms, 12.5);
  assert.equal(sample.attempt_id, ids.attempt_id);
  assert.equal(sample.sample?.resource_timing, undefined);
});

test("failed telemetry delivery retains the same event IDs and never invokes a payment", async () => {
  const attempts: CheckoutObservation[][] = [];
  let success = false;
  const client = new CheckoutTelemetryClient("order", { documentId,
    publish: async (events) => { attempts.push(events); return success; } });
  client.fact("page_shown");
  await client.flush();
  success = true;
  await client.flush();
  assert.equal(attempts.length, 2);
  assert.equal(attempts[0][0].event_id, attempts[1][0].event_id);
});

test("explicit continuation retains the original attempt and submission event", async () => {
  const sent: CheckoutObservation[] = [];
  const client = new CheckoutTelemetryClient("order", { documentId,
    publish: async (events) => { sent.push(...events); return true; } });
  const first = client.beginAttempt();
  client.fact("submit");
  assert.deepEqual(client.continueAttempt(), first);
  client.fact("submit");
  await client.flush();
  assert.equal(sent.filter((event) => event.name === "submit").length, 1);
});

test("transport failure remains the original failure and produces a measured browser sample", async () => {
  const sent: CheckoutObservation[] = [];
  const client = new CheckoutTelemetryClient("order", { documentId,
    publish: async (events) => { sent.push(...events); return true; } });
  const original = new Error("payment request pending");
  await assert.rejects(client.measured("submit_request", async () => { throw original; }), (error) => error === original);
  await client.flush();
  assert.equal(sent.filter((event) => event.name === "browser_sample").length, 1);
  assert.equal(sent.filter((event) => event.name === "result_shown").length, 0);
});
