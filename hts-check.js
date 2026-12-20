// Vercel Function: /api/hts-check?hts=6109.10.00
//
// Spot-checks one tariff line against USITC right now, so the page can show
// whether its database copy still matches. USITC sends no CORS header, so the
// browser cannot call it directly; this runs on Vercel's servers.
// Official source only: https://hts.usitc.gov/reststop/exportList

const EXPORT = "https://hts.usitc.gov/reststop/exportList";

const digits = (s) => String(s || "").replace(/\D/g, "");

async function fetchChapter(ch) {
  const qs = new URLSearchParams({
    from: `${String(ch).padStart(2, "0")}00`,
    to: `${String(ch).padStart(2, "0")}99`,
    format: "JSON",
    styles: "true",
  });
  const res = await fetch(`${EXPORT}?${qs}`, {
    headers: { Accept: "application/json", "User-Agent": "EntryDesk/1.0" },
  });
  if (!res.ok) throw new Error(`USITC returned HTTP ${res.status}`);
  const data = await res.json();
  const rows = Array.isArray(data) ? data : (data.results || data.hts || []);
  return rows
    .map((r) => ({
      hts: String(r.htsno || r.htsCode || "").trim(),
      desc: String(r.description || "").replace(/<[^>]+>/g, "").trim(),
      general: String(r.general || ""),
      special: String(r.special || ""),
      other: String(r.other || ""),
    }))
    .filter((r) => r.hts);
}

function json(body, status = 200, cache = "public, max-age=300, s-maxage=300") {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json", "Cache-Control": cache },
  });
}

export async function GET(request) {
  const url = new URL(request.url);
  const hts = url.searchParams.get("hts");
  const d = digits(hts);
  if (d.length < 4) return json({ ok: false, reason: "Give at least a 4-digit heading." }, 400, "no-store");
  try {
    const rows = await fetchChapter(parseInt(d.slice(0, 2), 10));
    let line = rows.find((r) => digits(r.hts) === d) || null;
    let inheritedFrom = null;
    if (line && !line.general && !line.special) {
      // 10-digit statistical lines usually inherit their rates from a parent.
      for (const cut of [8, 6, 4]) {
        if (d.length <= cut) continue;
        const parent = rows.find((r) => digits(r.hts) === d.slice(0, cut) && (r.general || r.special));
        if (parent) {
          inheritedFrom = parent.hts;
          line = { ...line, general: parent.general, special: parent.special };
          break;
        }
      }
    }
    if (!line) {
      const nearby = rows.filter((r) => digits(r.hts).startsWith(d.slice(0, 6))).slice(0, 8);
      return json({ ok: true, found: false, hts, nearby, note: "No exact match in the live schedule." });
    }
    return json({ ok: true, found: true, line, inheritedFrom, fetchedAt: new Date().toISOString() });
  } catch (err) {
    return json({ ok: false, reason: err.message,
      hint: "USITC may be unreachable. The rates loaded in the page are unaffected." }, 502, "no-store");
  }
}
