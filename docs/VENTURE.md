# Venture runtime (experimental, opt-in)

FramePort can run compatible Quest games through the [Venture](https://github.com/Villagers654/Venture) runtime instead of
Valve's Lepton. Lepton stays the default; existing installs are unchanged. Venture is currently tested only with the
H3VR2 build listed below and uses a local account.

## Requirements and scope

- A compatible game APK and its content/OBB files; FramePort installs the original source APK, not a Lepton-patched build.
- The pinned Venture runtime is downloaded, verified and extracted by FramePort on the Frame.
- The bundled local-provider runtime binary supplies the local OvrPlatform stand-in used by `--account local`; FramePort
  verifies its pinned SHA-256 before installing it.
- No Meta sign-in, credential broker, leaderboard writes or automatic Lepton-to-Venture save migration.

## Using it

- **UI:** open a game, choose **Runtime → Venture** in Game settings, or use **Install with Venture** for a game marked
  Venture-compatible. Settings → Installing shows the managed Venture runtime status and install button.
- **CLI:**
  - `frameport compatible [--json]` lists tested Venture profiles.
  - `frameport install <game> --runtime venture` installs with Venture.
  - `frameport runtime <game> auto|lepton|venture [--switch]` saves the preference and optionally reinstalls.
  - `frameport foveation <game> tracked|fixed|off [--level lo|med|hi]` sets foveation.
  - `frameport settings <game> scale=1.2 refresh_rate=90` applies render-resolution/refresh settings at the next launch.
  - `frameport frame venture-runtime status|install|update|rollback|host-check` manages the managed runtime.

## Mapping

- Foveation: FramePort's shared preference maps to `VENTURE_FOVEATION` (`dynamic`/`fixed`/`off`) and
  `VENTURE_FOVEATION_{DYNAMIC,FIXED}_LEVEL`; `DISABLE_VULKAN_FDM_INJECTION_LAYER=1` prevents host double-foveation.
- Display: render scale maps to `VENTURE_RESOLUTION` as a pixel-count percent (`scale^2`, 25–400%, `runtime` at 1.0);
  refresh rate maps to `VENTURE_FRAME_RATE` (Hz, `runtime` at 0). This is an approximate semantic mapping, not a
  bit-identical Lepton adapter scale.
- Saves live in `<base>/venture-data/data/users/local/<package>` and use the normal FramePort save backup/restore flow.
  Lepton and Venture save trees are separate; cross-runtime archives with roots the target runtime does not use are
  refused.

## Performance and thermal notes

Compare identical builds, scenes and settings; warm up before sampling, use at least three interleaved samples per arm,
and keep resolution/foveation constant within a comparison. Watch battery/thermal telemetry alongside FPS and frame
times. `VENTURE_FOVEATION=dynamic` uses eye tracking when the host exposes it (otherwise fixed/off behavior); fixed and
off are the fallback for thermal or compatibility testing. Games that use their own `XR_FB_foveation_vulkan` density maps
can log `0 passes begun, 0 foveated` even while Venture is updating the eye-swapchain density map.

## Tested profiles

| Game | Build | Runtime | Foveation | Account |
|---|---|---|---|---|
| Hot Dogs, Horseshoes & Hand Grenades 2 (`com.rustltd.h3vr2`) | `20261210B` | `0.3.1-local-provider` | dynamic | local |

Other games remain unmarked until there is evidence for a tested build. The full research, benchmark method and
remaining hardware-only validation are in `docs/research/venture-integration.md` and
`docs/research/venture-release-notes.md` in the research repository.

## Updating and rollback

`frameport frame venture-runtime update` verifies and installs the pinned runtime, keeping the previous copy in
`<runtime_dir>.previous`. `frameport frame venture-runtime rollback` swaps current and previous so it can be undone.
