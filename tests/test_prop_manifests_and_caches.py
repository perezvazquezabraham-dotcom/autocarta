"""Deterministic seeded property checks for manifests, caches, paths and licenses."""
from __future__ import annotations

import base64
import copy
import datetime
import json
import ntpath
import os
import random
import re
import shutil
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace

from autocarta import branding, doctor, licensing, overflow_check, safety
from autocarta.db.repository import CatalogRepository
from autocarta.exporter import icc_profiles
from autocarta.inspector import fonts_check, tiff_psd_inspector as inspector
from autocarta.webview_bridge import AutoCartaBridge, _sanitize_filename, _slug


ORPHAN_SEED = 181102
INSPECT_SEED = 181103
FONTS_SEED = 181104
OVERFLOW_SEED = 181105
PHOTOSHOP_SEED = 181106
PATH_SEED = 181107
MASTER_SEED = 181108
LICENSE_SEED = 181109


def _require(condition, seed, case, detail):
    if not condition:
        raise AssertionError(f"seed={seed}; case={case!r}; {detail}")


def _no_counterexamples(violations, seed, generated, property_name):
    _require(
        not violations,
        seed,
        {"property": property_name, "generated": generated},
        f"counterexample_count={len(violations)}; counterexamples={violations[:5]!r}",
    )


def _new_bridge(workspace: Path, db_path: Path, compiled_root: Path) -> AutoCartaBridge:
    bridge = AutoCartaBridge.__new__(AutoCartaBridge)
    bridge.workspace_dir = str(workspace)
    bridge.db_path = str(db_path)
    bridge.compiled_root = str(compiled_root)
    bridge.exports_root = str(workspace / "exports")
    bridge._hot_connections = False
    bridge._manifest_cache = {}
    bridge._settings = lambda: {}
    bridge.consume_initial_archive = lambda: {"ok": True, "archive": None, "brand_code": None}
    bridge._build_recent_projects = lambda *_args, **_kwargs: {"projects": [], "total_brands": 0}
    bridge._resolve_render_engine = lambda *_args, **_kwargs: {
        "effective_engine": "auto", "photoshop_available": False,
    }
    bridge.get_license_status = lambda: {"required": False, "active": True, "status": "active"}
    return bridge


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")


