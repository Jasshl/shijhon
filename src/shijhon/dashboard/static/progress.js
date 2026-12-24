"use strict";

// Pages with work running in the background update by themselves. Without scripting,
// their "Reload progress" links do it. A part of a page marked data-live (with an id)
// that says data-running is read again from the server every few seconds and replaced,
// until the work is done; folded details stay as the reader left them, and the keyboard's
// place stays where it was. A hidden tab waits, and the pace slows the longer the work
// takes, so polling stays light.

const BASE_MS = 3000;
const SLOWER_AFTER = 40; // reads at the page's pace, then at twice it, then five times
const SLOWEST_AFTER = 100;

const regions = () => [...document.querySelectorAll("[data-live][id]")];
const running = () => regions().some((region) => region.hasAttribute("data-running"));

const hints = (show) => {
  for (const hint of document.querySelectorAll("[data-reload-hint]")) hint.hidden = !show;
};

// The open/closed state of a region's folded parts, by their summary's words.
const summary = (details) => details.id || details.querySelector("summary")?.textContent.trim() || "";
const keepOpen = (old, fresh) => {
  const open = new Set([...old.querySelectorAll("details[open]")].map(summary));
  for (const details of fresh.querySelectorAll("details")) {
    if (summary(details)) details.open = open.has(summary(details));
  }
};

// A region is left alone while the reader types or chooses in it (a field has focus): its
// replacement would take what they entered.
const busy = (region) => {
  const active = document.activeElement;
  return active instanceof HTMLElement && active !== document.body && region.contains(active)
    && active.matches("input, select, textarea");
};

// A button, a link or a folded part's summary that has focus keeps it across a
// replacement: the same control of the new region is focused, found by what it does (its
// id, else its form's address, name and value, or a link's address). Its words are
// compared first and left out when they changed (a count in a button's text). Among
// several controls that do the same (a button on every row, all posting to one address),
// the one at the same place is taken only while there are as many as before: when a row
// went, the place would be another row's. When the control is gone, or cannot be told
// from its like, the region itself takes the focus, so the next Tab goes on from there
// instead of from the top of the page - and no key press lands on another row.
const CONTROLS = "a[href], button, summary, [tabindex]";
const words = (control) => control.textContent.trim().replace(/\s+/g, " ");
const what = (control) => {
  if (control.id) return `#${control.id}`;
  const tag = control.tagName.toLowerCase();
  if (tag === "a") return `a ${control.getAttribute("href")}`;
  if (tag === "summary") return "summary";
  const form = control.closest("form");
  return [tag, form?.getAttribute("action") ?? "", control.getAttribute("formaction") ?? "",
    control.getAttribute("name") ?? "", control.getAttribute("value") ?? ""].join(" ");
};
const alike = (region, key, text) => [...region.querySelectorAll(CONTROLS)]
  .filter((control) => what(control) === key && (text === null || words(control) === text));

const focused = (region) => {
  const active = document.activeElement;
  if (!(active instanceof HTMLElement) || active === document.body) return null;
  if (active === region) return { region: true };
  if (!region.contains(active) || !active.matches(CONTROLS)) return null;
  const key = what(active);
  const text = words(active);
  const exact = alike(region, key, text);
  const loose = alike(region, key, null);
  return {
    key,
    text,
    exact: exact.indexOf(active),
    exactCount: exact.length,
    loose: loose.indexOf(active),
    looseCount: loose.length,
  };
};

// The control at the same place among as many alike as before; none when their number
// changed.
const same = (found, place, count) => (found.length === count ? found[place] : null) ?? null;

const refocus = (region, place) => {
  let target = null;
  if (!place.region) {
    target = same(alike(region, place.key, place.text), place.exact, place.exactCount)
      ?? (place.key === "summary"
        ? null
        : same(alike(region, place.key, null), place.loose, place.looseCount));
  }
  if (!target) {
    target = region;
    if (!region.hasAttribute("tabindex")) region.setAttribute("tabindex", "-1");
  }
  target.focus({ preventScroll: true });
};

let reads = 0;
let timer;

const pace = () => {
  const first = regions().find((region) => region.dataset.liveEvery);
  const base = Number(first?.dataset.liveEvery) || BASE_MS;
  return base * (reads >= SLOWEST_AFTER ? 5 : reads >= SLOWER_AFTER ? 2 : 1);
};

const read = async () => {
  const url = new URL(location.href);
  url.searchParams.set("part", "progress");
  url.hash = "";
  const response = await fetch(url, {
    credentials: "same-origin",
    cache: "no-store",
    headers: { accept: "text/html" },
  });
  // Signed out, or the page moved: stop and leave the reload links.
  if (!response.ok || response.redirected) return null;
  return new DOMParser().parseFromString(await response.text(), "text/html");
};

const step = async () => {
  if (document.hidden) return; // visibilitychange starts it again
  reads += 1;
  let fresh;
  try {
    fresh = await read();
  } catch {
    fresh = undefined; // offline for a moment: try again
  }
  if (fresh === null) {
    hints(true);
    return;
  }
  if (fresh) {
    for (const region of regions()) {
      const next = fresh.getElementById(region.id);
      if (!next || !next.hasAttribute("data-live") || busy(region)) continue;
      keepOpen(region, next);
      const place = focused(region);
      const adopted = document.adoptNode(next);
      region.replaceWith(adopted);
      if (place) refocus(adopted, place);
      adopted.dispatchEvent(new CustomEvent("shijhon:updated", { bubbles: true }));
    }
    hints(false);
  }
  schedule();
};

const schedule = () => {
  clearTimeout(timer);
  if (running()) timer = setTimeout(step, pace());
};

if (regions().length) {
  hints(false);
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) schedule();
  });
  schedule();
}
