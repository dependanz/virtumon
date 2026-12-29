# P1 Windows capture and input acceptance

**Verified on 2026-12-29.** The native Windows probe exited with code 0.
The [receipt](p1-2026-12-29-native.json) records an overall pass and a pass
for each display. See the [P1 plan](../platform-feasibility.md#small-proof-tasks-and-acceptance)
and [Notion task](https://app.notion.com/p/43e7a878ec9f81b58f99ec2d5202a0ec).

## Native results

The operator armed the dedicated test app separately on each display in the
MSI laptop's interactive console. The extended desktop measured 3640 x 1920
physical pixels. Both app client rectangles matched their display bounds.

| Display | Adapter and monitor | Origin | Pixels | App DPI | Frames | Clicks | F8 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| Primary DISPLAY1 | NVIDIA GeForce RTX 5090 Laptop GPU, AUOC5AC | (0, 0) | 2560 x 1600 | 96 | 2 distinct | 4/4 | Down and up |
| Portrait DISPLAY28 | SudoMaker Virtual Display Adapter, SMKD1CE | (2560, 0) | 1080 x 1920 | 96 | 2 distinct | 4/4 | Down and up |

No managed chat monitor was available. The launcher created a temporary
60 Hz SudoVDA display named `p1-daf2239e0f` to the right of the panel.
The launcher log confirmed removal and an empty managed list after the run.

GDI BitBlt produced two full-size frames with different SHA-256 digests on
each display. All 16 marker samples matched their expected RGB values exactly.
At every target, the OS cursor matched the expected desktop pixel and the
app received tagged button-down and button-up at the exact client pixel.
The app also received both tagged F8 events (virtual key 119) on each display.

| Desktop pixels | Top left | Top right | Bottom left | Bottom right |
| --- | --- | --- | --- | --- |
| DISPLAY1 | (40, 40) | (2519, 40) | (40, 1559) | (2519, 1559) |
| DISPLAY28 | (2600, 40) | (3599, 40) | (2600, 1879) | (3599, 1879) |

## Build and evidence

- Windows 11 AMD64 build 10.0.26300, Python 3.13.5, Virtumon 0.2.0a1.
- SudoVDA protocol 0.2.1, three-second watchdog and healthy agent heartbeat.
- Checkout `bff221a` with the probe patch from cloud commit `08c97a2`
  applied before the run. The Windows suite passed 235 tests and skipped 5.
- The repository copy replaces the host, local installation paths and temporary
  UUID, and shortens monitor instance paths to model IDs. The original receipt
  `p1-daf2239e0f8b4189b71db8890639d69e.json` has SHA-256
  `200e51082bb1172f0827629eb3c50c64afe08b3c5afad19e090c02d6b7cf1b05`.

## Run on the Windows console

Use the ordinary interactive desktop on a Windows 10 or 11 64-bit machine with
a working SudoVDA setup. Keep the existing Virtumon 0.2 preview installed.
Use the same Python interpreter that can list its managed displays. Confirm the
checkout and its changes before applying the P1 commit or patch.

```powershell
Set-Location C:\dev\virtumon
git status --short --branch
git worktree list
git rev-parse HEAD
python -m virtumon --version
python -m virtumon doctor
python tools/p1_capture_windows.py --list
```

In the listing, identify the physical panel by its adapter, monitor and current
GDI name. Confirm the managed `chat` row is active on a separate extended
display, ideally at 1080 × 1920. If you need a temporary display, choose a name
that is absent from the managed listing and use the existing Virtumon workflow.

```powershell
python -m virtumon create p1-chat --resolution 1080x1920 --refresh 60 --right-of primary
python tools/p1_capture_windows.py --list
```

Use the physical GDI name from the fresh listing and set the virtual name to
`chat` or the temporary name selected above. Use an unused output filename.

```powershell
$physical = '\\.\DISPLAY1'
$virtual = 'chat'
$receipt = Join-Path $env:TEMP ("virtumon-p1-" + [guid]::NewGuid() + ".json")
python tools/p1_capture_windows.py --exercise --physical $physical --virtual $virtual --receipt $receipt
$p1ExitCode = $LASTEXITCODE
if (Test-Path -LiteralPath $receipt) { Get-Content -LiteralPath $receipt -Raw }
$p1ExitCode
```

The physical display opens first. Click the center box in the test app to arm
it and let go of the mouse. Repeat for the virtual display when it opens.
Use Windows display arrangement to reach the virtual display with the physical
mouse. The app times out after 30 seconds per display if it is left unarmed.
Escape, focus loss, or a detected topology change stops the active check.
Avoid switching apps or using input while the armed check runs. Windows routes
`SendInput` through the desktop input queue. The probe checks foreground,
keyboard focus and pointer ownership immediately before injection and verifies
tagged app events afterward. These checks cannot make OS focus and injection
atomic. The probe closes its own windows and leaves the cursor at the last
tested corner.

If you created the temporary monitor, verify its listed UUID and then remove
that exact named monitor with the same interpreter. Leave an existing `chat`
monitor in place.

## Read the receipt

A pass requires exit code 0, overall `outcome: pass`, and two passing display
results. Each must contain:

- The selected GDI name, adapter and monitor identities, physical-pixel
  display and client rectangles, desktop bounds and app DPI. The SudoVDA
  result includes the owned name, UUID and reported mode.
- Two display-sized captures with distinct frame digests and all four expected
  marker colors in each frame. The probe uses desktop GDI BitBlt in screen
  coordinates and records samples and digests without saving desktop images.
- Four corner clicks 40 pixels from the display edges, with expected
  frame/desktop positions, observed OS cursor positions, and the test app's
  tagged button-down and button-up coordinates within one physical pixel.
- Tagged F8 down and up observed by the test app. Each synthetic press sends
  down and up together. If Windows accepts only the down event, the probe
  attempts the matching release, then fails the run.

The receipt records Windows build, checkout commit/status, both probe script
digests, the installed Virtumon version and Python source digests, and the driver
protocol reported by `doctor`. Keep the receipt even on failure. It includes
the completed displays, partial observations and the reported failure.

This first capture path exercises the composited desktop in ordinary SDR
conditions. The receipt establishes local capture and input on the recorded
topology. Streaming, cursor composition, elevated windows, HDR, and capture
cadence require separate measurements.