def test_orphan_manifests_never_hijack_active_templates(tmp_path, monkeypatch):
    seed = ORPHAN_SEED
    rng = random.Random(seed)
    violations = []
    doctor._MANIFEST_FILES.clear()
    doctor._MANIFEST_INDEX.clear()
    monkeypatch.setattr(doctor, "run_doctor", lambda *_args, **_kwargs: {
        "ok": True, "errors": [], "warnings": [], "counts": {},
    })
    monkeypatch.setattr(branding, "load_branding", lambda _workspace: {})
    monkeypatch.setattr(icc_profiles, "list_available_profiles", lambda: [])
    schema_db = tmp_path / "schema.sqlite"
    schema_repo = CatalogRepository(str(schema_db))
    try:
        brand_id = schema_repo.ensure_brand("PROP", "Property Brand")
        variant_id = schema_repo.ensure_variant(brand_id, "General", "General")
        schema_repo.conn.commit()
    finally:
        schema_repo.close()

    try:
        for case_index in range(40):
            case = {"index": case_index, "workspace": str(tmp_path / f"ws_{case_index:02d}")}
            workspace = Path(case["workspace"])
            compiled_root = workspace / "compiled"
            db_path = workspace / "data" / "autocarta.sqlite"
            db_path.parent.mkdir(parents=True)
            shutil.copyfile(schema_db, db_path)
            conn = sqlite3.connect(db_path)
            templates = []
            orphans = []
            try:
                template_count = rng.randint(1, 4)
                for template_index in range(template_count):
                    name = f"Carta Real {case_index:02d}-{template_index}.tif"
                    folder = f"mmm_real_{case_index:02d}_{template_index}"
                    page_count = rng.randint(1, 8)
                    metadata = {}
                    if rng.random() < 0.5:
                        metadata["compiled_manifest"] = f"{folder}/manifest.json"
                    cur = conn.execute(
                        "INSERT INTO templates(brand_id,variant_id,menu_type,name,file_path,"
                        "file_name,metadata_json,created_at) VALUES(?,?,?,?,?,?,?,?)",
                        (brand_id, variant_id, "comidas", name, f"masters/{name}", name,
                         json.dumps(metadata), "2026-11-29T00:00:00+00:00"),
                    )
                    tid = int(cur.lastrowid)
                    real_path = compiled_root / folder / "manifest.json"
                    stale_vid = 8000 + case_index * 10 + template_index
                    _write_json(real_path, {
                        "manifest_version": 2,
                        "template": {
                            "id": tid, "variant_id": stale_vid, "name": name,
                            "source_name": name, "file_path": f"masters/{name}",
                        },
                        "pages": [
                            {"slug": f"pag{page + 1}", "name": f"Pag {page + 1}",
                             "background": f"pag{page + 1}.tif", "price_layers": []}
                            for page in range(page_count)
                        ],
                    })
                    templates.append({
                        "id": tid, "name": name, "path": real_path,
                        "pages": page_count, "variant_id": variant_id,
                    })

                orphan_count = rng.randint(1, 8)
                for orphan_index in range(orphan_count):
                    target = rng.choice(templates)
                    if orphan_count == 1:
                        prefix = rng.choice(("aaa", "zzz"))
                    else:
                        prefix = "aaa" if orphan_index % 2 == 0 else "zzz"
                    folder = f"{prefix}_orphan_{case_index:02d}_{orphan_index}"
                    orphan_path = compiled_root / folder / "manifest.json"
                    orphan_name = f"Huérfano {case_index:02d}-{orphan_index}.psd"
                    orphan_vid = 9000 + case_index * 10 + orphan_index
                    _write_json(orphan_path, {
                        "manifest_version": 2,
                        "template": {
                            "id": target["id"], "variant_id": orphan_vid,
                            "name": orphan_name, "source_name": orphan_name,
                            "file_path": orphan_name,
                        },
                        "pages": [
                            {"slug": f"orphan{page + 1}", "name": f"Orphan {page + 1}",
                             "background": "orphan.tif", "price_layers": []}
                            for page in range(target["pages"] + orphan_index + 1)
                        ],
                    })
                    orphans.append({"path": orphan_path, "variant_id": orphan_vid})
                conn.commit()
            finally:
                conn.close()

            bridge = _new_bridge(workspace, db_path, compiled_root)
            try:
                boot = bridge.get_bootstrap()
            except Exception as exc:
                boot = {"ok": False, "error": repr(exc)}
            if not boot.get("ok"):
                violations.append({"case": case, "stage": "bootstrap", "result": boot})
                continue
            boot_by_id = {int(item["id"]): item for item in boot.get("templates", [])}
            for template in templates:
                tid = template["id"]
                item = boot_by_id.get(tid)
                expected_path = os.path.normcase(os.path.realpath(str(template["path"])))
                if item is None:
                    violations.append({"case": case, "tid": tid, "stage": "bootstrap_missing"})
                    continue
                actual_path = os.path.normcase(os.path.realpath(str(item.get("compiled_manifest") or "")))
                if actual_path != expected_path or item.get("compiled_pages") != template["pages"]:
                    violations.append({
                        "case": case, "tid": tid, "stage": "bootstrap_wrong_manifest",
                        "expected_path": str(template["path"]), "actual_path": item.get("compiled_manifest"),
                        "expected_pages": template["pages"], "actual_pages": item.get("compiled_pages"),
                    })
                try:
                    found_path, found_data = bridge._find_manifest(tid)
                except Exception as exc:
                    violations.append({"case": case, "tid": tid, "stage": "find_exception", "error": repr(exc)})
                    continue
                actual_found = os.path.normcase(os.path.realpath(str(found_path or "")))
                if actual_found != expected_path or len((found_data or {}).get("pages") or []) != template["pages"]:
                    violations.append({
                        "case": case, "tid": tid, "stage": "find_wrong_manifest",
                        "expected_path": str(template["path"]), "actual_path": found_path,
                        "expected_pages": template["pages"],
                        "actual_pages": len((found_data or {}).get("pages") or []),
                    })
                healed = json.loads(template["path"].read_text(encoding="utf-8"))
                if healed.get("template", {}).get("variant_id") != template["variant_id"]:
                    violations.append({
                        "case": case, "tid": tid, "stage": "variant_not_healed",
                        "expected": template["variant_id"],
                        "actual": healed.get("template", {}).get("variant_id"),
                    })
            tmp_files = [str(path) for path in compiled_root.rglob("*.tmp")]
            if tmp_files:
                violations.append({"case": case, "stage": "tmp_files", "paths": tmp_files})
            for orphan in orphans:
                data = json.loads(orphan["path"].read_text(encoding="utf-8"))
                if data.get("template", {}).get("variant_id") != orphan["variant_id"]:
                    violations.append({
                        "case": case, "stage": "orphan_was_rebound",
                        "path": str(orphan["path"]),
                        "expected_variant_id": orphan["variant_id"],
                        "actual_variant_id": data.get("template", {}).get("variant_id"),
                    })
    finally:
        doctor._MANIFEST_FILES.clear()
        doctor._MANIFEST_INDEX.clear()
    _no_counterexamples(violations, seed, 40, "orphan manifest anti-hijack")


