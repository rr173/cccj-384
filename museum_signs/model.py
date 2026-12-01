"""Domain types, tolerant JSON input normalization and finite-grid validation.

Coordinate convention
---------------------
A cell is an integer pair ``(x, y)`` with ``x`` increasing to the east and
``y`` increasing to the south (screen/row coordinates).  The four travel
directions are ``N=(0,-1)``, ``E=(1,0)``, ``S=(0,1)``, ``W=(-1,0)``.

The reflection table is authoritative data:
``table[orientation][incoming_direction] = outgoing_direction``.
Orientation tokens are opaque strings (commonly ``"/"`` and ``"\\"``).
"""

from __future__ import annotations

import copy
import re
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

Cell = Tuple[int, int]
# Occupant: ("M", piece_id_or_None, orientation) | ("L", label_id, None)
Occ = Tuple[str, Optional[str], Optional[str]]
State = Tuple[Tuple[Cell, Optional[Occ]], ...]

DIR_VECTORS: Dict[str, Cell] = {
    "N": (0, -1),
    "E": (1, 0),
    "S": (0, 1),
    "W": (-1, 0),
}
OPPOSITE: Dict[str, str] = {"N": "S", "S": "N", "E": "W", "W": "E"}
# Canonical ordering used by every lexicographic tie-break.
DIR_ORDER: Tuple[str, ...] = ("N", "E", "S", "W")

_DIRECTION_ALIASES: Dict[str, str] = {
    "N": "N", "NORTH": "N", "UP": "N", "U": "N", "上": "N", "北": "N", "北/上": "N",
    "E": "E", "EAST": "E", "RIGHT": "E", "R": "E", "右": "E", "东": "E",
    "S": "S", "SOUTH": "S", "DOWN": "S", "D": "S", "下": "S", "南": "S",
    "W": "W", "WEST": "W", "LEFT": "W", "L": "W", "左": "W", "西": "W",
    "0": "N", "1": "E", "2": "S", "3": "W",
}

_ORIENTATION_ALIASES: Dict[str, str] = {
    "/": "/", "SLASH": "/", "FORWARD_SLASH": "/", "FORWARD": "/", "斜": "/",
    "\\": "\\", "BACKSLASH": "\\", "BACK_SLASH": "\\", "BACK": "\\", "反斜": "\\",
    "\\\\": "\\",
}


class PuzzleError(ValueError):
    """Raised when the simulation input is malformed or violates the finite grid."""

    def __init__(self, code: str, message: str, details: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}


def norm_direction(value: Any) -> str:
    """Normalize a direction token to one of N/E/S/W."""
    if value is None:
        raise PuzzleError("BAD_DIRECTION", "direction is null")
    if isinstance(value, int) and not isinstance(value, bool):
        if value in (0, 1, 2, 3):
            return DIR_ORDER[value]
        raise PuzzleError("BAD_DIRECTION", f"numeric direction out of range: {value}")
    token = str(value).strip()
    key = token.upper()
    if key in _DIRECTION_ALIASES:
        return _DIRECTION_ALIASES[key]
    if token in _DIRECTION_ALIASES:
        return _DIRECTION_ALIASES[token]
    # Chinese single chars handled above; try stripping whitespace/quotes.
    compact = token.replace(" ", "")
    if compact in _DIRECTION_ALIASES:
        return _DIRECTION_ALIASES[compact]
    raise PuzzleError("BAD_DIRECTION", f"unknown direction token: {value!r}")


def norm_orientation(value: Any) -> str:
    """Normalize a mirror orientation token (slash aliases collapse)."""
    if value is None:
        raise PuzzleError("BAD_ORIENTATION", "orientation is null")
    token = str(value).strip()
    if token in _ORIENTATION_ALIASES:
        return _ORIENTATION_ALIASES[token]
    upper = token.upper()
    if upper in _ORIENTATION_ALIASES:
        return _ORIENTATION_ALIASES[upper]
    return token  # opaque custom orientation (table defines its behaviour)


def parse_cell(value: Any, *, what: str = "cell") -> Cell:
    """Parse a coordinate in ``[x, y]`` / ``{"x":..,"y":..}`` / ``"x,y"`` form."""
    if isinstance(value, (list, tuple)) and len(value) == 2:
        try:
            x, y = int(value[0]), int(value[1])
        except (TypeError, ValueError) as exc:
            raise PuzzleError("BAD_CELL", f"{what}: non-integer coordinate {value!r}") from exc
        return (x, y)
    if isinstance(value, Mapping):
        if "x" in value and "y" in value:
            return (int(value["x"]), int(value["y"]))
        if "X" in value and "Y" in value:
            return (int(value["X"]), int(value["Y"]))
        if "col" in value and "row" in value:
            return (int(value["col"]), int(value["row"]))
        if "column" in value and "row" in value:
            return (int(value["column"]), int(value["row"]))
        if "c" in value and "r" in value:
            return (int(value["c"]), int(value["r"]))
        if "列" in value and "行" in value:
            return (int(value["列"]), int(value["行"]))
        if "横坐标" in value and "纵坐标" in value:
            return (int(value["横坐标"]), int(value["纵坐标"]))
        if "格" in value and isinstance(value["格"], (list, tuple)) and len(value["格"]) == 2:
            return (int(value["格"][0]), int(value["格"][1]))
    if isinstance(value, str):
        m = re.fullmatch(r"\s*\(?\s*(-?\d+)\s*[,，]\s*(-?\d+)\s*\)?\s*", value)
        if m:
            return (int(m.group(1)), int(m.group(2)))
    raise PuzzleError("BAD_CELL", f"{what}: cannot parse coordinate {value!r}")


