from decimal import Decimal

import pytest
from openpyxl import load_workbook

from autocarta import onboarding
from autocarta.db.repository import CatalogRepository, RollbackConflictError


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("=CMD|calc", "'=CMD|calc"),
        ("+1+1", "'+1+1"),
        ("-2+3", "'-2+3"),
        ("@SUM(A1)", "'@SUM(A1)"),
        ("\t=1", "'\t=1"),
        ("\r=1", "'\r=1"),
        ("  =2", "'  =2"),
        (" \t+1", "' \t+1"),
        ("Texto normal", "Texto normal"),
        ("", ""),
        ("   ", "   "),
        (100, 100),
        (12.5, 12.5),
        (Decimal("100.00"), Decimal("100.00")),
    ],
)
def test_escape_excel_cell_text(value, expected):
    assert onboarding.escape_excel_cell_text(value) == expected


@pytest.fixture
def price_repo(tmp_path):
    repo = CatalogRepository(str(tmp_path / "catalog.sqlite"))
    try:
        brand_id = repo.ensure_brand("TEST")
        variant_id = repo.ensure_variant(brand_id, "General")
        product, _ = repo.get_or_create_product(
            brand_id, "comidas", "", "plato", "Plato"
        )
        price_id = repo.insert_price(
            product["id"], variant_id, current_price="100", final_price="100"
        )
        repo.conn.commit()
        yield repo, price_id
    finally:
        repo.close()


def _final_price(repo, price_id):
    row = repo.conn.execute(
        "SELECT final_price FROM product_prices WHERE id=?", (price_id,)
    ).fetchone()
    return None if row is None else Decimal(row["final_price"])


def test_export_catalog_escapes_text_and_keeps_prices_numeric(tmp_path):
    db = tmp_path / "catalog.sqlite"
    repo = CatalogRepository(str(db))
    dangerous_names = [
        "=SUM(A1:A5)",
        '+HYPERLINK("http://evil")',
        "-Descuento",
        "@Promo",
    ]
    expected_prices = {}
    try:
        brand_id = repo.ensure_brand("TEST")
        variant_id = repo.ensure_variant(brand_id, "+Tarifa")
        for index, name in enumerate(dangerous_names):
            product, _ = repo.get_or_create_product(
                brand_id,
                "comidas",
                "=Sección",
                f"dish-{index}",
                name,
                portion="@Porción",
            )
            current = 10 + index
            final = 20 + index
            repo.insert_price(
                product["id"],
                variant_id,
                current_price=current,
                final_price=final,
            )
            expected_prices["'" + name] = (current, final)
        repo.conn.commit()
    finally:
        repo.close()

    out = tmp_path / "maestro.xlsx"
    result = onboarding.export_excel_from_catalog(str(db), "TEST", str(out))
    assert result["ok"] is True, result

    wb = load_workbook(out)
    try:
        ws = wb["comidas"]
        assert ws["D1"].value == "'+Tarifa"
        assert ws["A2"].value == "'=Sección"
        for row in range(3, 7):
            name_cell = ws.cell(row=row, column=1)
            portion_cell = ws.cell(row=row, column=2)
            current_cell = ws.cell(row=row, column=3)
            final_cell = ws.cell(row=row, column=4)
            assert name_cell.data_type == "s"
            assert portion_cell.data_type == "s"
            assert portion_cell.value == "'@Porción"
            assert name_cell.value in expected_prices
            current, final = expected_prices[name_cell.value]
            assert isinstance(current_cell.value, (int, float))
            assert isinstance(final_cell.value, (int, float))
            assert current_cell.value == current
            assert final_cell.value == final
    finally:
        wb.close()


def test_export_changes_summary_escapes_all_text_cells(tmp_path):
    db = tmp_path / "catalog.sqlite"
    repo = CatalogRepository(str(db))
    try:
        brand_id = repo.ensure_brand("TEST", "=Marca")
        variant_id = repo.ensure_variant(brand_id, "+Tarifa", "+Tarifa")
        product, _ = repo.get_or_create_product(
            brand_id, "-Menú", "@Sección", "plato", "=Platillo"
        )
        repo.insert_price(
            product["id"],
            variant_id,
            "-Etiqueta",
            current_price="100",
            final_price="120",
        )
        repo.conn.commit()
    finally:
        repo.close()

    out = tmp_path / "Resumen_Cambios.xlsx"
    result = onboarding.export_changes_summary_xlsx(
        str(db), "TEST", "+Tarifa", str(out)
    )
    assert result["ok"] is True, result

    wb = load_workbook(out)
    try:
        ws_res = wb["Resumen"]
        assert ws_res["B2"].value == "'=Marca"
        assert ws_res["B3"].value == "'+Tarifa"
        values = [cell.value for cell in wb["Cambios"][2]]
        assert values[:4] == ["'-Menú", "'@Sección", "'=Platillo", "'-Etiqueta"]
        assert values[4:8] == [100, 120, 20, 0.2]
        assert all(isinstance(value, (int, float)) for value in values[4:8])
    finally:
        wb.close()


def test_rollback_latest_batch_succeeds(price_repo):
    repo, price_id = price_repo
    older_batch = repo.set_manual_price(price_id, 120)["batch_id"]
    latest_batch = repo.set_manual_price(price_id, 150)["batch_id"]

    rollback_id = repo.rollback_batch(latest_batch)

    assert rollback_id > latest_batch
    assert _final_price(repo, price_id) == Decimal("120")
    assert repo.get_batch(latest_batch)["rolled_back_at"] is not None
    assert repo.get_batch(older_batch)["rolled_back_at"] is None


