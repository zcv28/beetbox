// beetbox page behaviour. Plain JS, no build step.
//
// Signed in, links and forms swap the page body in place (htmx boost) instead of
// reloading it, so this file runs once per visit. It has two kinds of code:
//  - document-level handlers, set up once, that find what they need when they run;
//  - init(root), run for the first page and for every piece of page htmx swaps in.
"use strict";

// Elements matching sel inside root, root itself included.
const within = (root, sel) => [
  ...(root.matches && root.matches(sel) ? [root] : []),
  ...(root.querySelectorAll ? root.querySelectorAll(sel) : []),
];

// Lucide icons (ISC), as in partials/macros.html.
const ICON = {
  success: '<circle cx="12" cy="12" r="10"/><path d="m9 12 2 2 4-4"/>',
  destructive: '<circle cx="12" cy="12" r="10"/><path d="m15 9-6 6"/><path d="m9 9 6 6"/>',
  info: '<circle cx="12" cy="12" r="10"/><path d="M12 16v-4"/><path d="M12 8h.01"/>',
  x: '<path d="M18 6 6 18"/><path d="m6 6 12 12"/>',
};
const svg = (name, cls) => `<svg class="${cls}" xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${ICON[name]}</svg>`;

// ------------------------------------------------------------------ toasts
// Pop-ups come from the jobs panel (finished jobs and downloads) and from in-place
// actions (an HX-Trigger "toast" header). Successes leave after four seconds, eight
// when they offer Undo, never while hovered; failures stay until dismissed.
(() => {
  const box = document.getElementById("toasts");
  if (!box) return;
  const dismiss = (t) => {
    t.classList.add("leaving");
    setTimeout(() => t.remove(), 200);
  };
  const arm = (t) => {
    if (t.dataset.armed) return;
    t.dataset.armed = "1";
    t.classList.add("arriving");
    t.addEventListener("animationend", () => t.classList.remove("arriving"), { once: true });
    if (t.hasAttribute("data-sticky")) return;
    const wait = Number(t.dataset.timeout || 4000);
    let timer = setTimeout(() => dismiss(t), wait);
    t.addEventListener("mouseenter", () => clearTimeout(timer));
    t.addEventListener("mouseleave", () => { timer = setTimeout(() => dismiss(t), 2000); });
  };
  new MutationObserver(() => box.querySelectorAll(".toast").forEach(arm)).observe(box, { childList: true, subtree: true });

  // {title, text, kind: success | destructive | info, undo: {url, vals}}
  window.beetsToast = (d) => {
    const kind = d.kind || "success";
    const t = document.createElement("div");
    t.className = "toast";
    t.setAttribute("role", kind === "destructive" ? "alert" : "status");
    if (kind !== "info") t.dataset.variant = kind;
    if (kind === "destructive") t.setAttribute("data-sticky", "");
    if (d.undo) t.dataset.timeout = "8000";
    t.innerHTML = `<div class="toast-content">${svg(kind, "toast-icon")}<div class="toast-text"><p class="toast-title"></p></div><button class="toast-close" type="button" aria-label="Dismiss">${svg("x", "")}</button></div>`;
    t.querySelector(".toast-title").textContent = d.title || "";
    const text = t.querySelector(".toast-text");
    if (d.text) {
      const p = document.createElement("p");
      p.className = "toast-description";
      p.textContent = d.text;
      text.append(p);
    }
    if (d.undo) {
      const actions = document.createElement("div");
      actions.className = "toast-actions";
      const b = document.createElement("button");
      b.className = "btn";
      b.type = "button";
      b.dataset.variant = "outline";
      b.dataset.size = "xs";
      b.textContent = "Undo";
      b.addEventListener("click", () => {
        b.disabled = true;
        htmx.ajax("POST", d.undo.url, { values: d.undo.vals || {}, swap: "none" })
          .then(() => htmx.ajax("GET", location.pathname + location.search, { target: "body", swap: "innerHTML" }))
          .finally(() => dismiss(t));
      });
      actions.append(b);
      text.append(actions);
    }
    box.append(t);
  };
  document.body.addEventListener("toast", (e) => window.beetsToast(e.detail.value || e.detail));
  box.addEventListener("click", (e) => {
    const close = e.target.closest(".toast-close");
    if (close) dismiss(close.closest(".toast"));
  });
})();

// ------------------------------------------------------------------- theme
// Light, dark or the browser's setting, chosen from the sidebar. The choice applies at
// once and is kept in a cookie, so the server sends every later page already in it.
(() => {
  const BAR = { light: "#ffffff", dark: "#0a0a0a" };
  const apply = (theme) => {
    const root = document.documentElement;
    const fixed = theme === "light" || theme === "dark";
    if (fixed) root.dataset.theme = theme; else delete root.dataset.theme;
    document.cookie = `beetbox_theme=${fixed ? theme : ""}; path=/; max-age=${fixed ? 31536000 : 0}; samesite=lax`;
    // The browser's own bar (and the installed app's title bar) follows.
    document.querySelectorAll('meta[name="theme-color"]').forEach((m) => m.remove());
    for (const t of fixed ? [theme] : ["light", "dark"]) {
      const m = document.createElement("meta");
      m.name = "theme-color";
      m.content = BAR[t];
      if (!fixed) m.media = `(prefers-color-scheme: ${t})`;
      document.head.append(m);
    }
    for (const b of document.querySelectorAll("[data-theme-set]")) {
      b.setAttribute("aria-pressed", String(b.dataset.themeSet === (fixed ? theme : "")));
    }
  };
  document.addEventListener("click", (e) => {
    const b = e.target.closest && e.target.closest("[data-theme-set]");
    if (!b) return;
    apply(b.dataset.themeSet);
    const menu = b.closest("[popover]");
    if (menu) menu.hidePopover();
  });
})();

// ---------------------------------------------------------- mobile sidebar
// The sheet is part of the swapped page, so its buttons are found when clicked.
document.addEventListener("click", (e) => {
  const sheet = document.getElementById("sidebar-mobile");
  if (!sheet || typeof sheet.showModal !== "function") return;
  if (e.target.closest("#sidebar-open")) sheet.showModal();
  else if (e.target.closest(".sidebar-mobile-close")) sheet.close();
  // A click on the backdrop lands on the dialog itself.
  else if (e.target === sheet) sheet.close();
});

