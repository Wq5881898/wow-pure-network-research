import unittest
from audit_activity_budget import partition


class ActivityBudgetTests(unittest.TestCase):
    def test_nested_time_not_double_counted_and_gaps_explicit(self):
        rows = [{'event':'end','phase':'travel','started_at':2,'elapsed_seconds':8},
                {'event':'end','phase':'navigation','started_at':3,'elapsed_seconds':2},
                {'event':'long_operation','phase':'travel','started_at':2,'elapsed_seconds':5}]
        result = partition(rows, 0, 12)
        self.assertEqual(result, {'unrecorded':4, 'travel':6, 'navigation':2})
        self.assertEqual(sum(result.values()), 12)

    def test_crossing_intervals_clipped_to_run(self):
        rows = [{'event':'end','phase':'a','started_at':-2,'elapsed_seconds':7},
                {'event':'end','phase':'b','started_at':4,'elapsed_seconds':20}]
        result = partition(rows, 0, 10)
        self.assertEqual(result['a'], 4)
        self.assertEqual(result['b'], 6)
