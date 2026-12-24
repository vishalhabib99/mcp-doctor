(function () {
  "use strict";
  var $ = function (id) { return document.getElementById(id); };

  function add(parent, tag, text, cls) {
    var el = document.createElement(tag);
    if (text) el.textContent = text;
    if (cls) el.className = cls;
    return parent.appendChild(el);
  }

  function day(iso) {
    var p = iso.split("-").map(Number);
    return new Date(p[0], p[1] - 1, p[2]).toLocaleDateString("en-US", { year: "numeric", month: "long", day: "numeric" });
  }

  function names(rows) {
    return rows.map(function (r) { return r.name; }).join(", ") || "None";
  }

  fetch("data.json").then(function (r) {
    if (!r.ok) throw new Error(r.status);
    return r.json();
  }).then(function (data) {
    var by = { fails: [], starts: [], unsettled: [] };
    data.servers.forEach(function (r) { by[r.status].push(r); });
    var total = data.servers.length;
    $("headline").textContent = by.fails.length + " of the " + total + " most-downloaded Python MCP servers fail on a fresh install";
    $("checked").textContent = " Last check: " + day(data.checked) + ".";
    $("legend").textContent = by.fails.length + " fail · " + by.starts.length + " start · " + by.unsettled.length + " not settled";
    ["fails", "starts", "unsettled"].forEach(function (status) {
      by[status].forEach(function (r) { add($("dots"), "i", "", status).title = r.name; });
    });
    $("dots").setAttribute("aria-label", $("legend").textContent);
    $("fails").textContent = "";
    by.fails.forEach(function (r) {
      var box = add($("fails"), "div", "", "fail");
      add(box, "h3", r.name + " " + (r.installed || r.version || ""));
      add(box, "p", r.reason.charAt(0).toUpperCase() + r.reason.slice(1) + "." + (r.note ? " " + r.note : ""));
      if (r.installed) {
        var got = "Installed: " + r.name + " " + r.installed;
        if (r.version && r.version !== r.installed) got += " (latest on PyPI is " + r.version + ")";
        add(box, "p", got + (r.mcp ? ", mcp " + r.mcp : "") + ".", "meta");
      }
      var meta = add(box, "p", r.downloads.toLocaleString("en-US") + " downloads a month · failing here since " + day(r.since), "meta");
      if (r.link) {
        meta.append(" · ");
        var a = add(meta, "a", /\/issues\//.test(r.link) ? "Reported" : "Repo");
        a.href = r.link;
      }
    });
    if (!by.fails.length) add($("fails"), "p", "None right now.");
    var old = by.starts.filter(function (r) { return r.installed && r.version && r.installed !== r.version; });
    $("old").hidden = !old.length;
    old.forEach(function (r) {
      add($("old-list"), "li", r.name + ": got " + r.installed + (r.python ? " on Python " + r.python : "") + ", latest is " + r.version);
    });
    $("starts").textContent = names(by.starts);
    $("unsettled").textContent = names(by.unsettled);
  }).catch(function () {
    $("fails").textContent = "The results didn't load. Try again in a minute.";
  });
})();