def test_inspect_cache_isolation_disk_reload_and_file_invalidation(tmp_path, monkeypatch):
    seed = INSPECT_SEED
    rng = random.Random(seed)
    violations = []
    calls = {False: 0, True: 0}
    inspector._INSPECT_CACHE.clear()
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    monkeypatch.setattr(inspector, "peak_memory_mb", lambda: 1.0)
    monkeypatch.setattr(inspector, "time", SimpleNamespace(perf_counter=lambda: 0.0))

    def fake_uncached(path, include_linked=True):
        calls[bool(include_linked)] += 1
        return {
            "errors": [{"code": f"error-{include_linked}"}],
            "warnings": ["warning"],
            "layers": [{
                "name": "Precio", "visible": True,
                "bbox": [10, 20, 120, 80],
                "metadata": {"tags": ["original", {"nested": [1, 2]}]},
            }],
            "linked_files": [{"id": 7, "filename": "linked.psd"}] if include_linked else [],
            "fonts_used": {"Arial": 1},
            "format": "TIFF", "width": 100, "height": 200,
            "payload_hex": Path(path).read_bytes().hex(),
        }

    monkeypatch.setattr(inspector, "_inspect_file_uncached", fake_uncached)
    mutation_kinds = ["pop", "append", "nested", "bbox", "fonts", "clear_layers"]
    mutation_kinds = (mutation_kinds * 4)[:20]
    rng.shuffle(mutation_kinds)

    try:
        for case_index, mutation_kind in enumerate(mutation_kinds):
            case = {"index": case_index, "mutation": mutation_kind}
            path = tmp_path / f"inspect_{case_index:02d}.tif"
            payload = rng.randbytes(rng.randint(8, 40))
            path.write_bytes(payload)
            first = {flag: inspector.inspect_file(str(path), include_linked=flag) for flag in (False, True)}
            inspector._INSPECT_CACHE.clear()
            loaded = {flag: inspector.inspect_file(str(path), include_linked=flag) for flag in (False, True)}
            baseline = {flag: copy.deepcopy(loaded[flag]) for flag in (False, True)}
            if loaded[True]["linked_files"] == loaded[False]["linked_files"]:
                violations.append({"case": case, "stage": "include_linked_not_separated"})
            target = bool(rng.getrandbits(1))
            victim = loaded[target]
            if mutation_kind == "pop":
                victim.pop(rng.choice(list(victim)))
            elif mutation_kind == "append":
                victim["warnings"].append("POISON")
            elif mutation_kind == "nested":
                victim["layers"][0]["metadata"]["tags"][1]["nested"].append(999)
            elif mutation_kind == "bbox":
                victim["layers"][0]["bbox"][0] = -999
            elif mutation_kind == "fonts":
                victim["fonts_used"]["Arial"] = 999
            else:
                victim["layers"].clear()

            for flag in (target, not target):
                actual = inspector.inspect_file(str(path), include_linked=flag)
                if actual != baseline[flag]:
                    violations.append({
                        "case": case, "stage": "ram_cache_poisoned", "include_linked": flag,
                        "expected": baseline[flag], "actual": actual,
                    })
            inspector._INSPECT_CACHE.clear()
            for flag in (False, True):
                actual = inspector.inspect_file(str(path), include_linked=flag)
                if actual != baseline[flag]:
                    violations.append({
                        "case": case, "stage": "disk_cache_poisoned", "include_linked": flag,
                        "expected": baseline[flag], "actual": actual,
                    })
            if calls != {False: 1, True: 1}:
                violations.append({"case": case, "stage": "unexpected_reparse_before_file_change", "calls": dict(calls)})

            old_stat = path.stat()
            mode = case_index % 3
            if mode == 0:
                new_payload = bytes([payload[0] ^ 0xFF]) + payload[1:]
                new_mtime = old_stat.st_mtime_ns + 2_000_000
            elif mode == 1:
                new_payload = payload + b"x"
                new_mtime = old_stat.st_mtime_ns
            else:
                new_payload = payload + b"longer"
                new_mtime = old_stat.st_mtime_ns + 3_000_000
            path.write_bytes(new_payload)
            os.utime(path, ns=(old_stat.st_atime_ns, new_mtime))
            for flag in (False, True):
                actual = inspector.inspect_file(str(path), include_linked=flag)
                if actual.get("payload_hex") != new_payload.hex() or calls[flag] != 2:
                    violations.append({
                        "case": {**case, "disk_mutation_mode": mode}, "stage": "file_change_not_invalidated",
                        "include_linked": flag, "expected_payload": new_payload.hex(),
                        "actual_payload": actual.get("payload_hex"), "calls": dict(calls),
                    })
            calls = {False: 0, True: 0}
    finally:
        inspector._INSPECT_CACHE.clear()
    _no_counterexamples(violations, seed, 20, "inspect_file cache isolation and invalidation")


