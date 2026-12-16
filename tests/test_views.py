import json
from unittest.mock import patch

import pytest
from django.test import Client

from django_snippe import signals
from django_snippe.models import SnippePayment, SnippePayout

pytestmark = pytest.mark.django_db

WEBHOOK_URL = "/payments/webhook/"


def _post(client, payload, headers=None):
    return client.post(
        WEBHOOK_URL,
        data=json.dumps(payload),
        content_type="application/json",
        **({"HTTP_X_WEBHOOK_SIGNATURE": "test-signature",
            "HTTP_X_WEBHOOK_TIMESTAMP": "12345", **(headers or {})}),
    )


@pytest.fixture
def client():
    with patch("snippe.verify_webhook"):
        yield Client()


def _make_payment(reference="WH-REF", status=SnippePayment.Status.PENDING):
    return SnippePayment.objects.create(
        reference=reference,
        payment_type=SnippePayment.PaymentType.MOBILE,
        amount=1000,
        currency="TZS",
        phone_number="0712345678",
        status=status,
    )


@patch("django_snippe.views.get_setting", return_value=None)
def test_webhook_rejects_invalid_json(mock_setting, client):
    with pytest.raises(Exception):
        client.post(WEBHOOK_URL, data="not-json", content_type="application/json")


@patch("django_snippe.views.get_setting", return_value=None)
def test_webhook_requires_event_and_reference(mock_setting, client):
    with pytest.raises(Exception):
        _post(client, {"event": "payment.completed"})  # missing reference


@patch("django_snippe.views.get_setting", return_value="whsec_test")
def test_webhook_marks_payment_completed(mock_setting, client):
    payment = _make_payment()
    received = {}

    def _receiver(sender, payment, **kwargs):
        received["payment"] = payment

    signals.payment_completed.connect(_receiver)
    try:
        response = _post(client, {"event": "payment.completed", "reference": payment.reference})
    finally:
        signals.payment_completed.disconnect(_receiver)

    assert response.status_code == 200
    payment.refresh_from_db()
    assert payment.status == SnippePayment.Status.COMPLETED
    assert received["payment"].reference == payment.reference


@pytest.mark.django_db(transaction=True)
@patch("django_snippe.views.get_setting", return_value="whsec_test")
def test_duplicate_and_stale_payment_webhooks_do_not_repeat_or_regress(mock_setting, client):
    payment = _make_payment(reference="WH-IDEMPOTENT")
    received = []

    def _receiver(sender, payment, **kwargs):
        received.append(payment.status)

    signals.payment_completed.connect(_receiver)
    try:
        first = _post(client, {"event": "payment.completed", "reference": payment.reference})
        duplicate = _post(client, {"event": "payment.completed", "reference": payment.reference})
        stale = _post(client, {"event": "payment.failed", "reference": payment.reference})
    finally:
        signals.payment_completed.disconnect(_receiver)

    assert [first.status_code, duplicate.status_code, stale.status_code] == [200, 200, 200]
    payment.refresh_from_db()
    assert payment.status == SnippePayment.Status.COMPLETED
    assert received == [SnippePayment.Status.COMPLETED]


@pytest.mark.django_db(transaction=True)
@patch("django_snippe.views.get_setting", return_value="whsec_test")
def test_payment_expired_webhook_sets_expired_status_once(mock_setting, client):
    payment = _make_payment(reference="WH-EXPIRED")
    received = []

    def _receiver(sender, payment, **kwargs):
        received.append(payment.status)

    signals.payment_expired.connect(_receiver)
    try:
        _post(client, {"event": "payment.expired", "reference": payment.reference})
        _post(client, {"event": "payment.expired", "reference": payment.reference})
    finally:
        signals.payment_expired.disconnect(_receiver)

    payment.refresh_from_db()
    assert payment.status == SnippePayment.Status.EXPIRED
    assert received == [SnippePayment.Status.EXPIRED]


