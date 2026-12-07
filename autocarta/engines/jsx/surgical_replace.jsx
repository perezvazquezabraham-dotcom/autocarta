// =============================================================================
// surgical_replace.jsx  --  Hito 0.2 / Prueba A (Photoshop Action Manager)
//
// Edicion QUIRURGICA de precios en capas de texto via Action Manager (textKey):
//   * NUNCA se usa layer.textItem.contents = ... (rompe StyleRuns).
//   * Solo se actualizan Txt , From y T    de textStyleRange/paragraphStyleRange.
//   * El documento fuente JAMAS se guarda (cierre con DONOTSAVECHANGES).
//
// Requiere la variable global JOB (generada por Python en job_data.jsx).
// ExtendScript = ES3: sin JSON, sin Array.indexOf, sin trailing commas.
// =============================================================================

var T_START = new Date().getTime();
var RESULT = {
    ok: false, error: null, stages: {}, edited_layers: [], edit_log: [],
    doc: {}, files: {}, notes: [], removed_groups: [], font_resolutions: []
};
var OUT_DIR = JOB.out_dir;                 // .../out/poc
var PS_DIR = OUT_DIR + "/ps";
var COMPILED_DIR = OUT_DIR + "/compiled";
var LOG_FILE = new File(PS_DIR + "/ps_log.txt");
var DUMP_FILE = new File(PS_DIR + "/ps_dump.txt");

function nowS() { return (new Date().getTime() - T_START) / 1000.0; }
function round3(x) { return Math.round(x * 1000) / 1000; }

function log(msg) {
    try {
        LOG_FILE.open("a");
        LOG_FILE.writeln("[" + round3(nowS()) + "s] " + msg);
        LOG_FILE.close();
    } catch (e) {}
}

function dumpLine(msg) {
    try {
        DUMP_FILE.open("a");
        DUMP_FILE.writeln(msg);
        DUMP_FILE.close();
    } catch (e) {}
}

function ensureFolder(p) {
    var f = new Folder(p);
    if (!f.exists) { f.create(); }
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
    RESULT.stages.total_s = round3(nowS());
    var f = new File(PS_DIR + "/ps_result.json");
    f.encoding = "UTF-8";
    f.open("w");
    f.write(toJSON(RESULT));
    f.close();
}

// ---- Volcado de descriptores (diagnostico / calibracion) --------------------
function idName(id) {
    try { return typeIDToCharID(id); } catch (e) {}
    try { return typeIDToStringID(id); } catch (e2) {}
    return "?" + id;
}

function dumpDesc(desc, indent, depth) {
    for (var i = 0; i < desc.count; i++) {
        var k = desc.getKey(i), t = desc.getType(k), line = indent + idName(k) + " = ";
        try {
            switch (t) {
                case DescValueType.STRINGTYPE:
                    var s = desc.getString(k);
                    line += "STR(" + s.length + ") " + (s.length > 120 ? s.substr(0, 120) + "..." : s).replace(/\r/g, "\\r");
                    break;
                case DescValueType.INTEGERTYPE: line += "INT " + desc.getInteger(k); break;
                case DescValueType.DOUBLETYPE: line += "DBL " + desc.getDouble(k); break;
                case DescValueType.BOOLEANTYPE: line += "BOOL " + desc.getBoolean(k); break;
                case DescValueType.UNITDOUBLE:
                    line += "UNIT " + idName(desc.getUnitDoubleType(k)) + " " + desc.getUnitDoubleValue(k); break;
                case DescValueType.ENUMERATEDTYPE:
                    line += "ENUM " + idName(desc.getEnumerationType(k)) + ":" + idName(desc.getEnumerationValue(k)); break;
                case DescValueType.RAWTYPE: line += "RAW(" + desc.getData(k).length + " bytes)"; break;
                case DescValueType.OBJECTTYPE:
                    line += "OBJ " + idName(desc.getObjectType(k));
                    dumpLine(line);
                    if (depth > 0) { dumpDesc(desc.getObjectValue(k), indent + "  ", depth - 1); }
                    continue;
                case DescValueType.LISTTYPE:
                    line += "LIST(" + desc.getList(k).count + ")"; break;
                default: line += "type=" + t;
            }
        } catch (e) { line += "<err " + e + ">"; }
        dumpLine(line);
    }
}

// ---- Localizacion de capas --------------------------------------------------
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

