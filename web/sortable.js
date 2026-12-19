// Each list owns its order and persistence. Only preview positions change during a drag.
function sortHandle(row, label, onMove) {
  const handle = document.createElement("button");
  handle.type = "button";
  handle.className = "sort-handle";
  handle.title = "拖动排序，也可用 ↑ ↓ 键调整";
  handle.setAttribute("aria-label", "调整" + label + "顺序");
  handle.setAttribute("aria-keyshortcuts", "ArrowUp ArrowDown Home End");
  row.classList.add("sort-card");

  function commit(from, to, keyboard) {
    const list = row.parentElement;
    if (!list || from === to) return;
    onMove(from, to);
    const moved = list.children[to];
    if (keyboard) moved?.querySelector(".sort-handle")?.focus({preventScroll: true});
    moved?.scrollIntoView({block: "nearest"});
    document.querySelector("#sortAnnouncement").textContent =
      label + "已移至第 " + (to + 1) + " 位，共 " + list.children.length + " 项";
  }

  handle.addEventListener("keydown", event => {
    const siblings = [...row.parentElement.children];
    const from = siblings.indexOf(row);
    const last = siblings.length - 1;
    const to = {ArrowUp: Math.max(0, from - 1), ArrowDown: Math.min(last, from + 1),
      Home: 0, End: last}[event.key];
    if (typeof to !== "number") return;
    event.preventDefault();
    commit(from, to, true);
  });

  row.addEventListener("pointerdown", event => {
    if (event.button !== 0 || !event.isPrimary || document.body.classList.contains("sorting")) return;
    if (event.target.closest(".sort-card") !== row) return;
    const control = event.target.closest("button, input, textarea, select, label, fieldset, a");
    if (control && control !== handle && !control.matches(".rule-select")) return;
    // Leave normal touch scrolling available outside the handle.
    if (event.pointerType !== "mouse" && control !== handle) return;
    const list = row.parentElement;
    const items = [...list.children];
    if (items.length < 2) return;
    const from = items.indexOf(row);
    const id = event.pointerId;
    const start = event.clientY;
    const listeners = new AbortController();
    const options = {signal: listeners.signal};
    let y = start, to = from, frame = 0;
    let boxes, origin, gap;

    function preview() {
      const rect = list.getBoundingClientRect();
      const offset = Math.max(boxes[0].top - boxes[from].top,
        Math.min(boxes.at(-1).bottom - boxes[from].bottom,
          y - start + origin - (rect.top - list.scrollTop)));
      to = from;
      while (to > 0 && boxes[from].top + offset < boxes[to - 1].top + boxes[to - 1].height / 2) to--;
      while (to < items.length - 1 && boxes[from].bottom + offset > boxes[to + 1].top + boxes[to + 1].height / 2) to++;
      const distance = boxes[from].height + gap;
      items.forEach((item, i) => {
        const shift = i === from ? offset : i >= to && i < from ? distance
          : i > from && i <= to ? -distance : 0;
        item.style.transform = shift ? "translateY(" + shift + "px)" : "";
      });
    }

    function scroll() {
      const rect = list.getBoundingClientRect();
      const inner = list.scrollHeight > list.clientHeight && getComputedStyle(list).overflowY === "auto";
      const top = inner ? Math.max(rect.top, 0) : 0;
      const bottom = inner ? Math.min(rect.bottom, innerHeight) : innerHeight;
      const speed = y < top + 44 && (inner || rect.top < 0) ? -12
        : y > bottom - 44 && (inner || rect.bottom > innerHeight) ? 12 : 0;
      if (speed) {
        const before = list.scrollTop;
        if (inner) list.scrollTop += speed;
        if (list.scrollTop === before && (speed < 0 ? rect.top < 0 : rect.bottom > innerHeight)) {
          window.scrollBy(0, speed);
        }
        preview();
      }
      frame = requestAnimationFrame(scroll);
    }

    function move(e) {
      if (e.pointerId !== id) return;
      y = e.clientY;
      if (!boxes) {
        if (Math.abs(y - start) < 5) return;
        if (!row.isConnected || !e.buttons) return finish(false);
        row.setPointerCapture(id);
        origin = list.getBoundingClientRect().top - list.scrollTop;
        boxes = items.map(item => item.getBoundingClientRect());
        gap = boxes[1].top - boxes[0].bottom;
        document.body.classList.add("sorting");
        list.classList.add("sorting-list");
        row.classList.add("dragging");
        frame = requestAnimationFrame(scroll);
      }
      preview();
    }

    function finish(drop) {
      listeners.abort();
      if (!boxes) return;
      cancelAnimationFrame(frame);
      if (row.hasPointerCapture(id)) row.releasePointerCapture(id);
      items.forEach(item => item.style.transform = "");
      document.body.classList.remove("sorting");
      list.classList.remove("sorting-list");
      row.classList.remove("dragging");
      if (drop && row.isConnected && !row.closest("[inert]") &&
          items.every((item, i) => item === list.children[i])) {
        commit(from, to, false);
      }
    }

    window.addEventListener("pointermove", move, options);
    window.addEventListener("pointerup", e => { if (e.pointerId === id) finish(true); }, options);
    window.addEventListener("pointercancel", e => { if (e.pointerId === id) finish(false); }, options);
    window.addEventListener("blur", () => finish(false), options);
    window.addEventListener("keydown", e => { if (e.key === "Escape") finish(false); }, options);
  });
  return handle;
}
