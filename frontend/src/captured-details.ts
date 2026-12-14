type Detail = { label: string; start: number; end: number; value: string; currency?: string; pattern?: string };

const number = String.raw`\d+(?:,\d+)*(?:\.\d+)?`;
const moneyInput = String.raw`(?:\d+|\d{1,3}(?:,\d{3})+|\d{1,2}(?:,\d{2})*,\d{3})(?:\.\d{1,2})?`;
const month = String.raw`(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sep(?:tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)`;
const currencyPrefix = String.raw`(?:₹|\bRs\.?\s*|\brupees?\b|\bdollars?\b|\beuros?\b|\bpounds?\b|\b(?:INR|USD|EUR|GBP|CAD|AUD)\b|[$€£])`;
const currencySuffix = String.raw`(?:\b(?:rupees?|rs\.?|INR|USD|EUR|GBP|CAD|AUD|dollars?|euros?|pounds?)\b|[₹$€£])`;
const writtenNumber = String.raw`(?:(?:twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety)(?:[-\s]+(?:one|two|three|four|five|six|seven|eight|nine))?|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|dozen)`;
const scaleWord = String.raw`(?:lakhs?|lacs?|crores?|thousand|million|hundred|k)`;
const ranged = /^\s*(?:[-–—/]|to\s+(?:\d|[₹$€£])|or\s+(?:\d|[₹$€£])|(?:lakh|lakhs|lac|lacs|crore|crores|thousand|million|billion|hundred)\b)/i;
const uncertainClause = /\b(?:maybe|perhaps|possibly|might|not sure|unsure|tbd|to be (?:confirmed|decided)|tentative)\b/i;

