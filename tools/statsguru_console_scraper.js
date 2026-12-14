/*
 * Statsguru scraper - paste into the browser console (Ctrl+Shift+J) while you are on PAGE 1 of a Statsguru results
 * page. It reads every page of that same query, slowly and carefully, and downloads one CSV.
 *
 * Safe by design:
 *   - slow, random pauses between pages + a longer rest every few pages (Statsguru answers 429 "too many requests"
 *     if you go fast)
 *   - on 429 / 5xx / a page without a table it waits (1, 2, 4... minutes) and retries the SAME page
 *   - progress is saved in the browser after every page: if anything stops it, run the script again on the same
 *     page and it continues from where it stopped
 *   - at the end it CHECKS its own work (row count vs what Statsguru says, duplicates, short pages) and tells you
 *     in plain words whether the file can be trusted
 */
(async () => {
  // ----------------------------- settings you may change -----------------------------
  const CFG = {
    pageSize: 200,          // rows per page (Statsguru allows 25, 50, 100, 200). Bigger = fewer requests. 0 = leave the URL alone
    delayMinMs: 4000,       // wait between two pages: random between these two values
    delayMaxMs: 8000,
    restEvery: 5,           // after this many pages, rest a bit longer
    restMs: 25000,
    maxRetries: 8,          // tries per page before giving up (progress is kept)
    backoffStartMs: 60000,  // first wait after a 429 (doubles each time, max 10 minutes)
    startFresh: false,      // true = ignore saved progress and start again from page 1
    fileName: "",           // "" = made from the page address; or e.g. "ipl_bowlers.csv"
  };
  Object.assign(CFG, window.SG_CFG || {});   // (lets you change settings without editing: window.SG_CFG = {pageSize: 100})
  // -----------------------------------------------------------------------------------

  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  const rand = (a, b) => a + Math.random() * (b - a);
  const say = (m, style = "") => console.log("%c[scraper] " + m, style);
  const good = "color:green;font-weight:bold", bad = "color:red;font-weight:bold", info = "color:#06c";

  // ---- build the address of page N of this same query ----
  const sep = location.search.includes(";") || !location.search.includes("&") ? ";" : "&";
  const setParam = (url, key, value) => {
    const re = new RegExp("([;&?])" + key + "=[^;&#]*");
    return re.test(url) ? url.replace(re, "$1" + key + "=" + value)
                        : url.split("#")[0] + (url.includes("?") ? sep : "?") + key + "=" + value;
  };
  let base = location.href.split("#")[0];
  base = base.replace(/([;&?])page=\d+;?/, "$1").replace(/[;&]$/, "");
  if (CFG.pageSize) base = setParam(base, "size", CFG.pageSize);
  const pageUrl = (n) => setParam(base, "page", n);
  const storeKey = "sg_scrape_" + base;

  // ---- read one page ----
  function parsePage(html) {
    const doc = new DOMParser().parseFromString(html, "text/html");
    let best = null, bestRows = 0;
    for (const t of doc.querySelectorAll("table.engineTable")) {
      const rows = [...t.querySelectorAll("tr.data1, tr.data2")];
      if (rows.length >= bestRows && rows.length > 0) { best = t; bestRows = rows.length; }
    }
    const text = doc.body ? doc.body.textContent.replace(/\s+/g, " ") : "";
    const pm = text.match(/Page\s+(\d+)\s+of\s+(\d+)/i);
    const tm = text.match(/Page\s+\d+\s+of\s+\d+\s*\(\s*([\d,]+)\s*(?:rows?|records?)\s*\)/i);
    const out = { ok: false, pages: pm ? +pm[2] : 1, total: tm ? +tm[1].replace(/,/g, "") : null, headers: [], rows: [] };
    if (!best) return out;
    let headers = [...best.querySelectorAll("thead th, tr.head th")].map((th) => th.textContent.trim());
    if (!headers.length) headers = [...best.querySelector("tr").querySelectorAll("th,td")].map((c) => c.textContent.trim());
    out.headers = headers;
    for (const tr of best.querySelectorAll("tr.data1, tr.data2")) {
      const cells = [...tr.querySelectorAll("td")];
      const vals = cells.map((td) => td.textContent.replace(/\s+/g, " ").trim());
      const link = tr.querySelector('a[href*="/player/"]');
      const id = link ? (link.getAttribute("href").match(/player\/(\d+)/) || [])[1] || "" : "";
      out.rows.push({ vals, id });
    }
    out.ok = out.rows.length > 0 && out.rows.every((r) => r.vals.length === headers.length);
    return out;
  }

  async function getPage(n) {
    let wait = CFG.backoffStartMs;
    for (let attempt = 1; attempt <= CFG.maxRetries; attempt++) {
      try {
        const res = await fetch(pageUrl(n), { credentials: "same-origin", cache: "no-store" });
        if (res.status === 200) {
          const p = parsePage(await res.text());
          if (p.ok) return p;
          say(`page ${n}: the answer had no proper table (try ${attempt}/${CFG.maxRetries})`, bad);
        } else {
          const ra = +res.headers.get("Retry-After");
          const w = ra ? Math.max(ra * 1000, 5000) : wait;
          say(`page ${n}: HTTP ${res.status} (try ${attempt}/${CFG.maxRetries}). Waiting ${Math.round(w / 1000)}s...`, bad);
          await sleep(w);
          wait = Math.min(wait * 2, 600000);
          continue;
        }
      } catch (e) {
        say(`page ${n}: network error "${e.message}" (try ${attempt}/${CFG.maxRetries})`, bad);
      }
      await sleep(Math.min(wait, 600000));
      wait = Math.min(wait * 2, 600000);
    }
    return null;
  }

  // ---- csv ----
  const q = (v) => (/[",\n\r]/.test(v) ? '"' + v.replace(/"/g, '""') + '"' : v);
  function toCsv(headers, rows) {
    const keep = headers.map((h, i) => ({ h, i })).filter(({ h, i }) => h !== "" || rows.some((r) => r.vals[i] !== ""));
    const names = keep.map(({ h }, k) => (h === "" ? "Unnamed_" + k : h)).concat(["PlayerID"]);
    const lines = [names.map(q).join(",")];
    for (const r of rows) lines.push(keep.map(({ i }) => q(r.vals[i])).concat([q(r.id)]).join(","));
    return { text: "﻿" + lines.join("\n"), names, keepIdx: keep.map((k) => k.i) };
  }
  function download(name, text) {
    const a = document.createElement("a");
    a.href = URL.createObjectURL(new Blob([text], { type: "text/csv;charset=utf-8" }));
    a.download = name;
    document.body.appendChild(a);
    a.click();
    a.remove();
  }

  // ---- go ----
  say("Starting. Keep this tab open and the computer awake. Query: " + base, info);
  let state = { headers: [], rows: [], nextPage: 1, pages: null, total: null, pageCounts: {} };
  if (!CFG.startFresh) {
    try { const s = JSON.parse(localStorage.getItem(storeKey) || "null"); if (s && s.rows.length) { state = s; say(`Found saved progress: ${s.rows.length} rows, continuing from page ${s.nextPage}.`, info); } } catch (e) {}
  }
  const save = () => { try { localStorage.setItem(storeKey, JSON.stringify(state)); } catch (e) { say("(could not save progress in the browser - continuing anyway)"); } };

  let stoppedEarly = false;
  for (let n = state.nextPage; ; n++) {
    if (state.pages && n > state.pages) break;
    const p = await getPage(n);
    if (!p) { stoppedEarly = true; say(`Gave up on page ${n}. Everything before it is saved - run the script again on this same page to continue.`, bad); break; }
    if (!state.headers.length) state.headers = p.headers;
    if (p.headers.join("|") !== state.headers.join("|")) { stoppedEarly = true; say(`Page ${n} has different columns from page 1. Stopping so nothing gets mixed up.`, bad); break; }
    const sig = JSON.stringify(p.rows[0].vals), prevSig = state.lastSig;
    if (prevSig && sig === prevSig && n > 1) { stoppedEarly = true; say(`Page ${n} is identical to page ${n - 1} (the site repeated a page). Stopping.`, bad); break; }
    state.lastSig = sig;
    state.pages = p.pages; if (p.total != null) state.total = p.total;
    state.rows.push(...p.rows);
    state.pageCounts[n] = p.rows.length;
    state.nextPage = n + 1;
    save();
    const done = n, of = state.pages || "?";
    say(`page ${done}/${of} done - ${p.rows.length} rows (total so far ${state.rows.length}${state.total ? " of " + state.total : ""})`);
    if (state.pages && n >= state.pages) break;
    await sleep(rand(CFG.delayMinMs, CFG.delayMaxMs));
    if (CFG.restEvery && n % CFG.restEvery === 0) { say(`resting ${CFG.restMs / 1000}s to stay polite...`); await sleep(CFG.restMs); }
  }

  // ---- check our own work ----
  const problems = [];
  const csv = toCsv(state.headers, state.rows);
  const pi = state.headers.indexOf("Player"), yi = state.headers.indexOf("Year");
  if (state.total != null && state.rows.length !== state.total)
    problems.push(`Statsguru says ${state.total} rows but I collected ${state.rows.length}.`);
  if (state.total == null) say("(The page does not state a total row count, so that check was skipped.)");
  const counts = Object.entries(state.pageCounts).map(([k, v]) => [+k, v]);
  const full = Math.max(...counts.map((c) => c[1]));
  for (const [k, v] of counts) if (v < full && k !== state.pages) problems.push(`Page ${k} has only ${v} rows (a full page has ${full}).`);
  if (pi >= 0) {
    const seen = new Map();
    for (const r of state.rows) {
      const key = (r.id || r.vals[pi]) + "|" + (yi >= 0 ? r.vals[yi] : "");
      seen.set(key, (seen.get(key) || 0) + 1);
    }
    const dups = [...seen].filter(([, c]) => c > 1).map(([k]) => k);
    if (dups.length) problems.push(`${dups.length} player+year combinations appear more than once, e.g. ${dups.slice(0, 3).join(" ; ")}.`);
  }
  if (stoppedEarly) problems.push(`The run stopped early (collected up to page ${state.nextPage - 1} of ${state.pages || "?"}).`);

  const name = CFG.fileName || ("statsguru_" + (base.match(/class=(\d+)/) || [, "x"])[1] + "_" + (base.match(/type=(\w+)/) || [, "data"])[1] + ".csv");
  download(name, csv.text);
  say(`Downloaded ${name}: ${state.rows.length} rows, ${csv.names.length} columns (${csv.names.join(", ")}).`, good);
  if (problems.length) {
    say("DO NOT TRUST THIS FILE YET:", bad);
    problems.forEach((p) => say(" - " + p, bad));
    say("Run the script again on the same page to continue (if it stopped early), or send me this output.", bad);
  } else {
    say("All checks passed: row count matches, no duplicates, no short pages.", good);
    try { localStorage.removeItem(storeKey); } catch (e) {}
  }
})();
