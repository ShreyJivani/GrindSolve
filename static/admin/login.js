(() => {
  "use strict";

  const form = document.getElementById("login-form");
  const passwordInput = document.getElementById("password-input");
  const loginBtn = document.getElementById("login-btn");
  const alertBox = document.getElementById("login-alert");

  function showAlert(message, kind) {
    alertBox.textContent = message;
    alertBox.className = "alert " + (kind === "ok" ? "alert-ok" : "alert-error");
  }

  function clearAlert() {
    alertBox.textContent = "";
    alertBox.className = "alert hidden";
  }

  try {
    const params = new URLSearchParams(window.location.search);
    if (params.get("expired") === "1") {
      showAlert("Your session expired. Please sign in again.", "error");
    }
  } catch (_) {
    // Ignore URL parsing issues.
  }

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    clearAlert();

    const password = passwordInput.value;
    if (!password) {
      showAlert("Please enter the admin password.", "error");
      passwordInput.focus();
      return;
    }

    loginBtn.disabled = true;
    loginBtn.textContent = "Signing in...";

    try {
      const resp = await fetch("/admin/login", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        credentials: "same-origin",
        body: JSON.stringify({ password }),
      });

      if (resp.ok) {
        window.location.assign("/admin");
        return;
      }

      let message = "Sign in failed. Please try again.";
      try {
        const data = await resp.json();
        if (data && typeof data.error === "string") {
          message = data.error;
        } else if (data && typeof data.detail === "string") {
          message = data.detail;
        }
      } catch (_) {
        // Keep generic message.
      }
      showAlert(message, "error");
      passwordInput.select();
    } catch (_) {
      showAlert("Could not reach the server. Please try again.", "error");
    } finally {
      loginBtn.disabled = false;
      loginBtn.textContent = "Sign in";
    }
  });
})();