def test_fonts_cache_isolation_and_add_remove_invalidation(tmp_path, monkeypatch):
    seed = FONTS_SEED
    rng = random.Random(seed)
    violations = []
    parse_calls = []
    fonts_check._FONTS_CACHE.clear()
    cache_path = tmp_path / "fonts_index.json"

    def fake_parse(path):
        parse_calls.append(str(path))
        stem = Path(path).stem
        return [{
            "postscript": f"{stem}-PS", "family": f"{stem} Family",
            "typo_family": None, "full": f"{stem} Full", "subfamily": "Regular",
            "typo_subfamily": None,
        }]

    def fake_registry():
        return {}

    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    monkeypatch.setattr(fonts_check, "_DEFAULT_PARSE_FONT_FILE", fake_parse)
    monkeypatch.setattr(fonts_check, "parse_font_file", fake_parse)
    monkeypatch.setattr(fonts_check, "_DEFAULT_REGISTRY_FONTS", fake_registry)
    monkeypatch.setattr(fonts_check, "_registry_fonts", fake_registry)
    monkeypatch.setattr(fonts_check, "_registry_cache_signature", lambda: ("property-test",))
    monkeypatch.setattr(fonts_check, "_fonts_cache_path", lambda: str(cache_path))
    mutation_kinds = ["font_pop", "font_field", "postscript", "families", "directories", "registry"]
    mutation_kinds = (mutation_kinds * 4)[:20]
    rng.shuffle(mutation_kinds)

    try:
        for case_index, mutation_kind in enumerate(mutation_kinds):
            case = {"index": case_index, "mutation": mutation_kind}
            system_root = tmp_path / f"system_{case_index:02d}"
            font_dir = system_root / "Fonts"
            font_dir.mkdir(parents=True)
            original = font_dir / f"Original_{case_index:02d}.ttf"
            added = font_dir / f"Added_{case_index:02d}.ttf"
            original.write_bytes(rng.randbytes(16))
            monkeypatch.setenv("SystemRoot", str(system_root))
            parse_calls.clear()
            fonts_check._FONTS_CACHE.clear()
            fonts_check.scan_installed_fonts()
            fonts_check._FONTS_CACHE.clear()
            loaded = fonts_check.scan_installed_fonts()
            baseline = copy.deepcopy(loaded)
            if mutation_kind == "font_pop":
                loaded["fonts"].pop()
            elif mutation_kind == "font_field":
                loaded["fonts"][0]["family"] = "POISON"
            elif mutation_kind == "postscript":
                loaded["postscript_names"].clear()
            elif mutation_kind == "families":
                loaded["families"].add("POISON")
            elif mutation_kind == "directories":
                loaded["directories"].clear()
            else:
                loaded["registry"]["POISON"] = "poison.ttf"
            actual = fonts_check.scan_installed_fonts()
            if actual != baseline:
                violations.append({
                    "case": case, "stage": "cache_poisoned",
                    "expected": baseline, "actual": actual,
                })

            added.write_bytes(rng.randbytes(16))
            after_add = fonts_check.scan_installed_fonts()
            added_names = {os.path.basename(font["file"]) for font in after_add["fonts"]}
            if added_names != {original.name, added.name}:
                violations.append({
                    "case": case, "stage": "add_not_invalidated",
                    "expected": [original.name, added.name], "actual": sorted(added_names),
                    "parse_calls": list(parse_calls),
                })
            original.unlink()
            after_remove = fonts_check.scan_installed_fonts()
            removed_names = {os.path.basename(font["file"]) for font in after_remove["fonts"]}
            if removed_names != {added.name}:
                violations.append({
                    "case": case, "stage": "remove_not_invalidated",
                    "expected": [added.name], "actual": sorted(removed_names),
                    "parse_calls": list(parse_calls),
                })
    finally:
        fonts_check._FONTS_CACHE.clear()
    _no_counterexamples(violations, seed, 20, "fonts cache isolation and add/remove invalidation")


