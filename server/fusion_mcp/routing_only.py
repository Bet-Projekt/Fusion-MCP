"""Restricted MCP entry point; all writes remain unsaved in Fusion."""
from collections import Counter
import copy
import functools
import json
from pathlib import Path
import secrets
import math
import xml.etree.ElementTree as ET

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import BaseModel, ConfigDict, Field
from fusion_offline import design as D, drc, router as RT
from fusion_offline import safe_routing as SAFE
from fusion_offline.copper_geometry import Model, audit
from . import data_dir
from .bridge import BridgeUnavailable,BridgeOpError
from .fusion_lock import FusionBusy
from . import server as upstream
from .session import Session, WriteFailed


def target(root, ref):
    part, sep, pad = ref.partition(".")
    if not sep or not part or not pad:
        raise ValueError("Use PART.PAD, for example U1.3 (physical pad, not logical pin).")
    return RT.pad_target(root, part, pad)


def connected(root, source, destination):
    """Conservative centreline connectivity; layers only join at pads/vias."""
    ax, ay, al, net = target(root, source)
    bx, by, bl, other = target(root, destination)
    if net is None or net != other:
        return False
    signal = next(s for s in root.findall("./drawing/board/signals/signal") if s.get("name") == net)
    segments = []
    for w in signal.findall("wire"):
        layer = int(w.get("layer"))
        if 1 <= layer <= 16:
            from fusion_offline.copper_geometry import arc_points
            pts,_=arc_points(w)
            segments.extend((layer,(a[0],a[1],b[0],b[1])) for a,b in zip(pts,pts[1:]))
    junctions = [(float(v.get("x")), float(v.get("y")),
                  tuple(range(int(v.get("extent").split("-")[0]),
                              int(v.get("extent").split("-")[1]) + 1))) for v in signal.findall("via")]
    for c in signal.findall("contactref"):
        x, y, layers, _ = RT.pad_target(root, c.get("element"), c.get("pad"))
        junctions.append((x, y, layers))
    seen = {(ax, ay, layer) for layer in al}
    used = set()
    while True:
        old = len(seen)
        for x, y, layers in junctions:
            if any(l in layers and math.hypot(px-x, py-y) < 1e-4 for px, py, l in seen):
                seen.update((x, y, l) for l in layers)
        for i, (layer, seg) in enumerate(segments):
            if i not in used and any(l == layer and RT._seg_dist(x, y, seg) < 1e-4 for x, y, l in seen):
                used.add(i)
                seen.update(((seg[0], seg[1], layer), (seg[2], seg[3], layer)))
                seen.update((x, y, layer) for x, y, ls in junctions
                            if layer in ls and RT._seg_dist(x, y, seg) < 1e-4)
        if any(l in bl and math.hypot(x-bx, y-by) < 1e-4 for x, y, l in seen):
            return True
        if len(seen) == old:
            return False


def inventory(xml):
    root = D.read_xml(xml)
    board = root.find("./drawing/board")
    parts = ET.tostring(board.find("elements"))
    copper = Counter()
    for s in board.findall("./signals/signal"):
        for el in s:
            if el.tag == "wire" and el.get("layer") == "19":
                continue
            # Attribute order/whitespace from repeated exports is irrelevant.
            copper[(s.get("name"), el.tag, tuple(sorted(el.attrib.items())),
                    tuple(ET.tostring(c) for c in el))] += 1
    return parts, copper


