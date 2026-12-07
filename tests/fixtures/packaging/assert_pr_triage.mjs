import assert from "node:assert/strict";

const repo = { owner: "example", repo: "project" };
const pullRequest = { number: 42 };
const context = { repo, payload: { pull_request: pullRequest } };
const requests = [];
const issues = { addLabels: async (request) => requests.push(request) };

const AsyncFunction = (async () => {}).constructor;
const triage = new AsyncFunction("github", "context", process.argv[2]);
await triage({ rest: { issues } }, context);

assert.deepEqual(requests, [
  { ...repo, issue_number: pullRequest.number, labels: ["status: needs-triage"] },
]);