def test_overflow_manifest_index_invalidates_on_edit(tmp_path, monkeypatch):
    seed = OVERFLOW_SEED
    rng = random.Random(seed)
    violations = []
    overflow_check._COMPILED_MANIFEST_CACHE.clear()
    overflow_check._COMPILED_INDEX_CACHE.clear()
    monkeypatch.setattr(overflow_check, "_COMPILED_MANIFEST_CACHE", {})
    monkeypatch.setattr(overflow_check, "_COMPILED_INDEX_CACHE", {})

    for case_index in range(40):
        case = {"index": case_index}
        tid = case_index + 1
        width = 100 + case_index % 50
        font_size = 10 + case_index % 10
        manifest = {
            "template": {"id": tid, "name": f"Carta {case_index}.tif"},
            "pages": [{"price_layers": [{
                "layer_index": 7, "layer_path": "Pag 1 / Precio",
                "bbox": {"left": 0, "top": 0, "right": width, "bottom": 100},
                "style_runs": [{"start": 0, "end": 4, "font_name": "Arial", "font_size": font_size}],
            }]}],
        }
        if case_index % 2:
            root = tmp_path / f"overflow_{case_index:02d}"
            manifest_path = root / "manifest.json"
        else:
            root = tmp_path / f"overflow_{case_index:02d}.json"
            manifest_path = root
        _write_json(manifest_path, manifest)
        try:
            before_index = overflow_check._load_compiled_layers_index(str(root))
            before_layer = before_index["by_tpl_layer"][(tid, 7)]
            before_style = overflow_check._extract_layer_style(before_layer)
        except Exception as exc:
            violations.append({"case": case, "stage": "initial_load", "error": repr(exc)})
            continue
        if before_style[2:] != (True, float(width)):
            violations.append({"case": case, "stage": "bad_initial_index", "style": before_style})

        old_stat = manifest_path.stat()
        if case_index % 2:
            new_width = width * 10
            new_size = font_size + 1
            new_mtime = old_stat.st_mtime_ns
        else:
            new_width = width + 1
            new_size = font_size + 1
            new_mtime = old_stat.st_mtime_ns + 2_000_000
        manifest["pages"][0]["price_layers"][0]["bbox"]["right"] = new_width
        manifest["pages"][0]["price_layers"][0]["style_runs"][0]["font_size"] = new_size
        _write_json(manifest_path, manifest)
        os.utime(manifest_path, ns=(old_stat.st_atime_ns, new_mtime))
        try:
            after_index = overflow_check._load_compiled_layers_index(str(root))
            after_layer = after_index["by_tpl_layer"][(tid, 7)]
            after_style = overflow_check._extract_layer_style(after_layer)
        except Exception as exc:
            violations.append({"case": case, "stage": "reload", "error": repr(exc)})
            continue
        if after_style[2:] != (True, float(new_width)) or after_style[1] != float(new_size):
            violations.append({
                "case": case, "stage": "stale_index_after_edit",
                "expected": {"bbox_width": new_width, "font_size": new_size},
                "actual": {"bbox_width": after_style[3], "font_size": after_style[1]},
                "old_mtime_ns": old_stat.st_mtime_ns, "new_mtime_ns": new_mtime,
                "old_size": old_stat.st_size, "new_size": manifest_path.stat().st_size,
            })
    _no_counterexamples(violations, seed, 40, "overflow manifest index invalidation")


