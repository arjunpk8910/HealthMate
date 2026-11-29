document.addEventListener("DOMContentLoaded", () => {
  const chatMessages = document.getElementById("chatMessages");
  const chatForm = document.getElementById("chatForm");
  const chatInput = document.getElementById("chatInput");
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

  if (chatMessages) {
    chatMessages.scrollTop = chatMessages.scrollHeight;
  }

  const triggerFilePicker = () => {
    if (fileInput) fileInput.click();
  };

  if (attachBtn) attachBtn.addEventListener("click", triggerFilePicker);
  if (quickUploadBtn) quickUploadBtn.addEventListener("click", triggerFilePicker);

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
        chatForm.submit();
      }
    });
  });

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
        block.style.cssText = "padding:10px; border:1px solid #e2e8f0; border-radius:10px; display:flex; flex-direction:column; gap:6px;";
        block.innerHTML = `
          <input type="text" name="med_name" value="${row.dataset.name.replace(/"/g, "&quot;")}" placeholder="Medicine Name" required style="padding:7px 10px; border:1px solid #cbd5e1; border-radius:8px; font-size:0.88rem;">
          <div style="display:grid; grid-template-columns:1fr 1fr; gap:6px;">
            <input type="text" name="med_dose" value="${row.dataset.dose.replace(/"/g, "&quot;")}" placeholder="Dose Label" style="padding:7px 10px; border:1px solid #cbd5e1; border-radius:8px; font-size:0.85rem;">
            <input type="text" name="med_time" value="${row.dataset.time.replace(/"/g, "&quot;")}" placeholder="Time (e.g. 08:00 AM)" style="padding:7px 10px; border:1px solid #cbd5e1; border-radius:8px; font-size:0.85rem;">
          </div>
          <input type="text" name="med_instructions" value="${row.dataset.instructions.replace(/"/g, "&quot;")}" placeholder="Instructions" style="padding:7px 10px; border:1px solid #cbd5e1; border-radius:8px; font-size:0.85rem;">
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
