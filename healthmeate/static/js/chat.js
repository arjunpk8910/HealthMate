document.addEventListener("DOMContentLoaded", () => {
  const startScreen = document.getElementById("botStartScreen");
  const startForm = document.getElementById("startBotForm");
  const chatMessages = document.getElementById("chatMessages");
  const chatForm = document.getElementById("chatForm");
  const chatInput = document.getElementById("chatInput");
  const sendBtn = document.getElementById("sendChatBtn");
  const attachBtn = document.getElementById("attachBtn");
  const fileInput = document.getElementById("prescriptionFileInput");
  const fileChipWrap = document.getElementById("fileChipWrap");
  const fileChip = document.getElementById("fileChip");
  const clearFileBtn = document.getElementById("clearFileBtn");
  const micBtn = document.getElementById("micBtn");
  const menuQuickBtn = document.getElementById("menuQuickBtn");

  const editRxModal = document.getElementById("editRxModal");
  const editRxMsgId = document.getElementById("editRxMsgId");
  const editRxRows = document.getElementById("editRxRows");
  const closeEditRxModal = document.getElementById("closeEditRxModal");
  const cancelEditRxBtn = document.getElementById("cancelEditRxBtn");

  // Safely render **bold**, *italic*, and newlines in bot bubbles
  const escapeHtml = (str) =>
    str
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");

  document.querySelectorAll(".js-format-bot").forEach((el) => {
    const raw = el.textContent || "";
    const formatted = escapeHtml(raw)
      .replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>")
      .replace(/\*(.+?)\*/g, "<em>$1</em>")
      .replace(/\n/g, "<br>");
    el.innerHTML = formatted;
  });

  const scrollToBottom = () => {
    if (chatMessages && !chatMessages.hidden) {
      chatMessages.scrollTop = chatMessages.scrollHeight;
    }
  };
  scrollToBottom();

  // Start Screen -> reveal quick options & composer cleanly
  if (startForm && startScreen && chatMessages && chatForm) {
    startForm.addEventListener("submit", (e) => {
      e.preventDefault();
      const csrfInput = startForm.querySelector('input[name="csrfmiddlewaretoken"]');
      const csrfToken = csrfInput ? csrfInput.value : "";

      fetch(startForm.action, {
        method: "POST",
        headers: {
          "X-CSRFToken": csrfToken,
          "X-Requested-With": "XMLHttpRequest",
        },
      }).catch(() => {});

      startScreen.hidden = true;
      chatMessages.hidden = false;
      chatForm.hidden = false;
      chatMessages.classList.add("bot-reveal");
      chatForm.classList.add("bot-reveal");
      scrollToBottom();
      if (chatInput) {
        chatInput.disabled = false;
        requestAnimationFrame(() => {
          chatInput.focus();
        });
      }
    });
  }

  const triggerFilePicker = () => {
    if (fileInput) fileInput.click();
  };

  if (attachBtn) attachBtn.addEventListener("click", triggerFilePicker);
  document.querySelectorAll(".js-quick-upload").forEach((btn) => {
    btn.addEventListener("click", triggerFilePicker);
  });

  if (fileInput && fileChip) {
    fileInput.addEventListener("change", () => {
      if (fileInput.files && fileInput.files.length > 0) {
        fileChip.textContent = fileInput.files[0].name;
        if (fileChipWrap) fileChipWrap.hidden = false;
        if (chatInput && !chatInput.value.trim()) {
          chatInput.value = "Please extract schedule and set reminders.";
        }
        if (chatInput) chatInput.focus();
      } else {
        if (fileChipWrap) fileChipWrap.hidden = true;
      }
    });
  }

  if (clearFileBtn && fileInput) {
    clearFileBtn.addEventListener("click", () => {
      fileInput.value = "";
      if (fileChip) fileChip.textContent = "";
      if (fileChipWrap) fileChipWrap.hidden = true;
      if (chatInput && chatInput.value === "Please extract schedule and set reminders.") {
        chatInput.value = "";
      }
    });
  }

  document.querySelectorAll(".js-quick-prompt").forEach((btn) => {
    btn.addEventListener("click", () => {
      if (chatInput && chatForm) {
        chatInput.value = btn.dataset.prompt;
        if (sendBtn) sendBtn.disabled = true;
        chatForm.submit();
      }
    });
  });

  if (chatForm && sendBtn) {
    chatForm.addEventListener("submit", (e) => {
      const hasText = Boolean(chatInput && chatInput.value.trim());
      const hasFile = Boolean(fileInput && fileInput.files && fileInput.files.length > 0);
      if (!hasText && !hasFile) {
        e.preventDefault();
        if (chatInput) chatInput.focus();
        return;
      }
      if (hasFile && fileChip) {
        fileChip.textContent = `Analyzing ${fileInput.files[0].name}...`;
      }
      sendBtn.disabled = true;
      sendBtn.style.opacity = "0.7";
    });
  }

  if (micBtn && chatInput) {
    micBtn.addEventListener("click", () => {
      chatInput.value = "How are my recent lab reports and workout streak?";
      chatInput.focus();
    });
  }

  if (menuQuickBtn && chatInput) {
    menuQuickBtn.addEventListener("click", () => {
      const quickCards = document.querySelectorAll(".quick-options-card");
      const lastQuick = quickCards.length > 0 ? quickCards[quickCards.length - 1] : null;
      if (lastQuick) {
        lastQuick.scrollIntoView({ behavior: "smooth", block: "nearest" });
      }
      chatInput.focus();
    });
  }

  document.querySelectorAll(".js-open-edit-rx").forEach((btn) => {
    btn.addEventListener("click", () => {
      const msgId = btn.dataset.msgId;
      const payloadContainer = document.getElementById(`rx-payload-${msgId}`);
      if (!editRxModal || !editRxMsgId || !editRxRows || !payloadContainer) return;

      editRxMsgId.value = msgId;
      editRxRows.innerHTML = "";
      const rows = payloadContainer.querySelectorAll(".rx-payload-row");
      rows.forEach((row) => {
        const block = document.createElement("div");
        block.style.cssText =
          "padding:10px; border:1px solid #E6E1D6; border-radius:10px; display:flex; flex-direction:column; gap:6px; background:#FAF8F5;";

        const nameInput = document.createElement("input");
        nameInput.type = "text";
        nameInput.name = "med_name";
        nameInput.placeholder = "Medicine Name";
        nameInput.required = true;
        nameInput.value = row.dataset.name || "";
        nameInput.style.cssText =
          "padding:7px 10px; border:1px solid #D5CFC2; border-radius:8px; font-size:0.88rem; background:#FFFFFF; width:100%;";

        const grid = document.createElement("div");
        grid.style.cssText = "display:grid; grid-template-columns:1fr 1fr; gap:6px;";

        const doseInput = document.createElement("input");
        doseInput.type = "text";
        doseInput.name = "med_dose";
        doseInput.placeholder = "Dose / Strength";
        doseInput.value = row.dataset.dose || "";
        doseInput.style.cssText =
          "padding:7px 10px; border:1px solid #D5CFC2; border-radius:8px; font-size:0.85rem; background:#FFFFFF; min-width:0;";

        const timeInput = document.createElement("input");
        timeInput.type = "text";
        timeInput.name = "med_time";
        timeInput.placeholder = "Time (e.g. 08:00 AM)";
        timeInput.value = row.dataset.time || "";
        timeInput.style.cssText =
          "padding:7px 10px; border:1px solid #D5CFC2; border-radius:8px; font-size:0.85rem; background:#FFFFFF; min-width:0;";

        grid.appendChild(doseInput);
        grid.appendChild(timeInput);

        const bottomGrid = document.createElement("div");
        bottomGrid.style.cssText = "display:grid; grid-template-columns:1fr 95px; gap:6px;";

        const instrInput = document.createElement("input");
        instrInput.type = "text";
        instrInput.name = "med_instructions";
        instrInput.placeholder = "Instructions (After food)";
        instrInput.value = row.dataset.instructions || "";
        instrInput.style.cssText =
          "padding:7px 10px; border:1px solid #D5CFC2; border-radius:8px; font-size:0.85rem; background:#FFFFFF; min-width:0;";

        const durInput = document.createElement("input");
        durInput.type = "number";
        durInput.name = "med_duration";
        durInput.min = "1";
        durInput.max = "90";
        durInput.placeholder = "Days";
        durInput.title = "Duration in days";
        durInput.value = row.dataset.duration || "7";
        durInput.style.cssText =
          "padding:7px 10px; border:1px solid #D5CFC2; border-radius:8px; font-size:0.85rem; background:#FFFFFF; min-width:0;";

        bottomGrid.appendChild(instrInput);
        bottomGrid.appendChild(durInput);

        block.appendChild(nameInput);
        block.appendChild(grid);
        block.appendChild(bottomGrid);
        editRxRows.appendChild(block);
      });

      editRxModal.classList.add("open");
    });
  });

  [closeEditRxModal, cancelEditRxBtn].forEach((btn) => {
    if (btn && editRxModal) {
      btn.addEventListener("click", () => editRxModal.classList.remove("open"));
    }
  });

  if (editRxModal) {
    editRxModal.addEventListener("click", (e) => {
      if (e.target === editRxModal) editRxModal.classList.remove("open");
    });
  }
});