// ----------------------------------------------------------- confirmations
// Forms with data-confirm ask first, in the page's dialog:
//   data-confirm="text"  data-confirm-button="Delete"  data-confirm-kind="default"
//   data-confirm-checked="delete" data-confirm-alt="text when that checkbox is ticked"
//   data-confirm-alt-button="button label when that checkbox is ticked"
// The dialog is titled with the action, and Cancel has focus, so Enter never destroys.
// The submit is stopped here, before htmx (boosted and hx-post forms) sees it.
document.addEventListener("submit", (e) => {
  const form = e.target;
  if (!form.dataset || !form.dataset.confirm) return;
  if (form.dataset.confirmed === "1") { delete form.dataset.confirmed; return; }
  e.preventDefault();
  e.stopPropagation();
  const box = form.dataset.confirmChecked && form.elements[form.dataset.confirmChecked];
  const alt = box && box.checked;
  const text = alt ? form.dataset.confirmAlt : form.dataset.confirm;
  const label = (alt && form.dataset.confirmAltButton) || form.dataset.confirmButton || "Continue";
  const go = () => { form.dataset.confirmed = "1"; form.requestSubmit(e.submitter || undefined); };
  const dialog = document.getElementById("confirm-dialog");
  if (!dialog || typeof dialog.showModal !== "function") {
    if (window.confirm(text)) go();
    return;
  }
  document.getElementById("confirm-title").textContent = `${label}?`;
  document.getElementById("confirm-text").textContent = text;
  const ok = document.getElementById("confirm-ok");
  ok.textContent = label;
  ok.dataset.variant = form.dataset.confirmKind === "default" ? "default" : "destructive";
  dialog.returnValue = "";
  dialog.onclose = () => { if (dialog.returnValue === "ok") go(); };
  dialog.showModal();
  document.getElementById("confirm-cancel").focus();
}, true);

// A submit button with data-label-alt says what it will do once the form's checkbox is ticked.
document.addEventListener("change", (e) => {
  const form = e.target.form;
  if (!form || !form.dataset.confirmChecked || e.target.name !== form.dataset.confirmChecked) return;
  for (const btn of form.querySelectorAll("button[data-label-alt]")) {
    if (!btn.dataset.label) btn.dataset.label = btn.textContent;
    btn.textContent = e.target.checked ? btn.dataset.labelAlt : btn.dataset.label;
  }
});

// ------------------------------------------------------------ audio player
// The player sits outside the swapped page (hx-preserve), so it keeps playing
// while you move around.
(() => {
  const bar = document.getElementById("player-bar");
  const player = document.getElementById("player");
  if (!bar || !player) return;
  const name = document.getElementById("player-name");
  let current = null;
  let currentSrc = "";

  // Play buttons on a freshly swapped page show the state of what is playing.
  const mark = (btn, playing) => {
    if (!btn) return;
    btn.classList.toggle("playing", playing);
    btn.setAttribute("aria-pressed", playing ? "true" : "false");
  };
  const markAll = () => {
    for (const b of document.querySelectorAll("button.play")) mark(b, b.dataset.src === currentSrc && !player.paused);
  };
  player.addEventListener("pause", markAll);
  player.addEventListener("ended", markAll);
  player.addEventListener("play", markAll);
  document.addEventListener("htmx:load", markAll);

  window.beetsPlay = (btn) => {
    if (btn.dataset.src === currentSrc && !player.paused) { player.pause(); return; }
    if (btn.dataset.src !== currentSrc) {
      currentSrc = btn.dataset.src;
      player.src = currentSrc;
      name.textContent = (btn.getAttribute("aria-label") || "").replace(/^Play /, "");
    }
    current = btn;
    if (bar.hidden) {
      bar.classList.add("arriving");
      bar.addEventListener("animationend", () => bar.classList.remove("arriving"), { once: true });
    }
    bar.hidden = false;
    player.play().catch(markAll);
  };
  window.beetsTogglePlayer = () => { if (current) window.beetsPlay(current); };
  document.getElementById("player-close").addEventListener("click", () => {
    player.pause();
    bar.hidden = true;
  });
  document.addEventListener("click", (e) => {
    const btn = e.target.closest("button.play");
    if (btn) { e.preventDefault(); window.beetsPlay(btn); }
  });
})();

// ------------------------------------------------------------- keyboard
const typing = (t, allowChoice) => t.closest && t.closest(
  allowChoice
    ? "textarea, select, dialog, [contenteditable], input:not([type=radio]):not([type=checkbox])"
    : "input, textarea, select, dialog, [contenteditable]",
);

// Review queue: n / N open the next and previous folder.
// Single-key shortcuts can be turned off (a screen reader or voice control may type them).
const keysOff = () => { try { return localStorage.getItem("beetbox-keys") === "off"; } catch { return false; } };
const showKeys = () => {
  const off = keysOff();
  for (const el of document.querySelectorAll("[data-keys-toggle]")) {
    el.textContent = off ? "Turn shortcuts on" : "Turn shortcuts off";
    el.setAttribute("aria-pressed", String(!off));
  }
  for (const el of document.querySelectorAll(".keys-list")) el.hidden = off;
};
document.addEventListener("click", (e) => {
  const t = e.target.closest && e.target.closest("[data-keys-toggle]");
  if (!t) return;
  try { localStorage.setItem("beetbox-keys", keysOff() ? "on" : "off"); } catch { /* stays as it was */ }
  showKeys();
});
document.addEventListener("DOMContentLoaded", showKeys);
document.addEventListener("htmx:load", showKeys);

document.addEventListener("keydown", (e) => {
  if (keysOff() || e.ctrlKey || e.metaKey || e.altKey || typing(e.target, true)) return;
  const next = document.getElementById("queue-next");
  const prev = document.getElementById("queue-prev");
  if (e.key === "n" && next) { e.preventDefault(); next.click(); }
  if (e.key === "N" && prev) { e.preventDefault(); prev.click(); }
});

