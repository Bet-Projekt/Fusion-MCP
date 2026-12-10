import copy
import json
from pathlib import Path
import tempfile
import unittest
import xml.etree.ElementTree as ET
from unittest.mock import patch

from fusion_mcp import routing_only as R
from fusion_mcp.session import Session,Snapshot,WriteFailed
from test_copper_geometry import layout,trace,top_pad
from test_placement import MovingSession


class PlanSession(MovingSession):
    def __init__(self):
        super().__init__()
        self.before=self.xml=ET.tostring(layout(outline=True))
        self.expected=None
        self.fail_drc=False
        self.fail_undo=False

    def run(self,commands,editor,**kwargs):
        self.calls.append(commands)
        if "RIPUP" in commands:
            self.xml=self.expected
        return {}

    def undo(self,editor):
        if self.fail_undo:
            raise RuntimeError("Undo unavailable")
        super().undo(editor)

    def drc_errors(self,**kw):
        if self.fail_drc:
            raise RuntimeError("DRC unavailable")
        return super().drc_errors(**kw)


class PlanTests(unittest.TestCase):
    def setUp(self):
        R._PLANS.clear()
        self.s=PlanSession()
        self.temp=tempfile.TemporaryDirectory()
        self.patches=[patch.object(R,"session",self.s),patch.object(R.upstream,"_write_layer",return_value=16),
                      patch.object(R,"BACKUP_DIR",Path(self.temp.name))]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.temp.cleanup()

    def preview(self):
        return R.reroute_board("Test",{"N":0.25},[],True)

    def apply(self,token):
        self.s.expected=R._PLANS[token]["expected"]
        return R.reroute_board("Test",{"N":0.25},[],False,token)

    def test_complete_preview_does_not_write(self):
        p=self.preview()
        self.assertTrue(p["complete"],p)
        self.assertTrue(p["plan_id"])
        self.assertEqual(self.s.calls,[])
        self.assertEqual(self.s.xml,self.s.before)

    def test_apply_backup_and_readback(self):
        p=self.preview()
        result=self.apply(p["plan_id"])
        self.assertTrue(result["written"])
        self.assertFalse(result["saved"])
        self.assertEqual(Path(result["backup"]).read_bytes(),self.s.before)
        self.assertTrue(R.connected(ET.fromstring(self.s.xml),"A.1","B.1"))
        self.assertNotIn(p["plan_id"],R._PLANS)

    def test_stale_id_changed_options_and_wrong_board_no_write(self):
        p=self.preview()
        for action in [lambda:R.reroute_board("Test",{"N":0.25},[],False,"missing"),
                       lambda:R.reroute_board("Test",{"N":0.5},[],False,p["plan_id"]),
                       lambda:R.reroute_board("Other",{"N":0.25},[],False,p["plan_id"])]:
            with self.assertRaises(Exception):
                action()
        root=ET.fromstring(self.s.xml)
        root.find(".//element").set("x","1")
        self.s.xml=ET.tostring(root)
        with self.assertRaisesRegex(ValueError,"stale"):
            self.apply(p["plan_id"])
        self.assertEqual(self.s.calls,[])

    def test_partial_plan_is_never_stored_or_written(self):
        root=layout(outline=True)
        for a,b in [((-1,-1),(1,-1)),((1,-1),(1,1)),((1,1),(-1,1)),((-1,1),(-1,-1))]:
            trace(root,"OTHER",a,b,0.5)
        self.s.before=self.s.xml=ET.tostring(root)
        result=self.preview()
        self.assertFalse(result["complete"])
        self.assertIsNone(result["plan_id"])
        self.assertEqual(R._PLANS,{})
        self.assertEqual(self.s.xml,self.s.before)

    def test_missing_drc_blocks_write(self):
        p=self.preview()
        self.s.fail_drc=True
        with self.assertRaisesRegex(RuntimeError,"DRC unavailable"):
            self.apply(p["plan_id"])
        self.assertEqual(self.s.calls,[])
        self.assertEqual(self.s.xml,self.s.before)

    def test_wrong_readback_is_undone(self):
        p=self.preview()
        expected=ET.fromstring(R._PLANS[p["plan_id"]]["expected"])
        expected.find(".//wire[@layer='16']").set("width","0.1")
        self.s.expected=ET.tostring(expected)
        with self.assertRaises(WriteFailed):
            R.reroute_board("Test",{"N":0.25},[],False,p["plan_id"])
        self.assertTrue(self.s.undone)
        self.assertEqual(self.s.xml,self.s.before)

    def test_failed_recovery_is_reported(self):
        p=self.preview()
        self.s.expected=self.s.before.replace(b'x="0" y="0"',b'x="1" y="0"',1)
        self.s.fail_undo=True
        with self.assertRaisesRegex(WriteFailed,"recovery could not be confirmed"):
            R.reroute_board("Test",{"N":0.25},[],False,p["plan_id"])

    def test_projected_pad_in_readback_triggers_verified_undo(self):
        root=layout(outline=True)
        top_pad(root)
        self.s.before=self.s.xml=ET.tostring(root)
        route=R.SAFE.plan_connection(root,"A.1","B.1",0.25)
        self.assertFalse(route["findings"])
        self.s.endpoints=("A.1","B.1")
        self.s.planned_route=(R.SAFE.fingerprint(root),route)
        trace(root,"N",(0,0),(10,0))
        self.s.expected=ET.tostring(root)
        with self.assertRaisesRegex(WriteFailed,"pad_projection_clearance"):
            self.s.verified_write("board","RIPUP 'N';",lambda *_:(True,"written"),schematic=False,design="Test")
        self.assertTrue(self.s.undone)
        self.assertEqual(self.s.xml,self.s.before)

    def test_led_profile_locks_widths_and_parts(self):
        with patch.object(self.s,"require_design",return_value="LED-Streifen-Test"):
            with self.assertRaisesRegex(ValueError,"authorized"):
                R.reroute_board("LED-Streifen-Test",{"N":1},["JP2"])
            with self.assertRaisesRegex(ValueError,"must stay"):
                R.reroute_board("LED-Streifen-Test",{"N$6":1},[])

    def test_board_audit_is_read_only(self):
        result=R.check_board("Test")
        self.assertTrue(result["ok"])
        self.assertEqual(self.s.calls,[])


