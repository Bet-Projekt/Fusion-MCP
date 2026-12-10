import copy
import math
import unittest
import xml.etree.ElementTree as ET
from shapely.geometry import Point

from fusion_offline.copper_geometry import Model,Policy,audit,ERROR
from fusion_offline import safe_routing as S
from fusion_mcp.routing_only import connected
from test_routing import board,wire


def layout(outline=False):
    root=board()
    root.find(".//smd").set("layer","16")
    if outline:
        plain=root.find("./drawing/board/plain")
        for a,b,c,d in [(-5,-10,20,-10),(20,-10,20,10),(20,10,-5,10),(-5,10,-5,-10)]:
            ET.SubElement(plain,"wire",x1=str(a),y1=str(b),x2=str(c),y2=str(d),width="0",layer="20")
    return root


def trace(root,net,a,b,width=0.25):
    signal=next(s for s in root.findall(".//signals/signal") if s.get("name")==net)
    return ET.SubElement(signal,"wire",x1=str(a[0]),y1=str(a[1]),x2=str(b[0]),y2=str(b[1]),width=str(width),layer="16")


def policy(root,start=(0,0),goal=(10,0),pads=("A.1","B.1"),joints=()):
    return Policy(Model(root),"N",0.25,start,goal,pads,joints)


def top_pad(root,net="OTHER",y=0,rot="R45"):
    package=copy.deepcopy(root.find(".//package"))
    package.set("name","TOP")
    package.find("smd").set("layer","1")
    root.find(".//packages").append(package)
    element=root.find(".//element[@name='C']")
    element.set("package","TOP")
    element.set("x","5")
    element.set("y",str(y))
    element.set("rot",rot)
    signal=root.find(".//signal[@name='OTHER']")
    signal.remove(signal.find("contactref"))
    if net:
        ET.SubElement(root.find(f".//signal[@name='{net}']"),"contactref",element="C",pad="1")


