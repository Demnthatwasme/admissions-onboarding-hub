const form = document.getElementById("apply-form");
const submitBtn = document.getElementById("submit-btn");
const alertBox = document.getElementById("status-alert");

function showAlert(kind, message) {
  alertBox.className = `alert show ${kind === "ok" ? "alert-ok" : "alert-err"}`;
  alertBox.textContent = message;
}

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  alertBox.className = "alert";

  const payload = {
    name: document.getElementById("name").value.trim(),
    email: document.getElementById("email").value.trim(),
    track: document.getElementById("track").value,
  };

  if (payload.name.length < 2) {
    showAlert("err", "Please enter your full name (at least 2 characters).");
    return;
  }

  submitBtn.disabled = true;
  submitBtn.textContent = "Submitting...";

  try {
    const response = await fetch("/apply", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });

    const data = await response.json().catch(() => ({}));

    if (response.status === 201) {
      showAlert(
        "ok",
        `Application received for ${data.name} (${data.track}). Lead ID #${data.id} is ready for payment confirmation.`
      );
      form.reset();
      return;
    }

    if (response.status === 409) {
      showAlert("err", data.detail || "This email has already applied.");
      return;
    }

    if (response.status === 422) {
      showAlert("err", "Please provide a valid name, email address, and track.");
      return;
    }

    showAlert("err", data.detail || `Unexpected error (HTTP ${response.status}).`);
  } catch (err) {
    showAlert(
      "err",
      "Could not reach the server. Check that FastAPI is running and try again."
    );
  } finally {
    submitBtn.disabled = false;
    submitBtn.textContent = "Submit Application";
  }
});
