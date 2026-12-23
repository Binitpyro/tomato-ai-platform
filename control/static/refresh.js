// Every 10 seconds, fetch this page again and swap in its figures. The server does all the drawing.
const REFRESH_MS = 10_000;
const controls = (box) => [...box.querySelectorAll("a, button, summary, input")];

async function refresh() {
  // Nothing for a tab in the background, nor when the reader has unticked the box. An eval that is
  // finished has no box.
  if (document.hidden || !document.getElementById("renew")?.checked) return;
  const old = document.getElementById("live");
  try {
    const answer = await fetch(location.href, { signal: AbortSignal.timeout(REFRESH_MS - 1000) });
    if (!answer.ok) throw new Error(answer.status);
    const page = new DOMParser().parseFromString(await answer.text(), "text/html");
    const live = page.getElementById("live");
    // The reader keeps their place: opened tables, how far they are scrolled, and the keyboard focus.
    for (const table of old.querySelectorAll("details[open]")) live.querySelector(`#${table.id}`)?.setAttribute("open", "");
    const scrolled = [...old.querySelectorAll(".scroll")].map((box) => [box.scrollLeft, box.scrollTop]);
    const focused = controls(old).indexOf(document.activeElement);
    old.replaceWith(live);
    live.querySelectorAll(".scroll").forEach((box, i) => box.scrollTo(...(scrolled[i] ?? [0, 0])));
    controls(live)[focused]?.focus({ preventScroll: true });
  } catch {
    document.getElementById("stale").textContent = "The last refresh failed, so these figures are old.";
  }
}

setInterval(refresh, REFRESH_MS);
document.addEventListener("visibilitychange", refresh);
