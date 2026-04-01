#!/usr/bin/env python3
"""
WEPOV Standalone Builder
========================
Builds a fully self-contained HTML file with all mesh data and the
Three.js rendering library embedded as base64 / inline JavaScript.

The output HTML opens from ANY location – including file:// – in Chrome,
Edge, Firefox or Safari with no server, no internet, and no installation.

Usage
-----
  python3 build.py config.json [output.html] [--title "My Study"]

Config JSON format (all paths relative to config.json location)
---------------------------------------------------------------
{
  "title": "Optional window title",
  "datasets": [
    {
      "name"       : "Myocardium (4D)",
      "pvd"        : "myo/myo.pvd",          <- time-series via PVD index
      "color"      : "#E85D04",
      "opacity"    : 0.85
    },
    {
      "name"       : "Wall (4D, explicit)",
      "frames"     : ["t0.stl","t1.stl"],     <- explicit frame list
      "timestamps" : [0.0, 0.04],             <- optional; defaults to indices
      "color"      : [1.0, 0.4, 0.1],
      "opacity"    : 0.9
    },
    {
      "name"       : "Static reference",
      "file"       : "reference.stl",         <- single static mesh
      "color"      : "#AAAACC",
      "opacity"    : 0.25
    }
  ]
}

Supported input formats (on build machine):
  .stl  – binary or ASCII STereoLithography
  .vtp  – ASCII VTK XML PolyData (triangles or polygons)
         For binary/compressed VTP: install the 'vtk' Python package

Dependencies (build machine only):
  Python ≥ 3.7   Standard library only.
  'vtk'           Optional; enables binary/compressed VTP support.
  Internet        Required ONCE to download Three.js (~640 KB); cached after.
"""

import sys, os, json, base64, argparse
from pathlib import Path
from xml.etree import ElementTree as ET
import urllib.request, urllib.error
import struct, re

# ─────────────────────────────────────────────────────────────────────
#  Three.js CDN (UMD build – attaches to global `THREE`)
# ─────────────────────────────────────────────────────────────────────
THREEJS_URL   = 'https://unpkg.com/three@0.160.0/build/three.min.js'
THREEJS_CACHE = Path(__file__).parent / '.wepov_cache' / 'three.min.js'

# ─────────────────────────────────────────────────────────────────────
#  Helpers
# ─────────────────────────────────────────────────────────────────────

def _download(url: str, dest: Path) -> str:
    dest.parent.mkdir(parents=True, exist_ok=True)
    print(f'  Downloading {url} …')
    try:
        with urllib.request.urlopen(url, timeout=30) as r:
            data = r.read()
    except urllib.error.URLError as e:
        sys.exit(f'ERROR: Could not download Three.js: {e}\n'
                 f'Download manually and place at: {dest}')
    dest.write_bytes(data)
    print(f'  Saved to cache: {dest}  ({len(data)//1024} KB)')
    return data.decode('utf-8')


def get_threejs() -> str:
    if THREEJS_CACHE.exists():
        return THREEJS_CACHE.read_text('utf-8')
    return _download(THREEJS_URL, THREEJS_CACHE)


def parse_color(c):
    """Return [r, g, b] floats (0-1) from any colour spec."""
    if c is None:
        return [1.0, 1.0, 1.0]
    if isinstance(c, str):
        c = c.strip()
        if c.startswith('#'):
            h = c.lstrip('#')
            if len(h) == 6:
                return [int(h[0:2],16)/255, int(h[2:4],16)/255, int(h[4:6],16)/255]
        # Named colours – map a small subset
        NAMED = {'red':[1,0,0],'green':[0,1,0],'blue':[0,0,1],
                 'white':[1,1,1],'black':[0,0,0],'gray':[0.5,0.5,0.5],
                 'grey':[0.5,0.5,0.5],'yellow':[1,1,0],'cyan':[0,1,1],
                 'magenta':[1,0,1],'orange':[1,0.5,0],'purple':[0.5,0,0.5]}
        if c.lower() in NAMED:
            return NAMED[c.lower()]
        return [1.0, 1.0, 1.0]
    if isinstance(c, (list, tuple)) and len(c) >= 3:
        vals = list(c[:3])
        if any(v > 1.0 for v in vals):
            vals = [v/255 for v in vals]
        return [max(0.0, min(1.0, v)) for v in vals]
    return [1.0, 1.0, 1.0]


def file_to_b64(path: Path) -> str:
    return base64.b64encode(path.read_bytes()).decode('ascii')


# ─────────────────────────────────────────────────────────────────────
#  PVD parser
# ─────────────────────────────────────────────────────────────────────

def parse_pvd(pvd_path: Path):
    """Return list of (timestep_float, resolved_Path) from a .pvd file."""
    if not pvd_path.exists():
        raise FileNotFoundError(f'PVD file not found: {pvd_path}')

    try:
        tree = ET.parse(pvd_path)
    except ET.ParseError as e:
        raise ValueError(f'PVD is not valid XML ({pvd_path}): {e}')

    root = tree.getroot()

    # VTK PVD uses <DataSet> (case-sensitive), but search robustly
    # by checking all elements for case-insensitive match
    all_elements = list(root.iter())
    dataset_els = [el for el in all_elements
                   if el.tag.split('}')[-1].lower() == 'dataset'
                   and el.get('file')]

    if not dataset_els:
        # Show the actual XML tags found to help debug
        tags = sorted({el.tag.split('}')[-1] for el in all_elements})
        raise ValueError(
            f'No <DataSet file="..."> elements found in {pvd_path}.\n'
            f'  Tags present: {tags}\n'
            f'  Make sure this is a VTK Collection PVD file.')

    entries = []
    for ds in dataset_els:
        ts  = float(ds.get('timestep', 0))
        rel = ds.get('file', '').replace('\\', '/').strip()
        if not rel:
            continue
        # Path join: absolute paths override base (Python Path behaviour)
        full = (pvd_path.parent / rel).resolve()
        entries.append((ts, full))

    entries.sort(key=lambda x: x[0])
    return entries


# ─────────────────────────────────────────────────────────────────────
#  VTP → positions array (Python-side, no vtk required for ASCII VTP)
# ─────────────────────────────────────────────────────────────────────

