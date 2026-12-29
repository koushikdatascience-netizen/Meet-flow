import csv
import tempfile
import json
import os
import secrets
import zipfile
from pathlib import Path
import uuid
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from functools import wraps

from django.contrib import messages
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.management import call_command
from django.core.management.base import CommandError
from shop.management.commands.verify_backup import verify as verify_backup_archive
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.db.models import Count, Q
from django.http import FileResponse, HttpResponse
from django.utils.crypto import constant_time_compare
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from .forms import ItemForm, UserForm, CategoryForm
from .models import (
    Company,
    Entry,
    Item,
    ItemCategory,
    Line,
    Membership,
    post_entry,
    reverse_entry,
    edit_stock_entry,
)
from .workspace import member_for


def staff_access(role=None):
    def decorate(view):
        @login_required
        @wraps(view)
        def wrapper(request, *args, **kwargs):
            member = member_for(request.user)
            if not member or not member.company.active:
                raise PermissionDenied(
                    "No active staff access. Contact your administrator."
                )
            request.member = member
            if role and member.role not in role:
                raise PermissionDenied
            if role == ["admin"] and not member.can_manage_admin:
                raise PermissionDenied
            return view(request, *args, **kwargs)

        return wrapper

    return decorate


def page(request, template, **context):
    context.setdefault(
        "allow_clear_stock",
        request.user.is_superuser,
    )
    context.setdefault(
        "page_name",
        {
            "report": "Reports",
            "users": "Users",
            "items": "Items",
            "categories": "Item Categories",
            "entries": context.get("title", "Stock entries"),
            "home": "Home",
            "delete": "Delete entry",
            "receipt": "Stock document",
        }.get(template, "Workspace"),
    )
    return render(request, "inventory/" + template + ".html", context)


@login_required
def home(request):
    member = member_for(request.user)
    if member:
        if not member.company.active:
            raise PermissionDenied(
                "The workspace is inactive. Contact your administrator."
            )
        request.member = member
        return page(
            request,
            "home",
            item_count=Item.objects.filter(company=member.company, active=True).count(),
            today=timezone.localdate(),
            recent=Entry.objects.filter(
                company=member.company, kind__in=[kind for kind, _ in Entry.KINDS if member.can_access(kind)]
            ).select_related("created_by")[:6],
        )
    raise PermissionDenied("No features assigned. Contact your administrator.")


@staff_access(["admin"])
def clear_stock_view(request):
    if not request.user.is_superuser:
        raise PermissionDenied
    token = request.session.get("clear_stock_token")
    if request.method == "POST":
        if (
            not token
            or not constant_time_compare(request.POST.get("token", ""), token)
            or request.POST.get("confirm") != "yes"
        ):
            messages.error(request, "Tick the confirmation before clearing business data.")
        else:
            from .cleanup import clear_stock

            clear_stock(uuid.UUID(token))
            request.session.pop("clear_stock_token", None)
            messages.success(
                request,
                "Business data cleared. A verified recovery snapshot was saved. Accounts and workspace settings were kept.",
            )
            return redirect("home")
    if not token:
        token = str(uuid.uuid4())
        request.session["clear_stock_token"] = token
    return page(
        request,
        "clear_stock",
        token=token,
        item_count=Item.objects.count(),
        entry_count=Entry.objects.count(),
    )


