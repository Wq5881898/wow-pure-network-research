import unittest

from agent_wow_rectangle_return import return_chunks, xyz


def points(*coords):
    return [dict(zip('xyz', p)) for p in coords]


class RectangleReturnTests(unittest.TestCase):
    def test_move_bridge_ignores_vertical_seam_at_chunk_end(self):
        start = (0, 0, 0.507)
        anchor = (14, 0, 0)
        route = points(start, (6.9, 0, 0.507), (6.9, .00004, 0), anchor)
        chunks = return_chunks(route, start, anchor)
        self.assertNotIn((6.9, .00004, 0), [xyz(p) for chunk in chunks for p in chunk])
        for chunk in chunks:
            a = start
            for point in chunk:
                b = xyz(point)
                if abs(b[0] - a[0]) >= .001:
                    a = b
            self.assertEqual(a, xyz(chunk[-1]))
            start = a
        self.assertEqual(start, anchor)

    def test_does_not_discard_anchor_height_or_large_seam(self):
        start = (0, 0, 0)
        with self.assertRaisesRegex(ValueError, 'endpoint not covered'):
            return_chunks(points(start, (5, 0, 0), (5, 0, .47)), start, (5, 0, .47))
        with self.assertRaisesRegex(ValueError, 'unsupported vertical'):
            return_chunks(points(start, (0, 0, 2), (5, 0, 2)), start, (5, 0, 2))

    def test_fast_retreat_chunks_reduce_stops_while_preserving_anchor(self):
        start = (0.0, 0.0, 92.0)
        anchor = (120.0, 0.0, 92.0)
        route = points(*((i * 1.0, 0.0, 92.0) for i in range(121)))
        slow = return_chunks(route, start, anchor)
        fast = return_chunks(route, start, anchor, max_segment=12, max_total=30)
        self.assertGreaterEqual(len(slow), 16)
        self.assertLessEqual(len(fast), 5)
        self.assertEqual(xyz(fast[-1][-1]), anchor)