// Inbox review page: j/k move between candidates, x/Enter choose, o files, p play, i import.
document.addEventListener("keydown", (e) => {
  const form = document.getElementById("import-form");
  if (!form || keysOff() || e.ctrlKey || e.metaKey || e.altKey) return;
  const t = e.target;
  // A candidate's radio has focus after j/k: the shortcuts keep working from there.
  const onCand = t.matches && t.matches("tr.cand input[type=radio]");
  if (!onCand && typing(t, false)) return;
  const rows = [...form.querySelectorAll("tr.cand")];
  const idx = form.reviewIdx ?? -1;
  const focus = (i) => {
    if (!rows.length) return;
    form.reviewIdx = Math.max(0, Math.min(rows.length - 1, i));
    rows.forEach((r, n) => r.classList.toggle("kfocus", n === form.reviewIdx));
    rows[form.reviewIdx].querySelector('input[type="radio"]').focus({ preventScroll: true });
    rows[form.reviewIdx].scrollIntoView({ block: "nearest", behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth" });
  };
  const cur = rows[idx];
  const task = cur ? cur.closest("section.task") : form.querySelector("section.task");
  switch (e.key) {
    case "j": focus(idx + 1); break;
    case "k": focus(idx < 0 ? 0 : idx - 1); break;
    case "o": {
      const files = task && task.querySelector("details.current");
      if (files) files.open = !files.open;
      break;
    }
    case "x":
    case "Enter": {
      if (!cur || (e.key === "Enter" && t !== document.body && !onCand)) return;
      const r = cur.querySelector('input[type="radio"]');
      r.checked = true;
      r.dispatchEvent(new Event("change", { bubbles: true }));
      break;
    }
    case "p": {
      const btn = task && (task.querySelector(".diff:not([hidden]) button.play")
        || task.querySelector("details.current button.play"));
      if (btn) window.beetsPlay(btn); else if (window.beetsTogglePlayer) window.beetsTogglePlayer();
      break;
    }
    case "i": form.requestSubmit(document.getElementById("import-next") || undefined); break;
    default: return;
  }
  e.preventDefault();
});

// ------------------------------------------------------------- menus
// A details menu closes on Escape (focus back on its button) and on a click elsewhere.
document.addEventListener("keydown", (e) => {
  if (e.key !== "Escape") return;
  for (const m of document.querySelectorAll("details.menu[open]")) {
    m.open = false;
    m.querySelector("summary").focus();
  }
});
document.addEventListener("click", (e) => {
  for (const m of document.querySelectorAll("details.menu[open]")) {
    if (!m.contains(e.target)) m.open = false;
  }
});

// A row menu ([popover].menu-content) opens in the top layer, under its button,
// right-aligned to it and flipped above when there is no room below.
document.addEventListener("toggle", (e) => {
  const pop = e.target;
  if (!pop.matches || !pop.matches(".menu-content[popover]") || e.newState !== "open") return;
  const btn = document.querySelector(`[popovertarget="${CSS.escape(pop.id)}"]`);
  if (!btn) return;
  const r = btn.getBoundingClientRect();
  const w = pop.offsetWidth, h = pop.offsetHeight, gap = 4;
  const left = Math.max(8, Math.min(r.right - w, window.innerWidth - w - 8));
  const below = r.bottom + gap + h <= window.innerHeight - 8;
  pop.style.left = `${left}px`;
  pop.style.top = `${below ? r.bottom + gap : Math.max(8, r.top - gap - h)}px`;
  // It grows out of its button.
  pop.style.transformOrigin = `${r.left + r.width / 2 - left}px ${below ? 0 : h}px`;
}, true);
// It belongs to a spot on the page: scrolling closes it rather than leaving it adrift.
document.addEventListener("scroll", () => {
  for (const p of document.querySelectorAll(".menu-content[popover]:popover-open")) p.hidePopover();
}, { passive: true, capture: true });

// ------------------------------------------------------------- tooltips
// An icon-only button shows its title in a small pop-up: after a moment under the mouse,
// at once on keyboard focus. Its aria-label already names it, so the pop-up is visual only.
(() => {
  const SEL = '.btn[data-size^="icon"]:is([title], [data-tip])';
  const tip = document.createElement("div");
  if (!tip.showPopover) return; // the browser's own title still works
  tip.className = "tip";
  tip.popover = "manual";
  tip.setAttribute("aria-hidden", "true");
  let btn = null, timer = 0;
  const hide = () => {
    clearTimeout(timer);
    if (tip.isConnected && tip.matches(":popover-open")) tip.hidePopover();
  };
  const show = () => {
    if (!btn || !btn.isConnected) return;
    if (!tip.isConnected) document.body.append(tip); // a page change took it away
    tip.textContent = btn.dataset.tip;
    tip.showPopover();
    const r = btn.getBoundingClientRect();
    const w = tip.offsetWidth, h = tip.offsetHeight, gap = 6;
    const above = r.top - gap - h >= 8;
    tip.style.left = `${Math.max(8, Math.min(r.left + r.width / 2 - w / 2, window.innerWidth - w - 8))}px`;
    tip.style.top = `${above ? r.top - gap - h : r.bottom + gap}px`;
    tip.style.transformOrigin = above ? "bottom" : "top";
  };
  const enter = (b, wait) => {
    if (b === btn) return;
    hide();
    btn = b;
    // The browser's own tooltip would come up as well.
    if (b.title) { b.dataset.tip = b.title; b.removeAttribute("title"); }
    timer = setTimeout(show, wait);
  };
  const leave = () => { hide(); btn = null; };
  document.addEventListener("pointerover", (e) => {
    if (e.pointerType === "touch") return;
    const b = e.target.closest(SEL);
    if (b) enter(b, 400); else if (btn) leave();
  });
  document.documentElement.addEventListener("pointerleave", leave);
  document.addEventListener("focusin", (e) => {
    if (e.target.matches(SEL) && e.target.matches(":focus-visible")) enter(e.target, 0);
  });
  document.addEventListener("focusout", leave);
  document.addEventListener("pointerdown", hide, true);
  document.addEventListener("click", hide, true);
  document.addEventListener("keydown", (e) => { if (e.key === "Escape") hide(); });
  document.addEventListener("scroll", hide, { passive: true, capture: true });
  document.addEventListener("htmx:afterSwap", () => { if (btn && !btn.isConnected) leave(); });
})();

// -------------------------------------------------------- auto-applied filters
// Forms with data-autosubmit apply as soon as a checkbox or select changes.
document.addEventListener("change", (e) => {
  const form = e.target.form;
  if (form && form.hasAttribute("data-autosubmit") && e.target.matches("select, input[type=checkbox], input[type=radio]")) {
    form.requestSubmit();
  }
});

// ------------------------------------------------------------ ordered lists
// Up and down buttons in a data-order list: the order of its boxes is what is sent.
document.addEventListener("click", (e) => {
  const b = e.target.closest && e.target.closest("[data-order-move]");
  if (!b) return;
  const li = b.closest("li");
  const up = b.dataset.orderMove === "-1";
  const other = up ? li.previousElementSibling : li.nextElementSibling;
  if (!other) return;
  if (up) other.before(li); else other.after(li);
  // At an end its button is gone: the other one takes the focus.
  (getComputedStyle(b).visibility === "hidden" ? li.querySelector(`[data-order-move="${up ? 1 : -1}"]`) : b).focus();
});

// ------------------------------------------------- Soulseek: choose files
// The folder page's file list: a tick-all box, and a count and size on the button.
document.addEventListener("change", (e) => {
  const form = e.target.closest("#pick-form");
  if (!form) return;
  const boxes = [...form.querySelectorAll('input[name="file"]')];
  if (e.target.id === "pick-all") boxes.forEach((b) => { b.checked = e.target.checked; });
  const on = boxes.filter((b) => b.checked);
  const all = form.querySelector("#pick-all");
  all.checked = on.length === boxes.length;
  all.indeterminate = on.length > 0 && on.length < boxes.length;
  let bytes = on.reduce((n, b) => n + Number(b.dataset.bytes || 0), 0);
  const units = ["B", "KB", "MB", "GB", "TB"];
  let u = 0;
  while (bytes >= 1024 && u < units.length - 1) { bytes /= 1024; u++; }
  const size = u ? `${bytes.toFixed(1)} ${units[u]}` : `${bytes} B`;
  form.querySelector("#pick-count").textContent = `${on.length} of ${boxes.length} files · ${size}`;
  const button = form.querySelector("#pick-submit");
  button.textContent = on.length ? `Download ${on.length} file${on.length === 1 ? "" : "s"}` : "Download";
  button.disabled = on.length === 0;
});

// --------------------------------------------------- pick releases to get
// A form with data-pick takes the tick boxes that name it (form="its id"), wherever they
// sit in the page; a box with data-pick-all="its id" ticks them all, and the form's
// [data-pick-count] button counts the ticks.
document.addEventListener("change", (e) => {
  const t = e.target;
  // getAttribute, not form.id: a control named "id" in the form shadows that property.
  const id = t.dataset.pickAll || (t.form && t.form.hasAttribute("data-pick") ? t.form.getAttribute("id") : "");
  if (!id) return;
  const form = document.getElementById(id);
  if (!form) return;
  const boxes = [...document.querySelectorAll(`input[type=checkbox][form="${id}"]`)];
  if (t.dataset.pickAll) boxes.forEach((b) => { b.checked = t.checked; });
  const n = boxes.filter((b) => b.checked).length;
  const all = document.querySelector(`[data-pick-all="${id}"]`);
  if (all) { all.checked = n > 0 && n === boxes.length; all.indeterminate = n > 0 && n < boxes.length; }
  const button = form.querySelector("[data-pick-count]");
  if (button) {
    button.disabled = n === 0;
    // data-pick-label says it with the count ("Get better copies of {n}").
    if (!button.dataset.idle) button.dataset.idle = button.textContent;
    const label = button.dataset.pickLabel || "Get {n} selected";
    button.textContent = n ? label.replace("{n}", n) : button.dataset.idle;
  }
});

// ----------------------------------------------- polled lists keep open rows
// A refreshed region marked data-keep-open re-opens the details that were open before the
// swap, and gives focus back to the row it was in (its summary) so the keyboard keeps its place.
document.addEventListener("htmx:beforeSwap", (e) => {
  const el = e.detail.target;
  if (!el.hasAttribute || !el.hasAttribute("data-keep-open")) return;
  el.dataset.openIds = [...el.querySelectorAll("details[open][id]")].map((d) => d.id).join(" ");
  const active = document.activeElement;
  const row = active && el.contains(active) ? active.closest("details[id]") : null;
  el.dataset.focusId = row ? row.id : "";
});
document.addEventListener("htmx:afterSwap", (e) => {
  const el = e.detail.target;
  if (!el.dataset || !el.dataset.openIds && !el.dataset.focusId) return;
  for (const id of (el.dataset.openIds || "").split(" ")) {
    const d = id && document.getElementById(id);
    if (d) d.open = true;
  }
  const focus = el.dataset.focusId && document.getElementById(el.dataset.focusId);
  if (focus) focus.querySelector("summary").focus({ preventScroll: true });
  el.dataset.openIds = el.dataset.focusId = "";
});

// A row that removes itself (hx-swap="delete") hands focus to the next row, or the one before.
const FOCUSABLE = "a[href], button:not([disabled]), summary, input:not([type=hidden]), select";
document.addEventListener("htmx:beforeSwap", (e) => {
  const target = e.detail.target;
  const active = document.activeElement;
  if (!target || !active || !target.contains(active)) return;
  const swap = e.detail.requestConfig && e.detail.requestConfig.elt && e.detail.requestConfig.elt.getAttribute("hx-swap");
  if (swap !== "delete") return;
  const next = target.nextElementSibling || target.previousElementSibling;
  const into = next && (next.matches(FOCUSABLE) ? next : next.querySelector(FOCUSABLE));
  if (into) setTimeout(() => into.focus({ preventScroll: true }), 0);
});

// A refreshed list may carry a one-line summary for screen readers ([data-announce]);
// it is read out when it changes.
document.addEventListener("htmx:afterSwap", (e) => {
  const note = e.detail.target.querySelector && e.detail.target.querySelector("[data-announce]");
  const region = document.getElementById("live-status");
  if (!note || !region) return;
  const text = note.dataset.announce;
  if (region.dataset.last !== undefined && region.dataset.last !== text) region.textContent = text;
  region.dataset.last = text;
});

// ---------------------------------------------------------------- images
// Pictures on their way carry data-img="loading" (a pulsing box, app.css), then fade in;
// one that fails is swapped for the placeholder. load and error don't bubble, so they are
// caught on the way down, which covers pictures htmx swaps in as well.
const imgSince = new WeakMap();
const imgFailed = (img) => {
  if (img.dataset.img === "failed") return; // the placeholder itself failed
  img.dataset.img = "failed";
  img.src = `/static/${/\/artist/.test(img.getAttribute("src") || "") ? "noartist" : "nocover"}.svg`;
};
const initImages = (root) => {
  for (const img of within(root, "img[src]")) {
    if (img.dataset.img) continue;
    if (!img.complete) { img.dataset.img = "loading"; imgSince.set(img, performance.now()); }
    else if (!img.naturalWidth) imgFailed(img); // failed before this script ran
  }
};
document.addEventListener("load", (e) => {
  const img = e.target;
  if (img.tagName !== "IMG" || img.dataset.img !== "loading") return;
  // One that came at once (cached) just shows: lists that refresh must not blink.
  img.dataset.img = performance.now() - (imgSince.get(img) || 0) > 100 ? "loaded" : "ready";
}, true);
// Faded in once: a tile hidden and shown again by a filter must not fade again.
document.addEventListener("animationend", (e) => { if (e.animationName === "img-in") e.target.dataset.img = "ready"; });
document.addEventListener("error", (e) => { if (e.target.tagName === "IMG") imgFailed(e.target); }, true);

// ------------------------------------------------------- tabs that overflow
// A tab row too wide for the screen scrolls; a fade marks the side with more tabs,
// and the current tab is kept in view.
const tabOverflow = (list) => {
  const max = list.scrollWidth - list.clientWidth;
  const x = list.scrollLeft;
  list.dataset.overflow = max <= 1 ? "" : x < 2 ? "end" : x >= max - 2 ? "start" : "both";
};
window.addEventListener("resize", () => document.querySelectorAll(".tab-list").forEach(tabOverflow));

// ------------------------------------------------------- endless animations
// Spinners and moving bars all run on the page's clock, so one that a refresh replaces
// carries on from where the old one was instead of starting over.
const ENDLESS = ["spinner-rotate", "progress-indeterminate"];
const keepTime = (root) => {
  if (!root.getAnimations) return;
  for (const a of root.getAnimations({ subtree: true })) if (ENDLESS.includes(a.animationName)) a.startTime = 0;
};

// ----------------------------------------------------------- per-page setup
const initReview = (form) => {
  const decided = document.getElementById("decided");
  const summarise = () => {
    let apply = 0, asis = 0, skip = 0, dupOpen = 0;
    for (const task of form.querySelectorAll("section.task")) {
      const ti = task.dataset.task;
      const choice = form.querySelector(`input[name="choice-${ti}"]:checked`);
      const v = choice ? choice.value : "skip";
      if (v.startsWith("c:")) apply++; else if (v === "asis") asis++; else skip++;
      const dups = form.querySelectorAll(`input[name="dup-${ti}"]`);
      if (dups.length && v !== "skip" && !form.querySelector(`input[name="dup-${ti}"]:checked`)) dupOpen++;
    }
    const parts = [`${apply + asis} of ${decided.dataset.tasks} to import`];
    if (asis) parts.push(`${asis} as-is`);
    if (skip) parts.push(`${skip} skipped`);
    if (dupOpen) parts.push(`${dupOpen} duplicate${dupOpen > 1 ? "s" : ""} to resolve`);
    decided.textContent = parts.join(" · ");
  };
  // The chosen candidate's row is selected and its track changes are shown.
  const showChoice = (task) => {
    for (const row of task.querySelectorAll("tr.cand")) {
      const on = row.querySelector('input[type="radio"]').checked;
      if (on) row.setAttribute("aria-selected", "true"); else row.removeAttribute("aria-selected");
      const diff = document.getElementById(row.dataset.diff);
      if (diff) diff.hidden = !on;
    }
  };
  form.addEventListener("change", (e) => {
    const task = e.target.closest("section.task");
    if (task && e.target.name && e.target.name.startsWith("choice-")) showChoice(task);
    summarise();
  });
  // Clicking anywhere on a candidate row chooses it.
  form.addEventListener("click", (e) => {
    const row = e.target.closest("tr.cand");
    if (!row || e.target.closest("a, button, input, label")) return;
    const radio = row.querySelector('input[type="radio"]');
    if (!radio.checked) { radio.checked = true; radio.dispatchEvent(new Event("change", { bubbles: true })); }
  });
  summarise();
};

const initArtists = (grid) => {
  const input = document.getElementById("artist-filter");
  const letters = document.getElementById("artist-letters");
  const none = document.getElementById("artist-none");
  const cards = [...grid.querySelectorAll(".tile")];
  // The filter and the letter are kept in the address (?q=…#letter), so they are still
  // there after opening an artist and coming back, by the Back button or the page's link.
  let letter = decodeURIComponent(location.hash.slice(1));
  input.value = new URLSearchParams(location.search).get("q") || "";
  const remember = () => {
    const q = input.value.trim();
    const url = location.pathname + (q ? `?q=${encodeURIComponent(q)}` : "") + (letter ? `#${encodeURIComponent(letter)}` : "");
    history.replaceState(history.state, "", url);
    try { sessionStorage.setItem("beetbox-artists", url); } catch { /* the address still has it */ }
  };

  const apply = () => {
    const q = input.value.trim().toLowerCase();
    let shown = 0;
    for (const c of cards) {
      const ok = (!q || c.dataset.name.includes(q)) && (!letter || c.dataset.letter === letter);
      c.hidden = !ok;
      shown += ok;
    }
    none.hidden = shown > 0;
    for (const a of letters.querySelectorAll("a")) {
      const on = a.dataset.letter === letter;
      a.classList.toggle("on", on);
      if (on) a.setAttribute("aria-current", "true"); else a.removeAttribute("aria-current");
    }
  };
  input.addEventListener("input", () => { remember(); apply(); });
  letters.addEventListener("click", (e) => {
    const a = e.target.closest("a[data-letter]");
    if (!a) return;
    e.preventDefault();
    letter = a.dataset.letter;
    remember();
    apply();
  });
  remember();
  apply();

  // Rename one ticked artist, or merge several into one name (typed or picked).
  const bar = document.getElementById("merge-bar");
  const target = document.getElementById("merge-target");
  const names = document.getElementById("merge-names");
  const count = document.getElementById("merge-count");
  const verb = document.getElementById("merge-verb");
  const button = document.getElementById("merge-button");
  const form = document.getElementById("merge-form");
  const confirmText = () => {
    const picked = [...grid.querySelectorAll('input[name="name"]:checked')].map((p) => p.value);
    const name = target.value.trim() || "the new name";
    const one = picked.length === 1;
    form.dataset.confirm = (one ? `Rename ${picked[0]} to ${name}?` : `Merge ${picked.length} artists into ${name}?`)
      + " Tags are rewritten and files move to that artist's folder. You can undo it from the job page.";
    form.dataset.confirmButton = one ? "Rename artist" : `Merge ${picked.length} artists`;
  };
  const update = () => {
    const picked = [...grid.querySelectorAll('input[name="name"]:checked')].map((p) => p.value);
    bar.hidden = picked.length < 1;
    const one = picked.length === 1;
    count.textContent = one ? `Rename ${picked[0]}` : `Merge ${picked.length} artists`;
    verb.textContent = one ? "to" : "into";
    button.textContent = one ? "Rename" : "Merge";
    target.placeholder = one ? "New name" : "Pick or type a name";
    names.replaceChildren(...picked.map((n) => new Option(n)));
    if (!one && !target.value && picked.length) target.value = picked[0];
    if (one && target.value === picked[0]) target.value = "";
    for (const c of cards) c.classList.toggle("picked", !!c.querySelector("input:checked"));
    confirmText();
  };
  target.addEventListener("input", confirmText);
  grid.addEventListener("change", update);
  update();
};

// A dialog the server sends (data-open) opens as it arrives, and goes once closed.
const openDialog = (dialog) => {
  dialog.addEventListener("click", (e) => { if (e.target.closest("[data-close]")) dialog.close(); });
  dialog.addEventListener("close", () => setTimeout(() => dialog.remove(), 250)); // after its fade
  dialog.showModal();
};

const init = (root) => {
  within(root, "dialog[data-open]:not([open])").forEach(openDialog);
  // Fields marked data-autofocus take focus only with a mouse or trackpad: on a phone
  // it would pop the keyboard up over the page.
  const field = within(root, "[data-autofocus]")[0];
  if (field && window.matchMedia("(pointer: fine)").matches) field.focus({ preventScroll: true });

  initImages(root);
  keepTime(root);
  for (const form of within(root, "#import-form")) initReview(form);
  for (const grid of within(root, "#artist-grid")) initArtists(grid);
  // An artist's Back link returns to the list as it was left: its filter and letter.
  for (const a of within(root, 'a.back[href="/library/artists"]')) {
    try {
      const url = sessionStorage.getItem("beetbox-artists") || "";
      if (!url.startsWith("/library/artists") || url === a.getAttribute("href")) continue;
      a.setAttribute("href", url);
      // htmx read the link's address when the page came in: have it read the new one.
      if (window.htmx) htmx.process(a);
    } catch { /* the plain list */ }
  }
  for (const list of within(root, ".tab-list")) {
    const current = list.querySelector('[aria-current="page"]');
    if (current) list.scrollLeft = current.offsetLeft + current.offsetWidth - list.clientWidth + 24;
    list.addEventListener("scroll", () => tabOverflow(list), { passive: true });
    tabOverflow(list);
  }
};

if (window.htmx) htmx.onLoad(init);
else document.addEventListener("DOMContentLoaded", () => init(document.body));

// ---------------------------------------------------------------- navigation
if (window.htmx) {
  // Back and forward fetch the page again instead of restoring a stale copy.
  htmx.config.historyCacheSize = 0;

  document.addEventListener("htmx:beforeSwap", (e) => {
    const d = e.detail;
    if (!d.boosted) return;
    // A page change cross-fades (View Transitions) and starts at the top, or at the part
    // of the page the link names.
    // The screen holds still until the swap has settled, so it settles at once.
    const part = d.pathInfo && d.pathInfo.anchor;
    d.swapOverride = `innerHTML transition:true settle:0ms${part ? "" : " show:window:top"}`;
    // An error page still replaces the page; anything that is not a page says what failed.
    if (d.isError) {
      const html = (d.xhr.getResponseHeader("content-type") || "").includes("text/html");
      if (html) {
        d.shouldSwap = true;
        d.isError = false;
      } else {
        let text = d.xhr.responseText;
        try { text = JSON.parse(text).detail || text; } catch (_) { /* plain text */ }
        window.beetsToast({ title: `Couldn't open that (${d.xhr.status})`, text: String(text).slice(0, 200), kind: "destructive" });
      }
    }
  });
  // What a link names may be in the closed part of a long list: open it before scrolling there.
  document.addEventListener("htmx:afterSwap", (e) => {
    const { boosted, pathInfo } = e.detail;
    const el = boosted && pathInfo && pathInfo.anchor && document.getElementById(pathInfo.anchor);
    for (let d = el && el.closest("details"); d; d = d.parentElement.closest("details")) d.open = true;
  });
  // After a page change, focus moves to the new content for keyboard and screen reader users.
  document.addEventListener("htmx:afterSettle", (e) => {
    if (!e.detail.boosted) return;
    const main = document.getElementById("main");
    if (main && (!document.activeElement || document.activeElement === document.body)) main.focus({ preventScroll: true });
  });
  document.addEventListener("htmx:sendError", () => {
    window.beetsToast({ title: "Can't reach beetbox", text: "Check the connection and try again.", kind: "destructive" });
  });

  // Something you started (a page, a button) that takes a moment shows a bar along the
  // top, and the button you pressed spins. Polling and parts that load themselves say
  // so in place instead. Quick answers show nothing: the bar waits 150 ms.
  // A page change replaces the body, bar and all: it is made again when missing.
  const bar = () => {
    let el = document.querySelector(".page-progress");
    if (!el) {
      el = document.createElement("div");
      el.className = "page-progress";
      el.setAttribute("aria-hidden", "true");
      document.body.prepend(el);
    }
    return el;
  };
  let waiting = 0;
  let timer = 0;
  const started = (d) => {
    const type = d.requestConfig && d.requestConfig.triggeringEvent && d.requestConfig.triggeringEvent.type;
    return d.boosted || type === "click" || type === "submit" || type === "change";
  };
  document.addEventListener("htmx:beforeSend", (e) => {
    const d = e.detail;
    if (!started(d)) return;
    const ev = d.requestConfig.triggeringEvent;
    const button = ev && ev.type === "submit" ? ev.submitter : ev && ev.type === "click" ? ev.target.closest(".btn") : null;
    if (button) button.setAttribute("aria-busy", "true");
    const main = document.getElementById("main");
    if (++waiting === 1) {
      timer = setTimeout(() => bar().classList.add("active"), 150);
      if (main && d.boosted) main.setAttribute("aria-busy", "true");
    }
    // Ends however the request ends: answered, failed, timed out or aborted.
    d.xhr.addEventListener("loadend", () => {
      if (button) button.removeAttribute("aria-busy");
      if (--waiting > 0) return;
      clearTimeout(timer);
      bar().classList.remove("active");
      if (main) main.removeAttribute("aria-busy");
    }, { once: true });
  });
}

// ------------------------------------------------------------- live updates
// One event stream tells the page when jobs, the inbox or downloads change; parts
// marked data-refresh="<topic>" then reload themselves. Their slow timers stay as a
// fallback for when the stream is down.
(() => {
  if (!window.EventSource || !window.htmx || !document.getElementById("main")) return;
  const stream = new EventSource("/events");
  for (const topic of ["jobs", "inbox", "downloads", "wanted"]) {
    stream.addEventListener(topic, () => {
      if (document.hidden) { pending.add(topic); return; }
      refresh(topic);
    });
  }
  const pending = new Set();
  const refresh = (topic) => {
    for (const el of document.querySelectorAll(`[data-refresh~="${topic}"]`)) htmx.trigger(el, "refresh");
  };
  // A hidden tab catches up when it is shown again.
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) return;
    pending.forEach(refresh);
    pending.clear();
  });
})();

