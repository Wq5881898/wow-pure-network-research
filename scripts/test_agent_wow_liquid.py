import struct
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from agent_wow_liquid import OutdoorLiquidMap, swim_segments


class OutdoorLiquidTests(unittest.TestCase):
    def test_same_water_flag_can_be_shallow_or_deep_and_bridge_stays_dry(self):
        with tempfile.TemporaryDirectory() as tmp:
            for tile, surface in ((31, 101), (30, 103)):
                height = struct.pack('<4sIff', b'MHGT', 1, 100, 100)
                liquid = struct.pack('<4sBBHBBBBf', b'MLIQ', 3, 1, 0, 0, 0, 128, 128, surface)
                header = struct.pack('<4s10I', b'MAPS', 9, 0, 0, 0, 44, len(height),
                                     44 + len(height), len(liquid), 0, 0)
                (Path(tmp) / f'001{tile:02d}32.map').write_bytes(header + height + liquid)
            terrain = OutdoorLiquidMap(tmp, 1)
            self.assertEqual(terrain.sample(100, -100), (101, 100, 1))
            self.assertFalse(terrain.swim_at((100, -100, 100.5)))
            self.assertTrue(terrain.swim_at((600, -100, 103.4)))
            self.assertFalse(terrain.swim_at((600, -100, 107)))

    def test_land_water_land_path_has_individual_leg_modes(self):
        points = [{'x': x, 'y': 0, 'z': 0} for x in (2, 4, 6, 8)]
        self.assertEqual(swim_segments((0, 0, 0), points, lambda p: 3 <= p[0] <= 5),
                         [False, True, True, False])
