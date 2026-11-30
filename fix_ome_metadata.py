"""Fix the OME-XML header of Leica SCAPE OME-TIFF exports so Imaris reads them correctly.

Only the header is changed, never the image data:
- voxel sizes and stage positions from metres to µm (Imaris ignores the unit)
- unique Pixels/Channel IDs per tile (Imaris merges duplicate IDs)
- optional: the real tile positions from the LAS X .xlif (--positions)

The original header is saved as <file>.ome-backup.xml before anything is written.

Usage:
    pixi run fix-metadata path/to/project            # report only, changes nothing
    pixi run fix-metadata path/to/project --apply
    pixi run fix-metadata path/to/project --apply --positions
    pixi run fix-metadata path/to/file.ome.tif --restore
"""

import argparse
import collections
import xml.etree.ElementTree as ET
from pathlib import Path

import tifffile

NS = "http://www.openmicroscopy.org/Schemas/OME/2016-06"
TO_UM = {"m": 1e6, "mm": 1e3, "nm": 1e-3}
ET.register_namespace("", NS)


def ome(tag):
    return f"{{{NS}}}{tag}"


def backup_path(path):
    return path.with_name(path.name + ".ome-backup.xml")


def find_files(path):
    if path.is_dir():
        return sorted(path.glob("*.ome.tif"))
    return [path]


def read_header(path):
    with tifffile.TiffFile(path) as tif:
        return tif.ome_metadata


def data_layout(path):
    """Where every image plane sits in the file; must be identical before and after a header write."""
    with tifffile.TiffFile(path) as tif:
        return [(page.dataoffsets, page.databytecounts) for page in tif.pages]


def problems(root):
    """Human-readable list of what is wrong in the header."""
    found = []
    units = {
        elem.get(attr)
        for elem in root.iter()
        for attr in elem.attrib
        if attr.endswith("Unit") and elem.get(attr) in TO_UM
    }
    if units:
        found.append(f"sizes/positions in {', '.join(sorted(units))} (Imaris reads 1 x 1 x 1 µm)")

    dupes = duplicate_ids(root)
    if dupes:
        found.append(f"IDs used more than once: {', '.join(dupes)}")

    images = root.findall(ome("Image"))
    first_planes = [image.find(f"{ome('Pixels')}/{ome('Plane')}") for image in images]
    positions = {
        (plane.get("PositionX"), plane.get("PositionY"))
        for plane in first_planes
        if plane is not None
    }
    if len(images) > 1 and len(positions) == 1:
        found.append(f"all {len(images)} tiles have the same stage position (fix with --positions)")
    return found


def duplicate_ids(root):
    counts = collections.Counter(elem.get("ID") for elem in root.iter() if elem.get("ID"))
    return [id_ for id_, n in counts.items() if n > 1]


def tile_positions(tif_path):
    """Stage position (metres) of each tile from the LAS X .xlif with the same name as the OME-TIFF."""
    name = tif_path.name.removesuffix(".ome.tif") + ".xlif"
    xlifs = [f for f in tif_path.parent.rglob("*.xlif") if f.name.lower() == name.lower()]
    if not xlifs:
        raise FileNotFoundError(f"no {name} found in {tif_path.parent}")
    info = next(
        (a for a in ET.parse(xlifs[0]).iter("Attachment") if a.get("Name") == "TileScanInfo"),
        None,
    )
    if info is None:
        raise ValueError(f"no TileScanInfo in {xlifs[0]}")
    return xlifs[0], [tile.attrib for tile in info.iter("Tile")]


def to_um(elem, value_attr, unit_attr):
    """Convert one value/unit attribute pair to µm, if it is in another length unit."""
    value, unit = elem.get(value_attr), elem.get(unit_attr)
    if value is None or unit not in TO_UM:
        return
    elem.set(value_attr, f"{float(value) * TO_UM[unit]:.10g}")
    elem.set(unit_attr, "µm")


