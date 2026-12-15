"""Management workspace for per-Scheme Sub-Branches / physical offices."""

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.shortcuts import get_object_or_404, redirect, render

from config.permissions import can_view_scheme, is_read_only_user, user_has_role
from members.models import Policy
from schemes.models import Scheme, SchemeSubBranch


def _can_edit_sub_branches(user):
    if is_read_only_user(user):
        return False
    return user.is_superuser or user_has_role(
        user, 'Administrator', 'Branch Owner', 'Scheme Manager'
    )


@login_required
def scheme_sub_branches_view(request, scheme_id):
    """Create, rename, toggle, delete, and sync SchemeSubBranch entries for a scheme."""
    scheme = get_object_or_404(Scheme.objects.select_related('branch'), pk=scheme_id)
    if not can_view_scheme(request.user, scheme):
        raise PermissionDenied("You do not have permission to view sub-branches for this scheme.")

    can_edit = _can_edit_sub_branches(request.user)

    if request.method == 'POST':
        if not can_edit:
            raise PermissionDenied("You do not have permission to manage sub-branches for this scheme.")

        action = (request.POST.get('action') or '').strip()

        if action == 'create':
            name = (request.POST.get('name') or '').strip()[:120]
            code = (request.POST.get('code') or '').strip()[:30]
            city = (request.POST.get('city') or '').strip()[:100]
            phone = (request.POST.get('phone') or '').strip()[:25]
            if not name:
                messages.error(request, "Sub-branch name is required.")
            elif SchemeSubBranch.objects.filter(scheme=scheme, name__iexact=name).exists():
                messages.warning(request, f"Sub-branch '{name}' already exists under {scheme.name}.")
            else:
                SchemeSubBranch.objects.create(
                    scheme=scheme,
                    name=name,
                    code=code,
                    city=city,
                    phone=phone,
                )
                messages.success(request, f"Added sub-branch '{name}'.")

        elif action == 'update':
            sb_id = request.POST.get('sb_id')
            sb = get_object_or_404(SchemeSubBranch, pk=sb_id, scheme=scheme)
            new_name = (request.POST.get('name') or '').strip()[:120]
            new_code = (request.POST.get('code') or '').strip()[:30]
            new_city = (request.POST.get('city') or '').strip()[:100]
            new_phone = (request.POST.get('phone') or '').strip()[:25]
            if not new_name:
                messages.error(request, "Sub-branch name cannot be blank.")
            elif SchemeSubBranch.objects.filter(scheme=scheme, name__iexact=new_name).exclude(pk=sb.pk).exists():
                messages.error(request, f"Another sub-branch named '{new_name}' already exists under {scheme.name}.")
            else:
                old_name = sb.name
                sb.name = new_name
                sb.code = new_code
                sb.city = new_city
                sb.phone = new_phone
                sb.save()
                if old_name != new_name:
                    updated = Policy.objects.filter(
                        scheme=scheme, member_branch__iexact=old_name
                    ).update(member_branch=new_name)
                    messages.success(
                        request,
                        f"Renamed '{old_name}' to '{new_name}' and updated {updated} policy record(s).",
                    )
                else:
                    messages.success(request, f"Updated sub-branch '{new_name}'.")

        elif action == 'toggle':
            sb = get_object_or_404(SchemeSubBranch, pk=request.POST.get('sb_id'), scheme=scheme)
            sb.is_active = not sb.is_active
            sb.save(update_fields=['is_active'])
            state_label = 'activated' if sb.is_active else 'deactivated'
            messages.success(request, f"Sub-branch '{sb.name}' {state_label}.")

        elif action == 'delete':
            sb = get_object_or_404(SchemeSubBranch, pk=request.POST.get('sb_id'), scheme=scheme)
            sb_name = sb.name
            sb.delete()
            messages.success(request, f"Deleted sub-branch '{sb_name}'. Existing policies keep their saved label.")

        elif action == 'sync_from_policies':
            existing_lower = {
                n.lower()
                for n in SchemeSubBranch.objects.filter(scheme=scheme).values_list('name', flat=True)
            }
            policy_labels = (
                Policy.objects.filter(scheme=scheme)
                .exclude(member_branch='')
                .values_list('member_branch', flat=True)
                .distinct()
            )
            added = 0
            for raw_label in policy_labels:
                clean = (raw_label or '').strip()[:120]
                if not clean or clean.lower() in existing_lower:
                    continue
                SchemeSubBranch.objects.create(scheme=scheme, name=clean)
                existing_lower.add(clean.lower())
                added += 1
            if added:
                messages.success(request, f"Synced {added} sub-branch(es) from imported policies.")
            else:
                messages.info(request, "All policy sub-branch labels are already listed.")

        return redirect('schemes:sub_branches', scheme_id=scheme.pk)

    sub_branches = list(SchemeSubBranch.objects.filter(scheme=scheme).order_by('name'))
    existing_names_lower = {sb.name.lower() for sb in sub_branches}
    policy_counts = {}
    unlisted_policy_branches = []

    raw_policy_branches = list(
        Policy.objects.filter(scheme=scheme)
        .exclude(member_branch='')
        .values_list('member_branch', flat=True)
    )
    for label in raw_policy_branches:
        clean = (label or '').strip()
        if not clean:
            continue
        key = clean.lower()
        policy_counts[key] = policy_counts.get(key, 0) + 1
        if key not in existing_names_lower and clean not in unlisted_policy_branches:
            unlisted_policy_branches.append(clean)

    for sb in sub_branches:
        sb.policy_count = policy_counts.get(sb.name.lower(), 0)

    return render(request, 'schemes/sub_branches.html', {
        'scheme': scheme,
        'sub_branches': sub_branches,
        'unlisted_policy_branches': sorted(unlisted_policy_branches, key=str.lower),
        'can_edit': can_edit,
    })
