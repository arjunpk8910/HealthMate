document.addEventListener("DOMContentLoaded", () => {
  const startScreen = document.getElementById("botStartScreen");
  const startForm = document.getElementById("startBotForm");
  const chatMessages = document.getElementById("chatMessages");
  const chatForm = document.getElementById("chatForm");
  const chatInput = document.getElementById("chatInput");
  const sendBtn = document.getElementById("sendChatBtn");
  const attachBtn = document.getElementById("attachBtn");
  const prescriptionForm = document.getElementById("prescriptionForm");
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
  function showLatest(smooth) {
    const last = chatMessages.lastElementChild;
    if (last?.querySelector(".assessment-card, .symptom-picker, .extracted-card") &&
        last.offsetHeight > chatMessages.clientHeight && !chatMessages.hidden) {
      last.scrollIntoView({ block: "start", behavior: smooth && !reducedMotion.matches ? "smooth" : "instant" });
    } else {
      scrollToBottom(smooth);
    }
  }
  showLatest(false);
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
  const dropZone = chatForm.closest(".bot-shell");
  const prescriptionWarning = document.getElementById("prescriptionWarning");
  const attachmentError = document.getElementById("attachmentError");
  function fileError(files) {
    if (files.length !== 1) return "Attach one prescription at a time.";
    if (!/\.(png|jpe?g|webp|pdf)$/i.test(files[0].name)) return "Choose a PNG, JPEG, WEBP or PDF file.";
    if (files[0].size > 10 * 1024 * 1024) return "Choose a file up to 10 MB.";
    return "";
  }

  // Prevent navigation anywhere on the bot page, but leave normal text drops alone.
  for (const type of ["dragover", "drop"]) {
    document.addEventListener(type, event => {
      const transfer = event.dataTransfer;
      if (!transfer || (!transfer.types.includes("Files") && !transfer.files.length)) return;
      event.preventDefault();
      const inside = dropZone.contains(event.target);
      dropZone.classList.toggle("drag-active", inside && type === "dragover");
      if (type === "dragover") {
        transfer.dropEffect = inside ? "copy" : "none";
        return;
      }
      if (!inside) return;
      const files = event.dataTransfer.files;
      attachmentError.textContent = fileError(files);
      if (attachmentError.textContent) return;
      if (chatForm.hidden) startForm.requestSubmit();
      fileInput.files = files;
      fileInput.dispatchEvent(new Event("change", { bubbles: true }));
    });
  }
  dropZone.addEventListener("dragleave", event => {
    if (!dropZone.contains(event.relatedTarget)) dropZone.classList.remove("drag-active");
  });

  fileInput.addEventListener("change", () => {
    const files = fileInput.files;
    attachmentError.textContent = files.length ? fileError(files) : "";
    if (attachmentError.textContent) fileInput.value = "";
    const file = fileInput.files[0];
    fileChip.textContent = file ? file.name : "";
    fileChipWrap.hidden = !file;
    prescriptionWarning.hidden = !file;
    chatInput.focus();
  });

  clearFileBtn.addEventListener("click", () => {
    fileInput.value = "";
    fileInput.dispatchEvent(new Event("change"));
  });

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
    if (chip.matches(".js-quick-upload")) return triggerFilePicker();
    sendMessage(chip.dataset.prompt, { quick: true });
  });

  chatMessages.addEventListener("submit", event => {
    const button = event.submitter;
    if (button?.name !== "preview_id") return;
    if (sending || button.getAttribute("aria-busy") === "true") {
      event.preventDefault();
      return;
    }
    // Keep the submitter enabled so the browser sends its preview ID.
    button.setAttribute("aria-busy", "true");
    button.textContent = "Saving…";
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
    const form = file ? prescriptionForm : chatForm;
    const body = new FormData(form);
    body.set("prompt", prompt);
    symptoms.forEach(value => body.append("symptoms", value));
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
      const response = await fetch(form.action, {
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
        if (file && response.headers.get("Content-Type")?.includes("application/json")) {
          typing.textContent = (await response.json()).error;
        } else if ([400, 503].includes(response.status) && response.headers.get("Content-Type")?.startsWith("text/plain")) {
          typing.textContent = await response.text();
        }
        throw new Error("Chat unavailable");
      }
      const fragment = document.createElement("template");
      const structured = response.headers.get("Content-Type")?.includes("application/json");
      const data = structured ? await response.json() : null;
      fragment.innerHTML = data ? data.html : await response.text();
      const rows = [...fragment.content.querySelectorAll(".msg-row")];
      const reply = rows.pop();
      const sent = rows.pop();
      if (!sent?.matches(".user-row") || !reply?.matches(".bot-row")) throw new Error("Missing reply");
      if (file && data?.status === "pending") {
        const medicines = new Set(data.schedule.map(item => item.name)).size;
        const count = data.schedule.length;
        reply.querySelector(".extracted-head h3").textContent =
          `Review ${count} reminder${count === 1 ? "" : "s"} for ${medicines} medicine${medicines === 1 ? "" : "s"}`;
      }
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
        prescriptionWarning.hidden = true;
        fileChip.textContent = "";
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
      showLatest(true);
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
    editRxRows.replaceChildren(payloadContainer.content.cloneNode(true));
    editRxModal.querySelector(".modal-card").scrollTop = 0;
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
