document.addEventListener("DOMContentLoaded", () => {
  const appShell = document.getElementById("appShell");
  const sidebarToggle = document.getElementById("sidebarToggle");
  const notifToggle = document.getElementById("notifToggle");
  const notifPanel = document.getElementById("notifPanel");
  const profileToggle = document.getElementById("profileToggle");
  const profilePanel = document.getElementById("profilePanel");

  if (sidebarToggle && appShell) {
    sidebarToggle.addEventListener("click", () => {
      appShell.classList.toggle("sidebar-collapsed");
    });
  }

  const closePanels = () => {
    if (notifPanel) notifPanel.classList.remove("open");
    if (profilePanel) profilePanel.classList.remove("open");
  };

  if (notifToggle && notifPanel) {
    notifToggle.addEventListener("click", (e) => {
      e.stopPropagation();
      const willOpen = !notifPanel.classList.contains("open");
      closePanels();
      if (willOpen) notifPanel.classList.add("open");
    });
  }

  if (profileToggle && profilePanel) {
    profileToggle.addEventListener("click", (e) => {
      e.stopPropagation();
      const willOpen = !profilePanel.classList.contains("open");
      closePanels();
      if (willOpen) profilePanel.classList.add("open");
    });
  }

  document.addEventListener("click", closePanels);
});
