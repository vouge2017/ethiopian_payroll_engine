---
name: "EthioPayroll — Bank-Grade Ledger"
description: "Calm, trustworthy, bank-grade payroll and people-operations design system for Ethiopian SMEs, accounting firms, and employees across desktop and mobile."
---

## Overview

EthioPayroll is a bank-grade payroll and people-operations system built for Ethiopian SMEs, accounting bureaus, managers, and employees. Its visual language is **Corporate / Modern**: calm, high-trust, legible under pressure, and structured like a financial ledger. Every number explains itself, nothing is final without confirmation, and Amharic (`አማርኛ`), Afaan Oromoo, and English share equal typographic footing without truncation.

## Colors

The palette anchors on an institutional **Deep Spruce Teal** (`#0B5F66`, hover `#08494F`) for deliberate user agency and **Deepest Pine Teal** (`#11282B`) for navigation surfaces, paired with crisp **Slate 900 Ink** (`#0F172A`) on a cool **Ledger Paper** (`#F7F8FA`) canvas and pure white (`#FFFFFF`) cards. Semantic colors are strictly functional: **Forest Green** (`#146C40`) for ready/approved/net pay, **Warm Ochre** (`#7A4D00`) for pending review/advisory notices, and **Crimson Brick Red** (`#B42318`) for statutory blockers and tax deductions. **Accent Gold** (`#C99A2E`) is restricted exclusively to the brand logo mark and subtle active highlights.

- **Navigation & Primary:** `#11282B` deep pine navigation, `#0B5F66` spruce teal primary action (hover `#08494F`).
- **Surfaces & Ink:** `#F7F8FA` page ground, `#FFFFFF` elevated cards, `#0F172A` primary ink, `#475569` secondary text, `#E2E8F0` hairline borders.
- **Status & Financial Semantics:** `#146C40` for ready/approved/net pay, `#166534` for paid status, `#B42318` for statutory blockers and tax deductions, `#7A4D00` for review/warnings, `#0369A1` for info, `#6D28D9` for filed status.

```yaml
colors:
  nav: "#11282B"
  on-nav: "#FFFFFF"
  primary: "#0B5F66"
  primary-hover: "#08494F"
  on-primary: "#FFFFFF"
  primary-container: "#CEE7EB"
  on-primary-container: "#071F22"
  surface: "#F7F8FA"
  on-surface: "#0F172A"
  surface-card: "#FFFFFF"
  on-surface-card: "#0F172A"
  surface-subtle: "#E9F3F4"
  on-surface-muted: "#475569"
  outline: "#E2E8F0"
  outline-strong: "#CBD5E1"
  success: "#146C40"
  on-success: "#FFFFFF"
  success-container: "#C2FFD2"
  on-success-container: "#00210F"
  paid: "#146C40"
  on-paid: "#FFFFFF"
  paid-container: "#C2FFD2"
  on-paid-container: "#00210F"
  error: "#B42318"
  on-error: "#FFFFFF"
  error-container: "#FFEDEA"
  on-error-container: "#410000"
  warning: "#7A4D00"
  on-warning: "#FFFFFF"
  warning-container: "#FFEEDE"
  on-warning-container: "#2A1800"
  info: "#0369A1"
  on-info: "#FFFFFF"
  info-container: "#E7F2FF"
  on-info-container: "#001D32"
  filed: "#6D28D9"
  on-filed: "#FFFFFF"
  filed-container: "#F7EDFF"
  on-filed-container: "#250059"
  draft-container: "#F1F5F9"
  on-draft-container: "#3F465C"
  accent-gold: "#C99A2E"
  on-accent-gold: "#261900"
```

## Typography

**Inter** handles all Latin script (English and Afaan Oromoo) and tabular financial figures, paired with **Noto Sans Ethiopic** for first-class Amharic rendering. No text in the interface is ever smaller than `12px`. All monetary amounts use `tabular-nums` and are right-aligned in tables and summaries.

