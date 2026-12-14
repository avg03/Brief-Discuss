const assert = require("node:assert/strict");
const { test } = require("node:test");
const { appendUniqueTranscript, directHelpQuestion } = require("../src/transcript-utils.ts");

test("appendUniqueTranscript appends cleanly and removes overlapping final phrase repeats", () => {
  assert.equal(
    appendUniqueTranscript("Customers should reschedule", "reschedule up to 24 hours before", 3000),
    "Customers should reschedule up to 24 hours before",
  );
  assert.equal(
    appendUniqueTranscript("Customers can pay by card", "can pay by card and UPI", 3000),
    "Customers can pay by card and UPI",
  );
  assert.equal(
    appendUniqueTranscript("Exact duplicate phrase", "exact duplicate phrase", 3000),
    "Exact duplicate phrase",
  );
  assert.equal(
    appendUniqueTranscript("", "   Initial spoken segment  ", 3000),
    "Initial spoken segment",
  );
});

test("directHelpQuestion recognizes multi-sentence spoken doubts without rejecting trailing explanations", () => {
  assert.equal(
    directHelpQuestion(
      "Can you tell that which is more preferable in today's market, UPI, courts and banking? I don't have that much knowledge about this.",
    ),
    true,
  );
  assert.equal(directHelpQuestion("Which is more preferable for advance payments?"), true);
  assert.equal(directHelpQuestion("UPI and cards via Razorpay for all bookings."), false);
});
