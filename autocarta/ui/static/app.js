/* AutoCarta UI Local — Lógica de cliente 100% offline (Vanilla JS) */
(function () {
  "use strict";

  const state = {
    brand: "MVC",
    variant: "Puebla",
    menu: "all",
    section: "all",
    searchQuery: "",
    meta: null,
    prices: [],
    excelReport: null,
    excelFileBase64: null,
    excelFileName: null,
    blueprints: [],
    slots: [],
    activeSlotForSearch: null,
    exportTemplates: [],
    photoshopAvailable: false,
    exportRun: null,
    exportPageIndex: 0,
    exportViewChanges: false,
    exportBusy: false,
  };

  function $(id) {
    return document.getElementById(id);
  }

  function escapeHtml(str) {
    if (str === null || str === undefined) return "";
    return String(str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function formatMoney(val) {
    if (val === null || val === undefined || val === "") return "—";
    const num = Number(val);
    if (Number.isNaN(num)) return escapeHtml(val);
    return "$" + (Number.isInteger(num) ? String(num) : num.toFixed(2));
  }

  function showToast(msg, kind = "info") {
    const container = $("toast-container");
    if (!container) return;
    const el = document.createElement("div");
    el.className = "toast " + kind;
    el.textContent = msg;
    container.appendChild(el);
    setTimeout(() => {
      el.remove();
    }, 3200);
  }

  function authToken() {
    const el = document.querySelector('meta[name="autocarta-token"]');
    return el ? el.getAttribute("content") || "" : "";
  }

  async function apiFetch(path, options = {}) {
    const opts = {
      method: options.method || "GET",
      headers: { "Content-Type": "application/json" },
    };
    const token = authToken();
    if (token) opts.headers["X-AutoCarta-Token"] = token;
    if (options.body !== undefined) {
      opts.body = JSON.stringify(options.body);
    }
    const resp = await fetch(path, opts);
    const data = await resp.json();
    if (!resp.ok || data.ok === false) {
      throw new Error(data.error || "Error HTTP " + resp.status);
    }
    return data;
  }

  /* ------------------------------------------------------------------ *
   * Inicialización y Metadatos                                         *
   * ------------------------------------------------------------------ */
  async function loadMeta() {
    const meta = await apiFetch("/api/meta");
    state.meta = meta;
    $("status-db-label").textContent =
      `Catálogo: ${meta.total_products || 0} productos · ${meta.active_prices || 0} precios activos · ${meta.total_templates || 0} plantillas`;
    $("badge-pending-slots").textContent = String(meta.pending_slots || 0);
    $("export-ready-summary").textContent =
      `${meta.active_prices || 0} precios activos | ${meta.pending_slots || 0} slots pendientes de confirmar`;

    // Poblar selector de marca
    if (meta.brands && meta.brands.length) {
      const bSel = $("select-brand");
      bSel.innerHTML = meta.brands
        .map((b) => `<option value="${escapeHtml(b.code)}">${escapeHtml(b.code)} — ${escapeHtml(b.name)}</option>`)
        .join("");
      if (meta.brands.some((b) => b.code === state.brand)) {
        bSel.value = state.brand;
      } else {
        state.brand = meta.brands[0].code;
      }
    }

    // Poblar selector de variante
    if (meta.variants && meta.variants.length) {
      const vSel = $("select-variant");
      const brandVars = meta.variants.filter((v) => v.brand_code === state.brand);
      const list = brandVars.length ? brandVars : meta.variants;
      vSel.innerHTML = list
        .map((v) => `<option value="${escapeHtml(v.code)}">${escapeHtml(v.name || v.code)}</option>`)
        .join("");
      if (list.some((v) => v.code === state.variant)) {
        vSel.value = state.variant;
      } else {
        state.variant = list[0].code;
      }
    }

    populateSectionDropdown();
  }

  function populateSectionDropdown() {
    if (!state.meta) return;
    const secSel = $("filter-section");
    const current = state.section;
    let sections = state.meta.sections || [];
    if (state.menu !== "all" && state.meta.sections_by_menu && state.meta.sections_by_menu[state.menu]) {
      sections = state.meta.sections_by_menu[state.menu];
    }
    secSel.innerHTML =
      `<option value="all">Todas las secciones (${sections.length})</option>` +
      sections.map((s) => `<option value="${escapeHtml(s)}">${escapeHtml(s)}</option>`).join("");
    if (sections.includes(current)) {
      secSel.value = current;
    } else {
      state.section = "all";
      secSel.value = "all";
    }
  }

  /* ------------------------------------------------------------------ *
   * 1. Hoja de Precios                                                 *
   * ------------------------------------------------------------------ */
  async function loadPrices() {
    const params = new URLSearchParams({
      brand: state.brand,
      variant: state.variant,
      menu: state.menu,
      section: state.section,
      q: state.searchQuery,
      only_active: "1",
    });
    const res = await apiFetch("/api/prices?" + params.toString());
    state.prices = res.items || [];
    $("badge-prices-count").textContent = String(state.prices.length);
    $("prices-summary-text").textContent = `Mostrando ${state.prices.length} precios (${state.variant})`;
    renderPricesTable();
  }

  function renderPricesTable() {
    const tbody = $("prices-tbody");
    if (!state.prices.length) {
      tbody.innerHTML = `<tr><td colspan="9" style="text-align:center; padding: 24px; color: var(--text-muted);">No hay productos que coincidan con el filtro seleccionado.</td></tr>`;
      return;
    }
    tbody.innerHTML = state.prices
      .map((row) => {
        let diffChip = `<span class="chip chip-same">Sin cambio</span>`;
        if (row.diff_amount !== null && row.diff_amount !== undefined) {
          const d = Number(row.diff_amount);
          const pctStr = row.diff_pct !== null && row.diff_pct !== undefined ? ` (${row.diff_pct > 0 ? "+" : ""}${row.diff_pct}%)` : "";
          if (d > 0) {
            diffChip = `<span class="chip chip-up">+$${escapeHtml(row.diff_amount)}${escapeHtml(pctStr)}</span>`;
          } else if (d < 0) {
            diffChip = `<span class="chip chip-down">$${escapeHtml(row.diff_amount)}${escapeHtml(pctStr)}</span>`;
          }
        }
        return `<tr data-price-id="${row.product_price_id}">
          <td><span class="chip chip-menu">${escapeHtml(row.menu_type)}</span></td>
          <td style="color: var(--text-muted); font-size: 12px; font-weight: 600;">${escapeHtml(row.section || "—")}</td>
          <td style="font-weight: 600;">${escapeHtml(row.display_name)}</td>
          <td style="color: var(--text-muted); font-size: 12px;">${escapeHtml(row.portion || "—")}</td>
          <td class="num-col">${formatMoney(row.current_price)}</td>
          <td class="num-col" style="color: var(--text-muted);">${formatMoney(row.raw_excel_price)}</td>
          <td class="num-col">
            <div class="price-input-wrap">
              <span style="color: var(--text-muted); font-family: var(--font-mono);">$</span>
              <input
                type="text"
                class="price-cell-input"
                data-id="${row.product_price_id}"
                data-orig="${escapeHtml(row.final_price || "")}"
                value="${escapeHtml(row.final_price || "")}"
                aria-label="Precio final de ${escapeHtml(row.display_name)}"
              />
            </div>
          </td>
          <td class="num-col" id="diff-cell-${row.product_price_id}">${diffChip}</td>
          <td style="color: var(--text-muted); font-size: 12px;">${escapeHtml(row.notes || "")}</td>
        </tr>`;
      })
      .join("");

    tbody.querySelectorAll(".price-cell-input").forEach((inp) => {
      inp.addEventListener("keydown", async (ev) => {
        if (ev.key === "Enter") {
          ev.preventDefault();
          await saveInlinePrice(inp);
        } else if (ev.key === "Escape") {
          inp.value = inp.getAttribute("data-orig") || "";
          inp.blur();
        }
      });
      inp.addEventListener("blur", async () => {
        if (inp.value.trim() !== (inp.getAttribute("data-orig") || "").trim()) {
          await saveInlinePrice(inp);
        }
      });
    });
  }

  async function saveInlinePrice(inp) {
    const id = inp.getAttribute("data-id");
    const newVal = inp.value.trim();
    const origVal = inp.getAttribute("data-orig") || "";
    if (!newVal || newVal === origVal) return;
    try {
      const res = await apiFetch(`/api/prices/${id}`, {
        method: "PATCH",
        body: { final_price: newVal, note: "Edición directa en Hoja de Precios" },
      });
      inp.value = res.new_price;
      inp.setAttribute("data-orig", res.new_price);
      inp.classList.add("saved-flash");
      setTimeout(() => inp.classList.remove("saved-flash"), 900);
      showToast(`Precio actualizado: $${origVal} → $${res.new_price} (Lote #${res.batch_id})`, "success");
      await loadPrices();
    } catch (err) {
      inp.classList.add("error-flash");
      setTimeout(() => inp.classList.remove("error-flash"), 1200);
      inp.value = origVal;
      showToast(err.message, "error");
    }
  }

  /* ------------------------------------------------------------------ *
   * Ajuste Masivo (Preview y Apply)                                    *
   * ------------------------------------------------------------------ */
  function buildBulkPayload(dryRun) {
    return {
      mode: $("bulk-mode").value,
      value: $("bulk-value").value,
      rounding_rule: $("bulk-rounding").value,
      dry_run: dryRun,
      filter: {
        brand: state.brand,
        variant: state.variant,
        menu: state.menu === "all" ? null : state.menu,
        section: state.section === "all" ? null : state.section,
      },
    };
  }

  async function openBulkPreview() {
    try {
      const report = await apiFetch("/api/prices/bulk", {
        method: "POST",
        body: buildBulkPayload(true),
      });
      $("modal-bulk-summary").textContent =
        `Coinciden ${report.matched} productos activos · Se modificarán ${report.changed} precios (Regla: ${report.rounding_rule})`;
      const tbody = $("modal-bulk-tbody");
      if (!report.changes || !report.changes.length) {
        tbody.innerHTML = `<tr><td colspan="5" style="text-align:center; padding: 18px;">Ningún precio cambia con este ajuste.</td></tr>`;
      } else {
        tbody.innerHTML = report.changes
          .map(
            (c) => `<tr>
              <td>${escapeHtml(c.variant)} / <span class="chip chip-menu">${escapeHtml(c.menu)}</span></td>
              <td>${escapeHtml(c.section || "—")}</td>
              <td style="font-weight:600;">${escapeHtml(c.name)}</td>
              <td class="num-col">${formatMoney(c.old_price)}</td>
              <td class="num-col" style="font-weight:700; color: var(--green);">${formatMoney(c.new_price)}</td>
            </tr>`
          )
          .join("");
      }
      $("modal-bulk").classList.add("open");
    } catch (err) {
      showToast(err.message, "error");
    }
  }

  async function applyBulkAdjust() {
    try {
      const res = await apiFetch("/api/prices/bulk", {
        method: "POST",
        body: buildBulkPayload(false),
      });
      $("modal-bulk").classList.remove("open");
      showToast(`Ajuste masivo aplicado: ${res.changed} precios actualizados (Lote #${res.batch_id})`, "success");
      await loadPrices();
    } catch (err) {
      showToast(err.message, "error");
    }
  }

  /* ------------------------------------------------------------------ *
   * Historial de Batches y Rollback                                    *
   * ------------------------------------------------------------------ */
  async function openHistoryModal() {
    try {
      const res = await apiFetch("/api/batches");
      const tbody = $("history-tbody");
      if (!res.batches || !res.batches.length) {
        tbody.innerHTML = `<tr><td colspan="6" style="text-align:center; padding:18px;">No hay lotes registrados.</td></tr>`;
      } else {
        tbody.innerHTML = res.batches
          .map((b) => {
            let actionHtml = "";
            if (b.rolled_back_at) {
              actionHtml = `<span class="chip chip-same">Revertido (${escapeHtml(b.rolled_back_at)})</span>`;
            } else if (b.can_rollback) {
              actionHtml = `<button type="button" class="btn btn-sm btn-rollback" data-batch="${b.id}">Deshacer lote</button>`;
            } else {
              actionHtml = `<span class="chip chip-same">Rollback</span>`;
            }
            return `<tr>
              <td class="num-col">#${b.id}</td>
              <td><span class="chip chip-menu">${escapeHtml(b.source_type)}</span></td>
              <td>${escapeHtml(b.description)}</td>
              <td class="num-col">${b.changes_count}</td>
              <td style="font-size:12px; color: var(--text-muted);">${escapeHtml(b.created_at)}</td>
              <td>${actionHtml}</td>
            </tr>`;
          })
          .join("");
        tbody.querySelectorAll(".btn-rollback").forEach((btn) => {
          btn.addEventListener("click", async () => {
            const bid = btn.getAttribute("data-batch");
            await rollbackBatch(bid);
          });
        });
      }
      $("modal-history").classList.add("open");
    } catch (err) {
      showToast(err.message, "error");
    }
  }

  async function rollbackBatch(batchId) {
    try {
      const res = await apiFetch(`/api/batches/${batchId}/rollback`, { method: "POST" });
      showToast(`Lote #${batchId} revertido con éxito (Rollback #${res.rollback_batch_id})`, "success");
      await openHistoryModal();
      await loadMeta();
      await loadPrices();
    } catch (err) {
      showToast(err.message, "error");
    }
  }

  /* ------------------------------------------------------------------ *
   * 2. Importar Excel                                                  *
   * ------------------------------------------------------------------ */
  function readFileAsBase64(file) {
    return new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => resolve(reader.result);
      reader.onerror = (e) => reject(e);
      reader.readAsDataURL(file);
    });
  }

  async function buildExcelPayload() {
    const fileInput = $("excel-file-input");
    const pathInput = $("excel-path-input").value.trim();
    const rounding = $("excel-rounding").value;
    if (fileInput.files && fileInput.files[0]) {
      const file = fileInput.files[0];
      const b64 = await readFileAsBase64(file);
      return {
        filename: file.name,
        content_base64: b64,
        brand: state.brand,
        rounding_rule: rounding,
      };
    }
    if (pathInput) {
      return {
        xlsx_path: pathInput,
        brand: state.brand,
        rounding_rule: rounding,
      };
    }
    throw new Error("Selecciona un archivo .xlsx o escribe su ruta local.");
  }

  async function runExcelPreview() {
    try {
      const payload = await buildExcelPayload();
      const rep = await apiFetch("/api/excel/preview", { method: "POST", body: payload });
      state.excelReport = rep;
      renderExcelReport(rep);
      $("btn-excel-apply").disabled = false;
      showToast(`Vista previa generada: ${rep.total_products} productos analizados`, "success");
    } catch (err) {
      showToast(err.message, "error");
    }
  }

  async function runExcelApply() {
    try {
      const payload = await buildExcelPayload();
      const rep = await apiFetch("/api/excel/apply", { method: "POST", body: payload });
      state.excelReport = rep;
      renderExcelReport(rep);
      showToast(`Importación aplicada con éxito en Lote #${rep.batch_id}`, "success");
      await loadMeta();
      await loadPrices();
    } catch (err) {
      showToast(err.message, "error");
    }
  }

  function renderExcelReport(rep) {
    $("excel-kpis").style.display = "grid";
    $("excel-filter-bar").style.display = "flex";
    $("excel-results-wrapper").style.display = "block";

    $("kpi-excel-increased").textContent = String(rep.increased || 0);
    $("kpi-excel-decreased").textContent = String(rep.decreased || 0);
    $("kpi-excel-added").textContent = String(rep.added || 0);
    $("kpi-excel-removed").textContent = String(rep.removed || 0);
    $("kpi-excel-unchanged").textContent = String(rep.unchanged || 0);
    $("kpi-excel-skipped").textContent = String(rep.skipped_count || 0);

    const sheetsText = Object.entries(rep.sheet_counts || {})
      .map(([k, v]) => `${k}: ${v}`)
      .join(" · ");
    $("excel-sheet-summary").textContent = `Hojas: ${sheetsText}`;
    renderExcelEntriesTable();
  }

  function renderExcelEntriesTable() {
    if (!state.excelReport) return;
    const filterType = $("excel-filter-type").value;
    const q = ($("excel-filter-q").value || "").trim().toLowerCase();
    const entries = (state.excelReport.entries || []).filter((e) => {
      if (filterType !== "all" && e.change_type !== filterType) return false;
      if (q) {
        const hay = `${e.name || ""} ${e.section || ""} ${e.sheet || ""} ${e.variant || ""}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });

    const tbody = $("excel-tbody");
    if (!entries.length) {
      tbody.innerHTML = `<tr><td colspan="9" style="text-align:center; padding:18px;">No hay filas para este filtro.</td></tr>`;
      return;
    }
    tbody.innerHTML = entries
      .map((e) => {
        const badgeClass =
          e.change_type === "increased"
            ? "chip-up"
            : e.change_type === "decreased"
            ? "chip-down"
            : e.change_type === "removed"
            ? "chip-status-unmatched"
            : e.change_type === "added"
            ? "chip-status-confirmed"
            : "chip-same";
        return `<tr>
          <td style="font-size:12px; color: var(--text-muted);">${escapeHtml(e.sheet || "—")} ${e.row ? "#" + e.row : ""}</td>
          <td>${escapeHtml(e.variant)}</td>
          <td><span class="chip chip-menu">${escapeHtml(e.menu_type)}</span></td>
          <td>${escapeHtml(e.section || "—")}</td>
          <td style="font-weight:600;">${escapeHtml(e.name)}</td>
          <td><span class="chip ${badgeClass}">${escapeHtml(e.change_type)}</span></td>
          <td class="num-col">${formatMoney(e.old_price)}</td>
          <td class="num-col">${formatMoney(e.raw_excel_price)}</td>
          <td class="num-col" style="font-weight:700;">${formatMoney(e.new_price)}</td>
        </tr>`;
      })
      .join("");
  }

  /* ------------------------------------------------------------------ *
   * 3. Revisar Vínculos (Blueprints & Confirmación 1-Clic)             *
   * ------------------------------------------------------------------ */
  async function loadBlueprintsAndSlots() {
    const bpRes = await apiFetch("/api/blueprints");
    state.blueprints = bpRes.templates || [];
    const tot = bpRes.totals || {};

    $("kpi-bp-templates").textContent = String(bpRes.count || 0);
    $("kpi-bp-auto").textContent = String(tot.auto_matched || 0);
    $("kpi-bp-confirmed").textContent = String(tot.confirmed || 0);
    $("kpi-bp-pending").textContent = String(tot.pending || 0);
    $("kpi-bp-ignored").textContent = String(tot.ignored || 0);
    $("badge-pending-slots").textContent = String(tot.pending || 0);

    const tSel = $("bp-filter-template");
    const curTid = tSel.value;
    tSel.innerHTML =
      `<option value="all">Todas las plantillas (${state.blueprints.length} cartas)</option>` +
      state.blueprints
        .map(
          (t) =>
            `<option value="${t.id}">${escapeHtml(t.name)} — Pendientes: ${t.pending || 0} / Activos: ${t.active || 0}</option>`
        )
        .join("");
    if ([...tSel.options].some((o) => o.value === curTid)) {
      tSel.value = curTid;
    }

    await loadSlots();
  }

  async function loadSlots() {
    const params = new URLSearchParams({
      template_id: $("bp-filter-template").value,
      status: $("bp-filter-status").value,
      variant: state.variant,
      q: $("bp-filter-q").value.trim(),
    });
    const res = await apiFetch("/api/blueprints/slots?" + params.toString());
    state.slots = res.slots || [];
    $("bp-count-label").textContent = `Mostrando ${state.slots.length} slots`;
    renderSlotsTable();
  }

  function renderSlotsTable() {
    const tbody = $("bp-slots-tbody");
    if (!state.slots.length) {
      tbody.innerHTML = `<tr><td colspan="6" style="text-align:center; padding: 24px; color: var(--text-muted);">No hay slots en este filtro. ¡Todo confirmado!</td></tr>`;
      return;
    }

    tbody.innerHTML = state.slots
      .map((s) => {
        const dishText = s.matched_dish_text
          ? `<strong>${escapeHtml(s.matched_dish_text)}</strong>`
          : `<span style="color: var(--red); font-style: italic;">(Sin platillo geométrico — posible precio sobrante)</span>`;

        const linkedText = s.product_id
          ? `<div style="font-size:12px; margin-top:3px;">Vinculado a: <strong>${escapeHtml(s.product_name)}</strong> (${formatMoney(s.catalog_final_price)})</div>`
          : "";

        const candsHtml = (s.candidates || [])
          .map(
            (c) => `<button
              type="button"
              class="cand-btn btn-confirm-cand"
              data-slot="${s.id}"
              data-product="${c.product_id}"
              title="Confirmar vínculo con ${escapeHtml(c.display_name)} (${escapeHtml(c.menu_type)} / ${escapeHtml(c.section)})"
            >
              <span><strong>${escapeHtml(c.display_name)}</strong> <small style="color:var(--text-muted);">[${escapeHtml(c.menu_type)}]</small></span>
              <span style="font-family:var(--font-mono); font-weight:700;">${formatMoney(c.final_price)}</span>
              <span class="cand-conf">${Math.round((c.confidence || 0) * 100)}%</span>
            </button>`
          )
          .join("");

        return `<tr data-slot-id="${s.id}">
          <td>
            <div style="font-weight:700;">${escapeHtml(s.template_name)}</div>
            <div style="font-size:11.5px; color: var(--text-muted);">${escapeHtml(s.page_name)} · <code>${escapeHtml(s.layer_path)}</code></div>
          </td>
          <td>
            <div>${dishText}</div>
            <div style="font-size:11.5px; color: var(--text-muted);">Línea #${s.line_index} ${s.is_inline ? "· Inline" : ""}</div>
          </td>
          <td class="num-col" style="font-weight:700; font-size:14px;">${escapeHtml(s.original_token)}</td>
          <td>
            <span class="chip chip-status-${escapeHtml(s.status)}">${escapeHtml(s.status)}</span>
            <span style="font-size:11px; color:var(--text-muted); font-family:var(--font-mono);">conf ${Math.round((s.confidence || 0) * 100)}%</span>
            ${linkedText}
          </td>
          <td>
            <div class="candidates-list">
              ${candsHtml || `<span style="font-size:12px; color:var(--text-muted);">Sin sugerencias automáticas</span>`}
            </div>
          </td>
          <td>
            <div style="display:flex; gap:6px; flex-wrap:wrap;">
              <button type="button" class="btn btn-sm btn-search-prod" data-slot="${s.id}" data-dish="${escapeHtml(s.matched_dish_text || "")}">
                Buscar otro...
              </button>
              ${
                s.status !== "ignored"
                  ? `<button type="button" class="btn btn-sm btn-ignore-slot" data-slot="${s.id}" style="color:var(--red);">Ignorar</button>`
                  : ""
              }
            </div>
          </td>
        </tr>`;
      })
      .join("");

    tbody.querySelectorAll(".btn-confirm-cand").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const slotId = btn.getAttribute("data-slot");
        const prodId = btn.getAttribute("data-product");
        await confirmSlot(slotId, prodId);
      });
    });

    tbody.querySelectorAll(".btn-ignore-slot").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const slotId = btn.getAttribute("data-slot");
        await ignoreSlot(slotId);
      });
    });

    tbody.querySelectorAll(".btn-search-prod").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const slotId = btn.getAttribute("data-slot");
        const dish = btn.getAttribute("data-dish") || "";
        await openProductSearchModal(slotId, dish);
      });
    });
  }

  async function confirmSlot(slotId, productId) {
    try {
      const res = await apiFetch(`/api/blueprints/slots/${slotId}/confirm`, {
        method: "POST",
        body: { product_id: Number(productId), price_label: "default" },
      });
      showToast(`Slot #${slotId} confirmado → ${res.slot.product_name}`, "success");
      $("modal-product-search").classList.remove("open");
      await loadMeta();
      await loadBlueprintsAndSlots();
    } catch (err) {
      showToast(err.message, "error");
    }
  }

  async function ignoreSlot(slotId) {
    try {
      await apiFetch(`/api/blueprints/slots/${slotId}/ignore`, { method: "POST" });
      showToast(`Slot #${slotId} marcado como ignorado`, "info");
      await loadMeta();
      await loadBlueprintsAndSlots();
    } catch (err) {
      showToast(err.message, "error");
    }
  }

  async function openProductSearchModal(slotId, initialQuery) {
    state.activeSlotForSearch = slotId;
    $("modal-search-title").textContent = `Vincular Slot #${slotId} con producto del catálogo`;
    $("modal-search-input").value = initialQuery;
    $("modal-product-search").classList.add("open");
    await runModalProductSearch();
  }

  async function runModalProductSearch() {
    const q = $("modal-search-input").value.trim();
    const params = new URLSearchParams({
      q: q,
      brand: state.brand,
      variant: state.variant,
      limit: "40",
    });
    const res = await apiFetch("/api/products/search?" + params.toString());
    const tbody = $("modal-search-tbody");
    if (!res.products || !res.products.length) {
      tbody.innerHTML = `<tr><td colspan="5" style="text-align:center; padding:16px;">Sin resultados para "${escapeHtml(q)}"</td></tr>`;
      return;
    }
    tbody.innerHTML = res.products
      .map(
        (p) => `<tr>
          <td><span class="chip chip-menu">${escapeHtml(p.menu_type)}</span></td>
          <td>${escapeHtml(p.section || "—")}</td>
          <td style="font-weight:600;">${escapeHtml(p.display_name)}</td>
          <td class="num-col" style="font-weight:700;">${formatMoney(p.final_price)}</td>
          <td>
            <button type="button" class="btn btn-sm btn-primary btn-pick-prod" data-product="${p.product_id}">
              Vincular
            </button>
          </td>
        </tr>`
      )
      .join("");

    tbody.querySelectorAll(".btn-pick-prod").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const pid = btn.getAttribute("data-product");
        if (state.activeSlotForSearch) {
          await confirmSlot(state.activeSlotForSearch, pid);
        }
      });
    });
  }

  /* ------------------------------------------------------------------ *\
   * 4. Exportar (Fase 4B) + Re-escaneo de plantillas                     *\
   * ------------------------------------------------------------------ */
  async function loadExportTab() {
    try {
      const [statusRes, iccRes, runsRes] = await Promise.all([
        apiFetch("/api/templates/status"),
        apiFetch("/api/icc-profiles"),
        apiFetch("/api/exports/runs"),
      ]);
      state.exportTemplates = statusRes.templates || [];
      state.photoshopAvailable = !!statusRes.photoshop_available;
      renderExportTemplateSelect();
      renderIccSelect(iccRes.profiles || []);
      renderExportHistory(runsRes.runs || []);
      updateExportButtons();
    } catch (err) {
      showToast("Error al cargar el panel de exportación: " + err.message, "error");
    }
  }

  function currentExportTemplate() {
    const tid = Number($("export-template").value);
    return state.exportTemplates.find((t) => t.id === tid) || null;
  }

  function renderExportTemplateSelect() {
    const sel = $("export-template");
    const cur = sel.value;
    sel.innerHTML = state.exportTemplates
      .map(
        (t) =>
          `<option value="${t.id}">${escapeHtml(t.name)} (${escapeHtml(t.menu_type || "carta")})</option>`
      )
      .join("");
    if ([...sel.options].some((o) => o.value === cur)) {
      sel.value = cur;
    }
    renderExportBadge();
  }

  function renderExportBadge() {
    const t = currentExportTemplate();
    const badge = $("export-template-badge");
    if (!t) {
      badge.className = "chip chip-same";
      badge.textContent = "Sin carta seleccionada";
    } else if (t.compiled) {
      badge.className = "chip chip-up";
      badge.textContent = `Compilada · ${t.compiled_pages} págs (0% Photoshop listo)`;
    } else {
      badge.className = "chip chip-status-needs_confirmation";
      badge.textContent = "Requiere compilar 1 vez en Photoshop";
    }
    updateExportButtons();
  }

  function updateExportButtons() {
    const t = currentExportTemplate();
    const fast = $("btn-export-fast");
    const ps = $("btn-export-ps");
    if (!t) {
      fast.disabled = true;
      ps.disabled = true;
      return;
    }
    fast.disabled = !t.compiled || state.exportBusy;
    fast.title = t.compiled
      ? "Exporta JPGs, PDF CMYK y TIFF sin abrir Photoshop"
      : "Esta carta aún no se compila. Pulsa 'Compilar / Generar .tif Editable (Photoshop)' primero (1 sola vez).";
    ps.disabled = state.exportBusy || !t.master_exists;
    ps.title = t.master_exists
      ? "Abre Photoshop una vez para compilar fondos y/o generar el .tif editable con capas"
      : "No se encontró el archivo maestro .tif de esta carta en disco";
  }

  function renderIccSelect(profiles) {
    const sel = $("export-icc");
    const cur = sel.value;
    sel.innerHTML = profiles
      .map(
        (p) =>
          `<option value="${escapeHtml(p.code)}">${escapeHtml(p.name)}</option>`
      )
      .join("");
    if ([...sel.options].some((o) => o.value === cur)) {
      sel.value = cur;
    }
  }

  function setExportStatus(msg, isError) {
    const el = $("export-status");
    el.textContent = msg || "";
    el.classList.toggle("error", !!isError);
  }

  function setExportBusy(busy, msg) {
    state.exportBusy = busy;
    updateExportButtons();
    if (busy) setExportStatus(msg || "Procesando...", false);
  }

  async function runFastExport() {
    const t = currentExportTemplate();
    if (!t || !t.compiled || state.exportBusy) return;
    setExportBusy(true, "Exportando en modo rápido (0% Photoshop)...");
    try {
      const res = await apiFetch("/api/exports/fast", {
        method: "POST",
        body: {
          template_id: t.id,
          variant: state.variant,
          icc_profile: $("export-icc").value,
          export_jpg: $("export-jpg").checked,
          highlight_changes: $("export-highlight").checked,
          export_pdf: $("export-pdf").checked,
          export_tiff: $("export-tiff").checked,
        },
      });
      renderExportResult(res);
      showToast(
        `Exportación rápida lista: ${res.changed_prices_count} precios con cambios en ${res.elapsed_s} s`,
        res.validation && res.validation.ok ? "success" : "error"
      );
      await refreshExportHistory();
    } catch (err) {
      setExportStatus("Error: " + err.message, true);
      showToast(err.message, "error");
    } finally {
      state.exportBusy = false;
      updateExportButtons();
    }
  }

  async function runPhotoshopExport() {
    const t = currentExportTemplate();
    if (!t || state.exportBusy) return;
    const ok = window.confirm(
      "Se abrirá Photoshop para compilar los fondos y/o generar el .tif editable con capas. " +
        "Puede tardar varios minutos. ¿Continuar?"
    );
    if (!ok) return;
    setExportBusy(true, "Compilando en Photoshop (no cierres esta ventana)...");
    try {
      const res = await apiFetch("/api/exports/photoshop", {
        method: "POST",
        body: {
          template_id: t.id,
          variant: state.variant,
          compile_backgrounds: true,
          save_editable_tiff: true,
          clean_legacy_groups: $("export-clean-legacy").checked,
          export_review_jpg: true,
        },
      });
      renderExportResult(res);
      showToast(
        res.ok
          ? "Compilación Photoshop lista y verificada"
          : "Photoshop terminó con problemas: " + (res.error || "verificación fallida"),
        res.ok ? "success" : "error"
      );
      await loadExportTab();
    } catch (err) {
      setExportStatus("Error: " + err.message, true);
      showToast(err.message, "error");
    } finally {
      state.exportBusy = false;
      updateExportButtons();
    }
  }

  const CHECK_LABELS = {
    pdf_multipagina: "PDF imprenta CMYK · N/N páginas",
    jpgs_revision: "JPGs de revisión RGB",
    jpgs_cambios: "JPGs de cambios resaltados",
    originales_intactos: "0 originales modificados",
  };

  function checkLabel(c) {
    if (CHECK_LABELS[c.check]) return CHECK_LABELS[c.check];
    if (c.check.startsWith("tiff_pag"))
      return "TIFF CMYK 4 canales · 300 DPI · ICC — Pág " + c.check.slice(8);
    if (c.check.startsWith("pdf_pag")) return "PDF CMYK — Pág " + c.check.slice(7);
    return c.check;
  }

  function renderExportResult(res) {
    state.exportRun = res;
    state.exportPageIndex = 0;
    state.exportViewChanges = false;
    $("export-view-toggle").checked = false;

    const vCard = $("export-validation-card");
    vCard.style.display = "flex";
    const globalChip = $("export-validation-global");
    let ok = null;
    let items = [];
    if (res.validation) {
      ok = !!res.validation.ok;
      items = (res.validation.checks || []).map((c) => ({
        label: checkLabel(c),
        ok: !!c.ok,
        errors: c.errors || [],
      }));
    } else if (res.verification) {
      const v = res.verification;
      ok = !!v.ok;
      const pr = v.prices || {};
      const fonts = v.fonts || {};
      const integ = v.integrity || {};
      const dpi = Array.isArray(integ.dpi) ? integ.dpi[0] : integ.dpi;
      items = [
        {
          label: `Precios actualizados y verificados (${pr.verified ?? 0}/${pr.bound ?? 0})`,
          ok: (pr.verified ?? 0) === (pr.bound ?? 0),
          errors: [],
        },
        {
          label: "0 caídas a MyriadPro-Regular",
          ok: !(fonts.myriad_fallbacks || []).length,
          errors: (fonts.myriad_fallbacks || []).map((f) => JSON.stringify(f)),
        },
        {
          label: `Integridad ${integ.color_mode || "?"} · ${dpi ?? "?"} DPI · ICC ${integ.icc_profile_name || "?"}`,
          ok: ok,
          errors: v.problems || [],
        },
      ];
    }
    globalChip.className = "chip " + (ok ? "chip-up" : "chip-status-unmatched");
    globalChip.textContent = ok ? "Todo en orden" : "Revisar errores";
    $("export-validation-checks").innerHTML = items
      .map(
        (it) => `<div class="validation-row ${it.ok ? "ok" : "fail"}">
          <span class="validation-mark">${it.ok ? "✓" : "✗"}</span>
          <div>
            <div class="validation-label">${escapeHtml(it.label)}</div>
            ${
              it.errors.length
                ? `<div class="validation-errors">${it.errors
                    .map((e) => escapeHtml(e))
                    .join("<br/>")}</div>`
                : ""
            }
          </div>
        </div>`
      )
      .join("");
    renderRunDownloads(res);
    renderExportViewer();
    setExportStatus(`Corrida ${res.run_id} · ${res.elapsed_s} s`, false);
  }

  function renderRunDownloads(res) {
    const parts = [];
    if (res.elapsed_s !== undefined && res.elapsed_s !== null)
      parts.push(`Tiempo total: <strong>${res.elapsed_s} s</strong>`);
    if (res.changed_prices_count !== undefined && res.changed_prices_count !== null)
      parts.push(`Precios con cambios: <strong>${res.changed_prices_count}</strong>`);
    if (res.icc_final)
      parts.push(
        `ICC salida: <strong>${escapeHtml(res.icc_final)}</strong>` +
          (res.icc_source ? ` (origen: ${escapeHtml(res.icc_source)})` : "")
      );
    const links = [];
    if (res.pdf_url)
      links.push(`<a class="btn btn-sm" href="${res.pdf_url}" download>Descargar PDF imprenta</a>`);
    (res.tiff_urls || []).forEach((u, i) =>
      links.push(`<a class="btn btn-sm" href="${u}" download>TIFF Pág ${i + 1}</a>`)
    );
    if (res.editable_tiff_url)
      links.push(`<a class="btn btn-sm" href="${res.editable_tiff_url}" download>.tif editable</a>`);
    if (res.run_id)
      links.push(
        `<button type="button" class="btn btn-sm btn-open-run-meta" data-run="${escapeHtml(res.run_id)}">Abrir carpeta</button>`
      );
    const meta = $("export-run-meta");
    meta.innerHTML =
      `<div class="export-run-stats">${parts.join(" · ")}</div>` +
      `<div class="filter-group">${links.join("")}</div>`;
    const ob = meta.querySelector(".btn-open-run-meta");
    if (ob)
      ob.addEventListener("click", () => openRunFolder(ob.getAttribute("data-run")));
  }

  function updateViewerImage() {
    const run = state.exportRun;
    if (!run || !run.pages || !run.pages.length) return;
    const page = run.pages[state.exportPageIndex] || run.pages[0];
    const img = $("export-page-img");
    const useChanges = state.exportViewChanges && page.changes_url;
    img.src = useChanges ? page.changes_url : page.normal_url;
    img.alt = `Página ${page.page} de ${run.template_name || "la carta"} (${
      useChanges ? "cambios resaltados" : "vista normal"
    })`;
  }

  function renderExportViewer() {
    const run = state.exportRun;
    const card = $("export-viewer-card");
    if (!run || !run.pages || !run.pages.length) {
      card.style.display = "none";
      return;
    }
    card.style.display = "flex";
    const pills = $("export-page-pills");
    pills.innerHTML = run.pages
      .map(
        (p, i) =>
          `<button type="button" class="pill-btn ${
            i === state.exportPageIndex ? "active" : ""
          }" data-page-idx="${i}">Pag ${escapeHtml(p.page)}</button>`
      )
      .join("");
    pills.querySelectorAll(".pill-btn").forEach((b) =>
      b.addEventListener("click", () => {
        state.exportPageIndex = Number(b.getAttribute("data-page-idx"));
        renderExportViewer();
      })
    );
    const page = run.pages[state.exportPageIndex] || run.pages[0];
    const toggle = $("export-view-toggle");
    const hasChanges = !!page.changes_url;
    toggle.disabled = !hasChanges;
    if (!hasChanges) {
      toggle.checked = false;
      state.exportViewChanges = false;
    }
    updateViewerImage();
    $("export-viewer-hint").textContent = hasChanges
      ? "Interruptor instantáneo: compara la vista normal con los cambios resaltados antes de enviar a revisión o imprenta."
      : "Esta corrida no incluye JPGs de cambios resaltados.";
  }

  function renderExportHistory(runs) {
    const list = $("export-history-list");
    if (!runs.length) {
      list.innerHTML = `<div class="export-hint">Aún no hay exportaciones en la carpeta de salida.</div>`;
      return;
    }
    list.innerHTML = runs
      .map((r, i) => {
        const okVal = r.validation_ok ?? r.verification_ok;
        const okChip =
          okVal === true
            ? `<span class="chip chip-up">Validada</span>`
            : okVal === false
            ? `<span class="chip chip-status-unmatched">Con errores</span>`
            : `<span class="chip chip-same">Sin validar</span>`;
        const engine = r.engine === "photoshop" ? "Photoshop" : "Rápido (0% PS)";
        const nPages = r.pages_count || (r.pages || []).length;
        return `<div class="export-history-row">
          <div class="export-history-info">
            <div><strong>${escapeHtml(r.template_name || r.run_id)}</strong>
              <span class="chip chip-menu">${engine}</span>${okChip}</div>
            <div class="export-hint">${escapeHtml(r.created_at || "")} · ${nPages} págs · ${
          r.changed_prices_count ?? 0
        } cambios · ${r.elapsed_s ?? "?"} s</div>
          </div>
          <div class="filter-group">
            ${
              r.pages && r.pages.length
                ? `<button type="button" class="btn btn-sm btn-view-run" data-run-idx="${i}">Ver páginas</button>`
                : ""
            }
            <button type="button" class="btn btn-sm btn-open-run" data-run="${escapeHtml(r.run_id)}">Abrir carpeta</button>
          </div>
        </div>`;
      })
      .join("");
    list.querySelectorAll(".btn-view-run").forEach((b) =>
      b.addEventListener("click", () => {
        const r = runs[Number(b.getAttribute("data-run-idx"))];
        state.exportRun = r;
        state.exportPageIndex = 0;
        state.exportViewChanges = false;
        $("export-view-toggle").checked = false;
        renderExportViewer();
        renderRunDownloads(r);
        setExportStatus(`Mostrando corrida previa ${r.run_id}`, false);
        $("export-viewer-card").scrollIntoView({ behavior: "smooth", block: "nearest" });
      })
    );
    list.querySelectorAll(".btn-open-run").forEach((b) =>
      b.addEventListener("click", () => openRunFolder(b.getAttribute("data-run")))
    );
  }

  async function refreshExportHistory() {
    try {
      const res = await apiFetch("/api/exports/runs");
      renderExportHistory(res.runs || []);
    } catch (err) {
      showToast("No se pudo actualizar el historial: " + err.message, "error");
    }
  }

  async function openRunFolder(runId) {
    try {
      await apiFetch("/api/exports/open-folder", {
        method: "POST",
        body: { run_id: runId },
      });
      showToast("Carpeta abierta en el Explorador de Windows", "info");
    } catch (err) {
      showToast(err.message, "error");
    }
  }

  async function rescanTemplate() {
    const tid = $("bp-filter-template").value;
    if (!tid || tid === "all") {
      showToast("Selecciona una carta concreta en el filtro de plantilla para re-escanearla.", "info");
      return;
    }
    const btn = $("btn-rescan");
    const origText = btn.textContent;
    btn.disabled = true;
    btn.textContent = "Re-escaneando...";
    $("rescan-summary").textContent = " Re-escaneando (conservando tus confirmaciones)...";
    try {
      const res = await apiFetch(`/api/blueprints/${tid}/rescan`, {
        method: "POST",
        body: { ignore_legacy: true },
      });
      const preserved = res.preserved_confirmations ?? 0;
      const pending = res.needs_confirmation ?? res.pending_slots ?? 0;
      const total = res.total_slots ?? 0;
      $("rescan-summary").textContent =
        ` Listo: ${preserved} confirmaciones preservadas · ${pending} pendientes de ${total} slots.`;
      showToast(
        `Re-escaneo completo: ${preserved} confirmaciones preservadas, ${pending} pendientes`,
        "success"
      );
      await loadMeta();
      await loadBlueprintsAndSlots();
    } catch (err) {
      $("rescan-summary").textContent = "";
      showToast(err.message, "error");
    } finally {
      btn.disabled = false;
      btn.textContent = origText;
    }
  }

  /* ------------------------------------------------------------------ *\
   * Eventos de Navegación y Controles                                  *\
   * ------------------------------------------------------------------ */
  function bindEvents() {
    // Pestañas
    document.querySelectorAll(".tab-btn").forEach((btn) => {
      btn.addEventListener("click", async () => {
        document.querySelectorAll(".tab-btn").forEach((b) => b.classList.remove("active"));
        document.querySelectorAll(".tab-panel").forEach((p) => p.classList.remove("active"));
        btn.classList.add("active");
        const target = $(btn.getAttribute("data-tab"));
        if (target) target.classList.add("active");
        if (btn.getAttribute("data-tab") === "tab-blueprints") {
          await loadBlueprintsAndSlots();
        }
        if (btn.getAttribute("data-tab") === "tab-export") {
          await loadExportTab();
        }
      });
    });

    // Marca / Variante
    $("select-brand").addEventListener("change", async (e) => {
      state.brand = e.target.value;
      await loadMeta();
      await loadPrices();
    });

    $("select-variant").addEventListener("change", async (e) => {
      state.variant = e.target.value;
      await loadPrices();
      if ($("tab-blueprints").classList.contains("active")) {
        await loadSlots();
      }
      if ($("tab-export").classList.contains("active")) {
        await loadExportTab();
      }
    });

    // Filtros de Hoja de Precios
    document.querySelectorAll("#menu-pills .pill-btn").forEach((btn) => {
      btn.addEventListener("click", async () => {
        document.querySelectorAll("#menu-pills .pill-btn").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        state.menu = btn.getAttribute("data-menu");
        populateSectionDropdown();
        await loadPrices();
      });
    });

    $("filter-section").addEventListener("change", async (e) => {
      state.section = e.target.value;
      await loadPrices();
    });

    let searchTimer = null;
    $("filter-search").addEventListener("input", (e) => {
      clearTimeout(searchTimer);
      searchTimer = setTimeout(async () => {
        state.searchQuery = e.target.value;
        await loadPrices();
      }, 150);
    });

    // Ajuste Masivo
    $("btn-bulk-preview").addEventListener("click", openBulkPreview);
    $("btn-bulk-apply").addEventListener("click", openBulkPreview);
    $("btn-confirm-bulk-modal").addEventListener("click", applyBulkAdjust);
    $("btn-close-bulk-modal").addEventListener("click", () => $("modal-bulk").classList.remove("open"));
    $("btn-cancel-bulk-modal").addEventListener("click", () => $("modal-bulk").classList.remove("open"));

    // Historial
    $("btn-open-history").addEventListener("click", openHistoryModal);
    $("btn-close-history-modal").addEventListener("click", () => $("modal-history").classList.remove("open"));

    // Excel
    $("btn-excel-preview").addEventListener("click", runExcelPreview);
    $("btn-excel-apply").addEventListener("click", runExcelApply);
    $("excel-filter-type").addEventListener("change", renderExcelEntriesTable);
    $("excel-filter-q").addEventListener("input", renderExcelEntriesTable);

    // Blueprints
    $("bp-filter-template").addEventListener("change", loadSlots);
    $("bp-filter-status").addEventListener("change", loadSlots);
    $("bp-filter-q").addEventListener("input", loadSlots);

    // Modal búsqueda de producto
    $("btn-close-search-modal").addEventListener("click", () => $("modal-product-search").classList.remove("open"));
    $("modal-search-input").addEventListener("input", runModalProductSearch);

    // Re-escaneo de plantillas (Fase 4B)
    $("btn-rescan").addEventListener("click", rescanTemplate);

    // Exportar (Fase 4B)
    $("export-template").addEventListener("change", renderExportBadge);
    $("btn-export-fast").addEventListener("click", runFastExport);
    $("btn-export-ps").addEventListener("click", runPhotoshopExport);
    $("btn-refresh-runs").addEventListener("click", refreshExportHistory);
    $("export-view-toggle").addEventListener("change", (e) => {
      state.exportViewChanges = e.target.checked;
      updateViewerImage();
    });
  }

  async function init() {
    bindEvents();
    try {
      await loadMeta();
      await loadPrices();
    } catch (err) {
      showToast("Error al conectar con la API local: " + err.message, "error");
    }
  }

  document.addEventListener("DOMContentLoaded", init);
})();
