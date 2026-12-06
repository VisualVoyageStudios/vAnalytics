// "i" info tooltips. Uses event delegation + a MutationObserver so tooltips inside content
// that JavaScript renders AFTER page load (tables, cards) work too — the old version only
// bound to the .info-tip elements that existed at load, so the dynamic ones did nothing on touch/keyboard.
(function () {
    const SEL = ".info-tip";

    const prep = el => { if (!el.hasAttribute("tabindex")) el.setAttribute("tabindex", "0"); };
    const flip = el => el.classList.toggle("tip-below", el.getBoundingClientRect().top < 80);
    const clearActive = () => document.querySelectorAll(".info-tip.tip-active").forEach(t => t.classList.remove("tip-active"));

    function init() {
        document.querySelectorAll(SEL).forEach(prep);

        new MutationObserver(muts => {
            for (const m of muts) m.addedNodes.forEach(n => {
                if (n.nodeType !== 1) return;
                if (n.matches && n.matches(SEL)) prep(n);
                if (n.querySelectorAll) n.querySelectorAll(SEL).forEach(prep);
            });
        }).observe(document.body, { childList: true, subtree: true });

        // hover / keyboard focus: flip below the icon if it's near the top of the screen
        document.addEventListener("mouseover", e => { const t = e.target.closest && e.target.closest(SEL); if (t) flip(t); });
        document.addEventListener("focusin",   e => { const t = e.target.closest && e.target.closest(SEL); if (t) flip(t); });

        // tap / click toggles (touch devices have no hover)
        document.addEventListener("click", e => {
            const t = e.target.closest && e.target.closest(SEL);
            const wasActive = t && t.classList.contains("tip-active");
            clearActive();
            if (t && !wasActive) { flip(t); t.classList.add("tip-active"); }
        });

        document.addEventListener("keydown", e => {
            if (e.key === "Escape") clearActive();
            if ((e.key === "Enter" || e.key === " ") && e.target.matches && e.target.matches(SEL)) {
                e.preventDefault();
                e.target.click();
            }
        });
    }

    if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init);
    else init();
})();
