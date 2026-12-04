import pytest
import csv
import io
from datetime import date
from decimal import Decimal
from types import SimpleNamespace

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app import main
from app.database import Base, get_db
from app.models import Chit, Transaction, User
from app.ocr import normalize_date


def test_normalize_date_iso():
    assert str(normalize_date("2026-11-21")) == "2026-11-21"


def test_normalize_date_indian_format():
    assert str(normalize_date("21 Nov 2026")) == "2026-11-21"


def test_normalize_date_rejects_unknown():
    assert normalize_date("not a date") is None


def test_delete_chit_deletes_owned_chit_and_redirects(monkeypatch):
    user = SimpleNamespace(id="owner-id")
    chit = SimpleNamespace(id="chit-id")

    class FakeDatabase:
        deleted = None
        committed = False

        def delete(self, value):
            self.deleted = value

        def commit(self):
            self.committed = True

    database = FakeDatabase()
    ownership_check = {}

    monkeypatch.setattr(main, "require_user", lambda request, db: user)

    def get_owned_chit(db, chit_id, actual_user):
        ownership_check.update(chit_id=chit_id, user=actual_user)
        return chit

    monkeypatch.setattr(main, "get_owned_chit", get_owned_chit)

    response = main.delete_chit(None, "chit-id", database)

    assert ownership_check == {"chit_id": "chit-id", "user": user}
    assert database.deleted is chit
    assert database.committed
    assert response.status_code == 303
    assert response.headers["location"] == "/dashboard"