def copper_preserved(before_xml, after_xml):
    """Allow Fusion to split/merge straight wires, retaining their full copper footprint."""
    _, old = inventory(before_xml)
    _, new = inventory(after_xml)
    for key in old - new:
        net, kind, attrs, children = key
        w = dict(attrs)
        if kind != "wire" or float(w.get("curve", "0")):
            return False
        ax, ay, bx, by = (float(w[k]) for k in ("x1","y1","x2","y2"))
        length = math.hypot(bx-ax,by-ay)
        if length < 1e-9:
            return False
        ux,uy=(bx-ax)/length,(by-ay)/length
        intervals=[]
        for candidate in new:
            n,tag,a,_=candidate
            a=dict(a)
            if n!=net or tag!="wire" or a.get("layer")!=w.get("layer") or float(a.get("curve","0")):
                continue
            if float(a.get("width","0"))+1e-6 < float(w["width"]):
                continue
            points=[(float(a[x])-ax,float(a[y])-ay) for x,y in (("x1","y1"),("x2","y2"))]
            if any(abs(x*uy-y*ux)>1e-3 for x,y in points):
                continue
            t=sorted(x*ux+y*uy for x,y in points)
            intervals.append((max(0,t[0]),min(length,t[1])))
        covered=0.0
        for start,end in sorted(intervals):
            if start>covered+1e-3:
                break
            covered=max(covered,end)
        if covered<length-1e-3:
            return False
    return True


class RoutingSession(Session):
    endpoints = None
    placement_refs = None
    planned_route = None
    replacement = None
    placement_source_hash = None

    def preflight_snapshot(self,snapshot):
        required=(self.replacement or {}).get("source_hash") or (self.planned_route[0] if self.planned_route else self.placement_source_hash)
        if required and SAFE.fingerprint(D.read_xml(snapshot.board_xml))!=required:
            raise WriteFailed("Board changed before writing; nothing written.")

    def verified_write(self, editor, commands, verify, **kwargs):
        # Reuse upstream's process lock, grouped undo and read-back handling.
        with self.bridge.lock.hold("strict routing"):
            current=self.snapshot(schematic=False)
            current_root=D.read_xml(current.board_xml)
            if self.planned_route:
                source_hash,route=self.planned_route
                if SAFE.fingerprint(current_root)!=source_hash or SAFE.check_connection(current_root,route):
                    raise WriteFailed("Route preview is stale or has geometry violations; nothing written.")
            if self.replacement and SAFE.fingerprint(current_root)!=self.replacement["source_hash"]:
                raise WriteFailed("Board changed after preview; nothing written.")
            baseline = self.drc_errors(restore_editor=False)
            design = self.require_design(kwargs.pop("design", None))
            if not design:
                raise WriteFailed("Cannot identify active design; nothing written.")

            def strict(before, after):
                try:
                    ok, detail = verify(before, after)
                    if not ok:
                        return ok, detail
                    p0, c0 = inventory(before.board_xml)
                    p1, c1 = inventory(after.board_xml)
                    if self.replacement is not None:
                        expected=D.read_xml(self.replacement["expected"])
                        actual=D.read_xml(after.board_xml)
                        if not _same_contract(D.read_xml(before.board_xml),actual,self.replacement["nets"],self.replacement["movable"]):
                            return False,"Fixed components, net assignments or board settings changed."
                        expected_parts={e.get("name"):e for e in expected.findall("./drawing/board/elements/element")}
                        for part in actual.findall("./drawing/board/elements/element"):
                            want=expected_parts[part.get("name")]
                            if any(abs(float(part.get(k))-float(want.get(k)))>1e-3 for k in ("x","y")) or part.get("rot","R0")!=want.get("rot","R0"):
                                return False,"Component positions do not match the complete preview."
                        if not copper_preserved(self.replacement["expected"],after.board_xml) or not copper_preserved(after.board_xml,self.replacement["expected"]):
                            return False,"Written copper differs from the checked preview."
                        for net,pads in SAFE._connections(actual).items():
                            if not all(connected(actual,pads[0],p) for p in pads[1:]):
                                return False,f"Net {net} is incomplete."
                    elif self.placement_refs is not None:
                        old, new = D.read_xml(before.board_xml), D.read_xml(after.board_xml)
                        net_changes = [k for k in (c0 - c1) + (c1 - c0)
                                       if k[1] not in ("wire", "via")]
                        if net_changes:
                            return False, "Net assignments or other signal objects changed."
                        affected = {s.get("name") for s in old.findall("./drawing/board/signals/signal")
                                    if any(c.get("element") in self.placement_refs for c in s.findall("contactref"))}
                        if any(k[0] not in affected or (k[1] == "wire" and dict(k[2]).get("layer") != "16")
                               or k[1] == "via" for k in (c0 - c1) + (c1 - c0)):
                            return False, "Only attached Bottom traces may follow a moved part."
                        old_parts = {e.get("name"): e for e in old.findall("./drawing/board/elements/element")}
                        new_parts = {e.get("name"): e for e in new.findall("./drawing/board/elements/element")}
                        if old_parts.keys() != new_parts.keys():
                            return False, "A component was added or removed."
                        for ref, element in old_parts.items():
                            if ref not in self.placement_refs and ET.tostring(element) != ET.tostring(new_parts[ref]):
                                return False, f"Unrequested component {ref} changed."
                            if any(new_parts[ref].get(k) != v for k, v in element.attrib.items()
                                   if k not in ("x", "y", "rot")):
                                return False, f"Component identity {ref} changed."
                        for s in old.findall("./drawing/board/signals/signal"):
                            pads = [c.get("element") + "." + c.get("pad") for c in s.findall("contactref")]
                            for a in pads:
                                if a.partition(".")[0] in self.placement_refs:
                                    for b in pads:
                                        if a != b and connected(old, a, b) and not connected(new, a, b):
                                            return False, f"Existing connection {a} -> {b} was lost."
                    else:
                        if p0 != p1 or not copper_preserved(before.board_xml, after.board_xml):
                            return False, "Existing parts or copper were changed."
                        net = target(D.read_xml(before.board_xml), self.endpoints[0])[3]
                        if any(k[0] != net or k[1] not in ("wire", "via") for k in c1 - c0):
                            return False, "Unexpected changes outside the requested route."
                        if not connected(D.read_xml(after.board_xml), *self.endpoints):
                            return False, "Pad-to-pad connectivity could not be verified."
                    if self.planned_route or self.placement_refs is not None or self.replacement:
                        geometry_errors=SAFE.new_findings(D.read_xml(before.board_xml),D.read_xml(after.board_xml))
                        if geometry_errors:
                            return False,"Copper geometry failed: "+json.dumps(geometry_errors[:8])
                    delta = drc.diff(baseline, self.drc_errors(restore_editor=False))
                    if delta["new_count"]:
                        return False, drc.line(delta)
                    return True, detail + "; " + drc.line(delta)
                except Exception as exc:
                    return False, f"Required verification failed: {exc}"

            return super().verified_write(editor, commands, strict, design=design, **kwargs)