def test_photoshop_result_cache_rechecks_removed_executable(tmp_path, monkeypatch):
    seed = PHOTOSHOP_SEED
    rng = random.Random(seed)
    violations = []
    empty_pf = tmp_path / "empty_program_files"
    empty_pf.mkdir()
    monkeypatch.delenv("AUTOCARTA_PHOTOSHOP_EXE", raising=False)
    monkeypatch.setenv("ProgramFiles", str(empty_pf))
    monkeypatch.setenv("ProgramFiles(x86)", str(empty_pf))
    monkeypatch.setattr(safety, "_configured_photoshop_exe", lambda _workspace: "")
    monkeypatch.setattr(safety, "_portable_search_roots", lambda workspace: [str(workspace)])
    monkeypatch.setattr(safety, "_portable_disk_cache_paths", lambda: [])
    monkeypatch.setitem(sys.modules, "autocarta.engines.photoshop_bridge", SimpleNamespace(
        PS_EXE="", _discover_photoshop_exe=lambda _workspace: "",
    ))

    for case_index in range(40):
        case = {"index": case_index}
        workspace = tmp_path / f"photoshop_{case_index:02d}"
        exe = workspace / f"Adobe Photoshop {2020 + case_index % 6}" / "Photoshop.exe"
        exe.parent.mkdir(parents=True)
        exe.write_bytes(b"MZ")
        safety.clear_photoshop_detection_cache()
        first = safety.detect_photoshop_installations(str(workspace))
        key = os.path.normcase(os.path.realpath(str(exe)))
        first_hit = next((item for item in first
                          if os.path.normcase(os.path.realpath(item["exe_path"])) == key), None)
        if not first_hit or not first_hit.get("exists"):
            violations.append({"case": case, "stage": "initial_detection", "result": first})
            continue
        exe.unlink()
        second = safety.detect_photoshop_installations(str(workspace))
        stale_hit = next((item for item in second
                          if os.path.normcase(os.path.realpath(item["exe_path"])) == key
                          and item.get("exists") is True), None)
        if stale_hit:
            violations.append({
                "case": case, "stage": "removed_executable_still_exists",
                "exe_path": str(exe), "cached_result": stale_hit,
            })
    safety.clear_photoshop_detection_cache()
    _no_counterexamples(violations, seed, 40, "Photoshop cache invalidation after executable removal")


def _adversarial_names(seed):
    rng = random.Random(seed)
    names = [
        "", " ", "../evil", r"..\sys", "a/b/c", r"a\b\c", "/absolute", r"\absolute",
        r"C:\temp\evil", "C:evil", r"\\server\share\evil", "CON", "NUL", "PRN", "AUX",
        "CON.txt", "nul.psd", "COM1", "COM9.tif", "LPT1", "LPT9.psd", ".", "..", "...",
        "foo.", "foo ", "trailing. ", "<>:\"/\\|?*", "bad\x00name", "line\nname",
        "Café Déjà Vu", "Niño_日本語_مرحبا", "emoji_😀_menu", "a" * 512, "é" * 300,
        "AC2-" + "A" * 600,
    ]
    pieces = [
        "../", "..\\", "a/b/", "C:\\", "C:/", "/tmp/", "CON", "NUL", "PRN",
        "café", "日本語", "😀", "a_b", "x-y", " ", ".", "\\", ":", "\x00",
    ]
    while len(names) < 100:
        count = rng.randint(1, 5)
        value = "".join(rng.choice(pieces) for _ in range(count))
        if rng.random() < 0.2:
            value += rng.choice((".txt", ".psd", ".tif", "", "."))
        if rng.random() < 0.15:
            value = value * rng.randint(2, 20)
        names.append(value)
    return names


