#!/usr/bin/env python3
"""Create an Airfrog panel for JLCPCB.

Boards are joined by V-cuts, with rails on the left and right. The antennas
overhang a blank strip below each row.

The output folder contains:

- airfrog-<board>-panel.kicad_pcb and .kicad_pro
- airfrog-<board>-panel-gerbers.zip
- the BOM and CPL files, named as in a release with -panel after the board

Designators have the board number added, for example R1_3 for R1 on board 3.
Boards are numbered left to right and top to bottom from 1.

    python3 scripts/panelise.py --board mini --rows 5 --cols 6 --out <dir>
"""

import argparse
import csv
import json
import pathlib
import re
import sys
import tempfile
import urllib.request
import uuid
import zipfile

from gerbers import gerbers

ROOT = pathlib.Path(__file__).resolve().parent.parent
RELEASES = "https://github.com/piersfinlayson/airfrog-pcb/releases"

# Width of the blank strip below each row, in mm.
STRIP = 10.0

# JLCPCB's smallest V-cut panel, in mm.
MIN_PANEL = 70.0

# JLCPCB's SMT assembly figures, in mm.
RAIL = 5.0
TOOLING_HOLE = 2.0
FIDUCIAL_COPPER = 1.0
FIDUCIAL_MASK = 2.0
FIDUCIAL_INSET = 3.85

# Top left corner of the panel on the KiCad page, in mm.
ORIGIN = (50.0, 50.0)

# JLCPCB's layout of tooling holes and fiducials. Holes are centred in each
# rail, HOLE_FROM_END from the top and bottom of the panel. Fiducials are
# FIDUCIAL_FROM_END from the top and bottom, on the front and back of the
# board. The top left hole and fiducials are CORNER_OFFSET further in so the
# panel can't be loaded rotated.
HOLE_FROM_END = 7.0
FIDUCIAL_FROM_END = 12.0
CORNER_OFFSET = 5.0

# Height of each "V-CUT" label, in mm. Each horizontal V-cut is labelled on
# the left and right rails, above the line. Each vertical V-cut is labelled
# above the panel's top edge.
LABEL = 0.8

# JLCPCB accepts at most 200 designators on a BOM line.
BOM_LINE_MAX = 200

# JLCPCB charges more for a board with this many pads or more.
PAD_PRICE_STEP = 8000

HEADER_BLOCKS = {
    "version", "generator", "generator_version", "general", "paper",
    "title_block", "layers", "setup", "property", "net",
}

COORD = re.compile(r"\((xy|start|end|mid|center|at) (-?[\d.]+) (-?[\d.]+)")
UUID = re.compile(r'\(uuid "([0-9a-fA-F-]+)"\)')
PAD = re.compile(r'^\t\t\(pad "[^"]*" (?!np_thru_hole)', re.M)


def fmt(v):
    s = f"{v:.6f}".rstrip("0").rstrip(".")
    return "0" if s == "-0" else s


class Board:
    def __init__(self, pcb):
        self.pcb = pcb
        self.head, self.blocks, self.tail = split(pcb.read_text())
        xs, ys = [], []
        for b in self.blocks:
            if b.startswith("\t(gr_") and '(layer "Edge.Cuts")' in b:
                for _, x, y in COORD.findall(b):
                    xs.append(float(x))
                    ys.append(float(y))
        if not xs:
            sys.exit(f"{pcb} has no board outline")
        self.left, self.top = min(xs), min(ys)
        self.width, self.height = max(xs) - self.left, max(ys) - self.top


def split(text):
    """Split a KiCad board file into its header lines, top-level blocks and
    trailing lines."""
    lines = text.split("\n")
    head, blocks, cur, i = [], [], None, 0
    while i < len(lines) and not lines[i].startswith("\t("):
        head.append(lines[i])
        i += 1
    while i < len(lines):
        line = lines[i]
        if cur is None:
            if not line.startswith("\t("):
                break
            cur = [line]
            if line.count("(") == line.count(")"):
                blocks.append(line)
                cur = None
        else:
            cur.append(line)
            if line == "\t)":
                blocks.append("\n".join(cur))
                cur = None
        i += 1
    return head, blocks, lines[i:]


def kind(block):
    return re.match(r"\t\((\w+)", block).group(1)


def shift(text, dx, dy):
    return COORD.sub(
        lambda m: f"({m.group(1)} {fmt(float(m.group(2)) + dx)} "
        f"{fmt(float(m.group(3)) + dy)}",
        text,
    )


