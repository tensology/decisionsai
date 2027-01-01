# ui-ux-system - Extended Reference

## 3. Default design system (use only when the project has none)

Full values, dark mode and Tailwind/Unfold mapping: `references/tokens.md`.

- **Color roles** (Tailwind names, light): `bg` white · `surface` slate-50 · `border` slate-200 ·
  `border-strong` slate-300 · `text` slate-900 · `text-muted` slate-600 · `accent` blue-600 (hover 700,
  subtle blue-50) · `focus` blue-500 ring · `success` green-700 · `warning` amber-700 · `danger` red-600
  (hover 700, subtle red-50). One accent. Status colours never used for decoration.
  White text needs blue-600 or darker (blue-500 is 3.7:1 and fails for button text).
- **Spacing** (4px base): 0, 2, 4, 6, 8, 12, 16, 20, 24, 32, 40, 48, 64. No other values.
- **Type scale** (size/line-height px): 12/16 meta · 14/20 body/UI · 16/24 lead/marketing body ·
  18/28 section title · 20/28 page title · 24/32 · 30/36 marketing headline only. Tabular numerals for numbers.
- **Radii**: 4 badges/checkboxes · 6 inputs/buttons · 8 cards/menus/panels · 12 modals/drawers ·
  full only for avatars, pills, status dots.
- **Elevation**: 0 flat + 1px border (default) · 1 `shadow-sm` sticky header/raised card ·
  2 `shadow-md` menus/popovers/dropdowns, no border (shadow is the separation) · 3 `shadow-xl` modals/drawers with overlay.
- **Motion**: 100ms hover/press colour · 150ms menus/tooltips · 200ms modal/toast enter ·
  250ms drawer · exits ~25% faster · ease-out for both enter and exit (never ease-in for UI, consistent
  with the motion skills) · `transform`/`opacity` only · honour `prefers-reduced-motion`. No ambient
  loops in Operate UI (Persuade surfaces: see section 1).

## 4. Component rules (summary; details in `references/components.md`)

- **Buttons**: primary (filled accent, one per region) · secondary (white, border) · tertiary/ghost
  (text) · destructive (filled red, only inside a confirm step; elsewhere red text). Verb + object labels
  ("Save author", "Delete book"), never OK/Submit/Yes. Height 36px (32px dense toolbars), 44px min touch
  target on mobile. Cancel left of primary.
- **Forms**: every field has a visible, associated label (above the field by default; border-embedded or
  left-of-control where the project does that, rule 2a.1); required marked; correct `type`/`autocomplete`;
  validate on blur after the user has typed, re-validate on input once a field is in error, full
  validation on submit, focus the first invalid field; errors below the field in red-600 with an icon and
  `aria-describedby`; keep input on every error; warn before discarding unsaved changes.
- **Tables**: real `<table>` with `<th scope>`; toolbar = search (debounced 250ms) + filters + primary
  action; sortable headers with `aria-sort`; numbers right-aligned tabular; one Actions column on the
  right with labelled icon buttons or a menu; pagination with "1–20 of 134"; bulk select appears as a
  contextual action bar; rows become cards under 640px; state (search/sort/page) in the URL when routed.
- **Container choice**: ≤5 simple fields → modal; longer or needs context of the list → right drawer
  (full-screen sheet on mobile); nested/related data or tabs → page. Confirmations → small dialog.
- **Navigation**: app = left sidebar (collapsible; bottom tab bar or hamburger sheet on mobile) +
  content header with title and primary action; current item selected with a solid brand-blue fill,
  white text and white icon (rule 2a.3, `aria-current`).
  Breadcrumb only for depth ≥3. Master/detail (list → detail) keeps the list context (back link or split pane).

## 5. Mandatory states (details and copy patterns in `references/states.md`)

Every data view ships all applicable states, reachable for testing (toggle, query param or dev control):
**empty** (first-use with primary action; and no-results with "Clear filters") · **loading** (skeleton
matching final layout; button spinners for actions) · **error** (what failed + retry, input preserved) ·
**partial** (some items failed or stale data: say which, offer retry) · **success** (top-centre snackbar or inline,
auto-dismiss 4–6s, `aria-live="polite"`) · **permission-denied** (hide or disable with reason; never a
dead button) · **offline** (banner, queue or block writes, keep reads).