def fix(root, tiles=None):
    """Fix units and duplicate IDs in place; tiles = .xlif positions per image, or None to keep them."""
    renumber = bool(duplicate_ids(root))
    for i, image in enumerate(root.findall(ome("Image"))):
        pixels = image.find(ome("Pixels"))
        if renumber:
            pixels.set("ID", f"Pixels:{i}")
            for c, channel in enumerate(pixels.findall(ome("Channel"))):
                channel.set("ID", f"Channel:{i}:{c}")
        for axis in "XYZ":
            to_um(pixels, f"PhysicalSize{axis}", f"PhysicalSize{axis}Unit")
        for plane in pixels.findall(ome("Plane")):
            if tiles:
                for axis in "XYZ":
                    if f"Pos{axis}" in tiles[i]:
                        plane.set(f"Position{axis}", tiles[i][f"Pos{axis}"])
                        plane.set(f"Position{axis}Unit", "m")
            for axis in "XYZ":
                to_um(plane, f"Position{axis}", f"Position{axis}Unit")


def write_header(path, xml):
    """Replace the header and check that no image data moved."""
    before = data_layout(path)
    tifffile.tiffcomment(path, comment=xml.encode("utf-8"), pageindex=0)
    if data_layout(path) != before:
        raise RuntimeError(f"image data layout changed in {path}, restore with --restore")
    if read_header(path) != xml:
        raise RuntimeError(f"header did not read back correctly in {path}, restore with --restore")


def process(path, apply, positions):
    print(f"\n{path.name}")
    xml = read_header(path)
    if xml is None:
        print("  not an OME-TIFF, skipped")
        return
    root = ET.fromstring(xml)
    found = problems(root)
    if positions:
        found = [p for p in found if "stage position" not in p]
    for p in found:
        print(f"  - {p}")

    tiles = None
    if positions:
        try:
            xlif, tiles = tile_positions(path)
        except (FileNotFoundError, ValueError) as err:
            print(f"  ! {err}, skipped")
            return
        n_images = len(root.findall(ome("Image")))
        if len(tiles) != n_images:
            print(f"  ! {xlif.name} has {len(tiles)} tiles but the file has {n_images} images, skipped")
            return
        print(f"  - tile positions will be taken from {xlif.relative_to(path.parent)}")

    if not positions and all("stage position" in p for p in found):
        print("  OK for Imaris" if found else "  OK, nothing to fix")
        return
    if not apply:
        print("  -> run again with --apply to fix")
        return
    if backup_path(path).exists():
        print(f"  ! {backup_path(path).name} already exists: run --restore first, then fix again")
        return

    backup_path(path).write_text(xml, encoding="utf-8")
    fix(root, tiles)
    write_header(path, '<?xml version="1.0" encoding="UTF-8"?>' + ET.tostring(root, encoding="unicode"))
    print(f"  fixed, original header saved as {backup_path(path).name}")


def restore(path):
    print(f"\n{path.name}")
    if not backup_path(path).exists():
        print(f"  ! no {backup_path(path).name}, nothing to restore")
        return
    write_header(path, backup_path(path).read_text(encoding="utf-8"))
    backup_path(path).unlink()
    print("  original header restored")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("path", type=Path, help="project folder or single .ome.tif")
    parser.add_argument("--apply", action="store_true", help="write the fix (default: report only)")
    parser.add_argument("--positions", action="store_true", help="also write tile positions from the .xlif")
    parser.add_argument("--restore", action="store_true", help="put the original header back from the backup")
    args = parser.parse_args()

    if not args.path.exists():
        parser.error(f"{args.path} does not exist")
    files = find_files(args.path)
    if not files:
        print(f"no .ome.tif files in {args.path}")
    for path in files:
        if args.restore:
            restore(path)
        else:
            process(path, args.apply, args.positions)


if __name__ == "__main__":
    main()
