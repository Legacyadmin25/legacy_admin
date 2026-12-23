"""
Django management command to seed (or reset) an isolated, scheme-facing
Demo Training Scheme ("Demo Funeral Parlour (Training)") under its own
"Training Demo" branch so trainees can practice every Legacy Core workflow
without ever touching LGGS or TFSG live data.

Usage:
  python manage.py seed_demo_training_scheme              # dry-run preview
  python manage.py seed_demo_training_scheme --apply      # create/update demo scheme
  python manage.py seed_demo_training_scheme --reset --apply  # wipe & rebuild fresh
"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone

from branches.models import Bank, Branch
from claims.models import Claim
from members.models import Beneficiary, Dependent, Member, Policy, PolicyNote
from members.models_public_enrollment import EnrollmentLink
from members.services_policy_pricing import (
    build_statutory_child_tier_specs,
    recalculate_policy_pricing,
)
from payments.models import Payment, PaymentAllocation
from schemes.models import Plan, Scheme
from settings_app.models import Agent, PlanMemberTier

User = get_user_model()

DEMO_BRANCH_NAME = 'Training Demo'
DEMO_BRANCH_CODE = 'DEMO'
DEMO_SCHEME_NAME = 'Demo Funeral Parlour (Training)'
DEMO_SCHEME_PREFIX = 'DEMO'
DEMO_USERNAME = 'demo_manager'


def _make_sa_id(dob: date, *, male: bool = True, seq: int = 1) -> str:
    """Generate a synthetic Luhn-valid 13-digit SA ID number."""
    yymmdd = dob.strftime('%y%m%d')
    ssss = f'{(5000 + seq) if male else (1000 + seq):04d}'
    body = f'{yymmdd}{ssss}08'
    digits = [int(ch) for ch in body]
    odd_sum = sum(digits[0::2])
    even_num = int(''.join(str(d) for d in digits[1::2])) * 2
    even_sum = sum(int(ch) for ch in str(even_num))
    check = (10 - ((odd_sum + even_sum) % 10)) % 10
    return f'{body}{check}'


DEMO_PLAN_SPECS = [
    {
        'code': 'DEMOSM1864R15K',
        'name': 'DEMO SINGLE MEMBER - (18 - 64) - R15 000',
        'group': 'DEMO SINGLE MEMBERS',
        'underwriter': 'DEMO UNDERWRITER',
        'policy_type': 'cash',
        'cover': Decimal('15000.00'),
        'uw': Decimal('39.75'),
        'binder': Decimal('52.00'),
        'wholesale': Decimal('65.00'),
        'retail': Decimal('95.00'),
        'age_from': 18,
        'age_to': 64,
        'spouses': 0,
        'children': 0,
        'extended': 20,
        'waiting': 3,
        'with_paid_ext': True,
    },
    {
        'code': 'DEMOSM6574R15K',
        'name': 'DEMO SINGLE MEMBER - (65 - 74) - R15 000',
        'group': 'DEMO SINGLE MEMBERS',
        'underwriter': 'DEMO UNDERWRITER',
        'policy_type': 'cash',
        'cover': Decimal('15000.00'),
        'uw': Decimal('109.06'),
        'binder': Decimal('142.00'),
        'wholesale': Decimal('160.00'),
        'retail': Decimal('210.00'),
        'age_from': 65,
        'age_to': 74,
        'spouses': 0,
        'children': 0,
        'extended': 20,
        'waiting': 3,
        'with_paid_ext': True,
    },
    {
        'code': 'DEMOMS1864R20K',
        'name': 'DEMO MEMBER & SPOUSE - (18 - 64) - R20 000',
        'group': 'DEMO MEMBER & SPOUSE',
        'underwriter': 'DEMO UNDERWRITER',
        'policy_type': 'cash',
        'cover': Decimal('20000.00'),
        'uw': Decimal('84.79'),
        'binder': Decimal('110.00'),
        'wholesale': Decimal('130.00'),
        'retail': Decimal('175.00'),
        'age_from': 18,
        'age_to': 64,
        'spouses': 1,
        'children': 0,
        'extended': 20,
        'waiting': 3,
        'with_paid_ext': True,
    },
    {
        'code': 'DEMOSP1864R20K',
        'name': 'DEMO SINGLE PARENT - (18 - 64) - R20 000',
        'group': 'DEMO SINGLE PARENT',
        'underwriter': 'DEMO UNDERWRITER',
        'policy_type': 'cash',
        'cover': Decimal('20000.00'),
        'uw': Decimal('79.49'),
        'binder': Decimal('103.00'),
        'wholesale': Decimal('120.00'),
        'retail': Decimal('165.00'),
        'age_from': 18,
        'age_to': 64,
        'spouses': 0,
        'children': 6,
        'extended': 20,
        'waiting': 3,
        'with_paid_ext': True,
    },
    {
        'code': 'DEMOFAM1864R25K',
        'name': 'DEMO FAMILY PLAN - (18 - 64) - R25 000',
        'group': 'DEMO FAMILY',
        'underwriter': 'DEMO UNDERWRITER',
        'policy_type': 'cash',
        'cover': Decimal('25000.00'),
        'uw': Decimal('158.98'),
        'binder': Decimal('207.00'),
        'wholesale': Decimal('235.00'),
        'retail': Decimal('295.00'),
        'age_from': 18,
        'age_to': 64,
        'spouses': 1,
        'children': 6,
        'extended': 20,
        'waiting': 3,
        'with_paid_ext': True,
    },
    {
        'code': 'DEMOFAM6574R25K',
        'name': 'DEMO FAMILY PLAN - (65 - 74) - R25 000',
        'group': 'DEMO FAMILY',
        'underwriter': 'DEMO UNDERWRITER',
        'policy_type': 'cash',
        'cover': Decimal('25000.00'),
        'uw': Decimal('436.25'),
        'binder': Decimal('567.00'),
        'wholesale': Decimal('610.00'),
        'retail': Decimal('695.00'),
        'age_from': 65,
        'age_to': 74,
        'spouses': 1,
        'children': 6,
        'extended': 20,
        'waiting': 3,
        'with_paid_ext': True,
    },
    {
        'code': 'DEMOM61864R30K',
        'name': 'DEMO MEMBER + 6 PLAN - (18 - 64) - R30 000',
        'group': 'DEMO MEMBER + 6',
        'underwriter': 'DEMO UNDERWRITER',
        'policy_type': 'cash',
        'cover': Decimal('30000.00'),
        'uw': Decimal('215.00'),
        'binder': Decimal('237.00'),
        'wholesale': Decimal('405.00'),
        'retail': Decimal('480.00'),
        'age_from': 18,
        'age_to': 64,
        'spouses': 1,
        'children': 6,
        'extended': 6,
        'spouse_counts_as_ext': True,
        'total_ext_spouse': 6,
        'waiting': 6,
        'with_paid_ext': False,
    },
    {
        'code': 'DEMOGOLDSRV15K',
        'name': 'DEMO GOLD SERVICE PLAN - (18 - 64) - R15 000',
        'group': 'DEMO SERVICE PLANS',
        'underwriter': 'DEMO UNDERWRITER',
        'policy_type': 'service',
        'cover': Decimal('15000.00'),
        'uw': Decimal('95.00'),
        'binder': Decimal('124.00'),
        'wholesale': Decimal('145.00'),
        'retail': Decimal('195.00'),
        'age_from': 18,
        'age_to': 64,
        'spouses': 1,
        'children': 6,
        'extended': 0,
        'waiting': 6,
        'description': 'Casket, hearse, family car, tent, 50 chairs, grocery benefit, and R2,500 cash payout.',
        'cash_payout': Decimal('2500.00'),
        'with_paid_ext': False,
    },
]

DEMO_EXTENDED_ADDONS = [
    ('Extended Child', 0, 17, Decimal('10000.00'), Decimal('5.88'), Decimal('8.00'), Decimal('12.00')),
    ('Extended Child', 0, 17, Decimal('15000.00'), Decimal('8.82'), Decimal('11.00'), Decimal('16.00')),
    ('Extended', 18, 64, Decimal('10000.00'), Decimal('32.06'), Decimal('42.00'), Decimal('55.00')),
    ('Extended', 18, 64, Decimal('15000.00'), Decimal('48.09'), Decimal('63.00'), Decimal('80.00')),
    ('Extended', 18, 64, Decimal('20000.00'), Decimal('64.12'), Decimal('83.00'), Decimal('105.00')),
    ('Extended', 65, 74, Decimal('10000.00'), Decimal('87.43'), Decimal('114.00'), Decimal('140.00')),
    ('Extended', 65, 74, Decimal('15000.00'), Decimal('131.15'), Decimal('170.00'), Decimal('205.00')),
    ('Extended', 75, 80, Decimal('10000.00'), Decimal('199.39'), Decimal('259.00'), Decimal('310.00')),
]


class Command(BaseCommand):
    help = 'Seed (or reset) an isolated Demo Training Scheme with realistic fake policies, payments, and claims.'

    def add_arguments(self, parser):
        parser.add_argument(
            '--password',
            default='DemoTrain2026!',
            help='Password for the demo_manager Scheme Manager login (default: DemoTrain2026!).',
        )
        parser.add_argument(
            '--reset',
            action='store_true',
            help='Delete existing Training Demo policies/claims/payments/plans before rebuilding fresh.',
        )
        parser.add_argument(
            '--apply',
            action='store_true',
            help='Persist changes to the database (default is dry-run with rollback).',
        )

    def handle(self, *args, **options):
        password = options['password'] or 'DemoTrain2026!'
        reset = bool(options['reset'])
        apply = bool(options['apply'])

        mode = 'APPLY' if apply else 'DRY-RUN'
        self.stdout.write(self.style.NOTICE(f'=== Seed Demo Training Scheme ({mode}) ==='))

        def _execute():
            bank = Bank.objects.first()
            if not bank:
                bank = Bank.objects.create(name='FNB', branch_code='250655')

            branch, _ = Branch.objects.get_or_create(
                code=DEMO_BRANCH_CODE,
                defaults={'name': DEMO_BRANCH_NAME, 'bank': bank},
            )
            if branch.name != DEMO_BRANCH_NAME:
                branch.name = DEMO_BRANCH_NAME
                branch.save(update_fields=['name'])

            scheme, _ = Scheme.objects.get_or_create(
                branch=branch,
                name=DEMO_SCHEME_NAME,
                defaults={
                    'prefix': DEMO_SCHEME_PREFIX,
                    'registration_no': 'DEMO-REG-2026',
                    'fsp_number': 'DEMO-FSP-0001',
                    'email': 'training@demo-parlour.local',
                    'phone': '0110009999',
                    'debit_order_no': 'DEMO-DO-01',
                    'bank': bank,
                    'account_no': '62000000001',
                    'active': True,
                    'bypass_otp': True,
                    'allow_direct_retail_pricing': True,
                },
            )
            scheme.bypass_otp = True
            scheme.allow_direct_retail_pricing = True
            scheme.active = True
            scheme.save(update_fields=['bypass_otp', 'allow_direct_retail_pricing', 'active'])

            if reset:
                old_member_ids = list(
                    Policy.objects.filter(scheme=scheme).values_list('member_id', flat=True)
                )
                Claim.objects.filter(policy__scheme=scheme).delete()
                PaymentAllocation.objects.filter(scheme=scheme).delete()
                Payment.objects.filter(policy__scheme=scheme).delete()
                Policy.objects.filter(scheme=scheme).delete()
                if old_member_ids:
                    Member.objects.filter(pk__in=old_member_ids, policies__isnull=True).delete()
                Plan.objects.filter(scheme=scheme).delete()
                self.stdout.write('Reset existing Demo Training Scheme data.')

            # 1. Scheme Manager user (isolated strictly to Demo Funeral Parlour)
            sm_group, _ = Group.objects.get_or_create(name='Scheme Manager')
            demo_user, user_created = User.objects.get_or_create(
                username=DEMO_USERNAME,
                defaults={
                    'first_name': 'Demo',
                    'last_name': 'Trainer',
                    'email': 'demo_manager@demo-parlour.local',
                    'branch': branch,
                    'is_active': True,
                },
            )
            demo_user.branch = branch
            demo_user.is_staff = False
            demo_user.is_superuser = False
            demo_user.is_active = True
            demo_user.set_password(password)
            demo_user.save()
            demo_user.groups.set([sm_group])
            demo_user.assigned_schemes.set([scheme])

            # 2. Demo Agents + Active Enrollment Links
            agents_data = [
                ('Thandi', 'Dlamini', '0820009001', 'thandi.demo@demo-parlour.local', 'demo-thandi-link'),
                ('Sipho', 'Mokoena', '0820009002', 'sipho.demo@demo-parlour.local', 'demo-sipho-link'),
            ]
            agents = []
            for fname, lname, phone, email, link_token in agents_data:
                agent, _ = Agent.objects.get_or_create(
                    scheme=scheme,
                    email=email,
                    defaults={
                        'full_name': fname,
                        'surname': lname,
                        'contact_number': phone,
                        'commission_percentage': 10.0,
                        'address1': '12 Training Street',
                        'address2': 'Demo Office Park',
                        'address3': 'Johannesburg',
                    },
                )
                agents.append(agent)
                EnrollmentLink.objects.get_or_create(
                    token=link_token,
                    defaults={
                        'scheme': scheme,
                        'branch': branch,
                        'agent': agent,
                        'is_active': True,
                        'created_by': demo_user,
                    },
                )

            # 3. Demo Plans + Member Tiers
            plans_by_code: dict[str, Plan] = {}
            for spec in DEMO_PLAN_SPECS:
                plan, _ = Plan.objects.update_or_create(
                    scheme=scheme,
                    template_code=spec['code'],
                    defaults={
                        'name': spec['name'],
                        'plan_type_group': spec['group'],
                        'description': spec.get('description', f"Training demo plan — {spec['name']}"),
                        'policy_type': spec['policy_type'],
                        'underwriter': spec['underwriter'],
                        'is_master_template': False,
                        'is_wholesale': False,
                        'catalog_scope': 'branch',
                        'main_cover': spec['cover'],
                        'main_uw_cover': spec['cover'],
                        'main_uw_premium': spec['uw'],
                        'binder_rate': spec['binder'],
                        'wholesale_rate': spec['wholesale'],
                        'main_premium': spec['retail'],
                        'premium': spec['retail'],
                        'cash_payout': spec.get('cash_payout', Decimal('0.00')),
                        'main_age_from': spec['age_from'],
                        'main_age_to': spec['age_to'],
                        'min_age': spec['age_from'],
                        'max_age': spec['age_to'],
                        'dependent_min_age': 0,
                        'dependent_max_age': 85,
                        'waiting_period': spec['waiting'],
                        'lapse_period': 2,
                        'spouses_allowed': spec['spouses'],
                        'children_allowed': spec['children'],
                        'extended_allowed': spec['extended'],
                        'spouse_counts_as_extended': spec.get('spouse_counts_as_ext', False),
                        'total_extended_and_spouse_allowed': spec.get('total_ext_spouse', 0),
                        'is_active': True,
                        'is_diy_visible': True,
                    },
                )
                PlanMemberTier.objects.filter(plan=plan).delete()
                tier_objs = []
                if spec['spouses'] > 0:
                    tier_objs.append(PlanMemberTier(
                        plan=plan, user_type='Spouse', age_from=18, age_to=84,
                        cover=spec['cover'], underwriter_cover=spec['cover'],
                        underwriter_premium=Decimal('0.00'), binder_rate=Decimal('0.00'),
                        wholesale_rate=Decimal('0.00'), premium=Decimal('0.00'),
                    ))
                if spec['children'] > 0:
                    for cspec in build_statutory_child_tier_specs(spec['cover'], spec['cover']):
                        tier_objs.append(PlanMemberTier(
                            plan=plan, user_type='Child',
                            age_from=cspec['age_from'], age_to=cspec['age_to'],
                            cover=cspec['cover_decimal'], underwriter_cover=cspec['uw_cover_decimal'],
                            underwriter_premium=Decimal('0.00'), binder_rate=Decimal('0.00'),
                            wholesale_rate=Decimal('0.00'), premium=Decimal('0.00'),
                        ))
                if spec.get('with_paid_ext'):
                    for utype, af, at, cov, uw_p, b_p, r_p in DEMO_EXTENDED_ADDONS:
                        if cov <= spec['cover']:
                            tier_objs.append(PlanMemberTier(
                                plan=plan, user_type=utype, age_from=af, age_to=at,
                                cover=cov, underwriter_cover=cov,
                                underwriter_premium=uw_p, binder_rate=b_p,
                                wholesale_rate=b_p, premium=r_p,
                            ))
                elif spec['extended'] > 0:
                    tier_objs.append(PlanMemberTier(
                        plan=plan, user_type='Extended', age_from=0, age_to=84,
                        cover=spec['cover'], underwriter_cover=spec['cover'],
                        underwriter_premium=Decimal('0.00'), binder_rate=Decimal('0.00'),
                        wholesale_rate=Decimal('0.00'), premium=Decimal('0.00'),
                    ))
                if tier_objs:
                    PlanMemberTier.objects.bulk_create(tier_objs)
                plans_by_code[spec['code']] = plan

            # 4. 12 Realistic Fake Policies across statuses & scenarios
            today = timezone.now().date()
            cover_month = today.replace(day=1)
            prev_month = (cover_month - timedelta(days=1)).replace(day=1)

            policy_specs = [
                # (pol_no, first, last, age, male, plan_code, status, paid_months, spouse_tuple, children_ages, ext_ages, ben_name)
                ('DEMO0001', 'Lerato', 'Mabaso', 38, False, 'DEMOFAM1864R25K', 'active', [prev_month, cover_month], ('Mandla', 'Mabaso', 40, True), [6, 11, 15], [68], 'Mandla Mabaso'),
                ('DEMO0002', 'Bongani', 'Khumalo', 45, True, 'DEMOFAM1864R25K', 'active', [prev_month, cover_month], ('Nomsa', 'Khumalo', 42, False), [3, 5, 8, 10, 13, 16], [], 'Nomsa Khumalo'),
                ('DEMO0003', 'Precious', 'Ndlovu', 34, False, 'DEMOSP1864R20K', 'active', [prev_month, cover_month], None, [4, 9], [66], 'Gogo Ndlovu'),
                ('DEMO0004', 'Kagiso', 'Molefe', 52, True, 'DEMOMS1864R20K', 'active', [prev_month, cover_month], ('Palesa', 'Molefe', 49, False), [], [], 'Palesa Molefe'),
                ('DEMO0005', 'Zanele', 'Sithole', 29, False, 'DEMOSM1864R15K', 'active', [prev_month, cover_month], None, [], [], 'Thabo Sithole'),
                ('DEMO0006', 'Samuel', 'Botha', 68, True, 'DEMOSM6574R15K', 'active', [prev_month, cover_month], None, [], [], 'Maria Botha'),
                ('DEMO0007', 'Nomvula', 'Zulu', 41, False, 'DEMOM61864R30K', 'active', [prev_month, cover_month], ('Jabulani', 'Zulu', 44, True), [7, 12], [62, 70], 'Jabulani Zulu'),
                ('DEMO0008', 'Pieter', 'Van Der Merwe', 57, True, 'DEMOGOLDSRV15K', 'active', [prev_month], ('Annelize', 'Van Der Merwe', 54, False), [17], [], 'Annelize Van Der Merwe'),
                ('DEMO0009', 'Naledi', 'Phiri', 36, False, 'DEMOFAM1864R25K', 'grace', [prev_month], ('Tshepo', 'Phiri', 39, True), [5], [], 'Tshepo Phiri'),
                ('DEMO0010', 'Vusi', 'Mthembu', 48, True, 'DEMOSM1864R15K', 'lapsed', [], None, [], [], 'Sindi Mthembu'),
                ('DEMO0011', 'Amina', 'Patel', 31, False, 'DEMOSP1864R20K', 'waiting', [cover_month], None, [2, 6], [], 'Yusuf Patel'),
                ('DEMO0012', 'Hendrik', 'Jacobs', 70, True, 'DEMOFAM6574R25K', 'active', [prev_month, cover_month], ('Sarie', 'Jacobs', 67, False), [], [], 'Sarie Jacobs'),
            ]

            created_policies: dict[str, Policy] = {}
            for idx, (pol_no, fn, ln, age, male, pcode, status, paid_months, sp, ch_ages, ext_ages, ben_full) in enumerate(policy_specs, start=1):
                dob = date(today.year - age, ((idx - 1) % 12) + 1, min(25, idx + 2))
                sa_id = _make_sa_id(dob, male=male, seq=idx)
                existing_pol = Policy.objects.filter(scheme=scheme, policy_number=pol_no).select_related('member').first()
                if existing_pol:
                    created_policies[pol_no] = existing_pol
                    continue

                member = Member.objects.create(
                    first_name=fn,
                    last_name=ln,
                    id_number=sa_id,
                    gender='Male' if male else 'Female',
                    date_of_birth=dob,
                    phone_number=f'082000{idx:04d}',
                    email=f'{fn.lower()}.{ln.lower().replace(" ", "")}@demo-client.local',
                    physical_address_line_1=f'{idx * 10} Training Avenue',
                    physical_address_city='Johannesburg',
                    physical_address_postal_code='2001',
                )
                if sp:
                    sp_fn, sp_ln, sp_age, sp_male = sp
                    sp_dob = date(today.year - sp_age, 5, 14)
                    member.spouse_first_name = sp_fn
                    member.spouse_last_name = sp_ln
                    member.spouse_gender = 'Male' if sp_male else 'Female'
                    member.spouse_date_of_birth = sp_dob
                    member.spouse_id_number = _make_sa_id(sp_dob, male=sp_male, seq=100 + idx)
                    member.save()

                plan = plans_by_code[pcode]
                start_dt = today - timedelta(days=30 if status == 'waiting' else 240)
                policy = Policy.objects.create(
                    member=member,
                    scheme=scheme,
                    plan=plan,
                    underwritten_by=agents[idx % len(agents)],
                    policy_number=pol_no,
                    membership_number=pol_no,
                    status=status,
                    start_date=start_dt,
                    inception_date=start_dt,
                    cover_date=start_dt + timedelta(days=90),
                    payment_method='EFT',
                    cover_amount=plan.main_cover,
                    premium_amount=plan.premium,
                    is_complete=True,
                )

                for c_idx, c_age in enumerate(ch_ages, start=1):
                    c_dob = date(today.year - c_age, 4, min(28, c_idx + 3))
                    Dependent.objects.create(
                        policy=policy,
                        first_name=f'Child{c_idx}',
                        last_name=ln,
                        relationship='Child',
                        gender='Female' if c_idx % 2 == 0 else 'Male',
                        date_of_birth=c_dob,
                        id_number=_make_sa_id(c_dob, male=(c_idx % 2 == 1), seq=200 + idx * 10 + c_idx),
                        cover_amount=plan.main_cover * (Decimal('0.25') if c_age <= 5 else (Decimal('0.50') if c_age <= 13 else Decimal('1.00'))),
                        premium_amount=Decimal('0.00'),
                    )

                for e_idx, e_age in enumerate(ext_ages, start=1):
                    e_dob = date(today.year - e_age, 8, min(28, e_idx + 5))
                    ext_tier = PlanMemberTier.objects.filter(
                        plan=plan, user_type='Extended', age_from__lte=e_age, age_to__gte=e_age
                    ).order_by('cover').first()
                    Dependent.objects.create(
                        policy=policy,
                        first_name=f'Extended{e_idx}',
                        last_name=ln,
                        relationship='Extended Family',
                        gender='Female',
                        date_of_birth=e_dob,
                        id_number=_make_sa_id(e_dob, male=False, seq=500 + idx * 10 + e_idx),
                        cover_amount=ext_tier.cover if ext_tier else Decimal('10000.00'),
                        premium_amount=ext_tier.premium if ext_tier else Decimal('0.00'),
                    )

                ben_parts = ben_full.split()
                Beneficiary.objects.create(
                    policy=policy,
                    first_name=ben_parts[0],
                    last_name=' '.join(ben_parts[1:]) or ln,
                    relationship_to_main_member='Spouse' if sp else 'Relative',
                    share=100,
                )

                pricing = recalculate_policy_pricing(policy, save=True)
                PolicyNote.objects.create(
                    policy=policy,
                    created_by=demo_user,
                    content=f'Training demo policy seeded on {plan.name} (status: {status}).',
                    category='general',
                )

                for pm in paid_months:
                    pay = Payment.objects.create(
                        member=member,
                        policy=policy,
                        amount=pricing['total_premium'],
                        date=pm + timedelta(days=3),
                        payment_method='EFT',
                        status='COMPLETED',
                        reference_number=f'DEMO-PAY-{pol_no}-{pm.strftime("%Y%m")}',
                        created_by=demo_user,
                    )
                    PaymentAllocation.objects.create(
                        payment=pay,
                        member=member,
                        policy=policy,
                        scheme=scheme,
                        branch=branch,
                        plan=plan,
                        agent=policy.underwritten_by,
                        coverage_month=pm,
                        allocated_amount=pricing['total_premium'],
                        underwriter_premium=plan.main_uw_premium,
                        binder_rate=plan.effective_binder_rate,
                        wholesale_rate_snapshot=plan.effective_wholesale_rate,
                        allocation_status='ALLOCATED',
                        created_by=demo_user,
                    )

                created_policies[pol_no] = policy

            # 5. Two Sample Claims (1 pending, 1 approved)
            if 'DEMO0001' in created_policies and not Claim.objects.filter(policy=created_policies['DEMO0001']).exists():
                p1 = created_policies['DEMO0001']
                ext_dep = p1.dependents.filter(relationship='Extended Family').first()
                Claim.objects.create(
                    policy=p1,
                    member=p1.member,
                    dependent=ext_dep,
                    insured_life_type='extended',
                    deceased_name=f'{ext_dep.first_name} {ext_dep.last_name}' if ext_dep else 'Extended Member',
                    date_of_death=today - timedelta(days=5),
                    cause_of_death='natural',
                    claim_type='funeral',
                    amount=ext_dep.cover_amount if ext_dep else Decimal('10000.00'),
                    description='Training demo pending claim — ready for assessment walkthrough.',
                    claimant_name=f'{p1.member.first_name} {p1.member.last_name}',
                    claimant_relationship='Main Member',
                    claimant_phone=p1.member.phone_number or '0820000001',
                    status=Claim.PENDING,
                    submitted_by=demo_user,
                )

            if 'DEMO0006' in created_policies and not Claim.objects.filter(policy=created_policies['DEMO0006']).exists():
                p6 = created_policies['DEMO0006']
                Claim.objects.create(
                    policy=p6,
                    member=p6.member,
                    insured_life_type='main',
                    deceased_name=f'{p6.member.first_name} {p6.member.last_name}',
                    date_of_death=today - timedelta(days=14),
                    cause_of_death='natural',
                    claim_type='funeral',
                    amount=p6.cover_amount,
                    approved_amount=p6.cover_amount,
                    description='Training demo approved claim — ready for payout walkthrough.',
                    claimant_name='Maria Botha',
                    claimant_relationship='Beneficiary',
                    claimant_phone='0820000006',
                    status=Claim.APPROVED,
                    submitted_by=demo_user,
                    assessed_by=demo_user,
                    assessed_at=timezone.now(),
                    assessment_notes='All documents verified (demo).',
                )

            self.stdout.write(
                f'Branch: {branch.name} ({branch.code}) | Scheme: {scheme.name}\n'
                f'Scheme Manager Login: username="{DEMO_USERNAME}" | password="{password}"\n'
                f'Plans: {Plan.objects.filter(scheme=scheme).count()} | '
                f'Agents: {Agent.objects.filter(scheme=scheme).count()} | '
                f'Policies: {Policy.objects.filter(scheme=scheme).count()} | '
                f'Payments: {Payment.objects.filter(policy__scheme=scheme).count()} | '
                f'Claims: {Claim.objects.filter(policy__scheme=scheme).count()}'
            )

        if apply:
            with transaction.atomic():
                _execute()
            self.stdout.write(self.style.SUCCESS('\nAPPLIED: Demo Training Scheme is ready.'))
        else:
            with transaction.atomic():
                _execute()
                transaction.set_rollback(True)
            self.stdout.write(self.style.WARNING(
                '\nDRY-RUN COMPLETE (all changes rolled back). Re-run with --apply to persist.'
            ))