session = RoutingSession()
# Our callback requires a successful DRC; upstream's optional checks allow failures.
session.bridge.drc_after_writes = False
upstream.session = session
mcp = MCPServer("fusion-routing", instructions=(
    "Pad-to-pad PCB routing and explicit component moves/rotations in Fusion Electronics. "
    "Read board_context first. Use physical PART.PAD identifiers and its design name. "
    "Route new copper exclusively on Bottom (layer 16), without vias or layer changes. "
    "Do not invent schematic pin-to-pad mappings. Nothing is saved automatically. "
    "Use check_board for geometry diagnostics and reroute_board for a snapshot-bound complete preview. "
    "Do not edit or switch documents in Fusion while routing is running."), version=SAFE.VERSION)


def tool(annotations):
    """Keep actionable domain errors in MCP replies; leave direct Python calls unchanged."""
    def register(fn):
        @functools.wraps(fn)
        def wrapped(*args,**kwargs):
            try:
                return fn(*args,**kwargs)
            except (BridgeUnavailable,BridgeOpError,FusionBusy,WriteFailed,ValueError) as exc:
                raise ToolError(str(exc)) from exc
        mcp.tool(annotations=annotations)(wrapped)
        return fn
    return register


@tool(upstream.READ)
def board_context() -> dict:
    """Read active design and complete EAGLE board XML: pads, nets, geometry and rules."""
    with session.bridge.lock.hold("routing context"):
        context = session.context()
        snapshot = session.snapshot(schematic=False)
        if not snapshot.board_xml:
            raise ValueError("Open a Fusion Electronics board first.")
        return {"context": context, "board_xml": snapshot.board_xml.decode("utf-8-sig"),
                "routing_layers": [16], "units": "mm", "server_version":SAFE.VERSION,
                "features":["copper_geometry","explicit_junctions","snapshot_bound_plans","strict_widths","all_layer_pad_keepout"]}