def cell_key(c: Cell) -> str:
    return f"{c[0]},{c[1]}"


def cell_code_tuple(c: Cell) -> Tuple[int, int]:
    return (c[0], c[1])


def opposite(d: str) -> str:
    return OPPOSITE[norm_direction(d)]


def move(c: Cell, d: str) -> Cell:
    dx, dy = DIR_VECTORS[norm_direction(d)]
    return (c[0] + dx, c[1] + dy)


def m_occ(piece_id: Optional[str], orientation: str) -> Occ:
    return ("M", piece_id, norm_orientation(orientation))


def l_occ(label_id: str) -> Occ:
    return ("L", str(label_id), None)


def occ_code(occ: Optional[Occ]) -> Tuple[int, str, str]:
    """Canonical comparable code for a furnishing occupant (lex tie-break)."""
    if occ is None:
        return (0, "", "")
    kind, ident, orient = occ
    if kind == "M":
        return (1, ident or "", orient or "")
    return (2, ident or "", orient or "")


def occ_to_json(occ: Optional[Occ]) -> Optional[Dict[str, Any]]:
    if occ is None:
        return None
    kind, ident, orient = occ
    if kind == "M":
        return {"kind": "mirror", "piece_id": ident, "orientation": orient}
    return {"kind": "label", "label_id": ident}


def state_to_json(state: State) -> Dict[str, Any]:
    return {cell_key(c): occ_to_json(o) for c, o in state}


@dataclass(frozen=True)
class Label:
    id: str
    text: str
    cell: Cell
    direction: Optional[str]          # arrival heading that reads the sign (None=omnidirectional)
    substitute: bool = False
    fixed: bool = False
    raw: Dict[str, Any] = field(default_factory=dict, hash=False, compare=False)


@dataclass(frozen=True)
class Piece:
    id: str
    orientations: Tuple[str, ...]
    pinned: bool = False
    temporary: bool = False
    raw: Dict[str, Any] = field(default_factory=dict, hash=False, compare=False)


@dataclass(frozen=True)
class Observer:
    id: str
    cell: Cell
    directions: Tuple[str, ...]


@dataclass(frozen=True)
class Group:
    id: str
    must_see: Tuple[str, ...]
    forbidden: Tuple[str, ...]
    observers: Optional[Tuple[str, ...]] = None
    directions: Optional[Tuple[str, ...]] = None
    name: str = ""


@dataclass
class Puzzle:
    name: str
    min_x: int
    min_y: int
    max_x: int
    max_y: int
    walls: frozenset = frozenset()
    blocked: frozenset = frozenset()          # input "occupied" impassable cells
    table: Dict[str, Dict[str, str]] = field(default_factory=dict)
    table_order: Tuple[str, ...] = ()
    observers: Tuple[Observer, ...] = ()
    slots: Tuple[Cell, ...] = ()
    pieces: Tuple[Piece, ...] = ()
    inventory_mode: bool = True
    labels: Tuple[Label, ...] = ()
    groups: Tuple[Group, ...] = ()
    during_groups: Tuple[Group, ...] = ()
    current: Dict[Cell, Occ] = field(default_factory=dict)
    pinned_cells: frozenset = frozenset()
    decision_cells: Tuple[Cell, ...] = ()
    options: Dict[str, Any] = field(default_factory=dict)
    warnings: Tuple[str, ...] = ()
    raw: Dict[str, Any] = field(default_factory=dict)

    # -- derived helpers -------------------------------------------------
    def in_bounds(self, c: Cell) -> bool:
        return self.min_x <= c[0] <= self.max_x and self.min_y <= c[1] <= self.max_y

    def impassable(self, c: Cell) -> bool:
        return c in self.walls or c in self.blocked

    def label_at(self, c: Cell) -> Optional[Label]:
        for lab in self.labels:
            if lab.cell == c:
                return lab
        return None

    def labels_at(self, c: Cell) -> Tuple[Label, ...]:
        return tuple(lab for lab in self.labels if lab.cell == c)

    def piece(self, pid: Optional[str]) -> Optional[Piece]:
        if pid is None:
            return None
        for p in self.pieces:
            if p.id == pid:
                return p
        return None

    def orientations_for(self, pid: Optional[str]) -> Tuple[str, ...]:
        p = self.piece(pid) if self.inventory_mode else None
        if p is not None:
            return p.orientations
        return self.table_order

    def is_pinned(self, c: Cell) -> bool:
        return c in self.pinned_cells

    def cell_count(self) -> int:
        return (self.max_x - self.min_x + 1) * (self.max_y - self.min_y + 1)


