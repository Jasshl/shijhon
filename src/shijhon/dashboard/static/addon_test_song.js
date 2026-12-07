// The test song is folded at the page's end. A link to #test-song (the first steps', or the
// address a test returns to) opens it and brings it into view; so does its link clicked
// again after it was closed.
const fold = document.getElementById("test-song");
if (fold) {
  const reveal = () => {
    if (location.hash !== "#test-song" || fold.open) return;
    fold.open = true;
    fold.scrollIntoView();
  };
  addEventListener("hashchange", reveal);
  reveal();
  for (const link of document.querySelectorAll('a[href="#test-song"]')) {
    link.addEventListener("click", () => {
      fold.open = true;
    });
  }
}
