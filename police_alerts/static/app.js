(() => {
  "use strict";
  const $ = (id) => document.getElementById(id);
  const pub = window.PolicePublic || null;
  const vendor = new URL("vendor/", document.currentScript.src).href;
  function routeUrl(p) {
    if (!pub) return p;
    return pub.base + (p === "/" ? "" : p.replace(/^\//, "") + "/");
  }
  function routeFrom(pathname) {
    if (!pub) return pathname;
    if (pathname === pub.base.slice(0, -1)) return "/";
    if (!pathname.startsWith(pub.base)) return "/not-found";
    let p = "/" + pathname.slice(pub.base.length).replace(/(^|\/)index\.html$/, "");
    if (p.length > 1) p = p.replace(/\/+$/, "");
    return p || "/";
  }
  const form = $("filters");
  const keys = ["q", "category", "type", "beat", "presence", "from", "to", "street", "priority"];
  const pages = {
    "/": ["Recent calls", "Reported police calls collected from Chesterfield County, newest first."],
    "/map": ["Call map", "Approximate locations estimated from Chesterfield County address and street data."],
    "/statistics": ["Statistics", "Counts of reported calls matching your filters."],
    "/history": ["Historical county data", "Delayed county records stored separately from the calls collected by this website."],
    "/collection": ["Collection log", "Recent attempts to collect active police calls from Chesterfield County."]
  };
  let data = null, requestNumber = 0, page = 1, map = null, mapMode = "clusters";
  let renderedSignature = "", searchTimer = 0;
  const pageSize = 25;

  function el(tag, text, cls) {
    const node = document.createElement(tag);
    if (text !== undefined && text !== null) node.textContent = String(text);
    if (cls) node.className = cls;
    return node;
  }
  function link(text, href, cls) {
    const a = el("a", text, cls);
    a.href = href;
    return a;
  }
  function button(text, action, cls) {
    const b = el("button", text, cls);
    b.type = "button";
    b.addEventListener("click", action);
    return b;
  }
  // Creating Intl formatters is slow, so share them between all rows.
  const dateOptions = {timeZone: "America/New_York", month: "short", day: "numeric", year: "numeric"};
  const dateFormat = new Intl.DateTimeFormat("en-US", dateOptions);
  const timeFormat = new Intl.DateTimeFormat("en-US",
    {...dateOptions, hour: "numeric", minute: "2-digit", timeZoneName: "short"});
  function fmt(value, dateOnly = false) {
    if (!value) return "Unknown";
    return (dateOnly ? dateFormat : timeFormat).format(new Date(value));
  }
  function agoText(value) {
    const minutes = Math.floor((Date.now() - new Date(value).getTime()) / 60000);
    if (!(minutes >= 0 && minutes < 1440)) return "";
    if (minutes < 1) return "Just now";
    return minutes < 60 ? `${minutes} min ago` : `${Math.floor(minutes / 60)} hr ago`;
  }
  function ago(value) {
    const node = el("small", agoText(value));
    node.dataset.ago = value;
    return node;
  }
  function refreshAgo() {
    document.querySelectorAll("[data-ago]").forEach(n => { n.textContent = agoText(n.dataset.ago); });
  }

  // Leaflet is by far the largest asset, so load it only when a map is needed.
  let leaflet = null;
  function loadLeaflet() {
    if (!leaflet) {
      const add = (node, before) => new Promise((resolve, reject) => {
        node.onload = resolve;
        node.onerror = () => { node.remove(); reject(new Error("Unable to load the map")); };
        document.head.insertBefore(node, before);
      });
      const css = el("link"), js = el("script");
      css.rel = "stylesheet";
      css.href = vendor + "leaflet.css";
      js.src = vendor + "leaflet.js";
      // Keep Leaflet's styles before ours so our overrides still apply.
      leaflet = Promise.all([add(css, document.querySelector('link[rel="stylesheet"]')), add(js, null)])
        .catch(err => { leaflet = null; throw err; });
    }
    return leaflet;
  }
  function filters() {
    const params = new URLSearchParams(location.search);
    const out = new URLSearchParams();
    for (const k of keys) if (params.get(k)) out.set(k, params.get(k));
    return out;
  }
  function query(params = filters()) {
    const s = params.toString();
    return s ? "?" + s : "";
  }
  function path() { return routeFrom(location.pathname); }
  function isDetail() { return /^\/calls\/\d+$/.test(path()); }
  function listing(c) {
    if (c.historical) return "Historical";
    return {active: "Active", inactive: "No longer listed", imported: "Imported record"}[c.presence] || c.presence;
  }
  function beat(value) { return !value || value === "__unknown__" ? "Unknown" : value; }
  function precision(value) {
    return {
      block: "Approximate block", intersection: "Approximate intersection",
      street: "Approximate street", unknown: "Unknown location",
      pending: "Location lookup pending", error: "Location lookup failed",
      historical: "Approximate historical location"
    }[value] || value;
  }
  function destroyMap() {
    if (map) { map.stop(); map.remove(); map = null; }
  }
  function setOptions(name, values, all, label = v => v) {
    const select = form.elements[name];
    const current = new URLSearchParams(location.search).get(name) || "";
    const selected = select.value;
    const list = [...values];
    for (const v of [current, selected]) if (v && !list.includes(v)) list.push(v);
    // Leave unchanged lists alone so background updates don't disturb an open menu.
    if (select.options.length === list.length + 1 && list.every((v, i) => select.options[i + 1].value === v)) return;
    select.replaceChildren(new Option(all, ""));
    for (const v of list) select.add(new Option(label(v), v));
    select.value = selected;
  }
  function syncForm() {
    const params = filters();
    for (const k of keys) {
      const input = form.elements[k];
      const value = params.get(k) || "";
      if (input.tagName === "SELECT" && value && ![...input.options].some(o => o.value === value)) {
        input.add(new Option(value, value));
      }
      // Don't rewrite text while someone is typing a trailing space.
      if (input.value.trim() !== value) input.value = value;
    }
    renderChips(params);
  }
  function renderChips(params) {
    const names = {
      q: "Search", category: "Category", type: "Call type", beat: "Police beat", presence: "Listing",
      from: "From", to: "To", street: "Street", priority: "Priority"
    };
    const chips = [...params].map(([k, v]) => {
      const text = k === "beat" ? beat(v) : k === "presence" ? listing({presence: v}) : v;
      const chip = button(`${names[k]}: ${text}`, () => {
        const next = filters();
        next.delete(k);
        navigate(routeUrl(path()) + query(next));
      }, "chip");
      chip.setAttribute("aria-label", `Remove filter ${names[k]}: ${text}`);
      return chip;
    });
    $("chips").hidden = !chips.length;
    $("chips").replaceChildren(...chips);
  }
  function showExtra(show) {
    $("extra-filters").hidden = !show;
    form.classList.toggle("expanded", show);
    $("more").textContent = show ? "Fewer filters" : "More filters";
    $("more").setAttribute("aria-expanded", String(show));
  }
  function updateNav() {
    document.querySelectorAll("[data-nav]").forEach(a => {
      const target = a.dataset.nav;
      a.href = routeUrl(target) + query();
      if (target === path()) a.setAttribute("aria-current", "page");
      else a.removeAttribute("aria-current");
    });
  }
  function navigate(url, replace = false) {
    clearTimeout(searchTimer);
    if (replace) history.replaceState(null, "", url);
    else history.pushState(null, "", url);
    page = 1;
    syncForm();
    load();
  }
  function applyFilter(key, value) {
    const params = filters();
    params.set(key, value);
    navigate(routeUrl(path()) + query(params));
  }
  async function getJSON(url) {
    if (pub) return pub.getJSON(url);
    const response = await fetch(url, {headers: {"Accept": "application/json"}});
    let body;
    try { body = await response.json(); }
    catch { throw new Error("The local server returned an unreadable response."); }
    if (!response.ok) throw new Error(body.error || `Request failed (${response.status})`);
    return body;
  }
  function showError(message) {
    $("error").hidden = !message;
    $("error").textContent = message || "";
  }
  function renderStatus(status) {
    if (!status) return;
    if (status.last_success) $("update").replaceChildren(`Updated ${fmt(status.last_success)}`, ago(status.last_success));
    else $("update").textContent = "No successful collection yet";
    const warnings = [];
    if (status.last_run && !status.last_run.success) {
      warnings.push("The latest collection attempt failed. Previously saved calls are still available.");
    }
    if (status.stale) warnings.push("The displayed data may be out of date because there has been no recent successful collection.");
    $("warning").hidden = warnings.length === 0;
    $("warning").textContent = warnings.join(" ");
  }
  function empty(title, message, reset = true) {
    const box = el("div", null, "empty");
    box.append(el("h2", title), el("p", message));
    if (reset && filters().toString()) box.append(button("Reset filters", resetFilters));
    return box;
  }
  function resetFilters() {
    showExtra(false);
    navigate(routeUrl(path()));
  }

  async function load(background = false) {
    const current = ++requestNumber;
    const p = path();
    updateNav();
    const detail = isDetail();
    const info = pages[p] || (detail ? ["Call details", "Details and observed changes for this reported call."] : ["Page not found", ""]);
    $("title").textContent = info[0];
    $("subtitle").textContent = info[1];
    document.title = info[0] + " | Chesterfield Police Alerts";
    $("filters-section").hidden = detail || p === "/collection";
    const historical = p === "/history";
    form.elements.beat.closest("label").hidden = historical;
    form.elements.presence.closest("label").hidden = historical;
    form.elements.priority.closest("label").hidden = historical;

    if (detail || p === "/collection") $("summary").replaceChildren();
    let loading = 0;
    if (!background) {
      if (p === "/map") loadLeaflet().catch(() => {});
      showError("");
      renderedSignature = "";
      // Keep the current view until new data arrives; most responses are fast
      // enough that a loading message would only flash.
      loading = setTimeout(() => {
        if (current !== requestNumber) return;
        destroyMap();
        $("content").replaceChildren(el("div", "Loading calls…", "panel empty"));
      }, 200);
    }
    try {
      if (detail) {
        const [call, status] = await Promise.all([
          getJSON("/api" + p), getJSON("/api/status")
        ]);
        if (current !== requestNumber) return;
        renderStatus(status);
        const signature = JSON.stringify(call);
        if (!background || signature !== renderedSignature) renderDetail(call);
        renderedSignature = signature;
        showError("");
        return;
      }
      if (p === "/collection") {
        const status = await getJSON("/api/status");
        if (current !== requestNumber) return;
        renderStatus(status);
        renderCollection(status);
        showError("");
        return;
      }
      let params = filters();
      if (historical) {
        params.delete("beat");
        params.delete("presence");
        params.delete("priority");
      }
      const result = await getJSON((historical ? "/api/history" : "/api/calls") + query(params));
      if (current !== requestNumber) return;
      renderStatus(result.status);
      setOptions("category", result.options.categories, "All categories");
      setOptions("beat", result.options.beats, "All beats", beat);
      setOptions("type", result.options.types, "All call types");
      setOptions("street", result.options.streets, "All streets");
      setOptions("priority", result.options.priorities, "All priorities");
      const signature = JSON.stringify([p, params.toString(), result.calls]);
      data = result;
      showError("");
      if (background && signature === renderedSignature) return;
      renderedSignature = signature;
      renderData(background);
    } catch (err) {
      if (current !== requestNumber) return;
      showError(err.message || "Unable to connect to the local website.");
      if (!background) {
        destroyMap();
        $("content").replaceChildren();
        $("summary").replaceChildren();
        try {
          const status = await getJSON("/api/status");
          if (current === requestNumber) renderStatus(status);
        } catch {}
      }
    } finally {
      clearTimeout(loading);
    }
  }

  function renderData(preserveMap = false) {
    const s = data.stats;
    $("summary").replaceChildren(...[
      [s.total, "Matching calls"], [s.active, "Active now"],
      [s.mapped, "Mapped"], [s.unmapped, "Not mapped"]
    ].map(([n, label]) => {
      const box = el("div", null, "metric");
      box.append(el("strong", n.toLocaleString()), el("span", label));
      return box;
    }));
    if (path() === "/history") {
      $("summary").children[1].replaceChildren(el("strong", new Set(data.calls.map(c => c.received_at.slice(0, 10))).size), el("span", "Days with records"));
    }
    const previousView = preserveMap && map ? {center: map.getCenter(), zoom: map.getZoom()} : null;
    destroyMap();
    const content = $("content");
    content.replaceChildren();
    if (path() === "/map") renderMap(content, data.calls, previousView);
    else if (path() === "/statistics") renderStatistics(content, data.stats);
    else if (path() === "/history") {
      if (!data.calls.length && !filters().toString()) {
        const panel = el("section", null, "panel");
        panel.append(empty("No historical data imported", "Import delayed county records with the local backfill command:", false));
        panel.append(el("pre", "uv run python police_web.py backfill --days 7"));
        content.append(panel);
      } else {
        const stack = el("div", null, "stack");
        content.append(stack);
        renderList(stack, data.calls);
        if (data.calls.length) {
          const mapPanel = el("section", null, "panel");
          stack.append(mapPanel);
          renderMap(mapPanel, data.calls, previousView, true);
          const stats = el("div");
          stack.append(stats);
          renderStatistics(stats, data.stats, true);
        }
      }
    } else renderList(content, data.calls);
  }

  function makeTable(headers, rows, cls = "") {
    const wrap = el("div", null, "table-wrap");
    const table = el("table", null, cls);
    const head = el("thead"), tr = el("tr");
    headers.forEach(h => { const th = el("th", h); th.scope = "col"; tr.append(th); });
    head.append(tr);
    const body = el("tbody");
    rows.forEach(row => body.append(row));
    table.append(head, body);
    wrap.append(table);
    return wrap;
  }
  function cell(row, label, value) {
    const td = el("td");
    td.dataset.label = label;
    if (value instanceof Node) td.append(value);
    else td.textContent = value === null || value === undefined || value === "" ? "Unknown" : String(value);
    row.append(td);
    return td;
  }
  function callLink(c) {
    if (c.historical) return el("strong", c.call_type);
    return link(c.call_type, routeUrl(`/calls/${c.id}`) + query(), "call-link");
  }
  function renderList(container, calls) {
    const panel = el("section", null, "panel");
    const head = el("div", null, "section-head");
    head.append(el("h2", path() === "/history" ? "Historical calls" : "Calls"));
    const actions = el("div", null, "actions");
    if (path() !== "/history") {
      const csv = link("Export CSV", "/export.csv" + query(), "button");
      if (pub) {
        csv.href = "#";
        csv.addEventListener("click", event => {
          event.preventDefault();
          const url = URL.createObjectURL(new Blob([pub.csv(calls)], {type: "text/csv;charset=utf-8"}));
          const a = document.createElement("a");
          a.href = url;
          a.download = "chesterfield-police-calls.csv";
          document.body.append(a);
          a.click();
          a.remove();
          setTimeout(() => URL.revokeObjectURL(url), 1000);
        });
      }
      csv.setAttribute("download", "");
      actions.append(csv);
    }
    head.append(actions);
    panel.append(head);
    container.append(panel);
    if (!calls.length) {
      panel.append(filters().toString()
        ? empty("No matching calls", "Try changing or resetting the filters.")
        : empty("No calls collected yet", "Calls will appear here after the collector saves its first results."));
      return;
    }
    const totalPages = Math.max(1, Math.ceil(calls.length / pageSize));
    page = Math.min(page, totalPages);
    const start = (page - 1) * pageSize;
    const rows = calls.slice(start, start + pageSize).map(c => {
      const tr = el("tr");
      const type = el("div");
      type.append(callLink(c), el("small", c.category));
      cell(tr, "Call type", type);
      const loc = el("div", c.location || "Unknown");
      loc.append(el("small", "ID " + c.county_id));
      cell(tr, "Approximate location", loc);
      const received = el("div", fmt(c.received_at, !!c.historical));
      if (!c.historical) received.append(ago(c.received_at));
      cell(tr, "Received", received);
      if (c.historical) {
        cell(tr, "District", c.district);
        cell(tr, "ZIP code", c.zip_code);
      } else {
        const status = el("div");
        status.append(el("span", listing(c), "badge " + c.presence));
        if (c.status) status.append(el("small", c.status));
        cell(tr, "Status", status);
        cell(tr, "Priority", c.priority);
        cell(tr, "Police beat", beat(c.beat));
      }
      return tr;
    });
    panel.append(makeTable(
      path() === "/history"
        ? ["Call type", "Approximate location", "Date", "District", "ZIP code"]
        : ["Call type", "Approximate location", "Received", "Status", "Priority", "Police beat"],
      rows, "calls-table"
    ));
    if (totalPages > 1) {
      const pagination = el("div", null, "pagination");
      const prev = button("Previous", () => changePage(-1));
      const next = button("Next", () => changePage(1));
      prev.disabled = page === 1;
      next.disabled = page === totalPages;
      pagination.append(prev, el("span", `Page ${page} of ${totalPages} · ${calls.length} calls`), next);
      panel.append(pagination);
    }
  }
  function changePage(delta) {
    page += delta;
    renderData();
    window.scrollTo({top: 0, behavior: "smooth"});
  }

  function popup(calls) {
    const box = el("div", null, "popup");
    calls.slice(0, 20).forEach(c => {
      const item = el("div", null, "popup-item");
      item.append(callLink(c), el("div", c.location || "Unknown"),
        el("div", fmt(c.received_at, !!c.historical)),
        el("div", `${listing(c)} · ${precision(c.precision)}`));
      box.append(item);
    });
    if (calls.length > 20) box.append(el("p", `${calls.length - 20} more calls are available in the calls list.`));
    return box;
  }

  function renderMap(container, calls, previousView, embedded = false) {
    const panel = embedded ? container : el("section", null, "panel");
    if (!embedded) container.append(panel);
    const mapped = calls.filter(c => c.latitude !== null && c.longitude !== null);
    const head = el("div", null, "section-head");
    head.append(el("h2", "Approximate locations"));
    const controls = el("div", null, "actions");
    const clusterButton = button("Clusters", () => switchMode("clusters"));
    const heatButton = button("Heatmap", () => switchMode("heatmap"));
    clusterButton.setAttribute("aria-pressed", String(mapMode === "clusters"));
    heatButton.setAttribute("aria-pressed", String(mapMode === "heatmap"));
    controls.append(clusterButton, heatButton);
    head.append(controls);
    panel.append(head);
    const mapDiv = el("div");
    mapDiv.id = "map";
    mapDiv.setAttribute("aria-label", "Map of approximate police call locations");
    panel.append(mapDiv);
    const note = el("p", `${mapped.length} mapped · ${calls.length - mapped.length} unmapped. Unknown or ambiguous locations are omitted from the map.`, "note");
    note.style.marginTop = "12px";
    panel.append(note);
    const tileWarning = el("p", "", "note");
    tileWarning.hidden = true;
    panel.append(tileWarning);

    let draw = () => {};
    function switchMode(mode) {
      mapMode = mode;
      clusterButton.setAttribute("aria-pressed", String(mode === "clusters"));
      heatButton.setAttribute("aria-pressed", String(mode === "heatmap"));
      draw();
    }
    function start() {
      draw = startMap(mapDiv, mapped, previousView, tileWarning);
    }
    if (window.L) start();
    else loadLeaflet().then(() => { if (mapDiv.isConnected) start(); }).catch(() => {
      tileWarning.hidden = false;
      tileWarning.textContent = "The map could not be loaded. Reload the page to try again.";
    });

    if (!embedded) {
      const below = el("section", null, "panel map-below");
      below.append(el("h2", "Calls by police beat"));
      below.append(beatLink());
      below.append(bars(data.stats.beats, "beat", beat));
      const unmapped = calls.filter(c => c.latitude === null || c.longitude === null);
      container.append(below);
      if (unmapped.length) {
        const list = el("section", null, "panel map-below");
        list.append(el("h2", `Calls without a map location (${unmapped.length})`));
        const ul = el("ul");
        unmapped.slice(0, 100).forEach(c => {
          const li = el("li");
          li.append(callLink(c), document.createTextNode(` — ${c.location || "Unknown location"} (${precision(c.precision)})`));
          ul.append(li);
        });
        list.append(ul);
        if (unmapped.length > 100) list.append(el("p", "Showing the first 100 unmapped calls.", "note"));
        container.append(list);
      }
    }
  }

  function startMap(mapDiv, mapped, previousView, tileWarning) {
    map = L.map(mapDiv, {scrollWheelZoom: false, zoomAnimation: false, fadeAnimation: false}).setView([37.38, -77.59], 10);
    const tiles = L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", {
      maxZoom: 19,
      attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors'
    }).addTo(map);
    tiles.on("tileerror", () => {
      tileWarning.hidden = false;
      tileWarning.textContent = "Some background map tiles could not be loaded. Saved call locations are still shown.";
    });
    const layer = L.layerGroup().addTo(map);
    const currentMap = map;

    function draw() {
      layer.clearLayers();
      if (mapMode === "heatmap") {
        const heat = L.layerGroup();
        const canvas = document.createElement("canvas");
        canvas.className = "heat-layer leaflet-zoom-hide";
        const HeatLayer = L.Layer.extend({
          onAdd(m) {
            m.getPanes().overlayPane.appendChild(canvas);
            m.on("moveend zoomend resize viewreset", this.redraw, this);
            this.redraw();
          },
          onRemove(m) {
            m.off("moveend zoomend resize viewreset", this.redraw, this);
            canvas.remove();
          },
          redraw() {
            const size = currentMap.getSize();
            const origin = currentMap.containerPointToLayerPoint([0, 0]);
            L.DomUtil.setPosition(canvas, origin);
            canvas.width = size.x;
            canvas.height = size.y;
            const ctx = canvas.getContext("2d");
            ctx.clearRect(0, 0, size.x, size.y);
            mapped.forEach(c => {
              const p = currentMap.latLngToContainerPoint([c.latitude, c.longitude]);
              const radius = 32;
              const g = ctx.createRadialGradient(p.x, p.y, 0, p.x, p.y, radius);
              g.addColorStop(0, "rgba(210,50,30,0.65)");
              g.addColorStop(1, "rgba(210,50,30,0)");
              ctx.fillStyle = g;
              ctx.fillRect(p.x - radius, p.y - radius, radius * 2, radius * 2);
            });
          }
        });
        heat.addLayer(new HeatLayer());
        layer.addLayer(heat);
        return;
      }
      const groups = [];
      mapped.forEach(c => {
        const point = currentMap.latLngToContainerPoint([c.latitude, c.longitude]);
        let group = groups.find(g => Math.hypot(g.point.x - point.x, g.point.y - point.y) < 42);
        if (!group) {
          group = {point, calls: []};
          groups.push(group);
        }
        group.calls.push(c);
      });
      groups.forEach(g => {
        const count = g.calls.length;
        const lat = g.calls.reduce((n, c) => n + c.latitude, 0) / count;
        const lon = g.calls.reduce((n, c) => n + c.longitude, 0) / count;
        const size = count > 1 ? 38 : 22;
        const icon = L.divIcon({
          className: count > 1 ? "cluster-marker" : "call-marker",
          html: count > 1 ? String(count) : "",
          iconSize: [size, size], iconAnchor: [size / 2, size / 2]
        });
        const marker = L.marker([lat, lon], {
          icon, title: count > 1 ? `${count} calls` : `${g.calls[0].call_type} — ${g.calls[0].location}`,
          alt: count > 1 ? `${count} calls` : g.calls[0].call_type
        });
        marker.bindPopup(() => popup(g.calls), {maxWidth: 300});
        layer.addLayer(marker);
      });
    }
    if (previousView) currentMap.setView(previousView.center, previousView.zoom);
    else if (mapped.length) {
      currentMap.fitBounds(L.latLngBounds(mapped.map(c => [c.latitude, c.longitude])), {padding: [40, 40], maxZoom: 14});
    }
    // Clusters depend only on zoom. Redrawing after a pan would also close open popups.
    currentMap.on("zoomend", () => { if (mapMode === "clusters") draw(); });
    draw();
    return draw;
  }

  function beatLink() {
    const p = el("p", null, "note");
    const a = link("View the county police beat map (PDF)", "https://cdn.chesterfield.gov/pdcalls@2.0.1/docs/police-beats.pdf");
    a.target = "_blank";
    a.rel = "noopener noreferrer";
    p.append(a);
    return p;
  }
  function bars(items, filterKey, label = v => v, limit = 15) {
    const box = el("div");
    if (!items.length || items.every(i => !i.count)) {
      box.append(el("p", "No data for the selected filters.", "muted"));
      return box;
    }
    const max = Math.max(...items.map(i => i.count), 1);
    items.slice(0, limit).forEach(item => {
      const row = el("div", null, "bar-row");
      const name = label(item.name);
      const canFilter = filterKey && !(path() === "/history" && filterKey === "beat");
      const lab = canFilter ? button(name, () => applyFilter(filterKey, item.name), "bar-label") : el("span", name, "bar-label");
      const track = el("div", null, "bar-track");
      const fill = el("div", null, "bar-fill");
      fill.style.width = `${item.count / max * 100}%`;
      track.append(fill);
      row.append(lab, track, el("span", item.count, "bar-count"));
      box.append(row);
    });
    if (items.length > limit) box.append(el("p", `Showing ${limit} of ${items.length}.`, "note"));
    return box;
  }
  function columns(items, label = v => v) {
    const box = el("div", null, "columns");
    const max = Math.max(...items.map(i => i.count), 1);
    items.forEach(item => {
      const col = el("div", null, "column");
      col.title = `${label(item.name)}: ${item.count} calls`;
      const area = el("div", null, "column-area");
      const fill = el("div", null, "column-fill");
      fill.style.height = `${item.count / max * 100}%`;
      area.append(fill);
      col.append(el("span", item.count), area, el("span", label(item.name), "column-label"));
      box.append(col);
    });
    return box;
  }
  function shortDate(value) {
    const [y, m, d] = value.split("-").map(Number);
    return new Date(Date.UTC(y, m - 1, d)).toLocaleDateString("en-US", {month: "short", day: "numeric", timeZone: "UTC"});
  }
  function renderStatistics(container, s, historical = false) {
    if (!s.total) {
      const panel = el("section", null, "panel");
      panel.append(empty("No statistics available", "There are no calls matching the current filters."));
      container.append(panel);
      return;
    }
    const grid = el("div", null, "charts");
    function chart(title, content, note, wide = false) {
      const panel = el("section", null, "panel" + (wide ? " wide" : ""));
      panel.append(el("h2", title));
      if (note) {
        if (note instanceof Node) panel.append(note);
        else panel.append(el("p", note, "note"));
      }
      panel.append(content);
      grid.append(panel);
    }
    const daily = s.daily.slice(-60);
    const weekly = s.weekly.slice(-52);
    chart("Calls per day", columns(daily, shortDate), s.daily.length > 60 ? "Latest 60 plotted days. Use date filters to view earlier periods." : null, true);
    chart("Calls per week", columns(weekly, shortDate), "Weeks begin on Monday.", true);
    chart("Categories", bars(s.categories, "category"));
    chart("Call types", bars(s.types, "type"));
    if (!historical) {
      chart("Hour of day", columns(s.hours, h => String(h).padStart(2, "0")), "Eastern Time, 24-hour clock.", true);
      const days = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];
      chart("Day of week", columns(s.weekdays, d => days[Number(d)]));
      chart("Police beats", bars(s.beats, "beat", beat), beatLink());
    } else {
      const days = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];
      chart("Day of week", columns(s.weekdays, d => days[Number(d)]));
    }
    chart("Most frequent streets", bars(s.streets, "street"), "An intersection call is counted once for each street.");
    chart("Location accuracy", bars(s.precision, null, precision));
    if (pub && data && data.withheld_count) {
      chart("Withheld calls", el("p", `${data.withheld_count} sensitive or unrecognized calls from the retained public period are omitted from detailed listings. This count is not affected by filters.`));
    }
    container.append(grid);
  }

  function renderDetail(c) {
    destroyMap();
    $("summary").replaceChildren();
    const stack = el("div", null, "stack");
    const back = link("← Back to recent calls", routeUrl("/") + query());
    stack.append(back);
    const panel = el("section", null, "panel");
    panel.append(el("h2", c.call_type));
    const dl = el("dl");
    const fields = [
      ["County call ID", c.county_id], ["Category", c.category],
      ["Approximate location", c.location], ["Received", fmt(c.received_at)],
      ["Listing", listing(c)], ["County status", c.status],
      ["Priority", c.priority], ["Police beat", beat(c.beat)],
      ["First seen", fmt(c.first_seen)], ["Last seen", fmt(c.last_seen)],
      ["Map location", precision(c.precision)],
      ["Source", c.source === "legacy" ? "Imported from the previous police bot" : "Chesterfield County active calls"]
    ];
    fields.forEach(([k, v]) => dl.append(el("dt", k), el("dd", v || "Unknown")));
    panel.append(dl);
    stack.append(panel);
    if (c.latitude !== null && c.longitude !== null) {
      const mapPanel = el("section", null, "panel");
      stack.append(mapPanel);
      $("content").replaceChildren(stack);
      renderMap(mapPanel, [c], null, true);
    }
    const historyPanel = el("section", null, "panel");
    historyPanel.append(el("h2", "Observed changes"));
    historyPanel.append(makeTable(["Observed", "Call type", "County status", "Priority", "Listing"],
      c.history.map(h => {
        const tr = el("tr");
        [fmt(h.observed_at), h.call_type, h.status || "Unknown", h.priority || "Unknown", listing(h)]
          .forEach(v => tr.append(el("td", v)));
        return tr;
      })));
    stack.append(historyPanel);
    $("content").replaceChildren(stack);
    if (map) map.invalidateSize();
  }

  function duration(seconds) {
    const minutes = Math.round(seconds / 60);
    if (minutes < 60) return `${minutes} min`;
    const hours = Math.floor(minutes / 60);
    return `${hours} hr ${minutes % 60} min`;
  }
  function renderCollection(status) {
    const panel = el("section", null, "panel");
    panel.append(el("h2", "Recent collection runs"));
    panel.append(el("p", `The collector checks every ${Math.round(status.interval / 60 * 10) / 10} minutes. Calls that begin and end while collection is stopped may be missing.`, "note"));
    if (!status.runs.length) panel.append(empty("No collection runs yet", "The first collection has not finished.", false));
    else panel.append(makeTable(["Finished", "Result", "Active calls", "New calls", "Attempts", "Details"],
      status.runs.map(r => {
        const tr = el("tr");
        const result = el("td");
        result.append(el("span", r.success ? "Success" : "Failed", "badge " + (r.success ? "active" : "failed")));
        tr.append(el("td", fmt(r.finished_at)), result, el("td", r.success ? r.call_count : "—"),
          el("td", r.success ? r.new_count : "—"), el("td", r.attempts),
          el("td", r.error || (r.gap_seconds ? `Collection gap: ${duration(r.gap_seconds)}` : "—")));
        return tr;
      })));
    $("content").replaceChildren(panel);
  }

  function applyForm(replace = false) {
    const params = new URLSearchParams();
    for (const k of keys) {
      const value = form.elements[k].value.trim();
      if (value) params.set(k, value);
    }
    if (params.get("from") && params.get("to") && params.get("from") > params.get("to")) {
      showError("The start date must be on or before the end date.");
      return;
    }
    navigate(routeUrl(path()) + query(params), replace);
  }
  form.addEventListener("submit", event => {
    event.preventDefault();
    applyForm();
  });
  form.elements.q.addEventListener("input", () => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => {
      if (form.elements.q.value.trim() !== (filters().get("q") || "")) applyForm(true);
    }, 250);
  });
  form.querySelectorAll("select, input[type=date]").forEach(input => {
    input.addEventListener("change", () => form.requestSubmit());
  });
  $("reset").addEventListener("click", resetFilters);
  $("more").addEventListener("click", () => showExtra($("extra-filters").hidden));

  document.addEventListener("click", event => {
    const a = event.target.closest("a");
    if (!a || event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey || a.target === "_blank" || a.hasAttribute("download")) return;
    const url = new URL(a.href, location.href);
    if (url.origin !== location.origin) return;
    const route = routeFrom(url.pathname);
    if (pages[route] || /^\/calls\/\d+$/.test(route)) {
      event.preventDefault();
      navigate(url.pathname + url.search);
      window.scrollTo(0, 0);
    }
  });
  window.addEventListener("popstate", () => { page = 1; syncForm(); load(); });

  $("subscribe").addEventListener("click", async () => {
    const params = path() === "/history" ? new URLSearchParams() : filters();
    let url = location.origin + "/feed.xml" + query(params);
    let fallback = false;
    if (pub) {
      try {
        const feed = await pub.feed(params);
        url = feed.url;
        fallback = feed.fallback;
      } catch (err) {
        showError(err.message);
        return;
      }
    }
    $("rss-url").value = url;
    $("open-rss").href = url;
    $("copy-status").textContent = fallback ? "Showing the main feed because this combination of filters has no separate feed." : "";
    $("rss-dialog").showModal();
  });
  $("close-rss").addEventListener("click", () => $("rss-dialog").close());
  $("copy-rss").addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText($("rss-url").value);
      $("copy-status").textContent = "Feed address copied.";
    } catch {
      $("rss-url").select();
      $("copy-status").textContent = "Select and copy the feed address above.";
    }
  });

  syncForm();
  load();
  function refresh() {
    if (document.hidden) return;
    refreshAgo();
    load(true);
  }
  // The public site is rebuilt every 15 minutes, so it needs fewer checks.
  setInterval(refresh, pub ? 120000 : 30000);
  document.addEventListener("visibilitychange", refresh);
  // Fetch the map library early when someone is about to open the map.
  const mapLink = document.querySelector('[data-nav="/map"]');
  for (const type of ["pointerenter", "focus", "touchstart"]) {
    mapLink.addEventListener(type, () => loadLeaflet().catch(() => {}), {once: true, passive: true});
  }
})();
