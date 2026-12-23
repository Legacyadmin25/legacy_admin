"""Role-scoped Training Videos (YouTube Academy) view and Admin link manager."""

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.shortcuts import redirect, render

from config.permissions import user_has_role
from settings_app.models import TrainingVideo


DEFAULT_TRAINING_VIDEOS = [
    {
        'slug': 'scheme-manager-full-tour',
        'title': '1. Scheme Manager Full Tour, Scheme Profile & Logo Setup',
        'description': (
            'Step-by-step walkthrough of the Scheme Dashboard, updating your Scheme Profile & uploading your '
            'funeral parlour logo (used on policy documents & online signup links), searching policies, '
            'and managing Personal, Address, Dependents, Beneficiaries, Notes & SMS tabs.'
        ),
        'audience': 'scheme',
        'duration_label': '~4–5 min',
        'sort_order': 10,
        'chapters': (
            '0:00 Logging in & Scheme Dashboard overview\n'
            '0:45 Updating Scheme Profile, contact details & uploading your Logo\n'
            '1:45 Searching & opening a member policy\n'
            '2:35 Managing Dependents, Spouse rules & Beneficiaries\n'
            '3:30 Policy Notes & sending SMS / Policy Documents'
        ),
    },
    {
        'slug': 'capture-new-policy-steps-1-to-9',
        'title': '2. Capturing a New Policy (Steps 1–9) & Policy Certificate PDF',
        'description': (
            'Complete, unhurried guide to capturing a new policy from start to finish: personal details, '
            'choosing the right age-band plan, Spouse rules, adding Children & Extended Family (including '
            'automatic 7th-child overflow pricing), 100% Beneficiaries, and downloading the Policy Certificate PDF.'
        ),
        'audience': 'all',
        'duration_label': '~5 min',
        'sort_order': 20,
        'chapters': (
            '0:00 Step 1 — Main Member ID auto-fill & contact details\n'
            '1:05 Step 2 — Choosing a Plan (age bands, cover & Lives Covered)\n'
            '1:55 Step 3 — Adding a Spouse (and when Spouse is skipped)\n'
            '2:40 Step 4 — Children (up to 6 included) & Extended Family rates\n'
            '3:45 Steps 5–9 — Beneficiaries (100%), Payment & Policy Certificate PDF'
        ),
    },
    {
        'slug': 'agent-enrollment-links-and-diy',
        'title': '3. Agent Online Enrollment Links & WhatsApp Signups',
        'description': (
            'How to set up agents, copy and share your branded online enrollment link on WhatsApp, '
            'and what your clients see when completing a self-service online application.'
        ),
        'audience': 'agent',
        'duration_label': '~3–4 min',
        'sort_order': 30,
        'chapters': (
            '0:00 Finding & creating Agents\n'
            '0:50 Copying & sharing your branded WhatsApp enrollment link\n'
            '1:45 Client online signup walkthrough (mobile-friendly)\n'
            '2:50 Reviewing completed applications in Legacy Core'
        ),
    },
    {
        'slug': 'payments-lapses-and-claims',
        'title': '4. Payments, Arrears / Lapses & Funeral Claims',
        'description': (
            'How to record member payments, check payment history and grace/lapsed policies, '
            'and log or review funeral claims step by step.'
        ),
        'audience': 'scheme',
        'duration_label': '~4 min',
        'sort_order': 40,
        'chapters': (
            '0:00 Recording a payment & viewing Payment History\n'
            '1:15 Checking Grace, Waiting & Lapsed policies\n'
            '2:15 Logging a new Funeral Claim\n'
            '3:10 Tracking Claim approval & payout status'
        ),
    },
    {
        'slug': 'retail-pricing-and-selling-rates',
        'title': '5. My Retail Pricing — Setting Your Client Selling Rates',
        'description': (
            'How to set and update your parlour’s Retail Selling Price. Remember: your Retail Selling Price '
            'is the exact monthly rate your client pays and the rate printed on their Policy Document, '
            'while Wholesale is your scheme cost.'
        ),
        'audience': 'scheme',
        'duration_label': '~3–4 min',
        'sort_order': 50,
        'chapters': (
            '0:00 Opening My Retail Pricing\n'
            '0:45 Wholesale Cost vs. Retail Selling Price (shown on Policy Document)\n'
            '1:40 Updating your selling price or submitting a markup request\n'
            '2:40 Note on Bespoke Service Plans (completed via Excel template & imported by HQ)'
        ),
    },
    {
        'slug': 'bespoke-products-template-guide',
        'title': '6. Bespoke Service Plans — Completing the Excel Template',
        'description': (
            'How to fill in the Bespoke Products Excel template sent to your scheme so Legacy Core HQ '
            'can import your custom service plans cleanly into your account.'
        ),
        'audience': 'scheme',
        'duration_label': '~4 min',
        'sort_order': 60,
        'chapters': (
            '0:00 Overview of the Bespoke Products Excel template\n'
            '1:10 Mapping your bespoke plan to a Master Code\n'
            '2:25 Filling in Cover Amount, Retail Selling Price & Service Benefits\n'
            '3:20 Sending the completed template back to HQ for import'
        ),
    },
    {
        'slug': 'branch-ai-importer-and-catalog',
        'title': '7. Branch & Admin — AI Branch Importer & Central Plan Catalog',
        'description': (
            'For Branch Owners and Administrators: using the Central Plan Catalog (Clientele & RMA3), '
            'uploading scheme spreadsheets in the AI Branch Importer, running Auto-Clean & Re-Match, '
            'and handling automatic R50,000 two-policy splits.'
        ),
        'audience': 'branch',
        'duration_label': '~4–5 min',
        'sort_order': 70,
        'chapters': (
            '0:00 Central Plan Catalog overview (Clientele & RMA3)\n'
            '1:10 Uploading a scheme Excel schedule in AI Branch Importer\n'
            '2:15 Using Auto-Clean & Re-Match (age bands, covers & R50k splits)\n'
            '3:30 Committing clean rows to the target scheme'
        ),
    },
]


