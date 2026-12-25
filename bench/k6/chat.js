// Open-loop load for the regular (non-streaming) share of the traffic.
// constant-arrival-rate keeps sending on schedule even when the server slows down.
import http from 'k6/http';
import { Counter, Trend } from 'k6/metrics';
import exec from 'k6/execution';

const RATE = Number(__ENV.RATE);
const WARMUP = Number(__ENV.WARMUP_S);
const DURATION = Number(__ENV.DURATION_S);
const VUS = Number(__ENV.VUS || Math.max(50, RATE * 2));

// http_req_duration leaves out waiting for and opening a connection. A client feels both, so add them.
const latency = new Trend('latency', true);
const ok = new Counter('ok');
const failed = new Counter('failed');
const timeouts = new Counter('timeouts');

const scenario = (duration, startTime) => ({
  executor: 'constant-arrival-rate', rate: RATE, timeUnit: '1s', duration: `${duration}s`,
  startTime: `${startTime}s`, preAllocatedVUs: VUS, maxVUs: VUS, gracefulStop: '35s',
});

// The quantile grid is the saved distribution: dense enough to redraw a histogram.
const grid = ['count', 'min', 'max', 'avg'];
for (let p = 1; p < 100; p++) grid.push(`p(${p})`);
for (const p of [99.5, 99.9, 99.95, 99.99]) grid.push(`p(${p})`);

export const options = {
  discardResponseBodies: false,
  scenarios: { warmup: scenario(WARMUP, 0), measure: scenario(DURATION, WARMUP) },
  summaryTrendStats: grid,
  // Thresholds that always pass; k6 only reports per-scenario numbers if one names them.
  thresholds: {
    'latency{scenario:measure}': ['max>=0'],
    'http_reqs{scenario:measure}': ['count>=0'],
    'dropped_iterations{scenario:measure}': ['count>=0'],
    'ok{scenario:measure}': ['count>=0'],
    'failed{scenario:measure}': ['count>=0'],
    'timeouts{scenario:measure}': ['count>=0'],
  },
};

const params = {
  headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${__ENV.API_KEY}` },
  timeout: '30s',
};

export default function () {
  const id = `${exec.scenario.name}-${exec.scenario.iterationInTest}`;
  const body = JSON.stringify({
    model: __ENV.MODEL, max_tokens: 64,
    messages: [{ role: 'user', content: `Request ${id}: say something short.` }],
  });
  const r = http.post(`${__ENV.BASE_URL}/v1/chat/completions`, body, params);
  latency.add(r.timings.blocked + r.timings.duration);
  // Check the content, not just the status: a gateway returning an empty 200 must count as a failure.
  if (r.status === 200 && r.body && r.body.indexOf('quick brown fox') > 0) ok.add(1);
  else {
    failed.add(1);
    if (r.error_code === 1050) timeouts.add(1);
  }
}

export function handleSummary(data) {
  return { [__ENV.OUT]: JSON.stringify(data) };
}
