import io

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase

from branches.models import Branch
from claims.models import Claim
from config.permissions import get_user_schemes
from members.models import Policy
from payments.models import Payment
from schemes.management.commands.seed_demo_training_scheme import (
    DEMO_BRANCH_CODE,
    DEMO_SCHEME_NAME,
    DEMO_USERNAME,
)
from schemes.models import Plan, Scheme

User = get_user_model()


class SeedDemoTrainingSchemeTests(TestCase):
    def test_dry_run_apply_isolation_and_reset(self):
        # 1. Dry-run creates nothing
        call_command('seed_demo_training_scheme', stdout=io.StringIO())
        self.assertFalse(Branch.objects.filter(code=DEMO_BRANCH_CODE).exists())

        # 2. Apply creates isolated Training Demo branch, scheme, user, 8 plans, 12 policies, payments, 2 claims
        call_command('seed_demo_training_scheme', apply=True, stdout=io.StringIO())
        branch = Branch.objects.get(code=DEMO_BRANCH_CODE)
        scheme = Scheme.objects.get(branch=branch, name=DEMO_SCHEME_NAME)
        demo_user = User.objects.get(username=DEMO_USERNAME)

        self.assertEqual(Plan.objects.filter(scheme=scheme).count(), 8)
        self.assertEqual(Policy.objects.filter(scheme=scheme).count(), 12)
        self.assertGreaterEqual(Payment.objects.filter(policy__scheme=scheme).count(), 15)
        self.assertEqual(Claim.objects.filter(policy__scheme=scheme).count(), 2)

        # Scheme Manager is strictly isolated to ONLY the Demo scheme
        visible_schemes = list(get_user_schemes(demo_user))
        self.assertEqual(visible_schemes, [scheme])

        # 3. Reset cleanly rebuilds without duplicates
        call_command('seed_demo_training_scheme', reset=True, apply=True, stdout=io.StringIO())
        self.assertEqual(Plan.objects.filter(scheme=scheme).count(), 8)
        self.assertEqual(Policy.objects.filter(scheme=scheme).count(), 12)
        self.assertEqual(Claim.objects.filter(policy__scheme=scheme).count(), 2)
