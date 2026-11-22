(function () {
  const gateEl = document.getElementById("admin-gate");
  const contentEl = document.getElementById("admin-content");
  const userPillEl = document.getElementById("admin-user-pill");
  const kpiGridEl = document.getElementById("kpi-grid");
  const systemKvEl = document.getElementById("system-kv");
  const aiKvEl = document.getElementById("ai-kv");
  const actionFeedbackEl = document.getElementById("action-feedback");
  const usersTbodyEl = document.getElementById("users-tbody");
  const coursesTbodyEl = document.getElementById("courses-tbody");
  const userSearchEl = document.getElementById("user-search");
  const refreshBtn = document.getElementById("refresh-btn");
  const testMoodleBtn = document.getElementById("test-moodle-btn");
  const clearCacheBtn = document.getElementById("clear-cache-btn");

  function escapeHtml(value) {
    return String(value ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function formatBytes(bytes) {
    const n = Number(bytes || 0);
    if (n < 1024) return `${n} B`;
    if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
    return `${(n / (1024 * 1024)).toFixed(2)} MB`;
  }

  function formatUptime(sec) {
    const s = Number(sec || 0);
    const h = Math.floor(s / 3600);
    const m = Math.floor((s % 3600) / 60);
    if (h > 0) return `${h}г ${m}хв`;
    return `${m}хв ${s % 60}с`;
  }

  function formatDate(iso) {
    if (!iso) return "—";
    try {
      const d = new Date(iso);
      if (Number.isNaN(d.getTime())) return escapeHtml(iso);
      return d.toLocaleString("uk-UA", { dateStyle: "short", timeStyle: "short" });
    } catch {
      return escapeHtml(iso);
    }
  }

  function showGate(title, message, showGoogleLogin, identityHint) {
    contentEl.hidden = true;
    gateEl.hidden = false;
    const hintHtml = identityHint
      ? `<p class="mono">${escapeHtml(identityHint)}</p>`
      : "";
    const loginBtn = showGoogleLogin
      ? `<a class="btn btn-primary" href="/api/auth/google/login?next=${encodeURIComponent("/hustle/admin.html")}">Увійти через Google</a>`
      : "";
    gateEl.innerHTML = `
      <h1>${escapeHtml(title)}</h1>
      <p>${escapeHtml(message)}</p>
      ${hintHtml}
      <div class="toolbar">
        ${loginBtn}
        <a class="btn" href="/prototype/app.html">Повернутися в простір</a>
      </div>
    `;
  }

  async function apiJson(url, options) {
    const res = await fetch(url, { credentials: "same-origin", ...options });
    let data = null;
    try {
      data = await res.json();
    } catch {
      data = null;
    }
    return { status: res.status, ok: res.ok, data };
  }

  function renderOverview(overview) {
    const c = overview.counts || {};
    const sys = overview.system || {};
    const ai = overview.ai || {};
    const adm = overview.admin || {};

    userPillEl.textContent = adm.email || adm.owner_id || "Admin";
    userPillEl.hidden = false;

    const kpis = [
      ["Користувачі", c.users ?? 0],
      ["Особисті AI-ключі", c.personal_ai_keys ?? 0],
      ["Курси", c.courses ?? 0],
      ["Теми", c.topics ?? 0],
      ["Конспекти (mixes)", c.topic_mixes ?? 0],
      ["Дедлайни в кеші", c.cached_assignments ?? 0],
      ["Усні захисти", c.oral_defense_sessions ?? 0],
    ];
    kpiGridEl.innerHTML = kpis
      .map(
        ([label, val]) => `
        <div class="kpi-card">
          <div class="kpi-label">${escapeHtml(label)}</div>
          <div class="kpi-value">${escapeHtml(val)}</div>
        </div>`
      )
      .join("");

    systemKvEl.innerHTML = `
      <dt>Moodle URL</dt><dd class="mono">${escapeHtml(sys.moodle_base_url || "—")}</dd>
      <dt>Mock-режим</dt><dd>${sys.moodle_mock_mode ? '<span class="status-pill status-warn">Увімкнено</span>' : '<span class="status-pill status-ok">Вимкнено</span>'}</dd>
      <dt>Аптайм сервера</dt><dd>${escapeHtml(formatUptime(sys.uptime_seconds))}</dd>
      <dt>Розмір БД</dt><dd>${escapeHtml(formatBytes(sys.db_size_bytes))}</dd>
      <dt>Staging-файли</dt><dd>${escapeHtml(sys.staging_files_count ?? 0)} (${escapeHtml(formatBytes(sys.staging_bytes))})</dd>
    `;

    const modeBadge =
      ai.mode === "unconfigured"
        ? '<span class="status-pill status-warn">Не налаштовано</span>'
        : `<span class="status-pill status-ok">${escapeHtml(ai.mode)}</span>`;

    aiKvEl.innerHTML = `
      <dt>Режим сервера</dt><dd>${modeBadge}</dd>
      <dt>Основна модель</dt><dd class="mono">${escapeHtml(ai.gemini_model || "—")}</dd>
      <dt>Швидка модель</dt><dd class="mono">${escapeHtml(ai.gemini_fast_model || "—")}</dd>
      <dt>Vertex проєкт</dt><dd class="mono">${escapeHtml(ai.vertex_project || "—")} (${escapeHtml(ai.vertex_location || "global")})</dd>
      <dt>Серверний AI Studio ключ</dt><dd>${ai.server_gemini_key_configured ? '<span class="status-pill status-ok">Задано</span>' : '<span class="status-pill status-warn">Порожньо</span>'}</dd>
    `;
  }

  function renderUsers(users) {
    if (!users.length) {
      usersTbodyEl.innerHTML = '<tr><td colspan="6">Користувачів не знайдено.</td></tr>';
      return;
    }
    usersTbodyEl.innerHTML = users
      .map((u) => {
        const aiBadge = u.has_personal_ai_key
          ? `<span class="status-pill status-ok">${escapeHtml(u.personal_ai_model || "Підключено")}</span>`
          : '<span class="status-pill status-warn">Немає</span>';
        return `
          <tr>
            <td><strong>${escapeHtml(u.fullname || "—")}</strong><br><span class="mono">${escapeHtml(u.owner_id)}</span></td>
            <td>${escapeHtml(u.email || "—")}</td>
            <td class="mono">${escapeHtml(u.moodle_username || "—")}</td>
            <td>${escapeHtml(u.course_count ?? 0)}</td>
            <td>${aiBadge}</td>
            <td>${formatDate(u.last_paired_at || u.created_at)}</td>
          </tr>`;
      })
      .join("");
  }

  function renderCourses(courses) {
    if (!courses.length) {
      coursesTbodyEl.innerHTML = '<tr><td colspan="5">Курсів ще немає.</td></tr>';
      return;
    }
    coursesTbodyEl.innerHTML = courses
      .map(
        (c) => `
        <tr>
          <td><strong>${escapeHtml(c.title)}</strong> <span class="mono">#${escapeHtml(c.course_id)}</span></td>
          <td class="mono">${escapeHtml(c.owner_id)}</td>
          <td>${escapeHtml(c.source_type || "—")}</td>
          <td>${escapeHtml(c.topic_count ?? 0)}</td>
          <td>${formatDate(c.updated_at)}</td>
        </tr>`
      )
      .join("");
  }

  async function loadUsers(query = "") {
    const res = await apiJson(`/api/admin/users?limit=100&q=${encodeURIComponent(query)}`);
    if (res.ok && res.data) {
      renderUsers(res.data.users || []);
    }
  }

  async function loadAll() {
    const [ov, us, co] = await Promise.all([
      apiJson("/api/admin/overview"),
      apiJson(`/api/admin/users?limit=100&q=${encodeURIComponent(userSearchEl.value || "")}`),
      apiJson("/api/admin/courses?limit=50"),
    ]);

    if (ov.status === 401) {
      showGate("Вхід до адмін-панелі", "Увійди через Google-акаунт адміністратора, щоб переглянути стан сервера.", true);
      return;
    }
    if (ov.status === 403) {
      const detail = ov.data && ov.data.detail;
      const msg = typeof detail === "object" ? detail.message : (detail || "Доступ заборонено.");
      const hint = typeof detail === "object"
        ? `Поточний акаунт: ${detail.email || "без email"} (${detail.owner_id || "—"})`
        : "";
      showGate("Доступ лише для адміністратора", msg, true, hint);
      return;
    }
    if (!ov.ok || !ov.data) {
      showGate("Помилка завантаження", "Не вдалося отримати дані адмін-панелі.", false);
      return;
    }

    gateEl.hidden = true;
    contentEl.hidden = false;
    renderOverview(ov.data);
    renderUsers((us.ok && us.data && us.data.users) || []);
    renderCourses((co.ok && co.data && co.data.courses) || []);
  }

  let searchTimer = null;
  userSearchEl.addEventListener("input", () => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => loadUsers(userSearchEl.value || ""), 220);
  });

  refreshBtn.addEventListener("click", () => loadAll());

  testMoodleBtn.addEventListener("click", async () => {
    testMoodleBtn.disabled = true;
    actionFeedbackEl.hidden = false;
    actionFeedbackEl.textContent = "Перевіряю з'єднання з Moodle...";
    const res = await apiJson("/api/admin/actions/test-moodle", { method: "POST" });
    testMoodleBtn.disabled = false;
    if (res.ok && res.data) {
      actionFeedbackEl.textContent = `Moodle: ${res.data.status} (${res.data.latency_ms} ms, webservice=${res.data.webservice_endpoint_ok})`;
    } else {
      actionFeedbackEl.textContent = "Не вдалося перевірити Moodle.";
    }
  });

  clearCacheBtn.addEventListener("click", async () => {
    clearCacheBtn.disabled = true;
    actionFeedbackEl.hidden = false;
    actionFeedbackEl.textContent = "Очищаю кеш...";
    const res = await apiJson("/api/admin/actions/clear-cache", { method: "POST" });
    clearCacheBtn.disabled = false;
    actionFeedbackEl.textContent = res.ok
      ? "In-memory кеш курсів і оцінок очищено."
      : "Помилка очищення кешу.";
  });

  loadAll();
})();
