(() => {
  "use strict";

  const searchInput = document.getElementById("search-input");
  const clearSearchBtn = document.getElementById("clear-search-btn");
  const refreshBtn = document.getElementById("refresh-btn");
  const userCount = document.getElementById("user-count");
  const statTotal = document.getElementById("stat-total");
  const statActive = document.getElementById("stat-active");
  const statDone = document.getElementById("stat-done");
  const sysLastTick = document.getElementById("sys-last-tick");
  const sysCfFailures = document.getElementById("sys-cf-failures");
  const sysLastAlert = document.getElementById("sys-last-alert");
  const sysCircuitBreaker = document.getElementById("sys-circuit-breaker");
  const sysRolloverPending = document.getElementById("sys-rollover-pending");
  const usersTbody = document.getElementById("users-tbody");
  const globalAlert = document.getElementById("global-alert");
  const toastEl = document.getElementById("toast");
  const logoutBtn = document.getElementById("logout-btn");
  const openAddBtn = document.getElementById("open-add-btn");
  const sortButtons = Array.from(document.querySelectorAll(".sort-btn"));

  const editBackdrop = document.getElementById("edit-backdrop");
  const editCloseBtn = document.getElementById("edit-close-btn");
  const editTitle = document.getElementById("edit-title");
  const editSubtitle = document.getElementById("edit-subtitle");
  const editMetaCard = document.getElementById("edit-meta-card");
  const editAlert = document.getElementById("edit-alert");
  const editForm = document.getElementById("edit-form");
  const editMinRating = document.getElementById("edit-min-rating");
  const editDailyTarget = document.getElementById("edit-daily-target");
  const editReminderStart = document.getElementById("edit-reminder-start");
  const editReminderInterval = document.getElementById("edit-reminder-interval");
  const editFinalCall = document.getElementById("edit-final-call");
  const editCurrentStreak = document.getElementById("edit-current-streak");
  const editLongestStreak = document.getElementById("edit-longest-streak");
  const editBuddyId = document.getElementById("edit-buddy-id");
  const editIsActive = document.getElementById("edit-is-active");
  const editCountRepeats = document.getElementById("edit-count-repeats");
  const editCountAttempts = document.getElementById("edit-count-attempts");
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

  const fieldErrorEls = {
    current_streak: [editCurrentStreak, document.getElementById("err-current-streak")],
    longest_streak: [editLongestStreak, document.getElementById("err-longest-streak")],
    daily_target: [editDailyTarget, document.getElementById("err-daily-target")],
    min_rating: [editMinRating, document.getElementById("err-min-rating")],
    reminder_start_time: [editReminderStart, document.getElementById("err-reminder-start")],
    final_call_time: [editFinalCall, document.getElementById("err-final-call")],
    buddy_chat_id: [editBuddyId, document.getElementById("err-buddy-id")],
  };

  let allUsers = [];
  let selectedUser = null;
  let searchTimer = null;
  let toastTimer = null;
  let sortKey = "telegram_chat_id";
  let sortDir = "asc";

  function showBanner(el, message, kind) {
    el.textContent = message;
    el.className = "alert " + (kind === "ok" ? "alert-ok" : "alert-error");
  }

  function hideBanner(el) {
    el.textContent = "";
    el.className = "alert hidden";
  }

  function showToast(message) {
    toastEl.textContent = message;
    toastEl.classList.remove("hidden");
    if (toastTimer !== null) {
      window.clearTimeout(toastTimer);
    }
    toastTimer = window.setTimeout(() => {
      toastEl.classList.add("hidden");
      toastTimer = null;
    }, 3200);
  }

  function clearFieldErrors() {
    Object.keys(fieldErrorEls).forEach((key) => {
      const pair = fieldErrorEls[key];
      if (!pair) return;
      const [inputEl, msgEl] = pair;
      if (inputEl) inputEl.classList.remove("input-error");
      if (msgEl) {
        msgEl.textContent = "";
        msgEl.classList.add("hidden");
      }
    });
  }

  function setFieldError(key, message) {
    const pair = fieldErrorEls[key];
    if (!pair) return;
    const [inputEl, msgEl] = pair;
    if (inputEl) inputEl.classList.add("input-error");
    if (msgEl) {
      msgEl.textContent = message;
      msgEl.classList.remove("hidden");
    }
  }

  function formatMinutes12h(totalMinutes) {
    const hh24 = Math.floor(totalMinutes / 60);
    const mm = totalMinutes % 60;
    const period = hh24 < 12 ? "AM" : "PM";
    const hh12 = hh24 % 12 === 0 ? 12 : hh24 % 12;
    return String(hh12) + ":" + String(mm).padStart(2, "0") + " " + period + " IST";
  }

  function parseHhmmToMinutes(hhmm) {
    const match = String(hhmm).match(/^(\d{2}):(\d{2})$/);
    if (!match) return null;
    return Number.parseInt(match[1], 10) * 60 + Number.parseInt(match[2], 10);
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
      opt.textContent = formatMinutes12h(m);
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
    const mins = parseHhmmToMinutes(value);
    opt.textContent = mins !== null ? formatMinutes12h(mins) : value;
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
      return match[1] + " " + match[2] + " IST";
    }
    return cleaned;
  }

  function parseStrictInt(raw) {
    const trimmed = String(raw).trim();
    if (!/^-?\d+$/.test(trimmed)) {
      return null;
    }
    return Number.parseInt(trimmed, 10);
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

  function updateSummary(users) {
    const list = Array.isArray(users) ? users : [];
    const activeCount = list.filter((u) => Boolean(u.is_active)).length;
    const doneCount = list.filter((u) => u.today_status === "COMPLETED").length;
    statTotal.textContent = String(list.length);
    statActive.textContent = String(activeCount);
    statDone.textContent = String(doneCount);
    userCount.textContent = String(list.length) + (list.length === 1 ? " user" : " users");
  }

  function compareUsers(a, b) {
    const mult = sortDir === "asc" ? 1 : -1;
    let va = a[sortKey];
    let vb = b[sortKey];

    if (sortKey === "cf_handle" || sortKey === "today_status") {
      va = String(va || "").toLowerCase();
      vb = String(vb || "").toLowerCase();
      if (va < vb) return -1 * mult;
      if (va > vb) return 1 * mult;
      return 0;
    }

    if (sortKey === "last_solved_at") {
      const ta = va ? Date.parse(String(va)) : 0;
      const tb = vb ? Date.parse(String(vb)) : 0;
      return (ta - tb) * mult;
    }

    if (sortKey === "is_active") {
      return ((va ? 1 : 0) - (vb ? 1 : 0)) * mult;
    }

    const na = Number(va || 0);
    const nb = Number(vb || 0);
    return (na - nb) * mult;
  }

  function updateSortHeaders() {
    sortButtons.forEach((btn) => {
      const key = btn.getAttribute("data-sort");
      const th = btn.closest("th");
      const ind = btn.querySelector(".sort-ind");
      if (key === sortKey) {
        btn.classList.add("is-active");
        if (th) th.setAttribute("aria-sort", sortDir === "asc" ? "ascending" : "descending");
        if (ind) ind.textContent = sortDir === "asc" ? "▲" : "▼";
      } else {
        btn.classList.remove("is-active");
        if (th) th.setAttribute("aria-sort", "none");
        if (ind) ind.textContent = "↕";
      }
    });
  }

  function renderUsers(users) {
    updateSummary(users);
    while (usersTbody.firstChild) {
      usersTbody.removeChild(usersTbody.firstChild);
    }

    const total = Array.isArray(users) ? users.length : 0;
    if (total === 0) {
      renderEmptyRow("No users found.");
      return;
    }

    const sorted = users.slice().sort(compareUsers);
    sorted.forEach((u) => {
      const tr = document.createElement("tr");
      tr.className = "user-row";
      tr.setAttribute("tabindex", "0");
      tr.setAttribute("role", "button");

      const tdHandle = document.createElement("td");
      tdHandle.className = "handle-cell";
      tdHandle.setAttribute("data-label", "Handle");
      tdHandle.textContent = u.cf_handle || "(no handle)";

      const tdChat = document.createElement("td");
      tdChat.className = "mono";
      tdChat.setAttribute("data-label", "Chat ID");
      tdChat.textContent = String(u.telegram_chat_id);

      const tdStreak = document.createElement("td");
      tdStreak.setAttribute("data-label", "Streak");
      const curSpan = document.createElement("span");
      curSpan.className = "streak-primary";
      curSpan.textContent = String(u.current_streak) + "d";
      const bestSpan = document.createElement("span");
      bestSpan.className = "streak-best";
      bestSpan.textContent = "(best " + String(u.longest_streak) + ")";
      tdStreak.appendChild(curSpan);
      tdStreak.appendChild(bestSpan);

      const tdActive = document.createElement("td");
      tdActive.setAttribute("data-label", "Status");
      tdActive.appendChild(
        u.is_active ? makeBadge("Active", "badge-active") : makeBadge("Inactive", "badge-inactive")
      );

      const tdToday = document.createElement("td");
      tdToday.setAttribute("data-label", "Today");
      if (u.today_status === "COMPLETED") {
        tdToday.appendChild(makeBadge("Completed today", "badge-completed"));
      } else {
        tdToday.appendChild(makeBadge("Pending", "badge-pending"));
      }

      const tdLast = document.createElement("td");
      tdLast.className = "mono";
      tdLast.setAttribute("data-label", "Last activity");
      tdLast.textContent = formatTimestamp(u.last_solved_at);

      tr.appendChild(tdHandle);
      tr.appendChild(tdChat);
      tr.appendChild(tdStreak);
      tr.appendChild(tdActive);
      tr.appendChild(tdToday);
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
    clearSearchBtn.classList.toggle("hidden", !query);
    const url = query
      ? "/api/admin/users?search=" + encodeURIComponent(query)
      : "/api/admin/users";

    try {
      const data = await apiFetch(url);
      allUsers = data && Array.isArray(data.users) ? data.users : [];
      renderUsers(allUsers);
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
    editLongestStreak.value = String(detail.longest_streak);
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
    const lastText = "Last solve: " + formatTimestamp(detail.last_solved_at);
    editMetaCard.textContent = [todayText, solvedText, lastText].join(" · ");
  }

  async function openEditModal(chatId) {
    hideBanner(editAlert);
    clearFieldErrors();
    try {
      const detail = await apiFetch("/api/admin/users/" + encodeURIComponent(String(chatId)));
      fillEditForm(detail);
      editBackdrop.classList.remove("hidden");
      editCurrentStreak.focus();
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
    if (!selectedUser) return;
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

  populateTimeSelect(editReminderStart, 5 * 60, 22 * 60);
  populateTimeSelect(editFinalCall, 12 * 60, 23 * 60 + 30);
  updateSortHeaders();

  sortButtons.forEach((btn) => {
    btn.addEventListener("click", () => {
      const key = btn.getAttribute("data-sort");
      if (!key) return;
      if (sortKey === key) {
        sortDir = sortDir === "asc" ? "desc" : "asc";
      } else {
        sortKey = key;
        sortDir = key === "current_streak" || key === "last_solved_at" ? "desc" : "asc";
      }
      updateSortHeaders();
      renderUsers(allUsers);
    });
  });

  searchInput.addEventListener("input", () => {
    clearSearchBtn.classList.toggle("hidden", !searchInput.value.trim());
    if (searchTimer !== null) {
      window.clearTimeout(searchTimer);
    }
    searchTimer = window.setTimeout(() => {
      loadUsers();
    }, 220);
  });

  clearSearchBtn.addEventListener("click", () => {
    searchInput.value = "";
    clearSearchBtn.classList.add("hidden");
    searchInput.focus();
    loadUsers();
  });

  async function loadSystemStatus() {
    if (!sysLastTick || !sysCfFailures || !sysLastAlert) return;
    try {
      const s = await apiFetch("/api/admin/status");
      if (!s) return;
      const tickLabel = String(s.last_successful_tick_ist || "Never");
      const mins = typeof s.minutes_since_last_tick === "number"
        ? " (" + String(s.minutes_since_last_tick) + "m ago)"
        : "";
      sysLastTick.textContent = tickLabel + mins;

      const cfFails = Number(s.consecutive_cf_failures || 0);
      sysCfFailures.textContent = String(cfFails);
      sysCfFailures.classList.toggle("status-warn", cfFails >= 3);

      if (s.last_alert_type) {
        sysLastAlert.textContent =
          String(s.last_alert_type) + " · " + String(s.last_alert_ist || "");
      } else {
        sysLastAlert.textContent = "None";
      }

      if (sysCircuitBreaker) {
        const cbOpen = Boolean(s.cf_circuit_open);
        const unreachSince = s.cf_unreachable_since_ist ? String(s.cf_unreachable_since_ist) : "";
        if (cbOpen && unreachSince) {
          sysCircuitBreaker.textContent =
            "Codeforces unreachable since " + unreachSince +
            " (open until " + String(s.cf_circuit_open_until_ist || "") +
            ", " + String(s.cf_circuit_minutes_left || 0) + "m left)";
        } else if (cbOpen) {
          sysCircuitBreaker.textContent =
            "Open until " + String(s.cf_circuit_open_until_ist || "") +
            " (" + String(s.cf_circuit_minutes_left || 0) + "m left)";
        } else if (unreachSince) {
          sysCircuitBreaker.textContent = "Codeforces unreachable since " + unreachSince;
        } else {
          sysCircuitBreaker.textContent = "Closed";
        }
        sysCircuitBreaker.classList.toggle("status-warn", cbOpen || Boolean(unreachSince));
      }

      if (sysRolloverPending) {
        const pending = Number(s.rollover_pending_count || 0);
        sysRolloverPending.textContent =
          pending > 0 ? String(pending) + " user(s) pending" : "0";
        sysRolloverPending.classList.toggle("status-warn", pending > 0);
      }
    } catch (_) {
      sysLastTick.textContent = "Unavailable";
      sysCfFailures.textContent = "—";
      sysLastAlert.textContent = "—";
      if (sysCircuitBreaker) sysCircuitBreaker.textContent = "—";
      if (sysRolloverPending) sysRolloverPending.textContent = "—";
    }
  }

  refreshBtn.addEventListener("click", () => {
    loadUsers();
    loadSystemStatus();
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
    clearFieldErrors();

    const minRating = parseStrictInt(editMinRating.value);
    const dailyTarget = parseStrictInt(editDailyTarget.value);
    const intervalMins = parseStrictInt(editReminderInterval.value);
    const currentStreak = parseStrictInt(editCurrentStreak.value);
    const longestStreak = parseStrictInt(editLongestStreak.value);
    const rawBuddy = editBuddyId.value.trim();
    const buddyId = rawBuddy === "" ? null : parseStrictInt(rawBuddy);

    let hasError = false;
    if (currentStreak === null || currentStreak < 0 || currentStreak > 10000) {
      setFieldError("current_streak", "Enter a whole number between 0 and 10000.");
      hasError = true;
    }
    if (longestStreak === null || longestStreak < 0 || longestStreak > 10000) {
      setFieldError("longest_streak", "Enter a whole number between 0 and 10000.");
      hasError = true;
    }
    if (dailyTarget === null || dailyTarget < 1 || dailyTarget > 10) {
      setFieldError("daily_target", "Enter a whole number between 1 and 10.");
      hasError = true;
    }
    if (minRating === null || (minRating !== 0 && (minRating < 800 || minRating > 3500))) {
      setFieldError("min_rating", "Use 0 (no minimum) or a rating from 800 to 3500.");
      hasError = true;
    }
    if (intervalMins === null) {
      hasError = true;
    }
    const startMins = parseHhmmToMinutes(editReminderStart.value);
    const finalMins = parseHhmmToMinutes(editFinalCall.value);
    if (startMins !== null && finalMins !== null && startMins > finalMins - 30) {
      setFieldError("final_call_time", "Final call must be at least 30 minutes after reminder start.");
      hasError = true;
    }
    if (rawBuddy !== "" && (buddyId === null || buddyId === 0)) {
      setFieldError("buddy_chat_id", "Enter a valid non-zero chat ID or leave blank.");
      hasError = true;
    }
    if (buddyId !== null && buddyId === selectedUser.telegram_chat_id) {
      setFieldError("buddy_chat_id", "Buddy chat ID cannot match this user's own chat ID.");
      hasError = true;
    }

    if (hasError) {
      showBanner(editAlert, "Please fix the highlighted fields below.", "error");
      return;
    }

    const willRaiseLongest = currentStreak > longestStreak;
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
      longest_streak: longestStreak,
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
      const savedMsg = willRaiseLongest
        ? "Changes saved. Longest streak was raised to match current streak."
        : "Changes saved.";
      showBanner(editAlert, savedMsg, "ok");
      showToast(savedMsg);
      loadUsers();
    } catch (err) {
      if (err.message !== "Session expired.") {
        showBanner(editAlert, err.message, "error");
      }
    } finally {
      saveUserBtn.disabled = false;
      saveUserBtn.textContent = "Save changes";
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
        showToast("Test message sent.");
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
      showToast("Added user " + cfHandle + ".");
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
      const deletedMsg = "Deleted " + String(res.cf_handle || res.telegram_chat_id) + ".";
      showBanner(globalAlert, deletedMsg, "ok");
      showToast(deletedMsg);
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
  loadSystemStatus();
})();