def _vtp_to_stl_bytes_vtk(vtp_path: Path) -> bytes:
    """Convert VTP to STL binary using the Python vtk library."""
    import vtk  # type: ignore
    reader = vtk.vtkXMLPolyDataReader()
    reader.SetFileName(str(vtp_path))
    reader.Update()
    tri = vtk.vtkTriangleFilter()
    tri.SetInputConnection(reader.GetOutputPort())
    tri.Update()
    writer = vtk.vtkSTLWriter()
    writer.SetInputConnection(tri.GetOutputPort())
    writer.SetFileTypeToBinary()
    import tempfile, os
    tmp = tempfile.NamedTemporaryFile(suffix='.stl', delete=False)
    tmp.close()
    writer.SetFileName(tmp.name)
    writer.Write()
    data = Path(tmp.name).read_bytes()
    os.unlink(tmp.name)
    return data


def _vtp_ascii_to_stl_bytes(vtp_path: Path) -> bytes:
    """
    Parse a simple ASCII VTP PolyData file and return STL binary bytes.
    Works without vtk. Supports triangles/polygons, uncompressed ASCII only.
    """
    raw = vtp_path.read_bytes()

    # Detect binary/compressed VTP before attempting XML parse
    # Binary VTK files have format="binary" or format="appended" DataArrays,
    # or a compressor attribute on VTKFile. Check the first 2 KB as text.
    header_text = raw[:2048].decode('utf-8', errors='replace')
    is_binary_vtp = (
        'format="binary"'   in header_text or
        'format="appended"' in header_text or
        'compressor='       in header_text
    )
    if is_binary_vtp:
        raise ValueError(
            f'Binary/compressed VTP detected: {vtp_path.name}\n'
            f'  The built-in parser only handles ASCII (uncompressed) VTP.\n'
            f'  Fix: install the vtk Python package on your build machine:\n'
            f'    pip install vtk\n'
            f'  Then re-run build.py — it will use vtk to convert automatically.')

    text = raw.decode('utf-8', errors='replace')
    try:
        root = ET.fromstring(text)
    except ET.ParseError as e:
        raise ValueError(
            f'VTP XML parse error in {vtp_path.name}: {e}\n'
            f'  If this is a binary VTP file, install vtk: pip install vtk')

    piece = root.find('.//Piece')
    if piece is None:
        raise ValueError(f'No <Piece> element in {vtp_path}')

    # ── Points ──────────────────────────────────────────────────────
    pts_el = piece.find('.//Points/DataArray')
    if pts_el is None:
        raise ValueError(f'No Points/DataArray in {vtp_path}')
    fmt = pts_el.get('format', 'ascii').lower()
    if fmt != 'ascii':
        raise ValueError(
            f'{vtp_path}: binary/compressed VTP not supported without vtk. '
            f'Install vtk: pip install vtk')
    pts_flat = list(map(float, pts_el.text.split()))
    if len(pts_flat) % 3 != 0:
        raise ValueError(f'Points count not multiple of 3 in {vtp_path}')
    pts = [pts_flat[i:i+3] for i in range(0, len(pts_flat), 3)]

    # ── Polys connectivity + offsets ─────────────────────────────────
    conn_el = offs_el = None
    for da in piece.findall('.//Polys/DataArray'):
        name = da.get('Name', '').lower()
        if 'connectivity' in name:
            conn_el = da
        elif 'offset' in name:
            offs_el = da

    # Fall back to Strips or Verts if no Polys
    if conn_el is None:
        raise ValueError(f'No Polys found in {vtp_path}')

    connectivity = list(map(int, conn_el.text.split()))
    offsets      = list(map(int, offs_el.text.split()))

    # ── Triangulate (fan) and build STL binary ────────────────────────
    triangles = []
    prev = 0
    for off in offsets:
        face = connectivity[prev:off]
        prev = off
        for i in range(1, len(face) - 1):
            v0, v1, v2 = pts[face[0]], pts[face[i]], pts[face[i+1]]
            # Compute flat normal
            ax, ay, az = v1[0]-v0[0], v1[1]-v0[1], v1[2]-v0[2]
            bx, by, bz = v2[0]-v0[0], v2[1]-v0[1], v2[2]-v0[2]
            nx, ny, nz = ay*bz-az*by, az*bx-ax*bz, ax*by-ay*bx
            length = (nx*nx + ny*ny + nz*nz) ** 0.5
            if length > 0:
                nx, ny, nz = nx/length, ny/length, nz/length
            triangles.append((nx, ny, nz, v0, v1, v2))

    # Pack as STL binary
    header = b'WEPOV-VTP-CONVERTED' + b'\x00' * 61
    buf = bytearray(header)
    buf += struct.pack('<I', len(triangles))
    for nx, ny, nz, v0, v1, v2 in triangles:
        buf += struct.pack('<fff', nx, ny, nz)
        buf += struct.pack('<fff', *v0)
        buf += struct.pack('<fff', *v1)
        buf += struct.pack('<fff', *v2)
        buf += struct.pack('<H', 0)
    return bytes(buf)


def vtp_to_stl_bytes(vtp_path: Path) -> bytes:
    """Convert VTP to STL bytes, using vtk if available."""
    try:
        import vtk  # noqa
        return _vtp_to_stl_bytes_vtk(vtp_path)
    except ImportError:
        return _vtp_ascii_to_stl_bytes(vtp_path)
    except Exception as vtk_err:
        raise ValueError(f'vtk failed to read {vtp_path.name}: {vtk_err}')


# ─────────────────────────────────────────────────────────────────────
#  Frame resolver: returns list of (timestamp, base64_stl_string)
# ─────────────────────────────────────────────────────────────────────

