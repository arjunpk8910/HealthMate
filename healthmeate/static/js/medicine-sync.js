(() => {
  const form = document.getElementById("medicineSync");
  const button = form.querySelector("button");
  const label = button.querySelector("span");
  const notice = document.getElementById("medicineSyncNotice");
  let timer;

  function showNotice(message, success, connect = false) {
    notice.querySelector("span").textContent = message;
    notice.querySelector("a").hidden = !connect;
    notice.className = success ? "sync-success" : "sync-error";
    if (success) timer = setTimeout(() => {
      notice.className = "";
      notice.querySelector("span").textContent = "";
    }, 5000);
  }

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (button.disabled) return;
    clearTimeout(timer);
    notice.className = "";
    button.disabled = true;
    button.setAttribute("aria-busy", "true");
    label.textContent = "Syncing...";
    try {
      const body = new FormData(form);
      body.set("timezone", Intl.DateTimeFormat().resolvedOptions().timeZone || "");
      const response = await fetch(form.action, {
        method: "POST", body, credentials: "same-origin", headers: { Accept: "application/json" },
      });
      if (response.status === 403) {
        showNotice("Refresh the page and try syncing again.", false);
        return;
      }
      const { success, synced, skipped, failed, errors } = await response.json();
      if (!response.ok || !success) {
        const counts = failed ? `${synced} synced · ${failed} failed. ` : "";
        showNotice(counts + errors.join(" "), false, response.status === 401);
        return;
      }
      const count = synced === 1 ? "1 reminder" : `${synced} reminders`;
      const message = synced ? `${count} synced to Google Calendar.` : "No pending reminders to sync.";
      showNotice(message + (skipped ? ` ${skipped} already synced.` : ""), true);
      if (synced) {
        document.querySelectorAll(".med-list .dose-status").forEach((status) => {
          if (status.textContent.trim() === "Pending") status.textContent = "Synced";
        });
      }
    } catch {
      showNotice("Could not verify Calendar sync. Check your connection and retry.", false);
    } finally {
      button.disabled = false;
      button.removeAttribute("aria-busy");
      label.textContent = "Manual Sync";
    }
  });
})();
