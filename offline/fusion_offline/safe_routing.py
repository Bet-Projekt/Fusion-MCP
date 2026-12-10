"""Bounded routing of explicit terminals using the shared copper geometry policy."""
from __future__ import annotations
import copy
import hashlib
import json
import math
import time
import xml.etree.ElementTree as ET

from shapely.geometry import Point
from shapely.ops import nearest_points, unary_union

from . import router as RT, placement as PL, placement_check as PC
from .copper_geometry import Model, Policy, audit, ERROR

VERSION="0.2.1"


def fingerprint(root):
    document=ET.Element("snapshot")
    for path in ("./drawing/layers","./drawing/board"):
        el=root.find(path)
        if el is not None:
            document.append(copy.deepcopy(el))
    text=ET.canonicalize(ET.tostring(document,encoding="unicode"),strip_text=True)
    return hashlib.sha256(text.encode()).hexdigest()


def pad_target(root,ref):
    part,sep,pad=ref.partition(".")
    if not sep or not part or not pad:
        raise ValueError("Use physical PART.PAD identifiers")
    return RT.pad_target(root,part,pad)


def _component(model,net,point):
    copper=unary_union([i.shape for i in model.items if i.net==net and 16 in i.layers])
    pieces=list(copper.geoms) if hasattr(copper,"geoms") else [copper]
    return next((piece for piece in pieces if piece.covers(Point(point))),Point(point))


def plan_connection(root,source,destination,width,deadline=None):
    if not math.isfinite(width) or width<=0:
        raise ValueError("Width must be finite and positive")
    a,b=pad_target(root,source),pad_target(root,destination)
    if a[3] is None or a[3]!=b[3]:
        raise ValueError("Pads must belong to the same named net")
    if 16 not in a[2] or 16 not in b[2]:
        raise ValueError("Both pads must be accessible on Bottom")
    model=Model(root)
    model.usable()
    cls=model.classes.get(model.net_classes.get(a[3]))
    minimum=max(model.rule("msWidth",0),float(cls.get("width","0")) if cls is not None else 0)
    if width<minimum:
        raise ValueError(f"Width {width} is below the design minimum {minimum}")
    component=_component(model,a[3],b[:2])
    candidates=[(math.dist(a[:2],b[:2]),b[:2],{source,destination},"pad")]
    for item in model.items:
        if item.kind=="wire" and not item.curved and item.net==a[3] and 16 in item.layers and component.intersects(item.shape):
            point=nearest_points(item.line,Point(a[:2]))[0]
            goal=(point.x,point.y)
            if any(p.shape.intersects(point) for p in model.items if p.pad and p.pad not in (source,destination)):
                continue
            candidates.append((math.dist(a[:2],goal),goal,{source},"junction"))
    candidates.sort(key=lambda c:c[0])
    # Try a few closest explicit attachments; the fallback searches the whole board.
    failures=[]
    seen=set()
    for _,goal,pads,kind in candidates[:6]:
        if deadline is not None and time.monotonic()>deadline:
            failures=["Planning time budget exhausted"]
            break
        key=tuple(round(v,5) for v in goal)
        if key in seen:
            continue
        seen.add(key)
        junctions=[a[:2],goal]
        policy=Policy(model,a[3],width,a[:2],goal,pads,junctions)
        for margin in (None,1000):
            if deadline is not None and time.monotonic()>deadline:
                break
            route=RT.route(root,a[3],a[:2],(16,),goal,(16,),width=width,prefer_layer=16,
                           vias=False,neck_down=False,safety=policy,margin_mm=margin,max_nodes=500_000)
            if route.legs and not route.problems:
                points=route.legs[0][1]
                findings=policy.findings(points)
                if not findings:
                    return {"net":a[3],"from_pad":source,"to_pad":destination,"width_mm":width,
                            "points":points,"layer":16,"attachment":kind,"junctions":junctions,
                            "allowed_pads":sorted(pads),"length_mm":route.length_mm,"findings":[]}
            failures=route.problems
    return {"net":a[3],"from_pad":source,"to_pad":destination,"width_mm":width,"points":[],
            "findings":[{"code":"no_legal_route","severity":"error","detail":failures or ["No permitted attachment"]}]}


def append_route(root,route):
    signal=next(s for s in root.findall("./drawing/board/signals/signal") if s.get("name")==route["net"])
    for a,b in zip(route["points"],route["points"][1:]):
        ET.SubElement(signal,"wire",x1=f"{a[0]:.4f}",y1=f"{a[1]:.4f}",x2=f"{b[0]:.4f}",y2=f"{b[1]:.4f}",
                      width=f"{route['width_mm']:.4f}",layer="16")


def check_connection(root,route):
    """Validate exactly the proposed path on the board preceding the write."""
    if not route.get("points"):
        return route.get("findings") or [{"code":"empty_route","severity":"error"}]
    policy=Policy(Model(root),route["net"],route["width_mm"],route["points"][0],route["points"][-1],
                  route["allowed_pads"],route["junctions"])
    return policy.findings(route["points"])


def finding_key(f):
    return (f["code"],tuple(sorted(str(n) for n in f.get("nets",[]))),
            round(f.get("x_mm",0),2),round(f.get("y_mm",0),2),f.get("detail"))


def new_findings(before,after):
    old={finding_key(f) for f in audit(before)["findings"]}
    return [f for f in audit(after)["findings"] if finding_key(f) not in old]