## 6. CRUD rules (details in `references/crud-flows.md`)

- List is home. Create and Edit share one form component and field order. After save, return to the
  list (or stay on detail) with the changed row visible and briefly highlighted.
- Delete: confirm dialog naming the exact record and consequence ("Delete author 'Ursula Le Guin' and
  her 4 books? This can't be undone.") with Cancel focused, destructive red confirm labelled with the
  verb; or soft-delete with a 6–10s Undo toast when restore is cheap. Cascades are stated explicitly.
- Optimistic updates only for low-risk, easily reverted changes (toggle, rename, reorder); roll back and
  show an error on failure. Creates and destructive actions wait for confirmation from the server.
- Prevent double submits (disable during request; idempotent handlers). Never `alert()`/`confirm()`.

## 7. Accessibility minimums (WCAG 2.2 AA)

Text contrast ≥4.5:1 (≥3:1 for ≥24px or ≥18.7px bold); UI component and focus-indicator contrast ≥3:1;
visible `:focus-visible` ring on every interactive element, never hidden under sticky bars; full keyboard
operation (Tab order = visual order, Escape closes overlays, Enter submits); targets ≥24×24px (44px on
touch); every input labelled; icon-only buttons have `aria-label`; status messages via `aria-live`;
dialogs use `role="dialog"`, `aria-modal`, labelled title, focus trap and focus return; colour is never
the only signal; zoom not disabled; `prefers-reduced-motion` honoured.

## 8. Responsive rules

Mobile-first; review at 390, 768 and 1280, plus 1440 for wide checks. Recompose by task order, don't shrink. Sidebar → sheet; table →
cards or priority columns with horizontal scroll inside the table container only; drawers → full-screen
sheets; toolbar wraps with primary action kept visible; no horizontal page overflow; inputs ≥16px on
mobile to avoid iOS zoom; sticky bottom action bar only for long forms.

## 8a. Copy punctuation

No em dashes (U+2014) in UI copy, rationale or labels the agent writes; use commas, colons, periods or
parentheses. Do not rewrite copy the owner or the client supplied. Typographic en dashes for numeric ranges
(`1–20 of 134`) are fine. This is the stack-wide ruling; other skills defer to it.

## 9. Required output: Interaction rationale

When you deliver UI, include a short **Interaction rationale** (in the reply, or as an HTML comment at the
top of a single-file deliverable). One line per significant interaction choice, each tied to a named
principle or the owner's rule. Format:

```
Interaction rationale
- Edit book in a modal (5 fields, keeps list context): Container choice rule; Jakob's law (familiar CRUD modal)
- Delete author asks to confirm and names cascade of 4 books: Nielsen #5 error prevention; CRUD delete rule
- Save button shows spinner + "Saving…" in place: the owner, feedback beside the cause; Nielsen #1 visibility of status
- Search filters as you type (250ms debounce): Doherty threshold (<400ms response)
```

Valid principle names: Nielsen heuristics #1–10, Fitts's law, Hick's law, Jakob's law, Miller's law,
Doherty threshold, Tesler's law, Postel's law, Gestalt proximity/similarity, WCAG 2.2 SC numbers,
the rules in this skill (cite section). A choice with no principle is a candidate for removal.

## 10. Self-check before you say done (Definition of Done - UI)

Run `references/rubric.md` and report the score table. Minimum to ship: every gate passes and total
≥ 80/100. Gates (any fail = not done):

1. All applicable states from section 5 exist and are reachable.
2. Every visible control works (clicked in a browser, not just read in source); overlays close by ×, Escape, overlay.
3. Destructive actions confirm or offer undo, naming the record.
4. All inputs labelled; focus ring visible; keyboard path through list → create → save → delete works.
5. No invented copy, metrics or decorative filler; no duplicated titles or actions.
6. Only token values used (no stray `p-[13px]`, `#3a3a3a`, ad-hoc shadows); one accent; ≤2 font families.
7. Rendered and inspected at 390, 768 and 1280 (plus 1440 for wide layouts) after the final change: no
   overflow, misalignment or clipped text.
8. Interaction rationale present.
9. Theme completeness and colour pairing (section 2b) pass in every supported theme.
10. For multi-route or role-sensitive work, the coverage matrix (section 2c) is complete and the request
    was reconciled line by line.

If you cannot run a browser, say exactly which checks were done by reading code only.
