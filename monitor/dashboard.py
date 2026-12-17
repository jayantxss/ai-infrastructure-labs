DASHBOARD_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="referrer" content="no-referrer">
  <title>Incident Monitor</title>
  <style>
    :root { color-scheme: light dark; font-family: system-ui, sans-serif; }
    body { margin: 0 auto; max-width: 960px; padding: 2rem 1rem; }
    header { align-items: center; display: flex; justify-content: space-between; gap: 1rem; }
    h1 { margin: 0; }
    button { cursor: pointer; padding: .5rem .8rem; }
    #notice { color: #888; margin: .75rem 0 1.5rem; }
    #alerts { display: grid; gap: 1rem; }
    article { border: 1px solid #8886; border-radius: .6rem; padding: 1rem; }
    .title { align-items: center; display: flex; flex-wrap: wrap; gap: .6rem; }
    .badge { border-radius: 1rem; font-size: .8rem; padding: .2rem .6rem; }
    .firing { background: #a32626; color: white; }
    .resolved { background: #267343; color: white; }
    .unknown { background: #666; color: white; }
    .muted, time { color: #888; font-size: .9rem; }
    pre { overflow-wrap: anywhere; white-space: pre-wrap; }
    .empty { border: 1px dashed #8888; border-radius: .6rem; padding: 1.5rem; }
  </style>
</head>
<body>
  <header>
    <h1>Incident Monitor</h1>
    <button id="refresh" type="button">Refresh</button>
  </header>
  <p id="notice">Recent Alertmanager events refresh every 10 seconds. History is kept in memory and clears when the receiver restarts.</p>
  <main id="alerts" aria-live="polite"></main>
  <script>
    const list = document.querySelector("#alerts");
    const notice = document.querySelector("#notice");

    function appendText(parent, tag, value, className) {
      const element = document.createElement(tag);
      element.textContent = value || "";
      if (className) element.className = className;
      parent.appendChild(element);
      return element;
    }

    function render(data) {
      list.replaceChildren();
      if (!data.alerts.length) {
        appendText(list, "p", "No alerts received yet.", "empty");
        return;
      }
      for (const event of data.alerts) {
        const card = document.createElement("article");
        const title = document.createElement("div");
        title.className = "title";
        appendText(title, "strong", event.status.toUpperCase());
        appendText(title, "time", event.received_at);
        card.appendChild(title);
        for (const alert of event.alerts) {
          const row = document.createElement("section");
          const heading = document.createElement("div");
          heading.className = "title";
          appendText(heading, "h2", alert.name);
          const status = alert.status.toLowerCase();
          appendText(
            heading,
            "span",
            alert.severity.toUpperCase() + " - " + status.toUpperCase(),
            "badge " + (status === "firing" || status === "resolved" ? status : "unknown")
          );
          row.appendChild(heading);
          appendText(row, "p", alert.summary);
          appendText(row, "p", alert.description);
          if (Object.keys(alert.labels).length) {
            appendText(row, "pre", JSON.stringify(alert.labels, null, 2), "muted");
          }
          card.appendChild(row);
        }
        appendText(card, "h3", "AI triage");
        appendText(card, "p", event.analysis);
        list.appendChild(card);
      }
    }

    async function refresh() {
      try {
        const response = await fetch("/api/v1/alerts", { cache: "no-store" });
        if (!response.ok) throw new Error("HTTP " + response.status);
        render(await response.json());
        notice.textContent = "Recent Alertmanager events refresh every 10 seconds. History is kept in memory and clears when the receiver restarts.";
      } catch (error) {
        notice.textContent = "Could not load alerts: " + error.message;
      }
    }

    document.querySelector("#refresh").addEventListener("click", refresh);
    refresh();
    window.setInterval(refresh, 10000);
  </script>
</body>
</html>
"""
