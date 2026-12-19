(() => {
  "use strict";

  const searchInput = document.getElementById("search-input");
  const refreshBtn = document.getElementById("refresh-btn");
  const userCount = document.getElementById("user-count");
  const usersTbody = document.getElementById("users-tbody");
  const globalAlert = document.getElementById("global-alert");
  const logoutBtn = document.getElementById("logout-btn");
  const openAddBtn = document.getElementById("open-add-btn");

  const editBackdrop = document.getElementById("edit-backdrop");
  const editCloseBtn = document.getElementById("edit-close-btn");
  const editTitle = document.getElementById("edit-title");
  const editSubtitle = document.getElementById("edit-subtitle");
  const editAlert = document.getElementById("edit-alert");
  const editForm = document.getElementById("edit-form");
  const editMinRating = document.getElementById("edit-min-rating");
  const editDailyTarget = document.getElementById("edit-daily-target");
  const editReminderStart = document.getElementById("edit-reminder-start");
  const editReminderInterval = document.getElementById("edit-reminder-interval");
  const editFinalCall = document.getElementById("edit-final-call");
  const editCurrentStreak = document.getElementById("edit-current-streak");
  const editBuddyId = document.getElementById("edit-buddy-id");
  const editIsActive = document.getElementById("edit-is-active");
  const editCountRepeats = document.getElementById("edit-count-repeats");
  const editCountAttempts = document.getElementById("edit-count-attempts");
  const editMeta = document.getElementById("edit-meta");
  const saveUserBtn = document.getElementById("save-user-btn");
  const testMsgBtn = document.getElementById("test-msg-btn");
  const openDeleteBtn = document.getElementById("open-delete-btn");

  const addBackdrop = document.getElementById("add-backdrop");
  const addCloseBtn = document.getElementById("add-close-btn");
  const addCancelBtn = document.getElementById("add-cancel-btn");
  const addAlert = document.getElementById("add-alert");
  const addForm = document.getElementById("add-form");
  const addChatId = document.getElementById("add-chat-id");
  const addHandle = document.getElementById("add-handle");
  const createUserBtn = document.getElementById("create-user-btn");

  const deleteBackdrop = document.getElementById("delete-backdrop");
  const deleteCloseBtn = document.getElementById("delete-close-btn");
  const deleteCancelBtn = document.getElementById("delete-cancel-btn");
  const deleteWarning = document.getElementById("delete-warning");
  const deleteAlert = document.getElementById("delete-alert");
  const deleteForm = document.getElementById("delete-form");
  const deleteConfirmInput = document.getElementById("delete-confirm-input");
  const confirmDeleteBtn = document.getElementById("confirm-delete-btn");

  let selectedUser = null;
  let searchTimer = null;

  function showBanner(el, message, kind) {
    el.textContent = message;
    el.className = "alert " + (kind === "ok" ? "alert-ok" : "alert-error");
  }

  function hideBanner(el) {
    el.textContent = "";
    el.className = "alert hidden";
  }

  function populateTimeSelect(selectEl, startMinutes, endMinutes) {
    while (selectEl.firstChild) {
      selectEl.removeChild(selectEl.firstChild);
    }
    for (let m = startMinutes; m <= endMinutes; m += 30) {
      const hh = String(Math.floor(m / 60)).padStart(2, "0");
      const mm = String(m % 60).padStart(2, "0");
      const value = hh + ":" + mm;
      const opt = document.createElement("option");
      opt.value = value;
      opt.textContent = value;
      selectEl.appendChild(opt);
    }
  }

  function ensureSelectOption(selectEl, value) {
    for (let i = 0; i < selectEl.options.length; i += 1) {
      if (selectEl.options[i].value === value) {
        selectEl.value = value;
        return;
      }
    }
    const opt = document.createElement("option");
    opt.value = value;
    opt.textContent = value;
    selectEl.appendChild(opt);
    selectEl.value = value;
  }

  function formatTimestamp(isoStr) {
    if (!isoStr) {
      return "Never";
    }
    const cleaned = String(isoStr);
    const match = cleaned.match(/^(\d{4}-\d{2}-\d{2})T(\d{2}:\d{2})/);
    if (match) {
      return match[1] + " " + match[2];
    }
    return cleaned;
  }

  async function apiFetch(url, options) {
    const opts = Object.assign({ credentials: "same-origin" }, options || {});
    let resp;
    try {
      resp = await fetch(url, opts);
    } catch (_) {
      throw new Error("Network error. Please check your connection and try again.");
    }

    if (resp.status === 401) {
      window.location.assign("/admin?expired=1");
      throw new Error("Session expired.");
    }

    let data = null;
    try {
      data = await resp.json();
    } catch (_) {
      data = null;
    }

    if (!resp.ok) {
      const msg =
        (data && typeof data.error === "string" && data.error) ||
        (data && typeof data.detail === "string" && data.detail) ||
        "Request failed (HTTP " + String(resp.status) + ").";
      throw new Error(msg);
    }
    return data;
  }

  function makeBadge(label, className) {
    const span = document.createElement("span");
    span.className = "badge " + className;
    span.textContent = label;
    return span;
  }

  function renderEmptyRow(message) {
    while (usersTbody.firstChild) {
      usersTbody.removeChild(usersTbody.firstChild);
    }
    const tr = document.createElement("tr");
    const td = document.createElement("td");
    td.colSpan = 6;
    td.className = "empty-row";
    td.textContent = message;
    tr.appendChild(td);
    usersTbody.appendChild(tr);
  }

  function renderUsers(users) {
    while (usersTbody.firstChild) {
      usersTbody.removeChild(usersTbody.firstChild);
    }

    const total = Array.isArray(users) ? users.length : 0;
    userCount.textContent = String(total) + (total === 1 ? " user" : " users");

    if (total === 0) {
      renderEmptyRow("No users found.");
      return;
    }

    users.forEach((u) => {
      const tr = document.createElement("tr");
      tr.className = "user-row";
      tr.setAttribute("tabindex", "0");
      tr.setAttribute("role", "button");

      const tdHandle = document.createElement("td");
      tdHandle.className = "handle-cell";
      tdHandle.textContent = u.cf_handle || "(no handle)";

      const tdChat = document.createElement("td");
      tdChat.className = "mono";
      tdChat.textContent = String(u.telegram_chat_id);

      const tdActive = document.createElement("td");
      tdActive.appendChild(
        u.is_active ? makeBadge("Active", "badge-active") : makeBadge("Inactive", "badge-inactive")
      );

      const tdToday = document.createElement("td");
      if (u.today_status === "COMPLETED") {
        tdToday.appendChild(makeBadge("Completed today", "badge-completed"));
      } else {
        tdToday.appendChild(makeBadge("Pending", "badge-pending"));
      }

      const tdStreak = document.createElement("td");
      tdStreak.textContent = String(u.current_streak) + " (best " + String(u.longest_streak) + ")";

      const tdLast = document.createElement("td");
      tdLast.className = "mono";
      tdLast.textContent = formatTimestamp(u.last_solved_at);

      tr.appendChild(tdHandle);
      tr.appendChild(tdChat);
      tr.appendChild(tdActive);
      tr.appendChild(tdToday);
      tr.appendChild(tdStreak);
      tr.appendChild(tdLast);

      const openHandler = () => {
        openEditModal(u.telegram_chat_id);
      };
      tr.addEventListener("click", openHandler);
      tr.addEventListener("keydown", (e) => {
        if (e.key === "Enter" || e.key === " ") {
          e.preventDefault();
          openHandler();
        }
      });

      usersTbody.appendChild(tr);
    });
  }

  async function loadUsers() {
    hideBanner(globalAlert);
    const query = searchInput.value.trim();
    const url = query
      ? "/api/admin/users?search=" + encodeURIComponent(query)
      : "/api/admin/users";

    try {
      const data = await apiFetch(url);
      renderUsers(data && data.users ? data.users : []);
    } catch (err) {
      if (err.message !== "Session expired.") {
        showBanner(globalAlert, err.message, "error");
        renderEmptyRow("Could not load users.");
      }
    }
  }

  function fillEditForm(detail) {
    selectedUser = detail;
    editTitle.textContent = detail.cf_handle || "(no handle)";
    editSubtitle.textContent = "Chat ID: " + String(detail.telegram_chat_id);
    editMinRating.value = String(detail.min_rating);
    editDailyTarget.value = String(detail.daily_target);
    ensureSelectOption(editReminderStart, detail.reminder_start_time);
    ensureSelectOption(editReminderInterval, String(detail.reminder_interval_minutes));
    ensureSelectOption(editFinalCall, detail.final_call_time);
    editCurrentStreak.value = String(detail.current_streak);
    editBuddyId.value = detail.buddy_chat_id === null ? "" : String(detail.buddy_chat_id);
    editIsActive.checked = Boolean(detail.is_active);
    editCountRepeats.checked = Boolean(detail.count_repeats);
    editCountAttempts.checked = Boolean(detail.count_attempts);

    const todayText =
      "Today: " +
      String(detail.today_status) +
      " (" +
      String(detail.today_solved) +
      "/" +
      String(detail.daily_target) +
      ")";
    const solvedText = "Total solved: " + String(detail.total_solved);
    const bestText = "Longest streak: " + String(detail.longest_streak);
    const lastText = "Last solve: " + formatTimestamp(detail.last_solved_at);
    editMeta.textContent = [todayText, solvedText, bestText, lastText].join(" · ");
  }

  async function openEditModal(chatId) {
    hideBanner(editAlert);
    try {
      const detail = await apiFetch("/api/admin/users/" + encodeURIComponent(String(chatId)));
      fillEditForm(detail);
      editBackdrop.classList.remove("hidden");
      editMinRating.focus();
    } catch (err) {
      if (err.message !== "Session expired.") {
        showBanner(globalAlert, err.message, "error");
      }
    }
  }

  function closeEditModal() {
    editBackdrop.classList.add("hidden");
    selectedUser = null;
  }

  function openAddModal() {
    hideBanner(addAlert);
    addChatId.value = "";
    addHandle.value = "";
    addBackdrop.classList.remove("hidden");
    addChatId.focus();
  }

  function closeAddModal() {
    addBackdrop.classList.add("hidden");
  }

  function openDeleteModal() {
    if (!selectedUser) {
      return;
    }
    hideBanner(deleteAlert);
    const handle = selectedUser.cf_handle || "";
    deleteWarning.textContent =
      "This permanently deletes " +
      (handle || String(selectedUser.telegram_chat_id)) +
      " (chat ID " +
      String(selectedUser.telegram_chat_id) +
      ") along with all daily logs and solved problems.";
    deleteConfirmInput.value = "";
    confirmDeleteBtn.disabled = true;
    deleteBackdrop.classList.remove("hidden");
    deleteConfirmInput.focus();
  }

  function closeDeleteModal() {
    deleteBackdrop.classList.add("hidden");
  }

  function parseStrictInt(raw) {
    const trimmed = String(raw).trim();
    if (!/^-?\d+$/.test(trimmed)) {
      return null;
    }
    return Number.parseInt(trimmed, 10);
  }

  populateTimeSelect(editReminderStart, 5 * 60, 22 * 60);
  populateTimeSelect(editFinalCall, 12 * 60, 23 * 60 + 30);

  searchInput.addEventListener("input", () => {
    if (searchTimer !== null) {
      window.clearTimeout(searchTimer);
    }
    searchTimer = window.setTimeout(() => {
      loadUsers();
    }, 250);
  });

  refreshBtn.addEventListener("click", () => {
    loadUsers();
  });

  logoutBtn.addEventListener("click", async () => {
    try {
      await fetch("/admin/logout", {
        method: "POST",
        credentials: "same-origin",
      });
    } catch (_) {
      // Redirect to login even if logout request had a network hiccup.
    }
    window.location.assign("/admin");
  });

  openAddBtn.addEventListener("click", openAddModal);
  addCloseBtn.addEventListener("click", closeAddModal);
  addCancelBtn.addEventListener("click", closeAddModal);
  addBackdrop.addEventListener("click", (e) => {
    if (e.target === addBackdrop) closeAddModal();
  });

  editCloseBtn.addEventListener("click", closeEditModal);
  editBackdrop.addEventListener("click", (e) => {
    if (e.target === editBackdrop) closeEditModal();
  });

  openDeleteBtn.addEventListener("click", openDeleteModal);
  deleteCloseBtn.addEventListener("click", closeDeleteModal);
  deleteCancelBtn.addEventListener("click", closeDeleteModal);
  deleteBackdrop.addEventListener("click", (e) => {
    if (e.target === deleteBackdrop) closeDeleteModal();
  });

  deleteConfirmInput.addEventListener("input", () => {
    const expected = selectedUser && selectedUser.cf_handle ? selectedUser.cf_handle : "";
    confirmDeleteBtn.disabled = !expected || deleteConfirmInput.value !== expected;
  });

  editForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    if (!selectedUser) return;
    hideBanner(editAlert);

    const minRating = parseStrictInt(editMinRating.value);
    const dailyTarget = parseStrictInt(editDailyTarget.value);
    const intervalMins = parseStrictInt(editReminderInterval.value);
    const currentStreak = parseStrictInt(editCurrentStreak.value);
    const rawBuddy = editBuddyId.value.trim();
    const buddyId = rawBuddy === "" ? null : parseStrictInt(rawBuddy);

    if (minRating === null || dailyTarget === null || intervalMins === null || currentStreak === null) {
      showBanner(editAlert, "Rating, target, interval, and streak must be whole numbers.", "error");
      return;
    }
    if (rawBuddy !== "" && buddyId === null) {
      showBanner(editAlert, "Buddy chat ID must be a whole number or left blank.", "error");
      return;
    }

    const body = {
      min_rating: minRating,
      daily_target: dailyTarget,
      reminder_start_time: editReminderStart.value,
      reminder_interval_minutes: intervalMins,
      final_call_time: editFinalCall.value,
      buddy_chat_id: buddyId,
      is_active: editIsActive.checked,
      count_repeats: editCountRepeats.checked,
      count_attempts: editCountAttempts.checked,
      current_streak: currentStreak,
    };

    saveUserBtn.disabled = true;
    saveUserBtn.textContent = "Saving...";
    try {
      const updated = await apiFetch(
        "/api/admin/users/" + encodeURIComponent(String(selectedUser.telegram_chat_id)),
        {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(body),
        }
      );
      fillEditForm(updated);
      showBanner(editAlert, "Changes saved.", "ok");
      loadUsers();
    } catch (err) {
      if (err.message !== "Session expired.") {
        showBanner(editAlert, err.message, "error");
      }
    } finally {
      saveUserBtn.disabled = false;
      saveUserBtn.textContent = "Save";
    }
  });

  testMsgBtn.addEventListener("click", async () => {
    if (!selectedUser) return;
    hideBanner(editAlert);
    testMsgBtn.disabled = true;
    testMsgBtn.textContent = "Sending...";
    try {
      const res = await apiFetch(
        "/api/admin/users/" +
          encodeURIComponent(String(selectedUser.telegram_chat_id)) +
          "/test-message",
        { method: "POST" }
      );
      if (res && res.ok) {
        showBanner(editAlert, res.message || "Test message sent.", "ok");
      } else {
        showBanner(
          editAlert,
          (res && res.message) || "Could not deliver test message.",
          "error"
        );
        if (res && res.status === "forbidden") {
          editIsActive.checked = false;
          selectedUser.is_active = false;
          loadUsers();
        }
      }
    } catch (err) {
      if (err.message !== "Session expired.") {
        showBanner(editAlert, err.message, "error");
      }
    } finally {
      testMsgBtn.disabled = false;
      testMsgBtn.textContent = "Send test message";
    }
  });

  addForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    hideBanner(addAlert);

    const chatId = parseStrictInt(addChatId.value);
    const cfHandle = addHandle.value.trim();
    if (chatId === null || chatId <= 0) {
      showBanner(addAlert, "Telegram chat ID must be a positive whole number.", "error");
      return;
    }
    if (!cfHandle) {
      showBanner(addAlert, "Please enter a Codeforces handle.", "error");
      return;
    }

    createUserBtn.disabled = true;
    createUserBtn.textContent = "Creating...";
    try {
      await apiFetch("/api/admin/users", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ telegram_chat_id: chatId, cf_handle: cfHandle }),
      });
      closeAddModal();
      showBanner(globalAlert, "Added user " + cfHandle + ".", "ok");
      loadUsers();
    } catch (err) {
      if (err.message !== "Session expired.") {
        showBanner(addAlert, err.message, "error");
      }
    } finally {
      createUserBtn.disabled = false;
      createUserBtn.textContent = "Create user";
    }
  });

  deleteForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    if (!selectedUser) return;
    hideBanner(deleteAlert);

    const confirmText = deleteConfirmInput.value;
    confirmDeleteBtn.disabled = true;
    confirmDeleteBtn.textContent = "Deleting...";
    try {
      const res = await apiFetch(
        "/api/admin/users/" + encodeURIComponent(String(selectedUser.telegram_chat_id)),
        {
          method: "DELETE",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ confirm: confirmText }),
        }
      );
      closeDeleteModal();
      closeEditModal();
      showBanner(
        globalAlert,
        "Deleted " + String(res.cf_handle || res.telegram_chat_id) + ".",
        "ok"
      );
      loadUsers();
    } catch (err) {
      if (err.message !== "Session expired.") {
        showBanner(deleteAlert, err.message, "error");
      }
    } finally {
      confirmDeleteBtn.textContent = "Delete permanently";
      const expected = selectedUser && selectedUser.cf_handle ? selectedUser.cf_handle : "";
      confirmDeleteBtn.disabled = !expected || deleteConfirmInput.value !== expected;
    }
  });

  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      if (!deleteBackdrop.classList.contains("hidden")) {
        closeDeleteModal();
      } else if (!addBackdrop.classList.contains("hidden")) {
        closeAddModal();
      } else if (!editBackdrop.classList.contains("hidden")) {
        closeEditModal();
      }
    }
  });

  loadUsers();
})();
