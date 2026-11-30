import unittest

from agent_wow_rectangle_surface import ProjectionFailures, surface_prefix


class RectangleSurfaceTests(unittest.TestCase):
    def test_prefix_respects_ground_samples_and_distance(self):
        origin = [0, 0, 1]
        path = [dict(x=0, y=0, z=1), dict(x=3, y=0, z=2), dict(x=7, y=0, z=3)]
        self.assertEqual(surface_prefix(path, origin, 4), path[:2])
        self.assertEqual(surface_prefix(path, origin, 2), [])

    def test_remembers_geometry_rejection_but_not_temporary_failures(self):
        memory = ProjectionFailures()
        start, end = [715, -2567, 91], [700, -2581, 91]
        memory.record(start, end, RuntimeError('navigation candidate timeout after observed checkpoint'))
        self.assertFalse(memory.contains(start, end))
        memory.record(start, end, RuntimeError('nav path unavailable: experimental endpoint projection exceeds 1 yard; arrival not authorized'))
        self.assertTrue(memory.contains(start, end))
        self.assertFalse(memory.contains([715, -2567, 94], end))
