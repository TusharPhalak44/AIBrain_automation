# TP Portal — Mobile & PWA Architecture (`MOBILE.md`)

## Supported Breakpoints & Zero-Overflow Layout
- **360×640 (Compact Android):** Zero horizontal page overflow (`max-width: 100vw; overflow-x: hidden`). Top header collapses to account badge (`DEMO`/`LIVE`/`PAPER`), execution mode badge, compact Equity/Floating PnL, 1-tap `FLAT` button (44px target → full-width confirmation bottom sheet), and `Menu` drawer.
- **390×844 (iPhone 14/15/16):** Safe-area CSS insets (`viewport-fit=cover`, `env(safe-area-inset-top)`, `env(safe-area-inset-bottom)`) keep the top command bar clear of the notch/Dynamic Island and the bottom navigation bar clear of the home indicator.
- **768×1024 (Tablet / iPad):** Transitions cleanly to desktop sidebar rail (`md:flex`) and full header cluster while keeping charts touch-interactive and tables scrollable.

## Mobile Navigation & Touch Ergonomics
- **Bottom Tab Bar (`< 768px`):** Fixed 5-item bar in `LeftNavRail.tsx` (`Cockpit`, `AI Brain`, `Trades`, `Lab & AI`, `More`), every button sized to at least `44×44px`.
- **"More" Bottom Sheet:** Exposes `Risk & Pair Settings`, `Scan Now`, `Sync MT5`, `Switch Pair`, `Portal Config`, and live connection pulse (`MT5 Bridge`, `MySQL V2`, `1s WS Telemetry`).
- **Command & Guardrail Drawer:** Accessed from the mobile header menu button to switch Execution Mode (`AUTO` / `COPILOT` / `MONITOR` / `HALTED`), trigger server-issued single-use `LIVE` challenges, and inspect Portfolio Guardrails (`POS`, `RISK`, `CB`).
- **Card Views & Full-Height Sheets:** Wide tables (`TradeBookTab`, Strategy Lab autopsies, and the V4 **Edge & Learning Engine** panel inside Strategy Lab — Edge overview banner, scorecards, rule lifecycle board, blocked-setup counterfactual impact, learning run log, and `"Why was this trade taken/blocked"` inspector) adapt cleanly to mobile screens without horizontal page overflow; modals (`SettingsModal`, Forensic Post-Mortem, Panic Flatten) dock as bottom sheets (`max-h-[94dvh]`) on small screens.
- **Authentication Token UX (V4 Phase 4.5):** API Bearer token stays strictly in memory by default, with an explicit opt-in checkbox on the unlock screen to persist it only in `sessionStorage` for the current tab session (cleared when tab closes; **never** stored in `localStorage`).
- **Lightweight Charts Touch UX:** `CockpitTab.tsx` attaches a `ResizeObserver` on the chart container and explicitly enables `horzTouchDrag`, `vertTouchDrag`, and pinch-to-zoom (`handleScale.pinch = true`).

## Progressive Web App (PWA) & Caching Policy
- **Manifest:** `frontend/public/manifest.webmanifest` (`display: standalone`, dark `#080c14` theme, vector maskable icon `/icon.svg`).
- **Service Worker:** `frontend/public/sw.js` registered in `frontend/src/main.tsx` (production builds).
- **Strict Live-Data Bypass:** `sw.js` caches **static shell assets ONLY** (`/`, `/index.html`, `/assets/*`, `/manifest.webmanifest`, `/icon.svg`). All `/api/*`, `/ws/*`, cross-origin, and non-GET requests bypass the Service Worker cache completely so live prices, positions, and order actions are never served stale.

## Mobile Verification Screenshots
Authenticated 390×844 screenshots of each workspace tab (plus 360×640, 390×844, and 768×1024 zero-overflow checks) are stored in `docs/mobile/`:
- `docs/mobile/mobile_390x844_cockpit.png`
- `docs/mobile/mobile_390x844_ai_brain.png`
- `docs/mobile/mobile_390x844_trade_book.png`
- `docs/mobile/mobile_390x844_strategy_lab.png`
- `docs/mobile/mobile_390x844_more_sheet.png`
- `docs/mobile/mobile_360x640_login.png`, `docs/mobile/mobile_390x844_login.png`, `docs/mobile/tablet_768x1024_login.png`
