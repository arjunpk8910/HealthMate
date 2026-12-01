document.addEventListener("DOMContentLoaded", () => {
  const startScreen = document.getElementById("botStartScreen");
  const startForm = document.getElementById("startBotForm");
  const chatMessages = document.getElementById("chatMessages");
  const chatForm = document.getElementById("chatForm");
  const chatInput = document.getElementById("chatInput");
  const sendBtn = document.getElementById("sendChatBtn");
  const attachBtn = document.getElementById("attachBtn");
  const fileInput = document.getElementById("prescriptionFileInput");
  const fileChip = document.getElementById("fileChip");
  const quickUploadBtn = document.getElementById("quickUploadBtn");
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
        fileChip.hidden = false;
        if (chatInput && !chatInput.value.trim()) {
          chatInput.value = "Please extract schedule and set reminders.";
        }
      } else {
        fileChip.hidden = true;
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
    chatForm.addEventListener("submit", () => {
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
        block.innerHTML = `
          <input type="text" name="med_name" value="${row.dataset.name.replace(/"/g, "&quot;")}" placeholder="Medicine Name" required style="padding:7px 10px; border:1px solid #D5CFC2; border-radius:8px; font-size:0.88rem; background:#FFFFFF;">
          <div style="display:grid; grid-template-columns:1fr 1fr; gap:6px;">
            <input type="text" name="med_dose" value="${row.dataset.dose.replace(/"/g, "&quot;")}" placeholder="Dose Label" style="padding:7px 10px; border:1px solid #D5CFC2; border-radius:8px; font-size:0.85rem; background:#FFFFFF;">
            <input type="text" name="med_time" value="${row.dataset.time.replace(/"/g, "&quot;")}" placeholder="Time (e.g. 08:00 AM)" style="padding:7px 10px; border:1px solid #D5CFC2; border-radius:8px; font-size:0.85rem; background:#FFFFFF;">
          </div>
          <input type="text" name="med_instructions" value="${row.dataset.instructions.replace(/"/g, "&quot;")}" placeholder="Instructions" style="padding:7px 10px; border:1px solid #D5CFC2; border-radius:8px; font-size:0.85rem; background:#FFFFFF;">
        `;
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