class GeometryTests(unittest.TestCase):
    def test_top_pad_projection_blocks_all_nets_and_search(self):
        for net in ("OTHER","N",None):
            with self.subTest(net=net):
                r=layout(outline=True)
                top_pad(r,net)
                p=policy(r)
                self.assertFalse(p.segment_clear((0,0),(10,0)))
                findings=p.findings([(0,0),(10,0)])
                self.assertIn("pad_projection_clearance",[f["code"] for f in findings])
                self.assertEqual(Model(r).pads["C.1"].layers,frozenset({1}))
                planned=S.plan_connection(r,"A.1","B.1",0.25)
                self.assertFalse(planned["findings"],planned)
                self.assertFalse(p.findings(planned["points"]))
                trace(r,"N",(0,0),(10,0))
                found=[f for f in audit(r)["findings"] if f["code"]=="pad_projection_clearance"]
                self.assertTrue(found)
                self.assertIn("C.1",found[0]["objects"])
                self.assertIsNotNone(found[0]["required_mm"])

    def test_projection_clearance_and_mirrored_pad(self):
        for rot in ("R0","MR0"):
            for y,blocked in ((0.62,True),(0.64,False)):
                with self.subTest(rot=rot,y=y):
                    r=layout()
                    top_pad(r,y=y,rot=rot)
                    p=policy(r)
                    self.assertEqual(not p.segment_clear((0,0),(10,0)),blocked)
                    self.assertEqual(bool(p.findings([(0,0),(10,0)])),blocked)

    def test_top_pad_cannot_be_exempted_as_endpoint(self):
        r=layout()
        top_pad(r,net="N")
        p=policy(r,goal=(5,0),pads=("A.1","C.1"))
        self.assertIn("pad_projection_clearance",[f["code"] for f in p.findings([(0,0),(5,0)])])
        with self.assertRaisesRegex(ValueError,"accessible on Bottom"):
            S.plan_connection(r,"A.1","C.1",0.25)

    def test_through_hole_endpoints_still_allowed(self):
        r=layout()
        package=r.find(".//package")
        package.remove(package.find("smd"))
        ET.SubElement(package,"pad",name="1",x="0",y="0",drill="0.2",diameter="0.6")
        self.assertFalse(policy(r).findings([(0,0),(10,0)]))

    def test_crossing_foreign_net_and_subsample_obstacle(self):
        r=layout()
        trace(r,"OTHER",(5.023,-0.01),(5.023,0.01),width=0.002)
        self.assertIn("short_circuit",[f["code"] for f in policy(r).findings([(0,0),(10,0)])])

    def test_same_net_crossing_and_overlap_are_forbidden(self):
        for a,b in [((5,-2),(5,2)),((4,0),(7,0))]:
            r=layout()
            trace(r,"N",a,b)
            self.assertTrue(policy(r).findings([(0,0),(10,0)]))
            self.assertFalse(policy(r).segment_clear((0,0),(10,0)))

    def test_selected_pad_endpoints_allowed(self):
        self.assertEqual(policy(layout()).findings([(0,0),(10,0)]),[])

    def test_unused_same_net_pad_blocks_route(self):
        r=layout()
        ET.SubElement(r.find(".//elements"),"element",name="D",library="L",package="S",value="",x="5",y="0")
        ET.SubElement(r.find(".//signal[@name='N']"),"contactref",element="D",pad="1")
        findings=policy(r).findings([(0,0),(10,0)])
        self.assertIn("pad_through",[f["code"] for f in findings])
        planned=S.plan_connection(r,"A.1","B.1",0.25)
        self.assertFalse(planned["findings"])
        self.assertTrue(any(abs(y)>0.3 for x,y in planned["points"]))

    def test_foreign_and_unconnected_pads_block(self):
        for connected_pad in (True,False):
            r=layout()
            el=r.find(".//element[@name='C']")
            el.set("x","5")
            el.set("y","0")
            if not connected_pad:
                signal=r.find(".//signal[@name='OTHER']")
                signal.remove(signal.find("contactref"))
            self.assertIn("pad_through",[f["code"] for f in policy(r).findings([(0,0),(10,0)])])

    def test_clearance_on_both_sides_of_limit(self):
        for y,expected in ((0.455,False),(0.44,True)):
            r=layout()
            trace(r,"OTHER",(2,y),(8,y))
            self.assertEqual(bool(policy(r).findings([(0,0),(10,0)])),expected)

    def test_explicit_t_junction_allowed_but_x_not_allowed(self):
        r=layout()
        trace(r,"N",(5,-3),(5,3))
        p=policy(r,goal=(5,0),pads=("A.1",),joints=((5,0),))
        self.assertEqual(p.findings([(0,0),(5,0)]),[])
        self.assertTrue(policy(r).findings([(0,0),(10,0)]))
        self.assertTrue(p.findings([(0,0),(5,0),(5,1)]))

    def test_self_intersection_retrace_and_loop(self):
        p=policy(layout())
        for pts in [[(0,0),(8,2),(2,2),(8,-2),(10,0)],[(0,0),(5,0),(2,0),(10,0)],
                    [(0,0),(3,0),(3,3),(0,3),(0,0),(10,0)]]:
            self.assertTrue(p.findings(pts))
        self.assertIn("self_clearance",[f["code"] for f in p.findings([(0,0),(9,0),(9,0.3),(1,0.3),(10,0)])])

    def test_square_rotated_and_long_pads(self):
        r=layout()
        package=r.find(".//package")
        package.remove(package.find("smd"))
        pad=ET.SubElement(package,"pad",name="1",x="0",y="0",drill="0.2",diameter="2",shape="square",rot="R45")
        m=Model(r)
        self.assertTrue(m.pads["A.1"].shape.covers(Point(1.4,0)))
        self.assertFalse(m.pads["A.1"].shape.covers(Point(1.42,0)))
        pad.set("shape","long")
        pad.set("diameter","1")
        pad.set("rot","R90")
        m=Model(r)
        self.assertTrue(m.pads["A.1"].shape.covers(Point(0,0.95)))
        self.assertFalse(m.pads["A.1"].shape.covers(Point(0.8,0)))

    def test_rounded_smd_and_mirrored_layer(self):
        r=layout()
        smd=r.find(".//smd")
        smd.set("roundness","100")
        m=Model(r)
        self.assertTrue(m.pads["A.1"].shape.covers(Point(0,0.29)))
        self.assertFalse(m.pads["A.1"].shape.covers(Point(0.29,0.29)))
        r.find(".//element[@name='A']").set("rot","MR0")
        self.assertEqual(Model(r).pads["A.1"].layers,frozenset({1}))

    def test_arc_geometry_is_conservative(self):
        r=layout()
        w=trace(r,"OTHER",(3,0),(7,0),width=0.25)
        w.set("curve","180")
        m=Model(r)
        arc=next(i for i in m.items if i.kind=="wire")
        self.assertTrue(arc.curved)
        self.assertGreater(len(arc.line.coords),10)
        self.assertAlmostEqual(arc.line.length,math.pi*2,delta=0.01)

    def test_circular_contour_and_closed_milling_slot(self):
        r=layout(outline=True)
        plain=r.find("./drawing/board/plain")
        ET.SubElement(plain,"circle",x="5",y="0",radius="1",width="0.1",layer="20")
        self.assertFalse(policy(r).segment_clear((0,0),(10,0)))
        self.assertFalse(Model(r).outline.covers(Point(5,0)))
        r=layout(outline=True)
        plain=r.find("./drawing/board/plain")
        for a,b,c,d in [(4,-1,6,-1),(6,-1,6,1),(6,1,4,1),(4,1,4,-1)]:
            ET.SubElement(plain,"wire",x1=str(a),y1=str(b),x2=str(c),y2=str(d),width="0",layer="46")
        self.assertTrue(any(i.id.startswith("board:closed-slot") for i in Model(r).items))
        self.assertTrue(policy(r).findings([(0,0),(10,0)]))

    def test_unsupported_geometry_is_explicit(self):
        r=layout()
        ET.SubElement(r.find("./drawing/board/plain"),"text",layer="16",x="5",y="5").text="Copper text"
        self.assertIn("unsupported_geometry",[f["code"] for f in audit(r)["findings"]])
        with self.assertRaisesRegex(ValueError,"Unsupported"):
            policy(r)

    def test_object_and_class_specific_rules(self):
        r=layout()
        rules=r.find(".//designrules")
        ET.SubElement(rules,"param",name="mdWireSmd",value="0.8mm")
        m=Model(r)
        self.assertGreaterEqual(m.clearance(policy(r).route_item,m.pads["C.1"]),0.8)

    def test_audit_reports_crossings_overlap_loop_and_junctions(self):
        r=layout()
        trace(r,"N",(2,-2),(8,2))
        trace(r,"N",(2,2),(8,-2))
        self.assertIn("same_net_crossing",[f["code"] for f in audit(r)["findings"]])
        r=layout()
        trace(r,"N",(2,0),(8,0))
        trace(r,"N",(5,0),(9,0))
        self.assertIn("same_net_overlap",[f["code"] for f in audit(r)["findings"]])
        r=layout()
        for a,b in [((2,1),(8,1)),((8,1),(8,4)),((8,4),(2,4)),((2,4),(2,1)),((8,1),(9,1))]:
            trace(r,"N",a,b)
        self.assertIn("loop",[f["code"] for f in audit(r)["findings"]])
        r=layout()
        trace(r,"N",(2,-2),(2,2))
        trace(r,"N",(2,0),(8,0))
        self.assertTrue(audit(r)["junctions"])

    def test_fusion_segment_split_has_identical_audit(self):
        r=layout()
        trace(r,"N",(0,0),(10,0))
        split=copy.deepcopy(r)
        signal=split.find(".//signal[@name='N']")
        signal.remove(signal.find("wire"))
        trace(split,"N",(0,0),(5,0))
        trace(split,"N",(5,0),(10,0))
        self.assertEqual(audit(r)["findings"],audit(split)["findings"])
        self.assertFalse(S.new_findings(r,split))

    def test_complete_plan_or_no_candidate_never_modifies_input(self):
        r=layout(outline=True)
        original=ET.tostring(r)
        plan,work=S.plan_board(r,{"N":0.25},[],connected)
        self.assertTrue(plan["complete"],plan)
        self.assertTrue(connected(work,"A.1","B.1"))
        self.assertEqual(ET.tostring(r),original)
        foreign=r.find(".//signal[@name='OTHER']")
        for a,b in [((-1,-1),(1,-1)),((1,-1),(1,1)),((1,1),(-1,1)),((-1,1),(-1,-1))]:
            trace(r,"OTHER",a,b,0.5)
        original=ET.tostring(r)
        plan,work=S.plan_board(r,{"N":0.25},[],connected)
        self.assertFalse(plan["complete"])
        self.assertIsNone(work)
        self.assertEqual(ET.tostring(r),original)


if __name__=="__main__":
    unittest.main()