@pytest.mark.django_db(transaction=True)
@patch("django_snippe.views.get_setting", return_value="whsec_test")
def test_payment_signal_failure_rolls_back_transition_for_provider_retry(mock_setting, client):
    payment = _make_payment(reference="WH-SIGNAL-ROLLBACK")

    def _failing_receiver(sender, payment, **kwargs):
        raise RuntimeError("downstream receiver unavailable")

    signals.payment_completed.connect(_failing_receiver)
    try:
        with pytest.raises(RuntimeError, match="downstream receiver unavailable"):
            _post(client, {"event": "payment.completed", "reference": payment.reference})
    finally:
        signals.payment_completed.disconnect(_failing_receiver)

    payment.refresh_from_db()
    assert payment.status == SnippePayment.Status.PENDING


@patch("django_snippe.views.get_setting", return_value="whsec_test")
def test_webhook_marks_payment_failed(mock_setting, client):
    payment = _make_payment(reference="WH-FAIL")
    response = _post(client, {"event": "payment.failed", "reference": payment.reference})
    assert response.status_code == 200
    payment.refresh_from_db()
    assert payment.status == SnippePayment.Status.FAILED


@patch("django_snippe.views.get_setting", return_value="whsec_test")
def test_webhook_marks_payout_completed(mock_setting, client):
    payout = SnippePayout.objects.create(
        reference="PO-WH-1",
        channel=SnippePayout.Channel.MOBILE,
        amount=1000,
        currency="TZS",
        recipient_name="Jane Doe",
        recipient_phone="0712345678",
        status=SnippePayout.Status.PENDING,
    )
    response = _post(client, {"event": "payout.completed", "reference": payout.reference})
    assert response.status_code == 200
    payout.refresh_from_db()
    assert payout.status == SnippePayout.Status.COMPLETED


@pytest.mark.django_db(transaction=True)
@patch("django_snippe.views.get_setting", return_value="whsec_test")
def test_duplicate_payout_completion_sets_timestamp_and_emits_once(mock_setting, client):
    payout = SnippePayout.objects.create(
        reference="PO-WH-IDEMPOTENT",
        channel=SnippePayout.Channel.MOBILE,
        amount=1000,
        currency="TZS",
        recipient_name="Jane Doe",
        recipient_phone="0712345678",
        status=SnippePayout.Status.PENDING,
    )
    received = []

    def _receiver(sender, payout, **kwargs):
        received.append(payout.reference)

    signals.payout_completed.connect(_receiver)
    try:
        _post(client, {"event": "payout.completed", "reference": payout.reference})
        _post(client, {"event": "payout.completed", "reference": payout.reference})
        _post(client, {"event": "payout.failed", "reference": payout.reference})
    finally:
        signals.payout_completed.disconnect(_receiver)

    payout.refresh_from_db()
    assert payout.status == SnippePayout.Status.COMPLETED
    assert payout.completed_at is not None
    assert received == [payout.reference]


@patch("django_snippe.views.get_setting", return_value="whsec_test")
def test_webhook_unknown_event_is_ignored_gracefully(mock_setting, client):
    payment = _make_payment(reference="WH-UNKNOWN")
    response = _post(client, {"event": "payment.something_new", "reference": payment.reference})
    assert response.status_code == 200
    payment.refresh_from_db()
    assert payment.status == SnippePayment.Status.PENDING


@patch("django_snippe.views.get_setting", return_value="whsec_test")
@patch("snippe.verify_webhook")
def test_webhook_verifies_signature_when_secret_configured(mock_verify, mock_setting, client):
    payment = _make_payment(reference="WH-SIGNED")
    response = _post(
        client,
        {"event": "payment.completed", "reference": payment.reference},
        headers={
            "HTTP_X_WEBHOOK_SIGNATURE": "sig",
            "HTTP_X_WEBHOOK_TIMESTAMP": "12345",
        },
    )
    assert response.status_code == 200
    mock_verify.assert_called_once()


