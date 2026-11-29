import { state } from "./state.js";
import { messageInput, modelSelect, strengthToggle } from "./dom.js";
import { selectBay } from "./bays.js";
import { selectProvider } from "./providers.js";
import { toast } from "./toast.js";

/* ----------------------------------------------------------------
   Two buttons above the message box.

   Website building   opens the three-agent workspace (/workspace),
                      carrying whatever is typed in the box as the
                      request, so "a site for my bakery" + click is all
                      it takes.
   Coding genius      the strongest coding setup in one press: the Code
                      bay, the model the server recommends for code
                      right now (state.recommended.code - it knows the
                      plan and which models are up), and Deep mode, which
                      searches first and self-checks Python answers in
                      the sandbox. Press again to go back to Quick.
   Both drive the real controls - the bay, the channel, the model picker,
   the Quick/Deep switch - so what they set is what the page shows.
   ---------------------------------------------------------------- */

function isGenius() {
  return state.currentBay === "code" && state.currentStrength === "deep";
}

function setDeep(on) {
  if ((state.currentStrength === "deep") !== on) strengthToggle.click();
}

function draw(btn) {
  const on = isGenius();
  btn.classList.toggle("is-on", on);
  btn.setAttribute("aria-pressed", String(on));
  btn.title = on
    ? "Coding genius is on: the best coding model with Deep mode. Click to go back to Quick."
    : "The strongest coding setup: the best coding model, with Deep mode (searches first, checks its code).";
}

export function mountQuickActions() {
  const site = document.getElementById("quickWebsite");
  const genius = document.getElementById("quickGenius");
  if (!site || !genius) return;

  site.addEventListener("click", () => {
    const text = messageInput.value.trim();
    location.href = "/workspace" + (text ? "?q=" + encodeURIComponent(text) : "");
  });

  genius.addEventListener("click", () => {
    if (isGenius()) {
      setDeep(false);
      draw(genius);
      toast("Back to Quick mode.");
      return;
    }
    if (state.currentBay !== "code") selectBay("code");
    const route = state.recommended.code;
    if (route && route.provider !== state.activeProvider) selectProvider(route.provider);
    const picker = /** @type {HTMLSelectElement} */ (modelSelect);
    if (route && [...picker.options].some((o) => o.value === route.model && !o.disabled)) {
      picker.value = route.model;
      picker.dispatchEvent(new Event("change", { bubbles: true }));
    }
    setDeep(true);
    draw(genius);
    const name = picker.selectedOptions[0] ? picker.selectedOptions[0].textContent : "the best coding model";
    toast(`Coding genius on: ${name}, Deep mode.`);
    messageInput.focus();
  });

  // Keep the button honest when the bay or the switch is changed by hand.
  strengthToggle.addEventListener("click", () => setTimeout(() => draw(genius), 0));
  document.addEventListener("click", (e) => {
    if (e.target instanceof Element && e.target.closest("[data-bay]")) setTimeout(() => draw(genius), 0);
  });
  draw(genius);
}