// ------------------------------------------------- work on this page finished
// A poll that finds its job done answers with a "page-stale" event. The page is fetched
// again and only its content is swapped, so you stay where you were: same scroll position,
// same open rows, same half-filled fields, same focus.
(() => {
  if (!window.htmx) return;
  let busy = false;
  let typed = 0;
  document.addEventListener("input", () => { typed = Date.now(); }, true);

  // Elements by key; a key that occurs twice says nothing and is left out.
  const index = (els, key) => {
    const map = new Map();
    for (const el of els) {
      const k = key(el);
      if (k) map.set(k, map.has(k) ? null : el);
    }
    for (const [k, el] of map) if (!el) map.delete(k);
    return map;
  };
  const SPOT = "[id], a[href]";
  // getAttribute, not el.id: a control named "id" in a form shadows that property.
  const spotKey = (el) => (el.getAttribute("id") ? `#${el.getAttribute("id")}` : el.getAttribute("href"));
  // A row without an id goes by its parent and its label, without the counts in it.
  const rowKey = (d) => {
    if (d.id) return `#${d.id}`;
    const up = d.parentElement.closest("details");
    const label = d.querySelector("summary");
    return `${up ? rowKey(up) : ""}/${label ? label.textContent.replace(/[\d\s]+/g, " ").trim() : ""}`;
  };
  // Not the import form: after a new lookup the same choice can mean another release.
  const FIELD = "input:not([type=hidden], [type=file], [type=password]), select, textarea";
  const fieldKey = (el) => {
    const form = el.form;
    if (!el.name || (form && (form.matches("#import-form, [data-autosubmit]")))) return "";
    const where = form ? form.getAttribute("id") || form.getAttribute("action") || "" : "";
    return [where, el.name, /^(checkbox|radio)$/.test(el.type) ? el.value : ""].join("|");
  };
  const changed = (el) => (el.tagName === "SELECT"
    ? [...el.options].some((o) => o.selected !== o.defaultSelected)
    : /^(checkbox|radio)$/.test(el.type) ? el.checked !== el.defaultChecked : el.value !== el.defaultValue);
  const sticky = (el, main) => {
    for (let n = el; n && n !== main; n = n.parentElement) {
      if (/sticky|fixed/.test(getComputedStyle(n).position)) return true;
    }
    return false;
  };

  const remember = (main) => {
    const rows = [...index(main.querySelectorAll("details:not(.menu)"), rowKey)].map(([k, d]) => [k, d.open]);
    const fields = [...index(main.querySelectorAll(FIELD), fieldKey)].filter(([, el]) => changed(el));
    // What is on screen now, and where: it should be there afterwards too.
    const spots = [];
    if (window.scrollY > 0) {
      for (const [k, el] of index(main.querySelectorAll(SPOT), spotKey)) {
        const r = el.getBoundingClientRect();
        if (r.height && r.top >= 0 && r.top < window.innerHeight && !sticky(el, main)) spots.push([k, r.top]);
      }
    }
    const active = document.activeElement;
    let focus = null;
    if (active && active !== main && main.contains(active)) {
      const row = active.matches("summary") && active.parentElement;
      focus = { row: row && rowKey(row), field: active.matches(FIELD) && fieldKey(active), spot: spotKey(active) };
      try { focus.caret = [active.selectionStart, active.selectionEnd]; } catch { /* has none */ }
    }
    return { rows, fields, spots, focus, y: window.scrollY };
  };

  const restore = (main, was) => {
    const rows = index(main.querySelectorAll("details:not(.menu)"), rowKey);
    for (const [k, open] of was.rows) if (rows.has(k)) rows.get(k).open = open;
    const fields = index(main.querySelectorAll(FIELD), fieldKey);
    for (const [k, old] of was.fields) {
      const el = fields.get(k);
      if (!el || el.type !== old.type) continue;
      if (/^(checkbox|radio)$/.test(el.type)) el.checked = old.checked; else el.value = old.value;
    }
    const spots = index(main.querySelectorAll(SPOT), spotKey);
    const f = was.focus;
    if (f) {
      const row = f.row && rows.get(f.row);
      const el = row ? row.querySelector("summary") : (f.field && fields.get(f.field)) || (f.spot && spots.get(f.spot));
      (el || main).focus({ preventScroll: true });
      if (el && f.caret && f.caret[0] !== null && el.setSelectionRange) {
        try { el.setSelectionRange(...f.caret); } catch { /* has none */ }
      }
    }
    if (!was.y) return;
    // How far each of them moved. The middle one counts: a single row may have been re-sorted.
    const moved = was.spots.filter(([k]) => spots.has(k))
      .map(([k, top]) => [spots.get(k).getBoundingClientRect(), top])
      .filter(([r]) => r.height)
      .map(([r, top]) => r.top - top)
      .sort((a, b) => a - b);
    const top = moved.length ? window.scrollY + moved[moved.length >> 1] : was.y;
    window.scrollTo({ top, behavior: "instant" });
  };

  // Not under an open menu or dialog, nor in the middle of a word.
  const engaged = () => Date.now() - typed < 1500
    || !!document.querySelector("dialog:modal, .menu-content:popover-open, details.menu[open]");

  const update = async () => {
    const main = document.getElementById("main");
    const url = location.pathname + location.search;
    const here = () => main && main.isConnected && location.pathname + location.search === url;
    const calm = async () => {
      while (here() && engaged()) await new Promise((done) => { setTimeout(done, 500); });
    };
    await calm();
    if (!here()) return;
    const r = await fetch(url, { cache: "no-store" });
    const html = await r.text();
    await calm();
    if (!here()) return; // you moved on meanwhile
    const page = new DOMParser().parseFromString(html, "text/html");
    const fresh = page.getElementById("main");
    // Signed out, or the page is gone: let the browser show what there is.
    if (!r.ok || r.redirected || !fresh) { location.reload(); return; }
    const was = remember(main);
    htmx.swap(main, fresh.outerHTML, { swapStyle: "outerHTML", swapDelay: 0, settleDelay: 0 }, { eventInfo: { target: main } });
    document.title = page.title;
    restore(document.getElementById("main"), was);
  };
  document.addEventListener("page-stale", () => {
    if (busy) return;
    busy = true;
    // When beetbox can't be reached the poll is still there, and asks again.
    update().catch(() => {}).finally(() => { busy = false; });
  });
})();

