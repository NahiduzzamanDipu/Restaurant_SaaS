"""Config-driven, tenant-scoped CRUD used for simple resources (categories, suppliers, coupons…).

Every queryset is ``Model.objects.for_tenant(request.restaurant)``; objects of another tenant 404.
"""

from django import forms
from django.contrib import messages
from django.core.exceptions import FieldDoesNotExist
from django.core.paginator import Paginator
from django.db.models import ProtectedError, Q
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import path, reverse

from apps.audit.services import audit

from .decorators import staff_required


class TenantModelForm(forms.ModelForm):
    """Restricts every FK/M2M choice to the current tenant (and branch where relevant)."""

    def __init__(self, *args, restaurant=None, branch=None, **kwargs):
        self.restaurant = restaurant
        self.branch = branch
        super().__init__(*args, **kwargs)
        for name, field in self.fields.items():
            qs = getattr(field, "queryset", None)
            if qs is None:
                continue
            model = qs.model
            try:
                model._meta.get_field("restaurant")
                field.queryset = qs.filter(restaurant=restaurant)
            except FieldDoesNotExist:
                if model.__name__ == "User":
                    field.queryset = qs.filter(memberships__restaurant=restaurant, memberships__is_active=True)
                elif model.__name__ == "Addon":
                    field.queryset = qs.filter(group__restaurant=restaurant)
            if hasattr(model, "is_deleted"):
                field.queryset = field.queryset.filter(is_deleted=False)

    def save(self, commit=True):
        obj = super().save(commit=False)
        if hasattr(obj, "restaurant_id") and self.restaurant is not None:
            obj.restaurant = self.restaurant
        if commit:
            obj.save()
            self.save_m2m()
        return obj


class Crud:
    model = None
    form_class = None
    perm = None
    feature = None
    title = ""
    singular = ""
    slug = ""
    icon = "layers"
    columns = []  # (label, attr_or_callable)
    search_fields = []
    filters = []  # (param, label, field, choices)
    ordering = None
    branch_scoped = False
    can_delete = True
    soft_delete = False
    help_text = ""
    page_size = 25

    @classmethod
    def queryset(cls, request):
        manager = cls.model.objects
        qs = manager.for_tenant(request.restaurant) if hasattr(manager, "for_tenant") else manager.filter(
            restaurant=request.restaurant)
        if cls.branch_scoped and request.branch is not None:
            qs = qs.filter(branch=request.branch)
        if cls.ordering:
            qs = qs.order_by(*cls.ordering)
        return qs

    @classmethod
    def form_kwargs(cls, request):
        return {"restaurant": request.restaurant, "branch": request.branch}

    @classmethod
    def before_save(cls, request, obj, is_new):
        if cls.branch_scoped and is_new and getattr(obj, "branch_id", None) is None:
            obj.branch = request.branch

    @classmethod
    def cell(cls, obj, col):
        attr = col[1]
        if callable(attr):
            return attr(obj)
        val = obj
        for part in attr.split("."):
            val = getattr(val, part, "")
            if callable(val) and not hasattr(val, "all"):
                val = val()
        if hasattr(val, "all"):
            return ", ".join(str(x) for x in val.all()) or "All"
        if isinstance(val, bool):
            return "Yes" if val else "No"
        return val if val not in (None, "") else "—"

    # ---------------------------------------------------------------- views
    @classmethod
    def list_view(cls, request):
        qs = cls.queryset(request)
        q = request.GET.get("q", "").strip()
        if q and cls.search_fields:
            cond = Q()
            for f in cls.search_fields:
                cond |= Q(**{f"{f}__icontains": q})
            qs = qs.filter(cond)
        active_filters = {}
        for param, _label, field, _choices in cls.filters:
            v = request.GET.get(param)
            if v not in (None, ""):
                qs = qs.filter(**{field: v})
                active_filters[param] = v
        page = Paginator(qs, cls.page_size).get_page(request.GET.get("page"))
        rows = [(obj, [cls.cell(obj, c) for c in cls.columns]) for obj in page.object_list]
        return render(request, "dashboard/crud/list.html", {
            "crud": cls, "rows": rows, "page_obj": page, "q": q, "active_filters": active_filters,
            "create_url": reverse(f"dashboard:{cls.slug}_create"),
        })

    @classmethod
    def form_view(cls, request, pk=None):
        obj = get_object_or_404(cls.queryset(request), pk=pk) if pk else None
        form = cls.form_class(request.POST or None, request.FILES or None, instance=obj, **cls.form_kwargs(request))
        if request.method == "POST" and form.is_valid():
            inst = form.save(commit=False)
            cls.before_save(request, inst, obj is None)
            inst.save()
            form.save_m2m()
            audit(f"{cls.slug}.{'update' if obj else 'create'}", request=request, obj=inst,
                  changes={k: str(form.cleaned_data.get(k))[:100] for k in form.changed_data})
            messages.success(request, f"{cls.singular} saved.")
            return redirect(f"dashboard:{cls.slug}_list")
        return render(request, "dashboard/crud/form.html", {"crud": cls, "form": form, "object": obj})

    @classmethod
    def delete_view(cls, request, pk):
        obj = get_object_or_404(cls.queryset(request), pk=pk)
        if request.method == "POST":
            try:
                if cls.soft_delete and hasattr(obj, "soft_delete"):
                    obj.soft_delete()
                else:
                    obj.delete()
                audit(f"{cls.slug}.delete", request=request, obj=obj)
                messages.success(request, f"{cls.singular} deleted.")
            except ProtectedError:
                messages.error(request, f"This {cls.singular.lower()} is in use and can't be deleted. "
                                        "Deactivate it instead.")
            return redirect(f"dashboard:{cls.slug}_list")
        return render(request, "dashboard/crud/confirm_delete.html", {"crud": cls, "object": obj})

    @classmethod
    def urls(cls):
        dec = staff_required(cls.perm, cls.feature)
        pats = [
            path(f"{cls.slug}/", dec(cls.list_view), name=f"{cls.slug}_list"),
            path(f"{cls.slug}/new/", dec(cls.form_view), name=f"{cls.slug}_create"),
            path(f"{cls.slug}/<int:pk>/edit/", dec(cls.form_view), name=f"{cls.slug}_edit"),
        ]
        if cls.can_delete:
            pats.append(path(f"{cls.slug}/<int:pk>/delete/", dec(cls.delete_view), name=f"{cls.slug}_delete"))
        return pats
