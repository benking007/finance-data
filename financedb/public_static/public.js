"use strict";

const search = document.querySelector("#catalog-search");
if (search) {
  const groups = Array.from(document.querySelectorAll("[data-category]"));
  const empty = document.querySelector("#catalog-empty");

  function filterCatalog() {
    const terms = search.value.trim().toLocaleLowerCase().split(/\s+/).filter(Boolean);
    let hit = false;
    for (const group of groups) {
      let visible = false;
      for (const dataset of group.querySelectorAll("[data-dataset]")) {
        const name = dataset.dataset.search.toLocaleLowerCase();
        dataset.hidden = !terms.every((term) => name.includes(term));
        if (!dataset.hidden) visible = true;
      }
      group.hidden = !visible;
      if (visible) hit = true;
    }
    empty.hidden = hit;
  }

  search.value = new URLSearchParams(window.location.search).get("q") ?? "";
  search.addEventListener("input", filterCatalog);
  filterCatalog();
}

if (navigator.clipboard) {
  for (const button of document.querySelectorAll("[data-copy]")) {
    button.hidden = false;
    button.addEventListener("click", async () => {
      const code = button.closest(".command").querySelector("code");
      try {
        await navigator.clipboard.writeText(code.textContent);
        button.textContent = "已复制";
      } catch {
        const selection = window.getSelection();
        const range = document.createRange();
        range.selectNodeContents(code);
        selection.removeAllRanges();
        selection.addRange(range);
        button.textContent = "请复制所选命令";
      }
    });
  }
}