@pytest.fixture
def payment_app(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    database = Session(engine)
    user = User(email="test@example.test", display_name="Test", password_hash="unused", is_approved=1, is_active=1)
    other_user = User(email="other@example.test", display_name="Other", password_hash="unused")
    database.add_all([user, other_user])
    database.flush()
    chits = [Chit(owner_id=user.id, name=f"Chit {number}", chit_amount=Decimal("40000")) for number in range(1, 4)]
    foreign_chit = Chit(owner_id=other_user.id, name="Other user's chit", chit_amount=Decimal("40000"))
    database.add_all(chits + [foreign_chit])
    database.commit()

    def override_db():
        yield database

    monkeypatch.setattr(main, "require_user", lambda request, db: user)
    monkeypatch.setattr(main, "extract", lambda image: {
        "text": "Combined payment 67480.55",
        "confidence": 90,
        "transaction_date": date(2026, 4, 4),
        "amount_transferred": Decimal("67480.55"),
        "transaction_id": "SHARED123456",
    })
    main.app.dependency_overrides[get_db] = override_db
    client = TestClient(main.app, follow_redirects=False)
    try:
        yield SimpleNamespace(client=client, db=database, user=user, chits=chits, foreign_chit=foreign_chit)
    finally:
        client.close()
        main.app.dependency_overrides.pop(get_db, None)
        database.close()
        engine.dispose()


def upload_payment(payment_app, extra_ids):
    return payment_app.client.post(
        f"/chits/{payment_app.chits[0].id}/upload",
        data={"extra_chit_ids": extra_ids},
        files={"file": ("payment.png", b"mock image", "image/png")},
    )


def split_form(rows, amounts, total="67480.55"):
    return {
        "shared_payment_total": total,
        "split_transaction_ids": [str(row.id) for row in rows],
        "split_amounts": amounts,
        "transaction_date": "2026-04-05",
        "transaction_id": "CONFIRMED123456",
        "status": "verified",
        "notes": "Shared screenshot reviewed",
    }


def test_shared_upload_reviews_and_saves_all_portions_and_exports_details(payment_app):
    response = upload_payment(payment_app, [str(chit.id) for chit in payment_app.chits[1:]])
    assert response.status_code == 303
    rows = payment_app.db.query(Transaction).order_by(Transaction.chit_id).all()
    assert len(rows) == 3
    assert len({row.shared_payment_id for row in rows}) == 1
    assert rows[0].shared_payment_id is not None
    assert all(row.shared_payment_total == Decimal("67480.55") for row in rows)
    review = payment_app.client.get(response.headers["location"])
    assert review.status_code == 200
    assert review.text.count('name="split_amounts" step=') == 3
    assert 'value="67480.55"' in review.text
    assert "Remaining balance:" in review.text
    assert "updateBalance();" in review.text
    assert all(chit.name in review.text for chit in payment_app.chits)

    amounts = ["33140.25", "20000.10", "14340.20"]
    saved = payment_app.client.post(response.headers["location"], data=split_form(rows, amounts))
    assert saved.status_code == 303
    payment_app.db.expire_all()
    for row, amount in zip(rows, amounts):
        assert row.amount_transferred == Decimal(amount)
        assert row.transaction_date == date(2026, 4, 5)
        assert row.transaction_id == "CONFIRMED123456"
        assert row.status == "verified"
        exported = payment_app.client.get(f"/chits/{row.chit_id}/export.csv")
        records = list(csv.reader(io.StringIO(exported.text)))
        assert records[0][-2:] == ["Shared Payment", "Notes"]
        assert records[1][1] == amount
        assert records[1][6].startswith("67480.55 paid for ")
        assert all(chit.name in records[1][6] for chit in payment_app.chits)
        assert records[-1][1] == amount
        assert all(len(record) == 8 for record in records if record)

    # Reopening any participating chit edits the same linked payment.
    edited = payment_app.client.post(
        f"/transactions/{rows[-1].id}/edit",
        data=split_form(rows, ["33140.30", "20000.10", "14340.20"], total="67480.60"),
    )
    assert edited.status_code == 303
    assert all(row.shared_payment_total == Decimal("67480.60") for row in rows)


@pytest.mark.parametrize("amounts,total", [
    (["33140.25", "34340.29"], "67480.55"),
    (["33140.25", "34340.31"], "67480.55"),
    (["", "67480.55"], "67480.55"),
    (["-1", "67481.55"], "67480.55"),
    (["NaN", "34340.30"], "67480.55"),
    (["Infinity", "34340.30"], "67480.55"),
    (["33140.251", "34340.299"], "67480.55"),
    (["33140.25"], "67480.55"),
    (["33140.25", "34340.30"], ""),
    (["0", "0"], "0"),
    (["10000000000", "0"], "10000000000"),
])
def test_invalid_shared_split_is_rejected_without_partial_changes(payment_app, amounts, total):
    response = upload_payment(payment_app, [str(payment_app.chits[1].id)])
    rows = payment_app.db.query(Transaction).all()
    saved = payment_app.client.post(response.headers["location"], data=split_form(rows, amounts, total))
    assert saved.status_code == 400
    payment_app.db.expire_all()
    assert all(row.amount_transferred is None for row in rows)
    assert all(row.shared_payment_total == Decimal("67480.55") for row in rows)
    assert all(row.transaction_id == "SHARED123456" for row in rows)


def test_split_rejects_duplicate_or_unrelated_transaction_ids(payment_app):
    response = upload_payment(payment_app, [str(payment_app.chits[1].id)])
    rows = payment_app.db.query(Transaction).all()
    data = split_form(rows, ["33140.25", "34340.30"])
    for ids in ([str(rows[0].id)] * 2, [str(rows[0].id), str(payment_app.foreign_chit.id)]):
        data["split_transaction_ids"] = ids
        saved = payment_app.client.post(response.headers["location"], data=data)
        assert saved.status_code == 400
    assert all(row.amount_transferred is None for row in rows)


def test_duplicate_selected_chits_do_not_duplicate_payment(payment_app):
    selected_id = str(payment_app.chits[1].id)
    response = upload_payment(payment_app, [selected_id, selected_id, str(payment_app.chits[0].id)])
    assert response.status_code == 303
    assert payment_app.db.query(Transaction).count() == 2


def test_upload_rejects_other_users_chit_before_saving(payment_app):
    response = upload_payment(payment_app, [str(payment_app.foreign_chit.id)])
    assert response.status_code == 404
    assert payment_app.db.query(Transaction).count() == 0


def test_single_chit_upload_keeps_ocr_amount_and_normal_review(payment_app):
    response = upload_payment(payment_app, [str(payment_app.chits[0].id)])
    assert response.status_code == 303
    transaction = payment_app.db.query(Transaction).one()
    assert transaction.amount_transferred == Decimal("67480.55")
    assert transaction.shared_payment_id is None
    review = payment_app.client.get(response.headers["location"])
    assert 'name="amount_transferred"' in review.text
    assert 'name="split_amounts"' not in review.text
    saved = payment_app.client.post(response.headers["location"], data={"amount_transferred": "0", "status": "verified"})
    assert saved.status_code == 303
    assert transaction.amount_transferred == Decimal("0")
    assert 'name="amount_transferred" step="0.01" min="0" value="0.00"' in payment_app.client.get(response.headers["location"]).text


def test_shared_upload_without_ocr_total_prompts_for_manual_total(payment_app, monkeypatch):
    original_extract = main.extract
    monkeypatch.setattr(main, "extract", lambda image: {**original_extract(image), "amount_transferred": None})
    response = upload_payment(payment_app, [str(payment_app.chits[1].id)])
    review = payment_app.client.get(response.headers["location"])
    assert 'name="shared_payment_total"' in review.text
    assert "Enter the combined payment total" in review.text
    rows = payment_app.db.query(Transaction).all()
    saved = payment_app.client.post(response.headers["location"], data=split_form(rows, ["33140.25", "34340.30"]))
    assert saved.status_code == 303
    assert all(row.shared_payment_total == Decimal("67480.55") for row in rows)


def test_export_preserves_legacy_shared_notes(payment_app):
    payment_app.db.add(Transaction(
        owner_id=payment_app.user.id,
        chit_id=payment_app.chits[0].id,
        amount_transferred=Decimal("33140"),
        notes="67480 paid for both chit2 and chit3, reviewed",
    ))
    payment_app.db.commit()
    response = payment_app.client.get(f"/chits/{payment_app.chits[0].id}/export.csv")
    records = list(csv.DictReader(io.StringIO(response.text)))
    assert records[0]["Notes"] == "67480 paid for both chit2 and chit3, reviewed"
    assert records[0]["Shared Payment"] == ""


def test_export_recognizes_legacy_shared_receipts_without_changing_records(payment_app):
    rows = [
        Transaction(
            owner_id=payment_app.user.id,
            chit_id=chit.id,
            transaction_date=date(2026, 4, 4),
            transaction_id=f"LEGACY{index}123456",
            amount_transferred=amount,
            image_data=b"same legacy receipt",
            notes="Imported from existing CSV",
            status="verified",
        )
        for index, (chit, amount) in enumerate(zip(payment_app.chits[:2], [Decimal("33140"), Decimal("34340")]))
    ]
    payment_app.db.add_all(rows)
    payment_app.db.add(Transaction(
        owner_id=payment_app.foreign_chit.owner_id,
        chit_id=payment_app.foreign_chit.id,
        transaction_date=date(2026, 4, 4),
        transaction_id="LEGACY123456",
        image_data=b"same legacy receipt",
        amount_transferred=Decimal("999"),
    ))
    payment_app.db.commit()
    for row in rows:
        exported = payment_app.client.get(f"/chits/{row.chit_id}/export.csv")
        records = list(csv.DictReader(io.StringIO(exported.text)))
        assert records[0]["Shared Payment"] == "67480.00 paid for Chit 1 and Chit 2"
        assert records[0]["Notes"] == "Imported from existing CSV"
        assert Decimal(records[0]["Amount Transferred"]) == row.amount_transferred
    payment_app.db.expire_all()
    assert all(row.shared_payment_id is None and row.shared_payment_total is None for row in rows)
    assert all(row.status == "verified" for row in rows)


@pytest.mark.parametrize("duplicate_portion", [False, True])
def test_export_does_not_guess_legacy_total_when_portions_are_incomplete_or_duplicated(payment_app, duplicate_portion):
    second_amount = Decimal("34340") if duplicate_portion else None
    for chit, amount in zip(payment_app.chits[:2], [Decimal("33140"), second_amount]):
        payment_app.db.add(Transaction(
            owner_id=payment_app.user.id,
            chit_id=chit.id,
            image_data=b"shared receipt",
            amount_transferred=amount,
        ))
    if duplicate_portion:
        payment_app.db.add(Transaction(
            owner_id=payment_app.user.id,
            chit_id=payment_app.chits[0].id,
            image_data=b"shared receipt",
            amount_transferred=Decimal("33140"),
        ))
    payment_app.db.commit()
    exported = payment_app.client.get(f"/chits/{payment_app.chits[0].id}/export.csv")
    records = list(csv.DictReader(io.StringIO(exported.text)))
    assert records[0]["Shared Payment"] == "Shared payment for Chit 1 and Chit 2; total needs review"


def test_export_does_not_classify_unrelated_legacy_records_as_shared(payment_app):
    for chit, transaction_date, transaction_id, image in [
        (payment_app.chits[0], date(2026, 4, 4), "Previous", b"first receipt"),
        (payment_app.chits[1], date(2026, 4, 4), "Previous", b"second receipt"),
        (payment_app.chits[0], date(2026, 5, 4), "LEGACY123456", None),
        (payment_app.chits[1], date(2026, 6, 4), "LEGACY123456", None),
    ]:
        payment_app.db.add(Transaction(
            owner_id=payment_app.user.id,
            chit_id=chit.id,
            transaction_date=transaction_date,
            transaction_id=transaction_id,
            image_data=image,
            source_file_name="payment.png",
            amount_transferred=Decimal("33140"),
            notes="Previous chit payment adjusted",
        ))
    payment_app.db.commit()
    exported = payment_app.client.get(f"/chits/{payment_app.chits[0].id}/export.csv")
    records = list(csv.DictReader(io.StringIO(exported.text)))
    assert all(row["Shared Payment"] == "" for row in records[:2])


def test_ocr_failure_is_reported_without_saving_empty_transactions(payment_app, monkeypatch):
    def fail_extract(image):
        raise OSError("Tesseract not available")

    monkeypatch.setattr(main, "extract", fail_extract)
    response = upload_payment(payment_app, [str(payment_app.chits[1].id)])
    assert response.status_code == 400
    assert "OCR failed" in response.json()["detail"]
    assert payment_app.db.query(Transaction).count() == 0
