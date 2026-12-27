let activeLogFilter = "all";

const toast = document.getElementById("ops-toast");

function escapeHtml(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
}

function showToast(kind, message) {
  const cls =
    kind === "ok"
      ? "alert-ok"
      : kind === "warn"
      ? "alert-warn"
      : "alert-err";
  toast.className = `alert show ${cls}`;
  toast.textContent = message;
}

function renderSummary(summary) {
  document.getElementById("kpi-total").textContent = summary.total_students;
  document.getElementById("kpi-leads").textContent = summary.leads;
  document.getElementById("kpi-enrolled").textContent = summary.enrolled;
  document.getElementById("kpi-failed").textContent = summary.onboarding_failed;
  document.getElementById("kpi-revenue").textContent = `$${Number(
    summary.total_revenue_usd
  ).toLocaleString("en-US", { minimumFractionDigits: 0, maximumFractionDigits: 2 })}`;
  document.getElementById("kpi-errors").textContent = summary.error_logs;
  document.getElementById(
    "open-slots-label"
  ).textContent = `${summary.open_mentor_slots} open slot(s) across ${summary.total_mentors} mentor(s)`;
}

function renderStudents(students) {
  const tbody = document.getElementById("students-tbody");
  if (!students.length) {
    tbody.innerHTML =
      '<tr><td colspan="7" class="empty-row">No applications yet. Submit one on the Application Form page.</td></tr>';
    return;
  }

  tbody.innerHTML = students
    .map((s) => {
      const mentorCell = s.mentor_name
        ? `<strong>${escapeHtml(s.mentor_name)}</strong><br /><span class="muted">${escapeHtml(s.mentor_email)}</span>`
        : '<span class="muted">Unassigned</span>';

      const actions = [];
      if (s.status === "lead") {
        actions.push(
          `<button class="btn btn-primary btn-sm" onclick="simulatePayment(${s.id}, 'succeeded')">Simulate Paid ($499)</button>`
        );
        actions.push(
          `<button class="btn btn-danger btn-sm" onclick="simulatePayment(${s.id}, 'failed')">Simulate Fail</button>`
        );
      } else if (s.status === "onboarding_failed") {
        actions.push(
          `<button class="btn btn-primary btn-sm" onclick="retryOnboarding(${s.id})">Retry Onboarding</button>`
        );
      } else {
        actions.push('<span class="muted" style="font-size:12px;">Complete</span>');
      }

      return `
        <tr>
          <td class="mono">#${s.id}</td>
          <td><strong>${escapeHtml(s.name)}</strong><br /><span class="muted">${escapeHtml(s.email)}</span></td>
          <td>${escapeHtml(s.track)}</td>
          <td><span class="badge badge-${escapeHtml(s.status)}">${escapeHtml(s.status)}</span></td>
          <td>${mentorCell}</td>
          <td class="mono muted">${escapeHtml(s.created_at)}</td>
          <td><div class="actions-cell">${actions.join("")}</div></td>
        </tr>
      `;
    })
    .join("");
}

function renderMentors(mentors) {
  const tbody = document.getElementById("mentors-tbody");
  if (!mentors.length) {
    tbody.innerHTML =
      '<tr><td colspan="5" class="empty-row">No mentors configured yet.</td></tr>';
    return;
  }

  tbody.innerHTML = mentors
    .map((m) => {
      const pct = Math.min(100, Math.round((m.assigned_count / m.max_students) * 100));
      const fullCls = m.available_slots <= 0 ? "full" : "";
      return `
        <tr>
          <td><strong>${escapeHtml(m.name)}</strong></td>
          <td class="muted">${escapeHtml(m.email)}</td>
          <td>${escapeHtml(m.track)}</td>
          <td>
            <span class="progress-track"><span class="progress-fill ${fullCls}" style="width:${pct}%"></span></span>
            <span class="mono">${m.assigned_count} / ${m.max_students}</span>
          </td>
          <td>${m.available_slots > 0 ? m.available_slots : '<span class="badge badge-error">Full</span>'}</td>
        </tr>
      `;
    })
    .join("");
}

function renderPayments(payments) {
  const tbody = document.getElementById("payments-tbody");
  if (!payments.length) {
    tbody.innerHTML =
      '<tr><td colspan="5" class="empty-row">No payment events received yet.</td></tr>';
    return;
  }

  tbody.innerHTML = payments
    .map(
      (p) => `
      <tr>
        <td class="mono">${escapeHtml(p.event_id)}</td>
        <td><strong>${escapeHtml(p.student_name)}</strong><br /><span class="muted">${escapeHtml(p.student_email)}</span></td>
        <td class="mono">$${Number(p.amount_usd).toFixed(2)}</td>
        <td><span class="badge badge-${escapeHtml(p.status)}">${escapeHtml(p.status)}</span></td>
        <td class="mono muted">${escapeHtml(p.received_at)}</td>
      </tr>
    `
    )
    .join("");
}

