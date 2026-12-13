// =============================================================================
// batch_update.jsx  --  Fase 3 / Subtarea 3B (produccion, generalizado)
//
// Generaliza surgical_replace.jsx (Hito 0.2) a CUALQUIER carta .tif/.psd con
// N paginas (grupos "Pag 1".."Pag N", visibles u ocultas) en UNA sola apertura:
//   * compile_backgrounds : fondos congelados CMYK 300 DPI + ICC por pagina
//                           (oculta SOLO las capas de precio de esa pagina).
//   * export_originals    : TIFF plano por pagina ANTES de editar.
//   * apply_edits         : reemplazos QUIRURGICOS Action Manager (textKey).
//                           NUNCA layer.textItem.contents = ... (rompe runs).
//                           Fuentes resueltas con resolveAppFont (TxtS y
//                           baseParentStyle) => 0 fallback a MyriadPro-Regular.
//   * export_review_jpg   : JPG sRGB q10 por pagina (tras editar).
//   * export_print_pdf    : PDF CMYK por pagina (tras editar).
//   * export_flat_cmyk_tiff: TIFF plano CMYK por pagina (tras editar, incluidas
//                           paginas ocultas) en JOB.flat_tiff_dir (default
//                           <out_dir>/flat) para imprenta via Python/FOGRA39.
//   * save_editable_tiff  : TIFF editable con capas, limpio (sin grupos
//                           "viejo"/"antiguos" si clean_legacy_groups=true).
//
// El documento fuente JAMAS se guarda (cierre con DONOTSAVECHANGES).
// Requiere la variable global JOB (generada por Python en job_data.jsx):
//   source, out_dir, compiled_dir, pages[{name,slug,price_layer_specs}],
//   font_map, layers[{id,page_name,layer_path,match_text,new_text,replacements}],
//   actions{...}, editable_tiff_path, clean_legacy_groups.
// Centinela: <out_dir>/ps_batch_result.json
// ExtendScript = ES3: sin let/const/arrow/JSON nativo/trailing commas.
// =============================================================================

var T_START = new Date().getTime();
var RESULT = {
    ok: false, error: null, job_id: null, stages: {}, compiled_pages: [], edited_layers: [],
    edit_log: [], font_resolutions: [], removed_groups: [], editable_tiff: null,
    notes: [], files: {}, doc: {}, flat_tiffs: [], layout_moves: [],
    applied_layout_moves: [], hidden_layers: []
};
var OUT_DIR = JOB.out_dir;
var PS_DIR = OUT_DIR + "/ps";
var COMPILED_DIR = JOB.compiled_dir || (OUT_DIR + "/compiled");
var LOG_FILE = new File(OUT_DIR + "/ps_batch_log.txt");
var ACT = JOB.actions || {};

function flag(name, def) {
    if (ACT.hasOwnProperty(name) && ACT[name] !== null && ACT[name] !== undefined) {
        return !!ACT[name];
    }
    return def;
}
function nowS() { return (new Date().getTime() - T_START) / 1000.0; }
function round3(x) { return Math.round(x * 1000) / 1000; }

function log(msg) {
    try {
        LOG_FILE.open("a");
        LOG_FILE.writeln("[" + round3(nowS()) + "s] " + msg);
        LOG_FILE.close();
    } catch (e) {}
}

function ensureFolder(p) {
    var f = new Folder(p);
    if (f.exists) { return; }
    var parts = String(p).split("/"), cur = "", i;
    for (i = 0; i < parts.length; i++) {
        if (parts[i] === "") { continue; }
        cur = cur === "" ? parts[i] : cur + "/" + parts[i];
        var ff = new Folder(cur);
        if (!ff.exists) { ff.create(); }
    }
}

function parentDir(p) {
    var s = String(p), idx = s.lastIndexOf("/");
    return idx > 0 ? s.substr(0, idx) : s;
}

// ---- JSON minimo (ES3) ------------------------------------------------------
function jstr(s) {
    var out = '"';
    for (var i = 0; i < s.length; i++) {
        var c = s.charAt(i), code = s.charCodeAt(i);
        if (c === '"') { out += '\\"'; }
        else if (c === '\\') { out += '\\\\'; }
        else if (c === '\r') { out += '\\r'; }
        else if (c === '\n') { out += '\\n'; }
        else if (c === '\t') { out += '\\t'; }
        else if (code < 32 || code > 126) {
            var h = code.toString(16);
            while (h.length < 4) { h = "0" + h; }
            out += '\\u' + h;
        } else { out += c; }
    }
    return out + '"';
}

function toJSON(v) {
    var t = typeof v, i, parts;
    if (v === null || v === undefined) { return "null"; }
    if (t === "string") { return jstr(v); }
    if (t === "number") { return isFinite(v) ? String(v) : "null"; }
    if (t === "boolean") { return v ? "true" : "false"; }
    if (v instanceof Array) {
        parts = [];
        for (i = 0; i < v.length; i++) { parts.push(toJSON(v[i])); }
        return "[" + parts.join(",") + "]";
    }
    parts = [];
    for (var k in v) {
        if (v.hasOwnProperty(k)) { parts.push(jstr(k) + ":" + toJSON(v[k])); }
    }
    return "{" + parts.join(",") + "}";
}

function writeResult() {
    // Identidad del trabajo: el puente rechaza centinelas con otro job_id.
    if (JOB.job_id) { RESULT.job_id = JOB.job_id; }
    RESULT.stages.total_s = round3(nowS());
    var f = new File(OUT_DIR + "/ps_batch_result.json");
    f.encoding = "UTF-8";
    f.open("w");
    f.write(toJSON(RESULT));
    f.close();
}

// ---- Localizacion de capas (jerarquia completa de LayerSets) ----------------
function normText(s) { return String(s).replace(/\r\n/g, "\r").replace(/\n/g, "\r"); }

// PS (DOM y Action Manager) omite el ultimo "\r" terminador de parrafo que SI
// existe en EngineData: se acepta el texto con o sin ese \r final.
function stripTrailingCR(s) { return s.charAt(s.length - 1) === "\r" ? s.substr(0, s.length - 1) : s; }

function findTextLayers(container, matchText, acc) {
    var i, item, alt = stripTrailingCR(matchText);
    for (i = 0; i < container.layers.length; i++) {
        item = container.layers[i];
        if (item.typename === "LayerSet") {
            findTextLayers(item, matchText, acc);
        } else if (item.kind === LayerKind.TEXT) {
            var c = "";
            try { c = item.textItem.contents; } catch (e) {}
            var nc = normText(c);
            if (nc === matchText || nc === alt) { acc.push(item); }
        }
    }
    return acc;
}

function childSetByName(container, name) {
    for (var i = 0; i < container.layers.length; i++) {
        var it = container.layers[i];
        if (it.typename === "LayerSet" && it.name === name) { return it; }
    }
    return null;
}

// Devuelve TODOS los LayerSet hijos con ese nombre en orden bottom-to-top
// (coincide con el orden ascendente de layer_index en archivos PSD/Canva con
// varios grupos hermanos llamados igual, p. ej. "Group").
function childSetsByName(container, name) {
    var out = [], i, it;
    for (i = container.layers.length - 1; i >= 0; i--) {
        it = container.layers[i];
        if (it.typename === "LayerSet" && it.name === name) { out.push(it); }
    }
    return out;
}

// Navega "Pag 2 / Grupo 28 / $113..." por TODA la jerarquia de LayerSets.
// Tolera " / " dentro del nombre de una capa (p. ej. "IND $270 / HAZLO PAQUETE")
// o de un grupo, y tambien varios grupos hermanos con el mismo nombre.
function resolveContainersAndLeaf(doc, layerPath) {
    var parts = String(layerPath).split(" / "), out = [];
    function walk(cur, idx) {
        if (idx < parts.length - 1) {
            var direct = childSetsByName(cur, parts[idx]);
            if (direct.length > 0) {
                for (var d = 0; d < direct.length; d++) { walk(direct[d], idx + 1); }
                return;
            }
            if (idx + 1 < parts.length - 1) {
                var merged = childSetsByName(cur, parts[idx] + " / " + parts[idx + 1]);
                if (merged.length > 0) {
                    for (var m = 0; m < merged.length; m++) { walk(merged[m], idx + 2); }
                    return;
                }
            }
        }
        var leafParts = [], k;
        for (k = idx; k < parts.length; k++) { leafParts.push(parts[k]); }
        out.push({ container: cur, leaf: leafParts.join(" / ") });
    }
    walk(doc, 0);
    return out;
}

function resolveContainerAndLeaf(doc, layerPath) {
    var all = resolveContainersAndLeaf(doc, layerPath);
    return all.length > 0 ? all[0] : null;
}