@tool(upstream.ADDITIVE)
def route_connection(design: str, from_pad: str, to_pad: str,
                     width_mm: float = 0.25, allow_vias: bool = False,
                     dry_run: bool = True) -> dict:
    """Route physical pads on the same net. Preview first; dry_run=false writes unsaved copper.

    Pass the active document name from board_context as design. Existing parts/copper
    must survive and connectivity plus DRC must pass, otherwise the route is undone.
    Bottom only (layer 16), no vias. Top-only SMD pads cannot be routed.
    Width must satisfy the board's rules. Router normally uses a 0.127 mm grid.
    """
    if not design.strip() or not math.isfinite(width_mm) or width_mm <= 0:
        raise ValueError("A design name and a finite positive width_mm are required.")
    if allow_vias:
        raise ValueError("Bottom-only routing does not permit vias or layer changes.")
    with session.bridge.lock.hold("route connection"):
        session.require_design(design)
        root = D.read_xml(session.snapshot(schematic=False).board_xml)
        a, b = target(root, from_pad), target(root, to_pad)
        if a[3] is None or a[3] != b[3]:
            raise ValueError("Both pads must belong to the same named net.")
        if connected(root, from_pad, to_pad):
            return {"written": False, "already_connected": True}
        if 16 not in a[2] or 16 not in b[2]:
            raise ValueError("Both pads must be accessible on Bottom (layer 16); no copper written.")
        if Model(root).outline is None:
            return {"written":False,"findings":[{"code":"missing_board_contour","severity":"error"}]}
        session.endpoints = (from_pad, to_pad)
        try:
            plan=SAFE.plan_connection(root,from_pad,to_pad,width_mm)
            if plan["findings"]:
                return {"written":False,"plan":plan,"findings":plan["findings"]}
            if dry_run:
                return {"written":False,"plan":plan,"findings":[]}
            session.planned_route=(SAFE.fingerprint(root),plan)
            expected=copy.deepcopy(root)
            SAFE.append_route(expected,plan)
            commands=upstream.C.add_trace(plan["net"],upstream._write_layer("bottom"),width_mm,plan["points"])
            def verify(before,after):
                expected_xml=ET.tostring(expected)
                ok=copper_preserved(expected_xml,after.board_xml) and copper_preserved(after.board_xml,expected_xml)
                return ok,"Route matches the complete checked copper geometry" if ok else "Unexpected copper footprint"
            after,detail=session.verified_write("board","SET WIRE_BEND 2; "+commands+" SET WIRE_BEND 1;",verify,schematic=False,design=design)
            return {"written":True,"plan":plan,"detail":detail,"findings":[]}
        finally:
            session.endpoints = None
            session.planned_route = None


def install_addin():
    from .cli import main as cli
    import sys
    sys.argv = [sys.argv[0], "install-addin"]
    raise SystemExit(cli())


