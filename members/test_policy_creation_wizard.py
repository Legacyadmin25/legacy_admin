import datetime
import json
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from branches.models import Bank, Branch
from members.models import Beneficiary, Dependent, Member, OtpVerification, Policy
from members.models_public_enrollment import EnrollmentLink
from schemes.models import Plan, Scheme
from settings_app.models import Agent, PlanMemberTier


def make_sa_id(birth_date, male=True):
    """Build a valid 13-digit Luhn South African ID number for a given birth date."""
    yy = f'{birth_date.year % 100:02d}'
    mm = f'{birth_date.month:02d}'
    dd = f'{birth_date.day:02d}'
    ssss = '5100' if male else '1100'
    first12 = f'{yy}{mm}{dd}{ssss}08'
    digits = [int(d) for d in first12]
    total = 0
    for idx, d in enumerate(reversed(digits), start=1):
        if idx % 2 == 1:
            dbl = d * 2
            total += dbl if dbl < 10 else dbl - 9
        else:
            total += d
    check = (10 - (total % 10)) % 10
    return f'{first12}{check}'


@override_settings(ALLOWED_HOSTS=['*'], EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
class PolicyCreationWizardTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.superuser = User.objects.create_superuser('wizard_admin', 'admin@example.com', 'AdminPass123!')

        self.bank = Bank.objects.create(name='Capitec Bank', branch_code='470010')
        self.branch = Branch.objects.create(name='Main Branch', bank=self.bank, code='MB01')
        self.scheme = Scheme.objects.create(
            name='Legacy Parlour',
            branch=self.branch,
            bank=self.bank,
            branch_code='470010',
            account_no='1234567890',
            active=True,
        )
        self.agent = Agent.objects.create(
            scheme=self.scheme,
            full_name='Thabo',
            surname='Nkosi',
            contact_number='0821234567',
            email='agent@example.com',
            address1='1 Main Road',
            address2='Suite 2',
            address3='Johannesburg',
            code='AG001',
        )

        # Single-member plan (auto-skips Step 3)
        self.single_plan = Plan.objects.create(
            name='Single Starter',
            scheme=self.scheme,
            policy_type='cash',
            premium=Decimal('120.00'),
            main_premium=Decimal('0.00'),  # verify Plan.premium retail rate takes priority
            main_cover=Decimal('15000.00'),
            main_age_from=18,
            main_age_to=64,
            spouses_allowed=0,
            children_allowed=0,
            extended_allowed=0,
            waiting_period=6,
            is_active=True,
            is_master_template=False,
        )

        # Family + Extended chargeable plan (RMA style)
        self.family_plan = Plan.objects.create(
            name='RMA Family + Extended',
            scheme=self.scheme,
            policy_type='cash',
            premium=Decimal('200.00'),
            main_premium=Decimal('0.00'),
            main_cover=Decimal('20000.00'),
            main_age_from=18,
            main_age_to=64,
            spouses_allowed=1,
            children_allowed=4,
            extended_allowed=4,
            waiting_period=6,
            is_active=True,
            is_master_template=False,
        )

        # Plan tiers from Plan Creator (PlanMemberTier)
        PlanMemberTier.objects.create(
            plan=self.family_plan,
            user_type='Spouse',
            age_from=18,
            age_to=64,
            cover=Decimal('20000.00'),
            premium=Decimal('0.00'),
            underwriter_cover=Decimal('20000.00'),
            underwriter_premium=Decimal('0.00'),
        )
        PlanMemberTier.objects.create(
            plan=self.family_plan,
            user_type='Child',
            age_from=0,
            age_to=21,
            cover=Decimal('5000.00'),
            premium=Decimal('0.00'),
            underwriter_cover=Decimal('5000.00'),
            underwriter_premium=Decimal('0.00'),
        )
        PlanMemberTier.objects.create(
            plan=self.family_plan,
            user_type='Extended',
            age_from=18,
            age_to=64,
            cover=Decimal('10000.00'),
            premium=Decimal('65.00'),
            underwriter_cover=Decimal('10000.00'),
            underwriter_premium=Decimal('50.00'),
        )
        PlanMemberTier.objects.create(
            plan=self.family_plan,
            user_type='Extended',
            age_from=65,
            age_to=84,
            cover=Decimal('10000.00'),
            premium=Decimal('110.00'),
            underwriter_cover=Decimal('10000.00'),
            underwriter_premium=Decimal('90.00'),
        )

        # Master template & senior plan (must be hidden for age 35)
        self.master_plan = Plan.objects.create(
            name='Central Master Hidden',
            scheme=self.scheme,
            policy_type='cash',
            premium=Decimal('99.00'),
            main_premium=Decimal('99.00'),
            main_cover=Decimal('10000.00'),
            main_age_from=18,
            main_age_to=64,
            is_active=True,
            is_master_template=True,
        )
        self.senior_plan = Plan.objects.create(
            name='Senior Only 65-75',
            scheme=self.scheme,
            policy_type='cash',
            premium=Decimal('350.00'),
            main_premium=Decimal('350.00'),
            main_cover=Decimal('15000.00'),
            main_age_from=65,
            main_age_to=75,
            is_active=True,
            is_master_template=False,
        )

    def _create_member_step1(self, age_years=35):
        today = timezone.now().date()
        dob = today.replace(year=today.year - age_years, month=3, day=15)
        sa_id = make_sa_id(dob, male=True)
        resp = self.client.post(
            reverse('members:step1_personal'),
            data={
                'title': 'Mr',
                'first_name': 'Sipho',
                'last_name': 'Dlamini',
                'id_number': sa_id,
                'gender': 'Male',
                'date_of_birth': dob.isoformat(),
                'phone_number': '0829998888',
                'email': 'sipho@example.com',
                'marital_status': 'Married',
                'physical_address_line_1': '12 Nelson Mandela Ave',
                'physical_address_city': 'Johannesburg',
                'physical_address_postal_code': '2001',
            },
            follow=False,
        )
        self.assertEqual(resp.status_code, 302)
        return Policy.objects.latest('id')

    def test_enrollment_link_and_agent_short_link_feed_into_step1(self):
        # 1. Public EnrollmentLink (/apply/<token>/)
        link = EnrollmentLink.objects.create(
            scheme=self.scheme,
            branch=self.branch,
            agent=self.agent,
            is_active=True,
        )
        start_url = reverse('public_enrollment:start', args=[link.token])
        res = self.client.post(start_url)
        self.assertRedirects(res, reverse('members:step1_personal'))
        self.assertEqual(self.client.session['enrollment_scheme_id'], self.scheme.pk)
        self.assertEqual(self.client.session['enrollment_agent_id'], self.agent.pk)

        policy = self._create_member_step1(age_years=35)
        self.assertEqual(policy.scheme_id, self.scheme.pk)
        self.assertEqual(policy.underwritten_by_id, self.agent.pk)

        # 2. Agent short link (/members/s/<agent_id>/) -> /members/signup/<token>/ -> Step 1
        anon_client = self.client_class()
        short_res = anon_client.get(reverse('members:diy_short', args=[self.agent.pk]))
        self.assertEqual(short_res.status_code, 302)
        signup_res = anon_client.get(short_res['Location'])
        self.assertRedirects(signup_res, reverse('members:step1_personal'))
        self.assertEqual(anon_client.session['enrollment_agent_id'], self.agent.pk)
        self.assertEqual(anon_client.session['enrollment_scheme_id'], self.scheme.pk)

        # 3. Invalid token renders 404 without TemplateDoesNotExist
        bad_res = anon_client.get(reverse('members:diy_signup_start', args=['invalid-token-123']))
        self.assertEqual(bad_res.status_code, 404)

    def test_step2_age_filtering_master_exclusion_and_retail_rate(self):
        self.client.force_login(self.superuser)
        policy = self._create_member_step1(age_years=35)

        res = self.client.get(reverse('members:step2_policy_details', args=[policy.pk]))
        self.assertEqual(res.status_code, 200)
        plan_ids = [p['id'] for p in res.context['plans_data']]
        self.assertIn(self.single_plan.pk, plan_ids)
        self.assertIn(self.family_plan.pk, plan_ids)
        self.assertNotIn(self.master_plan.pk, plan_ids)
        self.assertNotIn(self.senior_plan.pk, plan_ids)

        family_item = next(p for p in res.context['plans_data'] if p['id'] == self.family_plan.pk)
        self.assertEqual(family_item['premium'], 200.00)

        # Selecting single plan (spouses_allowed=0) auto-skips Step 3 directly to Step 4
        post_res = self.client.post(
            reverse('members:step2_policy_details', args=[policy.pk]),
            data={
                'plan': self.single_plan.pk,
                'start_date': timezone.now().date().isoformat(),
            },
        )
        self.assertRedirects(post_res, reverse('members:step4_children_info', args=[policy.pk]))
        policy.refresh_from_db()
        self.assertEqual(policy.premium_amount, Decimal('120.00'))

        # Direct GET on Step 3 when spouses_allowed=0 also redirects to Step 4
        skip_get = self.client.get(reverse('members:step3_spouse_info', args=[policy.pk]))
        self.assertRedirects(skip_get, reverse('members:step4_children_info', args=[policy.pk]))

    def test_step2_waiting_period_notice_is_dynamic_and_not_hardcoded_six_months(self):
        self.family_plan.waiting_period = 3
        self.family_plan.save(update_fields=['waiting_period'])

        self.client.force_login(self.superuser)
        policy = self._create_member_step1(age_years=35)
        res = self.client.get(reverse('members:step2_policy_details', args=[policy.pk]))
        self.assertEqual(res.status_code, 200)
        self.assertNotContains(res, 'six-month waiting period')
        self.assertContains(res, 'id="waiting-period-note"')
        self.assertContains(res, 'as shown on the selected product card and policy document')
        self.assertContains(res, 'data-waiting-period="3"')
        self.assertContains(res, 'Waiting Period: <span class="font-medium">3 months</span>')
        self.assertContains(res, 'data-waiting-period="6"')
        self.assertContains(res, 'Waiting Period: <span class="font-medium">6 months</span>')

    def test_step2_scheme_selector_for_multi_scheme_branch_and_hidden_for_single_scheme_and_diy(self):
        User = get_user_model()
        scheme_b = Scheme.objects.create(
            name='Second Parlour',
            branch=self.branch,
            bank=self.bank,
            branch_code='470010',
            account_no='9876543210',
            active=True,
        )
        plan_b = Plan.objects.create(
            name='Second Plan R20k',
            scheme=scheme_b,
            policy_type='cash',
            premium=Decimal('180.00'),
            main_cover=Decimal('20000.00'),
            main_age_from=18,
            main_age_to=64,
            spouses_allowed=0,
            children_allowed=0,
            extended_allowed=0,
            waiting_period=3,
            is_active=True,
            is_master_template=False,
        )

        bo_group, _ = Group.objects.get_or_create(name='Branch Owner')
        branch_owner = User.objects.create_user('bo_multi', 'bo_multi@example.com', 'Pass1234!')
        branch_owner.branch = self.branch
        branch_owner.save()
        branch_owner.groups.add(bo_group)

        sm_group, _ = Group.objects.get_or_create(name='Scheme Manager')
        scheme_mgr = User.objects.create_user('sm_single', 'sm_single@example.com', 'Pass1234!')
        scheme_mgr.branch = self.branch
        scheme_mgr.save()
        scheme_mgr.groups.add(sm_group)
        scheme_mgr.assigned_schemes.add(self.scheme)

        # 1. Branch Owner (2 schemes in branch) sees scheme selector and must choose deliberately
        self.client.force_login(branch_owner)
        policy = self._create_member_step1(age_years=35)
        step2_url = reverse('members:step2_policy_details', args=[policy.pk])
        res = self.client.get(step2_url)
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.context['show_scheme_selector'])
        self.assertIsNone(res.context['selected_scheme_id'])
        self.assertContains(res, 'id="id_scheme_filter"')
        self.assertContains(res, self.scheme.name)
        self.assertContains(res, scheme_b.name)

        # Mismatched scheme & plan is rejected
        bad_post = self.client.post(
            step2_url,
            data={
                'scheme': self.scheme.pk,
                'plan': plan_b.pk,
                'start_date': timezone.now().date().isoformat(),
            },
        )
        self.assertEqual(bad_post.status_code, 200)
        self.assertIn('plan', bad_post.context['form'].errors)

        # Matching scheme & plan saves correctly
        good_post = self.client.post(
            step2_url,
            data={
                'scheme': scheme_b.pk,
                'plan': plan_b.pk,
                'start_date': timezone.now().date().isoformat(),
            },
        )
        self.assertRedirects(good_post, reverse('members:step4_children_info', args=[policy.pk]))
        policy.refresh_from_db()
        self.assertEqual(policy.scheme_id, scheme_b.pk)
        self.assertEqual(policy.plan_id, plan_b.pk)

        # Returning GET pre-selects saved scheme
        return_res = self.client.get(step2_url)
        self.assertEqual(return_res.context['selected_scheme_id'], scheme_b.pk)

        # 2. Scheme Manager (1 assigned scheme) does NOT see scheme selector
        self.client.force_login(scheme_mgr)
        sm_policy = self._create_member_step1(age_years=35)
        sm_res = self.client.get(reverse('members:step2_policy_details', args=[sm_policy.pk]))
        self.assertEqual(sm_res.status_code, 200)
        self.assertFalse(sm_res.context['show_scheme_selector'])
        self.assertNotContains(sm_res, 'id="id_scheme_filter"')
        sm_plan_ids = [p['id'] for p in sm_res.context['plans_data']]
        self.assertIn(self.single_plan.pk, sm_plan_ids)
        self.assertNotIn(plan_b.pk, sm_plan_ids)

        # 3. Public / DIY enrollment link does NOT see scheme selector
        link = EnrollmentLink.objects.create(scheme=self.scheme, branch=self.branch, created_by=self.superuser)
        anon = self.client_class()
        anon.get(reverse('members:diy_signup_start', args=[link.token]))
        diy_policy = Policy.objects.create(
            member=policy.member,
            scheme=self.scheme,
            start_date=timezone.now().date(),
            cover_amount=0,
            premium_amount=0,
        )
        diy_res = anon.get(reverse('members:step2_policy_details', args=[diy_policy.pk]))
        self.assertEqual(diy_res.status_code, 200)
        self.assertFalse(diy_res.context['show_scheme_selector'])
        self.assertNotContains(diy_res, 'id="id_scheme_filter"')

    def test_step2_underwriter_filter_shown_for_multiple_underwriters(self):
        self.single_plan.underwriter = 'Clientele'
        self.single_plan.save(update_fields=['underwriter'])
        self.family_plan.underwriter = 'Rand Mutual Assurance'
        self.family_plan.save(update_fields=['underwriter'])

        self.client.force_login(self.superuser)
        policy = self._create_member_step1(age_years=35)
        res = self.client.get(reverse('members:step2_policy_details', args=[policy.pk]))
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.context['show_underwriter_filter'])
        self.assertContains(res, 'id="id_underwriter_filter"')
        self.assertContains(res, 'data-underwriter="Clientele"')
        self.assertContains(res, 'data-underwriter="Rand Mutual Assurance"')

    def test_step2_diy_excludes_hidden_plans_while_staff_keeps_them(self):
        self.family_plan.is_diy_visible = False
        self.family_plan.save(update_fields=['is_diy_visible'])

        # 1. Staff user still sees both Single (DIY visible) & Family (Staff-only)
        self.client.force_login(self.superuser)
        staff_policy = self._create_member_step1(age_years=35)
        staff_res = self.client.get(reverse('members:step2_policy_details', args=[staff_policy.pk]))
        self.assertEqual(staff_res.status_code, 200)
        staff_plan_ids = [p['id'] for p in staff_res.context['plans_data']]
        self.assertIn(self.single_plan.pk, staff_plan_ids)
        self.assertIn(self.family_plan.pk, staff_plan_ids)

        # 2. Public DIY enrollment excludes is_diy_visible=False both on GET and POST
        anon = self.client_class()
        link = EnrollmentLink.objects.create(
            scheme=self.scheme,
            branch=self.branch,
            agent=self.agent,
            is_active=True,
        )
        anon.post(reverse('public_enrollment:start', args=[link.token]))

        dob = timezone.now().date().replace(year=timezone.now().date().year - 35, month=6, day=15)
        sa_id = make_sa_id(dob, male=True)
        step1_res = anon.post(reverse('members:step1_personal'), data={
            'title': 'Mr',
            'first_name': 'Diy',
            'last_name': 'Client',
            'id_number': sa_id,
            'date_of_birth': dob.isoformat(),
            'gender': 'Male',
            'phone_number': '0829991111',
            'email': 'diy@example.com',
            'marital_status': 'Single',
            'physical_address_line_1': '10 Long St',
            'physical_address_city': 'Cape Town',
            'physical_address_postal_code': '8001',
        })
        self.assertEqual(step1_res.status_code, 302)
        diy_policy = Policy.objects.latest('id')
        diy_res = anon.get(reverse('members:step2_policy_details', args=[diy_policy.pk]))
        self.assertEqual(diy_res.status_code, 200)
        diy_plan_ids = [p['id'] for p in diy_res.context['plans_data']]
        self.assertIn(self.single_plan.pk, diy_plan_ids)
        self.assertNotIn(self.family_plan.pk, diy_plan_ids)

        bad_post = anon.post(
            reverse('members:step2_policy_details', args=[diy_policy.pk]),
            data={'plan': self.family_plan.pk, 'start_date': timezone.now().date().isoformat()},
        )
        self.assertEqual(bad_post.status_code, 200)
        diy_policy.refresh_from_db()
        self.assertIsNone(diy_policy.plan_id)

    def test_step3_spouse_passport_and_no_id_override(self):
        from members.models import PolicyNote

        self.client.force_login(self.superuser)
        policy = self._create_member_step1(age_years=35)
        self.client.post(
            reverse('members:step2_policy_details', args=[policy.pk]),
            data={'plan': self.family_plan.pk, 'start_date': timezone.now().date().isoformat()},
        )
        step3_url = reverse('members:step3_spouse_info', args=[policy.pk])
        spouse_dob = timezone.now().date().replace(year=timezone.now().date().year - 30, month=2, day=3)

        # 1. No ID, no passport, no override -> rejected
        res_none = self.client.post(step3_url, {
            'spouse_first_name': 'Thandi',
            'spouse_last_name': 'Dlamini',
            'spouse_date_of_birth': spouse_dob.isoformat(),
            'spouse_gender': 'Female',
            'next': 'true',
        })
        self.assertEqual(res_none.status_code, 200)

        # 2. Foreign spouse with passport keeps DOB & gender
        res_pass = self.client.post(step3_url, {
            'is_foreign': 'on',
            'spouse_first_name': 'Maria',
            'spouse_last_name': 'Santos',
            'spouse_passport_number': 'P1234567',
            'spouse_nationality': 'Portuguese',
            'spouse_date_of_birth': spouse_dob.isoformat(),
            'spouse_gender': 'Female',
            'next': 'true',
        })
        self.assertEqual(res_pass.status_code, 302)
        policy.member.refresh_from_db()
        self.assertEqual(policy.member.spouse_passport_number, 'P1234567')
        self.assertEqual(policy.member.spouse_date_of_birth, spouse_dob)
        self.assertEqual(policy.member.spouse_gender, 'Female')

        # 3. Override without a reason -> rejected; with reason -> saved + follow-up note
        bad_override = self.client.post(step3_url, {
            'spouse_no_id_override': 'on',
            'spouse_first_name': 'Thandi',
            'spouse_last_name': 'Dlamini',
            'spouse_date_of_birth': spouse_dob.isoformat(),
            'spouse_gender': 'Female',
            'next': 'true',
        })
        self.assertEqual(bad_override.status_code, 200)
        ok_override = self.client.post(step3_url, {
            'spouse_no_id_override': 'on',
            'spouse_override_reason': 'ID application in progress at Home Affairs',
            'spouse_first_name': 'Thandi',
            'spouse_last_name': 'Dlamini',
            'spouse_date_of_birth': spouse_dob.isoformat(),
            'spouse_gender': 'Female',
            'next': 'true',
        })
        self.assertEqual(ok_override.status_code, 302)
        policy.member.refresh_from_db()
        self.assertEqual(policy.member.spouse_first_name, 'Thandi')
        self.assertFalse(policy.member.spouse_id_number)
        self.assertFalse(policy.member.spouse_passport_number)
        self.assertTrue(
            PolicyNote.objects.filter(policy=policy, needs_follow_up=True, content__icontains='override').exists()
        )

    def test_step4_extended_pricing_tiers_and_combined_spouse_cap(self):
        self.client.force_login(self.superuser)
        policy = self._create_member_step1(age_years=35)

        # Select RMA family plan -> Step 3
        post_step2 = self.client.post(
            reverse('members:step2_policy_details', args=[policy.pk]),
            data={'plan': self.family_plan.pk, 'start_date': timezone.now().date().isoformat()},
        )
        self.assertRedirects(post_step2, reverse('members:step3_spouse_info', args=[policy.pk]))

        # Skip spouse -> Step 4
        skip_res = self.client.post(
            reverse('members:step3_spouse_info', args=[policy.pk]),
            data={'skip_spouse': '1'},
        )
        self.assertRedirects(skip_res, reverse('members:step4_children_info', args=[policy.pk]))

        today = timezone.now().date()
        # Add free child (age 10 -> R0.00 extra)
        child_dob = today.replace(year=today.year - 10, month=4, day=10)
        res_child = self.client.post(
            reverse('members:step4_children_info', args=[policy.pk]),
            data={
                'add_child': '1',
                'first_name': 'Lindiwe',
                'last_name': 'Dlamini',
                'gender': 'Female',
                'date_of_birth': child_dob.isoformat(),
            },
            follow=True,
        )
        self.assertEqual(res_child.status_code, 200)
        child = Dependent.objects.get(policy=policy, relationship='Child')
        self.assertEqual(child.premium_amount, Decimal('0.00'))
        self.assertEqual(child.cover_amount, Decimal('5000.00'))
        policy.refresh_from_db()
        self.assertEqual(policy.premium_amount, Decimal('200.00'))

        # Add Extended Adult age 40 (+R65.00/mo)
        ext1_dob = today.replace(year=today.year - 40, month=5, day=20)
        self.client.post(
            reverse('members:step4_children_info', args=[policy.pk]),
            data={
                'add_extended': '1',
                'first_name': 'Gogo',
                'last_name': 'Dlamini',
                'gender': 'Female',
                'date_of_birth': ext1_dob.isoformat(),
            },
        )
        policy.refresh_from_db()
        self.assertEqual(policy.premium_amount, Decimal('265.00'))

        # Add Extended Senior age 70 (+R110.00/mo)
        ext2_dob = today.replace(year=today.year - 70, month=6, day=12)
        res_ext2 = self.client.post(
            reverse('members:step4_children_info', args=[policy.pk]),
            data={
                'add_extended': '1',
                'first_name': 'Mkhulu',
                'last_name': 'Dlamini',
                'gender': 'Male',
                'date_of_birth': ext2_dob.isoformat(),
            },
            follow=True,
        )
        self.assertContains(res_ext2, '375.00')
        policy.refresh_from_db()
        self.assertEqual(policy.premium_amount, Decimal('375.00'))

        # Out-of-age-range extended (age 90 > max 84) is rejected
        too_old_dob = today.replace(year=today.year - 90, month=1, day=5)
        self.client.post(
            reverse('members:step4_children_info', args=[policy.pk]),
            data={
                'add_extended': '1',
                'first_name': 'TooOld',
                'last_name': 'Relative',
                'gender': 'Female',
                'date_of_birth': too_old_dob.isoformat(),
            },
        )
        self.assertEqual(policy.dependents.filter(relationship='Extended Family').count(), 2)

        # Remove second extended -> premium drops back to 265.00
        ext2 = policy.dependents.get(first_name='Mkhulu')
        self.client.post(
            reverse('members:step4_children_info', args=[policy.pk]),
            data={'remove_dependent': ext2.pk},
        )
        policy.refresh_from_db()
        self.assertEqual(policy.premium_amount, Decimal('265.00'))

    def test_combined_spouse_and_extended_cap(self):
        self.client.force_login(self.superuser)
        combined_plan = Plan.objects.create(
            name='Member + 6 Combined',
            scheme=self.scheme,
            policy_type='cash',
            premium=Decimal('250.00'),
            main_cover=Decimal('20000.00'),
            main_age_from=18,
            main_age_to=64,
            spouses_allowed=1,
            children_allowed=0,
            extended_allowed=6,
            spouse_counts_as_extended=True,
            total_extended_and_spouse_allowed=6,
            is_active=True,
            is_master_template=False,
        )
        policy = self._create_member_step1(age_years=35)
        self.client.post(
            reverse('members:step2_policy_details', args=[policy.pk]),
            data={'plan': combined_plan.pk, 'start_date': timezone.now().date().isoformat()},
        )
        spouse_dob = timezone.now().date().replace(year=timezone.now().date().year - 33, month=4, day=12)
        spouse_id = make_sa_id(spouse_dob, male=False)
        res = self.client.post(
            reverse('members:step3_spouse_info', args=[policy.pk]),
            data={
                'spouse_first_name': 'Nomsa',
                'spouse_last_name': 'Dlamini',
                'spouse_id_number': spouse_id,
                'spouse_date_of_birth': spouse_dob.isoformat(),
                'spouse_gender': 'Female',
            },
        )
        self.assertRedirects(res, reverse('members:step4_children_info', args=[policy.pk]))

        step4_get = self.client.get(reverse('members:step4_children_info', args=[policy.pk]))
        self.assertEqual(step4_get.context['extended_allowed'], 5)

    @patch('members.views_multi_step.send_otp_sms')
    def test_end_to_end_steps_5_to_9_and_pdf_download(self, mock_send_otp_sms):
        mock_send_otp_sms.return_value = SimpleNamespace(status='TEST', detail='Mock SMS sent')
        # Run as an anonymous applicant coming through an Agent referral link!
        link = EnrollmentLink.objects.create(scheme=self.scheme, branch=self.branch, agent=self.agent)
        self.client.post(reverse('public_enrollment:start', args=[link.token]))

        policy = self._create_member_step1(age_years=35)
        self.client.post(
            reverse('members:step2_policy_details', args=[policy.pk]),
            data={'plan': self.family_plan.pk, 'start_date': timezone.now().date().isoformat()},
        )
        self.client.post(
            reverse('members:step3_spouse_info', args=[policy.pk]),
            data={'skip_spouse': '1'},
        )
        ext_dob = timezone.now().date().replace(year=timezone.now().date().year - 40, month=2, day=14)
        self.client.post(
            reverse('members:step4_children_info', args=[policy.pk]),
            data={
                'add_extended': '1',
                'first_name': 'Bheki',
                'last_name': 'Dlamini',
                'gender': 'Male',
                'date_of_birth': ext_dob.isoformat(),
            },
        )
        self.assertRedirects(
            self.client.post(reverse('members:step4_children_info', args=[policy.pk]), data={'next_step': '1'}),
            reverse('members:step5_beneficiaries', args=[policy.pk]),
        )

        # Step 5: add 60% beneficiary, verify cannot continue until 100%, then add 40%
        ben1_dob = timezone.now().date().replace(year=timezone.now().date().year - 28, month=7, day=3)
        ben2_dob = timezone.now().date().replace(year=timezone.now().date().year - 25, month=8, day=9)
        self.client.post(
            reverse('members:step5_beneficiaries', args=[policy.pk]),
            data={
                'id_number': make_sa_id(ben1_dob, male=False),
                'first_name': 'Zanele',
                'last_name': 'Dlamini',
                'relationship_to_main_member': 'Sister',
                'share': '60',
            },
        )
        blocked_next = self.client.post(
            reverse('members:step5_beneficiaries', args=[policy.pk]),
            data={'next_step': '1'},
        )
        self.assertEqual(blocked_next.status_code, 200)  # stays on Step 5 until 100%

        self.client.post(
            reverse('members:step5_beneficiaries', args=[policy.pk]),
            data={
                'id_number': make_sa_id(ben2_dob, male=True),
                'first_name': 'Kagiso',
                'last_name': 'Dlamini',
                'relationship_to_main_member': 'Brother',
                'share': '40',
            },
        )
        ok_next = self.client.post(
            reverse('members:step5_beneficiaries', args=[policy.pk]),
            data={'next_step': '1'},
        )
        self.assertRedirects(ok_next, reverse('members:step6_payment_options', args=[policy.pk]))

        # Step 6: EFT requires agreement, then Debit Order succeeds and moves to Step 7
        bad_eft = self.client.post(
            reverse('members:step6_payment_options', args=[policy.pk]),
            data={'payment_method': 'EFT'},
        )
        self.assertEqual(bad_eft.status_code, 200)

        step6_ok = self.client.post(
            reverse('members:step6_payment_options', args=[policy.pk]),
            data={
                'payment_method': 'DEBIT_ORDER',
                'bank': self.bank.pk,
                'account_holder_name': 'Sipho Dlamini',
                'account_number': '1002003004',
                'debit_instruction_day': '15',
            },
        )
        self.assertRedirects(step6_ok, reverse('members:step7_otp_verification', args=[policy.pk]))

        # Step 7: OTP created by GET above -> verify invalid OTP then valid OTP -> Step 8
        otp_obj = OtpVerification.objects.get(policy=policy)

        step7_bad = self.client.post(
            reverse('members:step7_otp_verification', args=[policy.pk]),
            data={'otp_code': '000000', 'agree_tnc': 'on'},
        )
        self.assertEqual(step7_bad.status_code, 200)

        # Regenerate fresh code & verify right code
        plain_otp = otp_obj.generate_new_code()
        step7_ok = self.client.post(
            reverse('members:step7_otp_verification', args=[policy.pk]),
            data={'otp_code': plain_otp, 'agree_tnc': 'on'},
        )
        self.assertRedirects(step7_ok, reverse('members:step8_policy_summary', args=[policy.pk]))

        # Step 8: Review Summary renders ZAR & itemized R200 + R65 = R265
        summary_get = self.client.get(reverse('members:step8_policy_summary', args=[policy.pk]))
        self.assertEqual(summary_get.status_code, 200)
        self.assertContains(summary_get, '200.00')
        self.assertContains(summary_get, '65.00')
        self.assertContains(summary_get, '265.00')

        step8_post = self.client.post(
            reverse('members:step8_policy_summary', args=[policy.pk]),
            data={'confirm_details': 'on'},
        )
        self.assertRedirects(step8_post, reverse('members:step9_policy_confirmation', args=[policy.pk]))

        policy.refresh_from_db()
        self.assertTrue(policy.is_complete)
        self.assertEqual(policy.premium_amount, Decimal('265.00'))
        self.assertTrue(bool(policy.document))

        # Step 9 Confirmation renders cleanly
        step9_get = self.client.get(reverse('members:step9_policy_confirmation', args=[policy.pk]))
        self.assertEqual(step9_get.status_code, 200)
        self.assertContains(step9_get, policy.policy_number)
        self.assertContains(step9_get, '265.00')

        # Anonymous referral-link applicant can download Policy PDF via session authorization
        pdf_res = self.client.get(reverse('members:download_policy_document', args=[policy.pk]))
        self.assertEqual(pdf_res.status_code, 200)
        self.assertEqual(pdf_res['Content-Type'], 'application/pdf')
        pdf_bytes = b''.join(pdf_res.streaming_content)
        self.assertTrue(pdf_bytes.startswith(b'%PDF'))

        # Authenticated superuser can also download Policy PDF
        admin_client = self.client_class()
        admin_client.force_login(self.superuser)
        admin_pdf = admin_client.get(reverse('members:download_policy_document', args=[policy.pk]))
        self.assertEqual(admin_pdf.status_code, 200)
        self.assertEqual(admin_pdf['Content-Type'], 'application/pdf')


