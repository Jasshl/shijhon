// "Copy" beside an address: copies the text of the element it names. Over plain HTTP the
// browser offers no clipboard to pages: the address is then selected, ready to copy with
// the keyboard.
for (const button of document.querySelectorAll("[data-copy]")) {
  const source = document.getElementById(button.dataset.copy);
  const said = button.parentElement.querySelector("[data-copy-said]");
  if (!source) continue;
  button.hidden = false;
  let timer;
  const tell = (words) => {
    if (!said) return;
    said.textContent = words;
    clearTimeout(timer);
    timer = setTimeout(() => (said.textContent = ""), 2400);
  };
  button.addEventListener("click", async () => {
    if (navigator.clipboard) {
      try {
        await navigator.clipboard.writeText(source.textContent.trim());
        tell("Copied");
        return;
      } catch {
        // (refused: selected instead)
      }
    }
    const range = document.createRange();
    range.selectNodeContents(source);
    const selection = window.getSelection();
    selection.removeAllRanges();
    selection.addRange(range);
    tell("Selected: press Ctrl+C or ⌘C to copy it");
  });
}
