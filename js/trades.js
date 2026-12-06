const token = localStorage.token;
if(!token) window.location.href = "../auth.html";

const PAGE_SIZE = 50;
let allTrades      = [];
let filteredTrades = [];
let currentPage    = 1;

// ── helpers ──────────────────────────────────────────────────────────
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({ "&":"&amp;", "<":"&lt;", ">":"&gt;", '"':"&quot;", "'":"&#39;" }[c]));

// The API sends UTC timestamps without a "Z"; without it the browser would read them as local time.
function parseUtc(s){
    return new Date(/[zZ]$|[+-]\d\d:?\d\d$/.test(s) ? s : s + "Z");
}

// Dates are shown in UTC so they always match the Analytics heatmap's day buckets.
function formatDate(s){
    return parseUtc(s).toLocaleDateString("en-GB", { day: "2-digit", month: "short", year: "numeric", timeZone: "UTC" });
}

const money = n => `${n < 0 ? "-" : ""}$${Math.abs(n).toFixed(2)}`;


// ── summary cards (these were never filled in before) ────────────────
function updateSummary(trades){
    const set = (id, text, color) => {
        const el = document.getElementById(id);
        if(!el) return;
        el.textContent = text;
        el.style.color = color || "";
    };

    if(trades.length === 0){
        set("totalProfit", "$0.00"); set("winRate", "0%"); set("bestTrade", "—"); set("worstTrade", "$0.00");
        return;
    }

    const total = trades.reduce((s, t) => s + t.profit, 0);
    const wins  = trades.filter(t => t.profit > 0).length;
    const grossProfit = trades.filter(t => t.profit > 0).reduce((s, t) => s + t.profit, 0);
    const grossLoss   = Math.abs(trades.filter(t => t.profit < 0).reduce((s, t) => s + t.profit, 0));
    const profitFactor = grossLoss > 0 ? (grossProfit / grossLoss).toFixed(2) : (grossProfit > 0 ? "∞" : "—");

    // largest peak-to-trough drop, in time order
    const ordered = [...trades].sort((a, b) => parseUtc(a.created_at) - parseUtc(b.created_at));
    let equity = 0, peak = 0, drawdown = 0;
    for(const t of ordered){
        equity += t.profit;
        peak = Math.max(peak, equity);
        drawdown = Math.max(drawdown, peak - equity);
    }

    set("totalProfit", money(total), total >= 0 ? "var(--success)" : "var(--danger)");
    set("winRate", `${((wins / trades.length) * 100).toFixed(1)}%`);
    set("bestTrade", profitFactor);          // this card is labelled "Profit Factor"
    set("worstTrade", money(-drawdown), drawdown > 0 ? "var(--danger)" : "");   // labelled "Drawdown"
}


// ── table ────────────────────────────────────────────────────────────
function renderTrades(){
    const table      = document.getElementById("tradesTable");
    const totalPages = Math.max(1, Math.ceil(filteredTrades.length / PAGE_SIZE));
    if(currentPage > totalPages) currentPage = totalPages;

    table.innerHTML = "";

    if(filteredTrades.length === 0){
        table.innerHTML = `
            <tr>
                <td colspan="6">
                    <div class="empty-state-card">
                        <i class="fas fa-chart-line"></i>
                        <h3>No trades found</h3>
                        <p>Try adjusting your filters, or sync your MT5 account from Settings.</p>
                    </div>
                </td>
            </tr>
        `;
        renderPagination(0);
        return;
    }

    const start = (currentPage - 1) * PAGE_SIZE;
    filteredTrades.slice(start, start + PAGE_SIZE).forEach(trade => {
        const row = document.createElement("tr");
        const profitClass = trade.profit >= 0 ? "profit" : "loss";

        row.innerHTML = `
            <td>${esc(trade.symbol)}</td>
            <td>${esc(trade.order_type)}</td>
            <td>${esc(trade.lot_size)}</td>
            <td class="${profitClass}">${money(trade.profit)}</td>
            <td>${esc(formatDate(trade.created_at))}</td>
            <td>
                <button class="delete-btn">Delete</button>
            </td>
        `;

        row.querySelector(".delete-btn").addEventListener("click", async () => {
            if(!confirm("Delete this trade?")) return;
            await deleteTrade(trade.id, token);
            allTrades = allTrades.filter(t => t.id !== trade.id);
            applyFilters(false);            // stay on the same page
            showToast("Trade deleted.", "success");
        });

        table.appendChild(row);
    });

    renderPagination(totalPages);
}

function goToPage(page){
    currentPage = page;
    renderTrades();          // NOT applyFilters() — that resets to page 1, which is why Next never worked
}

