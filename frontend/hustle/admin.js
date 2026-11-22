(function () {
  const gateEl = document.getElementById("admin-gate");
  const contentEl = document.getElementById("admin-content");
  const userPillEl = document.getElementById("admin-user-pill");
  const kpiGridEl = document.getElementById("kpi-grid");
  const systemKvEl = document.getElementById("system-kv");
  const aiKvEl = document.getElementById("ai-kv");
  const institutionsEl = document.getElementById("institutions-list");
  const actionFeedbackEl = document.getElementById("action-feedback");
  const usersTbodyEl = document.getElementById("users-tbody");
  const materialsTbodyEl = document.getElementById("materials-tbody");
  const coursesTbodyEl = document.getElementById("courses-tbody");
  const userSearchEl = document.getElementById("user-search");
  const materialSearchEl = document.getElementById("material-search");
  const refreshBtn = document.getElementById("refresh-btn");
  const testMoodleBtn = document.getElementById("test-moodle-btn");
  const clearCacheBtn = document.getElementById("clear-cache-btn");
  const chunksDialog = document.getElementById("chunks-dialog");
  const chunksTitle = document.getElementById("chunks-title");
  const chunksMeta = document.getElementById("chunks-meta");
  const chunksBody = document.getElementById("chunks-body");
  const chunksClose = document.getElementById("chunks-close");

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
    const insts = overview.institutions || [];

    userPillEl.textContent = adm.email || adm.owner_id || "Admin";
    userPillEl.hidden = false;

    const kpis = [
      ["Усього користувачів", c.users ?? 0],
      ["Google-акаунтів", c.google_users ?? 0],
      ["Особисті AI-ключі", c.personal_ai_keys ?? 0],
      ["Курси", c.courses ?? 0],
      ["Завантажені файли", c.materials ?? 0],
      ["Фрагменти тексту", c.chunks ?? 0],
      ["Теми", c.topics ?? 0],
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
      <dt>Moodle за замовчуванням</dt><dd class="mono">${escapeHtml(sys.moodle_base_url || "—")}</dd>
      <dt>Mock-режим</dt><dd>${sys.moodle_mock_mode ? '<span class="status-pill status-warn">Увімкнено</span>' : '<span class="status-pill status-ok">Вимкнено</span>'}</dd>
      <dt>Аптайм сервера</dt><dd>${escapeHtml(formatUptime(sys.uptime_seconds))}</dd>
      <dt>Розмір БД</dt><dd>${escapeHtml(formatBytes(sys.db_size_bytes))}</dd>
      <dt>Staging на диску</dt><dd>${escapeHtml(sys.staging_files_count ?? 0)} (${escapeHtml(formatBytes(sys.staging_bytes))})</dd>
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

    institutionsEl.innerHTML = insts.length
      ? insts
          .map(
            (i) =>
              `<span class="inst-pill">${escapeHtml(i.label)} · ${escapeHtml(i.users)} кор. / ${escapeHtml(i.courses)} курс.</span>`
          )
          .join("")
      : '<span class="mono">Заклади ще не зафіксовані</span>';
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
        const instText = (u.institutions && u.institutions.length)
          ? u.institutions.map((x) => `<div>${escapeHtml(x)}</div>`).join("")
          : "—";
        const contactParts = [];
        if (u.email) contactParts.push(escapeHtml(u.email));
        if (u.moodle_username) contactParts.push(`<span class="mono">@${escapeHtml(u.moodle_username)}</span>`);
        const displayName = u.fullname || (u.auth_type === "Moodle" ? "Moodle-користувач" : "Гість");
        return `
          <tr>
            <td>
              <strong>${escapeHtml(displayName)}</strong>
              <span class="auth-tag">${escapeHtml(u.auth_type || "—")}</span>
              <br><span class="mono">${escapeHtml(u.owner_id)}</span>
            </td>
            <td>${instText}</td>
            <td>${contactParts.join("<br>") || "—"}</td>
            <td>${escapeHtml(u.course_count ?? 0)} курс. / ${escapeHtml(u.materials_count ?? 0)} файл.</td>
            <td>${aiBadge}</td>
            <td>${formatDate(u.last_paired_at || u.created_at)}</td>
          </tr>`;
      })
      .join("");
  }

  function renderMaterials(materials) {
    if (!materials.length) {
      materialsTbodyEl.innerHTML = '<tr><td colspan="6">Матеріалів не знайдено.</td></tr>';
      return;
    }
    materialsTbodyEl.innerHTML = materials
      .map((m) => {
        const statePill = m.purged
          ? '<span class="status-pill status-ok">очищено після парсингу</span>'
          : `<span class="status-pill status-warn">${escapeHtml(m.status || "staging")}</span>`;
        const chunksBtn = m.chunks_count > 0
          ? `<button type="button" class="btn btn-sm" data-staging-id="${escapeHtml(m.staging_id)}">Текст (${escapeHtml(m.chunks_count)})</button>`
          : '<span class="mono">0 фрагм.</span>';
        return `
          <tr>
            <td><strong>${escapeHtml(m.filename)}</strong><br><span class="mono">${escapeHtml(m.content_type || "")}</span></td>
            <td>${escapeHtml(m.course_title)}<br><span class="mono">${escapeHtml(m.institution || "—")}</span></td>
            <td>${escapeHtml(m.owner_label)}<br><span class="mono">${escapeHtml(m.owner_id)}</span></td>
            <td>${escapeHtml(formatBytes(m.size_bytes))}<br>${statePill}</td>
            <td>${chunksBtn}</td>
            <td>${formatDate(m.created_at)}</td>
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
          <td>${escapeHtml(c.institution || "—")}</td>
          <td>${escapeHtml(c.owner_label || c.owner_id)}<br><span class="mono">${escapeHtml(c.owner_id)}</span></td>
          <td>${escapeHtml(c.topic_count ?? 0)} тем / ${escapeHtml(c.materials_count ?? 0)} файл.</td>
          <td>${formatDate(c.updated_at)}</td>
        </tr>`
      )
      .join("");
  }

  async function openChunksDialog(stagingId) {
    chunksTitle.textContent = "Завантаження...";
    chunksMeta.textContent = "";
    chunksBody.innerHTML = "";
    if (typeof chunksDialog.showModal === "function") {
      chunksDialog.showModal();
    }
    const res = await apiJson(`/api/admin/materials/${encodeURIComponent(stagingId)}/chunks`);
    if (!res.ok || !res.data) {
      chunksTitle.textContent = "Помилка";
      chunksBody.innerHTML = "<p>Не вдалося завантажити фрагменти матеріалу.</p>";
      return;
    }
    chunksTitle.textContent = res.data.filename || "Матеріал";
    chunksMeta.textContent = `${res.data.content_type || ""} · ${formatBytes(res.data.size_bytes)}`;
    const chunks = res.data.chunks || [];
    chunksBody.innerHTML = chunks.length
      ? chunks
          .map(
            (ch) => `
            <div class="chunk-item">
              <h4>${escapeHtml(ch.heading || ch.chunk_id)}</h4>
              <pre>${escapeHtml(ch.content_text || "")}</pre>
            </div>`
          )
          .join("")
      : "<p>Витягнутого тексту не знайдено.</p>";
  }

  async function loadUsers(query = "") {
    const res = await apiJson(`/api/admin/users?limit=200&q=${encodeURIComponent(query)}`);
    if (res.ok && res.data) {
      renderUsers(res.data.users || []);
    }
  }

  async function loadMaterials(query = "") {
    const res = await apiJson(`/api/admin/materials?limit=100&q=${encodeURIComponent(query)}`);
    if (res.ok && res.data) {
      renderMaterials(res.data.materials || []);
    }
  }

  async function loadAll() {
    const [ov, us, ma, co] = await Promise.all([
      apiJson("/api/admin/overview"),
      apiJson(`/api/admin/users?limit=200&q=${encodeURIComponent(userSearchEl.value || "")}`),
      apiJson(`/api/admin/materials?limit=100&q=${encodeURIComponent(materialSearchEl.value || "")}`),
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
    renderMaterials((ma.ok && ma.data && ma.data.materials) || []);
    renderCourses((co.ok && co.data && co.data.courses) || []);
  }

  let userSearchTimer = null;
  userSearchEl.addEventListener("input", () => {
    clearTimeout(userSearchTimer);
    userSearchTimer = setTimeout(() => loadUsers(userSearchEl.value || ""), 220);
  });

  let matSearchTimer = null;
  materialSearchEl.addEventListener("input", () => {
    clearTimeout(matSearchTimer);
    matSearchTimer = setTimeout(() => loadMaterials(materialSearchEl.value || ""), 220);
  });

  materialsTbodyEl.addEventListener("click", (ev) => {
    const btn = ev.target.closest("[data-staging-id]");
    if (btn) {
      openChunksDialog(btn.getAttribute("data-staging-id"));
    }
  });

  chunksClose.addEventListener("click", () => {
    if (typeof chunksDialog.close === "function") chunksDialog.close();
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