function resolvePathContainer(doc, layerPath) {
    var r = resolveContainerAndLeaf(doc, layerPath);
    return r ? r.container : null;
}

function findLayerByPath(doc, layerPath) {
    var all = resolveContainersAndLeaf(doc, layerPath), cIdx, i, container, leaf, it;
    for (cIdx = 0; cIdx < all.length; cIdx++) {
        container = all[cIdx].container;
        leaf = all[cIdx].leaf;
        if (!container) { continue; }
        for (i = 0; i < container.layers.length; i++) {
            it = container.layers[i];
            if (it.typename !== "LayerSet" && it.name === leaf) { return it; }
        }
    }
    return null;
}

function layerInArray(arr, layer) {
    for (var k = 0; k < arr.length; k++) { if (arr[k] === layer) { return true; } }
    return false;
}

// Regla 1/4: el artboard de pagina ("Pag N") puede estar oculto sin desactivar
// su contenido; un subgrupo INTERNO oculto si desactiva la capa.
function hiddenAncestorInfo(layer) {
    var names = pageNames(), chain = [], p = layer ? layer.parent : null, i;
    while (p && p.typename === "LayerSet") { chain.push(p); p = p.parent; }
    var pageIdx = -1;
    for (i = 0; i < chain.length; i++) {
        if (isPageName(names, chain[i].name)) { pageIdx = i; break; }
    }
    var groupHidden = false, artboardHidden = false;
    for (i = 0; i < chain.length; i++) {
        if (chain[i].visible !== false) { continue; }
        if (pageIdx < 0 || i >= pageIdx) { artboardHidden = true; }
        else { groupHidden = true; }
    }
    return { group_hidden: groupHidden, artboard_hidden: artboardHidden };
}

// Prioridad de un candidato duplicado (misma ruta+texto) segun el bit visible
// real del job: 0 = coincide, 1 = oculto solo por el artboard de pagina,
// 2 = oculto de verdad (subgrupo interno o bit propio en false).
function visibilityScore(layer, expectedVisible) {
    if (expectedVisible === undefined || expectedVisible === null) { return 0; }
    if (expectedVisible) {
        if (layer.visible) { return 0; }
        var info = hiddenAncestorInfo(layer);
        if (info.artboard_hidden && !info.group_hidden) { return 1; }
        return 2;
    }
    return layer.visible ? 1 : 0;
}

// Con ``used`` (capas ya asignadas) cada entrada del job recibe una capa
// FISICA distinta aunque varias compartan ruta y texto (p. ej. 4x "$125").
// Escaneo inverso: container.layers es top-to-bottom y los layer_index del
// inspector van bottom-to-top (orden de registros PSD); el job llega en orden
// ascendente de layer_index, asi que el duplicado k-esimo del job corresponde
// al k-esimo match contando desde el fondo.
// ``expectedVisible`` (bit real del PSD, nunca el DOM efectivo) desempata
// duplicados apilados: un hidden y un visible con la misma ruta+texto no se
// cruzan (el visible no se edita en el lugar del oculto ni al reves).
function findLayerByPathAndText(doc, layerPath, matchText, used, expectedVisible) {
    var all = resolveContainersAndLeaf(doc, layerPath);
    if (!all.length) { return null; }
    var want = normText(matchText), alt = stripTrailingCR(want);
    var cIdx, i, it, c, container, leaf, score;
    var best = null, bestScore = 0;
    for (cIdx = 0; cIdx < all.length; cIdx++) {
        container = all[cIdx].container;
        leaf = all[cIdx].leaf;
        if (!container) { continue; }
        for (i = container.layers.length - 1; i >= 0; i--) {
            it = container.layers[i];
            if (it.typename === "LayerSet" || it.name !== leaf || it.kind !== LayerKind.TEXT) { continue; }
            if (used && layerInArray(used, it)) { continue; }
            c = "";
            try { c = normText(it.textItem.contents); } catch (e) {}
            if (c !== want && c !== alt) { continue; }
            score = visibilityScore(it, expectedVisible);
            if (best === null || score < bestScore) { best = it; bestScore = score; }
            if (bestScore === 0) { return best; }
        }
    }
    if (best !== null) { return best; }
    // fallback: busqueda por texto unico dentro de los contenedores de la ruta
    var avail = [], preferred;
    for (cIdx = 0; cIdx < all.length; cIdx++) {
        container = all[cIdx].container;
        if (!container) { continue; }
        var found = findTextLayers(container, want, []);
        for (i = 0; i < found.length; i++) {
            if (!used || !layerInArray(used, found[i])) { avail.push(found[i]); }
        }
    }
    if (avail.length > 1 && expectedVisible !== undefined && expectedVisible !== null) {
        preferred = [];
        for (i = 0; i < avail.length; i++) {
            if (visibilityScore(avail[i], expectedVisible) === 0) { preferred.push(avail[i]); }
        }
        if (preferred.length === 1) { return preferred[0]; }
    }
    if (avail.length === 1) { return avail[0]; }
    return null;
}

// Regla 3: nunca activar/editar una capa oculta. Tras mostrar SOLO el artboard
// de su pagina, si la capa sigue oculta esta oculta de verdad (o su subgrupo
// interno lo esta): se aborta, jamas se fuerza visible = true.
function assertEditableVisibility(jl, layer) {
    if (layer && layer.visible) { return; }
    if (layer && jl.expected_visible !== false) {
        var info = hiddenAncestorInfo(layer);
        // Solo el artboard de pagina oculto: su bit real sigue siendo el del job.
        if (info.artboard_hidden && !info.group_hidden) { return; }
    }
    throw new Error("capa objetivo oculta; no se activa a la fuerza (regla 3): " +
        jl.id + " (" + jl.layer_path + ")");
}

// ---- Visibilidad ------------------------------------------------------------
function pageNames() {
    var out = [], i;
    for (i = 0; i < JOB.pages.length; i++) { out.push(JOB.pages[i].name); }
    return out;
}

function isPageName(names, nm) {
    for (var j = 0; j < names.length; j++) { if (names[j] === nm) { return true; } }
    return false;
}

function isLegacyName(nm) {
    var low = String(nm).toLowerCase();
    return low.indexOf("viejo") >= 0 || low.indexOf("antiguos") >= 0;
}

// Grupos de pagina en nivel 0 y dentro de LayerSet no-legacy de nivel 0
// (paginas anidadas un nivel abajo, p. ej. Bebidas (Impares) / Pag 11).
// Devuelve [{ set, parent, name }] con parent null en nivel 0.
function collectPageSets(doc, names) {
    var out = [], i, j, top;
    for (i = 0; i < doc.layers.length; i++) {
        top = doc.layers[i];
        if (top.typename !== "LayerSet") { continue; }
        if (isPageName(names, top.name)) {
            out.push({ set: top, parent: null, name: top.name });
            continue;
        }
        if (isLegacyName(top.name)) { continue; }
        for (j = 0; j < top.layers.length; j++) {
            if (top.layers[j].typename === "LayerSet" && isPageName(names, top.layers[j].name)) {
                out.push({ set: top.layers[j], parent: top, name: top.layers[j].name });
            }
        }
    }
    return out;
}

// Muestra SOLO la pagina indicada; oculta grupos legacy; conserva el resto de
// capas raiz (p. ej. "Fondo") tal cual estaban. Solo escribe visible cuando el
// valor cambia: cada asignacion crea historial/redibujo y en TIFF de 1 GB pesa.
// Pagina plana (isFlat): no existe grupo raiz de pagina que buscar ni mover;
// solo se ocultan los grupos legacy y el resto queda intacto (reglas 1/4: los
// grupos "Pag N" ocultos de un documento normal jamas se tocan desde aqui).
function showOnlyPage(doc, pageName, isFlat) {
    var names = pageNames(), pageSets = collectPageSets(doc, names), parents = [];
    var i, j, it, parent;
    for (i = 0; i < doc.layers.length; i++) {
        it = doc.layers[i];
        if (it.typename === "LayerSet" && isLegacyName(it.name) && it.visible !== false) {
            it.visible = false;
        }
    }
    if (isFlat === true) { return; }
    // Un contenedor (nivel 0) de paginas anidadas solo queda visible si
    // contiene la pagina pedida.
    for (i = 0; i < pageSets.length; i++) {
        parent = pageSets[i].parent;
        if (!parent || layerInArray(parents, parent)) { continue; }
        parents.push(parent);
        var parentVis = false;
        for (j = 0; j < pageSets.length; j++) {
            if (pageSets[j].parent === parent && pageSets[j].name === pageName) {
                parentVis = true;
            }
        }
        if (parent.visible !== parentVis) { parent.visible = parentVis; }
    }
    for (i = 0; i < pageSets.length; i++) {
        var want = (pageSets[i].name === pageName);
        if (pageSets[i].set.visible !== want) { pageSets[i].set.visible = want; }
    }
}

