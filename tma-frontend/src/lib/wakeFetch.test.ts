// Plain node + esbuild test (see package.json `npm test`).
import { makeWakeFetch, WAKE_DELAYS_MS } from "./wakeFetch";

let failures = 0;
const pending: Promise<void>[] = [];
function test(name: string, fn: () => Promise<void>) {
  pending.push(fn().then(
    () => { console.log(`ok - ${name}`); },
    (error) => { failures += 1; console.error(`FAIL - ${name}`); console.error(error); },
  ));
}
function equal(actual: unknown, expected: unknown, message?: string) {
  if (actual !== expected) throw new Error(message ?? `expected ${JSON.stringify(expected)}, got ${JSON.stringify(actual)}`);
}

function res(status: number, type = "application/json", body = "{}"): Response {
  return new Response(status === 204 ? null : body, { status, headers: { "content-type": type } });
}

// A fake fetch that plays a fixed script of outcomes, one per call.
function scripted(steps: Array<Response | Error>) {
  const calls: Array<{ url: string; method: string }> = [];
  const fetchImpl = async (url: string, init?: RequestInit) => {
    calls.push({ url, method: (init?.method ?? "GET").toUpperCase() });
    const step = steps[Math.min(calls.length - 1, steps.length - 1)];
    if (step instanceof Error) throw step;
    return step;
  };
  const slept: number[] = [];
  const sleep = async (ms: number) => { slept.push(ms); };
  return { calls, slept, fetchImpl, sleep };
}

test("an awake server answers once, with no wait and no retry", async () => {
  const s = scripted([res(200)]);
  const r = await makeWakeFetch(s)("/api/fcc/overview");
  equal(r.status, 200);
  equal(s.calls.length, 1);
  equal(s.slept.length, 0);
});

test("GET waits through network errors and Render's 502 until the server wakes", async () => {
  const s = scripted([new TypeError("Failed to fetch"), res(502, "text/html", "<html>"), res(200)]);
  const r = await makeWakeFetch(s)("/api/fcc/overview");
  equal(r.status, 200);
  equal(s.calls.length, 3);
  equal(s.slept.join(), "1000,2000");
});

test("GET retries Render's HTML loading page on an /api/ path", async () => {
  const s = scripted([res(200, "text/html; charset=utf-8", "<html>loading</html>"), res(200)]);
  const r = await makeWakeFetch(s)("https://example.test/api/tasks");
  equal(r.headers.get("content-type"), "application/json");
  equal(s.calls.length, 2);
});

test("POST is never re-sent after a network error, since it may already have run", async () => {
  const s = scripted([new TypeError("Failed to fetch"), res(200)]);
  let thrown = false;
  try { await makeWakeFetch(s)("/api/tasks/rec1", { method: "POST", body: "{}" }); } catch { thrown = true; }
  equal(thrown, true);
  equal(s.calls.length, 1);
});

test("POST is re-sent after a non-JSON 503 from the gateway, since the app never saw it", async () => {
  const s = scripted([res(503, "text/plain", "Service Unavailable"), res(200)]);
  const r = await makeWakeFetch(s)("/api/tasks/rec1", { method: "PATCH", body: "{}" });
  equal(r.status, 200);
  equal(s.calls.length, 2);
  equal(s.calls[1].method, "PATCH");
});

test("the app's own JSON 502/503 (Airtable down, busy) come back unchanged", async () => {
  for (const status of [502, 503]) {
    const s = scripted([res(status, "application/json", '{"error":"busy"}'), res(200)]);
    const r = await makeWakeFetch(s)("/api/fcc/forecast");
    equal(r.status, status);
    equal(s.calls.length, 1);
  }
});

test("4xx and 500 are returned as they are, with no retry", async () => {
  for (const status of [401, 403, 404, 500]) {
    const s = scripted([res(status, "text/html", "<html>"), res(200)]);
    const r = await makeWakeFetch(s)("/api/tasks");
    equal(r.status, status);
    equal(s.calls.length, 1);
  }
});

test("HTML on a POST is not treated as a loading page", async () => {
  const s = scripted([res(200, "text/html", "<html>"), res(200)]);
  await makeWakeFetch(s)("/api/tasks", { method: "POST" });
  equal(s.calls.length, 1);
});

test("it gives up after the last wait and returns the last answer", async () => {
  const s = scripted([res(503, "text/html", "<html>")]);
  const r = await makeWakeFetch(s)("/api/tasks");
  equal(r.status, 503);
  equal(s.calls.length, WAKE_DELAYS_MS.length + 1);
  equal(s.slept.reduce((a, b) => a + b, 0), WAKE_DELAYS_MS.reduce((a, b) => a + b, 0));
});

test("it gives up on a GET that keeps failing in the network and re-throws", async () => {
  const s = scripted([new TypeError("Failed to fetch")]);
  let thrown = false;
  try { await makeWakeFetch(s)("/api/tasks"); } catch { thrown = true; }
  equal(thrown, true);
  equal(s.calls.length, WAKE_DELAYS_MS.length + 1);
});

test("the total wait covers Render's roughly one-minute wake-up", async () => {
  const total = WAKE_DELAYS_MS.reduce((a, b) => a + b, 0);
  equal(total >= 60000 && total <= 120000, true, `total wait ${total}ms`);
});

// An unhandled rejection makes node exit non-zero, like the sync tests' top-level throw.
void Promise.all(pending).then(() => {
  if (failures > 0) throw new Error(`${failures} test(s) failed`);
});
