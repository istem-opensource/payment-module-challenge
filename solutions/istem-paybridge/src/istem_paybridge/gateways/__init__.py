from .base import GatewayAdapter, GatewayEvent, GatewayOrder, GatewayStatus  # noqa: F401
from .hmac_gateway import HmacWebhookGateway  # noqa: F401
from .mock import MockGateway  # noqa: F401


def build_gateway(settings):
    """Factory selected by PAYBRIDGE_GATEWAY_ADAPTER. Institutions register
    their own adapter here (see docs/ARCHITECTURE.md, 'Adding a gateway')."""
    name = settings.gateway_adapter
    secret = settings.gateway_webhook_secret.get_secret_value()
    if name == "mock":
        return MockGateway(secret, settings.webhook_tolerance_s)
    if name == "hmac":
        return HmacWebhookGateway(secret, settings.webhook_tolerance_s)
    raise ValueError(f"unknown gateway adapter {name!r}")
