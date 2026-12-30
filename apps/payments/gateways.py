"""Payment gateway adapter interface.

Manual methods (cash, card terminal, bKash/Nagad/Rocket send-money with TxID, bank transfer)
are fully supported by ``services.record_payment``. Online gateway adapters below define the
contract; they activate only when an Integration with credentials is configured, and must be
completed/verified against each provider's official merchant API docs + sandbox credentials.
"""


class GatewayNotConfigured(Exception):
    pass


class BaseGateway:
    code = "base"
    required_credentials: tuple = ()

    def __init__(self, integration):
        self.integration = integration
        self.creds = (integration.credentials or {}) if integration else {}
        self.config = (integration.config or {}) if integration else {}

    def missing(self):
        missing = []
        for k in self.required_credentials:
            val = self.creds.get(k)
            if val is None or (isinstance(val, str) and not val.strip()):
                missing.append(k)
        return missing

    def test(self):
        missing = self.missing()
        if missing:
            return False, f"Missing credentials: {', '.join(missing)}"
        return True, "Credentials present (live verification requires provider sandbox)"

    def create_payment(self, order, amount, callback_url):
        raise GatewayNotConfigured(f"{self.code} checkout is awaiting merchant credentials/API approval.")

    def verify_payment(self, reference):
        raise GatewayNotConfigured(f"{self.code} verification is awaiting merchant credentials/API approval.")


class BkashGateway(BaseGateway):
    code = "bkash"
    required_credentials = ("app_key", "app_secret", "username", "password")


class NagadGateway(BaseGateway):
    code = "nagad"
    required_credentials = ("merchant_id", "merchant_private_key", "nagad_public_key")


class SSLCommerzGateway(BaseGateway):
    code = "sslcommerz"
    required_credentials = ("store_id", "store_password")


class StripeGateway(BaseGateway):
    code = "stripe"
    required_credentials = ("secret_key",)


GATEWAYS = {g.code: g for g in (BkashGateway, NagadGateway, SSLCommerzGateway, StripeGateway)}


def get_gateway(integration):
    if integration is None:
        raise GatewayNotConfigured("No integration configured")
    cls = GATEWAYS.get(integration.provider)
    if cls is None:
        raise GatewayNotConfigured(f"No adapter for {integration.provider}")
    return cls(integration)
