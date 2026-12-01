// Page loader + skeleton removal.
// (The old mobile-sidebar code was removed: it injected a "Menu" button into every
// page header that threw an error when tapped, because the old .sidebar element
// no longer exists — navigation is handled by nav.js.)

window.addEventListener("load", () => {
    const loader = document.getElementById("loader");
    if(loader) loader.style.display = "none";

    // Remove skeleton placeholders after loading
    document.querySelectorAll(".skeleton").forEach(el => {
        el.classList.remove("skeleton");
    });
});
