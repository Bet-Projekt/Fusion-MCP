"""Shared, conservative copper geometry for search, audit and Fusion read-back.

GEOS measures distances between complete linear geometries. Curves have at most
0.001 mm chord error; round buffers are circumscribed, never smaller than copper.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
import xml.etree.ElementTree as ET

import numpy as np
import shapely
from shapely import affinity
from shapely.geometry import Point, LineString, Polygon, box
from shapely.ops import polygonize_full, unary_union, nearest_points

from .eagle import parse_rot
from .stitch import _mm, _ring, _xf

ERROR = 0.001
RESERVE = 0.01
EPS = 1e-7


def number(el, key, default=0.0):
    value = float(el.get(key, default))
    if not math.isfinite(value):
        raise ValueError(f"Non-finite geometry: {key}")
    return value


def rounded(geometry, radius):
    if radius <= 0:
        return geometry
    q = max(8, math.ceil(math.pi / (4 * math.acos(max(-1, 1 - ERROR / max(radius, ERROR))))))
    # Circumscribe the circular arcs rather than inscribing them.
    return geometry.buffer(radius / math.cos(math.pi / (4*q)), quad_segs=q)


def arc_points(el):
    a = (number(el, "x1"), number(el, "y1"))
    b = (number(el, "x2"), number(el, "y2"))
    angle = math.radians(number(el, "curve"))
    if abs(angle) < EPS:
        return [a, b], 0.0
    chord = math.dist(a,b)
    if chord < EPS or abs(angle) >= 2*math.pi-EPS:
        raise ValueError("Unsupported degenerate/full-circle wire arc")
    radius = chord/(2*math.sin(abs(angle)/2))
    offset = chord/(2*math.tan(angle/2))
    cx = (a[0]+b[0])/2 - (b[1]-a[1])/chord*offset
    cy = (a[1]+b[1])/2 + (b[0]-a[0])/chord*offset
    start = math.atan2(a[1]-cy,a[0]-cx)
    step = 2*math.acos(max(-1,1-ERROR/max(radius,ERROR)))
    n = max(2,math.ceil(abs(angle)/step))
    pts = [(cx+radius*math.cos(start+angle*i/n),cy+radius*math.sin(start+angle*i/n)) for i in range(n+1)]
    pts[0],pts[-1] = a,b
    return pts, ERROR


def polygon_shape(el):
    vertices = list(el.findall("vertex"))
    if len(vertices) < 3:
        raise ValueError("Polygon has fewer than three vertices")
    points=[]
    for a,b in zip(vertices,vertices[1:]+vertices[:1]):
        wire=ET.Element("wire",x1=a.get("x"),y1=a.get("y"),x2=b.get("x"),y2=b.get("y"),curve=a.get("curve","0"))
        pts,_=arc_points(wire)
        points.extend(pts[:-1])
    shape=Polygon(points)
    if not shape.is_valid or shape.area <= EPS:
        raise ValueError("Invalid/self-intersecting polygon")
    return rounded(shape,ERROR) if any(number(v,"curve") for v in vertices) else shape


@dataclass
class Item:
    id: str
    kind: str
    net: str | None
    layers: frozenset
    shape: object
    line: object = None
    width: float = 0.0
    pad: str | None = None
    curved: bool = False


def self_clearance(item,required):
    """Check separated portions of one path; local bend copper is one joint."""
    line=item.line.simplify(0,preserve_topology=False)
    points=list(line.coords)
    lengths=[0.0]
    segments=[]
    for a,b in zip(points,points[1:]):
        segments.append(LineString([a,b]))
        lengths.append(lengths[-1]+math.dist(a,b))
    for i,a in enumerate(segments):
        for j,b in enumerate(segments[:max(0,i-1)]):
            if a.distance(b)>item.width+required:
                continue
            x,y=nearest_points(a,b)
            along=abs(lengths[i]+a.project(x)-lengths[j]-b.project(y))
            if along>2*(item.width+required) and a.distance(b)+EPS<item.width+required:
                return finding("self_clearance",item,measured=max(0,a.distance(b)-item.width),required=required,point=x)
    return None


def finding(code, a, b=None, measured=None, required=None, point=None, severity="error"):
    if point is None:
        point=a.shape.representative_point()
        if b is not None:
            point=nearest_points(a.shape,b.shape)[0]
    return {"code":code,"severity":severity,"objects":[a.id]+([b.id] if b else []),
            "nets":[a.net]+([b.net] if b else []),"x_mm":round(point.x,5),"y_mm":round(point.y,5),
            "measured_mm":None if measured is None else round(measured,6),
            "required_mm":required}


class Model:
    def __init__(self, root):
        self.root=root
        self.board=root.find("./drawing/board")
        if self.board is None:
            raise ValueError("No board in export")
        self.rules={p.get("name"):p.get("value") for p in self.board.findall("./designrules/param")}
        self.items=[]
        self.unsupported=[]
        self.net_classes={s.get("name"):s.get("class","0") for s in self.board.findall("./signals/signal")}
        self.classes={c.get("number"):c for c in self.board.findall("./classes/class")}
        self.pads={}
        self.outline=None
        self._outline()
        self._objects()

    def rule(self,name,default=0.0):
        return _mm(self.rules.get(name),default)

    def _outline(self):
        edges=[]
        segments=[]
        circles=[]
        curved=False
        for w in self.board.findall("./plain/wire"):
            if w.get("layer")=="20":
                pts,_=arc_points(w)
                curved|=bool(number(w,"curve"))
                edges.append(LineString(pts))
                segments.extend(zip(pts,pts[1:]))
        for c in self.board.findall("./plain/circle"):
            if c.get("layer")=="20":
                circles.append(rounded(Point(number(c,"x"),number(c,"y")),number(c,"radius")))
        if edges:
            faces,cuts,dangles,invalid=polygonize_full(unary_union(edges))
            if cuts.length>ERROR or dangles.length>ERROR or not invalid.is_empty:
                self.unsupported.append("Open, ambiguous or invalid board contour")
            selected=[]
            for face in faces.geoms:
                p=face.representative_point()
                hits=sum(1 for a,b in segments if (a[1]>p.y)!=(b[1]>p.y)
                         and p.x < a[0]+(b[0]-a[0])*(p.y-a[1])/(b[1]-a[1]))
                if hits%2:
                    selected.append(face)
            self.outline=unary_union(selected)
            for c in circles:
                self.outline=self.outline.difference(c)
            if curved:
                self.outline=self.outline.buffer(-2*ERROR)
        elif circles:
            circles.sort(key=lambda s:s.area,reverse=True)
            self.outline=circles[0]
            for c in circles[1:]:
                self.outline=self.outline.difference(c)
        if self.outline is not None and (self.outline.is_empty or not self.outline.is_valid):
            self.unsupported.append("Invalid/empty board area")

    def _add(self,item):
        if not item.shape.is_valid or item.shape.is_empty:
            self.unsupported.append(f"Invalid geometry: {item.id}")
            return
        self.items.append(item)
        if item.pad:
            self.pads[item.pad]=item

    def _objects(self):
        pad_nets={(c.get("element"),c.get("pad")):s.get("name") for s in self.board.findall("./signals/signal") for c in s.findall("contactref")}
        for s in self.board.findall("./signals/signal"):
            net=s.get("name")
            for i,w in enumerate(s.findall("wire")):
                layer=int(w.get("layer"))
                if layer==19:
                    continue
                if not 1<=layer<=16:
                    self.unsupported.append(f"Unknown copper layer {layer}")
                    continue
                pts,error=arc_points(w)
                line=LineString(pts)
                width=number(w,"width")
                if width<=0:
                    self.unsupported.append(f"Zero-width copper in {net}")
                    continue
                self._add(Item(f"{net}:wire:{i}","wire",net,frozenset({layer}),rounded(line,width/2+error),line,width,curved=bool(error)))
            for i,v in enumerate(s.findall("via")):
                extent=v.get("extent", "1-16").split("-")
                if len(extent)!=2:
                    self.unsupported.append(f"Invalid via extent in {net}")
                    continue
                layers=frozenset(range(int(extent[0]),int(extent[1])+1))
                drill=number(v,"drill")
                diameter=max(number(v,"diameter"),drill+2*_ring(self.rules,"Via",drill))
                self._add(Item(f"{net}:via:{i}","via",net,layers,rounded(Point(number(v,"x"),number(v,"y")),diameter/2)))
            if s.findall("polygon"):
                self.unsupported.append(f"{net}: copper pours need authoritative filled geometry")
        packages={(lib.get("name"),p.get("name")):p for lib in self.board.findall("./libraries/library") for p in lib.findall("./packages/package")}
        for el in self.board.findall("./elements/element"):
            package=packages.get((el.get("library"),el.get("package")))
            if package is None:
                self.unsupported.append(f"Missing package for {el.get('name')}")
                continue
            angle,mirrored=parse_rot(el.get("rot"))
            def transform(shape):
                shape=affinity.rotate(shape,angle,origin=(0,0))
                if mirrored:
                    shape=affinity.scale(shape,xfact=-1,yfact=1,origin=(0,0))
                return affinity.translate(shape,number(el,"x"),number(el,"y"))
            for p in list(package.findall("pad"))+list(package.findall("smd")):
                try:
                    name=f"{el.get('name')}.{p.get('name')}"
                    shape=self._pad_shape(p)
                    shape=affinity.rotate(shape,parse_rot(p.get("rot"))[0],origin=(0,0))
                    shape=affinity.translate(shape,number(p,"x"),number(p,"y"))
                    layer=16 if (p.get("layer")=="1")==mirrored else 1
                    layers=frozenset(range(1,17)) if p.tag=="pad" else frozenset({layer})
                    self._add(Item(name,p.tag,pad_nets.get((el.get("name"),p.get("name"))),layers,transform(shape),pad=name))
                except ValueError as exc:
                    self.unsupported.append(f"{el.get('name')}.{p.get('name')}: {exc}")
            for i,h in enumerate(package.findall("hole")):
                shape=rounded(Point(number(h,"x"),number(h,"y")),number(h,"drill")/2)
                self._add(Item(f"{el.get('name')}:hole:{i}","hole",None,frozenset(range(1,17)),transform(shape)))
            for i,p in enumerate(package):
                if p.get("layer") in ("20","41","42","43"):
                    if p.get("layer")=="20":
                        self.unsupported.append(f"Package contour: {el.get('name')}")
                    else:
                        self._restrict(p,f"{el.get('name')}:restrict:{i}",transform)
            self._milling(package,el.get("name"),transform)
        plain=self.board.find("plain")
        for i,p in enumerate(list(plain) if plain is not None else []):
            if p.tag=="hole":
                self._add(Item(f"hole:{i}","hole",None,frozenset(range(1,17)),rounded(Point(number(p,"x"),number(p,"y")),number(p,"drill")/2)))
            elif p.get("layer") in ("41","42","43"):
                self._restrict(p,f"restrict:{i}",lambda shape:shape)
            elif p.get("layer") in ("1","16"):
                self.unsupported.append(f"Unassigned plain copper {p.tag}:{i}")
        if plain is not None:
            self._milling(plain,"board",lambda shape:shape)

    def _milling(self,elements,name,transform):
        wires=[]
        for i,el in enumerate(elements):
            if el.get("layer")!="46":
                continue
            if el.tag=="wire":
                pts,error=arc_points(el)
                line=LineString(pts)
                wires.append(line)
                if number(el,"width")>0:
                    self._add(Item(f"{name}:slot:{i}","hole",None,frozenset(range(1,17)),transform(rounded(line,number(el,"width")/2+error))))
            elif el.tag=="circle":
                self._add(Item(f"{name}:slot:{i}","hole",None,frozenset(range(1,17)),transform(rounded(Point(number(el,"x"),number(el,"y")),number(el,"radius")+number(el,"width")/2))))
            elif el.tag in ("polygon","rectangle"):
                shape=polygon_shape(el) if el.tag=="polygon" else box(number(el,"x1"),number(el,"y1"),number(el,"x2"),number(el,"y2"))
                self._add(Item(f"{name}:slot:{i}","hole",None,frozenset(range(1,17)),transform(shape)))
            else:
                self.unsupported.append(f"Unsupported milling geometry: {name}/{el.tag}")
        if wires:
            faces,cuts,dangles,invalid=polygonize_full(unary_union(wires))
            for i,face in enumerate(faces.geoms):
                self._add(Item(f"{name}:closed-slot:{i}","hole",None,frozenset(range(1,17)),transform(rounded(face,ERROR))))
            if not invalid.is_empty:
                self.unsupported.append(f"Invalid milling outline: {name}")
            if (cuts.length>ERROR or dangles.length>ERROR) and any(el.get("layer")=="46" and el.tag=="wire" and number(el,"width")==0 for el in elements):
                self.unsupported.append(f"Open zero-width milling outline: {name}")

    def _pad_shape(self,p):
        if p.tag=="smd":
            dx,dy=number(p,"dx"),number(p,"dy")
            r=min(dx,dy)*number(p,"roundness")/200
            if dx<=0 or dy<=0 or not 0<=r<=min(dx,dy)/2:
                raise ValueError("Invalid SMD dimensions/roundness")
            if r<EPS:
                return box(-dx/2,-dy/2,dx/2,dy/2)
            core=box(-dx/2+r,-dy/2+r,dx/2-r,dy/2-r)
            if core.is_empty or core.area<EPS:
                core=LineString([(-dx/2+r,-dy/2+r),(dx/2-r,dy/2-r)]) if dx!=dy else Point(0,0)
            return rounded(core,r)
        drill=number(p,"drill")
        bottom_rules=dict(self.rules)
        for prefix in ("rv","rlMin","rlMax"):
            if prefix+"PadBottom" in self.rules:
                bottom_rules[prefix+"PadTop"]=self.rules[prefix+"PadBottom"]
        ring=max(_ring(self.rules,"Pad",drill),_ring(bottom_rules,"Pad",drill))
        diameter=max(number(p,"diameter"),drill+2*ring)
        r=diameter/2
        shape=p.get("shape","round")
        if shape=="round":
            return rounded(Point(0,0),r)
        if shape=="square":
            return box(-r,-r,r,r)
        if shape=="octagon":
            radius=r/math.cos(math.pi/8)
            return Polygon([(radius*math.cos(math.pi/8+i*math.pi/4),radius*math.sin(math.pi/8+i*math.pi/4)) for i in range(8)])
        if shape in ("long","offset"):
            elongation=self.rule("psElongationLong" if shape=="long" else "psElongationOffset",100)/100
            half=diameter*elongation/2
            copper=rounded(LineString([(-half,0),(half,0)]),r)
            return affinity.translate(copper,xoff=half) if shape=="offset" else copper
        raise ValueError(f"Unsupported pad shape {shape}")

    def _restrict(self,el,name,transform):
        layer=el.get("layer")
        layers=frozenset({1}) if layer=="41" else frozenset({16}) if layer=="42" else frozenset(range(1,17))
        try:
            if el.tag=="polygon":
                shape=polygon_shape(el)
            elif el.tag=="rectangle":
                shape=box(number(el,"x1"),number(el,"y1"),number(el,"x2"),number(el,"y2"))
                shape=affinity.rotate(shape,parse_rot(el.get("rot"))[0],origin="center")
            elif el.tag=="circle":
                circle=Point(number(el,"x"),number(el,"y"))
                shape=rounded(circle,number(el,"radius")+number(el,"width")/2)
            elif el.tag=="wire":
                pts,error=arc_points(el)
                shape=rounded(LineString(pts),number(el,"width")/2+error)
            else:
                raise ValueError(f"Unsupported restrict shape {el.tag}")
            self._add(Item(name,"restrict",None,layers,transform(shape)))
        except ValueError as exc:
            self.unsupported.append(str(exc))

    def clearance(self,a,b):
        if a.kind=="restrict" or b.kind=="restrict":
            return 0.0
        if a.kind==b.kind=="hole":
            return self.rule("mdDrill",0.2)
        if a.kind=="hole" or b.kind=="hole":
            return self.rule("mdCopperDimension",self.rule("mdDrill",0.2))
        names={"wire":"Wire","pad":"Pad","smd":"Smd","via":"Via"}
        x,y=names[a.kind],names[b.kind]
        required=max(self.rule(f"md{x}{y}",0.2),self.rule(f"md{y}{x}",0.0))
        for left,right in ((a.net,b.net),(b.net,a.net)):
            cls=self.classes.get(self.net_classes.get(left))
            if cls is not None:
                for c in cls.findall("clearance"):
                    if c.get("class")==self.net_classes.get(right):
                        required=max(required,_mm(c.get("value"),0.0))
        return required

    def usable(self):
        if self.unsupported:
            raise ValueError("Unsupported geometry: "+"; ".join(self.unsupported))


class Policy:
    """One route's explicit pad and attachment permissions, never net-wide exemptions."""
    def __init__(self,model,net,width,start,goal,allowed_pads=(),junctions=()):
        model.usable()
        self.model,self.net,self.width=model,net,width
        self.start,self.goal=tuple(start),tuple(goal)
        self.allowed_pads=set(allowed_pads)
        self.junctions=[tuple(p) for p in junctions]
        self.route_item=Item("proposed-route","wire",net,frozenset({16}),Point(start),width=width)

    def allowed_joint(self,item):
        if item.net!=self.net or item.kind!="wire":
            return []
        return [p for p in self.junctions if item.line.distance(Point(p))<=ERROR]

    def forbidden(self,item,reserve=0.0):
        if item.pad in self.allowed_pads and 16 in item.layers:
            return None
        margin=self.width/2+self.model.clearance(self.route_item,item)+reserve
        shape=rounded(item.shape,margin)
        for p in self.allowed_joint(item):
            # Only the local attachment region is exempt, never the rest of a net.
            shape=shape.difference(rounded(Point(p),self.width+item.width+self.model.clearance(self.route_item,item)+2*reserve))
        return shape

    def paint(self,grid):
        xx,yy=np.meshgrid(grid.X,grid.Y,indexing="ij")
        blocked=np.zeros(xx.shape,bool)
        if self.model.outline is not None:
            safe=self.model.outline.buffer(-(self.width/2+self.model.rule("mdCopperDimension",0.3)+RESERVE))
            blocked|=~shapely.intersects_xy(safe,xx,yy)
        for item in self.model.items:
            if 16 not in item.layers and not item.pad:
                continue
            shape=self.forbidden(item,RESERVE)
            if shape is not None and not shape.is_empty:
                minx,miny,maxx,maxy=shape.bounds
                i0,j0=grid.ij(minx,miny)
                i1,j1=grid.ij(maxx,maxy)
                i0,j0=max(0,i0-1),max(0,j0-1)
                i1,j1=min(grid.nx-1,i1+1),min(grid.ny-1,j1+1)
                if i1>=i0 and j1>=j0:
                    blocked[i0:i1+1,j0:j1+1]|=shapely.intersects_xy(shape,xx[i0:i1+1,j0:j1+1],yy[i0:i1+1,j0:j1+1])
        grid.blocked={16:blocked}
        grid.layers=(16,)
        grid.via_blocked=np.ones_like(blocked)

    def segment_clear(self,a,b):
        line=LineString([a,b])
        if self.model.outline is not None:
            if not self.model.outline.covers(rounded(line,self.width/2+self.model.rule("mdCopperDimension",0.3))):
                return False
        return all(shape is None or line.disjoint(shape)
                   for item in self.model.items if 16 in item.layers or item.pad
                   for shape in [self.forbidden(item)])

    def findings(self,points):
        line=LineString(points)
        copper=rounded(line,self.width/2)
        route=Item("proposed-route","wire",self.net,frozenset({16}),copper,line,self.width)
        out=[]
        if math.dist(points[0],self.start)>ERROR or math.dist(points[-1],self.goal)>ERROR:
            out.append(finding("unexpected_endpoint",route))
        if not line.is_simple:
            out.append(finding("self_intersection",route))
        close=self_clearance(route,self.model.clearance(route,route))
        if close:
            out.append(close)
        segments=[LineString([a,b]) for a,b in zip(points,points[1:])]
        for i,a in enumerate(segments):
            for j,b in enumerate(segments[:i]):
                intersection=a.intersection(b)
                if intersection.length>EPS or (i-j>1 and not intersection.is_empty):
                    out.append(finding("self_overlap_or_loop",route))
        if self.model.outline is not None:
            required=self.model.rule("mdCopperDimension",0.3)
            if not self.model.outline.covers(rounded(line,self.width/2+required)):
                out.append(finding("board_clearance",route,measured=copper.distance(self.model.outline.boundary),required=required))
        for item in self.model.items:
            if 16 not in item.layers and not item.pad:
                continue
            if item.pad in self.allowed_pads and 16 in item.layers:
                hit=line.intersection(item.shape)
                endpoints=[Point(p) for p in (points[0],points[-1]) if item.shape.covers(Point(p))]
                if not hit.is_empty and (not endpoints or hit.geom_type not in ("Point","LineString")):
                    out.append(finding("pad_through",route,item))
                continue
            required=self.model.clearance(route,item)
            joints=self.allowed_joint(item)
            if joints:
                intersection=line.intersection(item.line)
                if intersection.length>EPS:
                    out.append(finding("same_net_overlap",route,item))
                    continue
                if not intersection.is_empty and any(intersection.distance(Point(p))>ERROR for p in joints):
                    out.append(finding("unplanned_junction",route,item))
                    continue
            forbidden=self.forbidden(item)
            if forbidden is not None and not line.disjoint(forbidden):
                measured=copper.distance(item.shape)
                code="pad_through" if item.pad and copper.intersects(item.shape) else "clearance"
                if item.pad and 16 not in item.layers:
                    code="pad_projection_clearance"
                if item.kind=="wire" and copper.intersects(item.shape):
                    code="same_net_crossing" if item.net==self.net else "short_circuit"
                out.append(finding(code,route,item,measured,required))
        return out


