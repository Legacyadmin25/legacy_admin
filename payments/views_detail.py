"""
Payment detail, reversal, update, delete, and PDF/email receipt views.
"""
import logging

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.auth.mixins import UserPassesTestMixin
from django.core.exceptions import PermissionDenied
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_http_methods
from django.views.generic import DeleteView, UpdateView

from config.permissions import filter_by_user_scope, is_read_only_user, user_has_role
from members.models import Policy

from .forms import PaymentForm
from .models import Payment
from .utils.policy_utils import update_policy_status
from .utils.receipt_generator import (
    generate_payment_receipt_pdf,
    get_or_create_payment_receipt,
    send_receipt_email,
)

logger = logging.getLogger(__name__)


def _get_scoped_payment_or_403(request, pk):
    payment = get_object_or_404(
        Payment.objects.select_related('member', 'policy', 'policy__scheme', 'policy__scheme__branch', 'policy__plan'),
        pk=pk,
    )
    if request.user.is_superuser or user_has_role(request.user, 'Administrator', 'Finance Officer', 'Compliance Auditor'):
        return payment
    if payment.policy_id:
        if not filter_by_user_scope(Policy.objects.filter(pk=payment.policy_id), request.user, Policy).exists():
            raise PermissionDenied('You do not have permission to access this payment.')
    return payment


def _can_reverse_payment(user):
    if user.is_superuser:
        return True
    if is_read_only_user(user):
        return False
    return user_has_role(user, 'Administrator', 'Finance Officer', 'Branch Owner')


def _can_manage_receipts(user):
    if user.is_superuser:
        return True
    if is_read_only_user(user):
        return False
    return user_has_role(user, 'Administrator', 'Finance Officer', 'Branch Owner', 'Scheme Manager', 'Internal Admin')


@login_required
def payment_detail(request, pk):
    """
    Show full payment detail, allocation ledger, receipt PDF/email actions, and reversal panel.
    """
    payment = _get_scoped_payment_or_403(request, pk)
    receipts = payment.receipts.select_related('sent_by').order_by('-created_at')
    allocations = payment.allocations.select_related('scheme', 'plan').order_by('-coverage_month')

    context = {
        'payment': payment,
        'receipts': receipts,
        'allocations': allocations,
        'can_reverse_payment': _can_reverse_payment(request.user) and payment.status != 'REVERSED',
        'can_manage_receipts': _can_manage_receipts(request.user),
        'can_edit_payment': request.user.is_superuser or user_has_role(request.user, 'Administrator', 'Finance Officer', 'Branch Owner'),
    }
    return render(request, 'payments/payment_detail.html', context)


@login_required
@require_http_methods(['POST'])
def reverse_payment(request, pk):
    """
    Reverse a completed/pending payment, mark its allocations REVERSED,
    recalculate policy lapse status, and record PolicyNote + AuditLog.
    """
    payment = _get_scoped_payment_or_403(request, pk)
    if not _can_reverse_payment(request.user):
        raise PermissionDenied('You do not have permission to reverse payments.')

    if payment.status == 'REVERSED':
        messages.info(request, f"Payment #{payment.id} has already been reversed.")
        return redirect('payments:detail', pk=payment.pk)

    reason = (request.POST.get('reversal_reason') or '').strip()
    if not reason:
        messages.error(request, 'Please provide a reason for reversing this payment.')
        return redirect('payments:detail', pk=payment.pk)

    payment.reverse(user=request.user, reason=reason)
    if payment.policy:
        update_policy_status(payment.policy)

    messages.warning(
        request,
        f"Payment #{payment.id} (R{payment.amount:.2f}) has been reversed and removed from active allocations.",
    )
    return redirect('payments:detail', pk=payment.pk)


