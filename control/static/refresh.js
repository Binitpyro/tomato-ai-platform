// Every 10 seconds, fetch this page again and swap in its figures. The server does all the drawing.
const REFRESH_MS = 10_000;

async function refresh() {
  if (document.hidden) return; // a tab in the background asks for nothing
  const old = document.getElementById("live");
  try {
    const answer = await fetch(location.href, { signal: AbortSignal.timeout(REFRESH_MS - 1000) });
    if (!answer.ok) throw new Error(answer.status);
    const page = new DOMParser().parseFromString(await answer.text(), "text/html");
    const live = page.getElementById("live");
    // A table that the reader has opened stays open.
    for (const table of old.querySelectorAll("details[open]")) live.querySelector(`#${table.id}`)?.setAttribute("open", "");
    old.replaceWith(live);
  } catch {
    document.getElementById("stale").textContent = "The last refresh failed, so these figures are old.";
  }
}

setInterval(refresh, REFRESH_MS);
document.addEventListener("visibilitychange", refresh);
