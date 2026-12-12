"""
Utilities for managing public applications and converting to policies
"""

from datetime import date
import logging
import re

from dateutil.relativedelta import relativedelta
from django.core.mail import send_mail
from django.db import transaction
from django.template.loader import render_to_string
from django.utils import timezone

from branches.models import Bank
from members.models import Beneficiary, Dependent, Member, Policy, PolicyNote
from members.models_public_enrollment import PublicApplication
from payments.models import Payment

logger = logging.getLogger(__name__)


def extract_dob_from_id(id_number):
    if not id_number or not isinstance(id_number, str) or len(id_number) != 13 or not id_number.isdigit():
        return None
    try:
        year_prefix = '19' if int(id_number[0:2]) > 22 else '20'
        year = int(year_prefix + id_number[0:2])
        month = int(id_number[2:4])
        day = int(id_number[4:6])
        return date(year, month, day)
    except (ValueError, TypeError):
        return None


def extract_gender_from_id(id_number):
    if not id_number or not isinstance(id_number, str) or len(id_number) != 13 or not id_number.isdigit():
        return None
    try:
        gender_digits = int(id_number[6:10])
        return 'M' if gender_digits >= 5000 else 'F'
    except (ValueError, TypeError):
        return None


def generate_scheme_membership_number(scheme):
    """
    Generate the next unique scheme-prefixed membership/policy number
    (e.g. GFS00001, GFS00002), safely avoiding collisions with existing policies.
    """
    raw_prefix = ''
    if scheme:
        raw_prefix = (getattr(scheme, 'prefix', '') or '').strip().upper()
        if not raw_prefix and getattr(scheme, 'name', ''):
            raw_prefix = re.sub(r'[^A-Z0-9]', '', scheme.name.upper())[:4]
    prefix = (raw_prefix or 'POL')[:8]

    existing_qs = Policy.objects.filter(scheme=scheme) if scheme else Policy.objects.all()
    existing_nums = list(existing_qs.values_list('membership_number', 'policy_number'))

    max_seq = 0
    pattern = re.compile(rf'^{re.escape(prefix)}[-/]?0*(\d+)$', re.IGNORECASE)
    for m_num, p_num in existing_nums:
        for candidate in (m_num, p_num):
            if not candidate:
                continue
            match = pattern.match(candidate.strip())
            if match:
                max_seq = max(max_seq, int(match.group(1)))

    seq = max_seq + 1
    while True:
        candidate = f"{prefix}{seq:05d}"[:20]
        if not Policy.objects.filter(policy_number=candidate).exists() and not Policy.objects.filter(
            membership_number=candidate
        ).exists():
            return candidate
        seq += 1


