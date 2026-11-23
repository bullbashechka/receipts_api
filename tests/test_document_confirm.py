"""Подтверждение документа (PRD §6.12, задача 2.4): POST /documents/{id}/confirm и
создание сразу подтверждённым (confirm=true). Пользователь принимает только те замечания,
которые ему показали: их коды передаются в acknowledged_warnings."""

from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

GOOD_FIELDS = {"issued_at": "2026-03-15T12:00:00+05:00", "total": "100"}
GOOD_LINES = [{"name": "Товар", "quantity": "1", "price": "100", "amount": "100"}]


def confirm(client: TestClient, document: dict, acknowledged=(), version=None):
    return client.post(
        f"/documents/{document['id']}/confirm",
        json={
            "version": document["version"] if version is None else version,
            "acknowledged_warnings": list(acknowledged),
        },
    )


@pytest.fixture
def good_receipt(make_document) -> dict:
    return make_document("receipt", GOOD_FIELDS, GOOD_LINES)


@pytest.fixture
def mismatching_receipt(make_document) -> dict:
    """Итог 90, а строки дают 100: не пройдена LINES_TOTAL."""
    return make_document("receipt", {**GOOD_FIELDS, "total": "90"}, GOOD_LINES)


def test_confirm_marks_the_document_verified(client, good_receipt):
    response = confirm(client, good_receipt)

    assert response.status_code == 200
    document = response.json()
    assert document["status"] == "verified"
    assert document["status_name"] == "проверен"
    assert document["confirmed_at"] is not None
    assert document["version"] == good_receipt["version"] + 1

    audit = client.get(f"/documents/{good_receipt['id']}/audit").json()
    assert [entry["action"] for entry in audit] == ["created", "confirmed"]


def test_confirm_without_required_field_names_the_field(client, make_document):
    document = make_document("receipt", {"total": "100"}, GOOD_LINES)

    response = confirm(client, document)

    assert response.status_code == 422
    assert [error["loc"] for error in response.json()["detail"]] == [
        ["fields", "issued_at"]
    ]
    assert client.get(f"/documents/{document['id']}").json()["status"] == "needs_review"


def test_confirm_names_the_missing_line_field(client, make_document):
    document = make_document("receipt", GOOD_FIELDS, [{"price": "100"}])

    locations = [error["loc"] for error in confirm(client, document).json()["detail"]]

    assert ["lines", 0, "name"] in locations
    assert ["lines", 0, "amount"] in locations


def test_confirm_with_a_failed_check_needs_it_acknowledged(client, mismatching_receipt):
    response = confirm(client, mismatching_receipt)

    assert response.status_code == 409
    warnings = response.json()["detail"]["warnings"]
    assert [warning["code"] for warning in warnings] == ["LINES_TOTAL"]
    assert warnings[0]["message"]
    assert "fields.total" in warnings[0]["fields"]
    stored = client.get(f"/documents/{mismatching_receipt['id']}").json()
    assert stored["status"] == "needs_review"

    accepted = confirm(client, mismatching_receipt, acknowledged=["LINES_TOTAL"])

    assert accepted.status_code == 200
    audit = client.get(f"/documents/{mismatching_receipt['id']}/audit").json()
    confirmed = next(entry for entry in audit if entry["action"] == "confirmed")
    assert confirmed["details"]["acknowledged_warnings"] == [
        {"code": "LINES_TOTAL", "message": warnings[0]["message"]}
    ]


def test_a_warning_the_user_has_not_seen_blocks_confirmation(client, make_document):
    # LINES_TOTAL пользователь видел, а дата 2010 года (DATE_RANGE) появилась после.
    document = make_document(
        "receipt", {"issued_at": "2010-03-15T12:00:00+05:00", "total": "90"}, GOOD_LINES
    )

    response = confirm(client, document, acknowledged=["LINES_TOTAL"])

    assert response.status_code == 409
    codes = {warning["code"] for warning in response.json()["detail"]["warnings"]}
    assert codes == {"LINES_TOTAL", "DATE_RANGE"}

    both = confirm(client, document, acknowledged=["LINES_TOTAL", "DATE_RANGE"])
    assert both.status_code == 200