def resolve_frames(ds_cfg: dict, base_dir: Path, dry_run: bool = False):
    """
    Resolve a dataset config entry to a list of (timestamp, b64_data) tuples.
    The b64_data is always base64-encoded *binary STL*.
    If dry_run=True, only validate paths without reading data.
    """
    frames_out = []   # (timestamp, b64_str)

    def read_frame(path: Path, ts: float):
        if not path.exists():
            raise FileNotFoundError(
                f'Frame file not found: {path}\n'
                f'  Check that paths in config.json / PVD are relative to the correct directory.')
        if dry_run:
            print(f'      [dry-run] would read {path}  ({path.stat().st_size // 1024} KB)')
            return (ts, '')
        ext = path.suffix.lower()
        if ext == '.stl':
            data = path.read_bytes()
        elif ext == '.vtp':
            data = vtp_to_stl_bytes(path)
        else:
            raise ValueError(
                f'Unsupported file extension "{ext}" in {path.name}\n'
                f'  Supported: .stl  .vtp')
        return (ts, base64.b64encode(data).decode('ascii'))

    # ── PVD time-series ───────────────────────────────────────────────
    if ds_cfg['file'].endswith('pvd'):
        pvd_path = (base_dir / ds_cfg['file']).resolve()
        print(f'    PVD: {pvd_path}')
        entries  = parse_pvd(pvd_path)
        if not entries:
            raise ValueError(f'PVD file produced no frames: {pvd_path}')
        for i, (ts, fp) in enumerate(entries):
            exists_mark = '✓' if fp.exists() else '✗ NOT FOUND'
            print(f'    Frame {i+1}/{len(entries)}  t={ts:.4f}  {fp}  {exists_mark}')
            frames_out.append(read_frame(fp, ts))
        return frames_out

    # ── Explicit frame list ───────────────────────────────────────────
    if 'frames' in ds_cfg:
        files = ds_cfg['frames']
        timestamps = ds_cfg.get('timestamps', list(range(len(files))))
        if len(timestamps) != len(files):
            timestamps = list(range(len(files)))
        for i, (f, ts) in enumerate(zip(files, timestamps)):
            fp = (base_dir / f).resolve()
            exists_mark = '✓' if fp.exists() else '✗ NOT FOUND'
            print(f'    Frame {i+1}/{len(files)}  t={ts}  {fp}  {exists_mark}')
            frames_out.append(read_frame(fp, float(ts)))
        return frames_out

    # ── Single static file ────────────────────────────────────────────
    if 'file' in ds_cfg:
        fp = (base_dir / ds_cfg['file']).resolve()
        exists_mark = '✓' if fp.exists() else '✗ NOT FOUND'
        print(f'    Static  {fp}  {exists_mark}')
        frames_out.append(read_frame(fp, 0.0))
        return frames_out

    raise ValueError(
        f'Dataset entry has no "pvd", "frames", or "file" key.\n'
        f'  Entry: {ds_cfg}')


# ─────────────────────────────────────────────────────────────────────
#  HTML TEMPLATE  (Three.js-based, fully offline, no ES modules)
# ─────────────────────────────────────────────────────────────────────
# Placeholders replaced by build():
#   __TITLE__      → window title string
#   __THREEJS__    → Three.js minified source
#   __WEPOV_DATA__ → JSON object literal

HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>__TITLE__</title>
<style>
*,*::before,*::after{box-sizing:border-box;margin:0;padding:0}
:root{
  --bg:#0d1117;--panel-bg:rgba(13,17,23,0.94);--border:rgba(48,54,61,0.9);
  --accent:#e94560;--accent2:#58a6ff;--muted:#8b949e;--text:#c9d1d9;
  --text-dim:#6e7681;--item-bg:rgba(22,27,34,0.8);--item-hover:rgba(33,41,52,0.9);
  --btn-bg:rgba(33,41,52,0.8);--btn-hover:rgba(48,60,76,0.9);--radius:8px;--pw:290px;
}
html,body{width:100%;height:100%;overflow:hidden;background:var(--bg);
  font-family:-apple-system,BlinkMacSystemFont,'Segoe UI','Helvetica Neue',sans-serif;
  color:var(--text);font-size:13px}
canvas{position:fixed;top:0;left:0;width:100%;height:100%;z-index:0;display:block}
/* ── Panel ── */
#panel{position:fixed;top:14px;left:14px;width:var(--pw);max-height:calc(100vh - 28px);
  background:var(--panel-bg);backdrop-filter:blur(16px) saturate(180%);
  -webkit-backdrop-filter:blur(16px) saturate(180%);border:1px solid var(--border);
  border-radius:12px;z-index:100;display:flex;flex-direction:column;overflow:hidden;
  box-shadow:0 8px 40px rgba(0,0,0,.6);pointer-events:all}
.p-header{padding:14px 16px 10px;border-bottom:1px solid var(--border);flex-shrink:0}
.p-header h1{font-size:13px;font-weight:700;letter-spacing:.06em;text-transform:uppercase;color:var(--accent)}
.p-header p{font-size:10px;color:var(--muted);margin-top:2px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.p-datasets{flex:1;overflow-y:auto;padding:10px 12px;min-height:60px}
.p-datasets::-webkit-scrollbar{width:4px}
.p-datasets::-webkit-scrollbar-thumb{background:var(--border);border-radius:2px}
.sec-lbl{font-size:10px;font-weight:600;letter-spacing:.08em;text-transform:uppercase;
  color:var(--text-dim);margin-bottom:8px}
.p-playback{padding:10px 12px;border-top:1px solid var(--border);flex-shrink:0}
.p-camera{padding:8px 12px;border-top:1px solid var(--border);flex-shrink:0;display:flex;gap:5px}
.p-status{padding:6px 12px;border-top:1px solid var(--border);flex-shrink:0;font-size:10px;
  color:var(--text-dim);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;background:rgba(0,0,0,.2)}
/* ── Buttons ── */
.btn{display:flex;align-items:center;justify-content:center;gap:6px;width:100%;
  padding:7px 10px;background:var(--btn-bg);border:1px solid var(--border);
  border-radius:var(--radius);color:var(--text);font-size:12px;cursor:pointer;
  transition:background .15s,border-color .15s;user-select:none}
.btn:hover{background:var(--btn-hover);border-color:var(--accent2)}
/* ── Dataset list ── */
.ds-item{display:flex;align-items:center;gap:7px;padding:7px 8px;border-radius:6px;
  background:var(--item-bg);border:1px solid transparent;margin-bottom:5px;cursor:pointer;
  transition:background .15s,border-color .15s,opacity .15s;user-select:none}
.ds-item:hover{background:var(--item-hover);border-color:var(--border)}
.ds-item.ds-hidden{opacity:.38}
.ds-swatch{width:12px;height:12px;border-radius:3px;flex-shrink:0;border:1px solid rgba(255,255,255,.15)}
.ds-name{flex:1;font-size:12px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.ds-badge{font-size:9px;font-weight:600;padding:1px 5px;border-radius:3px;
  background:rgba(88,166,255,.12);color:var(--accent2);letter-spacing:.04em;flex-shrink:0}
.ds-badge.static{background:rgba(100,200,100,.12);color:#6cc644}
.ds-eye{font-size:12px;flex-shrink:0;width:16px;text-align:center}
/* ── Playback ── */
.time-row{display:flex;justify-content:space-between;align-items:baseline;margin-bottom:5px}
#time-display{font-size:11px;color:var(--text);font-variant-numeric:tabular-nums}
#time-max{font-size:10px;color:var(--text-dim);font-variant-numeric:tabular-nums}
#timeline-slider{-webkit-appearance:none;width:100%;height:5px;border-radius:3px;
  background:rgba(48,54,61,.8);outline:none;cursor:pointer;margin-bottom:8px;display:block}
#timeline-slider::-webkit-slider-thumb{-webkit-appearance:none;width:14px;height:14px;
  border-radius:50%;background:var(--accent);cursor:pointer;box-shadow:0 0 4px rgba(233,69,96,.6)}
#timeline-slider::-moz-range-thumb{width:14px;height:14px;border:none;border-radius:50%;
  background:var(--accent);cursor:pointer}
