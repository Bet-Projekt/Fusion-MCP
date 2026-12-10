import asyncio
import contextlib
import unittest
import xml.etree.ElementTree as ET
from unittest.mock import patch

from fusion_mcp import routing_only as R
from fusion_mcp.session import Session, Snapshot, WriteFailed


def board(wires="", bottom=False):
    return ET.fromstring(f'''<eagle><drawing><layers><layer number="1" name="Top" active="yes"/>
<layer number="16" name="Bottom" active="yes"/></layers><board><plain/>
<libraries><library name="L"><packages><package name="S"><smd name="1" x="0" y="0" dx="0.6" dy="0.6" layer="1"/></package></packages></library></libraries>
<designrules><param name="mdWireWire" value="0.2mm"/><param name="mdWirePad" value="0.2mm"/>
<param name="layerSetup" value="(1*16)"/></designrules><classes/>
<elements><element name="A" library="L" package="S" value="" x="0" y="0"/>
<element name="B" library="L" package="S" value="" x="10" y="0" rot="{'MR0' if bottom else 'R0'}"/>
<element name="C" library="L" package="S" value="" x="0" y="5"/></elements>
<signals><signal name="N"><contactref element="A" pad="1"/><contactref element="B" pad="1"/>{wires}</signal>
<signal name="OTHER"><contactref element="C" pad="1"/></signal></signals></board></drawing></eagle>''')


def wire(x1=0, x2=10, layer=1):
    return f'<wire x1="{x1}" y1="0" x2="{x2}" y2="0" width="0.25" layer="{layer}"/>'


class Lock:
    def hold(self, *args):
        return contextlib.nullcontext()


class FakeSession(R.RoutingSession):
    def __init__(self, after, errors=(), fail_drc=False):
        class Bridge:
            lock = Lock()
            drc_after_writes = False
        super().__init__(Bridge())
        self.before = ET.tostring(board())
        self.xml = self.before
        self.after = ET.tostring(after)
        self.errors_after = errors
        self.fail_drc = fail_drc
        self.undone = False
        self.endpoints = ("A.1", "B.1")

    def snapshot(self, *a, **kw):
        return Snapshot(board_xml=self.xml)

    def require_design(self, name):
        if name and name != "Test":
            raise WriteFailed("Wrong design")
        return "Test"

    def drc_errors(self, **kw):
        if self.fail_drc:
            raise RuntimeError("DRC unavailable")
        return list(self.errors_after) if self.xml != self.before else []

    def run(self, commands, editor, **kw):
        self.xml = self.after
        return {}

    def undo(self, editor):
        self.undone = True
        self.xml = self.before


