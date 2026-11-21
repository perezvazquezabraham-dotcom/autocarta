// =============================================================================
// ai_inspect_and_update.jsx  --  Adobe Illustrator ExtendScript (ES3 puro)
//
// Acciones (payload JSON leido por run_illustrator_jsx):
//   action = "inspect"        -> artboards + cada TextFrame visible/no bloqueado
//                               (indice, ruta de capa, bounds, texto, fuente,
//                               tamano, CMYK, artboard).
//   action = "update_export"  -> reemplazos quirurgicos de texto en vivo
//                               (mantiene vectores, estilos de caracter y
//                               swatches CMYK) + copia .ai + PDF + JPG por
//                               artboard, todos en rutas NUEVAS.
//
// SEGURIDAD: se abre SOLO JOB.source y se cierra SOLO ese documento con
// SaveOptions.DONOTSAVECHANGES. NUNCA se cierran otros documentos, NUNCA se
// llama a quit, NUNCA se guarda sobre el original.
//
// Sin let/const/arrow/JSON nativo/comas finales (compatible con batch_update.jsx).
// =============================================================================

var AI_RESULT = {
    ok: false, action: null, source: null, error: null,
    doc: {}, artboards: [], text_frames: [], edits: [],
    files: { ai: null, pdf: null, jpg: [] }, notes: []
};
var AI_DOC = null;
var AI_JOB = null;

// ---- JSON minimo ES3: serializador -----------------------------------------
function jstr(s) {
    var out = '"', i, c, code, h;
    for (i = 0; i < s.length; i++) {
        c = s.charAt(i); code = s.charCodeAt(i);
        if (c === '"') { out += '\\"'; }
        else if (c === '\\') { out += '\\\\'; }
        else if (c === '\r') { out += '\\r'; }
        else if (c === '\n') { out += '\\n'; }
        else if (c === '\t') { out += '\\t'; }
        else if (code < 32 || code > 126) {
            h = code.toString(16);
            while (h.length < 4) { h = '0' + h; }
            out += '\\u' + h;
        } else { out += c; }
    }
    return out + '"';
}

function toJSON(v) {
    var t = typeof v, i, parts, k;
    if (v === null || v === undefined) { return 'null'; }
    if (t === 'string') { return jstr(v); }
    if (t === 'number') { return isFinite(v) ? String(v) : 'null'; }
    if (t === 'boolean') { return v ? 'true' : 'false'; }
    if (v instanceof Array) {
        parts = [];
        for (i = 0; i < v.length; i++) { parts.push(toJSON(v[i])); }
        return '[' + parts.join(',') + ']';
    }
    parts = [];
    for (k in v) {
        if (v.hasOwnProperty(k)) { parts.push(jstr(k) + ':' + toJSON(v[k])); }
    }
    return '{' + parts.join(',') + '}';
}

// ---- JSON minimo ES3: parser (payload escrito por Python) -------------------
function jparse(text) {
    var s = String(text), i = 0;

    function ws() {
        while (i < s.length && /[ \t\r\n]/.test(s.charAt(i))) { i++; }
    }

    function pstr() {
        var out = '', c, e, j, oct;
        i++; // comilla de apertura
        while (i < s.length) {
            c = s.charAt(i++);
            if (c === '"') { return out; }
            if (c === '\\') {
                e = s.charAt(i++);
                if (e === 'u') {
                    out += String.fromCharCode(parseInt(s.substr(i, 4), 16));
                    i += 4;
                } else if (e === 'n') { out += '\n'; }
                else if (e === 'r') { out += '\r'; }
                else if (e === 't') { out += '\t'; }
                else if (e === 'b') { out += '\b'; }
                else if (e === 'f') { out += '\f'; }
                else { out += e; }
            } else { out += c; }
        }
        throw new Error('JSON: cadena sin cierre');
    }

    function pval() {
        var c, obj, key, arr, m;
        ws();
        c = s.charAt(i);
        if (c === '"') { return pstr(); }
        if (c === '{') {
            i++; obj = {}; ws();
            if (s.charAt(i) === '}') { i++; return obj; }
            while (i < s.length) {
                ws(); key = pstr(); ws();
                if (s.charAt(i) !== ':') { throw new Error('JSON: esperado :'); }
                i++;
                obj[key] = pval(); ws();
                if (s.charAt(i) === ',') { i++; continue; }
                if (s.charAt(i) === '}') { i++; return obj; }
                throw new Error('JSON: esperado , o }');
            }
        }
        if (c === '[') {
            i++; arr = []; ws();
            if (s.charAt(i) === ']') { i++; return arr; }
            while (i < s.length) {
                arr.push(pval()); ws();
                if (s.charAt(i) === ',') { i++; continue; }
                if (s.charAt(i) === ']') { i++; return arr; }
                throw new Error('JSON: esperado , o ]');
            }
        }
        if (s.substr(i, 4) === 'true') { i += 4; return true; }
        if (s.substr(i, 5) === 'false') { i += 5; return false; }
        if (s.substr(i, 4) === 'null') { i += 4; return null; }
        m = /^-?\d+(?:\.\d+)?(?:[eE][+\-]?\d+)?/.exec(s.substr(i));
        if (m) { i += m[0].length; return parseFloat(m[0]); }
        throw new Error('JSON: valor invalido en ' + i);
    }

    var out = pval();
    ws();
    return out;
}

