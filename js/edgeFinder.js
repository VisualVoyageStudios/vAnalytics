const token = localStorage.token;
if(!token) window.location.href = "../auth.html";

const CURRENCIES = [
    { code:"USD", flag:"🇺🇸" }, { code:"EUR", flag:"🇪🇺" }, { code:"GBP", flag:"🇬🇧" },
    { code:"JPY", flag:"🇯🇵" }, { code:"AUD", flag:"🇦🇺" }, { code:"CAD", flag:"🇨🇦" },
    { code:"NZD", flag:"🇳🇿" }, { code:"CHF", flag:"🇨🇭" },
];

const METALS = [
    { code:"XAU", flag:"", name:"Gold" }, { code:"XAG", flag:"", name:"Silver" },
    { code:"XPT", flag:"", name:"Platinum" }, { code:"XCU", flag:"", name:"Copper" },
];

const BIAS_CONFIG = {
    "Very Bullish": { color:"#22c55e", bg:"rgba(34,197,94,0.12)",   border:"rgba(34,197,94,0.3)"   },
    "Bullish":      { color:"#86efac", bg:"rgba(34,197,94,0.08)",   border:"rgba(34,197,94,0.2)"   },
    "Neutral":      { color:"#94a3b8", bg:"rgba(148,163,184,0.08)", border:"rgba(148,163,184,0.2)" },
    "Bearish":      { color:"#fca5a5", bg:"rgba(239,68,68,0.08)",   border:"rgba(239,68,68,0.2)"   },
    "Very Bearish": { color:"#ef4444", bg:"rgba(239,68,68,0.12)",   border:"rgba(239,68,68,0.3)"   },
    "No Data":      { color:"#64748b", bg:"rgba(100,116,139,0.06)", border:"rgba(100,116,139,0.2)" },
};

const SECTION_LABELS = {
    currency: { growth:"Economic Growth", inflation:"Inflation", jobs:"Jobs Market", cot:"COT Positioning" },
    metal:    { growth:"Key Drivers",     inflation:"Inflation (US CPI)", jobs:"Jobs (US NFP)", cot:"COT Positioning" },
};

let activeAsset = "USD";
let loadSeq     = 0;      // guards against a slow old response overwriting a newer one


// ── Helpers ──────────────────────────────────────────────────────────