.transport{display:flex;gap:4px;margin-bottom:8px}
.tb{flex:1;padding:5px 2px;background:var(--btn-bg);border:1px solid var(--border);
  border-radius:5px;color:var(--text);font-size:13px;cursor:pointer;text-align:center;
  transition:background .12s,border-color .12s;user-select:none;line-height:1}
.tb:hover:not(:disabled){background:var(--btn-hover);border-color:var(--accent2)}
.tb:disabled{opacity:.35;cursor:not-allowed}
.tb.play-btn{flex:1.4;background:rgba(233,69,96,.15);border-color:rgba(233,69,96,.4);
  color:var(--accent);font-size:14px}
.tb.play-btn:hover{background:rgba(233,69,96,.28);border-color:var(--accent)}
.tb.play-btn.playing{background:rgba(233,69,96,.22);border-color:var(--accent)}
.speed-row{display:flex;align-items:center;gap:6px}
.speed-lbl{font-size:10px;color:var(--text-dim);flex-shrink:0}
.speed-opts{display:flex;gap:3px;flex:1}
.sp-btn{flex:1;padding:3px 2px;background:var(--btn-bg);border:1px solid var(--border);
  border-radius:4px;color:var(--muted);font-size:10px;cursor:pointer;text-align:center;
  transition:all .12s;user-select:none}
.sp-btn:hover{background:var(--btn-hover);color:var(--text)}
.sp-btn.active{background:rgba(233,69,96,.18);border-color:rgba(233,69,96,.6);
  color:var(--accent);font-weight:600}
.btn.recording{background:rgba(233,69,96,.22);border-color:var(--accent);
  color:var(--accent);animation:blink-rec 1s step-start infinite}
@keyframes blink-rec{50%{opacity:.5}}
/* ── Loading overlay ── */
#loading-overlay{position:fixed;top:0;left:0;width:100%;height:100%;z-index:500;
  background:rgba(13,17,23,.85);display:flex;flex-direction:column;align-items:center;
  justify-content:center;gap:16px;backdrop-filter:blur(4px)}
#loading-overlay.hidden{display:none}
.spinner{width:36px;height:36px;border:3px solid rgba(48,54,61,.8);border-top-color:var(--accent);
  border-radius:50%;animation:spin .7s linear infinite}
@keyframes spin{to{transform:rotate(360deg)}}
#loading-msg{font-size:13px;color:var(--text);max-width:300px;text-align:center}
#loading-prog{font-size:11px;color:var(--muted)}
/* ── Legacy host / IE-mode warning ── */
#legacy-overlay{position:fixed;top:0;left:0;width:100%;height:100%;z-index:900;
  background:rgba(13,17,23,.92);display:flex;flex-direction:column;align-items:center;
  justify-content:center;gap:14px;padding:24px;backdrop-filter:blur(6px)}
#legacy-overlay.hidden{display:none}
#legacy-box{max-width:720px;width:min(720px,100%);border:1px solid var(--border);border-radius:12px;
  background:rgba(22,27,34,.92);box-shadow:0 8px 40px rgba(0,0,0,.6);padding:16px 18px}
#legacy-box h2{font-size:14px;margin-bottom:6px;color:#ffd0d8}
#legacy-box p{font-size:12px;color:var(--text);line-height:1.5;margin-bottom:10px}
#legacy-box ul{margin-left:18px;margin-bottom:10px;color:var(--text);line-height:1.5;font-size:12px}
#legacy-box code{background:rgba(0,0,0,.25);padding:1px 6px;border-radius:6px;border:1px solid var(--border)}
#legacy-note{font-size:11px;color:var(--muted)}
/* ── Toast ── */
#toast{position:fixed;bottom:20px;right:20px;background:#6e2332;border:1px solid var(--accent);
  color:#ffd0d8;padding:10px 16px;border-radius:var(--radius);font-size:12px;max-width:340px;
  z-index:1000;display:none;animation:toast-in .25s ease;line-height:1.5}
@keyframes toast-in{from{transform:translateY(10px);opacity:0}to{transform:translateY(0);opacity:1}}
</style>
</head>
<body>

<!-- ══ Floating control panel ══ -->
<div id="panel">
  <div class="p-header">
    <h1>WEPOV</h1>
    <p id="panel-subtitle">VTK Polydata Viewer &nbsp;·&nbsp; 3D / 4D</p>
  </div>
  <div class="p-datasets">
    <div class="sec-lbl">Datasets</div>
    <div id="dataset-list"></div>
  </div>
  <div class="p-playback">
    <div class="sec-lbl" style="margin-bottom:6px">Playback</div>
    <div class="time-row">
      <span id="time-display">Frame 0</span>
      <span id="time-max">/ —</span>
    </div>
    <input type="range" id="timeline-slider" min="0" max="0" value="0">
    <div class="transport">
      <button class="tb" id="btn-first" title="First frame">⏮</button>
      <button class="tb" id="btn-prev"  title="Step back">❮</button>
      <button class="tb play-btn" id="btn-play" title="Play / Pause">▶</button>
      <button class="tb" id="btn-next"  title="Step forward">❯</button>
      <button class="tb" id="btn-last"  title="Last frame">⏭</button>
    </div>
    <div class="speed-row">
      <span class="speed-lbl">fps</span>
      <div class="speed-opts" id="speed-opts">
        <button class="sp-btn active" data-fps="1">1</button>
        <button class="sp-btn" data-fps="2">2</button>
        <button class="sp-btn" data-fps="5">5</button>
        <button class="sp-btn" data-fps="10">10</button>
        <button class="sp-btn" data-fps="15">15</button>
      </div>
    </div>
  </div>
  <div class="p-camera">
    <button class="btn" id="btn-reset-cam" style="font-size:11px">
      <span>⟳</span> Reset Camera
    </button>
    <button class="btn" id="btn-download-anim" style="font-size:11px">
      🎬 Download
    </button>
  </div>
  <div class="p-status" id="status-bar">Loading…</div>
</div>

<!-- ══ Loading overlay (shown while geometry is being decoded) ══ -->
<div id="loading-overlay">
  <div class="spinner"></div>
  <div id="loading-msg">Decoding geometry…</div>
  <div id="loading-prog"></div>
</div>

