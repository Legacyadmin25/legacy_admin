from datetime import date
from decimal import Decimal
from io import StringIO

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase

from branches.models import Bank, Branch
from members.models import Member, Policy
from payments.models import PaidPolicyBatch, PaidPolicyEntry, Payment, PaymentAllocation
from schemes.models import Plan, Scheme

User = get_user_model()


class AllocateApexAdditionalPaidPoliciesTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.bank = Bank.objects.create(name='FNB Apex Alloc Test', branch_code='250655')
        cls.branch = Branch.objects.create(
            name='TFSG', bank=cls.bank, code='TFSG', phone='0110000000', physical_address='1 Main St',
        )
        cls.scheme = Scheme.objects.create(
            branch=cls.branch,
            name='Apex Memorial Solutions',
            registration_no='REG-APEX',
            fsp_number='0',
            email='apex@example.com',
            phone='0110000002',
            debit_order_no='DO-APEX',
            account_no='200077',
        )
        cls.plan_parent = Plan.objects.create(
            scheme=cls.scheme,
            name='CNT FAMILY PLAN - (18 - 64) - R30 000',
            template_code='CNTFAM1864R30K',
            underwriter='CLIENTELE',
            policy_type='cash',
            main_cover=Decimal('30000.00'),
            main_uw_premium=Decimal('90.00'),
            binder_rate=Decimal('90.00'),
            wholesale_rate=Decimal('190.00'),
            premium=Decimal('345.00'),
            main_premium=Decimal('345.00'),
        )
        cls.plan_sub = Plan.objects.create(
            scheme=cls.scheme,
            name='CNT SINGLE MEMBER - (18 - 64) - R30 000',
            template_code='CNTSM1864R30K',
            underwriter='CLIENTELE',
            policy_type='cash',
            main_cover=Decimal('30000.00'),
            main_uw_premium=Decimal('45.00'),
            binder_rate=Decimal('45.00'),
            wholesale_rate=Decimal('99.00'),
            premium=Decimal('159.00'),
            main_premium=Decimal('159.00'),
        )
        cls.admin = User.objects.create_superuser(
            username='admin_apex_alloc', email='admin_apex@example.com', password='pw',
        )

    def _make_policy(
        self,
        policy_no,
        first_name,
        last_name,
        id_number,
        plan,
        status='active',
        parent=None,
        base_no=None,
    ):
        member = Member.objects.create(
            first_name=first_name,
            last_name=last_name,
            id_number=id_number,
            gender='Male',
            date_of_birth=date(1970, 1, 1),
            phone_number='0820000001',
        )
        return Policy.objects.create(
            member=member,
            scheme=self.scheme,
            plan=plan,
            policy_number=policy_no,
            membership_number=policy_no,
            unique_policy_number=policy_no,
            base_policy_number=base_no or Policy.extract_base_policy_number(policy_no),
            parent_policy=parent,
            status=status,
            is_complete=True,
            cover_amount=plan.main_cover,
            premium_amount=plan.main_premium,
        )

    def _setup_scenario(self):
        cov = date(2027, 1, 1)

        # 1. TFIB50000577 parent + TFIB50000575-1 sub-policy needing rename & Batch #3 re-match
        p577 = self._make_policy(
            'TFIB50000577', 'Bekuyise', 'Zincume', '7001015000081', self.plan_parent,
        )
        p577_sub = self._make_policy(
            'TFIB50000575-1', 'Sub', 'Zincume', '9001015000082', self.plan_sub,
            parent=p577, base_no='TFIB50000577',
        )

        # 2. Already allocated policy from 50-list (TFIB50000569)
        p569 = self._make_policy(
            'TFIB50000569', 'Mkhulu', 'Mkhonza', '6207295429083', self.plan_parent,
        )
        pay569 = Payment.objects.create(
            member=p569.member,
            policy=p569,
            amount=Decimal('345.00'),
            date=date(2027, 1, 2),
            payment_method='BANK_TRANSFER',
            status='COMPLETED',
            reference_number='BATCH-3-TFIB50000569',
            created_by=self.admin,
        )
        pay569.create_default_allocation(coverage_month=cov, created_by=self.admin)

        # 3. Newly paid policy from 50-list (TFIB50000333) + active split sub-policy
        p333 = self._make_policy(
            'TFIB50000333', 'Pete', 'Gumede', '5504165755089', self.plan_parent,
        )
        p333_sub = self._make_policy(
            'TFIB50000333-1', 'Sub', 'Gumede', '9101015000083', self.plan_sub,
            parent=p333, base_no='TFIB50000333',
        )

        # 4. Cancelled policy from 50-list (TFIB50000334)
        p334 = self._make_policy(
            'TFIB50000334', 'Gloria', 'Tshabalala', '5010200364085', self.plan_parent,
            status='cancelled',
        )

        # 5. Unmatched ref in 50-list (TFIB50000470) whose SA ID matches another Apex policy
        p_hint = self._make_policy(
            'APEX999', 'Joseph', 'Thobela', '6709150267086', self.plan_sub,
        )

        # Batch #3 containing already-matched p569 and previously UNMATCHED TFIB50000577
        batch3 = PaidPolicyBatch.objects.create(
            id=3,
            coverage_month=cov,
            branch=self.branch,
            scheme=self.scheme,
            payment_method='BANK_TRANSFER',
            payment_date=date(2027, 1, 2),
            source_name='Batch 3',
            status='APPLIED',
            created_by=self.admin,
        )
        PaidPolicyEntry.objects.create(
            batch=batch3,
            raw_policy_number='TFIB50000569',
            normalized_base_number='TFIB50000569',
            matched_policy=p569,
            match_status='MATCHED',
            policies_covered_count=1,
            allocated_payment=pay569,
        )
        unmatched_entry = PaidPolicyEntry.objects.create(
            batch=batch3,
            raw_policy_number='TFIB50000577',
            normalized_base_number='TFIB50000577',
            matched_policy=None,
            match_status='UNMATCHED',
            policies_covered_count=0,
        )
        return {
            'cov': cov,
            'p577': p577,
            'p577_sub': p577_sub,
            'p569': p569,
            'p333': p333,
            'p333_sub': p333_sub,
            'p334': p334,
            'p_hint': p_hint,
            'batch3': batch3,
            'unmatched_entry': unmatched_entry,
        }

    def test_dry_run_rolls_back_all_changes(self):
        ctx = self._setup_scenario()
        out = StringIO()
        call_command('allocate_apex_additional_paid_policies', stdout=out)
        text = out.getvalue()

        self.assertIn('DRY-RUN COMPLETE (rolled back)', text)
        self.assertIn('[SUB RENAMED]', text)
        self.assertIn('TFIB50000575-1 -> TFIB50000577-1', text)
        self.assertIn('[REMATCHED+ALLOC]', text)
        self.assertIn('[SKIP ALREADY PAID]', text)
        self.assertIn('[SKIP INACTIVE]', text)
        self.assertIn('ID HINT: APEX999', text)

        ctx['p577_sub'].refresh_from_db()
        ctx['unmatched_entry'].refresh_from_db()
        self.assertEqual(ctx['p577_sub'].policy_number, 'TFIB50000575-1')
        self.assertEqual(ctx['unmatched_entry'].match_status, 'UNMATCHED')
        self.assertEqual(PaidPolicyBatch.objects.count(), 1)
        self.assertEqual(Payment.objects.count(), 1)
        self.assertEqual(PaymentAllocation.objects.count(), 1)

    def test_apply_allocates_renames_skips_and_is_idempotent(self):
        ctx = self._setup_scenario()
        cov = ctx['cov']
        out = StringIO()
        call_command('allocate_apex_additional_paid_policies', apply=True, stdout=out)
        text = out.getvalue()

        self.assertIn('APPLIED:', text)
        self.assertIn('TFIB50000575-1 -> TFIB50000577-1', text)
        self.assertIn('ID HINT: APEX999', text)

        # Sub-policy renamed
        ctx['p577_sub'].refresh_from_db()
        self.assertEqual(ctx['p577_sub'].policy_number, 'TFIB50000577-1')
        self.assertEqual(ctx['p577_sub'].membership_number, 'TFIB50000577-1')
        self.assertEqual(ctx['p577_sub'].unique_policy_number, 'TFIB50000577-1')
        self.assertEqual(ctx['p577_sub'].base_policy_number, 'TFIB50000577')

        # Batch #3 entry rematched & allocated with sub-policy
        ctx['unmatched_entry'].refresh_from_db()
        self.assertEqual(ctx['unmatched_entry'].match_status, 'MATCHED')
        self.assertEqual(ctx['unmatched_entry'].matched_policy_id, ctx['p577'].pk)
        self.assertEqual(
            PaymentAllocation.objects.get(policy=ctx['p577'], coverage_month=cov).allocated_amount,
            Decimal('345.00'),
        )
        self.assertEqual(
            PaymentAllocation.objects.get(policy=ctx['p577_sub'], coverage_month=cov).allocated_amount,
            Decimal('159.00'),
        )

        # Already-paid TFIB50000569 untouched (still 1 allocation) and excluded from new batch
        self.assertEqual(
            PaymentAllocation.objects.filter(policy=ctx['p569'], coverage_month=cov).count(),
            1,
        )
        self.assertEqual(PaidPolicyBatch.objects.count(), 2)
        new_batch = PaidPolicyBatch.objects.exclude(pk=ctx['batch3'].pk).get()
        self.assertEqual(new_batch.payment_method, 'DEBIT_ORDER')
        self.assertEqual(new_batch.status, 'APPLIED')
        self.assertEqual(new_batch.scheme_id, self.scheme.pk)
        self.assertFalse(new_batch.entries.filter(raw_policy_number='TFIB50000569').exists())

        # New policy TFIB50000333 + sub allocated at plan retail rates (NOT combined sheet amount R1090)
        self.assertTrue(new_batch.entries.filter(raw_policy_number='TFIB50000333').exists())
        self.assertEqual(
            PaymentAllocation.objects.get(policy=ctx['p333'], coverage_month=cov).allocated_amount,
            Decimal('345.00'),
        )
        self.assertEqual(
            PaymentAllocation.objects.get(policy=ctx['p333_sub'], coverage_month=cov).allocated_amount,
            Decimal('159.00'),
        )

        # Cancelled TFIB50000334 skipped and remains cancelled
        ctx['p334'].refresh_from_db()
        self.assertEqual(ctx['p334'].status, 'cancelled')
        self.assertFalse(PaymentAllocation.objects.filter(policy=ctx['p334'], coverage_month=cov).exists())

        # Unmatched TFIB50000470 hint policy not allocated automatically
        self.assertFalse(PaymentAllocation.objects.filter(policy=ctx['p_hint'], coverage_month=cov).exists())

        # Idempotent second --apply creates nothing new
        batch_count = PaidPolicyBatch.objects.count()
        payment_count = Payment.objects.count()
        alloc_count = PaymentAllocation.objects.count()
        out2 = StringIO()
        call_command('allocate_apex_additional_paid_policies', apply=True, stdout=out2)
        text2 = out2.getvalue()

        self.assertIn('NewMainAllocated=0', text2)
        self.assertIn('NewSubsAllocated=0', text2)
        self.assertEqual(PaidPolicyBatch.objects.count(), batch_count)
        self.assertEqual(Payment.objects.count(), payment_count)
        self.assertEqual(PaymentAllocation.objects.count(), alloc_count)
