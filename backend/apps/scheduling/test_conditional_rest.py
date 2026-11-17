from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import numpy as np
from django.test import SimpleTestCase

from .optimizer import (
    _minimum_rest_hours,
    _required_rest_hours_after,
    _rest_violation_penalty,
    _rest_violation,
)
from .optimizer_v2 import (
    internal_conflict_count_matrices,
    published_boundary_conflict_count_matrices,
)


class EndTimeRestPolicyTests(SimpleTestCase):
    def _policy(self, rules, base='8'):
        return _minimum_rest_hours(SimpleNamespace(workload_settings={
            'min_time_off_hours': base,
            'min_time_off_penalty_weight': '10000',
            'end_time_rest_rules': rules,
        }))

    @staticmethod
    def _instance(start, end, timezone_name='UTC'):
        return SimpleNamespace(
            start_datetime=start,
            end_datetime=end,
            facility=SimpleNamespace(timezone=timezone_name),
        )

    def test_ordinary_end_time_uses_general_minimum(self):
        policy = self._policy([{
            'start_time': '22:00', 'end_time': '03:00',
            'minimum_hours': '14',
        }])
        instance = self._instance(
            datetime(2027, 1, 4, 9, tzinfo=timezone.utc),
            datetime(2027, 1, 4, 19, tzinfo=timezone.utc),
        )

        self.assertEqual(_required_rest_hours_after(policy, instance), Decimal('8'))

    def test_cross_midnight_window_and_endpoints_are_inclusive(self):
        policy = self._policy([{
            'start_time': '22:00', 'end_time': '03:00',
            'minimum_hours': '14',
        }])

        for end_hour in (22, 23, 0, 3):
            with self.subTest(end_hour=end_hour):
                self.assertEqual(
                    _required_rest_hours_after(policy, end_time=f'{end_hour:02d}:00'),
                    Decimal('14'),
                )
        self.assertEqual(
            _required_rest_hours_after(policy, end_time='03:01'),
            Decimal('8'),
        )

    def test_overlapping_windows_use_highest_requirement(self):
        policy = self._policy([
            {
                'start_time': '20:00', 'end_time': '02:00',
                'minimum_hours': '12',
            },
            {
                'start_time': '00:00', 'end_time': '04:00',
                'minimum_hours': '15',
            },
        ], base='10')

        self.assertEqual(
            _required_rest_hours_after(policy, end_time='01:00'),
            Decimal('15'),
        )

    def test_facility_timezone_controls_end_time_window(self):
        policy = self._policy([{
            'start_time': '00:00', 'end_time': '02:00',
            'minimum_hours': '14',
        }])
        instance = self._instance(
            datetime(2027, 1, 5, 22, tzinfo=timezone.utc),
            datetime(2027, 1, 6, 6, tzinfo=timezone.utc),
            timezone_name='America/New_York',
        )

        self.assertEqual(_required_rest_hours_after(policy, instance), Decimal('14'))

    def test_requirement_is_based_on_the_earlier_shift_end(self):
        policy = self._policy([{
            'start_time': '00:00', 'end_time': '02:00',
            'minimum_hours': '14',
        }], base='8')
        first = self._instance(
            datetime(2027, 1, 5, 16, tzinfo=timezone.utc),
            datetime(2027, 1, 6, 1, tzinfo=timezone.utc),
        )
        too_early = self._instance(
            datetime(2027, 1, 6, 12, tzinfo=timezone.utc),
            datetime(2027, 1, 6, 20, tzinfo=timezone.utc),
        )
        legal = self._instance(
            datetime(2027, 1, 6, 15, tzinfo=timezone.utc),
            datetime(2027, 1, 6, 23, tzinfo=timezone.utc),
        )
        intervals = [(
            first.start_datetime,
            first.end_datetime,
            _required_rest_hours_after(policy, first),
        )]

        self.assertTrue(_rest_violation(too_early, intervals, policy))
        self.assertFalse(_rest_violation(legal, intervals, policy))

    def test_penalty_scales_by_missing_half_hours(self):
        policy = self._policy([], base='14')

        shortfall, penalty = _rest_violation_penalty(
            policy, Decimal('14'), timedelta(hours=12, minutes=45),
        )

        self.assertEqual(shortfall, Decimal('1.5'))
        self.assertEqual(penalty, Decimal('15000'))


class EndTimeRestCompiledParityTests(SimpleTestCase):
    def test_internal_conflicts_use_the_earlier_shift_requirement(self):
        occupancy = np.asarray([[True, False]])
        starts = np.asarray([0, 13], dtype=np.float64) * 3600
        ends = np.asarray([8, 21], dtype=np.float64) * 3600
        per_shift_rest = np.asarray([[14, 8]], dtype=np.float64) * 3600

        _overlap, rest = internal_conflict_count_matrices(
            occupancy,
            starts,
            ends,
            minimum_rest_seconds=np.asarray([8 * 3600]),
            minimum_rest_seconds_by_shift=per_shift_rest,
        )

        np.testing.assert_array_equal(rest, np.asarray([[0, 1]]))

    def test_boundary_conflicts_use_published_shift_requirement(self):
        prior = SimpleNamespace(
            start_datetime=datetime(2027, 1, 31, 17, tzinfo=timezone.utc),
            end_datetime=datetime(2027, 2, 1, 1, tzinfo=timezone.utc),
        )
        candidate_start = datetime(
            2027, 2, 1, 12, tzinfo=timezone.utc,
        ).timestamp()

        _overlap, rest = published_boundary_conflict_count_matrices(
            physician_ids=[101],
            shift_starts=np.asarray([candidate_start]),
            shift_ends=np.asarray([candidate_start + 8 * 3600]),
            boundary_context={101: (prior,)},
            minimum_rest_seconds=np.asarray([8 * 3600]),
            boundary_minimum_rest_seconds={101: np.asarray([14 * 3600])},
        )

        np.testing.assert_array_equal(rest, np.asarray([[1]]))