function esc(v){
    return String(v ?? "").replace(/[&<>"']/g, c => ({ "&":"&amp;", "<":"&lt;", ">":"&gt;", '"':"&quot;", "'":"&#39;" }[c]));
}

// "bullish" / "very bearish" / "Neutral" → "Bullish" / "Very Bearish" / "Neutral"
function normBias(b){
    if(!b) return "Neutral";
    const t = String(b).toLowerCase().replace(/\b\w/g, c => c.toUpperCase());
    return BIAS_CONFIG[t] ? t : "Neutral";
}

const fmtScore = n => (n > 0 ? "+" : "") + Number(n).toFixed(2);


// ── Asset tabs ───────────────────────────────────────────────────────

function buildTabs(){
    const ccyDiv   = document.getElementById("ccy-tabs");
    const metalDiv = document.getElementById("metal-tabs");

    const tab = (code, label, accent, accentBg) => `
        <button class="asset-tab ${code === activeAsset ? "active" : ""}"
            data-asset="${code}"
            style="
                padding:8px 14px; border-radius:20px; font-size:13px; font-weight:600; cursor:pointer;
                border:1px solid ${code === activeAsset ? accent : "var(--border)"};
                background:${code === activeAsset ? accentBg : "var(--card)"};
                color:${code === activeAsset ? (accent === "#f59e0b" ? accent : "white") : "var(--muted)"};
                transition:all 0.2s;
            ">${label}</button>`;

    ccyDiv.innerHTML   = CURRENCIES.map(c => tab(c.code, `${c.flag} ${c.code}`, "var(--primary)", "rgba(59,130,246,0.12)")).join("");
    metalDiv.innerHTML = METALS.map(m => tab(m.code, m.name, "#f59e0b", "rgba(245,158,11,0.12)")).join("");

    document.querySelectorAll(".asset-tab").forEach(btn =>
        btn.addEventListener("click", () => switchAsset(btn.dataset.asset)));
}

function switchAsset(asset){
    activeAsset = asset;
    buildTabs();
    loadScorecard(asset);
}


// ── Load scorecard ───────────────────────────────────────────────────

function showScorecardError(message){
    const el = document.getElementById("scorecard-loading");
    document.getElementById("scorecard-content").style.display = "none";
    el.style.display = "block";
    el.innerHTML = `
        <i class="fas fa-triangle-exclamation" style="font-size:2rem; display:block; margin-bottom:12px; opacity:0.3;"></i>
        ${esc(message)}
        <div style="margin-top:14px;"><button id="ef-retry" class="btn-primary" style="border:none; padding:9px 18px; border-radius:10px; cursor:pointer; font-size:13px;">Try again</button></div>
    `;
    document.getElementById("ef-retry").addEventListener("click", () => loadScorecard(activeAsset));
}

async function loadScorecard(asset){
    const seq = ++loadSeq;

    const loading = document.getElementById("scorecard-loading");
    loading.style.display = "block";
    loading.innerHTML = `<i class="fas fa-spinner fa-spin" style="font-size:2rem; display:block; margin-bottom:16px; opacity:0.3;"></i>Loading scorecard…`;
    document.getElementById("scorecard-content").style.display = "none";

    try {
        const res = await fetch(`${API_URL}/fundamentals/scorecard?asset=${encodeURIComponent(asset)}`, {
            headers: { "Authorization": `Bearer ${token}` }
        });
        const data = await res.json().catch(() => ({}));

        if(seq !== loadSeq) return;     // user already clicked another asset

        if(!res.ok){
            showScorecardError(res.status === 403
                ? (data.detail || "This feature isn't included in your plan.")
                : (data.detail || "Could not load the scorecard. Please try again."));
            return;
        }
        if(!data.sections) throw new Error("Unexpected response");

        const isMetal = !!data.name;

        renderNotice(data);
        renderGauge(data);
        renderScoreBreakdown(data);
        renderSectionSummary(data.sections, isMetal);
        renderCOT(data.sections.cot, asset);
        renderSectionTables(data.sections, isMetal);

        const when = data.updated_at ? new Date(data.updated_at + (data.updated_at.endsWith("Z") ? "" : "Z")) : new Date();
        document.getElementById("ef-last-updated").textContent =
            `Updated ${when.toLocaleTimeString([], { hour:"2-digit", minute:"2-digit" })}`;

        loading.style.display = "none";
        document.getElementById("scorecard-content").style.display = "block";

    } catch(err) {
        if(seq !== loadSeq) return;
        console.error(err);
        showScorecardError("Could not load the scorecard. Please try again.");
    }
}


// ── Data-quality notice ──────────────────────────────────────────────

function renderNotice(data){
    let box = document.getElementById("ef-notice");
    if(!box){
        box = document.createElement("div");
        box.id = "ef-notice";
        box.style.cssText = "margin-bottom:16px;";
        document.getElementById("scorecard-content").prepend(box);
    }

    const cov = data.coverage ?? 1;
    let msg = "";
    if(!cov){
        msg = "No scoring data is available for this asset yet. Economic releases are collected as they are published, so check back soon.";
    } else if(cov < 0.6){
        msg = `This score is based on ${Math.round(cov * 100)}% of its inputs. Missing sections are left out rather than counted as neutral, and fill in as more releases are collected.`;
    }
    box.innerHTML = msg ? `
        <div style="background:rgba(245,158,11,0.06); border:1px solid rgba(245,158,11,0.2); border-radius:12px;
                    padding:12px 16px; font-size:12px; color:var(--muted); display:flex; gap:10px; align-items:flex-start;">
            <i class="fas fa-circle-info" style="color:#f59e0b; margin-top:2px;"></i><span>${esc(msg)}</span>
        </div>` : "";
}


// ── Gauge ────────────────────────────────────────────────────────────

function renderGauge(data){
    const composite = Number(data.composite) || 0;
    const noData    = data.overall_bias === "No Data";
    const bias      = noData ? "No Data" : normBias(data.overall_bias);
    const cfg       = BIAS_CONFIG[bias];

    const score    = Math.round(composite * 10);
    const rotation = noData ? 0 : composite * 90;
    const ARC      = 251;
    const fillLen  = noData ? 0 : Math.round(((composite + 1) / 2) * ARC);

    const needle  = document.getElementById("gauge-needle");
    const fill    = document.getElementById("gauge-fill");
    const scoreEl = document.getElementById("gauge-score");
    const labelEl = document.getElementById("gauge-label");

    if(needle) needle.setAttribute("transform", `rotate(${rotation}, 100, 100)`);
    if(fill){
        fill.setAttribute("stroke-dasharray", `${fillLen} ${ARC}`);
        fill.setAttribute("stroke", cfg.color);
    }
    if(scoreEl){
        scoreEl.textContent = noData ? "—" : (score > 0 ? `+${score}` : String(score));
        scoreEl.style.color = cfg.color;
    }
    if(labelEl){
        labelEl.textContent      = bias;
        labelEl.style.color      = cfg.color;
        labelEl.style.background = cfg.bg;
        labelEl.style.border     = `1px solid ${cfg.border}`;
    }
}


// ── Score breakdown (under the gauge) ────────────────────────────────

function renderScoreBreakdown(data){
    const container = document.getElementById("score-breakdown");
    const s         = data.sections;
    const isMetal   = !!data.name;
    const L         = SECTION_LABELS[isMetal ? "metal" : "currency"];

    const rows = [
        { label: L.growth,    score: s.growth?.scored    ? s.growth.score    : null },
        { label: L.inflation, score: s.inflation?.scored ? s.inflation.score : null },
        { label: L.jobs,      score: s.jobs?.scored      ? s.jobs.score      : null },
        { label: "COT",       score: s.cot?.has_data     ? s.cot.score       : null },
    ];
    if(!isMetal){
        rows.push({ label: "Macro (rates, GDP, CPI)", score: data.macro_score == null ? null : Math.max(-1, Math.min(1, data.macro_score / 2)) });
    }

    container.innerHTML = rows.map(r => {
        const has  = r.score !== null;
        const col  = !has ? "#64748b" : r.score > 0 ? "#22c55e" : r.score < 0 ? "#ef4444" : "#94a3b8";
        return `
            <div style="display:flex; justify-content:space-between; align-items:center;
                padding:6px 10px; background:rgba(255,255,255,0.03); border-radius:8px;">
                <span style="font-size:11px; color:var(--muted);">${esc(r.label)}</span>
                <span style="font-size:12px; font-weight:700; color:${col};">${has ? fmtScore(r.score) : "n/a"}</span>
            </div>`;
    }).join("");
}


// ── Section summary cards ────────────────────────────────────────────

function renderSectionSummary(sections, isMetal){
    const container = document.getElementById("section-summary");
    const L = SECTION_LABELS[isMetal ? "metal" : "currency"];

    const cards = [
        { key:"growth",    icon:"fa-chart-line" },
        { key:"inflation", icon:"fa-fire" },
        { key:"jobs",      icon:"fa-briefcase" },
        { key:"cot",       icon:"fa-scale-unbalanced" },
    ];

    container.innerHTML = cards.map(c => {
        const section = sections[c.key] || {};
        const noData  = section.bias === "No Data" || (c.key === "cot" && !section.has_data);
        const bias    = noData ? "No Data" : normBias(section.bias);
        const cfg     = BIAS_CONFIG[bias];
        const score   = noData ? 0 : (section.score ?? 0);

        return `
            <div style="background:${cfg.bg}; border:1px solid ${cfg.border}; border-radius:14px; padding:20px; position:relative; overflow:hidden;">
                <div style="position:absolute; top:0; left:0; right:0; height:3px; background:${cfg.color};"></div>
                <div style="display:flex; justify-content:space-between; align-items:flex-start; margin-bottom:12px;">
                    <div>
                        <div style="font-size:11px; color:var(--muted); text-transform:uppercase; letter-spacing:0.5px; margin-bottom:4px;">
                            <i class="fas ${c.icon}" style="margin-right:4px;"></i>${esc(L[c.key])}
                        </div>
                        <div style="font-size:16px; font-weight:700; color:${cfg.color};">${bias}</div>
                    </div>
                    <div style="font-size:1.4rem; font-weight:800; color:${cfg.color};">${noData ? "—" : fmtScore(score)}</div>
                </div>
                <div style="background:rgba(255,255,255,0.05); border-radius:4px; height:4px; overflow:hidden;">
                    <div style="width:${Math.min(100, Math.abs(score) * 100)}%; height:100%; background:${cfg.color};
                                border-radius:4px; float:${score >= 0 ? "left" : "right"};"></div>
                </div>
            </div>`;
    }).join("");
}


// ── COT row ──────────────────────────────────────────────────────────

const HAS_COT_PAGE = new Set(["USD","EUR","GBP","JPY","AUD","CAD","NZD","CHF"]);

function renderCOT(cot, asset){
    const container = document.getElementById("cot-row");

    if(!cot || !cot.has_data){
        container.innerHTML = `
            <div style="background:var(--card); border:1px solid var(--border); border-radius:14px; padding:18px 22px;
                display:flex; align-items:center; gap:12px; font-size:13px; color:var(--muted);">
                <i class="fas fa-scale-unbalanced" style="font-size:16px; opacity:0.3;"></i>
                COT positioning data isn't available for this asset yet.
                ${HAS_COT_PAGE.has(asset) ? '<a href="cotPositioning.html" style="color:var(--primary); margin-left:8px;">View COT page →</a>' : ""}
            </div>`;
        return;
    }

    const isLong  = cot.net_position >= 0;
    const col     = isLong ? "#22c55e" : "#ef4444";
    const longPct = cot.long_pct  || 0;
    const shrtPct = cot.short_pct || 0;
    const change  = cot.change    || 0;
    const sign    = change > 0 ? "+" : "";
    // bar shows the long/short split of speculator positions (not of total open interest)
    const gross   = longPct + shrtPct;
    const barLong = gross ? (longPct / gross) * 100 : 50;

    container.innerHTML = `
        <div style="background:var(--card); border:1px solid var(--border); border-radius:14px; padding:20px 24px;">
            <div style="font-size:12px; font-weight:700; color:var(--muted); text-transform:uppercase;
                letter-spacing:0.5px; margin-bottom:16px; display:flex; align-items:center; gap:8px;">
                <i class="fas fa-scale-unbalanced" style="color:var(--primary);"></i>
                COT — Institutional Positioning (Large Speculators)
                ${cot.report_date ? `<span style="margin-left:auto; font-weight:500; text-transform:none; letter-spacing:0;">Report date ${esc(cot.report_date)}</span>` : ""}
            </div>
            <div style="display:grid; grid-template-columns:repeat(auto-fit, minmax(140px, 1fr)); gap:12px; margin-bottom:16px;">
                <div style="text-align:center; background:rgba(255,255,255,0.03); border-radius:10px; padding:14px;">
                    <div style="font-size:1.4rem; font-weight:800; color:${col};">${isLong ? "+" : ""}${(cot.net_position || 0).toLocaleString()}</div>
                    <div style="font-size:11px; color:var(--muted); margin-top:4px;">Net Position</div>
                </div>
                <div style="text-align:center; background:rgba(34,197,94,0.06); border-radius:10px; padding:14px;">
                    <div style="font-size:1.4rem; font-weight:800; color:#22c55e;">${longPct}%</div>
                    <div style="font-size:11px; color:var(--muted); margin-top:4px;">Long % of open interest</div>
                </div>
                <div style="text-align:center; background:rgba(239,68,68,0.06); border-radius:10px; padding:14px;">
                    <div style="font-size:1.4rem; font-weight:800; color:#ef4444;">${shrtPct}%</div>
                    <div style="font-size:11px; color:var(--muted); margin-top:4px;">Short % of open interest</div>
                </div>
                <div style="text-align:center; background:rgba(255,255,255,0.03); border-radius:10px; padding:14px;">
                    <div style="font-size:1.4rem; font-weight:800; color:${change > 0 ? "#22c55e" : change < 0 ? "#ef4444" : "#94a3b8"};">${sign}${change.toLocaleString()}</div>
                    <div style="font-size:11px; color:var(--muted); margin-top:4px;">Week Change</div>
                </div>
            </div>
            <div style="background:rgba(239,68,68,0.3); border-radius:6px; height:10px; overflow:hidden; position:relative;">
                <div style="position:absolute; left:0; top:0; height:100%; width:${barLong}%; background:#22c55e; border-radius:6px; transition:width 0.5s ease;"></div>
            </div>
            <div style="display:flex; justify-content:space-between; margin-top:4px; font-size:10px; color:var(--muted);">
                <span>🟢 Longs ${barLong.toFixed(0)}% of speculator positions</span>
                <span>${(100 - barLong).toFixed(0)}% Shorts 🔴</span>
            </div>
        </div>`;
}


// ── Section detail tables ────────────────────────────────────────────

function renderSectionTables(sections, isMetal){
    const container = document.getElementById("section-tables");
    const L = SECTION_LABELS[isMetal ? "metal" : "currency"];

    const defs = [
        { key:"growth",    icon:"fa-seedling", color:"#3b82f6" },
        { key:"inflation", icon:"fa-fire",     color:"#f59e0b" },
        { key:"jobs",      icon:"fa-user-tie", color:"#22c55e" },
    ];

    const TH = "padding:10px 16px; font-size:11px; color:var(--muted); font-weight:600; text-transform:uppercase; letter-spacing:0.5px;";

    container.innerHTML = defs.map(def => {
        const section = sections[def.key] || {};
        const items   = section.items || [];
        if(items.length === 0) return "";

        const noData = section.bias === "No Data";
        const bias   = noData ? "No Data" : normBias(section.bias);
        const cfg    = BIAS_CONFIG[bias];

        const rows = items.map(item => {
            const itemBias = normBias(item.bias);
            const icfg     = BIAS_CONFIG[itemBias];
            const d        = item.data || {};
            const surprise = d.surprise;
            const hasSur   = surprise !== null && surprise !== undefined;
            const supColor = surprise > 0 ? "#22c55e" : surprise < 0 ? "#ef4444" : "#94a3b8";
            const released = d.actual && d.actual !== "—";

            return `
                <tr style="border-bottom:1px solid rgba(255,255,255,0.04);">
                    <td style="padding:12px 16px; font-size:13px; color:var(--muted);">
                        ${esc(item.label)}
                        ${d.date ? `<div style="font-size:10px; opacity:0.7; margin-top:2px;" title="${esc(d.event || "")}">Released ${esc(d.date)}</div>` : ""}
                    </td>
                    <td style="padding:12px 16px;">
                        ${released ? `<span style="padding:3px 12px; border-radius:20px; font-size:11px; font-weight:700;
                            background:${icfg.bg}; color:${icfg.color}; border:1px solid ${icfg.border};">${itemBias}</span>`
                            : `<span style="font-size:11px; color:var(--muted);">Awaiting data</span>`}
                    </td>
                    <td style="padding:12px 16px; font-size:13px; font-weight:600; color:white; text-align:right;">${esc(d.actual || "—")}</td>
                    <td style="padding:12px 16px; font-size:13px; color:var(--muted); text-align:right;">${
                        d.basis === "previous"
                            ? `<span style="font-style:italic;" title="No forecast was published, so this release is compared with the previous one">prev ${esc(d.previous)}</span>`
                            : esc(d.forecast || "—")}</td>
                    <td style="padding:12px 16px; font-size:13px; font-weight:700; color:${supColor}; text-align:right;">
                        ${hasSur ? `${surprise > 0 ? "+" : ""}${surprise}` : "—"}
                    </td>
                </tr>`;
        }).join("");

        return `
            <div style="background:var(--card); border:1px solid var(--border); border-radius:14px; overflow:hidden;">
                <div style="display:flex; justify-content:space-between; align-items:center; padding:16px 20px;
                    border-bottom:1px solid var(--border); background:rgba(255,255,255,0.02);">
                    <div style="display:flex; align-items:center; gap:10px;">
                        <i class="fas ${def.icon}" style="color:${def.color}; font-size:14px;"></i>
                        <span style="font-size:14px; font-weight:700;">${esc(L[def.key])} Bias</span>
                    </div>
                    <span style="padding:4px 14px; border-radius:20px; font-size:12px; font-weight:700;
                        background:${cfg.bg}; color:${cfg.color}; border:1px solid ${cfg.border};">${bias}</span>
                </div>
                <div style="overflow-x:auto;">
                <table style="width:100%; border-collapse:collapse; min-width:480px;">
                    <thead><tr style="background:rgba(255,255,255,0.01);">
                        <th style="${TH} text-align:left;">Indicator</th>
                        <th style="${TH} text-align:left;">Bias <i class="info-tip" data-tip="Whether the latest release beat or missed expectations. For unemployment and jobless claims, a lower number is better.">i</i></th>
                        <th style="${TH} text-align:right;">Actual <i class="info-tip" data-tip="The number that was released.">i</i></th>
                        <th style="${TH} text-align:right;">Forecast <i class="info-tip" data-tip="What analysts expected. Markets price in expectations, so the surprise matters more than the number itself.">i</i></th>
                        <th style="${TH} text-align:right;">Surprise <i class="info-tip" data-tip="Actual minus forecast. If no forecast was published, the release is compared with the previous one (shown as prev).">i</i></th>
                    </tr></thead>
                    <tbody>${rows}</tbody>
                </table>
                </div>
            </div>`;
    }).join("");
}


// ── Init ─────────────────────────────────────────────────────────────
buildTabs();
loadScorecard(activeAsset);
