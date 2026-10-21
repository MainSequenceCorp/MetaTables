# Grid

Grid is the MetaTables Analyst's Command Center character: a purple-to-blue table body with white grid lines, white eyes in the top cells and a cyan magnifying lens; it never shows writing props because the Analyst is read-only. These
five transparent PNGs are owned by this repository and declared by
`metatables-analyst-agent` in `.mainsequence/workflows/metatables-api.yaml`.

| Asset | SDK selection | Pose |
| --- | --- | --- |
| `idle.png` | Default icon and fallback | table body, lens lowered on the left |
| `thinking.png` | Agent working on a turn without an active tool | lens raised to an eye, three navy dots above |
| `working.png` | Active tool without an application-specific pose rule | bottom row sliding out to the side, motion ticks |
| `querying.png` | Active tool belonging to `metatables` | lens over a highlighted cell, the logo node graph on the left |
| `error.png` | Failed tool or run | one cell greyed out, worried eyes, amber exclamation badge |

The files use preserved-color rendering with `image_rendering: pixelated`.
They are static activity poses, not APNG loops. Tool mapping is by declared
MCP application; it does not distinguish individual tools or operations.
The SDK owns pose selection and authenticated image delivery. No application
code, new tools, Agent Card fields or extra access grants are needed.

All runtime images are square 128 x 128 RGBA PNGs, under the platform's
128 x 128 px and 64 KiB per-file limit for agent icons. The platform reads them from the exact repository
event commit; a local edit alone does not publish the icon.

## Artwork provenance

The character follows the Casekeeper recipe from the Back Office helper: a
64 x 64 pixel grid upscaled 2x with nearest-neighbour sampling, dark navy
outline, body about 60 percent of the canvas width, feet or base line at about
88 percent from the top, three square thinking dots, motion ticks when working
and an amber exclamation badge on error. The sprites were drawn
programmatically on 2026-10-21; regenerate them from the same grid rather than
editing the upscaled PNGs by hand.