export function capturedDetails(text: string, prompt = ""): Detail[] {
  const details: Detail[] = [];
  const budgetQuestion = /\bbudget\b/i.test(prompt);
  const add = (regex: RegExp, label: string | ((match: RegExpMatchArray) => string), options?: {
    currency?: (match: RegExpMatchArray) => string; pattern?: string; skipRange?: boolean; skipUncertain?: boolean;
  }) => {
    for (const match of text.matchAll(regex)) {
      const [start, end] = match.indices!.groups!.value;
      if (details.some(field => start < field.end && field.start < end)) continue;
      const value = text.slice(start, end);
      const preceding = text.slice(0, match.index);
      const sentenceStart = Math.max(
        preceding.lastIndexOf("."),
        preceding.lastIndexOf("!"),
        preceding.lastIndexOf("?"),
        preceding.lastIndexOf("\n"),
      ) + 1;
      const localPrefix = text.slice(sentenceStart, start);
      if (options?.skipUncertain && uncertainClause.test(localPrefix)) continue;
      if (options?.skipRange && (ranged.test(text.slice(end))
          || ranged.test(text.slice(match.index! + match[0].length))
          || /(?:[-–—/]|\d\s*(?:%|percent\b)?\s*(?:to|or))\s*$/i.test(preceding)
          || (value.startsWith("-") && /\d\s*(?:%|percent\b)\s*$/i.test(preceding)))) continue;
      if (/^(?:not sure|unknown|pending|tbd|to be confirmed)$/i.test(value) ||
          options?.pattern && !new RegExp(`^(?:${options.pattern})$`).test(value)) continue;
      details.push({ label: typeof label === "string" ? label : label(match), start, end, value,
        currency: options?.currency?.(match), pattern: options?.pattern });
    }
  };
  const amountLabel = (match: RegExpMatchArray) => {
    const context = text.slice(Math.max(0, match.index! - 55), match.index);
    const subject = context.match(/\b(budget|deposit|advance|fee|refund|balance|price|pricing|cost|payment)\b(?=[^.!?;]{0,36}$)/gi)?.at(-1)?.toLowerCase();
    if (subject === "budget" || !subject && budgetQuestion) return "Project budget";
    return subject ? subject[0].toUpperCase() + subject.slice(1) : "Amount";
  };
  const symbol = (match: RegExpMatchArray) => {
    const code = (match.groups!.currency ?? "").trim().toUpperCase();
    if (!code) return undefined as unknown as string;
    if (/^(?:RS\.?|INR|RUPEES?|₹)$/.test(code)) return "₹";
    if (/^(?:USD|DOLLARS?|\$)$/.test(code)) return "$";
    if (/^(?:EUR|EUROS?|€)$/.test(code)) return "€";
    if (/^(?:GBP|POUNDS?|£)$/.test(code)) return "£";
    return code;
  };
  const money = { currency: symbol, pattern: moneyInput, skipRange: true, skipUncertain: true };
  // Scaled currency amounts (e.g. "rupees 1.5 lakh", "₹50k", "budget is 2 lakhs") before plain digit matchers.
  add(new RegExp(String.raw`(?<currency>${currencyPrefix})\s*(?<value>${number}\s*${scaleWord})\b`, "dgi"),
    amountLabel, { currency: symbol, skipUncertain: true });
  add(new RegExp(String.raw`(?<![\d.,])(?<value>${number}\s*${scaleWord})\s*(?<currency>${currencySuffix})\b`, "dgi"),
    amountLabel, { currency: symbol, skipUncertain: true });
  add(new RegExp(String.raw`(?<currency>${currencyPrefix})\s*(?<value>${number})(?![\d,.]\d)`, "dgi"), amountLabel, money);
  add(new RegExp(String.raw`(?<![\d.,])(?<value>${number})\s*(?<currency>${currencySuffix})\b`, "dgi"), amountLabel, money);
  // Subject-anchored budgets/deposits with optional qualifiers or currency tokens (e.g. "budget is around rupees 1,50,000").
  const nonMoneyUnit = String.raw`(?!\s*(?:%|\b(?:percent|minutes?|hours?|days?|weeks?|months?|years?|bookings?|appointments?|items?|units?|users?|staff|employees?|mechanics?|slots?)\b))`;
  add(new RegExp(String.raw`\b(?<subject>project\s+budget|budget|deposit|advance|fee|price|cost)\b(?:\s+(?:is|of|at|around|about|roughly|approx(?:imately)?|:|=|~))+(?:\s*(?<currency>${currencyPrefix}))?\s*(?<value>${number}\s*${scaleWord})\b`, "dgi"),
    amountLabel, { currency: match => match.groups!.currency ? symbol(match) : (undefined as unknown as string), skipUncertain: true });
  add(new RegExp(String.raw`\b(?<subject>project\s+budget|budget|deposit|advance|fee|price|cost)\b(?:\s+(?:is|of|at|around|about|roughly|approx(?:imately)?|:|=|~))+\s*(?<value>${number})(?!\d)(?![\d,.]\d)${nonMoneyUnit}`, "dgi"),
    match => /^(?:project\s+)?budget$/i.test(match.groups!.subject) ? "Project budget" : amountLabel(match),
    { pattern: moneyInput, skipRange: true, skipUncertain: true });
  if (budgetQuestion) {
    add(new RegExp(String.raw`^\s*(?<value>${number})[.!]?\s*$`, "dgi"), "Project budget", {
      pattern: moneyInput, currency: /₹|\b(?:INR|rupees?)\b/i.test(prompt) ? () => "₹" : undefined,
    });
  }
  add(/\b(?:(?<!email\s)address\s*(?:is|:)|(?:located|based)\s+at)\s*(?<value>[^;!?\n]+?)(?=(?<!\b(?:St|Rd|Dr|Ave|Blvd|Apt|No))\.(?!\d)|\s+and\s+(?:(?:our|we|the)\s|(?:pin|postal|zip)\b)|$)/dgi,
    "Address");
  if (/\baddress\b/i.test(prompt) && !/\b(?:email|web|url)\b/i.test(prompt)) {
    add(/^\s*(?<value>(?:\d[\w/-]*\s+[^!;?\n]*\b(?:street|road|lane|avenue|drive|st|rd|ave|sector|block)\b|(?:flat|unit|suite|plot)\s+\w+)[^!;?\n]*?)\.?\s*$/dgi,
      "Address");
  }
  add(/\b(?:PIN(?:\s*code)?|postal\s*code|ZIP(?:\s*code)?)\s*(?:is\s*|:\s*)?(?<value>[A-Z0-9]{3,8}(?:[- ]\d{3,4})?)(?!\w)/dgi,
    "Postal code");
  if (/\b(?:PIN\s*code|postal\s*code|ZIP(?:\s*code)?)\b/i.test(prompt)) {
    add(/^\s*(?<value>\d{5,6}(?:-\d{4})?|[A-Z]\d[A-Z]\s?\d[A-Z]\d)\.?\s*$/dgi, "Postal code");
  }
  add(/\b(?<value>[\w.+-]+@[\w-]+(?:\.[\w-]+)+)\b/dgi, "Email address");
  add(/\b(?:phone|mobile|contact|WhatsApp)\s*(?:number\s*)?(?:is\s*|:\s*)?(?<value>\+?\d(?:[().\s-]*\d){6,14})(?![\d-])/dgi,
    "Phone number");
  if (/\b(?:phone|mobile|contact|WhatsApp)\s+number\b/i.test(prompt)) {
    add(/^\s*(?<value>\+?\d(?:[().\s-]*\d){6,14})\.?\s*$/dgi, "Phone number");
  }
  add(/\b(?<label>GSTIN|(?:invoice|reference|registration)\s+number)\s*(?:is\s*|:\s*)?(?<value>[A-Z0-9][A-Z0-9/-]{3,24})\b/dgi,
    match => match.groups!.label.toUpperCase() === "GSTIN" ? "GSTIN" : match.groups!.label.replace(/^./, letter => letter.toUpperCase()));
  add(/(?<![\w.,])(?<value>-?\d+(?:,\d+)*(?:\.\d+)?)\s*(?:%|percent\b)/dgi,
    "Percentage", { pattern: String.raw`-?(?:\d+|\d{1,3}(?:,\d{3})+)(?:\.\d+)?`, skipRange: true });
  add(new RegExp(String.raw`\b(?<value>\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}/\d{2,4}|\d{1,2}(?:st|nd|rd|th)?\s+${month}(?:\s+\d{4})?|${month}\s+\d{1,2}(?:st|nd|rd|th)?(?:,?\s+\d{4})?)\b`, "dgi"), "Date");
  add(/\b(?<value>\d+(?:\.\d+)?\s+(?:minutes?|hours?|days?|weeks?|months?|years?|bookings?|appointments?|items?|units?|users?|staff|employees?|mechanics?|slots?))\b/dgi,
    match => /(?:minutes?|hours?|days?|weeks?|months?|years?)$/i.test(match.groups!.value) ? "Duration" : "Quantity",
    { skipRange: true });
  add(new RegExp(String.raw`\b(?<value>${writtenNumber}\s+(?:minutes?|hours?|days?|weeks?|months?|years?))\b`, "dgi"),
    "Time frame", { skipRange: true, skipUncertain: true });
  add(new RegExp(String.raw`\b(?<value>${writtenNumber}\s+(?:bookings?|appointments?|items?|units?|users?|staff|employees?|mechanics?|slots?|pages?|branches?))\b`, "dgi"),
    "Quantity", { skipRange: true, skipUncertain: true });
  return details.sort((a, b) => a.start - b.start);
}

export function applyCapturedDetails(text: string, prompt: string, fields: FormData): string {
  return capturedDetails(text, prompt).reduceRight((reviewed, field, index) => {
    const input = fields.get(`captured-detail-${index}`);
    if (typeof input !== "string" || !input.trim()) return reviewed;
    return reviewed.slice(0, field.start) + input.trim() + reviewed.slice(field.end);
  }, text);
}