<!-- ══ Legacy host / IE-mode warning overlay ══ -->
<div id="legacy-overlay" class="hidden">
  <div id="legacy-box">
    <h2>This file opened in a legacy/Explorer mode</h2>
    <p>
      Your environment appears to have opened this HTML in an Internet-Explorer/Explorer hosted mode.
      In that mode, modern features used by this viewer can fail (missing styling, controls, playback, download, etc.).
    </p>
    <p>Fix:</p>
    <ul>
      <li>Open Microsoft Edge first, then press <code>Ctrl+O</code> and select this file, or drag-and-drop the file into an Edge tab.</li>
    </ul>
    <div id="legacy-note">Detected mode: legacy document mode.</div>
  </div>
</div>

<!-- ══ Error toast ══ -->
<div id="toast"></div>

<!-- ══ Three.js (embedded) ══ -->
<script>
__THREEJS__
</script>

<!-- ══ Embedded dataset data ══ -->
<script>
const WEPOV_DATA = __WEPOV_DATA__;
</script>

<!-- ══ Application ══ -->
<script>
'use strict';

// ── Detect legacy/IE-hosted mode (Edge IE-mode / Explorer icon) ──────
// In this mode, the app will half-load (unstyled / broken). Show a clear message instead.
(function() {
  const ua = navigator.userAgent || '';
  const isIEEngine = !!document.documentMode || /MSIE|Trident\//.test(ua);
  if (!isIEEngine) return;
  const el = document.getElementById('legacy-overlay');
  if (el) el.classList.remove('hidden');
  const note = document.getElementById('legacy-note');
  if (note) note.textContent = 'Detected mode: IE/Trident document mode (policy/association).';
  throw new Error('Legacy/IE mode detected; viewer disabled.');
})();

// ── Three.js scene setup ────────────────────────────────────────────
const renderer = new THREE.WebGLRenderer({ antialias: true });
renderer.setClearColor(0x0d1117, 1);
renderer.setPixelRatio(Math.min(window.devicePixelRatio, 2));
renderer.setSize(window.innerWidth, window.innerHeight);
renderer.sortObjects = true;
document.body.insertBefore(renderer.domElement, document.body.firstChild);

const scene  = new THREE.Scene();
const camera = new THREE.PerspectiveCamera(50, window.innerWidth / window.innerHeight, 0.001, 1e6);
camera.position.set(0, 0, 500);

// Lighting  (Z-up: +Z is above)
scene.add(new THREE.AmbientLight(0xffffff, 0.45));
const dl1 = new THREE.DirectionalLight(0xffffff, 0.80); dl1.position.set(2, -2, 4); scene.add(dl1);
const dl2 = new THREE.DirectionalLight(0xaaccff, 0.30); dl2.position.set(-3,  2,-1); scene.add(dl2);
const dl3 = new THREE.DirectionalLight(0xffddaa, 0.20); dl3.position.set(1, -3,-2); scene.add(dl3);

window.addEventListener('resize', () => {
  renderer.setSize(window.innerWidth, window.innerHeight);
  camera.aspect = window.innerWidth / window.innerHeight;
  camera.updateProjectionMatrix();
});

// ── Trackball controls  (Z-up · quaternion · inertia) ───────────────
//   Left-drag : orbit   Right-drag : pan   Scroll : zoom
//   World up  : +Z      No pole limits     Coasts after release
const controls = (function(cam, el) {
  const tgt    = new THREE.Vector3();
  let   radius = 500;
  const rot    = new THREE.Quaternion();   // camera orientation
  const WORLD_Z = new THREE.Vector3(0, 0, 1);

  // Inertia state
  let velDx = 0, velDy = 0, dragging = false;
  const DAMPING = 0.85;   // velocity kept per frame after release

  // Z-up initial orientation: look from front-right, Z up.
  // 1) +90° around X  → camera sits at (0,-r,0) looking toward +Y, Z is up
  // 2) slight azimuth around world Z → camera at front-right quadrant
  function setDefaultRot() {
    rot.setFromAxisAngle(new THREE.Vector3(1, 0, 0), Math.PI / 2);
    rot.premultiply(new THREE.Quaternion().setFromAxisAngle(WORLD_Z, Math.PI / 5));
  }
  setDefaultRot();

  function refresh() {
    cam.position.copy(
      new THREE.Vector3(0, 0, radius).applyQuaternion(rot).add(tgt)
    );
    cam.up.copy(new THREE.Vector3(0, 1, 0).applyQuaternion(rot));
    cam.lookAt(tgt);
  }
  refresh();

  function orbit(dx, dy) {
    const speed = 0.007;
    // Yaw around world Z.  Flip when camera Z-component is negative (upside-down).
    const flip = new THREE.Vector3(0, 0, 1).applyQuaternion(rot).z < 0 ? -1 : 1;
    const yaw  = new THREE.Quaternion().setFromAxisAngle(WORLD_Z, -dx * speed * flip);
    rot.premultiply(yaw);
    // Pitch around camera's local X (right) – fully unrestricted
    const localX = new THREE.Vector3(1, 0, 0).applyQuaternion(rot);
    const pitch  = new THREE.Quaternion().setFromAxisAngle(localX, -dy * speed);
    rot.premultiply(pitch);
    refresh();
  }

  function pan(dx, dy) {
    const s = radius * 0.0015;
    tgt.addScaledVector(new THREE.Vector3(1, 0, 0).applyQuaternion(rot), -dx * s);
    tgt.addScaledVector(new THREE.Vector3(0, 1, 0).applyQuaternion(rot),  dy * s);
    refresh();
  }

  let btn = -1, lx = 0, ly = 0;

  el.addEventListener('mousedown', e => {
    dragging = true; btn = e.button;
    lx = e.clientX; ly = e.clientY;
    velDx = 0; velDy = 0;
    e.preventDefault();
  });
  window.addEventListener('mousemove', e => {
    if (!dragging) return;
    const dx = e.clientX - lx, dy = e.clientY - ly;
    lx = e.clientX; ly = e.clientY;
    if      (btn === 0) { orbit(dx, dy); velDx = dx; velDy = dy; }
    else if (btn === 2) { pan(dx, dy);   velDx = 0;  velDy = 0;  }
  });
  window.addEventListener('mouseup', () => { dragging = false; });

  el.addEventListener('wheel', e => {
    radius *= e.deltaY > 0 ? 1.12 : 0.89;
    radius  = Math.max(1e-6, radius);
    refresh();
    e.preventDefault();
  }, { passive: false });
  el.addEventListener('contextmenu', e => e.preventDefault());

  // Touch: one finger = orbit, two fingers = pinch zoom
  let initDist = 0, initRadius = 0;
  el.addEventListener('touchstart', e => {
    if (e.touches.length === 1) {
      dragging = true; btn = 0;
      lx = e.touches[0].clientX; ly = e.touches[0].clientY;
      velDx = 0; velDy = 0;
    } else if (e.touches.length === 2) {
      dragging = false;
      initDist   = Math.hypot(e.touches[0].clientX - e.touches[1].clientX,
                              e.touches[0].clientY - e.touches[1].clientY);
      initRadius = radius;
    }
    e.preventDefault();
  }, { passive: false });
  el.addEventListener('touchmove', e => {
    if (e.touches.length === 1 && dragging) {
      const dx = e.touches[0].clientX - lx, dy = e.touches[0].clientY - ly;
      lx = e.touches[0].clientX; ly = e.touches[0].clientY;
      orbit(dx, dy); velDx = dx; velDy = dy;
    } else if (e.touches.length === 2) {
      const d = Math.hypot(e.touches[0].clientX - e.touches[1].clientX,
                           e.touches[0].clientY - e.touches[1].clientY);
      radius = Math.max(1e-6, initRadius * (initDist / d));
      refresh();
    }
    e.preventDefault();
  }, { passive: false });
  el.addEventListener('touchend', e => { if (e.touches.length === 0) dragging = false; });

  return {
    // Called every animation frame to apply inertia
    update() {
      if (!dragging && (Math.abs(velDx) > 0.05 || Math.abs(velDy) > 0.05)) {
        orbit(velDx, velDy);
        velDx *= DAMPING;
        velDy *= DAMPING;
      }
    },
    resetToFit(meshes) {
      const box = new THREE.Box3();
      meshes.forEach(m => { if (m.visible) box.expandByObject(m); });
      if (box.isEmpty()) meshes.forEach(m => box.expandByObject(m));
      if (box.isEmpty()) return;
      const ctr  = box.getCenter(new THREE.Vector3());
      const size = box.getSize(new THREE.Vector3());
      tgt.copy(ctr);
      radius = Math.max(size.x, size.y, size.z) * 1.8;
      setDefaultRot();
      velDx = 0; velDy = 0;
      refresh();
    }
  };
})(camera, renderer.domElement);