@login_required
def download_receipt_pdf(request, pk):
    """
    Generate (or retrieve) the PaymentReceipt PDF and return it as a PDF download.
    """
    payment = _get_scoped_payment_or_403(request, pk)
    receipt = get_or_create_payment_receipt(payment, user=request.user, refresh_pdf=True)

    if receipt and receipt.pdf_file:
        receipt.pdf_file.open('rb')
        pdf_bytes = receipt.pdf_file.read()
        receipt.pdf_file.close()
        if receipt.status == 'GENERATED':
            receipt.status = 'DOWNLOADED'
            receipt.save(update_fields=['status'])
        filename = f"Receipt_{receipt.receipt_number}.pdf"
    else:
        pdf_file = generate_payment_receipt_pdf(payment)
        pdf_bytes = pdf_file.read()
        filename = f"Receipt_Payment_{payment.id}.pdf"

    inline = (request.GET.get('inline') or '').strip().lower() in ('1', 'true', 'yes')
    disposition = 'inline' if inline else 'attachment'
    resp = HttpResponse(pdf_bytes, content_type='application/pdf')
    resp['Content-Disposition'] = f'{disposition}; filename="{filename}"'
    return resp


@login_required
@require_http_methods(['POST'])
def email_receipt_pdf(request, pk):
    """
    Generate (or reuse) a PaymentReceipt PDF and email it to the member or entered email address.
    """
    payment = _get_scoped_payment_or_403(request, pk)
    if not _can_manage_receipts(request.user):
        raise PermissionDenied('You do not have permission to email payment receipts.')

    next_url = (request.POST.get('next') or '').strip()
    if next_url and url_has_allowed_host_and_scheme(
        next_url,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        redirect_target = next_url
    else:
        redirect_target = reverse('payments:detail', kwargs={'pk': payment.pk})

    recipient_email = (request.POST.get('email') or payment.member.email or '').strip()
    if not recipient_email:
        messages.error(request, 'Please provide a recipient email address.')
        return redirect(redirect_target)

    receipt = get_or_create_payment_receipt(payment, user=request.user, refresh_pdf=True)
    if not receipt:
        messages.error(request, 'Could not generate the receipt PDF. Please check WeasyPrint configuration.')
        return redirect(redirect_target)

    sent = send_receipt_email(receipt, recipient_email, user=request.user)
    if sent:
        messages.success(request, f"Receipt {receipt.receipt_number} emailed to {recipient_email}.")
    else:
        messages.error(request, f"Failed to email receipt {receipt.receipt_number} to {recipient_email}.")
    return redirect(redirect_target)


class PaymentUpdateView(UserPassesTestMixin, UpdateView):
    """
    Update an existing payment (restricted to admins, finance officers, and branch owners).
    """
    model = Payment
    form_class = PaymentForm
    template_name = 'payments/payment_form.html'

    def test_func(self):
        return self.request.user.is_superuser or user_has_role(
            self.request.user, 'Administrator', 'Finance Officer', 'Branch Owner'
        )

    def form_valid(self, form):
        payment = form.save(commit=False)
        payment.updated_by = self.request.user
        payment.ip_address = self.request.META.get('REMOTE_ADDR')
        payment.save()

        if payment.policy:
            update_policy_status(payment.policy)

        messages.success(self.request, 'Payment updated successfully.')
        return super().form_valid(form)

    def get_success_url(self):
        return reverse('payments:detail', kwargs={'pk': self.object.pk})


class PaymentDeleteView(UserPassesTestMixin, DeleteView):
    """
    Delete a payment (restricted to superusers only).
    """
    model = Payment
    template_name = 'payments/payment_confirm_delete.html'

    def test_func(self):
        return self.request.user.is_superuser

    def delete(self, request, *args, **kwargs):
        payment = self.get_object()
        policy = payment.policy
        logger.warning(f"Payment #{payment.id} deleted by {request.user} (IP: {request.META.get('REMOTE_ADDR')})")
        response = super().delete(request, *args, **kwargs)
        if policy:
            update_policy_status(policy)
        messages.success(request, 'Payment deleted successfully.')
        return response

    def get_success_url(self):
        return reverse('payments:payment_list')
