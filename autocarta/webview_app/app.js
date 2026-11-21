/* ==========================================================================
   AutoCarta WebView2 Interactive Frontend Controller
   Se comunica exclusivamente via window.pywebview.api (0 puertos TCP).
   ========================================================================== */
(function () {
  "use strict";

  const state = {
    view: "preview", // "preview" | "sheet"
    bootstrap: null,
    brands: [],
    activeBrand: null,
    categories: [], // solo las categorías de activeBrand
    activeCategory: null,
    menus: [],
    activeMenu: null,
    templates: [],
    activeTemplate: null,
    pages: [],
    activePage: null,
    iccProfiles: [],
    activeIcc: "Coated FOGRA39",
    guidesEnabled: false,
    guidesData: null,
    linksUnlocked: false,
    linkGroups: [],
    selectedProductId: null,
    selectedGroupId: null,
    spaceHeld: false,
    zoom: 1.0,
    panX: 0,
    panY: 0,
    roundingRule: "psychological_mvc",

    // Data loaded for current brand + menu
    previewRows: [],
    globals: [],
    excludedGlobalIds: new Set(),
    sheetRows: [], // filas consolidadas multi-categoría
    spellFlags: {}, // product_id -> spellcheck result
    ignoredSpellIds: new Set(),

    // Sheet selection
    selStart: null, // {rowIdx, colCode}
    selEnd: null,
    selectedCells: [], // [{rowIdx, colCode, product_price_id}]

    // Import modal state
    importTab: "paste",
    pendingPasteMatches: [],
    pickedXlsxPath: null,
    pendingXlsxAction: null,
    pickedDesignPath: null,

    // Quick filter de la hoja: all | edited | spell | unlinked
    sheetFilter: "all",
  };

  // ---------- Async sequencing (descarta respuestas obsoletas) ----------
  let proofSeq = 0;
  let linksSeq = 0;
  let guidesSeq = 0;

  // ---------- Pop de páginas (un solo listener vivo) ----------
  let activeJumpPop = null;
  let activeJumpPopClose = null;

  function closeJumpPop() {
    if (!activeJumpPop) return false;
    document.removeEventListener("click", activeJumpPopClose);
    activeJumpPop.remove();
    activeJumpPop = null;
    activeJumpPopClose = null;
    return true;
  }

  // Finaliza drags aunque el puntero/ventana se suelte fuera del WebView2.
  function attachDragTerminators(onUp, onCancel) {
    let finished = false;
    const cleanup = () => {
      window.removeEventListener("mouseup", handleUp);
      window.removeEventListener("blur", handleCancel);
      document.removeEventListener("mouseleave", handleCancel);
    };
    const handleUp = (ev) => {
      if (finished) return;
      finished = true;
      cleanup();
      try {
        const p = onUp(ev);
        if (p && typeof p.catch === "function") p.catch(() => {});
      } catch (_e) { /* drag terminado */ }
    };
    const handleCancel = () => {
      if (finished) return;
      finished = true;
      cleanup();
      if (onCancel) {
        try { onCancel(); } catch (_e) { /* drag cancelado */ }
      }
    };
    window.addEventListener("mouseup", handleUp);
    window.addEventListener("blur", handleCancel);
    document.addEventListener("mouseleave", handleCancel);
  }

  // ---------- Bridge Helper ----------
  function hasBridge() {
    return !!(window.pywebview && window.pywebview.api);
  }

  async function api(method, ...args) {
    if (!hasBridge()) {
      return { ok: false, error: "Sin conexión pywebview (modo solo lectura)." };
    }
    const fn = window.pywebview.api[method];
    if (typeof fn !== "function") {
      return { ok: false, error: `Método no disponible en puente: ${method}` };
    }
    try {
      return await fn(...args);
    } catch (err) {
      return { ok: false, error: String(err && err.message ? err.message : err) };
    }
  }

  // ---------- UI Utilities ----------
  const $ = (id) => document.getElementById(id);

  function toast(msg, isErr = false, dedupeKey = null) {
    const stack = $("toastStack");
    if (!stack) return;
    if (dedupeKey) {
      const existing = stack.querySelector(`[data-toast-key="${dedupeKey}"]`);
      if (existing) existing.remove();
    }
    // Máximo 3 notificaciones visibles simultáneamente
    while (stack.children.length >= 3) {
      stack.firstElementChild.remove();
    }
    const el = document.createElement("div");
    el.className = "toast" + (isErr ? " is-err" : "");
    if (dedupeKey) el.dataset.toastKey = dedupeKey;
    el.textContent = msg;
    stack.appendChild(el);
    setTimeout(() => { if (el.parentNode) el.remove(); }, 3000);
  }

  function formatMoney(val) {
    if (val === null || val === undefined || val === "") return "—";
    const num = Number(String(val).replace(/[$,]/g, ""));
    if (Number.isNaN(num)) return String(val);
    const rounded = Number.isInteger(num) ? num.toLocaleString("es-MX") : num.toLocaleString("es-MX", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
    return `$${rounded}`;
  }

  function parseNumeric(val) {
    if (val === null || val === undefined || val === "") return null;
    const n = Number(String(val).replace(/[$,\s]/g, ""));
    return Number.isFinite(n) ? n : null;
  }

  function colLetter(idx) {
    // 0 -> A, 1 -> B, 2 -> C...
    let s = "";
    let n = idx + 1;
    while (n > 0) {
      const rem = (n - 1) % 26;
      s = String.fromCharCode(65 + rem) + s;
      n = Math.floor((n - 1) / 26);
    }
    return s;
  }

  function escapeHtml(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  // ---------- Branding & Theme ----------
  function applyBranding(b) {
    if (!b) return;
    const primary = (b.colors && b.colors.primary) || b.primary_color;
    const accent = (b.colors && b.colors.accent) || b.accent_color;
    if (primary) {
      document.documentElement.style.setProperty("--brand-primary", primary);
    }
    if (accent) {
      document.documentElement.style.setProperty("--brand-accent", accent);
    }
    const appTitle = b.app_name || b.app_title;
    if (appTitle) {
      $("appWordmark").textContent = appTitle;
    }
    const logo = $("brandLogo");
    if (b.logo_data_uri) {
      logo.src = b.logo_data_uri;
      logo.hidden = false;
    } else {
      logo.hidden = true;
    }
  }

  // ---------- Bootstrap ----------
  async function loadBootstrap() {
    const res = await api("get_bootstrap");
    if (!res.ok) {
      toast(res.error || "No se pudo cargar el espacio de trabajo", true);
      return;
    }
    state.bootstrap = res;
    applyBranding(res.branding);

    state.brands = res.brands || [];
    state.templates = res.templates || [];
    state.iccProfiles = res.icc_profiles || [];
    state.menus = res.menus && res.menus.length ? res.menus : ["desayunos", "comidas", "bebidas"];

    renderDoctorBadge(res.doctor);
    renderIccDropdowns();
    renderBrandSelect();

    const firstBrand = res.active_brand || state.brands[0] || null;
    if (!firstBrand || !state.templates.length) {
      state.activeBrand = firstBrand;
      const empty = $("previewEmpty");
      const msg = empty && empty.querySelector("p");
      $("previewLoader").hidden = true;
      $("previewImage").hidden = true;
      $("activePageHeading").textContent = "Sin carta";
      $("editorStats").innerHTML = "";
      if (msg) msg.textContent = "Aún no hay carta cargada. Importa un diseño para empezar.";
      if (empty) empty.hidden = false;
      renderManageList();
      return;
    }
    await selectBrand(firstBrand.code, false);
    renderManageList();
  }

  function renderDoctorBadge(doc) {
    const dot = $("doctorDot");
    const lbl = $("doctorLabel");
    const btn = $("btnDoctorStatus");
    if (!doc || !dot || !lbl) return;
    dot.classList.remove("is-warn", "is-err");
    if (btn) btn.classList.remove("has-alert");
    if (doc.ok && !(doc.warnings && doc.warnings.length)) {
      lbl.textContent = "Diagnóstico";
    } else if (doc.ok) {
      dot.classList.add("is-warn");
      lbl.textContent = `${doc.warnings.length} aviso(s)`;
    } else {
      dot.classList.add("is-err");
      if (btn) btn.classList.add("has-alert");
      lbl.textContent = "Revisar";
    }
  }

  function highlightTypoWords(name, spell, productId) {
    const raw = String(name || "");
    if (!spell || !spell.has_issues || !(spell.flags && spell.flags.length) || state.ignoredSpellIds.has(productId)) {
      return escapeHtml(raw);
    }
    const flags = [...spell.flags].sort((a, b) => a.start - b.start);
    let out = "";
    let cursor = 0;
    for (const f of flags) {
      if (f.start >= cursor && f.end <= raw.length) {
        out += escapeHtml(raw.slice(cursor, f.start));
        const sug = (f.suggestions || []).join(", ");
        out += `<mark class="typo-word" data-spell-pid="${productId}" title="Posible falta de ortografía${sug ? ` · Sugerencia: ${escapeHtml(sug)}` : ""} (clic para ver opciones)">${escapeHtml(raw.slice(f.start, f.end))}</mark>`;
        cursor = f.end;
      }
    }
    out += escapeHtml(raw.slice(cursor));
    return out;
  }

  function shortIccLabel(name) {
    return String(name || "").replace(/\s*\(ISO [^)]+\)/i, "").trim();
  }

  function renderIccDropdowns() {
    const profiles = state.iccProfiles.length
      ? state.iccProfiles
      : [{ name: "Coated FOGRA39" }, { name: "GRACoL 2006 Coated1" }, { name: "US Web Coated (SWOP) v2" }, { name: "PSO Coated v3 (FOGRA51)" }, { name: "Japan Web Coated (Ad)" }];

    for (const selectId of ["iccSelect", "expIccSelect"]) {
      const sel = $(selectId);
      sel.innerHTML = "";
      for (const p of profiles) {
        const rawName = p.name || p.id || p;
        const opt = document.createElement("option");
        opt.value = rawName;
        opt.textContent = selectId === "iccSelect" ? shortIccLabel(p.label || rawName) : (p.label || rawName);
        if (opt.value === state.activeIcc) opt.selected = true;
        sel.appendChild(opt);
      }
      if (profiles.length && !profiles.some((p) => (p.name || p) === state.activeIcc)) {
        state.activeIcc = profiles[0].name || profiles[0];
        sel.value = state.activeIcc;
      }
    }
  }

  function renderBrandSelect() {
    const sel = $("brandSelect");
    sel.innerHTML = "";
    for (const b of state.brands) {
      const opt = document.createElement("option");
      opt.value = b.code;
      opt.textContent = b.name || b.code;
      sel.appendChild(opt);
    }
  }

  const MENU_ORDER = ["desayunos", "comidas", "cenas", "bebidas", "postres", "general"];
  function sortMenus(list) {
    return [...list].sort((a, b) => {
      const ia = MENU_ORDER.indexOf(String(a || "").toLowerCase());
      const ib = MENU_ORDER.indexOf(String(b || "").toLowerCase());
      if (ia !== -1 && ib !== -1) return ia - ib;
      if (ia !== -1) return -1;
      if (ib !== -1) return 1;
      return String(a).localeCompare(String(b));
    });
  }

  // ---------- Brand / Category / Menu Selection ----------
  async function selectBrand(brandCode, preserveMenu = false) {
    exitLinksMode();
    const brand = state.brands.find((b) => b.code === brandCode) || state.brands[0];
    if (!brand) return;
    state.activeBrand = brand;
    $("brandSelect").value = brand.code;

    // SOLO categorías de esta marca (nunca mezclar categorías de otra marca)
    const byBrand = (state.bootstrap && state.bootstrap.categories_by_brand) || {};
    state.categories = byBrand[String(brand.id)] || [];
    state.activeCategory = state.categories[0] || null;

    renderCategoryPills();
    renderExportCategoryOptions();

    // Menús disponibles para esta marca en orden natural (Desayunos → Comidas → Bebidas)
    const brandTemplates = state.templates.filter((t) => t.brand_id === brand.id);
    const tplMenus = [...new Set(brandTemplates.map((t) => t.menu_type).filter(Boolean))];
    const menus = sortMenus(tplMenus.length ? tplMenus : state.menus);
    state.menus = menus;

    if (!preserveMenu || !menus.includes(state.activeMenu)) {
      state.activeMenu = menus[0] || "desayunos";
    }
    renderMenuPills();
    renderManageList();
    await refreshActiveContext();
  }

  function renderCategoryPills() {
    const nav = $("categoryPills");
    nav.innerHTML = "";
    for (const cat of state.categories) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "cat-pill" + (state.activeCategory && state.activeCategory.code === cat.code ? " is-active" : "");
      btn.textContent = cat.name || cat.code;
      btn.addEventListener("click", () => selectCategory(cat.code));
      nav.appendChild(btn);
    }
  }

  function renderExportCategoryOptions() {
    const sel = $("expCategorySelect");
    sel.innerHTML = "";
    for (const cat of state.categories) {
      const opt = document.createElement("option");
      opt.value = cat.code;
      opt.textContent = cat.name || cat.code;
      if (state.activeCategory && cat.code === state.activeCategory.code) opt.selected = true;
      sel.appendChild(opt);
    }
  }

  function renderMenuPills() {
    const nav = $("menuPills");
    nav.innerHTML = "";
    for (const m of state.menus) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "menu-pill" + (state.activeMenu === m ? " is-active" : "");
      btn.textContent = m.charAt(0).toUpperCase() + m.slice(1);
      btn.addEventListener("click", () => selectMenu(m));
      nav.appendChild(btn);
    }
    $("expActiveMenuName").textContent = state.activeMenu
      ? state.activeMenu.charAt(0).toUpperCase() + state.activeMenu.slice(1)
      : "Activo";
  }

  async function selectCategory(catCode) {
    exitLinksMode();
    const cat = state.categories.find((c) => c.code === catCode);
    if (!cat) return;
    state.activeCategory = cat;
    renderCategoryPills();
    $("expCategorySelect").value = cat.code;
    await refreshActiveContext();
  }

  async function selectMenu(menu) {
    exitLinksMode();
    state.activeMenu = menu;
    renderMenuPills();
    await refreshActiveContext();
  }

  function pickTemplatesForContext() {
    if (!state.activeBrand) return [];
    const brandTpls = state.templates.filter((t) => t.brand_id === state.activeBrand.id);
    const menuTpls = brandTpls.filter((t) => (t.menu_type || "").toLowerCase() === (state.activeMenu || "").toLowerCase());
    const pool = menuTpls.length ? menuTpls : brandTpls;
    const compiled = pool.filter((t) => t.compiled);
    return compiled.length ? compiled : pool;
  }

  function pickTemplateForContext() {
    const list = pickTemplatesForContext();
    return list[0] || null;
  }

  async function refreshActiveContext() {
    if (!state.activeBrand || !state.activeCategory) return;

    // 1. Cargar filas de la categoría activa + complementos enlazados + ortografía en paralelo
    const [rowsRes, globalsRes] = await Promise.all([
      api("list_sheet_rows", state.activeBrand.code, state.activeCategory.code, state.activeMenu, null, null),
      api("list_global_complements", state.activeBrand.code, state.activeCategory.code, state.activeMenu),
    ]);

    state.previewRows = rowsRes.ok ? (rowsRes.rows || []) : [];

    if (globalsRes.ok && Array.isArray(globalsRes.groups)) {
      state.globals = globalsRes.groups;
      state.excludedGlobalIds = new Set(globalsRes.excluded_product_ids || []);
    } else {
      state.globals = [];
      state.excludedGlobalIds = new Set();
    }
    renderGlobalsToggle();

    // Ortografía offline si el método está cableado en el puente
    if (state.previewRows.length) {
      const spellRes = await api("check_dish_spelling", state.previewRows.map((r) => ({
        product_id: r.product_id,
        display_name: r.display_name,
      })));
      state.spellFlags = spellRes.ok && spellRes.by_product_id ? spellRes.by_product_id : {};
    } else {
      state.spellFlags = {};
    }

    // 2. Plantilla compilada y páginas
    state.activeTemplate = pickTemplateForContext();
    await loadTemplatePages();

    // 3. Render vista activa
    if (state.view === "preview") {
      renderPreviewTable();
      await renderLiveProof();
    } else {
      await loadMultiCategorySheet();
    }
  }

  // ---------- Globals (Complementos enlazados) ----------
  function renderGlobalsToggle() {
    const btn = $("btnToggleGlobals");
    const count = state.globals.length;
    if (count > 0) {
      btn.hidden = false;
      $("globalsCount").textContent = String(count);
      renderGlobalsDrawer();
    } else {
      btn.hidden = true;
      $("globalsDrawer").hidden = true;
    }
  }

  function renderGlobalsDrawer() {
    const list = $("globalsList");
    list.innerHTML = "";
    for (const g of state.globals) {
      const item = document.createElement("div");
      item.className = "global-item";
      const pagesTxt = (g.pages || []).join(", ") || `${g.page_count || 0} páginas`;
      item.innerHTML = `
        <div class="global-item-info">
          <div class="global-item-name">${escapeHtml(g.display_name)}</div>
          <div class="global-item-meta">Enlazado en: ${escapeHtml(pagesTxt)}</div>
          ${g.warning ? `<div class="global-item-warn">⚠ ${escapeHtml(g.warning)}</div>` : ""}
        </div>
        <div class="price-input-wrap">
          <input type="text" class="price-input" value="${escapeHtml(formatMoney(g.active_price))}"
            ${g.editable === false ? "disabled title='Archivo enlazado externo faltante en esta PC'" : ""} />
        </div>
      `;
      const input = item.querySelector("input");
      if (g.editable !== false) {
        input.addEventListener("keydown", (e) => {
          if (e.key === "Enter") { input.blur(); }
        });
        input.addEventListener("blur", async () => {
          const val = parseNumeric(input.value);
          if (val === null || val === parseNumeric(g.active_price)) {
            input.value = formatMoney(g.active_price);
            return;
          }
          const res = await api(
            "update_global_complement_price",
            g.group_key,
            state.activeBrand.code,
            state.activeCategory.code,
            String(val),
            state.activeMenu,
            state.roundingRule
          );
          if (res.ok) {
            toast(`Actualizado en ${res.updated_count} páginas enlazadas`);
            await refreshActiveContext();
          } else {
            toast(res.error || "No se pudo actualizar el complemento enlazado", true);
            input.value = formatMoney(g.active_price);
          }
        });
      }
      list.appendChild(item);
    }
  }

  // ---------- Template Pages & Live Proof ----------
  async function loadTemplatePages() {
    state.pages = [];
    state.activePage = null;

    const tpls = pickTemplatesForContext().filter((t) => t.compiled);
    if (!tpls.length) {
      renderPagePaginator();
      return;
    }

    const pageResults = await Promise.all(tpls.map((t) => api("get_template_pages", t.id)));
    const combined = [];
    pageResults.forEach((res, idx) => {
      if (res.ok && Array.isArray(res.pages)) {
        const tpl = tpls[idx];
        for (const p of res.pages) {
          const numMatch = String(p.name || p.index).match(/\d+/);
          combined.push({
            ...p,
            template_id: tpl.id,
            page_num: numMatch ? Number(numMatch[0]) : combined.length + 1,
          });
        }
      }
    });
    combined.sort((a, b) => a.page_num - b.page_num);

    state.pages = combined;
    state.activePage = combined[0] || null;
    if (state.activePage) {
      state.activeTemplate = tpls.find((t) => t.id === state.activePage.template_id) || tpls[0];
      if (state.activePage.width && state.activePage.height && state.activePage.dpi) {
        const wCm = ((state.activePage.width / state.activePage.dpi) * 2.54).toFixed(1);
        const hCm = ((state.activePage.height / state.activePage.dpi) * 2.54).toFixed(1);
        $("pageSpecsLabel").textContent = `${wCm} × ${hCm} cm · ${Math.round(state.activePage.dpi)} DPI · CMYK`;
      }
      $("expPageFrom").max = String(state.pages.length || 1);
      $("expPageTo").max = String(state.pages.length || 1);
      $("expPageTo").value = String(state.pages.length || 1);
      $("expPageRangeHint").textContent = `Total: ${state.pages.length} página(s)`;
    }
    renderPagePaginator();
  }

  function renderPagePaginator() {
    const bar = $("pagePaginator");
    bar.innerHTML = "";
    const lbl = document.createElement("span");
    lbl.className = "pages-label";
    lbl.textContent = "Pág.";
    bar.appendChild(lbl);

    const total = state.pages.length;
    if (!total) {
      const empty = document.createElement("span");
      empty.className = "pages-label";
      empty.textContent = "—";
      bar.appendChild(empty);
      return;
    }

    const activeIdx = Math.max(0, state.pages.findIndex((p) => state.activePage && p.slug === state.activePage.slug && p.template_id === state.activePage.template_id));

    const goToPage = async (p) => {
      exitLinksMode();
      state.activePage = p;
      if (p.template_id) {
        state.activeTemplate = state.templates.find((t) => t.id === p.template_id) || state.activeTemplate;
      }
      renderPagePaginator();
      renderPreviewTable();
      await renderLiveProof();
    };

    const makePageBtn = (p) => {
      const btn = document.createElement("button");
      btn.type = "button";
      const isAct = state.activePage && state.activePage.slug === p.slug && state.activePage.template_id === p.template_id;
      btn.className = "page-btn" + (isAct ? " is-active" : "");
      const numMatch = String(p.name || p.index).match(/\d+/);
      btn.textContent = numMatch ? numMatch[0].padStart(2, "0") : String(p.index).padStart(2, "0");
      btn.title = p.name || `Página ${p.index}`;
      btn.addEventListener("click", () => goToPage(p));
      return btn;
    };

    const makeEllipsisBtn = () => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "page-ellipsis";
      btn.textContent = "…";
      btn.title = "Ver todas las páginas";
      btn.addEventListener("click", (ev) => {
        ev.stopPropagation();
        closeJumpPop();
        const pop = document.createElement("div");
        pop.className = "page-jump-pop";
        for (const p of state.pages) {
          const b = makePageBtn(p);
          b.addEventListener("click", () => closeJumpPop());
          pop.appendChild(b);
        }
        document.body.appendChild(pop);
        const r = btn.getBoundingClientRect();
        const w = pop.offsetWidth || 190;
        const h = pop.offsetHeight || 160;
        const left = Math.max(8, Math.min(window.innerWidth - w - 8, r.left - 60));
        const top = Math.max(8, Math.min(window.innerHeight - h - 8, r.top - h - 8));
        pop.style.left = `${left}px`;
        pop.style.top = `${top}px`;
        const closePop = (e) => {
          if (!pop.contains(e.target)) closeJumpPop();
        };
        activeJumpPop = pop;
        activeJumpPopClose = closePop;
        setTimeout(() => document.addEventListener("click", closePop), 0);
      });
      return btn;
    };

    // Estilo Google: máximo 5 páginas visibles + "…" + última página
    if (total <= 6) {
      for (const p of state.pages) bar.appendChild(makePageBtn(p));
      return;
    }

    if (activeIdx < 4) {
      for (let i = 0; i < 5; i++) bar.appendChild(makePageBtn(state.pages[i]));
      bar.appendChild(makeEllipsisBtn());
      bar.appendChild(makePageBtn(state.pages[total - 1]));
    } else if (activeIdx >= total - 4) {
      bar.appendChild(makePageBtn(state.pages[0]));
      bar.appendChild(makeEllipsisBtn());
      for (let i = total - 5; i < total; i++) bar.appendChild(makePageBtn(state.pages[i]));
    } else {
      bar.appendChild(makePageBtn(state.pages[0]));
      bar.appendChild(makeEllipsisBtn());
      for (let i = activeIdx - 1; i <= activeIdx + 1; i++) bar.appendChild(makePageBtn(state.pages[i]));
      bar.appendChild(makeEllipsisBtn());
      bar.appendChild(makePageBtn(state.pages[total - 1]));
    }
  }

  // ---------- Gestionar cartas (eliminar carta / marca) ----------
  function disarmButton(btn) {
    if (!btn) return;
    clearTimeout(btn._armTimer);
    if (btn.dataset.armed === "1") {
      btn.dataset.armed = "";
      btn.textContent = btn.dataset.armedLabel || "Eliminar";
      btn.classList.remove("is-armed");
    }
  }

  function armConfirm(btn, label) {
    if (btn.dataset.armed === "1") {
      disarmButton(btn);
      return true;
    }
    btn.dataset.armed = "1";
    btn.dataset.armedLabel = btn.textContent;
    btn.textContent = label;
    btn.classList.add("is-armed");
    clearTimeout(btn._armTimer);
    btn._armTimer = setTimeout(() => disarmButton(btn), 4000);
    return false;
  }

  function renderManageList() {
    const list = $("manageTemplateList");
    if (!list) return;
    const brand = state.activeBrand || state.brands[0] || null;
    const title = $("manageBrandTitle");
    const deleteBrandBtn = $("btnDeleteBrand");
    if (title) title.textContent = brand ? `Cartas de ${brand.name || brand.code}` : "Cartas de la marca";
    if (deleteBrandBtn) {
      deleteBrandBtn.hidden = !brand;
      disarmButton(deleteBrandBtn);
    }
    if (!brand) {
      list.innerHTML = `<p class="muted-note">No hay marcas en el catálogo.</p>`;
      return;
    }
    const templates = state.templates.filter((t) => t.brand_id === brand.id);
    if (!templates.length) {
      list.innerHTML = `
        <div class="manage-empty">
          <p>Aún no hay cartas en esta marca.</p>
          <button type="button" class="secondary-btn" id="btnManageImportNew">Importar carta nueva</button>
        </div>`;
      const newBtn = $("btnManageImportNew");
      if (newBtn) newBtn.addEventListener("click", () => switchImportTab("design"));
      return;
    }
    list.innerHTML = templates.map((t) => {
      const pages = t.compiled ? (t.compiled_pages || 0) : 0;
      const status = t.compiled
        ? `${pages} página(s) · Vista previa lista`
        : "Sin vista previa compilada";
      const menu = String(t.menu_type || "general");
      return `
        <div class="manage-row">
          <div class="manage-row-info">
            <strong>${escapeHtml(t.name)}</strong>
            <span class="manage-row-meta">${escapeHtml(menu)} · ${escapeHtml(status)}</span>
          </div>
          <button type="button" class="secondary-btn manage-del"
            data-template-id="${Number(t.id)}">Eliminar</button>
        </div>`;
    }).join("");
    list.querySelectorAll(".manage-del").forEach((btn) => {
      btn.addEventListener("click", async () => {
        if (!armConfirm(btn, "¿Confirmar?")) return;
        const templateId = Number(btn.dataset.templateId);
        const res = await api("delete_template", templateId, true);
        if (!res.ok) {
          toast(res.error || "No se pudo eliminar la carta", true);
          return;
        }
        toast(`Carta eliminada${res.template_name ? `: ${res.template_name}` : ""}`);
        await loadBootstrap();
        if (state.importTab === "manage") renderManageList();
      });
    });
  }

  async function deleteActiveBrand() {
    const brand = state.activeBrand || state.brands[0] || null;
    if (!brand) return;
    const btn = $("btnDeleteBrand");
    if (btn && !armConfirm(btn, "¿Eliminar marca?")) return;
    const res = await api("delete_brand", brand.code);
    if (!res.ok) {
      toast(res.error || "No se pudo eliminar la marca", true);
      disarmButton(btn);
      return;
    }
    toast(`Marca eliminada: ${res.deleted_brand_code || brand.code}`);
    await loadBootstrap();
    if (state.importTab === "manage") renderManageList();
  }

  async function renderLiveProof() {
    const seq = ++proofSeq;
    const img = $("previewImage");
    const loader = $("previewLoader");
    const empty = $("previewEmpty");

    if (!state.activeTemplate || !state.activePage || !state.activeCategory) {
      if (seq !== proofSeq) return;
      img.hidden = true;
      const msg = empty.querySelector("p");
      if (msg) msg.textContent = "Sin paquete compilado para esta plantilla.";
      empty.hidden = false;
      loader.hidden = true;
      return;
    }

    // Mantiene visible la imagen anterior; el loader solo aparece si tarda >120 ms.
    empty.hidden = true;
    loader.hidden = true;
    const loaderTimer = setTimeout(() => {
      if (seq === proofSeq) loader.hidden = false;
    }, 120);

    const res = await api(
      "render_preview",
      state.activeTemplate.id,
      state.activeCategory.code,
      state.activePage.slug,
      false,
      state.activeIcc
    );
    clearTimeout(loaderTimer);
    if (seq !== proofSeq) return;

    loader.hidden = true;

    if (res.ok && res.image_data_uri) {
      img.src = res.image_data_uri;
      img.hidden = false;
    } else if (res.ok && res.data_uri) {
      img.src = res.data_uri;
      img.hidden = false;
    } else {
      img.hidden = true;
      const msg = empty.querySelector("p");
      if (msg) msg.textContent = "Sin paquete compilado para esta plantilla.";
      empty.hidden = false;
      if (res.error) toast(res.error, true);
    }

    if (state.guidesEnabled) {
      await loadAndRenderGuides();
    }
    await loadAndRenderLinks();
  }

  async function loadAndRenderLinks() {
    const seq = ++linksSeq;
    const overlay = $("linksOverlay");
    if (!overlay || !state.activeTemplate || !state.activePage) {
      if (seq === linksSeq && overlay) overlay.innerHTML = "";
      return;
    }
    const res = await api("get_page_link_groups", state.activeTemplate.id, state.activePage.slug);
    if (seq !== linksSeq) return;
    if (!res.ok) {
      state.linkGroups = [];
      overlay.innerHTML = "";
      return;
    }
    state.linkGroups = res.groups || [];
    if (!state.selectedGroupId && state.linkGroups.length) {
      state.selectedGroupId = state.linkGroups[0].group_id;
    }
    renderLinksOverlay();
  }

  const LOCK_SHACKLE_CLOSED = "M5.5 7V5.2C5.5 3.8 6.6 2.7 8 2.7C9.4 2.7 10.5 3.8 10.5 5.2V7";
  const LOCK_SHACKLE_OPEN = "M5.5 7V5.2C5.5 3.8 6.6 2.7 8 2.7C9.1 2.7 10 3.3 10.3 4.2";

  function setLinksMode(unlocked) {
    state.linksUnlocked = !!unlocked;
    const btn = $("btnLinksUnlock");
    if (btn) {
      btn.classList.toggle("is-active", state.linksUnlocked);
      btn.setAttribute("aria-pressed", state.linksUnlocked ? "true" : "false");
    }
    if ($("linksLockShackle")) {
      $("linksLockShackle").setAttribute("d", state.linksUnlocked ? LOCK_SHACKLE_OPEN : LOCK_SHACKLE_CLOSED);
    }
    if ($("linksLockLabel")) {
      $("linksLockLabel").textContent = state.linksUnlocked ? "Mover" : "Ligas";
    }
    if ($("linksHud")) {
      $("linksHud").hidden = !state.linksUnlocked;
    }
    document.body.classList.toggle("links-active", state.linksUnlocked);
    renderLinksOverlay();
  }

  function exitLinksMode() {
    if (state.linksUnlocked) setLinksMode(false);
  }

  function activeLinkGroup() {
    return state.linkGroups.find((g) => g.group_id === state.selectedGroupId) || state.linkGroups[0] || null;
  }

  function hasLinkModifications(group) {
    if (!group) return false;
    return Math.abs(Number(group.dx || 0)) > 0.5
      || Math.abs(Number(group.dy || 0)) > 0.5
      || Math.abs(Number(group.spacing_delta_px || 0)) > 0.5;
  }

  function renderLinksOverlay() {
    const overlay = $("linksOverlay");
    if (!overlay) return;
    overlay.innerHTML = "";
    overlay.classList.toggle("is-unlocked", state.linksUnlocked);

    const activeGroup = activeLinkGroup();
    if ($("linksSpacingVal")) {
      const sp = Math.round(Number((activeGroup && activeGroup.spacing_delta_px) || 0));
      $("linksSpacingVal").textContent = `${sp >= 0 ? "+" : ""}${sp} px`;
    }
    if ($("btnLinksReset")) {
      $("btnLinksReset").disabled = !hasLinkModifications(activeGroup);
    }

    for (const group of state.linkGroups) {
      const pairs = group.pairs || [];
      pairs.forEach((pair, pIdx) => {
        const dBox = pair.dish_box || {};
        const pBox = pair.price_box || {};
        const minX = Math.min(dBox.x ?? 0.1, pBox.x ?? 0.6);
        const maxX = Math.max((dBox.x ?? 0.1) + (dBox.w ?? 0.4), (pBox.x ?? 0.6) + (pBox.w ?? 0.15));
        const topY = Math.min(dBox.y ?? (pair.baseline_y - 0.015), pBox.y ?? (pair.baseline_y - 0.015));
        const height = Math.max(dBox.h ?? 0.022, pBox.h ?? 0.022, 0.018);
        const isSel = state.selectedProductId !== null && pair.product_id === state.selectedProductId;

        const hit = document.createElement("div");
        hit.className = "link-row-hit" + (isSel ? " is-selected" : "");
        hit.style.left = `${Math.max(0, minX * 100)}%`;
        hit.style.top = `${Math.max(0, topY * 100)}%`;
        hit.style.width = `${Math.min(100, Math.max(8, (maxX - minX) * 100))}%`;
        hit.style.height = `${Math.min(100, height * 100)}%`;
        hit.title = state.linksUnlocked
          ? `${pair.display_name || "Platillo"} — Arrastra para mover producto y precio juntos`
          : `${pair.display_name || "Platillo"} — Clic para enfocar`;

        hit.addEventListener("mousedown", (ev) => {
          if (state.spaceHeld) return;
          ev.stopPropagation();
          selectProductRow(pair.product_id, group.group_id);
          if (!state.linksUnlocked) return;
          startLinkDrag(ev, group);
        });
        overlay.appendChild(hit);

        if (isSel && typeof pair.baseline_y === "number") {
          const line = document.createElement("div");
          line.className = "link-baseline-guide";
          line.style.top = `${pair.baseline_y * 100}%`;
          overlay.appendChild(line);
        }

        // Manejador discreto al borde derecho entre renglón 1 y 2 (nunca tapa texto)
        if (state.linksUnlocked && pIdx === 0 && pairs.length >= 2) {
          const y1 = pair.baseline_y ?? (topY + height);
          const y2 = pairs[1].baseline_y ?? (y1 + 0.03);
          const handle = document.createElement("div");
          handle.className = "link-spacing-handle";
          handle.style.top = `${((y1 + y2) / 2) * 100}%`;
          handle.textContent = "↕";
          handle.title = "Mantén presionado y arrastra verticalmente para ajustar el espaciado proporcional";
          handle.addEventListener("mousedown", (ev) => {
            if (state.spaceHeld) return;
            ev.stopPropagation();
            state.selectedGroupId = group.group_id;
            startSpacingDrag(ev, group);
          });
          overlay.appendChild(handle);
        }
      });
    }
  }

  function selectProductRow(productId, groupId = null) {
    state.selectedProductId = productId;
    if (groupId) state.selectedGroupId = groupId;
    document.querySelectorAll("#previewTableBody tr[data-pid]").forEach((tr) => {
      tr.classList.toggle("is-row-selected", Number(tr.dataset.pid) === Number(productId));
    });
    renderLinksOverlay();
  }

  function startLinkDrag(ev, group) {
    const paper = $("specimenPaper");
    const rect = paper.getBoundingClientRect();
    const startX = ev.clientX;
    const startY = ev.clientY;
    const pageW = group.page_width || (state.activePage && state.activePage.width) || 2953;
    const pageH = group.page_height || (state.activePage && state.activePage.height) || 4134;
    setProofInteracting(true);

    const onCancel = () => {
      setProofInteracting(false);
    };
    const onUp = async (upEv) => {
      setProofInteracting(false);
      const dxScreen = upEv.clientX - startX;
      const dyScreen = upEv.clientY - startY;
      if (Math.abs(dxScreen) < 3 && Math.abs(dyScreen) < 3) return;
      const dxPx = Math.round((dxScreen / Math.max(1, rect.width)) * pageW);
      const dyPx = Math.round((dyScreen / Math.max(1, rect.height)) * pageH);
      const res = await api(
        "move_link_group",
        state.activeTemplate.id,
        state.activePage.slug,
        group.group_id,
        dxPx,
        dyPx,
        true
      );
      if (res.ok) {
        toast(`Liga movida (${dxPx >= 0 ? "+" : ""}${dxPx} px X, ${dyPx >= 0 ? "+" : ""}${dyPx} px Y)`, false, "links_move");
        await renderLiveProof();
      } else {
        toast(res.error || "No se pudo mover la liga", true, "links_move");
      }
    };
    attachDragTerminators(onUp, onCancel);
  }

  function startSpacingDrag(ev, group) {
    const paper = $("specimenPaper");
    const rect = paper.getBoundingClientRect();
    const startY = ev.clientY;
    const pageH = group.page_height || (state.activePage && state.activePage.height) || 4134;
    setProofInteracting(true);

    const onCancel = () => {
      setProofInteracting(false);
    };
    const onUp = async (upEv) => {
      setProofInteracting(false);
      const dyScreen = upEv.clientY - startY;
      if (Math.abs(dyScreen) < 3) return;
      const deltaPx = Math.round((dyScreen / Math.max(1, rect.height)) * pageH);
      await nudgeGroupSpacing(group.group_id, deltaPx);
    };
    attachDragTerminators(onUp, onCancel);
  }

  async function nudgeGroupSpacing(groupId, deltaPx) {
    if (!state.activeTemplate || !state.activePage || !groupId || !deltaPx) return;
    const res = await api(
      "adjust_link_group_spacing",
      state.activeTemplate.id,
      state.activePage.slug,
      groupId,
      deltaPx
    );
    if (res.ok) {
      toast(`Espaciado ajustado (${deltaPx >= 0 ? "+" : ""}${deltaPx} px)`, false, "links_spacing");
      await renderLiveProof();
    } else {
      toast(res.error || "No se pudo ajustar el espaciado", true, "links_spacing");
    }
  }

  async function loadAndRenderGuides() {
    const seq = ++guidesSeq;
    const overlay = $("guidesOverlay");
    if (!state.guidesEnabled || !state.activeTemplate || !state.activePage) {
      if (seq === guidesSeq) {
        overlay.hidden = true;
        overlay.innerHTML = "";
      }
      return;
    }
    const res = await api("get_guides", state.activeTemplate.id, state.activePage.slug);
    if (seq !== guidesSeq) return;
    if (!res.ok) {
      overlay.hidden = true;
      return;
    }
    overlay.innerHTML = "";
    const verticals = res.vertical_guides || res.columns || [];
    const horizontals = res.horizontal_guides || res.baselines || [];
    for (const v of verticals) {
      const pct = typeof v === "number" ? v * 100 : (v.x_norm ?? v.norm ?? 0) * 100;
      if (pct > 0 && pct < 100) {
        const line = document.createElement("div");
        line.className = "guide-v";
        line.style.left = `${pct}%`;
        overlay.appendChild(line);
      }
    }
    for (const h of horizontals) {
      const pct = typeof h === "number" ? h * 100 : (h.y_norm ?? h.norm ?? 0) * 100;
      if (pct > 0 && pct < 100) {
        const line = document.createElement("div");
        line.className = "guide-h";
        line.style.top = `${pct}%`;
        overlay.appendChild(line);
      }
    }
    overlay.hidden = false;
  }

  // ---------- Preview Left Table (solo categoría activa, sin complementos repetidos) ----------
  function renderPreviewTable() {
    const tbody = $("previewTableBody");
    tbody.innerHTML = "";

    const catName = state.activeCategory ? (state.activeCategory.name || state.activeCategory.code) : "";
    $("previewPriceColHeader").textContent = `Precio ${catName}`;

    // Filtrar filas: excluir complementos enlazados y ordenar en el orden visual exacto de la página (arriba → abajo)
    const nonGlobal = state.previewRows.filter((r) => !state.excludedGlobalIds.has(r.product_id));
    let pageRows = nonGlobal;
    if (state.activePage && state.activePage.name) {
      // Sin fallback: una página vacía debe verse vacía (nunca toda la carta).
      pageRows = nonGlobal.filter((r) => r.page_name && r.page_name.toLowerCase() === state.activePage.name.toLowerCase());
      if (!pageRows.length) {
        $("activePageHeading").textContent = state.activePage.name;
        $("editorStats").innerHTML = `<span>0 platillos</span>`;
        const emptyTr = document.createElement("tr");
        emptyTr.className = "is-empty-row";
        emptyTr.innerHTML = `<td colspan="3" class="empty-row-cell">Sin platillos vinculados en esta página</td>`;
        tbody.appendChild(emptyTr);
        return;
      }
    }
    pageRows = [...pageRows].sort((a, b) => {
      const oa = a.visual_order !== undefined && a.visual_order !== null ? Number(a.visual_order) : 999999;
      const ob = b.visual_order !== undefined && b.visual_order !== null ? Number(b.visual_order) : 999999;
      if (oa !== ob) return oa - ob;
      return (a.row_index ?? 0) - (b.row_index ?? 0);
    });

    // Encabezado limpio (sección principal de la página activa)
    const sections = [...new Set(pageRows.map((r) => r.section).filter(Boolean))];
    $("activePageHeading").textContent = sections[0] || (state.activePage ? state.activePage.name : (state.activeMenu || "Carta"));

    const editedCount = pageRows.filter((r) => parseNumeric(r.active_price) !== parseNumeric(r.base_price)).length;
    const unlinkedCount = pageRows.filter((r) => !r.page_name).length;
    const statsParts = [`<span>${pageRows.length} platillos</span>`];
    if (editedCount) statsParts.push(`<span class="stat-edited">• ${editedCount} editados</span>`);
    if (unlinkedCount) statsParts.push(`<span class="stat-unlinked">• ${unlinkedCount} sin vínculo</span>`);
    $("editorStats").innerHTML = statsParts.join("");

    let lastSection = sections.length > 1 ? null : (sections[0] || null);
    let idx = 0;

    for (const row of pageRows) {
      if (sections.length > 1 && row.section && row.section !== lastSection) {
        lastSection = row.section;
        const secTr = document.createElement("tr");
        secTr.className = "is-section-row";
        secTr.innerHTML = `<td colspan="3">${escapeHtml(row.section)}</td>`;
        tbody.appendChild(secTr);
      }

      idx += 1;
      const isEdited = parseNumeric(row.active_price) !== parseNumeric(row.base_price);
      const spell = state.spellFlags[row.product_id];

      const tr = document.createElement("tr");
      tr.dataset.pid = String(row.product_id);
      if (state.selectedProductId === row.product_id) tr.classList.add("is-row-selected");
      tr.innerHTML = `
        <td class="row-idx">${String(idx).padStart(2, "0")}</td>
        <td>
          <div class="dish-cell">
            <div class="dish-line">
              <span class="dish-name">${highlightTypoWords(row.display_name, spell, row.product_id)}</span>
              ${row.portion ? `<span class="dish-portion">(${escapeHtml(row.portion)})</span>` : ""}
            </div>
          </div>
        </td>
        <td>
          <div class="price-input-wrap">
            ${!row.page_name
              ? `<span class="pill-badge badge-unlinked">Sin vínculo</span>`
              : `<input type="text" class="price-input ${isEdited ? "is-edited" : ""}" value="${escapeHtml(formatMoney(row.active_price))}" data-ppid="${row.product_price_id}" />`
            }
          </div>
        </td>
      `;

      tr.addEventListener("click", (ev) => {
        if (ev.target.closest("[data-spell-pid]")) return;
        selectProductRow(row.product_id);
      });

      const spellMarks = tr.querySelectorAll("[data-spell-pid]");
      if (spellMarks.length && spell) {
        spellMarks.forEach((el) => {
          el.addEventListener("mouseenter", (ev) => showSpellPopover(ev.currentTarget, spell, row.product_id));
          el.addEventListener("click", (ev) => { ev.stopPropagation(); showSpellPopover(ev.currentTarget, spell, row.product_id); });
        });
      }

      const input = tr.querySelector(".price-input");
      if (input) {
        input.addEventListener("focus", () => {
          const raw = parseNumeric(row.active_price);
          if (raw !== null) input.value = String(raw);
          input.select();
        });
        input.addEventListener("keydown", (e) => {
          if (e.key === "Enter") { input.blur(); }
          if (e.key === "Escape") { input.value = formatMoney(row.active_price); input.blur(); }
        });
        input.addEventListener("blur", async () => {
          const rawStr = input.value.trim();
          const currentNum = parseNumeric(row.active_price);
          if (!rawStr || parseNumeric(rawStr) === currentNum) {
            input.value = formatMoney(row.active_price);
            return;
          }
          const res = await api("edit_cell", row.product_price_id, rawStr, state.roundingRule);
          if (res.ok) {
            row.active_price = res.new_price;
            input.value = formatMoney(res.new_price);
            input.classList.add("is-edited", "is-flash");
            setTimeout(() => input.classList.remove("is-flash"), 750);
            updateLastEditBar(row, res.old_price, res.new_price);
            await renderLiveProof();
          } else {
            toast(res.error || "Precio inválido", true);
            input.value = formatMoney(row.active_price);
          }
        });
      }

      tbody.appendChild(tr);
    }
  }

  function updateLastEditBar(row, oldP, newP) {
    const o = parseNumeric(oldP);
    const n = parseNumeric(newP);
    let pctHtml = "";
    if (o && n !== null) {
      const pct = (((n - o) / o) * 100).toFixed(1);
      pctHtml = `<span class="delta-pill">${Number(pct) >= 0 ? "+" : ""}${pct}%</span>`;
    }
    $("lastEditSummary").innerHTML = `<strong>${escapeHtml(row.display_name)}</strong> · Anterior ${formatMoney(oldP)} → ${escapeHtml(state.activeCategory.name || state.activeCategory.code)} ${formatMoney(newP)} ${pctHtml}`;
  }

  // ---------- View 2: Hoja de Cálculo Multi-Categoría ----------
  async function loadMultiCategorySheet() {
    if (!state.activeBrand || !state.categories.length) return;
    const query = $("sheetSearch").value.trim() || null;

    // Cargar todas las categorías de la marca activa en paralelo
    const results = await Promise.all(
      state.categories.map((cat) =>
        api("list_sheet_rows", state.activeBrand.code, cat.code, state.activeMenu, null, query)
      )
    );

    const byProduct = new Map();
    const order = [];

    results.forEach((res, cIdx) => {
      if (!res.ok) return;
      const cat = state.categories[cIdx];
      for (const r of (res.rows || [])) {
        const key = `${r.product_id}::${r.price_label || ""}`;
        if (!byProduct.has(key)) {
          const item = {
            key,
            product_id: r.product_id,
            display_name: r.display_name,
            portion: r.portion,
            section: r.section || "General",
            page_name: r.page_name,
            base_price: r.base_price,
            pricesByCat: {},
          };
          byProduct.set(key, item);
          order.push(item);
        }
        byProduct.get(key).pricesByCat[cat.code] = {
          product_price_id: r.product_price_id,
          active_price: r.active_price,
          base_price: r.base_price,
          page_name: r.page_name,
        };
      }
    });

    state.sheetRows = order;
    renderSheetGrid();
  }

  function rowMatchesSheetFilter(row) {
    const filter = state.sheetFilter || "all";
    if (filter === "all") return true;
    const entries = Object.values(row.pricesByCat || {});
    if (filter === "edited") {
      return entries.some((e) => parseNumeric(e.active_price) !== parseNumeric(e.base_price));
    }
    if (filter === "spell") {
      const spell = state.spellFlags[row.product_id];
      return !!(spell && spell.has_issues && !state.ignoredSpellIds.has(row.product_id));
    }
    if (filter === "unlinked") {
      return entries.some((e) => !e.page_name);
    }
    return true;
  }

  function renderSheetGrid() {
    const wrap = $("sheetGridWrap");
    const scrollTop = wrap ? wrap.scrollTop : 0;
    const scrollLeft = wrap ? wrap.scrollLeft : 0;
    const thead = $("sheetTableHead");
    const tbody = $("sheetTableBody");
    const cats = state.categories;
    const totalCols = 3 + cats.length + 1; // # | A Platillo | B Actual | C..N cats | Variación

    // Header
    const lockSvg = `<svg class="lock-ico" viewBox="0 0 16 16" fill="none"><rect x="3" y="7" width="10" height="7" rx="1.8" stroke="currentColor" stroke-width="1.4"/><path d="M5.5 7V5.2C5.5 3.8 6.6 2.7 8 2.7C9.4 2.7 10.5 3.8 10.5 5.2V7" stroke="currentColor" stroke-width="1.4"/></svg>`;
    let headHtml = `<tr>
      <th class="col-num">#</th>
      <th class="col-dish-sheet">A · Platillo</th>
      <th class="col-locked" title="Precio escaneado del archivo original (solo lectura)">${lockSvg}B · Actual</th>`;
    cats.forEach((c, i) => {
      const letter = colLetter(2 + i);
      const isAct = state.activeCategory && c.code === state.activeCategory.code;
      headHtml += `<th class="col-cat-sheet ${isAct ? "col-active-cat" : ""}">${letter} · ${escapeHtml(c.name || c.code)}</th>`;
    });
    const varLetter = colLetter(2 + cats.length);
    headHtml += `<th class="col-var-sheet">${varLetter} · Variación</th></tr>`;
    thead.innerHTML = headHtml;

    tbody.innerHTML = "";
    let lastSection = null;

    const visibleRows = [];
    state.sheetRows.forEach((row, rIdx) => {
      if (rowMatchesSheetFilter(row)) visibleRows.push({ row, rIdx });
    });

    if (!visibleRows.length) {
      tbody.innerHTML = `<tr class="sheet-section-row"><td colspan="${totalCols}">Sin platillos que coincidan con el filtro</td></tr>`;
      if (wrap) { wrap.scrollTop = scrollTop; wrap.scrollLeft = scrollLeft; }
      return;
    }

    visibleRows.forEach(({ row, rIdx }) => {
      // Fila divisoria combinada de A hasta última columna por cada sección
      if (row.section !== lastSection) {
        lastSection = row.section;
        const secTr = document.createElement("tr");
        secTr.className = "sheet-section-row";
        secTr.innerHTML = `<td colspan="${totalCols}">${escapeHtml(row.section)}</td>`;
        tbody.appendChild(secTr);
      }

      const tr = document.createElement("tr");
      const spell = state.spellFlags[row.product_id];
      const pageShort = row.page_name ? row.page_name.replace(/pag\s*/i, "P.") : "";

      let html = `
        <td class="col-num">${rIdx + 1}</td>
        <td class="col-dish-sheet">
          <div class="dish-flex-row">
            <span class="dish-name">${highlightTypoWords(row.display_name, spell, row.product_id)}</span>
            ${row.portion ? `<span class="dish-portion">(${escapeHtml(row.portion)})</span>` : ""}
            ${pageShort ? `<span class="page-tag-mini">${escapeHtml(pageShort)}</span>` : ""}
          </div>
        </td>
        <td class="cell-locked" title="Escaneado del original · Solo lectura">${escapeHtml(formatMoney(row.base_price))}</td>
      `;

      const primaryCat = state.activeCategory ? state.activeCategory.code : (cats[0] && cats[0].code);
      let varPct = null;

      cats.forEach((c, cIdx) => {
        const entry = row.pricesByCat[c.code];
        const val = entry ? entry.active_price : null;
        const base = entry ? entry.base_price : row.base_price;
        const isEdited = val !== null && base !== null && parseNumeric(val) !== parseNumeric(base);
        const unlinked = entry && !entry.page_name;
        if (c.code === primaryCat && val !== null && base !== null) {
          const b = parseNumeric(base);
          const v = parseNumeric(val);
          if (b && v !== null) varPct = ((v - b) / b) * 100;
        }
        html += `<td class="cell-editable ${isEdited ? "cell-edited" : ""}"
          data-r="${rIdx}" data-c="${cIdx}" data-cat="${escapeHtml(c.code)}"
          data-ppid="${entry ? entry.product_price_id : ""}">
          ${unlinked ? `<span class="pill-badge badge-unlinked">Sin vínculo</span>` : escapeHtml(formatMoney(val))}
        </td>`;
      });

      let varHtml = `<span class="var-pill var-zero">0.0%</span>`;
      if (varPct === null) {
        varHtml = `<span class="var-pill var-zero">—</span>`;
      } else if (varPct > 0.05) {
        varHtml = `<span class="var-pill var-up">+${varPct.toFixed(1)}%</span>`;
      } else if (varPct < -0.05) {
        varHtml = `<span class="var-pill var-down">${varPct.toFixed(1)}%</span>`;
      }
      html += `<td>${varHtml}</td>`;

      tr.innerHTML = html;

      const spellMarks = tr.querySelectorAll("[data-spell-pid]");
      if (spellMarks.length && spell) {
        spellMarks.forEach((el) => {
          el.addEventListener("mouseenter", (ev) => showSpellPopover(ev.currentTarget, spell, row.product_id));
          el.addEventListener("click", (ev) => { ev.stopPropagation(); showSpellPopover(ev.currentTarget, spell, row.product_id); });
        });
      }

      tr.querySelectorAll("td.cell-editable").forEach((td) => {
        td.addEventListener("mousedown", (e) => onSheetCellMouseDown(e, td));
        td.addEventListener("mouseenter", (e) => onSheetCellMouseEnter(e, td));
        td.addEventListener("dblclick", () => startInlineSheetEdit(td));
      });

      tbody.appendChild(tr);
    });

    if (wrap) {
      wrap.scrollTop = scrollTop;
      wrap.scrollLeft = scrollLeft;
    }
  }

  let isSelectingSheet = false;
  document.addEventListener("mouseup", () => { isSelectingSheet = false; });

  function onSheetCellMouseDown(e, td) {
    if (e.button !== 0) return;
    isSelectingSheet = true;
    const r = Number(td.dataset.r);
    const c = Number(td.dataset.c);
    state.selStart = { r, c };
    state.selEnd = { r, c };
    updateSheetSelectionVisuals();
  }

  function onSheetCellMouseEnter(_e, td) {
    if (!isSelectingSheet || !state.selStart) return;
    state.selEnd = { r: Number(td.dataset.r), c: Number(td.dataset.c) };
    updateSheetSelectionVisuals();
  }

  function updateSheetSelectionVisuals() {
    document.querySelectorAll("#sheetTableBody td.cell-selected").forEach((el) => el.classList.remove("cell-selected"));
    state.selectedCells = [];
    if (!state.selStart || !state.selEnd) return;

    const rMin = Math.min(state.selStart.r, state.selEnd.r);
    const rMax = Math.max(state.selStart.r, state.selEnd.r);
    const cMin = Math.min(state.selStart.c, state.selEnd.c);
    const cMax = Math.max(state.selStart.c, state.selEnd.c);

    let sum = 0;
    let count = 0;
    let sumBase = 0;

    document.querySelectorAll("#sheetTableBody td.cell-editable").forEach((td) => {
      const r = Number(td.dataset.r);
      const c = Number(td.dataset.c);
      if (r >= rMin && r <= rMax && c >= cMin && c <= cMax) {
        td.classList.add("cell-selected");
        const ppid = Number(td.dataset.ppid || 0);
        const row = state.sheetRows[r];
        const cat = state.categories[c];
        const entry = row && cat ? row.pricesByCat[cat.code] : null;
        if (ppid) {
          state.selectedCells.push({ r, c, catCode: cat.code, product_price_id: ppid, row, entry });
          const n = parseNumeric(entry && entry.active_price);
          const b = parseNumeric(entry && entry.base_price);
          if (n !== null) { sum += n; count += 1; }
          if (b !== null) { sumBase += b; }
        }
      }
    });

    const refStart = `${colLetter(2 + cMin)}${rMin + 1}`;
    const refEnd = `${colLetter(2 + cMax)}${rMax + 1}`;
    const refText = refStart === refEnd ? refStart : `${refStart}:${refEnd}`;
    $("formulaRefBox").textContent = refText;
    $("selectionSummaryInline").textContent = `${state.selectedCells.length} celda(s)`;

    if (state.selectedCells.length === 1) {
      const val = parseNumeric(state.selectedCells[0].entry && state.selectedCells[0].entry.active_price);
      $("formulaInput").value = val !== null ? String(val) : "";
    }

    const avg = count ? (sum / count).toFixed(1) : "0";
    const varPct = sumBase ? (((sum - sumBase) / sumBase) * 100).toFixed(1) : "0.0";
    $("sheetSelectionStats").innerHTML = `
      <span class="stat-chip">Selección <strong>${refText}</strong></span>
      <span class="stat-chip">Recuento: <strong>${count}</strong></span>
      <span class="stat-chip">Promedio: <strong>$${Number(avg).toLocaleString("es-MX")}</strong></span>
      <span class="stat-chip">Suma: <strong>$${Math.round(sum).toLocaleString("es-MX")}</strong></span>
      <span class="stat-chip">Variación media: <strong>${Number(varPct) >= 0 ? "+" : ""}${varPct}%</strong></span>
    `;
  }

  function startInlineSheetEdit(td, initialChar = null) {
    const ppid = Number(td.dataset.ppid || 0);
    if (!ppid || td.classList.contains("cell-editing")) return;
    const r = Number(td.dataset.r);
    const c = Number(td.dataset.c);
    const cat = td.dataset.cat;
    const entry = state.sheetRows[r].pricesByCat[cat];
    const origVal = parseNumeric(entry && entry.active_price);
    const seedVal = initialChar !== null ? initialChar : (origVal !== null ? String(origVal) : "");

    td.classList.add("cell-editing");
    td.innerHTML = `<input type="text" class="sheet-inline-input" value="${escapeHtml(seedVal)}" />`;
    const input = td.querySelector("input");
    input.focus();
    if (initialChar === null) {
      input.select();
    } else {
      const len = input.value.length;
      input.setSelectionRange(len, len);
    }

    let finished = false;
    const finish = async (commit, moveNextRow = false, moveNextCol = false) => {
      if (finished) return;
      finished = true;
      const val = input.value.trim();
      td.classList.remove("cell-editing");
      if (commit && val && parseNumeric(val) !== origVal) {
        const res = await api("edit_cell", ppid, val, state.roundingRule);
        if (res.ok) {
          entry.active_price = res.new_price;
          toast(`Guardado: ${formatMoney(res.new_price)}`, false, "cell_save");
        } else {
          toast(res.error || "Fórmula o número inválido", true, "cell_save");
        }
      }
      renderSheetGrid();
      if (moveNextRow && r + 1 < state.sheetRows.length) {
        state.selStart = { r: r + 1, c };
        state.selEnd = { r: r + 1, c };
      } else if (moveNextCol && c + 1 < state.categories.length) {
        state.selStart = { r, c: c + 1 };
        state.selEnd = { r, c: c + 1 };
      } else {
        state.selStart = { r, c };
        state.selEnd = { r, c };
      }
      updateSheetSelectionVisuals();
    };

    input.addEventListener("keydown", (e) => {
      if (e.key === "Enter") { e.preventDefault(); finish(true, true, false); }
      else if (e.key === "Tab") { e.preventDefault(); finish(true, false, true); }
      else if (e.key === "Escape") { e.preventDefault(); finish(false); }
    });
    input.addEventListener("blur", () => finish(true));
  }

  function bridgeApi() {
    return (window.pywebview && window.pywebview.api) || null;
  }

  function applyBulkItemsTo(cells, items) {
    if (!Array.isArray(items)) return 0;
    const byId = new Map(cells.map((c) => [Number(c.product_price_id), c]));
    let applied = 0;
    for (const item of items) {
      const cell = byId.get(Number(item.product_price_id));
      if (cell && item.new_price !== undefined && item.new_price !== null) {
        cell.entry.active_price = item.new_price;
        applied += 1;
      }
    }
    return applied;
  }

  async function applyFormulaToSelection(expr) {
    if (!state.selectedCells.length) {
      toast("Selecciona una o más celdas editables primero", true);
      return;
    }
    const cells = state.selectedCells.slice();
    const ids = cells.map((c) => c.product_price_id);
    const bridge = bridgeApi();

    if (bridge && typeof bridge.bulk_edit_cells === "function") {
      const bulkRes = await api("bulk_edit_cells", ids, expr, state.roundingRule);
      if (bulkRes.ok) {
        applyBulkItemsTo(cells, bulkRes.items);
        $("formulaPreviewBadge").hidden = true;
        const applied = bulkRes.applied != null ? bulkRes.applied : ids.length;
        toast(`Aplicado a ${applied} celda(s) en un solo lote`);
        renderSheetGrid();
        updateSheetSelectionVisuals();
        return;
      }
    }

    let okCount = 0;
    let lastError = null;
    for (const cell of cells) {
      const res = await api("edit_cell", cell.product_price_id, expr, state.roundingRule);
      if (res.ok) {
        cell.entry.active_price = res.new_price;
        okCount += 1;
      } else {
        lastError = res.error || lastError;
      }
    }
    if (okCount) {
      $("formulaPreviewBadge").hidden = true;
      toast(`Aplicado a ${okCount} celda(s)`);
      renderSheetGrid();
      updateSheetSelectionVisuals();
    } else {
      toast(lastError || "No se pudo aplicar la fórmula", true);
    }
  }

  function selectActiveColumn() {
    if (!state.sheetRows.length) return;
    const c = state.selStart ? state.selStart.c : 0;
    state.selStart = { r: 0, c };
    state.selEnd = { r: state.sheetRows.length - 1, c };
    updateSheetSelectionVisuals();
  }

  function resetSelectedCells() {
    if (!state.selectedCells.length) return;
    const cells = state.selectedCells.slice();
    const jobs = [];
    for (const cell of cells) {
      const base = parseNumeric(cell.entry && cell.entry.base_price);
      if (base === null) continue;
      jobs.push(api("edit_cell", cell.product_price_id, String(base), "none").then((res) => {
        if (res.ok) {
          cell.entry.active_price = res.new_price;
          return 1;
        }
        return 0;
      }));
    }
    if (!jobs.length) {
      toast("La celda no tiene precio base para restaurar", true);
      return;
    }
    Promise.all(jobs).then((results) => {
      const changed = results.reduce((acc, n) => acc + n, 0);
      renderSheetGrid();
      updateSheetSelectionVisuals();
      if (changed) toast(`Restauradas ${changed} celda(s) a su precio base`, false, "cell_reset");
    });
  }

  function selectionRectangle() {
    if (!state.selStart) return null;
    const end = state.selEnd || state.selStart;
    return {
      rMin: Math.min(state.selStart.r, end.r),
      rMax: Math.max(state.selStart.r, end.r),
      cMin: Math.min(state.selStart.c, end.c),
      cMax: Math.max(state.selStart.c, end.c),
    };
  }

  function selectionToTsv() {
    const rect = selectionRectangle();
    if (!rect || !state.selectedCells.length) return "";
    const map = new Map(state.selectedCells.map((c) => [`${c.r}:${c.c}`, c]));
    const lines = [];
    for (let r = rect.rMin; r <= rect.rMax; r++) {
      const cells = [];
      for (let c = rect.cMin; c <= rect.cMax; c++) {
        const cell = map.get(`${r}:${c}`);
        const num = cell ? parseNumeric(cell.entry && cell.entry.active_price) : null;
        cells.push(num === null ? "" : String(num));
      }
      lines.push(cells.join("\t"));
    }
    return lines.join("\n");
  }

  function fillDownSelection() {
    const rect = selectionRectangle();
    if (!rect) return;
    const c = state.selStart.c;
    const cat = state.categories[c];
    if (!cat) return;
    const targetCells = [];
    for (let r = rect.rMin; r <= rect.rMax; r++) {
      const row = state.sheetRows[r];
      const entry = row && row.pricesByCat[cat.code];
      if (!entry || !entry.product_price_id) continue;
      targetCells.push({ r, c, catCode: cat.code, product_price_id: Number(entry.product_price_id), row, entry });
    }
    if (!targetCells.length) return;

    const sourceEntry = targetCells[0].entry;
    const sourceNum = parseNumeric(sourceEntry && (sourceEntry.active_price ?? sourceEntry.base_price));
    if (sourceNum === null) {
      toast("La celda superior no tiene precio para rellenar", true);
      return;
    }
    const sourceExpr = String(sourceNum);
    const ids = targetCells.map((cell) => cell.product_price_id);
    const bridge = bridgeApi();

    const finish = (applied) => {
      toast(`Rellenado hacia abajo en ${applied} celda(s)`, false, "fill_down");
      renderSheetGrid();
      updateSheetSelectionVisuals();
    };

    (async () => {
      if (bridge && typeof bridge.fill_down_cells === "function") {
        const res = await api("fill_down_cells", sourceExpr, ids, state.roundingRule);
        if (res.ok) { applyBulkItemsTo(targetCells, res.items); finish(res.applied != null ? res.applied : ids.length); return; }
      }
      if (bridge && typeof bridge.bulk_edit_cells === "function") {
        const res = await api("bulk_edit_cells", ids, sourceExpr, state.roundingRule);
        if (res.ok) { applyBulkItemsTo(targetCells, res.items); finish(res.applied != null ? res.applied : ids.length); return; }
      }
      let okCount = 0;
      for (const cell of targetCells) {
        const res = await api("edit_cell", cell.product_price_id, sourceExpr, state.roundingRule);
        if (res.ok) { cell.entry.active_price = res.new_price; okCount += 1; }
      }
      if (okCount) finish(okCount);
      else toast("No se pudo rellenar hacia abajo", true);
    })();
  }

  async function runUndo() {
    const res = await api("undo_last_batch");
    if (res.ok && res.rolled_back) {
      toast(`Lote #${res.rolled_back} revertido`);
      await refreshActiveContext();
    } else {
      toast(res.message || res.error || "Sin cambios para revertir");
    }
  }

  async function runRedo() {
    const res = await api("redo_last_batch");
    if (res.ok && res.redone) {
      toast(`Lote #${res.redone} rehecho`);
      await refreshActiveContext();
    } else {
      toast(res.message || res.error || "Sin cambios para rehacer");
    }
  }

  // ---------- Spellcheck Popover (clic en sugerencia corrige el nombre en BD; prioriza palabras reales de la carta) ----------
  function catalogWordSet() {
    const counts = new Map();
    const pool = [...(state.previewRows || []), ...(state.sheetRows || [])];
    for (const r of pool) {
      const words = String(r.display_name || "").match(/[A-Za-zÁÉÍÓÚÜÑáéíóúüñ]{3,}/g) || [];
      for (const w of words) {
        const norm = w.normalize("NFD").replace(/[\u0300-\u036f]/g, "").toLowerCase();
        counts.set(norm, (counts.get(norm) || 0) + 1);
      }
    }
    return counts;
  }

  function showSpellPopover(anchorEl, spell, productId) {
    const pop = $("spellPopover");
    const rect = anchorEl.getBoundingClientRect();
    const flags = spell.flags || [];
    const catWords = catalogWordSet();

    pop.innerHTML = flags.map((f, fIdx) => {
      // Filtrar/priorizar sugerencias que realmente existen en platillos de la carta
      const allSugs = f.suggestions || [];
      const inMenuSugs = allSugs.filter((s) => {
        const n = s.normalize("NFD").replace(/[\u0300-\u036f]/g, "").toLowerCase();
        return (catWords.get(n) || 0) >= 1;
      });
      const shownSugs = inMenuSugs;
      return `
        <div class="spell-popover-title">${f.severity === "accent" ? "Acento faltante" : "Falta de ortografía"}: "${escapeHtml(f.word)}"</div>
        <div class="muted-note" style="margin-bottom:6px">${shownSugs.length ? "Coincidencia encontrada en esta carta (clic para corregir):" : "Revisa o ignora antes de exportar."}</div>
        <div class="spell-sug-list">
          ${shownSugs.map((s) => `<button type="button" class="spell-sug-chip" data-apply-sug="${escapeHtml(s)}" data-flag-idx="${fIdx}">${escapeHtml(s)}</button>`).join("")}
        </div>
      `;
    }).join("<hr class='modal-divider'/>") + `
      <div style="margin-top:8px;display:flex;justify-content:flex-end">
        <button type="button" class="ghost-btn" id="btnIgnoreSpell">Ignorar aviso</button>
      </div>
    `;

    pop.querySelectorAll("[data-apply-sug]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const replacement = btn.dataset.applySug;
        const flag = flags[Number(btn.dataset.flagIdx)];
        if (!flag) return;
        const origRow = (state.sheetRows || []).find((r) => r.product_id === productId)
          || (state.previewRows || []).find((r) => r.product_id === productId);
        if (!origRow) return;
        const oldName = String(origRow.display_name || "");
        const newName = oldName.slice(0, flag.start) + replacement + oldName.slice(flag.end);
        const res = await api("rename_product", productId, newName);
        if (res.ok) {
          origRow.display_name = newName;
          const other = (state.previewRows || []).find((r) => r.product_id === productId);
          if (other) other.display_name = newName;
          const otherS = (state.sheetRows || []).find((r) => r.product_id === productId);
          if (otherS) otherS.display_name = newName;
          delete state.spellFlags[productId];
          pop.hidden = true;
          toast(`Corregido: ${newName}`, false, "spell_fix");
          if (state.view === "sheet") renderSheetGrid();
          else renderPreviewTable();
        } else {
          toast(res.error || "No se pudo guardar el cambio de nombre", true, "spell_fix");
        }
      });
    });

    pop.querySelector("#btnIgnoreSpell").addEventListener("click", () => {
      state.ignoredSpellIds.add(productId);
      pop.hidden = true;
      if (state.view === "sheet") renderSheetGrid();
      else renderPreviewTable();
    });

    pop.hidden = false;
    const w = pop.offsetWidth;
    const h = pop.offsetHeight;
    const left = Math.max(8, Math.min(window.innerWidth - w - 8, rect.left));
    let top = rect.bottom + 6;
    if (top + h > window.innerHeight - 8) top = Math.max(8, rect.top - h - 6);
    pop.style.left = `${left}px`;
    pop.style.top = `${top}px`;
  }

  function unresolvedSpellingCount() {
    let n = 0;
    for (const [pid, res] of Object.entries(state.spellFlags || {})) {
      if (res && res.has_issues && !state.ignoredSpellIds.has(Number(pid))) n += 1;
    }
    return n;
  }

  function updateExportSpellingGate() {
    const pending = unresolvedSpellingCount();
    const box = $("exportSpellWarning");
    const btn = $("btnRunExport");
    const chk = $("expConfirmSpelling");
    if (!box || !btn) return;
    if (pending > 0) {
      box.hidden = false;
      const text = $("exportSpellWarningText");
      if (text) text.textContent = `Hay ${pending} palabra(s) con avisos de ortografía sin revisar.`;
      if (chk) chk.checked = false;
      btn.disabled = true;
    } else {
      box.hidden = true;
      if (chk) chk.checked = false;
      btn.disabled = false;
    }
  }

  function refreshExportGateAfterRun() {
    const btn = $("btnRunExport");
    const chk = $("expConfirmSpelling");
    if (!btn) return;
    btn.disabled = unresolvedSpellingCount() > 0 && !(chk && chk.checked);
  }

  document.addEventListener("click", (e) => {
    const pop = $("spellPopover");
    if (!pop.hidden && !pop.contains(e.target) && !e.target.closest("[data-spell-pid]")) {
      pop.hidden = true;
    }
  });

  // ---------- Zoom & Pan estilo Photoshop (hacia el cursor + scroll cámara) ----------
  let proofInteractTimer = null;
  let proofInteractHeld = false;

  function setProofInteracting(held) {
    proofInteractHeld = Boolean(held);
    const pane = document.querySelector(".proofing-pane");
    if (!pane) return;
    if (proofInteractHeld) {
      if (proofInteractTimer) {
        clearTimeout(proofInteractTimer);
        proofInteractTimer = null;
      }
      pane.classList.add("is-interacting");
    } else if (!proofInteractTimer) {
      pane.classList.remove("is-interacting");
    }
  }

  function pulseProofInteracting(holdMs = 650) {
    const pane = document.querySelector(".proofing-pane");
    if (!pane) return;
    pane.classList.add("is-interacting");
    if (proofInteractTimer) clearTimeout(proofInteractTimer);
    proofInteractTimer = setTimeout(() => {
      proofInteractTimer = null;
      if (!proofInteractHeld) pane.classList.remove("is-interacting");
    }, holdMs);
  }

  function clampPan() {
    const stage = $("proofingStage");
    if (!stage) return;
    const maxPanX = Math.max(120, stage.clientWidth * 0.65 * state.zoom);
    const maxPanY = Math.max(180, stage.clientHeight * 0.75 * state.zoom);
    state.panX = Math.max(-maxPanX, Math.min(maxPanX, state.panX));
    state.panY = Math.max(-maxPanY, Math.min(maxPanY, state.panY));
  }

  function applyZoomTransform() {
    const frame = $("specimenFrame");
    if (!frame) return;
    clampPan();
    frame.style.transform = `translate(${state.panX}px, ${state.panY}px) scale(${state.zoom})`;
    $("btnZoomReset").textContent = `${Math.round(state.zoom * 100)}%`;
  }

  function setZoom(next, focalClientX = null, focalClientY = null) {
    const prev = state.zoom;
    const clamped = Math.max(0.5, Math.min(3.5, Math.round(next * 100) / 100));
    if (clamped === prev) return;
    if (focalClientX !== null && focalClientY !== null) {
      const stage = $("proofingStage");
      const rect = stage.getBoundingClientRect();
      const cx = focalClientX - (rect.left + rect.width / 2);
      const cy = focalClientY - (rect.top + rect.height / 2);
      const ratio = clamped / prev;
      state.panX = cx - (cx - state.panX) * ratio;
      state.panY = cy - (cy - state.panY) * ratio;
    } else if (clamped === 1.0) {
      state.panX = 0;
      state.panY = 0;
    }
    state.zoom = clamped;
    applyZoomTransform();
  }

  // ---------- Modals ----------
  function openModal(id) { $(id).hidden = false; }
  function closeModal(id) { $(id).hidden = true; }

  async function runExport() {
    const wantJpg = $("expFmtJpg").checked;
    const wantPdf = $("expFmtPdf").checked;
    const wantTif = $("expFmtTif").checked;
    if (!wantJpg && !wantPdf && !wantTif) {
      toast("Selecciona al menos un formato (JPG, PDF o TIF)", true);
      return;
    }
    if (unresolvedSpellingCount() > 0 && !$("expConfirmSpelling").checked) {
      toast("Confirma la exportación con avisos de ortografía o corrige las palabras marcadas.", true);
      return;
    }

    const scope = document.querySelector('input[name="exportScope"]:checked').value;
    const catCode = $("expCategorySelect").value || (state.activeCategory && state.activeCategory.code);
    const icc = $("expIccSelect").value || state.activeIcc;

    let templateIds = [];
    let pageSlugs = null;
    const brandTpls = state.templates.filter((t) => t.brand_id === state.activeBrand.id);

    if (scope === "all_menus") {
      templateIds = brandTpls.map((t) => t.id);
    } else if (scope === "current_menu") {
      const mTpls = brandTpls.filter((t) => (t.menu_type || "").toLowerCase() === (state.activeMenu || "").toLowerCase());
      templateIds = (mTpls.length ? mTpls : brandTpls).map((t) => t.id);
    } else if (scope === "page_range" && state.pages.length) {
      const from = Math.max(1, Number($("expPageFrom").value || 1));
      const to = Math.max(from, Number($("expPageTo").value || from));
      const slice = state.pages.slice(from - 1, to);
      templateIds = [...new Set(slice.map((p) => p.template_id).filter(Boolean))];
      if (!templateIds.length && state.activeTemplate) templateIds = [state.activeTemplate.id];
      pageSlugs = slice.map((p) => p.slug);
    }

    // Preguntar al usuario en qué carpeta desea guardar la exportación
    let chosenOutputDir = null;
    const picked = await api("pick_folder");
    if (picked && picked.ok && picked.path) {
      chosenOutputDir = picked.path;
    } else {
      const errMsg = String((picked && picked.error) || "").toLowerCase();
      // Si el usuario canceló explícitamente el diálogo nativo, abortar sin error
      if (errMsg.includes("cancel")) {
        toast("Exportación cancelada");
        return;
      }
      // En modo sin ventana nativa (ej. navegador/auditoría headless), usar exports/ por defecto
    }

    $("btnRunExport").disabled = true;
    $("exportProgressBox").hidden = false;
    $("exportResultBox").hidden = true;
    $("exportProgressFill").style.width = "45%";
    $("exportProgressText").textContent = "Exportando archivos con paridad visual verificada…";

    const res = await api(
      "export_formats",
      templateIds,
      catCode,
      {
        jpg: wantJpg,
        pdf_cmyk: wantPdf,
        tif_editable: wantTif,
        page_slugs: pageSlugs,
        output_dir: chosenOutputDir,
        open_folder: true,
      },
      icc
    );

    $("exportProgressFill").style.width = "100%";
    refreshExportGateAfterRun();

    const box = $("exportResultBox");
    box.hidden = false;
    if (res.ok) {
      $("exportProgressText").textContent = `Completado en ${res.elapsed_s || 0}s`;
      box.innerHTML = `
        <strong>Exportación lista (${(res.files || []).length} archivos)</strong><br/>
        <span class="muted-note">${escapeHtml(res.out_dir || "")}</span>
        ${res.out_dir ? `<div class="export-result-actions"><button type="button" id="btnOpenExportedDir" class="secondary-btn">Abrir carpeta</button></div>` : ""}
      `;
      const openBtn = $("btnOpenExportedDir");
      if (openBtn && res.out_dir) {
        openBtn.addEventListener("click", () => api("open_folder", res.out_dir));
      }
      toast(res.opened_folder ? "Exportación lista · Carpeta abierta" : "Exportación completada");
    } else {
      $("exportProgressText").textContent = "Error al exportar";
      box.innerHTML = `<strong style="color:var(--danger)">Error:</strong> ${escapeHtml(res.error || "Fallo desconocido")}`;
      toast(res.error || "Error al exportar", true);
    }
  }

  async function openDoctorModal() {
    openModal("doctorModal");
    $("doctorReportBox").textContent = "Ejecutando diagnóstico…";
    const res = await api("run_doctor");
    if (!res.ok) {
      $("doctorReportBox").textContent = res.error || "No se pudo ejecutar el diagnóstico.";
      return;
    }
    const errs = res.errors || [];
    const warns = res.warnings || [];
    $("doctorReportBox").innerHTML = `
      <div><strong>Estado:</strong> ${res.ok && !errs.length ? "Saludable" : "Con observaciones"}</div>
      <div class="muted-note" style="margin-top:4px">Errores: ${errs.length} · Avisos: ${warns.length}</div>
      ${errs.map((e) => `<div style="color:var(--danger);margin-top:4px">• ${escapeHtml(e)}</div>`).join("")}
      ${warns.map((w) => `<div style="color:var(--warn);margin-top:4px">• ${escapeHtml(w)}</div>`).join("")}
    `;
  }

  // ---------- Event Wiring ----------
  function bindEvents() {
    // View switcher (siempre sale del modo mover al cambiar de vista)
    document.querySelectorAll("[data-switch-view]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const next = btn.dataset.switchView;
        if (next === state.view) return;
        exitLinksMode();
        state.view = next;
        document.body.dataset.view = next;
        document.querySelectorAll("[data-switch-view]").forEach((b) => {
          const active = b.dataset.switchView === next;
          b.classList.toggle("is-active", active);
          b.setAttribute("aria-selected", active ? "true" : "false");
        });
        $("previewWorkspace").hidden = next !== "preview";
        $("sheetWorkspace").hidden = next !== "sheet";
        if (next === "sheet") {
          await loadMultiCategorySheet();
        } else {
          renderPreviewTable();
          await renderLiveProof();
        }
      });
    });

    // Brand selector
    $("brandSelect").addEventListener("change", (e) => selectBrand(e.target.value, false));

    // ICC dropdown (actualiza vista previa al instante)
    $("iccSelect").addEventListener("change", async (e) => {
      state.activeIcc = e.target.value;
      $("expIccSelect").value = state.activeIcc;
      await renderLiveProof();
    });

    // Zoom estilo Photoshop: clic en 100% restablece; Alt + Rueda acerca hacia el cursor;
    // Rueda normal mueve la cámara arriba/abajo (Shift + Rueda izquierda/derecha); Espacio + Clic mueve libre.
    $("btnZoomReset").addEventListener("click", () => {
      state.panX = 0;
      state.panY = 0;
      setZoom(1.0);
    });

    const stage = $("proofingStage");
    stage.addEventListener("wheel", (e) => {
      e.preventDefault();
      pulseProofInteracting(650);
      if (e.altKey) {
        const factor = e.deltaY < 0 ? 1.12 : 1 / 1.12;
        setZoom(state.zoom * factor, e.clientX, e.clientY);
      } else if (e.shiftKey) {
        state.panX -= e.deltaY * 0.7;
        applyZoomTransform();
      } else {
        state.panY -= e.deltaY * 0.7;
        state.panX -= e.deltaX * 0.7;
        applyZoomTransform();
      }
    }, { passive: false });

    window.addEventListener("keydown", (e) => {
      if (e.code === "Space" && state.view === "preview") {
        const tag = document.activeElement && document.activeElement.tagName;
        if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return;
        e.preventDefault();
        state.spaceHeld = true;
        stage.classList.add("is-space-pan");
        setProofInteracting(true);
      }
    });
    const releaseSpacePan = () => {
      state.spaceHeld = false;
      stage.classList.remove("is-space-pan");
      if (!dragging) setProofInteracting(false);
    };
    window.addEventListener("keyup", (e) => {
      if (e.code === "Space") releaseSpacePan();
    });
    window.addEventListener("blur", releaseSpacePan);

    let dragging = false;
    let dragStartX = 0;
    let dragStartY = 0;
    stage.addEventListener("mousedown", (e) => {
      if (e.button !== 0 || !state.spaceHeld) return;
      e.preventDefault();
      dragging = true;
      dragStartX = e.clientX - state.panX;
      dragStartY = e.clientY - state.panY;
      stage.classList.add("is-dragging");
      $("specimenFrame").classList.add("is-dragging");
      setProofInteracting(true);
    });
    window.addEventListener("mousemove", (e) => {
      if (!dragging) return;
      state.panX = e.clientX - dragStartX;
      state.panY = e.clientY - dragStartY;
      applyZoomTransform();
    });
    const stopPan = () => {
      if (!dragging) return;
      dragging = false;
      stage.classList.remove("is-dragging");
      $("specimenFrame").classList.remove("is-dragging");
      if (!state.spaceHeld) setProofInteracting(false);
    };
    window.addEventListener("mouseup", stopPan);
    window.addEventListener("blur", stopPan);
    document.addEventListener("mouseleave", stopPan);

    // Candado de Ligas (alterna ícono cerrado ↔ abierto)
    $("btnLinksUnlock").addEventListener("click", () => {
      setLinksMode(!state.linksUnlocked);
    });

    // Control scrubby estilo DaVinci / Photoshop para Espaciado (mantener clic + arrastrar)
    const scrub = $("spacingScrub");
    if (scrub) {
      scrub.addEventListener("mousedown", (ev) => {
        if (ev.button !== 0) return;
        ev.preventDefault();
        const grp = activeLinkGroup();
        if (!grp) return;
        const startX = ev.clientX;
        const startY = ev.clientY;
        const baseSpacing = Math.round(Number(grp.spacing_delta_px || 0));
        let pendingDelta = 0;
        scrub.classList.add("is-scrubbing");
        setProofInteracting(true);

        const onMove = (mEv) => {
          const dx = mEv.clientX - startX;
          const dy = startY - mEv.clientY; // subir mouse aumenta, bajar reduce
          const dominant = Math.abs(dx) >= Math.abs(dy) ? dx : dy;
          pendingDelta = Math.round(dominant / 4);
          const previewVal = baseSpacing + pendingDelta;
          if ($("linksSpacingVal")) {
            $("linksSpacingVal").textContent = `${previewVal >= 0 ? "+" : ""}${previewVal} px`;
          }
        };
        const stopMove = () => {
          window.removeEventListener("mousemove", onMove);
          setProofInteracting(false);
        };
        const onUp = async () => {
          stopMove();
          scrub.classList.remove("is-scrubbing");
          if (pendingDelta !== 0) {
            await nudgeGroupSpacing(grp.group_id, pendingDelta);
          } else {
            renderLinksOverlay();
          }
        };
        const onCancel = () => {
          stopMove();
          scrub.classList.remove("is-scrubbing");
          renderLinksOverlay();
        };
        window.addEventListener("mousemove", onMove);
        attachDragTerminators(onUp, onCancel);
      });
    }

    $("btnLinksReset").addEventListener("click", async () => {
      const grp = activeLinkGroup();
      if (!grp || !hasLinkModifications(grp) || !state.activeTemplate || !state.activePage) return;
      $("btnLinksReset").disabled = true;
      const res = await api("reset_link_group", state.activeTemplate.id, state.activePage.slug, grp.group_id);
      if (res.ok) {
        toast("Posiciones originales restauradas", false, "links_reset");
        await renderLiveProof();
      }
    });

    // Guías toggle
    $("btnGuides").addEventListener("click", async () => {
      state.guidesEnabled = !state.guidesEnabled;
      $("btnGuides").classList.toggle("is-active", state.guidesEnabled);
      $("btnGuides").setAttribute("aria-pressed", state.guidesEnabled ? "true" : "false");
      await loadAndRenderGuides();
    });

    // Complementos enlazados drawer
    $("btnToggleGlobals").addEventListener("click", () => {
      const open = $("globalsDrawer").hidden;
      $("globalsDrawer").hidden = !open;
      $("btnToggleGlobals").classList.toggle("is-open", open);
    });
    $("btnCloseGlobals").addEventListener("click", () => {
      $("globalsDrawer").hidden = true;
      $("btnToggleGlobals").classList.remove("is-open");
    });

    // Modals close
    document.querySelectorAll("[data-close-modal]").forEach((btn) => {
      btn.addEventListener("click", () => closeModal(btn.dataset.closeModal));
    });
    document.querySelectorAll(".modal-backdrop").forEach((bd) => {
      bd.addEventListener("click", (e) => { if (e.target === bd) bd.hidden = true; });
    });

    // Export modal triggers (avisa si hay faltas de ortografía sin revisar)
    const openExportGuarded = () => {
      openModal("exportModal");
      updateExportSpellingGate();
    };
    $("btnOpenExportPreview").addEventListener("click", openExportGuarded);
    $("btnOpenExportSheet").addEventListener("click", openExportGuarded);
    $("expConfirmSpelling").addEventListener("change", () => {
      $("btnRunExport").disabled = unresolvedSpellingCount() > 0 && !$("expConfirmSpelling").checked;
    });
    document.querySelectorAll('input[name="exportScope"]').forEach((r) => {
      r.addEventListener("change", () => {
        $("pageRangeRow").hidden = r.value !== "page_range" || !r.checked;
      });
    });
    $("btnRunExport").addEventListener("click", runExport);

    // Import modal triggers & tabs (Importar vive en Hoja de Cálculo)
    const openImport = () => { openModal("importModal"); };
    if ($("btnOpenImportPreview")) $("btnOpenImportPreview").addEventListener("click", openImport);
    $("btnOpenImportSheet").addEventListener("click", openImport);
    $("btnEmptyImport").addEventListener("click", () => {
      openImport();
      switchImportTab("design");
    });

    function switchImportTab(tab) {
      state.importTab = tab;
      document.querySelectorAll("[data-import-tab]").forEach((b) => b.classList.toggle("is-active", b.dataset.importTab === tab));
      document.querySelectorAll("[data-import-panel]").forEach((p) => { p.hidden = p.dataset.importPanel !== tab; });
      $("btnConfirmImport").disabled = (tab === "paste" && !state.pendingPasteMatches.length)
        || (tab === "xlsx" && !state.pendingXlsxAction)
        || (tab === "design" && !state.pickedDesignPath)
        || tab === "manage";
      if (tab === "manage") {
        if ($("btnDeleteBrand")) disarmButton($("btnDeleteBrand"));
        renderManageList();
      }
    }
    document.querySelectorAll("[data-import-tab]").forEach((b) => {
      b.addEventListener("click", () => switchImportTab(b.dataset.importTab));
    });
    $("btnDeleteBrand").addEventListener("click", deleteActiveBrand);

    // Import Tab 1: Paste (respeta la celda y categoría seleccionadas en la hoja)
    $("btnPreviewPaste").addEventListener("click", async () => {
      const raw = $("pasteTextarea").value;
      if (!raw.trim() || !state.activeBrand || !state.activeCategory) return;
      const sel = state.selStart;
      const targetCat = (sel && state.categories[sel.c]) || state.activeCategory;
      const startRow = sel ? sel.r : 0;
      const res = await api(
        "preview_paste",
        raw,
        state.activeBrand.code,
        targetCat.code,
        state.activeMenu,
        startRow
      );
      const list = $("pastePreviewList");
      if (!res.ok) {
        toast(res.error || "No se pudo previsualizar el pegado", true);
        return;
      }
      state.pendingPasteMatches = (res.matches || []).filter((m) => m.valid !== false);
      const catName = targetCat.name || targetCat.code;
      $("pasteStats").textContent = `${state.pendingPasteMatches.length} cambio(s) · ${catName} desde fila ${startRow + 1}`;
      list.innerHTML = state.pendingPasteMatches.map((m) => `
        <div class="diff-row">
          <span>${escapeHtml(m.display_name)}</span>
          <strong>${formatMoney(m.old_price)} → ${formatMoney(m.new_price)}</strong>
        </div>
      `).join("");
      list.hidden = false;
      $("btnConfirmImport").disabled = !state.pendingPasteMatches.length;
    });

    // Import Tab 2: Universal Excel (.xlsx)
    $("btnPickXlsx").addEventListener("click", async () => {
      const res = await api("pick_excel_file");
      if (!res.ok || !res.path) return;
      state.pickedXlsxPath = res.path;
      $("pickedXlsxPath").textContent = res.path;
      const prev = await api("preview_excel_columns", res.path);
      if (!prev.ok) {
        toast(prev.error || "No se pudo leer el Excel", true);
        return;
      }
      const sSel = $("xlsxSheetSelect");
      const nSel = $("xlsxNameCol");
      const pSel = $("xlsxPriceCol");
      sSel.innerHTML = (prev.sheets || []).map((s) => `<option value="${escapeHtml(s)}">${escapeHtml(s)}</option>`).join("");
      const colOpts = (prev.columns || []).map((c) => `<option value="${escapeHtml(c)}">${escapeHtml(c)}</option>`).join("");
      nSel.innerHTML = colOpts;
      pSel.innerHTML = colOpts;
      if ((prev.columns || []).length > 1) pSel.selectedIndex = 1;
      $("xlsxMappingBox").hidden = false;
    });

    $("btnPreviewXlsx").addEventListener("click", async () => {
      if (!state.pickedXlsxPath) return;
      const res = await api(
        "import_universal_excel",
        state.pickedXlsxPath,
        state.activeBrand.code,
        state.activeCategory.code,
        $("xlsxNameCol").value,
        $("xlsxPriceCol").value,
        $("xlsxSheetSelect").value,
        state.activeMenu,
        true
      );
      if (!res.ok) { toast(res.error || "Error al analizar Excel", true); return; }
      const list = $("xlsxPreviewList");
      const changed = res.changed || res.matched || [];
      list.innerHTML = changed.slice(0, 60).map((m) => `
        <div class="diff-row">
          <span>${escapeHtml(m.display_name || m.name)}</span>
          <strong>${formatMoney(m.old_price)} → ${formatMoney(m.new_price)}</strong>
        </div>
      `).join("") || `<div class="diff-row">Sin cambios detectados</div>`;
      list.hidden = false;
      state.pendingXlsxAction = true;
      $("btnConfirmImport").disabled = !changed.length;
    });

    // Import Tab 3: New Design File (.psd / .psb / .tif / .ai) sin Excel
    $("btnPickDesignFile").addEventListener("click", async () => {
      const res = await api("pick_design_file");
      if (!res.ok || !res.path) return;
      state.pickedDesignPath = res.path;
      $("pickedDesignPath").textContent = res.path;
      if (!$("newBrandInput").value.trim()) {
        const base = res.path.split(/[\\/]/).pop().replace(/\.[^.]+$/, "");
        $("newBrandInput").value = base.slice(0, 28);
      }
      $("btnConfirmImport").disabled = false;
    });

    $("btnExportMasterXlsx").addEventListener("click", async () => {
      if (!state.activeBrand) return;
      const res = await api("export_excel_from_catalog", state.activeBrand.code, state.activeMenu);
      if (res.ok) {
        toast(`Excel maestro creado (${res.rows_written || 0} filas)`);
        const box = $("designImportResult");
        box.hidden = false;
        box.innerHTML = `<strong>Excel maestro guardado:</strong><br/><span class="muted-note">${escapeHtml(res.path)}</span>`;
      } else {
        toast(res.error || "No se pudo exportar el Excel", true);
      }
    });

    // Confirm Import button (routes by active tab)
    $("btnConfirmImport").addEventListener("click", async () => {
      if (state.importTab === "paste") {
        const res = await api("apply_paste", state.pendingPasteMatches);
        if (res.ok) {
          toast(`Aplicados ${res.applied} precios desde Excel`);
          closeModal("importModal");
          await refreshActiveContext();
        } else {
          toast(res.error || "Error al aplicar pegado", true);
        }
      } else if (state.importTab === "xlsx") {
        const res = await api(
          "import_universal_excel",
          state.pickedXlsxPath,
          state.activeBrand.code,
          state.activeCategory.code,
          $("xlsxNameCol").value,
          $("xlsxPriceCol").value,
          $("xlsxSheetSelect").value,
          state.activeMenu,
          false
        );
        if (res.ok) {
          toast("Excel aplicado correctamente");
          closeModal("importModal");
          await refreshActiveContext();
        } else {
          toast(res.error || "Error al aplicar Excel", true);
        }
      } else if (state.importTab === "design") {
        const res = await api(
          "import_new_design_file",
          state.pickedDesignPath,
          $("newBrandInput").value.trim() || null,
          $("newCategoryInput").value.trim() || "General",
          $("newMenuInput").value.trim() || "general"
        );
        if (res.ok) {
          toast(`Carta importada: ${res.dishes_created || 0} platillos detectados`);
          await loadBootstrap();
          if (res.brand_code) await selectBrand(res.brand_code, false);
          closeModal("importModal");
        } else {
          toast(res.error || "No se pudo importar el diseño", true);
        }
      }
    });

    // Sheet Ribbon tools
    $("btnRounding").addEventListener("click", async () => {
      const nextOn = state.roundingRule !== "psychological_mvc";
      state.roundingRule = nextOn ? "psychological_mvc" : "none";
      $("btnRounding").classList.toggle("is-toggled", nextOn);
      if (nextOn && state.selectedCells.length) {
        const cells = state.selectedCells.slice();
        const ids = cells.map((c) => c.product_price_id);
        const bridge = bridgeApi();
        let changed = 0;
        if (bridge && typeof bridge.bulk_edit_cells === "function") {
          const res = await api("bulk_edit_cells", ids, "__round__", "psychological_mvc");
          if (res.ok) {
            applyBulkItemsTo(cells, res.items);
            changed = res.changed != null ? res.changed : 0;
          }
        } else {
          for (const cell of cells) {
            const cur = parseNumeric(cell.entry && cell.entry.active_price);
            if (cur === null) continue;
            const res = await api("edit_cell", cell.product_price_id, String(cur), "psychological_mvc");
            if (res.ok && String(res.new_price) !== String(cell.entry.active_price)) {
              cell.entry.active_price = res.new_price;
              changed += 1;
            }
          }
        }
        if (changed) {
          renderSheetGrid();
          updateSheetSelectionVisuals();
          toast(`Redondeo MVC aplicado a ${changed} celda(s)`, false, "rounding");
          return;
        }
      }
      toast(
        nextOn
          ? "Redondeo MVC activado (aplica en nuevas fórmulas o celdas seleccionadas)"
          : "Redondeo MVC desactivado (precios exactos)",
        false,
        "rounding"
      );
    });

    $("btnUndo").addEventListener("click", runUndo);
    $("btnRedo").addEventListener("click", runRedo);

    $("btnPercent").addEventListener("click", () => {
      $("formulaInput").value = "+10%";
      $("formulaInput").focus();
    });
    $("btnPlus").addEventListener("click", () => {
      $("formulaInput").value = "+5";
      $("formulaInput").focus();
    });
    $("btnMinus").addEventListener("click", () => {
      $("formulaInput").value = "-5";
      $("formulaInput").focus();
    });
    $("btnAutosuma").addEventListener("click", () => {
      if (!state.selectedCells.length) {
        toast("Selecciona un rango de celdas para ver su suma");
        return;
      }
      const sum = state.selectedCells.reduce((acc, c) => acc + (parseNumeric(c.entry && c.entry.active_price) || 0), 0);
      toast(`Suma de la selección: ${formatMoney(sum)}`);
    });

    $("formulaInput").addEventListener("keydown", async (e) => {
      if (e.key === "Enter") {
        const expr = $("formulaInput").value.trim();
        if (expr) await applyFormulaToSelection(expr);
      }
    });

    // Vista previa en vivo del resultado antes de Enter (P2-2)
    let formulaPreviewTimer = null;
    $("formulaInput").addEventListener("input", () => {
      clearTimeout(formulaPreviewTimer);
      const badge = $("formulaPreviewBadge");
      const expr = $("formulaInput").value.trim();
      const bridge = bridgeApi();
      if (!expr || !state.selectedCells.length || !bridge || typeof bridge.preview_formula_live !== "function") {
        badge.hidden = true;
        return;
      }
      formulaPreviewTimer = setTimeout(async () => {
        const cell = state.selectedCells[0];
        const base = parseNumeric(cell.entry && cell.entry.active_price);
        const res = await api("preview_formula_live", expr, base, base, state.roundingRule);
        if (!res.ok) { badge.hidden = true; return; }
        const pct = res.delta_pct != null ? Number(res.delta_pct) : null;
        const sign = pct != null && pct >= 0 ? "+" : "";
        badge.textContent = `→ ${formatMoney(res.value)}${pct != null ? ` (${sign}${pct.toFixed(1)}%)` : ""}`;
        badge.hidden = false;
      }, 80);
    });

    // Filtros rápidos de la hoja (Todos · Editados · Ortografía · Sin vínculo)
    document.querySelectorAll("[data-sheet-filter]").forEach((chip) => {
      chip.addEventListener("click", () => {
        state.sheetFilter = chip.dataset.sheetFilter || "all";
        document.querySelectorAll("[data-sheet-filter]").forEach((b) => b.classList.toggle("is-active", b === chip));
        renderSheetGrid();
      });
    });

    let searchTimer = null;
    $("sheetSearch").addEventListener("input", () => {
      clearTimeout(searchTimer);
      searchTimer = setTimeout(() => loadMultiCategorySheet(), 180);
    });

    // Atajos globales por prioridad: popover → page-jump → modal → Modo mover; luego Undo/Redo.
    document.addEventListener("keydown", async (e) => {
      if (e.key === "Escape") {
        const spell = $("spellPopover");
        if (spell && !spell.hidden) {
          spell.hidden = true;
          e.preventDefault();
          return;
        }
        if (closeJumpPop()) {
          e.preventDefault();
          return;
        }
        const modal = document.querySelector(".modal-backdrop:not([hidden])");
        if (modal) {
          modal.hidden = true;
          e.preventDefault();
          return;
        }
        if (state.linksUnlocked) {
          exitLinksMode();
          e.preventDefault();
          return;
        }
        return;
      }

      if (!(e.ctrlKey || e.metaKey)) return;
      const el = document.activeElement;
      if (el && (el.tagName === "INPUT" || el.tagName === "TEXTAREA" || el.tagName === "SELECT")) return;
      const k = String(e.key || "").toLowerCase();
      if (k === "z" && !e.shiftKey) {
        e.preventDefault();
        await runUndo();
        return;
      }
      if (k === "y" || (k === "z" && e.shiftKey)) {
        e.preventDefault();
        await runRedo();
      }
    }, true);

    // Teclado tipo Excel en Hoja de Cálculo: escribir directo sin doble clic + flechas
    document.addEventListener("keydown", (e) => {
      if (state.view !== "sheet") return;
      if (document.querySelector(".modal-backdrop:not([hidden])")) return;
      const activeEl = document.activeElement;
      const typing = !!activeEl && (activeEl.tagName === "INPUT" || activeEl.tagName === "TEXTAREA" || activeEl.tagName === "SELECT");
      const searchFocused = typing && activeEl.id === "sheetSearch";
      const mod = e.ctrlKey || e.metaKey;
      const key = e.key;

      if (mod && !e.altKey && String(key).toLowerCase() === "f") {
        e.preventDefault();
        $("sheetSearch").focus();
        $("sheetSearch").select();
        return;
      }

      // En inputs reales se respeta la escritura nativa; los atajos de rejilla
      // siguen funcionando cuando el foco está en el buscador vacío de la hoja.
      if (typing && !searchFocused) return;
      if (searchFocused && activeEl.value) return;

      if (mod && !e.altKey) {
        const k = String(key).toLowerCase();
        if (k === "a" && !e.shiftKey) {
          e.preventDefault();
          selectActiveColumn();
          return;
        }
        if (k === "d") {
          e.preventDefault();
          fillDownSelection();
          return;
        }
        if (k === "c" || k === "v") return; // copy/paste global serializa la selección
      }

      if (!state.selStart) return;
      const { r, c } = state.selStart;

      if (key === "Delete" || key === "Backspace") {
        e.preventDefault();
        resetSelectedCells();
        return;
      }

      if (key === "Enter" && !mod) {
        e.preventDefault();
        if (r + 1 < state.sheetRows.length) {
          state.selStart = state.selEnd = { r: r + 1, c };
          updateSheetSelectionVisuals();
        }
        return;
      }

      if (!mod && !e.altKey && key === "ArrowDown" && r + 1 < state.sheetRows.length) {
        e.preventDefault();
        state.selStart = state.selEnd = { r: r + 1, c };
        updateSheetSelectionVisuals();
        return;
      }
      if (!mod && key === "ArrowUp" && r > 0) {
        e.preventDefault();
        state.selStart = state.selEnd = { r: r - 1, c };
        updateSheetSelectionVisuals();
        return;
      }
      if (!mod && key === "ArrowRight" && c + 1 < state.categories.length) {
        e.preventDefault();
        state.selStart = state.selEnd = { r, c: c + 1 };
        updateSheetSelectionVisuals();
        return;
      }
      if (!mod && key === "ArrowLeft" && c > 0) {
        e.preventDefault();
        state.selStart = state.selEnd = { r, c: c - 1 };
        updateSheetSelectionVisuals();
        return;
      }

      if (!mod && !e.altKey && (key === "F2" || /^[0-9=+\-.]$/.test(key))) {
        const td = document.querySelector(`#sheetTableBody td.cell-editable[data-r="${r}"][data-c="${c}"]`);
        if (td) {
          e.preventDefault();
          startInlineSheetEdit(td, key === "F2" ? null : key);
        }
      }
    });

    // Ctrl/Cmd+C: selección de celdas como TSV limpio (tabs + saltos de línea).
    document.addEventListener("copy", (e) => {
      if (state.view !== "sheet") return;
      const el = document.activeElement;
      if (el && (el.tagName === "INPUT" || el.tagName === "TEXTAREA" || el.tagName === "SELECT")) {
        if (el.id !== "sheetSearch" || el.value) return;
      }
      if (!state.selectedCells.length) return;
      const text = selectionToTsv();
      if (!text) return;
      e.preventDefault();
      if (e.clipboardData) e.clipboardData.setData("text/plain", text);
      toast(`Copiadas ${state.selectedCells.length} celda(s)`, false, "copy_cells");
    });

    // Ctrl+V directo en Hoja de Cálculo abre pegado inteligente con preview
    document.addEventListener("paste", (e) => {
      if (state.view !== "sheet") return;
      if (document.activeElement && (document.activeElement.tagName === "INPUT" || document.activeElement.tagName === "TEXTAREA")) return;
      const text = (e.clipboardData || window.clipboardData).getData("text");
      if (text && text.trim()) {
        e.preventDefault();
        openModal("importModal");
        switchImportTab("paste");
        $("pasteTextarea").value = text;
        $("btnPreviewPaste").click();
      }
    });

    // Doctor modal actions
    $("btnDoctorStatus").addEventListener("click", openDoctorModal);
    $("btnRebindMasters").addEventListener("click", async () => {
      const f = await api("pick_folder");
      if (!f.ok || !f.path) return;
      const res = await api("rebind_masters_folder", f.path);
      if (res.ok) { toast("Carpeta de maestros vinculada"); openDoctorModal(); }
      else { toast(res.error || "Error al vincular carpeta", true); }
    });
    $("btnBackupZip").addEventListener("click", async () => {
      const res = await api("backup_workspace_zip");
      if (res.ok) toast(`Respaldo creado: ${res.zip || "backups/"}`);
      else toast(res.error || "Error al respaldar", true);
    });
    $("btnDiagZip").addEventListener("click", async () => {
      const res = await api("export_diagnostic_zip");
      if (res.ok) toast(`Diagnóstico guardado: ${res.zip}`);
      else toast(res.error || "Error al exportar diagnóstico", true);
    });
  }

  // ---------- Init ----------
  bindEvents();
  window.addEventListener("pywebviewready", () => { loadBootstrap(); });
  // Fallback si ya estaba listo al cargar DOM
  if (hasBridge()) {
    loadBootstrap();
  }
})();