function readPayload() {
    var path = (typeof AI_JOB_PAYLOAD_PATH !== 'undefined') ? AI_JOB_PAYLOAD_PATH : null;
    var f, txt;
    if (!path) {
        if (typeof AI_JOB !== 'undefined' && AI_JOB) { return AI_JOB; }
        throw new Error('falta AI_JOB_PAYLOAD_PATH');
    }
    f = new File(path);
    f.encoding = 'UTF-8';
    if (!f.open('r')) { throw new Error('no se pudo leer payload: ' + path); }
    txt = f.read();
    f.close();
    return jparse(txt);
}

function resultPath() {
    if (AI_JOB.result_path) { return AI_JOB.result_path; }
    if (AI_JOB.out_dir) { return AI_JOB.out_dir + '/ai_result.json'; }
    return './ai_result.json';
}

function writeResult() {
    var f = new File(resultPath());
    f.encoding = 'UTF-8';
    f.open('w');
    f.write(toJSON(AI_RESULT));
    f.close();
}

// ---- Utilidades -------------------------------------------------------------
function round3(x) { return Math.round(x * 1000) / 1000; }

function ensureFolder(p) {
    var f = new Folder(p), parts, cur, i;
    if (f.exists) { return; }
    parts = String(p).split('/'); cur = '';
    for (i = 0; i < parts.length; i++) {
        if (parts[i] === '') { continue; }
        cur = (cur === '') ? parts[i] : cur + '/' + parts[i];
        var ff = new Folder(cur);
        if (!ff.exists) { ff.create(); }
    }
}

function parentDir(p) {
    var s = String(p), idx = s.lastIndexOf('/');
    return idx > 0 ? s.substr(0, idx) : s;
}

function layerPath(li) {
    var parts = [], cur = li, guard = 0;
    while (cur && cur.typename !== 'Document' && guard < 32) {
        parts.unshift(cur.name || '');
        cur = cur.parent;
        guard++;
    }
    return parts.join(' / ');
}

function artboardsOf(doc) {
    var out = [], i, ab, r;
    for (i = 0; i < doc.artboards.length; i++) {
        ab = doc.artboards[i];
        r = ab.artboardRect;
        out.push({
            index: i,
            name: ab.name,
            rect_pt: [round3(r[0]), round3(r[1]), round3(r[2]), round3(r[3])],
            width_pt: round3(Math.abs(r[2] - r[0])),
            height_pt: round3(Math.abs(r[3] - r[1])),
            width_cm: round3(Math.abs(r[2] - r[0]) * 2.54 / 72),
            height_cm: round3(Math.abs(r[3] - r[1]) * 2.54 / 72)
        });
    }
    return out;
}

function artboardIndexFor(bounds, arts) {
    var x = bounds[0], y = bounds[1], i, r, x0, x1, y0, y1;
    for (i = 0; i < arts.length; i++) {
        r = arts[i].rect_pt;
        x0 = Math.min(r[0], r[2]); x1 = Math.max(r[0], r[2]);
        y0 = Math.min(r[1], r[3]); y1 = Math.max(r[1], r[3]);
        if (x >= x0 && x <= x1 && y >= y0 && y <= y1) { return i; }
    }
    return 0;
}