```yaml
typography:
  headline-lg:
    fontFamily: "Inter"
    fontSize: 24px
    fontWeight: 600
    lineHeight: 32px
    letterSpacing: -0.3px
  title-lg:
    fontFamily: "Inter"
    fontSize: 18px
    fontWeight: 600
    lineHeight: 26px
    letterSpacing: -0.1px
  title-md:
    fontFamily: "Inter"
    fontSize: 16px
    fontWeight: 600
    lineHeight: 24px
  body-md:
    fontFamily: "Inter"
    fontSize: 15px
    fontWeight: 400
    lineHeight: 22px
  body-md-mobile:
    fontFamily: "Inter"
    fontSize: 16px
    fontWeight: 400
    lineHeight: 24px
  body-sm:
    fontFamily: "Inter"
    fontSize: 13px
    fontWeight: 400
    lineHeight: 18px
  label-lg:
    fontFamily: "Inter"
    fontSize: 13px
    fontWeight: 500
    lineHeight: 18px
  label-md:
    fontFamily: "Inter"
    fontSize: 12px
    fontWeight: 500
    lineHeight: 16px
  ethiopic-md:
    fontFamily: "Noto Sans Ethiopic"
    fontSize: 15px
    fontWeight: 400
    lineHeight: 24px
  ethiopic-sm:
    fontFamily: "Noto Sans Ethiopic"
    fontSize: 13px
    fontWeight: 500
    lineHeight: 20px
```

## Layout & Spacing

The system uses a strict **8px grid** (`4px` half-step for micro-alignments).
- **Desktop (`>= 768px`):** Fixed `248px` left sidebar (collapsible to icon rail) grouped into Home, People (Employees, Attendance, Leave), Payroll (Runs, Pay items), Pay & File (Bank payments, Tax & pension filings), Reports, and Settings. Top utility bar (`64px`) holds company switcher, language switcher (`EN / አማ / OM`), global search, notifications, and user menu. A single statutory compliance bar sits at the top of the main content area—never stacked alerts.
- **Mobile (`< 768px`):** No sidebar. Bottom tab bar with 4 primary tabs plus a More sheet. Data tables reflow into stacked cards with generous touch targets (`48px` button height vs `40px` on desktop).
- **Amharic Expansion:** Containers and table columns accommodate 20–30% longer Ethiopic strings without `truncate` or clipping.

```yaml
spacing:
  xs: 4px
  sm: 8px
  md: 16px
  lg: 24px
  xl: 32px
  2xl: 48px
  sidebar: 248px
```

## Elevation & Depth

Depth is conveyed through crisp `1px` `#E2E8F0` borders on `#FFFFFF` cards over the `#F7F8FA` page background, reinforced by a single subtle shadow (`0 1px 2px rgba(15,23,42,0.06)`). No heavy drop shadows, no glassmorphism, no backdrop blur, and no gradients on data or charts.

## Shapes

Corners are calm and utilitarian: `12px` for cards and drawers, `8px` for buttons, inputs, and navigation items, `4px` for checkboxes and tight badges, and `9999px` for status chips.

```yaml
rounded:
  sm: 4px
  DEFAULT: 8px
  md: 8px
  lg: 12px
  full: 9999px
```

## Motion & Micro-interaction

Motion is crisp and restrained—confirming state changes without theatricality. Hover and focus transitions resolve in `120ms`, while explanation drawers slide in over `200ms` with a decelerating curve. Nothing loops, and `prefers-reduced-motion` is respected.

```yaml
motion:
  state-change:
    duration: 120ms
    delay: 0ms
    timingFunction: ease-out
  drawer-enter:
    duration: 200ms
    delay: 0ms
    timingFunction: cubic-bezier(0.2, 0, 0, 1)
```

## Voice & Content Strategy

- **Tone:** Calm, plain-spoken, bank-grade. Explain tax and pension math in one plain sentence; never use jargon without a plain-language breakdown.
- **Money Format:** Always `ETB 91,298.10` with a thin space after `ETB`, right-aligned, tabular numerals. Negative amounts (deductions, tax, pension) appear in parentheses and `#B91C1C` where appropriate, e.g. `(ETB 18,450.00)`.
- **Dates:** Gregorian primary, Ethiopian calendar secondary: `30 Nov 2026 · ህዳር 21, 2019`.
- **Actions:** One primary action per screen, labeled with a clear verb + object (`Approve Payroll Run`, `Mark done`). Destructive actions appear only inside confirmation dialogs.
- **States:** Every data view supports clear empty, loading, and error states with a concrete next step.

## Components

Component implementations live as individual HTML sticker sheet files in
`components/`. Each file contains the canonical, styled HTML components with
`<!-- COMPONENT: name -->` comment markers. Read each file before use.

- **Banner** → `@components/banner.html` — `banner-info`, `banner-with-action`, `banner-dismissible`
- **Button** → `@components/button.html` — `button-primary`, `button-icon`, `button-with-icon`
- **Card** → `@components/card.html` — `card-elevated`, `card-action`, `card-interactive`, `card-interactive-2`
- **Chip** → `@components/chip.html` — `chip-action`, `chip-input`, `chip-with-icon`
- **Table** → `@components/table.html` — `table-standard`, `table-interactive`, `table-selectable`