@staff_access()
def items(request):
    if not request.member.can_items:
        raise PermissionDenied
    category = request.GET.get("category", "")
    if not ItemCategory.objects.filter(
        company=request.member.company, name=category, active=True
    ).exists():
        category = ""
    item = (
        get_object_or_404(Item, pk=request.GET["edit"], company=request.member.company)
        if request.GET.get("edit")
        else None
    )
    item_was_active = bool(item and item.active)
    action = "items_edit" if item else "items_add"
    if (item or request.method == "POST") and action not in request.member.allowed_features:
        raise PermissionDenied
    form = ItemForm(
        request.POST or None,
        instance=item,
        initial={"category": category} if category and not item else None,
        company=request.member.company,
    )
    if request.method == "POST" and form.is_valid():
        restored = False
        try:
            with transaction.atomic():
                Company.objects.select_for_update().get(pk=request.member.company_id)
                obj = form.save(commit=False)
                if item_was_active and not obj.active and "items_delete" not in request.member.allowed_features:
                    raise PermissionDenied
                obj.company = request.member.company
                if not item:
                    existing = Item.objects.filter(
                        company=obj.company, name__iexact=obj.name
                    ).first()
                    if existing:
                        if existing.active:
                            raise ValidationError(
                                f"{existing.name} already exists in {existing.category}. "
                                "Open that category or All items to edit it. Zero stock does not remove an item."
                            )
                        if "items_edit" not in request.member.allowed_features:
                            raise ValidationError(
                                "This item was removed. Ask an administrator to restore it from Show removed items."
                            )
                        obj = existing
                        obj.category = form.cleaned_data["category"]
                        restored = True
                    obj.active = True
                if not ItemCategory.objects.filter(
                    company=obj.company, name=obj.category, active=True
                ).exists():
                    raise ValidationError("Choose an available category.")
                if (
                    item
                    and Line.objects.filter(item=item).exists()
                    and Item.objects.get(pk=item.pk).unit != obj.unit
                ):
                    raise ValidationError("Unit cannot change after stock entries.")
                obj.save()
            messages.success(
                request,
                "Removed item restored. Its stock history is preserved."
                if restored else "Item saved.",
            )
            return redirect("stock_items")
        except (IntegrityError, ValidationError) as exc:
            form.add_error(
                None,
                "Item name already exists." if isinstance(exc, IntegrityError) else exc,
            )
    return page(
        request,
        "items",
        form=form,
        items=Item.objects.filter(
            company=request.member.company,
            **({} if request.GET.get("removed") == "1" else {"active": True}),
            **({"category": category} if category else {}),
        ),
        show_removed=request.GET.get("removed") == "1",
        selected_category=category,
        can_save=action in request.member.allowed_features,
    )


@staff_access(["admin"])
def categories(request):
    editing = (
        get_object_or_404(
            ItemCategory,
            pk=request.GET["edit"],
            company=request.member.company,
            active=True,
        )
        if request.GET.get("edit")
        else None
    )
    form = CategoryForm(
        request.POST or None, initial={"name": editing.name} if editing else None
    )
    if request.method == "POST" and form.is_valid():
        try:
            with transaction.atomic():
                Company.objects.select_for_update().get(pk=request.member.company_id)
                name = form.cleaned_data["name"]
                duplicate = ItemCategory.objects.filter(
                    company=request.member.company, name__iexact=name
                )
                if editing:
                    duplicate = duplicate.exclude(pk=editing.pk)
                if duplicate.exists():
                    raise ValidationError("That category already exists.")
                if editing:
                    current = ItemCategory.objects.get(pk=editing.pk, active=True)
                    Item.objects.filter(
                        company=request.member.company, category=current.name
                    ).update(category=name)
                    current.name = name
                    current.save(update_fields=["name"])
                else:
                    ItemCategory.objects.create(
                        company=request.member.company, name=name
                    )
            messages.success(request, "Saved.")
            return redirect("stock_categories")
        except (IntegrityError, ValidationError) as exc:
            form.add_error(
                "name",
                "That category already exists."
                if isinstance(exc, IntegrityError)
                else exc,
            )
    counts = dict(
        Item.objects.filter(company=request.member.company)
        .values("category")
        .annotate(count=Count("pk"))
        .values_list("category", "count")
    )
    return page(
        request,
        "categories",
        categories=[
            {
                "pk": category.pk,
                "name": category.name,
                "count": counts.get(category.name, 0),
            }
            for category in ItemCategory.objects.filter(
                company=request.member.company, active=True
            )
        ],
        form=form,
        editing=editing,
    )


@staff_access(["admin"])
def remove_category(request, pk):
    category = get_object_or_404(
        ItemCategory, pk=pk, company=request.member.company, active=True
    )
    count = Item.objects.filter(
        company=request.member.company, category=category.name
    ).count()
    if request.method == "POST":
        with transaction.atomic():
            Company.objects.select_for_update().get(pk=request.member.company_id)
            category = get_object_or_404(
                ItemCategory, pk=pk, company=request.member.company, active=True
            )
            if Item.objects.filter(
                company=request.member.company, category=category.name
            ).exists():
                messages.error(request, "Move the items to another category first.")
            else:
                category.delete()
                messages.success(request, "Deleted.")
                return redirect("stock_categories")
    return page(request, "remove_category", category=category, item_count=count)


