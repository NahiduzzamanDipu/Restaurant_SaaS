"""Shared abstract models and tenant-scoped managers.

Every tenant-owned model inherits ``TenantModel`` (restaurant FK) or ``BranchModel``
(restaurant + branch FK). Views and services MUST obtain querysets via
``Model.objects.for_tenant(restaurant)`` – never ``Model.objects.all()`` – so a
request can never read another restaurant's rows.
"""

from django.db import models
from django.utils import timezone


class TimeStampedModel(models.Model):
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True


class TenantQuerySet(models.QuerySet):
    def for_tenant(self, restaurant):
        if restaurant is None:
            return self.none()
        rid = restaurant if isinstance(restaurant, int) else restaurant.pk
        return self.filter(restaurant_id=rid)

    def for_branch(self, branch):
        if branch is None:
            return self
        return self.filter(branch_id=branch.pk)

    def for_branches(self, branches):
        return self.filter(branch_id__in=[b.pk for b in branches])


class TenantManager(models.Manager.from_queryset(TenantQuerySet)):
    pass


class SoftDeleteQuerySet(TenantQuerySet):
    def alive(self):
        return self.filter(is_deleted=False)

    def soft_delete(self):
        return self.update(is_deleted=True, deleted_at=timezone.now())


class SoftDeleteManager(models.Manager.from_queryset(SoftDeleteQuerySet)):
    def get_queryset(self):
        return super().get_queryset().filter(is_deleted=False)


class TenantModel(TimeStampedModel):
    restaurant = models.ForeignKey("tenants.Restaurant", on_delete=models.CASCADE, related_name="+", db_index=True)

    objects = TenantManager()

    class Meta:
        abstract = True


class BranchModel(TenantModel):
    branch = models.ForeignKey("tenants.Branch", on_delete=models.CASCADE, related_name="+", db_index=True)

    class Meta:
        abstract = True


class SoftDeleteModel(models.Model):
    is_deleted = models.BooleanField(default=False, db_index=True)
    deleted_at = models.DateTimeField(null=True, blank=True)

    def soft_delete(self):
        self.is_deleted = True
        self.deleted_at = timezone.now()
        self.save(update_fields=["is_deleted", "deleted_at"])

    class Meta:
        abstract = True
