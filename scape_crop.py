import sys  # type: ignore
from pathlib import Path

import napari
import numpy as np
import ometiff
from magicgui.widgets import (
    ComboBox,
    Container,
    FileEdit,
    Label,
    ProgressBar,
    PushButton,
    RangeSlider,
)
from napari.qt.threading import thread_worker
from napari.utils.notifications import show_info, show_warning

viewer = napari.Viewer(title="SCAPE crop")
state = {}  # current file: path, series, info, dims (axes without C), scale

src = FileEdit(label="OME-TIFF", filter="*.ome.tif*")
# callable choices: napari re-evaluates dock combo boxes whenever layers change
series = ComboBox(
    label="Series",
    choices=lambda _: [
        (f"{i}: {s['axes']} {s['shape']}", i)
        for i, s in enumerate(state.get("all", []))
    ],
)
zrange = RangeSlider(label="Z range")
out_dir = FileEdit(label="Save to", mode="d", value=Path.home())
size_lbl = Label(label="Output")
crop_btn = PushButton(text="Crop and save")
progress = ProgressBar(label="Progress", max=100)
viewer.window.add_dock_widget(
    Container(widgets=[src, series, zrange, out_dir, size_lbl, crop_btn, progress]),
    name="SCAPE crop",
    area="right",
)


def open_file(path):
    state["all"] = ometiff.describe(path)
    with series.changed.blocked():
        series.reset_choices()
    load_series(series.value)


def load_series(i):
    info = state["all"][i]
    axes, dims = info["axes"], info["axes"].replace("C", "")
    scale = [info["scale"].get(a, 1) for a in dims]
    size = dict(zip(axes, info["shape"]))
    state.update(
        path=Path(src.value), series=i, info=info, dims=dims, scale=scale, z=None
    )

    data = ometiff.open_lazy(state["path"], i)
    level = ometiff.pyramid_level(state["path"])
    # contrast: LAS X histogram if present (no reads), else the middle plane of each channel
    clims = ometiff.histo_contrast(state["path"], info["bits"])
    if clims is None:
        mid = data[
            tuple(
                size["Z"] // 2 if a == "Z" else 0 if a == "T" else slice(None)
                for a in axes[:-2]
            )
        ]
        clims = ometiff.percentiles(
            np.asarray(mid), axes.replace("Z", "").replace("T", "")
        )

    viewer.layers.clear()
    viewer.add_image(
        data,
        name="full res",
        visible=level is None,  # hidden layers are not read; switch on for detail
        scale=scale,
        blending="additive",
        channel_axis=axes.index("C") if "C" in axes else None,
        contrast_limits=clims if "C" in axes else clims[0],
    )
    viewer.add_shapes(
        ndim=len(dims),
        scale=scale,
        name="XY crop",
        edge_color="yellow",
        face_color="transparent",
    ).events.data.connect(update_size)
    viewer.dims.axis_labels = list(dims)
    zrange.max, zrange.value = size["Z"] - 1, (0, size["Z"] - 1)
    update_size()

    if level is not None:
        key = (state["path"], i)
        worker = thread_worker(ometiff.load_level)(level, i, axes)
        # ignore the result if the user switched file/series meanwhile
        worker.returned.connect(
            lambda prev: (
                add_preview(prev, level.name)
                if key == (state["path"], state["series"])
                else None
            )
        )
        worker.start()
        show_info(f"Loading preview {level.name} ...")


def add_preview(prev, name):
    """In-RAM pyramid level, scaled onto full-res coordinates."""
    axes = state["info"]["axes"]
    bins = [
        round(n / m)
        for a, n, m in zip(axes, state["info"]["shape"], prev.shape)
        if a != "C"
    ]
    clims = ometiff.percentiles(prev, axes, step=8)
    viewer.add_image(
        prev,
        name=name,
        scale=[s * b for s, b in zip(state["scale"], bins)],
        translate=[
            s * (b - 1) / 2 for s, b in zip(state["scale"], bins)
        ],  # bin centres
        blending="additive",
        channel_axis=axes.index("C") if "C" in axes else None,
        contrast_limits=clims if "C" in axes else clims[0],
    )
    viewer.layers.move(
        viewer.layers.index("XY crop"), len(viewer.layers)
    )  # keep crop box on top


def crop_ranges():
    """{axis: (start, stop)} from the z slider and the last drawn rectangle."""
    lo, hi = zrange.value
    ranges = {"Z": (lo, hi + 1)}
    rects = viewer.layers["XY crop"].data
    if rects:
        size = dict(zip(state["info"]["axes"], state["info"]["shape"]))
        (y0, x0), (y1, x1) = rects[-1][:, -2:].min(0), rects[-1][:, -2:].max(
            0
        )  # pixel coords
        ranges["Y"] = int(np.clip(y0, 0, size["Y"])), int(
            np.clip(np.ceil(y1), 0, size["Y"])
        )
        ranges["X"] = int(np.clip(x0, 0, size["X"])), int(
            np.clip(np.ceil(x1), 0, size["X"])
        )
    return ranges


def update_size(*_):
    """Update the size label based on the current crop ranges."""
    info, ranges = state["info"], crop_ranges()
    n = np.prod(
        [
            ranges[a][1] - ranges[a][0] if a in ranges else s
            for a, s in zip(info["axes"], info["shape"])
        ]
    )
    size_lbl.value = f"{n * info['dtype'].itemsize / 1e9:.1f} GB   {ranges}"


def on_z(value):
    # jump the viewer to whichever end of the range moved
    prev = state["z"] or value
    viewer.dims.set_current_step(
        state["dims"].index("Z"), value[1] if value[1] != prev[1] else value[0]
    )
    state["z"] = value
    update_size()


def run_crop():
    """Crop the current series to the rectangle and Z range, stream to disk."""
    ranges = crop_ranges()
    if any(hi <= lo for lo, hi in ranges.values()):
        return show_warning(f"Empty crop {ranges}: rectangle outside the image?")
    tag = "_".join(f"{a.lower()}{lo}-{hi - 1}" for a, (lo, hi) in ranges.items())
    dst = (
        Path(out_dir.value)
        / f"{state['path'].name.removesuffix('.ome.tif')}_s{state['series']}_{tag}.ome.tif"
    )
    worker = thread_worker(ometiff.crop)(state["path"], dst, state["series"], ranges)
    worker.yielded.connect(lambda p: setattr(progress, "value", round(100 * p)))
    worker.returned.connect(lambda _: show_info(f"Saved {dst}"))
    worker.finished.connect(lambda: setattr(crop_btn, "enabled", True))
    crop_btn.enabled = False
    worker.start()


def stay_2d(event):
    """3D needs whole channels in RAM; PlaneGuard refused the read, so switch back."""
    big = any(
        l.visible and isinstance(l.data, ometiff.PlaneGuard) and l.data.too_big
        for l in viewer.layers
    )
    if event.value == 3 and big:
        viewer.dims.ndisplay = 2
        show_warning(
            f"3D disabled: each channel is over {ometiff.PlaneGuard.max_bytes / 1e9:.0f} GB"
        )


viewer.dims.events.ndisplay.connect(stay_2d)
src.changed.connect(open_file)
series.changed.connect(load_series)
zrange.changed.connect(on_z)
crop_btn.clicked.connect(run_crop)

if len(sys.argv) > 1:
    src.value = sys.argv[1]
napari.run()