def place(block, dx, dy, n):
    """Return a copy of a board item moved by dx, dy for board n."""
    if kind(block) == "footprint":
        # A footprint's zones are in board coordinates. Everything else in it
        # is relative to its position.
        lines = block.split("\n")
        zone = False
        for i, s in enumerate(lines):
            zone = zone or s == "\t\t(zone"
            if zone or s.startswith("\t\t(at "):
                lines[i] = shift(s, dx, dy)
            zone = zone and s != "\t\t)"
        block = "\n".join(lines)
    else:
        block = shift(block, dx, dy)
    return UUID.sub(
        lambda m: f'(uuid "{uuid.uuid5(uuid.NAMESPACE_OID, f"{n}:{m.group(1)}")}")',
        block,
    )


def new_uuid(tag):
    return str(uuid.uuid5(uuid.NAMESPACE_OID, f"panel:{tag}"))


def line(x1, y1, x2, y2, tag):
    return (
        f"\t(gr_line\n\t\t(start {fmt(x1)} {fmt(y1)})\n\t\t(end {fmt(x2)} {fmt(y2)})\n"
        f"\t\t(stroke\n\t\t\t(width 0.05)\n\t\t\t(type default)\n\t\t)\n"
        f'\t\t(layer "Edge.Cuts")\n\t\t(uuid "{new_uuid(tag)}")\n\t)'
    )


def text(s, x, y, tag):
    return (
        f'\t(gr_text "{s}"\n\t\t(at {fmt(x)} {fmt(y)} 0)\n'
        f'\t\t(layer "Edge.Cuts")\n\t\t(uuid "{new_uuid(tag)}")\n'
        f"\t\t(effects\n\t\t\t(font\n\t\t\t\t(size {fmt(LABEL)} {fmt(LABEL)})\n"
        f"\t\t\t\t(thickness {fmt(LABEL * 0.15)})\n\t\t\t)\n\t\t)\n\t)"
    )


def footprint(ref, x, y, layer, attr, pad, tag):
    side = "F" if layer == "F.Cu" else "B"
    mirror = "" if side == "F" else "\n\t\t\t\t(justify mirror)"
    props = ""
    for name, value in (("Reference", ref), ("Value", ref)):
        props += (
            f'\t\t(property "{name}" "{value}"\n\t\t\t(at 0 0 0)\n'
            f'\t\t\t(layer "{side}.Fab")\n\t\t\t(hide yes)\n'
            f'\t\t\t(uuid "{new_uuid(tag + name)}")\n'
            f"\t\t\t(effects\n\t\t\t\t(font\n\t\t\t\t\t(size 1 1)\n"
            f"\t\t\t\t\t(thickness 0.15)\n\t\t\t\t){mirror}\n\t\t\t)\n\t\t)\n"
        )
    return (
        f'\t(footprint "panel:{ref}"\n\t\t(layer "{layer}")\n'
        f'\t\t(uuid "{new_uuid(tag)}")\n\t\t(at {fmt(x)} {fmt(y)})\n{props}'
        f"\t\t(attr {attr} exclude_from_pos_files exclude_from_bom)\n{pad}\t)"
    )


def tooling_hole(x, y, n):
    pad = (
        f'\t\t(pad "" np_thru_hole circle\n\t\t\t(at 0 0)\n'
        f"\t\t\t(size {fmt(TOOLING_HOLE)} {fmt(TOOLING_HOLE)})\n"
        f"\t\t\t(drill {fmt(TOOLING_HOLE)})\n"
        f'\t\t\t(layers "*.Cu" "*.Mask")\n'
        f'\t\t\t(uuid "{new_uuid(f"hole{n}pad")}")\n\t\t)\n'
    )
    return footprint(f"H{n}", x, y, "F.Cu", "through_hole", pad, f"hole{n}")


def fiducial(x, y, side, n):
    margin = (FIDUCIAL_MASK - FIDUCIAL_COPPER) / 2
    pad = (
        f'\t\t(pad "" smd circle\n\t\t\t(at 0 0)\n'
        f"\t\t\t(size {fmt(FIDUCIAL_COPPER)} {fmt(FIDUCIAL_COPPER)})\n"
        f'\t\t\t(layers "{side}.Cu" "{side}.Mask")\n'
        f"\t\t\t(solder_mask_margin {fmt(margin)})\n"
        f'\t\t\t(uuid "{new_uuid(f"fid{side}{n}pad")}")\n\t\t)\n'
    )
    return footprint(f"FID{side}{n}", x, y, f"{side}.Cu", "smd", pad,
                     f"fid{side}{n}")


