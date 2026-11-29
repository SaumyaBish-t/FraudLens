# FraudLens UI style

**Direction (from the team lead, 2026-11-29):** the clean, confident look of modern developer and automation SaaS sites, like Cloudflare or Zapier. Same *kind* of fonts and style, **no orange**. We borrow the feel only, never their logos, names, illustrations or exact palettes.

## What "that style" means here

- **Light, warm canvas.** An off-white page with white cards and thin 1px borders. Shadows are almost invisible.
- **Big, tight, heavy headings.** A geometric/grotesk sans for display text with negative letter-spacing, and a neutral sans for UI text.
- **Generous whitespace and a clear grid.** Bento-style cards on overview screens, dense tables inside the analyst views.
- **Pill buttons.** One solid primary, outlined secondary. Text links are underlined on hover.
- **One accent colour** used sparingly, for primary actions, focus rings and the active nav item. Status colours are separate from the accent.
- **Monospace for machine values:** account tokens, transaction IDs, hashes and amounts in tables.
- **Quiet motion:** 150–200 ms ease-out fades and slides. No bouncing.

## Tokens (draft; P3 owns, tune on D2)

| Token | Light | Dark | Use |
|---|---|---|---|
| `--bg` | `#FAF9F6` | `#0E0F13` | page |
| `--surface` | `#FFFFFF` | `#16181D` | cards |
| `--border` | `#E6E3DD` | `#2A2D35` | 1px borders |
| `--text` | `#14151A` | `#ECEDEF` | body |
| `--text-muted` | `#5D6068` | `#A0A4AD` | secondary |
| `--accent` | `#4C3FE0` (deep indigo-violet) | `#8F86FF` | primary buttons, focus, links |
| `--accent-soft` | `#EEECFD` | `#25224A` | selected rows, chips |
| `--ok` (verified) | `#0F8A5F` | `#3FD39A` | verified claims, ACKED |
| `--warn` | `#B7791F` | `#F2B84B` | deadline approaching |
| `--danger` | `#C8323C` | `#FF6B74` | critical risk, REJECTED |
| `--info` | `#1E6FD9` | `#6AA8FF` | signals, ledger events |

The accent is deliberately not orange or amber. `--warn` is a muted ochre used only for warnings, never as a brand colour.

**Fonts** (Google Fonts):
- Display: **Inter Tight** 700/800, letter-spacing −0.02em.
- UI: **Inter** 400/500/600.
- Mono: **JetBrains Mono** 400/500.

**Shape and spacing:**
- radius: 10px on cards, 999px on buttons and chips;
- spacing scale 4/8/12/16/24/32/48/64;
- content max-width 1280px.

## Screen notes
- **Alert queue:** dense table with a risk pill, rule, account (mono), age timer and an auto-signal badge (`--info`).
- **Case view:** three columns on desktop (graph | narrative | actions), stacked on mobile.
  - Graph edges are coloured by taint share.
  - The bank boundary is a dashed divider.
- **Narrative:** each claim is a line with a citation chip. Hover shows the tool output. Unverified claims are greyed with a dotted underline.
- **Hold panel:** one large number (hold amount) with "innocent balance protected" underneath in `--ok`.
- **Audit tab:** a vertical timeline of ledger events with a mono tx id and a "verify Merkle proof" button.
