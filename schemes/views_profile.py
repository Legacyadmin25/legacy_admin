"""Self-service Scheme Profile & Branding workspace for Scheme Managers and Admins."""

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.shortcuts import get_object_or_404, redirect, render

from config.permissions import (
    can_view_scheme,
    get_user_accessible_schemes,
    is_read_only_user,
    user_has_role,
)
from schemes.forms import SchemeProfileForm
from schemes.models import Scheme


def _can_edit_scheme_profile(user):
    if is_read_only_user(user):
        return False
    return user.is_superuser or user_has_role(
        user, 'Administrator', 'Branch Owner', 'Scheme Manager'
    )


@login_required
def my_scheme_profile_redirect(request):
    """Redirect directly to the logged-in user's primary accessible Scheme Profile."""
    if not (_can_edit_scheme_profile(request.user) or is_read_only_user(request.user)):
        raise PermissionDenied("You do not have permission to view scheme profiles.")

    schemes = get_user_accessible_schemes(request.user).order_by('name')
    scheme = schemes.first()
    if not scheme:
        messages.warning(request, "No scheme is currently assigned to your account.")
        return redirect('dashboard:index')
    return redirect('schemes:scheme_profile', scheme_id=scheme.pk)


@login_required
def scheme_profile_view(request, scheme_id):
    """Allow authorized users to view and update a scheme's logo, contact info, address, and terms."""
    scheme = get_object_or_404(Scheme.objects.select_related('branch', 'bank'), pk=scheme_id)
    if not can_view_scheme(request.user, scheme):
        raise PermissionDenied("You do not have permission to access this scheme's profile.")

    can_edit = _can_edit_scheme_profile(request.user)
    accessible_schemes = get_user_accessible_schemes(request.user).order_by('name')

    if request.method == 'POST':
        if not can_edit:
            raise PermissionDenied("You do not have permission to update this scheme's profile.")

        form = SchemeProfileForm(request.POST, request.FILES, instance=scheme)
        if form.is_valid():
            remove_logo = request.POST.get('remove_logo') == '1' and not request.FILES.get('logo')
            updated = form.save(commit=False)
            if remove_logo and updated.logo:
                updated.logo.delete(save=False)
                updated.logo = None
            updated.save()
            messages.success(request, f"Updated profile & branding details for {scheme.name}.")
            return redirect('schemes:scheme_profile', scheme_id=scheme.pk)
        messages.error(request, "Please correct the highlighted errors before saving.")
    else:
        form = SchemeProfileForm(instance=scheme)

    return render(request, 'schemes/scheme_profile.html', {
        'scheme': scheme,
        'form': form,
        'can_edit': can_edit,
        'accessible_schemes': accessible_schemes,
    })