def _connections(root):
    result={}
    for signal in root.findall("./drawing/board/signals/signal"):
        pads=[c.get("element")+"."+c.get("pad") for c in signal.findall("contactref")]
        if len(pads)>1:
            result[signal.get("name")]=pads
    return result


def placement_candidates(root,movable):
    yield copy.deepcopy(root),[]
    if not movable:
        return
    known={e.get("name") for e in root.findall("./drawing/board/elements/element")}
    base_model=PL.load(root)
    suggestion=PL.suggest(base_model,exclude=(),fixed=known-set(movable),top=3,radius=6)
    movesets=[[{"ref":s["ref"],"x_mm":s["to"][0],"y_mm":s["to"][1]}] for s in suggestion["suggestions"]]
    for ref in sorted(movable):
        for turn in (90,180,270):
            movesets.append([{"ref":ref,"angle":(base_model.parts[ref].angle+turn)%360}])
    ranked=[]
    for moves in movesets:
        targets=PC.resolve_moves(root,moves)
        proposed=PC.apply_moves(root,targets)
        if not PC.move_effects(root,proposed,[m["ref"] for m in moves])["introduced"]:
            ranked.append((PL.score(PL.load(proposed),exclude=())["score"],proposed,moves))
    for _,proposed,moves in sorted(ranked,key=lambda p:p[0])[:3]:
        yield proposed,moves


def plan_board(root,widths,movable,connected,budget_seconds=90):
    deadline=time.monotonic()+budget_seconds
    model=Model(root)
    model.usable()
    if model.outline is None:
        raise ValueError("A closed board contour is required for full-board planning")
    nets=_connections(root)
    if set(widths)!=set(nets):
        raise ValueError(f"Supply an explicit width for every routed net: {sorted(nets)}")
    if any(not math.isfinite(w) or w<=0 for w in widths.values()):
        raise ValueError("All widths must be finite and positive")
    known={e.get("name") for e in root.findall("./drawing/board/elements/element")}
    if len(movable)!=len(set(movable)) or not set(movable)<=known:
        raise ValueError("Movable component names must exist and be unique")
    for signal in root.findall("./drawing/board/signals/signal"):
        if signal.get("name") in nets and (signal.findall("via") or signal.findall("polygon")):
            raise ValueError("Full replacement cannot preserve existing vias/pours in routed nets")
    best=None
    complete_best=None
    complete_root=None
    baseline={finding_key(f) for f in audit(root)["findings"]}
    for base,moves in placement_candidates(root,movable):
        for mode in ("constrained","wide","short"):
            if time.monotonic()>deadline:
                if complete_best is not None:
                    return complete_best,complete_root
                if best is None:
                    best={"complete":False,"routes":[],"moves":[],"findings":[],"blocked":[],"length_mm":0}
                best["blocked"].append({"code":"planning_budget","detail":"No complete plan within the bounded search"})
                return best,None
            work=copy.deepcopy(base)
            for signal in work.findall("./drawing/board/signals/signal"):
                if signal.get("name") in nets:
                    for wire in list(signal.findall("wire")):
                        signal.remove(wire)
            spans={net:sum(math.dist(pad_target(work,pads[0])[:2],pad_target(work,p)[:2]) for p in pads[1:]) for net,pads in nets.items()}
            if mode=="wide":
                order=sorted(nets,key=lambda n:(-widths[n],-len(nets[n]),n))
            elif mode=="short":
                order=sorted(nets,key=lambda n:(spans[n],n))
            else:
                order=sorted(nets,key=lambda n:(-len(nets[n]),-spans[n],n))
            routes=[]
            blocked=[]
            for net in order:
                pads=nets[net]
                tree=[pads[0]]
                todo=pads[1:]
                while todo:
                    pairs=sorted((math.dist(pad_target(work,a)[:2],pad_target(work,b)[:2]),a,b) for a in todo for b in tree)
                    selected=None
                    for _,a,b in pairs[:6]:
                        route=plan_connection(work,a,b,widths[net],deadline=deadline)
                        if route["points"]:
                            selected=route
                            break
                    if selected is None:
                        blocked.append({"net":net,"pads":list(todo),"code":"no_legal_route"})
                        break
                    append_route(work,selected)
                    routes.append(selected)
                    tree.append(selected["from_pad"])
                    todo.remove(selected["from_pad"])
                if blocked:
                    break
            for net,pads in nets.items():
                missing=[p for p in pads[1:] if not connected(work,pads[0],p)]
                if missing and not any(b["net"]==net for b in blocked):
                    blocked.append({"net":net,"pads":missing,"code":"unconnected"})
            checked=audit(work)
            findings=[f for f in checked["findings"] if finding_key(f) not in baseline]
            complete=not blocked and not findings
            candidate={"complete":complete,"routes":routes,"moves":moves,"findings":findings,"blocked":blocked,
                       "length_mm":round(sum(r["length_mm"] for r in routes),3),"strategy":mode,
                       "existing_findings":[f for f in checked["findings"] if finding_key(f) in baseline]}
            if best is None or (len(blocked)+len(findings),candidate["length_mm"]) < (len(best["blocked"])+len(best["findings"]),best["length_mm"]):
                best=candidate
            if complete and (complete_best is None or candidate["length_mm"]<complete_best["length_mm"]):
                complete_best,complete_root=candidate,work
        if complete_best is not None:
            return complete_best,complete_root
    return best,None