function renderPagination(totalPages){
    document.getElementById("tradesPagination")?.remove();
    if(totalPages <= 1) return;

    const pag = document.createElement("div");
    pag.id = "tradesPagination";
    pag.style.cssText = "display:flex; align-items:center; justify-content:center; gap:8px; padding:20px 0; flex-wrap:wrap;";

    const btnStyle = "background:var(--card); border:1px solid var(--border); color:white; padding:8px 14px; border-radius:8px; cursor:pointer; font-size:13px;";
    const activeStyle = "background:rgba(59,130,246,0.15); border:1px solid var(--primary); color:white; padding:8px 14px; border-radius:8px; cursor:pointer; font-size:13px; font-weight:700;";

    const make = (label, page, style, disabled = false) => {
        const b = document.createElement("button");
        b.textContent = label;
        b.style.cssText = style;
        b.disabled = disabled;
        if(disabled) b.style.opacity = "0.4";
        else b.addEventListener("click", () => goToPage(page));
        return b;
    };

    pag.appendChild(make("← Prev", currentPage - 1, btnStyle, currentPage <= 1));

    let lastShown = 0;
    for(let i = 1; i <= totalPages; i++){
        const show = i === 1 || i === totalPages || Math.abs(i - currentPage) <= 2;
        if(!show) continue;
        if(i - lastShown > 1){
            const dots = document.createElement("span");
            dots.textContent = "…";
            dots.style.color = "var(--muted)";
            pag.appendChild(dots);
        }
        pag.appendChild(make(String(i), i, i === currentPage ? activeStyle : btnStyle));
        lastShown = i;
    }

    pag.appendChild(make("Next →", currentPage + 1, btnStyle, currentPage >= totalPages));

    const first = (currentPage - 1) * PAGE_SIZE + 1;
    const last  = Math.min(currentPage * PAGE_SIZE, filteredTrades.length);
    const info  = document.createElement("span");
    info.textContent = `${first}–${last} of ${filteredTrades.length}`;     // counts the FILTERED list
    info.style.cssText = "font-size:12px; color:var(--muted); margin-left:8px;";
    pag.appendChild(info);

    document.querySelector(".section-card")?.after(pag);
}


// ── filters ──────────────────────────────────────────────────────────
function applyFilters(resetPage = true){
    const search    = document.getElementById("searchTrade").value.toLowerCase();
    const direction = document.getElementById("directionFilter").value;
    const result    = document.getElementById("resultFilter").value;

    filteredTrades = allTrades.filter(trade => {
        const matchSymbol    = trade.symbol.toLowerCase().includes(search);
        const matchDirection = direction === "" || trade.order_type === direction;
        const matchResult    = result === ""
            || (result === "profit" && trade.profit >= 0)
            || (result === "loss"   && trade.profit < 0);
        return matchSymbol && matchDirection && matchResult;
    });

    if(resetPage) currentPage = 1;
    updateSummary(filteredTrades);
    renderTrades();
}

async function loadTrades(){
    allTrades = await getTrades(token);
    if(!Array.isArray(allTrades)) allTrades = [];
    applyFilters();
}

document.getElementById("searchTrade").addEventListener("input", () => applyFilters());
document.getElementById("directionFilter").addEventListener("change", () => applyFilters());
document.getElementById("resultFilter").addEventListener("change", () => applyFilters());


// ── export ───────────────────────────────────────────────────────────
// Text cells starting with = + - @ are treated as formulas by Excel/Sheets — neutralise them.
function csvCell(v){
    if(typeof v === "number") return String(v);
    let s = String(v ?? "");
    if(/^[=+\-@\t\r]/.test(s)) s = "'" + s;
    return /[",\n]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s;
}

document.getElementById("exportBtn").addEventListener("click", () => {
    if(!allTrades || allTrades.length === 0){
        showToast("No trades to export.", "info");
        return;
    }

    const headers = ["Symbol","Type","Lot Size","Open Price","Close Price","Profit","Date (UTC)"];
    const rows = allTrades.map(t => [t.symbol, t.order_type, t.lot_size, t.open_price, t.close_price, t.profit, formatDate(t.created_at)]);
    const csv  = [headers, ...rows].map(r => r.map(csvCell).join(",")).join("\n");

    const blob = new Blob([csv], { type: "text/csv" });
    const url  = URL.createObjectURL(blob);
    const a    = document.createElement("a");
    a.href     = url;
    a.download = `voyager-trades-${new Date().toISOString().slice(0,10)}.csv`;
    a.click();
    URL.revokeObjectURL(url);
});

loadTrades();
// (logout is handled by nav.js)
