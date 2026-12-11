from datetime import date
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse

from branches.models import Bank, Branch
from claims.models import Claim, ClaimDocument
from claims.services import evaluate_claim_eligibility
from members.communications.models import SMSLog
from members.models import Dependent, Member, Policy, PolicyNote
from payments.models import Payment
from schemes.models import Plan, Scheme
from settings_app.models import PlanMemberTier


class Stage4ClaimsAndPlanCreatorRBACTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.superuser = User.objects.create_user(
            username='exec_s4', password='password123', is_superuser=True, is_staff=True
        )
        self.g_claims, _ = Group.objects.get_or_create(name='Claims Officer')
        self.g_branch_owner, _ = Group.objects.get_or_create(name='Branch Owner')
        self.g_scheme_mgr, _ = Group.objects.get_or_create(name='Scheme Manager')

        self.bank = Bank.objects.create(name='FNB', branch_code='250655')
        self.branch_a = Branch.objects.create(name='KZN Branch', bank=self.bank, code='KZN01')
        self.branch_b = Branch.objects.create(name='Gauteng Branch', bank=self.bank, code='GP01')

        self.scheme_a = Scheme.objects.create(
            branch=self.branch_a,
            name='Shepstone Funeral Scheme',
            prefix='SFS',
            registration_no='REG-S4A',
            fsp_number='FSP-S4A',
            email='sfs@example.com',
            phone='0390001111',
            debit_order_no='DO-S4A',
            account_no='620001111',
        )
        self.scheme_b = Scheme.objects.create(
            branch=self.branch_b,
            name='Pretoria Care Scheme',
            prefix='PCS',
            registration_no='REG-S4B',
            fsp_number='FSP-S4B',
            email='pcs@example.com',
            phone='0120002222',
            debit_order_no='DO-S4B',
            account_no='620002222',
        )

        self.plan_a = Plan.objects.create(
            name='SFS Family R30k',
            template_code='SFS30K',
            scheme=self.scheme_a,
            underwriter='Clientele',
            policy_type='cash',
            premium=Decimal('180.00'),
            main_premium=Decimal('180.00'),
            main_cover=Decimal('30000.00'),
            main_uw_cover=Decimal('30000.00'),
            main_uw_premium=Decimal('65.00'),
            binder_rate=Decimal('85.00'),
            wholesale_rate=Decimal('120.00'),
            waiting_period=6,
            lapse_period=2,
        )
        self.plan_b = Plan.objects.create(
            name='PCS Family R20k',
            template_code='PCS20K',
            scheme=self.scheme_b,
            underwriter='Hollard',
            policy_type='cash',
            premium=Decimal('140.00'),
            main_premium=Decimal('140.00'),
            main_cover=Decimal('20000.00'),
            main_uw_cover=Decimal('20000.00'),
            main_uw_premium=Decimal('50.00'),
            waiting_period=6,
            lapse_period=2,
        )
        self.child_tier = PlanMemberTier.objects.create(
            plan=self.plan_a,
            user_type='Child',
            age_from=0,
            age_to=21,
            cover=Decimal('15000.00'),
            premium=Decimal('25.00'),
            underwriter_cover=Decimal('15000.00'),
            underwriter_premium=Decimal('12.00'),
        )

        self.member = Member.objects.create(
            first_name='Sipho',
            last_name='Dlamini',
            id_number='9001015009086',
            gender='Male',
            date_of_birth=date(1990, 1, 1),
            phone_number='0821234567',
            email='sipho@example.com',
        )
        self.policy = Policy.objects.create(
            member=self.member,
            scheme=self.scheme_a,
            plan=self.plan_a,
            policy_number='SFS00500',
            membership_number='SFS00500',
            underwriter_policy_number='CL-2026-50500',
            status='active',
            start_date=date(2025, 1, 1),
            inception_date=date(2025, 2, 1),
            cover_date=date(2025, 8, 1),
            payment_method='BANK_TRANSFER',
            cover_amount=Decimal('30000.00'),
            premium_amount=Decimal('180.00'),
        )
        self.child = Dependent.objects.create(
            policy=self.policy,
            relationship='Child',
            first_name='Junior',
            last_name='Dlamini',
            gender='Male',
            date_of_birth=date(2015, 5, 1),
        )
        self.payment = Payment.objects.create(
            member=self.member,
            policy=self.policy,
            amount=Decimal('180.00'),
            date=date(2026, 6, 1),
            payment_method='BANK_TRANSFER',
            status='COMPLETED',
        )

        self.claims_officer = User.objects.create_user(username='claims_off', password='password123')
        self.claims_officer.groups.add(self.g_claims)

        self.branch_owner = User.objects.create_user(
            username='kzn_owner_s4', password='password123', branch=self.branch_a
        )
        self.branch_owner.groups.add(self.g_branch_owner)

        self.scheme_manager = User.objects.create_user(
            username='sfs_mgr_s4', password='password123', branch=self.branch_a
        )
        self.scheme_manager.groups.add(self.g_scheme_mgr)
        self.scheme_manager.assigned_schemes.add(self.scheme_a)

    # ── 1. Plan Creator Locked to Branch Owner & Above ────────────────────────
    def test_plan_creator_blocks_scheme_managers_and_scopes_branch_owners(self):
        # Scheme Manager gets 403 on Plan List, Create, Edit, and Import
        self.client.force_login(self.scheme_manager)
        for url in (
            reverse('settings:plan'),
            reverse('settings:plan_create'),
            reverse('settings:plan_edit', args=[self.plan_a.pk]),
            reverse('settings:plan_import'),
        ):
            self.assertEqual(self.client.get(url).status_code, 403, msg=f"Expected 403 for Scheme Manager on {url}")

        # Branch Owner CAN edit their own branch's plan, but gets 403 on another branch's plan
        self.client.force_login(self.branch_owner)
        self.assertEqual(self.client.get(reverse('settings:plan_edit', args=[self.plan_a.pk])).status_code, 200)
        self.assertEqual(self.client.get(reverse('settings:plan_edit', args=[self.plan_b.pk])).status_code, 403)

    # ── 2. Automated Claims Eligibility Engine ────────────────────────────────
    def test_claim_eligibility_rules_for_waiting_period_accidental_waiver_and_tiers(self):
        # Eligible dependent claim after cover_date -> resolves R15,000 child tier cover
        res_ok = evaluate_claim_eligibility(
            policy=self.policy,
            dependent=self.child,
            insured_life_type='child',
            date_of_death=date(2026, 6, 10),
            cause_of_death='natural',
            claim_amount=Decimal('15000.00'),
        )
        self.assertTrue(res_ok['eligible'])
        self.assertEqual(res_ok['status_label'], 'ELIGIBLE')
        self.assertEqual(res_ok['suggested_cover'], '15000.00')

        # Natural death BEFORE cover_date -> INELIGIBLE (waiting period fail)
        res_wait_fail = evaluate_claim_eligibility(
            policy=self.policy,
            dependent=None,
            date_of_death=date(2025, 4, 15),
            cause_of_death='natural',
            claim_amount=Decimal('30000.00'),
        )
        self.assertFalse(res_wait_fail['eligible'])
        wait_chk = next(c for c in res_wait_fail['checks'] if c['code'] == 'waiting_period')
        self.assertEqual(wait_chk['status'], 'FAIL')

        # Accidental death BEFORE cover_date -> waiting period WAIVED (PASS)
        res_acc = evaluate_claim_eligibility(
            policy=self.policy,
            dependent=None,
            date_of_death=date(2025, 4, 15),
            cause_of_death='accidental',
            claim_amount=Decimal('30000.00'),
        )
        acc_chk = next(c for c in res_acc['checks'] if c['code'] == 'waiting_period')
        self.assertEqual(acc_chk['status'], 'PASS')

    # ── 3. End-to-End Claim Submission, Assessment, Payout & RBAC ─────────────
    def test_end_to_end_dependent_claim_submission_approval_and_settlement(self):
        # Scheme Manager loads insured lives API and submits a Child dependent claim
        self.client.force_login(self.scheme_manager)
        api_resp = self.client.get(reverse('claims:policy_lives_api', args=[self.policy.id]))
        self.assertEqual(api_resp.status_code, 200)
        lives = api_resp.json()['lives']
        self.assertEqual(len(lives), 2)
        self.assertEqual(lives[1]['cover'], '15000.00')

        doc = SimpleUploadedFile('death_cert.pdf', b'%PDF-1.4 fake cert', content_type='application/pdf')
        resp_sub = self.client.post(
            reverse('claims:submit_for_policy', args=[self.policy.id]),
            {
                'policy': self.policy.id,
                'dependent': self.child.id,
                'insured_life_type': 'child',
                'deceased_name': 'Junior Dlamini',
                'date_of_death': '2026-06-10',
                'cause_of_death': 'natural',
                'claim_type': 'funeral',
                'amount': '15000.00',
                'description': 'Child funeral claim with DHA-5 certificate attached.',
                'claimant_name': 'Sipho Dlamini',
                'claimant_relationship': 'Parent',
                'claimant_phone': '0821234567',
                'payout_bank_name': 'FNB',
                'payout_account_number': '62000998877',
                'document_type': 'death_certificate',
                'document': doc,
            },
        )
        self.assertEqual(resp_sub.status_code, 302)
        claim = Claim.objects.latest('id')
        self.assertTrue(claim.claim_number.startswith('CLM-'))
        self.assertEqual(claim.policy, self.policy)
        self.assertEqual(claim.dependent, self.child)
        self.assertEqual(claim.eligibility_snapshot.get('status_label'), 'ELIGIBLE')
        self.assertEqual(ClaimDocument.objects.filter(claim=claim, document_type='death_certificate').count(), 1)

        # Scheme Manager CANNOT approve claims (403)
        resp_mgr_403 = self.client.post(
            reverse('claims:assess', args=[claim.pk]),
            {'action': 'approve', 'approved_amount': '15000.00'},
        )
        self.assertEqual(resp_mgr_403.status_code, 403)

        # Claims Officer reviews, approves, and marks paid (with SMS)
        self.client.force_login(self.claims_officer)
        self.assertEqual(self.client.get(reverse('claims:detail', args=[claim.pk])).status_code, 200)

        self.client.post(reverse('claims:assess', args=[claim.pk]), {'action': 'start_review'})
        claim.refresh_from_db()
        self.assertEqual(claim.status, Claim.UNDER_REVIEW)

        self.client.post(
            reverse('claims:assess', args=[claim.pk]),
            {'action': 'approve', 'approved_amount': '15000.00', 'assessment_notes': 'All documents verified.'},
        )
        claim.refresh_from_db()
        self.assertEqual(claim.status, Claim.APPROVED)
        self.assertEqual(claim.approved_amount, Decimal('15000.00'))

        with patch.dict('os.environ', {'OTP_TEST_MODE': 'True'}):
            self.client.post(
                reverse('claims:assess', args=[claim.pk]),
                {'action': 'mark_paid', 'payout_reference': 'FNB-CLM-001', 'notify_sms': '1'},
            )
        claim.refresh_from_db()
        self.policy.refresh_from_db()
        self.assertEqual(claim.status, Claim.PAID)
        self.assertEqual(claim.payout_reference, 'FNB-CLM-001')
        # Dependent claim keeps main policy active (only Main Member death marks policy 'claimed')
        self.assertEqual(self.policy.status, 'active')
        self.assertTrue(SMSLog.objects.filter(policy=self.policy).exists())
        self.assertTrue(PolicyNote.objects.filter(policy=self.policy, tags='claim').exists())

    def test_main_member_paid_claim_marks_policy_claimed(self):
        claim = Claim.objects.create(
            policy=self.policy,
            member=self.member,
            insured_life_type='main_member',
            claim_type='funeral',
            amount=Decimal('30000.00'),
            description='Main member funeral claim.',
            submitted_by=self.claims_officer,
        )
        claim.approve(user=self.claims_officer, approved_amount=Decimal('30000.00'))
        claim.mark_paid(user=self.claims_officer, payout_reference='FNB-MAIN-999')
        self.policy.refresh_from_db()
        self.assertEqual(self.policy.status, 'claimed')