def convert_application_to_policy(application, reviewed_by=None, underwriter_policy_number=''):
    """
    Convert approved PublicApplication to actual Policy.
    Creates Member record if it doesn't exist, computes start/inception/cover dates
    and waiting-period status, assigns a sequential scheme membership number,
    stores optional underwriter_policy_number, and copies spouse/children/beneficiary.

    Args:
        application: PublicApplication instance
        reviewed_by: User approving the conversion
        underwriter_policy_number: Optional policy number issued by the underwriter

    Returns:
        (success, policy_or_error_msg)
    """
    if application.status != 'approved':
        return False, "Application must be approved before conversion"

    if application.converted_policy:
        return False, "Application already converted to policy"

    try:
        with transaction.atomic():
            member_defaults = {
                'first_name': application.first_name,
                'last_name': application.last_name,
                'id_number': application.id_number or '',
                'passport_number': application.passport_number or '',
                'gender': application.gender,
                'date_of_birth': application.date_of_birth,
                'phone_number': application.phone_number,
                'email': application.email or '',
                'marital_status': application.marital_status,
                'physical_address_line_1': application.physical_address_line_1,
                'physical_address_line_2': application.physical_address_line_2,
                'physical_address_city': application.physical_address_city,
                'physical_address_postal_code': application.physical_address_postal_code,
            }

            if (application.email or '').strip():
                member, _ = Member.objects.get_or_create(
                    email=application.email.strip(),
                    defaults=member_defaults,
                )
            else:
                member = Member.objects.create(**member_defaults)

            # Compute lifecycle dates & waiting-period status (all new policies start 1st of next month)
            today = timezone.localdate()
            start_date = application.submitted_at.date() if getattr(application, 'submitted_at', None) else today
            inception_date = start_date.replace(day=1) + relativedelta(months=1)
            waiting_months = int(getattr(application.plan, 'waiting_period', 0) or 0) if application.plan else 0
            cover_date = inception_date + relativedelta(months=waiting_months)
            initial_status = 'waiting' if waiting_months > 0 else 'active'

            membership_number = generate_scheme_membership_number(application.scheme)
            uw_policy_num = (underwriter_policy_number or '').strip()

            policy = Policy.objects.create(
                member=member,
                scheme=application.scheme,
                plan=application.plan,
                policy_number=membership_number,
                membership_number=membership_number,
                base_policy_number=Policy.extract_base_policy_number(membership_number),
                underwriter_policy_number=uw_policy_num,
                start_date=start_date,
                inception_date=inception_date,
                cover_date=cover_date,
                status=initial_status,
                payment_method=application.payment_method,
                underwritten_by=(
                    application.enrollment_link.agent
                    if application.enrollment_link and application.enrollment_link.agent
                    else None
                ),
                cover_amount=application.plan.main_cover if application.plan else 0,
                premium_amount=application.plan.premium if application.plan else 0,
                is_complete=True,
                created_at=timezone.now(),
                updated_at=timezone.now(),
            )

            # Add payment details if debit order
            if application.payment_method == 'DEBIT_ORDER' and application.bank:
                policy.bank = application.bank
                policy.branch_code = application.branch_code
                policy.account_holder_name = application.account_holder_name
                policy.account_number = application.account_number
                policy.debit_instruction_day = application.debit_instruction_day
                policy.save(
                    update_fields=[
                        'bank', 'branch_code', 'account_holder_name',
                        'account_number', 'debit_instruction_day', 'updated_at',
                    ]
                )

            # Create spouse / children / beneficiaries captured during public enrollment.
            answer_map = {
                a.question_key: (a.answer or '').strip()
                for a in application.answers.all()
            }

            spouse_first_name = answer_map.get('spouse_first_name', '')
            spouse_last_name = answer_map.get('spouse_last_name', '')
            spouse_phone_number = answer_map.get('spouse_phone_number', '')
            spouse_gender = answer_map.get('spouse_gender', '')
            spouse_date_of_birth = answer_map.get('spouse_date_of_birth', '')
            spouse_id_number = answer_map.get('spouse_id_number', '')

            if spouse_first_name and spouse_last_name:
                if spouse_id_number and not spouse_date_of_birth:
                    extracted_dob = extract_dob_from_id(spouse_id_number)
                    spouse_date_of_birth = extracted_dob or spouse_date_of_birth
                if spouse_id_number and not spouse_gender:
                    extracted_gender = extract_gender_from_id(spouse_id_number)
                    spouse_gender = 'Male' if extracted_gender == 'M' else 'Female' if extracted_gender == 'F' else spouse_gender

                member.spouse_first_name = spouse_first_name
                member.spouse_last_name = spouse_last_name
                member.spouse_phone_number = spouse_phone_number
                member.spouse_id_number = spouse_id_number or None
                member.spouse_date_of_birth = spouse_date_of_birth or None
                member.spouse_gender = spouse_gender or ''
                member.save()

            for idx in range(1, 6):
                child_first_name = answer_map.get(f'child_{idx}_first_name', '')
                child_last_name = answer_map.get(f'child_{idx}_last_name', '')
                child_gender = answer_map.get(f'child_{idx}_gender', '')
                child_date_of_birth = answer_map.get(f'child_{idx}_date_of_birth', '')
                child_id_number = answer_map.get(f'child_{idx}_id_number', '')

                if not child_first_name or not child_last_name:
                    continue

                if child_id_number and not child_date_of_birth:
                    extracted_dob = extract_dob_from_id(child_id_number)
                    child_date_of_birth = extracted_dob or child_date_of_birth
                if child_id_number and not child_gender:
                    extracted_gender = extract_gender_from_id(child_id_number)
                    child_gender = 'Male' if extracted_gender == 'M' else 'Female' if extracted_gender == 'F' else child_gender

                if not child_date_of_birth or not child_gender:
                    continue

                Dependent.objects.create(
                    policy=policy,
                    relationship='Child',
                    first_name=child_first_name,
                    last_name=child_last_name,
                    gender=child_gender,
                    date_of_birth=child_date_of_birth,
                    id_number=child_id_number,
                )

            first_name = answer_map.get('beneficiary_1_first_name', '')
            last_name = answer_map.get('beneficiary_1_last_name', '')
            relationship = answer_map.get('beneficiary_1_relationship', '')
            share_raw = answer_map.get('beneficiary_1_share', '')
            id_number = answer_map.get('beneficiary_1_id_number', '')

            if first_name and last_name and relationship:
                try:
                    share = int(share_raw) if share_raw else 100
                except ValueError:
                    share = 100

                if share > 0:
                    Beneficiary.objects.create(
                        policy=policy,
                        first_name=first_name,
                        last_name=last_name,
                        relationship_to_main_member=relationship,
                        id_number=id_number,
                        share=share,
                    )

            # Link application to policy
            application.converted_member = member
            application.converted_policy = policy
            application.completed_at = timezone.now()
            application.status = 'completed'
            application.reviewed_by = reviewed_by
            application.save()

            note_lines = [
                f"Converted from Public Application {application.application_id}.",
                f"Start: {start_date} | Inception: {inception_date} | Cover Date: {cover_date} ({waiting_months}m waiting).",
            ]
            if uw_policy_num:
                note_lines.append(f"Underwriter Policy No: {uw_policy_num}")
            PolicyNote.objects.create(
                policy=policy,
                created_by=reviewed_by,
                content='\n'.join(note_lines),
                category='servicing',
                priority='medium',
                tags='enrollment,conversion',
            )

            # Send policy document (PDF) & confirmation email (non-fatal if SMTP is not configured locally)
            try:
                from members.policy_documents import send_policy_document_email
                send_policy_document_email(application)
            except Exception as e:
                logger.error(f"Failed to send policy document email: {str(e)}")

            try:
                if (application.email or '').strip():
                    send_policy_confirmation_email(application, policy, member)
            except Exception as e:
                logger.error(f"Failed to send policy confirmation email: {str(e)}")

            logger.info(
                f"Successfully converted application {application.application_id} "
                f"to policy {policy.membership_number} (id={policy.id}) for {member.full_name}"
            )

            return True, policy

    except Exception as e:
        logger.error(f"Error converting application {application.id} to policy: {str(e)}")
        return False, str(e)


