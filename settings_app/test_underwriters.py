import json
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from branches.models import Bank, Branch
from schemes.models import Plan, Scheme
from settings_app.models import Underwriter


class UnderwriterModalCrudTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(
            username='uw_tester',
            password='password123',
            is_superuser=True,
            is_staff=True,
        )
        self.client.force_login(self.user)
        self.uw = Underwriter.objects.create(
            name='Clientele',
            fsp_number='15268',
            contact_person='Thabo Mokoena',
            email='thabo@clientele.co.za',
        )

    def test_underwriter_list_htmx_partial_uses_delegated_modal_triggers_and_outerhtml(self):
        resp = self.client.get(
            reverse('settings:underwriter'),
            HTTP_HOST='localhost',
            HTTP_HX_REQUEST='true',
        )
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode('utf-8')
        self.assertNotIn('<html', html.lower())
        self.assertIn('data-open-underwriter-modal="underwriter-modal"', html)
        self.assertIn('data-open-underwriter-modal="delete-modal"', html)
        self.assertIn('hx-swap="outerHTML"', html)
        self.assertIn(reverse('settings:underwriter_edit', args=[self.uw.pk]), html)

    def test_underwriter_create_htmx_valid_and_invalid(self):
        add_url = reverse('settings:underwriter_add')
        get_resp = self.client.get(add_url, HTTP_HOST='localhost', HTTP_HX_REQUEST='true')
        self.assertEqual(get_resp.status_code, 200)

        bad_resp = self.client.post(
            add_url,
            {'name': '', 'fsp_number': ''},
            HTTP_HOST='localhost',
            HTTP_HX_REQUEST='true',
        )
        self.assertEqual(bad_resp.status_code, 422)
        self.assertTrue(bad_resp.headers.get('X-Form-Errors'))
        self.assertContains(bad_resp, 'underwriter-error-summary', status_code=422)

        ok_resp = self.client.post(
            add_url,
            {'name': 'Old Mutual', 'fsp_number': '185'},
            HTTP_HOST='localhost',
            HTTP_HX_REQUEST='true',
        )
        self.assertEqual(ok_resp.status_code, 204)
        trigger = json.loads(ok_resp.headers.get('HX-Trigger', '{}'))
        self.assertIn('underwriterSaved', trigger)
        created = Underwriter.objects.get(name='Old Mutual')
        self.assertTrue(created.is_active)
        self.assertEqual(created.fsp_number, '185')

    def test_underwriter_edit_htmx_get_and_post(self):
        edit_url = reverse('settings:underwriter_edit', args=[self.uw.pk])

        get_resp = self.client.get(edit_url, HTTP_HOST='localhost', HTTP_HX_REQUEST='true')
        self.assertEqual(get_resp.status_code, 200)
        html = get_resp.content.decode('utf-8')
        self.assertIn(edit_url, html)
        self.assertIn('Clientele', html)
        self.assertIn('15268', html)
        self.assertNotIn("document.body.dispatchEvent(new CustomEvent('underwriterSaved'))", html)

        bad_resp = self.client.post(
            edit_url,
            {'name': '', 'fsp_number': '15268'},
            HTTP_HOST='localhost',
            HTTP_HX_REQUEST='true',
        )
        self.assertEqual(bad_resp.status_code, 422)
        self.assertTrue(bad_resp.headers.get('X-Form-Errors'))

        ok_resp = self.client.post(
            edit_url,
            {
                'name': 'Clientele Life',
                'fsp_number': '15268-A',
                'contact_person': 'Lerato Khumalo',
                'email': 'lerato@clientele.co.za',
            },
            HTTP_HOST='localhost',
            HTTP_HX_REQUEST='true',
        )
        self.assertEqual(ok_resp.status_code, 204)
        trigger = json.loads(ok_resp.headers.get('HX-Trigger', '{}'))
        self.assertIn('underwriterSaved', trigger)
        self.assertEqual(trigger['underwriterSaved']['underwriterId'], self.uw.pk)

        self.uw.refresh_from_db()
        self.assertEqual(self.uw.name, 'Clientele Life')
        self.assertEqual(self.uw.fsp_number, '15268-A')
        self.assertEqual(self.uw.contact_person, 'Lerato Khumalo')

    def test_underwriter_delete_modal_full_page_and_plan_protection(self):
        del_url = reverse('settings:underwriter_delete', args=[self.uw.pk])

        htmx_get = self.client.get(del_url, HTTP_HOST='localhost', HTTP_HX_REQUEST='true')
        self.assertEqual(htmx_get.status_code, 200)
        htmx_html = htmx_get.content.decode('utf-8')
        self.assertNotIn('<html', htmx_html.lower())
        self.assertIn('Are you sure you want to delete this underwriter?', htmx_html)
        self.assertIn(del_url, htmx_html)

        full_get = self.client.get(del_url, HTTP_HOST='localhost')
        self.assertEqual(full_get.status_code, 200)
        self.assertIn('Confirm Delete', full_get.content.decode('utf-8'))

        bank = Bank.objects.create(name='FNB', branch_code='250655')
        branch = Branch.objects.create(name='Main Branch', bank=bank, code='MB01')
        scheme = Scheme.objects.create(
            branch=branch,
            name='Test Scheme',
            prefix='TST',
            registration_no='REG-1',
            fsp_number='FSP-1',
            email='scheme@example.com',
            phone='0110001111',
        )
        plan = Plan.objects.create(
            name='Clientele Plan',
            template_code='CNT001',
            scheme=scheme,
            underwriter='clientele',
            policy_type='cash',
            premium=Decimal('150.00'),
            main_premium=Decimal('150.00'),
            main_cover=Decimal('10000.00'),
        )

        blocked_resp = self.client.delete(del_url, HTTP_HOST='localhost', HTTP_HX_REQUEST='true')
        self.assertEqual(blocked_resp.status_code, 409)
        self.assertTrue(Underwriter.objects.filter(pk=self.uw.pk).exists())

        plan.delete()
        ok_resp = self.client.delete(del_url, HTTP_HOST='localhost', HTTP_HX_REQUEST='true')
        self.assertEqual(ok_resp.status_code, 204)
        trigger = json.loads(ok_resp.headers.get('HX-Trigger', '{}'))
        self.assertIn('underwriterDeleted', trigger)
        self.assertFalse(Underwriter.objects.filter(pk=self.uw.pk).exists())
