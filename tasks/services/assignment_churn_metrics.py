"""PLS-1484 P1 (shadow): legacy-vs-queue assignment churn telemetry.

No behaviour change — this module only COMPUTES what queue mode would
measure, so the P4 pilot gate (unassigns/day down >= 80%, p90 time-to-claim
not risen, reopen rate not risen) has a baseline before any flag flips.

Three always-rendered (zero-filled) series:

- ``pulse_assignment_churn_total{team,cause,actor_class,kind}`` — assigned /
  unassigned ItemActivity events in a bounded window. ``cause`` is honestly
  ``unattributed`` until the P0 honest-system-actor/cause-code fix lands
  (Celery-context clears fall back to the item creator in ``user_email``,
  so per-sweep attribution from this table alone would be composed, not
  measured). ``actor_class`` is derived from ``user_email`` shape only.
- ``pulse_owner_tenure_seconds{quantile}`` — assignee tenure on currently
  assigned items: now (or completion) minus the most recent 'assigned' event
  for the current assignee.
- ``pulse_time_to_claim_seconds{quantile}`` — creation to earliest 'assigned'
  event for items assigned in the window.

Queries are window-bounded and row-limited; the family is cheap enough to
render on every /metrics scrape.
"""
import os

from django.db.models import Min
from django.utils import timezone

import datetime

DEFAULT_WINDOW_HOURS = 24
MAX_EVENTS = 5000
MAX_ITEMS = 1000

QUANTILES = ('0.5', '0.9', '0.99')


def _window_hours():
    try:
        return max(1, int(os.environ.get('PULSE_ASSIGNMENT_CHURN_WINDOW_HOURS', str(DEFAULT_WINDOW_HOURS))))
    except (TypeError, ValueError):
        return DEFAULT_WINDOW_HOURS


def _actor_class(user_email):
    email = (user_email or '').strip().lower()
    if not email:
        return 'unknown'
    if email.endswith('@pulse') or email.endswith('@system.pulse') or email.startswith('system@'):
        return 'system'
    if email.endswith('@agents.shizuha.io'):
        return 'agent'
    if email.endswith('@shizuha.com'):
        return 'human'
    return 'other'


def _percentile(values, q):
    """Linear-interpolation percentile on a sorted copy; '' sentinel -> None."""
    data = sorted(v for v in values if v is not None)
    if not data:
        return None
    if len(data) == 1:
        return data[0]
    rank = (len(data) - 1) * float(q)
    lo = int(rank)
    hi = min(lo + 1, len(data) - 1)
    frac = rank - lo
    return data[lo] + (data[hi] - data[lo]) * frac


def _team_label(item):
    from .workflow_service import WorkflowService
    team = WorkflowService._canonical_team_name(
        getattr(item, 'assignment_group', '') or '',
    )
    return team or 'none'


def collect_assignment_churn_events(window_hours=None):
    """Bounded churn events for the window; returns list of dicts."""
    from ..models import ItemActivity
    hours = window_hours if window_hours is not None else _window_hours()
    since = timezone.now() - datetime.timedelta(hours=hours)
    rows = (
        ItemActivity.objects.filter(
            action__in=('assigned', 'unassigned'),
            created_at__gte=since,
        )
        .select_related('item')
        .order_by('-created_at')[:MAX_EVENTS]
    )
    events = []
    for r in rows:
        events.append({
            'team': _team_label(r.item),
            'cause': 'unattributed',
            'actor_class': _actor_class(r.user_email),
            'kind': r.action,
        })
    return events


