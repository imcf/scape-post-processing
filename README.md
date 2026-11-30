# scape-post-processing
Helper code for the Leica SCAPE to post process resulting images.

## Fix OME-TIFF metadata for Imaris

Leica SCAPE OME-TIFF exports store voxel sizes in metres and reuse the same IDs for every tile.
Imaris then opens them with a voxel size of 1 x 1 x 1 µm. This tool fixes the header only;
the image data is never touched.

Check a LAS X project folder (changes nothing):

```bash
pixi run fix-metadata path/to/Project001
```

Fix it:

```bash
pixi run fix-metadata path/to/Project001 --apply
```

Add `--positions` to also write the real tile positions from the `.xlif` files (useful for BigStitcher).

Before writing, the original header is saved as `<file>.ome-backup.xml`. Keep it next to the file.
To undo the fix:

```bash
pixi run fix-metadata path/to/file.ome.tif --restore
```

### Without the rest of the repo

The fix only needs `fix_ome_metadata.py` and tifffile. Download that one file and run it with
`pixi exec`, which sets up a temporary environment with just tifffile:

```bash
pixi exec --spec tifffile python fix_ome_metadata.py path/to/Project001
```

`--apply`, `--positions` and `--restore` work the same way. Put quotes around paths with spaces.