// Entrada por pagina del JOB: una pagina plana no busca grupo raiz; las capas
// de precio se ocultan por spec (PRICE) al congelar el fondo, no por grupo.
function showOnlyJobPage(doc, pg) {
    if (pg && pg.is_flat_page === true) {
        showOnlyPage(doc, pg.name, true);
        return;
    }
    showOnlyPage(doc, pg ? pg.name : pg, false);
}

function snapshotTopVisibility(doc) {
    var names = pageNames(), snap = [], i, j, top, entry;
    for (i = 0; i < doc.layers.length; i++) {
        top = doc.layers[i];
        entry = { idx: i, name: top.name, vis: top.visible, subs: [] };
        // Solo capturar hijos nivel-1 que sean grupos de pagina reales (nunca
        // subgrupos internos de una pagina oculta, donde DOM devuelve visibilidad efectiva).
        if (top.typename === "LayerSet" && !isPageName(names, top.name) && !isLegacyName(top.name)) {
            for (j = 0; j < top.layers.length; j++) {
                if (top.layers[j].typename === "LayerSet" && isPageName(names, top.layers[j].name)) {
                    entry.subs.push({ subIdx: j, name: top.layers[j].name, vis: top.layers[j].visible });
                }
            }
        }
        snap.push(entry);
    }
    return snap;
}

// Restaura primero hijos (nivel 1) y luego padres para no dejar bits alterados.
// Toca TODOS los grupos raiz (paginas y contenedores) y solo escribe diferencias.
function restoreTopVisibility(doc, snap) {
    if (!snap) { return; }
    var i, j, top;
    for (i = 0; i < snap.length; i++) {
        try {
            top = doc.layers[snap[i].idx];
            if (!top || top.typename !== "LayerSet") { continue; }
            for (j = 0; j < snap[i].subs.length; j++) {
                try {
                    var sub = top.layers[snap[i].subs[j].subIdx];
                    if (sub && sub.visible !== snap[i].subs[j].vis) {
                        sub.visible = snap[i].subs[j].vis;
                    }
                } catch (e1) {}
            }
        } catch (e) {}
    }
    for (i = 0; i < snap.length; i++) {
        try {
            top = doc.layers[snap[i].idx];
            if (top && top.visible !== snap[i].vis) { top.visible = snap[i].vis; }
        } catch (e2) {}
    }
}

function setPageVisible(doc, pageName, vis) {
    var names = pageNames(), pageSets = collectPageSets(doc, names), i;
    for (i = 0; i < pageSets.length; i++) {
        if (pageSets[i].name === pageName) {
            if (pageSets[i].set.visible !== vis) { pageSets[i].set.visible = vis; }
            if (vis && pageSets[i].parent && pageSets[i].parent.visible !== true) {
                pageSets[i].parent.visible = true;
            }
            return;
        }
    }
}

// ---- Exportaciones ----------------------------------------------------------
function saveFlatTiff(doc, path) {
    var o = new TiffSaveOptions();
    o.layers = false;
    o.alphaChannels = false;
    o.embedColorProfile = true;
    o.imageCompression = TIFFEncoding.TIFFLZW;
    o.byteOrder = ByteOrder.IBM;
    o.saveImagePyramid = false;
    try { o.transparency = false; } catch (e) {}
    doc.saveAs(new File(path), o, true, Extension.LOWERCASE);
    RESULT.files[path] = true;
}

function saveLayeredTiff(doc, path) {
    var o = new TiffSaveOptions();
    o.layers = true;
    o.alphaChannels = true;
    o.embedColorProfile = true;
    o.imageCompression = TIFFEncoding.TIFFLZW;
    o.layerCompression = LayerCompression.RLE;
    o.byteOrder = ByteOrder.IBM;
    o.saveImagePyramid = false;
    doc.saveAs(new File(path), o, true, Extension.LOWERCASE);
    RESULT.files[path] = true;
}

// Duplicado acoplado de lo visible: PDF CMYK (sin conversion) + JPG sRGB q10.
// El documento maestro nunca se convierte ni se guarda.
function exportPageReview(doc, jpgPath, pdfPath) {
    var d2 = doc.duplicate("review_tmp", true);
    try {
        if (pdfPath) {
            var p = new PDFSaveOptions();
            try { p.layers = false; } catch (e1) {}
            try { p.preserveEditing = false; } catch (e2) {}
            try { p.embedColorProfile = true; } catch (e3) {}
            // v1.25.1-A: inclusion explicita del perfil cuando esta version
            // de PS expone la propiedad; si no existe en PDFSaveOptions el
            // try/catch la ignora y Python incrusta el ICC real tras la
            // corrida (embed_icc_in_devicecmyk_pdf en photoshop_exporter).
            try { p.profileInclusionPolicy = true; } catch (e3b) {}
            try { p.encoding = PDFEncoding.PDFZIP; } catch (e4) {}
            try { p.downSample = PDFResample.NONE; } catch (e5) {}
            try { p.view = false; } catch (e6) {}
            try { p.colorConversion = false; } catch (e7) {}
            try { p.PDFCompatibility = PDFCompatibility.PDF16; } catch (e8) {}
            try { p.optimizeForWeb = false; } catch (e9) {}
            // v1.25.1-A (Marea.tif real, PS 2024): sin perfil en el documento,
            // embedColorProfile no tiene nada que embeber y PS deja imagenes
            // /DeviceCMYK pelonas sin /ICCBased. En la COPIA de exportacion:
            // con perfil distinto se convierte (valores correctos); sin
            // perfil se asigna (solo etiqueta, 0 pixeles alterados). Si PS no
            // tiene instalado el perfil destino, catch + nota y la defensa
            // en Python incrusta el ICC real del paquete tras la corrida.
            var targetIcc = "";
            try { targetIcc = String(JOB.target_icc_profile || JOB.icc_profile || ""); } catch (eT) { targetIcc = ""; }
            if (targetIcc !== "" && targetIcc !== "original" && targetIcc !== "none") {
                var curProfile = "";
                try { curProfile = String(d2.colorProfileName || ""); } catch (eC) { curProfile = ""; }
                if (curProfile !== targetIcc) {
                    try {
                        if (curProfile !== "") {
                            d2.convertProfile(targetIcc, Intent.RELATIVECOLORIMETRIC, true, false);
                        } else {
                            d2.assignProfile(targetIcc);
                        }
                        RESULT.notes.push("PDF CMYK: perfil destino aplicado en la copia: " + targetIcc + " (origen: " + (curProfile === "" ? "sin perfil" : curProfile) + ")");
                    } catch (eP) {
                        RESULT.notes.push("PDF CMYK: Photoshop no aplico el perfil destino '" + targetIcc + "' (" + eP + "); Python incrusta el ICC real tras la corrida");
                    }
                }
            }
            d2.saveAs(new File(pdfPath), p, true, Extension.LOWERCASE);
            RESULT.files[pdfPath] = true;
        }
        if (jpgPath) {
            try {
                d2.convertProfile("sRGB IEC61966-2.1", Intent.RELATIVECOLORIMETRIC, true, false);
            } catch (e10) {
                RESULT.notes.push("convertProfile sRGB fallo: " + e10 + "; se usa changeMode(RGB)");
                d2.changeMode(ChangeMode.RGB);
            }
            var j = new JPEGSaveOptions();
            j.quality = 10;
            j.embedColorProfile = true;
            j.formatOptions = FormatOptions.STANDARDBASELINE;
            j.matte = MatteType.NONE;
            d2.saveAs(new File(jpgPath), j, true, Extension.LOWERCASE);
            RESULT.files[jpgPath] = true;
        }
    } finally {
        d2.close(SaveOptions.DONOTSAVECHANGES);
    }
}

// ---- Edicion Action Manager (identica al PoC probado) -----------------------
var cTextKey = stringIDToTypeID("textKey");

function getTextKey() {
    var ref = new ActionReference();
    ref.putEnumerated(charIDToTypeID("Lyr "), charIDToTypeID("Ordn"), charIDToTypeID("Trgt"));
    var layerDesc = executeActionGet(ref);
    return layerDesc.getObjectValue(cTextKey);
}

function applyReplacements(text, reps) {
    var ordered = reps.slice(0).sort(function (a, b) { return b.start - a.start; });
    var out = text, prev = text.length + 1;
    for (var i = 0; i < ordered.length; i++) {
        var r = ordered[i];
        if (r.end > prev) { throw new Error("reemplazos solapados"); }
        if (out.substr(r.start, r.end - r.start) !== r.old) {
            throw new Error("old no coincide en [" + r.start + "," + r.end + "): " + out.substr(r.start, r.end - r.start));
        }
        out = out.substr(0, r.start) + r["new"] + out.substr(r.end);
        prev = r.start;
    }
    return out;
}