# ---------------------------------------------------------------------------
# tolerant field extraction
# ---------------------------------------------------------------------------

def _first(data: Mapping[str, Any], keys: Sequence[str], default: Any = None) -> Any:
    for k in keys:
        if k in data and data[k] is not None:
            return data[k]
    return default


def _as_list(value: Any) -> List[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


def _norm_ruleset(raw: Any, *, default_id: str = "rules") -> Tuple[Group, ...]:
    """Normalize a final/during rule set.

    Accepted shapes:
      * ``{"groups": [...]}``
      * a list of group objects
      * a single group object ``{"must_see": [...], "forbidden": [...]}``
      * ``{"must_see": [...], "forbidden": [...]}``
    """
    if raw is None:
        return ()
    if isinstance(raw, Mapping) and "groups" in raw:
        raw = raw["groups"]
    groups: List[Group] = []
    if isinstance(raw, Mapping) and ("must_see" in raw or "forbidden" in raw):
        raw = [raw]
    if isinstance(raw, Mapping) and isinstance(raw.get("rules"), list):
        raw = raw["rules"]
    for i, g in enumerate(_as_list(raw)):
        if not isinstance(g, Mapping):
            # shorthand: a list of texts? treat as must_see group
            if isinstance(g, str):
                groups.append(Group(id=f"{default_id}-{i}", must_see=(g,), forbidden=()))
            continue
        gid = str(_first(g, ("id", "name", "group", "audience", "人群", "编号", "人群id"), f"{default_id}-{i}"))
        name = str(_first(g, ("name", "label", "title", "人群名称"), gid))
        must = _first(g, ("must_see", "must_show", "required", "must_display", "必须可见", "mustsee",
                            "必见", "必须看到", "须可见", "引导文本"), [])
        forb = _first(g, ("forbidden", "must_not_see", "banned", "forbid", "禁止可见",
                            "forbidden_texts", "donotsee", "禁见", "禁止", "禁止文本"), [])
        obs = _first(g, ("observers", "observation_points", "points", "observer_ids", "观察点",
                          "观察点列表"), None)
        dirs = _first(g, ("directions", "orientation", "facing", "朝向", "观察方向"), None)
        groups.append(Group(
            id=gid,
            name=name,
            must_see=tuple(str(t) for t in _as_list(must)),
            forbidden=tuple(str(t) for t in _as_list(forb)),
            observers=tuple(str(o) for o in _as_list(obs)) if obs is not None else None,
            directions=tuple(norm_direction(d) for d in _as_list(dirs)) if dirs is not None else None,
        ))
    return tuple(groups)


def normalize_puzzle(raw: Mapping[str, Any], *, baseline_state: Optional[State] = None,
                      pinned_extra: Iterable[Cell] = ()) -> Puzzle:
    """Validate and normalize a raw simulation-input mapping into a :class:`Puzzle`.

    ``baseline_state`` overrides the parsed current layout (used after a seal
    event so confirmed operations become the new baseline).
    """
    if not isinstance(raw, Mapping):
        raise PuzzleError("BAD_INPUT", "request body must be a JSON object")
    warnings: List[str] = []

    # allow {"input": {...}} / {"puzzle": {...}} wrappers
    if ("grid" not in raw and "width" not in raw and "observers" not in raw
            and "reflection_table" not in raw and ("input" in raw or "puzzle" in raw)):
        inner = raw.get("input") or raw.get("puzzle")
        if isinstance(inner, Mapping):
            raw = inner

    name = str(_first(raw, ("name", "title", "scenario", "id", "名称", "场景名", "场景"), "unnamed"))

    # ---- grid bounds -----------------------------------------------------
    width = _first(raw, ("width", "cols", "columns", "col_count", "w", "宽", "宽度", "列数"), None)
    height = _first(raw, ("height", "rows", "row_count", "h", "高", "高度", "行数"), None)
    grid = _first(raw, ("grid", "grid_size", "size", "dimensions", "bounds",
                         "网格", "格网", "房间", "尺寸"), None)
    min_x = min_y = 0
    max_x = max_y = -1
    if isinstance(grid, Mapping) and ("width" in grid or "cols" in grid or "w" in grid
                                      or "宽" in grid or "列数" in grid):
        width = _first(grid, ("width", "cols", "columns", "w", "宽", "宽度", "列数"), width)
        height = _first(grid, ("height", "rows", "h", "高", "高度", "行数"), height)
    if isinstance(grid, (list, tuple)) and len(grid) == 2:
        width, height = int(grid[0]), int(grid[1])
    if isinstance(grid, Mapping) and ("min_x" in grid or "min" in grid):
        min_x = int(_first(grid, ("min_x", "min"), 0))
        min_y = int(_first(grid, ("min_y",), 0))
        max_x = int(_first(grid, ("max_x",), min_x + (int(width) - 1 if width else 0)))
        max_y = int(_first(grid, ("max_y",), min_y + (int(height) - 1 if height else 0)))
        width = max_x - min_x + 1
        height = max_y - min_y + 1
    if width is not None and height is not None:
        width, height = int(width), int(height)
        if width <= 0 or height <= 0:
            raise PuzzleError("BAD_GRID", f"grid dimensions must be positive: {width}x{height}")
        max_x = min_x + width - 1
        max_y = min_y + height - 1
    else:
        # Derive a finite bounding box from every coordinate mentioned.
        coords: List[Cell] = []
        for key in ("walls", "occupied", "blocked", "wall_cells", "obstacles"):
            coords.extend(parse_cell(v, what=key) for v in _as_list(raw.get(key)))
        for o in _as_list(raw.get("observers") or raw.get("observation_points")):
            if isinstance(o, Mapping):
                c = _first(o, ("cell", "position", "at", "coord", "location"))
                if c is not None:
                    coords.append(parse_cell(c, what="observer"))
        for s in _as_list(raw.get("mirror_slots") or raw.get("mirror_cells") or raw.get("slots")):
            coords.append(parse_cell(s, what="mirror_slot"))
        for lab in _as_list(raw.get("labels") or raw.get("signs") or raw.get("label_catalog")):
            if isinstance(lab, Mapping) and lab.get("cell") is not None:
                coords.append(parse_cell(lab["cell"], what="label"))
        if coords:
            min_x, max_x = min(c[0] for c in coords), max(c[0] for c in coords)
            min_y, max_y = min(c[1] for c in coords), max(c[1] for c in coords)
        else:
            raise PuzzleError("BAD_GRID", "no grid dimensions and no coordinates to derive bounds")
        warnings.append("grid bounds derived from referenced coordinates")

    def in_bounds(c: Cell) -> bool:
        return min_x <= c[0] <= max_x and min_y <= c[1] <= max_y

    # ---- impassable cells ------------------------------------------------
    walls: set[Cell] = set()
    for v in _as_list(_first(raw, ("walls", "wall_cells", "wall", "墙", "墙体", "墙格"), [])):
        c = parse_cell(v, what="wall")
        if not in_bounds(c):
            raise PuzzleError("OUT_OF_BOUNDS", f"wall {c} outside grid {min_x},{min_y}..{max_x},{max_y}")
        walls.add(c)
    blocked: set[Cell] = set()
    for key in ("occupied", "blocked", "obstacles", "occupied_cells",
                "被占格", "占用格", "障碍物", "被占用格"):
        for v in _as_list(raw.get(key)):
            c = parse_cell(v, what=key)
            if not in_bounds(c):
                raise PuzzleError("OUT_OF_BOUNDS", f"occupied cell {c} outside grid")
            blocked.add(c)
    walls = frozenset(walls)
    blocked = frozenset(blocked)

    # ---- reflection table ------------------------------------------------
    rt_raw = _first(raw, ("reflection_table", "reflect_table", "mirror_table", "reflections",
                          "table", "反射表", "反射表配置", "镜面反射表", "反射规则"), None)
    if not isinstance(rt_raw, Mapping) or not rt_raw:
        raise PuzzleError("NO_REFLECTION_TABLE", "reflection_table is required: {orientation: {N,E,S,W: out}}")
    table: Dict[str, Dict[str, str]] = {}
    for ori_key, row in rt_raw.items():
        ori = norm_orientation(ori_key)
        if isinstance(row, Mapping):
            norm_row: Dict[str, str] = {}
            for dk, dv in row.items():
                nd = norm_direction(dk)
                norm_row[nd] = norm_direction(dv)
            table[ori] = norm_row
        elif isinstance(row, (list, tuple)) and len(row) == 4:
            # ordered [N,E,S,W] outputs
            table[ori] = {DIR_ORDER[i]: norm_direction(row[i]) for i in range(4)}
        else:
            raise PuzzleError("BAD_REFLECTION_TABLE", f"row for orientation {ori!r} must be a map or 4-list")
    table_order: Tuple[str, ...] = tuple(table.keys())
    for ori, row in table.items():
        missing = [d for d in DIR_ORDER if d not in row]
        if missing:
            raise PuzzleError("INCOMPLETE_REFLECTION_TABLE",
                               f"orientation {ori!r} missing direction mappings {missing}")
        for d, out in row.items():
            if out not in DIR_VECTORS:
                raise PuzzleError("BAD_REFLECTION_TABLE", f"{ori}[{d}] -> {out!r} is not a direction")

    # ---- observers --------------------------------------------------------
    obs_raw = _first(raw, ("observers", "observation_points", "viewpoints", "points", "观察点",
                            "观测点", "视点", "观察点列表", "观测点列表"), [])
    observers: List[Observer] = []
    seen_obs: set[str] = set()
    for i, o in enumerate(_as_list(obs_raw)):
        if not isinstance(o, Mapping):
            raise PuzzleError("BAD_OBSERVER", f"observer #{i} must be an object")
        oid = str(_first(o, ("id", "name", "point_id", "key", "编号", "观察点id", "观测点id"), f"O{i+1}"))
        if oid in seen_obs:
            raise PuzzleError("DUPLICATE_ID", f"duplicate observer id {oid!r}")
        seen_obs.add(oid)
        c = parse_cell(_first(o, ("cell", "position", "at", "coord", "location",
                                   "位置", "坐标", "格位"), None), what=f"observer {oid}")
        if not in_bounds(c):
            raise PuzzleError("OUT_OF_BOUNDS", f"observer {oid} cell {c} outside grid")
        dval = _first(o, ("directions", "direction", "orientation", "facing", "朝向",
                           "观察方向", "方向", "指定方向"), None)
        dirs = [norm_direction(d) for d in _as_list(dval)]
        if not dirs:
            raise PuzzleError("BAD_OBSERVER", f"observer {oid} has no directions")
        # de-duplicate while preserving order
        dirs = tuple(dict.fromkeys(dirs))
        observers.append(Observer(id=oid, cell=c, directions=dirs))

    # ---- mirror slots -----------------------------------------------------
    slots_raw = _first(raw, ("mirror_slots", "mirror_cells", "slots", "mirror_positions",
                              "install_cells", "mirror_install_cells", "镜位",
                              "镜件能安装的格位", "可安装格位", "镜面格位", "镜件格位",
                              "镜子格位"), None)
    slots: set[Cell] = set()
    slots_implicit = slots_raw is None
    if slots_raw is not None:
        for v in _as_list(slots_raw):
            c = parse_cell(v, what="mirror_slot")
            if not in_bounds(c):
                raise PuzzleError("OUT_OF_BOUNDS", f"mirror slot {c} outside grid")
            slots.add(c)
    else:
        # Tolerant default: every free in-bounds cell may host a mirror.
        for x in range(min_x, max_x + 1):
            for y in range(min_y, max_y + 1):
                c = (x, y)
                if c not in walls and c not in blocked:
                    slots.add(c)
        warnings.append("mirror_slots omitted; assuming every non-blocked grid cell is installable")
    slots_t = tuple(sorted(slots))

    # ---- pieces (inventory) ----------------------------------------------
    pieces_raw = _first(raw, ("pieces", "mirror_pieces", "piece_catalog", "mirrors_catalog",
                               "摆件", "镜件", "镜件台账", "镜子", "镜件列表"), None)
    inventory_mode = pieces_raw is not None and len(_as_list(pieces_raw)) > 0
    pieces: List[Piece] = []
    seen_pid: set[str] = set()
    if inventory_mode:
        for i, p in enumerate(_as_list(pieces_raw)):
            if not isinstance(p, Mapping):
                raise PuzzleError("BAD_PIECE", f"piece #{i} must be an object")
            pid = str(_first(p, ("id", "piece_id", "name", "编号", "镜件编号"), f"M{i+1}"))
            if pid in seen_pid:
                raise PuzzleError("DUPLICATE_ID", f"duplicate piece id {pid!r}")
            seen_pid.add(pid)
            ors = _first(p, ("orientations", "directions", "allowed_orientations", "朝向",
                              "朝向列表", "可转朝向"), None)
            orient_tuple = tuple(norm_orientation(o) for o in _as_list(ors)) if ors is not None else table_order
            for o in orient_tuple:
                if o not in table:
                    raise PuzzleError("UNKNOWN_ORIENTATION",
                                      f"piece {pid} uses orientation {o!r} absent from reflection_table")
            pinned = bool(_first(p, ("pinned", "fixed", "nailed", "钉死", "已钉死", "固定", "不可移动"), False))
            temporary = bool(_first(p, ("temporary", "temp", "临时", "临时件"), False))
            pieces.append(Piece(id=pid, orientations=orient_tuple, pinned=pinned,
                                temporary=temporary, raw=dict(p)))

    # ---- labels (sign catalog) -------------------------------------------
    labels_raw = _first(raw, ("labels", "signs", "label_catalog", "sign_catalog", "展签", "签",
                               "标签", "展签列表", "签文本", "导向展签"), [])
    labels: List[Label] = []
    seen_lid: set[str] = set()
    label_active_default: Dict[str, bool] = {}
    for i, lab in enumerate(_as_list(labels_raw)):
        if not isinstance(lab, Mapping):
            if isinstance(lab, str):
                lab = {"id": f"L{i+1}", "text": lab}
            else:
                raise PuzzleError("BAD_LABEL", f"label #{i} must be an object")
        lid = str(_first(lab, ("id", "label_id", "sign_id", "编号", "签编号", "展签编号"), f"L{i+1}"))
        if lid in seen_lid:
            raise PuzzleError("DUPLICATE_ID", f"duplicate label id {lid!r}")
        seen_lid.add(lid)
        text = str(_first(lab, ("text", "content", "label_text", "文本", "签文", "展签文本"), lid))
        cval = _first(lab, ("cell", "position", "at", "coord", "location",
                             "位置", "坐标", "格位"), None)
        if cval is None:
            raise PuzzleError("BAD_LABEL", f"label {lid} ({text}) has no cell")
        c = parse_cell(cval, what=f"label {lid}")
        if not in_bounds(c):
            raise PuzzleError("OUT_OF_BOUNDS", f"label {lid} cell {c} outside grid")
        dval = _first(lab, ("direction", "orientation", "facing", "朝向", "dir", "方向"), None)
        direction = norm_direction(dval) if dval is not None else None
        substitute = bool(_first(lab, ("substitute", "replacement", "alternative", "替代签",
                                        "替代", "备用", "替换签"), False))
        role = str(_first(lab, ("role", "kind", "type", "类型"), "")).lower()
        if role in ("substitute", "replacement", "alternative", "替代", "替代签"):
            substitute = True
        fixed = bool(_first(lab, ("fixed", "pinned", "nailed", "钉死", "钉住", "immutable", "固定"), False))
        active = _first(lab, ("active", "installed", "current", "visible_now", "启用", "在场"), None)
        if active is not None:
            label_active_default[lid] = bool(active)
        labels.append(Label(id=lid, text=text, cell=c, direction=direction,
                            substitute=substitute, fixed=fixed, raw=dict(lab)))
    labels_t = tuple(labels)

    # ---- rules ------------------------------------------------------------
    groups = _norm_ruleset(_first(raw, ("groups", "audiences", "audience_groups", "rules",
                                        "requirements", "人群", "规则", "人群规则",
                                        "各人群规则", "观众组"), None), default_id="group")
    if not groups:
        # maybe top-level must_see / forbidden
        if "must_see" in raw or "forbidden" in raw:
            groups = _norm_ruleset(raw, default_id="group")
    during_raw = _first(raw, ("renovation_rules", "during_rules", "construction_rules",
                              "renovation", "during", "改造期规则", "施工期规则",
                              "改造规则", "施工规则", "改造期要求"), None)
    during_groups = _norm_ruleset(during_raw, default_id="during") if during_raw is not None else groups
    # validate group references
    obs_ids = {o.id for o in observers}
    for g in groups + during_groups:
        if g.observers is not None:
            for oid in g.observers:
                if oid not in obs_ids:
                    raise PuzzleError("UNKNOWN_OBSERVER", f"group {g.id} references unknown observer {oid!r}")
    listed_texts = {lab.text for lab in labels_t}
    for g in groups + during_groups:
        for t in g.must_see:
            if t not in listed_texts:
                warnings.append(f"group {g.id}: must_see text {t!r} is not in the explicit label catalog; "
                                "it can never be read")

    # ---- current layout ---------------------------------------------------
    current: Dict[Cell, Occ] = {}
    pinned_cells: set[Cell] = set(pinned_extra)

    if baseline_state is not None:
        for c, occ in baseline_state:
            current[c] = occ
            if occ is not None:
                if occ[0] == "M":
                    pid = occ[1]
                    p = next((p for p in pieces if p.id == pid), None)
                    if p is not None and p.pinned:
                        pinned_cells.add(c)
                elif occ[0] == "L":
                    lab = next((l for l in labels_t if l.id == occ[1]), None)
                    if lab is not None and lab.fixed:
                        pinned_cells.add(c)
    else:
        cur_raw = _first(raw, ("current", "initial", "initial_layout", "current_layout", "present",
                                "现状", "当前布局", "当前占用", "初始布局", "现状布局"), None)
        cur_map: Mapping[str, Any] = cur_raw if isinstance(cur_raw, Mapping) else {}
        cur_mirrors = _as_list(cur_map.get("mirrors") or cur_map.get("pieces")
                                or cur_map.get("mirror_pieces") or cur_map.get("镜件")
                                or cur_map.get("镜子") or cur_map.get("摆件"))
        for i, m in enumerate(cur_mirrors):
            if isinstance(m, str):
                m = {"piece_id": m}
            if not isinstance(m, Mapping):
                raise PuzzleError("BAD_CURRENT", f"current mirror #{i} must be an object")
            c = parse_cell(_first(m, ("cell", "position", "at", "coord", "位置", "坐标", "格位"), None),
                            what="current mirror")
            pid = _first(m, ("piece_id", "id", "piece", "编号", "镜件编号"), None)
            pid = str(pid) if pid is not None else None
            if not inventory_mode:
                # Orientation-slot mode: mirrors are interchangeable orientation
                # choices; piece identity is not part of the state.
                pid = None
            ori = norm_orientation(_first(m, ("orientation", "direction", "orient", "朝向", "方向"),
                                          table_order[0]))
            if ori not in table:
                raise PuzzleError("UNKNOWN_ORIENTATION", f"current mirror at {c} orientation {ori!r} not in table")
            if c in current:
                raise PuzzleError("CONFLICTING_CURRENT", f"cell {c} has two current occupants")
            current[c] = m_occ(pid, ori)
            is_pinned = bool(_first(m, ("pinned", "fixed", "nailed", "钉死", "已钉死", "固定"), False))
            if inventory_mode and pid is not None:
                p = next((p for p in pieces if p.id == pid), None)
                if p is None:
                    # auto-register a referenced physical piece
                    pieces.append(Piece(id=pid, orientations=tuple(table_order),
                                        pinned=is_pinned))
                    seen_pid.add(pid)
                elif p.pinned or is_pinned:
                    pinned_cells.add(c)
            elif is_pinned:
                pinned_cells.add(c)
            if c not in slots:
                warnings.append(f"current mirror at {c} is outside mirror_slots; kept as legacy cell")
                slots.add(c)
                slots_t = tuple(sorted(slots))
        # current labels: explicit list of ids / objects / map
        cur_labels_raw = (cur_map.get("labels") or cur_map.get("signs")
                          or cur_map.get("展签") or cur_map.get("签")
                          or cur_map.get("标签"))
        active_ids: set[str] = set()
        if cur_labels_raw is not None:
            for item in _as_list(cur_labels_raw):
                if isinstance(item, str):
                    active_ids.add(item)
                elif isinstance(item, Mapping):
                    lid = str(_first(item, ("id", "label_id", "sign_id", "编号", "签编号"), ""))
                    if lid:
                        on = _first(item, ("active", "installed", "present", "启用", "在场"), True)
                        if bool(on):
                            active_ids.add(lid)
        for lab in labels_t:
            active = label_active_default.get(lab.id, lab.substitute is False and (cur_labels_raw is None))
            if lab.id in active_ids:
                active = True
            if cur_labels_raw is not None and lab.id not in active_ids and lab.id not in label_active_default:
                # explicit current.labels list governs membership
                if isinstance(cur_labels_raw, list):
                    active = False
            if active:
                if lab.cell in current and current[lab.cell] is not None and current[lab.cell][0] == "M":
                    raise PuzzleError("CONFLICTING_CURRENT",
                                      f"label {lab.id} and mirror share cell {lab.cell} in current layout")
                if lab.cell in current and current[lab.cell] is not None and current[lab.cell][0] == "L":
                    continue
                current[lab.cell] = l_occ(lab.id)
                if lab.fixed:
                    pinned_cells.add(lab.cell)
        # fixed labels are always active even if omitted
        for lab in labels_t:
            if lab.fixed and lab.cell not in current:
                current[lab.cell] = l_occ(lab.id)
                pinned_cells.add(lab.cell)

    # ---- decision / planning cells --------------------------------------
    cell_set: set[Cell] = set(slots)
    cell_set.update(lab.cell for lab in labels_t)
    cell_set.update(current.keys())
    decision_cells = tuple(sorted(cell_set, key=cell_code_tuple))

    options = {
        "label_direction_mode": str(_first(raw.get("options") if isinstance(raw.get("options"), Mapping) else {},
                                           ("label_direction_mode", "direction_mode"), "arrival")),
        "max_layout_solutions": int(_first(raw.get("options") if isinstance(raw.get("options"), Mapping) else {},
                                           ("max_layout_solutions",), 2000)),
        "max_nodes": int(_first(raw.get("options") if isinstance(raw.get("options"), Mapping) else {},
                                ("max_nodes",), 2_000_000)),
        "max_sequence_states": int(_first(raw.get("options") if isinstance(raw.get("options"), Mapping) else {},
                                          ("max_sequence_states",), 300_000)),
        "max_sequence_candidates": int(_first(raw.get("options") if isinstance(raw.get("options"), Mapping) else {},
                                               ("max_sequence_candidates",), 80)),
        "time_budget_sec": float(_first(raw.get("options") if isinstance(raw.get("options"), Mapping) else {},
                                        ("time_budget_sec",), 30.0)),
    }
    mode = options["label_direction_mode"].lower()
    if mode not in ("arrival", "facing"):
        raise PuzzleError("BAD_OPTION", f"label_direction_mode must be arrival|facing, got {mode!r}")

    puzzle = Puzzle(
        name=name,
        min_x=min_x, min_y=min_y, max_x=max_x, max_y=max_y,
        walls=walls, blocked=blocked,
        table=table, table_order=table_order,
        observers=observers, slots=slots_t, pieces=tuple(pieces),
        inventory_mode=inventory_mode,
        labels=labels_t, groups=groups, during_groups=during_groups,
        current=dict(current), pinned_cells=frozenset(pinned_cells),
        decision_cells=decision_cells, options=options,
        warnings=tuple(warnings), raw=dict(raw),
    )
    validate_finite_grid(puzzle)
    return puzzle


def validate_finite_grid(puzzle: Puzzle) -> List[Dict[str, Any]]:
    """Run structural finite-grid checks; return a list of check reports."""
    checks: List[Dict[str, Any]] = []

    def add(name: str, ok: bool, detail: str = "") -> None:
        checks.append({"check": name, "ok": bool(ok), "detail": detail})

    add("bounds_finite",
        all(isinstance(v, int) for v in (puzzle.min_x, puzzle.min_y, puzzle.max_x, puzzle.max_y))
        and puzzle.max_x >= puzzle.min_x and puzzle.max_y >= puzzle.min_y,
        f"x[{puzzle.min_x},{puzzle.max_x}] y[{puzzle.min_y},{puzzle.max_y}] cells={puzzle.cell_count()}")
    add("reflection_table_complete",
        all(all(d in row for d in DIR_ORDER) for row in puzzle.table.values()),
        f"orientations={list(puzzle.table_order)}")
    add("observers_present", len(puzzle.observers) > 0, f"{len(puzzle.observers)} observer points")
    add("groups_present", len(puzzle.groups) > 0, f"{len(puzzle.groups)} audience rule sets")
    bad = [c for c in puzzle.walls | puzzle.blocked if not puzzle.in_bounds(c)]
    add("impassable_in_bounds", not bad, f"out-of-bounds={bad}")
    bad_obs = [o.id for o in puzzle.observers if not puzzle.in_bounds(o.cell)]
    add("observers_in_bounds", not bad_obs, f"bad={bad_obs}")
    bad_slot = [c for c in puzzle.slots if not puzzle.in_bounds(c)]
    add("slots_in_bounds", not bad_slot, f"bad={bad_slot}")
    overlap_wall = sorted(c for c in puzzle.decision_cells if c in puzzle.walls or c in puzzle.blocked)
    add("decision_cells_note", True, f"decision cells on impassable set (forced empty target): {overlap_wall}")
    # every ray must be terminable by the loop guard / boundary
    add("finite_state_space", puzzle.cell_count() <= 100000,
        f"grid has {puzzle.cell_count()} cells (bounded search)")
    return checks


def puzzle_to_public_dict(puzzle: Puzzle) -> Dict[str, Any]:
    """Serialize the normalized puzzle (used in API responses / debugging)."""
    return {
        "name": puzzle.name,
        "grid": {"min_x": puzzle.min_x, "min_y": puzzle.min_y,
                 "max_x": puzzle.max_x, "max_y": puzzle.max_y,
                 "width": puzzle.max_x - puzzle.min_x + 1,
                 "height": puzzle.max_y - puzzle.min_y + 1},
        "walls": [list(c) for c in sorted(puzzle.walls)],
        "occupied": [list(c) for c in sorted(puzzle.blocked)],
        "reflection_table": puzzle.table,
        "observers": [{"id": o.id, "cell": list(o.cell), "directions": list(o.directions)}
                      for o in puzzle.observers],
        "mirror_slots": [list(c) for c in puzzle.slots],
        "inventory_mode": puzzle.inventory_mode,
        "pieces": [{"id": p.id, "orientations": list(p.orientations), "pinned": p.pinned,
                    "temporary": p.temporary} for p in puzzle.pieces],
        "labels": [{"id": l.id, "text": l.text, "cell": list(l.cell),
                    "direction": l.direction, "substitute": l.substitute, "fixed": l.fixed}
                   for l in puzzle.labels],
        "groups": [{"id": g.id, "name": g.name, "must_see": list(g.must_see),
                    "forbidden": list(g.forbidden),
                    "observers": list(g.observers) if g.observers else None,
                    "directions": list(g.directions) if g.directions else None}
                   for g in puzzle.groups],
        "renovation_groups": [{"id": g.id, "must_see": list(g.must_see),
                               "forbidden": list(g.forbidden)} for g in puzzle.during_groups],
        "current": state_to_json(tuple(sorted(puzzle.current.items()))),
        "pinned_cells": [list(c) for c in sorted(puzzle.pinned_cells)],
        "warnings": list(puzzle.warnings),
    }


def deep_merge_patch(raw: Mapping[str, Any], patch: Mapping[str, Any]) -> Dict[str, Any]:
    """Apply a seal/fact patch to a raw input dict (lists are replaced per key)."""
    base = copy.deepcopy(dict(raw))
    for k, v in patch.items():
        if isinstance(v, Mapping) and isinstance(base.get(k), Mapping):
            base[k] = deep_merge_patch(base[k], v)
        else:
            base[k] = copy.deepcopy(v)
    return base
