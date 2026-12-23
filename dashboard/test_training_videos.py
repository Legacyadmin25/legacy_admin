from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase
from django.urls import reverse

from settings_app.models import TrainingVideo

User = get_user_model()


class TrainingVideosViewTests(TestCase):
    def setUp(self):
        self.admin_group, _ = Group.objects.get_or_create(name='Administrator')
        self.scheme_group, _ = Group.objects.get_or_create(name='Scheme Manager')

        self.admin = User.objects.create_superuser(
            username='tv_admin', email='tv_admin@example.com', password='Password123!'
        )
        self.admin.groups.add(self.admin_group)

        self.scheme_mgr = User.objects.create_user(
            username='tv_scheme', email='tv_scheme@example.com', password='Password123!'
        )
        self.scheme_mgr.groups.add(self.scheme_group)

    def test_training_videos_seed_role_filter_and_youtube_embed_save(self):
        url = reverse('dashboard:training_videos')

        # 1. Admin visits -> auto-seeds all 7 videos and can save YouTube links
        self.client.force_login(self.admin)
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(TrainingVideo.objects.count(), 7)
        self.assertContains(resp, 'Manage YouTube Links')
        self.assertContains(resp, 'Branch &amp; Admin')

        v1 = TrainingVideo.objects.get(slug='scheme-manager-full-tour')
        post_resp = self.client.post(url, {f'youtube_url_{v1.pk}': 'https://youtu.be/dQw4w9WgXcQ'})
        self.assertEqual(post_resp.status_code, 302)
        v1.refresh_from_db()
        self.assertEqual(v1.youtube_video_id, 'dQw4w9WgXcQ')
        self.assertEqual(v1.youtube_embed_url, 'https://www.youtube-nocookie.com/embed/dQw4w9WgXcQ?rel=0')

        # 2. Scheme Manager sees Scheme/Agent videos + embedded player, NOT Branch/Admin video or Manage form
        self.client.force_login(self.scheme_mgr)
        sm_resp = self.client.get(url)
        self.assertEqual(sm_resp.status_code, 200)
        self.assertContains(sm_resp, 'youtube-nocookie.com/embed/dQw4w9WgXcQ')
        self.assertNotContains(sm_resp, 'Manage YouTube Links')
        self.assertNotContains(sm_resp, 'AI Branch Importer &amp; Central Plan Catalog')