function findGroup(doc, name) {
    for (var i = 0; i < doc.layerSets.length; i++) {
        if (doc.layerSets[i].name === name) { return doc.layerSets[i]; }
    }
    return null;
}

// ---- Visibilidad ------------------------------------------------------------
function showOnlyPage(doc, pageName) {
    for (var i = 0; i < doc.layerSets.length; i++) {
        var ls = doc.layerSets[i], isPage = false;
        for (var j = 0; j < JOB.page_groups.length; j++) {
            if (JOB.page_groups[j] === ls.name) { isPage = true; }
        }
        if (isPage) { ls.visible = (ls.name === pageName); }
    }
}

function snapshotTopVisibility(doc) {
    var snap = [];
    for (var i = 0; i < doc.layers.length; i++) {
        snap.push({ idx: i, name: doc.layers[i].name, vis: doc.layers[i].visible });
    }
    return snap;
}

function restoreTopVisibility(doc, snap) {
    for (var i = 0; i < snap.length; i++) { doc.layers[snap[i].idx].visible = snap[i].vis; }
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

// Abre un TIFF plano ya exportado, y genera PDF (CMYK) + JPG de revision (sRGB).
function exportPdfAndJpg(flatTiffPath, pdfPath, jpgPath) {
    var d2 = app.open(new File(flatTiffPath));
    try {
        if (pdfPath) {
            var p = new PDFSaveOptions();
            try { p.layers = false; } catch (e1) {}
            try { p.preserveEditing = false; } catch (e2) {}
            try { p.embedColorProfile = true; } catch (e3) {}
            try { p.encoding = PDFEncoding.PDFZIP; } catch (e4) {}
            try { p.downSample = PDFResample.NONE; } catch (e5) {}
            try { p.view = false; } catch (e6) {}
            try { p.colorConversion = false; } catch (e7) {}
            try { p.PDFCompatibility = PDFCompatibility.PDF16; } catch (e8) {}
            try { p.optimizeForWeb = false; } catch (e9) {}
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

// ---- Edicion Action Manager -------------------------------------------------
var cTextKey = stringIDToTypeID("textKey");

function getTextKey() {
    var ref = new ActionReference();
    ref.putEnumerated(charIDToTypeID("Lyr "), charIDToTypeID("Ordn"), charIDToTypeID("Trgt"));
    var layerDesc = executeActionGet(ref);
    return layerDesc.getObjectValue(cTextKey);
}

function getLayerDesc() {
    var ref = new ActionReference();
    ref.putEnumerated(charIDToTypeID("Lyr "), charIDToTypeID("Ordn"), charIDToTypeID("Trgt"));
    return executeActionGet(ref);
}

// Aplica los reemplazos de atras hacia adelante sobre el texto ORIGINAL.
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
    // que contiene `s` absorbe lo insertado, los intermedios colapsan y el
    // ultimo conserva su cola. NUNCA lanza (igual que batch_update.jsx).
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

function resolveAppFont(psName) {
    if (!psName || psName === "AdobeInvisFont") { return null; }
    buildFontIndex();

    // 1. Match exacto en app.fonts
    if (PS_FONTS_BY_PS.hasOwnProperty(psName)) {
        return { font: PS_FONTS_BY_PS[psName], changed: false, via: "exact" };
    }

    // 2. Mapeo precalculado desde JOB.font_map
    if (typeof JOB !== "undefined" && JOB.font_map && JOB.font_map.hasOwnProperty(psName)) {
        var entry = JOB.font_map[psName];
        var mapped = (typeof entry === "string") ? entry : (entry && entry.postscript ? entry.postscript : null);
        if (mapped && PS_FONTS_BY_PS.hasOwnProperty(mapped)) {
            return { font: PS_FONTS_BY_PS[mapped], changed: (mapped !== psName), via: "job_font_map" };
        }
    }

    // 3. Fallback determinista contra app.fonts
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

// Devuelve nueva ActionList con From/T    ajustados y (si resolveFonts=true)
// solo las claves de fuente de TxtS resueltas a fuentes instaladas;
// el resto de atributos (Sz  , Clr , Trck, Ldng, HrzS, VrtS, Bsln...) intactos.
function rebuildRangeList(list, reps, layerId, resolveFonts) {
    var nl = new ActionList(), info = [];
    for (var i = 0; i < list.count; i++) {
        var d = list.getObjectValue(i);
        var ft = adjustFromTo(d.getInteger(cFrom), d.getInteger(cTo), reps);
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
    var keysBefore = [], i;
    for (i = 0; i < tk.count; i++) { keysBefore.push(idName(tk.getKey(i))); }

    var oldTsr = tk.getList(cTsr), oldPsr = tk.getList(cPsr);
    var fontsBefore = extractFontsOfRanges(oldTsr);
    var before = { text_len: origText.length, tsr: rangesOf(oldTsr), psr: rangesOf(oldPsr), keys: keysBefore };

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

    // relectura para verificar
    var tk2 = getTextKey();
    var afterTsrList = tk2.getList(cTsr);
    var fontsAfter = extractFontsOfRanges(afterTsrList);
    var after = { text: tk2.getString(cTxt), tsr: rangesOf(afterTsrList), psr: rangesOf(tk2.getList(cPsr)) };
    if (after.text !== expectNew) { throw new Error("verificacion fallida: texto " + jl.id); }
    if (toJSON(after.tsr) !== toJSON(tsr.ranges) || toJSON(after.psr) !== toJSON(psr.ranges)) {
        throw new Error("verificacion fallida: rangos " + jl.id);
    }
    for (i = 0; i < fontsBefore.length && i < fontsAfter.length; i++) {
        var fb = fontsBefore[i], fa = fontsAfter[i];
        if (fb && fb !== "MyriadPro-Regular" && fa === "MyriadPro-Regular") {
            var resolvedCheck = resolveAppFont(fb);
            if (resolvedCheck && resolvedCheck.font) {
                RESULT.notes.push(
                    "ADVERTENCIA fuente cayo a MyriadPro-Regular en " + jl.id +
                    " run[" + i + "]: original=" + fb +
                    ", esperado=" + resolvedCheck.font.postScriptName
                );
            }
        }
    }
    return {
        id: jl.id, tsr_count_before: before.tsr.length, tsr_count_after: after.tsr.length,
        psr_count_before: before.psr.length, psr_count_after: after.psr.length,
        tsr_before: before.tsr, tsr_after: after.tsr, psr_before: before.psr, psr_after: after.psr,
        fonts_before: fontsBefore, fonts_after: fontsAfter,
        keys: keysBefore, text_after: after.text
    };
}

// =============================================================================
// MAIN
// =============================================================================
var doc = null;
try {
    app.displayDialogs = DialogModes.NO;
    app.preferences.rulerUnits = Units.PIXELS;
    ensureFolder(PS_DIR); ensureFolder(COMPILED_DIR);
    if (LOG_FILE.exists) { LOG_FILE.remove(); }
    if (DUMP_FILE.exists) { DUMP_FILE.remove(); }
    log("start; PS " + app.version);
    buildFontIndex();
    log("app.fonts indexadas: " + PS_FONTS_LIST.length);

    // ---------------- ABRIR (solo lectura: nunca se guarda sobre JOB.source) ---
    var tOpen = nowS();
    doc = app.open(new File(JOB.source));
    RESULT.stages.open_s = round3(nowS() - tOpen);
    RESULT.doc = {
        name: doc.name, width: doc.width.as("px"), height: doc.height.as("px"),
        resolution: doc.resolution, mode: String(doc.mode), profile: doc.colorProfileName,
        top_layers: doc.layers.length
    };
    log("abierto " + doc.name + " " + RESULT.doc.width + "x" + RESULT.doc.height + " " + RESULT.doc.mode + " " + RESULT.doc.profile);

    var origVis = snapshotTopVisibility(doc);
    var LY = {}, i, jl;
    for (i = 0; i < JOB.layers.length; i++) {
        jl = JOB.layers[i];
        var grp = findGroup(doc, jl.group);
        if (!grp) { throw new Error("grupo no encontrado: " + jl.group); }
        var found = findTextLayers(grp, jl.match_text, []);
        if (found.length !== 1) { throw new Error("capa no unica " + jl.id + ": " + found.length); }
        LY[jl.id] = found[0];
        log("capa " + jl.id + " -> '" + found[0].name + "' visible=" + found[0].visible);
    }
    var inlineOrigVisible = LY["pag1_inline"] ? LY["pag1_inline"].visible : null;

    // ---------------- BASELINES (antes de editar) -----------------------------
    var tBase = nowS();
    showOnlyPage(doc, "Pag 3");
    saveFlatTiff(doc, PS_DIR + "/baseline_pag3_cmyk.tif");
    log("baseline pag3 ok");

    LY["pag3_nofx"].visible = false;
    LY["pag3_fx"].visible = false;
    saveFlatTiff(doc, COMPILED_DIR + "/pag3_bg_cmyk.tif");
    LY["pag3_nofx"].visible = true;
    LY["pag3_fx"].visible = true;
    log("fondo congelado pag3 ok");

    showOnlyPage(doc, "Pag 1");
    // pag1_inline se activa de forma CONSISTENTE en baseline y after de Pag 1
    if (LY["pag1_inline"]) { LY["pag1_inline"].visible = true; }
    saveFlatTiff(doc, PS_DIR + "/baseline_pag1_cmyk.tif");
    log("baseline pag1 ok");
    RESULT.stages.baselines_s = round3(nowS() - tBase);

    // ---------------- EDICION Action Manager ----------------------------------
    var tEdit = nowS();
    for (i = 0; i < JOB.layers.length; i++) {
        jl = JOB.layers[i];
        doc.activeLayer = LY[jl.id];
        if (i === 0 || jl.id === "pag3_fx") {
            dumpLine("=== " + jl.id + " textKey ===");
            dumpDesc(getTextKey(), "  ", 0);
            dumpLine("=== " + jl.id + " layerEffects ===");
            var ld = getLayerDesc();
            if (ld.hasKey(stringIDToTypeID("layerEffects"))) {
                dumpDesc(ld.getObjectValue(stringIDToTypeID("layerEffects")), "  ", 4);
            }
        }
        var rec = editTextLayerAM(jl);
        RESULT.edit_log.push(rec);
        RESULT.edited_layers.push(jl.id);
        log("editada " + jl.id + " -> " + rec.text_after.replace(/\r/g, "|"));
    }
    RESULT.stages.edit_s = round3(nowS() - tEdit);

    // ---------------- EXPORTACIONES -------------------------------------------
    var tExp = nowS();
    showOnlyPage(doc, "Pag 3");
    var after3 = PS_DIR + "/ps_pag3_after_cmyk.tif";
    saveFlatTiff(doc, after3);
    exportPdfAndJpg(after3, PS_DIR + "/ps_pag3_print.pdf", PS_DIR + "/pag3_review.jpg");
    log("export pag3 ok");

    showOnlyPage(doc, "Pag 1");
    if (LY["pag1_inline"]) { LY["pag1_inline"].visible = true; }
    var after1 = PS_DIR + "/ps_pag1_after_cmyk.tif";
    saveFlatTiff(doc, after1);
    exportPdfAndJpg(after1, null, PS_DIR + "/pag1_review.jpg");
    log("export pag1 ok");
    RESULT.stages.export_s = round3(nowS() - tExp);

    // ---------------- TIFF EDITABLE CON CAPAS ---------------------------------
    var tEditable = nowS();
    restoreTopVisibility(doc, origVis);
    if (LY["pag1_inline"] && inlineOrigVisible !== null) { LY["pag1_inline"].visible = inlineOrigVisible; }
    showOnlyPage(doc, "Pag 3");
    // elimina grupos obsoletos ("viejo"/"antiguos") si existieran
    for (i = doc.layerSets.length - 1; i >= 0; i--) {
        var nm = doc.layerSets[i].name, low = nm.toLowerCase();
        if (low.indexOf("viejo") >= 0 || low.indexOf("antiguos") >= 0) {
            RESULT.removed_groups.push(nm);
            doc.layerSets[i].remove();
        }
    }
    saveLayeredTiff(doc, PS_DIR + "/ps_editable_clean.tif");
    RESULT.stages.editable_save_s = round3(nowS() - tEditable);
    log("editable ok");
    RESULT.ok = true;
} catch (err) {
    RESULT.ok = false;
    RESULT.error = String(err) + (err.line ? " (line " + err.line + ")" : "");
    log("ERROR: " + RESULT.error);
}

try {
    if (doc) { doc.close(SaveOptions.DONOTSAVECHANGES); }
} catch (e) { log("close error " + e); }

try { writeResult(); } catch (e) {}
log("fin; saliendo de Photoshop");
try {
    executeAction(charIDToTypeID("quit"), new ActionDescriptor(), DialogModes.NO);
} catch (e) {}