function adjustFromTo(f, t, reps) {
    // Reparte el texto nuevo de un reemplazo [s,e)->new entre los rangos que
    // toca (un precio puede venir partido en 2 StyleRuns cosmeticos). El rango
    // que contiene `s` absorbe lo insertado, los intermedios colapsan (los
    // descarta rebuildRangeList) y el ultimo conserva su cola. NUNCA lanza.
    var ordered = reps.slice(0).sort(function (a, b) { return b.start - a.start; });
    for (var i = 0; i < ordered.length; i++) {
        var s = ordered[i].start, e = ordered[i].end;
        var L = String(ordered[i]["new"]).length;
        var delta = L - (e - s);
        if (e === s) {
            // insercion pura: el run que arranca en `s` absorbe el texto nuevo
            if (t <= s) { continue; }
            if (f > s) { f += L; t += L; }
            else { t += L; }
            continue;
        }
        if (t <= s) { continue; }
        if (f >= e) { f += delta; t += delta; continue; }
        if (f <= s && t >= e) { t += delta; continue; }
        if (f <= s) { t = s + L; continue; }
        if (t <= e) { f = s + L; t = s + L; continue; }
        f = s + L; t += delta;
    }
    return [f, t];
}

var cFrom = charIDToTypeID("From"), cTo = charIDToTypeID("T   ");
var cTxtS = charIDToTypeID("TxtS");
var cFntN = charIDToTypeID("FntN");
var cFntS = charIDToTypeID("FntS");
var cFontPs = stringIDToTypeID("fontPostScriptName");
var cBaseParentStyle = stringIDToTypeID("baseParentStyle");

// ---- Resolucion de fuentes contra app.fonts (ES3) --------------------------
var PS_FONTS_BY_PS = {};
var PS_FONTS_LIST = [];
var FONT_INDEX_BUILT = false;
var UNRESOLVED_FONTS_WARNED = {};

function buildFontIndex() {
    if (FONT_INDEX_BUILT) { return; }
    var i, ft;
    for (i = 0; i < app.fonts.length; i++) {
        ft = app.fonts[i];
        try {
            if (ft && ft.postScriptName) {
                if (!PS_FONTS_BY_PS.hasOwnProperty(ft.postScriptName)) {
                    PS_FONTS_BY_PS[ft.postScriptName] = ft;
                }
                PS_FONTS_LIST.push(ft);
            }
        } catch (e) {}
    }
    FONT_INDEX_BUILT = true;
}

// Lazy: app.fonts tiene 1000+ fuentes y recorrerlas por COM cuesta 5-15 s por
// documento. getByName es O(1); el indice completo solo se arma cuando el
// nombre pedido no existe (busqueda por familia/peso). Solo se acepta si el
// PostScript devuelto coincide: getByName tambien puede resolver por familia.
function lookupAppFont(psName) {
    if (!psName) { return null; }
    if (PS_FONTS_BY_PS.hasOwnProperty(psName)) { return PS_FONTS_BY_PS[psName]; }
    var ft = null;
    try { ft = app.fonts.getByName(psName); } catch (eGet) { ft = null; }
    if (!ft) { return null; }
    var realPs = "";
    try { realPs = String(ft.postScriptName || ""); } catch (ePs) { realPs = ""; }
    if (!realPs || realPs.toLowerCase() !== String(psName).toLowerCase()) { return null; }
    PS_FONTS_BY_PS[psName] = ft;
    if (!PS_FONTS_BY_PS.hasOwnProperty(realPs)) { PS_FONTS_BY_PS[realPs] = ft; }
    return ft;
}

function normFontStr(s) {
    return String(s || "").toLowerCase().replace(/[^a-z0-9]/g, "");
}

function parseFontStyle(styleStr) {
    var s = normFontStr(styleStr);
    var italic = (
        s.indexOf("italic") >= 0 ||
        s.indexOf("oblique") >= 0 ||
        s === "it" ||
        (s.length >= 2 && s.substr(s.length - 2) === "it" && !(s.length >= 5 && s.substr(s.length - 5) === "light")) ||
        s.indexOf("46") >= 0 || s.indexOf("56") >= 0 ||
        s.indexOf("66") >= 0 || s.indexOf("76") >= 0 ||
        s.indexOf("86") >= 0 || s.indexOf("96") >= 0
    );
    var weight = "regular";
    if (s.indexOf("ultralight") >= 0 || s.indexOf("extralight") >= 0 || s.indexOf("25") >= 0 || s.indexOf("26") >= 0) {
        weight = "extralight";
    } else if (s.indexOf("thin") >= 0 || s.indexOf("15") >= 0 || s.indexOf("16") >= 0) {
        weight = "thin";
    } else if (s.indexOf("light") >= 0 || s.indexOf("45") >= 0 || s.indexOf("46") >= 0) {
        weight = "light";
    } else if (s.indexOf("semibold") >= 0 || s.indexOf("demibold") >= 0 || s.indexOf("demi") >= 0) {
        weight = "semibold";
    } else if (s.indexOf("extrabold") >= 0 || s.indexOf("ultrabold") >= 0) {
        weight = "extrabold";
    } else if (s.indexOf("heavy") >= 0 || s.indexOf("85") >= 0 || s.indexOf("86") >= 0) {
        weight = "heavy";
    } else if (s.indexOf("black") >= 0 || s.indexOf("95") >= 0 || s.indexOf("96") >= 0) {
        weight = "black";
    } else if (s.indexOf("medium") >= 0 || s.indexOf("65") >= 0 || s.indexOf("66") >= 0) {
        weight = "medium";
    } else if (s.indexOf("bold") >= 0 || s.indexOf("75") >= 0 || s.indexOf("76") >= 0) {
        weight = "bold";
    } else if (s.indexOf("regular") >= 0 || s.indexOf("book") >= 0 || s.indexOf("roman") >= 0 ||
               s.indexOf("normal") >= 0 || s.indexOf("plain") >= 0 ||
               s.indexOf("55") >= 0 || s.indexOf("56") >= 0 ||
               s === "" || s === "italic" || s === "oblique" || s === "it") {
        weight = "regular";
    }
    var width = "";
    if (s.indexOf("semicondensed") >= 0) { width = "semicondensed"; }
    else if (s.indexOf("condensed") >= 0) { width = "condensed"; }
    else if (s.indexOf("semiextended") >= 0) { width = "semiextended"; }
    else if (s.indexOf("extended") >= 0) { width = "extended"; }
    return { weight: weight, italic: italic, width: width };
}

function stripSubsetPrefix(name) {
    var s = String(name || "");
    if (s.length > 7 && s.charAt(6) === "+" && /^[A-Za-z]{6}$/.test(s.substr(0, 6))) {
        return s.substr(7);
    }
    return s;
}

// Entrada de JOB.font_map para una fuente, tolerando el prefijo subset
// (ABCDEF+) y diferencias de capitalizacion/guiones. `user_override` marca un
// reemplazo explicito del usuario y manda sobre la fuente original.
function lookupJobFontEntry(psName) {
    if (typeof JOB === "undefined" || !JOB.font_map || !psName) { return null; }
    var map = JOB.font_map, clean = stripSubsetPrefix(psName);
    var cands = [psName, clean], i, key, entry, mapped;
    for (i = 0; i < cands.length; i++) {
        key = cands[i];
        if (!key || !map.hasOwnProperty(key)) { continue; }
        entry = map[key];
        mapped = (typeof entry === "string") ? entry : (entry && entry.postscript ? entry.postscript : null);
        if (!mapped) { continue; }
        return { postscript: String(mapped),
                 user_override: !!(entry && typeof entry === "object" && entry.user_override) };
    }
    var wanted = normFontStr(clean);
    if (!wanted) { return null; }
    for (key in map) {
        if (!map.hasOwnProperty(key) || normFontStr(stripSubsetPrefix(key)) !== wanted) { continue; }
        entry = map[key];
        mapped = (typeof entry === "string") ? entry : (entry && entry.postscript ? entry.postscript : null);
        if (!mapped) { continue; }
        return { postscript: String(mapped),
                 user_override: !!(entry && typeof entry === "object" && entry.user_override) };
    }
    return null;
}