def audit(root):
    model=Model(root)
    findings=[{"code":"unsupported_geometry","severity":"error","detail":s} for s in model.unsupported]
    if model.outline is None:
        findings.append({"code":"missing_board_contour","severity":"error"})
    junctions=[]
    nonwires=[i for i in model.items if i.kind!="wire"]
    for index,a in enumerate(nonwires):
        for b in nonwires[:index]:
            if not a.layers & b.layers or a.kind=="restrict" or b.kind=="restrict":
                continue
            required=model.clearance(a,b)
            distance=a.shape.distance(b.shape)
            if distance+EPS<required or a.shape.intersects(b.shape):
                findings.append(finding("fixed_object_clearance",a,b,distance,required))
    wires=[i for i in model.items if i.kind=="wire"]
    for i,a in enumerate(wires):
        if not a.line.is_simple:
            findings.append(finding("self_intersection",a))
        for b in wires[:i]:
            if a.net!=b.net or not a.layers & b.layers:
                continue
            hit=a.line.intersection(b.line)
            if hit.geom_type=="Point" and all(hit.distance(Point(p))>ERROR for p in
                    (a.line.coords[0],a.line.coords[-1],b.line.coords[0],b.line.coords[-1])):
                findings.append(finding("same_net_crossing",a,b,point=hit))
    for a in wires:
        if model.outline is not None:
            edge=model.rule("mdCopperDimension",0.3)
            if not model.outline.covers(rounded(a.line,a.width/2+edge)):
                findings.append(finding("board_clearance",a,measured=a.shape.distance(model.outline.boundary),required=edge))
        for p in (i for i in model.items if i.kind!="wire" and (a.layers & i.layers or i.pad)):
            if p.pad and a.layers & p.layers and p.net==a.net and any(p.shape.covers(Point(q)) for q in (a.line.coords[0],a.line.coords[-1])):
                continue
            required=model.clearance(a,p)
            distance=a.shape.distance(p.shape)
            if distance+EPS<required or a.shape.intersects(p.shape):
                code="pad_through" if p.pad and a.shape.intersects(p.shape) else "clearance"
                if p.pad and not a.layers & p.layers:
                    code="pad_projection_clearance"
                findings.append(finding(code,a,p,distance,required))
    # Merge only unambiguous collinear continuations before checking wire interactions.
    from shapely.ops import linemerge
    grouped={}
    for w in wires:
        grouped.setdefault((w.net,tuple(w.layers),w.width),[]).append(w)
    merged=[]
    for (net,layers,width),items in grouped.items():
        duplicate=any(a.line.intersection(b.line).length>EPS for i,a in enumerate(items) for b in items[:i])
        if duplicate:
            findings.append(finding("same_net_overlap",items[0]))
        lines=unary_union([i.line for i in items])
        if hasattr(lines,"geoms"):
            lines=linemerge(lines)
        lines=list(lines.geoms) if hasattr(lines,"geoms") else [lines]
        for n,line in enumerate(lines):
            merged.append(Item(f"{net}:chain:{n}","wire",net,frozenset(layers),rounded(line,width/2),line,width))
            close=self_clearance(merged[-1],model.clearance(merged[-1],merged[-1]))
            if close:
                findings.append(close)
            if line.is_ring:
                findings.append(finding("loop",merged[-1]))
    # Cycles with branches need a graph test: linemerge alone only detects rings.
    for net in {w.net for w in wires}:
        for layer in {l for w in wires if w.net==net for l in w.layers}:
            network=unary_union([w.line for w in wires if w.net==net and layer in w.layers])
            lines=list(network.geoms) if hasattr(network,"geoms") else [network]
            parent={}
            def leader(p):
                parent.setdefault(p,p)
                while parent[p]!=p:
                    parent[p]=parent[parent[p]]
                    p=parent[p]
                return p
            cyclic=False
            for line in lines:
                for a,b in zip(line.coords,list(line.coords)[1:]):
                    a,b=tuple(round(v,6) for v in a),tuple(round(v,6) for v in b)
                    x,y=leader(a),leader(b)
                    if x==y:
                        cyclic=True
                    else:
                        parent[x]=y
            if cyclic and not any(f["code"]=="loop" and net in f.get("nets",[]) for f in findings):
                findings.append(finding("loop",next(w for w in wires if w.net==net)))
    for i,a in enumerate(merged):
        for b in merged[:i]:
            if not a.layers & b.layers:
                continue
            distance=a.shape.distance(b.shape)
            required=model.clearance(a,b)
            hit=a.line.intersection(b.line)
            if a.net==b.net and not hit.is_empty:
                pts=list(hit.geoms) if hasattr(hit,"geoms") else [hit]
                if all(p.geom_type=="Point" and (p.distance(Point(a.line.coords[0]))<ERROR or p.distance(Point(a.line.coords[-1]))<ERROR
                       or p.distance(Point(b.line.coords[0]))<ERROR or p.distance(Point(b.line.coords[-1]))<ERROR) for p in pts):
                    junctions.extend({"net":a.net,"layer":min(a.layers),"x_mm":p.x,"y_mm":p.y,"intent":"unknown_existing"} for p in pts)
                    windows=unary_union([rounded(p,a.width+b.width+required) for p in pts])
                    forbidden=rounded(b.shape,a.width/2+required).difference(windows)
                    if a.line.disjoint(forbidden):
                        continue
            if distance+EPS<required or a.shape.intersects(b.shape):
                code="same_net_crossing" if a.net==b.net else "short_circuit" if a.shape.intersects(b.shape) else "clearance"
                findings.append(finding(code,a,b,distance,required))
    return {"ok":not findings,"findings":findings,"junctions":junctions,"geometry_error_bound_mm":3*ERROR}
