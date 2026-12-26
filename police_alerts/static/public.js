(() => {
  "use strict";
  const meta = document.querySelector('meta[name="public-base"]');
  if (!meta) return;
  const base = meta.content;
  let cached = null, cachedAt = 0, pending = null;

  async function snapshot() {
    if (cached && Date.now() - cachedAt < 5000) return cached;
    if (!pending) {
      pending = fetch(base + "data/calls.json", {cache: "no-cache"}).then(async response => {
        if (!response.ok) throw new Error(`Unable to load public calls (${response.status})`);
        cached = await response.json();
        cachedAt = Date.now();
        return cached;
      }).finally(() => { pending = null; });
    }
    return pending;
  }

  const formatter = new Intl.DateTimeFormat("en-CA", {
    timeZone: "America/New_York", year: "numeric", month: "2-digit", day: "2-digit",
    hour: "2-digit", weekday: "short", hourCycle: "h23"
  });
  const partsCache = new Map();
  function parts(value) {
    let p = partsCache.get(value);
    if (!p) {
      p = Object.fromEntries(formatter.formatToParts(new Date(value)).map(x => [x.type, x.value]));
      partsCache.set(value, p);
    }
    return p;
  }
  function day(value) {
    const p = parts(value);
    return `${p.year}-${p.month}-${p.day}`;
  }
  function validDate(value) {
    if (!/^\d{4}-\d{2}-\d{2}$/.test(value)) return false;
    const d = new Date(value + "T00:00:00Z");
    return !Number.isNaN(d.getTime()) && d.toISOString().slice(0, 10) === value;
  }
  function filter(calls, params) {
    const f = Object.fromEntries([...params].map(([k, v]) => [k, v.trim()]).filter(([, v]) => v));
    for (const k of ["from", "to"]) {
      if (f[k] && !validDate(f[k])) throw new Error(`Invalid ${k} date; use YYYY-MM-DD`);
    }
    if (f.from && f.to && f.from > f.to) throw new Error("The start date must be on or before the end date");
    if (f.presence && !["active", "inactive", "imported"].includes(f.presence)) throw new Error("Invalid listing status");
    return calls.filter(c => {
      if (f.from || f.to) {
        const d = day(c.received_at);
        if (f.from && d < f.from || f.to && d > f.to) return false;
      }
      for (const k of ["category", "presence", "priority"]) if (f[k] && String(c[k] || "") !== f[k]) return false;
      if (f.beat && (c.beat || "__unknown__") !== f.beat) return false;
      if (f.type && c.normalized_type !== f.type.toUpperCase()) return false;
      if (f.street && !c.streets.includes(f.street.toUpperCase())) return false;
      if (f.q) {
        const text = ["county_id", "call_type", "category", "location", "status", "beat", "priority"]
          .map(k => c[k] || "").join(" ").toLowerCase();
        if (!text.includes(f.q.toLowerCase())) return false;
      }
      return true;
    });
  }
  function count(map, key) { map.set(key, (map.get(key) || 0) + 1); }
  function ranked(map) {
    return [...map].map(([name, count]) => ({name, count}))
      .sort((a, b) => b.count - a.count || String(a.name).localeCompare(String(b.name)));
  }
  function addDays(value, n) {
    const d = new Date(value + "T00:00:00Z");
    d.setUTCDate(d.getUTCDate() + n);
    return d.toISOString().slice(0, 10);
  }
  function series(map, step, maxGap) {
    const days = [...map.keys()].sort();
    const out = [];
    days.forEach((d, i) => {
      if (i) {
        const prev = days[i - 1];
        const gap = Math.floor((new Date(d) - new Date(prev)) / 86400000 / step);
        if (gap > 1 && gap <= maxGap) {
          for (let j = 1; j < gap; j++) out.push({name: addDays(prev, j * step), count: 0});
        }
      }
      out.push({name: d, count: map.get(d)});
    });
    return out;
  }
  function statistics(calls) {
    const maps = Object.fromEntries(
      ["daily", "weekly", "categories", "types", "streets", "beats", "hours", "weekdays", "precision"]
        .map(k => [k, new Map()])
    );
    const weekdays = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];
    for (const c of calls) {
      const p = parts(c.received_at);
      const d = `${p.year}-${p.month}-${p.day}`;
      const wd = weekdays.indexOf(p.weekday);
      count(maps.daily, d);
      count(maps.weekly, addDays(d, -wd));
      count(maps.hours, String(Number(p.hour)));
      count(maps.weekdays, String(wd));
      count(maps.categories, c.category);
      count(maps.types, c.normalized_type);
      count(maps.beats, c.beat || "__unknown__");
      count(maps.precision, c.precision);
      new Set(c.streets).forEach(s => count(maps.streets, s));
    }
    const mapped = calls.filter(c => c.latitude !== null && c.longitude !== null).length;
    return {
      total: calls.length,
      active: calls.filter(c => c.presence === "active").length,
      mapped, unmapped: calls.length - mapped,
      daily: series(maps.daily, 1, 14),
      weekly: series(maps.weekly, 7, 8),
      categories: ranked(maps.categories), types: ranked(maps.types),
      streets: ranked(maps.streets), beats: ranked(maps.beats),
      precision: ranked(maps.precision),
      hours: Array.from({length: 24}, (_, h) => ({name: String(h), count: maps.hours.get(String(h)) || 0})),
      weekdays: Array.from({length: 7}, (_, d) => ({name: String(d), count: maps.weekdays.get(String(d)) || 0}))
    };
  }
  function status(s) {
    return {
      last_success: s.last_success,
      last_run: null,
      stale: !s.last_success || Date.now() - new Date(s.last_success).getTime() > 60 * 60 * 1000,
      interval: s.interval,
      runs: []
    };
  }
  async function getJSON(url) {
    const s = await snapshot();
    const parsed = new URL(url, location.origin);
    if (parsed.pathname === "/api/status") return status(s);
    const detail = parsed.pathname.match(/^\/api\/calls\/(\d+)$/);
    if (detail) {
      const c = s.calls.find(c => String(c.id) === detail[1]);
      if (!c) throw new Error("Call not found");
      return c;
    }
    if (parsed.pathname !== "/api/calls") throw new Error("Page not found");
    const calls = filter(s.calls, parsed.searchParams);
    const unique = fn => [...new Set(s.calls.flatMap(fn))].sort();
    return {
      calls, stats: statistics(calls), status: status(s),
      withheld_count: s.withheld_count,
      options: {
        categories: unique(c => [c.category]),
        types: unique(c => [c.normalized_type]),
        beats: unique(c => [c.beat || "__unknown__"]).sort((a, b) => a.localeCompare(b, undefined, {numeric: true})),
        streets: unique(c => c.streets),
        priorities: unique(c => c.priority ? [c.priority] : [])
      }
    };
  }
  function csvCell(value, numeric = false) {
    let text = value === null || value === undefined ? "" : String(value);
    if (!numeric && (/^[\s]*[=+\-@]/.test(text) || /^[\t\r\n]/.test(text))) text = "'" + text;
    return '"' + text.replace(/"/g, '""') + '"';
  }
  function csv(calls) {
    const fields = ["county_id", "received_at", "call_type", "category", "location", "status",
                    "priority", "beat", "presence", "latitude", "longitude", "precision"];
    const rows = [fields.join(",")];
    calls.forEach(c => rows.push(fields.map(f => csvCell(c[f], f === "latitude" || f === "longitude")).join(",")));
    return "\uFEFF" + rows.join("\r\n") + "\r\n";
  }
  async function feed(params) {
    const s = await snapshot();
    if ([...params.keys()].length === 1 && params.has("category") && s.feeds[params.get("category")]) {
      return {url: new URL(base + s.feeds[params.get("category")], location.origin).href, fallback: false};
    }
    return {url: new URL(base + "feed.xml", location.origin).href, fallback: [...params.keys()].length > 0};
  }
  window.PolicePublic = {base, getJSON, csv, feed};
})();
