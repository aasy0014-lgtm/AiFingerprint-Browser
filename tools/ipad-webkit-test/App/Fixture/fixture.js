"use strict";

const byId = (id) => document.getElementById(id);
const viewportMeta = document.querySelector('meta[name="viewport"]');
const viewportFit = byId("viewport-fit");
const modeLabel = viewportFit.querySelector("code");
const safeAreaProbe = byId("safe-area-probe");
const scrollBox = byId("scroll-box");
const tapTarget = byId("tap-target");
const sides = ["top", "right", "bottom", "left"];
const insetReadouts = sides.map((side) => byId(`inset-${side}`));

let touches = 0;
let activations = 0;
let layoutUpdatePending = false;

function pixels(value) {
    return `${Math.round(value * 10) / 10} px`;
}

function dimensions(width, height) {
    return `${Math.round(width)} × ${Math.round(height)} px`;
}

function readLayout() {
    layoutUpdatePending = false;
    const root = document.documentElement;
    const visual = window.visualViewport;

    byId("layout-viewport").textContent = dimensions(root.clientWidth, root.clientHeight);
    byId("visual-viewport").textContent = visual ? dimensions(visual.width, visual.height) : "不可用";
    byId("horizontal-overflow").textContent = pixels(Math.max(0, root.scrollWidth - root.clientWidth));

    const computed = getComputedStyle(safeAreaProbe);
    for (const [index, side] of sides.entries()) {
        const padding = computed.getPropertyValue(`padding-${side}`);
        insetReadouts[index].textContent = pixels(parseFloat(padding));
    }
}

function scheduleLayoutRead() {
    if (layoutUpdatePending) return;
    layoutUpdatePending = true;
    window.requestAnimationFrame(readLayout);
}

viewportFit.addEventListener("click", () => {
    const cover = viewportFit.getAttribute("aria-pressed") !== "true";
    const mode = cover ? "cover" : "auto";
    viewportMeta.content = `width=device-width, initial-scale=1, viewport-fit=${mode}`;
    viewportFit.setAttribute("aria-pressed", String(cover));
    modeLabel.textContent = mode;
    scheduleLayoutRead();
});

tapTarget.addEventListener("touchstart", () => {
    byId("touch-count").textContent = String(++touches);
}, { passive: true });

tapTarget.addEventListener("click", () => {
    byId("click-count").textContent = String(++activations);
});

scrollBox.addEventListener("scroll", () => {
    byId("nested-offset").textContent = pixels(scrollBox.scrollTop);
}, { passive: true });

window.addEventListener("scroll", () => {
    byId("page-offset").textContent = pixels(window.scrollY);
}, { passive: true });

byId("back-to-top").addEventListener("click", () => {
    window.scrollTo(0, 0);
    viewportFit.focus({ preventScroll: true });
});

window.addEventListener("resize", scheduleLayoutRead);
window.visualViewport?.addEventListener("resize", scheduleLayoutRead);
scheduleLayoutRead();