function animate() { requestAnimationFrame(animate); controls.update(); renderer.render(scene, camera); }
animate();

// ── Binary STL parser → Float32Array of positions ──────────────────
function parseSTL(buffer) {
  const view = new DataView(buffer);
  const nTri = view.getUint32(80, true);
  const expectedBin = 84 + nTri * 50;

  if (buffer.byteLength === expectedBin && nTri > 0) {
    // Binary STL
    const pos = new Float32Array(nTri * 9);
    for (let i = 0; i < nTri; i++) {
      const base = 84 + i * 50 + 12; // skip 12-byte normal
      for (let v = 0; v < 3; v++) {
        const o = base + v * 12;
        pos[i*9+v*3]   = view.getFloat32(o,   true);
        pos[i*9+v*3+1] = view.getFloat32(o+4, true);
        pos[i*9+v*3+2] = view.getFloat32(o+8, true);
      }
    }
    return pos;
  }

  // ASCII STL
  const text = new TextDecoder().decode(buffer);
  const out  = [];
  const re   = /vertex\s+([-\d.eE+]+)\s+([-\d.eE+]+)\s+([-\d.eE+]+)/g;
  let m;
  while ((m = re.exec(text)) !== null)
    out.push(parseFloat(m[1]), parseFloat(m[2]), parseFloat(m[3]));
  return new Float32Array(out);
}

function stlToGeometry(buffer) {
  const pos  = parseSTL(buffer);
  const geom = new THREE.BufferGeometry();
  geom.setAttribute('position', new THREE.BufferAttribute(pos, 3));
  geom.computeVertexNormals();
  return geom;
}

// ── base64 → ArrayBuffer ────────────────────────────────────────────
function b64ToBuffer(b64) {
  const bin = atob(b64);
  const buf = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) buf[i] = bin.charCodeAt(i);
  return buf.buffer;
}

// ── Application state ───────────────────────────────────────────────
const state = {
  datasets:     [],
  numFrames:    1,
  timestamps:   [],
  currentFrame: 0,
  playing:      false,
  fps:          1,
  playTimer:    null,
};

// ── Load all embedded datasets ──────────────────────────────────────
function loadEmbeddedData() {
  const total = WEPOV_DATA.datasets.length;

  WEPOV_DATA.datasets.forEach((ds, di) => {
    setLoadMsg(`Decoding dataset ${di+1}/${total}: ${ds.name}`,
               `${ds.frames.length} frame(s)`);

    const color   = ds.color;
    const opacity = ds.opacity;
    const isStatic = ds.frames.length <= 1;

    const material = new THREE.MeshPhongMaterial({
      color:       new THREE.Color(color[0], color[1], color[2]),
      opacity:     opacity,
      transparent: opacity < 0.999,
      depthWrite:  opacity >= 0.999,
      side:        THREE.DoubleSide,
      shininess:   40,
      specular:    new THREE.Color(0.08, 0.08, 0.08),
    });

    // Decode and parse all frames
    const geometries = ds.frames.map((b64, fi) => {
      setLoadMsg(`Decoding dataset ${di+1}/${total}: ${ds.name}`,
                 `Frame ${fi+1} / ${ds.frames.length}`);
      const buf = b64ToBuffer(b64);
      return stlToGeometry(buf);
    });

    const mesh = new THREE.Mesh(geometries[0], material);
    scene.add(mesh);

    const dsObj = {
      name:       ds.name,
      color:      color,
      opacity:    opacity,
      visible:    true,
      isStatic:   isStatic,
      geometries: geometries,
      timestamps: ds.timestamps,
      mesh:       mesh,
    };
    state.datasets.push(dsObj);

    // Update global frame count
    if (!isStatic && geometries.length > state.numFrames) {
      state.numFrames  = geometries.length;
      state.timestamps = ds.timestamps;
    }
  });

  // Fallback integer timestamps if needed
  if (!state.timestamps.length)
    state.timestamps = Array.from({ length: state.numFrames }, (_, k) => k);

  // Sync UI
  const slider = $('timeline-slider');
  slider.max   = state.numFrames - 1;
  slider.value = 0;
  $('time-max').textContent = '/ ' + formatTime(state.numFrames - 1);

  controls.resetToFit(state.datasets.map(d => d.mesh));
  rebuildDatasetList();
  updateTransportUI();

  const title = WEPOV_DATA.title || '';
  if (title) {
    document.title = 'WEPOV — ' + title;
    $('panel-subtitle').textContent = title;
  }

  const nDs = state.datasets.length;
  const nFr = state.numFrames;
  setStatus(`${nDs} dataset${nDs!==1?'s':''} · ${nFr} frame${nFr!==1?'s':''}`);
  $('loading-overlay').classList.add('hidden');
}