def test_rollback_older_batch_conflicts_and_preserves_newer_price(price_repo):
    repo, price_id = price_repo
    older_batch = repo.set_manual_price(price_id, 120)["batch_id"]
    repo.set_manual_price(price_id, 150)
    batches_before = repo.conn.execute("SELECT COUNT(*) FROM change_batches").fetchone()[0]

    with pytest.raises(RollbackConflictError) as caught:
        repo.rollback_batch(older_batch)

    error = caught.value
    assert isinstance(error, ValueError)
    assert "cambios posteriores" in str(error)
    assert error.conflicts[0]["product_price_id"] == price_id
    assert error.conflicts[0]["expected_after"]["final_price"] == "120"
    assert error.conflicts[0]["current"]["final_price"] == "150"
    assert _final_price(repo, price_id) == Decimal("150")
    assert repo.get_batch(older_batch)["rolled_back_at"] is None
    assert repo.conn.execute("SELECT COUNT(*) FROM change_batches").fetchone()[0] == batches_before
    assert repo.conn.in_transaction is False


def test_rollback_older_batch_force_restores_before_state(price_repo):
    repo, price_id = price_repo
    older_batch = repo.set_manual_price(price_id, 120)["batch_id"]
    repo.set_manual_price(price_id, 150)

    rollback_id = repo.rollback_batch(older_batch, force=True)

    assert rollback_id > older_batch
    assert _final_price(repo, price_id) == Decimal("100")
    assert repo.get_batch(older_batch)["rolled_back_at"] is not None


def test_rollback_uses_final_after_state_for_repeated_price_in_batch(price_repo):
    repo, price_id = price_repo
    before = dict(repo.conn.execute(
        "SELECT * FROM product_prices WHERE id=?", (price_id,)
    ).fetchone())
    batch_id = repo.create_batch("test", "dos cambios del mismo precio")
    repo.update_price(price_id, final_price=120)
    middle = dict(repo.conn.execute(
        "SELECT * FROM product_prices WHERE id=?", (price_id,)
    ).fetchone())
    repo.record_history(batch_id, price_id, before, middle, "increased")
    repo.update_price(price_id, final_price=140)
    after = dict(repo.conn.execute(
        "SELECT * FROM product_prices WHERE id=?", (price_id,)
    ).fetchone())
    repo.record_history(batch_id, price_id, middle, after, "increased")
    repo.conn.commit()

    repo.rollback_batch(batch_id)

    assert _final_price(repo, price_id) == Decimal("100")


def test_rollback_compares_prices_as_decimals(price_repo):
    repo, price_id = price_repo
    batch_id = repo.set_manual_price(price_id, 120)["batch_id"]
    repo.conn.execute(
        "UPDATE product_prices SET current_price=?, final_price=? WHERE id=?",
        ("100.00", "120.00", price_id),
    )
    repo.conn.commit()

    repo.rollback_batch(batch_id)

    assert _final_price(repo, price_id) == Decimal("100")


def test_rollback_removed_price_conflicts_after_later_reactivation(price_repo):
    repo, price_id = price_repo
    before = dict(repo.conn.execute(
        "SELECT * FROM product_prices WHERE id=?", (price_id,)
    ).fetchone())
    removal_batch = repo.create_batch("test", "baja")
    repo.update_price(price_id, active=0)
    removed = dict(repo.conn.execute(
        "SELECT * FROM product_prices WHERE id=?", (price_id,)
    ).fetchone())
    repo.record_history(removal_batch, price_id, before, removed, "removed")
    repo.conn.commit()

    later_batch = repo.create_batch("test", "reactivación posterior")
    repo.update_price(price_id, active=1, final_price=150)
    reactivated = dict(repo.conn.execute(
        "SELECT * FROM product_prices WHERE id=?", (price_id,)
    ).fetchone())
    repo.record_history(later_batch, price_id, removed, reactivated, "increased")
    repo.conn.commit()

    with pytest.raises(RollbackConflictError):
        repo.rollback_batch(removal_batch)

    row = repo.conn.execute(
        "SELECT active_in_variant, final_price FROM product_prices WHERE id=?",
        (price_id,),
    ).fetchone()
    assert row["active_in_variant"] == 1
    assert Decimal(row["final_price"]) == Decimal("150")


def test_rollback_removed_price_allows_later_deletion(price_repo):
    repo, price_id = price_repo
    before = dict(repo.conn.execute(
        "SELECT * FROM product_prices WHERE id=?", (price_id,)
    ).fetchone())
    batch_id = repo.create_batch("test", "baja")
    repo.update_price(price_id, active=0)
    removed = dict(repo.conn.execute(
        "SELECT * FROM product_prices WHERE id=?", (price_id,)
    ).fetchone())
    repo.record_history(batch_id, price_id, before, removed, "removed")
    repo.conn.commit()
    repo.conn.execute("DELETE FROM product_prices WHERE id=?", (price_id,))
    repo.conn.commit()

    repo.rollback_batch(batch_id)

    row = repo.conn.execute(
        "SELECT active_in_variant, final_price FROM product_prices WHERE id=?",
        (price_id,),
    ).fetchone()
    assert row["active_in_variant"] == 1
    assert Decimal(row["final_price"]) == Decimal("100")


def test_rollback_conflicts_when_price_was_deleted_later(price_repo):
    repo, price_id = price_repo
    batch_id = repo.set_manual_price(price_id, 120)["batch_id"]
    repo.conn.execute("DELETE FROM product_prices WHERE id=?", (price_id,))
    repo.conn.commit()

    with pytest.raises(RollbackConflictError) as caught:
        repo.rollback_batch(batch_id)

    assert caught.value.conflicts[0]["current"] is None
    assert _final_price(repo, price_id) is None