def _ensure_default_training_videos():
    for item in DEFAULT_TRAINING_VIDEOS:
        TrainingVideo.objects.get_or_create(
            slug=item['slug'],
            defaults={
                'title': item['title'],
                'description': item['description'],
                'audience': item['audience'],
                'duration_label': item['duration_label'],
                'chapters': item['chapters'],
                'sort_order': item['sort_order'],
                'is_active': True,
            },
        )


def _allowed_audiences_for_user(user):
    if user.is_superuser or user_has_role(user, 'Administrator'):
        return ['all', 'scheme', 'agent', 'branch', 'admin']
    if user_has_role(user, 'Branch Owner'):
        return ['all', 'scheme', 'agent', 'branch']
    if user_has_role(user, 'Scheme Manager', 'Finance Officer', 'Compliance Auditor', 'Claims Officer'):
        return ['all', 'scheme', 'agent']
    return ['all', 'agent']


@login_required
def training_videos_view(request):
    _ensure_default_training_videos()

    can_manage = request.user.is_superuser or user_has_role(request.user, 'Administrator')

    if request.method == 'POST' and can_manage:
        updated = 0
        for video in TrainingVideo.objects.all():
            field_name = f'youtube_url_{video.pk}'
            if field_name in request.POST:
                new_url = (request.POST.get(field_name) or '').strip()
                if new_url != (video.youtube_url or ''):
                    video.youtube_url = new_url
                    video.save(update_fields=['youtube_url', 'updated_at'])
                    updated += 1
        if updated:
            messages.success(request, f'Saved {updated} YouTube training video link(s).')
        else:
            messages.info(request, 'No YouTube links changed.')
        return redirect('dashboard:training_videos')

    allowed = _allowed_audiences_for_user(request.user)
    videos = list(TrainingVideo.objects.filter(is_active=True, audience__in=allowed))

    return render(request, 'dashboard/training_videos.html', {
        'videos': videos,
        'can_manage_training': can_manage,
    })