def send_policy_confirmation_email(application, policy, member):
    """Send confirmation email to member with policy details"""
    
    try:
        context = {
            'member_name': f"{member.first_name} {member.last_name}",
            'policy_number': policy.policy_number,
            'scheme_name': application.scheme.name,
            'plan_name': application.plan.name,
            'premium': application.plan.premium,
            'payment_method': application.get_payment_method_display(),
        }
        
        subject = f"Legacy Admin - Policy Approved: {policy.policy_number}"
        
        html_message = render_to_string(
            'members/public_enrollment/email_policy_confirmation.html',
            context
        )
        
        send_mail(
            subject,
            f"Your policy {policy.policy_number} has been created.",
            'noreply@legacyadmin.com',
            [application.email],
            html_message=html_message,
            fail_silently=False
        )
        
        logger.info(f"Confirmation email sent to {application.email}")
    
    except Exception as e:
        logger.error(f"Failed to send confirmation email: {str(e)}")


def get_application_summary(application):
    """Get formatted summary of application data for review"""
    
    summary = {
        'application_id': application.application_id,
        'applicant_name': f"{application.first_name} {application.last_name}",
        'applicant_email': application.email,
        'applicant_phone': application.phone_number,
        'identification': f"{application.id_number or application.passport_number}",
        'date_of_birth': application.date_of_birth,
        'gender': application.gender,
        'marital_status': application.marital_status,
        'address': f"{application.physical_address_line_1}, {application.physical_address_city}",
        'scheme': application.scheme.name,
        'plan': application.plan.name,
        'premium': f"R{application.plan.premium:.2f}",
        'payment_method': application.get_payment_method_display(),
        'status': application.get_status_display(),
        'created_at': application.created_at,
        'submitted_at': application.submitted_at,
    }
    
    # Add conditional answers
    answers = {}
    for answer in application.answers.all():
        answers[answer.question_key] = answer.answer
    summary['answers'] = answers
    
    # Add POPIA consents
    consents = {}
    for consent in application.popia_consents.all():
        consents[consent.consent_type] = consent.consented
    summary['popia_consents'] = consents
    
    return summary