function resolveAppFont(psName) {
    if (!psName || psName === "AdobeInvisFont") { return null; }
    var jobEntry = lookupJobFontEntry(psName);

    // Si el usuario reemplazo la fuente, se aplica SU eleccion aunque la fuente
    // original exista en esta PC (si no, Photoshop seguiria usando la original).
    if (jobEntry && jobEntry.user_override) {
        var overFont = lookupAppFont(jobEntry.postscript);
        if (overFont) {
            return { font: overFont,
                     changed: (String(overFont.postScriptName) !== psName),
                     via: "user_override" };
        }
    }

    var direct = lookupAppFont(psName);
    if (direct) {
        return { font: direct, changed: false, via: "exact" };
    }

    if (jobEntry && jobEntry.postscript) {
        var mappedFont = lookupAppFont(jobEntry.postscript);
        if (mappedFont) {
            return { font: mappedFont, changed: (jobEntry.postscript !== psName),
                     via: "job_font_map" };
        }
    }

    buildFontIndex();

    if (PS_FONTS_BY_PS.hasOwnProperty(psName)) {
        return { font: PS_FONTS_BY_PS[psName], changed: false, via: "exact" };
    }

    var i, ft, lowReq = String(psName).toLowerCase();
    for (i = 0; i < PS_FONTS_LIST.length; i++) {
        ft = PS_FONTS_LIST[i];
        if (String(ft.postScriptName).toLowerCase() === lowReq) {
            return { font: ft, changed: (ft.postScriptName !== psName), via: "app_fonts_fallback" };
        }
    }

    var dashIdx = psName.lastIndexOf("-");
    var reqFam = dashIdx >= 0 ? psName.substr(0, dashIdx) : psName;
    var reqStyle = dashIdx >= 0 ? psName.substr(dashIdx + 1) : "";
    var reqFamNorm = normFontStr(reqFam);
    var reqSt = parseFontStyle(reqStyle);

    var best = null, bestRank = 999;
    for (i = 0; i < PS_FONTS_LIST.length; i++) {
        ft = PS_FONTS_LIST[i];
        var ftPs = String(ft.postScriptName || "");
        var ftDash = ftPs.lastIndexOf("-");
        var ftPsPrefix = ftDash >= 0 ? ftPs.substr(0, ftDash) : ftPs;
        var ftFamNorm = normFontStr(ft.family || "");
        var ftPrefixNorm = normFontStr(ftPsPrefix);
        if (ftFamNorm !== reqFamNorm && ftPrefixNorm !== reqFamNorm) { continue; }

        var ftStyleRaw = ft.style ? String(ft.style) : (ftDash >= 0 ? ftPs.substr(ftDash + 1) : "");
        var ftSt = parseFontStyle(ftStyleRaw);
        if (ftSt.weight !== reqSt.weight || ftSt.italic !== reqSt.italic || ftSt.width !== reqSt.width) {
            continue;
        }
        var rank = (ftFamNorm === reqFamNorm ? 0 : 1) * 10 + (ftPrefixNorm === reqFamNorm ? 0 : 1);
        if (!best || rank < bestRank || (rank === bestRank && ftPs < best.postScriptName)) {
            best = ft;
            bestRank = rank;
        }
    }
    if (best) {
        return { font: best, changed: (best.postScriptName !== psName), via: "app_fonts_fallback" };
    }

    if (!UNRESOLVED_FONTS_WARNED.hasOwnProperty(psName)) {
        UNRESOLVED_FONTS_WARNED[psName] = true;
        RESULT.notes.push("Fuente sin equivalente en app.fonts: " + psName);
    }
    return null;
}

function patchStyleDescriptorFont(styleDesc, layerId, rangeIdx, isBase) {
    var modified = false;
    if (styleDesc.hasKey(cFontPs) && styleDesc.getType(cFontPs) === DescValueType.STRINGTYPE) {
        var origPs = styleDesc.getString(cFontPs);
        var res = resolveAppFont(origPs);
        if (res && res.changed && res.font) {
            var ft = res.font;
            styleDesc.putString(cFontPs, ft.postScriptName);
            if (ft.family) { styleDesc.putString(cFntN, ft.family); }
            if (ft.style) { styleDesc.putString(cFntS, ft.style); }
            modified = true;
            RESULT.font_resolutions.push({
                layer_id: layerId,
                range_index: rangeIdx,
                is_base_parent: isBase,
                from: origPs,
                to: ft.postScriptName,
                family: ft.family || null,
                style: ft.style || null,
                via: res.via
            });
        }
    }
    return modified;
}

function extractFontsOfRanges(list) {
    var out = [], i, d, ts, bps, ps;
    for (i = 0; i < list.count; i++) {
        ps = null;
        d = list.getObjectValue(i);
        if (d.hasKey(cTxtS) && d.getType(cTxtS) === DescValueType.OBJECTTYPE) {
            ts = d.getObjectValue(cTxtS);
            if (ts.hasKey(cFontPs) && ts.getType(cFontPs) === DescValueType.STRINGTYPE) {
                ps = ts.getString(cFontPs);
            } else if (ts.hasKey(cBaseParentStyle) && ts.getType(cBaseParentStyle) === DescValueType.OBJECTTYPE) {
                bps = ts.getObjectValue(cBaseParentStyle);
                if (bps.hasKey(cFontPs) && bps.getType(cFontPs) === DescValueType.STRINGTYPE) {
                    ps = bps.getString(cFontPs);
                }
            }
        }
        out.push(ps);
    }
    return out;
}

function rebuildRangeList(list, reps, layerId, resolveFonts) {
    var nl = new ActionList(), info = [], i, d, ft, adj = [], anyContent = false;
    for (i = 0; i < list.count; i++) {
        d = list.getObjectValue(i);
        ft = adjustFromTo(d.getInteger(cFrom), d.getInteger(cTo), reps);
        adj.push(ft);
        if (ft[1] > ft[0]) { anyContent = true; }
    }
    for (i = 0; i < list.count; i++) {
        ft = adj[i];
        // no meter runs de longitud 0 en Photoshop si otro run conserva texto
        if (anyContent && ft[1] <= ft[0]) { continue; }
        d = list.getObjectValue(i);
        d.putInteger(cFrom, ft[0]);
        d.putInteger(cTo, ft[1]);
        if (resolveFonts && d.hasKey(cTxtS) && d.getType(cTxtS) === DescValueType.OBJECTTYPE) {
            var ts = d.getObjectValue(cTxtS);
            var tsModified = patchStyleDescriptorFont(ts, layerId, i, false);
            if (ts.hasKey(cBaseParentStyle) && ts.getType(cBaseParentStyle) === DescValueType.OBJECTTYPE) {
                var bps = ts.getObjectValue(cBaseParentStyle);
                if (patchStyleDescriptorFont(bps, layerId, i, true)) {
                    ts.putObject(cBaseParentStyle, ts.getObjectType(cBaseParentStyle), bps);
                    tsModified = true;
                }
            }
            if (tsModified) {
                d.putObject(cTxtS, cTxtS, ts);
            }
        }
        nl.putObject(list.getObjectType(i), d);
        info.push([ft[0], ft[1]]);
    }
    return { list: nl, ranges: info };
}

function rangesOf(list) {
    var r = [];
    for (var i = 0; i < list.count; i++) {
        var d = list.getObjectValue(i);
        r.push([d.getInteger(cFrom), d.getInteger(cTo)]);
    }
    return r;
}

// PS a veces elimina rangos consecutivos EXACTAMENTE duplicados al hacer setd
// (mismo [from,to] repetido = misma cobertura de estilo). Se comparan las
// coberturas normalizadas: cualquier cambio real de rangos sigue fallando.
function dedupeRanges(r) {
    var out = [], i;
    for (i = 0; i < r.length; i++) {
        if (i > 0 && r[i][0] === r[i - 1][0] && r[i][1] === r[i - 1][1]) { continue; }
        out.push(r[i]);
    }
    return out;
}

// ---- Normalizacion semantica de rangos (ES3) -------------------------------
// PS puede re-dividir o fusionar runs adyacentes con estilo IDENTICO (p. ej.
// el split trivial "$11|3" -> "$1|13") sin cambiar el formato real. La clave
// de cada run es su fuente PostScript (extractFontsOfRanges, fiable); se
// fusionan los runs adyacentes contiguos con la misma fuente en AMBOS lados
// (esperado y real). Como la edicion solo cambia digitos (no fuentes), la
// secuencia de fuentes por caracter se conserva y cualquier corrupcion de
// fuente sigue detectandose. El conteo de runs y fuentes se re-verifica
// ademas en Python (verify_editable) sobre el TIFF guardado.
function styleKeysOfRanges(list) {
    return extractFontsOfRanges(list);
}
function normalizeRanges(ranges, keys) {
    var out = [], ok = [], i, n;
    for (i = 0; i < ranges.length; i++) {
        n = out.length;
        if (n > 0 && ranges[i][0] === out[n - 1][0] && ranges[i][1] === out[n - 1][1]) {
            continue;
        }
        if (n > 0 && keys[i] === ok[n - 1] && ranges[i][0] <= out[n - 1][1]) {
            if (ranges[i][1] > out[n - 1][1]) { out[n - 1][1] = ranges[i][1]; }
        } else {
            out.push([ranges[i][0], ranges[i][1]]);
            ok.push(keys[i]);
        }
    }
    return out;
}

