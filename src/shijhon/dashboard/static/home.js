"use strict";

if ("serviceWorker" in navigator && window.isSecureContext) {
  const worker = new URL("../worker.js", document.currentScript.src);
  navigator.serviceWorker.register(worker).catch(() => {
    // Installation may be disabled. All dashboard functions still work online.
  });
}

const installApp = document.querySelector("[data-install]");
window.addEventListener("beforeinstallprompt", event => {
  if (!installApp || window.matchMedia("(display-mode: standalone)").matches) return;
  event.preventDefault();
  installApp.hidden = false;
  installApp.onclick = () => {
    installApp.hidden = true;
    installApp.onclick = null;
    event.prompt();
  };
});
window.addEventListener("appinstalled", () => {
  if (installApp) installApp.hidden = true;
});

// Leave the ordinary link in place if the session changed or the request failed.
async function loadPersonalPicks(target) {
  try {
    const reply = await fetch(target.dataset.picksUrl, {
      mode: "same-origin", redirect: "error", headers: {"X-Shijhon-Page": target.dataset.page},
    });
    if (!reply.ok) return;
    const doc = new DOMParser().parseFromString(await reply.text(), "text/html");
    const songs = doc.querySelector("[data-personal-picks]");
    if (songs && !target.contains(document.activeElement)) target.replaceWith(songs);
  } catch {
    // Following the link will also handle a new sign-in.
  }
}
for (const target of document.querySelectorAll("[data-picks-url]")) loadPersonalPicks(target);