@override_settings(ALLOWED_HOSTS=['*'])
class AgentDiyLinksAndRolePermissionsTests(TestCase):
    def setUp(self):
        from django.contrib.auth.models import Group

        User = get_user_model()
        self.bank = Bank.objects.create(name='FNB', branch_code='250655')
        self.branch_a = Branch.objects.create(name='Branch A', bank=self.bank, code='BRA')
        self.branch_b = Branch.objects.create(name='Branch B', bank=self.bank, code='BRB')

        self.scheme_a1 = Scheme.objects.create(name='Parlour A1', branch=self.branch_a, active=True)
        self.scheme_a2 = Scheme.objects.create(name='Parlour A2', branch=self.branch_a, active=True)
        self.scheme_b1 = Scheme.objects.create(name='Parlour B1', branch=self.branch_b, active=True)

        bo_group, _ = Group.objects.get_or_create(name='Branch Owner')
        sm_group, _ = Group.objects.get_or_create(name='Scheme Manager')

        self.branch_owner = User.objects.create_user(
            'branch_owner_a', 'bo@example.com', 'Pass123!', branch=self.branch_a
        )
        self.branch_owner.groups.add(bo_group)

        self.scheme_manager = User.objects.create_user(
            'scheme_mgr_a1', 'sm@example.com', 'Pass123!', branch=self.branch_a
        )
        self.scheme_manager.groups.add(sm_group)
        self.scheme_manager.assigned_schemes.add(self.scheme_a1)

        self.linked_agent_user = User.objects.create_user('agent_user_a1', 'aguser@example.com', 'Pass123!')
        self.agent_a1 = Agent.objects.create(
            user=self.linked_agent_user,
            scheme=self.scheme_a1,
            full_name='Alice',
            surname='Agent',
            contact_number='0821112222',
            email='alice@example.com',
            address1='1 Street',
            address2='Suburb',
            address3='City',
            code='AG1',
        )
        self.agent_b1 = Agent.objects.create(
            scheme=self.scheme_b1,
            full_name='Bob',
            surname='OtherBranch',
            contact_number='0823334444',
            email='bob@example.com',
            address1='2 Street',
            address2='Suburb',
            address3='City',
            code='AG2',
        )

    def test_live_host_links_render_without_localhost_and_edit_preserves_user_and_token(self):
        self.client.force_login(self.branch_owner)
        original_token = self.agent_a1.diy_token

        edit_url = reverse('settings:agent_edit', args=[self.agent_a1.pk])
        res = self.client.get(
            edit_url,
            HTTP_HOST='legacyadmin.co.za',
            **{'wsgi.url_scheme': 'https'},
        )
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, f'https://legacyadmin.co.za/join/{self.agent_a1.get_join_slug()}/')
        self.assertContains(res, f'https://legacyadmin.co.za/members/signup/{original_token}/')
        self.assertNotContains(res, 'localhost:8000')

        # List view also renders live domain short link
        list_res = self.client.get(
            reverse('settings:agent'),
            HTTP_HOST='legacyadmin.co.za',
            **{'wsgi.url_scheme': 'https'},
        )
        self.assertEqual(list_res.status_code, 200)
        self.assertContains(list_res, f'https://legacyadmin.co.za/join/{self.agent_a1.get_join_slug()}/')
        self.assertNotContains(list_res, 'localhost:8000')

        # Editing agent does not wipe user link or diy_token
        post_res = self.client.post(
            edit_url,
            data={
                'scheme': self.scheme_a1.pk,
                'full_name': 'Alice Updated',
                'surname': 'Agent',
                'contact_number': '0821112222',
                'email': 'alice@example.com',
                'address1': '1 Street',
                'address2': 'Suburb',
                'address3': 'City',
                'code': 'AG1',
            },
            HTTP_HOST='legacyadmin.co.za',
        )
        self.assertEqual(post_res.status_code, 302)
        self.agent_a1.refresh_from_db()
        self.assertEqual(self.agent_a1.full_name, 'Alice Updated')
        self.assertEqual(self.agent_a1.user_id, self.linked_agent_user.pk)
        self.assertEqual(self.agent_a1.diy_token, original_token)

    def test_branch_owner_and_scheme_manager_can_create_agents_and_regenerate_links_with_isolation(self):
        # 1. Branch Owner can create an agent for a scheme in their branch and regenerate token
        self.client.force_login(self.branch_owner)
        create_res = self.client.post(
            reverse('settings:agent_create'),
            data={
                'scheme': self.scheme_a2.pk,
                'full_name': 'BranchCreated',
                'surname': 'Seller',
                'contact_number': '0825556666',
                'email': 'bseller@example.com',
                'address1': '10 Ave',
                'address2': 'Park',
                'address3': 'Pretoria',
                'code': 'AGB1',
            },
            HTTP_HOST='legacyadmin.co.za',
        )
        self.assertRedirects(create_res, reverse('settings:agent'), fetch_redirect_response=False)
        branch_agent = Agent.objects.get(code='AGB1')
        self.assertTrue(bool(branch_agent.diy_token))

        old_tok = branch_agent.diy_token
        regen_res = self.client.get(reverse('settings:agent_regenerate_token', args=[branch_agent.pk]))
        self.assertEqual(regen_res.status_code, 302)
        branch_agent.refresh_from_db()
        self.assertNotEqual(branch_agent.diy_token, old_tok)

        # Branch Owner cannot edit or delete Agent from Branch B
        self.assertEqual(self.client.get(reverse('settings:agent_edit', args=[self.agent_b1.pk])).status_code, 403)
        self.assertEqual(self.client.get(reverse('settings:agent_delete', args=[self.agent_b1.pk])).status_code, 404)

        # 2. Scheme Manager can create an agent in their assigned scheme and regenerate link
        self.client.force_login(self.scheme_manager)
        sm_create = self.client.post(
            reverse('settings:agent_create'),
            data={
                'scheme': self.scheme_a1.pk,
                'full_name': 'SchemeCreated',
                'surname': 'Seller',
                'contact_number': '0827778888',
                'email': 'sseller@example.com',
                'address1': '20 Ave',
                'address2': 'Town',
                'address3': 'Cape Town',
                'code': 'AGS1',
            },
            HTTP_HOST='legacyadmin.co.za',
        )
        self.assertRedirects(sm_create, reverse('settings:agent'), fetch_redirect_response=False)
        sm_agent = Agent.objects.get(code='AGS1')
        self.assertTrue(bool(sm_agent.diy_token))

        sm_regen = self.client.get(reverse('settings:agent_regenerate_token', args=[sm_agent.pk]))
        self.assertEqual(sm_regen.status_code, 302)

        # Scheme Manager cannot create or reassign an agent for scheme_a2 (unassigned) or edit Branch B agent
        blocked_create = self.client.post(
            reverse('settings:agent_create'),
            data={
                'scheme': self.scheme_a2.pk,
                'full_name': 'Blocked',
                'surname': 'Seller',
                'contact_number': '0820001111',
                'email': 'blocked@example.com',
                'address1': '1',
                'address2': '2',
                'address3': '3',
                'code': 'AGNO',
            },
        )
        self.assertEqual(blocked_create.status_code, 200)
        self.assertFalse(Agent.objects.filter(code='AGNO').exists())
        self.assertEqual(self.client.get(reverse('settings:agent_edit', args=[branch_agent.pk])).status_code, 403)

    def test_diy_agent_link_uses_standalone_layout_without_dashboard_and_staff_mode_resets(self):
        short_url = reverse('members:diy_short', args=[self.agent_a1.pk])

        # 1. Anonymous end-user clicking Agent DIY short link gets scheme-branded standalone layout (NO sidebar / dashboard)
        anon_res = self.client.get(short_url, follow=True)
        self.assertEqual(anon_res.status_code, 200)
        self.assertTemplateUsed(anon_res, 'members/base_public_wizard.html')
        self.assertContains(anon_res, 'Parlour A1')
        self.assertContains(anon_res, 'Referred by Alice Agent')
        self.assertContains(anon_res, 'no financial advice is provided during this application')
        self.assertNotContains(anon_res, 'aria-label="Dashboard"')
        self.assertNotContains(anon_res, 'href="/dashboard/"')
        self.assertNotContains(anon_res, 'ui_style_guide.css')
        self.assertNotContains(anon_res, 'ui_style_guide.js')

        # 2. Logged-in branch owner / agent testing DIY link ALSO sees standalone layout & clean Step 9 without Dashboard links
        staff_client = self.client_class()
        staff_client.force_login(self.branch_owner)
        diy_res = staff_client.get(short_url, follow=True)
        self.assertEqual(diy_res.status_code, 200)
        self.assertTemplateUsed(diy_res, 'members/base_public_wizard.html')
        self.assertNotContains(diy_res, 'aria-label="Dashboard"')

        dob = timezone.now().date().replace(year=timezone.now().date().year - 32, month=4, day=4)
        member = Member.objects.create(
            first_name='DIY',
            last_name='Applicant',
            id_number=make_sa_id(dob, male=True),
            gender='Male',
            date_of_birth=dob,
            phone_number='0828889999',
        )
        completed_pol = Policy.objects.create(
            member=member,
            scheme=self.scheme_a1,
            underwritten_by=self.agent_a1,
            is_complete=True,
            premium_amount=Decimal('150.00'),
            cover_amount=Decimal('15000.00'),
        )
        sess = staff_client.session
        sess['completed_policy_id'] = completed_pol.pk
        sess.save()

        step9_diy = staff_client.get(reverse('members:step9_policy_confirmation', args=[completed_pol.pk]))
        self.assertEqual(step9_diy.status_code, 200)
        self.assertTemplateUsed(step9_diy, 'members/base_public_wizard.html')
        self.assertContains(step9_diy, 'Download Policy Document (PDF)')
        self.assertContains(step9_diy, 'Start Another Application')
        self.assertNotContains(step9_diy, 'Go to Dashboard')
        self.assertNotContains(step9_diy, 'View Policy Details')

        # 3. Anonymous session-authorized applicant on Step 9 can download Policy PDF directly
        anon_sess = self.client.session
        anon_sess['completed_policy_id'] = completed_pol.pk
        anon_sess.save()
        anon_pdf = self.client.get(reverse('members:download_policy_document', args=[completed_pol.pk]))
        self.assertEqual(anon_pdf.status_code, 200)
        self.assertEqual(anon_pdf['Content-Type'], 'application/pdf')

        # 4. Staff opening Create Policy with ?mode=staff clears DIY session and restores internal portal sidebar
        staff_mode = staff_client.get(f"{reverse('members:step1_personal')}?mode=staff")
        self.assertEqual(staff_mode.status_code, 200)
        self.assertTemplateUsed(staff_mode, 'base.html')
        self.assertContains(staff_mode, 'aria-label="Dashboard"')

    def test_branded_join_url_scheme_isolation_and_whatsapp_og_preview(self):
        # 1. Clean branded URL /join/AG1/ routes directly to agent_a1's scheme (Parlour A1)
        join_path = reverse('diy_join', args=[self.agent_a1.get_join_slug()])
        self.assertEqual(join_path, '/join/AG1/')

        res = self.client.get(join_path, follow=True)
        self.assertEqual(res.status_code, 200)
        self.assertTemplateUsed(res, 'members/base_public_wizard.html')
        self.assertContains(res, 'Parlour A1')
        self.assertContains(res, 'Referred by Alice Agent')
        self.assertEqual(self.client.session.get('enrollment_scheme_id'), self.scheme_a1.pk)
        self.assertEqual(self.client.session.get('enrollment_agent_id'), self.agent_a1.pk)

        # 2. WhatsApp / social link preview bot gets HTTP 200 Open Graph card (no redirect!)
        og_res = self.client.get(
            join_path,
            HTTP_USER_AGENT='WhatsApp/2.24.1 A',
            HTTP_HOST='legacyadmin.co.za',
            **{'wsgi.url_scheme': 'https'},
        )
        self.assertEqual(og_res.status_code, 200)
        self.assertTemplateUsed(og_res, 'members/diy_og_preview.html')
        self.assertContains(og_res, 'property="og:title" content="Parlour A1 — Online Funeral Cover Application"')
        self.assertContains(og_res, 'Referred by Alice Agent')
        self.assertContains(og_res, 'property="og:image"')

        # 3. Backwards compatibility: legacy /members/s/<id>/ also works for WhatsApp bots & humans
        legacy_og = self.client.get(
            reverse('members:diy_short', args=[self.agent_a1.pk]),
            HTTP_USER_AGENT='WhatsApp/2.24.1 A',
        )
        self.assertEqual(legacy_og.status_code, 200)
        self.assertContains(legacy_og, 'Parlour A1 — Online Funeral Cover Application')

        # 4. Duplicate agent code across two different schemes auto-disambiguates cleanly without crossing schemes
        self.scheme_a1.prefix = 'PA1'
        self.scheme_a1.save(update_fields=['prefix'])
        self.scheme_b1.prefix = 'PB1'
        self.scheme_b1.save(update_fields=['prefix'])
        dup_agent_b = Agent.objects.create(
            scheme=self.scheme_b1,
            full_name='Charlie',
            surname='Dup',
            contact_number='0824445555',
            email='charlie@example.com',
            address1='3 Street',
            address2='Suburb',
            address3='Cape Town',
            code='AG1',
        )
        slug_a = self.agent_a1.get_join_slug()
        slug_b = dup_agent_b.get_join_slug()
        self.assertEqual(slug_a, f'PA1-AG1-{self.agent_a1.pk}')
        self.assertEqual(slug_b, f'PB1-AG1-{dup_agent_b.pk}')

        # Bare ambiguous '/join/AG1/' fails closed (404), while each disambiguated slug routes strictly to its own scheme
        self.assertEqual(self.client.get('/join/AG1/').status_code, 404)
        client_b = self.client_class()
        res_b = client_b.get(reverse('diy_join', args=[slug_b]), follow=True)
        self.assertEqual(res_b.status_code, 200)
        self.assertContains(res_b, 'Parlour B1')
        self.assertEqual(client_b.session.get('enrollment_scheme_id'), self.scheme_b1.pk)
        self.assertEqual(client_b.session.get('enrollment_agent_id'), dup_agent_b.pk)

    def test_step1_diy_physical_address_persists_to_member_and_policy_detail(self):
        # Enter via Agent DIY short link and submit Step 1 with real physical address fields
        self.client.get(reverse('members:diy_short', args=[self.agent_a1.pk]), follow=True)
        step1_resp = self.client.post(
            reverse('members:step1_personal'),
            data={
                'title': 'Mr',
                'first_name': 'Jacques',
                'last_name': 'Tester',
                'id_number': '9001015009086',
                'date_of_birth': '1990-01-01',
                'gender': 'Male',
                'phone_number': '0825551234',
                'whatsapp_number': '0825551234',
                'email': 'jacques@example.com',
                'marital_status': 'Single',
                'physical_address_line_1': '45 Nelson Mandela Drive',
                'physical_address_line_2': 'Umhlanga Ridge',
                'physical_address_city': 'Durban',
                'physical_address_postal_code': '4320',
            },
        )
        self.assertEqual(step1_resp.status_code, 302)

        saved_policy = Policy.objects.select_related('member').order_by('-id').first()
        self.assertEqual(saved_policy.member.physical_address_line_1, '45 Nelson Mandela Drive')
        self.assertEqual(saved_policy.member.physical_address_line_2, 'Umhlanga Ridge')
        self.assertEqual(saved_policy.member.physical_address_city, 'Durban')
        self.assertEqual(saved_policy.member.physical_address_postal_code, '4320')

        # Verify saved physical address renders cleanly on Policy Detail -> Address tab
        self.client.force_login(self.branch_owner)
        addr_tab = self.client.get(f"{reverse('members:policy_detail', args=[saved_policy.pk])}?tab=address")
        self.assertEqual(addr_tab.status_code, 200)
        self.assertContains(addr_tab, '45 Nelson Mandela Drive')
        self.assertContains(addr_tab, 'Umhlanga Ridge')
        self.assertContains(addr_tab, 'Durban')
        self.assertContains(addr_tab, '4320')

    def test_step4_extended_cover_option_and_statutory_child_scale_cap(self):
        rma_fam50 = Plan.objects.create(
            name='RMA3 Family R50k',
            template_code='RMA3FAM1864R50K',
            scheme=self.scheme_a1,
            underwriter='RAND MUTUAL ASSURANCE',
            policy_type='service',
            premium=Decimal('588.00'),
            main_premium=Decimal('588.00'),
            main_cover=Decimal('50000.00'),
            main_uw_cover=Decimal('50000.00'),
            main_uw_premium=Decimal('413.00'),
            main_age_from=18,
            main_age_to=64,
            spouses_allowed=1,
            children_allowed=6,
            extended_allowed=8,
            dependent_min_age=0,
            dependent_max_age=85,
            is_active=True,
        )
        t10 = PlanMemberTier.objects.create(
            plan=rma_fam50, user_type='Extended', age_from=18, age_to=64,
            cover=Decimal('10000.00'), underwriter_cover=Decimal('10000.00'),
            underwriter_premium=Decimal('42.00'), premium=Decimal('59.00'),
        )
        t20 = PlanMemberTier.objects.create(
            plan=rma_fam50, user_type='Extended', age_from=18, age_to=64,
            cover=Decimal('20000.00'), underwriter_cover=Decimal('20000.00'),
            underwriter_premium=Decimal('83.00'), premium=Decimal('116.00'),
        )
        # Artificially high tier (> main cover R50k) must never be selectable
        t_over = PlanMemberTier.objects.create(
            plan=rma_fam50, user_type='Extended', age_from=18, age_to=64,
            cover=Decimal('60000.00'), underwriter_cover=Decimal('60000.00'),
            underwriter_premium=Decimal('250.00'), premium=Decimal('350.00'),
        )

        today = timezone.now().date()
        main_dob = today.replace(year=today.year - 35, month=3, day=15)
        member = Member.objects.create(
            first_name='Sibusiso',
            last_name='Nkosi',
            id_number=make_sa_id(main_dob, male=True),
            gender='Male',
            date_of_birth=main_dob,
            phone_number='0823334444',
        )
        policy = Policy.objects.create(
            member=member,
            scheme=self.scheme_a1,
            plan=rma_fam50,
            premium_amount=Decimal('588.00'),
            cover_amount=Decimal('50000.00'),
        )

        self.client.force_login(self.branch_owner)
        sess = self.client.session
        sess['policy_creation_pk'] = policy.pk
        sess.save()

        step4_url = reverse('members:step4_children_info', args=[policy.pk])
        get_resp = self.client.get(step4_url)
        self.assertEqual(get_resp.status_code, 200)
        self.assertContains(get_resp, 'Capped at Main Member Cover (R50000.00)')
        self.assertNotContains(get_resp, '60000.00')

        # Statutory SA child scale (12.5%, 25%, 50%, 100%)
        child_cases = [
            ('Baby', today - datetime.timedelta(days=90), Decimal('6250.00')),
            ('Toddler', today.replace(year=today.year - 3, month=4, day=1), Decimal('12500.00')),
            ('Schooler', today.replace(year=today.year - 10, month=4, day=1), Decimal('25000.00')),
            ('Teen', today.replace(year=today.year - 16, month=4, day=1), Decimal('50000.00')),
        ]
        for fname, dob_val, expected_cover in child_cases:
            res = self.client.post(step4_url, {
                'add_child': '1',
                'first_name': fname,
                'last_name': 'Nkosi',
                'date_of_birth': dob_val.isoformat(),
                'gender': 'Male',
            })
            self.assertEqual(res.status_code, 302)
            dep = Dependent.objects.get(policy=policy, first_name=fname)
            self.assertEqual(dep.cover_amount, expected_cover)
            self.assertEqual(dep.premium_amount, Decimal('0.00'))

        # Extended member aged 40 choosing R20,000 tier adds +R116.00/mo
        ext_dob = today.replace(year=today.year - 40, month=6, day=10)
        ext_res = self.client.post(step4_url, {
            'add_extended': '1',
            'first_name': 'Gogo',
            'last_name': 'Nkosi',
            'date_of_birth': ext_dob.isoformat(),
            'gender': 'Female',
            'tier_id': str(t20.pk),
        })
        self.assertEqual(ext_res.status_code, 302)
        ext_dep = Dependent.objects.get(policy=policy, first_name='Gogo')
        self.assertEqual(ext_dep.cover_amount, Decimal('20000.00'))
        self.assertEqual(ext_dep.premium_amount, Decimal('116.00'))
        policy.refresh_from_db()
        self.assertEqual(policy.premium_amount, Decimal('704.00'))

        # Trying to force t_over (> main cover) falls back to allowed <= main_cover tier (R10,000)
        ext_cap_res = self.client.post(step4_url, {
            'add_extended': '1',
            'first_name': 'Uncle',
            'last_name': 'Nkosi',
            'date_of_birth': ext_dob.isoformat(),
            'gender': 'Male',
            'tier_id': str(t_over.pk),
        })
        self.assertEqual(ext_cap_res.status_code, 302)
        capped_dep = Dependent.objects.get(policy=policy, first_name='Uncle')
        self.assertEqual(capped_dep.cover_amount, t10.cover)
        self.assertEqual(capped_dep.premium_amount, Decimal('59.00'))


