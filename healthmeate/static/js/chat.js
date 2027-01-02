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
  const requestedCard = document.getElementById(location.hash.slice(1));
  if (requestedCard?.matches(".msg-row.bot-row") && chatMessages.contains(requestedCard)) {
    requestedCard.scrollIntoView({ block: "start" });
    requestedCard.querySelector(".manual-rx input[name=name]")?.focus({ preventScroll: true });
  } else {
    showLatest(false);
  }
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
      const userIdx = rows.findLastIndex(r => r.matches(".user-row"));
      if (userIdx === -1) throw new Error("Missing reply");
      const refreshed = rows.slice(0, userIdx);
      const sent = rows[userIdx];
      const replies = rows.slice(userIdx + 1);
      if (!replies.length || !replies.every(r => r.matches(".bot-row"))) throw new Error("Missing reply");
      const reply = replies[0];
      if (file && data?.status === "pending") {
        const medicines = new Set(data.schedule.map(item => item.name)).size;
        const count = data.schedule.length;
        reply.querySelector(".extracted-head h3").textContent =
          `Review ${count} reminder${count === 1 ? "" : "s"} for ${medicines} medicine${medicines === 1 ? "" : "s"}`;
      }
      formatMessages(fragment.content);
      chatMessages.querySelectorAll(".quick-options-card, .symptom-picker").forEach(card => card.remove());
      for (const card of refreshed) {
        chatMessages.querySelector('[data-id="' + card.dataset.id + '"]')?.replaceWith(card);
      }
      if (file) {
        outgoing.replaceWith(sent);
      } else {
        // Keep the animated node alive even when the server answers in milliseconds.
        outgoing.dataset.id = sent.dataset.id;
        outgoing.querySelector(".msg-time").textContent = sent.querySelector(".msg-time").textContent;
      }
      replies.forEach(node => node.classList.add("new-message"));
      typing.replaceWith(...replies);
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
    const presetBtn = event.target.closest(".manual-rx .rx-presets button[data-frequency]");
    if (presetBtn) {
      const form = presetBtn.closest(".manual-rx");
      const row = presetBtn.closest(".rx-edit-row");
      if (!form || !row) return;
      row.querySelectorAll(".rx-presets button[data-frequency]").forEach((btn) => {
        btn.setAttribute("aria-pressed", btn === presetBtn ? "true" : "false");
      });
      const freqInput = row.querySelector('input[name="frequency"]');
      if (freqInput) freqInput.value = presetBtn.dataset.frequency || "";
      setRowError(row, "frequency", "", row.querySelector(".rx-presets"));
      setRowError(row, "times", "");
      clearFormError(form);

      const timesWrap = row.querySelector(".rx-times");
      const rowIndex = [...form.querySelectorAll(".rx-edit-row")].indexOf(row);
      const slots = (presetBtn.dataset.times || "").split(",").map((s) => s.trim()).filter(Boolean);
      const labels = (presetBtn.dataset.frequency || "").split(/[,&]+/).map((s) => s.trim()).filter(Boolean);
      if (timesWrap) {
        timesWrap.replaceChildren();
        slots.forEach((clock, idx) => {
          const label = document.createElement("label");
          const slotLabel = labels[idx] ? `${labels[idx]} Time` : `Reminder Time ${idx + 1}`;
          label.textContent = slotLabel;
          const input = document.createElement("input");
          input.type = "time";
          input.name = `time_${rowIndex}`;
          input.value = clock;
          input.required = true;
          label.appendChild(input);
          timesWrap.appendChild(label);
        });
        timesWrap.hidden = slots.length === 0;
      }
      return;
    }

    const addBtn = event.target.closest(".manual-rx .rx-add");
    if (addBtn) {
      const form = addBtn.closest(".manual-rx");
      const rowsWrap = form?.querySelector(".manual-rows");
      const tpl = form?.querySelector(".rx-row-template");
      if (!form || !rowsWrap || !tpl) return;
      if (rowsWrap.querySelectorAll(".rx-edit-row").length >= 8) {
        setFormError(form, "You can add up to 8 medicines per prescription.");
        return;
      }
      clearFormError(form);
      const fragment = tpl.content.cloneNode(true);
      const newRow = fragment.querySelector(".rx-edit-row");
      const startInput = newRow?.querySelector('input[name="start_date"]');
      if (startInput) startInput.value = todayIsoDate();
      rowsWrap.appendChild(fragment);
      reindexManualRows(form);
      newRow?.querySelector('input[name="name"]')?.focus();
      return;
    }

    const removeBtn = event.target.closest(".manual-rx .rx-remove");
    if (removeBtn) {
      const form = removeBtn.closest(".manual-rx");
      const row = removeBtn.closest(".rx-edit-row");
      if (!form || !row) return;
      if (form.querySelectorAll(".rx-edit-row").length <= 1) return;
      row.remove();
      reindexManualRows(form);
      clearFormError(form);
      return;
    }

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

  function todayIsoDate() {
    const now = new Date();
    const y = now.getFullYear();
    const m = String(now.getMonth() + 1).padStart(2, "0");
    const d = String(now.getDate()).padStart(2, "0");
    return `${y}-${m}-${d}`;
  }

  function reindexManualRows(form) {
    form.querySelectorAll(".rx-edit-row").forEach((row, idx) => {
      const legend = row.querySelector("legend");
      if (legend) legend.textContent = `Medication ${idx + 1}`;
      row.querySelectorAll('.rx-times input[type="time"]').forEach((input) => {
        input.name = `time_${idx}`;
      });
    });
  }

  function setRowError(row, fieldKey, message, targetEl = null) {
    const errEl = row.querySelector(`.rx-field-error[data-error-for="${fieldKey}"]`);
    if (errEl) errEl.textContent = message;
    const control = targetEl || row.querySelector(`[name="${fieldKey}"]`);
    if (control) {
      control.classList.toggle("is-invalid", Boolean(message));
      if (message) {
        control.setAttribute("aria-invalid", "true");
      } else {
        control.removeAttribute("aria-invalid");
      }
    }
  }

  function setFormError(form, message) {
    const errEl = form.querySelector(".rx-error");
    if (errEl) errEl.textContent = message;
  }

  function clearFormError(form) {
    setFormError(form, "");
  }

  function validateManualForm(form) {
    let firstInvalid = null;
    const seenNames = new Set();
    const today = todayIsoDate();
    let valid = true;

    const flag = (row, fieldKey, message, focusEl, controlEl = null) => {
      valid = false;
      setRowError(row, fieldKey, message, controlEl);
      if (!firstInvalid && focusEl) firstInvalid = focusEl;
    };

    form.querySelectorAll(".rx-edit-row").forEach((row) => {
      const nameInput = row.querySelector('input[name="name"]');
      const dosageInput = row.querySelector('input[name="dosage"]');
      const freqInput = row.querySelector('input[name="frequency"]');
      const presetsGroup = row.querySelector(".rx-presets");
      const firstPresetBtn = row.querySelector(".rx-presets button");
      const timeInputs = [...row.querySelectorAll('.rx-times input[type="time"]')];
      const mealSelect = row.querySelector('select[name="meal_timing"]');
      const durationInput = row.querySelector('input[name="duration_days"]');
      const startInput = row.querySelector('input[name="start_date"]');
      const instrInput = row.querySelector('input[name="instructions"]');

      setRowError(row, "name", "");
      setRowError(row, "dosage", "");
      setRowError(row, "frequency", "", presetsGroup);
      setRowError(row, "times", "");
      setRowError(row, "duration_days", "");
      setRowError(row, "start_date", "");
      setRowError(row, "instructions", "");

      const medName = (nameInput?.value || "").trim();
      if (!medName) {
        flag(row, "name", "Please enter the medicine name (e.g., Amoxicillin).", nameInput);
      } else if (medName.length > 150) {
        flag(row, "name", "Medicine name must be 150 characters or fewer.", nameInput);
      } else if (seenNames.has(medName.toLowerCase())) {
        flag(row, "name", "This medicine is already listed above. Combine doses in one row.", nameInput);
      } else {
        seenNames.add(medName.toLowerCase());
      }

      const dosage = (dosageInput?.value || "").trim();
      if (!dosage) {
        flag(row, "dosage", "Please enter the dosage strength & form (e.g., 500 mg Tablet).", dosageInput);
      } else if (dosage.length > 80) {
        flag(row, "dosage", "Dosage strength & form must be 80 characters or fewer.", dosageInput);
      }

      const frequency = (freqInput?.value || "").trim();
      if (!frequency) {
        flag(row, "frequency", "Please select when to take this medicine.", firstPresetBtn, presetsGroup);
      } else if (!timeInputs.length || timeInputs.some((t) => !t.value)) {
        flag(row, "times", "Please enter a reminder time for each selected dose.", timeInputs.find((t) => !t.value) || firstPresetBtn);
      } else if (new Set(timeInputs.map((t) => t.value)).size !== timeInputs.length) {
        flag(row, "times", "Please choose a distinct time for each daily dose.", timeInputs[0]);
      }

      const rawDuration = (durationInput?.value || "").trim();
      const durationNum = /^\d+$/.test(rawDuration) ? Number(rawDuration) : NaN;
      if (!rawDuration || !Number.isInteger(durationNum) || durationNum < 1) {
        flag(row, "duration_days", "Please enter a valid number of days (minimum 1 day).", durationInput);
      } else if (durationNum > 90) {
        flag(row, "duration_days", "Treatment duration cannot exceed 90 days.", durationInput);
      } else if (durationInput) {
        durationInput.value = String(durationNum);
      }

      const startVal = (startInput?.value || "").trim();
      if (!startVal) {
        flag(row, "start_date", "Please choose a start date.", startInput);
      } else if (Number.isInteger(durationNum) && durationNum >= 1 && durationNum <= 90) {
        const [y, m, d] = startVal.split("-").map(Number);
        const endDate = new Date(y, m - 1, d + (durationNum - 1));
        const endIso = `${endDate.getFullYear()}-${String(endDate.getMonth() + 1).padStart(2, "0")}-${String(endDate.getDate()).padStart(2, "0")}`;
        if (endIso < today) {
          flag(row, "start_date", "This course has already ended. Check the start date or number of days.", startInput);
        }
      }

      const meal = (mealSelect?.value || "").trim();
      const instr = (instrInput?.value || "").trim();
      const combinedLen = (meal && instr) ? `${meal} · ${instr}`.length : (meal || instr).length;
      if (combinedLen > 200) {
        flag(row, "instructions", "Extra doctor instructions must be shorter.", instrInput);
      }
    });

    if (!valid) {
      setFormError(form, "Please fix the highlighted fields before saving your reminders.");
      firstInvalid?.focus();
    } else {
      clearFormError(form);
    }
    return valid;
  }

  chatMessages.addEventListener("input", (event) => {
    const target = event.target;
    const form = target.closest?.(".manual-rx");
    const row = target.closest?.(".rx-edit-row");
    if (!form || !row) return;
    if (target.matches('.rx-times input[type="time"]')) {
      setRowError(row, "times", "");
    } else if (target.name) {
      setRowError(row, target.name, "");
      if (target.name === "duration_days") setRowError(row, "start_date", "");
    }
    if (!form.querySelector(".rx-field-error:not(:empty)")) clearFormError(form);
  });

  chatMessages.addEventListener("submit", async (event) => {
    const manualForm = event.target.closest(".manual-rx");
    if (!manualForm) return;
    event.preventDefault();
    if (sending) return;
    reindexManualRows(manualForm);
    if (!validateManualForm(manualForm)) return;

    const submitBtn = manualForm.querySelector('button[type="submit"]');
    const originalLabel = submitBtn?.textContent || "Review schedule";
    if (submitBtn) {
      submitBtn.disabled = true;
      submitBtn.setAttribute("aria-busy", "true");
      submitBtn.textContent = "Preparing preview…";
    }
    try {
      const body = new FormData(manualForm);
      const response = await fetch(manualForm.action, {
        method: "POST",
        headers: {
          "X-Requested-With": "XMLHttpRequest",
          "X-CSRFToken": body.get("csrfmiddlewaretoken") || "",
        },
        body,
      });
      const data = await response.json().catch(() => null);
      if (response.ok && data?.redirect) {
        window.location.assign(data.redirect);
        return;
      }
      setFormError(manualForm, data?.error || "Could not prepare the preview. Please check your entries and try again.");
    } catch {
      setFormError(manualForm, "Network error while preparing the preview. Please try again.");
    } finally {
      if (submitBtn) {
        submitBtn.disabled = false;
        submitBtn.removeAttribute("aria-busy");
        submitBtn.textContent = originalLabel;
      }
    }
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