// ── Playback ────────────────────────────────────────────────────────
function goToFrame(f) {
  state.currentFrame = Math.max(0, Math.min(f, state.numFrames - 1));
  state.datasets.forEach(ds => {
    if (ds.isStatic || !ds.visible) return;
    const fi = Math.min(state.currentFrame, ds.geometries.length - 1);
    ds.mesh.geometry = ds.geometries[fi];
  });
  updateTransportUI();
}

function togglePlay() {
  if (state.numFrames <= 1) return;
  state.playing = !state.playing;
  if (state.playing) {
    state.playTimer = setInterval(() => {
      goToFrame((state.currentFrame + 1) % state.numFrames);
    }, 1000 / state.fps);
  } else {
    clearInterval(state.playTimer);
    state.playTimer = null;
  }
  updateTransportUI();
}

function stopPlay() {
  if (!state.playing) return;
  state.playing = false;
  clearInterval(state.playTimer);
  state.playTimer = null;
  updateTransportUI();
}

function setFPS(fps) {
  const was = state.playing;
  stopPlay();
  state.fps = fps;
  document.querySelectorAll('.sp-btn').forEach(b =>
    b.classList.toggle('active', parseInt(b.dataset.fps) === fps));
  if (was) togglePlay();
}

// ── Time formatting ─────────────────────────────────────────────────
function formatTime(fi) {
  if (!state.timestamps.length) return 'Frame ' + fi;
  const t = state.timestamps[Math.min(fi, state.timestamps.length - 1)];
  if (t === undefined) return 'Frame ' + fi;
  const allInt = state.timestamps.every(v => Number.isInteger(v));
  return allInt ? 'Frame ' + fi : 't = ' + t.toFixed(4);
}

// ── UI helpers ───────────────────────────────────────────────────────
function $(id) { return document.getElementById(id); }

function updateTransportUI() {
  $('time-display').textContent = formatTime(state.currentFrame);
  $('time-max').textContent     = '/ ' + formatTime(state.numFrames - 1);
  $('timeline-slider').value    = state.currentFrame;
  const pb = $('btn-play');
  pb.textContent = state.playing ? '⏸' : '▶';
  pb.classList.toggle('playing', state.playing);
  const has4D = state.numFrames > 1;
  ['btn-first','btn-prev','btn-play','btn-next','btn-last','timeline-slider']
    .forEach(id => { const el = $(id); if (el) el.disabled = !has4D; });
}

function colorToCSS(c) {
  return `rgb(${Math.round(c[0]*255)},${Math.round(c[1]*255)},${Math.round(c[2]*255)})`;
}

function rebuildDatasetList() {
  const list = $('dataset-list');
  list.innerHTML = '';
  state.datasets.forEach((ds, i) => {
    const item = document.createElement('div');
    item.className = 'ds-item' + (ds.visible ? '' : ' ds-hidden');

    const sw = document.createElement('div');
    sw.className = 'ds-swatch';
    sw.style.background = colorToCSS(ds.color);

    const nm = document.createElement('div');
    nm.className = 'ds-name';
    nm.textContent = ds.name;
    nm.title = ds.name;

    const bd = document.createElement('div');
    bd.className = 'ds-badge' + (ds.isStatic ? ' static' : '');
    bd.textContent = ds.isStatic ? 'STATIC' : ds.geometries.length + 'f';
    if (!ds.isStatic) bd.title = ds.geometries.length + ' frames';

    const ey = document.createElement('div');
    ey.className = 'ds-eye';
    ey.textContent = ds.visible ? '👁' : '○';

    item.append(sw, nm, bd, ey);
    item.addEventListener('click', () => {
      ds.visible = !ds.visible;
      ds.mesh.visible = ds.visible;
      rebuildDatasetList();
    });
    list.appendChild(item);
  });
}

function setLoadMsg(msg, prog) {
  $('loading-msg').textContent  = msg;
  $('loading-prog').textContent = prog || '';
}

function setStatus(t) { $('status-bar').textContent = t; }

let toastTimer = null;
function showToast(msg, ms=6000) {
  const el = $('toast');
  el.textContent = msg; el.style.display = 'block';
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { el.style.display = 'none'; }, ms);
}

// ── Event wiring ────────────────────────────────────────────────────
$('btn-play').addEventListener('click', () => togglePlay());
$('btn-first').addEventListener('click', () => { stopPlay(); goToFrame(0); });
$('btn-last' ).addEventListener('click', () => { stopPlay(); goToFrame(state.numFrames - 1); });
$('btn-prev').addEventListener('click', () => {
  stopPlay();
  goToFrame((state.currentFrame - 1 + state.numFrames) % state.numFrames);
});
$('btn-next').addEventListener('click', () => {
  stopPlay();
  goToFrame((state.currentFrame + 1) % state.numFrames);
});
$('timeline-slider').addEventListener('input', e => {
  stopPlay();
  goToFrame(parseInt(e.target.value, 10));
});
$('speed-opts').addEventListener('click', e => {
  const b = e.target.closest('.sp-btn');
  if (b) setFPS(parseInt(b.dataset.fps, 10));
});
$('btn-reset-cam').addEventListener('click', () => {
  controls.resetToFit(state.datasets.map(d => d.mesh));
});

// ── Download animation (prefer MP4, fallback to WebM) ─────────────────
$('btn-download-anim').addEventListener('click', downloadAnimation);

