---
name: ui-ux-system
description: The single UI/UX authority. Use when planning, building, changing, reviewing, or testing any user-facing web UI (Django/Unfold, Tailwind, React, plain HTML), and it leads all Operate work (apps, admin, dashboards, settings, tables, CRUD, forms). Covers tokens, layout, forms, tables, CRUD flows, modals, states, a11y, theme completeness, the owner's settled taste rules and taste log, and a scored self-check.
---

# UI/UX System

One operational playbook for product UI. It encodes the owner's observed taste and recurring
corrections (mined from ~4,350 of his agent-chat turns, his MemPalace UI feedback, and the
Tailwind/CSS in his shipped projects), then fills gaps with verifiable best practice.
Evidence counts are in `references/sources.md`.

**This skill is the single authority for interface behaviour and presentation.** `ui-ux-principles`
is now a redirect here, and `compact-ui-decisions` has been folded in. Other UI skills (frontend-design,
design-taste, impeccable, ui-ux-pro-max, apple-design, presets) add specialist guidance only; for
app, dashboard and product UI they defer to this skill. Load references only when needed:

| Need | Read |
|---|---|
| Sequencing a frontend audit, redesign, or verification pass | `references/workflow.md` |
| Exact token values, Tailwind mapping, adopting a project's tokens | `references/tokens.md` |
| Buttons, forms, tables, modals/drawers, nav, menus, toasts | `references/components.md` |
| Empty / loading / error / partial / success / denied / offline + copy | `references/states.md` |
| Create / edit / delete / bulk / optimistic / undo flows | `references/crud-flows.md` |
| Scoring before you finish | `references/rubric.md` |
| Where each rule comes from | `references/sources.md` |
| the owner's dated corrections (read the last 20 entries before UI work; append new ones) | `references/taste-log.md` |

Use `product-design` for interaction choices and recovery, `better-interface` for
a cross-discipline visual critique, and `ui-verification` to measure a rendered
screen. Consult `web-ux-patterns` for form and accessibility examples. Apply the
project's conventions and this skill when resolving conflicting advice.

For a focused interface task, choose the specialist that matches the job. Open
`~/.agents/skills/<skill-name>/SKILL.md` directly before applying its guidance.

| Job | Skill |
|---|---|
| Run a named design critique, audit, or polish command | `impeccable` |
| Explore visual direction for a new marketing site | `design-taste-frontend` (Taste Skill) |
| Repair a generic-looking screen while preserving its product, brand, and interaction model | `unslop` |
| Measure design tokens from an approved reference site | `extract-design` (Design Extract) |
| Check browser support, native web patterns, or fallbacks for a frontend change | `modern-web-guidance` |
| Exercise a rendered flow from a terminal | `playwright-cli` |

## 0. Order of authority

1. The user's explicit words and any screenshot or reference they name ("make it look like X" means match X, verbatim, not "inspired by").
2. The existing project: its tokens, shell, nav, components, copy, and behaviour. Change only the requested delta.
3. the owner's rules (section 2) and his taste log (`references/taste-log.md`). Where the log and a generic default in this skill disagree, the owner's log wins.
4. The default system in this skill.
5. Generic taste. Never let generic taste override 1 to 3.

## 1. Before writing UI code

1. **Name the job.** One sentence: who uses this screen, for what task, in which mode
   (Operate = app/admin/dashboard; Persuade = marketing; Read = docs). Operate is dense and quiet.
   Persuade (marketing) surfaces may use ambient motion and gradients where the brand or brief calls for
   it (for example the BookingPortal hero waves and layered wave dividers); Operate UI stays restrained:
   no ambient loops, gradient washes or decorative motion.
2. **Adopt existing tokens first.** Search the project for `tailwind.config.*`, `@theme`, `:root { --… }`,
   Unfold `UNFOLD["COLORS"]`, shadcn `components.json`/`globals.css`, existing button/input classes.
   If found, map them onto the roles in section 3 and use only those. Only if nothing exists, use section 3.
3. **Sketch the flow and wireframe (text, 10 lines max).** List the user flow as steps
   (`List → New → Form → Save → back to List with row highlighted`) and an ASCII wireframe of each
   distinct screen or overlay. This catches extra clicks and wrong container choices before code.
4. **Inventory real content.** Use the real data model, field names and copy. If something is unknown,
   use a short functional label or ask. Never invent metrics, testimonials, features or marketing lines.
5. **Preserve product truth.** Current product behaviour, approved screenshots, committed navigation,
   shared shells and user-named exemplars are constraints. "Polish", "clean up", "audit" and "make this
   better" do not authorize a redesign. Make the requested delta only; do not rename, relocate, add or
   remove adjacent navigation, controls, content or workflows. Never fabricate product semantics, counts,
   statuses, roles, copy, controls or workflows to fill a gap: inspect the real implementation and data,
   and ask if meaning is still unclear. When an approved reference and the implementation differ, name
   the exact difference and confirm which is authoritative before replacing behaviour.
6. **Read the taste log.** Read the last 20 entries of `references/taste-log.md` before starting.

## 2. the owner's rules (evidence-backed; these win over generic advice)

