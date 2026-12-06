"""PLS-1542 / PLAT-5206 AC #2: pulse_get_available_transitions must advertise
only transitions the CALLER can execute.

Live failure reproduced by focused QA (hydrogen@shizuha.com, QA seat with no
project membership / roster grants): `pulse_get_available_transitions` on a
security-finding item at `verification` advertised the role-gated `Verify
Fixed` transition with no role-blocked marker. Root cause (source-read):
`_external_mcp_available_transitions` filtered with
`not WorkflowService._check_transition_conditions(t, item, principal)` — the
inverted polarity of the gate whose call sites refuse execution when the
check returns False (docstring: "Returns True if the user passes all
conditions"). The inversion advertised exactly the transitions the caller
CANNOT execute and hid the ones they CAN; a no-identity principal (empty
token ownership) fails every gate and therefore advertised everything.

Fixed polarity: advertisement keeps only transitions the principal passes —
fail-closed for unprivileged and no-identity seats alike.
"""

from unittest.mock import patch

from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APITestCase

from tasks.models import (
    ExternalMcpClient,
    ExternalMcpToken,
    Item,
    Project,
    ProjectMembership,
    Status,
    Workflow,
    WorkflowStatus,
    WorkflowTransition,
)
from tasks.services.workflow_service import WorkflowService


@override_settings(CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}})
class McpTransitionAdvertisementRoleGateTests(APITestCase):
    """PLS-1542: the MCP advertisement mirrors the execution gate polarity."""

    def setUp(self):
        self.verified_status, _ = Status.objects.get_or_create(
            slug='pls1542_verification',
            defaults={'name': 'PLS1542 Verification', 'category': 'in_progress', 'color': '#3b82f6'},
        )
        self.completed_status, _ = Status.objects.get_or_create(
            slug='pls1542_completed',
            defaults={'name': 'PLS1542 Completed', 'category': 'done', 'color': '#10b981'},
        )
        self.workflow = Workflow.objects.create(
            name='PLS1542 Security Finding',
            slug='pls1542-security-finding',
            initial_status=self.verified_status,
        )
        WorkflowStatus.objects.create(workflow=self.workflow, status=self.verified_status, position=0)
        WorkflowStatus.objects.create(workflow=self.workflow, status=self.completed_status, position=1)
        self.verify_fixed = WorkflowTransition.objects.create(
            workflow=self.workflow,
            name='Verify Fixed',
            from_status='pls1542_verification',
            to_status='pls1542_completed',
            allowed_roles=['security'],
            position=1,
        )
        self.project = Project.objects.create(
            name='Pulse PLS1542', key='PLS1542', org_id=1, access_level='open',
        )
        self.item = Item.objects.create(
            mode='task', title='CVE finding cure', project=self.project,
            workflow_name=self.workflow.slug, status='pls1542_verification',
            item_key=self.project.get_next_item_key(),
            assignee_email='ren@agents.shizuha.io',
        )
        # Verifying seat: project-level admin grant satisfies the mapped
        # security→admin role check (PLS-203), exactly like the live roster
        # row the focused QA reproduction refused.
        ProjectMembership.objects.create(
            project=self.project,
            user_id=42,
            user_email='ren@shizuha.com',
            role='admin',
        )

    def make_client(self, raw_token, owner_user_id, owner_email, scopes=('task.read', 'task.write')):
        client_record = ExternalMcpClient.objects.create(
            org_id=1,
            name=f'PLS1542 client {raw_token}',
            owner_user_id=owner_user_id,
            owner_email=owner_email,
            allowed_project_ids=[self.project.id],
            scopes=list(scopes),
            rate_limit_policy={'per_minute': 100},
        )
        ExternalMcpToken.objects.create(
            client=client_record,
            token_hash=ExternalMcpToken.hash_token(raw_token),
            scopes=list(scopes),
            expires_at=timezone.now() + timezone.timedelta(days=1),
        )
        return {'HTTP_AUTHORIZATION': f'Bearer {raw_token}'}

    def advertised_names(self, auth):
        response = self.client.post(
            '/api/external-mcp/call/',
            {'tool': 'pulse_get_available_transitions',
             'arguments': {'task_id': self.item.item_key}},
            format='json',
            **auth,
        )
        self.assertEqual(response.status_code, 200, response.content)
        transitions = response.data['result']['transitions']
        return [t['name'] for t in transitions]

    def test_unprivileged_qa_seat_does_not_see_verify_fixed(self):
        """AC #2 live failure: the QA seat lacking the role must not be
        advertised the gated transition."""
        auth = self.make_client('pls1542-qa', 77, 'hydrogen@shizuha.com')
        names = self.advertised_names(auth)
        self.assertNotIn('Verify Fixed', names)

    def test_verifying_seat_does_see_verify_fixed(self):
        """The seat that CAN execute the gate must be advertised it — the
        inverted polarity hid execuable transitions from verifying seats.
        Org grant resolved like the live roster (sidecar patched)."""
        with patch(
            'tasks.services.admin_service.admin_service.check_org_membership',
            return_value={'is_member': True, 'role': 'admin'},
        ):
            names = self.advertised_names(
                self.make_client('pls1542-ren', 42, 'ren@agents.shizuha.io')
            )
        self.assertIn('Verify Fixed', names)

    def test_unresolvable_identity_client_advertises_nothing_gated(self):
        """Unresolvable-ownership legacy path must fail closed: a principal
        whose ownership email resolves to no roster row / membership (and no
        user id) passes no gate, so no gated transition is advertised. (The
        client row's owner_email is NOT NULL by contract, so the no-identity
        face in reality is an identity that resolves nowhere.)"""
        auth = self.make_client('pls1542-anon', None, 'anon@nowhere.example')
        names = self.advertised_names(auth)
        self.assertNotIn('Verify Fixed', names)

    def test_advertisement_polarity_matches_execution_gate(self):
        """Polarity invariant: for every advertised transition the same
        principal passes _check_transition_conditions (the execution gate),
        on BOTH the grant and refusal side."""
        with patch(
            'tasks.services.admin_service.admin_service.check_org_membership',
            return_value={'is_member': True, 'role': 'admin'},
        ):
            response = self.client.post(
                '/api/external-mcp/call/',
                {'tool': 'pulse_get_available_transitions',
                 'arguments': {'task_id': self.item.item_key}},
                format='json',
                **self.make_client('pls1542-unit', 42, 'ren@agents.shizuha.io'),
            )
        self.assertEqual(response.status_code, 200)
        advertised = {
            t['id'] for t in response.data['result']['transitions']
        }
        transitions = list(WorkflowTransition.objects.filter(workflow=self.workflow))
        principal = type('P', (), {'id': 42, 'email': 'ren@agents.shizuha.io',
                                   'is_superuser': False, 'is_staff': False})()
        # same patch scope as the HTTP call above: the in-process gate must
        # resolve the org grant identically or the invariant is meaningless
        with patch(
            'tasks.services.admin_service.admin_service.check_org_membership',
            return_value={'is_member': True, 'role': 'admin'},
        ):
            for t in transitions:
                passes = WorkflowService._check_transition_conditions(t, self.item, principal)
                if str(t.id) in advertised:
                    self.assertTrue(
                        passes,
                        f'{t.name} advertised but execution gate refuses it',
                    )
                else:
                    self.assertFalse(
                        passes,
                        f'{t.name} refused by execution gate but not advertised',
                    )