def _safe_name_issues(value):
    issues = []
    if not isinstance(value, str) or not value:
        return ["empty_or_non_string"]
    if value in (".", ".."):
        issues.append("dot_path")
    if ntpath.isabs(value) or os.path.isabs(value):
        issues.append("absolute")
    drive, _tail = ntpath.splitdrive(value)
    if drive:
        issues.append(f"drive:{drive}")
    parts = re.split(r"[\\/]", value)
    if any(part in (".", "..") for part in parts):
        issues.append("traversal_component")
    if any(ch in value for ch in '<>:"/\\|?*') or any(ord(ch) < 32 for ch in value):
        issues.append("invalid_character")
    if value[-1] in " .":
        issues.append("trailing_dot_or_space")
    base = value.split(".", 1)[0].rstrip(" .").upper()
    reserved = {"CON", "PRN", "AUX", "NUL", "CLOCK$"}
    if base in reserved or re.fullmatch(r"(?:COM|LPT)[1-9]", base):
        issues.append("windows_reserved")
    if len(value) > 255:
        issues.append(f"too_long:{len(value)}")
    return issues


def test_slug_is_safe_for_adversarial_names():
    seed = PATH_SEED
    names = _adversarial_names(seed)
    violations = []
    for case_index, name in enumerate(names):
        output = _slug(name)
        issues = _safe_name_issues(output)
        if issues:
            violations.append({"index": case_index, "input": name, "output": output, "issues": issues})
    _no_counterexamples(violations, seed, len(names), "slug path safety")


def test_sanitize_filename_is_safe_for_adversarial_names():
    seed = PATH_SEED
    names = _adversarial_names(seed)
    violations = []
    for case_index, name in enumerate(names):
        output = _sanitize_filename(name)
        issues = _safe_name_issues(output)
        if issues:
            violations.append({"index": case_index, "input": name, "output": output, "issues": issues})
    _no_counterexamples(violations, seed, len(names), "safe filename path safety")


def test_master_overwrite_guard_blocks_all_normalized_aliases(tmp_path, monkeypatch):
    seed = MASTER_SEED
    rng = random.Random(seed)
    master_dir = tmp_path / "masters"
    master_dir.mkdir()
    (master_dir / "sub").mkdir()
    master = master_dir / "Carta Maestro.tif"
    original_bytes = rng.randbytes(128)
    master.write_bytes(original_bytes)
    hardlink = tmp_path / "hardlink_maestro.tif"
    os.link(master, hardlink)
    symlink = tmp_path / "symlink_maestro.tif"
    try:
        os.symlink(master, symlink)
    except OSError:
        symlink = None
    monkeypatch.chdir(tmp_path)

    kinds = ["absolute", "relative", "dot", "dotdot", "repeat", "hardlink"]
    if os.name == "nt":
        kinds.extend(["case_leaf", "case_all", "trailing_leaf", "trailing_dir", "mixed"])
    if symlink is not None:
        kinds.append("symlink")
    kinds = (kinds * 20)[:100]
    rng.shuffle(kinds)
    violations = []
    for case_index, kind in enumerate(kinds):
        if kind == "absolute":
            target = str(master)
        elif kind == "relative":
            target = os.path.join("masters", master.name)
        elif kind == "dot":
            target = os.path.join("masters", ".", master.name)
        elif kind == "dotdot":
            target = os.path.join("masters", "sub", "..", master.name)
        elif kind == "repeat":
            target = str(master_dir) + os.sep * 2 + master.name
        elif kind == "hardlink":
            target = str(hardlink)
        elif kind == "symlink":
            target = str(symlink)
        elif kind == "case_leaf":
            target = str(master_dir / master.name.swapcase())
        elif kind == "case_all":
            target = str(master).swapcase()
        elif kind == "trailing_leaf":
            target = str(master_dir / (master.name + rng.choice((".", " ", ". "))))
        elif kind == "trailing_dir":
            target = str(master_dir) + rng.choice((".", " ")) + os.sep + master.name
        else:
            target = str(master).replace("\\", "/")
        case = {"index": case_index, "kind": kind, "target": target}
        for guard in ("assert_not_master_file", "assert_safe_write_path"):
            try:
                if guard == "assert_not_master_file":
                    safety.assert_not_master_file(target, [str(master)])
                else:
                    safety.assert_safe_write_path(target, [str(tmp_path)], [str(master)])
            except safety.SafetyViolationError:
                pass
            except Exception as exc:
                violations.append({"case": case, "stage": guard, "error": repr(exc)})
            else:
                violations.append({"case": case, "stage": guard, "result": "not_blocked"})
    if master.read_bytes() != original_bytes:
        violations.append({"stage": "master_bytes_changed", "path": str(master)})
    _no_counterexamples(violations, seed, 100, "master overwrite guard")