@staff_access()
def remove_item(request, pk):
    if "items_delete" not in request.member.allowed_features:
        raise PermissionDenied
    item = get_object_or_404(Item, pk=pk, company=request.member.company)
    if request.method == "POST":
        with transaction.atomic():
            Company.objects.select_for_update().get(pk=request.member.company_id)
            item.active = False
            item.save(update_fields=["active"])
        messages.success(
            request,
            "Item removed from new entries. Its stock history is preserved; restore it using Edit.",
        )
        return redirect("stock_items")
    return page(request, "remove_item", item=item)


@staff_access()
def entries(request, kind):
    if kind not in dict(Entry.KINDS):
        raise PermissionDenied
    if not request.member.can_access(kind):
        raise PermissionDenied
    company = request.member.company
    editing = None
    if request.GET.get("edit"):
        if f"{kind}_edit" not in request.member.allowed_features:
            raise PermissionDenied
        editing = get_object_or_404(
            Entry.objects.prefetch_related("lines__item"),
            pk=request.GET["edit"],
            company=company,
            kind=kind,
            reversed_at__isnull=True,
        )
    if request.method == "POST" and not editing and f"{kind}_add" not in request.member.allowed_features:
        raise PermissionDenied
    tokens = request.session.get("stock_tokens", [])
    if request.method == "POST":
        try:
            token = request.POST.get("token", "")
            if token not in tokens:
                raise ValidationError("Form expired. Reload and try again.")
            ids = request.POST.getlist("item")
            quantities = request.POST.getlist("quantity")
            if len(ids) != len(quantities) or len(ids) > 100:
                raise ValidationError("Invalid item rows.")
            if any(
                not q.isascii() or not q.isdigit()
                for pk, q in zip(ids, quantities)
                if pk or q
            ):
                raise ValidationError(
                    "Enter whole numbers of pieces only, such as 1, 2 or 10. Decimals are not allowed."
                )
            rows = [(int(pk), Decimal(q)) for pk, q in zip(ids, quantities) if pk or q]
            if any(
                not q.is_finite()
                or q.as_tuple().exponent < -3
                or q > Decimal("9999999999.999")
                for _, q in rows
            ):
                raise ValidationError("Enter a valid whole-number quantity of pieces.")
            occurred_at = None
            entry_date = timezone.localdate()
            if kind in ("purchase", "sale"):
                raw_date = request.POST.get("date") or (
                    editing.date.isoformat() if editing else timezone.localdate().isoformat()
                )
                try:
                    entry_date = date.fromisoformat(raw_date)
                    raw_datetime = request.POST.get("entry_datetime", "")
                    preserved_time = (
                        datetime.fromisoformat(raw_datetime).time()
                        if raw_datetime
                        else timezone.localtime(editing.occurred_at).time()
                        if editing
                        else timezone.localtime().time()
                    )
                    occurred_at = timezone.make_aware(
                        datetime.combine(entry_date, preserved_time),
                        timezone.get_current_timezone(),
                    )
                except (TypeError, ValueError):
                    raise ValidationError("Choose a valid date.")
            if editing:
                edit_stock_entry(
                    company,
                    request.user,
                    editing.pk,
                    uuid.UUID(token),
                    int(request.POST.get("version", "-1")),
                    rows,
                    request.POST.get("sale_type", editing.sale_type),
                    occurred_at,
                )
            else:
                post_entry(
                    company,
                    request.user,
                    kind,
                    entry_date,
                    "",
                    uuid.UUID(token),
                    rows,
                    request.POST.get("sale_type", "counter"),
                    occurred_at,
                )
            messages.success(request, "Saved.")
            return redirect("stock_entries", kind=kind)
        except (
            ValueError,
            InvalidOperation,
            KeyError,
            Item.DoesNotExist,
            ValidationError,
        ) as exc:
            messages.error(
                request,
                "; ".join(exc.messages)
                if isinstance(exc, ValidationError)
                else "Check the date, items and quantities.",
            )
    token = str(uuid.uuid4())
    request.session["stock_tokens"] = (tokens + [token])[-30:]
    available = list(
        Item.objects.filter(company=company).filter(
            Q(active=True)
            | Q(
                pk__in=[line.item_id for line in editing.lines.all()] if editing else []
            )
        )
    )
    names = {str(item.pk): item.name for item in available}
    initial_rows = (
        [
            {"id": pk, "name": names.get(pk, ""), "quantity": quantity}
            for pk, quantity in zip(
                request.POST.getlist("item"), request.POST.getlist("quantity")
            )
        ]
        if request.method == "POST"
        else [
            {
                "id": str(line.item_id),
                "name": line.item.name,
                "quantity": format(line.quantity, "f").rstrip("0").rstrip(".")
                if "." in format(line.quantity, "f")
                else str(line.quantity),
            }
            for line in editing.lines.all()
        ]
        if editing
        else []
    )
    return page(
        request,
        "entries",
        kind=kind,
        can_add=f"{kind}_add" in request.member.allowed_features,
        can_edit=f"{kind}_edit" in request.member.allowed_features,
        can_delete=f"{kind}_delete" in request.member.allowed_features,
        editing=editing,
        title=dict(Entry.KINDS)[kind],
        token=token,
        today=editing.date if editing else timezone.localdate(),
        initial_rows=initial_rows,
        sale_types=Entry.SALE_TYPES,
        selected_sale_type=(
            request.POST.get("sale_type", editing.sale_type if editing else "counter")
            if kind == "sale" else ""
        ),
        entry_date_value=(
            request.POST.get("date")
            or (editing.date.isoformat() if editing else timezone.localdate().isoformat())
        ),
        current_date=timezone.localdate().isoformat(),
        hidden_datetime=(
            request.POST.get("entry_datetime")
            or timezone.localtime(editing.occurred_at).strftime("%Y-%m-%dT%H:%M")
            if editing
            else request.POST.get("entry_datetime")
            or timezone.localtime().strftime("%Y-%m-%dT%H:%M")
        ),
        items=available,
        entries=Paginator(
            Entry.objects.filter(
                company=company, kind=kind,
                **({} if request.GET.get("deleted") == "1" else {"reversed_at__isnull": True}),
            ).prefetch_related(
                "lines__item", "reversed_by"
            ),
            25,
        ).get_page(request.GET.get("page")),
        show_deleted=request.GET.get("deleted") == "1",
    )


