import importlib
import importlib.util
import sys
import types
import unittest
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch


def _django_stubs():
    """Minimal Django stubs when running standalone unit tests without Django installed."""
    django = types.ModuleType("django")
    conf = types.ModuleType("django.conf")
    conf.settings = SimpleNamespace(
        SECRET_KEY="test-secret-key",
        FIELD_ENCRYPTION_KEY="",
        MAX_IMAGE_UPLOAD_MB=5,
        BULKSMSBD_API_URL="https://bulksmsbd.net/api/smsapi",
        SMS_PROVIDER="console",
        BULKSMSBD_API_KEY="",
        BULKSMSBD_SENDER_ID="",
        DEFAULT_FROM_EMAIL="no-reply@example.com",
    )
    core = types.ModuleType("django.core")
    cache = types.ModuleType("django.core.cache")
    cache.cache = SimpleNamespace(add=lambda *a, **kw: True, incr=lambda *a: 1, set=lambda *a, **kw: None)
    exceptions = types.ModuleType("django.core.exceptions")

    class ValidationError(Exception):
        pass

    exceptions.ValidationError = ValidationError
    validators = types.ModuleType("django.core.validators")

    class FileExtensionValidator:
        def __init__(self, allowed_extensions=None):
            self.allowed_extensions = allowed_extensions

        def __call__(self, value):
            return value

    validators.FileExtensionValidator = FileExtensionValidator
    mail = types.ModuleType("django.core.mail")
    mail.send_mail = lambda *a, **kw: 1
    db = types.ModuleType("django.db")

    class IntegrityError(Exception):
        pass

    db.IntegrityError = IntegrityError
    utils = types.ModuleType("django.utils")
    utils.timezone = SimpleNamespace(now=lambda: SimpleNamespace(timestamp=lambda: 1_700_000_000))
    deconstruct = types.ModuleType("django.utils.deconstruct")
    deconstruct.deconstructible = lambda cls: cls

    return {
        "django": django,
        "django.conf": conf,
        "django.core": core,
        "django.core.cache": cache,
        "django.core.exceptions": exceptions,
        "django.core.validators": validators,
        "django.core.mail": mail,
        "django.db": db,
        "django.utils": utils,
        "django.utils.deconstruct": deconstruct,
    }


_USING_STUBS = importlib.util.find_spec("django") is None
_STUB_PATCHER = None


def setUpModule():
    global _STUB_PATCHER
    if _USING_STUBS:
        _STUB_PATCHER = patch.dict(sys.modules, _django_stubs())
        _STUB_PATCHER.start()


def tearDownModule():
    global _STUB_PATCHER
    if _STUB_PATCHER is not None:
        for name in list(sys.modules):
            if name in (
                "apps.core.utils",
                "apps.core.validators",
                "apps.notifications.providers",
                "apps.integrations.services",
            ):
                sys.modules.pop(name, None)
        _STUB_PATCHER.stop()
        _STUB_PATCHER = None


class PaymentGatewayTests(unittest.TestCase):
    def test_get_gateway_rejects_none_and_unknown_provider(self):
        from apps.payments.gateways import GatewayNotConfigured, get_gateway

        with self.assertRaises(GatewayNotConfigured):
            get_gateway(None)
        with self.assertRaises(GatewayNotConfigured):
            get_gateway(SimpleNamespace(provider="unknown", credentials={}, config={}))

    def test_missing_treats_whitespace_credentials_as_absent(self):
        from apps.payments.gateways import StripeGateway, get_gateway

        gw = get_gateway(SimpleNamespace(provider="stripe", credentials={"secret_key": "   "}, config=None))
        self.assertIsInstance(gw, StripeGateway)
        self.assertEqual(gw.missing(), ["secret_key"])
        ok, msg = gw.test()
        self.assertFalse(ok)
        self.assertIn("secret_key", msg)


