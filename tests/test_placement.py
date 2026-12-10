import contextlib
import json
import re
import unittest
import xml.etree.ElementTree as ET
from unittest.mock import patch

from pydantic import ValidationError
from fusion_mcp import routing_only as R
from fusion_mcp.session import WriteFailed
from test_routing import FakeSession, board, wire


class MovingSession(FakeSession):
    def __init__(self, errors=(), push=False):
        super().__init__(board(), errors=errors)
        self.endpoints = None
        self.calls = []
        self.push = push

    def run(self, commands, editor, **kw):
        self.calls.append(commands)
        root = ET.fromstring(self.xml)
        elements = {e.get("name"): e for e in root.findall(".//elements/element")}
        for ref, x, y in re.findall(r"MOVE '([^']+)' \(([-\d.]+) ([-\d.]+)\)", commands):
            elements[ref].set("x", x)
            elements[ref].set("y", y)
        for angle, ref in re.findall(r"ROTATE =(M?R[\d.]+) '([^']+)'", commands):
            elements[ref].set("rot", angle)
        if self.push:
            elements["C"].set("x", "99")
        self.xml = ET.tostring(root)
        return {}


class PlacementTests(unittest.TestCase):
    def call(self, session, moves, dry_run=False):
        with patch.object(R, "session", session), patch.object(R.upstream, "session", session), \
             patch.object(R.upstream, "_IgnoreViolators", contextlib.nullcontext), \
             patch.object(R.upstream, "_move_picture", return_value=None):
            result = R.move_parts("Test", moves, dry_run=dry_run)
        return json.loads(result[-1])

    def test_move_rotate_batch_and_side_preserved(self):
        s = MovingSession()
        result = self.call(s, [{"ref":"A", "x_mm":2, "y_mm":3}, {"ref":"B", "angle":90}])
        self.assertTrue(result["written"])
        self.assertEqual(len(s.calls), 1)
        self.assertIn("MOVE 'A' (2 3)", s.calls[0])
        self.assertIn("ROTATE =R90 'B'", s.calls[0])
        self.assertIsNone(s.placement_refs)

    def test_preview_writes_nothing(self):
        s = MovingSession()
        result = self.call(s, [{"ref":"A", "angle":90}], dry_run=True)
        self.assertFalse(result["written"])
        self.assertEqual(s.xml, s.before)
        self.assertEqual(s.calls, [])

    def test_drc_and_bystander_changes_undo(self):
        for s in (MovingSession(errors=[{"code":"Clearance"}]), MovingSession(push=True)):
            with self.assertRaises(Exception):
                self.call(s, [{"ref":"A", "x_mm":2}])
            self.assertTrue(s.undone)
            self.assertEqual(s.xml, s.before)
            self.assertIsNone(s.placement_refs)

    def test_lost_connection_undo(self):
        s = MovingSession()
        s.before = s.xml = ET.tostring(board(wire(layer=16)))
        # Both pads on Bottom, with an existing straight connection.
        root = ET.fromstring(s.xml)
        root.find(".//smd").set("layer", "16")
        s.before = s.xml = ET.tostring(root)
        with self.assertRaises(Exception):
            self.call(s, [{"ref":"A", "y_mm":2}])
        self.assertTrue(s.undone)

    def test_invalid_unknown_duplicate(self):
        for moves in ([{"ref":"A"}], [{"ref":"A", "angle":float("nan")}],
                      [{"ref":"A", "angle":90,"bottom":True}],
                      [{"ref":"NO", "angle":90}],
                      [{"ref":"A", "angle":90}, {"ref":"A", "x_mm":3}]):
            s = MovingSession()
            with self.assertRaises(Exception):
                self.call(s, moves)
            self.assertEqual(s.xml, s.before)


if __name__ == "__main__":
    unittest.main()