function downloadAnimation() {
  if (state.numFrames <= 1) {
    showToast('No animation to record — dataset has only 1 frame.'); return;
  }
  if (!window.MediaRecorder || !renderer.domElement.captureStream) {
    showToast('Video recording not supported in this browser. Try Chrome or Firefox.');
    return;
  }

  const canvas  = renderer.domElement;
  const fps     = Math.max(state.fps, 1);
  const candidates = [
    { mime: 'video/mp4;codecs=avc1.42E01E,mp4a.40.2', ext: 'mp4' },
    { mime: 'video/mp4',                               ext: 'mp4' },
    { mime: 'video/webm;codecs=vp9',                  ext: 'webm' },
    { mime: 'video/webm;codecs=vp8',                  ext: 'webm' },
    { mime: 'video/webm',                             ext: 'webm' },
  ];
  const picked = candidates.find(c => MediaRecorder.isTypeSupported(c.mime));
  if (!picked) {
    showToast('No supported video format found in this browser.'); return;
  }
  const mimeType = picked.mime;
  const extension = picked.ext;

  let recorder;
  try {
    recorder = new MediaRecorder(
      canvas.captureStream(fps * 2),   // capture at 2× to ensure every geometry frame is caught
      { mimeType, videoBitsPerSecond: 8_000_000 }
    );
  } catch(e) {
    showToast('Could not start recorder: ' + e.message); return;
  }

  const chunks = [];
  recorder.ondataavailable = e => { if (e.data.size > 0) chunks.push(e.data); };

  const btn = $('btn-download-anim');
  btn.disabled = true;
  btn.classList.add('recording');

  const prevStatus = $('status-bar').textContent;
  stopPlay();
  goToFrame(0);
  renderer.render(scene, camera);
  recorder.start();

  const frameMs = 1000 / fps;
  let frame = 0;

  function advance() {
    goToFrame(frame);
    renderer.render(scene, camera);
    frame++;
    if (frame < state.numFrames) {
      btn.textContent = `⏺ ${frame} / ${state.numFrames}`;
      setStatus(`Recording frame ${frame} / ${state.numFrames}…`);
      setTimeout(advance, frameMs);
    } else {
      setTimeout(() => recorder.stop(), frameMs + 50);  // let last frame be captured
    }
  }

  recorder.onstop = () => {
    const blob = new Blob(chunks, { type: mimeType });
    const url  = URL.createObjectURL(blob);
    const a    = document.createElement('a');
    a.href     = url;
    a.download = (WEPOV_DATA.title || 'animation') + '.' + extension;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    setTimeout(() => URL.revokeObjectURL(url), 10000);
    btn.disabled = false;
    btn.classList.remove('recording');
    btn.textContent = '🎬 Download';
    setStatus(prevStatus);
    showToast(`Animation saved as .${extension}`);
  };

  // Small delay so MediaRecorder initialises before the first frame
  setTimeout(advance, 80);
}

// ── Bootstrap ───────────────────────────────────────────────────────
updateTransportUI();

// Defer geometry decoding so the loading overlay has time to paint
setTimeout(() => {
  try {
    loadEmbeddedData();
  } catch (e) {
    console.error(e);
    showToast('Error loading data: ' + e.message, 12000);
    setStatus('Error — check browser console');
    $('loading-overlay').classList.add('hidden');
  }
}, 50);
</script>
</body>
</html>
"""

# ─────────────────────────────────────────────────────────────────────
#  Main build function
# ─────────────────────────────────────────────────────────────────────

def build(config_path: Path, output_path: Path, title=None, dry_run: bool = False):
    base_dir = config_path.parent.resolve()

    print(f'Config  : {config_path}')
    if not dry_run:
        print(f'Output  : {output_path}')
    else:
        print('Mode    : DRY RUN (paths validated, no files written)')
    print()

    # Load config
    with open(config_path) as f:
        config = json.load(f)

    if not isinstance(config.get('datasets'), list):
        sys.exit('ERROR: config.json must have a "datasets" array')

    window_title = title or config.get('title') or config_path.stem

    # Download / cache Three.js (skip on dry-run)
    threejs_js = ''
    if not dry_run:
        print('── Three.js ────────────────────────────────────────')
        if THREEJS_CACHE.exists():
            print(f'  Using cached Three.js: {THREEJS_CACHE}')
            threejs_js = THREEJS_CACHE.read_text('utf-8')
        else:
            threejs_js = get_threejs()
        print(f'  Size: {len(threejs_js)//1024} KB')
        print()

    # Process datasets
    print('── Datasets ─────────────────────────────────────────')
    datasets_out = []

    for i, ds_cfg in enumerate(config['datasets']):
        name    = ds_cfg.get('name') or ds_cfg.get('file') or f'Dataset {i+1}'
        color   = parse_color(ds_cfg.get('color'))
        opacity = float(ds_cfg.get('opacity', 1.0))

        print(f'  [{i+1}/{len(config["datasets"])}] {name}')

        try:
            frames = resolve_frames(ds_cfg, base_dir, dry_run=dry_run)
        except Exception as e:
            import traceback
            print(f'    ERROR: {e}')
            # Show full traceback for unexpected errors (not file-not-found / value errors)
            if not isinstance(e, (FileNotFoundError, ValueError)):
                traceback.print_exc()
            print('    Skipping this dataset.')
            continue

        datasets_out.append({
            'name':       name,
            'color':      color,
            'opacity':    opacity,
            'frames':     [b64 for _, b64 in frames],
            'timestamps': [ts  for ts, _  in frames],
        })

        total_bytes = sum(len(b64) * 3 // 4 for _, b64 in frames)
        print(f'    {len(frames)} frame(s), ~{total_bytes//1024} KB raw')

    if not datasets_out and not dry_run:
        sys.exit('ERROR: No datasets loaded successfully.')

    if dry_run:
        ok  = len(datasets_out)
        skp = len(config['datasets']) - ok
        print()
        print(f'Dry-run complete: {ok} dataset(s) OK, {skp} skipped.')
        return

    print()

    # Assemble HTML
    print('── Assembling HTML ──────────────────────────────────')
    wepov_data = {
        'title':    window_title,
        'datasets': datasets_out,
    }
    data_json = json.dumps(wepov_data, separators=(',', ':'))

    html = HTML_TEMPLATE
    html = html.replace('__TITLE__',      window_title)
    html = html.replace('__THREEJS__',    threejs_js)
    html = html.replace('__WEPOV_DATA__', data_json)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(html, encoding='utf-8')

    size_mb = output_path.stat().st_size / (1024 * 1024)
    print(f'  Written: {output_path}')
    print(f'  Size   : {size_mb:.1f} MB')
    print()
    print('Done.  Open the HTML file directly in Chrome, Edge, or Firefox.')
    print(f'  → {output_path.resolve()}')


# ─────────────────────────────────────────────────────────────────────
#  CLI
# ─────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(
        description='WEPOV — build a standalone HTML viewer with embedded mesh data.',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__)
    parser.add_argument('config',  help='Path to config.json')
    parser.add_argument('output',  nargs='?', help='Output HTML path (default: <config>.html)')
    parser.add_argument('--title', help='Override window/header title')
    parser.add_argument('--dry-run', action='store_true',
                        help='Validate all paths and show what would be loaded, without building HTML')
    args = parser.parse_args()

    config_path = Path(args.config).resolve()
    if not config_path.exists():
        sys.exit(f'ERROR: config file not found: {config_path}')

    output_path = Path(args.output).resolve() if args.output \
                  else config_path.with_suffix('.html')

    build(config_path, output_path, title=args.title, dry_run=args.dry_run)


if __name__ == '__main__':
    main()