def panel_size(board, rows, cols):
    return 2 * RAIL + cols * board.width, rows * (board.height + STRIP)


def build_pcb(board, rows, cols, out_pcb):
    """Write the panel and return each board's number and offset."""
    w, h = board.width, board.height
    ox, oy = ORIGIN
    panel_w, panel_h = panel_size(board, rows, cols)

    items, offsets = [], []
    copied = [b for b in board.blocks
              if kind(b) not in HEADER_BLOCKS | {"group", "embedded_fonts"}
              and not (kind(b).startswith("gr_") and '(layer "Edge.Cuts")' in b)]
    for r in range(rows):
        for c in range(cols):
            n = len(offsets) + 1
            dx = ox + RAIL + c * w - board.left
            dy = oy + r * (h + STRIP) - board.top
            offsets.append((n, dx, dy))
            items += [place(b, dx, dy, n) for b in copied]

    x0, y0, x1, y1 = ox, oy, ox + panel_w, oy + panel_h
    frame = [
        line(x0, y0, x1, y0, "top"),
        line(x1, y0, x1, y1, "right"),
        line(x1, y1, x0, y1, "bottom"),
        line(x0, y1, x0, y0, "left"),
    ]
    for c in range(cols + 1):
        x = ox + RAIL + c * w
        frame.append(line(x, y0, x, y1, f"vcut-col{c}"))
        frame.append(text("V-CUT", x, y0 - LABEL, f"label-col{c}"))
    cuts = [oy + r * (h + STRIP) + d for r in range(rows) for d in (h, h + STRIP)]
    for i, y in enumerate(cuts[:-1]):
        frame.append(line(x0, y, x1, y, f"vcut-row{i}"))
        for side, x in (("left", x0 + RAIL / 2), ("right", x1 - RAIL / 2)):
            frame.append(text("V-CUT", x, y - LABEL, f"label-row{i}{side}"))

    left, right = ox + RAIL / 2, x1 - RAIL / 2
    fl, fr = ox + FIDUCIAL_INSET, x1 - FIDUCIAL_INSET
    holes = [(left, y0 + HOLE_FROM_END + CORNER_OFFSET),
             (left, y1 - HOLE_FROM_END),
             (right, y0 + HOLE_FROM_END), (right, y1 - HOLE_FROM_END)]
    fids = [(fl, y0 + FIDUCIAL_FROM_END + CORNER_OFFSET),
            (fl, y1 - FIDUCIAL_FROM_END),
            (fr, y0 + FIDUCIAL_FROM_END), (fr, y1 - FIDUCIAL_FROM_END)]
    frame += [tooling_hole(x, y, i) for i, (x, y) in enumerate(holes, 1)]
    for side in ("F", "B"):
        frame += [fiducial(x, y, side, i) for i, (x, y) in enumerate(fids, 1)]

    header = [b for b in board.blocks if kind(b) in HEADER_BLOCKS]
    fonts = [b for b in board.blocks if kind(b) == "embedded_fonts"]
    out_pcb.write_text("\n".join(
        board.head + header + frame + items + fonts + board.tail))
    return offsets


