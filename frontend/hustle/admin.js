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
  const materialsGroupsEl = document.getElementById("materials-groups");
  const coursesClustersEl = document.getElementById("courses-clusters");
  const coursesTableWrapEl = document.getElementById("courses-table-wrap");
  const coursesTbodyEl = document.getElementById("courses-tbody");
  const coursesViewToggleBtn = document.getElementById("courses-view-toggle");
  const usersCountChip = document.getElementById("users-count-chip");
  const materialsCountChip = document.getElementById("materials-count-chip");
  const coursesCountChip = document.getElementById("courses-count-chip");
  const userSearchEl = document.getElementById("user-search");
  const materialSearchEl = document.getElementById("material-search");
  const toggleAllCoursesBtn = document.getElementById("toggle-all-courses-btn");
  const refreshBtn = document.getElementById("refresh-btn");
  const testMoodleBtn = document.getElementById("test-moodle-btn");
  const clearCacheBtn = document.getElementById("clear-cache-btn");
  const chunksDialog = document.getElementById("chunks-dialog");
  const chunksTitle = document.getElementById("chunks-title");
  const chunksMeta = document.getElementById("chunks-meta");
  const chunksBody = document.getElementById("chunks-body");
  const chunksClose = document.getElementById("chunks-close");
  const driveKvEl = document.getElementById("drive-kv");
  const driveFeedbackEl = document.getElementById("drive-feedback");
  const driveBackfillBtn = document.getElementById("drive-backfill-btn");
  const driveRetryBtn = document.getElementById("drive-retry-btn");
  const driveConfigForm = document.getElementById("drive-config-form");
  const driveRootInput = document.getElementById("drive-root-input");
  const driveCidInput = document.getElementById("drive-cid-input");
  const driveCsecInput = document.getElementById("drive-csec-input");
  const driveRtokInput = document.getElementById("drive-rtok-input");
  const userProfileDialog = document.getElementById("user-profile-dialog");
  const userProfileTitle = document.getElementById("user-profile-title");
  const userProfileMeta = document.getElementById("user-profile-meta");
  const userProfileTabs = document.getElementById("user-profile-tabs");
  const userProfileBody = document.getElementById("user-profile-body");
  const userProfileClose = document.getElementById("user-profile-close");

  let state = {
    selectedInst: "ALL",
    allExpanded: false,
    coursesAsTable: false,
    overview: null,
    users: [],
    materials: [],
    courses: [],
    activeProfile: null,
    activeProfileTab: "deadlines",
  };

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
  }

  function renderInstitutionTabs() {
    const insts = (state.overview && state.overview.institutions) || [];
    const tabs = [
      { key: "ALL", label: `Усі заклади (${state.users.length})` },
      ...insts.map((i) => ({
        key: i.label,
        label: `${i.label} · ${i.users} кор. / ${i.courses} курс.`,
      })),
    ];
    const hasUnassigned = state.users.some((u) => !(u.institutions && u.institutions.length));
    if (hasUnassigned) {
      tabs.push({ key: "NONE", label: "Без закладу" });
    }
    institutionsEl.innerHTML = tabs
      .map(
        (t) =>
          `<button type="button" class="inst-tab${state.selectedInst === t.key ? " active" : ""}" data-inst="${escapeHtml(t.key)}">${escapeHtml(t.label)}</button>`
      )
      .join("");
  }

  function matchesInstitution(itemInsts) {
    if (state.selectedInst === "ALL") return true;
    const list = Array.isArray(itemInsts) ? itemInsts : [itemInsts].filter((x) => x && x !== "—");
    if (state.selectedInst === "NONE") return list.length === 0;
    return list.includes(state.selectedInst);
  }

  function renderUsers() {
    const query = (userSearchEl.value || "").trim().toLowerCase();
    const filtered = state.users.filter((u) => {
      if (!matchesInstitution(u.institutions || [])) return false;
      if (!query) return true;
      const hay = [
        u.owner_id,
        u.email || "",
        u.fullname || "",
        u.moodle_username || "",
        (u.institutions || []).join(" "),
        u.auth_type || "",
      ]
        .join(" ")
        .toLowerCase();
      return hay.includes(query);
    });

    usersCountChip.textContent = filtered.length;
    if (!filtered.length) {
      usersTbodyEl.innerHTML = '<tr><td colspan="6">Користувачів не знайдено.</td></tr>';
      return;
    }

    usersTbodyEl.innerHTML = filtered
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
              <button type="button" class="user-link-btn" data-open-user="${escapeHtml(u.owner_id)}">${escapeHtml(displayName)}</button>
              <span class="auth-tag">${escapeHtml(u.auth_type || "—")}</span>
              <br><span class="mono">${escapeHtml(u.owner_id)}</span>
            </td>
            <td>${instText}</td>
            <td>${contactParts.join("<br>") || "—"}</td>
            <td>${escapeHtml(u.course_count ?? 0)} курс. / ${escapeHtml(u.materials_count ?? 0)} файл.</td>
            <td>${aiBadge}</td>
            <td>
              <div style="display:flex;align-items:center;justify-content:space-between;gap:0.5rem;flex-wrap:wrap;">
                <span>${formatDate(u.last_paired_at || u.created_at)}</span>
                <button type="button" class="btn btn-sm" data-open-user="${escapeHtml(u.owner_id)}">Профіль →</button>
              </div>
            </td>
          </tr>`;
      })
      .join("");
  }

  function renderMaterialsByCourse() {
    const query = (materialSearchEl.value || "").trim().toLowerCase();
    const filtered = state.materials.filter((m) => {
      if (!matchesInstitution(m.institution)) return false;
      if (!query) return true;
      const hay = [
        m.filename,
        m.course_title,
        m.institution,
        m.owner_label,
        m.owner_id,
      ]
        .join(" ")
        .toLowerCase();
      return hay.includes(query);
    });

    materialsCountChip.textContent = filtered.length;
    if (!filtered.length) {
      materialsGroupsEl.innerHTML = '<p style="margin:0;color:var(--muted);">Матеріалів не знайдено.</p>';
      return;
    }

    const groupsMap = new Map();
    for (const m of filtered) {
      const key = `${m.owner_id}::${m.course_id}`;
      if (!groupsMap.has(key)) {
        groupsMap.set(key, {
          key,
          course_id: m.course_id,
          course_title: m.course_title,
          institution: m.institution,
          owner_label: m.owner_label,
          owner_id: m.owner_id,
          total_bytes: 0,
          latest_at: m.created_at || "",
          items: [],
        });
      }
      const g = groupsMap.get(key);
      g.items.push(m);
      g.total_bytes += Number(m.size_bytes || 0);
      if ((m.created_at || "") > g.latest_at) g.latest_at = m.created_at || "";
    }

    const groups = Array.from(groupsMap.values());
    const shouldAutoOpen = Boolean(query) || state.allExpanded;

    materialsGroupsEl.innerHTML = groups
      .map((g, idx) => {
        const isOpen = shouldAutoOpen || idx === 0;
        const rowsHtml = g.items
          .map((m) => {
            const statePill = m.status === "parsed_module"
              ? '<span class="status-pill status-ok">модуль Moodle</span>'
              : (m.purged
                  ? '<span class="status-pill status-ok">очищено після парсингу</span>'
                  : `<span class="status-pill status-warn">${escapeHtml(m.status || "staging")}</span>`);
            const chunksBtn = m.chunks_count > 0
              ? `<button type="button" class="btn btn-sm" data-staging-id="${escapeHtml(m.staging_id)}">Текст (${escapeHtml(m.chunks_count)})</button>`
              : '<span class="mono">0 фрагм.</span>';
            return `
              <tr>
                <td><strong>${escapeHtml(m.filename)}</strong><br><span class="mono">${escapeHtml(m.content_type || "")}</span></td>
                <td>${escapeHtml(formatBytes(m.size_bytes))}</td>
                <td>${statePill}</td>
                <td>${chunksBtn}</td>
                <td>${formatDate(m.created_at)}</td>
              </tr>`;
          })
          .join("");

        return `
          <details class="course-group"${isOpen ? " open" : ""}>
            <summary class="course-group-summary">
              <div class="course-group-title">
                <strong>${escapeHtml(g.course_title)}</strong>
                <span class="mono">#${escapeHtml(g.course_id)}</span>
                <span class="auth-tag">${escapeHtml(g.institution || "—")}</span>
              </div>
              <div class="course-group-meta">
                <span>${escapeHtml(g.owner_label)}</span>
                <span><strong>${escapeHtml(g.items.length)}</strong> файл. (${escapeHtml(formatBytes(g.total_bytes))})</span>
                <span>${formatDate(g.latest_at)}</span>
              </div>
            </summary>
            <div class="course-group-body">
              <div class="table-wrap">
                <table>
                  <thead>
                    <tr>
                      <th>Файл</th>
                      <th>Розмір</th>
                      <th>Стан</th>
                      <th>Витягнутий текст</th>
                      <th>Дата</th>
                    </tr>
                  </thead>
                  <tbody>${rowsHtml}</tbody>
                </table>
              </div>
            </div>
          </details>`;
      })
      .join("");
  }

  function renderCourses() {
    const filtered = state.courses.filter((c) => matchesInstitution(c.institution));

    coursesTbodyEl.innerHTML = filtered.length
      ? filtered
          .map(
            (c) => `
            <tr>
              <td><strong>${escapeHtml(c.title)}</strong> <span class="mono">#${escapeHtml(c.course_id)}</span>${c.shortname && c.shortname !== c.title ? `<br><span class="mono">${escapeHtml(c.shortname)}</span>` : ""}</td>
              <td>${escapeHtml(c.institution || "—")}</td>
              <td>${escapeHtml(c.owner_label || c.owner_id)}<br><span class="mono">${escapeHtml(c.owner_id)}</span></td>
              <td>${escapeHtml(c.topic_count ?? 0)} тем / ${escapeHtml(c.materials_count ?? 0)} файл. / ${escapeHtml(c.chunks_count ?? 0)} фрагм.</td>
              <td>${formatDate(c.updated_at)}</td>
            </tr>`
          )
          .join("")
      : '<tr><td colspan="5">Курсів не знайдено.</td></tr>';

    const instGroups = new Map();
    let uniqueCourseClusters = 0;
    for (const c of filtered) {
      const inst = c.institution || "Без закладу";
      if (!instGroups.has(inst)) instGroups.set(inst, new Map());
      const byCode = instGroups.get(inst);
      const codeKey = String(c.course_id);
      if (!byCode.has(codeKey)) {
        uniqueCourseClusters += 1;
        byCode.set(codeKey, {
          course_id: c.course_id,
          shortname: c.shortname || "",
          title: c.title || `Course #${c.course_id}`,
          topics_sum: 0,
          files_sum: 0,
          chunks_sum: 0,
          owners: [],
        });
      }
      const cl = byCode.get(codeKey);
      cl.topics_sum += Number(c.topic_count || 0);
      cl.files_sum += Number(c.materials_count || 0);
      cl.chunks_sum += Number(c.chunks_count || 0);
      const ownerName = c.owner_label || c.owner_id;
      if (!cl.owners.includes(ownerName)) cl.owners.push(ownerName);
      if (c.shortname && c.shortname !== cl.title && !cl.shortname) cl.shortname = c.shortname;
    }

    coursesCountChip.textContent = state.coursesAsTable ? filtered.length : uniqueCourseClusters;
    coursesClustersEl.hidden = state.coursesAsTable;
    coursesTableWrapEl.hidden = !state.coursesAsTable;

    if (!instGroups.size) {
      coursesClustersEl.innerHTML = '<p style="margin:0;color:var(--muted);">Курсів не знайдено.</p>';
      return;
    }

    coursesClustersEl.innerHTML = Array.from(instGroups.entries())
      .map(([inst, byCode]) => {
        const clusters = Array.from(byCode.values()).sort((a, b) => b.owners.length - a.owners.length || a.course_id - b.course_id);
        const cardsHtml = clusters
          .map((cl) => {
            const codeLabel = cl.shortname && cl.shortname !== cl.title
              ? `#${cl.course_id} · ${cl.shortname}`
              : `#${cl.course_id}`;
            const ownersHtml = cl.owners
              .map((o) => `<span class="cluster-owner-chip">${escapeHtml(o)}</span>`)
              .join("");
            return `
              <div class="cluster-card">
                <div class="cluster-code-row">
                  <span class="cluster-code-badge">${escapeHtml(codeLabel)}</span>
                  <span class="cluster-meta"><strong>${escapeHtml(cl.owners.length)}</strong> студ.</span>
                </div>
                <div><strong>${escapeHtml(cl.title)}</strong></div>
                <div class="cluster-meta">${escapeHtml(cl.topics_sum)} тем · ${escapeHtml(cl.files_sum)} файл. · ${escapeHtml(cl.chunks_sum)} фрагм.</div>
                <div class="cluster-owners">${ownersHtml}</div>
              </div>`;
          })
          .join("");
        return `
          <div class="cluster-inst-block">
            <div class="cluster-inst-head">
              <h3>${escapeHtml(inst)}</h3>
              <span class="cluster-meta">${escapeHtml(clusters.length)} унікальних курсів</span>
            </div>
            <div class="cluster-grid">${cardsHtml}</div>
          </div>`;
      })
      .join("");
  }

  function renderAllLists() {
    renderInstitutionTabs();
    renderUsers();
    renderMaterialsByCourse();
    renderCourses();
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

  function renderDriveStatus(drv) {
    if (!driveKvEl || !drv) return;
    const q = drv.queue || {};
    const m = drv.mirrored || {};
    const statusPill = drv.connected
      ? `<span class="status-pill status-ok">Підключено${drv.connected_email ? ` (${escapeHtml(drv.connected_email)})` : ""}</span>`
      : '<span class="status-pill status-warn">Потрібна авторизація</span>';
    const folderHtml = drv.root_folder_id
      ? `<a class="mono" href="${escapeHtml(drv.root_folder_url)}" target="_blank" rel="noopener noreferrer">${escapeHtml(drv.root_folder_id)}</a>`
      : "—";
    const errHtml = (drv.recent_errors && drv.recent_errors.length)
      ? `<span class="status-pill status-err">${escapeHtml(drv.recent_errors[0].last_error)}</span>`
      : "—";
    driveKvEl.innerHTML = `
      <dt>Стан</dt><dd>${statusPill} ${drv.worker_running ? '<span class="status-pill status-ok">Worker OK</span>' : ""}</dd>
      <dt>Цільова папка Drive</dt><dd>${folderHtml}</dd>
      <dt>Черга синхронізації</dt><dd>Очікує: <strong>${escapeHtml(q.pending ?? 0)}</strong> · В обробці: <strong>${escapeHtml(q.processing ?? 0)}</strong> · Готово: <strong>${escapeHtml(q.done ?? 0)}</strong> · Помилки: <strong>${escapeHtml(q.failed ?? 0)}</strong></dd>
      <dt>Дедупліковані файли</dt><dd>${escapeHtml(m.deduped_raw_files ?? 0)} (${escapeHtml(formatBytes(m.deduped_raw_bytes))}) · Студентські файли: ${escapeHtml(m.student_files ?? 0)} (${escapeHtml(formatBytes(m.student_bytes))})</dd>
      <dt>OAuth Callback URI</dt><dd class="mono">${escapeHtml(drv.oauth_callback_url || "—")}</dd>
      <dt>Остання помилка</dt><dd>${errHtml}</dd>
    `;
    if (driveRootInput && !driveRootInput.value && drv.root_folder_id) {
      driveRootInput.value = drv.root_folder_id;
    }
  }

  async function loadAll() {
    const [ov, us, ma, co, dr] = await Promise.all([
      apiJson("/api/admin/overview"),
      apiJson("/api/admin/users?limit=500"),
      apiJson("/api/admin/materials?limit=1500"),
      apiJson("/api/admin/courses?limit=500"),
      apiJson("/api/admin/drive/status"),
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
    state.overview = ov.data;
    state.users = (us.ok && us.data && us.data.users) || [];
    state.materials = (ma.ok && ma.data && ma.data.materials) || [];
    state.courses = (co.ok && co.data && co.data.courses) || [];
    renderOverview(ov.data);
    if (dr.ok && dr.data) renderDriveStatus(dr.data);
    renderAllLists();
  }

  institutionsEl.addEventListener("click", (ev) => {
    const tab = ev.target.closest("[data-inst]");
    if (!tab) return;
    state.selectedInst = tab.getAttribute("data-inst") || "ALL";
    renderAllLists();
  });

  userSearchEl.addEventListener("input", () => renderUsers());
  materialSearchEl.addEventListener("input", () => renderMaterialsByCourse());

  toggleAllCoursesBtn.addEventListener("click", () => {
    state.allExpanded = !state.allExpanded;
    toggleAllCoursesBtn.textContent = state.allExpanded ? "Згорнути всі" : "Розгорнути всі";
    renderMaterialsByCourse();
  });

  coursesViewToggleBtn.addEventListener("click", () => {
    state.coursesAsTable = !state.coursesAsTable;
    coursesViewToggleBtn.textContent = state.coursesAsTable ? "Показати кластери" : "Показати таблицею";
    renderCourses();
  });

  materialsGroupsEl.addEventListener("click", (ev) => {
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

  if (driveBackfillBtn) {
    driveBackfillBtn.addEventListener("click", async () => {
      driveBackfillBtn.disabled = true;
      driveFeedbackEl.hidden = false;
      driveFeedbackEl.textContent = "Додаю наявні матеріали до черги Drive...";
      const res = await apiJson("/api/admin/drive/backfill", { method: "POST" });
      driveBackfillBtn.disabled = false;
      if (res.ok && res.data) {
        const q = res.data.queued || {};
        driveFeedbackEl.textContent = `Додано в чергу — тем: ${q.topic_mixes ?? 0}, іспит: ${q.exam_mixes ?? 0}, чанків: ${q.chunks ?? 0}, підручників: ${q.textbooks ?? 0}, URL: ${q.urls ?? 0}.`;
        if (res.data.drive) renderDriveStatus(res.data.drive);
      } else {
        driveFeedbackEl.textContent = "Не вдалося запустити бекфіл.";
      }
    });
  }

  if (driveRetryBtn) {
    driveRetryBtn.addEventListener("click", async () => {
      driveRetryBtn.disabled = true;
      const res = await apiJson("/api/admin/drive/retry-failed", { method: "POST" });
      driveRetryBtn.disabled = false;
      driveFeedbackEl.hidden = false;
      driveFeedbackEl.textContent = res.ok && res.data
        ? `Повторно поставлено в чергу: ${res.data.retried ?? 0}`
        : "Помилка при повторі.";
      if (res.ok && res.data && res.data.drive) renderDriveStatus(res.data.drive);
    });
  }

  if (driveConfigForm) {
    driveConfigForm.addEventListener("submit", async (ev) => {
      ev.preventDefault();
      driveFeedbackEl.hidden = false;
      driveFeedbackEl.textContent = "Перевіряю доступ до Google Drive...";
      const payload = { verify: true };
      if (driveRootInput.value.trim()) payload.root_folder_id = driveRootInput.value.trim();
      if (driveCidInput.value.trim()) payload.client_id = driveCidInput.value.trim();
      if (driveCsecInput.value.trim()) payload.client_secret = driveCsecInput.value.trim();
      if (driveRtokInput.value.trim()) payload.refresh_token = driveRtokInput.value.trim();
      const res = await apiJson("/api/admin/drive/config", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      driveCsecInput.value = "";
      driveRtokInput.value = "";
      if (res.ok && res.data) {
        driveFeedbackEl.textContent = `Збережено${res.data.folder_name ? ` — папка «${res.data.folder_name}» доступна` : ""}.`;
        if (res.data.drive) renderDriveStatus(res.data.drive);
      } else {
        const msg = (res.data && res.data.detail) || "Помилка перевірки налаштувань Drive.";
        driveFeedbackEl.textContent = String(msg);
      }
    });
  }

  function renderUserProfileTab() {
    const p = state.activeProfile;
    if (!p || !userProfileBody) return;
    const tab = state.activeProfileTab || "deadlines";
    if (userProfileTabs) {
      userProfileTabs.querySelectorAll("[data-profile-tab]").forEach((btn) => {
        btn.classList.toggle("active", btn.getAttribute("data-profile-tab") === tab);
      });
    }

    const dl = p.deadlines || {};
    const gr = p.grades || {};
    const courses = p.courses || [];
    const notes = p.notes || [];
    const act = p.study_activity || {};
    const cal = p.calendar || {};

    if (tab === "deadlines") {
      const moodleList = dl.moodle_assignments || [];
      const calEvents = dl.calendar_events || [];
      const reviews = new Map(
        (dl.deadline_reviews || []).map((r) => [`${r.course_id}:${r.assignment_id}`, r.decision])
      );

      const moodleHtml = moodleList.length
        ? `<div class="table-wrap"><table>
            <thead><tr><th>Завдання</th><th>Курс</th><th>Дедлайн</th><th>Статус</th></tr></thead>
            <tbody>${moodleList
              .map((a) => {
                const rev = reviews.get(`${a.course_id}:${a.id}`);
                let statusHtml = a.submissions_open === false
                  ? '<span class="status-pill status-warn">Закрито</span>'
                  : '<span class="status-pill">Відкрито / дата</span>';
                if (a.nosubmissions) statusHtml = '<span class="status-pill">Без здачі онлайн</span>';
                if (rev) statusHtml += ` <span class="auth-tag">${escapeHtml(rev)}</span>`;
                return `<tr>
                  <td><strong>${escapeHtml(a.name || "Завдання")}</strong></td>
                  <td>${escapeHtml(a.course_name || `#${a.course_id || "?"}`)}</td>
                  <td>${escapeHtml(a.duedate_formatted || (a.duedate ? formatDate(new Date(a.duedate * 1000).toISOString()) : "Без дати"))}</td>
                  <td>${statusHtml}</td>
                </tr>`;
              })
              .join("")}</tbody></table></div>`
        : '<p style="color:var(--muted);margin:0 0 1rem;">Немає кешованих Moodle-дедлайнів (з’являться після перегляду дедлайнів користувачем).</p>';

      const calHtml = calEvents.length
        ? `<div class="table-wrap"><table>
            <thead><tr><th>Подія / дедлайн</th><th>Джерело</th><th>Початок</th><th>Статус</th></tr></thead>
            <tbody>${calEvents
              .map(
                (e) => `<tr>
                  <td><strong>${escapeHtml(e.title)}</strong>${e.course_id ? `<br><span class="mono">course #${escapeHtml(e.course_id)}</span>` : ""}</td>
                  <td><span class="auth-tag">${escapeHtml(e.source_type || "—")}</span></td>
                  <td>${formatDate(e.start_at)}</td>
                  <td>${escapeHtml(e.status || "—")}</td>
                </tr>`
              )
              .join("")}</tbody></table></div>`
        : '<p style="color:var(--muted);margin:0;">Немає подій у календарі.</p>';

      userProfileBody.innerHTML = `
        <h4 class="profile-section-title">Дедлайни Moodle (${moodleList.length})${dl.moodle_assignments_updated_at ? ` · оновлено ${formatDate(dl.moodle_assignments_updated_at)}` : ""}</h4>
        ${moodleHtml}
        <h4 class="profile-section-title" style="margin-top:1rem;">Календарні події та дедлайни (${calEvents.length})</h4>
        ${calHtml}
      `;
      return;
    }

    if (tab === "grades") {
      const gradeCourses = gr.courses || [];
      if (!gradeCourses.length) {
        userProfileBody.innerHTML =
          '<p style="color:var(--muted);margin:0;">Оцінки ще не кешовані (користувач має відкрити розділ «Оцінки» у своєму просторі, оскільки сервер не зберігає паролі/MoodleSession).</p>';
        return;
      }
      userProfileBody.innerHTML = gradeCourses
        .map((cg, idx) => {
          const items = cg.grade_items || [];
          const rowsHtml = items
            .map((it) => {
              const range = it.grademin != null || it.grademax != null ? `${it.grademin ?? "—"}–${it.grademax ?? "—"}` : "—";
              return `<tr>
                <td><strong>${escapeHtml(it.itemname || "—")}</strong>${it.itemtype ? ` <span class="auth-tag">${escapeHtml(it.itemtype)}</span>` : ""}${it.feedback ? `<div style="color:var(--muted);font-size:0.8rem;margin-top:0.2rem;">${escapeHtml(it.feedback)}</div>` : ""}</td>
                <td><strong>${escapeHtml(it.gradeformatted ?? "—")}</strong></td>
                <td>${escapeHtml(range)}</td>
                <td>${escapeHtml(it.percentageformatted || "—")}</td>
              </tr>`;
            })
            .join("");
          return `<details class="profile-grade-card" ${idx < 3 ? "open" : ""}>
            <summary>${escapeHtml(cg.course_fullname)} (${items.length})${cg.updated_at ? ` · ${formatDate(cg.updated_at)}` : ""}</summary>
            <div class="table-wrap" style="margin-top:0.6rem;">
              <table>
                <thead><tr><th>Елемент</th><th>Оцінка</th><th>Діапазон</th><th>%</th></tr></thead>
                <tbody>${rowsHtml}</tbody>
              </table>
            </div>
          </details>`;
        })
        .join("");
      return;
    }

    if (tab === "courses") {
      const coursesHtml = courses.length
        ? `<div class="table-wrap"><table>
            <thead><tr><th>Курс</th><th>Заклад</th><th>Теми / Конспекти / Нотатки</th><th>Оновлено</th></tr></thead>
            <tbody>${courses
              .map(
                (c) => `<tr>
                  <td><strong>${escapeHtml(c.title)}</strong>${c.shortname ? `<br><span class="mono">${escapeHtml(c.shortname)}</span>` : ""} <span class="mono">#${escapeHtml(c.course_id)}</span></td>
                  <td>${escapeHtml(c.institution || "—")}</td>
                  <td>${escapeHtml(c.topic_count)} тем · ${escapeHtml(c.mix_count)} міксів · ${escapeHtml(c.notes_count)} нотат. · ${escapeHtml(c.chunks_count)} чанків</td>
                  <td>${formatDate(c.updated_at)}</td>
                </tr>`
              )
              .join("")}</tbody></table></div>`
        : '<p style="color:var(--muted);margin:0 0 1rem;">Курсів немає.</p>';

      const notesHtml = notes.length
        ? notes
            .map(
              (n) => `<div class="chunk-item">
                <h4>${escapeHtml(n.course_title || `Course #${n.course_id}`)} — ${escapeHtml(n.topic_title)}</h4>
                <div class="mono">${formatDate(n.updated_at)}</div>
                <pre class="profile-note-pre">${escapeHtml(n.user_notes)}</pre>
              </div>`
            )
            .join("")
        : '<p style="color:var(--muted);margin:0;">Збережених нотаток немає.</p>';

      userProfileBody.innerHTML = `
        <h4 class="profile-section-title">Курси (${courses.length})</h4>
        ${coursesHtml}
        <h4 class="profile-section-title" style="margin-top:1rem;">Особисті нотатки (${notes.length})</h4>
        ${notesHtml}
      `;
      return;
    }

    const qt = act.quiz_telemetry || {};
    const anki = act.anki || {};
    const mp = act.module_progress || {};
    const mk = act.topic_mistakes || {};
    const oral = act.oral_defense || [];
    const cset = cal.settings;
    const csrc = cal.sources || [];

    const summaryCards = [
      ["Квізи", `${qt.total_answered ?? 0} відп.`, qt.accuracy_pct != null ? `${qt.accuracy_pct}% точності` : "Без спроб"],
      ["Помилки тем", `${mk.unresolved ?? 0} нерозв.`, `Усього: ${mk.total ?? 0}`],
      ["Anki картки", `${anki.total_cards ?? 0} карт.`, `До повторення: ${anki.due_cards ?? 0} · Оглядів: ${anki.review_logs ?? 0}`],
      ["Модулі / Тьютор", `${mp.modules_touched ?? 0} мод.`, mp.avg_tutor_score != null ? `Сер. бал: ${mp.avg_tutor_score}` : `Завершено: ${mp.completed_modules ?? 0}`],
    ]
      .map(
        ([lbl, val, sub]) => `<div class="kpi-card">
          <div class="kpi-label">${escapeHtml(lbl)}</div>
          <div class="kpi-value" style="font-size:1.25rem;">${escapeHtml(val)}</div>
          <div style="font-size:0.78rem;color:var(--muted);margin-top:0.2rem;">${escapeHtml(sub)}</div>
        </div>`
      )
      .join("");

    const oralHtml = oral.length
      ? `<div class="table-wrap"><table>
          <thead><tr><th>Тема</th><th>Питання</th><th>Вердикт</th><th>Дата</th></tr></thead>
          <tbody>${oral
            .map(
              (o) => `<tr>
                <td>${escapeHtml(o.topic_title || `#${o.topic_index}`)}</td>
                <td>${escapeHtml(o.question_text)}</td>
                <td>${o.verdict ? `<span class="auth-tag">${escapeHtml(o.verdict)}</span>` : "—"}</td>
                <td>${formatDate(o.answered_at || o.created_at)}</td>
              </tr>`
            )
            .join("")}</tbody></table></div>`
      : '<p style="color:var(--muted);margin:0;">Сесій усного захисту ще немає.</p>';

    const calSetHtml = cset
      ? `<dl class="kv-list">
          <dt>Часовий пояс</dt><dd class="mono">${escapeHtml(cset.timezone)}</dd>
          <dt>Сон</dt><dd>${cset.sleep_enabled ? `${escapeHtml(cset.sleep_start)} – ${escapeHtml(cset.sleep_end)}` : "Вимкнено"}</dd>
          <dt>Сесія / Макс. на день</dt><dd>${escapeHtml(cset.default_session_minutes)} хв / ${escapeHtml(cset.max_daily_study_minutes)} хв</dd>
          <dt>Джерела календаря</dt><dd>${csrc.length ? csrc.map((s) => `${escapeHtml(s.provider)}: ${escapeHtml(s.title)}`).join("; ") : "Немає"}</dd>
        </dl>`
      : '<p style="color:var(--muted);margin:0;">Налаштування календаря ще не змінювалися.</p>';

    userProfileBody.innerHTML = `
      <div class="profile-summary-grid">${summaryCards}</div>
      <h4 class="profile-section-title">Усний захист (${oral.length})</h4>
      ${oralHtml}
      <h4 class="profile-section-title" style="margin-top:1rem;">Календар і розклад</h4>
      ${calSetHtml}
    `;
  }

  async function openUserProfile(ownerId) {
    if (!userProfileDialog) return;
    state.activeProfile = null;
    state.activeProfileTab = "deadlines";
    userProfileTitle.textContent = "Завантаження профілю...";
    userProfileMeta.innerHTML = `<span class="mono">${escapeHtml(ownerId)}</span>`;
    userProfileBody.innerHTML = '<p style="margin:0;">Завантажую дані користувача...</p>';
    if (typeof userProfileDialog.showModal === "function") {
      userProfileDialog.showModal();
    } else {
      userProfileDialog.setAttribute("open", "open");
    }

    const res = await apiJson(`/api/admin/user-profile?owner_id=${encodeURIComponent(ownerId)}`);
    if (!res.ok || !res.data) {
      userProfileTitle.textContent = "Не вдалося завантажити профіль";
      userProfileBody.innerHTML = `<p style="color:var(--err);">${escapeHtml((res.data && res.data.detail) || "Помилка запиту.")}</p>`;
      return;
    }

    const data = res.data;
    const u = data.user || {};
    state.activeProfile = data;
    const displayName = u.fullname || u.email || (u.moodle_username ? `@${u.moodle_username}` : u.owner_id);
    userProfileTitle.textContent = displayName;

    const badges = [
      `<span class="auth-tag">${escapeHtml(u.auth_type || "—")}</span>`,
      u.email ? `<span>${escapeHtml(u.email)}</span>` : "",
      u.moodle_username ? `<span class="mono">@${escapeHtml(u.moodle_username)}</span>` : "",
      u.moodle_user_id ? `<span class="mono">Moodle ID ${escapeHtml(u.moodle_user_id)}</span>` : "",
      ...(u.institutions || []).map((inst) => `<span class="cluster-owner-chip">${escapeHtml(inst)}</span>`),
      u.has_personal_ai_key
        ? `<span class="status-pill status-ok">AI: ${escapeHtml(u.personal_ai_model || "OK")}</span>`
        : '<span class="status-pill status-warn">AI: серверний/немає</span>',
    ].filter(Boolean);
    userProfileMeta.innerHTML = badges.join(" ");

    if (userProfileTabs) {
      const dlCount = (data.deadlines?.moodle_assignments?.length || 0) + (data.deadlines?.calendar_events?.length || 0);
      const grCount = data.grades?.total_items || 0;
      const crCount = data.courses?.length || 0;
      const labels = {
        deadlines: `Дедлайни (${dlCount})`,
        grades: `Оцінки (${grCount})`,
        courses: `Курси і нотатки (${crCount})`,
        activity: "Активність і налаштування",
      };
      userProfileTabs.querySelectorAll("[data-profile-tab]").forEach((btn) => {
        const key = btn.getAttribute("data-profile-tab");
        if (labels[key]) btn.textContent = labels[key];
      });
    }
    renderUserProfileTab();
  }

  if (usersTbodyEl) {
    usersTbodyEl.addEventListener("click", (ev) => {
      const btn = ev.target.closest("[data-open-user]");
      if (btn) openUserProfile(btn.getAttribute("data-open-user"));
    });
  }

  if (userProfileTabs) {
    userProfileTabs.addEventListener("click", (ev) => {
      const tab = ev.target.closest("[data-profile-tab]");
      if (!tab) return;
      state.activeProfileTab = tab.getAttribute("data-profile-tab") || "deadlines";
      renderUserProfileTab();
      tab.focus();
    });
  }

  if (userProfileClose) {
    userProfileClose.addEventListener("click", () => {
      if (typeof userProfileDialog.close === "function") userProfileDialog.close();
      else userProfileDialog.removeAttribute("open");
    });
  }

  loadAll();
})();
