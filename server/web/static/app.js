(() => {
  "use strict";

  const state = {
    user: null,
    csrfToken: "",
    app: { header_name: "DisasterMan", default_theme: "orange", cron_schedule: "0 4 * * *", resolved_mode: "pull" },
    currentView: "dashboard",
    selectedNode: null,
    browseAt: "now",
    browsePath: "",
    dashboard: null,
    nodeDetail: null,
    pollTimer: null,
    modalPollTimer: null,
    modalGeneration: 0,
  };

  // ---------- Helpers ----------
  const $ = (sel) => document.querySelector(sel);
  const esc = (s) =>
    String(s ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");

  function formatBytes(bytes) {
    if (bytes === null || bytes === undefined || isNaN(bytes)) return "—";
    const units = ["B", "KB", "MB", "GB", "TB"];
    let val = Number(bytes);
    let idx = 0;
    while (val >= 1024 && idx < units.length - 1) {
      val /= 1024;
      idx++;
    }
    return `${val.toFixed(idx === 0 ? 0 : 1)} ${units[idx]}`;
  }

  function formatDate(iso) {
    if (!iso) return "Nunca";
    try {
      const d = new Date(iso);
      return d.toLocaleString("es-ES", {
        year: "numeric",
        month: "2-digit",
        day: "2-digit",
        hour: "2-digit",
        minute: "2-digit",
        second: "2-digit",
      });
    } catch {
      return iso;
    }
  }

  function toast(message, kind = "info") {
    const el = document.createElement("div");
    el.className = `toast ${kind === "error" ? "toast-error" : kind === "success" ? "toast-success" : ""}`;
    el.textContent = message;
    $("#toast-container").appendChild(el);
    setTimeout(() => el.remove(), 4200);
  }

  function hasRole(...roles) {
    return state.user && roles.includes(state.user.role);
  }

  async function api(path, options = {}) {
    const method = options.method || "GET";
    const headers = Object.assign({}, options.headers || {});
    if (options.body !== undefined) {
      headers["Content-Type"] = "application/json";
    }
    if (method !== "GET" && method !== "HEAD" && state.csrfToken) {
      headers["X-CSRF-Token"] = state.csrfToken;
    }
    const resp = await fetch(path, {
      method,
      headers,
      body: options.body !== undefined ? JSON.stringify(options.body) : undefined,
      credentials: "same-origin",
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      if (resp.status === 401 && path !== "/api/auth/login") {
        showLogin();
      }
      throw new Error(data.error || `Error HTTP ${resp.status}`);
    }
    return data;
  }

  // ---------- Modal ----------
  function openModal(title, bodyHtml, footerHtml = "") {
    stopModalPoll();
    state.modalGeneration += 1;
    $("#modal-title").textContent = title;
    $("#modal-body").innerHTML = bodyHtml;
    $("#modal-footer").innerHTML = footerHtml;
    $("#modal-backdrop").classList.remove("hidden");
  }

  function closeModal() {
    stopModalPoll();
    state.modalGeneration += 1;
    $("#modal-backdrop").classList.add("hidden");
    $("#modal-body").innerHTML = "";
    $("#modal-footer").innerHTML = "";
  }

  function stopModalPoll() {
    if (state.modalPollTimer) {
      clearTimeout(state.modalPollTimer);
      state.modalPollTimer = null;
    }
  }

  // ---------- Auth & Shell ----------
  function applyAppMeta(meta) {
    if (!meta) return;
    state.app = meta;
    document.body.dataset.theme = meta.default_theme || "orange";
    const name = meta.header_name || "DisasterMan";
    document.title = `${name} — Panel Docker Swarm`;
    $("#login-title").textContent = name;
    $("#app-header-name").textContent = name;
    $("#app-mode-badge").textContent = `Swarm ${meta.resolved_mode || "pull"}`;
  }

  function applyRoleVisibility() {
    document.querySelectorAll("[data-roles]").forEach((el) => {
      const allowed = el.dataset.roles.split(",");
      el.classList.toggle("hidden", !state.user || !allowed.includes(state.user.role));
    });
  }

  function showLogin() {
    stopPolling();
    state.user = null;
    state.csrfToken = "";
    $("#app-shell").classList.add("hidden");
    $("#login-view").classList.remove("hidden");
    $("#login-error").classList.add("hidden");
    $("#login-password").value = "";
    $("#login-username").focus();
  }

  function showApp() {
    $("#login-view").classList.add("hidden");
    $("#app-shell").classList.remove("hidden");
    $("#current-username").textContent = state.user.username;
    $("#current-role").textContent = state.user.role;
    $("#user-avatar").textContent = (state.user.username || "U").slice(0, 1);
    applyRoleVisibility();
    navigate("dashboard");
  }

  function stopPolling() {
    if (state.pollTimer) {
      clearTimeout(state.pollTimer);
      state.pollTimer = null;
    }
  }

  function navigate(view, opts = {}) {
    stopPolling();
    state.currentView = view;
    if (opts.node !== undefined) {
      state.selectedNode = opts.node;
      state.browseAt = opts.at || "now";
      state.browsePath = opts.path || "";
    }
    $("#sidebar").classList.remove("open");

    document.querySelectorAll(".nav-item").forEach((btn) => {
      const target = view === "node" ? "dashboard" : view;
      btn.classList.toggle("active", btn.dataset.view === target);
    });

    const titles = {
      dashboard: "Clúster Docker Swarm",
      node: `Nodo: ${state.selectedNode || ""}`,
      jobs: "Trabajos de Respaldo y Restauración",
      retention: "Política de Retención y Purga",
      smtp: "Notificaciones por Correo (SMTP)",
      users: "Usuarios y Roles",
      audit: "Registro de Auditoría",
    };
    $("#view-title").textContent = titles[view] || "DisasterMan";
    renderCurrentView();
  }

  async function renderCurrentView() {
    const main = $("#main-content");
    main.innerHTML = `<div class="card"><div class="card-body muted">Cargando...</div></div>`;
    try {
      if (state.currentView === "dashboard") await renderDashboard();
      else if (state.currentView === "node") await renderNodeDetail();
      else if (state.currentView === "jobs") await renderJobsView();
      else if (state.currentView === "retention") await renderRetentionView();
      else if (state.currentView === "smtp") await renderSmtpView();
      else if (state.currentView === "users") await renderUsersView();
      else if (state.currentView === "audit") await renderAuditView();
    } catch (err) {
      main.innerHTML = `<div class="alert alert-error">${esc(err.message)}</div>`;
    }
  }

  function updateActiveJobsBadge(count) {
    const badge = $("#nav-active-jobs");
    if (count > 0) {
      badge.textContent = String(count);
      badge.classList.remove("hidden");
    } else {
      badge.classList.add("hidden");
    }
  }

  // ---------- View: Dashboard ----------
  async function renderDashboard() {
    const data = await api("/api/dashboard");
    state.dashboard = data;
    const s = data.summary;
    updateActiveJobsBadge(s.active_jobs || 0);

    const diskPct = s.fs_total_bytes > 0 ? Math.min(100, Math.round((s.fs_used_bytes / s.fs_total_bytes) * 100)) : 0;
    const canOperate = hasRole("admin", "operator");

    const nodesHtml = data.nodes.length
      ? data.nodes
          .map((n) => {
            const statusBadge = n.online
              ? `<span class="badge badge-success">&#9679; En línea</span>`
              : `<span class="badge badge-danger">&#9679; Sin conexión</span>`;
            const restoreBadge = n.can_hot_restore
              ? `<span class="badge badge-info">Hot Restore OK</span>`
              : n.online
              ? `<span class="badge badge-warning">Solo lectura</span>`
              : `<span class="badge badge-neutral">Solo histórico</span>`;
            return `
              <div class="node-card">
                <div class="node-card-head">
                  <div>
                    <h4 class="node-name">${esc(n.node_name)}</h4>
                    <div class="muted small mono">${esc(n.target || "Sin agente activo")}</div>
                  </div>
                  <div style="display:flex;flex-direction:column;align-items:flex-end;gap:4px;">
                    ${statusBadge}
                    ${restoreBadge}
                  </div>
                </div>
                <div class="node-metrics">
                  <div>
                    <div class="node-metric-label">Volúmenes</div>
                    <div class="node-metric-val">${n.volumes.length} (${n.backup_volumes.length} en copia)</div>
                  </div>
                  <div>
                    <div class="node-metric-label">Espacio copia</div>
                    <div class="node-metric-val">${formatBytes(n.backup_size_bytes)}</div>
                  </div>
                  <div>
                    <div class="node-metric-label">Último respaldo</div>
                    <div class="node-metric-val small">${n.last_backup_iso ? formatDate(n.last_backup_iso) : "Sin copias"}</div>
                  </div>
                </div>
                <div class="node-actions">
                  <button class="btn btn-primary btn-sm" data-open-node="${esc(n.node_name)}">Explorar volúmenes</button>
                  ${
                    canOperate && n.online
                      ? `<button class="btn btn-secondary btn-sm" data-backup-node="${esc(n.node_name)}">Copia ahora</button>`
                      : ""
                  }
                  ${
                    canOperate && n.has_backup
                      ? `<button class="btn btn-secondary btn-sm" data-restore-node="${esc(n.node_name)}">Restaurar nodo</button>`
                      : ""
                  }
                </div>
              </div>
            `;
          })
          .join("")
      : `<div class="card"><div class="card-body muted">No se han descubierto nodos Swarm ni repositorios en /backups todavía.</div></div>`;

    const unreachableHtml =
      data.unreachable_targets && data.unreachable_targets.length
        ? `<div class="alert alert-warning" style="margin-bottom:16px;">
             <strong>Agentes no accesibles (${data.unreachable_targets.length}):</strong>
             ${data.unreachable_targets.map((u) => `<span class="mono">${esc(u.target)}</span> (${esc(u.error)})`).join(", ")}
           </div>`
        : "";

    const recentJobsHtml = data.recent_jobs.length
      ? `<table>
           <thead><tr><th>Tipo</th><th>Objetivo</th><th>Estado</th><th>Progreso</th><th>Usuario</th><th>Inicio</th><th></th></tr></thead>
           <tbody>
             ${data.recent_jobs
               .slice(0, 5)
               .map(
                 (j) => `
                 <tr>
                   <td><strong>${esc(jobTypeLabel(j.job_type))}</strong></td>
                   <td class="mono">${esc(jobTargetLabel(j))}</td>
                   <td>${jobStatusBadge(j.status)}</td>
                   <td style="min-width:120px;">
                     <div class="progress-track"><div class="progress-fill ${j.status === "succeeded" ? "success" : j.status === "failed" ? "danger" : ""}" style="width:${j.progress}%"></div></div>
                   </td>
                   <td>${esc(j.created_by)}</td>
                   <td class="small muted">${formatDate(j.created_at)}</td>
                   <td><button class="btn btn-ghost btn-sm" data-inspect-job="${esc(j.id)}">Detalle</button></td>
                 </tr>`
               )
               .join("")}
           </tbody>
         </table>`
      : `<div class="muted">Aún no se han ejecutado trabajos desde el panel.</div>`;

    $("#main-content").innerHTML = `
      <div class="kpi-grid">
        <div class="kpi-card">
          <div class="kpi-label">Nodos Swarm</div>
          <div class="kpi-value">${s.online_nodes} <span class="muted" style="font-size:15px;">/ ${s.total_nodes} en línea</span></div>
          <div class="kpi-sub">${s.offline_nodes} sin conexión o solo histórico</div>
        </div>
        <div class="kpi-card">
          <div class="kpi-label">Volúmenes protegidos</div>
          <div class="kpi-value">${s.protected_volumes}</div>
          <div class="kpi-sub">${s.live_volumes} volúmenes activos detectados</div>
        </div>
        <div class="kpi-card">
          <div class="kpi-label">Espacio de copias</div>
          <div class="kpi-value">${formatBytes(s.total_backup_bytes)}</div>
          <div class="kpi-sub">Disco libre: ${formatBytes(s.fs_free_bytes)} (${diskPct}% usado)</div>
        </div>
        <div class="kpi-card">
          <div class="kpi-label">Último / Próximo respaldo</div>
          <div class="kpi-value" style="font-size:15px;margin-top:4px;">${s.last_backup_iso ? formatDate(s.last_backup_iso) : "Sin copias"}</div>
          <div class="kpi-sub">Próxima: ${s.next_scheduled_iso ? formatDate(s.next_scheduled_iso) : "Modo push"} (<span class="mono">${esc(s.cron_schedule)}</span>)</div>
        </div>
      </div>

      ${unreachableHtml}

      <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:12px;">
        <h3 style="margin:0;">Nodos del Clúster</h3>
        <span class="muted small">Actualizado: ${formatDate(data.generated_at)}</span>
      </div>
      <div class="nodes-grid">${nodesHtml}</div>

      <div class="card">
        <div class="card-header">
          <h3>Actividad reciente</h3>
          <button class="btn btn-ghost btn-sm" id="dash-see-all-jobs">Ver todos los trabajos</button>
        </div>
        <div class="card-body table-wrap">${recentJobsHtml}</div>
      </div>
    `;

    document.querySelectorAll("[data-open-node]").forEach((btn) =>
      btn.addEventListener("click", () => navigate("node", { node: btn.dataset.openNode }))
    );
    document.querySelectorAll("[data-backup-node]").forEach((btn) =>
      btn.addEventListener("click", () => triggerBackup(btn.dataset.backupNode))
    );
    document.querySelectorAll("[data-restore-node]").forEach((btn) =>
      btn.addEventListener("click", () => openRestoreNodeModal(btn.dataset.restoreNode))
    );
    document.querySelectorAll("[data-inspect-job]").forEach((btn) =>
      btn.addEventListener("click", () => openJobMonitorModal(btn.dataset.inspectJob))
    );
    $("#dash-see-all-jobs")?.addEventListener("click", () => navigate("jobs"));
  }

  // ---------- View: Node Detail & File Explorer ----------
  async function renderNodeDetail() {
    const nodeName = state.selectedNode;
    const data = await api(`/api/nodes/${encodeURIComponent(nodeName)}`);
    state.nodeDetail = data;
    const n = data.node;
    const points = data.restore_points || [];
    const canOperate = hasRole("admin", "operator");

    const pointOptions = [
      `<option value="now" ${state.browseAt === "now" ? "selected" : ""}>Más reciente (now)</option>`,
      ...points.map(
        (p) =>
          `<option value="${p.timestamp}" ${String(state.browseAt) === String(p.timestamp) ? "selected" : ""}>${formatDate(p.iso_time)}${p.is_current ? " (actual)" : ""}</option>`
      ),
    ].join("");

    const timelinePills = points
      .slice(0, 8)
      .map(
        (p) =>
          `<button class="pill-btn ${String(state.browseAt) === String(p.timestamp) ? "active" : ""}" data-select-at="${p.timestamp}">${formatDate(p.iso_time)}</button>`
      )
      .join("");

    const volsRows = n.volumes.length
      ? n.volumes
          .map(
            (v) => `
            <tr>
              <td><strong class="mono">${esc(v.name)}</strong></td>
              <td>${v.in_live ? `<span class="badge badge-success">Activo</span>` : `<span class="badge badge-neutral">Solo en copia</span>`}</td>
              <td>${v.in_backup ? `<span class="badge badge-info">Respaldado</span>` : `<span class="badge badge-warning">Sin copia aún</span>`}</td>
              <td>${v.live_size_bytes !== null && v.live_size_bytes !== undefined ? formatBytes(v.live_size_bytes) : "—"}</td>
              <td>
                <div style="display:flex;gap:6px;flex-wrap:wrap;">
                  ${
                    v.in_backup
                      ? `<button class="btn btn-secondary btn-sm" data-browse-vol="${esc(v.name)}">Explorar</button>
                         <a class="btn btn-secondary btn-sm" href="/api/nodes/${encodeURIComponent(nodeName)}/download?at=${encodeURIComponent(state.browseAt)}&path=${encodeURIComponent(v.name)}&format=tar.gz">tar.gz</a>
                         <a class="btn btn-secondary btn-sm" href="/api/nodes/${encodeURIComponent(nodeName)}/download?at=${encodeURIComponent(state.browseAt)}&path=${encodeURIComponent(v.name)}&format=zip">zip</a>`
                      : ""
                  }
                  ${
                    canOperate && v.in_backup
                      ? `<button class="btn btn-primary btn-sm" data-restore-vol="${esc(v.name)}">Restaurar en caliente</button>`
                      : ""
                  }
                </div>
              </td>
            </tr>`
          )
          .join("")
      : `<tr><td colspan="5" class="muted">No hay volúmenes nombrados en este nodo.</td></tr>`;

    $("#main-content").innerHTML = `
      <div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:10px;margin-bottom:16px;">
        <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap;">
          <button class="btn btn-secondary btn-sm" id="btn-back-cluster">&larr; Volver al clúster</button>
          ${n.online ? `<span class="badge badge-success">En línea (${esc(n.target)})</span>` : `<span class="badge badge-danger">Sin conexión</span>`}
          ${n.can_hot_restore ? `<span class="badge badge-info">Hot Restore habilitado</span>` : `<span class="badge badge-warning">Hot Restore no disponible</span>`}
          <span class="muted small">Espacio en /backups: <strong>${formatBytes(n.backup_size_bytes)}</strong></span>
        </div>
        <div style="display:flex;gap:8px;flex-wrap:wrap;">
          ${canOperate && n.online ? `<button class="btn btn-secondary btn-sm" id="btn-node-backup">Copia de este nodo</button>` : ""}
          ${n.has_backup ? `<a class="btn btn-secondary btn-sm" href="/api/nodes/${encodeURIComponent(nodeName)}/download?at=${encodeURIComponent(state.browseAt)}&format=tar.gz">Descargar nodo (.tar.gz)</a>` : ""}
          ${canOperate && n.has_backup ? `<button class="btn btn-primary btn-sm" id="btn-node-restore">Restaurar nodo en caliente</button>` : ""}
        </div>
      </div>

      <div class="card">
        <div class="card-header">
          <h3>Línea de tiempo de copias (${points.length} puntos de restauración)</h3>
          <div style="display:flex;align-items:center;gap:8px;">
            <label for="restore-point-select" class="small muted">Fecha activa:</label>
            <select id="restore-point-select" style="padding:6px 10px;border-radius:8px;border:1px solid var(--border);">${pointOptions}</select>
          </div>
        </div>
        <div class="card-body">
          ${
            points.length
              ? `<div class="timeline-pills">
                   <button class="pill-btn ${state.browseAt === "now" ? "active" : ""}" data-select-at="now">Más reciente</button>
                   ${timelinePills}
                 </div>`
              : `<div class="muted">Este nodo todavía no tiene incrementos de rdiff-backup.</div>`
          }
        </div>
      </div>

      <div class="card">
        <div class="card-header">
          <h3>Volúmenes nombrados (${n.volumes.length})</h3>
          ${n.anonymous_excluded_count ? `<span class="muted small">${n.anonymous_excluded_count} volúmenes anónimos excluidos automáticamente</span>` : ""}
        </div>
        <div class="card-body table-wrap">
          <table>
            <thead><tr><th>Volumen</th><th>Estado vivo</th><th>Respaldo</th><th>Tamaño vivo</th><th>Acciones</th></tr></thead>
            <tbody>${volsRows}</tbody>
          </table>
        </div>
      </div>

      ${
        n.has_backup
          ? `<div class="card">
               <div class="card-header">
                 <div>
                   <h3>Explorador de archivos</h3>
                   <div id="explorer-breadcrumbs" class="breadcrumbs"></div>
                 </div>
                 <div id="explorer-download-btns" style="display:flex;gap:6px;"></div>
               </div>
               <div class="card-body table-wrap" id="explorer-body">
                 <div class="muted">Cargando archivos...</div>
               </div>
             </div>`
          : ""
      }
    `;

    $("#btn-back-cluster").addEventListener("click", () => navigate("dashboard"));
    $("#btn-node-backup")?.addEventListener("click", () => triggerBackup(nodeName));
    $("#btn-node-restore")?.addEventListener("click", () => openRestoreNodeModal(nodeName));

    $("#restore-point-select").addEventListener("change", (e) => {
      state.browseAt = e.target.value;
      renderNodeDetail();
    });
    document.querySelectorAll("[data-select-at]").forEach((btn) =>
      btn.addEventListener("click", () => {
        state.browseAt = btn.dataset.selectAt;
        renderNodeDetail();
      })
    );
    document.querySelectorAll("[data-browse-vol]").forEach((btn) =>
      btn.addEventListener("click", () => {
        state.browsePath = btn.dataset.browseVol;
        loadFileExplorer();
      })
    );
    document.querySelectorAll("[data-restore-vol]").forEach((btn) =>
      btn.addEventListener("click", () => openRestoreVolumeModal(nodeName, btn.dataset.restoreVol))
    );

    if (n.has_backup) {
      await loadFileExplorer();
    }
  }

  async function loadFileExplorer() {
    const nodeName = state.selectedNode;
    const body = $("#explorer-body");
    const crumbsEl = $("#explorer-breadcrumbs");
    const dlEl = $("#explorer-download-btns");
    if (!body) return;

    const parts = state.browsePath ? state.browsePath.split("/") : [];
    const crumbBtns = [`<button class="crumb-btn" data-crumb="">/${esc(nodeName)}</button>`];
    let acc = "";
    for (const part of parts) {
      acc = acc ? `${acc}/${part}` : part;
      crumbBtns.push(`<span class="muted">/</span><button class="crumb-btn" data-crumb="${esc(acc)}">${esc(part)}</button>`);
    }
    crumbsEl.innerHTML = crumbBtns.join("");
    crumbsEl.querySelectorAll("[data-crumb]").forEach((b) =>
      b.addEventListener("click", () => {
        state.browsePath = b.dataset.crumb;
        loadFileExplorer();
      })
    );

    const dlBase = `/api/nodes/${encodeURIComponent(nodeName)}/download?at=${encodeURIComponent(state.browseAt)}&path=${encodeURIComponent(state.browsePath)}`;
    dlEl.innerHTML = `
      <a class="btn btn-secondary btn-sm" href="${dlBase}&format=tar.gz">Descargar carpeta (.tar.gz)</a>
      <a class="btn btn-secondary btn-sm" href="${dlBase}&format=zip">Descargar (.zip)</a>
    `;

    body.innerHTML = `<div class="muted">Cargando contenido en fecha ${esc(state.browseAt)}...</div>`;
    try {
      const res = await api(
        `/api/nodes/${encodeURIComponent(nodeName)}/browse?at=${encodeURIComponent(state.browseAt)}&path=${encodeURIComponent(state.browsePath)}`
      );
      if (!res.entries.length) {
        body.innerHTML = `<div class="muted">Directorio vacío en esta fecha.</div>`;
        return;
      }
      body.innerHTML = `
        <table>
          <thead><tr><th>Nombre</th><th>Tipo</th><th>Acciones</th></tr></thead>
          <tbody>
            ${res.entries
              .map((entry) => {
                const icon = entry.is_dir ? "&#128193;" : "&#128196;";
                const entryDl = `/api/nodes/${encodeURIComponent(nodeName)}/download?at=${encodeURIComponent(state.browseAt)}&path=${encodeURIComponent(entry.path)}`;
                return `
                  <tr>
                    <td>
                      ${
                        entry.is_dir
                          ? `<button class="crumb-btn mono" data-open-dir="${esc(entry.path)}">${icon} ${esc(entry.name)}</button>`
                          : `<span class="mono">${icon} ${esc(entry.name)}</span>`
                      }
                    </td>
                    <td class="muted small">${entry.is_dir ? "Carpeta" : "Archivo"}</td>
                    <td>
                      <div style="display:flex;gap:6px;flex-wrap:wrap;">
                        <button class="btn btn-ghost btn-sm" data-revisions="${esc(entry.path)}">Historial</button>
                        <a class="btn btn-secondary btn-sm" href="${entryDl}&format=tar.gz">tar.gz</a>
                        <a class="btn btn-secondary btn-sm" href="${entryDl}&format=zip">zip</a>
                      </div>
                    </td>
                  </tr>`;
              })
              .join("")}
          </tbody>
        </table>
      `;
      body.querySelectorAll("[data-open-dir]").forEach((btn) =>
        btn.addEventListener("click", () => {
          state.browsePath = btn.dataset.openDir;
          loadFileExplorer();
        })
      );
      body.querySelectorAll("[data-revisions]").forEach((btn) =>
        btn.addEventListener("click", () => openRevisionsModal(nodeName, btn.dataset.revisions))
      );
    } catch (err) {
      body.innerHTML = `<div class="alert alert-error">${esc(err.message)}</div>`;
    }
  }

  async function openRevisionsModal(nodeName, relPath) {
    openModal(`Historial de revisiones: ${relPath}`, `<div class="muted">Consultando incrementos...</div>`);
    try {
      const res = await api(`/api/nodes/${encodeURIComponent(nodeName)}/revisions?path=${encodeURIComponent(relPath)}`);
      const rows = res.revisions.length
        ? `<table>
             <thead><tr><th>Fecha</th><th>Tipo</th><th>Descargar</th></tr></thead>
             <tbody>
               ${res.revisions
                 .map((r) => {
                   const dl = `/api/nodes/${encodeURIComponent(nodeName)}/download?at=${r.timestamp}&path=${encodeURIComponent(relPath)}`;
                   return `
                     <tr>
                       <td>${formatDate(r.iso_time)} ${r.is_current ? `<span class="badge badge-info">actual</span>` : ""}</td>
                       <td class="mono small">${esc(r.entry_type)}</td>
                       <td style="display:flex;gap:6px;">
                         <a class="btn btn-secondary btn-sm" href="${dl}&format=tar.gz">tar.gz</a>
                         <a class="btn btn-secondary btn-sm" href="${dl}&format=zip">zip</a>
                       </td>
                     </tr>`;
                 })
                 .join("")}
             </tbody>
           </table>`
        : `<div class="muted">No se encontraron revisiones históricas para esta ruta.</div>`;
      $("#modal-body").innerHTML = rows;
      $("#modal-footer").innerHTML = `<button class="btn btn-secondary" id="rev-close">Cerrar</button>`;
      $("#rev-close").addEventListener("click", closeModal);
    } catch (err) {
      $("#modal-body").innerHTML = `<div class="alert alert-error">${esc(err.message)}</div>`;
    }
  }

  // ---------- Guided Hot Restore Modals ----------
  async function ensureNodesList() {
    const inv = await api("/api/nodes");
    return inv.nodes || [];
  }

  async function openRestoreVolumeModal(sourceNode, volumeName) {
    openModal(`Restaurar volumen en caliente: ${volumeName}`, `<div class="muted">Cargando puntos de restauración y nodos destino...</div>`);
    try {
      const [nodes, rpData] = await Promise.all([
        ensureNodesList(),
        api(`/api/nodes/${encodeURIComponent(sourceNode)}/restore-points?volume=${encodeURIComponent(volumeName)}`),
      ]);
      const points = rpData.restore_points || [];
      const pointOpts = [
        `<option value="now">Más reciente (now)</option>`,
        ...points.map((p) => `<option value="${p.timestamp}">${formatDate(p.iso_time)}${p.is_current ? " (actual)" : ""}</option>`),
      ].join("");

      const targetOpts = nodes
        .map((n) => {
          const disabled = !n.can_hot_restore ? "disabled" : "";
          const suffix = !n.online ? " (sin conexión)" : !n.can_hot_restore ? " (solo lectura)" : " (en línea)";
          const selected = n.node_name === sourceNode && n.can_hot_restore ? "selected" : "";
          return `<option value="${esc(n.node_name)}" ${selected} ${disabled}>${esc(n.node_name)}${suffix}</option>`;
        })
        .join("");

      const anyWritable = nodes.some((n) => n.can_hot_restore);

      $("#modal-body").innerHTML = `
        ${
          !anyWritable
            ? `<div class="alert alert-error">Ningún nodo en línea tiene Hot Restore habilitado (ALLOW_HOT_RESTORE=true y /volumes escribible).</div>`
            : `<div class="alert alert-warning">
                 Esta operación sobrescribirá el volumen destino en caliente directamente en <span class="mono">/var/lib/docker/volumes</span>.
                 Los archivos internos de Docker (<span class="mono">metadata.db</span>, <span class="mono">backingFsBlockDev</span>) y volúmenes anónimos están protegidos.
               </div>`
        }
        <div class="form-grid">
          <div class="field">
            <label>Nodo origen</label>
            <input type="text" value="${esc(sourceNode)}" disabled>
          </div>
          <div class="field">
            <label>Volumen origen</label>
            <input type="text" value="${esc(volumeName)}" disabled>
          </div>
          <div class="field">
            <label for="rv-at">Punto de restauración</label>
            <select id="rv-at">${pointOpts}</select>
          </div>
          <div class="field">
            <label for="rv-target-node">Nodo destino</label>
            <select id="rv-target-node">${targetOpts}</select>
          </div>
          <div class="field">
            <label for="rv-target-vol">Nombre de volumen destino</label>
            <input id="rv-target-vol" type="text" value="${esc(volumeName)}">
          </div>
        </div>
        <label class="checkbox-row">
          <input id="rv-prebackup" type="checkbox" checked>
          <span>Crear copia de seguridad previa del nodo destino antes de restaurar (recomendado)</span>
        </label>
        <div class="field">
          <label for="rv-confirm">Escribe <strong class="mono">${esc(volumeName)}</strong> para confirmar:</label>
          <input id="rv-confirm" type="text" placeholder="${esc(volumeName)}">
        </div>
      `;
      $("#modal-footer").innerHTML = `
        <button class="btn btn-secondary" id="rv-cancel">Cancelar</button>
        <button class="btn btn-danger" id="rv-submit" disabled>Iniciar restauración en caliente</button>
      `;

      $("#rv-cancel").addEventListener("click", closeModal);
      const confirmInput = $("#rv-confirm");
      const submitBtn = $("#rv-submit");
      confirmInput.addEventListener("input", () => {
        submitBtn.disabled = !anyWritable || confirmInput.value.trim() !== volumeName;
      });
      submitBtn.addEventListener("click", async () => {
        submitBtn.disabled = true;
        try {
          const res = await api("/api/restore/volume", {
            method: "POST",
            body: {
              source_node: sourceNode,
              volume_name: volumeName,
              restore_as_of: $("#rv-at").value,
              target_node: $("#rv-target-node").value,
              target_volume_name: $("#rv-target-vol").value.trim() || volumeName,
              pre_backup: $("#rv-prebackup").checked,
            },
          });
          toast("Restauración de volumen iniciada", "success");
          openJobMonitorModal(res.job.id);
        } catch (err) {
          toast(err.message, "error");
          submitBtn.disabled = false;
        }
      });
    } catch (err) {
      $("#modal-body").innerHTML = `<div class="alert alert-error">${esc(err.message)}</div>`;
    }
  }

  async function openRestoreNodeModal(sourceNode) {
    openModal(`Restaurar nodo completo en caliente: ${sourceNode}`, `<div class="muted">Cargando puntos de restauración y vista previa de volúmenes...</div>`);
    try {
      const [nodes, rpData] = await Promise.all([
        ensureNodesList(),
        api(`/api/nodes/${encodeURIComponent(sourceNode)}/restore-points`),
      ]);
      const points = rpData.restore_points || [];
      const pointOpts = [
        `<option value="now">Más reciente (now)</option>`,
        ...points.map((p) => `<option value="${p.timestamp}">${formatDate(p.iso_time)}${p.is_current ? " (actual)" : ""}</option>`),
      ].join("");

      const targetOpts = nodes
        .map((n) => {
          const disabled = !n.can_hot_restore ? "disabled" : "";
          const suffix = !n.online ? " (sin conexión)" : !n.can_hot_restore ? " (solo lectura)" : " (en línea)";
          const selected = n.node_name === sourceNode && n.can_hot_restore ? "selected" : "";
          return `<option value="${esc(n.node_name)}" ${selected} ${disabled}>${esc(n.node_name)}${suffix}</option>`;
        })
        .join("");
      const anyWritable = nodes.some((n) => n.can_hot_restore);

      $("#modal-body").innerHTML = `
        ${
          !anyWritable
            ? `<div class="alert alert-error">Ningún nodo en línea tiene Hot Restore habilitado.</div>`
            : `<div class="alert alert-warning">
                 Se restaurarán <strong>todos los volúmenes nombrados</strong> del nodo origen en el nodo destino seleccionado.
                 Los archivos internos de Docker (<span class="mono">metadata.db</span>, <span class="mono">backingFsBlockDev</span>) y volúmenes anónimos <strong>no</strong> se sobrescriben.
               </div>`
        }
        <div class="form-grid">
          <div class="field">
            <label>Nodo origen</label>
            <input type="text" value="${esc(sourceNode)}" disabled>
          </div>
          <div class="field">
            <label for="rn-at">Punto de restauración</label>
            <select id="rn-at">${pointOpts}</select>
          </div>
          <div class="field">
            <label for="rn-target-node">Nodo destino</label>
            <select id="rn-target-node">${targetOpts}</select>
          </div>
        </div>
        <div>
          <div class="small" style="font-weight:600;margin-bottom:6px;">Volúmenes afectados en esta fecha:</div>
          <div id="rn-preview-vols" class="vol-chip-list"><span class="muted small">Cargando vista previa...</span></div>
        </div>
        <label class="checkbox-row">
          <input id="rn-prebackup" type="checkbox" checked>
          <span>Crear copia de seguridad previa del nodo destino antes de restaurar (recomendado)</span>
        </label>
        <div class="field">
          <label for="rn-confirm">Escribe <strong class="mono">${esc(sourceNode)}</strong> para confirmar:</label>
          <input id="rn-confirm" type="text" placeholder="${esc(sourceNode)}">
        </div>
      `;
      $("#modal-footer").innerHTML = `
        <button class="btn btn-secondary" id="rn-cancel">Cancelar</button>
        <button class="btn btn-danger" id="rn-submit" disabled>Restaurar nodo completo</button>
      `;

      async function loadPreview() {
        const at = $("#rn-at").value;
        const box = $("#rn-preview-vols");
        box.innerHTML = `<span class="muted small">Consultando...</span>`;
        try {
          const preview = await api(`/api/nodes/${encodeURIComponent(sourceNode)}/volumes-at?at=${encodeURIComponent(at)}`);
          box.innerHTML = preview.volumes.length
            ? preview.volumes.map((v) => `<span class="vol-chip">${esc(v)}</span>`).join("")
            : `<span class="muted small">No se encontraron volúmenes nombrados en esta fecha.</span>`;
        } catch (err) {
          box.innerHTML = `<span class="alert alert-error">${esc(err.message)}</span>`;
        }
      }

      $("#rn-at").addEventListener("change", loadPreview);
      $("#rn-cancel").addEventListener("click", closeModal);
      const confirmInput = $("#rn-confirm");
      const submitBtn = $("#rn-submit");
      confirmInput.addEventListener("input", () => {
        submitBtn.disabled = !anyWritable || confirmInput.value.trim() !== sourceNode;
      });
      submitBtn.addEventListener("click", async () => {
        submitBtn.disabled = true;
        try {
          const res = await api("/api/restore/node", {
            method: "POST",
            body: {
              source_node: sourceNode,
              restore_as_of: $("#rn-at").value,
              target_node: $("#rn-target-node").value,
              pre_backup: $("#rn-prebackup").checked,
            },
          });
          toast("Restauración completa de nodo iniciada", "success");
          openJobMonitorModal(res.job.id);
        } catch (err) {
          toast(err.message, "error");
          submitBtn.disabled = false;
        }
      });

      await loadPreview();
    } catch (err) {
      $("#modal-body").innerHTML = `<div class="alert alert-error">${esc(err.message)}</div>`;
    }
  }

  // ---------- Live Job Monitor Modal ----------
  function jobTypeLabel(t) {
    return (
      {
        backup: "Copia bajo demanda",
        restore_volume: "Restaurar volumen",
        restore_node: "Restaurar nodo",
        purge: "Purga de retención",
      }[t] || t
    );
  }

  function jobTargetLabel(j) {
    if (j.job_type === "restore_volume") {
      return `${j.source_node}/${j.volume_name} -> ${j.target_node}`;
    }
    if (j.job_type === "restore_node") {
      return `${j.source_node} -> ${j.target_node}`;
    }
    if (j.job_type === "purge") {
      return `${j.source_node || "todos"} (${j.restore_as_of || ""})`;
    }
    return j.source_node || "todos los nodos";
  }

  function jobStatusBadge(status) {
    if (status === "succeeded") return `<span class="badge badge-success">Completado</span>`;
    if (status === "failed") return `<span class="badge badge-danger">Error</span>`;
    if (status === "running") return `<span class="badge badge-info">En curso</span>`;
    return `<span class="badge badge-neutral">En cola</span>`;
  }

  async function openJobMonitorModal(jobId) {
    openModal(`Trabajo ${jobId}`, `<div class="muted">Cargando estado del trabajo...</div>`, `<button class="btn btn-secondary" id="jm-close">Cerrar</button>`);
    const gen = state.modalGeneration;
    $("#jm-close").addEventListener("click", () => {
      closeModal();
      if (state.currentView === "jobs" || state.currentView === "dashboard") {
        renderCurrentView();
      }
    });

    async function refreshJob() {
      if (state.modalGeneration !== gen) return;
      try {
        const res = await api(`/api/jobs/${encodeURIComponent(jobId)}`);
        if (state.modalGeneration !== gen) return;
        const j = res.job;
        const barClass = j.status === "succeeded" ? "success" : j.status === "failed" ? "danger" : "";
        $("#modal-body").innerHTML = `
          <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;">
            <div>
              <strong>${esc(jobTypeLabel(j.job_type))}</strong>
              <span class="muted small mono">(${esc(jobTargetLabel(j))})</span>
            </div>
            ${jobStatusBadge(j.status)}
          </div>
          <div>
            <div style="display:flex;justify-content:space-between;margin-bottom:4px;" class="small">
              <span>${esc(j.stage || "")}</span>
              <strong>${j.progress}%</strong>
            </div>
            <div class="progress-track"><div class="progress-fill ${barClass}" style="width:${j.progress}%"></div></div>
          </div>
          ${j.error ? `<div class="alert alert-error">${esc(j.error)}</div>` : ""}
          <div class="small muted">
            Iniciado por <strong>${esc(j.created_by)}</strong> &middot; Creado: ${formatDate(j.created_at)}
            ${j.finished_at ? ` &middot; Finalizado: ${formatDate(j.finished_at)}` : ""}
          </div>
          <div>
            <div class="small" style="font-weight:600;margin-bottom:4px;">Registro en vivo:</div>
            <div class="log-box">${esc(j.logs || "Sin salida todavía...")}</div>
          </div>
        `;
        if (j.status === "queued" || j.status === "running") {
          stopModalPoll();
          state.modalPollTimer = setTimeout(refreshJob, 1200);
        } else {
          stopModalPoll();
        }
      } catch (err) {
        if (state.modalGeneration !== gen) return;
        stopModalPoll();
        $("#modal-body").innerHTML = `<div class="alert alert-error">${esc(err.message)}</div>`;
      }
    }

    await refreshJob();
  }

  async function triggerBackup(nodeName = null) {
    try {
      const res = await api("/api/backups/run", {
        method: "POST",
        body: nodeName ? { node_name: nodeName } : {},
      });
      toast(`Copia iniciada (${nodeName || "todos los nodos"})`, "success");
      openJobMonitorModal(res.job.id);
    } catch (err) {
      toast(err.message, "error");
    }
  }

  // ---------- View: Jobs ----------
  async function renderJobsView() {
    stopPolling();
    const res = await api("/api/jobs?limit=50");
    if (state.currentView !== "jobs") return;
    const jobs = res.jobs || [];
    const active = jobs.filter((j) => j.status === "running" || j.status === "queued").length;
    updateActiveJobsBadge(active);

    const rows = jobs.length
      ? jobs
          .map(
            (j) => `
            <tr>
              <td class="mono small">${esc(j.id)}</td>
              <td><strong>${esc(jobTypeLabel(j.job_type))}</strong></td>
              <td class="mono small">${esc(jobTargetLabel(j))}</td>
              <td>${jobStatusBadge(j.status)}</td>
              <td style="min-width:130px;">
                <div class="progress-track"><div class="progress-fill ${j.status === "succeeded" ? "success" : j.status === "failed" ? "danger" : ""}" style="width:${j.progress}%"></div></div>
                <div class="small muted">${esc(j.stage || "")}</div>
              </td>
              <td>${esc(j.created_by)}</td>
              <td class="small muted">${formatDate(j.created_at)}</td>
              <td><button class="btn btn-secondary btn-sm" data-inspect-job="${esc(j.id)}">Logs</button></td>
            </tr>`
          )
          .join("")
      : `<tr><td colspan="8" class="muted">No hay trabajos registrados.</td></tr>`;

    $("#main-content").innerHTML = `
      <div class="card">
        <div class="card-header">
          <h3>Historial de trabajos (${jobs.length})</h3>
          ${active > 0 ? `<span class="badge badge-info">${active} activo(s) — actualizando...</span>` : ""}
        </div>
        <div class="card-body table-wrap">
          <table>
            <thead><tr><th>ID</th><th>Tipo</th><th>Objetivo</th><th>Estado</th><th>Progreso</th><th>Usuario</th><th>Fecha</th><th></th></tr></thead>
            <tbody>${rows}</tbody>
          </table>
        </div>
      </div>
    `;
    document.querySelectorAll("[data-inspect-job]").forEach((btn) =>
      btn.addEventListener("click", () => openJobMonitorModal(btn.dataset.inspectJob))
    );
    if (active > 0 && state.currentView === "jobs") {
      stopPolling();
      state.pollTimer = setTimeout(() => {
        if (state.currentView === "jobs") renderJobsView();
      }, 2500);
    }
  }

  // ---------- View: Retention ----------
  async function renderRetentionView() {
    const [retData, nodesData] = await Promise.all([api("/api/settings/retention"), api("/api/nodes")]);
    const r = retData.retention;
    const isAdmin = hasRole("admin");
    const nodeOpts = [
      `<option value="">Todos los nodos respaldados</option>`,
      ...(nodesData.nodes || [])
        .filter((n) => n.has_backup)
        .map((n) => `<option value="${esc(n.node_name)}">${esc(n.node_name)}</option>`),
    ].join("");

    $("#main-content").innerHTML = `
      <div class="card">
        <div class="card-header"><h3>Política de retención de incrementos</h3></div>
        <div class="card-body">
          <form id="retention-form" class="form-stack">
            <label class="checkbox-row">
              <input id="ret-enabled" type="checkbox" ${r.enabled ? "checked" : ""} ${!isAdmin ? "disabled" : ""}>
              <span>Habilitar política de retención</span>
            </label>
            <div class="form-grid">
              <div class="field">
                <label for="ret-keep">Conservar copias de los últimos (ej. 30D, 12W, 6M, 1Y, 10B)</label>
                <input id="ret-keep" type="text" value="${esc(r.keep_spec)}" ${!isAdmin ? "disabled" : ""}>
              </div>
              <div class="field">
                <label>Última purga</label>
                <input type="text" value="${r.last_run_at ? `${formatDate(r.last_run_at)} (${r.last_status})` : "Nunca"}" disabled>
              </div>
            </div>
            <div class="timeline-pills">
              ${["7D", "14D", "30D", "90D", "6M", "1Y"]
                .map((p) => `<button type="button" class="pill-btn" data-preset="${p}" ${!isAdmin ? "disabled" : ""}>${p}</button>`)
                .join("")}
            </div>
            <label class="checkbox-row">
              <input id="ret-autoprune" type="checkbox" ${r.auto_prune ? "checked" : ""} ${!isAdmin ? "disabled" : ""}>
              <span>Marcar para purga automática periódica</span>
            </label>
            ${isAdmin ? `<div><button type="submit" class="btn btn-primary">Guardar política</button></div>` : ""}
          </form>
        </div>
      </div>

      ${
        isAdmin
          ? `<div class="card">
               <div class="card-header"><h3>Purgar historial antiguo ahora</h3></div>
               <div class="card-body">
                 <div class="alert alert-warning" style="margin-bottom:14px;">
                   La purga elimina de forma permanente los incrementos de <span class="mono">rdiff-backup</span> anteriores al periodo indicado. La copia actual más reciente nunca se elimina.
                 </div>
                 <div class="form-grid" style="margin-bottom:14px;">
                   <div class="field">
                     <label for="purge-node">Alcance</label>
                     <select id="purge-node">${nodeOpts}</select>
                   </div>
                   <div class="field">
                     <label for="purge-spec">Eliminar incrementos anteriores a</label>
                     <input id="purge-spec" type="text" value="${esc(r.keep_spec)}">
                   </div>
                 </div>
                 <button id="btn-run-purge" class="btn btn-danger">Ejecutar purga ahora</button>
               </div>
             </div>`
          : ""
      }
    `;

    document.querySelectorAll("[data-preset]").forEach((btn) =>
      btn.addEventListener("click", () => {
        $("#ret-keep").value = btn.dataset.preset;
        if ($("#purge-spec")) $("#purge-spec").value = btn.dataset.preset;
      })
    );

    $("#retention-form")?.addEventListener("submit", async (e) => {
      e.preventDefault();
      try {
        await api("/api/settings/retention", {
          method: "PUT",
          body: {
            enabled: $("#ret-enabled").checked,
            keep_spec: $("#ret-keep").value.trim(),
            auto_prune: $("#ret-autoprune").checked,
          },
        });
        toast("Política de retención guardada", "success");
        renderRetentionView();
      } catch (err) {
        toast(err.message, "error");
      }
    });

    $("#btn-run-purge")?.addEventListener("click", async () => {
      const olderThan = $("#purge-spec").value.trim();
      const nodeName = $("#purge-node").value;
      if (!confirm(`¿Seguro que quieres purgar los incrementos anteriores a ${olderThan} en ${nodeName || "todos los nodos"}?`)) {
        return;
      }
      try {
        const res = await api("/api/retention/purge", {
          method: "POST",
          body: { older_than: olderThan, node_name: nodeName },
        });
        toast("Trabajo de purga iniciado", "success");
        openJobMonitorModal(res.job.id);
      } catch (err) {
        toast(err.message, "error");
      }
    });
  }

  // ---------- View: SMTP ----------
  async function renderSmtpView() {
    const res = await api("/api/settings/smtp");
    const s = res.smtp;

    $("#main-content").innerHTML = `
      <div class="card">
        <div class="card-header"><h3>Configuración SMTP y alertas por correo</h3></div>
        <div class="card-body">
          <form id="smtp-form" class="form-stack">
            <div class="form-grid">
              <div class="field">
                <label for="smtp-host">Servidor SMTP (host:puerto)</label>
                <input id="smtp-host" type="text" value="${esc(s.host)}" placeholder="smtp.ejemplo.com:587">
              </div>
              <div class="field">
                <label for="smtp-enc">Cifrado</label>
                <select id="smtp-enc">
                  <option value="none" ${s.encryption === "none" ? "selected" : ""}>Sin cifrado (none)</option>
                  <option value="starttls" ${s.encryption === "starttls" ? "selected" : ""}>STARTTLS (587)</option>
                  <option value="ssl" ${s.encryption === "ssl" ? "selected" : ""}>SSL/TLS (465)</option>
                </select>
              </div>
              <div class="field">
                <label for="smtp-sender">Remitente (From)</label>
                <input id="smtp-sender" type="email" value="${esc(s.sender)}" placeholder="disasterman@ejemplo.com">
              </div>
              <div class="field">
                <label for="smtp-user">Usuario SMTP</label>
                <input id="smtp-user" type="text" value="${esc(s.username)}">
              </div>
              <div class="field">
                <label for="smtp-pass">Contraseña SMTP ${s.password_set ? "(configurada)" : ""}</label>
                <input id="smtp-pass" type="password" placeholder="${s.password_set ? "Dejar vacío para mantener la actual" : "Contraseña SMTP"}">
              </div>
              <div class="field">
                <label for="smtp-time">Hora de resumen diario (UTC)</label>
                <input id="smtp-time" type="text" value="${esc(s.notification_time)}" placeholder="23:00">
              </div>
            </div>
            <div class="field">
              <label for="smtp-rcpt">Destinatarios (separados por coma)</label>
              <input id="smtp-rcpt" type="text" value="${esc(s.recipients)}" placeholder="ops@ejemplo.com, admin@ejemplo.com">
            </div>
            <label class="checkbox-row">
              <input id="smtp-notify-fail" type="checkbox" ${s.notify_on_backup_failure ? "checked" : ""}>
              <span>Notificar cuando falle una copia de seguridad</span>
            </label>
            <label class="checkbox-row">
              <input id="smtp-notify-restore" type="checkbox" ${s.notify_on_restore ? "checked" : ""}>
              <span>Notificar al completar o fallar una restauración en caliente</span>
            </label>
            <label class="checkbox-row">
              <input id="smtp-notify-daily" type="checkbox" ${s.notify_daily_summary ? "checked" : ""}>
              <span>Activar resumen diario</span>
            </label>
            <div style="display:flex;gap:10px;flex-wrap:wrap;">
              <button type="submit" class="btn btn-primary">Guardar configuración SMTP</button>
              <button type="button" id="btn-smtp-test" class="btn btn-secondary">Enviar correo de prueba</button>
            </div>
          </form>
        </div>
      </div>
    `;

    $("#smtp-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      try {
        await api("/api/settings/smtp", {
          method: "PUT",
          body: {
            host: $("#smtp-host").value.trim(),
            encryption: $("#smtp-enc").value,
            sender: $("#smtp-sender").value.trim(),
            username: $("#smtp-user").value.trim(),
            password: $("#smtp-pass").value,
            recipients: $("#smtp-rcpt").value.trim(),
            notification_time: $("#smtp-time").value.trim(),
            notify_on_backup_failure: $("#smtp-notify-fail").checked,
            notify_on_restore: $("#smtp-notify-restore").checked,
            notify_daily_summary: $("#smtp-notify-daily").checked,
          },
        });
        toast("Configuración SMTP guardada", "success");
        renderSmtpView();
      } catch (err) {
        toast(err.message, "error");
      }
    });

    $("#btn-smtp-test").addEventListener("click", async () => {
      try {
        await api("/api/settings/smtp/test", { method: "POST", body: {} });
        toast("Correo de prueba enviado correctamente", "success");
      } catch (err) {
        toast(err.message, "error");
      }
    });
  }

  // ---------- View: Users ----------
  async function renderUsersView() {
    const res = await api("/api/users");
    const users = res.users || [];

    const rows = users
      .map(
        (u) => `
        <tr>
          <td><strong>${esc(u.username)}</strong> ${u.id === state.user.id ? `<span class="badge badge-neutral">tú</span>` : ""}</td>
          <td>${esc(u.email || "—")}</td>
          <td><span class="badge ${u.role === "admin" ? "badge-danger" : u.role === "operator" ? "badge-info" : "badge-neutral"}">${esc(u.role)}</span></td>
          <td>${u.is_active ? `<span class="badge badge-success">Activo</span>` : `<span class="badge badge-warning">Desactivado</span>`}</td>
          <td class="small muted">${u.last_login_at ? formatDate(u.last_login_at) : "Nunca"}</td>
          <td style="display:flex;gap:6px;">
            <button class="btn btn-secondary btn-sm" data-edit-user="${u.id}">Editar</button>
            ${u.id !== state.user.id ? `<button class="btn btn-danger btn-sm" data-delete-user="${u.id}" data-uname="${esc(u.username)}">Eliminar</button>` : ""}
          </td>
        </tr>`
      )
      .join("");

    $("#main-content").innerHTML = `
      <div class="card">
        <div class="card-header">
          <h3>Usuarios (${users.length})</h3>
          <button id="btn-new-user" class="btn btn-primary btn-sm">Nuevo usuario</button>
        </div>
        <div class="card-body table-wrap">
          <table>
            <thead><tr><th>Usuario</th><th>Correo</th><th>Rol</th><th>Estado</th><th>Último acceso</th><th>Acciones</th></tr></thead>
            <tbody>${rows}</tbody>
          </table>
        </div>
      </div>
    `;

    $("#btn-new-user").addEventListener("click", () => openUserModal(null));
    document.querySelectorAll("[data-edit-user]").forEach((btn) =>
      btn.addEventListener("click", () => {
        const u = users.find((x) => String(x.id) === btn.dataset.editUser);
        if (u) openUserModal(u);
      })
    );
    document.querySelectorAll("[data-delete-user]").forEach((btn) =>
      btn.addEventListener("click", async () => {
        if (!confirm(`¿Eliminar el usuario '${btn.dataset.uname}'?`)) return;
        try {
          await api(`/api/users/${btn.dataset.deleteUser}`, { method: "DELETE" });
          toast("Usuario eliminado", "success");
          renderUsersView();
        } catch (err) {
          toast(err.message, "error");
        }
      })
    );
  }

  function openUserModal(user) {
    const isEdit = Boolean(user);
    openModal(
      isEdit ? `Editar usuario: ${user.username}` : "Crear usuario",
      `
        <div class="form-stack">
          ${
            !isEdit
              ? `<div class="field"><label for="u-name">Usuario</label><input id="u-name" type="text" required placeholder="operador1"></div>`
              : ""
          }
          <div class="field">
            <label for="u-email">Correo electrónico</label>
            <input id="u-email" type="email" value="${esc(user ? user.email : "")}" placeholder="usuario@ejemplo.com">
          </div>
          <div class="field">
            <label for="u-role">Rol</label>
            <select id="u-role">
              <option value="viewer" ${user?.role === "viewer" ? "selected" : ""}>viewer (solo lectura y descargas)</option>
              <option value="operator" ${user?.role === "operator" ? "selected" : ""}>operator (copias y restauraciones)</option>
              <option value="admin" ${user?.role === "admin" ? "selected" : ""}>admin (administración completa)</option>
            </select>
          </div>
          <div class="field">
            <label for="u-pass">${isEdit ? "Nueva contraseña (opcional)" : "Contraseña (mín. 6 caracteres)"}</label>
            <input id="u-pass" type="password" placeholder="••••••••">
          </div>
          ${
            isEdit
              ? `<label class="checkbox-row"><input id="u-active" type="checkbox" ${user.is_active ? "checked" : ""}><span>Cuenta activa</span></label>`
              : ""
          }
        </div>
      `,
      `
        <button class="btn btn-secondary" id="u-cancel">Cancelar</button>
        <button class="btn btn-primary" id="u-save">${isEdit ? "Guardar cambios" : "Crear usuario"}</button>
      `
    );
    $("#u-cancel").addEventListener("click", closeModal);
    $("#u-save").addEventListener("click", async () => {
      try {
        if (isEdit) {
          await api(`/api/users/${user.id}`, {
            method: "PUT",
            body: {
              email: $("#u-email").value.trim(),
              role: $("#u-role").value,
              is_active: $("#u-active").checked,
              password: $("#u-pass").value || undefined,
            },
          });
          toast("Usuario actualizado", "success");
        } else {
          await api("/api/users", {
            method: "POST",
            body: {
              username: $("#u-name").value.trim(),
              email: $("#u-email").value.trim(),
              role: $("#u-role").value,
              password: $("#u-pass").value,
            },
          });
          toast("Usuario creado", "success");
        }
        closeModal();
        renderUsersView();
      } catch (err) {
        toast(err.message, "error");
      }
    });
  }

  // ---------- View: Audit Log ----------
  async function renderAuditView() {
    const res = await api("/api/audit?limit=150");
    const logs = res.audit_logs || [];
    const rows = logs.length
      ? logs
          .map(
            (l) => `
            <tr>
              <td class="small muted">${formatDate(l.timestamp)}</td>
              <td><strong>${esc(l.username)}</strong></td>
              <td class="mono small">${esc(l.action)}</td>
              <td class="mono small">${esc(l.target || "—")}</td>
              <td><span class="badge ${l.status === "ok" ? "badge-success" : "badge-danger"}">${esc(l.status)}</span></td>
              <td class="mono small muted">${esc(l.ip_address || "—")}</td>
              <td class="mono small muted">${esc(Object.keys(l.details || {}).length ? JSON.stringify(l.details) : "")}</td>
            </tr>`
          )
          .join("")
      : `<tr><td colspan="7" class="muted">Sin registros de auditoría todavía.</td></tr>`;

    $("#main-content").innerHTML = `
      <div class="card">
        <div class="card-header"><h3>Registro de auditoría (${logs.length})</h3></div>
        <div class="card-body table-wrap">
          <table>
            <thead><tr><th>Fecha</th><th>Usuario</th><th>Acción</th><th>Objetivo</th><th>Estado</th><th>IP</th><th>Detalles</th></tr></thead>
            <tbody>${rows}</tbody>
          </table>
        </div>
      </div>
    `;
  }

  // ---------- Change Password Modal ----------
  function openChangePasswordModal() {
    openModal(
      "Cambiar mi contraseña",
      `
        <div class="form-stack">
          <div class="field"><label for="cp-curr">Contraseña actual</label><input id="cp-curr" type="password"></div>
          <div class="field"><label for="cp-new">Nueva contraseña (mín. 6 caracteres)</label><input id="cp-new" type="password"></div>
        </div>
      `,
      `
        <button class="btn btn-secondary" id="cp-cancel">Cancelar</button>
        <button class="btn btn-primary" id="cp-save">Actualizar contraseña</button>
      `
    );
    $("#cp-cancel").addEventListener("click", closeModal);
    $("#cp-save").addEventListener("click", async () => {
      try {
        await api("/api/auth/password", {
          method: "POST",
          body: { current_password: $("#cp-curr").value, new_password: $("#cp-new").value },
        });
        toast("Contraseña actualizada", "success");
        closeModal();
      } catch (err) {
        toast(err.message, "error");
      }
    });
  }

  // ---------- Event Wiring & Boot ----------
  function bindEvents() {
    $("#login-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const errBox = $("#login-error");
      errBox.classList.add("hidden");
      const btn = $("#login-submit");
      btn.disabled = true;
      try {
        const res = await api("/api/auth/login", {
          method: "POST",
          body: {
            username: $("#login-username").value.trim(),
            password: $("#login-password").value,
          },
        });
        state.user = res.user;
        state.csrfToken = res.csrf_token;
        applyAppMeta(res.app);
        showApp();
      } catch (err) {
        errBox.textContent = err.message;
        errBox.classList.remove("hidden");
      } finally {
        btn.disabled = false;
      }
    });

    $("#sidebar-nav").addEventListener("click", (e) => {
      const btn = e.target.closest(".nav-item");
      if (btn && btn.dataset.view) {
        navigate(btn.dataset.view);
      }
    });

    $("#btn-refresh").addEventListener("click", () => renderCurrentView());
    $("#btn-run-backup").addEventListener("click", () => triggerBackup(null));
    $("#btn-change-password").addEventListener("click", openChangePasswordModal);
    $("#btn-logout").addEventListener("click", async () => {
      try {
        await api("/api/auth/logout", { method: "POST" });
      } catch {
        // ignore
      }
      showLogin();
    });

    $("#btn-toggle-sidebar").addEventListener("click", () => $("#sidebar").classList.toggle("open"));
    $("#modal-close").addEventListener("click", closeModal);
    $("#modal-backdrop").addEventListener("click", (e) => {
      if (e.target === $("#modal-backdrop")) closeModal();
    });
  }

  async function boot() {
    bindEvents();
    try {
      const me = await api("/api/auth/me");
      applyAppMeta(me.app);
      if (me.authenticated) {
        state.user = me.user;
        state.csrfToken = me.csrf_token;
        showApp();
      } else {
        showLogin();
      }
    } catch {
      showLogin();
    }
  }

  document.addEventListener("DOMContentLoaded", boot);
})();
