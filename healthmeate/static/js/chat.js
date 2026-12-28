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

  const formatMessages = (root) => root.querySelectorAll(".js-format-bot").forEach((el) => {
    const raw = el.textContent || "";
    const formatted = escapeHtml(raw)
      .replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>")
      .replace(/\*(.+?)\*/g, "<em>$1</em>")
      .replace(/\n/g, "<br>");
    el.innerHTML = formatted;
  });

  formatMessages(chatMessages);
  const reducedMotion = matchMedia("(prefers-reduced-motion: reduce)");
  const scrollToBottom = (smooth = true) => {
    if (chatMessages && !chatMessages.hidden) {
      chatMessages.scrollTo({
        top: chatMessages.scrollHeight,
        behavior: smooth && !reducedMotion.matches ? "smooth" : "instant",
      });
    }
  };
  scrollToBottom(false);
  let starting;

  // Start Screen -> reveal quick options & composer cleanly
  if (startForm && startScreen && chatMessages && chatForm) {
    startForm.addEventListener("submit", (e) => {
      e.preventDefault();
      const csrfInput = startForm.querySelector('input[name="csrfmiddlewaretoken"]');
      const csrfToken = csrfInput ? csrfInput.value : "";

      starting = fetch(startForm.action, {
        method: "POST",
        headers: {
          "X-CSRFToken": csrfToken,
          "X-Requested-With": "XMLHttpRequest",
        },
      }).then(response => response.ok && !response.redirected).catch(() => false);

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

  let sending = false;
  const checkedSymptoms = (picker) => picker
    ? Array.from(picker.querySelectorAll('input[type="checkbox"]:checked'), input => input.value)
    : [];
  const updateAnalyzeButton = (picker) => {
    picker.querySelector(".js-analyze").disabled = sending || checkedSymptoms(picker).length === 0;
  };
  chatMessages.querySelectorAll(".symptom-picker").forEach(updateAnalyzeButton);
  chatMessages.addEventListener("change", (event) => {
    if (!event.target.matches('.symptom-picker input[type="checkbox"]')) return;
    updateAnalyzeButton(event.target.closest(".symptom-picker"));
  });
  chatMessages.addEventListener("click", (event) => {
    const analyze = event.target.closest(".js-analyze");
    if (analyze) {
      const symptoms = checkedSymptoms(analyze.closest(".symptom-picker"));
      if (symptoms.length) sendMessage(chatInput.value.trim(), { symptoms });
      return;
    }
    const chip = event.target.closest(".js-quick-prompt");
    if (!chip || sending) return;
    sendMessage(chip.dataset.prompt, { quick: true });
    if (chip.matches(".js-quick-upload")) triggerFilePicker();
  });

  chatForm.addEventListener("submit", (event) => {
    event.preventDefault();
    const symptoms = fileInput.files.length ? [] : checkedSymptoms(chatMessages.querySelector(".symptom-picker"));
    sendMessage(chatInput.value.trim(), { symptoms });
  });

  async function sendMessage(prompt, { quick = false, symptoms = [] } = {}) {
    const file = !quick && !symptoms.length && fileInput.files[0];
    if (sending || (!prompt && !file && !symptoms.length)) return;
    sending = true;
    const body = new FormData(chatForm);
    body.set("prompt", prompt);
    symptoms.forEach(value => body.append("symptoms", value));
    if (!file) body.delete("prescription_file");
    if (!quick) chatInput.value = "";
    sendBtn.disabled = true;
    document.querySelector(".reset-chat-btn").disabled = true;
    const controls = chatMessages.querySelectorAll("button:enabled, .symptom-picker input:enabled");
    controls.forEach(btn => btn.disabled = true);
    const outgoing = document.getElementById("pendingMessage").content.firstElementChild.cloneNode(true);
    outgoing.querySelector(".user-bubble").textContent = [symptoms.join(", "), prompt, file && file.name].filter(Boolean).join("\n");
    outgoing.querySelector(".msg-time").textContent = new Date().toLocaleTimeString([], {
      hour: "numeric", minute: "2-digit",
    });
    const typing = document.getElementById("typingMessage").content.firstElementChild.cloneNode(true);
    chatMessages.append(outgoing, typing);
    // Keep the composer reachable after the active quick reply disappears.
    if (quick) chatInput.focus({ preventScroll: true });
    scrollToBottom();
    try {
      if (starting && !(await starting)) {
        location.reload();
        return;
      }
      const response = await fetch(chatForm.action, {
        method: "POST",
        headers: {
          "X-Requested-With": "XMLHttpRequest",
          "X-CSRFToken": body.get("csrfmiddlewaretoken"),
        },
        body,
      });
      if (response.status === 204) {
        location.reload();
        return;
      }
      if (!response.ok || response.redirected) {
        if (response.status === 400 && response.headers.get("Content-Type")?.startsWith("text/plain")) {
          typing.textContent = await response.text();
        }
        throw new Error("Chat unavailable");
      }
      const fragment = document.createElement("template");
      const structured = response.headers.get("Content-Type")?.includes("application/json");
      fragment.innerHTML = structured ? (await response.json()).html : await response.text();
      const rows = [...fragment.content.querySelectorAll(".msg-row")];
      const reply = rows.pop();
      const sent = rows.pop();
      if (!sent?.matches(".user-row") || !reply?.matches(".bot-row")) throw new Error("Missing reply");
      formatMessages(fragment.content);
      chatMessages.querySelectorAll(".quick-options-card, .symptom-picker").forEach(card => card.remove());
      for (const card of rows) {
        chatMessages.querySelector('[data-id="' + card.dataset.id + '"]')?.replaceWith(card);
      }
      if (file) {
        outgoing.replaceWith(sent);
      } else {
        // Keep the animated node alive even when the server answers in milliseconds.
        outgoing.dataset.id = sent.dataset.id;
        outgoing.querySelector(".msg-time").textContent = sent.querySelector(".msg-time").textContent;
      }
      reply.classList.add("new-message");
      typing.replaceWith(reply);
      if (file && fileInput.files[0] === file) {
        fileInput.value = "";
        fileChipWrap.hidden = true;
      }
    } catch {
      outgoing.remove();
      typing.className = "bot-bubble";
      typing.textContent = typing.textContent.trim() ||
        "I couldn’t confirm this message. Refresh to check the conversation before retrying.";
      if (!chatInput.value) chatInput.value = prompt;
    } finally {
      sending = false;
      sendBtn.disabled = false;
      document.querySelector(".reset-chat-btn").disabled = false;
      controls.forEach(btn => btn.disabled = false);
      chatMessages.querySelectorAll(".symptom-picker").forEach(updateAnalyzeButton);
      const last = chatMessages.lastElementChild;
      if (last.querySelector(".assessment-card, .symptom-picker") && last.offsetHeight > chatMessages.clientHeight) {
        last.scrollIntoView({ block: "start", behavior: reducedMotion.matches ? "instant" : "smooth" });
      } else {
        scrollToBottom();
      }
    }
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
        lastQuick.scrollIntoView({ behavior: reducedMotion.matches ? "instant" : "smooth", block: "nearest" });
      }
      chatInput.focus();
    });
  }

  chatMessages.addEventListener("click", (event) => {
    const btn = event.target.closest(".js-open-edit-rx");
    if (!btn) return;
    const msgId = btn.dataset.msgId;
    const payloadContainer = document.getElementById(`rx-payload-${msgId}`);
    if (!editRxModal || !editRxMsgId || !editRxRows || !payloadContainer) return;

    editRxMsgId.value = msgId;
    editRxRows.innerHTML = "";
    const rows = payloadContainer.querySelectorAll(".rx-payload-row");
    rows.forEach((row) => {
      const block = document.createElement("div");
      block.style.cssText =
        "padding:10px; border:1px solid var(--line); border-radius:10px; display:flex; flex-direction:column; gap:6px; background:var(--page);";

      const nameInput = document.createElement("input");
      nameInput.type = "text";
      nameInput.name = "med_name";
      nameInput.placeholder = "Medicine Name";
      nameInput.required = true;
      nameInput.value = row.dataset.name || "";
      nameInput.style.cssText =
        "padding:7px 10px; border:1px solid var(--field-line); border-radius:8px; font-size:0.88rem; background:var(--surface); width:100%;";

      const grid = document.createElement("div");
      grid.style.cssText = "display:grid; grid-template-columns:1fr 1fr; gap:6px;";

      const doseInput = document.createElement("input");
      doseInput.type = "text";
      doseInput.name = "med_dose";
      doseInput.placeholder = "Dose / Strength";
      doseInput.value = row.dataset.dose || "";
      doseInput.style.cssText =
        "padding:7px 10px; border:1px solid var(--field-line); border-radius:8px; font-size:0.85rem; background:var(--surface); min-width:0;";

      const timeInput = document.createElement("input");
      timeInput.type = "text";
      timeInput.name = "med_time";
      timeInput.placeholder = "Time (e.g. 08:00 AM)";
      timeInput.value = row.dataset.time || "";
      timeInput.style.cssText =
        "padding:7px 10px; border:1px solid var(--field-line); border-radius:8px; font-size:0.85rem; background:var(--surface); min-width:0;";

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
        "padding:7px 10px; border:1px solid var(--field-line); border-radius:8px; font-size:0.85rem; background:var(--surface); min-width:0;";

      const durInput = document.createElement("input");
      durInput.type = "number";
      durInput.name = "med_duration";
      durInput.min = "1";
      durInput.max = "90";
      durInput.placeholder = "Days";
      durInput.title = "Duration in days";
      durInput.value = row.dataset.duration || "7";
      durInput.style.cssText =
        "padding:7px 10px; border:1px solid var(--field-line); border-radius:8px; font-size:0.85rem; background:var(--surface); min-width:0;";

      bottomGrid.appendChild(instrInput);
      bottomGrid.appendChild(durInput);

      block.appendChild(nameInput);
      block.appendChild(grid);
      block.appendChild(bottomGrid);
      editRxRows.appendChild(block);
    });

    editRxModal.classList.add("open");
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