function cmykOf(frame) {
    try {
        var c = frame.textRange.characterAttributes.fillColor;
        if (c && c.typename === 'CMYKColor') {
            return [round3(c.cyan), round3(c.magenta), round3(c.yellow), round3(c.black)];
        }
    } catch (e) {}
    return null;
}

// ---- inspect ---------------------------------------------------------------
function inspectTextFrames(doc, arts) {
    var out = [], i, tf, b, cm, font, size;
    for (i = 0; i < doc.textFrames.length; i++) {
        tf = doc.textFrames[i];
        if (tf.hidden === true || tf.locked) { continue; }
        if (tf.layer && (!tf.layer.visible || tf.layer.locked)) { continue; }
        b = tf.geometricBounds;
        cm = [round3(b[0]), round3(b[1]), round3(b[2]), round3(b[3])];
        font = null; size = null;
        try {
            font = tf.textRange.characterAttributes.textFont.name;
            size = round3(tf.textRange.characterAttributes.size);
        } catch (e) {}
        out.push({
            index: i,
            name: tf.name,
            layer_path: tf.layer ? layerPath(tf.layer) : '',
            geometricBounds_pt: cm,
            geometricBounds_cm: [
                round3(b[0] * 2.54 / 72), round3(b[1] * 2.54 / 72),
                round3(b[2] * 2.54 / 72), round3(b[3] * 2.54 / 72)
            ],
            contents: tf.contents,
            font: font,
            size_pt: size,
            cmyk: cmykOf(tf),
            artboard_index: artboardIndexFor([b[0], b[1]], arts)
        });
    }
    return out;
}

// ---- update_export ---------------------------------------------------------
function resolveFrame(doc, ed, used) {
    var idx = (ed.index !== undefined && ed.index !== null) ? ed.index : ed.text_frame_index;
    var tf, want, i;
    if (idx !== undefined && idx !== null && doc.textFrames[idx]) {
        tf = doc.textFrames[idx];
        for (i = 0; i < used.length; i++) { if (used[i] === tf) { return null; } }
        return tf;
    }
    want = ed.find !== undefined ? ed.find
         : (ed.match_text !== undefined ? ed.match_text : ed.old_text);
    if (want !== undefined && want !== null) {
        for (i = 0; i < doc.textFrames.length; i++) {
            tf = doc.textFrames[i];
            if (tf.contents !== want) { continue; }
            var taken = false, k;
            for (k = 0; k < used.length; k++) { if (used[k] === tf) { taken = true; } }
            if (!taken) { return tf; }
        }
    }
    return null;
}

function applyEdit(doc, ed, used) {
    var tf = resolveFrame(doc, ed, used);
    if (!tf) { throw new Error('TextFrame no encontrado para edicion: ' + toJSON(ed)); }
    used.push(tf);

    var before = String(tf.contents);
    var after = before;
    if (ed.replacements && ed.replacements.length) {
        var reps = ed.replacements.slice(0).sort(function (a, b) { return b.start - a.start; });
        var i, r, seg;
        for (i = 0; i < reps.length; i++) {
            r = reps[i];
            seg = before.substr(r.start, r.end - r.start);
            if (r.old !== undefined && seg !== r.old) {
                throw new Error('reemplazo no coincide en [' + r.start + ',' + r.end + ')');
            }
            // Asignar sobre el TextRange conserva los atributos de caracter del rango.
            tf.textRange.characters(r.start + 1, r.end - r.start).contents = r.new;
        }
        after = String(tf.contents);
    } else {
        var newText = ed.new_text !== undefined ? ed.new_text
                    : (ed.text !== undefined ? ed.text : ed.replace);
        if (newText === undefined || newText === null) {
            throw new Error('edicion sin texto nuevo');
        }
        var oldText = ed.find !== undefined ? ed.find
                    : (ed.match_text !== undefined ? ed.match_text : ed.old_text);
        if (oldText !== undefined && oldText !== null && before !== oldText) {
            throw new Error('TextFrame no coincide con find/match_text');
        }
        tf.contents = newText;
        after = String(tf.contents);
    }
    return {
        index: (ed.index !== undefined && ed.index !== null) ? ed.index : null,
        layer_path: tf.layer ? layerPath(tf.layer) : '',
        before: before, after: after
    };
}

