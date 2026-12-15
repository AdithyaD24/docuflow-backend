// k6 load test for the hot API paths (spec §16 Phase 10): document list, upload, annotations.
//
//   k6 run -e BASE_URL=http://localhost:8000 loadtest/api.js
//   k6 run -e BASE_URL=https://staging.example.com -e PROFILE=staging loadtest/api.js
//
// setup() signs up one user, uploads a PDF and waits until ingest makes it ready. Each
// virtual user then mixes reads and writes like a reviewer would. Thresholds fail the run
// (non-zero exit) when latency or error budgets are blown, so CI can gate on it.
import http from "k6/http";
import { check, fail, group, sleep } from "k6";
import { Trend } from "k6/metrics";

const BASE = (__ENV.BASE_URL || "http://localhost:8000").replace(/\/$/, "");
const API = `${BASE}/api/v1`;
const PROFILE = __ENV.PROFILE || "smoke";

const profiles = {
  // CI: a single runner hosts Postgres, Redis, S3, the API and a worker next to k6.
  smoke: [
    { duration: "15s", target: 10 },
    { duration: "45s", target: 10 },
    { duration: "10s", target: 0 },
  ],
  staging: [
    { duration: "1m", target: 50 },
    { duration: "5m", target: 50 },
    { duration: "1m", target: 150 },
    { duration: "3m", target: 150 },
    { duration: "1m", target: 0 },
  ],
};

export const options = {
  scenarios: {
    reviewers: { executor: "ramping-vus", stages: profiles[PROFILE], gracefulRampDown: "10s" },
  },
  thresholds: {
    http_req_failed: ["rate<0.01"],
    checks: ["rate>0.99"],
    "http_req_duration{name:list documents}": ["p(95)<500"],
    "http_req_duration{name:list annotations}": ["p(95)<300"],
    "http_req_duration{name:create annotation}": ["p(95)<300"],
    "http_req_duration{name:start upload}": ["p(95)<500"],
    upload_total: ["p(95)<2000"],
  },
};

const uploadTotal = new Trend("upload_total", true);

// A minimal valid one-page PDF (xref offsets computed at load time).
function tinyPdf() {
  const objects = [
    "<< /Type /Catalog /Pages 2 0 R >>",
    "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
    "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
    "<< /Length 44 >>\nstream\nBT /F1 24 Tf 72 700 Td (Load test) Tj ET\nendstream",
    "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
  ];
  let out = "%PDF-1.4\n";
  const offsets = [];
  objects.forEach((body, i) => {
    offsets.push(out.length);
    out += `${i + 1} 0 obj\n${body}\nendobj\n`;
  });
  const xref = out.length;
  out += `xref\n0 ${objects.length + 1}\n0000000000 65535 f \n`;
  for (const o of offsets) out += `${String(o).padStart(10, "0")} 00000 n \n`;
  out += `trailer\n<< /Size ${objects.length + 1} /Root 1 0 R >>\nstartxref\n${xref}\n%%EOF\n`;
  return out;
}
const PDF = tinyPdf();

function json(res) {
  try {
    return res.json();
  } catch (_) {
    return null;
  }
}

function headers(token) {
  return { Authorization: `Bearer ${token}`, "Content-Type": "application/json" };
}

function upload(token, workspaceId, name) {
  const started = Date.now();
  const plan = http.post(
    `${API}/documents/uploads`,
    JSON.stringify({ workspace_id: workspaceId, name, size_bytes: PDF.length }),
    { headers: headers(token), tags: { name: "start upload" } },
  );
  if (!check(plan, { "upload planned": (r) => r.status === 201 })) return null;
  const body = json(plan);
  const put = http.put(body.url, PDF, {
    headers: { "Content-Type": "application/pdf", ...body.headers },
    tags: { name: "put to storage" },
  });
  check(put, { "stored": (r) => r.status === 200 });
  const done = http.post(`${API}/documents/uploads/${body.document_id}/complete`, null, {
    headers: headers(token),
    tags: { name: "complete upload" },
  });
  check(done, { "upload completed": (r) => r.status === 202 });
  uploadTotal.add(Date.now() - started);
  return body.document_id;
}

export function setup() {
  const email = `load-${Date.now()}@example.com`;
  const password = "load test password 1";
  const reg = http.post(
    `${API}/auth/register`,
    JSON.stringify({ email, name: "Load Test", password }),
    { headers: { "Content-Type": "application/json" } },
  );
  if (reg.status !== 201) fail(`register: ${reg.status} ${reg.body}`);
  const login = http.post(`${API}/auth/login`, JSON.stringify({ email, password }), {
    headers: { "Content-Type": "application/json" },
  });
  if (login.status !== 200) fail(`login: ${login.status} ${login.body}`);
  const token = json(login).access_token;
  const workspaces = json(http.get(`${API}/workspaces`, { headers: headers(token) }));
  const workspaceId = (workspaces.items || workspaces)[0].id;

  const documentId = upload(token, workspaceId, "load-fixture.pdf");
  if (!documentId) fail("fixture upload failed");
  for (let i = 0; i < 60; i++) {
    const doc = json(http.get(`${API}/documents/${documentId}`, { headers: headers(token) }));
    if (doc && doc.status === "ready") return { token, workspaceId, documentId };
    if (doc && doc.status === "failed") fail("fixture ingest failed");
    sleep(1);
  }
  fail("fixture never became ready (is a worker running?)");
}

export default function (data) {
  const h = { headers: headers(data.token) };
  group("browse", () => {
    const res = http.get(`${API}/documents?limit=50`, { ...h, tags: { name: "list documents" } });
    check(res, { "list ok": (r) => r.status === 200 });
  });
  group("review", () => {
    const list = http.get(`${API}/documents/${data.documentId}/annotations`, {
      ...h,
      tags: { name: "list annotations" },
    });
    check(list, { "annotations ok": (r) => r.status === 200 });
    const x = 72 + Math.floor(Math.random() * 400);
    const created = http.post(
      `${API}/documents/${data.documentId}/annotations`,
      JSON.stringify({
        page_index: 0,
        type: "rectangle",
        geometry: { rect: [x, 600, x + 60, 640] },
        style: { color: "#e11d48", stroke_width: 2 },
      }),
      { ...h, tags: { name: "create annotation" } },
    );
    check(created, { "annotation created": (r) => r.status === 201 });
  });
  // One in ten iterations uploads a file, like a user adding a document.
  if (Math.random() < 0.1) {
    group("upload", () => upload(data.token, data.workspaceId, `load-${__VU}-${__ITER}.pdf`));
  }
  sleep(0.5 + Math.random());
}
