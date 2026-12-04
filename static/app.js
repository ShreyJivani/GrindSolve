(() => {
  "use strict";

  const STORAGE_KEY = "grindsolve_handle";
  const CF_PREFIX = "https://codeforces.com/";
  const MONTH_NAMES = [
    "Jan", "Feb", "Mar", "Apr", "May", "Jun",
    "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
  ];

  const handleSection = document.getElementById("handle-section");
  const handleForm = document.getElementById("handle-form");
  const handleInput = document.getElementById("handle-input");
  const activeHandleLine = document.getElementById("active-handle-line");
  const activeHandleText = document.getElementById("active-handle-text");
  const changeHandleBtn = document.getElementById("change-handle-btn");

  const statusSection = document.getElementById("status-section");
  const statusMessage = document.getElementById("status-message");
  const statusSubmessage = document.getElementById("status-submessage");
  const retryBtn = document.getElementById("retry-btn");

  const dashboard = document.getElementById("dashboard");
  const statCurrentStreak = document.getElementById("stat-current-streak");
  const statLongestStreak = document.getElementById("stat-longest-streak");
  const statTodayProgress = document.getElementById("stat-today-progress");
  const statTodayBadge = document.getElementById("stat-today-badge");
  const statTodayBar = document.getElementById("stat-today-bar");
  const statTotalSolved = document.getElementById("stat-total-solved");

  const calendarMonths = document.getElementById("calendar-months");
  const calendarGrid = document.getElementById("calendar-grid");
  const calendarReadout = document.getElementById("calendar-readout");
  const tagsChart = document.getElementById("tags-chart");
  const ratingsChart = document.getElementById("ratings-chart");
  const recentList = document.getElementById("recent-list");

  let currentHandle = "";

  function readSavedHandle() {
    try {
      return (window.localStorage.getItem(STORAGE_KEY) || "").trim();
    } catch (_) {
      return "";
    }
  }

  function saveHandle(handle) {
    try {
      window.localStorage.setItem(STORAGE_KEY, handle);
    } catch (_) {
      // Ignore storage errors in private browsing or restricted contexts.
    }
  }

  function isSafeCodeforcesUrl(url) {
    return typeof url === "string" && url.startsWith(CF_PREFIX);
  }

  function showHandlePrompt(prefill) {
    handleInput.value = prefill || "";
    handleSection.classList.remove("hidden");
    handleInput.focus();
  }

  function setStatus(message, submessage, showRetry) {
    statusMessage.textContent = message;
    if (submessage) {
      statusSubmessage.textContent = submessage;
      statusSubmessage.classList.remove("hidden");
    } else {
      statusSubmessage.textContent = "";
      statusSubmessage.classList.add("hidden");
    }
    if (showRetry) {
      retryBtn.classList.remove("hidden");
    } else {
      retryBtn.classList.add("hidden");
    }
    statusSection.classList.remove("hidden");
  }

  function hideStatus() {
    statusSection.classList.add("hidden");
  }

  function renderSummary(data) {
    statCurrentStreak.textContent = String(data.current_streak || 0) + " 🔥";
    statLongestStreak.textContent = String(data.longest_streak || 0);
    statTotalSolved.textContent = String(data.total_solved || 0);

    const today = data.today || { status: "PENDING", solved: 0, target: data.daily_target || 1 };
    const solved = Number(today.solved || 0);
    const target = Math.max(1, Number(today.target || 1));
    const status = String(today.status || "PENDING");

    statTodayProgress.textContent = String(solved) + " of " + String(target);
    statTodayBadge.textContent = status;
    statTodayBadge.classList.remove("is-done", "is-warn");
    if (status === "COMPLETED") {
      statTodayBadge.classList.add("is-done");
    } else if (status === "FINAL_CALL" || status === "MISSED") {
      statTodayBadge.classList.add("is-warn");
    }

    const pct = Math.min(100, Math.round((solved / target) * 100));
    statTodayBar.style.width = String(pct) + "%";
  }

  function formatUtcDate(dateObj) {
    const y = dateObj.getUTCFullYear();
    const m = String(dateObj.getUTCMonth() + 1).padStart(2, "0");
    const d = String(dateObj.getUTCDate()).padStart(2, "0");
    return String(y) + "-" + m + "-" + d;
  }

  function addUtcDays(dateObj, days) {
    return new Date(dateObj.getTime() + days * 86400000);
  }

  function getIstTodayUtcDate() {
    const istNow = new Date(Date.now() + 330 * 60000);
    return new Date(
      Date.UTC(istNow.getUTCFullYear(), istNow.getUTCMonth(), istNow.getUTCDate())
    );
  }

  function intensityLevel(count) {
    if (count <= 0) return 0;
    if (count === 1) return 1;
    if (count === 2) return 2;
    if (count <= 4) return 3;
    return 4;
  }

  function renderCalendar(activity, completedDays) {
    const activityMap = activity || {};
    const completedSet = new Set(Array.isArray(completedDays) ? completedDays : []);

    const istToday = getIstTodayUtcDate();
    // Monday = 0 ... Sunday = 6
    const weekdayOffset = (istToday.getUTCDay() + 6) % 7;
    const currentWeekMonday = addUtcDays(istToday, -weekdayOffset);
    const gridStart = addUtcDays(currentWeekMonday, -52 * 7);

    const monthNodes = [];
    const cellNodes = [];
    let lastMonthLabeled = -1;

    calendarReadout.textContent = "Hover or tap a day to see solves";

    for (let w = 0; w < 53; w += 1) {
      let monthForCol = null;
      for (let r = 0; r < 7; r += 1) {
        const cellDate = addUtcDays(gridStart, w * 7 + r);
        const isFuture = cellDate.getTime() > istToday.getTime();
        const dateStr = formatUtcDate(cellDate);

        if (!isFuture && (r === 0 || cellDate.getUTCDate() === 1)) {
          const m = cellDate.getUTCMonth();
          if (m !== lastMonthLabeled && (w === 0 || cellDate.getUTCDate() <= 7)) {
            monthForCol = MONTH_NAMES[m];
            lastMonthLabeled = m;
          }
        }

        if (isFuture) {
          const spacer = document.createElement("span");
          spacer.className = "day-cell is-future";
          spacer.setAttribute("aria-hidden", "true");
          cellNodes.push(spacer);
          continue;
        }

        const count = Number(activityMap[dateStr] || 0);
        const completed = completedSet.has(dateStr);
        const level = intensityLevel(count);

        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "day-cell level-" + String(level) + (completed ? " day-completed" : "");

        const solveWord = count === 1 ? "solve" : "solves";
        const detail = dateStr + ": " + String(count) + " " + solveWord + (completed ? " (Goal met)" : "");
        btn.setAttribute("aria-label", detail);
        btn.setAttribute("title", detail);
        btn.addEventListener("mouseenter", () => {
          calendarReadout.textContent = detail;
        });
        btn.addEventListener("focus", () => {
          calendarReadout.textContent = detail;
        });
        btn.addEventListener("click", () => {
          calendarReadout.textContent = detail;
        });
        cellNodes.push(btn);
      }

      if (monthForCol !== null) {
        const label = document.createElement("span");
        label.className = "calendar-month-label";
        label.style.gridColumnStart = String(w + 2);
        label.textContent = monthForCol;
        monthNodes.push(label);
      }
    }

    calendarMonths.replaceChildren(...monthNodes);
    calendarGrid.replaceChildren(...cellNodes);
  }

  function renderTags(tags) {
    if (!Array.isArray(tags) || tags.length === 0) {
      const empty = document.createElement("p");
      empty.className = "muted-note";
      empty.textContent = "No tagged solves recorded yet.";
      tagsChart.replaceChildren(empty);
      return;
    }

    const maxCount = Math.max(1, ...tags.map((t) => Number(t.count || 0)));
    const rows = tags.map((item) => {
      const row = document.createElement("div");
      row.className = "tag-row";

      const name = document.createElement("span");
      name.className = "tag-name";
      name.textContent = String(item.tag || "");

      const track = document.createElement("div");
      track.className = "tag-track";
      const fill = document.createElement("div");
      fill.className = "tag-fill";
      const pct = Math.round((Number(item.count || 0) / maxCount) * 100);
      fill.style.width = String(pct) + "%";
      track.appendChild(fill);

      const count = document.createElement("span");
      count.className = "tag-count";
      count.textContent = String(item.count || 0);

      row.append(name, track, count);
      return row;
    });

    tagsChart.replaceChildren(...rows);
  }

  function renderRatings(buckets) {
    if (!Array.isArray(buckets) || buckets.length === 0) {
      const empty = document.createElement("p");
      empty.className = "muted-note";
      empty.textContent = "No solved problems recorded yet.";
      ratingsChart.replaceChildren(empty);
      return;
    }

    const maxCount = Math.max(1, ...buckets.map((b) => Number(b.count || 0)));
    const cols = buckets.map((bucket) => {
      const col = document.createElement("div");
      col.className = "rating-col";

      const count = document.createElement("span");
      count.className = "rating-count";
      count.textContent = String(bucket.count || 0);

      const bar = document.createElement("div");
      const isUnrated = bucket.rating === null || bucket.rating === undefined;
      bar.className = "rating-bar" + (isUnrated ? " is-unrated" : "");
      const heightPct = Math.max(4, Math.round((Number(bucket.count || 0) / maxCount) * 100));
      bar.style.height = String(heightPct) + "%";

      const label = document.createElement("span");
      label.className = "rating-label";
      label.textContent = isUnrated ? "Unrated" : String(bucket.rating);

      col.append(count, bar, label);
      return col;
    });

    ratingsChart.replaceChildren(...cols);
  }

  function renderRecent(recent) {
    if (!Array.isArray(recent) || recent.length === 0) {
      const li = document.createElement("li");
      li.className = "recent-item muted-note";
      li.textContent = "No recent solves yet.";
      recentList.replaceChildren(li);
      return;
    }

    const items = recent.map((item) => {
      const li = document.createElement("li");
      li.className = "recent-item";

      const nameWrap = document.createElement("div");
      nameWrap.className = "recent-name-wrap";

      if (isSafeCodeforcesUrl(item.url)) {
        const link = document.createElement("a");
        link.className = "recent-link";
        link.setAttribute("href", item.url);
        link.setAttribute("target", "_blank");
        link.setAttribute("rel", "noopener noreferrer");
        link.textContent = String(item.name || "");
        nameWrap.appendChild(link);
      } else {
        const span = document.createElement("span");
        span.className = "recent-plain";
        span.textContent = String(item.name || "");
        nameWrap.appendChild(span);
      }

      const meta = document.createElement("div");
      meta.className = "recent-meta";

      const ratingChip = document.createElement("span");
      ratingChip.className = "rating-chip";
      ratingChip.textContent = item.rating !== null && item.rating !== undefined ? String(item.rating) : "Unrated";

      const dateSpan = document.createElement("span");
      dateSpan.textContent = String(item.date || "");

      meta.append(ratingChip, dateSpan);
      li.append(nameWrap, meta);
      return li;
    });

    recentList.replaceChildren(...items);
  }

  async function loadStats(handle) {
    const cleaned = (handle || "").trim();
    if (!cleaned) {
      showHandlePrompt("");
      return;
    }

    currentHandle = cleaned;
    dashboard.classList.add("hidden");
    handleSection.classList.add("hidden");
    setStatus(
      "Loading stats for " + cleaned + "...",
      "This can take up to a minute if the server was asleep.",
      false
    );

    try {
      const resp = await fetch("/api/stats/" + encodeURIComponent(cleaned), {
        cache: "no-store",
      });

      if (resp.status === 404) {
        setStatus(
          "This handle isn't registered with the bot yet. Send /register in Telegram.",
          "",
          false
        );
        showHandlePrompt(cleaned);
        return;
      }

      if (resp.status === 400) {
        setStatus("That doesn't look like a valid Codeforces handle.", "", false);
        showHandlePrompt(cleaned);
        return;
      }

      if (!resp.ok) {
        setStatus("Couldn't load stats, try again.", "", true);
        return;
      }

      const data = await resp.json();
      const resolvedHandle = String(data.handle || cleaned);
      currentHandle = resolvedHandle;
      saveHandle(resolvedHandle);

      activeHandleText.textContent = resolvedHandle;
      activeHandleLine.classList.remove("hidden");
      hideStatus();

      renderSummary(data);
      renderCalendar(data.activity, data.completed_days);
      renderTags(data.tags);
      renderRatings(data.rating_buckets);
      renderRecent(data.recent);

      dashboard.classList.remove("hidden");
    } catch (_) {
      setStatus("Couldn't load stats, try again.", "", true);
    }
  }

  handleForm.addEventListener("submit", (event) => {
    event.preventDefault();
    const entered = handleInput.value.trim();
    if (entered) {
      loadStats(entered);
    }
  });

  changeHandleBtn.addEventListener("click", () => {
    showHandlePrompt(currentHandle);
  });

  retryBtn.addEventListener("click", () => {
    if (currentHandle) {
      loadStats(currentHandle);
    }
  });

  if ("serviceWorker" in navigator) {
    window.addEventListener("load", () => {
      navigator.serviceWorker.register("/sw.js", { scope: "/" }).catch(() => {});
    });
  }

  const params = new URLSearchParams(window.location.search);
  const queryHandle = (params.get("h") || "").trim();
  const initialHandle = queryHandle || readSavedHandle();

  if (initialHandle) {
    loadStats(initialHandle);
  } else {
    showHandlePrompt("");
  }
})();
