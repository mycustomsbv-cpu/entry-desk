// Supabase Edge Function: sync-notices
//
// Pulls new tariff notices from the two official sources and stores them in
// the `notices` table. Runs hourly via pg_cron (see 003_schedule.sql).
//   1. Federal Register API  https://www.federalregister.gov/api/v1/documents.json
//   2. CBP CSMS bulletins     https://content.govdelivery.com/accounts/USDHSCBP/bulletins
//      (CBP's own GovDelivery account; CSMS has no API, so the index page is read)
//
// New rows that mention Chapter 99, Section 122/201/232/301/338 or CBP user
// fees are flagged into `review_queue` by a database trigger.
//
// Deploy with JWT verification OFF (it is called with the secret key on the
// `apikey` header and checks that key itself):
//   supabase functions deploy sync-notices --no-verify-jwt

const FR = "https://www.federalregister.gov/api/v1/documents.json";
const CSMS = "https://content.govdelivery.com/accounts/USDHSCBP/bulletins";
const UA = "EntryDesk-sync/1.0 (tariff reference tool)";

const FR_TERMS = [
  "tariff", "Section 301", "Section 232", "Section 338", "Section 122",
  "Harmonized Tariff Schedule", "customs user fees", "antidumping", "countervailing",
];
const FR_FIELDS = ["title", "type", "publication_date", "citation", "abstract",
  "html_url", "agencies", "document_number"];
const CSMS_RELEVANT =
  /(section\s*(122|201|232|301|338)|tariff|duty|duties|hts|harmonized|quota|antidumping|countervailing|ad\/cvd|chapter\s*99|trade\s*remedy|reciprocal|user fee)/i;
const CSMS_NUM = /CSMS\s*#?\s*(\d{6,10})/i;

const SUPABASE_URL = Deno.env.get("SUPABASE_URL")!;
const SECRET_KEYS: string[] = Object.values(
  JSON.parse(Deno.env.get("SUPABASE_SECRET_KEYS") ?? "{}"),
) as string[];
const DB_KEY = SECRET_KEYS[0] ?? Deno.env.get("SUPABASE_SERVICE_ROLE_KEY") ?? "";

type Notice = {
  source: "federal_register" | "cbp_csms";
  doc_key: string;
  published_on: string | null;
  type: string;
  citation: string;
  agency: string;
  title: string;
  abstract: string;
  url: string;
};