function exportOutputs(doc, arts) {
    var out = AI_JOB.out_dir;
    var base = AI_JOB.base_name || 'document';
    var i, jpgPath, jo, pdfPath, po, aiPath;

    ensureFolder(out);

    // 1) JPG por artboard (antes de cualquier saveAs).
    if (AI_JOB.export_jpg !== false) {
        ensureFolder(out + '/jpg');
        for (i = 0; i < arts.length; i++) {
            try { doc.artboards.setActiveArtboardIndex(i); } catch (e) {}
            jpgPath = out + '/jpg/' + base + '_artboard_' + (i + 1) + '.jpg';
            jo = new ExportOptionsJPEG();
            try { jo.qualitySetting = 90; } catch (e1) {}
            try { jo.antiAliasing = true; } catch (e2) {}
            try { jo.optimization = true; } catch (e3) {}
            try { jo.artBoardClipping = true; } catch (e4) {}
            doc.exportFile(new File(jpgPath), ExportType.JPEG, jo);
            AI_RESULT.files.jpg.push(jpgPath);
        }
    }

    // 2) PDF de impresion (vectorial; nunca rasterizado).
    if (AI_JOB.export_pdf !== false) {
        pdfPath = out + '/' + base + '_print.pdf';
        po = new PDFSaveOptions();
        try { po.preserveEditability = true; } catch (e6) {}
        doc.saveAs(new File(pdfPath), po);
        AI_RESULT.files.pdf = pdfPath;
    }

    // 3) Copia .ai editable (NUNCA sobre JOB.source). Ultima para que el
    //    documento siga siendo un AI nativo durante las exportaciones.
    if (AI_JOB.save_editable_ai !== false) {
        aiPath = out + '/' + base + '_edited.ai';
        ensureFolder(parentDir(aiPath));
        doc.saveAs(new File(aiPath));
        AI_RESULT.files.ai = aiPath;
    }
}

// =============================================================================
// MAIN
// =============================================================================
try {
    AI_JOB = readPayload();
    AI_RESULT.action = AI_JOB.action || 'inspect';
    AI_RESULT.source = AI_JOB.source || null;
    if (typeof app === 'undefined') { throw new Error('ExtendScript app no disponible'); }
    try { app.userInteractionLevel = UserInteractionLevel.DONTDISPLAYALERTS; } catch (e) {}

    AI_DOC = app.open(new File(AI_JOB.source));
    AI_RESULT.artboards = artboardsOf(AI_DOC);
    AI_RESULT.doc = {
        name: AI_DOC.name,
        artboard_count: AI_RESULT.artboards.length,
        text_frame_count: AI_DOC.textFrames.length
    };

    if (AI_RESULT.action === 'inspect') {
        AI_RESULT.text_frames = inspectTextFrames(AI_DOC, AI_RESULT.artboards);
    } else if (AI_RESULT.action === 'update_export') {
        var used = [], j;
        var edits = AI_JOB.edits || [];
        for (j = 0; j < edits.length; j++) {
            AI_RESULT.edits.push(applyEdit(AI_DOC, edits[j], used));
        }
        exportOutputs(AI_DOC, AI_RESULT.artboards);
    } else {
        throw new Error('accion desconocida: ' + AI_RESULT.action);
    }
    AI_RESULT.ok = true;
} catch (err) {
    AI_RESULT.ok = false;
    AI_RESULT.error = String(err) + (err.line ? ' (line ' + err.line + ')' : '');
}

// SOLO el documento que abrio este script. NUNCA otros, NUNCA quit.
try {
    if (AI_DOC) { AI_DOC.close(SaveOptions.DONOTSAVECHANGES); }
} catch (eClose) {
    AI_RESULT.notes.push('close error: ' + eClose);
}

try { writeResult(); } catch (eWrite) {}
