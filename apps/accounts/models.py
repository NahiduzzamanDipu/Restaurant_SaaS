from django.contrib.auth.models import AbstractUser, BaseUserManager
from django.db import models

from apps.core.models import TimeStampedModel

from .permissions import ROLE_PERMISSIONS, Role


class UserManager(BaseUserManager):
    use_in_migrations = True

    def _create_user(self, email, password, **extra):
        if not email:
            raise ValueError("Email is required")
        email = self.normalize_email(email).lower()
        extra.setdefault("username", email)
        user = self.model(email=email, **extra)
        user.set_password(password)
        user.save(using=self._db)
        return user

    def create_user(self, email, password=None, **extra):
        extra.setdefault("is_staff", False)
        extra.setdefault("is_superuser", False)
        return self._create_user(email, password, **extra)

    def create_superuser(self, email, password=None, **extra):
        extra.setdefault("is_staff", True)
        extra.setdefault("is_superuser", True)
        return self._create_user(email, password, **extra)


class User(AbstractUser):
    """Staff / owner / platform user. Customers are separate (apps.customers)."""

    email = models.EmailField(unique=True)
    phone = models.CharField(max_length=20, blank=True, db_index=True)
    full_name = models.CharField(max_length=150, blank=True)
    avatar = models.ImageField(upload_to="avatars/", blank=True)
    email_verified = models.BooleanField(default=False)
    phone_verified = models.BooleanField(default=False)
    pin_code = models.CharField(max_length=128, blank=True, help_text="Hashed quick-login PIN for POS/KDS")

    USERNAME_FIELD = "email"
    REQUIRED_FIELDS = ["username"]

    objects = UserManager()

    @property
    def display_name(self):
        return self.full_name or self.email.split("@")[0]

    @property
    def is_platform_admin(self):
        return self.is_superuser

    def __str__(self):
        return self.display_name


class StaffMembership(TimeStampedModel):
    """Links a user to a restaurant with a role and branch access."""

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="memberships")
    restaurant = models.ForeignKey("tenants.Restaurant", on_delete=models.CASCADE, related_name="memberships")
    role = models.CharField(max_length=30, choices=Role.CHOICES, db_index=True)
    all_branches = models.BooleanField(default=False)
    branches = models.ManyToManyField("tenants.Branch", blank=True, related_name="staff_memberships")
    extra_permissions = models.JSONField(default=list, blank=True)
    revoked_permissions = models.JSONField(default=list, blank=True)
    is_active = models.BooleanField(default=True)
    job_title = models.CharField(max_length=80, blank=True)
    hourly_rate = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    invited_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")

    class Meta:
        constraints = [models.UniqueConstraint(fields=["user", "restaurant"], name="uniq_user_restaurant")]
        indexes = [models.Index(fields=["restaurant", "role", "is_active"])]

    def __str__(self):
        return f"{self.user} @ {self.restaurant} ({self.get_role_display()})"

    @property
    def permissions(self):
        perms = set(ROLE_PERMISSIONS.get(self.role, set()))
        perms |= set(self.extra_permissions or [])
        perms -= set(self.revoked_permissions or [])
        return perms

    def has_perm(self, code):
        return code in self.permissions

    def accessible_branches(self):
        from apps.tenants.models import Branch

        qs = Branch.objects.filter(restaurant_id=self.restaurant_id, is_active=True)
        if self.all_branches or self.role in (Role.OWNER, Role.ADMIN):
            return qs.order_by("-is_main", "name")
        return qs.filter(pk__in=self.branches.values("pk")).order_by("-is_main", "name")

    def can_access_branch(self, branch_id):
        return self.accessible_branches().filter(pk=branch_id).exists()


class LoginHistory(models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="login_history")
    restaurant = models.ForeignKey("tenants.Restaurant", null=True, blank=True, on_delete=models.CASCADE)
    ip_address = models.CharField(max_length=64, blank=True)
    user_agent = models.CharField(max_length=255, blank=True)
    success = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at"]


class StaffShift(TimeStampedModel):
    """Attendance / shift record (clock in/out)."""

    restaurant = models.ForeignKey("tenants.Restaurant", on_delete=models.CASCADE)
    branch = models.ForeignKey("tenants.Branch", on_delete=models.CASCADE)
    membership = models.ForeignKey(StaffMembership, on_delete=models.CASCADE, related_name="shifts")
    clock_in = models.DateTimeField()
    clock_out = models.DateTimeField(null=True, blank=True)
    note = models.CharField(max_length=255, blank=True)

    class Meta:
        ordering = ["-clock_in"]

    @property
    def hours(self):
        if not self.clock_out:
            return None
        return round((self.clock_out - self.clock_in).total_seconds() / 3600, 2)


class StaffInvitation(TimeStampedModel):
    restaurant = models.ForeignKey("tenants.Restaurant", on_delete=models.CASCADE)
    email = models.EmailField()
    role = models.CharField(max_length=30, choices=Role.CHOICES)
    branches = models.ManyToManyField("tenants.Branch", blank=True)
    token = models.CharField(max_length=64, unique=True)
    invited_by = models.ForeignKey(User, null=True, on_delete=models.SET_NULL)
    accepted_at = models.DateTimeField(null=True, blank=True)
    expires_at = models.DateTimeField()
