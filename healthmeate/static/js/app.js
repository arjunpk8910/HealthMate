document.addEventListener("DOMContentLoaded", () => {
  const appShell = document.getElementById("appShell");
  const sidebar = document.getElementById("sidebar");
  const sidebarToggle = document.getElementById("sidebarToggle");
  const sidebarBackdrop = document.getElementById("sidebarBackdrop");
  const sidebarCloseBtn = document.getElementById("sidebarCloseBtn");
  const notifToggle = document.getElementById("notifToggle");
  const notifPanel = document.getElementById("notifPanel");
  const profileToggle = document.getElementById("profileToggle");
  const profilePanel = document.getElementById("profilePanel");

  const isMobileViewport = () => window.innerWidth <= 900;

  const closeMobileNav = () => {
    if (!appShell) return;
    appShell.classList.remove("mobile-nav-open");
    document.body.style.overflow = "";
    if (sidebarToggle && isMobileViewport()) {
      sidebarToggle.setAttribute("aria-expanded", "false");
    }
  };

  if (sidebarToggle && appShell) {
    sidebarToggle.addEventListener("click", (e) => {
      e.stopPropagation();
      if (isMobileViewport()) {
        const willOpen = !appShell.classList.contains("mobile-nav-open");
        appShell.classList.toggle("mobile-nav-open", willOpen);
        document.body.style.overflow = willOpen ? "hidden" : "";
        sidebarToggle.setAttribute("aria-expanded", willOpen ? "true" : "false");
      } else {
        const collapsed = appShell.classList.toggle("sidebar-collapsed");
        sidebarToggle.setAttribute("aria-expanded", collapsed ? "false" : "true");
      }
    });
  }

  if (sidebarBackdrop) {
    sidebarBackdrop.addEventListener("click", closeMobileNav);
  }
  if (sidebarCloseBtn) {
    sidebarCloseBtn.addEventListener("click", closeMobileNav);
  }
  if (sidebar) {
    sidebar.querySelectorAll(".nav-link").forEach((link) => {
      link.addEventListener("click", () => {
        if (isMobileViewport()) closeMobileNav();
      });
    });
  }

  window.addEventListener("resize", () => {
    if (!isMobileViewport()) closeMobileNav();
  });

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
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      closePanels();
      closeMobileNav();
      document.querySelectorAll(".modal-backdrop.open").forEach((m) => m.classList.remove("open"));
    }
  });
});