class ExceptionalSession(PlanSession):
    def __init__(self,change=True,fail_read=False,fail_undo=False):
        super().__init__()
        self.change=change
        self.fail_read=fail_read
        self.fail_undo=fail_undo
        self.read_failed=False

    def run(self,commands,editor,**kw):
        self.calls.append(commands)
        if self.change:
            root=ET.fromstring(self.xml)
            root.find(".//element").set("x","1")
            self.xml=ET.tostring(root)
        if not self.fail_read:
            raise RuntimeError("Transport failed after submission")
        return {}

    def snapshot(self,*a,**kw):
        if self.fail_read and self.calls and not self.read_failed:
            self.read_failed=True
            raise RuntimeError("Readback temporarily failed")
        return super().snapshot(*a,**kw)


class RecoveryTests(unittest.TestCase):
    def test_execution_failure_after_mutation_recovers_once(self):
        s=ExceptionalSession()
        with self.assertRaisesRegex(WriteFailed,"undone"):
            Session.verified_write(s,"board","MOVE;",lambda *_:(True,"OK"),schematic=False)
        self.assertEqual(s.xml,s.before)
        self.assertTrue(s.undone)

    def test_readback_failure_recovers(self):
        s=ExceptionalSession(fail_read=True)
        with self.assertRaisesRegex(WriteFailed,"undone"):
            Session.verified_write(s,"board","MOVE;",lambda *_:(True,"OK"),schematic=False)
        self.assertEqual(s.xml,s.before)

    def test_noop_transport_failure_never_undoes_previous_work(self):
        s=ExceptionalSession(change=False)
        with self.assertRaises(RuntimeError):
            Session.verified_write(s,"board","MOVE;",lambda *_:(True,"OK"),schematic=False)
        self.assertFalse(s.undone)

    def test_failed_undo_is_explicit(self):
        s=ExceptionalSession(fail_undo=True)
        with self.assertRaisesRegex(WriteFailed,"Recovery could not be confirmed"):
            Session.verified_write(s,"board","MOVE;",lambda *_:(True,"OK"),schematic=False)


if __name__=="__main__":
    unittest.main()
