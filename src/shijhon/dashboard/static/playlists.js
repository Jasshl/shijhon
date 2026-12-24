"use strict";

// The textareas remain the source of truth for pasted lists, links and edits.
// Only an explicit search sends a term to the catalog.
function mixPicker(picker) {
  const query = picker.querySelector("[data-query]");
  const search = picker.querySelector("[data-search]");
  const results = picker.querySelector("[data-results]");
  const selected = picker.querySelector("[data-selected]");
  const status = picker.querySelector("[data-status]");
  const fields = {
    artists: picker.querySelector('[name="seed_artists"]'),
    songs: picker.querySelector('[name="seed_songs"]'),
  };
  const lines = (field) => field.value.split("\n");
  const parts = (line) => line.split("|").map(part => part.trim());
  const key = (line) => parts(line).join("|").toLowerCase();
  const element = (tag, text, className) => {
    const node = document.createElement(tag);
    node.textContent = text;
    if (className) node.className = className;
    return node;
  };
  const selections = () => {
    selected.replaceChildren();
    for (const [kind, field] of Object.entries(fields)) {
      const current = new Set();
      lines(field).forEach((line, index) => {
        if (!line.trim()) return;
        current.add(key(line));
        const name = kind === "songs" && !line.includes('"') ? parts(line).join(" · ") : line.trim();
        const chip = element("button", name, "btn-small");
        chip.type = "button";
        chip.setAttribute("aria-label", "Remove " + name);
        chip.append(element("span", "×"));
        chip.addEventListener("click", () => {
          const position = Array.from(selected.children).indexOf(chip);
          const remaining = lines(field);
          remaining.splice(index, 1);
          field.value = remaining.join("\n");
          selections();
          (selected.children[position] || selected.lastElementChild || query).focus();
          status.textContent = "Removed " + name + ".";
        });
        selected.append(chip);
      });
      for (const choice of results.querySelectorAll('[data-kind="' + kind + '"]')) {
        const picked = current.has(key(choice.value));
        choice.disabled = picked;
        choice.lastElementChild.textContent = picked ? "Added" : "Add";
      }
    }
  };
  const showResults = (kind, items) => {
    if (!items.length) return;
    const group = document.createElement("section");
    group.append(element("h3", kind === "artists" ? "Artists" : "Songs"));
    for (const item of items) {
      const name = item.song || item.artist;
      const choice = document.createElement("button");
      choice.type = "button";
      choice.value = item.value;
      choice.dataset.kind = kind;
      const icon = element("span", Array.from(name)[0], "picker-art");
      icon.setAttribute("aria-hidden", "true");
      if (item.artwork) {
        const image = document.createElement("img");
        image.alt = "";
        image.loading = "lazy";
        image.addEventListener("error", () => image.remove());
        image.src = item.artwork;
        icon.append(image);
      }
      const words = element("span", name, "picker-words");
      const details = [item.song && item.artist, item.album, item.source].filter(Boolean);
      words.append(element("small", details.join(" · ")));
      choice.append(icon, words, element("span", "Add", "picker-add"));
      choice.addEventListener("click", () => {
        const field = fields[kind];
        if (lines(field).filter((line) => line.trim()).length >= 20) {
          status.textContent = "Choose up to 20 " + kind + ". Remove one to add another.";
          return;
        }
        field.value += (field.value && !field.value.endsWith("\n") ? "\n" : "") + item.value;
        selections();
        status.textContent = "Added " + name + ".";
        const buttons = Array.from(results.querySelectorAll("button[data-kind]"));
        const next = buttons.slice(buttons.indexOf(choice) + 1).find(button => !button.disabled);
        (next || selected.lastElementChild).focus();
      });
      if (item.preview) {
        const row = element("div", "", "song-tools picker-row");
        row.dataset.songTools = "";
        const link = picker.querySelector("[data-preview]").content.firstElementChild.cloneNode(true);
        link.href = item.preview;
        link.setAttribute("aria-label", "Play " + name + " by " + item.artist);
        row.append(choice, link);
        group.append(row);
      } else {
        group.append(choice);
      }
    }
    results.append(group);
  };

  let request;
  const clear = () => {
    if (results.querySelector("[data-playing]")) {
      document.dispatchEvent(new Event("stop-song-preview"));
    }
    request?.abort();
    request = null;
    status.textContent = "";
    results.replaceChildren();
  };
  const find = async () => {
    clear();
    const term = query.value.trim();
    if (!term) {
      status.textContent = "Enter an artist or song.";
      query.focus();
      return;
    }
    status.textContent = "Searching…";
    const controller = new AbortController();
    request = controller;
    try {
      const url = picker.dataset.picker + "?q=" + encodeURIComponent(term);
      const response = await fetch(url, {
        signal: controller.signal, mode: "same-origin", redirect: "error",
        headers: { "X-Shijhon-Page": query.form.elements.namedItem("csrf").value },
      });
      const data = await response.json();
      if (request !== controller) return;
      if (!response.ok) {
        status.textContent = data.message || "Search is unavailable. Try again.";
        return;
      }
      showResults("artists", data.artists);
      showResults("songs", data.songs);
      selections();
      const total = data.artists.length + data.songs.length;
      const summary = total === 0 ? "No matches." : total === 1 ? "1 result." : total + " results.";
      status.textContent = [summary, data.warning].filter(Boolean).join(" ");
    } catch {
      if (request === controller) status.textContent = "Search is unavailable. Type or paste names below.";
    }
  };

  if (picker.dataset.showFor === "preset") {
    query.form.elements.namedItem("preset").addEventListener("change", clear);
  }
  search.addEventListener("click", find);
  query.addEventListener("input", clear);
  query.addEventListener("keydown", (event) => {
    if (event.key === "Enter" && !event.isComposing) {
      event.preventDefault();
      find();
    }
  });
  for (const field of Object.values(fields)) field.addEventListener("input", selections);
  selections();
  picker.querySelector("[data-picker-tools]").hidden = false;
  picker.querySelector("[data-manual]").open = false;
}