@patch("django_snippe.views.get_setting", return_value="whsec_test")
@patch("snippe.verify_webhook", side_effect=Exception("bad signature"))
def test_webhook_rejects_bad_signature(mock_verify, mock_setting, client):
    payment = _make_payment(reference="WH-BADSIG")
    with pytest.raises(Exception):
        _post(
            client,
            {"event": "payment.completed", "reference": payment.reference},
            headers={
                "HTTP_X_WEBHOOK_SIGNATURE": "bad",
                "HTTP_X_WEBHOOK_TIMESTAMP": "12345",
            },
        )


@patch("django_snippe.views.get_setting", return_value=None)
def test_webhook_fails_closed_without_signing_configuration(mock_setting, client):
    payment = _make_payment(reference="WH-UNSIGNED")
    with pytest.raises(Exception, match="signature verification is not configured"):
        _post(client, {"event": "payment.completed", "reference": payment.reference})
    payment.refresh_from_db()
    assert payment.status == SnippePayment.Status.PENDING


@patch("django_snippe.views.get_setting", return_value=None)
def test_regression_38_rejects_array_webhook(mock_setting, client):
    with pytest.raises(Exception):
        _post(client, [{'event': 'payment.completed', 'reference': 'A'}])


@patch("django_snippe.views.get_setting", return_value=None)
def test_regression_39_rejects_null_webhook(mock_setting, client):
    with pytest.raises(Exception):
        _post(client, None)


@patch("django_snippe.views.get_setting", return_value=None)
def test_regression_40_rejects_scalar_webhook_payload(mock_setting, client):
    with pytest.raises(Exception):
        _post(client, 123)


@patch("django_snippe.views.get_setting", return_value=None)
def test_regression_41_rejects_invalid_nested_webhook_data(mock_setting, client):
    with pytest.raises(Exception):
        _post(client, {'event': 'payment.completed', 'data': [], 'reference': 'A'})


@patch("django_snippe.views.get_setting", return_value=None)
def test_regression_42_rejects_numeric_webhook_reference(mock_setting, client):
    with pytest.raises(Exception):
        _post(client, {'event': 'payment.completed', 'reference': 123})


@patch("django_snippe.views.get_setting", return_value=None)
def test_regression_43_rejects_numeric_webhook_event(mock_setting, client):
    with pytest.raises(Exception):
        _post(client, {'event': 123, 'reference': 'A'})


@patch("django_snippe.views.get_setting", return_value=None)
def test_regression_44_rejects_empty_webhook_reference(mock_setting, client):
    with pytest.raises(Exception):
        _post(client, {'event': 'payment.completed', 'reference': '   '})


@patch("django_snippe.views.get_setting", return_value=None)
def test_regression_45_rejects_leading_reference_whitespace(mock_setting, client):
    with pytest.raises(Exception):
        _post(client, {'event': 'payment.completed', 'reference': ' A'})


@patch("django_snippe.views.get_setting", return_value=None)
def test_regression_46_rejects_event_with_slash(mock_setting, client):
    with pytest.raises(Exception):
        _post(client, {'event': 'payment/complete', 'reference': 'A'})


@patch("django_snippe.views.get_setting", return_value=None)
def test_regression_47_rejects_webhook_event_with_newline(mock_setting, client):
    with pytest.raises(Exception):
        _post(client, {'event': 'payment.completed\n', 'reference': 'A'})


@patch("django_snippe.views.get_setting", return_value=None)
def test_regression_48_rejects_oversized_webhook_event_string(mock_setting, client):
    with pytest.raises(Exception):
        _post(client, {'event': 'a' * 81, 'reference': 'A'})


@patch("django_snippe.views.get_setting", return_value=None)
def test_regression_49_rejects_oversized_webhook_reference(mock_setting, client):
    with pytest.raises(Exception):
        _post(client, {'event': 'payment.completed', 'reference': 'A' * 161})
