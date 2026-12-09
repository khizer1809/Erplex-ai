(function () {
  var API = window.RAG_API || "__BACKEND_URL__"; // backend URL (baked in by deploy.py; same-origin when served by the backend)
  var LOCAL = (!window.RAG_API && /^http:\/\/(127\.0\.0\.1|localhost)/.test(API)) ? {targetAddressSpace: "loopback"} : {};
  var $ = function (id) { return document.getElementById(id); };
  var root = $("rag-root"), msgs = $("rag-msgs"), form = $("rag-form"), input = $("rag-q"), listEl = $("rag-list"), titleEl = $("rag-title");
  var convs = [], activeId = null, busy = null, token = null, me = null;
  var PREVIEW = 99; // rows shown in the chat
  var reports = [], dialog = $("rag-report"); // rows behind each "Show full report" button
  var SUGGESTIONS = ["How many records per contact status?", "Top 5 cities by number of organizations", "Which lead source brings the most records?", "How many calls were made today?"];

  function store(k, v) { try { if (v == null) localStorage.removeItem(k); else localStorage.setItem(k, v); } catch (e) {} }
  function load(k) { try { return localStorage.getItem(k); } catch (e) { return null; } }
  function esc(s) { return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) { return {"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]; }); }

  function api(path, opts) {
    opts = Object.assign({}, LOCAL, opts || {});
    opts.headers = Object.assign({}, opts.headers || {});
    if (opts.body && typeof opts.body !== "string") { opts.body = JSON.stringify(opts.body); opts.headers["Content-Type"] = "application/json"; }
    if (token) opts.headers["Authorization"] = "Bearer " + token;
    return fetch(API + path, opts).then(function (r) {
      return r.json().catch(function () { return {}; }).then(function (j) {
        if (r.status === 401 && path !== "/auth/login") { showLogin("Please sign in again."); }
        if (!r.ok) throw new Error(j.detail || r.status);
        return j;
      });
    });
  }

  // ---------- theme: light, dark or the computer's own; kept in this browser, so the sign-in screen has it too
  var THEMES = {light: "☀ Light", dark: "☾ Dark", system: "◐ System"};
  var theme = THEMES[load("rag_theme")] ? load("rag_theme") : "light";
  var systemDark = window.matchMedia("(prefers-color-scheme: dark)");
  function paintTheme() {
    root.classList.toggle("dark", theme === "dark" || (theme === "system" && systemDark.matches));
    $("rag-theme").textContent = THEMES[theme];
    $("rag-theme").title = "Theme: " + theme + " (click to change)";
  }
  $("rag-theme").addEventListener("click", function () {
    var all = Object.keys(THEMES);
    theme = all[(all.indexOf(theme) + 1) % all.length];
    store("rag_theme", theme); paintTheme();
  });
  systemDark.addEventListener("change", paintTheme);
  paintTheme();

  // ---------- rendering helpers
  function md(text) { // minimal safe markdown: **bold**, "- " bullets, paragraphs (escaped first)
    var out = [], inList = false;
    String(text || "").split(/\r?\n/).forEach(function (line) {
      var raw = line.trim(), t = esc(raw).replace(/\*\*(.+?)\*\*/g, "<b>$1</b>");
      if (/^(-|•|\*)\s+/.test(raw)) { if (!inList) { out.push("<ul>"); inList = true; } out.push("<li>" + t.replace(/^(-|•|\*)\s+/, "") + "</li>"); return; }
      if (inList) { out.push("</ul>"); inList = false; }
      if (t) out.push("<p>" + t + "</p>");
    });
    if (inList) out.push("</ul>");
    return out.join("");
  }
  function label(k) { return k.indexOf("_") < 0 ? k : k.replace(/_/g, " ").replace(/\b\w/g, function (c) { return c.toUpperCase(); }); }
  function cell(v) {
    if (v == null || v === "") return {t: "—", num: false, empty: true};
    if (typeof v === "number") return {t: v.toLocaleString("en-US"), num: true};
    return {t: String(v), num: false};
  }
  function table(rows, full, title, flat) {
    if (!rows || !rows.length) return "<div class='rag-empty'>No matching records.</div>";
    var cols = Object.keys(rows[0]);
    // report with totals: the last row is "Grand Total" (added by the backend), usually with a "Grand Total" column too
    var pivot = cols.length > 2 && rows[rows.length - 1][cols[0]] === "Grand Total";
    var gt = pivot && cols[1] === "Grand Total" ? 1 : -1;
    var head, SEP = " / ", grouped = cols.some(function (c) { return c.indexOf(SEP) > 0; });
    if (grouped) { // "Qualified / Yes" -> a "Qualified" header over a "Yes" header (like an Excel pivot)
      var top = "", sub = "";
      for (var h = 0; h < cols.length; ) {
        var cut = cols[h].indexOf(SEP);
        if (cut < 0) { top += "<th data-c='" + h + "' rowspan='2'" + (h === gt ? " class='gt'" : "") + ">" + esc(label(cols[h])) + "</th>"; h++; continue; }
        var g = cols[h].slice(0, cut), e = h;
        while (e < cols.length && cols[e].indexOf(SEP) > 0 && cols[e].slice(0, cols[e].indexOf(SEP)) === g) { sub += "<th data-c='" + e + "'>" + esc(cols[e].slice(cols[e].indexOf(SEP) + SEP.length)) + "</th>"; e++; }
        top += "<th class='hgroup' colspan='" + (e - h) + "'>" + esc(g) + "</th>"; h = e;
      }
      head = top + "</tr><tr>" + sub;
    } else head = cols.map(function (c, i) { return "<th data-c='" + i + "'" + (i === gt ? " class='gt'" : "") + ">" + esc(label(c)) + "</th>"; }).join("");
    var nd = 0; // the name columns come first; the first number column ends them
    while (nd < cols.length - 1 && typeof rows[0][cols[nd]] !== "number" && cols[nd] !== "Grand Total") nd++;
    if (flat || (!pivot && nd === cols.length - 1 && typeof rows[0][cols[nd]] !== "number")) nd = 0; // a plain list or a filtered report is not merged
    var span = []; // "merge and center": the same name on consecutive rows becomes one centered cell (span[col][row] = rows it covers, 0 = covered)
    function tr(r, isTotal, n) {
      var first = !isTotal && span[0] && span[0][n] > 1, cls = isTotal ? " class='gtrow'" : first ? " class='gstart'" : "";
      return "<tr" + cls + ">" + cols.map(function (c, i) {
        var x = cell(r[c]), s = isTotal || i >= nd ? 1 : span[i][n];
        if (s === 0) return ""; // covered by the cell above
        if (s > 1) return "<td class='merge' rowspan='" + s + "'>" + esc(x.t) + "</td>";
        return "<td class='" + (x.num ? "n" : "") + (x.empty ? " e" : "") + (i === gt ? " gt" : "") + "'>" + esc(x.t) + "</td>";
      }).join("") + "</tr>";
    }
    var count = pivot ? rows.length - 1 : rows.length;
    var cut = !full && count > PREVIEW;
    var shown = rows.slice(0, cut ? PREVIEW : count);
    var joined = []; // does this column merge anything?
    for (var j = 0; j < nd; j++) { // a name column splits where a merged column to its left splits
      span[j] = [];
      for (var a = 0; a < shown.length; ) {
        var v = shown[a][cols[j]], b = a + 1;
        if (typeof v === "string" && v !== "") while (b < shown.length && shown[b][cols[j]] === v && !(j > 0 && joined[j - 1] && span[j - 1][b] !== 0)) b++;
        span[j][a] = b - a; for (var k = a + 1; k < b; k++) span[j][k] = 0;
        a = b;
      }
      joined[j] = span[j].some(function (s) { return s > 1; });
    }
    var body = shown.map(function (r, n) { return tr(r, false, n); }).join("");
    if (cut) body += "<tr class='rag-more'><td colspan='" + cols.length + "'>&hellip;</td></tr>";
    if (pivot) body += tr(rows[count], true); // the total always covers every row, not only the ones shown
    var note = count.toLocaleString("en-US") + " row" + (count === 1 ? "" : "s") + (cut ? " (showing the first " + PREVIEW + ")" : "");
    var more = !full && count > 1 ? "<button type='button' class='rag-full' data-title='" + esc(title || "") + "' data-r='" + (reports.push(rows) - 1) + "'>" + (cut ? "Show full report" : "Show report") + "</button>" : "";
    return "<div class='rag-tcap'>" + note + "</div><div class='rag-twrap'><table" + (pivot ? " class='pivot'" : "") + "><thead><tr>" + head + "</tr></thead><tbody>" + body + "</tbody></table></div>" + more;
  }

  function scrollDown() { msgs.scrollTop = msgs.scrollHeight; }
  function icon(path) { return "<svg viewBox='0 0 24 24' width='16' height='16' fill='none' stroke='currentColor' stroke-width='1.8' stroke-linecap='round' stroke-linejoin='round' aria-hidden='true'>" + path + "</svg>"; }
  var ICONS = {copy: ["Copy", "<rect x='9' y='9' width='11' height='11' rx='2'/><path d='M5 15V6a2 2 0 0 1 2-2h8'/>"],
               share: ["Share with admin", "<path d='M12 15V4M8 8l4-4 4 4M5 13v6a1 1 0 0 0 1 1h12a1 1 0 0 0 1-1v-6'/>"],
               save: ["Save prompt", "<path d='M6 4h12v16l-6-4-6 4z'/>"],
               clock: ["Add to scheduled reports", "<circle cx='12' cy='13' r='8'/><path d='M12 9v4l3 2M10 2h4M12 2v3'/>"],
               pin: ["Pin", "<path d='M9 4h6l-1 6 4 4H6l4-4zM12 14v6'/>"],
               schedules: ["Scheduled reports", "<rect x='4' y='5' width='16' height='15' rx='2'/><path d='M4 10h16M8 3v4M16 3v4M9 15l2 2 4-4'/>"],
               saved: ["Saved prompts", "<path d='M6 4h12v16l-6-4-6 4z'/>"],
               memory: ["Memory", "<path d='M12 3a6 6 0 0 0-4 10.5V16h8v-2.5A6 6 0 0 0 12 3zM9 20h6'/>"],
               edit: ["Edit prompt", "<path d='M4 20l4-1L19 8a2.1 2.1 0 0 0-3-3L5 16z'/>"]};
  function addUser(text, received) { // a prompt in a chat shared with me cannot be shared onwards
    var d = document.createElement("div"); d.className = "rag-row rag-user";
    d.innerHTML = "<div class='rag-ucol'><div class='rag-bubble'>" + esc(text) + "</div><div class='rag-uacts'>" +
      (received ? ["copy", "save", "clock", "edit"] : ["copy", "save", "clock", "share", "edit"]).map(function (a) {
        return "<button type='button' data-act='" + a + "' title='" + ICONS[a][0] + "' aria-label='" + ICONS[a][0] + "'>" + icon(ICONS[a][1]) + "</button>";
      }).join("") + "</div></div>";
    msgs.appendChild(d); scrollDown();
  }
  var choiceSeq = 0;
  var asks = [], askBox = $("rag-ask"); // "which one do you mean?" is asked in a popup
  function openAsk(i) {
    var a = asks[i]; if (!a) return;
    $("rag-ask-q").textContent = a.question; $("rag-ask-body").innerHTML = choiceHtml(a.options);
    if (!askBox.open) askBox.showModal();
  }
  function choiceHtml(options) { // pick one, then a Submit button appears
    var name = "rag-c" + (choiceSeq++);
    return "<form class='rag-choice'>" + options.map(function (o) {
      return "<label class='rag-opt'><input type='radio' name='" + name + "' value='" + esc(o.value) + "'><span>" + esc(o.label) + "</span></label>";
    }).join("") + "<button type='submit' class='rag-choice-go' hidden>Submit</button></form>";
  }
  function csv(rows) {
    var cols = Object.keys(rows[0]);
    function q(v) {
      var t = v == null ? "" : String(v);
      if (/^[=+\-@]/.test(t) && !/^[+\-]?[\d\s().\-]+$/.test(t)) t = "'" + t; // text from the ERP must never run as a formula
      return '"' + t.replace(/"/g, '""') + '"';
    }
    return [cols.map(function (c) { return q(label(c)); }).join(",")].concat(rows.map(function (r) { return cols.map(function (c) { return q(r[c]); }).join(","); })).join("\r\n");
  }
  function save(blob, name) {
    var a = document.createElement("a");
    a.href = URL.createObjectURL(blob); a.download = name;
    document.body.appendChild(a); a.click(); a.remove(); setTimeout(function () { URL.revokeObjectURL(a.href); }, 1000);
  }
  function today() { return new Date().toISOString().slice(0, 10); }
  function download(rows, title) {
    save(new Blob(["\ufeff" + csv(rows)], {type: "text/csv;charset=utf-8"}),
      "report-" + (title ? title.replace(/[^\w-]+/g, "-") + "-" : "") + today() + ".csv");
  }
  // ---------- Excel file with one sheet per table (an .xlsx is a zip of XML files; stored without compression)
  function xml(v) { return esc(String(v).replace(/[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]/g, "")); }
  function sheetNames(titles) { // Excel: at most 31 characters, none of []:*?/\ and no two alike
    var used = {};
    return titles.map(function (title) {
      var base = String(title || "").replace(/[\[\]:*?\/\\]/g, " ").replace(/^['\s]+|['\s]+$/g, "") || "Report";
      var name = base.slice(0, 31), n = 2;
      while (used[name.toLowerCase()]) { var end = " (" + n++ + ")"; name = base.slice(0, 31 - end.length) + end; }
      used[name.toLowerCase()] = true;
      return name;
    });
  }
  function sheetXml(rows) {
    var cols = rows.length ? Object.keys(rows[0]) : [];
    function c(v) { // text is stored as text, so it can never run as a formula
      if (typeof v === "number" && isFinite(v)) return "<c><v>" + v + "</v></c>";
      return v == null || v === "" ? "<c/>" : "<c t='inlineStr'><is><t xml:space='preserve'>" + xml(v) + "</t></is></c>";
    }
    var lines = rows.length ? [cols.map(label)].concat(rows.map(function (r) { return cols.map(function (k) { return r[k]; }); })) : [["No matching records."]];
    return "<worksheet xmlns='http://schemas.openxmlformats.org/spreadsheetml/2006/main'><sheetData>" +
      lines.map(function (l) { return "<row>" + l.map(c).join("") + "</row>"; }).join("") + "</sheetData></worksheet>";
  }
  function zip(files) {
    var enc = new TextEncoder(), parts = [], central = [], offset = 0, size = 0;
    function crc(b) { var c = -1; for (var i = 0; i < b.length; i++) { c ^= b[i]; for (var k = 0; k < 8; k++) c = (c >>> 1) ^ (0xedb88320 & -(c & 1)); } return ~c >>> 0; }
    function head(fields) { // [value, bytes] pairs, little-endian
      var out = [];
      fields.forEach(function (f) { for (var i = 0; i < f[1]; i++) out.push((f[0] >>> (8 * i)) & 255); });
      return new Uint8Array(out);
    }
    files.forEach(function (f) {
      var name = enc.encode(f[0]), data = enc.encode("<?xml version='1.0' encoding='UTF-8' standalone='yes'?>" + f[1]);
      var common = [[20, 2], [0, 2], [0, 2], [0, 2], [33, 2], [crc(data), 4], [data.length, 4], [data.length, 4], [name.length, 2], [0, 2]];
      var local = head([[0x04034b50, 4]].concat(common));
      var entry = head([[0x02014b50, 4], [20, 2]].concat(common, [[0, 2], [0, 2], [0, 2], [0, 4], [offset, 4]]));
      parts.push(local, name, data); central.push(entry, name);
      offset += local.length + name.length + data.length; size += entry.length + name.length;
    });
    var end = head([[0x06054b50, 4], [0, 2], [0, 2], [files.length, 2], [files.length, 2], [size, 4], [offset, 4], [0, 2]]);
    return parts.concat(central, [end]);
  }
  function xlsx(sections) {
    var names = sheetNames(sections.map(function (s) { return s.title; }));
    var main = "http://schemas.openxmlformats.org/", rel = main + "officeDocument/2006/relationships", type = "application/vnd.openxmlformats-officedocument.spreadsheetml.";
    var files = [
      ["[Content_Types].xml", "<Types xmlns='" + main + "package/2006/content-types'><Default Extension='rels' ContentType='application/vnd.openxmlformats-package.relationships+xml'/><Default Extension='xml' ContentType='application/xml'/><Override PartName='/xl/workbook.xml' ContentType='" + type + "sheet.main+xml'/>" +
        names.map(function (n, i) { return "<Override PartName='/xl/worksheets/sheet" + (i + 1) + ".xml' ContentType='" + type + "worksheet+xml'/>"; }).join("") + "</Types>"],
      ["_rels/.rels", "<Relationships xmlns='" + main + "package/2006/relationships'><Relationship Id='rId1' Type='" + rel + "/officeDocument' Target='xl/workbook.xml'/></Relationships>"],
      ["xl/workbook.xml", "<workbook xmlns='" + main + "spreadsheetml/2006/main' xmlns:r='" + rel + "'><sheets>" +
        names.map(function (n, i) { return "<sheet name='" + xml(n) + "' sheetId='" + (i + 1) + "' r:id='rId" + (i + 1) + "'/>"; }).join("") + "</sheets></workbook>"],
      ["xl/_rels/workbook.xml.rels", "<Relationships xmlns='" + main + "package/2006/relationships'>" +
        names.map(function (n, i) { return "<Relationship Id='rId" + (i + 1) + "' Type='" + rel + "/worksheet' Target='worksheets/sheet" + (i + 1) + ".xml'/>"; }).join("") + "</Relationships>"]];
    return zip(files.concat(sections.map(function (s, i) { return ["xl/worksheets/sheet" + (i + 1) + ".xml", sheetXml(s.rows || [])]; })));
  }
  // ---------- end Excel
  // ---------- report filters (like Excel's) for the full report window
  function fkey(v) { return v == null ? "" : String(v); }
  function compare(a, b) { return typeof a === "number" && typeof b === "number" ? a - b : String(a).localeCompare(String(b), "en", {numeric: true, sensitivity: "base"}); }
  function isTotalled(rows) { return rows.length > 0 && rows[rows.length - 1][Object.keys(rows[0])[0]] === "Grand Total"; }
  function passes(row, filters, skip) { return Object.keys(filters).every(function (c) { return c === skip || filters[c][fkey(row[c])] === true; }); }
  function filterRows(rows, filters, sort) { // a Grand Total row stays last and is added up again from the rows kept
    var total = isTotalled(rows) ? rows[rows.length - 1] : null, data = total ? rows.slice(0, -1) : rows;
    var out = data.filter(function (r) { return passes(r, filters); });
    if (sort) out.sort(function (a, b) {
      var x = a[sort.col], y = b[sort.col], ex = fkey(x) === "", ey = fkey(y) === "";
      return ex || ey ? ex - ey : compare(x, y) * sort.dir; // blanks stay last
    });
    if (!total || !out.length) return out;
    var sum = {};
    Object.keys(total).forEach(function (c) { // a column without a total (a percentage, say) stays without one
      sum[c] = typeof total[c] !== "number" || out.length === data.length ? total[c]
        : Math.round(out.reduce(function (n, r) { return n + (Number(r[c]) || 0); }, 0) * 1e6) / 1e6;
    });
    return out.concat([sum]);
  }
  // ---------- end filters
  function actionsHtml(rows, title) { return "<div class='rag-actions'><button type='button' class='rag-edit-btn' data-focus=''>Edit report</button><button type='button' class='rag-edit-btn' data-focus='1'>+ Add field</button><button type='button' class='rag-sched-btn'>Schedule</button>" + (rows && rows.length ? "<button type='button' class='rag-csv' data-title='" + esc(title || "") + "' data-r='" + (reports.push(rows) - 1) + "'>Download for Excel</button>" : "") + "</div>"; }
  function assistantHtml(answer, intent, rows, sections, options, editable) {
    var withOptions = options && options.length;
    if (withOptions) answer = String(answer || "").split("\n")[0]; // the options are shown as buttons below, not as a numbered list
    var h = answer ? "<div class='rag-answer'>" + md(answer) + "</div>" : "";
    if (withOptions) h += "<button type='button' class='rag-ask-open' data-a='" + (asks.push({question: answer, options: options}) - 1) + "'>Choose an option</button>";
    if (sections && sections.length) {
      h += "<button type='button' class='rag-xlsx' data-r='" + (reports.push(sections) - 1) + "'>Download all reports</button>";
      if (editable) h += "<div class='rag-tcap'>Edit report and Add field change all " + sections.length + " tables.</div>";
      sections.forEach(function (s) { h += "<div class='rag-sec'><div class='rag-sec-title'>" + esc(s.title) + "</div>" + table(s.rows, false, s.title) + (editable ? actionsHtml(s.rows, s.title) : "") + "</div>"; });
    } else if (intent === "data") h += table(rows);
    if (editable && intent === "data" && !(sections && sections.length)) h += actionsHtml(rows); // only the latest report can be edited
    return h || "<p>Done.</p>";
  }
  function addAssistant(html) {
    var d = document.createElement("div"); d.className = "rag-row rag-bot";
    d.innerHTML = "<div class='rag-avatar'>AI</div><div class='rag-content'>" + html + "</div>";
    msgs.appendChild(d); scrollDown(); return d.querySelector(".rag-content");
  }
  function showEmpty() {
    reports.length = 0;
    msgs.innerHTML = "<div class='rag-empty-state'><div class='rag-logo'>AI</div><h2>How can I help with Partner Directory?</h2>" +
      "<div class='rag-chips'>" + SUGGESTIONS.map(function (s) { return "<button type='button' class='rag-chip'>" + esc(s) + "</button>"; }).join("") + "</div></div>";
  }

  // ---------- conversation list (sidebar)
  // Pins, saved prompts and the sidebar layout are this browser's, kept separately for each user.
  // shortcut: not shared between computers, move them to the ERP if people use more than one
  var NAV = ["schedules", "saved", "memory"], RECENT = 15, showAll = false;
  var prefs = {order: NAV.slice(), hidden: [], pinned: [], saved: [], seen: 0};
  function loadPrefs() {
    var p = {};
    try { p = JSON.parse(load("rag_prefs:" + me.user)) || {}; } catch (e) {}
    function list(v) { return Array.isArray(v) ? v : []; }
    var order = list(p.order).filter(function (k) { return NAV.indexOf(k) >= 0; });
    prefs = {order: order.concat(NAV.filter(function (k) { return order.indexOf(k) < 0; })), hidden: list(p.hidden), pinned: list(p.pinned), saved: list(p.saved), seen: +p.seen || 0};
  }
  function keepPrefs() { if (me) store("rag_prefs:" + me.user, JSON.stringify(prefs)); }
  function row(c) {
    var pinned = prefs.pinned.indexOf(c.id) >= 0;
    return "<div class='rag-item" + (c.id === activeId ? " active" : "") + "' data-id='" + esc(c.id) + "'><span class='rag-item-title'></span><span class='rag-item-actions'><button type='button' data-act='pin' title='" + (pinned ? "Unpin" : "Pin") + "' aria-label='" + (pinned ? "Unpin" : "Pin") + "'" + (pinned ? " class='on'" : "") + ">" + icon(ICONS.pin[1]) + "</button><button type='button' data-act='rename' title='Rename'>&#9998;</button><button type='button' data-act='delete' title='Delete'>&#128465;</button></span></div>";
  }
  function renderList() {
    var find = $("rag-search").value.trim().toLowerCase();
    var found = convs.filter(function (c) { return !find || String(c.title).toLowerCase().indexOf(find) >= 0; });
    var pinned = found.filter(function (c) { return prefs.pinned.indexOf(c.id) >= 0; });
    var rest = found.filter(function (c) { return prefs.pinned.indexOf(c.id) < 0; });
    var shown = find || showAll ? rest : rest.slice(0, RECENT);
    var html = pinned.length ? "<div class='rag-group'>Pinned</div>" + pinned.map(row).join("") : "";
    if (shown.length) html += "<div class='rag-group'>Recents</div>" + shown.map(row).join("");
    if (shown.length < rest.length) html += "<button type='button' class='rag-show-more'>Show more</button>";
    listEl.innerHTML = html || "<div class='rag-none'>" + (find ? "No chat has that title" : "No conversations yet") + "</div>";
    // titles go in as text, never as HTML
    var order = pinned.concat(shown);
    listEl.querySelectorAll(".rag-item-title").forEach(function (el, i) { el.textContent = el.title = order[i].title; });
  }
  function refreshList() { return api("/chats").then(function (l) { convs = l; renderList(); }).catch(function () {}); }

  function linkedChat() { var m = /^#chat=([0-9a-f]{32})$/.exec(location.hash); return m ? m[1] : null; }
  function setLink(id) { // each chat has its own address: a refresh or a bookmark brings it back
    window.history.replaceState(window.history.state, "", location.pathname + location.search + (id ? "#chat=" + id : ""));
  }
  function openLinked(id) { if (id && id !== activeId && convs.some(function (c) { return c.id === id; })) openChat(id); } // only your own chats
  window.addEventListener("hashchange", function () { openLinked(linkedChat()); });
  function openChat(id) {
    return api("/chats/" + id).then(function (j) {
      activeId = id; setLink(id); titleEl.textContent = j.conversation.title; msgs.innerHTML = ""; reports.length = 0;
      j.messages.forEach(function (m) {
        var last = m === j.messages[j.messages.length - 1]; // a question still waiting for its answer keeps its buttons
        if (m.role === "user") addUser(m.content); else addAssistant(assistantHtml(m.content, m.intent, m.rows, m.sections, last ? m.options : null, last));
      });
      if (!j.messages.length) showEmpty();
      renderList(); root.classList.remove("side-open"); scrollDown();
    });
  }
  function newChat() {
    activeId = null; setLink(null); titleEl.textContent = "New chat"; showEmpty(); renderList(); root.classList.remove("side-open"); input.focus();
  }

  listEl.addEventListener("click", function (e) {
    if (e.target.closest(".rag-show-more")) { showAll = true; renderList(); return; }
    var item = e.target.closest(".rag-item"); if (!item) return;
    var id = item.getAttribute("data-id"), act = e.target.closest("button") && e.target.closest("button").getAttribute("data-act");
    if (act === "pin") {
      var at = prefs.pinned.indexOf(id);
      if (at >= 0) prefs.pinned.splice(at, 1); else prefs.pinned.push(id);
      keepPrefs(); renderList();
    } else if (act === "rename") {
      var cur = convs.filter(function (c) { return c.id === id; })[0];
      var t = window.prompt("Rename conversation", cur ? cur.title : "");
      if (t && t.trim()) api("/chats/" + id, {method: "PATCH", body: {title: t.trim()}}).then(function () { if (id === activeId) titleEl.textContent = t.trim(); return refreshList(); });
    } else if (act === "delete") {
      if (window.confirm("Delete this conversation?")) api("/chats/" + id, {method: "DELETE"}).then(function () { if (id === activeId) newChat(); return refreshList(); });
    } else if (id !== activeId) { openChat(id); }
  });
  msgs.addEventListener("click", function (e) {
    var c = e.target.closest(".rag-chip"), f = e.target.closest(".rag-full"), d = e.target.closest(".rag-csv");
    if (d) download(reports[d.getAttribute("data-r")], d.getAttribute("data-title"));
    var x = e.target.closest(".rag-xlsx");
    if (x) save(new Blob(xlsx(reports[x.getAttribute("data-r")]), {type: "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"}), "reports-" + today() + ".xlsx");
    var o = e.target.closest(".rag-ask-open"); if (o) openAsk(o.getAttribute("data-a"));
    if (c) send(c.textContent);
    if (f) {
      $("rag-report-title").textContent = f.getAttribute("data-title") || titleEl.textContent; // a single table is named like its chat
      openReport(reports[f.getAttribute("data-r")], f.getAttribute("data-title"));
    }
  });
  askBox.addEventListener("change", function (e) { // an option was picked: now the Submit button shows
    var f = e.target.closest(".rag-choice"); if (f) f.querySelector(".rag-choice-go").hidden = false;
  });
  askBox.addEventListener("submit", function (e) {
    var f = e.target.closest(".rag-choice"); if (!f) return;
    e.preventDefault();
    var picked = f.querySelector("input:checked"); if (!picked || busy) return;
    askBox.close();
    send(picked.parentNode.querySelector("span").textContent, picked.value);
  });
  $("rag-ask-close").addEventListener("click", function () { askBox.close(); });
  // ---------- Edit report / Add field
  var editBox = $("rag-edit"), model = null, searchTimer = null;
  function hcell(kind, key, text, sub, move) { return "<th class='xl-h'><div class='xl-t'>" + esc(text) + (sub ? "<small>" + esc(sub) + "</small>" : "") + "</div><div class='xl-b'>" + (move ? "<button type='button' data-k='left' data-t='" + kind + "' data-v='" + esc(key) + "' title='Move left'>&#9664;</button>" : "") + "<button type='button' data-k='" + kind + "' data-v='" + esc(key) + "' title='Remove this column'>&times;</button>" + (move ? "<button type='button' data-k='right' data-t='" + kind + "' data-v='" + esc(key) + "' title='Move right'>&#9654;</button>" : "") + "</div></th>"; }
  function fcell(kind, key, text) { return "<span class='rag-chip2'><span>" + esc(text) + "</span><button type='button' data-k='" + kind + "' data-v='" + esc(key) + "' title='Remove'>&times;</button></span>"; }
  var SEP = " / ", saved = null; // saved = the report as it was when the panel opened
  function mainOf(c) { var i = c.indexOf(SEP); return i < 0 ? "" : c.slice(0, i); }
  function blocks() { // neighbouring sub fields of one main field move together
    var out = [];
    model.columns.forEach(function (c) { var m = mainOf(c), last = out[out.length - 1]; if (m && last && last.main === m) last.cols.push(c); else out.push({main: m, cols: [c]}); });
    return out;
  }
  function moveColumn(name, step, whole) {
    var b = blocks();
    for (var i = 0; i < b.length; i++) {
      var at = b[i].cols.indexOf(name); if (at < 0) continue;
      if (!whole && b[i].main) { var t = at + step; if (t >= 0 && t < b[i].cols.length) { b[i].cols[at] = b[i].cols[t]; b[i].cols[t] = name; } }
      else { var to = i + step; if (to >= 0 && to < b.length && b[to].cols[0] !== model.locked) { var tmp = b[i]; b[i] = b[to]; b[to] = tmp; } }
      break;
    }
    model.columns = [].concat.apply([], b.map(function (x) { return x.cols; }));
  }
  function tool(k, v, text, title, on) { return "<button type='button' data-k='" + k + "' data-v='" + esc(v) + "' title='" + title + "' aria-label='" + title + "'" + (on ? " class='on'" : "") + ">" + text + "</button>"; }
  function tools(c, group) {
    var dir = model.sort[0] === c ? model.sort[1] : "";
    var h = tool("sort", c, dir === "asc" ? "&#9650;" : dir === "desc" ? "&#9660;" : "&#8645;", dir === "asc" ? "Sorted A to Z" : dir === "desc" ? "Sorted Z to A" : "Sort by this column", !!dir);
    if (c !== model.locked) h = tool("mleft", c, "&#9664;", "Move left") + h + tool("mright", c, "&#9654;", "Move right") + tool(group ? "group" : "col", group || c, "&times;", "Remove column", false);
    else if (group) h += tool("group", group, "&times;", "Remove grouping");
    return "<div class='xl-b'>" + h + "</div>";
  }
  function drawEdit() {
    var fl = Object.keys(model.filters).map(function (k) { return fcell("filter", k, k + ": " + model.filters[k]); });
    if (model.date) fl.push(fcell("date", "date", model.date));
    var filters = "<div class='xl-sec'>Filters</div><div class='xl-chips'>" + (fl.join("") || "<span class='rag-none2'>No filters, all dates</span>") + "</div>";
    var addBtn = "<th class='xl-add' rowspan='@R@'><button type='button' id='rag-xl-add'>+ Add field</button></th>";
    if (model.columns.length) { // the report's own columns: a main field merged and centered over its sub fields
      var rows = model.columns.some(mainOf) ? 2 : 1, top = "", sub = "";
      blocks().forEach(function (b) {
        if (!b.main) { var c = b.cols[0]; top += "<th class='xl-h' rowspan='" + rows + "'><div class='xl-t'>" + esc(label(c)) + "</div>" + tools(c, model.groups[c]) + "</th>"; return; }
        top += "<th class='xl-h hgroup' colspan='" + b.cols.length + "'><div class='xl-t'>" + esc(b.main) + "</div><div class='xl-b'>" + tool("bleft", b.cols[0], "&#9664;", "Move this group left") + tool("bright", b.cols[0], "&#9654;", "Move this group right") + "</div></th>";
        b.cols.forEach(function (c) { sub += "<th class='xl-h'><div class='xl-t'>" + esc(c.slice(c.indexOf(SEP) + SEP.length)) + "</div>" + tools(c) + "</th>"; });
      });
      var gone = model.hidden.map(function (c) { return "<button type='button' class='xl-back' data-k='restore' data-v='" + esc(c) + "' title='Put this column back'>+ " + esc(label(c)) + "</button>"; }).join("");
      $("rag-edit-body").innerHTML = "<div class='xl-sec'>Columns <small>move, sort or remove</small></div><div class='xl-wrap'><table class='xl'><thead><tr>" + top + addBtn.replace("@R@", rows) + "</tr>" + (rows > 1 ? "<tr>" + sub + "</tr>" : "") + "</thead></table></div>" +
        (gone ? "<div class='xl-sec'>Removed columns <small>click to put back</small></div><div class='xl-chips'>" + gone + "</div>" : "") + filters;
      $("rag-edit-count").textContent = model.columns.length + " of " + (model.columns.length + model.hidden.length) + " columns";
      return;
    }
    var cells = model.group_by.map(function (g) { return hcell("group", g, g, "group by", true); })
      .concat(model.fields.map(function (f) { return hcell("field", f.id, f.label, f.kind === "group" ? "group by" : "column", true); }));
    $("rag-edit-body").innerHTML = "<div class='xl-sec'>Columns</div><div class='xl-wrap'><table class='xl'><thead><tr>" + cells.join("") +
      "<th class='xl-m'>Total Leads<small>count, always shown</small></th>" + addBtn.replace("@R@", 1) + "</tr></thead></table></div>" + filters;
    $("rag-edit-count").textContent = "";
  }
  function loadModel(r) {
    return {group_by: r.group_by.slice(), fields: r.fields.slice(), filters: Object.assign({}, r.filters), date: r.date, columns: (r.columns || []).slice(),
            hidden: (r.hidden || []).slice(), sort: (r.sort || []).slice(), locked: r.locked, groups: r.groups || {}};
  }
  function openEdit(focusSearch) {
    if (!activeId) return;
    api("/chats/" + activeId + "/report").then(function (r) {
      saved = r; model = loadModel(r);
      drawEdit(); $("rag-edit-q").value = ""; $("rag-edit-sug").innerHTML = ""; editBox.showModal();
      if (focusSearch) { $("rag-edit-q").focus(); suggest(""); }
    }).catch(function (err) { window.alert("Cannot open the report: " + err.message); });
  }
  function suggest(text) {
    api("/fields?q=" + encodeURIComponent(text)).then(function (list) {
      var have = model.fields.map(function (f) { return f.id; });
      $("rag-edit-sug").innerHTML = list.filter(function (f) { return have.indexOf(f.id) < 0; }).map(function (f) {
        return "<button type='button' class='rag-sug' data-id='" + esc(f.id) + "' data-label='" + esc(f.label) + "' data-kind='" + esc(f.kind) + "' data-where='" + esc(f.where) + "'><b>" + esc(f.label) + "</b> <small>" + esc(f.where) + "</small><span class='rag-kind'>" + (f.kind === "group" ? "group by" : "column") + "</span></button>";
      }).join("") || "<div class='rag-none2'>No field found. Try another word.</div>";
    }).catch(function () {});
  }
  msgs.addEventListener("click", function (e) { var b = e.target.closest(".rag-edit-btn"); if (b) openEdit(b.getAttribute("data-focus") === "1"); });
  $("rag-edit-q").addEventListener("input", function () { clearTimeout(searchTimer); var v = this.value; searchTimer = setTimeout(function () { suggest(v); }, 150); });
  $("rag-edit-sug").addEventListener("click", function (e) {
    var b = e.target.closest(".rag-sug"); if (!b) return;
    model.fields.push({id: b.getAttribute("data-id"), label: b.getAttribute("data-label"), kind: b.getAttribute("data-kind"), where: b.getAttribute("data-where")});
    drawEdit(); $("rag-edit-q").value = ""; suggest(""); $("rag-edit-q").focus();
  });
  $("rag-edit-body").addEventListener("click", function (e) {
    var b = e.target.closest("button"); if (!b) return;
    if (b.id === "rag-xl-add") { $("rag-edit-q").focus(); suggest(""); return; }
    var k = b.getAttribute("data-k"), v = b.getAttribute("data-v");
    if (k === "left" || k === "right") {
      var list = b.getAttribute("data-t") === "group" ? model.group_by : model.fields, ix = list.findIndex(function (x) { return (x.id || x) === v; }), to = ix + (k === "left" ? -1 : 1);
      if (ix >= 0 && to >= 0 && to < list.length) { var tmp = list[ix]; list[ix] = list[to]; list[to] = tmp; }
    } else if (k === "col") { if (model.columns.length > 1) { model.columns = model.columns.filter(function (c) { return c !== v; }); model.hidden.push(v); if (model.sort[0] === v) model.sort = []; } }
    else if (k === "restore") { model.hidden = model.hidden.filter(function (c) { return c !== v; }); model.columns.push(v); }
    else if (k === "sort") model.sort = model.sort[0] !== v ? [v, "asc"] : model.sort[1] === "asc" ? [v, "desc"] : [];
    else if (k === "mleft" || k === "mright") moveColumn(v, k === "mleft" ? -1 : 1, false);
    else if (k === "bleft" || k === "bright") moveColumn(v, k === "bleft" ? -1 : 1, true);
    else if (k === "group") { var gi = model.group_by.indexOf(v); model.group_by = model.group_by.filter(function (g) { return g !== v; }); if (gi >= 0 && model.columns.length) model.columns.splice(gi, 1); }
    else if (k === "field") model.fields = model.fields.filter(function (f) { return f.id !== v; });
    else if (k === "filter") delete model.filters[v];
    else if (k === "date") model.date = null;
    drawEdit(); suggest($("rag-edit-q").value);
  });
  $("rag-edit-close").addEventListener("click", function () { editBox.close(); });
  $("rag-edit-reset").addEventListener("click", function () { model = loadModel(saved); drawEdit(); $("rag-edit-q").value = ""; $("rag-edit-sug").innerHTML = ""; });
  $("rag-edit-cancel").addEventListener("click", function () { editBox.close(); });
  $("rag-edit-apply").addEventListener("click", function () {
    var edit = {group_by: model.group_by, fields: model.fields.map(function (f) { return f.id; }), filters: Object.keys(model.filters), keep_date: !!model.date, columns: model.columns.length ? model.columns : null, sort: model.sort};
    editBox.close(); send("Edit report", null, edit);
  });
  $("rag-report-close").addEventListener("click", function () { dialog.close(); });
  $("rag-new").addEventListener("click", newChat);
  $("rag-toggle").addEventListener("click", function () { root.classList.toggle("side-open"); });
  $("rag-scrim").addEventListener("click", function () { root.classList.remove("side-open"); });

  // ---------- full report window: a funnel on every column
  var view = null, fmenu = $("rag-fmenu"), repBody = $("rag-report-body");
  function closeFilter() { fmenu.hidden = true; fmenu.innerHTML = ""; }
  function openReport(rows, title) { view = {rows: rows, title: title, filters: {}, sort: null}; renderReport(); dialog.showModal(); }
  function renderReport() {
    closeFilter();
    var cols = Object.keys(view.rows[0]), all = view.rows.length - (isTotalled(view.rows) ? 1 : 0);
    view.shown = filterRows(view.rows, view.filters, view.sort);
    var count = view.shown.length - (isTotalled(view.shown) ? 1 : 0), filtered = Object.keys(view.filters).length > 0;
    repBody.innerHTML = table(view.shown, true, "", filtered || !!view.sort); // merged cells would hide the values
    var note = repBody.querySelector(".rag-tcap"); if (note) note.remove();
    $("rag-report-count").textContent = (filtered ? count.toLocaleString("en-US") + " of " : "") + all.toLocaleString("en-US") + " row" + (all === 1 ? "" : "s");
    Array.prototype.forEach.call(repBody.querySelectorAll("th[data-c]"), function (th) {
      var i = th.getAttribute("data-c"), c = cols[i], on = view.filters[c] || (view.sort && view.sort.col === c), name = "Filter " + esc(label(c));
      th.insertAdjacentHTML("beforeend", "<button type='button' class='rag-funnel" + (on ? " on" : "") + "' data-c='" + i + "' title='" + name + "' aria-label='" + name + "'>" + icon("<path d='M3 5h18l-7 8v6l-4-2v-4z'/>") + "</button>");
    });
    $("rag-report-clear").hidden = !(filtered || view.sort);
    $("rag-report-dl").hidden = !(filtered || view.sort) || !view.shown.length;
  }
  function tickAll() { // "(Select All)" follows the values in sight; OK needs at least one of them
    var seen = Array.prototype.filter.call(fmenu.querySelectorAll(".rag-fvals label:not(.all)"), function (l) { return !l.hidden; });
    var ticked = seen.filter(function (l) { return l.firstChild.checked; }).length, all = fmenu.querySelector(".all input");
    all.checked = ticked > 0 && ticked === seen.length; all.indeterminate = ticked > 0 && ticked < seen.length;
    fmenu.querySelector(".ok").disabled = !ticked;
  }
  function openFilter(button) {
    var i = button.getAttribute("data-c"), c = Object.keys(view.rows[0])[i];
    var data = isTotalled(view.rows) ? view.rows.slice(0, -1) : view.rows, values = [], seen = Object.create(null), kept = view.filters[c];
    data.forEach(function (r) { var k = fkey(r[c]); if (passes(r, view.filters, c) && !(k in seen)) { seen[k] = true; values.push(k === "" ? "" : r[c]); } });
    values.sort(function (a, b) { return a === "" || b === "" ? (a === "") - (b === "") : compare(a, b); });
    fmenu.innerHTML = "<button type='button' data-sort='1'>Sort A to Z</button><button type='button' data-sort='-1'>Sort Z to A</button>" +
      "<button type='button' data-clear='1'" + (kept ? "" : " disabled") + ">Clear filter from \u201c" + esc(label(c)) + "\u201d</button>" +
      "<input type='search' placeholder='Search' aria-label='Search values' autocomplete='off'>" +
      "<div class='rag-fvals'><label class='all'><input type='checkbox'> (Select All)</label>" +
      values.map(function (v) { return "<label><input type='checkbox'" + (!kept || kept[fkey(v)] ? " checked" : "") + "> " + esc(v === "" ? "(Blanks)" : cell(v).t) + "</label>"; }).join("") +
      "</div><div class='rag-ffoot'><button type='button' class='ok'>OK</button><button type='button' class='cancel'>Cancel</button></div>";
    fmenu.column = c; fmenu.keys = values.map(fkey); fmenu.kept = kept;
    fmenu.hidden = false; tickAll();
    var at = button.getBoundingClientRect();
    fmenu.style.left = Math.max(8, Math.min(at.left, window.innerWidth - fmenu.offsetWidth - 8)) + "px";
    fmenu.style.top = Math.max(8, Math.min(at.bottom + 4, window.innerHeight - fmenu.offsetHeight - 8)) + "px";
    fmenu.querySelector("input[type=search]").focus();
  }
  fmenu.addEventListener("input", function (e) {
    if (e.target.type !== "search") return;
    var term = e.target.value.trim().toLowerCase();
    Array.prototype.forEach.call(fmenu.querySelectorAll(".rag-fvals label:not(.all)"), function (l, n) {
      l.hidden = term !== "" && l.textContent.toLowerCase().indexOf(term) < 0;
      l.firstChild.checked = term !== "" ? !l.hidden : !fmenu.kept || !!fmenu.kept[fmenu.keys[n]]; // as in Excel: what the search finds is ticked
    });
    tickAll();
  });
  fmenu.addEventListener("change", function (e) {
    if (e.target.closest(".all")) Array.prototype.forEach.call(fmenu.querySelectorAll(".rag-fvals label:not(.all)"), function (l) { if (!l.hidden) l.firstChild.checked = e.target.checked; });
    tickAll();
  });
  fmenu.addEventListener("keydown", function (e) { if (e.key === "Enter" && e.target.type === "search") { e.preventDefault(); fmenu.querySelector(".ok").click(); } });
  fmenu.addEventListener("click", function (e) {
    var b = e.target.closest("button"); if (!b) return;
    e.stopPropagation();
    if (b.getAttribute("data-sort")) view.sort = {col: fmenu.column, dir: +b.getAttribute("data-sort")};
    else if (b.getAttribute("data-clear")) delete view.filters[fmenu.column];
    else if (b.className === "ok") {
      var picked = Object.create(null), n = 0;
      Array.prototype.forEach.call(fmenu.querySelectorAll(".rag-fvals label:not(.all)"), function (l, at) { if (!l.hidden && l.firstChild.checked) { picked[fmenu.keys[at]] = true; n++; } });
      if (n === fmenu.keys.length) delete view.filters[fmenu.column]; else view.filters[fmenu.column] = picked;
    } else return closeFilter();
    renderReport();
  });
  dialog.addEventListener("click", function (e) {
    var f = e.target.closest(".rag-funnel");
    if (f) openFilter(f); else if (!fmenu.hidden && !fmenu.contains(e.target)) closeFilter();
  });
  dialog.addEventListener("cancel", function (e) { if (!fmenu.hidden) { e.preventDefault(); closeFilter(); } }); // Esc closes the list first
  dialog.addEventListener("close", closeFilter);
  $("rag-report-clear").addEventListener("click", function () { view.filters = {}; view.sort = null; renderReport(); });
  $("rag-report-dl").addEventListener("click", function () { download(view.shown, (view.title ? view.title + "-" : "") + "filtered"); });

  // ---------- sending
  var sendBtn = $("rag-send"), SEND = sendBtn.innerHTML;
  function setBusy(request) { // while a question is being answered, the send button is a Stop button
    busy = request;
    sendBtn.innerHTML = request ? "<span class='rag-square'></span>" : SEND;
    sendBtn.title = request ? "Stop" : "Send"; sendBtn.setAttribute("aria-label", sendBtn.title);
  }
  function stop() {
    var r = busy; if (!r) return;
    api("/stop", {method: "POST", body: {request_id: r.id}}).then(function (j) {
      if (!j.stopped || busy !== r) return; // already answered: let the answer show
      setBusy(null); r.abort.abort();
      if (r.box.isConnected) { // back to how the chat was, with the question ready to change
        if (r.text && !input.value) { input.value = r.text; autosize(); }
        if (activeId) openChat(activeId); else showEmpty();
        input.focus();
      }
      refreshList();
    }).catch(function () {});
  }
  function send(text, choice, edit) {
    text = (text || "").trim(); if (!text || busy || !token) return;
    var request = {id: Date.now().toString(36) + Math.random().toString(36).slice(2, 10), abort: new AbortController(), text: choice || edit ? "" : text};
    setBusy(request); input.value = ""; autosize();
    if (msgs.querySelector(".rag-shared-head")) newChat(); // asking while reading a shared item starts my own chat
    msgs.querySelectorAll(".rag-actions,.rag-ask-open").forEach(function (a) { a.remove(); }); // the new answer carries the buttons
    if (msgs.querySelector(".rag-empty-state")) msgs.innerHTML = "";
    addUser(text);
    var box = request.box = addAssistant("<span class='rag-dots'>Thinking</span>");
    api("/ask", {method: "POST", signal: request.abort.signal, body: {question: text, conversation_id: activeId, choice: choice || null, edit: edit || null, request_id: request.id}})
      .then(function (j) {
        if (j.stopped || request.abort.signal.aborted) return;
        if (box.isConnected) { // the user is still on the chat that asked
          activeId = j.conversation_id; setLink(activeId); titleEl.textContent = j.title;
          box.innerHTML = assistantHtml(j.answer, j.intent, j.rows, j.sections, j.options, true); scrollDown();
          if (j.options && j.options.length) openAsk(asks.length - 1);
        } else if (activeId === j.conversation_id) { // left and came back while waiting: reload to show the reply
          openChat(activeId);
        }
        if (j.title_pending) setTimeout(function () { // the written title is ready a few seconds after the reply
          refreshList().then(function () { convs.forEach(function (c) { if (c.id === activeId) titleEl.textContent = c.title; }); });
        }, 5000);
        return refreshList();
      })
      .catch(function (err) {
        if (request.abort.signal.aborted) return;
        box.innerHTML = "<p>Sorry: " + esc(err.message) + "</p>" + (err instanceof TypeError ? "<small>Cannot reach the chatbot service. Please try again shortly.</small>" : "");
      })
      .then(function () { if (busy === request) { setBusy(null); input.focus(); } });
  }
  function autosize() { input.style.height = "auto"; input.style.height = Math.min(input.scrollHeight, 160) + "px"; }
  input.addEventListener("input", autosize);
  input.addEventListener("keydown", function (e) { if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); send(input.value); } });
  form.addEventListener("submit", function (e) { e.preventDefault(); if (busy) stop(); else send(input.value); }); // Enter never stops

  // ---------- microphone: record, turn into text through the ERP, let the user check it, then send
  var mic = $("rag-mic"), recBar = $("rag-rec"), wave = $("rag-wave"), recStop = $("rag-rec-stop"), recNote = $("rag-rec-note");
  var hint = document.querySelector("#rag-composer-wrap .rag-hint"), HINT = hint.textContent, hintTimer = 0;
  var rec = null, MAX_SECONDS = 60, voiceFail = $("rag-voicefail");
  var MODEL_FAILED = "The speech model failed. Kindly type your question in the chat box instead.";
  voiceFail.querySelector(".rag-cancel").addEventListener("click", function () { voiceFail.close(); });
  voiceFail.addEventListener("close", function () { input.focus(); });
  mic.hidden = !(navigator.mediaDevices && window.MediaRecorder) || location.origin === API; // the ERP page only: it holds the speech script
  function voiceNote(text) {
    hint.textContent = text; clearTimeout(hintTimer); hintTimer = setTimeout(function () { hint.textContent = HINT; }, 7000);
  }
  function release(r) { // the browser's "recording" light goes off
    clearInterval(r.draw); clearTimeout(r.limit);
    if (r.stream) r.stream.getTracks().forEach(function (t) { t.stop(); });
    if (r.audio) { r.audio.close(); r.audio = null; }
  }
  function endVoice() { rec = null; recBar.hidden = true; form.hidden = false; }
  function cancelVoice() {
    var r = rec; if (!r) return;
    r.cancelled = true;
    if (r.recorder && r.recorder.state !== "inactive") r.recorder.stop();
    release(r); endVoice(); input.focus();
  }
  function drawWave(r) { // dots that grow with the voice, newest on the right
    var Context = window.AudioContext || window.webkitAudioContext; if (!Context) return;
    r.audio = new Context();
    var analyser = r.audio.createAnalyser(); analyser.fftSize = 256;
    r.audio.createMediaStreamSource(r.stream).connect(analyser);
    var data = new Uint8Array(analyser.fftSize), levels = [];
    r.draw = setInterval(function () {
      analyser.getByteTimeDomainData(data);
      var peak = 0; for (var i = 0; i < data.length; i++) peak = Math.max(peak, Math.abs(data[i] - 128));
      var w = wave.width = wave.clientWidth, g = wave.getContext("2d");
      levels.push(peak / 128); levels = levels.slice(-Math.floor(w / 6));
      g.fillStyle = "#6b7280";
      for (var k = 0, n = Math.floor(w / 6); k < n; k++) {
        var v = levels[levels.length - n + k] || 0, h = Math.max(2, Math.min(28, v * 70));
        g.fillRect(k * 6, 14 - h / 2, 2, h);
      }
    }, 80);
  }
  function startVoice() {
    if (rec || busy || !token) return;
    var r = rec = {};
    navigator.mediaDevices.getUserMedia({audio: true}).then(function (stream) {
      r.stream = stream;
      if (rec !== r) return release(r);
      var type = ["audio/webm", "audio/ogg", "audio/mp4"].filter(function (t) { return MediaRecorder.isTypeSupported(t); })[0];
      var chunks = [], recorder = r.recorder = new MediaRecorder(stream, type ? {mimeType: type, audioBitsPerSecond: 32000} : {});
      recorder.ondataavailable = function (e) { chunks.push(e.data); };
      recorder.onstop = function () {
        release(r);
        if (!r.cancelled) transcribe(r, new Blob(chunks), (type || "audio/webm").split("/")[1]);
      };
      recorder.start();
      form.hidden = true; recBar.hidden = false; recStop.disabled = false; recNote.textContent = ""; wave.hidden = false; recStop.focus();
      drawWave(r);
      r.limit = setTimeout(stopVoice, MAX_SECONDS * 1000);
    }).catch(function () {
      release(r); endVoice(); voiceNote("Could not use the microphone. Allow it for this site in your browser.");
    });
  }
  function stopVoice() { if (rec && rec.recorder && rec.recorder.state === "recording") rec.recorder.stop(); }
  function transcribe(r, blob, kind) {
    recStop.disabled = true; wave.hidden = true; recNote.textContent = "Turning your speech into text\u2026";
    blob.arrayBuffer().then(function (buffer) {
      var bytes = new Uint8Array(buffer), audio = "";
      for (var i = 0; i < bytes.length; i += 8192) audio += String.fromCharCode.apply(null, bytes.subarray(i, i + 8192)); // one character per byte
      var headers = {"Content-Type": "application/json", "Accept": "application/json"};
      if (window.frappe && window.frappe.csrf_token) headers["X-Frappe-CSRF-Token"] = window.frappe.csrf_token;
      return fetch("/api/method/rag_stt", {method: "POST", credentials: "same-origin", headers: headers, body: JSON.stringify({audio: audio, kind: kind})});
    }).then(function (res) {
      if (res.status === 401 || res.status === 403) throw new Error("To use the microphone, sign in to the ERP in this browser, then reload this page. Meanwhile, kindly type your question in the chat box.");
      if (!res.ok) throw new Error(MODEL_FAILED);
      return res.json();
    }).then(function (j) {
      if (rec !== r) return;
      endVoice();
      var said = String(j.message || "").trim();
      if (!said) return voiceNote("I did not catch any words. Please try again.");
      input.value = (input.value.trim() ? input.value.trim() + " " : "") + said;
      input.value = input.value.slice(0, 500); autosize(); input.focus();
      voiceNote("Check the text, change it if needed, then press Send.");
    }).catch(function (err) {
      if (rec !== r) return;
      endVoice();
      $("rag-voicefail-text").textContent = err instanceof TypeError || err instanceof SyntaxError ? MODEL_FAILED : err.message;
      voiceFail.showModal();
    });
  }
  mic.addEventListener("click", startVoice);
  recStop.addEventListener("click", stopVoice);
  document.addEventListener("keydown", function (e) { if (e.key === "Escape" && rec) cancelVoice(); }); // throw the recording away

  // ---------- copy / share / edit on each prompt
  var pedit = $("rag-pedit"), shareBox = $("rag-share"), sharedBox = $("rag-shared"), sharing = "";
  function kindRadio(v) { return shareBox.querySelector("input[value='" + v + "']"); }
  msgs.addEventListener("click", function (e) {
    var b = e.target.closest(".rag-uacts button"); if (!b) return;
    var act = b.getAttribute("data-act"), text = b.closest(".rag-ucol").querySelector(".rag-bubble").textContent;
    if (act === "copy") {
      if (navigator.clipboard) navigator.clipboard.writeText(text).then(function () {
        b.title = "Copied"; b.classList.add("done"); setTimeout(function () { b.title = "Copy"; b.classList.remove("done"); }, 1500);
      }).catch(function () {});
    } else if (act === "save") {
      prefs.saved = [text].concat(prefs.saved.filter(function (t) { return t !== text; })).slice(0, 50); keepPrefs();
      b.title = "Saved"; b.classList.add("done"); setTimeout(function () { b.title = "Save prompt"; b.classList.remove("done"); }, 1500);
    } else if (act === "clock") {
      // The newest prompt of a report: keep the report as built (columns, filters). Any other prompt: its words.
      var all = msgs.querySelectorAll(".rag-ucol"), built = !!activeId && b.closest(".rag-ucol") === all[all.length - 1] && !!msgs.querySelector(".rag-sched-btn");
      openSchedules(built);
      if (!built) openForm({q: text.slice(0, 500), name: text.slice(0, 60), every: "weekdays", at: "08:00"});
    } else if (act === "edit") {
      if (busy) return;
      $("rag-pedit-q").value = text.slice(0, 500); pedit.showModal(); $("rag-pedit-q").focus();
    } else {
      sharing = text;
      $("rag-share-text").textContent = text; $("rag-share-note").textContent = "";
      kindRadio("prompt").checked = true; kindRadio("chat").disabled = !activeId; $("rag-share-send").disabled = false;
      shareBox.showModal();
    }
  });
  [pedit, shareBox, sharedBox].forEach(function (d) { d.querySelector(".rag-cancel").addEventListener("click", function () { d.close(); }); });
  $("rag-pedit-send").addEventListener("click", function () {
    var t = $("rag-pedit-q").value.trim(); if (!t || busy) return;
    pedit.close(); send(t);
  });
  $("rag-share-send").addEventListener("click", function () {
    var button = this, kind = kindRadio("chat").checked ? "chat" : "prompt"; button.disabled = true;
    api("/share", {method: "POST", body: {kind: kind, conversation_id: activeId, text: kind === "prompt" ? sharing.slice(0, 2000) : ""}})
      .then(function () { $("rag-share-note").textContent = "Shared with admin."; loadShared(); setTimeout(function () { if (shareBox.open) shareBox.close(); }, 900); })
      .catch(function (err) { $("rag-share-note").textContent = "Could not share: " + err.message; button.disabled = false; });
  });

  // ---------- shared with me (admin)
  function when(ts) { return new Date(ts * 1000).toLocaleString(); }
  function who(x) { return x.from_name ? x.from_name + " (" + x.from_user + ")" : x.from_user; }
  function what(x) { return x.kind === "chat" ? "Entire chat" : "Prompt"; }
  function renderShared(list) {
    $("rag-shared-btn").querySelector("em").textContent = list.length || "";
    $("rag-shared-list").innerHTML = list.length ? list.map(function (x) {
      return "<div class='rag-shared-item'><button type='button' data-sid='" + x.id + "'><span>" + esc(x.title) + "</span><small>" +
        esc(what(x) + " \u00b7 " + who(x) + " \u00b7 " + when(x.created)) + "</small></button><button type='button' data-del='" + x.id + "' title='Remove' aria-label='Remove'>&times;</button></div>";
    }).join("") : "<div class='rag-none'>Nothing shared yet.</div>";
  }
  function loadShared() { if (me && me.is_admin) api("/shared").then(renderShared).catch(function () {}); }
  function openShared(id) {
    api("/shared/" + id).then(function (x) {
      sharedBox.close(); activeId = null; setLink(null); renderList(); root.classList.remove("side-open");
      titleEl.textContent = x.title; reports.length = 0;
      msgs.innerHTML = "<div class='rag-shared-head'>" + esc(what(x)) + " shared by <b>" + esc(who(x)) + "</b> on " + esc(when(x.created)) + "</div>";
      x.messages.forEach(function (m) {
        if (m.role === "user") addUser(m.content, true); else addAssistant(assistantHtml(m.content, m.intent, m.rows, m.sections, null, false));
      });
      msgs.scrollTop = 0;
    });
  }
  $("rag-shared-btn").addEventListener("click", function () { loadShared(); sharedBox.showModal(); });
  $("rag-shared-list").addEventListener("click", function (e) {
    var b = e.target.closest("button"); if (!b) return;
    if (b.getAttribute("data-sid")) openShared(b.getAttribute("data-sid"));
    else if (window.confirm("Remove this shared item?")) api("/shared/" + b.getAttribute("data-del"), {method: "DELETE"}).then(renderShared);
  });

  // ---------- sidebar: items, More, Customize, search, shortcut
  var customBox = $("rag-custom"), savedBox = $("rag-saved"), schedBox = $("rag-sched"), dragged = null, unseen = false;
  function navButton(k) {
    return "<button type='button' class='rag-nav' data-nav='" + k + "'>" + icon(ICONS[k][1]) + "<span>" + ICONS[k][0] + "</span>" + (k === "schedules" && unseen ? "<em class='dot' title='A report is ready'></em>" : "") + "</button>";
  }
  function renderNav() {
    function hidden(k) { return prefs.hidden.indexOf(k) >= 0; }
    $("rag-pins").innerHTML = prefs.order.filter(function (k) { return !hidden(k); }).map(navButton).join("");
    $("rag-more").innerHTML = prefs.order.filter(hidden).map(navButton).join("") + "<button type='button' class='rag-nav' data-nav='custom'><span>Customize sidebar</span></button>";
  }
  function showMore(open) { $("rag-more").hidden = !open; $("rag-more-btn").setAttribute("aria-expanded", String(open)); }
  function renderCustom() {
    $("rag-custom-list").innerHTML = prefs.order.map(function (k) {
      return "<div class='rag-custom-item' draggable='true' data-k='" + k + "'><label><input type='checkbox'" + (prefs.hidden.indexOf(k) < 0 ? " checked" : "") + "> " + icon(ICONS[k][1]) + " " + ICONS[k][0] + "</label><span title='Drag to move' aria-hidden='true'>&#8942;&#8942;</span></div>";
    }).join("");
  }
  function renderSaved() {
    $("rag-saved-list").innerHTML = prefs.saved.length ? prefs.saved.map(function (t, i) {
      return "<div class='rag-shared-item'><button type='button' data-i='" + i + "'><span>" + esc(t) + "</span></button><button type='button' data-del='" + i + "' title='Remove' aria-label='Remove'>&times;</button></div>";
    }).join("") : "<div class='rag-none'>Nothing saved yet.</div>";
  }
  $("rag-nav").addEventListener("click", function (e) {
    var b = e.target.closest("button"); if (!b) return;
    if (b.id === "rag-more-btn") return showMore($("rag-more").hidden);
    var k = b.getAttribute("data-nav"); if (!k) return;
    showMore(false);
    if (k === "custom") { renderCustom(); customBox.showModal(); }
    else if (k === "saved") { renderSaved(); savedBox.showModal(); }
    else if (k === "schedules") openSchedules(false);
    else openMem();
  });
  $("rag-custom-list").addEventListener("change", function (e) {
    var k = e.target.closest(".rag-custom-item").getAttribute("data-k");
    prefs.hidden = prefs.hidden.filter(function (x) { return x !== k; });
    if (!e.target.checked) prefs.hidden.push(k);
    keepPrefs(); renderNav();
  });
  $("rag-custom-list").addEventListener("dragstart", function (e) { var i = e.target.closest(".rag-custom-item"); if (i) { dragged = i.getAttribute("data-k"); e.dataTransfer.setData("text/plain", dragged); } });
  $("rag-custom-list").addEventListener("dragover", function (e) { e.preventDefault(); });
  $("rag-custom-list").addEventListener("drop", function (e) {
    e.preventDefault();
    var i = e.target.closest(".rag-custom-item"); if (!i || !dragged) return;
    var to = prefs.order.indexOf(i.getAttribute("data-k"));
    prefs.order.splice(to, 0, prefs.order.splice(prefs.order.indexOf(dragged), 1)[0]);
    dragged = null; keepPrefs(); renderCustom(); renderNav();
  });
  $("rag-saved-list").addEventListener("click", function (e) {
    var b = e.target.closest("button"); if (!b) return;
    if (b.getAttribute("data-del") != null) { prefs.saved.splice(+b.getAttribute("data-del"), 1); keepPrefs(); renderSaved(); return; }
    if (busy) return;
    var text = prefs.saved[+b.getAttribute("data-i")]; savedBox.close(); newChat(); send(text);
  });
  $("rag-search-btn").addEventListener("click", function () {
    var box = $("rag-search"); box.hidden = !box.hidden;
    if (box.hidden) box.value = ""; else box.focus();
    renderList();
  });
  $("rag-search").addEventListener("input", renderList);
  // Chrome and Edge keep Ctrl+N for a new window and never give it to a page, so Alt+N is the one that always works
  document.addEventListener("keydown", function (e) {
    if (e.code !== "KeyN" || !token || e.shiftKey || e.metaKey || (e.altKey === e.ctrlKey)) return;
    e.preventDefault(); newChat();
  });

  // ---------- scheduled reports
  var scheduled = [], schedChat = null, DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"];
  function howOften(x) { return (x.every === "daily" ? "Every day" : x.every === "weekdays" ? "US weekdays" : "Every " + DAYS[x.weekday]) + " at " + x.at; }
  var CLOCK = "<circle cx='12' cy='12' r='8'/><path d='M12 8v4l3 2'/>";
  var TEMPLATES = [ // each one only fills in the form: the person checks it and presses Schedule
    {name: "Daily calls", about: "Today's calls by account manager, with contact status.", q: "calls made today by account manager, add contact status", every: "weekdays", at: "08:00", ico: "<path d='M5 4h4l2 5-3 2a12 12 0 0 0 5 5l2-3 5 2v4a2 2 0 0 1-2 2A16 16 0 0 1 3 6a2 2 0 0 1 2-2z'/>"},
    {name: "Quotes received", about: "Quotes received today, by main segment.", q: "quotes received today by main segment", every: "weekdays", at: "08:00", ico: "<path d='M4 13l3-8h10l3 8v6H4zM4 13h5l1 3h4l1-3h5'/>"},
    {name: "Quotes requested", about: "Quotes requested today, by account manager.", q: "quotes requested today by account manager", every: "weekdays", at: "08:00", ico: "<path d='M20 4L3 11l7 2 2 7zM10 13l5-4'/>"},
    {name: "Weekly review", about: "This week's calls and their outcomes, after the US week ends.", q: "calls made this week by account manager, add contact status", every: "weekly", day: 5, at: "08:00", ico: "<path d='M4 7l2 2 3-3M4 16l2 2 3-3M12 8h8M12 17h8'/>"},
    {name: "Leads by segment", about: "Organizations in each main segment, by contact status.", q: "organizations by main segment and contact status", every: "weekly", day: 0, at: "09:00", ico: "<path d='M4 20V10M10 20V4M16 20v-7M22 20H2'/>"},
    {name: "Lead sources", about: "Which lead source brings the most organizations.", q: "organizations by lead source", every: "weekly", day: 0, at: "09:00", ico: "<circle cx='12' cy='12' r='8'/><path d='M12 4v8l6 5'/>"}];
  var tab = "yours", formOpen = false;
  function renderSchedules() {
    var find = $("rag-sched-find").value.trim().toLowerCase();
    function match(a, b) { return !find || (a + " " + b).toLowerCase().indexOf(find) >= 0; }
    var mine = scheduled.filter(function (x) { return match(x.title, x.question); }).sort(function (a, b) {
      return $("rag-sched-sort").value === "name" ? a.title.localeCompare(b.title) : a.next_run - b.next_run; });
    schedBox.querySelectorAll(".rag-tab").forEach(function (b) { b.classList.toggle("on", b.getAttribute("data-tab") === tab); });
    $("rag-sched-form").hidden = !formOpen;
    $("rag-sched-list").hidden = formOpen || tab !== "yours";
    $("rag-sched-templates").hidden = formOpen || (tab !== "templates" && scheduled.length > 0);
    $("rag-sched-list").innerHTML = !scheduled.length ? "<div class='rag-sched-empty'><svg viewBox='0 0 24 24' width='64' height='64' fill='none' stroke='currentColor' stroke-width='1.2' stroke-linecap='round' aria-hidden='true'><circle cx='12' cy='13.5' r='8'/><path d='M12 9v4.5l3-2M10 2.5h4M12 2.5v3'/></svg><p>No scheduled reports yet.</p><button type='button' data-setup='1'>Set up manually</button></div>" :
      !mine.length ? "<div class='rag-none'>Nothing matches.</div>" : mine.map(function (x) {
        var note = howOften(x) + (x.period ? " \u00b7 dates: " + x.period : "") + " \u00b7 " + (x.run_now ? "starts within 5 minutes" : x.next_run ? "next " + when(x.next_run) : "");
        return "<div class='rag-sched-item'><b>" + esc(x.title) + "</b><small>" + esc(note) + "</small>" +
          (x.error ? "<small class='err'>" + esc(x.error) + "</small>" : x.last_run ? "<small>Last ready " + esc(when(x.last_run)) + "</small>" : "") +
          "<div>" + (x.last_chat ? "<button type='button' data-open='" + esc(x.last_chat) + "'>Open report</button>" : "") +
          "<button type='button' data-run='" + x.id + "'>Run now</button><button type='button' data-del='" + x.id + "'>Delete</button></div></div>";
      }).join("");
    $("rag-sched-templates").innerHTML = TEMPLATES.map(function (t, i) {
      return !match(t.name, t.about) ? "" : "<button type='button' class='rag-tpl' data-tpl='" + i + "'><i>" + icon(t.ico) + "</i><span><b>" + esc(t.name) + "</b><span>" + esc(t.about) + "</span><small>" + icon(CLOCK) + esc(howOften({every: t.every, weekday: t.day, at: t.at})) + "</small></span></button>";
    }).join("");
  }
  function openForm(t) { // t = a template, or null to write one by hand (or to schedule this chat's report)
    formOpen = true;
    $("rag-sched-q").hidden = !!schedChat; $("rag-sched-q").value = t ? t.q : "";
    $("rag-sched-name").value = t ? t.name : schedChat ? titleEl.textContent.slice(0, 60) : "";
    $("rag-sched-every").value = t ? t.every : "weekdays"; $("rag-sched-day").value = t && t.day != null ? t.day : 0;
    $("rag-sched-day").hidden = $("rag-sched-every").value !== "weekly"; $("rag-sched-at").value = t ? t.at : "09:00";
    $("rag-sched-from").textContent = schedChat ? "Scheduling the report in this chat, with its columns and filters." : "Check the question and the time, then press Schedule.";
    $("rag-sched-note").textContent = ""; renderSchedules();
  }
  function gotSchedules(list) {
    scheduled = list;
    var latest = Math.max.apply(null, [0].concat(list.map(function (x) { return x.last_run || 0; })));
    if (schedBox.open) { prefs.seen = latest; keepPrefs(); renderSchedules(); }
    var fresh = latest > prefs.seen;
    if (fresh !== unseen) { unseen = fresh; renderNav(); if (fresh) refreshList(); }
  }
  function checkSchedules() { if (token) api("/schedules").then(gotSchedules).catch(function () {}); }
  setInterval(function () { if (scheduled.length) checkSchedules(); }, 60000);
  function openSchedules(fromReport) {
    schedChat = fromReport ? activeId : null; tab = "yours"; formOpen = false;
    $("rag-sched-find").value = ""; $("rag-sched-note").textContent = "";
    schedBox.showModal();
    if (fromReport) openForm(null); else renderSchedules();
    checkSchedules();
  }
  schedBox.querySelector(".rag-sched-bar").addEventListener("click", function (e) {
    var t = e.target.closest(".rag-tab");
    if (t) { tab = t.getAttribute("data-tab"); formOpen = false; renderSchedules(); }
    else if (e.target.closest("#rag-sched-new")) { schedChat = null; openForm(null); }
  });
  $("rag-sched-find").addEventListener("input", function () { formOpen = false; renderSchedules(); });
  $("rag-sched-sort").addEventListener("change", renderSchedules);
  $("rag-sched-back").addEventListener("click", function () { formOpen = false; renderSchedules(); });
  $("rag-sched-templates").addEventListener("click", function (e) {
    var b = e.target.closest(".rag-tpl"); if (b) { schedChat = null; openForm(TEMPLATES[+b.getAttribute("data-tpl")]); }
  });
  msgs.addEventListener("click", function (e) { if (e.target.closest(".rag-sched-btn") && activeId) openSchedules(true); });
  $("rag-sched-every").addEventListener("change", function () { $("rag-sched-day").hidden = this.value !== "weekly"; });
  $("rag-sched-form").addEventListener("submit", function (e) {
    e.preventDefault();
    if (!schedChat && !$("rag-sched-q").value.trim()) { $("rag-sched-note").textContent = "Write the question first."; return; }
    $("rag-sched-note").textContent = "Preparing the report\u2026";
    api("/schedules", {method: "POST", body: {title: $("rag-sched-name").value, question: schedChat ? "" : $("rag-sched-q").value, conversation_id: schedChat,
      every: $("rag-sched-every").value, at: $("rag-sched-at").value.slice(0, 5), weekday: +$("rag-sched-day").value, tz: Intl.DateTimeFormat().resolvedOptions().timeZone}})
      .then(function (l) { formOpen = false; tab = "yours"; gotSchedules(l); $("rag-sched-note").textContent = "Scheduled."; })
      .catch(function (err) { $("rag-sched-note").textContent = err.message; });
  });
  $("rag-sched-list").addEventListener("click", function (e) {
    var b = e.target.closest("button"); if (!b) return;
    if (b.getAttribute("data-setup")) { schedChat = null; openForm(null); }
    else if (b.getAttribute("data-open")) {
      schedBox.close();
      refreshList().then(function () { return openChat(b.getAttribute("data-open")); }).catch(function () { window.alert("That chat was deleted. Press Run now to make a new one."); });
    } else if (b.getAttribute("data-run")) {
      api("/schedules/" + b.getAttribute("data-run") + "/run", {method: "POST"}).then(function (l) { gotSchedules(l); $("rag-sched-note").textContent = "The ERP will run it and email you within 5 minutes."; })
        .catch(function (err) { $("rag-sched-note").textContent = err.message; });
    } else if (window.confirm("Delete this scheduled report? Reports already made stay in your chats.")) {
      api("/schedules/" + b.getAttribute("data-del"), {method: "DELETE"}).then(gotSchedules);
    }
  });
  [customBox, savedBox, schedBox].forEach(function (d) { d.querySelector(".rag-cancel").addEventListener("click", function () { d.close(); }); });

  // ---------- long-term memory (per user, all chats)
  function renderMem(list) {
    $("rag-mem-list").innerHTML = list.length ? list.map(function (m) {
      return "<div class='rag-mem-item'><span>" + esc(m.text) + "</span><button type='button' data-mid='" + m.id + "' title='Remove'>&times;</button></div>";
    }).join("") : "<div class='rag-none'>Nothing saved yet.</div>";
    $("rag-mem-clear").style.display = list.length ? "" : "none";
  }
  function openMem() { root.classList.add("mem-open"); api("/memories").then(renderMem).catch(function () {}); }
  $("rag-mem-close").addEventListener("click", function () { root.classList.remove("mem-open"); });
  $("rag-mem").addEventListener("click", function (e) { if (e.target === $("rag-mem")) root.classList.remove("mem-open"); });
  $("rag-mem-list").addEventListener("click", function (e) {
    var b = e.target.closest("button"); if (b) api("/memories/" + b.getAttribute("data-mid"), {method: "DELETE"}).then(renderMem);
  });
  $("rag-mem-form").addEventListener("submit", function (e) {
    e.preventDefault(); var t = $("rag-mem-in").value.trim(); if (!t) return;
    api("/memories", {method: "POST", body: {text: t}}).then(function (l) { $("rag-mem-in").value = ""; renderMem(l); });
  });
  $("rag-mem-clear").addEventListener("click", function () {
    if (window.confirm("Remove everything I remember about you?")) api("/memories", {method: "DELETE"}).then(renderMem);
  });

  // ---------- sign in / out
  function showLogin(note) {
    token = null; me = null; store("rag_token", null);
    cancelVoice();
    [voiceFail, pedit, shareBox, sharedBox, customBox, savedBox, schedBox].forEach(function (d) { if (d.open) d.close(); });
    scheduled = []; unseen = false; showAll = false; $("rag-search").value = ""; $("rag-search").hidden = true; $("rag-saved-list").innerHTML = ""; $("rag-sched-list").innerHTML = "";
    prefs = {order: NAV.slice(), hidden: [], pinned: [], saved: [], seen: 0}; renderNav(); showMore(false);
    $("rag-shared-btn").hidden = true; $("rag-shared-list").innerHTML = "";
    if (dialog.open) dialog.close();
    if (askBox.open) askBox.close();
    $("rag-report-body").innerHTML = ""; view = null; closeFilter();
    convs = []; activeId = null; renderList(); showEmpty(); titleEl.textContent = "Partner Directory Assistant";
    $("rag-user").textContent = "";
    $("rag-lerr").textContent = note || "";
    $("rag-lp").value = "";
    root.classList.add("need-login");
    setTimeout(function () { $("rag-lu").focus(); }, 50);
  }
  function enter(t, user) {
    token = t; me = user; store("rag_token", t);
    loadPrefs(); renderNav();
    $("rag-shared-btn").hidden = !user.is_admin; loadShared(); checkSchedules();
    $("rag-user").textContent = "Signed in as " + (user.full_name || user.user);
    $("rag-lerr").textContent = ""; $("rag-lp").value = "";
    root.classList.remove("need-login");
    var wanted = linkedChat();
    newChat(); refreshList().then(function () { openLinked(wanted); });
  }
  $("rag-login-form").addEventListener("submit", function (e) {
    e.preventDefault();
    var btn = $("rag-lbtn"); btn.disabled = true; btn.textContent = "Signing in...";
    api("/auth/login", {method: "POST", body: {username: $("rag-lu").value, password: $("rag-lp").value}})
      .then(function (j) { enter(j.token, j); })
      .catch(function (err) { $("rag-lerr").textContent = err instanceof TypeError ? "Cannot reach the chatbot service. Please try again shortly." : err.message; })
      .then(function () { btn.disabled = false; btn.textContent = "Sign in"; });
  });
  $("rag-logout").addEventListener("click", function () {
    api("/auth/logout", {method: "POST"}).catch(function () {}).then(function () { showLogin(""); });
  });

  // ---------- boot
  api("/health").then(function () { $("rag-status").textContent = "● Connected"; })
    .catch(function () { $("rag-status").textContent = "○ Service offline"; });
  var saved = load("rag_token");
  if (saved) {
    token = saved;
    api("/auth/me").then(function (u) { enter(saved, u); }).catch(function () { showLogin(""); });
  } else { showLogin(""); }
})();
