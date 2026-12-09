import http from 'k6/http';
import { check } from 'k6';
import { uuidv4 } from 'https://jslib.k6.io/k6-utils/1.4.0/index.js';

// 50 virtual users ramp up, hold, then drain. Every upload uses a unique
// Idempotency-Key and immediately replays it to prove the 200 path.
export const options = {
  scenarios: {
    ingest_spike: {
      executor: 'ramping-vus',
      startVUs: 0,
      stages: [
        { duration: '30s', target: 50 },
        { duration: '2m', target: 50 },
        { duration: '30s', target: 0 },
      ],
      gracefulRampDown: '10s',
    },
  },
  thresholds: {
    http_req_failed: ['rate<0.01'],
    'http_req_duration{endpoint:upload}': ['p(95)<500'],
    'http_req_duration{endpoint:replay}': ['p(95)<200'],
  },
};

const BASE_URL = __ENV.BASE_URL || 'http://localhost:8080';
const API_KEY = __ENV.API_KEY || 'dev-key-stratum';

export default function () {
  const key = `k6-${__VU}-${__ITER}-${uuidv4()}`;
  const body = `Stratum load test document ${key}\n\n`.repeat(20);
  const url = `${BASE_URL}/v1/documents`;
  const headers = { 'X-API-Key': API_KEY, 'Idempotency-Key': key };
  const file = http.file(body, `${key}.txt`, 'text/plain');

  const first = http.post(url, { file }, { headers, tags: { endpoint: 'upload' } });
  check(first, {
    'upload accepted': (r) => r.status === 202,
  });

  const replay = http.post(url, { file }, { headers, tags: { endpoint: 'replay' } });
  check(replay, {
    'replay returns 200': (r) => r.status === 200,
    'replay is the same document': (r) => r.json('document_id') === first.json('document_id'),
    'replay is flagged': (r) => r.json('replayed') === true,
  });
}