// --------------------------------------------------------------- install
// The service worker makes beetbox installable as an app and shows notifications; it
// caches nothing.
if ("serviceWorker" in navigator && document.getElementById("main")) {
  navigator.serviceWorker.register("/sw.js").catch(() => {});
}

// --------------------------------------------------------- notifications
// Settings › Where notifications go: this browser's own switch. A browser gives its
// address for messages (a subscription) only after you allow it.
(() => {
  const bytes = (text) => {
    const raw = atob(text.replace(/-/g, "+").replace(/_/g, "/"));
    return Uint8Array.from(raw, (c) => c.charCodeAt(0));
  };
  const post = async (url, data) => {
    const r = await fetch(url, {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(data),
    });
    if (!r.ok || r.redirected) throw new Error("beetbox didn't take it. Reload the page and try again.");
  };
  const current = async () => (await navigator.serviceWorker.ready).pushManager.getSubscription();

  const setup = async () => {
    const box = document.querySelector("[data-push]");
    if (!box || box.dataset.pushReady) return;
    box.dataset.pushReady = "1";
    const say = (text) => { box.querySelector("[data-push-text]").textContent = text; };
    const on = box.querySelector("[data-push-on]");
    if (!("PushManager" in window) || !("serviceWorker" in navigator)) {
      say(window.isSecureContext
        ? "This browser can't show them. On an iPhone or iPad, add beetbox to the Home Screen first and open it from there."
        : "Browsers only allow them on a page opened over https.");
      return;
    }
    if (Notification.permission === "denied") {
      say("This browser blocks them for beetbox. Allow notifications in its settings for this site, then reload.");
      return;
    }
    const sub = await current();
    const known = [...document.querySelectorAll("[data-push-endpoint]")].find((r) => r.dataset.pushEndpoint === sub?.endpoint);
    if (known) {
      known.querySelector("[data-push-here]").hidden = false;
      say("They are on in this browser.");
      return;
    }
    say("");
    on.hidden = false;
    on.addEventListener("click", async () => {
      on.disabled = true;
      try {
        if (await Notification.requestPermission() !== "granted") throw new Error("The browser didn't allow it.");
        // One made with another key (a restored or new server) can't be used any more.
        await (await current())?.unsubscribe();
        const reg = await navigator.serviceWorker.ready;
        const made = await reg.pushManager.subscribe({
          userVisibleOnly: true, applicationServerKey: bytes(box.dataset.push),
        });
        await post("/settings/push", made.toJSON());
        location.reload();
      } catch (e) {
        say(e.message || "That didn't work.");
        on.disabled = false;
      }
    });
  };
  setup();
  document.addEventListener("htmx:afterSettle", setup);
})();

// ------------------------------------------------------------ starting over
// After "Go back to a backup": once beetbox went away and answers again, move on.
(() => {
  const el = document.querySelector("[data-restarting]");
  if (!el) return;
  const started = Date.now();
  let away = false;
  const look = async () => {
    let up = false;
    try { up = (await fetch("/healthz", { cache: "no-store" })).ok; } catch { /* not yet */ }
    away ||= !up;
    // It can be back before it was ever seen gone.
    if (up && (away || Date.now() - started > 15000)) location.href = el.dataset.restarting;
    else setTimeout(look, 700);
  };
  setTimeout(look, 700);
})();