function editTextLayerAM(jl) {
    var tk = getTextKey();
    var cTxt = charIDToTypeID("Txt ");
    var cTsr = stringIDToTypeID("textStyleRange");
    var cPsr = stringIDToTypeID("paragraphStyleRange");
    var cKern = stringIDToTypeID("kerningRange");

    var origText = tk.getString(cTxt);
    var trail = (normText(origText) === jl.match_text);
    if (!trail && normText(origText) !== stripTrailingCR(jl.match_text)) { throw new Error("Txt no coincide para " + jl.id); }
    var expectNew = trail ? jl.new_text : stripTrailingCR(jl.new_text);

    var oldTsr = tk.getList(cTsr), oldPsr = tk.getList(cPsr);
    var fontsBefore = extractFontsOfRanges(oldTsr);
    var before = { text_len: origText.length, tsr: rangesOf(oldTsr), psr: rangesOf(oldPsr) };

    var newText = applyReplacements(origText, jl.replacements);
    if (newText !== expectNew) { throw new Error("new_text no coincide con el job para " + jl.id); }

    var tsr = rebuildRangeList(oldTsr, jl.replacements, jl.id, true);
    var psr = rebuildRangeList(oldPsr, jl.replacements, jl.id, false);
    tk.putString(cTxt, newText);
    tk.putList(cTsr, tsr.list);
    tk.putList(cPsr, psr.list);
    if (tk.hasKey(cKern) && tk.getList(cKern).count > 0) {
        tk.putList(cKern, rebuildRangeList(tk.getList(cKern), jl.replacements, jl.id, false).list);
    }

    var desc = new ActionDescriptor();
    var ref = new ActionReference();
    ref.putEnumerated(charIDToTypeID("TxLr"), charIDToTypeID("Ordn"), charIDToTypeID("Trgt"));
    desc.putReference(charIDToTypeID("null"), ref);
    desc.putObject(charIDToTypeID("T   "), charIDToTypeID("TxLr"), tk);
    executeAction(charIDToTypeID("setd"), desc, DialogModes.NO);

    // relectura para verificar texto, rangos y fuentes
    var tk2 = getTextKey();
    var afterTsrList = tk2.getList(cTsr);
    var fontsAfter = extractFontsOfRanges(afterTsrList);
    var after = { text: tk2.getString(cTxt), tsr: rangesOf(afterTsrList), psr: rangesOf(tk2.getList(cPsr)) };
    if (after.text !== expectNew) { throw new Error("verificacion fallida: texto " + jl.id); }
    var expTsr = normalizeRanges(tsr.ranges, styleKeysOfRanges(tsr.list));
    var gotTsr = normalizeRanges(after.tsr, styleKeysOfRanges(afterTsrList));
    var expPsr = dedupeRanges(psr.ranges), gotPsr = dedupeRanges(after.psr);
    if (toJSON(gotTsr) !== toJSON(expTsr) || toJSON(gotPsr) !== toJSON(expPsr)) {
        throw new Error("verificacion fallida: rangos " + jl.id +
            " tsr_exp=" + toJSON(expTsr) + " tsr_after=" + toJSON(gotTsr) +
            " psr_exp=" + toJSON(expPsr) + " psr_after=" + toJSON(gotPsr));
    }
    if (after.tsr.length !== tsr.ranges.length || after.psr.length !== psr.ranges.length) {
        RESULT.notes.push("PS normalizo rangos duplicados identicos en " + jl.id +
            " (tsr " + tsr.ranges.length + "->" + after.tsr.length +
            ", psr " + psr.ranges.length + "->" + after.psr.length + ")");
    }
    var expFonts = styleKeysOfRanges(tsr.list);
    for (var i = 0; i < after.tsr.length; i++) {
        var fa = fontsAfter[i];
        if (fa !== "MyriadPro-Regular") { continue; }
        var af = after.tsr[i][0], at = after.tsr[i][1];
        var seg = after.text.substr(af, at - af);
        var isWsOnly = /^[\s\r\n]*$/.test(seg);
        for (var j = 0; j < tsr.ranges.length; j++) {
            var ef = tsr.ranges[j][0], et = tsr.ranges[j][1];
            if (et <= af || ef >= at) { continue; }
            var fb = expFonts[j];
            if (fb && fb !== "MyriadPro-Regular") {
                if (isWsOnly && resolveAppFont(fb) === null) {
                    RESULT.notes.push("run solo espacios con fuente ausente '" + fb + "' normalizado en " + jl.id);
                    continue;
                }
                throw new Error("fuente cayo a MyriadPro-Regular en " + jl.id + " run[" + i + "]: original=" + fb);
            }
        }
    }
    return {
        id: jl.id, layer_path: jl.layer_path,
        tsr_count_before: before.tsr.length, tsr_count_after: after.tsr.length,
        psr_count_before: before.psr.length, psr_count_after: after.psr.length,
        tsr_before: before.tsr, tsr_after: after.tsr, psr_before: before.psr, psr_after: after.psr,
        fonts_before: fontsBefore, fonts_after: fontsAfter,
        text_after: after.text
    };
}

// ---- Limpieza de grupos legacy (recursiva) ----------------------------------
function removeLegacyGroups(container, pathPrefix) {
    var i, sets = container.layerSets;
    for (i = sets.length - 1; i >= 0; i--) {
        var nm = sets[i].name;
        var full = pathPrefix ? pathPrefix + " / " + nm : nm;
        if (isLegacyName(nm)) {
            RESULT.removed_groups.push(full);
            sets[i].remove();
        } else {
            removeLegacyGroups(sets[i], full);
        }
    }
}

// ---- Movimientos de layout (Ligas: dx_px / dy_px en ES3) --------------------
function normPageKey(s) {
    return String(s || "").toLowerCase().replace(/\s+/g, "");
}

function leafOfPath(p) {
    var parts = String(p || "").split(" / ");
    return parts[parts.length - 1];
}

function layoutMoveMatchesLayer(mv, jl, layerObj) {
    if (!mv) { return false; }
    var mvPage = mv.page || mv.page_name || "";
    var jlPage = (jl && jl.page_name) ? jl.page_name : "";
    if (mvPage !== "" && jlPage !== "" && normPageKey(mvPage) !== normPageKey(jlPage)) {
        return false;
    }
    var target = String(mv.layer_name || mv.layer_path || mv.id || "");
    if (target === "") { return false; }
    var domName = (layerObj && layerObj.name) ? String(layerObj.name) : "";
    var jlName = (jl && jl.layer_name) ? String(jl.layer_name) : "";
    var jlPath = (jl && jl.layer_path) ? String(jl.layer_path) : "";
    var jlId = (jl && jl.id) ? String(jl.id) : "";
    var jlLeaf = leafOfPath(jlPath);
    var targetLeaf = leafOfPath(target);
    return (
        target === domName ||
        target === jlName ||
        target === jlPath ||
        target === jlId ||
        target === jlLeaf ||
        (targetLeaf !== "" && (targetLeaf === domName || targetLeaf === jlName || targetLeaf === jlLeaf))
    );
}

function applyLayerTranslation(layer, mv, jl, usedFlags, idx) {
    var dx = (mv.dx_px !== undefined && mv.dx_px !== null) ? Number(mv.dx_px) : Number(mv.dx || 0);
    var dy = (mv.dy_px !== undefined && mv.dy_px !== null) ? Number(mv.dy_px) : Number(mv.dy || 0);
    usedFlags[idx] = true;
    if ((!isFinite(dx) || dx === 0) && (!isFinite(dy) || dy === 0)) {
        return null;
    }
    if (!isFinite(dx)) { dx = 0; }
    if (!isFinite(dy)) { dy = 0; }
    var recMove = {
        page: (jl && jl.page_name) ? jl.page_name : (mv.page || mv.page_name || null),
        layer_name: (layer && layer.name) ? String(layer.name) : String(mv.layer_name || ""),
        layer_path: (jl && jl.layer_path) ? jl.layer_path : (mv.layer_path || null),
        id: (jl && jl.id) ? jl.id : (mv.id || null),
        dx_px: dx,
        dy_px: dy,
        ok: false
    };
    try {
        layer.translate(UnitValue(dx, "px"), UnitValue(dy, "px"));
        recMove.ok = true;
        RESULT.layout_moves.push(recMove);
        RESULT.applied_layout_moves.push(recMove);
        log("layout_move ok: " + recMove.layer_name + " dx=" + dx + " dy=" + dy);
    } catch (eMove) {
        recMove.error = String(eMove);
        RESULT.notes.push("layout_move error en " + recMove.layer_name + ": " + eMove);
        log("layout_move error en " + recMove.layer_name + ": " + eMove);
    }
    return recMove;
}