@staff_access()
def delete_entry(request, pk):
    if not any(f"{kind}_delete" in request.member.allowed_features for kind, _ in Entry.KINDS):
        raise PermissionDenied
    entry = get_object_or_404(Entry, pk=pk, company=request.member.company)
    if f"{entry.kind}_delete" not in request.member.allowed_features:
        raise PermissionDenied
    if request.method == "POST":
        try:
            reverse_entry(
                request.member.company, request.user, pk, "Deleted by user confirmation"
            )
            messages.success(request, "Entry deleted by reversal. Stock recalculated.")
            return redirect("stock_entries", kind=entry.kind)
        except ValidationError as exc:
            messages.error(request, "; ".join(exc.messages))
    return page(request, "delete", entry=entry)


@staff_access()
@require_POST
def download_backup(request):
    if "backups_download" not in request.member.allowed_features:
        raise PermissionDenied
    temporary = tempfile.TemporaryDirectory(prefix="evergreen-backup-")
    path = Path(temporary.name) / "evergreen-backup.zip"
    try:
        call_command("backup_shop", output=str(path), verbosity=0)
        call_command("verify_backup", str(path), verbosity=0)
        response = FileResponse(path.open("rb"), as_attachment=True,
                                filename=f"evergreen-backup-{timezone.localdate().isoformat()}.zip",
                                content_type="application/zip")
        response._resource_closers.append(temporary.cleanup)
        response["Cache-Control"] = "no-store, private"
        return response
    except (CommandError, OSError):
        temporary.cleanup()
        messages.error(request, "Backup could not be created or verified. Please try again or contact support.")
        return redirect("stock_users")


def _restore_directory():
    return Path(getattr(settings, "EVERGREEN_RESTORE_DIRECTORY", "/var/lib/evergreen/restore"))