async function rest(method: string, path: string, body?: unknown, prefer?: string) {
  const res = await fetch(`${SUPABASE_URL}/rest/v1${path}`, {
    method,
    headers: {
      apikey: DB_KEY,
      "Content-Type": "application/json",
      ...(prefer ? { Prefer: prefer } : {}),
    },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  const text = await res.text();
  if (!res.ok) throw new Error(`DB ${method} ${path.split("?")[0]}: HTTP ${res.status} ${text.slice(0, 300)}`);
  return text ? JSON.parse(text) : null;
}

async function federalRegister(days: number): Promise<Notice[]> {
  const since = new Date(Date.now() - days * 864e5).toISOString().slice(0, 10);
  const out = new Map<string, Notice>();
  const errors: string[] = [];
  for (const term of FR_TERMS) {           // sequential: be polite to a government API
    const qs = new URLSearchParams({ order: "newest", per_page: "50" });
    qs.set("conditions[term]", term);
    qs.set("conditions[publication_date][gte]", since);
    FR_FIELDS.forEach((f) => qs.append("fields[]", f));
    try {
      const r = await fetch(`${FR}?${qs}`, { headers: { Accept: "application/json", "User-Agent": UA } });
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      const j = await r.json();
      for (const d of j.results ?? []) {
        if (!d.document_number || out.has(d.document_number)) continue;
        out.set(d.document_number, {
          source: "federal_register",
          doc_key: d.document_number,
          published_on: d.publication_date || null,
          type: d.type || "",
          citation: d.citation || "",
          agency: (d.agencies ?? []).map((a: { name: string }) => a.name).filter(Boolean).join(", ") ||
            "Federal Register",
          title: d.title || "",
          abstract: d.abstract || "",
          url: d.html_url || "",
        });
      }
    } catch (e) {
      errors.push(`${term}: ${(e as Error).message}`);
    }
  }
  if (errors.length === FR_TERMS.length) throw new Error("Federal Register unreachable: " + errors[0]);
  return [...out.values()];
}

function decode(s: string) {
  return s.replace(/&amp;/g, "&").replace(/&lt;/g, "<").replace(/&gt;/g, ">")
    .replace(/&quot;/g, '"').replace(/&#39;/g, "'").replace(/&nbsp;/g, " ")
    .replace(/&#(\d+);/g, (_, n) => String.fromCharCode(+n)).replace(/\s+/g, " ").trim();
}

async function csms(): Promise<Notice[]> {
  const r = await fetch(CSMS, {
    headers: { Accept: "text/html", "User-Agent": "Mozilla/5.0 (compatible; EntryDesk-sync/1.0)" },
  });
  if (!r.ok) throw new Error(`CBP CSMS returned HTTP ${r.status}`);
  const html = await r.text();
  const out: Notice[] = [];
  const seen = new Set<string>();
  const re = /<a[^>]+href="([^"]*\/bulletins\/[^"]+)"[^>]*>([\s\S]*?)<\/a>/gi;
  let m: RegExpExecArray | null;
  let scanned = 0;
  while ((m = re.exec(html)) !== null && scanned < 80) {
    const title = decode(m[2].replace(/<[^>]+>/g, ""));
    if (!title || title.length < 12) continue;
    scanned++;
    const num = (title.match(CSMS_NUM) || [])[1] || "";
    const href = m[1].startsWith("http") ? m[1] : `https://content.govdelivery.com${m[1]}`;
    const key = num || href;
    if (seen.has(key)) continue;
    seen.add(key);
    if (!CSMS_RELEVANT.test(title)) continue;
    out.push({
      source: "cbp_csms", doc_key: key, published_on: null, type: "CSMS",
      citation: num ? `CSMS #${num}` : "CSMS",
      agency: "CBP - Cargo Systems Messaging Service", title, abstract: "", url: href,
    });
  }
  // Reached the page but could read nothing: almost always a CBP redesign. Fail loudly.
  if (scanned === 0) throw new Error("Read the CBP bulletins page but found no entries (layout change?)");
  return out;
}

Deno.serve(async (req) => {
  // Only callers holding a project secret key may run this.
  const key = req.headers.get("apikey") ?? "";
  if (!key || !SECRET_KEYS.includes(key)) {
    return new Response(JSON.stringify({ ok: false, reason: "unauthorized" }), { status: 401 });
  }
  const days = Number(new URL(req.url).searchParams.get("days") ?? "14");

  const [run] = await rest("POST", "/sync_runs", { job: "notices" }, "return=representation");
  const problems: string[] = [];
  let rows: Notice[] = [];
  // CBP CSMS: GovDelivery closed its public bulletin list (it now redirects to a
  // login page), so it is off by default. Set the function secret CSMS_ENABLED=1
  // to try it again if CBP reopens a public list.
  const jobs: [string, () => Promise<Notice[]>][] = [["Federal Register", () => federalRegister(days)]];
  if (Deno.env.get("CSMS_ENABLED") === "1") jobs.push(["CBP CSMS", csms]);
  for (const [name, job] of jobs) {
    try {
      const got = await job();
      rows = rows.concat(got);
    } catch (e) {
      problems.push(`${name}: ${(e as Error).message}`);
    }
  }

  let inserted = 0;
  if (rows.length) {
    const res = await rest("POST", "/notices?on_conflict=source,doc_key&select=id", rows,
      "resolution=ignore-duplicates,return=representation");
    inserted = Array.isArray(res) ? res.length : 0;
  }
  const status = problems.length === jobs.length ? "failed" : "ok";
  const detail = `${rows.length} fetched, ${inserted} new` + (problems.length ? `; problems: ${problems.join(" | ")}` : "");
  await rest("PATCH", `/sync_runs?id=eq.${run.id}`, {
    status, detail: detail.slice(0, 2000), rows_changed: inserted, finished_at: new Date().toISOString(),
  }, "return=minimal");

  return new Response(JSON.stringify({ ok: status === "ok", fetched: rows.length, inserted, problems }), {
    status: status === "ok" ? 200 : 502,
    headers: { "Content-Type": "application/json" },
  });
});