def test_tampered_licenses_never_activate_or_crash():
    seed = LICENSE_SEED
    rng = random.Random(seed)
    today = datetime.date(2026, 11, 29)
    valid_v2 = (
        "AC2-PERM-99991231-ABCD-"
        "OPDEJWZ7WN24O4T6SQL7IWB5P6DOIH5QVSR7BGGVQQUY7UZRNN52EKHUUBNBVKLZ2LLIOCLERN3OXT7Q762VDFDUSEMYWZJVLPPWIAQ"
    )
    kinds = (["base64"] * 20 + ["flipped"] * 20 + ["truncated"] * 20
             + ["legacy"] * 20 + ["garbage"] * 10 + ["v2_random"] * 5 + ["v2_tampered"] * 5)
    rng.shuffle(kinds)
    violations = []
    for case_index, kind in enumerate(kinds):
        if kind == "base64":
            key = base64.b64encode(rng.randbytes(rng.randint(0, 96))).decode("ascii")
        elif kind == "flipped":
            raw = bytearray(rng.randbytes(rng.randint(1, 96)))
            raw[rng.randrange(len(raw))] ^= 1 << rng.randrange(8)
            key = base64.b64encode(raw).decode("ascii")
        elif kind == "truncated":
            signature = base64.b32encode(rng.randbytes(64)).decode("ascii").rstrip("=")
            full = f"AC2-{rng.choice(('EVAL', 'FULL', 'PERM'))}-99991231-ABCD-{signature}"
            key = full[:rng.randrange(len(full))]
        elif kind == "legacy":
            tier = rng.choice(("EVAL", "FULL", "PERM"))
            key = licensing.generate_key(
                tier, days=rng.randint(0, 30), key_id=f"{rng.randrange(65536):04X}", today=today,
            )
        elif kind == "garbage":
            key = rng.choice(("", " ", "\x00", "not-a-license", "AC2-", "AC-", "—", "AC2-" + "A" * 500))
        elif kind == "v2_random":
            tier = rng.choice(("EVAL", "FULL", "PERM"))
            expiry = "99991231" if tier == "PERM" else rng.choice(("20261129", "20261231", "20280101"))
            signature = base64.b32encode(
                rng.randbytes(32) + rng.randrange(1, 1000).to_bytes(32, "little")
            ).decode("ascii").rstrip("=")
            key = f"AC2-{tier}-{expiry}-{rng.randrange(65536):04X}-{signature}"
        else:
            prefix, signature = valid_v2.rsplit("-", 1)
            position = rng.randrange(len(signature))
            alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567"
            replacement = rng.choice([char for char in alphabet if char != signature[position]])
            key = prefix + "-" + signature[:position] + replacement + signature[position + 1:]
        try:
            result = licensing.parse_and_verify_key(key, today=today)
        except Exception as exc:
            violations.append({"index": case_index, "kind": kind, "input": key, "error": repr(exc)})
            continue
        if (not isinstance(result, dict) or result.get("active") is True
                or result.get("ok") is True or result.get("status") == "active"):
            violations.append({"index": case_index, "kind": kind, "input": key, "result": result})
    _no_counterexamples(violations, seed, 100, "tampered license rejection")
