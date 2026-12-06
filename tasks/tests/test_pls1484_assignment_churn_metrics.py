"""PLS-1484 P1 (shadow): assignment churn / owner-tenure / time-to-claim
telemetry — the queue-mode pilot baseline. No behaviour change; the family is
always rendered (zero-filled) so an absent series is not mistaken for no
churn."""

import datetime

from django.test import TestCase
from django.utils import timezone

from tasks.models import Item, ItemActivity, Project
from tasks.services.assignment_churn_metrics import (
    _actor_class,
    _percentile,
    collect_assignment_churn_events,
    collect_owner_tenure_samples,
    collect_time_to_claim_samples,
    render_assignment_churn_metrics,
)


def _activity(item, action, user_email, created_at=None, **kw):
    a = ItemActivity.objects.create(
        item=item, action=action, user_id=1, user_email=user_email, **kw,
    )
    if created_at is not None:
        ItemActivity.objects.filter(pk=a.pk).update(created_at=created_at)
        a.refresh_from_db()
    return a


class AssignmentChurnMetricTests(TestCase):
    def setUp(self):
        self.proj = Project.objects.create(
            name='CHURN', key='CHURN', org_id=1, access_level='open')
        self.now = timezone.now()

    def test_actor_class_shapes(self):
        self.assertEqual(_actor_class('system@pulse'), 'system')
        self.assertEqual(_actor_class('x@pulse'), 'system')
        self.assertEqual(_actor_class('riku@agents.shizuha.io'), 'agent')
        self.assertEqual(_actor_class('zen@shizuha.com'), 'human')
        self.assertEqual(_actor_class('weird@x.test'), 'other')
        self.assertEqual(_actor_class(''), 'unknown')

    def test_percentile_empty_and_basics(self):
        self.assertIsNone(_percentile([], '0.5'))
        self.assertEqual(_percentile([3.0], '0.99'), 3.0)
        vals = [float(i) for i in range(101)]
        self.assertEqual(_percentile(vals, '0.5'), 50.0)
        self.assertEqual(_percentile(vals, '0.9'), 90.0)

    def test_churn_events_labeled_by_team_kind_and_actor(self):
        item = Item.objects.create(
            title='churn probe', mode='task', status='in_progress',
            project=self.proj, assignment_group='engineering')
        _activity(item, 'assigned', 'riku@agents.shizuha.io',
                  created_at=self.now - datetime.timedelta(hours=2))
        _activity(item, 'unassigned', 'zen@shizuha.com',
                  created_at=self.now - datetime.timedelta(hours=1))
        events = collect_assignment_churn_events(window_hours=24)
        keys = {(e['team'], e['kind'], e['actor_class']) for e in events}
        self.assertIn(('engineering', 'assigned', 'agent'), keys)
        self.assertIn(('engineering', 'unassigned', 'human'), keys)
        for e in events:
            self.assertEqual(e['cause'], 'unattributed')

    def test_owner_tenure_uses_earliest_assign_conservatively(self):
        # PLAT-14303 boundary: creating with a nonblank assignee_email arms the
        # guarded assignment write — arm both membership contracts for fixture
        # arming (valid before and after the cure lands).
        from unittest.mock import patch as _patch
        # Email-only identities resolve via get_org_members + alias intersection.
        with _patch('tasks.services.admin_service.admin_service.get_org_members',
                    return_value=[{'user_email': 'riku@agents.shizuha.io'}]), \
             _patch('tasks.services.admin_service.admin_service.is_org_member',
                    return_value=True), \
             _patch('tasks.services.admin_service.admin_service.check_org_membership_strict',
                    return_value={'is_member': True}):
            item = Item.objects.create(
                title='tenure probe', mode='task', status='in_progress',
                project=self.proj, assignee_email='riku@agents.shizuha.io')
        _activity(item, 'assigned', 'riku@agents.shizuha.io',
                  created_at=self.now - datetime.timedelta(hours=5))
        samples = collect_owner_tenure_samples()
        self.assertTrue(samples)
        self.assertGreaterEqual(min(samples), 4.9 * 3600)

    def test_time_to_claim_measured(self):
        # PLAT-14303 boundary: dual-face membership for fixture arming.
        from unittest.mock import patch as _patch
        # Email-only identities resolve via get_org_members + alias intersection.
        with _patch('tasks.services.admin_service.admin_service.get_org_members',
                    return_value=[{'user_email': 'riku@agents.shizuha.io'}]), \
             _patch('tasks.services.admin_service.admin_service.is_org_member',
                    return_value=True), \
             _patch('tasks.services.admin_service.admin_service.check_org_membership_strict',
                    return_value={'is_member': True}):
            item = Item.objects.create(
                title='claim probe', mode='task', status='in_progress',
                project=self.proj, assignee_email='riku@agents.shizuha.io')
        Item.objects.filter(pk=item.pk).update(
            created_at=self.now - datetime.timedelta(hours=3))
        _activity(item, 'assigned', 'riku@agents.shizuha.io',
                  created_at=self.now - datetime.timedelta(hours=2))
        samples = collect_time_to_claim_samples(window_hours=24)
        self.assertTrue(samples)
        # Claim latency = first assigned_at - created_at = 3h - 2h = 1h.
        self.assertGreaterEqual(min(samples), 0.9 * 3600)
        self.assertLessEqual(max(samples), 1.5 * 3600)

    def test_render_zero_filled_and_family_names(self):
        body = render_assignment_churn_metrics()
        self.assertIn('# TYPE pulse_assignment_churn_total counter', body)
        self.assertIn('# TYPE pulse_owner_tenure_seconds gauge', body)
        self.assertIn('# TYPE pulse_time_to_claim_seconds gauge', body)
        for q in ('0.5', '0.9', '0.99'):
            self.assertIn(f'pulse_owner_tenure_seconds{{quantile="{q}"}}', body)
            self.assertIn(f'pulse_time_to_claim_seconds{{quantile="{q}"}}', body)
        self.assertIn('cause="unattributed"', body)
        # House style (PLS-1507): zero-fill when there are no events at all.
        self.assertIn('pulse_assignment_churn_total{team="none"', body)
