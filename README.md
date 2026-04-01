# WEPOV — Web-based Polydata Viewer

WEPOV builds a **fully standalone HTML file** with all 3D mesh data embedded.
The output opens directly from `file://` in any modern browser — no server,
no internet connection, no installation required for viewers.

---

## Quick start

```bash
# First time only — downloads Three.js (~650 KB) and caches it
python3 build.py config.json output.html

# Share output.html with users — they just open in a browser
```

---

## Workflow

```
Your machine (Linux)                    User's machine (any OS)
─────────────────────                   ────────────────────────
data/                                   output.html  ← just open this
  config.json                             • Three.js embedded
  myo/myo.pvd → t0000.stl …              • All mesh data embedded as base64
  blood/blood.pvd → …                     • Works from file:// in Chrome/Edge/Firefox
  reference.stl                           • No server, no internet, no install

python3 build.py config.json output.html
```

---

## Config JSON format

Build a `config.json` file in the root directory where your data exists. All `file` / `frames` paths are relative to `config.json`.

```json
{
  "title": "Patient 001 — Cardiac",
  "datasets": [
    {
      "name"       : "Myocardium (4D)",
      "file"        : "myo/myo.pvd",
      "color"      : "#E85D04",
      "opacity"    : 0.85
    },
    {
      "name"       : "Wall (explicit frames)",
      "frames"     : ["t000.stl", "t001.stl", "t002.stl"],
      "timestamps" : [0.0, 0.04, 0.08],
      "color"      : [1.0, 0.4, 0.1],
      "opacity"    : 0.9
    },
    {
      "name"       : "Static reference",
      "file"       : "reference.stl",
      "color"      : "#AAAACC",
      "opacity"    : 0.25
    }
  ]
}
```

### Dataset entry — three formats

| Key | Meaning |
|-----|---------|
| `"file": "path.pvd"` | Read timestep list from PVD XML → frames are STL or VTP |
| `"frames": [...]` | Explicit list of STL files, one per timestep |
| `"file": "path.stl"` | Single static mesh (no playback) |

`"timestamps"` is optional for the `"frames"` format; defaults to `0, 1, 2, …`

### Color

Accepts CSS hex `"#FF4444"`, CSS named `"red"`,
float RGB `[1.0, 0.2, 0.2]` (0–1), or integer RGB `[255, 51, 51]` (0–255).

---

## Supported input formats

| Extension | Support |
|-----------|---------|
| `.stl` | Binary or ASCII, always supported |
| `.vtp` | ASCII / uncompressed VTK XML PolyData — no extra packages needed |
| `.vtp` | Binary / compressed — requires `pip install vtk` on build machine |

---

## PVD file format

Standard VTK ParaView Data collection (the frames can be `.stl` or `.vtp`):

```xml
<?xml version="1.0"?>
<VTKFile type="Collection" version="0.1">
  <Collection>
    <DataSet timestep="0.000" file="myo_t0000.stl"/>
    <DataSet timestep="0.040" file="myo_t0001.stl"/>
    <DataSet timestep="0.080" file="myo_t0002.stl"/>
  </Collection>
</VTKFile>
```

---

## Viewer controls

### Mouse (3D viewport)

| Action | Result |
|--------|--------|
| Left-drag | Orbit |
| Right-drag | Pan |
| Scroll | Zoom |

### Touch

| Gesture | Result |
|---------|--------|
| Single finger drag | Orbit |
| Two-finger pinch | Zoom |

### Control panel

| Control | Description |
|---------|-------------|
| Dataset row | Click to toggle visibility (👁 / ○) |
| ⟳ Reset Camera | Fit all visible meshes in view |
| Timeline slider | Scrub to any frame |
| ⏮ ❮ ▶/⏸ ❯ ⏭ | First / step-back / play-pause / step-fwd / last |
| fps buttons | Playback speed: 1 / 2 / 5 / 10 / 15 fps |

Playback loops continuously. Datasets with fewer frames than the global
maximum hold their last frame for the remaining steps.

---

## Output file size

| Data | Overhead |
|------|----------|
| Three.js library | ~655 KB (once, regardless of data size) |
| Each STL frame | ~1.33× raw binary size (base64 encoding) |

Typical cardiac study — 3 datasets × 30 frames × 2 MB/frame ≈ **250 MB** output.
Reduce resolution of meshes to keep file size manageable.

---

## Build dependencies

| Requirement | Notes |
|-------------|-------|
| Python ≥ 3.7 | Standard library only (no pip installs needed) |
| Internet access | Required **once** to download Three.js (~650 KB); cached in `.wepov_cache/` |
| `vtk` Python package | Optional; enables binary/compressed VTP reading (`pip install vtk`) |

---

## Files

| File | Purpose |
|------|---------|
| `build.py` | Build script — run on Linux, produces standalone HTML |
| `example_config.json` | Template config JSON |
| `.wepov_cache/` | Downloaded Three.js cache (auto-created) |


## Notes

Have a function to "recognise" if htmp opens in Edge "legacy" mode (explorer) and give message to user on steps to fix it.