@staff_access()
def import_backup(request):
    if not request.user.is_superuser:
        raise PermissionDenied
    directory = _restore_directory()
    if request.method == "POST":
        uploaded = request.FILES.get("backup")
        if not uploaded or uploaded.size > 256 * 1024 * 1024:
            messages.error(request, "Choose a backup ZIP smaller than 256 MB.")
            return redirect("import_backup")
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        token = secrets.token_hex(16)
        archive = directory / (token + ".zip")
        try:
            with archive.open("xb") as output:
                for chunk in uploaded.chunks():
                    output.write(chunk)
            manifest = verify_backup_archive(str(archive))
            if manifest["database"] != "database.dump":
                raise CommandError("Only PostgreSQL Evergreen backups can be imported here.")
            request.session["restore_backup_token"] = token
            return page(request, "import_backup", preview=True, created=manifest.get("created_at_utc", "Unknown"))
        except (CommandError, OSError, zipfile.BadZipFile):
            archive.unlink(missing_ok=True)
            messages.error(request, "This backup could not be verified. Choose a valid Evergreen PostgreSQL backup.")
            return redirect("import_backup")
    status_path = directory / "status.json"
    try:
        status = json.loads(status_path.read_text()) if status_path.exists() else None
    except (OSError, ValueError):
        status = None
    return page(request, "import_backup", status=status)


