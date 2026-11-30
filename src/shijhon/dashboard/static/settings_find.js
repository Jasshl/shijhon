// Finding a setting from the sidebar, on an administrator's pages, and the settings' folds.
//
// The field under "Server" searches every setting the pages can change: its list is asked
// for once, when the field is first used, and searched here as it is typed (the same rule as
// the page of results, finder.search). Choosing a result opens its page at the setting, with
// the folds it is in open; on the page already, the folds open in place and the row is
// lit. Without this script the field's form opens the page of results, and a result's link
// opens its folds by its "show".
//
// The folds marked data-animate ("Advanced settings", "Rarely changed") open and close with
// their height moving, unless reduced motion is asked for.
(() => {
  "use strict";

  const reduced = window.matchMedia("(prefers-reduced-motion: reduce)");
  const finePointer = window.matchMedia("(pointer: fine)");
  const MAX_SHOWN = 8;

  // --- folds ---------------------------------------------------------------------------

  const running = new WeakMap(); // details -> its animation
  const wanted = new WeakMap(); // details -> whether it is to be open (during an animation)

  function isOpen(details) {
    return wanted.has(details) ? wanted.get(details) : details.open;
  }

  // Open or close a fold; its height moves from where it is to where it goes. Resolves
  // when it is there.
  function setOpen(details, open, animate) {
    if (isOpen(details) === open && !running.has(details)) return Promise.resolve();
    const summary = details.querySelector(":scope > summary");
    const from = details.getBoundingClientRect().height;
    const before = running.get(details);
    if (before) before.cancel();
    if (!animate || reduced.matches || !summary || typeof details.animate !== "function") {
      wanted.delete(details);
      details.open = open;
      return Promise.resolve();
    }
    details.open = true;
    const to = open
      ? details.getBoundingClientRect().height
      : summary.getBoundingClientRect().height;
    wanted.set(details, open);
    details.style.overflow = "hidden";
    const distance = Math.abs(to - from);
    const animation = details.animate(
      { height: [`${from}px`, `${to}px`] },
      {
        duration: Math.min(420, Math.max(180, distance * 0.6)),
        easing: "cubic-bezier(0.2, 0, 0, 1)",
      },
    );
    running.set(details, animation);
    return animation.finished.then(
      () => {
        running.delete(details);
        wanted.delete(details);
        details.open = open;
        details.style.overflow = "";
      },
      () => {}, // (replaced by another: that one finishes it)
    );
  }

  document.addEventListener("click", (event) => {
    const summary = event.target.closest("details[data-animate] > summary");
    if (!summary || event.defaultPrevented) return;
    event.preventDefault();
    const details = summary.parentElement;
    setOpen(details, !isOpen(details), true);
  });

  // --- showing a setting ---------------------------------------------------------------

  // The row a link to "id" means: a setting's row (its control, or its label's id), else
  // the element itself.
  function rowOf(target) {
    return target.closest(".setting") || target;
  }

  // Open the folds around the element with this id, bring it into view and light it. The
  // outermost closed fold moves; the ones inside it open at once, so it moves to its full
  // height. Returns whether the id was found.
  function reveal(id, smooth) {
    const target = id ? document.getElementById(id) : null;
    if (!target) return false;
    const row = rowOf(target);
    const folds = [];
    for (let at = row.parentElement; at; at = at.parentElement) {
      if (at.tagName === "DETAILS" && !at.classList.contains("menu")) folds.unshift(at);
    }
    const closed = folds.filter((details) => !isOpen(details));
    for (const details of closed.slice(1)) setOpen(details, true, false);
    const opened = closed.length ? setOpen(closed[0], true, smooth) : Promise.resolve();
    opened.then(() => {
      const motion = smooth && !reduced.matches ? "smooth" : "auto";
      row.scrollIntoView({ block: "center", behavior: motion });
      // A pointer and a keyboard: into its control. On a touch screen the control is not
      // focused (no keyboard pops up); the row is, for a screen reader.
      const control = target.matches("input, select, textarea, button") ? target : null;
      if (control && finePointer.matches && !control.disabled) {
        control.focus({ preventScroll: true });
      } else {
        if (!row.hasAttribute("tabindex")) row.setAttribute("tabindex", "-1");
        row.focus({ preventScroll: true });
      }
      row.classList.remove("is-found");
      void row.offsetWidth; // (so the light starts again)
      row.classList.add("is-found");
    });
    return true;
  }

  document.addEventListener("animationend", (event) => {
    if (event.animationName === "found") event.target.classList.remove("is-found");
  });

  // A page opened at a setting (a result on another page, or a link to one).
  function revealHash() {
    const id = decodeURIComponent(location.hash.slice(1));
    const target = id ? document.getElementById(id) : null;
    if (target && target.closest(".setting")) reveal(id, false);
  }
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", revealHash, { once: true });
  } else {
    revealHash();
  }

  // --- the search ----------------------------------------------------------------------

  let index = null; // the settings, once asked for: Promise of a list

  function load(url) {
    if (!index) {
      index = fetch(url, { credentials: "same-origin", headers: { accept: "application/json" } })
        .then((response) => {
          if (!response.ok) throw new Error(String(response.status));
          return response.json();
        })
        .then((list) =>
          list.map((item) => ({
            ...item,
            label: fold(item.l),
            key: fold(item.k),
            group: fold(`${item.g} ${item.p}`),
            help: fold(item.h),
          })),
        )
        .catch((error) => {
          index = null; // (asked again next time; meanwhile the form opens the results page)
          throw error;
        });
    }
    return index;
  }

  function fold(text) {
    return text.normalize("NFKD").replace(/[̀-ͯ]/g, "").toLowerCase().replaceAll("_", " ");
  }

  // As finder.search: every word somewhere; in the label counts most, then the key, the
  // group or page, the help; a label that starts with the query first.
  function search(list, query) {
    const words = fold(query).split(/\s+/).filter(Boolean);
    if (!words.length) return [];
    const whole = words.join(" ");
    const scored = [];
    list.forEach((item, order) => {
      let score = 0;
      for (const word of words) {
        if (item.label.includes(word)) score += 8;
        else if (item.key.includes(word)) score += 6;
        else if (item.group.includes(word)) score += 3;
        else if (item.help.includes(word)) score += 1;
        else return;
      }
      if (item.label.startsWith(whole)) score += 20;
      scored.push([score, order, item]);
    });
    scored.sort((a, b) => b[0] - a[0] || a[1] - b[1]);
    return scored.map((entry) => entry[2]);
  }

  function setUp(form) {
    const input = form.querySelector("input[type=search]");
    if (!input) return;
    const list = document.createElement("div"); // (not a list: the menu's lists are laid out)
    list.className = "find-list";
    list.id = `${input.id}-list`;
    list.setAttribute("role", "listbox");
    list.setAttribute("aria-label", "Settings found");
    list.hidden = true;
    const said = document.createElement("p");
    said.className = "visually-hidden";
    said.setAttribute("role", "status");
    form.append(list, said);
    input.setAttribute("role", "combobox");
    input.setAttribute("aria-autocomplete", "list");
    input.setAttribute("aria-expanded", "false");
    input.setAttribute("aria-controls", list.id);

    let shown = []; // the options: results, then perhaps "all results"
    let active = -1;
    let ready = false; // the list has been read

    function place() {
      const box = input.getBoundingClientRect();
      const width = Math.min(Math.max(box.width, 416), window.innerWidth - box.left - 16);
      list.style.left = `${box.left}px`;
      list.style.top = `${box.bottom + 4}px`;
      list.style.width = `${Math.max(width, box.width)}px`;
      list.style.maxHeight = `${Math.max(160, window.innerHeight - box.bottom - 24)}px`;
    }

    function close() {
      list.hidden = true;
      input.setAttribute("aria-expanded", "false");
      input.removeAttribute("aria-activedescendant");
      active = -1;
    }

    function select(at) {
      active = at;
      list.querySelectorAll("[role=option]").forEach((option, i) => {
        const on = i === at;
        option.setAttribute("aria-selected", String(on));
        if (on) {
          input.setAttribute("aria-activedescendant", option.id);
          option.scrollIntoView({ block: "nearest" });
        }
      });
      if (at < 0) input.removeAttribute("aria-activedescendant");
    }

    function draw(found, query) {
      list.replaceChildren();
      shown = found.slice(0, MAX_SHOWN);
      if (found.length > MAX_SHOWN) {
        shown.push({ all: true, count: found.length });
      }
      shown.forEach((item, i) => {
        const option = document.createElement("div");
        option.id = `${list.id}-${i}`;
        option.setAttribute("role", "option");
        option.setAttribute("aria-selected", "false");
        if (item.all) {
          option.className = "find-all";
          option.textContent = `All ${item.count} settings found`;
        } else {
          const label = document.createElement("span");
          label.className = "find-label";
          label.textContent = item.l;
          const where = document.createElement("span");
          where.className = "find-where";
          where.textContent = item.w;
          option.append(label, where);
        }
        option.addEventListener("pointerdown", (event) => event.preventDefault()); // (focus stays)
        option.addEventListener("click", () => go(item, query));
        list.append(option);
      });
      if (!found.length) {
        const none = document.createElement("p");
        none.className = "find-none";
        none.textContent = "No setting matches. Try fewer or other words.";
        list.append(none);
      }
      said.textContent = found.length
        ? `${found.length} setting${found.length === 1 ? "" : "s"} found`
        : "No setting found";
      place();
      list.hidden = false;
      input.setAttribute("aria-expanded", "true");
      select(-1);
    }

    function update() {
      const query = input.value;
      if (!query.trim()) {
        close();
        said.textContent = "";
        return;
      }
      load(form.dataset.index).then(
        (items) => {
          ready = true;
          if (input.value === query) draw(search(items, query), query);
        },
        () => {}, // (the form still opens the results page)
      );
    }

    function go(item, query) {
      if (item.all) {
        location.assign(`${form.action}?q=${encodeURIComponent(query)}`);
        return;
      }
      const url = new URL(item.u, location.href);
      if (url.pathname !== location.pathname) {
        location.assign(url.href);
        return;
      }
      close();
      input.value = "";
      said.textContent = "";
      const menu = form.closest("details.menu");
      if (menu) menu.open = false;
      history.replaceState(history.state, "", location.pathname + location.search + url.hash);
      reveal(decodeURIComponent(url.hash.slice(1)), true);
    }

    input.addEventListener("focus", () => {
      load(form.dataset.index).catch(() => {});
      if (input.value.trim()) update();
    });
    input.addEventListener("input", update);
    input.addEventListener("blur", close);
    input.addEventListener("keydown", (event) => {
      const options = list.hidden ? 0 : shown.length;
      if (event.key === "ArrowDown" && options) {
        event.preventDefault();
        select((active + 1) % options);
      } else if (event.key === "ArrowUp" && options) {
        event.preventDefault();
        select(active <= 0 ? options - 1 : active - 1);
      } else if (event.key === "Escape") {
        if (!list.hidden) {
          event.preventDefault();
          close();
        } else if (input.value) {
          event.preventDefault();
          input.value = "";
        }
      }
    });
    form.addEventListener("submit", (event) => {
      // Enter: the chosen result, else the first; with nothing found (or the list not
      // read), the page of results.
      if (!ready || list.hidden || !shown.length) return;
      event.preventDefault();
      go(shown[active >= 0 ? active : 0], input.value);
    });
    window.addEventListener("resize", () => list.hidden || place());
    document.addEventListener("scroll", () => list.hidden || place(), true);
  }

  document.querySelectorAll("form.find").forEach(setUp);
})();
