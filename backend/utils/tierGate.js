// Blurs a page and shows an upgrade prompt when the user's plan is too low.
// Pages opt in with <body data-min-tier="monthly|lifetime">.
// NOTE: this is a convenience for the UI — the real enforcement is the 403 the
// backend returns from require_tier().
(function () {
    const token = localStorage.token;
    if (!token) return; // page-level redirect already handles unauthenticated visitors

    const requiredTier = document.body.dataset.minTier; // "monthly" or "lifetime"
    if (!requiredTier) return; // page isn't gated

    const RANK = { free: 0, monthly: 1, lifetime: 2 };

    fetch(`${API_URL}/auth/me`, { headers: { Authorization: `Bearer ${token}` } })
        .then(r => (r.ok ? r.json() : null))
        .then(user => {
            if (!user) return; // not signed in / server problem — the page's own calls will show errors

            // /auth/me returns the *effective* tier (a lapsed monthly plan counts as free)
            const userRank = RANK[user.subscription_type || "free"] ?? 0;
            const needRank = RANK[requiredTier] ?? 0;
            if (userRank >= needRank) return; // access granted

            const main = document.querySelector(".main-content");
            if (!main) return;

            main.style.filter = "blur(6px)";
            main.style.pointerEvents = "none";
            main.style.userSelect = "none";
            main.setAttribute("inert", "");          // also blocks keyboard focus
            main.setAttribute("aria-hidden", "true");

            const tierName = requiredTier === "lifetime" ? "Lifetime" : "Monthly";
            const overlay = document.createElement("div");
            overlay.style.cssText = `
                position: fixed; inset: 0; z-index: 2000;
                background: rgba(7,11,20,0.55);
                display: flex; align-items: center; justify-content: center;
            `;
            overlay.innerHTML = `
                <div style="
                    background: var(--card); border: 1px solid var(--border);
                    border-radius: 20px; padding: 40px; max-width: 380px; text-align: center;
                ">
                    <i class="fas fa-lock" style="font-size:2rem; color:#00d4ff; margin-bottom:16px; display:block;"></i>
                    <h3 style="margin-bottom:10px;">${tierName} feature</h3>
                    <p style="color:var(--muted); font-size:13px; margin-bottom:24px;">
                        This page is part of the ${tierName} plan.
                        Upgrade to unlock it — every payment counts toward lifetime access.
                    </p>
                    <a href="../pricing.html" class="btn-primary" style="display:inline-block; padding:12px 28px; border-radius:10px; text-decoration:none;">
                        View Plans
                    </a>
                </div>
            `;
            document.body.appendChild(overlay);
        })
        .catch(() => { /* offline / backend asleep — leave the page usable */ });
})();