for (const picker of document.querySelectorAll("[data-picker]")) mixPicker(picker);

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

// Replace the named select only when the dial is available. The submitted
// percentage stays intact until a listener moves the dial on an older mix.
for (const select of document.querySelectorAll("select[data-adventure]")) {
  const values = [20, 35, 50, 70, 85];
  const dial = document.createElement("input");
  dial.type = "range";
  if (dial.type !== "range") continue;
  dial.min = "0";
  dial.max = String(values.length - 1);
  dial.value = String(values.reduce((best, n, i) =>
    Math.abs(n - select.value) < Math.abs(values[best] - select.value) ? i : best, 0));
  const saved = document.createElement("input");
  saved.type = "hidden";
  saved.name = select.name;
  saved.value = select.value;
  const caption = document.createElement("span");
  caption.className = "field-help";
  const describe = () => {
    const words = saved.value + "% from new artists";
    caption.textContent = words;
    dial.setAttribute("aria-valuetext", words);
  };
  dial.addEventListener("input", () => {
    saved.value = values[dial.valueAsNumber];
    describe();
  });
  describe();
  const ends = document.createElement("span");
  ends.className = "dial-ends";
  for (const word of ["Familiar", "Adventurous"]) {
    const end = document.createElement("span");
    end.textContent = word;
    ends.append(end);
  }
  dial.disabled = saved.disabled = select.disabled;
  select.replaceWith(saved, ends, dial, caption);
}

for (const share of document.querySelectorAll("input[data-share]")) {
  const count = share.closest("label").querySelector("[data-count]");
  share.addEventListener("input", () => {
    count.textContent = share.validity.valid ? Math.ceil(share.valueAsNumber / 2) : "–";
  });
}