function renderLogs(logs) {
  const tbody = document.getElementById("logs-tbody");
  if (!logs.length) {
    tbody.innerHTML =
      '<tr><td colspan="5" class="empty-row">No automation logs match this filter.</td></tr>';
    return;
  }

  tbody.innerHTML = logs
    .map(
      (l) => `
      <tr>
        <td class="mono muted">${escapeHtml(l.created_at)}</td>
        <td class="mono">${escapeHtml(l.action)}</td>
        <td><span class="badge badge-${escapeHtml(l.status)}">${escapeHtml(l.status)}</span></td>
        <td class="muted">${escapeHtml(l.student_email || "—")}</td>
        <td>${escapeHtml(l.message)}</td>
      </tr>
    `
    )
    .join("");
}

async function loadDashboard() {
  try {
    const res = await fetch(
      `/admin/dashboard?log_status=${encodeURIComponent(activeLogFilter)}`
    );
    if (!res.ok) {
      showToast("err", `Failed to load dashboard (HTTP ${res.status}).`);
      return;
    }
    const data = await res.json();
    renderSummary(data.summary);
    renderStudents(data.students);
    renderMentors(data.mentors);
    renderPayments(data.payments);
    renderLogs(data.automation_logs);
  } catch (err) {
    showToast("err", "Unable to reach the backend API.");
  }
}

async function simulatePayment(studentId, paymentStatus) {
  try {
    const res = await fetch(`/admin/simulate-payment/${studentId}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ amount_usd: 499, status: paymentStatus }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      showToast("err", data.detail || `Payment simulation failed (HTTP ${res.status}).`);
      return;
    }

    if (data.outcome === "enrolled") {
      showToast(
        "ok",
        `Enrolled ${data.student.name} and assigned mentor ${data.student.mentor_name} (event ${data.event_id}).`
      );
    } else if (data.outcome === "onboarding_failed") {
      showToast(
        "warn",
        `Payment ${data.event_id} recorded, but no mentor capacity remained for ${data.student.track}. Add a mentor and click Retry Onboarding.`
      );
    } else if (data.outcome === "payment_failed") {
      showToast(
        "err",
        `Simulated failed payment ${data.event_id}; ${data.student.name} remains a lead.`
      );
    } else {
      showToast("ok", `Webhook outcome: ${data.outcome} (${data.event_id}).`);
    }
    await loadDashboard();
  } catch (err) {
    showToast("err", "Network error while simulating payment.");
  }
}

async function retryOnboarding(studentId) {
  try {
    const res = await fetch(`/admin/students/${studentId}/retry-onboarding`, {
      method: "POST",
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      showToast("err", data.detail || `Retry failed (HTTP ${res.status}).`);
      return;
    }

    if (data.outcome === "enrolled") {
      showToast(
        "ok",
        `Retry succeeded! Assigned ${data.student.mentor_name} to ${data.student.name}.`
      );
    } else if (data.outcome === "onboarding_failed") {
      showToast(
        "warn",
        `Still no open mentor capacity for ${data.student.track}. Add a mentor first.`
      );
    } else {
      showToast("ok", `Retry result: ${data.outcome}.`);
    }
    await loadDashboard();
  } catch (err) {
    showToast("err", "Network error while retrying onboarding.");
  }
}

document.getElementById("refresh-btn").addEventListener("click", loadDashboard);

document.getElementById("mentor-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const payload = {
    name: document.getElementById("mentor-name").value.trim(),
    email: document.getElementById("mentor-email").value.trim(),
    track: document.getElementById("mentor-track").value,
    max_students: Number(document.getElementById("mentor-max").value),
  };

  try {
    const res = await fetch("/admin/mentors", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      showToast("err", data.detail || `Could not add mentor (HTTP ${res.status}).`);
      return;
    }
    showToast(
      "ok",
      `Added mentor ${data.name} (${data.track}, capacity ${data.max_students}).`
    );
    e.target.reset();
    document.getElementById("mentor-max").value = "2";
    await loadDashboard();
  } catch (err) {
    showToast("err", "Network error while adding mentor.");
  }
});

document.querySelectorAll(".pill-toggle").forEach((btn) => {
  btn.addEventListener("click", async () => {
    document
      .querySelectorAll(".pill-toggle")
      .forEach((b) => b.classList.remove("active"));
    btn.classList.add("active");
    activeLogFilter = btn.dataset.filter;
    await loadDashboard();
  });
});

window.simulatePayment = simulatePayment;
window.retryOnboarding = retryOnboarding;

loadDashboard();
