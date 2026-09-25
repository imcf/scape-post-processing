"""RAM-safe access to large OME-TIFFs: lazy view, LAS X pyramid preview, streaming crop.

Original idea by CLAUDE Opus 5.5"""

import itertools
import queue
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import dask.array as da
import liffile
import numpy as np
import tifffile
import zarr

TO_UM = {"m": 1e6, "mm": 1e3, "µm": 1, "nm": 1e-3}


def describe(path):
    """Axes, shape, dtype and voxel size (µm) per OME series."""
    with tifffile.TiffFile(path) as tif:
        images = tifffile.xml2dict(tif.ome_metadata)["OME"]["Image"]
        images = images if isinstance(images, list) else [images]
        out = []
        for s, img in zip(tif.series, images):
            px = img["Pixels"]
            scale = {
                a: px.get(f"PhysicalSize{a}", 1)
                * TO_UM[px.get(f"PhysicalSize{a}Unit", "µm")]
                for a in "ZYX"
            }
            bits = int(px.get("SignificantBits", 8 * s.dtype.itemsize))
            out.append(dict(axes=s.axes, shape=s.shape, dtype=s.dtype, scale=scale, bits=bits))
        return out


class PlaneGuard:
    """Lazy array proxy for napari: refuses reads above max_bytes (3D / rolled axes on big files)."""

    max_bytes = 2e9  # per channel; small volumes can still go 3D

    def __init__(self, arr):
        self.arr, self.shape, self.dtype, self.ndim = (
            arr,
            arr.shape,
            arr.dtype,
            arr.ndim,
        )

    @property
    def too_big(self):
        return self.arr.nbytes > self.max_bytes

    def __getitem__(self, idx):
        return PlaneGuard(self.arr[idx])  # still lazy

    def __array__(self, dtype=None, copy=None):
        if self.too_big:
            raise MemoryError(
                f"View needs {self.arr.nbytes / 1e9:.1f} GB in RAM (limit {self.max_bytes / 1e9:.0f} GB)"
            )
        return np.asarray(self.arr.compute(), dtype=dtype)


def open_lazy(path, series):
    # each TIFF page = one zarr chunk; dask keeps it lazy so napari reads only displayed planes
    return PlaneGuard(
        da.from_zarr(
            zarr.open(tifffile.imread(path, aszarr=True, series=series), mode="r")
        )
    )


def percentiles(arr, axes, step=1, pct=(0.1, 99.9)):
    """Contrast limits per channel; step subsamples Y/X."""
    chans = np.moveaxis(arr, axes.index("C"), 0) if "C" in axes else arr[None]
    return [np.percentile(c[..., ::step, ::step], pct) for c in chans]


def _lasx(path, suffix):
    # LAS X caches live in Pyramid/<image name>_<suffix>.lof next to the OME-TIFF
    return Path(path).parent / "Pyramid" / f"{Path(path).name.removesuffix('.ome.tif')}_{suffix}.lof"


def pyramid_level(path, budget=1.5e9):
    """Finest LAS X pyramid level (pmd_0 = finest) that fits the RAM budget; None if no pyramid."""
    k = 0
    while (f := _lasx(path, f"pmd_{k}")).exists():
        with liffile.LifFile(f) as lif:
            if lif.images[0].nbytes <= budget:
                return f
        k += 1
    return None


def load_level(f, series, axes):
    """Pyramid level into RAM (8-bit), axes ordered like the OME series."""
    with liffile.LifFile(f) as lif:
        im = lif.images[0]
        data, dims = im.asarray(), "".join(im.dims)
    if "M" in dims:  # tiles file: M = tile position = OME series
        data, dims = data[series], dims.replace("M", "")
    return np.transpose(data, [dims.index(a) for a in axes])


def histo_contrast(path, bits, pct=(0.1, 99.9)):
    """Contrast limits per channel from LAS X's whole-dataset histogram; None if absent."""
    f = _lasx(path, "histo")
    if not f.exists():
        return None
    with liffile.LifFile(f) as lif:
        im = lif.images[0]
        h = im.asarray().astype(float)
    if "M" in im.dims:
        h = h.sum(0)  # all tiles together
    cdf = np.cumsum(np.atleast_2d(h), -1)
    cdf /= cdf[:, -1:]
    # 65536 bins: LAS X stores e.g. 12-bit values shifted to 16 bit
    return [np.searchsorted(c, np.array(pct) / 100) / 2 ** (16 - bits) for c in cdf]


def crop(src, dst, series, ranges):
    """Stream kept planes into a new OME-TIFF; ranges = {axis: (start, stop)}. Yields progress 0..1."""
    info = describe(src)[series]
    axes, shape = info["axes"], info["shape"]
    keep = [range(*ranges.get(a, (0, n))) for a, n in zip(axes, shape)]
    ys, xs = (slice(r.start, r.stop) for r in keep[-2:])
    meta = {"axes": axes}
    for a in "ZYX":
        meta[f"PhysicalSize{a}"], meta[f"PhysicalSize{a}Unit"] = info["scale"][a], "µm"

    q = queue.Queue(maxsize=8)  # read-ahead buffer: SMB reads overlap local writes

    def planes():
        while (p := q.get()) is not None:
            yield p

    def write():
        with tifffile.TiffWriter(dst, bigtiff=True, ome=True) as tif:
            tif.write(
                planes(),
                shape=tuple(map(len, keep)),
                dtype=info["dtype"],
                metadata=meta,
                photometric="minisblack",
            )

    with tifffile.TiffFile(src) as tif, ThreadPoolExecutor(1) as ex:
        pages = tif.series[series].pages
        writer = ex.submit(write)
        idxs = list(itertools.product(*keep[:-2]))
        try:
            for i, idx in enumerate(idxs):
                q.put(pages[np.ravel_multi_index(idx, shape[:-2])].asarray()[ys, xs])
                yield (i + 1) / len(idxs)
        finally:
            q.put(None)  # also unblocks the writer on cancel/error
        writer.result()  # re-raise write errors
