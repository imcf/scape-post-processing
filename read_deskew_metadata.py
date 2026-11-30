"""Write the SCAPE deskew metadata of every image in a LAS X project (.xlef) to a text file.

Usage: pixi run python read_deskew_metadata.py path/to/Project.xlef [out.txt]
"""

import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.parse import unquote

xlef = Path(sys.argv[1])
out = Path(sys.argv[2]) if len(sys.argv) > 2 else Path(f"{xlef.stem}_deskew.txt")

# the .xlef only lists images: <Reference File=".%5Cmetadata%5Ctilescan%201.xlif">
# = URL-encoded, lower-cased Windows path -> match case-insensitively against the real files
files = {f.relative_to(xlef.parent).as_posix().lower(): f for f in xlef.parent.rglob("*.xlif")}
refs = [
    unquote(r.get("File")).replace("\\", "/").removeprefix("./").lower()
    for r in ET.parse(xlef).iter("Reference")
]


def pairs(text):
    # "Width:2048;Height:2048;" -> {"Width": "2048", "Height": "2048"}
    return dict(p.split(":", 1) for p in text.strip().strip(";").split(";") if ":" in p)


lines = []
for ref in refs:
    if ref not in files:
        lines.append(f"# {ref}: not found")
        continue
    root = ET.parse(files[ref]).getroot()
    step = root.find(".//SCAPETransformationStep")
    if step is None:
        continue  # not a SCAPE image (e.g. IOManagerConfiguation.xlif)
    lines.append(f"===== {files[ref].name}")

    # acquisition settings: SCAPE* attributes on the acquisition block
    block = next((e for e in root.iter() if "SCAPEVxsAngleTheta" in e.attrib), None)
    for k, v in (block.attrib if block is not None else {}).items():
        if k.startswith("SCAPE"):
            lines.append(f"  {k} = {v}")

    # deskew transform: children hold "key:value;" text, matrices are ";"-separated numbers
    for child in step:
        if child.tag.startswith("TransformationMatrix"):
            m = [float(x) for x in child.text.strip().strip(";").split(";")] # type: ignore
            lines.append(f"  {child.tag} (2x3 affine) = {m[:3]} / {m[3:]}")
        else:
            for k, v in pairs(child.text).items():
                lines.append(f"  {child.tag}.{k.strip()} = {v.strip()}")

out.write_text("\n".join(lines) + "\n")
print(f"wrote {out} ({len(lines)} lines)")
