// Diagnostics' "Copy report": copies the report shown under "Report for a bug report".
// Over plain HTTP the browser offers no clipboard to pages: the report is then opened and
// selected, ready to copy with the keyboard.
const button = document.querySelector("[data-copy-report]");
const source = button && document.getElementById(button.dataset.copyReport);
const said = document.querySelector("[data-report-said]");
if (button && source && said) {
  button.hidden = false;
  let timer;
  const tell = (words) => {
    said.textContent = words;
    said.classList.add("is-shown");
    clearTimeout(timer);
    timer = setTimeout(() => said.classList.remove("is-shown"), 2400);
  };
  const select = () => {
    source.closest("details")?.setAttribute("open", "");
    source.focus();
    source.select();
  };
  button.addEventListener("click", async () => {
    if (navigator.clipboard) {
      try {
        await navigator.clipboard.writeText(source.value);
        tell("Copied");
        return;
      } catch {
        // (refused: selected below)
      }
    }
    select();
    tell("Selected: press Ctrl+C or ⌘C to copy it");
  });
}