@override_settings(ALLOWED_HOSTS=['*'])
class PdfFontAndOtpSmsTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.superuser = User.objects.create_superuser('pdf_admin', 'pdf@example.com', 'Pass123!')
        self.bank = Bank.objects.create(name='Nedbank', branch_code='198765')
        self.branch = Branch.objects.create(name='PDF Branch', bank=self.bank, code='PDFB')
        self.scheme = Scheme.objects.create(name='African Legacy', branch=self.branch, active=True)
        self.plan = Plan.objects.create(
            name='Gold Plan',
            scheme=self.scheme,
            policy_type='cash',
            premium=Decimal('180.00'),
            main_cover=Decimal('15000.00'),
            main_age_from=18,
            main_age_to=64,
        )
        dob = timezone.now().date().replace(year=timezone.now().date().year - 35, month=5, day=5)
        self.member = Member.objects.create(
            first_name='Noluthando',
            last_name='Mokoena',
            id_number=make_sa_id(dob, male=False),
            gender='Female',
            date_of_birth=dob,
            phone_number='0824445555',
            email='nolu@example.com',
        )
        self.policy = Policy.objects.create(
            member=self.member,
            scheme=self.scheme,
            plan=self.plan,
            premium_amount=Decimal('180.00'),
            cover_amount=Decimal('15000.00'),
            is_complete=True,
        )

    def test_bundled_ttf_fonts_resolve_and_pdf_auto_heals_fontless_document(self):
        from django.core.files.base import ContentFile
        from utils.pdf_fonts import get_weasyprint_font_config_and_css, pdf_has_embedded_fonts

        font_config, font_css = get_weasyprint_font_config_and_css()
        self.assertIn("@font-face", font_css)
        self.assertIn("DejaVuSans.ttf", font_css)
        self.assertIn("DejaVuSans-Bold.ttf", font_css)
        self.assertIn("'LegacyPDF'", font_css)

        # Simulate blank/fontless cached PDF (like pre-fix 7.6 KB PDF on cPanel)
        blank_pdf = b'%PDF-1.7\n1 0 obj << /Type /Catalog >> endobj\n%%EOF' + (b' ' * 2000)
        self.assertFalse(pdf_has_embedded_fonts(blank_pdf))
        self.policy.document.save('blank.pdf', ContentFile(blank_pdf, name='blank.pdf'), save=True)

        self.client.force_login(self.superuser)
        res = self.client.get(reverse('members:download_policy_document', args=[self.policy.pk]))
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res['Content-Type'], 'application/pdf')
        regenerated_bytes = b''.join(res.streaming_content)
        self.assertTrue(pdf_has_embedded_fonts(regenerated_bytes))

    def test_otp_sms_confirms_funeral_product_within_single_sms(self):
        from members.communications.sms_sender import send_otp_sms
        import os

        old_val = os.environ.get('OTP_TEST_MODE')
        os.environ['OTP_TEST_MODE'] = 'True'
        try:
            default_log = send_otp_sms('0824445555', '654321')
            self.assertIn('Confirm you are taking a funeral product', default_log.message)
            self.assertIn('654321', default_log.message)
            self.assertLessEqual(len(default_log.message), 160)

            detailed_log = send_otp_sms(
                '0824445555',
                '987654',
                scheme_name='African Legacy Burial Society',
                plan_name='Gold Family Cover',
                premium_amount=Decimal('250.00'),
            )
            self.assertIn('Confirm you are taking a funeral', detailed_log.message)
            self.assertIn('987654', detailed_log.message)
            self.assertLessEqual(len(detailed_log.message), 160)
        finally:
            if old_val is None:
                os.environ.pop('OTP_TEST_MODE', None)
            else:
                os.environ['OTP_TEST_MODE'] = old_val

    def test_scheme_enrollment_link_whatsapp_preview_and_landing_branding(self):
        import io
        import shutil
        import tempfile
        from PIL import Image
        from django.core.files.uploadedfile import SimpleUploadedFile
        from django.test import override_settings
        from members.models_public_enrollment import EnrollmentLink

        tmp_media = tempfile.mkdtemp(prefix='test_diy_scheme_logo_')
        try:
            with override_settings(MEDIA_ROOT=tmp_media):
                buf = io.BytesIO()
                Image.new('RGB', (40, 40), (15, 70, 140)).save(buf, format='PNG')
                buf.seek(0)
                self.scheme.logo = SimpleUploadedFile('scheme_diy_logo.png', buf.read(), content_type='image/png')
                self.scheme.fsp_number = 'FSP-7788'
                self.scheme.phone = '0112223333'
                self.scheme.save()

                link = EnrollmentLink.objects.create(
                    scheme=self.scheme,
                    branch=self.branch,
                    agent=None,
                    created_by=self.superuser,
                )
                short_url = reverse('public_enrollment:short_link', args=[link.pk])
                start_url = reverse('public_enrollment:start', args=[link.token])

                # 1. Short link serves scheme OG preview card to WhatsApp crawler without agent blurb
                bot_short = self.client.get(
                    short_url,
                    HTTP_USER_AGENT='WhatsApp/2.24.1 A',
                    HTTP_HOST='legacyadmin.co.za',
                    **{'wsgi.url_scheme': 'https'},
                )
                self.assertEqual(bot_short.status_code, 200)
                self.assertTemplateUsed(bot_short, 'members/diy_og_preview.html')
                self.assertContains(bot_short, f'property="og:title" content="{self.scheme.name} — Online Funeral Cover Application"')
                self.assertContains(bot_short, self.scheme.logo.url)
                self.assertNotContains(bot_short, 'Referred by')

                # 2. Direct token URL also serves OG card to WhatsApp crawler without consuming visit count
                bot_start = self.client.get(
                    start_url,
                    HTTP_USER_AGENT='WhatsApp/2.24.1 A',
                    HTTP_HOST='legacyadmin.co.za',
                    **{'wsgi.url_scheme': 'https'},
                )
                self.assertEqual(bot_start.status_code, 200)
                self.assertTemplateUsed(bot_start, 'members/diy_og_preview.html')
                link.refresh_from_db()
                self.assertEqual(link.times_used, 0)

                # 3. Normal human browser gets scheme-branded landing page with logo + OG tags & increments count
                human_start = self.client.get(start_url)
                self.assertEqual(human_start.status_code, 200)
                self.assertContains(human_start, self.scheme.name)
                self.assertContains(human_start, self.scheme.logo.url)
                self.assertContains(human_start, 'property="og:title"')
                self.assertContains(human_start, 'property="og:image"')
                link.refresh_from_db()
                self.assertEqual(link.times_used, 1)

                # 4. Normal browser on short link redirects cleanly to /apply/<token>/
                human_short = self.client.get(short_url)
                self.assertEqual(human_short.status_code, 302)
                self.assertTrue(human_short['Location'].endswith(start_url))
        finally:
            shutil.rmtree(tmp_media, ignore_errors=True)



