from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import FileExtensionValidator
from django.utils.deconstruct import deconstructible

ALLOWED_IMAGE_EXT = ["jpg", "jpeg", "png", "webp"]

image_extension_validator = FileExtensionValidator(ALLOWED_IMAGE_EXT)


def validate_image_size(f):
    limit = settings.MAX_IMAGE_UPLOAD_MB * 1024 * 1024
    if f and (getattr(f, "size", 0) or 0) > limit:
        raise ValidationError(f"Image must be smaller than {settings.MAX_IMAGE_UPLOAD_MB} MB.")


def validate_image_content(f):
    """Verify the file really is an image (not just a renamed payload)."""
    if not f:
        return
    from PIL import Image

    pos = f.tell() if hasattr(f, "tell") else None
    try:
        img = Image.open(f)
        img.verify()
    except Exception as exc:
        raise ValidationError("Upload a valid image file.") from exc
    finally:
        if pos is not None and hasattr(f, "seek"):
            f.seek(pos)


IMAGE_VALIDATORS = [image_extension_validator, validate_image_size, validate_image_content]


@deconstructible
class TenantUploadPath:
    """Store uploads under tenants/<restaurant>/<prefix>/<random>.<ext> (no user filenames)."""

    def __init__(self, prefix):
        self.prefix = prefix

    def __call__(self, instance, filename):
        import uuid

        name = filename or ""
        ext = name.rsplit(".", 1)[-1].lower() if "." in name else "jpg"
        if ext not in ALLOWED_IMAGE_EXT:
            ext = "jpg"
        rid = getattr(instance, "restaurant_id", None) or "platform"
        return f"tenants/{rid}/{self.prefix}/{uuid.uuid4().hex}.{ext}"

    def __eq__(self, other):
        return isinstance(other, TenantUploadPath) and other.prefix == self.prefix


def tenant_upload_path(prefix):
    return TenantUploadPath(prefix)