def reject_application(application, reason, reviewed_by=None):
    """
    Reject an application with reason
    Sends rejection email to applicant
    """
    
    try:
        application.status = 'rejected'
        application.review_notes = reason
        application.reviewed_by = reviewed_by
        application.save()
        
        # Send rejection email
        context = {
            'member_name': f"{application.first_name} {application.last_name}",
            'reason': reason,
            'app_ref': application.application_id,
        }
        
        subject = f"Legacy Admin - Application {application.application_id} - Update"
        
        html_message = render_to_string(
            'members/public_enrollment/email_application_rejected.html',
            context
        )
        
        send_mail(
            subject,
            f"Your application {application.application_id} has been reviewed.",
            'noreply@legacyadmin.com',
            [application.email],
            html_message=html_message,
            fail_silently=False
        )
        
        logger.info(f"Application {application.application_id} rejected: {reason}")
        return True
    
    except Exception as e:
        logger.error(f"Error rejecting application: {str(e)}")
        return False


def get_pending_applications_for_user(user):
    """
    Get pending applications visible to this user
    based on their scheme/branch/agent assignment
    """
    
    from django.db.models import Q
    from schemes.models import Scheme
    from settings_app.models import Agent
    
    # Superuser sees all
    if user.is_superuser:
        return PublicApplication.objects.filter(status='submitted')
    
    # Get user's schemes
    user_schemes = []
    
    # If user is scheme manager
    if user.groups.filter(name='Scheme Manager').exists():
        # Get scheme from user profile or assignment
        # This depends on your user assignment logic
        pass
    
    # If user is branch owner/manager
    if user.groups.filter(name='Branch Manager').exists():
        # Get assigned branches
        pass
    
    # Get all submitted applications for visible schemes/branches
    applications = PublicApplication.objects.filter(status='submitted')
    
    return applications.order_by('-submitted_at')


def generate_enrollment_link_qrcode(link):
    """
    Generate QR code for enrollment link
    Returns base64 encoded PNG image
    """
    
    try:
        import qrcode
        import io
        import base64
        
        # Create QR code
        qr = qrcode.QRCode(
            version=1,
            error_correction=qrcode.constants.ERROR_CORRECT_L,
            box_size=10,
            border=2,
        )
        
        # Use full URL
        url = f"https://yoursite.com/apply/{link.token}/"
        qr.add_data(url)
        qr.make(fit=True)
        
        # Generate image
        img = qr.make_image(fill_color="black", back_color="white")
        
        # Convert to base64
        buffer = io.BytesIO()
        img.save(buffer, format='PNG')
        img_base64 = base64.b64encode(buffer.getvalue()).decode()
        
        return f"data:image/png;base64,{img_base64}"
    
    except Exception as e:
        logger.error(f"Error generating QR code: {str(e)}")
        return None


def get_enrollment_statistics(scheme=None):
    """
    Get enrollment statistics for dashboard
    """
    
    query = PublicApplication.objects.all()
    
    if scheme:
        query = query.filter(scheme=scheme)
    
    return {
        'total': query.count(),
        'draft': query.filter(status='draft').count(),
        'submitted': query.filter(status='submitted').count(),
        'approved': query.filter(status='approved').count(),
        'rejected': query.filter(status='rejected').count(),
        'completed': query.filter(status='completed').count(),
    }
