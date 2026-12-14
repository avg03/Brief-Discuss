const assert = require("node:assert/strict");
const { test } = require("node:test");
const { capturedDetails, applyCapturedDetails } = require("../src/captured-details.ts");

test("extracts exact important details from a formal answer", () => {
  const text = "Budget is ₹85,000. Growth is 30% within six months. Launch by 20 May 2027. "
    + "Address is 21 Market Road, Pune. PIN code is 411001. Deposit is ₹5,000. "
    + "Phone number is +91 98765 43210. Email address is workshop@example.com. Allow 4 appointments.";
  assert.deepEqual(capturedDetails(text).map(field => [field.label, field.value]), [
    ["Project budget", "85,000"], ["Percentage", "30"], ["Time frame", "six months"],
    ["Date", "20 May 2027"], ["Address", "21 Market Road, Pune"], ["Postal code", "411001"],
    ["Deposit", "5,000"], ["Phone number", "+91 98765 43210"], ["Email address", "workshop@example.com"],
    ["Quantity", "4 appointments"],
  ]);
});

test("applies multiple corrections without changing units, punctuation, or untouched text", () => {
  const text = "Budget is ₹5,000. The deposit is 30%. Address is 21 Market Road.";
  const fields = new FormData();
  fields.set("captured-detail-0", "85,000");
  fields.set("captured-detail-1", "40");
  fields.set("captured-detail-2", "12 Market Road");
  assert.equal(applyCapturedDetails(text, "", fields),
    "Budget is ₹85,000. The deposit is 40%. Address is 12 Market Road.");
  assert.equal(text, "Budget is ₹5,000. The deposit is 30%. Address is 21 Market Road.");
});

test("leaves ranges and unclear amounts for transcript review", () => {
  assert.deepEqual(capturedDetails("Budget is ₹40,000 to ₹60,000. Deposit is 30% to 40%."), []);
  assert.deepEqual(capturedDetails("Deposit is 30%-40%."), []);
  assert.deepEqual(capturedDetails("Maybe eighty five thousand.", "What is the budget in rupees?"), []);
  assert.equal(capturedDetails("85000", "What is the budget in rupees?")[0].currency, "₹");
});

test("extracts informal currency names and preposition-free durations consistently", () => {
  const informal =
    "I run SpaceCraft in Hyderabad. budget is rupees 1,50,000, and I want to launch  ten weeks.";
  const formal =
    "I run SpaceCraft in Hyderabad. My budget is ₹1,50,000, and I want to launch within ten weeks.";
  const gotInformal = capturedDetails(informal).map(field => [field.label, field.value, field.currency]);
  const gotFormal = capturedDetails(formal).map(field => [field.label, field.value, field.currency]);
  assert.deepEqual(gotInformal, [
    ["Project budget", "1,50,000", "₹"],
    ["Time frame", "ten weeks", undefined],
  ]);
  assert.deepEqual(gotFormal, gotInformal);
  const lakhText = "Our budget is around rupees 1.5 lakh and we want delivery in fifteen weeks.";
  assert.deepEqual(
    capturedDetails(lakhText).map(field => [field.label, field.value, field.currency]),
    [
      ["Project budget", "1.5 lakh", "₹"],
      ["Time frame", "fifteen weeks", undefined],
    ],
  );
});