class PartMove(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    ref: str = Field(min_length=1)
    x_mm: float | None = None
    y_mm: float | None = None
    angle: float | None = None


@tool(upstream.CHANGE)
def move_parts(design: str, moves: list[PartMove], dry_run: bool = True) -> list:
    """Move and/or rotate existing components as one verified undo step.

    Coordinates are absolute mm, angle is absolute degrees (90 means set to 90,
    not add 90). Omitted values and the component side stay unchanged. Example:
    moves=[{"ref":"R1","x_mm":10,"y_mm":20,"angle":90}]. Preview by default.
    Existing attached Bottom traces may follow pads; lost connections, new DRC
    errors or changes to other components cause rollback. No schematic edits.
    """
    if not design.strip() or not moves:
        raise ValueError("A design name and at least one component move are required.")
    entries = [PartMove.model_validate(m).model_dump(exclude_none=True) for m in moves]
    if any(len(m) == 1 for m in entries):
        raise ValueError("Each move needs x_mm, y_mm or angle.")
    with session.bridge.lock.hold("component placement"):
        session.require_design(design)
        before=D.read_xml(session.snapshot(schematic=False).board_xml)
        Model(before).usable()
        from fusion_offline import placement_check as PC
        targets=PC.resolve_moves(before,entries)
        proposed=PC.apply_moves(before,targets)
        # Predict attached endpoints for geometric preflight; final Fusion export is authoritative.
        old_pads={p.pad:RT.pad_target(before,*p.pad.split(".",1))[:2] for p in Model(before).items if p.pad and p.pad.split(".",1)[0] in {e["ref"] for e in entries}}
        positions={old:RT.pad_target(proposed,*ref.split(".",1))[:2] for ref,old in old_pads.items()}
        for wire in proposed.findall("./drawing/board/signals/signal/wire"):
            if wire.get("layer")=="19":
                continue
            for x,y in (("x1","y1"),("x2","y2")):
                point=(float(wire.get(x)),float(wire.get(y)))
                if point in positions:
                    if float(wire.get("curve","0")):
                        raise ValueError("Moving endpoints of existing arcs needs manual verification")
                    wire.set(x,str(positions[point][0]))
                    wire.set(y,str(positions[point][1]))
        geometry=SAFE.new_findings(before,proposed)
        effects=PC.move_effects(before,proposed,[m["ref"] for m in entries])
        blocking=[e for e in effects["introduced"] if e["kind"] in ("courtyard","pads")]
        if geometry or blocking:
            if dry_run:
                return [json.dumps({"written":False,"design":design,"findings":geometry,"placement_conflicts":blocking})]
            raise ValueError("Move would create copper or placement violations: "+json.dumps(geometry+blocking))
        session.placement_refs = {m["ref"] for m in entries}
        session.placement_source_hash=SAFE.fingerprint(before)
        try:
            return upstream.move_parts(entries, dry_run=dry_run, design=design)
        finally:
            session.placement_refs = None
            session.placement_source_hash = None


def _same_contract(before,after,nets,movable):
    def contract(root):
        root=copy.deepcopy(root)
        for signal in root.findall("./drawing/board/signals/signal"):
            if signal.get("name") in nets:
                for wire in list(signal.findall("wire")):
                    signal.remove(wire)
        for part in root.findall("./drawing/board/elements/element"):
            if part.get("name") in movable:
                for key in ("x","y","rot"):
                    part.attrib.pop(key,None)
                for attr in part.findall("attribute"):
                    for key in ("x","y","rot"):
                        attr.attrib.pop(key,None)
        return SAFE.fingerprint(root)
    return contract(before)==contract(after)


_PLANS={}
BACKUP_DIR=Path(data_dir("backups"))
LED_MOVABLE={"X2","R1","R2","JP1"}


@tool(upstream.READ)
def check_board(design: str) -> dict:
    """Read-only copper audit: crossings, contacts, overlaps, loops and exact clearances.

    Existing endpoint/T-junction intent is listed as unknown, not invented.
    """
    with session.bridge.lock.hold("geometry audit"):
        session.require_design(design)
        root=D.read_xml(session.snapshot(schematic=False).board_xml)
        return {"design":design,"server_version":SAFE.VERSION,**audit(root)}


@tool(upstream.CHANGE)
def reroute_board(design: str, widths_mm: dict[str,float], movable_parts: list[str],
                  dry_run: bool = True, plan_id: str | None = None) -> dict:
    """Preview a complete Bottom-only replacement; apply only a matching complete plan.

    widths_mm maps every multi-pad net to its exact width. No vias/neck-downs.
    movable_parts is the explicit allowlist. LED-Streifen keeps JP2/JP3 fixed;
    data=1 mm, N$5/N$6/N$13/N$14=1.778 mm. Partial plans never write.
    A restart or any board/options change invalidates plan_id. Nothing is saved.
    """
    with session.bridge.lock.hold("complete board routing"):
        session.require_design(design)
        snapshot=session.snapshot(schematic=False)
        root=D.read_xml(snapshot.board_xml)
        options={"widths":dict(sorted(widths_mm.items())),"movable":sorted(movable_parts)}
        if design.startswith("LED-Streifen"):
            if not set(movable_parts)<=LED_MOVABLE:
                raise ValueError("Only X2, R1, R2 and JP1 are authorized to move on the LED board")
            for net,width in widths_mm.items():
                required=1.778 if net in {"N$5","N$6","N$13","N$14"} else 1.0
                if not math.isclose(width,required,abs_tol=1e-8):
                    raise ValueError(f"LED net {net} must stay {required} mm wide")
        source_hash=SAFE.fingerprint(root)
        if dry_run:
            candidate,expected=SAFE.plan_board(root,widths_mm,movable_parts,connected)
            if not candidate["complete"]:
                return {"written":False,"plan_id":None,"design":design,"server_version":SAFE.VERSION,**candidate}
            token=secrets.token_urlsafe(24)
            while len(_PLANS)>=16:
                _PLANS.pop(next(iter(_PLANS)))
            _PLANS[token]={"design":design,"options":options,"source_hash":source_hash,
                           "expected":ET.tostring(expected),"candidate":candidate,
                           "nets":set(widths_mm),"movable":set(movable_parts)}
            return {"written":False,"plan_id":token,"design":design,"server_version":SAFE.VERSION,**candidate}
        plan=_PLANS.get(plan_id)
        if not plan or plan["design"]!=design or plan["options"]!=options or plan["source_hash"]!=source_hash:
            raise ValueError("Unknown, expired or stale plan; request a new preview. Nothing written.")
        expected=D.read_xml(plan["expected"])
        if not plan["candidate"]["complete"] or SAFE.new_findings(root,expected):
            raise ValueError("The candidate is incomplete or fails geometry verification")
        BACKUP_DIR.mkdir(parents=True,exist_ok=True)
        backup=BACKUP_DIR/(secrets.token_hex(12)+".brd")
        backup.write_bytes(snapshot.board_xml)
        commands=["SET WIRE_BEND 2;","RIPUP "+" ".join(upstream.C.q(n) for n in sorted(plan["nets"]))+";"]
        for move in plan["candidate"]["moves"]:
            part=next(e for e in expected.findall("./drawing/board/elements/element") if e.get("name")==move["ref"])
            commands.append(upstream.C.move_part(move["ref"],float(part.get("x")),float(part.get("y"))))
            from fusion_offline.eagle import parse_rot
            angle,mirror=parse_rot(part.get("rot"))
            commands.append(upstream.C.rotate_part(move["ref"],angle,mirror))
        bottom=upstream._write_layer("bottom")
        for route in plan["candidate"]["routes"]:
            commands.append(upstream.C.add_trace(route["net"],bottom,route["width_mm"],route["points"]))
        commands.append("SET WIRE_BEND 1;")
        session.replacement=plan
        try:
            after,detail=session.verified_write("board"," ".join(commands),lambda *_:(True,"Complete plan written"),
                                                schematic=False,design=design,timeout=max(60,2*len(commands)))
        finally:
            session.replacement=None
            _PLANS.pop(plan_id,None)
        return {"written":True,"complete":True,"design":design,"detail":detail,"backup":str(backup),"saved":False}


def main():
    mcp.run()


if __name__ == "__main__":
    main()