class CoreUtilsTests(unittest.TestCase):
    def setUp(self):
        self.utils = importlib.import_module("apps.core.utils")

    def test_money_normalizes_and_rejects_invalid_inputs(self):
        from apps.core.exceptions import BusinessError

        self.assertEqual(self.utils.money(None), Decimal("0.00"))
        self.assertEqual(self.utils.money(""), Decimal("0.00"))
        self.assertEqual(self.utils.money("12.345"), Decimal("12.35"))
        for bad in (True, False, float("nan"), float("inf"), Decimal("NaN"), "abc"):
            with self.assertRaises(BusinessError):
                self.utils.money(bad)

    def test_parse_rate_validates_format_and_bounds(self):
        self.assertEqual(self.utils._parse_rate("30/m"), (30, 60))
        self.assertEqual(self.utils._parse_rate("5/H"), (5, 3600))
        for bad in ("0/m", "-1/m", "10/x", "bad"):
            with self.assertRaises(ValueError):
                self.utils._parse_rate(bad)

    def test_client_ip_picks_first_non_empty_forwarded_entry(self):
        req = SimpleNamespace(META={"HTTP_X_FORWARDED_FOR": " , 203.0.113.5, 10.0.0.1", "REMOTE_ADDR": "127.0.0.1"})
        self.assertEqual(self.utils.client_ip(req), "203.0.113.5")
        req_empty = SimpleNamespace(META={"HTTP_X_FORWARDED_FOR": " , ", "REMOTE_ADDR": "127.0.0.1"})
        self.assertEqual(self.utils.client_ip(req_empty), "127.0.0.1")


class CoreValidatorTests(unittest.TestCase):
    def setUp(self):
        self.validators = importlib.import_module("apps.core.validators")

    def test_validate_image_size_handles_none_and_oversized(self):
        from django.core.exceptions import ValidationError

        self.validators.validate_image_size(SimpleNamespace(size=None))
        self.validators.validate_image_size(SimpleNamespace(size=1024))
        with self.assertRaises(ValidationError):
            self.validators.validate_image_size(SimpleNamespace(size=6 * 1024 * 1024))

    def test_tenant_upload_path_handles_empty_or_disallowed_extension(self):
        uploader = self.validators.TenantUploadPath("menu")
        p1 = uploader(SimpleNamespace(restaurant_id=7), "")
        self.assertTrue(p1.startswith("tenants/7/menu/") and p1.endswith(".jpg"))
        p2 = uploader(SimpleNamespace(restaurant_id=None), "photo.WEBP")
        self.assertTrue(p2.startswith("tenants/platform/menu/") and p2.endswith(".webp"))


class NotificationProviderTests(unittest.TestCase):
    def setUp(self):
        self.providers = importlib.import_module("apps.notifications.providers")

    def test_normalize_bd_phone_handles_prefixes_and_none(self):
        self.assertEqual(self.providers.normalize_bd_phone(None), "")
        self.assertEqual(self.providers.normalize_bd_phone("00880 1712-345678"), "8801712345678")
        self.assertEqual(self.providers.normalize_bd_phone("+8801712345678"), "8801712345678")
        self.assertEqual(self.providers.normalize_bd_phone("01712345678"), "8801712345678")
        self.assertEqual(self.providers.normalize_bd_phone("1712345678"), "8801712345678")

    def test_bulksmsbd_handles_non_dict_json_and_balance_network_error(self):
        p = self.providers.BulkSMSBDProvider("key", "sender")

        class _Resp:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return b'["unexpected"]'

        with patch("urllib.request.urlopen", return_value=_Resp()):
            ok, msg = p.send("01712345678", "hello")
            self.assertFalse(ok)
            self.assertIn("unexpected", msg)

        with patch("urllib.request.urlopen", side_effect=OSError("timeout")):
            self.assertIn("network error:", p.balance())


class WebhookHelperTests(unittest.TestCase):
    def setUp(self):
        if _USING_STUBS:
            models_stub = types.ModuleType("apps.integrations.models")
            models_stub.Integration = object
            models_stub.IntegrationLog = object
            models_stub.Webhook = object
            models_stub.WebhookDelivery = object
            self._models_patch = patch.dict(sys.modules, {"apps.integrations.models": models_stub})
            self._models_patch.start()
        else:
            self._models_patch = None
        self.services = importlib.import_module("apps.integrations.services")

    def tearDown(self):
        if self._models_patch is not None:
            sys.modules.pop("apps.integrations.services", None)
            self._models_patch.stop()

    def test_webhook_url_validation_and_sign(self):
        self.assertTrue(self.services.is_valid_webhook_url("https://example.com/hook"))
        self.assertTrue(self.services.is_valid_webhook_url("http://localhost:8000/hook"))
        self.assertFalse(self.services.is_valid_webhook_url("file:///etc/passwd"))
        self.assertFalse(self.services.is_valid_webhook_url("not-a-url"))
        self.assertFalse(self.services.is_valid_webhook_url(""))
        sig = self.services.sign(None, b"{}", "123")
        self.assertEqual(len(sig), 64)