@staff_access()
@require_POST
def confirm_backup_import(request):
    if not request.user.is_superuser:
        raise PermissionDenied
    if request.POST.get("confirm") != "yes":
        messages.error(request, "Confirm that the current data will be replaced.")
        return redirect("import_backup")
    token = request.session.get("restore_backup_token", "")
    if len(token) != 32 or any(c not in "0123456789abcdef" for c in token):
        messages.error(request, "Please verify the backup again.")
        return redirect("import_backup")
    directory = _restore_directory()
    archive = directory / (token + ".zip")
    if not archive.is_file():
        messages.error(request, "The verified backup is no longer available.")
        return redirect("import_backup")
    trigger = directory / "pending.json"
    try:
        # Create a separate atomic lock so only one import is queued at a time.
        lock_fd = os.open(directory / "import.lock", os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(lock_fd)
        temporary = directory / (token + ".pending")
        temporary.write_text(json.dumps({"token": token}))
        temporary.replace(trigger)
    except FileExistsError:
        messages.error(request, "Another import is already in progress.")
        return redirect("import_backup")
    except OSError:
        (directory / "import.lock").unlink(missing_ok=True)
        messages.error(request, "Could not start the import.")
        return redirect("import_backup")
    request.session.pop("restore_backup_token", None)
    return page(request, "import_backup", queued=True)


@staff_access()
def receipt(request, pk):
    entry = get_object_or_404(
        Entry.objects.prefetch_related("lines__item"),
        pk=pk,
        company=request.member.company,
    )
    if not request.member.can_access(entry.kind):
        raise PermissionDenied
    return page(request, "receipt", entry=entry)


@staff_access(["admin"])
def users(request):
    member = (
        get_object_or_404(
            Membership, pk=request.GET["edit"], company=request.member.company
        )
        if request.GET.get("edit")
        else None
    )
    if member and member.user.is_superuser and not request.user.is_superuser:
        raise PermissionDenied
    initial = (
        {
            "username": member.user.username,
            "role": member.role,
            "active": member.user.is_active,
            "features": member.allowed_features,
        }
        if member
        else {"features": ["reports_view", "reports_download"]}
    )
    form = UserForm(request.POST or None, initial=initial, target_user=member.user if member else None)
    if request.method == "POST" and form.is_valid():
        try:
            with transaction.atomic():
                Company.objects.select_for_update().get(pk=request.member.company_id)
                data = form.cleaned_data
                if (
                    member
                    and member.user_id == request.user.pk
                    and (data["role"] != "admin" or not data["active"])
                ):
                    raise ValidationError(
                        "You cannot remove your own administrator access."
                    )
                if not member and not data["temporary_password"]:
                    raise ValidationError(
                        "Enter a password for the new user."
                    )
                user = member.user if member else get_user_model()()
                user.username = data["username"]
                user.is_active = data["active"]
                if data["temporary_password"]:
                    user.set_password(data["temporary_password"])
                user.save()
                obj = member or Membership(company=request.member.company, user=user)
                obj.role = data["role"]
                obj.features = None if user.is_superuser else data["features"]
                obj.must_change_password = False
                obj.save()
            messages.success(request, "User saved.")
            return redirect("stock_users")
        except (IntegrityError, ValidationError) as exc:
            form.add_error(
                None,
                "Username is already taken."
                if isinstance(exc, IntegrityError)
                else exc,
            )
    return page(
        request,
        "users",
        form=form,
        role_presets={role: Membership.default_features(role) for role, _ in Membership.ROLES},
        users=Membership.objects.filter(company=request.member.company).select_related(
            "user"
        ),
    )


@staff_access(["admin"])
def delete_user(request, pk):
    member = get_object_or_404(
        Membership.objects.select_related("user"),
        pk=pk, company=request.member.company,
    )
    if member.user_id == request.user.pk or member.user.is_superuser:
        raise PermissionDenied("You cannot delete your own account or the owner account.")
    if request.method == "POST":
        with transaction.atomic():
            Company.objects.select_for_update().get(pk=request.member.company_id)
            member = get_object_or_404(
                Membership.objects.select_related("user"),
                pk=pk, company=request.member.company,
            )
            if member.user_id == request.user.pk or member.user.is_superuser:
                raise PermissionDenied
            member.user.is_active = False
            member.user.save(update_fields=["is_active"])
            member.delete()
        messages.success(request, "User deleted. Sign-in is disabled; stock history is preserved.")
        return redirect("stock_users")
    return page(request, "delete_user", member=member)


@staff_access()
def report(request):
    is_download = request.GET.get("format") == "csv"
    if not request.member.can_reports or (is_download and "reports_download" not in request.member.allowed_features):
        raise PermissionDenied
    if not is_download and "reports_view" not in request.member.allowed_features:
        return page(request, "report_download", today=timezone.localdate(), sale_types=Entry.SALE_TYPES)
    today = timezone.localdate()
    start = end = today
    try:
        start = date.fromisoformat(
            request.GET.get("start") or request.GET.get("date") or today.isoformat()
        )
        end = date.fromisoformat(
            request.GET.get("end") or request.GET.get("date") or start.isoformat()
        )
        if end < start:
            raise ValueError
    except ValueError:
        start = end = today
        messages.error(
            request, "Choose valid From and To dates. To must be on or after From."
        )
    selected_categories = list(
        dict.fromkeys(filter(None, request.GET.getlist("category")))
    )
    category = selected_categories[0] if selected_categories else ""
    sale_type = request.GET.get("sale_type", "")
    if sale_type and sale_type not in dict(Entry.SALE_TYPES):
        sale_type = ""
        messages.error(request, "Choose an available sale type.")
    items = Item.objects.filter(company=request.member.company)
    categories = list(
        ItemCategory.objects.filter(
            company=request.member.company, active=True
        ).values_list("name", flat=True)
    )
    if any(value not in categories for value in selected_categories):
        messages.error(request, "Choose an available category.")
    selected_categories = [value for value in selected_categories if value in categories]
    category = selected_categories[0] if selected_categories else ""
    if selected_categories:
        items = items.filter(category__in=selected_categories)
    filter_items = list(items.order_by("name"))
    requested_items = list(dict.fromkeys(filter(None, request.GET.getlist("item"))))
    available_ids = {str(item.pk) for item in filter_items}
    selected_items = [value for value in requested_items if value in available_ids]
    if len(selected_items) != len(requested_items):
        messages.error(request, "Choose an item in the selected categories.")
    selected_item = selected_items[0] if selected_items else ""
    if selected_items:
        items = items.filter(pk__in=selected_items)
    show_dates = bool(selected_categories or selected_items)
    item_list = list(items)
    movements = list(
        Line.objects.filter(
            item__in=item_list, entry__reversed_at__isnull=True, entry__date__lte=end
        ).select_related("entry", "item")
    )
    balances = {item.pk: Decimal("0") for item in item_list}
    daily = {}
    sales_by_type = {}
    activity_times = {}
    for line in movements:
        delta = -line.quantity if line.entry.kind == "sale" else line.quantity
        if line.entry.date < start:
            balances[line.item_id] += delta
        else:
            key = (line.entry.date, line.item_id, line.entry.kind)
            daily[key] = daily.get(key, Decimal("0")) + line.quantity
            if (
                line.entry.kind != "sale"
                or not sale_type
                or line.entry.sale_type == sale_type
            ):
                activity_key = (line.entry.date, line.item_id)
                time = timezone.localtime(line.entry.occurred_at).strftime("%H:%M")
                activity_times.setdefault(activity_key, set()).add(time)
            if line.entry.kind == "sale":
                sale_key = (line.entry.date, line.item_id, line.entry.sale_type)
                sales_by_type[sale_key] = sales_by_type.get(sale_key, Decimal("0")) + line.quantity
    rows = []
    period_opening = sum(balances.values(), Decimal(0)) + sum(
        (quantity for (_, _, kind), quantity in daily.items() if kind == "opening"),
        Decimal(0),
    )
    day = start
    while day <= end:
        for item in item_list:
            added = daily.get((day, item.pk, "opening"), Decimal("0"))
            purchased = daily.get((day, item.pk, "purchase"), Decimal("0"))
            sold = (
                sales_by_type.get((day, item.pk, sale_type), Decimal("0"))
                if sale_type
                else daily.get((day, item.pk, "sale"), Decimal("0"))
            )
            opening = balances[item.pk] + added
            total = opening + purchased
            closing = total - sold
            rows.append(
                [
                    day,
                    item.name,
                    opening,
                    purchased,
                    total,
                    sold,
                    closing,
                    ", ".join(sorted(activity_times.get((day, item.pk), set()))),
                ]
            )
            balances[item.pk] = closing
        if day == end:
            break
        day += timedelta(days=1)
    headers = [
        "Category",
        "Item",
        "Opening stock",
        "Purchase",
        "Total",
        f"Sale ({dict(Entry.SALE_TYPES)[sale_type]})" if sale_type else "Sale",
        "Closing stock",
        "Activity times",
    ]
    purchases = sum((row[3] for row in rows), Decimal(0))
    sales = sum((row[5] for row in rows), Decimal(0))
    totals = [
        period_opening,
        purchases,
        period_opening + purchases,
        sales,
        sum(balances.values(), Decimal(0)),
    ]
    item_categories = {item.name: item.category for item in item_list}
    item_ids_by_name = {item.name: item.pk for item in item_list}
    rows_by_item = {}
    later_opening_by_item = {}
    for (entry_date, item_id, kind), quantity in daily.items():
        if kind == "opening" and entry_date > start:
            later_opening_by_item[item_id] = (
                later_opening_by_item.get(item_id, Decimal(0)) + quantity
            )
    for row in rows:
        rows_by_item.setdefault(row[1], []).append(row)
    display_rows = []
    for item_name, item_rows in rows_by_item.items():
        item_id = item_ids_by_name[item_name]
        opening = item_rows[0][2] + later_opening_by_item.get(item_id, Decimal(0))
        purchased = sum((row[3] for row in item_rows), Decimal(0))
        sold = sum((row[5] for row in item_rows), Decimal(0))
        display_rows.append(
            {
                "category": item_categories[item_name],
                "item": item_name,
                "values": [
                    opening,
                    purchased,
                    opening + purchased,
                    sold,
                    item_rows[-1][6],
                ],
                "activity_times": "",
            }
        )
    display_rows.sort(
        key=lambda row: (row["category"].casefold(), row["item"].casefold())
    )
    if show_dates:
        headers.insert(0, "Date")
        display_rows = [
            {
                "date": row[0],
                "category": item_categories[row[1]],
                "item": row[1],
                "values": row[2:7],
                "activity_times": row[7],
            }
            for row in rows
        ]
        display_rows.sort(
            key=lambda row: (row["date"], row["category"].casefold(), row["item"].casefold())
        )
    if request.GET.get("format") == "csv":
        response = HttpResponse(content_type="text/csv; charset=utf-8")
        response["Content-Disposition"] = 'attachment; filename="stock-report.csv"'
        response.write("\ufeff")
        writer = csv.writer(response)
        writer.writerow(headers[:-1])
        for row in display_rows:
            values = ([row["date"]] if show_dates else []) + [
                row["category"],
                row["item"],
                *row["values"],
            ]
            writer.writerow(
                [
                    "'" + value
                    if isinstance(value, str)
                    and value.lstrip().startswith(("=", "+", "-", "@"))
                    else value
                    for value in values
                ]
            )
        writer.writerow(([""] if show_dates else []) + ["", "Grand total", *totals])
        return response
    return page(
        request,
        "report",
        rows=rows,
        display_rows=display_rows,
        headers=headers,
        start=start,
        end=end,
        categories=categories,
        category=category,
        filter_items=filter_items,
        selected_item=selected_item,
        selected_items=selected_items,
        selected_categories=selected_categories,
        show_dates=show_dates,
        total_label_columns=3 if show_dates else 2,
        sale_types=Entry.SALE_TYPES,
        sale_type=sale_type,
        sale_type_filter_active=bool(sale_type),
        totals=totals,
    )