Each rule cites the evidence theme. `n` = count of the owner's chat turns matching that theme.

**Density and spacing** (MemPalace: 5 `spacing_off` + 4 `approved: dense/compact` drawers; "too much space/padding" n=29; commits "Compact…", "Tighten…" in tensology.com, Mailshot, DecisionsAI n=26)
- Operational UI is compact: body `text-sm` (14/20), meta and table headers `text-xs` (12/16).
  This matches his shipped code (text-sm and text-xs are the top two sizes in every project surveyed).
- Rhythm is 8/12/16px (`gap-2`, `gap-3`, `p-4`), the three most-used spacings in his code.
  Toolbars `py-2`; table rows 40px; card/panel padding 16px; modal padding 20–24px. Never stack padding on
  padding (wrapper inside card inside section, each with `p-6`).
- No dead vertical space: no empty hero, no spacer divs, no `min-h-screen` centring of small content
  inside an app shell.
- Keep operational tab panels flush with their tab strip or one small token below it. Verify the
  rendered gap at phone, tablet and desktop widths so parent and child spacing do not stack.

**Remove, don't add** ("remove/get rid of/take out/hide …" n=110, the largest single correction; MemPalace `inconsistent_styling`, `hierarchy_unclear`)
- Every element must earn its place. No welcome banners, stat cards that restate the table, decorative
  icons, gradient washes, emoji, footers inside app screens, duplicate titles (page title + card title + tab
  label saying the same thing), or helper text that repeats the label.
- No page title or subtitle when the navigation already names the page (e.g. an "Automations" page
  must not open with a "Scheduled tasks" heading and subtitle). Start directly with the content or its
  toolbar. (the owner, 2026-10-22, MemPalace frustration.)
- One primary action per view, top-right of the content header by default. Do not repeat it in a footer.
  Exception: a contextual action that adds to a list or table (for example "Add itinerary") may sit
  directly beneath that table.

**Real content, no AI slop** ("slop/brochure/what is this copy/fake" n=17 + placeholder/fake n=27)
- No invented copy ("Field proof beats brochure copy", "Manage your items with ease"), no numbered
  `01/02/03` markers on non-sequences, no fake prices/estimates/counts. Labels are short and literal.
- Demo or seed data must look like the real domain and be clearly the only fake thing.

**Alignment and centring** ("vertically/horizontally centred / not centred" n=52; "align" commits n=31)
- Use flex/grid with `items-center` for every row that mixes icon, text, button, avatar. Modals are
  centred vertically and horizontally in the viewport. Section edges share one content frame.
- Check at 390, 768 and 1280 (plus 1440 for wide layouts) that headings, icons and controls line up on a common edge; review phone text alignment independently of desktop.
- Compare left and center alignment on a rendered phone with real copy. A short marketing
  introduction, confirmation, or empty-state message can read better centered when the wrapped
  lines look balanced. If the heading and paragraph read as one block, compare them together.
  Keep a shared starting edge for text people scan alongside forms, lists or operational controls.
  Check the choice at both a narrow and a wider phone width with representative copy.

**Consistency across pages** ("consistent/inconsistent/same as/standardised" n=48; "Unify…" commits)
- Same component, same look, same behaviour everywhere: one button set, one input style, one modal,
  one date format, one font pairing. Sibling pages (login / forgot password / sign up) share one layout.
- Fonts come from tokens. Do not swap the brand font (his brand font is Quicksand on Tensology, Xtract,
  Systems, Decisions; Inter in Mailshot); never introduce a third family.

**Everything that looks clickable works** ("doesn't work / nothing happens / close button / can't click" n=44; "still/again/I said" n=215)
- Every button, link, close `×`, overlay click, Escape, row click and menu item is wired and tested.
  Close buttons close. Clicking a row does exactly one predictable thing.