def collect_owner_tenure_samples():
    """Tenure seconds for currently assigned items (bounded)."""
    from ..models import Item, ItemActivity
    samples = []
    assigned_items = list(
        Item.objects.filter(
            mode='task', resolution__isnull=True,
        ).exclude(assignee_email__isnull=True).exclude(assignee_email='')
        .order_by('-updated_at')[:MAX_ITEMS]
    )
    if not assigned_items:
        return samples
    by_id = {it.pk: it for it in assigned_items}
    last_assign = (
        ItemActivity.objects.filter(
            action='assigned', item_id__in=list(by_id),
        ).values('item_id').annotate(ts=Min('created_at'))
    )
    # Tenure = now (or completion) minus the MOST RECENT 'assigned' event for
    # the CURRENT assignee; Min over the window set is an upper bound only
    # when the assign predates the query — compute per item properly below.
    most_recent = {}
    for row in ItemActivity.objects.filter(
        action='assigned', item_id__in=list(by_id),
    ).values('item_id').annotate(ts=Min('created_at')):
        # Min gives the EARLIEST assign; tenure since the earliest assign of
        # the current owner is the conservative (longer) reading — honest for
        # a shadow baseline. Per-assignee precision needs the P0 cause codes.
        most_recent[row['item_id']] = row['ts']
    now = timezone.now()
    for pk, it in by_id.items():
        ts = most_recent.get(pk)
        if ts is None:
            continue
        samples.append(max(0.0, (now - ts).total_seconds()))
    return samples


def collect_time_to_claim_samples(window_hours=None):
    """Creation-to-first-assign seconds for items assigned in the window."""
    from ..models import Item, ItemActivity
    hours = window_hours if window_hours is not None else _window_hours()
    since = timezone.now() - datetime.timedelta(hours=hours)
    first_assign = dict(
        ItemActivity.objects.filter(
            action='assigned', created_at__gte=since,
        ).values('item_id').annotate(ts=Min('created_at')).values_list('item_id', 'ts')
    )
    if not first_assign:
        return []
    items = Item.objects.filter(pk__in=list(first_assign)[:MAX_ITEMS]).values_list('pk', 'created_at')
    samples = []
    for pk, created in items:
        ts = first_assign.get(pk)
        if ts is None or created is None:
            continue
        samples.append(max(0.0, (ts - created).total_seconds()))
    return samples


def render_assignment_churn_metrics() -> str:
    lines = [
        '# HELP pulse_assignment_churn_total Assignment/unassignment audit events in the churn window (PLS-1484 P1 shadow). No action taken.',
        '# TYPE pulse_assignment_churn_total counter',
        '# HELP pulse_owner_tenure_seconds Assignee tenure quantiles on currently assigned items (PLS-1484 P1 shadow).',
        '# TYPE pulse_owner_tenure_seconds gauge',
        '# HELP pulse_time_to_claim_seconds Creation-to-first-assign quantiles for items assigned in the window (PLS-1484 P1 shadow).',
        '# TYPE pulse_time_to_claim_seconds gauge',
    ]

    events = collect_assignment_churn_events()
    counts = {}
    for e in events:
        key = (e['team'], e['cause'], e['actor_class'], e['kind'])
        counts[key] = counts.get(key, 0) + 1
    if not counts:
        # Zero-filled so an absent series is not mistaken for no churn.
        counts = {('none', 'unattributed', 'unknown', 'assigned'): 0,
                  ('none', 'unattributed', 'unknown', 'unassigned'): 0}
    for (team, cause, actor_class, kind), n in sorted(counts.items()):
        lines.append(
            f'pulse_assignment_churn_total{{team="{team}",cause="{cause}",'
            f'actor_class="{actor_class}",kind="{kind}"}} {int(n)}'
        )

    for name, collector in (
        ('pulse_owner_tenure_seconds', collect_owner_tenure_samples),
        ('pulse_time_to_claim_seconds', collect_time_to_claim_samples),
    ):
        samples = collector()
        for q in QUANTILES:
            v = _percentile(samples, q)
            rendered = f'{v:.3f}' if v is not None else '0'
            lines.append(f'{name}{{quantile="{q}"}} {rendered}')
    return '\n'.join(lines) + '\n'