class RoutingTests(unittest.TestCase):
    def test_copper_split_merge_preserves_footprint(self):
        old=ET.tostring(board(wire()))
        split=ET.tostring(board(wire(0,5)+wire(5,10)))
        self.assertTrue(R.copper_preserved(old,split))
        self.assertTrue(R.copper_preserved(split,old))
        self.assertFalse(R.copper_preserved(old,ET.tostring(board(wire(0,4)+wire(5,10)))))
        self.assertFalse(R.copper_preserved(old,ET.tostring(board(wire().replace('0.25','0.2')))))
        self.assertFalse(R.copper_preserved(old,ET.tostring(board(wire(layer=16)))))
    def test_german_airwires_are_not_copper_violations(self):
        error={"code":"unrouted", "description":"Luftlinie", "x_mm":1,"y_mm":2}
        delta=R.drc.diff([], [error])
        self.assertEqual(delta["new_count"],0)
        self.assertEqual(delta["airwires"],[0,1])
    def test_only_two_tools(self):
        tools = asyncio.run(R.mcp.list_tools())
        self.assertEqual({t.name for t in tools}, {"board_context", "route_connection", "move_parts", "check_board", "reroute_board"})

    def test_connectivity_and_layer_isolation(self):
        self.assertFalse(R.connected(board(), "A.1", "B.1"))
        self.assertTrue(R.connected(board(wire()), "A.1", "B.1"))
        self.assertFalse(R.connected(board(wire(layer=16)), "A.1", "B.1"))
        self.assertFalse(R.connected(board(wire()), "A.1", "C.1"))

    def test_via_connection(self):
        xml = board(wire(0, 5) + '<via x="5" y="0" extent="1-16" drill="0.3" diameter="0.6"/>' + wire(5, 10, 16), bottom=True)
        self.assertTrue(R.connected(xml, "A.1", "B.1"))

    def test_success_and_failed_connectivity_undo(self):
        good = FakeSession(board(wire()))
        good.verified_write("board", "WIRE;", lambda *_: (True, "OK"), schematic=False)
        self.assertFalse(good.undone)
        bad = FakeSession(board(wire(0, 5)))
        with self.assertRaises(WriteFailed):
            bad.verified_write("board", "WIRE;", lambda *_: (True, "OK"), schematic=False)
        self.assertTrue(bad.undone)
        self.assertEqual(bad.xml, bad.before)

    def test_new_drc_error_undo(self):
        session = FakeSession(board(wire()), [{"code": "Clearance", "description": "Clearance"}])
        with self.assertRaises(WriteFailed):
            session.verified_write("board", "WIRE;", lambda *_: (True, "OK"), schematic=False)
        self.assertTrue(session.undone)

    def test_missing_drc_blocks_before_write(self):
        session = FakeSession(board(wire()), fail_drc=True)
        with self.assertRaises(RuntimeError):
            session.verified_write("board", "WIRE;", lambda *_: (True, "OK"), schematic=False)
        self.assertEqual(session.xml, session.before)

    def test_drc_failure_after_write_undo(self):
        session = FakeSession(board(wire()))
        with patch.object(session, "drc_errors", side_effect=[[], RuntimeError("DRC failed")]):
            with self.assertRaises(WriteFailed):
                session.verified_write("board", "WIRE;", lambda *_: (True, "OK"), schematic=False)
        self.assertTrue(session.undone)

    def test_moved_parts_undo(self):
        after = board(wire())
        after.find(".//element").set("x", "3")
        session = FakeSession(after)
        with self.assertRaises(WriteFailed):
            session.verified_write("board", "WIRE;", lambda *_: (True, "OK"), schematic=False)
        self.assertTrue(session.undone)

    def test_tool_guards_and_already_connected(self):
        session = FakeSession(board(wire()))
        with patch.object(R, "session", session):
            with self.assertRaises(ValueError):
                R.route_connection("Test", "A.1", "C.1")
            with self.assertRaises(WriteFailed):
                R.route_connection("Other", "A.1", "B.1")
            with self.assertRaises(ValueError):
                R.route_connection("Test", "A.1", "B.1", width_mm=float("nan"))
            session.xml = session.after
            self.assertTrue(R.route_connection("Test", "A.1", "B.1")["already_connected"])

    def test_existing_router_straight_and_via(self):
        for bottom in (False, True):
            root = board(bottom=bottom)
            a, b = R.target(root, "A.1"), R.target(root, "B.1")
            result = R.RT.route(root, "N", a[:2], a[2], b[:2], b[2], width=0.25)
            self.assertFalse(result.problems, result.problems)
            self.assertTrue(result.legs)
            self.assertEqual(bool(result.vias), bottom)

    def test_real_router_obstacle_and_no_legal_path(self):
        root = board()
        foreign = root.find(".//signal[@name='OTHER']")
        ET.SubElement(foreign, "wire", x1="5", y1="-2", x2="5", y2="2", width="0.5", layer="1")
        result = R.RT.route(root, "N", (0, 0), (1,), (10, 0), (1,), width=0.25, vias=False)
        self.assertFalse(result.problems, result.problems)
        self.assertTrue(any(abs(y) > 2 for _, pts in result.legs for x, y in pts))
        for x1, y1, x2, y2 in [(-1,-1,1,-1), (1,-1,1,1), (1,1,-1,1), (-1,1,-1,-1)]:
            ET.SubElement(foreign, "wire", x1=str(x1), y1=str(y1), x2=str(x2), y2=str(y2), width="0.5", layer="1")
        result = R.RT.route(root, "N", (0, 0), (1,), (10, 0), (1,), width=0.25, vias=False)
        self.assertTrue(result.problems)

    def test_unordered_reversed_board_outline(self):
        root = board()
        plain = root.find("./drawing/board/plain")
        for a, b, c, d in [(15,10,-5,10), (-5,10,-5,-10), (15,10,15,-10), (-5,-10,15,-10)]:
            ET.SubElement(plain, "wire", x1=str(a), y1=str(b), x2=str(c), y2=str(d), width="0", layer="20")
        grid = R.RT.Grid(root, "N", 0.25, None, 0.127, (0,0))
        for point in ((0,0), (10,0), (12,8)):
            i, j = grid.ij(*point)
            self.assertFalse(grid.blocked[1][i,j], point)
        result = R.RT.route(root, "N", (0,0), (1,), (10,0), (1,), width=0.25, vias=False)
        self.assertFalse(result.problems, result.problems)

    def test_requested_width_is_not_reduced_at_small_pads(self):
        root = board()
        root.find(".//smd").set("layer", "16")
        result = R.RT.route(root, "N", (0,0), (16,), (10,0), (16,),
                            width=1.778, vias=False, neck_down=False)
        self.assertFalse(result.problems, result.problems)
        self.assertTrue(result.legs)
        self.assertTrue(all(w == 1.778 and l == 16 for l, pts, w in result.pieces(1.778)))

    def test_dimension_circle_keeps_copper_edge_clearance(self):
        root=board()
        ET.SubElement(root.find("./drawing/board/plain"),"circle",x="5",y="0",radius="2",width="0.2",layer="20")
        grid=R.RT.Grid(root,"N",1.778,None,0.127,(0,0))
        for p in ((5,0),(7,0),(7.5,0)):
            i,j=grid.ij(*p)
            self.assertTrue(grid.blocked[16][i,j],p)
        i,j=grid.ij(9,0)
        self.assertFalse(grid.blocked[16][i,j])

    def test_full_board_detour_after_local_search_failure(self):
        root=board()
        root.find(".//smd").set("layer","16")
        plain=root.find("./drawing/board/plain")
        for a,b,c,d in [(-5,-15,20,-15),(20,-15,20,15),(20,15,-5,15),(-5,15,-5,-15)]:
            ET.SubElement(plain,"wire",x1=str(a),y1=str(b),x2=str(c),y2=str(d),width="0",layer="20")
        foreign=root.find(".//signal[@name='OTHER']")
        ET.SubElement(foreign,"wire",x1="5",y1="-10",x2="5",y2="10",width="0.5",layer="16")
        session=FakeSession(root)
        session.before=session.xml=ET.tostring(root)
        with patch.object(R.upstream,"session",session):
            result=R.upstream.route_trace("A.1","B.1",width_mm=0.25,layer="bottom",allow_vias=False,dry_run=True,neck_down=False)
        self.assertFalse(result["route"]["problems"])
        self.assertTrue(any(abs(y)>10 for leg in result["route"]["legs"] for x,y in leg["points"]))

    def test_real_no_path_tool_leaves_board_unchanged(self):
        root = board()
        root.find(".//smd").set("layer", "16")
        foreign = root.find(".//signal[@name='OTHER']")
        for layer in (1, 16):
            for x1, y1, x2, y2 in [(-1,-1,1,-1), (1,-1,1,1), (1,1,-1,1), (-1,1,-1,-1)]:
                ET.SubElement(foreign, "wire", x1=str(x1), y1=str(y1), x2=str(x2), y2=str(y2), width="0.5", layer=str(layer))
        session = FakeSession(root)
        session.before = session.xml = ET.tostring(root)
        with patch.object(R, "session", session), patch.object(R.upstream, "session", session):
            result = R.route_connection("Test", "A.1", "B.1", dry_run=False, allow_vias=False)
        self.assertFalse(result["written"])
        self.assertEqual(session.xml, session.before)

    def test_no_path_does_not_write(self):
        root = board()
        root.find(".//smd").set("layer", "16")
        session = FakeSession(root)
        session.before = session.xml = ET.tostring(root)
        with patch.object(R, "session", session), patch.object(R.SAFE, "plan_connection", return_value={"points": [], "findings":[{"code":"no_legal_route"}]}):
            result = R.route_connection("Test", "A.1", "B.1", dry_run=False)
        self.assertFalse(result["written"])
        self.assertEqual(session.xml, session.before)

    def test_bottom_only_enforced(self):
        session = FakeSession(board())
        with patch.object(R, "session", session):
            with self.assertRaisesRegex(ValueError, "accessible on Bottom"):
                R.route_connection("Test", "A.1", "B.1")
            with self.assertRaisesRegex(ValueError, "does not permit vias"):
                R.route_connection("Test", "A.1", "B.1", allow_vias=True)
        root = board()
        root.find(".//smd").set("layer", "16")
        session.before = session.xml = ET.tostring(root)
        with patch.object(R, "session", session):
            result=R.route_connection("Test", "A.1", "B.1")
        self.assertEqual(result["findings"][0]["code"],"missing_board_contour")
        self.assertFalse(result["written"])


if __name__ == "__main__":
    unittest.main()
