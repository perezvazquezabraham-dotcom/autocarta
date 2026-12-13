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
    menusByBrand: {},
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
    linkMoveMode: "product", // "product" | "group"
    selectedProductId: null,
    selectedGroupId: null,
    selectedSlotId: null,
    linkPageW: 0,
    linkPageH: 0,
    linkCanUndo: false,
    linkCanRedo: false,
    fontsOverview: null,
    pendingFontOverrides: null,
    fontFamilyPreview: null,
    fontModalBusy: false,
    fontBreakConfirmed: false,
    spaceHeld: false,
    zoom: 1.0,
    panX: 0,
    panY: 0,
    roundingRule: "psychological_mvc",
    isImporting: false,
    isExporting: false,
    demoMode: false, // Licencias v3: sin clave activa, JPG/PDF salen con marca de agua

    // Data loaded for current brand + menu
    previewRows: [],
    previewRowsDirty: false, // la hoja editó precios y previewRows puede ir viejo (Incidencia B - Marea)
    globals: [],
    globalsTab: "prices",
    globalTexts: [],
    globalTextsLoading: false,
    excludedGlobalIds: new Set(),
    sheetRows: [], // filas consolidadas multi-categoría
    spellFlags: {}, // product_id -> spellcheck result
    ignoredSpellIds: new Set(),

    // Sheet selection
    selStart: null, // {rowIdx, colCode}
    selEnd: null,
    selectedCells: [], // [{rowIdx, colCode, product_price_id}]

    // Import modal state
    importView: "wizard", // "wizard" | "quick" | "manage"
    wizardStep: 1,
    manageReturnMode: "wizard",
    manageReturnStep: 1,
    priceTab: "xlsx",
    pickedXlsxPath: null,
    pendingXlsxImport: null,
    xlsxInspection: null, // hojas detectadas del Excel (sucursal, columnas de precio)
    pendingPriceSource: null, // "xlsx" | "paste"
    pickedDesignFiles: [],
    autoDetectedXlsxList: [],
    extraCats: [],
    miniGridRows: [],
    analysisJobId: null,

    // Quick filter de la hoja: all | edited | spell | overflow | unlinked
    sheetFilter: "all",
    sheetPageFilter: "all",

    // Personalización de la hoja (Excel): anchos, alturas y zoom
    sheetColWidths: {},
    sheetRowHeights: {},
    sheetZoom: 1,
    sheetProofOpen: false,
    sheetProofWidth: 360,
    sheetProofZoom: 1,
    sheetProofPanX: 0,
    sheetProofPanY: 0,
    sheetProofPageOverride: null,
    sheetProofShowOriginal: false,
    sheetProofGuides: false,
    sheetProofSpaceHeld: false,

    // Controles Pro + Pantalla de Inicio (proyectos recientes)
    overflowFlags: {}, // product_price_id -> item de desbordamiento
    showOriginal: false,
    previewSplitPct: 47,
    recentProjects: [],
    totalBrands: 0,
    skipHomeOnStart: false,
    homeShowingAll: false,
    hasCompletedInitialBoot: false,
    lastPreflightMissingFonts: [],
    lastUnlinkedMasters: [],

    // Revisor de carta antes de exportar
    approvedTextFixes: [],
    approvedDishRemovals: [],
    removableDishes: [],
    removableDishesHint: "",
    dishRemovalReflow: true,
    lastAuditReport: null,
    auditWalk: null,
    excelSync: null,

    // Unificar platillos entre variantes / idiomas
    unifyVariants: null,
    unifyVariantsError: "",
    unifyLoading: false,
    unifyApplying: false,
  };

  // ---------- Layout persistente de la Hoja de Cálculo ----------
  // v2: la Vista Previa nace abierta y ya no se auto-cierra al achicar la ventana.
  const SHEET_LAYOUT_KEY = "autocarta.sheet.layout.v2";

  function loadSheetLayout() {
    const readRaw = (key) => {
      try {
        const raw = JSON.parse(window.localStorage.getItem(key) || "{}");
        return raw && typeof raw === "object" && !Array.isArray(raw) ? raw : null;
      } catch (_e) {
        return null;
      }
    };
    // v1 -> v2: rescata a quien ya se le guardó sheetProofOpen=false por el bug.
    const legacyKey = SHEET_LAYOUT_KEY.replace(/\.v2$/, ".v1");
    let raw = readRaw(SHEET_LAYOUT_KEY);
    if (!raw || !Object.keys(raw).length) {
      const v1 = readRaw(legacyKey);
      raw = v1 && Object.keys(v1).length
        ? {
          cols: v1.cols,
          rows: v1.rows,
          zoom: v1.zoom,
          sheetProofWidth: v1.sheetProofWidth,
          sheetProofOpen: true,
        }
        : {};
    }
    state.sheetColWidths = raw.cols && typeof raw.cols === "object" ? raw.cols : {};
    state.sheetRowHeights = raw.rows && typeof raw.rows === "object" ? raw.rows : {};
    const z = Number(raw.zoom);
    state.sheetZoom = Number.isFinite(z) ? Math.max(0.8, Math.min(1.35, z)) : 1;
    const proofWidth = Number(raw.sheetProofWidth);
    state.sheetProofWidth = Number.isFinite(proofWidth)
      ? Math.max(300, Math.min(780, Math.round(proofWidth)))
      : 360;
    state.sheetProofOpen = typeof raw.sheetProofOpen === "boolean"
      ? raw.sheetProofOpen
      : true;
    saveSheetLayout();
  }

  function saveSheetLayout() {
    try {
      window.localStorage.setItem(SHEET_LAYOUT_KEY, JSON.stringify({
        cols: state.sheetColWidths,
        rows: state.sheetRowHeights,
        zoom: state.sheetZoom,
        sheetProofOpen: state.sheetProofOpen,
        sheetProofWidth: state.sheetProofWidth,
      }));
    } catch (_e) { /* almacenamiento no disponible */ }
  }

  // ---------- Async sequencing (descarta respuestas obsoletas) ----------
  let proofSeq = 0;
  let sheetProofSeq = 0;
  let sheetProofTimer = null;
  let sheetProofGuidesSeq = 0;
  let lastSheetProofKey = "";
  let sheetLinksSeq = 0;
  const sheetLinkGroupsCache = new Map();
  let linksSeq = 0;
  let templatePagesSeq = 0;
  let contextSeq = 0;
  let guidesSeq = 0;
  let preflightSeq = 0;
  let unifyVariantsSeq = 0;
  let uiStateTimer = null;
  let analysisPollToken = 0;
  let formulaInputUserEdited = false;
  let overflowSeq = 0;
  let overflowTimer = null;
  // Secuencias por panel: cada carga anota su turno y, al volver del await,
  // solo pinta si sigue siendo la última. invalidateContextPanels() descarta
  // lo que quedó en vuelo al cambiar de proyecto, marca, sucursal o menú.
  const panelSeqs = new Map();
  function nextPanelSeq(key) {
    const seq = (panelSeqs.get(key) || 0) + 1;
    panelSeqs.set(key, seq);
    return seq;
  }
  function isPanelSeqCurrent(key, seq) {
    return panelSeqs.get(key) === seq;
  }
  function invalidateContextPanels() {
    for (const key of panelSeqs.keys()) panelSeqs.set(key, (panelSeqs.get(key) || 0) + 1);
  }
  // Carreras autocontenidas (no dependen de marca/sucursal): su propia secuencia.
  let bootstrapSeq = 0;
  let auditRunSeq = 0;
  let doctorSeq = 0;
  let snapshotsSeq = 0;
  let liveProofTimer = null;
  let zoomFrame = 0;
  let sheetProofZoomFrame = 0;
  const proofImageCache = new Map();
  const PROOF_IMAGE_CACHE_LIMIT = 24;
  const PROOF_IMAGE_CACHE_MAX_CHARS = 48000000;
  let proofImageCacheChars = 0;
  // Revisión de precios: cambia en cada guardado y forma parte de la clave de caché,
  // así una imagen renderizada antes del cambio nunca puede volver a mostrarse.
  let sheetPriceRev = 0;
  const PROOF_INVALIDATING_METHODS = new Set([
    "edit_cell",
    "apply_cell_updates",
    "bulk_edit_cells",
    "fill_down_cells",
    "apply_paste",
    "bulk_adjust",
    "undo_last_batch",
    "redo_last_batch",
    "update_global_complement_price",
    "save_portion_edit",
    "reset_dish_portions",
    "move_link_group",
    "move_link_pair",
    "move_link_price_x",
    "undo_link_move",
    "redo_link_move",
    "align_prices_to_dishes",
    "set_link_pair_offsets",
  ]);
  // Pista de página para invalidación fina: la pone un sitio de edición simple
  // justo antes de api() y api() la consume al entrar (sin await intermedio).
  let proofPageHint = null;

  // Proyectos que ya vieron el aviso de vista rápida multipágina en esta sesión
  const quickPreviewInfoSeen = new Set();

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

  // ---------- PinUI Motion (motion.dev offline: spring physics reales) ----------
  const PSEL_PULL = 2.1;      // mitad del gap (3.5px) + solape limpio sin línea
  const PSEL_RECOIL = 0.42;   // rebote táctil al contacto (~10% más sutil)
  const PSEL_TEASE = 0.68;    // atracción magnética al pasar el puntero
  const PSEL_SNAP_S = 0.32;   // duración snap PinUI
  const PSEL_CONTACT_S = PSEL_SNAP_S * 0.55;
  const rowMotionMap = new WeakMap();
  const liquidState = {
    pill: { x: null, w: null, wrapW: 0 },
    menu: { x: null, w: null, ux: null, uw: null, navW: 0 },
  };
  let lastMenuKeysSig = "";
  let lastPreviewCtxSig = "";
  let pendingMenuDir = 0;

  function motionLib() {
    return window.Motion && typeof window.Motion.animate === "function" ? window.Motion : null;
  }

  function currentTranslateX(el, fallback = 0) {
    if (!el) return fallback;
    try {
      const tf = getComputedStyle(el).transform;
      if (!tf || tf === "none") return fallback;
      const m = new DOMMatrixReadOnly(tf);
      return Number.isFinite(m.m41) ? m.m41 : fallback;
    } catch (_) {
      return fallback;
    }
  }

  function stopAnim(ctrl) {
    if (!ctrl) return;
    try {
      if (typeof ctrl.stop === "function") ctrl.stop();
      else if (typeof ctrl.cancel === "function") ctrl.cancel();
    } catch (_) {}
  }

  function prefersReducedMotion() {
    // En Windows, desactivar "Animar ventanas al minimizar" (MinAnimate=0) activa
    // prefers-reduced-motion:reduce en WebView2 y apaga todas las micro-interacciones.
    // Solo desactivamos animaciones si se indica explícitamente en body[data-reduced-motion="true"].
    return document.body && document.body.dataset.reducedMotion === "true";
  }

  function triggerDirectionalSlide(el, dir) {
    if (!el || !dir || prefersReducedMotion()) return;
    const M = motionLib();
    if (M) {
      M.animate(
        el,
        { opacity: [0.35, 1], x: [dir * 16, 0] },
        { type: "spring", visualDuration: 0.38, bounce: 0 }
      );
      return;
    }
    el.classList.remove("is-tab-slide-left", "is-tab-slide-right");
    void el.offsetWidth;
    el.classList.add(dir > 0 ? "is-tab-slide-right" : "is-tab-slide-left");
  }

  function syncLiquidPillTabs(animate = true) {
    const wrap = $("viewSegmented");
    if (!wrap) return;
    const activeBtn = wrap.querySelector(".seg-btn.is-active");
    const indicator = wrap.querySelector(".tab-indicator");
    if (!activeBtn || !indicator) return;
    const w = activeBtn.offsetWidth;
    const x = activeBtn.offsetLeft;
    const wrapW = wrap.clientWidth;
    if (!w || !wrapW) return;

    const instant = !animate || prefersReducedMotion() || liquidState.pill.x === null;
    indicator.style.transition = instant ? "none" : "";
    indicator.style.transform = `translate3d(${x}px, 0, 0) scaleX(${w / wrapW})`;
    wrap.classList.add("has-liquid-ready");
    liquidState.pill.x = x;
    liquidState.pill.w = w;
    liquidState.pill.wrapW = wrapW;
  }

  function syncLiquidMenuTabs(animate = true) {
    const nav = $("menuPills");
    if (!nav) return;
    const activeBtn = nav.querySelector(".menu-pill.is-active");
    const indicator = nav.querySelector(".menu-tab-indicator");
    const underline = nav.querySelector(".liquid-folder-underline");
    if (!activeBtn || !indicator || !underline) return;
    const navRect = nav.getBoundingClientRect();
    const btnRect = activeBtn.getBoundingClientRect();
    const w = btnRect.width;
    const x = btnRect.left - navRect.left;
    const navW = navRect.width;
    if (!w || !navW) return;

    const bx = x;
    const uw = Math.max(22, Math.min(54, Math.round(w * 0.50)));
    const ux = x + (w - uw) / 2;
    const instant = !animate || prefersReducedMotion() || liquidState.menu.x === null;
    indicator.style.transition = instant ? "none" : "";
    underline.style.transition = instant ? "none" : "";
    indicator.style.transform = `translate3d(${bx}px, 0, 0) scaleX(${w / navW})`;
    underline.style.transform = `translate3d(${ux}px, 0, 0) scaleX(${uw / navW})`;
    nav.classList.add("has-liquid-ready");
    liquidState.menu.x = bx;
    liquidState.menu.w = w;
    liquidState.menu.ux = ux;
    liquidState.menu.uw = uw;
    liquidState.menu.navW = navW;
  }

  // ---------- Divisor horizontal arrastrable (Vista Previa personalizable) ----------
  const DEFAULT_PREVIEW_SPLIT_PCT = 47;
  const MIN_EDITOR_PX = 260;
  const MIN_PROOFING_PX = 280;
  const SPLIT_STORAGE_KEY = "autocarta_preview_split_pct";

  function clampPreviewSplitPct(rawPct, rect = null) {
    let pct = Number(rawPct);
    if (!Number.isFinite(pct)) pct = DEFAULT_PREVIEW_SPLIT_PCT;
    const ws = $("previewWorkspace");
    const totalW = rect ? rect.width : (ws ? ws.getBoundingClientRect().width : window.innerWidth);
    let minPct = 22;
    let maxPct = 78;
    if (totalW > MIN_EDITOR_PX + MIN_PROOFING_PX + 20) {
      minPct = Math.max(minPct, (MIN_EDITOR_PX / totalW) * 100);
      maxPct = Math.min(maxPct, ((totalW - MIN_PROOFING_PX) / totalW) * 100);
    }
    return Math.max(minPct, Math.min(maxPct, pct));
  }

  function persistPreviewSplit() {
    try {
      window.localStorage.setItem(SPLIT_STORAGE_KEY, String(state.previewSplitPct));
    } catch (_) {}
  }

  function applyPreviewSplit(rawPct, animate = false, persist = true, rect = null, paintedOnly = false) {
    const ws = $("previewWorkspace");
    const splitter = $("previewSplitter");
    if (!ws) return;
    const pct = clampPreviewSplitPct(rawPct, rect);
    // paintedOnly: solo recorta el CSS de la ventana actual; conserva la
    // proporción del usuario para restaurarla al volver a pantalla completa.
    if (!paintedOnly) state.previewSplitPct = Number(pct.toFixed(2));
    if (animate && !prefersReducedMotion()) {
      ws.classList.add("is-resetting-split");
      setTimeout(() => ws.classList.remove("is-resetting-split"), 250);
    }
    ws.style.setProperty("--preview-split", `${pct.toFixed(2)}%`);
    if (splitter) {
      splitter.setAttribute("aria-valuenow", String(Math.round(pct)));
    }
    if (persist) persistPreviewSplit();
  }

  function initPreviewSplitter() {
    const ws = $("previewWorkspace");
    const splitter = $("previewSplitter");
    if (!ws || !splitter) return;

    // Restauración instantánea sin parpadeo antes de que llegue get_bootstrap
    try {
      const cached = window.localStorage.getItem(SPLIT_STORAGE_KEY);
      if (cached !== null) applyPreviewSplit(parseFloat(cached), false, false);
    } catch (_) {}

    let dragging = false;
    let dragRect = null;
    let pendingClientX = null;
    let dragFrame = 0;

    const flushMove = () => {
      dragFrame = 0;
      if (!dragging || pendingClientX === null || !dragRect || !dragRect.width) return;
      const pct = ((pendingClientX - dragRect.left) / dragRect.width) * 100;
      pendingClientX = null;
      applyPreviewSplit(pct, false, false, dragRect);
    };

    const queueMove = (clientX) => {
      pendingClientX = clientX;
      if (!dragFrame) dragFrame = requestAnimationFrame(flushMove);
    };

    const endDrag = (persist = false) => {
      if (!dragging) return;
      flushMove();
      dragging = false;
      dragRect = null;
      pendingClientX = null;
      splitter.classList.remove("is-dragging");
      document.body.classList.remove("is-resizing-split");
      if (persist) {
        persistPreviewSplit();
        scheduleUiStateSave();
      }
    };

    splitter.addEventListener("pointerdown", (ev) => {
      if (ev.button !== 0) return;
      ev.preventDefault();
      dragging = true;
      dragRect = ws.getBoundingClientRect();
      splitter.classList.add("is-dragging");
      document.body.classList.add("is-resizing-split");
      if (splitter.setPointerCapture) {
        try { splitter.setPointerCapture(ev.pointerId); } catch (_) {}
      }
      queueMove(ev.clientX);
    });

    splitter.addEventListener("pointermove", (ev) => {
      if (dragging) queueMove(ev.clientX);
    });

    splitter.addEventListener("pointerup", (ev) => {
      if (splitter.releasePointerCapture) {
        try { splitter.releasePointerCapture(ev.pointerId); } catch (_) {}
      }
      endDrag(true);
    });
    splitter.addEventListener("pointercancel", () => endDrag(false));
    window.addEventListener("blur", () => endDrag(false));

    // Doble clic: restablece proporción por defecto (47% / 53%)
    splitter.addEventListener("dblclick", (ev) => {
      ev.preventDefault();
      applyPreviewSplit(DEFAULT_PREVIEW_SPLIT_PCT, true);
      scheduleUiStateSave();
    });

    // Teclado accesible: flechas ±2%, Home/Enter restablece
    splitter.addEventListener("keydown", (ev) => {
      if (ev.key === "ArrowLeft") {
        ev.preventDefault();
        applyPreviewSplit(state.previewSplitPct - (ev.shiftKey ? 5 : 2), false);
        scheduleUiStateSave();
      } else if (ev.key === "ArrowRight") {
        ev.preventDefault();
        applyPreviewSplit(state.previewSplitPct + (ev.shiftKey ? 5 : 2), false);
        scheduleUiStateSave();
      } else if (ev.key === "Home" || ev.key === "Enter") {
        ev.preventDefault();
        applyPreviewSplit(DEFAULT_PREVIEW_SPLIT_PCT, true);
        scheduleUiStateSave();
      }
    });

    // Re-clamp seguro si cambia el tamaño de la ventana de Windows
    window.addEventListener("resize", () => {
      applyPreviewSplit(state.previewSplitPct, false, false, null, true);
    });
  }

  function setupLiquidObservers() {
    const resyncIfResized = (force = false) => {
      const seg = $("viewSegmented");
      if (seg && (force || Math.abs(seg.offsetWidth - liquidState.pill.wrapW) > 2)) {
        syncLiquidPillTabs(false);
      }
      const mp = $("menuPills");
      if (mp) {
        const w = mp.getBoundingClientRect().width;
        if (force || Math.abs(w - liquidState.menu.navW) > 2) {
          syncLiquidMenuTabs(false);
        }
      }
    };
    requestAnimationFrame(() => resyncIfResized(true));
    window.addEventListener("resize", () => resyncIfResized(true));
    if (document.fonts && document.fonts.ready) {
      document.fonts.ready.then(() => resyncIfResized(true)).catch(() => {});
    }
  }

  function getRowParts(tr) {
    return {
      swatch: tr.querySelector(".psel-swatch"),
      label: tr.querySelector(".psel-label"),
      fill: tr.querySelector(".psel-fill"),
    };
  }

  function cancelAnim(anim) {
    if (anim) {
      try { anim.cancel(); } catch (_) {}
    }
  }

  function getRowMotionState(tr) {
    let st = rowMotionMap.get(tr);
    if (!st) {
      st = {
        on: false,
        clip: { l: 0, r: 100 },
        swatchAnim: null,
        labelAnim: null,
        fillAnim: null,
        hoverAnims: [],
      };
      rowMotionMap.set(tr, st);
    }
    return st;
  }

  function clearRowAnims(st) {
    stopAnim(st.swatchAnim);
    stopAnim(st.labelAnim);
    stopAnim(st.fillAnim);
    st.swatchAnim = st.labelAnim = st.fillAnim = null;
    if (st.hoverAnims && st.hoverAnims.length) {
      st.hoverAnims.forEach(stopAnim);
      st.hoverAnims = [];
    }
  }

  function applySelectionRow(tr, isOn, instant = false) {
    const el = getRowParts(tr);
    if (!el.swatch || !el.label || !el.fill) return;
    const st = getRowMotionState(tr);
    const prevOn = st.on;
    st.on = isOn;
    tr.classList.toggle("is-row-selected", isOn);
    el.label.classList.remove("is-hover");

    const M = motionLib();
    if (instant || prefersReducedMotion() || !M) {
      clearRowAnims(st);
      st.clip = isOn ? { l: 0, r: 0 } : { l: 0, r: 100 };
      el.swatch.style.transform = isOn ? `translateX(${PSEL_PULL}px)` : "translateX(0px)";
      el.label.style.transform = isOn ? `translateX(${-PSEL_PULL}px)` : "translateX(0px)";
      el.fill.style.clipPath = isOn ? "inset(0% 0% 0% 0%)" : "inset(0% 100% 0% 0%)";
      return;
    }
    if (prevOn === isOn) return;

    clearRowAnims(st);

    const snapT = { type: "spring", stiffness: 620, damping: 21 };
    const releaseT = { type: "spring", stiffness: 520, damping: 19, delay: 0.11 };
    const fillT = { duration: 0.38, ease: [0.32, 0.72, 0, 1] };

    if (isOn) {
      const curSwX = currentTranslateX(el.swatch, 0);
      const curLbX = currentTranslateX(el.label, 0);
      st.swatchAnim = M.animate(el.swatch, { x: [curSwX, PSEL_PULL] }, snapT);
      st.labelAnim = M.animate(el.label, { x: [curLbX, -PSEL_PULL] }, snapT);
    } else {
      const curSwX = currentTranslateX(el.swatch, PSEL_PULL);
      const curLbX = currentTranslateX(el.label, -PSEL_PULL);
      st.swatchAnim = M.animate(el.swatch, { x: [curSwX, 0] }, releaseT);
      st.labelAnim = M.animate(el.label, { x: [curLbX, 0] }, releaseT);
    }

    // Barrido direccional interrumpible (PinUI): entra por la izquierda al contacto, sale por la derecha al soltar
    const lead = isOn ? PSEL_CONTACT_S : 0;
    if (isOn && st.clip.l >= 99) st.clip = { l: 0, r: 100 };
    const from = { l: st.clip.l, r: st.clip.r };
    const to = isOn ? { l: 0, r: 0 } : { l: 100, r: 0 };
    st.fillAnim = M.animate(0, 1, {
      ...fillT,
      delay: lead,
      onUpdate: (p) => {
        st.clip = { l: from.l + (to.l - from.l) * p, r: from.r + (to.r - from.r) * p };
        el.fill.style.clipPath = `inset(0% ${st.clip.r.toFixed(2)}% 0% ${st.clip.l.toFixed(2)}%)`;
      },
    });

  }

  function bindSelectionRowHover(tr) {
    const el = getRowParts(tr);
    if (!el.swatch || !el.label) return;
    const st = getRowMotionState(tr);
    const teaseT = { type: "spring", stiffness: 380, damping: 24 };
    const softT = { type: "spring", stiffness: 500, damping: 32 };

    tr.addEventListener("pointerenter", () => {
      if (prefersReducedMotion()) return;
      const M = motionLib();
      if (!st.on) {
        el.label.classList.add("is-hover");
        if (M) {
          st.hoverAnims.forEach(stopAnim);
          st.hoverAnims = [
            M.animate(el.swatch, { x: PSEL_TEASE }, teaseT),
            M.animate(el.label, { x: -PSEL_TEASE }, teaseT),
          ];

        }
      }
    });
    tr.addEventListener("pointerleave", () => {
      el.label.classList.remove("is-hover");
      if (prefersReducedMotion()) return;
      const M = motionLib();
      if (!M) return;
      st.hoverAnims.forEach(stopAnim);
      st.hoverAnims = [];
      if (!st.on) {
        st.hoverAnims.push(
          M.animate(el.swatch, { x: 0, scale: 1 }, teaseT),
          M.animate(el.label, { x: 0, scale: 1 }, teaseT),
        );
      } else {
        st.hoverAnims.push(
          M.animate(el.swatch, { scale: 1 }, softT),
          M.animate(el.label, { scale: 1 }, softT),
        );
      }
    });
    tr.addEventListener("pointerdown", (ev) => {
      if (prefersReducedMotion() || ev.target.closest("input, [data-spell-pid]")) return;
      const M = motionLib();
      if (!M) return;
      M.animate([el.swatch, el.label], { scale: 0.985 }, softT);
    });
    tr.addEventListener("pointerup", () => {
      if (prefersReducedMotion()) return;
      const M = motionLib();
      if (!M) return;
      M.animate([el.swatch, el.label], { scale: 1 }, softT);
    });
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

  // Única forma de armar la página en la clave de caché: categoría:slug.
  // Guardar y buscar (preview y Hoja) usan este helper para acertar siempre.
  function proofPreviewPageKey(catCode, pageSlug) {
    return `${catCode}:${pageSlug}`;
  }

  function proofImageKey(templateId, pageKey, icc, original) {
    return JSON.stringify([templateId, pageKey, icc || null, !!original, sheetPriceRev]);
  }

  // Sin onlyPageKey: invalidación total. Con onlyPageKey: borra solo esa
  // página (normal y original) y re-clavea las demás a la nueva revisión,
  // así conservan su cache_hit. sheetPriceRev sube siempre, así el guard
  // reqRev === sheetPriceRev de api() bloquea los renders tardíos.
  function clearProofImageCache(onlyPageKey) {
    if (!onlyPageKey) {
      proofImageCache.clear();
      proofImageCacheChars = 0;
      lastSheetProofKey = "";
      sheetPriceRev += 1;
      return;
    }
    sheetPriceRev += 1;
    const targetPageKey = String(onlyPageKey);
    for (const [key, url] of Array.from(proofImageCache.entries())) {
      let parsed = null;
      try { parsed = JSON.parse(key); } catch (_) { parsed = null; }
      if (!Array.isArray(parsed) || parsed.length < 5) continue;
      if (String(parsed[1]) === targetPageKey) {
        proofImageCache.delete(key);
        proofImageCacheChars -= String(url || "").length;
      } else {
        parsed[parsed.length - 1] = sheetPriceRev;
        const newKey = JSON.stringify(parsed);
        if (newKey !== key) {
          proofImageCache.delete(key);
          if (proofImageCache.has(newKey)) {
            proofImageCacheChars -= String(proofImageCache.get(newKey) || "").length;
          }
          proofImageCache.set(newKey, url);
        }
      }
    }
    if (proofImageCacheChars < 0) proofImageCacheChars = 0;
    let parsedLast = null;
    try { parsedLast = JSON.parse(lastSheetProofKey || ""); } catch (_) { parsedLast = null; }
    if (Array.isArray(parsedLast) && parsedLast.length >= 3) {
      if (`${parsedLast[1]}:${parsedLast[2]}` === targetPageKey) {
        lastSheetProofKey = "";
      } else {
        parsedLast[parsedLast.length - 1] = sheetPriceRev;
        lastSheetProofKey = JSON.stringify(parsedLast);
      }
    } else {
      lastSheetProofKey = "";
    }
  }

  function invalidateProofImagePage(pageKey) {
    clearProofImageCache(pageKey || undefined);
  }

  function rememberProofImage(key, url) {
    if (!key || !url) return;
    if (proofImageCache.has(key)) {
      proofImageCacheChars -= String(proofImageCache.get(key) || "").length;
      proofImageCache.delete(key);
    }
    proofImageCache.set(key, url);
    proofImageCacheChars += String(url).length;
    while (proofImageCache.size > PROOF_IMAGE_CACHE_LIMIT
      || proofImageCacheChars > PROOF_IMAGE_CACHE_MAX_CHARS) {
      const oldest = proofImageCache.keys().next().value;
      if (oldest === undefined) break;
      proofImageCacheChars -= String(proofImageCache.get(oldest) || "").length;
      proofImageCache.delete(oldest);
    }
  }

  function cachedProofImage(key) {
    if (!proofImageCache.has(key)) return null;
    const url = proofImageCache.get(key);
    proofImageCache.delete(key);
    proofImageCache.set(key, url);
    return url;
  }

  async function api(method, ...args) {
    if (!hasBridge()) {
      return { ok: false, code: "no_bridge", error: "Sin conexión con la aplicación. Por ahora solo puedes revisar; los cambios no se guardarán." };
    }
    const fn = window.pywebview.api[method];
    if (typeof fn !== "function") {
      return { ok: false, code: "method_unavailable", error: "Esa acción no está disponible en esta versión de AutoCarta." };
    }
    // R1: se anota la revisión ANTES del await. Si en el camino hubo un
    // guardado (clearProofImageCache sube sheetPriceRev), la imagen que
    // llega tarde ya es vieja y no se guarda en la caché.
    const reqRev = sheetPriceRev;
    const hintedPageKey = (typeof proofPageHint !== "undefined" && proofPageHint) ? proofPageHint : null;
    if (typeof proofPageHint !== "undefined") proofPageHint = null;
    try {
      const res = await fn(...args);
      if (res && res.ok && PROOF_INVALIDATING_METHODS.has(method)) {
        let onlyPageKey = hintedPageKey;
        if (!onlyPageKey && (method === "edit_cell" || method === "save_portion_edit")
          && typeof state !== "undefined" && state && state.view === "preview"
          && state.activeCategory && state.activeCategory.code
          && state.activePage && state.activePage.slug) {
          onlyPageKey = proofPreviewPageKey(state.activeCategory.code, state.activePage.slug);
        }
        clearProofImageCache(onlyPageKey || undefined);
      }
      if (method === "render_preview" && res && res.ok && reqRev === sheetPriceRev) {
        const url = res.image_data_uri || res.data_uri;
        if (url) {
          rememberProofImage(
            proofImageKey(args[0], proofPreviewPageKey(args[1], args[2]), args[4], args[5] === true),
            url
          );
        }
      }
      return res;
    } catch (err) {
      console.error(`Error al ejecutar ${method}:`, err);
      return { ok: false, code: "bridge_error", error: "Algo salió mal al hacer eso. Inténtalo de nuevo y, si sigue, reinicia AutoCarta." };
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
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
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

  // ---------- Inicio · Proyectos Recientes (estilo Figma / Photoshop) ----------
  function formatRelativeTime(isoStr) {
    if (!isoStr) return "";
    const parsed = new Date(String(isoStr).replace(" ", "T"));
    if (Number.isNaN(parsed.getTime())) return "";
    const diffMs = Date.now() - parsed.getTime();
    const mins = Math.floor(diffMs / 60000);
    if (mins < 2) return "Ahora";
    if (mins < 60) return `Hace ${mins} min`;
    const hours = Math.floor(mins / 60);
    if (hours < 24) return `Hace ${hours} h`;
    const days = Math.floor(hours / 24);
    if (days === 1) return "Ayer";
    if (days < 7) return `Hace ${days} días`;
    return parsed.toLocaleDateString("es-MX", { day: "numeric", month: "short" });
  }

  function applyAppView(nextView) {
    state.view = nextView;
    document.body.dataset.view = nextView;
    if (nextView !== "preview") {
      proofSeq += 1;
      if ($("previewLoader")) $("previewLoader").hidden = true;
    }
    if ($("homeWorkspace")) $("homeWorkspace").hidden = nextView !== "home";
    if ($("previewWorkspace")) $("previewWorkspace").hidden = nextView !== "preview";
    if ($("sheetWorkspace")) $("sheetWorkspace").hidden = nextView !== "sheet";
    document.querySelectorAll("[data-switch-view]").forEach((b) => {
      const active = b.dataset.switchView === nextView;
      b.classList.toggle("is-active", active);
      b.setAttribute("aria-selected", active ? "true" : "false");
    });
    if (nextView === "preview" || nextView === "sheet") {
      requestAnimationFrame(() => {
        syncLiquidPillTabs(true);
        requestAnimationFrame(() => {
          syncLiquidMenuTabs(false);
        });
      });
    }
  }

  async function switchView(nextView, opts = {}) {
    if (!["preview", "sheet"].includes(nextView) || nextView === state.view) return;
    const dir = nextView === "sheet" ? 1 : -1;
    if (typeof clearAuditHighlight === "function") clearAuditHighlight();
    exitLinksMode();
    applyAppView(nextView);
    triggerDirectionalSlide(nextView === "sheet" ? $("sheetWorkspace") : $("previewWorkspace"), dir);
    if (opts.skipRender) {
      scheduleUiStateSave();
      return;
    }
    if (nextView === "sheet") {
      await loadMultiCategorySheet();
      scheduleSheetProof(140);
    } else {
      // Incidencia B: si la hoja editó precios, la lista lateral puede ir
      // vieja; se recarga desde el backend ANTES de pintarla.
      if (typeof reloadPreviewRowsIfDirty === "function") await reloadPreviewRowsIfDirty();
      renderPreviewTable();
      await renderLiveProof();
    }
    scheduleUiStateSave();
  }

  function openNewProjectWizard() {
    openImportWizard();
  }

  async function openProjectArchive() {
    const p = await withNativePicker("pick_project_file");
    if (!p || !p.ok || !p.path) return;
    const res = await api("import_project_file", p.path);
    if (!res || !res.ok) {
      toast((res && res.error) || "No se pudo abrir el proyecto", true);
      return;
    }
    showCenterSuccess("Proyecto cargado");
    await loadBootstrap({ openEditor: true });
    if (res.brand_code) await selectBrand(res.brand_code, true);
    if (Array.isArray(res.unlinked_masters) && res.unlinked_masters.length) {
      notifyUnlinkedMasters(res.unlinked_masters.length);
    }
  }

  async function exportProjectArchive(brandCode, brandName) {
    if (!brandCode) {
      toast("Selecciona una marca primero", true);
      return;
    }
    const suggested = `${brandName || brandCode}.autocarta`;
    const p = await withNativePicker("pick_save_project_file", suggested);
    if (!p || !p.ok || !p.path) return;
    const res = await api("export_project_file", brandCode, p.path);
    if (res && res.ok) toast("Proyecto guardado (.autocarta)");
    else toast((res && res.error) || "No se pudo guardar el proyecto", true);
  }

  async function requestDeleteHomeProject(btn, proj) {
    if (!btn.classList.contains("is-armed")) {
      btn.classList.add("is-armed");
      clearTimeout(btn._armTimer);
      btn._armTimer = setTimeout(() => btn.classList.remove("is-armed"), 4000);
      return;
    }
    btn.classList.remove("is-armed");
    clearTimeout(btn._armTimer);
    const res = await api("delete_brand", proj.brand_code);
    if (!res || !res.ok) {
      toast((res && res.error) || "No se pudo eliminar el proyecto", true);
      return;
    }
    toast("Proyecto eliminado");
    await loadBootstrap();
    await enterHomeView(true);
  }

  function renderHomeProjects(animate = true) {
    const grid = $("homeRecentGrid");
    if (!grid) return;
    grid.innerHTML = "";

    const chk = $("chkSkipHome");
    if (chk) chk.checked = !!state.skipHomeOnStart;

    const showAllBtn = $("btnHomeShowAll");
    if (showAllBtn) {
      const hasMore = (state.totalBrands || state.brands.length) > 5;
      showAllBtn.hidden = !hasMore;
      showAllBtn.textContent = state.homeShowingAll
        ? "Mostrar 5 recientes"
        : `Ver todos (${state.totalBrands || state.brands.length})`;
    }

    const projects = state.recentProjects || [];
    if (!projects.length) {
      grid.innerHTML = `<div class="home-empty-recents">Aún no hay proyectos guardados. Usa el botón de arriba para importar tu primera carta.</div>`;
      return;
    }
    for (const proj of projects) {
      const wrap = document.createElement("div");
      wrap.className = "home-project-wrap";

      const card = document.createElement("button");
      card.type = "button";
      card.className = "home-project-card";
      card.dataset.brandCode = proj.brand_code;

      const tplLabel = `${proj.template_count || 0} ${(proj.template_count || 0) === 1 ? "carta" : "cartas"}`;
      const pagesLabel = proj.page_count ? `· ${proj.page_count} págs` : "";
      const prodLabel = `· ${proj.product_count || 0} platillos`;
      const badgeLabel = proj.menus && proj.menus.length
        ? `${proj.menus.length} ${proj.menus.length === 1 ? "menú" : "menús"}`
        : tplLabel;
      const monoCode = String(proj.brand_code || proj.brand_name || "AC").slice(0, 4).toUpperCase();
      const cats = Array.isArray(proj.categories) ? proj.categories.slice(0, 3) : [];
      const relTime = formatRelativeTime(proj.opened_at);

      card.innerHTML = `
        <div class="home-card-thumb">
          ${proj.thumb_data_uri
            ? `<img class="home-thumb-paper" src="${proj.thumb_data_uri}" alt="Vista previa de ${escapeHtml(proj.brand_name)}" />`
            : `<div class="home-thumb-monogram"><strong>${escapeHtml(monoCode)}</strong><span>Sin vista previa</span></div>`
          }
          <span class="home-card-badge">${escapeHtml(badgeLabel)}</span>
        </div>
        <div class="home-card-body">
          <div class="home-card-top">
            <h2 class="home-card-title">${escapeHtml(proj.brand_name)}</h2>
            ${relTime ? `<span class="home-card-time">${escapeHtml(relTime)}</span>` : ""}
          </div>
          <div class="home-card-meta">
            <span>${escapeHtml(`${tplLabel} ${pagesLabel} ${prodLabel}`.replace(/\s+/g, " ").trim())}</span>
          </div>
          <div class="home-card-chips">
            ${cats.map((c) => `<span class="home-cat-chip">${escapeHtml(c.name || c.code)}</span>`).join("")}
            <span class="home-open-cue">Abrir →</span>
          </div>
        </div>
      `;

      card.addEventListener("click", () => openProjectFromHome(proj));

      const archiveBtn = document.createElement("button");
      archiveBtn.type = "button";
      archiveBtn.className = "home-card-archive";
      archiveBtn.title = "Guardar proyecto (.autocarta)";
      archiveBtn.setAttribute("aria-label", `Guardar proyecto ${proj.brand_name || proj.brand_code} (.autocarta)`);
      archiveBtn.innerHTML = `<svg viewBox="0 0 16 16" fill="none"><path d="M8 2.5V10.5M8 10.5L4.8 7.3M8 10.5L11.2 7.3M2.5 11.5V12.8C2.5 13.4 3 13.8 3.6 13.8H12.4C13 13.8 13.5 13.4 13.5 12.8V11.5" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round"/></svg>`;
      archiveBtn.addEventListener("click", (ev) => {
        ev.stopPropagation();
        exportProjectArchive(proj.brand_code, proj.brand_name);
      });

      const deleteBtn = document.createElement("button");
      deleteBtn.type = "button";
      deleteBtn.className = "home-card-delete";
      deleteBtn.title = "Eliminar proyecto";
      deleteBtn.setAttribute("aria-label", `Eliminar proyecto ${proj.brand_name || proj.brand_code}`);
      deleteBtn.innerHTML = `<svg viewBox="0 0 16 16" fill="none" aria-hidden="true"><path d="M3.5 4.5h9M6 4.5V3.3h4v1.2M4.6 4.5l.5 8.2c0 .5.4.8.9.8h3.9c.5 0 .9-.3.9-.8l.5-8.2" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round"/></svg><span class="del-label">¿Eliminar?</span>`;
      deleteBtn.addEventListener("click", (ev) => {
        ev.stopPropagation();
        requestDeleteHomeProject(deleteBtn, proj);
      });

      const M = motionLib();
      if (M && !prefersReducedMotion()) {
        card.addEventListener("pointerenter", () => {
          M.animate(card, { y: -4 }, { type: "spring", stiffness: 460, damping: 26 });
        });
        card.addEventListener("pointerleave", () => {
          M.animate(card, { y: 0, scale: 1 }, { type: "spring", stiffness: 460, damping: 26 });
        });
        card.addEventListener("pointerdown", () => {
          M.animate(card, { scale: 0.985 }, { type: "spring", stiffness: 520, damping: 30 });
        });
        card.addEventListener("pointerup", () => {
          M.animate(card, { scale: 1 }, { type: "spring", stiffness: 520, damping: 30 });
        });
      }
      grid.appendChild(wrap);
      wrap.appendChild(card);
      wrap.appendChild(archiveBtn);
      wrap.appendChild(deleteBtn);
    }

    if (animate && !prefersReducedMotion()) {
      const M = motionLib();
      const cards = Array.from(grid.children);
      if (M && cards.length) {
        const delayFn = typeof M.stagger === "function" ? M.stagger(0.055, { startDelay: 0.02 }) : 0;
        M.animate(
          cards,
          { opacity: [0, 1], y: [14, 0], scale: [0.97, 1] },
          { type: "spring", stiffness: 320, damping: 26, delay: delayFn }
        );
      }
    }
  }

  async function enterHomeView(refresh = true) {
    exitLinksMode();
    applyAppView("home");
    if (refresh && hasBridge()) {
      const seq = nextPanelSeq("homeProjects");
      const limit = state.homeShowingAll ? 50 : 5;
      const res = await api("list_recent_projects", limit);
      if (!isPanelSeqCurrent("homeProjects", seq)) return;
      if (res && res.ok) {
        state.recentProjects = res.projects || [];
        state.totalBrands = res.total_brands ?? state.brands.length;
      }
    }
    renderHomeProjects(true);
  }

  async function openProjectFromHome(proj) {
    if (!proj || !proj.brand_code) return;
    applyAppView("preview");
    try {
      await selectBrand(proj.brand_code, true);

      let contextChanged = false;
      if (proj.last_category) {
        const cat = state.categories.find((c) => String(c.code).toLowerCase() === String(proj.last_category).toLowerCase());
        if (cat && (!state.activeCategory || state.activeCategory.code !== cat.code)) {
          state.activeCategory = cat;
          renderCategoryPills();
          if ($("expCategorySelect")) $("expCategorySelect").value = cat.code;
          contextChanged = true;
        }
      }
      if (proj.last_menu) {
        const m = state.menus.find((x) => String(x).toLowerCase() === String(proj.last_menu).toLowerCase());
        if (m && state.activeMenu !== m) {
          state.activeMenu = m;
          renderMenuPills(false);
          contextChanged = true;
        }
      }
      if (contextChanged) await refreshActiveContext();

      if (proj.last_page_slug) {
        const page = state.pages.find((p) => p.slug === proj.last_page_slug);
        if (page) {
          state.activePage = page;
          if (page.template_id) {
            state.activeTemplate = state.templates.find((t) => t.id === page.template_id) || state.activeTemplate;
          }
          renderPagePaginator();
          renderPreviewTable();
          await renderLiveProof();
        }
      }

      requestAnimationFrame(() => {
        syncLiquidPillTabs(false);
        syncLiquidMenuTabs(false);
      });
      const M = motionLib();
      if (M && !prefersReducedMotion() && $("previewWorkspace")) {
        M.animate(
          $("previewWorkspace"),
          { opacity: [0.35, 1], y: [8, 0] },
          { type: "spring", visualDuration: 0.34, bounce: 0 }
        );
      }
      scheduleUiStateSave();
    } catch (err) {
      console.error("Error abriendo proyecto desde Inicio:", err);
      if ($("previewLoader")) $("previewLoader").hidden = true;
      const heading = $("activePageHeading");
      if (heading && /Iniciando/i.test(heading.textContent || "")) {
        heading.textContent = "Error al abrir la carta";
      }
      toast(`No se pudo abrir el proyecto: ${err && err.message ? err.message : err}`, true, "open_project_err");
    }
  }

  // ---------- Bootstrap ----------
  function syncRenderEngineUi(info) {
    if (!info) return;
    const select = $("renderEngineSelect");
    const status = $("renderEngineStatus");
    const mode = info.engine || info.active_engine || info.render_engine || info.mode || "auto";
    if (select && ["auto", "photoshop", "native"].includes(mode)) select.value = mode;
    if (!status) return;
    if (info.photoshop_available) {
      const detail = info.photoshop_path || info.photoshop_version || info.photoshop || "";
      status.textContent = mode === "native"
        ? "Respaldo sin Photoshop seleccionado (aunque Photoshop está disponible)."
        : (detail ? `Photoshop detectado: ${detail}` : "Photoshop detectado: listo para usar.");
    } else {
      status.textContent = "Photoshop no detectado — se usará el respaldo nativo (aproximado). Si tienes Photoshop portátil, ubícalo abajo.";
    }
  }

  async function loadBootstrap(opts = {}) {
    invalidateContextPanels();
    const seq = ++bootstrapSeq;
    const res = await api("get_bootstrap");
    if (seq !== bootstrapSeq) return;
    if (!res.ok) {
      toast(res.error || "No se pudo cargar el espacio de trabajo", true);
      return;
    }
    state.bootstrap = res;
    const appVersion = res.app_version || res.version;
    if (appVersion) {
      const badge = $("appVersionBadge");
      if (badge) {
        badge.textContent = `v${appVersion}`;
        badge.title = `Versión instalada de AutoCarta: v${appVersion}`;
      }
      document.title = `AutoCarta v${appVersion}`;
    }
    if (res.archive_opened && Array.isArray(res.archive_opened.unlinked_masters)
        && res.archive_opened.unlinked_masters.length) {
      notifyUnlinkedMasters(res.archive_opened.unlinked_masters.length);
    }
    applyBranding(res.branding);

    state.brands = res.brands || [];
    state.templates = res.templates || [];
    state.iccProfiles = res.icc_profiles || [];
    state.menusByBrand = res.menus_by_brand || {};
    state.menus = res.menus && res.menus.length ? res.menus : ["desayunos", "comidas", "bebidas"];
    state.recentProjects = Array.isArray(res.recent_projects) ? res.recent_projects : [];
    state.totalBrands = res.total_brands ?? state.brands.length;
    if (Array.isArray(res.pending_art_ops)) {
      syncPendingArtOpsFromBootstrap(res.pending_art_ops);
      syncExportTextFixesNote();
      renderAuditBadges();
    }

    renderDoctorBadge(res.doctor);
    if (res.render_engine) syncRenderEngineUi(res.render_engine);
    else syncRenderEngineUi({ photoshop_available: res.photoshop_available });
    applyLicenseState(res.license);
    renderIccDropdowns();
    renderBrandSelect();
    populateDesignDefaults();

    const uiState = res.ui_state && typeof res.ui_state === "object" ? res.ui_state : {};
    if (res.initial_brand_code) uiState.brand_code = res.initial_brand_code;
    state.skipHomeOnStart = !!uiState.skip_home_on_start;
    if (uiState.preview_split_pct !== undefined && uiState.preview_split_pct !== null) {
      applyPreviewSplit(uiState.preview_split_pct, false);
    }

    const isInitial = !state.hasCompletedInitialBoot;
    state.hasCompletedInitialBoot = true;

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
      if (isInitial && !opts.openEditor) {
        applyAppView("home");
        renderHomeProjects(true);
      }
      return;
    }

    // Al iniciar el programa (estilo Figma/Photoshop): muestra tus 5 proyectos recientes salvo preferencia explícita
    if (isInitial && !opts.openEditor && !state.skipHomeOnStart && !res.open_editor) {
      applyAppView("home");
      renderHomeProjects(true);
      renderManageList();
      return;
    }

    if (opts.openEditor || state.view === "home") {
      applyAppView("preview");
    }
    const targetBrand = state.brands.find((b) => b.code === uiState.brand_code) || firstBrand;
    await selectBrand(targetBrand.code, true);
    if (seq !== bootstrapSeq) return;
    await applyRestoredUiState(uiState);
    if (seq !== bootstrapSeq) return;
    requestAnimationFrame(() => {
      syncLiquidPillTabs(false);
      syncLiquidMenuTabs(false);
    });
    renderManageList();
  }

  async function applyRestoredUiState(ui) {
    if (!ui || typeof ui !== "object") return;
    let contextChanged = false;

    if (ui.preview_split_pct !== undefined && ui.preview_split_pct !== null) {
      applyPreviewSplit(ui.preview_split_pct, false);
    }

    if (ui.category_code) {
      const cat = state.categories.find((c) => c.code === ui.category_code);
      if (cat) {
        state.activeCategory = cat;
        renderCategoryPills();
        $("expCategorySelect").value = cat.code;
        contextChanged = true;
      }
    }
    if (ui.menu) {
      const menu = state.menus.find((m) => String(m).toLowerCase() === String(ui.menu).toLowerCase());
      if (menu) {
        state.activeMenu = menu;
        renderMenuPills();
        contextChanged = true;
      }
    }
    if (ui.icc_profile) {
      const known = state.iccProfiles.some((p) => (p.name || p.id || p) === ui.icc_profile);
      if (known) {
        state.activeIcc = ui.icc_profile;
        if ($("iccSelect")) $("iccSelect").value = state.activeIcc;
        if ($("expIccSelect")) $("expIccSelect").value = state.activeIcc;
        updateIccPickerSelection();
        contextChanged = true;
      }
    }
    if (contextChanged) {
      invalidateContextPanels();
      reconcileTemplateContext(true);
      renderCategoryPills();
      renderExportCategoryOptions();
      renderMenuPills();
      await refreshActiveContext();
    }

    if (ui.page_slug) {
      const page = state.pages.find((p) => p.slug === ui.page_slug);
      if (page) {
        state.activePage = page;
        if (page.template_id) {
          state.activeTemplate = state.templates.find((t) => t.id === page.template_id) || state.activeTemplate;
        }
        renderPagePaginator();
        renderPreviewTable();
        await renderLiveProof();
      }
    }

    if (ui.view === "sheet" && state.view !== "sheet") {
      const sheetBtn = document.querySelector('[data-switch-view="sheet"]');
      if (sheetBtn) sheetBtn.click();
    }
    scheduleUiStateSave();
  }

  function renderDoctorBadge(doc) {
    const pairs = [
      { dot: $("doctorDot"), lbl: $("doctorLabel"), btn: $("btnDoctorStatus") },
      { dot: $("doctorDotHome"), lbl: $("doctorLabelHome"), btn: $("btnDoctorHome") },
    ];
    if (!doc) return;
    for (const { dot, lbl, btn } of pairs) {
      if (!dot || !lbl) continue;
      dot.classList.remove("is-warn", "is-err");
      if (btn) btn.classList.remove("has-alert");
      if (doc.ok && !(doc.warnings && doc.warnings.length)) {
        lbl.textContent = "Diagnóstico";
      } else if (doc.ok) {
        dot.classList.add("is-warn");
        lbl.textContent = `${doc.warnings.length} ${doc.warnings.length === 1 ? "aviso" : "avisos"}`;
      } else {
        dot.classList.add("is-err");
        if (btn) btn.classList.add("has-alert");
        lbl.textContent = "Revisar";
      }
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

  // ---------- Detector visual de desbordamiento tipográfico ----------
  function overflowBadgeHtml(ppid) {
    const item = state.overflowFlags[ppid];
    if (!item) return "";
    const isErr = String(item.severity || "").toLowerCase() === "error";
    const reason = item.reason || "Posible desbordamiento tipográfico";
    return `<span class="overflow-badge ${isErr ? "is-err" : "is-warn"}" title="${escapeHtml(reason)}">Desborde</span>`;
  }

  function overflowBadgeElement(item) {
    const isErr = String(item.severity || "").toLowerCase() === "error";
    const badge = document.createElement("span");
    badge.className = `overflow-badge ${isErr ? "is-err" : "is-warn"}`;
    badge.title = item.reason || "Posible desbordamiento tipográfico";
    badge.textContent = "Desborde";
    return badge;
  }

  function applyOverflowFlagsInPlace() {
    if (state.view === "preview") {
      document.querySelectorAll("#previewTableBody tr[data-pid]").forEach((tr) => {
        const row = state.previewRows.find((entry) => String(entry.product_id) === String(tr.dataset.pid));
        const line = tr.querySelector(".dish-line");
        if (!row || !line) return;
        line.querySelectorAll(".overflow-badge").forEach((badge) => badge.remove());
        const item = state.overflowFlags[row.product_price_id];
        if (item) line.appendChild(overflowBadgeElement(item));
      });
      return;
    }
    document.querySelectorAll("#sheetTableBody tr[data-pid]").forEach((tr) => {
      const row = state.sheetRows.find((entry) => String(entry.product_id) === String(tr.dataset.pid));
      if (!row) return;
      const flex = tr.querySelector(".dish-flex-row");
      if (flex) {
        flex.querySelectorAll(".overflow-badge").forEach((badge) => badge.remove());
        const flagged = state.categories
          .map((cat) => row.pricesByCat[cat.code])
          .find((entry) => entry && state.overflowFlags[entry.product_price_id]);
        if (flagged) flex.appendChild(overflowBadgeElement(state.overflowFlags[flagged.product_price_id]));
      }
      tr.querySelectorAll("td.cell-editable[data-ppid]").forEach((td) => {
        td.classList.toggle("has-overflow", !!state.overflowFlags[td.dataset.ppid]);
      });
    });
  }

  function loadOverflowFlags() {
    const seq = ++overflowSeq;
    clearTimeout(overflowTimer);
    overflowTimer = null;
    if (!state.activeBrand || !state.activeCategory) {
      state.overflowFlags = {};
      applyOverflowFlagsInPlace();
      return;
    }
    const brandCode = state.activeBrand.code;
    const categoryCode = state.activeCategory.code;
    const menu = state.activeMenu;
    overflowTimer = setTimeout(async () => {
      overflowTimer = null;
      try {
        const res = await api("check_price_overflows", brandCode, categoryCode, menu);
        if (seq !== overflowSeq || !state.activeBrand || !state.activeCategory
          || state.activeBrand.code !== brandCode
          || state.activeCategory.code !== categoryCode || state.activeMenu !== menu) return;
        state.overflowFlags = res && res.ok ? (res.by_product_price_id || {}) : {};
        const active = document.activeElement;
        if (active && (active.classList.contains("price-input") || active.classList.contains("sheet-inline-input"))) return;
        applyOverflowFlagsInPlace();
      } catch (_) {
        if (seq !== overflowSeq) return;
        state.overflowFlags = {};
        applyOverflowFlagsInPlace();
      }
    }, 120);
  }

  function shortIccLabel(name) {
    return String(name || "").replace(/\s*\(ISO [^)]+\)/i, "").trim();
  }

  function renderIccDropdowns() {
    const source = state.iccProfiles.length
      ? state.iccProfiles
      : [{ name: "Coated FOGRA39" }, { name: "GRACoL 2006 Coated1" }, { name: "US Web Coated (SWOP) v2" }, { name: "PSO Coated v3 (FOGRA51)" }, { name: "Japan Web Coated (Ad)" }];
    const profiles = source.map((p) => {
      if (typeof p === "string") return { value: p, label: p };
      const value = p.name || p.id || String(p);
      return { value, label: p.label || value };
    });

    for (const selectId of ["iccSelect", "expIccSelect"]) {
      const sel = $(selectId);
      sel.innerHTML = "";
      for (const profile of profiles) {
        const opt = document.createElement("option");
        opt.value = profile.value;
        opt.textContent = shortIccLabel(profile.label);
        if (opt.value === state.activeIcc) opt.selected = true;
        sel.appendChild(opt);
      }
      if (profiles.length && !profiles.some((p) => p.value === state.activeIcc)) {
        state.activeIcc = profiles[0].value;
        sel.value = state.activeIcc;
      }
    }
    renderIccPicker(profiles);
  }

  function renderIccPicker(profiles) {
    const pop = $("iccPickerPop");
    if (!pop) return;
    const active = String(state.activeIcc || "");
    pop.innerHTML = (profiles || []).map((profile) => {
      const isActive = profile.value === active;
      return `<button type="button" class="icc-picker-opt${isActive ? " is-active" : ""}" role="option" data-icc-value="${escapeHtml(profile.value)}" aria-selected="${isActive ? "true" : "false"}">
        <span>${escapeHtml(shortIccLabel(profile.label || profile.value))}</span>
        <svg class="icc-picker-check" viewBox="0 0 16 16" fill="none" aria-hidden="true"><path d="M3.5 8.5L6.5 11.5L12.5 4.5" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/></svg>
      </button>`;
    }).join("");
    updateIccPickerSelection();
  }

  function updateIccPickerSelection() {
    const pop = $("iccPickerPop");
    if (!pop) return;
    const active = String(state.activeIcc || "");
    let activeLabel = "";
    pop.querySelectorAll("[data-icc-value]").forEach((btn) => {
      const isActive = btn.dataset.iccValue === active;
      btn.classList.toggle("is-active", isActive);
      btn.setAttribute("aria-selected", isActive ? "true" : "false");
      if (isActive) {
        const text = btn.querySelector("span");
        if (text) activeLabel = text.textContent;
      }
    });
    if ($("iccPickerLabel")) {
      $("iccPickerLabel").textContent = activeLabel || shortIccLabel(active) || "Coated FOGRA39";
    }
  }

  function openIccPicker() {
    const pop = $("iccPickerPop");
    const btn = $("btnIccPicker");
    if (!pop || !btn) return;
    pop.hidden = false;
    btn.setAttribute("aria-expanded", "true");
    const M = motionLib();
    if (M && !prefersReducedMotion()) {
      M.animate(
        pop,
        { opacity: [0, 1], y: [-6, 0], scale: [0.98, 1] },
        { type: "spring", visualDuration: 0.24, bounce: 0 }
      );
    }
  }

  function closeIccPicker() {
    const pop = $("iccPickerPop");
    if (!pop) return;
    pop.hidden = true;
    if ($("btnIccPicker")) $("btnIccPicker").setAttribute("aria-expanded", "false");
  }

  function toggleIccPicker() {
    const pop = $("iccPickerPop");
    if (!pop) return;
    if (pop.hidden) openIccPicker();
    else closeIccPicker();
  }

  function selectIccProfile(value) {
    closeIccPicker();
    const sel = $("iccSelect");
    if (!sel) return;
    sel.value = value;
    sel.dispatchEvent(new Event("change", { bubbles: true }));
    updateIccPickerSelection();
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
  const MENU_LABELS = {
    desayunos: "Desayunos", comidas: "Comidas", bebidas: "Bebidas",
    cenas: "Cenas", postres: "Postres", cocteleria: "Coctelería",
    vinos: "Vinos", kids: "Kids", general: "General",
  };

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

  function prettyMenu(menu) {
    const key = String(menu || "").toLowerCase();
    if (!key) return "General";
    return MENU_LABELS[key] || key.charAt(0).toUpperCase() + key.slice(1);
  }

  function priceLabelText(label) {
    const text = String(label || "").trim();
    if (!text || text === "default") return "";
    return text.charAt(0).toUpperCase() + text.slice(1);
  }

  // ---------- Persistencia del último estado de trabajo ----------
  function currentUiState() {
    return {
      brand_code: state.activeBrand ? state.activeBrand.code : null,
      category_code: state.activeCategory ? state.activeCategory.code : null,
      menu: state.activeMenu || null,
      template_id: state.activeTemplate ? state.activeTemplate.id : null,
      page_slug: state.activePage ? state.activePage.slug : null,
      icc_profile: state.activeIcc || null,
      view: state.view === "home" ? "preview" : state.view,
      preview_split_pct: state.previewSplitPct,
      skip_home_on_start: state.skipHomeOnStart,
    };
  }

  function scheduleUiStateSave() {
    clearTimeout(uiStateTimer);
    uiStateTimer = setTimeout(() => {
      const patch = currentUiState();
      if (patch.brand_code || patch.preview_split_pct !== undefined) api("save_ui_state", patch);
    }, 250);
  }

  // ---------- Brand / Category / Menu Selection ----------
  async function selectBrand(brandCode, preserveMenu = false) {
    exitLinksMode();
    const brand = state.brands.find((b) => b.code === brandCode) || state.brands[0];
    if (!brand) return;
    invalidateContextPanels();
    const previousCategoryCode = state.activeCategory && state.activeCategory.code;
    state.activeBrand = brand;
    $("brandSelect").value = brand.code;

    // SOLO categorías de esta marca (nunca mezclar categorías de otra marca)
    const byBrand = (state.bootstrap && state.bootstrap.categories_by_brand) || {};
    state.categories = byBrand[String(brand.id)] || [];
    state.activeCategory = state.categories.find((cat) => cat.code === previousCategoryCode)
      || state.categories[0] || null;

    renderCategoryPills();
    renderExportCategoryOptions();

    // Menús reales de esta marca en orden natural (Desayunos → Comidas → Bebidas)
    const brandTemplates = state.templates.filter((t) => t.brand_id === brand.id);
    const tplMenus = [...new Set(brandTemplates.map((t) => t.menu_type).filter(Boolean))];
    const brandMenus = (state.menusByBrand && state.menusByBrand[String(brand.id)]) || [];
    const menus = sortMenus(brandMenus.length ? brandMenus : (tplMenus.length ? tplMenus : state.menus));
    state.menus = menus;

    if (!preserveMenu || !menus.includes(state.activeMenu)) {
      state.activeMenu = menus[0] || "desayunos";
    }
    reconcileTemplateContext(true);
    renderMenuPills();
    populateDesignDefaults();
    renderManageList();
    await refreshActiveContext();
    scheduleUiStateSave();
  }

  function renderCategoryPills() {
    const unifyBtn = $("btnOpenUnifyVariants");
    if (unifyBtn) unifyBtn.hidden = state.categories.length < 2;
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
    const addBtn = document.createElement("button");
    addBtn.type = "button";
    addBtn.id = "btnAddVariant";
    addBtn.className = "cat-pill cat-add-btn";
    addBtn.textContent = "+";
    addBtn.title = "Agregar sucursal, canal o temporada (ej. Uber Eats +25%, Temporada Alta)";
    addBtn.setAttribute("aria-label", "Agregar tarifa, sucursal o canal");
    addBtn.addEventListener("click", openVariantModal);
    nav.appendChild(addBtn);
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

  function renderMenuPills(animate = false) {
    const nav = $("menuPills");
    const sig = state.menus.join("|");
    nav.classList.toggle("is-empty", !state.menus.length);
    nav.classList.toggle("is-single", state.menus.length <= 1);

    if (!state.menus.length) {
      nav.innerHTML = "";
      lastMenuKeysSig = "";
      liquidState.menu.x = null;
      nav.classList.remove("has-liquid-ready");
    } else if (sig !== lastMenuKeysSig || !nav.querySelector(".liquid-folder-row")) {
      lastMenuKeysSig = sig;
      liquidState.menu.x = null;
      nav.classList.remove("has-liquid-ready");
      nav.innerHTML = `
        <div class="liquid-folder-strip" aria-hidden="true"></div>
        <span class="menu-tab-indicator" aria-hidden="true"></span>
        <span class="liquid-folder-underline" aria-hidden="true"></span>
        <div class="liquid-folder-row" role="tablist" aria-label="Menús de la marca"></div>
      `;
      const row = nav.querySelector(".liquid-folder-row");
      state.menus.forEach((m, idx) => {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.setAttribute("role", "tab");
        const isActive = state.activeMenu === m;
        btn.className = "menu-pill" + (isActive ? " is-active" : "");
        btn.dataset.menuKey = m;
        btn.setAttribute("aria-selected", isActive ? "true" : "false");
        btn.textContent = prettyMenu(m);
        btn.addEventListener("click", () => selectMenu(m));
        btn.addEventListener("keydown", (e) => {
          if (e.key !== "ArrowRight" && e.key !== "ArrowLeft") return;
          e.preventDefault();
          const step = e.key === "ArrowRight" ? 1 : -1;
          const nextIdx = (idx + step + state.menus.length) % state.menus.length;
          const nextMenu = state.menus[nextIdx];
          selectMenu(nextMenu);
          const nextBtn = row.querySelectorAll(".menu-pill")[nextIdx];
          if (nextBtn) nextBtn.focus();
        });
        row.appendChild(btn);
      });
      requestAnimationFrame(() => syncLiquidMenuTabs(false));
    } else {
      nav.querySelectorAll(".menu-pill").forEach((btn) => {
        const isActive = btn.dataset.menuKey === state.activeMenu;
        btn.classList.toggle("is-active", isActive);
        btn.setAttribute("aria-selected", isActive ? "true" : "false");
      });
      syncLiquidMenuTabs(animate);
    }

    $("expActiveMenuName").textContent = prettyMenu(state.activeMenu);
    const allLabel = $("expAllMenusLabel");
    if (allLabel) {
      allLabel.textContent = state.menus.map(prettyMenu).join(", ") || "todos los menús";
    }
  }

  function pageNumberFromName(value) {
    const match = String(value || "").match(/\d+/);
    return match ? Number(match[0]) : null;
  }

  function normalizedPageName(value) {
    return String(value || "").trim().toLowerCase().replace(/\s+/g, " ");
  }

  function emptyMenuMessage() {
    const menu = prettyMenu(state.activeMenu);
    const cat = state.activeCategory ? (state.activeCategory.name || state.activeCategory.code) : "esta marca";
    return `No hay carta de ${menu} importada para ${cat}`;
  }

  async function selectCategory(catCode) {
    exitLinksMode();
    const cat = state.categories.find((c) => c.code === catCode);
    if (!cat) return;
    invalidateContextPanels();
    const seq = nextPanelSeq("category");
    const previousPageNum = pageNumberFromName(state.activePage && (state.activePage.name || state.activePage.slug));
    state.activeCategory = cat;
    renderCategoryPills();
    $("expCategorySelect").value = cat.code;

    let rowsRes = await api("list_sheet_rows", state.activeBrand.code, cat.code, state.activeMenu, null, null);
    if (!isPanelSeqCurrent("category", seq)) return;
    const hasRows = !!(rowsRes.ok && Array.isArray(rowsRes.rows) && rowsRes.rows.length);
    if (!pickTemplatesForContext(state.activeMenu, cat).length && !hasRows) {
      const variantTpls = state.templates.filter((t) => t.brand_id === state.activeBrand.id
        && (t.variant_id === cat.id || t.variant_id === null || t.variant_id === undefined));
      const nextMenu = sortMenus([...new Set(variantTpls.map((t) => t.menu_type).filter(Boolean))])[0];
      if (nextMenu && String(nextMenu).toLowerCase() !== String(state.activeMenu || "").toLowerCase()) {
        state.activeMenu = state.menus.find((m) => String(m).toLowerCase() === String(nextMenu).toLowerCase()) || nextMenu;
        renderMenuPills(true);
        rowsRes = null;
      }
    }

    await refreshActiveContext({ rowsRes, preservePageNum: previousPageNum });
    if (!isPanelSeqCurrent("category", seq)) return;
    scheduleUiStateSave();
  }

  async function selectMenu(menu) {
    if (menu === state.activeMenu) return;
    exitLinksMode();
    invalidateContextPanels();
    const seq = nextPanelSeq("menu");
    const prevIdx = state.menus.indexOf(state.activeMenu);
    const nextIdx = state.menus.indexOf(menu);
    pendingMenuDir = prevIdx >= 0 && nextIdx >= 0 ? (nextIdx > prevIdx ? 1 : -1) : 0;
    state.activeMenu = menu;
    renderMenuPills(true);
    await refreshActiveContext();
    if (!isPanelSeqCurrent("menu", seq)) return;
    if (pendingMenuDir) {
      if (state.view === "sheet") {
        triggerDirectionalSlide($("sheetTableBody"), pendingMenuDir);
      }
      pendingMenuDir = 0;
    }
    scheduleUiStateSave();
  }

  function templatesForCategory(cat, brand = state.activeBrand) {
    if (!brand) return [];
    const brandTpls = state.templates.filter((t) => t.brand_id === brand.id);
    if (!cat || cat.id == null) return brandTpls;
    const hasVariantScoped = brandTpls.some((t) => t.variant_id !== null && t.variant_id !== undefined);
    return hasVariantScoped
      ? brandTpls.filter((t) => t.variant_id === cat.id || t.variant_id === null || t.variant_id === undefined)
      : brandTpls;
  }

  function reconcileTemplateContext(preserveMenu = false) {
    if (!state.activeBrand || !state.categories.length) return false;
    let changed = false;
    if (!templatesForCategory(state.activeCategory).length) {
      const currentCode = state.activeCategory && state.activeCategory.code;
      const nextCat = state.categories.find((cat) => cat.code === currentCode
        && templatesForCategory(cat).length)
        || state.categories.find((cat) => templatesForCategory(cat).length)
        || state.categories[0] || null;
      if (nextCat !== state.activeCategory) {
        state.activeCategory = nextCat;
        changed = true;
      }
    }
    const categoryTpls = templatesForCategory(state.activeCategory);
    const templateMenus = sortMenus([...new Set(categoryTpls.map((t) => t.menu_type).filter(Boolean))]);
    const currentMenu = state.activeMenu;
    const keepMenu = preserveMenu && state.menus.includes(currentMenu)
      && (!categoryTpls.length || categoryTpls.some((t) => String(t.menu_type || "").toLowerCase() === String(currentMenu || "").toLowerCase()));
    const nextMenu = keepMenu ? currentMenu : templateMenus[0] || state.menus[0] || null;
    if (nextMenu !== state.activeMenu) {
      state.activeMenu = nextMenu;
      changed = true;
    }
    return changed;
  }

  function pickTemplatesForContext(menuOverride = null, catOverride = null) {
    if (!state.activeBrand) return [];
    const cat = catOverride || state.activeCategory;
    const variantTpls = templatesForCategory(cat);
    const menu = (menuOverride !== null ? menuOverride : state.activeMenu || "").toLowerCase();
    const menuTpls = menu
      ? variantTpls.filter((t) => (t.menu_type || "").toLowerCase() === menu)
      : variantTpls;
    if (menu && variantTpls.length && !menuTpls.length) return [];
    const compiled = menuTpls.filter((t) => t.compiled);
    return compiled.length ? compiled : menuTpls;
  }

  function pickTemplateForContext() {
    const list = pickTemplatesForContext();
    return list[0] || null;
  }

  async function refreshActiveContext({ rowsRes = null, preservePageNum = null, skipRender = false } = {}) {
    if (!state.activeBrand || !state.activeCategory) return;
    const seq = ++contextSeq;

    // 1. Cargar filas de la categoría activa + complementos enlazados + ortografía en paralelo
    const [loadedRows, loadedGlobals] = await Promise.all([
      rowsRes ? Promise.resolve(rowsRes) : api("list_sheet_rows", state.activeBrand.code, state.activeCategory.code, state.activeMenu, null, null),
      api("list_global_complements", state.activeBrand.code, state.activeCategory.code, state.activeMenu),
    ]);
    if (seq !== contextSeq) return;
    let globalsRes = loadedGlobals;
    if (!globalsRes || (!globalsRes.ok && (globalsRes.code === "method_unavailable" || /no está disponible/i.test(String(globalsRes.error || ""))))) {
      const alt = await api("get_global_complements", state.activeBrand.code, state.activeCategory.code, state.activeMenu);
      if (alt && alt.ok) globalsRes = alt;
    }
    if (seq !== contextSeq) return;

    state.previewRows = loadedRows.ok ? (loadedRows.rows || []) : [];
    state.previewRowsDirty = false;

    if (globalsRes.ok && Array.isArray(globalsRes.groups)) {
      state.globals = globalsRes.groups;
      const hasLinkedFlag = state.globals.some((g) => Object.prototype.hasOwnProperty.call(g, "linked"));
      if (hasLinkedFlag) {
        const linkedIds = new Set();
        for (const g of state.globals) {
          if (g.linked === true) (g.product_ids || []).forEach((id) => linkedIds.add(id));
        }
        state.excludedGlobalIds = linkedIds;
      } else {
        state.excludedGlobalIds = new Set(globalsRes.excluded_product_ids || []);
      }
    } else {
      state.globals = [];
      state.excludedGlobalIds = new Set();
    }
    renderGlobalsToggle();

    // 2. Ortografía y páginas son independientes; se cargan al mismo tiempo.
    const spellRequest = state.previewRows.length
      ? api("check_dish_spelling", state.previewRows.map((r) => ({
        product_id: r.product_id,
        display_name: r.display_name,
      }))).catch(() => null)
      : Promise.resolve(null);
    state.activeTemplate = pickTemplateForContext();
    const [, spellRes] = await Promise.all([
      loadTemplatePages(preservePageNum),
      spellRequest,
    ]);
    if (seq !== contextSeq) return;
    state.spellFlags = spellRes && spellRes.ok && spellRes.by_product_id ? spellRes.by_product_id : {};

    // 3. Render vista activa (el salto desde Hoja selecciona la página antes)
    if (!skipRender) {
      if (state.view === "preview") renderPreviewTable();
      refreshFontOverview().catch(() => null);
      const renderRequest = state.view === "preview" ? renderLiveProof() : loadMultiCategorySheet();
      await renderRequest;
    } else {
      refreshFontOverview().catch(() => null);
    }

    // 4. Badges de desbordamiento en segundo plano (no bloquea el render)
    if (!skipRender) loadOverflowFlags();
  }

  // ---------- Globals (Complementos enlazados) ----------
  function renderGlobalsToggle() {
    const btn = $("btnToggleGlobals");
    const total = state.globals.length;
    const linked = state.globals.filter((g) => g.linked === true).length;
    if (total > 0) {
      btn.hidden = false;
      const badge = $("globalsCount");
      if (badge) {
        badge.hidden = linked === 0;
        badge.textContent = linked > 0 ? String(linked) : "";
      }
      btn.classList.toggle("has-candidates", linked === 0);
      renderGlobalsModal();
    } else {
      btn.hidden = true;
      closeModal("globalsModal");
    }
  }

  function globalPageLabels(group) {
    const source = Array.isArray(group.page_labels) && group.page_labels.length ? group.page_labels : group.pages;
    if (!Array.isArray(source)) return [];
    const numbers = new Set();
    for (const value of source) {
      for (const match of String(value || "").matchAll(/(?:p[aá]gina|pag)[\s_-]*(\d+)/gi)) {
        numbers.add(Number(match[1]));
      }
    }
    return [...numbers].sort((a, b) => a - b).map((number) => `Pag ${number}`);
  }

  function formatGlobalPagesSummary(group) {
    const labels = globalPageLabels(group);
    const pageCount = labels.length || Number(group.page_count) || 0;
    const categoryName = state.activeCategory ? (state.activeCategory.name || state.activeCategory.code) : "esta carta";
    let pagesText = labels.join(", ");
    if (labels.length > 4) {
      const numbers = labels.map((label) => Number(label.slice(4)));
      const contiguous = numbers.every((number, index) => index === 0 || number === numbers[index - 1] + 1);
      if (contiguous) pagesText = `${labels[0]}–${labels[labels.length - 1]}`;
    }
    return `Aparece en ${pageCount} ${pageCount === 1 ? "página" : "páginas"} de ${categoryName}${pagesText ? ` (${pagesText})` : ""}`;
  }

  function renderGlobalsModal() {
    const list = $("globalsList");
    list.innerHTML = "";
    for (const g of state.globals) {
      const linked = g.linked === true;
      const item = document.createElement("div");
      item.className = "global-item" + (linked ? " is-linked" : "");
      const pagesSummary = formatGlobalPagesSummary(g);
      const priceVal = g.active_price === null || g.active_price === undefined ? "" : formatMoney(g.active_price);
      item.innerHTML = `
        <div class="global-item-info">
          <div class="global-item-name">${escapeHtml(g.display_name)}</div>
          <div class="global-item-meta">${escapeHtml(pagesSummary)}</div>
          ${g.editable === false ? `<div class="global-item-warn">Aviso: no se encontró un archivo enlazado en esta PC.</div>` : ""}
        </div>
        <div class="global-item-actions">
          <button type="button" class="global-link-toggle${linked ? " is-on" : ""}" aria-pressed="${linked ? "true" : "false"}">${linked ? "Enlazado" : "Enlazar"}</button>
          ${linked ? `<div class="price-input-wrap"><input type="text" class="price-input" placeholder="Sin precio" value="${escapeHtml(priceVal)}"
            ${g.editable === false ? "disabled title='Archivo enlazado externo faltante en esta PC'" : ""} /></div>` : ""}
        </div>
      `;

      const toggle = item.querySelector(".global-link-toggle");
      toggle.addEventListener("click", async () => {
        if (!state.activeBrand) return;
        toggle.disabled = true;
        const res = await api("set_global_complement_linked", state.activeBrand.code, g.group_key, !linked);
        if (!res || !res.ok) {
          toggle.disabled = false;
          toast((res && res.error) || "No se pudo cambiar el estado del precio repetido", true);
          return;
        }
        toast(linked ? "Precio separado por página" : "Precio enlazado en todas las páginas");
        await refreshActiveContext();
      });

      const input = item.querySelector("input");
      if (input && g.editable !== false) {
        bindNumericPriceInput(input, false);
        input.addEventListener("keydown", (e) => {
          if (e.key === "Enter") { input.blur(); }
        });
        input.addEventListener("blur", async () => {
          const val = parseNumeric(input.value);
          if (val === null || val === parseNumeric(g.active_price)) {
            input.value = priceVal;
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
            input.value = priceVal;
          }
        });
      }
      list.appendChild(item);
    }
  }

  function globalTextOriginalValue(group) {
    return String(auditPick(group, ["current_text", "text", "original_text", "new_text", "content"]) || "");
  }

  function globalTextPageLabels(group) {
    const occurrences = Array.isArray(group.occurrences) ? group.occurrences : [];
    const labels = [];
    for (const occurrence of occurrences) {
      let raw = occurrence && typeof occurrence === "object"
        ? auditPick(occurrence, ["page_label", "page", "page_name", "page_title", "pagina"])
        : occurrence;
      if (raw && typeof raw === "object") {
        raw = auditPick(raw, ["page_label", "page", "page_name", "page_title", "pagina", "name"]);
      }
      if (raw === null || raw === undefined || raw === "") continue;
      const number = pageNumberFromName(raw);
      const label = number !== null ? `Pag ${number}` : String(raw);
      if (!labels.includes(label)) labels.push(label);
    }
    return labels;
  }

  function globalTextPageCount(group) {
    return (Array.isArray(group.occurrences) ? group.occurrences.length : 0)
      || Number(group.page_count) || 0;
  }

  function renderGlobalTexts() {
    const list = $("globalsTextsList");
    if (!list) return;
    if (state.globalTextsLoading) {
      list.innerHTML = `<div class="audit-empty">Cargando textos repetidos…</div>`;
      return;
    }
    if (!state.globalTexts.length) {
      list.innerHTML = `<div class="audit-empty">No encontramos textos o legales repetidos en esta carta.</div>`;
      return;
    }
    list.innerHTML = state.globalTexts.map((group) => {
      const key = escapeHtml(group.group_key);
      const original = Object.prototype.hasOwnProperty.call(group, "_originalText")
        ? String(group._originalText ?? "") : globalTextOriginalValue(group);
      const value = Object.prototype.hasOwnProperty.call(group, "text")
        ? String(group.text ?? "") : original;
      const edited = value !== original;
      const categoryRaw = String(auditPick(group, ["category", "kind", "type", "group_type"]) || "").toLowerCase();
      const category = categoryRaw.includes("prom") ? "Promo" : categoryRaw.includes("legal") ? "Legal" : "Repetido";
      const categoryClass = category === "Promo" ? "is-promo" : category === "Legal" ? "is-legal" : "is-repeated";
      const labels = globalTextPageLabels(group);
      const pageCount = globalTextPageCount(group);
      const pagesText = labels.length > 4 ? `${labels.slice(0, 4).join(", ")}…` : labels.join(", ");
      return `
        <div class="global-text-card">
          <div class="global-text-head">
            <span class="global-text-badge ${categoryClass}">${category}</span>
            <span class="global-text-meta">Aparece en ${pageCount} ${pageCount === 1 ? "página" : "páginas"}${pagesText ? `: ${escapeHtml(pagesText)}` : ""}</span>
          </div>
          <textarea class="global-text-editor" data-global-text-key="${key}" placeholder="Escribe el texto que debe aparecer en todas las páginas…">${escapeHtml(value)}</textarea>
          <div class="global-text-actions">
            <button type="button" class="secondary-btn" data-global-text-apply="${key}">Aplicar en ${pageCount} ${pageCount === 1 ? "página" : "páginas"}</button>
            <button type="button" class="secondary-btn" data-global-text-restore="${key}" ${edited ? "" : "hidden"}>Restaurar</button>
          </div>
        </div>`;
    }).join("");
  }

  async function loadGlobalTexts() {
    if (!state.activeBrand || !state.activeCategory) {
      state.globalTexts = [];
      renderGlobalTexts();
      return;
    }
    state.globalTextsLoading = true;
    renderGlobalTexts();
    const seq = nextPanelSeq("globalTexts");
    const previous = new Map(state.globalTexts.map((group) => [group.group_key, group]));
    try {
      const res = await api("list_global_texts", state.activeBrand.code, state.activeCategory.code, state.activeMenu);
      if (!isPanelSeqCurrent("globalTexts", seq)) return;
      const groups = res && res.ok !== false
        ? (Array.isArray(res.groups) ? res.groups : Array.isArray(res.texts) ? res.texts : [])
        : [];
      state.globalTexts = groups.map((group) => {
        const original = globalTextOriginalValue(group);
        const prior = previous.get(group.group_key);
        return {
          ...group,
          _originalText: original,
          text: prior && Object.prototype.hasOwnProperty.call(prior, "text") ? prior.text : original,
        };
      });
      if (res && res.ok === false) toast(res.error || "No se pudieron cargar los textos repetidos", true);
    } catch (error) {
      if (!isPanelSeqCurrent("globalTexts", seq)) return;
      state.globalTexts = [];
      toast((error && error.message) || "No se pudieron cargar los textos repetidos", true);
    } finally {
      state.globalTextsLoading = false;
      renderGlobalTexts();
    }
  }

  function selectGlobalsTab(tab) {
    state.globalsTab = tab === "texts" ? "texts" : "prices";
    document.querySelectorAll("[data-globals-tab]").forEach((btn) => {
      const active = btn.dataset.globalsTab === state.globalsTab;
      btn.classList.toggle("is-active", active);
      btn.setAttribute("aria-selected", active ? "true" : "false");
    });
    const prices = $("globalsList");
    const texts = $("globalsTextsList");
    if (prices) prices.hidden = state.globalsTab !== "prices";
    if (texts) texts.hidden = state.globalsTab !== "texts";
    if (state.globalsTab === "texts") loadGlobalTexts();
  }

  function onGlobalTextInput(e) {
    const editor = e.target.closest("[data-global-text-key]");
    if (!editor) return;
    const group = state.globalTexts.find((item) => item.group_key === editor.dataset.globalTextKey);
    if (!group) return;
    group.text = editor.value;
    const restore = editor.closest(".global-text-card").querySelector("[data-global-text-restore]");
    if (restore) restore.hidden = editor.value === String(group._originalText ?? "");
  }

  async function onGlobalTextClick(e) {
    const apply = e.target.closest("[data-global-text-apply]");
    if (apply) {
      const group = state.globalTexts.find((item) => item.group_key === apply.dataset.globalTextApply);
      const editor = apply.closest(".global-text-card").querySelector(".global-text-editor");
      if (!group || !editor) return;
      const pageCount = globalTextPageCount(group);
      apply.disabled = true;
      try {
        const res = await api("save_global_text_edit", state.activeBrand.code, group.group_key, editor.value, group.occurrences);
        if (res && res.ok !== false) {
          toast(`Listo: se aplicará en ${pageCount} páginas al exportar en Photoshop`);
        } else {
          toast((res && res.error) || "No se pudo aplicar el texto", true);
        }
      } catch (error) {
        toast((error && error.message) || "No se pudo aplicar el texto", true);
      } finally {
        apply.disabled = false;
      }
      return;
    }
    const restore = e.target.closest("[data-global-text-restore]");
    if (!restore) return;
    const group = state.globalTexts.find((item) => item.group_key === restore.dataset.globalTextRestore);
    if (!group) return;
    group.text = String(group._originalText ?? "");
    renderGlobalTexts();
  }

  function updatePageSpecsLabel(page) {
    const sourceDpi = Number(page.source_dpi);
    const hasSourceDpi = Number.isFinite(sourceDpi) && sourceDpi > 0;
    const realDpi = hasSourceDpi ? sourceDpi : Number(page.dpi);
    const sourceWidth = Number(page.source_width);
    const sourceHeight = Number(page.source_height);
    const useSourceSize = hasSourceDpi && sourceWidth > 0 && sourceHeight > 0;
    const width = useSourceSize ? sourceWidth : Number(page.width);
    const height = useSourceSize ? sourceHeight : Number(page.height);
    const dimensionsDpi = useSourceSize ? sourceDpi : realDpi;
    if (!(width > 0 && height > 0 && dimensionsDpi > 0)) return;
    const wCm = ((width / dimensionsDpi) * 2.54).toFixed(1);
    const hCm = ((height / dimensionsDpi) * 2.54).toFixed(1);
    const label = $("pageSpecsLabel");
    label.textContent = `${wCm} × ${hCm} cm · ${Math.round(realDpi)} DPI · ${page.color_mode || "CMYK"}`;
    const previewDpi = Number(page.dpi);
    label.title = hasSourceDpi && previewDpi > 0 && previewDpi !== sourceDpi
      ? `Archivo maestro a ${Math.round(realDpi)} DPI (vista previa ligera a ${Math.round(previewDpi)} DPI)`
      : "";
  }

  // ---------- Template Pages & Live Proof ----------
  async function loadTemplatePages(pageNum = null) {
    if (typeof linkNudgeState !== "undefined" && linkNudgeState) flushLinkNudge();
    if (typeof linkDragState !== "undefined" && linkDragState && typeof linkDragState.cancel === "function") linkDragState.cancel();
    const seq = ++templatePagesSeq;
    state.pages = [];
    state.activePage = null;
    state.activeTemplate = null;
    state.linkGroups = [];
    state.selectedGroupId = null;
    state.selectedSlotId = null;
    state.selectedProductId = null;
    state.linkPageW = 0;
    state.linkPageH = 0;
    state.linkCanUndo = false;
    state.linkCanRedo = false;
    linksSeq += 1;
    const overlay = $("linksOverlay");
    if (overlay) overlay.innerHTML = "";

    const tpls = pickTemplatesForContext().filter((t) => t.compiled);
    if (!tpls.length) {
      $("pageSpecsLabel").textContent = "Sin páginas";
      $("expPageFrom").max = "1";
      $("expPageTo").max = "1";
      $("expPageTo").value = "1";
      $("expPageRangeHint").textContent = "Total: 0 páginas";
      renderPagePaginator();
      return;
    }

    const pageResults = await Promise.all(tpls.map((t) => api("get_template_pages", t.id)));
    if (seq !== templatePagesSeq) return;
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
    if (!combined.length) {
      $("pageSpecsLabel").textContent = "Sin páginas";
      $("expPageFrom").max = "1";
      $("expPageTo").max = "1";
      $("expPageTo").value = "1";
      $("expPageRangeHint").textContent = "Total: 0 páginas";
      renderPagePaginator();
      return;
    }
    const preferredPage = pageNum !== null && pageNum !== undefined
      ? combined.find((p) => p.page_num === Number(pageNum))
      : null;
    state.activePage = preferredPage || combined[0] || null;
    if (state.activePage) {
      state.activeTemplate = tpls.find((t) => t.id === state.activePage.template_id) || tpls[0];
      updatePageSpecsLabel(state.activePage);
      $("expPageFrom").max = String(state.pages.length || 1);
      $("expPageTo").max = String(state.pages.length || 1);
      $("expPageTo").value = String(state.pages.length || 1);
      $("expPageRangeHint").textContent = `Total: ${state.pages.length} ${state.pages.length === 1 ? "página" : "páginas"}`;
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
      clearLinkSelection();
      exitLinksMode();
      state.activePage = p;
      if (p.template_id) {
        state.activeTemplate = state.templates.find((t) => t.id === p.template_id) || state.activeTemplate;
      }
      renderPagePaginator();
      renderPreviewTable();
      await renderLiveProof();
      scheduleUiStateSave();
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
    const list = $("manageList") || $("manageTemplateList");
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
      if (newBtn) newBtn.addEventListener("click", openImportWizard);
      return;
    }
    list.innerHTML = templates.map((t) => {
      const pages = t.compiled ? (t.compiled_pages || 0) : 0;
      const status = t.compiled
        ? `${pages} ${pages === 1 ? "página" : "páginas"} · Vista previa lista`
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
        renderManageList();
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
    renderManageList();
  }

  function isMultipageBgNote(text) {
    return /comparten el fondo|fondo visible|multip[áa]gina|vista r[áa]pida/i.test(String(text || ""));
  }

  function quickPreviewSeenKey() {
    if (state.activeBrand && state.activeBrand.code) return state.activeBrand.code;
    return "sesion";
  }

  function openQuickPreviewInfo() {
    const modal = $("quickPreviewInfoModal");
    if (!modal) return;
    quickPreviewInfoSeen.add(quickPreviewSeenKey());
    openModal("quickPreviewInfoModal");
  }

  function maybeShowQuickPreviewInfo() {
    if (quickPreviewInfoSeen.has(quickPreviewSeenKey())) return;
    if (document.querySelector(".modal-backdrop:not([hidden])")) return;
    openQuickPreviewInfo();
  }

  async function compileQuickPreviewBackgrounds() {
    closeModal("quickPreviewInfoModal");
    await compilePageViews();
  }

  async function preloadProofImage(url) {
    if (typeof Image === "undefined") return;
    const tmp = new Image();
    tmp.src = url;
    if (typeof tmp.decode === "function") await tmp.decode().catch(() => {});
  }

  async function swapProofImageAtomically(img, url, isCurrent, onCommit) {
    await preloadProofImage(url);
    if (!isCurrent()) return false;
    await new Promise((resolve) => {
      const apply = () => {
        if (!isCurrent()) { resolve(); return; }
        img.src = url;
        if (onCommit) onCommit();
        resolve();
      };
      if (typeof requestAnimationFrame === "function") requestAnimationFrame(apply);
      else apply();
    });
    return true;
  }

  async function renderLiveProof(opts = {}) {
    const seq = ++proofSeq;
    if (typeof syncQuickAlignBaselineBtn === "function") syncQuickAlignBaselineBtn();
    const guideSeq = state.guidesEnabled ? ++guidesSeq : 0;
    const img = $("previewImage");
    const loader = $("previewLoader");
    const empty = $("previewEmpty");

    if (!state.activeTemplate || !state.activePage || !state.activeCategory) {
      if (seq !== proofSeq) return;
      img.hidden = true;
      const msg = empty.querySelector("p");
      if (msg) msg.textContent = emptyMenuMessage();
      empty.hidden = false;
      loader.hidden = true;
      const fontWarnEl = $("previewFontWarn");
      if (fontWarnEl) {
        fontWarnEl.hidden = true;
        fontWarnEl.classList.remove("has-action");
        fontWarnEl.textContent = "";
      }
      if ($("btnQuickPreviewInfo")) $("btnQuickPreviewInfo").hidden = true;
      return;
    }

    const renderTemplateId = state.activeTemplate.id;
    const renderPageSlug = state.activePage.slug;
    const isCurrentProof = () => seq === proofSeq
      && !!state.activeTemplate && String(state.activeTemplate.id) === String(renderTemplateId)
      && !!state.activePage && String(state.activePage.slug) === String(renderPageSlug);

    // Mantiene visible la imagen anterior; el loader solo aparece si tarda >120 ms.
    empty.hidden = true;
    loader.hidden = true;
    const loaderTimer = opts.skipReloadLinks ? null : setTimeout(() => {
      if (seq === proofSeq && state.view === "preview") {
        loader.title = "Cargando vista real de la página…";
        loader.setAttribute("aria-label", "Cargando vista real de la página…");
        loader.hidden = false;
      }
    }, 120);

    const args = [
      state.activeTemplate.id,
      state.activeCategory.code,
      state.activePage.slug,
    ];
    if (state.showOriginal) {
      args.push(false, state.activeIcc, true);
    } else {
      args.push(false, state.activeIcc);
    }
    const guidesRequest = state.guidesEnabled
      ? api("get_guides", renderTemplateId, renderPageSlug)
      : Promise.resolve(null);
    const linksRequest = opts.skipReloadLinks
      ? null
      : api("get_page_link_groups", renderTemplateId, renderPageSlug);
    let res;
    let guidesRes;
    try {
      [res, guidesRes] = await Promise.all([
        api("render_preview", ...args),
        guidesRequest,
      ]);
    } finally {
      if (loaderTimer) clearTimeout(loaderTimer);
      if (seq === proofSeq) loader.hidden = true;
    }
    if (seq !== proofSeq || state.view !== "preview") return;

    const fontWarnEl = $("previewFontWarn");
    if (res.ok && (res.image_data_uri || res.data_uri)) {
      const url = res.image_data_uri || res.data_uri;
      const applied = await swapProofImageAtomically(
        img,
        url,
        () => isCurrentProof(),
        () => { if (state.guidesEnabled && guideSeq === guidesSeq) renderGuidesOverlay($("guidesOverlay"), guidesRes); }
      );
      if (!applied) return;
      img.hidden = false;
      const rawFwarns = Array.isArray(res.font_warnings) ? res.font_warnings.filter(Boolean) : [];
      const previewNote = typeof res.preview_note === "string" ? res.preview_note : "";
      const multiNote = previewNote || rawFwarns.find(isMultipageBgNote) || "";
      // La nota de fondo compartido ya no se muestra encima de la vista previa:
      // vive en su propio popup orientado a consecuencias.
      const fwarns = rawFwarns.filter((w) => !isMultipageBgNote(w) && (!previewNote || w !== previewNote));
      if ($("btnQuickPreviewInfo")) $("btnQuickPreviewInfo").hidden = !multiNote;
      if (fontWarnEl) {
        const canCompile = !!(
          fwarns.some((w) => /ocultas|maximizar compatibilidad|composite|fondo individual/i.test(w))
        );
        if (fwarns.length) {
          fontWarnEl.classList.toggle("has-action", canCompile);
          fontWarnEl.title = fwarns.join(" · ");
          if (canCompile) {
            fontWarnEl.innerHTML = `<span>${escapeHtml(fwarns[0])}</span><button type="button" id="btnCompilePageViews" class="font-warn-btn">Compilar vistas por página</button>`;
            const compileBtn = $("btnCompilePageViews");
            if (compileBtn) compileBtn.addEventListener("click", compilePageViews);
          } else {
            fontWarnEl.textContent = fwarns[0];
          }
          appendFontWarnReplaceBtn(fontWarnEl, fwarns);
          fontWarnEl.hidden = false;
        } else {
          fontWarnEl.hidden = true;
          fontWarnEl.classList.remove("has-action");
          fontWarnEl.textContent = "";
        }
      }
    } else {
      img.hidden = true;
      if (fontWarnEl) {
        fontWarnEl.hidden = true;
        fontWarnEl.classList.remove("has-action");
        fontWarnEl.textContent = "";
      }
      const msg = empty.querySelector("p");
      if (msg) {
        const errTxt = String((res && res.error) || "").trim();
        msg.textContent = (!errTxt || /sin paquete compilado/i.test(errTxt))
          ? "Sin paquete compilado para esta plantilla."
          : `No se pudo generar la vista previa: ${errTxt}`;
      }
      empty.hidden = false;
      if (res.error) toast(res.error, true);
    }

    if (!opts.skipReloadLinks) await loadAndRenderLinks(linksRequest);
  }

  async function compilePageViews(ev) {
    const btn = (ev && ev.currentTarget) || $("btnCompilePageViews");
    if (!state.activeTemplate) return;
    if (btn) {
      btn.disabled = true;
      btn.textContent = "Compilando…";
    }
    const res = await api("compile_template_backgrounds", state.activeTemplate.id, "native_fast");
    if (res && res.ok) {
      toast(res.warning || "Vistas previas compiladas");
      await loadTemplatePages();
      await renderLiveProof();
      return;
    }
    if (btn) {
      btn.disabled = false;
      btn.textContent = "Compilar vistas por página";
    }
    toast((res && res.error) || "No se pudieron compilar las vistas previas", true);
  }

  async function loadAndRenderLinks(prefetched = null) {
    const seq = ++linksSeq;
    const overlay = $("linksOverlay");
    if (!overlay || !state.activeTemplate || !state.activePage) {
      if (seq === linksSeq && overlay) overlay.innerHTML = "";
      return;
    }
    const context = currentLinkContext();
    let res;
    try {
      res = await (prefetched || api("get_page_link_groups", context.templateId, context.pageSlug));
    } catch (error) {
      if (isCurrentLinkContext(context)) toast(error.message || "No se pudieron cargar las ligas", true, "links_load");
      return;
    }
    if (seq !== linksSeq || !isCurrentLinkContext(context)) return;
    if (!res || !res.ok) {
      toast((res && res.error) || "No se pudieron cargar las ligas", true, "links_load");
      return;
    }
    state.linkGroups = res.groups || res.link_groups || [];
    const width = res.page_w ?? res.width;
    const height = res.page_h ?? res.height;
    state.linkPageW = Number(width) || (state.activePage && state.activePage.width) || 0;
    state.linkPageH = Number(height) || (state.activePage && state.activePage.height) || 0;
    state.linkCanUndo = !!res.can_undo;
    state.linkCanRedo = !!res.can_redo;
    if (!state.selectedGroupId && state.linkGroups.length) {
      state.selectedGroupId = state.linkGroups[0].group_id;
    }
    validateLinkSelection();
    renderLinksOverlay();
  }

  function clearLinkSelection() {
    state.selectedProductId = null;
    state.selectedGroupId = null;
    state.selectedSlotId = null;
  }

  function currentLinkContext(groupId = null, slotId = null) {
    if (!state.activeTemplate || !state.activePage) return null;
    return {
      templateId: state.activeTemplate.id,
      pageSlug: state.activePage.slug,
      groupId,
      slotId,
    };
  }

  function isCurrentLinkContext(context) {
    return !!context
      && !!state.activeTemplate
      && !!state.activePage
      && String(state.activeTemplate.id) === String(context.templateId)
      && String(state.activePage.slug) === String(context.pageSlug);
  }

  function findLinkPair(slotId, groupId = state.selectedGroupId) {
    if (slotId === null || slotId === undefined) return null;
    const groups = groupId === null || groupId === undefined
      ? state.linkGroups
      : state.linkGroups.filter((group) => String(group.group_id) === String(groupId));
    for (const group of groups) {
      const pair = (group.pairs || []).find((p) => String(p.slot_id) === String(slotId));
      if (pair) return { group, pair };
    }
    return null;
  }

  function selectedLinkPair() {
    return findLinkPair(state.selectedSlotId, state.selectedGroupId);
  }

  function validateLinkSelection() {
    if (!state.linkGroups.length) {
      clearLinkSelection();
      return null;
    }
    const group = state.linkGroups.find((entry) => String(entry.group_id) === String(state.selectedGroupId));
    if (!group) {
      clearLinkSelection();
      return null;
    }
    if (state.selectedSlotId === null || state.selectedSlotId === undefined) {
      if (state.selectedProductId === null || state.selectedProductId === undefined) return null;
      const pair = (group.pairs || []).find((entry) => String(entry.product_id) === String(state.selectedProductId));
      if (!pair) {
        clearLinkSelection();
        return null;
      }
      state.selectedSlotId = pair.slot_id;
      state.selectedProductId = pair.product_id;
      return { group, pair };
    }
    const pair = (group.pairs || []).find((entry) => String(entry.slot_id) === String(state.selectedSlotId));
    if (!pair) {
      clearLinkSelection();
      return null;
    }
    state.selectedProductId = pair.product_id ?? null;
    return { group, pair };
  }

  function applyLinkPayload(res) {
    const groups = res && (res.groups || res.link_groups);
    if (!Array.isArray(groups)) return false;
    state.linkGroups = groups;
    // Las cajas del rectángulo de la Hoja cambian con las ligas: revalidar.
    sheetLinkGroupsCache.clear();
    const width = res.page_w ?? res.width;
    const height = res.page_h ?? res.height;
    if (width) state.linkPageW = Number(width);
    if (height) state.linkPageH = Number(height);
    state.linkCanUndo = !!res.can_undo;
    state.linkCanRedo = !!res.can_redo;
    validateLinkSelection();
    renderLinksOverlay();
    return true;
  }

  const LOCK_SHACKLE_CLOSED = "M5.5 7V5.2C5.5 3.8 6.6 2.7 8 2.7C9.4 2.7 10.5 3.8 10.5 5.2V7";
  const LOCK_SHACKLE_OPEN = "M5.5 7V5.2C5.5 3.8 6.6 2.7 8 2.7C9.1 2.7 10 3.3 10.3 4.2";

  function setLinksMode(unlocked) {
    state.linksUnlocked = !!unlocked;
    if (state.linksUnlocked) state.linkMoveMode = "product";
    const btn = $("btnLinksUnlock");
    if (btn) {
      btn.classList.toggle("is-active", state.linksUnlocked);
      btn.setAttribute("aria-pressed", state.linksUnlocked ? "true" : "false");
      const tip = state.linksUnlocked
        ? "Bloquear posiciones en la vista previa"
        : "Desbloquear para mover platillos y precios en la vista previa";
      btn.title = tip;
      btn.setAttribute("aria-label", tip);
    }
    const lockIcon = $("linksLockIcon");
    if ($("linksLockShackle")) {
      $("linksLockShackle").setAttribute("d", state.linksUnlocked ? LOCK_SHACKLE_OPEN : LOCK_SHACKLE_CLOSED);
    }
    if (lockIcon && !prefersReducedMotion()) {
      const M = motionLib();
      if (M) {
        M.animate(lockIcon, { scale: [0.82, 1.12, 1] }, { type: "spring", stiffness: 520, damping: 18 });
      }
    }
    if ($("linksHud")) {
      $("linksHud").hidden = !state.linksUnlocked;
    }
    document.body.classList.toggle("links-active", state.linksUnlocked);
    renderLinksOverlay();
  }

  function exitLinksMode() {
    if (linkNudgeState) flushLinkNudge();
    if (linkDragState && typeof linkDragState.cancel === "function") linkDragState.cancel();
    if (state.linksUnlocked) setLinksMode(false);
  }

  function activeLinkGroup() {
    return state.linkGroups.find((g) => String(g.group_id) === String(state.selectedGroupId))
      || (state.selectedGroupId === null || state.selectedGroupId === undefined ? state.linkGroups[0] : null)
      || null;
  }

  function hasLinkOffset(value) {
    const number = Number(value);
    return Number.isFinite(number) && number !== 0;
  }

  function hasLinkModifications(group) {
    if (!group) return false;
    const baselinesChanged = [group.dish_baseline_deltas, group.price_baseline_deltas]
      .some((deltas) => Array.isArray(deltas) && deltas.some(hasLinkOffset));
    return hasLinkOffset(group.dx)
      || hasLinkOffset(group.dy)
      || hasLinkOffset(group.spacing_delta_px)
      || baselinesChanged
      || (group.pairs || []).some((pair) => hasLinkOffset(pair.dx_offset)
        || hasLinkOffset(pair.dy_offset)
        || hasLinkOffset(pair.price_dx_offset)
        || Math.abs(Number(pair.price_dy_offset || 0)) > 0.05);
  }

  function isValidLinkBox(box) {
    return !!box
      && Number.isFinite(box.x)
      && Number.isFinite(box.y)
      && Number.isFinite(box.w)
      && Number.isFinite(box.h)
      && box.w > 0
      && box.h > 0;
  }

  function getLinkBoxBounds(dBox, pBox) {
    const boxes = [dBox, pBox].filter(isValidLinkBox);
    if (!boxes.length) return null;
    const minX = Math.min(...boxes.map((box) => box.x));
    const maxX = Math.max(...boxes.map((box) => box.x + box.w));
    const topY = Math.min(...boxes.map((box) => box.y));
    const bottomY = Math.max(...boxes.map((box) => box.y + box.h));
    return { minX, maxX, topY, bottomY, height: Math.max(bottomY - topY, 0.014) };
  }

  function renderLinksOverlay() {
    const overlay = $("linksOverlay");
    if (!overlay) return;
    overlay.innerHTML = "";
    overlay.classList.toggle("is-unlocked", state.linksUnlocked);
    syncLinkHudState();

    for (const group of state.linkGroups) {
      const pairs = group.pairs || [];
      pairs.forEach((pair, pIdx) => {
        const dBox = pair.dish_box || {};
        const pBox = pair.price_box || {};
        const bounds = getLinkBoxBounds(dBox, pBox);
        if (!bounds) return;
        const { minX, maxX, topY, height } = bounds;
        const isSel = String(group.group_id) === String(state.selectedGroupId)
          && String(pair.slot_id) === String(state.selectedSlotId);
        const groupMode = state.linkMoveMode === "group";

        const hit = document.createElement("div");
        hit.className = "link-row-hit" + (isSel ? " is-selected" : "");
        hit.dataset.slotId = String(pair.slot_id);
        hit.dataset.groupId = String(group.group_id);
        hit.dataset.pairKey = pair.pair_key || `${group.group_id}::${pair.slot_id}`;
        hit.style.left = `${Math.max(0, minX * 100)}%`;
        hit.style.top = `${Math.max(0, topY * 100)}%`;
        hit.style.width = `${Math.min(100, (maxX - minX) * 100)}%`;
        hit.style.height = `${Math.min(100, height * 100)}%`;
        ["is-tl", "is-tr", "is-bl", "is-br"].forEach((pos) => {
          const dot = document.createElement("span");
          dot.className = `link-box-corner ${pos}`;
          dot.setAttribute("aria-hidden", "true");
          hit.appendChild(dot);
        });
        hit.title = state.linksUnlocked
          ? `${pair.display_name || "Platillo"} — Clic para seleccionar · Arrastra la flecha inferior izquierda para mover`
          : `${pair.display_name || "Platillo"} — Clic para enfocar`;

        hit.addEventListener("pointerdown", (ev) => {
          if (ev.button !== 0 || state.spaceHeld) return;
          ev.stopPropagation();
          ev.preventDefault();
          selectLinkPair(pair, group);
        });
        if (state.linksUnlocked) {
          const moveHandle = document.createElement("button");
          moveHandle.type = "button";
          moveHandle.className = "link-move-xy-handle";
          moveHandle.dataset.slotId = String(pair.slot_id);
          moveHandle.dataset.groupId = String(group.group_id);
          moveHandle.title = `Mantén presionado y arrastra para mover ${groupMode ? "toda la columna" : "este platillo y su precio"} en X e Y (Shift bloquea eje)`;
          moveHandle.setAttribute("aria-label", moveHandle.title);
          moveHandle.innerHTML = '<svg viewBox="0 0 16 16" fill="none" aria-hidden="true"><path d="M8 1.6V14.4M1.6 8H14.4M8 1.6L5.8 3.8M8 1.6L10.2 3.8M8 14.4L5.8 12.2M8 14.4L10.2 12.2M1.6 8L3.8 5.8M1.6 8L3.8 10.2M14.4 8L11.8 5.8M14.4 8L11.8 10.2" stroke="currentColor" stroke-width="1.35" stroke-linecap="round" stroke-linejoin="round"/><circle cx="8" cy="8" r="1.4" fill="currentColor"/></svg>';
          moveHandle.addEventListener("pointerdown", (ev) => {
            if (ev.button !== 0 || state.spaceHeld) return;
            ev.stopPropagation();
            ev.preventDefault();
            selectLinkPair(pair, group);
            startLinkDrag(ev, group, pair, state.linkMoveMode);
          });
          hit.appendChild(moveHandle);
        }
        overlay.appendChild(hit);

        if (isSel && typeof pair.baseline_y === "number") {
          const line = document.createElement("div");
          line.className = "link-baseline-guide";
          line.style.top = `${pair.baseline_y * 100}%`;
          overlay.appendChild(line);
        }

        // Sub-manejador dedicado: solo desplaza el precio en X
        if (state.linksUnlocked && isValidLinkBox(pBox)) {
          const priceHandle = document.createElement("div");
          priceHandle.className = "link-price-x-handle" + (isSel ? " is-selected" : "");
          priceHandle.dataset.slotId = String(pair.slot_id);
          priceHandle.dataset.groupId = String(group.group_id);
          priceHandle.dataset.pairKey = pair.pair_key || `${group.group_id}::${pair.slot_id}`;
          priceHandle.style.left = `${(pBox.x + (pBox.w || 0)) * 100}%`;
          priceHandle.style.top = `${(pBox.y + (pBox.h || 0) / 2) * 100}%`;
          priceHandle.title = "Arrastra horizontalmente para mover solo el precio en X (ligado en Y a su platillo)";
          priceHandle.setAttribute("aria-label", priceHandle.title);
          priceHandle.innerHTML = '<svg viewBox="0 0 16 16" fill="none"><path d="M2 8H14M2 8L4.8 5.2M2 8L4.8 10.8M14 8L11.2 5.2M14 8L11.2 10.8" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/></svg>';
          priceHandle.addEventListener("pointerdown", (ev) => {
            if (ev.button !== 0 || state.spaceHeld) return;
            ev.stopPropagation();
            ev.preventDefault();
            selectLinkPair(pair, group);
            startLinkDrag(ev, group, pair, "price");
          });
          overlay.appendChild(priceHandle);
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
          handle.addEventListener("pointerdown", (ev) => {
            if (ev.button !== 0 || state.spaceHeld) return;
            ev.stopPropagation();
            ev.preventDefault();
            state.selectedGroupId = group.group_id;
            startSpacingDrag(ev, group);
          });
          overlay.appendChild(handle);
        }
      });
    }
  }

  function syncLinksOverlaySelection() {
    const overlay = $("linksOverlay");
    if (!overlay) return;
    let selectedHit = null;
    overlay.querySelectorAll(".link-row-hit").forEach((hit) => {
      const isSel = String(hit.dataset.groupId) === String(state.selectedGroupId)
        && String(hit.dataset.slotId) === String(state.selectedSlotId);
      hit.classList.toggle("is-selected", isSel);
      if (isSel) selectedHit = hit;
    });
    overlay.querySelectorAll(".link-price-x-handle").forEach((handle) => {
      const isSel = String(handle.dataset.groupId) === String(state.selectedGroupId)
        && String(handle.dataset.slotId) === String(state.selectedSlotId);
      handle.classList.toggle("is-selected", isSel);
    });
    overlay.querySelectorAll(".link-baseline-guide").forEach((line) => line.remove());
    if (selectedHit) {
      const group = state.linkGroups.find((entry) => String(entry.group_id) === String(selectedHit.dataset.groupId));
      const pair = group && (group.pairs || []).find((entry) => String(entry.slot_id) === String(selectedHit.dataset.slotId));
      if (pair && typeof pair.baseline_y === "number") {
        const line = document.createElement("div");
        line.className = "link-baseline-guide";
        line.style.top = `${pair.baseline_y * 100}%`;
        overlay.appendChild(line);
      }
    }
    syncLinkHudState();
  }

  function syncPreviewTableSelection() {
    const pid = state.selectedProductId;
    document.querySelectorAll("#previewTableBody tr[data-pid]").forEach((tr) => {
      const isOn = pid !== null && Number(tr.dataset.pid) === Number(pid);
      applySelectionRow(tr, isOn, false);
    });
  }

  function selectLinkPair(pair, group = null) {
    state.selectedSlotId = pair ? pair.slot_id : null;
    state.selectedProductId = pair ? pair.product_id : null;
    if (group) state.selectedGroupId = group.group_id;
    syncPreviewTableSelection();
    syncLinksOverlaySelection();
  }

  function selectProductRow(productId, groupId = null) {
    state.selectedProductId = productId;
    if (groupId !== null && groupId !== undefined) state.selectedGroupId = groupId;
    const preferredGroup = state.linkGroups.find((group) => String(group.group_id) === String(state.selectedGroupId));
    const scopedGroups = preferredGroup ? [preferredGroup] : state.linkGroups;
    let found = productId === null || productId === undefined ? null : scopedGroups
      .flatMap((group) => (group.pairs || []).map((pair) => ({ group, pair })))
      .find((entry) => String(entry.pair.product_id) === String(productId));
    if (!found && preferredGroup && productId !== null && productId !== undefined) {
      found = state.linkGroups
        .flatMap((group) => (group.pairs || []).map((pair) => ({ group, pair })))
        .find((entry) => String(entry.pair.product_id) === String(productId));
    }
    state.selectedSlotId = found ? found.pair.slot_id : null;
    if (found) state.selectedGroupId = found.group.group_id;
    syncPreviewTableSelection();
    syncLinksOverlaySelection();
  }

  function syncLinkHudState() {
    if ($("linksSpacingVal")) {
      const sp = Math.round(Number((activeLinkGroup() && activeLinkGroup().spacing_delta_px) || 0));
      $("linksSpacingVal").textContent = `${sp >= 0 ? "+" : ""}${sp} px`;
    }
    if ($("btnLinksReset")) {
      $("btnLinksReset").disabled = !hasLinkModifications(activeLinkGroup());
    }
    if ($("btnLinkUndo")) $("btnLinkUndo").disabled = !state.linkCanUndo;
    if ($("btnLinkRedo")) $("btnLinkRedo").disabled = !state.linkCanRedo;
    document.querySelectorAll("[data-link-scope]").forEach((btn) => {
      const on = btn.dataset.linkScope === state.linkMoveMode;
      btn.classList.toggle("is-active", on);
      btn.setAttribute("aria-pressed", on ? "true" : "false");
    });

    const sel = selectedLinkPair();
    const pair = sel ? sel.pair : null;
    ["btnLinkAlignPrices", "btnLinkAlignDishes"].forEach((id) => {
      if ($(id)) $(id).disabled = !pair;
    });
    if ($("btnLinksResetPair")) {
      const modified = !!pair && (hasLinkOffset(pair.dx_offset)
        || hasLinkOffset(pair.dy_offset)
        || hasLinkOffset(pair.price_dx_offset)
        || Math.abs(Number(pair.price_dy_offset || 0)) > 0.05);
      $("btnLinksResetPair").disabled = !modified;
    }
    const setVal = (id, value) => {
      const el = $(id);
      if (!el || document.activeElement === el) return;
      el.value = String(Math.round(Number(value) || 0));
    };
    setVal("linkOffX", pair && pair.dx_offset);
    setVal("linkOffY", pair && pair.dy_offset);
    setVal("linkOffPriceX", pair && pair.price_dx_offset);
  }

  function previewLinkHudMove(pair, mode, dx, dy) {
    if (!pair) return;
    const setVal = (id, value) => {
      const el = $(id);
      if (el) el.value = String(Math.round(Number(value) || 0));
    };
    if (mode === "price") {
      setVal("linkOffPriceX", Number(pair.price_dx_offset || 0) + dx);
      return;
    }
    setVal("linkOffX", Number(pair.dx_offset || 0) + dx);
    setVal("linkOffY", Number(pair.dy_offset || 0) + dy);
  }

  // ---------- Arrastre fluido a 60 FPS (sin RPC hasta soltar) ----------
  let linkDragState = null;
  let linkNudgeState = null;

  function makeLinkGhost(box, isPrice) {
    const el = document.createElement("div");
    el.className = "link-drag-ghost is-dragging" + (isPrice ? " is-price" : "");
    el.style.left = `${Math.max(0, (box && box.x) || 0) * 100}%`;
    el.style.top = `${Math.max(0, (box && box.y) || 0) * 100}%`;
    el.style.width = `${Math.max(0, (box && box.w) || 0) * 100}%`;
    el.style.height = `${Math.max(0.004, (box && box.h) || 0) * 100}%`;
    return el;
  }

  function clearLinkDragPreview() {
    const overlay = $("linksOverlay");
    if (overlay) {
      overlay.querySelectorAll(".link-drag-ghost, .link-drag-guide-v, .link-drag-guide-h").forEach((el) => el.remove());
    }
    document.querySelectorAll(".link-drag-label").forEach((el) => el.remove());
  }

  function startLinkDrag(ev, group, pair, mode) {
    if (!state.activeTemplate || !state.activePage || !pair || !group) return;
    const overlay = $("linksOverlay");
    const paper = $("specimenPaper");
    if (!overlay || !paper) return;
    const paperRect = paper.getBoundingClientRect();
    const overlayRect = overlay.getBoundingClientRect();
    const scale = paperRect.width / (overlayRect.width || paperRect.width) || 1;
    const pageW = state.linkPageW || (state.activePage && state.activePage.width) || 2953;
    const pageH = state.linkPageH || (state.activePage && state.activePage.height) || 4134;
    const startX = ev.clientX;
    const startY = ev.clientY;
    const priceOnly = mode === "price";
    const groupMode = mode === "group";
    const affected = groupMode ? (group.pairs || []) : [pair];

    const ghosts = [];
    affected.forEach((p) => {
      if (!priceOnly && p.dish_box) {
        const g = makeLinkGhost(p.dish_box, false);
        overlay.appendChild(g);
        ghosts.push(g);
      }
      if (p.price_box) {
        const g = makeLinkGhost(p.price_box, true);
        overlay.appendChild(g);
        ghosts.push(g);
      }
    });

    const draggedElements = [];
    overlay.querySelectorAll(".link-row-hit").forEach((el) => {
      const sameGroup = String(el.dataset.groupId) === String(group.group_id);
      const samePair = affected.some((entry) => String(entry.slot_id) === String(el.dataset.slotId));
      if (sameGroup && samePair) draggedElements.push(el);
    });
    if (priceOnly) {
      overlay.querySelectorAll(".link-price-x-handle").forEach((el) => {
        if (String(el.dataset.groupId) === String(group.group_id)
          && String(el.dataset.slotId) === String(pair.slot_id)) {
          draggedElements.push(el);
        }
      });
    }
    const restoredElements = draggedElements.map((el) => ({
      el,
      transform: el.style.transform,
    }));
    draggedElements.forEach((el) => el.classList.add("is-dragging"));

    const dBox = pair.dish_box || pair.price_box || {};
    const vGuide = document.createElement("div");
    vGuide.className = "link-drag-guide-v";
    vGuide.style.left = `${Math.max(0, (dBox.x || 0) * 100)}%`;
    overlay.appendChild(vGuide);
    const hGuide = document.createElement("div");
    hGuide.className = "link-drag-guide-h";
    const guideY = typeof pair.baseline_y === "number" ? pair.baseline_y : (dBox.y || 0) + (dBox.h || 0);
    hGuide.style.top = `${Math.max(0, guideY * 100)}%`;
    overlay.appendChild(hGuide);

    const label = document.createElement("div");
    label.className = "link-drag-label";
    document.body.appendChild(label);

    setProofInteracting(true);

    let dxScreen = 0;
    let dyScreen = 0;
    let dxPx = 0;
    let dyPx = 0;
    let raf = 0;
    let finished = false;
    let lastClientX = startX;
    let lastClientY = startY;
    let lastShift = !!ev.shiftKey;

    const updateDelta = () => {
      const movedX = lastClientX - startX;
      const movedY = lastClientY - startY;
      if (priceOnly) {
        dxScreen = movedX;
        dyScreen = 0;
      } else if (lastShift) {
        dxScreen = Math.abs(movedX) >= Math.abs(movedY) ? movedX : 0;
        dyScreen = Math.abs(movedX) >= Math.abs(movedY) ? 0 : movedY;
      } else {
        dxScreen = movedX;
        dyScreen = movedY;
      }
    };

    const applyFrame = () => {
      raf = 0;
      updateDelta();
      const lx = dxScreen / scale;
      const ly = dyScreen / scale;
      dxPx = Math.round((dxScreen / Math.max(1, paperRect.width)) * pageW);
      dyPx = Math.round((dyScreen / Math.max(1, paperRect.height)) * pageH);
      const tf = `translate3d(${lx}px, ${ly}px, 0)`;
      ghosts.forEach((g) => { g.style.transform = tf; });
      draggedElements.forEach((el) => { el.style.transform = tf; });
      vGuide.style.transform = tf;
      hGuide.style.transform = tf;
      const sy = priceOnly ? 0 : dyPx;
      label.textContent = priceOnly
        ? `Precio X ${dxPx >= 0 ? "+" : ""}${dxPx} px`
        : `X ${dxPx >= 0 ? "+" : ""}${dxPx} px · Y ${sy >= 0 ? "+" : ""}${sy} px`;
      label.style.left = `${Math.max(6, Math.min(window.innerWidth - 12, lastClientX + 16))}px`;
      label.style.top = `${Math.max(6, Math.min(window.innerHeight - 12, lastClientY + 18))}px`;
    };

    const schedule = () => {
      if (!raf) raf = requestAnimationFrame(applyFrame);
    };

    const detach = () => {
      window.removeEventListener("pointermove", onMove);
      window.removeEventListener("pointerup", onUp);
      window.removeEventListener("pointercancel", onCancel);
      window.removeEventListener("blur", onCancel);
      window.removeEventListener("keydown", onKey, true);
      if (raf) cancelAnimationFrame(raf);
      raf = 0;
    };

    const onMove = (moveEv) => {
      lastClientX = moveEv.clientX;
      lastClientY = moveEv.clientY;
      lastShift = !!moveEv.shiftKey;
      schedule();
    };

    const onKey = (keyEv) => {
      if (keyEv.key !== "Escape") return;
      keyEv.preventDefault();
      keyEv.stopImmediatePropagation();
      finish(true);
    };

    const finish = (cancelled) => {
      if (finished) return;
      finished = true;
      detach();
      restoredElements.forEach(({ el, transform }) => {
        el.classList.remove("is-dragging");
        el.style.transform = transform;
      });
      setProofInteracting(false);
      linkDragState = null;
      if (cancelled) {
        clearLinkDragPreview();
        syncLinkHudState();
        return;
      }
      if (!dxPx && !dyPx) {
        clearLinkDragPreview();
        syncLinkHudState();
        return;
      }
      label.remove();
      previewLinkHudMove(pair, mode, dxPx, dyPx);
      commitLinkMove(group, pair, mode, dxPx, dyPx);
    };

    const onUp = (upEv) => {
      lastClientX = upEv.clientX;
      lastClientY = upEv.clientY;
      lastShift = !!upEv.shiftKey;
      const movedX = lastClientX - startX;
      const movedY = lastClientY - startY;
      applyFrame();
      if (Math.abs(movedX) < 2 && Math.abs(movedY) < 2) {
        dxScreen = 0;
        dyScreen = 0;
        applyFrame();
      }
      finish(false);
    };

    const onCancel = () => finish(true);

    linkDragState = { cancel: onCancel };
    window.addEventListener("pointermove", onMove);
    window.addEventListener("pointerup", onUp);
    window.addEventListener("pointercancel", onCancel);
    window.addEventListener("blur", onCancel);
    window.addEventListener("keydown", onKey, true);

    applyFrame();
  }

  async function commitLinkMove(group, pair, mode, dxPx, dyPx) {
    const context = currentLinkContext(group.group_id, pair.slot_id);
    if (!context) return;
    let res;
    try {
      if (mode === "price") {
        res = await api("move_link_price_x", context.templateId, context.pageSlug, context.groupId, context.slotId, dxPx);
      } else if (mode === "group") {
        res = await api("move_link_group", context.templateId, context.pageSlug, context.groupId, dxPx, dyPx, true);
      } else {
        res = await api("move_link_pair", context.templateId, context.pageSlug, context.groupId, context.slotId, dxPx, dyPx, true);
      }
    } catch (error) {
      if (isCurrentLinkContext(context)) {
        clearLinkDragPreview();
        renderLinksOverlay();
        toast(error.message || "No se pudo mover la liga", true, "links_move");
      }
      return;
    }
    if (!isCurrentLinkContext(context)) {
      clearLinkDragPreview();
      return;
    }
    if (res && res.ok) {
      applyLinkPayload(res);
      const summary = mode === "price"
        ? `Precio X ${dxPx >= 0 ? "+" : ""}${dxPx} px`
        : `Movido (${dxPx >= 0 ? "+" : ""}${dxPx} px X, ${dyPx >= 0 ? "+" : ""}${dyPx} px Y)`;
      toast(summary, false, "links_move");
      await renderLiveProof({ skipReloadLinks: true });
    } else {
      clearLinkDragPreview();
      renderLinksOverlay();
      toast((res && res.error) || "No se pudo mover la liga", true, "links_move");
    }
  }

  function buildLinkNudgeGhosts(n) {
    const overlay = $("linksOverlay");
    const group = state.linkGroups.find((entry) => String(entry.group_id) === String(n.groupId));
    if (!overlay || !group) return [];
    const pairs = n.moveMode === "group"
      ? (group.pairs || [])
      : (group.pairs || []).filter((pair) => String(pair.slot_id) === String(n.slotId));
    const ghosts = [];
    pairs.forEach((pair) => {
      if (!n.priceOnly && pair.dish_box) {
        const ghost = makeLinkGhost(pair.dish_box, false);
        overlay.appendChild(ghost);
        ghosts.push(ghost);
      }
      if (pair.price_box) {
        const ghost = makeLinkGhost(pair.price_box, true);
        overlay.appendChild(ghost);
        ghosts.push(ghost);
      }
    });
    return ghosts;
  }

  function updateLinkNudgePreview() {
    const n = linkNudgeState;
    if (!n) return;
    if (!n.ghosts || !n.ghosts.length) n.ghosts = buildLinkNudgeGhosts(n);
    const tx = ((n.dx / n.pageW) * n.paperRect.width) / n.scale;
    const ty = ((n.dy / n.pageH) * n.paperRect.height) / n.scale;
    const tf = `translate3d(${tx}px, ${ty}px, 0)`;
    (n.ghosts || []).forEach((ghost) => { ghost.style.transform = tf; });
  }

  function queueLinkNudge(dx, dy, priceOnly) {
    const sel = selectedLinkPair();
    if (!sel) return;
    const context = currentLinkContext(sel.group.group_id, sel.pair.slot_id);
    if (!context) return;
    const moveMode = state.linkMoveMode;
    if (linkNudgeState && (String(linkNudgeState.templateId) !== String(context.templateId)
      || String(linkNudgeState.pageSlug) !== String(context.pageSlug)
      || String(linkNudgeState.groupId) !== String(context.groupId)
      || String(linkNudgeState.slotId) !== String(context.slotId)
      || linkNudgeState.moveMode !== moveMode
      || linkNudgeState.priceOnly !== priceOnly)) {
      flushLinkNudge();
    }
    if (!linkNudgeState) {
      const overlay = $("linksOverlay");
      const paper = $("specimenPaper");
      if (!overlay || !paper) return;
      const paperRect = paper.getBoundingClientRect();
      const overlayRect = overlay.getBoundingClientRect();
      linkNudgeState = {
        ...context,
        dx: 0,
        dy: 0,
        priceOnly,
        moveMode,
        timer: null,
        ghosts: [],
        paperRect,
        scale: paperRect.width / (overlayRect.width || paperRect.width) || 1,
        pageW: state.linkPageW || (state.activePage && state.activePage.width) || 2953,
        pageH: state.linkPageH || (state.activePage && state.activePage.height) || 4134,
      };
    }
    const n = linkNudgeState;
    n.dx += dx;
    n.dy += dy;
    previewLinkHudMove(sel.pair, priceOnly ? "price" : moveMode, n.dx, n.dy);
    clearTimeout(n.timer);
    n.timer = setTimeout(flushLinkNudge, 120);
    updateLinkNudgePreview();
  }

  async function flushLinkNudge() {
    const n = linkNudgeState;
    if (!n) return;
    linkNudgeState = null;
    clearTimeout(n.timer);
    const context = {
      templateId: n.templateId,
      pageSlug: n.pageSlug,
      groupId: n.groupId,
      slotId: n.slotId,
    };
    if (!isCurrentLinkContext(context)) {
      (n.ghosts || []).forEach((ghost) => ghost.remove());
      return;
    }
    const dx = Math.round(n.dx);
    const dy = Math.round(n.dy);
    if (!dx && !dy) {
      (n.ghosts || []).forEach((ghost) => ghost.remove());
      return;
    }
    let res;
    try {
      if (n.priceOnly) {
        res = await api("move_link_price_x", n.templateId, n.pageSlug, n.groupId, n.slotId, dx);
      } else if (n.moveMode === "group") {
        res = await api("move_link_group", n.templateId, n.pageSlug, n.groupId, dx, dy, true);
      } else {
        res = await api("move_link_pair", n.templateId, n.pageSlug, n.groupId, n.slotId, dx, dy, true);
      }
    } catch (error) {
      if (isCurrentLinkContext(context)) {
        (n.ghosts || []).forEach((ghost) => ghost.remove());
        renderLinksOverlay();
        toast(error.message || "No se pudo mover la liga", true, "links_nudge");
      }
      return;
    }
    if (!isCurrentLinkContext(context)) {
      (n.ghosts || []).forEach((ghost) => ghost.remove());
      return;
    }
    if (res && res.ok) {
      applyLinkPayload(res);
      await renderLiveProof({ skipReloadLinks: true });
    } else {
      (n.ghosts || []).forEach((ghost) => ghost.remove());
      renderLinksOverlay();
      toast((res && res.error) || "No se pudo mover la liga", true, "links_nudge");
    }
  }

  function handleLinkArrowNudge(keyEv) {
    if (!state.linksUnlocked || state.view !== "preview") return false;
    if (document.querySelector(".modal-backdrop:not([hidden])")) return false;
    const dirs = { ArrowLeft: [-1, 0], ArrowRight: [1, 0], ArrowUp: [0, -1], ArrowDown: [0, 1] };
    const dir = dirs[keyEv.key];
    if (!dir) return false;
    const priceOnly = state.linkMoveMode === "product"
      && keyEv.altKey
      && (keyEv.key === "ArrowLeft" || keyEv.key === "ArrowRight");
    if (keyEv.altKey && !priceOnly) return false;
    if (!selectedLinkPair()) return false;
    const step = keyEv.shiftKey ? 10 : 1;
    keyEv.preventDefault();
    queueLinkNudge(dir[0] * step, priceOnly ? 0 : dir[1] * step, priceOnly);
    return true;
  }

  async function applyLinkPrecisionOffsets() {
    const sel = selectedLinkPair();
    if (!sel || !state.activeTemplate || !state.activePage) {
      toast("Selecciona primero un platillo en la vista previa", true, "links_offsets");
      return;
    }
    const context = currentLinkContext(sel.group.group_id, sel.pair.slot_id);
    const dx = Math.round(Number($("linkOffX") && $("linkOffX").value) || 0);
    const dy = Math.round(Number($("linkOffY") && $("linkOffY").value) || 0);
    const priceDx = Math.round(Number($("linkOffPriceX") && $("linkOffPriceX").value) || 0);
    try {
      const res = await api(
        "set_link_pair_offsets",
        context.templateId,
        context.pageSlug,
        context.groupId,
        context.slotId,
        dx,
        dy,
        priceDx
      );
      if (!isCurrentLinkContext(context)) return;
      if (res && res.ok) {
        applyLinkPayload(res);
        await renderLiveProof({ skipReloadLinks: true });
      } else {
        toast((res && res.error) || "No se pudo aplicar el desplazamiento", true, "links_offsets");
      }
    } catch (error) {
      if (isCurrentLinkContext(context)) toast(error.message || "No se pudo aplicar el desplazamiento", true, "links_offsets");
    } finally {
      if (isCurrentLinkContext(context)) syncLinkHudState();
    }
  }

  async function alignLinkGroupTo(target) {
    const sel = selectedLinkPair();
    if (!sel || !state.activeTemplate || !state.activePage) {
      toast("Selecciona primero un platillo", true, "links_align");
      return;
    }
    const context = currentLinkContext(sel.group.group_id, sel.pair.slot_id);
    const btn = $(target === "prices_x" ? "btnLinkAlignPrices" : "btnLinkAlignDishes");
    if (btn) btn.disabled = true;
    try {
      const res = await api(
        "align_link_group",
        context.templateId,
        context.pageSlug,
        context.groupId,
        target,
        context.slotId
      );
      if (!isCurrentLinkContext(context)) return;
      if (res && res.ok) {
        applyLinkPayload(res);
        toast(target === "prices_x" ? "Precios alineados" : "Platillos alineados", false, "links_align");
        await renderLiveProof({ skipReloadLinks: true });
      } else {
        toast((res && res.error) || "No se pudo alinear la columna", true, "links_align");
      }
    } catch (error) {
      if (isCurrentLinkContext(context)) toast(error.message || "No se pudo alinear la columna", true, "links_align");
    } finally {
      if (btn && !isCurrentLinkContext(context)) btn.disabled = false;
      if (isCurrentLinkContext(context)) syncLinkHudState();
    }
  }

  async function alignPricesToDishesOnPage() {
    if (!state.activeTemplate || !state.activePage) {
      toast("Selecciona primero una página", true, "links_align_page");
      return;
    }
    const context = currentLinkContext();
    const btn = $("btnLinkAlignBaseline");
    const quickBtn = $("btnQuickAlignBaseline");
    if (btn) btn.disabled = true;
    if (quickBtn) quickBtn.disabled = true;
    try {
      const res = await api("align_prices_to_dishes", context.templateId, context.pageSlug);
      if (!isCurrentLinkContext(context)) return;
      if (!res || !res.ok) {
        toast((res && res.error) || "No se pudieron alinear los precios", true, "links_align_page");
        return;
      }
      if (res.already_aligned) {
        toast("Los precios de esta página ya están al ras del platillo", false, "links_align_page");
        return;
      }
      const aligned = Number(res.aligned_layers) || 0;
      if (aligned > 0) {
        applyLinkPayload(res);
        await renderLiveProof();
        if (typeof scheduleSheetProof === "function") scheduleSheetProof(0, true);
        await loadAndRenderGuides();
        toast(`Precios alineados al platillo (${aligned} ${aligned === 1 ? "bloque" : "bloques"} · Ctrl+Z para deshacer)`, false, "links_align_page");
      } else {
        toast("No hay precios que alinear en esta página", false, "links_align_page");
      }
    } catch (error) {
      if (isCurrentLinkContext(context)) toast(error.message || "No se pudieron alinear los precios", true, "links_align_page");
    } finally {
      if (btn) btn.disabled = false;
      if (quickBtn) quickBtn.disabled = false;
      if (isCurrentLinkContext(context)) syncLinkHudState();
    }
  }

  async function resetSelectedLinkPair() {
    const sel = selectedLinkPair();
    if (!sel || !state.activeTemplate || !state.activePage) return;
    const context = currentLinkContext(sel.group.group_id, sel.pair.slot_id);
    const btn = $("btnLinksResetPair");
    if (btn) btn.disabled = true;
    try {
      const res = await api(
        "reset_link_pair",
        context.templateId,
        context.pageSlug,
        context.groupId,
        context.slotId
      );
      if (!isCurrentLinkContext(context)) return;
      if (res && res.ok) {
        applyLinkPayload(res);
        toast("Producto restaurado a su posición original", false, "links_reset_pair");
        await renderLiveProof({ skipReloadLinks: true });
      } else {
        toast((res && res.error) || "No se pudo restaurar el producto", true, "links_reset_pair");
      }
    } catch (error) {
      if (isCurrentLinkContext(context)) toast(error.message || "No se pudo restaurar el producto", true, "links_reset_pair");
    } finally {
      if (btn && !isCurrentLinkContext(context)) btn.disabled = false;
      if (isCurrentLinkContext(context)) syncLinkHudState();
    }
  }

  async function resetLinkGroup() {
    const group = activeLinkGroup();
    if (!group || !hasLinkModifications(group) || !state.activeTemplate || !state.activePage) return;
    const context = currentLinkContext(group.group_id);
    const btn = $("btnLinksReset");
    if (btn) btn.disabled = true;
    try {
      const res = await api("reset_link_group", context.templateId, context.pageSlug, context.groupId);
      if (!isCurrentLinkContext(context)) return;
      if (res && res.ok) {
        applyLinkPayload(res);
        toast("Posiciones originales restauradas", false, "links_reset");
        await renderLiveProof({ skipReloadLinks: true });
      } else {
        toast((res && res.error) || "No se pudo restaurar el bloque", true, "links_reset");
      }
    } catch (error) {
      if (isCurrentLinkContext(context)) toast(error.message || "No se pudo restaurar el bloque", true, "links_reset");
    } finally {
      if (btn && !isCurrentLinkContext(context)) btn.disabled = false;
      if (isCurrentLinkContext(context)) syncLinkHudState();
    }
  }

  function setLinkMoveMode(mode) {
    if (linkNudgeState) flushLinkNudge();
    state.linkMoveMode = mode === "group" ? "group" : "product";
    renderLinksOverlay();
  }

  function startSpacingDrag(ev, group) {
    const paper = $("specimenPaper");
    if (!paper) return;
    const rect = paper.getBoundingClientRect();
    const startY = ev.clientY;
    const pageH = state.linkPageH || (state.activePage && state.activePage.height) || 4134;
    const context = currentLinkContext(group.group_id);
    setProofInteracting(true);
    let finished = false;

    const cleanup = () => {
      window.removeEventListener("pointermove", onMove);
      window.removeEventListener("pointerup", onUp);
      window.removeEventListener("pointercancel", onCancel);
      window.removeEventListener("blur", onCancel);
      window.removeEventListener("keydown", onKey, true);
    };
    const onMove = (moveEv) => {
      const preview = Math.round(((moveEv.clientY - startY) / Math.max(1, rect.height)) * pageH);
      if ($("linksSpacingVal")) {
        const base = Math.round(Number((group.spacing_delta_px) || 0));
        $("linksSpacingVal").textContent = `${base + preview >= 0 ? "+" : ""}${base + preview} px`;
      }
    };
    const onKey = (keyEv) => {
      if (keyEv.key !== "Escape") return;
      keyEv.preventDefault();
      keyEv.stopImmediatePropagation();
      cancel();
    };
    const cancel = () => {
      if (finished) return;
      finished = true;
      cleanup();
      setProofInteracting(false);
      renderLinksOverlay();
    };
    const onUp = (upEv) => {
      if (finished) return;
      finished = true;
      cleanup();
      setProofInteracting(false);
      const dyScreen = upEv.clientY - startY;
      if (Math.abs(dyScreen) < 3) {
        renderLinksOverlay();
        return;
      }
      const deltaPx = Math.round((dyScreen / Math.max(1, rect.height)) * pageH);
      nudgeGroupSpacing(group.group_id, deltaPx, context);
    };
    const onCancel = () => cancel();

    window.addEventListener("pointermove", onMove);
    window.addEventListener("pointerup", onUp);
    window.addEventListener("pointercancel", onCancel);
    window.addEventListener("blur", onCancel);
    window.addEventListener("keydown", onKey, true);
  }

  async function nudgeGroupSpacing(groupId, deltaPx, context = null) {
    const requestContext = context || currentLinkContext(groupId);
    if (!requestContext || !groupId || !deltaPx) return;
    try {
      const res = await api(
        "adjust_link_group_spacing",
        requestContext.templateId,
        requestContext.pageSlug,
        groupId,
        deltaPx
      );
      if (!isCurrentLinkContext(requestContext)) return;
      if (res && res.ok) {
        applyLinkPayload(res);
        toast(`Espaciado ajustado (${deltaPx >= 0 ? "+" : ""}${deltaPx} px)`, false, "links_spacing");
        await renderLiveProof({ skipReloadLinks: true });
      } else {
        toast((res && res.error) || "No se pudo ajustar el espaciado", true, "links_spacing");
      }
    } catch (error) {
      if (isCurrentLinkContext(requestContext)) toast(error.message || "No se pudo ajustar el espaciado", true, "links_spacing");
    } finally {
      if (isCurrentLinkContext(requestContext)) syncLinkHudState();
    }
  }

  function renderGuidesOverlay(overlay, res) {
    if (!overlay) return;
    if (!res || !res.ok) {
      overlay.hidden = true;
      overlay.innerHTML = "";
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
    const seenH = new Set();
    for (const h of horizontals) {
      const pct = typeof h === "number" ? h * 100 : (h.y_norm ?? h.baseline_norm ?? h.norm ?? 0) * 100;
      // Guía acotada a su columna; sin x_start/x_end se dibuja de ancho completo.
      const xStart = Math.min(1, Math.max(0, typeof h === "number" ? NaN : Number(h.x_start_norm)));
      const xEnd = Math.min(1, Math.max(0, typeof h === "number" ? NaN : Number(h.x_end_norm)));
      const bounded = Number.isFinite(xStart) && Number.isFinite(xEnd) && xEnd > xStart;
      if (pct > 0 && pct < 100) {
        const key = bounded
          ? `${Math.round(pct * 10)}:${Math.round(xStart * 20)}:${Math.round(xEnd * 20)}`
          : Math.round(pct * 10);
        if (seenH.has(key)) continue;
        seenH.add(key);
        const line = document.createElement("div");
        line.className = "guide-h";
        line.style.top = `${pct}%`;
        if (bounded) {
          line.style.left = `${xStart * 100}%`;
          line.style.width = `${(xEnd - xStart) * 100}%`;
          line.style.right = "auto";
        }
        overlay.appendChild(line);
      }
    }
    overlay.hidden = false;
  }

  function syncQuickAlignBaselineBtn() {
    const btn = $("btnQuickAlignBaseline");
    if (btn) btn.hidden = !state.guidesEnabled;
  }

  async function loadAndRenderGuides() {
    const seq = ++guidesSeq;
    const overlay = $("guidesOverlay");
    if (!state.guidesEnabled || !state.activeTemplate || !state.activePage) {
      if (seq === guidesSeq) renderGuidesOverlay(overlay, null);
      return;
    }
    try {
      const res = await api("get_guides", state.activeTemplate.id, state.activePage.slug);
      if (seq !== guidesSeq) return;
      renderGuidesOverlay(overlay, res);
    } catch (_) {
      if (seq === guidesSeq) renderGuidesOverlay(overlay, null);
    }
  }

  // ---------- Preview Left Table (solo categoría activa, sin complementos repetidos) ----------
  function portionBadgeHtml(displayName, portion) {
    if (!portion) return "";
    const norm = (s) => String(s || "")
      .toLowerCase()
      .replace(/pzas?/g, "pz")
      .replace(/[\s.()\/,\-]+/g, "");
    if (norm(displayName).includes(norm(portion))) return "";
    return `<span class="dish-portion">(${escapeHtml(portion)})</span>`;
  }

  let activePortionPop = null;

  function portionEditTriggerHtml(row) {
    const portion = String(row.portion || "").trim();
    const edited = Number(row.portion_edited_count || 0) > 0;
    const norm = (s) => String(s || "")
      .toLowerCase()
      .replace(/pzas?/g, "pz")
      .replace(/[\s.()\/,\-]+/g, "");
    const hasPortion = !!portion && !norm(row.display_name).includes(norm(portion));
    const label = hasPortion ? portion : (row.page_name ? "g/ml" : "");
    if (!label) return "";
    const cls = [
      "portion-chip-btn",
      edited ? "is-edited" : "",
      hasPortion ? "" : "is-subtle",
    ].filter(Boolean).join(" ");
    return `<button type="button" class="${cls}" data-portion-pid="${row.product_id}" title="Editar gramaje (principal y descripción)">${edited ? `<span class="portion-dot" aria-hidden="true"></span>` : ""}${escapeHtml(label)}</button>`;
  }

  // Botón compacto de gramaje en la tabla de la Hoja (mismo flujo que Vista Previa).
  function sheetPortionTriggerHtml(row) {
    if (!row || !row.page_name) return "";
    const portion = String(row.portion || "").trim();
    return `<button type="button" class="portion-chip-btn sheet-portion-btn${portion ? "" : " is-subtle"}" data-portion-pid="${row.product_id}" title="Cambiar gramaje / porción (g/ml)">g/ml</button>`;
  }

  function closePortionPopover() {
    if (!activePortionPop) return;
    activePortionPop.remove();
    activePortionPop = null;
  }

  function positionPortionPopover(pop, anchorEl) {
    const rect = anchorEl.getBoundingClientRect();
    const w = pop.offsetWidth;
    const h = pop.offsetHeight;
    const left = Math.max(8, Math.min(window.innerWidth - w - 8, rect.left));
    let top = rect.bottom + 6;
    if (top + h > window.innerHeight - 8) top = Math.max(8, rect.top - h - 6);
    pop.style.left = `${left}px`;
    pop.style.top = `${top}px`;
  }

  function applyPortionToState(productId, portion, editedCount) {
    for (const list of [state.previewRows, state.sheetRows]) {
      if (!Array.isArray(list)) continue;
      for (const r of list) {
        if (r.product_id === productId) {
          r.portion = portion;
          r.portion_edited_count = editedCount;
        }
      }
    }
  }

  async function openPortionPopover(anchorEl, row) {
    closePortionPopover();
    const pop = document.createElement("div");
    pop.className = "portion-popover";
    pop.innerHTML = `
      <div class="portion-pop-head">
        <span class="portion-pop-title">Gramaje · ${escapeHtml(row.display_name || "Platillo")}</span>
        <button type="button" class="portion-pop-close" title="Cerrar">×</button>
      </div>
      <div class="portion-pop-body"><div class="muted-note">Buscando gramajes...</div></div>
    `;
    document.body.appendChild(pop);
    activePortionPop = pop;
    positionPortionPopover(pop, anchorEl);
    pop.querySelector(".portion-pop-close").addEventListener("click", closePortionPopover);

    const brandCode = state.activeBrand && state.activeBrand.code;
    const categoryCode = state.activeCategory && state.activeCategory.code;
    const res = await api("list_dish_portions", brandCode, categoryCode, row.product_id);
    if (activePortionPop !== pop) return;
    const body = pop.querySelector(".portion-pop-body");
    if (!res.ok) {
      body.innerHTML = `<div class="muted-note">${escapeHtml(res.error || "No se pudieron cargar los gramajes.")}</div>`;
      positionPortionPopover(pop, anchorEl);
      return;
    }

    const items = Array.isArray(res.items) ? res.items : [];
    if (!items.length) {
      body.innerHTML = `<div class="muted-note">No se detectaron gramajes (g, ml, pzas, pax) en este platillo.</div>`;
      positionPortionPopover(pop, anchorEl);
      return;
    }

    const fieldHtml = (it, idx, label) => {
      const current = String(it.inner_current ?? it.current_text ?? "");
      const original = String(it.inner_original ?? current);
      const dirty = !!it.is_edited || current !== original;
      return `
        <div class="portion-pop-row">
          ${label ? `<span class="portion-pop-label" title="${escapeHtml(it.layer_path || "")}">${escapeHtml(label)}</span>` : ""}
          <input type="text" class="portion-pop-input" value="${escapeHtml(current)}" data-idx="${idx}" />
          ${it.is_edited && original !== current ? `<span class="portion-pop-orig" title="Texto original">${escapeHtml(original)}</span>` : ""}
          <button type="button" class="portion-pop-undo" data-idx="${idx}" title="Restaurar este gramaje"${dirty ? "" : " hidden"}>↺</button>
        </div>
      `;
    };
    const principals = [];
    const ingredients = [];
    items.forEach((it, idx) => {
      const label = it.kind === "principal" ? "" : (it.context || "Ingrediente");
      (it.kind === "principal" ? principals : ingredients).push(fieldHtml(it, idx, label));
    });
    const hasExportOnly = items.some((it) => it.live_preview_supported === false);
    const edited = Number(res.edited_count || 0) > 0 || items.some((it) => it.is_edited);
    body.innerHTML = `
      ${principals.length ? `<div class="portion-pop-group-title">Gramaje principal</div>${principals.join("")}` : ""}
      ${ingredients.length ? `<div class="portion-pop-group-title">En descripción / ingredientes</div>${ingredients.join("")}` : ""}
      ${hasExportOnly ? `<div class="portion-pop-note">En esta carta el gramaje se aplica al exportar a Photoshop.</div>` : ""}
      <div class="portion-pop-footer">
        <button type="button" class="ghost-btn" id="portionPopReset"${edited ? "" : " hidden"}>Restaurar</button>
        <button type="button" class="primary-btn" id="portionPopApply">Aplicar</button>
      </div>
    `;
    positionPortionPopover(pop, anchorEl);

    body.querySelectorAll(".portion-pop-undo").forEach((btn) => {
      btn.addEventListener("click", () => {
        const inp = body.querySelector(`.portion-pop-input[data-idx="${btn.dataset.idx}"]`);
        const it = items[Number(btn.dataset.idx)];
        if (!inp || !it) return;
        inp.value = String(it.inner_original ?? it.inner_current ?? "");
        inp.classList.add("is-flash");
        setTimeout(() => inp.classList.remove("is-flash"), 500);
      });
    });
    body.querySelectorAll(".portion-pop-input").forEach((inp) => {
      inp.addEventListener("input", () => {
        const undo = body.querySelector(`.portion-pop-undo[data-idx="${inp.dataset.idx}"]`);
        const it = items[Number(inp.dataset.idx)];
        if (undo && it) undo.hidden = inp.value.trim() === String(it.inner_original ?? it.inner_current ?? "");
        inp.classList.remove("is-flash");
      });
      inp.addEventListener("keydown", (e) => {
        if (e.key === "Enter") {
          e.preventDefault();
          body.querySelector("#portionPopApply").click();
        }
      });
    });

    body.querySelector("#portionPopApply").addEventListener("click", async () => {
      const applyBtn = body.querySelector("#portionPopApply");
      applyBtn.disabled = true;
      let last = null;
      try {
        for (const inp of body.querySelectorAll(".portion-pop-input")) {
          const it = items[Number(inp.dataset.idx)];
          const value = inp.value.trim();
          if (!it || value === String(it.inner_current ?? "")) continue;
          const saved = await api("save_portion_edit", {
            template_id: it.template_id,
            product_id: it.product_id,
            page_name: it.page_name,
            layer_index: it.layer_index,
            layer_path: it.layer_path,
            token_start: it.token_start,
            token_end: it.token_end,
            original_text: it.original_text,
            new_value: value,
            open_delim: it.open_delim,
            close_delim: it.close_delim,
            kind: it.kind,
            context: it.context,
          });
          if (!saved.ok) {
            toast(saved.error || "No se pudo guardar el gramaje", true);
            return;
          }
          last = saved;
        }
      } finally {
        applyBtn.disabled = false;
      }
      if (!last) {
        closePortionPopover();
        toast("Sin cambios en el gramaje");
        return;
      }
      applyPortionToState(row.product_id, last.portion, last.edited_count);
      closePortionPopover();
      toast(`Gramaje actualizado: ${last.portion || "sin gramaje"}`);
      if (state.view === "sheet") {
        renderSheetGrid();
        scheduleSheetProof(0, true);
      } else {
        renderPreviewTable();
        if (items.some((it) => it.live_preview_supported === true)) renderLiveProof();
      }
    });

    const resetBtn = body.querySelector("#portionPopReset");
    if (resetBtn) resetBtn.addEventListener("click", async () => {
      resetBtn.disabled = true;
      const saved = await api("reset_dish_portions", brandCode, row.product_id);
      resetBtn.disabled = false;
      if (!saved.ok) {
        toast(saved.error || "No se pudo restaurar el gramaje", true);
        return;
      }
      applyPortionToState(row.product_id, saved.portion, saved.edited_count);
      closePortionPopover();
      toast("Gramaje restaurado");
      if (state.view === "sheet") { renderSheetGrid(); scheduleSheetProof(0, true); }
      else { renderPreviewTable(); renderLiveProof(); }
    });
  }

  function scheduleLiveProofRefresh() {
    clearTimeout(liveProofTimer);
    liveProofTimer = setTimeout(() => {
      liveProofTimer = null;
      if (state.view === "preview") renderLiveProof({ skipReloadLinks: true });
    }, 40);
  }

  function sanitizePriceInputValue(raw, allowFormula = false) {
    const str = String(raw ?? "");
    if (allowFormula && str.trimStart().startsWith("=")) return str;
    return str.replace(/[^0-9.,$+\-% ]/g, "");
  }

  function bindNumericPriceInput(input, allowFormula = false) {
    if (!input) return;
    input.setAttribute("inputmode", "decimal");
    input.addEventListener("keydown", (ev) => {
      if (ev.ctrlKey || ev.metaKey || ev.altKey) return;
      const k = ev.key;
      if (!k || k.length > 1) return; // Backspace, Tab, Enter, Escape, Arrows...
      if (allowFormula && (k === "=" || String(input.value || "").trimStart().startsWith("="))) return;
      if (!/[0-9.,$+\-%]/.test(k)) {
        ev.preventDefault();
      }
    });
    input.addEventListener("input", () => {
      const cleaned = sanitizePriceInputValue(input.value, allowFormula);
      if (cleaned !== input.value) {
        const pos = Math.max(0, (input.selectionStart || 0) - (input.value.length - cleaned.length));
        input.value = cleaned;
        try { input.setSelectionRange(pos, pos); } catch (_e) {}
      }
    });
  }

  // Incidencia B (Marea): la Hoja (sheetRows) y la lista de Vista Previa
  // (previewRows) son copias distintas cargadas por separado. Editar la hoja
  // solo tocaba su copia; al volver a Vista Previa la lista se pintaba con
  // los precios viejos mientras el diseño (render_preview) ya traía los
  // nuevos. Cada edición de la hoja sincroniza aquí la fila lateral por
  // product_price_id y marca previewRows sucio; switchView('preview')
  // recarga desde el backend si quedó sucio, antes de pintar la lista.
  function noteSheetPriceEdited(productPriceId, value) {
    const ppid = Number(productPriceId || 0);
    if (ppid && Array.isArray(state.previewRows)) {
      const row = state.previewRows.find((entry) => Number(entry.product_price_id) === ppid);
      if (row) row.active_price = value;
    }
    state.previewRowsDirty = true;
  }

  async function reloadPreviewRowsIfDirty() {
    if (!state.previewRowsDirty) return false;
    if (!state.activeBrand || !state.activeCategory) {
      state.previewRowsDirty = false;
      return false;
    }
    const brandCode = state.activeBrand.code;
    const catCode = state.activeCategory.code;
    const menu = state.activeMenu;
    const seq = contextSeq;
    const res = await api("list_sheet_rows", brandCode, catCode, menu, null, null);
    const sameContext = seq === contextSeq
      && !!state.activeBrand && state.activeBrand.code === brandCode
      && !!state.activeCategory && state.activeCategory.code === catCode
      && state.activeMenu === menu;
    if (!sameContext) return false;
    if (res && res.ok && Array.isArray(res.rows)) {
      state.previewRows = res.rows;
      state.previewRowsDirty = false;
      return true;
    }
    return false;
  }

  function renderPreviewTable() {
    const tbody = $("previewTableBody");
    tbody.innerHTML = "";

    const catName = state.activeCategory ? (state.activeCategory.name || state.activeCategory.code) : "";
    $("previewPriceColHeader").textContent = `Precio ${catName}`;

    if (!state.activePage) {
      const message = emptyMenuMessage();
      $("activePageHeading").textContent = message;
      $("editorStats").innerHTML = `<span>0 platillos</span>`;
      const emptyTr = document.createElement("tr");
      emptyTr.className = "is-empty-row";
      emptyTr.innerHTML = `<td colspan="3" class="empty-row-cell">${escapeHtml(message)}</td>`;
      tbody.appendChild(emptyTr);
      return;
    }

    // Filtrar filas: excluir complementos enlazados y ordenar en el orden visual exacto de la página (arriba → abajo)
    const nonGlobal = state.previewRows.filter((r) => !state.excludedGlobalIds.has(r.product_id));
    const activePageName = normalizedPageName(state.activePage.name);
    let pageRows = nonGlobal.filter((r) => {
      const samePage = r.page_name && normalizedPageName(r.page_name) === activePageName;
      const sameTemplate = r.template_id === null || r.template_id === undefined
        || !state.activeTemplate
        || r.template_id === state.activeTemplate.id;
      return samePage && sameTemplate;
    });
    if (!pageRows.length) {
      $("activePageHeading").textContent = state.activePage.name;
      $("editorStats").innerHTML = `<span>0 platillos</span>`;
      const emptyTr = document.createElement("tr");
      emptyTr.className = "is-empty-row";
      emptyTr.innerHTML = `<td colspan="3" class="empty-row-cell">Sin platillos vinculados en esta página</td>`;
      tbody.appendChild(emptyTr);
      return;
    }
    pageRows = [...pageRows].sort((a, b) => {
      const oa = a.visual_order !== undefined && a.visual_order !== null ? Number(a.visual_order) : 999999;
      const ob = b.visual_order !== undefined && b.visual_order !== null ? Number(b.visual_order) : 999999;
      if (oa !== ob) return oa - ob;
      return (a.row_index ?? 0) - (b.row_index ?? 0);
    });

    // Encabezado limpio (sección principal de la página activa)
    const rowSectionLabel = (r) => String(r.display_section || r.section || "").trim();
    const sections = [...new Set(pageRows.map(rowSectionLabel).filter(Boolean))];
    $("activePageHeading").textContent = sections[0] || (state.activePage ? state.activePage.name : (state.activeMenu || "Carta"));

    const editedCount = pageRows.filter((r) => parseNumeric(r.active_price) !== parseNumeric(r.base_price)).length;
    const unlinkedCount = pageRows.filter((r) => !r.page_name).length;
    const statsParts = [`<span>${pageRows.length} platillos</span>`];
    if (editedCount) statsParts.push(`<span class="stat-edited">• ${editedCount} editados</span>`);
    if (unlinkedCount) statsParts.push(`<span class="stat-unlinked">• ${unlinkedCount} sin vínculo</span>`);
    $("editorStats").innerHTML = statsParts.join("");

    const normSec = (s) => String(s || "").trim().toUpperCase();
    let lastSection = sections.length > 1 ? null : (sections[0] || null);
    let idx = 0;
    const ctxSig = [
      state.activeBrand ? state.activeBrand.code : "",
      state.activeCategory ? state.activeCategory.code : "",
      state.activeMenu || "",
      state.activePage ? (state.activePage.slug || state.activePage.name || "") : "",
    ].join("|");
    const shouldStagger = ctxSig !== lastPreviewCtxSig && !prefersReducedMotion();
    lastPreviewCtxSig = ctxSig;

    for (const row of pageRows) {
      const secLabel = rowSectionLabel(row);
      if (sections.length > 1 && secLabel && normSec(secLabel) !== lastSection) {
        lastSection = normSec(secLabel);
        const secTr = document.createElement("tr");
        secTr.className = "is-section-row";
        secTr.innerHTML = `<td colspan="3">${escapeHtml(secLabel)}</td>`;
        tbody.appendChild(secTr);
      }

      idx += 1;
      const isEdited = parseNumeric(row.active_price) !== parseNumeric(row.base_price);
      const spell = state.spellFlags[row.product_id];

      const tr = document.createElement("tr");
      tr.dataset.pid = String(row.product_id);
      tr.innerHTML = `
        <td class="col-idx-cell">
          <span class="psel-swatch">
            <span class="row-idx">${String(idx).padStart(2, "0")}</span>
          </span>
        </td>
        <td class="col-dish-cell">
          <div class="psel-label">
            <span class="psel-fill" aria-hidden="true"></span>
            <div class="dish-cell">
              <div class="dish-line">
                <span class="dish-name">${highlightTypoWords(row.display_name, spell, row.product_id)}</span>
                ${portionEditTriggerHtml(row)}
                ${priceLabelText(row.price_label) ? `<span class="price-tag">${escapeHtml(priceLabelText(row.price_label))}</span>` : ""}
                ${overflowBadgeHtml(row.product_price_id)}
              </div>
            </div>
          </div>
        </td>
        <td class="col-price-cell">
          <div class="price-input-wrap">
            ${!row.page_name
              ? `<span class="pill-badge badge-unlinked">Sin vínculo</span>`
              : `<input type="text" class="price-input ${isEdited ? "is-edited" : ""}" value="${escapeHtml(formatMoney(row.active_price))}" data-ppid="${row.product_price_id}" />`
            }
          </div>
        </td>
      `;

      bindSelectionRowHover(tr);
      if (state.selectedProductId === row.product_id) {
        applySelectionRow(tr, true, true);
      }

      tr.addEventListener("click", (ev) => {
        if (ev.target.closest("[data-spell-pid], [data-portion-pid]")) return;
        selectProductRow(row.product_id);
      });

      const portionBtn = tr.querySelector(".portion-chip-btn");
      if (portionBtn) portionBtn.addEventListener("click", (ev) => {
        ev.stopPropagation();
        openPortionPopover(portionBtn, row);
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
        bindNumericPriceInput(input, false);
        input.addEventListener("focus", () => {
          const raw = parseNumeric(row.active_price);
          if (raw !== null) input.value = String(raw);
          input.select();
        });
        input.addEventListener("keydown", (e) => {
          if (e.key === "Tab") {
            const inputs = Array.from(document.querySelectorAll("#previewTableBody .price-input"));
            const pos = inputs.indexOf(input);
            const target = inputs[pos + (e.shiftKey ? -1 : 1)];
            if (target) {
              e.preventDefault();
              input.blur();
              target.focus();
              target.select();
            }
            return;
          }
          if (e.key === "Enter") {
            const inputs = Array.from(document.querySelectorAll("#previewTableBody .price-input"));
            const pos = inputs.indexOf(input);
            const next = pos >= 0 ? inputs[pos + 1] : null;
            input.blur();
            if (next) { next.focus(); next.select(); }
          }
          if (e.key === "Escape") { input.value = formatMoney(row.active_price); input.blur(); }
        });
        input.addEventListener("blur", async () => {
          const rawStr = input.value.trim();
          const currentNum = parseNumeric(row.active_price);
          if (!rawStr || parseNumeric(rawStr) === currentNum) {
            input.value = formatMoney(row.active_price);
            return;
          }
          const res = await api("edit_cell", row.product_price_id, rawStr, state.roundingRule, true);
          if (res.ok) {
            row.active_price = res.new_price;
            input.value = formatMoney(res.new_price);
            input.classList.add("is-edited", "is-flash");
            setTimeout(() => input.classList.remove("is-flash"), 750);
            updateLastEditBar(row, res.old_price, res.new_price);
            scheduleLiveProofRefresh();
            loadOverflowFlags();
          } else {
            toast(res.error || "Precio inválido", true);
            input.value = formatMoney(row.active_price);
          }
        });
      }

      tbody.appendChild(tr);
    }

    // Entrada escalonada real con Motion.dev (Selection List + dirección Liquid Tabs)
    if (shouldStagger) {
      const M = motionLib();
      const enteredRows = Array.from(tbody.querySelectorAll("tr[data-pid]")).slice(0, 14);
      if (M && enteredRows.length) {
        const swatches = enteredRows.map((r) => r.querySelector(".psel-swatch")).filter(Boolean);
        const startX = pendingMenuDir ? pendingMenuDir * 16 : -11;
        const delayFn = typeof M.stagger === "function" ? M.stagger(0.036, { startDelay: 0.02 }) : 0;
        M.animate(
          enteredRows,
          { opacity: [0, 1], x: [startX, 0] },
          { type: "spring", stiffness: 310, damping: 26, delay: delayFn }
        );
        if (swatches.length) {
          M.animate(
            swatches,
            { scale: [0.52, 1] },
            { type: "spring", stiffness: 420, damping: 20, delay: delayFn }
          );
        }
      }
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
    const unifyBtn = $("btnOpenUnifyVariants");
    if (unifyBtn) unifyBtn.hidden = state.categories.length < 2;
    if (!state.activeBrand || !state.categories.length) return;
    const query = $("sheetSearch").value.trim() || null;
    // Token monótono: si el usuario cambia de celda o de página muy rápido, la respuesta
    // vieja se descarta en vez de sobreescribir la tabla que ya se re-renderizó.
    const seq = (state.sheetLoadSeq = (Number(state.sheetLoadSeq) || 0) + 1);

    // Cargar todas las categorías de la marca activa en paralelo
    const results = await Promise.all(
      state.categories.map((cat) =>
        api("list_sheet_rows", state.activeBrand.code, cat.code, state.activeMenu, null, query)
      )
    );
    if (seq !== state.sheetLoadSeq) return;

    // Si una categoría falla, no se reconstruye a medias: se conserva la tabla actual.
    const failed = results.find((res) => !res || !res.ok);
    if (failed) {
      toast((failed && failed.error) || "No se pudieron cargar todos los precios", true, "sheet_load");
      return;
    }

    const byProduct = new Map();
    const order = [];

    results.forEach((res, cIdx) => {
      if (!res || !res.ok) return;
      const cat = state.categories[cIdx];
      for (const r of (res.rows || [])) {
        const key = `${r.product_id}::${r.price_label || ""}`;
        if (!byProduct.has(key)) {
          const item = {
            key,
            product_id: r.product_id,
            price_label: r.price_label,
            display_name: r.display_name,
            portion: r.portion,
            section: r.section || "General",
            page_name: r.page_name,
            base_price: r.base_price,
            pricesByCat: {},
            metaByCat: {},
          };
          byProduct.set(key, item);
          order.push(item);
        }
        const item = byProduct.get(key);
        const meta = {
          template_id: r.template_id,
          page_name: r.page_name,
          page_slug: r.page_slug,
          page_number: Number.isFinite(r.page_number) ? r.page_number : pageNumberFromName(r.page_name),
          visual_order: r.visual_order,
          slot_id: r.slot_id,
          menu_type: r.menu_type,
        };
        item.metaByCat[cat.code] = meta;
        const activeMeta = state.activeCategory && cat.code === state.activeCategory.code ? meta : null;
        const linkedMeta = Object.values(item.metaByCat).find((entry) => entry.page_name);
        Object.assign(item, activeMeta || linkedMeta || meta);
        item.pricesByCat[cat.code] = {
          product_price_id: r.product_price_id,
          active_price: r.active_price,
          base_price: r.base_price,
          page_name: r.page_name,
        };
      }
    });

    order.sort(compareSheetRows);
    state.sheetRows = order;
    if (typeof syncSheetPageFilterOptions === "function") syncSheetPageFilterOptions();
    renderSheetGrid();
    if (typeof scheduleSheetProof === "function") scheduleSheetProof(140);
  }

  function syncSheetPageFilterOptions() {
    const el = $("sheetPageFilter");
    const pages = [...new Set(state.sheetRows.map((row) => {
      const meta = sheetJumpMetaForRow(row);
      return meta ? formatSheetPageBtn(meta.page_name) : "Sin vínculo";
    }))];
    if (!pages.includes(state.sheetPageFilter || "all")) state.sheetPageFilter = "all";
    if (!el) return;
    el.innerHTML = `<option value="all">Todas las páginas</option>${pages.map((page) => `<option value="${escapeHtml(page)}">${escapeHtml(page)}</option>`).join("")}`;
    el.value = state.sheetPageFilter;
    el.classList.toggle("is-active", state.sheetPageFilter !== "all");
  }

  function rowMatchesSheetFilter(row) {
    const pageFilter = state.sheetPageFilter || "all";
    if (pageFilter !== "all" && typeof sheetJumpMetaForRow === "function" && typeof formatSheetPageBtn === "function") {
      const meta = sheetJumpMetaForRow(row);
      const pageLabel = meta ? formatSheetPageBtn(meta.page_name) : "Sin vínculo";
      if (pageLabel !== pageFilter) return false;
    }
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
    if (filter === "overflow") {
      return entries.some((e) => e && state.overflowFlags[e.product_price_id]);
    }
    if (filter === "unlinked") {
      return entries.some((e) => !e.page_name);
    }
    return true;
  }

  function sheetPrimaryCatCode() {
    const cats = state.categories;
    const selCat = state.selStart && state.selStart.c != null ? cats[state.selStart.c] : null;
    if (selCat) return selCat.code;
    if (state.activeCategory) return state.activeCategory.code;
    return cats.length ? cats[0].code : null;
  }

  function nextVisibleSheetRow(r) {
    for (let i = r + 1; i < state.sheetRows.length; i += 1) {
      if (rowMatchesSheetFilter(state.sheetRows[i])) return i;
    }
    return -1;
  }

  function computeRowVariationPct(row, primaryCatCode) {
    const entry = primaryCatCode ? row.pricesByCat[primaryCatCode] : null;
    const val = entry ? entry.active_price : null;
    const base = entry ? entry.base_price : row.base_price;
    if (val === null || base === null) return null;
    const b = parseNumeric(base);
    const v = parseNumeric(val);
    return b && v !== null ? ((v - b) / b) * 100 : null;
  }

  function variationPillHtml(varPct) {
    if (varPct === null) return `<span class="var-pill var-zero">—</span>`;
    if (varPct > 0.05) return `<span class="var-pill var-up">+${varPct.toFixed(1)}%</span>`;
    if (varPct < -0.05) return `<span class="var-pill var-down">${varPct.toFixed(1)}%</span>`;
    return `<span class="var-pill var-zero">0.0%</span>`;
  }

  let lastVariationCatCode = null;

  function refreshSheetVariationPills() {
    const primaryCat = sheetPrimaryCatCode();
    if (primaryCat === lastVariationCatCode) return;
    lastVariationCatCode = primaryCat;
    document.querySelectorAll("#sheetTableBody td.col-var-cell").forEach((td) => {
      const row = state.sheetRows[Number(td.dataset.r)];
      if (row) td.innerHTML = variationPillHtml(computeRowVariationPct(row, primaryCat));
    });
  }

  function formatSheetPageBtn(pageName) {
    const clean = String(pageName || "").trim().replace(/\s+/g, " ");
    const match = clean.match(/^(?:p[aá]gina|pag)\s*(\d+)/i);
    return match ? `Pag ${match[1]}` : clean;
  }

  function sheetJumpMetaForRow(row) {
    const metaByCat = row.metaByCat || {};
    const codes = [...new Set([
      state.activeCategory ? state.activeCategory.code : null,
      ...state.categories.map((cat) => cat.code),
      ...Object.keys(metaByCat),
    ].filter(Boolean))];
    for (const code of codes) {
      const meta = metaByCat[code];
      if (meta && meta.page_name) {
        return { catCode: code, ...meta, menu: meta.menu_type || state.activeMenu };
      }
    }
    return null;
  }

  function sheetProofMetaForSelection() {
    const cats = state.categories || [];
    const selected = state.selStart;
    const selectedCol = selected ? Number(selected.c) : NaN;
    const cat = Number.isInteger(selectedCol) && selectedCol >= 0
      ? cats[selectedCol]
      : state.activeCategory;
    const validMeta = (meta, catCode) => {
      if (!meta || !catCode || meta.template_id === null || meta.template_id === undefined || !meta.page_slug) {
        return null;
      }
      return { ...meta, catCode, menu: meta.menu_type || state.activeMenu };
    };
    const exactMeta = (row, catCode) => row && catCode
      ? validMeta((row.metaByCat || {})[catCode], catCode)
      : null;

    if (selected) {
      const r = Number(selected.r);
      const row = Number.isInteger(r) && r >= 0 ? state.sheetRows[r] : null;
      if (!row) return null;
      if (Number.isInteger(selectedCol) && selectedCol >= 0 && cat) {
        const exact = exactMeta(row, cat.code);
        return exact
          ? { row, meta: exact }
          : { row, meta: null, missingInCat: cat.code };
      }
      const fallback = sheetJumpMetaForRow(row);
      const meta = fallback ? validMeta(fallback, fallback.catCode) : null;
      return meta ? { row, meta } : null;
    }

    const firstCat = cat || cats[0];
    for (const row of state.sheetRows || []) {
      if (!rowMatchesSheetFilter(row)) continue;
      const meta = exactMeta(row, firstCat && firstCat.code);
      if (meta) return { row, meta };
    }
    return null;
  }

  function applySheetProofWidth(rawWidth, persist = true) {
    const parsed = Number(rawWidth);
    const width = Math.max(300, Math.min(780, Math.round(Number.isFinite(parsed) ? parsed : 360)));
    state.sheetProofWidth = width;
    const split = $("sheetMainSplit");
    if (split) split.style.setProperty("--sheet-proof-width", `${width}px`);
    const splitter = $("sheetProofSplitter");
    if (splitter) splitter.setAttribute("aria-valuenow", String(width));
    if (persist) saveSheetLayout();
  }

  function sheetProofPagesForCat(catCode) {
    const pagesByKey = new Map();
    for (const row of state.sheetRows || []) {
      const meta = (row.metaByCat || {})[catCode];
      if (!meta || meta.template_id === null || meta.template_id === undefined || !meta.page_slug) continue;
      const key = `${meta.template_id}:${meta.page_slug}`;
      if (!pagesByKey.has(key)) {
        pagesByKey.set(key, { ...meta, catCode, menu: meta.menu_type || state.activeMenu });
      }
    }
    const pageNumber = (meta) => {
      const stored = Number(meta.page_number);
      if (Number.isFinite(stored)) return stored;
      const match = String(meta.page_name || meta.page_slug || "").match(/\d+/);
      return match ? Number(match[1]) : Infinity;
    };
    return [...pagesByKey.values()].sort((a, b) => {
      const byNumber = pageNumber(a) - pageNumber(b);
      if (byNumber) return byNumber;
      return String(a.page_slug).localeCompare(String(b.page_slug), "es", { numeric: true });
    });
  }

  function sheetProofContextForSelection() {
    const selection = sheetProofMetaForSelection();
    if (!selection) return null;
    const catCode = selection.meta ? selection.meta.catCode : selection.missingInCat;
    if (!catCode) return null;
    const pages = sheetProofPagesForCat(catCode);
    let meta = selection.meta;
    const override = state.sheetProofPageOverride;
    if (override && override.catCode === catCode) {
      const overridden = pages.find((page) =>
        String(page.template_id) === String(override.template_id)
        && String(page.page_slug) === String(override.page_slug)
      );
      if (overridden) meta = overridden;
    }
    const pageIndex = meta
      ? pages.findIndex((page) =>
        String(page.template_id) === String(meta.template_id)
        && String(page.page_slug) === String(meta.page_slug)
      )
      : -1;
    return { selection, catCode, pages, meta, pageIndex };
  }

  function updateSheetProofPager(context) {
    const label = $("sheetProofPageLabel");
    const prev = $("btnSheetProofPrevPage");
    const next = $("btnSheetProofNextPage");
    const orig = $("btnSheetProofOrig");
    const guides = $("btnSheetProofGuides");
    const total = context ? context.pages.length : 0;
    const index = context ? context.pageIndex : -1;
    if (label) label.textContent = total ? `Pag ${index >= 0 ? index + 1 : "—"} / ${total}` : "Pag — / —";
    if (prev) prev.disabled = index <= 0;
    if (next) next.disabled = !total || (index >= 0 && index >= total - 1);
    if (orig) orig.disabled = !(context && context.meta);
    if (guides) guides.disabled = !(context && context.meta);
  }

  function normalizeWheelDelta(event, axis) {
    const raw = Number(event[axis] || 0);
    const unit = event.deltaMode === 1 ? 16 : event.deltaMode === 2 ? (window.innerHeight || 800) : 1;
    return raw * unit;
  }

  function clampSheetProofPan() {
    const viewport = $("sheetProofViewport");
    const paper = $("sheetProofPaper");
    if (!viewport || !paper) return;
    const viewW = viewport.clientWidth;
    const viewH = viewport.clientHeight;
    if (!viewW || !viewH) return;
    const paperW = (paper.offsetWidth || viewW) * state.sheetProofZoom;
    const paperH = (paper.offsetHeight || viewH) * state.sheetProofZoom;
    const maxX = Math.max(0, (paperW - viewW) / 2 + Math.min(viewW * 0.25, paperW * 0.25));
    const maxY = Math.max(0, (paperH - viewH) / 2 + Math.min(viewH * 0.25, paperH * 0.25));
    state.sheetProofPanX = Math.max(-maxX, Math.min(maxX, state.sheetProofPanX));
    state.sheetProofPanY = Math.max(-maxY, Math.min(maxY, state.sheetProofPanY));
  }

  function applySheetProofTransform() {
    const canvas = $("sheetProofCanvas");
    const viewport = $("sheetProofViewport");
    if (canvas) {
      if (typeof clampSheetProofPan === "function") clampSheetProofPan();
      canvas.style.transform = `translate3d(${state.sheetProofPanX}px, ${state.sheetProofPanY}px, 0) scale(${state.sheetProofZoom})`;
    }
    if (viewport) viewport.classList.toggle("is-can-pan", state.sheetProofZoom > 1);
    const label = $("btnSheetProofZoomReset");
    if (label) label.textContent = `${Math.round(state.sheetProofZoom * 100)}%`;
    const range = $("sheetProofZoomRange");
    if (range) range.value = String(state.sheetProofZoom);
  }

  function scheduleSheetProofTransform() {
    if (!sheetProofZoomFrame) {
      sheetProofZoomFrame = requestAnimationFrame(() => {
        sheetProofZoomFrame = 0;
        applySheetProofTransform();
      });
    }
  }

  function setSheetProofZoom(next, focalClientX = null, focalClientY = null, defer = false) {
    const previous = state.sheetProofZoom || 1;
    const clamped = Math.max(0.5, Math.min(3.5, Math.round(Number(next) * 100) / 100));
    if (!Number.isFinite(clamped)) return;
    if (focalClientX !== null && focalClientY !== null) {
      const viewport = $("sheetProofViewport");
      const rect = viewport ? viewport.getBoundingClientRect() : null;
      if (rect) {
        const cx = focalClientX - (rect.left + rect.width / 2);
        const cy = focalClientY - (rect.top + rect.height / 2);
        const ratio = clamped / previous;
        state.sheetProofPanX = cx - (cx - state.sheetProofPanX) * ratio;
        state.sheetProofPanY = cy - (cy - state.sheetProofPanY) * ratio;
      }
    } else if (clamped <= 1) {
      state.sheetProofPanX = 0;
      state.sheetProofPanY = 0;
    }
    state.sheetProofZoom = clamped;
    if (defer) scheduleSheetProofTransform();
    else applySheetProofTransform();
  }

  // Rectángulo del producto seleccionado sobre la vista previa de la Hoja.
  // Cachea las ligas por página para que moverse entre filas no vuelva a pedirlas.
  function clearSheetLinksOverlay() {
    const overlay = $("sheetLinksOverlay");
    if (!overlay) return;
    overlay.innerHTML = "";
    overlay.hidden = true;
  }

  function sheetSelectedTarget() {
    const selected = state.selectedCells || [];
    if (selected.length === 1 && selected[0].row) {
      const cell = selected[0];
      const meta = (cell.row.metaByCat || {})[cell.catCode];
      return {
        productId: cell.row.product_id,
        slotId: meta && meta.slot_id != null ? meta.slot_id : cell.row.slot_id,
      };
    }
    const sel = state.selStart;
    const row = sel ? (state.sheetRows || [])[Number(sel.r)] : null;
    if (row) {
      const cat = Number.isInteger(Number(sel.c)) ? (state.categories || [])[Number(sel.c)] : state.activeCategory;
      const meta = cat ? (row.metaByCat || {})[cat.code] : null;
      return {
        productId: row.product_id,
        slotId: meta && meta.slot_id != null ? meta.slot_id : row.slot_id,
      };
    }
    const fallback = typeof sheetProofMetaForSelection === "function" ? sheetProofMetaForSelection() : null;
    if (fallback && fallback.row) {
      return {
        productId: fallback.row.product_id,
        slotId: fallback.meta && fallback.meta.slot_id != null ? fallback.meta.slot_id : fallback.row.slot_id,
      };
    }
    return { productId: null, slotId: null };
  }

  function sheetSelectedProductId() {
    return sheetSelectedTarget().productId;
  }

  function sheetLinkPairForProduct(payload, productId, slotId = null) {
    if (!payload || !payload.ok || (productId === null || productId === undefined) && (slotId === null || slotId === undefined)) {
      return null;
    }
    const groups = payload.groups || payload.link_groups || [];
    if (slotId !== null && slotId !== undefined) {
      for (const group of groups) {
        const bySlot = (group.pairs || []).find((entry) =>
          (entry.slot_db_id !== null && entry.slot_db_id !== undefined && String(entry.slot_db_id) === String(slotId))
          || (entry.slot_id !== null && entry.slot_id !== undefined && String(entry.slot_id) === String(slotId))
        );
        if (bySlot) return bySlot;
      }
    }
    if (productId === null || productId === undefined) return null;
    for (const group of groups) {
      const pair = (group.pairs || []).find((entry) => String(entry.product_id) === String(productId));
      if (pair) return pair;
    }
    return null;
  }

  function paintSheetLinksOverlay(payload) {
    const overlay = $("sheetLinksOverlay");
    if (!overlay) return;
    overlay.innerHTML = "";
    const target = sheetSelectedTarget();
    const pair = sheetLinkPairForProduct(payload, target.productId, target.slotId);
    const valid = (box) => !!box && Number(box.w) > 0 && Number(box.h) > 0;
    if (!pair || !valid(pair.price_box)) {
      overlay.hidden = true;
      return;
    }
    const boxes = [valid(pair.dish_box) ? pair.dish_box : null, pair.price_box].filter(Boolean);
    const left = Math.min(...boxes.map((b) => Number(b.x)));
    const top = Math.min(...boxes.map((b) => Number(b.y)));
    const right = Math.max(...boxes.map((b) => Number(b.x) + Number(b.w)));
    const bottom = Math.max(...boxes.map((b) => Number(b.y) + Number(b.h)));
    const box = document.createElement("div");
    box.className = "sheet-link-box";
    box.style.left = `${left * 100}%`;
    box.style.top = `${top * 100}%`;
    box.style.width = `${Math.max(0.5, (right - left) * 100)}%`;
    box.style.height = `${Math.max(0.5, (bottom - top) * 100)}%`;
    ["is-tl", "is-tr", "is-bl", "is-br"].forEach((corner) => {
      const dot = document.createElement("span");
      dot.className = `sheet-link-corner ${corner}`;
      box.appendChild(dot);
    });
    overlay.appendChild(box);
    if (Number.isFinite(Number(pair.baseline_y))) {
      const base = document.createElement("div");
      base.className = "sheet-link-baseline";
      base.style.top = `${Number(pair.baseline_y) * 100}%`;
      overlay.appendChild(base);
    }
    overlay.hidden = false;
  }

  function requestSheetLinksOverlay(meta) {
    const overlay = $("sheetLinksOverlay");
    if (!overlay || !meta || meta.template_id === null || meta.template_id === undefined || !meta.page_slug) {
      clearSheetLinksOverlay();
      return;
    }
    const key = `${meta.template_id}::${meta.page_slug}`;
    const cached = sheetLinkGroupsCache.get(key);
    if (cached) {
      paintSheetLinksOverlay(cached);
      return;
    }
    const seq = ++sheetLinksSeq;
    api("get_page_link_groups", meta.template_id, meta.page_slug).then((res) => {
      if (seq !== sheetLinksSeq) return;
      if (res && res.ok) sheetLinkGroupsCache.set(key, res);
      paintSheetLinksOverlay(res);
    }).catch(() => {
      if (seq === sheetLinksSeq) clearSheetLinksOverlay();
    });
  }

  async function loadSheetProofGuides(meta) {
    const overlay = $("sheetProofGuidesOverlay");
    const seq = ++sheetProofGuidesSeq;
    if (!overlay) return;
    if (!state.sheetProofGuides || !meta) {
      overlay.hidden = true;
      overlay.innerHTML = "";
      return;
    }
    try {
      const res = await api("get_guides", meta.template_id, meta.page_slug);
      if (seq !== sheetProofGuidesSeq) return;
      if (!res || !res.ok) {
        overlay.hidden = true;
        overlay.innerHTML = "";
        return;
      }
      overlay.innerHTML = "";
      const verticals = res.vertical_guides || res.columns || [];
      const horizontals = res.horizontal_guides || res.baselines || [];
      for (const guide of verticals) {
        const pct = typeof guide === "number" ? guide * 100 : (guide.x_norm ?? guide.norm ?? 0) * 100;
        if (pct > 0 && pct < 100) {
          const line = document.createElement("div");
          line.className = "guide-v";
          line.style.left = `${pct}%`;
          overlay.appendChild(line);
        }
      }
      const seenH = new Set();
      for (const guide of horizontals) {
        const pct = typeof guide === "number" ? guide * 100 : (guide.y_norm ?? guide.baseline_norm ?? guide.norm ?? 0) * 100;
        // Guía acotada a su columna; sin x_start/x_end se dibuja de ancho completo.
        const xStart = Math.min(1, Math.max(0, typeof guide === "number" ? NaN : Number(guide.x_start_norm)));
        const xEnd = Math.min(1, Math.max(0, typeof guide === "number" ? NaN : Number(guide.x_end_norm)));
        const bounded = Number.isFinite(xStart) && Number.isFinite(xEnd) && xEnd > xStart;
        if (pct > 0 && pct < 100) {
          const key = bounded
            ? `${Math.round(pct * 10)}:${Math.round(xStart * 20)}:${Math.round(xEnd * 20)}`
            : Math.round(pct * 10);
          if (seenH.has(key)) continue;
          seenH.add(key);
          const line = document.createElement("div");
          line.className = "guide-h";
          line.style.top = `${pct}%`;
          if (bounded) {
            line.style.left = `${xStart * 100}%`;
            line.style.width = `${(xEnd - xStart) * 100}%`;
            line.style.right = "auto";
          }
          overlay.appendChild(line);
        }
      }
      overlay.hidden = false;
    } catch (_error) {
      if (seq !== sheetProofGuidesSeq) return;
      overlay.hidden = true;
      overlay.innerHTML = "";
    }
  }

  function renderSheetProofGuides(res) {
    const overlay = $("sheetProofGuidesOverlay");
    if (!overlay) return;
    if (!res || !res.ok) {
      overlay.hidden = true;
      overlay.innerHTML = "";
      return;
    }
    overlay.innerHTML = "";
    const verticals = res.vertical_guides || res.columns || [];
    const horizontals = res.horizontal_guides || res.baselines || [];
    for (const guide of verticals) {
      const pct = typeof guide === "number" ? guide * 100 : (guide.x_norm ?? guide.norm ?? 0) * 100;
      if (pct > 0 && pct < 100) {
        const line = document.createElement("div");
        line.className = "guide-v";
        line.style.left = `${pct}%`;
        overlay.appendChild(line);
      }
    }
    const seenH = new Set();
    for (const guide of horizontals) {
      const pct = typeof guide === "number" ? guide * 100 : (guide.y_norm ?? guide.baseline_norm ?? guide.norm ?? 0) * 100;
      // Guía acotada a su columna; sin x_start/x_end se dibuja de ancho completo.
      const xStart = Math.min(1, Math.max(0, typeof guide === "number" ? NaN : Number(guide.x_start_norm)));
      const xEnd = Math.min(1, Math.max(0, typeof guide === "number" ? NaN : Number(guide.x_end_norm)));
      const bounded = Number.isFinite(xStart) && Number.isFinite(xEnd) && xEnd > xStart;
      if (pct > 0 && pct < 100) {
        const key = bounded
          ? `${Math.round(pct * 10)}:${Math.round(xStart * 20)}:${Math.round(xEnd * 20)}`
          : Math.round(pct * 10);
        if (seenH.has(key)) continue;
        seenH.add(key);
        const line = document.createElement("div");
        line.className = "guide-h";
        line.style.top = `${pct}%`;
        if (bounded) {
          line.style.left = `${xStart * 100}%`;
          line.style.width = `${(xEnd - xStart) * 100}%`;
          line.style.right = "auto";
        }
        overlay.appendChild(line);
      }
    }
    overlay.hidden = false;
  }

  function initSheetProofControls() {
    applySheetProofWidth(state.sheetProofWidth, false);
    applySheetProofTransform();

    const splitter = $("sheetProofSplitter");
    const split = $("sheetMainSplit");
    if (splitter && split) {
      let resizing = false;
      let splitRect = null;
      let pendingClientX = null;
      let resizeFrame = 0;
      const flushWidth = () => {
        resizeFrame = 0;
        if (!resizing || pendingClientX === null || !splitRect || !splitRect.width) return;
        applySheetProofWidth(splitRect.right - pendingClientX, false);
        pendingClientX = null;
      };
      const queueWidth = (clientX) => {
        pendingClientX = clientX;
        if (!resizeFrame) resizeFrame = requestAnimationFrame(flushWidth);
      };
      const endResize = (persist = false) => {
        if (!resizing) return;
        flushWidth();
        resizing = false;
        splitRect = null;
        splitter.classList.remove("is-dragging");
        document.body.classList.remove("is-resizing-split");
        if (persist) saveSheetLayout();
      };
      splitter.addEventListener("pointerdown", (event) => {
        if (event.button !== 0) return;
        event.preventDefault();
        resizing = true;
        splitRect = split.getBoundingClientRect();
        splitter.classList.add("is-dragging");
        document.body.classList.add("is-resizing-split");
        if (splitter.setPointerCapture) {
          try { splitter.setPointerCapture(event.pointerId); } catch (_error) {}
        }
        queueWidth(event.clientX);
      });
      splitter.addEventListener("pointermove", (event) => {
        if (resizing) queueWidth(event.clientX);
      });
      splitter.addEventListener("pointerup", (event) => {
        if (splitter.releasePointerCapture) {
          try { splitter.releasePointerCapture(event.pointerId); } catch (_error) {}
        }
        endResize(true);
      });
      splitter.addEventListener("pointercancel", () => endResize(false));
      splitter.addEventListener("dblclick", (event) => {
        event.preventDefault();
        applySheetProofWidth(360);
      });
      splitter.addEventListener("keydown", (event) => {
        const step = event.shiftKey ? 40 : 10;
        if (event.key === "ArrowLeft") {
          event.preventDefault();
          applySheetProofWidth(state.sheetProofWidth - step);
        } else if (event.key === "ArrowRight") {
          event.preventDefault();
          applySheetProofWidth(state.sheetProofWidth + step);
        } else if (event.key === "Home" || event.key === "Enter") {
          event.preventDefault();
          applySheetProofWidth(360);
        }
      });
      window.addEventListener("blur", () => endResize(false));
    }

    $("btnSheetProofZoomOut").addEventListener("click", () => { clearSheetProofInteraction(); setSheetProofZoom(state.sheetProofZoom - 0.25); });
    $("btnSheetProofZoomIn").addEventListener("click", () => { clearSheetProofInteraction(); setSheetProofZoom(state.sheetProofZoom + 0.25); });
    $("btnSheetProofZoomReset").addEventListener("click", () => { clearSheetProofInteraction(); setSheetProofZoom(1); });
    $("sheetProofZoomRange").addEventListener("input", (event) => {
      pulseSheetProofInteraction("is-zooming");
      setSheetProofZoom(Number(event.target.value), null, null, true);
    });

    const viewport = $("sheetProofViewport");
    let sheetInteractTimer = null;
    const clearSheetProofInteraction = () => {
      clearTimeout(sheetInteractTimer);
      sheetInteractTimer = null;
      viewport.classList.remove("is-interacting", "is-panning", "is-zooming");
    };
    const pulseSheetProofInteraction = (kind) => {
      viewport.classList.remove("is-panning", "is-zooming");
      viewport.classList.add("is-interacting", kind);
      clearTimeout(sheetInteractTimer);
      sheetInteractTimer = setTimeout(() => {
        viewport.classList.remove("is-interacting", kind);
        sheetInteractTimer = null;
      }, 180);
    };
    viewport.addEventListener("wheel", (event) => {
      if (!event.altKey && !event.ctrlKey) return;
      event.preventDefault();
      const delta = normalizeWheelDelta(event, "deltaY");
      if (!delta) return;
      const factor = Math.exp(-delta * 0.0025);
      pulseSheetProofInteraction("is-zooming");
      setSheetProofZoom(state.sheetProofZoom * factor, event.clientX, event.clientY, true);
    }, { passive: false });

    let dragging = false;
    let dragStartX = 0;
    let dragStartY = 0;
    let sheetProofHovered = false;
    const panel = $("sheetProofPanel");
    if (panel) {
      panel.addEventListener("mouseenter", () => { sheetProofHovered = true; });
      panel.addEventListener("mouseleave", () => { sheetProofHovered = false; });
      panel.addEventListener("mousedown", () => {
        const active = document.activeElement;
        if (active && (active.id === "formulaInput" || active.id === "sheetSearch")) {
          active.blur();
        }
      });
    }
    const releaseSpacePan = () => {
      state.sheetProofSpaceHeld = false;
      viewport.classList.remove("is-space-pan");
      if (!dragging) viewport.classList.remove("is-dragging");
    };
    window.addEventListener("keydown", (event) => {
      if (event.code !== "Space" || state.view !== "sheet" || !state.sheetProofOpen) return;
      const active = document.activeElement;
      const tag = active && active.tagName;
      const inSheetPreview = sheetProofHovered || (panel && active && panel.contains(active));
      const inFormulaBar = active && active.id === "formulaInput";
      if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") {
        if (inSheetPreview || (inFormulaBar && !formulaInputUserEdited)) {
          active.blur();
        } else {
          return;
        }
      }
      event.preventDefault();
      state.sheetProofSpaceHeld = true;
      viewport.classList.add("is-space-pan");
    }, true);
    window.addEventListener("keyup", (event) => {
      if (event.code === "Space") releaseSpacePan();
    });
    window.addEventListener("blur", () => {
      releaseSpacePan();
      stopPan();
    });
    viewport.addEventListener("mousedown", (event) => {
      const canPan = event.button === 1 || (event.button === 0 && (state.sheetProofZoom > 1 || state.sheetProofSpaceHeld));
      if (!canPan) return;
      event.preventDefault();
      dragging = true;
      dragStartX = event.clientX - state.sheetProofPanX;
      dragStartY = event.clientY - state.sheetProofPanY;
      viewport.classList.add("is-dragging", "is-panning", "is-interacting");
    });
    viewport.addEventListener("auxclick", (event) => {
      if (event.button === 1) event.preventDefault();
    });
    window.addEventListener("mousemove", (event) => {
      if (!dragging) return;
      state.sheetProofPanX = event.clientX - dragStartX;
      state.sheetProofPanY = event.clientY - dragStartY;
      scheduleSheetProofTransform();
    });
    function stopPan() {
      if (!dragging) return;
      dragging = false;
      applySheetProofTransform();
      viewport.classList.remove("is-dragging", "is-panning", "is-interacting");
    }
    window.addEventListener("mouseup", stopPan);
    document.addEventListener("mouseleave", stopPan);

    const stepPage = (delta) => {
      const context = sheetProofContextForSelection();
      if (!context || !context.pages.length) return;
      const nextIndex = Math.max(0, Math.min(context.pages.length - 1, context.pageIndex + delta));
      state.sheetProofPageOverride = { ...context.pages[nextIndex] };
      renderSheetProof(true);
    };
    $("btnSheetProofPrevPage").addEventListener("click", () => stepPage(-1));
    $("btnSheetProofNextPage").addEventListener("click", () => stepPage(1));
    $("btnSheetProofOrig").addEventListener("click", () => {
      setSheetProofOriginal(!state.sheetProofShowOriginal);
    });
    $("btnSheetProofGuides").addEventListener("click", () => {
      state.sheetProofGuides = !state.sheetProofGuides;
      $("btnSheetProofGuides").setAttribute("aria-pressed", String(state.sheetProofGuides));
      renderSheetProof();
    });
  }

  function syncSheetProofPanel() {
    const open = !!state.sheetProofOpen;
    const panel = $("sheetProofPanel");
    const split = $("sheetMainSplit");
    const splitter = $("sheetProofSplitter");
    const toggle = $("btnToggleSheetPreview");
    if (panel) panel.hidden = !open;
    if (split) split.classList.toggle("is-proof-open", open);
    if (splitter) splitter.hidden = !open;
    applySheetProofWidth(state.sheetProofWidth, false);
    if (toggle) {
      toggle.classList.toggle("is-toggled", open);
      toggle.setAttribute("aria-pressed", open ? "true" : "false");
    }
    if (!open) {
      sheetProofSeq += 1;
      sheetProofGuidesSeq += 1;
      clearTimeout(sheetProofTimer);
      sheetProofTimer = null;
      const loader = $("sheetProofLoader");
      if (loader) loader.hidden = true;
    }
  }

  function setSheetProofOpen(open) {
    state.sheetProofOpen = !!open;
    if (!open && typeof clearSheetLinksOverlay === "function") clearSheetLinksOverlay();
    syncSheetProofPanel();
    saveSheetLayout();
    if (open) scheduleSheetProof(0);
  }

  function scheduleSheetProof(delayMs = 40, force = false) {
    clearTimeout(sheetProofTimer);
    sheetProofTimer = null;
    const seq = ++sheetProofSeq;
    const loader = $("sheetProofLoader");
    if (state.view !== "sheet" || !state.sheetProofOpen) {
      if (loader) loader.hidden = true;
      return;
    }
    sheetProofTimer = setTimeout(() => {
      if (seq !== sheetProofSeq) return;
      sheetProofTimer = null;
      renderSheetProof(force);
    }, Math.max(0, Number(delayMs) || 0));
  }

  async function renderSheetProof(force = false) {
    const image = $("sheetProofImage");
    const loader = $("sheetProofLoader");
    const empty = $("sheetProofEmpty");
    const metaLabel = $("sheetProofMeta");
    const expand = $("btnSheetProofExpand");
    if (state.view !== "sheet" || !state.sheetProofOpen) {
      sheetProofSeq += 1;
      clearTimeout(sheetProofTimer);
      sheetProofTimer = null;
      if (loader) loader.hidden = true;
      if (typeof clearSheetLinksOverlay === "function") clearSheetLinksOverlay();
      return;
    }

    const context = sheetProofContextForSelection();
    updateSheetProofPager(context);
    if (!context) {
      sheetProofSeq += 1;
      sheetProofGuidesSeq += 1;
      clearTimeout(sheetProofTimer);
      sheetProofTimer = null;
      lastSheetProofKey = "";
      if (loader) loader.hidden = true;
      if (image) image.hidden = true;
      if (empty) {
        empty.hidden = false;
        empty.textContent = "Selecciona un platillo vinculado para ver su página en vivo";
      }
      if (metaLabel) metaLabel.textContent = "Sin vínculo";
      if (expand) expand.disabled = true;
      loadSheetProofGuides(null);
      if (typeof clearSheetLinksOverlay === "function") clearSheetLinksOverlay();
      return;
    }

    const { meta } = context;
    if (!meta) {
      sheetProofSeq += 1;
      sheetProofGuidesSeq += 1;
      clearTimeout(sheetProofTimer);
      sheetProofTimer = null;
      lastSheetProofKey = "";
      if (loader) loader.hidden = true;
      if (image) image.hidden = true;
      if (empty) {
        empty.hidden = false;
        empty.textContent = `Este platillo no está en la carta de ${context.catCode}`;
      }
      if (metaLabel) metaLabel.textContent = `${context.catCode} · Sin vínculo`;
      if (expand) expand.disabled = true;
      loadSheetProofGuides(null);
      if (typeof clearSheetLinksOverlay === "function") clearSheetLinksOverlay();
      return;
    }
    const pageLabel = formatSheetPageBtn(meta.page_name)
      || String(meta.page_slug || "").replace(/^pag\s*(\d+)$/i, "Pag $1")
      || "Vista previa";
    if (metaLabel) metaLabel.textContent = `${pageLabel} · ${meta.catCode}`;
    if (empty) empty.hidden = true;
    if (expand) expand.disabled = false;

    const icc = state.activeIcc || null;
    const key = JSON.stringify([meta.template_id, meta.catCode, meta.page_slug, icc, !!state.sheetProofShowOriginal, sheetPriceRev]);
    if (!force && key === lastSheetProofKey) {
      if (image) image.hidden = false;
      loadSheetProofGuides(meta);
      if (typeof requestSheetLinksOverlay === "function") requestSheetLinksOverlay(meta);
      return;
    }

    const seq = ++sheetProofSeq;
    const guideSeq = state.sheetProofGuides ? ++sheetProofGuidesSeq : 0;
    clearTimeout(sheetProofTimer);
    sheetProofTimer = null;
    if (loader) loader.hidden = true;
    const loaderTimer = setTimeout(() => {
      if (seq === sheetProofSeq && state.view === "sheet" && state.sheetProofOpen && loader) {
        loader.hidden = false;
      }
    }, 140);
    sheetProofTimer = loaderTimer;

    try {
      const guidesRequest = state.sheetProofGuides
        ? api("get_guides", meta.template_id, meta.page_slug)
        : Promise.resolve(null);
      const [res, guidesRes] = await Promise.all([
        api("render_preview", meta.template_id, meta.catCode, meta.page_slug, false, icc, !!state.sheetProofShowOriginal),
        guidesRequest,
      ]);
      if (seq !== sheetProofSeq || state.view !== "sheet" || !state.sheetProofOpen) return;
      if (res && res.ok && (res.image_data_uri || res.data_uri)) {
        const url = res.image_data_uri || res.data_uri;
        if (typeof Image !== "undefined") {
          const tmp = new Image();
          tmp.src = url;
          if (typeof tmp.decode === "function") await tmp.decode().catch(() => {});
        }
        if (seq !== sheetProofSeq || state.view !== "sheet" || !state.sheetProofOpen) return;
        await new Promise((resolve) => {
          const apply = () => {
            if (seq !== sheetProofSeq || state.view !== "sheet" || !state.sheetProofOpen) { resolve(); return; }
            image.src = url;
            image.hidden = false;
            empty.hidden = true;
            lastSheetProofKey = key;
            if (state.sheetProofGuides && guideSeq === sheetProofGuidesSeq) renderSheetProofGuides(guidesRes);
            else loadSheetProofGuides(null);
            if (typeof requestSheetLinksOverlay === "function") requestSheetLinksOverlay(meta);
            resolve();
          };
          if (typeof requestAnimationFrame === "function") requestAnimationFrame(apply);
          else apply();
        });
      } else {
        lastSheetProofKey = "";
        image.hidden = true;
        empty.hidden = false;
        empty.textContent = (res && res.error) || "No se pudo mostrar esta página";
        loadSheetProofGuides(null);
        if (typeof clearSheetLinksOverlay === "function") clearSheetLinksOverlay();
        toast(empty.textContent, true, "sheet_proof");
      }
    } catch (error) {
      if (seq !== sheetProofSeq || state.view !== "sheet" || !state.sheetProofOpen) return;
      lastSheetProofKey = "";
      image.hidden = true;
      empty.hidden = false;
      empty.textContent = (error && error.message) || "No se pudo mostrar esta página";
      loadSheetProofGuides(null);
      if (typeof clearSheetLinksOverlay === "function") clearSheetLinksOverlay();
      toast(empty.textContent, true, "sheet_proof");
    } finally {
      clearTimeout(loaderTimer);
      if (sheetProofTimer === loaderTimer) sheetProofTimer = null;
      if (seq === sheetProofSeq && state.view === "sheet" && state.sheetProofOpen && loader) loader.hidden = true;
    }
  }

  function compareSheetRows(a, b) {
    const aMeta = sheetJumpMetaForRow(a);
    const bMeta = sheetJumpMetaForRow(b);
    const aLinked = !!(aMeta && aMeta.page_name);
    const bLinked = !!(bMeta && bMeta.page_name);
    if (aLinked !== bLinked) return aLinked ? -1 : 1;
    if (aLinked) {
      const aPage = aMeta.page_number != null ? Number(aMeta.page_number) : NaN;
      const bPage = bMeta.page_number != null ? Number(bMeta.page_number) : NaN;
      const aPageOrder = Number.isFinite(aPage) ? aPage : Infinity;
      const bPageOrder = Number.isFinite(bPage) ? bPage : Infinity;
      if (aPageOrder !== bPageOrder) return aPageOrder - bPageOrder;
      const aVisual = aMeta.visual_order != null ? Number(aMeta.visual_order) : NaN;
      const bVisual = bMeta.visual_order != null ? Number(bMeta.visual_order) : NaN;
      const aVisualOrder = Number.isFinite(aVisual) ? aVisual : Infinity;
      const bVisualOrder = Number.isFinite(bVisual) ? bVisual : Infinity;
      if (aVisualOrder !== bVisualOrder) return aVisualOrder - bVisualOrder;
    }
    const byName = String(a.display_name || "").localeCompare(String(b.display_name || ""), "es");
    if (byName) return byName;
    const byLabel = String(a.price_label || "").localeCompare(String(b.price_label || ""), "es");
    if (byLabel) return byLabel;
    // Desempate estable por identidad: dos filas iguales nunca deben intercambiarse
    // entre renders (eso reordenaba la tabla mientras se editaba una celda).
    const aId = Number(a.product_id);
    const bId = Number(b.product_id);
    const aOk = Number.isFinite(aId);
    const bOk = Number.isFinite(bId);
    if (aOk !== bOk) return aOk ? -1 : 1;
    if (aOk && aId !== bId) return aId - bId;
    return String(a.key || "").localeCompare(String(b.key || ""), "es");
  }

  function syncSheetColgroup() {
    const cols = $("sheetTableCols");
    if (!cols) return;
    const keys = ["num", "dish", "locked", ...state.categories.map((cat) => `cat:${cat.code}`), "var"];
    const defaultMinWidth = (key) => {
      if (key === "num") return 52;
      if (key === "dish") return 220;
      if (key === "locked") return 112;
      if (key === "var") return 96;
      return 124;
    };
    const minTableWidth = keys.reduce((acc, key) => {
      const custom = Number(state.sheetColWidths[key]);
      const baseMin = defaultMinWidth(key);
      return acc + (custom > 0 ? Math.max(custom, baseMin) : baseMin);
    }, 0);
    const table = $("sheetTable");
    if (table && table.style) {
      table.style.minWidth = `${Math.round(minTableWidth)}px`;
    }
    const signature = JSON.stringify(keys.map((key) => [key, Number(state.sheetColWidths[key]) || 0]));
    if (cols.dataset.signature === signature) return;
    cols.dataset.signature = signature;
    cols.innerHTML = "";
    keys.forEach((key) => {
      const col = document.createElement("col");
      col.dataset.colKey = key;
      const width = Number(state.sheetColWidths[key]);
      if (width > 0) col.style.width = `${width}px`;
      cols.appendChild(col);
    });
  }

  function renderSheetGrid() {
    const wrap = $("sheetGridWrap");
    const scrollTop = wrap ? wrap.scrollTop : 0;
    const scrollLeft = wrap ? wrap.scrollLeft : 0;
    const thead = $("sheetTableHead");
    const tbody = $("sheetTableBody");
    const table = $("sheetTable");
    const cats = state.categories;
    const totalCols = 3 + cats.length + 1; // # | A Platillo | B Original | C..N cats | Variación

    if (table) table.style.setProperty("--sheet-z", String(state.sheetZoom));
    if (typeof syncSheetColgroup === "function") syncSheetColgroup();

    const colWidthStyle = (key) => {
      const w = Number(state.sheetColWidths[key]);
      return w > 0 ? ` style="width:${w}px;"` : "";
    };

    // Header
    const lockSvg = `<svg class="lock-ico" viewBox="0 0 16 16" fill="none"><rect x="3" y="7" width="10" height="7" rx="1.8" stroke="currentColor" stroke-width="1.4"/><path d="M5.5 7V5.2C5.5 3.8 6.6 2.7 8 2.7C9.4 2.7 10.5 3.8 10.5 5.2V7" stroke="currentColor" stroke-width="1.4"/></svg>`;
    let headHtml = `<tr>
      <th class="col-num" data-col-key="num"${colWidthStyle("num")}>#<span class="col-resize-handle" title="Arrastra para ajustar el ancho · Doble clic para restaurar" data-col-key="num"></span></th>
      <th class="col-dish-sheet" data-col-key="dish"${colWidthStyle("dish")}>A · Platillo<span class="col-resize-handle" title="Arrastra para ajustar el ancho · Doble clic para restaurar" data-col-key="dish"></span></th>
      <th class="col-locked" data-col-key="locked"${colWidthStyle("locked")} title="Precio escaneado del archivo original (solo lectura)">${lockSvg}B · Original<span class="col-resize-handle" title="Arrastra para ajustar el ancho · Doble clic para restaurar" data-col-key="locked"></span></th>`;
    cats.forEach((c, i) => {
      const letter = colLetter(2 + i);
      const key = `cat:${c.code}`;
      const isAct = state.activeCategory && c.code === state.activeCategory.code;
      const delBtn = cats.length > 1
        ? `<button type="button" class="col-hdr-btn is-danger" data-col-hdr-delete="${escapeHtml(c.code)}" title="Eliminar columna" aria-label="Eliminar columna">×</button>`
        : "";
      const actions = `<span class="col-hdr-actions"><button type="button" class="col-hdr-btn" data-col-hdr-rename="${escapeHtml(c.code)}" title="Renombrar columna" aria-label="Renombrar columna"><svg viewBox="0 0 16 16" fill="none" aria-hidden="true"><path d="M10.9 2.6l2.5 2.5M3.2 10.3l7.7-7.7 1.8 1.8-7.7 7.7-2.4.6.6-2.4z" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round"/></svg></button>${delBtn}</span>`;
      headHtml += `<th class="col-cat-sheet ${isAct ? "col-active-cat" : ""}" data-col-key="${escapeHtml(key)}" data-col-idx="${i}" title="Clic para seleccionar toda la columna (Shift+clic para varias)"${colWidthStyle(key)}>${letter} · ${escapeHtml(c.name || c.code)}${actions}<span class="col-resize-handle" title="Arrastra para ajustar el ancho · Doble clic para restaurar" data-col-key="${escapeHtml(key)}"></span></th>`;
    });
    const varLetter = colLetter(2 + cats.length);
    headHtml += `<th class="col-var-sheet" data-col-key="var"${colWidthStyle("var")}>${varLetter} · Variación<span class="col-resize-handle" title="Arrastra para ajustar el ancho · Doble clic para restaurar" data-col-key="var"></span></th></tr>`;
    thead.innerHTML = headHtml;
    wireColumnResizeHandles(thead);
    bindColumnHeaderActions(thead);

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

    const sectionRanges = new Map();
    visibleRows.forEach(({ row, rIdx }) => {
      const targetMeta = sheetJumpMetaForRow(row);
      const pageSection = targetMeta ? formatSheetPageBtn(targetMeta.page_name) : "Sin vínculo";
      const cur = sectionRanges.get(pageSection);
      if (!cur) sectionRanges.set(pageSection, { firstR: rIdx, lastR: rIdx });
      else cur.lastR = rIdx;
    });

    visibleRows.forEach(({ row, rIdx }) => {
      const targetMeta = sheetJumpMetaForRow(row);
      const pageBtnLabel = targetMeta ? formatSheetPageBtn(targetMeta.page_name) : "";
      const pageSection = targetMeta ? pageBtnLabel : "Sin vínculo";
      if (pageSection !== lastSection) {
        lastSection = pageSection;
        const range = sectionRanges.get(pageSection);
        const secTr = document.createElement("tr");
        secTr.className = "sheet-section-row";
        secTr.dataset.pageSection = pageSection;
        secTr.title = `Clic para seleccionar toda ${pageSection} (Shift+clic para ampliar)`;
        let secHtml = `<td colspan="3" class="sheet-section-label" title="Clic para seleccionar toda ${escapeHtml(pageSection)} (Shift+clic para ampliar)">${escapeHtml(pageSection)}</td>`;
        cats.forEach((c, cIdx) => {
          const letter = colLetter(2 + cIdx);
          const colLabel = `${letter} · ${c.name || c.code}`;
          secHtml += `<td class="sheet-section-col-pick" data-col-idx="${cIdx}" data-col-label="${escapeHtml(colLabel)}" title="Clic para seleccionar solo ${escapeHtml(colLabel)} en ${escapeHtml(pageSection)} (Shift+clic para ampliar)" aria-label="Seleccionar solo ${escapeHtml(colLabel)} en ${escapeHtml(pageSection)}"></td>`;
        });
        secHtml += `<td class="sheet-section-var-fill"></td>`;
        secTr.innerHTML = secHtml;
        if (range) {
          secTr.addEventListener("click", (ev) => {
            const pick = ev.target && ev.target.closest ? ev.target.closest(".sheet-section-col-pick") : null;
            if (pick) {
              const colIdx = Number(pick.dataset.colIdx);
              if (Number.isInteger(colIdx)) {
                selectSheetPageColumn(range.firstR, range.lastR, colIdx, ev.shiftKey);
                return;
              }
            }
            selectSheetPageSection(range.firstR, range.lastR, ev.shiftKey);
          });
        }
        tbody.appendChild(secTr);
      }

      const tr = document.createElement("tr");
      tr.dataset.pid = String(row.product_id);
      const rowKey = `${row.product_id}::${row.price_label || ""}`;
      const storedRowH = Number(state.sheetRowHeights[rowKey]);
      const globalRowH = Number(state.sheetRowHeights["*"]);
      if (storedRowH > 0) tr.style.height = `${storedRowH}px`;
      else if (globalRowH > 0) tr.style.height = `${globalRowH}px`;
      const spell = state.spellFlags[row.product_id];
      const isExtraOption = !!(row.price_label && String(row.price_label).trim() && String(row.price_label).toLowerCase() !== "default");
      const pageJumpBtn = targetMeta
        ? `<button type="button" class="sheet-page-jump-btn" title="Ir a ${escapeHtml(pageBtnLabel)} en la carta y seleccionar este platillo">${escapeHtml(pageBtnLabel)}</button>`
        : "";
      const flaggedEntry = cats
        .map((c) => row.pricesByCat[c.code])
        .find((e) => e && state.overflowFlags[e.product_price_id]);

      let html = `
        <td class="col-num">
          <span class="row-num-text">${rIdx + 1}</span>
          <button type="button" class="row-del-btn" title="${isExtraOption ? "Eliminar solo esta opción (deshacer con Ctrl+Z)" : "Eliminar producto"}">×</button>
          <span class="row-resize-handle" data-row-key="${escapeHtml(rowKey)}" title="Arrastra para ajustar la altura · Doble clic para restaurar · Shift para todas las filas"></span>
        </td>
        <td class="col-dish-sheet">
          <div class="dish-flex-row">
            ${pageJumpBtn}
            <span class="dish-name">${highlightTypoWords(row.display_name, spell, row.product_id)}</span>
            ${portionBadgeHtml(row.display_name, row.portion)}
            ${typeof sheetPortionTriggerHtml === "function" ? sheetPortionTriggerHtml(row) : ""}
            ${priceLabelText(row.price_label) ? `<span class="price-tag">${escapeHtml(priceLabelText(row.price_label))}</span>` : ""}
            ${flaggedEntry ? overflowBadgeHtml(flaggedEntry.product_price_id) : ""}
            ${targetMeta ? "" : `<span class="pill-badge badge-unlinked" title="Este producto aún no está enlazado a una capa del diseño">Sin vínculo</span>`}
          </div>
        </td>
        <td class="cell-locked" title="Escaneado del original · Solo lectura">${escapeHtml(formatMoney(row.base_price))}</td>
      `;

      const primaryCat = sheetPrimaryCatCode();
      lastVariationCatCode = primaryCat;

      cats.forEach((c, cIdx) => {
        const entry = row.pricesByCat[c.code];
        const val = entry ? entry.active_price : null;
        const base = entry ? entry.base_price : row.base_price;
        const isEdited = val !== null && base !== null && parseNumeric(val) !== parseNumeric(base);
        html += `<td class="cell-editable ${isEdited ? "cell-edited" : ""}"
          data-r="${rIdx}" data-c="${cIdx}" data-cat="${escapeHtml(c.code)}"
          data-ppid="${entry ? entry.product_price_id : ""}">
          ${escapeHtml(formatMoney(val))}
        </td>`;
      });

      html += `<td class="col-var-cell" data-r="${rIdx}">${variationPillHtml(computeRowVariationPct(row, primaryCat))}</td>`;

      tr.innerHTML = html;

      const jumpBtn = tr.querySelector(".sheet-page-jump-btn");
      if (jumpBtn) jumpBtn.addEventListener("click", (e) => {
        e.stopPropagation();
        jumpFromSheetToDish(row, targetMeta);
      });

      const sheetPortionBtn = tr.querySelector(".sheet-portion-btn");
      if (sheetPortionBtn) sheetPortionBtn.addEventListener("click", (e) => {
        e.stopPropagation();
        openPortionPopover(sheetPortionBtn, row);
      });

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

      // Hacer clic en el nombre del platillo o en Original también selecciona la fila
      // para encuadrar el producto en la vista previa lateral sin tener que atinar al precio.
      tr.querySelectorAll("td.col-dish-sheet, td.col-locked").forEach((td) => {
        td.addEventListener("mousedown", (e) => {
          if (e.button !== 0) return;
          if (e.target.closest("button, input, textarea, [data-spell-pid]")) return;
          const activeIdx = state.activeCategory
            ? Math.max(0, state.categories.findIndex((c) => c.code === state.activeCategory.code))
            : 0;
          const colIdx = state.selStart && Number.isInteger(state.selStart.c) && state.selStart.c < state.categories.length
            ? state.selStart.c
            : activeIdx;
          const targetCell = tr.querySelector(`td.cell-editable[data-c="${colIdx}"]`) || tr.querySelector("td.cell-editable");
          if (targetCell) {
            state.sheetProofPageOverride = null;
            state.selStart = { r: Number(targetCell.dataset.r), c: Number(targetCell.dataset.c) };
            state.selEnd = { ...state.selStart };
            updateSheetSelectionVisuals();
          }
        });
      });

      const delBtn = tr.querySelector(".row-del-btn");
      if (delBtn) delBtn.addEventListener("click", (e) => { e.stopPropagation(); requestDeleteProduct(delBtn, row.product_id, row.price_label); });
      const rowHandle = tr.querySelector(".row-resize-handle");
      if (rowHandle) {
        rowHandle.addEventListener("mousedown", (e) => startRowResize(e, rowHandle, tr));
        rowHandle.addEventListener("dblclick", (e) => {
          e.preventDefault();
          e.stopPropagation();
          if (e.shiftKey) {
            state.sheetRowHeights = {};
            const tbody = $("sheetTableBody");
            if (tbody) {
              tbody.classList.remove("is-uniform-resize");
              tbody.style.removeProperty("--sheet-row-h");
            }
            document.querySelectorAll("#sheetTableBody tr").forEach((row) => {
              if (!row.classList.contains("sheet-section-row")) row.style.height = "";
            });
          } else {
            const key = rowHandle.dataset.rowKey;
            delete state.sheetRowHeights[key];
            tr.style.height = "";
            if (state.sheetRowHeights["*"] !== undefined) delete state.sheetRowHeights["*"];
          }
          saveSheetLayout();
          toast("Altura de fila restaurada");
        });
      }

      tbody.appendChild(tr);
    });

    if (wrap) {
      wrap.scrollTop = scrollTop;
      wrap.scrollLeft = scrollLeft;
    }
  }

  async function jumpFromSheetToDish(row, targetMeta) {
    if (!row || !targetMeta || !targetMeta.page_name) return;
    exitLinksMode();
    invalidateContextPanels();
    const seq = nextPanelSeq("sheetJump");
    if (state.view !== "preview") {
      // Antes renderizaba aquí: await switchView("preview")
      await switchView("preview", { skipRender: true });
      if (!isPanelSeqCurrent("sheetJump", seq)) return;
    }

    let contextChanged = false;
    const targetCat = state.categories.find((cat) => cat.code === targetMeta.catCode);
    if (targetCat && (!state.activeCategory || state.activeCategory.code !== targetCat.code)) {
      state.activeCategory = targetCat;
      renderCategoryPills();
      $("expCategorySelect").value = targetCat.code;
      contextChanged = true;
    }

    const targetMenu = String(targetMeta.menu || "").toLowerCase();
    if (targetMenu && targetMenu !== String(state.activeMenu || "").toLowerCase()) {
      const menu = state.menus.find((item) => String(item).toLowerCase() === targetMenu);
      state.activeMenu = menu || targetMeta.menu;
      if (!menu) state.menus = sortMenus([...state.menus, state.activeMenu]);
      renderMenuPills(true);
      contextChanged = true;
    }
    if (contextChanged) await refreshActiveContext({ skipRender: true });
    if (!isPanelSeqCurrent("sheetJump", seq)) return;

    const targetName = normalizedPageName(targetMeta.page_name);
    const targetSlug = String(targetMeta.page_slug || "").toLowerCase();
    const hasTemplate = targetMeta.template_id !== null && targetMeta.template_id !== undefined;
    const matchesPage = (page, requireTemplate) => {
      const sameTemplate = !hasTemplate || !requireTemplate || page.template_id === targetMeta.template_id;
      const samePage = (targetSlug && String(page.slug || "").toLowerCase() === targetSlug)
        || normalizedPageName(page.name) === targetName;
      return sameTemplate && samePage;
    };
    const targetPage = state.pages.find((page) => matchesPage(page, true))
      || state.pages.find((page) => matchesPage(page, false));
    if (!targetPage) {
      toast(`No se encontró ${formatSheetPageBtn(targetMeta.page_name)} en esta carta`, true);
      return;
    }

    clearLinkSelection();
    state.activePage = targetPage;
    state.activeTemplate = state.templates.find((tpl) => tpl.id === targetPage.template_id) || state.activeTemplate;
    renderPagePaginator();
    renderPreviewTable();
    await renderLiveProof();
    if (!isPanelSeqCurrent("sheetJump", seq)) return;
    loadOverflowFlags();

    const candidates = state.linkGroups
      .flatMap((group) => (group.pairs || []).map((entry) => ({ group, pair: entry })));
    const pair = candidates.find((entry) => String(entry.pair.product_id) === String(row.product_id)
      && targetMeta.slot_id !== null
      && targetMeta.slot_id !== undefined
      && String(entry.pair.slot_id) === String(targetMeta.slot_id))
      || candidates.find((entry) => String(entry.pair.product_id) === String(row.product_id));
    state.selectedProductId = row.product_id;
    state.selectedSlotId = pair ? pair.pair.slot_id : (targetMeta.slot_id ?? null);
    state.selectedGroupId = pair ? pair.group.group_id : null;
    syncPreviewTableSelection();
    renderLinksOverlay();

    const selectedRow = Array.from(document.querySelectorAll("#previewTableBody tr[data-pid]"))
      .find((tr) => Number(tr.dataset.pid) === Number(row.product_id));
    if (selectedRow && typeof selectedRow.scrollIntoView === "function") {
      selectedRow.scrollIntoView({ behavior: "smooth", block: "center" });
    }
    scheduleUiStateSave();
  }

  function sheetColumnElement(key) {
    const cols = $("sheetTableCols");
    return cols ? Array.from(cols.children).find((col) => col.dataset.colKey === key) || null : null;
  }

  function wireColumnResizeHandles(thead) {
    thead.querySelectorAll(".col-resize-handle").forEach((handle) => {
      handle.addEventListener("mousedown", (e) => startColumnResize(e, handle));
      handle.addEventListener("dblclick", (e) => {
        e.preventDefault();
        e.stopPropagation();
        const key = handle.dataset.colKey;
        if (!key) return;
        delete state.sheetColWidths[key];
        const th = handle.closest("th");
        const col = sheetColumnElement(key);
        if (th) th.style.width = "";
        if (col) col.style.width = "";
        if (typeof syncSheetColgroup === "function") syncSheetColgroup();
        saveSheetLayout();
        toast("Ancho de columna restaurado");
      });
    });
  }

  function selectSheetColumn(colIdx, extend = false) {
    if (!state.categories.length || colIdx < 0 || colIdx >= state.categories.length) return;
    const visibleIndices = [];
    state.sheetRows.forEach((row, idx) => {
      if (rowMatchesSheetFilter(row)) visibleIndices.push(idx);
    });
    if (!visibleIndices.length) return;
    const firstR = visibleIndices[0];
    const lastR = visibleIndices[visibleIndices.length - 1];
    const anchorC = extend && state.selStart && Number.isInteger(state.selStart.c)
      ? state.selStart.c
      : colIdx;
    state.selStart = { r: firstR, c: anchorC };
    state.selEnd = { r: lastR, c: colIdx };
    state.sheetProofPageOverride = null;
    if (document.activeElement && document.activeElement.id === "formulaInput") {
      document.activeElement.blur();
    }
    updateSheetSelectionVisuals();
    scheduleSheetProof(60);
  }

  function selectSheetPageSection(firstR, lastR, extend = false) {
    if (!state.categories.length || !state.sheetRows.length) return;
    const maxC = state.categories.length - 1;
    let startR = firstR;
    let endR = lastR;
    if (extend && state.selStart && state.selEnd) {
      startR = Math.min(state.selStart.r, state.selEnd.r, firstR);
      endR = Math.max(state.selStart.r, state.selEnd.r, lastR);
    }
    state.selStart = { r: startR, c: 0 };
    state.selEnd = { r: endR, c: maxC };
    state.sheetProofPageOverride = null;
    if (document.activeElement && document.activeElement.id === "formulaInput") {
      document.activeElement.blur();
    }
    updateSheetSelectionVisuals();
    scheduleSheetProof(60);
  }

  function selectSheetPageColumn(firstR, lastR, colIdx, extend = false) {
    if (!state.categories.length || !state.sheetRows.length || colIdx < 0 || colIdx >= state.categories.length) return;
    let startR = firstR;
    let endR = lastR;
    let startC = colIdx;
    let endC = colIdx;
    if (extend && state.selStart && state.selEnd) {
      startR = Math.min(state.selStart.r, state.selEnd.r, firstR);
      endR = Math.max(state.selStart.r, state.selEnd.r, lastR);
      startC = Math.min(state.selStart.c, state.selEnd.c, colIdx);
      endC = Math.max(state.selStart.c, state.selEnd.c, colIdx);
    }
    state.selStart = { r: startR, c: startC };
    state.selEnd = { r: endR, c: endC };
    state.sheetProofPageOverride = null;
    if (document.activeElement && document.activeElement.id === "formulaInput") {
      document.activeElement.blur();
    }
    updateSheetSelectionVisuals();
    scheduleSheetProof(60);
  }

  function bindColumnHeaderActions(thead) {
    thead.querySelectorAll("th.col-cat-sheet[data-col-idx]").forEach((th) => {
      th.addEventListener("click", (e) => {
        if (e.target.closest(".col-hdr-btn, .col-resize-handle, .col-hdr-inline-input")) return;
        const colIdx = Number(th.dataset.colIdx);
        if (Number.isInteger(colIdx)) selectSheetColumn(colIdx, e.shiftKey);
      });
    });
    thead.querySelectorAll("[data-col-hdr-rename]").forEach((btn) => {
      btn.addEventListener("click", (e) => {
        e.stopPropagation();
        const th = btn.closest("th");
        const cat = state.categories.find((c) => c.code === btn.dataset.colHdrRename);
        if (th && cat) beginRenameCategory(th, cat);
      });
    });
    thead.querySelectorAll("[data-col-hdr-delete]").forEach((btn) => {
      btn.addEventListener("click", async (e) => {
        e.stopPropagation();
        if (!armConfirm(btn, "¿Borrar?")) return;
        const cat = state.categories.find((c) => c.code === btn.dataset.colHdrDelete);
        if (!cat || !state.activeBrand) return;
        const brandCode = state.activeBrand.code;
        const res = await api("delete_category", brandCode, cat.code);
        if (!res || !res.ok) {
          toast((res && res.error) || "No se pudo eliminar la columna", true);
          return;
        }
        toast("Columna eliminada");
        await loadBootstrap();
        await selectBrand(brandCode, true);
      });
    });
  }

  function beginRenameCategory(th, cat) {
    if (th.querySelector(".col-hdr-inline-input")) return;
    const input = document.createElement("input");
    input.type = "text";
    input.className = "col-hdr-inline-input";
    input.value = cat.name || cat.code;
    th.appendChild(input);
    input.focus();
    input.select();

    let finished = false;
    const cleanup = () => {
      if (input.parentNode) input.parentNode.removeChild(input);
    };
    const save = async () => {
      if (finished) return;
      finished = true;
      const newName = input.value.trim();
      cleanup();
      if (!newName || newName === (cat.name || cat.code) || !state.activeBrand) return;
      const res = await api("rename_category", state.activeBrand.code, cat.code, newName);
      if (!res || !res.ok) {
        toast((res && res.error) || "No se pudo renombrar la columna", true);
        return;
      }
      cat.name = newName;
      renderCategoryPills();
      renderSheetGrid();
    };
    input.addEventListener("keydown", (e) => {
      if (e.key === "Enter") { e.preventDefault(); save(); }
      else if (e.key === "Escape") { e.preventDefault(); finished = true; cleanup(); }
    });
    input.addEventListener("blur", save);
  }

  function startColumnResize(e, handle) {
    if (e.button !== 0) return;
    e.preventDefault();
    e.stopPropagation();
    const key = handle.dataset.colKey;
    const th = handle.closest("th");
    if (!key || !th) return;
    const startX = e.clientX;
    const startW = th.getBoundingClientRect().width;
    const minW = key === "num" ? 44 : (key === "dish" ? 120 : 60);
    const maxW = key === "num" ? 140 : 520;
    const col = sheetColumnElement(key);
    let pendingW = startW;
    let frame = 0;

    const flush = () => {
      frame = 0;
      state.sheetColWidths[key] = pendingW;
      if (col) col.style.width = `${pendingW}px`;
      else th.style.width = `${pendingW}px`;
    };
    const queue = () => { if (!frame) frame = requestAnimationFrame(flush); };
    const cleanup = () => {
      if (frame) cancelAnimationFrame(frame);
      document.removeEventListener("mousemove", onMove);
      document.removeEventListener("mouseup", onUp);
      window.removeEventListener("blur", onCancel);
      document.body.classList.remove("is-resizing");
    };
    const onMove = (ev) => {
      pendingW = Math.round(Math.max(minW, Math.min(maxW, startW + ev.clientX - startX)));
      queue();
    };
    const onUp = () => {
      flush();
      cleanup();
      if (typeof syncSheetColgroup === "function") syncSheetColgroup();
      saveSheetLayout();
    };
    const onCancel = () => {
      flush();
      cleanup();
      if (typeof syncSheetColgroup === "function") syncSheetColgroup();
      saveSheetLayout();
    };
    document.body.classList.add("is-resizing");
    document.addEventListener("mousemove", onMove);
    document.addEventListener("mouseup", onUp);
    window.addEventListener("blur", onCancel);
  }

  function startRowResize(e, handle, tr) {
    if (e.button !== 0) return;
    e.preventDefault();
    e.stopPropagation();
    const key = handle.dataset.rowKey;
    if (!key) return;
    const startY = e.clientY;
    const startH = tr.getBoundingClientRect().height;
    const applyAll = !!e.shiftKey;
    const tbody = $("sheetTableBody");
    let pendingH = startH;
    let frame = 0;

    if (applyAll && tbody) tbody.classList.add("is-uniform-resize");
    const flush = () => {
      frame = 0;
      if (applyAll) {
        state.sheetRowHeights["*"] = pendingH;
        if (tbody) tbody.style.setProperty("--sheet-row-h", `${pendingH}px`);
      } else {
        tr.style.height = `${pendingH}px`;
        state.sheetRowHeights[key] = pendingH;
      }
    };
    const settle = () => {
      flush();
      if (applyAll && tbody) {
        tbody.querySelectorAll("tr").forEach((row) => {
          if (!row.classList.contains("sheet-section-row")) row.style.height = `${pendingH}px`;
        });
        tbody.classList.remove("is-uniform-resize");
        tbody.style.removeProperty("--sheet-row-h");
      }
    };
    const queue = () => { if (!frame) frame = requestAnimationFrame(flush); };
    const cleanup = () => {
      if (frame) cancelAnimationFrame(frame);
      document.removeEventListener("mousemove", onMove);
      document.removeEventListener("mouseup", onUp);
      window.removeEventListener("blur", onCancel);
      document.body.classList.remove("is-resizing");
    };
    const onMove = (ev) => {
      pendingH = Math.round(Math.max(28, Math.min(260, startH + ev.clientY - startY)));
      queue();
    };
    const onUp = () => {
      settle();
      cleanup();
      saveSheetLayout();
    };
    const onCancel = () => {
      settle();
      cleanup();
      saveSheetLayout();
    };
    document.body.classList.add("is-resizing");
    document.addEventListener("mousemove", onMove);
    document.addEventListener("mouseup", onUp);
    window.addEventListener("blur", onCancel);
  }

  function requestDeleteProduct(btn, productId, priceLabel) {
    if (!btn.classList.contains("is-confirming")) {
      btn.classList.add("is-confirming");
      btn.textContent = "¿Borrar?";
      clearTimeout(btn._confirmTimer);
      btn._confirmTimer = setTimeout(() => {
        btn.classList.remove("is-confirming");
        btn.textContent = "×";
      }, 3000);
      return;
    }
    clearTimeout(btn._confirmTimer);
    btn.disabled = true;
    btn.textContent = "…";
    const isExtraOption = !!(priceLabel && String(priceLabel).trim() && String(priceLabel).toLowerCase() !== "default");
    const call = isExtraOption
      ? api("delete_price_option", productId, priceLabel)
      : api("delete_product", productId);
    call.then((res) => {
      if (res && res.ok) {
        toast(isExtraOption ? "Opción eliminada · Ctrl+Z para deshacer" : "Platillo eliminado");
        refreshActiveContext();
      } else {
        btn.disabled = false;
        btn.classList.remove("is-confirming");
        btn.textContent = "×";
        toast(
          (res && res.error) || (isExtraOption ? "No se pudo eliminar la opción" : "No se pudo eliminar el platillo"),
          true,
          isExtraOption ? "del_price_option" : "del_product"
        );
      }
    });
  }

  // ---------- Zoom de la Hoja de Cálculo ----------
  function setSheetZoom(next, persist = true) {
    const clamped = Math.max(0.8, Math.min(1.35, Math.round(next * 100) / 100));
    state.sheetZoom = clamped;
    const table = $("sheetTable");
    if (table) table.style.setProperty("--sheet-z", String(clamped));
    const label = $("sheetZoomLabel");
    if (label) label.textContent = `${Math.round(clamped * 100)}%`;
    if (persist) saveSheetLayout();
  }

  let isSelectingSheet = false;
  let sheetDragPointer = null;
  let sheetAutoScrollRaf = 0;

  function stopSheetAutoScroll() {
    isSelectingSheet = false;
    sheetDragPointer = null;
    if (sheetAutoScrollRaf) {
      cancelAnimationFrame(sheetAutoScrollRaf);
      sheetAutoScrollRaf = 0;
    }
  }

  function extendSheetSelectionAtPoint(clientX, clientY) {
    if (!isSelectingSheet || !state.selStart) return;
    const wrap = $("sheetGridWrap");
    if (!wrap) return;
    const rect = wrap.getBoundingClientRect();
    const thead = $("sheetTableHead");
    const headH = thead ? thead.getBoundingClientRect().height : 36;
    const cx = Math.max(rect.left + 8, Math.min(rect.right - 8, clientX));
    const cy = Math.max(rect.top + headH + 4, Math.min(rect.bottom - 8, clientY));
    const el = document.elementFromPoint(cx, cy);
    let td = el && el.closest ? el.closest("#sheetTableBody td.cell-editable") : null;
    if (!td) {
      // Si el cursor está sobre un separador de sección o fuera de una columna editable,
      // selecciona la fila editable más cercana en Y manteniendo la columna actual.
      const fallbackCol = state.selEnd ? state.selEnd.c : state.selStart.c;
      const cells = document.querySelectorAll(`#sheetTableBody td.cell-editable[data-c="${fallbackCol}"]`);
      let best = null;
      let bestDist = Infinity;
      cells.forEach((cell) => {
        const cr = cell.getBoundingClientRect();
        const midY = (cr.top + cr.bottom) * 0.5;
        const d = Math.abs(midY - cy);
        if (d < bestDist) {
          bestDist = d;
          best = cell;
        }
      });
      td = best;
    }
    if (td) {
      const nr = Number(td.dataset.r);
      const nc = Number(td.dataset.c);
      if (!state.selEnd || state.selEnd.r !== nr || state.selEnd.c !== nc) {
        state.selEnd = { r: nr, c: nc };
        updateSheetSelectionVisuals();
      }
    }
  }

  function stepSheetAutoScroll() {
    sheetAutoScrollRaf = 0;
    if (!isSelectingSheet || !sheetDragPointer) return;
    const wrap = $("sheetGridWrap");
    if (!wrap) return;
    const rect = wrap.getBoundingClientRect();
    const thead = $("sheetTableHead");
    const headH = thead ? thead.getBoundingClientRect().height : 36;
    const topEdge = rect.top + headH + 28;
    const bottomEdge = rect.bottom - 34;
    const leftEdge = rect.left + 32;
    const rightEdge = rect.right - 32;

    let dy = 0;
    if (sheetDragPointer.clientY > bottomEdge) {
      const over = sheetDragPointer.clientY - bottomEdge;
      dy = Math.min(28, Math.max(4, Math.round(over * 0.32)));
    } else if (sheetDragPointer.clientY < topEdge) {
      const over = topEdge - sheetDragPointer.clientY;
      dy = -Math.min(28, Math.max(4, Math.round(over * 0.32)));
    }

    let dx = 0;
    if (sheetDragPointer.clientX > rightEdge) {
      const over = sheetDragPointer.clientX - rightEdge;
      dx = Math.min(24, Math.max(4, Math.round(over * 0.28)));
    } else if (sheetDragPointer.clientX < leftEdge) {
      const over = leftEdge - sheetDragPointer.clientX;
      dx = -Math.min(24, Math.max(4, Math.round(over * 0.28)));
    }

    if (dy !== 0 || dx !== 0) {
      const prevTop = wrap.scrollTop;
      const prevLeft = wrap.scrollLeft;
      wrap.scrollTop += dy;
      wrap.scrollLeft += dx;
      if (wrap.scrollTop !== prevTop || wrap.scrollLeft !== prevLeft) {
        extendSheetSelectionAtPoint(sheetDragPointer.clientX, sheetDragPointer.clientY);
      }
    }
    sheetAutoScrollRaf = requestAnimationFrame(stepSheetAutoScroll);
  }

  document.addEventListener("mousemove", (e) => {
    if (!isSelectingSheet) return;
    sheetDragPointer = { clientX: e.clientX, clientY: e.clientY };
    extendSheetSelectionAtPoint(e.clientX, e.clientY);
    if (!sheetAutoScrollRaf) {
      sheetAutoScrollRaf = requestAnimationFrame(stepSheetAutoScroll);
    }
  });
  document.addEventListener("mouseup", stopSheetAutoScroll);
  window.addEventListener("blur", stopSheetAutoScroll);

  function onSheetCellMouseDown(e, td) {
    if (e.button !== 0) return;
    isSelectingSheet = true;
    sheetDragPointer = { clientX: e.clientX, clientY: e.clientY };
    const r = Number(td.dataset.r);
    const c = Number(td.dataset.c);
    state.sheetProofPageOverride = null;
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
    if (!state.selStart || !state.selEnd) {
      scheduleSheetProof(140);
      return;
    }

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
    $("selectionSummaryInline").textContent = `${state.selectedCells.length} ${state.selectedCells.length === 1 ? "celda" : "celdas"}`;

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
    refreshSheetVariationPills();
    if (state.view === "sheet" && state.sheetProofOpen && typeof requestSheetLinksOverlay === "function") {
      const ctx = typeof sheetProofContextForSelection === "function" ? sheetProofContextForSelection() : null;
      if (ctx && ctx.meta) {
        const cacheKey = `${ctx.meta.template_id}::${ctx.meta.page_slug}`;
        const cached = sheetLinkGroupsCache.get(cacheKey);
        if (cached) paintSheetLinksOverlay(cached);
      }
    }
    scheduleSheetProof(140);
  }

  async function pasteGridIntoSheet(text) {
    const start = state.selStart
      || (state.selectedCells[0] ? { r: state.selectedCells[0].r, c: state.selectedCells[0].c } : null);
    if (!start) return false;

    const rows = String(text || "").replace(/\r\n/g, "\n").replace(/\r/g, "\n").split("\n");
    if (rows.length && rows[rows.length - 1] === "") rows.pop();
    if (!rows.length) return false;

    const visibleIndices = [];
    state.sheetRows.forEach((row, idx) => {
      if (rowMatchesSheetFilter(row)) visibleIndices.push(idx);
    });
    const startPos = visibleIndices.indexOf(start.r);
    if (startPos < 0) return false;

    const updates = [];
    rows.forEach((line, dr) => {
      const rIdx = visibleIndices[startPos + dr];
      if (rIdx === undefined) return;
      const row = state.sheetRows[rIdx];
      line.split("\t").forEach((token, dc) => {
        const cat = state.categories[start.c + dc];
        if (!cat || !row) return;
        const entry = row.pricesByCat[cat.code];
        if (!entry || !entry.product_price_id) return;
        const num = parseNumeric(String(token).replace(/[$,\s]/g, ""));
        if (num === null) return;
        updates.push({ product_price_id: entry.product_price_id, new_price: num });
      });
    });
    if (!updates.length) return false;

    // bulk_edit_cells aplica una sola fórmula; apply_paste es la vía batch por celda.
    const matches = updates.map((u) => ({
      product_price_id: u.product_price_id,
      new_price: String(u.new_price),
      valid: true,
    }));
    const res = await api("apply_paste", matches, state.roundingRule);
    if (!res || !res.ok) {
      toast((res && res.error) || "No se pudo pegar desde Excel", true);
      return true;
    }
    await refreshActiveContext();
    updateSheetSelectionVisuals();
    scheduleSheetProof(180, true);
    toast(`${updates.length} ${updates.length === 1 ? "precio pegado" : "precios pegados"} desde Excel`);
    return true;
  }

  // La tabla puede re-renderizarse entre el guardado y su respuesta: manda la identidad
  // (product_price_id, o producto + categoría) y r/c queda solo como respaldo.
  function resolveSheetCell(td, r, c) {
    const ds = (td && td.dataset) || {};
    const ppid = Number(ds.ppid || 0);
    const catCode = ds.cat || (state.categories[c] ? state.categories[c].code : null);
    let row = null;
    let rIdx = r;
    if (ppid) {
      rIdx = state.sheetRows.findIndex((item) => {
        const prices = (item && item.pricesByCat) || {};
        const entry = catCode ? prices[catCode] : null;
        return !!entry && Number(entry.product_price_id) === ppid;
      });
      if (rIdx !== -1) row = state.sheetRows[rIdx];
    }
    if (!row) {
      row = state.sheetRows[r] || null;
      rIdx = row ? r : -1;
    }
    const prices = (row && row.pricesByCat) || {};
    const byCat = catCode ? prices[catCode] : null;
    const entry = byCat || (state.categories[c] ? prices[state.categories[c].code] : null) || null;
    return { row, entry, ppid, rIdx, c };
  }

  function liveSheetCell(td, ppid) {
    if (!td || !ppid || typeof document === "undefined") return td;
    if (td.isConnected !== false) return td;
    return document.querySelector(`#sheetTableBody td.cell-editable[data-ppid="${ppid}"]`) || td;
  }

  function patchSheetCellInPlace(td, r, c, value) {
    const { row, entry, ppid } = resolveSheetCell(td, r, c);
    if (!entry) return;
    entry.active_price = value;
    if (typeof noteSheetPriceEdited === "function") noteSheetPriceEdited(ppid || entry.product_price_id, value);
    const cell = liveSheetCell(td, ppid);
    if (!cell) return;
    cell.textContent = formatMoney(value);
    const base = parseNumeric(entry.base_price);
    const current = parseNumeric(value);
    cell.classList.toggle("cell-edited", current !== null && base !== null && current !== base);
    const tr = cell.closest("tr");
    const variation = tr && tr.querySelector(".col-var-cell");
    if (variation) variation.innerHTML = variationPillHtml(computeRowVariationPct(row, sheetPrimaryCatCode()));
  }

  function restoreSheetCellInPlace(td, r, c) {
    const { entry, ppid } = resolveSheetCell(td, r, c);
    if (!entry) return;
    const cell = liveSheetCell(td, ppid);
    if (!cell) return;
    cell.textContent = formatMoney(entry.active_price);
    const base = parseNumeric(entry.base_price);
    const current = parseNumeric(entry.active_price);
    cell.classList.toggle("cell-edited", current !== null && base !== null && current !== base);
  }

  function editedPriceFromResponse(res, fallback) {
    if (res && res.price_cents !== null && res.price_cents !== undefined
      && Number.isFinite(Number(res.price_cents))) return Number(res.price_cents) / 100;
    if (res && res.new_price !== undefined && res.new_price !== null) return res.new_price;
    if (res && res.formatted) {
      const formatted = parseNumeric(res.formatted);
      if (formatted !== null) return formatted;
    }
    return fallback;
  }

  function startInlineSheetEdit(td, initialChar = null) {
    const ppid = Number(td.dataset.ppid || 0);
    if (!ppid || td.classList.contains("cell-editing")) return;
    const r = Number(td.dataset.r);
    const c = Number(td.dataset.c);
    const cat = td.dataset.cat;
    const entry = resolveSheetCell(td, r, c).entry;
    if (!entry) return;
    const origVal = parseNumeric(entry && entry.active_price);
    const seedVal = initialChar !== null ? initialChar : (origVal !== null ? String(origVal) : "");

    td.classList.add("cell-editing");
    td.innerHTML = `<input type="text" class="sheet-inline-input" value="${escapeHtml(seedVal)}" />`;
    const input = td.querySelector("input");
    if (typeof bindNumericPriceInput === "function") bindNumericPriceInput(input, true);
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
      const nextValue = parseNumeric(val);
      const changed = !!(commit && val && (nextValue !== origVal || nextValue === null));
      td.classList.remove("cell-editing");

      const anchor = resolveSheetCell(td, r, c);
      const anchorR = anchor.rIdx >= 0 ? anchor.rIdx : r;
      let target = { r: anchorR, c };
      if (moveNextRow) {
        const nextR = nextVisibleSheetRow(anchorR);
        if (nextR !== -1) target = { r: nextR, c };
      } else if (moveNextCol && c + 1 < state.categories.length) {
        target = { r: anchorR, c: c + 1 };
      }

      if (!changed) {
        restoreSheetCellInPlace(td, r, c);
        state.selStart = target;
        state.selEnd = { ...target };
        updateSheetSelectionVisuals();
        if (moveNextRow && target.r !== anchorR) {
          const nextTd = document.querySelector(`#sheetTableBody td.cell-editable[data-r="${target.r}"][data-c="${c}"]`);
          if (nextTd) nextTd.scrollIntoView({ block: "nearest", inline: "nearest" });
        }
        return;
      }

      const previousValue = entry.active_price;
      const editSeq = (td._sheetEditSeq || 0) + 1;
      td._sheetEditSeq = editSeq;
      if (nextValue !== null) patchSheetCellInPlace(td, r, c, nextValue);
      state.selStart = target;
      state.selEnd = { ...target };
      updateSheetSelectionVisuals();
      if (moveNextRow && target.r !== anchorR) {
        const nextTd = document.querySelector(`#sheetTableBody td.cell-editable[data-r="${target.r}"][data-c="${c}"]`);
        if (nextTd) nextTd.scrollIntoView({ block: "nearest", inline: "nearest" });
      }

      try {
        if (typeof sheetProofMetaForSelection === "function" && typeof proofPreviewPageKey === "function"
          && typeof proofPageHint !== "undefined") {
          const selMeta = sheetProofMetaForSelection();
          if (selMeta && selMeta.meta) {
            proofPageHint = proofPreviewPageKey(selMeta.meta.catCode, selMeta.meta.page_slug);
          }
        }
        const res = await api("edit_cell", ppid, val, state.roundingRule, true);
        if (editSeq !== td._sheetEditSeq) return;
        if (res && res.ok) {
          const savedValue = editedPriceFromResponse(res, nextValue);
          patchSheetCellInPlace(td, r, c, savedValue);
          updateSheetSelectionVisuals();
          toast(`Guardado: ${formatMoney(savedValue)}`, false, "cell_save");
          scheduleSheetProof(60, true);
          loadOverflowFlags();
        } else {
          patchSheetCellInPlace(td, r, c, previousValue);
          updateSheetSelectionVisuals();
          toast((res && res.error) || "Fórmula o número inválido", true, "cell_save");
        }
      } catch (error) {
        if (editSeq !== td._sheetEditSeq) return;
        patchSheetCellInPlace(td, r, c, previousValue);
        updateSheetSelectionVisuals();
        toast((error && error.message) || "No se pudo guardar el precio", true, "cell_save");
      }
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
        if (typeof noteSheetPriceEdited === "function") noteSheetPriceEdited(cell.product_price_id, item.new_price);
        applied += 1;
      }
    }
    return applied;
  }

  // ---------- Fórmulas entre columnas de la Hoja (B4, C4, SUM/SUMA) ----------
  function sheetColNumber(letters) {
    let n = 0;
    for (const ch of String(letters || "").toUpperCase()) {
      n = n * 26 + (ch.charCodeAt(0) - 64);
    }
    return n;
  }

  function sheetFormulaHasRefs(expr) {
    const text = String(expr || "").trim();
    if (!text.startsWith("=")) return false;
    return /[A-Za-z]{1,3}\$?\d+/.test(text) || /\b(SUM|SUMA|AVG|PROMEDIO|MIN|MAX)\s*\(/i.test(text);
  }

  function sheetRefValue(letters, rowNumber) {
    const row = state.sheetRows[Number(rowNumber) - 1];
    if (!row) throw new Error(`La fila ${rowNumber} no existe en la hoja.`);
    const colNum = sheetColNumber(letters);
    if (colNum === 1) throw new Error("La columna A contiene nombres, no números.");
    if (colNum === 2) {
      const v = parseNumeric(row.base_price);
      if (v === null) throw new Error(`La celda ${String(letters).toUpperCase()}${rowNumber} no tiene precio.`);
      return v;
    }
    const cat = state.categories[colNum - 3];
    if (!cat) throw new Error(`La columna ${String(letters).toUpperCase()} no existe en la hoja.`);
    const entry = row.pricesByCat[cat.code];
    const raw = entry ? (entry.active_price ?? entry.base_price) : row.base_price;
    const v = parseNumeric(raw);
    if (v === null) throw new Error(`La celda ${String(letters).toUpperCase()}${rowNumber} no tiene precio.`);
    return v;
  }

  function evaluateSheetFormula(expr, targetRowIdx) {
    const text = String(expr || "").replace(/^\s*=/, "").trim();
    let i = 0;
    const n = text.length;
    const ws = () => { while (i < n && /\s/.test(text[i])) i += 1; };
    const error = (near) => { throw new Error(`Fórmula no válida cerca de "${near}".`); };

    const parseSum = (args) => {
      let total = 0;
      for (const arg of args) total += arg;
      return total;
    };

    const expandRange = (c1, r1, c2, r2) => {
      const lo = sheetColNumber(c1);
      const hi = sheetColNumber(c2);
      const rLo = Math.min(Number(r1), Number(r2));
      const rHi = Math.max(Number(r1), Number(r2));
      const values = [];
      for (let c = Math.min(lo, hi); c <= Math.max(lo, hi); c += 1) {
        for (let r = rLo; r <= rHi; r += 1) {
          values.push(sheetRefValue(colLetter(c - 1), r));
        }
      }
      return values;
    };

    const parsePrimary = () => {
      ws();
      if (i >= n) error("final");
      const ch = text[i];
      if (ch === "(") {
        i += 1;
        const v = parseExpr();
        ws();
        if (text[i] !== ")") error(text.slice(i));
        i += 1;
        return v;
      }
      const rest = text.slice(i);
      const fn = rest.match(/^([A-Za-z][A-Za-z0-9_.]*)\s*\(/);
      if (fn) {
        i += fn[0].length;
        const args = [];
        ws();
        if (text[i] === ")") {
          i += 1;
        } else {
          for (;;) {
            ws();
            const range = text.slice(i).match(/^([A-Za-z]{1,3})(\d+)\s*:\s*([A-Za-z]{1,3})(\d+)/);
            if (range) {
              i += range[0].length;
              args.push(...expandRange(range[1], range[2], range[3], range[4]));
            } else {
              args.push(parseExpr());
            }
            ws();
            if (text[i] === ",") { i += 1; continue; }
            if (text[i] === ")") { i += 1; break; }
            error(text.slice(i));
          }
        }
        const name = fn[1].toUpperCase();
        if (name === "SUM" || name === "SUMA") return parseSum(args);
        if (name === "AVG" || name === "PROMEDIO") return args.length ? parseSum(args) / args.length : 0;
        if (name === "MAX" || name === "MAXIMO" || name === "MÁXIMO") return Math.max(...args);
        if (name === "MIN" || name === "MINIMO" || name === "MÍNIMO") return Math.min(...args);
        throw new Error(`Función no soportada: ${fn[1]}`);
      }
      const cell = rest.match(/^([A-Za-z]{1,3})(\d+)/);
      if (cell) {
        i += cell[0].length;
        return sheetRefValue(cell[1], cell[2]);
      }
      const num = rest.match(/^(\d+(?:\.\d+)?)/);
      if (num) {
        i += num[0].length;
        return Number(num[0]);
      }
      error(rest.slice(0, 8));
      return 0;
    };

    const parsePostfix = () => {
      let v = parsePrimary();
      ws();
      while (i < n && text[i] === "%") {
        i += 1;
        v /= 100;
        ws();
      }
      return v;
    };

    const parseUnary = () => {
      ws();
      if (text[i] === "+" || text[i] === "-") {
        const op = text[i];
        i += 1;
        const v = parseUnary();
        return op === "-" ? -v : v;
      }
      return parsePostfix();
    };

    const parseTerm = () => {
      let v = parseUnary();
      ws();
      while (i < n) {
        const ch = text[i];
        if (ch === "*") {
          i += 1;
          v *= parseUnary();
        } else if (ch === "/") {
          i += 1;
          const d = parseUnary();
          if (!d) throw new Error("División por cero no permitida.");
          v /= d;
        } else {
          break;
        }
        ws();
      }
      return v;
    };

    const parseExpr = () => {
      let v = parseTerm();
      ws();
      while (i < n) {
        const ch = text[i];
        if (ch === "+") { i += 1; v += parseTerm(); }
        else if (ch === "-") { i += 1; v -= parseTerm(); }
        else break;
        ws();
      }
      return v;
    };

    const result = parseExpr();
    ws();
    if (i < n) error(text.slice(i));
    if (!Number.isFinite(result)) throw new Error("El resultado de la fórmula no es válido.");
    if (result < 0) throw new Error("El precio no puede ser negativo.");
    return Math.round(result * 100) / 100;
  }

  function patchSheetCellsInPlace(cells) {
    if (typeof document === "undefined") return;
    cells.forEach((cell) => {
      // Buscar por product_price_id: tras un re-render r/c puede apuntar a otro producto.
      const ppid = Number(cell.ppid || (cell.entry && cell.entry.product_price_id) || 0);
      const td = (ppid ? document.querySelector(`#sheetTableBody td.cell-editable[data-ppid="${ppid}"]`) : null)
        || document.querySelector(`#sheetTableBody td.cell-editable[data-r="${cell.r}"][data-c="${cell.c}"]`);
      if (td && cell.entry) patchSheetCellInPlace(td, cell.r, cell.c, cell.entry.active_price);
    });
  }

  async function applyFormulaToSelection(expr) {
    if (!state.selectedCells.length) {
      toast("Selecciona una o más celdas editables primero", true);
      return false;
    }
    const cells = state.selectedCells.slice();
    const ids = cells.map((c) => c.product_price_id);
    const bridge = bridgeApi();
    const trimmedExpr = String(expr || "").trim();
    const isRelative = /^[+\-]/.test(trimmedExpr) || /%$/.test(trimmedExpr);

    if (sheetFormulaHasRefs(expr)) {
      const updates = [];
      const planned = new Map();
      const appliedFallback = new Set();
      const categories = Array.isArray(state.categories) ? state.categories : [];
      const priceFromResponse = typeof editedPriceFromResponse === "function"
        ? editedPriceFromResponse
        : (item, fallback) => {
          if (item && item.price_cents !== null && item.price_cents !== undefined) return Number(item.price_cents) / 100;
          if (item && item.new_price !== undefined && item.new_price !== null) return item.new_price;
          if (item && item.formatted) {
            const formatted = parseNumeric(item.formatted);
            if (formatted !== null) return formatted;
          }
          return fallback;
        };
      for (const cell of cells) {
        let value;
        try {
          value = evaluateSheetFormula(expr, cell.r);
        } catch (err) {
          toast(err.message || "Fórmula inválida", true, "formula_refs");
          return false;
        }
        const cat = categories[cell.c];
        updates.push({
          product_id: cell.row ? cell.row.product_id : null,
          variant_id: cat && cat.id !== undefined ? cat.id : null,
          product_price_id: cell.product_price_id,
          raw_value: String(value),
        });
        planned.set(cell.product_price_id, value);
      }

      let res;
      const usedBatch = !!(bridge && typeof bridge.apply_cell_updates === "function");
      if (usedBatch) {
        res = await api("apply_cell_updates", updates, `Fórmula ${expr}`);
      } else {
        let lastError = null;
        for (const cell of cells) {
          const item = await api("edit_cell", cell.product_price_id, String(planned.get(cell.product_price_id)), state.roundingRule);
          if (item && item.ok) {
            planned.set(cell.product_price_id, priceFromResponse(item, planned.get(cell.product_price_id)));
            appliedFallback.add(cell.product_price_id);
          } else lastError = (item && item.error) || lastError;
        }
        res = { ok: appliedFallback.size > 0, error: lastError };
      }
      if (!res || !res.ok) {
        toast((res && res.error) || "No se pudo aplicar la fórmula", true);
        return false;
      }
      const items = Array.isArray(res.results) ? res.results : (Array.isArray(res.items) ? res.items : []);
      cells.forEach((cell, cellIndex) => {
        if (!usedBatch && !appliedFallback.has(cell.product_price_id)) return;
        const cat = categories[cell.c];
        const item = items.find((entry) => String(entry.product_price_id) === String(cell.product_price_id))
          || items.find((entry) => cat && cat.id !== undefined
            && String(entry.product_id) === String(cell.row && cell.row.product_id)
            && String(entry.variant_id) === String(cat.id))
          || items[cellIndex];
        const fallback = planned.get(cell.product_price_id);
        cell.entry.active_price = item ? priceFromResponse(item, fallback) : fallback;
        if (typeof noteSheetPriceEdited === "function") noteSheetPriceEdited(cell.product_price_id, cell.entry.active_price);
      });
      if (typeof patchSheetCellsInPlace === "function") patchSheetCellsInPlace(cells);
      $("formulaPreviewBadge").hidden = true;
      toast(`Aplicado a ${cells.length} ${cells.length === 1 ? "celda" : "celdas"} en un solo lote`);
      updateSheetSelectionVisuals();
      scheduleSheetProof(80, true);
      loadOverflowFlags();
      return true;
    }

    if (bridge && typeof bridge.bulk_edit_cells === "function") {
      const bulkRes = await api("bulk_edit_cells", ids, expr, state.roundingRule, isRelative);
      if (bulkRes.ok) {
        applyBulkItemsTo(cells, bulkRes.items);
        $("formulaPreviewBadge").hidden = true;
        const applied = bulkRes.applied != null ? bulkRes.applied : ids.length;
        const failed = Array.isArray(bulkRes.errors) ? bulkRes.errors.length : 0;
        if (failed) {
          toast(`Se aplicaron ${applied} ${applied === 1 ? "precio" : "precios"}, pero ${failed} ${failed === 1 ? "precio no se pudo aplicar" : "precios no se pudieron aplicar"}. Revisa los precios que quedaron sin cambio.`, true);
        } else {
          toast(`Aplicado a ${applied} ${applied === 1 ? "celda" : "celdas"} en un solo lote`);
        }
        if (typeof patchSheetCellsInPlace === "function") patchSheetCellsInPlace(cells);
        updateSheetSelectionVisuals();
        scheduleSheetProof(80, true);
        loadOverflowFlags();
        return true;
      }
    }

    let okCount = 0;
    let lastError = null;
    for (const cell of cells) {
      const res = await api("edit_cell", cell.product_price_id, expr, state.roundingRule, false, isRelative);
      if (res.ok) {
        cell.entry.active_price = res.new_price;
        if (typeof noteSheetPriceEdited === "function") noteSheetPriceEdited(cell.product_price_id, res.new_price);
        okCount += 1;
      } else {
        lastError = res.error || lastError;
      }
    }
    if (okCount) {
      $("formulaPreviewBadge").hidden = true;
      toast(`Aplicado a ${okCount} ${okCount === 1 ? "celda" : "celdas"}`);
      if (typeof patchSheetCellsInPlace === "function") patchSheetCellsInPlace(cells);
      updateSheetSelectionVisuals();
      scheduleSheetProof(80, true);
      loadOverflowFlags();
      return true;
    }
    toast(lastError || "No se pudo aplicar la fórmula", true);
    return false;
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
          if (typeof noteSheetPriceEdited === "function") noteSheetPriceEdited(cell.product_price_id, res.new_price);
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
      if (changed) scheduleSheetProof(180, true);
      loadOverflowFlags();
      if (changed) toast(changed === 1 ? "Restaurada 1 celda a su precio base" : `Restauradas ${changed} celdas a su precio base`, false, "cell_reset");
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
      toast(`Rellenado hacia abajo en ${applied} ${applied === 1 ? "celda" : "celdas"}`, false, "fill_down");
      renderSheetGrid();
      updateSheetSelectionVisuals();
      scheduleSheetProof(180, true);
      loadOverflowFlags();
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
        if (res.ok) {
          cell.entry.active_price = res.new_price;
          if (typeof noteSheetPriceEdited === "function") noteSheetPriceEdited(cell.product_price_id, res.new_price);
          okCount += 1;
        }
      }
      if (okCount) finish(okCount);
      else toast("No se pudo rellenar hacia abajo", true);
    })();
  }

  function activeBrandId() {
    const rawId = state.activeBrand ? state.activeBrand.id : null;
    const numId = Number(rawId);
    return rawId !== null && rawId !== undefined && rawId !== "" && Number.isFinite(numId) ? numId : null;
  }

  async function runUndo() {
    const res = await api("undo_last_batch", activeBrandId());
    if (res.ok && res.rolled_back) {
      toast("Cambio revertido");
      await refreshActiveContext();
      if (state.view === "sheet") scheduleSheetProof(180, true);
    } else {
      toast(res.message || res.error || "Sin cambios para revertir");
    }
  }

  async function runRedo() {
    const res = await api("redo_last_batch", activeBrandId());
    if (res.ok && res.redone) {
      toast("Cambio rehecho");
      await refreshActiveContext();
      if (state.view === "sheet") scheduleSheetProof(180, true);
    } else {
      toast(res.message || res.error || "Sin cambios para rehacer");
    }
  }

  async function runLinkUndo() {
    const context = currentLinkContext();
    if (!context) return;
    const btn = $("btnLinkUndo");
    if (btn) btn.disabled = true;
    try {
      const res = await api("undo_link_move", context.templateId, context.pageSlug);
      if (!isCurrentLinkContext(context)) return;
      if (res && res.ok) {
        applyLinkPayload(res);
        toast(res.undone ? "Movimiento deshecho" : "No hay movimientos por deshacer", false, "links_undo");
        await renderLiveProof({ skipReloadLinks: true });
      } else {
        toast((res && res.error) || "No hay movimientos por deshacer", true, "links_undo");
      }
    } catch (error) {
      if (isCurrentLinkContext(context)) toast(error.message || "No hay movimientos por deshacer", true, "links_undo");
    } finally {
      if (isCurrentLinkContext(context)) syncLinkHudState();
      else if (btn) btn.disabled = true;
    }
  }

  async function runLinkRedo() {
    const context = currentLinkContext();
    if (!context) return;
    const btn = $("btnLinkRedo");
    if (btn) btn.disabled = true;
    try {
      const res = await api("redo_link_move", context.templateId, context.pageSlug);
      if (!isCurrentLinkContext(context)) return;
      if (res && res.ok) {
        applyLinkPayload(res);
        toast(res.redone ? "Movimiento rehecho" : "No hay movimientos por rehacer", false, "links_redo");
        await renderLiveProof({ skipReloadLinks: true });
      } else {
        toast((res && res.error) || "No hay movimientos por rehacer", true, "links_redo");
      }
    } catch (error) {
      if (isCurrentLinkContext(context)) toast(error.message || "No hay movimientos por rehacer", true, "links_redo");
    } finally {
      if (isCurrentLinkContext(context)) syncLinkHudState();
      else if (btn) btn.disabled = true;
    }
  }

  async function handleLinkHistoryShortcut(keyEv) {
    if (state.view !== "preview" || !state.linksUnlocked) return false;
    if (!(keyEv.ctrlKey || keyEv.metaKey)) return false;
    const el = document.activeElement;
    if (el && (el.tagName === "INPUT" || el.tagName === "TEXTAREA" || el.tagName === "SELECT" || el.isContentEditable)) return false;
    const key = String(keyEv.key || "").toLowerCase();
    if (key === "z" && !keyEv.shiftKey) {
      keyEv.preventDefault();
      await runLinkUndo();
      return true;
    }
    if (key === "y" || (key === "z" && keyEv.shiftKey)) {
      keyEv.preventDefault();
      await runLinkRedo();
      return true;
    }
    return false;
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

  function updateRowName(productId, newName) {
    for (const list of [state.previewRows, state.sheetRows]) {
      for (const r of (list || [])) {
        if (r.product_id === productId) r.display_name = newName;
      }
    }
    delete state.spellFlags[productId];
  }

  function beginDishNameEdit(container, productId) {
    if (!container || container.querySelector(".dish-name-inline-input")) return;
    const nameEl = container.querySelector(".dish-name");
    if (!nameEl) return;
    const existing = (state.previewRows || []).find((r) => r.product_id === productId)
      || (state.sheetRows || []).find((r) => r.product_id === productId);
    const original = String((existing && existing.display_name) || nameEl.textContent || "");
    const parent = nameEl.parentNode;
    const input = document.createElement("input");
    input.type = "text";
    input.className = "dish-name-inline-input";
    input.value = original;
    parent.replaceChild(input, nameEl);
    input.focus();
    input.select();

    let finished = false;
    const restore = () => {
      if (input.parentNode === parent) parent.replaceChild(nameEl, input);
    };
    const finish = async (save) => {
      if (finished) return;
      finished = true;
      const newName = input.value.trim();
      if (!save || !newName || newName === original) {
        restore();
        return;
      }
      const res = await api("rename_product", productId, newName);
      if (!res || !res.ok) {
        toast((res && res.error) || "No se pudo guardar el cambio de nombre", true, "spell_fix");
        restore();
        return;
      }
      updateRowName(productId, newName);
      toast(`Corregido: ${newName}`, false, "spell_fix");
      if (state.view === "sheet") renderSheetGrid();
      else { renderPreviewTable(); renderLiveProof(); }
      loadOverflowFlags();
    };
    input.addEventListener("keydown", (e) => {
      if (e.key === "Enter") { e.preventDefault(); finish(true); }
      else if (e.key === "Escape") { e.preventDefault(); finish(false); }
    });
    input.addEventListener("blur", () => finish(true));
  }

  function focusDishNameEdit(productId, attempts = 10) {
    const bodyId = state.view === "sheet" ? "sheetTableBody" : "previewTableBody";
    let row = document.querySelector(`#${bodyId} tr[data-pid="${productId}"]`);
    if (!row && state.view !== "preview") {
      const previewTab = document.querySelector('[data-switch-view="preview"]');
      if (previewTab) previewTab.click();
    }
    if (!row) {
      if (attempts > 0) {
        setTimeout(() => focusDishNameEdit(productId, attempts - 1), 120);
      } else {
        toast("No se encontró el platillo en esta vista", true);
      }
      return;
    }
    row.scrollIntoView({ block: "center", behavior: prefersReducedMotion() ? "auto" : "smooth" });
    const container = row.querySelector(".dish-cell") || row.querySelector(".dish-flex-row") || row;
    beginDishNameEdit(container, productId);
  }

  async function goFixFirstSpelling() {
    const pendingId = Object.keys(state.spellFlags || {})
      .map(Number)
      .find((pid) => {
        const r = state.spellFlags[pid];
        return r && r.has_issues && !state.ignoredSpellIds.has(pid);
      });
    if (!pendingId) {
      toast("No quedan palabras por corregir");
      return;
    }
    const row = (state.previewRows || []).find((r) => r.product_id === pendingId)
      || (state.sheetRows || []).find((r) => r.product_id === pendingId);
    closeModal("exportModal");
    if (row && row.page_name) {
      const page = (state.pages || []).find((p) => p.name && p.name.toLowerCase() === String(row.page_name).toLowerCase());
      if (page) {
        state.activePage = page;
        renderPagePaginator();
        if (state.view === "preview") renderPreviewTable();
      }
    }
    setTimeout(() => focusDishNameEdit(pendingId), 30);
  }

  function showSpellPopover(anchorEl, spell, productId) {
    const pop = $("spellPopover");
    const rect = anchorEl.getBoundingClientRect();
    const flags = spell.flags || [];
    const catWords = catalogWordSet();

    pop.innerHTML = flags.map((f, fIdx) => {
      // Preferir sugerencias que ya existen en la carta; si no hay, mostrar las del corrector
      const allSugs = f.suggestions || [];
      const inMenuSugs = allSugs.filter((s) => {
        const n = s.normalize("NFD").replace(/[\u0300-\u036f]/g, "").toLowerCase();
        return (catWords.get(n) || 0) >= 1;
      });
      const shownSugs = inMenuSugs.length ? inMenuSugs : allSugs.slice(0, 4);
      return `
        <div class="spell-popover-title">${f.severity === "accent" ? "Acento faltante" : "Falta de ortografía"}: "${escapeHtml(f.word)}"</div>
        <div class="muted-note" style="margin-bottom:6px">${shownSugs.length ? "Corrige con un clic:" : "Revisa o ignora antes de exportar."}</div>
        <div class="spell-sug-list">
          ${shownSugs.map((s) => `<button type="button" class="spell-sug-chip" data-apply-sug="${escapeHtml(s)}" data-flag-idx="${fIdx}">Cambiar a "${escapeHtml(s)}"</button>`).join("")}
        </div>
      `;
    }).join("<hr class='modal-divider'/>") + `
      <div class="spell-popover-actions">
        <button type="button" class="ghost-btn" id="btnEditSpellName">Editar nombre</button>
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
          updateRowName(productId, newName);
          pop.hidden = true;
          toast(`Corregido: ${newName}`, false, "spell_fix");
          if (state.view === "sheet") renderSheetGrid();
          else { renderPreviewTable(); renderLiveProof(); }
          loadOverflowFlags();
        } else {
          toast(res.error || "No se pudo guardar el cambio de nombre", true, "spell_fix");
        }
      });
    });

    pop.querySelector("#btnEditSpellName").addEventListener("click", () => {
      pop.hidden = true;
      focusDishNameEdit(productId);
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

  function exportBlockState() {
    const spelling = unresolvedSpellingCount() > 0
      && !($("expConfirmSpelling") && $("expConfirmSpelling").checked);
    const missing = (state.lastPreflightMissingFonts || []).filter(Boolean).length > 0;
    const printFormat = !!($("expFmtPdf") && $("expFmtPdf").checked)
      || !!($("expFmtTif") && $("expFmtTif").checked);
    const fonts = missing && printFormat
      && !($("expConfirmMissingFonts") && $("expConfirmMissingFonts").checked);
    return { spelling, fonts };
  }

  function syncExportGate() {
    const btn = $("btnRunExport");
    if (!btn) return;
    const block = exportBlockState();
    btn.disabled = block.spelling || block.fonts;
    btn.title = block.fonts
      ? "Confirma el riesgo de exportar sin las fuentes, o instálalas con Reemplazar fuentes"
      : (block.spelling ? "Confirma los avisos de ortografía o corrige las palabras" : "");
  }

  function updateExportSpellingGate() {
    const pending = unresolvedSpellingCount();
    const box = $("exportSpellWarning");
    const chk = $("expConfirmSpelling");
    if (!box) return;
    if (pending > 0) {
      box.hidden = false;
      const text = $("exportSpellWarningText");
      if (text) text.textContent = pending === 1 ? "Hay 1 palabra que podría estar mal escrita." : `Hay ${pending} palabras que podrían estar mal escritas.`;
      if (chk) chk.checked = false;
    } else {
      box.hidden = true;
      if (chk) chk.checked = false;
    }
    syncExportGate();
  }

  function refreshExportGateAfterRun() {
    syncExportGate();
  }

  document.addEventListener("click", (e) => {
    const pop = $("spellPopover");
    if (!pop.hidden && !pop.contains(e.target) && !e.target.closest("[data-spell-pid]")) {
      pop.hidden = true;
    }
    if (activePortionPop && !activePortionPop.contains(e.target) && !e.target.closest("[data-portion-pid]")) {
      closePortionPopover();
    }
  });

  // ---------- Zoom & Pan estilo Photoshop (hacia el cursor + scroll cámara) ----------
  let proofInteractTimer = null;
  let proofInteractHeld = false;

  function setProofInteracting(held, kind = "is-panning") {
    proofInteractHeld = Boolean(held);
    const pane = document.querySelector(".proofing-pane");
    if (!pane) return;
    if (proofInteractHeld) {
      if (proofInteractTimer) {
        clearTimeout(proofInteractTimer);
        proofInteractTimer = null;
      }
      pane.classList.remove("is-panning", "is-zooming");
      pane.classList.add("is-interacting", kind);
    } else {
      if (proofInteractTimer) clearTimeout(proofInteractTimer);
      proofInteractTimer = null;
      pane.classList.remove("is-interacting", "is-panning", "is-zooming");
    }
  }

  function pulseProofInteracting(holdMs = 650, kind = "is-panning") {
    const pane = document.querySelector(".proofing-pane");
    if (!pane) return;
    pane.classList.remove("is-panning", "is-zooming");
    pane.classList.add("is-interacting", kind);
    if (proofInteractTimer) clearTimeout(proofInteractTimer);
    proofInteractTimer = setTimeout(() => {
      proofInteractTimer = null;
      if (!proofInteractHeld) pane.classList.remove("is-interacting", kind);
    }, holdMs);
  }

  function clampPan() {
    const stage = $("proofingStage");
    const paper = $("specimenPaper");
    if (!stage || !paper) return;
    const viewW = stage.clientWidth;
    const viewH = stage.clientHeight;
    if (!viewW || !viewH) return;
    const paperW = (paper.offsetWidth || viewW) * state.zoom;
    const paperH = (paper.offsetHeight || viewH) * state.zoom;
    const maxPanX = Math.max(0, (paperW - viewW) / 2 + Math.min(viewW * 0.25, paperW * 0.25));
    const maxPanY = Math.max(0, (paperH - viewH) / 2 + Math.min(viewH * 0.25, paperH * 0.25));
    state.panX = Math.max(-maxPanX, Math.min(maxPanX, state.panX));
    state.panY = Math.max(-maxPanY, Math.min(maxPanY, state.panY));
  }

  function applyZoomTransform() {
    const frame = $("specimenFrame");
    if (!frame) return;
    clampPan();
    frame.style.transform = `translate3d(${state.panX}px, ${state.panY}px, 0) scale(${state.zoom})`;
    $("btnZoomReset").textContent = `${Math.round(state.zoom * 100)}%`;
  }

  function scheduleZoomTransform() {
    if (!zoomFrame) {
      zoomFrame = requestAnimationFrame(() => {
        zoomFrame = 0;
        applyZoomTransform();
      });
    }
  }

  function setZoom(next, focalClientX = null, focalClientY = null, defer = false) {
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
    if (defer) scheduleZoomTransform();
    else applyZoomTransform();
  }

  // ---------- Modals ----------
  function canCloseModal(modal) {
    if (!modal) return false;
    const licLocked = modal.id === "licenseGateModal"
      && state.license && state.license.required && !state.license.active && !state.demoMode;
    return !licLocked
      && !(state.isImporting && modal.id === "importModal")
      && !(state.isExporting && modal.id === "exportModal")
      && !(state.fontModalBusy && modal.id === "fontReplaceModal")
      && !(state.unifyApplying && modal.id === "unifyVariantsModal");
  }

  function openModal(id) {
    const modal = $(id);
    if (!modal) return;
    modal._closeToken = (modal._closeToken || 0) + 1;
    const card = modal.querySelector(".modal-card");
    if (card) {
      card.style.opacity = "";
      card.style.transform = "";
    }
    if (!modal.hidden) return;
    document.querySelectorAll(".modal-backdrop:not([hidden])").forEach((other) => {
      if (other !== modal) other.hidden = true;
    });
    modal.hidden = false;
  }

  function closeModal(id) {
    const modal = $(id);
    if (!modal) return;
    if (id === "licenseGateModal" && !canCloseModal(modal)) return;
    if (id === "unifyVariantsModal") closeUnifyTargetPicker();
    modal._closeToken = (modal._closeToken || 0) + 1;
    modal.hidden = true;
    const card = modal.querySelector(".modal-card");
    if (card) {
      card.style.opacity = "";
      card.style.transform = "";
    }
  }

  // ---------- Unificar platillos entre variantes / idiomas ----------
  function normalizeUnifySearch(value) {
    return String(value || "").normalize("NFD").replace(/[\u0300-\u036f]/g, "").toLowerCase().trim();
  }

  function filterUnifyVariantsList() {
    const list = $("unifyList");
    const input = $("unifySearchInput");
    if (!list || !input) return;
    const query = normalizeUnifySearch(input.value);
    const rows = Array.from(list.querySelectorAll(".unify-row"));
    let visible = 0;
    rows.forEach((row) => {
      const select = row.querySelector(".unify-target-select");
      const selectedText = select && select.options && select.selectedIndex >= 0 && select.options[select.selectedIndex]
        ? select.options[select.selectedIndex].textContent || ""
        : "";
      const searchText = `${row.dataset.search || row.dataset.baseSearch || ""} ${selectedText}`;
      row.hidden = Boolean(query) && !normalizeUnifySearch(searchText).includes(query);
      if (!row.hidden) visible += 1;
    });
    let empty = list.querySelector(".unify-search-empty");
    if (query && rows.length && visible === 0) {
      if (!empty) {
        empty = document.createElement("div");
        empty.className = "unify-search-empty";
        empty.textContent = "Ningún platillo coincide con esa búsqueda";
        list.appendChild(empty);
      }
      empty.hidden = false;
    } else if (empty) {
      empty.hidden = true;
    }
  }

  function unifyVariantPageLabel(item) {
    const raw = item.page_name || (item.page_num !== null && item.page_num !== undefined && item.page_num !== ""
      ? `Pag ${item.page_num}`
      : "");
    const match = String(raw).match(/\d+/);
    return match ? `Pag ${match[0]}` : (raw || "Sin página");
  }

  function unifyConfidenceClass(value) {
    const score = Number(value);
    if (!Number.isFinite(score)) return "is-low";
    if (score >= 80) return "is-high";
    if (score >= 65) return "is-medium";
    return "is-low";
  }

  function unifyVariantsRowHtml(item, isCandidate, targets) {
    const sourceId = escapeHtml(item.source_product_id);
    const targetId = isCandidate && item.target_product_id !== null && item.target_product_id !== undefined
      ? String(item.target_product_id)
      : "";
    const checked = isCandidate && item.auto_checked === true;
    const page = unifyVariantPageLabel(item);
    const targetOptions = targets.map((target) => {
      const selected = String(target.product_id) === targetId ? " selected" : "";
      const price = target.price !== null && target.price !== undefined && target.price !== ""
        ? ` (${escapeHtml(formatMoney(target.price))})`
        : "";
      return `<option value="${escapeHtml(target.product_id)}"${selected}>${escapeHtml(unifyVariantPageLabel(target))} · ${escapeHtml(target.display_name || "")}${price}</option>`;
    }).join("");
    const selectedTarget = targets.find((target) => String(target.product_id) === targetId);
    const baseSearch = [page, item.source_name || "", formatMoney(item.source_price)].join(" ");
    const selectedSearch = selectedTarget
      ? `${unifyVariantPageLabel(selectedTarget)} ${selectedTarget.display_name || ""} ${formatMoney(selectedTarget.price)}`
      : "";
    const searchText = `${baseSearch} ${selectedSearch}`.trim();
    const confidence = Number(item.confidence);
    const confidenceHtml = isCandidate
      ? `<span class="unify-confidence-badge ${unifyConfidenceClass(confidence)}">${Number.isFinite(confidence) ? Math.round(confidence) : 0}%</span>
         <span class="unify-reasons">${escapeHtml(unifyVariantReasons(item, page))}</span>`
      : `<span class="unify-confidence-badge is-low">Manual</span>
         <span class="unify-reasons">Elige un destino para unirlo a mano</span>`;
    return `<div class="unify-row${isCandidate ? "" : " is-unmatched"}" data-source-id="${sourceId}" data-suggested="${checked ? "true" : "false"}" data-base-search="${escapeHtml(baseSearch)}" data-search="${escapeHtml(searchText)}">
      <label class="unify-approve">
        <input type="checkbox" class="unify-check" data-source-id="${sourceId}" aria-label="Unificar ${escapeHtml(item.source_name || "")}"${checked ? " checked" : ""} />
      </label>
      <div class="unify-source">
        <span class="unify-page">${escapeHtml(page)}</span>
        <span class="unify-source-name">${escapeHtml(item.source_name || "")}</span>
        <span class="unify-source-price">${escapeHtml(formatMoney(item.source_price))}</span>
      </div>
      <span class="unify-arrow" aria-hidden="true">→</span>
      <div class="unify-target-wrap">
        <select class="unify-target-select modal-select" data-source-id="${sourceId}" aria-label="Destino para ${escapeHtml(item.source_name || "")}">
          <option value="">— No unificar —</option>
          ${targetOptions}
        </select>
        <button type="button" class="unify-target-search-btn" data-unify-pick="${sourceId}" title="Buscar un platillo destino por nombre" aria-label="Buscar destino para ${escapeHtml(item.source_name || "")}" aria-controls="unifyTargetPicker" aria-expanded="false">
          <svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="11" cy="11" r="7"></circle><path d="m20 20-4-4"></path></svg>
        </button>
      </div>
      <div class="unify-confidence">${confidenceHtml}</div>
    </div>`;
  }

  function unifyVariantReasons(item, page) {
    const reasons = (Array.isArray(item.reasons) ? item.reasons : [])
      .map((reason) => String(reason || "").trim())
      .filter((reason) => reason && reason !== String(item.page_name || "").trim() && reason !== page);
    return reasons.join(" · ") || "Coincidencia automática";
  }

  function renderUnifyVariantsList() {
    const list = $("unifyList");
    if (!list) return;
    if ($("unifyTargetPicker")) closeUnifyTargetPicker();
    const selectAll = $("unifySelectAll");
    const summary = $("unifySummaryMeta");
    const preview = state.unifyVariants || {};
    const candidates = Array.isArray(preview.candidates) ? preview.candidates : [];
    const unmatched = Array.isArray(preview.unmatched_source) ? preview.unmatched_source : [];
    const targets = Array.isArray(preview.available_targets) ? preview.available_targets : [];
    const suggested = candidates.filter((item) => item.auto_checked === true).length;
    const total = candidates.length + unmatched.length;

    if (state.unifyLoading) {
      list.innerHTML = `<div class="unify-empty">Buscando platillos equivalentes…</div>`;
      if (summary) summary.textContent = "Buscando propuestas…";
    } else if (state.unifyVariantsError) {
      list.innerHTML = `<div class="unify-empty is-error">${escapeHtml(state.unifyVariantsError)}</div>`;
      if (summary) summary.textContent = "No se pudieron preparar las propuestas";
    } else if (!total) {
      list.innerHTML = `<div class="unify-empty">Todos los platillos de esta variante ya están unificados en la misma fila.<p class="unify-empty-hint">No hace falta hacer nada aquí: ambas cartas ya comparten fila en la Hoja de Cálculo. Si quieres revisar otra pareja de cartas, cámbialas en los menús de arriba.</p></div>`;
      if (summary) summary.textContent = "0 sugeridos de 0 · 0 sin pareja";
    } else {
      list.innerHTML = candidates.map((item) => unifyVariantsRowHtml(item, true, targets)).join("")
        + unmatched.map((item) => unifyVariantsRowHtml(item, false, targets)).join("");
      if (summary) {
        summary.textContent = `${suggested} sugerido${suggested === 1 ? "" : "s"} de ${total} · ${unmatched.length} sin pareja`;
      }
    }
    if (selectAll) selectAll.disabled = state.unifyLoading || state.unifyApplying || suggested === 0;
    if ($("unifySearchInput")) filterUnifyVariantsList();
    updateUnifyVariantsSelection();
  }

  function updateUnifyVariantsSelection() {
    const list = $("unifyList");
    const button = $("btnApplyUnifyVariants");
    const selectAll = $("unifySelectAll");
    if (!list) return;
    const rows = Array.from(list.querySelectorAll(".unify-row"));
    let selected = 0;
    rows.forEach((row) => {
      const check = row.querySelector(".unify-check");
      const target = row.querySelector(".unify-target-select");
      if (!check || !target) return;
      if (check.checked && !target.value) check.checked = false;
      if (check.checked && target.value) selected += 1;
    });
    if (button) {
      button.disabled = state.unifyLoading || state.unifyApplying || selected === 0;
      button.textContent = state.unifyApplying
        ? "Unificando…"
        : `Unificar ${selected} platillo${selected === 1 ? "" : "s"}`;
    }
    if (selectAll) {
      const suggestedRows = rows.filter((row) => row.dataset.suggested === "true");
      const checkedCount = suggestedRows.filter((row) => {
        const check = row.querySelector(".unify-check");
        const target = row.querySelector(".unify-target-select");
        return check && check.checked && target && target.value;
      }).length;
      selectAll.checked = suggestedRows.length > 0 && checkedCount === suggestedRows.length;
      selectAll.indeterminate = checkedCount > 0 && checkedCount < suggestedRows.length;
      selectAll.disabled = state.unifyLoading || state.unifyApplying || suggestedRows.length === 0;
    }
  }

  function onUnifySelectAllChange() {
    const checked = Boolean($("unifySelectAll") && $("unifySelectAll").checked);
    const list = $("unifyList");
    if (!list) return;
    list.querySelectorAll('.unify-row[data-suggested="true"]').forEach((row) => {
      const check = row.querySelector(".unify-check");
      const target = row.querySelector(".unify-target-select");
      if (check && target && target.value) check.checked = checked;
    });
    updateUnifyVariantsSelection();
  }

  function onUnifyVariantsListChange(event) {
    const control = event.target;
    if (!control.classList) return;
    const isTarget = control.classList.contains("unify-target-select");
    const isCheck = control.classList.contains("unify-check");
    if (!isTarget && !isCheck) return;
    const row = control.closest(".unify-row");
    if (!row) return;
    const check = row.querySelector(".unify-check");
    if (isTarget && check) check.checked = Boolean(control.value);
    if (isTarget && row.dataset) {
      const selected = control.options && control.selectedIndex >= 0 ? control.options[control.selectedIndex] : null;
      row.dataset.search = `${row.dataset.baseSearch || ""} ${selected ? selected.textContent || "" : ""}`.trim();
    }
    updateUnifyVariantsSelection();
    if ($("unifySearchInput")) filterUnifyVariantsList();
  }

  function closeUnifyTargetPicker() {
    const picker = $("unifyTargetPicker");
    if (!picker) return;
    picker.hidden = true;
    picker._unifyButton = null;
    picker._unifySelect = null;
    const input = picker.querySelector(".unify-picker-input");
    if (input) input.value = "";
    const options = picker.querySelector(".unify-picker-options");
    if (options) options.innerHTML = "";
    const list = $("unifyList");
    if (list) list.querySelectorAll(".unify-target-search-btn").forEach((button) => button.setAttribute("aria-expanded", "false"));
  }

  function renderUnifyTargetPickerOptions() {
    const picker = $("unifyTargetPicker");
    if (!picker || picker.hidden) return;
    const input = picker.querySelector(".unify-picker-input");
    const options = picker.querySelector(".unify-picker-options");
    const select = picker._unifySelect;
    if (!input || !options || !select) return;
    const query = normalizeUnifySearch(input.value);
    const preview = state.unifyVariants || {};
    const targets = (Array.isArray(preview.available_targets) ? preview.available_targets : []).filter((target) => {
      const price = target.price !== null && target.price !== undefined && target.price !== "" ? formatMoney(target.price) : "";
      return normalizeUnifySearch(`${unifyVariantPageLabel(target)} ${target.display_name || ""} ${price} ${target.price || ""}`).includes(query);
    });
    const targetHtml = targets.map((target) => {
      const id = String(target.product_id);
      const price = target.price !== null && target.price !== undefined && target.price !== ""
        ? ` (${escapeHtml(formatMoney(target.price))})`
        : "";
      const selected = select.value === id ? " is-selected" : "";
      return `<button type="button" class="unify-picker-opt${selected}" data-unify-target-id="${escapeHtml(id)}">${escapeHtml(unifyVariantPageLabel(target))} · ${escapeHtml(target.display_name || "")}${price}</button>`;
    }).join("");
    options.innerHTML = `<button type="button" class="unify-picker-opt${select.value ? "" : " is-selected"}" data-unify-target-id="">— No unificar —</button>${targetHtml}${targets.length ? "" : '<div class="unify-picker-empty">Ningún destino coincide con esa búsqueda</div>'}`;
  }

  function openUnifyTargetPicker(button) {
    const picker = $("unifyTargetPicker");
    const row = button.closest(".unify-row");
    const select = row && row.querySelector(".unify-target-select");
    const input = picker && picker.querySelector(".unify-picker-input");
    if (!picker || !select || !input) return;
    if (!picker.hidden && picker._unifyButton === button) {
      closeUnifyTargetPicker();
      return;
    }
    closeUnifyTargetPicker();
    picker._unifyButton = button;
    picker._unifySelect = select;
    picker.hidden = false;
    button.setAttribute("aria-expanded", "true");
    input.value = "";
    renderUnifyTargetPickerOptions();
    const rect = button.getBoundingClientRect();
    const width = Math.min(340, Math.max(0, window.innerWidth - 24));
    const left = Math.max(12, Math.min(rect.right - width, window.innerWidth - width - 12));
    let top = rect.bottom + 6;
    if (top + picker.offsetHeight > window.innerHeight - 12) top = Math.max(12, rect.top - picker.offsetHeight - 6);
    picker.style.width = `${width}px`;
    picker.style.left = `${left}px`;
    picker.style.top = `${top}px`;
    input.focus();
  }

  function collectUnifyVariantsPairs() {
    const list = $("unifyList");
    if (!list) return { pairs: [], duplicate: null };
    const preview = state.unifyVariants || {};
    const targets = Array.isArray(preview.available_targets) ? preview.available_targets : [];
    const seenTargets = new Set();
    const pairs = [];
    let duplicate = null;
    Array.from(list.querySelectorAll(".unify-row")).forEach((row) => {
      if (duplicate) return;
      const check = row.querySelector(".unify-check");
      const target = row.querySelector(".unify-target-select");
      if (!check || !check.checked || !target || !target.value) return;
      const sourceId = Number(row.dataset.sourceId);
      const targetId = Number(target.value);
      if (!Number.isFinite(sourceId) || !Number.isFinite(targetId)) return;
      if (seenTargets.has(targetId)) {
        const targetItem = targets.find((item) => Number(item.product_id) === targetId);
        duplicate = { targetId, targetName: (targetItem && targetItem.display_name) || `destino ${targetId}` };
        return;
      }
      seenTargets.add(targetId);
      pairs.push({ source_product_id: sourceId, target_product_id: targetId });
    });
    return { pairs, duplicate };
  }

  function setUnifyVariantsBusy(busy) {
    state.unifyApplying = !!busy;
    ["unifySourceSelect", "unifyTargetSelect", "unifySelectAll", "btnApplyUnifyVariants"].forEach((id) => {
      const control = $(id);
      if (control) control.disabled = !!busy;
    });
    const modal = $("unifyVariantsModal");
    if (modal) modal.querySelectorAll("input, select, button").forEach((control) => { control.disabled = !!busy; });
    updateUnifyVariantsSelection();
  }

  async function loadUnifyVariantsPreview(autoDetect = false) {
    if (!state.activeBrand || !state.activeMenu) return;
    const source = $("unifySourceSelect");
    const target = $("unifyTargetSelect");
    if (!source || !target) return;
    // Si el usuario elige en un select la carta que ya está en el otro, se intercambian solos.
    if (autoDetect !== true && source.value && source.value === target.value) {
      const prevSource = state.unifyLastSource;
      const prevTarget = state.unifyLastTarget;
      if (prevSource && source.value !== prevSource) {
        target.value = prevSource;
      } else if (prevTarget && target.value !== prevTarget) {
        source.value = prevTarget;
      }
    }
    state.unifyLastSource = source.value || "";
    state.unifyLastTarget = target.value || "";
    const seq = ++unifyVariantsSeq;
    state.unifyLoading = true;
    state.unifyVariants = null;
    state.unifyVariantsError = "";
    renderUnifyVariantsList();
    const isAuto = autoDetect === true;
    const res = await api(
      "preview_unify_variants",
      state.activeBrand.code,
      state.activeMenu,
      isAuto ? null : (source.value || null),
      isAuto ? null : (target.value || null)
    );
    if (seq !== unifyVariantsSeq) return;
    state.unifyLoading = false;
    if (!res || !res.ok) {
      state.unifyVariantsError = (res && res.error) || "No se pudieron cargar las propuestas.";
      toast(state.unifyVariantsError, true);
      renderUnifyVariantsList();
      return;
    }
    if (res.source_variant && Array.from(source.options).some((o) => o.value === res.source_variant)) {
      source.value = res.source_variant;
    }
    if (res.target_variant && Array.from(target.options).some((o) => o.value === res.target_variant)) {
      target.value = res.target_variant;
    }
    state.unifyLastSource = source.value || "";
    state.unifyLastTarget = target.value || "";
    state.unifyVariants = {
      variants: Array.isArray(res.variants) ? res.variants : [],
      candidates: Array.isArray(res.candidates) ? res.candidates : [],
      unmatched_source: Array.isArray(res.unmatched_source) ? res.unmatched_source : [],
      available_targets: Array.isArray(res.available_targets) ? res.available_targets : [],
    };
    renderUnifyVariantsList();
  }

  function openUnifyVariantsModal() {
    if (!state.activeBrand || state.categories.length < 2) {
      toast("Necesitas al menos dos variantes para unificar idiomas", true);
      return;
    }
    const options = state.categories.map((cat) =>
      `<option value="${escapeHtml(cat.code)}">${escapeHtml(cat.name || cat.code)}</option>`
    ).join("");
    const source = $("unifySourceSelect");
    const target = $("unifyTargetSelect");
    if (!source || !target) return;
    closeUnifyTargetPicker();
    const search = $("unifySearchInput");
    if (search) search.value = "";
    const badge = $("unifyMenuBadge");
    if (badge) badge.textContent = prettyMenu(state.activeMenu);
    source.innerHTML = options;
    target.innerHTML = options;
    const activeCode = state.activeCategory && state.activeCategory.code;
    const sourceCode = state.categories.some((cat) => cat.code === activeCode) ? activeCode : state.categories[0].code;
    const baseCode = state.categories.find((cat) => String(cat.code).replace(/[.\s_-]/g, "").toUpperCase() === "UG");
    const targetCode = baseCode && baseCode.code !== sourceCode
      ? baseCode.code
      : state.categories.find((cat) => cat.code !== sourceCode).code;
    source.value = sourceCode;
    target.value = targetCode;
    state.unifyLastSource = source.value || "";
    state.unifyLastTarget = target.value || "";
    openModal("unifyVariantsModal");
    loadUnifyVariantsPreview(true);
  }

  async function applyUnifyVariants() {
    if (!state.activeBrand || !state.activeMenu || state.unifyApplying) return;
    const { pairs, duplicate } = collectUnifyVariantsPairs();
    if (duplicate) {
      toast(`"${duplicate.targetName}" ya está elegido como destino para más de un platillo. Cambia uno de los destinos antes de unificar.`, true, "unify_duplicate_target");
      return;
    }
    if (!pairs.length) {
      toast("Marca al menos un platillo con destino para unificar", true);
      return;
    }
    setUnifyVariantsBusy(true);
    try {
      const res = await api("apply_unify_variants", state.activeBrand.code, state.activeMenu, pairs);
      if (!res || !res.ok) {
        toast((res && res.error) || "No se pudieron unificar los platillos", true);
        return;
      }
      closeModal("unifyVariantsModal");
      toast(`${res.merged_count} platillos unificados en la Hoja de Cálculo`);
      await loadMultiCategorySheet();
      scheduleSheetProof(60, true);
    } finally {
      setUnifyVariantsBusy(false);
    }
  }

  async function withNativePicker(method, ...args) {
    const modal = Array.from(document.querySelectorAll(".modal-backdrop:not([hidden])"))
      .find((entry) => canCloseModal(entry));
    if (modal) modal.hidden = true;
    try {
      return await api(method, ...args);
    } finally {
      if (modal && !document.querySelector(".modal-backdrop:not([hidden])")) modal.hidden = false;
    }
  }

  function syncExportTifDemoNotice() {
    const note = $("expTifDemoNotice");
    if (!note) return;
    note.hidden = !(state.demoMode && state.license && state.license.required && !state.license.active);
  }

  function setExportBusy(busy) {
    state.isExporting = !!busy;
    const modal = $("exportModal");
    if (!modal) return;
    modal.querySelectorAll("input, select, button, textarea").forEach((el) => { el.disabled = busy; });
    const card = modal.querySelector(".modal-card");
    if (card) card.classList.toggle("is-busy", busy);
  }

  function setImportBusy(busy) {
    state.isImporting = !!busy;
    ["btnWizBack", "btnWizSkipExcel", "btnWizNext2", "btnShowManage", "btnQuickAddDesign"].forEach((id) => {
      const el = $(id);
      if (el) el.disabled = busy;
    });
    document.querySelectorAll('[data-wizard-panel="3"] input, [data-wizard-panel="3"] select, [data-wizard-panel="3"] textarea, [data-wizard-panel="3"] button').forEach((el) => {
      el.disabled = busy;
    });
    document.querySelectorAll('[data-close-modal="importModal"]').forEach((el) => { el.disabled = busy; });
    const card = $("importModal") ? $("importModal").querySelector(".modal-card") : null;
    if (card) card.classList.toggle("is-busy", busy);
  }

  function sanitizeFileBase(value) {
    return String(value || "")
      .replace(/[<>:"/\\|?*\u0000-\u001f]/g, "_")
      .replace(/\s+/g, "_")
      .replace(/^[._\s]+|[._\s]+$/g, "") || "Carta";
  }

  // Página que el usuario está viendo, como índice real en state.pages.
  // Prioridad determinista: celda de hoja -> filtro de página -> página activa.
  // Los nombres no numéricos (PIZZA, PASTA) se resuelven por slug/nombre.
  function pageIndexForRef(slug, templateId, name) {
    if (!state.pages.length) return -1;
    const tpl = templateId === null || templateId === undefined || templateId === ""
      ? null : String(templateId);
    return state.pages.findIndex((page) => {
      const sameTpl = tpl === null || String(page.template_id) === tpl;
      if (slug && sameTpl && String(page.slug) === String(slug)) return true;
      return Boolean(name) && sameTpl && normalizedPageName(page.name) === normalizedPageName(name);
    });
  }

  function currentExportPage() {
    if (!state.pages.length) return null;
    if (state.view === "sheet") {
      const proof = sheetProofMetaForSelection();
      const meta = proof && proof.meta;
      if (meta) {
        const byRef = pageIndexForRef(meta.page_slug, meta.template_id, meta.page_name);
        if (byRef >= 0) return state.pages[byRef];
        const num = Number(meta.page_number) || pageNumberFromName(meta.page_name);
        if (num) {
          const byNum = state.pages.findIndex((p) => p.page_num === num);
          if (byNum >= 0) return state.pages[byNum];
        }
      }
      const filter = state.sheetPageFilter || "all";
      if (filter !== "all") {
        const byFilter = state.pages.findIndex((p) =>
          formatSheetPageBtn(p.name) === filter
          || normalizedPageName(p.name) === normalizedPageName(filter));
        if (byFilter >= 0) return state.pages[byFilter];
      }
    }
    if (state.activePage) {
      const byActive = pageIndexForRef(
        state.activePage.slug, state.activePage.template_id, state.activePage.name);
      if (byActive >= 0) return state.pages[byActive];
    }
    return null;
  }

  function currentPreviewPageNum() {
    const page = currentExportPage();
    const idx = page ? state.pages.indexOf(page) : -1;
    return idx >= 0 ? idx + 1 : 1;
  }

  function suggestExportBaseName() {
    const brand = state.activeBrand ? (state.activeBrand.name || state.activeBrand.code) : "Carta";
    return sanitizeFileBase(`${brand}_${prettyMenu(state.activeMenu)}_Pag_${currentPreviewPageNum()}`);
  }

  // Presets de preprensa: mismo estado que el bloque "Preprensa PDF".
  const PREPRESS_PRESETS = {
    none: { bleed: 0, mode: "extend", crop: false, reg: false, info: false },
    offset: { bleed: 3, mode: "extend", crop: true, reg: false, info: false },
    full: { bleed: 3, mode: "extend", crop: true, reg: true, info: true },
  };

  function applyPrepressPreset(name) {
    const p = PREPRESS_PRESETS[name];
    if (!p) return;
    if ($("expBleedMm")) $("expBleedMm").value = String(p.bleed);
    if ($("expBleedMode")) $("expBleedMode").value = p.mode;
    if ($("expCropMarks")) $("expCropMarks").checked = p.crop;
    if ($("expRegMarks")) $("expRegMarks").checked = p.reg;
    if ($("expPageInfo")) $("expPageInfo").checked = p.info;
    drawExportPreviewCanvas();
  }

  // Sin PDF no hay preprensa: atenúa y bloquea el bloque completo.
  function syncPrepressState() {
    const box = $("exportPrepressBox");
    if (!box) return;
    const pdfOn = !!($("expFmtPdf") && $("expFmtPdf").checked);
    box.classList.toggle("is-pdf-off", !pdfOn);
    box.querySelectorAll("input, select").forEach((el) => { el.disabled = !pdfOn; });
    drawExportPreviewCanvas();
  }

  // ---------- Vista previa de salida (SOLO LECTURA) ----------
  // Geometría espejo de standalone_exporter._pdf_page_layout. Nunca edita precios,
  // ligas ni la BD: solo dibuja cómo saldrá la hoja con el preprensa elegido.
  const EXPORT_PREVIEW_CACHE_MAX = 8;
  const exportPreviewState = { pages: [], index: 0, seq: 0, img: null, timer: null, raf: 0, cache: new Map(), focusKey: "" };
  const exportPreviewPagesCache = new Map();

  function exportPreviewPageKey(page) {
    return page ? `${page.template_id}|${page.slug || ""}` : "";
  }

  function focusExportPreviewOnCurrentPage() {
    exportPreviewState.focusKey = exportPreviewPageKey(currentExportPage());
  }

  function exportPreviewFormatLabel() {
    const parts = [];
    if ($("expFmtPdf") && $("expFmtPdf").checked) parts.push("PDF 300 DPI");
    if ($("expFmtTif") && $("expFmtTif").checked) parts.push("TIF editable");
    if ($("expFmtJpg") && $("expFmtJpg").checked) parts.push("JPG sRGB");
    return parts.length ? parts.join(" + ") : "Sin formato seleccionado";
  }

  function exportPreviewPageInfo(page) {
    const dpi = Number(page.source_dpi) || Number(page.dpi) || 300;
    const wPx = Number(page.source_width) || Number(page.width) || 0;
    const hPx = Number(page.source_height) || Number(page.height) || 0;
    return { dpi, wMm: wPx * 25.4 / dpi, hMm: hPx * 25.4 / dpi };
  }

  function exportPreviewIcc() {
    return ($("expIccSelect") && $("expIccSelect").value) || state.activeIcc || null;
  }

  function exportPreviewIccLabel() {
    const sel = $("expIccSelect");
    const opt = sel && sel.selectedOptions && sel.selectedOptions[0];
    return (opt ? opt.textContent : "").trim() || exportPreviewIcc() || "CMYK";
  }

  function exportPreviewCategory() {
    return ($("expCategorySelect") && $("expCategorySelect").value)
      || (state.activeCategory && state.activeCategory.code) || "";
  }

  async function exportPreviewTemplatePages(tplId) {
    if (exportPreviewPagesCache.has(tplId)) return exportPreviewPagesCache.get(tplId);
    const res = await api("get_template_pages", tplId);
    const pages = res && res.ok ? (res.pages || []) : [];
    exportPreviewPagesCache.set(tplId, pages);
    return pages;
  }

  async function exportPreviewScopePages() {
    const scopeEl = document.querySelector('input[name="exportScope"]:checked');
    const scope = scopeEl ? scopeEl.value : "page_range";
    if (!state.pages.length) return [];
    if (scope === "page_range") {
      const from = Math.max(1, Number(($("expPageFrom") && $("expPageFrom").value) || 1));
      const to = Math.max(from, Number(($("expPageTo") && $("expPageTo").value) || from));
      return state.pages.slice(from - 1, to);
    }
    if (scope === "all_menus" && state.activeBrand) {
      const tpls = state.templates.filter((t) => t.brand_id === state.activeBrand.id);
      const loaded = await Promise.all(tpls.map((t) => exportPreviewTemplatePages(t.id)));
      const pages = [];
      tpls.forEach((tpl, i) => {
        (loaded[i] || []).forEach((p) => {
          const num = String(p.name || p.index || "").match(/\d+/);
          pages.push({ ...p, template_id: tpl.id, page_num: num ? Number(num[0]) : pages.length + 1 });
        });
      });
      pages.sort((a, b) => a.page_num - b.page_num);
      return pages.length ? pages : state.pages;
    }
    return state.pages;
  }

  function exportPreviewGeometry() {
    const page = exportPreviewState.pages[exportPreviewState.index] || null;
    const pdfOn = !!($("expFmtPdf") && $("expFmtPdf").checked);
    const rawBleed = parseFloat(($("expBleedMm") && $("expBleedMm").value) || "0");
    const bleedMm = Math.min(15, Math.max(0, Number.isFinite(rawBleed) ? rawBleed : 0));
    const bleedMode = ($("expBleedMode") && $("expBleedMode").value) === "included" ? "included" : "extend";
    const crop = !!(pdfOn && $("expCropMarks") && $("expCropMarks").checked);
    const reg = !!(pdfOn && $("expRegMarks") && $("expRegMarks").checked);
    const info = !!(pdfOn && $("expPageInfo") && $("expPageInfo").checked);
    const hasMarks = crop || reg || info;
    const slugMm = hasMarks ? 10.0 : 0.0;
    const included = pdfOn && bleedMode === "included";
    const dims = page ? exportPreviewPageInfo(page) : { wMm: 0, hMm: 0, dpi: 300 };
    const artW = dims.wMm;
    const artH = dims.hMm;
    // Mismo clamp que _pdf_page_layout: el sangrado incluido no puede comerse el arte.
    const effBleed = !pdfOn ? 0.0 : included
      ? Math.max(0, Math.min(bleedMm, (artW - 10.0) / 2.0, (artH - 10.0) / 2.0))
      : bleedMm;
    const mediaW = artW + 2 * effBleed + 2 * slugMm;
    const mediaH = artH + 2 * effBleed + 2 * slugMm;
    // Cajas en mm relativas a la MediaBox (idénticas a _pdf_page_layout).
    const trim = included
      ? [slugMm + effBleed, slugMm + effBleed, slugMm + artW - effBleed, slugMm + artH - effBleed]
      : [slugMm + effBleed, slugMm + effBleed, slugMm + effBleed + artW, slugMm + effBleed + artH];
    const bleedBox = included
      ? [slugMm, slugMm, slugMm + artW, slugMm + artH]
      : [slugMm, slugMm, slugMm + artW + 2 * effBleed, slugMm + artH + 2 * effBleed];
    const place = included ? [slugMm, slugMm, artW, artH] : [slugMm + effBleed, slugMm + effBleed, artW, artH];
    return { page, pdfOn, bleedMm: effBleed, bleedMode, crop, reg, info, hasMarks, slugMm,
             artW, artH, mediaW, mediaH, trim, bleedBox, place };
  }

  function renderExportPreviewPager() {
    const total = exportPreviewState.pages.length;
    const label = $("exportPreviewPageLabel");
    if (label) {
      const num = total ? Math.min(exportPreviewState.index + 1, total) : 1;
      label.textContent = `Pág. ${num} / ${total || 1}`;
    }
    if ($("exportPreviewPrev")) $("exportPreviewPrev").disabled = !total || exportPreviewState.index <= 0;
    if ($("exportPreviewNext")) $("exportPreviewNext").disabled = !total || exportPreviewState.index >= total - 1;
  }

  function renderExportPreviewSpecs(geo) {
    const el = $("exportPreviewSpecs");
    if (!el) return;
    el.innerHTML = "";
    const add = (text) => {
      const span = document.createElement("span");
      span.className = "export-preview-spec";
      span.textContent = text;
      el.appendChild(span);
    };
    if (!geo.page) { add("Sin página compilada"); return; }
    if (!geo.pdfOn) {
      add("Solo JPG sRGB · Sin marcas ni sangría (activa PDF de imprenta para preprensa)");
      return;
    }
    const trimW = geo.trim[2] - geo.trim[0];
    const trimH = geo.trim[3] - geo.trim[1];
    add(`Corte ${trimW.toFixed(1)}×${trimH.toFixed(1)} mm`);
    add(`Sangría ${geo.bleedMm.toFixed(1)} mm · ${geo.bleedMode === "included" ? "ya incluida en el arte" : "extendida del arte"}`);
    add(`Hoja ${geo.mediaW.toFixed(1)}×${geo.mediaH.toFixed(1)} mm`);
    add(exportPreviewIccLabel());
    const comp = $("expPdfCompression") ? $("expPdfCompression").value : "flate";
    add(comp === "jpeg" ? "PDF ligero (alta calidad)" : "PDF sin pérdida");
  }

  // Guías del modal Exportar. Se dibujan solo si "Guías de corte" está marcado,
  // y el marco de corte + margen de seguridad aparecen SIEMPRE (aunque el
  // formato sea JPG/TIF sin sangría ni marcas) para que el toggle se note.
  function drawExportPreviewGuides(ctx, geo, scale, X, Y) {
    const [tx0, ty0, tx1, ty1] = geo.trim;
    const ax = X(geo.place[0]);
    const ay = Y(geo.place[1]);
    const aw = geo.place[2] * scale;
    const ah = geo.place[3] * scale;
    const strokeBox = (box, color, width, dash) => {
      ctx.save();
      ctx.strokeStyle = color;
      ctx.lineWidth = width;
      ctx.setLineDash(dash || []);
      ctx.strokeRect(X(box[0]) + 0.5, Y(box[1]) + 0.5,
                     Math.max(1, (box[2] - box[0]) * scale - 1),
                     Math.max(1, (box[3] - box[1]) * scale - 1));
      ctx.restore();
    };
    const line = (x1, y1, x2, y2, color, width, dash) => {
      ctx.save();
      ctx.strokeStyle = color;
      ctx.lineWidth = width;
      ctx.setLineDash(dash || []);
      ctx.beginPath();
      ctx.moveTo(X(x1), Y(y1));
      ctx.lineTo(X(x2), Y(y2));
      ctx.stroke();
      ctx.restore();
    };
    // Franja que se recorta cuando la sangría viene incluida en el arte.
    if (geo.pdfOn && geo.bleedMode === "included" && geo.bleedMm > 0) {
      ctx.fillStyle = "rgba(220, 38, 38, 0.14)";
      ctx.fillRect(ax, ay, aw, Math.max(0, Y(ty0) - ay));
      ctx.fillRect(ax, Y(ty1), aw, Math.max(0, ay + ah - Y(ty1)));
      ctx.fillRect(ax, Y(ty0), Math.max(0, X(tx0) - ax), Math.max(0, Y(ty1) - Y(ty0)));
      ctx.fillRect(X(tx1), Y(ty0), Math.max(0, ax + aw - X(tx1)), Math.max(0, Y(ty1) - Y(ty0)));
    }
    if (geo.bleedMm > 0) strokeBox(geo.bleedBox, "#0284c7", 1, [4, 3]);
    // Corte: trazo claro ancho + verde punteado encima (contraste doble).
    strokeBox(geo.trim, "rgba(255, 255, 255, 0.95)", 3);
    strokeBox(geo.trim, "#0f766e", 1.4, [5, 3]);
    // Esquinas de referencia y margen interior de seguridad de 5 mm.
    const tick = Math.max(2, Math.min(6, (tx1 - tx0) / 5, (ty1 - ty0) / 5));
    [[tx0, ty0, 1, 1], [tx1, ty0, -1, 1], [tx0, ty1, 1, -1], [tx1, ty1, -1, -1]]
      .forEach(([cx, cy, hx, hy]) => {
        line(cx, cy, cx + hx * tick, cy, "#0f766e", 1.4);
        line(cx, cy, cx, cy + hy * tick, "#0f766e", 1.4);
      });
    const safe = Math.min(5, (tx1 - tx0) / 4, (ty1 - ty0) / 4);
    if (safe > 0.5) {
      strokeBox([tx0 + safe, ty0 + safe, tx1 - safe, ty1 - safe], "rgba(15, 118, 110, 0.6)", 1, [2, 4]);
    }
    // Marcas reales de preprensa, solo si el usuario las pidió.
    if (geo.crop) {
      const off = Math.max(geo.bleedMm + 2.0, 3.0);
      const ln = 6.0;
      [tx0, tx1].forEach((cx) => {
        const hd = cx === tx0 ? -1 : 1;
        [ty0, ty1].forEach((cy) => {
          const vd = cy === ty0 ? -1 : 1;
          line(cx + hd * off, cy, cx + hd * (off + ln), cy, "#111827", 1);
          line(cx, cy + vd * off, cx, cy + vd * (off + ln), "#111827", 1);
        });
      });
    }
    // 4 dianas de registro (cruz + círculo) en los márgenes.
    if (geo.reg) {
      const [bx0, by0, bx1, by1] = geo.bleedBox;
      const armMm = 5 * 25.4 / 72;
      const rMm = 3 * 25.4 / 72;
      const centers = [
        [geo.mediaW / 2, (by1 + geo.mediaH) / 2],
        [geo.mediaW / 2, by0 / 2],
        [bx0 / 2, geo.mediaH / 2],
        [(bx1 + geo.mediaW) / 2, geo.mediaH / 2],
      ];
      ctx.save();
      ctx.strokeStyle = "#111827";
      ctx.lineWidth = 1;
      ctx.setLineDash([]);
      centers.forEach(([cx, cy]) => {
        ctx.beginPath();
        ctx.moveTo(X(cx - armMm), Y(cy));
        ctx.lineTo(X(cx + armMm), Y(cy));
        ctx.moveTo(X(cx), Y(cy - armMm));
        ctx.lineTo(X(cx), Y(cy + armMm));
        ctx.stroke();
        ctx.beginPath();
        ctx.arc(X(cx), Y(cy), Math.max(1.5, rMm * scale), 0, Math.PI * 2);
        ctx.stroke();
      });
      ctx.restore();
    }
  }

  function drawExportPreviewCanvas() {
    const canvas = $("exportPreviewCanvas");
    if (!canvas) return;
    const formatEl = $("exportPreviewFormat");
    if (formatEl) formatEl.textContent = exportPreviewFormatLabel();
    const stage = canvas.parentElement;
    const geo = exportPreviewGeometry();
    const empty = $("exportPreviewEmpty");
    const dpr = window.devicePixelRatio || 1;
    const pad = 28;
    const availW = Math.max(160, ((stage && stage.clientWidth) || 480) - pad);
    const availH = Math.max(160, ((stage && stage.clientHeight) || 360) - pad);
    const cssW = Math.round(availW);
    const cssH = Math.round(availH);
    canvas.style.width = `${cssW}px`;
    canvas.style.height = `${cssH}px`;
    canvas.width = Math.round(cssW * dpr);
    canvas.height = Math.round(cssH * dpr);
    const ctx = canvas.getContext("2d");
    if (!ctx) return;
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, cssW, cssH);
    ctx.fillStyle = "#d8d5ce";  // tapete neutro de preprensa
    ctx.fillRect(0, 0, cssW, cssH);
    renderExportPreviewPager();
    renderExportPreviewSpecs(geo);
    if (!geo.page || !(geo.mediaW > 1) || !(geo.mediaH > 1)) {
      if (empty) {
        empty.textContent = "Selecciona una carta con páginas compiladas para ver la vista previa.";
        empty.hidden = false;
      }
      return;
    }
    const showGuides = !$("exportPreviewShowGuides") || $("exportPreviewShowGuides").checked;
    const s = Math.max(0.05, Math.min(availW / geo.mediaW, availH / geo.mediaH) * 0.94);
    const x0 = (cssW - geo.mediaW * s) / 2;
    const y0 = (cssH - geo.mediaH * s) / 2;
    const X = (mm) => x0 + mm * s;
    const Y = (mm) => y0 + mm * s;
    const WM = (mm) => Math.max(1, mm * s);

    // Hoja blanca (MediaBox) con sombra sutil.
    ctx.save();
    ctx.shadowColor = "rgba(23, 33, 29, 0.22)";
    ctx.shadowBlur = 14;
    ctx.shadowOffsetY = 4;
    ctx.fillStyle = "#ffffff";
    ctx.fillRect(X(0), Y(0), WM(geo.mediaW), WM(geo.mediaH));
    ctx.restore();

    // Arte (TrimBox interior) + sangría.
    const ax = X(geo.place[0]);
    const ay = Y(geo.place[1]);
    const aw = geo.place[2] * s;
    const ah = geo.place[3] * s;
    const bleedPx = geo.bleedMm > 0 ? geo.bleedMm * s : 0;
    const img = exportPreviewState.img;
    if (img) {
      ctx.imageSmoothingEnabled = true;
      ctx.imageSmoothingQuality = "high";
      ctx.drawImage(img, ax, ay, aw, ah);
      if (geo.pdfOn && geo.bleedMode === "extend" && bleedPx > 0) {
        // np.pad(mode="edge"): repite el borde de 1 px hacia afuera.
        const iw = img.naturalWidth || img.width;
        const ih = img.naturalHeight || img.height;
        const iw1 = Math.max(1, iw - 1);
        const ih1 = Math.max(1, ih - 1);
        ctx.drawImage(img, 0, 0, iw, 1, ax, ay - bleedPx, aw, bleedPx);
        ctx.drawImage(img, 0, ih1, iw, 1, ax, ay + ah, aw, bleedPx);
        ctx.drawImage(img, 0, 0, 1, ih, ax - bleedPx, ay, bleedPx, ah);
        ctx.drawImage(img, iw1, 0, 1, ih, ax + aw, ay, bleedPx, ah);
        ctx.drawImage(img, 0, 0, 1, 1, ax - bleedPx, ay - bleedPx, bleedPx, bleedPx);
        ctx.drawImage(img, iw1, 0, 1, 1, ax + aw, ay - bleedPx, bleedPx, bleedPx);
        ctx.drawImage(img, 0, ih1, 1, 1, ax - bleedPx, ay + ah, bleedPx, bleedPx);
        ctx.drawImage(img, iw1, ih1, 1, 1, ax + aw, ay + ah, bleedPx, bleedPx);
      }
    } else {
      ctx.fillStyle = "#f4f2ee";
      ctx.fillRect(ax, ay, aw, ah);
    }

    // Veil de recorte, sangría, marco de corte, seguridad y marcas: todo vive
    // bajo el toggle "Guías de corte". Apagado deja la hoja limpia; encendido
    // dibuja el marco SIEMPRE, aunque no haya sangría ni preprensa (JPG/TIF).
    const [tx0, ty0, tx1, ty1] = geo.trim;
    if (showGuides) {
      drawExportPreviewGuides(ctx, geo, s, X, Y);
    }

    // Info de página en la slug inferior.
    if (geo.info) {
      const base = ($("expBaseName") && $("expBaseName").value) || "AutoCarta";
      const total = exportPreviewState.pages.length || 1;
      const text = `${base} | Pág. ${exportPreviewState.index + 1}/${total} | `
        + `${exportPreviewIccLabel()} | ${(tx1 - tx0).toFixed(1)}×${(ty1 - ty0).toFixed(1)} mm`;
      const fs = Math.max(6.5, Math.min(11, 6 * 25.4 / 72 * s));
      ctx.fillStyle = "#111827";
      ctx.font = `600 ${fs.toFixed(1)}px system-ui, -apple-system, "Segoe UI", sans-serif`;
      ctx.textBaseline = "alphabetic";
      ctx.fillText(text, X(tx0 + 10 * 25.4 / 72), Y(geo.mediaH) - Math.max(3, 4 * 25.4 / 72 * s),
                   Math.max(40, WM(geo.mediaW) - 8));
    }
    if (empty) empty.hidden = true;
  }

  async function exportPreviewLoadImage() {
    const st = exportPreviewState;
    const page = st.pages[st.index];
    const loading = $("exportPreviewLoading");
    const empty = $("exportPreviewEmpty");
    if (!page || !(exportPreviewPageInfo(page).wMm > 0)) {
      st.img = null;
      st.seq += 1;
      if (loading) loading.hidden = true;
      drawExportPreviewCanvas();
      return;
    }
    const key = [page.template_id, exportPreviewCategory(), page.slug, exportPreviewIcc() || ""].join("|");
    const cached = st.cache.get(key);
    if (cached) {
      st.cache.delete(key);
      st.cache.set(key, cached);
      st.img = cached;
      if (loading) loading.hidden = true;
      drawExportPreviewCanvas();
      return;
    }
    const seq = ++st.seq;
    st.img = null;
    drawExportPreviewCanvas();
    if (loading) loading.hidden = false;
    const res = await api("render_preview", page.template_id, exportPreviewCategory(),
                          page.slug, false, exportPreviewIcc(), false);
    if (seq !== st.seq) return;  // respuesta vieja: se ignora
    if (loading) loading.hidden = true;
    const url = res && res.ok ? (res.image_data_uri || res.data_uri) : "";
    if (!url) {
      drawExportPreviewCanvas();
      if (empty) {
        empty.textContent = res && res.error
          ? `No se pudo previsualizar: ${res.error}`
          : "No se pudo cargar la vista previa.";
        empty.hidden = false;
      }
      return;
    }
    const img = new Image();
    img.src = url;
    if (typeof img.decode === "function") await img.decode().catch(() => {});
    if (seq !== st.seq) return;
    st.img = img;
    st.cache.set(key, img);
    while (st.cache.size > EXPORT_PREVIEW_CACHE_MAX) {
      st.cache.delete(st.cache.keys().next().value);
    }
    drawExportPreviewCanvas();
  }

  async function refreshExportPreview() {
    const st = exportPreviewState;
    const seq = nextPanelSeq("exportPreview");
    drawExportPreviewCanvas();
    const pages = await exportPreviewScopePages();
    if (!isPanelSeqCurrent("exportPreview", seq)) return;
    st.pages = pages || [];
    // Al abrir Exportar, la vista previa arranca en la página que el usuario veía.
    const focusKey = st.focusKey;
    st.focusKey = "";
    if (focusKey) {
      const idx = st.pages.findIndex((p) => exportPreviewPageKey(p) === focusKey);
      if (idx >= 0) st.index = idx;
    }
    if (st.index >= st.pages.length) st.index = Math.max(0, st.pages.length - 1);
    renderExportPreviewPager();
    await exportPreviewLoadImage();
  }

  function queueExportPreviewRefresh(delay = 80) {
    clearTimeout(exportPreviewState.timer);
    exportPreviewState.timer = setTimeout(() => { refreshExportPreview(); }, delay);
  }

  function bindExportPreviewUI() {
    const st = exportPreviewState;
    const prev = $("exportPreviewPrev");
    const next = $("exportPreviewNext");
    if (prev) prev.addEventListener("click", () => {
      if (st.index > 0) { st.index -= 1; refreshExportPreview(); }
    });
    if (next) next.addEventListener("click", () => {
      if (st.index < st.pages.length - 1) { st.index += 1; refreshExportPreview(); }
    });

    // Preprensa y formato: redibujo instantáneo en canvas (sin backend).
    ["expPrepressPreset", "expBleedMm", "expBleedMode", "expCropMarks", "expRegMarks",
     "expPageInfo", "expPdfCompression", "expFmtPdf", "expFmtJpg", "expPerPagePdf",
     "exportPreviewShowGuides", "expBaseName"].forEach((id) => {
      const el = $(id);
      if (!el) return;
      el.addEventListener("change", drawExportPreviewCanvas);
      if (id === "expBleedMm" || id === "expBaseName") el.addEventListener("input", drawExportPreviewCanvas);
    });

    // Scope / categoría / ICC / rango: nueva vista previa del backend (con ICC real).
    ["expCategorySelect", "expIccSelect"].forEach((id) => {
      const el = $(id);
      if (el) el.addEventListener("change", () => queueExportPreviewRefresh(0));
    });
    ["expPageFrom", "expPageTo"].forEach((id) => {
      const el = $(id);
      if (!el) return;
      el.addEventListener("change", () => queueExportPreviewRefresh());
      el.addEventListener("input", () => queueExportPreviewRefresh());
    });
    document.querySelectorAll('input[name="exportScope"]').forEach((r) => {
      r.addEventListener("change", () => queueExportPreviewRefresh(0));
    });

    window.addEventListener("resize", () => {
      if (st.raf) return;
      if (typeof requestAnimationFrame === "function") {
        st.raf = requestAnimationFrame(() => { st.raf = 0; drawExportPreviewCanvas(); });
      } else {
        st.raf = setTimeout(() => { st.raf = 0; drawExportPreviewCanvas(); }, 60);
      }
    });
  }

  function resetExportOptions() {
    const pdf = $("expFmtPdf");
    if ($("expFmtJpg")) $("expFmtJpg").checked = true;
    if (pdf) pdf.checked = !(state.lastPreflightMissingFonts || []).length;
    if ($("expFmtTif")) $("expFmtTif").checked = false;
    if ($("expIncludeChangesXlsx")) $("expIncludeChangesXlsx").checked = false;
    if ($("chkAllowFontFallbackJpg")) $("chkAllowFontFallbackJpg").checked = false;
    if ($("expConfirmMissingFonts")) $("expConfirmMissingFonts").checked = false;
    if ($("exportAdvanced")) $("exportAdvanced").open = false;
    if ($("expOrganizeByMenu")) $("expOrganizeByMenu").checked = false;
    if ($("expOddEvenMode")) $("expOddEvenMode").value = "default";
    if ($("expPrepressPreset")) $("expPrepressPreset").value = "none";
    if ($("expBleedMm")) $("expBleedMm").value = "0";
    if ($("expBleedMode")) $("expBleedMode").value = "extend";
    if ($("expCropMarks")) $("expCropMarks").checked = false;
    if ($("expRegMarks")) $("expRegMarks").checked = false;
    if ($("expPageInfo")) $("expPageInfo").checked = false;
    if ($("expPerPagePdf")) $("expPerPagePdf").checked = false;
    if ($("expPdfCompression")) $("expPdfCompression").value = "flate";
    syncPrepressState();
    if ($("expConfirmSpelling")) $("expConfirmSpelling").checked = false;
    if ($("exportProgressBox")) $("exportProgressBox").hidden = true;
    const resultBox = $("exportResultBox");
    if (resultBox) {
      resultBox.hidden = true;
      resultBox.innerHTML = "";
    }
    if ($("exportProgressFill")) $("exportProgressFill").style.width = "0%";
    const pageNum = currentPreviewPageNum();
    const total = Math.max(1, state.pages.length || 1);
    const range = document.querySelector('input[name="exportScope"][value="page_range"]');
    if (range) range.checked = true;
    if ($("pageRangeRow")) $("pageRangeRow").hidden = false;
    if ($("expPageFrom")) {
      $("expPageFrom").value = String(pageNum);
      $("expPageFrom").max = String(total);
    }
    if ($("expPageTo")) {
      $("expPageTo").value = String(pageNum);
      $("expPageTo").max = String(total);
    }
    if ($("expPageRangeLabel")) {
      const page = currentExportPage();
      const pageTag = page && page.name ? String(page.name) : `Pág. ${pageNum}`;
      $("expPageRangeLabel").textContent = `Solo la página actual (${pageTag}) o un rango`;
    }
    if ($("expPageRangeHint")) {
      $("expPageRangeHint").textContent = `Total: ${state.pages.length || 1} ${(state.pages.length || 1) === 1 ? "página" : "páginas"}`;
    }
    if ($("expBaseName")) $("expBaseName").value = suggestExportBaseName();
    syncExportGate();
  }

  function resolveExportTargets() {
    const scopeEl = document.querySelector('input[name="exportScope"]:checked');
    const scope = scopeEl ? scopeEl.value : "current_menu";
    const catCode = $("expCategorySelect").value || (state.activeCategory && state.activeCategory.code);
    const icc = $("expIccSelect").value || state.activeIcc;
    const brandTpls = state.activeBrand
      ? state.templates.filter((t) => t.brand_id === state.activeBrand.id)
      : [];
    let templateIds = [];
    let pageSlugs = null;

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
    } else if (state.activeTemplate) {
      templateIds = [state.activeTemplate.id];
      if (state.activePage) pageSlugs = [state.activePage.slug];
    }
    return { scope, catCode, icc, templateIds, pageSlugs };
  }

  function syncExportFontFallbackBox() {
    const box = $("exportFontFallbackBox");
    const msg = $("exportFontFallbackMsg");
    const switchBtn = $("btnSwitchJpgOnly");
    const allowLabel = $("lblAllowFontFallbackJpg");
    const allowChk = $("chkAllowFontFallbackJpg");
    const confirmLabel = $("lblConfirmMissingFonts");
    const confirmChk = $("expConfirmMissingFonts");
    if (!box) return;
    const missing = Array.isArray(state.lastPreflightMissingFonts)
      ? state.lastPreflightMissingFonts.filter(Boolean)
      : [];
    if (!missing.length) {
      box.hidden = true;
      if (allowChk) allowChk.checked = false;
      if (confirmChk) confirmChk.checked = false;
      syncExportGate();
      return;
    }
    const pdf = !!($("expFmtPdf") && $("expFmtPdf").checked);
    const tif = !!($("expFmtTif") && $("expFmtTif").checked);
    const onlyJpg = !pdf && !tif;
    if (msg) {
      msg.textContent = onlyJpg
        ? `Falta instalar ${missing.join(", ")}. Puedes generar el JPG de revisión usando una fuente similar:`
        : `Falta instalar ${missing.join(", ")} para exportar PDF/TIF de imprenta. Windows usaría una fuente parecida y puede correr el texto o cortar dígitos.`;
    }
    if (switchBtn) switchBtn.hidden = onlyJpg;
    if (allowLabel) allowLabel.hidden = !onlyJpg;
    if (allowChk && !onlyJpg) allowChk.checked = false;
    if (confirmLabel) confirmLabel.hidden = onlyJpg;
    if (confirmChk && onlyJpg) confirmChk.checked = false;
    box.hidden = false;
    syncExportGate();
  }

  // ---------- Reemplazo de fuentes (estilo Photoshop) ----------
  function fontUsedList() {
    const ov = state.fontsOverview;
    return ov && Array.isArray(ov.used_fonts) ? ov.used_fonts : [];
  }

  function fontInstalledList() {
    const ov = state.fontsOverview;
    return ov && Array.isArray(ov.installed_families) ? ov.installed_families : [];
  }

  function fontInstalledByFamily() {
    const map = {};
    fontInstalledList().forEach((fam) => {
      if (fam && fam.family) map[fam.family] = fam;
    });
    return map;
  }

  function fontMissingCount() {
    const overrides = (state.fontsOverview && state.fontsOverview.overrides) || {};
    return fontUsedList().filter((f) => {
      if (f.installed || f.effective_installed || f.override) return false;
      const raw = String(f.source_font || "");
      const clean = raw.replace(/^[A-Z]{6}\+/, "");
      return !overrides[raw] && !overrides[clean];
    }).length;
  }

  function fontOverrideCount() {
    const ov = state.fontsOverview;
    return ov && ov.overrides ? Object.keys(ov.overrides).length : 0;
  }

  function updateFontReplaceIndicator() {
    const dot = $("fontReplaceDot");
    const btn = $("btnOpenFontReplace");
    if (!dot) return;
    const missing = fontMissingCount();
    const replaced = fontOverrideCount();
    dot.hidden = missing === 0 && replaced === 0;
    dot.classList.toggle("is-warn", missing > 0);
    dot.title = missing > 0
      ? `${missing} ${missing === 1 ? "fuente faltante" : "fuentes faltantes"} en este equipo`
      : (replaced > 0 ? `${replaced} ${replaced === 1 ? "reemplazo de fuente activo" : "reemplazos de fuente activos"}` : "");
    if (btn) {
      btn.title = missing > 0
        ? (missing === 1 ? "Falta 1 fuente. Cambia fuentes de la carta por otras instaladas en tu PC" : `Faltan ${missing} fuentes. Cambia fuentes de la carta por otras instaladas en tu PC`)
        : "Cambiar fuentes de la carta por otras instaladas en tu PC";
    }
  }

  async function refreshFontOverview() {
    if (!state.activeTemplate) {
      state.fontsOverview = null;
      updateFontReplaceIndicator();
      return null;
    }
    const seq = nextPanelSeq("fonts");
    const brandTemplates = (state.templates || []).filter(
      (t) => state.activeBrand && Number(t.brand_id) === Number(state.activeBrand.id)
    );
    const brandTids = new Set(brandTemplates.map((t) => Number(t.id)));
    const askAll = brandTids.size > 1;
    const res = await api("get_project_fonts_and_installed", askAll ? null : state.activeTemplate.id);
    if (!isPanelSeqCurrent("fonts", seq)) return null;
    if (res && res.ok && askAll && Array.isArray(res.used_fonts)) {
      res.used_fonts = res.used_fonts.filter((f) =>
        Array.isArray(f.template_ids) && f.template_ids.some((tid) => brandTids.has(Number(tid)))
      );
    }
    state.fontsOverview = res && res.ok ? res : null;
    updateFontReplaceIndicator();
    const warnEl = $("previewFontWarn");
    if (warnEl && !warnEl.hidden && fontMissingCount() > 0) appendFontWarnReplaceBtn(warnEl, []);
    return state.fontsOverview;
  }

  function appendFontWarnReplaceBtn(el, warns) {
    if (!el) return;
    const text = Array.isArray(warns) ? warns.join(" ") : "";
    const fontish = /fuent|font|tipograf/i.test(text);
    if (!fontish && fontMissingCount() === 0) return;
    if (el.querySelector("#btnPreviewFontReplace")) return;
    const b = document.createElement("button");
    b.type = "button";
    b.id = "btnPreviewFontReplace";
    b.className = "font-warn-btn";
    b.textContent = "Reemplazar fuentes...";
    b.addEventListener("click", (ev) => {
      ev.stopPropagation();
      openFontReplaceModal();
    });
    el.appendChild(b);
    el.classList.add("has-action");
  }

  function fontUsedForFamily(familyBase) {
    return fontUsedList().filter((f) => String(f.family_base || f.source_font) === String(familyBase));
  }

  function fontTargetFamilyOptions(select, selected) {
    if (!select) return;
    select.innerHTML = "";
    const placeholder = document.createElement("option");
    placeholder.value = "";
    placeholder.textContent = "Elegir familia instalada";
    select.appendChild(placeholder);
    fontInstalledList().forEach((fam) => {
      const styles = fam && fam.styles ? Object.keys(fam.styles).length : 0;
      const opt = document.createElement("option");
      opt.value = fam.family;
      opt.textContent = `${fam.family} — ${styles} estilo${styles === 1 ? "" : "s"}`;
      select.appendChild(opt);
    });
    if (selected && fontInstalledList().some((f) => f.family === selected)) select.value = selected;
  }

  function fontSourceFamilyOptions(select, selected) {
    if (!select) return;
    select.innerHTML = "";
    const seen = [];
    fontUsedList().forEach((f) => {
      const fam = f.family_base || f.source_font;
      if (!seen.includes(fam)) seen.push(fam);
    });
    seen.forEach((fam) => {
      const count = fontUsedForFamily(fam).length;
      const opt = document.createElement("option");
      opt.value = fam;
      opt.textContent = `${fam} — ${count} estilo${count === 1 ? "" : "s"} en la carta`;
      select.appendChild(opt);
    });
    if (selected && seen.includes(selected)) select.value = selected;
  }

  function renderFontFamilyPreview() {
    const box = $("fontFamilyPreview");
    const applyBtn = $("btnApplyFamilyMapping");
    if (!box) return;
    const res = state.fontFamilyPreview;
    if (!res) {
      box.hidden = true;
      box.innerHTML = "";
      if (applyBtn) applyBtn.disabled = true;
      return;
    }
    box.innerHTML = "";
    const mappings = Array.isArray(res.mappings) ? res.mappings : [];
    const missing = Array.isArray(res.missing_styles) ? res.missing_styles : [];
    mappings.forEach((m) => {
      const row = document.createElement("div");
      row.className = "font-map-row" + (m.matched ? "" : " is-warn");
      const flow = document.createElement("span");
      flow.className = "font-map-flow";
      flow.textContent = `${m.source_font} → ${m.matched ? (m.target_postscript || m.target_style) : "sin equivalente"}`;
      const small = document.createElement("small");
      small.textContent = `  ${m.source_style || ""}${m.target_style ? ` → ${m.target_style}` : ""}`;
      flow.appendChild(small);
      const status = document.createElement("span");
      status.className = "font-map-status";
      if (m.matched) {
        status.textContent = "Estilo coincide";
      } else {
        status.textContent = m.warning || `La familia ${res.target_family} no tiene ese estilo`;
      }
      row.append(flow, status);
      box.appendChild(row);
    });
    if (missing.length) {
      const note = document.createElement("p");
      note.className = "font-family-note is-warn";
      note.textContent = `La familia ${res.target_family} no tiene: ${missing.join(", ")}. Elige otro estilo o activa "Romper regla de estilo".`;
      box.appendChild(note);
    }
    const available = Array.isArray(res.available_styles) ? res.available_styles : [];
    if (!mappings.length) {
      const empty = document.createElement("p");
      empty.className = "font-family-empty";
      empty.textContent = available.length
        ? `La familia destino tiene ${available.length} ${available.length === 1 ? "estilo" : "estilos"}, pero ninguno coincide con la familia origen.`
        : "Elige una familia de origen y una familia instalada destino.";
      box.appendChild(empty);
    }
    box.hidden = false;
    if (applyBtn) applyBtn.disabled = !mappings.some((m) => m.matched);
  }

  async function previewFontFamilyMapping() {
    const srcSel = $("fontSourceFamily");
    const tgtSel = $("fontTargetFamily");
    if (!srcSel || !tgtSel) return;
    const sourceFamily = srcSel.value;
    const targetFamily = tgtSel.value;
    if (!sourceFamily || !targetFamily) {
      state.fontFamilyPreview = null;
      renderFontFamilyPreview();
      return;
    }
    const sourceFonts = fontUsedForFamily(sourceFamily).map((f) => f.source_font);
    if (!sourceFonts.length) {
      state.fontFamilyPreview = null;
      renderFontFamilyPreview();
      return;
    }
    const seq = nextPanelSeq("fontMap");
    const res = await api("preview_font_family_mapping", sourceFonts, targetFamily);
    if (!isPanelSeqCurrent("fontMap", seq)) return;
    state.fontFamilyPreview = res && res.ok ? res : null;
    if (!res || !res.ok) toast((res && res.error) || "No se pudo previsualizar el reemplazo", true, "fonts_preview");
    renderFontFamilyPreview();
  }

  function applyFontFamilyMappingToPending() {
    const res = state.fontFamilyPreview;
    if (!res || !Array.isArray(res.mappings)) return;
    state.pendingFontOverrides = collectPendingFontOverrides();
    let applied = 0;
    res.mappings.forEach((m) => {
      if (!m.matched || !m.source_font) return;
      const targetPostscript = m.target_postscript;
      if (!targetPostscript) return;
      const targetStyle = m.target_style || m.source_style || "";
      const ruleBroken = String(m.source_style || "").toLowerCase() !== String(targetStyle).toLowerCase();
      state.pendingFontOverrides[m.source_font] = {
        target_postscript: targetPostscript,
        target_family: res.target_family,
        target_style: targetStyle,
        rule_broken: ruleBroken,
      };
      applied += 1;
    });
    renderFontReplaceTable();
    if (applied) toast(`Preparado el reemplazo de ${applied} ${applied === 1 ? "fuente" : "fuentes"}. Revisa la tabla y aplica los cambios.`, false, "fonts_prepare");
  }

  function fontStyleLabel(styleKey, entry) {
    const raw = (entry && (entry.subfamily || entry.postscript)) || styleKey;
    return String(raw);
  }

  function fillFontStyleSelect(select, family, font, preferredStyle, ruleBroken, noteEl) {
    if (!select) return;
    select.innerHTML = "";
    const fam = fontInstalledByFamily()[family];
    const styles = fam && fam.styles ? fam.styles : null;
    if (!styles || !Object.keys(styles).length) {
      select.disabled = true;
      if (noteEl) noteEl.textContent = "";
      return;
    }
    select.disabled = false;
    const keys = Object.keys(styles).sort((a, b) => {
      const wa = Number((styles[a] && styles[a].weight) || 0);
      const wb = Number((styles[b] && styles[b].weight) || 0);
      return wa === wb ? a.localeCompare(b) : wa - wb;
    });
    const sourceStyle = String(font.style_key || "regular");
    const sourceWeight = Number(font.weight) || 400;
    keys.forEach((k) => {
      const opt = document.createElement("option");
      opt.value = k;
      const entry = styles[k] || {};
      const weight = entry.weight ? ` · ${entry.weight}` : "";
      opt.textContent = `${fontStyleLabel(k, entry)}${weight}`;
      select.appendChild(opt);
    });
    const sameKey = keys.find((k) => k.toLowerCase() === sourceStyle.toLowerCase()) || "";
    // Nunca deja el estilo vacío: mismo estilo, el más cercano en peso, o el primero.
    let chosen = "";
    if (preferredStyle && keys.some((k) => k.toLowerCase() === String(preferredStyle).toLowerCase())) {
      chosen = keys.find((k) => k.toLowerCase() === String(preferredStyle).toLowerCase());
    } else if (sameKey) {
      chosen = sameKey;
    } else {
      let bestScore = Infinity;
      keys.forEach((k) => {
        const entry = styles[k] || {};
        const label = `${k} ${entry.subfamily || ""} ${entry.postscript || ""}`.toLowerCase();
        const italicPenalty = font.italic && !/italic|oblique/.test(label) ? 60 : 0;
        const regularPenalty = /regular|normal|book/.test(label) ? 0 : 10;
        const score = Math.abs((Number(entry.weight) || 400) - sourceWeight) + italicPenalty + regularPenalty;
        if (score < bestScore) {
          bestScore = score;
          chosen = k;
        }
      });
      chosen = chosen || keys[0];
    }
    select.value = chosen;
    if (noteEl) {
      const changed = chosen && chosen.toLowerCase() !== sourceStyle.toLowerCase();
      noteEl.textContent = changed
        ? `La familia ${family} no tiene «${sourceStyle}»: se usará «${fontStyleLabel(chosen, styles[chosen] || {})}».${ruleBroken ? "" : " Revísalo si el peso no te cuadra."}`
        : "";
    }
  }

  function refreshFontRowStatus(tr) {
    if (!tr) return;
    const badge = tr.querySelector(".font-status-badge");
    if (!badge) return;
    const font = fontUsedList().find((f) => f.source_font === tr.dataset.sourceFont);
    if (!font) return;
    const family = (tr.querySelector(".font-row-family") || {}).value || "";
    const style = (tr.querySelector(".font-row-style") || {}).value || "";
    const originalFamily = font.matched_name || font.family_base || "";
    const unchanged = Boolean(font.installed) && family && family === originalFamily
      && String(style).toLowerCase() === String(font.style_key || "").toLowerCase();
    const replaced = !!family && !unchanged;
    badge.className = "font-status-badge "
      + (replaced ? "is-replaced" : (font.installed ? "is-installed" : "is-missing"));
    badge.textContent = replaced ? "Reemplazada" : (font.installed ? "Instalada" : "Faltante");
  }

  function buildFontReplaceRow(font, pending) {
    const tr = document.createElement("tr");
    tr.dataset.sourceFont = font.source_font;
    const override = pending[font.source_font];

    const tdSrc = document.createElement("td");
    tdSrc.className = "font-source-cell";
    const strong = document.createElement("strong");
    strong.textContent = font.source_font;
    const small = document.createElement("small");
    const styleText = font.style_key || "regular";
    small.textContent = `${styleText}${font.italic ? " · cursiva" : ""}${font.weight ? ` · ${font.weight}` : ""}`;
    tdSrc.append(strong, small);

    const tdStatus = document.createElement("td");
    const badge = document.createElement("span");
    badge.className = "font-status-badge";
    tdStatus.appendChild(badge);

    const tdFamily = document.createElement("td");
    const famSelect = document.createElement("select");
    famSelect.className = "font-row-family";
    const noReplace = document.createElement("option");
    noReplace.value = "";
    noReplace.textContent = "Sin reemplazo";
    famSelect.appendChild(noReplace);
    fontInstalledList().forEach((fam) => {
      const styles = fam && fam.styles ? Object.keys(fam.styles).length : 0;
      const opt = document.createElement("option");
      opt.value = fam.family;
      opt.textContent = `${fam.family} (${styles})`;
      famSelect.appendChild(opt);
    });
    const defaultFamily = override && override.target_family
      ? override.target_family
      : (font.installed && font.matched_name && fontInstalledByFamily()[font.matched_name] ? font.matched_name : "");
    famSelect.value = defaultFamily;
    tdFamily.appendChild(famSelect);

    const tdStyle = document.createElement("td");
    const styleSelect = document.createElement("select");
    styleSelect.className = "font-row-style";
    const note = document.createElement("div");
    note.className = "font-row-note";
    tdStyle.append(styleSelect, note);

    famSelect.addEventListener("change", () => {
      const preferred = override && override.target_family === famSelect.value ? override.target_style : null;
      fillFontStyleSelect(styleSelect, famSelect.value, font, preferred, $("fontBreakRule") && $("fontBreakRule").checked, note);
      refreshFontRowStatus(tr);
    });
    styleSelect.addEventListener("change", () => refreshFontRowStatus(tr));

    tr.append(tdSrc, tdStatus, tdFamily, tdStyle);
    const ruleBroken = !!($("fontBreakRule") && $("fontBreakRule").checked);
    fillFontStyleSelect(styleSelect, defaultFamily, font,
      override && override.target_family === defaultFamily ? override.target_style : null,
      ruleBroken, note);
    refreshFontRowStatus(tr);
    return tr;
  }

  function renderFontReplaceTable() {
    const tbody = $("fontReplaceTableBody");
    if (!tbody) return;
    tbody.innerHTML = "";
    const used = fontUsedList();
    const pending = state.pendingFontOverrides || {};
    if (!used.length) {
      const tr = document.createElement("tr");
      const td = document.createElement("td");
      td.colSpan = 4;
      td.className = "font-family-empty";
      td.textContent = "No se detectaron fuentes en esta carta.";
      tr.appendChild(td);
      tbody.appendChild(tr);
      return;
    }
    const rankFont = (f) => {
      const hasOv = Boolean(f.override || pending[f.source_font]);
      if (!f.installed && !f.effective_installed && !hasOv) return 0; // faltantes primero
      if (hasOv) return 1; // ya reemplazadas después
      return 2; // instaladas al final
    };
    const sortedUsed = used.slice().sort((a, b) =>
      rankFont(a) - rankFont(b) || String(a.source_font || "").localeCompare(String(b.source_font || ""))
    );
    sortedUsed.forEach((font) => tbody.appendChild(buildFontReplaceRow(font, pending)));
  }

  function collectPendingFontOverrides() {
    const pending = {};
    const installed = fontInstalledByFamily();
    // Base = overrides YA guardados (no los preparados sin aplicar).
    const existing = { ...((state.fontsOverview && state.fontsOverview.overrides) || {}) };
    document.querySelectorAll("#fontReplaceTableBody tr[data-source-font]").forEach((tr) => {
      const font = fontUsedList().find((f) => f.source_font === tr.dataset.sourceFont);
      if (!font) return;
      const famSelect = tr.querySelector(".font-row-family");
      const styleSelect = tr.querySelector(".font-row-style");
      const family = famSelect ? famSelect.value : "";
      const styleKey = styleSelect ? styleSelect.value : "";
      const hadOverride = Boolean(existing[font.source_font]);
      if (!family || !styleKey) {
        // "Sin reemplazo": borra el override que ya existía para esta fuente.
        if (hadOverride) pending[font.source_font] = null;
        return;
      }
      const fam = installed[family];
      const entry = fam && fam.styles ? fam.styles[styleKey] : null;
      if (!entry) return;
      const originalFamily = font.matched_name || font.family_base || "";
      const sameStyle = String(styleKey).toLowerCase() === String(font.style_key || "").toLowerCase();
      // Solo es "sin cambio" cuando la fuente original YA esta instalada en esta PC;
      // si falta (ej. Futura-75Bold -> Futura / Bold), reemplazarla por la instalada SI es un cambio real.
      if (font.installed && family === originalFamily && sameStyle) {
        // Volver a la fuente original también quita el reemplazo guardado.
        if (hadOverride) pending[font.source_font] = null;
        return;
      }
      const next = {
        target_postscript: entry.postscript || "",
        target_family: family,
        target_style: styleKey,
        rule_broken: !sameStyle,
      };
      const prev = existing[font.source_font];
      if (prev && prev.target_postscript === next.target_postscript
          && prev.target_family === next.target_family
          && prev.target_style === next.target_style) {
        return; // sin cambio real: no lo cuentes como aplicado
      }
      pending[font.source_font] = next;
    });
    return pending;
  }

  function renderFontReplaceModal() {
    const srcSel = $("fontSourceFamily");
    const tgtSel = $("fontTargetFamily");
    const currentOverride = state.pendingFontOverrides || {};
    const firstOverride = Object.values(currentOverride)[0];
    fontSourceFamilyOptions(srcSel, srcSel ? srcSel.value : null);
    fontTargetFamilyOptions(tgtSel, firstOverride && firstOverride.target_family);
    state.fontFamilyPreview = null;
    renderFontFamilyPreview();
    renderFontReplaceTable();
    if ($("fontStyleBreakWarn")) $("fontStyleBreakWarn").hidden = true;
    if (srcSel && tgtSel && srcSel.value && tgtSel.value) previewFontFamilyMapping();
  }

  function setFontModalBusy(busy) {
    state.fontModalBusy = !!busy;
    const modal = $("fontReplaceModal");
    if (!modal) return;
    modal.querySelectorAll("input, select, button, textarea").forEach((el) => { el.disabled = busy; });
    const card = modal.querySelector(".modal-card");
    if (card) card.classList.toggle("is-busy", busy);
    if (!busy) {
      renderFontFamilyPreview();
      syncLinkHudState();
    }
  }

  async function openFontReplaceModal() {
    if (state.fontModalBusy) return;
    if (!state.activeTemplate) {
      toast("Abre una carta para reemplazar sus fuentes", true);
      return;
    }
    const tplId = state.activeTemplate.id;
    const seq = nextPanelSeq("fontModal");
    const overview = await refreshFontOverview();
    if (!isPanelSeqCurrent("fontModal", seq)) return;
    if (!state.activeTemplate || state.activeTemplate.id !== tplId) return;
    if (!overview) {
      toast("No se pudieron leer las fuentes del proyecto", true);
      return;
    }
    state.pendingFontOverrides = { ...(overview.overrides || {}) };
    state.fontBreakConfirmed = false;
    if ($("fontBreakRule")) $("fontBreakRule").checked = false;
    renderFontReplaceModal();
    openModal("fontReplaceModal");
  }

  async function saveFontOverrides(confirmed) {
    if (state.fontModalBusy) return;
    if (!state.activeTemplate) return;
    const pending = collectPendingFontOverrides();
    state.pendingFontOverrides = pending;
    const usedByName = new Map(fontUsedList().map((f) => [f.source_font, f]));
    // Solo pedir doble confirmación si el usuario cambia el estilo de una fuente que YA está instalada.
    // Para fuentes faltantes, aplicar en 1 clic sin bloquear con advertencias confusas.
    const breaking = Object.entries(pending).filter(([src, o]) => {
      if (!o || !o.rule_broken) return false;
      const meta = usedByName.get(src);
      return Boolean(meta && meta.installed);
    });
    if (breaking.length && !confirmed && !state.fontBreakConfirmed) {
      if ($("fontStyleBreakWarn")) {
        $("fontStyleBreakWarn").hidden = false;
        $("fontStyleBreakWarn").scrollIntoView({ block: "nearest" });
      }
      return;
    }
    setFontModalBusy(true);
    const res = await api("save_font_overrides", pending, state.activeTemplate.id);
    setFontModalBusy(false);
    if (!res || !res.ok) {
      toast((res && res.error) || "No se pudieron guardar los reemplazos de fuente", true, "fonts_save");
      return;
    }
    state.fontBreakConfirmed = false;
    if ($("fontStyleBreakWarn")) $("fontStyleBreakWarn").hidden = true;
    state.pendingFontOverrides = { ...(res.overrides || {}) };
    if (state.fontsOverview) state.fontsOverview.overrides = state.pendingFontOverrides;
    updateFontReplaceIndicator();
    closeModal("fontReplaceModal");
    const count = Number(res.count) || Object.keys(state.pendingFontOverrides).length;
    const applied = Number.isFinite(Number(res.applied_count))
      ? Number(res.applied_count) : Object.keys(pending).length;
    toast(applied
      ? `Cambios de fuente guardados: ${applied}. Activos ahora: ${count}. Se ven en Vista Previa y al exportar.`
      : "Sin cambios de fuente. Se usarán las fuentes originales.");
    // Refresca todo lo que muestra "Falta fuente" sin cambiar de página.
    await refreshFontOverview();
    await refreshExportPreflight();
    clearProofImageCache();
    await renderLiveProof();
    if (state.view === "sheet" && state.sheetProofOpen) scheduleSheetProof(0, true);
  }

  async function resetFontOverrides() {
    if (state.fontModalBusy || !state.activeTemplate) return;
    setFontModalBusy(true);
    const res = await api("reset_font_overrides", null, state.activeTemplate.id);
    setFontModalBusy(false);
    if (!res || !res.ok) {
      toast((res && res.error) || "No se pudieron restablecer las fuentes", true, "fonts_reset");
      return;
    }
    state.pendingFontOverrides = {};
    state.fontBreakConfirmed = false;
    if ($("fontBreakRule")) $("fontBreakRule").checked = false;
    if ($("fontStyleBreakWarn")) $("fontStyleBreakWarn").hidden = true;
    await refreshFontOverview();
    await refreshExportPreflight();
    renderFontReplaceModal();
    toast("Fuentes originales restablecidas", false, "fonts_reset");
    clearProofImageCache();
    await renderLiveProof();
    if (state.view === "sheet" && state.sheetProofOpen) scheduleSheetProof(0, true);
  }

  function notifyUnlinkedMasters(count) {
    if (!count) return;
    toast(count === 1
      ? `Falta ubicar 1 archivo maestro .tif/.psd. Puedes exportar JPG/PDF ya mismo; para TIF en Photoshop usa "Ubicar carpeta de maestros…".`
      : `Faltan ubicar ${count} archivos maestros .tif/.psd. Puedes exportar JPG/PDF ya mismo; para TIF en Photoshop usa "Ubicar carpeta de maestros…".`);
  }

  function renderExportRelinkNotice(count) {
    const box = $("exportRelinkNotice");
    if (!box) return;
    const total = Number(count) || 0;
    if (!total) {
      box.hidden = true;
      box.innerHTML = "";
      return;
    }
    box.hidden = false;
    box.innerHTML = `<div class="preflight-row relink-row">
        <span class="relink-text">Faltan ubicar ${total} archivo(s) maestro(s) (.tif/.psd) en esta PC para exportar en Photoshop.</span>
        <button type="button" id="btnRelinkMastersExport" class="secondary-btn relink-btn">Ubicar carpeta de maestros…</button>
      </div>`;
  }

  async function relinkMastersFromExport() {
    const picked = await api("pick_masters_folder");
    if (!picked || !picked.ok || !picked.path) return;
    const brandId = state.activeBrand ? state.activeBrand.id : null;
    const res = await api("relink_template_masters", picked.path, brandId);
    if (!res || !res.ok) {
      toast((res && res.error) || "No se pudieron vincular los maestros", true);
      return;
    }
    const linked = Number(res.linked_count) || 0;
    const total = linked + (Number(res.missing_count) || 0);
    toast(`Se vincularon ${linked} de ${total} archivos maestros`);
    await loadBootstrap({ openEditor: true });
    await refreshExportPreflight();
  }

  async function refreshExportPreflight() {
    const bar = $("exportPreflightBar");
    if (!bar) return;
    const seq = ++preflightSeq;
    const { catCode, icc, templateIds, pageSlugs } = resolveExportTargets();
    if (!catCode || !templateIds.length) {
      bar.hidden = true;
      bar.innerHTML = "";
      state.lastPreflightMissingFonts = [];
      state.lastUnlinkedMasters = [];
      renderExportRelinkNotice(0);
      syncExportFontFallbackBox();
      return;
    }
    const res = await api("get_export_preflight", templateIds, catCode, pageSlugs, icc);
    if (seq !== preflightSeq) return;
    if (!res || !res.ok) {
      bar.hidden = true;
      bar.innerHTML = "";
      state.lastPreflightMissingFonts = [];
      state.lastUnlinkedMasters = [];
      renderExportRelinkNotice(0);
      syncExportFontFallbackBox();
      return;
    }

    const unlinkedMasters = Array.isArray(res.unlinked_masters)
      ? res.unlinked_masters.filter(Boolean)
      : [];
    state.lastUnlinkedMasters = unlinkedMasters;
    const hasUnlinked = res.has_unlinked_masters === true || unlinkedMasters.length > 0;
    renderExportRelinkNotice(hasUnlinked ? (unlinkedMasters.length || 1) : 0);

    const badges = [];
    const pageCount = Number(res.pages_count) || 0;
    badges.push(`<span class="preflight-badge">${pageCount} ${pageCount === 1 ? "página" : "páginas"}</span>`);
    badges.push(`<span class="preflight-badge">${Number(res.changed_prices_count) || 0} precios cambiados</span>`);
    const unlinked = Number(res.unlinked_products_count) || 0;
    badges.push(`<span class="preflight-badge${unlinked > 0 ? " is-warn" : ""}">${unlinked} sin vínculo</span>`);
    const overflowCount = Number(res.overflow_count) || 0;
    if (overflowCount > 0) {
      const reasons = (Array.isArray(res.overflow_items) ? res.overflow_items : [])
        .map((it) => it && it.reason)
        .filter(Boolean)
        .slice(0, 3);
      const tip = reasons.length
        ? reasons.join(" · ")
        : (overflowCount === 1 ? "1 posible desbordamiento tipográfico" : `${overflowCount} posibles desbordamientos tipográficos`);
      badges.push(`<span class="preflight-badge is-warn" title="${escapeHtml(tip)}">${overflowCount} ${overflowCount === 1 ? "desborde" : "desbordes"}</span>`);
    }
    const missingFonts = Array.isArray(res.missing_fonts) ? res.missing_fonts.filter(Boolean) : [];
    state.lastPreflightMissingFonts = missingFonts;
    syncExportFontFallbackBox();
    if (missingFonts.length > 0) {
      const fList = missingFonts.join(", ");
      badges.push(
        `<span class="preflight-badge is-err" title="Exportación bloqueada: instala ${escapeHtml(fList)} en Windows o usa Reemplazar fuentes">Falta fuente: ${escapeHtml(fList)}</span>`
      );
    }
    const iccShort = shortIccLabel(res.icc_profile || icc);
    const realDpi = Number(res.dpi) || 300;
    const dpiWarn = realDpi < 250;
    badges.push(
      `<span class="preflight-badge${dpiWarn ? " is-warn" : ""}" title="${dpiWarn ? "Vista rápida sin compilar en Photoshop (compila para 300 DPI de imprenta)" : "Resolución lista para imprenta"}">${realDpi} DPI ${escapeHtml(res.color_mode || "CMYK")} · ${escapeHtml(iccShort)}</span>`
    );
    const movedLinks = Number(res.active_links_groups_count) || 0;
    if (movedLinks > 0) {
      badges.push(`<span class="preflight-badge">${movedLinks} Ligas movidas</span>`);
    }
    const uncompiledMulti = Number(res.uncompiled_multipage_count) || 0;
    if (uncompiledMulti > 0) {
      const tip = "Sin compilar en Photoshop, las páginas comparten el fondo visible del archivo. Para exportar cada página con su fondo limpio, usa 'Compilar fondos' o exporta TIF editable.";
      badges.push(
        `<span class="preflight-badge is-warn" title="${escapeHtml(tip)}">Vista rápida (${uncompiledMulti} multipágina)</span>`
      );
    }

    let html = `<div class="preflight-row">${badges.join("")}</div>`;
    if (res.last_export_dir) {
      html += `<div class="preflight-last-dir" title="${escapeHtml(res.last_export_dir)}">Última carpeta: <span>${escapeHtml(res.last_export_dir)}</span></div>`;
    }
    bar.innerHTML = html;
    bar.hidden = false;
  }

  // ---------- Revisor de carta (antes de exportar) ----------
  let auditTab = "text";
  let auditSelected = new Set();
  let auditCustomText = new Map();
  let dishRemovalSelected = new Set();

  const AUDIT_TAB_KEYS = ["text", "diff", "price", "remove", "excel_sync"];

  const ESYNC_MENU_OPTIONS = [
    { value: "desayunos", label: "Desayunos" },
    { value: "comidas", label: "Comidas" },
    { value: "bebidas", label: "Bebidas" },
    { value: "", label: "Sin canal" },
  ];

  function auditPick(obj, keys) {
    const src = obj && typeof obj === "object" ? obj : {};
    for (const key of keys) {
      const val = src[key];
      if (val !== null && val !== undefined && val !== "") return val;
    }
    return null;
  }

  function auditPageValue(item) {
    const page = auditPick(item, ["page_label", "page", "page_name", "page_title", "pagina"]);
    if (page !== null) return page;
    const idx = auditPick(item, ["page_index", "page_no", "pagina_numero"]);
    return idx !== null ? Number(idx) + 1 : null;
  }

  function auditPageLabel(item) {
    const page = auditPageValue(item);
    if (page === null) return "Página sin identificar";
    const text = String(page).trim();
    if (!text) return "Página sin identificar";
    // Nunca "Página Pag 1": si ya trae número (Pag 2 / Página 2 / 2) se limpia.
    if (/^(p[áa]gina|p[áa]g\.?|page)?\.?\s*\d+$/i.test(text)) {
      return `Página ${pageNumberFromName(text)}`;
    }
    return `Página ${text}`;
  }

  function auditPageIdentity(item) {
    const slug = auditPick(item, ["page_slug", "pageSlug", "slug"]);
    const raw = auditPageValue(item);
    if (slug === null && raw === null) return "";
    const tpl = auditPick(item, ["template_id", "templateId", "tpl_id"]);
    const number = slug === null ? pageNumberFromName(raw) : null;
    const pageKey = slug !== null
      ? `slug:${normalizedPageName(slug)}`
      : (number !== null ? `page:${number}` : `name:${normalizedPageName(raw)}`);
    return tpl === null || tpl === "" ? pageKey : `tpl:${tpl}|${pageKey}`;
  }

  function auditPageForItem(item) {
    const slug = auditPick(item, ["page_slug", "pageSlug", "slug"]);
    const tpl = auditPick(item, ["template_id", "templateId", "tpl_id"]);
    const raw = auditPageValue(item);
    const number = pageNumberFromName(raw);
    const name = normalizedPageName(raw);
    return (state.pages || []).find((page) => {
      const sameTpl = tpl === null || tpl === "" || String(page.template_id) === String(tpl);
      if (!sameTpl) return false;
      // El slug identifica la hoja aunque su nombre no tenga número (PIZZA, PASTA).
      if (slug !== null && String(page.slug) === String(slug)) return true;
      const rawPage = page.name || page.slug || page.page_num || page.index;
      if (rawPage === null || rawPage === undefined || rawPage === "") return false;
      const pageNum = typeof rawPage === "number" ? rawPage : pageNumberFromName(rawPage);
      if (number !== null && pageNum !== null) return number === pageNum;
      return Boolean(name) && name === normalizedPageName(rawPage);
    }) || null;
  }

  function auditJumpButton(tab, idx, item) {
    if (!auditPageIdentity(item)) return "";
    return `<button type="button" class="audit-jump-btn" data-audit-jump-tab="${tab}" data-audit-jump-idx="${idx}">Ver en página</button>`;
  }

  function auditWalkEntries(tab) {
    const report = state.lastAuditReport || {};
    let items = [];
    if (tab === "text") items = Array.isArray(report.text_issues) ? report.text_issues : [];
    else if (tab === "diff") items = Array.isArray(report.extra_in_cards) ? report.extra_in_cards : [];
    else if (tab === "price") items = Array.isArray(report.price_risks) ? report.price_risks : [];
    return items.map((item, idx) => ({ item, idx })).filter((entry) => auditPageIdentity(entry.item));
  }

  function auditWalkSummary(tab, item) {
    if (tab === "text") return auditTextMessage(item);
    const name = auditItemName(item);
    if (tab === "price") {
      const reason = auditPick(item, ["reason", "message", "issue", "note", "motivo"]);
      return reason ? `${name} · ${reason}` : name;
    }
    return name;
  }

  function auditItemName(item) {
    return String(auditPick(item, ["name", "product_name", "dish_name", "display_name",
      "text", "layer_name", "platillo"]) || "Sin nombre");
  }

  function auditTextMessage(item) {
    return String(auditPick(item, ["message", "issue_label", "issue", "reason", "problem",
      "description", "kind", "tipo"]) || "Revisa este texto");
  }

  function auditIsAutoFix(item) {
    return Boolean(auditPick(item, ["auto_fixable", "autoFixable", "autofix", "can_fix"]));
  }

  function auditMatches(item) {
    const raw = auditPick(item, ["probable_matches", "probable_match", "matches", "likely_in",
      "coincidencias"]);
    if (!raw) return [];
    const arr = Array.isArray(raw) ? raw : [raw];
    return arr.map((match) => {
      if (match && typeof match === "object") {
        const where = auditPick(match, ["section", "menu", "where", "location", "categoria"]);
        return where ? `${auditPageLabel(match)} · ${where}` : auditPageLabel(match);
      }
      return String(match);
    }).filter(Boolean);
  }

  function auditCounts() {
    const report = state.lastAuditReport || {};
    const counts = report.counts || {};
    const text = Array.isArray(report.text_issues) ? report.text_issues : [];
    const missing = Array.isArray(report.missing_in_cards) ? report.missing_in_cards : [];
    const extra = Array.isArray(report.extra_in_cards) ? report.extra_in_cards : [];
    const price = Array.isArray(report.price_risks) ? report.price_risks : [];
    return {
      text: Number(counts.text_issues) || text.length,
      diff: (Number(counts.missing_in_cards) || missing.length)
        + (Number(counts.extra_in_cards) || extra.length),
      price: Number(counts.price_risks) || price.length,
    };
  }

  function renderAuditBadges() {
    const counts = auditCounts();
    const map = { text: "auditTabBadgeText", diff: "auditTabBadgeDiff", price: "auditTabBadgePrice" };
    Object.keys(map).forEach((key) => {
      const el = $(map[key]);
      if (el) el.textContent = String(counts[key] || 0);
    });
    const removeBadge = $("auditCountRemove");
    if (removeBadge) removeBadge.textContent = String(state.removableDishes.length || 0);
    const excelBadge = $("auditCountExcelSync");
    if (excelBadge) {
      const preview = state.excelSync && state.excelSync.preview;
      const summary = preview && preview.summary ? preview.summary : null;
      const excelCount = summary
        ? (Number(summary.to_remove_count) || 0) + (Number(summary.to_add_count) || 0)
        : 0;
      excelBadge.textContent = String(excelCount);
    }
    const badge = $("auditBadge");
    if (!badge) return;
    const approved = state.approvedTextFixes.length + state.approvedDishRemovals.length;
    const total = approved || (counts.text + counts.diff + counts.price);
    badge.textContent = String(total);
    badge.hidden = total <= 0;
  }

  function syncExportTextFixesNote() {
    const note = $("exportTextFixesNote");
    if (!note) return;
    const textCount = state.approvedTextFixes.length;
    const dishCount = state.approvedDishRemovals.length;
    const parts = [];
    if (textCount > 0) {
      parts.push(`Se aplicarán ${textCount} ${textCount === 1 ? "corrección" : "correcciones"} de texto`);
    }
    if (dishCount > 0) {
      parts.push(`se quitarán ${dishCount} ${dishCount === 1 ? "platillo" : "platillos"}`);
    }
    if (parts.length) {
      note.textContent = `${parts.join(" y ")} en Photoshop al exportar.`;
      note.hidden = false;
    } else {
      note.hidden = true;
      note.textContent = "";
    }
  }

  function syncAuditFixCount() {
    const el = $("auditFixCount");
    if (!el) return;
    if (auditTab === "excel_sync") {
      const counts = excelSyncDecisionCounts(state.excelSync);
      el.textContent = `Sincronizar Excel: ${counts.removals} a quitar · ${counts.additions} a agregar`
        + (counts.ambiguous ? ` · ${counts.ambiguous} por decidir` : "");
      return;
    }
    const textCount = auditSelected.size;
    const dishCount = dishRemovalSelected.size;
    const pieces = [
      `${textCount} ${textCount === 1 ? "corrección de texto" : "correcciones de texto"}`,
      `${dishCount} ${dishCount === 1 ? "platillo a quitar" : "platillos a quitar"}`,
    ];
    el.textContent = `${pieces.join(" · ")} para Photoshop`;
  }

  // ---------- Sincronizar Excel (5a pestaña del Revisor) ----------
  function ensureExcelSync() {
    if (!state.excelSync) {
      state.excelSync = {
        busy: false,
        file: null,
        sheets: [],
        preview: null,
        removals: new Set(),
        additions: new Map(),
        ambiguousResolutions: new Map(),
        confirmedOutliers: new Set(),
        priceUpdate: false,
        error: "",
        success: "",
      };
    }
    if (!(state.excelSync.ambiguousResolutions instanceof Map)) {
      state.excelSync.ambiguousResolutions = new Map();
    }
    if (!(state.excelSync.confirmedOutliers instanceof Set)) {
      state.excelSync.confirmedOutliers = new Set();
    }
    return state.excelSync;
  }

  function excelSyncTarget() {
    const brandCode = state.activeBrand ? state.activeBrand.code : null;
    const cat = state.activeCategory || null;
    let variantId = cat && cat.id !== undefined && cat.id !== null ? Number(cat.id) : null;
    if (variantId === null || !Number.isFinite(variantId)) variantId = null;
    const variantName = cat ? (cat.name || cat.code) : null;
    return { brandCode, variantId, variantName };
  }

  function excelPageOrder(candidate, pages) {
    const list = Array.isArray(pages) ? pages : [];
    const matching = [];
    const rest = [];
    list.forEach((p, i) => {
      if (!candidate || !candidate.menu_type || p.menu_type === candidate.menu_type) matching.push(i);
      else rest.push(i);
    });
    return matching.length ? matching.concat(rest) : list.map((_p, i) => i);
  }

  function excelDefaultPageIndex(candidate, pages) {
    const list = Array.isArray(pages) ? pages : [];
    if (!list.length) return -1;
    const order = excelPageOrder(candidate, list);
    const tid = candidate ? candidate.suggested_template_id : null;
    const hasTemplate = tid !== null && tid !== undefined;
    if (hasTemplate) {
      const wanted = String(tid);
      const exact = order.find((i) => String(list[i].template_id) === wanted
        && String(list[i].page_name || "") === String(candidate.suggested_page_name || ""));
      if (exact !== undefined) return exact;
      const byTemplate = order.find((i) => String(list[i].template_id) === wanted);
      if (byTemplate !== undefined) return byTemplate;
    }
    return order[0];
  }

  function excelPageOptionsHtml(candidate, pages, selectedIndex) {
    const list = Array.isArray(pages) ? pages : [];
    if (!list.length) return `<option value="-1">Solo catálogo (sin página)</option>`;
    return excelPageOrder(candidate, list).map((i) => {
      const p = list[i];
      const label = `${p.page_name ? String(p.page_name) : "Sin página"} · ${p.template_name || "Carta"} (${Number(p.dish_count) || 0})`;
      return `<option value="${i}"${i === selectedIndex ? " selected" : ""}>${escapeHtml(label)}</option>`;
    }).join("");
  }

  function excelAmbiguousKey(item) {
    if (!item) return "";
    if (item.row_id !== null && item.row_id !== undefined && item.row_id !== "") return String(item.row_id);
    const rowNum = item.row_num !== null && item.row_num !== undefined ? item.row_num : "";
    return `${item.sheet_name || ""}:${rowNum}:${item.excel_name || ""}`;
  }

  function excelAmbiguousReasonText(reason) {
    const key = String(reason || "");
    if (key === "portion_mismatch") return "Tamaño/porción distinta";
    if (key === "duplicate_row" || key === "duplicate" || key === "fila_duplicada") return "Fila duplicada en el Excel";
    if (key === "ambiguous_match") return "Empate entre platillos: no se sabe cuál es";
    return key || "No se sabe con seguridad a qué platillo va";
  }

  function excelOutlierReasonText(reason) {
    const key = String(reason || "");
    if (key === "tiny_price") return "precio diminuto comparado con el actual";
    if (key === "extreme_drop") return "baja extrema, más del 85%";
    if (key === "extreme_increase") return "subida extrema, más de 10 veces";
    return "";
  }

  function excelIsOutlierMatch(m) {
    if (!m) return false;
    if (m.is_outlier === true) return true;
    const changes = Array.isArray(m.price_changes) ? m.price_changes : [];
    return changes.some((ch) => Boolean(ch && ch.is_outlier));
  }

  function excelOutlierConfirmed(es, productId) {
    if (!es || !es.confirmedOutliers) return false;
    return es.confirmedOutliers.has(productId) || es.confirmedOutliers.has(String(productId));
  }

  function excelSyncDecisionCounts(es) {
    const preview = es && es.preview ? es.preview : null;
    const totalRemove = preview && Array.isArray(preview.to_remove_candidates)
      ? preview.to_remove_candidates.length : 0;
    const removals = es && es.removals ? es.removals.size : 0;
    const additions = es && es.additions ? es.additions.size : 0;
    const matched = preview && Array.isArray(preview.matched) ? preview.matched : [];
    const priceUpdates = matched.filter((m) => {
      if (!m || !m.price_differs) return false;
      if (excelIsOutlierMatch(m)) return excelOutlierConfirmed(es, m.product_id);
      return Boolean(es && es.priceUpdate);
    }).length;
    const ambiguous = es && es.ambiguousResolutions ? es.ambiguousResolutions.size : 0;
    return { removals, keep: Math.max(0, totalRemove - removals), additions, priceUpdates, ambiguous };
  }

  function buildExcelSyncDecisions(es) {
    const preview = es && es.preview ? es.preview : {};
    const pages = Array.isArray(preview.available_pages) ? preview.available_pages : [];
    const removals = (Array.isArray(preview.to_remove_candidates) ? preview.to_remove_candidates : [])
      .filter((c) => es.removals.has(c.id))
      .map((c) => ({ product_id: c.product_id, removal_payload: c.removal_payload || null }));
    const additions = (Array.isArray(preview.to_add_candidates) ? preview.to_add_candidates : [])
      .filter((c) => es.additions.has(c.id))
      .map((c) => {
        const cfg = es.additions.get(c.id) || {};
        const page = cfg.pageIndex >= 0 ? pages[cfg.pageIndex] : null;
        return {
          excel_name: c.excel_name,
          portion: c.portion || "",
          description: cfg.description || "",
          price: c.excel_price,
          excel_prices: c.excel_prices,
          section: c.section || "",
          menu_type: c.menu_type || "",
          template_id: page ? page.template_id : null,
          page_name: page ? String(page.page_name || "") : "",
        };
      });
    const matchedAll = Array.isArray(preview.matched) ? preview.matched : [];
    const price_updates = matchedAll
      .filter((m) => m && m.price_differs)
      .map((m) => {
        const outlier = excelIsOutlierMatch(m);
        const confirmed = excelOutlierConfirmed(es, m.product_id);
        if (outlier && !confirmed) return null;
        if (!outlier && !es.priceUpdate) return null;
        const update = {
          product_id: m.product_id,
          new_price: m.excel_price,
          price_changes: Array.isArray(m.price_changes) ? m.price_changes : undefined,
        };
        if (outlier) update.confirm_outlier = true;
        return update;
      })
      .filter(Boolean);
    const ambiguousMatches = Array.isArray(preview.ambiguous_matches)
      ? preview.ambiguous_matches : [];
    const ambiguous_resolutions = ambiguousMatches.map((item) => {
      const key = excelAmbiguousKey(item);
      const chosen = es.ambiguousResolutions ? es.ambiguousResolutions.get(key) : null;
      if (chosen === null || chosen === undefined || chosen === "") return null;
      const candidates = Array.isArray(item.candidates) ? item.candidates : [];
      const cand = candidates.find((c) => String(c.product_id) === String(chosen));
      if (!cand) return null;
      return {
        row_id: item.row_id,
        excel_name: item.excel_name || "",
        sheet_name: item.sheet_name || "",
        row_num: item.row_num !== undefined ? item.row_num : null,
        product_id: cand.product_id,
        excel_price: cand.excel_price !== null && cand.excel_price !== undefined
          ? cand.excel_price : item.excel_price,
      };
    }).filter(Boolean);
    return { removals, additions, price_updates, ambiguous_resolutions };
  }

  function renderExcelSync() {
    const es = ensureExcelSync();
    const busy = Boolean(es.busy);
    const sheets = Array.isArray(es.sheets) ? es.sheets : [];
    const actions = [`<button type="button" class="secondary-btn" data-esync-action="pick"${busy ? " disabled" : ""}>Elegir Excel (.xlsx)…</button>`];
    if (es.file) {
      actions.push(`<span class="esync-file-badge" title="${escapeHtml(es.file.file_path || "")}">${escapeHtml(es.file.file_name || "Excel cargado")}</span>`);
    }
    if (sheets.length) {
      actions.push(`<button type="button" class="primary-btn" data-esync-action="preview"${busy ? " disabled" : ""}>Comparar con mi carta</button>`);
    }
    const bar = `<div class="esync-bar">${actions.join("")}</div>`;

    const chips = sheets.map((s, i) => {
      const menu = s.menu_type || "";
      const opts = ESYNC_MENU_OPTIONS.map((o) => `<option value="${o.value}"${o.value === menu ? " selected" : ""}>${o.label}</option>`).join("");
      const branch = s.matched_variant || s.variant_hint || "";
      const branchTag = branch
        ? `<span class="esync-branch" title="Esta hoja es de la sucursal ${escapeHtml(branch)}">→ ${escapeHtml(branch)}</span>`
        : `<span class="esync-branch is-base">Base / sin sucursal</span>`;
      const priceTag = s.price_col_header
        ? `<span class="esync-price-source" title="Columna de esta hoja de donde salieron los precios">Precio: ${escapeHtml(s.price_col_header)}</span>` : "";
      const needsConfirm = s.column_source === "inferred" || Boolean(s.needs_confirmation);
      const confirmTag = needsConfirm
        ? `<span class="esync-confirm-tag">Columna detectada automáticamente — verifica antes de aplicar</span>` : "";
      return `<div class="esync-sheet-chip${s.checked ? " is-on" : ""}">
        <label><input type="checkbox" data-esync-sheet="${i}"${s.checked ? " checked" : ""} /> <span>${escapeHtml(s.sheet_name || "Hoja")}</span></label>
        ${branchTag}${priceTag}${confirmTag}
        <span class="esync-count">${Number(s.row_count) || 0}</span>
        <select data-esync-sheet-menu="${i}" title="Canal de esta hoja">${opts}</select>
      </div>`;
    }).join("");
    const sheetsBlock = sheets.length
      ? `<div class="esync-sheets">${chips}</div>`
      : `<p class="audit-hint">Elige el Excel donde llevas tus precios. Solo se lee, nunca se modifica.</p>`;

    const error = es.error ? `<div class="audit-empty">${escapeHtml(es.error)}</div>` : "";
    const success = es.success ? `<p class="audit-hint">${escapeHtml(es.success)}</p>` : "";
    const results = es.preview && es.preview.summary ? renderExcelSyncResults(es.preview, es) : "";

    return `<div class="esync">${bar}${sheetsBlock}${error}${success}${results}</div>`;
  }

  function excelPriceLabelText(label) {
    const key = String(label || "default");
    if (key === "paquete") return "Paquete";
    if (key === "default") return "Sin paquete";
    return key;
  }

  function excelPriceChangeText(change) {
    const label = excelPriceLabelText(change && change.price_label);
    const next = formatMoney(change && change.excel_price !== null
      && change.excel_price !== undefined ? change.excel_price
      : (change && change.new_price));
    if (!change || change.current_price === null
        || change.current_price === undefined || change.is_new_label) {
      return `${label}: Nuevo → ${next}`;
    }
    return `${label}: ${formatMoney(change.current_price)} → ${next}`;
  }

  function excelAdditionPriceText(candidate) {
    const prices = candidate && candidate.excel_prices
      && typeof candidate.excel_prices === "object" ? candidate.excel_prices : null;
    if (prices) {
      const labels = Object.keys(prices)
        .filter((k) => prices[k] !== null && prices[k] !== undefined);
      if (labels.length > 1 || (labels.length === 1 && labels[0] !== "default")) {
        labels.sort((a, b) => ((a === "default" ? 0 : 1) - (b === "default" ? 0 : 1))
          || String(a).localeCompare(String(b)));
        return labels.map((k) => `${excelPriceLabelText(k)} ${formatMoney(prices[k])}`)
          .join(" · ");
      }
    }
    return formatMoney(candidate && candidate.excel_price);
  }

  function renderExcelSyncResults(preview, es) {
    const summary = preview.summary || {};
    const removals = Array.isArray(preview.to_remove_candidates) ? preview.to_remove_candidates : [];
    const additions = Array.isArray(preview.to_add_candidates) ? preview.to_add_candidates : [];
    const pages = Array.isArray(preview.available_pages) ? preview.available_pages : [];
    const formulaWarnings = Array.isArray(preview.formula_warnings)
      ? preview.formula_warnings : [];
    const hasUncachedFormulas = Boolean(preview.has_uncached_formulas)
      || formulaWarnings.length > 0;
    const formulaBlock = hasUncachedFormulas ? `<div class="audit-empty" role="alert">
      <strong>Ojo: hay fórmulas sin calcular en el Excel.</strong>
      ${formulaWarnings.map((w) => `<div>${escapeHtml(w.sheet || "Hoja")} fila ${Number(w.row) || "?"} (${escapeHtml(w.cell || "")}): ${escapeHtml(w.dish || "Platillo")} — ${escapeHtml(w.formula || "")}</div>`).join("")}
      <div>Abre el Excel, deja que calcule las fórmulas y guárdalo; después vuelve a comparar. Mientras tanto no se pueden quitar platillos de forma masiva.</div>
    </div>` : "";

    const ambiguousMatches = Array.isArray(preview.ambiguous_matches)
      ? preview.ambiguous_matches : [];
    const ambiguousCount = Number(summary.ambiguous_count || preview.ambiguous_count
      || ambiguousMatches.length) || 0;
    const excludedNoPrice = Number(preview.excluded_no_price_count
      || summary.excluded_no_price_count || 0) || 0;
    const excludedBlock = excludedNoPrice > 0 ? `<p class="audit-hint" role="status">${excludedNoPrice} ${excludedNoPrice === 1 ? "fila sin precio válido omitida" : "filas sin precio válido omitidas"} — esos platillos no se tocaron.</p>` : "";

    const kpis = `<div class="esync-summary-row">
      <div class="esync-kpi is-danger"><strong>${Number(summary.to_remove_count) || 0}</strong><span>Sobran en carta</span></div>
      <div class="esync-kpi is-success"><strong>${Number(summary.to_add_count) || 0}</strong><span>Nuevos en Excel</span></div>
      <div class="esync-kpi"><strong>${Number(summary.matched_count) || 0}</strong><span>Coinciden</span></div>
      <div class="esync-kpi is-warning"><strong>${ambiguousCount}</strong><span>Requieren tu decisión</span></div>
    </div>`;

    const sheetMeta = preview.sheet_meta && typeof preview.sheet_meta === "object"
      ? preview.sheet_meta : {};
    const selectedSheetNames = es && Array.isArray(es.sheets)
      ? es.sheets.filter((s) => s && s.checked).map((s) => s.sheet_name) : [];
    const procedenciaRows = Object.keys(sheetMeta)
      .filter((name) => !selectedSheetNames.length || selectedSheetNames.includes(name))
      .map((name) => {
        const meta = sheetMeta[name] || {};
        const needsConfirm = meta.column_source === "inferred" || Boolean(meta.needs_confirmation);
        const header = meta.price_col_header || "(sin encabezado de precio)";
        const confirmTag = needsConfirm
          ? ` <span class="esync-confirm-tag">Columna detectada automáticamente — verifica antes de aplicar</span>` : "";
        return `<p class="esync-meta-line"><strong>${escapeHtml(name)}</strong> · Precio: ${escapeHtml(header)}${confirmTag}</p>`;
      }).join("");
    const procedenciaBlock = procedenciaRows ? `<div class="esync-section">
      <h3 class="esync-section-title">De dónde salió cada precio</h3>
      ${procedenciaRows}
    </div>` : "";

    const removeRows = removals.length ? removals.map((c) => {
      const removing = es.removals.has(c.id);
      const bits = [];
      if (c.portion) bits.push(String(c.portion));
      bits.push(c.page_name ? `Página ${c.page_name}` : "Sin página en el arte");
      return `<div class="esync-row">
        <div class="esync-row-info">
          <strong>${escapeHtml(c.display_name || "Platillo")}</strong>
          <small>${escapeHtml(bits.join(" · "))}</small>
        </div>
        <div class="esync-row-controls">
          <span class="esync-price">${escapeHtml(formatMoney(c.current_price))}</span>
          <div class="esync-seg">
            <button type="button" class="esync-seg-btn${removing ? "" : " is-active"}" data-esync-action="keep" data-esync-id="${escapeHtml(c.id)}">Mantener</button>
            <button type="button" class="esync-seg-btn is-remove${removing ? " is-active" : ""}" data-esync-action="remove" data-esync-id="${escapeHtml(c.id)}">Quitar</button>
          </div>
        </div>
      </div>`;
    }).join("") : `<p class="audit-hint">Nada sobra: todos los platillos de esta carta están en el Excel.</p>`;

    const addRows = additions.length ? additions.map((c) => {
      const cfg = es.additions.get(c.id);
      const adding = Boolean(cfg);
      const bits = [];
      if (c.portion) bits.push(String(c.portion));
      if (c.section) bits.push(String(c.section));
      if (c.sheet_name) bits.push(`Hoja ${c.sheet_name}`);
      let fields = "";
      if (adding) {
        const pageIndex = cfg && Number.isInteger(cfg.pageIndex) ? cfg.pageIndex : -1;
        fields = `<div class="esync-add-fields">
          <label>Página</label>
          <select data-esync-add-page="${escapeHtml(c.id)}">${excelPageOptionsHtml(c, pages, pageIndex)}</select>
          <input type="text" data-esync-add-desc="${escapeHtml(c.id)}" value="${escapeHtml(cfg.description || "")}" placeholder="Descripción opcional (solo si quieres que salga en la carta)" />
        </div>`;
      }
      return `<div class="esync-row">
        <div class="esync-row-info">
          <strong>${escapeHtml(c.excel_name || "Platillo")}</strong>
          <small>${escapeHtml(bits.join(" · ") || "En el Excel")}</small>
        </div>
        <div class="esync-row-controls">
          <span class="esync-price">${escapeHtml(excelAdditionPriceText(c))}</span>
          <div class="esync-seg">
            <button type="button" class="esync-seg-btn${adding ? "" : " is-active"}" data-esync-action="ignore" data-esync-id="${escapeHtml(c.id)}">Ignorar</button>
            <button type="button" class="esync-seg-btn is-add${adding ? " is-active" : ""}" data-esync-action="add" data-esync-id="${escapeHtml(c.id)}">Agregar</button>
          </div>
        </div>
        ${fields}
      </div>`;
    }).join("") : `<p class="audit-hint">No hay platillos nuevos en el Excel.</p>`;

    const priceDiffs = Number(summary.price_diffs_count) || 0;
    const matchedAll = Array.isArray(preview.matched) ? preview.matched : [];
    const hasOutliers = matchedAll.some((m) => m && m.price_differs && excelIsOutlierMatch(m));
    const priceBlock = priceDiffs > 0 ? `<div class="esync-section">
      <label class="audit-dish-reflow">
        <input type="checkbox" data-esync-price${es.priceUpdate ? " checked" : ""} />
        <span>Actualizar también los ${priceDiffs} ${priceDiffs === 1 ? "precio que cambió" : "precios que cambiaron"} en el Excel${hasOutliers ? " (los cambios extremos no entran solos: márcalos uno por uno en la lista)" : ""}</span>
      </label>
    </div>` : "";

    const priceChangeRows = matchedAll
      .filter((m) => m && m.price_differs && Array.isArray(m.price_changes)
        && m.price_changes.length)
      .map((m) => {
        const bits = m.price_changes.map((ch) => excelPriceChangeText(ch));
        const extraBits = [];
        if (m.excel_name && String(m.excel_name) !== String(m.display_name || "")) {
          extraBits.push(`En el Excel: ${m.excel_name}`);
        }
        if (m.portion) extraBits.push(`Porción: ${m.portion}`);
        const outlier = excelIsOutlierMatch(m);
        const firstOutlier = m.price_changes.find((ch) => ch && ch.is_outlier) || {};
        const reasonText = outlier
          ? excelOutlierReasonText(m.outlier_reason || firstOutlier.outlier_reason) : "";
        const alertText = outlier
          ? `<small class="esync-alert-text">Cambio extremo — confirma manualmente${reasonText ? ` (${escapeHtml(reasonText)})` : ""}</small>` : "";
        const confirmControl = outlier
          ? `<label class="esync-outlier-confirm"><input type="checkbox" data-esync-outlier-confirm="${escapeHtml(m.product_id)}"${excelOutlierConfirmed(es, m.product_id) ? " checked" : ""} /> Sí, aplica este cambio extremo</label>` : "";
        return `<div class="esync-row${outlier ? " is-outlier" : ""}"><div class="esync-row-info">
          <strong>${escapeHtml(m.display_name || m.excel_name || "Platillo")}</strong>
          <small>${escapeHtml(extraBits.concat(bits).join(" · "))}</small>
          ${alertText}
        </div>${confirmControl}</div>`;
      }).join("");
    const priceChangeBlock = priceChangeRows ? `<div class="esync-section">
      <h3 class="esync-section-title">Precios que cambiarían</h3>
      <div class="audit-list">${priceChangeRows}</div>
    </div>` : "";

    const sectionA = `<div class="esync-section">
      <div class="esync-section-head">
        <h3 class="esync-section-title">Sobran en la carta (no están en el Excel)</h3>
        <div class="esync-bulk-actions">
          <button type="button" data-esync-action="remove-all"${hasUncachedFormulas ? " disabled title=\"Hay fórmulas sin calcular en el Excel\"" : ""}>Quitar todos</button>
          <button type="button" data-esync-action="keep-all">Mantener todos</button>
        </div>
      </div>
      <div class="audit-list">${removeRows}</div>
    </div>`;

    const sectionB = `<div class="esync-section">
      <div class="esync-section-head">
        <h3 class="esync-section-title">Nuevos en el Excel (no están en la carta)</h3>
        <div class="esync-bulk-actions">
          <button type="button" data-esync-action="add-all">Agregar todos</button>
          <button type="button" data-esync-action="ignore-all">Ignorar todos</button>
        </div>
      </div>
      <div class="audit-list">${addRows}</div>
    </div>`;

    const ambiguousRows = ambiguousMatches.map((item) => {
      const key = excelAmbiguousKey(item);
      const selected = es.ambiguousResolutions ? es.ambiguousResolutions.get(key) : null;
      const candidates = Array.isArray(item.candidates) ? item.candidates : [];
      const options = candidates.map((cand) => {
        const nextPrice = cand.excel_price !== null && cand.excel_price !== undefined
          ? cand.excel_price : item.excel_price;
        const bits = [cand.display_name || "Platillo"];
        if (cand.portion) bits.push(String(cand.portion));
        bits.push(`${formatMoney(cand.current_price)} → ${formatMoney(nextPrice)}`);
        const isSel = selected !== null && selected !== undefined
          && String(selected) === String(cand.product_id);
        return `<option value="${escapeHtml(cand.product_id)}"${isSel ? " selected" : ""}>${escapeHtml(bits.join(" · "))}</option>`;
      }).join("");
      const bits = [
        `Hoja ${item.sheet_name || "?"}`,
        `Fila ${item.row_num !== null && item.row_num !== undefined ? item.row_num : "?"}`,
        formatMoney(item.excel_price),
        excelAmbiguousReasonText(item.reason),
      ];
      if (item.portion) bits.push(`Porción en Excel: ${item.portion}`);
      return `<div class="esync-row esync-ambiguous-row">
        <div class="esync-row-info">
          <strong>${escapeHtml(item.excel_name || "Platillo del Excel")}</strong>
          <small>${escapeHtml(bits.join(" · "))}</small>
        </div>
        <label class="esync-ambiguous-pick">
          <span>¿Con cuál platillo se cruza?</span>
          <select data-esync-ambiguous="${escapeHtml(key)}">
            <option value=""${!selected ? " selected" : ""}>Dejar sin cambiar</option>
            ${options}
          </select>
        </label>
      </div>`;
    }).join("");
    const ambiguousBlock = ambiguousMatches.length ? `<div class="esync-section">
      <h3 class="esync-section-title">Requieren tu decisión</h3>
      <p class="audit-hint">AutoCarta no los aplica solo: dime con cuál platillo va cada uno, o déjalo sin cambiar.</p>
      <div class="audit-list">${ambiguousRows}</div>
    </div>` : "";

    const counts = excelSyncDecisionCounts(es);
    const hasChanges = counts.removals + counts.additions + counts.priceUpdates
      + counts.ambiguous > 0;
    let summaryText = `Tu decisión: Quitar ${counts.removals} · Mantener ${counts.keep} · Agregar ${counts.additions}`;
    if (counts.priceUpdates) summaryText += ` · Precios: ${counts.priceUpdates}`;
    if (ambiguousCount) summaryText += ` · Por decidir: ${counts.ambiguous} de ${ambiguousCount} resueltas`;
    const applyBar = `<div class="esync-apply-bar">
      <span class="esync-apply-summary">${escapeHtml(summaryText)}</span>
      <button type="button" class="primary-btn" data-esync-action="apply"${es.busy || !hasChanges ? " disabled" : ""}>${es.busy ? "Aplicando…" : "Aplicar mis decisiones"}</button>
    </div>`;

    return `${kpis}${formulaBlock}${excludedBlock}${procedenciaBlock}${ambiguousBlock}${sectionA}${sectionB}${priceBlock}${priceChangeBlock}${applyBar}`;
  }

  async function excelSyncPick() {
    const es = ensureExcelSync();
    if (es.busy) return;
    const target = excelSyncTarget();
    es.busy = true;
    es.error = "";
    es.success = "";
    renderAudit();
    const res = await withNativePicker("pick_excel_for_sync", target.brandCode, target.variantName);
    es.busy = false;
    if (res && res.cancelled) {
      renderAudit();
      return;
    }
    if (!res || !res.ok) {
      es.error = (res && res.error) || "No se pudo abrir el Excel.";
      renderAudit();
      toast(es.error, true);
      return;
    }
    es.file = { file_path: res.file_path || "", file_name: res.file_name || "" };
    es.sheets = (Array.isArray(res.sheets) ? res.sheets : []).map((s) => ({
      sheet_name: s.sheet_name,
      row_count: s.row_count,
      menu_type: s.suggested_menu_type || "",
      checked: Boolean(s.selected_by_default),
      variant_hint: s.variant_hint || s.file_variant_hint || "",
      matched_variant: s.matched_variant || "",
      price_col_header: s.price_col_header || "",
      name_col_header: s.name_col_header || "",
      column_source: s.column_source || "",
      needs_confirmation: Boolean(s.needs_confirmation),
    }));
    es.preview = null;
    es.removals = new Set();
    es.additions = new Map();
    es.ambiguousResolutions = new Map();
    es.confirmedOutliers = new Set();
    es.priceUpdate = false;
    es.error = "";
    renderAudit();
    renderAuditBadges();
  }

  async function excelSyncPreview() {
    const es = ensureExcelSync();
    if (es.busy || !es.file) return;
    const selected = es.sheets.filter((s) => s.checked)
      .map((s) => ({ sheet_name: s.sheet_name, menu_type: s.menu_type || "" }));
    if (!selected.length) {
      toast("Marca al menos una hoja del Excel.", true);
      return;
    }
    const target = excelSyncTarget();
    const seq = nextPanelSeq("excelSync");
    es.busy = true;
    es.error = "";
    es.success = "";
    renderAudit();
    const res = await api("preview_excel_sync", es.file.file_path, selected, target.brandCode, target.variantId);
    if (!isPanelSeqCurrent("excelSync", seq)) {
      // La carta cambió mientras comparaba: el resultado ya no corresponde.
      es.busy = false;
      es.preview = null;
      es.removals = new Set();
      es.additions = new Map();
      es.ambiguousResolutions = new Map();
      es.confirmedOutliers = new Set();
      es.error = "La carta cambió mientras se comparaba el Excel. Vuelve a comparar.";
      renderAudit();
      return;
    }
    es.busy = false;
    if (!res || !res.ok) {
      es.error = (res && res.error) || "No se pudo comparar el Excel con la carta.";
      renderAudit();
      toast(es.error, true);
      return;
    }
    es.preview = res;
    es.removals = new Set();
    es.additions = new Map();
    es.ambiguousResolutions = new Map();
    es.confirmedOutliers = new Set();
    es.priceUpdate = false;
    renderAudit();
    renderAuditBadges();
  }

  function artOpIdOf(item) {
    return String((item && (item.op_id || item.pending_op_id)) || "");
  }

  function rebuildApprovedArtOps(ops) {
    const byId = new Map();
    [...state.approvedTextFixes, ...state.approvedDishRemovals].forEach((item) => {
      const id = artOpIdOf(item);
      if (id) byId.set(id, item);
    });
    const fixes = [];
    const removals = [];
    (Array.isArray(ops) ? ops : []).forEach((op) => {
      if (!op || typeof op !== "object") return;
      const payload = op.payload && typeof op.payload === "object"
        ? { ...op.payload } : { ...op };
      payload.op_id = String(op.op_id || payload.op_id || "");
      if (op.op_type === "dish_removal") {
        const prev = byId.get(payload.op_id);
        removals.push({
          ...payload,
          reflow: payload.reflow !== undefined
            ? payload.reflow
            : (prev ? prev.reflow : state.dishRemovalReflow),
        });
      } else {
        fixes.push(payload);
      }
    });
    state.approvedTextFixes = fixes;
    state.approvedDishRemovals = removals;
  }

  function syncPendingArtOpsFromBootstrap(ops) {
    if (Array.isArray(ops)) rebuildApprovedArtOps(ops);
  }

  function removeAppliedArtOps(res, templateIds) {
    if (!res || typeof res !== "object") return;
    if (Array.isArray(res.remaining_art_ops)) {
      rebuildApprovedArtOps(res.remaining_art_ops);
      return;
    }
    const applied = new Set(
      (Array.isArray(res.applied_art_op_ids) ? res.applied_art_op_ids : [])
        .map((value) => String(value)));
    if (applied.size) {
      state.approvedTextFixes = state.approvedTextFixes.filter(
        (fix) => !applied.has(artOpIdOf(fix)));
      state.approvedDishRemovals = state.approvedDishRemovals.filter(
        (item) => !applied.has(artOpIdOf(item)));
    }
  }

  async function loadPendingArtOps() {
    try {
      const res = await api("get_pending_art_ops");
      if (res && res.ok !== false) {
        syncPendingArtOpsFromBootstrap(res.ops || res.pending_art_ops || []);
      }
    } catch (_e) {
      // Sin cola en el backend, la lista local se conserva.
    }
    syncExportTextFixesNote();
    renderAuditBadges();
  }

  function mergeExcelSyncResults(res) {
    const seenOpIds = new Set(
      [...state.approvedTextFixes, ...state.approvedDishRemovals]
        .map((item) => artOpIdOf(item)).filter(Boolean));
    const dishRemovals = Array.isArray(res.dish_removals) ? res.dish_removals : [];
    const seen = new Set(state.approvedDishRemovals.map((item, idx) => dishKey(item, idx)));
    dishRemovals.forEach((payload) => {
      if (!payload || typeof payload !== "object") return;
      const opId = artOpIdOf(payload);
      if (opId && seenOpIds.has(opId)) return;
      if (opId) seenOpIds.add(opId);
      const key = dishKey(payload, state.approvedDishRemovals.length);
      if (seen.has(key)) return;
      seen.add(key);
      state.approvedDishRemovals.push({ ...payload, reflow: state.dishRemovalReflow });
    });
    const fixIds = new Set(state.approvedTextFixes.map((f) => String((f && f.id) || "")));
    (Array.isArray(res.text_fixes) ? res.text_fixes : []).forEach((fix) => {
      if (!fix || typeof fix !== "object") return;
      const opId = artOpIdOf(fix);
      if (opId && seenOpIds.has(opId)) return;
      if (opId) seenOpIds.add(opId);
      const id = String(fix.id || "");
      if (id && fixIds.has(id)) return;
      if (id) fixIds.add(id);
      state.approvedTextFixes.push({ ...fix });
    });
  }

  async function excelSyncApply() {
    const es = ensureExcelSync();
    if (es.busy || !es.preview) return;
    const counts = excelSyncDecisionCounts(es);
    if (counts.removals + counts.additions + counts.priceUpdates + counts.ambiguous === 0) {
      toast("No hay cambios que aplicar todavía.", true);
      return;
    }
    const decisions = buildExcelSyncDecisions(es);
    const target = excelSyncTarget();
    es.busy = true;
    es.error = "";
    es.success = "";
    renderAudit();
    const res = await api("apply_excel_sync", decisions, target.brandCode, target.variantId);
    es.busy = false;
    if (!res || !res.ok) {
      es.error = (res && res.error) || "No se pudieron aplicar los cambios.";
      renderAudit();
      toast(es.error, true);
      return;
    }
    mergeExcelSyncResults(res);
    if (state.activeBrand) await loadRemovableDishes(state.activeBrand.code);
    try {
      await refreshActiveContext();
    } catch (_e) {
      // la vista se puede refrescar luego sin perder lo ya aplicado
    }
    const summary = res.summary || {};
    const removed = Number(summary.removed) || 0;
    const added = Number(summary.added) || 0;
    const inArt = Number(summary.added_in_art) || 0;
    const catalogOnly = Number(summary.added_catalog_only) || 0;
    const prices = Number(summary.prices_updated) || 0;
    const queuedRemovals = (Array.isArray(res.dish_removals) ? res.dish_removals : []).length;
    const queuedFixes = (Array.isArray(res.text_fixes) ? res.text_fixes : []).length;
    const rejectedOutliers = Array.isArray(res.rejected_outliers) ? res.rejected_outliers : [];
    const rejectedAmbiguous = Array.isArray(res.rejected_ambiguous_resolutions)
      ? res.rejected_ambiguous_resolutions : [];
    const rejectedParts = [];
    if (rejectedOutliers.length) {
      rejectedParts.push(rejectedOutliers.length === 1
        ? "1 precio extremo no se aplicó porque pedía confirmación manual"
        : `${rejectedOutliers.length} precios extremos no se aplicaron porque pedían confirmación manual`);
    }
    if (rejectedAmbiguous.length) {
      rejectedParts.push(rejectedAmbiguous.length === 1
        ? "1 cruce dudoso no se aplicó"
        : `${rejectedAmbiguous.length} cruces dudosos no se aplicaron`);
    }
    es.preview = null;
    es.removals = new Set();
    es.additions = new Map();
    es.ambiguousResolutions = new Map();
    es.confirmedOutliers = new Set();
    es.priceUpdate = false;
    es.success = `Listo. Quitamos ${removed} ${removed === 1 ? "platillo" : "platillos"} del catálogo`
      + `, agregamos ${added} (${inArt} dentro de la carta, ${catalogOnly} solo en catálogo)`
      + ` y actualizamos ${prices} ${prices === 1 ? "precio" : "precios"}.`
      + ` En Photoshop se aplicarán ${queuedRemovals} ${queuedRemovals === 1 ? "platillo quitado" : "platillos quitados"}`
      + ` y ${queuedFixes} ${queuedFixes === 1 ? "ajuste de arte" : "ajustes de arte"}.`
      + (rejectedParts.length ? ` Ojo: ${rejectedParts.join(" y ")}.` : "");
    syncExportTextFixesNote();
    renderAuditBadges();
    renderAudit();
    toast(`Sincronización aplicada · ${added} altas · ${removed} bajas · ${prices} precios`, false, "excel-sync-apply");
    if (rejectedParts.length) {
      toast(`Ojo: ${rejectedParts.join(" · ")}.`, true, "excel-sync-rejected");
    }
  }

  function onExcelSyncClick(e) {
    const btn = e.target.closest("[data-esync-action]");
    if (!btn) return;
    const action = btn.dataset.esyncAction;
    const es = ensureExcelSync();
    const id = btn.dataset.esyncId || "";
    if (action === "pick") { excelSyncPick(); return; }
    if (action === "preview") { excelSyncPreview(); return; }
    if (action === "apply") { excelSyncApply(); return; }
    const preview = es.preview;
    if (!preview) return;
    const removalCandidates = Array.isArray(preview.to_remove_candidates) ? preview.to_remove_candidates : [];
    const addCandidates = Array.isArray(preview.to_add_candidates) ? preview.to_add_candidates : [];
    if (action === "remove" || action === "keep") {
      if (action === "remove") es.removals.add(id);
      else es.removals.delete(id);
      renderAudit();
      return;
    }
    if (action === "add" || action === "ignore") {
      if (action === "ignore") {
        es.additions.delete(id);
      } else if (!es.additions.has(id)) {
        const candidate = addCandidates.find((c) => c.id === id);
        const pages = Array.isArray(preview.available_pages) ? preview.available_pages : [];
        es.additions.set(id, {
          pageIndex: excelDefaultPageIndex(candidate || {}, pages),
          description: "",
        });
      }
      renderAudit();
      return;
    }
    if (action === "remove-all") {
      if (preview.has_uncached_formulas
          || (Array.isArray(preview.formula_warnings)
            && preview.formula_warnings.length)) {
        toast("Hay fórmulas sin calcular en el Excel: abre el Excel, deja que calcule las fórmulas y guárdalo, luego vuelve a comparar.", true);
        return;
      }
      removalCandidates.forEach((c) => es.removals.add(c.id));
      renderAudit();
      return;
    }
    if (action === "keep-all") {
      es.removals.clear();
      renderAudit();
      return;
    }
    if (action === "add-all") {
      const pages = Array.isArray(preview.available_pages) ? preview.available_pages : [];
      addCandidates.forEach((c) => {
        if (!es.additions.has(c.id)) {
          es.additions.set(c.id, { pageIndex: excelDefaultPageIndex(c, pages), description: "" });
        }
      });
      renderAudit();
      return;
    }
    if (action === "ignore-all") {
      es.additions.clear();
      renderAudit();
    }
  }

  function auditItemContext(item) {
    const dish = auditPick(item, ["dish_name", "product_name", "display_name"]);
    const tpl = auditPick(item, ["template_name", "template", "card_name", "menu_name"]);
    const layer = auditPick(item, ["layer_name", "layer"]);
    return {
      dish: dish !== null && dish !== undefined ? String(dish) : "",
      tpl: tpl !== null && tpl !== undefined ? String(tpl) : "",
      layer: layer !== null && layer !== undefined ? String(layer) : "",
    };
  }

  function auditContextLine(item) {
    const ctx = auditItemContext(item);
    const bits = [];
    if (ctx.tpl) bits.push(ctx.tpl);
    bits.push(auditPageLabel(item));
    if (ctx.layer) bits.push(`Capa: ${ctx.layer}`);
    return bits.join(" · ");
  }

  function auditTextHeadHtml(item) {
    const ctx = auditItemContext(item);
    const page = auditContextLine(item);
    const dish = ctx.dish ? `<span class="audit-dish-name">${escapeHtml(ctx.dish)}</span>` : "";
    return `<div class="audit-head-main">${dish}<span class="audit-page">${escapeHtml(page)}</span></div>`;
  }

  function auditBulkBarHtml() {
    return `<div class="audit-bulk-bar">
      <button type="button" class="audit-bulk-btn" data-audit-bulk="select-text">Seleccionar todos</button>
      <button type="button" class="audit-bulk-btn" data-audit-bulk="clear-text">Deseleccionar todos</button>
    </div>`;
  }

  function auditDictWordOf(item) {
    return String(auditPick(item, ["word"]) || auditPick(item, ["old", "before", "original", "current", "texto_actual"]) || "").trim();
  }

  function auditDictionaryBarHtml(report) {
    const words = report && Array.isArray(report.dictionary_words) ? report.dictionary_words : [];
    if (!words.length) return "";
    const chips = words.map((entry) => {
      const word = entry && typeof entry === "object"
        ? String(auditPick(entry, ["word", "norm_word"]) || "").trim()
        : String(entry ?? "").trim();
      if (!word) return "";
      return `<span class="audit-tag" style="display:inline-flex;align-items:center;gap:4px;">${escapeHtml(word)}<button type="button" data-audit-dict-remove="${escapeHtml(word)}" title="Quitar del diccionario de esta marca" aria-label="Quitar ${escapeHtml(word)} del diccionario" style="border:0;background:none;cursor:pointer;padding:0 2px;font:inherit;color:inherit;line-height:1;">×</button></span>`;
    }).filter(Boolean).join("");
    if (!chips) return "";
    return `<div class="audit-bulk-bar audit-dict-bar" style="justify-content:flex-start;align-items:center;"><span class="muted-note">Palabras aceptadas de esta marca:</span>${chips}</div>`;
  }

  function renderAuditText(report) {
    const issues = Array.isArray(report.text_issues) ? report.text_issues : [];
    const dictionaryBar = auditDictionaryBarHtml(report);
    if (!issues.length) {
      return `${dictionaryBar}<div class="audit-empty">No encontramos errores de dedo ni textos pegados. ¡Todo se lee bien!</div>`;
    }
    const autoCount = issues.filter((item) => auditIsAutoFix(item)).length;
    const items = issues.map((item, idx) => {
      const message = auditTextMessage(item);
      const oldText = auditPick(item, ["old", "before", "original", "current", "texto_actual"]);
      const newText = auditPick(item, ["new", "after", "suggested", "fix", "replacement", "texto_corregido"]);
      const canEdit = oldText !== null;
      const currentNew = auditCustomText.has(idx) ? auditCustomText.get(idx) : (newText ?? oldText ?? "");
      const jump = auditJumpButton("text", idx, item);
      const dictWord = auditDictWordOf(item);
      const isTypo = String(auditPick(item, ["kind", "tipo"]) || "").toLowerCase() === "typo";
      const dictBtn = dictWord && (isTypo || auditPick(item, ["word"]) !== null)
        ? `<button type="button" class="audit-edit-btn audit-dict-btn" data-audit-dict-word="${escapeHtml(dictWord)}" title="Guardar en el diccionario de esta marca para no marcarlo de nuevo">Aceptar siempre</button>`
        : "";
      const actions = `${jump}${dictBtn}${canEdit ? `<button type="button" class="audit-edit-btn" data-audit-edit-idx="${idx}">Editar a mano</button>` : ""}`;
      const editor = canEdit ? `
        <div class="audit-custom-wrap" ${auditCustomText.has(idx) ? "" : "hidden"}>
          <input type="text" class="audit-custom-input" data-audit-custom-idx="${idx}" value="${escapeHtml(currentNew)}" placeholder="Escribe exactamente cómo quieres que diga…" />
        </div>` : "";
      if (!auditIsAutoFix(item)) {
        return `
          <div class="audit-item audit-alert">
            <div class="audit-item-head">
              ${auditTextHeadHtml(item)}<span class="audit-tag is-alert">Revisar a mano</span>
              ${actions ? `<div class="audit-text-actions">${actions}</div>` : ""}
            </div>
            <p class="audit-msg">${escapeHtml(message)}</p>
            ${oldText !== null ? `<p class="audit-diff"><span class="audit-old">${escapeHtml(oldText)}</span></p>` : ""}
            ${editor}
          </div>`;
      }
      const checked = auditSelected.has(idx) ? "checked" : "";
      return `
        <label class="audit-item audit-fix">
          <input type="checkbox" class="audit-check" data-audit-idx="${idx}" ${checked} aria-label="Aplicar corrección de texto" />
          <div class="audit-item-main">
            <div class="audit-item-head">
              ${auditTextHeadHtml(item)}<span class="audit-tag">Se corrige solo</span>
              ${actions ? `<div class="audit-text-actions">${actions}</div>` : ""}
            </div>
            <p class="audit-msg">${escapeHtml(message)}</p>
            <p class="audit-diff"><span class="audit-old">${escapeHtml(oldText ?? "")}</span><span class="audit-arrow">→</span><span class="audit-new">${escapeHtml(newText ?? "")}</span></p>
            ${editor}
          </div>
        </label>`;
    });
    return `${dictionaryBar}${autoCount ? auditBulkBarHtml() : ""}<div class="audit-list">${items.join("")}</div>`;
  }

  function renderAuditDiff(report) {
    const missing = Array.isArray(report.missing_in_cards) ? report.missing_in_cards : [];
    const extra = Array.isArray(report.extra_in_cards) ? report.extra_in_cards : [];
    if (!missing.length && !extra.length) {
      return `<div class="audit-empty">La hoja y la carta coinciden: no falta ni sobra ningún platillo.</div>`;
    }
    const missingHtml = missing.length
      ? missing.map((item) => {
          const matches = auditMatches(item);
          const ctx = auditItemContext(item);
          const where = [ctx.tpl, auditPick(item, ["section", "menu_type", "menu", "seccion"])]
            .filter(Boolean).join(" · ");
          const probable = matches.length
            ? `<p class="audit-probable">Puede estar aquí: ${escapeHtml(matches.join(" · "))}</p>`
            : "";
          return `<div class="audit-item${matches.length ? " is-probable" : ""}">
            <div class="audit-item-head"><span class="audit-name">${escapeHtml(auditItemName(item))}</span>${where ? `<span class="audit-page">${escapeHtml(where)}</span>` : ""}</div>
            ${probable}
          </div>`;
        }).join("")
      : `<p class="audit-hint">Nada falta en la carta.</p>`;
    const extraHtml = extra.length
      ? extra.map((item, idx) => `<div class="audit-item">
            <div class="audit-item-head"><span class="audit-name">${escapeHtml(auditItemName(item))}</span><span class="audit-page">${escapeHtml(auditContextLine(item))}</span>${auditJumpButton("diff", idx, item)}</div>
          </div>`).join("")
      : `<p class="audit-hint">Nada sobra en la carta.</p>`;
    return `
      <div class="audit-block">
        <h3 class="audit-block-title">En el Excel pero no en la carta</h3>
        <div class="audit-list">${missingHtml}</div>
      </div>
      <div class="audit-block">
        <h3 class="audit-block-title">En la carta pero no en el Excel</h3>
        <div class="audit-list">${extraHtml}</div>
      </div>`;
  }

  function renderAuditPrices(report) {
    const risks = Array.isArray(report.price_risks) ? report.price_risks : [];
    if (!risks.length) {
      return `<div class="audit-empty">Ningún precio necesita revisión. Todo cuadra con tu hoja.</div>`;
    }
    const rows = risks.map((item, idx) => {
      const current = auditPick(item, ["current_price", "card_price", "in_card_price",
        "price_in_card", "old_price"]);
      const next = auditPick(item, ["new_price", "sheet_price", "excel_price",
        "spreadsheet_price", "price"]);
      const reason = auditPick(item, ["reason", "message", "issue", "note", "motivo"]);
      return `<div class="audit-item">
        <div class="audit-item-head">
          <span class="audit-name">${escapeHtml(auditItemName(item))}</span>
          <span class="audit-page">${escapeHtml(auditPageLabel(item))}</span>
          ${auditJumpButton("price", idx, item)}
        </div>
        <div class="audit-price-row">
          <span>En la carta: <strong>${escapeHtml(formatMoney(current))}</strong></span>
          <span class="audit-arrow">→</span>
          <span>En tu Excel: <strong>${escapeHtml(formatMoney(next))}</strong></span>
        </div>
        ${reason ? `<p class="audit-msg">${escapeHtml(reason)}</p>` : ""}
      </div>`;
    }).join("");
    return `<div class="audit-list">${rows}</div>`;
  }

  function dishKey(item, idx) {
    if (item && item.id !== undefined && item.id !== null && item.id !== "") {
      return String(item.id);
    }
    return [item.template_id ?? "", item.page ?? "", item.ordinal ?? "",
      item.layer_index ?? idx].join(":");
  }

  function dishTagLabel(mode) {
    if (mode === "mvc_list") return "Lista · quita renglón y precio";
    return state.dishRemovalReflow
      ? "Bloque · oculta y sube columna"
      : "Bloque · solo oculta";
  }

  function renderAuditRemovals() {
    const dishes = Array.isArray(state.removableDishes) ? state.removableDishes : [];
    if (!dishes.length) {
      const hint = state.removableDishesHint
        || "No encontramos platillos para quitar en estas cartas.";
      return `<div class="audit-empty">${escapeHtml(hint)}</div>`;
    }
    const groups = new Map();
    dishes.forEach((item, idx) => {
      const key = `${item.template_name || "Carta"}||${item.page ?? ""}`;
      if (!groups.has(key)) {
        groups.set(key, {
          title: item.template_name || "Carta",
          page: item.page,
          items: [],
        });
      }
      groups.get(key).items.push({ item, idx });
    });
    const blocks = Array.from(groups.values()).map((group) => {
      const rows = group.items.map(({ item, idx }) => {
        const key = dishKey(item, idx);
        const checked = dishRemovalSelected.has(key) ? "checked" : "";
        const pageText = group.page !== null && group.page !== undefined && group.page !== ""
          ? `Página ${escapeHtml(group.page)}` : "Página única";
        const price = item.price_text ? ` · ${escapeHtml(item.price_text)}` : "";
        const search = escapeHtml(`${item.dish_name || ""} ${item.price_text || ""} ${pageText}`.toLowerCase());
        return `
          <label class="audit-item audit-fix audit-dish-row" data-dish-search="${search}">
            <input type="checkbox" class="audit-check" data-dish-key="${escapeHtml(key)}" ${checked} />
            <div class="audit-item-main">
              <div class="audit-item-head">
                <span class="audit-name">${escapeHtml(item.dish_name || "Platillo")}</span>
                <span class="audit-page">${pageText}${price}</span>
              </div>
              <p class="audit-msg"><span class="audit-tag" data-dish-tag data-dish-mode="${escapeHtml(item.mode || "")}">${escapeHtml(dishTagLabel(item.mode))}</span></p>
            </div>
          </label>`;
      }).join("");
      const title = group.page !== null && group.page !== undefined && group.page !== ""
        ? `${group.title} · Página ${group.page}` : group.title;
      return `
        <div class="audit-block">
          <h3 class="audit-block-title">${escapeHtml(title)}</h3>
          <div class="audit-list">${rows}</div>
        </div>`;
    }).join("");
    return `
      <div class="audit-dish-toolbar">
        <input type="search" class="audit-dish-filter" data-dish-filter placeholder="Filtrar platillo..." />
        <label class="audit-dish-reflow">
          <input type="checkbox" data-dish-reflow ${state.dishRemovalReflow ? "checked" : ""} />
          <span>En cartas MVP, subir los demás platillos automáticamente</span>
        </label>
      </div>
      <div class="audit-bulk-bar">
        <button type="button" class="audit-bulk-btn" data-audit-bulk="select-dish">Seleccionar todos</button>
        <button type="button" class="audit-bulk-btn" data-audit-bulk="clear-dish">Deseleccionar todos</button>
      </div>
      <div class="audit-dish-groups">${blocks}</div>`;
  }

  function syncAuditSaveButtonVisibility() {
    const btn = $("btnAuditSave");
    if (btn) btn.hidden = auditTab === "excel_sync";
  }

  function renderAudit() {
    const body = $("auditBody");
    if (!body) return;
    document.querySelectorAll("[data-audit-tab]").forEach((btn) => {
      btn.classList.toggle("is-active", btn.dataset.auditTab === auditTab);
    });
    if (typeof syncAuditSaveButtonVisibility === "function") syncAuditSaveButtonVisibility();
    const report = state.lastAuditReport;
    if (auditTab === "excel_sync") {
      body.innerHTML = renderExcelSync();
    } else if (!report) {
      body.innerHTML = `<div class="audit-empty">Todavía no hay una revisión. Pulsa "Volver a revisar".</div>`;
    } else if (report.ok === false) {
      body.innerHTML = `<div class="audit-empty">${escapeHtml(report.error || "No se pudo revisar la carta.")}</div>`;
    } else if (auditTab === "diff") {
      body.innerHTML = renderAuditDiff(report);
    } else if (auditTab === "price") {
      body.innerHTML = renderAuditPrices(report);
    } else if (auditTab === "remove") {
      body.innerHTML = renderAuditRemovals();
    } else {
      body.innerHTML = renderAuditText(report);
    }
    syncAuditFixCount();
    renderAuditBadges();
  }

  async function runAudit() {
    const seq = ++auditRunSeq;
    auditSelected = new Set();
    auditCustomText = new Map();
    state.lastAuditReport = null;
    const body = $("auditBody");
    if (body) body.innerHTML = `<div class="audit-empty">Revisando la carta… esto puede tardar unos segundos.</div>`;
    renderAuditBadges();
    const brandCode = state.activeBrand ? state.activeBrand.code : null;
    const categoryCode = state.activeCategory ? state.activeCategory.code : null;
    if (!brandCode) {
      state.removableDishes = [];
      state.removableDishesHint = "";
      state.lastAuditReport = { ok: false, error: "Primero abre una marca para poder revisarla." };
      renderAudit();
      return;
    }
    const dishPromise = loadRemovableDishes(brandCode);
    const res = await api("run_card_audit", brandCode, categoryCode, null);
    if (seq !== auditRunSeq) return;
    // Si la marca/sucursal/menú cambió mientras revisaba, se repite con el
    // contexto nuevo en vez de pintar hallazgos de la carta anterior.
    const contextStillCurrent = Boolean(state.activeBrand)
      && state.activeBrand.code === brandCode
      && (state.activeCategory ? state.activeCategory.code : null) === categoryCode;
    if (!contextStillCurrent) {
      runAudit();
      return;
    }
    state.lastAuditReport = res || { ok: false, error: "No se pudo revisar la carta." };
    const issues = Array.isArray(state.lastAuditReport.text_issues)
      ? state.lastAuditReport.text_issues : [];
    issues.forEach((item, idx) => {
      if (!auditIsAutoFix(item)) return;
      // missing_period es heurística: queda a mano para no meter puntos en
      // subtítulos o encabezados por accidente. Los typos sí se marcan solos.
      const kind = String(auditPick(item, ["kind", "tipo"]) || "").toLowerCase();
      if (kind === "missing_period") return;
      auditSelected.add(idx);
    });
    await dishPromise;
    if (seq !== auditRunSeq) return;
    renderAudit();
  }

  async function loadRemovableDishes(brandCode) {
    const seq = nextPanelSeq("removable");
    let dishRes = null;
    try {
      dishRes = await api("list_removable_dishes", brandCode, null);
    } catch (_e) {
      dishRes = null;
    }
    if (!isPanelSeqCurrent("removable", seq)) return;
    if (dishRes && dishRes.ok !== false && Array.isArray(dishRes.dishes)) {
      state.removableDishes = dishRes.dishes;
      state.removableDishesHint = dishRes.hint || "";
    } else {
      state.removableDishes = [];
      state.removableDishesHint = (dishRes && dishRes.error)
        || "No se pudieron leer los platillos para quitar.";
    }
    const approvedIds = new Set(state.approvedDishRemovals
      .map((entry) => (entry && entry.id !== undefined && entry.id !== null) ? String(entry.id) : null)
      .filter(Boolean));
    dishRemovalSelected = new Set();
    state.removableDishes.forEach((item, idx) => {
      const key = dishKey(item, idx);
      if (approvedIds.has(key)) dishRemovalSelected.add(key);
    });
  }

  const AUDIT_KIND_LABELS = {
    double_space: "Doble espacio",
    typo: "Error de dedo",
    space_before_punct: "Espacio antes del signo",
    unit_glued: "Unidad pegada",
    missing_period: "Falta punto",
    placeholder_text: "Texto de relleno",
  };

  function auditHighlightText(item) {
    const raw = String(auditPick(item, ["old", "excerpt"]) || "").replace(/\s+/g, " ").trim();
    if (!raw) return "texto marcado";
    return raw.length > 36 ? `${raw.slice(0, 36)}…` : raw;
  }

  // Fragmento exacto del error dentro de #auditWalkSummary. Los espacios dobles
  // se muestran como · · para que se vean aunque el fondo del mark sea tenue.
  function auditExcerptMarkHtml(item) {
    const excerpt = String(auditPick(item, ["excerpt"]) || "").trim();
    if (!excerpt) return "";
    const kind = String(auditPick(item, ["kind"]) || "");
    const old = String(auditPick(item, ["old"]) || "");
    let range = null;
    const explicitStart = auditPick(item, ["excerpt_start"]);
    const explicitEnd = auditPick(item, ["excerpt_end"]);
    if (explicitStart !== null && explicitEnd !== null) {
      const s = Number(explicitStart);
      const e = Number(explicitEnd);
      if (Number.isFinite(s) && Number.isFinite(e) && s >= 0 && e > s && e <= excerpt.length) {
        range = [s, e];
      }
    }
    if (!range && old) {
      const at = excerpt.indexOf(old);
      if (at >= 0) range = [at, at + old.length];
    }
    if (!range) {
      const s = Number(auditPick(item, ["start"]));
      const e = Number(auditPick(item, ["end"]));
      if (Number.isFinite(s) && Number.isFinite(e) && s >= 0 && e > s && e <= excerpt.length) {
        range = [s, e];
      }
    }
    if (!range) {
      return kind === "double_space"
        ? `${escapeHtml(excerpt)} <mark class="audit-excerpt-mark">· ·</mark>`
        : escapeHtml(excerpt);
    }
    let inside = excerpt.slice(range[0], range[1]);
    if (kind === "double_space") inside = inside.replace(/ /g, "·");
    return `${escapeHtml(excerpt.slice(0, range[0]))}<mark class="audit-excerpt-mark">${escapeHtml(inside)}</mark>${escapeHtml(excerpt.slice(range[1]))}`;
  }

  function clearAuditHighlight() {
    const layer = $("auditHighlight");
    if (!layer) return;
    layer.innerHTML = "";
    layer.classList.remove("is-visible");
  }

  function focusAuditHighlight(item) {
    const layer = $("auditHighlight");
    if (!layer || !item) return;
    layer.innerHTML = "";
    const box = item.box;
    const x = Number(box && box.x);
    const y = Number(box && box.y);
    const w = Number(box && box.w);
    const h = Number(box && box.h);
    if (![x, y, w, h].every(Number.isFinite) || w <= 0 || h <= 0) {
      layer.classList.remove("is-visible");
      return;
    }
    // 0.6 % de aire: el marco rodea el texto sin taparlo.
    const pad = 0.006;
    const left = Math.max(0, x - pad);
    const top = Math.max(0, y - pad);
    const right = Math.min(1, x + w + pad);
    const bottom = Math.min(1, y + h + pad);
    const paint = document.createElement("div");
    paint.className = "audit-highlight-box";
    paint.style.left = `${left * 100}%`;
    paint.style.top = `${top * 100}%`;
    paint.style.width = `${Math.min(100 - left * 100, Math.max(0.8, (right - left) * 100))}%`;
    paint.style.height = `${Math.min(100 - top * 100, Math.max(0.8, (bottom - top) * 100))}%`;
    if (y < 0.12) paint.classList.add("is-label-inside");
    if (x > 0.62) paint.classList.add("is-label-right");
    const label = document.createElement("span");
    label.className = "audit-highlight-label";
    label.textContent = `${AUDIT_KIND_LABELS[String(auditPick(item, ["kind"]) || "")] || "Revisar"}: ${auditHighlightText(item)}`;
    paint.appendChild(label);
    layer.appendChild(paint);
    layer.classList.add("is-visible");

    // Acerca y centra la hoja sobre el error para que se vea al instante.
    const paper = $("specimenPaper");
    const paperW = paper ? paper.offsetWidth : 0;
    const paperH = paper ? paper.offsetHeight : 0;
    if (paperW > 0 && paperH > 0) {
      if (state.zoom < 1.35) state.zoom = 1.35;
      state.panX = -state.zoom * (x + w / 2 - 0.5) * paperW;
      state.panY = -state.zoom * (y + h / 2 - 0.5) * paperH;
      applyZoomTransform();
    }
  }

  function renderAuditWalkBar(entry, position, total) {
    const bar = $("auditWalkBar");
    if (!bar || !entry) return;
    const counter = $("auditWalkCounter");
    const summary = $("auditWalkSummary");
    const pageLabel = state.activePage && (state.activePage.name || `Pag ${state.activePage.page_num || state.activePage.index}`)
      || auditPageLabel(entry.item);
    const message = auditWalkSummary(state.auditWalk.tab, entry.item);
    const excerptHtml = auditExcerptMarkHtml(entry.item);
    if (counter) counter.textContent = `Error ${position} de ${total} (en esta hoja)`;
    if (summary) {
      summary.innerHTML = `${escapeHtml(pageLabel)} · ${escapeHtml(message)}${excerptHtml ? ` · <span class="audit-walk-excerpt">${excerptHtml}</span>` : ""}`;
      summary.title = `${pageLabel} · ${message} · ${String(auditPick(entry.item, ["excerpt"]) || "")}`;
    }
    const prev = $("btnAuditWalkPrev");
    const next = $("btnAuditWalkNext");
    if (prev) prev.disabled = position <= 1;
    if (next) next.disabled = position >= total;
    bar.hidden = false;
  }

  async function openAuditWalkAt(tab, idx) {
    const nextTab = AUDIT_TAB_KEYS.includes(tab) ? tab : "text";
    const entry = auditWalkEntries(nextTab).find((candidate) => candidate.idx === Number(idx));
    if (!entry) return;
    invalidateContextPanels();
    const seq = nextPanelSeq("auditWalk");
    let targetPage = auditPageForItem(entry.item);
    if (!targetPage) {
      // El hallazgo puede vivir en otra carta (plantilla) o menú: cambia el
      // contexto igual que el salto desde la hoja y vuelve a buscar la página.
      const tplId = auditPick(entry.item, ["template_id", "templateId", "tpl_id"]);
      const tpl = tplId !== null && tplId !== ""
        ? (state.templates || []).find((t) => String(t.id) === String(tplId))
        : null;
      if (tpl) {
        let contextChanged = false;
        const targetCat = tpl.variant_id !== null && tpl.variant_id !== undefined
          ? state.categories.find((cat) => String(cat.id) === String(tpl.variant_id))
          : null;
        if (targetCat && (!state.activeCategory || String(state.activeCategory.id) !== String(targetCat.id))) {
          state.activeCategory = targetCat;
          renderCategoryPills();
          if ($("expCategorySelect")) $("expCategorySelect").value = targetCat.code;
          contextChanged = true;
        }
        const targetMenu = String(tpl.menu_type || "").toLowerCase();
        if (targetMenu && targetMenu !== String(state.activeMenu || "").toLowerCase()) {
          const menu = state.menus.find((item) => String(item).toLowerCase() === targetMenu);
          state.activeMenu = menu || tpl.menu_type;
          if (!menu) state.menus = sortMenus([...state.menus, state.activeMenu]);
          renderMenuPills(true);
          contextChanged = true;
        }
        if (contextChanged) await refreshActiveContext({ skipRender: true });
        if (!isPanelSeqCurrent("auditWalk", seq)) return;
        targetPage = auditPageForItem(entry.item);
      }
    }
    if (!targetPage) {
      const tplId = auditPick(entry.item, ["template_id", "templateId", "tpl_id"]);
      const tpl = tplId !== null && tplId !== ""
        ? (state.templates || []).find((t) => String(t.id) === String(tplId))
        : null;
      const tplName = auditPick(entry.item, ["template_name", "card_name"])
        || (tpl && (tpl.name || tpl.display_name))
        || "la carta";
      const catName = state.activeCategory
        ? (state.activeCategory.name || state.activeCategory.code) : "";
      const menuName = state.activeMenu ? prettyMenu(state.activeMenu) : "";
      const where = [catName, menuName].filter(Boolean).join(" · ");
      toast(`No se encontró ${auditPageLabel(entry.item)} en «${tplName}»${where ? ` (${where})` : ""}. Revisa que la plantilla esté importada.`, true);
      return;
    }
    state.auditWalk = { tab: nextTab, idx: entry.idx };
    closeModal("auditModal");
    if (state.view === "sheet") await switchView("preview", { skipRender: true });
    clearLinkSelection();
    exitLinksMode();
    state.activePage = targetPage;
    state.activeTemplate = state.templates.find((tpl) => tpl.id === targetPage.template_id) || state.activeTemplate;
    renderPagePaginator();
    renderPreviewTable();
    await renderLiveProof();
    if (!isPanelSeqCurrent("auditWalk", seq)) return;
    focusAuditHighlight(entry.item);
    scheduleUiStateSave();
    const identity = auditPageIdentity(entry.item);
    const pageEntries = auditWalkEntries(nextTab).filter((candidate) => auditPageIdentity(candidate.item) === identity);
    const position = pageEntries.findIndex((candidate) => candidate.idx === entry.idx) + 1;
    renderAuditWalkBar(entry, position, pageEntries.length);
  }

  function stepAuditWalk(delta) {
    const walk = state.auditWalk;
    if (!walk) return;
    const entries = auditWalkEntries(walk.tab);
    const current = entries.find((entry) => entry.idx === walk.idx);
    if (!current) return;
    const identity = auditPageIdentity(current.item);
    const pageEntries = entries.filter((entry) => auditPageIdentity(entry.item) === identity);
    const position = pageEntries.findIndex((entry) => entry.idx === walk.idx);
    const next = pageEntries[position + delta];
    if (next) openAuditWalkAt(walk.tab, next.idx);
  }

  function returnToAuditModal() {
    const walk = state.auditWalk;
    closeAuditWalkBar();
    if (walk) auditTab = AUDIT_TAB_KEYS.includes(walk.tab) ? walk.tab : "text";
    openModal("auditModal");
    renderAudit();
  }

  function closeAuditWalkBar() {
    const bar = $("auditWalkBar");
    if (bar) bar.hidden = true;
    if (typeof clearAuditHighlight === "function") clearAuditHighlight();
    state.auditWalk = null;
  }

  function openAuditModal() {
    closeAuditWalkBar();
    auditTab = "text";
    openModal("auditModal");
    runAudit();
  }

  function selectAuditTab(tab) {
    auditTab = AUDIT_TAB_KEYS.includes(tab) ? tab : "text";
    renderAudit();
  }

  async function onAuditActionClick(e) {
    const dictRemove = e.target.closest("[data-audit-dict-remove]");
    if (dictRemove) {
      e.preventDefault();
      const word = dictRemove.dataset.auditDictRemove || "";
      const brandCode = state.activeBrand ? state.activeBrand.code : null;
      if (!brandCode || !word) return;
      const res = await api("remove_brand_dictionary_word", brandCode, word);
      if (res && res.ok) {
        toast(`«${word}» quitada del diccionario de la marca`);
        runAudit();
      } else {
        toast((res && res.error) || "No se pudo quitar la palabra del diccionario", true);
      }
      return;
    }
    const dictAdd = e.target.closest("[data-audit-dict-word]");
    if (dictAdd) {
      e.preventDefault();
      const word = dictAdd.dataset.auditDictWord || "";
      const brandCode = state.activeBrand ? state.activeBrand.code : null;
      if (!brandCode || !word) return;
      const res = await api("add_brand_dictionary_word", brandCode, word);
      if (res && res.ok) {
        const report = state.lastAuditReport || {};
        const issues = Array.isArray(report.text_issues) ? report.text_issues : [];
        issues.forEach((item, idx) => {
          if (auditDictWordOf(item).toLowerCase() === word.trim().toLowerCase()) {
            auditSelected.delete(idx);
            auditCustomText.delete(idx);
          }
        });
        if (Array.isArray(state.approvedTextFixes)) {
          state.approvedTextFixes = state.approvedTextFixes.filter(
            (fix) => auditDictWordOf(fix).toLowerCase() !== word.trim().toLowerCase()
          );
        }
        syncExportTextFixesNote();
        renderAuditBadges();
        toast(`«${word}» agregada al diccionario de la marca`);
        runAudit();
      } else {
        toast((res && res.error) || "No se pudo guardar la palabra en el diccionario", true);
      }
      return;
    }
    const bulk = e.target.closest("[data-audit-bulk]");
    if (bulk) {
      e.preventDefault();
      const action = bulk.dataset.auditBulk || "";
      if (action === "select-text" || action === "clear-text") {
        const report = state.lastAuditReport || {};
        const issues = Array.isArray(report.text_issues) ? report.text_issues : [];
        issues.forEach((item, idx) => {
          if (action === "select-text" && auditIsAutoFix(item)) auditSelected.add(idx);
          else auditSelected.delete(idx);
        });
        renderAudit();
        return;
      }
      if (action === "select-dish" || action === "clear-dish") {
        if (action === "clear-dish") {
          dishRemovalSelected = new Set();
        } else {
          (state.removableDishes || []).forEach((item, idx) => {
            dishRemovalSelected.add(dishKey(item, idx));
          });
        }
        renderAudit();
        return;
      }
      return;
    }
    const jump = e.target.closest("[data-audit-jump-tab]");
    if (jump) {
      e.preventDefault();
      openAuditWalkAt(jump.dataset.auditJumpTab, jump.dataset.auditJumpIdx);
      return;
    }
    const edit = e.target.closest("[data-audit-edit-idx]");
    if (edit) {
      e.preventDefault();
      const body = $("auditBody");
      const input = body && body.querySelector(`[data-audit-custom-idx="${edit.dataset.auditEditIdx}"]`);
      if (input) {
        const wrap = input.closest(".audit-custom-wrap");
        if (wrap) wrap.hidden = false;
        input.focus();
      }
      return;
    }
    if (e.target.closest(".audit-custom-input")) e.preventDefault();
  }

  function onAuditBodyChange(e) {
    const sheetCheck = e.target.closest("[data-esync-sheet]");
    if (sheetCheck) {
      const es = ensureExcelSync();
      const idx = Number(sheetCheck.dataset.esyncSheet);
      if (es.sheets[idx]) {
        es.sheets[idx].checked = Boolean(sheetCheck.checked);
        const chip = sheetCheck.closest(".esync-sheet-chip");
        if (chip) chip.classList.toggle("is-on", Boolean(sheetCheck.checked));
      }
      return;
    }
    const sheetMenu = e.target.closest("[data-esync-sheet-menu]");
    if (sheetMenu) {
      const es = ensureExcelSync();
      const idx = Number(sheetMenu.dataset.esyncSheetMenu);
      if (es.sheets[idx]) es.sheets[idx].menu_type = sheetMenu.value;
      return;
    }
    const priceToggle = e.target.closest("[data-esync-price]");
    if (priceToggle) {
      const es = ensureExcelSync();
      es.priceUpdate = Boolean(priceToggle.checked);
      renderAudit();
      return;
    }
    const outlierCheck = e.target.closest("[data-esync-outlier-confirm]");
    if (outlierCheck) {
      const es = ensureExcelSync();
      const pid = String(outlierCheck.dataset.esyncOutlierConfirm);
      if (outlierCheck.checked) es.confirmedOutliers.add(pid);
      else es.confirmedOutliers.delete(pid);
      renderAudit();
      return;
    }
    const ambiguousSelect = e.target.closest("[data-esync-ambiguous]");
    if (ambiguousSelect) {
      const es = ensureExcelSync();
      const key = String(ambiguousSelect.dataset.esyncAmbiguous);
      if (ambiguousSelect.value) es.ambiguousResolutions.set(key, ambiguousSelect.value);
      else es.ambiguousResolutions.delete(key);
      renderAudit();
      return;
    }
    const addPage = e.target.closest("[data-esync-add-page]");
    if (addPage) {
      const es = ensureExcelSync();
      const cfg = es.additions.get(addPage.dataset.esyncAddPage);
      if (cfg) cfg.pageIndex = Number(addPage.value);
      return;
    }
    const reflow = e.target.closest("[data-dish-reflow]");
    if (reflow) {
      state.dishRemovalReflow = Boolean(reflow.checked);
      document.querySelectorAll("[data-dish-tag]").forEach((tag) => {
        tag.textContent = dishTagLabel(tag.dataset.dishMode);
      });
      return;
    }
    const dishCheck = e.target.closest("[data-dish-key]");
    if (dishCheck) {
      const key = dishCheck.dataset.dishKey;
      if (dishCheck.checked) dishRemovalSelected.add(key);
      else dishRemovalSelected.delete(key);
      syncAuditFixCount();
      return;
    }
    const check = e.target.closest("[data-audit-idx]");
    if (!check) return;
    const idx = Number(check.dataset.auditIdx);
    if (check.checked) auditSelected.add(idx);
    else auditSelected.delete(idx);
    syncAuditFixCount();
  }

  function onAuditBodyInput(e) {
    const customInput = e.target.closest("[data-audit-custom-idx]");
    if (customInput) {
      const idx = Number(customInput.dataset.auditCustomIdx);
      const report = state.lastAuditReport;
      const issues = report && Array.isArray(report.text_issues) ? report.text_issues : [];
      const item = issues[idx];
      if (!item) return;
      const oldText = auditPick(item, ["old", "before", "original", "current", "texto_actual"]);
      auditCustomText.set(idx, customInput.value);
      if (customInput.value && customInput.value !== oldText) {
        auditSelected.add(idx);
        const check = document.querySelector(`[data-audit-idx="${idx}"]`);
        if (check) check.checked = true;
      }
      syncAuditFixCount();
      return;
    }
    const addDesc = e.target.closest("[data-esync-add-desc]");
    if (addDesc) {
      const es = ensureExcelSync();
      const cfg = es.additions.get(addDesc.dataset.esyncAddDesc);
      if (cfg) cfg.description = addDesc.value;
      return;
    }
    const filter = e.target.closest("[data-dish-filter]");
    if (!filter) return;
    const q = filter.value.trim().toLowerCase();
    document.querySelectorAll(".audit-dish-row").forEach((row) => {
      const text = row.dataset.dishSearch || "";
      row.hidden = Boolean(q) && !text.includes(q);
    });
  }

  async function saveAuditFixes() {
    if (auditTab === "excel_sync") {
      toast("En esta pestaña usa el botón 'Aplicar mis decisiones'.");
      return;
    }
    const report = state.lastAuditReport;
    const issues = report && Array.isArray(report.text_issues) ? report.text_issues : [];
    const picked = [];
    issues.forEach((item, idx) => {
      const oldText = auditPick(item, ["old", "before", "original", "current", "texto_actual"]);
      const customChanged = auditCustomText.has(idx) && auditCustomText.get(idx) !== oldText;
      if (auditSelected.has(idx) && (auditIsAutoFix(item) || customChanged)) {
        const fix = { ...item };
        if (auditCustomText.has(idx)) fix.new = auditCustomText.get(idx);
        picked.push(fix);
      }
    });
    state.approvedTextFixes = picked;
    const pickedDishes = [];
    (state.removableDishes || []).forEach((item, idx) => {
      if (dishRemovalSelected.has(dishKey(item, idx))) {
        pickedDishes.push({ ...item, reflow: state.dishRemovalReflow });
      }
    });
    state.approvedDishRemovals = pickedDishes;
    syncExportTextFixesNote();
    renderAuditBadges();
    try {
      const brandCode = state.activeBrand ? state.activeBrand.code : null;
      await api(
        "replace_pending_art_ops",
        state.approvedTextFixes.map((fix) => ({ ...fix })),
        state.approvedDishRemovals.map((item) => ({ ...item })),
        brandCode);
    } catch (_e) {
      // La lista local sigue visible; se reintenta al guardar de nuevo.
    }
    closeModal("auditModal");
    const parts = [];
    if (picked.length) parts.push(`${picked.length} ${picked.length === 1 ? "corrección de texto" : "correcciones de texto"}`);
    if (pickedDishes.length) {
      parts.push(`${pickedDishes.length} ${pickedDishes.length === 1 ? "platillo" : "platillos"} a quitar`);
    }
    toast(parts.length
      ? `${parts.join(" y ")} ${parts.length === 1 ? "guardado" : "guardados"} para la próxima exportación`
      : "No hay cambios seleccionados");
  }

  async function runExport() {
    if (state.isExporting) return;
    const wantJpg = $("expFmtJpg").checked;
    const wantPdf = $("expFmtPdf").checked;
    const wantTif = $("expFmtTif").checked;
    if (!wantJpg && !wantPdf && !wantTif) {
      toast("Selecciona al menos un formato (JPG, PDF o TIF)", true);
      return;
    }
    if (state.demoMode && state.license && state.license.required && !state.license.active && wantTif) {
      toast("El archivo editable requiere licencia activa. Desmarca TIF editable o activa tu clave.", true);
      openLicenseModal(true);
      return;
    }
    if (unresolvedSpellingCount() > 0 && !$("expConfirmSpelling").checked) {
      toast("Confirma la exportación con avisos de ortografía o corrige las palabras marcadas.", true);
      return;
    }
    const missingFonts = Array.isArray(state.lastPreflightMissingFonts)
      ? state.lastPreflightMissingFonts.filter(Boolean)
      : [];
    const allowFallbackJpg = Boolean($("chkAllowFontFallbackJpg") && $("chkAllowFontFallbackJpg").checked);
    const allowFallbackHere = allowFallbackJpg && wantJpg && !wantPdf && !wantTif;
    const wantsPrint = wantPdf || wantTif;
    const forceMissingFonts = Boolean($("expConfirmMissingFonts") && $("expConfirmMissingFonts").checked);
    if (missingFonts.length > 0 && wantsPrint && !forceMissingFonts) {
      toast("Confirma que entiendes el riesgo de exportar sin las fuentes, o instálalas con Reemplazar fuentes.", true);
      return;
    }
    if (missingFonts.length > 0 && !wantsPrint && !allowFallbackHere) {
      toast(
        `Exportación bloqueada: falta instalar ${missingFonts.join(", ")} en Windows (sin ella el texto puede desbordarse y cortar precios). Instálala o usa "Reemplazar fuentes...".`,
        true
      );
      return;
    }

    const { scope, catCode, icc, templateIds, pageSlugs } = resolveExportTargets();
    const includeXlsx = Boolean($("expIncludeChangesXlsx") && $("expIncludeChangesXlsx").checked);
    const organizeByMenu = Boolean($("expOrganizeByMenu") && $("expOrganizeByMenu").checked);
    const flatOutput = Boolean($("expFlatOutput") && $("expFlatOutput").checked);
    const oddEvenMode = ($("expOddEvenMode") && $("expOddEvenMode").value) || "default";
    const perPagePdf = Boolean($("expPerPagePdf") && $("expPerPagePdf").checked);
    const bleedMm = Math.max(0, Math.min(15, parseFloat($("expBleedMm")?.value || "0") || 0));
    const formatCount = [wantJpg, wantPdf, wantTif].filter(Boolean).length;
    const pagesInScope = pageSlugs
      ? pageSlugs.length
      : (scope === "all_menus" ? Infinity : (state.pages.length || 0));
    // 1 PDF por página con varias páginas = muchos archivos: pide carpeta, no "Guardar como".
    const multiPagePdf = wantPdf && perPagePdf && pagesInScope > 1;
    const singleFile = !multiPagePdf && pagesInScope === 1 && formatCount === 1
      && !includeXlsx && !organizeByMenu && oddEvenMode === "default";
    const baseName = sanitizeFileBase(
      ($("expBaseName") && $("expBaseName").value) || suggestExportBaseName());
    const singleExt = wantPdf ? "pdf" : (wantTif ? "tif" : "jpg");

    // Guardar como… para un archivo; carpeta + nombre base para varios.
    let chosenOutputDir = null;
    let chosenOutputFile = null;
    let customFilename = null;
    let openFolder = true;
    if (singleFile) {
      const pickedFile = await withNativePicker("pick_save_export_file", `${baseName}.${singleExt}`, singleExt);
      if (pickedFile && pickedFile.ok && pickedFile.path) {
        chosenOutputFile = pickedFile.path;
        openFolder = false;
      } else {
        const errMsg = String((pickedFile && pickedFile.error) || "").toLowerCase();
        if (errMsg.includes("cancel")) {
          toast("Exportación cancelada");
          return;
        }
      }
    } else {
      const picked = await withNativePicker("pick_folder");
      if (picked && picked.ok && picked.path) {
        chosenOutputDir = picked.path;
        customFilename = baseName;
      } else {
        const errMsg = String((picked && picked.error) || "").toLowerCase();
        if (errMsg.includes("cancel")) {
          toast("Exportación cancelada");
          return;
        }
      }
    }

    let exportProgressTimer = null;
    setExportBusy(true);
    try {
      $("exportProgressBox").hidden = false;
      $("exportResultBox").hidden = true;
      $("exportProgressFill").style.width = "5%";
      $("exportProgressText").textContent = "Preparando exportación…";
      const btnCancelExport = $("btnCancelExport");
      if (btnCancelExport) {
        btnCancelExport.hidden = false;
        btnCancelExport.disabled = false;
      }
      let progressTicking = false;
      exportProgressTimer = setInterval(async () => {
        if (progressTicking) return;
        progressTicking = true;
        try {
          const p = await api("get_export_progress");
          if (!p || p.ok === false) return;
          const rawPct = Number(p.pct ?? p.percent ?? p.progress_pct ?? p.progress);
          const pct = Number.isFinite(rawPct) ? Math.min(99, Math.max(5, rawPct)) : 5;
          $("exportProgressFill").style.width = `${pct}%`;
          $("exportProgressText").textContent = p.message || "Exportando…";
        } catch (_e) {
          // La exportación sigue su curso aunque falle una lectura de avance.
        } finally {
          progressTicking = false;
        }
      }, 350);

      const formatsPayload = {
        jpg: wantJpg,
        pdf_cmyk: wantPdf,
        tif_editable: wantTif,
        include_changes_xlsx: includeXlsx,
        allow_font_fallback_jpg: Boolean($("chkAllowFontFallbackJpg") && $("chkAllowFontFallbackJpg").checked),
        force_missing_fonts: Boolean(forceMissingFonts && missingFonts.length > 0),
        organize_by_menu: organizeByMenu,
        odd_even_mode: oddEvenMode,
        bleed_mm: bleedMm,
        bleed_mode: $("expBleedMode")?.value || "extend",
        crop_marks: Boolean($("expCropMarks")?.checked),
        registration_marks: Boolean($("expRegMarks")?.checked),
        page_info: Boolean($("expPageInfo")?.checked),
        pdf_compression: $("expPdfCompression")?.value || "flate",
        per_page_pdf: perPagePdf,
        page_slugs: pageSlugs,
        output_dir: chosenOutputDir,
        output_file: chosenOutputFile,
        custom_filename: customFilename,
        open_folder: openFolder,
      };
      // P2: flat_output solo si el usuario lo pidió. Sin la clave, el
      // backend crea la subcarpeta con fecha/hora en la carpeta elegida
      // y sigue tratando "Guardar como" (un archivo) como destino exacto.
      if (flatOutput) formatsPayload.flat_output = true;
      if (state.demoMode && state.license && state.license.required && !state.license.active) {
        formatsPayload.demo_mode = true;
      }
      if (state.approvedTextFixes.length) {
        formatsPayload.text_fixes = state.approvedTextFixes.map((fix) => ({ ...fix }));
      }
      if (state.approvedDishRemovals.length) {
        formatsPayload.dish_removals = state.approvedDishRemovals.map((item) => ({ ...item }));
      }

      const res = await api(
        "export_formats",
        templateIds,
        catCode,
        formatsPayload,
        icc
      );

      const box = $("exportResultBox");
      box.hidden = false;
      if (res && res.cancelled) {
        $("exportProgressBox").hidden = true;
        $("exportProgressFill").style.width = "0%";
        box.innerHTML = `<strong>Exportación cancelada</strong><br/><span class="muted-note">No se modificaron archivos previos.</span>`;
        toast("Exportación cancelada");
      } else if (res && res.ok) {
        $("exportProgressFill").style.width = "100%";
        $("exportProgressText").textContent = `Completado en ${res.elapsed_s || 0}s`;
        const forcedFonts = res.font_fallback_forced
          ? ((Array.isArray(res.missing_fonts) && res.missing_fonts.length)
            ? res.missing_fonts : (state.lastPreflightMissingFonts || []))
          : [];
        const forcedNote = forcedFonts.length
          ? `<p class="export-result-risk">Exportado sin ${escapeHtml(forcedFonts.join(", "))}. Windows usó una fuente de respaldo: revisa que no se hayan cortado dígitos.</p>`
          : "";
        const saveWarnings = Array.isArray(res.warnings) ? res.warnings.filter(Boolean) : [];
        const warningsNote = saveWarnings.length
          ? `<ul class="export-result-warnings">${saveWarnings.map((warn) => `<li>${escapeHtml(warn)}</li>`).join("")}</ul>`
          : "";
        const printReadiness = res.print_readiness || null;
        let printBadge = "";
        if (printReadiness) {
          const failingPages = Array.isArray(printReadiness.failing_pages)
            ? printReadiness.failing_pages.filter((p) => p && p.issue)
            : [];
          if (printReadiness.tier === "print_ready") {
            const minDpi = Number(printReadiness.min_effective_dpi);
            const dpiNote = Number.isFinite(minDpi) && minDpi > 0
              ? ` · ${Math.round(minDpi)} DPI efectivos mínimos`
              : "";
            printBadge = `<p class="export-print-badge" style="margin:8px 0;padding:8px 10px;border:1px solid #2e7d46;border-radius:6px;background:rgba(46,125,70,.16)"><strong>Listo para imprenta</strong>${escapeHtml(dpiNote)}</p>`;
          } else {
            const failingDetail = failingPages
              .map((p) => escapeHtml(String(p.issue)))
              .join("<br/>");
            printBadge = `<p class="export-print-badge" style="margin:8px 0;padding:8px 10px;border:1px solid #b7791f;border-radius:6px;background:rgba(183,121,31,.18)"><strong>PDF solo para revisión</strong>${failingDetail ? `<br/>${failingDetail}` : ""}</p>`;
          }
        }
        box.innerHTML = `
          <strong>Exportación lista (${(res.files || []).length} ${(res.files || []).length === 1 ? "archivo" : "archivos"})</strong><br/>
          <span class="muted-note">${escapeHtml(res.out_dir || "")}</span>
          ${printBadge}
          ${forcedNote}
          ${warningsNote}
          ${res.out_dir ? `<div class="export-result-actions"><button type="button" id="btnOpenExportedDir" class="secondary-btn">Abrir carpeta</button></div>` : ""}
        `;
        const openBtn = $("btnOpenExportedDir");
        if (openBtn && res.out_dir) {
          openBtn.addEventListener("click", () => api("open_folder", res.out_dir));
        }
        toast(res.opened_folder ? "Exportación lista · Carpeta abierta" : "Exportación completada");
        // Solo se retiran las ops aplicadas en ESTA exportación (por op_id
        // o sincronizando con remaining_art_ops): las de otras plantillas
        // siguen pendientes. El respaldo clásico queda solo si el backend
        // no reporta la cola nueva.
        removeAppliedArtOps(res, templateIds);
        if (!Array.isArray(res.applied_art_op_ids)
            && !Array.isArray(res.remaining_art_ops)) {
          if (Array.isArray(res.text_fixes_applied) && res.text_fixes_applied.length > 0) {
            state.approvedTextFixes = [];
          }
          if (Number(res.dish_removals_applied) > 0) {
            state.approvedDishRemovals = [];
          }
        }
        syncExportTextFixesNote();
        renderAuditBadges();
      } else {
        $("exportProgressBox").hidden = true;
        $("exportProgressFill").style.width = "0%";
        box.innerHTML = `<strong style="color:var(--danger)">Error:</strong> ${escapeHtml((res && res.error) || "Fallo desconocido")}`;
        const exportErrors = Array.isArray(res && res.errors) ? res.errors : [];
        if (exportErrors.some((item) => /maestro no vinculado/i.test(String(item)))) {
          renderExportRelinkNotice((state.lastUnlinkedMasters || []).length || 1);
          toast("Falta ubicar los maestros. Usa «Ubicar carpeta de maestros…» y vuelve a exportar.", true);
        } else {
          toast((res && res.error) || "Error al exportar", true);
        }
      }
    } catch (err) {
      $("exportProgressBox").hidden = true;
      $("exportProgressFill").style.width = "0%";
      const box = $("exportResultBox");
      if (box) {
        box.hidden = false;
        box.innerHTML = `<strong style="color:var(--danger)">Error:</strong> No se pudo completar la exportación.`;
      }
      toast("No se pudo completar la exportación", true);
    } finally {
      if (exportProgressTimer) {
        clearInterval(exportProgressTimer);
        exportProgressTimer = null;
      }
      const btnCancelExportDone = $("btnCancelExport");
      if (btnCancelExportDone) btnCancelExportDone.hidden = true;
      setExportBusy(false);
      refreshExportGateAfterRun();
    }
    refreshExportPreflight();
  }

  async function openDoctorModal() {
    const seq = ++doctorSeq;
    openModal("doctorModal");
    loadSnapshotsList();
    const engineInfo = await api("get_render_engine_status");
    if (seq !== doctorSeq) return;
    if (engineInfo && engineInfo.ok !== false) syncRenderEngineUi(engineInfo.render_engine || engineInfo);
    $("doctorReportBox").textContent = "Ejecutando diagnóstico…";
    const res = await api("run_doctor");
    if (seq !== doctorSeq) return;
    if (!res.ok) {
      $("doctorReportBox").textContent = res.error || "No se pudo ejecutar el diagnóstico.";
      return;
    }
    const cacheRes = await api("get_cache_stats");
    if (seq !== doctorSeq) return;
    const cache = cacheRes && cacheRes.ok !== false ? cacheRes : {};
    const reclaimableMb = Number(cache.total_reclaimable_mb) || 0;
    let cacheText = "Limpio (0 MB)";
    if (reclaimableMb > 0.05) {
      const sizeText = reclaimableMb >= 1024
        ? `${(reclaimableMb / 1024).toFixed(2)} GB`
        : `${reclaimableMb.toFixed(1)} MB`;
      const orphanCount = Number(cache.orphan_compiled_count) || 0;
      const parts = [];
      if (orphanCount > 0) parts.push(`${orphanCount} ${orphanCount === 1 ? "carpeta vieja" : "carpetas viejas"}`);
      parts.push("caché 300 DPI");
      cacheText = `${sizeText} (${parts.join(" + ")})`;
    }
    const errs = res.errors || [];
    const warns = res.warnings || [];
    const checks = res.checks || [];
    const byName = (name) => checks.find((check) => check.name === name) || {};
    const disk = byName("disk_space");
    const fonts = byName("fonts");
    const db = byName("sqlite_db");
    const allClear = res.ok && !errs.length && !warns.length;
    const diskText = disk.free_gb !== undefined && disk.free_gb !== null
      ? `${Number(disk.free_gb).toFixed(1)} GB libres`
      : "Sin datos";
    const missingFonts = Array.isArray(fonts.missing) ? fonts.missing.length : 0;
    const fontsText = missingFonts
      ? `Faltan ${missingFonts} ${missingFonts === 1 ? "fuente" : "fuentes"}`
      : `Fuentes listas${fonts.installed_font_count ? ` (${fonts.installed_font_count} instaladas)` : ""}`;
    const linkedCards = Number(db.templates_linked) || 0;
    const missingCards = Number(db.templates_missing) || 0;
    const cardsText = missingCards
      ? `${linkedCards} vinculadas · ${missingCards} por ubicar`
      : `${linkedCards} vinculadas`;
    $("doctorReportBox").innerHTML = `
      <div class="doctor-summary-row"><span>Estado general</span><strong>${allClear ? "Todo funciona bien" : "Revisa las observaciones"}</strong></div>
      <div class="doctor-summary-row"><span>Espacio en disco</span><strong>${escapeHtml(diskText)}</strong></div>
      <div class="doctor-summary-row"><span>Fuentes</span><strong>${escapeHtml(fontsText)}</strong></div>
      <div class="doctor-summary-row"><span>Cartas vinculadas</span><strong>${escapeHtml(cardsText)}</strong></div>
      <div class="doctor-summary-row"><span>Caché recuperable</span><strong>${escapeHtml(cacheText)}</strong></div>
      ${allClear ? "" : `<p class="muted-note" style="margin:8px 0 0">Si algo no se ve bien, guarda una copia de seguridad y comparte el reporte de soporte.</p>`}
    `;
  }

  // ---------- Versiones con nombre (snapshots) ----------
  function snapshotDateLabel(iso) {
    return String(iso || "").replace("T", " ").slice(0, 16);
  }

  async function loadSnapshotsList() {
    const list = $("snapshotsList");
    if (!list) return;
    const seq = ++snapshotsSeq;
    list.innerHTML = `<div class="snapshots-empty">Cargando versiones…</div>`;
    const res = await api("list_named_snapshots");
    if (seq !== snapshotsSeq) return;
    if (!res || !res.ok) {
      list.innerHTML = `<div class="snapshots-empty">No se pudieron cargar las versiones.</div>`;
      return;
    }
    const items = res.items || [];
    if (!items.length) {
      list.innerHTML = `<div class="snapshots-empty">Aún no hay versiones guardadas.</div>`;
      return;
    }
    list.innerHTML = "";
    for (const snap of items) {
      const row = document.createElement("div");
      row.className = "snapshot-row";
      row.innerHTML = `
        <div class="snapshot-meta">
          <span class="snapshot-name">${escapeHtml(snap.name || snap.id)}</span>
          <span class="snapshot-sub">${escapeHtml(snapshotDateLabel(snap.created_at))} · ${Number(snap.size_kb) || 0} KB</span>
        </div>
        <button type="button" class="snapshot-btn" data-snap-restore="${escapeHtml(snap.id)}">Restaurar</button>
        <button type="button" class="snapshot-del" data-snap-del="${escapeHtml(snap.id)}" title="Eliminar versión" aria-label="Eliminar versión">×</button>
      `;
      const restoreBtn = row.querySelector("[data-snap-restore]");
      restoreBtn.addEventListener("click", async () => {
        if (!armConfirm(restoreBtn, "¿Confirmar?")) return;
        restoreBtn.disabled = true;
        const r = await api("restore_named_snapshot", snap.id);
        restoreBtn.disabled = false;
        if (!r || !r.ok) {
          toast((r && r.error) || "No se pudo restaurar la versión", true);
          return;
        }
        toast(`Versión restaurada: ${snap.name || snap.id}`, false, "snap_restore");
        await loadBootstrap();
        await loadPendingArtOps();
        await loadGlobalTexts();
        await loadSnapshotsList();
      });
      const delBtn = row.querySelector("[data-snap-del]");
      delBtn.addEventListener("click", async () => {
        const r = await api("delete_named_snapshot", snap.id);
        if (!r || !r.ok) {
          toast((r && r.error) || "No se pudo eliminar la versión", true);
          return;
        }
        toast("Versión eliminada");
        await loadSnapshotsList();
      });
      list.appendChild(row);
    }
  }

  async function saveSnapshotVersion() {
    const input = $("snapNameInput");
    const name = input ? input.value.trim() : "";
    if (!name) {
      toast("Escribe un nombre para la versión", true);
      return;
    }
    const btn = $("btnSaveSnapshot");
    if (btn) btn.disabled = true;
    const res = await api("save_named_snapshot", name, "");
    if (btn) btn.disabled = false;
    if (!res || !res.ok) {
      toast((res && res.error) || "No se pudo guardar la versión", true);
      return;
    }
    if (input) input.value = "";
    toast(`Versión guardada: ${name}`, false, "snap_save");
    await loadSnapshotsList();
  }

  // ---------- Comparador antes/después con caché local acotada ----------
  async function setShowOriginal(on) {
    const next = !!on;
    if (state.showOriginal === next) return;
    state.showOriginal = next;
    const pill = $("originalPill");
    if (pill) pill.hidden = !next;
    const btn = $("btnCompareOriginal");
    if (btn) btn.classList.toggle("is-active", next);
    if (state.view !== "preview" || !state.activeTemplate || !state.activePage) return;
    const key = proofImageKey(state.activeTemplate.id, proofPreviewPageKey(state.activeCategory && state.activeCategory.code, state.activePage.slug), state.activeIcc, next);
    const cached = cachedProofImage(key);
    const img = $("previewImage");
    if (cached && img) {
      proofSeq += 1;
      if ($("previewLoader")) $("previewLoader").hidden = true;
      img.src = cached;
      img.hidden = false;
      const empty = $("previewEmpty");
      if (empty) empty.hidden = true;
      return;
    }
    await renderLiveProof();
  }

  function setSheetProofOriginal(on) {
    const next = !!on;
    if (state.sheetProofShowOriginal === next) return;
    state.sheetProofShowOriginal = next;
    const btn = $("btnSheetProofOrig");
    if (btn) btn.setAttribute("aria-pressed", String(next));
    const context = sheetProofContextForSelection();
    const meta = context && context.meta;
    const image = $("sheetProofImage");
    if (meta && image) {
      const icc = state.activeIcc || null;
      const cached = cachedProofImage(proofImageKey(meta.template_id, proofPreviewPageKey(meta.catCode, meta.page_slug), icc, next));
      if (cached) {
        sheetProofSeq += 1;
        sheetProofGuidesSeq += 1;
        clearTimeout(sheetProofTimer);
        sheetProofTimer = null;
        image.src = cached;
        image.hidden = false;
        const empty = $("sheetProofEmpty");
        if (empty) empty.hidden = true;
        lastSheetProofKey = JSON.stringify([meta.template_id, meta.catCode, meta.page_slug, icc, next, sheetPriceRev]);
        return;
      }
    }
    renderSheetProof(true);
  }


  // ---------- Agregar platillo (fila) ----------
  function openAddProductModal() {
    if (!state.activeBrand) {
      toast("Selecciona una marca primero", true);
      return;
    }
    $("newProductName").value = "";
    $("newProductPrice").value = "";
    openModal("addProductModal");
    setTimeout(() => $("newProductName").focus(), 30);
  }

  async function createProductFromModal() {
    if (!state.activeBrand) return;
    const name = $("newProductName").value.trim();
    const price = parseNumeric($("newProductPrice").value);
    if (!name) {
      toast("Escribe el nombre del platillo", true);
      return;
    }
    if (price === null || price < 0) {
      toast("Escribe un precio inicial válido", true);
      return;
    }
    const btn = $("btnCreateProduct");
    btn.disabled = true;
    const section = state.activeCategory ? (state.activeCategory.name || state.activeCategory.code) : "";
    const res = await api("add_product", state.activeBrand.code, state.activeMenu, name, price, section);
    btn.disabled = false;
    if (!res || !res.ok) {
      toast((res && res.error) || "No se pudo agregar el platillo", true);
      return;
    }
    closeModal("addProductModal");
    toast(`Platillo agregado: ${name}`, false, "add_product");
    await refreshActiveContext();
  }

  // ---------- Nueva tarifa / sucursal / canal ----------
  function openVariantModal() {
    if (!state.activeBrand) return;
    $("variantName").value = "";
    $("variantPct").value = "0";
    $("variantRounding").value = "none";
    const source = $("variantSource");
    source.innerHTML = `<option value="">Sin copiar / empezar vacío</option>`;
    for (const cat of state.categories) {
      const opt = document.createElement("option");
      opt.value = cat.code;
      opt.textContent = cat.name || cat.code;
      source.appendChild(opt);
    }
    source.value = state.activeCategory ? state.activeCategory.code : "";
    openModal("variantModal");
    setTimeout(() => $("variantName").focus(), 30);
  }

  async function createVariant() {
    if (!state.activeBrand) return;
    const name = $("variantName").value.trim();
    if (!name) {
      toast("Escribe un nombre para la sucursal, canal o temporada", true);
      return;
    }
    const btn = $("btnCreateVariant");
    btn.disabled = true;
    const res = await api(
      "create_variant_from_existing",
      state.activeBrand.code,
      name,
      $("variantSource").value || null,
      Number($("variantPct").value || 0),
      $("variantRounding").value || "none"
    );
    btn.disabled = false;
    if (!res || !res.ok) {
      toast((res && res.error) || "No se pudo crear la tarifa", true);
      return;
    }
    closeModal("variantModal");
    const copied = Number(res.cloned_prices) || 0;
    toast(copied ? `Tarifa creada · ${copied} precios copiados` : "Tarifa creada");
    const brandCode = res.brand_code || state.activeBrand.code;
    const newCode = (res.variant && res.variant.code) || name;
    await loadBootstrap();
    await selectBrand(brandCode, true);
    const created = state.categories.find((c) => c.code === newCode);
    if (created) await selectCategory(created.code);
  }

  // ---------- Asistente de importación (3 pasos / modo rápido de precios) ----------
  const DESIGN_MENU_VALUES = [
    "desayunos", "comidas", "bebidas", "cenas", "postres",
    "cocteleria", "vinos", "kids", "general",
  ];
  const MINI_GRID_MIN_ROWS = 6;

  function startOfFile(path) {
    return String(path || "").split(/[\\/]/).pop() || String(path || "");
  }

  function populateDesignDefaults() {
    const brandList = $("brandNameSuggestions");
    if (brandList) {
      brandList.innerHTML = state.brands
        .map((b) => `<option value="${escapeHtml(b.name || b.code)}"></option>`)
        .join("");
    }
    if (state.importView !== "manage" && $("btnShowManage")) {
      $("btnShowManage").hidden = !(state.templates && state.templates.length);
    }
  }

  function updateImportChrome() {
    const view = state.importView;
    const isWizard = view === "wizard";
    const isQuick = view === "quick";
    const isManage = view === "manage";

    if ($("wizardSteps")) $("wizardSteps").hidden = !isWizard;
    document.querySelectorAll("[data-wizard-panel]").forEach((panel) => {
      const step = Number(panel.dataset.wizardPanel);
      panel.hidden = !((isWizard && step === state.wizardStep) || (isQuick && step === 2));
    });
    if ($("managePanel")) $("managePanel").hidden = !isManage;
    if ($("wizardFoot")) $("wizardFoot").hidden = !isWizard;
    if ($("quickFoot")) $("quickFoot").hidden = !isQuick;
    if ($("manageFoot")) $("manageFoot").hidden = !isManage;

    if ($("importModalTitle")) {
      $("importModalTitle").textContent = isQuick
        ? "Actualizar precios"
        : isManage ? "Gestionar cartas" : "Nuevo proyecto";
    }
    if ($("importModalSub")) {
      $("importModalSub").hidden = isWizard;
      $("importModalSub").textContent = isQuick
        ? "Aplica precios a la marca activa."
        : isManage ? "Elimina una carta o la marca completa." : "";
    }

    document.querySelectorAll("[data-wizard-step]").forEach((el) => {
      const step = Number(el.dataset.wizardStep);
      el.classList.toggle("is-active", isWizard && step === state.wizardStep);
      el.classList.toggle("is-done", isWizard && step < state.wizardStep);
    });

    if ($("btnShowManage")) {
      $("btnShowManage").hidden = isManage || !(state.templates && state.templates.length);
    }
    if ($("btnWizBack")) $("btnWizBack").hidden = !isWizard || state.wizardStep === 1;
    if ($("btnWizNext1")) {
      $("btnWizNext1").hidden = !isWizard || state.wizardStep !== 1;
      $("btnWizNext1").disabled = !state.pickedDesignFiles.length;
    }
    if ($("btnWizSkipExcel")) $("btnWizSkipExcel").hidden = !isWizard || state.wizardStep !== 2;
    if ($("btnWizNext2")) $("btnWizNext2").hidden = !isWizard || state.wizardStep !== 2;
    if ($("btnRunImportDesign")) {
      $("btnRunImportDesign").hidden = !isWizard || state.wizardStep !== 3;
      $("btnRunImportDesign").disabled = !state.pickedDesignFiles.length;
    }
    if (isQuick) updateQuickApplyState();
  }

  function showWizardStep(step, animate = true) {
    const prev = state.wizardStep;
    state.importView = "wizard";
    state.wizardStep = step;
    if (step === 2) {
      setPriceTab(state.priceTab);
      renderMiniGrid();
    }
    if (step === 3) renderDesignMenuTable();
    updateImportChrome();

    if (!animate || step === prev) return;
    const panel = document.querySelector(`[data-wizard-panel="${step}"]`);
    if (!panel || prefersReducedMotion()) return;
    const M = motionLib();
    if (!M) return;
    const dir = step > prev ? 1 : -1;
    M.animate(
      panel,
      { opacity: [0, 1], x: [dir * 18, 0] },
      { type: "spring", visualDuration: 0.32, bounce: 0 }
    );
  }

  function openImportWizard() {
    state.importView = "wizard";
    state.wizardStep = 1;
    state.manageReturnMode = "wizard";
    openModal("importModal");
    try {
      populateDesignDefaults();
      renderExtraCats();
      renderDesignFileList();
      renderDesignMenuTable();
      renderMiniGrid();
      if ($("designImportResult")) $("designImportResult").hidden = true;
      updateImportChrome();
    } catch (err) {
      closeModal("importModal");
      toast("No se pudo abrir el asistente de importación", true);
      console.error(err);
    }
  }

  function openImportQuick(tab = "xlsx") {
    if (!state.activeBrand) {
      openImportWizard();
      return;
    }
    state.importView = "quick";
    state.manageReturnMode = "quick";
    openModal("importModal");
    try {
      populateDesignDefaults();
      setPriceTab(tab === "paste" ? "paste" : "xlsx");
      renderMiniGrid();
      if ($("designImportResult")) $("designImportResult").hidden = true;
      updateImportChrome();
    } catch (err) {
      closeModal("importModal");
      toast("No se pudo abrir la actualización de precios", true);
      console.error(err);
    }
  }

  function openManageView() {
    state.manageReturnMode = state.importView === "quick" ? "quick" : "wizard";
    state.manageReturnStep = state.wizardStep;
    state.importView = "manage";
    updateImportChrome();
    renderManageList();
  }

  function closeManageView() {
    if (state.manageReturnMode === "quick") {
      openImportQuick(state.priceTab);
      return;
    }
    state.importView = "wizard";
    state.wizardStep = state.manageReturnStep || 1;
    updateImportChrome();
  }

  function closeImportModalAnimated() {
    const modal = $("importModal");
    if (!modal || modal.hidden) return Promise.resolve();
    const closeToken = (modal._closeToken || 0) + 1;
    modal._closeToken = closeToken;
    const card = modal.querySelector(".modal-card");
    const M = motionLib();
    if (!card || !M || prefersReducedMotion()) {
      modal.hidden = true;
      if (card) { card.style.opacity = ""; card.style.transform = ""; }
      return Promise.resolve();
    }
    return new Promise((resolve) => {
      let settled = false;
      const finish = () => {
        if (settled) return;
        settled = true;
        if (modal._closeToken !== closeToken) {
          resolve();
          return;
        }
        modal.hidden = true;
        card.style.opacity = "";
        card.style.transform = "";
        resolve();
      };
      try {
        const anim = M.animate(
          card,
          { opacity: [1, 0], scale: [1, 0.96], y: [0, 8] },
          { duration: 0.2, ease: [0.22, 1, 0.36, 1] }
        );
        if (anim && anim.finished && typeof anim.finished.then === "function") {
          anim.finished.then(finish, finish);
        }
      } catch (_) {
        finish();
      }
      setTimeout(finish, 260);
    });
  }

  function showCenterSuccess(message) {
    const overlay = $("centerSuccessOverlay");
    const pill = $("centerSuccessToast");
    if (!overlay || !pill) {
      toast(message);
      return;
    }
    pill.textContent = message;
    pill.style.opacity = "";
    pill.style.transform = "";
    overlay.hidden = false;
    const M = motionLib();
    if (M && !prefersReducedMotion()) {
      M.animate(
        pill,
        { opacity: [0, 1], scale: [0.9, 1], y: [10, 0] },
        { type: "spring", visualDuration: 0.42, bounce: 0.22 }
      );
    }
    clearTimeout(showCenterSuccess._timer);
    showCenterSuccess._timer = setTimeout(() => {
      const finish = () => {
        overlay.hidden = true;
        pill.style.opacity = "";
        pill.style.transform = "";
      };
      if (!M || prefersReducedMotion()) { finish(); return; }
      try {
        const anim = M.animate(
          pill,
          { opacity: [1, 0], scale: [1, 0.96], y: [0, 8] },
          { type: "spring", visualDuration: 0.24, bounce: 0 }
        );
        if (anim && anim.finished && typeof anim.finished.then === "function") {
          anim.finished.then(finish, finish);
        }
        setTimeout(finish, 320);
      } catch (_) {
        finish();
      }
    }, 2200);
  }

  function resetImportState() {
    analysisPollToken += 1;
    state.analysisJobId = null;
    state.pickedDesignFiles = [];
    state.extraCats = [];
    state.pendingXlsxImport = null;
    state.pickedXlsxPath = null;
    state.autoDetectedXlsxList = [];
    state.pendingPriceSource = null;
    state.miniGridRows = [];
    if ($("designBrandName")) $("designBrandName").value = "";
    clearXlsxPickedDisplay();
    renderDesignFileList();
    renderDesignMenuTable();
    renderExtraCats();
    resetMiniGrid();
    updateQuickApplyState();
  }

  function setPriceTab(tab) {
    state.priceTab = tab === "paste" ? "paste" : "xlsx";
    document.querySelectorAll("[data-price-tab]").forEach((btn) => {
      const active = btn.dataset.priceTab === state.priceTab;
      btn.classList.toggle("is-active", active);
      btn.setAttribute("aria-selected", active ? "true" : "false");
    });
    document.querySelectorAll("[data-price-panel]").forEach((panel) => {
      panel.hidden = panel.dataset.pricePanel !== state.priceTab;
    });
    updateQuickApplyState();
  }

  function ensureMiniGridRows() {
    while (state.miniGridRows.length < MINI_GRID_MIN_ROWS) {
      state.miniGridRows.push({ name: "", price: "" });
    }
    const last = state.miniGridRows[state.miniGridRows.length - 1];
    if (last && (String(last.name || "").trim() || String(last.price || "").trim())) {
      state.miniGridRows.push({ name: "", price: "" });
    }
  }

  function hasMiniGridData() {
    return state.miniGridRows.some(
      (row) => String(row.name || "").trim() || String(row.price || "").trim()
    );
  }

  function renderMiniGrid() {
    const table = $("pasteMiniGrid");
    if (!table) return;
    ensureMiniGridRows();
    const tbody = table.querySelector("tbody");
    if (!tbody) return;
    tbody.innerHTML = state.miniGridRows.map((row, idx) => `
      <tr data-mini-row="${idx}">
        <td><input type="text" class="mini-cell mini-name" data-mini-field="name" value="${escapeHtml(row.name || "")}" autocomplete="off" /></td>
        <td class="mini-price-cell"><div class="mini-price-box"><span>$</span><input type="text" class="mini-cell mini-price" data-mini-field="price" inputmode="decimal" value="${escapeHtml(row.price || "")}" autocomplete="off" /></div></td>
        <td><button type="button" class="mini-row-del" data-mini-del="${idx}" aria-label="Limpiar fila" title="Limpiar fila">×</button></td>
      </tr>`).join("");
  }

  function syncPasteTextarea() {
    const ta = $("pasteTextarea");
    if (!ta) return "";
    const lines = state.miniGridRows
      .map((row) => ({
        name: String(row.name || "").trim(),
        price: String(row.price || "").trim(),
      }))
      .filter((row) => row.name || row.price)
      .map((row) => (row.name && row.price ? `${row.name}\t${row.price}` : (row.name || row.price)));
    ta.value = lines.join("\n");
    const hintEl = $("miniGridHint");
    if (hintEl) {
      hintEl.textContent = lines.length
        ? `${lines.length} filas listas · vuelve a pegar con Ctrl+V para agregar otro menú (Comidas, Desayunos, Bebidas).`
        : "Pega desde Excel con Ctrl+V (puedes pegar varios bloques seguidos: Comidas, Desayunos, Bebidas).";
    }
    if (!lines.length && state.pendingPriceSource === "paste") state.pendingPriceSource = null;
    updateQuickApplyState();
    return ta.value;
  }

  function resetMiniGrid() {
    state.miniGridRows = Array.from({ length: MINI_GRID_MIN_ROWS }, () => ({ name: "", price: "" }));
    if ($("pasteTextarea")) $("pasteTextarea").value = "";
    if (state.pendingPriceSource === "paste") state.pendingPriceSource = null;
    renderMiniGrid();
    updateQuickApplyState();
  }

  function normalizeHeaderText(value) {
    return String(value || "")
      .toLowerCase()
      .normalize("NFD")
      .replace(/[\u0300-\u036f]/g, "");
  }

  function pickExcelColumn(columns, needles, fallbackIndex) {
    const list = Array.isArray(columns) ? columns : [];
    for (const col of list) {
      if (!col) continue;
      const name = normalizeHeaderText(col.name || col.letter || "");
      if (needles.some((needle) => name.includes(needle))) return col;
    }
    return list[fallbackIndex] || null;
  }

  function clearXlsxPickedDisplay() {
    if ($("pickedXlsxPath")) $("pickedXlsxPath").textContent = "Ningún archivo seleccionado";
    if ($("btnClearXlsx")) $("btnClearXlsx").hidden = true;
    if ($("xlsxAutoHint")) $("xlsxAutoHint").innerHTML = "";
    state.xlsxInspection = null;
    if ($("xlsxSheets")) {
      $("xlsxSheets").hidden = true;
      $("xlsxSheets").innerHTML = "";
    }
    hideXlsxImportResult();
  }

  // ---------- Excel mult-hoja: sucursal, columnas de precio y resumen ----------
  function xlsxActiveVariantName() {
    const cat = state.activeCategory;
    if (!cat) return "";
    return String(cat.name || cat.code || "");
  }

  function xlsxNormText(value) {
    return String(value || "")
      .trim().toLowerCase()
      .normalize("NFD").replace(/[\u0300-\u036f]/g, "");
  }

  function normalizeXlsxPriceOptions(raw) {
    const list = Array.isArray(raw) ? raw : [];
    const out = [];
    list.forEach((opt) => {
      if (opt === null || opt === undefined || opt === "") return;
      if (typeof opt === "string") {
        out.push({ value: opt, label: opt, letter: "", index: null, rawLabel: opt });
        return;
      }
      if (typeof opt !== "object") return;
      const index = opt.index !== undefined && opt.index !== null && opt.index !== ""
        ? opt.index : null;
      const letter = String(opt.letter || "").trim();
      const rawLabel = String(opt.label || opt.name || opt.column || letter
        || (index !== null ? index : "")).trim();
      if (!rawLabel && index === null && !letter) return;
      // La letra o el índice identifican la columna aunque dos etiquetas se repitan.
      const explicit = opt.value !== undefined && opt.value !== null && opt.value !== ""
        ? String(opt.value).trim() : "";
      const value = explicit || letter || (index !== null ? String(index) : "")
        || rawLabel;
      out.push({ value, label: rawLabel || value, letter, index, rawLabel: rawLabel || value });
    });
    const counts = {};
    out.forEach((opt) => { counts[opt.label] = (counts[opt.label] || 0) + 1; });
    out.forEach((opt) => {
      if (counts[opt.label] > 1 && opt.letter) opt.label = `${opt.letter} · ${opt.label}`;
    });
    return out;
  }

  function xlsxSheetBranch(sheet) {
    return String(sheet.matched_variant_name || sheet.matched_variant
      || sheet.variant_hint || sheet.branch || "").trim();
  }

  function xlsxSheetReason(sheet, activeName) {
    if (sheet.reason) return String(sheet.reason);
    const branch = xlsxSheetBranch(sheet);
    if (!branch) return "Base / sin sucursal";
    if (activeName && xlsxNormText(branch) === xlsxNormText(activeName)) {
      return `Coincide con tu carta ${activeName}`;
    }
    if (activeName) return `Es de ${branch}; estás editando ${activeName}`;
    return `Es de ${branch}`;
  }

  function normalizeXlsxInspection(res, prev, path, brandCode, variantName) {
    const rawSheets = res && Array.isArray(res.sheets)
      ? res.sheets.filter((s) => s && (s.sheet_name || s.sheet || s.name))
      : [];
    const fallbackNames = prev && Array.isArray(prev.sheets) ? prev.sheets : [];
    const source = rawSheets.length
      ? rawSheets
      : fallbackNames.map((name) => ({ sheet_name: name }));
    const activeName = variantName || "";
    const sheets = source.map((s, idx) => {
      const name = String(s.sheet_name || s.sheet || s.name || `Hoja ${idx + 1}`);
      const rowCount = Number(s.row_count ?? s.rows ?? s.dish_count ?? 0) || 0;
      const options = normalizeXlsxPriceOptions(s.price_col_options || s.price_columns);
      let priceCol = String(s.recommended_price_col || "").trim();
      if (!priceCol && s.price_col_label) priceCol = String(s.price_col_label).trim();
      if (!priceCol && typeof s.price_col === "string") priceCol = s.price_col.trim();
      if (!priceCol && options.length) {
        const finalOpt = options.find((o) => /final/i.test(o.label));
        priceCol = (finalOpt || options[0]).value;
      }
      if (priceCol && options.length) {
        const byLabel = options.find((o) => String(o.rawLabel) === String(priceCol));
        if (byLabel) priceCol = byLabel.value;
      }
      const nameColRaw = s.name_col !== undefined ? s.name_col
        : (s.name_column !== undefined ? s.name_column : "");
      const nameCol = nameColRaw === null || nameColRaw === undefined ? "" : nameColRaw;
      const checked = typeof s.selected_by_default === "boolean"
        ? s.selected_by_default && rowCount !== 0
        : rowCount !== 0;
      return {
        sheet_name: name,
        row_count: rowCount,
        name_col: nameCol,
        nameCol,
        matched_variant: String(s.matched_variant || ""),
        matched_variant_name: String(s.matched_variant_name || ""),
        variant_hint: String(s.variant_hint || s.file_variant_hint || ""),
        reason: s.reason ? String(s.reason) : "",
        price_col_options: options,
        priceCol,
        checked,
      };
    });
    // Si el backend no marcó ninguna, propone las de la sucursal activa o la primera.
    if (sheets.length && !sheets.some((s) => s.checked)) {
      const active = activeName ? sheets.filter((s) => xlsxNormText(xlsxSheetBranch(s)) === xlsxNormText(activeName) && s.row_count) : [];
      const pool = active.length
        ? active
        : sheets.filter((s) => !xlsxSheetBranch(s) && s.row_count).slice(0, 1);
      (pool.length ? pool : sheets.slice(0, 1)).forEach((s) => { s.checked = s.row_count !== 0; });
    }
    return { ok: !res || res.ok !== false, path, brandCode, variantName,
      sheets, error: res && res.error ? String(res.error) : "" };
  }

  async function inspectXlsxBook(path, brandCode, variantName) {
    const prev = await api("preview_excel_columns", path);
    const variantArg = brandCode ? (variantName || "") : "";
    const res = await api("inspect_excel_for_import", path, brandCode || "", variantArg);
    const usable = res && res.ok && Array.isArray(res.sheets) && res.sheets.length
      ? res
      : (prev && prev.ok ? { ok: true, sheets: (prev.sheets || []).map((name) => ({ sheet_name: name, row_count: 1 })), fallback: true } : res);
    return normalizeXlsxInspection(usable, prev, path, brandCode || "", variantName || "");
  }

  function renderXlsxSheetSummary() {
    const box = $("xlsxSheets");
    const insp = state.xlsxInspection;
    if (!box || !insp) return;
    const sheets = insp.sheets || [];
    const checked = sheets.filter((s) => s.checked).length;
    const activeName = insp.variantName || xlsxActiveVariantName();
    const summary = $("xlsxSheetsSummary");
    if (summary) {
      summary.innerHTML = `<strong>Carta destino: ${escapeHtml(activeName || "sin sucursal activa")}</strong>
        <span class="xlsx-sheets-count">El Excel trae ${sheets.length} ${sheets.length === 1 ? "hoja" : "hojas"} · ${checked} marcada${checked === 1 ? "" : "s"}</span>`;
    }
  }

  function renderXlsxSheets() {
    const box = $("xlsxSheets");
    if (!box) return;
    const insp = state.xlsxInspection;
    if (!insp || !(insp.sheets || []).length) {
      box.hidden = true;
      box.innerHTML = "";
      return;
    }
    const sheets = insp.sheets || [];
    const activeName = insp.variantName || xlsxActiveVariantName();
    const priceSelects = sheets.map((sheet, idx) => {
      if (!sheet.price_col_options || sheet.price_col_options.length < 2) return "";
      const opts = sheet.price_col_options.map((opt) => {
        const selected = String(opt.value) === String(sheet.priceCol) ? " selected" : "";
        return `<option value="${escapeHtml(opt.value)}"${selected}>${escapeHtml(opt.label)}</option>`;
      }).join("");
      return `<label class="xlsx-price-col">Columna de precio${sheets.length > 1 ? ` <span class="xlsx-price-col-sheet">(${escapeHtml(sheet.sheet_name)})</span>` : ""}:
        <select data-xlsx-price-col="${idx}" title="Qué columna del Excel se usará como precio">${opts}</select>
      </label>`;
    }).join("");
    const rows = sheets.map((sheet, idx) => {
      const branch = xlsxSheetBranch(sheet);
      const branchTag = branch
        ? `<span class="xlsx-branch">→ ${escapeHtml(branch)}</span>`
        : `<span class="xlsx-branch is-base">Base / sin sucursal</span>`;
      const isOther = branch && activeName && xlsxNormText(branch) !== xlsxNormText(activeName);
      const disabled = Number(sheet.row_count) === 0 ? " disabled" : "";
      const checked = sheet.checked && !disabled ? " checked" : "";
      return `<label class="xlsx-sheet-row${sheet.checked ? " is-on" : ""}${isOther ? " is-other" : ""}">
        <input type="checkbox" data-xlsx-sheet="${idx}"${checked}${disabled} />
        <span class="xlsx-sheet-name">${escapeHtml(sheet.sheet_name)}</span>
        <span class="xlsx-sheet-rows">${Number(sheet.row_count) || 0} platillo${Number(sheet.row_count) === 1 ? "" : "s"}</span>
        ${branchTag}
        <span class="xlsx-sheet-reason">${escapeHtml(xlsxSheetReason(sheet, activeName))}</span>
      </label>`;
    }).join("");
    box.innerHTML = `<div class="xlsx-sheets-head" id="xlsxSheetsSummary"></div>
      ${priceSelects ? `<div class="xlsx-price-cols">${priceSelects}</div>` : ""}
      <div class="xlsx-sheet-list">${rows}</div>`;
    box.hidden = false;
    renderXlsxSheetSummary();
  }

  function onXlsxSheetsChange(e) {
    const insp = state.xlsxInspection;
    if (!insp) return;
    const check = e.target.closest("[data-xlsx-sheet]");
    if (check) {
      const sheet = insp.sheets[Number(check.dataset.xlsxSheet)];
      if (sheet) sheet.checked = Boolean(check.checked);
      const row = check.closest(".xlsx-sheet-row");
      if (row) row.classList.toggle("is-on", Boolean(check.checked));
      renderXlsxSheetSummary();
      updateQuickApplyState();
      return;
    }
    const select = e.target.closest("[data-xlsx-price-col]");
    if (select) {
      const sheet = insp.sheets[Number(select.dataset.xlsxPriceCol)];
      if (sheet) sheet.priceCol = select.value;
    }
  }

  function selectedXlsxSheets() {
    const insp = state.xlsxInspection;
    if (!insp) return [];
    return (insp.sheets || []).filter((s) => s.checked && Number(s.row_count) !== 0);
  }

  function hideXlsxImportResult() {
    const box = $("xlsxImportResult");
    if (!box) return;
    box.hidden = true;
    box.innerHTML = "";
  }

  function xlsxImportResultHtml(summary) {
    const applied = Array.isArray(summary.applied) ? summary.applied : [];
    const ignored = Array.isArray(summary.ignored) ? summary.ignored : [];
    const errors = Array.isArray(summary.errors) ? summary.errors : [];
    const unmatched = Array.isArray(summary.unmatched) ? summary.unmatched : [];
    const unmatchedCount = Math.max(Number(summary.unmatchedCount) || 0, unmatched.length);
    const matched = Number(summary.matched) || 0;
    const changes = Number(summary.changes) || 0;
    const noMatch = matched === 0;
    const rows = (list, emptyText) => list.length
      ? `<ul class="xlsx-result-list">${list.map((line) => `<li>${line}</li>`).join("")}</ul>`
      : `<p class="muted-note">${escapeHtml(emptyText)}</p>`;
    const appliedList = applied.map((row) => {
      const branch = row.variant ? ` · → ${escapeHtml(row.variant)}` : "";
      return `<strong>${escapeHtml(row.sheet)}</strong>${branch} · ${Number(row.matched) || 0} coincidencia${Number(row.matched) === 1 ? "" : "s"}, ${Number(row.changes) || 0} cambio${Number(row.changes) === 1 ? "" : "s"}`;
    });
    const ignoredList = ignored.map((row) => `<strong>${escapeHtml(row.sheet)}</strong> · ${escapeHtml(row.reason || "sin motivo")}`);
    const errorsList = errors.map((err) => escapeHtml(err));
    const unmatchedPreview = unmatched.slice(0, 8).join(", ");
    const unmatchedRest = unmatchedCount - Math.min(unmatched.length, 8);
    const unmatchedDetail = unmatchedPreview
      ? `${unmatchedPreview}${unmatchedRest > 0 ? ` y ${unmatchedRest} más` : ""}`
      : "Revisa nombres y columnas de esas filas del Excel.";
    return `
      <div class="xlsx-result-head${noMatch ? " is-warn" : ""}">
        ${noMatch
          ? "No se encontró ningún platillo coincidente. Revisa la hoja o la columna de precio."
          : `Se aplicaron ${changes} cambio${changes === 1 ? "" : "s"} en ${matched} platillo${matched === 1 ? "" : "s"} coincidente${matched === 1 ? "" : "s"}.`}
      </div>
      <div class="xlsx-result-block"><strong>Se aplicaron</strong>
        ${rows(appliedList, noMatch ? "Ninguna hoja coincidió con la carta." : "Sin cambios de precio (ya estaban igual).")}
      </div>
      ${unmatchedCount ? `<div class="xlsx-result-block"><strong>${unmatchedCount} platillo${unmatchedCount === 1 ? "" : "s"} sin coincidencia</strong>
        <p class="muted-note">${escapeHtml(unmatchedDetail)}</p>
      </div>` : ""}
      ${(ignoredList.length || errorsList.length) ? `<div class="xlsx-result-block"><strong>Se ignoraron</strong>${rows([...ignoredList, ...errorsList], "Nada que ignorar.")}</div>` : ""}
      ${(noMatch || unmatchedCount || ignoredList.length || errorsList.length) ? `<div class="xlsx-result-actions"><button type="button" class="secondary-btn" data-xlsx-close>Entendido, cerrar</button></div>` : ""}
    `;
  }

  function renderXlsxImportResult(summary) {
    const box = $("xlsxImportResult");
    if (!box || !summary) return;
    box.innerHTML = xlsxImportResultHtml(summary);
    box.hidden = false;
  }

  async function importXlsxBook(path, brandCode, categoryCode, inspection) {
    const insp = inspection || await inspectXlsxBook(path, brandCode, xlsxActiveVariantName());
    const sheets = (insp.sheets || []).filter((s) => s.checked && Number(s.row_count) !== 0);
    if (!sheets.length) {
      return { ok: false, error: "Marca al menos una hoja del Excel.", matched: 0, changes: 0,
        applied: [], ignored: [], errors: [], unmatched: [], unmatchedCount: 0 };
    }
    const prev = await api("preview_excel_columns", path);
    const base = prev && prev.ok ? pickExcelNamePriceColumns(prev.columns) : { nameCol: null, priceCol: null };
    const fallbackPrice = base.priceCol ? (base.priceCol.name || base.priceCol.letter) : "";
    const pending = state.pendingXlsxImport && state.pendingXlsxImport.path === path
      ? state.pendingXlsxImport : null;
    let matched = 0;
    let changes = 0;
    let unmatchedCount = 0;
    const applied = [];
    const ignored = [];
    const errors = [];
    const unmatched = [];
    const addUnmatched = (list) => {
      (Array.isArray(list) ? list : []).forEach((item) => {
        const name = typeof item === "string" ? item
          : (item && (item.excel_name || item.name || item.display_name));
        if (name && !unmatched.includes(String(name))) unmatched.push(String(name));
      });
    };
    for (const sheet of sheets) {
      const priceCol = sheet.priceCol || fallbackPrice || (pending && pending.priceCol) || "";
      // Sin columna de nombre explícita se manda "" para que el backend use su
      // detección por hoja (normalmente la B) y no una "A" forzada.
      const sheetNameCol = sheet.nameCol !== undefined && sheet.nameCol !== null
        ? sheet.nameCol : "";
      const res = await api(
        "import_universal_excel",
        path, brandCode, categoryCode,
        sheetNameCol, priceCol, sheet.sheet_name, null, false, false,
        null, null, [sheet.sheet_name], state.roundingRule
      );
      if (!res || !res.ok) {
        errors.push(`${sheet.sheet_name}: ${(res && res.error) || "no se pudo leer la hoja"}`);
        continue;
      }
      const nMatched = Number(res.matched) || 0;
      const nChanges = Array.isArray(res.changed) ? res.changed.length : 0;
      matched += nMatched;
      changes += nChanges;
      addUnmatched(res.unmatched);
      addUnmatched(res.unmatched_names);
      unmatchedCount += Math.max(
        Array.isArray(res.unmatched) ? res.unmatched.length : 0,
        Array.isArray(res.unmatched_names) ? res.unmatched_names.length : 0,
        Number(res.unmatched_count) || 0,
        typeof res.unmatched === "number" ? res.unmatched : 0
      );
      const routed = Array.isArray(res.sheet_routing) ? res.sheet_routing[0] : null;
      applied.push({
        sheet: sheet.sheet_name,
        variant: xlsxSheetBranch(sheet) || (routed && routed.variant) || "",
        matched: nMatched,
        changes: nChanges,
      });
      (Array.isArray(res.skipped_sheets) ? res.skipped_sheets : []).forEach((skip) => {
        ignored.push({
          sheet: skip.sheet || skip.sheet_name || sheet.sheet_name,
          reason: skip.reason || "",
        });
      });
    }
    (insp.sheets || []).filter((s) => !sheets.includes(s)).forEach((sheet) => {
      ignored.push({
        sheet: sheet.sheet_name,
        reason: Number(sheet.row_count) === 0
          ? "No tiene platillos con precio"
          : `No la marcaste (${xlsxSheetReason(sheet, insp.variantName || xlsxActiveVariantName())})`,
      });
    });
    const ok = errors.length === 0;
    return {
      ok,
      error: errors.length ? errors.join(" · ") : "",
      matched, changes, applied, ignored, errors, unmatched,
      unmatchedCount: Math.max(unmatchedCount, unmatched.length),
    };
  }

  function renderAutoXlsxList() {
    const hint = $("xlsxAutoHint");
    if (!hint) return;
    const list = state.autoDetectedXlsxList || [];
    if (!list.length) {
      hint.innerHTML = "";
      return;
    }
    const title = list.length === 1
      ? "Se detectó 1 archivo de precios automáticamente"
      : `Se detectaron ${list.length} archivos de precios automáticamente`;
    hint.innerHTML = `
      <strong class="xlsx-auto-title">${title}</strong>
      <div class="xlsx-auto-list">
        ${list.map((path) => `
          <div class="xlsx-auto-item">
            <span class="xlsx-auto-name" title="${escapeHtml(path)}">${escapeHtml(startOfFile(path))}</span>
            <button type="button" class="xlsx-auto-remove" data-xlsx-remove="${escapeHtml(path)}">Quitar</button>
          </div>
        `).join("")}
      </div>
    `;
    hint.querySelectorAll("[data-xlsx-remove]").forEach((btn) => {
      btn.addEventListener("click", () => removeAutoXlsx(btn.dataset.xlsxRemove));
    });
  }

  function removeAutoXlsx(path) {
    state.autoDetectedXlsxList = (state.autoDetectedXlsxList || []).filter((p) => p !== path);
    const list = state.autoDetectedXlsxList;
    if (!list.length) {
      state.pickedXlsxPath = null;
      state.pendingXlsxImport = null;
      if (state.pendingPriceSource === "xlsx") {
        state.pendingPriceSource = hasMiniGridData() ? "paste" : null;
      }
      clearXlsxPickedDisplay();
      updateQuickApplyState();
      return;
    }
    const stillPicked = state.pendingXlsxImport && list.includes(state.pendingXlsxImport.path);
    if (!stillPicked) {
      state.pendingXlsxImport = null;
      state.pickedXlsxPath = null;
      setPickedXlsxFile(list[0]).then((ok) => {
        if (!ok) {
          state.pendingXlsxImport = null;
          state.pickedXlsxPath = null;
          clearXlsxPickedDisplay();
        }
        renderAutoXlsxList();
        updateQuickApplyState();
      });
    } else {
      renderAutoXlsxList();
    }
    updateQuickApplyState();
  }

  function pickExcelNamePriceColumns(columns) {
    const list = Array.isArray(columns) ? columns : [];
    const nameCol = pickExcelColumn(list, ["platillo", "nombre", "producto", "descripcion", "dish", "name", "item"], 0);
    const priceCol = pickExcelColumn(list, ["precio", "price", "pvp", "importe", "costo", "valor"], list.length > 1 ? 1 : 0);
    return { nameCol, priceCol };
  }

  async function setPickedXlsxFile(path) {
    if (!path) return false;
    const seq = nextPanelSeq("xlsxPick");
    const prev = await api("preview_excel_columns", path);
    // Otra selección más nueva ya manda: no se pisa ni se reporta error.
    if (!isPanelSeqCurrent("xlsxPick", seq)) return true;
    if (!prev || !prev.ok) {
      toast((prev && prev.error) || "No se pudo leer el archivo", true);
      return false;
    }
    const columns = Array.isArray(prev.columns) ? prev.columns : [];
    const { nameCol, priceCol } = pickExcelNamePriceColumns(columns);
    if (!nameCol || !priceCol) {
      toast("No se detectaron las columnas de platillo y precio", true);
      return false;
    }
    const nameValue = nameCol.name || nameCol.letter;
    const priceValue = priceCol.name || priceCol.letter;
    state.pickedXlsxPath = path;
    state.pendingXlsxImport = {
      path,
      fileName: startOfFile(path),
      nameCol: nameValue,
      priceCol: priceValue,
      sheetName: prev.sheet_name || null,
    };
    state.pendingPriceSource = "xlsx";
    if ($("pickedXlsxPath")) $("pickedXlsxPath").textContent = state.pendingXlsxImport.fileName;
    if ($("btnClearXlsx")) $("btnClearXlsx").hidden = false;
    if ($("xlsxAutoHint") && !(state.autoDetectedXlsxList || []).length) {
      $("xlsxAutoHint").innerHTML = `<span class="muted-note">Platillo: ${escapeHtml(nameValue)} · Precio: ${escapeHtml(priceValue)}</span>`;
    }
    hideXlsxImportResult();
    state.xlsxInspection = null;
    renderXlsxSheets();
    updateQuickApplyState();
    // En el asistente de proyecto nuevo no hay "sucursal activa" real: no
    // marcamos hojas por la carta vieja que quedó abierta detrás del modal.
    const inWizard = state.importView === "wizard";
    const brandCode = !inWizard && state.activeBrand ? state.activeBrand.code : "";
    const variantName = !inWizard ? xlsxActiveVariantName() : "";
    const inspection = await inspectXlsxBook(path, brandCode, variantName);
    // Descarta la inspección si el usuario ya cambió de archivo o de carta mientras cargaba.
    if (!isPanelSeqCurrent("xlsxPick", seq) || state.pickedXlsxPath !== path) return true;
    state.xlsxInspection = inspection;
    renderXlsxSheets();
    updateQuickApplyState();
    return true;
  }

  async function chooseXlsxFile() {
    const res = await withNativePicker("pick_excel_file");
    if (!res || !res.ok || !res.path) return;
    state.autoDetectedXlsxList = [];
    await setPickedXlsxFile(res.path);
  }

  function clearXlsxSelection() {
    const wasSource = state.pendingPriceSource === "xlsx";
    state.pickedXlsxPath = null;
    state.pendingXlsxImport = null;
    state.autoDetectedXlsxList = [];
    if (wasSource) state.pendingPriceSource = hasMiniGridData() ? "paste" : null;
    clearXlsxPickedDisplay();
    updateQuickApplyState();
  }

  function clearPendingPriceData() {
    state.pendingPriceSource = null;
    state.pendingXlsxImport = null;
    state.pickedXlsxPath = null;
    state.autoDetectedXlsxList = [];
    clearXlsxPickedDisplay();
    state.miniGridRows = [];
    resetMiniGrid();
  }

  function fillMiniGridFromText(text, opts) {
    const lines = String(text || "").replace(/\r/g, "").split("\n").filter((line) => line.trim() !== "");
    if (!lines.length) return null;
    const isPriceText = (value) => {
      const clean = String(value || "").replace(/[$€\s]/g, "");
      return /^[\d.,]+$/.test(clean) && /\d/.test(clean);
    };
    const norm = (value) => String(value || "").toLowerCase()
      .normalize("NFD").replace(/[\u0300-\u036f]/g, "");
    const priceScore = (label) => {
      const t = norm(label);
      if (!/precio|price|pvp|importe|actual|final|nuevo|2027/.test(t)) return -1;
      if (/final|2027|nuevo/.test(t)) return 3;
      if (/actual/.test(t)) return 1;
      return 2;
    };
    const headerHint = /cantidad|platillo|producto|nombre|descripcion|precio|price|pvp|importe|actual|final|nuevo|2027/;
    const matrix = lines.map((line) => line.split("\t").map((cell) => String(cell || "").trim()));
    const width = Math.max(...matrix.map((cells) => cells.length));
    // Encabezado solo si al menos dos celdas lo parecen; así "Huevos\t90" sigue siendo dato.
    const hasHeader = matrix.length > 1
      && matrix[0].filter((cell) => headerHint.test(norm(cell))).length >= 2;
    const data = hasHeader ? matrix.slice(1) : matrix;
    if (!data.length) return;
    // Platillo = columna con más texto no numérico.
    const nameCount = new Array(width).fill(0);
    data.forEach((cells) => cells.forEach((cell, col) => {
      if (cell && !isPriceText(cell) && /[a-z]/i.test(norm(cell))) nameCount[col] += 1;
    }));
    let nameCol = 0;
    nameCount.forEach((count, col) => { if (count > nameCount[nameCol]) nameCol = col; });
    // Precio: con encabezado gana "final/2027/nuevo" sobre "actual"; sin encabezado, la última numérica.
    let priceCol = -1;
    if (hasHeader) {
      let bestScore = -1;
      matrix[0].forEach((label, col) => {
        if (col === nameCol) return;
        const score = priceScore(label);
        if (score >= 0 && score >= bestScore) { priceCol = col; bestScore = score; }
      });
    }
    if (priceCol < 0) {
      for (let col = width - 1; col >= 0; col -= 1) {
        if (col === nameCol) continue;
        if (data.some((cells) => isPriceText(cells[col]))) { priceCol = col; break; }
      }
    }
    const parsedRows = data.map((cells) => {
      if (priceCol < 0) {
        const only = String(cells[0] || "").trim();
        return isPriceText(only)
          ? { name: "", price: only.replace(/[$€\s]/g, "") }
          : { name: only, price: "" };
      }
      return {
        name: String(cells[nameCol] || "").trim(),
        price: String(cells[priceCol] || "").replace(/[$€\s]/g, "").trim(),
      };
    }).filter((row) => row.name || row.price);
    if (!parsedRows.length) return null;
    const replaceMode = Boolean(opts && opts.replace);
    const existing = replaceMode
      ? []
      : (state.miniGridRows || []).filter(
        (row) => String(row && row.name || "").trim() || String(row && row.price || "").trim()
      );
    state.miniGridRows = existing.concat(parsedRows);
    ensureMiniGridRows();
    state.pendingPriceSource = "paste";
    renderMiniGrid();
    syncPasteTextarea();
    if (typeof document !== "undefined") {
      const wrap = document.querySelector(".price-panel[data-price-panel='paste'] .mini-grid-wrap");
      if (wrap) wrap.scrollTop = wrap.scrollHeight;
    }
    return {
      added: parsedRows.length,
      total: existing.length + parsedRows.length,
      appended: existing.length > 0,
    };
  }

  function updateQuickApplyState() {
    const btn = $("btnApplyPrices");
    if (!btn) return;
    let has;
    if (state.priceTab === "xlsx") {
      has = !!(state.pendingXlsxImport && state.pendingXlsxImport.path);
      const insp = state.xlsxInspection;
      if (has && insp && (insp.sheets || []).length) {
        has = (insp.sheets || []).some((s) => s.checked && Number(s.row_count) !== 0);
      }
    } else {
      has = hasMiniGridData();
    }
    btn.disabled = !state.activeBrand || !has;
  }

  async function applyPriceSource(brandCode, categoryCode) {
    // El puente real expone import_universal_excel y preview_paste/apply_paste.
    if (!brandCode || !categoryCode) return null;
    if (state.pendingPriceSource === "xlsx" && state.pendingXlsxImport) {
      const pending = state.pendingXlsxImport;
      const autoFiles = state.autoDetectedXlsxList || [];
      if (autoFiles.length > 1) {
        const merged = { ok: true, matched: 0, changes: 0,
          applied: [], ignored: [], errors: [], error: "",
          unmatched: [], unmatchedCount: 0 };
        for (const path of autoFiles) {
          const insp = state.pickedXlsxPath === path && state.xlsxInspection
            ? state.xlsxInspection
            : await inspectXlsxBook(path, "", "");
          const res = await importXlsxBook(path, brandCode, categoryCode, insp);
          merged.matched += Number(res.matched) || 0;
          merged.changes += Number(res.changes) || 0;
          merged.applied.push(...(res.applied || []));
          merged.ignored.push(...(res.ignored || []));
          merged.errors.push(...(res.errors || []));
          merged.unmatched.push(...(res.unmatched || []));
          merged.unmatchedCount = Math.max(merged.unmatchedCount,
            Number(res.unmatchedCount) || 0, merged.unmatched.length);
          merged.ok = merged.ok && Boolean(res.ok);
          if (!merged.error && res.error) merged.error = res.error;
        }
        return merged;
      }
      const insp = state.xlsxInspection && state.xlsxInspection.path === pending.path
        ? state.xlsxInspection : null;
      return await importXlsxBook(pending.path, brandCode, categoryCode, insp);
    }
    if (state.pendingPriceSource === "paste") {
      const raw = syncPasteTextarea();
      if (!raw.trim()) return null;
      const prev = await api("preview_paste", raw, brandCode, categoryCode, null, 0);
      if (!prev || !prev.ok) return prev || { ok: false, error: "No se pudo previsualizar el pegado" };
      const matches = (prev.matches || []).filter((match) => match.valid !== false);
      if (!matches.length) return { ok: false, error: "No se encontraron precios para actualizar" };
      return await api("apply_paste", matches, state.roundingRule);
    }
    return null;
  }

  async function applyQuickPrices() {
    const brand = state.activeBrand;
    const category = state.activeCategory || state.categories[0];
    if (!brand || !category) {
      toast("Abre una marca con carta para aplicar precios", true);
      return;
    }
    const btn = $("btnApplyPrices");
    let quickToast = "Precios actualizados";
    if (state.priceTab === "xlsx") {
      const pending = state.pendingXlsxImport;
      if (!pending) {
        toast("Elige un archivo .xlsx", true);
        return;
      }
      if (state.xlsxInspection && (state.xlsxInspection.sheets || []).length
          && !selectedXlsxSheets().length) {
        toast("Marca al menos una hoja del Excel.", true);
        updateQuickApplyState();
        return;
      }
      if (btn) { btn.disabled = true; btn.textContent = "Aplicando…"; }
      const insp = state.xlsxInspection && state.xlsxInspection.path === pending.path
        ? state.xlsxInspection : null;
      const summary = await importXlsxBook(pending.path, brand.code, category.code, insp);
      if (btn) btn.textContent = "Aplicar precios";
      if ((!summary || !summary.applied.length) && !(summary && summary.matched)) {
        const msg = (summary && summary.error) || "No se encontró ningún platillo coincidente. Revisa la hoja o columna de precio.";
        renderXlsxImportResult(summary || { matched: 0, changes: 0, applied: [], ignored: [], errors: [msg] });
        toast(msg, true);
        updateQuickApplyState();
        return;
      }
      await refreshActiveContext();
      renderXlsxImportResult(summary);
      const hasIssues = Boolean(
        (summary.ignored && summary.ignored.length) || (summary.errors && summary.errors.length)
        || Number(summary.matched) === 0 || Number(summary.unmatchedCount) > 0
      );
      updateQuickApplyState();
      if (hasIssues) {
        toast(`Se aplicaron ${Number(summary.changes) || 0} ${(Number(summary.changes) || 0) === 1 ? "cambio" : "cambios"}. Revisa abajo qué quedó fuera.`, false);
        return; // deja leer el resumen dentro del modal
      }
      closeModal("importModal");
      toast(`${quickToast} · ${Number(summary.matched) || 0} coincidencias, ${Number(summary.changes) || 0} cambios`);
      return;
    }
    const raw = syncPasteTextarea();
    if (!raw.trim()) {
      toast("Pega o escribe los precios", true);
      return;
    }
    if (btn) { btn.disabled = true; btn.textContent = "Aplicando…"; }
    const prev = await api("preview_paste", raw, brand.code, category.code, null, 0);
    const allMatches = prev && prev.ok ? (prev.matches || []) : [];
    const matches = allMatches.filter((match) => match.valid !== false);
    const unmatched = allMatches.filter((match) => match.valid === false);
    const res = matches.length ? await api("apply_paste", matches, state.roundingRule) : prev;
    if (btn) btn.textContent = "Aplicar precios";
    if (!res || !res.ok || !matches.length) {
      const names = unmatched.slice(0, 5)
        .map((match) => match.display_name || match.name || `#${match.product_price_id}`)
        .filter(Boolean);
      const msg = unmatched.length
        ? `${unmatched.length} ${unmatched.length === 1 ? "platillo sin coincidencia" : "platillos sin coincidencia"}${names.length ? `: ${names.join(", ")}${unmatched.length > names.length ? "…" : ""}` : ""}`
        : ((res && res.error) || "No se encontraron precios para actualizar");
      toast(msg, true);
      updateQuickApplyState();
      return;
    }
    closeModal("importModal");
    if (unmatched.length) {
      const names = unmatched.slice(0, 5)
        .map((match) => match.display_name || match.name || `#${match.product_price_id}`)
        .filter(Boolean);
      toast(`${quickToast} · ${matches.length} ${matches.length === 1 ? "actualizado" : "actualizados"}; ${unmatched.length} sin coincidencia${names.length ? `: ${names.join(", ")}${unmatched.length > names.length ? "…" : ""}` : ""}`, true);
    } else {
      toast(quickToast);
    }
    await refreshActiveContext();
  }

  function closeDesignMenuPops() {
    const table = $("designFilesTable");
    if (!table) return;
    table.querySelectorAll(".menu-select-pop").forEach((pop) => { pop.hidden = true; });
    table.querySelectorAll("[data-design-menu-btn]").forEach((btn) => btn.setAttribute("aria-expanded", "false"));
  }

  function renderExtraCats() {
    const list = $("designExtraCats");
    if (!list) return;
    list.innerHTML = "";
    state.extraCats.forEach((entry, idx) => {
      const row = document.createElement("div");
      row.className = "extra-cat-row";

      const name = document.createElement("input");
      name.type = "text";
      name.className = "modal-input extra-cat-name";
      name.placeholder = "Ej. Teziutlán o Uber Eats +25%";
      name.value = entry.name || "";
      name.addEventListener("input", () => { entry.name = name.value; });

      const pctWrap = document.createElement("div");
      pctWrap.className = "extra-cat-pct-wrap";
      pctWrap.title = "Sube o baja automáticamente los precios de esta lista respecto a tu lista base. Ej.: 25% para Uber Eats, o 0% para copiar los mismos precios y editarlos a mano.";

      const pct = document.createElement("input");
      pct.type = "number";
      pct.className = "modal-input extra-cat-pct";
      pct.placeholder = "0";
      pct.setAttribute("aria-label", "Porcentaje de ajuste");
      pct.title = pctWrap.title;
      pct.step = "1";
      pct.value = String(entry.pct ?? 0);
      pct.addEventListener("input", () => { entry.pct = Number(pct.value || 0); });

      const pctSuffix = document.createElement("span");
      pctSuffix.className = "extra-cat-pct-suffix";
      pctSuffix.textContent = "%";
      pctSuffix.setAttribute("aria-hidden", "true");
      pctWrap.append(pct, pctSuffix);

      name.addEventListener("blur", () => {
        const match = String(entry.name || "").match(/([+-]?\d+(?:[.,]\d+)?)\s*%/);
        if (match && !Number(entry.pct)) {
          entry.pct = Number(String(match[1]).replace(",", "."));
          pct.value = String(entry.pct);
          entry.name = String(entry.name).replace(/\s*[+-]?\d+(?:[.,]\d+)?\s*%/, "").trim();
          name.value = entry.name;
        }
      });

      const remove = document.createElement("button");
      remove.type = "button";
      remove.className = "extra-cat-del";
      remove.title = "Quitar";
      remove.setAttribute("aria-label", "Quitar sucursal o canal");
      remove.textContent = "×";
      remove.addEventListener("click", () => {
        state.extraCats.splice(idx, 1);
        renderExtraCats();
      });

      row.append(name, pctWrap, remove);
      list.appendChild(row);
    });
  }

  function addExtraCategory() {
    state.extraCats.push({ name: "", pct: 0 });
    renderExtraCats();
    const inputs = $("designExtraCats").querySelectorAll(".extra-cat-name");
    const last = inputs[inputs.length - 1];
    if (last) last.focus();
  }

  function sameDesignPath(a, b) {
    return String(a || "").toLowerCase() === String(b || "").toLowerCase();
  }

  function mergeDesignAnalysis(items) {
    for (const item of (items || [])) {
      const row = state.pickedDesignFiles.find((r) => sameDesignPath(r.file_path, item.file_path))
        || state.pickedDesignFiles.find((r) => r.file_name === item.file_name);
      if (!row) continue;
      row.status = item.status || row.status;
      row.format = item.format || row.format;
      row.structure = item.structure || row.structure;
      row.pages_count = Number(item.pages_count || 0);
      row.dishes_count = Number(item.dishes_count || 0);
      row.prices_count = Number(item.prices_count || 0);
      row.multi_price_dishes = Number(item.multi_price_dishes || 0);
      row.warnings = Array.isArray(item.warnings) ? item.warnings : [];
      row.error = item.error || null;
      row.needs_layer_question = Boolean(item.needs_layer_question);
      row.root_folders = Array.isArray(item.root_folders) ? item.root_folders : [];
      if (!row.userPageMode) {
        if (row.needs_layer_question) {
          row.page_mode = item.suggested_page_mode || "single_page";
          row.selected_folders = defaultFoldersForRow(row.root_folders);
        } else {
          row.page_mode = null;
          row.selected_folders = [];
        }
      }
      if (!row.size_mb && item.size_mb) row.size_mb = Number(item.size_mb);
      if (!row.userMenu && item.suggested_menu) {
        row.menu_type = String(item.suggested_menu).toLowerCase();
      }
      if (!row.userLang && String(item.suggested_language || "es").toLowerCase() === "en") {
        row.langMode = "en_share";
      }
    }
  }

  function designRowMenu(row) {
    if (row.customOpen) return String(row.customMenu || "").trim().toLowerCase() || "general";
    return String(row.menu_type || "general").toLowerCase();
  }

  function designStatus(row) {
    const status = row.status || "pending";
    if (status === "error") {
      return { cls: "is-err", text: row.error ? `Aviso: ${row.error}` : "No se pudo analizar" };
    }
    if (status === "done") {
      const parts = [];
      if (row.page_mode === "root_folders" && row.selected_folders && row.selected_folders.length) {
        parts.push(`${row.selected_folders.length} ${row.selected_folders.length === 1 ? "página" : "páginas"}`);
      } else if (row.structure === "pag_folders") parts.push(`${row.pages_count} páginas`);
      else if (row.structure === "artboards") parts.push(`${row.pages_count} Mesas de trabajo`);
      else if (row.structure === "single_page") parts.push("Página única");
      else if (row.pages_count) parts.push(`${row.pages_count} ${row.pages_count === 1 ? "página" : "páginas"}`);
      if (row.prices_count) parts.push(`${row.prices_count} precios`);
      else if (row.dishes_count) parts.push(`${row.dishes_count} platillos`);
      if (row.multi_price_dishes) parts.push(`${row.multi_price_dishes} con varios precios`);
      const warnList = Array.isArray(row.warnings)
        ? row.warnings.filter(Boolean).map((warn) => String(warn))
        : [];
      const shownWarns = warnList.slice(0, 3);
      shownWarns.forEach((warn) => parts.push(warn));
      return {
        cls: "is-done",
        text: parts.join(" · ") || "Listo",
        title: warnList.length ? warnList.join("\n") : "",
        extraWarns: Math.max(0, warnList.length - shownWarns.length),
      };
    }
    if (status === "analyzing") return { cls: "is-running", text: "Analizando…" };
    return { cls: "is-running", text: "En cola…" };
  }

  // Tarjeta de salud tras importar: avisos legibles antes de abrir la carta.
  function importHealthCardHtml(health) {
    const items = health && Array.isArray(health.items) ? health.items : [];
    const summary = (health && health.summary) || "Importada con avisos";
    const rows = items.map((item) => {
      const severity = item && item.severity === "info" ? "info" : "warn";
      const title = (item && item.title) || "Aviso";
      const detail = (item && item.detail) || "";
      return `<li class="import-health-item is-${severity}">
          <span class="import-health-item-title">${escapeHtml(title)}</span>
          ${detail ? `<span class="import-health-item-detail">${escapeHtml(detail)}</span>` : ""}
        </li>`;
    }).join("");
    return `<div class="import-health-card">
        <div class="import-health-head">
          <span class="import-health-icon" aria-hidden="true">!</span>
          <div class="import-health-head-text">
            <strong class="import-health-heading">Salud de la carta importada</strong>
            <span class="import-health-summary">${escapeHtml(summary)}</span>
          </div>
        </div>
        <ul class="import-health-list">${rows}</ul>
        <div class="import-health-actions">
          <button type="button" class="primary-btn" data-import-health-ok="1">Entendido, abrir carta</button>
        </div>
      </div>`;
  }

  function showImportHealthCard(health, onConfirm) {
    const box = $("designImportResult");
    if (!box) return false;
    const html = typeof importHealthCardHtml === "function" ? importHealthCardHtml(health) : "";
    if (!html) return false;
    box.hidden = false;
    box.classList.add("is-health");
    box.innerHTML = html;
    // Con la tarjeta en pantalla no debe poder re-importarse el mismo lote.
    if ($("btnRunImportDesign")) $("btnRunImportDesign").hidden = true;
    const btn = box.querySelector("[data-import-health-ok]");
    if (btn) {
      btn.addEventListener("click", () => {
        box.hidden = true;
        box.classList.remove("is-health");
        box.innerHTML = "";
        if (typeof onConfirm === "function") onConfirm();
      });
    }
    if (typeof box.scrollIntoView === "function") {
      box.scrollIntoView({ block: "nearest", behavior: "smooth" });
    }
    return true;
  }

  function showXlsxPriceSummaryCard(box, summary, onConfirm) {
    if (!box || !summary) return false;
    box.hidden = false;
    box.classList.remove("is-health");
    box.innerHTML = `<div class="import-health-card">
        <div class="import-health-head">
          <span class="import-health-icon" aria-hidden="true">!</span>
          <div class="import-health-head-text">
            <strong class="import-health-heading">Precios del Excel</strong>
            <span class="import-health-summary">Revisa qué hojas se aplicaron y cuáles se ignoraron antes de abrir la carta.</span>
          </div>
        </div>
        ${xlsxImportResultHtml(summary)}
        <div class="import-health-actions"><button type="button" class="primary-btn" data-import-price-ok="1">Entendido, continuar</button></div>
      </div>`;
    const deadClose = box.querySelector("[data-xlsx-close]");
    if (deadClose && deadClose.parentElement) deadClose.parentElement.remove();
    const btn = box.querySelector("[data-import-price-ok]");
    if (btn) {
      btn.addEventListener("click", () => {
        box.hidden = true;
        box.classList.remove("is-health");
        box.innerHTML = "";
        if (typeof onConfirm === "function") onConfirm();
      });
    }
    if ($("btnRunImportDesign")) $("btnRunImportDesign").hidden = true;
    if (typeof box.scrollIntoView === "function") {
      box.scrollIntoView({ block: "nearest", behavior: "smooth" });
    }
    return true;
  }

  function defaultFoldersForRow(rootFolders) {
    const priced = (rootFolders || []).filter((f) => !f.is_legacy && Number(f.price_layers || 0) > 0).map((f) => f.name);
    if (priced.length) return priced;
    const defaults = (rootFolders || []).filter((f) => f.default_selected).map((f) => f.name);
    if (defaults.length) return defaults;
    return (rootFolders || []).filter((f) => !f.is_legacy).map((f) => f.name);
  }

  function layerQuestionPanel(row, idx) {
    const rootFolders = row.root_folders || [];
    const selected = Array.isArray(row.selected_folders) ? row.selected_folders : [];
    const isRoot = row.page_mode === "root_folders";
    const showChips = isRoot && Boolean(row.showFolderPicker);
    const modeOpt = (mode, title, sub) => `
        <button type="button" class="layer-mode-opt${row.page_mode === mode ? " is-active" : ""}" data-layer-mode="${mode}" role="radio" aria-checked="${row.page_mode === mode}">
          <span class="layer-mode-opt-title">${title}</span>
          <span class="layer-mode-opt-sub">${sub}</span>
        </button>`;
    const chips = showChips ? rootFolders.map((f) => {
      const checked = selected.includes(f.name);
      const meta = f.price_layers > 0 ? `${f.price_layers} ${f.price_layers === 1 ? "precio" : "precios"}` : (!f.visible ? "oculta" : "");
      return `<button type="button" class="layer-folder-chip${checked ? " is-checked" : ""}" data-layer-folder="${escapeHtml(f.name)}" role="checkbox" aria-checked="${checked}">
          <span class="layer-folder-chip-name">${escapeHtml(f.name)}</span>
          ${meta ? `<span class="layer-folder-meta">${escapeHtml(meta)}</span>` : ""}
        </button>`;
    }).join("") : "";
    return `<div class="design-layer-question" data-layer-row="${idx}">
        <div class="layer-question-head">
          <span class="layer-question-title">¿Cómo está armada esta carta?</span>
          ${isRoot ? `<button type="button" class="link-btn layer-advanced-toggle" data-layer-toggle="1">${showChips ? "Ocultar carpetas" : `Elegir carpetas (${selected.length})`}</button>` : ""}
        </div>
        <div class="layer-mode-options" role="radiogroup" aria-label="Organización de páginas">
          ${modeOpt("single_page", "Una sola página", "Todo el diseño es una hoja")}
          ${modeOpt("root_folders", "Varias páginas", "Cada carpeta con precios es una página")}
        </div>
        ${showChips ? `<div class="layer-folder-chips">${chips}</div>` : ""}
      </div>`;
  }

  function bindLayerQuestionEvents(list) {
    list.querySelectorAll("[data-layer-row]").forEach((panel) => {
      const idx = Number(panel.dataset.layerRow);
      const row = state.pickedDesignFiles[idx];
      if (!row) return;
      panel.querySelectorAll("[data-layer-mode]").forEach((btn) => {
        btn.addEventListener("click", () => {
          const mode = btn.dataset.layerMode;
          row.userPageMode = true;
          row.page_mode = mode;
          if (mode === "root_folders" && (!row.selected_folders || !row.selected_folders.length)) {
            row.selected_folders = defaultFoldersForRow(row.root_folders);
          }
          if (mode !== "root_folders") row.showFolderPicker = false;
          renderDesignFileList();
        });
      });
      const toggle = panel.querySelector("[data-layer-toggle]");
      if (toggle) {
        toggle.addEventListener("click", () => {
          row.showFolderPicker = !row.showFolderPicker;
          renderDesignFileList();
        });
      }
      panel.querySelectorAll("[data-layer-folder]").forEach((chip) => {
        chip.addEventListener("click", () => {
          const name = chip.dataset.layerFolder;
          const current = Array.isArray(row.selected_folders) ? row.selected_folders : [];
          const checked = current.includes(name);
          if (checked && current.length <= 1) {
            toast("Deja al menos una carpeta seleccionada");
            return;
          }
          row.userPageMode = true;
          row.selected_folders = checked ? current.filter((n) => n !== name) : current.concat(name);
          renderDesignFileList();
        });
      });
    });
  }

  // Refresca lista, tabla de menús y botones tras quitar archivos.
  function afterDesignFilesChanged() {
    if (!state.pickedDesignFiles.length) {
      // Invalida el análisis en vuelo: ya no hay filas donde aplicar respuestas.
      analysisPollToken += 1;
      state.analysisJobId = null;
      const box = $("designImportResult");
      if (box) {
        box.hidden = true;
        box.innerHTML = "";
        if (box.classList) box.classList.remove("is-health");
      }
      const brand = $("designBrandName");
      if (brand && brand.dataset && brand.dataset.suggested
          && brand.value.trim() === brand.dataset.suggested) {
        brand.value = "";
        brand.dataset.suggested = "";
      }
    }
    renderDesignFileList();
    renderDesignMenuTable();
    updateImportChrome();
  }

  function removeDesignFile(idx) {
    if (!Number.isInteger(idx) || idx < 0 || idx >= state.pickedDesignFiles.length) return;
    state.pickedDesignFiles.splice(idx, 1);
    afterDesignFilesChanged();
  }

  function clearDesignFiles() {
    if (!state.pickedDesignFiles.length) return;
    state.pickedDesignFiles = [];
    afterDesignFilesChanged();
  }

  function renderDesignFileList() {
    const list = $("designFileList");
    const empty = $("designFileListEmpty");
    const hero = $("wizardUploadHero");
    const toolbar = $("designFileToolbar");
    const count = $("designFileCount");
    const total = state.pickedDesignFiles.length;
    if (hero) hero.classList.toggle("is-compact", total > 0);
    if (toolbar) toolbar.hidden = total < 2;
    if (count) {
      count.textContent = total === 1
        ? "1 archivo seleccionado"
        : `${total} archivos seleccionados`;
    }
    if (list) {
      list.innerHTML = total ? state.pickedDesignFiles.map((row, idx) => {
        const badge = designStatus(row);
        const extraWarns = Number(badge.extraWarns || 0);
        const warnChip = extraWarns
          ? `<span class="design-warn-chip" title="${escapeHtml(badge.title || "")}">+${extraWarns} avisos</span>`
          : "";
        const rowHtml = `<div class="design-file-row">
          <span class="design-file-name" title="${escapeHtml(row.file_path)}">${escapeHtml(row.file_name)}</span>
          ${row.variant_name ? `<span class="design-variant-pill" title="Variante detectada">${escapeHtml(row.variant_name)}</span>` : ""}
          <span class="design-status-badge ${badge.cls}" title="${escapeHtml(badge.title || badge.text)}">${escapeHtml(badge.text)}</span>
          ${warnChip}
          <button type="button" class="design-file-remove" data-design-remove="${idx}" aria-label="Quitar ${escapeHtml(row.file_name)}" title="Quitar de la lista">×</button>
        </div>`;
        const needsQuestion = row.status === "done"
          && row.needs_layer_question
          && row.root_folders
          && row.root_folders.length >= 2;
        return needsQuestion ? rowHtml + layerQuestionPanel(row, idx) : rowHtml;
      }).join("") : "";
      bindLayerQuestionEvents(list);
      list.querySelectorAll("[data-design-remove]").forEach((btn) => {
        btn.addEventListener("click", (e) => {
          e.preventDefault();
          e.stopPropagation();
          removeDesignFile(Number(btn.dataset.designRemove));
        });
      });
    }
    if (empty) empty.hidden = true;
    if ($("btnWizNext1")) $("btnWizNext1").disabled = !total;
    if ($("btnRunImportDesign")) $("btnRunImportDesign").disabled = !total;
  }

  function bindDesignMenuTableEvents(tbody) {
    tbody.querySelectorAll("[data-design-menu-btn]").forEach((btn) => {
      btn.addEventListener("click", (e) => {
        e.stopPropagation();
        const wrap = btn.closest("[data-design-menu-wrap]");
        const pop = wrap && wrap.querySelector(".menu-select-pop");
        if (!pop) return;
        const willOpen = pop.hidden;
        closeDesignMenuPops();
        if (willOpen) {
          pop.hidden = false;
          btn.setAttribute("aria-expanded", "true");
        }
      });
    });
    tbody.querySelectorAll("[data-design-menu-opt]").forEach((opt) => {
      opt.addEventListener("click", (e) => {
        e.stopPropagation();
        const idx = Number(opt.dataset.designMenuOpt);
        const row = state.pickedDesignFiles[idx];
        if (!row) return;
        row.userMenu = true;
        if (opt.dataset.value === "__other__") {
          row.customOpen = true;
          row.customMenu = row.customMenu || "";
        } else {
          row.customOpen = false;
          row.menu_type = opt.dataset.value;
          row.customMenu = "";
        }
        renderDesignMenuTable();
        if (row.customOpen) {
          const input = document.querySelector(`[data-design-custom="${idx}"]`);
          if (input) {
            input.focus();
            input.select();
          }
        }
      });
    });
    tbody.querySelectorAll("[data-design-custom]").forEach((input) => {
      input.addEventListener("input", () => {
        const idx = Number(input.dataset.designCustom);
        const row = state.pickedDesignFiles[idx];
        if (!row) return;
        row.userMenu = true;
        row.customMenu = input.value;
        const label = input.closest(".menu-select").querySelector(".menu-select-label");
        if (label) label.textContent = input.value.trim() || "Otros";
      });
    });
  }

  function renderDesignMenuTable() {
    const table = $("designFilesTable");
    const empty = $("designFilesEmpty");
    const total = state.pickedDesignFiles.length;
    if (!table) return;
    table.hidden = !total;
    if (empty) empty.hidden = total > 0;
    if ($("btnRunImportDesign")) $("btnRunImportDesign").disabled = !total;
    if (!total) return;

    const tbody = table.querySelector("tbody");
    if (!tbody) return;
    tbody.innerHTML = state.pickedDesignFiles.map((row, idx) => {
      const current = String(row.menu_type || "general").toLowerCase();
      const label = row.customOpen
        ? (String(row.customMenu || "").trim() || "Otros")
        : prettyMenu(row.menu_type || "general");
      const options = DESIGN_MENU_VALUES.map((menu) => {
        const selected = !row.customOpen && menu === current ? " is-selected" : "";
        return `<button type="button" class="menu-select-opt${selected}" role="option" data-design-menu-opt="${idx}" data-value="${escapeHtml(menu)}">${escapeHtml(prettyMenu(menu))}</button>`;
      }).join("");
      return `
        <tr data-design-index="${idx}">
          <td><div class="design-file-name" title="${escapeHtml(row.file_path)}">${escapeHtml(row.file_name)}</div></td>
          <td>
            <div class="menu-select" data-design-menu-wrap="${idx}">
              <button type="button" class="menu-select-btn" data-design-menu-btn="${idx}" aria-haspopup="listbox" aria-expanded="false">
                <span class="menu-select-label">${escapeHtml(label)}</span>
                <svg viewBox="0 0 12 12" fill="none" aria-hidden="true"><path d="M3 4.5L6 7.5L9 4.5" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/></svg>
              </button>
              <div class="menu-select-pop" role="listbox" hidden>
                ${options}
                <button type="button" class="menu-select-opt${row.customOpen ? " is-selected" : ""}" role="option" data-design-menu-opt="${idx}" data-value="__other__">Otros</button>
              </div>
              ${row.customOpen ? `<input type="text" class="modal-input design-other-input" data-design-custom="${idx}" placeholder="Nombre del menú" value="${escapeHtml(row.customMenu || "")}" />` : ""}
            </div>
          </td>
        </tr>`;
    }).join("");
    bindDesignMenuTableEvents(tbody);
  }

  function updateDesignAnalysisCells() {
    renderDesignFileList();
    const table = $("designFilesTable");
    if (!table) return;
    const tbody = table.querySelector("tbody");
    state.pickedDesignFiles.forEach((row, idx) => {
      const tr = tbody.querySelector(`tr[data-design-index="${idx}"]`);
      if (!tr || row.userMenu || row.customOpen) return;
      const label = tr.querySelector(".menu-select-label");
      if (label) label.textContent = prettyMenu(row.menu_type || "general");
    });
  }

  async function runDesignAnalysis(paths) {
    const token = ++analysisPollToken;
    const res = await api("start_design_analysis", paths);
    if (token !== analysisPollToken) return;
    if (!res || !res.ok || !res.job_id) {
      if (res && res.error) toast(res.error, true);
      return;
    }
    state.analysisJobId = res.job_id;
    mergeDesignAnalysis(res.items || []);
    updateDesignAnalysisCells();
    const jobId = res.job_id;
    const tick = async () => {
      if (token !== analysisPollToken) return;
      const upd = await api("get_design_analysis", jobId);
      if (token !== analysisPollToken) return;
      if (!upd || !upd.ok) return;
      mergeDesignAnalysis(upd.items || []);
      updateDesignAnalysisCells();
      if (upd.status === "done" || (upd.total && upd.completed >= upd.total)) return;
      setTimeout(tick, 400);
    };
    setTimeout(tick, 400);
  }

  function buildDesignFileRow(path) {
    return {
      file_path: path,
      file_name: startOfFile(path),
      size_mb: 0,
      status: "pending",
      structure: null,
      pages_count: 0,
      dishes_count: 0,
      prices_count: 0,
      multi_price_dishes: 0,
      suggested_menu: "general",
      suggested_language: "es",
      menu_type: "general",
      langMode: "es",
      userMenu: false,
      userLang: false,
      customOpen: false,
      customMenu: "",
      warnings: [],
      error: null,
      needs_layer_question: false,
      root_folders: [],
      page_mode: null,
      selected_folders: [],
      userPageMode: false,
      variant_name: null,
    };
  }

  async function pickProjectFolder() {
    const picked = await withNativePicker("pick_project_folder");
    if (!picked || !picked.ok || !picked.path) return;
    const scan = await api("scan_project_folder", picked.path);
    if (!scan || !scan.ok || !Array.isArray(scan.designs) || !scan.designs.length) {
      toast("No se encontraron diseños (.psd, .psb, .tif, .ai) en esa carpeta", true);
      return;
    }
    analysisPollToken += 1;
    state.analysisJobId = null;
    state.pickedDesignFiles = scan.designs.map((design) => {
      const row = buildDesignFileRow(design.file_path);
      row.menu_type = design.menu_type || "general";
      row.variant_name = design.variant_name || null;
      row.userMenu = true;
      return row;
    });
    const variants = Array.isArray(scan.variants) ? scan.variants : [];
    state.autoDetectedXlsxList = Array.isArray(scan.xlsx) ? scan.xlsx.map((x) => x.file_path) : [];
    if ($("designBrandName") && !$("designBrandName").value.trim() && scan.suggested_brand) {
      $("designBrandName").value = scan.suggested_brand;
      $("designBrandName").dataset.suggested = scan.suggested_brand;
    }
    const skipped = Array.isArray(scan.skipped_folders) ? scan.skipped_folders : [];
    if (skipped.length) {
      const shown = skipped.slice(0, 3).map((rel) => rel.split(/[\\/]/).filter(Boolean).pop()).join(", ");
      toast(`Se omitieron ${skipped.length} ${skipped.length === 1 ? "carpeta" : "carpetas"} (${shown}${skipped.length > 3 ? "…" : ""})`);
    }
    if ($("designImportResult")) $("designImportResult").hidden = true;
    if (state.autoDetectedXlsxList.length) {
      // Con varias variantes (Puebla / Teziutlán) jamás se auto-aplica un solo Excel
      // sobre "General": mezclaría precios de sucursales. Se sincroniza a mano.
      if (variants.length <= 1) await setPickedXlsxFile(state.autoDetectedXlsxList[0]);
      renderAutoXlsxList();
    }
    renderDesignFileList();
    renderDesignMenuTable();
    updateImportChrome();
    await runDesignAnalysis(state.pickedDesignFiles.map((row) => row.file_path));
  }

  async function pickDesignFiles() {
    const res = await withNativePicker("pick_design_files");
    const paths = res && res.ok
      ? (Array.isArray(res.paths) && res.paths.length ? res.paths : (res.path ? [res.path] : []))
      : [];
    if (!paths.length) {
      if (res && res.error && !/cancel/i.test(res.error)) toast(res.error, true);
      return;
    }
    analysisPollToken += 1;
    state.analysisJobId = null;
    state.pickedDesignFiles = paths.map(buildDesignFileRow);
    if ($("designImportResult")) $("designImportResult").hidden = true;
    if ($("designBrandName") && !$("designBrandName").value.trim()) {
      $("designBrandName").value = startOfFile(paths[0]).replace(/\.[^.]+$/, "").trim().slice(0, 96);
    }
    renderDesignFileList();
    renderDesignMenuTable();
    updateImportChrome();
    await runDesignAnalysis(paths);
  }

  async function applyDroppedDesignFiles(paths) {
    const designPaths = (paths || []).filter((p) => /\.(psd|psb|tif|tiff|ai)$/i.test(String(p)));
    if (!designPaths.length) return;
    for (const path of designPaths) {
      if (!state.pickedDesignFiles.some((r) => sameDesignPath(r.file_path, path))) {
        state.pickedDesignFiles.push(buildDesignFileRow(path));
      }
    }
    if ($("designImportResult")) $("designImportResult").hidden = true;
    if ($("designBrandName") && !$("designBrandName").value.trim()) {
      $("designBrandName").value = startOfFile(designPaths[0]).replace(/\.[^.]+$/, "").trim().slice(0, 96);
    }
    renderDesignFileList();
    renderDesignMenuTable();
    updateImportChrome();
    await runDesignAnalysis(designPaths);
  }

  window.__acNativeDropPaths = async function (paths) {
    const list = (Array.isArray(paths) ? paths : [paths])
      .filter((p) => typeof p === "string" && p.trim())
      .map((p) => p.trim());
    document.querySelectorAll(".is-dragover").forEach((el) => el.classList.remove("is-dragover"));
    if (!list.length) return;

    const designPaths = list.filter((p) => /\.(psd|psb|tif|tiff|ai)$/i.test(p));
    const excelPath = list.find((p) => /\.(xlsx|xls)$/i.test(p));
    const archivePath = list.find((p) => /\.autocarta$/i.test(p));

    if ($("importModal") && !$("importModal").hidden) {
      if (state.importView === "wizard" && state.wizardStep === 1) {
        await applyDroppedDesignFiles(designPaths);
        return;
      }
      if (state.importView === "quick" || (state.importView === "wizard" && state.wizardStep === 2)) {
        if (excelPath) {
          setPriceTab("xlsx");
          await setPickedXlsxFile(excelPath);
        }
        return;
      }
    }

    if (document.body.dataset.view === "home") {
      if (archivePath) {
        const res = await api("import_project_file", archivePath);
        if (!res || !res.ok) {
          toast((res && res.error) || "No se pudo abrir el proyecto", true);
          return;
        }
        showCenterSuccess("Proyecto cargado");
        await loadBootstrap({ openEditor: true });
        if (res.brand_code) await selectBrand(res.brand_code, true);
        return;
      }
      if (designPaths.length) {
        openNewProjectWizard();
        state.pickedDesignFiles = [];
        await applyDroppedDesignFiles(designPaths);
      }
    }
  };

  function bindDropHighlight(el) {
    if (!el) return;
    ["dragenter", "dragover"].forEach((evt) => {
      el.addEventListener(evt, (e) => {
        e.preventDefault();
        if (e.dataTransfer) e.dataTransfer.dropEffect = "copy";
        el.classList.add("is-dragover");
      });
    });
    el.addEventListener("dragleave", (e) => {
      if (e.relatedTarget && el.contains(e.relatedTarget)) return;
      el.classList.remove("is-dragover");
    });
    el.addEventListener("drop", (e) => {
      e.preventDefault();
      el.classList.remove("is-dragover");
    });
  }

  function initNativeDrop() {
    bindDropHighlight($("wizardUploadHero"));
    bindDropHighlight(document.querySelector('[data-price-panel="xlsx"]'));
    bindDropHighlight($("homeWorkspace"));
  }

  async function commitDesignImportBatch() {
    if (!state.pickedDesignFiles.length) {
      toast("Elige al menos un diseño para importar", true);
      return;
    }
    const brandName = $("designBrandName") ? $("designBrandName").value.trim() : "";
    if (!brandName) {
      toast("Escribe el nombre de tu marca", true);
      showWizardStep(3);
      if ($("designBrandName")) $("designBrandName").focus();
      return;
    }
    const files = state.pickedDesignFiles.map((row) => {
      const menu = designRowMenu(row);
      const langMode = row.langMode || "es";
      return {
        file_path: row.file_path,
        menu_type: menu,
        language: langMode.startsWith("en") ? "en" : "es",
        share_prices_with_menu: langMode === "en_share" ? menu : null,
        page_mode: row.page_mode || null,
        page_folders: row.page_mode === "root_folders" ? (row.selected_folders || []) : null,
        variant_name: row.variant_name || null,
      };
    });
    const extraCategories = state.extraCats
      .filter((entry) => String(entry.name || "").trim())
      .map((entry) => ({
        name: String(entry.name).trim(),
        pct: Number(entry.pct) || 0,
        rounding: "none",
      }));
    const config = {
      brand_name: brandName,
      primary_category: "General",
      extra_categories: extraCategories,
      currency: ($("designCurrency") ? $("designCurrency").value : "MXN").toUpperCase(),
      files,
    };

    if (state.isImporting) return;
    const btn = $("btnRunImportDesign");
    setImportBusy(true);
    if (btn) {
      btn.disabled = true;
      btn.textContent = "Importando…";
    }
    let progressTimer = null;
    try {
      progressTimer = setInterval(async () => {
        try {
          const p = await api("get_import_progress");
          if (p && p.ok && p.active && p.message && btn) {
            btn.textContent = p.message;
          }
        } catch (_e) { /* ignore */ }
      }, 600);
      const res = await api("commit_design_import_batch", state.analysisJobId, config);

      if (!res || !res.ok) {
        const box = $("designImportResult");
        if (box) {
          box.hidden = false;
          box.innerHTML = `<strong style="color:var(--danger)">No se pudo importar</strong><br/><span class="muted-note">${escapeHtml((res && res.error) || "Revisa los archivos e inténtalo de nuevo.")}</span>`;
        }
        toast((res && res.error) || "No se pudo importar el lote", true);
        return;
      }

      // Los precios del Paso 2 se aplican antes de cerrar, usando la marca recién creada.
      const priceRes = state.pendingPriceSource
        ? await applyPriceSource(res.brand_code, res.primary_category || "General")
        : null;
      const dishCount = Number(res.total_dishes) || 0;
      const successText = `Importación completada · ${dishCount} platillo${dishCount === 1 ? "" : "s"}`;

      const openImportedCarta = async () => {
        await closeImportModalAnimated();
        showCenterSuccess(successText);
        resetImportState();

        await loadBootstrap({ openEditor: true });
        if (res.brand_code) {
          await selectBrand(res.brand_code, true);
          const cat = state.categories.find((c) => String(c.code).toLowerCase() === String(res.primary_category || "").toLowerCase())
            || state.categories[0];
          if (cat) await selectCategory(cat.code);
        }
        if (priceRes && !priceRes.ok) {
          toast(priceRes.error || "No se pudieron aplicar los precios", true);
        }
      };

      const health = res.health && Array.isArray(res.health.items) ? res.health : null;
      const priceProblem = Boolean(priceRes && (
        (Array.isArray(priceRes.errors) && priceRes.errors.length)
        || (Array.isArray(priceRes.ignored) && priceRes.ignored.length)
        || Number(priceRes.matched) === 0
      ));
      const canShowHealth = Boolean(health && health.items.length > 0
        && typeof showImportHealthCard === "function");
      const continueImport = async () => {
        if (canShowHealth) {
          // Con avisos NO se cierra solo: el usuario debe leerlos antes de seguir.
          if (!showImportHealthCard(health, openImportedCarta)) await openImportedCarta();
        } else {
          await openImportedCarta();
        }
      };
      if (priceProblem && !showXlsxPriceSummaryCard($("designImportResult"), priceRes, continueImport)) {
        await continueImport();
      } else if (!priceProblem) {
        await continueImport();
      }
    } finally {
      if (progressTimer) clearInterval(progressTimer);
      setImportBusy(false);
      if (btn) {
        btn.textContent = "Crear proyecto";
        btn.disabled = !state.pickedDesignFiles.length;
      }
    }
  }

  // ---------- Event Wiring ----------
  function bindEvents() {
    // Pantalla de Inicio (Inicio / Proyectos recientes)
    if ($("btnGoHome")) {
      $("btnGoHome").addEventListener("click", () => {
        if (state.view === "home") return;
        enterHomeView(true);
      });
    }
    if ($("btnHomeNewProject")) {
      $("btnHomeNewProject").addEventListener("click", openNewProjectWizard);
    }
    if ($("btnHomeOpenArchive")) {
      $("btnHomeOpenArchive").addEventListener("click", openProjectArchive);
    }
    if ($("btnTopNewProject")) {
      $("btnTopNewProject").addEventListener("click", openNewProjectWizard);
    }
    if ($("btnTopSaveProject")) {
      $("btnTopSaveProject").addEventListener("click", () => {
        const brand = state.activeBrand;
        exportProjectArchive(brand && brand.code, brand && (brand.name || brand.code));
      });
    }
    if ($("btnDoctorHome")) {
      $("btnDoctorHome").addEventListener("click", openDoctorModal);
    }
    if ($("chkSkipHome")) {
      $("chkSkipHome").addEventListener("change", (e) => {
        state.skipHomeOnStart = !!e.target.checked;
        scheduleUiStateSave();
      });
    }
    if ($("btnHomeShowAll")) {
      $("btnHomeShowAll").addEventListener("click", async () => {
        state.homeShowingAll = !state.homeShowingAll;
        const limit = state.homeShowingAll ? 50 : 5;
        const res = await api("list_recent_projects", limit);
        if (res && res.ok) {
          state.recentProjects = res.projects || [];
          state.totalBrands = res.total_brands ?? state.brands.length;
        }
        renderHomeProjects(true);
      });
    }

    // View switcher (siempre sale del modo mover al cambiar de vista)
    document.querySelectorAll("[data-switch-view]").forEach((btn) => {
      btn.addEventListener("click", () => switchView(btn.dataset.switchView));
    });

    $("btnToggleSheetPreview").addEventListener("click", () => setSheetProofOpen(!state.sheetProofOpen));
    $("btnSheetProofClose").addEventListener("click", () => setSheetProofOpen(false));
    $("btnSheetProofExpand").addEventListener("click", () => {
      const context = sheetProofContextForSelection();
      if (context && context.meta) jumpFromSheetToDish(context.selection.row, context.meta);
    });

    // Brand selector
    $("brandSelect").addEventListener("change", (e) => selectBrand(e.target.value, false));

    // ICC dropdown (actualiza vista previa al instante)
    $("iccSelect").addEventListener("change", async (e) => {
      state.activeIcc = e.target.value;
      $("expIccSelect").value = state.activeIcc;
      updateIccPickerSelection();
      if (state.view === "preview") await renderLiveProof();
      else scheduleSheetProof(60);
      scheduleUiStateSave();
    });
    if ($("btnIccPicker")) {
      $("btnIccPicker").addEventListener("click", (e) => {
        e.stopPropagation();
        toggleIccPicker();
      });
    }
    if ($("iccPickerPop")) {
      $("iccPickerPop").addEventListener("click", (e) => {
        const opt = e.target.closest("[data-icc-value]");
        if (!opt) return;
        e.stopPropagation();
        selectIccProfile(opt.dataset.iccValue);
      });
    }
    document.addEventListener("click", (e) => {
      if (!e.target.closest("#iccPicker") && !e.target.closest("#iccPickerPop")) closeIccPicker();
    });
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape") closeIccPicker();
    });

    // Zoom estilo Photoshop: Ctrl/Alt + rueda (incluido pinza) acerca hacia el cursor;
    // rueda normal mueve la cámara y Espacio/clic central arrastra sin transición.
    $("btnZoomReset").addEventListener("click", () => {
      setProofInteracting(false);
      state.panX = 0;
      state.panY = 0;
      setZoom(1.0);
    });

    const stage = $("proofingStage");
    stage.addEventListener("wheel", (e) => {
      e.preventDefault();
      if (e.ctrlKey || e.altKey) {
        const delta = normalizeWheelDelta(e, "deltaY");
        if (!delta) return;
        pulseProofInteracting(180, "is-zooming");
        setZoom(state.zoom * Math.exp(-delta * 0.0025), e.clientX, e.clientY, true);
        return;
      }
      pulseProofInteracting(180, "is-panning");
      if (e.shiftKey) {
        state.panX -= normalizeWheelDelta(e, "deltaY");
        state.panY -= normalizeWheelDelta(e, "deltaX");
      } else {
        state.panY -= normalizeWheelDelta(e, "deltaY");
        state.panX -= normalizeWheelDelta(e, "deltaX");
      }
      scheduleZoomTransform();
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
      const canPan = e.button === 1 || (e.button === 0 && (state.spaceHeld || state.zoom > 1));
      if (!canPan || (e.button === 0 && e.target.closest(".link-row-hit, .link-price-x-handle, .link-spacing-handle"))) return;
      e.preventDefault();
      dragging = true;
      dragStartX = e.clientX - state.panX;
      dragStartY = e.clientY - state.panY;
      stage.classList.add("is-dragging");
      $("specimenFrame").classList.add("is-dragging");
      setProofInteracting(true);
    });
    stage.addEventListener("auxclick", (e) => {
      if (e.button === 1) e.preventDefault();
    });
    window.addEventListener("mousemove", (e) => {
      if (!dragging) return;
      state.panX = e.clientX - dragStartX;
      state.panY = e.clientY - dragStartY;
      scheduleZoomTransform();
    });
    const stopPan = () => {
      if (!dragging) return;
      dragging = false;
      applyZoomTransform();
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
    if ($("btnLinkUndo")) $("btnLinkUndo").addEventListener("click", runLinkUndo);
    if ($("btnLinkRedo")) $("btnLinkRedo").addEventListener("click", runLinkRedo);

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
        const context = currentLinkContext(grp.group_id);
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
            await nudgeGroupSpacing(grp.group_id, pendingDelta, context);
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

    $("btnLinksReset").addEventListener("click", resetLinkGroup);

    // Alcance del movimiento: producto individual | bloque completo
    document.querySelectorAll("[data-link-scope]").forEach((btn) => {
      btn.addEventListener("click", () => setLinkMoveMode(btn.dataset.linkScope));
    });

    // Precisión numérica del producto seleccionado
    const precisionIds = ["linkOffX", "linkOffY", "linkOffPriceX"];
    precisionIds.forEach((id) => {
      const input = $(id);
      if (!input) return;
      input.addEventListener("change", applyLinkPrecisionOffsets);
      input.addEventListener("keydown", (e) => {
        if (e.key !== "Enter") return;
        e.preventDefault();
        input.blur();
      });
    });

    if ($("btnLinkAlignPrices")) $("btnLinkAlignPrices").addEventListener("click", () => alignLinkGroupTo("prices_x"));
    if ($("btnLinkAlignDishes")) $("btnLinkAlignDishes").addEventListener("click", () => alignLinkGroupTo("dishes_x"));
    if ($("btnLinkAlignBaseline")) $("btnLinkAlignBaseline").addEventListener("click", alignPricesToDishesOnPage);
    if ($("btnQuickAlignBaseline")) $("btnQuickAlignBaseline").addEventListener("click", alignPricesToDishesOnPage);
    if ($("btnLinksResetPair")) $("btnLinksResetPair").addEventListener("click", resetSelectedLinkPair);

    // Micro-ajuste con flechas (Shift = 10 px, Alt + Izq/Der = solo precio en X)
    document.addEventListener("keydown", (e) => {
      const el = document.activeElement;
      if (el && (el.tagName === "INPUT" || el.tagName === "TEXTAREA" || el.tagName === "SELECT")) return;
      if (e.ctrlKey || e.metaKey) return;
      handleLinkArrowNudge(e);
    }, true);

    // Guías toggle
    $("btnGuides").addEventListener("click", async () => {
      state.guidesEnabled = !state.guidesEnabled;
      $("btnGuides").classList.toggle("is-active", state.guidesEnabled);
      $("btnGuides").setAttribute("aria-pressed", state.guidesEnabled ? "true" : "false");
      if (typeof syncQuickAlignBaselineBtn === "function") syncQuickAlignBaselineBtn();
      await loadAndRenderGuides();
    });

    // Comparador original (mantener presionado) + resaltar cambios en vivo
    const btnCompare = $("btnCompareOriginal");
    if (btnCompare) {
      btnCompare.addEventListener("mousedown", (e) => {
        if (e.button !== 0) return;
        e.preventDefault();
        setShowOriginal(true);
      });
      ["mouseup", "mouseleave"].forEach((ev) =>
        btnCompare.addEventListener(ev, () => setShowOriginal(false))
      );
    }
    window.addEventListener("mouseup", () => { if (state.showOriginal) setShowOriginal(false); });
    window.addEventListener("blur", () => { if (state.showOriginal) setShowOriginal(false); });

    window.addEventListener("keydown", (e) => {
      if (e.code !== "Backslash" || state.view !== "preview") return;
      const tag = document.activeElement && document.activeElement.tagName;
      if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return;
      if (document.querySelector(".modal-backdrop:not([hidden])")) return;
      e.preventDefault();
      setShowOriginal(true);
    });
    window.addEventListener("keyup", (e) => {
      if (e.code === "Backslash") setShowOriginal(false);
    });

    // Complementos enlazados
    $("btnToggleGlobals").addEventListener("click", () => openModal("globalsModal"));
    document.querySelectorAll("[data-globals-tab]").forEach((btn) => {
      btn.addEventListener("click", () => selectGlobalsTab(btn.dataset.globalsTab));
    });
    if ($("globalsTextsList")) {
      $("globalsTextsList").addEventListener("input", onGlobalTextInput);
      $("globalsTextsList").addEventListener("click", onGlobalTextClick);
    }

    // Modals close
    document.querySelectorAll("[data-close-modal]").forEach((btn) => {
      btn.addEventListener("click", () => closeModal(btn.dataset.closeModal));
    });
    // Cualquier modal recupera el cierre con clic fuera si no está escribiendo.
    document.querySelectorAll(".modal-backdrop").forEach((bd) => {
      bd.addEventListener("click", (e) => {
        if (e.target === bd && canCloseModal(bd)) closeModal(bd.id);
      });
    });

    // Nueva tarifa / sucursal / canal
    document.querySelectorAll("[data-variant-preset]").forEach((chip) => {
      chip.addEventListener("click", () => {
        $("variantName").value = chip.dataset.variantPreset || "";
        $("variantPct").value = chip.dataset.pct || "0";
        $("variantName").focus();
      });
    });
    $("btnCreateVariant").addEventListener("click", createVariant);
    $("variantName").addEventListener("keydown", (e) => {
      if (e.key === "Enter") { e.preventDefault(); createVariant(); }
    });

    // Agregar / eliminar filas y columnas de la Hoja de Cálculo
    $("btnAddRow").addEventListener("click", openAddProductModal);
    $("btnAddColumn").addEventListener("click", openVariantModal);
    $("btnCreateProduct").addEventListener("click", createProductFromModal);
    $("newProductName").addEventListener("keydown", (e) => {
      if (e.key === "Enter") { e.preventDefault(); $("newProductPrice").focus(); }
    });
    $("newProductPrice").addEventListener("keydown", (e) => {
      if (e.key === "Enter") { e.preventDefault(); createProductFromModal(); }
    });

    // Zoom de la hoja (- 100% + y Ctrl + rueda)
    $("sheetZoomOut").addEventListener("click", () => setSheetZoom(state.sheetZoom - 0.05));
    $("sheetZoomIn").addEventListener("click", () => setSheetZoom(state.sheetZoom + 0.05));
    $("sheetGridWrap").addEventListener("wheel", (e) => {
      if (!e.ctrlKey) return;
      e.preventDefault();
      setSheetZoom(state.sheetZoom + (e.deltaY < 0 ? 0.05 : -0.05));
    }, { passive: false });

    // Confirmación de salida de la aplicación
    $("btnCloseDiscardExit").addEventListener("click", async () => {
      const res = await api("confirm_app_close", null, true);
      closeModal("closeConfirmModal");
      if (res && res.ok === false) toast(res.error || "No se pudo cerrar la aplicación", true);
    });
    $("btnCloseConfirmExit").addEventListener("click", async () => {
      const res = await api("confirm_app_close", null, false);
      closeModal("closeConfirmModal");
      if (res && res.ok === false) toast(res.error || "No se pudo cerrar la aplicación", true);
    });

    // Export modal triggers (avisa si hay faltas de ortografía sin revisar)
    const openExportGuarded = () => {
      resetExportOptions();
      focusExportPreviewOnCurrentPage();
      openModal("exportModal");
      syncExportTifDemoNotice();
      updateExportSpellingGate();
      syncExportTextFixesNote();
      refreshExportPreflight();
      queueExportPreviewRefresh(0);
    };
    $("btnOpenExportPreview").addEventListener("click", openExportGuarded);
    $("btnOpenExportSheet").addEventListener("click", openExportGuarded);
    $("expConfirmSpelling").addEventListener("change", syncExportGate);
    if ($("expConfirmMissingFonts")) {
      $("expConfirmMissingFonts").addEventListener("change", syncExportGate);
    }
    document.querySelectorAll('input[name="exportScope"]').forEach((r) => {
      r.addEventListener("change", () => {
        $("pageRangeRow").hidden = r.value !== "page_range" || !r.checked;
        refreshExportPreflight();
      });
    });
    ["expPageFrom", "expPageTo"].forEach((id) => {
      const input = $(id);
      if (input) {
        input.addEventListener("change", refreshExportPreflight);
        input.addEventListener("input", refreshExportPreflight);
      }
    });
    $("expCategorySelect").addEventListener("change", refreshExportPreflight);
    $("expIccSelect").addEventListener("change", refreshExportPreflight);
    $("btnRunExport").addEventListener("click", runExport);
    if ($("exportRelinkNotice")) {
      // El botón se repinta con el preflight: delegamos el clic en el contenedor.
      $("exportRelinkNotice").addEventListener("click", (ev) => {
        if (ev.target && ev.target.closest && ev.target.closest("#btnRelinkMastersExport")) {
          relinkMastersFromExport();
        }
      });
    }
    bindExportPreviewUI();
    if ($("btnGoFixSpelling")) $("btnGoFixSpelling").addEventListener("click", goFixFirstSpelling);

    // Vista rápida multipágina: popup de consecuencias reales
    if ($("btnQuickPreviewInfo")) $("btnQuickPreviewInfo").addEventListener("click", openQuickPreviewInfo);
    if ($("btnQuickInfoClose")) $("btnQuickInfoClose").addEventListener("click", () => closeModal("quickPreviewInfoModal"));
    if ($("btnQuickInfoCloseTop")) $("btnQuickInfoCloseTop").addEventListener("click", () => closeModal("quickPreviewInfoModal"));
    if ($("btnQuickInfoCompile")) $("btnQuickInfoCompile").addEventListener("click", compileQuickPreviewBackgrounds);

    ["expFmtJpg", "expFmtPdf", "expFmtTif"].forEach((id) => {
      const el = $(id);
      if (el) el.addEventListener("change", () => {
        syncExportFontFallbackBox();
        syncPrepressState();
        syncExportGate();
        if (id === "expFmtTif") refreshExportPreflight();
      });
    });

    // Preprensa PDF: preset rápido + cualquier ajuste manual pasa a "Personalizado".
    if ($("expPrepressPreset")) {
      $("expPrepressPreset").addEventListener("change", () => {
        applyPrepressPreset($("expPrepressPreset").value);
      });
    }
    ["expBleedMm", "expBleedMode", "expCropMarks", "expRegMarks", "expPageInfo"].forEach((id) => {
      const el = $(id);
      if (!el) return;
      el.addEventListener("change", () => {
        if ($("expPrepressPreset")) $("expPrepressPreset").value = "custom";
      });
    });
    if ($("btnSwitchJpgOnly")) {
      $("btnSwitchJpgOnly").addEventListener("click", () => {
        if ($("expFmtPdf")) $("expFmtPdf").checked = false;
        if ($("expFmtTif")) $("expFmtTif").checked = false;
        if ($("expFmtJpg")) $("expFmtJpg").checked = true;
        if ($("chkAllowFontFallbackJpg")) $("chkAllowFontFallbackJpg").checked = true;
        syncExportFontFallbackBox();
        syncPrepressState();
      });
    }

    // Reemplazo de fuentes (modal estilo Photoshop)
    if ($("btnOpenFontReplace")) $("btnOpenFontReplace").addEventListener("click", openFontReplaceModal);
    if ($("btnExportFontReplace")) {
      $("btnExportFontReplace").addEventListener("click", () => {
        closeModal("exportModal");
        openFontReplaceModal();
      });
    }
    if ($("fontSourceFamily")) {
      $("fontSourceFamily").addEventListener("change", () => {
        state.pendingFontOverrides = collectPendingFontOverrides();
        previewFontFamilyMapping();
      });
    }
    if ($("fontTargetFamily")) $("fontTargetFamily").addEventListener("change", previewFontFamilyMapping);
    if ($("btnApplyFamilyMapping")) $("btnApplyFamilyMapping").addEventListener("click", applyFontFamilyMappingToPending);
    if ($("fontBreakRule")) {
      $("fontBreakRule").addEventListener("change", () => {
        const ruleBroken = !!$("fontBreakRule").checked;
        document.querySelectorAll("#fontReplaceTableBody tr[data-source-font]").forEach((tr) => {
          const font = fontUsedList().find((f) => f.source_font === tr.dataset.sourceFont);
          const famSel = tr.querySelector(".font-row-family");
          const styleSel = tr.querySelector(".font-row-style");
          if (!font || !famSel || !styleSel) return;
          fillFontStyleSelect(styleSel, famSel.value, font, styleSel.value, ruleBroken, tr.querySelector(".font-row-note"));
          refreshFontRowStatus(tr);
        });
        state.pendingFontOverrides = collectPendingFontOverrides();
      });
    }
    if ($("btnApplyFontOverrides")) $("btnApplyFontOverrides").addEventListener("click", () => saveFontOverrides(false));
    if ($("btnFontBreakCancel")) {
      $("btnFontBreakCancel").addEventListener("click", () => {
        state.fontBreakConfirmed = false;
        if ($("fontStyleBreakWarn")) $("fontStyleBreakWarn").hidden = true;
      });
    }
    if ($("btnFontBreakConfirm")) {
      $("btnFontBreakConfirm").addEventListener("click", () => {
        state.fontBreakConfirmed = true;
        if ($("fontStyleBreakWarn")) $("fontStyleBreakWarn").hidden = true;
        saveFontOverrides(true);
      });
    }
    if ($("btnResetFontOverrides")) $("btnResetFontOverrides").addEventListener("click", resetFontOverrides);

    // Unificar platillos entre variantes / idiomas
    if ($("btnOpenUnifyVariants")) $("btnOpenUnifyVariants").addEventListener("click", openUnifyVariantsModal);
    if ($("unifySourceSelect")) $("unifySourceSelect").addEventListener("change", loadUnifyVariantsPreview);
    if ($("unifyTargetSelect")) $("unifyTargetSelect").addEventListener("change", loadUnifyVariantsPreview);
    if ($("unifySelectAll")) $("unifySelectAll").addEventListener("change", onUnifySelectAllChange);
    if ($("unifyList")) $("unifyList").addEventListener("change", onUnifyVariantsListChange);
    if ($("unifySearchInput")) $("unifySearchInput").addEventListener("input", filterUnifyVariantsList);
    if ($("unifyList")) $("unifyList").addEventListener("click", (event) => {
      const button = event.target.closest(".unify-target-search-btn");
      if (button) openUnifyTargetPicker(button);
    });
    if ($("unifyTargetPicker")) {
      const picker = $("unifyTargetPicker");
      picker.addEventListener("click", (event) => {
        const option = event.target.closest("[data-unify-target-id]");
        if (!option) return;
        const select = picker._unifySelect;
        if (!select) return;
        select.value = option.dataset.unifyTargetId || "";
        onUnifyVariantsListChange({ target: select });
        closeUnifyTargetPicker();
      });
      const input = picker.querySelector(".unify-picker-input");
      if (input) {
        input.addEventListener("input", renderUnifyTargetPickerOptions);
        input.addEventListener("keydown", (event) => {
          if (event.key === "Escape") {
            event.preventDefault();
            event.stopPropagation();
            closeUnifyTargetPicker();
          } else if (event.key === "Enter") {
            event.preventDefault();
            const options = picker.querySelector(".unify-picker-options");
            const first = options && Array.from(options.querySelectorAll("[data-unify-target-id]")).find((option) => option.dataset.unifyTargetId);
            if (first) first.click();
          }
        });
      }
    }
    document.addEventListener("click", (event) => {
      const picker = $("unifyTargetPicker");
      if (!picker || picker.hidden || picker.contains(event.target) || event.target.closest(".unify-target-search-btn")) return;
      closeUnifyTargetPicker();
    });
    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape") closeUnifyTargetPicker();
    });
    if ($("btnApplyUnifyVariants")) $("btnApplyUnifyVariants").addEventListener("click", applyUnifyVariants);

    // Importación: asistente de 3 pasos / actualización rápida de precios
    if ($("btnOpenAuditSheet")) $("btnOpenAuditSheet").addEventListener("click", openAuditModal);
    if ($("auditTabs")) {
      $("auditTabs").addEventListener("click", (e) => {
        const btn = e.target.closest("[data-audit-tab]");
        if (btn) selectAuditTab(btn.dataset.auditTab);
      });
    }
    if ($("auditBody")) $("auditBody").addEventListener("change", onAuditBodyChange);
    if ($("auditBody")) $("auditBody").addEventListener("input", onAuditBodyInput);
    if ($("auditBody")) $("auditBody").addEventListener("click", onAuditActionClick);
    if ($("auditBody")) $("auditBody").addEventListener("click", onExcelSyncClick);
    if ($("btnAuditRefresh")) $("btnAuditRefresh").addEventListener("click", runAudit);
    if ($("btnAuditSave")) $("btnAuditSave").addEventListener("click", saveAuditFixes);
    if ($("btnAuditWalkPrev")) $("btnAuditWalkPrev").addEventListener("click", () => stepAuditWalk(-1));
    if ($("btnAuditWalkNext")) $("btnAuditWalkNext").addEventListener("click", () => stepAuditWalk(1));
    if ($("btnAuditWalkBack")) $("btnAuditWalkBack").addEventListener("click", returnToAuditModal);
    if ($("btnAuditWalkClose")) $("btnAuditWalkClose").addEventListener("click", closeAuditWalkBar);
    if ($("btnOpenImportPreview")) $("btnOpenImportPreview").addEventListener("click", () => openImportQuick("xlsx"));
    if ($("btnOpenImportSheet")) $("btnOpenImportSheet").addEventListener("click", () => openImportQuick("xlsx"));
    if ($("btnEmptyImport")) $("btnEmptyImport").addEventListener("click", openImportWizard);
    if ($("btnShowManage")) $("btnShowManage").addEventListener("click", openManageView);
    if ($("btnManageBack")) $("btnManageBack").addEventListener("click", closeManageView);
    if ($("btnDeleteBrand")) $("btnDeleteBrand").addEventListener("click", deleteActiveBrand);

    if ($("btnWizNext1")) $("btnWizNext1").addEventListener("click", () => {
      if (state.pickedDesignFiles.length) showWizardStep(2);
    });
    if ($("btnWizBack")) $("btnWizBack").addEventListener("click", () => showWizardStep(Math.max(1, state.wizardStep - 1)));
    if ($("btnWizNext2")) $("btnWizNext2").addEventListener("click", () => showWizardStep(3));
    if ($("btnWizSkipExcel")) $("btnWizSkipExcel").addEventListener("click", () => {
      clearPendingPriceData();
      showWizardStep(3);
    });
    if ($("btnPickDesignFile")) $("btnPickDesignFile").addEventListener("click", pickDesignFiles);
    if ($("btnPickProjectFolder")) $("btnPickProjectFolder").addEventListener("click", pickProjectFolder);
    if ($("btnAddExtraCat")) $("btnAddExtraCat").addEventListener("click", addExtraCategory);
    if ($("btnRunImportDesign")) $("btnRunImportDesign").addEventListener("click", commitDesignImportBatch);
    if ($("btnClearDesignFiles")) $("btnClearDesignFiles").addEventListener("click", clearDesignFiles);
    if ($("btnQuickAddDesign")) $("btnQuickAddDesign").addEventListener("click", openImportWizard);

    document.querySelectorAll("[data-price-tab]").forEach((btn) => {
      btn.addEventListener("click", () => setPriceTab(btn.dataset.priceTab));
    });
    if ($("btnPickXlsx")) $("btnPickXlsx").addEventListener("click", chooseXlsxFile);
    if ($("btnClearXlsx")) $("btnClearXlsx").addEventListener("click", clearXlsxSelection);
    if ($("xlsxSheets")) $("xlsxSheets").addEventListener("change", onXlsxSheetsChange);
    if ($("xlsxImportResult")) {
      $("xlsxImportResult").addEventListener("click", (e) => {
        if (e.target.closest("[data-xlsx-close]")) closeModal("importModal");
      });
    }
    if ($("btnClearMiniGrid")) $("btnClearMiniGrid").addEventListener("click", resetMiniGrid);
    if ($("btnApplyPrices")) $("btnApplyPrices").addEventListener("click", applyQuickPrices);

    if ($("pasteMiniGrid")) {
      $("pasteMiniGrid").addEventListener("input", (e) => {
        const input = e.target.closest("[data-mini-field]");
        if (!input) return;
        const tr = input.closest("tr");
        const row = state.miniGridRows[Number(tr.dataset.miniRow)];
        if (!row) return;
        row[input.dataset.miniField] = input.value;
        if (input.value.trim()) state.pendingPriceSource = "paste";
        syncPasteTextarea();
      });
      $("pasteMiniGrid").addEventListener("click", (e) => {
        const btn = e.target.closest("[data-mini-del]");
        if (!btn) return;
        const row = state.miniGridRows[Number(btn.dataset.miniDel)];
        if (!row) return;
        row.name = "";
        row.price = "";
        renderMiniGrid();
        syncPasteTextarea();
      });
      $("pasteMiniGrid").addEventListener("paste", (e) => {
        const text = (e.clipboardData || window.clipboardData).getData("text");
        if (!text || !text.trim()) return;
        const singleCellPaste = !/\t|\n|\r/.test(text.trim())
          && e.target && e.target.closest("[data-mini-field]")
          && hasMiniGridData();
        if (singleCellPaste) return;
        e.preventDefault();
        const info = fillMiniGridFromText(text);
        if (info && info.appended) {
          toast(`Se agregaron ${info.added} filas (total: ${info.total}). Puedes pegar otro bloque o aplicar.`);
        }
      });
    }

    document.addEventListener("click", (e) => {
      if (!e.target.closest("[data-design-menu-wrap]")) closeDesignMenuPops();
    });
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape") closeDesignMenuPops();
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
              if (typeof noteSheetPriceEdited === "function") noteSheetPriceEdited(cell.product_price_id, res.new_price);
              changed += 1;
            }
          }
        }
        if (changed) {
          renderSheetGrid();
          updateSheetSelectionVisuals();
          scheduleSheetProof(180, true);
          loadOverflowFlags();
          toast(`Redondeo aplicado a ${changed} ${changed === 1 ? "celda" : "celdas"}`, false, "rounding");
          return;
        }
      }
      toast(
        nextOn
          ? "Redondeo activado (aplica en nuevas fórmulas o celdas seleccionadas)"
          : "Redondeo desactivado (precios exactos)",
        false,
        "rounding"
      );
    });

    $("btnUndo").addEventListener("click", runUndo);
    $("btnRedo").addEventListener("click", runRedo);

    if ($("btnCancelExport")) {
      $("btnCancelExport").addEventListener("click", async () => {
        const btn = $("btnCancelExport");
        if (btn) btn.disabled = true;
        const text = $("exportProgressText");
        if (text) text.textContent = "Cancelando exportación…";
        await api("cancel_export");
      });
    }

    const focusFormulaOperator = (prefix, suffix = "") => {
      const input = $("formulaInput");
      if (!input) return;
      input.value = `${prefix}${suffix}`;
      formulaInputUserEdited = true;
      input.focus();
      input.setSelectionRange(prefix.length, prefix.length);
      input.dispatchEvent(new Event("input"));
    };

    $("btnPercent").addEventListener("click", () => {
      focusFormulaOperator("+", "%");
    });
    $("btnPlus").addEventListener("click", () => {
      focusFormulaOperator("+");
    });
    $("btnMinus").addEventListener("click", () => {
      focusFormulaOperator("-");
    });
    $("btnAutosuma").addEventListener("click", () => {
      if (!state.selectedCells.length) {
        toast("Selecciona un rango de celdas para ver su suma");
        return;
      }
      const sum = state.selectedCells.reduce((acc, c) => acc + (parseNumeric(c.entry && c.entry.active_price) || 0), 0);
      toast(`Suma de la selección: ${formatMoney(sum)}`);
      scheduleSheetProof(180);
    });

    $("btnApplyFormula").addEventListener("click", async () => {
      if (!$("formulaInput").value.trim()) return;
      const ok = await applyFormulaToSelection($("formulaInput").value.trim());
      if (ok) {
        formulaInputUserEdited = false;
        $("formulaInput").blur();
        scheduleSheetProof(0, true);
      }
    });

    $("formulaInput").addEventListener("keydown", async (e) => {
      if (e.key === "Enter") {
        const expr = $("formulaInput").value.trim();
        if (!expr) return;
        const single = state.selectedCells.length === 1;
        const start = state.selStart ? { ...state.selStart } : null;
        const ok = await applyFormulaToSelection(expr);
        if (ok) {
          formulaInputUserEdited = false;
          $("formulaInput").blur();
        }
        if (ok && single && start) {
          const nextR = nextVisibleSheetRow(start.r);
          if (nextR !== -1) {
            state.selStart = { r: nextR, c: start.c };
            state.selEnd = { r: nextR, c: start.c };
            updateSheetSelectionVisuals();
            const nextTd = document.querySelector(`#sheetTableBody td.cell-editable[data-r="${nextR}"][data-c="${start.c}"]`);
            if (nextTd) nextTd.scrollIntoView({ block: "nearest", inline: "nearest" });
          }
        }
        if (ok) scheduleSheetProof(single ? 60 : 180, true);
      } else if (e.key === "Escape") {
        formulaInputUserEdited = false;
        $("formulaInput").blur();
      }
    });
    $("formulaInput").addEventListener("blur", () => {
      formulaInputUserEdited = false;
    });

    // Vista previa en vivo del resultado antes de Enter (P2-2)
    let formulaPreviewTimer = null;
    $("formulaInput").addEventListener("input", () => {
      const input = $("formulaInput");
      let rawVal = input.value;
      const normalized = rawVal.replace(/^\+\s*-/, "-").replace(/%+$/, (m) => (m.length > 1 ? "%" : m));
      if (normalized !== rawVal) {
        const pos = Math.max(0, (input.selectionStart || normalized.length) - (rawVal.length - normalized.length));
        input.value = normalized;
        try { input.setSelectionRange(pos, pos); } catch (_e) {}
      }
      formulaInputUserEdited = true;
      clearTimeout(formulaPreviewTimer);
      const badge = $("formulaPreviewBadge");
      const expr = $("formulaInput").value.trim();
      const isRelative = /^[+\-]/.test(expr) || /%$/.test(expr);
      const bridge = bridgeApi();
      if (!expr || !state.selectedCells.length) {
        badge.hidden = true;
        return;
      }
      if (sheetFormulaHasRefs(expr)) {
        try {
          const value = evaluateSheetFormula(expr, state.selectedCells[0].r);
          badge.textContent = `→ ${formatMoney(value)}`;
          badge.hidden = false;
        } catch (_e) {
          badge.hidden = true;
        }
        return;
      }
      if (!bridge || typeof bridge.preview_formula_live !== "function") {
        badge.hidden = true;
        return;
      }
      formulaPreviewTimer = setTimeout(async () => {
        const cell = state.selectedCells[0];
        const origBase = parseNumeric(cell.entry && cell.entry.base_price);
        const active = parseNumeric(cell.entry && cell.entry.active_price);
        const base = isRelative ? (origBase ?? active) : active;
        const res = await api("preview_formula_live", expr, base, isRelative ? base : origBase, state.roundingRule);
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
        scheduleSheetProof(140);
      });
    });

    const pageFilterEl = $("sheetPageFilter");
    if (pageFilterEl) {
      pageFilterEl.addEventListener("change", () => {
        state.sheetPageFilter = pageFilterEl.value || "all";
        pageFilterEl.classList.toggle("is-active", state.sheetPageFilter !== "all");
        renderSheetGrid();
        updateSheetSelectionVisuals();
        scheduleSheetProof(140);
      });
    }

    let searchTimer = null;
    $("sheetSearch").addEventListener("input", () => {
      clearTimeout(searchTimer);
      searchTimer = setTimeout(() => loadMultiCategorySheet(), 180);
    });

    // Atajos globales por prioridad: popover → page-jump → modal → Modo mover; luego Undo/Redo.
    document.addEventListener("keydown", async (e) => {
      if (e.key === "Escape") {
        if (activePortionPop) {
          closePortionPopover();
          e.preventDefault();
          return;
        }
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
          if (canCloseModal(modal)) closeModal(modal.id);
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

      if (await handleLinkHistoryShortcut(e)) return;
      if (!(e.ctrlKey || e.metaKey)) return;
      const el = document.activeElement;
      const isTextControl = !!(el && (el.tagName === "INPUT" || el.tagName === "TEXTAREA" || el.tagName === "SELECT"));
      const allowSheetUndoFromFormula = state.view === "sheet"
        && el
        && el.id === "formulaInput"
        && !formulaInputUserEdited;
      if (isTextControl && !allowSheetUndoFromFormula) return;
      const k = String(e.key || "").toLowerCase();
      if (k === "z" && !e.shiftKey) {
        e.preventDefault();
        if (allowSheetUndoFromFormula) el.blur();
        await runUndo();
        return;
      }
      if (k === "y" || (k === "z" && e.shiftKey)) {
        e.preventDefault();
        if (allowSheetUndoFromFormula) el.blur();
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

      if (!mod && !e.altKey && (key === "F2" || key === "%" || /^[0-9=+\-.]$/.test(key))) {
        if (state.selectedCells.length > 1 && key !== "F2") {
          const fInput = $("formulaInput");
          if (fInput) {
            e.preventDefault();
            fInput.value = key === "%" ? "+%" : key;
            fInput.focus();
            const pos = key === "%" ? 1 : fInput.value.length;
            try { fInput.setSelectionRange(pos, pos); } catch (_err) {}
            fInput.dispatchEvent(new Event("input", { bubbles: true }));
            return;
          }
        }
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
      toast(state.selectedCells.length === 1 ? "Copiada 1 celda" : `Copiadas ${state.selectedCells.length} celdas`, false, "copy_cells");
    });

    // Ctrl+V directo: pega una matriz desde Excel en las celdas seleccionadas.
    document.addEventListener("paste", (e) => {
      if (state.view !== "sheet") return;
      if (document.querySelector(".modal-backdrop:not([hidden])")) return;
      const el = document.activeElement;
      const tag = el && el.tagName;
      const isInlineEditor = !!(el && el.classList && el.classList.contains("sheet-inline-input"));
      if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") {
        if (!isInlineEditor) return;
      }
      const text = (e.clipboardData || window.clipboardData).getData("text");
      if (!text || !text.trim()) return;
      if (isInlineEditor) {
        if (!/[\t\r\n]/.test(text)) return;
        const td = el.closest("td.cell-editable");
        if (td) {
          state.selStart = { r: Number(td.dataset.r), c: Number(td.dataset.c) };
          state.selEnd = { r: state.selStart.r, c: state.selStart.c };
        }
      }
      if (state.selStart || state.selectedCells.length) {
        e.preventDefault();
        pasteGridIntoSheet(text);
        return;
      }
      e.preventDefault();
      openImportQuick("paste");
      fillMiniGridFromText(text);
    });

    // Doctor modal actions
    $("btnDoctorStatus").addEventListener("click", openDoctorModal);
    $("btnSaveSnapshot").addEventListener("click", saveSnapshotVersion);
    $("snapNameInput").addEventListener("keydown", (e) => {
      if (e.key === "Enter") { e.preventDefault(); saveSnapshotVersion(); }
    });
    $("btnRebindMasters").addEventListener("click", async () => {
      const f = await withNativePicker("pick_folder");
      if (!f.ok || !f.path) return;
      const res = await api("rebind_masters_folder", f.path);
      if (res.ok) { toast("Carpeta de diseños vinculada"); openDoctorModal(); }
      else { toast(res.error || "No se pudo ubicar la carpeta", true); }
    });
    if ($("btnPickPhotoshopExe")) {
      $("btnPickPhotoshopExe").addEventListener("click", async () => {
        const f = await withNativePicker("pick_photoshop_exe");
        if (!f.ok || !f.path) return;
        const res = await api("set_photoshop_exe", f.path);
        if (res.ok) {
          state.photoshopAvailable = true;
          if (res.render_engine) syncRenderEngineUi(res.render_engine);
          else {
            const engineInfo = await api("get_render_engine_status");
            if (engineInfo && engineInfo.ok !== false) syncRenderEngineUi(engineInfo.render_engine || engineInfo);
          }
          toast("Photoshop vinculado correctamente");
          openDoctorModal();
        } else {
          toast(res.error || "No se pudo vincular Photoshop.exe", true);
        }
      });
    }
    if ($("renderEngineSelect")) {
      $("renderEngineSelect").addEventListener("change", async (e) => {
        const res = await api("set_render_engine", e.target.value);
        if (!res || res.ok === false) {
          toast((res && res.error) || "No se pudo cambiar cómo se generan las imágenes", true);
          return;
        }
        syncRenderEngineUi(res.render_engine || res);
        const labels = { auto: "Automático", photoshop: "Solo Photoshop", native: "Sin Photoshop" };
        toast(`Cómo se generan las imágenes: ${labels[e.target.value] || e.target.value}`);
      });
    }
    $("btnBackupZip").addEventListener("click", async () => {
      const res = await api("backup_workspace_zip");
      if (res.ok) toast(`Copia de seguridad creada: ${res.zip || "backups/"}`);
      else toast(res.error || "No se pudo guardar la copia", true);
    });
    $("btnExportProjectArchive").addEventListener("click", () => {
      const brand = state.activeBrand;
      exportProjectArchive(brand && brand.code, brand && brand.name);
    });
    $("btnDiagZip").addEventListener("click", async () => {
      const res = await api("export_diagnostic_zip");
      if (res.ok) toast(`Reporte de soporte guardado: ${res.zip}`);
      else toast(res.error || "No se pudo exportar el reporte", true);
    });
    if ($("btnCleanupCache")) {
      $("btnCleanupCache").addEventListener("click", async () => {
        const btn = $("btnCleanupCache");
        btn.disabled = true;
        try {
          const res = await api("cleanup_caches");
          if (!res || res.ok === false) {
            toast((res && res.error) || "No se pudo liberar la caché", true);
            return;
          }
          const freedMb = Number(res.freed_mb) || 0;
          toast(freedMb > 0.05
            ? `Caché liberada: ${freedMb.toFixed(1)} MB`
            : "No había caché antiguo por limpiar");
          await openDoctorModal();
        } catch (err) {
          toast("No se pudo liberar la caché", true);
        } finally {
          btn.disabled = false;
        }
      });
    }

    // ---------- Licenciamiento offline por clave ----------
    if ($("btnLicenseBadge")) $("btnLicenseBadge").addEventListener("click", () => openLicenseModal(true));
    if ($("btnLicenseHome")) $("btnLicenseHome").addEventListener("click", () => openLicenseModal(true));
    if ($("btnLicenseClose")) $("btnLicenseClose").addEventListener("click", closeLicenseModalIfAllowed);
    if ($("btnLicenseCloseTop")) $("btnLicenseCloseTop").addEventListener("click", closeLicenseModalIfAllowed);
    if ($("btnLicenseActivate")) $("btnLicenseActivate").addEventListener("click", submitLicenseKey);
    if ($("btnLicenseDeactivate")) $("btnLicenseDeactivate").addEventListener("click", deactivateLicenseKey);
    if ($("btnCopyMachineCode")) $("btnCopyMachineCode").addEventListener("click", async () => {
      const input = $("licenseMachineCode");
      const code = input ? input.value : "";
      if (!code) return;
      try {
        await navigator.clipboard.writeText(code);
      } catch (_e) {
        input.select();
        document.execCommand("copy");
      }
      toast("Código de equipo copiado");
    });
    if ($("btnLicenseDemo")) $("btnLicenseDemo").addEventListener("click", () => {
      state.demoMode = true;
      closeModal("licenseGateModal");
      applyLicenseState(state.license);
      toast("Modo Demo activo: las exportaciones JPG/PDF llevarán marca de agua");
    });
    if ($("licenseKeyInput")) {
      $("licenseKeyInput").addEventListener("keydown", (e) => {
        if (e.key === "Enter") {
          e.preventDefault();
          submitLicenseKey();
        }
      });
    }
  }

  function formatLicenseBadge(lic) {
    if (lic && lic.required && !lic.active && state.demoMode) return "Modo Demo";
    if (!lic || !lic.licensed) return "Sin activar";
    if (lic.permanent) return "Licencia permanente";
    const tier = lic.tier_label || "Licencia";
    if (typeof lic.days_left === "number") {
      return `${tier} · ${lic.days_left} ${lic.days_left === 1 ? "día" : "días"}`;
    }
    return tier;
  }

  function applyLicenseState(lic) {
    if (!lic || typeof lic !== "object" || Array.isArray(lic)) {
      // Payload inválido: no borrar el bloqueo vigente ni cerrar el modal.
      if (state.license && state.license.required && !state.license.active && !state.demoMode) {
        openLicenseModal(false);
      }
      return;
    }
    state.license = lic;
    if (lic.active) state.demoMode = false;
    const showBadge = !!(lic.required || lic.licensed);
    const label = formatLicenseBadge(lic);
    if ($("btnLicenseBadge")) {
      $("btnLicenseBadge").hidden = !showBadge;
      if ($("licenseBadgeLabel")) $("licenseBadgeLabel").textContent = label;
    }
    if ($("btnLicenseHome")) {
      $("btnLicenseHome").hidden = !showBadge;
      $("btnLicenseHome").textContent = label;
    }
    if (lic.required && !lic.active && !state.demoMode) {
      openLicenseModal(false);
    }
  }

  function closeLicenseModalIfAllowed() {
    if (state.license && state.license.required && !state.license.active && !state.demoMode) return;
    closeModal("licenseGateModal");
  }

  function openLicenseModal(voluntary = false) {
    const lic = state.license || {};
    const locked = !!(lic.required && !lic.active);
    const titleEl = $("licenseGateTitle");
    const subEl = $("licenseGateSub");
    const infoEl = $("licenseActiveInfo");
    const errEl = $("licenseErrorBox");
    const input = $("licenseKeyInput");
    const machineCode = lic.machine_code_display || lic.machine_code || "";
    const machineBox = $("licenseMachineBox");
    const machineInput = $("licenseMachineCode");
    if (machineInput) machineInput.value = machineCode;
    if (machineBox) machineBox.hidden = !machineCode;

    if (titleEl) {
      titleEl.textContent = locked
        ? (lic.status === "expired" ? "Tu clave de acceso venció" : "Activar AutoCarta")
        : "Licencia de AutoCarta";
    }
    if (subEl) {
      subEl.textContent = locked
        ? "Ingresa la clave de acceso que te compartieron para desbloquear el estudio."
        : "Tu copia está activada. Aquí puedes revisar su vigencia o ingresar una clave nueva.";
    }
    if (infoEl) {
      if (lic.licensed) {
        const expText = lic.permanent
          ? "Sin fecha de vencimiento (permanente)"
          : `Vence el ${escapeHtml(lic.expires_at || "—")} (${Number(lic.days_left) || 0} días restantes)`;
        infoEl.innerHTML =
          `<div><strong>Estado:</strong> ${escapeHtml(lic.tier_label || "Activa")}</div>`
          + `<div><strong>Clave:</strong> <code>${escapeHtml(lic.masked_key || "")}</code></div>`
          + `<div><strong>Vigencia:</strong> ${expText}</div>`;
        infoEl.hidden = false;
      } else {
        infoEl.hidden = true;
      }
    }
    if (errEl) {
      if (locked && lic.error && lic.status !== "missing") {
        errEl.textContent = lic.error;
        errEl.hidden = false;
      } else {
        errEl.hidden = true;
        errEl.textContent = "";
      }
    }
    // En Modo Demo el modal sí se puede cerrar (ya no bloquea el estudio).
    if ($("btnLicenseClose")) $("btnLicenseClose").hidden = locked && !state.demoMode;
    if ($("btnLicenseCloseTop")) $("btnLicenseCloseTop").hidden = locked && !state.demoMode;
    if ($("btnLicenseDemo")) $("btnLicenseDemo").hidden = !(locked && !state.demoMode);
    if ($("btnLicenseDeactivate")) $("btnLicenseDeactivate").hidden = !lic.licensed;
    if (input) {
      input.value = "";
      if (!voluntary || locked) setTimeout(() => input.focus(), 40);
    }
    openModal("licenseGateModal");
  }

  async function submitLicenseKey() {
    const input = $("licenseKeyInput");
    const btn = $("btnLicenseActivate");
    const errEl = $("licenseErrorBox");
    const key = String((input && input.value) || "").trim();
    if (!key) {
      if (errEl) {
        errEl.textContent = "Pega tu clave de acceso antes de continuar.";
        errEl.hidden = false;
      }
      if (input) input.focus();
      return;
    }
    if (btn) btn.disabled = true;
    if (errEl) errEl.hidden = true;
    const res = await api("activate_license", key);
    if (btn) btn.disabled = false;
    if (!res || !res.ok || !res.active) {
      if (errEl) {
        errEl.textContent = (res && res.error) || "Clave de acceso inválida.";
        errEl.hidden = false;
      }
      return;
    }
    applyLicenseState(res);
    closeModal("licenseGateModal");
    toast(`AutoCarta activado (${formatLicenseBadge(res)})`, false, "license_ok");
  }

  async function deactivateLicenseKey() {
    const res = await api("deactivate_license");
    if (res && res.ok) {
      applyLicenseState(res);
      openLicenseModal(false);
    }
  }

  // ---------- Init ----------
  loadSheetLayout();
  syncSheetProofPanel();
  setSheetZoom(state.sheetZoom, false);
  initNativeDrop();

  window.__acRequestCloseConfirm = () => { openModal("closeConfirmModal"); };
  let lastFocusFontCheckAt = 0;
  window.addEventListener("focus", async () => {
    const now = Date.now();
    if (now - lastFocusFontCheckAt < 1800) return;
    if (!state.activeTemplate) return;
    const fontModalOpen = $("fontReplaceModal") && !$("fontReplaceModal").hidden;
    const exportModalOpen = $("exportModal") && !$("exportModal").hidden;
    const prevMissing = fontMissingCount();
    if (!fontModalOpen && !exportModalOpen && prevMissing === 0) return;
    lastFocusFontCheckAt = now;
    const prevTotal = state.fontsOverview ? Object.keys(state.fontsOverview.installed_families || {}).length : 0;
    const res = await refreshFontOverview();
    if (!res || !res.ok) return;
    const nextMissing = fontMissingCount();
    const nextTotal = Object.keys(res.installed_families || {}).length;
    if (nextMissing !== prevMissing || nextTotal !== prevTotal) {
      if (fontModalOpen && typeof renderFontReplaceModal === "function") {
        renderFontReplaceModal();
      }
      if (exportModalOpen && typeof refreshExportPreflight === "function") {
        refreshExportPreflight();
      }
      if (typeof loadPreview === "function") {
        loadPreview();
      }
      if (nextMissing < prevMissing) {
        toast("Fuentes recién instaladas detectadas automáticamente");
      }
    }
  });
  window.addEventListener("beforeunload", (e) => {
    if (document.querySelector(".sheet-inline-input")) {
      window.__acRequestCloseConfirm();
      e.preventDefault();
      e.returnValue = "";
      return "";
    }
    return undefined;
  });

  let initialBootStarted = false;
  function startInitialBootstrap() {
    if (initialBootStarted || state.hasCompletedInitialBoot) return;
    initialBootStarted = true;
    loadBootstrap().catch((err) => {
      initialBootStarted = false;
      console.error("Error iniciando AutoCarta:", err);
      if ($("previewLoader")) $("previewLoader").hidden = true;
      const heading = $("activePageHeading");
      if (heading && /Iniciando/i.test(heading.textContent || "")) {
        heading.textContent = "Error al iniciar AutoCarta";
      }
      toast("No se pudo iniciar AutoCarta. Inténtalo de nuevo; si el problema sigue, reinicia la aplicación.", true, "boot_err");
    });
  }

  function handleUnexpectedUiError(detail) {
    console.error("Error inesperado en la interfaz:", detail);
    if ($("previewLoader")) $("previewLoader").hidden = true;
    const heading = $("activePageHeading");
    if (heading && /Iniciando/i.test(heading.textContent || "")) {
      heading.textContent = "Error al cargar la vista";
    }
    toast("Algo salió mal en la pantalla. Inténtalo de nuevo; si sigue, reinicia AutoCarta.", true, "ui_runtime_err");
  }
  window.addEventListener("error", (e) => {
    if (e && e.message) handleUnexpectedUiError(e.message);
  });
  window.addEventListener("unhandledrejection", (e) => {
    const reason = e && e.reason;
    const msg = reason && reason.message ? reason.message : String(reason || "Error desconocido");
    handleUnexpectedUiError(msg);
  });

  bindEvents();
  initSheetProofControls();
  initPreviewSplitter();
  setupLiquidObservers();
  window.addEventListener("pywebviewready", () => { startInitialBootstrap(); });
  // Fallback si ya estaba listo al cargar DOM
  if (hasBridge()) {
    startInitialBootstrap();
  }
})();