def build_bom(src, boards, out):
    with open(src, newline="") as f:
        rows = list(csv.reader(f))
    header = rows[0]
    d = header.index("Designator")
    with open(out, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(header)
        for row in rows[1:]:
            refs = [f"{ref}_{n}" for n in range(1, boards + 1)
                    for ref in row[d].split(",")]
            for i in range(0, len(refs), BOM_LINE_MAX):
                row[d] = ",".join(refs[i:i + BOM_LINE_MAX])
                w.writerow(row)


def build_cpl(src, offsets, out):
    with open(src, newline="") as f:
        r = csv.DictReader(f)
        rows = list(r)
    with open(out, "w", newline="") as f:
        w = csv.DictWriter(f, r.fieldnames)
        w.writeheader()
        for n, dx, dy in offsets:
            for row in rows:
                # The CPL's Y axis points up and the board file's points down.
                w.writerow({
                    **row,
                    "Designator": f"{row['Designator']}_{n}",
                    "Mid X": "%.4fmm" % (float(row["Mid X"].removesuffix("mm")) + dx),
                    "Mid Y": "%.4fmm" % (float(row["Mid Y"].removesuffix("mm")) - dy),
                })


def fetch(tag, name, out):
    url = (f"{RELEASES}/download/{tag}/{name}" if tag
           else f"{RELEASES}/latest/download/{name}")
    try:
        with urllib.request.urlopen(url) as r:
            out.write_bytes(r.read())
    except OSError as e:
        sys.exit(f"{url}: {e}")
    return out


def sources(board, tag, local, tmp):
    """Return the folders containing the board's KiCad project and its BOM
    and CPL files."""
    p = f"airfrog-{board}"
    if local:
        return ROOT / "kicad" / board, ROOT / "jlc" / board
    with zipfile.ZipFile(fetch(tag, f"{p}-kicad.zip", tmp / f"{p}-kicad.zip")) as z:
        z.extractall(tmp)
    for s in ("", "-socket"):
        for f in ("bom", "cpl"):
            fetch(tag, f"{p}{s}-{f}.csv", tmp / f"{p}{s}-{f}.csv")
    return tmp / p, tmp


def gerber_extent(path):
    """Return the width and height covered by a gerber's draws and flashes,
    which use round apertures."""
    text = path.read_text()
    m = re.search(r"%FSLAX(\d)(\d)Y\d\d\*%", text)
    scale = 10 ** int(m.group(2))
    sizes = {d: float(s) for d, s in re.findall(r"%ADD(\d+)C,([\d.]+)", text)}
    lo, hi = [float("inf")] * 2, [float("-inf")] * 2
    x = y = r = 0.0
    for d, mx, my in re.findall(
            r"^(?:D(\d{2,})\*|(?:X(-?\d+))?(?:Y(-?\d+))?D0[123]\*)$",
            text, re.M):
        if d:
            r = sizes.get(d, 0.0) / 2
            continue
        x = int(mx) / scale if mx else x
        y = int(my) / scale if my else y
        lo = [min(lo[0], x - r), min(lo[1], y - r)]
        hi = [max(hi[0], x + r), max(hi[1], y + r)]
    return hi[0] - lo[0], hi[1] - lo[1]


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--board", required=True, choices=("mini", "pro"))
    p.add_argument("--rows", type=int, required=True, help="rows of boards")
    p.add_argument("--cols", type=int, required=True, help="boards in each row")
    p.add_argument("--out", required=True, help="output folder, which must not exist")
    src = p.add_mutually_exclusive_group()
    src.add_argument("--tag", help="release to use (default: the latest)")
    src.add_argument("--local", action="store_true",
                     help="use kicad/<board>/ and jlc/<board>/ from scripts/generate.sh")
    a = p.parse_args()

    out = pathlib.Path(a.out)
    if out.exists():
        sys.exit(f"{out} already exists")
    name = f"airfrog-{a.board}-panel"
    project = f"airfrog-{a.board}"
    with tempfile.TemporaryDirectory() as t:
        tmp = pathlib.Path(t)
        kicad, jlc = sources(a.board, a.tag, a.local, tmp)
        board = Board(kicad / f"{project}.kicad_pcb")
        w, h = panel_size(board, a.rows, a.cols)
        if w < MIN_PANEL or h < MIN_PANEL:
            sys.exit(f"panel is {w:.2f} x {h:.2f} mm, under JLCPCB's "
                     f"{MIN_PANEL:g} x {MIN_PANEL:g} mm V-cut minimum")

        out.mkdir(parents=True)
        pcb = out / f"{name}.kicad_pcb"
        offsets = build_pcb(board, a.rows, a.cols, pcb)
        pro = json.loads((kicad / f"{project}.kicad_pro").read_text())
        pro["meta"]["filename"] = f"{name}.kicad_pro"
        (out / f"{name}.kicad_pro").write_text(json.dumps(pro, indent=2) + "\n")
        for s in ("", "-socket"):
            build_bom(jlc / f"{project}{s}-bom.csv", len(offsets),
                      out / f"{name}{s}-bom.csv")
            build_cpl(jlc / f"{project}{s}-cpl.csv", offsets,
                      out / f"{name}{s}-cpl.csv")
        names = gerbers(pcb, out / f"{name}-gerbers.zip", tmp,
                        pro["text_variables"]["COMMIT"])
        edge = next(n for n in names if "Edge_Cuts" in n)
        ew, eh = gerber_extent(tmp / "gerbers" / edge)

    print(f"{name}: {len(offsets)} boards")
    print(f"panel: {w:.2f} x {h:.2f} mm")
    print(f"Edge.Cuts gerber, with V-CUT labels: {ew:.2f} x {eh:.2f} mm")
    pads = len(PAD.findall(pcb.read_text()))
    print(f"pads: {pads}")
    if pads >= PAD_PRICE_STEP:
        print(f"warning: JLCPCB charges more from {PAD_PRICE_STEP} pads",
              file=sys.stderr)


if __name__ == "__main__":
    main()
