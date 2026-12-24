"use strict";

// Rows can arrive later when a mix, import or suggestion list updates.
(() => {
  const missing = image => image.classList.add("cover-missing");
  document.addEventListener("error", event => {
    const image = event.target;
    if (image instanceof HTMLImageElement && image.matches(".music-cover img")) missing(image);
  }, true);
  for (const image of document.querySelectorAll(".music-cover img")) {
    if (image.complete && !image.naturalWidth) missing(image);
  }

  // Let the browser use its native range requests. Only after a decoder
  // failure, fetch one complete MP3 and seek locally within that copy.
  function player(audio, unavailable, message) {
    const request = new AbortController();
    let retrying = false;
    let copy;
    function start() {
      audio.play().catch(error => {
        if (error.name === "NotAllowedError") message("Press play to hear this song.");
        else if (error.name !== "AbortError" && error.name !== "NotSupportedError") unavailable();
      });
    }
    audio.addEventListener("error", async () => {
      if (retrying || ![3, 4].includes(audio.error?.code)) {
        unavailable();
        return;
      }
      retrying = true;
      message("Preparing MP3…");
      const position = audio.currentTime;
      try {
        const url = new URL(audio.src);
        url.searchParams.set("format", "mp3");
        const response = await fetch(url, {
          mode: "same-origin", redirect: "error", referrerPolicy: "no-referrer",
          signal: request.signal
        });
        if (!response.ok || response.headers.get("content-type") !== "audio/mpeg") {
          unavailable();
          return;
        }
        const blob = await response.blob();
        if (request.signal.aborted || !audio.isConnected) return;
        copy = URL.createObjectURL(blob);
        audio.src = copy;
        if (position) audio.currentTime = position;
        start();
      } catch {
        if (!request.signal.aborted) unavailable();
      }
    }, { signal: request.signal });
    audio.addEventListener("playing", () => message(""));
    return {
      start,
      dispose() {
        request.abort();
        if (copy) URL.revokeObjectURL(copy);
      }
    };
  }

  let active;
  function stop() {
    if (!active) return;
    const { audio, link, box, controls } = active;
    active = null;
    controls.dispose();
    audio.pause();
    audio.removeAttribute("src");
    audio.load();
    link.removeAttribute("data-playing");
    link.setAttribute("aria-label", audio.getAttribute("aria-label"));
    link.title = "Play";
    box.remove();
  }

  function play(link) {
    if (active?.link === link) {
      stop();
      return;
    }
    stop();
    const box = document.createElement("div");
    box.className = "song-player";
    const audio = document.createElement("audio");
    audio.controls = true;
    audio.setAttribute("aria-label", link.getAttribute("aria-label"));
    const status = document.createElement("span");
    status.setAttribute("role", "status");
    status.textContent = "Loading song…";
    box.append(audio, status);
    link.closest("[data-song-tools]").append(box);
    link.dataset.playing = "";
    link.setAttribute("aria-label", audio.getAttribute("aria-label").replace(/^Play /, "Stop "));
    link.title = "Stop";
    const unavailable = () => {
      if (active?.audio !== audio) return;
      audio.hidden = true;
      status.textContent = "Playback unavailable. Try another song or reload the list.";
    };
    const controls = player(audio, unavailable, text => { status.textContent = text; });
    active = { audio, link, box, controls };
    audio.addEventListener("ended", () => { if (active?.audio === audio) stop(); });
    audio.src = link.href + "/preview";
    controls.start();
  }

  async function react(row, button) {
    if (row.hasAttribute("aria-busy")) return;
    row.setAttribute("aria-busy", "true");
    const notice = row.querySelector(".song-feedback");
    const menu = row.querySelector(".song-options");
    const action = button.dataset.reaction;
    const body = new URLSearchParams({ csrf: row.dataset.csrf, action });
    if (action === "undo") body.set("undo", button.value);
    const link = row.querySelector("[data-song-preview]");
    const trigger = menu.querySelector("summary");
    if (button === document.activeElement) trigger.focus({ preventScroll: true });
    menu.open = false;
    notice.hidden = false;
    const message = document.createElement("span");
    message.textContent = "Saving…";
    notice.replaceChildren(message);
    try {
      const response = await fetch(link.href, {
        method: "POST", body, headers: { Accept: "application/json" },
        mode: "same-origin", referrerPolicy: "no-referrer", redirect: "error"
      });
      const result = await response.json();
      message.textContent = result.message;
      if (response.ok && result.undo) {
        const undo = document.createElement("button");
        undo.type = "button";
        undo.className = "btn-small";
        undo.dataset.reaction = "undo";
        undo.value = result.undo;
        undo.textContent = "Undo";
        notice.append(undo);
      }
    } catch {
      message.textContent = "Couldn't confirm this change. Check Your taste before trying again.";
      if (action === "undo") notice.append(button);
    } finally {
      row.removeAttribute("aria-busy");
    }
  }

  document.addEventListener("click", event => {
    const target = event.target;
    const row = target.closest("[data-song-tools]");
    for (const menu of document.querySelectorAll(".song-options[open]")) {
      if (!menu.contains(target)) menu.open = false;
    }
    if (!row) return;
    const link = target.closest("[data-song-preview]");
    if (link && !event.ctrlKey && !event.metaKey && !event.shiftKey && !event.altKey) {
      event.preventDefault();
      play(link);
    }
    const button = target.closest("button[data-reaction]");
    if (button) react(row, button);
  });

  document.addEventListener("toggle", event => {
    const menu = event.target;
    if (!menu.matches(".song-options[open]")) return;
    const reactions = menu.querySelector(".song-reactions");
    if (reactions) reactions.hidden = false;
  }, true);

  document.addEventListener("keydown", event => {
    const menu = event.target.closest(".song-options[open]");
    if (menu && event.key === "Escape") {
      menu.open = false;
      menu.querySelector("summary").focus();
    }
  });

  const direct = document.querySelector("audio[data-song-player]");
  if (direct) {
    const status = direct.nextElementSibling;
    const failure = status.textContent;
    const message = text => {
      status.textContent = text;
      status.hidden = !text;
    };
    const controls = player(direct, () => message(failure), message);
    window.addEventListener("pagehide", event => {
      if (!event.persisted) controls.dispose();
    });
  }
  document.addEventListener("stop-song-preview", stop);
  window.addEventListener("pagehide", stop);
})();