def test_doubtful_fields_do_not_block_confirmation(client, make_document):
    # Итог вычислен (уверенность 0,5, жёлтое поле), но проверок не провалено.
    document = make_document(
        "receipt", {"issued_at": GOOD_FIELDS["issued_at"]}, GOOD_LINES
    )
    assert document["warnings_count"] == 1

    assert confirm(client, document).status_code == 200


def test_after_unconfirm_the_warnings_must_be_accepted_again(
    client, mismatching_receipt
):
    confirmed = confirm(
        client, mismatching_receipt, acknowledged=["LINES_TOTAL"]
    ).json()

    unconfirmed = client.post(f"/documents/{confirmed['id']}/unconfirm").json()

    assert unconfirmed["status"] == "needs_review"
    assert unconfirmed["warnings_count"] == 1
    assert confirm(client, unconfirmed).status_code == 409
    assert confirm(client, unconfirmed, acknowledged=["LINES_TOTAL"]).status_code == 200


def test_stale_version_is_a_conflict(client, good_receipt):
    response = confirm(client, good_receipt, version=good_receipt["version"] + 5)

    assert response.status_code == 409
    assert (
        response.json()["detail"] == "Документ изменён в другом окне, обновите страницу"
    )


def test_confirming_twice_is_unavailable(client, good_receipt):
    confirmed = confirm(client, good_receipt).json()

    response = confirm(client, confirmed)

    assert response.status_code == 409
    assert response.json()["detail"] == "Действие недоступно в статусе проверен"


def test_confirm_other_users_document_is_not_found(
    client, good_receipt, create_user_and_return_auth
):
    client.headers.update(create_user_and_return_auth(email="other@mail.com"))

    assert confirm(client, good_receipt).status_code == 404


def test_confirm_and_edit_at_the_same_time_leave_exactly_one_winner(
    client, good_receipt
):
    document_id = good_receipt["id"]

    def edit():
        return client.patch(
            f"/documents/{document_id}",
            json={"version": 1, "fields": {"seller_name": "ТОО"}},
        ).status_code

    def confirm_it():
        return confirm(client, good_receipt).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(edit), pool.submit(confirm_it)]
        results = sorted(future.result() for future in futures)

    assert results == [200, 409]


def create(client, fields=None, lines=None, **extra):
    return client.post(
        "/documents",
        json={
            "type": "receipt",
            "fields": GOOD_FIELDS if fields is None else fields,
            "lines": GOOD_LINES if lines is None else lines,
            **extra,
        },
    )


def test_create_with_confirm_makes_a_verified_document(client):
    response = create(client, confirm=True)

    assert response.status_code == 201
    document = response.json()
    assert document["status"] == "verified"
    assert document["confirmed_at"] is not None
    audit = client.get(f"/documents/{document['id']}/audit").json()
    assert [entry["action"] for entry in audit] == ["created", "confirmed"]


@pytest.mark.parametrize(
    ("fields", "extra", "status_code"),
    [
        ({"total": "100"}, {}, 422),
        ({**GOOD_FIELDS, "total": "90"}, {}, 409),
        (
            {**GOOD_FIELDS, "total": "90"},
            {"acknowledged_warnings": ["NO_SUCH_CHECK"]},
            409,
        ),
    ],
    ids=["missing-date", "unacknowledged-warning", "wrong-code-acknowledged"],
)
def test_create_with_confirm_that_breaks_the_rules_creates_nothing(
    client, fields, extra, status_code
):
    response = create(client, fields=fields, confirm=True, **extra)

    assert response.status_code == status_code
    assert client.get("/documents").json()["total_count"] == 0


def test_create_with_confirm_and_acknowledged_warnings(client):
    response = create(
        client,
        fields={**GOOD_FIELDS, "total": "90"},
        confirm=True,
        acknowledged_warnings=["LINES_TOTAL"],
    )

    assert response.status_code == 201
    assert response.json()["status"] == "verified"


def test_create_without_confirm_stays_in_review(client):
    assert create(client).json()["status"] == "needs_review"
