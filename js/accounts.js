const token = localStorage.token;
if(!token) window.location.href = "../auth.html";

const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({ "&":"&amp;", "<":"&lt;", ">":"&gt;", '"':"&quot;", "'":"&#39;" }[c]));

document.addEventListener("DOMContentLoaded", () => {

    const connectBtn = document.getElementById("connectAccountBtn");
    const modal      = document.getElementById("accountModal");
    const closeBtn   = document.getElementById("closeAccountModal");

    if(!connectBtn || !modal){
        console.error("Accounts page elements missing — check HTML IDs");
        return;
    }

    const openModal  = () => modal.classList.add("open");
    const closeModal = () => modal.classList.remove("open");

    connectBtn.addEventListener("click", openModal);
    closeBtn?.addEventListener("click", closeModal);
    modal.addEventListener("click", (e) => { if(e.target === modal) closeModal(); });
    document.addEventListener("keydown", (e) => {
        if(e.key === "Escape" && modal.classList.contains("open")) closeModal();
    });

    // Timestamps from the API are UTC without a "Z"
    function formatWhen(s){
        if(!s) return "Never";
        const d = new Date(/[zZ]$|[+-]\d\d:?\d\d$/.test(s) ? s : s + "Z");
        return d.toLocaleString("en-GB", { day: "2-digit", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit" });
    }

    async function loadAccounts(){
        const accounts = await getAccounts(token);
        const table    = document.getElementById("accountsTable");

        table.innerHTML = "";

        if(!Array.isArray(accounts) || accounts.length === 0){
            table.innerHTML = `
                <tr>
                    <td colspan="5" style="text-align: center; color: var(--muted); padding: 60px 20px;">
                        <i class="fas fa-briefcase" style="font-size: 2rem; margin-bottom: 16px; display: block; opacity: 0.3;"></i>
                        <p style="margin-bottom: 8px;">No accounts connected yet.</p>
                        <p style="font-size: 13px;">Click <strong style="color: white;">+ Connect Account</strong>, or just run a sync from Settings — your MT5 account is added automatically.</p>
                    </td>
                </tr>
            `;
            return;
        }

        const activeId = getActiveAccountId();

        accounts.forEach(account => {
            const isActive = account.id === activeId;
            const row = document.createElement("tr");

            // columns match the table headers: Account | Broker | Status | Last Sync | Actions
            row.innerHTML = `
                <td>${esc(account.account_number)}</td>
                <td>${esc(account.broker)} <span style="font-size:11px; color:var(--muted); text-transform:uppercase;">${esc(account.platform || "")}</span></td>
                <td><span class="status-badge">${esc(account.status)}</span></td>
                <td>${esc(formatWhen(account.last_sync))}</td>
                <td style="display:flex; gap:8px; align-items:center;">
                    <button class="set-active-btn" style="
                        background: ${isActive ? 'rgba(34,197,94,0.12)' : 'var(--card)'};
                        border: 1px solid ${isActive ? 'rgba(34,197,94,0.3)' : 'var(--border)'};
                        color: ${isActive ? 'var(--success)' : 'var(--muted)'};
                        padding: 6px 12px; border-radius: 8px; cursor: pointer; font-size: 12px; font-weight: 600;
                    ">${isActive ? '✓ Active' : 'Set Active'}</button>
                    <button class="delete-btn">Delete</button>
                </td>
            `;

            row.querySelector(".set-active-btn").addEventListener("click", () => {
                setActiveAccountId(account.id === getActiveAccountId() ? null : account.id);
                _cacheInvalidate();        // trade/analytics data is per-active-account
                loadAccounts();
            });

            row.querySelector(".delete-btn").addEventListener("click", async () => {
                if(!confirm("Delete this account and all of its trades?")) return;
                await deleteAccount(account.id, token);
                if(getActiveAccountId() === account.id) setActiveAccountId(null);
                await loadAccounts();
            });

            table.appendChild(row);
        });
    }

    document.getElementById("accountForm").addEventListener("submit", async (e) => {
        e.preventDefault();

        const accountName = document.getElementById("accountName").value.trim();
        const broker      = document.getElementById("broker").value.trim();

        const result = await createAccount({
            account_name: accountName,
            broker: broker,
            server: "",
            account_number: accountName
        }, token);

        if(result.message === "Account created"){
            closeModal();
            document.getElementById("accountForm").reset();
            await loadAccounts();
        } else {
            alert(result.detail || "Failed to create account. Try again.");
        }
    });

    loadAccounts();
});
// (logout is handled by nav.js)
