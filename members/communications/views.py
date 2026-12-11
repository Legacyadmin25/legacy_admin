from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.shortcuts import redirect, render

from .forms import SmsForm
from .models import SMSLog
from .sms_sender import send_bulksms


@login_required
def sms_sending(request):
    form = SmsForm(request.POST or None)

    if request.method == 'POST' and form.is_valid():
        cellphone = form.cleaned_data['cellphone']
        message = form.cleaned_data['message']
        sms_log = send_bulksms(cellphone, message)
        sms_log.sent_by = request.user
        sms_log.save(update_fields=['sent_by'])

        if sms_log.status in ('SENT', 'TEST'):
            label = 'logged in test mode' if sms_log.status == 'TEST' else 'sent'
            messages.success(request, f"SMS {label} to {sms_log.phone_number}.")
        else:
            messages.error(request, f"SMS failed to {sms_log.phone_number}: {sms_log.detail}")
        return redirect('communications:sms_sending')

    recent_logs = SMSLog.objects.select_related('policy', 'sent_by')[:20]
    return render(request, 'communications/sms_sending.html', {
        'form': form,
        'recent_logs': recent_logs,
    })