function findVisibleLayerInContainer(container, targetName) {
    var i, it, leaf = leafOfPath(targetName);
    for (i = 0; i < container.layers.length; i++) {
        it = container.layers[i];
        if (it.typename === "LayerSet") {
            if (!it.visible || isLegacyName(it.name)) { continue; }
            var sub = findVisibleLayerInContainer(it, targetName);
            if (sub) { return sub; }
        } else {
            if (!it.visible) { continue; }
            if (it.name === targetName || it.name === leaf) { return it; }
        }
    }
    return null;
}

// ---- Proteccion del Photoshop del usuario (Pilar 2 / v1.17.0) --------------
// Normaliza rutas para comparar fullName.fsName entre unidades/separadores.
function normFsPath(p) {
    return String(p).replace(/\\/g, "/").toLowerCase();
}

// Devuelve el documento YA ABIERTO con ese mismo archivo, o null.
function findOpenDocumentByPath(path) {
    var target = normFsPath(path), i, d;
    try {
        for (i = 0; i < app.documents.length; i++) {
            d = app.documents[i];
            try {
                if (d.fullName && normFsPath(d.fullName.fsName) === target) { return d; }
            } catch (eFull) {}
        }
    } catch (eDocs) {}
    return null;
}

// =============================================================================
// MAIN
// =============================================================================
var doc = null;
var openedByJob = false;
var tmpOpenSrc = null;
var __prevDisplayDialogs = null;
var __prevRulerUnits = null;
try {
    try { __prevDisplayDialogs = app.displayDialogs; } catch (ePrevD) {}
    try { __prevRulerUnits = app.preferences.rulerUnits; } catch (ePrevR) {}
    app.displayDialogs = DialogModes.NO;
    app.preferences.rulerUnits = Units.PIXELS;
    ensureFolder(OUT_DIR); ensureFolder(PS_DIR); ensureFolder(COMPILED_DIR);
    if (LOG_FILE.exists) { LOG_FILE.remove(); }
    log("start; PS " + app.version);
    log("indice de fuentes diferido (getByName primero)");

    // ---------------- ABRIR (solo lectura: nunca se guarda sobre JOB.source) ---
    // Si el usuario YA tiene ese .tif abierto, se abre una copia temporal para
    // no cerrarle su pestana ni pisar sus cambios sin guardar.
    var tOpen = nowS();
    var openSrc = JOB.source;
    if (findOpenDocumentByPath(JOB.source)) {
        tmpOpenSrc = OUT_DIR + "/_tmp_open_src.tif";
        var tmpOpenFile = new File(tmpOpenSrc);
        if (tmpOpenFile.exists) { tmpOpenFile.remove(); }
        if (!new File(JOB.source).copy(tmpOpenFile)) {
            throw new Error("no se pudo copiar el maestro ya abierto: " + JOB.source);
        }
        openSrc = tmpOpenSrc;
        log("maestro ya abierto en Photoshop; se usa copia temporal " + tmpOpenSrc);
    }
    doc = app.open(new File(openSrc));
    try {
        openedByJob = !!(doc && doc.fullName &&
                         normFsPath(doc.fullName.fsName) === normFsPath(openSrc));
    } catch (eOwn) { openedByJob = false; }
    RESULT.stages.open_s = round3(nowS() - tOpen);
    var docProfileName = "";
    try { docProfileName = String(doc.colorProfileName || ""); } catch (eProf) { docProfileName = ""; }
    RESULT.doc = {
        name: doc.name, width: doc.width.as("px"), height: doc.height.as("px"),
        resolution: doc.resolution, mode: String(doc.mode), profile: docProfileName,
        top_layers: doc.layers.length
    };
    log("abierto " + doc.name + " " + RESULT.doc.width + "x" + RESULT.doc.height + " " + RESULT.doc.mode + " " + RESULT.doc.profile);

    var origVis = flag("save_editable_tiff", false) ? snapshotTopVisibility(doc) : null;
    var pages = JOB.pages || [];
    var i, j, pg;

    // pre-localizacion de capas a editar (jerarquia completa + texto)
    // Solo si hay ediciones: cada busqueda recorre el DOM por COM.
    var LY = {};
    var usedEdit = [];
    if (flag("apply_edits", false)) {
        for (i = 0; i < JOB.layers.length; i++) {
            var jl0 = JOB.layers[i];
            var loc = findLayerByPathAndText(doc, jl0.layer_path, jl0.match_text, usedEdit,
                                             jl0.expected_visible);
            if (!loc) { throw new Error("capa no encontrada o texto no coincide: " + jl0.id + " (" + jl0.layer_path + ")"); }
            LY[jl0.id] = loc;
            usedEdit.push(loc);
            log("capa " + jl0.id + " (idx " + jl0.layer_index + ") -> '" + loc.name + "' visible=" + loc.visible);
        }
    }

    // pre-localizacion de capas de precio por pagina (para fondos congelados)
    // 1 spec por capa fisica: TODAS las capas de precio ACTIVAS se ocultan al
    // congelar (incluidas las que comparten ruta con otra). NUNCA se lee
    // pl.visible aqui: con el grupo "Pag X" oculto el DOM devuelve la
    // visibilidad EFECTIVA (false); el bit real llega en expected_visible.
    // Solo se localizan si se van a compilar fondos.
    var PRICE = {};
    var usedPrice = [];
    if (flag("compile_backgrounds", false)) {
        for (i = 0; i < pages.length; i++) {
            pg = pages[i];
            var arr = [];
            var specs = pg.price_layer_specs || [];
            for (j = 0; j < specs.length; j++) {
                var pl = findLayerByPathAndText(doc, specs[j].layer_path, specs[j].match_text, usedPrice,
                                                specs[j].expected_visible);
                if (!pl) { throw new Error("capa de precio no encontrada: " + specs[j].layer_path); }
                usedPrice.push(pl);
                arr.push({ layer: pl, expected: (specs[j].expected_visible !== false) });
            }
            PRICE[pg.name] = arr;
        }
    }

    // pre-localizacion de capas a ocultar (borrado de platillos)
    var HIDE = [];
    var usedHide = [];
    var hideLayers = (JOB.hide_layers && (JOB.hide_layers instanceof Array)) ? JOB.hide_layers : [];
    if (flag("apply_edits", false)) {
        for (i = 0; i < hideLayers.length; i++) {
            var hl = hideLayers[i];
            var hLoc = null;
            try {
                hLoc = findLayerByPathAndText(doc, hl.layer_path, hl.match_text, usedHide);
            } catch (eHideFind) { hLoc = null; }
            if (!hLoc) { hLoc = findLayerByPath(doc, hl.layer_path); }
            if (hLoc) { usedHide.push(hLoc); }
            HIDE.push({ spec: hl, layer: hLoc });
        }
    }

    // ---------------- ORIGINALES (antes de editar, con precios) ---------------
    if (flag("export_originals", false)) {
        var tOrig = nowS();
        for (i = 0; i < pages.length; i++) {
            pg = pages[i];
            showOnlyJobPage(doc, pg);
            saveFlatTiff(doc, COMPILED_DIR + "/" + pg.slug + "_orig_cmyk.tif");
            log("original " + pg.name + " ok");
        }
        RESULT.stages.originals_s = round3(nowS() - tOrig);
    }

    // ---------------- FONDOS CONGELADOS (sin capas de precio) -----------------
    if (flag("compile_backgrounds", false)) {
        var tComp = nowS();
        for (i = 0; i < pages.length; i++) {
            pg = pages[i];
            showOnlyJobPage(doc, pg);
            var plArr = PRICE[pg.name];
            for (j = 0; j < plArr.length; j++) {
                if (plArr[j].expected) { plArr[j].layer.visible = false; }
            }
            var bgPath = COMPILED_DIR + "/" + pg.slug + "_bg_cmyk.tif";
            saveFlatTiff(doc, bgPath);
            for (j = 0; j < plArr.length; j++) {
                if (plArr[j].expected) { plArr[j].layer.visible = true; }
            }
            RESULT.compiled_pages.push({ page: pg.name, slug: pg.slug, background: bgPath });
            log("fondo congelado " + pg.name + " ok (" + plArr.length + " capas precio ocultas)");
        }
        RESULT.stages.compile_s = round3(nowS() - tComp);
    }

    // ---------------- EDICION Action Manager ----------------------------------
    var layoutMoves = (JOB.layout_moves && (JOB.layout_moves instanceof Array)) ? JOB.layout_moves : [];
    var usedLayoutMoves = [];
    for (i = 0; i < layoutMoves.length; i++) { usedLayoutMoves.push(false); }

    if (flag("apply_edits", false)) {
        var tEdit = nowS();
        for (i = 0; i < JOB.layers.length; i++) {
            var jl = JOB.layers[i];
            // Jamás editar/activar una capa oculta: capa fantasma garantizada.
            if (jl.expected_visible === false) {
                RESULT.notes.push("capa oculta no editada: " + jl.id + " (" + jl.layer_path + ")");
                log("omitida capa oculta " + jl.id);
                continue;
            }
            if (jl.page_name) { setPageVisible(doc, jl.page_name, true); }
            assertEditableVisibility(jl, LY[jl.id]);
            doc.activeLayer = LY[jl.id];
            var rec = editTextLayerAM(jl);
            // doc.activeLayer puede volver visible una capa oculta: se impone el
            // bit real del PSD (nunca se confia en el DOM).
            try { LY[jl.id].visible = (jl.expected_visible !== false); } catch (eVis) {}
            if (layoutMoves.length > 0 && jl.expected_visible !== false) {
                for (j = 0; j < layoutMoves.length; j++) {
                    if (usedLayoutMoves[j]) { continue; }
                    if (layoutMoveMatchesLayer(layoutMoves[j], jl, LY[jl.id])) {
                        var mRec = applyLayerTranslation(LY[jl.id], layoutMoves[j], jl, usedLayoutMoves, j);
                        try { LY[jl.id].visible = (jl.expected_visible !== false); } catch (eVisMove) {}
                        if (mRec) { rec.layout_move = mRec; }
                    }
                }
            }
            RESULT.edit_log.push(rec);
            RESULT.edited_layers.push(jl.id);
            log("editada " + jl.id + " -> " + rec.text_after.replace(/\r/g, "|"));
        }
        if (layoutMoves.length > 0) {
            for (j = 0; j < layoutMoves.length; j++) {
                if (usedLayoutMoves[j]) { continue; }
                var mvRem = layoutMoves[j];
                if (!mvRem || mvRem.expected_visible === false) { continue; }
                var mvPg = mvRem.page || mvRem.page_name || "";
                var mvTarget = String(mvRem.layer_path || mvRem.layer_name || "");
                if (mvTarget === "") { continue; }
                if (mvPg !== "") { setPageVisible(doc, mvPg, true); }
                var fullPath = (mvPg !== "" && mvTarget.indexOf(" / ") < 0) ? (mvPg + " / " + mvTarget) : mvTarget;
                var remLayer = findLayerByPath(doc, fullPath);
                if (!remLayer && mvPg !== "") {
                    var pgSet = childSetByName(doc, mvPg);
                    if (pgSet) { remLayer = findVisibleLayerInContainer(pgSet, mvTarget); }
                }
                if (remLayer && remLayer.visible) {
                    applyLayerTranslation(remLayer, mvRem, { page_name: mvPg, layer_path: fullPath }, usedLayoutMoves, j);
                    try { remLayer.visible = true; } catch (eVisRem) {}
                }
            }
        }
        // ocultar capas de platillos eliminados DESPUES de congelar fondos y
        // reacomodar; solo True->False sobre capas explicitamente listadas.
        for (i = 0; i < HIDE.length; i++) {
            var hEntry = HIDE[i];
            if (!hEntry.layer) {
                RESULT.notes.push("capa a ocultar no encontrada: " + hEntry.spec.layer_path);
                log("no encontrada capa a ocultar " + hEntry.spec.layer_path);
                continue;
            }
            try { hEntry.layer.visible = false; } catch (eHideApply) {}
            RESULT.hidden_layers.push({
                page: hEntry.spec.page_name,
                layer_path: hEntry.spec.layer_path,
                layer_name: hEntry.layer.name
            });
            log("ocultada capa " + hEntry.layer.name + " (" + hEntry.spec.layer_path + ")");
        }
        RESULT.stages.edit_s = round3(nowS() - tEdit);
    }

    // ---------------- REVIEWS (JPG sRGB / PDF CMYK por pagina) ----------------
    if (flag("export_review_jpg", false) || flag("export_print_pdf", false)) {
        var tRev = nowS();
        if (flag("export_review_jpg", false)) { ensureFolder(OUT_DIR + "/jpg"); }
        if (flag("export_print_pdf", false)) { ensureFolder(OUT_DIR + "/pdf"); }
        for (i = 0; i < pages.length; i++) {
            pg = pages[i];
            showOnlyJobPage(doc, pg);
            var outSlug = pg.output_slug ? pg.output_slug : pg.slug;
            var jpgPath = flag("export_review_jpg", false) ? OUT_DIR + "/jpg/" + outSlug + "_review.jpg" : null;
            var pdfPath = flag("export_print_pdf", false) ? OUT_DIR + "/pdf/" + outSlug + "_print.pdf" : null;
            exportPageReview(doc, jpgPath, pdfPath);
            log("review " + pg.name + " ok");
        }
        RESULT.stages.review_s = round3(nowS() - tRev);
    }

    // ---------------- TIFF PLANOS CMYK POR PAGINA (post-edicion) --------------
    // Opcional (default false): base 100% Photoshop para el PDF CMYK FOGRA39
    // que construye Python. Incluye paginas ocultas (showOnlyPage las fuerza).
    if (flag("export_flat_cmyk_tiff", false)) {
        var tFlat = nowS();
        var flatDir = JOB.flat_tiff_dir || (OUT_DIR + "/flat");
        ensureFolder(flatDir);
        for (i = 0; i < pages.length; i++) {
            pg = pages[i];
            showOnlyJobPage(doc, pg);
            var flatPath = flatDir + "/" + pg.slug + "_flat_cmyk.tif";
            saveFlatTiff(doc, flatPath);
            RESULT.flat_tiffs.push({ page: pg.name, slug: pg.slug, path: flatPath });
            log("plano cmyk " + pg.name + " ok");
        }
        RESULT.stages.flat_tiff_s = round3(nowS() - tFlat);
    }

    // ---------------- TIFF EDITABLE CON CAPAS (limpio) ------------------------
    if (flag("save_editable_tiff", false)) {
        var tEditable = nowS();
        // Regla 2: el bit visible real del maestro manda. NO se fuerza ninguna
        // pagina visible (los grupos "Pag X" son artboards y suelen estar
        // ocultos); forzarla producia fantasmas (p. ej. Pag 14 False->True).
        restoreTopVisibility(doc, origVis);
        if (flag("clean_legacy_groups", true)) {
            removeLegacyGroups(doc, "");
        }
        var edPath = JOB.editable_tiff_path || (OUT_DIR + "/editable.tif");
        ensureFolder(parentDir(edPath));
        saveLayeredTiff(doc, edPath);
        RESULT.editable_tiff = edPath;
        RESULT.stages.editable_save_s = round3(nowS() - tEditable);
        log("editable ok -> " + edPath + " (grupos legacy eliminados: " + RESULT.removed_groups.length + ")");
    }

    RESULT.ok = true;
} catch (err) {
    RESULT.ok = false;
    RESULT.error = String(err) + (err.line ? " (line " + err.line + ")" : "");
    log("ERROR: " + RESULT.error);
} finally {
    // Higiene R4: restaurar SIEMPRE rulerUnits y cerrar el documento MIENTRAS
    // DialogModes.NO sigue activo. Si se restaura displayDialogs=ALL antes,
    // Photoshop 2024 abre el dialogo modal "Preferencias" al cambiar
    // rulerUnits y cuelga el lote antes de escribir el centinela.
    try { app.displayDialogs = DialogModes.NO; } catch (eNoD) {}
    try {
        if (__prevRulerUnits !== null && app.preferences.rulerUnits !== __prevRulerUnits) {
            app.preferences.rulerUnits = __prevRulerUnits;
        }
    } catch (eRestR) {}
    try {
        if (doc && openedByJob) {
            doc.close(SaveOptions.DONOTSAVECHANGES);
            doc = null;
        }
    } catch (e) { log("close error " + e); }
    try { if (__prevDisplayDialogs !== null) { app.displayDialogs = __prevDisplayDialogs; } } catch (eRestD) {}
}

// Borra la copia temporal, nunca el maestro que el usuario tenia abierto.
if (tmpOpenSrc) {
    try {
        var tmpCleanup = new File(tmpOpenSrc);
        if (tmpCleanup.exists) { tmpCleanup.remove(); }
    } catch (eTmp) { log("tmp cleanup error " + eTmp); }
}

try { writeResult(); } catch (e) {}
if (JOB.keep_open === true) {
    log("fin; Photoshop queda abierto (keep_open=true)");
} else {
    log("fin; saliendo de Photoshop");
    try {
        executeAction(charIDToTypeID("quit"), new ActionDescriptor(), DialogModes.NO);
    } catch (eQuit) {}
}