- Do not claim done from source review. Open the page, click every control, test the happy path and
  one failure path at desktop and mobile widths (MemPalace `flow_bad`: "validate the complete responsive
  flow in Playwright before calling an interface finished").

**Modals and dropdowns** ("modal" n=63; "dropdown" n=62)
- Prefer the lightest container: inline control > dropdown/popover > drawer > modal > page.
  "Why a whole modal if the import button can be a dropdown" is a real correction.
- Modals: centred, dark overlay (`bg-slate-900/50`), working `×`, Escape and overlay click (unless
  dirty form), focus trapped and returned, body scroll locked while open and restored after, never
  stacked, never on page load.
- Dropdowns/comboboxes must actually show results, be keyboard operable, sit above other content
  (z-index), and never push layout down. Labels that would push content become a badge/legend.

**Feedback beside the cause** (MemPalace `spacing_off` + `hierarchy_unclear`: "show status beside the affected item"; spinner/feedback n=28)
- Busy state lives in the triggering control: button shows a small spinner + "Saving…" and is disabled
  for the request. No giant preloaders; small spinner next to text if needed. Background refreshes are
  silent (no spinner flash).
- Success: the shared top-centre snackbar or an inline confirmation in place. Errors: persistent, next to
  the field or row (auth errors: centred pink callout above the fields, rule 2a.5).

**Too small / too bold** ("too small" n=16; "too big/bold" n=11)
- On marketing/print surfaces body is ≥16px and secondary text ≥14px; on app surfaces see density rules.
- Weights 400/500/600. Use 700 only for one page title if the brand needs it. Avoid all-bold UIs.

**Grouping and compactness** (folded in from `compact-ui-decisions`)
- Group by meaning: identify information and action groups before changing layout; keep one semantic
  unit in one row when space permits; put title, relevant status and immediate action in one header
  row; at compact widths reflow whole groups instead of stacking every child.
- A row per action is a layout defect when related controls fit side by side. Check dialogs, drawers
  and page toolbars at phone widths. Keep readable labels and full touch targets when grouping the row.
- Icons sit inline with the title, label or action they support. Never give a lone icon its own row
  unless it is the primary illustration or empty-state content.
- Rows stay clean: reveal the one immediate row action on hover or focus (always reachable by keyboard
  and on touch), and put infrequent management actions in a contextual menu.
- Duplication pass before handoff: for every icon, badge, label, border and status, say what would
  become unclear if it were removed; remove anything with no defensible answer. Represent one fact once
  per row (no provider icon plus the same provider name).
- Light/dark check: when the app supports both themes, inspect both; critical operational information
  must survive in each.

## 2a. Settled taste rules (from `references/taste-log.md`; these override older defaults)

1. **Labels.** Labels embedded in the input border (floating or notched) or placed to the left of the
   control are allowed wherever the project does that; a visible label above the field is only the
   fallback default. Labels inside full-width selectors are allowed. Placeholder-as-only-label is still
   banned, and every control keeps an accessible name.
2. **Toasts and snackbars.** One reusable snackbar component, positioned top centre, for transient
   feedback (replaces the old bottom-right toast region). It never shifts page layout.
3. **Selected navigation item.** Solid brand/logo blue fill, white text and a white icon; no pale
   background, underline or bottom border.
4. **Menus, popovers and dropdowns.** No border; use shadow for separation. Inset from the viewport
   edge rather than flush to it.
5. **Auth errors.** Authentication failures show as a centred pink error callout above the auth
   fields. Field-level validation errors elsewhere still sit below their fields.
6. **Primary action position.** Top-right of the content header is the default, but a contextual
   action that adds to a list or table (for example "Add itinerary") may sit beneath that table.
7. **Long text.** Genuinely long titles may marquee (respecting `prefers-reduced-motion`); truncate
   with a `title` tooltip otherwise.
8. **Spatial congruency and mode navigation.** Group related controls together and anchor mode-entry
   buttons (such as a Cutroom camera trigger) on the far right, never sandwiched between related
   management controls. Once inside that sub-mode, do not keep showing its entry icon: replace it
   with a Back button on the far left and keep the mode's primary action on the far right. Never
   stack container padding on child viewport padding; align content edges flush with the toolbar
   above them.

## 2b. Theme completeness and colour pairing (release blockers)

- Build from semantic tokens for surfaces, borders, text, muted text, accent, status, focus, type,
  spacing and radius. Colour has one meaning; brand colour never replaces error, warning, destructive,
  disabled or focus meaning.
- Mismatched foreground/background pairs (black on grey or dark, dark on dark, pale on white, colours
  inherited from the other theme) are release-blocking defects unless the pair is an intentional token
  with verified contrast. Passing an automated contrast check does not excuse a visibly discordant pair.
- A light or dark theme is complete only when every visible component and state uses that theme's
  tokens, including native controls, popups, menus, dialogs, tables, editors, tooltips, empty, loading
  and error states and third-party components. An unthemed one is a release blocker.
- Theme review covers default, hover, focus, active, selected, disabled, loading, empty, success,
  warning, error, destructive and overlay states.

## 2c. Coverage matrix (multi-route or role-sensitive work)

Keep a matrix of route x role/permission x state x viewport x requested behaviour, including negative
cases and hidden or unavailable actions. Every applicable cell is verified, explicitly excluded with a
reason, or reported as blocked. Reconcile the final UI line by line against every item in the request
and any supplied reference; a successful build, a representative screenshot or a passing happy path is
not proof of completion.

## 2d. Taste memory loop

- Whenever the owner rejects, corrects or reworks a UI decision, append one line to
  `references/taste-log.md`: `YYYY-MM-DD | Did: <decision> | Wanted: <replacement> | Why: <reason>`.
  Record only real corrections, never inferred preferences; ask for the reason if it is unclear.
- Keep corrections from the active thread in working context until they are recorded.
- When the same correction appears two or three times, propose promoting it to a rule in section 2 or
  2a. Do not promote one-offs.
- If a log entry contradicts a rule here, flag the conflict and ask which wins (by default the log wins).
- Older references to "Fix Memory" mean this loop; older references to "Pre-ship Check" or
  "Definition of Done - UI" mean section 10.

## Extended Reference

Detailed sections were moved to `references/extended-reference.md` so this `SKILL.md` stays under the 20,000-byte compaction limit. Read `references/extended-reference.md` when you need the full reference tables, templates, or deep examples.
