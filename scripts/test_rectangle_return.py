import math
import unittest

from agent_wow_rectangle_return import remaining_return_suffix, return_chunks, xyz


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

    def test_remaining_return_suffix_avoids_ground_snapped_chunk_seam_ora_r2(self):
        # Reproduce exact ora_vot_1_5_20261226_r2 Move 301 seam:
        # chunks[0][-1] is raw Detour Z=38.80844, ground-snapped landing actual is Z=38.193817
        # (dz = -0.614623 yd > MAX_VERTICAL_SEAM = 0.55 yd, dxy = 0.00017 yd).
        start = (-544.11426, -4271.3145, 41.851776)
        chunk_end_detour = (-571.35809, -4260.59717, 38.80844)
        actual_snapped = (-571.3581, -4260.597, 38.193817)
        anchor = (-618.518, -4251.67, 38.718)

        # Build a realistic 1.4 yd-spaced Detour return polyline passing through chunk_end_detour
        # so return_chunks(max_segment=12, max_total=30) splits exactly at chunk_end_detour.
        leg1 = [
            (
                start[0] + (chunk_end_detour[0] - start[0]) * (i / 21.0),
                start[1] + (chunk_end_detour[1] - start[1]) * (i / 21.0),
                start[2] + (chunk_end_detour[2] - start[2]) * (i / 21.0),
            )
            for i in range(22)
        ]
        leg2 = [
            (
                chunk_end_detour[0] + (anchor[0] - chunk_end_detour[0]) * (i / 35.0),
                chunk_end_detour[1] + (anchor[1] - chunk_end_detour[1]) * (i / 35.0),
                chunk_end_detour[2] + (anchor[2] - chunk_end_detour[2]) * (i / 35.0),
            )
            for i in range(1, 36)
        ]
        route = points(*(leg1 + leg2))
        chunks = return_chunks(route, start, anchor, max_segment=12, max_total=30)
        self.assertGreaterEqual(len(chunks), 2)
        self.assertAlmostEqual(xyz(chunks[0][-1])[0], chunk_end_detour[0], places=4)
        self.assertAlmostEqual(xyz(chunks[0][-1])[1], chunk_end_detour[1], places=4)
        self.assertAlmostEqual(xyz(chunks[0][-1])[2], chunk_end_detour[2], places=4)

        # Confirm the old naive flattening reproduces the exact ValueError after ground snap.
        naive_suffix = [p for tail in chunks[1:] for p in tail]
        with self.assertRaisesRegex(ValueError, 'unsupported vertical return seam'):
            return_chunks(
                points(actual_snapped) + naive_suffix,
                actual_snapped,
                anchor,
                max_segment=12,
                max_total=30,
            )

        # Confirm remaining_return_suffix strips the repeated boundary copy so re-chunking succeeds
        # cleanly all the way to anchor without weakening MAX_VERTICAL_SEAM.
        suffix = remaining_return_suffix(chunks)
        next_chunks = return_chunks(
            points(actual_snapped) + suffix,
            actual_snapped,
            anchor,
            max_segment=12,
            max_total=30,
        )
        self.assertGreaterEqual(len(next_chunks), 1)
        self.assertLessEqual(math.dist(xyz(next_chunks[-1][-1]), anchor), 1e-6)
        # Genuine multi-floor / cliff vertical seam must still be rejected.
        with self.assertRaisesRegex(ValueError, 'unsupported vertical return seam'):
            return_chunks(
                points(actual_snapped, (actual_snapped[0], actual_snapped[1], actual_snapped[2] + 2.0), anchor),
                actual_snapped,
                anchor,
                max_segment=12,
                max_total=30,
            )

