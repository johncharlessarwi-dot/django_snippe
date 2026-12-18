import json
import logging
import re

from django.db import transaction
from django.http import HttpResponse
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.csrf import csrf_exempt

from . import signals
from .conf import get_setting
from .exceptions import WebhookPayloadError, WebhookVerificationError
from .logging import PaymentLogger
from .models import SnippePayment, SnippePayout

logger = logging.getLogger(__name__)


def _transition_status(model, reference, target_status, signal, signal_field, extra_updates=None):
    """Apply a webhook status transition once and publish its signal transactionally.

    Webhook providers retry deliveries. Locking the row and allowing only a
    pending-to-terminal transition prevents duplicate signals and stale events
    from regressing a completed payment or payout.
    """
    try:
        with transaction.atomic():
            record = model.objects.select_for_update().get(reference=reference)
            if record.status != model.Status.PENDING:
                if record.status == target_status:
                    logger.info("Ignoring duplicate %s webhook for %s", target_status, reference)
                else:
                    logger.warning(
                        "Ignoring stale %s webhook for %s; current status is %s",
                        target_status, reference, record.status,
                    )
                return False

            updates = dict(extra_updates or {})
            record.status = target_status
            for field, value in updates.items():
                setattr(record, field, value)
            update_fields = ["status", "updated_at", *updates.keys()]
            record.save(update_fields=update_fields)
            # Keep signal handlers in the same transaction: if a receiver
            # fails, the status update rolls back and the provider can retry.
            signal.send(sender=model, **{signal_field: record})
            return True
    except model.DoesNotExist:
        logger.error("%s %s not found when handling webhook", model.__name__, reference)
        return False


@method_decorator(csrf_exempt, name="dispatch")
class SnippeWebhookView(View):
    """
    Handles incoming webhook POST requests from Snippe.

    Usage in urls.py:
        path("payments/", include("django_snippe.urls"))

    This registers: POST /payments/webhook/
    """

    def post(self, request, *args, **kwargs):
        if len(request.body) > 128 * 1024:
            raise WebhookPayloadError("Webhook payload is too large")
        # Parse raw body
        try:
            body = request.body.decode("utf-8")
            data = json.loads(body)
        except (ValueError, UnicodeDecodeError) as e:
            logger.warning("Snippe webhook: invalid JSON body")
            raise WebhookPayloadError("Invalid JSON body") from e

        if not isinstance(data, dict):
            raise WebhookPayloadError("Webhook payload must be an object")

        # Verify signature if webhook secret is configured
        signing_key = get_setting("WEBHOOK_SECRET")
        if not signing_key:
            raise WebhookVerificationError("Webhook signature verification is not configured")
        if signing_key:
            signature = request.headers.get("X-Webhook-Signature", "")
            timestamp = request.headers.get("X-Webhook-Timestamp", "")
            if not signature or not timestamp:
                raise WebhookVerificationError("Missing webhook signature headers")
            try:
                from snippe import verify_webhook
                verify_webhook(
                    body=body,
                    signature=signature,
                    timestamp=timestamp,
                    signing_key=signing_key,
                )
            except Exception as e:
                logger.warning("Snippe webhook: signature verification failed")
                raise WebhookVerificationError("Webhook verification failed") from e

        if "data" in data and not isinstance(data["data"], dict):
            raise WebhookPayloadError("Webhook data must be an object")

        event = data.get("event")
        reference = data.get("reference") or data.get("data", {}).get("reference")

        if (
            not isinstance(event, str)
            or not isinstance(reference, str)
            or len(event) > 80
            or len(reference) > 160
        ):
            raise WebhookPayloadError("Invalid webhook event or reference")
        if not event or not reference:
            logger.error("Snippe webhook: missing event or reference in payload")
            raise WebhookPayloadError("Missing 'event' or 'reference' in webhook payload")

        if not re.fullmatch(r"[a-z]+(?:\.[a-z_]+)*", event):
            raise WebhookPayloadError("Invalid webhook event name")

        if not reference.strip() or reference != reference.strip():
            raise WebhookPayloadError("Invalid webhook reference")

        PaymentLogger.log_webhook_received(event, reference)

        # Route to handler
        try:
            handler = getattr(self, f"handle_{event.replace('.', '_')}", None)
            if handler:
                handler(reference, data)
            else:
                logger.debug("Snippe webhook: no handler for event %s", event)
        except Exception as e:
            logger.error("Snippe webhook handler error for %s: %s", event, e, exc_info=True)
            raise

        return HttpResponse(status=200)

    def handle_payment_completed(self, reference, data):
        _transition_status(
            SnippePayment, reference, SnippePayment.Status.COMPLETED,
            signals.payment_completed, "payment",
        )

    def handle_payment_failed(self, reference, data):
        _transition_status(
            SnippePayment, reference, SnippePayment.Status.FAILED,
            signals.payment_failed, "payment",
        )

    def handle_payment_expired(self, reference, data):
        _transition_status(
            SnippePayment, reference, SnippePayment.Status.EXPIRED,
            signals.payment_expired, "payment",
        )

    def handle_payment_voided(self, reference, data):
        _transition_status(
            SnippePayment, reference, SnippePayment.Status.VOIDED,
            signals.payment_voided, "payment",
        )

    def handle_payout_completed(self, reference, data):
        _transition_status(
            SnippePayout, reference, SnippePayout.Status.COMPLETED,
            signals.payout_completed, "payout",
            extra_updates={"completed_at": timezone.now()},
        )

    def handle_payout_failed(self, reference, data):
        _transition_status(
            SnippePayout, reference, SnippePayout.Status.FAILED,
            signals.payout_failed, "payout",
        )
