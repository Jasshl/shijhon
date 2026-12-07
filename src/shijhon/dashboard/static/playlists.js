"use strict";

// Forms remain usable without scripting. Hide and disable irrelevant controls
// together so hidden fields neither submit stale values nor block validation.
for (const form of document.querySelectorAll("form")) {
  const value = (name) => {
    const control = form.elements.namedItem(name);
    return control?.type === "checkbox" ? (control.checked ? control.value : "") : control?.value;
  };
  // (Several names: shown when any of them has one of the values.)
  const matches = (names, values) =>
    names.split(" ").some((name) => values.split(" ").includes(value(name)));
  const update = () => {
    for (const button of form.querySelectorAll("[data-direct-label]")) {
      button.textContent = value("review_before_publishing") === "true"
        ? button.dataset.reviewLabel : button.dataset.directLabel;
    }
    for (const group of form.querySelectorAll("[data-show-for]")) {
      group.hidden = !matches(group.dataset.showFor, group.dataset.values);
    }
    for (const control of form.querySelectorAll("input, select, textarea")) {
      control.disabled = Boolean(control.closest("[hidden]"));
      if (control.dataset.requiredFor) {
        control.required = !control.disabled && matches(
          control.dataset.requiredFor, control.dataset.requiredValues,
        );
      }
    }
  };
  form.addEventListener("change", update);
  update();
}

// A link to a folded section (#settings, #new-mix), or to a part inside one (#server-ai),
// opens it; so does its link clicked again after it was closed.
const open = (id) => {
  const target = id && document.getElementById(id);
  if (!target) return;
  for (let fold = target.closest("details"); fold; fold = fold.parentElement?.closest("details")) {
    fold.open = true;
  }
};
const reveal = () => open(location.hash.slice(1));
addEventListener("hashchange", reveal);
reveal();
for (const link of document.querySelectorAll("[data-opens]")) {
  document.getElementById(link.dataset.opens)?.classList.add("is-tile-folded");
  link.addEventListener("click", () => open(link.dataset.opens));
}

// The agent address: a button copies it, where the browser offers the clipboard (a page
// over plain HTTP does not: a click selects the whole address instead).
for (const button of document.querySelectorAll("[data-copy]")) {
  const source = document.getElementById(button.dataset.copy);
  const said = button.parentElement.querySelector(".agent-copied");
  if (!source || !said || !navigator.clipboard) continue;
  button.hidden = false;
  let timer;
  button.addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText(source.textContent.trim());
      said.textContent = "Copied";
    } catch {
      said.textContent = "Select the address to copy it";
    }
    said.classList.add("is-shown");
    clearTimeout(timer);
    timer = setTimeout(() => said.classList.remove("is-shown"), 1800);
  });
}
